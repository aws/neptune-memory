# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""kiro-cli V3 capture: the Stop payload has no
assistant_response, so the stop hook reads the current turn's response from
kiro's session log; V3 capitalizes hook event names.

The prompt still comes from the file userPromptSubmit saved for the session
(last-prompt-<session id>.json: V3 sends session_id to both hooks, and sets
KIRO_SESSION_ID), and tool calls from tooltrap's hook files, as under V2.
"""
import gzip
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys

import pytest

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK = os.path.join(PROJECT, "hooks", "stop")
SID = "sess_0f8d2c1e-1111-4222-8333-944455556666"


def _load_hook():
    loader = importlib.machinery.SourceFileLoader("nm_stop_v3", HOOK)
    spec = importlib.util.spec_from_loader("nm_stop_v3", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


hook = _load_hook()
sys.path.insert(0, PROJECT)
from neptune_memory import kiro_v3_turn  # noqa: E402


def _rec(payload):
    return json.dumps({"timestamp": "2026-10-10T12:00:00.000Z", "payload": payload})


def _turn(ex, prompt, says, end=True):
    out = [_rec({"type": "user", "content": prompt}),
           _rec({"type": "turn_start", "executionId": ex})]
    out += [_rec({"type": "assistant", "operationType": "Say", "content": s}) for s in says]
    out += [_rec({"type": "assistant", "operationType": "Reasoning", "content": "think"})]
    if end:
        out.append(_rec({"type": "turn_end", "executionId": ex, "stopReason": "end_turn"}))
    return out


def _write_log(home, cwd, lines, sid=SID):
    d = os.path.join(home, ".kiro", "sessions",
                     hashlib.sha256(cwd.encode()).hexdigest()[:16], sid)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "messages.jsonl"), "w") as f:
        f.write("\n".join(lines) + "\n")


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = str(tmp_path / "home")
    os.makedirs(h)
    monkeypatch.setenv("HOME", h)
    return h


def test_current_turn_only(home, tmp_path):
    cwd = str(tmp_path / "proj")
    _write_log(home, cwd, _turn("a", "pa", ["old"]) + _turn("b", "pb", ["one", "two"], end=False))
    assert hook._v3_turn_response(cwd, SID) == "one\n\ntwo"


def test_missing_log_or_bad_id(home, tmp_path):
    cwd = str(tmp_path / "proj")
    assert hook._v3_turn_response(cwd, SID) is None
    _write_log(home, cwd, _turn("a", "p", ["r"]))
    for bad in ("../x", "", None, "a/b"):
        assert hook._v3_turn_response(cwd, bad) is None


def test_turn_start_beyond_bound(home, tmp_path, monkeypatch):
    cwd = str(tmp_path / "proj")
    _write_log(home, cwd, _turn("a", "p", ["x" * 5000]))
    monkeypatch.setattr(kiro_v3_turn, "TURN_MAX_BYTES", 1000)
    assert hook._v3_turn_response(cwd, SID) is None


def test_long_lines_across_blocks(home, tmp_path, monkeypatch):
    cwd = str(tmp_path / "proj")
    _write_log(home, cwd, _turn("a", "p", ["y" * 300_000, "end"], end=False))
    monkeypatch.setattr(kiro_v3_turn, "READ_BLOCK", 1024)
    assert hook._v3_turn_response(cwd, SID) == "y" * 300_000 + "\n\nend"


def test_symlinked_log_refused(home, tmp_path):
    cwd = str(tmp_path / "proj")
    real = tmp_path / "elsewhere.jsonl"
    real.write_text("\n".join(_turn("a", "p", ["secret"])) + "\n")
    d = os.path.join(home, ".kiro", "sessions", hashlib.sha256(cwd.encode()).hexdigest()[:16], SID)
    os.makedirs(d)
    os.symlink(real, os.path.join(d, "messages.jsonl"))
    assert hook._v3_turn_response(cwd, SID) is None


def test_symlinked_session_dir_is_not_followed(home, tmp_path):
    # A link at <digest>/<session_id> must not redirect the reader to another
    # session's log.
    cwd = str(tmp_path / "proj")
    other = str(tmp_path / "other")
    _write_log(home, other, _turn("a", "p", ["someone else's text"], end=False))
    base = os.path.join(home, ".kiro", "sessions")
    src = os.path.join(base, hashlib.sha256(other.encode()).hexdigest()[:16], SID)
    dst_parent = os.path.join(base, hashlib.sha256(cwd.encode()).hexdigest()[:16])
    os.makedirs(dst_parent)
    os.symlink(src, os.path.join(dst_parent, SID))
    assert hook._v3_turn_response(cwd, SID) is None


def test_symlinked_digest_dir_is_not_followed(home, tmp_path):
    cwd = str(tmp_path / "proj")
    other = str(tmp_path / "other")
    _write_log(home, other, _turn("a", "p", ["someone else's text"], end=False))
    base = os.path.join(home, ".kiro", "sessions")
    os.symlink(os.path.join(base, hashlib.sha256(other.encode()).hexdigest()[:16]),
               os.path.join(base, hashlib.sha256(cwd.encode()).hexdigest()[:16]))
    assert hook._v3_turn_response(cwd, SID) is None


def test_reader_module_missing_returns_none(home, tmp_path, monkeypatch):
    # hooks/stop imports the reader lazily: without it the V3 response is
    # unavailable, the hook itself still runs.
    monkeypatch.setitem(sys.modules, "neptune_memory.kiro_v3_turn", None)
    assert hook._v3_turn_response(str(tmp_path / "proj"), SID) is None


def test_reader_error_returns_none(home, tmp_path, monkeypatch):
    # Any failure in the reader costs the V3 response, never the hook.
    def boom(*a, **k):
        raise OSError("disk gone")
    monkeypatch.setattr(kiro_v3_turn, "turn_response", boom)
    assert hook._v3_turn_response(str(tmp_path / "proj"), SID) is None


def test_v3_stop_writes_episode_end_to_end(home, tmp_path):
    """Real hook subprocess, local mode: V3 payload (no assistant_response,
    capitalized event name) + the session's saved prompt -> one Episode."""
    cwd = str(tmp_path / "proj")
    _prompt_file(cwd, "what is 2+2")
    _write_log(home, cwd, _turn("a", "what is 2+2", ["It is 4."], end=False))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("NEPTUNE_", "KIRO_", "AWS_", "TMUX"))}
    env.update(HOME=home, NEPTUNE_MEMORY_EPISODE_STORAGE="local", NEPTUNE_MEMORY_BELL="/bin/true",
               NEPTUNE_MEMORY_USER_LOGIN="tester", PYTHONPATH=PROJECT)
    r = subprocess.run([sys.executable, HOOK], cwd=cwd, env=env, capture_output=True, text=True,
                       input=json.dumps({"hook_event_name": "Stop", "cwd": cwd, "session_id": SID}),
                       timeout=120)
    assert r.returncode == 0, r.stderr
    eps = []
    base = os.path.join(home, ".local", "share", "neptune-memory", "episodes")
    for root, _d, files in os.walk(base):
        for fn in files:
            op = gzip.open if fn.endswith(".gz") else open
            with op(os.path.join(root, fn), "rt") as f:
                eps += [json.loads(l) for l in f if l.strip()]
    assert len(eps) == 1, r.stderr
    assert eps[0]["dcterms:description"] == "what is 2+2"
    assert eps[0]["memory:agentResponse"] == "It is 4."


def test_tooltrap_stage_accepts_capitalized_post(tmp_path):
    """V3 writes event "PostToolUse"; staging must find it (and still skip Pre)."""
    from datetime import datetime, timezone
    from hooks.tooltrap_stage import find_tooltrap_events
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    d = tmp_path / "g" / "u" / "h" / day
    d.mkdir(parents=True)
    rows = [{"event": "PostToolUse", "session": SID, "tool": "a", "output": "x", "ts": 1},
            {"event": "postToolUse", "session": SID, "tool": "b", "output": "y", "ts": 2},
            {"event": "PreToolUse", "session": SID, "tool": "c", "ts": 3}]
    (d / f"proj_{SID[:32]}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    events, _files = find_tooltrap_events(SID, tool_events_dir=str(tmp_path))
    assert sorted(e["tool"] for e in events) == ["a", "b"]


def _tokens(tmp_path):
    log = tmp_path / "state" / "neptune-memory" / "tokens.log"
    return [l.split("\t") for l in log.read_text().splitlines()] if log.exists() else []


@pytest.mark.parametrize("name,payload,cat", [
    ("UserPromptSubmit", {"prompt": "p" * 40}, "prompt"),
    ("userPromptSubmit", {"prompt": "p" * 40}, "prompt"),
    ("PostToolUse", {"tool_name": "t", "tool_response": "o" * 40}, "tool"),
    ("postToolUse", {"tool_name": "t", "tool_response": "o" * 40}, "tool"),
])
def test_track_tokens_accepts_both_spellings(tmp_path, name, payload, cat):
    script = os.path.join(PROJECT, "hooks", "track-tokens.py")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("NEPTUNE_", "KIRO_"))}
    env.update(HOME=str(tmp_path), XDG_STATE_HOME=str(tmp_path / "state"))
    r = subprocess.run([sys.executable, script], env=env, capture_output=True, text=True,
                       input=json.dumps({"hook_event_name": name, "cwd": str(tmp_path), **payload}),
                       timeout=60)
    assert r.returncode == 0, r.stderr
    assert [row for row in _tokens(tmp_path) if cat in row], (name, _tokens(tmp_path))


def _run_hook(home, cwd, payload, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("NEPTUNE_", "KIRO_", "AWS_", "TMUX"))}
    env.update(HOME=home, NEPTUNE_MEMORY_EPISODE_STORAGE="local", NEPTUNE_MEMORY_BELL="/bin/true",
               NEPTUNE_MEMORY_USER_LOGIN="tester", PYTHONPATH=PROJECT)
    env.update(extra)
    return subprocess.run([sys.executable, HOOK], cwd=cwd, env=env, capture_output=True,
                          text=True, input=json.dumps(payload), timeout=120)


def _episodes(home):
    out = []
    base = os.path.join(home, ".local", "share", "neptune-memory", "episodes")
    for root, _d, files in os.walk(base):
        for fn in files:
            op = gzip.open if fn.endswith(".gz") else open
            with op(os.path.join(root, fn), "rt") as f:
                out += [json.loads(l) for l in f if l.strip()]
    return out


NM_SID = "s-0123456789ab"  # NeptuneMemory's own session (USI), not kiro's SID


def _nm_state(cwd):
    """USI: {cwd}/neptune-memory-state/ holds the session file and hook state."""
    st = os.path.join(cwd, "neptune-memory-state")
    os.makedirs(os.path.join(st, "default"), mode=0o700, exist_ok=True)
    with open(os.path.join(st, "session-id"), "w") as f:
        f.write(f"session/{NM_SID}\n")
    return os.path.join(st, "default")


def _prompt_file(cwd, text="q", session=SID):
    """The prompt as userPromptSubmit saves it for `session` (its file name
    is per session: neptune_memory.prompt_file.file_name)."""
    from neptune_memory import prompt_file
    adir = _nm_state(cwd)
    os.makedirs(adir, exist_ok=True)
    p = os.path.join(adir, prompt_file.file_name({"session_id": session}))
    with open(p, "w") as f:
        json.dump({"prompt": text}, f)
    return p


def test_v2_payload_wins_over_log(home, tmp_path):
    """V2 (payload has assistant_response) never reads the session log."""
    cwd = str(tmp_path / "proj")
    _prompt_file(cwd)
    _write_log(home, cwd, _turn("a", "q", ["from-log"], end=False))
    r = _run_hook(home, cwd, {"hook_event_name": "stop", "cwd": cwd, "session_id": SID,
                              "assistant_response": "from-payload"})
    assert r.returncode == 0, r.stderr
    assert [e["memory:agentResponse"] for e in _episodes(home)] == ["from-payload"]


def test_fifo_at_log_path_does_not_hang(home, tmp_path):
    cwd = str(tmp_path / "proj")
    d = os.path.join(home, ".kiro", "sessions", hashlib.sha256(cwd.encode()).hexdigest()[:16], SID)
    os.makedirs(d)
    os.mkfifo(os.path.join(d, "messages.jsonl"))
    assert hook._v3_turn_response(cwd, SID) is None


def _owner(monkeypatch, owns):
    import neptune_memory.tmux_pane as tp
    monkeypatch.setattr(tp, "owned_pane", lambda *a, **k: "%9")
    monkeypatch.setattr(tp, "owns_turn", lambda pane: owns)


@pytest.mark.parametrize("fail", ["missing", "raises"])
@pytest.mark.parametrize("owns", [True, None])
def test_no_v3_response_still_ends_the_turn(home, tmp_path, monkeypatch, fail, owns):
    """No readable V3 turn (no own log, reader raises, turn start beyond
    bound): no Episode and last-prompt.json is kept, but the turn did end,
    so green is cleared and the pane rung (the 2.39.2 guess
    "no own log = subagent" silenced main agents whose log was unreadable)."""
    import io
    cwd = str(tmp_path / "proj")
    p = _prompt_file(cwd)
    _owner(monkeypatch, owns)
    rang, cleared = [], []
    monkeypatch.setattr(hook, "_ring_bell", lambda pane=None: rang.append(pane))
    monkeypatch.setattr(hook, "_clear_human_active", lambda pane=None: cleared.append(1) or "%9")
    if fail == "raises":
        def boom(*a):
            raise OSError("read failed")
        monkeypatch.setattr(hook, "_v3_turn_response", boom)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
        {"hook_event_name": "Stop", "cwd": cwd, "session_id": SID})))
    hook.main()
    assert _episodes(home) == [] and os.path.exists(p)
    assert cleared == [1] and rang == ["%9"]


def test_non_owner_stop_touches_nothing(home, tmp_path, monkeypatch):
    """A hook script run by a tool subprocess while the agent's turn is live:
    no ring, no clear, and the agent's last-prompt.json is not consumed."""
    import io
    cwd = str(tmp_path / "proj")
    p = _prompt_file(cwd, "q")
    _write_log(home, cwd, _turn("a", "q", ["answer"], end=False))
    _owner(monkeypatch, False)
    rang, cleared = [], []
    monkeypatch.setattr(hook, "_ring_bell", lambda pane=None: rang.append(pane))
    monkeypatch.setattr(hook, "_clear_human_active", lambda pane=None: cleared.append(1) or "%9")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
        {"hook_event_name": "Stop", "cwd": cwd, "session_id": SID})))
    hook.main()
    assert rang == [] and cleared == [] and os.path.exists(p)


def test_v3_main_stop_clears_and_rings_its_pane(home, tmp_path, monkeypatch):
    """The main agent's V3 Stop (its own log exists) clears human-active and
    rings exactly the pane _clear_human_active resolved (review finding 4)."""
    import io
    cwd = str(tmp_path / "proj")
    _prompt_file(cwd, "q")
    _write_log(home, cwd, _turn("a", "q", ["answer"], end=False))
    _owner(monkeypatch, True)  # deterministic: not the ambient tmux pane's owner
    rang, cleared = [], []
    monkeypatch.setattr(hook, "_ring_bell", lambda pane=None: rang.append(pane))
    monkeypatch.setattr(hook, "_clear_human_active", lambda pane=None: cleared.append(1) or "%9")
    monkeypatch.setenv("NEPTUNE_MEMORY_MCA", "0")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
        {"hook_event_name": "Stop", "cwd": cwd, "session_id": SID})))
    hook.main()
    assert cleared == [1] and rang == ["%9"]


def test_v3_subagent_stop_keeps_parent_prompt(home, tmp_path, monkeypatch):
    """A V3 subagent Stop (no response, no own log) must not consume the
    parent's saved prompt."""
    import io
    cwd = str(tmp_path / "proj")
    p = _prompt_file(cwd, "parent prompt")
    _write_log(home, cwd, _turn("s", "x", ["sub text"], end=False), sid="sess_par")  # parent's log only
    _owner(monkeypatch, True)
    monkeypatch.setattr(hook, "_ring_bell", lambda pane=None: None)
    monkeypatch.setattr(hook, "_clear_human_active", lambda pane=None: "")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
        {"hook_event_name": "Stop", "cwd": cwd, "session_id": "sess_sub"})))
    hook.main()
    assert json.load(open(p))["prompt"] == "parent prompt"


def test_tool_only_turn_gets_episode_and_its_tool_events(home, tmp_path):
    """NGA #2: a V3 turn with tool calls but no Say still gets an Episode
    (placeholder response), and its tool-event file is consumed with it, not
    left for the next turn."""
    from datetime import datetime, timezone
    cwd = str(tmp_path / "proj")
    _prompt_file(cwd, "list files")
    _write_log(home, cwd, _turn("a", "list files", [], end=False))
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    tdir = os.path.join(home, ".local", "share", "neptune-memory", "tool-events",
                        "unknown", "tester", "h", day)
    os.makedirs(tdir)
    tf = os.path.join(tdir, f"proj_{NM_SID}.jsonl")  # tooltrap keys by the NM session (4d)
    with open(tf, "w") as f:
        f.write(json.dumps({"event": "PostToolUse", "session": SID, "tool": "ls",
                            "output": "a b", "ts": 1}) + "\n")
    r = _run_hook(home, cwd, {"hook_event_name": "Stop", "cwd": cwd, "session_id": SID})
    assert r.returncode == 0, r.stderr
    eps = _episodes(home)
    assert [e["memory:agentResponse"] for e in eps] == [hook._V3_NO_TEXT], r.stderr
    assert not os.path.exists(tf), r.stderr


def test_stop_without_own_log_keeps_prompt(home, tmp_path, monkeypatch):
    """NGA #3: a Stop whose session has no
    V3 log must not consume the parent's saved prompt."""
    import io
    cwd = str(tmp_path / "proj")
    p = _prompt_file(cwd, "parent prompt")
    _write_log(home, cwd, _turn("a", "parent prompt", ["parent text"], end=False))  # parent's log
    _owner(monkeypatch, True)
    monkeypatch.setattr(hook, "_ring_bell", lambda pane=None: None)
    monkeypatch.setattr(hook, "_clear_human_active", lambda pane=None: "")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
        {"hook_event_name": "Stop", "cwd": cwd, "session_id": "sess_subagent-own-id"})))
    hook.main()
    assert json.load(open(p))["prompt"] == "parent prompt" and _episodes(home) == []


def test_v2_empty_response_does_not_read_v3_log(home, tmp_path):
    """NGA rev-8: V3 is keyed on the response key being absent. A V2 Stop with
    an empty assistant_response keeps the V2 path and never reads the log."""
    cwd = str(tmp_path / "proj")
    _prompt_file(cwd)
    _write_log(home, cwd, _turn("a", "q", ["from-log"], end=False))
    r = _run_hook(home, cwd, {"hook_event_name": "stop", "cwd": cwd, "session_id": SID,
                              "assistant_response": ""})
    assert r.returncode == 0, r.stderr
    assert _episodes(home) == [], r.stderr


# ── hooks/track-tokens.py reads the V3 turn too ───────────────────────
TRACK_TOKENS = os.path.join(PROJECT, "hooks", "track-tokens.py")


def _track_tokens(tmp_path, home, event, **extra):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("AWS_", "NEPTUNE_", "KIRO_", "CLAUDE_", "TMUX"))}
    env.update({"HOME": home, "XDG_STATE_HOME": str(tmp_path / "state"),
                "TMUX_TMPDIR": str(tmp_path / "tmux")}, **extra)
    (tmp_path / "tmux").mkdir(exist_ok=True)
    r = subprocess.run([sys.executable, TRACK_TOKENS], input=json.dumps(event),
                       capture_output=True, text=True, env=env, timeout=60)
    log = tmp_path / "state" / "neptune-memory" / "tokens.log"
    rows = [l.split("\t") for l in log.read_text().splitlines()[1:]] if log.is_file() else []
    return r, rows


def test_track_tokens_records_a_v3_stop_from_the_session_log(home, tmp_path):
    # kiro-cli V3's Stop has no assistant_response: the response row comes
    # from the turn's text in the session log, as hooks/stop reads it.
    cwd = str(tmp_path / "proj")
    _write_log(home, cwd, _turn("a", "p", ["r" * 40]))
    r, rows = _track_tokens(tmp_path, home, {"hook_event_name": "Stop", "cwd": cwd,
                                             "session_id": SID, "running_jobs": []})
    assert r.returncode == 0 and r.stderr == "", r.stderr
    assert [row[6] for row in rows] == ["response"]


def test_track_tokens_v3_stop_without_a_log_writes_nothing_and_stays_silent(home, tmp_path):
    cwd = str(tmp_path / "proj")
    r, rows = _track_tokens(tmp_path, home, {"hook_event_name": "Stop", "cwd": cwd,
                                             "session_id": SID})
    assert r.returncode == 0 and r.stderr == "", r.stderr
    assert rows == []
