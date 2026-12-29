#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Measures compilerlib's compilations outside instrumentation, with bench/compilation's program.

  compilation.py corpus lua|sqlite --src DIR --out FILE [--argument=ARG ...]
  compilation.py corpus analyzer|catch2 --root DIR --build DIR --out FILE [--argument=ARG ...]
  compilation.py run --campaign NAME --out DIR --bench NAME=PATH [--bench ...]
                     [--corpus NAME=FILE ...] [--reps N] [--iterations N] [--limit N]
                     [--deadline-min M] [--pch DIR] [--clang NAME=PATH ...]
  compilation.py report --out DIR

A corpus is a compile database of absolute directories and files, with the arguments
coretrace-stack-analyzer keeps of each command: no compiler, output, dependency file or source.
lua: the sources of Lua with the options of its makefile; sqlite: the amalgamation, -O2;
analyzer: the analyzer's own sources, as its build directory compiles them; catch2: likewise
those of Catch2's library, a C++ project that has nothing to do with LLVM. Each --argument is
added to every command, as the target and the code model that builds of Clang choose differently.
The first --bench is the reference; each campaign writes its runs under DIR/<campaign>:

  b0  every --bench (versions of compilerlib) in the three modes file, bitcode and module:
      noise (a version against another build of itself) and regressions (against another one)
  b1  the cost of one compilation of a small source, step by step (compile_bench fixed): Clang's
      driver and -cc1 job in this process, compilerlib in each mode, the same as processes;
      one-shot processes; with strace, the system calls and temporary files of one compilation
  b2  the three modes up to a module the host can use, compilation, writing, reading and parsing
      timed apart, then three passes of the consumer's stand-in, and the heap the contexts
      hold once their modules are gone; the module mode as compiled, without its dead
      constants and cloned; then compile_bench check, which compares what the modes give
  b3  -ftime-trace, apart from the reference runs: the phases of the compilations
  b4  the three modes at 1, 2 and 4 threads: throughput, efficiency, memory
  b5  exploratory: debug information (-g, -gline-tables-only, -g0) and value names
  b6  why the roundtrip loads faster, at 1 and 2 threads: file, the analyzer's mode, and
      bitcode as they are; bitcode with the AST kept while the backend runs, then with the
      freed memory kept for the next source (glibc's settings as one experiment); the
      roundtrip. System time and page faults tell the causes apart
  b7a  precompiled headers, at 1 and 2 threads: file as it is, then with each plan of
      scripts/bench/pch.py in --pch DIR/<corpus>, the making of the headers part of the load
  b7b-clang  builds of one version of LLVM, one process per source, 1 and 2 at a time: the clang
      of each --clang on the same -cc1 jobs
  b7b-lib  the same builds under compilerlib, at 1 and 2 threads: one --bench linked with each
  b9-consumers  the same again, for our own build of LLVM (scripts/bench/llvm_pgo.sh)
  b9-peak  the same at 1 thread only, with many repetitions, for a peak that two runs of one build
      place 49 MiB apart: SQLite's

The configurations rotate from one repetition to the next. Past the deadline, no run starts.
Except for b1, the command then fails if the results are not whole, and keeps them: a run or a
source missing, a run that crashed, a compilation that failed, a digest missing, or two
configurations that must give the same bitcode and do not.
The report gives medians over the repetitions, with their minimum and maximum; every
difference it gives compares medians, but those of b6 and after, which pair two runs of one
repetition.
"""

import argparse
import glob
import json
import os
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import tarfile
import time
from pathlib import Path

MODES = ["file", "bitcode", "module"]
# b6: as many as its configurations, so that each runs once at each place of the rotation.
DEFAULT_REPS = {"b0": 6, "b1": 6, "b2": 6, "b3": 3, "b4": 6, "b5": 3, "b6": 10, "b7a": 10,
                "b7b-clang": 10, "b7b-lib": 8, "b9-consumers": 8, "b9-peak": 120}
FIXED_KINDS = ["driver", "cc1", "compile-file", "compile-bitcode", "compile-module",
               "spawn-true", "spawn-cc1", "spawn-driver"]
ONE_SHOT_KINDS = ["compile-file", "compile-bitcode", "compile-module", "spawn-driver"]
TRACED_KINDS = ["driver", "cc1", "compile-file", "compile-bitcode", "compile-module"]
FIXED_SOURCES = {
    "empty.c": "int f(void) { return 0; }\n",
    "cstdio.cpp": "#include <cstdio>\nint main() { std::puts(\"x\"); }\n",
}
TRACE_DIR = "@TRACE_DIR@"
PCH_DIR = "@PCH_DIR@"
PCH_PLANS = [("true prefixes", "prefix"),
             ("true prefixes, templates instantiated", "prefix-instantiated"),
             ("strict", "strict"), ("strict, templates instantiated", "strict-instantiated"),
             ("common, templates instantiated", "common-instantiated")]
# The -ftime-trace totals the report shows, nested as the comments say.
PHASES = ["Frontend", "Source", "ParseClass", "ParseFunctionDefinition", "InstantiateClass",
          "InstantiateFunction", "PerformPendingInstantiations", "CodeGen Function", "DebugType",
          "Backend", "Optimizer", "BitcodeWriterPass"]
PHASE_NOTES = {
    "Source": "in Frontend: time inside included files, nested parsing included",
    "CodeGen Function": "in Frontend: LLVM IR generated, function by function",
    "DebugType": "in Frontend: debug information of types",
    "Optimizer": "in Backend: the optimization pipeline of the -O level",
    "BitcodeWriterPass": "in Backend: the bitcode written",
}


# ---- Corpora ------------------------------------------------------------------------------

def strip_command(args, directory, file):
    """What CompileCommands.cpp of coretrace-stack-analyzer keeps of a command."""
    start = 0
    while start < len(args) and not args[start].startswith(("-", "@")):
        start += 1
    args = args[start:]
    kept, i = [], 0
    while i < len(args):
        arg = args[i]
        if arg in ("-o", "--output", "-MF", "-MT", "-MQ"):
            i += 2
            continue
        if (len(arg) > 2 and arg.startswith("-o")) or \
                (len(arg) > 3 and arg.startswith(("-MF", "-MT", "-MQ"))) or \
                arg in ("-M", "-MM", "-MD", "-MMD", "-MG", "-MP"):
            i += 1
            continue
        kept.append(arg)
        i += 1
    target = os.path.normpath(os.path.join(directory, file))
    for i, arg in enumerate(kept):
        if not arg.startswith("-") and os.path.normpath(os.path.join(directory, arg)) == target:
            del kept[i]
            break
    return kept


def corpus_command(options):
    entries = []
    if options.name == "lua":
        src = os.path.abspath(options.src)
        # The options of Lua's makefile, for Linux.
        for path in sorted(glob.glob(os.path.join(src, "*.c"))):
            entries.append({"directory": src, "file": path,
                            "arguments": ["-std=gnu99", "-O2", "-Wall", "-Wextra",
                                          "-DLUA_COMPAT_5_3", "-DLUA_USE_LINUX", "-c"]})
    elif options.name == "sqlite":
        src = os.path.abspath(options.src)
        entries.append({"directory": src, "file": os.path.join(src, "sqlite3.c"),
                        "arguments": ["-O2", "-c"]})
    else:
        root = os.path.abspath(options.root)
        seen = set()
        for entry in json.load(open(os.path.join(options.build, "compile_commands.json"))):
            directory = entry["directory"]
            file = os.path.normpath(os.path.join(directory, entry["file"]))
            own = file.startswith(os.path.join(root, "src") + os.sep) or \
                file == os.path.join(root, "main.cpp")
            if not own or file in seen:
                continue
            seen.add(file)
            args = entry.get("arguments") or shlex.split(entry["command"])
            entries.append({"directory": directory, "file": file,
                            "arguments": strip_command(args, directory, entry["file"])})
        entries.sort(key=lambda entry: entry["file"])
    if not entries:
        sys.exit("no source for the corpus " + options.name)
    for entry in entries:
        entry["arguments"] += options.argument
    json.dump(entries, open(options.out, "w"), indent=1)
    print("%s: %d sources" % (options.name, len(entries)))


# ---- Runs ---------------------------------------------------------------------------------

def slug(text):
    return re.sub(r"[^A-Za-z0-9.]+", "-", text).strip("-")


def rotated(items, rep):
    shift = rep % len(items)
    return items[shift:] + items[:shift]


def at_threads(choices, *more):
    """Each (label, bench, arguments) at 1 thread, then each at 2 threads."""
    return [("%s, %d thread%s" % (label, jobs, "s" if jobs > 1 else ""), bench,
             args + ["--jobs", str(jobs), *more]) for jobs in (1, 2)
            for label, bench, args in choices]


def campaign_configs(campaign, benches, clangs=()):
    """(label, bench, arguments of compile_bench load) of each configuration measured."""
    reference = benches[0][1]
    if campaign == "b0":
        return [("%s %s" % (name, mode), path, ["--mode", mode])
                for name, path in benches for mode in MODES]
    if campaign == "b2":
        choices = [("file", ["--mode", "file"]), ("bitcode", ["--mode", "bitcode"]),
                   ("module", ["--mode", "module"]), ("roundtrip", ["--mode", "roundtrip"]),
                   ("module, dead constants removed",
                    ["--mode", "module", "--treatment", "dead-constants"]),
                   ("module, cloned", ["--mode", "module", "--treatment", "clone"])]
        return [(label, reference, args + ["--consumer", "--consumer-passes", "3"])
                for label, args in choices]
    if campaign == "b3":
        return [("bitcode", reference, ["--mode", "bitcode"]),
                ("bitcode, -ftime-trace", reference,
                 ["--mode", "bitcode", "--time-trace-dir", TRACE_DIR])]
    if campaign == "b4":
        return [("%s, %d thread%s" % (mode, jobs, "s" if jobs > 1 else ""), reference,
                 ["--mode", mode, "--jobs", str(jobs)]) for mode in MODES for jobs in (1, 2, 4)]
    if campaign == "b5":
        choices = [("-g, names kept", []),
                   ("-g, names discarded", ["--discard-value-names"]),
                   ("-gline-tables-only, names kept", ["--debug", "-gline-tables-only"]),
                   ("-gline-tables-only, names discarded",
                    ["--debug", "-gline-tables-only", "--discard-value-names"]),
                   ("-g0, names kept", ["--debug", "-g0"]),
                   ("-g0, names discarded", ["--debug", "-g0", "--discard-value-names"])]
        return [(label, reference, ["--mode", "bitcode", "--consumer"] + args)
                for label, args in choices]
    if campaign == "b6":
        choices = [("file", ["--mode", "file"]),
                   ("bitcode", ["--mode", "bitcode"]),
                   ("bitcode with the AST kept", ["--mode", "bitcode", "--keep-ast"]),
                   ("bitcode with the heap kept", ["--mode", "bitcode", "--keep-heap"]),
                   ("roundtrip", ["--mode", "roundtrip"])]
        return at_threads([(label, reference, args) for label, args in choices],
                          "--consumer", "--consumer-passes", "3")
    if campaign == "b7a":
        plans = [(label, ["--pch", "%s/%s.json" % (PCH_DIR, plan)]) for label, plan in PCH_PLANS]
        return at_threads([(label, reference, ["--mode", "file"] + args)
                           for label, args in [("file", [])] + plans])
    if campaign == "b7b-clang":
        return at_threads([("clang of " + name, reference, ["--mode", "process", "--clang", path])
                           for name, path in clangs])
    if campaign in ("b7b-lib", "b9-consumers", "b9-peak"):
        configs = at_threads([("compilerlib on " + name, path, ["--mode", "file"])
                              for name, path in benches])
        return configs[:len(benches)] if campaign == "b9-peak" else configs
    raise SystemExit("unknown campaign " + campaign)


def run_process(command, rundir, env_tmp, check=True, more_env=None):
    """Runs command with its own temporary directory; returns when it started, wall and CPU
    seconds, peak RSS, page faults and exit code, those of its own processes included. An error
    ends the campaign, unless check is False."""
    env = dict(os.environ, TMPDIR=env_tmp + "/", **(more_env or {}))
    with open(os.path.join(rundir, "stdout.txt"), "wb") as out, \
            open(os.path.join(rundir, "stderr.txt"), "wb") as err:
        start = time.monotonic()
        process = subprocess.Popen(command, stdout=out, stderr=err, env=env)
        _, status, usage = os.wait4(process.pid, 0)
        wall = time.monotonic() - start
    code = os.waitstatus_to_exitcode(status)
    if check and code != 0:
        tail = open(os.path.join(rundir, "stderr.txt"), errors="replace").read()[-2000:]
        raise SystemExit("%s exited with %d:\n%s" % (command[:2], code, tail))
    return {"start": start, "wall": wall, "user": usage.ru_utime, "system": usage.ru_stime,
            "minor_faults": usage.ru_minflt, "maxrss_kib": usage.ru_maxrss, "exit": code}


def fresh_dir(path):
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(os.path.join(path, "tmp"))
    return path


def included_seconds(events):
    """Time inside included files: the union of the trace's Source intervals.

    LLVM 20 opens Source as an asynchronous event and leaves out of its "Total Source"
    every inclusion that ends while another scope is open, as most C headers do. The
    trace keeps no event shorter than its granularity, 500 us unless set otherwise."""
    opened, intervals = {}, []
    for event in events:
        if event.get("name") != "Source":
            continue
        key = (event.get("pid"), event.get("tid"), event.get("id"))
        if event.get("ph") == "b":
            opened[key] = event["ts"]
        elif event.get("ph") == "e" and key in opened:
            intervals.append((opened.pop(key), event["ts"]))
    total = covered = 0
    for begin, end in sorted(intervals):
        begin = max(begin, covered)
        if end > begin:
            total += end - begin
            covered = end
    return total / 1e6


def phases_of(trace_dir):
    """Sums the -ftime-trace totals of every source, in seconds."""
    totals = {}
    for path in glob.glob(os.path.join(trace_dir, "*.json")):
        events = json.loads(Path(path).read_text())["traceEvents"]
        for event in events:
            name = event.get("name", "")
            if name.startswith("Total ") and name != "Total Source":
                totals[name[6:]] = totals.get(name[6:], 0) + event["dur"] / 1e6
        totals["Source"] = totals.get("Source", 0) + included_seconds(events)
    return totals


def limited_compdb(path, limit, out_dir):
    if not limit:
        return path
    entries = json.load(open(path))[:limit]
    limited = os.path.join(out_dir, "limited-" + os.path.basename(os.path.dirname(path)) +
                           "-" + os.path.basename(path))
    json.dump(entries, open(limited, "w"), indent=1)
    return limited


def run_load_campaign(options, out, benches, clangs, corpora, deadline):
    configs = campaign_configs(options.campaign, benches, clangs)
    for rep in range(options.reps):
        for corpus, compdb in corpora:
            for label, bench, args in rotated(configs, rep):
                if time.monotonic() > deadline:
                    print("deadline reached: no further run")
                    return
                rundir = fresh_dir(os.path.join(out, corpus, slug(label), "rep%d" % rep))
                traces = os.path.join(rundir, "traces")
                command = [bench, "load", "--compdb", compdb, "--tmp",
                           os.path.join(rundir, "tmp"), "--out",
                           os.path.join(rundir, "result.json")]
                command += [traces if arg == TRACE_DIR else
                            arg.replace(PCH_DIR, os.path.join(options.pch, corpus))
                            for arg in args]
                if TRACE_DIR in args:
                    os.makedirs(traces)
                # The other runs still tell something when one crashes.
                meta = run_process(command, rundir, os.path.join(rundir, "tmp"), check=False)
                meta.update({"campaign": options.campaign, "corpus": corpus, "config": label,
                             "rep": rep, "command": command[1:]})
                json.dump(meta, open(os.path.join(rundir, "meta.json"), "w"))
                if meta["exit"] != 0:
                    print("%s rep %d %-8s %-38s exited with %d" % (
                        options.campaign, rep, corpus, label, meta["exit"]), flush=True)
                    continue
                if TRACE_DIR in args:
                    json.dump(phases_of(traces), open(os.path.join(rundir, "phases.json"), "w"))
                    with tarfile.open(os.path.join(rundir, "traces.tar.gz"), "w:gz") as tar:
                        tar.add(traces, arcname="traces")
                    shutil.rmtree(traces)
                shutil.rmtree(os.path.join(rundir, "tmp"), ignore_errors=True)
                result = json.load(open(os.path.join(rundir, "result.json")))
                print("%s rep %d %-8s %-38s load %7.2f s  failures %d  process %7.2f s" % (
                    options.campaign, rep, corpus, label, result["load_wall"],
                    result["failures"], meta["wall"]), flush=True)
    if options.campaign == "b2":
        for corpus, compdb in corpora:
            rundir = fresh_dir(os.path.join(out, corpus, "check"))
            run_process([benches[0][1], "check", "--compdb", compdb, "--tmp",
                         os.path.join(rundir, "tmp"), "--out",
                         os.path.join(rundir, "result.json")], rundir,
                        os.path.join(rundir, "tmp"))
            shutil.rmtree(os.path.join(rundir, "tmp"), ignore_errors=True)
            result = json.load(open(os.path.join(rundir, "result.json")))
            print("check %s: %d sources, %d mismatches" % (corpus, len(result["units"]),
                                                          result["mismatches"]), flush=True)


def problems(campaign_dir):
    """Why the results of a campaign are not whole, from what it kept."""
    spec = json.load(open(os.path.join(campaign_dir, "campaign.json")))
    found, bitcodes = [], {}
    if not any(spec["sources"].values()):
        found.append("no source")
    for label, bench, args in campaign_configs(spec["campaign"], spec["benches"],
                                               spec.get("clangs", ())):
        gives_bitcode = args[args.index("--mode") + 1] != "module"
        # What decides the bitcode of a source: compilerlib's version, the clang or the
        # precompiled headers, and the options of the IR.
        choices = (bench, "--discard-value-names" in args,
                   *(args[args.index(name) + 1] for name in ("--debug", "--pch", "--clang")
                     if name in args))
        for corpus, sources in spec["sources"].items():
            for rep in range(spec["reps"]):
                run = "%s, %s, repetition %d" % (corpus, label, rep)
                rundir = os.path.join(campaign_dir, corpus, slug(label), "rep%d" % rep)
                if not os.path.exists(os.path.join(rundir, "meta.json")):
                    found.append(run + ": no result")
                    continue
                code = json.load(open(os.path.join(rundir, "meta.json")))["exit"]
                if code != 0:
                    found.append("%s: exited with %d" % (run, code))
                    continue
                result = json.load(open(os.path.join(rundir, "result.json")))
                units = {unit["file"]: unit for unit in result["units"]}
                for source in sources:
                    unit = units.get(source)
                    if unit is None:
                        found.append("%s: %s is missing" % (run, source))
                    elif not unit["ok"]:
                        found.append("%s: %s failed: %s" % (
                            run, source, unit.get("error", "").split("\n")[0]))
                    elif gives_bitcode and not unit.get("sha256"):
                        found.append("%s: %s has no digest" % (run, source))
                    elif gives_bitcode:
                        bitcodes.setdefault((corpus, source, choices), {}).setdefault(
                            unit["sha256"], run)
    for (_, source, _), runs in bitcodes.items():
        if len(runs) > 1:
            found.append("%s has %d different bitcodes: %s" % (
                source, len(runs), "; ".join(runs.values())))
    return found


def strace_counts(command, rundir):
    """System calls by name, and temporary files created, of one traced process."""
    log = os.path.join(rundir, "strace.log")
    tmp = os.path.join(rundir, "tmp")
    run_process(["strace", "-f", "-qq", "-o", log] + command, rundir, tmp)
    calls, created = {}, 0
    start = re.compile(r"^\d+\s+(\w+)\(")
    creation = re.compile(r'^\d+\s+open(?:at)?\((?:AT_FDCWD, )?"([^"]*)", [^)]*O_CREAT')
    with open(log, errors="replace") as lines:
        for line in lines:
            match = start.match(line)
            if match:
                calls[match.group(1)] = calls.get(match.group(1), 0) + 1
            match = creation.match(line)
            if match and match.group(1).startswith(tmp):
                created += 1
    os.remove(log)
    return {"calls": calls, "temporary_files": created}


def run_fixed_campaign(options, out, benches, deadline):
    bench = benches[0][1]
    sources_dir = os.path.join(out, "sources")
    os.makedirs(sources_dir, exist_ok=True)
    for name, text in FIXED_SOURCES.items():
        Path(sources_dir, name).write_text(text)
    iterations = options.iterations or 200

    def fixed(rundir, source, kind, count):
        command = [bench, "fixed", "--source", os.path.join(sources_dir, source), "--kind", kind,
                   "--iterations", str(count), "--tmp", os.path.join(rundir, "tmp"), "--out",
                   os.path.join(rundir, "result.json")]
        return command

    for rep in range(options.reps):
        for source in FIXED_SOURCES:
            for kind in rotated(FIXED_KINDS, rep):
                if time.monotonic() > deadline:
                    print("deadline reached: no further run")
                    return
                rundir = fresh_dir(os.path.join(out, slug(source), kind, "rep%d" % rep))
                meta = run_process(fixed(rundir, source, kind, iterations), rundir,
                                   os.path.join(rundir, "tmp"))
                json.dump(meta, open(os.path.join(rundir, "meta.json"), "w"))
                seconds = json.load(open(os.path.join(rundir, "result.json")))["seconds"]
                print("b1 rep %d %-10s %-16s median %.4f s" % (
                    rep, source, kind, statistics.median(seconds[1:] or seconds)), flush=True)
            for kind in rotated(ONE_SHOT_KINDS, rep):
                rundir = fresh_dir(os.path.join(out, slug(source), "one-shot-" + kind,
                                                "rep%d" % rep))
                meta = run_process(fixed(rundir, source, kind, 1), rundir,
                                   os.path.join(rundir, "tmp"))
                json.dump(meta, open(os.path.join(rundir, "meta.json"), "w"))
    if not shutil.which("strace"):
        print("no strace: the system calls are not counted")
        return
    for source in FIXED_SOURCES:
        for kind in TRACED_KINDS:
            counts = {}
            for count in (1, 21):
                rundir = fresh_dir(os.path.join(out, slug(source), "strace-" + kind,
                                                "x%d" % count))
                counts[count] = strace_counts(fixed(rundir, source, kind, count), rundir)
            per_call = {name: (counts[21]["calls"].get(name, 0) -
                               counts[1]["calls"].get(name, 0)) / 20
                        for name in set(counts[21]["calls"]) | set(counts[1]["calls"])}
            created = (counts[21]["temporary_files"] - counts[1]["temporary_files"]) / 20
            json.dump({"per_call": per_call, "temporary_files_per_call": created},
                      open(os.path.join(out, slug(source), "strace-" + kind, "counts.json"), "w"))


def run_command(options):
    # Absolute: each compilation runs in its source's directory (-working-directory).
    out = os.path.join(os.path.abspath(options.out), options.campaign)
    os.makedirs(out, exist_ok=True)
    benches = [(name, os.path.abspath(path))
               for name, path in (item.split("=", 1) for item in options.bench)]
    corpora = [(name, os.path.abspath(path))
               for name, path in (item.split("=", 1) for item in options.corpus)]
    corpora = [(name, limited_compdb(path, options.limit, out)) for name, path in corpora]
    clangs = [item.split("=", 1) for item in options.clang]
    options.reps = options.reps or DEFAULT_REPS[options.campaign]
    json.dump({"campaign": options.campaign, "benches": benches, "clangs": clangs,
               "corpora": corpora,
               "reps": options.reps, "iterations": options.iterations, "limit": options.limit,
               "sources": {name: [entry["file"] for entry in json.load(open(path))]
                           for name, path in corpora}},
              open(os.path.join(out, "campaign.json"), "w"), indent=1)
    deadline = time.monotonic() + options.deadline_min * 60
    if options.campaign == "b1":
        run_fixed_campaign(options, out, benches, deadline)
    else:
        run_load_campaign(options, out, benches, clangs, corpora, deadline)
        found = problems(out)
        if found:
            print("\n".join(["the results are not whole:"] + found))
            sys.exit(1)


# ---- Report -------------------------------------------------------------------------------

MIB = 1024 * 1024
# What the campaigns in pairs report: the metric, its column, and the scale and digits of its
# medians.
LOAD = ("load", "load (s)", 1, 2)
CPU = ("cpu", "CPU (s)", 1, 1)
KERNEL = [("system", "system (s)", 1, 2), ("faults", "page faults (thousands)", 1e-3, 0)]
MEMORY = [("anon_loaded", "RssAnon before trim (MiB)", 1, 0),
          ("anon_trimmed", "RssAnon after trim (MiB)", 1, 0), ("peak", "peak RSS (MiB)", 1, 0)]
MEASURES = {
    "b6": [LOAD, *KERNEL, ("consumer", "analysis (s)", 1, 2),
           ("total", "load, trim and analysis (s)", 1, 2), *MEMORY],
    "b7a": [LOAD, ("headers", "making the headers (s)", 1, 2), CPU, *KERNEL, *MEMORY],
    "b7b-clang": [LOAD, CPU, *KERNEL, ("process", "largest process (MiB)", 1, 0)],
    "b7b-lib": [LOAD, CPU, *KERNEL, *MEMORY],
}
MEASURES["b9-consumers"] = MEASURES["b9-peak"] = MEASURES["b7b-lib"]


def summary(values):
    values = [value for value in values if value is not None]
    if not values:
        return None
    return statistics.median(values), min(values), max(values)


def cell(stat, scale=1.0, digits=3):
    if stat is None:
        return "-"
    median, low, high = (value * scale for value in stat)
    return "%.*f [%.*f-%.*f]" % (digits, median, digits, low, digits, high)


def change(stat, reference):
    if stat is None or reference is None or reference[0] == 0:
        return "-"
    return "%+.1f %%" % (100.0 * (stat[0] - reference[0]) / reference[0])


def paired_cell(runs, reference, key):
    """How two configurations differ, from the runs of the same repetition: the median of the
    differences, their extremes, and how many have the sign of the median."""
    others = {run["rep"]: run[key] for run in reference}
    differences = [100.0 * (run[key] - others[run["rep"]]) / others[run["rep"]] for run in runs
                   if run[key] is not None and others.get(run["rep"])]
    if not differences:
        return "-"
    median, low, high = summary(differences)
    agreeing = sum(1 for difference in differences if difference * median > 0)
    return "%+.1f %% [%+.1f to %+.1f] %d/%d" % (median, low, high, agreeing, len(differences))


def heap(snapshot, key):
    if not snapshot or "arena_system_bytes" not in snapshot:
        return None
    free = snapshot["arena_free_fast_bytes"] + snapshot["arena_free_rest_bytes"]
    if key == "in_use":
        return (snapshot["arena_system_bytes"] - free + snapshot["mmap_bytes"]) / MIB
    return free / MIB


def load_metrics(rundir):
    result = json.load(open(os.path.join(rundir, "result.json")))
    meta = json.load(open(os.path.join(rundir, "meta.json")))
    units = result["units"]
    ok = [unit for unit in units if unit["ok"]]
    compiles = sorted(unit["compile"] for unit in ok)

    def total(field):
        return sum(unit[field] for unit in ok)

    def rss(snapshot):
        value = result.get(snapshot, {}).get("RssAnon_kib")
        return None if value is None else value / 1024

    metrics = {
        "rep": meta["rep"], "load": result["load_wall"], "compile": total("compile"),
        "serialize": total("serialize"), "write": total("write"), "read": total("read"),
        "parse": total("parse"), "cleanup": total("cleanup"), "treatment": total("treatment"),
        "cpu": result["load_cpu_user"] + result["load_cpu_system"],
        "system": result["load_cpu_system"], "faults": result.get("load_minor_faults"),
        "consumer": result.get("consumer_wall"), "headers": result.get("headers_wall"),
        "process": (result.get("largest_process_kib") or 0) / 1024 or None,
        "total": result["load_wall"] + result.get("trim_wall", 0) + result.get("consumer_wall", 0),
        "anon_loaded": rss("memory_loaded"), "anon_trimmed": rss("memory_trimmed"),
        "anon_consumed": rss("memory_consumed"), "anon_released": rss("memory_released"),
        "heap_in_use": heap(result.get("memory_loaded"), "in_use"),
        "heap_free": heap(result.get("memory_loaded"), "free"),
        "heap_contexts": heap(result.get("memory_contexts_only"), "in_use"),
        "arenas": result.get("memory_loaded", {}).get("arenas"),
        "peak": meta["maxrss_kib"] / 1024, "bytes": total("bytes") / MIB,
        "p50": statistics.median(compiles) if compiles else None,
        "p95": compiles[min(len(compiles) - 1, int(0.95 * len(compiles)))] if compiles else None,
        "max": compiles[-1] if compiles else None,
        "failures": result["failures"], "units": len(units),
        "dead": sum(unit.get("dead_constant_uses", 0) for unit in ok),
        "digests": {unit["file"]: unit.get("sha256") for unit in ok},
    }
    if os.path.exists(os.path.join(rundir, "phases.json")):
        metrics["phases"] = json.load(open(os.path.join(rundir, "phases.json")))
    return metrics


def collect(campaign_dir):
    """{corpus: {config label: [metrics of each repetition]}}, in the order of the configs."""
    found = {}
    for meta_path in sorted(glob.glob(os.path.join(campaign_dir, "*", "*", "rep*", "meta.json"))):
        meta = json.load(open(meta_path))
        if "corpus" not in meta or meta["exit"] != 0:
            continue
        found.setdefault(meta["corpus"], {}).setdefault(meta["config"], []).append(
            load_metrics(os.path.dirname(meta_path)))
    return found


def table(lines, header, rows):
    lines.append("| " + " | ".join(header) + " |")
    lines.append("|" + "---|" * len(header))
    for row in rows:
        lines.append("| " + " | ".join(row) + " |")
    lines.append("")


def stat_of(runs, key, transform=None):
    values = [run.get(key) for run in runs]
    if transform:
        values = [transform(value) for value in values if value is not None]
    return summary(values)


def report_load(lines, campaign, found, configs):
    labels = [label for label, _, _ in configs]
    for corpus, by_config in found.items():
        reference_label = labels[0]
        lines.append("#### %s, %s" % (campaign, corpus))
        lines.append("")
        rows = []
        reference = by_config.get(reference_label, [])
        if campaign == "b4":
            header = ["configuration", "runs", "load (s)", "vs 1 thread", "efficiency",
                      "CPU (s)", "RssAnon loaded (MiB)", "peak RSS (MiB)", "failures"]
        elif campaign == "b0":
            header = ["configuration", "runs", "load (s)", "vs the same mode of " +
                      reference_label.split()[0], "compile (s)", "parse (s)", "consumer (s)",
                      "bitcode (MiB)", "compile p50/p95/max (s)", "RssAnon loaded (MiB)",
                      "peak RSS (MiB)", "failures"]
        elif campaign == "b2":
            header = ["configuration", "runs", "load (s)", "vs " + reference_label,
                      "compile (s)", "serialize (s)", "write (s)", "read (s)", "parse (s)",
                      "treatment (s)", "consumer (s)", "vs " + reference_label,
                      "RssAnon loaded (MiB)", "heap in use (MiB)", "heap free (MiB)", "arenas",
                      "heap of the contexts alone (MiB)",
                      "RssAnon trimmed (MiB)", "peak RSS (MiB)", "dead constant uses",
                      "failures"]
        else:
            header = ["configuration", "runs", "load (s)", "vs " + reference_label,
                      "compile (s)", "parse (s)", "consumer (s)", "bitcode (MiB)",
                      "compile p50/p95/max (s)", "RssAnon loaded (MiB)", "peak RSS (MiB)",
                      "failures"]
        for label in labels:
            runs = by_config.get(label)
            if not runs:
                continue
            if campaign == "b0":
                # Each mode against the same mode of the reference version.
                reference = by_config.get(
                    labels[0].split()[0] + " " + label.split()[-1], [])
            load = stat_of(runs, "load")
            if campaign == "b4":
                mode = label.split(",")[0]
                single = by_config.get(mode + ", 1 thread", [])
                single_load = stat_of(single, "load")
                jobs = int(label.split(", ")[1].split()[0])
                speedup = single_load[0] / load[0] if single_load and load else None
                rows.append([label, str(len(runs)), cell(load), change(load, single_load),
                             "-" if speedup is None else "%.2f" % (speedup / jobs),
                             cell(stat_of(runs, "cpu"), digits=1),
                             cell(stat_of(runs, "anon_loaded"), digits=0),
                             cell(stat_of(runs, "peak"), digits=0),
                             str(max(run["failures"] for run in runs))])
            elif campaign == "b2":
                rows.append([label, str(len(runs)), cell(load),
                             change(load, stat_of(reference, "load")),
                             cell(stat_of(runs, "compile")), cell(stat_of(runs, "serialize")),
                             cell(stat_of(runs, "write")), cell(stat_of(runs, "read")),
                             cell(stat_of(runs, "parse")), cell(stat_of(runs, "treatment")),
                             cell(stat_of(runs, "consumer")),
                             change(stat_of(runs, "consumer"), stat_of(reference, "consumer")),
                             cell(stat_of(runs, "anon_loaded"), digits=0),
                             cell(stat_of(runs, "heap_in_use"), digits=0),
                             cell(stat_of(runs, "heap_free"), digits=0),
                             cell(stat_of(runs, "arenas"), digits=0),
                             cell(stat_of(runs, "heap_contexts"), digits=0),
                             cell(stat_of(runs, "anon_trimmed"), digits=0),
                             cell(stat_of(runs, "peak"), digits=0),
                             str(max(run["dead"] for run in runs)),
                             str(max(run["failures"] for run in runs))])
            else:
                latency = "%s / %s / %s" % tuple(
                    "-" if s is None else "%.2f" % s[0]
                    for s in (stat_of(runs, "p50"), stat_of(runs, "p95"), stat_of(runs, "max")))
                rows.append([label, str(len(runs)), cell(load),
                             change(load, stat_of(reference, "load")),
                             cell(stat_of(runs, "compile")), cell(stat_of(runs, "parse")),
                             cell(stat_of(runs, "consumer")),
                             cell(stat_of(runs, "bytes"), digits=1), latency,
                             cell(stat_of(runs, "anon_loaded"), digits=0),
                             cell(stat_of(runs, "peak"), digits=0),
                             str(max(run["failures"] for run in runs))])
        table(lines, header, rows)
        if campaign == "b0":
            report_digests(lines, by_config)
        if campaign == "b3":
            report_phases(lines, by_config)


def report_problems(lines, campaign_dir):
    found = problems(campaign_dir)
    if found:
        lines += ["**The results are not whole, nor to be compared: %d problems.**" % len(found),
                  "", *("- " + problem for problem in found[:20]), ""]
    else:
        lines += ["Every run and source is there, no compilation failed, and the configurations "
                  "that must give the same bitcode do.", ""]


def report_pairs(lines, campaign, found, configs):
    measures = MEASURES[campaign]
    columns = [column for _, column, _, _ in measures]
    names = list(dict.fromkeys(label.rsplit(", ", 1)[0] for label, _, _ in configs))
    # What the others are compared with. b6: file is what the analyzer uses, and its other
    # configurations change one thing in bitcode. b7a: file. The builds: each with those before.
    references = {"b6": ["file", "bitcode"], "b7a": ["file"]}.get(campaign, names[:-1])
    for corpus, by_config in found.items():
        lines += ["#### %s, %s" % (campaign, corpus), ""]
        rows = []
        for label, _, _ in configs:
            runs = by_config.get(label, [])
            if runs:
                rows.append([label, str(len(runs))] +
                            [cell(stat_of(runs, key), scale, digits)
                             for key, _, scale, digits in measures] +
                            [str(max(run["failures"] for run in runs))])
        table(lines, ["configuration", "runs"] + columns + ["failures"], rows)
        for against in references:
            compared = names if campaign == "b6" else names[names.index(against):]
            rows = []
            for label, _, _ in configs:
                name, threads = label.rsplit(", ", 1)
                reference = by_config.get("%s, %s" % (against, threads), [])
                if name in compared and name != against and label in by_config:
                    rows.append([label] + [paired_cell(by_config[label], reference, key)
                                           for key, _, _, _ in measures])
            lines += ["Against %s at the same number of threads, in pairs of the same repetition: "
                      "median of the differences [extremes], and how many repetitions have the "
                      "sign of the median:" % against, ""]
            table(lines, ["configuration"] + columns, rows)


def report_digests(lines, by_config):
    """Whether every version and repetition gave the same bitcode for each source."""
    digests = {}
    for label, runs in by_config.items():
        if label.endswith(" module"):
            continue
        for run in runs:
            for file, digest in run["digests"].items():
                digests.setdefault(file, set()).add(digest)
    differing = sorted(file for file, values in digests.items() if len(values) > 1)
    lines.append("Bitcode of the file and bitcode modes, every version and repetition: "
                 "%d sources, %d with more than one digest%s." % (
                     len(digests), len(differing),
                     (": " + ", ".join(os.path.basename(f) for f in differing[:10]))
                     if differing else ""))
    lines.append("")


def report_phases(lines, by_config):
    traced = [runs for label, runs in by_config.items() if "time-trace" in label]
    if not traced:
        return
    runs = traced[0]
    rows = []
    for phase in PHASES:
        stat = summary([run["phases"].get(phase) for run in runs])
        rows.append([phase, cell(stat), PHASE_NOTES.get(phase, "")])
    outside = summary([run["compile"] - run["phases"].get("Frontend", 0) -
                       run["phases"].get("Backend", 0) for run in runs])
    rows.append(["outside Frontend and Backend", cell(outside),
                 "compile time the host measured, less the two: driver, compilerlib, thread"])
    lines.append("Sum over the sources of the -ftime-trace totals (s), traced runs:")
    lines.append("")
    table(lines, ["phase", "seconds", "note"], rows)


def report_fixed(lines, campaign_dir):
    for source in FIXED_SOURCES:
        base = os.path.join(campaign_dir, slug(source))
        if not os.path.isdir(base):
            continue
        steady, first = {}, {}
        for kind in FIXED_KINDS:
            per_run, firsts = [], []
            for path in glob.glob(os.path.join(base, kind, "rep*", "result.json")):
                seconds = json.load(open(path))["seconds"]
                per_run.append(statistics.median(seconds[1:] or seconds))
                firsts.append(seconds[0])
            steady[kind], first[kind] = summary(per_run), summary(firsts)
        lines.append("#### b1, %s: one compilation, step by step (ms)" % source)
        lines.append("")
        table(lines, ["step", "in a warm process", "first in the process"],
              [[kind, cell(steady[kind], 1000, 3), cell(first[kind], 1000, 3)]
               for kind in FIXED_KINDS])

        def median(kind):
            return steady[kind][0] * 1000 if steady.get(kind) else None

        derived = []
        if None not in (median("compile-bitcode"), median("driver"), median("cc1")):
            derived.append(["compilerlib's own cost, ToMemoryBitcode",
                            "%.3f" % (median("compile-bitcode") - median("driver") -
                                      median("cc1")),
                            "compile-bitcode less driver and cc1"])
        if None not in (median("compile-file"), median("compile-bitcode")):
            derived.append(["ToFile against ToMemoryBitcode",
                            "%.3f" % (median("compile-file") - median("compile-bitcode")),
                            "compile-file less compile-bitcode"])
        if None not in (median("compile-module"), median("compile-bitcode")):
            derived.append(["compileToModule against ToMemoryBitcode",
                            "%.3f" % (median("compile-module") - median("compile-bitcode")),
                            "compile-module less compile-bitcode"])
        if None not in (median("spawn-cc1"), median("cc1")):
            derived.append(["a process for the -cc1 job",
                            "%.3f" % (median("spawn-cc1") - median("cc1")),
                            "spawn-cc1 less cc1"])
        if None not in (median("spawn-driver"), median("spawn-cc1")):
            derived.append(["clang's driver as a process, beyond its -cc1 job",
                            "%.3f" % (median("spawn-driver") - median("spawn-cc1")),
                            "spawn-driver less spawn-cc1"])
        lines.append("Differences of the medians above (ms):")
        lines.append("")
        table(lines, ["cost", "ms", "computed as"], derived)

        rows = []
        for kind in ONE_SHOT_KINDS:
            walls = [json.load(open(path))["wall"] for path in
                     glob.glob(os.path.join(base, "one-shot-" + kind, "rep*", "meta.json"))]
            rows.append([kind, cell(summary(walls), 1000, 1)])
        lines.append("One process for one compilation: wall time of the process (ms):")
        lines.append("")
        table(lines, ["process", "ms"], rows)

        rows = []
        for kind in TRACED_KINDS:
            path = os.path.join(base, "strace-" + kind, "counts.json")
            if not os.path.exists(path):
                continue
            counts = json.load(open(path))
            calls = counts["per_call"]
            top = sorted(calls.items(), key=lambda item: -item[1])[:6]
            rows.append([kind, "%.0f" % sum(calls.values()),
                         "%.1f" % counts["temporary_files_per_call"],
                         ", ".join("%s %.0f" % item for item in top if item[1] >= 1)])
        if rows:
            lines.append("System calls of one compilation, in a warm process (strace -f):")
            lines.append("")
            table(lines, ["step", "calls", "temporary files", "most frequent"], rows)


def report_check(lines, campaign_dir):
    for path in sorted(glob.glob(os.path.join(campaign_dir, "*", "check", "result.json"))):
        result = json.load(open(path))
        corpus = path.split(os.sep)[-3]
        units = result["units"]
        ok = [unit for unit in units if unit.get("ok")]

        def count(key):
            return sum(1 for unit in ok if unit.get(key))

        structure_equal = sum(1 for unit in ok
                              if unit["module_structure"] == unit["parsed_structure"])
        lines.append("Check, %s: %d sources, %d compiled in the three modes. ToFile bitcode "
                     "equal to ToMemoryBitcode's: %d. compileToModule's module written with its "
                     "use-list order equal to that bitcode: %d. Text with use-list order "
                     "equal: %d. Counts equal: %d. Broken modules: %d. Uses of global values "
                     "held by dead constants: %d in compileToModule's modules, %d in the "
                     "parsed ones." % (
                         corpus, len(units), len(ok), count("file_equals_memory"),
                         count("module_bitcode_equals_memory"), count("ir_text_equal"),
                         structure_equal,
                         count("module_broken") + count("parsed_broken"),
                         sum(unit["module_dead_constant_uses"] for unit in ok),
                         sum(unit["parsed_dead_constant_uses"] for unit in ok)))
        # The same first difference in many sources is one difference.
        kinds = {}
        for unit in ok:
            if "first_difference" in unit:
                difference = unit["first_difference"]
                kinds.setdefault((difference["module"], difference["parsed"]), []).append(
                    os.path.basename(unit["file"]))
        for (module_line, parsed_line), files in sorted(kinds.items(), key=lambda k: -len(k[1])):
            lines.append("- first difference in %d sources (%s): compileToModule `%s`, "
                         "parsed `%s`" % (len(files), ", ".join(files[:3]), module_line,
                                          parsed_line))
        differing = [unit["first_difference"]["differing_lines"] for unit in ok
                     if "first_difference" in unit]
        if differing:
            lines.append("- lines that differ, compared line by line: %d in all, at most %d in "
                         "one source" % (sum(differing), max(differing)))
        lines.append("")


def report_command(options):
    lines = ["### Compilations outside instrumentation", "",
             "Medians over the repetitions, [minimum-maximum]; every difference compares "
             "medians, unless said to be in pairs.", ""]
    for campaign in sorted(os.listdir(options.out)):
        campaign_dir = os.path.join(options.out, campaign)
        spec_path = os.path.join(campaign_dir, "campaign.json")
        if not os.path.exists(spec_path):
            continue
        spec = json.load(open(spec_path))
        if campaign == "b1":
            report_fixed(lines, campaign_dir)
            continue
        report_problems(lines, campaign_dir)
        configs = campaign_configs(campaign, [tuple(bench) for bench in spec["benches"]],
                                   spec.get("clangs", ()))
        if campaign in MEASURES:
            report_pairs(lines, campaign, collect(campaign_dir), configs)
            continue
        report_load(lines, campaign, collect(campaign_dir), configs)
        if campaign == "b2":
            report_check(lines, campaign_dir)
    text = "\n".join(lines) + "\n"
    Path(options.out, "report.md").write_text(text)
    print(text)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    corpus = commands.add_parser("corpus")
    corpus.add_argument("name", choices=["lua", "sqlite", "analyzer", "catch2"])
    corpus.add_argument("--src")
    corpus.add_argument("--root")
    corpus.add_argument("--build")
    corpus.add_argument("--argument", action="append", default=[])
    corpus.add_argument("--out", required=True)
    run = commands.add_parser("run")
    run.add_argument("--campaign", required=True, choices=sorted(DEFAULT_REPS))
    run.add_argument("--out", required=True)
    run.add_argument("--bench", action="append", required=True)
    run.add_argument("--corpus", action="append", default=[])
    run.add_argument("--reps", type=int, default=0)
    run.add_argument("--iterations", type=int, default=0)
    run.add_argument("--limit", type=int, default=0, help="the first N sources of each corpus")
    run.add_argument("--deadline-min", type=float, default=240)
    run.add_argument("--pch", default="", help="b7a: the plans, in a directory per corpus")
    run.add_argument("--clang", action="append", default=[], help="b7b-clang: NAME=PATH")
    report = commands.add_parser("report")
    report.add_argument("--out", required=True)
    options = parser.parse_args()
    {"corpus": corpus_command, "run": run_command, "report": report_command}[options.command](
        options)


if __name__ == "__main__":
    main()
