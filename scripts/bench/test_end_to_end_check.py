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
cache = options["compile-ir-cache-dir"]
os.makedirs(cache)
for unit in json.load(open(options["compdb"])):
    headers = "-include-pch" in unit["arguments"]
    text = "; ModuleID\\nsource\\ndefine void @f()\\n" + NODES + \\
        '!99 = !{!"clang version 20.1.8 (%s)"}\\n' % (os.path.dirname(sys.argv[0])[-3:])
    if headers:
        text = text.replace("line: 7,", "line: 70,")
    if headers and other == "code":
        text = text.replace("@f()", "@f(i32)")
    key = os.path.join(cache, hashlib.md5(unit["file"].encode()).hexdigest())
    open(key + ".bc", "w").write(text)
    json.dump({"source": {"path": unit["file"]}, "llvm": "20.1.8",
               "coretraceCompiler": "v13" if other == "revision" else "v14",
               "diagnostics": "a warning"}, open(key + ".json", "w"))
open(options["sarif-out"], "w").write("{}")
alerts = [{"id": 1, "rule": "a"}] * (2 if headers and other == "report" else 1)
print(json.dumps({"diagnostics": alerts}))
""".replace("import hashlib", "NODES = %r\nimport hashlib" % NODES)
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
        (self.root / "corpus.json").write_text(json.dumps(
            [{"directory": str(self.root), "file": str(self.root / name),
              "arguments": ["-isystem", str(self.root / "include"), "-c"]}
             for name in ("one.cpp", "two.cpp")]))

    def check(self, **other):
        for build, what in other.items():
            (self.root / build / "OTHER").write_text(what)
        ran = subprocess.run(
            [sys.executable, "-B", end_to_end_check.__file__, "--out", str(self.root / "out"),
             *("--%s-corpus=%s" % (name, self.root / "corpus.json")
               for name in ("campaign", "docker", "plain")),
             "--resource-dir", "/clang", "--llvm-bin", str(self.root / "llvm"),
             "--revision", "v14", "--jobs", "2",
             *("--build=%s=%s" % (name, self.root / name) for name in ("apt", "new"))],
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

    def test_another_code_or_report_fails(self):
        for what, named in (("code", "apt, headers: 2 sources with other code"),
                            ("report", "apt, headers: another JSON report")):
            with self.subTest(what):
                ran, _ = self.check(apt=what)
                self.assertEqual(ran.returncode, 1, ran.stdout)
                self.assertIn(named, ran.stdout)

    def test_another_version_of_compilerlib_fails(self):
        ran, _ = self.check(new="revision")
        self.assertEqual(ran.returncode, 1, ran.stdout)
        self.assertIn("new was built with coretrace-compiler v13, not v14", ran.stdout)


if __name__ == "__main__":
    unittest.main()
