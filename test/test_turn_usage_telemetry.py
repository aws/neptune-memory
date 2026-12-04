#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Per-turn usage telemetry: the readers in neptune_memory/turn_usage.py, and
the TurnUsage / TurnCredits records hooks/stop emits, run as subprocesses
with local episode storage and no graph.
"""
import datetime as dt
import hashlib
import json
import os
import subprocess
import sys

import pytest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_DIR)

from neptune_memory import turn_usage  # noqa: E402

SUBMIT_HOOK = os.path.join(PROJECT_DIR, "hooks", "userPromptSubmit")
STOP_HOOK = os.path.join(PROJECT_DIR, "hooks", "stop")
T0 = 1_790_000_000_000  # epoch ms; a made-up turn start
SID = "sess_0f8d2c1e-1111-4222-8333-944455556666"


def _iso(ms):
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).isoformat().replace("+00:00", "Z")


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    return h


# ── Claude Code transcript ──────────────────────────────────────────────

def _assistant(mid, ts, model="claude-opus-4-8", sidechain=False, **usage):
    return {"type": "assistant", "isSidechain": sidechain, "timestamp": _iso(ts),
            "message": {"id": mid, "model": model, "role": "assistant",
                        "usage": {"input_tokens": 0, "output_tokens": 0,
                                  "cache_read_input_tokens": 0,
                                  "cache_creation_input_tokens": 0, **usage}}}


def _user(ts, content="do it"):
    return {"type": "user", "isSidechain": False, "timestamp": _iso(ts),
            "message": {"role": "user", "content": content}}


def _transcript(home, records, name="sess.jsonl"):
    d = home / ".claude" / "projects" / "-proj"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text("".join(json.dumps(r) + "\n" for r in records))
    return str(p)


@pytest.mark.parametrize("start,expected", [
    (T0 - 5000, 5000), (T0, None), (T0 + 1, None), (None, None), ("123", None),
    (True, None), (T0 - turn_usage.MAX_TURN_MS - 1, None),
])
def test_turn_duration(start, expected):
    assert turn_usage.turn_duration_ms(start, T0) == expected


def test_claude_counts_this_turn_once_per_message(home):
    path = _transcript(home, [
        _user(T0 - 100_000, "earlier"),
        _assistant("msg-old", T0 - 90_000, input_tokens=999),            # previous turn
        _user(T0, "now"),
        _assistant("msg-1", T0 + 1000, input_tokens=10, output_tokens=5),
        _assistant("msg-1", T0 + 1100, input_tokens=10, output_tokens=5),  # stream fragment
        _assistant("msg-2", T0 + 2000, input_tokens=7, output_tokens=3,
                   cache_read_input_tokens=100, cache_creation_input_tokens=50),
        _assistant("msg-s", T0 + 2500, sidechain=True, input_tokens=500),  # subagent
        _assistant("msg-x", T0 + 2600, model="<synthetic>"),
    ])
    assert turn_usage.claude_code_usage(path, T0) == {
        "model": "claude-opus-4-8", "partial": True, "subagents": True,
        "input_tokens": 17, "output_tokens": 8,
        "cached_input_tokens": 100, "cache_creation_input_tokens": 50,
        "models": [{"model": "claude-opus-4-8", "input_tokens": 17, "output_tokens": 8,
                    "cached_input_tokens": 100, "cache_creation_input_tokens": 50}]}


def test_claude_without_start_stops_at_last_typed_prompt(home):
    path = _transcript(home, [
        _user(T0 - 10, "earlier"), _assistant("a", T0 - 5, input_tokens=99),
        _user(T0, "now"), _assistant("b", T0 + 5, input_tokens=4),
    ])
    assert turn_usage.claude_code_usage(path)["input_tokens"] == 4


def test_claude_several_models_keeps_every_models_tokens(home):
    path = _transcript(home, [
        _user(T0), _assistant("a", T0 + 1, input_tokens=100, output_tokens=7),
        _assistant("b", T0 + 2, model="claude-haiku-4-5", input_tokens=10, output_tokens=2),
    ])
    usage = turn_usage.claude_code_usage(path, T0)
    assert usage["model"] == "claude-opus-4-8" and usage["partial"] is False
    assert usage["subagents"] is False
    assert (usage["input_tokens"], usage["output_tokens"]) == (110, 9)
    assert [(m["model"], m["input_tokens"]) for m in usage["models"]] == [
        ("claude-opus-4-8", 100), ("claude-haiku-4-5", 10)]
    props, _ = turn_usage.turn_usage({"transcript_path": path}, claude_code=True,
                                     started_at=T0, ended_at_ms=T0 + 10)
    assert props["input_tokens"] == 110 and props["model_count"] == 2
    assert (props["model_1"], props["model_1_input_tokens"], props["model_1_output_tokens"]) \
        == ("claude-opus-4-8", 100, 7)
    assert (props["model_2"], props["model_2_input_tokens"], props["model_2_output_tokens"]) \
        == ("claude-haiku-4-5", 10, 2)
    assert "model_3" not in props and "usage_partial" not in props
    assert "model_slots_partial" not in props


@pytest.mark.parametrize("tool", ["Task", "Agent"])
def test_claude_turn_that_runs_a_subagent_is_marked_unmeasured(home, tool):
    """Subagent tokens are not read: the turn says so rather than report
    the main loop's tokens as the whole turn."""
    call = _assistant("a", T0 + 1, input_tokens=20, output_tokens=5)
    call["message"]["content"] = [{"type": "tool_use", "id": "tu1", "name": tool,
                                   "input": {"prompt": "x"}}]
    path = _transcript(home, [_user(T0), call,
                              _assistant("b", T0 + 2, input_tokens=4)])
    props, _ = turn_usage.turn_usage({"transcript_path": path}, claude_code=True,
                                     started_at=T0, ended_at_ms=T0 + 10)
    assert props["input_tokens"] == 24
    assert props["usage_partial"] is True and props["subagents_unmeasured"] is True


def test_claude_other_tool_calls_are_not_subagents(home):
    call = _assistant("a", T0 + 1, input_tokens=20)
    call["message"]["content"] = [{"type": "tool_use", "id": "tu1", "name": "Bash",
                                   "input": {}}]
    path = _transcript(home, [_user(T0), call])
    props, _ = turn_usage.turn_usage({"transcript_path": path}, claude_code=True,
                                     started_at=T0, ended_at_ms=T0 + 10)
    assert "usage_partial" not in props and "subagents_unmeasured" not in props


def test_model_slots_beyond_the_last_slot():
    models = [{"model": f"m{i}", "input_tokens": 10 - i} for i in range(5)]
    out = turn_usage.model_slots(models)
    assert out["model_count"] == 5 and out["model_slots_partial"] is True
    assert [out[f"model_{n}"] for n in (1, 2, 3)] == ["m0", "m1", "m2"]
    assert out["model_3_output_tokens"] == 0 and "model_4" not in out


def test_strands_usage_fills_slot_one(monkeypatch):
    monkeypatch.setenv("NEPTUNE_MEMORY_CLIENT", "strands")
    props, _ = turn_usage.turn_usage(
        {"nm_usage": {"model": "us.anthropic.claude", "inputTokens": 8, "outputTokens": 3}},
        claude_code=False, started_at=None)
    assert (props["model_1"], props["model_1_input_tokens"], props["model_count"]) \
        == ("us.anthropic.claude", 8, 1)


def test_claude_refuses_a_transcript_outside_its_projects_folder(home, tmp_path):
    p = tmp_path / "elsewhere.jsonl"
    p.write_text(json.dumps(_assistant("a", T0 + 1, input_tokens=5)) + "\n")
    assert turn_usage.claude_code_usage(str(p), T0) is None
    link = home / ".claude" / "projects" / "-proj"
    link.mkdir(parents=True)
    (link / "link.jsonl").symlink_to(p)
    assert turn_usage.claude_code_usage(str(link / "link.jsonl"), T0) is None


def test_claude_no_usage_is_none(home):
    path = _transcript(home, [_user(T0), _assistant("a", T0 + 1)])
    assert turn_usage.claude_code_usage(path, T0) is None
    assert turn_usage.claude_code_usage(None, T0) is None


def test_clean_text_cuts_at_control_characters():
    assert turn_usage.clean_text("claude-opus-4-8\t1234") == "claude-opus-4-8"
    assert turn_usage.clean_text("a\u00e9b") == "ab"
    assert turn_usage.clean_text("x" * 300) == "x" * 128
    assert turn_usage.clean_text(None) == ""


# ── kiro-cli V3 session log ─────────────────────────────────────────────

def _rec(payload):
    return json.dumps({"timestamp": "2026-10-10T12:00:00.000Z", "payload": payload})


def _summary(ex, credits=None):
    items = [] if credits is None else [{"unit": "credit", "unitPlural": "credits",
                                         "usage": credits}]
    return _rec({"type": "usage_summary", "promptTurnSummaries": items,
                 "executionId": ex, "status": "success"})


def _turn(ex, model="qdev::claude-opus-5.5", end=True, credits=None):
    out = [_rec({"type": "user", "content": "p"}),
           _rec({"type": "turn_start", "executionId": ex}),
           _rec({"type": "assistant", "operationType": "Reasoning",
                 "reasoningModelId": model, "content": "think"}),
           _rec({"type": "assistant", "operationType": "Say", "content": "ok"})]
    if end:
        out += [_summary(ex, credits),
                _rec({"type": "turn_end", "executionId": ex})]
    return out


def _kiro_log(home, cwd, lines, session_json=None):
    d = home / ".kiro" / "sessions" / hashlib.sha256(cwd.encode()).hexdigest()[:16] / SID
    d.mkdir(parents=True, exist_ok=True)
    (d / "messages.jsonl").write_text("\n".join(lines) + "\n")
    if session_json is not None:
        (d / "session.json").write_text(json.dumps(session_json))


def test_kiro_turn_start_without_an_id_is_still_the_boundary(home, tmp_path):
    """A current turn_start with no usable executionId still ends the
    current turn: the scan stops at the previous turn's summary and does
    not walk into older turns."""
    cwd = str(tmp_path / "w")
    current = _turn("ignored", model="qdev::current", end=False)
    current[1] = _rec({"type": "turn_start", "executionId": "\x00"})   # unreadable id
    _kiro_log(home, cwd, _turn("a", model="qdev::a", credits=0.5)
              + _turn("b", model="qdev::b", credits=0.7) + current)
    info = turn_usage.kiro_v3_turn_usage(cwd, SID)
    assert info["turn_id"] is None and info["model"] == "qdev::current"
    assert info["credits"] == [{"turn_id": "b", "credits": 0.7}]


def test_kiro_stop_sees_the_previous_turns_credits(home, tmp_path):
    cwd = str(tmp_path / "proj")
    _kiro_log(home, cwd, _turn("a", credits=0.25) + _turn("b", end=False))
    assert turn_usage.kiro_v3_turn_usage(cwd, SID) == {
        "turn_id": "b", "model": "qdev::claude-opus-5.5",
        "credits": [{"turn_id": "a", "credits": 0.25}]}


def test_kiro_current_turns_credits_when_already_written(home, tmp_path):
    cwd = str(tmp_path / "proj")
    _kiro_log(home, cwd, _turn("a", credits=0.25) + _turn("b", credits=1.5))
    got = turn_usage.kiro_v3_turn_usage(cwd, SID)
    assert got["turn_id"] == "b"
    assert got["credits"] == [{"turn_id": "b", "credits": 1.5},
                              {"turn_id": "a", "credits": 0.25}]


def test_kiro_account_not_billed_in_credits(home, tmp_path):
    cwd = str(tmp_path / "proj")
    _kiro_log(home, cwd, _turn("a") + _turn("b", end=False))
    assert turn_usage.kiro_v3_turn_usage(cwd, SID)["credits"] == []


def test_kiro_model_falls_back_to_session_json(home, tmp_path):
    cwd = str(tmp_path / "proj")
    lines = [_rec({"type": "turn_start", "executionId": "a"}),
             _rec({"type": "assistant", "operationType": "Say", "content": "ok"})]
    _kiro_log(home, cwd, lines, session_json={"modelId": "auto"})
    assert turn_usage.kiro_v3_turn_usage(cwd, SID)["model"] == "auto"


def test_kiro_no_log_or_bad_session_id(home, tmp_path):
    cwd = str(tmp_path / "proj")
    assert turn_usage.kiro_v3_turn_usage(cwd, SID) is None
    assert turn_usage.kiro_v3_turn_usage(cwd, "../x") is None
    assert turn_usage.kiro_v3_turn_usage(None, SID) is None


@pytest.mark.parametrize("payload,claude,engine", [
    ({}, True, "claude-code"),
    ({"assistant_response": "x"}, False, "kiro-v2"),
    ({"last_assistant_message": "x"}, False, "unknown"),  # not Claude Code by env: not guessed
    ({"assistant_response": "x", "last_assistant_message": "x"}, False, "unknown"),
    ({}, False, "kiro-v3"),
])
def test_engine_of(payload, claude, engine, monkeypatch):
    monkeypatch.delenv("NEPTUNE_MEMORY_CLIENT", raising=False)
    assert turn_usage.engine_of(payload, claude_code=claude) == engine


@pytest.mark.parametrize("payload", [{}, {"assistant_response": "x"}])
def test_engine_of_unrecognised_client_is_unknown(payload, monkeypatch):
    monkeypatch.setenv("NEPTUNE_MEMORY_CLIENT", "kirocrew")
    assert turn_usage.engine_of(payload, claude_code=False) == "unknown"


def test_unknown_engine_reads_no_usage(home, tmp_path, monkeypatch):
    """An unknown harness's turn is recorded with its engine only: no Kiro
    session log or transcript is read for it."""
    monkeypatch.delenv("NEPTUNE_TASK_ID", raising=False)
    monkeypatch.setenv("NEPTUNE_MEMORY_CLIENT", "kirocrew")
    monkeypatch.setattr(turn_usage, "kiro_v3_turn_usage",
                        lambda *a, **k: pytest.fail("read a Kiro log for an unknown engine"))
    props, credits = turn_usage.turn_usage({"cwd": str(tmp_path), "session_id": SID},
                                           claude_code=False, started_at=None)
    assert props == {"engine": "unknown"} and credits == []


def test_engine_of_strands_worker(monkeypatch):
    monkeypatch.setenv("NEPTUNE_MEMORY_CLIENT", "strands")
    assert turn_usage.engine_of({"assistant_response": "x"}, claude_code=False) == "strands"


@pytest.mark.parametrize("value,expected", [
    ("T-0000a001", "T-0000a001"),
    ("task/T-0000a001", "T-0000a001"),
    ("https://g-example010.example.com/task/T-0000a001", "T-0000a001"),
    ("T-0000a001b2c3", "T-0000a001b2c3"),                 # 12-hex (backfill planner)
    ("task/T-0000a001b2c3", "T-0000a001b2c3"),
    ("T-0000a001b", None), ("T-0000a001b2c3d", None),     # neither 8 nor 12
    ("XT-0000a001", None), ("T-0000A001", None), ("", None),
])
def test_task_id_from_worker_env(value, expected, monkeypatch):
    monkeypatch.setenv("NEPTUNE_TASK_ID", value)
    assert turn_usage.task_id() == expected


def test_strands_usage_from_the_stop_payload():
    payload = {"nm_usage": {"model": "m\tx", "inputTokens": 10, "outputTokens": 4,
                            "cacheWriteInputTokens": 2, "totalTokens": 16}}
    assert turn_usage.strands_usage(payload) == {
        "model": "m", "input_tokens": 10, "output_tokens": 4,
        "cached_input_tokens": 0, "cache_creation_input_tokens": 2}
    assert turn_usage.strands_usage({"nm_usage": {"inputTokens": 0}}) is None
    assert turn_usage.strands_usage({"nm_usage": "x"}) is None
    assert turn_usage.strands_usage({}) is None


def test_claude_turn_without_a_start_records_no_tokens(home, monkeypatch):
    monkeypatch.delenv("NEPTUNE_TASK_ID", raising=False)
    path = _transcript(home, [_user(T0), _assistant("a", T0 + 1, input_tokens=5)])
    props, credits = turn_usage.turn_usage({"transcript_path": path}, claude_code=True,
                                           started_at=None, ended_at_ms=T0 + 10)
    assert props == {"engine": "claude-code"} and credits == []


def test_turn_usage_never_raises(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(turn_usage, "engine_of", boom)
    assert turn_usage.turn_usage({}, claude_code=False, started_at=T0) == ({}, [])


# ── the server's own Bedrock calls (neptune_memory/graph.py) ─────────────

class _Body:
    def __init__(self, doc):
        self._b = json.dumps(doc).encode()

    def read(self, *a):
        return self._b

    def close(self):
        pass


class _Bedrock:
    def __init__(self, doc):
        self.doc, self.calls = doc, []

    def invoke_model(self, **kw):
        self.calls.append(kw)
        return {"body": _Body(self.doc)}


@pytest.fixture
def graph_mod(monkeypatch):
    from neptune_memory import graph
    graph._reset_timing()
    yield graph
    graph._drain_timing()


def test_tokens_are_kept_per_purpose_and_model(graph_mod, monkeypatch):
    g = graph_mod
    monkeypatch.delenv("NEPTUNE_MEMORY_SUMMARY_MODEL", raising=False)
    monkeypatch.delenv("NEPTUNE_MEMORY_EMBEDDING_CONFIG", raising=False)
    monkeypatch.setattr(g, "_raw_query", lambda *a, **kw: [{"model": "amazon.titan-embed-text-v2:0"}])
    monkeypatch.setattr(g, "_embedding_model_cached", "amazon.titan-embed-text-v2:0")
    monkeypatch.setattr(g, "_get_bedrock",
                        lambda: _Bedrock({"embedding": [0.1] * 1024, "inputTextTokenCount": 11}))
    g._embed("hello")
    monkeypatch.setattr(g, "_get_bedrock", lambda: _Bedrock({
        "usage": {"inputTokens": 40, "outputTokens": 9},
        "output": {"message": {"content": [{"text": "short"}]}}}))
    assert g._generate_abstract("x" * 500, max_length=50) == "short"
    got = g._drain_timing()
    assert got["bedrock_embed_model"] == "amazon.titan-embed-text-v2:0"
    assert got["bedrock_embed_input_tokens"] == 11
    assert got["bedrock_summary_model"] == "amazon.nova-micro-v1:0"
    assert (got["bedrock_summary_input_tokens"], got["bedrock_summary_output_tokens"]) == (40, 9)
    assert (got["bedrock_input_tokens"], got["bedrock_output_tokens"]) == (51, 9)
    assert not any(k.startswith("bedrock_pdf_") for k in got)
    g._reset_timing()   # the fixture drains again


def test_summary_model_setting(graph_mod, monkeypatch):
    """NEPTUNE_MEMORY_SUMMARY_MODEL: unset or empty is the default model,
    another id is used as given, and ``off`` calls no model at all."""
    g = graph_mod
    calls = []

    class _Rec(_Bedrock):
        def invoke_model(self, **kw):
            calls.append(kw["modelId"])
            return super().invoke_model(**kw)

    doc = {"usage": {"inputTokens": 1, "outputTokens": 1},
           "output": {"message": {"content": [{"text": "short"}]}}}
    monkeypatch.setattr(g, "_get_bedrock", lambda: _Rec(doc))
    for value, model in ((None, g.DEFAULT_SUMMARY_MODEL), ("", g.DEFAULT_SUMMARY_MODEL),
                         (" us.amazon.nova-lite-v1:0 ", "us.amazon.nova-lite-v1:0")):
        if value is None:
            monkeypatch.delenv("NEPTUNE_MEMORY_SUMMARY_MODEL", raising=False)
        else:
            monkeypatch.setenv("NEPTUNE_MEMORY_SUMMARY_MODEL", value)
        assert g._generate_abstract("x" * 500, max_length=50) == "short"
        assert calls[-1] == model
    for off in ("off", "OFF"):
        monkeypatch.setenv("NEPTUNE_MEMORY_SUMMARY_MODEL", off)
        n = len(calls)
        assert g._generate_abstract("abc " * 100, max_length=10) == "abc abc ab..."
        assert len(calls) == n            # no Bedrock call
    assert g._generate_abstract("short", max_length=10) == "short"   # under the limit
    g._drain_timing()
    g._reset_timing()


def test_pdf_extraction_is_counted(graph_mod, monkeypatch):
    g = graph_mod
    monkeypatch.setattr(g, "_resource_s3_bucket", lambda: "b")

    class _S3:
        def get_object(self, **kw):
            return {"Body": _Body({})}

    monkeypatch.setattr(g, "_s3_client", lambda: _S3())
    monkeypatch.setattr(g, "_get_bedrock", lambda: _Bedrock({
        "usage": {"input_tokens": 1500, "output_tokens": 200},
        "content": [{"type": "text", "text": "the text"}]}))
    assert g._extract_pdf_text("s3://b/doc.pdf") == "the text"
    got = g._drain_timing()
    assert got["bedrock_pdf_model"] == g._PDF_EXTRACTION_MODEL
    assert (got["bedrock_pdf_input_tokens"], got["bedrock_pdf_output_tokens"]) == (1500, 200)
    assert (got["bedrock_input_tokens"], got["bedrock_output_tokens"]) == (1500, 200)
    g._reset_timing()


def test_nested_tool_call_keeps_the_outer_calls_tokens(graph_mod):
    g = graph_mod
    g._record_bedrock_usage("embed", "m-outer", input_tokens=3)
    g._reset_timing()                       # a nested tool call starts
    g._record_bedrock_usage("summary", "m-inner", input_tokens=5, output_tokens=1)
    inner = g._drain_timing()
    assert inner["bedrock_summary_model"] == "m-inner"
    assert "bedrock_embed_model" not in inner
    outer = g._drain_timing()
    assert (outer["bedrock_embed_model"], outer["bedrock_embed_input_tokens"]) == ("m-outer", 3)
    assert "bedrock_summary_model" not in outer
    g._reset_timing()


def test_a_second_model_for_one_purpose_is_marked_mixed(graph_mod):
    g = graph_mod
    g._record_bedrock_usage("embed", "m-a", input_tokens=3)
    g._record_bedrock_usage("embed", "m-a", input_tokens=2)
    assert g._timing.bedrock_embed_model == "m-a"
    g._record_bedrock_usage("embed", "m-b", input_tokens=4)
    g._record_bedrock_usage("embed", "m-a", input_tokens=1)
    got = g._drain_timing()
    assert got["bedrock_embed_model"] == g.BEDROCK_MIXED_MODELS
    assert got["bedrock_embed_input_tokens"] == 10
    g._reset_timing()


def test_bad_usage_values_count_as_zero(graph_mod):
    g = graph_mod
    g._record_bedrock_usage("embed", "m", input_tokens="12", output_tokens=-4)
    g._record_bedrock_usage("other", "m", input_tokens=True)
    got = g._drain_timing()
    assert got == {"bedrock_embed_model": "m"}
    g._reset_timing()


# ── the hooks, end to end ────────────────────────────────────────────────

@pytest.fixture
def run(tmp_path):
    d = tmp_path / "run"
    d.mkdir()
    import secrets
    from neptune_memory import session_identity
    session_identity.write_session_file(d, "s-" + secrets.token_hex(6))
    return d


def _env(home, extra=None):
    (home / "tmux").mkdir(exist_ok=True)
    env = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
           "NEPTUNE_MEMORY_EPISODE_STORAGE": "local",
           "NEPTUNE_MEMORY_TELEMETRY_DIR": str(home / "telemetry"),
           "TMUX_TMPDIR": str(home / "tmux")}  # no real tmux server
    env.update(extra or {})
    return env


def _hook(path, home, run_dir, payload, extra=None):
    r = subprocess.run([sys.executable, path], input=json.dumps(payload),
                       capture_output=True, text=True, env=_env(home, extra),
                       timeout=120, cwd=str(run_dir))
    assert r.returncode == 0, r.stderr
    return r


def _records(home, tool):
    recs = []
    for root, _dirs, files in os.walk(home / "telemetry"):
        for name in files:
            if name.endswith(".jsonl"):
                with open(os.path.join(root, name)) as f:
                    recs += [json.loads(line) for line in f if f'"{tool}"' in line]
    return [r for r in recs if r.get("Tool") == tool]


def _turn_pair(home, run_dir, payload, extra=None, response=None):
    _hook(SUBMIT_HOOK, home, run_dir,
          {"hook_event_name": "userPromptSubmit", "cwd": str(run_dir),
           "prompt": "secret prompt text", **payload}, extra)
    stop = {"hook_event_name": "Stop", "cwd": str(run_dir), **payload}
    if response is not None:
        stop.update(response)
    r = _hook(STOP_HOOK, home, run_dir, stop, extra)
    assert '"TurnUsage"' not in r.stderr, "hook telemetry leaked to stderr"
    return _records(home, "TurnUsage"), _records(home, "TurnCredits")


def test_hooks_emit_turn_usage_without_usage_data(home, run):
    """A turn whose harness records nothing we read: the record has the
    engine and duration only."""
    usage, credits = _turn_pair(home, run, {}, response={"assistant_response": "hi"})
    assert len(usage) == 1 and credits == []
    rec = usage[0]
    assert rec["engine"] == "kiro-v2" and rec["Component"] == "hooks"
    assert rec["episode_id"].startswith("episode/E-")
    assert rec["Duration"] == rec["turn_duration_ms"] > 0
    assert "input_tokens" not in rec and "model" not in rec
    assert "secret prompt text" not in json.dumps(rec)


def test_hooks_emit_tokens_for_claude_code(home, run):
    import time
    start = int(time.time() * 1000) - 1000   # before the prompt hook runs
    path = _transcript(home, [
        _user(start - 50_000), _assistant("old", start - 40_000, input_tokens=999),
    ])
    payload = {"session_id": "0f8d2c1e-aaaa-4bbb-8ccc-0000000000aa", "transcript_path": path}
    extra = {"NEPTUNE_MEMORY_CLIENT": "claude-code", "NEPTUNE_MEMORY_PROJECT_DIR": str(run)}
    _hook(SUBMIT_HOOK, home, run, {"hook_event_name": "UserPromptSubmit",
                                   "cwd": str(run), "prompt": "now", **payload}, extra)
    with open(path, "a") as f:   # the turn's model call, after the prompt
        f.write(json.dumps(_assistant("m1", int(time.time() * 1000) + 5,
                                      input_tokens=12, output_tokens=4)) + "\n")
    _hook(STOP_HOOK, home, run, {"hook_event_name": "Stop", "cwd": str(run),
                                 "last_assistant_message": "done", **payload}, extra)
    (rec,) = _records(home, "TurnUsage")
    assert rec["engine"] == "claude-code" and rec["model"] == "claude-opus-4-8"
    assert (rec["input_tokens"], rec["output_tokens"]) == (12, 4)
    assert rec["usage_source"] == "claude-code-transcript"
    assert "usage_partial" not in rec


def test_hooks_emit_credits_for_kiro_v3(home, run):
    cwd = str(run)
    _kiro_log(home, cwd, _turn("a", credits=0.5) + _turn("b", end=False))
    usage, credits = _turn_pair(home, run, {"session_id": SID})
    (rec,) = usage
    assert rec["engine"] == "kiro-v3" and rec["kiro_turn_id"] == "b"
    assert rec["model"] == "qdev::claude-opus-5.5"
    (c,) = credits
    assert (c["kiro_turn_id"], c["credits"], c["usage_source"]) == ("a", 0.5, "kiro-session-log")
    assert c["scope_id"] == rec["scope_id"]


def test_turn_usage_is_written_when_the_episode_write_fails(home, run):
    """Graph mode with no reachable graph: no episode id can be made and no
    episode is stored, but the turn still used what it used, so its
    TurnUsage record is written, without episode_id."""
    _hook(SUBMIT_HOOK, home, run, {"hook_event_name": "userPromptSubmit",
                                   "cwd": str(run), "prompt": "p"})
    subprocess.run([sys.executable, STOP_HOOK],
                   input=json.dumps({"hook_event_name": "Stop", "cwd": str(run),
                                     "assistant_response": "hi"}),
                   capture_output=True, text=True, cwd=str(run), timeout=120,
                   env=_env(home, {"NEPTUNE_MEMORY_EPISODE_STORAGE": "graph",
                                   "NEPTUNE_GRAPH_ID": "g-nonexistent0",
                                   "AWS_EC2_METADATA_DISABLED": "true",
                                   "AWS_CONFIG_FILE": os.devnull,
                                   "AWS_SHARED_CREDENTIALS_FILE": os.devnull}))
    (rec,) = _records(home, "TurnUsage")
    assert "episode_id" not in rec
    assert rec["engine"] == "kiro-v2" and rec["turn_duration_ms"] > 0


def test_no_turn_usage_without_an_episode(home, run):
    _hook(STOP_HOOK, home, run, {"hook_event_name": "Stop", "cwd": str(run),
                                 "assistant_response": "hi"})   # no saved prompt
    assert _records(home, "TurnUsage") == []


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
