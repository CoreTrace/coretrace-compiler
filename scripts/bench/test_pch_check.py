#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Tests pch_check.py on small texts of LLVM IR: python3 scripts/bench/test_pch_check.py"""

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

import pch_check

class Verdicts(unittest.TestCase):
    """What a precompiled header does to a program, from the program compiled alone and with it."""

    def test_each_outcome(self):
        code, other, error = ("code", ""), ("other", ""), (None, "a.cpp:1:1: error: no")
        for alone, after, verdict in (
                (code, code, "same code"),
                (code, other, "other code, silently"),
                (code, error, "refused"),
                (error, code, "compiles, silently, what does not compile alone"),
                (error, error, "does not compile either way")):
            self.assertEqual(pch_check.verdict(alone, after), verdict)


class AnalyzerReports(unittest.TestCase):
    def report(self, *diagnostics):
        return {"functions": [], "diagnostics": [
            {"id": "diag-%d" % i, "ruleId": rule, "location": {"file": "a.cpp", "startLine": line},
             "details": {"message": "m"}} for i, (rule, line) in enumerate(diagnostics)]}

    def test_the_rank_of_an_alert_is_no_difference(self):
        self.assertEqual(pch_check.report_changes(self.report(("A", 1), ("B", 2)),
                                                  self.report(("B", 2), ("A", 1))), ([], []))

    def test_an_alert_that_is_gone_and_a_new_one(self):
        gone, new = pch_check.report_changes(self.report(("A", 1), ("B", 2)),
                                             self.report(("A", 1), ("C", 3)))
        self.assertEqual([alert["ruleId"] for alert in gone], ["B"])
        self.assertEqual([alert["ruleId"] for alert in new], ["C"])

    def test_the_analyzer_runs_on_the_bitcode_of_each_way(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # Reports one alert per input, and one more when an input holds the word "worse".
            analyzer = root / "analyzer"
            analyzer.write_text(
                "#!/usr/bin/env python3\nimport json, sys\n"
                "inputs = [a for a in sys.argv[1:] if a.endswith('.bc')]\n"
                "alerts = [{'id': str(i), 'ruleId': 'R', 'location': {'file': a}}\n"
                "          for i, a in enumerate(inputs)]\n"
                "alerts += [{'id': 'x', 'ruleId': 'W'} for a in inputs\n"
                "           if 'worse' in open(a).read()]\n"
                "print(json.dumps({'functions': [], 'diagnostics': alerts}))\n")
            analyzer.chmod(analyzer.stat().st_mode | stat.S_IXUSR)
            for way, text in (("alone", "code"), ("strict", "code"), ("common", "worse")):
                os.makedirs(root / way)
                for index in range(2):
                    (root / way / ("%d.bc" % index)).write_text(text)
            found = pch_check.compare_analyses(str(analyzer), str(root), ["strict", "common"])
            self.assertEqual(found["alone"], {"alerts": 2, "exit": 0})
            self.assertEqual(found["strict"], {"alerts": 2, "exit": 0, "same_report": True,
                                               "gone": [], "new": []})
            self.assertFalse(found["common"]["same_report"])
            self.assertEqual([alert["ruleId"] for alert in found["common"]["new"]], ["W", "W"])


class Flags(unittest.TestCase):
    def test_the_warnings_are_asked_of_the_sources_and_of_their_headers(self):
        with tempfile.TemporaryDirectory() as directory:
            units = [{"directory": "/", "file": "/a.cpp", "arguments": ["-O2"]}]
            plan = {"headers": [{"directory": "/", "file": "/h.hpp", "arguments": ["-O2"]}],
                    "sources": {"/a.cpp": 0}}
            path = Path(directory, "plan.json")
            path.write_text(json.dumps(plan))
            asked = pch_check.with_arguments(units, ["-Wall"])
            self.assertEqual(asked[0]["arguments"], ["-O2", "-Wall"])
            again = pch_check.plan_with_arguments(str(path), ["-Wall"])
            self.assertEqual(again["headers"][0]["arguments"], ["-O2", "-Wall"])
            self.assertEqual(again["sources"], {"/a.cpp": 0})


if __name__ == "__main__":
    unittest.main()
