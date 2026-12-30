#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Tests of compile_report.py: python3 scripts/bench/test_compile_report.py"""

import unittest

import compile_report


class Interval(unittest.TestCase):
    def test_has_the_rank_that_the_tables_of_wilcoxon_give(self):
        # The critical values of the signed-rank test, two-sided at 5 %, in any handbook.
        for count, critical in {6: 0, 7: 2, 8: 3, 9: 5, 10: 8, 12: 13, 15: 25, 20: 52}.items():
            self.assertEqual(compile_report.lowest_rank(count), critical + 1)

    def test_of_a_known_series(self):
        # Six differences: from the smallest one to the largest. The middle of the 21 means of
        # two of them is the 11th: 1, 1.5, 2, 2, 2.5, 2.5, 3, 3, 3, 3.5, 3.5, 4, ...
        self.assertEqual(compile_report.interval([1, 2, 3, 4, 5, 12]), (3.5, 1, 12))

    def test_does_not_depend_on_the_order(self):
        self.assertEqual(compile_report.interval([3, -1, 2, 0, 5, 1, 4]),
                         compile_report.interval([-1, 0, 1, 2, 3, 4, 5]))

    def test_of_equal_values_is_that_value(self):
        self.assertEqual(compile_report.interval([0.0] * 9), (0, 0, 0))
        self.assertEqual(compile_report.interval([-3.0] * 9), (-3, -3, -3))

    def test_needs_six_repetitions(self):
        self.assertEqual(compile_report.interval([1, 2, 3, 4, 5]), (3, None, None))
        self.assertEqual(compile_report.interval([2]), (2, None, None))


if __name__ == "__main__":
    unittest.main()
