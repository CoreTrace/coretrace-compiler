#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Precompiled headers that the sources of a corpus can share, for the campaign b7a.

  pch.py plan   --corpus FILE --clang COMMAND --out DIR [--jobs N] [--kinds KIND[,KIND...]]
  pch.py verify --corpus FILE --clang COMMAND --out DIR

Clang reads a precompiled header before the source, so what it holds comes first, whatever the
source includes first. plan preprocesses every source and makes three kinds of headers, by what
they change in the text the parser reads:

  prefix  a true prefix: all that several sources read first, the headers they include in turn
          included, is the same text in the same order. The precompiled header changes nothing in
          what the parser reads. It ends before the first header of the project, whose warnings
          would come once, with the precompiled header, and no longer from each source
  strict  the system headers that all the sources of a group read anyway: the same text, in
          another order. C++ gives no guarantee about the order, save for the standard library's
          headers: what comes out has to be compared
  common  the system headers that half of the sources read: some sources read text they do not
          ask for, which can hide a missing #include. For exploration only

Sources share a precompiled header only if they have the same arguments. Each kind is checked by
preprocessing the source again behind its header: a source whose text would not be as said above
gets no precompiled header. DIR/<kind>.json is the plan that compile_bench takes with --pch;
<kind>-instantiated.json is the same with the templates of the headers instantiated in the
precompiled header (-fpch-instantiate-templates). For a program that reads a compile database,
DIR/<plan>-commands.json is the corpus where each source takes its header, which compile_bench
headers makes in DIR/<plan>. DIR/study.json has what was found: how many sources share their first
inclusions, as written and as the parser reads them, the headers whose text depends on what comes
before them, and the time the plan took.

verify tells, without reading the sources again, whether a plan kept from a former run still holds:
the commands, the version of Clang and the contents of every file read are the same, and no header
of the same name has appeared earlier in the search path. Clang alone would not see all of these
(pch_check.py traps). It fails, and names what changed, when the plan has to be made again.
"""

import argparse
import collections
import concurrent.futures
import hashlib
import itertools
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time

MARK = re.compile(r'^# (\d+) "((?:[^"\\]|\\.)*)"((?: \d)*)$')
INCLUSION = re.compile(r'^\s*#\s*include\s*(<[^>]+>|"[^"]+")')
# Headers a library keeps for its own ones, and files that are no header.
INTERNAL = re.compile(r"(^|/)(asm|asm-generic|backward|bits|debug|ext|gnu|linux|pstl)/"
                      r"|(^|/)__|\.(def|inc|tcc)$")
# Below this many bytes of text, a precompiled header costs as much to load as to read.
SMALLEST = 200000
KINDS = ["prefix", "strict", "common"]

Group = collections.namedtuple("Group", "sources headers")


# ---- What the parser reads ------------------------------------------------------------------

def events(preprocessed):
    """What clang -E writes, in order: ("enter", file, from the system), ("leave", file) and
    ("text", file, lines of text)."""
    stack = []
    marks = [(at, mark) for at, raw in enumerate(preprocessed)
             if raw.startswith("# ") and (mark := MARK.match(raw))]
    ends = [at for at, _ in marks[1:]] + [len(preprocessed)]
    for (at, mark), following in zip(marks, ends):
        name, flags = mark[2], mark[3].split()
        if not stack:
            stack.append(name)
        elif "1" in flags:
            stack.append(name)
            if not name.startswith("<"):
                yield "enter", os.path.normpath(name), "3" in flags
        elif "2" in flags:
            left = stack.pop()
            if not left.startswith("<"):
                yield "leave", os.path.normpath(left)
        lines = list(filter(None, map(str.strip, preprocessed[at + 1:following])))
        if lines:
            yield "text", os.path.normpath(stack[-1]), lines


class Reading:
    """What the parser reads of one source: the text of each file, who includes whom, and the
    places where a true prefix may end, which are those where no file is left half read."""

    def __init__(self, preprocessed):
        self.sizes = collections.Counter()
        self.texts = {}
        self.includer = {}
        self.system = set()
        self.stops = []
        digest, total, texts, last = hashlib.sha256(), 0, {}, None
        # The source, then the files open in it: the name, whether it gave text itself, and the
        # headers that stand for what was read in it so far.
        files = [[None, False, []]]
        for kind, name, *rest in events(preprocessed):
            if kind == "enter":
                self.includer.setdefault(name, files[-1][0])
                if rest[0]:
                    self.system.add(name)
                files.append([name, False, []])
            elif kind == "leave":
                _, gave_text, inside = files.pop()
                files[-1][2] += [name] if gave_text else inside
                if not any(file[1] for file in files):
                    self.stops.append(([header for file in files for header in file[2]], total,
                                       digest.hexdigest()))
            else:
                files[-1][1] = True
                text = ("\n".join(rest[0]) + "\n").encode()
                if name != last:
                    digest.update(b"\0%s\0" % name.encode())
                    last = name
                digest.update(text)
                texts.setdefault(name, hashlib.sha256()).update(text)
                size = sum(map(len, rest[0]))
                self.sizes[name] += size
                total += size
        self.texts = {name: text.hexdigest() for name, text in texts.items()}


def compare_texts(alone, after):
    """How the text of a source changes behind a precompiled header, from both preprocessed."""
    before, later = ([pair for kind, name, *rest in events(preprocessed) if kind == "text"
                      for pair in zip(itertools.repeat(name), rest[0])]
                     for preprocessed in (alone, after))
    texts = [collections.Counter(text for _, text in lines) for lines in (before, later)]
    removed = sum((texts[0] - texts[1]).values())
    added = sum((texts[1] - texts[0]).values())
    # The same line, in another file.
    moved = sum((collections.Counter(before) - collections.Counter(later)).values()) - removed
    if before == later:
        kind = "same text, same order"
    elif removed:
        kind = "text changed"
    elif added:
        kind = "text added"
    else:
        kind = "same text, other order"
    return {"kind": kind, "moved": moved, "added": added, "removed": removed}


def direct_inclusions(text):
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    matches = (INCLUSION.match(line) for line in text.splitlines())
    return [match[1] for match in matches if match]


# ---- Names ----------------------------------------------------------------------------------

def spelled(path, search):
    """The shortest name between angle brackets that brings this header, None if none does."""
    names = [path[len(directory) + 1:] for directory in search if path.startswith(directory + "/")]
    return min(names, key=len, default=None)


def internal(name):
    return bool(INTERNAL.search(name))


# ---- Groups ---------------------------------------------------------------------------------

def prefix_groups(readings, name, smallest=1):
    """name gives how a system header is named, and None for one of the project."""
    stops = {}
    for source, reading in readings.items():
        # Where several headers end without text between them, there is one place, not several.
        for headers, size, digest in {stop[2]: stop for stop in reading.stops}.values():
            names = [name(header) for header in headers]
            if size >= smallest and all(short and not internal(short) for short in names):
                stops.setdefault(digest, Group([], headers)).sources.append(source)
    size_of = {digest: size for reading in readings.values() for _, size, digest in reading.stops}
    chosen = {}

    def gain(digest):
        """The text not read again, less the one reading that makes the header."""
        return sum(max(0, size_of[digest] - size_of.get(chosen.get(source), 0))
                   for source in stops[digest].sources) - size_of[digest]

    while stops:
        best = max(sorted(stops), key=gain)
        if gain(best) <= 0:
            break
        for source in stops[best].sources:
            if size_of[best] > size_of.get(chosen.get(source), 0):
                chosen[source] = best
    groups = [Group(sorted(source for source in chosen if chosen[source] == digest),
                    stops[digest].headers) for digest in sorted(set(chosen.values()))]
    return sorted((group for group in groups if len(group.sources) > 1),
                  key=lambda group: (-len(group.sources), group.sources))


def entry_points(sources, readings, headers, name):
    """Of these headers, those a source reaches from outside of them, in the order the sources
    read them: they bring the others."""
    found = {header for source in sources
             for header, includer in readings[source].includer.items()
             if header in headers and includer not in headers and not internal(name(header))}
    ranks = {header: [] for header in found}
    for source in sources:
        for rank, header in enumerate(readings[source].includer):
            if header in found:
                ranks[header].append(rank)
    return sorted(found, key=lambda header: (sorted(ranks[header])[len(ranks[header]) // 2],
                                             header))


def strict_groups(readings, name):
    texts = {source: {header: size for header, size in reading.sizes.items()
                      if name(header) is not None} for source, reading in readings.items()}
    known = {}

    def shared(sources):
        return set.intersection(*(set(texts[source]) for source in sources))

    def saved(sources):
        """The text not read again, less the one reading that makes the header."""
        if sources not in known:
            headers = shared(sources)
            read = sum(texts[source][header] for source in sources for header in headers)
            known[sources] = read * (1 - 1 / len(sources))
        return known[sources]

    groups = [(source,) for source in sorted(readings)]
    while len(groups) > 1:
        gain, one, other = max(
            (saved(tuple(sorted(a + b))) - saved(a) - saved(b), a, b)
            for i, a in enumerate(groups) for b in groups[:i])
        if gain <= 0:
            break
        groups = [group for group in groups if group not in (one, other)]
        groups.append(tuple(sorted(one + other)))
    found = [Group(list(group), entry_points(group, readings, shared(group), name))
             for group in groups if len(group) > 1]
    return sorted((group for group in found if group.headers),
                  key=lambda group: (-len(group.sources), group.sources))


def common_group(readings, name):
    readers = collections.Counter(header for reading in readings.values()
                                  for header in reading.sizes if name(header) is not None)
    headers = {header for header, count in readers.items() if 2 * count >= len(readings)}
    sources = sorted(readings)
    points = entry_points(sources, readings, headers, name)
    return [Group(sources, points)] if len(sources) > 1 and points else []


# ---- plan -----------------------------------------------------------------------------------

def preprocess(clang, unit, *more):
    arguments = [argument for argument in unit["arguments"] if argument != "-c"]
    ran = subprocess.run([*shlex.split(clang), *arguments, *more, "-E", unit["file"]],
                         cwd=unit["directory"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, errors="replace")
    if ran.returncode != 0:
        raise SystemExit("cannot preprocess %s:\n%s" % (unit["file"], ran.stderr[-2000:]))
    return ran.stdout.splitlines()


def read_source(clang, unit, kept):
    text = preprocess(clang, unit)
    with open(kept, "w") as out:
        out.write("\n".join(text))
    return Reading(text)


def check_source(clang, unit, kept, header):
    with open(kept) as text:
        alone = text.read().split("\n")
    return compare_texts(alone, preprocess(clang, unit, "-include", header))


def header_language(source):
    return "c-header" if source.endswith(".c") else "c++-header"


def search_directories(clang, unit):
    """Where the angle brackets of this unit look, in order."""
    arguments = [argument for argument in unit["arguments"] if argument != "-c"]
    ran = subprocess.run([*shlex.split(clang), *arguments, "-E", "-v", "-x",
                          header_language(unit["file"]), os.devnull], cwd=unit["directory"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, check=True)
    listed = ran.stderr.split("#include <...> search starts here:\n")[1]
    return [os.path.normpath(line.strip()) for line in
            listed.split("End of search list.")[0].splitlines()]


def share_first(units, count):
    """How many sources begin with the same inclusions, as written, as another one."""
    first = collections.Counter()
    for unit in units:
        with open(unit["file"], errors="replace") as source:
            written = direct_inclusions(source.read())[:count]
        if len(written) == count:
            first[(tuple(unit["arguments"]), tuple(written))] += 1
    return sum(sources for sources in first.values() if sources > 1)


def read_corpus(path):
    with open(path) as corpus:
        return {unit["file"]: unit for unit in json.load(corpus)}


def plan_command(options):
    started = time.monotonic()
    units = read_corpus(options.corpus)
    os.makedirs(options.out, exist_ok=True)
    pool = concurrent.futures.ProcessPoolExecutor(options.jobs)
    kept = tempfile.TemporaryDirectory()
    texts = {file: os.path.join(kept.name, "%d.i" % index) for index, file in enumerate(units)}
    readings = dict(zip(units, pool.map(read_source, [options.clang] * len(units),
                                        units.values(), texts.values())))
    read_seconds = time.monotonic() - started
    families = {}
    for file, unit in units.items():
        families.setdefault((unit["directory"], *unit["arguments"]), []).append(file)

    kinds = options.kinds.split(",")
    finders = {"prefix": lambda members, name: prefix_groups(members, name, SMALLEST),
               "strict": strict_groups, "common": common_group}
    groups = {kind: [] for kind in kinds}
    searched = []
    for files in families.values():
        members = {file: readings[file] for file in files}
        search = search_directories(options.clang, units[files[0]])
        searched.append((search, sorted({header for file in files
                                         for header in readings[file].includer})))

        def name(header, search=search, members=members):
            system = any(header in reading.system for reading in members.values())
            return spelled(header, search) if system else None

        for kind in kinds:
            groups[kind] += [(group, name) for group in finders[kind](members, name)]
    planned_seconds = time.monotonic() - started

    total = sum(sum(reading.sizes.values()) for reading in readings.values())
    study = {"sources": len(units), "text_bytes": total,
             "command_lines": sorted(map(len, families.values()), reverse=True),
             "sources_sharing_their_first_inclusions_as_written":
                 {count: share_first(units.values(), count) for count in (1, 2, 3)},
             "preprocessing_seconds": read_seconds, "planning_seconds": planned_seconds,
             "headers_whose_text_varies": varying_headers(readings), "kinds": {}}
    accepted = {"prefix": {"same text, same order"},
                "strict": {"same text, same order", "same text, other order"},
                "common": {"same text, same order", "same text, other order", "text added"}}
    for kind in kinds:
        plan = {"headers": [], "sources": {}}
        facts = {"headers": [], "texts": collections.Counter(), "alone": {}}
        for index, (group, name) in enumerate(groups[kind]):
            header = os.path.join(os.path.abspath(options.out), "%s-%d.hpp" % (kind, index))
            with open(header, "w") as out:
                out.writelines("#include <%s>\n" % name(path) for path in group.headers)
            checks = dict(zip(group.sources, pool.map(
                check_source, [options.clang] * len(group.sources),
                [units[source] for source in group.sources],
                [texts[source] for source in group.sources], [header] * len(group.sources))))
            first = units[group.sources[0]]
            plan["headers"].append({
                "directory": first["directory"], "file": header,
                "arguments": [argument for argument in first["arguments"] if argument != "-c"] +
                             ["-x", header_language(first["file"])]})
            for source, check in checks.items():
                facts["texts"][check["kind"]] += 1
                if check["kind"] in accepted[kind]:
                    plan["sources"][source] = index
                else:
                    facts["alone"][source] = check
            facts["headers"].append({
                "file": header, "sources": group.sources, "includes": group.headers,
                "lines_moved": sum(check["moved"] for check in checks.values()),
                "lines_added": sum(check["added"] for check in checks.values())})
        study["kinds"][kind] = facts
        for suffix, more in (("", []), ("-instantiated", ["-fpch-instantiate-templates"])):
            headers = [dict(header, arguments=header["arguments"] + more)
                       for header in plan["headers"]]
            with open(os.path.join(options.out, kind + suffix + ".json"), "w") as out:
                json.dump({"headers": headers, "sources": plan["sources"]}, out, indent=1)
            write_commands(units, plan["sources"], os.path.join(options.out, kind + suffix))
        print("%-6s %d precompiled headers for %d sources: %s%s" % (
            kind, len(plan["headers"]), len(plan["sources"]),
            ", ".join("%d with %s" % (count, text) for text, count in facts["texts"].items()),
            "; left alone: %s" % ", ".join(facts["alone"]) if facts["alone"] else ""))
    study["checking_seconds"] = time.monotonic() - started - planned_seconds
    with open(os.path.join(options.out, "inputs.json"), "w") as out:
        json.dump(inputs(options, units, searched), out)
    with open(os.path.join(options.out, "study.json"), "w") as out:
        json.dump(study, out, indent=1)
    print("%d sources, %.0f MB of text; command lines %s; sharing their first 1, 2 and 3 "
          "inclusions as written: %s; preprocessed in %.1f s, planned in %.1f s, checked in %.1f s" % (
              len(units), total / 1e6, study["command_lines"],
              list(study["sources_sharing_their_first_inclusions_as_written"].values()),
              read_seconds, planned_seconds, study["checking_seconds"]))
    if groups.get("prefix") and set(study["kinds"]["prefix"]["texts"]) != {"same text, same order"}:
        sys.exit("a true prefix changes the text of a source")


def write_commands(units, sources, plan):
    """The compile database where each source takes its precompiled header."""
    os.makedirs(plan, exist_ok=True)
    commands = []
    for file, unit in units.items():
        header = ["-include-pch", os.path.join(os.path.abspath(plan), "header-%d.pch" %
                                               sources[file])] if file in sources else []
        commands.append(dict(unit, arguments=unit["arguments"] + header))
    with open(plan + "-commands.json", "w") as out:
        json.dump(commands, out, indent=1)


# ---- verify ---------------------------------------------------------------------------------

def shadows(search, headers):
    """Where a header of the same name is, or would be, found before one of these."""
    # ponytail: not the directory of the including file, which quotes search first.
    found = set()
    for header in headers:
        for place, directory in enumerate(search):
            if header.startswith(directory + "/"):
                found.update(os.path.join(earlier, header[len(directory) + 1:])
                             for earlier in search[:place])
    return {path for path in found if os.path.exists(path)}


def digest_of(path):
    try:
        with open(path, "rb") as file:
            return hashlib.sha256(file.read()).hexdigest()
    except OSError:
        return None


def clang_version(clang):
    return subprocess.run([*shlex.split(clang), "--version"], stdout=subprocess.PIPE, text=True,
                          check=True).stdout


def inputs(options, units, searched):
    """What a plan was made from. searched: the search path of sources and what they read."""
    return {"corpus": digest_of(options.corpus), "clang": clang_version(options.clang),
            "files": {path: digest_of(path) for path in sorted(
                set(units).union(*(headers for _, headers in searched)))},
            "searched": [{"search": search, "headers": headers,
                          "shadows": sorted(shadows(search, headers))}
                         for search, headers in searched]}


def changes_since(made, options):
    if digest_of(options.corpus) != made["corpus"]:
        yield "other commands"
    if clang_version(options.clang) != made["clang"]:
        yield "another clang"
    for path, digest in made["files"].items():
        if digest_of(path) != digest:
            yield path + " changed"
    for searched in made["searched"]:
        for path in sorted(shadows(searched["search"], searched["headers"]) -
                           set(searched["shadows"])):
            yield path + " appeared"


def verify_command(options):
    with open(os.path.join(options.out, "inputs.json")) as kept:
        made = json.load(kept)
    changes = list(changes_since(made, options))
    print("\n".join(changes or ["the plan holds: %d files are the same" % len(made["files"])]))
    sys.exit(bool(changes))


# ---- study ----------------------------------------------------------------------------------

def varying_headers(readings):
    """The headers of several sources whose text is not the same in all of them."""
    texts = {}
    for reading in readings.values():
        for header, text in reading.texts.items():
            texts.setdefault(header, collections.Counter())[text] += 1
    shared = {header: found for header, found in texts.items() if sum(found.values()) > 1}
    return {"shared_headers": len(shared),
            "varying": {header: sorted(found.values(), reverse=True)
                        for header, found in shared.items() if len(found) > 1}}


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    plan, verify = commands.add_parser("plan"), commands.add_parser("verify")
    for command in (plan, verify):
        command.add_argument("--corpus", required=True)
        command.add_argument("--clang", required=True, help="the program, options of its own after")
        command.add_argument("--out", required=True)
    plan.add_argument("--jobs", type=int, default=os.cpu_count())
    plan.add_argument("--kinds", default=",".join(KINDS))
    options = parser.parse_args()
    {"plan": plan_command, "verify": verify_command}[options.command](options)


if __name__ == "__main__":
    main()
