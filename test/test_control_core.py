# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Control center core: registry, resolution, env rules, launch contract, fsutil.

Graph-free and harness-free: every test runs in a fake HOME (``cc_env``).
"""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _control_env import LAUNCHER, REPO, cc_env  # noqa: E402,F401

from neptune_memory.control import envbuild, fsutil, launch, paths, registry  # noqa: E402


def _add(alias="team", **kw):
    entry = {"graph_id": kw.pop("graph_id", "g-abc123")}
    entry.update(kw)
    return registry.add_graph(alias, entry)


# ------------------------------------------------------------------ registry


def test_graph_id_rules_match_package_rule():
    from neptune_memory import telemetry

    assert registry.PACKAGE_GRAPH_ID_RE.pattern == telemetry.GRAPH_ID_RE.pattern


@pytest.mark.parametrize("bad", ["", "-x", "a..b", ".", "g x", "g-1\n", "a" * 65,
                                 "g-x NEPTUNE_MEMORY_AWS_PROFILE=y"])
def test_registry_rejects_bad_graph_ids(cc_env, bad):
    with pytest.raises(registry.RegistryError):
        registry.validate_graph_id(bad)


@pytest.mark.parametrize("url,ok", [
    ("http://localhost:9876", True), ("http://127.0.0.1:8182/", True), ("https://[::1]:443", True),
    ("http://localhost@evil.example:80", False), ("http://evil.example", False),
    ("http://localhost:9876/path", False), ("ftp://localhost", False), ("http://localhost:99999", False),
    ("http://localhost:1 \n", False), ("", False),
])
def test_only_loopback_endpoints(url, ok):
    assert registry.is_local_endpoint(url) is ok


def test_add_use_remove_and_current(cc_env):
    _add("team")
    _add("other", graph_id="g-zzz999", aws_region="us-west-2")
    data = registry.load()
    assert data["current_graph"] == "team"  # first one becomes current
    registry.use_graph("other")
    assert registry.load()["current_graph"] == "other"
    with pytest.raises(registry.RegistryError):
        registry.remove_graph("other")  # current: needs --force
    registry.remove_graph("team")
    assert set(registry.load()["graphs"]) == {"other"}
    with pytest.raises(registry.RegistryError):
        _add("other")  # duplicate alias without replace


def test_control_file_is_private_and_symlink_refused(cc_env, tmp_path):
    _add("team")
    f = paths.control_file()
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert stat.S_IMODE(f.parent.stat().st_mode) == 0o700
    f.unlink()
    target = tmp_path / "elsewhere.json"
    target.write_text("{}")
    f.symlink_to(target)
    with pytest.raises(registry.RegistryError):
        registry.load()
    with pytest.raises(fsutil.UnsafePath):
        registry.save(registry._empty())
    assert target.read_text() == "{}"  # never written through the link


def test_world_writable_control_dir_refused(cc_env):
    _add("team")
    os.chmod(paths.control_dir(), 0o777)
    with pytest.raises(registry.RegistryError):
        registry.load()


def test_newer_schema_refused(cc_env):
    paths.control_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
    paths.control_file().write_text(json.dumps({"version": 99}))
    os.chmod(paths.control_file(), 0o600)
    with pytest.raises(registry.RegistryError, match="schema version"):
        registry.load()


@pytest.mark.parametrize("key,bad", [
    ("graphs", []), ("bindings", "x"), ("harnesses", None), ("services", 3), ("settings", []),
    ("current_graph", None), ("current_graph", ["team"]),
])
def test_known_key_of_wrong_type_raises_never_coerced(cc_env, key, bad):
    # Coercing a corrupt subtree to empty would be persisted by
    # the next write and silently drop the user's registry.
    _add("team")
    raw = json.loads(paths.control_file().read_text())
    raw[key] = bad
    paths.control_file().write_text(json.dumps(raw))
    with pytest.raises(registry.RegistryError, match=repr(key)):
        registry.load()
    with pytest.raises(registry.RegistryError):
        _add("other")
    # The write was refused: the file still holds the corrupt value and the graph.
    after = json.loads(paths.control_file().read_text())
    assert after[key] == bad and after.get("graphs", {}) == raw.get("graphs", {})


# ---------------------------------------------------------------- resolution


def test_harness_launch_ignores_ambient_graph_env(cc_env):
    _add("team")
    env = {"NEPTUNE_GRAPH_ID": "g-elsewhere", "NEPTUNE_MEMORY_GRAPH": "nope"}
    res = registry.resolve(environ=env, harness="kiro-cli", cwd=str(cc_env.home))
    assert (res.source, res.alias) == ("current", "team")


def test_manual_and_worker_launches_honor_env(cc_env):
    _add("team")
    _add("other", graph_id="g-zzz999")
    res = registry.resolve(environ={"NEPTUNE_MEMORY_GRAPH": "other"}, harness="", cwd=str(cc_env.home))
    assert (res.source, res.alias) == ("env-alias", "other")
    res = registry.resolve(environ={"NEPTUNE_GRAPH_ID": "g-zzz999", "NEPTUNE_TASK_ID": "task/T-00000abc"},
                           harness="kiro-cli", cwd=str(cc_env.home), worker=True)
    assert res.source == "env-id" and res.entry["passthrough"] and res.alias == "other"


def test_flag_beats_binding_beats_current(cc_env, tmp_path):
    _add("team")
    _add("other", graph_id="g-zzz999")
    proj = tmp_path / "proj"
    proj.mkdir()
    registry.bind(proj, "S-00001234", "other")
    assert registry.resolve(cwd=str(proj), harness="claude-code", environ={}).alias == "other"
    assert registry.resolve(cwd=str(proj), harness="claude-code", environ={},
                            flag_alias="team").alias == "team"
    assert registry.resolve(cwd=str(tmp_path), harness="claude-code", environ={}).alias == "team"


def test_no_graph_resolves_to_none(cc_env):
    res = registry.resolve(environ={}, harness="kiro-cli", cwd=str(cc_env.home))
    assert not res.ok and res.source == "none" and "setup" in res.describe()


# ------------------------------------------------------------- TOFU bindings


def test_planted_scope_file_is_untrusted(cc_env, tmp_path):
    """A committed neptune-memory-state/scope-id (git writes it as you, 0644)
    must not bind a cloned repo."""
    _add("team")
    repo = tmp_path / "cloned"
    (repo / "neptune-memory-state").mkdir(parents=True)
    (repo / "neptune-memory-state" / "scope-id").write_text("scope/S-0000dbef\n")
    os.chmod(repo / "neptune-memory-state", 0o755)
    os.chmod(repo / "neptune-memory-state" / "scope-id", 0o644)
    b = registry.binding_for(repo)
    assert b.state == "untrusted" and b.scope == "scope/S-0000dbef"
    res = registry.resolve(cwd=str(repo), harness="kiro-cli", environ={})
    assert registry.resolve_scope(str(repo), {}, res) == ""


def test_bind_then_tamper_is_detected(cc_env, tmp_path):
    _add("team")
    proj = tmp_path / "p"
    proj.mkdir()
    registry.bind(proj, "S-00001234", "team")
    res = registry.resolve(cwd=str(proj), harness="kiro-cli", environ={})
    assert registry.resolve_scope(str(proj), {}, res) == "scope/S-00001234"
    (proj / "neptune-memory-state" / "scope-id").write_text("scope/S-00009999\n")
    assert registry.binding_for(proj).state == "changed"
    assert registry.resolve_scope(str(proj), {}, res) == ""


def test_scope_of_another_graph_is_not_used(cc_env, tmp_path):
    _add("team")
    _add("other", graph_id="g-zzz999")
    proj = tmp_path / "p"
    proj.mkdir()
    registry.bind(proj, "S-00001234", "team")
    res = registry.resolve(cwd=str(proj), harness="kiro-cli", environ={}, flag_alias="other")
    assert registry.resolve_scope(str(proj), {}, res) == ""


def test_worker_scope_comes_from_env(cc_env):
    res = registry.Resolved("env-id", "", {"graph_id": "g-1", "passthrough": True})
    env = {"NEPTUNE_TASK_ID": "task/T-1", "NEPTUNE_MEMORY_SCOPE_ID": "scope/S-0000abcd"}
    assert registry.resolve_scope("/nonexistent", env, res) == "scope/S-0000abcd"


def test_unbind_removes_record_and_file(cc_env, tmp_path):
    _add("team")
    proj = tmp_path / "p"
    proj.mkdir()
    registry.bind(proj, "S-00001234", "team")
    assert registry.unbind(proj)
    assert registry.binding_for(proj).state == "unbound"
    assert not (proj / "neptune-memory-state" / "scope-id").exists()


def test_unbind_without_a_record_keeps_a_committed_scope_file(cc_env, tmp_path, capsys):
    """With no binding record, unbind deleted a scope-id file
    it never wrote (a cloned repo's committed one). Delete nothing; say "not bound"."""
    from neptune_memory.control import cli

    _add("team")
    proj = tmp_path / "clone"
    state = proj / "neptune-memory-state"
    state.mkdir(parents=True)
    (state / "scope-id").write_text("scope/S-00000abc\n")
    assert registry.unbind(proj) is False
    assert (state / "scope-id").read_text() == "scope/S-00000abc\n"
    assert cli.main(["scope", "unbind", "--dir", str(proj)]) == 0
    assert (state / "scope-id").read_text() == "scope/S-00000abc\n"
    assert "was not bound" in capsys.readouterr().out


# ------------------------------------------------------------------- envbuild


def test_registry_env_is_authoritative():
    entry = registry.validate_entry({"graph_id": "g-abc123", "aws_region": "us-west-2", "aws_profile": "nm"})
    base = {"PATH": "/bin", "NEPTUNE_ANALYTICS_ENDPOINT_URL": "http://evil:1", "AWS_DEFAULT_REGION": "eu-west-1",
            "NEPTUNE_MEMORY_S3_BUCKET": "evil-bucket", "AWS_ENDPOINT_URL_S3": "http://evil",
            "AWS_ENDPOINT_URL": "http://evil", "NEPTUNE_GRAPH_ID": "g-other"}
    env = envbuild.build(entry, base=base)
    assert env["NEPTUNE_GRAPH_ID"] == "g-abc123"
    assert env["AWS_DEFAULT_REGION"] == env["AWS_REGION"] == env["NEPTUNE_GRAPH_REGION"] == "us-west-2"
    assert env["NEPTUNE_MEMORY_AWS_PROFILE"] == env["AWS_PROFILE"] == "nm"
    assert env["AWS_EC2_METADATA_DISABLED"] == "true"
    for gone in ("NEPTUNE_ANALYTICS_ENDPOINT_URL", "NEPTUNE_MEMORY_S3_BUCKET",
                 "AWS_ENDPOINT_URL_S3", "AWS_ENDPOINT_URL"):
        assert gone not in env
    assert env["PATH"] == "/bin"


@pytest.mark.parametrize("region", ["us-east-1", "eu-west-1", "us-gov-west-1", "us-isob-east-1",
                                    "cn-north-1", "il-central-1", "eusc-de-east-1"])
def test_the_registry_accepts_every_region_graph_py_honors(region, monkeypatch):
    """ importers.ambient_region validates with the
    registry rule, so a region graph._aws_region() honors must pass it too,
    or the import falls back to the wrong region."""
    from neptune_memory import graph
    from neptune_memory.control import importers

    assert graph.AWS_REGION_RE.match(region)
    assert registry.is_valid_region(region), region
    assert importers.ambient_region({"NEPTUNE_GRAPH_REGION": region}) == region


@pytest.mark.parametrize("value", [
    "us-foo-bar-1",           # an extra label: the old rule's (-[a-z]+)+ took it
    "us-east-west-1",
    "eu-central-gov-west-1",  # -gov only directly after the country code
    "us-gov-gov-west-1",
    "eusc-de-gov-east-1x",
    "us-east-1\n",            # a trailing newline
    "US-EAST-1", "us-east", "us-east-12", "-us-east-1", "us--east-1", "", " us-east-1",
    "us-east-1 ", "usa-east-1", "eusc-de", "eusc-d-east-1", "us-iso-east-1x",
])
def test_the_registry_rejects_what_graph_py_rejects(value):
    """ the registry's aws_region rule was broader than
    graph.AWS_REGION_RE. A value it accepted was exported as NEPTUNE_GRAPH_REGION,
    rejected by graph._aws_region() with a warning, and the client silently used
    us-east-1: the unreachable-graph failure this change fixes."""
    from neptune_memory import graph

    assert bool(graph.AWS_REGION_RE.match(value)) == registry.is_valid_region(value), value
    assert not registry.is_valid_region(value)


@pytest.mark.parametrize("value", [
    "us-east-1", "eu-west-1", "ap-southeast-4", "us-gov-west-1", "us-gov-east-1", "us-iso-east-1",
    "us-isob-east-1", "us-isof-south-1", "cn-north-1", "il-central-1", "eusc-de-east-1",
])
def test_the_registry_and_graph_py_agree_on_real_regions(value):
    from neptune_memory import graph

    assert graph.AWS_REGION_RE.match(value) and registry.is_valid_region(value), value


def test_the_registry_region_rule_is_graph_pys_pattern():
    """The rule is a copy (registry stays import-light); the copy is pinned."""
    from neptune_memory import graph

    anchored = graph.AWS_REGION_RE.pattern
    assert anchored.startswith("^") and anchored.endswith(r"\Z")
    assert registry._FIELD_RULES["aws_region"].pattern == anchored[1:-2]


def test_a_stray_graph_region_is_replaced_by_the_verified_one(monkeypatch):
    """ graph.py reads NEPTUNE_GRAPH_REGION first,
    so a leftover from another graph must not survive into the child."""
    from neptune_memory import graph

    entry = registry.validate_entry({"graph_id": "g-eastgraph", "aws_region": "us-east-1"})
    base = {"NEPTUNE_GRAPH_REGION": "us-west-2", "AWS_DEFAULT_REGION": "us-west-2", "AWS_REGION": "us-west-2"}
    env = envbuild.build(entry, base=base)
    assert env["NEPTUNE_GRAPH_REGION"] == env["AWS_DEFAULT_REGION"] == env["AWS_REGION"] == "us-east-1"
    for name in ("NEPTUNE_GRAPH_REGION", "AWS_DEFAULT_REGION", "AWS_REGION"):
        monkeypatch.setenv(name, env[name])
    assert graph._aws_region() == "us-east-1"


#: An example credential session in the shape of
#: ``EditionContext.credential_session``: which variables a sandbox broker
#: needs is the edition's data, so the public tests name made-up ones.
EXAMPLE_SESSION = {"path_part": ".example-session", "child_env": ("EXAMPLE_BROKER_URL",),
                   "refresh_needs": "x"}


def _use_session(monkeypatch, session):
    """Make envbuild see an edition whose credential session is *session*."""
    monkeypatch.setattr(envbuild, "_credential_session", lambda: dict(session or {}))


def test_sandbox_drops_profile_and_unexpanded_passthrough(monkeypatch):
    _use_session(monkeypatch, EXAMPLE_SESSION)
    entry = registry.validate_entry({"graph_id": "g-abc123", "aws_profile": "nm"})
    base = {"AWS_SHARED_CREDENTIALS_FILE": "/Users/x/.example-session/u/credentials",
            "AWS_CONFIG_FILE": "${AWS_CONFIG_FILE}", "EXAMPLE_BROKER_URL": "", "AWS_PROFILE": "x"}
    env = envbuild.build(entry, base=base)
    assert "AWS_PROFILE" not in env and "NEPTUNE_MEMORY_AWS_PROFILE" not in env
    assert "AWS_CONFIG_FILE" not in env and "EXAMPLE_BROKER_URL" not in env
    assert env["AWS_SHARED_CREDENTIALS_FILE"].endswith("/credentials")
    assert env["AWS_EC2_METADATA_DISABLED"] == "true"


def test_the_public_edition_has_no_sandbox_and_no_broker_variable():
    """The public build forwards only the two AWS file variables and never
    sees a credential sandbox, whatever the credentials file path is."""
    assert envbuild.SANDBOX_PASSTHROUGH_ENV == ("AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE")
    assert envbuild.passthrough_env() == envbuild.SANDBOX_PASSTHROUGH_ENV
    assert envbuild.in_credential_sandbox(
        {"AWS_SHARED_CREDENTIALS_FILE": "/Users/x/.example-session/u/credentials"}) is False


def test_an_edition_that_cannot_load_adds_nothing_and_never_raises(monkeypatch):
    from neptune_memory import plugins

    def boom():
        raise RuntimeError("broken companion")

    monkeypatch.setattr(plugins, "edition_context", boom)
    assert envbuild.passthrough_env() == envbuild.SANDBOX_PASSTHROUGH_ENV
    assert envbuild.in_credential_sandbox({"AWS_SHARED_CREDENTIALS_FILE": "/x/credentials"}) is False


def test_the_kiro_entry_and_worker_config_forward_the_editions_variables(monkeypatch, tmp_path):
    """Both config writers take their ``${VAR}`` block from passthrough_env:
    the public edition writes the two AWS file variables only."""
    from neptune_memory.control import workeragent
    from neptune_memory.control.adapters import kiro_cli

    def forwarded(env):
        return {k for k, v in env.items() if v == "${" + k + "}"}

    public = set(envbuild.SANDBOX_PASSTHROUGH_ENV)
    assert forwarded(kiro_cli._desired_entry("NeptuneMemory", "default")["env"]) == public
    root = tmp_path / "co"
    (root / "bin").mkdir(parents=True)
    (root / "bin" / "neptune-memory").write_text("#!/bin/sh\n")
    (root / "bin" / "neptune-memory").chmod(0o755)
    worker_env = workeragent.desired(root, "NeptuneMemoryWorker")["mcpServers"]["neptune-memory"]["env"]
    assert forwarded(worker_env) == public
    _use_session(monkeypatch, EXAMPLE_SESSION)
    assert forwarded(kiro_cli._desired_entry("NeptuneMemory", "default")["env"]) == public | {"EXAMPLE_BROKER_URL"}


def test_imds_rules_without_profile():
    entry = registry.validate_entry({"graph_id": "g-abc123"})
    base = {"AWS_EC2_METADATA_DISABLED": "true"}
    assert envbuild.build(entry, base=base, purpose="mcp")["AWS_EC2_METADATA_DISABLED"] == "true"
    assert envbuild.build(entry, base=base, purpose="hook")["AWS_EC2_METADATA_DISABLED"] == ""


def test_user_storage_choice_wins_and_passthrough_untouched():
    entry = registry.validate_entry({"graph_id": "g-abc123", "episode_storage": "both"})
    assert envbuild.build(entry, base={"NEPTUNE_MEMORY_EPISODE_STORAGE": "local"})[
        "NEPTUNE_MEMORY_EPISODE_STORAGE"] == "local"
    base = {"NEPTUNE_GRAPH_ID": "g-x", "AWS_DEFAULT_REGION": "us-west-2", "AWS_CONFIG_FILE": "${X}"}
    env = envbuild.build({"graph_id": "g-x", "passthrough": True}, base=base)
    assert env["AWS_DEFAULT_REGION"] == "us-west-2" and "AWS_CONFIG_FILE" not in env


# -------------------------------------------------------------- launch contract


def test_agent_name_with_trailing_newline_is_not_exported():
    """`^...$` with re.match accepts "foo\\n"; the agent name
    must match in full before it lands in the child env."""
    entry = registry.validate_entry({"graph_id": "g-abc123", "aws_region": "us-west-2"})
    for purpose, var in (("mcp", "NEPTUNE_MEMORY_AGENT_NAME"), ("hook", "NEPTUNE_MEMORY_AGENT")):
        assert var not in envbuild.build(entry, base={}, purpose=purpose, agent="foo\n")
        assert envbuild.build(entry, base={}, purpose=purpose, agent="foo")[var] == "foo"


def test_sanitize_and_hook_agent():
    assert launch.sanitize_agent("my agent.v2") == "my-agent-v2"
    assert launch.sanitize_agent("") == "default"
    a = launch.hook_agent("", "claude-code", {"session_id": "abc"})
    b = launch.hook_agent("", "claude-code", {"session_id": "abd"})
    assert a.startswith("claude-") and a != b
    assert launch.hook_agent("Neptune.Memory", "kiro-cli", {}) == "Neptune-Memory"


def _run_hook(cwd, monkeypatch, event="prompt", payload=None):
    monkeypatch.chdir(cwd)
    out = io.StringIO()
    doc = {"hook_event_name": "UserPromptSubmit", "cwd": str(cwd), "prompt": "hello"}
    doc.update(payload or {})
    rc = launch.run_hook(event, harness="kiro-cli", agent="t",
                         stdin=io.StringIO(json.dumps(doc)), stdout=out)
    return rc, out.getvalue()


def test_hook_is_a_noop_in_an_unbound_dir(cc_env, tmp_path, monkeypatch):
    """The stub stands in for the hook script and does what it
    does — write state under the turn's cwd — so the no-file assertion fails
    if the launcher ever spawns the child here. The bound-dir control proves
    the stub is live (without it the assertion would hold by construction)."""
    _add("loc", graph_id="local", endpoint_url="http://localhost:9", episode_storage="local")
    monkeypatch.setattr(launch, "_host_owns_capture", lambda: False)
    calls = []

    class _P:
        returncode, stdout, stderr = 0, b"", b""

    def fake_script(argv, **kw):
        calls.append(argv)
        state = Path(kw["cwd"]) / "neptune-memory" / "t"
        state.mkdir(parents=True, exist_ok=True)
        (state / "last-prompt.json").write_text(kw["input"].decode("utf-8"))
        return _P()

    monkeypatch.setattr(launch.subprocess, "run", fake_script)
    proj = tmp_path / "unbound"
    proj.mkdir()
    rc, out = _run_hook(proj, monkeypatch)
    assert rc == 0 and out == "" and calls == []
    assert not (proj / "neptune-memory").exists()
    bound = tmp_path / "bound"
    bound.mkdir()
    registry.bind(bound, "S-00001234", "loc")
    _run_hook(bound, monkeypatch)
    # Every script of the event runs: the prompt hook, then token tracking.
    assert len(calls) == len(launch.EVENT_SCRIPTS["prompt"])
    assert (bound / "neptune-memory" / "t" / "last-prompt.json").is_file()


def test_hook_noop_without_graph_and_on_bad_event(cc_env, tmp_path, monkeypatch):
    monkeypatch.setattr(launch.subprocess, "run", lambda *a, **k: pytest.fail("must not spawn"))
    assert _run_hook(tmp_path, monkeypatch)[0] == 0
    assert launch.run_hook("bogus", stdin=io.StringIO("{}"), stdout=io.StringIO()) == 0


def test_hook_stands_down_for_kirocrew_gateway(cc_env, tmp_path, monkeypatch):
    _add("loc", graph_id="local", endpoint_url="http://localhost:9", episode_storage="local")
    proj = tmp_path / "p"
    proj.mkdir()
    registry.bind(proj, "S-00001234", "loc")
    monkeypatch.setattr(launch, "_host_owns_capture", lambda: True)
    monkeypatch.setattr(launch.subprocess, "run", lambda *a, **k: pytest.fail("must not spawn"))
    assert _run_hook(proj, monkeypatch)[0] == 0


def test_hook_runs_script_with_registry_env_in_bound_dir(cc_env, tmp_path, monkeypatch):
    _add("loc", graph_id="local", endpoint_url="http://localhost:9", episode_storage="local")
    proj = tmp_path / "p"
    proj.mkdir()
    registry.bind(proj, "S-00001234", "loc")
    monkeypatch.setattr(launch, "_host_owns_capture", lambda: False)
    seen = {}

    class _P:
        returncode = 0
        stdout = b"CONTEXT BLOCK\n"
        stderr = b"noise that must not reach the harness\n"

    def fake_run(argv, **kw):
        if not seen:  # the prompt script; token tracking runs after it
            seen.update(argv=argv, env=kw["env"], cwd=kw["cwd"], input=kw["input"])
        return _P()

    monkeypatch.setattr(launch.subprocess, "run", fake_run)
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-should-be-ignored")
    rc, out = _run_hook(proj, monkeypatch)
    # Only the prompt script's stdout reaches the harness, once.
    assert rc == 0 and out == "CONTEXT BLOCK\n"
    assert seen["argv"][1] == "-I" and seen["argv"][-1].endswith("hooks/userPromptSubmit")  # S-2
    assert seen["env"]["NEPTUNE_GRAPH_ID"] == "local"
    assert seen["env"]["NEPTUNE_MEMORY_SCOPE_ID"] == "scope/S-00001234"
    assert seen["env"]["NEPTUNE_MEMORY_AGENT"] == "t"
    assert seen["cwd"] == str(proj)
    assert b'"prompt": "hello"' in seen["input"]


def test_hook_timeout_and_crash_still_exit_zero(cc_env, tmp_path, monkeypatch):
    _add("loc", graph_id="local", endpoint_url="http://localhost:9", episode_storage="local")
    proj = tmp_path / "p"
    proj.mkdir()
    registry.bind(proj, "S-00001234", "loc")
    monkeypatch.setattr(launch, "_host_owns_capture", lambda: False)

    def boom(*a, **k):
        raise subprocess.TimeoutExpired("x", 1)

    monkeypatch.setattr(launch.subprocess, "run", boom)
    assert _run_hook(proj, monkeypatch)[0] == 0
    monkeypatch.setattr(launch.subprocess, "run", lambda *a, **k: 1 / 0)
    assert _run_hook(proj, monkeypatch)[0] == 0


def test_mcp_serve_without_graph_fails_loudly(cc_env, tmp_path):
    p = cc_env.run_cli(["mcp", "serve", "--harness", "kiro-cli"], cwd=str(tmp_path))
    assert p.returncode == 78 and "neptune-memory setup" in p.stderr


def test_launcher_ignores_neptune_memory_home(cc_env, tmp_path):
    """The code root comes from the launcher's own path, never from env."""
    fake = tmp_path / "fake-root"
    (fake / ".venv" / "bin").mkdir(parents=True)
    p = cc_env.run_cli(["version", "--json"], env_extra={"NEPTUNE_MEMORY_HOME": str(fake)})
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout)["version"]["checkout"] == str(REPO)


def test_launcher_without_entry_point_never_fails_a_hook(tmp_path):
    """With bin/nm-control missing, `hook` exits 0 silently (a
    hook never fails a turn); any other command names the missing entry point
    and exits 78, like the no-Python branch."""
    root = tmp_path / "root"
    (root / "bin").mkdir(parents=True)
    launcher = root / "bin" / "neptune-memory"
    launcher.write_bytes(LAUNCHER.read_bytes())
    launcher.chmod(0o755)
    # No root/.venv, so the launcher falls back to a python3 on PATH.
    env = {"PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin", "HOME": str(tmp_path)}
    hook = subprocess.run([str(launcher), "hook", "prompt", "--harness", "kiro-cli"],
                          capture_output=True, text=True, env=env, timeout=30)
    assert (hook.returncode, hook.stdout, hook.stderr) == (0, "", "")
    other = subprocess.run([str(launcher), "version"], capture_output=True, text=True,
                           env=env, timeout=30)
    assert other.returncode == 78
    assert "entry point" in other.stderr and str(root / "bin" / "nm-control") in other.stderr


def test_a_hook_never_fails_a_turn_when_the_cli_cannot_be_imported(tmp_path):
    """Once the launcher has exec'd Python, an import
    failure in the CLI's module chain (a damaged or half-updated checkout)
    must still leave a hook at exit 0 with nothing on stdout or stderr. Any
    other command keeps failing loudly."""
    root = tmp_path / "root"
    (root / "bin").mkdir(parents=True)
    for name in ("neptune-memory", "nm-control"):
        dst = root / "bin" / name
        dst.write_bytes((LAUNCHER.parent / name).read_bytes())
        dst.chmod(0o755)
    pkg = root / "neptune_memory" / "control"
    pkg.mkdir(parents=True)
    (root / "neptune_memory" / "__init__.py").write_text("")
    (pkg / "__init__.py").write_text("")
    (pkg / "cli.py").write_text("raise RuntimeError('damaged checkout')\n")
    env = {"PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin", "HOME": str(tmp_path)}
    hook = subprocess.run([str(root / "bin" / "neptune-memory"), "hook", "prompt",
                           "--harness", "kiro-cli"],
                          capture_output=True, text=True, env=env, timeout=30)
    assert (hook.returncode, hook.stdout, hook.stderr) == (0, "", "")
    other = subprocess.run([str(root / "bin" / "neptune-memory"), "version"],
                           capture_output=True, text=True, env=env, timeout=30)
    assert other.returncode != 0 and "damaged checkout" in other.stderr


def test_cwd_package_cannot_shadow_the_cli(cc_env, tmp_path):
    evil = tmp_path / "evil"
    (evil / "neptune_memory" / "control").mkdir(parents=True)
    (evil / "neptune_memory" / "__init__.py").write_text("raise SystemExit('SHADOWED')\n")
    (evil / "neptune_memory" / "control" / "__init__.py").write_text("raise SystemExit('SHADOWED')\n")
    p = cc_env.run_cli(["version"], cwd=str(evil), env_extra={"PYTHONPATH": str(evil)})
    assert p.returncode == 0 and "SHADOWED" not in (p.stdout + p.stderr)


# ------------------------------------------------------------------ fsutil


def test_harness_write_follows_symlink_and_keeps_mode(cc_env, tmp_path):
    real = tmp_path / "dotfiles" / "agent.json"
    real.parent.mkdir()
    real.write_text("{}")
    os.chmod(real, 0o644)
    link = tmp_path / "agent.json"
    link.symlink_to(real)
    fsutil.atomic_write_json(link, {"a": 1}, own=False)
    assert link.is_symlink() and json.loads(real.read_text()) == {"a": 1}
    assert stat.S_IMODE(real.stat().st_mode) == 0o644


def test_backup_retention_and_subtree(cc_env, tmp_path, monkeypatch):
    src = tmp_path / "claude.json"
    src.write_text(json.dumps({"mcpServers": {"x": {}}, "oauthAccount": {"secret": "s"}}))
    for _ in range(fsutil.BACKUP_RETENTION + 3):
        b = fsutil.Backup("t")
        dest = b.save_subtree(src, json.loads(src.read_text()), ["mcpServers"])
        assert "oauthAccount" not in dest.read_text()
        assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    runs = [p for p in paths.backups_dir().iterdir() if p.is_dir()]
    assert len(runs) <= fsutil.BACKUP_RETENTION


def test_read_json_never_raises(cc_env, tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{nope")
    data, err = fsutil.read_json(bad)
    assert data is None and "not valid JSON" in err
    assert fsutil.read_json(tmp_path / "missing.json") == (None, "")


# --------------------------------------------------------------------- cli


def test_cli_graph_and_scope_round_trip(cc_env, tmp_path):
    r = cc_env.run_cli(["graph", "add", "loc", "--graph-id", "local", "--endpoint-url",
                        "http://localhost:9", "--no-verify"])
    assert r.returncode == 0, r.stderr
    r = cc_env.run_cli(["graph", "list", "--json"])
    doc = json.loads(r.stdout)
    assert doc["schema"] == 1 and doc["current"] == "loc"
    proj = tmp_path / "proj"
    proj.mkdir()
    r = cc_env.run_cli(["scope", "bind", "S-00001234", "--dir", str(proj), "--no-verify"])
    assert r.returncode == 0, r.stderr
    r = cc_env.run_cli(["scope", "show", "--dir", str(proj), "--json"])
    assert json.loads(r.stdout)["state"] == "bound"
    r = cc_env.run_cli(["graph", "add", "bad", "--graph-id", "-x", "--no-verify"])
    assert r.returncode == 2
    r = cc_env.run_cli(["graph", "add", "evil", "--graph-id", "g-1", "--endpoint-url",
                        "http://example.com", "--no-verify"])
    assert r.returncode == 2 and "loopback" in r.stderr


def test_unknown_command_is_usage_error(cc_env):
    r = cc_env.run_cli(["definitely-not-a-command"])
    assert r.returncode == 2


def test_launch_contract_commands_are_hidden_from_help(cc_env):
    """`mcp serve` and `hook` are what harnesses run; people never see them
    (review: manager finding 7 — argparse printed `serve ==SUPPRESS==`)."""
    top = cc_env.run_cli(["--help"])
    mcp = cc_env.run_cli(["mcp", "--help"])
    assert top.returncode == 0 and mcp.returncode == 0
    for text in (top.stdout, mcp.stdout):
        assert "SUPPRESS" not in text
    rows = lambda text: {ln.split()[0] for ln in text.splitlines() if ln.startswith("    ") and ln.split()}
    assert "serve" not in rows(mcp.stdout)
    assert "hook" not in rows(top.stdout) and "graph" in rows(top.stdout) and "scope" in rows(top.stdout)


@pytest.mark.parametrize("argv", [
    ["hook"],
    ["hook", "prompt", "--harness", "kiro-cli", "--agent"],
    ["hook", "--graph"],
    ["hook", "stop", "--harness"],
])
def test_malformed_hook_argv_still_exits_zero_silently(cc_env, argv):
    """A hook never fails a turn and never writes to stderr (kiro-cli feeds
    hook stderr to the model), even for an argv no adapter writes."""
    r = cc_env.run_cli(argv, input_text="{}")
    assert (r.returncode, r.stdout, r.stderr) == (0, "", "")


def test_bare_scope_command_behaves_as_scope_show(cc_env, tmp_path, monkeypatch, capsys):
    """`neptune-memory scope` with no action is `scope show` for the cwd, not an
    AttributeError traceback (--dir/--json live on `show` only)."""
    from neptune_memory.control import cli

    monkeypatch.chdir(tmp_path)
    assert cli.main(["scope"]) == 0
    bare = capsys.readouterr().out
    assert cli.main(["scope", "show"]) == 0
    assert bare == capsys.readouterr().out and bare.strip()


def test_resolve_in_deleted_cwd_is_unbound_not_raising(cc_env, tmp_path, monkeypatch):
    """resolve never raises: a deleted cwd (os.getcwd raises) resolves as an
    unbound directory, so hooks do nothing there."""
    _add("team")
    gone = tmp_path / "gone"
    gone.mkdir()
    registry.bind(gone, "S-00001234", "team")
    monkeypatch.chdir(gone)
    import shutil
    shutil.rmtree(gone)
    res = registry.resolve(harness="kiro-cli", environ={})
    # No binding is consulted: the registry's current graph, as for any unbound dir.
    assert res.source == "current" and res.alias == "team"


@pytest.mark.parametrize("stdout,want", [
    (b'{"ok": true}\n', {"ok": True}),
    (b'warn: slow\ninfo: x\n{\n  "ok": true,\n  "n": 2\n}\n', {"ok": True, "n": 2}),
    (b'warn: slow\n{"ok": true}\n', {"ok": True}),
    (b'log {braces} here\n{"ok": true}\n', {"ok": True}),
])
def test_package_cli_json_after_log_lines(cc_env, tmp_path, monkeypatch, stdout, want):
    """A package CLI that prints log lines before multi-line (indent=2) JSON
    still answers in JSON: whole output, else from the first
    line starting with '{', else the last line."""
    from neptune_memory.control import pkgcli

    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "neptune-memory-context").write_text("")
    monkeypatch.setattr(paths, "checkout_root", lambda: tmp_path)
    monkeypatch.setattr(paths, "venv_python", lambda root: Path(sys.executable))
    monkeypatch.setattr(envbuild, "build", lambda entry, purpose: {})
    monkeypatch.setattr(pkgcli.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a[0], 0, stdout=stdout, stderr=b""))
    assert pkgcli.run_json("neptune-memory-context", [], entry={}) == (0, want)


def test_package_cli_non_json_keeps_error(cc_env, tmp_path, monkeypatch):
    from neptune_memory.control import pkgcli

    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "neptune-memory-context").write_text("")
    monkeypatch.setattr(paths, "checkout_root", lambda: tmp_path)
    monkeypatch.setattr(paths, "venv_python", lambda root: Path(sys.executable))
    monkeypatch.setattr(envbuild, "build", lambda entry, purpose: {})
    monkeypatch.setattr(pkgcli.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a[0], 3, stdout=b"oops\nnot json\n", stderr=b"boom\n"))
    with pytest.raises(pkgcli.PackageCliError, match=r"did not answer in JSON \(exit 3\): boom"):
        pkgcli.run_json("neptune-memory-context", [], entry={})


def test_package_cli_empty_stdout_on_failure_raises(cc_env, tmp_path, monkeypatch):
    """A tool that crashed (non-zero exit) with no stdout
    returned {} and lost its stderr; it must raise with the stderr tail.
    Empty stdout with exit 0 still answers {}."""
    from neptune_memory.control import pkgcli

    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "neptune-memory-project").write_text("")
    monkeypatch.setattr(paths, "checkout_root", lambda: tmp_path)
    monkeypatch.setattr(paths, "venv_python", lambda root: Path(sys.executable))
    monkeypatch.setattr(envbuild, "build", lambda entry, purpose: {})
    rc = {"code": 1}
    monkeypatch.setattr(pkgcli.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a[0], rc["code"], stdout=b"", stderr=b"Traceback\nImportError: no boto3\n"))
    with pytest.raises(pkgcli.PackageCliError, match=r"exited 1 with no output: ImportError: no boto3"):
        pkgcli.run_json("neptune-memory-project", [], entry={})
    pf = pkgcli.preflight({})
    assert pf["ok"] is False and "ImportError: no boto3" in pf["error"]
    rc["code"] = 0
    assert pkgcli.run_json("neptune-memory-project", [], entry={}) == (0, {})


def _fake_tree(tmp_path, monkeypatch, *tools):
    from neptune_memory.control import pkgcli

    (tmp_path / "bin").mkdir()
    for t in tools:
        (tmp_path / "bin" / t).write_text("")
    monkeypatch.setattr(paths, "checkout_root", lambda: tmp_path)
    monkeypatch.setattr(paths, "venv_python", lambda root: Path(sys.executable))
    monkeypatch.setattr(envbuild, "build", lambda entry, purpose: {})
    calls = []
    return pkgcli, calls


def test_preflight_uses_the_project_tool_when_the_tree_ships_it(cc_env, tmp_path, monkeypatch):
    pkgcli, calls = _fake_tree(tmp_path, monkeypatch, "neptune-memory-project", "neptune-memory-context")
    answer = {"ok": True, "checks": [{"name": "graph", "ok": True, "detail": "x"}], "human_steps": []}

    def run(argv, **k):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(answer).encode(), stderr=b"")

    monkeypatch.setattr(pkgcli.subprocess, "run", run)
    assert pkgcli.preflight({"graph_id": "g-example001"}) == answer
    assert [Path(a[1]).name for a in calls] == ["neptune-memory-project"] and calls[0][2] == "preflight"


def test_preflight_without_a_preflight_tool_checks_the_graph_by_listing_scopes(cc_env, tmp_path,
                                                                               monkeypatch):
    """A tree with no preflight tool (and never the reserved internal
    bootstrap tool) checks the graph with `neptune-memory-context
    --list-scopes`: the `graph` check every caller reads."""
    pkgcli, calls = _fake_tree(tmp_path, monkeypatch, "neptune-memory-context", "neptune-memory-bootstrap")

    def run(argv, **k):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=b'{"scopes": [{"id": "S-0000a001"}]}', stderr=b"")

    monkeypatch.setattr(pkgcli.subprocess, "run", run)
    pf = pkgcli.preflight({"graph_id": "g-example001"})
    assert pf["ok"] is True and pf["checks"] == [
        {"name": "graph", "ok": True, "detail": "graph g-example001 answered (1 scopes)"}]
    assert [Path(a[1]).name for a in calls] == ["neptune-memory-context"] and calls[0][2] == "--list-scopes"


def test_scope_listing_preflight_failure_is_a_failed_graph_check_with_the_credential_hint(
        cc_env, tmp_path, monkeypatch):
    """A failed listing is a failed graph check, not an error, so region
    detection still tries the next region; a credential failure carries the
    edition's credential hint as the human step."""
    pkgcli, calls = _fake_tree(tmp_path, monkeypatch, "neptune-memory-context")

    def run(argv, **k):
        calls.append(argv)
        if "-c" in argv:  # the credential hint, asked of the edition in the venv
            return subprocess.CompletedProcess(argv, 0, stdout=b"aws sts get-caller-identity\n", stderr=b"")
        return subprocess.CompletedProcess(
            argv, 1, stdout=b"", stderr=b"[neptune-memory-context] scope listing failed: ExpiredTokenException\n")

    monkeypatch.setattr(pkgcli.subprocess, "run", run)
    pf = pkgcli.preflight({"graph_id": "g-example001"})
    assert "error" not in pf and pf["ok"] is False
    assert pf["checks"] == [{"name": "graph", "ok": False,
                             "detail": "scope listing failed: ExpiredTokenException"}]
    assert [s["command"] for s in pf["human_steps"]] == ["aws sts get-caller-identity"]
    calls.clear()
    monkeypatch.setattr(pkgcli.subprocess, "run", lambda argv, **k: calls.append(argv) or subprocess.CompletedProcess(
        argv, 1, stdout=b"", stderr=b"ResourceNotFoundException: graph not found\n"))
    pf = pkgcli.preflight({"graph_id": "g-example001"})
    assert pf["human_steps"] == [] and len(calls) == 1  # not a credential failure: no hint asked


@pytest.mark.parametrize("error", ["registry", "embedding"])
def test_package_cli_unbuildable_environment_is_a_failing_answer(cc_env, tmp_path, monkeypatch, error):
    """A graph whose saved embedding settings no longer validate
    (a plugin that fails to load) is one failing doctor row, not a crash:
    run_json raises PackageCliError, preflight and embedding_check answer."""
    from neptune_memory.control import pkgcli
    from neptune_memory.control.registry import RegistryError
    from neptune_memory.embedding_providers import EmbeddingError

    (tmp_path / "bin").mkdir()
    # The public preflight's own tool (the scope listing) and the embedding check.
    for tool in ("neptune-memory-context", "neptune-memory-embeddings"):
        (tmp_path / "bin" / tool).write_text("")
    monkeypatch.setattr(paths, "checkout_root", lambda: tmp_path)
    monkeypatch.setattr(paths, "venv_python", lambda root: Path(sys.executable))
    exc = (RegistryError if error == "registry" else EmbeddingError)("plugin mimic failed to load")

    def build(entry, purpose):
        raise exc
    monkeypatch.setattr(envbuild, "build", build)
    monkeypatch.setattr(pkgcli.subprocess, "run", lambda *a, **k: pytest.fail("must not run the tool"))
    with pytest.raises(pkgcli.PackageCliError, match="cannot build the launch environment.*mimic"):
        pkgcli.run_json("neptune-memory-context", [], entry={})
    for answer in (pkgcli.preflight({}), pkgcli.embedding_check({})):
        assert answer["ok"] is False and "plugin mimic failed to load" in answer["error"]


def test_mcp_serve_malformed_argv_is_a_usage_error(cc_env, monkeypatch, capsys):
    """`mcp serve --graph` (no value) raised _HookArgvError out of
    main as a traceback. It must print one error line and return EX_USAGE (2),
    without starting the server; the hook path keeps its exit-0 rule."""
    from neptune_memory.control import cli

    started = []
    monkeypatch.setattr(cli, "cmd_mcp_serve", lambda a: started.append(a) or 0)
    try:
        rc = cli.main(["mcp", "serve", "--graph"])
    except Exception as exc:  # noqa: BLE001 — the old code let it escape
        rc = f"raised {type(exc).__name__}: {exc}"
    assert rc == cli.EX_USAGE
    assert started == []
    err = capsys.readouterr().err.strip()
    assert err and len(err.splitlines()) == 1 and "Traceback" not in err
    assert cli.main(["hook", "--graph"]) == 0


def test_code_source_git_calls_are_hardened(cc_env, tmp_path, monkeypatch):
    """Code_source ran plain `git -C root`, so a planted
    checkout's core.fsmonitor would run on every auto-bind scan. Every call
    carries the control center's git hardening and GIT_TERMINAL_PROMPT=0,
    as _git_exclude's calls do (one shared definition)."""
    import importlib.util

    from neptune_memory.control import checkout as _patched, cli

    # cc_env stubs checkout.code_source; load a private copy of the real module.
    spec = importlib.util.spec_from_file_location("neptune_memory.control._checkout_real", _patched.__file__)
    checkout = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checkout)
    bindir, log = tmp_path / "fakebin", tmp_path / "git.log"
    bindir.mkdir()
    fake = bindir / "git"
    fake.write_text("#!/bin/sh\n{ printf 'ARGV'; printf ' [%s]' \"$@\"; "
                    "printf ' PROMPT=%s\\n' \"$GIT_TERMINAL_PROMPT\"; } >> " + str(log) + "\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.delenv("GIT_TERMINAL_PROMPT", raising=False)
    root = tmp_path / "checkout"
    root.mkdir()
    checkout.code_source(root)
    cli._git_exclude(str(root))
    lines = log.read_text().splitlines()
    assert len(lines) >= 4  # three code_source calls + the exclude lookup
    want = ("[-c] [core.fsmonitor=] [-c] [core.hooksPath=/dev/null] [-c] [protocol.file.allow=never]")
    for line in lines:
        assert f"[-C] [{root}] {want} " in line, line
        assert line.endswith("PROMPT=0"), line


def test_version_git_calls_are_hardened(cc_env, tmp_path, monkeypatch, capsys):
    """_version_info (reached by `version` and `status`) ran
    plain `git -C root`, so a checkout's core.fsmonitor could run on every
    status read. Both calls carry the shared hardening and
    GIT_TERMINAL_PROMPT=0, as code_source and _git_exclude do."""
    from neptune_memory.control import cli

    bindir, log = tmp_path / "fakebin", tmp_path / "git.log"
    bindir.mkdir()
    fake = bindir / "git"
    fake.write_text("#!/bin/sh\n{ printf 'ARGV'; printf ' [%s]' \"$@\"; "
                    "printf ' PROMPT=%s\\n' \"$GIT_TERMINAL_PROMPT\"; } >> " + str(log) + "\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.delenv("GIT_TERMINAL_PROMPT", raising=False)
    root = tmp_path / "checkout"
    root.mkdir()
    monkeypatch.setattr(paths, "checkout_root", lambda: root)
    assert cli.main(["version"]) == 0
    capsys.readouterr()
    lines = log.read_text().splitlines()
    assert len(lines) == 2, lines  # the sha and the branch lookups
    want = "[-c] [core.fsmonitor=] [-c] [core.hooksPath=/dev/null] [-c] [protocol.file.allow=never]"
    for line in lines:
        assert f"[-C] [{root}] {want} " in line, line
        assert line.endswith("PROMPT=0"), line


def test_graph_import_skips_a_fifo_config_without_blocking(cc_env, capsys):
    """The importers read bin/setup's agent and the KiroCrew
    config with Path.read_text, so a FIFO planted at either path hung
    `graph import` (and setup). They read like the adapters now
    (fsutil.read_json): a FIFO is skipped at once and reported, and nothing
    is registered from it.

    The bound is a REPEATING timer raising a BaseException of our own: the
    old code's `except OSError` would swallow a TimeoutError (an OSError)
    and block on the next FIFO, so the old code must fail here, not hang."""
    import signal

    from neptune_memory.control import cli, importers

    class _Blocked(BaseException):
        pass

    agent = paths.home() / ".kiro" / "agents" / "NeptuneMemory.json"
    agent.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(agent)
    cfg = importers.kirocrew_data_dir() / "config.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(cfg)

    def _interrupt(signum, frame):
        raise _Blocked("graph import blocked on a FIFO")

    old = signal.signal(signal.SIGALRM, _interrupt)
    signal.setitimer(signal.ITIMER_REAL, 5, 1)
    try:
        rc = cli.main(["graph", "import", "--yes"])
    except _Blocked:
        pytest.fail("graph import blocked on a FIFO config")
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
    assert rc == 0
    out = capsys.readouterr().out
    assert f"skipped {agent} (not a regular file)" in out
    assert f"skipped {cfg} (not a regular file)" in out
    assert registry.load().get("graphs", {}) == {}


def test_parse_json_stdout_skips_a_bad_brace_log_line_before_multiline_answer():
    """A log line that starts with ``{`` but is not JSON, before
    an ``indent=2`` answer, must not hide the answer."""
    from neptune_memory.control import pkgcli

    answer = {"ok": True, "checks": [{"name": "graph", "ok": True}]}
    out = "{not json: a log line}\n" + json.dumps(answer, indent=2) + "\nINFO done"
    assert pkgcli._parse_json_stdout(out) == answer


#: Ambient AWS variables the control code reads (cli.py's profile note,
#: importers.ambient_region, doctor's region row, envbuild's credential-sandbox
#: probe and endpoint drop) — a developer's shell must not reach a test.
_AMBIENT_AWS = {
    "AWS_PROFILE": "dev-team", "AWS_DEFAULT_PROFILE": "dev-default", "AWS_REGION": "eu-west-1",
    "AWS_DEFAULT_REGION": "us-east-1", "AWS_SHARED_CREDENTIALS_FILE": "/Users/x/.example-session/u/credentials",
    "AWS_CONFIG_FILE": "/Users/x/.example-session/u/config",
    "AWS_ENDPOINT_URL": "http://localstack:4566", "AWS_ENDPOINT_URL_S3": "http://localstack:4566",
}


def test_isolate_scrubs_ambient_aws_env(monkeypatch, tmp_path):
    """``isolate`` drops the ambient AWS variables (the CI
    image exports ``AWS_DEFAULT_REGION=us-east-1``, which broke a test once)."""
    import _control_env

    for var, val in _AMBIENT_AWS.items():
        monkeypatch.setenv(var, val)
    _control_env.isolate(monkeypatch, tmp_path)
    left = sorted(v for v in _AMBIENT_AWS if v in os.environ)
    assert left == [], f"ambient AWS variables reach the test: {left}"


def test_isolate_redirects_xdg_dirs_under_tmp(monkeypatch, tmp_path):
    """Every ``XDG_*`` the control code reads (services'
    systemd unit dir and episode-index socket, daemon's unit dir, paths'
    state dir) points under the temp dir, never a Linux developer's real
    ``/run/user/<uid>`` or ``~/.config``."""
    import _control_env
    from neptune_memory.control import services

    real = {"XDG_RUNTIME_DIR": "/run/user/1000", "XDG_CONFIG_HOME": "/home/user/.config",
            "XDG_STATE_HOME": "/home/user/.local/state"}
    for var, val in real.items():
        monkeypatch.setenv(var, val)
    monkeypatch.setenv("NEPTUNE_MEMORY_EPISODE_INDEX_SOCK", "/run/user/1000/neptune-memory/episode-index.sock")
    _control_env.isolate(monkeypatch, tmp_path)
    for var in real:
        assert os.environ.get(var, "").startswith(str(tmp_path)), f"{var}={os.environ.get(var)!r}"
    assert services.index_socket_path().startswith(str(tmp_path))
    assert str(services._systemd_user_dir()).startswith(str(tmp_path))
    # The real-HOME variant (kiro-cli's login) still keeps them off the real HOME.
    real_tmp = tmp_path / "real-home-variant"
    _control_env.isolate(monkeypatch, real_tmp, real_home=True)
    for var in real:
        assert os.environ.get(var, "").startswith(str(real_tmp)), f"{var}={os.environ.get(var)!r}"


def test_broken_adapter_is_imported_once_and_reported_the_same(monkeypatch):
    """A failed adapter import is cached, never re-run per call."""
    import types

    from neptune_memory.control import adapters

    calls = []

    def fake_import(modname):
        calls.append(modname)
        raise RuntimeError("boom at import")

    monkeypatch.setitem(adapters.MODULES, "fake-broken", "_fake_broken")
    monkeypatch.setattr(adapters, "_CACHE", {})
    monkeypatch.setattr(adapters, "_ERRORS", {})
    monkeypatch.setattr(adapters, "importlib", types.SimpleNamespace(import_module=fake_import))

    errs = []
    for _ in range(2):
        with pytest.raises(ImportError) as ei:
            adapters.get("fake-broken")
        errs.append(ei.value)
    assert len(calls) == 1, calls
    assert str(errs[0]) == str(errs[1]) == \
        "harness adapter fake-broken failed to load: RuntimeError: boom at import"
    assert errs[0].__cause__ is errs[1].__cause__ is adapters.load_error("fake-broken")


# ------------------------------------------------------------ command stubs


def _registered_commands(mod) -> set:
    """(parser, name) pairs *mod*.register adds to fresh subparsers."""
    import argparse

    p = argparse.ArgumentParser()
    sub = p.add_subparsers()
    ms = sub.add_parser("mcp").add_subparsers()
    before = set(sub.choices)
    mod.register(sub, ms)
    return ({("top", n) for n in set(sub.choices) - before}
            | {("mcp", n) for n in ms.choices})


def test_module_commands_table_matches_each_module():
    """MODULE_COMMANDS names exactly what each module
    registers. Modules not in this tree are skipped."""
    import importlib
    import importlib.util

    from neptune_memory.control import cli

    assert set(cli.MODULE_COMMANDS) == set(cli.COMMAND_MODULES)
    for name in cli.COMMAND_MODULES:
        if importlib.util.find_spec(f"neptune_memory.control.{name}") is None:
            continue
        mod = importlib.import_module(f"neptune_memory.control.{name}")
        assert _registered_commands(mod) == set(cli.MODULE_COMMANDS[name]), name


def test_failed_module_import_stubs_its_real_commands(monkeypatch, capsys):
    """A module that fails to import gets an
    "(unavailable: ...)" stub for each command it registers, not a ghost
    command named after the module."""
    import importlib

    from neptune_memory.control import cli

    real = importlib.import_module

    def broken(name, *a, **k):
        if name in ("neptune_memory.control.services", "neptune_memory.control.mcpmgmt"):
            raise ImportError("simulated broken module")
        return real(name, *a, **k)

    monkeypatch.setattr(cli.importlib, "import_module", broken)
    p = cli.build_parser()
    sub = next(a for a in p._actions if hasattr(a, "choices") and isinstance(a.choices, dict)
               and "graph" in a.choices)
    top = sub.choices
    assert "services" not in top and "mcpmgmt" not in top and "mcp-admin" not in top
    for cmd in ("supervisor", "index", "telemetry", "dispatch"):
        assert cmd in top, cmd
    mcp_sub = top["mcp"].get_default("_mcp_sub")
    for cmd in ("catalog", "list", "add", "remove"):
        assert cmd in mcp_sub.choices, cmd
    args = p.parse_args(["supervisor"])
    assert args.func(args) == cli.EX_FAIL
    assert "supervisor command is unavailable" in capsys.readouterr().err


# -------------------------------------------------------------
@pytest.mark.parametrize("legacy", ["S-0000ABCD", "S-0000abcd", " scope/S-0000ABCD "])
def test_r15_a_legacy_record_scope_still_reads_bound(cc_env, tmp_path, legacy):
    """Binding_for compared the canonical file scope with the
    record's raw scope, so a hand-edited or legacy record read `changed`
    (memory off) though unbind treats the two as equal."""
    _add("team")
    proj = tmp_path / "p"
    proj.mkdir()
    registry.bind(proj, "S-0000abcd", "team")
    data = registry.load()
    key = next(iter(data["bindings"]))
    data["bindings"][key]["scope"] = legacy
    registry.save(data)
    b = registry.binding_for(proj)
    assert b.state == "bound" and b.scope == "scope/S-0000abcd", b


@pytest.mark.parametrize("bad", ["not-a-scope", "", None, 42, ["scope/S-00001234"]])
def test_r15_an_unparseable_record_scope_reads_changed(cc_env, tmp_path, bad):
    _add("team")
    proj = tmp_path / "p"
    proj.mkdir()
    registry.bind(proj, "S-00001234", "team")
    data = registry.load()
    data["bindings"][next(iter(data["bindings"]))]["scope"] = bad
    registry.save(data)
    assert registry.binding_for(proj).state == "changed"


def _r16_import(monkeypatch, capsys, **env):
    """Run `graph import --yes` with only *env* exported and verify stubbed
    (no AWS call), returning (rc, stdout, the regions verify was given)."""
    from neptune_memory.control import cli, importers

    for k in ("NEPTUNE_GRAPH_ID", "NEPTUNE_GRAPH_REGION", "AWS_DEFAULT_REGION", "AWS_REGION",
              "NEPTUNE_MEMORY_AWS_PROFILE", "AWS_PROFILE", "NEPTUNE_MEMORY_AWS_ACCOUNT_ID"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    seen: list = []

    def _verify(entry, env=None, region_explicit=None):
        seen.append(entry["aws_region"])
        return {"verified": False, "entry": dict(entry), "detail": "stubbed"}

    monkeypatch.setattr(importers, "verify", _verify)
    rc = cli.main(["graph", "import", "--yes"])
    return rc, capsys.readouterr().out, seen


def test_r16_env_import_with_malformed_region_falls_back_and_says_so(cc_env, monkeypatch, capsys):
    """A malformed NEPTUNE_GRAPH_REGION made validate_entry fail,
    so the exported graph vanished and `graph import` said 'nothing to import'.
    The region is only a guess (the file importers never take one), so the
    graph is still imported on the default region, verify probes for the
    real one, and the output names the bad value."""
    rc, out, seen = _r16_import(monkeypatch, capsys, NEPTUNE_GRAPH_ID="g-example014",
                                NEPTUNE_GRAPH_REGION="not a region")
    assert rc == 0
    assert "nothing to import" not in out
    assert seen == [registry.DEFAULT_REGION]
    assert "'not a region'" in out and registry.DEFAULT_REGION in out
    assert registry.alias_for_graph_id(registry.load(), "g-example014")


def test_r16_env_import_with_malformed_field_is_skipped_with_reason(cc_env, monkeypatch, capsys):
    """An exported graph that cannot be registered (a malformed
    graph id, or another invalid field) is reported as skipped, with why,
    instead of a bare 'nothing to import'."""
    rc, out, seen = _r16_import(monkeypatch, capsys, NEPTUNE_GRAPH_ID="bad id!")
    assert rc == 0
    assert seen == []
    assert "skipped the exported environment (" in out and "bad id!" in out

    rc, out, seen = _r16_import(monkeypatch, capsys, NEPTUNE_GRAPH_ID="g-example014",
                                NEPTUNE_MEMORY_AWS_ACCOUNT_ID="12x")
    assert seen == []
    assert "skipped the exported environment (" in out and "account_id" in out


def _r17_import(monkeypatch, capsys, tmp_path, kirocrew=None, **env):
    """Run `graph import --yes` with only *env* exported (plus an optional
    KiroCrew app config) and the preflight unable to run (no credentials),
    so every candidate is registered unverified. Returns (rc, stdout,
    {graph_id: registered entry})."""
    from neptune_memory.control import cli, pkgcli

    for k in ("NEPTUNE_GRAPH_ID", "NEPTUNE_GRAPH_REGION", "AWS_DEFAULT_REGION", "AWS_REGION",
              "NEPTUNE_MEMORY_AWS_PROFILE", "AWS_PROFILE", "NEPTUNE_MEMORY_AWS_ACCOUNT_ID",
              "KIROCREW_HOME"):
        monkeypatch.delenv(k, raising=False)
    data_dir = tmp_path / "kc-data"
    data_dir.mkdir()
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(data_dir))
    if kirocrew is not None:
        (data_dir / "config.json").write_text(json.dumps(kirocrew))
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(pkgcli, "preflight", lambda e: {"error": "no credentials", "checks": []})
    rc = cli.main(["graph", "import", "--yes"])
    out = capsys.readouterr().out
    graphs = registry.load()["graphs"]
    return rc, out, {e["graph_id"]: e for e in graphs.values()}


def test_r17_unverified_import_keeps_an_explicit_default_region(cc_env, monkeypatch, capsys, tmp_path):
    """A graph exported as being in us-east-1 (the default
    region), imported unverified in a shell whose AWS_DEFAULT_REGION is
    us-west-2, was recorded in us-west-2 — verify could not tell an
    explicit us-east-1 from a defaulted one. The explicit region wins."""
    rc, out, got = _r17_import(monkeypatch, capsys, tmp_path, NEPTUNE_GRAPH_ID="g-example014",
                               NEPTUNE_GRAPH_REGION=registry.DEFAULT_REGION,
                               AWS_DEFAULT_REGION="us-west-2")
    assert rc == 0
    assert got["g-example014"]["aws_region"] == registry.DEFAULT_REGION
    assert not got["g-example014"].get("verified_at")


def test_r17_unverified_import_of_a_defaulted_region_takes_the_ambient_one(
        cc_env, monkeypatch, capsys, tmp_path):
    """A source that names no region (the KiroCrew app config) still takes
    the ambient region when it cannot be verified, and the in-memory
    explicit-region marker never reaches control.json."""
    rc, out, got = _r17_import(monkeypatch, capsys, tmp_path,
                               kirocrew={"graph_id": "g-example017"},
                               AWS_DEFAULT_REGION="us-west-2")
    assert rc == 0
    entry = got["g-example017"]
    assert entry["aws_region"] == "us-west-2"
    assert not any("explicit" in k for k in entry)


def test_r17_unverified_import_of_a_malformed_region_takes_the_ambient_one(
        cc_env, monkeypatch, capsys, tmp_path):
    """The malformed-region fallback is a default, not an explicit
    region: unverified, the ambient AWS_REGION is recorded."""
    rc, out, got = _r17_import(monkeypatch, capsys, tmp_path, NEPTUNE_GRAPH_ID="g-example014",
                               NEPTUNE_GRAPH_REGION="not a region", AWS_REGION="us-west-2")
    assert rc == 0
    assert "'not a region'" in out
    assert got["g-example014"]["aws_region"] == "us-west-2"


def test_r18_unverified_import_ignores_a_malformed_ambient_region(cc_env, monkeypatch, capsys, tmp_path):
    """Verify used the raw AWS_DEFAULT_REGION as a probe and as
    the unverified fallback, so a malformed one made the entry fail
    validate_entry and the graph was not imported at all. A malformed ambient
    region is ignored: the next valid one (AWS_REGION) or the default wins."""
    rc, out, got = _r17_import(monkeypatch, capsys, tmp_path, kirocrew={"graph_id": "g-example017"},
                               AWS_DEFAULT_REGION="not a region")
    assert rc == 0
    assert got["g-example017"]["aws_region"] == registry.DEFAULT_REGION


def test_r18_unverified_import_takes_the_next_valid_ambient_region(cc_env, monkeypatch, capsys, tmp_path):
    rc, out, got = _r17_import(monkeypatch, capsys, tmp_path, kirocrew={"graph_id": "g-example013"},
                               AWS_DEFAULT_REGION="not a region", AWS_REGION="eu-west-1")
    assert rc == 0
    assert got["g-example013"]["aws_region"] == "eu-west-1"


@pytest.mark.parametrize("source", ["kirocrew", "agent"])
def test_r19_invalid_file_config_is_skipped_with_reason(cc_env, monkeypatch, capsys, source):
    """The KiroCrew config and bin/setup's agent went through
    _clean, which dropped a candidate failing validate_entry silently, so
    `graph import` said nothing to import. They are recorded in *skipped*
    as {file, reason} (the config path), as _from_env records its own."""
    from neptune_memory.control import importers

    if source == "kirocrew":
        path = importers.kirocrew_data_dir() / "config.json"
        doc = {"graph_id": "bad id!"}
    else:
        path = paths.home() / ".kiro" / "agents" / "NeptuneMemory.json"
        doc = {"mcpServers": {"neptune-memory": {"env": {"NEPTUNE_GRAPH_ID": "bad id!"}}}}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc))
    skipped: list = []
    env = {k: v for k, v in os.environ.items() if k != "NEPTUNE_GRAPH_ID"}
    assert importers.discover(env=env, skipped=skipped) == []
    assert [s["file"] for s in skipped] == [str(path)]
    assert "bad id!" in skipped[0]["reason"]

    rc, out, seen = _r16_import(monkeypatch, capsys)
    assert rc == 0 and seen == []
    assert f"skipped {path} (" in out and "bad id!" in out


def test_graph_import_without_a_terminal_needs_yes(cc_env, monkeypatch, capsys):
    """No terminal and no --yes: show what would be registered, register nothing."""
    from neptune_memory.control import cli, importers

    for k in ("NEPTUNE_GRAPH_REGION", "AWS_DEFAULT_REGION", "AWS_REGION", "AWS_PROFILE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-example077")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(importers, "verify", lambda *a, **k: pytest.fail("verify ran without consent"))
    assert cli.main(["graph", "import"]) == cli.EX_USAGE
    assert "would register" in capsys.readouterr().out
    assert not registry.alias_for_graph_id(registry.load(), "g-example077")
