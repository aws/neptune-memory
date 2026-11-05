#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Hosted ``public-lint``: public generic patterns over what a PR adds
(design 5.3 "Hosted public-lint"; R3; threat T23).

This is the early signal on every pull request, forks included, so a
contributor sees red in seconds. It holds public generic patterns only:

- ``credential``: AWS access key ids, PEM private key headers, GitHub and
  Slack tokens;
- ``account-id``: the 12-digit AWS account-id shape, as a whole token;
- ``internal-host``: hosts under the ``amazon`` com domain, except the
  public AWS web (the ``aws`` subdomain and everything under it), and the
  ``a2z`` com domain with or without a subdomain.

The private ruleset never sits on a runner: ``oss-gate``, posted by the
``nm-post`` App, is the authoritative check, and this job is not a
substitute for it (design 5.3).

What is scanned, in ``--base``/``--head`` mode: the merge base of the two
commits to ``--head`` (three-dot), with rename detection off, so a moved
or copied file is new content at its new path and is scanned whole. Text
files contribute their added lines; a binary file is scanned whole as
latin-1 bytes; every added or changed path name is scanned too. ``--files``
scans the named files whole (a local check, or a push to ``main``).

Output is one line per finding, ``path:line: category (rule id)``. The
matched text is never printed: a finding may be a live secret and the log
of a public job is public.

Exit codes: 0 clean, 1 findings, 2 the input could not be read (reason code
on stderr: ``input-invalid``, ``range-invalid``, ``input-unreadable``,
``input-too-large``). Commits are full object ids only, never ref names, so
no argument can be read as an option.

Usage::

    public_lint.py --git-dir .git --base <sha> --head <sha>
    public_lint.py --files PATH [PATH ...]

Standard library only: hosted jobs install nothing for this script.
"""

import argparse
import os
import re
import subprocess
import sys

# (rule id, category, pattern). Patterns are written so this file does not
# match them itself (escaped dots, split literals).
RULES = (
    ("PL-aws-key-id", "credential",
     re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA|ABIA|ACCA)[A-Z0-9]{16}(?![A-Z0-9])")),
    ("PL-private-key", "credential",
     re.compile(r"-{5}BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-{5}")),
    ("PL-github-token", "credential",
     re.compile(r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})")),
    ("PL-slack-token", "credential",
     re.compile(r"(?<![A-Za-z0-9])xox[abprs]-[A-Za-z0-9-]{10,}")),
    ("PL-account-id", "account-id",
     re.compile(r"(?<![A-Za-z0-9_])[0-9]{12}(?![A-Za-z0-9_])")),
    # Any label chain ending in the amazon com domain; the public AWS web is
    # filtered out in _host_findings, not here.
    ("PL-amazon-host", "internal-host",
     re.compile(r"(?i)(?<![A-Za-z0-9-])((?:[a-z0-9-]+\.)+)amazon\.com(?![A-Za-z0-9-])")),
    ("PL-a2z-host", "internal-host",
     re.compile(r"(?i)(?<![A-Za-z0-9-])(?:[a-z0-9-]+\.)*a2z\.com(?![A-Za-z0-9-])")),
)

# Hosts under the amazon com domain that are the public AWS web.
_PUBLIC_AWS_RE = re.compile(r"(?i)(?:[a-z0-9-]+\.)*aws\.")

_OID_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
MAX_BLOB_BYTES = 16 * 1024 * 1024
_GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_OPTIONAL_LOCKS": "0",
    "LC_ALL": "C",
}


class InputError(Exception):
    """The input could not be read; ``args[0]`` is the reason code."""


def scan_text(text):
    """``[(line number, rule id, category)]`` for ``text``, one per hit."""
    hits = []
    for n, line in enumerate(text.splitlines(), 1):
        hits.extend((n, rid, cat) for rid, cat in _line_rules(line))
    return hits


def _line_rules(line):
    for rid, cat, rx in RULES:
        for m in rx.finditer(line):
            if rid == "PL-amazon-host" and _PUBLIC_AWS_RE.fullmatch(m.group(1)):
                continue
            yield rid, cat
            break


def _git(git_dir, *args):
    env = dict(os.environ)
    env.update(_GIT_ENV)
    p = subprocess.run(["git", "--git-dir", git_dir, "-c", "core.quotePath=false", *args],
                       env=env, capture_output=True)
    if p.returncode != 0:
        raise InputError("range-invalid")
    return p.stdout


def _commit(git_dir, oid):
    if not _OID_RE.fullmatch(oid or ""):
        raise InputError("input-invalid")
    _git(git_dir, "cat-file", "-e", f"{oid}^{{commit}}")
    return oid


def _changed(git_dir, base, head):
    """``[(status, path, is_binary)]`` of added or changed files, base...head."""
    common = ["--no-renames", "--no-ext-diff", "--no-textconv", "-z"]
    raw = _git(git_dir, "diff", "--name-status", "--diff-filter=AMT", *common,
               f"{base}...{head}").split(b"\0")
    pairs = [(raw[i].decode(), raw[i + 1].decode("utf-8", "surrogateescape"))
             for i in range(0, len(raw) - 1, 2)]
    num = _git(git_dir, "diff", "--numstat", "--diff-filter=AMT", *common,
               f"{base}...{head}").split(b"\0")
    binary = set()
    for entry in num:
        parts = entry.split(b"\t", 2)
        if len(parts) == 3 and parts[0] == b"-" and parts[1] == b"-":
            binary.add(parts[2].decode("utf-8", "surrogateescape"))
    return [(s, p, p in binary) for s, p in pairs]


def _added_lines(git_dir, base, head, path):
    """``[(line number in head, text)]`` of the lines base...head adds to ``path``."""
    patch = _git(git_dir, "diff", "--no-renames", "--no-ext-diff", "--no-textconv",
                 "--no-color", "-U0", f"{base}...{head}", "--",
                 f":(literal){path}").decode("utf-8", "replace")
    out, n, in_hunk = [], 0, False
    hunk = re.compile(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
    for line in patch.split("\n"):
        m = hunk.match(line)
        if m:
            n, in_hunk = int(m.group(1)), True
        elif in_hunk and line.startswith("+"):
            out.append((n, line[1:]))
            n += 1
    return out


def scan_range(git_dir, base, head):
    """``[(path, line, rule id, category)]`` for what base...head adds."""
    base, head = _commit(git_dir, base), _commit(git_dir, head)
    findings = []
    for _status, path, is_binary in _changed(git_dir, base, head):
        findings.extend((path, 0, rid, cat) for rid, cat in _line_rules(path))
        if is_binary:
            size = int(_git(git_dir, "cat-file", "-s", f"{head}:{path}").strip() or 0)
            if size > MAX_BLOB_BYTES:
                raise InputError("input-too-large")
            data = _git(git_dir, "cat-file", "blob", f"{head}:{path}")
            findings.extend((path, n, rid, cat)
                            for n, rid, cat in scan_text(data.decode("latin-1")))
            continue
        for n, text in _added_lines(git_dir, base, head, path):
            findings.extend((path, n, rid, cat) for rid, cat in _line_rules(text))
    return findings


def scan_files(files):
    findings = []
    for f in files:
        try:
            if os.path.getsize(f) > MAX_BLOB_BYTES:
                raise InputError("input-too-large")
            with open(f, "rb") as fh:
                data = fh.read()
        except OSError as exc:
            raise InputError("input-unreadable") from exc
        findings.extend((f, n, rid, cat) for n, rid, cat in scan_text(data.decode("latin-1")))
    return findings


def _label(path):
    # A path that itself matches a rule is not printed, so the match is not
    # echoed through the path either.
    return path if not list(_line_rules(path)) else "<path withheld: it matches a rule>"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--git-dir", default=".git")
    ap.add_argument("--base")
    ap.add_argument("--head")
    ap.add_argument("--files", nargs="+")
    try:
        args = ap.parse_args(argv)
    except SystemExit:
        print("public-lint: input-invalid", file=sys.stderr)
        return 2
    try:
        if args.files:
            if args.base or args.head:
                raise InputError("input-invalid")
            findings = scan_files(args.files)
        else:
            if args.base is None or args.head is None:
                raise InputError("input-invalid")
            findings = scan_range(args.git_dir, args.base, args.head)
    except InputError as exc:
        print(f"public-lint: {exc.args[0]}", file=sys.stderr)
        return 2
    for path, line, rid, cat in findings:
        print(f"{_label(path)}:{line}: {cat} ({rid})")
    if findings:
        print(f"public-lint: {len(findings)} finding(s). Remove the value; the line is "
              "not printed because it may be a live secret.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
