# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for bin/tmux/tmux-template-apply — AGENTS.md-only template engine.

No tmux dependency. Tests the Python functions directly.

YAGNI — engine only writes AGENTS.md.
Atomic write via tmp+mv.
"""
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile

import pytest

# ---------------------------------------------------------------------------
# Import tmux-template-apply as a module (no .py extension)
# ---------------------------------------------------------------------------
_SCRIPT = os.path.join(
    os.path.dirname(__file__), "..", "bin", "tmux", "tmux-template-apply"
)
_SCRIPT = os.path.abspath(_SCRIPT)

_loader = importlib.machinery.SourceFileLoader("tmux_template_apply", _SCRIPT)
spec = importlib.util.spec_from_loader("tmux_template_apply", _loader,
                                        origin=_SCRIPT)
tpl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tpl)


# ---------------------------------------------------------------------------
# substitute() tests
# ---------------------------------------------------------------------------
def test_substitute_replaces_key():
    assert tpl.substitute("Hello ${NAME}!", {"NAME": "World"}) == "Hello World!"


def test_substitute_multiple_keys():
    result = tpl.substitute("${A} and ${B}", {"A": "1", "B": "2"})
    assert result == "1 and 2"


def test_substitute_no_placeholders():
    assert tpl.substitute("plain text", {"X": "y"}) == "plain text"


def test_substitute_unresolved_raises():
    with pytest.raises(ValueError, match="Unresolved parameter.*MISSING"):
        tpl.substitute("${MISSING}", {})


def test_substitute_returns_str():
    """Non-string values are coerced to str."""
    assert tpl.substitute("${N}", {"N": 42}) == "42"


# ---------------------------------------------------------------------------
# End-to-end: script invocation
# ---------------------------------------------------------------------------
def test_bad_json_argv():
    """Invalid JSON exits 1 with clean message."""
    result = subprocess.run(
        [sys.executable, _SCRIPT, "/tmp", "/tmp", "NOT-JSON"],
        capture_output=True, text=True
    )
    assert result.returncode == 1
    assert "invalid params JSON" in result.stderr


def test_missing_template_json(tmp_path):
    """Missing template.json exits 1."""
    result = subprocess.run(
        [sys.executable, _SCRIPT, str(tmp_path), str(tmp_path), "{}"],
        capture_output=True, text=True
    )
    assert result.returncode == 1
    assert "template not found" in result.stderr


def test_malformed_template_json(tmp_path):
    """Invalid JSON in template.json exits 1."""
    (tmp_path / "template.json").write_text("{bad json")
    result = subprocess.run(
        [sys.executable, _SCRIPT, str(tmp_path), str(tmp_path), "{}"],
        capture_output=True, text=True
    )
    assert result.returncode == 1
    assert "invalid template JSON" in result.stderr


def test_missing_agents_md_tmpl(tmp_path):
    """Missing AGENTS.md.tmpl exits 1."""
    (tmp_path / "template.json").write_text('{"name":"test","parameters":{}}\n')
    result = subprocess.run(
        [sys.executable, _SCRIPT, str(tmp_path), str(tmp_path), "{}"],
        capture_output=True, text=True
    )
    assert result.returncode == 1
    assert "AGENTS.md.tmpl not found" in result.stderr


def test_missing_required_param(tmp_path):
    """Required param not provided exits 1."""
    (tmp_path / "template.json").write_text(json.dumps({
        "name": "test",
        "parameters": {"MUST_HAVE": {"required": True, "description": "x"}},
    }))
    (tmp_path / "AGENTS.md.tmpl").write_text("${MUST_HAVE}")
    result = subprocess.run(
        [sys.executable, _SCRIPT, str(tmp_path), str(tmp_path / "out"),
         json.dumps({"LABEL": "t", "DIR": "/tmp", "HOME": "/tmp"})],
        capture_output=True, text=True
    )
    assert result.returncode == 1
    assert "required parameter" in result.stderr.lower()


def test_default_param_used(tmp_path):
    """Optional param with default is substituted."""
    (tmp_path / "template.json").write_text(json.dumps({
        "name": "test",
        "parameters": {"COLOR": {"required": False, "default": "blue"}},
    }))
    (tmp_path / "AGENTS.md.tmpl").write_text("Color: ${COLOR}")
    agent_dir = tmp_path / "agent"

    result = subprocess.run(
        [sys.executable, _SCRIPT, str(tmp_path), str(agent_dir),
         json.dumps({"LABEL": "t", "DIR": str(agent_dir), "HOME": "/tmp"})],
        capture_output=True, text=True
    )
    assert result.returncode == 0
    assert (agent_dir / "AGENTS.md").read_text() == "Color: blue"


def test_happy_path(tmp_path):
    """Full substitution produces correct AGENTS.md."""
    (tmp_path / "template.json").write_text(json.dumps({
        "name": "test",
        "parameters": {"SCOPE": {"required": True, "description": "scope"}},
    }))
    (tmp_path / "AGENTS.md.tmpl").write_text(
        "# AGENTS — ${LABEL}\n\nScope: ${SCOPE}\nDir: ${DIR}\n"
    )
    agent_dir = tmp_path / "agent"

    result = subprocess.run(
        [sys.executable, _SCRIPT, str(tmp_path), str(agent_dir),
         json.dumps({"LABEL": "myagent", "DIR": str(agent_dir),
                      "HOME": "/tmp", "SCOPE": "S-abc123"})],
        capture_output=True, text=True
    )
    assert result.returncode == 0, f"stderr: {result.stderr}"
    content = (agent_dir / "AGENTS.md").read_text()
    assert "# AGENTS — myagent" in content
    assert "Scope: S-abc123" in content
    assert f"Dir: {agent_dir}" in content


def test_atomic_write(tmp_path):
    """AGENTS.md is written atomically — no temp file left behind on success."""
    (tmp_path / "template.json").write_text(json.dumps({
        "name": "test", "parameters": {},
    }))
    (tmp_path / "AGENTS.md.tmpl").write_text("hello")
    agent_dir = tmp_path / "agent"

    subprocess.run(
        [sys.executable, _SCRIPT, str(tmp_path), str(agent_dir),
         json.dumps({"LABEL": "t", "DIR": str(agent_dir), "HOME": "/tmp"})],
        capture_output=True, text=True
    )
    # No .tmp files left
    tmp_files = list(agent_dir.glob("*.tmp"))
    assert tmp_files == [], f"Leftover temp files: {tmp_files}"
    assert (agent_dir / "AGENTS.md").exists()
