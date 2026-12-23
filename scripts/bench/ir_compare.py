#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Compares the modules that two compilations of a source give, for the campaigns b7:
  the code: the text of the module without its debug information, its local names and the order
  of the uses of each value included, then without those two
  the debug information: every node, a reference to another node replaced by what that one names,
  so that numbers and order do not count; and, among them, the types that lose or gain their
  definition or a member
The version of Clang that a module names is left out: each build of LLVM writes its own.
"""

import collections
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

NODE = re.compile(r"^!(\d+) = (?:distinct )?!(\w+)\((.*)\)$")
TUPLE = re.compile(r"^!(\d+) = (?:distinct )?!\{(.*)\}$")
REFERENCE = re.compile(r"!(\d+)")
FIELDS = {name: re.compile(r'\b%s: ("(?:[^"\\]|\\.)*"|[\w.|: ]+)' % name)
          for name in ("tag", "identifier", "linkageName", "name", "filename", "line", "flags")}
VERSION = re.compile(r'"[^"\n]*\bclang version [^"\n]*"')


# ---- Debug information ----------------------------------------------------------------------

def field(name, body):
    match = FIELDS[name].search(body)
    return match[1] if match else ""


class DebugNodes:
    def __init__(self, text):
        self.nodes, self.tuples = {}, {}
        for line in text.splitlines():
            node = NODE.match(line)
            if node:
                self.nodes[node[1]] = (node[2], node[3])
                continue
            values = TUPLE.match(line)
            if values:
                self.tuples[values[1]] = values[2]

    def label(self, number, inner=True):
        """What a node names, whatever its number."""
        if number in self.nodes:
            kind, body = self.nodes[number]
            named = next(filter(None, (field(name, body) for name in
                                       ("identifier", "linkageName", "name", "filename"))), "")
            return "%s<%s %s:%s>" % (kind, field("tag", body), named, field("line", body))
        if number in self.tuples and inner:
            return "{%s}" % REFERENCE.sub(lambda match: self.label(match[1], False),
                                          self.tuples[number])
        return "!"

    def described(self):
        return collections.Counter(
            (kind, REFERENCE.sub(lambda match: self.label(match[1]), body))
            for kind, body in self.nodes.values())

    def types(self):
        """The members of each type that has an identifier, None for one only declared."""
        found = {}
        for kind, body in self.nodes.values():
            identifier = field("identifier", body).strip('"')
            if kind != "DICompositeType" or not identifier:
                continue
            elements = re.search(r"\belements: !(\d+)", body)
            members = REFERENCE.findall(self.tuples.get(elements[1], "")) if elements else []
            found[identifier] = None if "DIFlagFwdDecl" in field("flags", body) else sorted(
                self.label(member) for member in members)
        return found


def debug_changes(alone, after):
    """The nodes that only one of two modules has, by kind, and the types that changed."""
    before, later = DebugNodes(alone), DebugNodes(after)
    one, other = before.described(), later.described()

    def by_kind(nodes):
        return dict(collections.Counter(kind for kind, _ in nodes.elements()))

    types, new_types = before.types(), later.types()
    both = sorted(set(types) & set(new_types))
    return {"lost": by_kind(one - other), "new": by_kind(other - one),
            "incomplete": [name for name in both if types[name] is not None
                           and new_types[name] is None],
            "completed": [name for name in both if types[name] is None
                          and new_types[name] is not None],
            "members": [name for name in both if None not in (types[name], new_types[name])
                        and types[name] != new_types[name]]}


# ---- Modules --------------------------------------------------------------------------------

def without_version(text):
    return VERSION.sub('"clang"', text)


def printed(command):
    ran = subprocess.run(command, check=True, stdout=subprocess.PIPE, text=True,
                         errors="replace")
    return without_version(ran.stdout)


def module_texts(llvm_bin, bitcode):
    """The code with its names and order of uses, the code without them, the whole module."""
    strip = [os.path.join(llvm_bin, "opt"), "-S", "-strip-debug", bitcode, "-o", "-"]
    exact = printed(strip + ["-preserve-ll-uselistorder"]).split("\n", 1)[1]
    bare = printed(strip + ["-discard-value-names"]).split("\n", 1)[1]
    whole = printed([os.path.join(llvm_bin, "llvm-dis"), bitcode, "-o", "-"])
    return exact, re.sub(r" *; preds = .*", "", bare), whole


def first_difference(alone, after):
    """The first line where two texts differ, on each side."""
    one, other = alone.splitlines(), after.splitlines()
    for line in range(max(len(one), len(other))):
        pair = [text[line][:300] if line < len(text) else "" for text in (one, other)]
        if pair[0] != pair[1]:
            return pair
    return None


def compare_source(llvm_bin, directory, index, ways, reference="alone"):
    """The module of a source by each way, against the one of the reference."""
    alone = module_texts(llvm_bin, os.path.join(directory, reference, "%d.bc" % index))
    found = {}
    for way in ways:
        bitcode = os.path.join(directory, way, "%d.bc" % index)
        if not os.path.exists(bitcode):
            continue
        exact, bare, whole = module_texts(llvm_bin, bitcode)
        code = ("identical" if exact == alone[0] else
                "other local names or order of uses" if bare == alone[1] else "different")
        found[way] = {"code": code, "debug": debug_changes(alone[2], whole)}
        if code == "different":
            found[way]["first_difference"] = first_difference(alone[1], bare)
    return found


def compare_sources(llvm_bin, directory, count, ways, reference="alone", jobs=1):
    with concurrent.futures.ProcessPoolExecutor(jobs) as pool:
        return list(pool.map(compare_source, [llvm_bin] * count, [directory] * count,
                             range(count), [ways] * count, [reference] * count))


def load(bench, corpus, directory, jobs, mode=("file",), more=()):
    """compile_bench load, its outputs kept in the directory."""
    shutil.rmtree(directory, ignore_errors=True)
    os.makedirs(directory)
    result = os.path.join(directory, "result.json")
    subprocess.run([bench, "load", "--compdb", corpus, "--mode", *mode, "--tmp", directory,
                    "--out", result, "--jobs", str(jobs), *more], check=True)
    for path in Path(directory).glob("header-*.pch"):
        path.unlink()
    return json.loads(Path(result).read_text())


def write_table(out, name, lines):
    text = "\n".join(lines) + "\n"
    Path(out, name + ".md").write_text(text)
    print(text)
