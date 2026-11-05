# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""bin/setup must register each Slack bridge hook exactly once.

Regression: a legacy (trigger/action) notify-idle.sh entry has no
description; _hooks_by_event converted it, the description-only dedup kept
it, and setup appended its own copy -> notify-idle.sh ran twice per turn and
every Slack reply was posted twice.
"""
import importlib.machinery
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SETUP = Path(__file__).resolve().parent.parent / "bin" / "setup"

BRIDGE = {
    "agentSpawn": {"command": "~/.kiro/hooks/kiro-slack.sh register $TMUX_PANE 2>/dev/null || true",
                   "description": "Slack Bridge — register pane + start listener", "timeout_ms": 3000},
    "stop": {"command": "~/.kiro/hooks/notify-idle.sh",
             "description": "Slack Bridge — DM assistant response", "timeout_ms": 5000},
    "userPromptSubmit": {"command": "~/.kiro/hooks/notify-prompt.sh",
                         "description": "Slack Bridge — DM your prompt to Slack thread", "timeout_ms": 5000},
}


@pytest.fixture(scope="module")
def setup_mod():
    loader = importlib.machinery.SourceFileLoader("nm_setup_bridge", str(SETUP))
    spec = importlib.util.spec_from_loader("nm_setup_bridge", loader, origin=str(SETUP))
    mod = importlib.util.module_from_spec(spec)
    mod.__file__ = str(SETUP)
    loader.exec_module(mod)
    return mod


def _count(hooks, event, script):
    return sum(1 for h in hooks.get(event, []) if script in h["command"])


def test_legacy_undescribed_entries_are_replaced_not_duplicated(setup_mod):
    legacy = [
        {"trigger": "stop", "action": {"type": "command", "command": "~/.kiro/hooks/notify-idle.sh"}, "timeout": 5},
        {"trigger": "agentSpawn", "action": {"type": "command",
         "command": "~/.kiro/hooks/kiro-slack.sh register $TMUX_PANE 2>/dev/null || true"}, "timeout": 3},
    ]
    merged = setup_mod._hooks_by_event(legacy, None)
    setup_mod._merge_bridge_hooks(merged, BRIDGE)
    assert _count(merged, "stop", "notify-idle.sh") == 1
    assert _count(merged, "agentSpawn", "kiro-slack.sh") == 1
    assert merged["stop"][-1]["description"].startswith("Slack Bridge")


def test_already_duplicated_config_heals(setup_mod):
    # The state installs already in the field are in: one bare + one described.
    merged = {"stop": [{"command": "~/.kiro/hooks/notify-idle.sh", "timeout_ms": 5000},
                       {"command": "/x/track-tokens.py", "description": "NeptuneMemory — token usage tracking"},
                       dict(BRIDGE["stop"])]}
    setup_mod._merge_bridge_hooks(merged, BRIDGE)
    assert _count(merged, "stop", "notify-idle.sh") == 1
    assert _count(merged, "stop", "track-tokens.py") == 1


def test_rerun_is_idempotent_and_keeps_unrelated_hooks(setup_mod):
    merged = {"stop": [{"command": "/home/u/my-own-hook.sh"}]}
    for _ in range(3):
        setup_mod._merge_bridge_hooks(merged, BRIDGE)
    assert _count(merged, "stop", "notify-idle.sh") == 1
    assert _count(merged, "stop", "my-own-hook.sh") == 1
    assert _count(merged, "userPromptSubmit", "notify-prompt.sh") == 1


@pytest.mark.parametrize("cmd,expected", [
    ("~/.kiro/hooks/notify-idle.sh", True),
    ("/home/someone/.kiro/hooks/notify-idle.sh", True),   # expanded ~
    ("/other/notify-idle.sh", True),                     # re-homed copy
    ("bash ~/.kiro/hooks/notify-idle.sh", True),         # wrapped
    ("env X=1 ~/.kiro/hooks/notify-idle.sh", True),
    ("~/.kiro/hooks/notify-prompt.sh", False),           # another bridge hook
    ("/home/u/notify-idle.sh.bak", False),
    ("python3 hooks/stop", False),
    ("'unbalanced", False),
    ("", False),
])
def test_is_bridge_command(setup_mod, cmd, expected):
    assert setup_mod._is_bridge_command(cmd, "~/.kiro/hooks/notify-idle.sh") is expected


def test_register_hook_matched_through_its_arguments(setup_mod):
    merged = {"agentSpawn": [{"command": "~/.kiro/hooks/kiro-slack.sh register $TMUX_PANE 2>/dev/null || true"}]}
    setup_mod._merge_bridge_hooks(merged, BRIDGE)
    assert _count(merged, "agentSpawn", "kiro-slack.sh") == 1


def test_capitalized_event_key_is_folded_not_doubled(setup_mod):
    # kiro-cli fires a hook registered under both "stop" and "Stop" twice.
    merged = {"Stop": [{"command": "~/.kiro/hooks/notify-idle.sh"},
                       {"command": "/home/u/my-own-hook.sh"}]}
    setup_mod._merge_bridge_hooks(merged, BRIDGE)
    assert "Stop" not in merged
    assert _count(merged, "stop", "notify-idle.sh") == 1
    assert _count(merged, "stop", "my-own-hook.sh") == 1


def test_bridge_modules_are_stdlib_only(setup_mod):
    # The bridge imports these from ~/.kiro/hooks/nm-bridge-lib/neptune_memory/,
    # which holds only BRIDGE_NM_MODULES and an empty __init__, under whatever
    # Python KIRO_BRIDGE_PYTHON names.
    import ast
    nm = SETUP.parent.parent / "neptune_memory"
    shipped = {m[:-3] for m in setup_mod.BRIDGE_NM_MODULES}
    for mod in setup_mod.BRIDGE_NM_MODULES:
        tree = ast.parse((nm / mod).read_text())
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.ImportFrom) and node.module and not node.level:
                names = [node.module]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            for n in names:
                top = n.split(".")[0]
                if top == "neptune_memory":
                    assert n.split(".", 1)[-1] in shipped, f"{mod} imports {n}"
                else:
                    assert top in sys.stdlib_module_names or top == "__future__", f"{mod} imports {n}"


def _hooks(tmp_path):
    return tmp_path / ".kiro" / "hooks"


def _import_deployed(hooks):
    """Import the bridge's modules the way notify-idle.sh does, isolated
    from this checkout (python -I: no PYTHONPATH, no cwd, no user site)."""
    return subprocess.run([sys.executable, "-I", "-c",
                           "import sys; sys.path.insert(0, sys.argv[1]);"
                           "import bridge_guard; nm = bridge_guard.load_nm(sys.argv[1]);"
                           "print(nm.tmux_pane.__file__); nm.redact.redact_text('x');"
                           "nm.kiro_v3_turn.turn_response",
                           str(hooks)], capture_output=True, text=True, cwd="/")


def test_install_slack_bridge_ships_the_modules(setup_mod, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    setup_mod._install_slack_bridge(str(SETUP.parent.parent))
    pkg = _hooks(tmp_path) / "nm-bridge-lib" / "neptune_memory"
    assert (pkg / "__init__.py").read_text() == ""
    assert sorted(p.name for p in pkg.iterdir()) == sorted(
        ["__init__.py", *setup_mod.BRIDGE_NM_MODULES])
    assert (_hooks(tmp_path) / "bridge_guard.py").is_file()
    r = _import_deployed(_hooks(tmp_path))
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip().startswith(str(pkg)), r.stdout   # the deployed copy, not the repo's


def test_reinstall_replaces_the_lib_whole(setup_mod, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    setup_mod._install_slack_bridge(str(SETUP.parent.parent))
    pkg = _hooks(tmp_path) / "nm-bridge-lib" / "neptune_memory"
    (pkg / "stale.py").write_text("raise SystemExit('stale')\n")
    (pkg / "tmux_pane.py").write_text("raise SystemExit('stale')\n")
    setup_mod._install_slack_bridge(str(SETUP.parent.parent))
    assert not (pkg / "stale.py").exists()
    assert _import_deployed(_hooks(tmp_path)).returncode == 0
    assert not [p for p in _hooks(tmp_path).iterdir() if p.name.startswith(".nm-bridge-lib")]


@pytest.mark.parametrize("bad", ["group_writable", "symlink"])
def test_unsafe_hooks_dir_gets_no_modules(setup_mod, tmp_path, monkeypatch, bad):
    monkeypatch.setenv("HOME", str(tmp_path))
    hooks = _hooks(tmp_path)
    if bad == "symlink":
        real = tmp_path / "real-hooks"
        real.mkdir()
        hooks.parent.mkdir(parents=True)
        hooks.symlink_to(real)
        target = real
    else:
        hooks.mkdir(parents=True)
        hooks.chmod(0o775)
        target = hooks
    assert setup_mod._install_bridge_lib(str(hooks), str(SETUP.parent.parent / "neptune_memory")) is False
    assert not (target / "nm-bridge-lib").exists()


def _install_worker(args):
    import importlib.machinery as m, importlib.util as u
    setup_path, hooks, nm_src = args
    loader = m.SourceFileLoader("nm_setup_race", setup_path)
    mod = u.module_from_spec(u.spec_from_loader("nm_setup_race", loader))
    loader.exec_module(mod)
    return mod._install_bridge_lib(hooks, nm_src)


def test_concurrent_installs_never_raise_and_leave_one_lib(setup_mod, tmp_path):
    # Every window launch runs setup: several can install at once
    # (AutoSDE run-97eefe0dc725). No worker may raise; one complete lib and
    # no temp dirs remain.
    from multiprocessing import Pool
    hooks = tmp_path / ".kiro" / "hooks"
    hooks.mkdir(parents=True)
    hooks.chmod(0o700)
    args = (str(SETUP), str(hooks), str(SETUP.parent.parent / "neptune_memory"))
    with Pool(8) as p:
        results = p.map(_install_worker, [args] * 16)
    assert any(results)
    pkg = hooks / "nm-bridge-lib" / "neptune_memory"
    assert sorted(x.name for x in pkg.iterdir()) == sorted(
        ["__init__.py", *setup_mod.BRIDGE_NM_MODULES])
    assert [x.name for x in hooks.iterdir()] == ["nm-bridge-lib"]


def test_unreadable_source_module_costs_the_bridge_not_setup(setup_mod, tmp_path, capsys):
    # AutoSDE run-f1c450215f51: a copy error must not abort bin/setup.
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    hooks.chmod(0o700)
    src = tmp_path / "nm"
    src.mkdir()
    for m in setup_mod.BRIDGE_NM_MODULES[:-1]:      # last module missing
        (src / m).write_text("")
    assert setup_mod._install_bridge_lib(str(hooks), str(src)) is False
    assert "not installed" in capsys.readouterr().err
    assert list(hooks.iterdir()) == []


@pytest.mark.parametrize("bad", ["group_writable", "symlink"])
def test_unsafe_hooks_dir_gets_no_scripts_either(setup_mod, tmp_path, monkeypatch, bad):
    # AutoSDE run-1bc87403e67b: the scripts run with the Slack token too.
    monkeypatch.setenv("HOME", str(tmp_path))
    hooks = _hooks(tmp_path)
    if bad == "symlink":
        real = tmp_path / "real-hooks"
        real.mkdir()
        hooks.parent.mkdir(parents=True)
        hooks.symlink_to(real)
        target = real
    else:
        hooks.mkdir(parents=True)
        hooks.chmod(0o775)
        target = hooks
    setup_mod._install_slack_bridge(str(SETUP.parent.parent))
    assert list(target.iterdir()) == []
