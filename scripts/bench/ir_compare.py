#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Compares the modules that two compilations of a source give, for the campaigns b7.

  ir_compare.py builds --corpus NAME=FILE [--corpus ...] --bench NAME=PATH [--bench ...]
                       --clang NAME=PATH [--clang ...] --llvm-bin DIR --out DIR [--jobs N]

compares
  the code: the text of the module without its debug information, its local names and the order
  of the uses of each value included, then without those two
  the debug information: every node, a reference to another node replaced by what that one names,
  so that numbers and order do not count; and, among them, the types that lose or gain their
  definition or a member
The version of Clang that a module names is left out: each build of LLVM writes its own.

builds compiles each corpus with compilerlib linked with each build of LLVM (--bench) and with
the clang of each (--clang), against the first --bench, and compares the arguments of the -cc1 job
that each clang's driver builds. It writes builds.json in DIR, and prints a table.
"""

import argparse
import collections
import concurrent.futures
import json
import os
import re
import shlex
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


# ---- builds ---------------------------------------------------------------------------------

def frontend_job(clang, unit):
    """The arguments of the -cc1 job that the driver of a clang builds for a unit, without the
    directories of this clang, which are its own."""
    ran = subprocess.run([clang, *unit["arguments"], "-g", "-emit-llvm", unit["file"], "-o",
                          "out.bc", "-###"], cwd=unit["directory"], check=True, text=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    job = next(line for line in ran.stderr.splitlines() if '"-cc1"' in line)
    prefix = os.path.dirname(os.path.dirname(os.path.realpath(clang)))
    return [argument.replace(prefix, "<this build>") for argument in shlex.split(job)[1:]]


def argument_changes(alone, after):
    one, other = collections.Counter(alone), collections.Counter(after)
    return {"gone": sorted((one - other).elements()), "new": sorted((other - one).elements())}


def builds_command(options):
    benches, clangs, corpora = ([item.split("=", 1) for item in given] for given in
                                (options.bench, options.clang, options.corpus))
    ways = [("compilerlib on " + name, path, ("file",)) for name, path in benches] + \
        [("clang of " + name, benches[0][1], ("process", "--clang", path))
         for name, path in clangs]
    reference = ways[0][0]
    found = {"reference": reference, "corpora": {}, "jobs": {}}
    lines = ["Against %s, over the sources of each corpus:" % reference, "",
             "| corpus | build | sources | failures | code identical | other names or order of "
             "uses only | code different | same debug information |", "|" + "---|" * 8]
    for corpus, path in corpora:
        units = json.loads(Path(path).read_text())
        directory = os.path.join(options.out, "builds", corpus)
        results = {way: load(bench, path, os.path.join(directory, way), options.jobs, mode,
                             ["--keep-bitcode"]) for way, bench, mode in ways}
        names = [way for way, _, _ in ways[1:]]
        compared = compare_sources(options.llvm_bin, directory, len(units), names, reference,
                                   options.jobs)
        found["corpora"][corpus] = {}
        for way in names:
            facts = {"failures": results[way]["failures"], "code": collections.Counter(),
                     "same_debug_information": 0, "differences": {}}
            for unit, comparisons in zip(units, compared):
                comparison = comparisons.get(way)
                if comparison is None:
                    continue
                facts["code"][comparison["code"]] += 1
                same = not any(comparison["debug"].values())
                facts["same_debug_information"] += same
                if not same or comparison["code"] != "identical":
                    facts["differences"][unit["file"]] = comparison
            found["corpora"][corpus][way] = facts
            lines.append("| %s | %s | %d | %d | %d | %d | %d | %d |" % (
                corpus, way, len(units), facts["failures"], facts["code"]["identical"],
                facts["code"]["other local names or order of uses"], facts["code"]["different"],
                facts["same_debug_information"]))
        shutil.rmtree(directory)
        jobs = {name: frontend_job(clang, units[0]) for name, clang in clangs}
        first = jobs[clangs[0][0]] if clangs else []
        found["jobs"][corpus] = {name: argument_changes(first, job) for name, job in jobs.items()}
    lines += ["", "The -cc1 job that each clang's own driver builds, against the one of the "
              "first; the campaigns give every clang the same job:", ""]
    lines += ["- %s, %s: gone %s; new %s" % (corpus, name, changes["gone"] or "none",
                                            changes["new"] or "none")
              for corpus, by_name in found["jobs"].items() for name, changes in by_name.items()]
    Path(options.out, "builds.json").write_text(json.dumps(found, indent=1))
    write_table(options.out, "builds", lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    builds = commands.add_parser("builds")
    builds.add_argument("--corpus", action="append", required=True)
    builds.add_argument("--bench", action="append", required=True)
    builds.add_argument("--clang", action="append", default=[])
    builds.add_argument("--llvm-bin", required=True)
    builds.add_argument("--out", required=True)
    builds.add_argument("--jobs", type=int, default=os.cpu_count())
    options = parser.parse_args()
    os.makedirs(options.out, exist_ok=True)
    builds_command(options)


if __name__ == "__main__":
    main()
