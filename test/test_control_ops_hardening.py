# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Regression tests from the control-center code reviews.

Area: setup, auto-bind and operations (setup, uninstall, auto-bind, doctor, updater, daemon).
Each test pins one review finding (named in its docstring or in the comment
above it) and failed on the code before that fix. Every test runs in a fake
HOME (``cc_env``); no real harness config, crontab or LaunchAgent is touched.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _control_env import REPO, cc_env  # noqa: E402,F401
from neptune_memory.control import (  # noqa: E402,F401
    adapters,
    autobind,
    checkout,
    cli,
    daemon,
    doctor,
    harness,
    output,
    paths,
    pkgcli,
    registry,
    setup_cmd,
    uninstall,
    update,
)
from neptune_memory.control.adapters import base, kiro_cli  # noqa: E402,F401


# ================================================================== S-5
def test_s5_path_dir_safety_predicate(tmp_path, monkeypatch):
    ok = tmp_path / "ok"
    ok.mkdir(mode=0o755)
    os.chmod(ok, 0o755)
    shared = tmp_path / "shared"
    shared.mkdir()
    os.chmod(shared, 0o777)
    group = tmp_path / "group"
    group.mkdir()
    os.chmod(group, 0o775)
    assert daemon.path_dir_is_safe(str(ok)) is True
    assert daemon.path_dir_is_safe(str(shared)) is False
    assert daemon.path_dir_is_safe(str(group)) is False
    real_stat = os.stat
    foreign = SimpleNamespace(st_uid=os.getuid() + 4242, st_mode=0o40755)
    monkeypatch.setattr(daemon.os, "stat", lambda p, *a, **k: foreign if p == str(ok) else real_stat(p, *a, **k))
    assert daemon.path_dir_is_safe(str(ok)) is False


def test_s5_sane_path_drops_unsafe_dirs(cc_env, monkeypatch):
    monkeypatch.setattr(daemon.os.path, "isdir", lambda p: True)
    monkeypatch.setattr(daemon, "path_dir_is_safe", lambda d: d != "/opt/shared/bin")
    got = daemon.sane_path({"PATH": "/opt/shared/bin:/opt/mine/bin"}).split(":")
    assert "/opt/shared/bin" not in got and got[0] == "/opt/mine/bin"


def test_doctor_fix_passes_keep_foreign():
    fixes = doctor.plan_fixes([{"status": "warn", "fix": "launchers"}])
    assert fixes[0]["argv"][-1] == "--keep-foreign"


def test_update_install_launchers_passes_keep_foreign(monkeypatch):
    from neptune_memory.control import update

    seen = []
    monkeypatch.setattr(update, "_run", lambda argv, **k: seen.append(argv)
                        or subprocess.CompletedProcess(argv, 0, "", ""))
    update._install_launchers(sys.executable, REPO)
    assert seen[0][-1] == "--keep-foreign"


# ------------------------------------------------------------------ S-6
def test_policy_apply_without_tty_records_no_consent(cc_env, monkeypatch, capsys):
    from neptune_memory.control import update

    monkeypatch.setattr(update, "_tty", lambda: False)
    assert cli.main(["update", "policy", "apply"]) == 0
    s = registry.load()["settings"]["update"]
    assert s["policy"] == "apply" and not s.get("consent_at")
    assert "not enabled (no terminal)" in capsys.readouterr().out


def test_apply_yes_without_tty_records_no_consent(cc_env, monkeypatch):
    from neptune_memory.control import update

    seen = {}
    monkeypatch.setattr(update, "_tty", lambda: False)
    monkeypatch.setattr(update, "_root_or_error", lambda: REPO)
    monkeypatch.setattr(update, "apply", lambda root, opts: seen.update(opts) or
                        {"result": "up-to-date", "detail": "", "commits": [], "warnings": []})
    assert cli.main(["update", "apply", "--yes"]) == 0
    assert seen["record_consent"] is False


# ------------------------------------------------------------------
def test_ignore_a_bound_harness_says_it_is_still_bound(cc_env, capsys):
    registry.record_harness("claude-code", {"targets": {"user": {}}})
    cli.main(["harness", "ignore", "claude-code"])
    assert "it is still bound: neptune-memory harness uninstall claude-code" in capsys.readouterr().out


# ------------------------------------------------------------------
def test_doctor_runs_no_aws_probe_for_the_local_graph(cc_env, monkeypatch):
    registry.add_graph("loc", {"graph_id": "local"}, make_current=True)
    monkeypatch.setattr(pkgcli, "preflight", lambda e: (_ for _ in ()).throw(AssertionError("probed")))
    rows = doctor.collect(doctor.default_opts(section="graphs"))
    assert len(rows) == 1 and rows[0]["status"] == "skip" and "local test graph" in rows[0]["detail"]


def _graph_rows(monkeypatch, detail):
    registry.add_graph("g", {"graph_id": "g-example013", "verified_at": "x"}, make_current=True)
    monkeypatch.setattr(pkgcli, "preflight", lambda e: {"checks": [{"name": "graph", "ok": False,
                                                                    "detail": detail}],
                                                        "human_steps": [{"command": "aws sso login",
                                                                         "why": "x"}]})
    return [r for r in doctor.collect(doctor.default_opts(section="graphs")) if r["status"] == "error"][0]


def test_validation_exception_is_a_bad_graph_id(cc_env, monkeypatch):
    r = _graph_rows(monkeypatch, "ValidationException: graph identifier must satisfy g-[a-z0-9]{10}")
    assert "not a Neptune Analytics graph id" in r["detail"] and "aws sso login" not in r["remedy"]


def test_credential_remedy_only_for_credential_failures(cc_env, monkeypatch):
    assert "aws sso login" in _graph_rows(monkeypatch, "ExpiredTokenException")["remedy"]


# ------------------------------------------------------------------ uninstall
class _Un:
    def __init__(self, name):
        self.name = name

    def uninstall(self, opts):
        registry.forget_harness(self.name)
        return {"ok": True, "changes": []}


def test_uninstall_all_says_how_to_rebind_and_keeps_bindings(cc_env, tmp_path, monkeypatch, capsys):
    from neptune_memory.control import daemon

    registry.add_graph("loc", {"graph_id": "local"}, make_current=True)
    (tmp_path / "proj").mkdir()
    registry.bind(str(tmp_path / "proj"), "S-00000abc", "loc")
    registry.record_harness("kiro-cli", {"targets": {"x": {}}})
    monkeypatch.setattr(adapters, "get", lambda n: _Un(n))
    monkeypatch.setattr(daemon, "uninstall", lambda a: 0)
    uninstall.cmd_uninstall(argparse.Namespace(all=True, harness=None, keep_daemon=False,
                                               purge_registry=False, yes=True))
    out = capsys.readouterr().out
    assert "setup will not rebind kiro-cli until neptune-memory harness unignore" in out
    assert "--purge-registry" in out and "Kept 1 directory binding" in out


def test_r19_uninstall_all_does_not_name_a_still_bound_harness_as_opted_out(cc_env, monkeypatch, capsys):
    """The 'setup will not rebind' line named every target,
    including one whose unbind failed (still bound, no opt-out recorded)."""
    from neptune_memory.control import daemon

    class _Fail(_Un):
        def uninstall(self, opts):
            return {"ok": False, "changes": [], "error": "boom"}

    registry.add_graph("loc", {"graph_id": "local"}, make_current=True)
    registry.record_harness("kiro-cli", {"targets": {"x": {}}})
    registry.record_harness("claude-code", {"targets": {"x": {}}})
    monkeypatch.setattr(adapters, "get", lambda n: _Fail(n) if n == "claude-code" else _Un(n))
    monkeypatch.setattr(daemon, "uninstall", lambda a: 0)
    rc = uninstall.cmd_uninstall(argparse.Namespace(all=True, harness=None, keep_daemon=False,
                                                    purge_registry=False, yes=True))
    out = capsys.readouterr().out
    assert rc != 0
    line = [ln for ln in out.splitlines() if "will not rebind" in ln]
    assert len(line) == 1 and "kiro-cli" in line[0] and "claude-code" not in line[0], out


# ------------------------------------------------------------------
def test_no_empty_section_header_for_skipped_rows(capsys):
    import io

    buf = io.StringIO()
    output.render_checks([output.check("a", output.SKIP, section="harness:kiroom"),
                          output.check("b", output.OK, section="x")], stream=buf)
    assert "harness:kiroom" not in buf.getvalue()
    assert "harness:kiroom: a" in doctor._summary([output.check("a", output.SKIP, section="harness:kiroom")])


def test_sync_dry_run_says_nothing_would_change(cc_env, monkeypatch, capsys):
    class A:
        def detect(self):
            return {"installed": True}

        def plan(self, opts):
            return {"changes": []}

    monkeypatch.setattr(adapters, "names", lambda: ["kiro-cli"])
    monkeypatch.setattr(adapters, "get", lambda n: A())
    monkeypatch.delenv(autobind.ENV_OFF, raising=False)
    registry.record_harness("kiro-cli", {"targets": {"x": {}}})
    autobind.cmd_sync(argparse.Namespace(dry_run=True, json=False))
    assert "nothing would change" in capsys.readouterr().out


def test_keep_daemon_has_help():
    help_text = cli.build_parser()._subparsers._group_actions[0].choices["uninstall"].format_help()
    assert "leave the background daemon" in help_text


def test_import_unverified_uses_ambient_region(cc_env, monkeypatch, capsys):
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-example013")
    # AWS_DEFAULT_REGION outranks AWS_REGION (graph.py reads it), and the CI
    # task sets it to us-east-1: clear it so AWS_REGION is the ambient region.
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    monkeypatch.setattr(pkgcli, "preflight", lambda e: {"error": "no credentials", "checks": []})
    assert cli.main(["graph", "import", "--yes"]) == 0
    entry = next(iter(registry.load()["graphs"].values()))
    assert entry["aws_region"] == "eu-west-1" and not entry.get("verified_at")
    assert "unverified" in capsys.readouterr().out
    rows = doctor.collect(doctor.default_opts(section="graphs", offline=True))
    assert any("region not verified" in r["detail"] and r["status"] == "warn" for r in rows)


# ------------------------------------------------------------------
def test_setup_announces_created_agent_and_global_memory_change(cc_env, monkeypatch, capsys):
    # cc_env opts out of auto-bind; setup honours that now.
    monkeypatch.delenv(autobind.ENV_OFF, raising=False)
    from neptune_memory.control import setup_cmd

    changes = [{"file": "/h/.kiro/agents/neptune-memory.json", "action": "create", "detail": "no agents found"},
               {"file": "/h/.kiro/settings/cli.json", "action": "set",
                "detail": "memory.mode=disabled (kiro-cli built-in memory off)"},
               {"file": "/h/.kiro/agents/x.json", "action": "update", "detail": "add"}]
    monkeypatch.setattr(autobind, "plan", lambda: [{"name": "kiro-cli", "action": "install", "reason": "r",
                                                    "detected": True, "optout": False}])
    monkeypatch.setattr(autobind, "sync", lambda only=(), **_k: {"results": [
        {"name": "kiro-cli", "ok": True, "changes": changes}]})
    args = argparse.Namespace(no_harness=False, no_auto_bind=False, skip_harness=None, harness=None,
                              all_harnesses=False, yes=True, harness_graph="")
    setup_cmd.step_harnesses(args, "loc")
    out = capsys.readouterr().out
    assert "created agent neptune-memory (use: kiro-cli chat --agent neptune-memory)" in out
    assert "kiro-cli built-in memory: disabled globally (restore: kiro-cli settings memory.mode read_write)" in out
    assert "x.json" not in out


# ------------------------------------------------------------------ setup
def _harness_args(**over):
    base = dict(no_harness=False, no_auto_bind=False, skip_harness=None, harness=None,
                all_harnesses=False, yes=True, harness_graph="")
    base.update(over)
    return argparse.Namespace(**base)


@pytest.fixture
def opted_out(cc_env, monkeypatch):
    from neptune_memory.control import setup_cmd

    class A:
        def detect(self):
            return {"installed": True}

    monkeypatch.setattr(adapters, "names", lambda: ["kiro-cli", "claude-code"])
    monkeypatch.setattr(adapters, "get", lambda n: A())
    monkeypatch.delenv(autobind.ENV_OFF, raising=False)
    monkeypatch.setattr(autobind, "sync", lambda only=(), **_k: {"results": []})
    monkeypatch.setattr(setup_cmd, "code_source_ok", lambda args: True)
    for n in ("kiro-cli", "claude-code"):
        registry.set_harness_optout(n, True)
    autobind.set_auto(False)
    return setup_cmd


def test_interactive_setup_offers_to_reenable_opted_out(opted_out, monkeypatch):
    asked = []
    monkeypatch.setattr(opted_out, "_ask_tty", lambda q: asked.append(q) or True)
    monkeypatch.setattr(opted_out, "_ask", lambda q, default, yes: True)
    opted_out.step_harnesses(_harness_args(yes=False), "loc")
    assert asked and "re-enable kiro-cli, claude-code?" in asked[0]
    assert registry.harness_optouts(registry.load()) == [] and autobind.enabled()


def test_setup_yes_keeps_optouts_and_says_how(opted_out, capsys):
    opted_out.step_harnesses(_harness_args(yes=True), "loc")
    assert registry.harness_optouts(registry.load()) == ["claude-code", "kiro-cli"]
    assert "harness unignore NAME && neptune-memory harness auto on" in capsys.readouterr().out


def test_setup_names_the_code_agents_run_and_refuses_a_worktree(cc_env, monkeypatch, capsys):
    from neptune_memory.control import setup_cmd

    monkeypatch.setattr(checkout, "code_source", lambda root: {
        "root": "/wt", "branch": "feat/x", "sha": "abc1234", "channel": "main", "worktree": True})
    monkeypatch.setattr(setup_cmd, "_ask_tty", lambda q: False)
    assert setup_cmd.code_source_ok(argparse.Namespace(yes=False)) is False
    out = capsys.readouterr().out
    assert "agents will run code from /wt (branch feat/x, abc1234)" in out
    assert "not the update channel main" in out and "linked git worktree" in out
    assert setup_cmd.code_source_ok(argparse.Namespace(yes=True)) is True


# ------------------------------------------------------------------
def test_setup_output_is_uniform(cc_env, monkeypatch, capsys):
    from neptune_memory.control import daemon, setup_cmd

    monkeypatch.setattr(setup_cmd, "step_install", lambda root, **k: True)
    monkeypatch.setattr(setup_cmd, "step_launchers", lambda root, **k: None)
    monkeypatch.setattr(doctor, "collect", lambda opts: [])
    monkeypatch.setattr(daemon, "install", lambda a: 0)
    monkeypatch.setattr(daemon, "_units_live", lambda: False)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    args = argparse.Namespace(graph_id="local", alias="loc", region="", profile="", account="", role="",
                              provider="", replace=False, no_verify=True, no_bootstrap=True, harness=None,
                              all_harnesses=False, skip_harness=None, no_auto_bind=False, no_harness=True,
                              harness_graph="", bind_cwd="", daemon=False, no_daemon=False, yes=True)
    setup_cmd.cmd_setup(args)
    out = capsys.readouterr().out
    assert "skipped (--no-bootstrap)" in out
    assert "nothing to bind (use --bind-cwd S-…)" in out
    assert "daemon unit written, not loaded (render-only)" in out and "daemon installed" not in out
    assert "region: us-east-1 (default)" in out
    assert f"{REPO / 'bin' / 'neptune-memory'} status" in out
    assert "offline checks only — run neptune-memory doctor to check the graph" in out


WORKTREE = {"root": "/wt", "branch": "feat/x", "sha": "abc1234", "channel": "main", "worktree": True}


@pytest.fixture
def unusual(cc_env, monkeypatch):
    """This checkout is a linked worktree on a feature branch, never accepted."""
    monkeypatch.setattr(checkout, "code_source", lambda root: dict(WORKTREE, root=str(root)))
    monkeypatch.delenv(autobind.ENV_OFF, raising=False)
    calls = []

    class Adapter:
        def detect(self):
            return {"installed": True}

        def status(self):
            return {"bound": False}

        def install(self, opts):
            calls.append("install")
            return {"ok": True, "changes": [{"file": "x", "action": "update"}]}

        refresh = install

        def plan(self, opts):
            return {"changes": []}

    from neptune_memory.control import adapters

    monkeypatch.setattr(adapters, "get", lambda n: Adapter())
    monkeypatch.setattr(autobind, "plan", lambda data=None: [{"name": "kiro-cli", "action": "install"}])
    return calls


def test_sync_refuses_an_unaccepted_checkout(unusual, capsys):
    summary = autobind.sync()
    assert summary["results"] == [] and "never accepted" in summary["skipped"] and unusual == []
    assert autobind.cmd_sync(argparse.Namespace(dry_run=False, json=False)) == 1
    assert "not binding:" in capsys.readouterr().err


def test_daemon_autobind_job_skips_an_unaccepted_checkout(unusual):
    assert daemon.job_autobind().startswith("skipped:") and unusual == []


def test_doctor_fix_autobind_reports_the_refusal(unusual):
    from neptune_memory.control import doctor

    res = doctor.apply_fix({"id": "autobind"})
    assert res["ok"] is False and "never accepted" in res["detail"] and unusual == []


def test_doctor_rows_say_auto_bind_is_paused(unusual):
    rows = {r["name"]: r for r in autobind.doctor_rows()}
    assert rows["auto-bind checkout"]["status"] == "warn" and "paused" in rows["auto-bind checkout"]["detail"]


def test_accepting_in_setup_lets_automation_bind(unusual, monkeypatch):
    monkeypatch.setattr(setup_cmd, "_ask_tty", lambda q: True)
    assert setup_cmd.code_source_ok(argparse.Namespace(yes=False)) is True
    assert checkout.checkout_accepted() == (True, "")
    assert autobind.sync()["results"] and unusual == ["install"]


def test_refusing_in_setup_skips_the_daemon_and_the_sync_hint(unusual, monkeypatch, capsys):
    monkeypatch.setattr(setup_cmd, "_ask_tty", lambda q: False)
    args = argparse.Namespace(yes=False, no_daemon=False)
    assert setup_cmd.code_source_ok(args) is False and args.code_source_refused is True
    monkeypatch.setattr(daemon, "install", lambda a: pytest.fail("no daemon from a refused checkout"))
    setup_cmd.step_daemon(args)
    assert "skipped: you did not accept this checkout" in capsys.readouterr().out
    assert checkout.checkout_accepted()[0] is False


def test_explicit_harness_install_warns_and_accepts(unusual, capsys, monkeypatch):
    from neptune_memory.control import output

    monkeypatch.setattr(output, "attended", lambda: True)  # a person at a terminal
    rc = harness._run(argparse.Namespace(name="kiro-cli", yes=True, dry_run=False), "install", "installed")
    out = capsys.readouterr().out
    assert rc == 0 and "never accepted" in out
    assert checkout.checkout_accepted() == (True, "")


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


def test_recovery_ignores_the_journals_interpreter_and_foreign_freeze(cc_env, tmp_path, monkeypatch):
    """Recovery recomputes the venv and only trusts a freeze
    file we wrote, never what the journal names."""
    seen = {}
    monkeypatch.setattr(update, "read_journal", lambda root: {
        "prev": "a" * 40, "new": "b" * 40, "phase": "rolling-back",
        "py": "/evil/python", "freeze": str(tmp_path / "evil-reqs.txt")})
    monkeypatch.setattr(update, "_out", lambda root, *a: "a" * 40)  # HEAD back at prev
    monkeypatch.setattr(update, "_venv_py", lambda root: "/good/python")
    monkeypatch.setattr(update, "_rollback", lambda root, prev, py, freeze: seen.update(py=py, freeze=freeze) or [])
    monkeypatch.setattr(update, "_journal_drop", lambda root, freeze="": None)
    rec = update._recover_locked(tmp_path)
    assert rec["result"] == "restored" and seen == {"py": "/good/python", "freeze": ""}


def test_default_path_dirs_are_checked_too(tmp_path):
    """A well-known dir another user can write is dropped; a
    Homebrew-style user:admin 0775 prefix is kept."""
    from neptune_memory.control import daemon

    world = tmp_path / "world"
    world.mkdir()
    world.chmod(0o777)
    assert daemon.default_dir_is_safe(str(world)) is False
    mine = tmp_path / "mine"
    mine.mkdir()
    mine.chmod(0o755)
    assert daemon.default_dir_is_safe(str(mine)) is True
    assert daemon.default_dir_is_safe(str(tmp_path / "absent")) is True


def test_launchers_installed_but_off_path_are_one_row(cc_env, monkeypatch):
    """Correct links in ~/.local/bin with that dir off PATH give the one
    PATH warning, not a 'not on PATH' row per launcher plus an install gap."""
    from _control_env import REPO

    lb = paths.local_bin()
    lb.mkdir(parents=True, exist_ok=True)
    # Every launcher the tree ships (doctor.launchers), as bin/install-launchers
    # links them, not only the required LAUNCHERS: doctor checks them all.
    for name in doctor.launchers(REPO):
        (lb / name).symlink_to(REPO / "bin" / name)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    rows = {r["name"]: r for r in doctor._install_rows(doctor.default_opts(offline=True))}
    assert not any(n.startswith("launcher ") for n in rows), sorted(rows)
    assert rows["~/.local/bin on PATH"]["status"] == "warn"
    assert rows["install gap"]["status"] == "ok"


# ------------------------- paused rows defer layering
def test_paused_doctor_rows_do_not_offer_the_refused_sync(unusual):
    """With auto-bind paused for this checkout, the auto-bind row must not
    claim it works, and a found harness must not offer `harness sync` (or a
    doctor --fix that runs it): both are refused here."""
    rows = {r["name"]: r for r in autobind.doctor_rows()}
    assert rows["auto-bind"]["status"] != "ok" and "paused" in rows["auto-bind"]["detail"]
    kiro = rows["kiro-cli binding"]
    assert kiro.get("fix") != "autobind" and "harness sync" not in (kiro.get("remedy") or "")
    assert "neptune-memory setup" in kiro["remedy"]


def test_accepted_checkout_rows_still_offer_sync(unusual):
    checkout.accept_checkout()
    rows = {r["name"]: r for r in autobind.doctor_rows()}
    assert rows["auto-bind"]["status"] == "ok" and "auto-bind checkout" not in rows
    assert rows["kiro-cli binding"].get("fix") == "autobind"


def test_harness_commands_need_no_setup_module():
    """The acceptance helpers live in a core module, so harness.py and
    autobind.py work in a stack where setup lands later."""
    import ast
    from _control_env import REPO

    for mod in ("harness.py", "autobind.py", "checkout.py"):
        tree = ast.parse((REPO / "neptune_memory" / "control" / mod).read_text())
        froms = [n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
        names = {a.name for n in froms for a in n.names}
        modules = {n.module or "" for n in froms}  # `from .setup_cmd import x` too
        assert "setup_cmd" not in names and not any(m.endswith("setup_cmd") for m in modules), mod


# ------------- standing consent needs a terminal
def test_install_without_a_terminal_binds_but_records_no_acceptance(unusual, capsys):
    rc = harness._run(argparse.Namespace(name="kiro-cli", yes=True, dry_run=False), "install", "installed")
    out = capsys.readouterr().out
    assert rc == 0 and unusual == ["install"] and "not recorded as accepted (no terminal)" in out
    assert checkout.checkout_accepted()[0] is False
    assert autobind.sync()["skipped"]  # automation still refuses this checkout


def test_install_says_acceptance_was_not_recorded_when_the_check_breaks(unusual, capsys, monkeypatch):
    """A broken acceptance check was swallowed silently; the install bound,
    acceptance was not recorded, and the daemon later refused with no visible
    cause."""
    def boom(*a, **k):
        raise RuntimeError("index is locked")

    monkeypatch.setattr(checkout, "checkout_accepted", boom)
    monkeypatch.setattr(checkout, "accept_checkout", lambda *a, **k: pytest.fail("nothing to record"))
    rc = harness._run(argparse.Namespace(name="kiro-cli", yes=True, dry_run=False), "install", "installed")
    out = capsys.readouterr().out
    assert rc == 0 and unusual == ["install"]
    assert "could not check whether this checkout was accepted (RuntimeError: index is locked)" in out
    assert "acceptance was not recorded" in out


def test_setup_yes_without_a_terminal_is_for_this_run_only(unusual, capsys):
    args = argparse.Namespace(yes=True, no_daemon=False)
    assert setup_cmd.code_source_ok(args) is True and args.code_source_unrecorded is True
    assert checkout.checkout_accepted()[0] is False
    setup_cmd.step_daemon(args)
    assert "not recorded as accepted" in capsys.readouterr().out


def test_setup_pass_is_consented_only_at_a_terminal(cc_env, monkeypatch):
    # cc_env opts out of auto-bind; setup honours that now.
    monkeypatch.delenv(autobind.ENV_OFF, raising=False)
    from neptune_memory.control import output

    seen = []
    monkeypatch.setattr(autobind, "plan", lambda data=None: [
        {"name": "kiro-cli", "action": "install", "reason": "found", "detected": True, "optout": False}])
    monkeypatch.setattr(autobind, "sync", lambda **kw: seen.append(kw.get("consented")) or {"results": []})
    args = argparse.Namespace(yes=True, no_harness=False, harness=None, all_harnesses=False, harness_graph="",
                              no_auto_bind=False, skip_harness=[])
    setup_cmd.step_harnesses(args, "loc")
    monkeypatch.setattr(output, "attended", lambda: True)
    setup_cmd.step_harnesses(args, "loc")
    assert seen == [False, True]


# ------------- what sync and doctor show
@pytest.fixture
def usual_sync(cc_env, monkeypatch):
    """A usual checkout, auto-bind on, one found kiro-cli whose run skips a file."""
    from neptune_memory.control import adapters

    monkeypatch.delenv(autobind.ENV_OFF, raising=False)
    skip = {"file": "/h/.kiro/agents/dot.json", "reason": "a symlinked config (→ /d/dot.json) not confirmed yet"}
    changes = [{"action": "create", "file": "/h/.kiro/agents/neptune-memory.json"},
               {"action": "set", "file": "/h/.kiro/settings/cli.json", "detail": "memory.mode = disabled"}]

    class Adapter:
        def plan(self, opts):
            return {"changes": changes, "skipped": [skip]}

        def install(self, opts):
            return {"ok": True, "changes": changes, "warnings": ["a warning"], "skipped": [skip]}

        refresh = install

    monkeypatch.setattr(adapters, "get", lambda n: Adapter())
    monkeypatch.setattr(autobind, "plan", lambda data=None: [{"name": "kiro-cli", "action": "install"}])
    return skip


def test_sync_dry_run_shows_the_skips_the_real_run_prints(usual_sync, capsys):
    (res,) = autobind.sync(dry_run=True)["results"]
    assert res["skipped"] == [usual_sync]
    autobind.cmd_sync(argparse.Namespace(dry_run=True, json=False))
    assert "skip /h/.kiro/agents/dot.json" in capsys.readouterr().out


def test_sync_prints_the_kiro_side_effects_like_setup(usual_sync, capsys):
    autobind.cmd_sync(argparse.Namespace(dry_run=False, json=False))
    out = capsys.readouterr().out
    assert "created agent neptune-memory" in out and "memory: disabled globally" in out and "a warning" in out


def test_doctor_warns_about_a_file_the_last_sync_skipped(kiro_env, monkeypatch):
    agents, dot = kiro_env
    link = str(agents / "dot.json")
    monkeypatch.setattr(autobind, "last_sync", lambda: {"at": "2026-10-19T10:00:00Z", "results": [
        {"name": "kiro-cli", "ok": True, "skipped": [{"file": link, "reason": "not confirmed yet"}]}]})
    rows = {r["name"]: r for r in autobind.doctor_rows()}
    row = rows["kiro-cli auto-bind"]
    assert row["status"] == "warn" and "dot.json" in row["detail"] and "harness install kiro-cli" in row["remedy"]
    # Confirmed since (an install at a terminal recorded it): no stale warning.
    registry.record_harness("kiro-cli", {"targets": {"user": {"symlinks": {link: str(dot.resolve())}}}})
    assert "kiro-cli auto-bind" not in {r["name"] for r in autobind.doctor_rows()}


# ------------------------------------------------- N-1 N-3..N-5
def test_another_checkouts_link_off_path_gets_the_repoint_row(cc_env, monkeypatch, tmp_path):
    from _control_env import REPO

    lb = paths.local_bin()
    lb.mkdir(parents=True, exist_ok=True)
    other = tmp_path / "other-checkout" / "bin"
    other.mkdir(parents=True)
    for name in doctor.launchers(REPO):  # every launcher the tree ships
        if name == "neptune-memory-mcp":
            (other / name).write_text("#!/bin/sh\n")
            (lb / name).symlink_to(other / name)
        else:
            (lb / name).symlink_to(REPO / "bin" / name)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    rows = {r["name"]: r for r in doctor._install_rows(doctor.default_opts(offline=True))}
    row = rows["launcher neptune-memory-mcp"]
    assert "not this checkout" in row["detail"] and "--repoint" in row["remedy"] and not row.get("fix")
    assert rows["install gap"]["status"] == "ok"  # doctor --fix cannot move it: not a gap it offers to close


def test_missing_launcher_remedy_keeps_other_checkouts_links(cc_env):
    assert "--keep-foreign" in doctor._launcher_remedy("neptune-memory-mcp", paths.checkout_root())


def test_daemon_runs_no_supervisor_for_the_local_graph(cc_env, monkeypatch):
    calls = []

    class Services:
        def ensure_supervisor(self, alias):
            calls.append(alias)
            return {"ok": True}

    monkeypatch.setattr(daemon, "_import_services", lambda: Services())
    out = daemon.job_supervisors({"graphs": {"loc": {"graph_id": "local"}}, "services": {}})
    assert calls == [] and "local test graph" in out


def test_daemon_unit_line_is_indented_under_setup(cc_env, capsys):
    daemon.install(argparse.Namespace(yes=True, json=False, indent="  "))
    assert capsys.readouterr().out.startswith("  daemon unit ")


# -------------------------------------------
def test_journal_drop_removes_only_a_freeze_we_wrote(cc_env, tmp_path, monkeypatch):
    d = paths.state_dir() / "update"
    d.mkdir(parents=True, exist_ok=True)
    ours = d / "pip-freeze-20261019T000000Z-1.txt"
    ours.write_text("boto3==1\n")
    theirs = tmp_path / "pip-freeze-x.txt"
    theirs.write_text("x\n")
    monkeypatch.setattr(update, "journal_path", lambda root: tmp_path / "no-journal.json")
    update._journal_drop(tmp_path, str(theirs))
    assert theirs.exists()
    update._journal_drop(tmp_path, str(ours))
    assert not ours.exists()


def _stale_ours(path):
    """A config that holds our server with a launcher from another (old) checkout."""
    doc = json.loads(path.read_text())
    doc["mcpServers"] = {"neptune-memory": {"command": "/old/checkout/bin/neptune-memory",
                                            "args": ["mcp", "serve", "--harness", "kiro-cli"]}}
    path.write_text(json.dumps(doc, indent=2) + "\n")
    return path.read_text()


def test_doctor_fix_repoint_without_a_terminal_skips_an_unconfirmed_symlink(kiro_env):
    from neptune_memory.control import doctor

    agents, dot = kiro_env
    kiro_cli.ADAPTER.install(base.make_opts(yes=True))
    before = _stale_ours(dot)
    res = doctor.apply_fix({"id": "repoint:kiro-cli", "harness": "kiro-cli"})
    assert dot.read_text() == before, res


# ------------- NEW-1 run-only bind NEW-2 stale doctor row
def test_setup_yes_without_a_terminal_really_binds_for_this_run(unusual, monkeypatch, capsys):
    monkeypatch.setattr(autobind, "plan", lambda data=None: [
        {"name": "kiro-cli", "action": "install", "reason": "found", "detected": True, "optout": False}])
    args = argparse.Namespace(yes=True, no_harness=False, harness=None, all_harnesses=False, harness_graph="",
                              no_auto_bind=False, skip_harness=[])
    assert setup_cmd.step_harnesses(args, "loc") == ["kiro-cli"] and unusual == ["install"]
    assert checkout.checkout_accepted()[0] is False and args.code_source_unrecorded is True
    assert autobind.sync()["skipped"]  # automation still refuses this checkout afterwards


def test_an_explicit_bind_replaces_the_old_sync_outcome_in_doctor(usual_sync, monkeypatch):
    autobind.sync()  # its run skipped dot.json
    assert "kiro-cli auto-bind" in {r["name"] for r in autobind.doctor_rows()}
    from neptune_memory.control import adapters

    class Confirmed:
        def install(self, opts):
            return {"ok": True, "changes": [], "skipped": [], "written": ["x"]}

    monkeypatch.setattr(adapters, "get", lambda n: Confirmed())
    assert harness._run(argparse.Namespace(name="kiro-cli", yes=True, dry_run=False), "install", "installed") == 0
    assert "kiro-cli auto-bind" not in {r["name"] for r in autobind.doctor_rows()}
    (res,) = [r for r in autobind.last_sync()["results"] if r["name"] == "kiro-cli"]
    assert res["action"] == "harness install" and res["skipped"] == []


# ------------- say what happened without a terminal
def test_setup_without_a_terminal_says_it_could_not_ask(unusual, capsys):
    args = argparse.Namespace(yes=False)
    assert setup_cmd.code_source_ok(args) is False
    out = capsys.readouterr().out
    assert "no terminal to confirm this checkout" in out and "bind for this run only" in out


def test_a_deleted_launcher_is_called_missing(cc_env, monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    rows = {r["name"]: r for r in doctor._install_rows(doctor.default_opts(offline=True))}
    assert "missing" in rows["launcher neptune-memory-mcp"]["detail"]


# ======================================= hardening
def _setup_ns(**over):
    base_ = dict(graph_id="local", alias="loc", region="", profile="", account="", role="", provider="",
                 replace=False, no_verify=True, no_bootstrap=True, harness=None, all_harnesses=False,
                 skip_harness=None, no_auto_bind=False, no_harness=True, harness_graph="", bind_cwd="",
                 daemon=False, no_daemon=True, yes=True)
    base_.update(over)
    return argparse.Namespace(**base_)


def test_setup_without_git_warns_and_carries_on(cc_env, monkeypatch, capsys):
    """A host without git (a minimal container image): setup refused outright,
    though only `update` runs git."""
    monkeypatch.setattr(setup_cmd, "step_install", lambda root, **k: True)
    monkeypatch.setattr(setup_cmd, "step_launchers", lambda root, **k: None)
    monkeypatch.setattr(doctor, "collect", lambda opts: [])
    real_which = setup_cmd.shutil.which
    monkeypatch.setattr(setup_cmd.shutil, "which",
                        lambda name, *a, **k: None if name == "git" else real_which(name, *a, **k))
    assert setup_cmd.cmd_setup(_setup_ns()) == 0
    out = capsys.readouterr().out
    assert "git is not installed — everything but `neptune-memory update` works" in out
    assert "2/6 graph" in out and registry.load()["current_graph"] == "loc"


def _one_fix(monkeypatch):
    applied = []
    monkeypatch.setattr(doctor, "collect", lambda opts: [output.check("x", output.WARN, "d", "", "s")])
    monkeypatch.setattr(doctor, "plan_fixes", lambda rows: [{"id": "x", "title": "fix x"}])
    monkeypatch.setattr(doctor, "apply_fix",
                        lambda f: applied.append(f["id"]) or {"id": f["id"], "ok": True, "detail": ""})
    monkeypatch.setattr(doctor, "_tty", lambda: True)
    return applied


@pytest.mark.parametrize("answer, want", [("y\n", ["x"]), ("n\n", []), ("", [])])
def test_doctor_fix_json_asks_on_stderr(cc_env, monkeypatch, capsys, answer, want):
    """Under --json --fix without --yes the prompt went
    to stdout, into the JSON (and EOF raised)."""
    import io

    applied = _one_fix(monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO(answer))
    assert doctor.cmd_doctor(doctor.default_opts(json=True, fix=True)) == 0
    got = capsys.readouterr()
    doc = json.loads(got.out)  # stdout is one JSON document
    assert applied == want and [f["ok"] for f in doc["fixes"]] == [bool(want)]
    assert "apply: fix x? [y/N]" in got.err


def test_update_apply_json_confirms_on_stderr(cc_env, monkeypatch, capsys):
    """Same defect in `update apply --json` at a terminal: the preview and the
    prompt went to stdout with the JSON, and a declined prompt printed none."""
    import io

    pre = {"result": "available", "detail": "1 commit behind", "branch": "main", "channel": "main",
           "ahead": 0, "behind": 1, "head": "a" * 7, "remote": "b" * 7}
    monkeypatch.setattr(update, "evaluate", lambda root, **kw: pre)
    monkeypatch.setattr(update, "_commit_log", lambda root, a, b: ["bbbbbbb upstream change"])
    monkeypatch.setattr(update, "apply", lambda root, opts: {"result": "applied", "detail": "ok", "warnings": []})
    ns = argparse.Namespace(yes=False, json=True, channel="", force_kirocrew=False, force_busy=False)
    for answer, rc, result in (("n\n", 2, "declined"), ("y\n", 0, "applied")):  # declined = refusal
        monkeypatch.setattr(sys, "stdin", io.StringIO(answer))
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
        monkeypatch.setattr(sys.stderr, "isatty", lambda: True)  # a terminal: the question is asked on stderr
        assert update.cmd_apply(ns) == rc
        got = capsys.readouterr()
        assert json.loads(got.out)["update"]["result"] == result
        assert "Apply this update? [y/N]" in got.err and "bbbbbbb upstream change" in got.err


def test_a_failed_reexec_exits_nonzero_without_a_traceback(cc_env, monkeypatch, capsys):
    """An exec failure after the lock was released
    escaped as a traceback. It is logged, the pid file is gone, and the exit
    status is a failure, so launchd/systemd restart the daemon."""
    def broken_exec(path, argv, env):
        raise OSError(8, "Exec format error")

    monkeypatch.setattr(daemon.os, "execve", broken_exec)
    state = daemon._State()
    state.reexec = True
    assert daemon._run_locked(state, once=False, managed=True) == 1
    assert "re-exec failed: [Errno 8] Exec format error" in capsys.readouterr().err
    assert daemon.read_pidfile() == {}
    fd = daemon._open_lock()  # released: another daemon can take it
    try:
        assert daemon._try_lock(fd)
    finally:
        os.close(fd)


def test_a_reused_worker_pid_does_not_defer_an_update(cc_env):
    """Live_workers ignored the start time in the pid
    file, so any process that got a dead worker's pid counted as busy."""
    from neptune_memory import dispatch

    pids = paths.dispatch_base() / "localhost_8182" / "pids"
    pids.mkdir(parents=True)
    me = os.getpid()
    started = dispatch._read_starttime(me)
    if not started:
        pytest.skip("this host cannot read a process start time")
    pid_file = pids / f"VGFzaw.{me}"
    pid_file.write_text(str(started + 1))  # recorded for the process that had this pid before
    assert update.live_workers() == []
    pid_file.write_text(str(started))
    assert update.live_workers() == [{"pid": me, "partition": "localhost_8182"}]
    pid_file.write_text("0")  # start time unknown at launch: existence decides, as in dispatch
    assert update.live_workers() == [{"pid": me, "partition": "localhost_8182"}]


# =======================================================
def _in_thread(fn, timeout=5.0):
    import threading

    box = {}
    t = threading.Thread(target=lambda: box.setdefault("r", fn()), daemon=True)
    t.start()
    t.join(timeout)
    return not t.is_alive(), box.get("r")


def test_live_workers_does_not_block_on_a_fifo_pid_file(cc_env):
    """MINOR-6: live_workers now reads each pid file; a FIFO named like one
    (`<task>.<live pid>`) hung `update` and the daemon's update job."""
    pids = paths.dispatch_base() / "localhost_8182" / "pids"
    pids.mkdir(parents=True)
    fifo = pids / f"VGFzaw.{os.getpid()}"
    os.mkfifo(fifo)
    try:
        done, found = _in_thread(update.live_workers)
        assert done, "live_workers blocked on a FIFO pid file"
        assert found == []
    finally:
        try:
            os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass


def test_live_workers_does_not_follow_a_symlinked_pid_file(cc_env, tmp_path):
    from neptune_memory import dispatch

    started = dispatch._read_starttime(os.getpid())
    if not started:
        pytest.skip("this host cannot read a process start time")
    pids = paths.dispatch_base() / "localhost_8182" / "pids"
    pids.mkdir(parents=True)
    target = tmp_path / "starttime"
    target.write_text(str(started))
    (pids / f"VGFzaw.{os.getpid()}").symlink_to(target)
    assert update.live_workers() == []


def _apply_ns():
    return argparse.Namespace(yes=False, json=True, channel="", force_kirocrew=False, force_busy=False)


def _available(monkeypatch):
    pre = {"result": "available", "detail": "1 commit behind", "branch": "main", "channel": "main",
           "ahead": 0, "behind": 1, "head": "a" * 7, "remote": "b" * 7}
    monkeypatch.setattr(update, "evaluate", lambda root, **kw: pre)
    monkeypatch.setattr(update, "_commit_log", lambda root, a, b: [])
    monkeypatch.setattr(update, "apply", lambda root, opts: {"result": "applied", "detail": "ok", "warnings": [],
                                                             "consent": opts["record_consent"]})


def test_update_apply_json_asks_when_only_stdout_is_piped(cc_env, monkeypatch, capsys):
    """MINOR-8: `update apply --json | jq` at a terminal could never confirm:
    the gate wanted stdout to be a terminal, though the question is on
    stderr. Standing consent still needs stdin and stdout."""
    import io

    _available(monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    assert update.cmd_apply(_apply_ns()) == 0
    got = capsys.readouterr()
    doc = json.loads(got.out)
    assert doc["update"]["result"] == "applied" and doc["update"]["consent"] is False
    assert "Apply this update? [y/N]" in got.err


def test_update_apply_json_refusal_is_json_too(cc_env, monkeypatch, capsys):
    import io

    _available(monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert update.cmd_apply(_apply_ns()) == 2
    got = capsys.readouterr()
    assert json.loads(got.out)["update"]["result"] == "refused" and "--yes" in got.err


@pytest.mark.parametrize("managed", [True, False])
def test_reexec_failure_names_the_restart_only_when_managed(cc_env, monkeypatch, capsys, managed):
    def broken_exec(path, argv, env):
        raise OSError(8, "Exec format error")

    monkeypatch.setattr(daemon.os, "execve", broken_exec)
    state = daemon._State()
    state.reexec = True
    assert daemon._run_locked(state, once=False, managed=managed) == 1
    err = capsys.readouterr().err
    assert "re-exec failed" in err
    assert ("service manager restarts" in err) is managed


# =====================================
def test_daemon_logs_never_read_through_a_planted_link(cc_env, tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("not a log line\n")
    p = daemon.log_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.symlink_to(victim)
    assert daemon._tail(p, 10) == []
    p.unlink()
    p.write_text("real line\n")
    assert daemon._tail(p, 10) == ["real line"]


def test_daemon_logs_do_not_block_on_a_fifo(cc_env):
    import threading

    p = daemon.log_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(p)
    box = {}
    t = threading.Thread(target=lambda: box.update(r=daemon._tail(p, 10)), daemon=True)
    t.start()
    t.join(5)
    try:
        assert not t.is_alive(), "daemon logs blocked on a FIFO"
        assert box["r"] == []
    finally:
        try:  # release a reader still blocked in open
            os.close(os.open(p, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass


def test_a_default_path_dir_that_cannot_be_judged_is_dropped(tmp_path):
    """Only a missing well-known dir is harmless; one that exists but cannot
    be stat-ed (ELOOP here, EACCES alike) is not searched, as for
    path_dir_is_safe."""
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    assert daemon.default_dir_is_safe(str(loop)) is False
    assert daemon.default_dir_is_safe(str(tmp_path / "absent")) is True


def test_a_stop_during_one_job_runs_no_further_job(cc_env, monkeypatch):
    state = daemon._State()
    ran = []

    def first(data, st=None):
        ran.append("supervisors")
        state.stop = True  # SIGTERM lands while this job runs
        return "ok"

    monkeypatch.setattr(daemon, "job_supervisors", first)
    monkeypatch.setattr(daemon, "job_autobind", lambda: ran.append("autobind") or "ok")
    monkeypatch.setattr(daemon, "job_telemetry", lambda data, st=None: ran.append("telemetry") or "ok")
    monkeypatch.setattr(daemon, "job_update_check", lambda data, st: ran.append("update-check") or "ok")
    jobs: dict = {}
    daemon._run_due({"graphs": {}}, state, jobs, 0.0, force_all=True)
    assert ran == ["supervisors"] and list(jobs) == ["supervisors"]


def _other_jobs_recorded(monkeypatch, ran, keep):
    """Fake every daemon job except *keep*, recording which ran (old and new signatures)."""
    fakes = {"job_supervisors": lambda data, st=None: ran.append("supervisors") or "ok",
             "job_autobind": lambda: ran.append("autobind") or "ok",
             "job_telemetry": lambda data, st=None: ran.append("telemetry") or "ok",
             "job_update_check": lambda data, st: ran.append("update-check") or "ok"}
    for name, fake in fakes.items():
        if name != keep:
            monkeypatch.setattr(daemon, name, fake)


def test_a_stop_during_the_supervisor_job_ensures_no_further_graph(cc_env, monkeypatch):
    """Through the real tick: SIGTERM during the first graph's supervisor
    start ensures no other graph and runs no further job."""
    state = daemon._State()
    seen, ran = [], []

    def ensure(alias):
        seen.append(alias)
        state.stop = True
        return {"ok": True}

    monkeypatch.setattr(daemon, "_import_services",
                        lambda: SimpleNamespace(ensure_supervisor=ensure, legacy_keepalives=lambda: {}))
    _other_jobs_recorded(monkeypatch, ran, keep="job_supervisors")
    data = {"graphs": {"alpha": {"graph_id": "g-alpha"}, "beta": {"graph_id": "g-beta"}}, "services": {}}
    jobs: dict = {}
    daemon._run_due(data, state, jobs, 0.0, force_all=True)
    assert seen == ["alpha"] and ran == []
    assert "daemon stopping" in jobs["supervisors"]["last_result"]


def test_a_stop_during_the_telemetry_job_starts_no_further_upload(cc_env, monkeypatch):
    """Through the real tick: SIGTERM during one graph's upload starts no
    other upload."""
    state = daemon._State()
    runs, ran = [], []

    def fake_run(argv, **kw):
        runs.append(kw["env"]["NEPTUNE_GRAPH_ID"])
        state.stop = True
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(daemon.subprocess, "run", fake_run)
    monkeypatch.setattr(daemon, "_legacy", lambda svc, kind: [])
    _other_jobs_recorded(monkeypatch, ran, keep="job_telemetry")
    data = {"settings": {"telemetry": {"upload": True}},
            "graphs": {"alpha": {"graph_id": "g-alpha"}, "beta": {"graph_id": "g-beta"}}}
    jobs: dict = {}
    daemon._run_due(data, state, jobs, 0.0, force_all=True)
    assert runs == ["g-alpha"], runs
    assert "rest:stopping" in jobs["telemetry"]["last_result"]


def test_update_gate_sees_a_server_started_by_the_launch_contract(cc_env, tmp_path, monkeypatch):
    """`bin/neptune-memory mcp serve` execs <root>/bin/mcp-server, so the
    quiesce gate's needle matches a running server; a server still in its launcher counts too; a hook does not."""
    from neptune_memory.control import launch

    root = tmp_path / "checkout"
    (root / "bin").mkdir(parents=True)
    (root / "bin" / "mcp-server").write_text("")
    py = root / ".venv" / "bin" / "python3"
    py.parent.mkdir(parents=True)
    py.write_text("#!/bin/sh\n")
    py.chmod(0o755)
    registry.add_graph("local", {"graph_id": "local", "endpoint_url": "http://localhost:9",
                                 "episode_storage": "local"})
    monkeypatch.setattr(launch.paths, "checkout_root", lambda: root)
    monkeypatch.setattr(launch.paths, "venv_python", lambda r: py)
    seen = {}

    def fake_execve(path, argv, env):
        seen["argv"] = argv
        raise OSError("stop here")

    monkeypatch.setattr(launch.os, "execve", fake_execve)
    monkeypatch.chdir(tmp_path)  # mcp serve writes the run dir's USI session file
    launch.mcp_serve(harness="kiro-cli")
    procs = [(101, " ".join(seen["argv"])),
             (102, f"/bin/bash {root}/bin/neptune-memory mcp serve --harness claude-code"),
             (103, f"{py} -I {root}/bin/nm-control mcp serve --harness kiro-cli"),
             (104, f"/bin/bash {root}/bin/neptune-memory hook userPromptSubmit --harness kiro-cli"),
             (105, "/other/checkout/bin/mcp-server")]
    monkeypatch.setattr(update, "_ps_processes", lambda: procs)
    assert [m["pid"] for m in update.live_mcp_servers(root)] == [101, 102, 103]


def test_update_sees_mcp_servers_through_proc_without_ps(monkeypatch, tmp_path):
    """Slim Linux images have no ps: the live-server
    gate reads /proc, so an update never runs under live MCP servers there.
    Kernel threads (empty cmdline) and non-pid entries are skipped."""
    from neptune_memory.control import update

    root = tmp_path / "proc"
    for pid, cmd in (("123", b"/v/bin/python3\0-I\0-u\0/ck/bin/mcp-server\0"), ("456", b""),
                     ("789", None), ("self", b"x\0")):
        (root / pid).mkdir(parents=True)
        if cmd is not None:
            (root / pid / "cmdline").write_bytes(cmd)
    monkeypatch.setattr(update, "_PROC", str(root), raising=False)
    assert update._ps_processes() == [(123, "/v/bin/python3 -I -u /ck/bin/mcp-server")]
    assert [m["pid"] for m in update.live_mcp_servers(Path("/ck"))] == [123]


def test_an_unreadable_process_list_counts_as_busy(monkeypatch, tmp_path):
    """When processes cannot be
    listed (no /proc listing, ps missing or failing), the update gate does not
    read that as "no MCP servers": it is busy, so the checkout is never swapped
    blind under live servers."""
    from neptune_memory.control import update

    monkeypatch.setattr(update, "_PROC", str(tmp_path / "no-proc"), raising=False)  # the ps branch
    monkeypatch.setattr(update.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a[0], 1, "", "ps: denied"))
    assert not update._ps_processes()  # failing ps is not an empty process table
    assert update.live_mcp_servers(Path("/ck")), "unknown must count as a live server"

    def no_ps(*a, **k):
        raise FileNotFoundError("ps")

    monkeypatch.setattr(update.subprocess, "run", no_ps)
    assert update.live_mcp_servers(Path("/ck"))


def test_uninstall_reports_a_partly_unbound_harness(cc_env, monkeypatch, capsys):
    """`neptune-memory uninstall` never shows a check mark for a harness whose
    reversal stopped part-way (its adapter said ok: False)."""
    class Partial:
        def uninstall(self, opts):
            return {"ok": False, "changes": [{"file": "/x/settings.json", "action": "revert"}],
                    "skipped": [{"file": "/x/.claude.json", "reason": "mcp entry now owned by foreign"}]}

    monkeypatch.setattr(adapters, "get", lambda n: Partial())
    registry.record_harness("claude-code", {"effects": ["x"]})
    args = argparse.Namespace(all=False, harness=["claude-code"], keep_daemon=False, purge_registry=False,
                              yes=True)
    assert uninstall.cmd_uninstall(args) == 1
    out = capsys.readouterr().out
    assert "removed 1 effect(s); the rest stays recorded" in out
    assert "skip /x/.claude.json — mcp entry now owned by foreign" in out


def test_uninstall_keeps_the_registry_while_a_harness_stays_bound(cc_env, monkeypatch, capsys):
    """--purge-registry cleared every graph and binding even
    after a harness failed to unbind, leaving it bound with no graph: the
    state the --purge-registry guards refuse up front. The registry is now
    kept, and uninstall says why."""
    class Partial:
        def uninstall(self, opts):
            return {"ok": False, "changes": [],
                    "skipped": [{"file": "/x/.claude.json", "reason": "mcp entry now owned by foreign"}]}

    monkeypatch.setattr(adapters, "get", lambda n: Partial())
    registry.add_graph("loc", {"graph_id": "local"}, make_current=True)
    registry.record_harness("claude-code", {"effects": ["x"]})
    args = argparse.Namespace(all=False, harness=["claude-code"], keep_daemon=False, purge_registry=True,
                              yes=True)
    assert uninstall.cmd_uninstall(args) == 1
    out = capsys.readouterr().out
    assert "registry kept: claude-code still bound" in out and "registry cleared" not in out
    data = registry.load()
    assert data["graphs"] and data["current_graph"] == "loc"


def test_uninstall_names_why_a_harness_could_not_start_unbinding(cc_env, monkeypatch, capsys):
    """An adapter that refuses outright (e.g. kirocrew: not installed by the
    control center) is reported with its own error, not "the rest stays
    recorded" with no reason."""
    class Refuses:
        def uninstall(self, opts):
            return {"ok": False, "error": "not installed by the control center — pass --takeover",
                    "changes": [], "skipped": [], "warnings": []}

    monkeypatch.setattr(adapters, "get", lambda n: Refuses())
    registry.record_harness("kirocrew", {"effects": ["x"]})
    args = argparse.Namespace(all=False, harness=["kirocrew"], keep_daemon=False, purge_registry=False,
                              yes=True)
    assert uninstall.cmd_uninstall(args) == 1
    out = capsys.readouterr().out
    assert "kirocrew: removed 0 effect(s) — not installed by the control center — pass --takeover" in out
    assert "the rest stays recorded" not in out


# =============================================
def _returns_promptly(fn, seconds=5):
    """Run *fn* in a thread; True if it returned within *seconds*."""
    import threading

    t = threading.Thread(target=fn, daemon=True)
    t.start()
    t.join(seconds)
    return not t.is_alive()


def test_daemon_log_never_hangs_on_a_planted_fifo(cc_env):
    """A FIFO at daemon.log must not hang the daemon's logger."""
    p = daemon.log_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(p)
    try:
        assert _returns_promptly(lambda: daemon._log("probe")), "daemon._log blocked on a FIFO"
    finally:
        try:  # release a writer still blocked in open
            os.close(os.open(p, os.O_RDONLY | os.O_NONBLOCK))
        except OSError:
            pass


def test_a_stop_while_an_update_is_applied_is_not_undone_by_a_reexec(cc_env, monkeypatch):
    """SIGTERM while the update job applies an update (which
    asks for a re-exec): the daemon stops, it does not come back on new code."""
    reexecs = []

    def tick(data, state, jobs, now, force_all=False):
        state.reexec = True  # the apply succeeded ...
        state.stop = True    # ... and SIGTERM landed meanwhile

    monkeypatch.setattr(daemon, "_run_due", tick)
    monkeypatch.setattr(daemon, "_reexec", lambda: reexecs.append(1))
    assert daemon.run(once=False) == 0
    assert reexecs == []


def test_ps_fallback_asks_for_untruncated_args(monkeypatch, tmp_path):
    """BSD/macOS ps cuts the args column to the terminal width
    without -ww, so a long <root>/bin/mcp-server path stopped matching and a
    live server read as absent. The fallback asks for unlimited width."""
    from neptune_memory.control import update

    seen = []

    def fake_run(argv, **kw):
        seen.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "  7 /long/ck/bin/mcp-server\n", "")

    monkeypatch.setattr(update, "_PROC", str(tmp_path / "no-proc"), raising=False)  # the ps branch
    monkeypatch.setattr(update.subprocess, "run", fake_run)
    assert update._ps_processes() == [(7, "/long/ck/bin/mcp-server")]
    assert seen and seen[0][0] == "ps" and "-ww" in seen[0], seen


# ------------- --no-harness still checks the checkout
@pytest.mark.parametrize("yes", [True, False])
def test_setup_no_harness_installs_no_daemon_from_an_unaccepted_checkout(unusual, monkeypatch, capsys, yes):
    """``setup --no-harness`` skipped ``code_source_ok`` (it ran only inside the
    harness step), so ``step_daemon`` installed a daemon unit running an
    unaccepted checkout's code (a linked worktree on a feature branch)."""
    from neptune_memory.control import daemon, doctor

    monkeypatch.setattr(setup_cmd, "step_install", lambda root, **k: True)
    monkeypatch.setattr(setup_cmd, "step_launchers", lambda root, **k: None)
    monkeypatch.setattr(doctor, "collect", lambda opts: [{"name": "x", "status": "ok", "ok": True}])
    installed = []
    monkeypatch.setattr(daemon, "install", lambda a: installed.append(1) or 0)
    args = argparse.Namespace(
        graph_id="local", alias="loc", region="", profile="", account="", role="", provider="",
        replace=False, no_verify=True, no_bootstrap=True, harness=None, all_harnesses=False,
        skip_harness=None, no_auto_bind=False, no_harness=True, harness_graph="",
        bind_cwd="", daemon=False, no_daemon=False, yes=yes)
    setup_cmd.cmd_setup(args)
    out = capsys.readouterr().out
    assert installed == [], out
    assert "linked git worktree" in out
    if yes:  # --yes without a terminal: this run only, recorded nowhere
        assert "not recorded as accepted" in out
    else:
        assert "did not accept this checkout" in out
    assert checkout.checkout_accepted()[0] is False


# A declined confirmation exits 2 (update and uninstall).

def _r17_tty(monkeypatch, answer):
    import io

    monkeypatch.setattr(sys, "stdin", io.StringIO(answer))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)


def test_r17_declined_update_apply_exits_2(cc_env, monkeypatch, capsys):
    import argparse

    from neptune_memory.control import update

    pre = {"result": "available", "detail": "1 commit behind", "branch": "main", "channel": "main",
           "ahead": 0, "behind": 1, "head": "a" * 7, "remote": "b" * 7}
    monkeypatch.setattr(update, "evaluate", lambda root, **kw: pre)
    monkeypatch.setattr(update, "_commit_log", lambda root, a, b: [])
    monkeypatch.setattr(update, "apply", lambda root, opts: pytest.fail("applied after N"))
    _r17_tty(monkeypatch, "n\n")
    ns = argparse.Namespace(yes=False, json=False, channel="", force_kirocrew=False, force_busy=False)
    assert update.cmd_apply(ns) == update.EX_USAGE


def test_r17_declined_update_trust_origin_exits_2(cc_env, tmp_path, monkeypatch, capsys):
    import argparse

    from neptune_memory.control import update

    monkeypatch.setattr(update, "_root_or_error", lambda: tmp_path)
    monkeypatch.setattr(update, "trust_origin", lambda root, confirm=None, interactive=False: {
        "result": "declined", "detail": "not confirmed — nothing changed", "recorded": "a", "origin": "b"})
    _r17_tty(monkeypatch, "")
    assert update.cmd_trust_origin(argparse.Namespace(yes=False, json=False)) == update.EX_USAGE


def test_r17_declined_uninstall_exits_2_and_removes_nothing(cc_env, monkeypatch, capsys):
    import argparse

    from neptune_memory.control import adapters, uninstall

    registry.record_harness("kiro-cli", {"effects": ["x"]})
    monkeypatch.setattr(adapters, "get", lambda n: pytest.fail("uninstalled after N"))
    _r17_tty(monkeypatch, "n\n")
    args = argparse.Namespace(all=False, harness=["kiro-cli"], keep_daemon=False, purge_registry=False, yes=False)
    assert uninstall.cmd_uninstall(args) == 2
    assert registry.harness_record("kiro-cli")


def test_r15_the_updater_strips_the_one_git_location_set(monkeypatch):
    """The updater's git env drops exactly checkout's set."""
    from neptune_memory.control import checkout, update

    for k in checkout.GIT_LOCATION_ENV:
        monkeypatch.setenv(k, "/elsewhere")
    env = update._git_env()
    assert not set(checkout.GIT_LOCATION_ENV) & set(env), env
    assert env["GIT_TERMINAL_PROMPT"] == "0"


# ------------- only this user's processes

def _fake_proc(tmp_path, cmd: bytes) -> Path:
    root = tmp_path / "proc"
    (root / str(os.getpid())).mkdir(parents=True)
    (root / str(os.getpid()) / "cmdline").write_bytes(cmd)
    (root / str(os.getpid()) / "stat").write_text(f"{os.getpid()} (python3) S 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 1\n")
    return root


def test_process_checks_ignore_another_users_processes(monkeypatch, tmp_path):
    """The busy scan listed every user's /proc entries, so another local
    user running `sleep 1e9 <alice's checkout>/bin/mcp-server` deferred
    Alice's updates forever; the pid checks and signals had no uid filter, so
    a stale record could make code running as root signal another user's
    process. Every scan and check keeps to this user's processes."""
    from neptune_memory.control import daemon, services, update

    root = _fake_proc(tmp_path, b"/v/bin/python3\0-I\0-u\0/ck/bin/mcp-server\0daemon run\0")
    for mod in (update, services, daemon):
        monkeypatch.setattr(mod, "_PROC", str(root), raising=False)
    me = os.getpid()
    assert [p for p, _ in update._ps_processes()] == [me]
    assert services._pid_alive(me) and services.process_cmdline(me) and daemon._ps_args(me)
    real_uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: real_uid + 1)  # the same processes, now another user's
    assert update._ps_processes() == []
    assert update.live_mcp_servers(Path("/ck")) == []
    assert not services._pid_alive(me) and services.process_cmdline(me) == "" and daemon._ps_args(me) == ""


def test_the_ps_fallback_lists_only_this_users_processes(monkeypatch, tmp_path):
    """The ps branch (macOS, no /proc): `ps -A` listed every user."""
    from neptune_memory.control import update

    seen = []

    def fake_run(argv, **kw):
        seen.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "  7 /ck/bin/mcp-server\n", "")

    monkeypatch.setattr(update, "_PROC", str(tmp_path / "no-proc"), raising=False)
    monkeypatch.setattr(update.subprocess, "run", fake_run)
    assert update._ps_processes() == [(7, "/ck/bin/mcp-server")]
    assert "-A" not in seen[0] and seen[0][seen[0].index("-U") + 1] == str(os.getuid()), seen


def test_process_cmdline_on_the_ps_branch_is_this_users_only(monkeypatch, tmp_path):
    """The owner check guarded only the /proc
    branch, so on a host without /proc process_cmdline still returned another
    user's command line, which the stop paths match before signalling."""
    from neptune_memory.control import services

    monkeypatch.setattr(services, "_PROC", str(tmp_path / "no-proc"), raising=False)
    monkeypatch.setattr(services, "_ps", lambda pid, field: "0" if field == "uid" else "worker-supervisor x")
    me = os.getpid()
    monkeypatch.setattr(services, "pid_is_ours", lambda pid: False)
    assert services.process_cmdline(me) == ""
    monkeypatch.setattr(services, "pid_is_ours", lambda pid: True)
    assert services.process_cmdline(me) == "worker-supervisor x"
