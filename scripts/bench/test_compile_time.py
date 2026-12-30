#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Tests of compile_time.py: python3 scripts/bench/test_compile_time.py"""

import hashlib
import tempfile
import unittest
from pathlib import Path

import compile_time


class TemporaryDirectory(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()


class Download(TemporaryDirectory):
    def setUp(self):
        super().setUp()
        self.source = self.root / "source.zip"
        self.source.write_bytes(b"an archive")
        self.digest = hashlib.sha256(b"an archive").hexdigest()

    def test_keeps_a_file_that_has_the_expected_digest(self):
        path = self.root / "copy.zip"
        compile_time.download(self.source.as_uri(), self.digest, path)
        self.assertEqual(path.read_bytes(), b"an archive")

    def test_refuses_another_file_and_names_it(self):
        with self.assertRaisesRegex(SystemExit, "source.zip.*" + self.digest):
            compile_time.download(self.source.as_uri(), "0" * 64, self.root / "copy.zip")


if __name__ == "__main__":
    unittest.main()
