#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Tests ir_compare.py on small texts of LLVM IR: python3 scripts/bench/test_ir_compare.py"""

import unittest

import ir_compare

NODES = """!llvm.dbg.cu = !{!0}
!0 = distinct !DICompileUnit(language: DW_LANG_C_plus_plus_14, file: !1, imports: !4)
!1 = !DIFile(filename: "a.cpp", directory: "/src")
!2 = !DINamespace(name: "std", scope: null)
!3 = !DIImportedEntity(tag: DW_TAG_imported_declaration, scope: !2, entity: !5, file: !1, line: 9)
!4 = !{!3}
!5 = !DIDerivedType(tag: DW_TAG_typedef, name: "size_t", file: !1, line: 3, baseType: !6)
!6 = !DIBasicType(name: "long", size: 64, encoding: DW_ATE_signed)
!7 = distinct !DICompositeType(tag: DW_TAG_structure_type, name: "S", file: !1, line: 5, \
size: 64, elements: !8, identifier: "_ZTS1S")
!8 = !{!9, !10}
!9 = !DIDerivedType(tag: DW_TAG_member, name: "a", scope: !7, file: !1, line: 6, baseType: !6)
!10 = !DIDerivedType(tag: DW_TAG_member, name: "b", scope: !7, file: !1, line: 7, baseType: !6)
!11 = !DILocation(line: 4, column: 2, scope: !12)
!12 = distinct !DISubprogram(name: "f", linkageName: "_Z1fv", scope: !1, file: !1, line: 4)
!13 = !DILocalVariable(name: "s", scope: !12, file: !1, line: 4, type: !7)
"""


def renumbered(text):
    """The same nodes under other numbers."""
    return ir_compare.REFERENCE.sub(lambda match: "!%d" % (int(match[1]) + 100), text)


class DebugInformation(unittest.TestCase):
    def changes(self, after):
        return ir_compare.debug_changes(NODES, after)

    def test_the_numbers_of_the_nodes_do_not_count(self):
        self.assertEqual(self.changes(renumbered(NODES)), {
            "lost": {}, "new": {}, "incomplete": [], "completed": [], "members": []})

    def test_a_using_declaration_that_is_gone(self):
        after = NODES.replace("!4 = !{!3}", "!4 = !{}")
        after = "\n".join(line for line in after.splitlines() if "DIImportedEntity" not in line)
        changes = self.changes(after)
        self.assertEqual(changes["lost"]["DIImportedEntity"], 1)
        self.assertEqual(changes["incomplete"], [])

    def test_a_type_that_loses_its_definition(self):
        after = NODES.replace("size: 64, elements: !8, identifier",
                              "flags: DIFlagFwdDecl, identifier")
        self.assertEqual(self.changes(after)["incomplete"], ["_ZTS1S"])
        self.assertEqual(ir_compare.debug_changes(after, NODES)["completed"], ["_ZTS1S"])

    def test_the_order_of_the_members_is_no_change_of_members(self):
        changes = self.changes(NODES.replace("!8 = !{!9, !10}", "!8 = !{!10, !9}"))
        self.assertEqual(changes["members"], [])
        self.assertEqual(changes["lost"], {"DICompositeType": 1})

    def test_a_member_that_is_gone(self):
        self.assertEqual(self.changes(NODES.replace("!8 = !{!9, !10}", "!8 = !{!9}"))["members"],
                         ["_ZTS1S"])

    def test_a_location_that_changes(self):
        changes = self.changes(NODES.replace("line: 4, column: 2", "line: 4, column: 3"))
        self.assertEqual((changes["lost"], changes["new"]), ({"DILocation": 1}, {"DILocation": 1}))


class Texts(unittest.TestCase):
    def test_the_version_of_clang_does_not_count(self):
        ubuntu = '!0 = !{!"Ubuntu clang version 20.1.8 (++2025+87f0-1~exp1)"}\n' \
                 '!1 = !DICompileUnit(producer: "Ubuntu clang version 20.1.8 (++2025)", a: 1)\n'
        fedora = '!0 = !{!"clang version 20.1.8 (Fedora 20.1.8-2.fc43)"}\n' \
                 '!1 = !DICompileUnit(producer: "clang version 20.1.8 (Fedora)", a: 1)\n'
        self.assertEqual(ir_compare.without_version(ubuntu), ir_compare.without_version(fedora))
        self.assertNotEqual(ir_compare.without_version(ubuntu),
                            ir_compare.without_version(fedora.replace("a: 1", "a: 2")))

    def test_the_first_line_that_differs(self):
        self.assertEqual(ir_compare.first_difference("a\nb\nc", "a\nx\nc"), ["b", "x"])
        self.assertEqual(ir_compare.first_difference("a", "a\nb"), ["", "b"])
        self.assertIsNone(ir_compare.first_difference("a\nb", "a\nb"))

    def test_the_arguments_that_differ(self):
        self.assertEqual(ir_compare.argument_changes(["-a", "-b", "-b"], ["-b", "-c"]),
                         {"gone": ["-a", "-b"], "new": ["-c"]})


if __name__ == "__main__":
    unittest.main()
