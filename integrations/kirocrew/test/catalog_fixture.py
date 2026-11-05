# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A neutral tool catalog for the public catalog tests (edition hooks v4, H1).

``nmcore.mcp_catalog`` reads its records from the edition of the app tree
(``EditionContext.tool_catalog()``). The public edition has none, and an
internal tree has its own, so a test that needs records installs this fixture
context instead: the same five shapes the interview has to handle (one key that
differs from its command, one record with two sign-in steps, one with a pinned
env value, one with an ambient pass-through and no read tools, one serving
every role), with made-up names.

Not a test module (no ``test_`` prefix): imported by the catalog tests.

@module catalog_fixture
"""

from __future__ import annotations

import copy

from nmcore import mcp_catalog

#: A sign-in step only a person can complete, spelled as a record spells it.
SSO = {
    "tool": "example-login",
    "command": "example-login --refresh",
    "why": "an interactive single sign-on; no process can do it for you",
}

#: A one-time, browser-only registration, the second step of one record.
BROWSER = {
    "tool": "browser",
    "command": "https://mail.example.com/register",
    "why": "one-time account registration, browser-only",
}


def _record(key, display_name, category, *, command=None, env_keys=None,
            read_tools=(), kind="sso", steps=(SSO,), roles=("primary",),
            resolve_paths=("~/.example/bin",)):
    return {
        "key": key,
        "display_name": display_name,
        "category": category,
        "command": command or key,
        "args": (),
        "env_keys": dict(env_keys or {}),
        "read_tools": tuple(read_tools),
        "resolve_paths": tuple(resolve_paths),
        "auth": {
            "kind": kind,
            "probe": ("resolves", "not-quarantined"),
            "human_steps": tuple(steps),
        },
        "roles": tuple(roles),
    }


#: The fixture table, in catalog order.
RECORDS = {
    "example-chat-mcp": _record(
        "example-chat-mcp", "Example chat", "comms",
        read_tools=("get_thread", "lookup_user", "search"),
        roles=("primary", "researcher", "librarian")),
    "example-mail-mcp": _record(
        "example-mail-mcp", "Example mail and calendar", "calendar",
        # Pinned off rather than merely unset, like a real mail server's writes.
        env_keys={"EXAMPLE_MAIL_ENABLE_WRITES": "false"},
        read_tools=("calendar_view", "email_read", "email_search"),
        kind="sso+browser", steps=(SSO, BROWSER),
        roles=("primary", "researcher")),
    "example-docs-mcp": _record(
        "example-docs-mcp", "Example documents", "docs",
        # The key and the command differ, which is why a record carries both.
        command="example-docs-mcp-server",
        read_tools=("docs_get", "docs_search"),
        roles=("primary", "researcher", "librarian", "writer")),
    "example-code-mcp": _record(
        "example-code-mcp", "Example code search", "code",
        env_keys={"EXAMPLE_CODE_USER": None},
        # Empty on purpose: nothing is auto-approved until the reads are known.
        read_tools=(),
        roles=("primary", "explorer", "reviewer")),
    "example-build-mcp": _record(
        "example-build-mcp", "Example build tools", "builder",
        read_tools=("BuildStatus", "PipelineDetails", "SearchCode"),
        kind="sso+token", roles=mcp_catalog.ROLES),
}


class FixtureContext:
    """The two EditionContext answers ``mcp_catalog`` reads."""

    def __init__(self, records=None, bin_dirs=()) -> None:
        self.records = copy.deepcopy(RECORDS if records is None else records)
        self.bin_dirs = list(bin_dirs)

    def tool_catalog(self) -> dict:
        return copy.deepcopy(self.records)

    def host_tooling(self) -> dict:
        return {"bin_dirs": list(self.bin_dirs)} if self.bin_dirs else {}


def use(monkeypatch, records=None, bin_dirs=()) -> FixtureContext:
    """Make ``mcp_catalog`` read ``records`` (default :data:`RECORDS`)."""
    ctx = FixtureContext(records, bin_dirs)
    monkeypatch.setattr(mcp_catalog, "_context", lambda: ctx)
    return ctx


def public(monkeypatch) -> FixtureContext:
    """The public edition's answers: no records, no install dirs."""
    return use(monkeypatch, records={})
