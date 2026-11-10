# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Where the MCP catalog's records come from (edition hooks v4, H1, task E2).

``nmcore.mcp_catalog`` serves ``EditionContext.tool_catalog()`` of the app
tree, and resolves bare commands through the records' ``resolve_paths`` and
``host_tooling()["bin_dirs"]``. The public edition answers ``{}``; these cases
pin that the module and the ``/mcp/servers`` routes still work then: nothing is
offered, resolved, declared or auto-approved from a table the module does not
have, a user's own servers go through the detected and custom paths, and an
edition that cannot load fails closed.

The route cases reuse ``test_mcp_servers.py``'s harness (its ``env`` fixture
and request helpers) rather than a copy.

Run: ``python3 -m pytest integrations/kirocrew/test/test_mcp_catalog_edition.py -q``

@module test_mcp_catalog_edition
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

import test_mcp_servers as servers  # noqa: E402  (also stubs aiohttp when absent)
from nmcore import mcp_catalog  # noqa: E402

import catalog_fixture  # noqa: E402


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    """An existing app data dir, isolated from the real one."""
    d = Path(os.path.realpath(tmp_path)) / "data"
    d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(d))
    return d


@pytest.fixture()
def fixture_catalog(monkeypatch):
    return catalog_fixture.use(monkeypatch)


#: test_mcp_servers.py's route harness, opt-in here (only the route cases).
env = pytest.fixture(name="env")(servers.env.__wrapped__)


def _install(bindir: Path, command: str) -> Path:
    exe = bindir / command
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    return exe


class TestTheEditionSuppliesTheRecords:
    """The records are ``EditionContext.tool_catalog()`` (edition hooks v4 H1).

    The public edition answers ``{}`` and the module must still work: nothing
    is offered, resolved, declared or auto-approved from a table it does not
    have, and a user's own servers go through the detected and custom paths.
    """

    def test_the_fixture_records_pass_the_core_validator(self):
        from nmcore import edition

        plugins = edition._plugins_of(edition.app_root())
        assert plugins.validate_tool_catalog(catalog_fixture.RECORDS) == []

    def test_the_public_edition_offers_no_catalog_server(self, data_dir, monkeypatch):
        catalog_fixture.public(monkeypatch)
        assert mcp_catalog.catalog() == {}
        assert mcp_catalog.resolve("example-chat-mcp") == ""
        assert mcp_catalog.probe_auth("example-chat-mcp")["checks"][0]["name"] == "known"
        assert mcp_catalog.select_for_project(["example-chat-mcp"]) == []
        assert mcp_catalog.select_for_agents(["example-chat-mcp"], ("NeptuneMemory",)) == []
        assert mcp_catalog._search_dirs() == ()

    def test_the_public_edition_prunes_every_key_it_cannot_describe(self, data_dir, monkeypatch):
        catalog_fixture.public(monkeypatch)
        assert mcp_catalog.prune_unresolvable(["example-chat-mcp"]) == ["example-chat-mcp"]

    def test_the_public_edition_resolves_a_detected_command_on_path_only(
            self, data_dir, tmp_path, monkeypatch):
        catalog_fixture.public(monkeypatch)
        exe = _install(Path(os.path.realpath(tmp_path)), "byo-mcp")
        monkeypatch.setattr(mcp_catalog.shutil, "which", lambda c: None)
        spec, why = mcp_catalog.detected_spec("byo-mcp", {"command": "byo-mcp"},
                                              ("NeptuneMemory",))
        assert spec is None and "does not resolve" in why
        monkeypatch.setattr(mcp_catalog.shutil, "which",
                            lambda c: str(exe) if c == "byo-mcp" else None)
        spec, why = mcp_catalog.detected_spec("byo-mcp", {"command": "byo-mcp"},
                                              ("NeptuneMemory",))
        assert why == "" and spec["entry"]["command"] == str(exe)
        assert spec["read_tools"] == []

    def test_search_dirs_are_record_dirs_then_host_bin_dirs_each_once(self, monkeypatch):
        records = {
            "example-chat-mcp": {**catalog_fixture.RECORDS["example-chat-mcp"],
                                 "resolve_paths": ("/opt/a", "/opt/b")},
            "example-docs-mcp": {**catalog_fixture.RECORDS["example-docs-mcp"],
                                 "resolve_paths": ("/opt/b",)},
        }
        catalog_fixture.use(monkeypatch, records, bin_dirs=("/opt/c", "/opt/a"))
        assert mcp_catalog._search_dirs() == ("/opt/a", "/opt/b", "/opt/c")

    def test_a_detected_bare_command_resolves_through_the_host_bin_dirs(
            self, data_dir, tmp_path, monkeypatch):
        d = Path(os.path.realpath(tmp_path)) / "hostbin"
        d.mkdir()
        exe = _install(d, "byo-mcp")
        monkeypatch.setattr(mcp_catalog.shutil, "which", lambda c: None)
        catalog_fixture.use(monkeypatch, {}, bin_dirs=(str(d),))
        spec, why = mcp_catalog.detected_spec("byo-mcp", {"command": "byo-mcp"},
                                              ("NeptuneMemory",))
        assert why == "" and spec["entry"]["command"] == str(exe)

    def test_an_edition_that_cannot_load_offers_nothing_and_says_so_once(
            self, data_dir, monkeypatch):
        """Fail closed: no fallback table, so nothing is auto-approved."""
        from nmcore import edition

        def broken():
            raise edition.EditionUnavailable("companion missing")

        logged = []
        monkeypatch.setattr(mcp_catalog, "_context", broken)
        monkeypatch.setattr(mcp_catalog, "log", logged.append)
        monkeypatch.setattr(mcp_catalog, "_reported", set())
        assert mcp_catalog.catalog() == {}
        assert mcp_catalog.catalog() == {}
        assert mcp_catalog.select_for_agents(["example-chat-mcp"], ("NeptuneMemory",)) == []
        hits = [line for line in logged if "companion missing" in line]
        assert len(hits) == 1, logged
        assert "tool_catalog" in hits[0]

    def test_a_non_dict_answer_is_no_records(self, data_dir, monkeypatch):
        catalog_fixture.use(monkeypatch)
        monkeypatch.setattr(mcp_catalog._context(), "tool_catalog", lambda: ["x"])
        assert mcp_catalog.catalog() == {}

    def test_each_read_gets_a_fresh_answer(self, data_dir, fixture_catalog):
        """The context's answer is read per call, so a test or a reloaded
        edition is seen at once, and a caller's edit never reaches the next."""
        fixture_catalog.records.pop("example-chat-mcp")
        assert "example-chat-mcp" not in mcp_catalog.catalog()


class TestThePublicEdition:
    """The public edition has no catalog records (``tool_catalog() == {}``).

    The interview must still work: it lists what the host already declares and
    what the user adds by command, wires them on request, gates on nothing it
    cannot know and auto-approves none of it.
    """

    @pytest.fixture(autouse=True)
    def public_edition(self, env, monkeypatch):
        monkeypatch.setattr(servers.routes, "_catalog", mcp_catalog)
        catalog_fixture.public(monkeypatch)

    def test_only_detected_servers_are_listed(self, env):
        servers._seed_host(env, crew={"wiki-docs-mcp": {"command": "/bin/sh"}})
        body = servers._get()
        assert body["tiers"]["catalog"] == []
        assert [r["key"] for r in body["tiers"]["detected"]] == ["wiki-docs-mcp"]
        assert body["blocking"] == [] and body["advisory"] == []

    def test_a_detected_server_is_selected_and_wired_with_no_read_tool(self, env):
        servers._seed_host(env, crew={"wiki-docs-mcp": {"command": "/bin/sh"}})
        status, body = servers._post(select=["wiki-docs-mcp"])
        assert status == 200, body
        assert body["selected"] == ["wiki-docs-mcp"]
        assert body["wired"] == ["wiki-docs-mcp"]
        assert env.calls.installed == [["wiki-docs-mcp"]]
        row = servers._row(servers._get(), "detected", "wiki-docs-mcp")
        assert row["read_tools"] == [] and row["attached"] is True

    def test_a_name_no_one_declares_is_rejected_not_invented(self, env):
        _status, body = servers._post(select=["example-chat-mcp"])
        assert body["selected"] == []
        assert [r["key"] for r in body["rejected"]] == ["example-chat-mcp"]

    def test_a_user_added_server_is_registered_with_nothing_auto_approved(
            self, env, monkeypatch):
        # Scripted probe, as in the custom-route tests above: what is under
        # test is the route on the public edition, not a process spawn.
        monkeypatch.setattr(mcp_catalog, "probe_command", lambda command, args=(): {
            "started": True, "tools": ["read_thing"], "error": ""})
        status, body = servers._custom(name="stub-mcp", command=servers._stub_server(env))
        assert status == 200, body
        assert body["read_tools"] == []
        assert "stub-mcp" in servers._crew_servers(env)
        assert servers._row(servers._get(), "detected", "stub-mcp")["read_tools"] == []
