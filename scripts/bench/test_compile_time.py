#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Tests of compile_time.py: python3 scripts/bench/test_compile_time.py"""

import hashlib
import io
import json
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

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


def lua_archive(url, digest, path):
    """Stands for the download of Lua: two sources, out of order, and what is no source."""
    with tarfile.open(path, "w:gz") as archive:
        for name in ("src/lvm.c", "src/lapi.c", "src/lapi.h", "doc/lua.c"):
            archive.addfile(tarfile.TarInfo("lua-5.4.6/" + name), io.BytesIO())


def sqlite_archive(url, digest, path):
    with zipfile.ZipFile(path, "w") as archive:
        for name in ("shell.c", "sqlite3.c", "sqlite3.h"):
            archive.writestr("sqlite-amalgamation-3470200/" + name, "")


class Corpora(TemporaryDirectory):
    def names(self, corpus):
        return [Path(unit["file"]).name for unit in corpus["units"]]

    @mock.patch.object(compile_time, "download", side_effect=lua_archive)
    def test_lua_is_its_sources_in_order_with_the_options_of_its_makefile(self, download):
        corpus = compile_time.fetch_lua(self.root)
        self.assertEqual(self.names(corpus), ["lapi.c", "lvm.c"])
        for unit in corpus["units"]:
            self.assertTrue(Path(unit["file"]).is_file())
            self.assertEqual(unit["arguments"], ["-std=gnu99", "-O2", "-Wall", "-Wextra",
                                                 "-DLUA_COMPAT_5_3", "-DLUA_USE_LINUX"])
        url, digest, _ = download.call_args.args
        self.assertEqual((corpus["origin"], corpus["digest"]), (url, "sha256 " + digest))

    @mock.patch.object(compile_time, "download", side_effect=sqlite_archive)
    def test_sqlite_is_its_one_large_source(self, download):
        corpus = compile_time.fetch_sqlite(self.root)
        self.assertEqual(self.names(corpus), ["sqlite3.c"])
        self.assertTrue(Path(corpus["units"][0]["file"]).is_file())
        self.assertEqual(corpus["units"][0]["arguments"], ["-O2"])
        url, digest, _ = download.call_args.args
        self.assertEqual((corpus["origin"], corpus["digest"]), (url, "sha256 " + digest))

    def test_catch2_is_one_source_in_two_with_the_options_that_cmake_gives(self):
        database = self.root / "compile_commands.json"
        database.write_text(json.dumps([
            {"file": f"/c/{name}.cpp",
             "command": f"/usr/bin/c++ -I/c -DA='x y' -O3 -o o/{name}.o -c /c/{name}.cpp"}
            for name in ("d", "b", "a", "c", "e")]))
        self.assertEqual(compile_time.half_of(database), [
            {"file": f"/c/{name}.cpp", "arguments": ["-I/c", "-DA=x y", "-O3"]}
            for name in ("a", "c", "e")])

    def test_a_command_of_another_shape_is_refused(self):
        database = self.root / "compile_commands.json"
        database.write_text(json.dumps([{"file": "/c/a.cpp",
                                         "command": "/usr/bin/c++ -c /c/a.cpp -o a.o"}]))
        with self.assertRaisesRegex(SystemExit, "/usr/bin/c.. -c /c/a.cpp -o a.o"):
            compile_time.half_of(database)


if __name__ == "__main__":
    unittest.main()
