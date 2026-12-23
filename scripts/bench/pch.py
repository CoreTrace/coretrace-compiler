#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""What precompiled headers that several sources share can hold, for the campaign b7a: what the
parser reads of a source, from clang -E, and how a precompiled header changes it.
"""

import collections
import hashlib
import os
import re

MARK = re.compile(r'^# (\d+) "((?:[^"\\]|\\.)*)"((?: \d)*)$')
INCLUSION = re.compile(r'^\s*#\s*include\s*(<[^>]+>|"[^"]+")')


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
