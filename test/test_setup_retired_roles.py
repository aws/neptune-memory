# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The scheduled-run role is retired — the crons run the primary agent.

``NeptuneMemoryRunner`` (later renamed ``NeptuneMemoryCron``) was a
narrow-surface role for auto-approved cron runs. It was removed by explicit
choice: the fenced tool list kept the scheduled sync from writing where the
work actually lives (the development workspace, manifest.md, pipeline.md).
What remains to test is the cleanup — ``_write_role_configs`` writes role-named
files and nothing else deletes one, so without the retirement list both stems
would stay live on every host: stale agents kiro-cli still lists and a cron
could still name.
"""
import importlib.machinery
import importlib.util
import os
import sys

import pytest

_setup_path = os.path.join(os.path.dirname(__file__), "..", "bin", "setup")
_loader = importlib.machinery.SourceFileLoader("bin_setup", _setup_path)
_spec = importlib.util.spec_from_loader("bin_setup", _loader)
_mod = importlib.util.module_from_spec(_spec)
sys.modules["bin_setup"] = _mod
_spec.loader.exec_module(_mod)

RETIRED = ("NeptuneMemoryRunner", "NeptuneMemoryCron")


def _base_config():
    return {
        "name": _mod.AGENT_NAME,
        "description": "Agent with NeptuneMemory context graph",
        "tools": ["@builtin", f"@{_mod.SERVER_NAME}"],
        "allowedTools": ["fs_read"],
        "mcpServers": {
            _mod.SERVER_NAME: {"command": "python3", "args": ["/fake/mcp-server"]},
        },
        "resources": [],
        "hooks": {},
    }


class TestTheRetiredRoleIsGone:
    def test_neither_stem_is_in_the_roles_table(self):
        for stem in RETIRED:
            assert stem not in _mod.ROLES, f"{stem} is retired; the crons run the primary agent"

    def test_both_stems_are_on_the_retirement_list(self):
        for stem in RETIRED:
            assert stem in _mod.RETIRED_ROLES


class TestLeftoverConfigsAreRemovedAtRender:
    def test_a_leftover_config_of_either_stem_is_deleted(self, tmp_path):
        agent_dir = tmp_path / "agents"
        agent_dir.mkdir()
        for stem in RETIRED:
            (agent_dir / f"{stem}.json").write_text("{}", encoding="utf-8")
        _mod._write_role_configs(_base_config(), str(agent_dir))
        for stem in RETIRED:
            assert not (agent_dir / f"{stem}.json").exists(), stem

    def test_no_role_render_recreates_them(self, tmp_path):
        agent_dir = tmp_path / "agents"
        agent_dir.mkdir()
        _mod._write_role_configs(_base_config(), str(agent_dir))
        rendered = {p.name for p in agent_dir.glob("*.json")}
        for stem in RETIRED:
            assert f"{stem}.json" not in rendered


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
