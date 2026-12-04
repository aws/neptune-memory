# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""What an applied update refreshes beside the harness entries.

* The episode-index daemon (``services.index_restart_for_update``): a
  long-lived process the quiesce gate does not wait for, so after an apply it
  kept the old indexing code beside the new hooks, with no version check
  between client and daemon. It is restarted when it runs this checkout's
  code and the update touched the package.
* The tmux scripts ``bin/tmux/install`` copied into ``~/.neptune-memory/bin``
  (``adapters.tmux`` refresh): the post-update refresh is repoint-only, which
  tmux skipped, so launch-path changes never reached the fleet.

No real systemctl, launchctl or tmux runs: the command seams are recorded.

Run: ``.venv/bin/python -m pytest -q test/test_control_update_refresh.py``
"""
from __future__ import annotations

import plistlib
from pathlib import Path

import pytest

from _control_env import cc_env  # noqa: F401  (pytest fixture)
from neptune_memory.control import services, update

REPO = Path(__file__).resolve().parents[1]


def _ck(tmp_path: Path, name="ck") -> Path:
    root = tmp_path / name
    (root / ".venv" / "bin").mkdir(parents=True)
    (root / ".venv" / "bin" / "python").write_text("")
    return root


@pytest.fixture
def index(cc_env, monkeypatch):
    """A running index, with the unit/process seams recorded."""
    state = {"cmds": [], "running": True, "pid": 4242, "cmdline": "", "stop": [], "start": []}
    monkeypatch.setattr(services, "_socket_healthy", lambda sock, timeout=2.0: state["running"])
    monkeypatch.setattr(services, "index_status", lambda: {
        "running": state["running"], "socket": "s", "pid": state["pid"], "unit": {}, "error": ""})
    monkeypatch.setattr(services, "_run", lambda argv, timeout=15: state["cmds"].append(argv) or (0, ""))
    monkeypatch.setattr(services, "process_cmdline", lambda pid: state["cmdline"])
    monkeypatch.setattr(services, "index_stop", lambda **k: state["stop"].append(1) or {"ok": True, "stopped": True})
    monkeypatch.setattr(services, "index_start", lambda: state["start"].append(1) or {"ok": True, "detail": "x"})
    monkeypatch.setattr(services, "_unit_main_pid", lambda unit: state["pid"])  # the unit serves the socket
    monkeypatch.delenv("NEPTUNE_MEMORY_NO_SYSTEMD", raising=False)
    monkeypatch.delenv("NEPTUNE_MEMORY_NO_LAUNCHD", raising=False)
    return state


def _systemd_unit(python: str) -> Path:
    unit = services._systemd_user_dir() / services.INDEX_UNIT
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(f"[Service]\nExecStart={python} -m neptune_memory.episode_index\nRestart=always\n")
    return unit


def test_a_systemd_index_of_this_checkout_is_restarted(index, tmp_path, monkeypatch):
    monkeypatch.setattr(services.sys, "platform", "linux")
    root = _ck(tmp_path)
    _systemd_unit(str(root / ".venv" / "bin" / "python"))
    res = services.index_restart_for_update(root)
    assert res["ok"] and res["action"] == "restarted", res
    assert index["cmds"] == [["systemctl", "--user", "try-restart", services.INDEX_UNIT]]


def test_a_venv_reached_through_a_link_still_matches(index, tmp_path, monkeypatch):
    monkeypatch.setattr(services.sys, "platform", "linux")
    root = _ck(tmp_path)
    alias = tmp_path / "alias"
    alias.symlink_to(root)
    _systemd_unit(str(alias / ".venv" / "bin" / "python"))
    assert services.index_restart_for_update(root)["action"] == "restarted"


def test_another_checkouts_index_is_left_alone(index, tmp_path, monkeypatch):
    monkeypatch.setattr(services.sys, "platform", "linux")
    root = _ck(tmp_path)
    other = _ck(tmp_path, "other")
    _systemd_unit(str(other / ".venv" / "bin" / "python"))
    res = services.index_restart_for_update(root)
    assert res["ok"] and res["action"] == "not-ours", res
    assert index["cmds"] == []


def test_a_launchd_index_of_this_checkout_is_kickstarted(index, tmp_path, monkeypatch):
    monkeypatch.setattr(services.sys, "platform", "darwin")
    root = _ck(tmp_path)
    plist = services._launch_agents_dir() / f"{services.INDEX_LABEL}.plist"
    plist.parent.mkdir(parents=True)
    plist.write_bytes(plistlib.dumps({"Label": services.INDEX_LABEL, "ProgramArguments": [
        str(root / ".venv" / "bin" / "python"), "-m", "neptune_memory.episode_index"]}))
    assert services.index_restart_for_update(root)["action"] == "restarted"
    assert index["cmds"] == [["launchctl", "kickstart", "-k",
                              f"gui/{services.os.getuid()}/{services.INDEX_LABEL}"]]


def test_an_unsupervised_index_of_this_checkout_is_stopped_and_started(index, tmp_path, monkeypatch):
    monkeypatch.setattr(services.sys, "platform", "linux")
    root = _ck(tmp_path)
    # What index_start launches: `<venv python> -I -c <boot> <checkout>`.
    index["cmdline"] = f"{root}/.venv/bin/python3 -I -c import runpy {root}"
    assert services.index_restart_for_update(root)["action"] == "restarted"
    assert index["stop"] == [1] and index["start"] == [1] and index["cmds"] == []


def test_an_unsupervised_index_of_a_longer_path_is_not_ours(index, tmp_path, monkeypatch):
    monkeypatch.setattr(services.sys, "platform", "linux")
    root = _ck(tmp_path)
    index["cmdline"] = f"/x{root}/.venv/bin/python -m neptune_memory.episode_index"
    assert services.index_restart_for_update(root)["action"] == "not-ours"
    assert index["stop"] == []


def test_a_stopped_index_is_not_started(index, tmp_path, monkeypatch):
    monkeypatch.setattr(services.sys, "platform", "linux")
    root = _ck(tmp_path)
    _systemd_unit(str(root / ".venv" / "bin" / "python"))
    index["running"] = False
    assert services.index_restart_for_update(root)["action"] == "not-running"
    assert index["cmds"] == [] and index["start"] == []


def test_a_unit_that_does_not_serve_the_socket_is_not_trusted(index, tmp_path, monkeypatch):
    """A unit file beside an unsupervised daemon (the unit stopped):
    try-restart would exit 0 and leave the old daemon serving. Reported, not
    restarted."""
    monkeypatch.setattr(services.sys, "platform", "linux")
    root = _ck(tmp_path)
    _systemd_unit(str(root / ".venv" / "bin" / "python"))
    monkeypatch.setattr(services, "_unit_main_pid", lambda unit: 0)  # the unit runs nothing
    res = services.index_restart_for_update(root)
    assert not res["ok"] and res["action"] == "failed" and "pid 4242" in res["detail"], res
    assert index["cmds"] == [] and index["stop"] == [] and index["start"] == []


def test_an_unreadable_main_pid_tries_the_unit_restart_instead_of_failing(index, tmp_path, monkeypatch):
    """A failed or timed-out `systemctl show` read as
    "the unit runs nothing", so a healthy unit got a "served by a daemon the
    unit did not start" warning after every apply. Unknown now tries the
    unit's try-restart, which touches only a running unit."""
    monkeypatch.setattr(services.sys, "platform", "linux")
    root = _ck(tmp_path)
    _systemd_unit(str(root / ".venv" / "bin" / "python"))
    monkeypatch.setattr(services, "_unit_main_pid", lambda unit: None)  # could not ask
    res = services.index_restart_for_update(root)
    assert res["ok"] and res["action"] == "restarted" and "could not be read" in res["detail"], res
    assert any("try-restart" in c for c in map(" ".join, index["cmds"])), index["cmds"]


def test_systemd_main_pid_is_read_without_value_flag(monkeypatch):
    """systemd 219 (Amazon Linux 2) has no `show --value`: parse MainPID=N."""
    import subprocess

    seen = []
    monkeypatch.setattr(services.subprocess, "run", lambda argv, **kw: seen.append(argv)
                        or subprocess.CompletedProcess(argv, 0, "MainPID=4242\n", ""))
    assert services._unit_main_pid({"kind": "systemd", "label": services.INDEX_UNIT}) == 4242
    assert seen == [["systemctl", "--user", "show", "-p", "MainPID", services.INDEX_UNIT]]
    monkeypatch.setattr(services.subprocess, "run", lambda argv, **kw:
                        subprocess.CompletedProcess(argv, 0, "MainPID=0\n", ""))
    assert services._unit_main_pid({"kind": "systemd", "label": services.INDEX_UNIT}) == 0  # runs none
    monkeypatch.setattr(services.subprocess, "run", lambda argv, **kw:
                        subprocess.CompletedProcess(argv, 1, "", "Failed to connect to bus"))
    assert services._unit_main_pid({"kind": "systemd", "label": services.INDEX_UNIT}) is None  # unknown


@pytest.mark.parametrize("changed,restarted", [
    (["README"], False),
    (["bin/tmux/tmux-agent-start"], False),
    (["neptune_memory/episode_index/daemon.py"], True),
    (["neptune_memory/vocab.py"], True),
    (["pyproject.toml"], True),
    (None, True),  # git diff failed: assume it did
])
def test_the_update_restarts_the_index_when_the_package_changed(cc_env, tmp_path, monkeypatch, changed, restarted):
    calls = []
    monkeypatch.setattr(services, "index_restart_for_update",
                        lambda root: calls.append(root) or {"ok": True, "action": "restarted"})
    from neptune_memory.control import workeragent

    monkeypatch.setattr(workeragent, "ensure", lambda root=None, **k: {"ok": True, "action": "current"})
    assert update._refresh_checkout_services(tmp_path, changed) == []
    assert bool(calls) is restarted


def test_a_failed_index_restart_is_an_update_warning_with_the_remedy(cc_env, tmp_path, monkeypatch):
    monkeypatch.setattr(services, "index_restart_for_update",
                        lambda root: {"ok": False, "action": "failed", "detail": "systemd restart failed: x"})
    from neptune_memory.control import workeragent

    monkeypatch.setattr(workeragent, "ensure", lambda root=None, **k: {"ok": True, "action": "current"})
    notes = update._refresh_checkout_services(tmp_path, ["neptune_memory/x.py"])
    assert len(notes) == 1 and "systemd restart failed" in notes[0] and "index start" in notes[0]


# ------------------------------------------------------------- tmux scripts


@pytest.fixture
def tmux(cc_env, monkeypatch):
    """tmux recorded as installed by this checkout; bin/tmux/install recorded."""
    import subprocess

    from neptune_memory.control import registry
    from neptune_memory.control.adapters import tmux as tm_mod

    registry.add_graph("local", {"graph_id": "local", "endpoint_url": "http://localhost:9"}, make_current=True)
    monkeypatch.setattr(tm_mod, "_tmux_bin", lambda: "/fake/tmux")
    calls = []
    monkeypatch.setattr(tm_mod, "_run", lambda argv, timeout=None, env=None: calls.append(argv)
                        or subprocess.CompletedProcess(argv, 0, "", ""))
    registry.record_harness("tmux", {"cron": False, "scripts": ["tmux-bell"], "root": str(REPO)})
    bdir = cc_env.home / ".neptune-memory" / "bin"
    bdir.mkdir(parents=True)
    src = REPO / "bin" / "tmux"
    names = tm_mod._installed_scripts()
    assert names, "bin/tmux/install lists no scripts"
    for name in names:  # what bin/tmux/install leaves: copies, and links for LINKED
        if (src / name).is_file():
            if name in ("tmux-window-create", "tmux-agent-scope"):
                (bdir / name).symlink_to(src / name)
            else:
                (bdir / name).write_bytes((src / name).read_bytes())
    return {"calls": calls, "bdir": bdir, "mod": tm_mod, "install": str(src / "install"), "names": names}


def test_the_post_update_refresh_recopies_a_stale_tmux_script(tmux, capsys):
    from neptune_memory.control import registry

    (tmux["bdir"] / "lib-launch-command.sh").write_text("# the copy an older checkout made\n")
    assert update._refresh_harnesses() == []
    assert tmux["calls"] == [["bash", tmux["install"], "--no-cron"]]
    assert capsys.readouterr().out == ""  # the update's output (and --json) stays clean
    assert registry.harness_record("tmux")["scripts"] == tmux["names"]


def test_current_tmux_scripts_are_not_reinstalled(tmux):
    assert update._refresh_harnesses() == []
    assert tmux["calls"] == []


def test_a_link_pointing_elsewhere_is_stale(tmux, tmp_path):
    link = tmux["bdir"] / "tmux-window-create"
    link.unlink()
    elsewhere = tmp_path / "old-checkout-tmux-window-create"
    elsewhere.write_text("#!/bin/sh\n")
    link.symlink_to(elsewhere)
    update._refresh_harnesses()
    assert len(tmux["calls"]) == 1


def test_a_cron_install_is_refreshed_with_cron(tmux):
    from neptune_memory.control import registry

    registry.update_harness("tmux", lambda cur: dict(cur, cron=True))
    (tmux["bdir"] / "tmux-agent-start").write_text("old\n")
    update._refresh_harnesses()
    assert tmux["calls"] == [["bash", tmux["install"]]]


def test_scripts_another_checkout_installed_are_not_refreshed(tmux):
    from neptune_memory.control import registry

    registry.update_harness("tmux", lambda cur: dict(cur, root="/other/checkout"))
    (tmux["bdir"] / "tmux-agent-start").write_text("old\n")
    res = tmux["mod"].ADAPTER.refresh(update.argparse.Namespace(repoint_only=True, yes=True))
    assert res["ok"] and tmux["calls"] == [] and "/other/checkout" in res["warnings"][0]


def test_a_failed_tmux_refresh_is_an_update_warning(tmux, monkeypatch):
    import subprocess

    monkeypatch.setattr(tmux["mod"], "_run", lambda argv, timeout=None, env=None:
                        subprocess.CompletedProcess(argv, 1, "", "ERROR: jq is required"))
    (tmux["bdir"] / "tmux-agent-start").write_text("old\n")
    assert update._refresh_harnesses() == ["harness tmux: refresh reported a problem"]


def test_install_records_the_checkout_it_ran_from(tmux):
    from neptune_memory.control import registry

    registry.forget_harness("tmux", optout=False)
    assert tmux["mod"].ADAPTER.install(update.argparse.Namespace(yes=True, no_cron=True, graph="",
                                                                 dry_run=False))["ok"]
    assert registry.harness_record("tmux")["root"] == str(REPO)


def test_an_older_record_is_refreshed_when_the_links_name_this_checkout(tmux):
    """A record made before the checkout was recorded has no root: the links
    bin/tmux/install made name the checkout that ran it."""
    from neptune_memory.control import registry

    registry.update_harness("tmux", lambda cur: {k: v for k, v in cur.items() if k != "root"})
    (tmux["bdir"] / "tmux-agent-start").write_text("old\n")
    assert update._refresh_harnesses() == []
    assert len(tmux["calls"]) == 1


def test_an_older_record_whose_links_name_another_checkout_is_left_alone(tmux, tmp_path):
    from neptune_memory.control import registry

    registry.update_harness("tmux", lambda cur: {k: v for k, v in cur.items() if k != "root"})
    other = tmp_path / "other" / "bin" / "tmux"
    other.mkdir(parents=True)
    for name in ("tmux-window-create", "tmux-agent-scope"):
        (other / name).write_text("#!/bin/sh\n")
        (tmux["bdir"] / name).unlink()
        (tmux["bdir"] / name).symlink_to(other / name)
    res = tmux["mod"].ADAPTER.refresh(update.argparse.Namespace(repoint_only=True, yes=True))
    assert res["ok"] and tmux["calls"] == [] and str(tmp_path / "other") in res["warnings"][0]


def test_an_older_record_without_links_is_not_guessed(tmux):
    from neptune_memory.control import registry

    registry.update_harness("tmux", lambda cur: {k: v for k, v in cur.items() if k != "root"})
    for name in ("tmux-window-create", "tmux-agent-scope"):
        (tmux["bdir"] / name).unlink()
    res = tmux["mod"].ADAPTER.refresh(update.argparse.Namespace(repoint_only=True, yes=True))
    assert res["ok"] and tmux["calls"] == [] and "cannot tell" in res["warnings"][0]


def test_an_unsupervised_index_reached_through_a_link_still_matches(index, tmp_path, monkeypatch):
    """The unsupervised branch matched the given
    checkout path only, so a daemon of this checkout started by its realpath
    was ``not-ours`` and kept the old code. Both spellings match, as on the
    unit branch."""
    monkeypatch.setattr(services.sys, "platform", "linux")
    real = _ck(tmp_path)
    alias = tmp_path / "alias"
    alias.symlink_to(real)
    index["cmdline"] = f"{real}/.venv/bin/python3 -I -c import runpy {real}"
    assert services.index_restart_for_update(alias)["action"] == "restarted"
    index["cmdline"] = f"{real}/.venv/bin/python -m neptune_memory.episode_index"
    assert services.index_restart_for_update(alias)["action"] == "restarted"
    assert index["stop"] == [1, 1] and index["start"] == [1, 1]
