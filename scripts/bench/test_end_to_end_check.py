#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Tests end_to_end_check.py, every program replaced:
python3 scripts/bench/test_end_to_end_check.py"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import end_to_end_check
from test_end_to_end import BENCH
from test_ir_compare import NODES
from test_pch import CLANG

# Puts the entries of its compile IR cache where the analyzer does. The text of a module stands
# for its bitcode; OTHER, beside the program, says what is not as in the reference.
ANALYZER = """#!/usr/bin/env python3
import hashlib, json, os, sys
options = dict(argument.lstrip("-").split("=", 1) for argument in sys.argv[1:] if "=" in argument)
other = open(os.path.dirname(os.path.realpath(sys.argv[0])) + "/OTHER").read()
if os.environ.get("LD_LIBRARY_PATH") == "/new/lib":
    sys.exit("analyzer: symbol lookup error: undefined symbol: LLVMInitializeM68kTarget")
cache = options["compile-ir-cache-dir"]
os.makedirs(cache)
for unit in json.load(open(options["compdb"])):
    headers = "-include-pch" in unit["arguments"]
    text = "; ModuleID\\nsource\\n" + F + G + NODES + \\
        '!99 = !{!"clang version 20.1.8 (%s)"}\\n' % (os.path.dirname(sys.argv[0])[-3:])
    if headers:
        text = text.replace("line: 7,", "line: 70,")
    if other == "defaults" and options["compdb"].endswith("plain.json"):
        text = text.replace("ret void", "unreachable")
    if headers and other == "code":
        text = text.replace("ret void", "unreachable")
    if headers and other == "order":
        text = text.replace(F, "").replace(G, G + F).replace("#0", "#2")
    key = os.path.join(cache, hashlib.md5(unit["file"].encode()).hexdigest())
    open(key + ".bc", "w").write(text)
    json.dump({"source": {"path": unit["file"]}, "llvm": "20.1.8",
               "coretraceCompiler": "v13" if other == "revision" else "v14",
               "diagnostics": "a warning"}, open(key + ".json", "w"))
open(options["sarif-out"], "w").write("{}")
alerts = [{"id": 1, "rule": "a"}] * (2 if headers and other == "report" else 1)
print(json.dumps({"diagnostics": alerts}))
""".replace("import hashlib", "NODES = %r\nF = %r\nG = %r\nimport hashlib" % (
    NODES, "define void @f() #0 {\n  ret void\n}\n", "define void @g() #0 {\n  ret void\n}\n"))
# llvm-dis gives the whole text; opt, asked to strip the debug information, not the metadata.
PRINT = """#!/usr/bin/env python3
import sys
for line in open([argument for argument in sys.argv[1:] if argument.endswith(".bc")][0]):
    if sys.argv[0].endswith("llvm-dis") or not line.startswith("!"):
        print(line, end="")
"""


class Check(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        for name in ("include", "apt", "new", "llvm"):
            (self.root / name).mkdir()
        for name, text in (("include/a.h", "class a;\n"), ("one.cpp", "#include <a.h>\nint one;\n"),
                           ("two.cpp", "#include <a.h>\nint two;\n"), ("apt/OTHER", ""),
                           ("new/OTHER", "")):
            (self.root / name).write_text(text)
        programs = [(build + "/" + name, text) for build in ("apt", "new") for name, text in
                    (("stack_usage_analyzer", ANALYZER), ("compile_bench", BENCH),
                     ("clang", CLANG), ("clang.version", "20.1.8"))]
        for name, text in programs + [("llvm/opt", PRINT), ("llvm/llvm-dis", PRINT)]:
            (self.root / name).write_text(text)
            (self.root / name).chmod(0o755)
        for corpus in ("campaign", "docker", "plain"):
            (self.root / (corpus + ".json")).write_text(json.dumps(
                [{"directory": str(self.root), "file": str(self.root / name),
                  "arguments": ["-isystem", str(self.root / "include"), "-c"]}
                 for name in ("one.cpp", "two.cpp")]))

    def check(self, *more, **other):
        for build, what in other.items():
            (self.root / build / "OTHER").write_text(what)
        ran = subprocess.run(
            [sys.executable, "-B", end_to_end_check.__file__, "--out", str(self.root / "out"),
             *("--%s-corpus=%s" % (name, self.root / (name + ".json"))
               for name in ("campaign", "docker", "plain")),
             "--resource-dir", "/clang", "--llvm-bin", str(self.root / "llvm"),
             "--revision", "v14", "--jobs", "2",
             *("--build=%s=%s" % (name, self.root / name) for name in ("apt", "new")), *more],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        rows = [[cell.strip() for cell in line.strip("|").split("|")]
                for line in ran.stdout.splitlines() if line.startswith("|")]
        header = rows[0]
        return ran, {row[1] + " of " + row[0]: dict(zip(header, row)) for row in rows[2:]
                     if len(row) == len(header)}

    def test_what_is_the_same_and_what_is_not_are_told_apart(self):
        ran, rows = self.check()
        self.assertEqual(ran.returncode, 0, ran.stdout)
        new, headers = rows["new of campaign"], rows["apt, headers of campaign"]
        # Another build writes its name in the bitcode, and nothing else.
        self.assertEqual((new["same bitcode, byte for byte"], new["same code"],
                          new["same debug information"]), ("0", "2", "2"))
        # The precompiled headers change a line of the debug information, not the code.
        self.assertEqual((headers["same bitcode, byte for byte"], headers["same code"],
                          headers["same debug information"]), ("0", "2", "0"))
        for row in rows.values():
            self.assertEqual((row["same Clang diagnostics"], row["same JSON report"],
                              row["same SARIF report"]), ("2", "yes", "yes"))
        self.assertEqual({name.split(" of ")[1] for name in rows},
                         {"campaign", "docker", "plain"})
        found = json.loads((self.root / "out" / "identity.json").read_text())
        facts = found["campaign"]["apt, headers"]
        self.assertEqual(facts["lost"], {"DIDerivedType": 2, "DICompositeType": 2})
        self.assertEqual(facts["members"], {"_ZTS1S": 2})
        self.assertIn("line: 70", facts["examples"]["new"]["DIDerivedType"][0])

    def test_a_program_that_does_not_start_on_other_libraries_is_told_not_fatal(self):
        ran, rows = self.check("--libraries=new=/new/lib", "--libraries=apt=/apt/lib")
        self.assertEqual(ran.returncode, 0, ran.stdout)
        self.assertIn("- libraries, program of apt, libraries of new: exits with 1, analyzer: symbol "
                      "lookup error: undefined symbol: LLVMInitializeM68kTarget\n", ran.stdout)
        # Its bitcode against the one of the program linked with these libraries.
        self.assertEqual(rows["program of new, libraries of apt of libraries"]["same code"], "2")

    def test_a_build_that_takes_the_place_of_another_must_do_so_everywhere(self):
        alone = ("--no-headers", "--drop-in")
        ran, rows = self.check(*alone, "--libraries=new=/apt/lib")
        self.assertEqual(ran.returncode, 0, ran.stdout)
        self.assertEqual(set(rows), {
            "%s of %s" % (name, group) for name in ("apt", "new")
            for group in ("campaign", "docker", "plain")} | {
                "program of apt, libraries of new of libraries"})
        ran, _ = self.check(*alone, "--libraries=new=/new/lib")
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertIn("**program of apt, libraries of new: does not run**", ran.stdout)
        ran, _ = self.check(*alone, new="defaults")
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertIn("**plain, new: 2 sources with other code**", ran.stdout)
        # Other defaults are expected of a build that does not claim to be the same.
        ran, _ = self.check("--no-headers", new="defaults")
        self.assertEqual(ran.returncode, 0, ran.stdout)

    def test_the_same_functions_in_another_order_are_told_from_other_ones(self):
        for what, order, other in (("order", "2", "0"), ("code", "0", "2")):
            with self.subTest(what):
                ran, rows = self.check(apt=what)
                self.assertEqual(ran.returncode, 0, ran.stdout)
                row = rows["apt, headers of campaign"]
                self.assertEqual((row["same code"], row["same functions, other order"],
                                  row["other code"]), ("0", order, other))
        found = json.loads((self.root / "out" / "identity.json").read_text())
        self.assertEqual(found["campaign"]["apt, headers"]["functions"], {"f": 2, "g": 2})

    def test_headers_without_their_templates_are_compared_too(self):
        _, rows = self.check()
        self.assertEqual(rows["apt, headers not instantiated of campaign"]["same code"], "2")
        self.assertNotIn("new, headers not instantiated of campaign", rows)

    def test_another_report_fails(self):
        ran, _ = self.check(apt="report")
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertIn("apt, headers: another JSON report", ran.stdout)

    def test_another_version_of_compilerlib_fails(self):
        ran, _ = self.check(new="revision")
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertIn("new was built with coretrace-compiler v13, not v14", ran.stdout)


if __name__ == "__main__":
    unittest.main()
