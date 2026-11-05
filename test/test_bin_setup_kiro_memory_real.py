# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""bin/setup kiro-cli memory handling against the REAL kiro-cli binary.

The unit suite (test_bin_setup_kiro_memory.py) fakes kiro-cli. This suite
pins the kiro-cli behaviour that code relies on, so an upstream kiro-cli
release that changes it turns CI red instead of silently breaking setup:

- `settings -f json memory.mode` prints `null` (rc 0) when unset
- the value lives in ~/.kiro/settings/cli.json, which setup reads directly
- `settings --global memory.mode disabled` persists to ~/.kiro/settings/cli.json
- memory.mode is global-only (workspace-level set is rejected)
- an unknown key fails with "not a valid setting" (old-kiro detection)

Every kiro-cli call runs under a throwaway HOME; no login is needed for
`kiro-cli settings`. On Fargate (NM_SHARD_ID set) a missing kiro-cli is a
FAILURE, not a skip — every shard installs the pinned release.
"""
import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys

import pytest

_setup_path = os.path.join(os.path.dirname(__file__), "..", "bin", "setup")
_loader = importlib.machinery.SourceFileLoader("bin_setup_kiro_memory_real", _setup_path)
_spec = importlib.util.spec_from_loader("bin_setup_kiro_memory_real", _loader)
_mod = importlib.util.module_from_spec(_spec)
sys.modules["bin_setup_kiro_memory_real"] = _mod
_spec.loader.exec_module(_mod)

KIRO = shutil.which("kiro-cli")
ON_FARGATE = bool(os.environ.get("NM_SHARD_ID"))


def test_kiro_cli_present_on_fargate():
    if ON_FARGATE:
        assert KIRO, "kiro-cli not on PATH in a Fargate shard (BUNDLE_BOOTSTRAP broken?)"
    elif not KIRO:
        pytest.skip("kiro-cli not installed locally")


needs_kiro = pytest.mark.skipif(not KIRO and not ON_FARGATE, reason="kiro-cli not installed")


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Throwaway HOME + cwd so the real kiro-cli never sees the user's settings."""
    h = tmp_path / "home"
    (h / "ws").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.chdir(h / "ws")
    return h


def _kiro(*args):
    return subprocess.run([KIRO, "settings", *args], capture_output=True, text=True, timeout=60)


def _settings_file(home):
    p = home / ".kiro" / "settings" / "cli.json"
    return json.loads(p.read_text()) if p.exists() else {}


@needs_kiro
def test_contract_unset_reads_null(home):
    assert _mod._kiro_memory_mode() == (KIRO, None)
    assert _mod._kiro_memory_mode_from_cli(KIRO) is None


@needs_kiro
@pytest.mark.parametrize("mode", ["disabled", "read_write", "read_only"])
def test_contract_file_matches_kiro(home, mode):
    """setup reads cli.json instead of running kiro-cli (~0.8 s). Pin that
    what kiro-cli writes is exactly what the file read returns, and that
    kiro-cli itself reads it back the same way."""
    assert _kiro("--global", "memory.mode", mode).returncode == 0
    assert os.path.realpath(_mod._kiro_settings_path()) == \
        os.path.realpath(home / ".kiro" / "settings" / "cli.json")
    assert _mod._kiro_memory_mode_from_file() == mode
    assert _mod._kiro_memory_mode_from_cli(KIRO) == mode


@needs_kiro
def test_contract_kiro_reads_a_file_setup_did_not_write(home):
    """Reverse direction: a value placed in cli.json is what kiro-cli sees."""
    p = home / ".kiro" / "settings"
    p.mkdir(parents=True)
    (p / "cli.json").write_text(json.dumps({"memory.mode": "read_only"}))
    assert _mod._kiro_memory_mode_from_cli(KIRO) == "read_only"


@needs_kiro
def test_steady_state_starts_no_kiro(home, monkeypatch):
    _mod._ensure_kiro_memory_disabled({})          # first run: one write
    calls = []
    real = subprocess.run
    monkeypatch.setattr(_mod.subprocess, "run",
                        lambda *a, **k: calls.append(a) or real(*a, **k))
    _mod._ensure_kiro_memory_disabled({})
    assert calls == [], f"steady state ran kiro-cli: {calls}"


@needs_kiro
def test_contract_unknown_key_detected_as_unsupported(home):
    r = _kiro("-f", "json", "memory.nonexistent_nm_probe")
    assert r.returncode != 0
    assert "not a valid setting" in (r.stderr + r.stdout), \
        "kiro-cli changed its unknown-setting error; update _kiro_memory_mode()"


@needs_kiro
def test_contract_memory_mode_is_global_only(home):
    (home / "ws" / ".kiro").mkdir()
    r = _kiro("--workspace", "memory.mode", "read_write")
    # Assert the reason, not just the failure: a missing .kiro dir also fails.
    assert r.returncode != 0 and "cannot be overridden at workspace level" in (r.stderr + r.stdout), \
        f"kiro-cli workspace memory.mode behaviour changed; setup must handle precedence: {r.stderr!r}"


@needs_kiro
def test_real_unset_becomes_disabled_and_persists(home):
    _mod._ensure_kiro_memory_disabled({})
    assert _settings_file(home).get("memory.mode") == "disabled"
    assert _mod._kiro_memory_mode() == (KIRO, "disabled")


@needs_kiro
def test_real_rerun_is_idempotent(home):
    _mod._ensure_kiro_memory_disabled({})
    before = (home / ".kiro" / "settings" / "cli.json").read_text()
    _mod._ensure_kiro_memory_disabled({})
    assert (home / ".kiro" / "settings" / "cli.json").read_text() == before


@needs_kiro
@pytest.mark.parametrize("mode", ["read_write", "read_only"])
def test_real_user_value_preserved(home, capsys, mode):
    assert _kiro("--global", "memory.mode", mode).returncode == 0
    _mod._ensure_kiro_memory_disabled({})
    assert _settings_file(home)["memory.mode"] == mode
    assert "⚠" in capsys.readouterr().out


@needs_kiro
def test_real_opt_out_writes_nothing(home):
    _mod._ensure_kiro_memory_disabled({"kiro": {"disable_builtin_memory": False}})
    assert "memory.mode" not in _settings_file(home)


@needs_kiro
def test_real_check_never_writes(home, capsys, monkeypatch):
    monkeypatch.setattr("neptune_memory.config.load_config", lambda: {})
    _mod._check_kiro_memory()
    assert "memory.mode" not in _settings_file(home)
    assert "⚠" in capsys.readouterr().out   # unset = built-in memory on
