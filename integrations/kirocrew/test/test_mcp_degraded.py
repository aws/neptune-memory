# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""GET /mcp/servers ``degraded``: an empty catalog is normal on the public edition.

The tool catalog comes from ``EditionContext.tool_catalog()`` (edition hooks
v4, H1), which is ``{}`` on the public edition. The route used to say
"nmcore.mcp_catalog is unavailable" whenever the table was empty, so every
public install showed a warning about a module that was fine. It warns now
only when the module is missing or the app tree's edition failed to load,
and then names the load error (E3).

@module test_mcp_degraded
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import types
from pathlib import Path

import pytest

APP_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_ROOT))

# aiohttp ships only inside the gateway's own venv; the handler uses three
# names from it (the same stub as test_mcp_servers.py).
try:  # pragma: no cover — depends on the interpreter running the suite
    from aiohttp import web as _web  # noqa: F401
except ImportError:  # pragma: no cover
    _stub = types.ModuleType("aiohttp.web")

    class _StubResponse:
        def __init__(self, *, text: str = "", status: int = 200) -> None:
            self.text = text
            self.status = status
            self.content_type = "application/json"

    def _stub_json_response(payload, status: int = 200):
        return _StubResponse(text=json.dumps(payload), status=status)

    _stub.Response = _StubResponse
    _stub.Request = object
    _stub.json_response = _stub_json_response
    _pkg = types.ModuleType("aiohttp")
    _pkg.web = _stub
    sys.modules.setdefault("aiohttp", _pkg)
    sys.modules.setdefault("aiohttp.web", _stub)

import nmcore  # noqa: E402
from nmcore import edition  # noqa: E402

from backend import routes  # noqa: E402

UNAVAILABLE = "nmcore.mcp_catalog is unavailable — the known servers cannot be listed"


class _Ctx:
    name = nmcore.APP_NAME
    data_dir = None
    config: dict = {}
    logger = None
    health = None


class _Req:
    query: dict = {}

    async def json(self):
        raise ValueError("no body")


def _get() -> dict:
    resp = asyncio.run(routes.get_mcp_servers(_Req(), _Ctx()))
    assert resp.status == 200, resp.text
    return json.loads(resp.text)


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    """HOME, KIROCREW_HOME and the data dir under tmp; an empty catalog module."""
    home = Path(os.path.realpath(tmp_path)) / "home"
    crew = home / ".kiro" / "crew"
    data = crew / "apps" / nmcore.APP_NAME / "data"
    data.mkdir(parents=True)
    (home / ".kiro" / "agents").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("KIROCREW_HOME", str(crew))
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(data))
    monkeypatch.setattr(routes, "_catalog", types.SimpleNamespace(
        catalog=lambda: {}, probe_auth=lambda key: {}, detected=lambda known=None: []))


def test_an_empty_catalog_on_a_loaded_edition_is_not_degraded(monkeypatch):
    """The public edition: the edition loads and offers no catalog server."""
    monkeypatch.setattr(edition, "tree_context", lambda *a, **k: object())
    body = _get()
    assert body["ok"] is True
    assert body["tiers"]["catalog"] == []
    assert body["degraded"] == []


def test_an_edition_that_fails_to_load_is_named(monkeypatch):
    def broken(*a, **k):
        raise edition.EditionUnavailable("contract_version 3 != 4")

    monkeypatch.setattr(edition, "tree_context", broken)
    body = _get()
    assert body["degraded"] == [
        "the edition did not load — the known servers cannot be listed "
        "(EditionUnavailable: contract_version 3 != 4)"
    ]


def test_a_missing_catalog_module_still_says_so(monkeypatch):
    monkeypatch.setattr(edition, "tree_context",
                        lambda *a, **k: pytest.fail("not consulted without the module"))
    monkeypatch.setattr(routes, "_catalog", None)
    assert _get()["degraded"] == [UNAVAILABLE]
