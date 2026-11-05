# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""every hooks/stop early return names itself in telemetry.

T-SESS-14a's stop hook ran 108 ms and wrote no Episode; the early returns
only printed to stderr, so the failure could not say which one it took. Each
return in _main() before the Episode now emits one StopEarlyReturn record
(component hooks, JSONL only) with a fixed ``branch`` word, and
the run's HookExecution record carries ``early_return``. The V3 reader says
why it missed (kiro_v3_turn.last_miss).
"""
import hashlib
import io
import json
import os
import subprocess
import sys

import pytest

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(PROJECT, "test"))
sys.path.insert(0, PROJECT)

import test_stop_hook_v3 as v3t  # noqa: E402  (shared fixtures/helpers)
from neptune_memory import kiro_v3_turn  # noqa: E402

hook = v3t.hook
SID = v3t.SID
home = v3t.home  # pytest fixture


@pytest.fixture
def records(monkeypatch):
    got = []

    def emit(name, dur, status, error_type=None, component="server",
             dimensions=None, properties=None):
        got.append({"name": name, "status": status, "component": component,
                    **(properties or {})})
    monkeypatch.setattr(hook, "_telemetry_emit", emit)
    monkeypatch.setattr(hook, "_ring_bell", lambda pane=None: None)
    monkeypatch.setattr(hook, "_clear_human_active", lambda pane=None: "")
    return got


def _early(got):
    return [r for r in got if r["name"] == "StopEarlyReturn"]


def _stop(monkeypatch, payload):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    hook.main()
    hook._emit_hook_execution("success")


def test_not_turn_owner(home, tmp_path, monkeypatch, records):
    cwd = str(tmp_path / "proj")
    v3t._prompt_file(cwd)
    v3t._owner(monkeypatch, False)
    _stop(monkeypatch, {"hook_event_name": "Stop", "cwd": cwd, "session_id": SID})
    (r,) = _early(records)
    assert r["branch"] == "not_turn_owner" and r["component"] == "hooks"
    (he,) = [x for x in records if x["name"] == "HookExecution"]
    assert he["early_return"] == "not_turn_owner"


def test_subagent_stop(home, tmp_path, monkeypatch, records):
    v3t._owner(monkeypatch, True)
    _stop(monkeypatch, {"hook_event_name": "SubagentStop", "cwd": str(tmp_path)})
    assert [r["branch"] for r in _early(records)] == ["subagent_stop"]


@pytest.mark.parametrize("setup,miss,dirs", [
    ("none", "no_log:ENOENT", 0),
    ("suffixed", "no_log:ENOENT", 1),       # kiro writes <sid>_<suffix>/ for some sessions
    ("no_turn_start", "no_turn_start", 1),
])
def test_v3_no_turn_names_the_miss(home, tmp_path, monkeypatch, records, setup, miss, dirs):
    cwd = str(tmp_path / "proj")
    v3t._prompt_file(cwd)
    v3t._owner(monkeypatch, True)
    if setup == "suffixed":
        v3t._write_log(home, cwd, v3t._turn("a", "q", ["x"], end=False), sid=SID + "_AbCdEfGh")
    elif setup == "no_turn_start":
        v3t._write_log(home, cwd, [v3t._rec({"type": "assistant", "operationType": "Say",
                                             "content": "x"})])
    _stop(monkeypatch, {"hook_event_name": "Stop", "cwd": cwd, "session_id": SID})
    (r,) = _early(records)
    assert (r["branch"], r["v3_miss"], r["v3_session_dirs"]) == ("v3_no_turn", miss, dirs)


def test_no_prompt(home, tmp_path, monkeypatch, records):
    cwd = str(tmp_path / "proj")
    v3t._nm_state(cwd)
    v3t._owner(monkeypatch, True)
    v3t._write_log(home, cwd, v3t._turn("a", "q", ["answer"], end=False))
    _stop(monkeypatch, {"hook_event_name": "Stop", "cwd": cwd, "session_id": SID})
    (r,) = _early(records)
    assert r["branch"] == "no_prompt"
    assert r["prompt_record"] == "none" and r["prompt_files"] == 0 and r["has_session_id"] is True


def test_no_prompt_empty_record(home, tmp_path, monkeypatch, records):
    """A prompt file that held no prompt is told apart from no file (AutoSDE
    run-3a888119cf26: the file is consumed before the early return)."""
    cwd = str(tmp_path / "proj")
    v3t._prompt_file(cwd, "")
    v3t._owner(monkeypatch, True)
    v3t._write_log(home, cwd, v3t._turn("a", "q", ["answer"], end=False))
    _stop(monkeypatch, {"hook_event_name": "Stop", "cwd": cwd, "session_id": SID})
    (r,) = _early(records)
    assert (r["branch"], r["prompt_record"]) == ("no_prompt", "empty")


def test_no_session_file(home, tmp_path, monkeypatch, records):
    cwd = str(tmp_path / "proj")
    p = v3t._prompt_file(cwd)
    os.unlink(os.path.join(cwd, "neptune-memory-state", "session-id"))
    v3t._owner(monkeypatch, True)
    _stop(monkeypatch, {"hook_event_name": "stop", "cwd": cwd, "session_id": SID,
                        "assistant_response": "a"})
    assert [r["branch"] for r in _early(records)] == ["no_session_file"]
    assert not os.path.exists(p)  # consumed, as before


def test_episode_written_has_no_early_return(home, tmp_path, monkeypatch, records):
    cwd = str(tmp_path / "proj")
    v3t._prompt_file(cwd, "q")
    v3t._owner(monkeypatch, True)
    monkeypatch.setenv("NEPTUNE_MEMORY_EPISODE_STORAGE", "local")
    monkeypatch.setenv("NEPTUNE_MEMORY_MCA", "0")
    for k in ("NEPTUNE_GRAPH_ID",):
        monkeypatch.delenv(k, raising=False)
    _stop(monkeypatch, {"hook_event_name": "stop", "cwd": cwd, "session_id": SID,
                        "assistant_response": "a"})
    assert _early(records) == [] and len(v3t._episodes(home)) == 1
    (he,) = [x for x in records if x["name"] == "HookExecution"]
    assert "early_return" not in he


def test_record_is_jsonl_only_never_stderr(home, tmp_path):
    """Real hook process (marked): the record reaches the telemetry JSONL and
    nothing about it reaches stderr, which kiro-cli puts in the model's
    context."""
    cwd = str(tmp_path / "proj")
    v3t._prompt_file(cwd)
    tdir = tmp_path / "tel"
    tdir.mkdir()
    r = v3t._run_hook(home, cwd, {"hook_event_name": "Stop", "cwd": cwd, "session_id": SID},
                      NEPTUNE_MEMORY_TELEMETRY_DIR=str(tdir))
    assert r.returncode == 0, r.stderr
    assert "StopEarlyReturn" not in r.stderr and "v3_no_turn" not in r.stderr
    recs = []
    for root, _d, files in os.walk(tdir):
        for fn in files:
            if fn.endswith(".jsonl"):
                recs += [json.loads(l) for l in open(os.path.join(root, fn)) if l.strip()]
    early = [x for x in recs if x.get("Tool") == "StopEarlyReturn"]
    assert len(early) == 1, recs
    assert early[0]["branch"] == "v3_no_turn" and early[0]["v3_miss"] == "no_log:ENOENT"
    assert early[0]["Component"] == "hooks"


def test_reader_last_miss_values(home, tmp_path):
    cwd = str(tmp_path / "proj")
    assert kiro_v3_turn.turn_response(cwd, "../x") is None
    assert kiro_v3_turn.last_miss == "bad_input"
    assert kiro_v3_turn.turn_response(cwd, SID) is None
    assert kiro_v3_turn.last_miss == "no_log:ENOENT"
    d = os.path.join(home, ".kiro", "sessions", hashlib.sha256(cwd.encode()).hexdigest()[:16], SID)
    os.makedirs(d)
    os.mkfifo(os.path.join(d, "messages.jsonl"))
    assert kiro_v3_turn.turn_response(cwd, SID) is None
    assert kiro_v3_turn.last_miss == "not_regular"
    os.unlink(os.path.join(d, "messages.jsonl"))
    v3t._write_log(home, cwd, v3t._turn("a", "q", ["hit"], end=False))
    assert kiro_v3_turn.turn_response(cwd, SID) == "hit"
    assert kiro_v3_turn.last_miss is None
