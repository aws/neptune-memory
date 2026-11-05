# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for bin/setup kiro-cli built-in memory handling (fake kiro-cli).

config.yaml kiro.disable_builtin_memory (default true) makes setup set
kiro-cli's global memory.mode=disabled only when it is unset; a value the
user chose is never overridden. memory.mode is read from
~/.kiro/settings/cli.json (~3 ms); kiro-cli (~0.8 s per `settings` call) is
only run to write, or to read when that file is malformed.
test_bin_setup_kiro_memory_real.py pins all of this against the real binary.
"""
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest

_setup_path = os.path.join(os.path.dirname(__file__), "..", "bin", "setup")
_loader = importlib.machinery.SourceFileLoader("bin_setup_kiro_memory", _setup_path)
_spec = importlib.util.spec_from_loader("bin_setup_kiro_memory", _loader)
_mod = importlib.util.module_from_spec(_spec)
sys.modules["bin_setup_kiro_memory"] = _mod
_spec.loader.exec_module(_mod)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from neptune_memory.config import ConfigError, _DEFAULTS, validate_config  # noqa: E402

READ = ["settings", "-f", "json", "memory.mode"]
WRITE = ["settings", "--global", "memory.mode", "disabled"]
INVALID = "error: `memory.mode` is not a valid setting"


class FakeKiro:
    """Stand-in for `kiro-cli settings`, backed by the real cli.json path
    under the test HOME (as kiro-cli itself is)."""

    def __init__(self, path):
        self.path, self.calls = path, []
        self.set_rc, self.unsupported = 0, False

    def _load(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
        except (FileNotFoundError, ValueError):
            return {}
        return d if isinstance(d, dict) else {}

    def __call__(self, argv, **kw):
        args = argv[1:]
        self.calls.append(args)
        if self.unsupported:
            return subprocess.CompletedProcess(argv, 1, "", INVALID)
        if args == READ:
            v = self._load().get("memory.mode")
            return subprocess.CompletedProcess(argv, 0, json.dumps(v), "")
        if args == WRITE:
            if self.set_rc:
                return subprocess.CompletedProcess(argv, self.set_rc, "", "boom")
            d = self._load()
            d["memory.mode"] = "disabled"
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path, "w") as f:
                json.dump(d, f)
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected call {argv}")

    @property
    def writes(self):
        return [c for c in self.calls if c == WRITE]


@pytest.fixture
def kiro(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    fake = FakeKiro(_mod._kiro_settings_path())
    with patch.object(_mod.shutil, "which", return_value="/bin/kiro-cli"), \
         patch.object(_mod.subprocess, "run", side_effect=fake):
        yield fake


def _write(fake, content):
    os.makedirs(os.path.dirname(fake.path), exist_ok=True)
    with open(fake.path, "w") as f:
        f.write(content if isinstance(content, str) else json.dumps(content))


def _mode(fake):
    return fake._load().get("memory.mode")


# ── config ───────────────────────────────────────────────────────────────

def test_default_is_true():
    assert _DEFAULTS["kiro"]["disable_builtin_memory"] is True


@pytest.mark.parametrize("val", ["yes", 1, None])
def test_config_rejects_non_bool(val):
    with pytest.raises(ConfigError):
        validate_config({"kiro": {"disable_builtin_memory": val}})


# ── reading: file first, no kiro-cli process in the steady state ─────────

def test_settings_path_is_global_cli_json(kiro, tmp_path):
    assert _mod._kiro_settings_path() == str(tmp_path / ".kiro" / "settings" / "cli.json")


@pytest.mark.parametrize("mode", ["disabled", "read_write", "read_only"])
def test_set_value_read_from_file_without_kiro(kiro, mode):
    _write(kiro, {"memory.mode": mode, "other": 1})
    assert _mod._kiro_memory_mode() == ("/bin/kiro-cli", mode)
    assert kiro.calls == []


def test_missing_file_is_unset_without_kiro(kiro):
    assert _mod._kiro_memory_mode() == ("/bin/kiro-cli", None)
    assert kiro.calls == []


def test_file_without_key_is_unset(kiro):
    _write(kiro, {"chat.defaultModel": "x"})
    assert _mod._kiro_memory_mode()[1] is None
    assert kiro.calls == []


@pytest.mark.parametrize("content", ["{not json", "[1, 2]", '{"memory.mode": 7}'])
def test_malformed_file_falls_back_to_kiro_read(kiro, content):
    _write(kiro, content)
    _mod._kiro_memory_mode()
    assert kiro.calls == [READ]


def test_malformed_file_and_no_kiro_is_unreadable(kiro):
    _write(kiro, "{not json")
    with patch.object(_mod.shutil, "which", return_value=None):
        assert _mod._kiro_memory_mode() == (None, False)


# ── ensure ───────────────────────────────────────────────────────────────

def test_unset_gets_disabled_with_one_write(kiro):
    _mod._ensure_kiro_memory_disabled({})
    assert kiro.calls == [WRITE]
    assert _mode(kiro) == "disabled"


def test_already_disabled_starts_no_kiro(kiro, capsys):
    _write(kiro, {"memory.mode": "disabled"})
    _mod._ensure_kiro_memory_disabled({})
    assert kiro.calls == []
    assert "disabled" in capsys.readouterr().out


def test_rerun_after_write_starts_no_kiro(kiro):
    _mod._ensure_kiro_memory_disabled({})
    kiro.calls.clear()
    _mod._ensure_kiro_memory_disabled({})
    assert kiro.calls == []


@pytest.mark.parametrize("mode", ["read_write", "read_only"])
def test_user_choice_never_overridden(kiro, capsys, mode):
    _write(kiro, {"memory.mode": mode})
    _mod._ensure_kiro_memory_disabled({})
    assert kiro.writes == []
    assert _mode(kiro) == mode
    assert "⚠" in capsys.readouterr().out


def test_opt_out_touches_nothing(kiro):
    _mod._ensure_kiro_memory_disabled({"kiro": {"disable_builtin_memory": False}})
    assert kiro.calls == []
    assert not os.path.exists(kiro.path)


def test_kiro_not_installed_is_nothing_to_do(kiro, capsys):
    with patch.object(_mod.shutil, "which", return_value=None):
        _mod._ensure_kiro_memory_disabled({})
    out = capsys.readouterr().out
    assert kiro.calls == [] and "not installed" in out and "⚠" not in out


def test_kiro_without_memory_mode_is_nothing_to_do(kiro, capsys):
    """The write is the probe: "not a valid setting" means no built-in memory."""
    kiro.unsupported = True
    _mod._ensure_kiro_memory_disabled({})
    out = capsys.readouterr().out
    assert kiro.calls == [WRITE]
    assert "nothing to do" in out and "⚠" not in out


def test_unreadable_skips_without_write(kiro, capsys):
    _write(kiro, "{not json")
    kiro.unsupported = False
    with patch.object(_mod, "_kiro_memory_mode_from_cli", return_value=False):
        _mod._ensure_kiro_memory_disabled({})
    assert kiro.writes == []
    assert "skipped" in capsys.readouterr().out


def test_write_failure_warns(kiro, capsys):
    kiro.set_rc = 1
    _mod._ensure_kiro_memory_disabled({})
    assert "failed to set" in capsys.readouterr().out


def test_silent_write_failure_is_not_success(kiro, capsys):
    """AutoSDE: rc!=0 with empty output must warn, not report success."""
    with patch.object(_mod.subprocess, "run",
                      return_value=subprocess.CompletedProcess(["kiro-cli"], 3, "", "")):
        _mod._ensure_kiro_memory_disabled({})
    out = capsys.readouterr().out
    assert "failed to set memory.mode: exit 3" in out
    assert "disabled (memory.mode set" not in out


def test_write_raising_warns_not_crashes(kiro, capsys):
    with patch.object(_mod.subprocess, "run",
                      side_effect=subprocess.TimeoutExpired(["kiro-cli"], 30)):
        _mod._ensure_kiro_memory_disabled({})
    assert "failed to set" in capsys.readouterr().out


# ── --check ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("content,warned,calls", [
    (None, True, [READ]),                                   # unset: confirm via kiro
    ({"memory.mode": "read_write"}, True, []),
    ({"memory.mode": "disabled"}, False, [])])
def test_check_never_writes(kiro, capsys, content, warned, calls):
    if content is not None:
        _write(kiro, content)
    with patch("neptune_memory.config.load_config", return_value={}):
        _mod._check_kiro_memory()
    assert ("⚠" in capsys.readouterr().out) is warned
    assert kiro.calls == calls


def test_check_kiro_without_memory_mode_no_warning(kiro, capsys):
    """AutoSDE: unset in cli.json + kiro-cli that has no memory.mode → no false warning."""
    kiro.unsupported = True
    with patch("neptune_memory.config.load_config", return_value={}):
        _mod._check_kiro_memory()
    out = capsys.readouterr().out
    assert "⚠" not in out and "nothing to check" in out
    assert kiro.writes == []


def test_check_kiro_not_installed_no_warning(kiro, capsys):
    with patch.object(_mod.shutil, "which", return_value=None), \
         patch("neptune_memory.config.load_config", return_value={}):
        _mod._check_kiro_memory()
    assert "⚠" not in capsys.readouterr().out


# ── behavioural: install() and check() run the step ─────────────────────

def _install(tmp_path, **step):
    boot = MagicMock()
    boot.bootstrap = MagicMock(return_value={
        "graph_version": "memory#GV-test", "status_count": 14,
        "embedding_model": "amazon.titan-embed-text-v2:0"})
    with patch.object(_mod, "_check_graph"), \
         patch.object(_mod, "_ensure_bucket"), \
         patch.object(_mod, "_ensure_s3v_index"), \
         patch.object(_mod, "_ensure_daemon"), \
         patch.object(_mod, "_ensure_supervisor"), \
         patch.object(_mod, "_ensure_supervisor_cron"), \
         patch.object(_mod, "_ensure_kiro_memory_disabled", **step) as m, \
         patch.dict("sys.modules", {"neptune_memory.bootstrap": boot}):
        _mod.install(str(tmp_path / "proj"), graph_id="g-test123", region="us-east-1")
    return m


def test_install_runs_the_step(tmp_path):
    (tmp_path / "proj").mkdir()
    m = _install(tmp_path)
    m.assert_called_once_with()


def test_install_survives_step_exception(tmp_path, capsys):
    (tmp_path / "proj").mkdir()
    m = _install(tmp_path, side_effect=RuntimeError("kaboom"))
    assert m.called
    out = capsys.readouterr().out
    assert "kiro-cli memory check skipped: kaboom" in out
    assert (tmp_path / "proj" / ".kiro" / "agents" / "NeptuneMemory.json").exists()


def test_check_runs_the_step(tmp_path, monkeypatch):
    (tmp_path / "proj").mkdir()
    _install(tmp_path)
    # check() calls _check_graph when NEPTUNE_GRAPH_ID is set; the package
    # build fleet has no AWS credentials.
    monkeypatch.delenv("NEPTUNE_GRAPH_ID", raising=False)
    with patch.object(_mod, "_check_graph", return_value=True) as g, \
         patch.object(_mod, "_check_daemon_health", return_value=True), \
         patch.object(_mod, "_check_kiro_memory") as m:
        _mod.check(str(tmp_path / "proj"))
    m.assert_called_once_with()
    g.assert_not_called()


@pytest.mark.parametrize("mode", ["read_write", "{not json"])
def test_leftover_settings_without_kiro_no_warning(kiro, capsys, mode):
    """AutoSDE: kiro-cli uninstalled but cli.json left behind → nothing to do."""
    _write(kiro, {"memory.mode": mode} if mode == "read_write" else mode)
    with patch.object(_mod.shutil, "which", return_value=None), \
         patch("neptune_memory.config.load_config", return_value={}):
        _mod._ensure_kiro_memory_disabled({})
        _mod._check_kiro_memory()
    out = capsys.readouterr().out
    assert "⚠" not in out and out.count("not installed") == 2
    assert kiro.calls == []
