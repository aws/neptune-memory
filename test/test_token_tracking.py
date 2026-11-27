#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Token tracking tests.

Unit tests run standalone (no container, no kiro-cli session needed).
Integration test requires kiro-cli + agent config.

Run:
  python3 -m pytest test/test_token_tracking.py

Each fixed check() of the former script is one pytest case, in the script's
order (T1 hook unit, T2 integration, T3 reporter). Each loop over log lines
is ONE case that checks every line and fails once, listing every bad line.
The cases share state in module globals, as the script's locals did.
"""
import json, os, shutil, subprocess, sys, tempfile, time
from pathlib import Path

import pytest

# kiro-cli cold start on Fargate 4-vCPU takes 50-60s (8s locally).
# This covers the full subprocess.run() — from fork to exit.
# See also: test_110_integration_kiro_cli.py, test_111_tooltrap_integration.py.
KIRO_STARTUP_TIMEOUT = 90

ROOT = Path(__file__).resolve().parent.parent
HOOK = ROOT / "hooks" / "track-tokens.py"
REPORT = ROOT / "bin" / "token-report"

_LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]")

#: Shared state between cases (the script's locals).
T1 = {}
T2 = {}
T3 = {}


@pytest.fixture(scope="module", autouse=True)
def _restore_state():
    """Restore os.environ and sys.path, and remove temp dirs, at module end:
    another file may share the pytest process."""
    saved_env = os.environ.copy()
    saved_path = list(sys.path)
    yield
    for d in (T1.get("tmpdir"), T2.get("tmpdir"), T3.get("tmpdir")):
        if d:
            shutil.rmtree(d, ignore_errors=True)
    os.environ.clear()
    os.environ.update(saved_env)
    sys.path[:] = saved_path


def _in_kiro_shard():
    # The script failed (not skipped) on a Fargate shard (NM_SHARD_ID);
    # a kiro_auth shard sets NM_SHARD_KIRO_AUTH=1.
    return bool(os.environ.get("NM_SHARD_ID")) or os.environ.get("NM_SHARD_KIRO_AUTH") == "1"


def _not_applicable(reason):
    if _in_kiro_shard():
        pytest.fail(reason, pytrace=False)
    pytest.skip(reason)


def _run_dir(base, sid):
    """USI v10.1: the hook reads its session only from the cwd's
    state file. Simulate the launcher: a run dir holding the session."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from neptune_memory.session_identity import write_session_file
    d = Path(base) / ("run-" + sid.rsplit("-", 1)[-1])
    d.mkdir(parents=True, exist_ok=True)
    write_session_file(d, sid)
    return str(d)


# ---------------------------------------------------------------- T1

def _t1_tmpdir():
    if "tmpdir" not in T1:
        # Isolated tmpdir — never touches real state
        T1["tmpdir"] = tempfile.mkdtemp(prefix="neptune-token-test-")
        T1["log_path"] = Path(T1["tmpdir"]) / "neptune-memory" / "tokens.log"
    return T1["tmpdir"]


def _t1_log():
    _t1_tmpdir()
    log_path = T1["log_path"]
    assert log_path.exists(), f"log file missing: {log_path} (the script stopped T1 here)"
    return log_path


def _run_hook(stdin_data, sid, extra_env=None):
    tmpdir = _t1_tmpdir()
    env = {**os.environ, "TMUX_PANE": "%0", "XDG_STATE_HOME": tmpdir, **(extra_env or {})}
    return subprocess.run(
        [sys.executable, str(HOOK)],
        input=stdin_data, capture_output=True, text=True, env=env, timeout=5,
        cwd=_run_dir(tmpdir, sid),
    )


_HOOK_CASES = {
    "prompt": '{"hook_event_name":"userPromptSubmit","prompt":"hello world test prompt text","cwd":"/tmp/test"}',
    "tool": '{"hook_event_name":"postToolUse","tool_name":"ScopeList","tool_input":{"kind":"project"},"tool_response":{"results":[1,2,3]},"cwd":"/tmp/test"}',
    "response": '{"hook_event_name":"stop","assistant_response":"Here are the results of the query.","cwd":"/tmp/test"}',
}


def _hook_exit(cat):
    r = _run_hook(_HOOK_CASES[cat], "session/s-0000abcd0001", {"NEPTUNE_TASK_ID": "T-unittest"})
    assert r.returncode == 0, f"rc={r.returncode} stderr={r.stderr[:100]}"


def test_hook_exit_0_for_prompt():
    _hook_exit("prompt")


def test_hook_exit_0_for_tool():
    _hook_exit("tool")


def test_hook_exit_0_for_response():
    _hook_exit("response")


def test_log_file_created():
    _t1_tmpdir()
    assert T1["log_path"].exists(), f"expected {T1['log_path']}"
    all_lines = T1["log_path"].read_text().strip().split("\n")
    T1["header_lines"] = [l for l in all_lines if l.startswith("#")]
    T1["data_lines"] = [l for l in all_lines if not l.startswith("#")]


def test_header_line_present():
    _t1_log()
    assert len(T1["header_lines"]) == 1, f"got {len(T1['header_lines'])} headers"


def test_3_data_lines_written():
    _t1_log()
    assert len(T1["data_lines"]) == 3, f"got {len(T1['data_lines'])}"


def test_data_lines_fields():
    """Loop: every data line has 9 fields, int tokens, task_id and session."""
    _t1_log()
    bad = []
    # Validate ALL data lines, not just the first
    for i, line in enumerate(T1["data_lines"]):
        parts = line.split("\t")
        if len(parts) != 9:
            bad.append(f"line {i+1} has 9 fields: got {len(parts)}: {line[:80]}")
            continue
        tok = parts[8].lstrip("~")
        if not tok.isdigit():
            bad.append(f"line {i+1} tokens is int: got '{parts[8]}'")
        if parts[5] != "T-unittest":
            bad.append(f"line {i+1} task_id correct: got '{parts[5]}'")
        if parts[4] != "s-0000abcd0001":
            bad.append(f"line {i+1} session correct: got '{parts[4]}'")
    assert not bad, "\n".join(bad)


def test_log_file_permissions_0o600():
    mode = oct(_t1_log().stat().st_mode & 0o777)
    assert mode == "0o600", f"got {mode}"


_MALFORMED = {
    "empty_stdin": "",
    "invalid_json": "{broken json",
    "unknown_hook": '{"hook_event_name":"unknown"}',
    "missing_prompt_field": '{"hook_event_name":"userPromptSubmit"}',
    "null_prompt": '{"hook_event_name":"userPromptSubmit","prompt":null}',
    "empty_prompt": '{"hook_event_name":"userPromptSubmit","prompt":""}',
}


def _no_crash(key):
    _t1_log()  # the script returned before these when the log was missing
    r = _run_hook(_MALFORMED[key], "session/s-0000abcd0002")
    assert r.returncode == 0, f"rc={r.returncode} stderr={r.stderr[:100]}"


def test_no_crash_on_empty_stdin():
    _no_crash("empty_stdin")


def test_no_crash_on_invalid_json():
    _no_crash("invalid_json")


def test_no_crash_on_unknown_hook():
    _no_crash("unknown_hook")


def test_no_crash_on_missing_prompt_field():
    _no_crash("missing_prompt_field")


def test_no_crash_on_null_prompt():
    _no_crash("null_prompt")


def test_no_crash_on_empty_prompt():
    _no_crash("empty_prompt")


def test_malformed_inputs_produced_no_new_lines():
    post = [l for l in _t1_log().read_text().strip().split("\n") if not l.startswith("#")]
    assert len(post) == 3, f"got {len(post)} (expected 3)"


def test_injection_test_exit_0():
    _t1_log()
    # Test field injection — tabs/newlines in cwd should be sanitized
    injected = json.dumps({"hook_event_name": "userPromptSubmit",
                           "prompt": "test injection payload here",
                           "cwd": "/tmp/evil\tnewfield\nline2"})
    r = _run_hook(injected, "session/s-0000abcd0003")
    T1["injected_rc"] = r.returncode
    assert r.returncode == 0


def test_injected_tabs_sanitized():
    inject_lines = [l for l in _t1_log().read_text().strip().split("\n")
                    if not l.startswith("#") and "s-0000abcd0003" in l]
    if not inject_lines:
        # The script made no check here (silently): skip, never fail.
        pytest.skip("no injected line logged (the script made no check)")
    parts = inject_lines[0].split("\t")
    assert len(parts) == 9, f"got {len(parts)} fields (injection broke format)"


# ---------------------------------------------------------------- T2

def _hook_commands(cfg, event):
    """The commands of an agent config's hooks for event, in either form
    kiro-cli takes (bin/setup reads both): {event: [{"command": ...}]}, or
    [{"trigger": event, "action": {"command": ...}}]."""
    hooks = cfg.get("hooks")
    if isinstance(hooks, dict):
        entries = hooks.get(event, [])
        return [h.get("command", "") for h in entries if isinstance(h, dict)]
    if isinstance(hooks, list):
        out = []
        for h in hooks:
            if isinstance(h, dict) and h.get("trigger") == event:
                action = h.get("action") if isinstance(h.get("action"), dict) else {}
                out.append(action.get("command") or h.get("command") or "")
        return out
    return []


def _t2_endpoint():
    return (os.environ.get("NEPTUNE_GRAPH_ID", "local"),
            os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:8192"))


def _t2_guard():
    """The session targets the env graph, defaulting (as the script did)
    to local / http://localhost:8192. Never a remote graph."""
    gid, ep = _t2_endpoint()
    if not any(h in ep for h in _LOCAL_HOSTS):
        pytest.fail(f"T2 requires a local NEPTUNE_ANALYTICS_ENDPOINT_URL; got {ep!r}", pytrace=False)
    if not gid or gid.startswith("g-"):
        pytest.fail("NEPTUNE_GRAPH_ID must name a local test graph", pytrace=False)


def _t2_config():
    _t2_guard()
    if "config_path" not in T2:
        T2["config_path"] = None
        for p in (ROOT / ".kiro/agents/NeptuneMemory.json",
                  Path.home() / ".kiro/agents/NeptuneMemory.json"):
            if p.exists():
                T2["config_path"] = p
                T2["cfg"] = json.loads(p.read_text())
                break
    if T2["config_path"] is None:
        _not_applicable("no NeptuneMemory.json agent config (bin/setup writes it)")


def _t2_session():
    """Run the kiro-cli session once; later T2 cases read its results."""
    _t2_config()
    if not shutil.which("kiro-cli"):
        _not_applicable("no kiro-cli on PATH")
    if "result" not in T2:
        T2["tmpdir"] = tempfile.mkdtemp(prefix="neptune-token-integ-")
        T2["log_path"] = Path(T2["tmpdir"]) / "neptune-memory" / "tokens.log"
        gid, ep = _t2_endpoint()
        env = {**os.environ, "NEPTUNE_GRAPH_ID": gid, "NEPTUNE_ANALYTICS_ENDPOINT_URL": ep,
               "NEPTUNE_MEMORY_S3_BUCKET": "neptune-memory-local",
               "AWS_DEFAULT_REGION": "us-east-1", "XDG_STATE_HOME": T2["tmpdir"]}
        T2["result"] = subprocess.run(
            ["kiro-cli", "chat", "--no-interactive", "--trust-all-tools",
             "--agent", "NeptuneMemory",
             "Call ScopeList to list scopes. Then say DONE."],
            capture_output=True, text=True, env=env,
            cwd=str(ROOT), timeout=KIRO_STARTUP_TIMEOUT)
        time.sleep(1)
    return T2["result"]


def _t2_lines():
    _t2_session()
    assert T2["log_path"].exists(), "tokens.log missing after session (the script stopped T2 here)"
    lines = [l for l in T2["log_path"].read_text().strip().split("\n") if not l.startswith("#")]
    cats = set()
    for l in lines:
        parts = l.split("\t")
        if len(parts) >= 9:
            cats.add(parts[6])
    return lines, cats


def test_track_tokens_in_agent_config():
    _t2_config()
    has_track = any("track-tokens" in c for c in _hook_commands(T2["cfg"], "postToolUse"))
    assert has_track, f"track-tokens not in {T2['config_path'].name}"


def test_kiro_cli_exit_0():
    r = _t2_session()
    assert r.returncode == 0, f"rc={r.returncode}"


def test_tokens_log_exists_after_session():
    _t2_session()
    assert T2["log_path"].exists()


def test_at_least_2_events_logged():
    lines, _ = _t2_lines()
    assert len(lines) >= 2, f"got {len(lines)}"


def test_prompt_event_present():
    _, cats = _t2_lines()
    assert "prompt" in cats, f"cats={cats}"


def test_tool_event_present():
    _, cats = _t2_lines()
    assert "tool" in cats, f"cats={cats}"


def test_response_event_present():
    _, cats = _t2_lines()
    assert "response" in cats, f"cats={cats}"


def test_integ_lines_fields():
    """Loop: every logged line has 9 fields and int tokens."""
    lines, _ = _t2_lines()
    bad = []
    for i, line in enumerate(lines):
        parts = line.split("\t")
        if len(parts) != 9:
            bad.append(f"integ line {i+1} has 9 fields: got {len(parts)}: {line[:80]}")
            continue
        if not parts[8].lstrip("~").isdigit():
            bad.append(f"integ line {i+1} tokens is int: got '{parts[8]}'")
    assert not bad, "\n".join(bad)


# ---------------------------------------------------------------- T3

def _t3_run():
    if "result" not in T3:
        # Create synthetic log with known data in tmpdir
        T3["tmpdir"] = tempfile.mkdtemp(prefix="neptune-token-report-")
        log_dir = Path(T3["tmpdir"]) / "neptune-memory"
        log_dir.mkdir(parents=True)
        now = int(time.time())
        lines = [
            "#ts\tcwd\twindow\tpane\tsession\ttask_id\tcategory\ttool\t~tokens",
            f"{now}\t~/test\twin1\t%1\tsess1\tT-abc\tprompt\t-\t100",
            f"{now}\t~/test\twin1\t%1\tsess1\tT-abc\ttool\tGraphSearch\t500",
            f"{now}\t~/test\twin1\t%1\tsess1\tT-abc\tresponse\t-\t200",
        ]
        (log_dir / "tokens.log").write_text("\n".join(lines) + "\n")
        env = {**os.environ, "XDG_STATE_HOME": T3["tmpdir"]}
        T3["result"] = subprocess.run(
            [sys.executable, str(REPORT), "--json"],
            capture_output=True, text=True, env=env, timeout=5)
    return T3["result"]


def _t3_data():
    r = _t3_run()
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError:
        # The script replaced its 4 JSON checks with one failing
        # "reporter valid JSON" check: each of the 4 cases fails here.
        pytest.fail(f"reporter valid JSON: {r.stdout[:100]}", pytrace=False)


def _t3_tokens(cat):
    data = _t3_data()
    key = list(data.keys())[0] if data else None
    if not key:
        # The script made no content checks here (silently): skip.
        pytest.skip("reporter returned no rows (the script made no check)")
    return data[key].get(cat)


def test_reporter_exit_0():
    r = _t3_run()
    assert r.returncode == 0, r.stderr[:100]


def test_reporter_returns_dict():
    assert isinstance(_t3_data(), dict)


def test_prompt_tokens_correct():
    v = _t3_tokens("prompt")
    assert v == 100, f"got {v}"


def test_tool_tokens_correct():
    v = _t3_tokens("tool")
    assert v == 500, f"got {v}"


def test_response_tokens_correct():
    v = _t3_tokens("response")
    assert v == 200, f"got {v}"


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
