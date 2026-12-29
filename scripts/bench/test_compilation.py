#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Tests compilation.py, compile_bench replaced: python3 scripts/bench/test_compilation.py"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import compilation

# Gives what `compile_bench load` writes, without compiling. With FAULT, the first source of the
# roundtrip at 2 threads goes wrong.
BENCH = """#!/usr/bin/env python3
import argparse, json, os, sys
parser = argparse.ArgumentParser(allow_abbrev=False)
parser.add_argument("command")
for name in ("--compdb", "--mode", "--tmp", "--out", "--jobs", "--consumer-passes", "--pch",
             "--clang"):
    parser.add_argument(name)
for name in ("--consumer", "--keep-ast", "--keep-heap", "--discard-value-names"):
    parser.add_argument(name, action="store_true")
options, debug = parser.parse_known_args()
steps = ("compile", "serialize", "write", "read", "parse", "cleanup", "treatment")
units = [dict({step: 1.0 for step in steps}, file=entry["file"], ok=True, bytes=1)
         for entry in json.load(open(options.compdb))]
if options.mode != "module":
    for unit in units:
        unit["sha256"] = "bitcode %s %s %s %s" % (
            debug, options.discard_value_names, options.pch, options.clang)
if os.environ.get("AT", "roundtrip") in (options.mode, os.path.basename(options.pch or "")) \
        and options.jobs == "2":
    fault = os.environ.get("FAULT")
    if fault == "crash":
        sys.exit("out of memory")
    elif fault == "failure":
        units[0].update(ok=False, error="a.cpp:1:1: error: no\\nmore")
    elif fault == "no digest":
        del units[0]["sha256"]
    elif fault == "other bitcode":
        units[0]["sha256"] = "other"
    elif fault == "no source":
        del units[0]
json.dump({"load_wall": 7.0 if options.mode == "roundtrip" else 8.0,
           "load_cpu_user": 5.0, "load_cpu_system": 1.25,
           "load_minor_faults": 3000, "memory_loaded": {"RssAnon_kib": 300 * 1024},
           "trim_wall": 0.5, "memory_trimmed": {"RssAnon_kib": 200 * 1024},
           "consumer_wall": 2.0, "headers_wall": 1.5 if options.pch else None,
           "largest_process_kib": 100 * 1024 if options.clang else None,
           "failures": sum(not unit["ok"] for unit in units),
           "units": units}, open(options.out, "w"))
"""


class IncludedFiles(unittest.TestCase):
    def test_every_inclusion_counts_once_whatever_the_trace_totals(self):
        def scope(name, ident, begin, end):
            return [{"ph": phase, "name": name, "pid": 1, "tid": 1, "id": ident, "ts": time}
                    for phase, time in (("b", begin), ("e", end))]

        # An inclusion of 10 s, another nested in it, then one of 3 s. LLVM 20's own total has
        # the last one only.
        events = scope("Source", 0, 0, 10e6) + scope("Source", 1, 2e6, 5e6) + \
            scope("Source", 0, 12e6, 15e6) + \
            [{"ph": "X", "name": "Total Source", "dur": 3e6},
             {"ph": "X", "name": "Total Frontend", "dur": 20e6}]
        with tempfile.TemporaryDirectory() as traces:
            Path(traces, "0.json").write_text(json.dumps({"traceEvents": events}))
            self.assertEqual(compilation.phases_of(traces), {"Source": 13.0, "Frontend": 20.0})


class Pairs(unittest.TestCase):
    def test_a_difference_compares_two_runs_of_the_same_repetition(self):
        reference = [{"rep": 1, "load": 20.0}, {"rep": 0, "load": 10.0}, {"rep": 3, "load": 10.0}]
        # -10 %, +5 %, -20 %, and a repetition the reference does not have.
        runs = [{"rep": 0, "load": 9.0}, {"rep": 1, "load": 21.0}, {"rep": 3, "load": 8.0},
                {"rep": 2, "load": 1.0}]
        self.assertEqual(compilation.paired_cell(runs, reference, "load"),
                         "-10.0 % [-20.0 to +5.0] 2/3")


class Campaign(unittest.TestCase):
    """b6 on two sources, run and reported by the commands the workflow uses."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.out = self.directory / "out"
        bench = self.directory / "bench"
        bench.write_text(BENCH)
        bench.chmod(0o755)
        (self.directory / "two.json").write_text(json.dumps(
            [{"directory": "/", "file": "/%s.cpp" % name, "arguments": []} for name in "ab"]))

    def command(self, *arguments, fault="", at="roundtrip"):
        return subprocess.run([sys.executable, "-B", compilation.__file__, *arguments],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                              env=dict(os.environ, FAULT=fault, AT=at))

    def run_b6(self, *arguments, campaign="b6", fault=""):
        return self.command("run", "--campaign", campaign, "--out", str(self.out),
                            "--bench", "v=%s" % (self.directory / "bench"),
                            "--corpus", "two=%s" % (self.directory / "two.json"), *arguments,
                            fault=fault)

    def run_b7(self, campaign, *arguments, **faults):
        return self.command("run", "--campaign", campaign, "--out", str(self.out), "--reps", "1",
                            "--corpus", "two=%s" % (self.directory / "two.json"), *arguments,
                            **faults)

    def commands_of(self, campaign):
        """What each configuration asked compile_bench, but for its directories."""
        asked = {}
        for path in self.out.glob(campaign + "/two/*/rep0/meta.json"):
            meta = json.loads(path.read_text())
            command = meta["command"]
            asked[meta["config"]] = {command[i][2:]: command[i + 1]
                                     for i in range(1, len(command), 2)
                                     if command[i] not in ("--compdb", "--tmp", "--out")}
        return asked

    def reported_rows(self, configuration):
        """The rows of a configuration in the report, one per table, by column."""
        reported = self.command("report", "--out", str(self.out))
        self.assertEqual(reported.returncode, 0, reported.stdout)
        rows, header = [], None
        for line in reported.stdout.splitlines():
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            if cells[0] == "configuration":
                header = cells
            elif cells[0] == configuration:
                rows.append(dict(zip(header, cells)))
        return rows

    def test_b6_measures_five_ways_to_a_module_at_one_and_two_threads(self):
        ran = self.run_b6("--reps", "1")
        self.assertEqual(ran.returncode, 0, ran.stdout)
        asked = []
        for path in self.out.glob("b6/two/*/rep0/meta.json"):
            command = json.loads(path.read_text())["command"]
            self.assertIn("--consumer", command)
            asked.append((command[command.index("--jobs") + 1],
                          command[command.index("--mode") + 1],
                          [word for word in command if word.startswith("--keep")]))
        ways = [("bitcode", []), ("bitcode", ["--keep-ast"]), ("bitcode", ["--keep-heap"]),
                ("file", []), ("roundtrip", [])]
        self.assertEqual(sorted(asked), [(jobs,) + way for jobs in "12" for way in ways])

    def test_the_report_of_b6_gives_each_measure_on_its_own(self):
        self.run_b6("--reps", "2")
        row = self.reported_rows("roundtrip, 2 threads")[0]
        self.assertGreater(float(row.pop("peak RSS (MiB)").split()[0]), 0)
        self.assertEqual(row, {
            "configuration": "roundtrip, 2 threads", "runs": "2", "load (s)": "7.00 [7.00-7.00]",
            "system (s)": "1.25 [1.25-1.25]", "page faults (thousands)": "3 [3-3]",
            "analysis (s)": "2.00 [2.00-2.00]", "load, trim and analysis (s)": "9.50 [9.50-9.50]",
            "RssAnon before trim (MiB)": "300 [300-300]",
            "RssAnon after trim (MiB)": "200 [200-200]", "failures": "0"})

    def test_the_report_of_b6_compares_with_file_and_with_bitcode_in_pairs(self):
        self.run_b6("--reps", "2")
        for configuration, tables in (("file, 2 threads", 1), ("bitcode, 2 threads", 1),
                                      ("roundtrip, 2 threads", 2)):
            self.assertEqual(len(self.reported_rows(configuration)[1:]), tables, configuration)
        for row in self.reported_rows("roundtrip, 2 threads")[1:]:
            self.assertEqual(row["load (s)"], "-12.5 % [-12.5 to -12.5] 2/2")
            self.assertEqual(row["analysis (s)"], "+0.0 % [+0.0 to +0.0] 0/2")

    def test_a_campaign_that_is_not_whole_fails_and_keeps_its_results(self):
        run = "two, roundtrip, 2 threads, repetition 0"
        for fault, problem in (
                ("crash", run + ": exited with 1"),
                ("failure", run + ": /a.cpp failed: a.cpp:1:1: error: no"),
                ("no digest", run + ": /a.cpp has no digest"),
                ("no source", run + ": /a.cpp is missing"),
                ("other bitcode", "/a.cpp has 2 different bitcodes: two, file, 1 thread, "
                                  "repetition 0; " + run)):
            with self.subTest(fault):
                ran = self.run_b6("--reps", "1", fault=fault)
                self.assertEqual(ran.returncode, 1, ran.stdout)
                self.assertIn(problem + "\n", ran.stdout)
                self.assertEqual(len(list(self.out.glob("b6/two/*/rep0/meta.json"))), 10)
                self.assertIn("- " + problem + "\n",
                              self.command("report", "--out", str(self.out)).stdout)

    def test_b7a_measures_file_with_each_plan_of_its_corpus(self):
        ran = self.run_b7("b7a", "--bench", "v=%s" % (self.directory / "bench"), "--pch", "/plans")
        self.assertEqual(ran.returncode, 0, ran.stdout)
        asked = self.commands_of("b7a")
        self.assertEqual(asked["file, 2 threads"], {"mode": "file", "jobs": "2"})
        self.assertEqual(asked["strict, 1 thread"],
                         {"mode": "file", "jobs": "1", "pch": "/plans/two/strict.json"})
        self.assertEqual({command.get("pch", "").split("/")[-1] for command in asked.values()},
                         {"", "prefix.json", "prefix-instantiated.json", "strict.json",
                          "strict-instantiated.json", "common-instantiated.json"})
        self.assertEqual(len(asked), 12)
        row = self.reported_rows("strict, templates instantiated, 2 threads")[0]
        self.assertEqual(row["making the headers (s)"], "1.50 [1.50-1.50]")

    def test_a_plan_gives_its_own_bitcode_but_always_the_same(self):
        bench = ("--bench", "v=%s" % (self.directory / "bench"), "--pch", "/plans")
        ran = self.run_b7("b7a", *bench, fault="other bitcode", at="strict.json")
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertIn("/a.cpp has 2 different bitcodes: two, strict, 1 thread, repetition 0; "
                      "two, strict, 2 threads, repetition 0\n", ran.stdout)

    def test_b7b_gives_each_clang_the_same_jobs(self):
        ran = self.run_b7("b7b-clang", "--bench", "v=%s" % (self.directory / "bench"),
                          "--clang", "apt=/apt/clang", "--clang", "fedora=/fedora/clang")
        self.assertEqual(ran.returncode, 0, ran.stdout)
        self.assertEqual(self.commands_of("b7b-clang"), {
            "clang of %s, %s" % (name, threads):
                {"mode": "process", "jobs": jobs, "clang": "/%s/clang" % name}
            for name in ("apt", "fedora") for jobs, threads in (("1", "1 thread"),
                                                                ("2", "2 threads"))})
        rows = self.reported_rows("clang of fedora, 2 threads")
        self.assertEqual(rows[0]["largest process (MiB)"], "100 [100-100]")
        self.assertEqual(rows[1]["load (s)"], "+0.0 % [+0.0 to +0.0] 0/1")

    def test_b7b_measures_compilerlib_linked_with_each_build(self):
        ran = self.run_b7("b7b-lib", *(argument for name in ("apt", "fedora") for argument in
                                       ("--bench", "%s=%s" % (name, self.directory / "bench"))))
        self.assertEqual(ran.returncode, 0, ran.stdout)
        self.assertEqual(self.commands_of("b7b-lib"), {
            "compilerlib on %s, %s" % (name, threads): {"mode": "file", "jobs": jobs}
            for name in ("apt", "fedora") for jobs, threads in (("1", "1 thread"),
                                                                ("2", "2 threads"))})
        self.assertEqual(len(self.reported_rows("compilerlib on fedora, 1 thread")), 2)

    def test_b9_measures_the_same_ways_as_b7b(self):
        benches = [("apt", "/apt"), ("coretrace", "/coretrace")]
        self.assertEqual(compilation.campaign_configs("b9-consumers", benches),
                         compilation.campaign_configs("b7b-lib", benches))
        self.assertEqual(compilation.MEASURES["b9-consumers"], compilation.MEASURES["b7b-lib"])

    def test_the_campaign_of_a_peak_runs_each_build_at_one_thread(self):
        benches = [("apt", "/b/apt"), ("coretrace", "/b/coretrace")]
        self.assertEqual(compilation.campaign_configs("b9-peak", benches), [
            ("compilerlib on apt, 1 thread", "/b/apt", ["--mode", "file", "--jobs", "1"]),
            ("compilerlib on coretrace, 1 thread", "/b/coretrace",
             ["--mode", "file", "--jobs", "1"])])

    def test_the_corpus_of_catch2_is_the_sources_of_its_library(self):
        root = self.directory / "catch2"
        root.mkdir()
        (root / "compile_commands.json").write_text(json.dumps(
            [{"directory": str(root), "file": str(root / file),
              "command": "clang++ -Isrc -std=c++14 -o x.o -c " + str(root / file)}
             for file in ("src/catch2/b.cpp", "src/catch2/a.cpp", "examples/c.cpp")]))
        subprocess.run([sys.executable, "-B", compilation.__file__, "corpus", "catch2", "--root",
                        str(root), "--build", str(root), "--out", str(root / "corpus.json")],
                       check=True, stdout=subprocess.DEVNULL)
        self.assertEqual(json.loads((root / "corpus.json").read_text()), [
            {"directory": str(root), "file": str(root / "src" / "catch2" / name),
             "arguments": ["-Isrc", "-std=c++14", "-c"]} for name in ("a.cpp", "b.cpp")])

    def test_a_corpus_gives_every_source_the_arguments_added_to_it(self):
        (self.directory / "a.c").write_text("")
        (self.directory / "b.c").write_text("")
        out = self.directory / "lua.json"
        made = self.command("corpus", "lua", "--src", str(self.directory), "--out", str(out),
                            "--argument=--target=x86_64-pc-linux-gnu", "--argument=-fPIE")
        self.assertEqual(made.returncode, 0, made.stdout)
        self.assertEqual([unit["arguments"][-3:] for unit in json.loads(out.read_text())],
                         [["-c", "--target=x86_64-pc-linux-gnu", "-fPIE"]] * 2)

    def test_a_campaign_cut_short_by_its_deadline_fails(self):
        ran = self.run_b6("--reps", "1", "--deadline-min", "0")
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertIn("two, file, 1 thread, repetition 0: no result\n", ran.stdout)

    def test_a_campaign_without_a_source_fails(self):
        (self.directory / "two.json").write_text("[]")
        ran = self.run_b6("--reps", "1")
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertIn("no source\n", ran.stdout)

    def test_a_mode_without_bitcode_or_other_options_is_no_problem(self):
        for campaign in ("b4", "b5"):
            ran = self.run_b6("--reps", "1", campaign=campaign)
            self.assertEqual(ran.returncode, 0, ran.stdout)


if __name__ == "__main__":
    unittest.main()
