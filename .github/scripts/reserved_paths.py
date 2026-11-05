#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Hosted ``reserved-paths``: a PR may not add a file at a path the internal
edition reserves (design 5.2, 5.5, 7.7; R4, R27; threat T27).

``RESERVED_PATHS`` at the repository root is generated from the internal
path classification and lists the top-level reserved directories and a
pinned set of name-free files (it is partial by design: some internal
names are withheld and only the vendoring CR's inbound rule checks them).
This job reads the list **from the PR's base commit**, never from the head,
so a PR cannot unreserve a path by editing the list in the same change. A
change to the list itself is caught by ``generated-up-to-date`` on the
internal side.

A finding is any path that ``base...head`` (three-dot, rename detection on)
adds, copies or renames to and that matches a reserved glob. Edits and
deletions are not findings: a reserved file does not exist in the public
tree, and the vendoring CR is the authority on every path (5.7.2); this job
is the early signal.

Glob syntax, shared with the internal generator and checked by the cases in
``test/ci/fixtures/reserved_paths/glob_cases.json``: ``*`` stays within one
path segment, ``**`` spans any number of segments (``a/**/b`` also matches
``a/b``), a trailing ``/`` means ``/**``, and a glob with no wildcard matches
only that exact path. Globs are anchored at the root, so ``ci/**`` reserves
``ci/foo.yml`` but not ``test/ci/foo.yml``. Anything else (``?``, ``[``,
a leading ``!`` or ``/``, ``.`` or ``..`` segments, empty segments) makes
the list invalid.

Exit codes: 0 clean, 1 findings, 2 cannot decide (reason code on stderr:
``input-invalid``, ``range-invalid``, ``reserved-list-missing``,
``reserved-list-empty``, ``reserved-list-invalid``).

Usage::

    reserved_paths.py --git-dir .git --base <sha> --head <sha>

Standard library only.
"""

import argparse
import os
import re
import subprocess
import sys

LIST_FILE = "RESERVED_PATHS"
MAX_LIST_BYTES = 64 * 1024

_OID_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_OPTIONAL_LOCKS": "0",
    "LC_ALL": "C",
}
_compiled = {}


class InputError(Exception):
    """Cannot decide; ``args[0]`` is the reason code."""


def _validate(glob):
    if glob.endswith("/"):
        glob += "**"
    segs = glob.split("/")
    if (glob.startswith(("!", "/")) or any(s in ("", ".", "..") for s in segs)
            or set(glob) & set("?[]\\")):
        raise InputError("reserved-list-invalid")
    for s in segs:
        if "**" in s and s != "**":
            raise InputError("reserved-list-invalid")
    return glob


def _compile(glob):
    rx = _compiled.get(glob)
    if rx is None:
        g = _validate(glob)
        parts, i = [], 0
        while i < len(g):
            if g.startswith("**/", i):
                parts.append(r"(?:[^/]+/)*")
                i += 3
            elif g.startswith("**", i):
                parts.append(r".*")
                i += 2
            elif g[i] == "*":
                parts.append(r"[^/]*")
                i += 1
            else:
                parts.append(re.escape(g[i]))
                i += 1
        rx = _compiled[glob] = re.compile("".join(parts) + r"\Z")
    return rx


def matching(path, globs):
    """The globs in ``globs`` that match ``path``."""
    return [g for g in globs if _compile(g).match(path)]


def parse(text):
    """The globs of a ``RESERVED_PATHS`` text: ``#`` comments and blank lines
    are ignored; every glob is validated."""
    globs = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        _compile(line)
        globs.append(line)
    if not globs:
        raise InputError("reserved-list-empty")
    return globs


def _git(git_dir, *args, reason="range-invalid"):
    env = dict(os.environ)
    env.update(_GIT_ENV)
    p = subprocess.run(["git", "--git-dir", git_dir, *args], env=env, capture_output=True)
    if p.returncode != 0:
        raise InputError(reason)
    return p.stdout


def _commit(git_dir, oid):
    if not _OID_RE.fullmatch(oid or ""):
        raise InputError("input-invalid")
    _git(git_dir, "cat-file", "-e", f"{oid}^{{commit}}")
    return oid


def _base_list(git_dir, base):
    kind = _git(git_dir, "cat-file", "-t", f"{base}:{LIST_FILE}",
                reason="reserved-list-missing").strip()
    if kind != b"blob":
        raise InputError("reserved-list-missing")
    data = _git(git_dir, "cat-file", "blob", f"{base}:{LIST_FILE}",
                reason="reserved-list-missing")
    if len(data) > MAX_LIST_BYTES:
        raise InputError("reserved-list-invalid")
    try:
        return parse(data.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise InputError("reserved-list-invalid") from exc


def added_paths(git_dir, base, head):
    """Paths base...head adds, copies or renames to."""
    raw = _git(git_dir, "diff", "--name-status", "-z", "--find-renames", "--find-copies",
               "--diff-filter=ACR", "--no-ext-diff", f"{base}...{head}").split(b"\0")
    out, i = [], 0
    while i < len(raw) - 1:
        status = raw[i].decode()
        if status[:1] in ("R", "C"):
            out.append(raw[i + 2].decode("utf-8", "surrogateescape"))
            i += 3
        else:
            out.append(raw[i + 1].decode("utf-8", "surrogateescape"))
            i += 2
    return out


def check(git_dir, base, head):
    """``[(path, [globs])]`` for every added path at a reserved glob."""
    base, head = _commit(git_dir, base), _commit(git_dir, head)
    globs = _base_list(git_dir, base)
    return [(p, m) for p in added_paths(git_dir, base, head) if (m := matching(p, globs))]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--git-dir", default=".git")
    ap.add_argument("--base")
    ap.add_argument("--head")
    try:
        args = ap.parse_args(argv)
    except SystemExit:
        print("reserved-paths: input-invalid", file=sys.stderr)
        return 2
    try:
        if args.base is None or args.head is None:
            raise InputError("input-invalid")
        findings = check(args.git_dir, args.base, args.head)
    except InputError as exc:
        print(f"reserved-paths: {exc.args[0]}", file=sys.stderr)
        return 2
    for path, globs in findings:
        print(f"{path}: reserved by {', '.join(globs)} in {LIST_FILE}")
    if findings:
        print("reserved-paths: these paths are reserved for the internal edition; "
              "see the reserved-paths section of CONTRIBUTING.md.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
