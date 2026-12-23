#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Precompiled headers that the sources of a corpus can share, for the campaign b7a.

Clang reads a precompiled header before the source, so what it holds comes first, whatever the
source includes first. Groups of sources, from the text clang -E gives of each: those whose text
begins the same (true prefixes), and those that all read the same system headers, in any order.
"""

import collections
import hashlib
import os
import re

MARK = re.compile(r'^# (\d+) "((?:[^"\\]|\\.)*)"((?: \d)*)$')
INCLUSION = re.compile(r'^\s*#\s*include\s*(<[^>]+>|"[^"]+")')
# Headers a library keeps for its own ones, and files that are no header.
INTERNAL = re.compile(r"(^|/)(asm|asm-generic|backward|bits|debug|ext|gnu|linux|pstl)/"
                      r"|(^|/)__|\.(def|inc|tcc)$")

Group = collections.namedtuple("Group", "sources headers")


# ---- What the parser reads ------------------------------------------------------------------

def events(preprocessed):
    """What clang -E writes, in order: ("enter", file, from the system), ("leave", file) and
    ("text", file, line of text)."""
    stack = []
    for raw in preprocessed:
        mark = MARK.match(raw)
        if mark:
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
        elif raw.strip():
            yield "text", os.path.normpath(stack[-1]), raw.strip()


class Reading:
    """What the parser reads of one source: the text of each file, who includes whom, and the
    places where a true prefix may end, which are those where no file is left half read."""

    def __init__(self, preprocessed):
        self.sizes = collections.Counter()
        self.texts = {}
        self.includer = {}
        self.system = set()
        self.stops = []
        digest, total, texts = hashlib.sha256(), 0, {}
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
                line = "%s:%s\n" % (name, rest[0])
                digest.update(line.encode())
                texts.setdefault(name, hashlib.sha256()).update(line.encode())
                self.sizes[name] += len(rest[0])
                total += len(rest[0])
        self.texts = {name: text.hexdigest() for name, text in texts.items()}


def compare_texts(alone, after):
    """How the text of a source changes behind a precompiled header, from both preprocessed."""
    before, later = ([(name, rest[0]) for kind, name, *rest in events(preprocessed)
                      if kind == "text"] for preprocessed in (alone, after))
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
    stops = {}
    for source, reading in readings.items():
        # Where several headers end without text between them, there is one place, not several.
        for headers, size, digest in {stop[2]: stop for stop in reading.stops}.values():
            system = [name(header) for header in headers if header in reading.system]
            if size >= smallest and all(short and not internal(short) for short in system):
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
