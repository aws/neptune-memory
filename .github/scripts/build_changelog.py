#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Release CHANGELOG builder: release notes from merged PRs' ``CHANGELOG:``
fields and authors, as a workflow artifact only (design 5.8, 7.7; R9).

The release job fetches the merged PRs with a read-only token
(``contents: read``) and passes them to this script as a JSON array; the
script writes the notes to ``--out`` (uploaded as the artifact) or stdout.
It never writes the repository, runs no git and makes no network call: the
releasing maintainer commits the file in a release PR they open from their
own linked account, so the release PR's normal checks run (design 5.8).

Input: a JSON array of pull-request objects as the GitHub REST API returns
them; the fields read are ``number`` (int), ``user.login``, ``body``,
``labels[].name`` and ``merged_at`` (ISO 8601). Each PR contributes one
line, ``- <field> (#<number>, @<login>)``, ordered by ``merged_at`` then
number. A PR with the ``no-changelog`` label contributes nothing. A merged
PR with no usable field and no label means the hosted check was bypassed,
so the build fails and names the PRs rather than publish incomplete notes.
The field is parsed by ``changelog_field.field_value``, the same rule the
PR check applies.

Exit codes: 0 written, 1 a merged PR has no field and no label (PR numbers
on stdout, nothing written), 2 the input is unreadable or malformed
(``input-invalid`` on stderr, nothing written).

Usage::

    build_changelog.py --prs merged.json --version 1.2.0 [--out CHANGELOG.md]

Standard library only.
"""

import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import changelog_field  # noqa: E402

# GitHub logins: 1-39 alphanumerics or single inner hyphens; app accounts
# carry a "[bot]" suffix.
_LOGIN_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}(?:\[bot\])?")
_VERSION_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+-]{0,63}")


class InputError(Exception):
    """Malformed input."""


def _entry(pr):
    if not isinstance(pr, dict):
        raise InputError("pr")
    number, user = pr.get("number"), pr.get("user")
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise InputError("number")
    login = user.get("login") if isinstance(user, dict) else None
    if not isinstance(login, str) or not _LOGIN_RE.fullmatch(login):
        raise InputError("login")
    merged_at = pr.get("merged_at")
    if not isinstance(merged_at, str):
        raise InputError("merged_at")
    try:
        labels = changelog_field.labels_of(pr)
    except ValueError as exc:
        raise InputError("labels") from exc
    body = pr.get("body")
    if body is not None and not isinstance(body, str):
        raise InputError("body")
    return number, login, merged_at, labels, body


def build(prs, version):
    """``(notes text, [PR numbers missing a field])``."""
    if not isinstance(prs, list):
        raise InputError("prs")
    lines, missing = [], []
    for number, login, merged_at, labels, body in sorted(
            (_entry(pr) for pr in prs), key=lambda e: (e[2], e[0])):
        if changelog_field.LABEL in labels:
            continue
        try:
            value = changelog_field.field_value(body)
        except changelog_field.NoField:
            missing.append(number)
            continue
        lines.append(f"- {value} (#{number}, @{login})\n")
    return f"## {version}\n\n" + "".join(lines), missing


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--prs", required=True)
    ap.add_argument("--version", required=True)
    ap.add_argument("--out")
    try:
        args = ap.parse_args(argv)
        if not _VERSION_RE.fullmatch(args.version):
            raise InputError("version")
        with open(args.prs, encoding="utf-8") as fh:
            prs = json.load(fh)
        text, missing = build(prs, args.version)
    except (SystemExit, OSError, ValueError, InputError):
        print("build-changelog: input-invalid", file=sys.stderr)
        return 2
    if missing:
        print("build-changelog: merged PRs with no CHANGELOG line and no "
              f"{changelog_field.LABEL} label: " + ", ".join(f"#{n}" for n in missing))
        return 1
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
