#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Tests compilation.py, compile_bench replaced: python3 scripts/bench/test_compilation.py"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import compilation

# Gives what `compile_bench load` writes, without compiling.
BENCH = """#!/usr/bin/env python3
import argparse, json
parser = argparse.ArgumentParser()
parser.add_argument("command")
for name in ("--compdb", "--mode", "--tmp", "--out", "--jobs", "--consumer-passes"):
    parser.add_argument(name)
for name in ("--consumer", "--keep-ast", "--keep-heap"):
    parser.add_argument(name, action="store_true")
options = parser.parse_args()
steps = ("compile", "serialize", "write", "read", "parse", "cleanup", "treatment")
units = [dict({step: 1.0 for step in steps}, file=entry["file"], ok=True, bytes=1, sha256="one")
         for entry in json.load(open(options.compdb))]
json.dump({"load_wall": 7.0, "load_cpu_user": 5.0, "load_cpu_system": 1.25,
           "load_minor_faults": 3000, "memory_loaded": {"RssAnon_kib": 300 * 1024},
           "trim_wall": 0.5, "memory_trimmed": {"RssAnon_kib": 200 * 1024},
           "consumer_wall": 2.0, "failures": 0, "units": units}, open(options.out, "w"))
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

    def command(self, *arguments):
        return subprocess.run([sys.executable, "-B", compilation.__file__, *arguments],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def run_b6(self, *arguments):
        return self.command("run", "--campaign", "b6", "--out", str(self.out),
                            "--bench", "v=%s" % (self.directory / "bench"),
                            "--corpus", "two=%s" % (self.directory / "two.json"), *arguments)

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
        reported = self.command("report", "--out", str(self.out))
        self.assertEqual(reported.returncode, 0, reported.stdout)
        lines = [[cell.strip() for cell in line.strip("|").split("|")]
                 for line in reported.stdout.splitlines() if line.startswith("|")]
        row = dict(zip(lines[0], next(line for line in lines if line[0] == "roundtrip, 2 threads")))
        self.assertGreater(float(row.pop("peak RSS (MiB)").split()[0]), 0)
        self.assertEqual(row, {
            "configuration": "roundtrip, 2 threads", "runs": "2", "load (s)": "7.00 [7.00-7.00]",
            "system (s)": "1.25 [1.25-1.25]", "page faults (thousands)": "3 [3-3]",
            "analysis (s)": "2.00 [2.00-2.00]", "load, trim and analysis (s)": "9.50 [9.50-9.50]",
            "RssAnon before trim (MiB)": "300 [300-300]",
            "RssAnon after trim (MiB)": "200 [200-200]", "failures": "0"})


if __name__ == "__main__":
    unittest.main()
