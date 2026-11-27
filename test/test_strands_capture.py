#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Strands worker capture: turns and tool calls.

strands-worker's CaptureBridge maps Strands lifecycle events onto the
NeptuneMemory hook payloads and runs the real hook scripts. These tests run
those real hooks (userPromptSubmit, tooltrap.py, stop) in local storage mode
against temp directories, so no graph or AWS access is needed.

Also covers the anonymous-worker session contract (unified-session-identity
v8, Layer 3a): worker-loop writes {run_dir}/neptune-memory-state/session-id,
and strands-worker reads env > disk and never mints a session.

Graph storage (Episode in the worker Session, ToolActions under it) needs
the MCP server to create the Session, so it is verified end to end through
worker-loop rather than here.
"""

import ast
import gzip
import importlib.machinery
import importlib.util
import json
import os
import re
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
import time
from unittest.mock import patch  # patch.dict(os.environ, ...) only — env as input

import pytest

REPO = Path(__file__).resolve().parent.parent
HOOKS = str(REPO / "hooks")


def _load_strands_worker():
    loader = importlib.machinery.SourceFileLoader(
        "strands_worker_capture", str(REPO / "bin" / "strands-worker"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


_sw = _load_strands_worker()


from neptune_memory import session_identity as _si  # noqa: E402

# worker-loop's run-session helpers are the shared USI ones (Layer 1b).
_wl = types.SimpleNamespace(_mint_session_id=_si.mint_session_id,
                            _write_session_file=_si.write_session_file,
                            SESSION_STATE_DIRNAME=_si.STATE_DIR_NAME)

SID = "session/s-1234abcd"


def _tool_use(i):
    return {"name": "TaskGet", "input": {"task_id": f"T-0000000{i}"},
            "toolUseId": f"tooluse_{i}"}


def _result(tu, text="ok"):
    return {"toolUseId": tu["toolUseId"], "status": "success",
            "content": [{"text": text}]}


class _CaptureEnv(unittest.TestCase):
    """Temp episode / tool-event dirs, local storage, no graph."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.cwd = t / "run"
        self.cwd.mkdir()
        self.ep_dir = t / "episodes"
        self.te_dir = t / "tool-events"
        env = {
            "HOME": str(t),  # never the developer's real home
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "USER": os.environ.get("USER", "test"),
            "NEPTUNE_MEMORY_EPISODE_DIR": str(self.ep_dir),
            "NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(self.te_dir),
            "NEPTUNE_MEMORY_EPISODE_STORAGE": "local",
        }
        p = patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        # worker-loop writes the run dir's session file before the worker
        # starts; the hooks read it there (the only channel).
        from neptune_memory.session_identity import write_session_file
        write_session_file(self.cwd, SID)
        self.bridge = _sw.CaptureBridge(HOOKS, str(self.cwd), SID)

    def tool_events(self):
        out = []
        for f in self.te_dir.rglob("*.jsonl"):
            out.extend(json.loads(l) for l in f.read_text().splitlines() if l.strip())
        return out

    def episodes(self):
        out = []
        for f in self.ep_dir.rglob("*"):
            if f.is_file():
                opener = gzip.open if f.suffix == ".gz" else open
                with opener(f, "rt") as fh:
                    out.extend(json.loads(l) for l in fh if l.strip())
        return out


class TestCaptureBridgeRealHooks(_CaptureEnv):

    def test_prompt_submit_keeps_prompt(self):
        text = self.bridge.prompt_submit("Do the thing")
        self.assertTrue(text.endswith("Do the thing"))
        self.assertEqual(self.bridge.failures, 0)

    def test_tool_calls_recorded_with_tool_use_id_under_parallel_completion(self):
        E = types.SimpleNamespace
        for i in range(2):
            self.bridge._before_tool(E(tool_use=_tool_use(i)))
        for i in (1, 0):  # complete out of order, as parallel calls can
            tu = _tool_use(i)
            self.bridge._after_tool(E(tool_use=tu, result=_result(tu), exception=None))
        ev = self.tool_events()
        self.assertEqual([(e["event"], e["tool_use_id"]) for e in ev], [
            ("preToolUse", "tooluse_0"), ("preToolUse", "tooluse_1"),
            ("postToolUse", "tooluse_1"), ("postToolUse", "tooluse_0")])
        self.assertTrue(all(e["session"] == "s-1234abcd" for e in ev))
        post = {e["tool_use_id"]: e for e in ev if e["event"] == "postToolUse"}
        self.assertEqual(post["tooluse_0"]["output"]["toolUseId"], "tooluse_0")
        self.assertEqual(self.bridge.tool_calls, 2)
        self.assertEqual(self.bridge.failures, 0)

    def test_tool_exception_recorded(self):
        E = types.SimpleNamespace
        tu = _tool_use(0)
        self.bridge._after_tool(E(tool_use=tu, result=_result(tu, "boom"),
                                  exception=RuntimeError("tool blew up")))
        (ev,) = self.tool_events()
        self.assertIn("tool blew up", ev["tool_error"])

    def test_turn_writes_episode_in_session_and_consumes_tool_events(self):
        E = types.SimpleNamespace
        self.bridge.prompt_submit("Read the task")
        tu = _tool_use(0)
        self.bridge._before_tool(E(tool_use=tu))
        self.bridge._after_tool(E(tool_use=tu, result=_result(tu), exception=None))
        self.bridge.stop("Done: task read.")
        (ep,) = self.episodes()
        self.assertTrue(ep["memory:session_id"].endswith(SID))
        self.assertEqual(ep["dcterms:description"], "Read the task")
        self.assertEqual(ep["memory:agentResponse"], "Done: task read.")
        self.assertEqual(self.tool_events(), [], "stop hook consumes the turn's events")
        self.assertEqual(self.bridge.failures, 0)

    def turn_usage_records(self):
        recs = []
        for f in (Path(os.environ["HOME"]) / ".local" / "share" / "neptune-memory"
                  / "telemetry").rglob("*.jsonl"):
            recs += [json.loads(l) for l in f.read_text().splitlines() if '"TurnUsage"' in l]
        return [r for r in recs if r.get("Tool") == "TurnUsage"]

    def test_turn_usage_carries_strands_tokens_and_task(self):
        """A worker turn's TurnUsage has the engine, the task and the token
        counts Strands recorded from Bedrock, as kiro-cli worker turns do."""
        with patch.dict(os.environ, {"NEPTUNE_TASK_ID": "T-0000a001"}):
            bridge = _sw.CaptureBridge(HOOKS, str(self.cwd), SID)
        self.assertEqual(bridge.env["NEPTUNE_MEMORY_CLIENT"], "strands")
        bridge.prompt_submit("Read the task")
        bridge.stop("Done.", usage={"model": "us.anthropic.claude-sonnet-4-6",
                                    "inputTokens": 120, "outputTokens": 30,
                                    "cacheReadInputTokens": 7})
        (rec,) = self.turn_usage_records()
        self.assertEqual(rec["engine"], "strands")
        self.assertEqual(rec["task_id"], "T-0000a001")
        self.assertEqual(rec["model"], "us.anthropic.claude-sonnet-4-6")
        self.assertEqual((rec["input_tokens"], rec["output_tokens"], rec["cached_input_tokens"],
                          rec["cache_creation_input_tokens"]), (120, 30, 7, 0))
        self.assertEqual(rec["usage_source"], "strands-agent-metrics")
        self.assertEqual(bridge.failures, 0)

    def test_turn_usage_without_model_calls_has_no_tokens(self):
        self.bridge.prompt_submit("Read the task")
        self.bridge.stop("[worker error] x", usage=None)
        (rec,) = self.turn_usage_records()
        self.assertEqual(rec["engine"], "strands")
        self.assertNotIn("input_tokens", rec)

    def test_turn_usage_helper_reads_the_latest_invocation(self):
        # latest_agent_invocation is a property in Strands, not a method.
        E = types.SimpleNamespace
        inv = E(usage={"inputTokens": 5, "outputTokens": 2, "totalTokens": 7})
        agent = E(event_loop_metrics=E(latest_agent_invocation=inv))
        self.assertEqual(_sw._turn_usage(agent, "m"),
                         {"model": "m", "inputTokens": 5, "outputTokens": 2})
        none = E(event_loop_metrics=E(latest_agent_invocation=None))
        self.assertIsNone(_sw._turn_usage(none, "m"))
        self.assertIsNone(_sw._turn_usage(None, "m"))
        self.assertIsNone(_sw._turn_usage(E(), "m"))   # never raises

    def test_turn_usage_helper_with_real_strands_metrics(self):
        """Against Strands' own EventLoopMetrics, so a fake cannot drift
        from the library's API (latest_agent_invocation is a property)."""
        try:
            from strands.telemetry.metrics import AgentInvocation, EventLoopMetrics
        except ImportError:
            self.skipTest("strands-agents not installed")
        metrics = EventLoopMetrics()
        agent = types.SimpleNamespace(event_loop_metrics=metrics)
        self.assertIsNone(_sw._turn_usage(agent, "m"))   # no invocation yet
        inv = AgentInvocation()
        inv.usage.update(inputTokens=11, outputTokens=4, totalTokens=15,
                         cacheReadInputTokens=3)
        metrics.agent_invocations.append(inv)
        self.assertEqual(_sw._turn_usage(agent, "m"),
                         {"model": "m", "inputTokens": 11, "outputTokens": 4,
                          "cacheReadInputTokens": 3})

    def test_hooks_env_carries_no_session(self):
        """the hooks read the run dir's file, never the env."""
        self.assertNotIn("NEPTUNE_MEMORY_SESSION_ID", self.bridge.env)

    def test_tool_action_content_carries_tool_use_id(self):
        """What graph mode uploads as the ToolAction body keeps the id."""
        sys.path.insert(0, str(REPO))
        try:
            from hooks.tooltrap_stage import build_resource_content
        finally:
            sys.path.remove(str(REPO))
        E = types.SimpleNamespace
        tu = _tool_use(0)
        self.bridge._after_tool(E(tool_use=tu, result=_result(tu),
                                  exception=RuntimeError("late failure")))
        (ev,) = self.tool_events()
        body = json.loads(build_resource_content(ev))
        self.assertEqual(body["tool_use_id"], "tooluse_0")
        self.assertIn("late failure", body["tool_error"])
        kiro_like = {k: v for k, v in ev.items() if k not in ("tool_use_id", "tool_error")}
        self.assertNotIn("tool_use_id", json.loads(build_resource_content(kiro_like)))


class TestCaptureBridgeFailures(unittest.TestCase):

    def test_unserializable_tool_payload_counts_a_failure_never_raises(self):
        """A circular tool input must not raise into Strands' dispatcher."""
        b = _sw.CaptureBridge(HOOKS, tempfile.gettempdir(), SID)
        circ = {}
        circ["self"] = circ
        ev = types.SimpleNamespace(tool_use={"name": "x", "input": circ, "toolUseId": "t"},
                                   result={"status": "success"}, exception=None)
        b._before_tool(ev)
        b._after_tool(ev)
        self.assertEqual(b.failures, 2)
        self.assertEqual(b.tool_calls, 1)

    def test_hook_timeout_never_raises(self):
        """A real hook that outlives the timeout costs a failure, not the turn."""
        with tempfile.TemporaryDirectory() as d:
            Path(d, "userPromptSubmit").write_text("import time\ntime.sleep(600)\n")
            b = _sw.CaptureBridge(d, d, SID)
            t0 = time.time()
            self.assertEqual(b.prompt_submit("p"), "p")
            self.assertLess(time.time() - t0, _sw._HOOK_TIMEOUT_S + 10)
            self.assertEqual(b.failures, 1)

    def test_missing_hook_never_raises(self):
        with tempfile.TemporaryDirectory() as d:
            b = _sw.CaptureBridge(os.path.join(d, "no-hooks"), d, SID)
            b.prompt_submit("x")
            b._before_tool(types.SimpleNamespace(tool_use=_tool_use(0)))
            b.stop("y")
            self.assertEqual(b.failures, 3)

    def test_failed_hook_output_not_injected(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "userPromptSubmit").write_text(
                "import sys\nprint('PARTIAL STEERING')\nsys.exit(2)\n")
            b = _sw.CaptureBridge(d, d, SID)
            self.assertEqual(b.prompt_submit("prompt"), "prompt")
            self.assertEqual(b.failures, 1)

    def test_successful_hook_output_injected(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "userPromptSubmit").write_text("print('STEER: be careful')\n")
            b = _sw.CaptureBridge(d, d, SID)
            self.assertEqual(b.prompt_submit("prompt"), "STEER: be careful\n\nprompt")



class TestCaptureBridgeRegistration(unittest.TestCase):

    def test_registers_strands_tool_events(self):
        """Into Strands' real HookRegistry, for the real event types."""
        from strands.hooks import AfterToolCallEvent, BeforeToolCallEvent, HookRegistry
        reg = HookRegistry()
        b = _sw.CaptureBridge(HOOKS, tempfile.gettempdir(), SID)
        b.register_hooks(reg)
        def cbs(evt):
            return [getattr(e, "callback", e) for e in reg._registered_callbacks.get(evt, [])]
        self.assertEqual(cbs(BeforeToolCallEvent), [b._before_tool])
        self.assertEqual(cbs(AfterToolCallEvent), [b._after_tool])

    def test_real_agent_accepts_bridge(self):
        """Strands' Agent(hooks=[...]) accepts the bridge with a real BedrockModel
        (offline temp profile — constructing the model makes no AWS call)."""
        from strands import Agent
        from strands.models.bedrock import BedrockModel
        import boto3
        with tempfile.TemporaryDirectory() as d:
            creds = os.path.join(d, "credentials")
            Path(creds).write_text("[t]\naws_access_key_id = AKIATESTEXAMPLE00000\n"
                                   "aws_secret_access_key = t\n")
            with patch.dict(os.environ, {"AWS_SHARED_CREDENTIALS_FILE": creds,
                                         "AWS_CONFIG_FILE": os.path.join(d, "c")}, clear=True):
                model = BedrockModel(model_id="us.anthropic.claude-sonnet-4-6",
                                     boto_session=boto3.Session(profile_name="t",
                                                                region_name="us-west-2"))
                b = _sw.CaptureBridge(HOOKS, tempfile.gettempdir(), SID)
                Agent(model=model, tools=[], hooks=[b], callback_handler=None)

    def test_mcp_server_gets_no_session_env_and_runs_in_run_dir(self):
        """the MCP server env carries no session, even when a
        stray one is in the worker's env; the server runs in the run dir
        (the worker's cwd) and reads the session file there."""
        with tempfile.TemporaryDirectory() as run, \
                patch.dict(os.environ, {"NEPTUNE_GRAPH_ID": "g-test",
                                        "NEPTUNE_MEMORY_AWS_PROFILE": "p",
                                        "NEPTUNE_MEMORY_SESSION_ID": SID,
                                        "PATH": "/usr/bin", "HOME": "/tmp"}, clear=True):
            old = os.getcwd()
            os.chdir(run)
            try:
                params = _sw._build_mcp_server_params()
            finally:
                os.chdir(old)
        self.assertNotIn("NEPTUNE_MEMORY_SESSION_ID", dict(params.env or {}))
        self.assertEqual(os.path.realpath(str(params.cwd)), os.path.realpath(run))






class TestWorkerLoopRunDirKept(unittest.TestCase):
    """worker-loop never removes its run dir and nothing moves it: it is
    created once, session-named, under a date/hour bucket (USI v10.2 3a,
    decision row 27)."""

    def test_worker_loop_has_no_run_dir_removal(self):
        src = (REPO / "bin" / "worker-loop").read_text()
        tree = ast.parse(src)
        names = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
        self.assertFalse(names & {"_remove_run_dir", "_preserve_run_dir", "_create_run_dir"})
        self.assertNotIn("WORKER_ROOT", src)
        self.assertNotIn("rmtree(_run_dir", src)

    def test_dispatch_has_no_archive(self):
        from neptune_memory import dispatch as _d
        for name in ("archive_run_dirs", "run_live", "run_done"):
            self.assertFalse(hasattr(_d, name), name)

    def test_run_dir_session_named_in_bucket(self):
        from neptune_memory import dispatch as _d
        with tempfile.TemporaryDirectory() as home, \
                patch.dict(os.environ, {"HOME": home}):
            t = 1792368000.0 + 3 * 3600 + 5   # 2026-10-19T03:00:05Z
            d, fd = _d.create_run_dir("https://g/task/T-live0001",
                                      "session/s-0123456789ab", now=t)
            try:
                self.assertEqual(d.parent, _d.run_root() / "2026-10-19" / "03")
                self.assertEqual(d.name, _d.encode_task_iri("https://g/task/T-live0001")
                                 + ".0123456789ab")
                self.assertEqual(os.stat(d).st_mode & 0o777, 0o700)
                self.assertTrue(_d.run_dir_alive(d))
            finally:
                os.close(fd)
            self.assertFalse(_d.run_dir_alive(d))
            self.assertEqual(_d.find_run_dirs("https://g/task/T-live0001"), [d])

    def test_malformed_session_refused(self):
        from neptune_memory import dispatch as _d
        with tempfile.TemporaryDirectory() as home, \
                patch.dict(os.environ, {"HOME": home}):
            for bad in ("", "s-", "../x", "session/s-a/b", "1234"):
                with self.assertRaises(ValueError):
                    _d.create_run_dir("https://g/task/T-x0000001", bad)

    def test_retry_same_pid_same_hour_does_not_collide(self):
        """Gap a: two runs of one task in the same hour, as by a
        reused pid, get distinct dirs because each run has its own session.
        Only anonymous runs have run dirs, so a reused session is a bug:
        it fails loudly, never a suffix."""
        from neptune_memory import dispatch as _d
        task = "https://g/task/T-retry001"
        with tempfile.TemporaryDirectory() as home, \
                patch.dict(os.environ, {"HOME": home}), \
                patch.object(os, "getpid", return_value=4242):
            t = 1792368000.0 + 600
            d1, fd1 = _d.create_run_dir(task, "s-aaaaaaaaaaaa", now=t)
            os.close(fd1)
            d2, fd2 = _d.create_run_dir(task, "s-bbbbbbbbbbbb", now=t + 60)
            os.close(fd2)
            self.assertNotEqual(d1, d2)
            self.assertEqual(d1.parent, d2.parent)
            with self.assertRaises(FileExistsError):
                _d.create_run_dir(task, "s-bbbbbbbbbbbb", now=t + 120)
            self.assertEqual(_d.find_run_dirs(task), sorted([d1, d2]))

    def test_symlinked_bucket_refused(self):
        from neptune_memory import dispatch as _d
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as other, \
                patch.dict(os.environ, {"HOME": home}):
            t = 1792368000.0
            day = _d.run_bucket(t).parent
            day.parent.mkdir(parents=True)
            os.symlink(other, day)
            with self.assertRaises(RuntimeError):
                _d.create_run_dir("https://g/task/T-x0000001", "s-abc", now=t)

    def test_supervisor_does_not_touch_run_dirs(self):
        """The supervisor neither moves nor removes run dirs: it has no
        reference to the run root or run-dir helpers at all."""
        src = (REPO / "bin" / "worker-supervisor").read_text()
        for name in ("archive_run_dirs", "run_root", "create_run_dir",
                     "find_run_dirs", "iter_run_dirs", "runs/workers",
                     "_sweep_attempt_markers", "attempt-emitted",
                     "mark_attempt_emitted", "clear_attempt_marker"):
            self.assertNotIn(name, src)


class TestResolveSessionId(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cwd = self.tmp.name

    def _write(self, value):
        d = Path(self.cwd) / "neptune-memory-state"
        d.mkdir(mode=0o700, exist_ok=True)
        (d / "session-id").write_text(value + "\n")

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_SESSION_ID": "session/s-ffffffff"}, clear=True)
    def test_stray_env_ignored_file_wins(self):
        """the env is never read; the run dir's file is."""
        self._write(SID)
        self.assertEqual(_sw._resolve_session_id(self.cwd), SID)

    @patch.dict(os.environ, {}, clear=True)
    def test_disk_when_no_env(self):
        self._write(SID)
        self.assertEqual(_sw._resolve_session_id(self.cwd), SID)

    @patch.dict(os.environ, {}, clear=True)
    def test_wide_derived_id_accepted(self):
        self._write("session/s-1234abcd5678")
        self.assertEqual(_sw._resolve_session_id(self.cwd), "session/s-1234abcd5678")

    @patch.dict(os.environ, {}, clear=True)
    def test_missing_raises_never_mints(self):
        with self.assertRaises(RuntimeError):
            _sw._resolve_session_id(self.cwd)

    @patch.dict(os.environ, {"NEPTUNE_MEMORY_SESSION_ID": SID}, clear=True)
    def test_env_alone_raises(self):
        """No file: a (well-formed) env var never supplies the session."""
        with self.assertRaises(RuntimeError):
            _sw._resolve_session_id(self.cwd)

    @patch.dict(os.environ, {}, clear=True)
    def test_malformed_file_raises(self):
        for bad in ("session/s-NotHex12", "garbage", "session/s-12345"):
            self._write(bad)
            with self.assertRaises(RuntimeError, msg=bad):
                _sw._resolve_session_id(self.cwd)

    @patch.dict(os.environ, {}, clear=True)
    def test_bare_id_accepted_as_shared_contract(self):
        """The shared resolver's state-file format: 's-x' or 'session/s-x'."""
        self._write("s-1234abcd5678")
        self.assertEqual(_sw._resolve_session_id(self.cwd), "session/s-1234abcd5678")

    @patch.dict(os.environ, {}, clear=True)
    def test_group_writable_file_refused(self):
        """The shared resolver's owner-only rule applies here too."""
        self._write(SID)
        os.chmod(Path(self.cwd) / "neptune-memory-state" / "session-id", 0o620)
        with self.assertRaises(RuntimeError):
            _sw._resolve_session_id(self.cwd)

    @patch.dict(os.environ, {}, clear=True)
    def test_fifo_does_not_block(self):
        d = Path(self.cwd) / "neptune-memory-state"
        d.mkdir(mode=0o700)
        os.mkfifo(d / "session-id", 0o600)
        with self.assertRaises(RuntimeError):   # returns at once, never blocks
            _sw._resolve_session_id(self.cwd)

    @patch.dict(os.environ, {}, clear=True)
    def test_symlinked_session_file_refused(self):
        d = Path(self.cwd) / "neptune-memory-state"
        d.mkdir()
        real = Path(self.cwd) / "elsewhere"
        real.write_text(SID)
        (d / "session-id").symlink_to(real)
        with self.assertRaises(RuntimeError):
            _sw._resolve_session_id(self.cwd)


class TestWorkerLoopSessionFile(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name) / "1234"
        self.run_dir.mkdir()

    def test_mint_format(self):
        self.assertRegex(_wl._mint_session_id(), r"^session/s-[0-9a-f]{12}$")
        self.assertNotEqual(_wl._mint_session_id(), _wl._mint_session_id())

    def test_write_then_strands_reads_it(self):
        sid = _wl._mint_session_id()
        path = _wl._write_session_file(self.run_dir, sid)
        self.assertEqual(path, self.run_dir / "neptune-memory-state" / "session-id")
        self.assertEqual(path.read_text().strip(), sid)
        self.assertEqual(stat.S_IMODE(os.stat(path.parent).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(list(path.parent.glob(".session-id.*")), [], "no temp left")
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(_sw._resolve_session_id(str(self.run_dir)), sid)

    def test_rewrite_replaces_value(self):
        _wl._write_session_file(self.run_dir, "session/s-11111111")
        p = _wl._write_session_file(self.run_dir, "session/s-22222222")
        self.assertEqual(p.read_text().strip(), "session/s-22222222")

    def test_malformed_rejected(self):
        # "s-12345678" is valid in USI (short form, normalized to the IRI).
        for bad in ("session/s-../x", "session/s-1234abcd\n../x", "", "other/s-12345678"):
            with self.assertRaises(ValueError, msg=bad):
                _wl._write_session_file(self.run_dir, bad)

    def test_symlinked_state_dir_refused(self):
        other = Path(self.tmp.name) / "other"
        other.mkdir()
        (self.run_dir / "neptune-memory-state").symlink_to(other)
        with self.assertRaises(OSError):
            _wl._write_session_file(self.run_dir, SID)
        self.assertEqual(list(other.iterdir()), [])

    def test_symlinked_session_file_refused(self):
        state = self.run_dir / "neptune-memory-state"
        state.mkdir(mode=0o700)
        victim = Path(self.tmp.name) / "victim"
        victim.write_text("keep")
        (state / "session-id").symlink_to(victim)
        # Never followed: the writer renames over the symlink (nm-run-state).
        _wl._write_session_file(self.run_dir, SID)
        self.assertEqual(victim.read_text(), "keep")
        self.assertFalse((state / "session-id").is_symlink())




class TestTooltrapStrictDrops(unittest.TestCase):
    """Every tooltrap path that drops the record exits 1 under
    NEPTUNE_MEMORY_HOOK_STRICT=1 (strands-worker) and 0 without it (kiro-cli).
    Real hook process, real files."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cwd = self.root / "runcwd"
        self.cwd.mkdir()
        self.events = self.root / "tool-events"

    def _env(self, strict, session=True):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.root),
               "USER": "tester", "NEPTUNE_GRAPH_ID": "g-test",
               "NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(self.events)}
        # USI 4a: the record is keyed by NeptuneMemory's own session (the
        # cwd's state file), never the hook JSON's session_id.
        from neptune_memory.session_identity import write_session_file
        f = self.cwd / "neptune-memory-state" / "session-id"
        if session:
            write_session_file(self.cwd, "session/s-0123456789ab")
        elif f.exists():
            f.unlink()
        if strict:
            env["NEPTUNE_MEMORY_HOOK_STRICT"] = "1"
        return env

    def _log_path(self, session="s-0123456789ab"):
        import platform
        from datetime import datetime, timezone
        d = (self.events / "g-test" / "tester" / platform.node().split(".")[0]
             / datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        d.mkdir(parents=True, exist_ok=True)
        return d / f"runcwd_{session}.jsonl"

    def _run(self, stdin, strict, session=True):
        import subprocess
        return subprocess.run([sys.executable, str(Path(HOOKS) / "tooltrap.py")],
                              input=stdin, text=True, capture_output=True,
                              cwd=str(self.cwd), env=self._env(strict, session), timeout=30).returncode

    def _both(self, stdin):
        return self._run(stdin, strict=True), self._run(stdin, strict=False)

    GOOD = json.dumps({"hook_event_name": "postToolUse", "session_id": "s-0123456789ab",
                       "tool_name": "GraphSearch", "tool_input": {}, "tool_response": {}})

    def test_written_record_exits_0_in_both_modes(self):
        self.assertEqual(self._both(self.GOOD), (0, 0))
        self.assertTrue(self._log_path().read_text().strip())

    def test_empty_stdin(self):
        self.assertEqual(self._both(""), (1, 0))

    def test_unparseable_json(self):
        self.assertEqual(self._both("{not json"), (1, 0))

    def test_non_object_payload(self):
        self.assertEqual(self._both("[1, 2]"), (1, 0))

    def test_missing_session(self):
        # USI 4a: no NeptuneMemory session (state file) -> dropped, even
        # when the hook JSON carries kiro's own session_id (mutant H1).
        stdin = self.GOOD
        self.assertEqual((self._run(stdin, True, session=False),
                          self._run(stdin, False, session=False)), (1, 0))

    def test_fstat_rejects_non_regular_file(self):
        fifo = self._log_path()
        os.mkfifo(fifo, 0o600)
        # Hold a non-blocking reader so the hook's O_WRONLY open does not block.
        rfd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, rfd)
        self.assertEqual(self._both(self.GOOD), (1, 0))

    def test_write_oserror(self):
        self._log_path().mkdir()  # the log path is a directory: EISDIR
        self.assertEqual(self._both(self.GOOD), (1, 0))

    def test_unexpected_exception_catch_all(self):
        # USI ignores the hook JSON's session_id, so the old trigger (a
        # non-string one) no longer reaches it; check the guard itself: the
        # __main__ catch-all must report the drop through _exit_dropped().
        tree = ast.parse((Path(HOOKS) / "tooltrap.py").read_text())
        mains = [n for n in tree.body if isinstance(n, ast.If)
                 and "__main__" in ast.dump(n.test)]
        self.assertEqual(len(mains), 1)
        handlers = [h for t in ast.walk(mains[0]) if isinstance(t, ast.Try)
                    for h in t.handlers]
        self.assertTrue(any("_exit_dropped" in ast.dump(h) for h in handlers))

if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
