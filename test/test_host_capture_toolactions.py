# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""ToolAction capture through the shared path, and host-owned capture.

Covers:
  - hooks.tooltrap_stage.stage_tool_actions — the one ToolAction writer used by
    both hooks/stop and bin/neptune-memory-capture (graph + S3 mocked)
  - neptune-memory-capture's optional "tool_events" field
  - neptune_memory.host_capture — kiro-cli hooks stand down when a host
    integration (the KiroCrew app) owns capture, so a turn is not written twice
"""
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
CLI = ROOT / "bin" / "neptune-memory-capture"

EID = "https://g-test.example/episode/E-test0001"
SCOPE = "https://g-test.example/scope/S-00008006"


def _events(n=2):
    return [{"event": "postToolUse", "tool": f"tool{i}", "input": {"i": i},
             "output": {"o": i}, "ts": i} for i in range(n)]


class _Batch:
    instances = []

    def __init__(self):
        self.stmts = []
        self.executed = False
        _Batch.instances.append(self)

    def add(self, q, params=None):
        self.stmts.append((q, params or {}))

    def execute(self, retry_on_conflict=False):
        assert retry_on_conflict is True  # MERGE-based: a retry converges
        self.executed = True


@pytest.fixture
def graph_mocks():
    _Batch.instances = []
    s3 = MagicMock()
    uploads = []

    def upload(raw, rid, content_type, filename):
        uploads.append(rid)
        return f"s3://bucket/{rid.rsplit('/', 1)[-1]}/{filename}"

    # _query_read: the parent-Episode check, then (after a batch error) the
    # read-back count. Tests override reads["episode"] / reads["committed"].
    reads = {"episode": [{"id": EID}], "committed": 0}

    def read(q, p=None):
        if "count(ta)" in q:
            c = reads["committed"]
            if isinstance(c, Exception):
                raise c
            return [{"n": c if c >= 0 else len(p["rids"])}]
        return reads["episode"]

    counter = iter(range(1000))
    with patch("neptune_memory.graph._upload_resource_to_s3", side_effect=upload) as up, \
         patch("neptune_memory.graph._resource_id",
               side_effect=lambda: f"https://g-test.example/resource/R-{next(counter):08x}"), \
         patch("neptune_memory.graph._s3_client", return_value=s3), \
         patch("neptune_memory.graph.CypherBatch", _Batch), \
         patch("neptune_memory.graph._now", return_value="2026-10-05T00:00:00Z"), \
         patch("neptune_memory.graph._redact_secrets", side_effect=lambda t: (t, [])), \
         patch("neptune_memory.graph._graph_endpoint", return_value="https://g-test.example"), \
         patch("neptune_memory.graph._query_read", side_effect=read) as qr:
        yield {"upload": up, "uploads": uploads, "s3": s3, "reads": reads,
               "query_read": qr}


class TestStageToolActions:
    def test_writes_one_toolaction_per_event_linked_and_chained(self, graph_mocks):
        from hooks.tooltrap_stage import stage_tool_actions
        n = stage_tool_actions(_events(3), EID, scope_id=SCOPE, interaction_id="int-1")
        assert n == 3
        (batch,) = _Batch.instances
        assert batch.executed
        text = "\n".join(q for q, _ in batch.stmts)
        assert text.count("ToolAction") >= 3
        creates = [p for q, p in batch.stmts if "MERGE (n:" in q]
        assert [c["title"] for c in creates] == ["tool0", "tool1", "tool2"]
        assert [c["seq"] for c in creates] == [0, 1, 2]
        ep_links = [p for q, p in batch.stmts if "(ep:" in q]
        assert len(ep_links) == 3 and all(p["eid"] == EID for p in ep_links)
        assert sum(1 for _q, p in batch.stmts if p.get("scid") == SCOPE) == 3
        assert sum(1 for _q, p in batch.stmts
                   if str(p.get("iid", "")).endswith("int-1")) == 3

    def test_the_chain_links_are_the_shared_helpers_merge(self, graph_mocks):
        """Each ToolAction is linked to the one before it by
        graph.chain_link_deferred, the helper the integration test also uses:
        a MERGE between two ToolActions, so a batch run again adds no edge."""
        from hooks.tooltrap_stage import stage_tool_actions
        from neptune_memory import graph
        from neptune_memory.vocab import MEMORY_PRECEDED_BY, MEMORY_TOOL_ACTION
        stage_tool_actions(_events(3), EID)
        (batch,) = _Batch.instances
        ids = [p["rid"] for q, p in batch.stmts if "MERGE (n:" in q]
        links = [(q, p) for q, p in batch.stmts if MEMORY_PRECEDED_BY in q]
        expected = _Batch()
        for curr, prev in zip(ids[1:], ids):
            graph.chain_link_deferred(expected, curr, prev, MEMORY_TOOL_ACTION)
        assert len(links) == 2 and links == expected.stmts
        q = links[0][0]
        assert f"MERGE (curr)-[:`{MEMORY_PRECEDED_BY}`]->(prev)" in q and "CREATE" not in q
        assert q.count(f":`{MEMORY_TOOL_ACTION}`") == 2

    def test_empty_input_writes_nothing(self, graph_mocks):
        from hooks.tooltrap_stage import stage_tool_actions
        assert stage_tool_actions([], EID) == 0
        assert _Batch.instances == []

    def test_s3_failure_writes_nothing_and_cleans_up(self, graph_mocks):
        from hooks.tooltrap_stage import stage_tool_actions
        import threading
        lock = threading.Lock()
        succeeded = []

        # Keyed on the event (filename), not a call counter: tool1/tool2
        # upload concurrently after the probe, so a counter is racy and
        # "whichever upload is 2nd" is nondeterministic.
        def flaky(raw, rid, content_type, filename):
            if filename.startswith("tool1_"):
                raise OSError("s3 down")
            with lock:
                succeeded.append(filename)
            return f"s3://bucket/{filename}"

        graph_mocks["upload"].side_effect = flaky
        errors = []
        with pytest.raises(RuntimeError):
            stage_tool_actions(_events(3), EID,
                               on_upload_error=lambda e, x: errors.append(e["tool"]))
        assert errors == ["tool1"]
        assert _Batch.instances == []
        deleted = sorted(c.kwargs["Key"] for c in graph_mocks["s3"].delete_object.call_args_list)
        # The probe always succeeds; tool2 may or may not have started before
        # the failure cancelled it. Whatever was uploaded is deleted, nothing else.
        assert "tool0_0.json" in deleted
        assert deleted == sorted(succeeded)

    def test_doc_build_error_raises_runtimeerror_and_cleans_up(self, graph_mocks):
        """build_resource_doc runs after the uploads; a
        failure there must raise RuntimeError and delete the uploads."""
        from hooks.tooltrap_stage import stage_tool_actions
        with patch("hooks.tooltrap_stage.build_resource_doc",
                   side_effect=TypeError("bad tool")), \
             pytest.raises(RuntimeError, match="bad tool"):
            stage_tool_actions(_events(2), EID)
        assert _Batch.instances == []
        assert graph_mocks["s3"].delete_object.call_count == len(graph_mocks["uploads"]) == 2

    def test_s3_client_setup_error_raises_runtimeerror(self, graph_mocks):
        """a botocore error from client setup (e.g.
        NoRegionError) must surface as RuntimeError, the documented contract,
        or hooks/stop's `except RuntimeError` skips consume/quarantine."""
        from hooks.tooltrap_stage import stage_tool_actions

        class NoRegionError(Exception):  # stand-in for botocore's, not a RuntimeError
            pass

        with patch("neptune_memory.graph._s3_client", side_effect=NoRegionError("no region")), \
             pytest.raises(RuntimeError, match="no region"):
            stage_tool_actions(_events(3), EID)
        assert graph_mocks["uploads"] == []
        assert _Batch.instances == []

    def test_batch_failure_cleans_up_uploads(self, graph_mocks):
        from hooks.tooltrap_stage import stage_tool_actions

        def boom(self, retry_on_conflict=False):
            raise RuntimeError("conflict")

        with patch.object(_Batch, "execute", boom), pytest.raises(RuntimeError):
            stage_tool_actions(_events(2), EID)
        assert graph_mocks["s3"].delete_object.call_count == 2

    # ── Review: ambiguous batch failure, idempotent ids, episode id form ──

    def test_a_batch_error_after_commit_keeps_the_write(self, graph_mocks):
        """Client timeout after a server commit: the read-back finds every
        ToolAction, so the S3 objects they point at must stay."""
        from hooks.tooltrap_stage import stage_tool_actions
        graph_mocks["reads"]["committed"] = -1  # all present

        def timeout(self, retry_on_conflict=False):
            raise TimeoutError("read timed out")

        with patch.object(_Batch, "execute", timeout):
            assert stage_tool_actions(_events(2), EID) == 2
        graph_mocks["s3"].delete_object.assert_not_called()

    def test_an_unknown_batch_outcome_keeps_the_uploads(self, graph_mocks):
        from hooks.tooltrap_stage import stage_tool_actions
        graph_mocks["reads"]["committed"] = ConnectionError("graph unreachable")

        def timeout(self, retry_on_conflict=False):
            raise TimeoutError("read timed out")

        with patch.object(_Batch, "execute", timeout), pytest.raises(RuntimeError):
            stage_tool_actions(_events(2), EID)
        graph_mocks["s3"].delete_object.assert_not_called()

    def test_tool_action_ids_derive_from_episode_and_seq(self, graph_mocks):
        """A retried job MERGEs onto the same nodes instead of duplicating."""
        from hooks.tooltrap_stage import stage_tool_actions

        def rids():
            return [p["rid"] for q, p in _Batch.instances[-1].stmts
                    if "MERGE (n:" in q]

        stage_tool_actions(_events(3), EID)
        first = rids()
        stage_tool_actions(_events(3), EID)
        assert rids() == first and len(set(first)) == 3
        stage_tool_actions(_events(3), EID.replace("0001", "0002"))
        assert not set(rids()) & set(first)
        assert all(q.startswith("MATCH") and "CREATE (" not in q
                   for q, _p in _Batch.instances[-1].stmts
                   if "chainHead" not in q)

    def test_a_short_episode_id_is_matched_as_a_full_iri(self, graph_mocks):
        """graph_eid in a short form would let the nodes commit while every
        {id: $eid} MATCH found nothing: orphans."""
        from hooks.tooltrap_stage import stage_tool_actions
        stage_tool_actions(_events(2), "episode/E-test0001")
        eids = {p.get("eid") or p.get("oid") for q, p in _Batch.instances[-1].stmts
                if "eid" in p or "oid" in p}
        assert eids == {EID}

    def test_a_missing_episode_uploads_and_writes_nothing(self, graph_mocks):
        from hooks.tooltrap_stage import stage_tool_actions
        graph_mocks["reads"]["episode"] = []
        with pytest.raises(RuntimeError, match="episode not found"):
            stage_tool_actions(_events(2), EID)
        assert graph_mocks["uploads"] == [] and _Batch.instances == []


GW = 100  # synthetic gateway pid for process-table tests
_KIRO_TABLE = {
    # pid: (ppid, comm)
    100: (1, "python3.12"),          # KiroCrew gateway
    200: (100, "kiro-cli"),          # kiro-cli the gateway spawned
    201: (200, "kiro-cli-chat"),
    202: (201, "sh"),                # hook wrapper shell
    # A kiro-cli started from an agent's shell inside a gateway-spawned session
    300: (201, "bash"),
    301: (300, "kiro-cli"),
    302: (301, "kiro-cli-chat"),
    # A plain subprocess runner (Strands CaptureBridge) under the gateway
    400: (100, "python3"),
}


class TestHookedByGateway:
    @pytest.mark.parametrize("start,expected", [
        (201, True),    # hook's parent is the gateway-spawned kiro-cli-chat
        (202, True),    # through a wrapper shell
        (200, True),
        (302, False),   # nested kiro-cli launched from an agent shell
        (301, False),
        (400, False),   # not kiro-cli at all
        (100, False),   # the gateway itself
        (999, False),   # unknown pid
    ])
    def test_ancestry(self, start, expected):
        from neptune_memory.host_capture import hooked_by_gateway
        assert hooked_by_gateway(GW, start, _KIRO_TABLE) is expected

    def test_wrong_gateway_pid(self):
        from neptune_memory.host_capture import hooked_by_gateway
        assert not hooked_by_gateway(12345, 201, _KIRO_TABLE)

    def test_cycle_does_not_hang(self):
        from neptune_memory.host_capture import hooked_by_gateway
        assert not hooked_by_gateway(GW, 1, {1: (2, "sh"), 2: (1, "sh")})


class TestHostManagedCapture:
    @pytest.fixture
    def kirocrew_env(self, tmp_path, monkeypatch):
        monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(tmp_path))
        monkeypatch.setenv("NM_KIROCREW_GATEWAY_PID", str(GW))
        monkeypatch.delenv("NEPTUNE_MEMORY_HOST_CAPTURE", raising=False)

    def test_gateway_spawned_kiro_cli_stands_down(self, kirocrew_env, capsys):
        from neptune_memory import host_capture
        saved = host_capture._LOGGED
        host_capture._LOGGED = False
        try:
            assert host_capture.host_managed_capture(201, _KIRO_TABLE)
            assert host_capture.host_managed_capture(201, _KIRO_TABLE)
        finally:
            host_capture._LOGGED = saved
        err = capsys.readouterr().err
        assert err.count("standing down") == 1  # logged once

    def test_nested_kiro_cli_keeps_its_hooks(self, kirocrew_env):
        # Reviewer's case: a kiro-cli launched from a KiroCrew agent's shell
        # inherits the env but is not hooked by KiroCrew, so its own hooks
        # (capture + steering/constraint injection) must keep running.
        from neptune_memory.host_capture import host_managed_capture
        assert not host_managed_capture(302, _KIRO_TABLE)

    def test_subprocess_runner_keeps_its_hooks(self, kirocrew_env):
        from neptune_memory.host_capture import host_managed_capture
        assert not host_managed_capture(400, _KIRO_TABLE)

    def test_env_alone_is_not_enough(self, tmp_path, monkeypatch):
        # An app older than the gateway-pid export: hooks run (worst case a
        # turn is captured twice, never silently skipped).
        from neptune_memory.host_capture import host_managed_capture
        monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(tmp_path))
        monkeypatch.delenv("NM_KIROCREW_GATEWAY_PID", raising=False)
        assert not host_managed_capture(201, _KIRO_TABLE)
        monkeypatch.setenv("NM_KIROCREW_GATEWAY_PID", "not-a-pid")
        assert not host_managed_capture(201, _KIRO_TABLE)

    def test_unreadable_process_table(self, kirocrew_env):
        from neptune_memory.host_capture import host_managed_capture
        assert not host_managed_capture(201, {})

    def test_absent_or_missing_dir_is_not_host_managed(self, tmp_path, monkeypatch):
        from neptune_memory.host_capture import host_managed_capture
        monkeypatch.setenv("NM_KIROCREW_GATEWAY_PID", str(GW))
        monkeypatch.delenv("NM_KIROCREW_DATA_DIR", raising=False)
        assert not host_managed_capture(201, _KIRO_TABLE)
        monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(tmp_path / "nope"))
        assert not host_managed_capture(201, _KIRO_TABLE)

    def test_override_turns_hooks_back_on(self, kirocrew_env, monkeypatch):
        from neptune_memory.host_capture import host_managed_capture
        monkeypatch.setenv("NEPTUNE_MEMORY_HOST_CAPTURE", "0")
        assert not host_managed_capture(201, _KIRO_TABLE)

    def test_real_process_table_parses(self):
        from neptune_memory.host_capture import _process_table
        table = _process_table()
        assert os.getpid() in table
        assert table[os.getpid()][0] == os.getppid()


def _fake_kiro_cli(tmp_path):
    """A copy of bash named ``kiro-cli``, so ``ps`` reports that name.

    Running a hook through it reproduces the real ancestry: hook -> kiro-cli
    -> (this test process, standing in for the KiroCrew gateway).
    """
    import shutil
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("no bash")
    fake = tmp_path / "bin" / "kiro-cli"
    fake.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(bash, fake)
    if sys.platform == "darwin":
        subprocess.run(["codesign", "-s", "-", "-f", str(fake)],
                       capture_output=True, timeout=30)
    probe = subprocess.run([str(fake), "-c", "true"], capture_output=True, timeout=30)
    if probe.returncode != 0:
        pytest.skip("cannot run a copied bash on this host")
    return fake


def _hook_env(tmp_path, host_managed):
    env = {k: v for k, v in os.environ.items()
           if k not in ("NEPTUNE_GRAPH_ID", "NM_KIROCREW_DATA_DIR",
                        "NM_KIROCREW_GATEWAY_PID")}
    env.update({
        "HOME": str(tmp_path / "home"),
        "NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(tmp_path / "tool-events"),
        "NEPTUNE_MEMORY_EPISODE_DIR": str(tmp_path / "episodes"),
        "NEPTUNE_MEMORY_EPISODE_STORAGE": "local",
        "KIRO_SESSION_ID": "sess-1",
        "TMUX": "", "TMUX_PANE": "",
        # No pane by the PID walk either: with no TMUX_TMPDIR it finds the
        # real server, and the hook would take its pane's turn owner.
        "TMUX_TMPDIR": str(tmp_path / "tmux"),
    })
    (tmp_path / "home").mkdir(exist_ok=True)
    (tmp_path / "tmux").mkdir(exist_ok=True)  # tmux ignores a missing TMUX_TMPDIR
    # USI v10.1: the hooks run in tmp_path and read the session
    # only from its state file, as a launcher writes it.
    from neptune_memory.session_identity import write_session_file
    write_session_file(tmp_path, "session/s-5e5510000001")
    if host_managed:
        (tmp_path / "appdata").mkdir(exist_ok=True)
        env["NM_KIROCREW_DATA_DIR"] = str(tmp_path / "appdata")
        env["NM_KIROCREW_GATEWAY_PID"] = str(os.getpid())
    return env


def _files(d):
    return [p for p in Path(d).rglob("*") if p.is_file()] if Path(d).exists() else []


def _run_hook(tmp_path, hook, payload, env, via_kiro_cli):
    """Run a kiro-cli hook, optionally as a child of a fake kiro-cli."""
    import shlex
    cmd = [sys.executable, str(ROOT / "hooks" / hook)]
    if via_kiro_cli:
        # "; true" keeps bash from exec-ing the hook in place of itself.
        cmd = [str(_fake_kiro_cli(tmp_path)), "-c",
               " ".join(shlex.quote(c) for c in cmd) + "; true"]
    return subprocess.run(cmd, input=json.dumps(payload), text=True,
                          capture_output=True, env=env, cwd=str(tmp_path), timeout=60)


# (env says KiroCrew, hook runs under a gateway-spawned kiro-cli, stands down)
_STAND_DOWN_CASES = [
    pytest.param(True, True, True, id="gateway-spawned"),
    pytest.param(True, False, False, id="env-only-nested"),
    pytest.param(False, True, False, id="plain-kiro-cli"),
]


class TestKiroCliHooksStandDown:
    @pytest.mark.parametrize("host_env,via_kiro_cli,stands_down", _STAND_DOWN_CASES)
    def test_tooltrap(self, tmp_path, host_env, via_kiro_cli, stands_down):
        evt = {"hook_event_name": "postToolUse", "session_id": "sess-1",
               "tool_name": "shell", "tool_input": {}, "tool_response": {"o": 1}}
        r = _run_hook(tmp_path, "tooltrap.py", evt, _hook_env(tmp_path, host_env),
                      via_kiro_cli)
        assert r.returncode == 0, r.stderr
        written = _files(tmp_path / "tool-events")
        assert (written == []) is stands_down

    @pytest.mark.parametrize("host_env,via_kiro_cli,stands_down", _STAND_DOWN_CASES)
    def test_stop(self, tmp_path, host_env, via_kiro_cli, stands_down):
        agent_dir = tmp_path / "neptune-memory-state" / "default"  # USI layout
        agent_dir.mkdir(parents=True)
        # The prompt file of KIRO_SESSION_ID (see neptune_memory.prompt_file).
        (agent_dir / "last-prompt-sess-1.json").write_text(json.dumps({"prompt": "hello there"}))
        payload = {"cwd": str(tmp_path), "assistant_response": "general kenobi"}
        r = _run_hook(tmp_path, "stop", payload, _hook_env(tmp_path, host_env),
                      via_kiro_cli)
        assert r.returncode == 0, r.stderr
        episodes = _files(tmp_path / "episodes")
        assert (episodes == []) is stands_down, (episodes, r.stderr)
        if stands_down:
            assert "standing down" in r.stderr


def _load_cli():
    loader = importlib.machinery.SourceFileLoader("capture_cli_ta", str(CLI))
    spec = importlib.util.spec_from_loader("capture_cli_ta", loader, origin=str(CLI))
    mod = importlib.util.module_from_spec(spec)
    mod.__file__ = str(CLI)
    loader.exec_module(mod)
    return mod


def _payload(**kw):
    p = {"contract_version": 1, "prompt": "p", "assistant_response": "r",
         "session_key": "kirocrew/x", "binding": SCOPE}
    p.update(kw)
    return p


class TestCaptureCliToolEvents:
    def _run_graph(self, tmp_path, payload, stage=None, spawn=None):
        mod = _load_cli()
        if spawn is not None:
            mod._spawn_tool_actions_job = spawn
        out, err = io.StringIO(), io.StringIO()
        env = {"NEPTUNE_GRAPH_ID": "g-test", "NEPTUNE_MEMORY_EPISODE_STORAGE": "graph",
               "NEPTUNE_MEMORY_EPISODE_DIR": str(tmp_path / "episodes"),
               "NEPTUNE_MEMORY_TOOL_EVENTS_DIR": str(tmp_path / "tool-events"),
               "NEPTUNE_MEMORY_TOOL_ACTIONS_SYNC": "0" if spawn else "1"}
        stage = stage or MagicMock(return_value=len(payload.get("tool_events") or []))
        code = 0
        with patch.dict(os.environ, env), \
             patch("sys.stdin", io.StringIO(json.dumps(payload))), \
             patch("neptune_memory.graph._query",
                   side_effect=lambda q, p=None: [{"scid": (p or {}).get("scid")}]
                   if p and "scid" in p
                   else [{"n": 1}] if "RETURN count(*) AS n" in q   # a link written
                   else []), \
             patch("neptune_memory.graph._resolve_id", side_effect=lambda s: s), \
             patch("neptune_memory.graph._get_session_id", return_value="session/s-1"), \
             patch("neptune_memory.graph._episode_id", return_value="episode/E-test0001"), \
             patch("neptune_memory.graph._tier_to_s3", side_effect=lambda t, e, f: (t, None)), \
             patch("neptune_memory.graph._generate_abstract", side_effect=lambda t: t[:50]), \
             patch("neptune_memory.graph._store_jsonld",
                   return_value={"id": EID, "interaction": "int-9"}), \
             patch("hooks.tooltrap_stage.stage_tool_actions", stage), \
             patch("sys.stdout", out), patch("sys.stderr", err):
            try:
                mod.main()
            except SystemExit as e:
                code = e.code or 0
        return code, out.getvalue(), err.getvalue(), stage

    def test_toolaction_creator_is_the_hosts_agent(self, tmp_path):
        """Review nit: KiroCrew ToolActions were all creator=kiro-cli."""
        events = [{"tool": "shell", "output": {}, "ts": 5}]
        code, _out, err, stage = self._run_graph(
            tmp_path, _payload(tool_events=events, agent="KiroCrewAgent"))
        assert code == 0, err
        assert stage.call_args.kwargs["creator"] == "KiroCrewAgent"

    def test_explicit_creator_overrides_the_doc_default(self, graph_mocks):
        from hooks.tooltrap_stage import stage_tool_actions
        stage_tool_actions(_events(2), EID, creator="KiroCrewAgent")
        creators = {p["creator"] for q, p in _Batch.instances[-1].stmts
                    if "MERGE (n:" in q}
        assert creators == {"KiroCrewAgent"}

    def test_tool_events_become_toolactions_on_the_episode(self, tmp_path):
        events = [{"tool": "shell", "input": {"command": "ls"}, "output": {"o": "a"}, "ts": 5}]
        code, out, err, stage = self._run_graph(tmp_path, _payload(tool_events=events))
        assert code == 0, err
        args, kwargs = stage.call_args
        assert args[1] == EID
        assert args[0] == [{"event": "postToolUse", "tool": "shell",
                            "input": {"command": "ls"}, "output": {"o": "a"}, "ts": 5}]
        assert kwargs["scope_id"] == SCOPE
        assert kwargs["interaction_id"] == "int-9"
        assert json.loads(out)["tool_actions"] == 1

    def test_toolaction_failure_does_not_fail_the_capture(self, tmp_path):
        events = [{"tool": "shell", "input": {}, "output": {}}]
        stage = MagicMock(side_effect=RuntimeError("s3 down"))
        code, out, err, _ = self._run_graph(tmp_path, _payload(tool_events=events), stage)
        assert code == 0
        res = json.loads(out)
        assert res["tool_actions"] == 0
        assert "s3 down" in res["tool_actions_error"]

    def test_no_tool_events_no_staging(self, tmp_path):
        code, out, err, stage = self._run_graph(tmp_path, _payload())
        assert code == 0, err
        stage.assert_not_called()

    def test_events_are_capped(self, tmp_path):
        mod = _load_cli()
        events = [{"tool": "t", "input": {}, "output": {}}] * (mod._MAX_TOOL_EVENTS + 10)
        code, out, err, stage = self._run_graph(tmp_path, _payload(tool_events=events))
        assert len(stage.call_args.args[0]) == mod._MAX_TOOL_EVENTS

    @pytest.mark.parametrize("bad", [{"x": 1}, ["not-an-object"], "str"])
    def test_malformed_tool_events_exit_2(self, tmp_path, bad):
        env = os.environ.copy()
        env.pop("NEPTUNE_GRAPH_ID", None)
        env["NEPTUNE_MEMORY_EPISODE_STORAGE"] = "local"
        env["NEPTUNE_MEMORY_EPISODE_DIR"] = str(tmp_path / "episodes")
        r = subprocess.run([sys.executable, str(CLI)], input=json.dumps(_payload(tool_events=bad)),
                           text=True, capture_output=True, env=env, cwd=str(ROOT), timeout=60)
        assert r.returncode == 2, r.stderr


class TestBackgroundToolActions:
    """Default path: the capture returns, a detached writer stages the events."""

    EVENTS = [{"tool": "shell", "input": {"command": "ls"}, "output": {"o": "a"}}]

    def test_capture_hands_events_to_a_background_job(self, tmp_path):
        spawn = MagicMock(return_value="job")
        code, out, err, stage = TestCaptureCliToolEvents()._run_graph(
            tmp_path, _payload(tool_events=self.EVENTS), spawn=spawn)
        assert code == 0, err
        stage.assert_not_called()
        job = spawn.call_args.args[0]
        assert job["episode_id"] == EID
        assert job["scope_id"] == SCOPE
        assert job["interaction_id"] == "int-9"
        assert job["events"][0]["tool"] == "shell"
        res = json.loads(out)
        assert res["tool_actions"] == 0
        assert res["tool_actions_pending"] == 1

    def test_spawn_failure_falls_back_to_inline(self, tmp_path):
        spawn = MagicMock(side_effect=OSError("no fork"))
        code, out, err, stage = TestCaptureCliToolEvents()._run_graph(
            tmp_path, _payload(tool_events=self.EVENTS), spawn=spawn)
        assert code == 0, err
        stage.assert_called_once()
        res = json.loads(out)
        assert res["tool_actions"] == 1
        assert "tool_actions_pending" not in res

    def test_spawned_writer_is_detached(self, tmp_path, monkeypatch):
        monkeypatch.setenv("NEPTUNE_MEMORY_TOOL_EVENTS_DIR", str(tmp_path / "te"))
        mod = _load_cli()
        with patch("subprocess.Popen") as popen:
            path = mod._spawn_tool_actions_job({"episode_id": EID, "events": []})
        kw = popen.call_args.kwargs
        assert kw["start_new_session"] is True
        assert kw["stdin"] == subprocess.DEVNULL
        assert popen.call_args.args[0][-2:] == ["--stage-tool-actions", path]
        assert json.loads(Path(path).read_text())["episode_id"] == EID
        assert oct(os.stat(Path(path).parent).st_mode & 0o777) == "0o700"

    def test_job_success_deletes_the_job(self, tmp_path):
        mod = _load_cli()
        job = tmp_path / "ta-1.json"
        job.write_text(json.dumps({"episode_id": EID, "scope_id": SCOPE,
                                   "events": [{"tool": "t"}]}))
        with patch("hooks.tooltrap_stage.stage_tool_actions", return_value=1) as st:
            assert mod._run_tool_actions_job(str(job)) == 0
        assert st.call_args.args[1] == EID
        assert not job.exists()

    def test_job_failure_keeps_a_failed_record(self, tmp_path):
        mod = _load_cli()
        job = tmp_path / "ta-2.json"
        job.write_text(json.dumps({"episode_id": EID, "events": [{"tool": "t"}]}))
        with patch("hooks.tooltrap_stage.stage_tool_actions",
                   side_effect=RuntimeError("s3 down")):
            assert mod._run_tool_actions_job(str(job)) == 1
        assert not job.exists()
        assert (tmp_path / "ta-2.json.failed").exists()

    def test_job_is_redacted_before_it_reaches_disk(self, tmp_path, monkeypatch):
        monkeypatch.setenv("NEPTUNE_MEMORY_TOOL_EVENTS_DIR", str(tmp_path / "te"))
        mod = _load_cli()
        redact = lambda t: (t.replace("hunter2", "[REDACTED]"), [])  # noqa: E731
        with patch("subprocess.Popen"):
            path = mod._spawn_tool_actions_job(
                {"episode_id": EID, "events": [{"tool": "t", "input": "pw hunter2"}]},
                redact=redact)
        text = Path(path).read_text()
        assert "hunter2" not in text and "[REDACTED]" in text

    def test_an_existing_loose_jobs_dir_is_tightened(self, tmp_path, monkeypatch):
        monkeypatch.setenv("NEPTUNE_MEMORY_TOOL_EVENTS_DIR", str(tmp_path / "te"))
        mod = _load_cli()
        jobs = Path(mod._tool_actions_jobs_dir())
        jobs.mkdir(parents=True, mode=0o755)
        os.chmod(jobs, 0o755)
        with patch("subprocess.Popen"):
            mod._spawn_tool_actions_job({"episode_id": EID, "events": []})
        assert oct(os.stat(jobs).st_mode & 0o777) == "0o700"

    def test_a_symlinked_jobs_dir_is_refused(self, tmp_path, monkeypatch):
        monkeypatch.setenv("NEPTUNE_MEMORY_TOOL_EVENTS_DIR", str(tmp_path / "te"))
        mod = _load_cli()
        jobs = Path(mod._tool_actions_jobs_dir())
        jobs.parent.mkdir(parents=True)
        (tmp_path / "elsewhere").mkdir()
        jobs.symlink_to(tmp_path / "elsewhere")
        with patch("subprocess.Popen") as popen, pytest.raises(RuntimeError):
            mod._spawn_tool_actions_job({"episode_id": EID, "events": []})
        popen.assert_not_called()
        assert list((tmp_path / "elsewhere").iterdir()) == []

    def test_stale_and_failed_jobs_are_swept_and_the_log_rotated(self, tmp_path):
        mod = _load_cli()
        old, fresh = time.time() - mod._JOB_TTL_S - 60, time.time()
        for name, mtime in (("ta-a.json", old), ("ta-b.json.failed", old),
                            ("ta-c.json", fresh), ("ta-d.json.failed", fresh),
                            ("unrelated.json", old)):
            p = tmp_path / name
            p.write_text("{}")
            os.utime(p, (mtime, mtime))
        (tmp_path / "tool-actions.log").write_bytes(b"x" * (mod._JOB_LOG_MAX + 1))
        assert mod._sweep_jobs_dir(str(tmp_path)) == 2
        left = sorted(p.name for p in tmp_path.iterdir())
        assert left == ["ta-c.json", "ta-d.json.failed", "tool-actions.log.1",
                        "unrelated.json"]

    @pytest.mark.skipif(not hasattr(__import__("signal"), "SIGALRM"),
                        reason="no SIGALRM")
    def test_a_hung_writer_times_out_into_a_failed_record(self, tmp_path, monkeypatch):
        monkeypatch.setenv("NEPTUNE_MEMORY_TOOL_ACTIONS_TIMEOUT", "1")
        mod = _load_cli()
        job = tmp_path / "ta-3.json"
        job.write_text(json.dumps({"episode_id": EID, "events": [{"tool": "t"}]}))
        with patch("hooks.tooltrap_stage.stage_tool_actions",
                   side_effect=lambda *a, **k: time.sleep(30)):
            t0 = time.time()
            assert mod._run_tool_actions_job(str(job)) == 1
        assert time.time() - t0 < 10
        assert (tmp_path / "ta-3.json.failed").exists()


class TestParallelUploads:
    def test_uploads_run_concurrently(self, graph_mocks):
        import threading
        import time
        from hooks.tooltrap_stage import stage_tool_actions
        active, peak, lock = [0], [0], threading.Lock()

        def slow(raw, rid, content_type, filename):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.05)
            with lock:
                active[0] -= 1
            return f"s3://bucket/{rid.rsplit('/', 1)[-1]}/{filename}"

        graph_mocks["upload"].side_effect = slow
        assert stage_tool_actions(_events(16), EID) == 16
        assert peak[0] > 1

    def test_order_is_preserved_despite_concurrency(self, graph_mocks):
        import random
        import time
        from hooks.tooltrap_stage import stage_tool_actions

        def jitter(raw, rid, content_type, filename):
            time.sleep(random.random() / 50)
            return f"s3://bucket/x/{filename}"

        graph_mocks["upload"].side_effect = jitter
        stage_tool_actions(_events(10), EID)
        creates = [p for q, p in _Batch.instances[-1].stmts if "MERGE (n:" in q]
        assert [p["seq"] for p in creates] == list(range(10))
        assert [p["src"] for p in creates] == [f"s3://bucket/x/tool{i}_{i}.json" for i in range(10)]


class TestEpisodeLinkFailure:
    """once the Episode is stored, a failed scope or session link
    is reported and never makes it count as absent — the chain append and the
    turn's ToolActions still run. (Real-graph twin: test_tooltrap_stage_integ.)"""

    def _run(self, monkeypatch, failing_marker, link_rows=1,
             error=ConnectionError("injected link failure MERGE (e {id: $eid})"),
             emit_raises=False, resolve=lambda x: x, fail_times=None, expect_fault=True,
             stored_id=EID, session_id=None):
        monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-test")
        monkeypatch.setenv("NEPTUNE_MEMORY_EPISODE_STORAGE", "graph")
        monkeypatch.setenv("NEPTUNE_MEMORY_TOOL_ACTIONS_SYNC", "1")
        monkeypatch.delenv("NEPTUNE_MEMORY_SESSION_ID", raising=False)
        import neptune_memory.graph as _graph
        # USI: the cache sentinel means "unresolved" (None means "no session");
        # capture pins the payload's session, and _iri needs an endpoint (F9:
        # a fixed one, never AWS).
        monkeypatch.setattr(_graph, "_session_id_cached", _graph._SESSION_UNRESOLVED)
        monkeypatch.setattr(_graph, "_endpoint", "https://g-test.example.invalid")
        loader = importlib.machinery.SourceFileLoader("capture_cli_linkfail", str(CLI))
        spec = importlib.util.spec_from_loader("capture_cli_linkfail", loader, origin=str(CLI))
        mod = importlib.util.module_from_spec(spec)
        mod.__file__ = str(CLI)
        loader.exec_module(mod)
        queries, jobs = [], []

        def query(q, params=None, **kw):
            queries.append((q, params))
            if failing_marker in q and (fail_times is None or
                                        sum(failing_marker in x for x, _ in queries) <= fail_times):
                raise error
            if "RETURN sc.id AS scid" in q and "$scid" in q:
                return [{"scid": SCOPE}]       # the binding resolves
            if "RETURN count(*) AS n" in q:
                return [{"n": link_rows}]      # a link query wrote its edge
            return []

        def write(job):
            jobs.append(job)
            return len(job["events"])

        mod._write_tool_actions = write
        chain = MagicMock()
        emitted = []

        def _emit(name, *a, **kw):
            emitted.append((name, a, kw))
            if emit_raises:
                raise RuntimeError("telemetry down")
        payload = {"prompt": "p", "assistant_response": "a",
                   "session_key": "unit/linkfail", "binding": SCOPE,
                   "tool_events": _events(2)}
        out = io.StringIO()
        code = 0
        with patch("neptune_memory.graph._query", side_effect=query), \
             patch("neptune_memory.graph._store_jsonld", return_value={"id": stored_id}), \
             patch("neptune_memory.graph._episode_id", return_value=stored_id), \
             patch("neptune_memory.graph._tier_to_s3", side_effect=lambda t, *a: (t, None)), \
             patch("neptune_memory.graph._generate_abstract", side_effect=lambda t: t[:50]), \
             patch("neptune_memory.graph._resolve_id", side_effect=resolve), \
             patch("neptune_memory.graph._get_session_id",
                   **({"return_value": session_id} if session_id else {"wraps": _graph._get_session_id})), \
             patch("neptune_memory.graph.chain_append_episode", chain), \
             patch("neptune_memory.telemetry.emit",
                   side_effect=_emit), \
             patch("sys.stdin", io.StringIO(json.dumps(payload))), \
             patch("sys.stdout", out):
            try:
                mod.main()
            except SystemExit as e:
                code = e.code or 0
        self.queries = queries
        assert not expect_fault or link_rows == 0 or any(failing_marker in q for q, _p in queries), \
            "fault never injected"
        result = json.loads(out.getvalue().strip().splitlines()[-1])
        return code, result, jobs, chain, emitted

    def test_failed_scope_link_keeps_toolactions_and_chain(self, monkeypatch):
        code, result, jobs, chain, emitted = self._run(monkeypatch, "(sc {id: $sc})")
        assert code == 0
        assert "injected" in result["episode_scope_error"]
        assert "episode_session_error" not in result
        assert result["tool_actions"] == 2 and len(jobs) == 1
        assert jobs[0]["episode_id"] == EID
        chain.assert_called_once()
        names = [n for n, _a, _kw in emitted]
        assert "EpisodeScopeLink" in names
        _n, a, kw = emitted[names.index("EpisodeScopeLink")]
        assert a[1] == "error" and kw["component"] == "hooks"
        # No query text or ids in telemetry: class name only.
        assert kw["properties"] == {"error_type": "ConnectionError"}

    def test_failed_session_link_keeps_toolactions(self, monkeypatch):
        code, result, jobs, chain, emitted = self._run(
            monkeypatch, "WITH s MATCH (e {id: $eid})")
        assert code == 0
        assert "injected" in result["episode_session_error"]
        assert "episode_scope_error" not in result
        assert result["tool_actions"] == 2 and len(jobs) == 1
        assert jobs[0]["episode_id"] == EID and jobs[0]["scope_id"] == SCOPE
        chain.assert_called_once()
        names = [n for n, _a, _kw in emitted]
        assert names.count("EpisodeSessionLink") == 1  # reported once, after the retry
        _n, a, kw = emitted[names.index("EpisodeSessionLink")]
        assert a[1] == "error" and kw["properties"] == {"error_type": "ConnectionError"}

    def test_result_fields_carry_no_query_text(self, monkeypatch):
        code, result, _jobs, _chain, _e = self._run(monkeypatch, "(sc {id: $sc})")
        msg = result["episode_scope_error"]
        assert msg == "injected link failure", msg   # cut before MERGE/{id:

    def test_query_text_cut_at_the_earliest_marker(self, monkeypatch):
        """A real error echoes the session query: MERGE … WITH s MATCH … ."""
        err = ConnectionError("boom: MERGE (s:`x` {id: $sid}) WITH s MATCH (e {id: $eid})")
        _c, result, _j, _ch, _e = self._run(
            monkeypatch, "WITH s MATCH (e {id: $eid})", error=err)
        assert result["episode_session_error"] == "boom", result

    def test_message_that_is_only_query_text_falls_back_to_class(self, monkeypatch):
        err = ConnectionError("MATCH (e {id: $eid}) failed")
        _c, result, _j, _ch, _e = self._run(monkeypatch, "(sc {id: $sc})", error=err)
        assert result["episode_scope_error"] == "ConnectionError", result

    def test_words_containing_keywords_are_not_cut(self, monkeypatch):
        err = ConnectionError("Connection RESET by peer; OFFSET 3")
        _c, result, _j, _ch, _e = self._run(monkeypatch, "(sc {id: $sc})", error=err)
        assert result["episode_scope_error"] == "Connection RESET by peer; OFFSET 3"

    def test_links_use_the_resolved_stored_ids(self, monkeypatch):
        """Raw ids could MERGE a second Session or MATCH no Episode."""
        resolve = lambda x: x if x.startswith("https://") else "https://g-test.example/" + x
        self._run(monkeypatch, "no-such-marker", resolve=resolve, expect_fault=False,
                  stored_id="episode/E-test0001", session_id="session/s-1")
        links = [p for q, p in self.queries if "RETURN count(*) AS n" in q]
        assert len(links) == 2, self.queries
        for p in links:
            assert p["eid"] == EID, p
        assert links[1]["sid"] == "https://g-test.example/session/s-1", links[1]

    def test_session_link_retry_succeeds(self, monkeypatch):
        marker = "WITH s MATCH (e {id: $eid})"
        _c, result, jobs, _ch, emitted = self._run(monkeypatch, marker, fail_times=1)
        assert "episode_session_error" not in result, result
        assert sum(marker in q for q, _p in self.queries) == 2
        assert "EpisodeSessionLink" not in [n for n, _a, _kw in emitted]
        assert len(jobs) == 1

    def test_failed_scope_link_leaves_toolactions_scope_less(self, monkeypatch):
        """ToolActions follow their Episode: no scope edge when its link failed."""
        _code, _result, jobs, _chain, _e = self._run(monkeypatch, "(sc {id: $sc})")
        assert jobs[0]["scope_id"] is None

    def test_a_link_matching_nothing_is_reported(self, monkeypatch):
        """MATCH…MERGE that finds no row writes nothing and raises nothing."""
        code, result, jobs, chain, emitted = self._run(
            monkeypatch, "no-such-marker-in-any-query", link_rows=0)
        assert code == 0
        assert "no link written" in result["episode_scope_error"]
        assert "no session link written" in result["episode_session_error"]
        assert len(jobs) == 1 and jobs[0]["scope_id"] is None
        chain.assert_called_once()

    def test_both_links_fail_and_telemetry_raises(self, monkeypatch):
        code, result, jobs, chain, _e = self._run(
            monkeypatch, "MERGE (e)-[:", emit_raises=True)
        assert code == 0
        assert result["episode_scope_error"] and result["episode_session_error"]
        assert result["tool_actions"] == 2
        chain.assert_called_once()

    def test_failed_episode_store_still_skips_toolactions(self, monkeypatch):
        """The episode itself not stored → no ToolActions, exit 1 (unchanged)."""
        monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-test")
        monkeypatch.setenv("NEPTUNE_MEMORY_EPISODE_STORAGE", "graph")
        monkeypatch.setenv("NEPTUNE_MEMORY_TOOL_ACTIONS_SYNC", "1")
        # The CLI sets this from session_key via os.environ; delenv makes
        # monkeypatch restore it at teardown so it cannot leak (AutoSDE r5p1).
        monkeypatch.delenv("NEPTUNE_MEMORY_SESSION_ID", raising=False)
        import neptune_memory.graph as _graph
        # USI: capture pins the payload session; _iri needs an endpoint (F9).
        monkeypatch.setattr(_graph, "_session_id_cached", _graph._SESSION_UNRESOLVED)
        monkeypatch.setattr(_graph, "_endpoint", "https://g-test.example.invalid")
        loader = importlib.machinery.SourceFileLoader("capture_cli_storefail", str(CLI))
        spec = importlib.util.spec_from_loader("capture_cli_storefail", loader, origin=str(CLI))
        mod = importlib.util.module_from_spec(spec)
        mod.__file__ = str(CLI)
        loader.exec_module(mod)
        jobs = []
        mod._write_tool_actions = lambda job: jobs.append(job) or 0
        payload = {"prompt": "p", "assistant_response": "a",
                   "session_key": "unit/storefail", "tool_events": _events(1)}
        with patch("neptune_memory.graph._query", return_value=[]), \
             patch("neptune_memory.graph._store_jsonld",
                   side_effect=ConnectionError("store down")), \
             patch("neptune_memory.graph._tier_to_s3", side_effect=lambda t, *a: (t, None)), \
             patch("neptune_memory.graph._generate_abstract", side_effect=lambda t: t), \
             patch("neptune_memory.graph._episode_id", return_value=EID), \
             patch("neptune_memory.graph._resolve_id", side_effect=lambda x: x), \
             patch("neptune_memory.graph.chain_append_episode") as chain, \
             patch("sys.stdin", io.StringIO(json.dumps(payload))), \
             patch("sys.stdout", io.StringIO()):
            with pytest.raises(SystemExit) as e:
                mod.main()
        assert e.value.code == 1
        assert jobs == []
        chain.assert_not_called()
