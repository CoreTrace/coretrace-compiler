#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Times coretrace-stack-analyzer itself, from its command to its report, for the campaigns b8.

  end_to_end.py run --corpus FILE --build NAME=DIR [--build ...] --resource-dir DIR --out DIR
                    [--threads N,...] [--reps N] [--deadline-min M] [--cold COMMAND]
                    [--no-headers] [-- ARGUMENT OF THE ANALYZER...]
  end_to_end.py report --out DIR

Each build is a directory with stack_usage_analyzer, compile_bench, clang and load_probe.so, all
of one build of LLVM. The first one, without precompiled headers, is the reference. The analyzer
reads the corpus, a compile database, as it is, then with the precompiled headers of the strict
kind, their templates instantiated (pch.py). It knows nothing of these: what makes them runs
before it, and each step is a process timed on its own, on as many threads as the analyzer:

  plan      pch.py plan: reads the sources, forms the groups, checks the text behind each header
  headers   compile_bench headers: compilerlib makes the precompiled headers
  analysis  the analyzer, on the compile database where each source takes its header. It adds
            options to each command, -O0 among them: the corpus has those that a precompiled
            header must share with its sources
  verify    pch.py verify: what a kept plan needs before it serves again

"nothing kept" adds plan, headers and analysis; "headers kept" adds verify and analysis. No cache
of the analyzer is used, and each run has a temporary directory of its own. The files are in the
disk cache of the system, unless --cold gives the command that empties it: it then runs before
each of these two sums, and the analyzer runs once for each. With --no-headers, for the campaigns
b9, only the builds are compared, each with those before it.

The configurations rotate from one repetition to the next. The command fails if the results are
not whole, and keeps them: a run missing, a step that failed, a source compiled twice, or two
configurations whose reports differ. Differences are between two runs of one repetition: their
median, then the exact 95 % interval of Hodges and Lehmann, and how many have the median's sign.
"""

import argparse
import glob
import gzip
import hashlib
import itertools
import json
import os
import re
import shlex
import shutil
import statistics
import sys
import time
from pathlib import Path

from compilation import cell, fresh_dir, rotated, run_process, slug, summary, table

HERE = os.path.dirname(os.path.abspath(__file__))
PLAN = "strict-instantiated"
HOTSPOT = re.compile(r"^  \d+\. (\S+) total_ms=([\d.]+) .*calls=(\d+)", re.M)
MIB = 1024 * 1024
# What the report gives: the metric, its column, the digits of its medians.
MEASURES = [("nothing kept", "nothing kept (s)", 2), ("headers kept", "headers kept (s)", 2),
            ("plan", "plan (s)", 2), ("headers", "headers (s)", 2), ("verify", "verify (s)", 2),
            ("analysis", "the analyzer (s)", 2), ("load", "load (s)", 2),
            ("after the load", "after the load (s)", 2),
            ("cpu", "CPU, nothing kept (s)", 1), ("cpu kept", "CPU, headers kept (s)", 1),
            ("cpu load", "CPU of the load (s)", 1), ("cpu after", "CPU after the load (s)", 1),
            ("faults", "page faults (thousands)", 0), ("peak", "peak RSS (MiB)", 0),
            ("heap_loaded", "heap in use once loaded (MiB)", 0),
            ("anon_loaded", "RssAnon once loaded (MiB)", 0),
            ("anon_trimmed", "RssAnon kept for the analysis (MiB)", 0)]
# Those that say nothing without precompiled headers.
OF_HEADERS = ("nothing kept", "headers kept", "plan", "headers", "verify", "cpu kept")


# ---- Statistics -----------------------------------------------------------------------------

def interval(differences):
    """The median of the means of two differences, and its exact 95 % interval."""
    count = len(differences)
    means = sorted((differences[i] + differences[j]) / 2
                   for i in range(count) for j in range(i + 1))
    ranks = [0] * (len(means) + 1)
    for signs in itertools.product((0, 1), repeat=count):
        ranks[sum(rank for rank, sign in enumerate(signs, 1) if sign)] += 1
    tail, below = 0, 0
    while 2 * (tail + ranks[below]) <= 0.05 * 2 ** count:
        tail += ranks[below]
        below += 1
    if below == 0:
        return statistics.median(means), None, None
    return statistics.median(means), means[below - 1], means[-below]


def shown(differences):
    if not differences:
        return "-"
    median = statistics.median(differences)
    _, low, high = interval(differences)
    range_ = "[%+.1f; %+.1f]" % (low, high) if low is not None else "[%+.1f to %+.1f]" % (
        min(differences), max(differences))
    return "%+.1f %% %s %d/%d" % (median, range_,
                                  sum(difference * median > 0 for difference in differences),
                                  len(differences))


def paired(runs, reference, key):
    others = {run["rep"]: run.get(key) for run in reference}
    return shown([100.0 * (run[key] / others[run["rep"]] - 1) for run in runs
                  if run.get(key) is not None and others.get(run["rep"])])


# ---- Runs -----------------------------------------------------------------------------------

def configurations(spec):
    """(name, build, whether it takes precompiled headers, threads)"""
    ways = (False, True) if spec.get("headers", True) else (False,)
    return [(name + (", headers" if headers else ""), name, headers, count)
            for count in spec["threads"] for headers in ways for name in spec["builds"]]


def threads_named(count):
    return "%d thread%s" % (count, "s" if count > 1 else "")


def keep_report(out, rundir, step):
    """The report by its digest: every configuration should give the same one."""
    report = Path(rundir, step, "stdout.txt").read_bytes()
    digest = hashlib.sha256(report).hexdigest()
    os.makedirs(os.path.join(out, "reports"), exist_ok=True)
    kept = os.path.join(out, "reports", digest + ".json.gz")
    if not os.path.exists(kept):
        Path(kept).write_bytes(gzip.compress(report))
    os.remove(os.path.join(rundir, step, "stdout.txt"))
    log = Path(rundir, step, "stderr.txt")
    Path(rundir, step, "stderr.txt.gz").write_bytes(gzip.compress(log.read_bytes()))
    log.unlink()
    return digest


def plan_digest(plan):
    """What a plan decided, whatever its directory."""
    made = json.loads(Path(plan, PLAN + ".json").read_text())
    texts = [Path(header["file"]).read_text() for header in made["headers"]]
    return hashlib.sha256(json.dumps([made["sources"], texts]).encode()).hexdigest()


def planner(command, directory, corpus, resource_dir, plan, *more):
    """pch.py with the clang of a build, which reads the same headers of Clang as the others."""
    return [sys.executable, "-I", "-B", os.path.join(HERE, "pch.py"), command, "--corpus", corpus,
            "--clang", "%s -resource-dir %s" % (os.path.join(directory, "clang"), resource_dir),
            "--out", plan, *more]


def header_maker(directory, plan, result, threads, kind=PLAN):
    return [os.path.join(directory, "compile_bench"), "headers", "--pch",
            os.path.join(plan, kind + ".json"), "--tmp", os.path.join(plan, kind), "--out", result,
            "--jobs", str(threads)]


def run_configuration(options, rundir, directory, headers, threads, arguments):
    """The steps of one configuration, in order. The first that fails is the last."""
    steps = {}
    plan = os.path.join(rundir, "plan-of-headers")
    probe = os.path.join(directory, "load_probe.so")

    def step(name, command, more_env=None):
        where = fresh_dir(os.path.join(rundir, name))
        steps[name] = dict(run_process(command, where, os.path.join(where, "tmp"), check=False,
                                       more_env=more_env), command=command)
        shutil.rmtree(os.path.join(where, "tmp"))
        return steps[name]["exit"] == 0

    def analysis(name, commands):
        env = {"LOAD_PROBE": os.path.join(rundir, "%s-probe.json" % name),
               "CTRACE_HOTSPOT_TOP": "200"}
        if os.path.exists(probe):
            env["LD_PRELOAD"] = probe
        done = step(name, [os.path.join(directory, "stack_usage_analyzer"),
                           "--compdb=" + commands, "--jobs=%d" % threads, "--format=json",
                           "--timing", *arguments], env)
        steps[name]["report"] = keep_report(options.out, rundir, name)
        return done

    def script(name, *more):
        return planner(name, directory, options.corpus, options.resource_dir, plan, *more)

    def emptied():
        return not options.cold or step("empty the disk cache", shlex.split(options.cold))

    if not headers:
        emptied() and analysis("analysis", options.corpus)
        return steps
    commands = os.path.join(plan, PLAN + "-commands.json")
    done = emptied() and step("plan", script("plan", "--kinds", "strict", "--jobs",
                                             str(threads))) and \
        step("headers", header_maker(directory, plan, os.path.join(rundir, "headers.json"),
                                     threads))
    if options.cold:
        done = done and analysis("analysis", commands) and emptied() and \
            step("verify", script("verify")) and analysis("analysis kept", commands)
    else:
        # Before the analysis, so that both sums end with the same run of the analyzer.
        done = done and step("verify", script("verify")) and analysis("analysis", commands)
    if done:
        steps["plan"]["digest"] = plan_digest(plan)
        shutil.copy(os.path.join(plan, "study.json"), os.path.join(rundir, "study.json"))
    shutil.rmtree(plan, ignore_errors=True)
    return steps


def run_command(options):
    options.out = os.path.abspath(options.out)
    options.corpus = os.path.abspath(options.corpus)
    shutil.rmtree(options.out, ignore_errors=True)
    os.makedirs(options.out)
    builds = {name: os.path.abspath(path)
              for name, path in (build.split("=", 1) for build in options.build)}
    sources = [unit["file"] for unit in json.loads(Path(options.corpus).read_text())]
    spec = {"builds": list(builds), "threads": list(map(int, options.threads.split(","))),
            "headers": options.headers, "reps": options.reps, "sources": sources,
            "cold": bool(options.cold), "arguments": options.arguments}
    Path(options.out, "campaign.json").write_text(json.dumps(spec, indent=1))
    configs = configurations(spec)
    deadline = time.monotonic() + options.deadline_min * 60
    for rep in range(options.reps):
        for name, build, headers, count in rotated(configs, rep):
            if time.monotonic() > deadline:
                print("deadline reached: no further run")
                break
            rundir = os.path.join(options.out, slug("%s, %s" % (name, threads_named(count))),
                                  "rep%d" % rep)
            os.makedirs(rundir)
            steps = run_configuration(options, rundir, builds[build], headers, count,
                                      options.arguments)
            Path(rundir, "meta.json").write_text(json.dumps(
                {"config": name, "threads": count, "rep": rep, "steps": steps}, indent=1))
            print("rep %d  %-18s %-9s %s" % (rep, name, threads_named(count), "  ".join(
                "%s %.2f s%s" % (step, facts["wall"],
                                 " (exit %d)" % facts["exit"] if facts["exit"] else "")
                for step, facts in steps.items())), flush=True)
    found = write_report(options.out)
    if found:
        print("\n".join(["the results are not whole:"] + found))
        sys.exit(1)


# ---- Results --------------------------------------------------------------------------------

def hotspots(rundir, step):
    log = gzip.decompress(Path(rundir, step, "stderr.txt.gz").read_bytes()).decode(
        errors="replace")
    return {name: (float(milliseconds) / 1000, int(calls))
            for name, milliseconds, calls in HOTSPOT.findall(log)}


def metrics_of(rundir, meta):
    steps = meta["steps"]
    analysis = steps["analysis"]
    probe = json.loads(Path(rundir, "analysis-probe.json").read_text())
    loaded, trimmed = probe["loaded"], probe["trimmed"]

    def cpu(*names):
        return sum(steps[name]["user"] + steps[name]["system"] for name in names)

    first = [name for name in ("plan", "headers") if name in steps]
    kept = ["verify"] if "verify" in steps else []
    again = "analysis kept" if "analysis kept" in steps else "analysis"
    load = trimmed["clock"] - analysis["start"]
    load_cpu = trimmed["user"] + trimmed["system"]
    return {
        "rep": meta["rep"], "report": analysis["report"],
        "nothing kept": sum(steps[name]["wall"] for name in first + ["analysis"]),
        "headers kept": sum(steps[name]["wall"] for name in kept + [again]),
        **{name: steps[name]["wall"] for name in first + kept},
        "analysis": analysis["wall"], "load": load, "after the load": analysis["wall"] - load,
        "cpu": cpu(*first, "analysis"), "cpu kept": cpu(*kept, again), "cpu load": load_cpu,
        "cpu after": cpu("analysis") - load_cpu, "faults": analysis["minor_faults"] / 1000,
        "peak": max(facts["maxrss_kib"] for facts in steps.values()) / 1024,
        "heap_loaded": loaded["heap_used_bytes"] / MIB,
        "anon_loaded": loaded.get("RssAnon_kib", 0) / 1024,
        "anon_trimmed": trimmed.get("RssAnon_kib", 0) / 1024,
        "phases": {name: seconds for name, (seconds, _) in hotspots(rundir, "analysis").items()},
    }


def runs_of(out):
    for path in sorted(glob.glob(os.path.join(out, "*", "rep*", "meta.json"))):
        yield os.path.dirname(path), json.loads(Path(path).read_text())


def problems_of(rundir, meta, sources):
    """Why one run is not whole."""
    steps = meta["steps"]
    failed = ["%s exited with %d" % (name, facts["exit"]) for name, facts in steps.items()
              if facts["exit"] != 0]
    if failed:
        return failed
    if not os.path.exists(os.path.join(rundir, "analysis-probe.json")):
        return ["no reading at the end of the load"]
    found = []
    for name in ("analysis", "analysis kept"):
        if name in steps:
            phases = hotspots(rundir, name)
            calls = phases.get("input.compiler.invoke.cwd", (0, 0))[1]
            if calls != len(sources) or "input.compile.parse_text_output" in phases:
                found.append("%d compilations for %d sources" % (calls, len(sources)))
    return found


def problems(out):
    spec = json.loads(Path(out, "campaign.json").read_text())
    runs = {(meta["config"], meta["threads"], meta["rep"]): (rundir, meta)
            for rundir, meta in runs_of(out)}
    found, reports, plans = [], {}, {}
    for name, _, _, threads in configurations(spec):
        for rep in range(spec["reps"]):
            run = "%s, %s, repetition %d" % (name, threads_named(threads), rep)
            if (name, threads, rep) not in runs:
                found.append(run + ": no result")
                continue
            rundir, meta = runs[name, threads, rep]
            found += ["%s: %s" % (run, why) for why in problems_of(rundir, meta, spec["sources"])]
            for facts in meta["steps"].values():
                if facts["exit"] == 0 and "report" in facts:
                    reports.setdefault(facts["report"], run)
                if "digest" in facts:
                    plans.setdefault(facts["digest"], run)
    for what, digests in (("reports", reports), ("plans", plans)):
        if len(digests) > 1:
            found.append("%d different %s: %s" % (len(digests), what,
                                                  "; ".join(digests.values())))
    return found


def collect(out):
    """{(configuration, threads): [metrics of each repetition]}, of the runs that are whole."""
    spec = json.loads(Path(out, "campaign.json").read_text())
    found = {}
    for rundir, meta in runs_of(out):
        if not problems_of(rundir, meta, spec["sources"]):
            found.setdefault((meta["config"], meta["threads"]), []).append(
                metrics_of(rundir, meta))
    return found


def write_report(out):
    spec = json.loads(Path(out, "campaign.json").read_text())
    found, runs = problems(out), collect(out)
    lines = ["**The results are not whole: %d problems.**" % len(found), "",
             *("- " + problem for problem in found[:20])] if found else [
                 "Every run is there and whole, and every configuration gives the same report."]
    lines += ["", "%d sources, %d repetitions%s. Medians [minimum-maximum]." % (
        len(spec["sources"]), spec["reps"], ", the disk cache emptied" if spec["cold"] else ""),
        ""]
    builds = spec["builds"]
    for threads in spec["threads"]:
        names = [name for name, _, _, count in configurations(spec)
                 if count == threads and (name, count) in runs]
        lines += ["#### " + threads_named(threads), ""]
        measures = MEASURES if spec.get("headers", True) else [
            (key, column.replace(", nothing kept", ""), digits)
            for key, column, digits in MEASURES if key not in OF_HEADERS]
        table(lines, ["measure", *names], [
            [column, *(cell(summary([run.get(key) for run in runs[name, threads]]), digits=digits)
                       for name in names)] for key, column, digits in measures])
        for against, others in comparisons(spec, names):
            if (against, threads) not in runs or not others:
                continue
            lines += ["Against %s, in pairs:" % against, ""]
            table(lines, ["measure", *others], [
                [column, *(paired(runs[name, threads], runs[against, threads], key)
                           for name in others)] for key, column, _ in measures])
        lines += phases_table(runs, names, threads)
        if spec.get("headers", True):
            lines += together(runs, builds, threads)
    Path(out, "report.md").write_text("\n".join(lines) + "\n")
    return found


def comparisons(spec, names):
    """(a configuration, those compared with it)"""
    if not spec.get("headers", True):
        return [(name, names[place + 1:]) for place, name in enumerate(names)]
    builds = spec["builds"]
    last = builds[-1] + ", headers"
    return [(builds[0], [name for name in names if name != builds[0]])] + [
        (name, [other for other in names if other == last != name])
        for build in builds[1:] for name in (build, builds[0] + ", headers")]


def phases_table(runs, names, threads):
    """What --timing tells, the time of each thread added."""
    first = runs.get((names[0], threads)) if names else None
    if not first:
        return []
    phases = sorted(first[0]["phases"], key=lambda phase: -first[0]["phases"][phase])
    lines = ["Phases that the analyzer times, the threads added (s), and against %s in pairs:" %
             names[0], ""]

    def flat(name, phase):
        return [{"rep": run["rep"], "s": run["phases"].get(phase)} for run in runs[name, threads]]

    table(lines, ["phase", *names, *names[1:]], [
        [phase, *(cell(summary([run["s"] for run in flat(name, phase)]), digits=2)
                  for name in names),
         *(paired(flat(name, phase), flat(names[0], phase), "s") for name in names[1:])]
        for phase in phases if first[0]["phases"][phase] >= 0.05])
    return lines


def together(runs, builds, threads):
    """Whether two gains multiply: the ratio of both together to the product of each alone."""
    lines = []
    for build in builds[1:]:
        four = [{run["rep"]: run for run in runs.get((name, threads), [])}
                for name in (builds[0], build, builds[0] + ", headers", build + ", headers")]
        reps = sorted(set.intersection(*map(set, four)))
        for key in ("nothing kept", "headers kept"):
            values = [[of[rep][key] for of in four] for rep in reps]
            lines.append("- %s, %s: %s with its LLVM and the headers together, where the two "
                         "gains multiplied would give 0 %%" % (build, key, shown(
                             [100 * (both * alone / (one * other) - 1)
                              for alone, one, other, both in values])))
    return ["Both together:", "", *lines, ""] if lines else []


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("--corpus", required=True)
    run.add_argument("--build", action="append", required=True)
    run.add_argument("--resource-dir", required=True)
    run.add_argument("--out", required=True)
    run.add_argument("--threads", default="1,2")
    run.add_argument("--reps", type=int, default=8)
    run.add_argument("--deadline-min", type=float, default=300)
    run.add_argument("--cold", default="")
    run.add_argument("--no-headers", dest="headers", action="store_false")
    run.add_argument("arguments", nargs="*", help="after --, the options of the analyzer")
    report = commands.add_parser("report")
    report.add_argument("--out", required=True)
    options = parser.parse_args()
    if options.command == "run":
        run_command(options)
    else:
        write_report(options.out)


if __name__ == "__main__":
    main()
