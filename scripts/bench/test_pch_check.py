#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Tests pch_check.py on small texts of LLVM IR: python3 scripts/bench/test_pch_check.py"""

import unittest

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


if __name__ == "__main__":
    unittest.main()
