#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Tests pgo_train.py, the compiler and llvm-profdata replaced:
python3 scripts/bench/test_pgo_train.py"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import pgo_train

# Writes its output and its counters as an instrumented clang does; refuses a source named bad.c.
CLANG = """#!/usr/bin/env python3
import os, sys
arguments = sys.argv[1:]
if any(argument.endswith("bad.c") for argument in arguments):
    sys.exit("bad.c:1:1: error: no")
open(arguments[arguments.index("-o") + 1], "w").write("output")
if "LLVM_PROFILE_FILE" in os.environ:
    path = os.environ["LLVM_PROFILE_FILE"].replace("%4m", "1_0")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "a").write(" ".join(arguments) + "\\n")
"""
# merge joins its inputs; show counts the lines, which stand for the compilations.
PROFDATA = """#!/usr/bin/env python3
import sys
if sys.argv[1] == "show":
    print("Total count: %d" % len(open(sys.argv[2]).readlines()))
else:
    out = sys.argv[sys.argv.index("-o") + 1]
    inputs = [a for a in sys.argv[2:] if a.endswith((".profraw", ".profdata")) and a != out]
    text = "".join(open(path).read() for path in inputs)
    open(out, "w").write(text)
"""


class Training(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for name, text in (("clang", CLANG), ("llvm-profdata", PROFDATA)):
            (self.root / name).write_text(text)
            (self.root / name).chmod(0o755)
        self.sources = self.root / "sources"
        for number in range(12):
            self.write("one", "lib/%02d.c" % number)
        self.write("one", "lib/00_test.c")
        self.write("one", "other/a.c")
        self.write("two", "src/a.cc")

    def write(self, project, name):
        path = self.sources / project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")

    def train(self, *more):
        projects = [["one", "", "", ["-Iinclude"], ["lib/*.c"], "_test"],
                    ["two", "", "", ["-std=c++17"], ["src/*.cc"], ""]]
        (self.root / "projects.json").write_text(json.dumps(projects))
        return subprocess.run(
            [sys.executable, "-B", pgo_train.__file__, "train", "--clang",
             str(self.root / "clang"), "--sources", str(self.sources), "--projects",
             str(self.root / "projects.json"), "--out", str(self.root / "out"), "--jobs", "2",
             *more], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def test_every_source_once_and_a_share_of_them_in_the_other_ways(self):
        ran = self.train("--profdata", str(self.root / "llvm-profdata"))
        self.assertEqual(ran.returncode, 0, ran.stdout)
        facts = json.loads((self.root / "out" / "training.json").read_text())
        self.assertEqual(facts["sources"], {"one": 12, "two": 1})
        counts = {way: found["compilations"] for way, found in facts["ways"].items()}
        self.assertEqual(counts, {"bitcode": 13, "object": 5, "sanitized": 2, "read again": 2})
        # The profile holds the counters of every way, and of each apart.
        self.assertEqual(len((self.root / "out" / "llvm.profdata").read_text().splitlines()), 22)
        self.assertEqual(facts["ways"]["object"]["count"], "5")

    def test_the_bitcode_read_again_is_that_of_the_first_way(self):
        self.train("--profdata", str(self.root / "llvm-profdata"))
        lines = (self.root / "out" / "llvm.profdata").read_text().splitlines()
        again = [line for line in lines if ".bc -o" in line]
        self.assertEqual(len(again), 2)
        self.assertNotIn("-Iinclude", " ".join(again))

    def test_the_sources_compile_in_their_project_with_its_arguments(self):
        self.train("--profdata", str(self.root / "llvm-profdata"))
        text = (self.root / "out" / "llvm.profdata").read_text()
        self.assertIn("-std=c++17", text)
        self.assertNotIn("_test.c", text)
        self.assertNotIn("other/a.c", text)

    def test_every_compilation_reads_the_headers_of_clang_that_are_given(self):
        self.train("--profdata", str(self.root / "llvm-profdata"), "--resource-dir", "/clang/20")
        lines = (self.root / "out" / "llvm.profdata").read_text().splitlines()
        self.assertEqual({line.split(" ")[:2] == ["-resource-dir", "/clang/20"] for line in lines},
                         {True})

    def test_a_source_that_does_not_compile_fails(self):
        self.write("one", "lib/bad.c")
        ran = self.train("--profdata", str(self.root / "llvm-profdata"))
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertIn("bad.c", ran.stdout)

    def test_a_project_without_source_fails(self):
        for path in (self.sources / "two" / "src").iterdir():
            path.unlink()
        ran = self.train("--profdata", str(self.root / "llvm-profdata"))
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertIn("no source for two", ran.stdout)

    def test_without_llvm_profdata_nothing_is_counted(self):
        ran = self.train()
        self.assertEqual(ran.returncode, 0, ran.stdout)
        self.assertFalse((self.root / "out" / "llvm.profdata").exists())
        self.assertFalse((self.root / "out" / "profiles").exists())


class Projects(unittest.TestCase):
    def test_no_measured_corpus_is_trained_on(self):
        named = " ".join(url for _, url, *_ in pgo_train.PROJECTS)
        for corpus in ("coretrace", "lua", "sqlite", "Catch2"):
            self.assertNotIn(corpus, named)

    def test_every_archive_is_pinned(self):
        for name, url, digest, *_ in pgo_train.PROJECTS:
            if url:
                self.assertRegex(digest, "^[0-9a-f]{64}$", name)


if __name__ == "__main__":
    unittest.main()
