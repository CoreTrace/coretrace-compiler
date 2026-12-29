#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Tests lost_symbols.py, every program replaced: python3 scripts/bench/test_lost_symbols.py"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import lost_symbols

# A library is a text: what llvm-readelf says of its sections, then of its symbols.
READELF = """#!/usr/bin/env python3
import sys
print(open(sys.argv[-1]).read().split("--\\n")["--dyn-syms" in sys.argv], end="")
"""
SECTIONS = """  [ 1] .text        PROGBITS 0000 0000 10 00  AX  0   0 64
  [ 2] .data.rel.ro PROGBITS 0000 0000 10 00  WA  0   0 64
  [ 3] .bss         NOBITS   0000 0000 10 00  WA  0   0 64
"""
# Writes the symbols that the header of its source asks for, and prints its templates.
CLANG = """#!/usr/bin/env python3
import re, sys
arguments = sys.argv[1:]
source = next(open(a).read() for a in arguments if a.endswith(".cpp"))
include = arguments[arguments.index("-I") + 1]
header = open(include + "/" + re.search('"(.*)"', source)[1]).read()
if "broken" in header:
    sys.exit("no such thing")
for line in re.findall("^(?:defined|declared) .*", header, re.M):
    print(line)
open(arguments[arguments.index("-o") + 1], "w").write(
    "\\n".join(re.findall("^asks (.*)", header, re.M)))
"""
NM = """#!/usr/bin/env python3
import sys
for name in open(sys.argv[-1]).read().split():
    print(name + " U")
"""
# The names of the tests are the same once read.
FILTER = "#!/usr/bin/env python3\nimport sys\nprint(sys.stdin.read().replace('$', ' '), end='')\n"
KEPT = ["FUNC GLOBAL 1 strong", "FUNC WEAK 1 kept()", "OBJECT WEAK 3 state"]


class LostSymbols(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        for name, text in (("llvm-readelf", READELF), ("clang++", CLANG), ("llvm-nm", NM),
                           ("llvm-cxxfilt", FILTER)):
            self.write("tools/" + name, text).chmod(0o755)
        self.library("apt", [*KEPT, "FUNC WEAK 1 inlined()"])
        self.library("new", KEPT)
        self.modules("D--W-O-X inlined()", "D--W---X kept()")
        self.write("include/llvm/a.h", "asks strong\nasks kept()\nasks elsewhere()\n")

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def library(self, build, symbols):
        for name in lost_symbols.LIBRARIES:
            rows = "".join("     1: 0000 4 %s %s DEFAULT %s %s@@L\n" % (
                *symbol.split(" ")[:3], symbol.split(" ")[3]) for symbol in symbols)
            self.write("%s/lib/%s" % (build, name), SECTIONS + "--\n" + rows)

    def modules(self, *lines):
        for name in lost_symbols.LIBRARIES:
            self.write("modules/%s.txt" % name.split(".")[0],
                       "".join("      2 %s\n" % line for line in lines))

    def check(self):
        ran = subprocess.run(
            [sys.executable, "-B", lost_symbols.__file__, "--reference", str(self.root / "apt"),
             "--build", str(self.root / "new"), "--modules", str(self.root / "modules"),
             "--include", str(self.root / "include"), "--templates", "templates.so",
             "--tools", str(self.root / "tools"), "--out", str(self.root / "out"), "--jobs", "2"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        found = self.root / "out" / "lost_symbols.json"
        self.assertTrue(found.exists(), ran.stdout)
        return ran, json.loads(found.read_text())

    def test_what_every_program_has_itself_may_go(self):
        ran, found = self.check()
        self.assertEqual(ran.returncode, 0, ran.stdout)
        self.assertEqual(found["libraries"]["libLLVM.so.20.1"],
                         {"exported": 4, "lost": 1, "functions": 1, "vtables": 0, "other data": 0,
                          "said to be droppable": 1, "in no module": 0})
        # The symbols that the libraries of the reference give, of the three asked for.
        self.assertEqual(found["headers"], {"read": 1, "not read": [], "asked for": 2})
        self.assertEqual(found["templates"], {"declared": 0, "never defined": [], "lost": {}})

    def test_one_that_no_module_defines_any_more_may_go(self):
        self.modules("D--W---X kept()")
        ran, found = self.check()
        self.assertEqual(ran.returncode, 0, ran.stdout)
        self.assertEqual(found["libraries"]["libLLVM.so.20.1"]["in no module"], 1)

    def test_one_that_a_module_wants_kept_fails(self):
        self.modules("D--W-O-X inlined()", "D--W---X inlined()")
        ran, _ = self.check()
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertIn("inlined() is gone, and a module wants it kept", ran.stdout)

    def test_a_strong_one_fails(self):
        self.library("apt", [*KEPT, "FUNC GLOBAL 1 other"])
        ran, _ = self.check()
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertIn("other is gone, which only the library has", ran.stdout)

    def test_data_that_programs_write_fails(self):
        self.library("apt", [*KEPT, "OBJECT WEAK 2 _ZTVtable", "OBJECT WEAK 3 calls"])
        ran, found = self.check()
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertIn("calls is gone, a state that two copies would not share", ran.stdout)
        self.assertNotIn("_ZTVtable is gone", ran.stdout)
        self.assertEqual(found["libraries"]["libLLVM.so.20.1"]["vtables"], 1)

    def test_one_that_a_header_asks_for_fails(self):
        self.write("include/clang/b.h", "asks inlined()\n")
        ran, _ = self.check()
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertIn("inlined() is gone, and clang/b.h asks for it", ran.stdout)

    def test_a_template_without_its_definition_is_told(self):
        self.library("apt", [*KEPT, "FUNC WEAK 1 void$n::A<int>::hidden<n::B<2>>(int)",
                             "FUNC WEAK 1 n::A<int>::shown()"])
        self.write("include/llvm/a.h", "declared public n::A::hidden\ndeclared public n::A::shown\n")
        self.write("include/llvm/b.h", "defined public n::A::shown\n")
        ran, found = self.check()
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertEqual(found["templates"]["never defined"], ["public n::A::hidden"])
        self.assertEqual(found["templates"]["lost"],
                         {"public n::A::hidden": ["void n::A<int>::hidden<n::B<2>>(int)"]})
        self.assertIn("n::A::hidden is gone, and the headers only declare it", ran.stdout)

    def test_one_that_a_class_leaves_to_those_that_derive_from_it_fails(self):
        self.library("apt", [*KEPT, "FUNC WEAK 1 n::A<int>::hidden()"])
        self.write("include/llvm/a.h", "declared protected n::A::hidden\n")
        ran, found = self.check()
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertEqual(list(found["templates"]["lost"]), ["protected n::A::hidden"])

    def test_a_private_one_is_told_and_does_not_fail(self):
        self.library("apt", [*KEPT, "FUNC WEAK 1 n::A<int>::hidden()"])
        self.write("include/llvm/a.h", "declared private n::A::hidden\n")
        ran, found = self.check()
        self.assertEqual(ran.returncode, 0, ran.stdout)
        self.assertEqual(list(found["templates"]["lost"]), ["private n::A::hidden"])

    def test_a_header_that_cannot_be_read_alone_is_told(self):
        self.write("include/llvm/part.h", "broken\n")
        ran, found = self.check()
        self.assertEqual(ran.returncode, 0, ran.stdout)
        self.assertEqual(found["headers"]["not read"], ["llvm/part.h"])

    def test_names_without_their_arguments(self):
        for text, name in (
                ("llvm::A<int>::b<c::D<1>>(int) const", "llvm::A::b"),
                ("std::vector<int> llvm::f<int>(std::vector<int>)", "llvm::f"),
                ("bool llvm::operator<<int>(A<int> const&)", "llvm::operator<"),
                ("llvm::A<int>::operator()(int) const", "llvm::A::operator()"),
                ("llvm::raw_ostream& llvm::operator<<<int>(llvm::raw_ostream&, int)",
                 "llvm::operator<<"),
                ("llvm::A<(llvm::E)1>::operator->() const", "llvm::A::operator->"),
                ("llvm::A<int>::operator bool() const", "llvm::A::operator bool"),
                ("(anonymous namespace)::f(int)", "(anonymous namespace)::f"),
                ("llvm::f()::'lambda'(int)::operator()(int) const", None)):
            self.assertEqual(lost_symbols.plain_name(text), name, text)


if __name__ == "__main__":
    unittest.main()
