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


class Verdict(unittest.TestCase):
    """The change, then the noise, each as interval() gives it, in percent."""

    def check(self, expected, change, noise):
        self.assertEqual(compile_report.verdict(change, noise), expected)
        # The base's two runs have no order: the noise counts the same in both directions.
        centre, low, high = noise
        if low is not None:
            self.assertEqual(compile_report.verdict(change, (-centre, -high, -low)), expected)

    def test_a_change_beyond_the_noise_has_a_direction(self):
        self.check("improved", (-12, -13, -11), (0, -0.8, 0.5))
        self.check("regressed", (8, 6, 10), (0.1, -1.2, 0.9))

    def test_equal_values_are_stable(self):
        self.check("stable", (0, 0, 0), (0, 0, 0))

    def test_a_change_near_zero_is_stable(self):
        self.check("stable", (-0.3, -0.7, 0.1), (0.1, -0.5, 0.5))

    def test_a_change_that_leaves_zero_out_but_not_the_noise_is_no_change(self):
        self.check("stable", (-1, -1.4, -0.6), (0.3, -0.2, 1))
        self.check("unclear", (-3, -4, -2.5), (1, -1, 3))

    def test_a_change_that_only_touches_the_noise_is_no_change(self):
        self.check("stable", (-1.2, -1.5, -0.8), (0, -0.8, 0.1))
        self.check("stable", (1.2, 0.8, 1.5), (0, -0.1, 0.8))

    def test_a_change_beyond_the_noise_counts_even_within_the_margin(self):
        self.check("improved", (-1.2, -1.5, -0.9), (0, -0.8, 0.8))
        self.check("regressed", (1.2, 0.9, 1.5), (0, -0.8, 0.8))

    def test_the_margin_holds_its_own_bounds(self):
        self.check("stable", (0, -2, 2), (0, -2, 2))
        self.check("unclear", (0, -2.1, 1), (0, -1, 1))
        self.check("unclear", (0, -1, 2.1), (0, -1, 1))

    def test_a_noise_beyond_the_margin_hides_a_small_change(self):
        self.check("unclear", (-0.1, -0.2, 0.1), (0, -6, 6))

    def test_a_large_change_shows_through_a_large_noise(self):
        self.check("improved", (-19, -24, -14), (0, -12.8, 11.4))

    def test_too_few_repetitions_tell_nothing(self):
        self.check("unclear", (-50, None, None), (0, None, None))
        self.check("unclear", (-50, -51, -49), (0, None, None))


if __name__ == "__main__":
    unittest.main()
