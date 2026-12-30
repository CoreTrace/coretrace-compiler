#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Tells whether one build of LLVM can take the place of another, whose programs are kept.

  drop_in.py --reference DIR --build DIR --out DIR [--compdb FILE ...] [--training DIR]
             [--program PATH ...] [--tools DIR] [--jobs N]

Both directories are those of an LLVM: bin/clang, and lib with the two shared libraries.

  libraries  their names, what they need, the versions of glibc and libstdc++ they ask for, and
             the symbols they give. A function that each program compiles for itself (weak) may go;
             the others, and the size of the data, are what programs are linked with
  programs   those of the reference and each --program, on the libraries of the build instead of
             their own: every symbol is looked up, then --version is asked of the former
  defaults   what each clang does when nothing is asked for: target, macros, directories, and the
             jobs of its driver for several kinds of compilations and links
  code       the assembly that each clang gives for every source of each --compdb, a corpus of
             compilation.py, and of the projects of pgo_train.py in --training, in the ways below

The version that each clang gives of itself and the two directories are left out: they differ. The
command writes drop_in.json and drop_in.md in --out, and fails if anything else does, but for the
weak functions that are gone.
"""

import argparse
import collections
import json
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pgo_train
from ir_compare import first_difference

LIBRARIES = ("libLLVM.so.20.1", "libclang-cpp.so.20.1")
WAYS = ("-O0 -g", "-O2", "-O3 -g")
VERSION = re.compile(r'(?:\w+ )?(?:[Cc]lang (?:version )?)?20\.1\.8 \([^)"]*\)')
KINDS = {"T": "functions", "W": "weak functions", "V": "weak data", "D": "data", "B": "data",
         "R": "constants"}
# The ends of the sections, which one linker exports and the other does not.
OF_THE_LINKER = ("__bss_start", "_edata", "_end")
CPP = "--driver-mode=g++"
TARGETS = ("aarch64-linux-gnu", "i686-linux-gnu", "riscv64-linux-gnu", "wasm32-wasi",
           "x86_64-w64-mingw32", "arm64-apple-macosx14")
DEFAULTS = [["-dumpmachine"], ["-print-target-triple"], ["-print-effective-triple"],
            ["-print-targets"], ["-print-search-dirs"], ["-print-resource-dir"],
            ["-print-multi-lib"], ["-print-supported-cpus"],
            ["-print-supported-extensions", "--target=riscv64-linux-gnu"],
            ["-print-libgcc-file-name"], ["-v", "-E", "-x", "c", "/dev/null"],
            ["-v", "-E", "-x", "c++", "/dev/null"], ["-dM", "-E", "-x", "c", "/dev/null"],
            ["-dM", "-E", "-x", "c++", "/dev/null"], ["-###", "a.c"], ["-###", CPP, "a.cpp"],
            ["-###", "-O2", "-g", "-c", "a.c"], ["-###", CPP, "-O3", "-g", "-c", "a.cpp"],
            ["-###", "-fPIC", "-shared", "a.c"], ["-###", "-static", "a.c"],
            ["-###", CPP, "-fsanitize=address,undefined", "a.cpp"],
            ["-###", "-fsanitize=thread", "a.c"], ["-###", "-fopenmp", "a.c"],
            ["-###", CPP, "-stdlib=libc++", "a.cpp"], ["-###", "-flto=thin", "a.c"],
            ["-###", "-fuse-ld=lld", "a.c"], ["-###", "-fprofile-instr-generate", "a.c"],
            ["-###", "-emit-llvm", "-c", "a.c"], ["-###", "-m32", "a.c"],
            *(["-###", "-c", "--target=" + target, "a.c"] for target in TARGETS),
            *(["-dM", "-E", "-x", "c", "--target=" + target, "/dev/null"] for target in TARGETS)]


def output_of(command, **more):
    """Exit code, and both outputs."""
    try:
        ran = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, errors="replace", timeout=300,
                             **more)
    except subprocess.TimeoutExpired:
        return None, "no end"
    return ran.returncode, ran.stdout


def without_version(text):
    # The name of the vendor comes before that of the tool: "Ubuntu clangd version".
    return VERSION.sub("clang 20.1.8", re.sub(
        r"\b(Ubuntu|CoreTrace) (?=(LLVM|clang[\w-]*) version)", "", text))


def without_names(text, prefix):
    """The text without the version of clang, its directory and the names of temporary files."""
    for name in {prefix, os.path.realpath(prefix)}:
        text = text.replace(name, "<llvm>")
    text = without_version(text)
    return re.sub(r"/tmp/[\w.-]+\.(o|s|bc)\b", r"/tmp/x.\1", text)


# ---- Libraries ------------------------------------------------------------------------------

def symbols_of(tools, library):
    """{name: (type, size)} of what a library gives."""
    _, text = output_of([tools + "llvm-nm", "-D", "-P", "--defined-only", library])
    found = {}
    for line in text.splitlines():
        name, kind, *rest = line.split(" ")
        # An absolute one is the name of the version of the symbols, not a symbol.
        if "@" in name and kind != "A" and name.split("@")[0] not in OF_THE_LINKER:
            found[name.split("@")[0]] = kind.upper(), int(rest[1], 16) if len(rest) > 1 else 0
    return found


def needs_of(tools, library):
    _, text = output_of([tools + "llvm-readelf", "-d", "-V", library])
    versions = collections.defaultdict(list)
    for family, version in re.findall(r"Name: (GLIBC|GLIBCXX|CXXABI|GCC)_([\d.]+)", text):
        versions[family].append(version)
    if "Name: GLIBC_ABI_DT_RELR" in text:
        # The mark of the first glibc that reads packed relocations, and of all those after it.
        versions["GLIBC"].append("2.36")
    return {"name": re.findall(r"soname: \[(.*)\]", text),
            "libraries": sorted(re.findall(r"NEEDED.*\[(.*)\]", text)),
            "versions": {family: max(found, key=number) for family, found in versions.items()}}


def number(version):
    return [int(part) for part in version.split(".")]


def compare_libraries(options, problems):
    facts = {}
    for library in LIBRARIES:
        paths = [os.path.join(prefix, "lib", library)
                 for prefix in (options.reference, options.build)]
        before, after = (symbols_of(options.tools, path) for path in paths)
        needs, new_needs = (needs_of(options.tools, path) for path in paths)
        missing = collections.defaultdict(list)
        for name in sorted(set(before) - set(after)):
            missing[before[name][0]].append(name)
        resized = {name: [before[name][1], after[name][1]] for name in sorted(before)
                   if name in after and before[name][0] in "DBRV"
                   and before[name][1] != after[name][1]}
        facts[library] = {
            "bytes": [os.path.getsize(path) for path in paths],
            "symbols": [len(before), len(after)], "missing": missing, "resized": resized,
            "new": sorted(set(after) - set(before)), "needs": [needs, new_needs],
            "glibc": [found["versions"].get("GLIBC") for found in (needs, new_needs)]}
        for kind, names in missing.items():
            if kind not in "WV":
                problems.append("%s: %d %s are gone, %s first" % (
                    library, len(names), KINDS.get(kind, kind), names[0]))
        if resized:
            problems.append("%s: %d data of another size, %s first" % (library, len(resized),
                                                                       next(iter(resized))))
        if needs["name"] != new_needs["name"]:
            problems.append("%s calls itself %s" % (library, new_needs["name"]))
        for other in set(new_needs["libraries"]) - set(needs["libraries"]):
            problems.append("%s also needs %s" % (library, other))
        for family, version in new_needs["versions"].items():
            if number(version) > number(needs["versions"].get(family, "0")):
                problems.append("%s needs %s %s, after %s" % (
                    library, family, version, needs["versions"].get(family)))
    return facts


# ---- Programs -------------------------------------------------------------------------------

def looked_up(program, env):
    """The libraries of LLVM that a program takes, and the symbols it does not find."""
    _, text = output_of(["ldd", "-r", program], env=env)
    libraries = re.findall(r"lib(?:LLVM|clang-cpp)\.so\.20\.1 => (\S+)", text)
    return libraries, sorted(set(re.findall(r"(?:undefined symbol: |symbol )([\w.$]+)[,\s]",
                                            text)))


def compare_programs(options, pool, problems):
    own = dict(os.environ)
    own.pop("LD_LIBRARY_PATH", None)
    other = dict(own, LD_LIBRARY_PATH=os.path.join(options.build, "lib"))
    paths = {os.path.realpath(path): path for path in
             [*sorted(map(str, Path(options.reference, "bin").iterdir())),
              *sorted(map(str, Path(options.reference, "lib").glob("*.so*"))), *options.program]}

    given = set(map(os.path.realpath, options.program))

    def check(path):
        library = ".so" in os.path.basename(path)
        libraries, before = looked_up(path, own)
        if not libraries or os.path.basename(path) in LIBRARIES or not (
                library or os.access(path, os.X_OK)):
            return None
        taken, missing = looked_up(path, other)
        elsewhere = [other for other in taken if not other.startswith(options.build)]
        same = library or path in given or len({
            (code, without_names(text, options.reference)) for code, text in (
                output_of([path, "--version"], env=env) for env in (own, other))}) == 1
        return path, sorted(set(missing) - set(before)), elsewhere, same

    checked = [found for found in pool.map(check, paths) if found]
    name = os.path.basename
    facts = {"checked": len(checked),
             "undefined": {name(path): missing for path, missing, _, _ in checked if missing},
             "other": sorted(name(path) for path, _, _, same in checked if not same)}
    for path, missing in facts["undefined"].items():
        problems.append("%s needs symbols that the build has not: %d, %s first" % (
            path, len(missing), missing[0]))
    for path, _, elsewhere, _ in checked:
        if elsewhere:
            problems.append("%s takes %s, not the build's" % (name(path), elsewhere[0]))
    if facts["other"]:
        # Each program gives the version of LLVM, which the library knows.
        problems.append("other answers to --version: " + ", ".join(facts["other"]))
    return facts


# ---- Clang ----------------------------------------------------------------------------------

def compare_defaults(options, pool, problems):
    with tempfile.TemporaryDirectory() as directory:
        for file in ("a.c", "a.cpp"):
            Path(directory, file).write_text("#include <stdio.h>\n"
                                             "int main(void) { return puts(\"hello\") < 0; }\n")

        def answer(prefix, arguments):
            code, text = output_of([os.path.join(prefix, "bin", "clang"), *arguments],
                                   cwd=directory)
            return [code, without_names(text, prefix)]

        both = [list(pool.map(lambda arguments, prefix=prefix: answer(prefix, arguments),
                              DEFAULTS)) for prefix in (options.reference, options.build)]
        different = {" ".join(arguments): pair for arguments, *pair in zip(DEFAULTS, *both)
                     if pair[0] != pair[1]}
        programs = []
        for prefix in (options.reference, options.build):
            program = os.path.join(directory, "hello")
            code, text = output_of([os.path.join(prefix, "bin", "clang"), "a.c", "-o", program],
                                   cwd=directory)
            programs.append([code, text, *output_of([program])] if code == 0 else [code, text])
    if programs[0] != programs[1]:
        different["a program"] = programs
    for command in different:
        problems.append("other defaults: clang " + command)
    return {"compared": len(DEFAULTS) + 1, "different": different}


def units_of(options):
    for path in options.compdb:
        for unit in json.loads(Path(path).read_text()):
            yield unit["directory"], unit["file"], [
                argument for argument in unit["arguments"] if argument != "-c"]
    for name, url, _, arguments, patterns, excluded in pgo_train.PROJECTS:
        directory = os.path.join(options.training or "", name)
        if options.training and url:
            for file in pgo_train.sources_of(directory, patterns, excluded):
                yield directory, file, arguments


def compare_code(options, pool, problems):
    units = [(*unit, way) for unit in units_of(options) for way in WAYS]
    # The same headers of Clang for both: the debug information names them from the root that they
    # share with the source, if they do. The directory that each takes is one of its defaults.
    headers = output_of([os.path.join(options.reference, "bin", "clang"),
                         "-print-resource-dir"])[1].strip()
    with tempfile.TemporaryDirectory() as scratch:
        def compare(index):
            directory, file, arguments, way = units[index]
            texts = []
            for side, prefix in enumerate((options.reference, options.build)):
                out = os.path.join(scratch, "%d-%d.s" % (index, side))
                code, text = output_of([
                    os.path.join(prefix, "bin", "clang"), *arguments, *way.split(), "-w",
                    "-fno-verbose-asm", "-resource-dir", headers, "-S", file, "-o", out],
                    cwd=directory)
                if code != 0:
                    return "%s, %s: %s" % (file, way, text[-300:])
                texts.append(without_version(Path(out).read_text(errors="replace")))
                os.remove(out)
            return None if texts[0] == texts[1] else [file, way, first_difference(*texts)]

        found = list(pool.map(compare, range(len(units))))
    problems += [failure for failure in found if isinstance(failure, str)][:10]
    different = [difference for difference in found if isinstance(difference, list)]
    if different:
        problems.append("other code: %d of %d, %s, %s first: %s" % (
            len(different), len(units), *different[0]))
    return {"compared": len(units), "different": different}


# ---- Result ---------------------------------------------------------------------------------

def table_of(found, problems):
    lines = ["| library | bytes | symbols | gone | data of another size | newest glibc needed |",
             "|---|---|---|---|---|---|"]
    for library, facts in found["libraries"].items():
        gone = ", ".join("%d %s" % (len(names), KINDS.get(kind, kind))
                         for kind, names in facts["missing"].items())
        lines.append("| %s | %d, then %d | %d, then %d | %s | %d | %s, then %s |" % (
            library, *facts["bytes"], *facts["symbols"], gone or "none", len(facts["resized"]),
            *facts["glibc"]))
    lines += ["", "- programs of the reference on the libraries of the build: %d, %d of which miss "
              "a symbol" % (found["programs"]["checked"], len(found["programs"]["undefined"])),
              "- answers of clang when nothing is asked for: %d, %d of them different" % (
                  found["defaults"]["compared"], len(found["defaults"]["different"])),
              "- assembly of a source, in the ways %s: %d, %d of them different" % (
                  "; ".join(WAYS), found["code"]["compared"], len(found["code"]["different"])),
              "", *("**%s**" % problem for problem in problems)]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--reference", required=True)
    parser.add_argument("--build", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--compdb", action="append", default=[])
    parser.add_argument("--program", action="append", default=[])
    parser.add_argument("--training")
    parser.add_argument("--tools", default="/usr/lib/llvm-20/bin")
    parser.add_argument("--jobs", type=int, default=os.cpu_count())
    options = parser.parse_args()
    options.tools = os.path.join(options.tools, "")
    options.reference, options.build = map(os.path.abspath, (options.reference, options.build))
    os.makedirs(options.out, exist_ok=True)
    problems = []
    with ThreadPoolExecutor(options.jobs) as pool:
        found = {"libraries": compare_libraries(options, problems),
                 "programs": compare_programs(options, pool, problems),
                 "defaults": compare_defaults(options, pool, problems),
                 "code": compare_code(options, pool, problems)}
    Path(options.out, "drop_in.json").write_text(json.dumps(found, indent=1))
    text = table_of(found, problems)
    Path(options.out, "drop_in.md").write_text(text)
    print(text)
    sys.exit(bool(problems))


if __name__ == "__main__":
    main()
