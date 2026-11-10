# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every public source file carries the Apache-2.0 license header.

GitHub PR #3 (aws/neptune-memory, merged 2026-11-05) gave every published
``.py``, ``.sh`` and ``.mjs`` file and every shebang script a two-line
header: the copyright line and the SPDX identifier, as comments, on the
first two lines, or on lines 2 and 3 after a ``#!`` line. A new public file
without it makes the next export differ from GitHub ``main``; this test
catches that in the source, before the export.

The header may not push a PEP 263 encoding declaration below line 2, where
Python no longer reads it.

In a checkout that carries the export classifier (``ci/sync``) the public
files are those it classifies public under every combination of OD-7, OD-8
and OD-9 answers, as in ``test_public_account_ids.py``. In the published
tree, which has no classifier, every tracked file is public.
"""
import itertools
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Assembled so the scanners see only the header form of the legal name.
HOLDER = "Amazon" + ".com, Inc. or its affiliates. All Rights Reserved."
HEADER = ("Copyright " + HOLDER, "SPDX-License-Identifier: Apache-2.0")
SUFFIXES = (".py", ".sh", ".mjs")
_COOKIE = re.compile(rb"^[ \t\f]*#.*?coding[:=][ \t]*[-_.a-zA-Z0-9]+")


def needs_header(rel, data):
    """Whether the file at *rel* with bytes *data* must carry the header."""
    return rel.endswith(SUFFIXES) or data.startswith(b"#!")


def header_problem(rel, data):
    """Why *data* (the bytes of *rel*) lacks a correct header, or None."""
    marker = "//" if rel.endswith(".mjs") else "#"
    lines = data.split(b"\n")
    # The header follows a shebang and an encoding declaration that sit on
    # lines 1-2, the only lines where either still works.
    start = 1 if data.startswith(b"#!") else 0
    if start <= 1 and len(lines) > start and _COOKIE.match(lines[start]):
        start += 1
    want = [f"{marker} {h}".encode() for h in HEADER]
    got = [ln.rstrip(b"\r") for ln in lines[start:start + 2]]
    if got != want:
        return f"no license header on line {start + 1}"
    for n, line in enumerate(lines[1:start + 4], 1):
        if line.startswith(b"#!"):
            return f"shebang on line {n + 1}, not line 1"
        if n > 1 and _COOKIE.match(line):
            return f"encoding declaration on line {n + 1}, below line 2"
    return None


def _tracked():
    try:
        out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, check=True,
                             capture_output=True).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    return [p for p in out.split("\0") if p]


def public_files(paths):
    """The paths published under any open-decision answer; every path in a
    tree with no export classifier (the published tree). Same rule as
    ``test_public_account_ids.public_files``."""
    try:
        from ci.sync import od_params
        from ci.sync import paths as classifier
    except ImportError:
        return sorted(paths)
    keys = sorted(od_params.ALLOWED)
    out = set()
    for answers in itertools.product(*(od_params.ALLOWED[k] for k in keys)):
        internal, public = classifier.effective_globs(ROOT, dict(zip(keys, answers)))
        out |= set(classifier.classify(list(paths), internal, public).public)
    return sorted(out)


# --- the checker on synthetic files -------------------------------------------

_PY = f"# {HEADER[0]}\n# {HEADER[1]}\n"


@pytest.mark.parametrize("rel,text", [
    ("a.py", _PY + "\n\"\"\"Doc.\"\"\"\n"),
    ("a.py", _PY),
    ("bin/tool", "#!/usr/bin/env bash\n" + _PY + "\nset -eu\n"),
    ("a.sh", "#!/bin/sh\n" + _PY),
    ("ui/dist/page.mjs", f"// {HEADER[0]}\n// {HEADER[1]}\n\nexport {{}};\n"),
    # An encoding declaration keeps its line; the header follows it.
    ("a.py", "# -*- coding: utf-8 -*-\n" + _PY),
    ("bin/tool", "#!/usr/bin/env python3\n# -*- coding: utf-8 -*-\n" + _PY),
    ("a.py", _PY.replace("\n", "\r\n")),
])
def test_checker_accepts_a_header(rel, text):
    data = text.encode()
    assert needs_header(rel, data)
    assert header_problem(rel, data) is None, text


@pytest.mark.parametrize("rel,text", [
    ("a.py", "\"\"\"Doc.\"\"\"\n"),
    ("a.py", ""),
    ("bin/tool", "#!/usr/bin/env python3\n\"\"\"Doc.\"\"\"\n"),
    # The header above the shebang breaks the script.
    ("bin/tool", _PY + "#!/usr/bin/env bash\n"),
    # Only one of the two lines.
    ("a.sh", f"#!/bin/sh\n# {HEADER[1]}\n"),
    # The wrong comment marker for the file type.
    ("page.mjs", _PY),
    # A different holder or license.
    ("a.py", _PY.replace("Apache-2.0", "MIT")),
    ("a.py", _PY.replace("Amazon", "Example")),
    # Below other text, not at the top.
    ("a.py", "\"\"\"Doc.\"\"\"\n" + _PY),
    # The header pushed an encoding declaration to line 3.
    ("a.py", _PY + "# -*- coding: latin-1 -*-\n"),
])
def test_checker_rejects_a_missing_or_misplaced_header(rel, text):
    assert header_problem(rel, text.encode()) is not None, text


@pytest.mark.parametrize("rel,data", [
    ("README.md", b"# Title\n"),
    ("tests/registry.toml", b"schema_version = 1\n"),
    (".github/workflows/ci.yml", b"name: ci\n"),
    ("LICENSE", b"Apache License\n"),
])
def test_other_files_need_no_header(rel, data):
    assert not needs_header(rel, data)


def test_a_shebang_file_without_a_suffix_needs_one():
    assert needs_header("bin/setup", b"#!/usr/bin/env bash\n")


# --- the tree ------------------------------------------------------------------


def test_every_public_source_file_has_the_header():
    found, checked = [], 0
    for rel in public_files(_tracked()):
        path = ROOT / rel
        if not path.is_file() or path.is_symlink():
            continue
        data = path.read_bytes()
        if not needs_header(rel, data):
            continue
        checked += 1
        problem = header_problem(rel, data)
        if problem:
            found.append(f"{rel}: {problem}")
    assert checked > 300, f"only {checked} files need a header: the scan would pass vacuously"
    assert found == [], "public files without the license header:\n" + "\n".join(found)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
