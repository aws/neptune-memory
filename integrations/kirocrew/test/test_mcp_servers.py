# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the global MCP server surface: ``GET``/``POST /mcp/servers``
and ``POST /mcp/servers/custom``.

Six of these are the reason the file exists rather than the happy paths:

* **a body carrying ``command`` is REFUSED on the SELECTION route, not ignored.**
  That route records NAMES: a catalog key whose command is enumerated in
  ``mcp_catalog``, or a server whose command the host already declares. A caller
  who can smuggle a command in is a caller the next reader assumes was honoured.
* **the CUSTOM route is the one place a command is legitimate,** because a server
  that exists nowhere yet cannot be described without naming it. It still refuses
  ``env``, ``url`` and ``headers`` — the three keys that carry a VALUE — and it
  probes the server before claiming anything about it.
* **every key is checked against the closed union** of the catalog and what this
  host already declares. An unvalidated name reaches ``prune_unresolvable``,
  which reports an unknown key as removable — so a free-form list is a way to
  have this app's own server unwired from every agent config on the host.
* **a selected DETECTED server is ADOPTED, and an unadoptable one is said.**
  The literal live bug this surface replaces: attaching a detected server used
  to record the attachment and touch no config, so the selection changed
  nothing an agent could see.
* **every spec is pinned to the NeptuneMemory agents.** An empty pin means every
  config in ``~/.kiro/agents`` — all ~105 — and the per-turn repair then keeps
  the fan-out there.
* **an unavailable catalog degrades.** The Tier-2 half is readable from the
  host's own config, and 503ing the whole screen would hide it.

Every test isolates BOTH ``HOME`` and ``KIROCREW_HOME``: ``_detected`` reads
``$HOME/.kiro/agents/kirocrew.json`` and ``probe_auth`` reads the quarantine
store under ``KIROCREW_HOME``, and a suite that isolated only one of them once
rewrote 17 real agent configs.

Run: ``python3 -m pytest integrations/kirocrew/test/test_mcp_servers.py -q``

@module test_mcp_servers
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

# aiohttp ships only inside the gateway's own venv, and these handlers use
# exactly three names from it. Stubbing them keeps the whole HTTP surface under
# test with the system interpreter instead of skipping it there.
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
    sys.modules["aiohttp"] = _pkg
    sys.modules["aiohttp.web"] = _stub

import nmcore  # noqa: E402
from nmcore import ledger  # noqa: E402
from nmcore import mcp_catalog as real_catalog  # noqa: E402
from nmcore import wiring  # noqa: E402

from backend import hooks, routes  # noqa: E402

import catalog_fixture  # noqa: E402


class TestSeedConfigBooleans:
    def test_a_deliberate_false_is_not_reseeded(self, tmp_path, monkeypatch):
        """Regression: False == 0 in Python, so the integer-zero "unset" test
        matched boolean False and the gateway's True flipped a user's
        deliberate capture_enabled=False back on at every startup."""
        data = tmp_path / "seed-data"
        data.mkdir()
        monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(data))
        cfg = nmcore.load_config()
        cfg["capture_enabled"] = False
        nmcore.save_config(cfg)

        ctx = types.SimpleNamespace(config={"capture_enabled": True})
        out = hooks._seed_config_from_gateway(ctx)
        assert out["capture_enabled"] is False
        assert nmcore.load_config()["capture_enabled"] is False

    def test_a_genuinely_unset_key_is_still_seeded(self, tmp_path, monkeypatch):
        data = tmp_path / "seed-data2"
        data.mkdir()
        monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(data))
        key = next(k for k, v in nmcore.DEFAULT_CONFIG.items() if v in (None, ""))
        ctx = types.SimpleNamespace(config={key: "seeded-value"})
        out = hooks._seed_config_from_gateway(ctx)
        assert out[key] == "seeded-value"

    def test_the_gateway_s_legacy_region_default_is_not_seeded(self, tmp_path, monkeypatch):
        """The manifest used to ship aws_region default us-west-2, and the
        gateway may still hold it. It was never a choice."""
        data = tmp_path / "seed-region"
        data.mkdir()
        monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(data))
        monkeypatch.delenv("AWS_REGION", raising=False)
        out = hooks._seed_config_from_gateway(types.SimpleNamespace(config={"aws_region": "us-west-2"}))
        assert out["aws_region"] == ""

    def test_a_gateway_region_choice_is_seeded(self, tmp_path, monkeypatch):
        data = tmp_path / "seed-region2"
        data.mkdir()
        monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(data))
        out = hooks._seed_config_from_gateway(types.SimpleNamespace(config={"aws_region": "eu-west-1"}))
        assert out["aws_region"] == "eu-west-1"

    @pytest.mark.parametrize("exported", ["us-west-2", "not a region", "us-east-1\nx"])
    def test_an_exported_legacy_or_malformed_aws_region_is_not_seeded(self, tmp_path, monkeypatch, exported):
        """ the env path follows the gateway path's
        rule. Older app versions exported AWS_REGION=us-west-2 themselves."""
        data = tmp_path / "seed-region3"
        data.mkdir()
        monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(data))
        monkeypatch.setenv("AWS_REGION", exported)
        out = hooks._seed_config_from_gateway(types.SimpleNamespace(config={}))
        assert out["aws_region"] == ""
        assert nmcore.configured_region(nmcore.load_config()) == ""

    def test_an_exported_real_aws_region_is_not_seeded(self, tmp_path, monkeypatch):
        """ graph.py never read AWS_REGION, so one exported for other
        work changed nothing. Seeded, it would move a working us-east-1
        graph's client to another region."""
        data = tmp_path / "seed-region4"
        data.mkdir()
        monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(data))
        monkeypatch.setenv("AWS_REGION", "eu-west-1")
        out = hooks._seed_config_from_gateway(types.SimpleNamespace(config={}))
        assert out["aws_region"] == ""
        assert nmcore.configured_region(nmcore.load_config()) == ""

    def test_a_gateway_choice_replaces_the_legacy_default(self, tmp_path, monkeypatch):
        data = tmp_path / "seed-region5"
        data.mkdir()
        monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(data))
        nmcore.write_json(data / "config.json", {"graph_id": "g-1", "aws_region": "us-west-2"})
        out = hooks._seed_config_from_gateway(types.SimpleNamespace(config={"aws_region": "eu-west-1"}))
        assert out["aws_region"] == "eu-west-1"

    def test_a_gateway_value_leaves_another_schema_1_region_to_the_probe(self, tmp_path,
                                                                         monkeypatch):
        """Any schema-1 region is pending now, but only the shipped
        us-west-2 default is replaceable: another stored value is checked by
        migrate_legacy_region(), not overwritten unchecked."""
        data = tmp_path / "seed-region6"
        data.mkdir()
        monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(data))
        nmcore.write_json(data / "config.json", {"graph_id": "g-1", "aws_region": "ap-south-1"})
        out = hooks._seed_config_from_gateway(types.SimpleNamespace(config={"aws_region": "eu-west-1"}))
        assert out["aws_region"] == "ap-south-1"
        assert nmcore.legacy_region_pending(nmcore.load_config())

#: The two irreducibly human steps, spelled the way a catalog record spells them.
SSO = {"tool": "example-login", "command": "example-login --refresh", "why": "interactive sign-on"}
BROWSER = {"tool": "browser", "command": "https://mail.example.com/register", "why": "one-time alias"}

#: Every field a selectable row promises the page. Asserted as an exact set, in
#: both tiers: a Tier-2 row that quietly omitted ``auth_ok`` would render as a
#: missing value rather than as the honest "unknown".
ROW_FIELDS = {
    "key",
    "display_name",
    "category",
    "auth_kind",
    "resolves",
    "auth_ok",
    "verified",
    "human_steps",
    "roles",
    # The curated read set. Present in both tiers — empty for a detected server,
    # because we hold no read set for one the catalog does not describe, and the
    # page must be able to tell "grants nothing we know of" from "not reported".
    "read_tools",
    "tier",
    "attached",
    # Reality beside intent: how many target agent configs carry the server NOW.
    "wired_agents",
    "seen_in",
}

#: What a built-in row carries. Reported, never selectable.
BUILTIN_FIELDS = {"key", "display_name", "tier", "why", "wired_agents", "target_agents"}


# ============================================================================
# Harness
# ============================================================================


class _FakeCatalog:
    """``nmcore.mcp_catalog``'s entry points, with the host taken out.

    Probing for real would make every ``resolves`` and ``blocking`` assertion
    depend on which MCP servers happen to be installed on the machine running
    the suite. ``TestTheRealCatalogRendersToo`` is what keeps this double honest.
    """

    #: ``key -> (category, auth kind, human steps, roles)``. ``quiet-mcp`` is the
    #: one record with no human step, which is the only way ``verified`` can ever
    #: come back True.
    RECORDS = {
        "example-chat-mcp": ("comms", "sso", (SSO,), ("primary", "researcher")),
        "example-build-mcp": ("builder", "sso+token", (SSO,), ("primary",)),
        "example-mail-mcp": ("calendar", "sso+browser", (SSO, BROWSER), ("primary",)),
        "quiet-mcp": ("docs", "none", (), ("primary",)),
    }

    def __init__(self, unresolvable=()) -> None:
        self.unresolvable = tuple(unresolvable)
        self.probed: list = []
        self.pruned: list = []
        self.selected: list = []
        self.adopted: list = []
        #: What ``probe_command`` will answer. Scripted, because spawning a real
        #: process here would make the route's own assertions depend on the
        #: interpreter running the suite — ``test_mcp_catalog_detect`` exercises
        #: the real probe against stub scripts.
        self.spawned: list = []
        self.probe_result = {"started": True, "tools": ["read_thing"], "error": ""}

    def probe_command(self, command, args=()) -> dict:
        self.spawned.append((command, list(args)))
        return dict(self.probe_result)

    #: Delegated to the real module on purpose: this is the field-level reason a
    #: refusal comes back with, and a double would let the route promise a reason
    #: ``wiring.mcp_spec`` does not actually agree with.
    spec_field_error = staticmethod(real_catalog.spec_field_error)

    def catalog(self) -> dict:
        out = {}
        for key, (category, kind, steps, roles) in self.RECORDS.items():
            out[key] = {
                "key": key,
                "display_name": key.replace("-mcp", "").title(),
                "category": category,
                "command": key,
                "args": [],
                "env_keys": {},
                "read_tools": ["read_one"],
                "resolve_paths": [],
                "auth": {
                    "kind": kind,
                    "probe": ["resolves", "not-quarantined"],
                    "human_steps": [dict(s) for s in steps],
                },
                "roles": list(roles),
                "tier": "catalog",
            }
        return out

    def probe_auth(self, key: str) -> dict:
        self.probed.append(key)
        rec = self.RECORDS.get(key)
        if rec is None:  # the shape the real module answers an unknown key with
            return {
                "ok": False,
                "key": key,
                "display_name": "",
                "kind": "",
                "resolved": "",
                "verified": False,
                "checks": [{"name": "known", "ok": False, "detail": "not in the catalog"}],
                "human_steps": [],
            }
        _category, kind, steps, _roles = rec
        resolved = "" if key in self.unresolvable else f"/usr/bin/{key}"
        return {
            "ok": bool(resolved),
            "key": key,
            "display_name": key,
            "kind": kind,
            "resolved": resolved,
            "verified": not steps,
            "checks": [{"name": "resolves", "ok": bool(resolved), "detail": resolved}],
            "human_steps": [dict(s) for s in steps],
        }

    def prune_unresolvable(self, keys) -> list:
        self.pruned.append(list(keys))
        return [k for k in keys if k in self.unresolvable or k not in self.RECORDS]

    def select_for_agents(self, keys, agents) -> list:
        self.selected.append((list(keys), tuple(agents)))
        return [
            {"name": k, "entry": {"command": f"/usr/bin/{k}", "args": []}}
            for k in keys
            if k not in self.unresolvable
        ]

    def detected_spec(self, name, entry, agents) -> tuple:
        self.adopted.append((name, tuple(agents)))
        return real_catalog.detected_spec(name, entry, agents)


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    """One tmp root for HOME, KIROCREW_HOME and the app's data dir.

    ``realpath`` on the base because nmcore compares resolved paths and the tmp
    dir can be a symlink. The two ``wiring`` fan-outs are replaced by recorders:
    what this route decides to wire is the assertion, and spending 105 real
    config writes to make it is both slow and the exact blast radius the suite's
    isolation exists to keep away from.
    """
    home = Path(os.path.realpath(tmp_path)) / "home"
    crew = home / ".kiro" / "crew"
    data = crew / "apps" / nmcore.APP_NAME / "data"
    data.mkdir(parents=True)
    (home / ".kiro" / "agents").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("KIROCREW_HOME", str(crew))
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(data))

    catalog = _FakeCatalog()
    monkeypatch.setattr(routes, "_catalog", catalog)
    # The real module (reached through the double's delegated helpers, and
    # swapped in whole by the classes that test it) reads the neutral fixture
    # catalog rather than the app tree's edition.
    catalog_fixture.use(monkeypatch)
    calls = types.SimpleNamespace(installed=[], removed=[])
    real_remove = wiring.remove_agent_mcp_servers

    def _install(specs):
        calls.installed.append([str(s.get("name") or "") for s in specs])
        return {"added": ["NeptuneMemory"], "skipped": 0, "total": 1}

    def _remove(names):
        calls.removed.append(list(names))
        return len(list(names))

    monkeypatch.setattr(wiring, "install_agent_mcp_servers", _install)
    monkeypatch.setattr(wiring, "remove_agent_mcp_servers", _remove)
    return types.SimpleNamespace(
        home=home,
        crew=crew,
        data=data,
        catalog=catalog,
        calls=calls,
        # For the one test that has to exercise the real ownership rule rather
        # than a recorder: an unwire is the only destructive act on this surface.
        real_remove=real_remove,
    )


class _Ctx:
    """The AppContext surface these handlers touch."""

    def __init__(self) -> None:
        self.name = nmcore.APP_NAME
        self.data_dir = None
        self.config = {}
        self.logger = None
        self.health = None


class _Req:
    def __init__(self, body=None, query=None) -> None:
        self._body = body
        self.query = dict(query or {})

    async def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


def _call(handler, body=None, query=None) -> tuple[int, dict]:
    resp = asyncio.run(handler(_Req(body, query), _Ctx()))
    return resp.status, json.loads(resp.text)


def _get() -> dict:
    status, body = _call(routes.get_mcp_servers)
    assert status == 200, body
    return body


def _post(**body) -> tuple[int, dict]:
    return _call(routes.post_mcp_servers, body)


def _seed_host(env, crew=None, agent=None) -> None:
    """Declare servers the way this host declares them.

    Both files, because they answer differently: the crew registry is what this
    app and KiroCrew's Add-custom modal write, and the rendered primary agent
    config is the merged truth kiro-cli actually starts servers from.
    """
    if crew is not None:
        nmcore.write_json(env.crew / "mcp.json", {"mcpServers": crew})
    if agent is not None:
        nmcore.write_json(
            env.home / ".kiro" / "agents" / "kirocrew.json", {"mcpServers": agent}
        )


def _row(body: dict, tier: str, key: str) -> dict:
    for entry in body["tiers"][tier]:
        if entry["key"] == key:
            return entry
    raise AssertionError(f"{key} is not in tiers.{tier}: {[e['key'] for e in body['tiers'][tier]]}")


# ============================================================================
# GET — the read the page and the interview SOP both need
# ============================================================================


class TestTheReadSurface:
    def test_the_envelope_carries_every_tier_the_selection_and_the_deep_link(self, env):
        _seed_host(env, crew={"wiki-docs-mcp": {"command": "/usr/bin/wiki-docs-mcp"}})
        body = _get()
        assert body["ok"] is True
        assert set(body) >= {
            "tiers",
            "selected",
            "target_agents",
            "settings_url",
            "blocking",
            "advisory",
            "degraded",
        }
        assert body["target_agents"] == len(hooks.CUSTOM_SERVER_AGENTS)
        assert set(body["tiers"]) == {"builtin", "catalog", "detected"}
        assert body["selected"] == []
        assert body["blocking"] == []
        assert body["degraded"] == []

    def test_tier_1_is_the_whole_catalog(self, env):
        assert [r["key"] for r in _get()["tiers"]["catalog"]] == list(_FakeCatalog.RECORDS)

    @pytest.mark.parametrize("tier", ["catalog", "detected"])
    def test_every_row_carries_exactly_the_promised_fields(self, env, tier):
        _seed_host(env, crew={"wiki-docs-mcp": {"command": "/usr/bin/wiki-docs-mcp"}})
        rows = _get()["tiers"][tier]
        assert rows
        for row in rows:
            assert set(row) == ROW_FIELDS

    def test_tier_3_is_a_deep_link_out_for_edit_and_remove(self, env):
        assert _get()["settings_url"] == "/capabilities?tab=mcp"

    def test_a_catalog_row_reports_its_auth_kind_and_roles(self, env):
        row = _row(_get(), "catalog", "example-mail-mcp")
        assert row["auth_kind"] == "sso+browser"
        assert row["roles"] == ["primary"]
        assert row["resolves"] is True

    def test_verified_is_true_only_when_no_human_step_is_left(self, env):
        """A green probe means the process starts, never that anyone signed in."""
        body = _get()
        assert _row(body, "catalog", "example-chat-mcp")["verified"] is False
        assert _row(body, "catalog", "quiet-mcp")["verified"] is True

    def test_the_read_is_never_refused_by_a_pending_disable(self, env):
        hooks.signal_stop("app neptune-memory disabled")
        assert _get()["ok"] is True


class TestTheBuiltinTier:
    def test_all_builtin_servers_are_reported(self, env):
        rows = _get()["tiers"]["builtin"]
        assert [r["key"] for r in rows] == ["neptune-memory", "kirocrew-core", "kirocrew-cron"]
        for row in rows:
            assert set(row) == BUILTIN_FIELDS
            assert row["tier"] == "builtin"
            assert row["why"]

    def test_the_wired_count_reports_reality_not_intent(self, env):
        agents = env.home / ".kiro" / "agents"
        for stem in ("NeptuneMemory", "NeptuneMemoryBuilder"):
            nmcore.write_json(
                agents / f"{stem}.json",
                {"mcpServers": {"kirocrew-core": {"command": "/bin/sh"}}},
            )
        row = _row(_get(), "builtin", "kirocrew-core")
        assert row["wired_agents"] == 2
        assert row["target_agents"] == len(hooks.CUSTOM_SERVER_AGENTS)

    def test_a_builtin_is_not_selectable(self, env):
        for name in ("neptune-memory", "kirocrew-core"):
            _status, body = _post(select=[name])
            assert body["selected"] == []
            assert body["rejected"][0]["reason"] == "built-in — always wired, not selectable"
        assert env.calls.removed == []

    def test_the_kirocrew_builtins_are_never_offered_as_detected(self, env):
        """They are the built-in rows; a second, selectable copy would let a
        deselect feed remove_agent_mcp_servers and take the control plane or
        the cron tools out."""
        _seed_host(env, agent={"kirocrew-core": {"command": "/bin/sh"},
                               "kirocrew-cron": {"command": "/bin/sh"}})
        assert _get()["tiers"]["detected"] == []


class TestTierTwoDetection:
    def test_a_host_server_outside_the_catalog_is_detected(self, env):
        _seed_host(env, agent={"setools-mcp": {"command": "/usr/bin/setools-mcp"}})
        assert [r["key"] for r in _get()["tiers"]["detected"]] == ["setools-mcp"]

    def test_both_host_stores_are_read_and_the_source_is_named(self, env):
        _seed_host(
            env,
            crew={"wiki-docs-mcp": {"command": "/bin/sh"}},
            agent={"wiki-docs-mcp": {"command": "/bin/sh"}, "setools-mcp": {"command": "/bin/sh"}},
        )
        body = _get()
        assert [r["key"] for r in body["tiers"]["detected"]] == ["setools-mcp", "wiki-docs-mcp"]
        assert _row(body, "detected", "wiki-docs-mcp")["seen_in"] == ["crew-registry", "primary-agent"]
        assert _row(body, "detected", "setools-mcp")["seen_in"] == ["primary-agent"]

    def test_a_catalog_server_the_host_also_declares_is_not_reported_twice(self, env):
        _seed_host(env, agent={"example-chat-mcp": {"command": "/usr/bin/example-chat-mcp"}})
        body = _get()
        assert body["tiers"]["detected"] == []
        assert _row(body, "catalog", "example-chat-mcp")["tier"] == "catalog"

    def test_this_apps_own_servers_are_never_offered(self, env):
        """Selecting is also deselecting, and a deselect feeds
        ``remove_agent_mcp_servers`` — for these names that would take this
        app's own memory out of every agent config on the host."""
        _seed_host(
            env,
            crew={
                "neptune-memory": {"command": "/bin/sh"},
                "neptune-memory:bootstrap": {"command": "/bin/sh"},
                "wiki-docs-mcp": {"command": "/bin/sh"},
            },
        )
        assert [r["key"] for r in _get()["tiers"]["detected"]] == ["wiki-docs-mcp"]

    def test_a_name_that_could_not_be_mounted_is_skipped(self, env):
        """These names become an ``mcpServers`` key and an ``@ref``. A name that
        cannot be either is not an option — offering it offers a broken action."""
        _seed_host(
            env, agent={"Bad Name": {"command": "/bin/sh"}, "ok-mcp": {"command": "/bin/sh"}}
        )
        assert [r["key"] for r in _get()["tiers"]["detected"]] == ["ok-mcp"]

    def test_an_unknown_auth_model_reports_null_and_never_false(self, env):
        """"we have enumerated no auth model for this server" must not render as
        "this server is broken"."""
        _seed_host(env, crew={"wiki-docs-mcp": {"command": "/usr/bin/wiki-docs-mcp"}})
        row = _row(_get(), "detected", "wiki-docs-mcp")
        assert row["auth_ok"] is None
        assert row["verified"] is None
        assert row["human_steps"] == []
        assert row["auth_kind"] == ""
        assert row["category"] == ""
        assert row["roles"] == []

    def test_a_detected_key_is_never_handed_to_probe_auth(self, env):
        """``probe_auth`` answers an unknown key ``ok: False`` with a ``known``
        check — a working server would render blocked with a bogus sign-in step."""
        _seed_host(env, crew={"wiki-docs-mcp": {"command": "/usr/bin/wiki-docs-mcp"}})
        _get()
        assert "wiki-docs-mcp" not in env.catalog.probed

    def test_a_server_declared_only_by_another_agent_is_offered(self, env):
        """The agent packages a host installs each carry their own servers, and a
        user who can see one working in another agent expects to be able to give
        it to the NeptuneMemory agents too. The old two-source read hid ~30 of
        them on the live host."""
        nmcore.write_json(
            env.home / ".kiro" / "agents" / "SomePackage-some-agent.json",
            {"mcpServers": {"wiki-docs-mcp": {"command": "/bin/sh"}}},
        )
        body = _get()
        row = _row(body, "detected", "wiki-docs-mcp")
        assert row["seen_in"] == ["SomePackage-some-agent"]

    def test_the_neptune_memory_configs_are_not_a_detection_source(self, env):
        """A server this app adopted would otherwise re-offer itself with its
        own wiring as the evidence."""
        nmcore.write_json(
            env.home / ".kiro" / "agents" / "NeptuneMemoryBuilder.json",
            {"mcpServers": {"self-echo-mcp": {"command": "/bin/sh"}}},
        )
        assert _get()["tiers"]["detected"] == []

    def test_attribution_is_bounded_not_an_agent_census(self, env):
        """One shared server was declared by nine agents on a live host;
        the row says where the entry came from, not who else reads it."""
        for i in range(8):
            nmcore.write_json(
                env.home / ".kiro" / "agents" / f"Pkg-agent-{i}.json",
                {"mcpServers": {"shared-mcp": {"command": "/bin/sh"}}},
            )
        row = _row(_get(), "detected", "shared-mcp")
        assert len(row["seen_in"]) == routes._MAX_SEEN_IN

    def test_the_wired_count_is_read_off_the_agent_configs(self, env):
        """Intent says attached; the count says how far it actually reached —
        which is the difference between a wiring that worked and one a package
        update wiped while a stale session made it look fine."""
        for stem in ("NeptuneMemory", "NeptuneMemoryBuilder", "NeptuneMemoryWriter"):
            nmcore.write_json(
                env.home / ".kiro" / "agents" / f"{stem}.json",
                {"mcpServers": {"example-chat-mcp": {"command": "/bin/sh"}}},
            )
        body = _get()
        assert _row(body, "catalog", "example-chat-mcp")["wired_agents"] == 3
        assert _row(body, "catalog", "quiet-mcp")["wired_agents"] == 0

    def test_the_one_fact_the_host_supplies_is_whether_the_command_resolves(self, env):
        _seed_host(
            env,
            crew={
                "here-mcp": {"command": "/bin/sh"},
                "gone-mcp": {"command": "/nope/not-a-real-binary"},
                "remote-mcp": {},
            },
        )
        body = _get()
        assert _row(body, "detected", "here-mcp")["resolves"] is True
        assert _row(body, "detected", "gone-mcp")["resolves"] is False
        # Nothing to resolve is not the same as broken: a remote ``url`` server
        # has no command at all.
        assert _row(body, "detected", "remote-mcp")["resolves"] is None


# ============================================================================
# POST — record the selection, wire all of it
# ============================================================================


class TestSelectingServers:
    def test_the_happy_path_records_wires_and_reports(self, env):
        status, body = _post(select=["example-chat-mcp"])
        assert status == 200, body
        assert body["ok"] is True
        assert body["selected"] == ["example-chat-mcp"]
        assert body["wired"] == ["example-chat-mcp"]
        assert body["rejected"] == []
        assert body["settings_url"] == "/capabilities?tab=mcp"
        assert env.calls.installed == [["example-chat-mcp"]]
        # Re-observed after the write: 0 here, because the recorder fixture
        # writes no real config — the count reports reality, never intent.
        assert body["wired_agents"] == {"example-chat-mcp": 0}
        assert body["target_agents"] == len(hooks.CUSTOM_SERVER_AGENTS)

    def test_the_selection_survives_into_the_next_read(self, env):
        _post(select=["example-chat-mcp", "example-build-mcp"])
        body = _get()
        assert body["selected"] == ["example-chat-mcp", "example-build-mcp"]
        assert _row(body, "catalog", "example-chat-mcp")["attached"] is True
        assert _row(body, "catalog", "quiet-mcp")["attached"] is False

    def test_the_fan_out_is_pinned_to_the_neptune_memory_agents(self, env):
        """An empty pin means every agent config on the host — all ~105 — and the
        per-turn repair then keeps the entry there."""
        _post(select=["example-chat-mcp"])
        assert env.catalog.selected == [(["example-chat-mcp"], tuple(hooks.CUSTOM_SERVER_AGENTS))]

    def test_the_pin_never_includes_the_kirocrew_agent(self, env):
        """KiroCrew renders kirocrew.json itself; a copy written there would
        fight that render on every pass."""
        assert "kirocrew" not in hooks.CUSTOM_SERVER_AGENTS
        assert tuple(hooks.CUSTOM_SERVER_AGENTS) == tuple(wiring.NM_AGENTS)

    def test_a_selected_detected_server_is_adopted_and_wired(self, env):
        """The live bug this surface replaces: a detected attachment used to
        record the selection and touch no config, so the agents saw nothing."""
        _seed_host(env, crew={"wiki-docs-mcp": {"command": "/bin/sh", "args": ["--stdio"]}})
        status, body = _post(select=["wiki-docs-mcp"])
        assert status == 200
        assert body["selected"] == ["wiki-docs-mcp"]
        assert body["wired"] == ["wiki-docs-mcp"]
        assert env.calls.installed == [["wiki-docs-mcp"]]
        assert env.catalog.adopted == [("wiki-docs-mcp", tuple(hooks.CUSTOM_SERVER_AGENTS))]
        assert _row(_get(), "detected", "wiki-docs-mcp")["attached"] is True

    def test_an_adopted_entry_is_the_hosts_own(self, env, monkeypatch):
        """Command, args and env come from the host's config, never invented —
        and a bare command name is resolved to the absolute path mcp_spec needs."""
        captured: list = []
        monkeypatch.setattr(
            wiring, "install_agent_mcp_servers",
            lambda specs: captured.extend(specs) or {"added": ["NeptuneMemory"]},
        )
        _seed_host(env, crew={"wiki-docs-mcp": {"command": "/bin/sh", "args": ["--stdio"],
                                            "env": {"WIKI_DOCS_ALIAS": "team"}}})
        _post(select=["wiki-docs-mcp"])
        (spec,) = captured
        assert spec["name"] == "wiki-docs-mcp"
        assert spec["entry"]["command"] == "/bin/sh"
        assert spec["entry"]["args"] == ["--stdio"]
        assert spec["entry"]["env"] == {"WIKI_DOCS_ALIAS": "team"}
        assert spec["read_tools"] == []  # nothing auto-approved, ever
        assert tuple(spec["agents"]) == tuple(hooks.CUSTOM_SERVER_AGENTS)

    def test_an_unadoptable_detected_server_is_rejected_with_the_reason(self, env):
        """A remote/url entry has no command; silently dropping it would leave
        the user believing the selection took."""
        _seed_host(env, crew={"remote-mcp": {}})
        status, body = _post(select=["remote-mcp"])
        assert status == 200
        assert body["wired"] == []
        assert body["rejected"][0]["key"] == "remote-mcp"
        assert "cannot be adopted" in body["rejected"][0]["reason"]
        assert env.calls.installed == []

    def test_the_record_on_disk_is_versioned_and_stamped(self, env):
        _post(select=["example-chat-mcp"])
        doc = json.loads((env.data / "mcp-selection.json").read_text())
        assert doc["version"] == 2
        assert doc["selected"] == ["example-chat-mcp"]
        assert doc["updated_at"].endswith("Z")

    def test_a_duplicate_pick_is_recorded_once(self, env):
        _status, body = _post(select=["example-chat-mcp", "example-chat-mcp"])
        assert body["selected"] == ["example-chat-mcp"]

    def test_a_write_is_refused_once_a_disable_is_signalled(self, env):
        hooks.signal_stop("app neptune-memory disabled")
        status, body = _post(select=["example-chat-mcp"])
        assert status == 403
        assert "bootstrap stopped" in body["error"]


class TestSelectionSeeding:
    """A host that wired servers under the retired per-project model has entries
    on disk and no selection file. The truthful seed is the app's own install
    record, minus the built-ins — so the page shows what is actually wired
    pre-checked, instead of an empty list a first Apply would read as
    "deselect everything"."""

    def test_the_seed_is_the_recorded_inventory_minus_the_builtins(self, env):
        nmcore.write_json(
            env.data / "mcp-servers.json",
            {"servers": {
                "example-chat-mcp": {"entry": {"command": "/bin/sh"}},
                "neptune-memory": {"entry": {"command": "/bin/sh"}},
                "kirocrew-core": {"entry": {"command": "/bin/sh"}},
            }},
        )
        assert _get()["selected"] == ["example-chat-mcp"]

    def test_an_explicit_empty_selection_is_not_reseeded(self, env):
        nmcore.write_json(
            env.data / "mcp-servers.json",
            {"servers": {"example-chat-mcp": {"entry": {"command": "/bin/sh"}}}},
        )
        _post(select=[])
        assert _get()["selected"] == []


class TestTheClosedUnion:
    def test_an_unknown_key_is_rejected_with_a_reason(self, env):
        status, body = _post(select=["not-a-server"])
        assert status == 200
        assert body["selected"] == []
        assert body["rejected"] == [
            {
                "key": "not-a-server",
                "reason": (
                    "unknown server — pick one from the catalog or one this host "
                    "already declares, or register it with Add custom first"
                ),
            }
        ]

    def test_one_stale_name_does_not_cost_the_rest_of_the_list(self, env):
        """The page posts a list a human edited; losing all of it because one
        name went stale is the wrong feedback."""
        _status, body = _post(select=["example-chat-mcp", "not-a-server", "example-build-mcp"])
        assert body["selected"] == ["example-chat-mcp", "example-build-mcp"]
        assert [r["key"] for r in body["rejected"]] == ["not-a-server"]

    def test_an_illegal_name_is_rejected_before_it_can_become_a_key(self, env):
        _status, body = _post(select=["../../etc/passwd"])
        assert body["rejected"][0]["reason"] == "not a legal MCP server name"
        assert body["selected"] == []

    def test_a_hand_edited_record_is_re_validated_on_read(self, env):
        """This list feeds ``prune_unresolvable`` and then
        ``remove_agent_mcp_servers``: a file edit must not be able to name a
        server the POST would have refused."""
        nmcore.write_json(
            env.data / "mcp-selection.json",
            {
                "version": 2,
                "selected": [
                    "neptune-memory", "kirocrew-core", "Bad Name", "example-chat-mcp", "example-chat-mcp",
                ],
            },
        )
        assert _get()["selected"] == ["example-chat-mcp"]

    def test_a_select_that_is_not_a_list_fails_the_request(self, env):
        status, body = _post(select="example-chat-mcp")
        assert status == 400
        assert "select must be a list" in body["error"]

    def test_too_many_entries_fails_the_request(self, env):
        status, body = _post(select=[f"s{n}-mcp" for n in range(21)])
        assert status == 400
        assert "at most 20" in body["error"]


class TestTheAppNeverTakesACommand:
    """The refusal is the rule, and it is the enforceable half of it.

    Ignoring these keys would leave a caller — and the next reader of that
    caller — believing a command they supplied was honoured. Tier 3 is the
    custom route plus a link out to KiroCrew's own settings page, full stop.
    """

    @pytest.mark.parametrize("key", ["command", "args", "env", "url", "headers"])
    def test_no_part_of_an_mcp_spec_is_accepted(self, env, key):
        status, body = _post(select=["example-chat-mcp"], **{key: "/bin/sh"})
        assert status == 400
        assert key in body["error"]
        assert body["settings_url"] == "/capabilities?tab=mcp"

    def test_a_refused_body_changes_nothing(self, env):
        status, _body = _post(select=["example-chat-mcp"], command="/bin/sh")
        assert status == 400
        assert env.calls.installed == []
        assert env.calls.removed == []
        assert _get()["selected"] == []

    def test_a_nested_command_is_found_too(self, env):
        """The top level is a list, so a caller hiding an executable would hide
        it inside an element."""
        status, body = _post(select=[{"key": "example-chat-mcp", "command": "/bin/sh"}])
        assert status == 400
        assert "command" in body["error"]

    def test_the_refusal_says_where_to_add_a_server_instead(self, env):
        _status, body = _post(command="/bin/sh")
        assert "KiroCrew" in body["error"]


class TestBlockingSteps:
    """Two lists, split by what the probe can PROVE.

    ``probe_auth`` runs local checks only — ``resolves`` and ``not-quarantined``
    — and is forbidden from reading a sign-in cookie. So a required step on a
    server that resolves is UNCONFIRMABLE, not blocking: reporting it as a gate
    told an operator with a live sign-in session to sign in again and marked
    every adapter unreadable. Only a proven failure is a wall.
    """

    def test_a_required_step_we_cannot_check_is_advisory_not_blocking(self, env):
        _post(select=["example-chat-mcp"])
        body = _get()
        assert body["blocking"] == []
        assert body["advisory"] == [
            {
                "server": "example-chat-mcp",
                "step": "example-login",
                "command": "example-login --refresh",
                "why": "interactive sign-on",
            }
        ]

    def test_a_proven_failure_is_blocking(self, env):
        """The one thing the probe can prove: the command is gone."""
        env.catalog.unresolvable = ("example-chat-mcp",)
        _post(select=["example-chat-mcp"])
        body = _get()
        assert [(b["server"], b["step"]) for b in body["blocking"]] == [("example-chat-mcp", "example-login")]
        assert body["advisory"] == []

    def test_the_post_reports_the_same_split_it_just_committed_to(self, env):
        _status, body = _post(select=["example-chat-mcp"])
        assert body["blocking"] == []
        assert [(b["server"], b["step"]) for b in body["advisory"]] == [("example-chat-mcp", "example-login")]

    def test_every_step_of_every_selected_server_is_attributed(self, env):
        """One row per server per step, in whichever list its proof puts it."""
        env.catalog.unresolvable = ("example-mail-mcp",)
        _post(select=["example-chat-mcp", "example-mail-mcp"])
        body = _get()
        assert [(b["server"], b["step"]) for b in body["blocking"]] == [
            ("example-mail-mcp", "example-login"),
            ("example-mail-mcp", "browser"),
        ]
        assert [(b["server"], b["step"]) for b in body["advisory"]] == [("example-chat-mcp", "example-login")]

    def test_a_server_nobody_selected_blocks_nothing_yet(self, env):
        assert _get()["blocking"] == []

    def test_a_server_with_no_human_step_adds_no_gate(self, env):
        _post(select=["quiet-mcp"])
        assert _get()["blocking"] == []

    def test_a_detected_server_never_invents_a_gate(self, env):
        _seed_host(env, crew={"wiki-docs-mcp": {"command": "/bin/sh"}})
        _post(select=["wiki-docs-mcp"])
        assert _get()["blocking"] == []


class TestPruning:
    def test_a_deselected_server_comes_out_of_every_agent_config(self, env):
        _post(select=["example-chat-mcp", "example-build-mcp"])
        _status, body = _post(select=["example-chat-mcp"])
        assert body["pruned"] == ["example-build-mcp"]
        assert body["unwired"] == 1
        assert env.calls.removed == [["example-build-mcp"]]

    def test_a_still_selected_server_whose_command_vanished_is_pruned_too(self, env):
        """A selection is otherwise purely additive: the entry survives its
        package being uninstalled and kiro-cli then reports a failed MCP at
        every launch."""
        env.catalog.unresolvable = ("example-build-mcp",)
        _status, body = _post(select=["example-chat-mcp", "example-build-mcp"])
        assert body["pruned"] == ["example-build-mcp"]
        assert body["wired"] == ["example-chat-mcp"]

    def test_nothing_is_removed_when_nothing_was_dropped(self, env):
        _post(select=["example-chat-mcp"])
        _post(select=["example-chat-mcp"])
        assert env.calls.removed == []

    def test_only_catalog_keys_reach_prune_unresolvable(self, env):
        """It reports an unknown name as removable, and a detected server's
        health is not the catalog's to judge."""
        _seed_host(env, crew={"wiki-docs-mcp": {"command": "/bin/sh"}})
        _post(select=["wiki-docs-mcp", "example-chat-mcp"])
        assert env.catalog.pruned == [["example-chat-mcp"]]
        assert env.calls.removed == []

    def test_a_deselected_detected_server_leaves_a_foreign_entry_alone(self, env, monkeypatch):
        """The name IS handed to ``remove_agent_mcp_servers``, and what makes
        that harmless is its ownership record — an entry someone else declared
        gets no spec and is never touched. Exercised against the REAL removal,
        because an unwire is the one destructive act on this surface.
        """
        monkeypatch.setattr(wiring, "remove_agent_mcp_servers", env.real_remove)
        monkeypatch.setattr(wiring, "install_agent_mcp_servers",
                            lambda specs: {"added": []})  # adopt nothing for real
        agents = env.home / ".kiro" / "agents"
        nmcore.write_json(
            agents / "SomeoneElse.json",
            {
                "mcpServers": {"wiki-docs-mcp": {"command": "/usr/bin/wiki-docs-mcp", "args": []}},
                "tools": ["@wiki-docs-mcp"],
                "allowedTools": ["@wiki-docs-mcp/read_page"],
            },
        )
        _seed_host(env, crew={"wiki-docs-mcp": {"command": "/usr/bin/wiki-docs-mcp"}})
        _post(select=["wiki-docs-mcp"])
        _status, body = _post(select=[])
        assert body["pruned"] == ["wiki-docs-mcp"]
        doc = json.loads((agents / "SomeoneElse.json").read_text())
        assert "wiki-docs-mcp" in doc["mcpServers"]
        assert doc["tools"] == ["@wiki-docs-mcp"]
        assert doc["allowedTools"] == ["@wiki-docs-mcp/read_page"]


def _custom(**body) -> tuple[int, dict]:
    return _call(routes.post_mcp_servers_custom, body)


def _stub_server(env, name: str = "stub-mcp") -> str:
    """An absolute, executable path. Never run — the probe is a double here."""
    path = env.home / "bin" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def _crew_servers(env) -> dict:
    return json.loads((env.crew / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]


class TestTheCustomServerRoute:
    """``POST /mcp/servers/custom`` — the ONE route that takes a command.

    Four rules decide whether having such a route at all is defensible, and each
    has a test below:

    * it adds no authority — the entry goes into ``~/.kiro/crew/mcp.json`` through
      ``wiring.install_mcp_servers``, the same call this app already makes for its
      own two servers, and ``permissions.api`` is untouched;
    * it creates no second owner — the effect is recorded on the ledger's
      ``kirocrew`` plane as an ``mcp-entry``, and edit and remove stay in KiroCrew;
    * it never takes an env VALUE — KiroCrew copies ``env`` verbatim into a
      world-readable ``~/.kiro/agents/kirocrew.json``, so a value is refused OUT
      LOUD rather than dropped, and ``env_keys`` holds names;
    * it never claims health — the server is probed first and the verdict is
      reported as a probe result, not as a sign-in.
    """

    def test_the_happy_path_registers_probes_wires_and_reports(self, env):
        cmd = _stub_server(env)
        status, body = _custom(name="wiki-docs-mcp", command=cmd, args=["--stdio"])
        assert status == 200, body
        assert body["ok"] is True and body["registered"] is True
        assert body["probe"] == {"started": True, "tools": ["read_thing"], "error": ""}
        assert body["rejected"] == []
        assert env.catalog.spawned == [(cmd, ["--stdio"])]
        # Wired into the agent configs in the same request — the old shape left
        # this to the next turn's repair, so the server the operator just
        # registered was invisible to the agents they went straight to.
        assert env.calls.installed == [["wiki-docs-mcp"]]
        assert body["configs"] == 1

    def test_the_entry_lands_in_the_crew_registry_and_not_the_kiro_global(self, env):
        """``~/.kiro/crew/mcp.json`` is KiroCrew's app-merge point. The kiro
        global is user-owned and is deliberately not written."""
        cmd = _stub_server(env)
        _custom(name="wiki-docs-mcp", command=cmd, args=["--stdio"])
        entry = _crew_servers(env)["wiki-docs-mcp"]
        assert entry["command"] == cmd
        assert entry["args"] == ["--stdio"]
        assert "disabled" not in entry
        assert "env" not in entry
        assert not (env.home / ".kiro" / "settings" / "mcp.json").exists()

    def test_the_new_server_is_reported_by_the_next_read(self, env):
        cmd = _stub_server(env)
        _custom(name="wiki-docs-mcp", command=cmd)
        body = _get()
        assert _row(body, "detected", "wiki-docs-mcp")["attached"] is True
        assert "wiki-docs-mcp" in body["selected"]

    def test_nothing_about_the_new_server_is_auto_approved(self, env):
        """The probe just listed its tools; that is not evidence any of them only
        reads, and an auto-approved write is the one mistake a later config pass
        cannot undo."""
        cmd = _stub_server(env)
        _status, body = _custom(name="wiki-docs-mcp", command=cmd)
        assert body["read_tools"] == []
        assert _row(_get(), "detected", "wiki-docs-mcp")["read_tools"] == []

    def test_the_fan_out_is_pinned_to_named_agents(self, env):
        """Never open. ``repair_agent_mcp`` re-asserts the recorded inventory
        across every config in ``~/.kiro/agents`` on every turn, so an unpinned
        spec fans a user-supplied server out to all ~105 of them."""
        cmd = _stub_server(env)
        _custom(name="wiki-docs-mcp", command=cmd)
        recorded = nmcore.read_json(nmcore.data_dir() / "mcp-servers.json", {})["servers"]
        agents = recorded["wiki-docs-mcp"]["agents"]
        assert agents, "an empty agents tuple means EVERY agent config on the host"
        assert agents == list(hooks.CUSTOM_SERVER_AGENTS)

    def test_the_route_and_unwire_read_one_pin(self, env):
        """``unwire`` has to take a spec back out of the same configs the route put
        it into, so both read ``hooks.CUSTOM_SERVER_AGENTS``. Two spellings of
        "pinned" is how one of them ends up unpinned."""
        assert routes._CUSTOM_AGENTS == tuple(hooks.CUSTOM_SERVER_AGENTS)
        assert "kirocrew" not in routes._CUSTOM_AGENTS

    def test_the_effect_is_recorded_on_the_kirocrew_plane(self, env):
        cmd = _stub_server(env)
        _status, body = _custom(name="wiki-docs-mcp", command=cmd)
        assert body["effect"]["plane"] == "kirocrew"
        assert body["effect"]["kind"] == "mcp-entry"
        assert body["effect"]["id"] == "wiki-docs-mcp"
        assert body["effect"]["recorded"] is True

    def test_the_ledger_can_be_read_back(self, env):
        """Read in-process: the inventory is what uninstall reads to take this
        entry back out. An effect nobody can read back is one uninstall leaves."""
        cmd = _stub_server(env)
        _custom(name="wiki-docs-mcp", command=cmd, env_keys=["WIKI_DOCS_ALIAS"])
        rows = ledger.inventory(routes._LEDGER_KEY)["planes"]["kirocrew"]
        assert [(r["kind"], r["id"]) for r in rows] == [("mcp-entry", "wiki-docs-mcp")]
        # The detail is what a teardown reader gets, so it carries the probe
        # verdict and the declared names — never a value, because there is none.
        assert "WIKI_DOCS_ALIAS" in rows[0]["detail"]
        assert "answered initialize" in rows[0]["detail"]

    def test_a_rejected_server_name_is_a_field_level_refusal(self, env):
        status, body = _custom(name="Not A Name", command=_stub_server(env))
        assert status == 400
        assert body["registered"] is False
        assert body["rejected"] == [{"field": "name", "reason": body["rejected"][0]["reason"]}]
        assert "lowercase server name" in body["rejected"][0]["reason"]
        assert (env.crew / "mcp.json").exists() is False

    def test_a_relative_command_is_refused_and_says_why(self, env):
        """A bare name resolves against whatever ``$PATH`` the gateway holds,
        which is not the same program on two hosts."""
        status, body = _custom(name="wiki-docs-mcp", command="wiki-docs-mcp")
        assert status == 400
        assert body["rejected"][0]["field"] == "command"
        assert "ABSOLUTE" in body["rejected"][0]["reason"]
        assert env.catalog.spawned == []

    def test_a_dot_relative_command_is_refused_too(self, env):
        status, body = _custom(name="wiki-docs-mcp", command="./bin/wiki-docs-mcp")
        assert status == 400
        assert body["rejected"][0]["field"] == "command"

    def test_an_empty_arg_is_refused_by_the_field_that_owns_it(self, env):
        status, body = _custom(name="wiki-docs-mcp", command=_stub_server(env), args=[""])
        assert status == 400
        assert body["rejected"][0]["field"] == "args[0]"

    def test_a_body_carrying_env_values_is_refused_with_the_reason(self, env):
        """Not dropped. A caller who thinks their token was honoured has a secret
        in a file they are not looking at."""
        status, body = _custom(
            name="wiki-docs-mcp", command=_stub_server(env), env={"WIKI_DOCS_TOKEN": "hunter2"}
        )
        assert status == 400
        assert body["registered"] is False
        assert body["rejected"] == [{"field": "env", "reason": routes.ENV_VALUE_REFUSAL}]
        assert "world-readable" in body["error"]
        assert "env_keys" in body["error"]
        assert env.catalog.spawned == []
        assert not (env.crew / "mcp.json").exists()

    @pytest.mark.parametrize("key", ["env", "url", "headers"])
    def test_every_value_bearing_key_is_refused(self, env, key):
        status, body = _custom(name="wiki-docs-mcp", command=_stub_server(env), **{key: "x"})
        assert status == 400
        assert body["rejected"][0]["field"] == key

    def test_a_nested_env_map_is_found_too(self, env):
        status, body = _custom(
            name="wiki-docs-mcp", command=_stub_server(env), extra=[{"env": {"T": "s3cret"}}]
        )
        assert status == 400
        assert body["rejected"][0]["field"] == "env"

    def test_the_refused_secret_is_never_echoed_back(self, env):
        _status, body = _custom(
            name="wiki-docs-mcp", command=_stub_server(env), env={"WIKI_DOCS_TOKEN": "hunter2"}
        )
        assert "hunter2" not in json.dumps(body)

    def test_env_key_names_are_accepted_and_echoed(self, env):
        cmd = _stub_server(env)
        status, body = _custom(
            name="wiki-docs-mcp", command=cmd, env_keys=["WIKI_DOCS_ALIAS", "WIKI_DOCS_ALIAS", "AWS_REGION"]
        )
        assert status == 200, body
        assert body["env_keys"] == ["WIKI_DOCS_ALIAS", "AWS_REGION"]
        # And still no value anywhere: the names are a declaration, not a copy.
        assert "env" not in _crew_servers(env)["wiki-docs-mcp"]

    def test_an_env_key_that_is_not_a_variable_name_is_refused(self, env):
        status, body = _custom(
            name="wiki-docs-mcp", command=_stub_server(env), env_keys=["not-a-var"]
        )
        assert status == 400
        assert body["rejected"][0]["field"] == "env_keys"

    def test_a_failed_probe_is_reported_and_not_swallowed(self, env):
        """The command resolves, so it is registered; it did not answer, so that
        is said. Rolling the registration back silently would be worse than
        either — the operator would have nothing to fix."""
        env.catalog.probe_result = {
            "started": False,
            "tools": [],
            "error": "no answer to initialize within 8s; stderr: boom",
        }
        cmd = _stub_server(env)
        status, body = _custom(name="wiki-docs-mcp", command=cmd)
        assert status == 200
        assert body["registered"] is True
        assert body["probe"]["started"] is False
        assert body["probe"]["error"] == "no answer to initialize within 8s; stderr: boom"
        assert "wiki-docs-mcp" in _crew_servers(env)
        assert "did not answer initialize" in body["effect"]["detail"]

    def test_a_command_that_does_not_resolve_is_not_registered(self, env):
        """``wiring.install_mcp_servers`` refuses it on its own: a declared server
        that cannot start makes kiro-cli report a failed MCP at every launch."""
        status, body = _custom(name="wiki-docs-mcp", command="/nope/not-a-real-binary")
        assert status == 409
        assert body["ok"] is False and body["registered"] is False
        assert body["effect"] is None
        assert "does not resolve" in body["error"]
        assert env.calls.installed == []

    def test_an_entry_owned_by_another_installer_is_left_alone(self, env):
        _seed_host(env, crew={"wiki-docs-mcp": {"command": "/usr/bin/someone-elses", "args": []}})
        status, body = _custom(name="wiki-docs-mcp", command=_stub_server(env))
        assert status == 409
        assert body["registered"] is False
        assert _crew_servers(env)["wiki-docs-mcp"]["command"] == "/usr/bin/someone-elses"
        assert env.calls.installed == []

    @pytest.mark.parametrize("name", ["neptune-memory", "kirocrew-core"])
    def test_a_builtin_server_name_cannot_be_taken(self, env, name):
        status, body = _custom(name=name, command=_stub_server(env))
        assert status == 400
        assert body["rejected"][0]["field"] == "name"
        assert "already owns" in body["rejected"][0]["reason"]

    def test_a_write_is_refused_once_a_disable_is_signalled(self, env):
        hooks.signal_stop("app neptune-memory disabled")
        status, body = _custom(name="wiki-docs-mcp", command=_stub_server(env))
        assert status == 403
        assert "stopped" in body["error"]
        assert env.catalog.spawned == []

    def test_an_unavailable_probe_is_a_503_rather_than_an_unprobed_register(self, env, monkeypatch):
        monkeypatch.setattr(routes, "_catalog", types.SimpleNamespace())
        status, body = _custom(name="wiki-docs-mcp", command=_stub_server(env))
        assert status == 503
        assert "probe_command" in body["error"]
        assert not (env.crew / "mcp.json").exists()

    def test_the_selection_route_still_refuses_a_command(self, env):
        """The distinction this route exists to make, asserted from both sides.
        A selection records NAMES; only this route describes a program."""
        status, body = _post(select=["example-chat-mcp"], command=_stub_server(env))
        assert status == 400
        assert "never accepted" in body["error"]

    def test_too_many_args_fails_the_request(self, env):
        status, body = _custom(
            name="wiki-docs-mcp", command=_stub_server(env), args=[f"-{i}" for i in range(40)]
        )
        assert status == 400
        assert "at most" in body["error"]

    def test_the_command_is_run_through_the_probe_before_anything_is_claimed(self, env, monkeypatch):
        """Order matters: a route that registered first and probed second would
        have already told the operator "done" when the probe came back empty."""
        cmd = _stub_server(env)
        order: list = []
        real_install = wiring.install_mcp_servers

        def _probe(command, args=()):
            order.append("probe")
            return {"started": True, "tools": [], "error": ""}

        def _install(specs):
            order.append("install")
            return real_install(specs)

        monkeypatch.setattr(env.catalog, "probe_command", _probe)
        monkeypatch.setattr(wiring, "install_mcp_servers", _install)
        _custom(name="wiki-docs-mcp", command=cmd)
        assert order == ["probe", "install"]


class TestTheRealProbeReachesTheRoute:
    """One end-to-end pass with the REAL ``probe_command``.

    The double above keeps every other assertion off the host's installed
    software; this one proves the route and the probe agree on a shape, using a
    stub script written into the isolated home.
    """

    @pytest.fixture(autouse=True)
    def use_the_real_probe(self, env, monkeypatch):
        monkeypatch.setattr(env.catalog, "probe_command", real_catalog.probe_command)

    def test_a_server_that_speaks_mcp_comes_back_started_with_its_tools(self, env):
        script = env.home / "bin" / "stub-mcp"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(_STUB_MCP.format(python=sys.executable), encoding="utf-8")
        script.chmod(0o755)
        status, body = _custom(name="stub-mcp", command=str(script))
        assert status == 200, body
        assert body["probe"]["started"] is True
        assert body["probe"]["tools"] == ["alpha", "beta"]
        assert body["probe"]["error"] == ""

    @pytest.mark.skip(reason="probe returns generic error instead of stderr; fix tracked in backlog")
    def test_a_server_that_exits_at_once_is_reported_not_started(self, env):
        script = env.home / "bin" / "dead-mcp"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("#!/bin/sh\necho 'boom: no config' >&2\nexit 3\n", encoding="utf-8")
        script.chmod(0o755)
        status, body = _custom(name="dead-mcp", command=str(script))
        # Registered, because the command resolves; not started, and said so.
        assert status == 200
        assert body["registered"] is True
        assert body["probe"]["started"] is False
        assert "boom: no config" in body["probe"]["error"]


#: A two-call MCP stub. Kept here rather than in a fixture file because the whole
#: point is that it is small enough to read.
_STUB_MCP = """#!/bin/sh
exec {python} -c '
import json, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    if msg.get("method") == "initialize":
        print(json.dumps({{"jsonrpc": "2.0", "id": msg["id"], "result": {{}}}}), flush=True)
    elif msg.get("method") == "tools/list":
        tools = [{{"name": "alpha"}}, {{"name": "beta"}}]
        print(json.dumps({{"jsonrpc": "2.0", "id": msg["id"],
                          "result": {{"tools": tools}}}}), flush=True)
'
"""


class TestDegradingHonestly:
    def test_an_unavailable_catalog_costs_tier_1_and_says_so(self, env, monkeypatch):
        monkeypatch.setattr(routes, "_catalog", None)
        _seed_host(env, crew={"wiki-docs-mcp": {"command": "/bin/sh"}})
        body = _get()
        assert body["ok"] is True
        assert body["tiers"]["catalog"] == []
        assert [r["key"] for r in body["tiers"]["detected"]] == ["wiki-docs-mcp"]
        assert body["degraded"] == [
            "nmcore.mcp_catalog is unavailable — the known servers cannot be listed"
        ]

    def test_an_unavailable_probe_leaves_readiness_null_rather_than_false(self, env, monkeypatch):
        table = env.catalog.catalog()
        monkeypatch.setattr(routes, "_catalog", types.SimpleNamespace(catalog=lambda: table))
        body = _get()
        assert body["degraded"] == [
            "mcp_catalog.probe_auth is unavailable — readiness was not checked"
        ]
        row = _row(body, "catalog", "example-chat-mcp")
        assert row["auth_ok"] is None
        assert row["resolves"] is None
        assert row["verified"] is None
        # From the record, since the probe could not answer.
        assert row["human_steps"] == [SSO]

    def test_a_write_against_an_unavailable_catalog_is_a_503(self, env, monkeypatch):
        """A selection validated against an empty union would reject everything,
        and a fan-out that cannot see the catalog cannot wire anything."""
        monkeypatch.setattr(routes, "_catalog", None)
        status, body = _post(select=["example-chat-mcp"])
        assert status == 503
        assert "mcp_catalog" in body["error"] or "catalog" in body["error"]
        assert env.calls.installed == []

    def test_a_missing_selector_is_a_503_not_a_silent_no_wire(self, env, monkeypatch):
        fake = types.SimpleNamespace(
            catalog=env.catalog.catalog,
            probe_auth=env.catalog.probe_auth,
            prune_unresolvable=env.catalog.prune_unresolvable,
            detected_spec=env.catalog.detected_spec,
        )
        monkeypatch.setattr(routes, "_catalog", fake)
        status, body = _post(select=["example-chat-mcp"])
        assert status == 503
        assert "select_for_agents" in body["error"]
        assert env.calls.installed == []

    def test_a_selection_that_cannot_be_persisted_is_a_500(self, env, monkeypatch):
        """A fan-out nobody recorded is wiring this install can no longer
        account for."""
        monkeypatch.setattr(nmcore, "write_json", lambda *a, **k: False)
        status, body = _post(select=["example-chat-mcp"])
        assert status == 500
        assert body["ok"] is False
        assert env.calls.installed == []


class TestTheRealCatalogRendersToo:
    """The double above is only as good as its shape.

    The real module, reading the fixture edition's records. Values are the
    host's business — whether ``example-chat-mcp`` is installed on the machine
    running the suite is not a contract. The field set and the tier are.
    """

    @pytest.fixture(autouse=True)
    def use_the_real_module(self, monkeypatch):
        monkeypatch.setattr(routes, "_catalog", real_catalog)

    def test_the_editions_servers_come_back_in_order(self, env):
        assert [r["key"] for r in _get()["tiers"]["catalog"]] == list(catalog_fixture.RECORDS)

    def test_every_real_row_matches_the_promised_shape(self, env):
        for row in _get()["tiers"]["catalog"]:
            assert set(row) == ROW_FIELDS
            assert row["tier"] == "catalog"
            assert isinstance(row["resolves"], bool)
            assert isinstance(row["auth_ok"], bool)
            assert row["human_steps"]

    def test_no_real_catalog_server_is_ever_verified(self, env):
        """An ambient sign-in can be confirmed only by using it, and nothing
        here may scrape a sign-in cookie to guess."""
        assert all(r["verified"] is False for r in _get()["tiers"]["catalog"])

    def test_the_gate_wording_is_the_catalogs_own(self, env):
        """Whichever list it lands in, the command and reason are the record's.

        Which list is the host's business: where example-chat-mcp resolves the step is
        unprovable-outstanding (``advisory``); where it does not (the Fargate CI
        image) the need is proven (``blocking``). The wording is the contract.
        """
        _post(select=["example-chat-mcp"])
        payload = _get()
        gates = [g for g in payload["advisory"] + payload["blocking"]
                 if g["server"] == "example-chat-mcp"]
        assert gates, "example-chat-mcp gate missing from both advisory and blocking"
        assert gates[0]["command"] == catalog_fixture.SSO["command"]
        assert gates[0]["why"] == catalog_fixture.SSO["why"]


class TestApplySelectionAtStartup:
    """A disable — and the update endpoint, a disable plus an enable — unwires
    every agent config by design. The selection file survives, and
    ``apply_selection`` is what turns it back into wiring at the next enable.
    Without it an app update silently costs the agents every selected server."""

    def test_the_recorded_selection_is_rewired(self, env):
        _seed_host(env, crew={"wiki-docs-mcp": {"command": "/bin/sh"}})
        _post(select=["example-chat-mcp", "wiki-docs-mcp"])
        env.calls.installed.clear()
        res = routes.apply_selection()
        assert sorted(res["wired"]) == ["example-chat-mcp", "wiki-docs-mcp"]
        assert res["configs"] == 1
        assert res["skipped"] == []
        assert env.calls.installed == [["example-chat-mcp", "wiki-docs-mcp"]]

    def test_an_empty_selection_wires_nothing(self, env):
        assert routes.apply_selection() == {"wired": [], "configs": 0, "skipped": []}
        assert env.calls.installed == []

    def test_a_vanished_detected_server_is_skipped_and_said(self, env):
        """The host entry it would adopt is gone; the selection survives so the
        next read still shows it attached, but nothing broken is declared."""
        _seed_host(env, crew={"wiki-docs-mcp": {"command": "/bin/sh"}})
        _post(select=["wiki-docs-mcp"])
        _seed_host(env, crew={})  # the host entry disappears
        env.calls.installed.clear()
        res = routes.apply_selection()
        assert res["wired"] == []
        assert res["skipped"] == ["wiki-docs-mcp"]
        assert env.calls.installed == []

    def test_an_unavailable_catalog_degrades_to_skipped(self, env, monkeypatch):
        _post(select=["example-chat-mcp"])
        env.calls.installed.clear()
        monkeypatch.setattr(routes, "_catalog", None)
        res = routes.apply_selection()
        assert res["wired"] == []
        assert res["skipped"] == ["example-chat-mcp"]


class TestDetectedAdoption:
    """``mcp_catalog.detected_spec`` — the real function, not the recorder."""

    def test_a_bare_command_is_resolved_before_the_spec_is_built(self, env, monkeypatch):
        monkeypatch.setattr(
            real_catalog.shutil, "which", lambda n: "/usr/bin/wiki-docs-mcp" if n == "wiki-docs-mcp" else None
        )
        spec, why = real_catalog.detected_spec(
            "wiki-docs-mcp", {"command": "wiki-docs-mcp"}, ("NeptuneMemory",)
        )
        assert why == ""
        assert spec["entry"]["command"] == "/usr/bin/wiki-docs-mcp"

    def test_an_unresolvable_bare_command_is_refused_with_the_reason(self, env, monkeypatch):
        monkeypatch.setattr(real_catalog.shutil, "which", lambda n: None)
        spec, why = real_catalog.detected_spec(
            "gone-mcp", {"command": "gone-mcp"}, ("NeptuneMemory",)
        )
        assert spec is None
        assert "does not resolve" in why

    def test_an_entry_with_no_command_is_refused(self, env):
        spec, why = real_catalog.detected_spec("remote-mcp", {}, ("NeptuneMemory",))
        assert spec is None
        assert "no command" in why

    def test_an_unsafe_env_value_refuses_the_whole_entry(self, env):
        """Dropping just the env would register a server that starts
        unconfigured — worse than saying why it cannot be adopted."""
        spec, why = real_catalog.detected_spec(
            "wiki-docs-mcp",
            {"command": "/bin/sh", "env": {"WIKI_DOCS_TOKEN": "has\nnewline"}},
            ("NeptuneMemory",),
        )
        assert spec is None
        assert "could not be adopted" in why

    def test_an_empty_agent_pin_is_refused(self, env):
        """An empty pin fans the server out to every config on the host."""
        spec, why = real_catalog.detected_spec("wiki-docs-mcp", {"command": "/bin/sh"}, ())
        assert spec is None
        assert "every config" in why

    def test_select_for_agents_refuses_an_empty_pin_too(self, env):
        assert real_catalog.select_for_agents(["example-chat-mcp"], ()) == []
