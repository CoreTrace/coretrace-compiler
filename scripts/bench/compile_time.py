#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Compares two revisions of compilerlib: compilation time, memory, and what they give.

  compile_time.py run --out DIR [--base REVISION] [--head REVISION] [--quick]
                      [--repetitions N] [--jobs N] [--cmake=ARGUMENT ...]
  compile_time.py report --out DIR

A revision is a tag, a branch, a commit, or a directory of compilerlib's sources, taken with its
changes that are not committed. run builds bench/compile_time against each one with the same LLVM,
then compiles Lua, SQLite and half of Catch2 outside instrumentation, without and with
--ct-optnone. In each repetition the base runs twice, which gives the noise of the machine.

DIR must be empty. It receives results.json, saved after each run, report.md, the logs of the
builds and, in bitcode/, the modules that differ. report writes report.md again from results.json
alone. Both fail when the results are not whole, never because a revision is slower or gives
something else.

--quick checks that everything works, in one repetition on a few sources: it cannot conclude. A
whole run keeps the machine busy for about half an hour.
"""

import argparse
import datetime
import hashlib
import io
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import compile_report
from compile_report import SIDES

REPOSITORY = Path(__file__).resolve().parents[2]
# Two paths in compilerlib: it hands a plain compilation to Clang's driver, and runs the jobs
# itself with --ct-optnone. Each set follows the options of the project.
OPTIONS = {"project": [],
           "optnone": ["-O0", "-g", "-fno-discard-value-names", "--ct-optnone"]}
# The variables of CMake that the comparison sets, and that --cmake cannot.
RESERVED = re.compile(r"(?:^|\s)-D\s*(CORETRACE_COMPILER_DIR|CMAKE_BUILD_TYPE|"
                      r"CMAKE_EXPORT_COMPILE_COMMANDS)[:=]")


def logged(log, failure, *commands):
    """Runs the commands one after the other; the first that fails ends the whole with its log."""
    with open(log, "w") as output:
        for command in commands:
            if subprocess.run(command, stdout=output, stderr=subprocess.STDOUT).returncode != 0:
                end = "\n".join(log.read_text(errors="replace").splitlines()[-30:])
                sys.exit(f"{failure}, see {log}:\n{end}")


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---- Corpora ------------------------------------------------------------------------------------

def download(url, digest, path):
    subprocess.run(["curl", "-fsSL", "--retry", "5", "-o", str(path), url], check=True)
    found = sha256(path)
    if found != digest:
        sys.exit(f"{url} has the SHA-256 {found}, not {digest}")


def corpus(url, digest, sources, arguments):
    """What the results keep of a corpus: where it comes from, and each source's arguments."""
    return {"origin": url, "digest": digest,
            "units": [{"file": str(source), "arguments": arguments} for source in sources]}


def fetch_lua(work):
    url = "https://www.lua.org/ftp/lua-5.4.6.tar.gz"
    digest = "7d5ea1b9cb6aa0b59ca3dde1c6adcb57ef83a1ba8e5432c0ecd06bf439b3ad88"
    download(url, digest, work / "lua.tar.gz")
    with tarfile.open(work / "lua.tar.gz") as archive:
        archive.extractall(work, filter="data")
    # The options of Lua's makefile for Linux, which macOS takes too.
    return corpus(url, "sha256 " + digest, sorted((work / "lua-5.4.6/src").glob("*.c")),
                  ["-std=gnu99", "-O2", "-Wall", "-Wextra", "-DLUA_COMPAT_5_3",
                   "-DLUA_USE_LINUX"])


def fetch_sqlite(work):
    url = "https://www.sqlite.org/2024/sqlite-amalgamation-3470200.zip"
    digest = "aa73d8748095808471deaa8e6f34aa700e37f2f787f4425744f53fdd15a89c40"
    download(url, digest, work / "sqlite.zip")
    with zipfile.ZipFile(work / "sqlite.zip") as archive:
        archive.extractall(work)
    return corpus(url, "sha256 " + digest, [work / "sqlite-amalgamation-3470200/sqlite3.c"],
                  ["-O2"])


def half_of(database):
    """One source in two of a compile database that CMake wrote, with its options."""
    units = []
    for entry in sorted(json.loads(database.read_text()), key=lambda entry: entry["file"])[::2]:
        *options, output, _, compile_only, file = shlex.split(entry["command"])[1:]
        if (output, compile_only, file) != ("-o", "-c", entry["file"]):
            sys.exit("not a command as CMake writes them: " + entry["command"])
        units.append({"file": file, "arguments": options})
    return units


def fetch_catch2(work, cmake=()):
    url = "https://github.com/catchorg/Catch2.git"
    commit = "2b60af89e23d28eefc081bc930831ee9d45ea58b"  # 3.8.1
    sources, build_directory = work / "catch2", work / "catch2-build"
    subprocess.run(["git", "init", "-q", str(sources)], check=True)
    subprocess.run(["git", "-C", str(sources), "fetch", "-q", "--depth", "1", url, commit],
                   check=True)
    subprocess.run(["git", "-C", str(sources), "checkout", "-q", "FETCH_HEAD"], check=True)
    # Its sources need a header that CMake writes; none of them is compiled here.
    logged(work / "catch2.log", "cannot configure Catch2",
           ["cmake", "-S", str(sources), "-B", str(build_directory), *cmake,
            "-DCMAKE_BUILD_TYPE=Release", "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON"])
    # Its sources look alike: half of them leaves the time for more repetitions.
    return {"origin": url, "digest": "commit " + commit,
            "units": half_of(build_directory / "compile_commands.json")}


# ---- Revisions ----------------------------------------------------------------------------------

def git(repository, *arguments, **more):
    return subprocess.run(["git", "-C", str(repository), *arguments], check=True,
                          stdout=subprocess.PIPE, **more).stdout


def commit_of(repository, name):
    try:
        return git(repository, "rev-parse", "--verify", "--quiet", "--end-of-options",
                   name + "^{commit}", stderr=subprocess.DEVNULL).decode().strip()
    except subprocess.CalledProcessError:
        return None


def located(name, repository=REPOSITORY):
    """Where the revision of a name is, the repository or a directory, and its commit."""
    # A clone keeps under origin/ the branches that nobody checked out in it.
    for place, revision in ((repository, name), (repository, "origin/" + name), (name, "HEAD")):
        if sha := commit_of(place, revision):
            return place, sha
    sys.exit(f"{name} is neither a revision of {repository} nor a directory of its sources")


def check(name, out, repository=REPOSITORY):
    """Ends the command, before it writes anything, on a name that it cannot measure."""
    place, _ = located(name, repository)
    if place == repository:
        return
    root = Path(git(place, "rev-parse", "--show-toplevel").decode().strip())
    # Its new files are measured too.
    if out.is_relative_to(root) and subprocess.run(
            ["git", "-C", str(root), "check-ignore", "-q", str(out)]).returncode != 0:
        sys.exit(f"{out} lies among the sources to measure, and git does not ignore it")


def local_changes(directory):
    # Each new file by its name, whatever the user's settings.
    return git(directory, "status", "--porcelain",
               "--untracked-files=all").decode().splitlines()


def last_release(name, repository=REPOSITORY):
    """The last release before a revision, or the one that local changes start from."""
    place, sha = located(name, repository)
    start = sha if place != repository and local_changes(place) else sha + "^"
    try:
        return git(place, "describe", "--tags", "--abbrev=0", "--match", "v*", start,
                   stderr=subprocess.DEVNULL).decode().strip()
    except subprocess.CalledProcessError:
        sys.exit(f"no release before {name}: give --base")


def digest_of(directory):
    """One digest for the names and the contents of every file of a directory."""
    whole = hashlib.sha256()
    for path in sorted(directory.rglob("*")):
        if path.is_file():
            whole.update(f"{path.relative_to(directory)}\0{sha256(path)}\n".encode())
    return whole.hexdigest()


def sources_of(name, directory, repository=REPOSITORY):
    """Writes the sources of a revision into the directory, and says which they are. The name of a
    directory stands for its sources as they are, with the changes that are not committed."""
    place, sha = located(name, repository)
    modified = []
    if place == repository:
        directory.mkdir(parents=True)
        with tarfile.open(fileobj=io.BytesIO(git(repository, "archive", sha))) as archive:
            archive.extractall(directory, filter="data")
    else:
        root = Path(git(name, "rev-parse", "--show-toplevel").decode().strip())
        modified = local_changes(root)
        for path in git(root, "ls-files", "-z", "--cached", "--others",
                        "--exclude-standard").decode().split("\0"):
            if (root / path).is_file():
                (directory / path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(root / path, directory / path)
    return {"name": name, "sha": sha, "digest": digest_of(directory), "modified": modified}


def build(sources, directory, log, jobs, cmake=()):
    """Builds the measuring program against the sources of a revision, and says with what."""
    # CMake keeps the last value of a variable: what tells the revisions apart comes last.
    logged(log, f"cannot build {sources}",
           ["cmake", "-S", str(REPOSITORY / "bench/compile_time"), "-B", str(directory), *cmake,
            "-DCMAKE_BUILD_TYPE=Release", f"-DCORETRACE_COMPILER_DIR={sources}"],
           ["cmake", "--build", str(directory), "--target", "compile_all", "--parallel",
            str(jobs)])
    toolchain = json.loads((directory / "toolchain.json").read_text())
    # A toolchain file, among others, has the last word on any variable.
    used = Path(toolchain.pop("compilerlib")).resolve()
    if not used.is_relative_to(sources.resolve()):
        sys.exit(f"{directory} was built from {used}, not from {sources}")
    return directory / "compile_all", toolchain


def clang_of(program, tools, directory):
    """The Clang that a program holds, as it names it in a module that it gives."""
    source = directory / "probe.c"
    source.write_text("int probe;\n")
    run = measure(program, [{"file": str(source), "arguments": []}], "project", 1,
                  directory / "probe")
    if not run.get("sources", [{}])[0].get("ok"):
        sys.exit(f"{program} does not compile one line of C: {run}")
    text = subprocess.run([str(tools / "llvm-dis"), str(directory / "probe/0.bc"), "-o", "-"],
                          check=True, stdout=subprocess.PIPE, text=True).stdout
    return re.search(r'!"([^"]*clang version [^"]*)"', text)[1]


def machine():
    processor = platform.processor()
    if sys.platform == "darwin":
        processor = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], check=True,
                                   stdout=subprocess.PIPE, text=True).stdout.strip()
    elif found := re.search(r"^model name\s*: (.*)", Path("/proc/cpuinfo").read_text(), re.M):
        processor = found[1]
    return {"system": platform.platform(), "processor": processor, "cpus": os.cpu_count(),
            "python": platform.python_version()}


# ---- Runs ---------------------------------------------------------------------------------------

def measure(program, units, options, threads, directory):
    """Compiles the units once, in a directory that keeps nothing of the run before."""
    shutil.rmtree(directory, ignore_errors=True)
    directory.mkdir(parents=True)
    commands = directory / "commands.txt"
    commands.write_text("".join("\t".join([
        *unit["arguments"], *OPTIONS[options], "-emit-llvm", "-c", unit["file"], "-o",
        str(directory / f"{index}.bc")]) + "\n" for index, unit in enumerate(units)))
    ran = subprocess.run([str(program), str(commands), str(threads), str(directory)],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         errors="replace")
    if ran.returncode != 0:
        # From its start: the message of an assertion comes before the stack.
        return {"exit": ran.returncode, "error": ran.stdout.strip()[:4000]}
    whole, *each = [line.split() for line in (directory / "result.txt").read_text().splitlines()]
    sources = []
    for index, (ok, seconds) in enumerate(each):
        bitcode = directory / f"{index}.bc"
        diagnostics = (directory / f"{index}.txt").read_text(errors="replace")
        sources.append({"ok": ok == "1", "seconds": float(seconds),
                        "bitcode": sha256(bitcode) if bitcode.exists() else None,
                        "diagnostics": diagnostics})
    return {"exit": 0, "seconds": float(whole[0]), "cpu": float(whole[1]),
            "peak_kib": int(whole[2]), "sources": sources}


def configurations(quick):
    """The corpus, the options and the threads of each measure."""
    return [[corpus, options, threads] for corpus in ("lua", "sqlite", "catch2")
            for options in OPTIONS for threads in (1, 2)
            # SQLite is one source: it cannot use two threads.
            if corpus != "sqlite" or (threads == 1 and not quick)]


def turns(repetition):
    """The sides in turns: over three repetitions, each runs once at each place."""
    first = repetition % len(SIDES)
    return SIDES[first:] + SIDES[:first]


def compare_outputs(results, corpus, options, kept):
    """Compares the modules in kept/base and kept/head, and leaves there those that differ."""
    differ = False
    for index, unit in enumerate(results["corpora"][corpus]["units"]):
        base, head = (kept / side / f"{index}.bc" for side in ("base", "head"))
        if not base.exists() or not head.exists():
            continue  # A source that does not compile is a problem of its own.
        found = compile_report.compare_modules(Path(results["toolchain"]["base"]["tools"]), base,
                                               head)
        results["outputs"].append({"corpus": corpus, "options": options, "file": unit["file"],
                                   **found})
        for path in (base, head):
            if found["kind"] == "same":
                path.unlink()
            else:
                path.rename(path.with_name(Path(unit["file"]).name + ".bc"))
                differ = True
    if not differ:
        shutil.rmtree(kept)


def measure_all(results, programs, out, save):
    """Adds every run to the results, saved after each one: what is measured is never lost."""
    run_directory = out / "work/run"
    count = results["repetitions"]
    for repetition in range(count):
        for corpus, options, threads in results["configurations"]:
            for side in turns(repetition):
                run = measure(programs["head" if side == "head" else "base"],
                              results["corpora"][corpus]["units"], options, threads, run_directory)
                results["runs"].append({"corpus": corpus, "options": options, "threads": threads,
                                        "repetition": repetition, "side": side, **run})
                save()
                print(f"{repetition + 1}/{count} {corpus}, {options}, {threads} thread(s), {side}:",
                      f"{run['seconds']:.2f} s" if "seconds" in run else run["error"], flush=True)
                # The first repetition runs the head last: both modules are there to compare.
                if repetition == 0 and threads == 1 and side in programs:
                    kept = out / "bitcode" / f"{corpus}-{options}"
                    kept.mkdir(parents=True, exist_ok=True)
                    run_directory.rename(kept / side)
                    if side == "head":
                        compare_outputs(results, corpus, options, kept)


# ---- Command ------------------------------------------------------------------------------------

def save(out, results):
    """Replaces results.json at once: an interruption leaves the former one whole."""
    (out / "results.new").write_text(json.dumps(results, indent=1))
    os.replace(out / "results.new", out / "results.json")


def write_report(out, results):
    """Writes what the runs say, and returns the exit code of the command."""
    results["problems"] = compile_report.problems(results)
    results["comparisons"] = compile_report.summarize(results)
    results["diagnostics"] = compile_report.compare_diagnostics(results)
    save(out, results)
    report = compile_report.markdown(results)
    (out / "report.md").write_text(report, encoding="utf-8")
    print(report.split("## Performance")[0] + f"See {out / 'report.md'}")
    return 1 if results["problems"] else 0


def run_command(options, out, command):
    if out.exists() and any(out.iterdir()):
        sys.exit(f"{out} is not empty: what it holds could pass for the results of this command")
    names = {"base": options.base or last_release(options.head), "head": options.head}
    for name in names.values():
        check(name, out)
    out.mkdir(parents=True, exist_ok=True)
    work = out / "work"
    revisions = {side: sources_of(name, work / side / "sources") for side, name in names.items()}
    programs, toolchain = {}, {}
    for side in ("base", "head"):
        if revisions[side]["modified"]:  # No commit holds them.
            shutil.make_archive(str(out / f"{side}-sources"), "gztar", work / side / "sources")
        print(f"building the {side}, {revisions[side]['sha']}", flush=True)
        programs[side], toolchain[side] = build(work / side / "sources", work / side / "build",
                                                out / f"{side}.log", options.jobs, options.cmake)
        toolchain[side]["clang"] = clang_of(programs[side], Path(toolchain[side]["tools"]), work)
    corpora = {"lua": fetch_lua(work), "catch2": fetch_catch2(work, options.cmake)}
    if options.quick:
        for corpus in corpora.values():
            corpus["units"] = corpus["units"][:6]
    else:
        corpora["sqlite"] = fetch_sqlite(work)
    results = {"schema": 1, "command": command, "machine": machine(), **revisions,
               "started": datetime.datetime.now(datetime.timezone.utc).isoformat(" ", "seconds"),
               "toolchain": toolchain, "corpora": corpora, "options": OPTIONS,
               "configurations": configurations(options.quick),
               "repetitions": 1 if options.quick else options.repetitions, "runs": [],
               "outputs": []}
    try:
        measure_all(results, programs, out, lambda: save(out, results))
    except (KeyboardInterrupt, OSError, subprocess.CalledProcessError) as error:
        results["stopped"] = str(error) or "interrupted"
    code = write_report(out, results)
    if code == 0:
        shutil.rmtree(work)
    return code


def report_command(out):
    try:
        results = json.loads((out / "results.json").read_text())
    except FileNotFoundError:
        sys.exit(f"no results in {out}")
    return write_report(out, results)


def main(arguments):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("--base", help="the last release before the head when it is not given")
    run.add_argument("--head", default=".", help="the current directory when it is not given")
    run.add_argument("--repetitions", type=int, default=9,
                     help="a multiple of 3, for each side to run as often at each place")
    run.add_argument("--quick", action="store_true")
    run.add_argument("--jobs", type=int, default=os.cpu_count(), help="for the builds only")
    run.add_argument("--cmake", action="append", default=[], metavar="ARGUMENT")
    for command in (run, commands.add_parser("report")):
        command.add_argument("--out", required=True, type=Path)
    options = parser.parse_args(arguments)
    out = options.out.resolve()
    if options.command == "report":
        return report_command(out)
    if options.repetitions < 1 or options.repetitions % len(SIDES):
        parser.error("--repetitions takes a multiple of 3, for the turns to be even")
    if reserved := RESERVED.search(" ".join(options.cmake)):
        parser.error(f"--cmake cannot set {reserved[1]}: the comparison does")
    return run_command(options, out, shlex.join(["compile_time.py", *arguments]))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
