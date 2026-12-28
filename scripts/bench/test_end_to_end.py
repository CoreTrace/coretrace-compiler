#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Tests end_to_end.py, the analyzer, compile_bench and clang replaced:
python3 scripts/bench/test_end_to_end.py"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import end_to_end
from test_pch import CLANG

# Gives the report of an analysis, what --timing tells of it, and what the probe writes. With
# FAULT, the runs of the build `new` that take precompiled headers go wrong.
ANALYZER = """#!/usr/bin/env python3
import json, os, sys, time
options = dict(argument.lstrip("-").split("=", 1) for argument in sys.argv[1:] if "=" in argument)
commands = json.load(open(options["compdb"]))
taking = [unit for unit in commands if "-include-pch" in unit["arguments"]]
for unit in taking:
    assert os.path.exists(unit["arguments"][unit["arguments"].index("-include-pch") + 1])
fault = os.environ.get("FAULT") if taking and "/new/" in sys.argv[0] else None
if fault == "crash":
    sys.exit(3)
state = {"clock": time.monotonic(), "user": 0.0, "system": 0.0, "minor_faults": 7,
         "heap_used_bytes": 3 << 20, "heap_free_bytes": 1 << 20, "RssAnon_kib": 4096}
if fault != "no probe":
    json.dump({"loaded": state, "trimmed": dict(state, RssAnon_kib=3072)},
              open(os.environ["LOAD_PROBE"], "w"))
sources = [unit["file"] for unit in commands]
print(json.dumps({"diagnostics": [], "files": sources, "other": fault == "other report"}))
calls = len(sources) + (fault == "compiled twice")
sys.stderr.write("a.cpp:1:1: warning: padding\\nHotspot summary (top 2 / 2):\\n"
                 "  1. input.compiler.invoke.cwd total_ms=1500.000 avg_ms=750.000 max_ms=800.000 "
                 "calls=%d share_pct=75.000\\n"
                 "  2. app.shared_loading.call_graph total_ms=500.000 avg_ms=500.000 "
                 "max_ms=500.000 calls=1 share_pct=25.000\\n" % calls)
"""
BENCH = """#!/usr/bin/env python3
import json, sys
options = dict(zip(sys.argv[2::2], sys.argv[3::2]))
assert sys.argv[1] == "headers" and options["--jobs"] in ("1", "2")
for index in range(len(json.load(open(options["--pch"]))["headers"])):
    open("%s/header-%d.pch" % (options["--tmp"], index), "w").close()
json.dump({"headers": []}, open(options["--out"], "w"))
"""


class Intervals(unittest.TestCase):
    def test_the_exact_interval_of_the_signed_rank_test(self):
        # Of 6 pairs, the exact 95 % interval is the whole range of the mean of two differences.
        self.assertEqual(end_to_end.interval([1.0, 2.0, 3.0, 4.0, 5.0, 6.0]), (3.5, 1.0, 6.0))
        # Of 5, none reaches 95 %.
        self.assertEqual(end_to_end.interval([1.0, 2.0, 3.0, 4.0, 5.0]), (3.0, None, None))

    def test_a_difference_is_between_runs_of_the_same_repetition(self):
        runs = [{"rep": rep, "load": 0.9 * (rep + 1)} for rep in range(8)]
        reference = [{"rep": rep, "load": float(rep + 1)} for rep in reversed(range(8))]
        self.assertEqual(end_to_end.paired(runs, reference, "load"), "-10.0 % [-10.0; -10.0] 8/8")


class Campaign(unittest.TestCase):
    """Two sources that share two headers, analysed by two builds."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        for name in ("include", "apt", "new"):
            (self.root / name).mkdir()
        for name, text in (("include/a.h", "class a;\n"), ("include/b.h", "class b;\n"),
                           ("one.cpp", "#include <a.h>\n#include <b.h>\nint one;\n"),
                           ("two.cpp", "#include <b.h>\n#include <a.h>\nint two;\n")):
            (self.root / name).write_text(text)
        for build in ("apt", "new"):
            for name, text in (("stack_usage_analyzer", ANALYZER), ("compile_bench", BENCH),
                               ("clang", CLANG), ("clang.version", "20.1.8")):
                (self.root / build / name).write_text(text)
                (self.root / build / name).chmod(0o755)
        (self.root / "corpus.json").write_text(json.dumps(
            [{"directory": str(self.root), "file": str(self.root / name),
              "arguments": ["-isystem", str(self.root / "include"), "-c"]}
             for name in ("one.cpp", "two.cpp")]))

    def run_campaign(self, *more, fault=""):
        return subprocess.run(
            [sys.executable, "-B", end_to_end.__file__, "run", "--out", str(self.root / "out"),
             "--corpus", str(self.root / "corpus.json"), "--resource-dir", "/clang",
             *("--build=%s=%s" % (name, self.root / name) for name in ("apt", "new")), *more],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            env=dict(os.environ, FAULT=fault))

    def metas(self):
        return {(meta["config"], meta["threads"], meta["rep"]): meta for meta in
                (json.loads(path.read_text()) for path in self.root.glob("out/*/rep*/meta.json"))}

    def test_each_configuration_does_its_own_steps(self):
        ran = self.run_campaign("--reps", "2")
        self.assertEqual(ran.returncode, 0, ran.stdout)
        metas = self.metas()
        self.assertEqual(len(metas), 2 * 2 * 2 * 2)
        self.assertEqual({(config, tuple(meta["steps"])) for (config, _, _), meta in metas.items()},
                         {("apt", ("analysis",)), ("new", ("analysis",)),
                          ("apt, headers", ("plan", "headers", "verify", "analysis")),
                          ("new, headers", ("plan", "headers", "verify", "analysis"))})
        analysis = metas["new, headers", 2, 1]["steps"]["analysis"]["command"]
        self.assertIn("--jobs=2", analysis)
        self.assertTrue(analysis[0].startswith(str(self.root / "new")))

    def test_the_configurations_rotate(self):
        self.run_campaign("--reps", "2")
        started = sorted((meta["steps"]["analysis"]["start"], key) for key, meta in
                         self.metas().items())
        self.assertEqual([key[:2] for _, key in started[:2]], [("apt", 1), ("new", 1)])
        self.assertEqual(started[8][1][:2], ("new", 1))

    def test_the_report_tells_the_times_apart(self):
        self.run_campaign("--reps", "1", "--threads", "1")
        text = (self.root / "out" / "report.md").read_text()
        for column in ("nothing kept", "headers kept", "plan", "headers", "verify", "load",
                       "after the load", "app.shared_loading.call_graph"):
            self.assertIn(column, text)
        metrics = end_to_end.collect(self.root / "out")[("new, headers", 1)][0]
        steps = self.metas()["new, headers", 1, 0]["steps"]
        self.assertAlmostEqual(metrics["nothing kept"], sum(
            steps[name]["wall"] for name in ("plan", "headers", "analysis")))
        self.assertAlmostEqual(metrics["headers kept"],
                               steps["verify"]["wall"] + steps["analysis"]["wall"])
        self.assertAlmostEqual(metrics["load"] + metrics["after the load"],
                               steps["analysis"]["wall"])
        self.assertEqual((metrics["anon_loaded"], metrics["anon_trimmed"]), (4.0, 3.0))
        self.assertEqual(metrics["phases"], {"input.compiler.invoke.cwd": 1.5,
                                             "app.shared_loading.call_graph": 0.5})

    def test_results_that_are_not_whole_fail_and_are_kept(self):
        run = "new, headers, 1 thread, repetition 0"
        for fault, problem in (("crash", run + ": analysis exited with 3"),
                               ("no probe", run + ": no reading at the end of the load"),
                               ("compiled twice", run + ": 3 compilations for 2 sources"),
                               ("other report", "2 different reports: ")):
            with self.subTest(fault):
                ran = self.run_campaign("--reps", "1", "--threads", "1", fault=fault)
                self.assertEqual(ran.returncode, 1, ran.stdout)
                self.assertIn(problem, ran.stdout)
                self.assertIn(problem, (self.root / "out" / "report.md").read_text())
                self.assertEqual(len(self.metas()), 4)

    def test_builds_alone_are_each_compared_with_those_before(self):
        ran = self.run_campaign("--reps", "2", "--threads", "2", "--no-headers",
                                "--build=again=%s" % (self.root / "new"))
        self.assertEqual(ran.returncode, 0, ran.stdout)
        self.assertEqual(sorted(self.metas()), [
            (name, 2, rep) for name in ("again", "apt", "new") for rep in (0, 1)])
        text = (self.root / "out" / "report.md").read_text()
        self.assertIn("Against apt, in pairs:\n\n| measure | new | again |", text)
        self.assertIn("Against new, in pairs:\n\n| measure | again |", text)
        self.assertNotIn("Both together", text)
        self.assertNotIn("headers", text)
        self.assertNotIn("nothing kept", text)
        self.assertIn("| the analyzer (s) |", text)

    def test_a_campaign_cut_short_fails(self):
        ran = self.run_campaign("--reps", "1", "--deadline-min", "0")
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertIn("apt, 1 thread, repetition 0: no result", ran.stdout)


if __name__ == "__main__":
    unittest.main()
