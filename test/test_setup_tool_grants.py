# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Pin: bin/setup grants no retired Bootstrap* tool, and ships legacy skills.

The six ``Bootstrap*`` MCP tools were deleted when the parameterized-procedure
model replaced the bootstrap tool family. ``bin/setup``'s ``TOOLS`` list is
what becomes ``allowedTools`` (``@neptune-memory/<tool>`` per entry) in every
written agent config — a retired name left there is a standing grant for a
tool that no longer exists, and the next re-add of anything named Bootstrap*
would be silently pre-approved on every host.

Also pins the global skill-install filter's legacy allowlist:
``agent-fleet-management`` and ``fargate-ci-setup`` predate the
``neptune-memory-`` prefix rule and were already installed globally, so the
prefix filter alone would silently unship them AND strand their installed
copies (the prune is scoped to the same predicate).
"""
import importlib.machinery
import importlib.util
import os
import sys

import pytest

_setup_path = os.path.join(os.path.dirname(__file__), "..", "bin", "setup")
_loader = importlib.machinery.SourceFileLoader("bin_setup_grants", _setup_path)
_spec = importlib.util.spec_from_loader("bin_setup_grants", _loader)
_mod = importlib.util.module_from_spec(_spec)
sys.modules["bin_setup_grants"] = _mod
_spec.loader.exec_module(_mod)


class TestNoBootstrapGrantIsWritten:
    def test_tools_list_carries_no_bootstrap_entry(self):
        stale = [t for t in _mod.TOOLS if t.startswith("Bootstrap")]
        assert not stale, (
            f"retired Bootstrap* tools still granted: {stale} — the tools were "
            "deleted with the parameterized-procedure alignment; a grant here "
            "is written into allowedTools on every host"
        )

    def test_no_role_grants_a_bootstrap_tool(self):
        for role, spec in _mod.ROLES.items():
            stale = [t for t in spec.get("tools", []) if t.startswith("Bootstrap")]
            assert not stale, f"role {role} still grants retired tools: {stale}"

    def test_the_procedure_flow_tools_are_granted(self):
        """The flows that replaced the Bootstrap* family run through the
        procedure tools — those must stay granted."""
        for tool in ("ProcedureRun", "ProcedureGet", "ProcedureCreate",
                     "ProcedureUpdate"):
            assert tool in _mod.TOOLS, f"{tool} missing from TOOLS"


class TestLegacySkillsPassTheGlobalInstallFilter:
    def test_the_two_legacy_names_are_allowed(self):
        assert _mod.UNPREFIXED_SKILLS == frozenset(
            {"agent-fleet-management", "fargate-ci-setup"})
        for name in _mod.UNPREFIXED_SKILLS:
            assert _mod._skill_name_allowed(name), name

    def test_prefixed_names_are_allowed_and_foreign_names_are_not(self):
        assert _mod._skill_name_allowed("neptune-memory-architecture")
        assert not _mod._skill_name_allowed("some-other-package-skill")


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
