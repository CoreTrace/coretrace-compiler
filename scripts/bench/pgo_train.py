#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Trains the profile that llvm_pgo.sh builds LLVM with.

  pgo_train.py fetch --sources DIR
  pgo_train.py train --clang PATH --sources DIR --out DIR [--llvm-build DIR] [--jobs N]
                     [--resource-dir DIR] [--profdata PATH] [--every N]

fetch downloads the projects below into DIR/<project>, and checks their digests; DIR/llvm is the
caller's: the LLVM being built, whose generated headers are in --llvm-build. train compiles their
sources, as many at once as --jobs, in the ways below, one after the other. With --profdata, the
clang is the instrumented one: each way's counters are merged apart, for their weight, then
together, as they are, in llvm.profdata. Without it, the command only tells whether everything
compiles. --resource-dir gives the headers of Clang, for one that lacks those of the sanitizers.
--every N takes one source in N, for a try. The command fails if one does not compile.

The profile should serve any user of Clang's libraries, so the projects are of several kinds, two
in C and three in C++, and none is one that the campaigns measure: neither
coretrace-stack-analyzer, nor Lua, nor SQLite, nor Catch2. LLVM's own sources are among them, as
in the profiles of Fedora and of the LLVM project, which have no other.
"""

import argparse
import fnmatch
import hashlib
import json
import os
import re
import resource
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

GITHUB = "https://github.com/"
BUILD = "@BUILD@"
# Name, archive, its digest, arguments from the project's directory, sources, those left out.
PROJECTS = [
    ("zstd", GITHUB + "facebook/zstd/releases/download/v1.5.7/zstd-1.5.7.tar.gz",
     "eb33e51f49a15e023950cd7825ca74a4a2b43db8354825ac24fc1b7ee09e6fa3",
     ["-Ilib", "-Ilib/common", "-DZSTD_MULTITHREAD", "-DZSTD_DISABLE_ASM"],
     ["lib/*/*.c", "programs/*.c"], ""),
    ("mbedtls", GITHUB + "Mbed-TLS/mbedtls/releases/download/mbedtls-3.6.4/mbedtls-3.6.4.tar.bz2",
     "ec35b18a6c593cf98c3e30db8b98ff93e8940a8c4e690e66b41dfc011d678110",
     ["-Iinclude", "-Ilibrary", "-I3rdparty/everest/include"],
     ["library/*.c"], ""),
    ("abseil", GITHUB + "abseil/abseil-cpp/releases/download/20250512.1/"
     "abseil-cpp-20250512.1.tar.gz",
     "9b7a064305e9fd94d124ffa6cc358592eb42b5da588fb4e07d09254aa40086db",
     ["-std=c++17", "-I."], ["absl/*.cc"], "test|benchmark|mock|status_matchers"),
    # Its tests, for the templates: each reads GoogleTest, which comes with them.
    ("fmt", GITHUB + "fmtlib/fmt/archive/refs/tags/11.2.0.tar.gz",
     "bc23066d87ab3168f27cef3e97d545fa63314f5c79df5ea444d41d56f962c6af",
     ["-std=c++20", "-Iinclude", "-Itest", "-Itest/gtest", "-DFMT_HAVE_STRPTIME"],
     ["src/format.cc", "src/os.cc", "test/*-test.cc", "test/gtest/*.cc"],
     "module-test|format-impl-test|header-only|posix-mock|/fuzzing/|enforce-checks|-test/"),
    ("llvm", "", "",
     ["-std=c++17", "-fno-exceptions", "-Illvm/include", "-Iclang/include",
      "-I%s/include" % BUILD, "-I%s/tools/clang/include" % BUILD, "-D_GNU_SOURCE"],
     ["llvm/lib/Support/*.cpp", "llvm/lib/IR/*.cpp", "clang/lib/Lex/*.cpp"], "/BLAKE3/"),
]
# Name, arguments, and one source in how many: what compilerlib and the analyzer ask for, what a
# build does, with the optimizer and the code generator, then their sanitizers and the bitcode
# reader. training.json gives the weight of each in the profile.
WAYS = [
    ("bitcode", ["-O0", "-g", "-emit-llvm"], 1),
    ("object", ["-O2"], 3),
    ("sanitized", ["-O1", "-g", "-fsanitize=address,undefined"], 12),
    ("read again", ["-O2"], 12),
]


def fetch(sources):
    for name, url, digest, *_ in PROJECTS:
        if not url:
            continue
        archive = Path(sources, name + ".archive")
        os.makedirs(sources, exist_ok=True)
        with urllib.request.urlopen(url) as answer, open(archive, "wb") as file:
            shutil.copyfileobj(answer, file)
        found = hashlib.sha256(archive.read_bytes()).hexdigest()
        if found != digest:
            sys.exit("%s: its digest is %s, not %s" % (url, found, digest))
        with tarfile.open(archive) as tar:
            tar.extractall(Path(sources, name + ".new"), filter="data")
        # The one directory of the archive.
        next(Path(sources, name + ".new").iterdir()).rename(Path(sources, name))
        Path(sources, name + ".new").rmdir()
        archive.unlink()
        print("%s: %s" % (name, url))


def sources_of(directory, patterns, excluded):
    """The sources, sorted. A * of a pattern also stands for directories."""
    files = sorted(path.relative_to(directory).as_posix() for path in Path(directory).rglob("*")
                   if path.suffix in (".c", ".cc", ".cpp"))
    return [file for file in files
            if any(fnmatch.fnmatchcase(file, pattern) for pattern in patterns)
            and not (excluded and re.search(excluded, file))]


def cpu():
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


def train(options):
    projects = json.loads(Path(options.projects).read_text()) if options.projects else PROJECTS
    out = Path(options.out).resolve()
    shutil.rmtree(out, ignore_errors=True)
    units, counts = [], {}
    for name, _, _, arguments, patterns, excluded in projects:
        directory = Path(options.sources, name).resolve()
        found = sources_of(directory, patterns, excluded)[::options.every]
        if not found:
            sys.exit("no source for %s in %s" % (name, directory))
        counts[name] = len(found)
        arguments = [argument.replace(BUILD, os.path.abspath(options.llvm_build))
                     for argument in arguments]
        units += [(directory, file, arguments, out / "objects" / name / (file + ".o"))
                  for file in found]
    facts = {"sources": counts, "ways": {}}
    failures = []
    clang = [options.clang]
    if options.resource_dir:
        clang += ["-resource-dir", options.resource_dir]

    def compile_one(command, directory, output, profiles):
        output.parent.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env.pop("LLVM_PROFILE_FILE", None)
        if options.profdata:
            env["LLVM_PROFILE_FILE"] = str(profiles / "%4m.profraw")
        ran = subprocess.run([*command, "-o", str(output)], cwd=directory, env=env, text=True,
                             errors="replace", stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if ran.returncode != 0:
            failures.append("%s exited with %d:\n%s" % (" ".join(command), ran.returncode,
                                                        ran.stdout[-1500:]))

    for way, more, share in WAYS:
        profiles = out / "profiles" / way.replace(" ", "-")
        start, before = time.monotonic(), cpu()
        chosen = units[::share]
        with ThreadPoolExecutor(options.jobs) as pool:
            for directory, file, arguments, output in chosen:
                command = [*clang, *arguments, *more, "-w", "-c", file]
                if way == "read again":
                    command = [*clang, *more, "-w", "-c", str(output.with_suffix(".bc"))]
                pool.submit(compile_one, command, directory,
                            output.with_suffix(".bc") if way == "bitcode" else output, profiles)
        facts["ways"][way] = {"compilations": len(chosen),
                              "wall": round(time.monotonic() - start, 1),
                              "cpu": round(cpu() - before, 1)}
        if failures:
            sys.exit("\n".join(failures))
        if options.profdata:
            merged = out / (profiles.name + ".profdata")
            subprocess.run([options.profdata, "merge", "-o", str(merged),
                            *map(str, sorted(profiles.glob("*.profraw")))], check=True)
            shown = subprocess.run([options.profdata, "show", str(merged)], check=True, text=True,
                                   stdout=subprocess.PIPE).stdout
            facts["ways"][way]["count"] = re.search(r"Total count: (\d+)", shown)[1]
    if options.profdata:
        parts = [str(out / (way.replace(" ", "-") + ".profdata")) for way, _, _ in WAYS]
        subprocess.run([options.profdata, "merge", "-o", str(out / "llvm.profdata"), *parts],
                       check=True)
        shutil.rmtree(out / "profiles")
    shutil.rmtree(out / "objects")
    (out / "training.json").write_text(json.dumps(facts, indent=1))
    print(json.dumps(facts, indent=1))


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["fetch", "train"])
    parser.add_argument("--sources", required=True)
    parser.add_argument("--clang")
    parser.add_argument("--llvm-build", default="")
    parser.add_argument("--resource-dir", default="")
    parser.add_argument("--profdata", default="")
    parser.add_argument("--projects", help="for the tests: other projects, in JSON")
    parser.add_argument("--out")
    parser.add_argument("--every", type=int, default=1)
    parser.add_argument("--jobs", type=int, default=os.cpu_count())
    options = parser.parse_args()
    if options.command == "fetch":
        fetch(options.sources)
    elif not options.clang or not options.out:
        parser.error("train needs --clang and --out")
    else:
        train(options)


if __name__ == "__main__":
    main()
