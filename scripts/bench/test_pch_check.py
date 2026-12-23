#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Tests pch_check.py on small texts of LLVM IR: python3 scripts/bench/test_pch_check.py"""

import json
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
