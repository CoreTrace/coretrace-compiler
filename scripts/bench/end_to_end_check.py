#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Compares what coretrace-stack-analyzer reads and reports in the configurations of end_to_end.py,
without timing them.

  end_to_end_check.py --campaign-corpus FILE --docker-corpus FILE --plain-corpus FILE
                      --build NAME=DIR [--build ...] [--libraries NAME=DIR ...]
                      --resource-dir DIR --llvm-bin DIR --revision SHA --out DIR [--jobs N]
                      [--no-headers] [--drop-in] [-- ARGUMENT OF THE ANALYZER...]

The bitcode and Clang's diagnostics are those of the analyzer itself: its compile IR cache, empty
before each run, keeps them. Its entries also name the version of coretrace-compiler that the
analyzer was built with, which must be the one of --revision. The groups:

  campaign   the corpus of the campaign: each build, without and with precompiled headers; for the
             first build, also with the headers made without their templates instantiated
  docker     the same with --compdb-fast, which the analyzer's Docker image asks for; the corpus
             has the options that this one gives every command, for the precompiled headers
  plain      the commands as CMake wrote them, without the target and the code model that the
             builds of LLVM choose differently: each build, without precompiled headers
  libraries  the program linked with one build, on the shared libraries of another (--libraries):
             what these libraries give, against the program linked with them

"Same code" is the text of the module without its debug information, names and order of uses
included; the version of Clang that a module names is left out, and so is no difference. "Same
functions, other order" is the same text, function by function, global by global: Clang emitted
them in another order. DIR has identity.json, with the functions and the debug information that
differ, and the bitcode of the sources whose code differs. The command fails if, in the groups
campaign and docker, a source has other diagnostics, a configuration another report, or a build
without precompiled headers other code. --no-headers leaves the precompiled headers out. With
--drop-in, for builds that claim to take the place of the first, the command also fails if that
happens in the other groups: with other defaults, or if a program does not run on its libraries.
"""

import argparse
import collections
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from end_to_end import PLAN, header_maker, planner
from ir_compare import DebugNodes, debug_changes, first_difference, module_texts, write_table
from pch_check import report_changes

CHANGES = ("incomplete", "completed", "members")


def pieces(text):
    """The functions of a module and its other lines, whatever their order: the numbers of the
    attributes, which follow it, give way to what they stand for, and those of the metadata go."""
    attributes = dict(re.findall(r"^attributes #(\d+) = (\{.*\})$", text, re.M))
    text = re.sub(r"^attributes #.*\n?", "", text, flags=re.M)
    text = re.sub(r"#(\d+)\b", lambda match: attributes.get(match[1], "#"), text)
    text = re.sub(r"!\d+", "!", text)
    functions = re.compile(r"^define .*?^\}$", re.S | re.M)
    return (collections.Counter(functions.findall(text)),
            collections.Counter(functions.sub("", text).splitlines()))


def compare(llvm_bin, one, other):
    """Two files of bitcode: the code, and what changes in the debug information, with examples."""
    texts = [module_texts(llvm_bin, path) for path in (one, other)]
    exact, bare, whole = zip(*texts)
    before, later = (pieces(text) for text in bare)
    code = ("identical" if exact[0] == exact[1] else "names" if bare[0] == bare[1] else
            "order" if before == later else "different")
    found = {"code": code, "debug": debug_changes(*whole), "examples": {}, "functions": sorted(
        {re.search(r'@("[^"]*"|[\w$.]+)\(', body)[1]
         for body in (before[0] - later[0]) + (later[0] - before[0])})}
    if code == "different":
        found["first_difference"] = first_difference(*bare)
    before, later = (DebugNodes(text).described() for text in whole)
    for side, nodes in (("lost", before - later), ("new", later - before)):
        kinds = collections.defaultdict(list)
        for kind, body in sorted(nodes):
            if len(kinds[kind]) < 3:
                kinds[kind].append(body[:400])
        found["examples"][side] = kinds
    return found


class Variant:
    """One run of the analyzer, and what it left."""

    def __init__(self, group, name, reference, directory, commands, more=(), env=None):
        self.group, self.name, self.reference = group, name, reference
        self.directory, self.commands, self.more, self.env = directory, commands, more, env or {}

    def run(self, options, out, sources):
        where = Path(out, self.group, self.name)
        os.makedirs(where)
        cache = where / "cache"
        ran = subprocess.run(
            [os.path.join(self.directory, "stack_usage_analyzer"), "--compdb=" + self.commands,
             "--jobs=%d" % options.jobs, "--format=json", "--sarif-out=%s" % (where / "sarif.json"),
             "--compile-ir-cache-dir=%s" % cache, *self.more, *options.arguments],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=dict(os.environ, **self.env))
        self.failure = ""
        if ran.returncode != 0 and self.group == "libraries":
            self.failure = "exits with %d, %s" % (ran.returncode,
                                                  ran.stderr.strip().splitlines()[-1])
            return
        if ran.returncode != 0:
            sys.exit("%s, %s: the analyzer exited with %d:\n%s" % (
                self.group, self.name, ran.returncode, ran.stderr[-3000:]))
        self.report = ran.stdout
        self.sarif = (where / "sarif.json").read_text()
        (where / "report.json").write_text(ran.stdout)
        entries = {}
        for path in cache.glob("*.json"):
            entry = json.loads(path.read_text())
            entries[entry["source"]["path"]] = (entry, path.with_suffix(".bc"))
        if set(entries) != set(sources):
            sys.exit("%s, %s: %d sources in the cache, not the %d of the corpus" % (
                self.group, self.name, len(entries), len(sources)))
        self.revisions = {entry["coretraceCompiler"] for entry, _ in entries.values()}
        self.diagnostics = [entries[source][0]["diagnostics"] for source in sources]
        self.bitcodes = [where / ("%d.bc" % index) for index in range(len(sources))]
        for source, bitcode in zip(sources, self.bitcodes):
            entries[source][1].rename(bitcode)
        self.digests = [hashlib.sha256(path.read_bytes()).hexdigest() for path in self.bitcodes]
        shutil.rmtree(cache)


def clang_named(llvm_bin, bitcode):
    text = subprocess.run([os.path.join(llvm_bin, "llvm-dis"), str(bitcode), "-o", "-"],
                          stdout=subprocess.PIPE, text=True, check=True).stdout
    return (re.search(r'!\{!"([^"]*clang version [^"]*)"\}', text) or [None, "?"])[1]


def variants(options, out, builds):
    first = next(iter(builds))
    for group, corpus, more in (("campaign", options.campaign_corpus, ()),
                                ("docker", options.docker_corpus, ("--compdb-fast",))):
        for name, directory in builds.items():
            yield Variant(group, name, (group, first), directory, corpus, more)
        for name, directory in builds.items() if options.headers else ():
            plan = os.path.join(out, "plans", group, name)
            os.makedirs(plan)
            subprocess.run(planner("plan", directory, corpus, options.resource_dir, plan, "--kinds",
                                   "strict", "--jobs", str(options.jobs)), check=True)
            for kind, named in ((PLAN, ", headers"), ("strict", ", headers not instantiated")):
                if kind == "strict" and (group, name) != ("campaign", first):
                    continue
                subprocess.run(header_maker(directory, plan, os.path.join(plan, "headers.json"),
                                            options.jobs, kind), check=True)
                yield Variant(group, name + named, (group, first), directory,
                              os.path.join(plan, kind + "-commands.json"), more)
                shutil.rmtree(os.path.join(plan, kind))
    for name, directory in builds.items():
        yield Variant("plain", name, ("plain", first), directory, options.plain_corpus)
    libraries = dict(item.split("=", 1) for item in options.libraries)
    for name, directory in builds.items():
        for other, place in libraries.items():
            if other != name:
                yield Variant("libraries", "program of %s, libraries of %s" % (name, other),
                              ("campaign", other), directory, options.campaign_corpus,
                              env={"LD_LIBRARY_PATH": place})


def facts_of(variant, reference, compared, sources, clang):
    same_bytes = [one == other for one, other in zip(variant.digests, reference.digests)]
    code = collections.Counter(found["code"] for found in compared.values())
    facts = {"clang": clang, "raw_identical": sum(same_bytes),
             "code": {"identical": sum(same_bytes) + code["identical"], "names": code["names"],
                      "order": code["order"], "different": code["different"]},
             "functions": collections.Counter(name for found in compared.values()
                                              for name in found["functions"]),
             "same_debug_information": sum(same_bytes) + sum(
                 not any(found["debug"].values()) for found in compared.values()),
             "same_diagnostics": sum(one == other for one, other in
                                     zip(variant.diagnostics, reference.diagnostics)),
             "same_report": variant.report == reference.report,
             "same_sarif": variant.sarif == reference.sarif,
             "lost": collections.Counter(), "new": collections.Counter(),
             "examples": {"lost": {}, "new": {}}, "sources": {}}
    if not facts["same_report"]:
        facts["alerts_gone"], facts["new_alerts"] = report_changes(
            json.loads(reference.report), json.loads(variant.report))
    for change in CHANGES:
        facts[change] = collections.Counter()
    for index, found in compared.items():
        for side in ("lost", "new"):
            facts[side].update(found["debug"][side])
            for kind, bodies in found["examples"][side].items():
                facts["examples"][side].setdefault(kind, bodies)
        for change in CHANGES:
            facts[change].update(found["debug"][change])
        if found["code"] != "identical":
            facts["sources"][sources[index]] = {
                "index": index, **{key: found[key] for key in ("code", "functions",
                                                               "first_difference") if key in found}}
    return facts


def broken(name, facts, count):
    """What makes the check fail: the precompiled headers may change the code, which the table
    and identity.json tell, but neither the diagnostics nor the report; a build of LLVM, nothing."""
    if facts["code"]["different"] and "headers" not in name:
        yield "%s: %d sources with other code" % (name, facts["code"]["different"])
    if facts["same_diagnostics"] != count:
        yield "%s: %d sources with other diagnostics" % (name, count - facts["same_diagnostics"])
    for key, what in (("same_report", "JSON"), ("same_sarif", "SARIF")):
        if not facts[key]:
            yield "%s: another %s report" % (name, what)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    for name in ("campaign-corpus", "docker-corpus", "plain-corpus", "resource-dir", "llvm-bin",
                 "revision", "out"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--build", action="append", required=True)
    parser.add_argument("--libraries", action="append", default=[])
    parser.add_argument("--jobs", type=int, default=os.cpu_count())
    parser.add_argument("--no-headers", dest="headers", action="store_false")
    parser.add_argument("--drop-in", action="store_true")
    parser.add_argument("arguments", nargs="*", help="after --, the options of the analyzer")
    options = parser.parse_args()
    out = os.path.abspath(options.out)
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(out)
    builds = {name: os.path.abspath(path)
              for name, path in (build.split("=", 1) for build in options.build)}
    sources = [unit["file"] for unit in json.loads(Path(options.campaign_corpus).read_text())]
    done, found, problems, failures = {}, {}, [], []
    with ProcessPoolExecutor(options.jobs) as pool:
        for variant in variants(options, out, builds):
            variant.run(options, out, sources)
            if variant.failure:
                failures.append("%s, %s: %s" % (variant.group, variant.name, variant.failure))
                if options.drop_in:
                    problems.append("%s: does not run" % variant.name)
                continue
            done[variant.group, variant.name] = variant
            for revision in variant.revisions - {options.revision}:
                problems.append("%s was built with coretrace-compiler %s, not %s" % (
                    variant.name, revision, options.revision))
            reference = done[variant.reference]
            differing = [index for index in range(len(sources))
                         if variant.digests[index] != reference.digests[index]]
            compared = dict(zip(differing, pool.map(
                compare, [options.llvm_bin] * len(differing),
                [reference.bitcodes[index] for index in differing],
                [variant.bitcodes[index] for index in differing])))
            facts = facts_of(variant, reference, compared, sources,
                             clang_named(options.llvm_bin, variant.bitcodes[0]))
            found.setdefault(variant.group, {})[variant.name] = facts
            if variant.group in ("campaign", "docker"):
                problems += broken(variant.name, facts, len(sources))
            elif options.drop_in:
                problems += broken("%s, %s" % (variant.group, variant.name), facts, len(sources))
            Path(out, "identity.json").write_text(json.dumps(found, indent=1))
            print("%s, %s: compared" % (variant.group, variant.name), flush=True)
    # The bitcode of the sources that differ in their code, and of the same ones in the reference.
    for (group, name), variant in done.items():
        wanted = {facts["index"] for other in found[group].values()
                  for facts in other["sources"].values()}
        for index, path in enumerate(variant.bitcodes):
            if index not in wanted:
                path.unlink()

    lines = ["%d sources, each configuration against the first of its group; those of the group "
             "libraries against the program linked with these libraries:" % len(sources), "",
             "| group | configuration | same bitcode, byte for byte | same code | other names or "
             "order of uses only | same functions, other order | other code | same debug information | "
             "same Clang diagnostics | same JSON report | same SARIF report | clang that the "
             "bitcode names |", "|" + "---|" * 12]
    for group, configurations in found.items():
        for name, facts in configurations.items():
            report = "yes" if facts["same_report"] else "no: %d alerts gone, %d new" % (
                len(facts["alerts_gone"]), len(facts["new_alerts"]))
            lines.append("| %s |" % " | ".join(map(str, (
                group, name, facts["raw_identical"], facts["code"]["identical"],
                facts["code"]["names"], facts["code"]["order"], facts["code"]["different"],
                facts["same_debug_information"], facts["same_diagnostics"], report,
                "yes" if facts["same_sarif"] else "no", facts["clang"]))))
    lines += ["", "Functions whose code differs, and in how many sources:", ""]
    lines += ["- %s, %s: %s" % (group, name, "; ".join(
        "`%s` %d" % item for item in facts["functions"].most_common(8)) or "none")
        for group, configurations in found.items() for name, facts in configurations.items()]
    lines += ["", "Nodes of debug information that only one side has, over the sources:", ""]
    lines += ["- %s, %s: gone %s; new %s; types with other members %s" % (
        group, name, dict(facts["lost"]) or "none", dict(facts["new"]) or "none",
        dict(facts["members"]) or "none")
        for group, configurations in found.items() for name, facts in configurations.items()]
    if failures:
        lines += ["", "What does not run:", "", *("- " + failure for failure in failures)]
    lines += [""] + ["**%s**" % problem for problem in problems]
    write_table(out, "identity", lines)
    sys.exit(bool(problems))


if __name__ == "__main__":
    main()
