#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Token tracking tests.

Unit tests run standalone (no container, no kiro-cli session needed).
Integration test requires kiro-cli + agent config.

Run:
  python3 test/test_token_tracking.py
"""
import json, os, subprocess, sys, tempfile, time
from pathlib import Path

# kiro-cli cold start on Fargate 4-vCPU takes 50-60s (8s locally).
# This covers the full subprocess.run() — from fork to exit.
# See also: test_110_integration_kiro_cli.py, test_111_tooltrap_integration.py.
KIRO_STARTUP_TIMEOUT = 90

HOOK = Path(__file__).resolve().parent.parent / "hooks" / "track-tokens.py"
REPORT = Path(__file__).resolve().parent.parent / "bin" / "token-report"

PASS = 0
FAIL = 0


def check(name, condition, detail=""):
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name}: {detail}")


def _run_dir(base, sid):
    """USI v10.1: the hook reads its session only from the cwd's
    state file. Simulate the launcher: a run dir holding the session."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from neptune_memory.session_identity import write_session_file
    d = Path(base) / ("run-" + sid.rsplit("-", 1)[-1])
    d.mkdir(parents=True, exist_ok=True)
    write_session_file(d, sid)
    return str(d)


def test_hook_unit():
    """Unit test: hook script parses events and writes log."""
    print("\n[T1] Hook unit tests")

    # Isolated tmpdir — never touches real state
    tmpdir = tempfile.mkdtemp(prefix="neptune-token-test-")
    log_path = Path(tmpdir) / "neptune-memory" / "tokens.log"

    cases = [
        ('{"hook_event_name":"userPromptSubmit","prompt":"hello world test prompt text","cwd":"/tmp/test"}', "prompt"),
        ('{"hook_event_name":"postToolUse","tool_name":"ScopeList","tool_input":{"kind":"project"},"tool_response":{"results":[1,2,3]},"cwd":"/tmp/test"}', "tool"),
        ('{"hook_event_name":"stop","assistant_response":"Here are the results of the query.","cwd":"/tmp/test"}', "response"),
    ]

    for stdin_data, expected_cat in cases:
        env = {**os.environ, "TMUX_PANE": "%0",
               "NEPTUNE_TASK_ID": "T-unittest",
               "XDG_STATE_HOME": tmpdir}
        result = subprocess.run(
            [sys.executable, str(HOOK)],
            input=stdin_data, capture_output=True, text=True, env=env, timeout=5,
            cwd=_run_dir(tmpdir, "session/s-0000abcd0001"),
        )
        check(f"hook exit 0 for {expected_cat}", result.returncode == 0,
              f"rc={result.returncode} stderr={result.stderr[:100]}")

    # Verify log was written
    check("log file created", log_path.exists(), f"expected {log_path}")
    if not log_path.exists():
        return

    all_lines = log_path.read_text().strip().split("\n")
    header_lines = [l for l in all_lines if l.startswith("#")]
    data_lines = [l for l in all_lines if not l.startswith("#")]

    check("header line present", len(header_lines) == 1,
          f"got {len(header_lines)} headers")
    check("3 data lines written", len(data_lines) == 3,
          f"got {len(data_lines)}")

    # Validate ALL data lines, not just the first
    for i, line in enumerate(data_lines):
        parts = line.split("\t")
        check(f"line {i+1} has 9 fields", len(parts) == 9,
              f"got {len(parts)}: {line[:80]}")
        if len(parts) == 9:
            tok = parts[8].lstrip("~")
            check(f"line {i+1} tokens is int", tok.isdigit(),
                  f"got '{parts[8]}'")
            check(f"line {i+1} task_id correct", parts[5] == "T-unittest",
                  f"got '{parts[5]}'")
            check(f"line {i+1} session correct", parts[4] == "s-0000abcd0001",
                  f"got '{parts[4]}'")

    # Verify permissions (should be 0o600)
    mode = oct(log_path.stat().st_mode & 0o777)
    check("log file permissions 0o600", mode == "0o600", f"got {mode}")

    # Test malformed input — should not crash
    malformed_cases = [
        ("", "empty stdin"),
        ("{broken json", "invalid json"),
        ('{"hook_event_name":"unknown"}', "unknown hook"),
        ('{"hook_event_name":"userPromptSubmit"}', "missing prompt field"),
        ('{"hook_event_name":"userPromptSubmit","prompt":null}', "null prompt"),
        ('{"hook_event_name":"userPromptSubmit","prompt":""}', "empty prompt (0 tokens)"),
    ]
    for stdin_data, desc in malformed_cases:
        env = {**os.environ, "TMUX_PANE": "%0", "XDG_STATE_HOME": tmpdir}
        result = subprocess.run(
            [sys.executable, str(HOOK)],
            input=stdin_data, capture_output=True, text=True, env=env, timeout=5,
            cwd=_run_dir(tmpdir, "session/s-0000abcd0002"),
        )
        check(f"no crash on {desc}", result.returncode == 0,
              f"rc={result.returncode} stderr={result.stderr[:100]}")

    # Verify no new lines from malformed input (all should be no-ops)
    post_lines = [l for l in log_path.read_text().strip().split("\n") if not l.startswith("#")]
    check("malformed inputs produced no new lines", len(post_lines) == 3,
          f"got {len(post_lines)} (expected 3)")

    # Test field injection — tabs/newlines in cwd should be sanitized
    injected = json.dumps({"hook_event_name": "userPromptSubmit",
                           "prompt": "test injection payload here",
                           "cwd": "/tmp/evil\tnewfield\nline2"})
    env = {**os.environ, "TMUX_PANE": "%0", "XDG_STATE_HOME": tmpdir}
    result = subprocess.run(
        [sys.executable, str(HOOK)],
        input=injected, capture_output=True, text=True, env=env, timeout=5,
        cwd=_run_dir(tmpdir, "session/s-0000abcd0003"),
    )
    check("injection test exit 0", result.returncode == 0)
    inject_lines = [l for l in log_path.read_text().strip().split("\n")
                    if not l.startswith("#") and "s-0000abcd0003" in l]
    if inject_lines:
        parts = inject_lines[0].split("\t")
        check("injected tabs sanitized", len(parts) == 9,
              f"got {len(parts)} fields (injection broke format)")

    # Cleanup
    import shutil
    shutil.rmtree(tmpdir, ignore_errors=True)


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


def test_hook_integration():
    """Integration test: deploy agent, run session, verify tracking."""
    print("\n[T2] Hook integration (kiro-cli headless)")

    # Find agent config — skip if not available
    project_dir = Path(__file__).resolve().parent.parent
    config_candidates = [
        project_dir / ".kiro/agents/NeptuneMemory.json",
        Path.home() / ".kiro/agents/NeptuneMemory.json",
    ]
    config_found = False
    for config_path in config_candidates:
        if config_path.exists():
            cfg = json.loads(config_path.read_text())
            has_track = any("track-tokens" in c for c in _hook_commands(cfg, "postToolUse"))
            check(f"track-tokens in {config_path.name}", has_track)
            config_found = True
            break
    # A Fargate shard (NM_SHARD_ID) runs bin/setup for this test and has
    # kiro-cli: there a missing one is a failure, elsewhere a skip.
    in_shard = bool(os.environ.get("NM_SHARD_ID"))
    if not config_found:
        if in_shard:
            check("agent config found", False, "no NeptuneMemory.json: bin/setup failed?")
        else:
            print("  - SKIP: no NeptuneMemory.json agent config (bin/setup writes it)")
        return
    import shutil
    if not shutil.which("kiro-cli"):
        if in_shard:
            check("kiro-cli on PATH", False, "not found")
        else:
            print("  - SKIP: no kiro-cli on PATH")
        return

    # Use isolated tmpdir
    tmpdir = tempfile.mkdtemp(prefix="neptune-token-integ-")
    log_path = Path(tmpdir) / "neptune-memory" / "tokens.log"

    env = {
        **os.environ,
        "NEPTUNE_GRAPH_ID": os.environ.get("NEPTUNE_GRAPH_ID", "local"),
        "NEPTUNE_ANALYTICS_ENDPOINT_URL": os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:8192"),
        "NEPTUNE_MEMORY_S3_BUCKET": "neptune-memory-local",
        "AWS_DEFAULT_REGION": "us-east-1",
        "XDG_STATE_HOME": tmpdir,
    }

    result = subprocess.run(
        ["kiro-cli", "chat", "--no-interactive", "--trust-all-tools",
         "--agent", "NeptuneMemory",
         "Call ScopeList to list scopes. Then say DONE."],
        capture_output=True, text=True, env=env,
        cwd=str(project_dir), timeout=KIRO_STARTUP_TIMEOUT
    )
    check("kiro-cli exit 0", result.returncode == 0, f"rc={result.returncode}")

    time.sleep(1)
    check("tokens.log exists after session", log_path.exists())
    if not log_path.exists():
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)
        return

    lines = [l for l in log_path.read_text().strip().split("\n") if not l.startswith("#")]
    check("at least 2 events logged", len(lines) >= 2, f"got {len(lines)}")

    cats = set()
    for l in lines:
        parts = l.split("\t")
        if len(parts) >= 9:
            cats.add(parts[6])
    check("prompt event present", "prompt" in cats, f"cats={cats}")
    check("tool event present", "tool" in cats, f"cats={cats}")
    check("response event present", "response" in cats, f"cats={cats}")

    # Validate ALL lines
    for i, line in enumerate(lines):
        parts = line.split("\t")
        check(f"integ line {i+1} has 9 fields", len(parts) == 9,
              f"got {len(parts)}: {line[:80]}")
        if len(parts) == 9:
            tok = parts[8].lstrip("~")
            check(f"integ line {i+1} tokens is int", tok.isdigit(),
                  f"got '{parts[8]}'")

    import shutil
    shutil.rmtree(tmpdir, ignore_errors=True)


def test_reporter():
    """Test bin/token-report reads log correctly."""
    print("\n[T3] Reporter")

    # Create synthetic log with known data in tmpdir
    tmpdir = tempfile.mkdtemp(prefix="neptune-token-report-")
    log_dir = Path(tmpdir) / "neptune-memory"
    log_dir.mkdir(parents=True)
    log_file = log_dir / "tokens.log"

    now = int(time.time())
    lines = [
        "#ts\tcwd\twindow\tpane\tsession\ttask_id\tcategory\ttool\t~tokens",
        f"{now}\t~/test\twin1\t%1\tsess1\tT-abc\tprompt\t-\t100",
        f"{now}\t~/test\twin1\t%1\tsess1\tT-abc\ttool\tGraphSearch\t500",
        f"{now}\t~/test\twin1\t%1\tsess1\tT-abc\tresponse\t-\t200",
    ]
    log_file.write_text("\n".join(lines) + "\n")

    env = {**os.environ, "XDG_STATE_HOME": tmpdir}
    result = subprocess.run(
        [sys.executable, str(REPORT), "--json"],
        capture_output=True, text=True, env=env, timeout=5
    )
    check("reporter exit 0", result.returncode == 0, result.stderr[:100])

    try:
        data = json.loads(result.stdout)
        check("reporter returns dict", isinstance(data, dict))
        # Verify content
        key = list(data.keys())[0] if data else None
        if key:
            check("prompt tokens correct", data[key].get("prompt") == 100,
                  f"got {data[key].get('prompt')}")
            check("tool tokens correct", data[key].get("tool") == 500,
                  f"got {data[key].get('tool')}")
            check("response tokens correct", data[key].get("response") == 200,
                  f"got {data[key].get('response')}")
    except json.JSONDecodeError:
        check("reporter valid JSON", False, result.stdout[:100])

    import shutil
    shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    print("=== Token Tracking Tests ===")
    test_hook_unit()
    test_hook_integration()
    test_reporter()

    print(f"\n{'='*40}")
    print(f"  {PASS} passed, {FAIL} failed")
    sys.exit(0 if FAIL == 0 else 1)
