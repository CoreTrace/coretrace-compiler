#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Compares two revisions of compilerlib: compilation time, memory, and what they give."""

import hashlib
import subprocess
import sys


# ---- Corpora ------------------------------------------------------------------------------------

def download(url, digest, path):
    subprocess.run(["curl", "-fsSL", "--retry", "5", "-o", str(path), url], check=True)
    found = hashlib.sha256(path.read_bytes()).hexdigest()
    if found != digest:
        sys.exit(f"{url} has the SHA-256 {found}, not {digest}")
