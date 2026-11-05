#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for named worker support in worker-loop.

Tests _derive_agent_iri, _lookup_named_worker, _validate_project_dir.
Pure unit tests — no graph container needed. Creates temporary
workspace.json files and exercises the functions directly.

The worker-loop script imports neptune_memory.server at module level,
so we cannot import it as a module without a graph connection. Instead,
we extract and eval the target functions from the source text.
"""
import fcntl
import getpass
import json
import os
import socket
import sys
import tempfile
from pathlib import Path

_counts = {"pass": 0, "fail": 0}

def test(name):
    def decorator(fn):
        try:
            fn()
            print(f"  ✓ {name}")
            _counts["pass"] += 1
        except Exception as e:
            print(f"  ✗ {name}: {e}")
            import traceback
            traceback.print_exc()
            _counts["fail"] += 1
    return decorator


# ---------------------------------------------------------------------------
# Extract the three functions from worker-loop source.
# They depend on: json, os, fcntl, getpass, socket (as _socket), Path
# ---------------------------------------------------------------------------
_BIN = Path(__file__).resolve().parent.parent / "bin"
_WL_SRC = (_BIN / "worker-loop").read_text()

import socket as _socket

def _extract_function(source: str, func_name: str) -> str:
    """Extract a function definition from source text."""
    lines = source.split('\n')
    start = None
    for i, line in enumerate(lines):
        if line.startswith(f'def {func_name}('):
            start = i
            break
    if start is None:
        raise ValueError(f"Function {func_name} not found in source")
    # Collect lines until next def/class at same indent or end
    body_lines = [lines[start]]
    for i in range(start + 1, len(lines)):
        line = lines[i]
        # Stop at next top-level def or class
        if (line and not line[0].isspace() and
            (line.startswith('def ') or line.startswith('class ') or
             line.startswith('# ---'))):
            break
        body_lines.append(line)
    return '\n'.join(body_lines)

# Build a namespace with the dependencies
_ns = {
    'json': json, 'os': os, 'fcntl': fcntl,
    'getpass': getpass, '_socket': _socket, 'Path': Path,
}

for fname in ('_derive_agent_iri', '_lookup_named_worker', '_resolve_assignment',
              '_require_update_ok', '_validate_project_dir'):
    exec(_extract_function(_WL_SRC, fname), _ns)

_derive_agent_iri = _ns['_derive_agent_iri']
_lookup_named_worker = _ns['_lookup_named_worker']
_resolve_assignment = _ns['_resolve_assignment']
_require_update_ok = _ns['_require_update_ok']
_validate_project_dir = _ns['_validate_project_dir']

print("Named worker unit tests")
print("=" * 40)


# ---------------------------------------------------------------------------
# _derive_agent_iri
# ---------------------------------------------------------------------------

@test("NW01: _derive_agent_iri produces correct URN format")
def _():
    from unittest.mock import patch
    with patch('getpass.getuser', return_value='alice'), \
         patch.object(_socket, 'gethostname', return_value='Dev-Host-123.us-west-2.example.com'):
        # Re-extract with patched globals
        iri = _derive_agent_iri("myproject")
        assert iri == "urn:neptune-memory:alice:dev-host-123.us-west-2.example.com:myproject", \
            f"Got: {iri}"


@test("NW02: _derive_agent_iri lowercases hostname")
def _():
    from unittest.mock import patch
    with patch('getpass.getuser', return_value='bob'), \
         patch.object(_socket, 'gethostname', return_value='UPPER-HOST'):
        iri = _derive_agent_iri("test")
        assert "upper-host" in iri, f"Hostname not lowercased: {iri}"
        assert "UPPER" not in iri, f"Uppercase leaked: {iri}"


@test("NW03: _derive_agent_iri preserves label verbatim")
def _():
    from unittest.mock import patch
    with patch('getpass.getuser', return_value='bob'), \
         patch.object(_socket, 'gethostname', return_value='host'):
        iri = _derive_agent_iri("MyProject-2")
        assert iri.endswith(":MyProject-2"), f"Label changed: {iri}"


@test("NW04: _derive_agent_iri handles special chars in user/host")
def _():
    from unittest.mock import patch
    with patch('getpass.getuser', return_value='user.name'), \
         patch.object(_socket, 'gethostname', return_value='ip-10-0-1-42'):
        iri = _derive_agent_iri("proj")
        assert iri == "urn:neptune-memory:user.name:ip-10-0-1-42:proj", f"Got: {iri}"


# ---------------------------------------------------------------------------
# _lookup_named_worker
# ---------------------------------------------------------------------------

def _setup_workspace(tmpdir, windows):
    """Create ~/.neptune-memory/workspace.json inside tmpdir as fake HOME."""
    nm_dir = Path(tmpdir) / ".neptune-memory"
    nm_dir.mkdir(parents=True, exist_ok=True)
    ws_path = nm_dir / "workspace.json"
    ws_path.write_text(json.dumps({"windows": windows}))
    (nm_dir / "workspace.json.lock").touch()
    return ws_path


@test("NW05: _lookup finds entry by explicit agent_iri")
def _():
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as td:
        _setup_workspace(td, [
            {"label": "proj-a", "directory": "/tmp/a", "parked": True,
             "agent_iri": "urn:neptune-memory:alice:host:proj-a"},
        ])
        # Monkey-patch Path.home for this call
        orig_home = Path.home
        Path.home = staticmethod(lambda: Path(td))
        try:
            label, entry = _lookup_named_worker("urn:neptune-memory:alice:host:proj-a")
            assert label == "proj-a", f"Got label: {label}"
            assert entry["parked"] is True
        finally:
            Path.home = orig_home


@test("NW06: _lookup derives IRI when agent_iri field absent")
def _():
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as td:
        _setup_workspace(td, [
            {"label": "myproj", "directory": "/tmp/myproj", "parked": True},
        ])
        orig_home = Path.home
        Path.home = staticmethod(lambda: Path(td))
        try:
            with patch('getpass.getuser', return_value='alice'), \
                 patch.object(_socket, 'gethostname', return_value='myhost'):
                label, entry = _lookup_named_worker("urn:neptune-memory:alice:myhost:myproj")
                assert label == "myproj", f"Got: {label}"
        finally:
            Path.home = orig_home


@test("NW07: _lookup returns (None, None) for unknown IRI")
def _():
    with tempfile.TemporaryDirectory() as td:
        _setup_workspace(td, [
            {"label": "proj-a", "directory": "/tmp/a", "parked": True,
             "agent_iri": "urn:neptune-memory:alice:host:proj-a"},
        ])
        orig_home = Path.home
        Path.home = staticmethod(lambda: Path(td))
        try:
            label, entry = _lookup_named_worker("urn:neptune-memory:nobody:nowhere:nothing")
            assert label is None and entry is None
        finally:
            Path.home = orig_home


@test("NW08: _lookup returns (None, None) when workspace.json missing")
def _():
    with tempfile.TemporaryDirectory() as td:
        orig_home = Path.home
        Path.home = staticmethod(lambda: Path(td))
        try:
            label, entry = _lookup_named_worker("urn:neptune-memory:a:b:c")
            assert label is None and entry is None
        finally:
            Path.home = orig_home


@test("NW09: _lookup matches first entry when multiple windows exist")
def _():
    with tempfile.TemporaryDirectory() as td:
        _setup_workspace(td, [
            {"label": "proj-a", "directory": "/tmp/a", "parked": True,
             "agent_iri": "urn:neptune-memory:alice:host:proj-a"},
            {"label": "proj-b", "directory": "/tmp/b", "parked": True,
             "agent_iri": "urn:neptune-memory:alice:host:proj-b"},
            {"label": "proj-c", "directory": "/tmp/c", "parked": False,
             "agent_iri": "urn:neptune-memory:alice:host:proj-c"},
        ])
        orig_home = Path.home
        Path.home = staticmethod(lambda: Path(td))
        try:
            label, entry = _lookup_named_worker("urn:neptune-memory:alice:host:proj-b")
            assert label == "proj-b"
            # Lookup does NOT filter by parked — caller checks that
            label_c, entry_c = _lookup_named_worker("urn:neptune-memory:alice:host:proj-c")
            assert label_c == "proj-c"
            assert entry_c["parked"] is False  # returned as-is, caller decides
        finally:
            Path.home = orig_home


# ---------------------------------------------------------------------------
# _validate_project_dir
# ---------------------------------------------------------------------------

@test("NW10: _validate_project_dir accepts real dir under HOME")
def _():
    home = os.path.expanduser("~")
    with tempfile.TemporaryDirectory(dir=home) as td:
        result = _validate_project_dir(td)
        assert result == os.path.realpath(td), f"Got: {result}"


@test("NW11: _validate_project_dir rejects nonexistent dir")
def _():
    try:
        _validate_project_dir("/nonexistent/path/xyzzy_12345")
        assert False, "Should have raised ValueError"
    except ValueError as e:
        assert "does not exist" in str(e)


@test("NW12: _validate_project_dir expands ~ prefix")
def _():
    home = os.path.expanduser("~")
    with tempfile.TemporaryDirectory(dir=home) as td:
        relpath = "~/" + os.path.basename(td)
        result = _validate_project_dir(relpath)
        assert result == os.path.realpath(td), f"Got: {result}"


@test("NW13: _validate_project_dir resolves symlinks")
def _():
    home = os.path.expanduser("~")
    with tempfile.TemporaryDirectory(dir=home) as td:
        real_dir = Path(td) / "real"
        real_dir.mkdir()
        link = Path(td) / "link"
        link.symlink_to(real_dir)
        result = _validate_project_dir(str(link))
        assert result == str(real_dir.resolve()), f"Got: {result}"


# ---------------------------------------------------------------------------
# _resolve_assignment
# ---------------------------------------------------------------------------

_BASE = "https://g-test.example/"
_AG = "actor/AG-0123abcd"


def _with_home(td, fn):
    orig_home = Path.home
    Path.home = staticmethod(lambda: Path(td))
    try:
        return fn()
    finally:
        Path.home = orig_home


@test("NW14: assigned + missing -> unresolved outcome names the agent")
def _():
    with tempfile.TemporaryDirectory() as td:
        _setup_workspace(td, [
            {"label": "other", "directory": "/tmp/o", "parked": True,
             "agent_iri": "actor/AG-ffffffff"},
            {"label": "no-iri", "directory": "/tmp/n", "parked": True},
        ])
        label, entry, unresolved = _with_home(
            td, lambda: _resolve_assignment(_BASE + _AG, "mainline-NA"))
        assert label is None and entry is None, (label, entry)
        assert unresolved, "assigned+missing must report unresolved"
        assert _BASE + _AG in unresolved and "mainline-NA" in unresolved, unresolved
        assert "not found in workspace.json" in unresolved and "not dispatched" in unresolved


@test("NW15: assigned + missing with no schema:name still reports the IRI")
def _():
    with tempfile.TemporaryDirectory() as td:
        _setup_workspace(td, [])
        _, _, unresolved = _with_home(
            td, lambda: _resolve_assignment(_BASE + _AG, None))
        assert unresolved and _BASE + _AG in unresolved, unresolved


@test("NW16: assigned + present (short-form agent_iri) -> named dispatch")
def _():
    with tempfile.TemporaryDirectory() as td:
        _setup_workspace(td, [
            {"label": "mainline-NA", "directory": "/tmp/m", "parked": True,
             "agent_iri": _AG},
        ])
        label, entry, unresolved = _with_home(
            td, lambda: _resolve_assignment(_BASE + _AG, "mainline-NA"))
        assert label == "mainline-NA" and entry["agent_iri"] == _AG, (label, entry)
        assert unresolved is None


@test("NW17: unassigned -> anonymous (no lookup, no block)")
def _():
    with tempfile.TemporaryDirectory() as td:
        # No workspace.json at all: an unassigned task must not depend on it
        assert _with_home(td, lambda: _resolve_assignment(None, None)) == (None, None, None)


@test("NW18: no name-based fallback — schema:name equal to an entry IRI does not match")
def _():
    with tempfile.TemporaryDirectory() as td:
        # The removed fallback looked up the assignee's schema:name; an entry
        # whose agent_iri equals that name used to match. It must not now.
        _setup_workspace(td, [
            {"label": "lbl", "directory": "/tmp/l", "parked": True,
             "agent_iri": "urn:neptune-memory:u:h:lbl"},
        ])
        label, _, unresolved = _with_home(
            td, lambda: _resolve_assignment(_BASE + _AG, "urn:neptune-memory:u:h:lbl"))
        assert label is None and unresolved, (label, unresolved)


@test("NW19: _require_update_ok accepts a normal TaskUpdate result")
def _():
    _require_update_ok(json.dumps({"@context": {}, "id": "task/T-1"}), "x")
    _require_update_ok({"id": "task/T-1"}, "x")


@test("NW20: _require_update_ok raises on an {'error': ...} result")
def _():
    for bad in (json.dumps({"error": "not_found", "message": "Task not found: T-1"}),
                {"error": "invalid transition"}):
        try:
            _require_update_ok(bad, "mark task blocked")
        except RuntimeError as e:
            assert "could not mark task blocked" in str(e), e
        else:
            raise AssertionError(f"no raise for {bad!r}")


@test("NW21: _require_update_ok raises on an unparseable result")
def _():
    try:
        _require_update_ok("not json", "mark task blocked")
    except RuntimeError as e:
        assert "unparseable" in str(e), e
    else:
        raise AssertionError("no raise for unparseable result")


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------
print()
print(f"  {_counts['pass']} passed, {_counts['fail']} failed")
if _counts["fail"] > 0:
    sys.exit(1)
