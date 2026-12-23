#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Tests pch.py on small preprocessed texts: python3 scripts/bench/test_pch.py"""

import unittest

import pch


def preprocessed(name, *items):
    """What clang -E writes of a source. An item is a line of text, or an included file: its name
    and its own items, or None for the items when it comes from the system."""
    out = ['# 1 "%s"' % name, '# 1 "<built-in>" 1', '# 1 "<built-in>" 3', '# 1 "%s" 2' % name]

    def write(file, contents, flags):
        line = 1
        for item in contents:
            if isinstance(item, str):
                out.append(item)
            else:
                included, inner = item
                system = " 3" if included.startswith("/usr/") else flags
                out.append('# 1 "%s" 1%s' % (included, system))
                write(included, inner, system)
                out.append('# %d "%s" 2%s' % (line + 1, file, flags))
            line += 1

    write(name, items, "")
    return out


STRING = ("/usr/include/c++/13/string", ["class string;"])
MAP = ("/usr/include/c++/13/map", ["class map;"])


class Texts(unittest.TestCase):
    """What a precompiled header changes in the text a source gives the parser."""

    def compare(self, alone, after):
        return pch.compare_texts(preprocessed("a.cpp", *alone), preprocessed("a.cpp", *after))

    def test_the_same_text_in_the_same_order(self):
        own = ("a.hpp", [STRING, "struct A;"])
        self.assertEqual(self.compare([own], [STRING, ("a.hpp", ["struct A;"])]),
                         {"kind": "same text, same order", "moved": 0, "added": 0, "removed": 0})

    def test_the_same_text_in_another_order(self):
        self.assertEqual(self.compare([STRING, MAP, "int a;"], [MAP, STRING, "int a;"]),
                         {"kind": "same text, other order", "moved": 0, "added": 0, "removed": 0})

    def test_a_declaration_that_another_header_gives_is_moved_not_changed(self):
        # As glibc does with pid_t: the first of its headers that needs it declares it.
        alone = [("/usr/include/sched.h", ["typedef int pid_t;"]), ("/usr/include/types.h", [])]
        after = [("/usr/include/types.h", ["typedef int pid_t;"]), ("/usr/include/sched.h", [])]
        self.assertEqual(self.compare(alone, after),
                         {"kind": "same text, other order", "moved": 1, "added": 0, "removed": 0})

    def test_text_the_source_does_not_read_alone(self):
        self.assertEqual(self.compare([STRING], [STRING, MAP]),
                         {"kind": "text added", "moved": 0, "added": 1, "removed": 0})

    def test_text_that_changes(self):
        self.assertEqual(self.compare(["int f();"], ["long f();"]),
                         {"kind": "text changed", "moved": 0, "added": 1, "removed": 1})


class DirectInclusions(unittest.TestCase):
    def test_those_in_comments_do_not_count(self):
        text = '// #include <a>\n/* #include <b>\n */\n#include "own.hpp"\n#  include <c>\nint x;\n'
        self.assertEqual(pch.direct_inclusions(text), ['"own.hpp"', "<c>"])


if __name__ == "__main__":
    unittest.main()
