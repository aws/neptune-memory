#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Hosted ``no-gitlinks`` (part of the ``lint`` job): the public tree holds
no gitlink (submodule) and no ``.gitmodules`` (design 5.2, 5.6; r3-se N15).

The trusted lane verifies staged code by its git tree id, and a gitlink is a
tree entry that points at a commit no lane fetched, so the tree id would
vouch for code nobody scanned. The vendoring CR's inbound rule refuses a
gitlink too; this job is the early signal on GitHub.

Every entry of ``--commit``'s whole tree is checked, not only what a PR
changes, so a gitlink already on ``main`` is reported on the next run.

Exit codes: 0 clean, 1 findings, 2 cannot decide (reason code on stderr:
``input-invalid``, ``range-invalid``).

Usage::

    no_gitlinks.py --git-dir .git --commit <sha>

Standard library only.
"""

import argparse
import os
import re
import subprocess
import sys

GITLINK_MODE = b"160000"
_OID_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_OPTIONAL_LOCKS": "0",
    "LC_ALL": "C",
}


class InputError(Exception):
    """Cannot decide; ``args[0]`` is the reason code."""


def _git(git_dir, *args):
    env = dict(os.environ)
    env.update(_GIT_ENV)
    p = subprocess.run(["git", "--git-dir", git_dir, *args], env=env, capture_output=True)
    if p.returncode != 0:
        raise InputError("range-invalid")
    return p.stdout


def check(git_dir, commit):
    """``[(path, reason)]``: every gitlink, and every ``.gitmodules`` file."""
    if not _OID_RE.fullmatch(commit or ""):
        raise InputError("input-invalid")
    _git(git_dir, "cat-file", "-e", f"{commit}^{{commit}}")
    findings = []
    for entry in _git(git_dir, "ls-tree", "-r", "-z", "--full-tree", commit).split(b"\0"):
        if not entry:
            continue
        meta, _, name = entry.partition(b"\t")
        path = name.decode("utf-8", "surrogateescape")
        if meta.split(b" ", 1)[0] == GITLINK_MODE:
            findings.append((path, "gitlink (submodule)"))
        elif path.rsplit("/", 1)[-1] == ".gitmodules":
            findings.append((path, ".gitmodules file"))
    return findings


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--git-dir", default=".git")
    ap.add_argument("--commit")
    try:
        args = ap.parse_args(argv)
    except SystemExit:
        print("no-gitlinks: input-invalid", file=sys.stderr)
        return 2
    try:
        findings = check(args.git_dir, args.commit)
    except InputError as exc:
        print(f"no-gitlinks: {exc.args[0]}", file=sys.stderr)
        return 2
    for path, reason in findings:
        print(f"{path}: {reason}")
    if findings:
        print("no-gitlinks: the public tree may not contain submodules; see "
              "CONTRIBUTING.md.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
