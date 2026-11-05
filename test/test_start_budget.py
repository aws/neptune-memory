# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The launchd-side StartLimitBurst analogue for the episode-index daemon.

Review finding B: KeepAlive/SuccessfulExit=false has no
burst cap, so a daemon that crashes on every start (a pruned episode-index
extra → ImportError on tantivy) respawned every 5s forever. The daemon now
budgets its own starts before importing anything heavy.
"""
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from neptune_memory.episode_index import start_budget as sb

ROOT = Path(__file__).resolve().parent.parent
ENV = {sb.ENV_GATE: "1"}


class TestCheck:
    def test_first_burst_starts_proceed_and_are_recorded(self, tmp_path):
        sock = str(tmp_path / "ei.sock")
        for i in range(sb.START_LIMIT_BURST):
            assert sb.check(sock, env=ENV, now=1000.0 + i) is None
        assert len(Path(sb.state_path(sock)).read_text().split()) == sb.START_LIMIT_BURST

    def test_the_next_start_inside_the_window_is_refused(self, tmp_path):
        sock = str(tmp_path / "ei.sock")
        for i in range(sb.START_LIMIT_BURST):
            sb.check(sock, env=ENV, now=1000.0 + i)
        msg = sb.check(sock, env=ENV, now=1000.0 + sb.START_LIMIT_BURST)
        assert msg is not None
        assert f"{sb.START_LIMIT_BURST} times" in msg and "staying stopped" in msg
        assert "bin/setup" in msg and "launchctl kickstart" in msg
        # A refused start is not a start: the record does not grow.
        assert len(Path(sb.state_path(sock)).read_text().split()) == sb.START_LIMIT_BURST

    def test_starts_outside_the_window_do_not_count(self, tmp_path):
        sock = str(tmp_path / "ei.sock")
        for i in range(sb.START_LIMIT_BURST):
            sb.check(sock, env=ENV, now=1000.0 + i)
        # One interval later the old starts have aged out.
        assert sb.check(sock, env=ENV, now=1000.0 + sb.START_LIMIT_INTERVAL + 10) is None
        assert len(Path(sb.state_path(sock)).read_text().split()) == 1

    def test_without_the_gate_nothing_is_budgeted_or_written(self, tmp_path):
        sock = str(tmp_path / "ei.sock")
        for i in range(sb.START_LIMIT_BURST * 3):
            assert sb.check(sock, env={}, now=1000.0 + i) is None
            assert sb.check(sock, env={sb.ENV_GATE: "0"}, now=1000.0 + i) is None
        assert not Path(sb.state_path(sock)).exists()

    def test_reset_forgets_the_record(self, tmp_path):
        sock = str(tmp_path / "ei.sock")
        for i in range(sb.START_LIMIT_BURST):
            sb.check(sock, env=ENV, now=1000.0 + i)
        sb.reset(sock)
        assert sb.check(sock, env=ENV, now=1000.0 + sb.START_LIMIT_BURST) is None
        sb.reset(sock)  # idempotent on a missing file

    def test_corrupt_record_is_tolerated(self, tmp_path):
        sock = str(tmp_path / "ei.sock")
        Path(sb.state_path(sock)).write_text("garbage\n1e999x\n")
        assert sb.check(sock, env=ENV, now=1000.0) is None


class TestMainPrelude:
    """`python -m neptune_memory.episode_index` refuses BEFORE importing
    uvicorn/tantivy: the crash this bounds happens at import time."""

    def _run(self, tmp_path, env_extra):
        sock = str(tmp_path / "ei.sock")
        env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path),
               "NEPTUNE_MEMORY_EPISODE_INDEX_SOCK": sock,
               "PYTHONPATH": str(ROOT), **env_extra}
        return sock, env

    def test_spent_budget_exits_zero_with_the_message_and_no_heavy_import(self, tmp_path):
        sock, env = self._run(tmp_path, ENV)
        for i in range(sb.START_LIMIT_BURST):
            sb.check(sock, env=ENV)
        # Poison the heavy imports: if the prelude ran AFTER them this would crash non-zero.
        poison = tmp_path / "poison"
        poison.mkdir()
        for mod in ("uvicorn", "tantivy"):
            (poison / f"{mod}.py").write_text("raise ImportError('poisoned: imported before the start budget')\n")
        env["PYTHONPATH"] = f"{poison}{os.pathsep}{ROOT}"
        r = subprocess.run([sys.executable, "-m", "neptune_memory.episode_index"],
                           env=env, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, (r.returncode, r.stderr)
        assert "staying stopped" in r.stderr
        assert "poisoned" not in r.stderr

    def test_import_crash_is_still_a_crash_while_budget_remains(self, tmp_path):
        """The budget only bounds the loop; the first five crashes are real
        crashes (non-zero) so launchd's KeepAlive does retry them."""
        sock, env = self._run(tmp_path, ENV)
        poison = tmp_path / "poison"
        poison.mkdir()
        (poison / "uvicorn.py").write_text("raise ImportError('no uvicorn')\n")
        env["PYTHONPATH"] = f"{poison}{os.pathsep}{ROOT}"
        r = subprocess.run([sys.executable, "-m", "neptune_memory.episode_index"],
                           env=env, capture_output=True, text=True, timeout=60)
        assert r.returncode != 0 and "no uvicorn" in r.stderr
        assert len(Path(sb.state_path(sock)).read_text().split()) == 1, "the crash was recorded as a start"

    def test_prelude_precedes_the_heavy_imports_in_source(self):
        src = (ROOT / "neptune_memory" / "episode_index" / "__main__.py").read_text()
        assert src.index("_start_budget.check(") < src.index("import uvicorn")
        assert src.index("_start_budget.check(") < src.index("episode_index.daemon import")

    def test_start_budget_module_is_stdlib_only(self):
        src = (ROOT / "neptune_memory" / "episode_index" / "start_budget.py").read_text()
        imports = re.findall(r"^(?:from|import)\s+(\S+)", src, re.M)
        assert set(imports) <= {"os", "time"}, imports


class TestSetupWiring:
    def test_systemd_unit_and_budget_share_the_numbers(self):
        src = (ROOT / "bin" / "setup").read_text()
        assert f"StartLimitBurst={sb.START_LIMIT_BURST}" in src
        assert f"StartLimitInterval={sb.START_LIMIT_INTERVAL}" in src
