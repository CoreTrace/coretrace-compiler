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
VECTOR = ("/usr/include/c++/13/vector", [
    ("/usr/include/c++/13/bits/stl_vector.h", ["class vector;"]), "class vector_bool;"])
MAP = ("/usr/include/c++/13/map", ["class map;"])
SEARCH = ["/usr/include/c++/13", "/usr/include"]


def reading(name, *items):
    return pch.Reading(preprocessed(name, *items))


def name(path):
    return pch.spelled(path, SEARCH)


class TruePrefixes(unittest.TestCase):
    def test_a_header_without_text_of_its_own_stands_for_what_it_includes(self):
        # Each source begins with its own header, which begins with the same two.
        one = reading("one.cpp", ("one.hpp", [STRING, VECTOR, "struct One;"]), "int one;")
        two = reading("two.cpp", ("two.hpp", [STRING, VECTOR, "struct Two;"]), "int two;")
        groups = pch.prefix_groups({"one.cpp": one, "two.cpp": two}, name)
        self.assertEqual([(group.sources, group.headers) for group in groups],
                         [(["one.cpp", "two.cpp"], [STRING[0], VECTOR[0]])])

    def test_the_same_headers_in_another_order_are_no_true_prefix(self):
        one = reading("one.cpp", STRING, VECTOR, "int one;")
        two = reading("two.cpp", VECTOR, STRING, "int two;")
        self.assertEqual(pch.prefix_groups({"one.cpp": one, "two.cpp": two}, name), [])

    def test_a_header_whose_text_depends_on_a_macro_is_no_true_prefix(self):
        one = reading("one.cpp", ("/usr/include/c.h", ["int f();"]), "int one;")
        two = reading("two.cpp", ("/usr/include/c.h", ["int f(int);"]), "int two;")
        self.assertEqual(pch.prefix_groups({"one.cpp": one, "two.cpp": two}, name), [])

    def test_a_prefix_does_not_end_after_an_internal_header(self):
        # The same first half of vector, whose second half depends on a macro.
        first = VECTOR[1][0]
        one = reading("one.cpp", (VECTOR[0], [first, "class vector_bool;"]), "int one;")
        two = reading("two.cpp", (VECTOR[0], [first, "class other;"]), "int two;")
        self.assertEqual(pch.prefix_groups({"one.cpp": one, "two.cpp": two}, name), [])

    def test_a_source_counts_once_for_a_prefix_however_many_headers_end_there(self):
        # Three headers end after small, which its 30 letters must not make three times worthier
        # than the 50 letters of both.
        small, large = ("/usr/include/small.h", ["s" * 30]), ("/usr/include/large.h", ["l" * 20])
        readings = {source: reading(source, ("a.hpp", [("b.hpp", [small])]), large, source)
                    for source in ("one.cpp", "two.cpp")}
        self.assertEqual([group.headers for group in pch.prefix_groups(readings, name)],
                         [[small[0], large[0]]])

    def test_a_prefix_ends_before_a_header_of_the_project(self):
        # Its warnings would come once, with the precompiled header, and no longer from each source.
        shared = ("shared.hpp", ["struct Shared;"])
        readings = {source: reading(source, STRING, shared, source)
                    for source in ("one.cpp", "two.cpp")}
        self.assertEqual([group.headers for group in pch.prefix_groups(readings, name)],
                         [[STRING[0]]])

    def test_a_prefix_ends_before_the_text_of_the_source(self):
        one = reading("one.cpp", STRING, "int a;", VECTOR)
        two = reading("two.cpp", STRING, "int a;", VECTOR)
        groups = pch.prefix_groups({"one.cpp": one, "two.cpp": two}, name)
        self.assertEqual([group.headers for group in groups], [[STRING[0]]])


class StrictGroups(unittest.TestCase):
    def test_a_group_has_the_system_headers_that_all_its_sources_read(self):
        shared = ("shared.hpp", ["struct Shared;"])
        readings = {"one.cpp": reading("one.cpp", shared, STRING, VECTOR, "int one;"),
                    "two.cpp": reading("two.cpp", MAP, VECTOR, shared, STRING, "int two;")}
        groups = pch.strict_groups(readings, name)
        self.assertEqual([group.sources for group in groups], [["one.cpp", "two.cpp"]])
        # Neither map, which one source does not read, nor the project's header, nor the
        # library's internal header, which its own headers bring.
        self.assertEqual(sorted(groups[0].headers), [STRING[0], VECTOR[0]])

    def test_sources_that_share_nothing_stay_alone(self):
        readings = {"one.cpp": reading("one.cpp", STRING, "int one;"),
                    "two.cpp": reading("two.cpp", MAP, "int two;")}
        self.assertEqual(pch.strict_groups(readings, name), [])


class CommonGroup(unittest.TestCase):
    def test_it_has_the_system_headers_that_half_of_the_sources_read(self):
        readings = {"one.cpp": reading("one.cpp", STRING, VECTOR, "int one;"),
                    "two.cpp": reading("two.cpp", STRING, "int two;"),
                    "three.cpp": reading("three.cpp", MAP, "int three;")}
        groups = pch.common_group(readings, name)
        self.assertEqual([(group.sources, group.headers) for group in groups],
                         [(["one.cpp", "three.cpp", "two.cpp"], [STRING[0]])])


class Spelling(unittest.TestCase):
    def test_a_header_is_named_as_a_source_names_it(self):
        self.assertEqual(pch.spelled("/usr/include/c++/13/string", SEARCH), "string")
        self.assertEqual(pch.spelled("/usr/include/sys/types.h", SEARCH), "sys/types.h")
        self.assertIsNone(pch.spelled("/home/project/a.hpp", SEARCH))
        # A directory inside another one, whatever their order.
        self.assertEqual(pch.spelled("/usr/include/x86_64-linux-gnu/sys/types.h",
                                     ["/usr/include", "/usr/include/x86_64-linux-gnu"]),
                         "sys/types.h")

    def test_the_internal_headers_of_a_library_are_not_named(self):
        for name in ("bits/stl_vector.h", "x86_64-linux-gnu/bits/types.h", "ext/concurrence.h",
                     "__stddef_size_t.h", "llvm/IR/Instruction.def", "bits/vector.tcc"):
            self.assertTrue(pch.internal(name), name)
        for name in ("vector", "stdint.h", "sys/types.h", "llvm/IR/Module.h", "llvm-c/Types.h"):
            self.assertFalse(pch.internal(name), name)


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
