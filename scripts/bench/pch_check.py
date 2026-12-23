#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""What the precompiled headers of pch.py change, for the campaign b7a.

  pch_check.py traps --clang PATH --out DIR

traps compiles small programs, alone and with a precompiled header, to see which changes Clang
refuses, and which it lets through without a word.
Each writes a JSON file of its name in DIR, and prints a table.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from ir_compare import write_table


# ---- Comparisons ----------------------------------------------------------------------------

def verdict(alone, after):
    """What a precompiled header does to a program: (code, error) alone, then with it."""
    if alone[0] is None:
        return "does not compile either way" if after[0] is None else \
            "compiles, silently, what does not compile alone"
    if after[0] is None:
        return "refused"
    return "same code" if alone[0] == after[0] else "other code, silently"


# ---- traps ----------------------------------------------------------------------------------

CONF = "#pragma once\n#ifdef WIDE\ntypedef long long num;\n#else\ntypedef int num;\n#endif\n"
SIZE = '#include "conf.h"\nint size() { return sizeof(num); }\n'
CHECKED = "#include <cassert>\ninline int half(int n) { assert(n % 2 == 0); return n / 2; }\n"
OVERLOADS = {"a.h": "#pragma once\ninline int pick(long) { return 1; }\n",
             "b.h": "#pragma once\ninline int pick(int) { return 2; }\n",
             "c.h": "#pragma once\ninline int call() { return pick(0); }\n"}


def same_size_and_time(path, text):
    """Another text of the same size, with the time of the former, as an archive restores it."""
    former = os.stat(path)
    assert len(text) == former.st_size
    path.write_text(text)
    os.utime(path, ns=(former.st_atime_ns, former.st_mtime_ns))


def touched(path):
    former = os.stat(path)
    os.utime(path, ns=(former.st_atime_ns, former.st_mtime_ns + 5 * 10 ** 9))


VALUE = "#pragma once\ninline int value() { return %d; }\n"
GUARDED = "#ifndef VALUE_H\n#define VALUE_H\ninline int value() { return %d; }\n#endif\n"
USE_VALUE = '#include "value.h"\nint use() { return value(); }\n'
CONTENT = ["-fpch-validate-input-files-content"]
NO_TIME = ["-Xclang", "-fno-pch-timestamp"]
# Each: its name; the files; what the precompiled header includes; the source; the arguments of
# both, of the header only and of the source only; what happens between the two.
TRAPS = [
    ("nothing differs", {"conf.h": CONF}, '#include "conf.h"\n', SIZE, [], [], [], None),
    ("the source lacks an #include that the header has", {}, "#include <vector>\n",
     "int count() { return std::vector<int>(3).size(); }\n", [], [], [], None),
    ("the source defines a macro before its #include", {"conf.h": CONF}, '#include "conf.h"\n',
     "#define WIDE 1\n" + SIZE, [], [], [], None),
    ("-D for the source only", {"conf.h": CONF}, '#include "conf.h"\n', SIZE, [], [],
     ["-DWIDE"], None),
    ("-D for the header only", {"conf.h": CONF}, '#include "conf.h"\n', SIZE, [], ["-DWIDE"], [],
     None),
    ("-DNDEBUG for the source only", {"half.h": "#pragma once\n" + CHECKED},
     '#include "half.h"\n', '#include "half.h"\nint use(int n) { return half(n); }\n', [], [],
     ["-DNDEBUG"], None),
    ("the same headers in another order", OVERLOADS, '#include "b.h"\n',
     '#include "a.h"\n#include "c.h"\n#include "b.h"\nint use() { return call(); }\n', [], [], [],
     None),
    ("another -std", {"conf.h": CONF}, '#include "conf.h"\n', SIZE, [], ["-std=c++17"],
     ["-std=c++20"], None),
    ("another -march", {"conf.h": CONF}, '#include "conf.h"\n', SIZE, [], [],
     ["-march=haswell"], None),
    ("-fno-exceptions for the source only", {"conf.h": CONF}, '#include "conf.h"\n', SIZE, [],
     [], ["-fno-exceptions"], None),
    ("-fno-rtti for the source only", {"conf.h": CONF}, '#include "conf.h"\n', SIZE, [], [],
     ["-fno-rtti"], None),
    ("-O0 for the header, -O2 for the source",
     {"level.h": "#pragma once\n#ifdef __OPTIMIZE__\nenum { level = 1 };\n#else\n"
                 "enum { level = 0 };\n#endif\n"}, '#include "level.h"\n',
     '#include "level.h"\nint use() { return level; }\n', [], ["-O0"], ["-O2"], None),
    ("a header changes afterwards", {"value.h": VALUE % 1}, '#include "value.h"\n', USE_VALUE, [],
     [], [], lambda root: (root / "value.h").write_text(VALUE % 1234)),
    ("a header changes, its size and time kept", {"value.h": VALUE % 1}, '#include "value.h"\n',
     USE_VALUE, [], [], [], lambda root: same_size_and_time(root / "value.h", VALUE % 2)),
    ("the same, with -fpch-validate-input-files-content", {"value.h": VALUE % 1},
     '#include "value.h"\n', USE_VALUE, CONTENT, [], [],
     lambda root: same_size_and_time(root / "value.h", VALUE % 2)),
    ("a header's time changes, not its text", {"value.h": VALUE % 1}, '#include "value.h"\n',
     USE_VALUE, [], [], [], lambda root: touched(root / "value.h")),
    ("the same, with -fpch-validate-input-files-content, the header under #pragma once",
     {"value.h": VALUE % 1}, '#include "value.h"\n', USE_VALUE, CONTENT, [], [],
     lambda root: touched(root / "value.h")),
    ("the same, the header under an include guard", {"value.h": GUARDED % 1},
     '#include "value.h"\n', USE_VALUE, CONTENT, [], [], lambda root: touched(root / "value.h")),
    ("the same with -fno-pch-timestamp too, the header under #pragma once",
     {"value.h": VALUE % 1}, '#include "value.h"\n', USE_VALUE, CONTENT + NO_TIME, [], [],
     lambda root: touched(root / "value.h")),
    ("a header changes, its size kept, with these two options", {"value.h": VALUE % 1},
     '#include "value.h"\n', USE_VALUE, CONTENT + NO_TIME, [], [],
     lambda root: (root / "value.h").write_text(VALUE % 2)),
    ("a header of the same name appears earlier in the search path, under #pragma once",
     {"late/value.h": VALUE % 1}, "#include <value.h>\n",
     USE_VALUE.replace('"value.h"', "<value.h>"), ["-Iearly", "-Ilate"], [], [],
     lambda root: (root / "early" / "value.h").write_text(VALUE % 2)),
    ("the same, under an include guard", {"late/value.h": GUARDED % 1}, "#include <value.h>\n",
     USE_VALUE.replace('"value.h"', "<value.h>"), ["-Iearly", "-Ilate"], [], [],
     lambda root: (root / "early" / "value.h").write_text(GUARDED % 2)),
    ("a header disappears", {"value.h": VALUE % 1}, '#include "value.h"\n',
     '#include <cstddef>\nint use() { return 1; }\n', [], [], [],
     lambda root: (root / "value.h").unlink()),
]


def run_trap(clang, root, trap):
    name, files, header, source, both, of_header, of_source, between = trap
    shutil.rmtree(root, ignore_errors=True)
    for directory in ("early", "late"):
        os.makedirs(root / directory)
    for path, text in files.items():
        (root / path).write_text(text)
    (root / "common.hpp").write_text(header)
    (root / "source.cpp").write_text(source)
    standard = [] if any(option.startswith("-std") for option in of_source) else ["-std=c++20"]
    options = [*standard, *both]
    subprocess.run([clang, *options, *of_header, "-x", "c++-header", "common.hpp", "-o",
                    "common.pch"], cwd=root, check=True)
    if between:
        between(root)

    def compiled(*more):
        ran = subprocess.run([clang, *options, *of_source, *more, "-S", "-emit-llvm",
                              "source.cpp", "-o", "-"], cwd=root, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
        return (ran.stdout if ran.returncode == 0 else None), ran.stderr

    alone, after = compiled(), compiled("-include-pch", "common.pch")
    errors = [line for line in after[1].splitlines() if "error:" in line]
    return {"trap": name, "verdict": verdict(alone, after), "clang_says": errors[:1],
            "warnings": after[1].count("warning:")}


def traps_command(options):
    root = Path(options.out, "traps").resolve()
    found = [run_trap(os.path.abspath(options.clang), root, trap) for trap in TRAPS]
    shutil.rmtree(root)
    Path(options.out, "traps.json").write_text(json.dumps(found, indent=1))
    lines = ["| what differs between the precompiled header and the source | with the "
             "precompiled header | what Clang says |", "|---|---|---|"]
    lines += ["| %s | %s | %s |" % (trap["trap"], trap["verdict"],
                                    " ".join(trap["clang_says"]).replace(str(root) + "/", "") or
                                    "nothing") for trap in found]
    write_table(options.out, "traps", lines)
    if found[0]["verdict"] != "same code":
        sys.exit("a precompiled header changes a program when nothing differs")


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, needed in (("traps", ["--clang"]),):
        command = commands.add_parser(name)
        for option in needed + ["--out"]:
            command.add_argument(option, required=True)
    options = parser.parse_args()
    os.makedirs(options.out, exist_ok=True)
    {"traps": traps_command}[options.command](options)


if __name__ == "__main__":
    main()
