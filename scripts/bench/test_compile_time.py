#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Tests of compile_time.py: python3 scripts/bench/test_compile_time.py"""

import collections
import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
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


class Revisions(TemporaryDirectory):
    def git(self, *arguments):
        # Not the user's own settings, such as signed commits.
        return subprocess.run(["git", "-C", str(self.repository), "-c", "user.name=Tester",
                               "-c", "user.email=tester@example.com", *arguments], check=True,
                              env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull}, text=True,
                              stdout=subprocess.PIPE).stdout.strip()

    def setUp(self):
        super().setUp()
        self.repository = self.root / "repository"
        self.repository.mkdir()
        self.git("init", "-q", "-b", "main")
        (self.repository / ".gitignore").write_text("build/\n")
        (self.repository / "a.cpp").write_text("first")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "first")
        self.git("tag", "v1")
        self.first = self.git("rev-parse", "HEAD")
        (self.repository / "a.cpp").write_text("second")
        self.git("commit", "-q", "-a", "-m", "second")
        self.second = self.git("rev-parse", "HEAD")

    def sources(self, name):
        directory = self.root / "sources"
        return directory, compile_time.sources_of(name, directory, self.repository)

    def test_a_tag_gives_its_sources_and_its_full_commit(self):
        directory, revision = self.sources("v1")
        self.assertEqual((directory / "a.cpp").read_text(), "first")
        self.assertEqual((revision["name"], revision["sha"], revision["modified"]),
                         ("v1", self.first, []))

    def test_a_shortened_commit_gives_the_full_one(self):
        self.assertEqual(self.sources(self.first[:8])[1]["sha"], self.first)

    def test_a_branch_that_only_the_remote_has_is_found(self):
        self.git("update-ref", "refs/remotes/origin/feature", self.first)
        self.assertEqual(self.sources("feature")[1]["sha"], self.first)

    def test_the_last_release_is_the_last_tag_of_a_version_before_the_revision(self):
        self.git("tag", "other")
        for name in ("main", "HEAD", str(self.repository)):
            self.assertEqual(compile_time.last_release(name, self.repository), "v1")

    def test_a_release_has_the_one_before_it_unless_it_was_changed(self):
        self.git("tag", "v2")
        for name in ("v2", "main", str(self.repository)):
            self.assertEqual(compile_time.last_release(name, self.repository), "v1")
        (self.repository / "a.cpp").write_text("local")
        self.assertEqual(compile_time.last_release(str(self.repository), self.repository), "v2")

    def test_a_revision_before_any_release_needs_a_base(self):
        self.git("tag", "-d", "v1")
        with self.assertRaisesRegex(SystemExit, "no release before main: give --base"):
            compile_time.last_release("main", self.repository)

    def test_an_unknown_revision_is_refused_by_name(self):
        for name in ("v9", "--output=x"):
            with self.assertRaisesRegex(SystemExit, name + " is neither a revision"):
                self.sources(name)

    def test_a_directory_gives_its_sources_as_they_are_and_says_what_changed(self):
        (self.repository / "a.cpp").write_text("local")
        (self.repository / "new.cpp").write_text("new")
        (self.repository / "build").mkdir()
        (self.repository / "build/cache").write_text("ignored")
        directory, revision = self.sources(str(self.repository))
        self.assertEqual((directory / "a.cpp").read_text(), "local")
        self.assertEqual((directory / "new.cpp").read_text(), "new")
        self.assertFalse((directory / "build").exists())
        self.assertEqual((revision["sha"], revision["modified"]),
                         (self.second, [" M a.cpp", "?? new.cpp"]))

    def test_each_new_file_is_named_whatever_the_settings_of_git(self):
        self.git("config", "status.showUntrackedFiles", "no")
        (self.repository / "new").mkdir()
        (self.repository / "new/b.cpp").write_text("new")
        self.assertEqual(self.sources(str(self.repository))[1]["modified"], ["?? new/b.cpp"])

    def test_a_file_removed_from_a_directory_is_left_out(self):
        (self.repository / "a.cpp").unlink()
        directory, revision = self.sources(str(self.repository))
        self.assertFalse((directory / "a.cpp").exists())
        self.assertEqual(revision["modified"], [" D a.cpp"])

    def test_the_digest_tells_local_changes_from_the_revision(self):
        digests = [compile_time.sources_of(name, self.root / f"sources{number}",
                                           self.repository)["digest"]
                   for number, name in enumerate(["main", str(self.repository)])]
        self.assertEqual(digests[0], digests[1])
        (self.repository / "a.cpp").write_text("local")
        self.assertNotEqual(self.sources(str(self.repository))[1]["digest"], digests[0])

    def test_a_directory_outside_git_is_refused(self):
        other = self.root / "other"
        other.mkdir()
        with self.assertRaisesRegex(SystemExit, "other is neither a revision"):
            self.sources(str(other))

    def test_results_among_the_sources_are_refused_unless_git_ignores_them(self):
        name = str(self.repository)
        with self.assertRaisesRegex(SystemExit, "out lies among the sources to measure"):
            compile_time.check(name, self.repository / "out", self.repository)
        for out in (self.repository / "build/out", self.root / "out"):
            compile_time.check(name, out, self.repository)
        compile_time.check("v1", self.repository / "out", self.repository)

    def test_the_repository_is_left_as_it_is(self):
        before = self.git("status", "--porcelain"), self.git("worktree", "list")
        self.sources("v1")
        self.assertEqual((self.git("status", "--porcelain"), self.git("worktree", "list")), before)


class Build(TemporaryDirectory):
    def test_a_revision_that_does_not_build_is_named_with_the_end_of_its_log(self):
        sources, log = self.root / "sources", self.root / "head.log"
        sources.mkdir()
        (sources / "CMakeLists.txt").write_text('message(FATAL_ERROR "no such revision")\n')
        with self.assertRaisesRegex(SystemExit, "(?s)cannot build .*sources.*Configuring"):
            compile_time.build(sources, self.root / "build", log, 1, ["-DGIVEN=1"])
        self.assertIn("GIVEN:UNINITIALIZED=1", (self.root / "build/CMakeCache.txt").read_text())
        self.assertIn("Configuring incomplete", log.read_text())

    def revision(self, name):
        """A compilerlib that gives its name for diagnostics, and the packages it is built with."""
        for path, text in {
                "llvm/LLVMConfig.cmake": 'set(LLVM_PACKAGE_VERSION "1")\n',
                "clang/ClangConfig.cmake": "",
                f"{name}/CMakeLists.txt":
                    "add_library(compilerlib_static STATIC compiler.cpp)\n"
                    "add_library(cc::compilerlib_static ALIAS compilerlib_static)\n"
                    "target_include_directories(compilerlib_static PUBLIC include)\n",
                f"{name}/include/compilerlib/compiler.h":
                    "#include <string>\n#include <vector>\nnamespace compilerlib\n{\n"
                    "struct CompileResult { bool success; std::string diagnostics; };\n"
                    "CompileResult compile(const std::vector<std::string>&);\n}\n",
                f"{name}/compiler.cpp":
                    '#include "compilerlib/compiler.h"\ncompilerlib::CompileResult compilerlib::'
                    f'compile(const std::vector<std::string>&) {{ return {{true, "{name}"}}; }}\n',
        }.items():
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_text(text)
        return self.root / name

    def built_from(self, sources, *cmake):
        """The name of the revision that the program holds, once built with these arguments."""
        program, toolchain = compile_time.build(
            sources, self.root / "build", self.root / "log", 2,
            [f"-DLLVM_DIR={self.root}/llvm", f"-DClang_DIR={self.root}/clang", *cmake])
        # Where its sources are is no difference between the toolchains of two revisions.
        self.assertNotIn(str(sources), toolchain.values())
        return compile_time.measure(program, units("a.c"), "project", 1,
                                    self.root / "run")["sources"][0]["diagnostics"]

    def test_no_argument_of_cmake_replaces_the_sources_of_a_revision(self):
        one, two = self.revision("one"), self.revision("two")
        cache = self.root / "cache.cmake"
        cache.write_text(f'set(CORETRACE_COMPILER_DIR "{two}" CACHE PATH "" FORCE)\n')
        self.assertEqual(self.built_from(one, "-U", "CORETRACE_*", "-C", str(cache), "-D",
                                         f"CORETRACE_COMPILER_DIR:PATH={two}"), "one")

    def test_a_program_built_from_other_sources_is_refused(self):
        one, two = self.revision("one"), self.revision("two")
        # As a toolchain file could: it is read after every argument.
        late = self.root / "late.cmake"
        late.write_text(f'set(CORETRACE_COMPILER_DIR "{two}" CACHE PATH "" FORCE)\n')
        with self.assertRaisesRegex(SystemExit, "built from .*/two, not from .*/one$"):
            self.built_from(one, f"-DCMAKE_PROJECT_INCLUDE={late}")


FAKE = """#!%s
import json, pathlib, sys
commands, threads, directory = sys.argv[1:]
lines = [line.split("\\t") for line in open(commands).read().splitlines()]
for index, line in enumerate(lines):
    if "crash.c" in line:
        sys.exit("an assertion\\n" + "a frame\\n" * 1000)
    if "bad.c" not in line:
        pathlib.Path(line[-1]).write_text(" ".join(line[:-1]))
    pathlib.Path(directory, "%%d.txt" %% index).write_text("about " + line[-3])
pathlib.Path(directory, "result.txt").write_text("1.5 2.5 2048\\n" + "".join(
    "%%d 0.5\\n" %% ("bad.c" not in line) for line in lines))
""" % sys.executable


def units(*names):
    return [{"file": name, "arguments": ["-O2"]} for name in names]


class Measure(TemporaryDirectory):
    """With a program that stands for compile_all."""

    def setUp(self):
        super().setUp()
        self.program = self.root / "compile_all"
        self.program.write_text(FAKE)
        self.program.chmod(0o755)

    def measure(self, *names, options="project"):
        return compile_time.measure(self.program, units(*names), options, 2, self.root / "run")

    def test_gives_the_measures_and_what_each_source_gave(self):
        run = self.measure("a.c", "bad.c")
        self.assertEqual((run["exit"], run["seconds"], run["cpu"], run["peak_kib"]),
                         (0, 1.5, 2.5, 2048))
        digest = hashlib.sha256(b"-O2 -emit-llvm -c a.c -o").hexdigest()
        self.assertEqual(run["sources"], [
            {"ok": True, "seconds": 0.5, "bitcode": digest, "diagnostics": "about a.c"},
            {"ok": False, "seconds": 0.5, "bitcode": None, "diagnostics": "about bad.c"}])

    def test_optnone_comes_after_the_options_of_the_project(self):
        self.measure("a.c", options="optnone")
        self.assertEqual((self.root / "run/0.bc").read_text(),
                         "-O2 -O0 -g -fno-discard-value-names --ct-optnone -emit-llvm -c a.c -o")

    def test_a_crash_gives_no_measure_even_after_a_run_that_did(self):
        self.measure("a.c")
        crash = self.measure("a.c", "crash.c")
        self.assertEqual(sorted(crash), ["error", "exit"])
        self.assertEqual((crash["exit"], crash["error"][:20]), (1, "an assertion\na frame"))
        self.assertLess(len(crash["error"]), 5000)

    def test_a_run_keeps_nothing_of_the_one_before(self):
        self.measure("a.c")
        self.assertIsNone(self.measure("bad.c")["sources"][0]["bitcode"])


class Turns(TemporaryDirectory):
    def results(self, repetitions):
        return {"repetitions": repetitions, "runs": [], "outputs": [],
                "configurations": [["lua", "project", 1]],
                "corpora": {"lua": {"units": units("a.c")}},
                "toolchain": {"base": {"tools": "/llvm/bin"}}}

    def measure_all(self, results, save=lambda: None):
        def measured(program, units, options, threads, directory):
            directory.mkdir(parents=True, exist_ok=True)
            return {"exit": 0, "seconds": 1.0, "program": program}

        with mock.patch.object(compile_time, "measure", side_effect=measured), \
                contextlib.redirect_stdout(io.StringIO()):
            compile_time.measure_all(results, {"base": "old", "head": "new"}, self.root, save)

    def test_each_side_runs_as_often_at_each_place(self):
        results = self.results(6)
        self.measure_all(results)
        places = collections.Counter((run["side"], index % 3)
                                     for index, run in enumerate(results["runs"]))
        self.assertEqual(places, {(side, place): 2 for side in compile_time.SIDES
                                  for place in range(3)})
        self.assertEqual({(run["side"], run["program"]) for run in results["runs"]},
                         {("base", "old"), ("base again", "old"), ("head", "new")})

    def test_what_is_measured_is_saved_after_each_run(self):
        results, saved = self.results(1), []
        self.measure_all(results, lambda: saved.append(len(results["runs"])))
        self.assertEqual(saved, [1, 2, 3])

    def test_sqlite_is_never_measured_at_two_threads(self):
        self.assertEqual({threads for corpus, _, threads in compile_time.configurations(False)
                          if corpus == "sqlite"}, {1})
        self.assertEqual(len(compile_time.configurations(False)), 10)

    def test_the_quick_mode_leaves_sqlite_out(self):
        self.assertEqual({corpus for corpus, _, _ in compile_time.configurations(True)},
                         {"lua", "catch2"})


class Outputs(TemporaryDirectory):
    def compare(self, *names, missing=()):
        kept = self.root / "bitcode/lua-project"
        for side in ("base", "head"):
            (kept / side).mkdir(parents=True)
            for index, name in enumerate(names):
                if (side, name) not in missing:
                    (kept / side / f"{index}.bc").write_text(name)
        results = {"corpora": {"lua": {"units": units(*("/lua/" + name for name in names))}},
                   "outputs": [], "toolchain": {"base": {"tools": "/llvm/bin"}}}
        with mock.patch.object(compile_time.compile_report, "compare_modules",
                               side_effect=lambda tools, base, head: {
                                   "kind": base.read_text().split(".")[0], "first": None}):
            compile_time.compare_outputs(results, "lua", "project", kept)
        return results["outputs"], sorted(str(path.relative_to(kept)) for path in
                                          kept.rglob("*.bc"))

    def test_each_source_is_compared_and_the_modules_that_differ_are_kept(self):
        self.assertEqual(self.compare("same.c", "other.c"), ([
            {"corpus": "lua", "options": "project", "file": "/lua/same.c", "kind": "same",
             "first": None},
            {"corpus": "lua", "options": "project", "file": "/lua/other.c", "kind": "other",
             "first": None}], ["base/other.c.bc", "head/other.c.bc"]))

    def test_nothing_is_kept_of_modules_that_are_all_the_same(self):
        self.compare("same.c")
        self.assertFalse((self.root / "bitcode/lua-project").exists())

    def test_a_source_that_one_revision_does_not_compile_is_not_compared(self):
        outputs, _ = self.compare("same.c", "other.c", missing={("head", "same.c")})
        self.assertEqual([output["file"] for output in outputs], ["/lua/other.c"])


class Toolchain(TemporaryDirectory):
    def program(self, body):
        program = self.root / "compile_all"
        program.write_text(f"#!{sys.executable}\nimport pathlib, subprocess, sys\n{body}")
        program.chmod(0o755)
        return program

    @unittest.skipUnless(os.environ.get("LLVM_TOOLS"), "LLVM_TOOLS names no directory")
    def test_the_clang_of_a_program_is_the_one_its_modules_name(self):
        tools = Path(os.environ["LLVM_TOOLS"])
        program = self.program(f"""
subprocess.run(["{tools}/opt", "-", "-o", sys.argv[3] + "/0.bc"], text=True, check=True,
               input='!llvm.ident = !{{!0}}\\n!0 = !{{!"Our clang version 20.1.8 (abc)"}}')
pathlib.Path(sys.argv[3], "0.txt").write_text("")
pathlib.Path(sys.argv[3], "result.txt").write_text("1 1 1\\n1 1\\n")
""")
        self.assertEqual(compile_time.clang_of(program, tools, self.root),
                         "Our clang version 20.1.8 (abc)")

    def test_a_program_that_cannot_compile_ends_the_command_before_any_measure(self):
        with self.assertRaisesRegex(SystemExit, "does not compile one line of C.*no resource"):
            compile_time.clang_of(self.program('sys.exit("no resource directory")'), self.root,
                                  self.root)

    def test_the_machine_is_described(self):
        self.assertTrue(all(compile_time.machine().values()), compile_time.machine())


class Command(TemporaryDirectory):
    """The whole command, with a program that stands for compile_all of both revisions."""

    def setUp(self):
        super().setUp()
        self.out = self.root / "out"
        program = self.root / "compile_all"
        program.write_text(FAKE)
        program.chmod(0o755)
        revision = {"name": "v1", "sha": "1" * 40, "digest": "d", "modified": []}
        toolchain = {"llvm": "20.1.8", "tools": "/llvm/bin"}
        corpus = {"origin": "https://example.com", "digest": "sha256 0", "units": units("a.c")}
        for name, value in {"sources_of": revision, "build": (program, toolchain),
                            "clang_of": "clang version 20.1.8", "fetch_lua": corpus,
                            "fetch_sqlite": corpus, "fetch_catch2": corpus,
                            "configurations": [["lua", "project", 1],
                                               ["catch2", "optnone", 1]]}.items():
            patch = mock.patch.object(compile_time, name, return_value=value)
            setattr(self, name, patch.start())
            self.addCleanup(patch.stop)

    def command(self, *arguments):
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            code = compile_time.main([*arguments, "--out", str(self.out)])
        return code, printed.getvalue()

    def run_command(self, *more):
        return self.command("run", "--base", "HEAD", "--head", "HEAD", *more)

    def read(self):
        return (json.loads((self.out / "results.json").read_text()),
                (self.out / "report.md").read_text())

    def test_whole_results_succeed(self):
        code, printed = self.run_command("--repetitions", "6")
        results, report = self.read()
        self.assertEqual((code, results["schema"], results["problems"]), (0, 1, []))
        self.assertEqual(len(results["runs"]), 6 * 3 * 2)
        self.assertEqual({row["verdict"] for row in results["comparisons"]}, {"stable"})
        self.assertIn("0 improved, 0 regressed, 6 stable, 0 unclear", report)
        self.assertIn("0 improved, 0 regressed, 6 stable, 0 unclear", printed)
        self.assertFalse((self.out / "work").exists())

    def test_each_side_is_measured_with_the_program_of_its_own_sources(self):
        def sources_of(name, directory):
            directory.mkdir(parents=True)
            (directory / "mark").write_text(name)
            return self.sources_of.return_value

        def build(sources, directory, log, jobs, cmake):
            directory.mkdir()
            program = directory / "compile_all"
            program.write_text(FAKE.replace('" ".join(line[:-1])',
                                            repr((sources / "mark").read_text())))
            program.chmod(0o755)
            return program, {"llvm": "20.1.8", "tools": "/llvm/bin", "given": cmake}

        self.sources_of.side_effect, self.build.side_effect = sources_of, build
        with mock.patch.object(compile_time.compile_report, "compare_modules",
                               side_effect=lambda tools, base, head: {
                                   "kind": "other", "first": [base.read_text(),
                                                              head.read_text()]}):
            self.command("run", "--base", "HEAD^", "--head", "HEAD", "--quick", "--cmake=-DX=1")
        results, _ = self.read()
        digests = {name: hashlib.sha256(name.encode()).hexdigest() for name in ("HEAD^", "HEAD")}
        self.assertEqual({(run["side"], run["sources"][0]["bitcode"]) for run in results["runs"]},
                         {("base", digests["HEAD^"]), ("base again", digests["HEAD^"]),
                          ("head", digests["HEAD"])})
        self.assertEqual(results["outputs"][0]["first"], ["HEAD^", "HEAD"])
        self.assertEqual(results["toolchain"]["head"], {
            "llvm": "20.1.8", "tools": "/llvm/bin", "given": ["-DX=1"],
            "clang": "clang version 20.1.8"})

    def test_the_quick_mode_runs_once_on_a_few_sources(self):
        self.fetch_catch2.return_value = {**self.fetch_catch2.return_value,
                                          "units": units(*"abcdefgh")}
        self.assertEqual(self.run_command("--quick")[0], 0)
        results, _ = self.read()
        self.assertEqual((results["repetitions"], len(results["corpora"]["catch2"]["units"])),
                         (1, 6))
        self.fetch_sqlite.assert_not_called()

    def test_the_sources_that_no_commit_holds_are_kept(self):
        def sources_of(name, directory):
            directory.mkdir(parents=True)
            (directory / "new.cpp").write_text(name)
            return {**self.sources_of.return_value, "modified": ["?? new.cpp"] if name == "." else []}

        self.sources_of.side_effect = sources_of
        self.command("run", "--base", "HEAD", "--head", ".", "--quick")
        with tarfile.open(self.out / "head-sources.tar.gz") as archive:
            self.assertEqual(archive.extractfile("./new.cpp").read(), b".")
        self.assertFalse((self.out / "base-sources.tar.gz").exists())

    def test_the_base_is_the_last_release_unless_one_is_given(self):
        with mock.patch.object(compile_time, "last_release", return_value="HEAD^") as last_release:
            self.command("run", "--head", "HEAD", "--base", "", "--quick")
        last_release.assert_called_once_with("HEAD")
        self.assertEqual([call.args[0] for call in self.sources_of.call_args_list],
                         ["HEAD^", "HEAD"])

    def test_a_name_that_is_refused_leaves_nothing_behind(self):
        with self.assertRaisesRegex(SystemExit, "v9 is neither a revision"):
            self.command("run", "--base", "HEAD", "--head", "v9", "--quick")
        self.sources_of.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_a_directory_that_holds_other_results_is_refused(self):
        self.out.mkdir()
        (self.out / "results.json").write_text("older")
        with self.assertRaisesRegex(SystemExit, "out is not empty"):
            self.run_command("--quick")
        self.assertEqual((self.out / "results.json").read_text(), "older")

    def test_an_interrupted_command_keeps_its_runs_and_announces_nothing(self):
        measure, calls = compile_time.measure, []

        def interrupted(*arguments):
            calls.append(arguments)
            if len(calls) == 20:
                raise KeyboardInterrupt
            return measure(*arguments)

        with mock.patch.object(compile_time, "measure", side_effect=interrupted):
            code, printed = self.run_command()
        results, report = self.read()
        self.assertEqual((code, len(results["runs"])), (1, 19))
        self.assertEqual({row["verdict"] for row in results["comparisons"]}, {"unclear"})
        self.assertIn("**These results are not whole: they announce no change.**", report)
        self.assertIn("the runs stopped: interrupted", printed)

    def test_what_stops_the_runs_is_in_the_report(self):
        error = OSError(28, "No space left on device")
        with mock.patch.object(compile_time, "measure", side_effect=error):
            self.assertEqual(self.run_command()[0], 1)
        self.assertIn("the runs stopped: [Errno 28] No space left on device", self.read()[1])

    def test_the_report_is_written_again_without_running_anything(self):
        self.run_command("--quick")
        results, report = self.read()
        (self.out / "report.md").unlink()
        with mock.patch.object(compile_time.subprocess, "run", side_effect=AssertionError):
            self.assertEqual(self.command("report")[0], 0)
        self.assertEqual(self.read(), (results, report))

    def test_the_report_of_results_that_are_not_whole_fails_too(self):
        self.run_command("--quick")
        results, _ = self.read()
        del results["runs"][0]
        (self.out / "results.json").write_text(json.dumps(results))
        self.assertEqual(self.command("report")[0], 1)

    def test_a_count_that_breaks_the_rotation_is_refused(self):
        for count in ("0", "-3", "7"):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()) as error:
                self.run_command("--repetitions", count)
            self.assertIn("a multiple of 3", error.getvalue())

    def test_a_variable_of_cmake_that_the_comparison_sets_is_refused(self):
        for given in (["-DCORETRACE_COMPILER_DIR=/other"], ["-DCMAKE_BUILD_TYPE:STRING=Debug"],
                      ["-D", "CMAKE_BUILD_TYPE=Debug"], ["-DX=1", "-DCMAKE_BUILD_TYPE=Debug"],
                      ["-DCMAKE_EXPORT_COMPILE_COMMANDS=OFF"]):
            with self.subTest(given), self.assertRaises(SystemExit), \
                    contextlib.redirect_stderr(io.StringIO()) as error:
                self.run_command("--quick", *("--cmake=" + argument for argument in given))
            name = given[-1].removeprefix("-D").replace(":", "=").split("=")[0]
            self.assertIn(f"--cmake cannot set {name}: the comparison does", error.getvalue())
            self.assertFalse(self.out.exists())

    def test_a_variable_of_cmake_that_only_looks_like_one_of_them_is_taken(self):
        self.assertEqual(self.run_command("--quick", "--cmake=-DCMAKE_BUILD_TYPE_X=1",
                                          "--cmake=-DX=CMAKE_BUILD_TYPE=1")[0], 0)

    def test_a_report_without_results_says_so(self):
        with self.assertRaisesRegex(SystemExit, "no results in"):
            self.command("report")


if __name__ == "__main__":
    unittest.main()
