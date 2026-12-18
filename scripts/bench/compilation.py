#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Measures compilerlib's compilations outside instrumentation, with bench/compilation's program.

  compilation.py corpus lua|sqlite --src DIR --out FILE
  compilation.py corpus analyzer --root DIR --build DIR --out FILE

A corpus is a compile database of absolute directories and files, with the arguments
coretrace-stack-analyzer keeps of each command: no compiler, output, dependency file or source.
lua: the sources of Lua with the options of its makefile; sqlite: the amalgamation, -O2;
analyzer: the analyzer's own sources, as its build directory compiles them.
"""

import argparse
import glob
import json
import os
import shlex
import sys

# ---- Corpora ------------------------------------------------------------------------------

def strip_command(args, directory, file):
    """What CompileCommands.cpp of coretrace-stack-analyzer keeps of a command."""
    start = 0
    while start < len(args) and not args[start].startswith(("-", "@")):
        start += 1
    args = args[start:]
    kept, i = [], 0
    while i < len(args):
        arg = args[i]
        if arg in ("-o", "--output", "-MF", "-MT", "-MQ"):
            i += 2
            continue
        if (len(arg) > 2 and arg.startswith("-o")) or \
                (len(arg) > 3 and arg.startswith(("-MF", "-MT", "-MQ"))) or \
                arg in ("-M", "-MM", "-MD", "-MMD", "-MG", "-MP"):
            i += 1
            continue
        kept.append(arg)
        i += 1
    target = os.path.normpath(os.path.join(directory, file))
    for i, arg in enumerate(kept):
        if not arg.startswith("-") and os.path.normpath(os.path.join(directory, arg)) == target:
            del kept[i]
            break
    return kept


def corpus_command(options):
    entries = []
    if options.name == "lua":
        src = os.path.abspath(options.src)
        # The options of Lua's makefile, for Linux.
        for path in sorted(glob.glob(os.path.join(src, "*.c"))):
            entries.append({"directory": src, "file": path,
                            "arguments": ["-std=gnu99", "-O2", "-Wall", "-Wextra",
                                          "-DLUA_COMPAT_5_3", "-DLUA_USE_LINUX", "-c"]})
    elif options.name == "sqlite":
        src = os.path.abspath(options.src)
        entries.append({"directory": src, "file": os.path.join(src, "sqlite3.c"),
                        "arguments": ["-O2", "-c"]})
    else:
        root = os.path.abspath(options.root)
        seen = set()
        for entry in json.load(open(os.path.join(options.build, "compile_commands.json"))):
            directory = entry["directory"]
            file = os.path.normpath(os.path.join(directory, entry["file"]))
            own = file.startswith(os.path.join(root, "src") + os.sep) or \
                file == os.path.join(root, "main.cpp")
            if not own or file in seen:
                continue
            seen.add(file)
            args = entry.get("arguments") or shlex.split(entry["command"])
            entries.append({"directory": directory, "file": file,
                            "arguments": strip_command(args, directory, entry["file"])})
        entries.sort(key=lambda entry: entry["file"])
    if not entries:
        sys.exit("no source for the corpus " + options.name)
    json.dump(entries, open(options.out, "w"), indent=1)
    print("%s: %d sources" % (options.name, len(entries)))


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    corpus = commands.add_parser("corpus")
    corpus.add_argument("name", choices=["lua", "sqlite", "analyzer"])
    corpus.add_argument("--src")
    corpus.add_argument("--root")
    corpus.add_argument("--build")
    corpus.add_argument("--out", required=True)
    options = parser.parse_args()
    {"corpus": corpus_command}[options.command](options)


if __name__ == "__main__":
    main()
