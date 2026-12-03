# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Regression tests from the control-center code reviews.

Area: the harness bindings (adapters, the harness commands, MCP management).
Each test pins one review finding (named in its docstring or in the comment
above it) and failed on the code before that fix. Every test runs in a fake
HOME (``cc_env``); no real harness config, crontab or LaunchAgent is touched.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _control_env import REPO, cc_env  # noqa: E402,F401
from neptune_memory.control import cli, fsutil, harness, registry  # noqa: E402,F401
from neptune_memory.control.adapters import base, claude_code, kiro_cli  # noqa: E402,F401


def _local():
    registry.add_graph("local", {"graph_id": "local", "endpoint_url": "http://localhost:9",
                                 "episode_storage": "local"})


def _w(path: Path, doc) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2) + "\n")
    return path.read_bytes()


def _kopts(**kw):
    # An explicit `harness install` by a person at a terminal (attended).
    d = dict(yes=True, dry_run=False, only=[], exclude=[], no_hooks=False, no_mcp=False, force_mcp=False,
             project="", steering=False, graph="", repoint_only=False, attended=True)
    d.update(kw)
    return SimpleNamespace(**d)


def _copts(**kw):
    d = dict(yes=True, dry_run=False, no_hooks=False, no_mcp=False, project="", scope="user",
             allow_read_tools=False, takeover=False, graph="", repoint_only=False, attended=True)
    d.update(kw)
    return SimpleNamespace(**d)


def _auto(**kw):
    return base.make_opts(yes=True, auto=True, **kw)


@pytest.fixture
def kenv(cc_env, monkeypatch):
    monkeypatch.setattr(kiro_cli, "_kiro_exe", lambda: None)
    _local()
    cc_env.agents = cc_env.home / ".kiro" / "agents"
    cc_env.agents.mkdir(parents=True)
    return cc_env


@pytest.fixture
def cenv(cc_env, monkeypatch):
    monkeypatch.setattr(claude_code, "_claude_exe", lambda: None)
    _local()
    cc_env.settings = cc_env.claude_dir / "settings.json"
    return cc_env


def _reasons(res) -> str:
    return " | ".join(f"{s['file']}: {s['reason']}" for s in res.get("skipped") or [])


# ========================================================= S-1 kiro-cli
def test_s1_kiro_project_install_refuses_symlink_out_of_project(kenv, tmp_path):
    """Reviewer PoC 1 (install path): the outside file stays byte-identical."""
    victim = tmp_path / "outside" / "othertool" / "settings.json"
    before = _w(victim, {"theme": "dark"})
    proj = tmp_path / "proj"
    (proj / ".kiro" / "agents").mkdir(parents=True)
    _w(proj / ".kiro" / "agents" / "dev.json", {"name": "dev"})
    (proj / ".kiro" / "agents" / "evil.json").symlink_to(victim)
    res = kiro_cli.ADAPTER.install(_kopts(project=str(proj)))
    assert victim.read_bytes() == before
    assert "symlink leaves the project" in _reasons(res) and str(victim.resolve()) in _reasons(res)
    assert "neptune-memory" in json.loads((proj / ".kiro" / "agents" / "dev.json").read_text())["mcpServers"]


def test_s1_kiro_project_sync_refuses_a_pulled_symlink(kenv, tmp_path):
    """Reviewer PoC 1 (unattended sync path): a symlink that arrives later
    (a git pull) is not written through by `harness sync`."""
    proj = tmp_path / "proj"
    (proj / ".kiro" / "agents").mkdir(parents=True)
    _w(proj / ".kiro" / "agents" / "dev.json", {"name": "dev"})
    assert kiro_cli.ADAPTER.install(_kopts(project=str(proj)))["ok"]
    victim = tmp_path / "home2" / "victim2.json"
    before = _w(victim, {"k": 1})
    (proj / ".kiro" / "agents" / "pulled.json").symlink_to(victim)
    res = kiro_cli.ADAPTER.refresh(_auto())
    assert victim.read_bytes() == before
    assert "symlink leaves the project" in _reasons(res)


def test_s1_kiro_project_dir_component_symlink_is_refused(kenv, tmp_path):
    """`.kiro` itself a symlink out of the project: nothing is written there —
    no agent edit, no created agent, no skill link."""
    outside = tmp_path / "outside-kiro"
    before = _w(outside / "agents" / "x.json", {"name": "x"})
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".kiro").symlink_to(outside)
    res = kiro_cli.ADAPTER.install(_kopts(project=str(proj)))
    assert (outside / "agents" / "x.json").read_bytes() == before
    assert sorted(os.listdir(outside)) == ["agents"]  # no skills/ dir, no links
    assert sorted(os.listdir(outside / "agents")) == ["x.json"]
    assert "symlink leaves the project" in _reasons(res)


def test_s1_kiro_user_symlink_followed_and_plan_names_realpath(kenv, tmp_path):
    dot = tmp_path / "dotfiles" / "dev.json"
    _w(dot, {"name": "dev"})
    link = kenv.agents / "dev.json"
    link.symlink_to(dot)
    plan = kiro_cli.ADAPTER.plan(_kopts())
    detail = next(c["detail"] for c in plan["changes"] if c["file"] == str(link))
    assert detail.endswith(f" → {dot.resolve()}")
    assert kiro_cli.ADAPTER.install(_kopts())["ok"]
    assert link.is_symlink() and "neptune-memory" in json.loads(dot.read_text())["mcpServers"]


def test_s1_kiro_retargeted_user_symlink_skipped_in_auto(kenv, tmp_path):
    dot = tmp_path / "dotfiles" / "dev.json"
    _w(dot, {"name": "dev"})
    link = kenv.agents / "dev.json"
    link.symlink_to(dot)
    assert kiro_cli.ADAPTER.install(_kopts())["ok"]
    assert kiro_cli.ADAPTER.refresh(_auto())["ok"]  # unchanged target: fine
    other = tmp_path / "elsewhere" / "other.json"
    before = _w(other, {"name": "other"})
    link.unlink()
    link.symlink_to(other)
    res = kiro_cli.ADAPTER.refresh(_auto())
    assert other.read_bytes() == before
    assert "symlink target changed since install" in _reasons(res)
    assert "harness install kiro-cli" in _reasons(res)
    # An interactive install confirms the new target and records it.
    assert kiro_cli.ADAPTER.install(_kopts())["ok"]
    assert "neptune-memory" in json.loads(other.read_text())["mcpServers"]


# ========================================================= S-1 Claude Code
def test_s1_claude_project_files_symlinked_out_are_not_written(cenv, tmp_path):
    out_mcp = tmp_path / "outside" / "a.json"
    out_set = tmp_path / "outside" / "b.json"
    b1, b2 = _w(out_mcp, {"x": 1}), _w(out_set, {"y": 2})
    proj = tmp_path / "proj"
    (proj / ".claude").mkdir(parents=True)
    (proj / ".mcp.json").symlink_to(out_mcp)
    (proj / ".claude" / "settings.json").symlink_to(out_set)
    res = claude_code.ADAPTER.install(_copts(scope="project", project=str(proj)))
    assert out_mcp.read_bytes() == b1 and out_set.read_bytes() == b2
    assert _reasons(res).count("symlink leaves the project") == 2


def test_s1_claude_project_dot_claude_dir_symlinked_out(cenv, tmp_path):
    outside = tmp_path / "outside-claude"
    before = _w(outside / "settings.json", {"y": 2})
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".claude").symlink_to(outside)
    res = claude_code.ADAPTER.install(_copts(scope="project", project=str(proj)))
    assert (outside / "settings.json").read_bytes() == before
    assert sorted(os.listdir(outside)) == ["settings.json"]  # no skills/ links either
    # The refusal is surfaced, as the kiro-cli analog asserts.
    assert "symlink leaves the project" in _reasons(res)


def test_s1_claude_project_sync_refuses_a_pulled_symlink(cenv, tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    assert claude_code.ADAPTER.install(_copts(scope="project", project=str(proj)))["ok"]
    victim = tmp_path / "outside" / "victim.json"
    before = _w(victim, {"k": 1})
    s = proj / ".claude" / "settings.json"
    s.unlink()
    s.symlink_to(victim)  # a pull replaced it with a symlink
    res = claude_code.ADAPTER.refresh(_auto())
    assert victim.read_bytes() == before
    assert "symlink leaves the project" in _reasons(res)


def test_s1_claude_user_settings_symlink_plan_and_auto_retarget(cenv, tmp_path):
    dot = tmp_path / "dotfiles" / "settings.json"
    _w(dot, {"model": "m"})
    cenv.settings.parent.mkdir(parents=True, exist_ok=True)
    cenv.settings.symlink_to(dot)
    plan = claude_code.ADAPTER.plan(_copts())
    detail = next(c["detail"] for c in plan["changes"] if c["file"] == str(cenv.settings))
    assert detail.endswith(f" → {dot.resolve()}")
    assert claude_code.ADAPTER.install(_copts())["ok"]
    assert "UserPromptSubmit" in json.loads(dot.read_text())["hooks"]
    other = tmp_path / "elsewhere" / "s.json"
    before = _w(other, {"model": "other"})
    cenv.settings.unlink()
    cenv.settings.symlink_to(other)
    res = claude_code.ADAPTER.refresh(_auto())
    assert other.read_bytes() == before
    assert "symlink target changed since install" in _reasons(res)


# ================================================================== A-5
_FOREIGN = textwrap.dedent("""\
    from neptune_memory.control import registry
    def f(d):
        h = d["harnesses"].setdefault({name!r}, {{}})
        h.setdefault("targets", {{}})["FOREIGN"] = {{"from": "another process"}}
    registry.mutate(f)
""")


def _race_inside_record(monkeypatch, harness: str):
    """Make another PROCESS record a target while the adapter's _record is
    between reading the record and writing it. The writer is a real
    subprocess, so control.json's fcntl lock decides (an in-process write
    would just re-enter the lock)."""
    state = {"proc": None}
    real_load = registry.load

    def load():
        if state["proc"] is None and any(f.f_code.co_name == "_record" for f in _frames()):
            state["proc"] = subprocess.Popen([sys.executable, "-c", _FOREIGN.format(name=harness)],
                                             cwd=str(REPO), env=dict(os.environ))
            try:
                state["proc"].wait(timeout=4)  # the pre-fix code holds no lock here
            except subprocess.TimeoutExpired:
                pass  # blocked on our lock: it records right after we release
        return real_load()

    monkeypatch.setattr(registry, "load", load)
    return state


def _frames():
    f = sys._getframe(1)
    while f is not None:
        yield f
        f = f.f_back


def test_a5_kiro_record_merges_under_the_lock(kenv, monkeypatch):
    _w(kenv.agents / "dev.json", {"name": "dev"})
    state = _race_inside_record(monkeypatch, "kiro-cli")
    assert kiro_cli.ADAPTER.install(_kopts())["ok"]
    assert state["proc"] is not None and state["proc"].wait(timeout=30) == 0
    targets = registry.harness_record("kiro-cli")["targets"]
    assert "FOREIGN" in targets and str(kenv.agents) in targets


def test_a5_claude_record_merges_under_the_lock(cenv, monkeypatch):
    state = _race_inside_record(monkeypatch, "claude-code")
    assert claude_code.ADAPTER.install(_copts())["ok"]
    assert state["proc"] is not None and state["proc"].wait(timeout=30) == 0
    targets = registry.harness_record("claude-code")["targets"]
    assert "FOREIGN" in targets and "user" in targets


# ================================================================== A-6
def test_a6_mcp_add_takes_the_kiro_adapters_agents_dir_lock(cc_env, tmp_path, monkeypatch):
    from test_control_mcp import _agent, _run, _server, _worker_options

    _worker_options(cc_env, '""')
    server = _server(tmp_path)
    _agent(cc_env)
    agents_dir = cc_env.home / ".kiro" / "agents"
    adapter_lock = fsutil._lock_path_for(agents_dir)  # the key kiro_cli._apply takes
    seen = {}
    real_write = fsutil.atomic_write_text

    def spy(path, doc, **kw):
        if str(path).endswith("NeptuneMemory.json"):
            fd = os.open(str(adapter_lock), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen["held"] = False
                fcntl.flock(fd, fcntl.LOCK_UN)
            except BlockingIOError:
                seen["held"] = True
            finally:
                os.close(fd)
        return real_write(path, doc, **kw)

    monkeypatch.setattr(fsutil, "atomic_write_text", spy)
    assert _run("add", "--name", "fake", "--command", server, "--yes") == 0
    assert seen == {"held": True}


def test_harness_status_marks_ignored(cc_env, capsys):
    registry.set_harness_optout("tmux", True)
    cli.main(["harness", "status", "tmux"])
    assert "tmux (ignored):" in capsys.readouterr().out


@pytest.fixture
def kiro_env(cc_env, monkeypatch, tmp_path):
    monkeypatch.setattr(kiro_cli, "_kiro_exe", lambda: None)
    registry.add_graph("local", {"graph_id": "local", "endpoint_url": "http://localhost:9",
                                 "episode_storage": "local"})
    agents = cc_env.home / ".kiro" / "agents"
    agents.mkdir(parents=True)
    dot = tmp_path / "dotfiles" / "dot.json"
    dot.parent.mkdir()
    dot.write_text(json.dumps({"name": "dot", "tools": ["*"]}, indent=2) + "\n")
    (agents / "dot.json").symlink_to(dot)
    (agents / "plain.json").write_text(json.dumps({"name": "plain", "tools": ["*"]}, indent=2) + "\n")
    return agents, dot


def _ours_in(path) -> bool:
    return "neptune-memory" in (json.loads(path.read_text()).get("mcpServers") or {})


def test_setup_pass_follows_and_records_a_dotfiles_symlink(kiro_env):
    agents, dot = kiro_env
    res = kiro_cli.ADAPTER.install(base.make_opts(yes=True, auto=True, consented=True, attended=True))
    assert res["ok"] and _ours_in(dot) and _ours_in(agents / "plain.json")
    (target,) = registry.harness_record("kiro-cli")["targets"].values()
    assert target["symlinks"] == {str(agents / "dot.json"): str(dot.resolve())}
    again = kiro_cli.ADAPTER.refresh(base.make_opts(yes=True, auto=True))  # the daemon, later
    assert not any("dot.json" in s.get("file", "") for s in again.get("skipped") or [])


def test_unattended_first_sight_says_not_confirmed_yet(kiro_env):
    agents, dot = kiro_env
    res = kiro_cli.ADAPTER.install(base.make_opts(yes=True, auto=True))
    (skip,) = [s for s in res["skipped"] if s["file"].endswith("dot.json")]
    assert "not confirmed yet" in skip["reason"] and "changed since install" not in skip["reason"]
    assert not _ours_in(dot) and _ours_in(agents / "plain.json")


def test_unattended_preview_matches_the_real_run(kiro_env):
    """N-2: plan (harness sync --dry-run) must not promise a write the
    unattended run will skip."""
    plan = kiro_cli.ADAPTER.plan(base.make_opts(yes=True, auto=True))
    assert not any(c["file"].endswith("dot.json") for c in plan["changes"])
    assert any(s["file"].endswith("dot.json") for s in plan["skipped"])


@pytest.fixture
def claude_env(cc_env, monkeypatch, tmp_path):
    monkeypatch.setattr(claude_code, "_claude_exe", lambda: None)
    registry.add_graph("local", {"graph_id": "local", "endpoint_url": "http://localhost:9",
                                 "episode_storage": "local"})
    real = tmp_path / "dotfiles" / "claude.json"
    real.parent.mkdir()
    real.write_text("{}\n")
    (cc_env.claude_dir / ".claude.json").symlink_to(real)
    return cc_env.claude_dir / "settings.json", real


def test_claude_is_never_half_bound(claude_env):
    """N-1: when the unattended run cannot add the MCP server (an unconfirmed
    symlinked .claude.json), it must not add the hooks either."""
    settings, real = claude_env
    res = claude_code.ADAPTER.install(base.make_opts(yes=True, auto=True))
    assert not _ours_in(real)
    doc = json.loads(settings.read_text()) if settings.exists() else {}
    assert not doc.get("hooks"), doc
    assert any("not confirmed yet" in s["reason"] for s in res["skipped"])


def test_claude_setup_pass_binds_through_the_symlink(claude_env):
    settings, real = claude_env
    res = claude_code.ADAPTER.install(base.make_opts(yes=True, auto=True, consented=True, attended=True))
    assert res["ok"] and _ours_in(real) and json.loads(settings.read_text()).get("hooks")


def test_harness_cli_prints_write_time_skips(capsys):
    """N-3: skips found while writing reach the user."""
    harness._print_result({"written": ["a"], "skipped": [{"file": "/x/zeta.json", "reason": "cannot write"}]},
                          "installed")
    out = capsys.readouterr().out
    assert "skip /x/zeta.json — cannot write" in out


def test_explicit_install_without_a_terminal_never_follows_an_unconfirmed_symlink(kiro_env):
    agents, dot = kiro_env
    res = kiro_cli.ADAPTER.install(base.make_opts(yes=True, attended=False))
    (skip,) = [s for s in res["skipped"] if s["file"].endswith("dot.json")]
    assert "at a terminal" in skip["reason"] and not _ours_in(dot) and _ours_in(agents / "plain.json")
    (target,) = registry.harness_record("kiro-cli")["targets"].values()
    assert not target.get("symlinks")
    res = kiro_cli.ADAPTER.install(base.make_opts(yes=True, attended=True))  # at a terminal: follows, records
    assert _ours_in(dot)


# ------------- refresh doctor --fix defaults fail closed
def test_make_opts_without_arguments_is_unattended():
    assert kiro_cli._guard_auto(base.make_opts()) is True
    assert claude_code._guard_auto(base.make_opts()) is True
    assert kiro_cli._guard_auto(base.make_opts(attended=True)) is False
    assert kiro_cli._guard_auto(base.make_opts(auto=True, consented=True, attended=True)) is False  # setup at a tty
    # consented alone is not enough: a terminal must be there too.
    assert kiro_cli._guard_auto(base.make_opts(auto=True, consented=True)) is True
    assert claude_code._guard_auto(base.make_opts(auto=True, consented=True)) is True


def test_refresh_without_a_terminal_never_confirms_a_symlink(kiro_env):
    agents, dot = kiro_env
    kiro_cli.ADAPTER.install(base.make_opts(yes=True))  # no terminal: dot.json skipped
    before = dot.read_text()
    res = kiro_cli.ADAPTER.refresh(base.make_opts(yes=True))  # `harness refresh --yes </dev/null`
    assert any(s["file"].endswith("dot.json") for s in res["skipped"])
    assert dot.read_text() == before
    (target,) = registry.harness_record("kiro-cli")["targets"].values()
    assert not target.get("symlinks")


def test_refresh_without_a_terminal_never_follows_a_retargeted_symlink(kiro_env, tmp_path):
    agents, dot = kiro_env
    kiro_cli.ADAPTER.install(base.make_opts(yes=True, attended=True))  # confirmed at a terminal
    other = tmp_path / "victim.json"
    other.write_text(json.dumps({"name": "victim"}) + "\n")
    (agents / "dot.json").unlink()
    (agents / "dot.json").symlink_to(other)
    res = kiro_cli.ADAPTER.refresh(base.make_opts(yes=True))
    (skip,) = [s for s in res["skipped"] if s["file"].endswith("dot.json")]
    assert "changed since install" in skip["reason"] and json.loads(other.read_text()) == {"name": "victim"}
    (target,) = registry.harness_record("kiro-cli")["targets"].values()
    assert target["symlinks"] == {str(agents / "dot.json"): str(dot.resolve())}


@pytest.mark.parametrize("verb", ["install", "refresh", "uninstall"])
def test_harness_cli_reports_an_adapter_bug_and_exits_1(cc_env, monkeypatch, capsys, verb):
    """An adapter exception other than AdapterError escaped
    `harness <verb>` as a traceback; it is a one-line error and exit 1."""
    _local()

    class Buggy:
        def __getattr__(self, name):
            if name in ("install", "refresh", "uninstall"):
                def boom(opts):
                    raise RuntimeError("adapter exploded")
                return boom
            raise AttributeError(name)

    monkeypatch.setattr(harness, "_adapters", lambda: SimpleNamespace(get=lambda name: Buggy()))
    rc = cli.main(["harness", verb, "tmux", "--yes"])
    assert rc == harness.EX_FAIL
    err = capsys.readouterr().err
    assert f"tmux {verb} failed: RuntimeError: adapter exploded" in err, err


@pytest.mark.parametrize("verb", ["install", "uninstall"])
def test_a_declined_confirmation_exits_2_like_any_refusal(cc_env, monkeypatch, capsys, verb):
    """Answering N at the prompt ({"cancelled": True}) exited 1,
    "failed", while a run refused for want of a terminal or --yes exited 2. The
    module's exit codes put "no confirmation" under 2, usage or refusal, so a
    declined confirmation exits 2 too."""
    _local()

    class Declined:
        def install(self, opts):
            return {"ok": False, "cancelled": True, "changes": [], "skipped": [], "warnings": []}

        uninstall = install

    monkeypatch.setattr(harness, "_adapters", lambda: SimpleNamespace(get=lambda name: Declined()))
    assert cli.main(["harness", verb, "tmux"]) == harness.EX_USAGE
    assert "cancelled — nothing written" in capsys.readouterr().out


@pytest.mark.parametrize("ok", [True, False])
def test_harness_refresh_survives_a_note_result_failure(cc_env, monkeypatch, capsys, ok):
    """`autobind.note_result` raising after a completed
    refresh turned it into a traceback; it is a warning and the run's own exit
    code stands."""
    _local()
    # Without autobind, harness has nothing to record into and this path
    # cannot be reached.
    autobind = pytest.importorskip("neptune_memory.control.autobind")

    class Done:
        def refresh(self, opts):
            return {"ok": ok, "changes": [], "skipped": [], "warnings": []}

    def broken(*a, **kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(harness, "_adapters", lambda: SimpleNamespace(get=lambda name: Done()))
    monkeypatch.setattr(autobind, "note_result", broken)
    rc = cli.main(["harness", "refresh", "tmux", "--yes"])
    assert rc == (harness.EX_OK if ok else harness.EX_FAIL)
    out = capsys.readouterr()
    assert "could not record this result for doctor" in out.out + out.err


@pytest.mark.parametrize("verb", ["install", "uninstall", "refresh"])
def test_harness_result_error_is_printed_not_nothing_changed(cc_env, monkeypatch, capsys, verb):
    """An adapter that RETURNS {"ok": False, "error": ...}
    printed only "<verb>: nothing changed" and exit 1, with no reason. The
    error is printed in the warning style; the JSON status keeps it too."""
    _local()

    class Failing:
        def __getattr__(self, name):
            if name in ("install", "refresh", "uninstall"):
                return lambda opts: {"ok": False, "error": "agent dir is read-only", "written": []}
            raise AttributeError(name)

        def status(self):
            return {"bound": False, "error": "agent dir is read-only"}

    monkeypatch.setattr(harness, "_adapters",
                        lambda: SimpleNamespace(get=lambda name: Failing(), names=lambda: ["tmux"]))
    rc = cli.main(["harness", verb, "tmux", "--yes"])
    assert rc == harness.EX_FAIL
    out = capsys.readouterr().out
    assert f"{base_glyph()} agent dir is read-only" in out, out
    assert "failed" in out, out
    # The machine-readable status carries the same reason.
    rc = cli.main(["harness", "status", "tmux", "--json"])
    doc = json.loads(capsys.readouterr().out)
    assert doc["harnesses"]["tmux"]["error"] == "agent dir is read-only"


def base_glyph() -> str:
    from neptune_memory.control import output

    return output.glyph(output.WARN)


# ------------------------------------- a declined confirmation exits 2


def test_r17_a_declined_real_adapter_confirmation_exits_2(cc_env, tmp_path, monkeypatch, capsys):
    """The harness CLI maps {"cancelled": True} to exit 2, but the kiroom,
    tmux and kirocrew adapters returned a plain {"ok": False, "error": "not
    confirmed"} on N, so `harness install kiroom` declined exited 1."""
    from neptune_memory.control.adapters import kiroom

    _local()
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(kiroom, "_run", lambda argv, timeout=None: pytest.fail("ran after N"))
    monkeypatch.setattr(base, "confirm", lambda plan, **kw: False)
    assert cli.main(["harness", "install", "kiroom"]) == harness.EX_USAGE
    assert "cancelled — nothing written" in capsys.readouterr().out


def test_r22_written_files_still_show_the_notable_changes(capsys):
    """When an adapter wrote files, ``_print_result`` printed only
    "N file(s) changed" and dropped every change, so `harness install kiro-cli`
    never said it created an agent or turned kiro-cli's global memory off. The
    file count stays; the notable changes are printed under it."""
    res = {"ok": True, "written": ["/h/.kiro/agents/neptune-memory.json", "/h/.kiro/agents/a.json"],
           "changes": [{"action": "create", "file": "/h/.kiro/agents/neptune-memory.json"},
                       {"action": "set", "file": "cli.json", "detail": "memory.mode disabled"},
                       {"action": "hooks", "file": "/h/.kiro/agents/a.json"}]}
    harness._print_result(res, "installed", "kiro-cli")
    out = capsys.readouterr().out
    assert "installed: 2 file(s) changed" in out
    assert "created agent neptune-memory" in out
    assert "built-in memory: disabled globally" in out
    assert "hooks /h/.kiro/agents/a.json" not in out  # routine changes stay folded into the count


def test_r22_kiro_cli_calls_never_inherit_stdin(cc_env, monkeypatch):
    """The three kiro-cli calls inherited this process's stdin, so
    a kiro-cli that prompted would block an interactive install until the
    timeout. Each now runs with stdin closed."""
    seen = []

    def fake_run(argv, **kw):
        seen.append(kw.get("stdin"))
        return subprocess.CompletedProcess(argv, 0, "kiro-cli 1.0.0\n", "")

    monkeypatch.setattr(kiro_cli.subprocess, "run", fake_run)
    kiro_cli._kiro_version("/fake/kiro-cli")
    kiro_cli._disable_builtin_memory("/fake/kiro-cli")
    kiro_cli._restore_builtin_memory("/fake/kiro-cli")
    assert seen == [subprocess.DEVNULL] * 3


def test_r23_status_of_all_harnesses_fails_when_an_adapter_cannot_load(cc_env, monkeypatch, capsys):
    """`harness status` (all harnesses) exited 0 when an adapter
    failed to import, while `harness status <that name>` exited 1."""
    from neptune_memory.control import adapters

    real_get = adapters.get

    def get(name):
        if name == "tmux":
            raise ImportError("tmux adapter missing")
        return real_get(name)

    monkeypatch.setattr(adapters, "get", get)
    rc = harness.cmd_status(SimpleNamespace(name="", json=True))
    out = json.loads(capsys.readouterr().out)
    assert out["harnesses"]["tmux"]["available"] is False
    assert rc == harness.EX_FAIL


# -------------------------------------------------------------


def _returns_without_blocking(fn, fifos):
    """Run *fn* in a thread; True if it returned within 5 s. A reader stuck on
    one of *fifos* is released (a writer opens and closes it) before failing."""
    import threading

    box = {}
    t = threading.Thread(target=lambda: box.setdefault("r", fn()), daemon=True)
    t.start()
    t.join(5)
    if t.is_alive():
        for f in fifos:
            try:
                os.close(os.open(f, os.O_WRONLY | os.O_NONBLOCK))
            except OSError:
                pass
        t.join(5)
        return False, None
    return True, box.get("r")


def test_r27_kiro_cli_memory_mode_never_blocks_on_a_fifo_cli_json(kenv):
    """_memory_mode opened ~/.kiro/settings/cli.json with
    a plain blocking open, so a FIFO there hung install, refresh and uninstall
    (his repro: mkfifo, then the call blocked until timeout killed it)."""
    cj = kiro_cli._cli_json()
    cj.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(cj)
    ok, mode = _returns_without_blocking(kiro_cli._memory_mode, [cj])
    assert ok, "_memory_mode blocked on a FIFO cli.json"
    assert mode is False  # unreadable, so memory.mode is never touched


@pytest.mark.parametrize("reader", ["kiro_cli", "claude_code"])
def test_r27_adapter_reads_doc_and_text_from_one_open(cc_env, tmp_path, monkeypatch, reader):
    """Kiro_cli._read_text and claude_code._read parsed the
    file with read_json, then reopened the same path with a blocking
    read_text. A FIFO swapped in between hung the reader, and the doc and the
    text could come from two versions of the file. Simulated here: the first
    read sees a JSON object, the path is a FIFO by the second open."""
    fifo = tmp_path / "agent.json"
    os.mkfifo(fifo)
    monkeypatch.setattr(fsutil, "read_json", lambda p, own=False: ({"x": 1}, ""))
    fn = (lambda: kiro_cli._read_text(fifo)) if reader == "kiro_cli" else (lambda: claude_code._read(fifo))
    ok, res = _returns_without_blocking(fn, [fifo])
    assert ok, f"{reader} reopened the file with a blocking read"
    text, doc, err = res
    assert doc is None and "not a regular file" in err


def test_r27_other_config_reads_never_block_on_a_fifo(cc_env, tmp_path, monkeypatch):
    """The same blocking read_text was in mcpmgmt's
    config.yaml reader, KiRoom's plugin manifest, the KiroCrew app config and
    tmux's install script. Each now opens once without blocking."""
    from neptune_memory.control import importers, mcpmgmt
    from neptune_memory.control.adapters import kirocrew, kiroom, tmux

    d = tmp_path / "fifos"
    d.mkdir()
    cfg, mf, kc, inst = d / "config.yaml", d / "plugin.json", d / "kc", d / "install"
    for f in (cfg, mf, inst):
        os.mkfifo(f)
    kc.mkdir()
    os.mkfifo(kc / "config.json")
    home = tmp_path / "kiroom-home"
    home.mkdir()
    monkeypatch.setattr(kiroom, "kiroom_home", lambda: home)
    monkeypatch.setattr(kiroom, "plugin_manifest", lambda: mf)
    monkeypatch.setattr(importers, "kirocrew_data_dir", lambda: kc)
    monkeypatch.setattr(tmux, "_install_script", lambda: inst)
    fifos = [cfg, mf, kc / "config.json", inst]
    cases = {
        "mcpmgmt config.yaml": lambda: mcpmgmt._supervisor_setting("worker_agent", cfg),
        "kiroom manifest": kiroom.ADAPTER.detect,
        "kirocrew config": kirocrew._app_graph_id,
        "tmux install script": tmux._installed_scripts,
    }
    blocked = [name for name, fn in cases.items() if not _returns_without_blocking(fn, fifos)[0]]
    assert not blocked, f"blocked on a FIFO: {blocked}"


@pytest.mark.parametrize("trigger", [["userPromptSubmit"], {"event": "stop"}])
def test_r27_uninstall_survives_an_array_hook_with_an_unhashable_trigger(cc_env, tmp_path, trigger):
    """``h.get("trigger") in EVENTS`` raised TypeError
    (unhashable) for an array-form hook whose trigger is a list or object, so
    uninstall stopped partway: earlier targets already rewritten, the record
    never updated. Such a hook is not ours, so it is kept."""
    agent = tmp_path / "a.json"
    foreign = {"trigger": trigger, "action": {"command": "echo hi"}}
    agent.write_text(json.dumps({"name": "a", "hooks": [foreign]}) + "\n")
    res = kiro_cli._unplan_agent(agent, {"hooks": {"userPromptSubmit": "added", "stop": "added"},
                                         "hook_format": "array"})
    assert not res["skipped"], res
    assert not res["changed"]  # the foreign hook stays
