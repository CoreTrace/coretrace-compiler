#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""What the runs of compile_time.py say: statistics, checks, comparisons and the report."""

import statistics

# In percent. It helps to read the report and refuses nothing.
MARGIN = 2.0


# ---- Statistics ---------------------------------------------------------------------------------

def lowest_rank(count):
    """The rank, from 1, of the mean of two differences where their 95 % interval starts, or 0
    when there are too few of them for one."""
    # How many of the 2^count ways to give a sign to the ranks 1 to count give each sum.
    ways = [1] + [0] * (count * (count + 1) // 2)
    for rank in range(1, count + 1):
        for total in range(len(ways) - 1, rank - 1, -1):
            ways[total] += ways[total - rank]
    below = tail = 0
    while 2 * (tail + ways[below]) <= 0.05 * 2 ** count:
        tail += ways[below]
        below += 1
    return below


def interval(differences):
    """The Hodges-Lehmann estimate of paired differences, and its exact 95 % interval, the one of
    Wilcoxon's signed-rank test. It takes the pairs for independent and their differences for
    symmetric around their centre, but not for normal."""
    means = sorted((one + other) / 2 for index, one in enumerate(differences)
                   for other in differences[:index + 1])
    rank = lowest_rank(len(differences))
    if rank == 0:
        return statistics.median(means), None, None
    return statistics.median(means), means[rank - 1], means[-rank]


def verdict(change, noise):
    """What a change means, for a measure where less is better. In this order:
      improved, regressed  the whole interval of the change lies beyond the noise, the largest
                           bound of what separates two runs of the base, whichever its sign
      stable               both intervals lie within the margin
      unclear              the rest, too few repetitions included
    A change beyond the noise comes first: a small one counts even within the margin."""
    _, low, high = change
    _, *bounds = noise
    if low is None or None in bounds:
        return "unclear"
    widest = max(abs(bound) for bound in bounds)
    if high < -widest:
        return "improved"
    if low > widest:
        return "regressed"
    return "stable" if max(widest, -low, high) <= MARGIN else "unclear"
