# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for bin/setup _ensure_daemon() and NEPTUNE_MEMORY_EPISODE_STORAGE config."""
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import pytest
import subprocess
import sys
import tempfile
import time
from unittest.mock import MagicMock, patch

import pytest

# Import bin/setup as a module (it has no .py extension)
_setup_path = os.path.join(os.path.dirname(__file__), "..", "bin", "setup")
_loader = importlib.machinery.SourceFileLoader("bin_setup", _setup_path)
_spec = importlib.util.spec_from_loader("bin_setup", _loader)
_mod = importlib.util.module_from_spec(_spec)
sys.modules["bin_setup"] = _mod
_spec.loader.exec_module(_mod)


class TestEnsureDaemon:
    """Tests for _ensure_daemon() function.

    Patches target _mod directly rather than the string "bin_setup._…".
    test_slack_bridge_skill.py and test_setup_builder_mcp.py also load bin/setup
    under the name "bin_setup", so sys.modules["bin_setup"] is whichever module
    imported last. A string patch would then decorate a different module object
    than the _mod these tests call, leaving _health_check_daemon live — which
    made these tests pass or fail depending on collection order and on whether a
    real episode-index daemon happened to be running.
    """

    @patch("os.path.isfile", return_value=True)
    @patch.object(_mod, "_launchd_available", return_value=False)
    @patch.object(_mod, "_systemd_user_available", return_value=False)
    @patch.object(_mod, "_health_check_daemon")
    @patch("subprocess.Popen")
    def test_starts_daemon_when_not_running(self, mock_popen, mock_health, mock_systemd, mock_launchd, mock_isfile):
        """_ensure_daemon starts daemon when health check fails initially, then succeeds.

        Pins the no-supervisor fallback path: both supervisor probes are stubbed
        off. _systemd_user_available() shells out via subprocess.run (built on
        Popen), and on macOS _launchd_available() is True and would take the
        launchd branch — so with Popen mocked globally BOTH must be stubbed or
        the test enters a supervisor branch instead of the Popen fallback.
        """
        # First call: not running. Subsequent calls: running (after start).
        mock_health.side_effect = [False, True]
        mock_popen.return_value = MagicMock(poll=MagicMock(return_value=None))

        result = _mod._ensure_daemon()

        assert result is True
        mock_popen.assert_called_once()
        # Verify it called with python -m neptune_memory.episode_index
        args = mock_popen.call_args[0][0]
        assert "neptune_memory.episode_index" in " ".join(args)

    @patch.object(_mod, "_launchd_available", return_value=False)
    @patch.object(_mod, "_systemd_user_available", return_value=False)
    @patch.object(_mod, "_health_check_daemon")
    @patch("subprocess.Popen")
    def test_skips_start_when_already_running(self, mock_popen, mock_health, mock_systemd, mock_launchd):
        """_ensure_daemon starts no process when the daemon is already healthy."""
        mock_health.return_value = True

        result = _mod._ensure_daemon()

        assert result is True
        mock_popen.assert_not_called()

    @patch("os.path.isfile", return_value=True)
    @patch.object(_mod, "_launchd_available", return_value=False)
    @patch.object(_mod, "_systemd_user_available", return_value=False)
    @patch.object(_mod, "_health_check_daemon")
    @patch("subprocess.Popen")
    @patch("time.sleep")
    def test_reports_failure_when_daemon_doesnt_start(self, mock_sleep, mock_popen, mock_health, mock_systemd, mock_launchd, mock_isfile):
        """_ensure_daemon returns False when daemon never becomes healthy (fallback path)."""
        mock_health.return_value = False
        mock_popen.return_value = MagicMock(poll=MagicMock(return_value=None))

        result = _mod._ensure_daemon()

        assert result is False


class TestAgentConfigEpisodeStorage:
    """Test that agent config includes NEPTUNE_MEMORY_EPISODE_STORAGE."""

    @pytest.fixture(autouse=True)
    def _offline(self, setup_offline):
        setup_offline(_mod)

    def test_agent_config_does_not_bake_episode_storage(self, tmp_path):
        """install() must NOT bake EPISODE_STORAGE into hook command prefix.

        Both hooks/stop and server.py read the env var at runtime, defaulting
        to 'both'. Operators override with EPISODE_STORAGE=local for privacy.
        Baking it in would override the operator's runtime choice.
        """
        _mod.install(str(tmp_path), graph_id="g-test123", region="us-east-1")

        agent_path = tmp_path / ".kiro" / "agents" / "NeptuneMemory.json"
        assert agent_path.exists(), f"Agent config not written at {agent_path}"
        config = json.loads(agent_path.read_text())
        stop_hooks = config.get("hooks", {}).get("stop", [])
        nm_stop = [h for h in stop_hooks if "NeptuneMemory" in h.get("description", "")]
        assert nm_stop, "No NeptuneMemory stop hook found"
        assert "NEPTUNE_MEMORY_EPISODE_STORAGE" not in nm_stop[0]["command"]

    def test_agent_config_does_not_bake_region(self, tmp_path):
        """install() must NOT bake AWS_DEFAULT_REGION into agent config env."""
        _mod.install(str(tmp_path), graph_id="g-test123", region="us-east-2")

        agent_path = tmp_path / ".kiro" / "agents" / "NeptuneMemory.json"
        assert agent_path.exists()
        config = json.loads(agent_path.read_text())
        env = config["mcpServers"]["neptune-memory"]["env"]
        assert "AWS_DEFAULT_REGION" not in env, \
            "Region must be inherited from shell, not baked into config"

    def _install_env(self, tmp_path, monkeypatch, profile):
        monkeypatch.delenv("NEPTUNE_MEMORY_AWS_PROFILE", raising=False)
        if profile:
            monkeypatch.setenv("AWS_PROFILE", profile)
        else:
            monkeypatch.delenv("AWS_PROFILE", raising=False)
        mock_bootstrap = MagicMock()
        mock_bootstrap.bootstrap = MagicMock(return_value={
            "graph_version": "memory#GV-test",
            "status_count": 14,
            "embedding_model": "amazon.titan-embed-text-v2:0",
        })
        with patch.object(_mod, "_check_graph"), \
             patch.object(_mod, "_ensure_bucket"), \
             patch.object(_mod, "_ensure_s3v_index"), \
             patch.object(_mod, "_ensure_daemon"), \
             patch.object(_mod, "_ensure_supervisor"), \
             patch.object(_mod, "_ensure_supervisor_cron"), \
             patch.dict("sys.modules", {"neptune_memory.bootstrap": mock_bootstrap}):
            _mod.install(str(tmp_path), graph_id="g-test123", region="us-east-2")
        config = json.loads((tmp_path / ".kiro" / "agents" / "NeptuneMemory.json").read_text())
        return config["mcpServers"]["neptune-memory"]["env"]

    def test_named_profile_disables_the_imds_fallback(self, tmp_path, monkeypatch):
        """A profile the server cannot read (KiroCrew sandbox) must fail, not
        silently authenticate as the host's instance role in another account."""
        env = self._install_env(tmp_path, monkeypatch, "neptune-memory")
        assert env["AWS_PROFILE"] == "neptune-memory"
        assert env["AWS_EC2_METADATA_DISABLED"] == "true"

    def test_no_profile_leaves_imds_available(self, tmp_path, monkeypatch):
        """Without a profile the instance/task role may be the intended identity."""
        env = self._install_env(tmp_path, monkeypatch, None)
        assert "AWS_EC2_METADATA_DISABLED" not in env

    def _sibling_env_after_install(self, tmp_path, monkeypatch, sibling_env):
        agent_dir = tmp_path / ".kiro" / "agents"
        agent_dir.mkdir(parents=True, exist_ok=True)
        sibling = agent_dir / "NeptuneMemoryOther.json"
        sibling.write_text(json.dumps({"mcpServers": {"neptune-memory": {
            "args": ["/old/bin/mcp-server"], "env": dict(sibling_env)}}}))
        self._install_env(tmp_path, monkeypatch, None)
        return json.loads(sibling.read_text())["mcpServers"]["neptune-memory"]["env"]

    def test_clearing_the_profile_clears_the_sibling_imds_flag(self, tmp_path, monkeypatch):
        """A sibling that had a profile (and so the IMDS flag) must not be left
        with neither: no profile AND no instance-role fallback = no creds."""
        env = self._sibling_env_after_install(tmp_path, monkeypatch, {
            "AWS_PROFILE": "neptune-memory", "AWS_EC2_METADATA_DISABLED": "true"})
        assert "AWS_PROFILE" not in env
        assert "AWS_EC2_METADATA_DISABLED" not in env

    def test_user_set_imds_flag_without_profile_is_left_alone(self, tmp_path, monkeypatch):
        env = self._sibling_env_after_install(tmp_path, monkeypatch, {
            "AWS_EC2_METADATA_DISABLED": "true"})
        assert env["AWS_EC2_METADATA_DISABLED"] == "true"


class TestSystemdUserUnit:
    """The episode-index daemon should survive reboots and crashes.

    Today bin/setup spawns it with Popen and nothing ever restarts it — the
    developer's daemon was found dead for 12 days while GraphSearch silently
    reported method="vector" with the lexical arm missing. A systemd --user
    unit with Restart=always fixes that without touching the shared crontab.
    The supervisor deliberately stays opt-in: it launches paid agent sessions.
    """

    def test_systemd_unavailable_when_systemctl_missing(self):
        with patch.object(_mod.shutil, "which", return_value=None):
            assert _mod._systemd_user_available() is False

    def test_systemd_unavailable_when_user_manager_not_responding(self):
        with patch.object(_mod.shutil, "which", return_value="/usr/bin/systemctl"), \
             patch.object(_mod.subprocess, "run",
                          return_value=MagicMock(returncode=1, stdout="", stderr="Failed to connect")):
            assert _mod._systemd_user_available() is False

    def test_systemd_available_even_when_degraded(self):
        """`systemctl --user is-system-running` reports "degraded" on healthy
        dev hosts that merely have an unrelated failed unit. Gating on a
        specific state would disable the keepalive on those machines."""
        with patch.object(_mod.shutil, "which", return_value="/usr/bin/systemctl"), \
             patch.object(_mod.subprocess, "run",
                          return_value=MagicMock(returncode=0, stdout="degraded\n", stderr="")):
            assert _mod._systemd_user_available() is True

    def test_env_escape_hatch_disables_systemd(self):
        """CI shards run in containers with no user manager; an explicit opt-out
        keeps the fallback reachable even where systemctl happens to exist."""
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_NO_SYSTEMD": "1"}), \
             patch.object(_mod.shutil, "which", return_value="/usr/bin/systemctl"):
            assert _mod._systemd_user_available() is False

    def test_unit_text_restarts_always_and_starts_at_boot(self):
        text = _mod._daemon_unit_text("/opt/nm/.venv/bin/python")
        assert "Restart=always" in text
        assert "WantedBy=default.target" in text          # start at boot, with linger
        assert "/opt/nm/.venv/bin/python -m neptune_memory.episode_index" in text
        assert "Type=simple" in text

    def test_unit_text_propagates_only_overrides_that_are_set(self):
        """The daemon defaults every path from $HOME, so an unset override must
        not be baked in as an empty Environment= line."""
        with patch.dict(os.environ, {"NEPTUNE_MEMORY_EPISODE_DIR": "/data/eps"}, clear=False):
            os.environ.pop("NEPTUNE_MEMORY_EPISODE_INDEX_PATH", None)
            text = _mod._daemon_unit_text("/usr/bin/python3")
        assert 'Environment="NEPTUNE_MEMORY_EPISODE_DIR=/data/eps"' in text
        assert "NEPTUNE_MEMORY_EPISODE_INDEX_PATH" not in text

    def test_install_unit_writes_reloads_and_enables(self, tmp_path):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch.object(_mod, "_systemd_user_available", return_value=True), \
             patch.object(_mod.subprocess, "run", side_effect=fake_run), \
             patch.dict(os.environ, {"XDG_CONFIG_HOME": str(tmp_path)}):
            assert _mod._install_daemon_unit("/usr/bin/python3") is True

        unit = tmp_path / "systemd" / "user" / "neptune-memory-episode-index.service"
        assert unit.is_file()
        assert "Restart=always" in unit.read_text()
        flat = [" ".join(c) for c in calls]
        assert any("daemon-reload" in c for c in flat)
        assert any("enable" in c and "--now" in c for c in flat), flat

    def _run_install(self, tmp_path, python, unit_text=None, linger_out="Linger=no"):
        unit = tmp_path / "systemd" / "user" / "neptune-memory-episode-index.service"
        if unit_text is not None:
            unit.parent.mkdir(parents=True, exist_ok=True)
            unit.write_text(unit_text)
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return MagicMock(returncode=0, stdout=linger_out if cmd[:2] == ["loginctl", "show-user"] else "",
                             stderr="")

        with patch.object(_mod, "_systemd_user_available", return_value=True), \
             patch.object(_mod.subprocess, "run", side_effect=fake_run), \
             patch.dict(os.environ, {"XDG_CONFIG_HOME": str(tmp_path)}):
            ok = _mod._install_daemon_unit(python)
        return ok, unit, [" ".join(c) for c in calls]

    def test_a_unit_another_live_checkout_owns_is_kept(self, tmp_path, capsys):
        """The unit is one per user, and a
        second checkout's setup rewrote ExecStart to its own venv and restarted
        the daemon. While the other checkout's interpreter exists the unit is
        left as is, with a note naming it."""
        # Both venv pythons are symlinks to one base interpreter, as venvs
        # make them: realpath must not make them the same checkout.
        base_py = tmp_path / "base" / "python3"
        base_py.parent.mkdir(parents=True)
        base_py.write_text("")
        other, here = (tmp_path / c / ".venv" / "bin" / "python" for c in ("a", "b"))
        for py in (other, here):
            py.parent.mkdir(parents=True)
            py.symlink_to(base_py)
        prior = _mod._daemon_unit_text(str(other))
        ok, unit, flat = self._run_install(tmp_path, str(here), prior)
        assert ok is True and unit.read_text() == prior
        # Left as is: nothing enabled, started, restarted or lingered.
        assert not any(c.startswith(("systemctl", "loginctl")) for c in flat), flat
        assert str(other) in capsys.readouterr().out

    def test_a_unit_whose_checkout_is_gone_is_repointed(self, tmp_path):
        """A gone interpreter (moved or deleted checkout) is repointed and
        restarted, as before."""
        prior = _mod._daemon_unit_text(str(tmp_path / "gone" / ".venv" / "bin" / "python"))
        here = str(tmp_path / "b" / ".venv" / "bin" / "python")
        ok, unit, flat = self._run_install(tmp_path, here, prior)
        assert ok is True and f"ExecStart={here} " in unit.read_text()
        assert any("restart" in c for c in flat), flat

    def test_enabling_linger_is_reported(self, tmp_path, capsys):
        """Enabling linger keeps every user unit running after
        logout; setup says it did, and how to undo it."""
        ok, _unit, flat = self._run_install(tmp_path, "/usr/bin/python3")
        assert ok is True and any(c == "loginctl enable-linger" for c in flat), flat
        assert "loginctl disable-linger" in capsys.readouterr().out

    def test_install_unit_is_idempotent(self, tmp_path):
        """CN-013: bin/setup is safe to re-run before every launch.

        Asserts the unit is not REWRITTEN on an unchanged second run — a
        substring count would also pass for an implementation that rewrites
        every time, and would break on a legitimate section name in a comment.
        """
        unit = tmp_path / "systemd" / "user" / "neptune-memory-episode-index.service"
        with patch.object(_mod, "_systemd_user_available", return_value=True), \
             patch.object(_mod.subprocess, "run",
                          return_value=MagicMock(returncode=0, stdout="", stderr="")), \
             patch.dict(os.environ, {"XDG_CONFIG_HOME": str(tmp_path)}):
            assert _mod._install_daemon_unit("/usr/bin/python3") is True
            first = unit.read_text()
            mtime = unit.stat().st_mtime_ns
            assert _mod._install_daemon_unit("/usr/bin/python3") is True
        assert unit.read_text() == first
        assert unit.stat().st_mtime_ns == mtime, "unchanged unit was rewritten"
        assert len([l for l in first.splitlines() if l.strip() == "[Service]"]) == 1

    def test_ensure_daemon_prefers_systemd(self):
        """When systemd manages it, setup must not also Popen a second copy."""
        with patch.object(_mod, "_health_check_daemon", side_effect=[False, True]), \
             patch.object(_mod, "_systemd_user_available", return_value=True), \
             patch.object(_mod, "_install_daemon_unit", return_value=True) as inst, \
             patch.object(_mod.subprocess, "Popen") as popen, \
             patch.object(_mod.os.path, "isfile", return_value=True):
            assert _mod._ensure_daemon() is True
        inst.assert_called_once()
        popen.assert_not_called()

    def test_ensure_daemon_falls_back_to_popen_without_systemd(self):
        with patch.object(_mod, "_health_check_daemon", side_effect=[False, True]), \
             patch.object(_mod, "_systemd_user_available", return_value=False), \
             patch.object(_mod, "_launchd_available", return_value=False), \
             patch.object(_mod.subprocess, "Popen",
                          return_value=MagicMock(poll=MagicMock(return_value=None))) as popen, \
             patch.object(_mod.os.path, "isfile", return_value=True), \
             patch.object(_mod.time, "sleep"):
            assert _mod._ensure_daemon() is True
        popen.assert_called_once()

    def test_ensure_daemon_falls_back_when_unit_install_fails(self):
        """A systemd failure must not leave the user with no daemon at all."""
        with patch.object(_mod, "_health_check_daemon", side_effect=[False, True]), \
             patch.object(_mod, "_systemd_user_available", return_value=True), \
             patch.object(_mod, "_launchd_available", return_value=False), \
             patch.object(_mod, "_install_daemon_unit", return_value=False), \
             patch.object(_mod.subprocess, "Popen",
                          return_value=MagicMock(poll=MagicMock(return_value=None))) as popen, \
             patch.object(_mod.os.path, "isfile", return_value=True), \
             patch.object(_mod.time, "sleep"):
            assert _mod._ensure_daemon() is True
        popen.assert_called_once()

    def test_already_running_still_reconciles_the_unit(self):
        """A healthy daemon must NOT skip unit reconciliation.

        Checking health first would install supervision only where the daemon is
        already down — never on the machines running one, which is the common
        case and precisely the machine that needs a keepalive. It would also
        leave a stale ExecStart path or Environment= line unrepaired forever.
        Only the Popen fallback is skipped when healthy.
        """
        with patch.object(_mod, "_health_check_daemon", return_value=True), \
             patch.object(_mod, "_systemd_user_available", return_value=True), \
             patch.object(_mod, "_install_daemon_unit", return_value=True) as inst, \
             patch.object(_mod.subprocess, "Popen") as popen, \
             patch.object(_mod.os.path, "isfile", return_value=True):
            assert _mod._ensure_daemon() is True
        inst.assert_called_once()
        popen.assert_not_called()

    def test_unit_bounds_the_restart_loop(self):
        """Restart=always with no bound respawns forever with no signal — as
        silent as being dead. StartLimit* must be in [Service]: systemd 219
        (Amazon Linux 2) ignores the modern [Unit] spelling."""
        text = _mod._daemon_unit_text("/usr/bin/python3")
        svc = text.split("[Service]", 1)[1].split("[Install]", 1)[0]
        assert "StartLimitInterval=" in svc
        assert "StartLimitBurst=" in svc

    def test_unit_does_not_send_query_text_to_the_journal(self):
        """uvicorn logs each request to stdout and a /search query string carries
        the user's search text. The journal is group-readable and the user cannot
        redact it, which would defeat the 0600/0700 discipline the rest of the
        local state follows."""
        text = _mod._daemon_unit_text("/usr/bin/python3")
        assert "StandardOutput=null" in text
        assert "StandardOutput=journal" not in text
        assert "StandardError=journal" in text    # tracebacks are still wanted

    def test_changed_unit_is_restarted_not_just_reloaded(self, tmp_path):
        """`enable --now` is a no-op on a running unit, so without an explicit
        restart a corrected ExecStart or Environment= takes effect only at boot."""
        calls = []

        def fake_run(cmd, **kw):
            calls.append(" ".join(cmd))
            return MagicMock(returncode=0, stdout="", stderr="")

        unit_dir = tmp_path / "systemd" / "user"
        unit_dir.mkdir(parents=True)
        (unit_dir / "neptune-memory-episode-index.service").write_text("stale content")

        with patch.object(_mod, "_systemd_user_available", return_value=True), \
             patch.object(_mod.subprocess, "run", side_effect=fake_run), \
             patch.dict(os.environ, {"XDG_CONFIG_HOME": str(tmp_path)}):
            assert _mod._install_daemon_unit("/usr/bin/python3") is True
        assert any("restart" in c for c in calls), calls

    def test_unchanged_unit_is_not_restarted(self, tmp_path):
        """Re-running setup on an unchanged unit must not bounce the daemon and
        drop the socket mid-search (CN-013)."""
        calls = []

        def fake_run(cmd, **kw):
            calls.append(" ".join(cmd))
            return MagicMock(returncode=0, stdout="", stderr="")

        unit_dir = tmp_path / "systemd" / "user"
        unit_dir.mkdir(parents=True)
        (unit_dir / "neptune-memory-episode-index.service").write_text(
            _mod._daemon_unit_text("/usr/bin/python3"))

        with patch.object(_mod, "_systemd_user_available", return_value=True), \
             patch.object(_mod.subprocess, "run", side_effect=fake_run), \
             patch.dict(os.environ, {"XDG_CONFIG_HOME": str(tmp_path)}):
            assert _mod._install_daemon_unit("/usr/bin/python3") is True
        assert not any("restart" in c for c in calls), calls

    def test_rendered_unit_is_valid_to_systemd(self, tmp_path):
        """The only check that catches a directive systemd silently ignores —
        which is how StartLimit* in the wrong section slips through."""
        import shutil as _sh
        import subprocess as _sp
        if not _sh.which("systemd-analyze"):
            pytest.skip("systemd-analyze not available")
        unit = tmp_path / "neptune-memory-episode-index.service"
        unit.write_text(_mod._daemon_unit_text("/bin/true"))
        r = _sp.run(["systemd-analyze", "verify", str(unit)],
                    capture_output=True, text=True, timeout=30)
        complaints = [l for l in (r.stderr + r.stdout).splitlines() if unit.name in l]
        assert not complaints, complaints


class TestHealthPollWindow:
    """The success poll has to outlast one restart cycle."""

    def test_poll_window_exceeds_restart_backoff(self):
        """At RestartSec=5 a daemon that dies on its first start is not relaunched
        for 5s. A 3s poll reported "enabled but not healthy" for a unit whose
        supervision was working, so setup exited non-zero on a healthy install."""
        window = _mod._DAEMON_POLL_STEPS * _mod._DAEMON_POLL_STEP
        assert window > _mod._DAEMON_RESTART_SEC, (
            f"poll window {window}s <= RestartSec {_mod._DAEMON_RESTART_SEC}s")

    def test_rendered_unit_uses_the_same_backoff_constant(self):
        """The unit text and the poll must not drift apart — that drift is the bug."""
        unit = _mod._daemon_unit_text("/opt/venv/bin/python3")
        assert f"RestartSec={_mod._DAEMON_RESTART_SEC}" in unit

    def test_supervised_poll_survives_a_late_first_start(self):
        """Health only comes up after the restart, i.e. beyond the old 3s window."""
        calls = {"n": 0}
        late = int(_mod._DAEMON_RESTART_SEC / _mod._DAEMON_POLL_STEP) + 1

        def _health():
            calls["n"] += 1
            return calls["n"] >= late

        with patch.object(_mod, "_health_check_daemon", side_effect=_health), \
             patch.object(_mod, "_systemd_user_available", return_value=True), \
             patch.object(_mod, "_install_daemon_unit", return_value=True), \
             patch.object(_mod.os.path, "isfile", return_value=True), \
             patch.object(_mod.time, "sleep"), \
             patch.object(_mod, "info"), patch.object(_mod, "warn") as mock_warn:
            assert _mod._ensure_daemon() is True
        mock_warn.assert_not_called()



class TestLaunchdAgent:
    """macOS has no systemd; the LaunchAgent is the unit's twin."""

    def test_not_available_off_darwin(self, monkeypatch):
        monkeypatch.setattr(_mod.sys, "platform", "linux")
        assert _mod._launchd_available() is False

    def test_escape_hatch(self, monkeypatch):
        monkeypatch.setattr(_mod.sys, "platform", "darwin")
        monkeypatch.setenv("NEPTUNE_MEMORY_NO_LAUNCHD", "1")
        assert _mod._launchd_available() is False

    def test_available_on_darwin_with_launchctl(self, monkeypatch):
        monkeypatch.setattr(_mod.sys, "platform", "darwin")
        monkeypatch.delenv("NEPTUNE_MEMORY_NO_LAUNCHD", raising=False)
        monkeypatch.setattr(_mod.shutil, "which", lambda n: "/bin/launchctl" if n == "launchctl" else None)
        assert _mod._launchd_available() is True

    def test_plist_restarts_on_crash_only_and_captures_stderr_only(self, monkeypatch):
        import plistlib
        for k in _mod._DAEMON_UNIT_ENV:  # the caller's shell may set them
            monkeypatch.delenv(k, raising=False)
        doc = plistlib.loads(_mod._daemon_agent_text("/v/bin/python").encode())
        assert doc["ProgramArguments"] == ["/v/bin/python", "-m", "neptune_memory.episode_index"]
        assert doc["RunAtLoad"] is True
        assert doc["KeepAlive"] == {"SuccessfulExit": False}, "a clean SIGTERM exit must stay stopped"
        assert doc["ThrottleInterval"] == _mod._DAEMON_RESTART_SEC
        assert doc["StandardErrorPath"].endswith("episode-index.log")
        # launchd has no StartLimitBurst; the daemon budgets
        # itself, armed only under launchd via this env key.
        assert doc["EnvironmentVariables"]["NEPTUNE_MEMORY_START_BUDGET"] == "1"
        assert "StandardOutPath" not in doc, "request logs carry search text"
        assert set(doc["EnvironmentVariables"]) == {"NEPTUNE_MEMORY_START_BUDGET"}, "no user env → only the budget gate"

    def test_plist_propagates_only_set_overrides(self, monkeypatch):
        import plistlib
        for k in _mod._DAEMON_UNIT_ENV:  # the caller's shell may set them
            monkeypatch.delenv(k, raising=False)
        monkeypatch.setenv("NEPTUNE_MEMORY_EPISODE_DIR", "/e")
        doc = plistlib.loads(_mod._daemon_agent_text("/v/bin/python").encode())
        assert doc["EnvironmentVariables"] == {"NEPTUNE_MEMORY_EPISODE_DIR": "/e", "NEPTUNE_MEMORY_START_BUDGET": "1"}

    def test_ensure_daemon_prefers_launchd_when_no_systemd(self):
        with patch("os.path.isfile", return_value=True), \
             patch.object(_mod, "_systemd_user_available", return_value=False), \
             patch.object(_mod, "_launchd_available", return_value=True), \
             patch.object(_mod, "_install_daemon_agent", return_value=True) as agent, \
             patch.object(_mod, "_install_daemon_unit") as unit, \
             patch.object(_mod, "_health_check_daemon", return_value=True), \
             patch("subprocess.Popen") as popen:
            assert _mod._ensure_daemon() is True
            agent.assert_called_once()
            unit.assert_not_called()
            popen.assert_not_called()

    def test_install_agent_writes_bootstraps_and_reconciles(self, tmp_path, monkeypatch):
        monkeypatch.setattr(_mod, "_launchd_available", lambda: True)
        monkeypatch.setattr(_mod, "_daemon_agent_path", lambda: str(tmp_path / "LaunchAgents" / "x.plist"))
        monkeypatch.setattr(_mod, "_daemon_agent_log", lambda: str(tmp_path / "Logs" / "e.log"))
        monkeypatch.setattr(_mod.os, "getuid", lambda: 501)
        calls = []
        state = {"loaded": False}  # model launchd: bootstrap loads, bootout unloads

        def fake_run(argv, **kw):
            calls.append(argv)
            m = MagicMock(stdout="", stderr="")
            verb = argv[1]
            if verb == "print":
                m.returncode = 0 if state["loaded"] else 1
            elif verb == "bootstrap":
                state["loaded"] = True
                m.returncode = 0
            elif verb == "bootout":
                state["loaded"] = False
                m.returncode = 0
            else:
                m.returncode = 0
            return m

        monkeypatch.setattr(_mod.subprocess, "run", fake_run)
        assert _mod._install_daemon_agent("/v/bin/python") is True
        assert (tmp_path / "LaunchAgents" / "x.plist").exists()
        assert ["launchctl", "bootstrap", "gui/501", str(tmp_path / "LaunchAgents" / "x.plist")] in calls
        assert not any(a[1] == "bootout" for a in calls), "first install boots nothing out"
        # second run, changed interpreter, agent still loaded → bootout then bootstrap
        calls.clear()
        assert _mod._install_daemon_agent("/other/python") is True
        assert any(a[1] == "bootout" for a in calls)
        assert any(a[1] == "bootstrap" for a in calls)

    def test_an_agent_another_live_checkout_owns_is_kept(self, tmp_path, monkeypatch, capsys):
        """As for the systemd unit, an agent
        whose interpreter is another checkout's (still there) is not
        rewritten, booted out or bootstrapped by a second checkout's setup,
        loaded or not."""
        plist = tmp_path / "LaunchAgents" / "x.plist"
        monkeypatch.setattr(_mod, "_launchd_available", lambda: True)
        monkeypatch.setattr(_mod, "_daemon_agent_path", lambda: str(plist))
        monkeypatch.setattr(_mod, "_daemon_agent_log", lambda: str(tmp_path / "Logs" / "e.log"))
        monkeypatch.setattr(_mod.os, "getuid", lambda: 501)
        other = tmp_path / "a" / ".venv" / "bin" / "python"
        other.parent.mkdir(parents=True)
        other.write_text("")
        plist.parent.mkdir(parents=True)
        prior = _mod._daemon_agent_text(str(other))
        plist.write_text(prior)
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv)
            return MagicMock(returncode=1, stdout="", stderr="")  # not loaded: still no bootstrap

        monkeypatch.setattr(_mod.subprocess, "run", fake_run)
        assert _mod._install_daemon_agent(str(tmp_path / "b" / ".venv" / "bin" / "python")) is True
        assert plist.read_text() == prior
        assert not calls, calls
        assert str(other) in capsys.readouterr().out

    def test_reconcile_when_loaded_but_plist_absent_on_disk(self, tmp_path, monkeypatch):
        """plist removed from disk while the agent stays
        loaded. A fresh plist is written; because something IS loaded, the
        reconcile must bootout+bootstrap so the new definition actually takes,
        instead of skipping bootstrap on a non-zero-return heuristic."""
        monkeypatch.setattr(_mod, "_launchd_available", lambda: True)
        monkeypatch.setattr(_mod, "_daemon_agent_path", lambda: str(tmp_path / "LaunchAgents" / "x.plist"))
        monkeypatch.setattr(_mod, "_daemon_agent_log", lambda: str(tmp_path / "Logs" / "e.log"))
        monkeypatch.setattr(_mod.os, "getuid", lambda: 501)
        calls = []
        state = {"loaded": True}  # loaded from a prior session; disk file absent

        def fake_run(argv, **kw):
            calls.append(argv)
            m = MagicMock(stdout="", stderr="", returncode=0)
            verb = argv[1]
            if verb == "print":
                m.returncode = 0 if state["loaded"] else 1
            elif verb == "bootstrap":
                state["loaded"] = True
            elif verb == "bootout":
                state["loaded"] = False
            return m

        monkeypatch.setattr(_mod.subprocess, "run", fake_run)
        # No plist on disk → existing is None, changed is True, but target IS loaded.
        assert _mod._install_daemon_agent("/v/bin/python") is True
        assert any(a[1] == "bootout" for a in calls), "stale loaded agent must be booted out"
        assert any(a[1] == "bootstrap" for a in calls), "new plist must be bootstrapped"

    def _loaded_unchanged(self, tmp_path, monkeypatch, healthy, kickstart_rc=0):
        """Harness: the rendered plist is already on disk (unchanged) and the
        agent is loaded. Returns (result, launchctl verbs seen)."""
        monkeypatch.setattr(_mod, "_launchd_available", lambda: True)
        agent_path = tmp_path / "LaunchAgents" / "x.plist"
        monkeypatch.setattr(_mod, "_daemon_agent_path", lambda: str(agent_path))
        monkeypatch.setattr(_mod, "_daemon_agent_log", lambda: str(tmp_path / "Logs" / "e.log"))
        monkeypatch.setattr(_mod.os, "getuid", lambda: 501)
        monkeypatch.setattr(_mod, "_health_check_daemon", lambda: healthy)
        agent_path.parent.mkdir(parents=True, exist_ok=True)
        agent_path.write_text(_mod._daemon_agent_text("/v/bin/python"), encoding="utf-8")
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv)
            m = MagicMock(stdout="", stderr="kickstart: boom", returncode=0)
            if argv[1] == "kickstart":
                m.returncode = kickstart_rc
            return m  # print → rc 0 → loaded

        monkeypatch.setattr(_mod.subprocess, "run", fake_run)
        self._calls = calls
        return _mod._install_daemon_agent("/v/bin/python"), [a[1] for a in calls]

    def test_loaded_unchanged_but_stopped_agent_is_kickstarted(self, tmp_path, monkeypatch):
        """a daemon stopped by its own start budget exits 0,
        which SuccessfulExit=false leaves loaded-but-stopped. With the plist
        unchanged the reload decision is a no-op, so "re-run bin/setup" would
        never restart it. bin/setup must kickstart a loaded, unchanged, not-
        serving agent (-k so a wedged instance is replaced, not doubled)."""
        ok, verbs = self._loaded_unchanged(tmp_path, monkeypatch, healthy=False)
        assert ok is True
        assert verbs.count("kickstart") == 1 and "bootout" not in verbs and "bootstrap" not in verbs
        ks = next(a for a in self._calls if a[1] == "kickstart")
        assert ks == ["launchctl", "kickstart", "-k", f"gui/501/{_mod._DAEMON_AGENT_LABEL}"], ks

    def test_loaded_unchanged_healthy_agent_is_left_alone(self, tmp_path, monkeypatch):
        ok, verbs = self._loaded_unchanged(tmp_path, monkeypatch, healthy=True)
        assert ok is True
        assert verbs == ["print"], verbs

    def test_failed_kickstart_is_reported_not_hidden(self, tmp_path, monkeypatch):
        ok, verbs = self._loaded_unchanged(tmp_path, monkeypatch, healthy=False, kickstart_rc=1)
        assert ok is False and "kickstart" in verbs

    def test_failed_bootstrap_restores_prior_agent(self, tmp_path, monkeypatch):
        """a changed plist whose bootstrap FAILS must not
        leave the daemon unsupervised. The prior definition is re-bootstrapped."""
        monkeypatch.setattr(_mod, "_launchd_available", lambda: True)
        agent_path = tmp_path / "LaunchAgents" / "x.plist"
        monkeypatch.setattr(_mod, "_daemon_agent_path", lambda: str(agent_path))
        monkeypatch.setattr(_mod, "_daemon_agent_log", lambda: str(tmp_path / "Logs" / "e.log"))
        monkeypatch.setattr(_mod.os, "getuid", lambda: 501)
        # Seed a prior on-disk plist so `existing` is populated and differs.
        agent_path.parent.mkdir(parents=True, exist_ok=True)
        agent_path.write_text("PRIOR-PLIST", encoding="utf-8")
        calls = []
        # bootstrap fails for the NEW plist (call it once), succeeds for the restore.
        bootstrap_seen = {"n": 0}

        def fake_run(argv, **kw):
            calls.append(list(argv))
            m = MagicMock(stdout="", stderr="boom", returncode=0)
            verb = argv[1]
            if verb == "print":
                m.returncode = 0  # something is loaded
            elif verb == "bootstrap":
                bootstrap_seen["n"] += 1
                m.returncode = 1 if bootstrap_seen["n"] == 1 else 0  # first fails, restore succeeds
            return m

        monkeypatch.setattr(_mod.subprocess, "run", fake_run)
        with patch.object(_mod, "warn") as mock_warn:
            result = _mod._install_daemon_agent("/v/bin/python")
        assert result is True, "recovery re-bootstrapped a supervisor: something IS loaded"
        # It attempted a restore bootstrap after the first failed, and the prior
        # plist content was rewritten to disk.
        assert bootstrap_seen["n"] >= 2, "prior definition must be re-bootstrapped on failure"
        assert agent_path.read_text(encoding="utf-8") == "PRIOR-PLIST", "prior plist restored on disk"
        msgs = " | ".join(str(c.args[0]) for c in mock_warn.call_args_list)
        assert "re-bootstrapped a LaunchAgent after a failed reconcile (prior definition)" in msgs
        assert "could not recover" not in msgs

    def test_failed_bootstrap_recovers_when_no_prior_plist(self, tmp_path, monkeypatch):
        """The loaded-but-plist-absent case. The agent is
        loaded but no plist exists on disk (existing is None), so there is no
        prior content to restore. A failed bootstrap must still recover by
        re-bootstrapping the just-written plist — not leave the formerly-healthy
        agent stranded with nothing loaded."""
        monkeypatch.setattr(_mod, "_launchd_available", lambda: True)
        agent_path = tmp_path / "LaunchAgents" / "x.plist"
        monkeypatch.setattr(_mod, "_daemon_agent_path", lambda: str(agent_path))
        monkeypatch.setattr(_mod, "_daemon_agent_log", lambda: str(tmp_path / "Logs" / "e.log"))
        monkeypatch.setattr(_mod.os, "getuid", lambda: 501)
        # No plist on disk (existing is None) but the agent IS loaded.
        bootstrap_argv = []

        def fake_run(argv, **kw):
            m = MagicMock(stdout="", stderr="boom", returncode=0)
            verb = argv[1]
            if verb == "print":
                m.returncode = 0  # loaded
            elif verb == "bootstrap":
                bootstrap_argv.append(list(argv))
                m.returncode = 1 if len(bootstrap_argv) == 1 else 0  # first fails, recovery ok
            return m

        monkeypatch.setattr(_mod.subprocess, "run", fake_run)
        with patch.object(_mod, "warn") as mock_warn:
            result = _mod._install_daemon_agent("/v/bin/python")
        assert result is True, "recovery re-bootstrapped a supervisor: something IS loaded"
        # Recovery must re-bootstrap even with no prior content — the new plist
        # (now on disk) is re-bootstrapped so nothing is left unsupervised.
        assert len(bootstrap_argv) >= 2, "must re-bootstrap the new plist when no prior exists"
        assert agent_path.exists(), "the new plist remains on disk for the recovery bootstrap"
        msgs = " | ".join(str(c.args[0]) for c in mock_warn.call_args_list)
        assert "re-bootstrapped a LaunchAgent after a failed reconcile (the new plist)" in msgs

    def test_failed_recovery_is_reported_not_claimed(self, tmp_path, monkeypatch):
        """when the RECOVERY bootstrap also fails, nothing
        is loaded — and the log must say so, not claim "re-bootstrapped". That
        message was previously emitted unconditionally, misreporting the exact
        stranded state the recovery block exists to prevent."""
        monkeypatch.setattr(_mod, "_launchd_available", lambda: True)
        agent_path = tmp_path / "LaunchAgents" / "x.plist"
        monkeypatch.setattr(_mod, "_daemon_agent_path", lambda: str(agent_path))
        monkeypatch.setattr(_mod, "_daemon_agent_log", lambda: str(tmp_path / "Logs" / "e.log"))
        monkeypatch.setattr(_mod.os, "getuid", lambda: 501)
        agent_path.parent.mkdir(parents=True, exist_ok=True)
        agent_path.write_text("PRIOR-PLIST", encoding="utf-8")
        bootstraps = []

        def fake_run(argv, **kw):
            m = MagicMock(stdout="", stderr="still broken", returncode=0)
            verb = argv[1]
            if verb == "print":
                m.returncode = 0
            elif verb == "bootstrap":
                bootstraps.append(list(argv))
                m.returncode = 1  # EVERY bootstrap fails, including the recovery
            return m

        monkeypatch.setattr(_mod.subprocess, "run", fake_run)
        with patch.object(_mod, "warn") as mock_warn:
            assert _mod._install_daemon_agent("/v/bin/python") is False
        assert len(bootstraps) == 2, "new plist, then the recovery attempt"
        msgs = " | ".join(str(c.args[0]) for c in mock_warn.call_args_list)
        assert "re-bootstrapped" not in msgs, "must not claim a recovery that failed"
        assert "could not recover the LaunchAgent after a failed reconcile (prior definition)" in msgs
        assert "manual intervention needed" in msgs
        assert "still broken" in msgs, "the recovery bootstrap's stderr is surfaced"

    def test_timed_out_recovery_is_reported_as_stranded(self, tmp_path, monkeypatch):
        """A recovery bootstrap that raises TimeoutExpired escaped the
        inner `except OSError` and surfaced as the generic 'Could not install'
        — losing the 'nothing is loaded, manual intervention' diagnostic."""
        monkeypatch.setattr(_mod, "_launchd_available", lambda: True)
        agent_path = tmp_path / "LaunchAgents" / "x.plist"
        monkeypatch.setattr(_mod, "_daemon_agent_path", lambda: str(agent_path))
        monkeypatch.setattr(_mod, "_daemon_agent_log", lambda: str(tmp_path / "Logs" / "e.log"))
        monkeypatch.setattr(_mod.os, "getuid", lambda: 501)
        agent_path.parent.mkdir(parents=True, exist_ok=True)
        agent_path.write_text("PRIOR-PLIST", encoding="utf-8")
        n = {"bootstrap": 0}

        def fake_run(argv, **kw):
            m = MagicMock(stdout="", stderr="boom", returncode=0)
            if argv[1] == "bootstrap":
                n["bootstrap"] += 1
                if n["bootstrap"] == 1:
                    m.returncode = 1
                else:
                    raise _mod.subprocess.TimeoutExpired(argv, 30)
            return m

        monkeypatch.setattr(_mod.subprocess, "run", fake_run)
        with patch.object(_mod, "warn") as mock_warn:
            assert _mod._install_daemon_agent("/v/bin/python") is False, "recovery ALSO failed: nothing is loaded"
        msgs = " | ".join(str(c.args[0]) for c in mock_warn.call_args_list)
        assert "could not recover the LaunchAgent after a failed reconcile (prior definition)" in msgs
        assert "manual intervention needed" in msgs
        assert "Could not install" not in msgs, "must not fall through to the generic catch"

    def test_primary_bootstrap_timeout_reaches_recovery(self, tmp_path, monkeypatch):
        """A TimeoutExpired from the PRIMARY bootstrap (after bootout
        has already removed the healthy agent) escaped to the generic catch,
        skipping the restore-prior-definition recovery entirely."""
        monkeypatch.setattr(_mod, "_launchd_available", lambda: True)
        agent_path = tmp_path / "LaunchAgents" / "x.plist"
        monkeypatch.setattr(_mod, "_daemon_agent_path", lambda: str(agent_path))
        monkeypatch.setattr(_mod, "_daemon_agent_log", lambda: str(tmp_path / "Logs" / "e.log"))
        monkeypatch.setattr(_mod.os, "getuid", lambda: 501)
        agent_path.parent.mkdir(parents=True, exist_ok=True)
        agent_path.write_text("PRIOR-PLIST", encoding="utf-8")
        n = {"bootstrap": 0}

        def fake_run(argv, **kw):
            m = MagicMock(stdout="", stderr="", returncode=0)
            if argv[1] == "bootstrap":
                n["bootstrap"] += 1
                if n["bootstrap"] == 1:
                    raise _mod.subprocess.TimeoutExpired(argv, 30)  # primary hangs
            return m  # recovery succeeds

        monkeypatch.setattr(_mod.subprocess, "run", fake_run)
        with patch.object(_mod, "warn") as mock_warn:
            assert _mod._install_daemon_agent("/v/bin/python") is True, "recovery left a supervisor loaded"
        msgs = " | ".join(str(c.args[0]) for c in mock_warn.call_args_list)
        assert n["bootstrap"] == 2, "recovery bootstrap must run after the primary timed out"
        assert "TimeoutExpired" in msgs
        assert "re-bootstrapped a LaunchAgent after a failed reconcile (prior definition)" in msgs
        assert "Could not install" not in msgs
        assert agent_path.read_text(encoding="utf-8") == "PRIOR-PLIST"

    def test_bootout_timeout_reaches_recovery(self, tmp_path, monkeypatch):
        """the bootout that removes the healthy agent sat
        OUTSIDE the guarded region, so a hung bootout escaped to the generic
        catch and skipped recovery even though the agent may already be torn
        down. It now routes to the same recovery as a failed bootstrap."""
        monkeypatch.setattr(_mod, "_launchd_available", lambda: True)
        agent_path = tmp_path / "LaunchAgents" / "x.plist"
        monkeypatch.setattr(_mod, "_daemon_agent_path", lambda: str(agent_path))
        monkeypatch.setattr(_mod, "_daemon_agent_log", lambda: str(tmp_path / "Logs" / "e.log"))
        monkeypatch.setattr(_mod.os, "getuid", lambda: 501)
        agent_path.parent.mkdir(parents=True, exist_ok=True)
        agent_path.write_text("PRIOR-PLIST", encoding="utf-8")
        n = {"bootstrap": 0, "bootout": 0}

        def fake_run(argv, **kw):
            m = MagicMock(stdout="", stderr="", returncode=0)
            if argv[1] == "bootout":
                n["bootout"] += 1
                raise _mod.subprocess.TimeoutExpired(argv, 30)  # bootout hangs
            if argv[1] == "bootstrap":
                n["bootstrap"] += 1
            return m

        monkeypatch.setattr(_mod.subprocess, "run", fake_run)
        with patch.object(_mod, "warn") as mock_warn:
            assert _mod._install_daemon_agent("/v/bin/python") is True, "recovery left a supervisor loaded"
        msgs = " | ".join(str(c.args[0]) for c in mock_warn.call_args_list)
        assert n["bootout"] == 1
        assert n["bootstrap"] == 1, "recovery bootstrap must run after the bootout timed out"
        assert "TimeoutExpired" in msgs
        assert "re-bootstrapped a LaunchAgent after a failed reconcile (prior definition)" in msgs
        assert "Could not install" not in msgs
        assert agent_path.read_text(encoding="utf-8") == "PRIOR-PLIST"

    def test_daemon_ps_fallback_uses_ww_to_avoid_truncation(self):
        """daemon.py: macOS ps truncates the command column to ~80
        cols under capture_output, cutting a long .venv path off before
        'neptune_memory.episode_index'. The ps fallback must pass -ww."""
        from neptune_memory.episode_index import daemon as _daemon
        seen = {}

        def fake_ps(argv):
            seen["argv"] = argv
            return MagicMock(returncode=0,
                             stdout="/very/long/.venv/bin/python -m neptune_memory.episode_index\n")
        # force the ps path with a non-existent proc_root
        assert _daemon._pid_is_daemon(123, proc_root="/no/such/proc", ps_run=fake_ps) is True
        assert "-ww" in seen["argv"], f"ps must use -ww, got {seen['argv']}"



def _python_shim(path):
    """An exec shim for THIS interpreter, not a symlink: a relocatable
    interpreter (such as a package-build CPython runtime) resolves its real/ binary
    relative to the path it was invoked by, so a symlink elsewhere fails
    with "error while loading shared libraries"."""
    path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    path.chmod(0o755)


class TestWorkerInstallLaunchAgent:
    """bin/worker-install's macOS path, EXECUTED — not a re-typed plist dict.

    `uname` and `launchctl` are shimmed on PATH (uname → Darwin; launchctl logs
    every call and fails `bootstrap` on demand), HOME is a tmp dir so the plist
    lands under it, and the real script runs end to end. The PATH holds ONLY
    the shims plus symlinks to the coreutils the script needs — so `crontab`
    and `flock` are absent, which is exactly the macOS shape (finding: the
    crontab precheck must not gate the launchd path, and the lock must work
    without flock).
    """

    SCRIPT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "bin", "worker-install"))
    LABEL = "com.amazon.neptune-memory.worker-supervisor"
    _REPO_LOCK = __import__("threading").Lock()
    NEEDED = ("bash", "python3", "mkdir", "cp", "mv", "fuser", "mktemp", "id", "dirname", "cat",
              "rm", "chmod", "sleep", "grep", "sed", "date", "env")

    def _fakebin(self, tmp_path, *, fail_bootstrap_times=0, loaded=False, with_crontab=False,
                 without=()):
        import shutil
        import stat
        fb = tmp_path / "fakebin"
        fb.mkdir(parents=True)
        for name in self.NEEDED:
            if name in without:
                continue
            # python3 must be THIS interpreter (>=3.10): the script's status
            # helper imports neptune_memory.dispatch, and a stray older
            # python3 on PATH would fail on its annotations.
            if name == "python3":
                if not (fb / name).exists():
                    _python_shim(fb / name)
                continue
            real = shutil.which(name)
            if real and not (fb / name).exists():
                os.symlink(real, fb / name)
        (fb / "uname").write_text("#!/usr/bin/env bash\necho Darwin\n")
        log = tmp_path / "launchctl.log"
        (fb / "launchctl").write_text(f"""#!/usr/bin/env bash
echo "$*" >> "{log}"
case "$1" in
  bootstrap)
    n=$(grep -c '^bootstrap ' "{log}")
    if [ "$n" -le {fail_bootstrap_times} ]; then echo "Bootstrap failed: 5: Input/output error" >&2; exit 5; fi
    exit 0 ;;
  print) exit {0 if loaded else 113} ;;
  *) exit 0 ;;
esac
""")
        if with_crontab:
            (fb / "crontab").write_text(f"#!/usr/bin/env bash\ntouch \"{tmp_path}/crontab-was-called\"\nexit 0\n")
        for f in fb.iterdir():
            if not f.is_symlink():
                f.chmod(f.stat().st_mode | stat.S_IXUSR)
        return fb, log

    def _repo(self, tmp_path, with_venv=False):
        """A sandboxed checkout for the script to run FROM. bin/worker-install
        derives REPO_DIR from its own location and looks for
        $REPO_DIR/.venv/bin/python there — so running the real checkout's
        script leaks that checkout's .venv into every test (rev 5 on
        a Mac: two tests assumed a venv-less checkout and failed on any host
        with one). Copy bin/ into a fresh root; only tests that ask get a
        .venv. neptune_memory is linked in so the status path's
        `sys.path.insert(0, REPO_DIR)` import still resolves."""
        import shutil
        repo = tmp_path / "repo"
        # test_concurrent_installs_serialize calls _run from four threads at
        # once; the sandbox must be built exactly once.
        with self._REPO_LOCK:
            if not repo.exists():
                (repo / "bin").mkdir(parents=True)
                src_bin = os.path.dirname(self.SCRIPT)
                for name in ("worker-install", "worker-supervisor"):
                    shutil.copy(os.path.join(src_bin, name), repo / "bin" / name)
                os.symlink(os.path.join(os.path.dirname(src_bin), "neptune_memory"),
                           repo / "neptune_memory")
            if with_venv and not (repo / ".venv").exists():
                (repo / ".venv" / "bin").mkdir(parents=True)
                _python_shim(repo / ".venv" / "bin" / "python")
        return repo

    def _run(self, tmp_path, fb, *args, extra_env=None, with_venv=False):
        repo = self._repo(tmp_path, with_venv=with_venv)
        env = {
            "PATH": str(fb),
            "HOME": str(tmp_path / "home"),
            "XDG_RUNTIME_DIR": str(tmp_path / "run"),
            "NEPTUNE_GRAPH_ID": "g-test1234",
        }
        env.update(extra_env or {})
        (tmp_path / "home").mkdir(exist_ok=True)
        (tmp_path / "run").mkdir(exist_ok=True)
        return subprocess.run(["bash", str(repo / "bin" / "worker-install"), *args], env=env,
                              capture_output=True, text=True, timeout=60)

    def _plist(self, tmp_path):
        import plistlib
        return plistlib.loads((tmp_path / "home" / "Library" / "LaunchAgents" / f"{self.LABEL}.plist").read_bytes())

    def test_install_renders_absolute_arg0_and_bootstraps(self, tmp_path):
        """launchd does not PATH-resolve arg0."""
        fb, log = self._fakebin(tmp_path)
        r = self._run(tmp_path, fb, "install")
        assert r.returncode == 0, r.stderr
        doc = self._plist(tmp_path)
        arg0 = doc["ProgramArguments"][0]
        # The sandboxed repo root has no .venv, so arg0 is the PATH python3 —
        # the fake bin's, resolved absolute. (The sibling test below covers
        # the .venv-preferred case; the two used to contradict on a host
        # whose real checkout had a .venv.)
        assert arg0 == str(fb / "python3"), arg0
        assert doc["ProgramArguments"][1:3] == [str(self._repo(tmp_path) / "bin" / "worker-supervisor"), "--ensure-running"]
        assert doc["StartInterval"] == 60 and doc["RunAtLoad"] is True
        assert "bootstrap gui/" in log.read_text()
        assert "✓ LaunchAgent installed" in r.stdout

    def test_install_arg0_prefers_the_checkout_venv_python(self, tmp_path):
        """strands-agents lives in
        the checkout venv, so the LaunchAgent must run .venv/bin/python, not a
        PATH python3 — same rule as the Linux cron line. The sandboxed repo
        root gets a .venv only here."""
        repo = self._repo(tmp_path, with_venv=True)
        fb, log = self._fakebin(tmp_path)
        r = self._run(tmp_path, fb, "install", with_venv=True)
        assert r.returncode == 0, r.stderr
        doc = self._plist(tmp_path)
        assert doc["ProgramArguments"][0] == str(repo / ".venv" / "bin" / "python"), doc["ProgramArguments"]
        assert doc["ProgramArguments"][1] == str(repo / "bin" / "worker-supervisor")

    def test_missing_python3_reaches_the_friendly_error(self, tmp_path):
        """under `set -e`, `PYTHON_BIN="$(command -v python3)"`
        aborted the script on a missing python3, so the `if [ -z ]` message was
        dead code. With `|| true` the message is what the user actually sees."""
        fb, log = self._fakebin(tmp_path, without=("python3",))
        r = self._run(tmp_path, fb, "install")
        assert r.returncode == 1
        assert "python3 not found on PATH" in r.stderr, r.stderr
        assert not log.exists(), "must fail before touching launchctl"

    def _dispatch_root(self, tmp_path, graph="g-test1234"):
        # Mirrors neptune_memory.dispatch._dispatch_root: Path.home()/.local/share/...,
        # and _run() already sandboxes HOME to tmp_path/home.
        return tmp_path / "home" / ".local" / "share" / "neptune-memory" / "dispatch" / graph

    def test_status_reports_active_workers_from_dispatch_pids(self, tmp_path):
        """Status read runstate.json, which nothing writes any more
        (CHANGELOG: replaced by dispatch queue PID files) — the count could
        never appear in real use. It now counts the dispatch queue's pids/."""
        fb, _ = self._fakebin(tmp_path, loaded=True)
        root = self._dispatch_root(tmp_path)
        (root / "pids").mkdir(parents=True)
        for k in range(3):
            (root / "pids" / f"dGFza0FiY{k}.{1000 + k}").write_text("0")
        (root / "pending").mkdir()
        (root / "pending" / "dGFza1o").write_text("")
        r = self._run(tmp_path, fb, "status")
        assert r.returncode == 0, r.stderr
        assert "Active workers: 3" in r.stdout, r.stdout
        assert "Pending tasks: 1" in r.stdout
        assert "Supervisor: not running" in r.stdout, "no lock file -> no supervisor"
        src = open(self.SCRIPT, encoding="utf-8").read()
        assert "json.load(open(" not in src and "supervisor.pid" not in src, \
            "status must not read the retired runstate.json / supervisor.pid files"

    def test_status_detects_a_live_supervisor_lock(self, tmp_path):
        """Supervisor liveness is the flock on supervisor.lock, not a pid file."""
        import fcntl
        fb, _ = self._fakebin(tmp_path, loaded=True)
        root = self._dispatch_root(tmp_path)
        root.mkdir(parents=True)
        lock = root / "supervisor.lock"
        fh = open(lock, "a")
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)  # this test process holds it
        try:
            r = self._run(tmp_path, fb, "status")
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN); fh.close()
        assert r.returncode == 0, r.stderr
        assert "Supervisor: running" in r.stdout, r.stdout
        r2 = self._run(tmp_path, fb, "status")
        assert "Supervisor: not running" in r2.stdout, "released lock -> not running"

    def _lock_file(self, tmp_path):
        return tmp_path / "run" / "neptune-memory" / "crontab.lock"

    def test_install_does_not_need_crontab_or_flock(self, tmp_path):
        """The PATH in these tests has neither `crontab` nor `flock`. The
        crontab precheck used to run BEFORE the platform decision and exit 1 —
        the launchd path must not depend on cron being installed, and without
        flock(1) the lock is taken via python fcntl.flock on the same fd, not
        skipped."""
        fb, _ = self._fakebin(tmp_path)
        r = self._run(tmp_path, fb, "install")
        assert r.returncode == 0, r.stderr
        assert "crontab not found" not in r.stderr
        assert "proceeding without" not in r.stderr, "no-lock fallback must be gone"
        assert self._lock_file(tmp_path).exists(), "the lock file was created (fd 9)"

    def test_install_refuses_while_lock_is_held(self, tmp_path):
        """A LIVE holder (this test process, via fcntl.flock) must make the
        install refuse within its 10s budget and touch nothing — that is the
        race the lock exists to prevent."""
        import fcntl
        fb, log = self._fakebin(tmp_path)
        lf = self._lock_file(tmp_path); lf.parent.mkdir(parents=True)
        fh = open(lf, "a"); fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            r = self._run(tmp_path, fb, "install")
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN); fh.close()
        assert r.returncode == 1
        assert "lock held on" in r.stderr
        assert not log.exists(), "launchctl never touched while locked out"

    def test_lock_is_released_when_the_script_exits(self, tmp_path):
        """Kernel-owned: no EXIT trap, no reclaim. After an install (which
        exits with fd 9 open and locked) the next taker gets it immediately."""
        import fcntl
        fb, _ = self._fakebin(tmp_path)
        assert self._run(tmp_path, fb, "install").returncode == 0
        fh = open(self._lock_file(tmp_path), "a")
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)  # would raise if still held
        fcntl.flock(fh, fcntl.LOCK_UN); fh.close()

    def test_concurrent_installs_serialize(self, tmp_path):
        """4 installs at once: all succeed, and their bootout/bootstrap pairs
        never interleave in the shared launchctl log — the critical section
        (plist write + swap) is exclusive."""
        import threading
        fb, log = self._fakebin(tmp_path)
        results = []
        def go(): results.append(self._run(tmp_path, fb, "install"))
        ts = [threading.Thread(target=go) for _ in range(4)]
        for t in ts: t.start()
        for t in ts: t.join()
        assert all(r.returncode == 0 for r in results), [r.stderr for r in results]
        verbs = [l.split()[0] for l in log.read_text().splitlines() if l.split()[0] in ("bootout", "bootstrap")]
        assert verbs == ["bootout", "bootstrap"] * 4, f"critical sections interleaved: {verbs}"

    def test_no_directory_lock_machinery_remains(self):
        src = open(self.SCRIPT, encoding="utf-8").read()
        for token in ("LOCK_DIR_LOCK", "reclaim_dir_lock", "release_dir_lock", "trap release"):
            assert token not in src, f"{token} — the mkdir/rename lock must be gone"
        assert "fcntl.flock(9" in src

    def test_env_capture_matches_cron_list(self, tmp_path):
        """One list for both mechanisms: the variables the cron line carries must
        reach the LaunchAgent too (S3 bucket and agent name were missing)."""
        fb, _ = self._fakebin(tmp_path)
        extra = {"NEPTUNE_MEMORY_S3_BUCKET": "bkt", "NEPTUNE_MEMORY_AGENT_NAME": "agentx",
                 "NEPTUNE_MEMORY_AWS_PROFILE": "prof", "AWS_DEFAULT_REGION": "eu-west-1",
                 "NEPTUNE_TMUX_SESSION": "work"}
        r = self._run(tmp_path, fb, "install", extra_env=extra)
        assert r.returncode == 0, r.stderr
        env = self._plist(tmp_path)["EnvironmentVariables"]
        for k, v in extra.items():
            assert env.get(k) == v, f"{k} missing from LaunchAgent env: {env}"
        assert env["NEPTUNE_GRAPH_ID"] == "g-test1234"
        assert env["PATH"] == str(fb)
        # And the script has exactly one such list.
        src = open(self.SCRIPT, encoding="utf-8").read()
        assert src.count("KEEPALIVE_ENV_VARS=") == 1
        assert 'os.environ["KEEPALIVE_ENV_VARS"]' in src
        for k in extra:
            assert k in src.split("KEEPALIVE_ENV_VARS=")[1].split("\n")[0]

    def test_failed_bootstrap_restores_prior_plist(self, tmp_path):
        """bootout then a FAILED bootstrap used to exit 1
        with the keepalive left unloaded. The prior definition must be put back
        and re-bootstrapped, and the outcome reported honestly."""
        fb, log = self._fakebin(tmp_path)
        assert self._run(tmp_path, fb, "install").returncode == 0
        prior = (tmp_path / "home" / "Library" / "LaunchAgents" / f"{self.LABEL}.plist").read_bytes()
        # Second install: bootstrap of the NEW plist fails once; the recovery succeeds.
        fb2, log2 = self._fakebin(tmp_path / "second", fail_bootstrap_times=1, loaded=True)
        r = self._run(tmp_path, fb2, "install", extra_env={"NEPTUNE_MEMORY_S3_BUCKET": "changed"})
        assert r.returncode == 1
        assert "bootstrap failed for the new plist" in r.stderr
        assert "restored and re-bootstrapped the prior LaunchAgent definition" in r.stderr
        calls = [l for l in log2.read_text().splitlines() if l.startswith("bootstrap ")]
        assert len(calls) == 2, calls
        on_disk = (tmp_path / "home" / "Library" / "LaunchAgents" / f"{self.LABEL}.plist").read_bytes()
        assert on_disk == prior, "prior plist restored on disk"
        assert "changed" not in on_disk.decode()

    def test_failed_recovery_is_reported(self, tmp_path):
        fb, _ = self._fakebin(tmp_path)
        assert self._run(tmp_path, fb, "install").returncode == 0
        fb2, log2 = self._fakebin(tmp_path / "second", fail_bootstrap_times=99, loaded=True)
        r = self._run(tmp_path, fb2, "install")
        assert r.returncode == 1
        assert "could not re-bootstrap the prior definition either" in r.stderr
        assert "manual intervention needed: launchctl bootstrap" in r.stderr
        assert "restored and re-bootstrapped" not in r.stderr

    def test_first_install_failure_says_nothing_to_restore(self, tmp_path):
        fb, _ = self._fakebin(tmp_path, fail_bootstrap_times=99)
        r = self._run(tmp_path, fb, "install")
        assert r.returncode == 1
        assert "no prior LaunchAgent to restore" in r.stderr

    def test_status_does_not_touch_crontab(self, tmp_path):
        """The Darwin `status` used to fall through into the cron `status`,
        whose `crontab -l` is the Full Disk Access prompt the LaunchAgent
        exists to avoid."""
        fb, _ = self._fakebin(tmp_path, loaded=True, with_crontab=True)
        r = self._run(tmp_path, fb, "status")
        assert r.returncode == 0, r.stderr
        assert "LaunchAgent:" in r.stdout and "loaded (" in r.stdout
        assert "Supervisor:" in r.stdout, "the mechanism-independent supervisor state is still shown"
        assert "Cron entry:" not in r.stdout
        assert not (tmp_path / "crontab-was-called").exists(), "status must not invoke crontab on macOS"

    def test_uninstall_boots_out_and_removes_plist(self, tmp_path):
        fb, log = self._fakebin(tmp_path)
        assert self._run(tmp_path, fb, "install").returncode == 0
        r = self._run(tmp_path, fb, "uninstall")
        assert r.returncode == 0, r.stderr
        assert "bootout gui/" in log.read_text()
        assert not (tmp_path / "home" / "Library" / "LaunchAgents" / f"{self.LABEL}.plist").exists()

    def test_no_launchd_env_falls_back_to_cron_path(self, tmp_path):
        """NEPTUNE_MEMORY_NO_LAUNCHD=1 on Darwin → the cron path, whose
        precheck now fires (no crontab on this PATH)."""
        fb, _ = self._fakebin(tmp_path)
        r = self._run(tmp_path, fb, "install", extra_env={"NEPTUNE_MEMORY_NO_LAUNCHD": "1"})
        assert r.returncode == 1
        assert "crontab not found" in r.stderr

    def test_no_launchd_zero_still_takes_the_launchd_path(self, tmp_path):
        """bin/setup and the README treat only the exact
        value "1" as opting out; this script used `-z`, so NO_LAUNCHD=0 took
        the cron path here while bin/setup installed a LaunchAgent. Same
        semantics in both installers: 0 (and any value other than "1") is not
        an opt-out."""
        fb, log = self._fakebin(tmp_path)
        r = self._run(tmp_path, fb, "install", extra_env={"NEPTUNE_MEMORY_NO_LAUNCHD": "0"})
        assert r.returncode == 0, r.stderr
        assert "bootstrap gui/" in log.read_text()
        assert (tmp_path / "home" / "Library" / "LaunchAgents" / f"{self.LABEL}.plist").exists()



def test_worker_install_never_calls_bare_mktemp():
    """BSD/macOS mktemp requires a template (XXXXXX or -t);
    a bare `mktemp` prints usage and exits non-zero, and under `set -e` that
    substitution aborts the script — on the re-install path this launchd branch
    exists for. The shim tests cannot catch it (they run GNU mktemp), so pin it
    at the source: every mktemp call carries an explicit template."""
    import re
    from pathlib import Path

    src = (Path(__file__).resolve().parent.parent / "bin" / "worker-install").read_text(encoding="utf-8")
    calls = re.findall(r"mktemp[^\n]*", src)
    assert calls, "expected at least one mktemp call"
    for call in calls:
        assert "XXXXXX" in call, f"bare mktemp (no template) is not portable to macOS: {call!r}"



class TestRecoveredAgentIsStillSupervised:
    def test_ensure_daemon_does_not_popen_when_recovery_restored_the_agent(self):
        """a successful recovery returned False, so
        _ensure_daemon fell through to the unsupervised Popen fallback and
        printed 'unsupervised' while the restored LaunchAgent was supervising."""
        with patch("os.path.isfile", return_value=True), \
             patch.object(_mod, "_systemd_user_available", return_value=False), \
             patch.object(_mod, "_launchd_available", return_value=True), \
             patch.object(_mod, "_install_daemon_agent", return_value=True), \
             patch.object(_mod, "_health_check_daemon", side_effect=[False, True]), \
             patch("time.sleep"), \
             patch("subprocess.Popen") as popen, \
             patch.object(_mod, "info") as mock_info:
            assert _mod._ensure_daemon() is True
            popen.assert_not_called()
        msgs = " | ".join(str(c.args[0]) for c in mock_info.call_args_list)
        assert "unsupervised" not in msgs
        assert _mod._DAEMON_AGENT_LABEL in msgs


class TestStartBudgetReset:
    def test_ensure_daemon_resets_the_budget_before_the_launchd_install(self):
        """Every bin/setup run is the operator intervention that clears the
        launchd-side StartLimit record (systemd: `reset-failed`); it must
        happen before the (re)install so the freshly bootstrapped daemon gets
        its five tries."""
        calls = []
        with patch("os.path.isfile", return_value=True), \
             patch.object(_mod, "_systemd_user_available", return_value=False), \
             patch.object(_mod, "_launchd_available", return_value=True), \
             patch.object(_mod, "_reset_daemon_start_budget", side_effect=lambda: calls.append("reset")), \
             patch.object(_mod, "_install_daemon_agent", side_effect=lambda p: calls.append("install") or True), \
             patch.object(_mod, "_health_check_daemon", return_value=True), \
             patch("time.sleep"):
            assert _mod._ensure_daemon() is True
        assert calls == ["reset", "install"]

    def test_reset_helper_removes_the_record(self, tmp_path, monkeypatch):
        from pathlib import Path
        from neptune_memory.episode_index import start_budget
        sock = str(tmp_path / "ei.sock")
        monkeypatch.setenv("NEPTUNE_MEMORY_EPISODE_INDEX_SOCK", sock)
        Path(start_budget.state_path(sock)).write_text("1.0\n2.0\n")
        _mod._reset_daemon_start_budget()
        assert not Path(start_budget.state_path(sock)).exists()


class TestEditionMcpServersDeclared:
    """bin/setup declares the edition's extra MCP servers
    (EditionContext.extra_mcp_servers) in the base agent and in every role
    that uses them, even in a fresh agents dir with no sibling config to copy
    them from. Otherwise every @<server>/* tool reference dangles and the
    tools silently vanish. The public edition has none. The internal
    servers' own tests are in edition/test/test_setup_builder_mcp.py."""

    #: Role that gets the example server's tools.
    ROLE = "NeptuneMemoryExplorer"

    @pytest.fixture(autouse=True)
    def _offline(self, setup_offline):
        # Unstubbed, install() starts a real worker supervisor and adds it to
        # the user's crontab.
        setup_offline(_mod)

    def _servers(self, installed=True):
        spec = {"agent_allowed": ["@example-mcp/Search"],
                "role_tools": {self.ROLE: ["@example-mcp/Search",
                                           "@example-mcp/Read"]},
                "role_prompts": {self.ROLE: "Use example-mcp."},
                "role_include_tools": True}
        if installed:
            spec["server"] = {"command": "example-mcp", "args": []}
        else:
            spec["missing"] = "example-mcp is not installed"
        return {"example-mcp": spec}

    def _install(self, tmp_path, installed=True):
        with patch.object(_mod, "_edition_mcp_servers",
                          return_value=self._servers(installed)):
            _mod.install(str(tmp_path), graph_id="g-test123", region="us-east-1")
        return tmp_path / ".kiro" / "agents"

    def test_public_edition_has_no_extra_servers(self, tmp_path):
        assert _mod._edition_mcp_servers(str(tmp_path / "none")) == {}
        _mod.install(str(tmp_path), graph_id="g-test123", region="us-east-1")
        agents = tmp_path / ".kiro" / "agents"
        for path in agents.glob("NeptuneMemory*.json"):
            cfg = json.loads(path.read_text())
            assert set(cfg.get("mcpServers", {})) == {_mod.SERVER_NAME}, path.name

    def test_not_declared_when_binary_absent(self, tmp_path, capsys):
        """kiro-cli aborts if a declared server can't start; never declare a
        server the edition reports as not installed (e.g. CI images)."""
        agents = self._install(tmp_path, installed=False)
        for path in agents.glob("NeptuneMemory*.json"):
            assert "example-mcp" not in json.loads(path.read_text()).get("mcpServers", {})
        assert "example-mcp is not installed" in capsys.readouterr().out

    def test_fresh_dir_declares_the_server(self, tmp_path):
        agents = self._install(tmp_path)
        cfg = json.loads((agents / "NeptuneMemory.json").read_text())
        assert cfg["mcpServers"]["example-mcp"] == {"command": "example-mcp", "args": []}
        assert "@example-mcp" in cfg["tools"]
        assert {"@example-mcp", "@example-mcp/Search"} <= set(cfg["allowedTools"])

    def test_role_configs_using_the_server_declare_it(self, tmp_path):
        agents = self._install(tmp_path)
        for path in agents.glob("NeptuneMemory*.json"):
            cfg = json.loads(path.read_text())
            uses = any(str(t).startswith("@example-mcp") for t in cfg.get("tools", []))
            if path.stem == self.ROLE:
                assert uses, path.name
            if uses:
                assert "example-mcp" in cfg.get("mcpServers", {}), \
                    f"{path.name}: @example-mcp tools but no example-mcp server"
            elif path.stem != "NeptuneMemory":
                assert "example-mcp" not in cfg.get("mcpServers", {}), path.name

    def test_role_gets_tools_filter_and_prompt(self, tmp_path):
        agents = self._install(tmp_path)
        cfg = json.loads((agents / f"{self.ROLE}.json").read_text())
        assert cfg["mcpServers"]["example-mcp"]["args"] == [
            "--include-tools", "Search,Read"]
        assert cfg["tools"][-2:] == ["@example-mcp/Search", "@example-mcp/Read"]
        assert cfg["prompt"].endswith(" Use example-mcp.")

    def test_existing_entry_kept_and_filters_stripped(self, tmp_path):
        agents = tmp_path / ".kiro" / "agents"
        agents.mkdir(parents=True)
        (agents / "NeptuneMemory.json").write_text(json.dumps({"mcpServers": {
            "example-mcp": {"command": "/opt/custom/example-mcp",
                            "args": ["--include-tools", "Foo*"]}}}))
        self._install(tmp_path)
        entry = json.loads((agents / "NeptuneMemory.json").read_text())["mcpServers"]["example-mcp"]
        assert entry["command"] == "/opt/custom/example-mcp"
        assert "--include-tools" not in entry.get("args", [])
