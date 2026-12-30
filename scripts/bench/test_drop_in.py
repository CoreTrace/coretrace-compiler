#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Tests drop_in.py, every program replaced: python3 scripts/bench/test_drop_in.py"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import drop_in

# A library is a text: its symbols, a line each, then what llvm-readelf says of it.
NM = """#!/usr/bin/env python3
import sys
print(open(sys.argv[-1]).read().split("--\\n")[0], end="")
"""
READELF = """#!/usr/bin/env python3
import sys
print(open(sys.argv[-1]).read().split("--\\n")[1], end="")
"""
# Says which libraries it takes and what it misses in them: the symbols of the file NEEDS beside
# the program that the library has not.
LDD = """#!/usr/bin/env python3
import os, sys
program = os.path.realpath(sys.argv[-1])
root = os.environ.get("LD_LIBRARY_PATH") or os.path.join(os.path.dirname(program), "../lib")
library = os.path.join(root, "libLLVM.so.20.1")
print("\\tlibLLVM.so.20.1 => %s (0x1)" % library)
needs = open(os.path.join(os.path.dirname(program), "NEEDS")).read().split()
for symbol in needs:
    if symbol + "@@" not in open(library).read():
        print("undefined symbol: %s\\t(%s)" % (symbol, program), file=sys.stderr)
"""
# OTHER, beside it, is what it does not do as the reference.
CLANG = """#!/usr/bin/env python3
import os, sys
here = os.path.dirname(os.path.realpath(sys.argv[0]))
other = open(here + "/OTHER").read()
if sys.argv[1:] == ["-print-resource-dir"]:
    print(os.path.dirname(here) + "/lib/clang/20")
elif "-S" in sys.argv:
    given = "-resource-dir" in sys.argv and sys.argv[sys.argv.index("-resource-dir") + 1]
    text = '\\t.ident "Vendor%s clang version 20.1.8 (x)"\\n\\tret\\n' % other
    # Its own headers, from the root that they share with the source: not a whole path.
    text += "\\t.file %s\\n" % (given or os.path.basename(os.path.dirname(here)))
    if "-fno-verbose-asm" not in sys.argv:
        text += "# string offset=%d\\n" % (len(here) + ("new" in here))
    if other == "code" and "-O2" in sys.argv:
        text += "\\tud2\\n"
    open(sys.argv[sys.argv.index("-o") + 1], "w").write(text)
elif "-o" in sys.argv:
    path = sys.argv[sys.argv.index("-o") + 1]
    open(path, "w").write("#!/bin/sh\\necho hello\\n")
    os.chmod(path, 0o755)
else:
    print("Ubuntu clang version 20.1.8 (%s)" % here)
    print(sys.argv[1:], here + "/../lib", "-pie" if other != "defaults" else "")
"""
SYMBOLS = ["strong@@L T 10 4", "data@@L D 20 8", "inlined@@L W 30 4"]
ELF = "soname: [libLLVM.so.20.1]\nNEEDED [libc.so.6]\nName: GLIBC_2.34\nName: GLIBC_2.9\n"


class DropIn(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        for build in ("apt", "new"):
            self.program(build + "/bin/clang", CLANG)
            self.write(build + "/bin/OTHER", "")
            self.library(build, SYMBOLS)
        self.write("apt/bin/NEEDS", "strong data")
        self.program("apt/bin/opt",
                     "#!/bin/sh\necho ${LD_LIBRARY_PATH:+CoreTrace }LLVM version 20\n")
        for name, text in (("llvm-nm", NM), ("llvm-readelf", READELF), ("ldd", LDD)):
            self.program("tools/" + name, text)
        self.write("a.c", "")
        self.write("corpus.json", json.dumps([{
            "directory": str(self.root), "file": str(self.root / "a.c"), "arguments": ["-c"]}]))

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def program(self, name, text):
        self.write(name, text).chmod(0o755)

    def library(self, build, symbols, elf=ELF):
        for name in drop_in.LIBRARIES:
            self.write("%s/lib/%s" % (build, name), "\n".join(symbols) + "\n--\n" + elf)

    def check(self, *more):
        ran = subprocess.run(
            [sys.executable, "-B", drop_in.__file__, "--reference", str(self.root / "apt"),
             "--build", str(self.root / "new"), "--tools", str(self.root / "tools"), "--compdb",
             str(self.root / "corpus.json"), "--out", str(self.root / "out"), "--jobs", "2",
             *more],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            env=dict(os.environ, PATH="%s:%s" % (self.root / "tools", os.environ["PATH"])))
        found = self.root / "out" / "drop_in.json"
        self.assertTrue(found.exists(), ran.stdout)
        return ran, json.loads(found.read_text())

    def test_a_build_that_takes_the_place_of_the_other(self):
        ran, found = self.check()
        self.assertEqual(ran.returncode, 0, ran.stdout)
        self.assertEqual(found["libraries"]["libLLVM.so.20.1"]["missing"], {})
        self.assertEqual(found["libraries"]["libLLVM.so.20.1"]["glibc"], ["2.34", "2.34"])
        self.assertEqual(found["programs"], {"checked": 2, "undefined": {}, "other": []})
        self.assertEqual(found["defaults"]["different"], {})
        # Its name in the version is not a difference, nor what follows from its length, nor the
        # place of its headers, which are the same.
        self.assertEqual(found["code"], {"compared": len(drop_in.WAYS), "different": []})

    def test_a_tool_that_names_itself_beside_the_vendor_gives_the_same_answer(self):
        script = ("#!/bin/sh\n[ -n \"$LD_LIBRARY_PATH\" ] && v=CoreTrace || v=Ubuntu\n"
                  "echo \"$v clangd version 20.1.8 ($v)\"\necho \"Features: %s\"\n")
        self.program("apt/bin/clangd", script % "linux")
        ran, found = self.check()
        self.assertEqual(ran.returncode, 0, ran.stdout)
        self.assertEqual(found["programs"]["other"], [])
        self.program("apt/bin/clangd", script % "$v")
        ran, found = self.check()
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertEqual(found["programs"]["other"], ["clangd"])

    def test_a_program_of_the_users_is_only_looked_up(self):
        self.program("user/bin/tool", "#!/bin/sh\necho $$ $LD_LIBRARY_PATH\n")
        self.write("user/bin/NEEDS", "strong")
        self.library("user", SYMBOLS)
        ran, found = self.check("--program", str(self.root / "user" / "bin" / "tool"))
        self.assertEqual(ran.returncode, 0, ran.stdout)
        self.assertEqual(found["programs"]["checked"], 3)

    def test_a_function_inlined_everywhere_may_go_not_one_that_a_program_needs(self):
        self.library("new", SYMBOLS[:2])
        ran, found = self.check()
        self.assertEqual(ran.returncode, 0, ran.stdout)
        self.assertEqual(found["libraries"]["libLLVM.so.20.1"]["missing"], {"W": ["inlined"]})
        self.write("apt/bin/NEEDS", "strong inlined")
        ran, found = self.check()
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertIn("needs symbols that the build has not", ran.stdout)
        self.assertEqual(found["programs"]["undefined"]["opt"], ["inlined"])

    def test_what_each_linker_adds_on_its_own_does_not_count(self):
        self.library("apt", SYMBOLS + ["L@@L A 0", "_end@@L D 40", "__bss_start@@L D 30"])
        ran, found = self.check()
        self.assertEqual(ran.returncode, 0, ran.stdout)
        self.assertEqual(found["libraries"]["libLLVM.so.20.1"]["missing"], {})

    def test_a_missing_function_or_data_of_another_size_fails(self):
        self.library("new", ["data@@L D 20 10", SYMBOLS[2]])
        ran, found = self.check()
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertEqual(found["libraries"]["libLLVM.so.20.1"]["missing"], {"T": ["strong"]})
        self.assertEqual(found["libraries"]["libLLVM.so.20.1"]["resized"], {"data": [8, 16]})

    def test_a_later_glibc_fails(self):
        self.library("new", SYMBOLS, ELF + "Name: GLIBC_2.40\n")
        ran, found = self.check()
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertEqual(found["libraries"]["libLLVM.so.20.1"]["glibc"], ["2.34", "2.40"])

    def test_packed_relocations_ask_for_the_glibc_that_reads_them(self):
        packed = "Name: GLIBC_ABI_DT_RELR\n"
        self.library("new", SYMBOLS, ELF + packed)
        ran, found = self.check()
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertEqual(found["libraries"]["libLLVM.so.20.1"]["glibc"], ["2.34", "2.36"])
        for build, more in (("apt", ""), ("new", packed)):
            self.library(build, SYMBOLS, ELF + "Name: GLIBC_2.38\n" + more)
        ran, found = self.check()
        self.assertEqual(ran.returncode, 0, ran.stdout)
        self.assertEqual(found["libraries"]["libLLVM.so.20.1"]["glibc"], ["2.38", "2.38"])

    def test_other_defaults_fail(self):
        self.write("new/bin/OTHER", "defaults")
        ran, found = self.check()
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertIn("-pie", str(found["defaults"]["different"]))

    def test_other_code_fails(self):
        self.write("new/bin/OTHER", "code")
        ran, found = self.check()
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertEqual([[way, lines] for _, way, lines in found["code"]["different"]],
                         [["-O2", ["", "\tud2"]]])


if __name__ == "__main__":
    unittest.main()
