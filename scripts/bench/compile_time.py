#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Compares two revisions of compilerlib: compilation time, memory, and what they give."""

import hashlib
import io
import json
import shlex
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parents[2]


# ---- Corpora ------------------------------------------------------------------------------------

def download(url, digest, path):
    subprocess.run(["curl", "-fsSL", "--retry", "5", "-o", str(path), url], check=True)
    found = hashlib.sha256(path.read_bytes()).hexdigest()
    if found != digest:
        sys.exit(f"{url} has the SHA-256 {found}, not {digest}")


def corpus(url, digest, sources, arguments):
    """What the results keep of a corpus: where it comes from, and each source's arguments."""
    return {"origin": url, "digest": digest,
            "units": [{"file": str(source), "arguments": arguments} for source in sources]}


def fetch_lua(work):
    url = "https://www.lua.org/ftp/lua-5.4.6.tar.gz"
    digest = "7d5ea1b9cb6aa0b59ca3dde1c6adcb57ef83a1ba8e5432c0ecd06bf439b3ad88"
    download(url, digest, work / "lua.tar.gz")
    with tarfile.open(work / "lua.tar.gz") as archive:
        archive.extractall(work, filter="data")
    # The options of Lua's makefile for Linux, which macOS takes too.
    return corpus(url, "sha256 " + digest, sorted((work / "lua-5.4.6/src").glob("*.c")),
                  ["-std=gnu99", "-O2", "-Wall", "-Wextra", "-DLUA_COMPAT_5_3",
                   "-DLUA_USE_LINUX"])


def fetch_sqlite(work):
    url = "https://www.sqlite.org/2024/sqlite-amalgamation-3470200.zip"
    digest = "aa73d8748095808471deaa8e6f34aa700e37f2f787f4425744f53fdd15a89c40"
    download(url, digest, work / "sqlite.zip")
    with zipfile.ZipFile(work / "sqlite.zip") as archive:
        archive.extractall(work)
    return corpus(url, "sha256 " + digest, [work / "sqlite-amalgamation-3470200/sqlite3.c"],
                  ["-O2"])


def half_of(database):
    """One source in two of a compile database that CMake wrote, with its options."""
    units = []
    for entry in sorted(json.loads(database.read_text()), key=lambda entry: entry["file"])[::2]:
        *options, output, _, compile_only, file = shlex.split(entry["command"])[1:]
        if (output, compile_only, file) != ("-o", "-c", entry["file"]):
            sys.exit("not a command as CMake writes them: " + entry["command"])
        units.append({"file": file, "arguments": options})
    return units


def fetch_catch2(work, cmake=()):
    url = "https://github.com/catchorg/Catch2.git"
    commit = "2b60af89e23d28eefc081bc930831ee9d45ea58b"  # 3.8.1
    sources, build = work / "catch2", work / "catch2-build"
    subprocess.run(["git", "init", "-q", str(sources)], check=True)
    subprocess.run(["git", "-C", str(sources), "fetch", "-q", "--depth", "1", url, commit],
                   check=True)
    subprocess.run(["git", "-C", str(sources), "checkout", "-q", "FETCH_HEAD"], check=True)
    # Its sources need a header that CMake writes; none of them is compiled here.
    subprocess.run(["cmake", "-S", str(sources), "-B", str(build), "-DCMAKE_BUILD_TYPE=Release",
                    "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON", "--no-warn-unused-cli", *cmake],
                   check=True, stdout=subprocess.DEVNULL)
    # Its sources look alike: half of them leaves the time for more repetitions.
    return {"origin": url, "digest": "commit " + commit,
            "units": half_of(build / "compile_commands.json")}


# ---- Revisions ----------------------------------------------------------------------------------

def git(repository, *arguments):
    return subprocess.run(["git", "-C", str(repository), *arguments], check=True,
                          stdout=subprocess.PIPE).stdout


def sources_of(name, directory, repository=REPOSITORY):
    """Writes the sources of a revision into the directory, and says which they are."""
    try:
        sha = git(repository, "rev-parse", "--verify", "--quiet", "--end-of-options",
                  name + "^{commit}").decode().strip()
    except subprocess.CalledProcessError:
        sys.exit(f"{name} is neither a revision of {repository} nor a directory of its sources")
    with tarfile.open(fileobj=io.BytesIO(git(repository, "archive", sha))) as archive:
        archive.extractall(directory, filter="data")
    return {"name": name, "sha": sha, "modified": []}
