#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""The tables and the figures of amdahl-law.md, from amdahl-law.csv alone.

  amdahl-law.py            fails if a table or a figure is not what the data give
  amdahl-law.py --write    writes them

A line of the data is one run of the analyzer. Two builds are compared run by run, within one
repetition on one machine. A difference is the median of the means of two of them (Hodges-Lehmann),
with its exact 95 % interval (Wilcoxon).
"""

import csv
import itertools
import re
import statistics
import sys
from html import escape
from pathlib import Path

HERE = Path(__file__).resolve().parent
DOCUMENT = HERE / "amdahl-law.md"
MAIN = ("53197382507", "b9")
COMPARISONS = (("apt", "R2"), ("apt", "R4"), ("R2", "R4"))
# The shares of ownership::solve in the samples of two phases, and of the copies of its state in
# solve, in a profile taken on macOS: coretrace-stack-analyzer#304.
SOLVE = {"summaries": 0.716, "modules": 0.555}
COPIES = {"summaries": 0.423, "modules": 0.437}
median = statistics.median


# ---- The law --------------------------------------------------------------------------------

def speedup(p, s):
    """Of the whole, when a part that takes the share p of the time becomes s times faster."""
    return 1 / ((1 - p) + p / s)


def change(factor):
    """What a speedup does to a time, in %."""
    return 100 * (1 / factor - 1)


def interval(values):
    means = sorted((values[i] + values[j]) / 2 for i in range(len(values)) for j in range(i + 1))
    # How many of the choices of signs give each sum of ranks.
    ranks = [0] * (len(means) + 1)
    for signs in itertools.product((0, 1), repeat=len(values)):
        ranks[sum(rank for rank, sign in enumerate(signs, 1) if sign)] += 1
    tail = below = 0
    while 2 * (tail + ranks[below]) <= 0.05 * 2 ** len(values):
        tail += ranks[below]
        below += 1
    return median(means), means[below - 1], means[-below]


# ---- The data -------------------------------------------------------------------------------

def load():
    """{(run, campaign): {build: [run of the analyzer, by repetition]}}"""
    found = {}
    with open(HERE / "amdahl-law.csv", newline="") as file:
        for row in csv.DictReader(file):
            one = {name[:-2]: float(value) for name, value in row.items() if name.endswith("_s")}
            one["rest"] = one["total"] - one["load"]
            one["other"] = one["rest"] - one["summaries"] - one["modules"]
            one["processor"] = row["processor"]
            found.setdefault((row["run"], row["campaign"]), {}).setdefault(
                row["build"], []).append(one)
    return found


def compared(before, after):
    """What the law says of two builds, and what was seen, for each repetition."""
    shares = [a["load"] / a["total"] for a in before]
    factors = [a["load"] / b["load"] for a, b in zip(before, after)]
    wholes = [speedup(p, s) for p, s in zip(shares, factors)]
    return {
        "p": median(shares), "s": median(factors),
        "predicted": interval([change(whole) for whole in wholes]),
        "predicted s": interval([a["total"] / whole - a["total"]
                                 for a, whole in zip(before, wholes)]),
        "seen": interval([100 * (b["total"] / a["total"] - 1) for a, b in zip(before, after)]),
        "seen s": interval([b["total"] - a["total"] for a, b in zip(before, after)]),
        "gap s": interval([b["rest"] - a["rest"] for a, b in zip(before, after)]),
        "rest": interval([100 * (b["rest"] / a["rest"] - 1) for a, b in zip(before, after)]),
    }


# ---- The tables -----------------------------------------------------------------------------

def signed(value, digits=1):
    text = "%+.*f" % (digits, value)
    return text.replace("-", "\N{MINUS SIGN}")


def ranged(triple, digits=1):
    return "%s [%s; %s]" % tuple(signed(value, digits) for value in triple)


def table(header, rows):
    return "\n".join("| %s |" % " | ".join(row)
                     for row in [header, ["---"] + ["---:"] * (len(header) - 1), *rows])


def middle(builds, build, name):
    return median([run[name] for run in builds[build]])


def where(builds):
    rows = []
    for build in builds:
        share = median([run["load"] / run["total"] for run in builds[build]])
        rows.append([build, *("%.1f s" % middle(builds, build, name) for name in (
            "total", "load", "rest", "summaries", "modules", "other")), "%.1f %%" % (100 * share)])
    return table(["Build", "Whole run", "Load", "Rest", "of which summaries",
                  "of which modules", "of which other", "Share of the load, *p*"], rows)


def steps(builds):
    lines = []
    for before, after in COMPARISONS:
        found = compared(builds[before], builds[after])
        p, s = round(found["p"], 3), round(found["s"], 3)
        whole = speedup(p, s)
        lines += ["%s to %s: p = %.3f, s = %.3f" % (before, after, p, s),
                  "  S = 1 / ((1 - %.3f) + %.3f / %.3f)" % (p, p, s),
                  "    = 1 / (%.4f + %.4f)" % (1 - p, p / s),
                  "    = %.4f" % whole,
                  "  change of the time = 1 / %.4f - 1 = %+.2f %%" % (whole, change(whole)), ""]
    return "```text\n%s\n```" % "\n".join(lines[:-1])


def against(builds):
    rows = []
    for before, after in COMPARISONS:
        found = compared(builds[before], builds[after])
        rows.append(["%s → %s" % (before, after), "×%.3f" % found["s"],
                     ranged(found["predicted"], 2) + " %", ranged(found["seen"], 2) + " %",
                     signed(found["predicted s"][0]) + " s", signed(found["seen s"][0]) + " s",
                     ranged(found["gap s"], 2) + " s"])
    return table(["Comparison", "Load, *s*", "Predicted", "Observed", "Predicted", "Observed",
                  "Gap: change of the rest"], rows)


def ceilings(builds):
    rows = []
    for build in builds:
        share = median([run["load"] / run["total"] for run in builds[build]])
        rows.append([build, "%.1f %%" % (100 * share), "×%.2f" % (1 / (1 - share)),
                     signed(-100 * share) + " %", "%.1f s" % middle(builds, build, "rest")])
    return table(["Starting from", "*p*", "Highest speedup, 1 / (1 − *p*)",
                  "Largest change of the time", "Time that is left"], rows)


def machines(data):
    rows = []
    for (run, campaign), builds in data.items():
        found = compared(builds["apt"], builds["R2"])
        rows.append(["[%s](https://github.com/CoreTrace/coretrace-compiler/actions/runs/%s)"
                     % (run, run), "Docker options" if campaign == "b9-docker" else "default",
                     builds["apt"][0]["processor"].replace(" Processor", ""),
                     "%.3f" % found["p"], "×%.3f" % found["s"],
                     ranged(found["predicted"]) + " %", ranged(found["seen"]) + " %"])
    return table(["Run", "Options", "Processor", "*p*", "*s*", "Predicted", "Observed"], rows)


def projections(builds):
    """(what becomes faster, its share p, [(s, what the whole run would take)]), from R2."""
    runs = builds["R2"]
    total = middle(builds, "R2", "total")
    share = {name: median([run[name] / run["total"] for run in runs])
             for name in ("load", "summaries")}
    share["solve"] = median([sum(part * run[phase] for phase, part in SOLVE.items()) / run["total"]
                             for run in runs])
    share["copies"] = median([sum(SOLVE[phase] * part * run[phase]
                                  for phase, part in COPIES.items()) / run["total"]
                              for run in runs])
    names = {"load": "the load (LLVM)", "summaries": "the cross-file summaries",
             "solve": "`ownership::solve`, estimated share",
             "copies": "the copies in `solve`, estimated share"}
    return total, [(names[key], share[key],
                    [(s, total / speedup(share[key], s)) for s in (1.1, 1.5, 2, float("inf"))])
                   for key in names]


def projected(builds):
    total, rows = projections(builds)
    return table(["What becomes faster", "Share of R2's run, *p*", "×1.1", "×1.5", "×2",
                  "it takes no time"],
                 [[name, "%.1f %%" % (100 * p), *("%.0f s (%s %%)" % (
                     left, signed(100 * (left / total - 1), 0)) for _, left in times)]
                  for name, p, times in rows])


# ---- The figures ----------------------------------------------------------------------------

INK, QUIET, GRID = "#191919", "#666666", "#e4e4e4"
BLUE, ORANGE, AQUA, YELLOW = "#257de0", "#f47230", "#00b894", "#f2a600"
GRAY = "#8c8c8c"


def text(x, y, content, size=13, color=INK, anchor="start", weight="normal"):
    return ('<text x="%.1f" y="%.1f" font-size="%d" fill="%s" text-anchor="%s" '
            'font-weight="%s">%s</text>' % (x, y, size, color, anchor, weight, escape(content)))


def rect(x, y, width, height, color, rounded=0):
    return '<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" rx="%d" fill="%s"/>' % (
        x, y, width, height, rounded, color)


def line(x1, y1, x2, y2, color=GRID, width=1, dash=""):
    return '<line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f" stroke="%s" stroke-width="%d"%s/>' % (
        x1, y1, x2, y2, color, width, ' stroke-dasharray="%s"' % dash if dash else "")


def figure(width, height, title, subtitle, marks):
    return "\n".join([
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %d %d" width="%d" height="%d" '
        'role="img" font-family="system-ui, -apple-system, \'Segoe UI\', sans-serif">'
        % (width, height, width, height),
        "<title>%s</title>" % escape(title), rect(0, 0, width, height, "#ffffff"),
        text(24, 32, title, 16, weight="600"), text(24, 52, subtitle, 13, QUIET), *marks,
        "</svg>", ""])


def figure_of_time(builds):
    left, scale, marks = 70, 3.9, []
    parts = (("load", "Load: LLVM and Clang", BLUE, "#ffffff"),
             ("summaries", "Cross-file summaries", ORANGE, INK),
             ("modules", "Analysis of the modules", AQUA, INK), ("other", "Other", YELLOW, INK))
    x = left
    for _, name, color, _ in parts:
        marks += [rect(x, 70, 12, 12, color, 2), text(x + 18, 81, name, 13, QUIET)]
        x += 44 + 7.2 * len(name)
    for tick in range(0, 126, 25):
        x = left + tick * scale
        marks += [line(x, 98, x, 232), text(x, 250, "%d s" % tick, 12, QUIET, "middle")]
    for row, build in enumerate(builds):
        y, x = 106 + 42 * row, left
        marks.append(text(left - 10, y + 19, build, 13, INK, "end", "600"))
        for name, _, color, ink in parts:
            width = middle(builds, build, name) * scale
            # Two pixels of the background part two segments.
            marks.append(rect(x, y, width - 2, 28, color, 2))
            if width > 60:
                marks.append(text(x + width / 2, y + 19, "%.1f" % middle(builds, build, name), 13,
                                  ink, "middle"))
            x += width
        marks.append(text(x + 6, y + 19, "%.1f s" % middle(builds, build, "total"), 13, INK,
                          weight="600"))
    return figure(740, 266, "Only the load becomes faster",
                  "One run of the analyzer on its own 53 sources, 2 threads, medians of 10 runs",
                  marks)


def figure_of_law(builds):
    left, top, width, height = 60, 84, 590, 250
    found = [compared(builds["apt"], builds[build]) for build in ("R2", "R4")]
    p = found[0]["p"]
    highest = 1 / (1 - p)

    def at(s, whole):
        return left + (s - 1) / 9 * width, top + height - (whole - 1) / 0.8 * height

    marks = []
    for tick in (1, 1.2, 1.4, 1.6, 1.8):
        y = at(1, tick)[1]
        marks += [line(left, y, left + width, y), text(left - 8, y + 4, "×%.1f" % tick, 12, QUIET,
                                                     "end")]
    for tick in (1, 2, 4, 6, 8, 10):
        marks.append(text(at(tick, 1)[0], top + height + 20, "×%d" % tick, 12, QUIET, "middle"))
    marks.append(text(left + width / 2, top + height + 42, "How much faster the load is, s", 13,
                      QUIET, "middle"))
    y = at(1, highest)[1]
    marks += [line(left, y, left + width, y, GRAY, 2, "6 5"),
              text(left + width, y - 8, "ceiling ×%.2f, if the load took no time" % highest, 13,
                   INK, "end")]
    points = " ".join("%.1f,%.1f" % at(1 + i / 20, speedup(p, 1 + i / 20)) for i in range(181))
    marks.append('<polyline points="%s" fill="none" stroke="%s" stroke-width="2"/>'
                 % (points, BLUE))
    for build, one in zip(("R2", "R4"), found):
        whole = median([a["total"] / b["total"] for a, b in zip(builds["apt"], builds[build])])
        x, y = at(one["s"], whole)
        marks += ['<circle cx="%.1f" cy="%.1f" r="6" fill="%s" stroke="#ffffff" '
                  'stroke-width="2"/>' % (x, y, ORANGE),
                  text(x + 12, y + (17 if build == "R2" else 6),
                       "%s, observed: ×%.3f" % (build, whole), 13)]
    return figure(740, 396, "The law, and the two builds",
                  "Speedup of the whole run from apt, where the load takes %.1f %% of the time"
                  % (100 * p), marks)


def figure_of_projections(builds):
    left, scale = 330, 2.35
    total, rows = projections(builds)
    bars = [("R2, measured", total, BLUE)]
    for name, _, times in rows[:3]:
        name = name.replace("`", "").replace(", estimated share", " (estimated share)")
        name = name.replace("the ", "The ").replace(" (LLVM)", "")
        bars += [("%s, twice as fast" % name, times[2][1], ORANGE),
                 ("%s, in no time" % name, times[3][1], ORANGE)]
    marks = [rect(24, 70, 12, 12, BLUE, 2), text(42, 81, "measured", 13, QUIET),
             rect(124, 70, 12, 12, ORANGE, 2),
             text(142, 81, "calculated with the law: nothing of this was built or measured", 13,
                  QUIET)]
    for row, (name, seconds, color) in enumerate(bars):
        y = 100 + 32 * row
        marks += [text(left - 10, y + 15, name, 13, INK, "end"),
                  rect(left, y, seconds * scale, 20, color, 4),
                  text(left + seconds * scale + 8, y + 15, "%.0f s" % seconds, 13)]
    marks.append(line(left, 94, left, 100 + 32 * len(bars), GRAY))
    return figure(740, 112 + 32 * len(bars), "What is left to gain is in the analyzer's own code",
                  "Time of one run, starting from R2", marks)


# ---- The document ---------------------------------------------------------------------------

def main():
    data = load()
    builds = data[MAIN]
    tables = {"where": where(builds), "steps": steps(builds), "against": against(builds),
              "ceilings": ceilings(builds), "machines": machines(data),
              "projected": projected(builds)}
    wanted = {HERE / "amdahl-law-time.svg": figure_of_time(builds),
              HERE / "amdahl-law-curve.svg": figure_of_law(builds),
              HERE / "amdahl-law-projections.svg": figure_of_projections(builds)}

    def fill(match):
        return "%s\n%s\n%s" % (match[1], tables.pop(match[2]), match[3])

    wanted[DOCUMENT] = re.sub(r"(<!-- data: (\w+) -->)\n.*?\n(<!-- end -->)", fill,
                              DOCUMENT.read_text(), flags=re.DOTALL)
    if tables:
        sys.exit("amdahl-law: the document has no place for: %s" % ", ".join(tables))
    if sys.argv[1:] == ["--write"]:
        for path, content in wanted.items():
            path.write_text(content)
        return
    stale = [path.name for path, content in wanted.items()
             if not path.exists() or path.read_text() != content]
    if stale:
        sys.exit("amdahl-law: not what the data give: %s" % ", ".join(stale))
    print("amdahl-law: the tables and the figures are what the data give")


if __name__ == "__main__":
    main()
