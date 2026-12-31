#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""What the runs of compile_time.py say: statistics, checks, comparisons and the report."""

import difflib
import itertools
import math
import statistics
import subprocess
from pathlib import Path

# In percent. It helps to read the report and refuses nothing.
MARGIN = 2.0
# What each repetition runs. The base against itself gives the noise of the machine.
SIDES = ("base", "base again", "head")
METRICS = {"seconds": "Time", "cpu": "CPU time", "peak_kib": "Peak memory"}
# What compare_modules tells of two modules, and whether it is the same bytes.
KINDS = {"same": True, "debug": False, "other": False}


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


# ---- Checks -------------------------------------------------------------------------------------

def label(corpus, options, threads):
    return f"{corpus}, {options}, {threads} thread(s)"


def run_name(corpus, options, threads, repetition, side):
    return f"{label(corpus, options, threads)}, repetition {repetition + 1}, {side}"


def pairs(results):
    """Each corpus with each set of options, whatever the threads."""
    return list(dict.fromkeys((corpus, options) for corpus, options, _ in
                              results["configurations"]))


def identified(entries, names, expected):
    """The expected entries by the values of these names, the first of those that share them; and
    these values for each other entry, a copy or one that is not expected: it stands for nothing."""
    kept, others = {}, []
    for entry in entries:
        key = tuple(entry[name] for name in names)
        if key in expected and key not in kept:
            kept[key] = entry
        else:
            others.append(key)
    return kept, others


def runs_of(results):
    """The runs of the command, each once, and the names of what else the results hold."""
    expected = {(*configuration, repetition, side) for configuration in results["configurations"]
                for repetition in range(results["repetitions"]) for side in SIDES}
    return identified(results["runs"], ("corpus", "options", "threads", "repetition", "side"),
                      expected)


def comparisons_of(results):
    """The comparison of each source, once, and the names of what else the results hold."""
    expected = {(corpus, options, unit["file"]) for corpus, options in pairs(results)
                for unit in results["corpora"][corpus]["units"]}
    return identified(results["outputs"], ("corpus", "options", "file"), expected)


def given(results, kind):
    """The bitcode or the diagnostics that each revision gives for each source, by corpus, options
    and file: every different value, in the order of the runs. More than one is a problem."""
    found = {}
    for (corpus, options, _, _, side), run in runs_of(results)[0].items():
        for unit, source in zip(results["corpora"][corpus]["units"], run.get("sources", [])):
            values = found.setdefault((corpus, options, unit["file"]), {}).setdefault(
                side.split()[0], [])
            if source[kind] not in values:
                values.append(source[kind])
    return found


def confirmed(results):
    """The comparisons that the digests of the runs confirm, by corpus, options and file, and the
    names of those that they contradict. Without a digest of both revisions, it is neither."""
    kept, contradicted, bitcodes = {}, [], given(results, "bitcode")
    for key, entry in comparisons_of(results)[0].items():
        base, head = (bitcodes.get(key, {}).get(side, [None])[0] for side in ("base", "head"))
        if base and head:
            if KINDS.get(entry["kind"]) == (base == head):
                kept[key] = entry
            else:
                contradicted.append(key)
    return kept, contradicted


def is_measure(value):
    """Whether a value can be the time or the memory that a compilation took: more than nothing."""
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def first_line(text):
    return (text.splitlines() or [""])[0]


def problems(results):
    """Why the results are not whole. A slower revision, or one that gives other modules or
    diagnostics, is none of these."""
    # In order and once each: a source that fails does so in every repetition.
    found = {}
    if results.get("stopped"):
        found[f"the runs stopped: {results['stopped']}"] = True
    every_run, others = runs_of(results)
    for key in others:
        found[f"{run_name(*key)}: " + ("given more than once" if key in every_run else
                                       "not a run of this command")] = True
    for configuration in results["configurations"]:
        corpus, options, threads = configuration
        units = results["corpora"][corpus]["units"]
        runs = {key: run for key, run in every_run.items() if [*key[:3]] == configuration}
        expected = results["repetitions"] * len(SIDES)
        if len(runs) < expected:
            found[f"{label(*configuration)}: {expected - len(runs)} of {expected} runs are "
                  "missing"] = True
        for key, run in runs.items():
            name = run_name(*key)
            if run["exit"] != 0 or "sources" not in run:
                found[f"{name}: exited with {run['exit']}: "
                      f"{first_line(run.get('error', ''))}"] = True
                continue
            for metric in METRICS:
                if metric not in run:
                    found[f"{name}: {metric} is missing"] = True
                elif not is_measure(run[metric]):
                    found[f"{name}: {metric} is {run[metric]!r}, not a positive number"] = True
            if len(run["sources"]) != len(units):
                found[f"{name}: {len(run['sources'])} of {len(units)} sources"] = True
            revision = run["side"].split()[0]
            for unit, source in zip(units, run["sources"]):
                file = unit["file"].rsplit("/", 1)[-1]
                if not source["ok"]:
                    found[f"{corpus}, {options}: {file} does not compile with the {revision}: "
                          f"{first_line(source['diagnostics'])}"] = True
                elif source["bitcode"] is None:
                    found[f"{corpus}, {options}: {file} compiles with the {revision} and gives "
                          "no bitcode"] = True
    comparisons, others = comparisons_of(results)
    for corpus, options, file in others:
        found[f"{corpus}, {options}: {file} is compared " + (
            "more than once" if (corpus, options, file) in comparisons else
            "and is no source of this command")] = True
    for corpus, options in pairs(results):
        count = len(results["corpora"][corpus]["units"])
        compared = sum(key[:2] == (corpus, options) for key in comparisons)
        if compared < count and any(run["corpus"] == corpus for run in results["runs"]):
            found[f"{corpus}, {options}: {count - compared} of {count} sources were not "
                  "compared"] = True
    for corpus, options, file in confirmed(results)[1]:
        kind = comparisons[corpus, options, file]["kind"]
        found[f"{corpus}, {options}: {file} is compared as {kind}, against the digests of its "
              "bitcodes"] = True
    for kind in ("bitcode", "diagnostics"):
        for (corpus, options, file), revisions in given(results, kind).items():
            for revision, values in revisions.items():
                if len(values) > 1:
                    found[f"{corpus}, {options}: the {revision} gives {len(values)} different "
                          f"{kind.rstrip('s')}s for {Path(file).name}"] = True
    base, head = results["toolchain"]["base"], results["toolchain"]["head"]
    for key in base:
        if base[key] != head[key]:
            found[f"the revisions were not built with the same {key}: {base[key]}, "
                  f"{head[key]}"] = True
    return list(found)


# ---- Performance --------------------------------------------------------------------------------

def summarize(results):
    """How each measure changes from the base to the head. Results that are not whole announce no
    change: what is missing could be what would have contradicted it."""
    whole, (runs, _) = not problems(results), runs_of(results)
    rows = []
    for configuration in results["configurations"]:
        repetitions = [{side: runs.get((*configuration, repetition, side), {}) for side in SIDES}
                       for repetition in range(results["repetitions"])]
        whole_ones = [sides for sides in repetitions
                      if all(run.get("exit") == 0 and is_measure(run.get(metric))
                             for run in sides.values() for metric in METRICS)]
        for metric in METRICS if whole_ones else ():
            values = {side: [sides[side][metric] for sides in whole_ones] for side in SIDES}
            change, noise = (interval([100 * (other / base - 1) for base, other in
                                       zip(values["base"], values[side])])
                             for side in ("head", "base again"))
            corpus, options, threads = configuration
            rows.append({"corpus": corpus, "options": options, "threads": threads,
                         "metric": metric, "repetitions": len(whole_ones),
                         "base": statistics.median(values["base"]),
                         "head": statistics.median(values["head"]),
                         "change": change, "noise": noise,
                         "verdict": verdict(change, noise) if whole else "unclear"})
    return rows


# ---- What the revisions give --------------------------------------------------------------------

def first_difference(base, head):
    """The first line where two texts differ, on each side, or None."""
    for lines in itertools.zip_longest(base, head, fillvalue=""):
        if lines[0] != lines[1]:
            return [line[:300] for line in lines]
    return None


def text_of(*command):
    """The lines of a module, without the first one, which names its file."""
    ran = subprocess.run([str(argument) for argument in command], check=True, text=True,
                         errors="replace", stdout=subprocess.PIPE)
    return ran.stdout.splitlines()[1:]


def compare_modules(tools, base, head):
    """How the bitcodes of a source differ, with the first line that does:
      same   the same bytes
      debug  the same text once the debug information is removed
      other  the rest. It may be code, or metadata that changes nothing in the program: only a
             reader can tell. With no line, the same text is encoded otherwise."""
    if base.read_bytes() == head.read_bytes():
        return {"kind": "same", "first": None}
    code = first_difference(*(text_of(tools / "opt", "-S", "-strip-debug", path, "-o", "-")
                              for path in (base, head)))
    if code:
        return {"kind": "other", "first": code}
    whole = first_difference(*(text_of(tools / "llvm-dis", path, "-o", "-")
                               for path in (base, head)))
    return {"kind": "debug" if whole else "other", "first": whole}


def compare_diagnostics(results):
    """The sources whose diagnostics differ, with the lines that only one revision gives."""
    found = []
    for (corpus, options, file), texts in given(results, "diagnostics").items():
        if len(texts) == 2 and texts["base"][0] != texts["head"][0]:
            # The first two lines name the texts.
            lines = list(difflib.unified_diff(texts["base"][0].splitlines(),
                                              texts["head"][0].splitlines(), n=0,
                                              lineterm=""))[2:]
            found.append({"corpus": corpus, "options": options, "file": file,
                          "lines": [line for line in lines if not line.startswith("@@")] or
                                   ["the same lines, ended otherwise"]})
    return found


# ---- Report -------------------------------------------------------------------------------------

ICONS = {"improved": "🟢", "regressed": "🔴", "stable": "⚪", "unclear": "🟡"}
LEGEND = [
    "Less is better. *Change* goes from the base to the head: the centre of the paired changes of "
    "the repetitions, with its exact 95 % interval (Hodges-Lehmann, Wilcoxon's signed-rank test); "
    "it is not the change of the two medians. *Noise* is the largest bound of the same interval "
    "between the two runs of the base. The first rule that holds decides:", "",
    "1. 🟡 unclear: fewer than 6 repetitions, or results that are not whole;",
    f"2. 🟢 improved, 🔴 regressed: the whole interval lies beyond the noise, even within "
    f"±{MARGIN:.0f} %;",
    f"3. ⚪ stable: the interval and the noise lie within ±{MARGIN:.0f} %. A change smaller than "
    "that is possible, and shows when the interval leaves 0 out;",
    "4. 🟡 unclear: the rest.", "",
    "The interval takes the repetitions for independent and their changes for symmetric around "
    "their centre. The noise is the one of this machine during these runs: it does not show what "
    "the layout of another program costs or saves, nor anything else that both runs of the base "
    "share. About one interval in twenty leaves 0 out by chance; the noise makes a false verdict "
    "rarer than that.", ""]


def table(header, rows):
    return [f"| {' | '.join(header)} |", "|" + "---|" * len(header),
            *(f"| {' | '.join(str(cell) for cell in row)} |" for row in rows), ""]


def performance(rows):
    lines = ["## Performance", ""]
    for metric, title in METRICS.items():
        cells = []
        for row in rows:
            if row["metric"] != metric:
                continue
            centre, low, high = row["change"]
            measured = low is not None
            values = [f"{row[side] / 1024:.0f} MiB" if metric == "peak_kib" else
                      f"{row[side]:.2f} s" for side in ("base", "head")]
            cells.append([row["corpus"], row["options"], row["threads"], *values,
                          f"{centre:+.1f} %" + (f" [{low:+.1f}; {high:+.1f}]" if measured else ""),
                          f"±{max(map(abs, row['noise'][1:])):.1f} %" if measured else "-",
                          f"{ICONS[row['verdict']]} {row['verdict']}"])
        header = ["corpus", "options", "threads", "base", "head", "change, 95 % interval",
                  "noise", "verdict"]
        lines += [f"### {title}", "", *table(header, cells)]
    return lines + LEGEND


def difference(entry, what, lines):
    shown = lines[:10] + ([f"and {len(lines) - 10} more lines"] if len(lines) > 10 else [])
    return ["", f"`{Path(entry['file']).name}`, {entry['corpus']}, {entry['options']}: {what}", "",
            "```diff", *shown, "```"]


def output(results):
    """What the revisions give, whatever the time they take."""
    diagnostics = compare_diagnostics(results)
    changed = {(entry["corpus"], entry["options"], entry["file"]) for entry in diagnostics}
    counts, listed = {}, []
    for corpus, options in pairs(results):
        every = len(results["corpora"][corpus]["units"])
        counts[corpus, options] = [every, 0, 0, 0, every, 0]  # The columns of the table.
    for entry in confirmed(results)[0].values():
        key, kind = (entry["corpus"], entry["options"]), entry["kind"]
        agreed = (*key, entry["file"]) not in changed
        more = [0, kind == "same", kind == "debug", kind == "other", -1, agreed]
        counts[key] = [count + one for count, one in zip(counts[key], more)]
        if kind != "same":
            what = ("other debug information only" if kind == "debug" else
                    "another difference of the module, to examine")
            listed += difference(entry, what, ["-" + entry["first"][0], "+" + entry["first"][1]]
                                 if entry["first"] else ["the same text, encoded otherwise"])
    for entry in diagnostics:
        listed += difference(entry, "other diagnostics", entry["lines"])
    every, same, _, _, left, agreed = map(sum, zip(*counts.values()))
    # Sources that give no diagnostic show little of what a revision changes in them.
    telling = sum(any(map(any, texts.values()))
                  for texts in given(results, "diagnostics").values())
    summary = (f"**Output:** {same} of {every} compilations give the same bitcode, and {agreed} "
               f"the same diagnostics{f'; {left} not compared' if left else ''}. "
               f"Compilations with diagnostics: {telling}.")
    lines = ["## Output", ""]
    lines += table(["corpus", "options", "sources", "same bitcode", "other debug information",
                    "other, to examine", "not compared", "same diagnostics"],
                   [[*key, *count] for key, count in counts.items()])
    if listed:
        lines += ["A module whose text differs does not show that the program behaves otherwise. "
                  "Its first line that differs is below; `bitcode/` keeps both modules.", "",
                  "<details><summary>Each difference</summary>", *listed, "", "</details>", ""]
    return summary, lines


def conditions(results):
    """What it takes to measure the same again."""
    revisions = [results[side] for side in ("base", "head")]
    toolchains = [results["toolchain"][side] for side in ("base", "head")]
    rows = [["name", *(f"`{revision['name']}`" for revision in revisions)],
            ["commit", *(revision["sha"] for revision in revisions)],
            ["local changes", *(", ".join(f"`{change}`" for change in revision["modified"]) or
                                "none" for revision in revisions)],
            ["SHA-256 of the sources", *(revision["digest"] for revision in revisions)],
            *([key, *(toolchain[key] for toolchain in toolchains)] for key in toolchains[0])]
    machine = results["machine"]
    lines = ["## Conditions", "", *table(["", "base", "head"], rows),
             f"- Machine: {machine['processor']}, {machine['cpus']} CPUs, {machine['system']}",
             f"- Python {machine['python']}, {results['repetitions']} repetitions, from "
             f"{results['started']}", f"- Command: `{results['command']}`", ""]
    lines += table(["corpus", "sources", "origin", "digest"],
                   [[name, len(corpus["units"]), corpus["origin"], corpus["digest"]]
                    for name, corpus in results["corpora"].items()])
    options = []
    for corpus, name in pairs(results):
        each = {" ".join([*unit["arguments"], *results["options"][name], "-emit-llvm", "-c"])
                for unit in results["corpora"][corpus]["units"]}
        options.append([corpus, name, "<br>".join(f"`{one}`" for one in sorted(each))])
    return lines + table(["corpus", "options", "arguments"], options)


def each_run(results):
    """Every measure, in the order of the repetitions."""
    rows, (every_run, _) = [], runs_of(results)
    for configuration in results["configurations"]:
        for side in SIDES:
            runs = [every_run.get((*configuration, repetition, side), {})
                    for repetition in range(results["repetitions"])]
            for metric, title in METRICS.items():
                peak = metric == "peak_kib"
                values = ["-" if not is_measure(run.get(metric)) else
                          f"{run[metric] / 1024:.0f}" if peak else f"{run[metric]:.2f}"
                          for run in runs]
                rows.append([*configuration, side, f"{title} ({'MiB' if peak else 's'})",
                             " ".join(values)])
    return ["<details><summary>Each run</summary>", "",
            *table(["corpus", "options", "threads", "side", "measure", "repetitions"], rows),
            "</details>", ""]


def markdown(results):
    """The report, from the results alone."""
    names = []
    for side in ("base", "head"):
        revision = results[side]
        local = f" and {len(revision['modified'])} local changes" if revision["modified"] else ""
        names.append(f"`{revision['name']}` ({revision['sha'][:7]}{local})")
    lines = [f"# Compilation time: {names[0]} → {names[1]}", ""]
    if found := problems(results):
        lines += ["> **These results are not whole: they announce no change.**", ">",
                  *(f"> - {problem}" for problem in found), ""]
    rows = summarize(results)
    counts = ", ".join(f"{sum(row['verdict'] == name for row in rows)} {name}" for name in ICONS)
    summary, given = output(results)
    lines += [f"**Performance:** {counts}.", "", summary, "", *performance(rows), *given,
              *conditions(results), *each_run(results)]
    return "\n".join(lines)
