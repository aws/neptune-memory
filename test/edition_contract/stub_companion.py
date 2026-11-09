# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Stub edition companion implementing every EditionContext method.

It exists for the conformance suite in ``test_contract_suite.py``: each
method copies the ABC's signature and return annotation exactly and returns a
fixed value of that type. It loads no real plugin and has no side effects.

When a seam task adds a method to :class:`EditionContext`, it adds the same
method here; the suite fails until it does.

Other tests use :func:`installed` to run the core's edition-dependent paths
(a managed credentials file, the edition's broker variables) without a real
companion: :data:`MANAGED_CREDS` is a path the stub treats as managed.
"""
from __future__ import annotations

import contextlib
from typing import Any, Iterator, Mapping, Optional

from neptune_memory.plugins import EditionContext


class StubEditionContext(EditionContext):
    """Minimal conforming companion with fixed, typed return values."""

    # A companion declares the contract it implements (the loader refuses
    # one that inherits the core's value).
    contract_version = 6

    def credential_source(self) -> str:
        return "stub-credential-source"

    def credential_hint(self, profile: Optional[str] = None) -> str:
        return "stub-credential-hint"

    def refresh_credentials(self, task_description: Optional[str] = None
                            ) -> bool:
        return False

    #: Directory component that marks the stub's managed credentials file.
    MANAGED_DIR = ".example-managed-creds"

    def credential_sandbox(self, env: Mapping[str, str]) -> bool:
        return self.MANAGED_DIR in env.get("AWS_SHARED_CREDENTIALS_FILE", "")

    def credential_env(self) -> tuple[str, ...]:
        return ("EXAMPLE_CREDS_BROKER_URL",)

    def identity_preflight(self, credentials_ok: bool = True
                           ) -> dict[str, list[dict[str, Any]]]:
        return {"checks": [{"name": "stub_identity", "ok": True,
                            "detail": "stub"}],
                "human_steps": []}

    def extra_mcp_servers(self) -> dict[str, Any]:
        return {"stub": {"command": "true", "args": []}}

    def tool_catalog(self) -> dict[str, dict[str, Any]]:
        return {"example-mcp": {
            "key": "example-mcp",
            "display_name": "Example docs",
            "category": "docs",
            "command": "example-mcp",
            "args": [],
            "env_keys": {"EXAMPLE_MCP_READONLY": "true"},
            "read_tools": ["example_search"],
            "resolve_paths": ["~/.example/bin"],
            "auth": {"kind": "sso", "probe": ["resolves"],
                     "human_steps": [{"tool": "example-login",
                                      "command": "example-login --refresh",
                                      "why": "a person signs in"}]},
            "roles": ["primary", "researcher"],
        }}

    def host_tooling(self) -> dict[str, Any]:
        return {
            "bin_dirs": ["~/.example/bin"],
            "providers": [{"value": "example-idp", "label": "Example IdP",
                           "help": "the stub's provider"}],
            "default_provider": "example-idp",
            "checkout_layouts": ["src/Example"],
            "text": {"login_fix": "run example-login"},
            "discover_profile": lambda: "",
            "preflight": lambda mode, cfg: [],
            "ensure_credentials": lambda cfg, io: True,
            "create_checkout": lambda cfg, ws, io: True,
            "credentials_check": lambda cfg, root: {"ok": None,
                                              "detail": "stub: not checked"},
        }

    def agent_instructions(self) -> dict[str, str]:
        return {"create-graph#credentials": "Stub note: use example-login."}

    def app_extensions(self) -> dict[str, list[Any]]:
        return {"commands": [{"id": "example-command", "title": "Example"}],
                "skills": ["skills/example"],
                "routes": [{"method": "GET", "path": "/example",
                            "handler": lambda request: None}]}

    def host_session(self) -> Optional[dict[str, str]]:
        return {"key": "example-room/1", "source": "stub"}


#: A credentials file path the stub treats as edition-managed.
MANAGED_CREDS = f"/home/user/{StubEditionContext.MANAGED_DIR}/s1/creds"


@contextlib.contextmanager
def installed(ctx: Optional[EditionContext] = None
              ) -> Iterator[EditionContext]:
    """Make ``ctx`` (default: a new stub) this process's EditionContext."""
    from neptune_memory import plugins

    old = plugins._current
    plugins._current = ctx or StubEditionContext()
    try:
        yield plugins._current
    finally:
        plugins._current = old

