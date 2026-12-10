# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for N-server MCP wiring and the optional-server catalog.

The single-server suite lives in ``test_kirocrew_app.py``; this one covers what
generalizing to N added, and the guard that was missing when 17 of 104 real agent
configs were poisoned by a leaked tmpdir:

* install/remove of several servers at once, idempotent both ways,
* the refusal to declare a server whose data dir or interpreter is gone,
* the heal — ``repair_agent_mcp`` reconstructing the exact live failure,
* the catalog's resolve-beyond-PATH, auth reporting and prune,
* reads auto-approved, writes never, ``tools`` never created where absent.

Every test here pins ``HOME`` and ``KIROCREW_HOME`` under ``tmp_path``. The
autouse fixture in ``conftest.py`` does it for the whole suite; the fixtures
below restate it because the convention not holding is what broke this host.

Run: ``python3 -m pytest integrations/kirocrew/test/test_wiring_multi.py -q``
"""

from __future__ import annotations

import builtins
import json
import os
import re
import sys
from pathlib import Path

import pytest

APP_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_ROOT))

import nmcore  # noqa: E402
from nmcore import mcp_catalog, wiring  # noqa: E402

import catalog_fixture  # noqa: E402

SHIM = "/opt/nm/bin/nm-kirocrew-mcp-shim"


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    """An existing app data dir, isolated from the real one."""
    d = Path(os.path.realpath(tmp_path)) / "data"
    d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(d))
    return d


@pytest.fixture()
def agents(tmp_path, monkeypatch):
    """A ``~/.kiro/agents`` under tmp, with the three shapes that matter."""
    home = Path(os.path.realpath(tmp_path)) / "home"
    d = home / ".kiro" / "agents"
    d.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("KIROCREW_HOME", str(home / ".kiro" / "crew"))
    (d / "kirocrew.json").write_text(
        json.dumps({"name": "kirocrew", "mcpServers": {"kept-mcp": {"command": "x"}}}),
        encoding="utf-8",
    )
    (d / "gated.json").write_text(
        json.dumps({
            "name": "gated",
            "tools": ["fs_read", "@kept-mcp"],
            "allowedTools": ["fs_read"],
            "mcpServers": {},
        }),
        encoding="utf-8",
    )
    (d / "no-allowlist.json").write_text(json.dumps({"name": "bare"}), encoding="utf-8")
    return d


def _spec(name, command=None, read_tools=(), args=None, agents=()):
    return wiring.mcp_spec(
        name,
        command or sys.executable,
        args if args is not None else ["/opt/tool/server.js"],
        None,
        read_tools,
        agents=agents,
    )


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# ============================================================================
# Spec validation
# ============================================================================


class TestMcpSpec:
    def test_a_relative_command_is_rejected(self, data_dir):
        """The value is exec'd directly; a bare name resolves against whatever
        PATH the spawning process happened to have."""
        assert wiring.mcp_spec("relay-mcp", "relay-mcp") is None

    @pytest.mark.parametrize("name", ["Relay", "9mcp", "", "a" * 80, "relay mcp"])
    def test_a_bad_server_name_is_rejected(self, data_dir, name):
        assert wiring.mcp_spec(name, sys.executable) is None

    def test_a_tool_name_with_a_ref_separator_is_rejected(self, data_dir):
        """``@a/b/c`` would name a tool on a server nobody declared."""
        assert wiring.mcp_spec("relay-mcp", sys.executable, read_tools=["a/b"]) is None

    def test_an_env_value_with_a_newline_is_rejected(self, data_dir):
        assert wiring.mcp_spec("relay-mcp", sys.executable, env={"A": "x\ny"}) is None

    def test_a_lowercase_env_name_is_rejected(self, data_dir):
        assert wiring.mcp_spec("relay-mcp", sys.executable, env={"path": "/x"}) is None

    def test_an_empty_env_is_omitted_from_the_entry(self, data_dir):
        """Kept byte-identical to what the prior art wrote, so an install that
        finds an existing entry does not churn it."""
        spec = _spec("relay-mcp")
        assert "env" not in spec["entry"]


#: An example credential session, in the shape of
#: ``EditionContext.credential_session``. Which variables the sandbox broker
#: needs is the edition's data (``child_env``; T148, T181), so the public
#: tests name a made-up one and the real one is checked in edition/test.
EXAMPLE_SESSION = {"path_part": ".example-session",
                   "child_env": ("EXAMPLE_BROKER_URL",), "refresh_needs": "x"}


def _use_session(monkeypatch, session):
    """Make the app tree's edition context carry ``session``."""
    import types

    from nmcore import edition as nm_edition

    ctx = types.SimpleNamespace(credential_session=session)
    monkeypatch.setattr(nm_edition, "tree_context", lambda root=None, edition=None: ctx)


class TestSandboxPassthroughEnv:
    """The scope shim forwards the agent credential sandbox's vars as ``${VAR}``.

    Measured: a headless ``kiro-cli chat --no-interactive`` (the worker
    supervisor's launch) does not hand these to MCP children, so the server
    could not see its sandbox and died with ProfileNotFound. The validator
    exception that lets them through must stay exactly this narrow.

    The list is the AWS file variables plus the edition's
    ``credential_session.child_env`` (T181); these cases use an example
    session whose broker variable is ``EXAMPLE_BROKER_URL``.
    """

    KEYS = ("AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE", "EXAMPLE_BROKER_URL")

    @pytest.fixture(autouse=True)
    def _example_session(self, monkeypatch):
        _use_session(monkeypatch, dict(EXAMPLE_SESSION))

    def test_the_shim_spec_forwards_each_sandbox_var_as_its_own_reference(self, data_dir):
        spec = wiring.scope_shim_spec(Path(SHIM), data_dir)
        assert spec is not None, "the validator must not reject the shim's own spec"
        env = spec["entry"]["env"]
        for key in self.KEYS:
            assert env[key] == "${" + key + "}"
        assert env["NM_KIROCREW_DATA_DIR"] == str(data_dir)
        assert env["AWS_EC2_METADATA_DISABLED"] == "true"

    @pytest.mark.parametrize("key", KEYS)
    def test_the_exact_self_reference_is_accepted(self, data_dir, key):
        spec = wiring.mcp_spec("relay-mcp", sys.executable, env={key: "${" + key + "}"})
        assert spec is not None and spec["entry"]["env"][key] == "${" + key + "}"

    @pytest.mark.parametrize(
        "env",
        [
            # A pass-through key naming a DIFFERENT variable.
            {"AWS_CONFIG_FILE": "${HOME}"},
            {"AWS_SHARED_CREDENTIALS_FILE": "${AWS_CONFIG_FILE}"},
            # Self-reference with anything around it.
            {"EXAMPLE_BROKER_URL": "${EXAMPLE_BROKER_URL}/x"},
            {"AWS_CONFIG_FILE": " ${AWS_CONFIG_FILE}"},
            # The env: form kiro-cli does not expand.
            {"AWS_CONFIG_FILE": "${env:AWS_CONFIG_FILE}"},
            # A non-pass-through key using the same shape.
            {"AWS_PROFILE": "${AWS_PROFILE}"},
            {"NEPTUNE_GRAPH_ID": "${NEPTUNE_GRAPH_ID}"},
            # A broker-shaped variable the edition did not name (T181).
            {"OTHER_BROKER_URL": "${OTHER_BROKER_URL}"},
        ],
    )
    def test_every_other_expansion_is_still_rejected(self, data_dir, env):
        assert wiring.mcp_spec("relay-mcp", sys.executable, env=env) is None

    def test_a_pass_through_key_with_a_plain_value_follows_the_normal_rule(self, data_dir):
        spec = wiring.mcp_spec(
            "relay-mcp", sys.executable, env={"AWS_CONFIG_FILE": "/home/u/.aws/config"}
        )
        assert spec is not None

    def test_the_two_modules_share_one_key_list(self):
        assert wiring.SANDBOX_PASSTHROUGH_ENV is nmcore.SANDBOX_PASSTHROUGH_ENV

    def test_the_public_list_names_only_the_aws_files(self):
        """T181: the broker's own variables are the edition's, never the app's."""
        assert nmcore.SANDBOX_PASSTHROUGH_ENV == ("AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE")

    def test_the_env_block_is_the_aws_files_plus_the_editions_child_env(self, data_dir):
        """T181: scope_shim_spec builds its pass-through block from the
        edition's ``credential_session.child_env`` at install time."""
        assert nmcore.passthrough_env() == nmcore.SANDBOX_PASSTHROUGH_ENV + ("EXAMPLE_BROKER_URL",)
        env = wiring.scope_shim_spec(Path(SHIM), data_dir)["entry"]["env"]
        forwarded = {k for k, v in env.items() if v == "${" + k + "}"}
        assert forwarded == set(nmcore.SANDBOX_PASSTHROUGH_ENV) | {"EXAMPLE_BROKER_URL"}

    def test_a_tree_with_no_session_passes_no_broker_variable(self, data_dir, monkeypatch):
        """T181: a public edition (no credential session) forwards only the
        AWS file variables, and a broker variable's self-reference is refused."""
        _use_session(monkeypatch, None)
        assert nmcore.passthrough_env() == nmcore.SANDBOX_PASSTHROUGH_ENV
        env = wiring.scope_shim_spec(Path(SHIM), data_dir)["entry"]["env"]
        forwarded = {k for k, v in env.items() if v == "${" + k + "}"}
        assert forwarded == set(nmcore.SANDBOX_PASSTHROUGH_ENV)
        assert wiring.mcp_spec(
            "relay-mcp", sys.executable, env={"EXAMPLE_BROKER_URL": "${EXAMPLE_BROKER_URL}"}) is None

    def test_an_edition_that_cannot_load_forwards_only_the_aws_files(self, data_dir, monkeypatch):
        """Never fail an install: an edition that cannot load adds nothing
        (the server's own startup check then refuses to serve)."""
        from nmcore import edition as nm_edition

        def boom(root=None, edition=None):
            raise nm_edition.EditionUnavailable("broken companion")

        monkeypatch.setattr(nm_edition, "tree_context", boom)
        assert nmcore.passthrough_env() == nmcore.SANDBOX_PASSTHROUGH_ENV
        assert wiring.scope_shim_spec(Path(SHIM), data_dir) is not None


class TestThisTreesPassthroughEnv:
    """The real tree, no stub (T181): the internal tree adds its companion's
    variables, a public export (no credential session) adds none."""

    def test_this_trees_block_is_its_own_editions_child_env(self, data_dir):
        from neptune_memory import plugins
        from nmcore import edition as nm_edition

        child = tuple(plugins.credential_session(nm_edition.tree_context()).get("child_env") or ())
        assert nmcore.passthrough_env() == nmcore.SANDBOX_PASSTHROUGH_ENV + child
        env = wiring.scope_shim_spec(Path(SHIM), data_dir)["entry"]["env"]
        forwarded = {k for k, v in env.items() if v == "${" + k + "}"}
        assert forwarded == set(nmcore.SANDBOX_PASSTHROUGH_ENV + child)


class TestDropUnexpandedSandboxEnv:
    """Outside a sandbox the host leaves ``${VAR}`` empty or literal; the shim
    must drop it, or ``AWS_SHARED_CREDENTIALS_FILE=""`` hides ~/.aws/credentials."""

    @pytest.mark.parametrize(
        "val", ["", "   ", "${AWS_SHARED_CREDENTIALS_FILE}", "${env:AWS_SHARED_CREDENTIALS_FILE}"]
    )
    def test_an_empty_or_unexpanded_value_is_removed(self, val):
        environ = {"AWS_SHARED_CREDENTIALS_FILE": val, "OTHER": "${KEEP}"}
        dropped = nmcore.drop_unexpanded_sandbox_env(environ)
        assert dropped == ["AWS_SHARED_CREDENTIALS_FILE"]
        assert "AWS_SHARED_CREDENTIALS_FILE" not in environ
        assert environ["OTHER"] == "${KEEP}", "only the pass-through keys are touched"

    def test_a_real_sandbox_value_is_kept_and_still_detected(self, monkeypatch):
        # Which directory is the session file is the edition's data (T148):
        # An example one here, the real one in edition/test.
        from nmcore import edition as nm_edition
        import types

        ctx = types.SimpleNamespace(credential_session=dict(EXAMPLE_SESSION))
        monkeypatch.setattr(nm_edition, "tree_context", lambda root=None, edition=None: ctx)
        session = "/Users/u/.example-session/4f2c/creds"
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", session)
        monkeypatch.setenv("EXAMPLE_BROKER_URL", "http://127.0.0.1:50123")
        assert nmcore.drop_unexpanded_sandbox_env(os.environ) == []
        assert os.environ["AWS_SHARED_CREDENTIALS_FILE"] == session
        assert nmcore._in_credential_sandbox()

    def test_an_unexpanded_edition_variable_is_removed_too(self, monkeypatch):
        """T181: the edition's child_env keys are pass-through keys as well."""
        _use_session(monkeypatch, dict(EXAMPLE_SESSION))
        environ = {"EXAMPLE_BROKER_URL": "${EXAMPLE_BROKER_URL}", "OTHER_BROKER_URL": ""}
        assert nmcore.drop_unexpanded_sandbox_env(environ) == ["EXAMPLE_BROKER_URL"]
        assert environ == {"OTHER_BROKER_URL": ""}, "a variable the edition did not name is untouched"

    def test_absent_vars_are_left_absent(self):
        environ = {"PATH": "/usr/bin"}
        assert nmcore.drop_unexpanded_sandbox_env(environ) == []
        assert environ == {"PATH": "/usr/bin"}

    def test_after_dropping_the_profile_path_is_used_again(self, monkeypatch):
        """The end state that matters outside a sandbox: graph_env names the profile."""
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "${AWS_SHARED_CREDENTIALS_FILE}")
        nmcore.drop_unexpanded_sandbox_env(os.environ)
        env = nmcore.graph_env({"aws_profile": "neptune-memory", "graph_id": "g-x"})
        assert env.get("AWS_PROFILE") == "neptune-memory"


class TestShimExecsWithACleanSandboxEnv:
    """The real shim, exec'ing a fake server that dumps the env it received."""

    def _run(self, tmp_path, data_dir, extra):
        import subprocess

        dump = tmp_path / "env.json"
        fake = tmp_path / "fake-neptune-memory-mcp"
        fake.write_text(
            f"#!{sys.executable}\nimport json, os\n"
            f"open({str(dump)!r}, 'w').write(json.dumps(dict(os.environ)))\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        (data_dir / "config.json").write_text(
            json.dumps({"aws_profile": "neptune-memory", "graph_id": "g-x"}), encoding="utf-8"
        )
        home = tmp_path / "home"
        home.mkdir(exist_ok=True)
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(home),
            "KIROCREW_HOME": str(home / ".kiro" / "crew"),
            "NM_KIROCREW_DATA_DIR": str(data_dir),
            "NM_NEPTUNE_MEMORY_MCP": str(fake),
            # The shim prepares the server's USI session file from this
            # checkout's session_identity; the stub server has no install.
            "NEPTUNE_MEMORY_HOME": str(APP_ROOT.parent.parent),
            **extra,
        }
        proc = subprocess.run(
            [sys.executable, str(APP_ROOT / "bin" / "nm-kirocrew-mcp-shim")],
            env=env, capture_output=True, text=True, timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
        return json.loads(dump.read_text(encoding="utf-8"))

    @staticmethod
    def _child_env():
        """This tree's edition's broker variables (none on a public tree)."""
        from neptune_memory import plugins
        from nmcore import edition as nm_edition

        return tuple(plugins.credential_session(nm_edition.tree_context()).get("child_env") or ())

    def test_unexpanded_vars_are_dropped_and_the_profile_is_named(self, tmp_path, data_dir):
        child = self._child_env()
        got = self._run(tmp_path, data_dir, {
            "AWS_SHARED_CREDENTIALS_FILE": "${AWS_SHARED_CREDENTIALS_FILE}",
            "AWS_CONFIG_FILE": "",
            **{k: "${" + k + "}" for k in child},
        })
        for key in ("AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE") + child:
            assert key not in got
        assert got["AWS_PROFILE"] == "neptune-memory"

    def test_real_sandbox_vars_pass_through_and_withhold_the_profile(self, tmp_path, data_dir):
        """The real shim asks this tree's edition which file is the session
        File (T148). A tree whose edition has one withholds
        the profile inside it; a tree whose edition has none (the public
        build) names the profile for any path, since nothing is vended."""
        from nmcore import edition as nm_edition

        session = getattr(nm_edition.tree_context(), "credential_session", None) or {}
        part = session.get("path_part") or ".example-session"
        sandbox = {
            "AWS_SHARED_CREDENTIALS_FILE": f"/Users/u/{part}/4f2c/creds",
            "AWS_CONFIG_FILE": f"/Users/u/{part}/4f2c/config",
            **{k: "http://127.0.0.1:50123" for k in session.get("child_env") or ()},
        }
        got = self._run(tmp_path, data_dir, sandbox)
        for key, val in sandbox.items():
            assert got[key] == val
        if session:
            assert "AWS_PROFILE" not in got, "the sandbox masks ~/.aws; naming a profile kills the server"
        else:
            assert got["AWS_PROFILE"] == "neptune-memory"


# ============================================================================
# N-server fan-out
# ============================================================================


class TestMultiServerInstall:
    def test_every_server_lands_in_every_config(self, data_dir, agents):
        res = wiring.install_agent_mcp_servers([_spec("relay-mcp"), _spec("added-mcp")])
        assert res["total"] == 3
        assert sorted(res["added"]) == ["gated", "kirocrew", "no-allowlist"]
        for path in agents.glob("*.json"):
            declared = _read(path)["mcpServers"]
            assert {"relay-mcp", "added-mcp"} <= set(declared), path.name
        # And the agent's own server is still there, byte for byte.
        assert _read(agents / "kirocrew.json")["mcpServers"]["kept-mcp"] == {"command": "x"}

    def test_install_is_idempotent(self, data_dir, agents):
        specs = [_spec("relay-mcp"), _spec("added-mcp")]
        wiring.install_agent_mcp_servers(specs)
        before = {p.name: p.stat().st_mtime_ns for p in agents.glob("*.json")}
        second = wiring.install_agent_mcp_servers(specs)
        assert second["added"] == []
        assert {p.name: p.stat().st_mtime_ns for p in agents.glob("*.json")} == before

    def test_an_entry_carries_only_keys_kas_can_hoist(self, data_dir, agents):
        """KiroCrew's KAS backend gives the session token only to Crew servers it
        can hoist, and it hoists an entry only when every key is in this set. An
        explicit ``"disabled": False`` left kirocrew-core un-hoisted, untokened,
        and refusing every tool as identity_unattested (2026-11-02)."""
        spec = wiring.mcp_spec("kirocrew-core", sys.executable, ["mcp-core"], {"A": "b"})
        assert set(spec["entry"]) <= {"command", "args", "env", "type"}

    @pytest.mark.parametrize("builder", ["core_server_spec", "cron_server_spec"])
    def test_the_crew_server_specs_are_hoistable(self, data_dir, agents, monkeypatch, builder):
        """The two entries that actually need the KAS session identity, built by
        the real builders, not by hand."""
        monkeypatch.setattr(
            wiring, "_kirocrew_subcommand", lambda name, sub: (sys.executable, [sub])
        )
        spec = getattr(wiring, builder)()
        assert spec is not None
        assert set(spec["entry"]) <= {"command", "args", "env", "type"}

    def test_a_recorded_row_with_disabled_false_does_not_write_it_back(
        self, data_dir, agents
    ):
        """An upgraded host has the key in BOTH the agent config and the install
        record, and every install or repair replays the record. A replay that
        carried the key would write it straight back. Installing an unrelated
        server must converge both."""
        old = {**_spec("pippin-mcp")["entry"], "disabled": False}
        (data_dir / "mcp-servers.json").write_text(
            json.dumps({"servers": {"pippin-mcp": {
                "name": "pippin-mcp", "command": old["command"], "marker": "",
                "read_tools": [], "agents": [], "entry": old,
            }}}),
            encoding="utf-8",
        )
        doc = _read(agents / "kirocrew.json")
        doc["mcpServers"]["pippin-mcp"] = dict(old)
        (agents / "kirocrew.json").write_text(json.dumps(doc), encoding="utf-8")
        wiring.install_agent_mcp_servers([_spec("slack-mcp")])
        assert "disabled" not in _read(agents / "kirocrew.json")["mcpServers"]["pippin-mcp"]
        row = _read(data_dir / "mcp-servers.json")["servers"]["pippin-mcp"]
        assert "disabled" not in row["entry"]

    def test_a_recorded_disabled_true_is_left_as_recorded(self, data_dir, agents):
        row = {"name": "x", "entry": {"command": "/bin/x", "disabled": True}}
        (data_dir / "mcp-servers.json").write_text(
            json.dumps({"servers": {"x": row}}), encoding="utf-8"
        )
        assert wiring._recorded_specs()["x"]["entry"]["disabled"] is True

    def test_an_older_entry_with_disabled_false_is_rewritten_without_it(
        self, data_dir, agents
    ):
        spec = _spec("slack-mcp")
        doc = _read(agents / "kirocrew.json")
        doc["mcpServers"]["slack-mcp"] = {**spec["entry"], "disabled": False}
        (agents / "kirocrew.json").write_text(json.dumps(doc), encoding="utf-8")
        assert "kirocrew" in wiring.install_agent_mcp_servers([spec])["added"]
        assert _read(agents / "kirocrew.json")["mcpServers"]["slack-mcp"] == spec["entry"]

    def test_a_second_install_keeps_the_first_servers(self, data_dir, agents):
        """Installing relay must not drop the shim, and the reverse.

        The per-turn repair knows only about the shim, so the union has to come
        off disk or every catalog server dies at the next agent-manager re-render.
        """
        wiring.install_agent_mcp(Path(SHIM), data_dir)
        wiring.install_agent_mcp_servers([_spec("relay-mcp")])
        doc = _read(agents / "kirocrew.json")
        assert "neptune-memory" in doc["mcpServers"]
        assert "relay-mcp" in doc["mcpServers"]

    def test_removal_is_surgical_and_idempotent(self, data_dir, agents):
        wiring.install_agent_mcp_servers([_spec("relay-mcp"), _spec("added-mcp")])
        assert wiring.remove_agent_mcp_servers(["relay-mcp"]) == 3
        assert wiring.remove_agent_mcp_servers(["relay-mcp"]) == 0
        doc = _read(agents / "kirocrew.json")
        assert "relay-mcp" not in doc["mcpServers"]
        assert "added-mcp" in doc["mcpServers"]
        assert doc["mcpServers"]["kept-mcp"] == {"command": "x"}

    def test_removal_drops_both_ref_kinds(self, data_dir, agents):
        wiring.install_agent_mcp_servers([_spec("relay-mcp", read_tools=["search"])])
        doc = _read(agents / "gated.json")
        assert "@relay-mcp" in doc["tools"]
        assert "@relay-mcp/search" in doc["allowedTools"]
        wiring.remove_agent_mcp_servers(["relay-mcp"])
        doc = _read(agents / "gated.json")
        # No dangling ref naming a server that is gone.
        assert not any(t.startswith("@relay-mcp") for t in doc["tools"])
        assert not any(t.startswith("@relay-mcp") for t in doc["allowedTools"])

    def test_removal_preserves_foreign_allowed_tools_grants(self, data_dir, agents):
        """Removal takes back only what the install added to allowedTools (the
        spec's read_tools). bin/setup writes ~50 @<server>/<tool> grants of its
        own into the NeptuneMemory agent configs; the old blanket prefix-strip
        deleted them on every app rewire, and --no-interactive workers then had
        every tool auto-rejected — they could not even TaskUpdate themselves
        blocked (observed 2026-09-23)."""
        (agents / "gated.json").write_text(
            json.dumps({
                "name": "gated",
                "tools": ["fs_read"],
                # bin/setup-style grants, written by another installer.
                "allowedTools": ["@relay-mcp/TaskGet", "@relay-mcp/TaskUpdate"],
                "mcpServers": {},
            }),
            encoding="utf-8",
        )
        wiring.install_agent_mcp_servers([_spec("relay-mcp", read_tools=["search"])])
        doc = _read(agents / "gated.json")
        assert "@relay-mcp/search" in doc["allowedTools"]
        wiring.remove_agent_mcp_servers(["relay-mcp"])
        doc = _read(agents / "gated.json")
        # The install's own read-tool grant is gone; the foreign grants stay.
        assert "@relay-mcp/search" not in doc["allowedTools"]
        assert "@relay-mcp/TaskGet" in doc["allowedTools"]
        assert "@relay-mcp/TaskUpdate" in doc["allowedTools"]
        # tools refs to the gone server are dropped regardless of writer.
        assert not any(t.startswith("@relay-mcp") for t in doc["tools"])

    def test_a_similar_prefix_survives_removal(self, data_dir, agents):
        (agents / "gated.json").write_text(
            json.dumps({
                "name": "gated",
                "tools": ["@relay-mcp-extra"],
                "allowedTools": ["@relay-mcp-extra/x"],
                "mcpServers": {},
            }),
            encoding="utf-8",
        )
        wiring.install_agent_mcp_servers([_spec("relay-mcp")])
        wiring.remove_agent_mcp_servers(["relay-mcp"])
        doc = _read(agents / "gated.json")
        assert "@relay-mcp-extra" in doc["tools"]
        assert "@relay-mcp-extra/x" in doc["allowedTools"]

    def test_a_server_we_never_recorded_is_never_removed(self, data_dir, agents):
        """The conservative half of the ownership rule: with no inventory row we
        cannot prove the entry is ours, so we leave it."""
        (agents / "kirocrew.json").write_text(
            json.dumps({
                "name": "kirocrew",
                "mcpServers": {"relay-mcp": {"command": "/x/relay-mcp"}},
            }),
            encoding="utf-8",
        )
        assert wiring.remove_agent_mcp_servers(["relay-mcp"]) == 0
        assert "relay-mcp" in _read(agents / "kirocrew.json")["mcpServers"]

    def test_teardown_reaches_every_recorded_server(self, data_dir, agents):
        wiring.install_agent_mcp(Path(SHIM), data_dir)
        wiring.install_agent_mcp_servers([_spec("relay-mcp"), _spec("added-mcp")])
        assert wiring.remove_agent_mcp() == 3
        doc = _read(agents / "kirocrew.json")
        assert list(doc["mcpServers"]) == ["kept-mcp"]

    def test_a_foreign_entry_of_the_same_name_is_never_overwritten(self, data_dir, agents):
        """A different program wearing the same name is not ours to repair."""
        foreign = {"command": "/usr/bin/node", "args": ["/opt/theirs/slack.js"]}
        (agents / "kirocrew.json").write_text(
            json.dumps({"name": "kirocrew", "mcpServers": {"relay-mcp": foreign}}),
            encoding="utf-8",
        )
        res = wiring.install_agent_mcp_servers([_spec("relay-mcp")])
        assert "kirocrew" not in res["added"]
        assert res["skipped"] >= 1
        assert _read(agents / "kirocrew.json")["mcpServers"]["relay-mcp"] == foreign

    def test_the_same_program_under_the_same_name_is_repaired(self, data_dir, agents, tmp_path):
        """A catalog server another installer wrote is the same executable, so
        pointing it at the path that resolves today is a repair, not a theft."""
        (agents / "kirocrew.json").write_text(
            json.dumps({
                "name": "kirocrew",
                "mcpServers": {"relay-mcp": {"command": "/old/bin/relay-mcp", "args": []}},
            }),
            encoding="utf-8",
        )
        exe = Path(os.path.realpath(tmp_path)) / "newbin" / "relay-mcp"
        exe.parent.mkdir(parents=True)
        exe.write_text("#!/bin/sh\n", encoding="utf-8")
        exe.chmod(0o755)
        spec = _spec("relay-mcp", command=str(exe), args=[])
        assert "kirocrew" in wiring.install_agent_mcp_servers([spec])["added"]
        entry = _read(agents / "kirocrew.json")["mcpServers"]["relay-mcp"]
        assert entry == spec["entry"]

    def test_per_server_visibility_is_honoured(self, data_dir, agents):
        res = wiring.install_agent_mcp_servers([_spec("relay-mcp", agents=["gated"])])
        assert res["added"] == ["gated"]
        assert "relay-mcp" not in _read(agents / "kirocrew.json")["mcpServers"]

    def test_removal_honours_the_same_pin_as_install(self, data_dir, agents):
        """A pinned spec never reached the other configs, so its removal must
        not reach them either — even when they declare the same program under
        the same name, which the basename ownership rule would claim."""
        theirs = {"command": sys.executable, "args": ["/opt/tool/server.js"], "disabled": False}
        doc = _read(agents / "kirocrew.json")
        doc["mcpServers"]["relay-mcp"] = theirs
        (agents / "kirocrew.json").write_text(json.dumps(doc), encoding="utf-8")
        wiring.install_agent_mcp_servers([_spec("relay-mcp", agents=["gated"])])
        assert wiring.remove_agent_mcp_servers(["relay-mcp"]) == 1
        assert "relay-mcp" not in _read(agents / "gated.json")["mcpServers"]
        assert _read(agents / "kirocrew.json")["mcpServers"]["relay-mcp"] == theirs

    def test_unchecking_an_adopted_server_leaves_its_origin_agent_alone(
        self, data_dir, agents
    ):
        """The live bug: an adopted detected server's recorded entry is copied
        verbatim from some other agent's own config, so the ownership test
        matches the origin entry by construction. Unchecking
        ``elasticache-athena-mcp`` must strip it from the NeptuneMemory pins
        only — never from ``elasticache-bi-v3test``'s own declaration."""
        origin_entry = {"command": sys.executable, "args": ["/opt/ec/athena.js"]}
        (agents / "elasticache-bi-v3test.json").write_text(
            json.dumps({
                "name": "elasticache-bi-v3test",
                "mcpServers": {"elasticache-athena-mcp": origin_entry},
            }),
            encoding="utf-8",
        )
        spec, why = mcp_catalog.detected_spec(
            "elasticache-athena-mcp", origin_entry, agents=["gated"]
        )
        assert spec is not None, why
        res = wiring.install_agent_mcp_servers([spec])
        assert res["added"] == ["gated"]
        assert wiring.remove_agent_mcp_servers(["elasticache-athena-mcp"]) == 1
        assert "elasticache-athena-mcp" not in _read(agents / "gated.json")["mcpServers"]
        kept = _read(agents / "elasticache-bi-v3test.json")["mcpServers"]
        assert kept["elasticache-athena-mcp"] == origin_entry

    def test_no_agents_dir_is_not_an_error(self, data_dir, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(Path(os.path.realpath(tmp_path)) / "empty"))
        assert wiring.install_agent_mcp_servers([_spec("relay-mcp")]) == {
            "added": [],
            "skipped": 0,
            "total": 0,
        }
        assert wiring.remove_agent_mcp_servers(["relay-mcp"]) == 0


# ============================================================================
# Allowlists — the half that decides what runs without asking
# ============================================================================


class TestAllowlists:
    def test_reads_are_auto_approved_and_writes_are_not(self, data_dir, agents):
        spec = _spec("relay-mcp", read_tools=["search", "lookup_user"])
        wiring.install_agent_mcp_servers([spec])
        doc = _read(agents / "gated.json")
        assert "@relay-mcp/search" in doc["allowedTools"]
        assert "@relay-mcp/lookup_user" in doc["allowedTools"]
        # The write is invocable — the server-level ref is in ``tools`` — but it
        # prompts, because it is not in allowedTools.
        assert "@relay-mcp" in doc["tools"]
        assert "@relay-mcp/post_message" not in doc["allowedTools"]

    def test_the_server_level_ref_never_reaches_allowed_tools(self, data_dir, agents):
        """``@relay-mcp`` in allowedTools auto-approves its writes too."""
        wiring.install_agent_mcp_servers([_spec("relay-mcp", read_tools=["search"])])
        assert "@relay-mcp" not in _read(agents / "gated.json")["allowedTools"]

    def test_an_absent_tools_key_is_never_created(self, data_dir, agents):
        """An absent ``tools`` means "no allowlist" and every tool is available.
        Creating it to hold one entry would restrict the agent to this server."""
        wiring.install_agent_mcp_servers([_spec("relay-mcp", read_tools=["search"])])
        doc = _read(agents / "no-allowlist.json")
        assert "relay-mcp" in doc["mcpServers"]
        assert "tools" not in doc
        assert "allowedTools" not in doc

    def test_refs_are_not_duplicated(self, data_dir, agents):
        specs = [_spec("relay-mcp", read_tools=["search"])]
        wiring.install_agent_mcp_servers(specs)
        wiring.install_agent_mcp_servers(specs)
        doc = _read(agents / "gated.json")
        assert doc["tools"].count("@relay-mcp") == 1
        assert doc["allowedTools"].count("@relay-mcp/search") == 1

    def test_an_aliased_allowlist_does_not_leak_the_server_ref(self, data_dir):
        """A hand-built doc can point both fields at ONE list; appending through
        either auto-approved everything mounted.

        Driven through the reconciler rather than a file, because ``json.loads``
        always hands back two distinct lists — so a config on disk cannot
        reproduce the aliasing the bug needs.
        """
        shared = ["fs_read", "@kept-mcp"]
        doc = {"name": "gated", "tools": shared, "allowedTools": shared, "mcpServers": {}}
        changed, refused = wiring._reconcile_agent_doc(
            doc, [_spec("relay-mcp", read_tools=["search"])]
        )
        assert changed and not refused
        assert "@relay-mcp" in doc["tools"]
        assert "@relay-mcp" not in doc["allowedTools"]
        assert "@relay-mcp/search" in doc["allowedTools"]
        assert "@relay-mcp/search" not in doc["tools"]


# ============================================================================
# The missing guard, and the heal
# ============================================================================


class TestConcurrentWritersDoNotLoseUpdates:
    """The RMW guard: mkstemp made single writes atomic, but read-merge-write
    over a shared file loses updates without a lock — two writers read the
    same snapshot and the last one silently drops the other's entry. A lost
    inventory row is permanent (teardown can never prove ownership of an
    unrecorded name), which is what makes this worth a real threaded test."""

    def test_parallel_installs_both_land_in_the_crew_registry(self, data_dir, agents, tmp_path):
        import threading
        cmds = []
        for name in ("alpha-mcp", "beta-mcp"):
            f = Path(os.path.realpath(tmp_path)) / name
            f.write_text("#!/bin/sh\n", encoding="utf-8")
            f.chmod(0o755)
            cmds.append(wiring.mcp_spec(name, str(f)))
        errs = []

        def go(spec):
            try:
                wiring.install_mcp_servers([spec])
            except Exception as e:  # noqa: BLE001
                errs.append(e)

        # run several rounds to give the race a real chance without the lock
        for _ in range(5):
            ts = [threading.Thread(target=go, args=(c,)) for c in cmds]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
        assert not errs
        doc = _read(wiring.kirocrew_config_dir() / "mcp.json")
        assert "alpha-mcp" in doc.get("mcpServers", {})
        assert "beta-mcp" in doc.get("mcpServers", {})
        inv = nmcore.read_json(nmcore.data_dir() / wiring._MCP_SERVERS_FILE, {})
        assert {"alpha-mcp", "beta-mcp"} <= set(inv.get("servers", {}))


class TestUnresolvableEntriesAreRefused:
    def test_a_nonexistent_data_dir_is_refused(self, data_dir, agents):
        """The live bug: 17 configs named a ``/tmp/pytest-of-…`` data dir that
        no longer existed, so no KiroCrew-managed agent could start the server."""
        gone = Path(os.path.realpath(data_dir)).parent / "pytest-gone" / "data"
        res = wiring.install_agent_mcp(Path(SHIM), gone)
        assert res["added"] == []
        assert res["skipped"] == res["total"] == 3
        assert "neptune-memory" not in _read(agents / "kirocrew.json").get("mcpServers", {})

    def test_a_missing_interpreter_is_refused(self, data_dir, agents):
        res = wiring.install_agent_mcp_servers([
            wiring.mcp_spec("relay-mcp", "/nonexistent/bin/relay-mcp")
        ])
        assert res["added"] == []
        assert res["skipped"] == res["total"] == 3

    def test_a_non_executable_command_is_refused(self, data_dir, agents, tmp_path):
        f = Path(os.path.realpath(tmp_path)) / "relay-mcp"
        f.write_text("data", encoding="utf-8")
        f.chmod(0o644)
        assert wiring.install_agent_mcp_servers([wiring.mcp_spec("relay-mcp", str(f))])[
            "added"
        ] == []

    def test_one_refused_server_does_not_block_the_others(self, data_dir, agents):
        res = wiring.install_agent_mcp_servers([
            _spec("relay-mcp"),
            wiring.mcp_spec("added-mcp", "/nonexistent/bin/added-mcp-server"),
        ])
        assert sorted(res["added"]) == ["gated", "kirocrew", "no-allowlist"]
        doc = _read(agents / "kirocrew.json")
        assert "relay-mcp" in doc["mcpServers"]
        assert "added-mcp" not in doc["mcpServers"]

    def test_the_all_refused_path_still_writes_the_stamp(self, data_dir, agents):
        """Regression: the all-refused early return skipped _write_stamp, so
        _stamp_is_stale never settled and repair_agent_mcp re-globbed the whole
        agents dir on EVERY turn for as long as the data dir stayed
        unresolvable — the poisoned-config spin the tool exists to heal."""
        gone = Path(os.path.realpath(data_dir)).parent / "pytest-gone" / "data"
        wiring.install_agent_mcp(Path(SHIM), gone)
        stamp = nmcore.read_json(
            nmcore.data_dir() / wiring._AGENT_STAMP_FILE, {})
        assert stamp.get("entries") == {}
        assert stamp.get("refused")
        # And the staleness test settles: the same desired-but-unresolvable
        # spec and the same refused state must NOT trigger a re-run.
        specs = [wiring.scope_shim_spec(Path(SHIM), gone)]
        assert wiring._stamp_is_stale(
            stamp, [], stamp["refused"]) is False
        # (the desired ENTRIES set is empty when everything is refused, which
        # is exactly what the stamp recorded — specs here documents what the
        # caller wanted, and wanting it again changes nothing)
        assert {sp["name"] for sp in specs} <= set(stamp["refused"])


class TestHookTimeoutCoversTheSchema:
    def test_outer_bound_exceeds_every_schema_legal_inner_timeout(self):
        """A config the settings page itself accepts must never get the Stop
        hook killed mid-capture: the spool is consumed before the CLI runs, so
        a kill silently loses the episode. The outer bound must exceed the
        schema maxima of the inner CLI timeouts (summed — both CLI calls run
        on the Stop path)."""
        schema = json.loads(
            (APP_ROOT / "app.json").read_text(encoding="utf-8")
        )["setup"]["configSchema"]["properties"]
        capture_max = schema["capture_timeout_ms"]["maximum"]
        context_max = schema["context_timeout_ms"]["maximum"]
        assert wiring._HOOK_TIMEOUT_SECS * 1000 > capture_max + context_max


class TestRepairHealsAPoisonedEntry:
    """The exact live failure, reconstructed.

    17 of 104 configs in ``~/.kiro/agents`` carried our own entry naming a
    ``/tmp/pytest-of-user/...`` data dir, ``/usr/bin/python3`` (3.7.16), and a
    shim path from a checkout that no longer existed. The stamp is what decides
    whether the per-turn hook even looks, so each test below pins the stamp to
    the state that makes a *different* trigger the one under test.
    """

    POISON = {
        "command": "/usr/bin/python3",
        "args": ["/gone/checkout/integrations/kirocrew/bin/nm-kirocrew-mcp-shim"],
        "env": {
            "NM_KIROCREW_DATA_DIR": "/tmp/pytest-of-user/pytest-931/test_hook_dispatch0/data",
            "AWS_EC2_METADATA_DISABLED": "true",
        },
        "disabled": False,
    }

    def _poison(self, agents, data_dir, *, stamp_matches_dir):
        for name in ("kirocrew.json", "gated.json", "no-allowlist.json"):
            doc = _read(agents / name)
            doc.setdefault("mcpServers", {})["neptune-memory"] = dict(self.POISON)
            (agents / name).write_text(json.dumps(doc), encoding="utf-8")
        nmcore.write_json(
            data_dir / "mcp-servers.json",
            {"servers": {"neptune-memory": {
                "name": "neptune-memory",
                "command": self.POISON["command"],
                "marker": "nm-kirocrew-mcp-shim",
                "read_tools": [],
                "agents": [],
                "entry": dict(self.POISON),
            }}},
        )
        nmcore.write_json(
            data_dir / "agent-mcp-stamp.json",
            {
                "fingerprint": wiring._agents_fingerprint() if stamp_matches_dir else "0:0.000:0",
                "entries": {"neptune-memory": dict(self.POISON)},
                "refused": [],
            },
        )

    def test_the_entry_is_rewritten_with_paths_that_resolve(self, data_dir, agents):
        """Fingerprint pinned to match, so the desired-entry trigger is the one
        proving the heal — a poisoned config nobody touched since is still fixed."""
        self._poison(agents, data_dir, stamp_matches_dir=True)
        res = wiring.repair_agent_mcp(Path(SHIM), data_dir)
        assert res["repaired"] and res["added"] == 3
        for name in ("kirocrew.json", "gated.json", "no-allowlist.json"):
            entry = _read(agents / name)["mcpServers"]["neptune-memory"]
            assert entry["env"]["NM_KIROCREW_DATA_DIR"] == str(data_dir)
            assert entry["args"] == [SHIM]
            assert os.access(entry["command"], os.X_OK)

    def test_a_stale_stamp_also_heals(self, data_dir, agents):
        """The live host's own state: ``agent-mcp-stamp.json`` did not match the
        directory fingerprint, so the next turn was always going to fix all 17."""
        self._poison(agents, data_dir, stamp_matches_dir=False)
        assert wiring.repair_agent_mcp(Path(SHIM), data_dir)["added"] == 3

    def test_the_heal_leaves_a_foreign_entry_alone(self, data_dir, agents):
        self._poison(agents, data_dir, stamp_matches_dir=True)
        foreign = {"command": "/usr/bin/python3", "args": ["/opt/nm/bin/mcp-server"]}
        (agents / "no-allowlist.json").write_text(
            json.dumps({"name": "bare", "mcpServers": {"neptune-memory": foreign}}),
            encoding="utf-8",
        )
        wiring.repair_agent_mcp(Path(SHIM), data_dir)
        assert _read(agents / "no-allowlist.json")["mcpServers"]["neptune-memory"] == foreign

    def test_repair_is_a_no_op_once_healed(self, data_dir, agents):
        self._poison(agents, data_dir, stamp_matches_dir=True)
        wiring.repair_agent_mcp(Path(SHIM), data_dir)
        assert wiring.repair_agent_mcp(Path(SHIM), data_dir) == {"repaired": False, "added": 0}

    def test_repair_keeps_a_catalog_server_the_hook_knows_nothing_about(self, data_dir, agents):
        """The hook passes only the shim. Everything else has to come off disk."""
        wiring.install_agent_mcp_servers(
            [_spec("relay-mcp"), wiring.scope_shim_spec(Path(SHIM), data_dir)]
        )
        (agents / "kirocrew.json").write_text(
            json.dumps({"name": "kirocrew", "mcpServers": {"kept-mcp": {"command": "x"}}}),
            encoding="utf-8",
        )
        assert wiring.repair_agent_mcp(Path(SHIM), data_dir)["added"] == 1
        doc = _read(agents / "kirocrew.json")
        assert sorted(doc["mcpServers"]) == ["kept-mcp", "neptune-memory", "relay-mcp"]

    def test_repair_retries_once_a_refusal_clears(self, data_dir, agents):
        """Neither the directory nor the desired entry changes when a missing
        data dir comes back, so the refusal has to be remembered."""
        gone = Path(os.path.realpath(data_dir)).parent / "later" / "data"
        wiring.install_agent_mcp_servers([
            _spec("relay-mcp"),
            wiring.scope_shim_spec(Path(SHIM), gone),
        ])
        assert "neptune-memory" not in _read(agents / "kirocrew.json")["mcpServers"]
        gone.mkdir(parents=True)
        res = wiring.repair_agent_mcp_servers([wiring.scope_shim_spec(Path(SHIM), gone)], data_dir)
        assert res["repaired"] and res["added"] == 3
        assert "neptune-memory" in _read(agents / "kirocrew.json")["mcpServers"]


# ============================================================================
# Crew mcp.json, N servers
# ============================================================================


class TestCrewRegistry:
    def test_several_servers_are_registered_together(self, data_dir, agents):
        assert wiring.install_mcp_servers([_spec("relay-mcp"), _spec("added-mcp")])
        doc = _read(Path(os.environ["KIROCREW_HOME"]) / "mcp.json")
        assert sorted(doc["mcpServers"]) == ["added-mcp", "relay-mcp"]

    def test_a_foreign_entry_is_not_overwritten(self, data_dir, agents):
        crew = Path(os.environ["KIROCREW_HOME"])
        crew.mkdir(parents=True, exist_ok=True)
        foreign = {"command": "/usr/bin/node", "args": ["/opt/theirs/slack.js"]}
        (crew / "mcp.json").write_text(
            json.dumps({"mcpServers": {"relay-mcp": foreign}}), encoding="utf-8"
        )
        wiring.install_mcp_servers([_spec("relay-mcp")])
        assert _read(crew / "mcp.json")["mcpServers"]["relay-mcp"] == foreign

    def test_removal_is_surgical(self, data_dir, agents):
        wiring.install_mcp_servers([_spec("relay-mcp"), _spec("added-mcp")])
        assert wiring.remove_mcp_servers(["relay-mcp"]) == 1
        assert wiring.remove_mcp_servers(["relay-mcp"]) == 0
        doc = _read(Path(os.environ["KIROCREW_HOME"]) / "mcp.json")
        assert list(doc["mcpServers"]) == ["added-mcp"]

    def test_a_command_that_does_not_resolve_is_not_registered(self, data_dir, agents):
        assert not wiring.install_mcp_servers([
            wiring.mcp_spec("relay-mcp", "/nonexistent/bin/relay-mcp")
        ])
        assert not (Path(os.environ["KIROCREW_HOME"]) / "mcp.json").exists()

    def test_the_apps_own_key_is_ours_by_construction(self, data_dir, agents):
        """This file is KiroCrew's app-merge point and ``deregister_app`` removes
        ``<app>:``-prefixed keys from it, so an entry under our own name is ours
        even with no marker to prove it. The agent configs are the opposite case."""
        crew = Path(os.environ["KIROCREW_HOME"])
        crew.mkdir(parents=True, exist_ok=True)
        (crew / "mcp.json").write_text(
            json.dumps({
                "mcpServers": {"neptune-memory": {"command": "x"}, "other": {"command": "y"}},
            }),
            encoding="utf-8",
        )
        assert wiring.remove_mcp() is True
        assert list(_read(crew / "mcp.json")["mcpServers"]) == ["other"]


class TestUnwireAll:
    def test_it_removes_every_surface_and_is_re_runnable(self, data_dir, agents):
        wiring.install_hooks(Path("/opt/nm/bin/nm-kirocrew-hook"), data_dir)
        wiring.install_mcp(Path(SHIM), data_dir)
        wiring.install_agent_mcp_servers([wiring.scope_shim_spec(Path(SHIM), data_dir)])
        first = wiring.unwire_all()
        assert first["hooks_removed"] == 4
        assert first["mcp_removed"] is True
        assert first["agent_mcp_removed"] == 3
        second = wiring.unwire_all()
        assert second["hooks_removed"] == 0
        assert second["mcp_removed"] is False
        assert second["agent_mcp_removed"] == 0


# ============================================================================
# Catalog
# ============================================================================


@pytest.fixture(autouse=True)
def fixture_catalog(monkeypatch):
    """The neutral fixture catalog in place of the app tree's edition.

    The records are the edition's (``tool_catalog()``): none in the public
    edition, the internal servers on an internal tree. These tests are about
    what the module does with records, so they bring their own; the internal
    table is pinned by ``edition/test/test_catalog_internal.py``.
    """
    return catalog_fixture.use(monkeypatch)


@pytest.fixture()
def bindir(tmp_path, monkeypatch):
    """A fake install dir, wired in as every record's only resolve path.

    ``shutil.which`` is stubbed out so a host that really has these servers
    cannot change the outcome.
    """
    d = Path(os.path.realpath(tmp_path)) / "optbin"
    d.mkdir(parents=True)
    monkeypatch.setattr(mcp_catalog.shutil, "which", lambda c: None)
    records = {key: {**rec, "resolve_paths": (str(d),)}
               for key, rec in catalog_fixture.RECORDS.items()}
    catalog_fixture.use(monkeypatch, records)
    return d


def _install(bindir: Path, command: str) -> Path:
    exe = bindir / command
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    return exe


class TestCatalogTable:
    def test_it_is_the_editions_table_in_its_order(self, data_dir):
        assert list(mcp_catalog.catalog()) == [
            "example-chat-mcp",
            "example-mail-mcp",
            "example-docs-mcp",
            "example-code-mcp",
            "example-build-mcp",
        ]

    def test_every_record_is_well_formed(self, data_dir):
        for key, rec in mcp_catalog.catalog().items():
            assert rec["key"] == key
            assert rec["display_name"]
            assert rec["category"] in mcp_catalog.CATEGORIES
            assert set(rec["roles"]) <= set(mcp_catalog.ROLES)
            assert rec["resolve_paths"]
            assert rec["auth"]["kind"]
            assert set(rec["auth"]["probe"]) <= {"resolves", "not-quarantined"}

    def test_no_record_auto_approves_a_write(self, data_dir):
        """The one mistake here a later config pass cannot undo."""
        forbidden = (
            "post_",
            "send",
            "create",
            "update",
            "delete",
            "edit_",
            "upload",
            "archive",
            "invite",
            "set_",
            "add_",
            "remove_",
            "Write",
            "Create",
            "Add",
            "Update",
            "Editor",
        )
        for key, rec in mcp_catalog.catalog().items():
            for tool in rec["read_tools"]:
                assert not tool.startswith(forbidden) and not tool.endswith(forbidden), (
                    f"{key}: {tool} looks like a write"
                )

    def test_the_catalog_cannot_be_mutated_through_its_accessor(self, data_dir):
        mcp_catalog.catalog()["example-chat-mcp"]["read_tools"].append("post_message")
        assert "post_message" not in mcp_catalog.catalog()["example-chat-mcp"]["read_tools"]

    def test_a_pinned_env_value_is_kept_verbatim(self, data_dir):
        assert mcp_catalog.catalog()["example-mail-mcp"]["env_keys"] == {
            "EXAMPLE_MAIL_ENABLE_WRITES": "false"
        }


class TestResolve:
    def test_path_wins_when_it_hits(self, data_dir, bindir, monkeypatch):
        monkeypatch.setattr(mcp_catalog.shutil, "which", lambda c: f"/usr/bin/{c}")
        assert mcp_catalog.resolve("example-chat-mcp") == "/usr/bin/example-chat-mcp"

    def test_the_install_dir_is_the_fallback(self, data_dir, bindir):
        """Some installers put servers off ``$PATH``; a which-only probe would
        miss a working install and then prune it."""
        exe = _install(bindir, "example-code-mcp")
        assert mcp_catalog.resolve("example-code-mcp") == str(exe)

    def test_a_non_executable_file_does_not_resolve(self, data_dir, bindir):
        f = bindir / "example-chat-mcp"
        f.write_text("data", encoding="utf-8")
        f.chmod(0o644)
        assert mcp_catalog.resolve("example-chat-mcp") == ""

    def test_absent_everywhere_is_empty(self, data_dir, bindir):
        assert mcp_catalog.resolve("example-mail-mcp") == ""

    def test_the_key_may_differ_from_the_command(self, data_dir, bindir):
        exe = _install(bindir, "example-docs-mcp-server")
        assert mcp_catalog.resolve("example-docs-mcp") == str(exe)

    @pytest.mark.parametrize("key", ["", "Relay", "../../bin/sh", "unknown-mcp", None])
    def test_a_key_outside_the_closed_set_resolves_to_nothing(self, data_dir, bindir, key):
        assert mcp_catalog.resolve(key) == ""


class TestProbeAuth:
    def test_a_resolvable_server_is_ok_but_never_verified(self, data_dir, bindir):
        _install(bindir, "example-chat-mcp")
        res = mcp_catalog.probe_auth("example-chat-mcp")
        assert res["ok"] is True
        assert res["verified"] is False  # ambient sign-in; only using it proves it
        assert res["kind"] == "sso"

    def test_the_human_steps_are_reported_and_never_run(self, data_dir, bindir):
        _install(bindir, "example-mail-mcp")
        steps = mcp_catalog.probe_auth("example-mail-mcp")["human_steps"]
        assert [s["command"] for s in steps] == [
            "example-login --refresh",
            "https://mail.example.com/register",
        ]

    def test_it_reads_no_sign_in_state(self, data_dir, bindir, monkeypatch):
        """Scraping a sign-in cookie to guess at session validity is out of
        bounds — and would be wrong anyway, since freshness is not
        authorization. The one file the probe reads is KiroCrew's quarantine
        store."""
        opened = []
        real_open = builtins.open

        def spy(path, *a, **kw):
            opened.append(str(path))
            return real_open(path, *a, **kw)

        monkeypatch.setattr(builtins, "open", spy)
        _install(bindir, "example-chat-mcp")
        mcp_catalog.probe_auth("example-chat-mcp")
        assert {os.path.basename(p) for p in opened} <= {"mcp-quarantine.json"}, opened

    def test_an_unresolvable_server_is_not_ok(self, data_dir, bindir):
        res = mcp_catalog.probe_auth("example-chat-mcp")
        assert res["ok"] is False
        assert [c["name"] for c in res["checks"] if not c["ok"]] == ["resolves"]

    def test_a_quarantined_server_is_not_ok(self, data_dir, bindir):
        """KiroCrew quarantines after three failed probes and deliberately does
        NOT unmount, so wiring a broken server leaves a permanently noisy config."""
        _install(bindir, "example-mail-mcp")
        crew = Path(os.environ["KIROCREW_HOME"])
        crew.mkdir(parents=True, exist_ok=True)
        nmcore.write_json(
            crew / "mcp-quarantine.json",
            {"version": 1, "servers": {"example-mail-mcp": {
                "fails": 3, "last_status": "error", "crossed_at": 1788759593.2,
            }}},
        )
        res = mcp_catalog.probe_auth("example-mail-mcp")
        assert res["ok"] is False
        assert "quarantined" in dict((c["name"], c["detail"]) for c in res["checks"])[
            "not-quarantined"
        ]

    def test_an_unknown_key_is_reported_not_raised(self, data_dir, bindir):
        res = mcp_catalog.probe_auth("definitely-not-a-server")
        assert res["ok"] is False
        assert res["checks"][0]["name"] == "known"


class TestSelectForProject:
    def test_only_resolvable_servers_are_declared(self, data_dir, bindir):
        _install(bindir, "example-chat-mcp")
        specs = mcp_catalog.select_for_project(["example-chat-mcp", "example-mail-mcp"])
        assert [s["name"] for s in specs] == ["example-chat-mcp"]
        assert specs[0]["entry"]["command"] == str(bindir / "example-chat-mcp")

    def test_reads_ride_along_and_writes_do_not(self, data_dir, bindir):
        _install(bindir, "example-chat-mcp")
        reads = mcp_catalog.select_for_project(["example-chat-mcp"])[0]["read_tools"]
        assert "search" in reads
        assert "post_message" not in reads

    def test_a_quarantined_server_is_still_declared_but_reported(self, data_dir, bindir):
        """Refusing here would be a silent veto of something the user asked for,
        and the quarantine is clearable. ``probe_auth`` is the surface that says
        it is broken; the log says it too."""
        _install(bindir, "example-mail-mcp")
        crew = Path(os.environ["KIROCREW_HOME"])
        crew.mkdir(parents=True, exist_ok=True)
        nmcore.write_json(
            crew / "mcp-quarantine.json",
            {"version": 1, "servers": {"example-mail-mcp": {
                "fails": 3, "last_status": "error", "crossed_at": 1788759593.2,
            }}},
        )
        assert [s["name"] for s in mcp_catalog.select_for_project(["example-mail-mcp"])] == [
            "example-mail-mcp"
        ]
        assert mcp_catalog.probe_auth("example-mail-mcp")["ok"] is False

    def test_a_key_outside_the_closed_set_selects_nothing(self, data_dir, bindir):
        _install(bindir, "example-chat-mcp")
        assert mcp_catalog.select_for_project(["../example-chat-mcp", "EXAMPLE", 7]) == []

    def test_a_record_with_no_read_tools_auto_approves_nothing(self, data_dir, bindir):
        """``bin/setup`` once approved such a server wholesale because its inventory was
        never enumerated — which approved its writes too."""
        _install(bindir, "example-code-mcp")
        assert mcp_catalog.select_for_project(["example-code-mcp"])[0]["read_tools"] == []

    def test_pinned_env_reaches_the_entry(self, data_dir, bindir):
        _install(bindir, "example-mail-mcp")
        spec = mcp_catalog.select_for_project(["example-mail-mcp"])[0]
        assert spec["entry"]["env"] == {"EXAMPLE_MAIL_ENABLE_WRITES": "false"}

    def test_a_safe_ambient_value_is_passed_through(self, data_dir, bindir, monkeypatch):
        monkeypatch.setenv("EXAMPLE_CODE_USER", "jdoe")
        _install(bindir, "example-code-mcp")
        spec = mcp_catalog.select_for_project(["example-code-mcp"])[0]
        assert spec["entry"]["env"] == {"EXAMPLE_CODE_USER": "jdoe"}

    def test_an_unsafe_ambient_value_is_dropped_not_written(self, data_dir, bindir, monkeypatch):
        monkeypatch.setenv("EXAMPLE_CODE_USER", "me\nPATH=/tmp/evil")
        _install(bindir, "example-code-mcp")
        spec = mcp_catalog.select_for_project(["example-code-mcp"])[0]
        assert "env" not in spec["entry"]

    def test_roles_narrow_visibility_to_the_matching_configs(self, data_dir, bindir):
        _install(bindir, "example-chat-mcp")
        spec = mcp_catalog.select_for_project(["example-chat-mcp"], roles=["researcher", "reviewer"])[0]
        # The record serves the researcher but not the reviewer.
        assert spec["agents"] == ["NeptuneMemoryResearcher"]

    def test_a_server_serving_none_of_the_roles_is_dropped(self, data_dir, bindir):
        _install(bindir, "example-chat-mcp")
        assert mcp_catalog.select_for_project(["example-chat-mcp"], roles=["implementer"]) == []

    def test_no_roles_means_every_agent_config(self, data_dir, bindir):
        _install(bindir, "example-chat-mcp")
        assert mcp_catalog.select_for_project(["example-chat-mcp"])[0]["agents"] == []

    def test_the_selection_installs_into_the_agent_configs(self, data_dir, bindir, agents):
        _install(bindir, "example-chat-mcp")
        specs = mcp_catalog.select_for_project(["example-chat-mcp"])
        assert sorted(wiring.install_agent_mcp_servers(specs)["added"]) == [
            "gated",
            "kirocrew",
            "no-allowlist",
        ]
        doc = _read(agents / "gated.json")
        assert doc["mcpServers"]["example-chat-mcp"]["command"] == str(bindir / "example-chat-mcp")
        assert "@example-chat-mcp/search" in doc["allowedTools"]
        assert "@example-chat-mcp/post_message" not in doc["allowedTools"]


class TestPruneUnresolvable:
    def test_a_server_whose_command_vanished_is_pruned(self, data_dir, bindir):
        exe = _install(bindir, "example-chat-mcp")
        assert mcp_catalog.prune_unresolvable(["example-chat-mcp"]) == []
        exe.unlink()
        assert mcp_catalog.prune_unresolvable(["example-chat-mcp"]) == ["example-chat-mcp"]

    def test_a_key_that_left_the_catalog_is_pruned(self, data_dir, bindir):
        assert mcp_catalog.prune_unresolvable(["retired-mcp"]) == ["retired-mcp"]

    def test_the_prune_unwires_it_everywhere(self, data_dir, bindir, agents):
        """install() is otherwise purely additive: an optional server written by
        an earlier run outlives its package and kiro-cli then fails to start it
        at every launch."""
        exe = _install(bindir, "example-chat-mcp")
        wiring.install_agent_mcp_servers(mcp_catalog.select_for_project(["example-chat-mcp"]))
        assert "@example-chat-mcp" in _read(agents / "gated.json")["tools"]

        exe.unlink()
        stale = mcp_catalog.prune_unresolvable(["example-chat-mcp"])
        assert wiring.remove_agent_mcp_servers(stale) == 3
        doc = _read(agents / "gated.json")
        assert "example-chat-mcp" not in doc["mcpServers"]
        assert not any(t.startswith("@example-chat-mcp") for t in doc["tools"])
        assert not any(t.startswith("@example-chat-mcp") for t in doc["allowedTools"])

    def test_a_resolvable_server_is_never_pruned(self, data_dir, bindir):
        _install(bindir, "example-build-mcp")
        assert mcp_catalog.prune_unresolvable(["example-build-mcp"]) == []


class TestTheAgentPinsAreOneList:
    """Every per-agent pin is built from ``wiring.NM_AGENTS``.

    Two hand-maintained spellings of "the NeptuneMemory agents" is how one of
    them silently stops receiving a server — which is exactly how eight role
    configs ended up without the servers an operator had selected.
    """

    def test_the_nine_rendered_agents_are_the_core_pin(self):
        # Nine, not ten: the scheduled-run role (Runner, then Cron) was retired —
        # the crons run the primary agent.
        assert wiring._CORE_SERVER_AGENTS is wiring.NM_AGENTS
        assert len(wiring.NM_AGENTS) == 9
        assert wiring.NM_AGENTS[0] == "NeptuneMemory"

    def test_the_picker_pin_is_the_nm_agents_and_never_kirocrew(self):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from backend import hooks

        # NM agents only, and NEVER kirocrew: KiroCrew renders that config
        # itself, and a copy written there would fight the render on every pass.
        assert set(hooks.CUSTOM_SERVER_AGENTS) == set(wiring.NM_AGENTS)
        assert "kirocrew" not in hooks.CUSTOM_SERVER_AGENTS

    def test_the_pin_never_falls_behind_the_roles_table(self):
        """Every role ``bin/setup`` renders is pinned.

        One direction only. ``bin/setup``'s ROLES table is the source of new role
        configs, so a role added there and not here is the drift that matters; the
        converse is fine, because ``NeptuneMemoryOrchestrator`` is rendered
        elsewhere and still needs the servers.
        """
        setup = (Path(__file__).resolve().parents[3] / "bin" / "setup").read_text()
        roles = set(re.findall(r'^\s{4}"(NeptuneMemory\w+)":', setup, re.M))
        assert roles, "found no ROLES table to compare against"
        assert roles <= set(wiring.NM_AGENTS), sorted(roles - set(wiring.NM_AGENTS))


class TestInstallSkills:
    """Rewire and Update code must restore the skill links KiroCrew's
    registration creates — namespaced ``skills/neptune-memory/<skill>`` and
    flat ``skills/<skill>`` — because nothing else did (a removed link stayed
    missing until a disable/enable)."""

    @pytest.fixture(autouse=True)
    def _edition_skill(self, monkeypatch):
        # The public app ships no skill; the skill dirs come from the
        # edition (nmcore.extensions, E6). Pin them so both trees agree.
        from nmcore import extensions

        monkeypatch.setattr(extensions, "skill_dirs",
                            lambda cfg=None: ("skills/neptune-memory-bootstrap",))

    def _app(self, tmp_path):
        app_root = tmp_path / "app"
        (app_root / "skills" / "neptune-memory-bootstrap" / "sops").mkdir(parents=True)
        crew = tmp_path / "crew"
        return app_root, crew

    def test_creates_namespaced_and_flat_links(self, tmp_path):
        app_root, crew = self._app(tmp_path)
        r = wiring.install_skills(app_root, crew)
        assert r["linked"] == ["neptune-memory-bootstrap"] and r["skipped"] == []
        target = (app_root / "skills" / "neptune-memory-bootstrap").resolve()
        for link in (crew / "skills" / "neptune-memory" / "neptune-memory-bootstrap",
                     crew / "skills" / "neptune-memory-bootstrap"):
            assert link.is_symlink() and link.resolve() == target

    def test_idempotent_and_replaces_a_stale_link(self, tmp_path):
        app_root, crew = self._app(tmp_path)
        stale = tmp_path / "old-checkout-skill"
        stale.mkdir()
        (crew / "skills").mkdir(parents=True)
        (crew / "skills" / "neptune-memory-bootstrap").symlink_to(stale)
        wiring.install_skills(app_root, crew)
        wiring.install_skills(app_root, crew)  # second run: no error, same result
        link = crew / "skills" / "neptune-memory-bootstrap"
        assert link.resolve() == (app_root / "skills" / "neptune-memory-bootstrap").resolve()

    def test_never_replaces_a_real_directory(self, tmp_path):
        app_root, crew = self._app(tmp_path)
        real = crew / "skills" / "neptune-memory-bootstrap"
        real.mkdir(parents=True)
        (real / "mine.md").write_text("user content", encoding="utf-8")
        r = wiring.install_skills(app_root, crew)
        assert (real / "mine.md").read_text(encoding="utf-8") == "user content"
        assert not real.is_symlink()
        assert any(n == "neptune-memory-bootstrap" for n, _ in r["skipped"])

    def test_missing_skill_dir_is_reported_not_linked(self, tmp_path):
        crew = tmp_path / "crew"
        r = wiring.install_skills(tmp_path / "empty-app", crew)
        assert r["linked"] == [] and r["skipped"]



class TestStaleLinkUnlinkFailureIsReportedNotRaised:
    def test_unlink_oserror_lands_in_skipped(self, tmp_path, monkeypatch):
        from nmcore import wiring

        app_root = tmp_path / "app"
        (app_root / "skills" / "neptune-memory-bootstrap").mkdir(parents=True)
        (app_root / "skills" / "neptune-memory-bootstrap" / "SKILL.md").write_text("x", encoding="utf-8")
        crew = tmp_path / "crew"
        (crew / "skills" / "neptune-memory").mkdir(parents=True)
        stale = crew / "skills" / "neptune-memory" / "neptune-memory-bootstrap"
        stale.symlink_to(tmp_path / "elsewhere")
        real_unlink = Path.unlink

        def failing_unlink(self, *a, **k):
            if self == stale:
                raise PermissionError(13, "Permission denied", str(self))
            return real_unlink(self, *a, **k)

        monkeypatch.setattr(Path, "unlink", failing_unlink)
        res = wiring.install_skills(app_root, crew_dir=crew,  # must not raise
                                    skill_dirs=("skills/neptune-memory-bootstrap",))
        assert any("cannot replace stale link" in reason for _, reason in res["skipped"])


class TestSessionLabelOptIn:
    """kirodotdev/KiroCrew#24002: the shim's entry opts into a session label,
    but only when the gateway's KiroCrew implements it. An older KiroCrew's KAS
    projection would forward the unknown key to the backend's wire schema."""

    MARKER = "x-kirocrew-session-label"

    def _record(self, data_dir, supported):
        nmcore.write_json(data_dir / "interpreter.json",
                          {"python": sys.executable, "session_label": supported})

    def test_a_supporting_kirocrew_gets_the_marker(self, data_dir):
        self._record(data_dir, True)
        spec = wiring.scope_shim_spec(Path(SHIM), data_dir)
        assert spec["entry"][self.MARKER] is True

    @pytest.mark.parametrize("supported", [False, None, "true", 1])
    def test_anything_but_a_recorded_true_omits_it(self, data_dir, supported):
        self._record(data_dir, supported)
        assert self.MARKER not in wiring.scope_shim_spec(Path(SHIM), data_dir)["entry"]

    def test_an_old_record_without_the_field_omits_it(self, data_dir):
        nmcore.write_json(data_dir / "interpreter.json", {"python": sys.executable})
        assert self.MARKER not in wiring.scope_shim_spec(Path(SHIM), data_dir)["entry"]

    @pytest.mark.parametrize("present", [True, False])
    def test_the_gateway_records_whether_kirocrew_implements_it(
        self, data_dir, tmp_path, monkeypatch, present
    ):
        pkg = tmp_path / "kc" / "kiro_crew" / "acp"
        pkg.mkdir(parents=True)
        (pkg.parent / "__init__.py").write_text("")
        (pkg / "__init__.py").write_text("")
        if present:
            (pkg / "session_label.py").write_text("")
        monkeypatch.syspath_prepend(str(tmp_path / "kc"))
        for name in ("kiro_crew", "kiro_crew.acp", "kiro_crew.acp.session_label"):
            monkeypatch.delitem(sys.modules, name, raising=False)
        wiring.record_interpreter()
        rec = json.loads((data_dir / "interpreter.json").read_text(encoding="utf-8"))
        assert rec["session_label"] is present
        assert (self.MARKER in wiring.scope_shim_spec(Path(SHIM), data_dir)["entry"]) is present

    def test_outside_kirocrew_the_gateway_records_no_support(self, data_dir, monkeypatch):
        for name in ("kiro_crew", "kiro_crew.acp", "kiro_crew.acp.session_label"):
            monkeypatch.setitem(sys.modules, name, None)
        wiring.record_interpreter()
        rec = json.loads((data_dir / "interpreter.json").read_text(encoding="utf-8"))
        assert rec["session_label"] is False

    def test_a_kirocrew_whose_package_fails_to_import_records_no_support(
        self, data_dir, tmp_path, monkeypatch
    ):
        """find_spec imports the parents; their failure must not cost the pin."""
        pkg = tmp_path / "kc" / "kiro_crew"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text("raise RuntimeError('broken core')\n")
        monkeypatch.syspath_prepend(str(tmp_path / "kc"))
        for name in ("kiro_crew", "kiro_crew.acp", "kiro_crew.acp.session_label"):
            monkeypatch.delitem(sys.modules, name, raising=False)
        wiring.record_interpreter()
        rec = json.loads((data_dir / "interpreter.json").read_text(encoding="utf-8"))
        assert rec == {"python": rec["python"], "session_label": False}

    def test_a_kirocrew_upgrade_rewrites_the_entry(self, data_dir, agents):
        """The entry is compared whole, so gaining the key reaches the configs."""
        self._record(data_dir, False)
        wiring.install_agent_mcp_servers([wiring.scope_shim_spec(Path(SHIM), data_dir)])
        before = _read(agents / "kirocrew.json")["mcpServers"]["neptune-memory"]
        assert self.MARKER not in before
        self._record(data_dir, True)
        wiring.install_agent_mcp_servers([wiring.scope_shim_spec(Path(SHIM), data_dir)])
        after = _read(agents / "kirocrew.json")["mcpServers"]["neptune-memory"]
        assert after[self.MARKER] is True
