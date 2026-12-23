#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""What the precompiled headers of pch.py change, for the campaign b7a.

  pch_check.py check --corpus FILE --pch DIR --bench PATH --llvm-bin DIR --out DIR [--jobs N]
  pch_check.py analyses --analyzer PATH --out DIR
  pch_check.py traps --clang PATH --out DIR
  pch_check.py costs --corpus FILE --pch DIR --bench PATH --clang PATH --out DIR

check compiles every source alone, then with each kind of precompiled header, and compares the
modules, as ir_compare.py does, and Clang's diagnostics, all the warnings asked for (-Weverything).
analyses runs coretrace-stack-analyzer on the bitcode check kept, and compares its reports.
traps compiles small programs, alone and with a precompiled header, to see which changes Clang
refuses, and which it lets through without a word.
costs times an empty source, alone and with the largest precompiled headers: loading one costs
that much for each source, the check of the files it was made from included. It also times what a
plan needs to know of the sources, on one thread: the text they read (clang -E), or only the files
they read (clang-scan-deps, when it is beside clang).
Each writes a JSON file of its name in DIR, and prints a table.
"""

import argparse
import collections
import json
import os
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path

from ir_compare import compare_sources, load, write_table

WAYS = ["prefix", "prefix-instantiated", "strict", "strict-instantiated", "common",
        "common-instantiated"]


# ---- Comparisons ----------------------------------------------------------------------------

def verdict(alone, after):
    """What a precompiled header does to a program: (code, error) alone, then with it."""
    if alone[0] is None:
        return "does not compile either way" if after[0] is None else \
            "compiles, silently, what does not compile alone"
    if after[0] is None:
        return "refused"
    return "same code" if alone[0] == after[0] else "other code, silently"


def report_changes(alone, after):
    """The alerts of the analyzer that only one of two reports has."""
    def alerts(report):
        return collections.Counter(
            json.dumps({key: value for key, value in alert.items() if key != "id"},
                       sort_keys=True) for alert in report["diagnostics"])

    one, other = alerts(alone), alerts(after)
    return ([json.loads(alert) for alert in (one - other).elements()],
            [json.loads(alert) for alert in (other - one).elements()])


# ---- check ----------------------------------------------------------------------------------

def with_arguments(units, more):
    return [dict(unit, arguments=unit["arguments"] + more) for unit in units]


def plan_with_arguments(path, more):
    plan = json.loads(Path(path).read_text())
    return dict(plan, headers=with_arguments(plan["headers"], more))


def with_plan(path):
    return ["--pch", path] if path else []


def check_command(options):
    units = json.loads(Path(options.corpus).read_text())
    ways = [way for way in WAYS if os.path.exists(os.path.join(options.pch, way + ".json"))]
    plans = {way: os.path.join(options.pch, way + ".json") for way in ways}
    results = {}
    for way in ["alone"] + ways:
        results[way] = load(options.bench, options.corpus, os.path.join(options.out, way),
                            options.jobs, more=["--keep-bitcode", *with_plan(plans.get(way))])
    count = len(units)
    compared = compare_sources(options.llvm_bin, options.out, count, ways, jobs=options.jobs)

    # Again with every warning, on the sources and on the headers: each way in a directory of
    # its own, dropped once read.
    warned = os.path.join(options.out, "warned")
    asked = {"alone": None}
    os.makedirs(warned, exist_ok=True)
    corpus = os.path.join(warned, "corpus.json")
    Path(corpus).write_text(json.dumps(with_arguments(units, ["-Weverything"])))
    for way in ways:
        asked[way] = os.path.join(warned, way + ".json")
        Path(asked[way]).write_text(json.dumps(plan_with_arguments(plans[way], ["-Weverything"])))
    diagnostics = {}
    for way in ["alone"] + ways:
        directory = os.path.join(warned, way)
        ran = load(options.bench, corpus, directory, options.jobs, more=with_plan(asked[way]))
        diagnostics[way] = {unit["file"]: unit.get("diagnostics", unit.get("error", ""))
                            for unit in ran["units"]}
        diagnostics[way]["headers"] = "".join(header["diagnostics"]
                                              for header in ran.get("headers", []))
        shutil.rmtree(directory)

    found = {"sources": count, "warnings_alone": sum(
        text.count("warning:") for text in diagnostics["alone"].values()), "ways": {}}
    for way in ways:
        users = json.loads(Path(plans[way]).read_text())["sources"]
        facts = {"with_a_precompiled_header": len(users),
                 "failures": [unit["file"] for unit in results[way]["units"] if not unit["ok"]],
                 "code": collections.Counter(), "same_diagnostics": 0, "headers_warn": "",
                 "same_debug_information": 0, "sources": {}}
        facts["headers_warn"] = diagnostics[way].pop("headers")
        totals = {"lost": collections.Counter(), "new": collections.Counter()}
        for unit, comparisons in zip(units, compared):
            file, comparison = unit["file"], comparisons.get(way)
            same = diagnostics[way][file] == diagnostics["alone"][file]
            facts["same_diagnostics"] += same
            if comparison is None:
                continue
            facts["code"][comparison["code"]] += 1
            debug = comparison["debug"]
            facts["same_debug_information"] += not any(debug.values())
            for side in totals:
                totals[side].update(debug[side])
            if comparison["code"] != "identical" or any(debug.values()) or not same:
                facts["sources"][file] = dict(comparison, same_diagnostics=same)
        facts.update({side: dict(kinds.most_common()) for side, kinds in totals.items()})
        for change in ("incomplete", "completed", "members"):
            names = collections.Counter(name for source in facts["sources"].values()
                                        for name in source["debug"][change])
            facts[change] = dict(names.most_common())
        found["ways"][way] = facts
    diagnostics["alone"].pop("headers")
    Path(options.out, "check.json").write_text(json.dumps(found, indent=1))

    lines = ["Against each of the %d sources compiled alone (%d warnings with -Weverything):" % (
        count, found["warnings_alone"]), "",
             "| precompiled headers | sources that have one | failures | code identical | other "
             "names or order of uses only | code different | same Clang diagnostics | same debug "
             "information | types that lose their definition | that gain it | with other members |",
             "|" + "---|" * 11]
    for way, facts in found["ways"].items():
        lines.append("| %s |" % " | ".join(map(str, (
            way, facts["with_a_precompiled_header"], len(facts["failures"]),
            facts["code"]["identical"], facts["code"]["other local names or order of uses"],
            facts["code"]["different"], facts["same_diagnostics"],
            facts["same_debug_information"], len(facts["incomplete"]), len(facts["completed"]),
            len(facts["members"])))))
    lines += ["", "Nodes of debug information that only one side has, over the sources:", ""]
    lines += ["- %s: gone %s; new %s" % (way, facts["lost"] or "none", facts["new"] or "none")
              for way, facts in found["ways"].items()]
    write_table(options.out, "check", lines)


# ---- analyses -------------------------------------------------------------------------------

def compare_analyses(analyzer, directory, ways):
    """The reports of the analyzer on the bitcode of each way, against the sources alone."""
    found, reports = {}, {}
    for way in ["alone"] + ways:
        inputs = sorted((path.name for path in Path(directory, way).glob("*.bc")),
                        key=lambda name: int(name.split(".")[0]))
        ran = subprocess.run([analyzer, *inputs, "--format=json"], cwd=Path(directory, way),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        Path(directory, way, "analysis.json").write_text(ran.stdout)
        try:
            reports[way] = json.loads(ran.stdout)
        except json.JSONDecodeError:
            raise SystemExit("the analyzer gives no report on %s, exit code %d:\n%s" % (
                way, ran.returncode, ran.stderr[-2000:]))
        found[way] = {"alerts": len(reports[way]["diagnostics"]), "exit": ran.returncode}
        if way != "alone":
            gone, new = report_changes(reports["alone"], reports[way])
            found[way].update(same_report=reports[way] == reports["alone"], gone=gone, new=new)
    return found


def analyses_command(options):
    ways = [way for way in WAYS if os.path.isdir(os.path.join(options.out, way))]
    found = compare_analyses(os.path.abspath(options.analyzer), options.out, ways)
    Path(options.out, "analyses.json").write_text(json.dumps(found, indent=1))
    lines = ["The analyzer's reports on the same bitcode, %d alerts on the sources alone:" %
             found["alone"]["alerts"], "",
             "| precompiled headers | alerts | same report | alerts gone | new alerts |",
             "|" + "---|" * 5]
    lines += ["| %s | %d | %s | %d | %d |" % (way, facts["alerts"],
                                              "yes" if facts["same_report"] else "no",
                                              len(facts["gone"]), len(facts["new"]))
              for way, facts in found.items() if way != "alone"]
    write_table(options.out, "analyses", lines)


# ---- traps ----------------------------------------------------------------------------------

CONF = "#pragma once\n#ifdef WIDE\ntypedef long long num;\n#else\ntypedef int num;\n#endif\n"
SIZE = '#include "conf.h"\nint size() { return sizeof(num); }\n'
CHECKED = "#include <cassert>\ninline int half(int n) { assert(n % 2 == 0); return n / 2; }\n"
OVERLOADS = {"a.h": "#pragma once\ninline int pick(long) { return 1; }\n",
             "b.h": "#pragma once\ninline int pick(int) { return 2; }\n",
             "c.h": "#pragma once\ninline int call() { return pick(0); }\n"}


def same_size_and_time(path, text):
    """Another text of the same size, with the time of the former, as an archive restores it."""
    former = os.stat(path)
    assert len(text) == former.st_size
    path.write_text(text)
    os.utime(path, ns=(former.st_atime_ns, former.st_mtime_ns))


def touched(path):
    former = os.stat(path)
    os.utime(path, ns=(former.st_atime_ns, former.st_mtime_ns + 5 * 10 ** 9))


VALUE = "#pragma once\ninline int value() { return %d; }\n"
GUARDED = "#ifndef VALUE_H\n#define VALUE_H\ninline int value() { return %d; }\n#endif\n"
USE_VALUE = '#include "value.h"\nint use() { return value(); }\n'
CONTENT = ["-fpch-validate-input-files-content"]
NO_TIME = ["-Xclang", "-fno-pch-timestamp"]
# Each: its name; the files; what the precompiled header includes; the source; the arguments of
# both, of the header only and of the source only; what happens between the two.
TRAPS = [
    ("nothing differs", {"conf.h": CONF}, '#include "conf.h"\n', SIZE, [], [], [], None),
    ("the source lacks an #include that the header has", {}, "#include <vector>\n",
     "int count() { return std::vector<int>(3).size(); }\n", [], [], [], None),
    ("the source defines a macro before its #include", {"conf.h": CONF}, '#include "conf.h"\n',
     "#define WIDE 1\n" + SIZE, [], [], [], None),
    ("-D for the source only", {"conf.h": CONF}, '#include "conf.h"\n', SIZE, [], [],
     ["-DWIDE"], None),
    ("-D for the header only", {"conf.h": CONF}, '#include "conf.h"\n', SIZE, [], ["-DWIDE"], [],
     None),
    ("-DNDEBUG for the source only", {"half.h": "#pragma once\n" + CHECKED},
     '#include "half.h"\n', '#include "half.h"\nint use(int n) { return half(n); }\n', [], [],
     ["-DNDEBUG"], None),
    ("the same headers in another order", OVERLOADS, '#include "b.h"\n',
     '#include "a.h"\n#include "c.h"\n#include "b.h"\nint use() { return call(); }\n', [], [], [],
     None),
    ("another -std", {"conf.h": CONF}, '#include "conf.h"\n', SIZE, [], ["-std=c++17"],
     ["-std=c++20"], None),
    ("another -march", {"conf.h": CONF}, '#include "conf.h"\n', SIZE, [], [],
     ["-march=haswell"], None),
    ("-fno-exceptions for the source only", {"conf.h": CONF}, '#include "conf.h"\n', SIZE, [],
     [], ["-fno-exceptions"], None),
    ("-fno-rtti for the source only", {"conf.h": CONF}, '#include "conf.h"\n', SIZE, [], [],
     ["-fno-rtti"], None),
    ("-O0 for the header, -O2 for the source",
     {"level.h": "#pragma once\n#ifdef __OPTIMIZE__\nenum { level = 1 };\n#else\n"
                 "enum { level = 0 };\n#endif\n"}, '#include "level.h"\n',
     '#include "level.h"\nint use() { return level; }\n', [], ["-O0"], ["-O2"], None),
    ("a header changes afterwards", {"value.h": VALUE % 1}, '#include "value.h"\n', USE_VALUE, [],
     [], [], lambda root: (root / "value.h").write_text(VALUE % 1234)),
    ("a header changes, its size and time kept", {"value.h": VALUE % 1}, '#include "value.h"\n',
     USE_VALUE, [], [], [], lambda root: same_size_and_time(root / "value.h", VALUE % 2)),
    ("the same, with -fpch-validate-input-files-content", {"value.h": VALUE % 1},
     '#include "value.h"\n', USE_VALUE, CONTENT, [], [],
     lambda root: same_size_and_time(root / "value.h", VALUE % 2)),
    ("a header's time changes, not its text", {"value.h": VALUE % 1}, '#include "value.h"\n',
     USE_VALUE, [], [], [], lambda root: touched(root / "value.h")),
    ("the same, with -fpch-validate-input-files-content, the header under #pragma once",
     {"value.h": VALUE % 1}, '#include "value.h"\n', USE_VALUE, CONTENT, [], [],
     lambda root: touched(root / "value.h")),
    ("the same, the header under an include guard", {"value.h": GUARDED % 1},
     '#include "value.h"\n', USE_VALUE, CONTENT, [], [], lambda root: touched(root / "value.h")),
    ("the same with -fno-pch-timestamp too, the header under #pragma once",
     {"value.h": VALUE % 1}, '#include "value.h"\n', USE_VALUE, CONTENT + NO_TIME, [], [],
     lambda root: touched(root / "value.h")),
    ("a header changes, its size kept, with these two options", {"value.h": VALUE % 1},
     '#include "value.h"\n', USE_VALUE, CONTENT + NO_TIME, [], [],
     lambda root: (root / "value.h").write_text(VALUE % 2)),
    ("a header of the same name appears earlier in the search path, under #pragma once",
     {"late/value.h": VALUE % 1}, "#include <value.h>\n",
     USE_VALUE.replace('"value.h"', "<value.h>"), ["-Iearly", "-Ilate"], [], [],
     lambda root: (root / "early" / "value.h").write_text(VALUE % 2)),
    ("the same, under an include guard", {"late/value.h": GUARDED % 1}, "#include <value.h>\n",
     USE_VALUE.replace('"value.h"', "<value.h>"), ["-Iearly", "-Ilate"], [], [],
     lambda root: (root / "early" / "value.h").write_text(GUARDED % 2)),
    ("a header disappears", {"value.h": VALUE % 1}, '#include "value.h"\n',
     '#include <cstddef>\nint use() { return 1; }\n', [], [], [],
     lambda root: (root / "value.h").unlink()),
]


def run_trap(clang, root, trap):
    name, files, header, source, both, of_header, of_source, between = trap
    shutil.rmtree(root, ignore_errors=True)
    for directory in ("early", "late"):
        os.makedirs(root / directory)
    for path, text in files.items():
        (root / path).write_text(text)
    (root / "common.hpp").write_text(header)
    (root / "source.cpp").write_text(source)
    standard = [] if any(option.startswith("-std") for option in of_source) else ["-std=c++20"]
    options = [*standard, *both]
    subprocess.run([clang, *options, *of_header, "-x", "c++-header", "common.hpp", "-o",
                    "common.pch"], cwd=root, check=True)
    if between:
        between(root)

    def compiled(*more):
        ran = subprocess.run([clang, *options, *of_source, *more, "-S", "-emit-llvm",
                              "source.cpp", "-o", "-"], cwd=root, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
        return (ran.stdout if ran.returncode == 0 else None), ran.stderr

    alone, after = compiled(), compiled("-include-pch", "common.pch")
    errors = [line for line in after[1].splitlines() if "error:" in line]
    return {"trap": name, "verdict": verdict(alone, after), "clang_says": errors[:1],
            "warnings": after[1].count("warning:")}


def traps_command(options):
    root = Path(options.out, "traps").resolve()
    found = [run_trap(os.path.abspath(options.clang), root, trap) for trap in TRAPS]
    shutil.rmtree(root)
    Path(options.out, "traps.json").write_text(json.dumps(found, indent=1))
    lines = ["| what differs between the precompiled header and the source | with the "
             "precompiled header | what Clang says |", "|---|---|---|"]
    lines += ["| %s | %s | %s |" % (trap["trap"], trap["verdict"],
                                    " ".join(trap["clang_says"]).replace(str(root) + "/", "") or
                                    "nothing") for trap in found]
    write_table(options.out, "traps", lines)
    if found[0]["verdict"] != "same code":
        sys.exit("a precompiled header changes a program when nothing differs")


# ---- costs ----------------------------------------------------------------------------------

def reading_seconds(clang, units, directory):
    """The time to read the text of every source, then only the files each one reads."""
    def seconds(commands):
        started = time.monotonic()
        for command, where in commands:
            subprocess.run(command, cwd=where, check=True, stdout=subprocess.DEVNULL)
        return time.monotonic() - started

    commands = [[clang, *(argument for argument in unit["arguments"] if argument != "-c"),
                 unit["file"]] for unit in units]
    found = {"the text of every source": seconds(
        [(command + ["-E"], unit["directory"]) for command, unit in zip(commands, units)])}
    scanner = os.path.join(os.path.dirname(os.path.realpath(clang)), "clang-scan-deps")
    if os.path.exists(scanner):
        database = os.path.join(directory, "compile_commands.json")
        Path(database).write_text(json.dumps([dict(unit, arguments=command) for command, unit in
                                              zip(commands, units)]))
        found["the files every source reads"] = seconds(
            [([scanner, "-compilation-database", database, "-j", "1"], directory)])
    return found


def costs_command(options):
    """The time of an empty source, alone and with the first precompiled header of each kind."""
    sources = json.loads(Path(options.corpus).read_text())
    first = sources[1]
    root = os.path.join(os.path.abspath(options.out), "costs")
    shutil.rmtree(root, ignore_errors=True)
    os.makedirs(root)
    units = []
    for index in range(20):
        path = os.path.join(root, "empty%d.cpp" % index)
        Path(path).write_text("int empty%d;\n" % index)
        units.append(dict(first, file=path))
    found = {}
    for way, more in (("alone", []), ("strict", []), ("strict", CONTENT + NO_TIME),
                      ("strict", ["-Xclang", "-fno-validate-pch"]),
                      ("strict-instantiated", []), ("common", []),
                      ("common-instantiated", [])):
        corpus, plan = os.path.join(root, "corpus.json"), None
        Path(corpus).write_text(json.dumps(with_arguments(units, more)))
        if way != "alone":
            made = plan_with_arguments(os.path.join(options.pch, way + ".json"), more)
            plan = os.path.join(root, "plan.json")
            Path(plan).write_text(json.dumps({"headers": made["headers"][:1],
                                              "sources": {unit["file"]: 0 for unit in units}}))
        runs = [load(options.bench, corpus, os.path.join(root, "run"), 1, more=with_plan(plan))
                for _ in range(3)]
        if any(run["failures"] for run in runs):
            raise SystemExit("an empty source does not compile with " + way)
        found[" ".join([way] + more)] = {
            "milliseconds": statistics.median(1000 * unit["compile"] for run in runs
                                              for unit in run["units"][1:]),
            "header_seconds": statistics.median(run["headers"][0]["compile"] for run in runs)
            if plan else None,
            "header_bytes": runs[0]["headers"][0]["bytes"] if plan else None}
    reading = reading_seconds(os.path.abspath(options.clang), sources, root)
    shutil.rmtree(root)
    Path(options.out, "costs.json").write_text(json.dumps({"empty_source": found,
                                                           "reading": reading}, indent=1))
    lines = ["| an empty source, one thread | ms | making the precompiled header (s) | its size "
             "(MiB) |", "|---|---|---|---|"]
    lines += ["| %s | %.1f | %s | %s |" % (
        way, facts["milliseconds"],
        "%.2f" % facts["header_seconds"] if facts["header_seconds"] else "-",
        "%.0f" % (facts["header_bytes"] / 2 ** 20) if facts["header_bytes"] else "-")
              for way, facts in found.items()]
    lines += [""] + ["To plan, one thread reads %s in %.1f s." % item for item in reading.items()]
    write_table(options.out, "costs", lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, needed in (("check", ["--corpus", "--pch", "--bench", "--llvm-bin"]),
                         ("analyses", ["--analyzer"]), ("traps", ["--clang"]),
                         ("costs", ["--corpus", "--pch", "--bench", "--clang"])):
        command = commands.add_parser(name)
        for option in needed + ["--out"]:
            command.add_argument(option, required=True)
        command.add_argument("--jobs", type=int, default=os.cpu_count())
    options = parser.parse_args()
    os.makedirs(options.out, exist_ok=True)
    {"check": check_command, "analyses": analyses_command, "traps": traps_command,
     "costs": costs_command}[options.command](options)


if __name__ == "__main__":
    main()
