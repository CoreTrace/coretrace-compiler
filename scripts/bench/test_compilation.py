#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Tests compilation.py: python3 scripts/bench/test_compilation.py"""

import json
import tempfile
import unittest
from pathlib import Path

import compilation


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


if __name__ == "__main__":
    unittest.main()
