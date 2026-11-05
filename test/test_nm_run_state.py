# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""bin/tmux/nm-run-state writes {dir}/neptune-memory-state/agent-iri safely.

Rooms reads the file to know which agent is posting (rooms-design.md 6.1).
The launchers call this writer on every launch. Runs the real script; no graph.
"""
import json
import os
import pathlib
import stat
import subprocess
import sys

import pytest  # noqa: F401  (run-shard runs a file under pytest only if it imports pytest)

REPO = pathlib.Path(__file__).resolve().parent.parent
TOOL = REPO / "bin" / "tmux" / "nm-run-state"
IRI = "actor/AG-0123abcd"


def _ws(tmp_path, entries):
    p = tmp_path / "workspace.json"
    p.write_text(json.dumps({"$schema": "neptune-memory-workspace-v2", "windows": entries}))
    return p


def _run(tmp_path, run_dir, label="A", entries=None, umask=None):
    ws = _ws(tmp_path, entries if entries is not None else
             [{"id": "W1", "label": "A", "agent_iri": IRI}])
    pre = (lambda: os.umask(umask)) if umask is not None else None
    return subprocess.run(
        [sys.executable, str(TOOL), "agent-iri", "--dir", str(run_dir),
         "--label", label, "--workspace", str(ws)],
        capture_output=True, text=True, timeout=30, preexec_fn=pre)


def _mode(p):
    return stat.S_IMODE(os.lstat(p).st_mode)


def test_writes_file_with_modes(tmp_path):
    run = tmp_path / "run"; run.mkdir()
    r = _run(tmp_path, run, umask=0)  # modes must not depend on umask
    assert r.returncode == 0, r.stderr
    f = run / "neptune-memory-state" / "agent-iri"
    assert f.read_text() == IRI + "\n"
    assert _mode(f) == 0o600
    assert _mode(f.parent) == 0o700
    assert [p.name for p in f.parent.iterdir()] == ["agent-iri"]  # no temp left


def test_repairs_wrong_file_and_loose_dir(tmp_path):
    run = tmp_path / "run"; d = run / "neptune-memory-state"; d.mkdir(parents=True)
    os.chmod(d, 0o777)
    (d / "agent-iri").write_text("actor/AG-deadbeef\n")
    os.chmod(d / "agent-iri", 0o666)
    assert _run(tmp_path, run).returncode == 0
    assert (d / "agent-iri").read_text() == IRI + "\n"
    assert _mode(d / "agent-iri") == 0o600 and _mode(d) == 0o700


def test_refuses_symlinked_dir(tmp_path):
    run = tmp_path / "run"; run.mkdir()
    elsewhere = tmp_path / "elsewhere"; elsewhere.mkdir()
    (run / "neptune-memory-state").symlink_to(elsewhere)
    r = _run(tmp_path, run)
    assert r.returncode == 1 and "unsafe state dir" in r.stderr
    assert list(elsewhere.iterdir()) == []


def test_symlinked_file_is_replaced_not_followed(tmp_path):
    run = tmp_path / "run"; d = run / "neptune-memory-state"; d.mkdir(parents=True, mode=0o700)
    target = tmp_path / "target"; target.write_text("keep\n")
    (d / "agent-iri").symlink_to(target)
    r = _run(tmp_path, run)
    assert r.returncode == 0, r.stderr
    assert target.read_text() == "keep\n"  # the link target is never written
    f = d / "agent-iri"
    assert not f.is_symlink() and f.read_text() == IRI + "\n"


def test_missing_iri_warns_writes_nothing(tmp_path):
    run = tmp_path / "run"; run.mkdir()
    r = _run(tmp_path, run, entries=[{"id": "W1", "label": "A"}])
    assert r.returncode == 0 and "has no agent_iri" in r.stderr
    assert not (run / "neptune-memory-state").exists()


def test_missing_entry_warns_writes_nothing(tmp_path):
    run = tmp_path / "run"; run.mkdir()
    r = _run(tmp_path, run, label="B")
    assert r.returncode == 0 and "no workspace.json entry 'B'" in r.stderr
    assert not (run / "neptune-memory-state").exists()


def test_malformed_iri_not_written(tmp_path):
    run = tmp_path / "run"; run.mkdir()
    for bad in ("actor/AG-0123abcd9999", "AG-0123abcd", "actor/AG-0123ABCD", "x\nactor/AG-0123abcd", 12345, ["actor/AG-0123abcd"], {"a": 1}):
        r = _run(tmp_path, run, entries=[{"id": "W1", "label": "A", "agent_iri": bad}])
        assert r.returncode == 0 and "malformed" in r.stderr, bad
    assert not (run / "neptune-memory-state").exists()


def test_wrong_shape_workspace_warns(tmp_path):
    run = tmp_path / "run"; run.mkdir()
    for body in ("[]", '{"windows": {}}', '{"windows": ["x", 3]}', "3"):
        ws = tmp_path / "workspace.json"; ws.write_text(body)
        r = subprocess.run([sys.executable, str(TOOL), "agent-iri", "--dir", str(run),
                            "--label", "A", "--workspace", str(ws)],
                           capture_output=True, text=True, timeout=30)
        assert r.returncode == 0 and "Traceback" not in r.stderr, (body, r.stderr)
        assert "warning" in r.stderr, body
    assert not (run / "neptune-memory-state").exists()


def test_stale_file_removed_when_entry_has_no_valid_iri(tmp_path):
    """A reused run dir must not keep claiming a previous agent's identity."""
    for i, (entries, label) in enumerate((([{"id": "W1", "label": "A"}], "A"),                       # no agent_iri
                           ([{"id": "W1", "label": "A", "agent_iri": "x"}], "A"),     # malformed
                           ([{"id": "W1", "label": "A", "agent_iri": IRI}], "B"))):  # no entry
        run = tmp_path / f"run-{i}"; run.mkdir()
        assert _run(tmp_path, run).returncode == 0
        f = run / "neptune-memory-state" / "agent-iri"
        assert f.read_text() == IRI + "\n"
        r = _run(tmp_path, run, label=label, entries=entries)
        assert r.returncode == 0 and "removed the stale file" in r.stderr, r.stderr
        assert not f.exists()


def test_stale_symlinked_file_is_removed_not_followed(tmp_path):
    run = tmp_path / "run"; (run / "neptune-memory-state").mkdir(parents=True, mode=0o700)
    target = tmp_path / "victim"; target.write_text("keep\n")
    (run / "neptune-memory-state" / "agent-iri").symlink_to(target)
    r = _run(tmp_path, run, entries=[{"id": "W1", "label": "A"}])
    assert r.returncode == 0
    assert not (run / "neptune-memory-state" / "agent-iri").is_symlink()
    assert target.read_text() == "keep\n"


def test_stale_file_removed_when_workspace_unreadable(tmp_path):
    run = tmp_path / "run"; run.mkdir()
    assert _run(tmp_path, run).returncode == 0
    ws = tmp_path / "workspace.json"; ws.write_text("{not json")
    r = subprocess.run([sys.executable, str(TOOL), "agent-iri", "--dir", str(run),
                        "--label", "A", "--workspace", str(ws)],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and "removed the stale file" in r.stderr, r.stderr
    assert not (run / "neptune-memory-state" / "agent-iri").exists()
