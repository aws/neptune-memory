# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the NeptuneMemory ⇄ KiroCrew integration.

Covers the seams that broke during the live bring-up, because each of those
was a wrong assumption about a contract rather than a coding slip — exactly
the class of bug a unit test has to pin:

* the ``AWS_DEFAULT_REGION`` guard (a host that exports it loses graph access),
* the capture CLI's field names (``assistant_response``, ``binding``),
* scope-resolution precedence (session → workspace → default),
* spool pairing, including the stale-entry and scope-at-prompt-time rules,
* hook dispatch, including "never fail a turn",
* wiring idempotency and surgical removal.

Run: ``python3 -m pytest integrations/kirocrew/test/test_kirocrew_app.py -q``
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import shutil
import types
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

APP_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_ROOT))

def _app_conftest():
    """The suite's isolation fixture module (asserted below), by path.

    A bare ``import conftest`` binds whichever ``conftest`` module is first in
    ``sys.modules``: run after ``test/`` (as T181's verify command does), that
    is the repo's ``test/conftest.py``, and 37 cases failed on its missing
    ``REAL_HOME``. The module pytest already imported from this directory is
    reused, never a second copy, because its guards are process-wide.
    """
    import importlib.util

    path = (APP_ROOT / "test" / "conftest.py").resolve()
    for mod in list(sys.modules.values()):
        f = getattr(mod, "__file__", None)
        if f and Path(f).resolve() == path:
            return mod
    spec = importlib.util.spec_from_file_location("nm_kirocrew_test_conftest", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["nm_kirocrew_test_conftest"] = mod
    spec.loader.exec_module(mod)
    return mod


conftest = _app_conftest()
import nmcore  # noqa: E402
from nmcore import wiring  # noqa: E402


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    """Point every nmcore path at an isolated temp dir.

    ``fs.realpath`` on the base: on macOS ``os.tmpdir()`` is a symlink, and
    nmcore compares resolved paths in the spool prune.
    """
    d = Path(os.path.realpath(tmp_path)) / "data"
    d.mkdir(parents=True)
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(d))
    return d


# ============================================================================
# graph_env — the region guard
# ============================================================================


class TestGraphEnv:
    def test_sets_aws_region_but_never_aws_default_region(self, data_dir):
        """The regression that cost the live bring-up 20 minutes.

        Exporting both region vars pins botocore ahead of NeptuneMemory's own
        regional-endpoint resolution and GetGraph fails against the wrong
        region. AWS_DEFAULT_REGION must never appear.
        """
        env = nmcore.graph_env({"graph_id": "g-abc", "aws_region": "us-east-1"})
        assert env["AWS_REGION"] == "us-east-1"
        assert "AWS_DEFAULT_REGION" not in env

    def test_omits_empty_values_rather_than_exporting_blanks(self, data_dir):
        """An unset profile must not shadow an ambient one with ``""``."""
        env = nmcore.graph_env({"graph_id": "", "aws_profile": "", "aws_region": ""})
        assert "AWS_PROFILE" not in env
        assert "NEPTUNE_GRAPH_ID" not in env
        assert "AWS_REGION" not in env

    def test_episode_storage_always_present(self, data_dir):
        env = nmcore.graph_env({})
        assert env["NEPTUNE_MEMORY_EPISODE_STORAGE"] == "both"


# ============================================================================
# Config
# ============================================================================


class TestConfig:
    def test_defaults_are_complete_when_no_file_exists(self, data_dir):
        cfg = nmcore.load_config()
        assert set(cfg) == set(nmcore.DEFAULT_CONFIG)

    def test_string_timeouts_are_coerced(self, data_dir):
        """The config file is user-editable; a string would reach subprocess."""
        nmcore.write_json(data_dir / "config.json", {"context_timeout_ms": "2500"})
        assert nmcore.load_config()["context_timeout_ms"] == 2500

    def test_garbage_timeout_falls_back_to_default(self, data_dir):
        nmcore.write_json(data_dir / "config.json", {"capture_timeout_ms": "soon"})
        assert nmcore.load_config()["capture_timeout_ms"] == 10000

    def test_corrupt_config_does_not_raise(self, data_dir):
        (data_dir / "config.json").write_text("{not json", encoding="utf-8")
        assert nmcore.load_config()["episode_storage"] == "both"

    def test_save_drops_unknown_keys(self, data_dir):
        nmcore.save_config({"graph_id": "g-x", "malicious": "yes"})
        assert "malicious" not in nmcore.load_config()

    def test_save_preserves_supervisor_operational_keys(self, data_dir):
        """load_config preserves hand-edited keys and the
        supervisor lifecycle reads them — a settings-panel save that dropped
        s3_bucket / supervisor_worker_agent / supervisor_worker_options would
        silently undo a deployment's worker shaping on its first write."""
        nmcore.save_config({"graph_id": "g-x",
                            "s3_bucket": "my-bucket",
                            "supervisor_worker_agent": "NeptuneMemoryBuilder",
                            "supervisor_worker_options": "--trust-all-tools",
                            "malicious": "yes"})
        cfg = nmcore.load_config()
        assert cfg["s3_bucket"] == "my-bucket"
        assert cfg["supervisor_worker_agent"] == "NeptuneMemoryBuilder"
        assert cfg["supervisor_worker_options"] == "--trust-all-tools"
        assert "malicious" not in cfg
        # A second save without them (panel round-trip carries them via
        # load_config) must not resurrect stale values from DEFAULT_CONFIG.
        nmcore.save_config(cfg)
        assert nmcore.load_config()["s3_bucket"] == "my-bucket"

    def test_the_mcp_shim_drops_inherited_aws_default_region(self):
        """graph_env never emits AWS_DEFAULT_REGION (the
        measured wrong-region GetGraph incident), but an inherited one would
        pass straight through the shim's execve — the one spawn path that
        did not pop it."""
        shim = (APP_ROOT / "bin" / "nm-kirocrew-mcp-shim").read_text(encoding="utf-8")
        # through the shared helper, which also drops an inherited
        # NEPTUNE_GRAPH_REGION (TestScrubInheritedRegion has the behaviour).
        assert "nmcore.scrub_inherited_region(env, graph)" in shim


class TestScrubInheritedRegion:
    """ with the app's region unset (us-east-1), an inherited
    NEPTUNE_GRAPH_REGION would outrank that in graph.py, and a move back to
    us-east-1 would never reach the child."""

    def test_an_inherited_graph_region_is_dropped(self):
        env = {"NEPTUNE_GRAPH_REGION": "eu-west-1", "AWS_DEFAULT_REGION": "eu-west-1", "X": "1"}
        nmcore.scrub_inherited_region(env, {})
        assert env == {"X": "1"}

    def test_our_own_graph_region_is_kept(self):
        ours = {"NEPTUNE_GRAPH_REGION": "ap-south-1"}
        env = {"AWS_DEFAULT_REGION": "eu-west-1", **ours}
        nmcore.scrub_inherited_region(env, ours)
        assert env == ours

    @pytest.mark.parametrize("cfg, want", [
        ({"aws_region": ""}, None),
        ({"aws_region": "ap-south-1", "config_schema": 2}, "ap-south-1"),
    ])
    def test_nmcore_run(self, monkeypatch, cfg, want):
        monkeypatch.setenv("NEPTUNE_GRAPH_REGION", "eu-west-1")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
        seen = {}

        def fake_run(argv, **kwargs):
            seen.update(kwargs["env"])
            return subprocess.CompletedProcess(argv, 0, b"", b"")

        monkeypatch.setattr(nmcore.subprocess, "run", fake_run)
        nmcore._run(["true"], "", 1000, cfg)
        assert seen.get("NEPTUNE_GRAPH_REGION") == want
        assert "AWS_DEFAULT_REGION" not in seen

    @pytest.mark.parametrize("extra, want", [
        ({}, None),
        ({"NEPTUNE_GRAPH_REGION": "ap-south-1"}, "ap-south-1"),
    ])
    def test_admin_run(self, monkeypatch, extra, want):
        from nmcore import admin
        monkeypatch.setenv("NEPTUNE_GRAPH_REGION", "eu-west-1")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
        monkeypatch.setattr(admin, "_say", lambda s: None)
        argv = [sys.executable, "-c",
                "import os; print(os.environ.get('NEPTUNE_GRAPH_REGION'), "
                "os.environ.get('AWS_DEFAULT_REGION'))"]
        code, out = admin._run(argv, env_extra=extra, quiet=True, stdout_only=True)
        assert code == 0
        assert out.split() == [str(want), "None"]


# ============================================================================
# Scope resolution
# ============================================================================



# ============================================================================
# Spool
# ============================================================================


class TestSpool:
    def test_round_trip_carries_prompt_and_prompt_time_scope(self, data_dir):
        nmcore.spool_prompt("slot:a/1", "hello", "scope/S-0000aa11", "/tmp/proj")
        rec = nmcore.take_prompt("slot:a/1")
        assert rec["prompt"] == "hello"
        assert rec["scope_id"] == "scope/S-0000aa11"
        assert rec["cwd"] == "/tmp/proj"

    def test_take_is_destructive(self, data_dir):
        """A second Stop for the same session must not re-pair the prompt."""
        nmcore.spool_prompt("slot:a/1", "hello", "")
        assert nmcore.take_prompt("slot:a/1")["prompt"] == "hello"
        assert nmcore.take_prompt("slot:a/1") == {}

    def test_expired_entry_is_dropped_not_paired(self, data_dir):
        """A turn whose Stop never fired must not pair with a later turn."""
        nmcore.spool_prompt("slot:a/1", "stale", "")
        path = nmcore._spool_path("slot:a/1")
        rec = nmcore.read_json(path, {})
        rec["ts"] = time.time() - (nmcore.SPOOL_TTL_SECS + 60)
        nmcore.write_json(path, rec)
        assert nmcore.take_prompt("slot:a/1") == {}

    def test_session_keys_with_slashes_stay_inside_the_spool_dir(self, data_dir):
        """A KiroCrew session key contains ``:`` and ``/``."""
        nmcore.spool_prompt("slot:dashboard/3", "x", "")
        p = nmcore._spool_path("slot:dashboard/3")
        assert p.parent == data_dir / "spool"
        assert p.exists()

    def test_distinct_sessions_do_not_collide(self, data_dir):
        nmcore.spool_prompt("slot:a/1", "first", "")
        nmcore.spool_prompt("slot:a/2", "second", "")
        assert nmcore.take_prompt("slot:a/1")["prompt"] == "first"
        assert nmcore.take_prompt("slot:a/2")["prompt"] == "second"

    def test_an_excluded_turn_spools_a_marker_never_the_text(self, data_dir):
        """The "not recorded" promise covers the spool file too: a turn that
        crashes between prompt and Stop must not leave the private prompt on
        disk for the TTL. The marker keeps the pairing (scope, exclusion,
        honest length) without the words."""
        nmcore.spool_prompt("slot:a/1", "the private words", "scope/S-0000aa11",
                            excluded=True)
        raw = nmcore.read_json(nmcore._spool_path("slot:a/1"), {})
        assert raw["prompt"] == ""
        assert "private words" not in json.dumps(raw)
        assert raw["excluded"] is True
        assert raw["prompt_chars"] == len("the private words")
        assert raw["scope_id"] == "scope/S-0000aa11"

    def test_a_non_excluded_turn_still_spools_the_text(self, data_dir):
        nmcore.spool_prompt("slot:a/1", "ordinary words", "", excluded=False)
        assert nmcore.take_prompt("slot:a/1")["prompt"] == "ordinary words"


# ============================================================================
# Capture payload contract
# ============================================================================


class TestCapturePayload:
    """The CLI requires ``prompt`` + ``assistant_response``; the scope arrives
    as ``binding``. Getting these wrong exits 2, which is what happened live.
    """

    def _spy(self, monkeypatch, data_dir):
        seen: dict = {}

        def fake_run(argv, stdin_text, timeout_ms, cfg):
            seen["argv"] = argv
            seen["doc"] = json.loads(stdin_text)
            return 0, "", ""

        monkeypatch.setattr(nmcore, "_run", fake_run)
        monkeypatch.setattr(nmcore, "which_cli", lambda n: f"/fake/{n}")
        return seen

    def test_uses_assistant_response_and_binding(self, data_dir, monkeypatch):
        seen = self._spy(monkeypatch, data_dir)
        assert nmcore.capture_episode(
            scope_id="scope/S-0000aa11", prompt="p", response="r",
            session_key="slot:a/1", cwd="/tmp",
        )
        doc = seen["doc"]
        assert doc["assistant_response"] == "r"
        assert doc["binding"] == "scope/S-0000aa11"
        assert "response" not in doc
        assert "scope_id" not in doc

    def test_unbound_is_never_captured(self, data_dir, monkeypatch):
        """An unbound turn writes nothing, for every agent: an episode with no
        scope edge is injected nowhere. Binding a chat is the opt-in."""
        seen = self._spy(monkeypatch, data_dir)
        assert not nmcore.capture_episode(
            scope_id="", prompt="p", response="r", session_key="s", cwd="/tmp"
        )
        assert "doc" not in seen

    def test_half_a_turn_is_not_sent(self, data_dir, monkeypatch):
        """Both halves are required — sending one spends a subprocess to earn
        a guaranteed exit 2."""
        seen = self._spy(monkeypatch, data_dir)
        # A real scope, so the empty-scope guard does not short-circuit and the
        # half-turn guard is what actually rejects these.
        assert not nmcore.capture_episode(
            scope_id="scope/S-0000aa11", prompt="p", response="   ", session_key="s", cwd="/tmp"
        )
        assert not nmcore.capture_episode(
            scope_id="scope/S-0000aa11", prompt="", response="r", session_key="s", cwd="/tmp"
        )
        assert "doc" not in seen

    def test_truncation_is_reported_when_caps_bite(self, data_dir, monkeypatch):
        seen = self._spy(monkeypatch, data_dir)
        nmcore.capture_episode(
            scope_id="scope/S-0000aa11", prompt="p" * (nmcore.MAX_PROMPT_CHARS + 1), response="r",
            session_key="s", cwd="/tmp",
        )
        assert seen["doc"]["truncated"] is True
        assert len(seen["doc"]["prompt"]) == nmcore.MAX_PROMPT_CHARS

    def test_disabled_capture_is_a_no_op(self, data_dir, monkeypatch):
        seen = self._spy(monkeypatch, data_dir)
        nmcore.save_config({**nmcore.DEFAULT_CONFIG, "capture_enabled": False})
        assert not nmcore.capture_episode(
            scope_id="", prompt="p", response="r", session_key="s", cwd="/tmp"
        )
        assert "doc" not in seen


# ============================================================================
# Scope list parsing
# ============================================================================


class TestListScopes:
    def test_parses_label_and_normalizes_null_parent(self, data_dir, monkeypatch):
        """The CLI emits ``label``, and a root scope reports ``parent: null``."""
        payload = json.dumps(
            {
                "contract_version": 1,
                "scopes": [
                    {"id": "scope/S-root0000", "label": "SELinux", "kind": "project", "parent": None},
                    {"id": "scope/S-kid00000", "label": "M1", "kind": "milestone", "parent": "scope/S-root0000"},
                ],
            }
        )
        monkeypatch.setattr(nmcore, "which_cli", lambda n: "/fake/cli")
        monkeypatch.setattr(nmcore, "_run", lambda *a, **k: (0, payload, ""))
        rows = nmcore.list_scopes({})
        assert rows[0] == {"id": "scope/S-root0000", "name": "SELinux", "kind": "project", "parent": ""}
        assert rows[1]["parent"] == "scope/S-root0000"

    def test_failure_yields_empty_list_not_an_exception(self, data_dir, monkeypatch):
        monkeypatch.setattr(nmcore, "which_cli", lambda n: "/fake/cli")
        monkeypatch.setattr(nmcore, "_run", lambda *a, **k: (1, "", "boom"))
        assert nmcore.list_scopes({}) == []

    def test_tab_separated_fallback_is_accepted(self, data_dir, monkeypatch):
        monkeypatch.setattr(nmcore, "which_cli", lambda n: "/fake/cli")
        monkeypatch.setattr(nmcore, "_run", lambda *a, **k: (0, "scope/S-0000aa11\tOld Format\n", ""))
        assert nmcore.list_scopes({})[0]["name"] == "Old Format"


# ============================================================================
# Context cache — the write-behind split
# ============================================================================


class TestContextCache:
    """The prompt hook is a fresh process per turn, so the block it injects has
    to come from disk or from a ~850ms fetch it pays in the user's wait. These
    pin the read/refresh split and, more importantly, its failure semantics: a
    transient timeout must never be the reason an agent reasons without the
    constraints it believes it has seen."""

    CFG = {
        "graph_id": "g-aaa111",
        "aws_profile": "p1",
        "aws_region": "us-east-1",
        "episode_storage": "both",
        "inject_enabled": True,
        "context_timeout_ms": 4000,
        "context_refresh_s": 60,
        "context_stale_max_s": 3600,
    }

    def _spy(self, monkeypatch, result=(0, "BLOCK", "")):
        """Fake the CLI and count invocations."""
        calls: list = []
        monkeypatch.setattr(nmcore, "which_cli", lambda n: "/fake/cli")

        def fake_run(argv, stdin_text, timeout_ms, cfg):
            calls.append(json.loads(stdin_text))
            return result

        monkeypatch.setattr(nmcore, "_run", fake_run)
        return calls

    # -- the split itself ---------------------------------------------------

    def test_cold_read_fetches_once_then_serves_from_cache(self, data_dir, monkeypatch):
        calls = self._spy(monkeypatch)
        block, why = nmcore.read_context("scope/S-0000aa11", self.CFG)
        assert (block, why) == ("BLOCK", "fetch")
        assert len(calls) == 1
        # Second turn: same answer, no subprocess.
        block2, why2 = nmcore.read_context("scope/S-0000aa11", self.CFG)
        assert block2 == "BLOCK"
        assert why2.startswith("cache age=")
        assert len(calls) == 1, "warm read must not spawn the CLI"

    def test_the_cli_receives_the_declared_contract(self, data_dir, monkeypatch):
        calls = self._spy(monkeypatch)
        nmcore.read_context("scope/S-0000aa11", self.CFG)
        assert calls[0] == {
            "contract_version": nmcore.CONTEXT_CONTRACT_VERSION,
            "scope_id": "scope/S-0000aa11",
            "max_constraints": nmcore.CONTEXT_MAX_CONSTRAINTS,
        }

    def test_unbound_and_disabled_are_distinguishable_and_free(self, data_dir, monkeypatch):
        calls = self._spy(monkeypatch)
        assert nmcore.read_context("", self.CFG) == ("", "unbound")
        assert nmcore.read_context("scope/S-0000aa11", {**self.CFG, "inject_enabled": False}) == (
            "",
            "off",
        )
        assert calls == [], "neither case may spawn anything"

    # -- keying -------------------------------------------------------------

    def test_key_separates_scope_profile_graph_and_region(self, data_dir):
        base = nmcore._context_cache_path("scope/S-0000aa11", self.CFG)
        assert base != nmcore._context_cache_path("scope/S-0000bb22", self.CFG)
        for field, value in (
            ("aws_profile", "p2"),
            ("graph_id", "g-bbb222"),
            ("aws_region", "us-west-2"),
            ("episode_storage", "graph"),
        ):
            assert base != nmcore._context_cache_path(
                "scope/S-0000aa11", {**self.CFG, field: value}
            ), f"{field} must be part of the cache key"

    def test_a_contract_bump_misses_rather_than_serving_the_old_shape(
        self, data_dir, monkeypatch
    ):
        self._spy(monkeypatch)
        nmcore.read_context("scope/S-0000aa11", self.CFG)
        monkeypatch.setattr(nmcore, "CONTEXT_CONTRACT_VERSION", nmcore.CONTEXT_CONTRACT_VERSION + 1)
        assert nmcore._context_cache_read("scope/S-0000aa11", self.CFG) == {}

    def test_filename_does_not_carry_the_scope_id(self, data_dir, monkeypatch):
        self._spy(monkeypatch)
        nmcore.read_context("scope/S-0000aa11", self.CFG)
        names = [p.name for p in (data_dir / "context-cache").iterdir()]
        assert names and all("S-0000aa11" not in n for n in names)

    def test_a_record_whose_key_does_not_match_is_ignored(self, data_dir, monkeypatch):
        """The filename is a truncated digest, so the stored key is what actually
        proves the record belongs to this scope."""
        self._spy(monkeypatch)
        nmcore.read_context("scope/S-0000aa11", self.CFG)
        path = nmcore._context_cache_path("scope/S-0000aa11", self.CFG)
        rec = json.loads(path.read_text())
        rec["key"] = "somebody/else|g-aaa111|p1|us-east-1|both|c1|m10"
        path.write_text(json.dumps(rec))
        assert nmcore._context_cache_read("scope/S-0000aa11", self.CFG) == {}

    def test_corrupt_records_degrade_to_a_fetch_rather_than_raising(self, data_dir, monkeypatch):
        calls = self._spy(monkeypatch)
        path = nmcore._context_cache_path("scope/S-0000aa11", self.CFG)
        path.parent.mkdir(parents=True, exist_ok=True)
        for bad in ("{not json", "[]", '{"key": null}', '{"ts": "soon"}'):
            path.write_text(bad)
            assert nmcore._context_cache_read("scope/S-0000aa11", self.CFG) == {}
        assert nmcore.read_context("scope/S-0000aa11", self.CFG)[0] == "BLOCK"
        assert len(calls) == 1

    # -- an empty scope is an ANSWER, not a failure -------------------------

    def test_an_empty_block_is_cached_so_an_empty_scope_does_not_thrash(
        self, data_dir, monkeypatch
    ):
        """Exit 0 with no output means the scope has no constraints yet. Refusing
        to cache that (the obvious reading of "don't cache empty") makes every
        turn on a new scope pay an inline fetch forever."""
        calls = self._spy(monkeypatch, result=(0, "", ""))
        assert nmcore.read_context("scope/S-0000aa11", self.CFG) == ("", "fetch-empty")
        block, why = nmcore.read_context("scope/S-0000aa11", self.CFG)
        assert block == ""
        assert why.startswith("cache-empty age=")
        assert len(calls) == 1

    def test_a_failure_is_not_cached_as_empty(self, data_dir, monkeypatch):
        calls = self._spy(monkeypatch, result=(124, "", "timeout after 4000ms"))
        assert nmcore.read_context("scope/S-0000aa11", self.CFG) == ("", "miss")
        assert nmcore._context_cache_read("scope/S-0000aa11", self.CFG) == {}
        nmcore.read_context("scope/S-0000aa11", self.CFG)
        assert len(calls) == 2, "a failure must not pin an empty block"

    # -- failure semantics --------------------------------------------------

    def test_a_failed_refresh_leaves_the_previous_block_in_place(self, data_dir, monkeypatch):
        self._spy(monkeypatch)
        assert nmcore.refresh_context("scope/S-0000aa11", self.CFG) == "BLOCK"
        self._spy(monkeypatch, result=(124, "", "timeout"))
        assert nmcore.refresh_context("scope/S-0000aa11", self.CFG) == ""
        assert nmcore._context_cache_read("scope/S-0000aa11", self.CFG)["block"] == "BLOCK"

    def test_past_the_ceiling_it_refetches_but_still_falls_back_when_that_fails(
        self, data_dir, monkeypatch
    ):
        """The age ceiling decides when to RE-FETCH, not when to stop trusting.
        Serving an hour-old constraint list beats serving none, which is what
        this path did before the cache existed."""
        self._spy(monkeypatch)
        nmcore.read_context("scope/S-0000aa11", self.CFG)
        path = nmcore._context_cache_path("scope/S-0000aa11", self.CFG)
        rec = json.loads(path.read_text())
        rec["ts"] = time.time() - 7200  # two hours old, ceiling is one
        path.write_text(json.dumps(rec))

        calls = self._spy(monkeypatch, result=(124, "", "timeout"))
        block, why = nmcore.read_context("scope/S-0000aa11", self.CFG)
        assert block == "BLOCK"
        assert why.startswith("stale-fallback age=")
        assert len(calls) == 1, "it must have tried before falling back"

    def test_past_the_ceiling_a_successful_refetch_wins(self, data_dir, monkeypatch):
        self._spy(monkeypatch)
        nmcore.read_context("scope/S-0000aa11", self.CFG)
        path = nmcore._context_cache_path("scope/S-0000aa11", self.CFG)
        rec = json.loads(path.read_text())
        rec["ts"] = time.time() - 7200
        path.write_text(json.dumps(rec))
        self._spy(monkeypatch, result=(0, "NEWER", ""))
        assert nmcore.read_context("scope/S-0000aa11", self.CFG) == ("NEWER", "fetch")

    # -- the refresh window ------------------------------------------------

    def test_the_window_is_claimed_once_per_interval(self, data_dir, monkeypatch):
        self._spy(monkeypatch)
        nmcore.refresh_context("scope/S-0000aa11", self.CFG)
        assert nmcore.claim_refresh_window("scope/S-0000aa11", self.CFG) is False
        # A window that has elapsed is claimable again.
        path = nmcore._context_cache_path("scope/S-0000aa11", self.CFG)
        rec = json.loads(path.read_text())
        rec["attempt_ts"] = time.time() - 120
        path.write_text(json.dumps(rec))
        assert nmcore.claim_refresh_window("scope/S-0000aa11", self.CFG) is True

    def test_claiming_stamps_before_the_fetch_so_a_broken_graph_is_bounded(
        self, data_dir, monkeypatch
    ):
        """The stamp must survive a refresh that then fails — otherwise every
        Stop hook pays the full timeout for as long as the graph is unhealthy."""
        self._spy(monkeypatch, result=(124, "", "timeout"))
        assert nmcore.claim_refresh_window("scope/S-0000aa11", self.CFG) is True
        nmcore.refresh_context("scope/S-0000aa11", self.CFG)
        assert nmcore.claim_refresh_window("scope/S-0000aa11", self.CFG) is False

    def test_claiming_preserves_the_block_it_may_have_to_fall_back_to(
        self, data_dir, monkeypatch
    ):
        self._spy(monkeypatch)
        nmcore.refresh_context("scope/S-0000aa11", self.CFG)
        path = nmcore._context_cache_path("scope/S-0000aa11", self.CFG)
        rec = json.loads(path.read_text())
        rec["attempt_ts"] = 0.0
        path.write_text(json.dumps(rec))
        assert nmcore.claim_refresh_window("scope/S-0000aa11", self.CFG) is True
        after = nmcore._context_cache_read("scope/S-0000aa11", self.CFG)
        assert after["block"] == "BLOCK"
        assert after["ts"] == rec["ts"], "the claim must not pretend the block is fresh"

    def test_a_claim_on_a_cold_scope_does_not_look_like_a_cached_answer(
        self, data_dir, monkeypatch
    ):
        """The claim writes a record before any block exists. read_context must
        treat ts=0 as no answer, not as an empty context block."""
        assert nmcore.claim_refresh_window("scope/S-0000aa11", self.CFG) is True
        calls = self._spy(monkeypatch)
        assert nmcore.read_context("scope/S-0000aa11", self.CFG) == ("BLOCK", "fetch")
        assert len(calls) == 1

    def test_no_window_is_claimed_when_injection_is_off_or_unbound(self, data_dir):
        assert nmcore.claim_refresh_window("", self.CFG) is False
        assert (
            nmcore.claim_refresh_window(
                "scope/S-0000aa11", {**self.CFG, "inject_enabled": False}
            )
            is False
        )

    # -- on-disk hygiene ---------------------------------------------------

    def test_cache_is_0600_inside_a_0700_dir(self, data_dir, monkeypatch):
        self._spy(monkeypatch)
        nmcore.read_context("scope/S-0000aa11", self.CFG)
        path = nmcore._context_cache_path("scope/S-0000aa11", self.CFG)
        assert oct(path.stat().st_mode)[-3:] == "600"
        assert oct(path.parent.stat().st_mode)[-3:] == "700"

    def test_two_scopes_round_trip_independently(self, data_dir, monkeypatch):
        self._spy(monkeypatch, result=(0, "A-BLOCK", ""))
        nmcore.refresh_context("scope/S-0000aa11", self.CFG)
        self._spy(monkeypatch, result=(0, "B-BLOCK", ""))
        nmcore.refresh_context("scope/S-0000bb22", self.CFG)
        assert nmcore.read_context("scope/S-0000aa11", self.CFG)[0] == "A-BLOCK"
        assert nmcore.read_context("scope/S-0000bb22", self.CFG)[0] == "B-BLOCK"

    @pytest.mark.skipif(
        os.geteuid() == 0,
        reason="root ignores permission bits — chmod 0o500 cannot make the dir unwritable",
    )
    def test_an_unwritable_cache_dir_degrades_to_a_fetch_per_turn(self, data_dir, monkeypatch):
        """Exactly the behaviour this change replaced — so the failure mode of
        the cache is the old code, not a broken turn."""
        calls = self._spy(monkeypatch)
        cache_dir = data_dir / "context-cache"
        cache_dir.mkdir()
        cache_dir.chmod(0o500)
        try:
            assert nmcore.read_context("scope/S-0000aa11", self.CFG) == ("BLOCK", "fetch")
            assert nmcore.read_context("scope/S-0000aa11", self.CFG) == ("BLOCK", "fetch")
            assert len(calls) == 2
        finally:
            cache_dir.chmod(0o700)

    def test_a_runaway_block_is_capped_before_it_is_persisted(self, data_dir, monkeypatch):
        """The cache would otherwise re-inject a pathological block for a whole
        staleness window instead of for one turn."""
        huge = "x" * (nmcore.MAX_CONTEXT_BLOCK_CHARS + 5000)
        self._spy(monkeypatch, result=(0, huge, ""))
        block, why = nmcore.read_context("scope/S-0000aa11", self.CFG)
        assert why == "fetch"
        assert len(block) == nmcore.MAX_CONTEXT_BLOCK_CHARS
        rec = nmcore._context_cache_read("scope/S-0000aa11", self.CFG)
        assert len(rec["block"]) == nmcore.MAX_CONTEXT_BLOCK_CHARS
        assert "truncated" in (data_dir / "nm-kirocrew.log").read_text()

    # -- eviction ----------------------------------------------------------

    def test_entries_past_the_grace_window_are_deleted_not_merely_ignored(
        self, data_dir, monkeypatch
    ):
        self._spy(monkeypatch)
        nmcore.refresh_context("scope/S-oldscope", self.CFG)
        stale = nmcore._context_cache_path("scope/S-oldscope", self.CFG)
        old = time.time() - self.CFG["context_stale_max_s"] * 3
        os.utime(stale, (old, old))
        nmcore.refresh_context("scope/S-livescope", self.CFG)
        assert not stale.exists()
        assert nmcore._context_cache_path("scope/S-livescope", self.CFG).exists()

    def test_an_entry_inside_the_grace_window_survives(self, data_dir, monkeypatch):
        """Just past the ceiling it is still the stale-fallback value, so
        pruning at the ceiling itself would destroy what the failure path needs."""
        self._spy(monkeypatch)
        nmcore.refresh_context("scope/S-recent0", self.CFG)
        path = nmcore._context_cache_path("scope/S-recent0", self.CFG)
        just_past = time.time() - (self.CFG["context_stale_max_s"] + 60)
        os.utime(path, (just_past, just_past))
        nmcore.refresh_context("scope/S-livescope", self.CFG)
        assert path.exists()

    def test_malformed_entries_age_out_by_mtime(self, data_dir, monkeypatch):
        self._spy(monkeypatch)
        nmcore.refresh_context("scope/S-livescope", self.CFG)
        junk = data_dir / "context-cache" / "ctx-deadbeefdeadbeef.json"
        junk.write_text("{truncated")
        old = time.time() - self.CFG["context_stale_max_s"] * 3
        os.utime(junk, (old, old))
        nmcore.refresh_context("scope/S-other000", self.CFG)
        assert not junk.exists()

    def test_prune_leaves_foreign_files_and_subdirs_alone(self, data_dir, monkeypatch):
        self._spy(monkeypatch)
        nmcore.refresh_context("scope/S-livescope", self.CFG)
        d = data_dir / "context-cache"
        foreign = d / "endpoint-cache.json"
        foreign.write_text("{}")
        sub = d / "nested"
        sub.mkdir()
        old = time.time() - self.CFG["context_stale_max_s"] * 5
        os.utime(foreign, (old, old))
        os.utime(sub, (old, old))
        nmcore.refresh_context("scope/S-other000", self.CFG)
        assert foreign.exists() and sub.is_dir()

    def test_many_rebinds_converge_to_the_live_entry(self, data_dir, monkeypatch):
        """The case that motivated the pass: a chat rebound repeatedly leaves one
        ~8 KB entry per scope it ever pointed at."""
        self._spy(monkeypatch)
        old = time.time() - self.CFG["context_stale_max_s"] * 4
        for n in range(12):
            nmcore.refresh_context(f"scope/S-old{n:05d}", self.CFG)
            p = nmcore._context_cache_path(f"scope/S-old{n:05d}", self.CFG)
            os.utime(p, (old, old))
        nmcore.refresh_context("scope/S-current0", self.CFG)
        assert [p.name for p in (data_dir / "context-cache").iterdir()] == [
            nmcore._context_cache_path("scope/S-current0", self.CFG).name
        ]

    def test_a_string_knob_in_the_config_file_does_not_raise(self, data_dir):
        """The config file is user-editable and these values reach arithmetic."""
        nmcore.write_json(
            data_dir / "config.json",
            {"context_stale_max_s": "soon", "context_refresh_s": None},
        )
        cfg = nmcore.load_config()
        assert cfg["context_stale_max_s"] == nmcore.DEFAULT_CONTEXT_STALE_MAX_S
        assert cfg["context_refresh_s"] == nmcore.DEFAULT_CONTEXT_REFRESH_S


# ============================================================================
# Wiring
# ============================================================================


class TestWiring:
    @pytest.fixture()
    def mc_dir(self, tmp_path, monkeypatch):
        d = Path(os.path.realpath(tmp_path)) / "kirocrew"
        d.mkdir(parents=True)
        monkeypatch.setenv("KIROCREW_HOME", str(d))
        # NEVER delenv this: data_dir() would fall back to the real instance and
        # a test would write into a live app's data dir. (It did — a test's
        # folder binding landed in production on 2026-08-24.) Point it at a path
        # whose shape kirocrew_config_dir() deliberately does not trust, so the
        # KIROCREW_HOME branch is exercised while data stays isolated.
        monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(d / "isolated-data"))
        return d

    def test_installs_exactly_four_hooks_on_the_right_events(self, mc_dir, tmp_path):
        wiring.install_hooks(tmp_path / "hook", tmp_path / "data")
        doc = json.loads((mc_dir / "hooks.json").read_text())
        events = sorted(h["event"] for h in doc["hooks"])
        assert events == ["PostToolUse", "PreToolUse", "Stop", "UserPromptSubmit"]

    def test_tool_hooks_get_the_short_budget(self, mc_dir, tmp_path):
        """KiroCrew awaits PreToolUse: a stuck spool hook must not stall the tool."""
        wiring.install_hooks(tmp_path / "hook", tmp_path / "data")
        doc = json.loads((mc_dir / "hooks.json").read_text())
        by_event = {h["event"]: h["timeout"] for h in doc["hooks"]}
        assert by_event["PreToolUse"] == by_event["PostToolUse"] == wiring._TOOL_HOOK_TIMEOUT_SECS
        assert by_event["Stop"] == wiring._HOOK_TIMEOUT_SECS

    def test_reinstall_is_idempotent(self, mc_dir, tmp_path):
        """A re-enable must not stack a second copy of each hook."""
        for _ in range(3):
            wiring.install_hooks(tmp_path / "hook", tmp_path / "data")
        doc = json.loads((mc_dir / "hooks.json").read_text())
        assert len(doc["hooks"]) == 4

    def test_user_hooks_are_preserved_through_install_and_remove(self, mc_dir, tmp_path):
        """The blast-radius test: this file is the user's, not ours."""
        mine = {"id": "u1", "name": "My own hook", "event": "Stop", "command": "true"}
        (mc_dir / "hooks.json").write_text(json.dumps({"hooks": [mine]}), encoding="utf-8")
        wiring.install_hooks(tmp_path / "hook", tmp_path / "data")
        removed = wiring.remove_hooks()
        doc = json.loads((mc_dir / "hooks.json").read_text())
        assert removed == 4
        assert doc["hooks"] == [mine]

    def test_hook_command_quotes_paths_with_spaces(self, mc_dir, tmp_path):
        weird = tmp_path / "a dir" / "nm-kirocrew-hook"
        weird.parent.mkdir()
        wiring.install_hooks(weird, tmp_path / "data")
        doc = json.loads((mc_dir / "hooks.json").read_text())
        assert "'" in doc["hooks"][0]["command"]

    def test_mcp_entry_is_registered_and_never_marked_poolable(self, mc_dir, tmp_path):
        """A pooled backend is shared across sessions; a per-session scope
        resolver must never be pooled or one workspace reaches another."""
        wiring.install_mcp(tmp_path / "shim", tmp_path / "data")
        doc = json.loads((mc_dir / "mcp.json").read_text())
        entry = doc["mcpServers"]["neptune-memory"]
        assert entry["args"] == [str(tmp_path / "shim")]
        assert "poolable" not in entry

    def test_mcp_removal_preserves_other_servers(self, mc_dir, tmp_path):
        (mc_dir / "mcp.json").write_text(
            json.dumps({"mcpServers": {"other": {"command": "x"}}}), encoding="utf-8"
        )
        # Real basename: removal is ownership-checked on the shim's filename, so
        # a stand-in called anything else is correctly left alone.
        wiring.install_mcp(tmp_path / "nm-kirocrew-mcp-shim", tmp_path / "data")
        assert wiring.remove_mcp()
        doc = json.loads((mc_dir / "mcp.json").read_text())
        assert list(doc["mcpServers"]) == ["other"]

    def test_bare_top_level_mcp_map_is_normalized_without_loss(self, mc_dir, tmp_path):
        (mc_dir / "mcp.json").write_text(json.dumps({"legacy": {"command": "x"}}), encoding="utf-8")
        wiring.install_mcp(tmp_path / "shim", tmp_path / "data")
        doc = json.loads((mc_dir / "mcp.json").read_text())
        assert set(doc["mcpServers"]) == {"legacy", "neptune-memory"}


# ============================================================================
# Hook entrypoint — subprocess-level
# ============================================================================


HOOK = APP_ROOT / "bin" / "nm-kirocrew-hook"

#: Variables the hook subprocess needs, pinned into the tmp tree by conftest's
#: autouse fixture. Re-read here because a subprocess is isolated by the env it
#: is *spawned with*, not by ours.
_ISOLATED_ENV_KEYS = (
    "HOME",
    "KIROCREW_HOME",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_RUNTIME_DIR",
    "AWS_CONFIG_FILE",
    "AWS_SHARED_CREDENTIALS_FILE",
)


def _hook_env(data_dir: Path, **overrides: str) -> dict:
    """Build the env for a hook subprocess — never copy the ambient one.

    ``{**os.environ}`` here wrote a pytest tmpdir into 17 real files in
    ``~/.kiro/agents``: the hook's per-turn ``repair_agent_mcp`` resolves the
    agents directory from ``HOME``, so an inherited ``HOME`` aims it at the live
    instance. Everything the subprocess gets is therefore listed, and the one
    variable that decides is asserted before the spawn.

    @param data_dir App data dir to hand the subprocess
    @param overrides Extra variables, applied last
    @returns A complete env with every user-rooted path inside ``tmp_path``
    """
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        # The injected block carries a "·"; an ascii stdout would raise on it.
        "LANG": os.environ.get("LANG") or "C.UTF-8",
        "NM_KIROCREW_DATA_DIR": str(data_dir),
        "AWS_EC2_METADATA_DISABLED": "true",
    }
    for key in _ISOLATED_ENV_KEYS:
        value = os.environ.get(key)
        if value:
            env[key] = value
    home = env.get("HOME", "")
    assert home and os.path.realpath(home) != str(conftest.REAL_HOME), (
        f"refusing to spawn a hook with HOME={home!r} — it must be inside tmp_path, "
        "or the hook's repair pass rewrites the live ~/.kiro/agents."
    )
    env.update(overrides)
    return env


def _fire(payload: dict, data_dir: Path, extra_env: dict | None = None):
    return subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps(payload).encode(),
        capture_output=True,
        env=_hook_env(data_dir, **(extra_env or {})),
        timeout=60,
        check=False,
    )


class TestHookEntrypoint:
    def test_prompt_event_spools_and_exits_zero(self, data_dir):
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "sessions": {"slot:a/1": "scope/S-0000aa11"}})
        r = _fire(
            {
                "hook_event_name": "UserPromptSubmit",
                "prompt": "hi",
                "parent_session_key": "slot:a/1",
                "cwd": "/tmp",
            },
            data_dir,
        )
        assert r.returncode == 0
        assert nmcore.take_prompt("slot:a/1")["prompt"] == "hi"

    def test_unbound_prompt_injects_nothing(self, data_dir):
        r = _fire(
            {"hook_event_name": "UserPromptSubmit", "prompt": "hi", "parent_session_key": "s"},
            data_dir,
        )
        assert r.returncode == 0
        assert r.stdout == b""

    def test_an_unbound_turn_is_silent_end_to_end(self, data_dir):
        """Unbound is the default state, not an event: no spool, no capture,
        no log line on either half."""
        key = "slot:quiet/1"
        for payload in (
            {"hook_event_name": "UserPromptSubmit", "prompt": "hi", "parent_session_key": key},
            {"hook_event_name": "Stop", "assistant_text": "reply", "parent_session_key": key},
        ):
            r = _fire(payload, data_dir)
            assert r.returncode == 0
            assert r.stdout == b""
        assert nmcore.take_prompt(key) == {}
        log_path = data_dir / "nm-kirocrew.log"
        assert not log_path.exists() or key not in log_path.read_text()

    def test_malformed_stdin_never_fails_the_turn(self, data_dir):
        """Exit non-zero would surface a warning to the user; exit 2 on a
        PreToolUse hook blocks the tool. A memory hook must never do either."""
        r = subprocess.run(
            [sys.executable, str(HOOK)],
            input=b"{not json at all",
            capture_output=True,
            env=_hook_env(data_dir),
            timeout=60,
            check=False,
        )
        assert r.returncode == 0

    def test_empty_stdin_never_fails_the_turn(self, data_dir):
        r = subprocess.run(
            [sys.executable, str(HOOK)],
            input=b"",
            capture_output=True,
            env=_hook_env(data_dir),
            timeout=60,
            check=False,
        )
        assert r.returncode == 0

    def test_tool_event_without_a_session_is_a_silent_no_op(self, data_dir):
        r = _fire({"hook_event_name": "PreToolUse", "tool_name": "fs_read"}, data_dir)
        assert r.returncode == 0
        assert r.stdout == b""

    def test_kiro_native_lowercase_event_names_are_accepted(self, data_dir):
        """The same script must work when registered via ``agent.kiro_hooks``."""
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "sessions": {"slot:k/1": "scope/S-0000aa11"}})
        r = _fire(
            {"hook_event_name": "userPromptSubmit", "prompt": "hi", "parent_session_key": "slot:k/1"},
            data_dir,
        )
        assert r.returncode == 0
        assert nmcore.take_prompt("slot:k/1")["prompt"] == "hi"

    def test_session_key_falls_back_to_the_env_var(self, data_dir):
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "sessions": {"slot:env/7": "scope/S-0000aa11"}})
        r = _fire(
            {"hook_event_name": "UserPromptSubmit", "prompt": "hi"},
            data_dir,
            {"KIROCREW_SESSION_KEY": "slot:env/7"},
        )
        assert r.returncode == 0
        assert nmcore.take_prompt("slot:env/7")["prompt"] == "hi"

    def test_stop_without_a_spooled_prompt_does_not_fail(self, data_dir):
        """Force-stop, restart, or a Stop with no matching prompt."""
        r = _fire(
            {"hook_event_name": "Stop", "assistant_text": "orphan", "parent_session_key": "slot:z/9"},
            data_dir,
        )
        assert r.returncode == 0


class TestHookWriteBehind:
    """The two halves of a turn, end to end through the real script.

    The point of the split is that the half inside the user's wait spawns
    nothing. That is a property of the whole hook, not of ``read_context``, so
    it is asserted here — by counting the CLI's own invocations.
    """

    @pytest.fixture()
    def fakes(self, tmp_path, data_dir):
        """Fake context and capture CLIs that record every invocation."""
        marker = Path(os.path.realpath(tmp_path)) / "ctx-calls"
        ctx = Path(os.path.realpath(tmp_path)) / "fake-context"
        ctx.write_text(f'#!/bin/sh\ncat >/dev/null\necho x >> "{marker}"\necho "CTX-BLOCK"\n')
        ctx.chmod(0o755)
        cap = Path(os.path.realpath(tmp_path)) / "fake-capture"
        cap.write_text("#!/bin/sh\ncat >/dev/null\nexit 0\n")
        cap.chmod(0o755)
        nmcore.save_bindings(
            {**nmcore.DEFAULT_BINDINGS, "sessions": {"chat-9-1": "scope/S-0000aa11"}}
        )
        return {
            "marker": marker,
            "env": {
                "NM_NEPTUNE_MEMORY_CONTEXT": str(ctx),
                "NM_NEPTUNE_MEMORY_CAPTURE": str(cap),
            },
        }

    def _calls(self, marker: Path) -> int:
        return len(marker.read_text().splitlines()) if marker.exists() else 0

    def test_the_prompt_path_spawns_nothing_once_the_cache_is_warm(self, data_dir, fakes):
        first = _fire(
            {
                "hook_event_name": "UserPromptSubmit",
                "prompt": "hi",
                "parent_session_key": "dashboard:chat-9-1",
            },
            data_dir,
            fakes["env"],
        )
        assert first.returncode == 0
        assert b"CTX-BLOCK" in first.stdout
        assert self._calls(fakes["marker"]) == 1, "the cold turn pays one fetch"

        second = _fire(
            {
                "hook_event_name": "UserPromptSubmit",
                "prompt": "again",
                "parent_session_key": "dashboard:chat-9-1",
            },
            data_dir,
            fakes["env"],
        )
        assert second.returncode == 0
        assert b"CTX-BLOCK" in second.stdout, "the block still reaches the prompt"
        assert self._calls(fakes["marker"]) == 1, "the warm turn must spawn nothing"

    def test_stop_refreshes_the_block_off_the_critical_path(self, data_dir, fakes):
        _fire(
            {
                "hook_event_name": "UserPromptSubmit",
                "prompt": "hi",
                "parent_session_key": "dashboard:chat-9-1",
            },
            data_dir,
            fakes["env"],
        )
        before = self._calls(fakes["marker"])
        # The window was consumed by the prompt-path fetch; a refresh is due only
        # after it elapses, which is the behaviour being pinned.
        path = nmcore._context_cache_path("scope/S-0000aa11", nmcore.load_config())
        rec = json.loads(path.read_text())
        rec["attempt_ts"] = time.time() - 3600
        path.write_text(json.dumps(rec))

        r = _fire(
            {
                "hook_event_name": "Stop",
                "assistant_text": "answer",
                "parent_session_key": "dashboard:chat-9-1",
            },
            data_dir,
            fakes["env"],
        )
        assert r.returncode == 0
        assert r.stdout == b"", "Stop prints nothing"
        assert self._calls(fakes["marker"]) == before + 1, "Stop owns the fetch now"

    def test_every_prompt_line_records_where_the_block_came_from(self, data_dir, fakes):
        for _ in range(2):
            _fire(
                {
                    "hook_event_name": "UserPromptSubmit",
                    "prompt": "hi",
                    "parent_session_key": "dashboard:chat-9-1",
                },
                data_dir,
                fakes["env"],
            )
        lines = [
            ln for ln in (data_dir / "nm-kirocrew.log").read_text().splitlines()
            if "prompt:" in ln
        ]
        assert len(lines) == 2
        assert "ctx=fetch" in lines[0]
        assert "ctx=cache age=" in lines[1]

    def test_an_unbound_turn_spawns_and_logs_nothing(self, data_dir, fakes):
        _fire(
            {"hook_event_name": "UserPromptSubmit", "prompt": "hi", "parent_session_key": "nope"},
            data_dir,
            fakes["env"],
        )
        log_path = data_dir / "nm-kirocrew.log"
        assert not log_path.exists() or "session=nope" not in log_path.read_text()
        assert self._calls(fakes["marker"]) == 0


# ============================================================================
# Folder bindings and the four-level precedence
# ============================================================================





# ============================================================================
# Instance isolation — which KiroCrew config dir do we write to?
# ============================================================================


class TestKiroCrewConfigDirResolution:
    """Regression: an earlier version keyed on a KIROCREW_CONFIG_DIR variable
    KiroCrew does not define, so a second gateway started with KIROCREW_HOME
    fell through to ~/.kiro/crew and wrote its hooks + MCP registration into the
    PRODUCTION instance's config.
    """

    def test_derived_from_our_own_data_dir(self, tmp_path, monkeypatch):
        cfg = tmp_path / ".kirocrew-dev"
        data = cfg / "apps" / "neptune-memory" / "data"
        data.mkdir(parents=True)
        monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(data))
        # Even with KIROCREW_HOME pointing elsewhere, the data dir wins: it is
        # what the gateway that loaded us actually handed over.
        monkeypatch.setenv("KIROCREW_HOME", str(tmp_path / "somewhere-else"))
        assert nmcore.kirocrew_config_dir() == cfg

    def test_falls_back_to_kirocrew_home(self, tmp_path, monkeypatch):
        monkeypatch.delenv("NM_KIROCREW_DATA_DIR", raising=False)
        monkeypatch.setenv("KIROCREW_HOME", str(tmp_path / "home"))
        assert nmcore.kirocrew_config_dir() == tmp_path / "home"

    def test_never_reads_the_invented_variable(self, tmp_path, monkeypatch):
        """KIROCREW_CONFIG_DIR is not a KiroCrew variable — honouring it was
        the bug, so it must have no effect."""
        monkeypatch.delenv("NM_KIROCREW_DATA_DIR", raising=False)
        monkeypatch.delenv("KIROCREW_HOME", raising=False)
        monkeypatch.setenv("KIROCREW_CONFIG_DIR", str(tmp_path / "invented"))
        assert nmcore.kirocrew_config_dir() != tmp_path / "invented"

    def test_unrecognized_data_dir_shape_is_not_trusted(self, tmp_path, monkeypatch):
        """Only the shape we write is trusted; anything else falls through."""
        monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(tmp_path / "random" / "place"))
        monkeypatch.setenv("KIROCREW_HOME", str(tmp_path / "home"))
        assert nmcore.kirocrew_config_dir() == tmp_path / "home"

    def test_wiring_shares_the_one_resolver(self, tmp_path, monkeypatch):
        """Two resolvers drifted apart once; assert there is now only one."""
        from nmcore import wiring as w

        cfg = tmp_path / "inst"
        data = cfg / "apps" / "neptune-memory" / "data"
        data.mkdir(parents=True)
        monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(data))
        assert w.kirocrew_config_dir() == nmcore.kirocrew_config_dir() == cfg


# ============================================================================
# Session identity and cwd resolution — the two bugs that made folder
# bindings write successfully and then never resolve
# ============================================================================






# ============================================================================
# Two-level binding: chat → KiroCrew folder → nothing
# ============================================================================


class TestSessionKeyTolerance:
    """The dashboard says ``chat-2-9``; KiroCrew's session_map says
    ``dashboard:chat-2-9``. Exact-match lookups fail depending on who asks.
    """

    def test_matches_across_the_prefix_difference_both_ways(self, data_dir):
        assert nmcore._match_key("chat-2-9", ["dashboard:chat-2-9"]) == "dashboard:chat-2-9"
        assert nmcore._match_key("dashboard:chat-2-9", ["chat-2-9"]) == "chat-2-9"

    def test_exact_match_is_preferred_over_a_tail_match(self, data_dir):
        assert nmcore._match_key("chat-2-9", ["dashboard:chat-2-9", "chat-2-9"]) == "chat-2-9"

    def test_no_match_returns_empty(self, data_dir):
        assert nmcore._match_key("chat-2-9", ["dashboard:chat-3-1"]) == ""
        assert nmcore._match_key("", ["chat-2-9"]) == ""

    def test_a_binding_written_bare_resolves_when_asked_prefixed(self, data_dir):
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "sessions": {"chat-2-9": "scope/S-0000aa11"}})
        assert nmcore.resolve_scope("dashboard:chat-2-9") == "scope/S-0000aa11"


class TestFolderIsNotADirectory:
    """A KiroCrew folder is a dashboard grouping with its own id.

    Keying the folder level on a working directory was wrong: every chat in an
    instance can share one directory (``project_dir`` is routinely empty), so two
    folders were indistinguishable and necessarily got the same scope.
    """

    def test_two_folders_sharing_a_directory_hold_different_scopes(self, data_dir):
        nmcore.remember_session_context("chat-a", "folder-1", "Backend")
        nmcore.remember_session_context("chat-b", "folder-2", "Frontend")
        nmcore.save_bindings({
            **nmcore.DEFAULT_BINDINGS,
            "folders": {"folder-1": "scope/S-0000aa11", "folder-2": "scope/S-0000bb22"},
        })
        assert nmcore.resolve_scope("chat-a") == "scope/S-0000aa11"
        assert nmcore.resolve_scope("chat-b") == "scope/S-0000bb22"

    def test_the_folder_name_is_reported_but_never_matched_on(self, data_dir):
        """Two folders may share a name; only the id decides."""
        nmcore.remember_session_context("chat-a", "folder-1", "Same Name")
        nmcore.remember_session_context("chat-b", "folder-2", "Same Name")
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "folders": {"folder-1": "scope/S-0000aa11"}})
        assert nmcore.resolve_scope("chat-a") == "scope/S-0000aa11"
        assert nmcore.resolve_scope("chat-b") == ""
        assert nmcore.explain_scope("chat-a")["detail"] == "Same Name"

    def test_a_chat_in_no_folder_inherits_nothing(self, data_dir):
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "folders": {"folder-1": "scope/S-0000aa11"}})
        assert nmcore.resolve_scope("chat-loose") == ""
        assert nmcore.explain_scope("chat-loose")["source"] == "unbound"

    def test_folder_is_recorded_without_a_name(self, data_dir):
        assert nmcore.remember_session_context("chat-a", "folder-1")
        assert nmcore.session_folder("chat-a") == {"folder_id": "folder-1", "folder_name": ""}

    def test_an_empty_folder_id_records_nothing(self, data_dir):
        assert not nmcore.remember_session_context("chat-a", "")
        assert nmcore.session_folder("chat-a")["folder_id"] == ""

    def test_the_record_is_bounded(self, data_dir):
        for i in range(600):
            nmcore.remember_session_context(f"chat-{i}", f"folder-{i}")
        m = nmcore.read_json(data_dir / "session-folder.json", {})
        assert len(m) <= 512
        assert m["chat-599"]["folder_id"] == "folder-599"

    def test_moving_a_chat_between_folders_switches_its_scope(self, data_dir):
        nmcore.save_bindings({
            **nmcore.DEFAULT_BINDINGS,
            "folders": {"folder-1": "scope/S-0000aa11", "folder-2": "scope/S-0000bb22"},
        })
        nmcore.remember_session_context("chat-a", "folder-1")
        assert nmcore.resolve_scope("chat-a") == "scope/S-0000aa11"
        nmcore.remember_session_context("chat-a", "folder-2")
        assert nmcore.resolve_scope("chat-a") == "scope/S-0000bb22"

    def test_directory_keyed_folder_bindings_are_dropped_not_migrated(self, data_dir):
        """The old model keyed folders by directory, which named no folder.

        There is no correct folder to migrate such a key to, and keeping it would
        show a binding in the UI that no chat can ever match.
        """
        nmcore.write_json(
            data_dir / "bindings.json",
            {
                "version": 3,
                "folders": {
                    "/local/home/me/.kirocrew/workspace": "scope/S-stale000",
                    "~/other": "scope/S-stale111",
                    "97fff46e2c09": "scope/S-good000",
                },
                "sessions": {},
            },
        )
        assert nmcore.load_bindings()["folders"] == {"97fff46e2c09": "scope/S-good000"}

    def test_the_drop_survives_a_save(self, data_dir):
        nmcore.write_json(
            data_dir / "bindings.json",
            {"folders": {"/a/b": "scope/S-stale000", "f1": "scope/S-good000"}, "sessions": {}},
        )
        b = nmcore.load_bindings()
        assert nmcore.save_bindings(b)
        raw = nmcore.read_json(data_dir / "bindings.json", {})
        assert raw["folders"] == {"f1": "scope/S-good000"}

class TestPrecedence:
    """chat → folder → nothing, with an explicit opt-out at either level."""

    def test_chat_beats_folder(self, data_dir):
        nmcore.remember_session_context("chat-a", "folder-1")
        nmcore.save_bindings({
            **nmcore.DEFAULT_BINDINGS,
            "sessions": {"chat-a": "scope/S-session0"},
            "folders": {"folder-1": "scope/S-folder00"},
        })
        assert nmcore.resolve_scope("chat-a") == "scope/S-session0"
        assert nmcore.explain_scope("chat-a")["source"] == "session"

    def test_folder_applies_when_the_chat_has_no_binding(self, data_dir):
        nmcore.remember_session_context("chat-a", "folder-1", "Backend")
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "folders": {"folder-1": "scope/S-folder00"}})
        why = nmcore.explain_scope("chat-a")
        assert (why["scope_id"], why["source"], why["detail"]) == (
            "scope/S-folder00", "folder", "Backend",
        )

    def test_nothing_bound_means_no_scope_at_all(self, data_dir):
        nmcore.remember_session_context("chat-a", "folder-1")
        assert nmcore.resolve_scope("chat-a") == ""
        assert nmcore.explain_scope("chat-a")["source"] == "unbound"

    def test_no_default_scope_exists_even_if_one_is_on_disk(self, data_dir):
        nmcore.write_json(
            data_dir / "bindings.json",
            {"version": 2, "default_scope": "scope/S-legacy00", "workspaces": {"w": "scope/S-ws00000"}},
        )
        assert nmcore.resolve_scope("chat-a") == ""
        b = nmcore.load_bindings()
        assert "default_scope" not in b and "workspaces" not in b


class TestExplicitOptOut:
    """Off is a decision, not the absence of one.

    Deleting a chat's binding lets its folder apply again, so "switch memory off
    here" has to be recorded — otherwise the control would appear to do nothing
    for exactly the chats that inherited a scope.
    """

    def test_unbinding_a_chat_defeats_its_folder(self, data_dir):
        nmcore.remember_session_context("chat-a", "folder-1", "Backend")
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "folders": {"folder-1": "scope/S-folder00"}})
        assert nmcore.unbind_session("chat-a")["ok"]
        assert nmcore.resolve_scope("chat-a") == ""
        assert nmcore.explain_scope("chat-a")["source"] == "session-none"

    def test_unbinding_one_chat_leaves_its_siblings_alone(self, data_dir):
        for k in ("chat-a", "chat-b"):
            nmcore.remember_session_context(k, "folder-1")
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "folders": {"folder-1": "scope/S-folder00"}})
        nmcore.unbind_session("chat-a")
        assert nmcore.resolve_scope("chat-b") == "scope/S-folder00"

    def test_follow_folder_undoes_an_opt_out(self, data_dir):
        nmcore.remember_session_context("chat-a", "folder-1")
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "folders": {"folder-1": "scope/S-folder00"}})
        nmcore.unbind_session("chat-a")
        assert nmcore.clear_session_binding("chat-a")["ok"]
        assert nmcore.resolve_scope("chat-a") == "scope/S-folder00"

    def test_follow_folder_also_drops_a_per_chat_scope(self, data_dir):
        nmcore.remember_session_context("chat-a", "folder-1")
        nmcore.save_bindings({
            **nmcore.DEFAULT_BINDINGS,
            "sessions": {"chat-a": "scope/S-session0"},
            "folders": {"folder-1": "scope/S-folder00"},
        })
        nmcore.clear_session_binding("chat-a")
        assert nmcore.resolve_scope("chat-a") == "scope/S-folder00"

    def test_a_folder_can_be_switched_off_wholesale(self, data_dir):
        for k in ("chat-a", "chat-b"):
            nmcore.remember_session_context(k, "folder-1", "Backend")
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "folders": {"folder-1": nmcore.NO_SCOPE}})
        assert nmcore.resolve_scope("chat-a") == ""
        assert nmcore.explain_scope("chat-b")["source"] == "folder-none"

    def test_one_chat_can_opt_back_in_against_an_off_folder(self, data_dir):
        nmcore.remember_session_context("chat-a", "folder-1")
        nmcore.save_bindings({
            **nmcore.DEFAULT_BINDINGS,
            "sessions": {"chat-a": "scope/S-0000aa11"},
            "folders": {"folder-1": nmcore.NO_SCOPE},
        })
        assert nmcore.resolve_scope("chat-a") == "scope/S-0000aa11"

    def test_unbind_requires_a_session(self, data_dir):
        assert not nmcore.unbind_session("")["ok"]
        assert not nmcore.clear_session_binding("")["ok"]


class TestCaptureExclusion:
    """An explicit "none" binding stops the conversation LEAVING, not just its
    filing.

    Before this gate, unbind_session promised "opt one chat out of memory
    entirely" while the Stop hook still shipped the turn to the capture CLI
    unscoped — the opt-out stopped the filing and not the leaving. The KiRoom
    plugin fixed the same class of gap with exclusion lists;
    here the control surface already existed, so the fix is capture honoring
    it. A never-bound chat still captures (unscoped) on purpose — only the
    explicit opt-out excludes.
    """

    def test_a_chat_bound_to_none_is_excluded(self, data_dir):
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS,
                              "sessions": {"chat-a": nmcore.NO_SCOPE}})
        assert nmcore.capture_excluded("chat-a")

    def test_a_chat_in_an_off_folder_is_excluded(self, data_dir):
        nmcore.remember_session_context("chat-a", "folder-1", "Personal")
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS,
                              "folders": {"folder-1": nmcore.NO_SCOPE}})
        assert nmcore.capture_excluded("chat-a")

    def test_a_chat_opted_back_in_against_an_off_folder_captures(self, data_dir):
        nmcore.remember_session_context("chat-a", "folder-1")
        nmcore.save_bindings({
            **nmcore.DEFAULT_BINDINGS,
            "sessions": {"chat-a": "scope/S-0000aa11"},
            "folders": {"folder-1": nmcore.NO_SCOPE},
        })
        assert not nmcore.capture_excluded("chat-a")

    def test_a_never_bound_chat_is_not_excluded(self, data_dir):
        """Unscoped capture of unbound chats is deliberate (promptless
        capture); only the explicit opt-out may stop it."""
        assert not nmcore.capture_excluded("chat-never-seen")
        assert not nmcore.capture_excluded("")

    def test_a_bound_chat_is_not_excluded(self, data_dir):
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS,
                              "sessions": {"chat-a": "scope/S-0000aa11"}})
        assert not nmcore.capture_excluded("chat-a")

    def test_the_stop_hook_skips_capture_for_an_excluded_chat(self, data_dir):
        """Hook-level, subprocess, checked at Stop time: the opt-out is made
        AFTER the prompt spooled, and the same turn is already not captured —
        no stale window. Proven by the log line, which is the only signal that
        distinguishes "skipped because excluded" from "tried and failed"."""
        key = "slot:excl/1"
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "sessions": {key: "scope/S-0000aa11"}})
        r = _fire({"hook_event_name": "UserPromptSubmit", "prompt": "private",
                   "parent_session_key": key}, data_dir)
        assert r.returncode == 0
        assert nmcore.unbind_session(key)["ok"]
        r = _fire({"hook_event_name": "Stop", "assistant_text": "reply",
                   "parent_session_key": key}, data_dir)
        assert r.returncode == 0
        log_text = (data_dir / "nm-kirocrew.log").read_text()
        assert "captured=no (excluded by explicit none binding)" in log_text

    def test_the_stop_hook_still_tries_to_capture_a_bound_chat(self, data_dir):
        """The complement, same harness: a bound chat with no exclusion runs the
        normal capture path (it fails here only because the CLI is not on the
        isolated PATH — the point is that the exclusion gate did not fire)."""
        key = "slot:unb/1"
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "sessions": {key: "scope/S-0000aa11"}})
        r = _fire({"hook_event_name": "UserPromptSubmit", "prompt": "hello",
                   "parent_session_key": key}, data_dir)
        assert r.returncode == 0
        r = _fire({"hook_event_name": "Stop", "assistant_text": "reply",
                   "parent_session_key": key}, data_dir)
        assert r.returncode == 0
        log_text = (data_dir / "nm-kirocrew.log").read_text()
        assert "excluded by explicit none binding" not in log_text
        assert "captured=" in log_text


class TestPrivateMode:
    """Private is the one-way valve: reads flow in, this chat's words do not
    flow out.

    Distinct from the explicit "none" binding, which stops both directions.
    A private chat KEEPS its scope — context is injected (with a capture-off
    notice, so the agent never falsely claims the exchange is saved), graph
    tools work — and only capture stops. This is the KiRoom CR's
    "capture-only by design" semantics on KiroCrew's surfaces.
    """

    def test_a_private_chat_is_capture_excluded_but_keeps_its_scope(self, data_dir):
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS,
                              "sessions": {"chat-a": "scope/S-0000aa11"}})
        assert nmcore.set_private("chat-a", True)["ok"]
        assert nmcore.is_private("chat-a")
        assert nmcore.capture_excluded("chat-a")
        assert nmcore.resolve_scope("chat-a") == "scope/S-0000aa11"

    def test_toggling_private_off_records_again(self, data_dir):
        nmcore.set_private("chat-a", True)
        nmcore.set_private("chat-a", False)
        assert not nmcore.is_private("chat-a")
        assert not nmcore.capture_excluded("chat-a")

    def test_folder_privacy_reaches_its_chats(self, data_dir):
        nmcore.remember_session_context("chat-a", "folder-1", "Personal")
        b = nmcore.load_bindings()
        b["private"]["folders"]["folder-1"] = True
        nmcore.save_bindings(b)
        assert nmcore.is_private("chat-a")

    def test_one_chat_can_record_against_a_private_folder(self, data_dir):
        """set_private(False) under a private folder writes an explicit False
        — deleting the entry would let the folder apply again and the toggle
        would appear to do nothing (the NO_SCOPE-vs-deletion shape)."""
        nmcore.remember_session_context("chat-a", "folder-1")
        b = nmcore.load_bindings()
        b["private"]["folders"]["folder-1"] = True
        nmcore.save_bindings(b)
        nmcore.set_private("chat-a", False)
        assert not nmcore.is_private("chat-a")
        assert nmcore.load_bindings()["private"]["sessions"]["chat-a"] is False

    def test_apply_to_folder_carries_privacy(self, data_dir):
        nmcore.remember_session_context("chat-a", "folder-1", "Backend")
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS,
                              "sessions": {"chat-a": "scope/S-0000aa11"}})
        nmcore.set_private("chat-a", True)
        out = nmcore.apply_scope_to_folder("chat-a")
        assert out["ok"]
        b = nmcore.load_bindings()
        assert b["private"]["folders"].get("folder-1") is True
        # The per-chat entry was cleared like a per-chat scope; the chat is
        # still private, via the folder it just applied to.
        assert "chat-a" not in b["private"]["sessions"]
        assert nmcore.is_private("chat-a")

    def test_apply_to_folder_carries_non_privacy_too(self, data_dir):
        """Applying from a recording chat turns folder privacy OFF — the
        button means "do what this chat does", in both directions."""
        nmcore.remember_session_context("chat-a", "folder-1")
        b = {**nmcore.DEFAULT_BINDINGS, "sessions": {"chat-a": "scope/S-0000aa11"}}
        nmcore.save_bindings(b)
        b = nmcore.load_bindings()
        b["private"]["folders"]["folder-1"] = True
        b["sessions"] = {"chat-a": "scope/S-0000aa11"}
        nmcore.save_bindings(b)
        nmcore.set_private("chat-a", False)
        out = nmcore.apply_scope_to_folder("chat-a")
        assert out["ok"]
        assert "folder-1" not in nmcore.load_bindings()["private"]["folders"]

    def test_never_private_is_the_default(self, data_dir):
        assert not nmcore.is_private("chat-never-seen")
        assert not nmcore.is_private("")

    def test_the_stop_hook_skips_capture_for_a_private_chat(self, data_dir):
        """Hook-level: a bound, private chat still gets context injected on
        the prompt (with the capture-off notice) and captures nothing at
        Stop. Both halves of the one-way valve, one subprocess harness."""
        key = "slot:priv/1"
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS,
                              "sessions": {key: "scope/S-0000aa11"}})
        nmcore.set_private(key, True)
        r = _fire({"hook_event_name": "UserPromptSubmit", "prompt": "secret",
                   "parent_session_key": key}, data_dir)
        assert r.returncode == 0
        out = r.stdout.decode()
        assert "scope/S-0000aa11" in out          # context still flows IN
        assert "PRIVATE" in out and "capture is off" in out
        r = _fire({"hook_event_name": "Stop", "assistant_text": "reply",
                   "parent_session_key": key}, data_dir)
        assert r.returncode == 0
        log_text = (data_dir / "nm-kirocrew.log").read_text()
        assert "captured=no (excluded by private mode)" in log_text

    def test_a_mid_turn_opt_in_does_not_recapture_the_in_flight_turn(self, data_dir):
        """The asymmetry is deliberate and this pins it: opt-OUT latches
        immediately (the exclusion tests above), opt-IN does not. A prompt
        submitted while the injected notice said "not recorded" must stay
        unrecorded even when the user flips private off before Stop —
        otherwise the notice becomes retroactively false, in the exact
        direction this feature exists to protect."""
        key = "slot:optin/1"
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS,
                              "sessions": {key: "scope/S-0000aa11"}})
        nmcore.set_private(key, True)
        r = _fire({"hook_event_name": "UserPromptSubmit", "prompt": "was private",
                   "parent_session_key": key}, data_dir)
        assert r.returncode == 0
        nmcore.set_private(key, False)            # opt back in, mid-turn
        assert not nmcore.capture_excluded(key)   # Stop-time check would pass
        r = _fire({"hook_event_name": "Stop", "assistant_text": "reply",
                   "parent_session_key": key}, data_dir)
        assert r.returncode == 0
        log_text = (data_dir / "nm-kirocrew.log").read_text()
        assert "captured=no (excluded by exclusion at prompt time" in log_text

    def test_private_map_survives_unrelated_binding_writes(self, data_dir):
        """AC2's stated regression: save_bindings once dropped unknown keys,
        and nothing pinned survival. A bind/unbind of an UNRELATED chat must
        round-trip the private map to disk intact."""
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS,
                              "sessions": {"chat-p": "scope/S-0000aa11"}})
        nmcore.set_private("chat-p", True)
        b = nmcore.load_bindings()
        b["sessions"]["chat-other"] = "scope/S-0000bb22"
        assert nmcore.save_bindings(b)
        assert nmcore.unbind_session("chat-other")["ok"]
        on_disk = nmcore.load_bindings()
        assert on_disk["private"]["sessions"].get("chat-p") is True
        assert nmcore.is_private("chat-p")

    def test_load_bindings_never_aliases_the_default(self, data_dir):
        """A fresh install (no bindings file) must hand back dicts that are
        NOT DEFAULT_BINDINGS' own — an in-place mutation of an aliased level
        pollutes the module constant for the process lifetime, resurrecting
        phantom bindings including explicit "none" exclusions."""
        b = nmcore.load_bindings()
        for key in ("sessions", "folders"):
            assert b[key] is not nmcore.DEFAULT_BINDINGS[key], key
            b[key]["phantom"] = "scope/S-0000ee99"
        assert "phantom" not in nmcore.DEFAULT_BINDINGS["sessions"]
        assert "phantom" not in nmcore.DEFAULT_BINDINGS["folders"]
        assert b["private"] is not nmcore.DEFAULT_BINDINGS["private"]


class TestPrivateModeRoutes:
    """The HTTP surface of private mode, driven handler-direct like
    ``test_mcp_servers`` drives its handlers. New lines, new coverage — the
    route validation and the two read surfaces the chip renders from."""

    @staticmethod
    def _routes():
        """Import backend.routes, stubbing aiohttp exactly as test_mcp_servers
        does — the real module ships only in the gateway's venv, and these
        handlers touch three names from it."""
        import importlib
        import types
        try:  # pragma: no cover — depends on the interpreter running the suite
            import aiohttp.web  # noqa: F401
        except ImportError:  # pragma: no cover
            stub = types.ModuleType("aiohttp.web")

            class _StubResponse:
                def __init__(self, *, text: str = "", status: int = 200) -> None:
                    self.text = text
                    self.status = status
                    self.content_type = "application/json"

            stub.Response = _StubResponse
            stub.Request = object
            stub.json_response = lambda payload, status=200: _StubResponse(
                text=json.dumps(payload), status=status)
            pkg = types.ModuleType("aiohttp")
            pkg.web = stub
            sys.modules["aiohttp"] = pkg
            sys.modules["aiohttp.web"] = stub
        return importlib.import_module("backend.routes")

    @classmethod
    def _call(cls, handler, body=None, query=None):
        import asyncio

        class _Req:
            def __init__(self, b, q):
                self._b, self.query = b, dict(q or {})

            async def json(self):
                if self._b is None:
                    raise ValueError("no body")
                return self._b

        class _Ctx:
            name = "neptune-memory"

        resp = asyncio.run(handler(_Req(body, query), _Ctx()))
        return resp.status, json.loads(resp.text)

    def test_post_private_rejects_a_non_bool(self, data_dir):
        routes = self._routes()
        status, body = self._call(routes.post_private,
                                  {"session_key": "chat-a", "private": "yes"})
        assert status == 400
        assert "true or false" in body["error"]

    def test_post_private_rejects_a_missing_session(self, data_dir):
        routes = self._routes()
        status, body = self._call(routes.post_private, {"private": True})
        assert status == 400

    def test_post_private_toggles_and_reports_the_effective_state(self, data_dir):
        routes = self._routes()
        status, body = self._call(routes.post_private,
                                  {"session_key": "chat-a", "private": True})
        assert status == 200 and body["ok"] and body["private"] is True
        assert nmcore.is_private("chat-a")
        status, body = self._call(routes.post_private,
                                  {"session_key": "chat-a", "private": False})
        assert status == 200 and body["private"] is False

    def test_resolve_reports_private_and_folder_private(self, data_dir):
        routes = self._routes()
        nmcore.remember_session_context("chat-a", "folder-1", "Personal")
        b = nmcore.load_bindings()
        b["private"]["folders"]["folder-1"] = True
        nmcore.save_bindings(b)
        nmcore.set_private("chat-a", False)   # chat records against a private folder
        status, body = self._call(routes.get_resolve,
                                  query={"session_key": "chat-a"})
        assert status == 200
        assert body["private"] is False
        assert body["folder_private"] is True

    def test_session_status_tooltips_are_honest(self, data_dir):
        routes = self._routes()
        # Unbound: not captured, and the tooltip must say so.
        status, body = self._call(routes.get_session_status,
                                  query={"session_key": "chat-new"})
        assert status == 200
        assert body["tooltip"] == "Memory scope: none — not captured"
        # Bound + private: the ok state carries the not-recorded disclosure.
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS,
                              "sessions": {"chat-a": "scope/S-0000aa11"}})
        nmcore.set_private("chat-a", True)
        status, body = self._call(routes.get_session_status,
                                  query={"session_key": "chat-a"})
        assert status == 200
        assert body["state"] == "ok"
        assert "private, not recorded" in body["tooltip"]


class TestApplyToFolder:
    """One button carries whatever the chat resolves to — a scope or an opt-out."""

    def _three_chats(self):
        for k in ("chat-a", "chat-b"):
            nmcore.remember_session_context(k, "folder-1", "Backend")
        nmcore.remember_session_context("chat-c", "folder-2", "Frontend")

    def test_promotes_and_switches_every_chat_in_the_folder(self, data_dir):
        self._three_chats()
        nmcore.save_bindings({
            **nmcore.DEFAULT_BINDINGS,
            "sessions": {"chat-a": "scope/S-0000aa11", "chat-b": "scope/S-0000bb22"},
        })
        res = nmcore.apply_scope_to_folder("chat-a")
        assert res["ok"] and res["folder_id"] == "folder-1" and res["switched"] == 2
        assert nmcore.resolve_scope("chat-b") == "scope/S-0000aa11"
        assert nmcore.explain_scope("chat-b")["source"] == "folder"

    def test_the_promoting_chat_follows_the_folder_afterwards(self, data_dir):
        self._three_chats()
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "sessions": {"chat-a": "scope/S-0000aa11"}})
        nmcore.apply_scope_to_folder("chat-a")
        assert "chat-a" not in nmcore.load_bindings()["sessions"]
        assert nmcore.explain_scope("chat-a")["source"] == "folder"

    def test_another_folder_is_untouched(self, data_dir):
        self._three_chats()
        nmcore.save_bindings({
            **nmcore.DEFAULT_BINDINGS,
            "sessions": {"chat-a": "scope/S-0000aa11", "chat-c": "scope/S-0000cc33"},
        })
        res = nmcore.apply_scope_to_folder("chat-a")
        assert res["kept"] == 1
        assert nmcore.resolve_scope("chat-c") == "scope/S-0000cc33"

    def test_applying_an_opt_out_turns_the_whole_folder_off(self, data_dir):
        """Why there is no separate folder-unbind button: the two compose."""
        self._three_chats()
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "folders": {"folder-1": "scope/S-folder00"}})
        nmcore.unbind_session("chat-a")
        res = nmcore.apply_scope_to_folder("chat-a")
        assert res["ok"] and res["unbound"] is True and res["scope_id"] == ""
        assert nmcore.resolve_scope("chat-b") == ""
        assert nmcore.explain_scope("chat-b")["source"] == "folder-none"

    def test_a_chat_bound_after_the_promotion_wins_again(self, data_dir):
        self._three_chats()
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "sessions": {"chat-a": "scope/S-0000aa11"}})
        nmcore.apply_scope_to_folder("chat-a")
        b = nmcore.load_bindings()
        b["sessions"]["chat-b"] = "scope/S-0000bb22"
        nmcore.save_bindings(b)
        assert nmcore.resolve_scope("chat-b") == "scope/S-0000bb22"
        assert nmcore.resolve_scope("chat-a") == "scope/S-0000aa11"

    def test_refuses_when_the_chat_is_in_no_folder(self, data_dir):
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "sessions": {"loose": "scope/S-0000aa11"}})
        res = nmcore.apply_scope_to_folder("loose")
        assert not res["ok"] and "not in a folder" in res["error"]

    def test_refuses_with_nothing_to_apply(self, data_dir):
        self._three_chats()
        res = nmcore.apply_scope_to_folder("chat-a")
        assert not res["ok"] and "choose a scope" in res["error"]

    def test_is_idempotent_by_carrying_the_folder_value(self, data_dir):
        self._three_chats()
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "sessions": {"chat-a": "scope/S-0000aa11"}})
        nmcore.apply_scope_to_folder("chat-a")
        again = nmcore.apply_scope_to_folder("chat-a")
        assert again["ok"] and again["scope_id"] == "scope/S-0000aa11"
        assert nmcore.load_bindings()["folders"] == {"folder-1": "scope/S-0000aa11"}

    def test_refuses_without_a_session(self, data_dir):
        assert not nmcore.apply_scope_to_folder("")["ok"]


class TestHookRegistrationReachesTheLiveStore:
    """Writing hooks.json is not enough to register a hook.

    The gateway builds its script-hook store at startup and keeps hooks in
    memory; after every hook event it writes that in-memory set back over
    hooks.json. An app that only edits the file has its hooks deleted by the
    first turn — and looks installed the whole time, because the file was
    correct when it was written.
    """

    @staticmethod
    def _fake_store(monkeypatch, store):
        mod = types.ModuleType("kiro_crew.hooks")
        mod.get_global_hook_store = lambda: store
        monkeypatch.setitem(sys.modules, "kiro_crew", types.ModuleType("kiro_crew"))
        monkeypatch.setitem(sys.modules, "kiro_crew.hooks", mod)

    class _Store:
        """Public surface of KiroCrew's ScriptHookStore — and nothing else."""

        def __init__(self, hooks=(), fail_create=False, fail_on_nth_create=None):
            self.__hooks = {h.id: h for h in hooks}
            self.fail_create = fail_create
            self.fail_on_nth_create = fail_on_nth_create
            self.creates = 0

        def list_all(self):
            return list(self.__hooks.values())

        def delete(self, hook_id):
            return self.__hooks.pop(hook_id, None) is not None

        def create(self, data):
            self.creates += 1
            if self.fail_create or self.creates == self.fail_on_nth_create:
                raise ValueError("invalid")
            h = types.SimpleNamespace(**data)
            self.__hooks[h.id] = h
            return h

    def test_no_live_store_outside_the_gateway(self, data_dir, tmp_path, monkeypatch):
        """A hook subprocess cannot import kiro_crew; that must not raise."""
        monkeypatch.setenv("KIROCREW_HOME", str(tmp_path))
        assert wiring._live_hook_store() is None

    def test_install_goes_through_the_public_store_api(self, data_dir, tmp_path, monkeypatch):
        monkeypatch.setenv("KIROCREW_HOME", str(tmp_path))
        old = types.SimpleNamespace(id="old", name="NeptuneMemory · episode capture")
        other = types.SimpleNamespace(id="bbb", name="someone else")
        store = self._Store([old, other])
        self._fake_store(monkeypatch, store)

        added = wiring.install_hooks(Path("/opt/nm/bin/nm-kirocrew-hook"), data_dir)

        assert len(added) == 4
        names = sorted(h.name for h in store.list_all())
        # Old generation replaced, other apps' hooks untouched.
        assert "someone else" in names and len(names) == 5
        assert all(h.id != "old" for h in store.list_all())
        assert {h.event for h in store.list_all() if h.id != "bbb"} == {
            "UserPromptSubmit", "Stop", "PreToolUse", "PostToolUse"}
        # The store persists hooks.json itself; we must not race it.
        assert not (tmp_path / "hooks.json").exists()

    def test_install_reports_failure_when_the_store_rejects(self, data_dir, tmp_path, monkeypatch):
        monkeypatch.setenv("KIROCREW_HOME", str(tmp_path))
        self._fake_store(monkeypatch, self._Store(fail_create=True))
        assert wiring.install_hooks(Path("/opt/nm/bin/nm-kirocrew-hook"), data_dir) == []
        # No file write: the live store would overwrite it on its next save.
        assert not (tmp_path / "hooks.json").exists()

    def test_partial_create_failure_rolls_back_and_keeps_old_hooks(
            self, data_dir, tmp_path, monkeypatch):
        """a create failing partway must not leave the store
        with a partial set of our hooks and the previous generation deleted."""
        monkeypatch.setenv("KIROCREW_HOME", str(tmp_path))
        old = [types.SimpleNamespace(id=f"old{i}", name=f"NeptuneMemory · old {i}")
               for i in range(2)]
        other = types.SimpleNamespace(id="bbb", name="someone else")
        store = self._Store([*old, other], fail_on_nth_create=2)
        self._fake_store(monkeypatch, store)

        assert wiring.install_hooks(Path("/opt/nm/bin/nm-kirocrew-hook"), data_dir) == []

        # Exactly the pre-call set: old generation intact, the one new hook
        # created before the failure rolled back, other apps untouched.
        assert sorted(h.id for h in store.list_all()) == ["bbb", "old0", "old1"]

    def test_new_hooks_exist_before_old_ones_are_deleted(self, data_dir, tmp_path, monkeypatch):
        """Create-then-delete: at no point does the store hold none of our hooks."""
        monkeypatch.setenv("KIROCREW_HOME", str(tmp_path))
        old = types.SimpleNamespace(id="old", name="NeptuneMemory · episode capture")
        store = self._Store([old])
        ours_seen = []
        real_delete = store.delete

        def delete(hook_id):
            ours_seen.append(sum(1 for h in store.list_all() if wiring._is_ours(h.name)))
            return real_delete(hook_id)

        store.delete = delete
        self._fake_store(monkeypatch, store)

        assert len(wiring.install_hooks(Path("/opt/nm/bin/nm-kirocrew-hook"), data_dir)) == 4
        assert ours_seen == [5]  # 4 new + 1 old when the old one is deleted
        assert all(h.id != "old" for h in store.list_all())

    def test_concurrent_installs_leave_exactly_one_generation(
            self, data_dir, tmp_path, monkeypatch):
        """two installs racing (enable vs reconcile tick)
        must not each snapshot the same old ids and leave 8 of our hooks."""
        import threading
        import time as _time

        monkeypatch.setenv("KIROCREW_HOME", str(tmp_path))
        old = types.SimpleNamespace(id="old", name="NeptuneMemory · episode capture")
        store = self._Store([old])
        real_create = store.create

        def slow_create(data):
            _time.sleep(0.02)  # widen the list -> create -> delete window
            return real_create(data)

        store.create = slow_create
        self._fake_store(monkeypatch, store)
        results = []
        start = threading.Barrier(2)

        def run():
            start.wait()
            results.append(wiring.install_hooks(Path("/opt/nm/bin/nm-kirocrew-hook"), data_dir))

        threads = [threading.Thread(target=run) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)

        assert [len(r) for r in results] == [4, 4]
        ours = [h for h in store.list_all() if wiring._is_ours(h.name)]
        assert len(ours) == 4, [h.name for h in ours]

    def test_remove_goes_through_the_public_store_api(self, data_dir, tmp_path, monkeypatch):
        monkeypatch.setenv("KIROCREW_HOME", str(tmp_path))
        store = self._Store([
            types.SimpleNamespace(id="a", name="NeptuneMemory · x"),
            types.SimpleNamespace(id="b", name="someone else"),
        ])
        self._fake_store(monkeypatch, store)
        assert wiring.remove_hooks() == 1
        assert [h.id for h in store.list_all()] == ["b"]

    def test_install_still_writes_the_file_when_no_store_is_live(self, data_dir, tmp_path, monkeypatch):
        """The file remains the durable record: hooks work from the next start."""
        monkeypatch.setenv("KIROCREW_HOME", str(tmp_path))
        added = wiring.install_hooks(Path("/opt/nm/bin/nm-kirocrew-hook"), data_dir)
        assert len(added) == 4
        doc = json.loads((tmp_path / "hooks.json").read_text(encoding="utf-8"))
        assert {h["event"] for h in doc["hooks"]} == {
            "UserPromptSubmit", "Stop", "PreToolUse", "PostToolUse"}


class TestScopeIdentityIsAlwaysInjected:
    """A bound chat must be able to say which scope it writes to.

    Identity is local knowledge — it never needs the graph — so it must not fail
    with the graph. Previously an empty context block suppressed the entire
    injection, which is the normal case for a scope with no constraints yet and
    for any transient graph failure: the agent then denied having a scope at all.
    """

    def _run(self, data_dir, session_key, env=None):
        payload = json.dumps({
            "hook_event_name": "UserPromptSubmit",
            "prompt": "What is your neptune scope ID?",
            "parent_session_key": session_key,
        })
        # PATH is emptied deliberately (see below), and the env is built rather
        # than inherited: this helper is the one that poisoned ~/.kiro/agents.
        e = _hook_env(data_dir, PATH="/nonexistent", **(env or {}))
        p = subprocess.run(
            [sys.executable, str(HOOK)], input=payload, capture_output=True, text=True, env=e,
        )
        return p.returncode, p.stdout

    def test_identity_is_injected_when_the_graph_gives_nothing(self, data_dir):
        """PATH is emptied, so the context CLI cannot be found — a hard failure."""
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "sessions": {"s1": "scope/S-0000aa11"}})
        code, out = self._run(data_dir, "s1")
        assert code == 0
        assert "scope/S-0000aa11" in out
        assert "Memory scope for this conversation" in out

    def test_it_names_the_folder_when_the_scope_came_from_one(self, data_dir):
        nmcore.remember_session_context("s2", "folder-1", "Backend")
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "folders": {"folder-1": "scope/S-0000bb22"}})
        code, out = self._run(data_dir, "s2")
        assert code == 0
        assert 'folder "Backend"' in out

    def test_an_unbound_chat_injects_nothing(self, data_dir):
        code, out = self._run(data_dir, "s3")
        assert code == 0 and out.strip() == ""

    def test_an_explicitly_disabled_chat_injects_nothing(self, data_dir):
        nmcore.remember_session_context("s4", "folder-1")
        nmcore.save_bindings({
            **nmcore.DEFAULT_BINDINGS,
            "sessions": {"s4": nmcore.NO_SCOPE},
            "folders": {"folder-1": "scope/S-0000bb22"},
        })
        code, out = self._run(data_dir, "s4")
        assert code == 0 and out.strip() == ""

    def test_the_hook_always_exits_zero(self, data_dir):
        """A non-zero exit surfaces a warning in the dashboard on every turn."""
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "sessions": {"s5": "scope/S-0000aa11"}})
        assert self._run(data_dir, "s5")[0] == 0
        assert self._run(data_dir, "nonexistent")[0] == 0


class TestSharedSteering:
    """Steering must reach the agent KiroCrew renders for its own chats.

    The nine NeptuneMemory agent configs carry `file://` entries into the
    checkout, so they already have it. KiroCrew's own rendered agent reads only
    project-relative steering, so it needs an entry of its own.

    Skills are NOT the app's job: NeptuneMemory's `bin/setup --global-agents`
    installs them to `~/.kiro/skills`, which KiroCrew already reads.
    """

    @pytest.fixture()
    def checkout(self, tmp_path):
        """A checkout shaped like the real one: two steering docs, three skills."""
        root = Path(os.path.realpath(tmp_path)) / "checkout"
        steer = root / ".kiro" / "steering" / "neptune-memory"
        (steer / "skills" / "neptune-memory-architecture").mkdir(parents=True)
        (steer / "skills" / "neptune-memory-operations").mkdir(parents=True)
        (steer / "skills" / "neptune-memory-example").mkdir(parents=True)
        for s in ("architecture", "operations", "example"):
            (steer / "skills" / f"neptune-memory-{s}" / "SKILL.md").write_text(
                f"# {s}\n", encoding="utf-8"
            )
        (steer / "AWS-CREDENTIALS.md").write_text("# creds\n", encoding="utf-8")
        (steer / "CRITICAL-THINKING.md").write_text("# thinking\n", encoding="utf-8")
        return root

    @pytest.fixture()
    def mc_home(self, tmp_path, monkeypatch):
        d = Path(os.path.realpath(tmp_path)) / "mc"
        d.mkdir(parents=True)
        monkeypatch.setenv("KIROCREW_HOME", str(d))
        return d

    # -- steering ---------------------------------------------------------

    def _agent_cfg(self, home, resources):
        p = Path(home) / ".kiro" / "agents"
        p.mkdir(parents=True, exist_ok=True)
        (p / "kirocrew.json").write_text(
            json.dumps({"name": "kirocrew", "resources": resources}), encoding="utf-8"
        )
        return p / "kirocrew.json"

    def test_steering_is_appended_not_assigned(self, data_dir, checkout, tmp_path, monkeypatch):
        """Assigning would drop the project's own steering glob."""
        home = Path(os.path.realpath(tmp_path)) / "home"
        monkeypatch.setenv("HOME", str(home))
        cfg = self._agent_cfg(home, ["file://.kiro/steering/**/*.md"])
        assert wiring.install_steering(checkout)
        res = json.loads(cfg.read_text(encoding="utf-8"))["resources"]
        assert "file://.kiro/steering/**/*.md" in res
        assert any(".kiro/steering/neptune-memory" in r for r in res)

    def test_the_entry_is_absolute(self, data_dir, checkout, tmp_path, monkeypatch):
        """KiroCrew's own entry is project-relative and would never find a checkout."""
        home = Path(os.path.realpath(tmp_path)) / "home"
        monkeypatch.setenv("HOME", str(home))
        self._agent_cfg(home, [])
        wiring.install_steering(checkout)
        entry = wiring._steering_resource(checkout)
        assert entry.startswith("file:///")
        assert str(checkout.resolve()) in entry

    def test_steering_install_is_idempotent(self, data_dir, checkout, tmp_path, monkeypatch):
        home = Path(os.path.realpath(tmp_path)) / "home"
        monkeypatch.setenv("HOME", str(home))
        cfg = self._agent_cfg(home, [])
        wiring.install_steering(checkout)
        wiring.install_steering(checkout)
        res = json.loads(cfg.read_text(encoding="utf-8"))["resources"]
        assert len([r for r in res if "neptune-memory" in r]) == 1

    def test_removal_leaves_every_other_entry(self, data_dir, checkout, tmp_path, monkeypatch):
        home = Path(os.path.realpath(tmp_path)) / "home"
        monkeypatch.setenv("HOME", str(home))
        cfg = self._agent_cfg(home, ["file://.kiro/steering/**/*.md", "file:///mine/x.md"])
        wiring.install_steering(checkout)
        assert wiring.remove_steering() == 1
        res = json.loads(cfg.read_text(encoding="utf-8"))["resources"]
        assert res == ["file://.kiro/steering/**/*.md", "file:///mine/x.md"]

    def test_removal_catches_an_entry_from_an_older_checkout(self, data_dir, tmp_path, monkeypatch):
        home = Path(os.path.realpath(tmp_path)) / "home"
        monkeypatch.setenv("HOME", str(home))
        cfg = self._agent_cfg(home, ["file:///old/path/.kiro/steering/neptune-memory/*.md"])
        assert wiring.remove_steering() == 1
        assert json.loads(cfg.read_text(encoding="utf-8"))["resources"] == []

    def test_no_rendered_config_is_not_an_error(self, data_dir, checkout, tmp_path, monkeypatch):
        """KiroCrew writes it on first use; the next on_startup adds the entry."""
        home = Path(os.path.realpath(tmp_path)) / "home"
        (home / ".kiro" / "agents").mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        assert wiring.install_steering(checkout) is False
        assert wiring.remove_steering() == 0

    def test_the_global_copy_is_preferred_when_setup_installed_it(self, data_dir, checkout, tmp_path, monkeypatch):
        """It survives the checkout being moved or rebuilt; the checkout path does not."""
        home = Path(os.path.realpath(tmp_path)) / "home"
        g = home / ".kiro" / "steering" / "neptune-memory"
        g.mkdir(parents=True)
        (g / "AWS-CREDENTIALS.md").write_text("# creds\n", encoding="utf-8")
        monkeypatch.setenv("HOME", str(home))
        entry = wiring._steering_resource(checkout)
        assert str(g) in entry
        assert str(checkout) not in entry

    def test_it_falls_back_to_the_checkout_without_a_global_install(self, data_dir, checkout, tmp_path, monkeypatch):
        """setup may have been run without --global-agents."""
        home = Path(os.path.realpath(tmp_path)) / "home"
        (home / ".kiro" / "steering" / "neptune-memory").mkdir(parents=True)  # exists but empty
        monkeypatch.setenv("HOME", str(home))
        assert str(checkout.resolve()) in wiring._steering_resource(checkout)


class TestPerAgentMcpRegistration:
    """The MCP server must reach every agent, not just the one KiroCrew renders.

    `~/.kiro/crew/mcp.json` reaches only `kirocrew.json`. The App Kit's own path
    (`app.json` -> `~/.kiro/settings/mcp.json`) reaches nobody, because every
    agent config sets `includeMcpJson: false` — measured: an agent listed its own
    four servers and none of the five in the global file.
    """

    @pytest.fixture()
    def agents(self, tmp_path, monkeypatch):
        home = Path(os.path.realpath(tmp_path)) / "home"
        d = home / ".kiro" / "agents"
        d.mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        (d / "kirocrew.json").write_text(
            json.dumps({"name": "kirocrew", "mcpServers": {"kept-mcp": {"command": "x"}}}),
            encoding="utf-8",
        )
        (d / "role-dev.json").write_text(
            json.dumps({
                "name": "role-dev",
                "includeMcpJson": False,
                "mcpServers": {"kept-mcp": {"command": "x"}, "other-mcp": {"command": "y"}},
            }),
            encoding="utf-8",
        )
        (d / "no-servers.json").write_text(json.dumps({"name": "bare"}), encoding="utf-8")
        return d

    def _install(self, data_dir):
        return wiring.install_agent_mcp(Path("/opt/nm/bin/nm-kirocrew-mcp-shim"), data_dir)

    def test_every_config_gets_the_server(self, data_dir, agents):
        res = self._install(data_dir)
        assert res["total"] == 3
        assert sorted(res["added"]) == ["kirocrew", "no-servers", "role-dev"]
        for f in agents.glob("*.json"):
            doc = json.loads(f.read_text(encoding="utf-8"))
            assert "neptune-memory" in doc["mcpServers"], f.name

    def test_the_agents_own_servers_are_preserved(self, data_dir, agents):
        self._install(data_dir)
        doc = json.loads((agents / "role-dev.json").read_text(encoding="utf-8"))
        assert sorted(doc["mcpServers"]) == ["kept-mcp", "neptune-memory", "other-mcp"]
        assert doc["includeMcpJson"] is False  # untouched

    def test_a_closed_tools_allowlist_gains_the_server_ref(self, data_dir, agents):
        """Declaring the server is not enough — ``tools`` gates visibility.

        KiroCrew appends ``@<name>`` only for its own managed servers and only on
        a fresh install, so without this a third-party server is spawned and its
        tools are invisible to the agent — indistinguishable from the MCP being
        disconnected.
        """
        (agents / "gated.json").write_text(
            json.dumps({
                "name": "gated",
                "tools": ["fs_read", "@kept-mcp"],
                "allowedTools": ["fs_read", "@kept-mcp"],
                "mcpServers": {"kept-mcp": {"command": "x"}},
            }),
            encoding="utf-8",
        )
        self._install(data_dir)
        doc = json.loads((agents / "gated.json").read_text(encoding="utf-8"))
        assert "@neptune-memory" in doc["tools"]
        # NOT auto-approved: this server carries graph WRITE tools, and KiroCrew's
        # own rule for a newly added MCP is that the user opts in.
        assert "@neptune-memory" not in doc["allowedTools"]

    def test_an_already_correct_server_entry_still_gains_the_tool_ref(self, data_dir, agents):
        """The case every real config is in, and the one a fresh-install test misses.

        A config written by an earlier version already carries a correct server
        entry, so an ``existing == entry`` early-return skips the file before the
        tools ref is considered — leaving the tools invisible forever on exactly
        the configs that need fixing. Observed live: after installing the fix and
        restarting the gateway, ``mcpServers`` was correct and ``tools`` was still
        missing ``@neptune-memory``.
        """
        first = json.loads((agents / "kirocrew.json").read_text(encoding="utf-8"))
        # Install once so the server entry is present and byte-identical to what
        # a second install would write.
        self._install(data_dir)
        after = json.loads((agents / "kirocrew.json").read_text(encoding="utf-8"))
        assert "neptune-memory" in after["mcpServers"]
        assert "tools" not in first  # fixture has no allowlist

        # Now give it a closed allowlist WITHOUT the ref, as a real config has.
        after["tools"] = ["fs_read", "@kept-mcp"]
        (agents / "kirocrew.json").write_text(json.dumps(after), encoding="utf-8")

        self._install(data_dir)
        doc = json.loads((agents / "kirocrew.json").read_text(encoding="utf-8"))
        assert "@neptune-memory" in doc["tools"]
        # And the server entry is untouched by the reconciliation.
        assert doc["mcpServers"]["neptune-memory"] == after["mcpServers"]["neptune-memory"]

    def test_a_fully_correct_config_is_not_rewritten(self, data_dir, agents):
        """Idempotence still holds — the stamp depends on a stable directory mtime."""
        (agents / "gated2.json").write_text(
            json.dumps({"name": "g2", "tools": ["fs_read"], "mcpServers": {}}),
            encoding="utf-8",
        )
        self._install(data_dir)
        before = (agents / "gated2.json").stat().st_mtime_ns
        res = self._install(data_dir)
        assert (agents / "gated2.json").stat().st_mtime_ns == before
        assert "gated2" not in res["added"]

    def test_an_agent_with_no_tools_key_does_not_gain_one(self, data_dir, agents):
        """An absent ``tools`` means "no allowlist" — every tool is available.

        Creating the key to hold one entry would turn an unrestricted agent into
        one that may use nothing but this server: a far worse outcome than the
        invisibility being fixed.
        """
        self._install(data_dir)
        doc = json.loads((agents / "no-servers.json").read_text(encoding="utf-8"))
        assert "tools" not in doc

    def test_the_server_ref_is_not_duplicated(self, data_dir, agents):
        (agents / "twice.json").write_text(
            json.dumps({"name": "twice", "tools": ["@neptune-memory"], "mcpServers": {}}),
            encoding="utf-8",
        )
        self._install(data_dir)
        doc = json.loads((agents / "twice.json").read_text(encoding="utf-8"))
        assert doc["tools"].count("@neptune-memory") == 1

    def test_removal_drops_the_server_ref_too(self, data_dir, agents):
        (agents / "gated.json").write_text(
            json.dumps({"name": "gated", "tools": ["fs_read"], "mcpServers": {}}),
            encoding="utf-8",
        )
        self._install(data_dir)
        assert "@neptune-memory" in json.loads(
            (agents / "gated.json").read_text(encoding="utf-8")
        )["tools"]
        wiring.remove_agent_mcp()
        doc = json.loads((agents / "gated.json").read_text(encoding="utf-8"))
        # No dangling ref naming a server that is gone.
        assert "@neptune-memory" not in doc["tools"]
        assert "neptune-memory" not in doc.get("mcpServers", {})

    def test_a_config_with_no_servers_key_gains_one(self, data_dir, agents):
        self._install(data_dir)
        doc = json.loads((agents / "no-servers.json").read_text(encoding="utf-8"))
        assert list(doc["mcpServers"]) == ["neptune-memory"]

    def test_install_is_idempotent_and_does_not_rewrite(self, data_dir, agents):
        """Rewriting unchanged files would churn mtimes and defeat the repair check."""
        self._install(data_dir)
        before = {p.name: p.stat().st_mtime_ns for p in agents.glob("*.json")}
        second = self._install(data_dir)
        assert second["added"] == []
        assert {p.name: p.stat().st_mtime_ns for p in agents.glob("*.json")} == before

    def test_malformed_config_is_skipped_not_fatal(self, data_dir, agents):
        (agents / "broken.json").write_text("{not json", encoding="utf-8")
        res = self._install(data_dir)
        assert res["skipped"] >= 1
        assert "kirocrew" in res["added"]  # the batch still completed

    def test_removal_takes_only_our_entry(self, data_dir, agents):
        self._install(data_dir)
        assert wiring.remove_agent_mcp() == 3
        doc = json.loads((agents / "role-dev.json").read_text(encoding="utf-8"))
        assert sorted(doc["mcpServers"]) == ["kept-mcp", "other-mcp"]

    def test_removal_is_idempotent(self, data_dir, agents):
        self._install(data_dir)
        wiring.remove_agent_mcp()
        assert wiring.remove_agent_mcp() == 0

    # -- durability against the agent manager ----------------------------

    def test_repair_is_a_no_op_when_nothing_changed(self, data_dir, agents):
        self._install(data_dir)
        res = wiring.repair_agent_mcp(Path("/opt/nm/bin/nm-kirocrew-mcp-shim"), data_dir)
        assert res == {"repaired": False, "added": 0}

    def test_repair_restores_the_entry_after_an_agent_manager_rewrite(self, data_dir, agents):
        """The agent manager re-renders a config from its package, dropping our entry."""
        self._install(data_dir)
        (agents / "role-dev.json").write_text(
            json.dumps({"name": "role-dev", "mcpServers": {"kept-mcp": {"command": "x"}}}),
            encoding="utf-8",
        )
        res = wiring.repair_agent_mcp(Path("/opt/nm/bin/nm-kirocrew-mcp-shim"), data_dir)
        assert res["repaired"] and res["added"] == 1
        doc = json.loads((agents / "role-dev.json").read_text(encoding="utf-8"))
        assert "neptune-memory" in doc["mcpServers"]

    def test_repair_notices_a_newly_installed_agent(self, data_dir, agents):
        self._install(data_dir)
        (agents / "role-brand-new.json").write_text(
            json.dumps({"name": "brand-new"}), encoding="utf-8"
        )
        res = wiring.repair_agent_mcp(Path("/opt/nm/bin/nm-kirocrew-mcp-shim"), data_dir)
        assert res["repaired"] and res["added"] == 1

    def test_the_fingerprint_catches_an_in_place_rewrite(self, data_dir, agents):
        """A directory mtime alone would miss it — the count is unchanged."""
        self._install(data_dir)
        before = wiring._agents_fingerprint()
        p = agents / "role-dev.json"
        os.utime(p, (p.stat().st_atime, p.stat().st_mtime + 10))
        assert wiring._agents_fingerprint() != before

    def test_the_fingerprint_catches_a_same_millisecond_rewrite(self, data_dir, agents):
        """A rewrite the clock cannot distinguish must still be detected.

        ``st_mtime`` is compared at millisecond precision and a filesystem can
        give consecutive writes one timestamp, so mtime alone made the repair
        skip an agent-manager rewrite that landed in the same millisecond as our install —
        which is what made ``test_repair_restores_the_entry_after_an_agent_manager_rewrite``
        flaky. Size is pinned here, with the mtime forced equal so the only
        signal left is the one under test.
        """
        self._install(data_dir)
        before = wiring._agents_fingerprint()
        p = agents / "role-dev.json"
        mtime = p.stat().st_mtime
        p.write_text(
            json.dumps({"name": "role-dev", "mcpServers": {"kept-mcp": {"command": "x"}}}),
            encoding="utf-8",
        )
        os.utime(p, (p.stat().st_atime, mtime))  # same instant as before the rewrite
        assert wiring._agents_fingerprint() != before

    def test_repair_fires_on_a_same_millisecond_rewrite(self, data_dir, agents):
        """The same case through the public entry point, deterministically."""
        self._install(data_dir)
        p = agents / "role-dev.json"
        mtime = p.stat().st_mtime
        p.write_text(
            json.dumps({"name": "role-dev", "mcpServers": {"kept-mcp": {"command": "x"}}}),
            encoding="utf-8",
        )
        os.utime(p, (p.stat().st_atime, mtime))
        res = wiring.repair_agent_mcp(Path("/opt/nm/bin/nm-kirocrew-mcp-shim"), data_dir)
        assert res["repaired"] and res["added"] == 1

    def test_no_agents_dir_is_not_an_error(self, data_dir, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(Path(os.path.realpath(tmp_path)) / "empty"))
        assert self._install(data_dir) == {"added": [], "skipped": 0, "total": 0}
        assert wiring.remove_agent_mcp() == 0

    def test_the_interpreter_is_pinned_so_contexts_agree(self, data_dir, agents):
        """Unpinned, the gateway and the per-turn repair rewrite all 95 forever.

        `_python()` is `sys.executable`: a build-tool 3.12 in the gateway, and
        whatever ran the hook in a subprocess — 3.7 on some hosts.
        """
        wiring.record_interpreter()
        self._install(data_dir)
        pinned = json.loads((data_dir / "interpreter.json").read_text(encoding="utf-8"))["python"]
        doc = json.loads((agents / "kirocrew.json").read_text(encoding="utf-8"))
        assert doc["mcpServers"]["neptune-memory"]["command"] == pinned

    def test_a_repair_from_another_interpreter_changes_nothing(self, data_dir, agents, monkeypatch):
        """The bug this pins down: a repair must not rewrite configs it agrees with."""
        wiring.record_interpreter()
        self._install(data_dir)
        before = {p.name: p.stat().st_mtime_ns for p in agents.glob("*.json")}
        # Pretend the repair runs under a different interpreter.
        monkeypatch.setattr(wiring, "_python", lambda: "/usr/bin/python3.7")
        assert self._install(data_dir)["added"] == []
        assert {p.name: p.stat().st_mtime_ns for p in agents.glob("*.json")} == before

    def test_a_stale_pin_falls_back(self, data_dir, agents):
        """A recorded interpreter that no longer exists must not be written."""
        nmcore.write_json(data_dir / "interpreter.json", {"python": "/nonexistent/python"})
        self._install(data_dir)
        doc = json.loads((agents / "kirocrew.json").read_text(encoding="utf-8"))
        assert doc["mcpServers"]["neptune-memory"]["command"] != "/nonexistent/python"

    def test_a_foreign_entry_of_the_same_name_is_never_overwritten(self, data_dir, agents):
        """NeptuneMemory's own setup writes a `neptune-memory` server into its nine
        agent configs. Overwriting it took NEPTUNE_MEMORY_EPISODE_STORAGE away from
        those agents and pointed them at KiroCrew's bindings.
        """
        foreign = {
            "command": "/usr/bin/python3",
            "args": ["/opt/NeptuneMemory/neptune-memory/bin/mcp-server"],
            "env": {"NEPTUNE_MEMORY_EPISODE_STORAGE": "both"},
        }
        (agents / "NeptuneMemory.json").write_text(
            json.dumps({"name": "NeptuneMemory", "mcpServers": {"neptune-memory": foreign}}),
            encoding="utf-8",
        )
        res = self._install(data_dir)
        assert "NeptuneMemory" not in res["added"]
        doc = json.loads((agents / "NeptuneMemory.json").read_text(encoding="utf-8"))
        assert doc["mcpServers"]["neptune-memory"] == foreign

    def test_removal_leaves_a_foreign_entry_alone(self, data_dir, agents):
        foreign = {"command": "/usr/bin/python3", "args": ["/opt/nm/bin/mcp-server"]}
        (agents / "NeptuneMemory.json").write_text(
            json.dumps({"name": "NeptuneMemory", "mcpServers": {"neptune-memory": foreign}}),
            encoding="utf-8",
        )
        self._install(data_dir)
        wiring.remove_agent_mcp()
        doc = json.loads((agents / "NeptuneMemory.json").read_text(encoding="utf-8"))
        assert doc["mcpServers"]["neptune-memory"] == foreign

    def test_our_own_older_entry_is_still_repaired(self, data_dir, agents):
        """An entry from an older version of this app must be updated, not skipped."""
        old = {
            "command": "/usr/bin/python3.7",
            "args": ["/old/path/bin/nm-kirocrew-mcp-shim"],
            "env": {"NM_KIROCREW_DATA_DIR": "/old/data"},
        }
        (agents / "kirocrew.json").write_text(
            json.dumps({"name": "kirocrew", "mcpServers": {"neptune-memory": old}}),
            encoding="utf-8",
        )
        assert "kirocrew" in self._install(data_dir)["added"]
        doc = json.loads((agents / "kirocrew.json").read_text(encoding="utf-8"))
        assert doc["mcpServers"]["neptune-memory"] != old

    def _checkout(self, tmp_path, data_dir, *, via_symlink):
        """A bin/setup-marked checkout with a deployed server, like Fresh install.

        With ``via_symlink`` the app's ``install_path`` names the checkout through
        a symlinked parent (dev desktop: /home/<u> -> /local/home/<u>) while the
        returned server path is the PHYSICAL one bin/setup bakes from getcwd().
        """
        physical = Path(os.path.realpath(tmp_path)) / "local-home" / "KiroCrew_NeptuneMemory"
        (physical / "bin").mkdir(parents=True)
        (physical / "bin" / "setup").write_text("", encoding="utf-8")
        server = physical / "neptune-memory" / "bin" / "mcp-server"
        server.parent.mkdir(parents=True)
        server.write_text("", encoding="utf-8")
        named = physical
        if via_symlink:
            link = Path(os.path.realpath(tmp_path)) / "home-link"
            link.symlink_to(physical.parent, target_is_directory=True)
            named = link / physical.name
        nmcore.save_config({**nmcore.load_config(), "install_path": str(named)})
        return str(server)

    @pytest.mark.parametrize("via_symlink", [False, True])
    def test_setups_own_entry_is_claimed_and_replaced_by_the_shim(
        self, tmp_path, data_dir, agents, via_symlink
    ):
        """Fresh install runs bin/setup, then this wiring must take its entry over.

        The symlink case is the live bug: setup's physical path never equalled
        the app's expanduser path, so the entry looked foreign, the shim was
        never written, and the agent kept AWS_PROFILE with IMDS on.
        """
        server = self._checkout(tmp_path, data_dir, via_symlink=via_symlink)
        setup_form = {
            "command": "/usr/bin/python3",
            "args": [server],
            "env": {"NEPTUNE_GRAPH_ID": "g-x", "AWS_PROFILE": "neptune-memory"},
        }
        (agents / "NeptuneMemory.json").write_text(
            json.dumps({"name": "NeptuneMemory", "mcpServers": {"neptune-memory": setup_form}}),
            encoding="utf-8",
        )
        assert "NeptuneMemory" in self._install(data_dir)["added"]
        entry = json.loads((agents / "NeptuneMemory.json").read_text(encoding="utf-8"))["mcpServers"]["neptune-memory"]
        assert entry["args"] == ["/opt/nm/bin/nm-kirocrew-mcp-shim"]
        assert entry["env"]["AWS_EC2_METADATA_DISABLED"] == "true"
        assert "AWS_PROFILE" not in entry["env"]

    def test_another_installs_server_is_still_foreign_with_a_checkout_present(
        self, tmp_path, data_dir, agents
    ):
        """Realpath widens the match to the same file only, never the same suffix."""
        self._checkout(tmp_path, data_dir, via_symlink=True)
        other = Path(os.path.realpath(tmp_path)) / "other" / "neptune-memory" / "bin" / "mcp-server"
        other.parent.mkdir(parents=True)
        other.write_text("", encoding="utf-8")
        foreign = {"command": "/usr/bin/python3", "args": [str(other)]}
        (agents / "NeptuneMemory.json").write_text(
            json.dumps({"name": "NeptuneMemory", "mcpServers": {"neptune-memory": foreign}}),
            encoding="utf-8",
        )
        assert "NeptuneMemory" not in self._install(data_dir)["added"]
        assert json.loads((agents / "NeptuneMemory.json").read_text(encoding="utf-8"))["mcpServers"]["neptune-memory"] == foreign


class TestRewireRouteReachesAgentConfigs:
    """The Re-wire button must also restore the per-agent shim entries.

    It used to re-install hooks, crew mcp.json, the rendered agent config and
    skills — but not the NeptuneMemory* configs bin/setup overwrites, so
    pressing it after a Fresh install changed nothing (observed 2026-10-07)."""

    def test_rewire_calls_rewire_agent_configs(self, data_dir, monkeypatch):
        routes = TestPrivateModeRoutes._routes()
        called = {}
        monkeypatch.setattr(routes, "_refuse_when_stopped", lambda: None)
        monkeypatch.setattr(routes.wiring, "install_hooks", lambda *a, **k: [])
        monkeypatch.setattr(routes.wiring, "sync_crew_mcp", lambda *a, **k: True)
        monkeypatch.setattr(routes.wiring, "nm_agents_only", lambda: False)
        monkeypatch.setattr(routes.wiring, "rebuild_agent_config", lambda: "ok")
        monkeypatch.setattr(routes.wiring, "install_skills", lambda *a, **k: {"linked": [], "skipped": []})

        def fake_rewire(shim, d):
            called["shim"], called["data_dir"] = Path(shim), Path(d)
            return {"added": ["NeptuneMemory"], "skipped": 0, "total": 1}

        monkeypatch.setattr(routes.wiring, "rewire_agent_configs", fake_rewire)
        status, body = TestPrivateModeRoutes._call(routes.post_rewire)
        assert status == 200 and body["ok"] is True
        assert called["shim"].name == "nm-kirocrew-mcp-shim"
        assert body["agent_mcp"] == {"added": 1, "skipped": 0}


class TestGraphEnvCredentialSandbox:
    """AWS_PROFILE must not be exported into a credential sandbox.

    Inside kiro-cli's sandbox ``~/.aws`` is unreadable, so botocore raises
    ProfileNotFound before it consults the sandbox credentials file. That turns a
    recoverable "Unable to locate credentials" (with the edition's vend hint)
    into a hard failure with no remedy stated. Observed live: the gateway's own subprocesses
    resolved the helper-managed profile while every agent MCP call failed.
    """

    CFG = {"aws_profile": "neptune-memory", "graph_id": "g-x", "aws_region": "us-east-1"}
    #: A neutral credential session file (T148): which directory names the
    #: sandbox's session file is the edition's data
    #: (``EditionContext.credential_session``), so the public tests use an
    #: example one and the internal half (edition/test) the real one.
    SESSION = {"path_part": ".example-session", "child_env": (),
               "refresh_needs": "an example broker"}
    IN_SESSION = "/home/u/.example-session/4f2c/credentials"

    @pytest.fixture(autouse=True)
    def example_session(self, monkeypatch):
        """The app tree's edition context, with the example session file."""
        from nmcore import edition as nm_edition

        ctx = types.SimpleNamespace(credential_session=dict(self.SESSION))
        monkeypatch.setattr(nm_edition, "tree_context", lambda root=None, edition=None: ctx)
        return ctx

    def test_profile_is_exported_outside_a_sandbox(self, monkeypatch):
        monkeypatch.delenv("AWS_SHARED_CREDENTIALS_FILE", raising=False)
        assert nmcore.graph_env(self.CFG).get("AWS_PROFILE") == "neptune-memory"

    def test_profile_is_withheld_inside_a_sandbox(self, monkeypatch):
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", self.IN_SESSION)
        env = nmcore.graph_env(self.CFG)
        assert "AWS_PROFILE" not in env
        # Everything else still travels — only the profile is situational.
        assert env["NEPTUNE_GRAPH_ID"] == "g-x"
        assert env["AWS_REGION"] == "us-east-1"

    def test_an_unrelated_shared_credentials_file_is_not_a_sandbox(self, monkeypatch):
        # A user may legitimately point this at their own file; only the
        # per-session sandbox path counts.
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/home/u/.aws/credentials")
        assert nmcore.graph_env(self.CFG).get("AWS_PROFILE") == "neptune-memory"

    @pytest.mark.parametrize("path", [
        "/home/u/.example-sessionX/4f2c/credentials",
        "/home/u/notes.example-session.bak",
        "/home/u/.example-session",
    ])
    def test_only_a_directory_named_by_the_edition_is_a_sandbox(self, monkeypatch, path):
        """The probe is the edition's matcher
        (``plugins.session_file_in_use``): the session part must be a
        directory component of the path, not a substring of it or the file
        name, so these keep the profile."""
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", path)
        assert nmcore._in_credential_sandbox() is False
        assert nmcore.graph_env(self.CFG).get("AWS_PROFILE") == "neptune-memory"

    def test_the_session_file_is_the_edition_s_not_the_app_s(self, monkeypatch, example_session):
        """The app asks the tree's edition which file is
        the session file (T148). A tree whose edition has none (the public
        build) treats every path as an ordinary credentials file."""
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", self.IN_SESSION)
        assert nmcore._in_credential_sandbox() is True
        example_session.credential_session = None
        assert nmcore._in_credential_sandbox() is False
        assert nmcore.graph_env(self.CFG).get("AWS_PROFILE") == "neptune-memory"

    def test_an_edition_that_cannot_load_never_fails_graph_env(self, monkeypatch):
        """nmcore never fails a turn: a companion that cannot load makes the
        probe False (the server's own startup check refuses to serve, as
        graph.py's probe does), and the error is logged once."""
        from nmcore import edition as nm_edition

        def broken(root=None, edition=None):
            raise nm_edition.EditionUnavailable("companion missing")

        logged = []
        monkeypatch.setattr(nm_edition, "tree_context", broken)
        monkeypatch.setattr(nmcore, "log", logged.append)
        monkeypatch.setattr(nmcore, "_session_check_error_logged", False, raising=False)
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", self.IN_SESSION)
        for _ in range(3):
            assert nmcore._in_credential_sandbox() is False
            assert nmcore.graph_env(self.CFG).get("AWS_PROFILE") == "neptune-memory"
        assert len(logged) == 1 and "companion missing" in logged[0], logged

    def test_region_never_sets_aws_default_region(self, monkeypatch):
        monkeypatch.delenv("AWS_SHARED_CREDENTIALS_FILE", raising=False)
        assert "AWS_DEFAULT_REGION" not in nmcore.graph_env(self.CFG)

    def test_a_configured_provider_is_exported_for_the_sandbox_self_vend(self, monkeypatch):
        """A user whose credential provider is not the sandbox's default fails
        the broker's provider auto-detect with "Account not found";
        NEPTUNE_MEMORY_AWS_PROVIDER is the documented fix (README), and the
        app's setting is where it comes from."""
        monkeypatch.delenv("AWS_SHARED_CREDENTIALS_FILE", raising=False)
        env = nmcore.graph_env(dict(self.CFG, aws_provider="example-idp"))
        assert env["NEPTUNE_MEMORY_AWS_PROVIDER"] == "example-idp"

    def test_an_unset_provider_leaves_auto_detect_untouched(self, monkeypatch):
        """Emitting a default provider unconditionally would pin the self-vend for hosts
        that never configured the field — silence lets the CLI auto-detect."""
        monkeypatch.delenv("AWS_SHARED_CREDENTIALS_FILE", raising=False)
        assert "NEPTUNE_MEMORY_AWS_PROVIDER" not in nmcore.graph_env(self.CFG)
        assert "NEPTUNE_MEMORY_AWS_PROVIDER" not in nmcore.graph_env(
            dict(self.CFG, aws_provider="")
        )

    def test_account_and_role_are_named_for_the_sandbox_credential_hint(self, monkeypatch):
        """Without these, graph.py tells the agent to ask the user — a dead end.

        The generic fallback sends the agent to list the broker's profiles,
        which is empty inside a sandbox, so the turn ends in a question
        instead of a vend call it could have made itself.
        """
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", self.IN_SESSION)
        cfg = dict(self.CFG, account_id="111122223333", iam_role="Admin")
        env = nmcore.graph_env(cfg)
        assert env["NEPTUNE_MEMORY_AWS_ACCOUNT_ID"] == "111122223333"
        assert env["NEPTUNE_MEMORY_AWS_ROLE"] == "Admin"
        # Still withheld — naming the target does not make the profile readable.
        assert "AWS_PROFILE" not in env


# ============================================================================
# Suite isolation — the defect that broke this host for three days
# ============================================================================


class TestSuiteIsolation:
    """This suite must not be able to reach the user's own configuration.

    ``_run`` handed a hook subprocess ``{**os.environ}``, the hook's per-turn
    ``repair_agent_mcp`` resolves the agents directory from ``HOME``, and one
    pytest tmpdir therefore landed in 17 real files in ``~/.kiro/agents``. The
    tests below pin the three things that stop it recurring: the env is built
    rather than copied, ``HOME`` is isolated for every test, and the guard that
    catches a violation actually fires.
    """

    def test_home_is_isolated_for_every_test(self, tmp_path):
        """Autouse, so it also covers the test nobody reviewed."""
        home = os.environ["HOME"]
        assert os.path.realpath(home) != str(conftest.REAL_HOME)
        assert conftest._inside(home, tmp_path)
        assert conftest._inside(os.environ["KIROCREW_HOME"], tmp_path)

    def test_hook_env_does_not_inherit_the_ambient_environment(self, data_dir, monkeypatch):
        monkeypatch.setenv("NM_AMBIENT_SENTINEL", "leaked")
        env = _hook_env(data_dir)
        assert "NM_AMBIENT_SENTINEL" not in env
        assert set(env) <= {"PATH", "LANG", "NM_KIROCREW_DATA_DIR",
                            "AWS_EC2_METADATA_DISABLED", *_ISOLATED_ENV_KEYS}

    def test_hook_env_refuses_to_hand_over_the_real_home(self, data_dir):
        """The one assertion that would have prevented the whole incident.

        Scoped to a context manager, not the test's ``monkeypatch``: the autouse
        fixture's own teardown check runs before ``monkeypatch`` unwinds, and
        would report this deliberate move as a leak.
        """
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("HOME", str(conftest.REAL_HOME))
            with pytest.raises(AssertionError, match="tmp_path"):
                _hook_env(data_dir)

    def test_a_write_under_the_real_home_is_refused(self, data_dir):
        """The in-process half of the guard, on both write primitives."""
        target = conftest.REAL_HOME / ".kiro" / "agents" / "nm-guard-probe.json"
        with pytest.raises(AssertionError, match="under the real"):
            nmcore.write_json(target, {"probe": True})
        with pytest.raises(AssertionError, match="under the real"):
            wiring._write(target, {"probe": True})
        assert not target.exists()

    def test_the_scan_guard_reports_a_leaked_test_path(self, tmp_path):
        """The subprocess half: no monkeypatch reaches it, so it is observed.

        Driven against a fabricated home rather than the real one — a guard that
        needs the damage to exist in order to be tested is not a guard.
        """
        fake = tmp_path / "fake-home"
        agents = fake / ".kiro" / "agents"
        agents.mkdir(parents=True)
        clean = agents / "clean.json"
        clean.write_text(json.dumps({"name": "clean"}), encoding="utf-8")
        assert conftest._rescan({}, (str(tmp_path),), root=fake) == []

        poisoned = agents / "poisoned.json"
        poisoned.write_text(
            json.dumps({"env": {"NM_KIROCREW_DATA_DIR": f"{tmp_path}/data"}}), encoding="utf-8"
        )
        hits = conftest._rescan({}, (str(tmp_path),), root=fake)
        assert len(hits) == 1 and "poisoned.json" in hits[0]

    def test_the_scan_guard_ignores_an_unrelated_rewrite(self, tmp_path):
        """The gateway rewrites hooks.json every turn; that is not a leak."""
        fake = tmp_path / "fake-home"
        crew = fake / ".kiro" / "crew"
        crew.mkdir(parents=True)
        (crew / "hooks.json").write_text(json.dumps({"hooks": []}), encoding="utf-8")
        state = conftest._stat_map(fake)
        (crew / "hooks.json").write_text(json.dumps({"hooks": [{"id": "x"}]}), encoding="utf-8")
        assert conftest._rescan(state, (str(tmp_path),), root=fake) == []

    def test_the_guard_fails_a_test_that_leaks(self, tmp_path):
        """The teardown half, end to end — against a fake home, never the real one.

        A nested pytest run whose ``HOME`` is a fabricated one, so the copied
        conftest treats that as the home to protect. The leak is written with
        ``Path.write_text``, which no monkeypatch covers, so this exercises
        exactly the path a subprocess takes.
        """
        lab = tmp_path / "lab"
        lab.mkdir()
        shutil.copy(conftest.__file__, lab / "conftest.py")
        (lab / "test_leak.py").write_text(
            "import json, os\n"
            "from pathlib import Path\n"
            "\n"
            "def test_leaks(tmp_path):\n"
            '    agents = Path(os.environ["NM_FAKE_HOME"]) / ".kiro" / "agents"\n'
            "    agents.mkdir(parents=True, exist_ok=True)\n"
            '    (agents / "victim.json").write_text(json.dumps({"d": str(tmp_path)}))\n',
            encoding="utf-8",
        )
        fake_home = tmp_path / "fake-home"
        (fake_home / ".kiro" / "agents").mkdir(parents=True)
        (tmp_path / "sub-tmp").mkdir()
        p = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(lab)],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
            env={
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "LANG": os.environ.get("LANG") or "C.UTF-8",
                "HOME": str(fake_home),
                "NM_FAKE_HOME": str(fake_home),
                "TMPDIR": str(tmp_path / "sub-tmp"),
                "PYTHONPATH": str(APP_ROOT),
            },
        )
        assert p.returncode != 0, p.stdout
        assert "leaked into the real home" in p.stdout
        assert "victim.json" in p.stdout

    def test_the_hook_subprocess_only_reaches_the_isolated_agents_dir(self, data_dir):
        """End to end, through the helper that leaked.

        Before the fix this same call wrote into ``~/.kiro/agents``. The entry
        must land in the tmp tree, and the real directory is covered by the
        autouse guard's post-test scan.
        """
        agents = Path(os.environ["HOME"]) / ".kiro" / "agents"
        agents.mkdir(parents=True)
        (agents / "probe.json").write_text(json.dumps({"name": "probe"}), encoding="utf-8")
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "sessions": {"s1": "scope/S-0000aa11"}})

        assert _fire(
            {"hook_event_name": "UserPromptSubmit", "prompt": "hi", "parent_session_key": "s1"},
            data_dir,
        ).returncode == 0

        doc = json.loads((agents / "probe.json").read_text(encoding="utf-8"))
        assert str(data_dir) in json.dumps(doc["mcpServers"]["neptune-memory"])


# ============================================================================
# nm-repair-agent-mcp — the one-shot repair for damage already on disk
# ============================================================================


REPAIR_TOOL = APP_ROOT / "bin" / "nm-repair-agent-mcp"


@pytest.fixture(scope="module")
def tool():
    """Load the extensionless bin script as a module, as bin/setup's tests do."""
    loader = importlib.machinery.SourceFileLoader("nm_repair_agent_mcp", str(REPAIR_TOOL))
    spec = importlib.util.spec_from_loader("nm_repair_agent_mcp", loader, origin=str(REPAIR_TOOL))
    mod = importlib.util.module_from_spec(spec)
    mod.__file__ = str(REPAIR_TOOL)
    loader.exec_module(mod)
    return mod


class TestRepairAgentMcp:
    """The live damage: 17 of 104 configs naming a data dir that does not exist.

    Fabricated here as the three cases that actually coexist in that directory —
    one of ours that cannot start, one of ours that is fine, one of the same name
    that belongs to NeptuneMemory's own installer — because "repairs the broken
    one" is only half the requirement. Leaving the other two alone is the rest.
    """

    SHIM = APP_ROOT / "bin" / "nm-kirocrew-mcp-shim"

    @pytest.fixture()
    def agents(self, data_dir, tmp_path):
        d = Path(os.environ["HOME"]) / ".kiro" / "agents"
        d.mkdir(parents=True)

        # A stale-but-RESOLVING interpreter. The live bug's /usr/bin/python3
        # was too old, not missing — and it does not even exist on
        # python:3.12-slim (Fargate CI), where the command check would then
        # short-circuit before the data-dir check this class exists to
        # exercise. Fabricated so it resolves on every host and still differs
        # from the interpreter the repair writes (sys.executable).
        stale_python = tmp_path / "python3-too-old"
        stale_python.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        stale_python.chmod(0o755)

        poisoned = {
            "command": str(stale_python),
            "args": [str(self.SHIM)],
            "env": {
                "NM_KIROCREW_DATA_DIR": str(tmp_path / "pytest-tmpdir-that-went-away"),
                "AWS_EC2_METADATA_DISABLED": "true",
            },
            "disabled": False,
        }
        (d / "kirocrew-lite.json").write_text(
            json.dumps({
                "name": "kirocrew-lite",
                "tools": ["fs_read", "@kept-mcp"],
                "allowedTools": ["fs_read"],
                "mcpServers": {"kept-mcp": {"command": "x"}, "neptune-memory": poisoned},
            }),
            encoding="utf-8",
        )
        (d / "healthy.json").write_text(
            json.dumps({
                "name": "healthy",
                "tools": ["fs_read", "@neptune-memory"],
                "mcpServers": {
                    "neptune-memory": wiring.scope_shim_spec(self.SHIM, data_dir)["entry"]
                },
            }),
            encoding="utf-8",
        )
        (d / "NeptuneMemory.json").write_text(
            json.dumps({
                "name": "NeptuneMemory",
                "mcpServers": {"neptune-memory": {
                    "command": "/usr/bin/python3",
                    "args": ["/opt/NeptuneMemory/bin/mcp-server"],
                    "env": {"NEPTUNE_MEMORY_EPISODE_STORAGE": "both"},
                }},
            }),
            encoding="utf-8",
        )
        (d / "bare.json").write_text(json.dumps({"name": "bare"}), encoding="utf-8")
        return d

    def _entry(self, agents, stem):
        doc = json.loads((agents / f"{stem}.json").read_text(encoding="utf-8"))
        return doc.get("mcpServers", {}).get("neptune-memory")

    def _snapshot(self, agents):
        return {p.name: p.read_bytes() for p in sorted(agents.glob("*.json"))}

    def test_dry_run_is_the_default_and_writes_nothing(self, tool, agents, capsys):
        before = self._snapshot(agents)
        assert tool.main([]) == 0
        out = capsys.readouterr().out
        assert "dry run — nothing written" in out
        assert "1 repair" in out
        assert self._snapshot(agents) == before
        assert list(agents.glob("*.nm-bak-*")) == []

    def test_the_diff_names_the_field_that_does_not_resolve(self, tool, agents, capsys):
        stale = self._entry(agents, "kirocrew-lite")["command"]
        tool.main([])
        out = capsys.readouterr().out
        assert "data dir does not exist" in out
        assert "pytest-tmpdir-that-went-away" in out
        assert f'-  "command": "{stale}"' in out

    def test_apply_repairs_only_the_poisoned_entry(self, tool, agents, data_dir):
        before = self._snapshot(agents)
        assert tool.main(["--apply"]) == 0
        after = self._snapshot(agents)
        assert [n for n in after if after[n] != before[n]] == ["kirocrew-lite.json"]
        assert self._entry(agents, "kirocrew-lite") == wiring.scope_shim_spec(
            self.SHIM, data_dir
        )["entry"]

    def test_the_repaired_entry_is_what_the_installer_would_write(self, tool, agents, data_dir):
        """Otherwise the next turn's repair rewrites all of them again."""
        tool.main(["--apply"])
        before = self._snapshot(agents)
        wiring.install_agent_mcp(self.SHIM, data_dir)
        assert self._snapshot(agents)["kirocrew-lite.json"] == before["kirocrew-lite.json"]

    def test_a_foreign_entry_of_the_same_name_is_never_touched(self, tool, agents):
        tool.main(["--apply"])
        assert self._entry(agents, "NeptuneMemory")["args"] == [
            "/opt/NeptuneMemory/bin/mcp-server"
        ]

    def test_a_healthy_entry_is_left_byte_for_byte(self, tool, agents):
        before = (agents / "healthy.json").read_bytes()
        tool.main(["--apply"])
        assert (agents / "healthy.json").read_bytes() == before

    def test_a_config_without_our_entry_gains_nothing(self, tool, agents):
        """This repairs; it does not install. Adding servers is the installer's job."""
        tool.main(["--apply"])
        assert json.loads((agents / "bare.json").read_text(encoding="utf-8")) == {"name": "bare"}

    def test_a_closed_allowlist_gains_the_tool_ref_but_no_auto_approval(self, tool, agents):
        tool.main(["--apply"])
        doc = json.loads((agents / "kirocrew-lite.json").read_text(encoding="utf-8"))
        assert "@neptune-memory" in doc["tools"]
        # Graph WRITE tools: the user opts in, the repair does not.
        assert doc["allowedTools"] == ["fs_read"]

    def test_a_config_with_no_tools_key_does_not_gain_one(self, tool, agents, tmp_path):
        (agents / "untooled.json").write_text(
            json.dumps({
                "name": "untooled",
                "mcpServers": {"neptune-memory": {
                    "command": "/usr/bin/python3",
                    "args": [str(self.SHIM)],
                    "env": {"NM_KIROCREW_DATA_DIR": str(tmp_path / "gone")},
                }},
            }),
            encoding="utf-8",
        )
        tool.main(["--apply"])
        doc = json.loads((agents / "untooled.json").read_text(encoding="utf-8"))
        assert "neptune-memory" in doc["mcpServers"]
        assert "tools" not in doc

    def test_every_file_it_touches_is_backed_up_at_0600(self, tool, agents):
        original = (agents / "kirocrew-lite.json").read_bytes()
        tool.main(["--apply"])
        backups = list(agents.glob("kirocrew-lite.json.nm-bak-*"))
        assert len(backups) == 1
        assert backups[0].read_bytes() == original
        assert oct(backups[0].stat().st_mode & 0o777) == "0o600"
        # Untouched files get no backup, and no backup is loadable as an agent.
        assert list(agents.glob("healthy.json.nm-bak-*")) == []
        assert backups[0] not in set(agents.glob("*.json"))

    def test_apply_is_idempotent(self, tool, agents, capsys):
        tool.main(["--apply"])
        after_first = self._snapshot(agents)
        capsys.readouterr()
        assert tool.main(["--apply"]) == 0
        out = capsys.readouterr().out
        assert "0 repair, 0 remove" in out
        assert "applied: 0 written, 0 failed" in out
        assert self._snapshot(agents) == after_first

    def test_the_original_mode_is_preserved(self, tool, agents):
        os.chmod(agents / "kirocrew-lite.json", 0o640)
        tool.main(["--apply"])
        assert oct((agents / "kirocrew-lite.json").stat().st_mode & 0o777) == "0o640"

    def test_an_unstartable_replacement_removes_rather_than_leaving_a_dead_server(
        self, tool, agents, tmp_path, monkeypatch, capsys
    ):
        """kiro-cli reports a failed MCP at every launch and KiroCrew quarantines it."""
        monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(tmp_path / "no-such-data-dir"))
        assert tool.main(["--apply"]) == 0
        out = capsys.readouterr().out
        assert "no startable replacement" in out
        doc = json.loads((agents / "kirocrew-lite.json").read_text(encoding="utf-8"))
        assert "neptune-memory" not in doc["mcpServers"]
        assert doc["mcpServers"]["kept-mcp"] == {"command": "x"}
        # No dangling ref naming a server that is gone.
        assert "@neptune-memory" not in doc["tools"]

    def test_an_unreadable_config_is_reported_not_fatal(self, tool, agents, capsys):
        (agents / "broken.json").write_text("{not json", encoding="utf-8")
        assert tool.main(["--apply"]) == 0
        out = capsys.readouterr().out
        assert "1 unreadable" in out
        assert self._entry(agents, "kirocrew-lite")["command"] != "/usr/bin/python3"

    def test_no_agents_directory_is_a_clean_refusal(self, tool, data_dir, capsys):
        assert tool.main([]) == 1
        assert "no agents directory" in capsys.readouterr().err

    def test_the_cli_defaults_to_dry_run(self, agents, data_dir):
        """Through the real entry point, with the env it will actually be run in."""
        before = self._snapshot(agents)
        p = subprocess.run(
            [sys.executable, str(REPAIR_TOOL)],
            capture_output=True, text=True, env=_hook_env(data_dir), timeout=60, check=False,
        )
        assert p.returncode == 0, p.stderr
        assert "dry run — nothing written" in p.stdout
        assert self._snapshot(agents) == before



class TestTeardownHostSidecars:
    """Uninstall removes what bin/setup started on the HOST: the worker
    supervisor, the episode-index systemd unit, the ~/.local/bin launchers.
    Previously ``unwire`` only reported the host plane, so an uninstall (or a
    fresh install into a new path) left a stale supervisor ticking against the
    graph and a unit pointing at a venv that no longer existed."""

    def test_removes_unit_file_and_launcher_symlinks_only(self, tmp_path, monkeypatch):
        unit_dir = tmp_path / "systemd"
        unit_dir.mkdir()
        (unit_dir / nmcore.EPISODE_INDEX_UNIT).write_text("[Unit]", encoding="utf-8")
        ldir = tmp_path / "bin"
        ldir.mkdir()
        target = tmp_path / "checkout-bin" / "neptune-memory-mcp"
        target.parent.mkdir()
        target.write_text("#!/bin/sh", encoding="utf-8")
        (ldir / "neptune-memory-mcp").symlink_to(target)
        (ldir / "neptune-memory-capture").write_text("user's own binary", encoding="utf-8")
        calls = []
        monkeypatch.setattr(nmcore, "stop_supervisor", lambda gid: calls.append(gid) or {"ok": True, "stopped": True, "detail": "x"})

        class R:
            returncode = 0

        res = nmcore.teardown_host_sidecars(
            {"graph_id": "g-abc"}, launchers_dir=str(ldir), systemd_user_dir=str(unit_dir), run=lambda argv: R()
        )
        assert calls == ["g-abc"]
        assert res["ok"] is True
        assert res["unit"]["removed"] is True and not (unit_dir / nmcore.EPISODE_INDEX_UNIT).exists()
        assert res["launchers_removed"] == ["neptune-memory-mcp"]
        assert (ldir / "neptune-memory-capture").read_text(encoding="utf-8") == "user's own binary"
        assert target.exists(), "only the symlink goes; the checkout's file stays"

    def test_idempotent_when_nothing_is_there(self, tmp_path, monkeypatch):
        monkeypatch.setattr(nmcore, "stop_supervisor", lambda gid: {"ok": True, "stopped": False, "detail": "nothing"})

        class R:
            returncode = 1

        res = nmcore.teardown_host_sidecars(
            {"graph_id": "g-abc"}, launchers_dir=str(tmp_path / "nobin"), systemd_user_dir=str(tmp_path / "nounit"), run=lambda argv: R()
        )
        assert res["ok"] is True and res["launchers_removed"] == [] and res["unit"]["removed"] is False

    def test_no_graph_id_skips_the_supervisor(self, tmp_path, monkeypatch):
        monkeypatch.setattr(nmcore, "stop_supervisor", lambda gid: (_ for _ in ()).throw(AssertionError("must not be called")))
        res = nmcore.teardown_host_sidecars({}, launchers_dir=str(tmp_path), systemd_user_dir=str(tmp_path), run=lambda argv: None)
        assert res["supervisor"]["stopped"] is False





class TestTheSuiteSkipsWholesaleInTheCiImage:
    """Pins the gate in conftest: inside the Fargate image every test is
    skipped (one reason, visible in the report), on a dev host none is, and
    the force switch wins."""

    def _conftest(self):
        # The app suite's conftest by path (see _app_conftest): the bare
        # module name may be the repo's test/conftest.py in a mixed run.
        return conftest

    def test_dev_host_runs(self):
        assert self._conftest().ci_image_reason({}) == ""

    def test_shard_runner_and_image_markers_skip(self):
        c = self._conftest()
        assert "NM_SHARD_ID" in c.ci_image_reason({"NM_SHARD_ID": "nm-shard-8"})
        assert "NM_GIT_SHA" in c.ci_image_reason({"NM_GIT_SHA": "abc123"})

    def test_force_overrides(self):
        c = self._conftest()
        assert c.ci_image_reason({"NM_SHARD_ID": "nm-shard-8", "NM_KIROCREW_SUITE_FORCE": "1"}) == ""

    def test_the_skip_marks_only_this_suites_items(self, tmp_path):
        # The collection hook sees the whole session: a shard that also runs
        # other files must not have them skipped by this suite's conftest.
        c = self._conftest()
        here = Path(c.__file__).resolve().parent

        class _Item:
            def __init__(self, path):
                self.path = path

        assert c._in_this_suite(_Item(here / "test_x.py"))
        assert c._in_this_suite(_Item(here / "sub" / "test_y.py"))
        assert not c._in_this_suite(_Item(tmp_path / "test" / "test_150_telemetry_unit.py"))
        assert not c._in_this_suite(_Item(here.parent / "nmcore" / "x.py"))

    @staticmethod
    def _tree_edition(root: Path) -> str:
        """The edition of the tree at ``root``, as its own core reads it
        (``plugins.tree_edition``): ``"oss"`` for a public export."""
        from nmcore import edition as nm_edition

        return nm_edition._plugins_of(root).tree_edition(str(root))

    def test_markers_match_the_shard_runner_and_image(self):
        """The two names come from ci/fargate/run-shard.py and
        docker/build-nm-test-image.sh; a rename there must fail here.

        Both files are internal (``ci/**`` and ``docker/**`` in edition/PATHS),
        so a public export ships neither and has no Fargate image to match
        (T182): the case skips only in a tree whose edition is ``oss``. In
        the internal tree it always runs, and a missing file fails it."""
        root = Path(__file__).resolve().parents[3]
        edition = self._tree_edition(root)
        # The internal overlay's own marker file: where it exists, this tree
        # is the internal one and the skip below must never apply.
        assert not ((root / "edition" / "PATHS").is_file() and edition == "oss"), (
            "an internal tree read as oss would skip this case silently")
        if edition == "oss":
            pytest.skip("public export: the Fargate shard runner and test image "
                        "are internal (edition/PATHS ci/**, docker/**)")
        runner = (root / "ci" / "fargate" / "run-shard.py").read_text(encoding="utf-8")
        image = (root / "docker" / "build-nm-test-image.sh").read_text(encoding="utf-8")
        assert 'os.environ.get("NM_SHARD_ID"' in runner
        assert "ENV NM_GIT_SHA=" in image


class TestRunPersonAttribution:
    """_run must hand the CLI a login even when the hook env omits USER.

    KiroCrew's script-hook env allowlist drops USER/LOGNAME, so without this
    the capture CLI skipped Session -> Person attribution for every turn.
    """

    def _captured_env(self, monkeypatch, **env):
        for key in ("USER", "LOGNAME", "NEPTUNE_MEMORY_USER", "NEPTUNE_MEMORY_USER_LOGIN"):
            monkeypatch.delenv(key, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        seen = {}

        def fake_run(argv, **kwargs):
            seen.update(kwargs["env"])
            return subprocess.CompletedProcess(argv, 0, b"", b"")

        monkeypatch.setattr(nmcore.subprocess, "run", fake_run)
        nmcore._run(["true"], "", 1000, {})
        return seen

    def test_login_filled_when_user_env_absent(self, monkeypatch):
        monkeypatch.setattr(nmcore, "_os_login", lambda: "someone")
        env = self._captured_env(monkeypatch)
        assert env["NEPTUNE_MEMORY_USER_LOGIN"] == "someone"

    def test_existing_user_env_is_left_alone(self, monkeypatch):
        monkeypatch.setattr(nmcore, "_os_login", lambda: "someone")
        env = self._captured_env(monkeypatch, USER="real")
        assert "NEPTUNE_MEMORY_USER_LOGIN" not in env

    def test_no_login_means_no_variable(self, monkeypatch):
        monkeypatch.setattr(nmcore, "_os_login", lambda: "")
        env = self._captured_env(monkeypatch)
        assert "NEPTUNE_MEMORY_USER_LOGIN" not in env


# ============================================================================
# Tool-call capture — Pre/PostToolUse spool → ToolActions on the episode
# ============================================================================


class TestToolSpool:
    KEY = "slot:tools/1"

    def _bound_turn(self, excluded=False):
        nmcore.spool_prompt(self.KEY, "do it", "scope/S-0000aa11", excluded=excluded, tools=True)

    def test_pairs_post_with_its_pre_input(self, data_dir):
        self._bound_turn()
        nmcore.spool_tool_event(self.KEY, "pre", "shell", {"command": "ls"})
        nmcore.spool_tool_event(self.KEY, "pre", "read", {"path": "/x"})
        nmcore.spool_tool_event(self.KEY, "post", "shell", {"output": "a b"})
        nmcore.spool_tool_event(self.KEY, "post", "read", {"output": "text"})
        events = nmcore.take_tool_events(self.KEY)
        assert [(e["tool"], e["input"], e["output"]) for e in events] == [
            ("shell", {"command": "ls"}, {"output": "a b"}),
            ("read", {"path": "/x"}, {"output": "text"}),
        ]

    def test_repeated_tool_pairs_in_order(self, data_dir):
        self._bound_turn()
        for cmd in ("one", "two"):
            nmcore.spool_tool_event(self.KEY, "pre", "shell", {"command": cmd})
        nmcore.spool_tool_event(self.KEY, "post", "shell", {"output": "1"})
        nmcore.spool_tool_event(self.KEY, "post", "shell", {"output": "2"})
        events = nmcore.take_tool_events(self.KEY)
        assert [e["input"]["command"] for e in events] == ["one", "two"]

    def test_nameless_update_posts_fold_into_the_call(self, data_dir):
        """KiroCrew re-fires PostToolUse per output update; only the first is named."""
        self._bound_turn()
        nmcore.spool_tool_event(self.KEY, "pre", "Running: ls -la", {"command": "ls -la"})
        nmcore.spool_tool_event(self.KEY, "post", "ls -la", {"output": "a"})
        nmcore.spool_tool_event(self.KEY, "post", "", {"output": "b"})
        nmcore.spool_tool_event(self.KEY, "post", "", {"output": "a\nb"})
        nmcore.spool_tool_event(self.KEY, "post", "read", {"output": "text"})
        events = nmcore.take_tool_events(self.KEY)
        assert [(e["tool"], e["input"], e["output"]) for e in events] == [
            ("ls -la", {"command": "ls -la"}, {"output": "a\nb"}),
            ("read", {}, {"output": "text"}),
        ]

    def test_shell_pre_pairs_despite_running_prefix(self, data_dir):
        self._bound_turn()
        nmcore.spool_tool_event(self.KEY, "pre", "Running: echo hi", {"command": "echo hi"})
        nmcore.spool_tool_event(self.KEY, "post", "echo hi", {"output": "hi"})
        assert nmcore.take_tool_events(self.KEY)[0]["input"] == {"command": "echo hi"}

    def test_a_pre_breaks_a_nameless_run(self, data_dir):
        """A nameless post after a PreToolUse is a new call, not an update."""
        self._bound_turn()
        nmcore.spool_tool_event(self.KEY, "post", "ls", {"output": "1"})
        nmcore.spool_tool_event(self.KEY, "pre", "", {"x": 1})
        nmcore.spool_tool_event(self.KEY, "post", "", {"output": "2"})
        events = nmcore.take_tool_events(self.KEY)
        assert [e["output"]["output"] for e in events] == ["1", "2"]
        assert events[1]["input"] == {"x": 1}

    def test_a_call_without_post_is_dropped(self, data_dir):
        """A denied or cancelled call never completed — it is not a ToolAction."""
        self._bound_turn()
        nmcore.spool_tool_event(self.KEY, "pre", "shell", {"command": "rm"})
        assert nmcore.take_tool_events(self.KEY) == []

    def test_take_consumes(self, data_dir):
        self._bound_turn()
        nmcore.spool_tool_event(self.KEY, "post", "shell", {"output": "x"})
        assert len(nmcore.take_tool_events(self.KEY)) == 1
        assert nmcore.take_tool_events(self.KEY) == []

    def test_nothing_spooled_when_the_turn_is_not_captured(self, data_dir):
        assert not nmcore.spool_tool_event(self.KEY, "post", "shell", {"output": "x"})
        self._bound_turn(excluded=True)
        assert not nmcore.spool_tool_event(self.KEY, "post", "shell", {"output": "x"})
        assert nmcore.take_tool_events(self.KEY) == []

    def test_large_input_is_cut(self, data_dir):
        self._bound_turn()
        big = {"content": "x" * (nmcore.MAX_TOOL_INPUT_CHARS * 2)}
        nmcore.spool_tool_event(self.KEY, "pre", "write", big)
        nmcore.spool_tool_event(self.KEY, "post", "write", {"output": "ok"})
        inp = nmcore.take_tool_events(self.KEY)[0]["input"]
        assert inp["truncated"] is True
        assert len(inp["text"]) == nmcore.MAX_TOOL_INPUT_CHARS

    def test_spool_file_is_owner_only(self, data_dir):
        self._bound_turn()
        nmcore.spool_tool_event(self.KEY, "post", "shell", {"output": "x"})
        mode = nmcore._tool_spool_path(self.KEY).stat().st_mode & 0o777
        assert mode == 0o600


class TestCaptureSendsToolEvents:
    def _spy(self, monkeypatch, stdout=""):
        seen: dict = {}

        def fake_run(argv, stdin_text, timeout_ms, cfg):
            seen["doc"] = json.loads(stdin_text)
            return 0, stdout, ""

        monkeypatch.setattr(nmcore, "_run", fake_run)
        monkeypatch.setattr(nmcore, "which_cli", lambda n: f"/fake/{n}")
        return seen

    def test_tool_events_and_names_are_sent(self, data_dir, monkeypatch):
        seen = self._spy(monkeypatch)
        events = [{"tool": "shell", "input": {}, "output": {}, "ts": 1},
                  {"tool": "read", "input": {}, "output": {}, "ts": 2},
                  {"tool": "shell", "input": {}, "output": {}, "ts": 3}]
        assert nmcore.capture_episode(
            scope_id="scope/S-0000aa11", prompt="p", response="r",
            session_key="slot:a/1", cwd="", tool_events=events)
        assert seen["doc"]["tool_events"] == events
        assert seen["doc"]["tools_used"] == ["shell", "read"]

    def test_no_tool_events_key_when_none(self, data_dir, monkeypatch):
        seen = self._spy(monkeypatch)
        nmcore.capture_episode(scope_id="scope/S-0000aa11", prompt="p", response="r",
                               session_key="slot:a/1", cwd="")
        assert "tool_events" not in seen["doc"]

    def test_tool_action_failure_is_logged_not_fatal(self, data_dir, monkeypatch):
        self._spy(monkeypatch, stdout=json.dumps(
            {"episode_id": "e", "tool_actions": 0, "tool_actions_error": "boom"}))
        assert nmcore.capture_episode(
            scope_id="scope/S-0000aa11", prompt="p", response="r",
            session_key="slot:a/1", cwd="",
            tool_events=[{"tool": "shell", "input": {}, "output": {}}])
        assert "tool_actions failed" in (data_dir / "nm-kirocrew.log").read_text()


class TestToolHookEntrypoint:
    def test_bound_turn_spools_through_the_hook(self, data_dir):
        key = "slot:th/1"
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS, "sessions": {key: "scope/S-0000aa11"}})
        assert nmcore.save_config({**nmcore.load_config(), "capture_tool_actions": True})
        _fire({"hook_event_name": "UserPromptSubmit", "prompt": "hi",
               "parent_session_key": key}, data_dir)
        for payload in (
            {"hook_event_name": "PreToolUse", "tool_name": "shell",
             "tool_input": {"command": "ls"}, "parent_session_key": key},
            {"hook_event_name": "PostToolUse", "tool_name": "shell",
             "tool_response": {"output": "a"}, "parent_session_key": key},
        ):
            r = _fire(payload, data_dir)
            assert r.returncode == 0
            assert r.stdout == b""  # PreToolUse stdout is a hook decision
        events = nmcore.take_tool_events(key)
        assert events[0]["input"] == {"command": "ls"}
        assert events[0]["output"] == {"output": "a"}

    def test_unbound_tool_calls_write_nothing(self, data_dir):
        key = "slot:th/2"
        _fire({"hook_event_name": "PostToolUse", "tool_name": "shell",
               "tool_response": {"output": "a"}, "parent_session_key": key}, data_dir)
        assert not nmcore._tool_spool_path(key).exists()

    def test_stop_drains_the_tool_spool_even_when_not_capturing(self, data_dir):
        """A turn that is not captured must not leave its calls for the next one."""
        key = "slot:th/3"
        nmcore.spool_prompt(key, "p", "scope/S-0000aa11", excluded=False, tools=True)
        nmcore.spool_tool_event(key, "post", "shell", {"output": "x"})
        nmcore.take_prompt(key)  # prompt half gone → Stop takes the silent path
        _fire({"hook_event_name": "Stop", "assistant_text": "r",
               "parent_session_key": key}, data_dir)
        assert not nmcore._tool_spool_path(key).exists()


# ============================================================================
# Folder from KiroCrew's transcript — chats the dashboard never showed us
# ============================================================================


def _transcript(session_key: str, first_line) -> Path:
    """Write a KiroCrew transcript whose first line is *first_line*."""
    d = nmcore.kirocrew_config_dir() / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    path = d / (nmcore._TRANSCRIPT_STEM_RE.sub("_", session_key) + ".jsonl")
    head = first_line if isinstance(first_line, (str, bytes)) else json.dumps(first_line)
    body = head.encode() if isinstance(head, str) else head
    path.write_bytes(body + b"\n" + json.dumps({"role": "user", "text": "hi"}).encode() + b"\n")
    return path


def _folders(rows) -> None:
    d = nmcore.kirocrew_config_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / "folders.json").write_text(json.dumps(rows))


class TestFolderFromTranscript:
    """A Bot's own chat never reaches the dashboard chip, so its folder is read
    from KiroCrew's transcript metadata."""

    KEY = "dashboard:chat-1-1000"

    def _bind_folder(self):
        nmcore.save_bindings({**nmcore.DEFAULT_BINDINGS,
                              "folders": {"f0000folder1": "scope/S-0000f00acafe"}})

    def test_an_unseen_chat_resolves_through_its_transcript(self, data_dir):
        self._bind_folder()
        _folders([{"id": "f0000folder1", "name": "Bot"}])
        _transcript(self.KEY, {"_type": "metadata", "folder_id": "f0000folder1"})
        why = nmcore.explain_scope(self.KEY)
        assert why["scope_id"] == "scope/S-0000f00acafe"
        assert why["source"] == "folder"
        assert why["detail"] == "Bot"

    def test_the_answer_is_recorded_so_later_turns_hit_the_map(self, data_dir):
        _folders([{"id": "f0000folder1", "name": "Bot"}])
        _transcript(self.KEY, {"_type": "metadata", "folder_id": "f0000folder1"})
        nmcore.session_folder(self.KEY)
        m = nmcore.read_json(data_dir / "session-folder.json", {})
        assert m[self.KEY]["folder_id"] == "f0000folder1"

    def test_the_dashboards_record_wins_over_the_transcript(self, data_dir):
        nmcore.remember_session_context(self.KEY, "folder-new")
        _transcript(self.KEY, {"_type": "metadata", "folder_id": "folder-old"})
        assert nmcore.session_folder(self.KEY)["folder_id"] == "folder-new"

    def test_a_top_level_chat_is_in_no_folder_and_records_nothing(self, data_dir):
        _transcript(self.KEY, {"_type": "metadata", "folder_id": ""})
        assert nmcore.transcript_folder(self.KEY) == ""
        assert nmcore.session_folder(self.KEY)["folder_id"] == ""
        assert not (data_dir / "session-folder.json").exists()

    @pytest.mark.parametrize("first_line", [
        b"\xff\xfe not utf-8",
        "{not json",
        {"role": "user", "text": "no metadata line"},
        {"_type": "metadata", "folder_id": 42},
        ["a", "list"],
    ])
    def test_an_unreadable_transcript_reads_as_unknown(self, data_dir, first_line):
        _transcript(self.KEY, first_line)
        assert nmcore.transcript_folder(self.KEY) is None
        assert nmcore.session_folder(self.KEY)["folder_id"] == ""

    def test_no_transcript_reads_as_unknown(self, data_dir):
        assert nmcore.transcript_folder(self.KEY) is None

    def test_an_unresolved_folder_name_is_not_recorded(self, data_dir):
        """folders.json unreadable or missing the row: the folder still
        applies this turn, but nothing is cached, so the name is picked up
        on a later turn instead of staying empty in the map."""
        _transcript(self.KEY, {"_type": "metadata", "folder_id": "f0000folder1"})
        got = nmcore.session_folder(self.KEY)
        assert got == {"folder_id": "f0000folder1", "folder_name": ""}
        assert not (data_dir / "session-folder.json").exists()
        _folders([{"id": "f0000folder1", "name": "Bot"}])
        assert nmcore.session_folder(self.KEY)["folder_name"] == "Bot"
        m = nmcore.read_json(data_dir / "session-folder.json", {})
        assert m[self.KEY] == {"folder_id": "f0000folder1", "folder_name": "Bot"}

    def test_a_sweep_with_a_preloaded_map_reads_no_transcript(self, data_dir):
        _transcript(self.KEY, {"_type": "metadata", "folder_id": "f0000folder1"})
        assert nmcore.session_folder(self.KEY, {})["folder_id"] == ""
        assert not (data_dir / "session-folder.json").exists()

    def test_a_folder_name_that_cannot_be_read_is_empty(self, data_dir):
        assert nmcore.kirocrew_folder_name("f0000folder1") == ""
        _folders({"not": "a list"})
        assert nmcore.kirocrew_folder_name("f0000folder1") == ""
        _folders([{"id": "other", "name": "X"}, "junk"])
        assert nmcore.kirocrew_folder_name("f0000folder1") == ""

    def test_folder_unknown_needs_a_folder_binding(self, data_dir):
        assert not nmcore.folder_unknown(self.KEY)
        self._bind_folder()
        assert nmcore.folder_unknown(self.KEY)
        _transcript(self.KEY, {"_type": "metadata", "folder_id": ""})
        assert not nmcore.folder_unknown(self.KEY), "top level is a known folder"

    def test_the_hook_logs_a_skipped_chat_whose_folder_is_unknown(self, data_dir):
        self._bind_folder()
        r = _fire({"hook_event_name": "UserPromptSubmit", "prompt": "hi",
                   "parent_session_key": self.KEY}, data_dir)
        assert r.returncode == 0 and r.stdout == b""
        log = (data_dir / "nm-kirocrew.log").read_text()
        assert f"session={self.KEY} scope=unbound reason=folder-unknown" in log

    def test_the_hook_stays_silent_without_folder_bindings(self, data_dir):
        _fire({"hook_event_name": "UserPromptSubmit", "prompt": "hi",
               "parent_session_key": self.KEY}, data_dir)
        log_path = data_dir / "nm-kirocrew.log"
        assert not log_path.exists() or "folder-unknown" not in log_path.read_text()

    def test_doctor_reads_a_bounded_number_of_transcripts(self, data_dir, monkeypatch):
        """doctor() runs on a UI poll: at most _FOLDER_CHECK_MAX_READS
        transcripts are read, and the row says how many were checked."""
        self._bind_folder()
        monkeypatch.setattr(nmcore, "_FOLDER_CHECK_MAX_READS", 3)
        cfg_dir = nmcore.kirocrew_config_dir()
        cfg_dir.mkdir(parents=True, exist_ok=True)
        keys = [f"dashboard:chat-1-{i}" for i in range(10)]
        (cfg_dir / "session_map.json").write_text(json.dumps({k: {"sid": k} for k in keys}))
        reads = []
        real = nmcore.transcript_folder
        monkeypatch.setattr(nmcore, "transcript_folder", lambda k: reads.append(k) or real(k))
        row = nmcore._folder_resolution_check(nmcore.load_bindings())
        assert len(reads) == 3
        assert row["ok"] is True
        assert row["detail"].startswith("3 of 10 live chats have an unknown folder")
        assert "checked 3 of 10 chats the dashboard never saw" in row["detail"]

    def test_doctor_counts_live_chats_with_an_unknown_folder(self, data_dir):
        self._bind_folder()
        cfg_dir = nmcore.kirocrew_config_dir()
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "session_map.json").write_text(json.dumps({
            self.KEY: {"sid": "x"},
            "dashboard:chat-1-1": {"sid": "y"},
            "slack:123": {"sid": "z"},
        }))
        _transcript("dashboard:chat-1-1", {"_type": "metadata", "folder_id": ""})
        row = nmcore._folder_resolution_check(nmcore.load_bindings())
        assert row["ok"] is True
        assert row["detail"].startswith("1 of 2 live chats have an unknown folder")
        assert self.KEY in row["detail"]
