# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Hook swap safety: findings from a code review.

- An older KiroCrew store without list_all/create/delete still gets hooks.
- A failed old-generation delete is reported, and the doctor counts our hooks
  per event (exactly one each).
- In-gateway removal never "succeeds" through a file the store overwrites.
- Two hook generations firing for one event: handled once; Stop claims the
  spools atomically.
- The real kiro_crew.hooks.ScriptHookStore, when importable, honours the
  contract the swap relies on (caller-minted id, list/delete).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

APP_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_ROOT))

import nmcore  # noqa: E402
from nmcore import wiring  # noqa: E402

HOOK = APP_ROOT / "bin" / "nm-kirocrew-hook"
SCRIPT = Path("/opt/nm/bin/nm-kirocrew-hook")
EVENTS = {"UserPromptSubmit", "Stop", "PreToolUse", "PostToolUse"}
KEY = "slot:swap/1"
SCOPE = "scope/S-0000aa11"


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    d = Path(os.path.realpath(tmp_path)) / "data"
    d.mkdir(parents=True)
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(d))
    monkeypatch.setenv("KIROCREW_HOME", str(tmp_path / "kc"))
    (tmp_path / "kc").mkdir()
    return d


def _fake_kiro_crew(monkeypatch, store, with_getter=True):
    mod = types.ModuleType("kiro_crew.hooks")
    if with_getter:
        mod.get_global_hook_store = lambda: store

    class ScriptHook(types.SimpleNamespace):
        @classmethod
        def from_dict(cls, d):
            return cls(**d)

    mod.ScriptHook = ScriptHook
    monkeypatch.setitem(sys.modules, "kiro_crew", types.ModuleType("kiro_crew"))
    monkeypatch.setitem(sys.modules, "kiro_crew.hooks", mod)


class _Store:
    def __init__(self, hooks=(), fail_delete=False, fail_list=False):
        self._h = {h.id: h for h in hooks}
        self.fail_delete = fail_delete
        self.fail_list = fail_list

    def list_all(self):
        if self.fail_list:
            raise RuntimeError("store busy")
        return list(self._h.values())

    def create(self, data):
        h = types.SimpleNamespace(**data)
        self._h[h.id] = h
        return h

    def delete(self, hook_id):
        if self.fail_delete:
            raise OSError("disk full")
        return self._h.pop(hook_id, None) is not None


def _ours(n=1, event="Stop"):
    return [types.SimpleNamespace(id=f"old{i}", name=f"NeptuneMemory · old {i}",
                                  event=event) for i in range(n)]


class TestOlderKiroCrew:
    def test_a_store_without_the_public_api_uses_the_legacy_reload(self, data_dir, tmp_path, monkeypatch):
        legacy = types.SimpleNamespace(_hooks={"x": "other"})  # no list_all/create/delete
        _fake_kiro_crew(monkeypatch, legacy)
        names = wiring.install_hooks(SCRIPT, data_dir)
        assert len(names) == 4
        doc = json.loads((tmp_path / "kc" / "hooks.json").read_text())
        assert {h["event"] for h in doc["hooks"]} == EVENTS
        assert {h.event for h in legacy._hooks.values()} == EVENTS  # reloaded live
        assert wiring.LAST_HOOK_ISSUE == ""

    def test_no_store_getter_writes_the_file_and_says_so(self, data_dir, tmp_path, monkeypatch):
        _fake_kiro_crew(monkeypatch, None, with_getter=False)
        assert len(wiring.install_hooks(SCRIPT, data_dir)) == 4
        assert (tmp_path / "kc" / "hooks.json").exists()
        assert "next gateway start" in wiring.LAST_HOOK_ISSUE


class TestStaleGenerationIsVisible:
    def test_a_failed_old_delete_is_reported(self, data_dir, monkeypatch):
        store = _Store(_ours(1), fail_delete=True)
        _fake_kiro_crew(monkeypatch, store)
        assert len(wiring.install_hooks(SCRIPT, data_dir)) == 4  # new gen is in
        assert "fire twice" in wiring.LAST_HOOK_ISSUE

    def test_doctor_counts_our_hooks_per_event(self, data_dir, monkeypatch):
        store = _Store()
        _fake_kiro_crew(monkeypatch, store)
        wiring.install_hooks(SCRIPT, data_dir)
        check = nmcore._script_hooks_check()
        assert check["ok"], check
        store.create({"id": "dup", "name": "NeptuneMemory · stale", "event": "Stop"})
        check = nmcore._script_hooks_check()
        assert not check["ok"] and "Stop=2" in check["detail"]

    def test_doctor_is_quiet_when_nothing_is_registered(self, data_dir, monkeypatch):
        _fake_kiro_crew(monkeypatch, _Store())
        assert nmcore._script_hooks_check()["ok"]


class TestInGatewayRemoval:
    def test_a_store_failure_is_returned_not_papered_over(self, data_dir, tmp_path, monkeypatch):
        store = _Store(_ours(2), fail_list=True)
        _fake_kiro_crew(monkeypatch, store)
        assert wiring.remove_hooks() == 0
        assert "removal failed" in wiring.LAST_HOOK_ISSUE
        assert not (tmp_path / "kc" / "hooks.json").exists()

    def test_partial_delete_failure_is_reported(self, data_dir, tmp_path, monkeypatch):
        store = _Store(_ours(2), fail_delete=True)
        _fake_kiro_crew(monkeypatch, store)
        assert wiring.remove_hooks() == 0
        assert "could not be removed" in wiring.LAST_HOOK_ISSUE
        assert not (tmp_path / "kc" / "hooks.json").exists()

    def test_a_none_returning_delete_counts_as_removed(self, data_dir, monkeypatch):
        # same contract as the swap -- only an explicit
        # False is a failed delete; a store whose delete returns None
        # succeeded and must not be reported as stuck.
        class _NoneDeleteStore(_Store):
            def delete(self, hook_id):
                self._h.pop(hook_id, None)
                return None

        store = _NoneDeleteStore(_ours(2))
        _fake_kiro_crew(monkeypatch, store)
        assert wiring.remove_hooks() == 2
        assert wiring.LAST_HOOK_ISSUE == ""
        assert store.list_all() == []

    def test_an_explicit_false_delete_is_still_a_failure(self, data_dir, monkeypatch):
        class _FalseDeleteStore(_Store):
            def delete(self, hook_id):
                return False

        _fake_kiro_crew(monkeypatch, _FalseDeleteStore(_ours(2)))
        assert wiring.remove_hooks() == 0
        assert "2 of our hooks could not be removed" in wiring.LAST_HOOK_ISSUE


class TestTwoGenerationsFireOnce:
    def test_each_install_stamps_a_generation(self, data_dir):
        a = wiring._hook_entries(SCRIPT, data_dir)
        b = wiring._hook_entries(SCRIPT, data_dir)
        gen = lambda e: e["command"].split("NM_KIROCREW_HOOK_GEN=")[1].split()[0]  # noqa: E731
        assert len({gen(e) for e in a}) == 1
        assert gen(a[0]) != gen(b[0])

    def test_claim_suppresses_only_the_other_generation(self, data_dir):
        p = '{"hook_event_name": "PostToolUse", "x": 1}'
        assert nmcore.claim_hook_event("posttool", p, generation="genA")
        assert not nmcore.claim_hook_event("posttool", p, generation="genB")  # duplicate
        assert nmcore.claim_hook_event("posttool", p, generation="genA")  # genuine repeat
        assert nmcore.claim_hook_event("posttool", '{"x": 2}', generation="genB")
        assert nmcore.claim_hook_event("posttool", p, generation="")  # pre-gen hooks

    def _run(self, data_dir, gen, payload):
        env = {**os.environ, "NM_KIROCREW_DATA_DIR": str(data_dir),
               "NM_KIROCREW_HOOK_GEN": gen}
        return subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload),
                              capture_output=True, text=True, env=env, timeout=60)

    def test_a_duplicate_post_tool_use_spools_once(self, data_dir):
        nmcore.spool_prompt(KEY, "turn", SCOPE, tools=True)
        payload = {"hook_event_name": "PostToolUse", "session_key": KEY,
                   "tool_name": "ls", "tool_response": {"output": "a"}}
        for gen in ("genA", "genB"):
            self._run(data_dir, gen, payload)
        path = nmcore._tool_spool_path(KEY)
        lines = path.read_text().splitlines() if path.exists() else []
        assert len(lines) == 1, lines

    def test_only_one_of_two_stops_gets_the_spools(self, data_dir):
        nmcore.spool_prompt(KEY, "turn", SCOPE, tools=True)
        assert nmcore.spool_tool_event(KEY, "post", "ls", {"stdout": "a"})
        first = nmcore.take_tool_events(KEY), nmcore.take_prompt(KEY)
        second = nmcore.take_tool_events(KEY), nmcore.take_prompt(KEY)
        assert first[0] and first[1]
        assert second == ([], {})

    def test_a_claimed_spool_leaves_no_files(self, data_dir):
        nmcore.spool_prompt(KEY, "turn", SCOPE, tools=True)
        nmcore.spool_tool_event(KEY, "post", "ls", {"stdout": "a"})
        nmcore.take_tool_events(KEY)
        nmcore.take_prompt(KEY)
        spool = nmcore._spool_path(KEY).parent
        assert not [p for p in spool.iterdir() if ".claim-" in p.name]


class TestRealScriptHookStoreContract:
    """Against the real store when KiroCrew is importable (e.g. Fargate 8b)."""

    @pytest.fixture()
    def real(self, tmp_path):
        hooks = pytest.importorskip("kiro_crew.hooks")
        if not hasattr(hooks, "ScriptHookStore"):
            pytest.skip("no ScriptHookStore")
        return hooks.ScriptHookStore(config_dir=tmp_path / "kcfg")

    def test_the_swap_contract_holds(self, real, data_dir):
        entries = wiring._hook_entries(SCRIPT, data_dir)
        assert wiring._replace_ours_in_store(real, entries)
        ours = [h for h in real.list_all() if wiring._is_ours(h.name)]
        assert {h.id for h in ours} == {e["id"] for e in entries}  # caller-minted id kept
        assert {h.event for h in ours} == EVENTS
        assert all(h.enabled for h in ours)
        again = wiring._hook_entries(SCRIPT, data_dir)
        assert wiring._replace_ours_in_store(real, again)
        ours = [h for h in real.list_all() if wiring._is_ours(h.name)]
        assert {h.id for h in ours} == {e["id"] for e in again}
