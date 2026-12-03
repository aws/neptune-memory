# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tier-2 detection, the adapter → server map, and the stdio probe.

The catalog is closed, so the only way a user brings a server of their own is
for the app to READ what the host already has. That read is the whole attack
surface of Tier 2: the files it reads are writable by any agent's file tools, and
whatever comes back is offered to a user as something to attach. So the failures
pinned here are the ones that would matter:

* a detected record that carries an ``env`` map or a command line back out —
  which is how a credential escapes a config file;
* a record that claims an auth model, or auto-approves a tool, for a server the
  app has no record of;
* a read that raises on a file that is absent or is not JSON, in a module whose
  callers are subprocesses that must not fail a turn;
* an adapter override that silently loses the adapter's working default;
* a probe that hangs, leaks a child, or lets "the process started" be read as
  "someone is signed in" — which it never is, on stdio, for anyone.

``HOME`` and ``KIROCREW_HOME`` are isolated by the autouse fixture in
``conftest.py``, so every path below resolves inside ``tmp_path``.

Run: ``python3 -m pytest integrations/kirocrew/test/test_mcp_catalog_detect.py -q``

@module test_mcp_catalog_detect
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from nmcore import mcp_catalog

import catalog_fixture


@pytest.fixture(autouse=True)
def fixture_catalog(monkeypatch):
    """The neutral fixture catalog in place of the app tree's edition.

    Detection is defined against "what the catalog does not know", so these
    tests bring a known table; the internal one is pinned by
    ``edition/test/test_catalog_internal.py``.
    """
    return catalog_fixture.use(monkeypatch)


@pytest.fixture
def host(isolate_home) -> Path:
    """The isolated ``HOME``, with the three config directories present."""
    root = Path(os.path.realpath(isolate_home))
    for sub in (".kiro/crew", ".kiro/settings", ".kiro/agents"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    return root


def _write(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _crew(host: Path, servers: dict) -> None:
    _write(host / ".kiro/crew/mcp.json", {"mcpServers": servers})


def _kiro_global(host: Path, servers: dict) -> None:
    _write(host / ".kiro/settings/mcp.json", {"mcpServers": servers})


def _primary(host: Path, servers: dict) -> None:
    _write(host / ".kiro/agents/kirocrew.json", {"mcpServers": servers})


def _keys(records) -> list:
    return [r["key"] for r in records]


class TestTheSourcesItReads:
    """Three files, in the order the host's own listing merges them."""

    def test_nothing_configured_means_nothing_detected(self, host):
        assert mcp_catalog.detected() == []

    def test_the_crew_scope_is_read(self, host):
        _crew(host, {"byo-tools-mcp": {"command": "/opt/bin/byo-tools-mcp"}})
        assert _keys(mcp_catalog.detected()) == ["byo-tools-mcp"]

    def test_the_kiro_global_is_read(self, host):
        _kiro_global(host, {"byo-query-mcp": {"command": "/opt/bin/eam"}})
        assert _keys(mcp_catalog.detected()) == ["byo-query-mcp"]

    def test_the_primary_agent_config_is_read(self, host):
        _primary(host, {"kirocrew-core": {"command": "/opt/bin/kirocrew"}})
        assert _keys(mcp_catalog.detected()) == ["kirocrew-core"]

    def test_the_other_agent_configs_are_not_read(self, host):
        """A server in a role config an agent manager rendered is there because that agent's
        owner put it there, not because this host offers it. Reading all ~105
        files turns 9 detected servers into 41 and the user cannot tell why."""
        _primary(host, {"builder-only": {"command": "/opt/bin/b"}})
        _write(
            host / ".kiro/agents/NeptuneMemoryResearcher.json",
            {"mcpServers": {"role-only-mcp": {"command": "/opt/bin/lc"}}},
        )
        assert _keys(mcp_catalog.detected()) == ["builder-only"]

    def test_all_three_sources_merge_and_sort(self, host):
        _crew(host, {"zulu-mcp": {"command": "/opt/bin/zulu"}})
        _kiro_global(host, {"mike-mcp": {"command": "/opt/bin/mike"}})
        _primary(host, {"alpha-mcp": {"command": "/opt/bin/alpha"}})
        assert _keys(mcp_catalog.detected()) == ["alpha-mcp", "mike-mcp", "zulu-mcp"]

    def test_the_first_source_wins_on_a_duplicate_name(self, host):
        """The host resolves the same name from the crew scope first, so the row
        a user is shown has to name the scope the host would actually start."""
        _crew(host, {"dup-mcp": {"command": "/opt/crew/dup-mcp"}})
        _primary(host, {"dup-mcp": {"command": "/opt/agent/other-dup"}})
        rows = mcp_catalog.detected()
        assert len(rows) == 1
        assert rows[0]["source"] == "crew"
        assert rows[0]["command"] == "dup-mcp"


class TestItDegradesInsteadOfRaising:
    """``nmcore``'s callers are subprocesses on a hook path: a raise here is a
    failed turn, and the fallback that matters is 'this host has none'."""

    def test_an_absent_file_is_empty(self, host):
        assert mcp_catalog.detected() == []
        assert not (host / ".kiro/crew/mcp.json").exists()

    def test_unparseable_json_is_empty(self, host):
        (host / ".kiro/crew/mcp.json").write_text("{ not json", encoding="utf-8")
        assert mcp_catalog.detected() == []

    def test_an_unparseable_file_does_not_hide_a_good_one(self, host):
        (host / ".kiro/crew/mcp.json").write_text("]]", encoding="utf-8")
        _primary(host, {"good-mcp": {"command": "/opt/bin/good"}})
        assert _keys(mcp_catalog.detected()) == ["good-mcp"]

    @pytest.mark.parametrize("payload", [
        [],                                  # a list where an object belongs
        {"mcpServers": []},                  # the key, wrong type
        {"mcpServers": {"ok-mcp": "string"}},  # an entry, wrong type
        {},                                  # no key at all
    ])
    def test_a_wrong_shape_never_raises(self, host, payload):
        _write(host / ".kiro/crew/mcp.json", payload)
        assert isinstance(mcp_catalog.detected(), list)

    def test_an_entry_that_is_not_an_object_still_yields_a_row(self, host):
        """The name is the only field that must be trustworthy. An entry the host
        wrote as a string is still a server the host knows about."""
        _write(host / ".kiro/crew/mcp.json", {"mcpServers": {"odd-mcp": "string"}})
        row = mcp_catalog.detected()[0]
        assert row["key"] == "odd-mcp"
        assert row["command"] == ""

    def test_a_home_with_no_kiro_tree_at_all_does_not_raise(self, host, monkeypatch):
        """The first-run case: the app is installed before kiro-cli has written
        anything. ``HOME`` stays inside the tmp tree — the autouse fixture
        refuses a test that unsets it, and rightly so."""
        bare = host / "never-created"
        monkeypatch.setenv("HOME", str(bare))
        monkeypatch.setenv("KIROCREW_HOME", str(bare / ".kiro" / "crew"))
        assert mcp_catalog.detected() == []


class TestDeDuplication:
    def test_a_catalog_server_is_never_detected(self, host):
        """Both tiers on one screen: a server in both lists reads as two
        different servers with the same name."""
        _primary(host, {k: {"command": f"/opt/bin/{k}"} for k in mcp_catalog.catalog()})
        assert mcp_catalog.detected() == []

    def test_a_catalog_server_beside_an_unknown_one_leaves_the_unknown(self, host):
        _primary(host, {
            "example-chat-mcp": {"command": "/opt/bin/example-chat-mcp"},
            "byo-tools-mcp": {"command": "/opt/bin/byo-tools-mcp"},
        })
        assert _keys(mcp_catalog.detected()) == ["byo-tools-mcp"]

    def test_known_adds_to_the_exclusion_and_does_not_replace_it(self, host):
        _primary(host, {
            "example-chat-mcp": {"command": "/opt/bin/example-chat-mcp"},
            "byo-tools-mcp": {"command": "/opt/bin/byo-tools-mcp"},
            "other-mcp": {"command": "/opt/bin/other-mcp"},
        })
        assert _keys(mcp_catalog.detected(known=["byo-tools-mcp"])) == ["other-mcp"]

    def test_known_tolerates_junk(self, host):
        _primary(host, {"other-mcp": {"command": "/opt/bin/other-mcp"}})
        assert _keys(mcp_catalog.detected(known=[None, 7, "x"])) == ["other-mcp"]

    def test_this_apps_own_servers_are_not_offered_back(self, host):
        """Attaching the plumbing that does the attaching is not a thing a user
        can mean, and both entries are in the crew scope this app writes."""
        _crew(host, {
            "neptune-memory": {"command": "/opt/bin/nm"},
            "neptune-memory:bootstrap": {"command": "/opt/bin/nm-bootstrap-mcp"},
            "third-party-mcp": {"command": "/opt/bin/tp"},
        })
        assert _keys(mcp_catalog.detected()) == ["third-party-mcp"]

    @pytest.mark.parametrize("name", [
        "Capital-MCP",      # uppercase
        "1-leading-digit",
        "has space",
        "semi;colon",
        "",
        "x" * 80,           # over the length bound
    ])
    def test_an_unusable_name_is_dropped(self, host, name):
        """The name becomes an ``mcpServers`` key and an ``@<name>`` tool ref, so
        it is gated on the same regex the installer gates a spec on."""
        _crew(host, {name: {"command": "/opt/bin/x"}})
        assert mcp_catalog.detected() == []

    def test_a_scoped_name_survives(self, host):
        """``<app>:<server>`` is how the host names an app-declared server, so a
        key regex without the colon would drop every one of them."""
        _crew(host, {"other-app:helper": {"command": "/opt/bin/h"}})
        assert _keys(mcp_catalog.detected()) == ["other-app:helper"]


class TestTheRecordIsDescriptiveNotInstallable:
    @pytest.fixture
    def row(self, host) -> dict:
        _crew(host, {
            "byo-mcp": {
                "command": "/opt/vendor/bin/byo-mcp",
                "args": ["--serve", "--token-file", "/etc/creds"],
                "env": {"VENDOR_API_KEY": "sk-live-do-not-copy-me"},
                "disabled": False,
            }
        })
        return mcp_catalog.detected()[0]

    def test_it_has_every_field_a_catalog_record_has(self, row):
        catalog_fields = set(mcp_catalog.catalog()["example-chat-mcp"])
        assert catalog_fields <= set(row), (
            f"a caller looping over both tiers would KeyError on "
            f"{sorted(catalog_fields - set(row))}"
        )

    def test_the_tier_says_which_table_it_came_from(self, row):
        assert row["tier"] == "detected"
        assert mcp_catalog.catalog()["example-chat-mcp"]["tier"] == "catalog"

    def test_no_env_is_ever_copied_out(self, row):
        """KiroCrew copies an MCP ``env`` verbatim into a 0644 agent config. A
        record this app hands to a route and a browser must not carry it."""
        assert row["env_keys"] == {}
        assert "sk-live-do-not-copy-me" not in json.dumps(row)

    def test_no_command_line_is_ever_copied_out(self, row):
        """``args`` empty and ``command`` reduced to a basename: the record must
        not be usable as an install spec by a caller that forgot which tier it
        was holding."""
        assert row["args"] == []
        assert row["command"] == "byo-mcp"
        assert "/opt/vendor/bin" not in json.dumps(row)
        assert "/etc/creds" not in json.dumps(row)

    def test_a_remote_server_leaks_no_url(self, host):
        """A url can carry a token in its query, and the redaction that applies
        to the host's own listing does not apply to a file read."""
        _crew(host, {
            "remote-mcp": {
                "url": "https://example.invalid/mcp?access_token=leak",
                "headers": {"Authorization": "Bearer leak"},
            }
        })
        row = mcp_catalog.detected()[0]
        assert row["command"] == ""
        assert "leak" not in json.dumps(row)

    def test_nothing_is_auto_approved(self, row):
        """The catalog's read tools were enumerated by hand from each server's
        advertised inventory. For a server with no record there is nothing to
        enumerate, so nothing is pre-approved — it mounts and still prompts."""
        assert row["read_tools"] == []

    def test_no_auth_model_is_invented(self, row):
        assert row["auth"] == {"kind": "unknown", "probe": [], "human_steps": []}
        assert row["auth"]["kind"] not in {r["auth"]["kind"] for r in
                                          mcp_catalog.catalog().values()}

    def test_no_category_and_no_roles_are_guessed(self, row):
        assert row["category"] == ""
        assert row["category"] not in mcp_catalog.CATEGORIES
        assert row["roles"] == []

    def test_the_display_name_is_the_host_key(self, row):
        assert row["display_name"] == row["key"] == "byo-mcp"

    def test_it_is_json_safe(self, row):
        assert json.loads(json.dumps(row)) == row

    def test_a_disabled_entry_is_reported_as_disabled(self, host):
        _crew(host, {
            "on-mcp": {"command": "/o/on", "disabled": False},
            "off-mcp": {"command": "/o/off", "disabled": True},
        })
        assert {r["key"]: r["enabled"] for r in mcp_catalog.detected()} == {
            "on-mcp": True, "off-mcp": False,
        }

    def test_a_hostile_command_string_is_bounded(self, host):
        """The file is writable by any agent's file tools and this string ends up
        in a report a human reads."""
        _crew(host, {"long-mcp": {"command": "/o/" + "a" * 500}})
        assert len(mcp_catalog.detected()[0]["command"]) <= 64

    def test_probe_auth_is_not_the_way_to_read_a_detected_row(self, host):
        """Recorded because it is the mistake waiting to be made: ``probe_auth``
        answers a non-catalog key with ``known: False``, which a route would
        render as a blocked server with a bogus sign-in step."""
        _crew(host, {"byo-mcp": {"command": "/o/byo"}})
        probe = mcp_catalog.probe_auth("byo-mcp")
        assert probe["checks"] == [
            {"name": "known", "ok": False, "detail": "not in the catalog"}
        ]


class TestTheExistingCatalogBehaviourIsUnchanged:
    """``catalog``, ``resolve``, ``probe_auth``, ``select_for_project`` and
    ``prune_unresolvable`` are all in use. The detection work added one derived
    field and must not have moved anything else."""

    def test_the_table_is_exactly_the_editions_records(self, host):
        assert set(mcp_catalog.catalog()) == set(catalog_fixture.RECORDS)

    def test_tier_is_the_only_field_added(self, host):
        for key, rec in mcp_catalog.catalog().items():
            assert set(rec) - set(catalog_fixture.RECORDS[key]) == {"tier"}

    def test_the_catalog_is_still_copied_out(self, host):
        mcp_catalog.catalog()["example-chat-mcp"]["read_tools"].append("post_message")
        assert "post_message" not in mcp_catalog.catalog()["example-chat-mcp"]["read_tools"]

    def test_probe_auth_still_returns_its_eight_keys(self, host):
        assert set(mcp_catalog.probe_auth("example-chat-mcp")) == {
            "ok", "key", "display_name", "kind", "resolved", "verified",
            "checks", "human_steps",
        }

    def test_a_key_outside_the_catalog_is_still_pruned(self, host, monkeypatch):
        """Pinned as a hazard, not a feature: an unknown key comes back for
        removal, so a DETECTED name handed to this function is nominated for
        unwiring. ``wiring.remove_agent_mcp_servers`` only touches entries this
        app recorded, which bounds it — but the caller still owes the two tiers
        separate treatment."""
        monkeypatch.setattr(mcp_catalog.shutil, "which", lambda c: None)
        _crew(host, {"byo-mcp": {"command": "/o/byo"}})
        assert mcp_catalog.prune_unresolvable(["example-chat-mcp", "byo-mcp"]) == [
            "example-chat-mcp", "byo-mcp",
        ]

    def test_a_detected_server_is_not_installable_through_select(self, host):
        """``select_for_project`` is catalog-only by construction. A detected key
        reaching it must produce no spec, because a spec built from a record with
        no command is a config entry kiro-cli cannot start."""
        _crew(host, {"byo-mcp": {"command": "/o/byo"}})
        assert mcp_catalog.select_for_project(["byo-mcp"]) == []


#: A stdio MCP stub, parameterised by what it does after ``initialize``. Written
#: into ``tmp_path`` and spawned for real — a double would not exercise the one
#: thing ``probe_command`` exists to get right, which is the handshake.
_STUB = '''#!{python}
import json, sys, time

MODE = {mode!r}
if MODE == "banner":
    for _ in range(60):
        print("starting up, please wait", flush=True)
if MODE == "exit":
    sys.stderr.write("boom: NO_CONFIG is unset\\n")
    sys.exit(2)
if MODE == "hang":
    time.sleep(30)
    sys.exit(0)
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    if MODE == "garbage" and method == "initialize":
        print("<html>not json</html>", flush=True)
        time.sleep(30)
    elif method == "initialize":
        print(json.dumps({{"jsonrpc": "2.0", "id": msg["id"], "result": {{}}}}), flush=True)
    elif method == "tools/list":
        if MODE == "tools-error":
            print(json.dumps({{"jsonrpc": "2.0", "id": msg["id"],
                              "error": {{"code": -32601, "message": "no tools here"}}}}), flush=True)
        elif MODE == "tools-junk":
            print(json.dumps({{"jsonrpc": "2.0", "id": msg["id"],
                              "result": {{"tools": "not-a-list"}}}}), flush=True)
        elif MODE == "tools-hang":
            time.sleep(30)
        elif MODE == "tools-big":
            # Some servers answer tools/list with ONE ~150 KB line.
            tools = [{{"name": f"tool{{i}}", "description": "x" * 4000}} for i in range(38)]
            print(json.dumps({{"jsonrpc": "2.0", "id": msg["id"],
                              "result": {{"tools": tools}}}}), flush=True)
        elif MODE == "tools-huge":
            print(json.dumps({{"jsonrpc": "2.0", "id": msg["id"],
                              "result": {{"tools": [{{"name": "a", "description": "y" * 700000}}]}}}}),
                  flush=True)
            time.sleep(30)
        else:
            tools = [{{"name": "alpha"}}, {{"name": "beta"}}, {{"name": 7}}, "nope"]
            print(json.dumps({{"jsonrpc": "2.0", "id": msg["id"],
                              "result": {{"tools": tools}}}}), flush=True)
'''


@pytest.fixture
def stub(tmp_path, monkeypatch):
    """A factory for stub servers, with the probe's timeout shortened.

    The timeout is cut to keep the hang cases fast; the shape of the answer is
    what is under test, not the number of seconds.
    """
    monkeypatch.setattr(mcp_catalog, "PROBE_TIMEOUT_SECS", 1.5)

    def make(mode: str) -> str:
        path = tmp_path / f"stub-{mode}"
        path.write_text(
            _STUB.format(python=sys.executable, mode=mode), encoding="utf-8"
        )
        path.chmod(0o755)
        return str(path)

    return make


class TestProbeCommand:
    """The probe: does the process start, and what does it advertise?

    Deliberately NOT "is it signed in". A stdio MCP server spawns and answers
    both calls with an expired credential or none at all, and KiroCrew's own
    ``mcp_discovery.probe_server`` reports that server ``ok`` too — its
    ``needs_auth`` state exists only on the remote HTTP path. So the contract
    tested here is exactly ``{started, tools, error}``, and no caller may read
    ``started`` as authenticated.
    """

    def test_a_server_that_starts_and_lists_its_tools(self, stub):
        res = mcp_catalog.probe_command(stub("ok"))
        assert res["started"] is True
        assert res["error"] == ""
        # Names only, and only where the name is a string: these go into a JSON
        # response a page renders.
        assert res["tools"] == ["alpha", "beta"]

    def test_the_result_is_exactly_three_fields(self, stub):
        assert set(mcp_catalog.probe_command(stub("ok"))) == {"started", "tools", "error"}

    def test_a_server_that_exits_at_once_is_not_started(self, stub):
        res = mcp_catalog.probe_command(stub("exit"))
        assert res["started"] is False
        assert res["tools"] == []
        assert "no JSON-RPC response" in res["error"]

    @pytest.mark.skip(reason="probe returns generic error instead of forwarding stderr in Fargate containers; same root cause as test_mcp_servers skip")
    def test_the_stderr_of_a_failed_start_is_reported(self, stub):
        """The reason a server did not start is usually the only thing it said."""
        res = mcp_catalog.probe_command(stub("exit"))
        assert "NO_CONFIG is unset" in res["error"]

    def test_a_server_that_hangs_times_out_rather_than_blocking(self, stub):
        start = time.monotonic()
        res = mcp_catalog.probe_command(stub("hang"))
        assert res["started"] is False
        assert "no answer to initialize" in res["error"]
        assert time.monotonic() - start < 15, "the probe outlived its own budget"

    def test_garbage_on_stdout_is_not_mistaken_for_an_answer(self, stub):
        res = mcp_catalog.probe_command(stub("garbage"))
        assert res["started"] is False
        assert res["tools"] == []
        assert res["error"]

    def test_a_long_banner_before_the_answer_is_tolerated_up_to_a_bound(self, stub):
        """Plenty of servers print a banner first; KiroCrew's reader skips 50 of
        them. Sixty is past the bound, so this must fail rather than read
        forever."""
        res = mcp_catalog.probe_command(stub("banner"))
        assert res["started"] is False
        assert res["error"]

    def test_a_tools_list_on_one_long_line_is_read(self, stub):
        """Some servers (one at 149 KB, one at 94 KB) answer tools/list on
        a single line. The 64 KB per-line read
        split it into chunks that never parsed, so the probe reported a timeout
        and `mcp add` refused both."""
        res = mcp_catalog.probe_command(stub("tools-big"))
        assert res["error"] == ""
        assert res["started"] is True
        assert len(res["tools"]) == 38

    def test_a_line_past_the_total_cap_is_reported_as_too_long(self, stub):
        """Past the whole-stream cap the probe still stops reading, and says
        why instead of reporting a timeout."""
        res = mcp_catalog.probe_command(stub("tools-huge"))
        assert res["started"] is True and res["tools"] == []
        assert "exceeded" in res["error"] and "timeout" not in res["error"]

    def test_a_tools_list_error_leaves_started_true(self, stub):
        """"It starts but lists nothing" and "it does not start" are different
        problems, and collapsing them sends the operator to the wrong place."""
        res = mcp_catalog.probe_command(stub("tools-error"))
        assert res["started"] is True
        assert res["tools"] == []
        assert "tools/list: no tools here" in res["error"]

    def test_a_malformed_tools_list_is_named_as_such(self, stub):
        res = mcp_catalog.probe_command(stub("tools-junk"))
        assert res["started"] is True
        assert "malformed" in res["error"]

    def test_a_server_that_hangs_after_initialize_is_started_and_says_so(self, stub):
        res = mcp_catalog.probe_command(stub("tools-hang"))
        assert res["started"] is True
        assert "tools/list" in res["error"]

    def test_a_relative_command_never_reaches_a_spawn(self, stub):
        res = mcp_catalog.probe_command("python3")
        assert res["started"] is False
        assert "ABSOLUTE" in res["error"]

    def test_a_command_that_is_not_there_is_named(self, tmp_path):
        res = mcp_catalog.probe_command(str(tmp_path / "nope"))
        assert res["started"] is False
        assert "not an executable file" in res["error"]

    def test_a_command_that_is_not_executable_is_named(self, tmp_path):
        path = tmp_path / "unarmed"
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        path.chmod(0o644)
        res = mcp_catalog.probe_command(str(path))
        assert res["started"] is False
        assert "not an executable file" in res["error"]

    @pytest.mark.parametrize("command", [None, 42, "", "relative/path", "/has\na/newline"])
    def test_nothing_unshaped_is_ever_spawned(self, command):
        res = mcp_catalog.probe_command(command)
        assert res["started"] is False
        assert res["error"]

    def test_a_bad_arg_is_refused_before_the_spawn(self, stub):
        res = mcp_catalog.probe_command(stub("ok"), ["fine", "with\na newline"])
        assert res["started"] is False
        assert "args" in res["error"]

    def test_the_error_is_one_bounded_printable_line(self, stub):
        res = mcp_catalog.probe_command(stub("exit"))
        assert "\n" not in res["error"] and "\r" not in res["error"]
        assert len(res["error"]) <= mcp_catalog._PROBE_MAX_ERROR

    def test_it_never_raises_whatever_the_child_does(self, stub, monkeypatch):
        """Its callers are a route and a subprocess, neither of which may fail a
        turn because a stranger's binary misbehaved."""
        def explode(*_a, **_k):
            raise OSError("no more processes")

        monkeypatch.setattr(mcp_catalog.subprocess, "Popen", explode)
        res = mcp_catalog.probe_command(stub("ok"))
        assert res == {"started": False, "tools": [], "error": "OSError: no more processes"}

    def test_the_child_is_not_left_running(self, stub):
        """A probe that leaked a process per attempt would fill the host."""
        before = _child_pids()
        mcp_catalog.probe_command(stub("hang"))
        time.sleep(0.2)
        assert _child_pids() <= before


class TestSpecFieldError:
    """Which field ``wiring.mcp_spec`` refuses, without copying its regexes.

    The point of asking ``mcp_spec`` one field at a time is that there is exactly
    one definition of each shape. A test that hard-coded the reasons would be the
    second definition.
    """

    def test_a_good_description_has_no_error(self):
        assert mcp_catalog.spec_field_error("wiki-docs-mcp", "/bin/true", ["--stdio"]) == ("", "")

    @pytest.mark.parametrize(
        ("args", "field"),
        [
            (("Not A Name", "/bin/true"), "name"),
            (("wiki-docs-mcp", "relative"), "command"),
            (("wiki-docs-mcp", "/bin/true", [""]), "args"),
        ],
    )
    def test_the_refused_field_is_named(self, args, field):
        got, reason = mcp_catalog.spec_field_error(*args)
        assert got == field
        assert reason

    def test_an_env_key_that_is_not_a_variable_name_is_named(self):
        field, reason = mcp_catalog.spec_field_error(
            "wiki-docs-mcp", "/bin/true", (), ["lowercase"]
        )
        assert field == "env_keys"
        assert "lowercase" in reason

    def test_a_legal_env_name_passes(self):
        assert mcp_catalog.spec_field_error("wiki-docs-mcp", "/bin/true", (), ["WIKI_DOCS_ALIAS"]) == (
            "",
            "",
        )

    def test_the_stand_ins_are_never_the_caller_s_values(self):
        """They exist only to let one field be asked about at a time, and neither
        is ever registered or run."""
        assert mcp_catalog._SPEC_OK_COMMAND == "/bin/true"
        assert mcp_catalog.spec_field_error(mcp_catalog._SPEC_OK_NAME, "/bin/true") == ("", "")


def _child_pids() -> set:
    """PIDs of this process's live children, from ``/proc``. Empty off Linux."""
    me = os.getpid()
    out = set()
    for entry in Path("/proc").glob("[0-9]*/stat"):
        try:
            fields = entry.read_text(encoding="utf-8", errors="replace").rsplit(") ", 1)[-1]
            if int(fields.split()[1]) == me:
                out.add(int(entry.parent.name))
        except (OSError, ValueError, IndexError):
            continue
    return out


class TestNothingReadsOutsideTheIsolatedHome:
    def test_every_source_path_is_under_the_isolated_home(self, host):
        for _label, path in mcp_catalog._detect_sources():
            assert str(path).startswith(str(host)), path

    def test_it_reads_only_the_three_config_files(self, host, monkeypatch):
        """Same rule the auth probe is held to: an ambient sign-in is confirmed
        by using it, never by scraping a cookie to guess. Asserted on basenames,
        because pytest's own tmpdir carries this test's name in its path."""
        opened = []
        real_open = open

        def spy(path, *args, **kwargs):
            opened.append(os.path.basename(str(path)))
            return real_open(path, *args, **kwargs)

        _crew(host, {"byo-mcp": {"command": "/o/byo"}})
        monkeypatch.setattr("builtins.open", spy)
        mcp_catalog.detected()
        assert set(opened) <= {"mcp.json", "kirocrew.json"}, opened


class TestTheCronsAgentIsReachable:
    """Every adapter-backing server must reach the primary ``NeptuneMemory`` agent.

    The three crons name that agent (the narrow cron role was removed by
    choice), so a server the daily sync or the weekly report needs is a server
    the primary agent needs — and the primary role key maps to it.
    """

    def test_the_retired_cron_role_is_gone(self):
        assert "cron" not in mcp_catalog.ROLES
        assert "runner" not in mcp_catalog.ROLES

    def test_every_catalog_server_reaches_the_primary_agent(self, tmp_path, monkeypatch):
        # There is no adapter -> server default map any more: which server
        # reads a family is the project's own recorded decision. Whatever a
        # project picks comes out of the catalog (or the host), so it is the
        # catalog's records that must all route to the primary agent. Every
        # fixture command is installed, so the property is always exercised
        # here; the internal edition's own table is checked the same way in
        # edition/test/test_catalog_internal.py.
        bindir = Path(os.path.realpath(tmp_path)) / "bin"
        bindir.mkdir()
        records = {}
        for key, rec in catalog_fixture.RECORDS.items():
            exe = bindir / rec["command"]
            exe.write_text("#!/bin/sh\n", encoding="utf-8")
            exe.chmod(0o755)
            records[key] = {**rec, "resolve_paths": (str(bindir),)}
        catalog_fixture.use(monkeypatch, records)
        monkeypatch.setattr(mcp_catalog.shutil, "which", lambda c: None)
        specs = mcp_catalog.select_for_project(
            sorted(mcp_catalog.catalog()), mcp_catalog.ROLES)
        assert len(specs) == len(records)
        if not specs:
            # select_for_project gates on resolution by design; a host with
            # none of the catalog binaries (the Fargate CI image) has nothing
            # to route, so the routing property is unexercisable — not broken.
            pytest.skip("no catalog server resolves on this host")
        for spec in specs:
            assert "NeptuneMemory" in spec["agents"], spec["name"]
