#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Tests of compile_report.py: python3 scripts/bench/test_compile_report.py"""

import copy
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import compile_report

TOOLCHAIN = {"llvm": "20.1.8", "llvm_dir": "/llvm/cmake", "built_with": "Clang 20.1.8"}


def whole_results(seconds=lambda side, repetition: 1.0, repetitions=6):
    """Results of two sources, whose runs of each side take the seconds that the function says."""
    runs = [{"corpus": "lua", "options": "project", "threads": 1, "repetition": repetition,
             "side": side, "exit": 0, "seconds": seconds(side, repetition), "cpu": 1.0,
             "peak_kib": 1024 * 100,
             "sources": [{"ok": True, "seconds": 0.5, "bitcode": name, "diagnostics": ""}
                         for name in ("a", "b")]}
            for repetition in range(repetitions) for side in ("base", "base again", "head")]
    return copy.deepcopy({
        "schema": 1, "command": "compile_time.py run --base v1 --head .", "started": "2026-12-30",
        "base": {"name": "v1", "sha": "1" * 40, "digest": "d1", "modified": []},
        "head": {"name": ".", "sha": "2" * 40, "digest": "d2", "modified": []},
        "machine": {"system": "Linux", "processor": "EPYC", "cpus": 4, "python": "3.12.3"},
        "outputs": [{"corpus": "lua", "options": "project", "file": f"/lua/{name}.c",
                     "kind": "same", "first": None} for name in ("a", "b")],
        "repetitions": repetitions, "configurations": [["lua", "project", 1]],
        "options": {"project": [], "optnone": ["-O0", "-g", "-fno-discard-value-names",
                                               "--ct-optnone"]},
        "corpora": {"lua": {"origin": "https://example.com/lua.tar.gz", "digest": "sha256 0",
                            "units": [{"file": "/lua/a.c", "arguments": ["-O2"]},
                                      {"file": "/lua/b.c", "arguments": ["-O2"]}]}},
        "toolchain": {"base": TOOLCHAIN, "head": TOOLCHAIN}, "runs": runs})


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


class Problems(unittest.TestCase):
    def setUp(self):
        self.results = whole_results()

    def check(self, *expected):
        self.assertEqual(compile_report.problems(self.results), list(expected))

    def test_whole_results_have_none(self):
        self.check()

    def test_the_two_revisions_may_give_different_modules_and_diagnostics(self):
        for run in self.results["runs"]:
            if run["side"] == "head":
                run["sources"][0].update(bitcode="other", diagnostics="a warning")
        self.results["outputs"][0]["kind"] = "other"
        self.check()

    def test_an_interrupted_command(self):
        del self.results["runs"][10:]
        self.check("lua, project, 1 thread(s): 8 of 18 runs are missing")

    def test_no_run_at_all(self):
        self.results["runs"] = []
        self.check("lua, project, 1 thread(s): 18 of 18 runs are missing")

    def test_a_run_given_twice_does_not_stand_for_the_one_that_is_missing(self):
        self.results["runs"][2] = copy.deepcopy(self.results["runs"][5])
        self.check("lua, project, 1 thread(s), repetition 2, head: given more than once",
                   "lua, project, 1 thread(s): 1 of 18 runs are missing")

    def test_a_run_given_twice_is_one_too_many_even_when_none_is_missing(self):
        self.results["runs"].append(copy.deepcopy(self.results["runs"][5]))
        self.check("lua, project, 1 thread(s), repetition 2, head: given more than once")

    def test_a_run_that_the_command_never_makes(self):
        for change, name in (
                ({"repetition": 6}, "lua, project, 1 thread(s), repetition 7, head"),
                ({"repetition": -1}, "lua, project, 1 thread(s), repetition 0, head"),
                ({"side": "other"}, "lua, project, 1 thread(s), repetition 2, other"),
                ({"threads": 8}, "lua, project, 8 thread(s), repetition 2, head"),
                ({"corpus": "zlib"}, "zlib, project, 1 thread(s), repetition 2, head")):
            with self.subTest(change):
                self.results = whole_results()
                self.results["runs"].append({**self.results["runs"][5], **change})
                self.check(f"{name}: not a run of this command")
                self.assertIn(f"> - {name}: not a run", compile_report.markdown(self.results))

    def test_a_run_of_another_repetition_does_not_stand_for_the_one_that_is_missing(self):
        self.results["runs"][5]["repetition"] = 6
        self.check("lua, project, 1 thread(s), repetition 7, head: not a run of this command",
                   "lua, project, 1 thread(s): 1 of 18 runs are missing")

    def test_a_crash(self):
        run = self.results["runs"][5]
        for key in ("seconds", "cpu", "peak_kib", "sources"):
            del run[key]
        run.update(exit=-11, error="PLEASE submit a bug report\nStack dump:")
        self.check("lua, project, 1 thread(s), repetition 2, head: exited with -11: "
                   "PLEASE submit a bug report")

    def test_a_failure_whose_run_has_measures_all_the_same(self):
        self.results["runs"][5]["exit"] = -11
        self.check("lua, project, 1 thread(s), repetition 2, head: exited with -11: ")

    def test_a_value_that_measures_nothing(self):
        # A compilation takes time and memory: none of these can be 0, and the base divides.
        for metric in ("seconds", "cpu", "peak_kib"):
            for value in (0, 0.0, -1.5, float("nan"), float("inf"), None, "1.0", True):
                for index, side in enumerate(compile_report.SIDES):
                    with self.subTest(metric=metric, value=value, side=side):
                        self.results = whole_results()
                        self.results["runs"][index][metric] = value
                        self.check(f"lua, project, 1 thread(s), repetition 1, {side}: {metric} "
                                   f"is {value!r}, not a positive number")

    def test_a_measure_that_is_missing(self):
        for metric in ("seconds", "cpu", "peak_kib"):
            with self.subTest(metric):
                self.results = whole_results()
                del self.results["runs"][0][metric]
                self.check(f"lua, project, 1 thread(s), repetition 1, base: {metric} is missing")

    def test_a_source_that_only_one_revision_compiles_is_named_once(self):
        for run in self.results["runs"]:
            if run["side"] == "head":
                run["sources"][1].update(ok=False, bitcode=None, diagnostics="b.c:1: error: x\n^")
        self.check("lua, project: b.c does not compile with the head: b.c:1: error: x")

    def test_a_source_that_compiles_and_gives_nothing(self):
        for run in self.results["runs"]:
            run["sources"][0]["bitcode"] = None
        self.check("lua, project: a.c compiles with the base and gives no bitcode",
                   "lua, project: a.c compiles with the head and gives no bitcode")

    def test_a_digest_that_is_empty_is_no_bitcode(self):
        for run in self.results["runs"]:
            run["sources"][0]["bitcode"] = ""
        self.check("lua, project: a.c compiles with the base and gives no bitcode",
                   "lua, project: a.c compiles with the head and gives no bitcode")

    def test_modules_that_were_not_compared(self):
        del self.results["outputs"][0]
        self.check("lua, project: 1 of 2 sources were not compared")

    def test_a_comparison_given_twice_does_not_stand_for_the_one_that_is_missing(self):
        self.results["outputs"][0] = copy.deepcopy(self.results["outputs"][1])
        self.check("lua, project: /lua/b.c is compared more than once",
                   "lua, project: 1 of 2 sources were not compared")

    def test_a_comparison_given_twice_is_one_too_many_even_when_none_is_missing(self):
        self.results["outputs"].append(copy.deepcopy(self.results["outputs"][1]))
        self.check("lua, project: /lua/b.c is compared more than once")

    def test_a_comparison_of_what_is_not_compiled(self):
        for change, name in (({"file": "/other/b.c"}, "lua, project: /other/b.c"),
                             ({"options": "optnone"}, "lua, optnone: /lua/b.c"),
                             ({"corpus": "zlib"}, "zlib, project: /lua/b.c")):
            with self.subTest(change):
                self.results = whole_results()
                self.results["outputs"].append({**self.results["outputs"][1], **change})
                self.check(f"{name} is compared and is no source of this command")

    def test_a_comparison_of_another_file_of_that_name_does_not_stand_for_the_one_missing(self):
        self.results["outputs"][1]["file"] = "/other/b.c"
        self.check("lua, project: /other/b.c is compared and is no source of this command",
                   "lua, project: 1 of 2 sources were not compared")

    def give(self, bitcode):
        """The head gives this bitcode for a.c in all its runs."""
        for run in self.results["runs"]:
            if run["side"] == "head":
                run["sources"][0]["bitcode"] = bitcode

    def test_a_comparison_that_the_digests_of_the_runs_contradict(self):
        for bitcode, kind in (("other", "same"), ("a", "debug"), ("a", "other"), ("a", "alike"),
                              ("other", "alike")):
            with self.subTest(bitcode=bitcode, kind=kind):
                self.results = whole_results()
                self.give(bitcode)
                self.results["outputs"][0]["kind"] = kind
                self.check(f"lua, project: /lua/a.c is compared as {kind}, against the digests of "
                           "its bitcodes")

    def test_a_comparison_that_the_digests_of_the_runs_confirm(self):
        for bitcode, kind in (("a", "same"), ("other", "debug"), ("other", "other")):
            with self.subTest(bitcode=bitcode, kind=kind):
                self.give(bitcode)
                self.results["outputs"][0]["kind"] = kind
                self.check()

    def test_what_stopped_the_runs_comes_first(self):
        self.results["stopped"] = "No space left on device"
        del self.results["runs"][10:]
        self.check("the runs stopped: No space left on device",
                   "lua, project, 1 thread(s): 8 of 18 runs are missing")

    def test_a_source_missing_from_a_run(self):
        del self.results["runs"][0]["sources"][1]
        self.check("lua, project, 1 thread(s), repetition 1, base: 1 of 2 sources")

    def test_a_run_with_more_sources_than_its_corpus(self):
        self.results["runs"][0]["sources"].append(self.results["runs"][0]["sources"][1])
        self.check("lua, project, 1 thread(s), repetition 1, base: 3 of 2 sources")

    def test_a_revision_that_gives_two_modules_for_a_source(self):
        self.results["runs"][1]["sources"][0]["bitcode"] = "other"
        self.check("lua, project: the base gives 2 different bitcodes for a.c")

    def test_two_sources_of_the_same_name_in_two_directories_are_two_sources(self):
        for entries in (self.results["corpora"]["lua"]["units"], self.results["outputs"]):
            entries[1]["file"] = "/lua/other/a.c"
        self.check()

    def test_a_revision_whose_diagnostics_change_from_run_to_run(self):
        self.results["runs"][5]["sources"][0]["diagnostics"] = "a warning"
        self.check("lua, project: the head gives 2 different diagnostics for a.c")

    def test_two_versions_of_llvm(self):
        self.results["toolchain"]["head"] = {**TOOLCHAIN, "llvm_dir": "/other"}
        self.check("the revisions were not built with the same llvm_dir: /llvm/cmake, /other")


MODULE = """
define i32 @f() !dbg !4 {{
  call void asm "nop", ""(), !srcloc !7
  ret i32 {value}, !dbg !6
}}
!llvm.dbg.cu = !{{!0}}
!llvm.module.flags = !{{!2}}
!0 = distinct !DICompileUnit(language: DW_LANG_C99, file: !1, emissionKind: FullDebug)
!1 = !DIFile(filename: "a.c", directory: "/")
!2 = !{{i32 2, !"Debug Info Version", i32 3}}
!4 = distinct !DISubprogram(name: "f", file: !1, type: !5, unit: !0, spFlags: DISPFlagDefinition)
!5 = !DISubroutineType(types: !8)
!6 = !DILocation(line: {line}, scope: !4)
!7 = !{{i64 {location}}}
!8 = !{{null}}
"""


@unittest.skipUnless(os.environ.get("LLVM_TOOLS"), "LLVM_TOOLS names no directory of LLVM's tools")
class Modules(unittest.TestCase):
    """With the opt and the llvm-dis of LLVM_TOOLS."""

    def compare(self, **changes):
        tools = Path(os.environ["LLVM_TOOLS"])
        with tempfile.TemporaryDirectory() as directory:
            paths = [Path(directory, side + ".bc") for side in ("base", "head")]
            for path, more in zip(paths, ({}, changes)):
                text = MODULE.format(**{"value": 1, "line": 2, "location": 10, **more})
                subprocess.run([str(tools / "opt"), "-", "-o", str(path)], input=text, text=True,
                               check=True)
            return compile_report.compare_modules(tools, *paths)

    def test_the_same_bytes(self):
        self.assertEqual(self.compare(), {"kind": "same", "first": None})

    def test_another_debug_information_only(self):
        found = self.compare(line=3)
        self.assertEqual(found["kind"], "debug")
        self.assertIn("!DILocation(line: 2", found["first"][0])
        self.assertIn("!DILocation(line: 3", found["first"][1])

    def test_another_instruction(self):
        self.assertEqual(self.compare(value=5, line=3), {
            "kind": "other", "first": ["  ret i32 1", "  ret i32 5"]})

    def test_metadata_that_is_no_debug_information_is_left_to_examine(self):
        # Where an inline asm is in its source: the code is the same, but no tool says so.
        self.assertEqual(self.compare(location=11), {
            "kind": "other", "first": ["!1 = !{i64 10}", "!1 = !{i64 11}"]})


class Diagnostics(unittest.TestCase):
    def test_the_same_ones_are_not_listed(self):
        self.assertEqual(compile_report.compare_diagnostics(whole_results()), [])

    def test_each_source_whose_diagnostics_change_is_named_with_the_lines_that_do(self):
        results = whole_results()
        for run in results["runs"]:
            both = "b.c:1: warning: kept\n"
            run["sources"][1]["diagnostics"] = both + (
                "b.c:2: warning: new\n" if run["side"] == "head" else "-- b.c:3: old\n")
        self.assertEqual(compile_report.compare_diagnostics(results), [
            {"corpus": "lua", "options": "project", "file": "/lua/b.c",
             "lines": ["--- b.c:3: old", "+b.c:2: warning: new"]}])

    def test_another_end_of_line_is_a_difference_too(self):
        results = whole_results()
        for run in results["runs"]:
            run["sources"][0]["diagnostics"] = "a.c:1: warning: x" + (
                "" if run["side"] == "head" else "\n")
        self.assertEqual([entry["lines"] for entry in compile_report.compare_diagnostics(results)],
                         [["the same lines, ended otherwise"]])

    def test_a_revision_without_any_run_is_not_compared(self):
        results = whole_results()
        results["runs"] = [run for run in results["runs"] if run["side"] != "head"]
        self.assertEqual(compile_report.compare_diagnostics(results), [])


class Summary(unittest.TestCase):
    def time(self, results):
        return next(row for row in compile_report.summarize(results) if row["metric"] == "seconds")

    def test_each_measure_has_its_medians_its_change_and_its_verdict(self):
        results = whole_results(lambda side, repetition: 9.0 if side == "head" else 10.0)
        row = self.time(results)
        self.assertEqual((row["base"], row["head"], row["repetitions"]), (10, 9, 6))
        for value in row["change"]:
            self.assertAlmostEqual(value, -10)
        self.assertEqual((row["noise"], row["verdict"]), ((0, 0, 0), "improved"))
        self.assertEqual([row["metric"] for row in compile_report.summarize(results)],
                         ["seconds", "cpu", "peak_kib"])

    def test_the_runs_of_one_repetition_are_paired(self):
        # The machine slows down twofold: each repetition still gives the same change.
        row = self.time(whole_results(lambda side, repetition: (repetition + 1) *
                                      (1.1 if side == "head" else 1)))
        self.assertAlmostEqual(row["change"][1], 10)
        self.assertAlmostEqual(row["change"][2], 10)
        self.assertEqual(row["verdict"], "regressed")

    def test_results_that_are_not_whole_never_announce_a_change(self):
        results = whole_results(lambda side, repetition: 1.0 if side == "head" else 10.0, 9)
        self.assertEqual(self.time(results)["verdict"], "improved")
        del results["runs"][-1]
        row = self.time(results)
        self.assertEqual((row["repetitions"], row["verdict"]), (8, "unclear"))

    def test_a_run_given_twice_leaves_one_repetition_less_and_no_verdict(self):
        results = whole_results(lambda side, repetition: 1.0 if side == "head" else 10.0, 9)
        results["runs"][2] = copy.deepcopy(results["runs"][5])
        row = self.time(results)
        self.assertEqual((row["repetitions"], row["verdict"]), (8, "unclear"))

    def test_the_measures_of_a_run_that_failed_are_left_out(self):
        results = whole_results(repetitions=9)
        results["runs"][5]["exit"] = 1
        self.assertEqual(self.time(results)["repetitions"], 8)

    def test_a_repetition_with_an_invalid_measure_is_left_out(self):
        for metric in ("seconds", "cpu", "peak_kib"):
            for value in (0, -1.5, float("nan"), "1.0", None):
                with self.subTest(metric=metric, value=value):
                    results = whole_results(repetitions=9)
                    results["runs"][0][metric] = value
                    self.assertEqual([(row["repetitions"], row["change"], row["verdict"]) for row in
                                      compile_report.summarize(results)],
                                     [(8, (0, 0, 0), "unclear")] * 3)

    def test_a_measure_without_one_whole_repetition_is_left_out(self):
        results = whole_results()
        results["runs"] = results["runs"][:2]
        self.assertEqual(compile_report.summarize(results), [])


class Performance(unittest.TestCase):
    def test_a_change_shows_its_medians_its_interval_the_noise_and_the_verdict(self):
        report = compile_report.markdown(whole_results(
            lambda side, repetition: 9.0 if side == "head" else 10.0))
        self.assertIn("| lua | project | 1 | 10.00 s | 9.00 s | -10.0 % [-10.0; -10.0] | ±0.0 % | "
                      "🟢 improved |", report)
        self.assertIn("| lua | project | 1 | 100 MiB | 100 MiB | +0.0 % [+0.0; +0.0] | ±0.0 % | "
                      "⚪ stable |", report)
        self.assertIn("**Performance:** 1 improved, 0 regressed, 2 stable, 0 unclear.", report)

    def test_too_few_repetitions_show_no_interval(self):
        report = compile_report.markdown(whole_results(repetitions=1))
        self.assertIn("| lua | project | 1 | 1.00 s | 1.00 s | +0.0 % | - | 🟡 unclear |", report)
        self.assertIn("0 improved, 0 regressed, 0 stable, 3 unclear", report)

    def test_results_that_are_not_whole_say_so_before_anything_else(self):
        results = whole_results(lambda side, repetition: 9.0 if side == "head" else 10.0)
        del results["runs"][-1]
        lines = compile_report.markdown(results).splitlines()
        self.assertEqual(lines[0], "# Compilation time: `v1` (1111111) → `.` (2222222)")
        self.assertEqual(lines[2], "> **These results are not whole: they announce no change.**")
        self.assertEqual(lines[4], "> - lua, project, 1 thread(s): 1 of 18 runs are missing")
        self.assertIn("**Performance:** 0 improved, 0 regressed, 0 stable, 3 unclear.", lines)


class Output(unittest.TestCase):
    def test_the_same_modules_and_diagnostics(self):
        report = compile_report.markdown(whole_results())
        self.assertIn("**Output:** 2 of 2 compilations give the same bitcode, and 2 the same "
                      "diagnostics. Compilations with diagnostics: 0.", report)
        self.assertIn("| lua | project | 2 | 2 | 0 | 0 | 0 | 2 |", report)
        self.assertNotIn("```diff", report)

    def test_each_difference_is_named_and_shown_apart_from_the_performance(self):
        results = whole_results()
        results["outputs"][0].update(kind="debug", first=["!1 = 2", "!1 = 3"])
        results["outputs"][1].update(kind="other", first=["  ret i32 1", "  ret i32 5"])
        for run in results["runs"]:
            if run["side"] == "head":
                run["sources"][0]["bitcode"] = "a, changed"
                run["sources"][1].update(bitcode="b, changed", diagnostics="b.c:1: warning: x\n")
        report = compile_report.markdown(results)
        self.assertIn("**Performance:** 0 improved, 0 regressed, 3 stable, 0 unclear.", report)
        self.assertIn("**Output:** 0 of 2 compilations give the same bitcode, and 1 the same "
                      "diagnostics. Compilations with diagnostics: 1.", report)
        self.assertIn("| lua | project | 2 | 0 | 1 | 1 | 0 | 1 |", report)
        self.assertIn("`a.c`, lua, project: other debug information only\n\n"
                      "```diff\n-!1 = 2\n+!1 = 3\n```", report)
        self.assertIn("`b.c`, lua, project: another difference of the module, to examine\n\n"
                      "```diff\n-  ret i32 1\n+  ret i32 5\n```", report)
        self.assertIn("`b.c`, lua, project: other diagnostics\n\n"
                      "```diff\n+b.c:1: warning: x\n```", report)

    def test_a_source_that_was_not_compared_is_not_called_the_same(self):
        results = whole_results()
        del results["outputs"][1]
        for run in results["runs"]:
            if run["side"] == "head":
                run["sources"][1].update(ok=False, bitcode=None, diagnostics="b.c:1: error: x")
        report = compile_report.markdown(results)
        self.assertIn("**Output:** 1 of 2 compilations give the same bitcode, and 1 the same "
                      "diagnostics; 1 not compared. Compilations with diagnostics: 1.",
                      report)
        self.assertIn("| lua | project | 2 | 1 | 0 | 0 | 1 | 1 |", report)
        self.assertIn("`b.c`, lua, project: other diagnostics", report)

    def test_a_comparison_counts_once_and_only_for_its_own_source(self):
        copied, more, stranger, foreign = (whole_results() for _ in range(4))
        copied["outputs"][0] = copy.deepcopy(copied["outputs"][1])
        more["outputs"].append(copy.deepcopy(more["outputs"][1]))
        stranger["outputs"].append({**stranger["outputs"][1], "file": "/other/b.c"})
        foreign["outputs"].append({**foreign["outputs"][1], "corpus": "zlib"})
        self.assertIn("**Output:** 1 of 2 compilations give the same bitcode, and 1 the same "
                      "diagnostics; 1 not compared.", compile_report.markdown(copied))
        for results in (more, stranger, foreign):
            self.assertIn("**Output:** 2 of 2 compilations give the same bitcode, and 2 the same "
                          "diagnostics.", compile_report.markdown(results))

    def test_a_comparison_counts_only_when_the_digests_of_the_runs_confirm_it(self):
        results = whole_results()
        for run in results["runs"]:
            if run["side"] == "head":
                run["sources"][0]["bitcode"] = "other"
        report = compile_report.markdown(results)
        self.assertIn("**Output:** 1 of 2 compilations give the same bitcode, and 1 the same "
                      "diagnostics; 1 not compared.", report)
        self.assertIn("> - lua, project: /lua/a.c is compared as same, against the digests",
                      report)

    def test_a_module_encoded_otherwise_has_no_line_to_show(self):
        results = whole_results()
        results["outputs"][0].update(kind="other")
        for run in results["runs"]:
            if run["side"] == "head":
                run["sources"][0]["bitcode"] = "a, changed"
        self.assertIn("```diff\nthe same text, encoded otherwise\n```",
                      compile_report.markdown(results))

    def test_long_diagnostics_are_cut(self):
        results = whole_results()
        for run in results["runs"]:
            if run["side"] == "head":
                run["sources"][0]["diagnostics"] = "".join(f"line {n}\n" for n in range(30))
        report = compile_report.markdown(results)
        self.assertIn("+line 9\nand 20 more lines\n```", report)


class Conditions(unittest.TestCase):
    def setUp(self):
        self.results = whole_results(lambda side, repetition: 1 + repetition / 100)

    def test_what_reproduces_the_results_is_in_the_report(self):
        self.results["configurations"].append(["lua", "optnone", 1])
        report = compile_report.markdown(self.results)
        for expected in ("1" * 40, "2" * 40, "d1", "d2", "Linux", "EPYC", "20.1.8",
                         "Clang 20.1.8", "https://example.com/lua.tar.gz", "sha256 0",
                         "compile_time.py run --base v1 --head .", "2026-12-30",
                         "`-O2 -O0 -g -fno-discard-value-names --ct-optnone -emit-llvm -c`"):
            self.assertIn(expected, report)

    def test_local_changes_are_said_at_the_top_and_named(self):
        self.results["head"]["modified"] = [" M src/a.cpp", "?? new.cpp"]
        lines = compile_report.markdown(self.results).splitlines()
        self.assertEqual(lines[0],
                         "# Compilation time: `v1` (1111111) → `.` (2222222 and 2 local changes)")
        self.assertIn("| local changes | none | ` M src/a.cpp`, `?? new.cpp` |", lines)

    def test_each_run_is_in_the_report(self):
        report = compile_report.markdown(self.results)
        self.assertIn("| lua | project | 1 | base again | Time (s) | "
                      "1.00 1.01 1.02 1.03 1.04 1.05 |", report)
        self.assertIn("| lua | project | 1 | head | Peak memory (MiB) | 100 100 100 100 100 100 |",
                      report)

    def test_a_run_without_measure_keeps_its_place(self):
        run = self.results["runs"][3]
        del run["seconds"], run["sources"]
        run.update(exit=1, error="")
        self.assertIn("| base | Time (s) | 1.00 - 1.02 1.03 1.04 1.05 |",
                      compile_report.markdown(self.results))

    def test_an_invalid_measure_is_named_and_its_place_is_left_empty(self):
        for value in (0, -1.5, float("nan"), "1.0", None):
            with self.subTest(value):
                results = copy.deepcopy(self.results)
                results["runs"][3]["seconds"] = value
                report = compile_report.markdown(results)
                self.assertIn("| base | Time (s) | 1.00 - 1.02 1.03 1.04 1.05 |", report)
                self.assertIn("> - lua, project, 1 thread(s), repetition 2, base: seconds is "
                              f"{value!r}, not a positive number", report)
                self.assertIn("0 improved, 0 regressed, 0 stable, 3 unclear", report)

    def test_the_results_read_again_give_the_same_report(self):
        self.assertEqual(compile_report.markdown(json.loads(json.dumps(self.results))),
                         compile_report.markdown(self.results))


if __name__ == "__main__":
    unittest.main()
