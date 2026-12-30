#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Compares two revisions of compilerlib: compilation time, memory, and what they give."""

import hashlib
import subprocess
import sys
import tarfile
import zipfile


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
