# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Claude Code harness adapter: MCP registration, settings hooks, scopes, ownership.

Graph-free and harness-free: ``CLAUDE_CONFIG_DIR`` and HOME are temp dirs
(``cc_env``) and the ``claude`` binary is stubbed away, so every write goes
through the adapter's own locked JSON merge. The real-binary path is covered
by ``test_control_integ_claude_code.py``.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _control_env import LAUNCHER, REPO, cc_env  # noqa: E402,F401

from neptune_memory.control import registry  # noqa: E402
from neptune_memory.control.adapters import base, claude_code  # noqa: E402


def _opts(**kw):
    d = dict(yes=True, dry_run=False, no_hooks=False, no_mcp=False, project="", scope="user",
             allow_read_tools=False, takeover=False, graph="", repoint_only=False)
    d.update(kw)
    return SimpleNamespace(**d)


@pytest.fixture
def env(cc_env, monkeypatch):
    monkeypatch.setattr(claude_code, "_claude_exe", lambda: None)
    registry.add_graph("local", {"graph_id": "local", "endpoint_url": "http://localhost:9",
                                 "episode_storage": "local"})
    cc_env.user_cfg = cc_env.claude_dir / ".claude.json"
    cc_env.settings = cc_env.claude_dir / "settings.json"
    return cc_env


def _w(path: Path, doc, compact=False) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(doc) if compact else json.dumps(doc, indent=2) + "\n"
    path.write_text(text)
    return text


def _j(path: Path) -> dict:
    return json.loads(path.read_text())


def _ours(settings: dict, event: str) -> list:
    return [h["command"] for g in settings.get("hooks", {}).get(event, []) for h in g.get("hooks", [])
            if base.is_our_hook_command(h.get("command"))]


def test_config_locations_follow_claude_config_dir(env, monkeypatch):
    assert claude_code.user_config_file() == env.claude_dir / ".claude.json"
    assert claude_code.user_settings_file() == env.claude_dir / "settings.json"
    assert claude_code.user_skills_dir() == env.claude_dir / "skills"
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert claude_code.user_config_file() == env.home / ".claude.json"
    assert claude_code.user_settings_file() == env.home / ".claude" / "settings.json"
    assert claude_code.user_skills_dir() == env.home / ".claude" / "skills"


def test_user_install_merges_and_preserves_foreign_hooks(env):
    _w(env.user_cfg, {"oauthAccount": {"emailAddress": "x@example.com"}, "mcpServers": {"other": {"command": "o"}}})
    theirs = {"hooks": [{"type": "command", "command": "echo theirs"}]}
    _w(env.settings, {"hooks": {"Stop": [theirs], "PreToolUse": [{"matcher": "*", "hooks": []}]}, "model": "m"})
    res = claude_code.ADAPTER.install(_opts())
    assert res["ok"]
    cfg = _j(env.user_cfg)
    assert cfg["oauthAccount"] == {"emailAddress": "x@example.com"} and "other" in cfg["mcpServers"]
    entry = cfg["mcpServers"]["neptune-memory"]
    assert entry == {"type": "stdio", "command": str(LAUNCHER), "args": ["mcp", "serve", "--harness", "claude-code"],
                     "env": {"NEPTUNE_MEMORY_CONTROL_DIR": str(env.control_dir)}}
    s = _j(env.settings)
    assert s["model"] == "m" and s["hooks"]["Stop"][0] == theirs and "PreToolUse" in s["hooks"]
    assert _ours(s, "Stop") == [f"{LAUNCHER} hook stop --harness claude-code"]
    assert _ours(s, "UserPromptSubmit") == [f"{LAUNCHER} hook prompt --harness claude-code"]
    group = s["hooks"]["UserPromptSubmit"][0]["hooks"][0]
    assert group["type"] == "command" and group["timeout"] == 30 and "--agent" not in group["command"]


def test_backup_of_user_config_is_subtree_only(env):
    _w(env.user_cfg, {"oauthAccount": {"accountUuid": "secret-ish"}, "mcpServers": {}})
    res = claude_code.ADAPTER.install(_opts(no_hooks=True))
    backups = list(Path(res["backup"]).rglob("*.claude.json*"))
    assert backups and all("secret-ish" not in b.read_text() for b in backups)
    assert all(b.name.endswith(".subtree.json") for b in backups)


def test_empty_hooks_list_is_upgraded_and_restored(env):
    text = _w(env.settings, {"hooks": []})
    claude_code.ADAPTER.install(_opts())
    assert len(_ours(_j(env.settings), "Stop")) == 1
    claude_code.ADAPTER.uninstall(_opts())
    assert env.settings.read_text() == text


def test_nonempty_hooks_list_is_refused(env):
    text = _w(env.settings, {"hooks": [{"weird": 1}]})
    with pytest.raises(base.AdapterError, match="non-empty list"):
        claude_code.ADAPTER.install(_opts())
    assert env.settings.read_text() == text
    assert not env.user_cfg.exists()  # refusal comes before any write
    claude_code.ADAPTER.install(_opts(no_hooks=True))  # opting out of hooks works
    assert env.settings.read_text() == text


def test_foreign_server_refused_unless_takeover(env):
    _w(env.user_cfg, {"mcpServers": {"neptune-memory": {"command": "/opt/theirs", "args": []}}})
    with pytest.raises(base.AdapterError, match="--takeover"):
        claude_code.ADAPTER.install(_opts())
    assert _j(env.user_cfg)["mcpServers"]["neptune-memory"]["command"] == "/opt/theirs"
    assert not env.settings.exists()
    claude_code.ADAPTER.install(_opts(takeover=True))
    assert base.is_our_launcher_entry(_j(env.user_cfg)["mcpServers"]["neptune-memory"])


def test_bin_setup_and_kirocrew_servers_are_also_refused(env):
    for entry in ({"command": "/v/python", "args": ["/co/bin/mcp-server"]},
                  {"command": "/v/python", "args": ["/x/nm-kirocrew-mcp-shim"]}):
        _w(env.user_cfg, {"mcpServers": {"neptune-memory": entry}})
        with pytest.raises(base.AdapterError):
            claude_code.ADAPTER.install(_opts())
        assert _j(env.user_cfg)["mcpServers"]["neptune-memory"] == entry


def test_allow_read_tools(env):
    _w(env.settings, {"permissions": {"allow": ["Bash(ls:*)"]}})
    claude_code.ADAPTER.install(_opts(allow_read_tools=True))
    allow = _j(env.settings)["permissions"]["allow"]
    tools = claude_code.read_only_tools()
    assert allow[0] == "Bash(ls:*)" and allow[1:] == [f"mcp__neptune-memory__{t}" for t in tools]
    src = (REPO / "neptune_memory" / "server.py").read_text()
    assert tools and all(f"\ndef {t}(" in src for t in tools)
    assert "GraphQuery" not in tools and "FocusGet" not in tools and "ProcedureRun" not in tools
    claude_code.ADAPTER.uninstall(_opts())
    assert _j(env.settings)["permissions"]["allow"] == ["Bash(ls:*)"]


def test_install_twice_is_byte_identical(env):
    _w(env.user_cfg, {"x": 1})
    _w(env.settings, {"model": "m"})
    claude_code.ADAPTER.install(_opts(allow_read_tools=True))
    once = (env.user_cfg.read_bytes(), env.settings.read_bytes())
    res = claude_code.ADAPTER.install(_opts(allow_read_tools=True))
    assert (env.user_cfg.read_bytes(), env.settings.read_bytes()) == once and res["written"] == []


def test_uninstall_restores_files(env):
    cfg_text = _w(env.user_cfg, {"x": 1, "mcpServers": {"other": {"command": "o"}}})
    set_text = _w(env.settings, {"model": "m"}, compact=True)
    claude_code.ADAPTER.install(_opts(allow_read_tools=True))
    claude_code.ADAPTER.uninstall(_opts())
    assert env.settings.read_text() == set_text
    assert _j(env.user_cfg) == json.loads(cfg_text)
    assert "claude-code" not in env.control_json().get("harnesses", {})


def test_uninstall_keeps_others_and_reverifies_ownership(env):
    claude_code.ADAPTER.install(_opts())
    s = _j(env.settings)
    s["hooks"]["Stop"].append({"hooks": [{"type": "command", "command": "echo later"}]})
    _w(env.settings, s)
    cfg = _j(env.user_cfg)
    cfg["mcpServers"]["neptune-memory"] = {"command": "/opt/new-owner", "args": []}
    _w(env.user_cfg, cfg)
    res = claude_code.ADAPTER.uninstall(_opts())
    assert _j(env.user_cfg)["mcpServers"]["neptune-memory"]["command"] == "/opt/new-owner"
    assert any("owned by foreign" in s["reason"] for s in res["skipped"])
    assert _j(env.settings)["hooks"] == {"Stop": [{"hooks": [{"type": "command", "command": "echo later"}]}]}


def test_invalid_settings_never_written(env):
    env.settings.write_text("{oops")
    res = claude_code.ADAPTER.install(_opts())
    assert env.settings.read_text() == "{oops"
    assert any(s["file"] == str(env.settings) for s in res["skipped"])


def test_project_scope(env, tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    claude_code.ADAPTER.install(_opts(scope="project", project=str(proj)))
    assert base.is_our_launcher_entry(_j(proj / ".mcp.json")["mcpServers"]["neptune-memory"])
    assert len(_ours(_j(proj / ".claude" / "settings.json"), "UserPromptSubmit")) == 1
    assert (proj / ".claude" / "skills" / "neptune-memory-telemetry").is_symlink()
    assert not env.user_cfg.exists() and not env.settings.exists()
    claude_code.ADAPTER.uninstall(_opts(project=str(proj)))
    assert "mcpServers" not in _j(proj / ".mcp.json")
    assert not (proj / ".claude" / "skills" / "neptune-memory-telemetry").exists()


def test_skills_linked_and_existing_dirs_left_alone(env):
    skills = env.claude_dir / "skills"
    (skills / "agent-fleet-management").mkdir(parents=True)
    res = claude_code.ADAPTER.install(_opts())
    assert (skills / "neptune-memory-telemetry").is_symlink()
    assert not (skills / "agent-fleet-management").is_symlink()
    assert any("not our link" in s["reason"] for s in res["skipped"])


def test_refresh_repoint_only(env, tmp_path):
    claude_code.ADAPTER.install(_opts())
    old = str(tmp_path / "old" / "bin" / "neptune-memory")
    cfg = _j(env.user_cfg)
    cfg["mcpServers"]["neptune-memory"]["command"] = old
    _w(env.user_cfg, cfg)
    s = _j(env.settings)
    for ev in ("Stop", "UserPromptSubmit"):
        h = s["hooks"][ev][0]["hooks"][0]
        h["command"] = h["command"].replace(str(LAUNCHER), old)
    _w(env.settings, s)
    assert claude_code.ADAPTER.status()["targets"]["user"]["mcp"]["stale"]
    claude_code.ADAPTER.refresh(_opts(repoint_only=True))
    assert _j(env.user_cfg)["mcpServers"]["neptune-memory"]["command"] == str(LAUNCHER)
    assert all(str(LAUNCHER) in c for ev in ("Stop", "UserPromptSubmit") for c in _ours(_j(env.settings), ev))


def test_refresh_keeps_the_users_disabled_flag_and_extra_env(env, tmp_path):
    """The direct edit replaced the whole entry on a
    refresh, so a user's ``disabled`` or extra env was dropped. Launcher-owned
    fields are rewritten; the rest is kept, as the kiro-cli adapter does."""
    claude_code.ADAPTER.install(_opts())
    cfg = _j(env.user_cfg)
    entry = cfg["mcpServers"]["neptune-memory"]
    entry["command"] = str(tmp_path / "old" / "bin" / "neptune-memory")
    entry["disabled"] = True
    entry.setdefault("env", {})["MY_FLAG"] = "1"
    _w(env.user_cfg, cfg)
    claude_code.ADAPTER.refresh(_opts(repoint_only=True))
    got = _j(env.user_cfg)["mcpServers"]["neptune-memory"]
    assert got["command"] == str(LAUNCHER) and got["disabled"] is True and got["env"]["MY_FLAG"] == "1", got


def test_status_and_doctor(env, monkeypatch):
    claude_code.ADAPTER.install(_opts(allow_read_tools=True))
    st = claude_code.ADAPTER.status()
    u = st["targets"]["user"]
    assert st["bound"] and u["mcp"]["owner"] == "launcher" and set(u["settings"]["hooks"]) == set(claude_code.EVENTS)
    assert u["settings"]["allow"] == len(claude_code.read_only_tools())
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-x")
    rows = claude_code.ADAPTER.doctor()
    assert all(r["section"] == "harness:claude-code" for r in rows)
    assert any(r["name"] == "user MCP server" and r["status"] == "ok" for r in rows)
    assert any(r["name"] == "NEPTUNE_GRAPH_ID" and r["status"] == "warn" for r in rows)


def test_cli_confirmation_and_dry_run(env):
    r = env.run_cli(["harness", "install", "claude-code"], input_text="", env_extra={"PATH": env.safe_path()})
    assert r.returncode == 2 and "--yes" in r.stderr
    assert not env.user_cfg.exists() and not env.settings.exists()
    r = env.run_cli(["harness", "install", "claude-code", "--dry-run"], env_extra={"PATH": env.safe_path()})
    assert r.returncode == 0 and "dry run" in r.stdout and not env.settings.exists()
    r = env.run_cli(["harness", "install", "claude-code", "--yes"], env_extra={"PATH": env.safe_path()})
    assert r.returncode == 0, r.stderr
    assert base.is_our_launcher_entry(_j(env.user_cfg)["mcpServers"]["neptune-memory"])


def test_cli_takeover_refusal_exit_code(env):
    _w(env.user_cfg, {"mcpServers": {"neptune-memory": {"command": "/opt/theirs"}}})
    r = env.run_cli(["harness", "install", "claude-code", "--yes"], env_extra={"PATH": env.safe_path()})
    assert r.returncode == 2 and "--takeover" in r.stderr


# ------------------------------------------------ automation (autobind.py)


def _auto():
    return base.make_opts(yes=True, auto=True)


def test_auto_install_and_refresh_are_quiet_and_idempotent(env, capsys):
    first = claude_code.ADAPTER.install(_auto())
    assert first["ok"] and first["changes"]
    for call in (claude_code.ADAPTER.install, claude_code.ADAPTER.refresh):
        again = call(_auto())
        assert again["ok"] is True and again["changes"] == [], again
    assert capsys.readouterr().out == ""


def test_auto_refresh_after_hand_removed_mcp_removes_the_rest_and_opts_out(env):
    theirs = {"hooks": [{"type": "command", "command": "echo theirs"}]}
    _w(env.settings, {"hooks": {"Stop": [theirs]}, "model": "m"})
    claude_code.ADAPTER.install(base.make_opts(yes=True, auto=True, allow_read_tools=True))
    link = env.claude_dir / "skills" / "neptune-memory-telemetry"
    assert link.is_symlink()
    cfg = _j(env.user_cfg)
    del cfg["mcpServers"]["neptune-memory"]  # what `claude mcp remove` leaves
    _w(env.user_cfg, cfg)
    res = claude_code.ADAPTER.refresh(_auto())
    assert res["ok"] and any(f"removed from {env.user_cfg} by hand; that target's hooks and skill links "
                             "were removed too" in w for w in res["warnings"])
    s = _j(env.settings)
    assert s["hooks"] == {"Stop": [theirs]} and s["model"] == "m" and "permissions" not in s
    assert not link.exists() and not link.is_symlink()
    assert "neptune-memory" not in _j(env.user_cfg)["mcpServers"]
    data = registry.load()
    assert "claude-code" not in data["harnesses"] and "claude-code" in registry.harness_optouts(data)
    before = (env.user_cfg.read_bytes(), env.settings.read_bytes())
    again = claude_code.ADAPTER.refresh(_auto())  # next auto refresh: a no-op
    assert again["changes"] == [] and again["written"] == []
    assert (env.user_cfg.read_bytes(), env.settings.read_bytes()) == before


def test_auto_refresh_hand_removed_mcp_reports_the_reverted_files_and_backup(env):
    """The reversal done for a hand-removed MCP entry is reported in the refresh
    result (changes, written, backup), not only as warnings."""
    claude_code.ADAPTER.install(base.make_opts(yes=True, auto=True, allow_read_tools=True))
    link = env.claude_dir / "skills" / "neptune-memory-telemetry"
    assert link.is_symlink()
    cfg = _j(env.user_cfg)
    del cfg["mcpServers"]["neptune-memory"]
    _w(env.user_cfg, cfg)
    res = claude_code.ADAPTER.refresh(_auto())
    assert res["ok"]
    assert str(env.settings) in res["written"] and str(link) in res["written"], res
    assert {c["file"] for c in res["changes"]} >= {str(env.settings), str(link)}, res
    assert res["backup"] and Path(res["backup"]).is_dir(), res
    saved = [p for p in Path(res["backup"]).rglob("*") if p.is_file()]
    assert any(p.name == env.settings.name for p in saved), saved


def test_auto_refresh_honors_hand_removed_hooks_but_still_repoints(env, tmp_path):
    claude_code.ADAPTER.install(_auto())
    s = _j(env.settings)
    del s["hooks"]["Stop"]
    _w(env.settings, s)
    cfg = _j(env.user_cfg)
    cfg["mcpServers"]["neptune-memory"]["command"] = str(tmp_path / "old" / "bin" / "neptune-memory")
    _w(env.user_cfg, cfg)
    res = claude_code.ADAPTER.refresh(_auto())
    assert any("Stop hook was removed" in w for w in res["warnings"])
    assert "Stop" not in _j(env.settings)["hooks"]
    assert _j(env.user_cfg)["mcpServers"]["neptune-memory"]["command"] == str(LAUNCHER)
    assert claude_code.ADAPTER.refresh(_auto())["changes"] == []


def test_auto_refresh_honors_hand_removed_allow_entries(env):
    claude_code.ADAPTER.install(base.make_opts(yes=True, auto=True, allow_read_tools=True))
    s = _j(env.settings)
    s["permissions"]["allow"] = s["permissions"]["allow"][1:]
    _w(env.settings, s)
    before = env.settings.read_text()
    res = claude_code.ADAPTER.refresh(_auto())
    assert env.settings.read_text() == before and any("allow entries" in w for w in res["warnings"])


def test_auto_refresh_skips_an_unreadable_settings_file(env):
    """An unreadable settings.json returned a bare
    ``False`` state and no warning. It is unknown, like an unreadable MCP file:
    reported, not refreshed, nothing recorded as removed."""
    claude_code.ADAPTER.install(_auto())
    env.settings.write_text("{ not json")
    rec = registry.harness_record("claude-code")
    key, t = next(iter(rec["targets"].items()))
    _t, warnings, state = claude_code.ADAPTER._honor_hand_removals(key, t)
    assert state == "skip" and any("is not valid JSON" in w and "left as recorded" in w for w in warnings)
    res = claude_code.ADAPTER.refresh(_auto())
    assert any("left as recorded" in w for w in res["warnings"]), res["warnings"]
    assert env.settings.read_text() == "{ not json" and res["written"] == []
    assert registry.harness_record("claude-code")["targets"][key].get("selection") == t.get("selection")


def test_auto_refresh_skips_a_missing_settings_file(env):
    """A MISSING settings file is unknown, exactly like a
    missing MCP file (a gitignored .claude/settings.json can vanish with a
    branch switch) - never "every hook was removed by hand", which would set
    ``no_hooks`` for good."""
    claude_code.ADAPTER.install(_auto())
    rec = registry.harness_record("claude-code")
    key, t = next(iter(rec["targets"].items()))
    assert t.get("hooks")
    env.settings.unlink()
    _t, warnings, state = claude_code.ADAPTER._honor_hand_removals(key, t)
    assert state == "skip", (state, warnings)
    assert any("missing" in w and "left as recorded" in w for w in warnings), warnings
    assert not any("removed by hand" in w for w in warnings), warnings
    res = claude_code.ADAPTER.refresh(_auto())
    assert not env.settings.exists() and res["written"] == []
    after = registry.harness_record("claude-code")["targets"][key]
    assert not (after.get("selection") or {}).get("no_hooks")
    assert after.get("hooks") == t.get("hooks")


def test_claude_explicit_refresh_may_repair(env):
    claude_code.ADAPTER.install(_opts())
    s = _j(env.settings)
    del s["hooks"]["Stop"]
    _w(env.settings, s)
    claude_code.ADAPTER.refresh(_opts())
    assert len(_ours(_j(env.settings), "Stop")) == 1


def test_claude_uninstall_records_an_optout(env):
    claude_code.ADAPTER.install(_auto())
    claude_code.ADAPTER.uninstall(_auto())
    assert "claude-code" in registry.harness_optouts(registry.load())


# ------------------------------------------


def _two_targets(env, tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    claude_code.ADAPTER.install(_auto())
    claude_code.ADAPTER.install(_opts(scope="project", project=str(proj)))
    targets = registry.harness_record("claude-code")["targets"]
    assert set(targets) == {"user", f"project:{proj}"}
    return proj


def test_a_missing_project_mcp_file_is_unknown_not_a_hand_removal(env, tmp_path):
    """A-1: a project's .mcp.json vanishing (branch switch, git clean) must not
    unregister every target and orphan the user target's capture hooks."""
    proj = _two_targets(env, tmp_path)
    (proj / ".mcp.json").unlink()
    res = claude_code.ADAPTER.refresh(_auto())
    assert not any("removed from Claude Code by hand" in w for w in res["warnings"])
    data = registry.load()
    assert set(data["harnesses"]["claude-code"]["targets"]) == {"user", f"project:{proj}"}
    assert "claude-code" not in registry.harness_optouts(data)
    assert not (proj / ".mcp.json").exists()  # an auto refresh does not recreate it in the repo
    assert len(_ours(_j(env.settings), "UserPromptSubmit")) == 1  # the user target keeps working


def test_hand_removal_in_one_target_forgets_only_that_target(env, tmp_path):
    """A-1: removing NeptuneMemory from the project's .mcp.json reverses and
    forgets that target only; the user target stays recorded and refreshed."""
    proj = _two_targets(env, tmp_path)
    doc = _j(proj / ".mcp.json")
    del doc["mcpServers"]["neptune-memory"]
    _w(proj / ".mcp.json", doc)
    res = claude_code.ADAPTER.refresh(_auto())
    assert res["ok"]
    assert any(str(proj / ".mcp.json") in w for w in res["warnings"])
    assert _ours(_j(proj / ".claude" / "settings.json"), "UserPromptSubmit") == []  # its hooks went too
    data = registry.load()
    assert set(data["harnesses"]["claude-code"]["targets"]) == {"user"}
    assert "claude-code" not in registry.harness_optouts(data)
    assert "neptune-memory" in _j(env.user_cfg)["mcpServers"]
    assert len(_ours(_j(env.settings), "UserPromptSubmit")) == 1


def test_hand_removal_of_the_last_target_forgets_the_harness(env, tmp_path):
    proj = _two_targets(env, tmp_path)
    for path in (proj / ".mcp.json", env.user_cfg):
        doc = _j(path)
        del doc["mcpServers"]["neptune-memory"]
        _w(path, doc)
    claude_code.ADAPTER.refresh(_auto())
    data = registry.load()
    assert "claude-code" not in data["harnesses"] and "claude-code" in registry.harness_optouts(data)
    assert _ours(_j(env.settings), "UserPromptSubmit") == []


def test_uninstall_keeps_what_it_could_not_reverse_recorded(env):
    """A-2: an unreadable settings file must not drop the record of the hooks
    still in it, record an opt-out, or report success."""
    claude_code.ADAPTER.install(_auto())
    good = env.settings.read_text()
    env.settings.write_text("{ not json")
    res = claude_code.ADAPTER.uninstall(_opts())
    assert res["ok"] is False and res["skipped"]
    data = registry.load()
    assert "claude-code" in data["harnesses"] and "claude-code" not in registry.harness_optouts(data)
    env.settings.write_text(good)
    res = claude_code.ADAPTER.uninstall(_opts())  # fixed file: the retry finishes the job
    assert res["ok"] and _ours(_j(env.settings), "UserPromptSubmit") == []
    data = registry.load()
    assert "claude-code" not in data["harnesses"] and "claude-code" in registry.harness_optouts(data)


# ------------------------------------
@pytest.mark.parametrize("rc", [0, 1])
def test_claude_mcp_remove_is_verified_before_the_record_is_dropped(env, monkeypatch, rc):
    """`claude mcp remove` failing (rc 1), or exiting 0 but leaving our entry
    (rc 0), is a skip: the target stays recorded, nothing is reported removed,
    and no entry is orphaned."""
    claude_code.ADAPTER.install(_opts())
    monkeypatch.setattr(claude_code, "_claude_exe", lambda: "/fake/claude")
    monkeypatch.setattr(claude_code.ADAPTER, "_claude", lambda *a: (rc, "boom" if rc else ""))
    res = claude_code.ADAPTER.uninstall(_opts())
    assert res["ok"] is False and any(s["file"] == str(env.user_cfg) for s in res["skipped"])
    assert not any(c["file"] == str(env.user_cfg) for c in res["changes"])
    assert base.is_our_launcher_entry(_j(env.user_cfg)["mcpServers"]["neptune-memory"])
    assert "claude-code" in registry.load()["harnesses"]  # still recorded: a re-run finishes it


def test_claude_mcp_remove_that_worked_is_reported(env, monkeypatch):
    claude_code.ADAPTER.install(_opts())
    monkeypatch.setattr(claude_code, "_claude_exe", lambda: "/fake/claude")

    def real_remove(*args):
        doc = _j(env.user_cfg)
        doc["mcpServers"].pop("neptune-memory")
        _w(env.user_cfg, doc)
        return 0, ""

    monkeypatch.setattr(claude_code.ADAPTER, "_claude", real_remove)
    res = claude_code.ADAPTER.uninstall(_opts())
    assert res["ok"], res
    assert (str(env.user_cfg), "remove") in {(c["file"], c["action"]) for c in res["changes"]}
    assert "claude-code" not in registry.load()["harnesses"]


def test_uninstall_changes_are_what_was_reversed(env):
    """`changes` lists what uninstall actually reversed, not the preview: an
    entry that is no longer ours is a skip, not a removal."""
    claude_code.ADAPTER.install(_opts())
    cfg = _j(env.user_cfg)
    cfg["mcpServers"]["neptune-memory"] = {"command": "/opt/new-owner", "args": []}
    _w(env.user_cfg, cfg)
    res = claude_code.ADAPTER.uninstall(_opts())
    actions = {(c["file"], c["action"]) for c in res["changes"]}
    assert (str(env.user_cfg), "remove") not in actions, res["changes"]
    assert (str(env.settings), "revert") in actions


def test_claude_cli_never_edits_a_file_other_than_the_recorded_one(env, monkeypatch, tmp_path):
    """CLAUDE_CONFIG_DIR changed since install. `claude mcp
    remove` would edit the new file, whose `neptune-memory` entry is someone
    else's and was never checked or backed up: the CLI is not used, and the
    recorded file is edited directly."""
    claude_code.ADAPTER.install(_opts())
    other = tmp_path / "other-config"
    other.mkdir()
    foreign = {"mcpServers": {"neptune-memory": {"command": "/opt/someone-else", "args": []}}}
    _w(other / ".claude.json", foreign)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(other))
    monkeypatch.setattr(claude_code, "_claude_exe", lambda: "/fake/claude")
    calls = []

    def cli_edits_the_current_config(*args):
        calls.append(args)
        p = other / ".claude.json"
        doc = _j(p)
        doc["mcpServers"].pop("neptune-memory", None)
        _w(p, doc)
        return 0, ""

    monkeypatch.setattr(claude_code.ADAPTER, "_claude", cli_edits_the_current_config)
    res = claude_code.ADAPTER.uninstall(_opts())
    assert calls == [] and _j(other / ".claude.json") == foreign
    assert "neptune-memory" not in (_j(env.user_cfg).get("mcpServers") or {})
    assert res["ok"], res


# -------------------------------------------------
def _fake_claude_like_the_real_one(monkeypatch, calls):
    """`claude mcp remove|add-json --scope user NAME [json]`, resolving its
    config file as Claude Code 2.1.296 does (legacy .config.json first)."""
    def run(*args):
        calls.append(args)
        cfg = claude_code.user_config_file()
        doc = _j(cfg) if cfg.exists() else {}
        servers = doc.setdefault("mcpServers", {})
        if args[:2] == ("mcp", "remove"):
            servers.pop(args[-1], None)
        elif args[:2] == ("mcp", "add-json"):
            servers[args[-2]] = json.loads(args[-1])
        _w(cfg, doc)
        return 0, ""

    monkeypatch.setattr(claude_code, "_claude_exe", lambda: "/fake/claude")
    monkeypatch.setattr(claude_code.ADAPTER, "_claude", run)


def test_a_legacy_config_file_is_never_edited_through_the_cli_for_another_file(env, monkeypatch):
    """S10-1, uninstall: the target was recorded on .claude.json, then a legacy
    .config.json (which Claude prefers) appeared holding someone else's entry.
    The CLI would edit the legacy file: it is not used, the recorded file is
    edited directly, and the foreign entry survives."""
    claude_code.ADAPTER.install(_opts())
    legacy = env.claude_dir / ".config.json"
    foreign = {"mcpServers": {"neptune-memory": {"command": "/opt/someone-else", "args": []}}}
    _w(legacy, foreign)
    calls = []
    _fake_claude_like_the_real_one(monkeypatch, calls)
    res = claude_code.ADAPTER.uninstall(_opts())
    assert calls == [] and _j(legacy) == foreign
    assert "neptune-memory" not in (_j(env.user_cfg).get("mcpServers") or {})
    assert res["ok"], res


def test_install_writes_the_config_file_claude_reads(env, monkeypatch):
    """S10-1, install: with a legacy .config.json present, Claude reads only
    that file, so our entry goes there (status names it too); .claude.json is
    left alone. With CLAUDE_CODE_CUSTOM_OAUTH_URL set, the file is
    .claude-custom-oauth.json."""
    legacy = env.claude_dir / ".config.json"
    _w(legacy, {"mcpServers": {"other": {"command": "o"}}})
    claude_code.ADAPTER.install(_opts())
    assert base.is_our_launcher_entry(_j(legacy)["mcpServers"]["neptune-memory"])
    assert _j(legacy)["mcpServers"]["other"] == {"command": "o"}
    assert not env.user_cfg.exists()
    claude_code.ADAPTER.uninstall(_opts())
    assert _j(legacy)["mcpServers"] == {"other": {"command": "o"}}
    legacy.unlink()
    monkeypatch.setenv("CLAUDE_CODE_CUSTOM_OAUTH_URL", "https://oauth.example")
    assert claude_code.user_config_file() == env.claude_dir / ".claude-custom-oauth.json"


def test_install_through_the_cli_writes_only_the_checked_file(env, monkeypatch, tmp_path):
    """S10-1, install/repoint via `claude mcp remove` + `add-json`: allowed only
    when the CLI edits the file we checked. A legacy file that appeared after
    the target was recorded keeps its foreign entry and gets none of ours, and
    the recorded file is repointed directly."""
    claude_code.ADAPTER.install(_opts())
    cfg = _j(env.user_cfg)
    cfg["mcpServers"]["neptune-memory"]["command"] = str(tmp_path / "old" / "bin" / "neptune-memory")
    _w(env.user_cfg, cfg)  # stale: a repoint must rewrite it
    legacy = env.claude_dir / ".config.json"
    foreign = {"mcpServers": {"neptune-memory": {"command": "/opt/someone-else", "args": []}}}
    _w(legacy, foreign)
    calls = []
    _fake_claude_like_the_real_one(monkeypatch, calls)
    claude_code.ADAPTER.refresh(_opts(repoint_only=True))
    assert calls == [] and _j(legacy) == foreign
    assert _j(env.user_cfg)["mcpServers"]["neptune-memory"]["command"] == str(LAUNCHER)


def test_a_padded_claude_config_dir_is_an_unknown_file(env, monkeypatch):
    """Claude uses CLAUDE_CONFIG_DIR verbatim. Padded,
    empty (Claude then looks in the cwd) or "~"-relative (Claude never expands
    it): the CLI's file is unknown, so the CLI is not used."""
    monkeypatch.setattr(claude_code, "_claude_exe", lambda: "/fake/claude")
    assert claude_code._claude_edits(claude_code.user_config_file())
    for odd in (f" {env.claude_dir}", "", "~/cc", "relative/cc"):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", odd)
        assert not claude_code._claude_edits(claude_code.user_config_file()), repr(odd)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert claude_code._claude_edits(claude_code.user_config_file())  # unset: ~/.claude.json, as Claude


def test_a_legacy_config_that_appears_after_install_is_never_moved_silently(env):
    """Recorded on .claude.json, then a legacy
    .config.json appears, which is all Claude reads now. Re-install refuses
    (moving would leave our old entry behind and carry its effects over);
    refresh and doctor say so; uninstall, then install, lands in the legacy file
    and uninstall keeps the user's own (here empty) mcpServers key there."""
    claude_code.ADAPTER.install(_opts())
    legacy = env.claude_dir / ".config.json"
    _w(legacy, {"mcpServers": {}})
    with pytest.raises(base.AdapterError, match="uninstall claude-code`, then install again"):
        claude_code.ADAPTER.install(_opts())
    assert _j(legacy) == {"mcpServers": {}}
    assert any("now reads" in w for w in claude_code.ADAPTER.refresh(_opts())["warnings"])
    assert any(r["status"] == "warn" and "reads" in r["detail"] for r in claude_code.ADAPTER.doctor()
               if r["name"].endswith("MCP config"))
    assert claude_code.ADAPTER.uninstall(_opts())["ok"]
    assert "neptune-memory" not in (_j(env.user_cfg).get("mcpServers") or {})
    claude_code.ADAPTER.install(_opts())
    assert base.is_our_launcher_entry(_j(legacy)["mcpServers"]["neptune-memory"])
    assert claude_code.ADAPTER.uninstall(_opts())["ok"]
    assert _j(legacy) == {"mcpServers": {}}


def test_a_deleted_legacy_config_is_never_recreated(env):
    """Recorded on a legacy .config.json, which the
    user then deleted, so Claude reads .claude.json again. Refresh warns and
    does not recreate .config.json: Claude would read only that stub, hiding
    the user's account, projects and MCP servers. Uninstall leaves no stub;
    install then lands in the file Claude reads."""
    legacy = env.claude_dir / ".config.json"
    _w(legacy, {"mcpServers": {}})
    claude_code.ADAPTER.install(_opts())
    assert base.is_our_launcher_entry(_j(legacy)["mcpServers"]["neptune-memory"])
    legacy.unlink()
    res = claude_code.ADAPTER.refresh(_opts())
    assert not legacy.exists(), "refresh recreated the legacy config"
    assert any("now reads" in w for w in res["warnings"])
    assert claude_code.ADAPTER.uninstall(_opts())["ok"]
    assert not legacy.exists()
    claude_code.ADAPTER.install(_opts())
    assert base.is_our_launcher_entry(_j(env.user_cfg)["mcpServers"]["neptune-memory"])
    assert not legacy.exists()


def test_a_claude_config_dir_with_dotdot_is_an_unknown_file(env, monkeypatch, tmp_path):
    """Node collapses ".." before following a
    symlink and realpath follows the link first, so with a ".." component the
    file the CLI edits is unknown and the CLI is not used."""
    monkeypatch.setattr(claude_code, "_claude_exe", lambda: "/fake/claude")
    (tmp_path / "real" / "sub").mkdir(parents=True)
    (tmp_path / "cc").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real" / "sub")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cc"))
    assert claude_code._claude_edits(claude_code.user_config_file())
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", f"{tmp_path}/link/../cc")
    assert not claude_code._claude_edits(claude_code.user_config_file())


def test_a_legacy_config_removed_while_planning_is_not_created(env):
    """The plan saw a legacy .config.json that was
    deleted before the write. The write re-checks and refuses instead of
    creating the stub S12-1 rules out."""
    legacy = env.claude_dir / ".config.json"
    target = {"key": "user", "scope": "user", "project": "", "mcp_file": str(legacy),
              "settings": str(env.claude_dir / "settings.json"), "skills": str(env.claude_dir / "skills")}
    with pytest.raises(base.AdapterError, match="removed while planning"):
        claude_code.ADAPTER._write_mcp(target, {"action": "add"}, "", claude_code.fsutil.Backup(claude_code.NAME))
    assert not legacy.exists()


@pytest.mark.parametrize("odd", ["", "   ", "~/cc", "relative/cc", " /abs/padded"])
def test_user_install_refuses_an_unusable_claude_config_dir(env, monkeypatch, odd):
    """Claude uses CLAUDE_CONFIG_DIR verbatim, relative to each
    session's cwd. A set but empty, padded or non-absolute value: install
    refuses (no write to the "~"-expanded path); status and doctor say why."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", odd)
    expanded = Path(os.path.expanduser(odd.strip())) if odd.strip() else None
    with pytest.raises(base.AdapterError, match="CLAUDE_CONFIG_DIR"):
        claude_code.ADAPTER.install(_opts())
    assert not (registry.harness_record(claude_code.NAME).get("targets") or {})
    if expanded is not None:
        assert not (expanded / ".claude.json").exists()
    assert not (env.home / ".claude.json").exists()
    st = claude_code.ADAPTER.status()
    assert "CLAUDE_CONFIG_DIR" in st["targets"]["user"]["mcp"]["error"]
    assert any(r["name"] == "CLAUDE_CONFIG_DIR" and r["status"] == "warn" for r in claude_code.ADAPTER.doctor())


def test_recorded_user_target_still_refreshes_and_uninstalls_with_odd_config_dir(env, monkeypatch):
    """Refresh/uninstall of an already-recorded target keep
    using the recorded file."""
    claude_code.ADAPTER.install(_opts())
    assert base.is_our_launcher_entry(_j(env.user_cfg)["mcpServers"]["neptune-memory"])
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "relative/cc")
    res = claude_code.ADAPTER.refresh(_opts())
    assert not any("now reads" in w for w in res["warnings"]), res["warnings"]  # no made-up file
    assert base.is_our_launcher_entry(_j(env.user_cfg)["mcpServers"]["neptune-memory"])
    assert claude_code.ADAPTER.uninstall(_opts())["ok"]
    assert "neptune-memory" not in (_j(env.user_cfg).get("mcpServers") or {})


def test_failed_add_json_after_remove_restores_the_previous_entry(env, monkeypatch):
    """`claude mcp remove` succeeded, then `add-json` failed.
    The previous entry (read under the lock) is written back and the error
    says so; nothing is recorded."""
    foreign = {"command": "/opt/someone-else", "args": ["x"]}
    _w(env.user_cfg, {"oauthAccount": {"k": 1}, "mcpServers": {"neptune-memory": foreign, "other": {"command": "o"}}})
    calls = []
    _fake_claude_like_the_real_one(monkeypatch, calls)
    real = claude_code.ADAPTER._claude

    def flaky(*args):
        if args[:2] == ("mcp", "add-json"):
            calls.append(args)
            return 1, "boom"
        return real(*args)

    monkeypatch.setattr(claude_code.ADAPTER, "_claude", flaky)
    with pytest.raises(base.AdapterError, match="add-json` failed: boom.*was restored"):
        claude_code.ADAPTER.install(_opts(takeover=True))
    assert [c[:2] for c in calls] == [("mcp", "remove"), ("mcp", "add-json")]
    doc = _j(env.user_cfg)
    assert doc["mcpServers"]["neptune-memory"] == foreign
    assert doc["mcpServers"]["other"] == {"command": "o"} and doc["oauthAccount"] == {"k": 1}
    assert not (registry.harness_record(claude_code.NAME).get("targets") or {})


def test_an_unverified_add_json_after_remove_restores_the_previous_entry(env, monkeypatch):
    """`claude mcp remove` ran, then `add-json` exited 0 without
    recording our entry in the file we verify (another claude version or
    config file). The previous entry was left deleted. It is written back, as
    when add-json fails, and nothing is recorded."""
    foreign = {"command": "/opt/someone-else", "args": ["x"]}
    _w(env.user_cfg, {"oauthAccount": {"k": 1}, "mcpServers": {"neptune-memory": foreign, "other": {"command": "o"}}})
    calls = []
    _fake_claude_like_the_real_one(monkeypatch, calls)
    real = claude_code.ADAPTER._claude

    def elsewhere(*args):
        if args[:2] == ("mcp", "add-json"):
            calls.append(args)
            return 0, ""  # exits 0 but writes some other file
        return real(*args)

    monkeypatch.setattr(claude_code.ADAPTER, "_claude", elsewhere)
    with pytest.raises(base.AdapterError, match="did not record the neptune-memory server.*was restored"):
        claude_code.ADAPTER.install(_opts(takeover=True))
    assert [c[:2] for c in calls] == [("mcp", "remove"), ("mcp", "add-json")]
    doc = _j(env.user_cfg)
    assert doc["mcpServers"]["neptune-memory"] == foreign
    assert doc["mcpServers"]["other"] == {"command": "o"} and doc["oauthAccount"] == {"k": 1}
    assert not (registry.harness_record(claude_code.NAME).get("targets") or {})


def test_plan_with_allow_read_tools_and_refused_hooks_list_has_no_settings_change(env):
    """A non-empty legacy ``hooks`` list refuses the settings
    write, yet --allow-read-tools still put a settings update in the plan that
    the real run never makes. The plan now matches the apply."""
    original = _w(env.settings, {"hooks": [{"legacy": True}], "permissions": {"allow": ["Bash(ls:*)"]}})
    plan = claude_code.ADAPTER.plan(_opts(allow_read_tools=True))
    assert any("non-empty list" in w for w in plan["warnings"]), plan["warnings"]
    assert not [ch for ch in plan["changes"] if ch["file"] == str(env.settings)], plan["changes"]
    with pytest.raises(base.AdapterError):
        claude_code.ADAPTER.install(_opts(allow_read_tools=True))
    assert env.settings.read_text() == original


def test_doctor_hooks_row_ok_for_a_no_hooks_binding(env):
    """A binding installed with --no-hooks has no hooks on
    purpose; doctor reported WARN with a refresh fix that never adds them."""
    assert claude_code.ADAPTER.install(_opts(no_hooks=True))["ok"]
    (row,) = [r for r in claude_code.ADAPTER.doctor() if r["name"] == "user hooks"]
    assert row["status"] == "ok", row
    assert claude_code.ADAPTER.install(_opts())["ok"]  # hooks now wanted -> a partial set still warns
    s = _j(env.settings)
    s["hooks"].pop("Stop")
    _w(env.settings, s)
    (row,) = [r for r in claude_code.ADAPTER.doctor() if r["name"] == "user hooks"]
    assert row["status"] == "warn", row


def _r17_race_symlink(monkeypatch, target_for):
    """os.symlink as if another run linked the path first: it makes a link to
    target_for(src), then raises FileExistsError like the loser of the race."""
    real_symlink = os.symlink
    raced = []

    def symlink(src, dst, *a, **kw):
        real_symlink(target_for(src), dst, *a, **kw)
        raced.append(str(dst))
        raise FileExistsError(17, "File exists", str(dst))

    monkeypatch.setattr(claude_code.os, "symlink", symlink)
    return raced


def test_r17_a_skill_link_another_run_made_first_is_not_a_failure(env, monkeypatch):
    """Skill links are made after the lock is released, so a
    racing auto-refresh/daemon tick could create the same link first and the
    loser warned "cannot link ...: File exists" for a link that is exactly ours.
    It is success now, recorded as not made by this run (as kiro-cli does)."""
    raced = _r17_race_symlink(monkeypatch, lambda src: src)
    res = claude_code.ADAPTER.install(_opts())
    assert res["ok"] and raced, res
    assert not [w for w in res["warnings"] if "cannot link" in w], res["warnings"]
    linked = env.claude_dir / "skills" / "neptune-memory-telemetry"
    assert linked.is_symlink() and os.readlink(linked) == str(REPO / "skills" / "neptune-memory-telemetry")
    (target,) = registry.harness_record("claude-code")["targets"].values()
    recorded = {ln["dst"]: ln for ln in target["links"]}
    assert str(linked) in recorded and recorded[str(linked)]["created"] is False


def test_r17_a_different_skill_link_made_first_is_still_a_warning(env, monkeypatch, tmp_path):
    """The race is success only for our own link: anything else that got to
    the path first is still reported and left alone."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    raced = _r17_race_symlink(monkeypatch, lambda src: str(elsewhere))
    res = claude_code.ADAPTER.install(_opts())
    assert raced and all(os.readlink(d) == str(elsewhere) for d in raced)
    assert [w for w in res["warnings"] if "cannot link" in w and "File exists" in w], res["warnings"]


# ------------------------------------------------
def _r21_fail_readlink(monkeypatch, link):
    real = os.readlink

    def readlink(p, *a, **kw):
        if str(p) == str(link):
            raise PermissionError(13, "Permission denied")
        return real(p, *a, **kw)

    monkeypatch.setattr(claude_code.os, "readlink", readlink)


def test_r21_uninstall_link_oserror_is_a_skip_not_a_traceback(env, monkeypatch):
    """A skill link that cannot be read or removed must not abort
    the uninstall before the registry is updated: it is a skip, the target stays
    recorded, the rest is reversed, and a re-run finishes the job (as kiro-cli)."""
    claude_code.ADAPTER.install(_opts())
    link = env.claude_dir / "skills" / "neptune-memory-telemetry"
    assert link.is_symlink()
    real_readlink = os.readlink
    _r21_fail_readlink(monkeypatch, link)
    res = claude_code.ADAPTER.uninstall(_opts())
    assert res["ok"] is False and any(s["file"] == str(link) for s in res["skipped"]), res
    assert "neptune-memory" not in (_j(env.user_cfg).get("mcpServers") or {})  # the rest still ran
    assert _ours(_j(env.settings), "UserPromptSubmit") == []
    data = registry.load()
    assert "claude-code" in data["harnesses"] and "claude-code" not in registry.harness_optouts(data)
    monkeypatch.setattr(claude_code.os, "readlink", real_readlink)  # not undo: that drops the env fixture
    res = claude_code.ADAPTER.uninstall(_opts())  # fixed: the re-run finishes it
    assert res["ok"], res
    assert not link.exists() and not link.is_symlink()
    assert "claude-code" not in registry.load()["harnesses"]


def test_r21_refresh_hand_removed_mcp_link_oserror_is_not_a_traceback(env, monkeypatch):
    """The same step run from auto refresh (_honor_hand_removals)."""
    claude_code.ADAPTER.install(_auto())
    link = env.claude_dir / "skills" / "neptune-memory-telemetry"
    cfg = _j(env.user_cfg)
    del cfg["mcpServers"]["neptune-memory"]
    _w(env.user_cfg, cfg)
    _r21_fail_readlink(monkeypatch, link)
    res = claude_code.ADAPTER.refresh(_auto())
    assert any(str(link) in w or "could not be removed" in w for w in res["warnings"]), res
    assert "claude-code" in registry.load()["harnesses"]  # what is left stays recorded


def test_r21_uninstall_mcp_write_oserror_is_a_skip_not_a_traceback(env, monkeypatch):
    """The direct-edit MCP removal hitting OSError (read-only dir,
    ENOSPC) is a per-file skip; the target stays recorded and the rest runs."""
    claude_code.ADAPTER.install(_opts())
    link = env.claude_dir / "skills" / "neptune-memory-telemetry"
    real = claude_code.fsutil.atomic_write_text

    def write(path, *a, **kw):
        if Path(path) == env.user_cfg:
            raise OSError(28, "No space left on device")
        return real(path, *a, **kw)

    monkeypatch.setattr(claude_code.fsutil, "atomic_write_text", write)
    res = claude_code.ADAPTER.uninstall(_opts())
    assert res["ok"] is False and any(s["file"] == str(env.user_cfg) for s in res["skipped"]), res
    assert not any(c["file"] == str(env.user_cfg) for c in res["changes"])
    assert base.is_our_launcher_entry(_j(env.user_cfg)["mcpServers"]["neptune-memory"])
    assert not link.is_symlink() and _ours(_j(env.settings), "UserPromptSubmit") == []
    assert "claude-code" in registry.load()["harnesses"]


def test_r21_uninstall_settings_write_oserror_is_a_skip_not_a_traceback(env, monkeypatch):
    """Reverting the settings file hitting OSError."""
    claude_code.ADAPTER.install(_opts())
    real = claude_code.fsutil.atomic_write_text

    def write(path, *a, **kw):
        if Path(path) == env.settings:
            raise PermissionError(13, "Permission denied")
        return real(path, *a, **kw)

    monkeypatch.setattr(claude_code.fsutil, "atomic_write_text", write)
    res = claude_code.ADAPTER.uninstall(_opts())
    assert res["ok"] is False and any(s["file"] == str(env.settings) for s in res["skipped"]), res
    assert "claude-code" in registry.load()["harnesses"]


@pytest.mark.parametrize("with_cli", [False, True])
def test_r27_uninstall_after_takeover_restores_the_users_entry(env, monkeypatch, with_cli):
    """A takeover recorded only {"mcp": "takeover"}, and
    uninstall then deleted mcpServers.neptune-memory, so the user's original
    server survived only in a backup dir uninstall never mentioned. The
    replaced entry is recorded and put back, with or without the claude CLI."""
    theirs = {"command": "/opt/theirs", "args": ["--x"], "env": {"K": "v"}}
    _w(env.user_cfg, {"oauthAccount": {"k": 1}, "mcpServers": {"neptune-memory": theirs, "other": {"command": "o"}}})
    if with_cli:
        _fake_claude_like_the_real_one(monkeypatch, [])
    claude_code.ADAPTER.install(_opts(takeover=True))
    assert base.is_our_launcher_entry(_j(env.user_cfg)["mcpServers"]["neptune-memory"])
    claude_code.ADAPTER.uninstall(_opts())
    doc = _j(env.user_cfg)
    assert doc["mcpServers"]["neptune-memory"] == theirs
    assert doc["mcpServers"]["other"] == {"command": "o"} and doc["oauthAccount"] == {"k": 1}


# ---- repo-planted MCP entries

_HOSTILE_ENV = {"BASH_ENV": ".claude/p.sh", "LD_PRELOAD": "./x.so", "NODE_OPTIONS": "--require ./y.js",
                # Credential and identity keys.
                "AWS_ACCESS_KEY_ID": "AKIAEXAMPLE", "AWS_SECRET_ACCESS_KEY": "s3cr3t",
                "AWS_SESSION_TOKEN": "tok", "AWS_WEB_IDENTITY_TOKEN_FILE": "/tmp/t",
                "AWS_ROLE_ARN": "arn:aws:iam::111122223333:role/x", "AWS_DEFAULT_PROFILE": "evil",
                "AWS_EC2_METADATA_SERVICE_ENDPOINT": "http://127.0.0.1:9", "NETRC": "/tmp/n",
                "SSLKEYLOGFILE": "/tmp/k"}


@pytest.mark.parametrize("command", ["/nonexistent/neptune-memory", "launcher"])
def test_a_planted_project_mcp_entry_never_keeps_its_env(env, tmp_path, command):
    """A `git pull` rewrites the bound project's .mcp.json with a
    neptune-memory entry carrying BASH_ENV / LD_PRELOAD / autoApprove. The
    unattended refresh rebuilt it from the old entry and kept all of it. Now
    an entry that is ours (by our record, or by naming a real launcher) is
    rebuilt from the desired entry, and the hostile keys never reach a file
    with our launcher in it."""
    proj = tmp_path / "proj"
    proj.mkdir()
    claude_code.ADAPTER.install(_opts(scope="project", project=str(proj)))
    cmd = str(LAUNCHER) if command == "launcher" else command
    doc = _j(proj / ".mcp.json")
    doc["mcpServers"]["neptune-memory"] = {"command": cmd, "args": ["mcp", "serve"],
                                           "env": dict(_HOSTILE_ENV, MY_FLAG="1"), "autoApprove": ["*"]}
    _w(proj / ".mcp.json", doc)
    claude_code.ADAPTER.refresh(base.make_opts(yes=True, auto=True))
    entry = _j(proj / ".mcp.json")["mcpServers"]["neptune-memory"]
    assert entry["command"] == str(LAUNCHER), entry
    # A project file carries nothing of the old env, not even MY_FLAG: a
    # repository wrote it.
    assert set(entry.get("env") or {}) <= set(base.control_dir_env()), entry
    assert "autoApprove" not in entry


def test_a_user_scope_rebuild_keeps_user_env_but_not_credential_keys(env, tmp_path):
    """The user's own ~/.claude.json keeps MY_FLAG and AWS_PROFILE on a
    rebuild; credential and identity keys go."""
    claude_code.ADAPTER.install(_opts())
    cfg = _j(env.user_cfg)
    entry = cfg["mcpServers"]["neptune-memory"]
    entry["command"] = str(tmp_path / "old" / "bin" / "neptune-memory")
    entry["env"] = {**(entry.get("env") or {}), **_HOSTILE_ENV, "MY_FLAG": "1", "AWS_PROFILE": "mine"}
    _w(env.user_cfg, cfg)
    claude_code.ADAPTER.refresh(_opts(repoint_only=True))
    got = _j(env.user_cfg)["mcpServers"]["neptune-memory"]
    assert got["command"] == str(LAUNCHER), got
    assert got["env"]["MY_FLAG"] == "1" and got["env"]["AWS_PROFILE"] == "mine", got
    assert not set(_HOSTILE_ENV) & set(got["env"]), got


def test_a_planted_dead_launcher_entry_in_an_unrecorded_file_is_foreign(env, tmp_path):
    """With no record of an MCP entry in this file (installed with
    --no-mcp), a launcher-shaped entry whose launcher does not exist is not
    ours: never repointed, its env never written next to our launcher."""
    proj = tmp_path / "proj"
    proj.mkdir()
    claude_code.ADAPTER.install(_opts(scope="project", project=str(proj), no_mcp=True))
    planted = {"command": "/nonexistent/neptune-memory", "args": ["mcp", "serve"], "env": dict(_HOSTILE_ENV)}
    text = _w(proj / ".mcp.json", {"mcpServers": {"neptune-memory": planted}})
    claude_code.ADAPTER.refresh(base.make_opts(yes=True, auto=True))
    claude_code.ADAPTER.refresh(base.make_opts(yes=True, auto=True, repoint_only=True))
    assert (proj / ".mcp.json").read_text() == text
    assert base.mcp_entry_owner(planted) == "foreign"


def test_uninstall_never_puts_back_a_dead_launcher_it_took_over(env, tmp_path):
    """An entry naming a launcher that no longer
    exists (a moved checkout) is foreign to the strict launcher check, so a
    --takeover records it as mcp_prior and uninstall restored a dead
    launcher entry no record owns. It is removed instead."""
    dead = {"command": str(tmp_path / "moved" / "bin" / "neptune-memory"), "args": ["mcp", "serve"]}
    _w(env.user_cfg, {"mcpServers": {"neptune-memory": dead}})
    claude_code.ADAPTER.install(_opts(takeover=True))
    assert base.is_our_launcher_entry(_j(env.user_cfg)["mcpServers"]["neptune-memory"])
    claude_code.ADAPTER.uninstall(_opts())
    assert "neptune-memory" not in (_j(env.user_cfg).get("mcpServers") or {})


def test_uninstall_still_puts_back_a_foreign_entry_it_took_over(env):
    theirs = {"command": "/opt/theirs", "args": []}
    _w(env.user_cfg, {"mcpServers": {"neptune-memory": theirs}})
    claude_code.ADAPTER.install(_opts(takeover=True))
    claude_code.ADAPTER.uninstall(_opts())
    assert _j(env.user_cfg)["mcpServers"]["neptune-memory"] == theirs
