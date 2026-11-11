#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Hosted CHANGELOG check: a PR's ``CHANGELOG:`` field must be filled unless
the ``no-changelog`` label, applied by a maintainer, is on the PR (design
5.8, 7.7; R9).

The PR template carries a ``CHANGELOG:`` field. At release,
``build_changelog.py`` turns each merged PR's field into one line of the
public ``CHANGELOG.md`` with the author's handle, so the contributor writes
the line and no maintainer pushes to their branch (a push would dismiss the
approval; design 5.8).

The field's value is the text after ``CHANGELOG:`` on its line or, when that
is empty, the first non-blank line after it before the next heading, without
a leading list marker (``- ``, ``* ``, ``+ ``). HTML
comments are removed first, so the template's hints never count, and a field
inside a comment is not a field. The field fails when it is

- missing, or present more than once (which line would ship is ambiguous);
- empty after comments are removed;
- a placeholder: ``none``, ``n/a`` or ``na``, alone or followed by a reason
  (``none, docs only``), or only dashes: a PR with no user-visible change says so
  with the label, which counts only when a maintainer applied it;
- longer than ``MAX_LENGTH`` characters (one line, not a description).

The label name is matched exactly, and only the label exempts: ``none``
and similar placeholders in the field never do. GitHub lets users with
triage access add labels, and triage is not a maintainer, so the label
counts only when the user who applied it has ``write``, ``maintain`` or
``admin`` permission on the repository (owner decision, wave 6-2 fixes).
The applier is the actor of the label's ``labeled`` event: the event's
``sender`` when this run was triggered by that ``labeled`` event, else the
most recent ``labeled`` issue event for the label. Their permission is the
``role_name`` the collaborator-permission API returns. Anything that
cannot be determined (no token, an API error, no ``labeled`` event, a role
outside those three) fails closed. A filled field needs no lookup.

Input is the ``pull_request`` webhook event the workflow receives
(``$GITHUB_EVENT_PATH``): ``pull_request.number``, ``pull_request.body``,
``pull_request.labels[].name``, and ``action``, ``label.name`` and
``sender.login`` when present. The label lookups read the REST API at
``$GITHUB_API_URL`` (https only) for ``$GITHUB_REPOSITORY`` with
``$GITHUB_TOKEN`` (the job token; read access is enough), only when the
field is not filled and the label is on the PR.

Exit codes: 0 pass, 1 the field is not filled and no trusted label is set
(including a label applied by a user without write access), 2 the event
could not be read (``event-invalid`` on stderr) or the label's applier or
their permission could not be determined (``label-unverified`` on stderr).

Usage::

    changelog_field.py --event "$GITHUB_EVENT_PATH"

Standard library only.
"""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

FIELD = "CHANGELOG:"
LABEL = "no-changelog"
MAX_LENGTH = 300
# Repository roles whose holder may exempt a PR with the label. Default deny:
# any other role, including a custom one, does not count.
TRUSTED_ROLES = frozenset({"write", "maintain", "admin"})
# Issue-event pages read before giving up (100 events a page).
MAX_EVENT_PAGES = 30

_COMMENT_RE = re.compile(r"<!--.*?(?:-->|\Z)", re.S)
# A placeholder is a placeholder word on its own, or one followed by any
# non-word continuation ("none, docs only", "N/A: tests", "none (docs)",
# "None - docs", "none!", "N/A?", "None-", "none..."). Only two continuations
# make a real line (T166): a following word ("None of the APIs changed") and a
# compound ("NA-compatible build"). A word character straight after the
# placeholder word ("Nonexistent", "NAT") never matches the placeholder at all.
# Listing the accepted shapes, not the rejected separators, keeps every other
# punctuation variant rejected (wave 7 review L2).
_PLACEHOLDER_RE = re.compile(
    r"(?i)(?:none|n/?a)(?:(?!\s*\w|-\w)\W.*)?|-+",
    re.S)
# A list marker the contributor may put before the line; not part of it.
_BULLET_RE = re.compile(r"[-*+]\s+")


class NoField(Exception):
    """The body has no usable field; ``args[0]`` says why."""


def field_value(body):
    """The field's value in ``body`` (stripped, single-spaced), or raise
    ``NoField``."""
    text = _COMMENT_RE.sub("", (body or "").replace("\r\n", "\n").replace("\r", "\n"))
    lines = text.split("\n")
    at = [i for i, ln in enumerate(lines) if ln.strip().startswith(FIELD)]
    if not at:
        raise NoField("the PR body has no CHANGELOG: field")
    if len(at) > 1:
        raise NoField("the PR body has more than one CHANGELOG: field")
    i = at[0]
    value = lines[i].strip()[len(FIELD):].strip()
    if not value:
        for ln in lines[i + 1:]:
            s = ln.strip()
            if s.startswith("#"):
                break
            if s:
                value = s
                break
    value = " ".join(value.split())
    bullet = _BULLET_RE.match(value)
    if bullet:
        value = value[bullet.end():]
    if not value:
        raise NoField("the CHANGELOG: field is empty")
    if _PLACEHOLDER_RE.fullmatch(value):
        raise NoField("the CHANGELOG: field is a placeholder")
    if len(value) > MAX_LENGTH:
        raise NoField(f"the CHANGELOG: field is longer than {MAX_LENGTH} characters")
    return value


def labels_of(pr):
    names = []
    for label in pr.get("labels") or []:
        if not isinstance(label, dict) or not isinstance(label.get("name"), str):
            raise ValueError("label")
        names.append(label["name"])
    return names


# GitHub logins: 1-39 alphanumerics or single inner hyphens; app accounts
# carry a "[bot]" suffix.
_LOGIN_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}(?:\[bot\])?")
_REPO_RE = re.compile(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}")


class Unverified(Exception):
    """The label's applier or their permission is unknown; fail closed."""


class Forbidden(Exception):
    """The label was applied by a user without write access."""


def _fetch_json(path):
    """``(status, parsed body)`` for a GET of ``path`` on the REST API."""
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    token = os.environ.get("GITHUB_TOKEN", "")
    if not api.startswith("https://") or not token:
        raise Unverified("no https API URL or no token")
    req = urllib.request.Request(api.rstrip("/") + path, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "nm-changelog-field",
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except (OSError, ValueError) as exc:
        raise Unverified("API call failed") from exc


def _login(value):
    if not isinstance(value, str) or not _LOGIN_RE.fullmatch(value):
        raise Unverified("no valid login")
    return value


def label_actor(event, repo, number, fetch):
    """Login of the user who applied the label now on the PR."""
    label = event.get("label")
    if event.get("action") == "labeled" and isinstance(label, dict) \
            and label.get("name") == LABEL:
        sender = event.get("sender")
        return _login(sender.get("login") if isinstance(sender, dict) else None)
    actor = None
    for page in range(1, MAX_EVENT_PAGES + 1):
        status, events = fetch(f"/repos/{repo}/issues/{number}/events?per_page=100&page={page}")
        if status != 200 or not isinstance(events, list):
            raise Unverified("issue events unreadable")
        for ev in events:
            if not isinstance(ev, dict):
                raise Unverified("issue event malformed")
            lab = ev.get("label")
            if ev.get("event") == "labeled" and isinstance(lab, dict) and lab.get("name") == LABEL:
                who = ev.get("actor")
                actor = who.get("login") if isinstance(who, dict) else None
        if len(events) < 100:
            return _login(actor)
    raise Unverified("too many issue events")


def check_label_applier(event, pr, fetch):
    """Raise unless the label's applier has write, maintain or admin."""
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    number = pr.get("number")
    if not _REPO_RE.fullmatch(repo) or ".." in repo:
        raise Unverified("no repository")
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise Unverified("no PR number")
    login = label_actor(event, repo, number, fetch)
    status, perm = fetch(f"/repos/{repo}/collaborators/{urllib.parse.quote(login, safe='')}/permission")
    if status == 404:
        raise Forbidden(login)
    if status != 200 or not isinstance(perm, dict):
        raise Unverified("permission unreadable")
    role = perm.get("role_name")
    if not isinstance(role, str):
        raise Unverified("no role_name")
    if role not in TRUSTED_ROLES:
        raise Forbidden(login)
    return login, role


def check(pr, event=None, fetch=None):
    """``(ok, message)`` for a ``pull_request`` object. A filled field passes;
    otherwise the label passes only when its applier has write access.
    Raises ``Unverified`` when that cannot be determined."""
    body = pr.get("body")
    if body is not None and not isinstance(body, str):
        raise ValueError("body")
    labels = labels_of(pr)
    try:
        return True, f"CHANGELOG line: {field_value(body)}"
    except NoField as exc:
        reason = exc.args[0]
    hint = (f"Fill the CHANGELOG: line of the PR description with one line for the "
            f"release notes, or ask a maintainer to apply the {LABEL} label if the "
            f"change is not user-visible.")
    if LABEL not in labels:
        return False, f"{reason}. {hint}"
    try:
        login, role = check_label_applier(event or {}, pr, fetch or _fetch_json)
    except Forbidden as exc:
        return False, (f"{reason}, and the {LABEL} label was applied by @{exc.args[0]}, who "
                       f"does not have write access, so it does not exempt the PR. {hint}")
    return True, f"the {LABEL} label was applied by @{login} ({role})"


def _load_event(path):
    try:
        with open(path, encoding="utf-8") as fh:
            event = json.load(fh)
        pr = event["pull_request"]
        if not isinstance(pr, dict):
            raise TypeError
        return event, pr
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError("event") from exc


def main(argv=None, fetch=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--event", required=True)
    try:
        args = ap.parse_args(argv)
    except SystemExit:
        print("changelog-field: event-invalid", file=sys.stderr)
        return 2
    try:
        event, pr = _load_event(args.event)
        ok, message = check(pr, event, fetch)
    except ValueError:
        print("changelog-field: event-invalid", file=sys.stderr)
        return 2
    except Unverified:
        print(f"changelog-field: label-unverified. Who applied the {LABEL} label, or their "
              f"repository permission, could not be determined, so it does not exempt the PR.",
              file=sys.stderr)
        return 2
    print(message)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
