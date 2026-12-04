# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One crash classifier, unit tier (backfill v2).

U tier: no graph, no AWS, no environment changes. The module under test is
pure (neptune_memory/backfill/verdict.py); the worker plane and the
ProcedureRun / TaskAwait replies are wired to it.

The rule that the TLA+ crash model is wired to this classifier, and the check
of the model-run evidence, are not here: the model files and the evidence
checker are not in this repository.
"""
import inspect
import json
import logging
import re
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TEST_DIR.parent))

from neptune_memory import ia_schema  # noqa: E402
from neptune_memory import vocab as V  # noqa: E402
from neptune_memory.backfill import verdict as vd  # noqa: E402
from neptune_memory.backfill.verdict import Observation as Obs  # noqa: E402

# Lower than the tree this was ported from: its 35 cases that check model-checking evidence for
# the formal (TLA+) model are gone; that model is not in this repository.
MIN_COLLECTED = 84

WL, CE, SL, TO, RF = (vd.WORKER_LOOP_LOST, vd.CHILD_EXIT, vd.SLOT_LOST,
                      vd.OBSERVED_TIMEOUT, vd.REFUSAL)

# The supervisor crash table, one case per row → (status, class).
ROWS = [
    ("row01_no_pid", Obs(WL, "no-pid"), "blocked", "lost"),
    ("row02_loop_dead", Obs(WL, "loop-dead"), "blocked", "lost"),
    ("row03_pre_break", Obs(SL, "pre-break"), "blocked", "lost"),
    ("row04_staging_recovered", Obs(SL, "staging-recovered"), "blocked", "lost"),
    ("row07_nonzero_transient", Obs(CE, "child-nonzero", exit_code=1, transient=True),
     "blocked", "transient"),
    ("row07_nonzero_plain", Obs(CE, "child-nonzero", exit_code=1), "blocked", None),
    ("row07_sigterm", Obs(CE, "child-nonzero", exit_code=-15), "blocked", None),
    # The stop rule covers every signal and the shutdown flag, and a missing
    # or zero exit code is a plain block.
    ("row07_sigkill_transient", Obs(CE, "child-nonzero", exit_code=-9, transient=True),
     "blocked", None),
    ("row07_sigint", Obs(CE, "child-nonzero", exit_code=-2), "blocked", None),
    ("row07_shutdown_transient",
     Obs(CE, "child-nonzero", exit_code=1, shutdown=True, transient=True), "blocked", None),
    ("row07_exit_none", Obs(CE, "child-nonzero"), "blocked", None),
    ("row07_exit_zero", Obs(CE, "child-nonzero", exit_code=0), "blocked", None),
    ("row07_auth_literal_4", Obs(CE, "child-nonzero", exit_code=4), "blocked", "auth"),
    ("row07_auth_during_shutdown", Obs(CE, "child-nonzero", exit_code=4, shutdown=True),
     "blocked", "auth"),
    ("row07_unkillable", Obs(CE, "child-unkillable"), "blocked", None),
    ("row07_transient_exhausted",
     Obs(CE, "child-nonzero", exit_code=1, transient=True, transient_exhausted=True),
     "blocked", None),
    ("row08_no_terminal_3x", Obs(CE, "no-terminal-3x", exit_code=0), "blocked", None),
    ("row10_shutdown", Obs(CE, "shutdown-between-attempts", shutdown=True), "blocked", None),
    ("row11_loop_exception", Obs(CE, "loop-exception"), "blocked", None),
    ("row12_finalize_nonterminal", Obs(CE, "finalize-nonterminal"), "blocked", None),
    ("row13_malformed_session", Obs(RF, "malformed-session"), "failed", "config"),
    ("row13_agent_config", Obs(RF, "agent-config"), "failed", "config"),
    ("row13_backend", Obs(RF, "backend-refused"), "failed", "config"),
    ("row13_session_io", Obs(RF, "session-io"), "blocked", None),
    ("row13_unresolved_assignee", Obs(RF, "unresolved-assignee"), "blocked", None),
    ("row15_pane_destroyed", Obs(SL, "pane-destroyed"), "blocked", "lost"),
    ("row15_session_ended", Obs(SL, "session-ended"), "blocked", "lost"),
    ("row15_live_timeout", Obs(TO, "live-timeout"), "blocked", "timeout"),
    # Pre-run refusals: the verdicts from before backfill v2, unchanged.
    ("row05_dependency_failed", Obs(RF, "dependency-failed"), "blocked", None),
    ("row06_named_no_session", Obs(RF, "named-no-session"), "blocked", None),
    ("row09_previous_pump", Obs(RF, "previous-pump-attached"), "blocked", None),
    ("row14_live_dispatch_failed", Obs(RF, "live-dispatch-failed"), "failed", None),
    ("row15_busy", Obs(RF, "slot-busy"), "blocked", None),
]


@pytest.mark.parametrize("obs,status,cls", [r[1:] for r in ROWS], ids=[r[0] for r in ROWS])
def test_classify_rows(obs, status, cls):
    v = vd.classify(obs)
    assert (v.status, v.cls) == (status, cls)
    assert v.resumable is (status == "blocked")
    assert v.reason


def test_exit_auth_is_the_executor_contract():
    """AuthExpired → exit 4. A symbolic comparison alone lets the
    constant drift."""
    assert vd.EXIT_AUTH == 4


def test_stop_reason_text():
    stopped = "the assistant process was stopped"
    for obs in (Obs(CE, "child-nonzero", exit_code=-9), Obs(CE, "child-nonzero", exit_code=-15),
                Obs(CE, "child-nonzero", exit_code=1, shutdown=True)):
        assert vd.classify(obs).reason == stopped
    assert vd.classify(Obs(CE, "child-nonzero", exit_code=1)).reason != stopped


@pytest.mark.parametrize("bad", ["4", 4.0, True], ids=["str", "float", "bool"])
def test_exit_code_type_refused(bad):
    with pytest.raises(TypeError, match="exit_code"):
        Obs(CE, "child-nonzero", exit_code=bad)


# One pinned reason per observer, the two staging rows apart, and the writer's detail kept as the suffix.
REASONS = {
    "no-pid": "the worker stopped before it recorded its process",
    "pre-break": "the worker stopped before its window was opened",
    "staging-recovered": "the worker stopped and its window was recovered",
    "loop-exception": "the worker hit an unexpected error",
    "agent-config": "the assistant's configuration was refused",
    "live-timeout": "the assistant made no progress before the time limit",
}


def test_reason_text_pinned():
    for event, reason in REASONS.items():
        observer = vd._EVENTS[event][0]
        assert vd.classify(Obs(observer, event)).reason == reason, event


def test_detail_is_the_reason_suffix():
    v = vd.classify(Obs(WL, "loop-dead", detail="out of memory at 14:02"))
    assert v.reason.endswith(": out of memory at 14:02")
    assert v.reason.startswith(vd._EVENTS["loop-dead"][3])
    assert vd.render_outcome(v, 1).endswith(": out of memory at 14:02")


def test_log_redaction_matches_a_secret_across_the_200_char_cut():
    """The malformed-pg warning logs at most 200 chars of the outcome. A
    secret that straddles that cut must be redacted whole first: the
    redactor matches only complete secrets, so truncating first would log
    the unmatched head."""
    key = "AKIA" + "ABCDEFGHIJKLMNOP"
    text = "x" * 189 + " " + key + " tail"  # key starts at char 190, cut at 200
    out = vd._redact(text)  # pylint: disable=protected-access
    assert "AKIA" not in out and "ABCDEF" not in out, out
    assert len(out) <= 200


def test_detail_is_redacted_before_the_outcome():
    """The classifier redacts ``detail`` itself, so no writer (worker-loop,
    supervisor, live_dispatch) has to remember to before ``memory:outcome`` is written."""
    key = "ksk_" + "AbCdEf0123456789"
    aws = "AKIA" + "ABCDEFGHIJKLMNOP"
    v = vd.classify(Obs(WL, "loop-dead", detail=f"log tail token {key} id {aws}"))
    out = vd.task_update_args(v, 1)["outcome"]
    assert key not in v.reason and aws not in v.reason
    assert key not in out and aws not in out
    assert "[REDACTED]" in out and out.startswith("[lost 1/3] ")
    assert v.reason.startswith(vd._EVENTS["loop-dead"][3] + ": log tail token ")


def test_live_timeout_ignores_progressed():
    """The live slot timeout is [timeout] either way; only the idle timeout
    splits on progress."""
    assert vd.classify(Obs(TO, "live-timeout", progressed=True)).cls == "timeout"


def test_render_count_clamped_to_cap():
    v = vd.classify(Obs(TO, "idle-timeout", progressed=True))
    assert vd.render_outcome(v, 5).startswith("[timeout-progress 3/3] ")
    assert vd.render_outcome(v, 2).startswith("[timeout-progress 2/3] ")


def test_pre_run_rows_are_exactly_the_refusals():
    """The pre-run set the worker wiring skips is the five refusals below;
    every other event is post-run and every table event is in one set."""
    assert vd.PRE_RUN_EVENTS == {"dependency-failed", "named-no-session",
                                 "previous-pump-attached", "live-dispatch-failed",
                                 "slot-busy"}
    assert vd.PRE_RUN_EVENTS.isdisjoint(vd.POST_RUN_EVENTS)
    assert vd.PRE_RUN_EVENTS | vd.POST_RUN_EVENTS == set(vd._EVENTS)


def test_unknown_event_or_wrong_observer_refused():
    with pytest.raises(ValueError, match="unknown event"):
        vd.classify(Obs(CE, "no-such-event"))
    with pytest.raises(ValueError, match="unknown observer"):
        vd.classify(Obs("nobody", "loop-dead"))
    with pytest.raises(ValueError, match="observed by"):
        vd.classify(Obs(CE, "loop-dead"))


def test_worker_loop_lost_equals_child_exit():
    lost = vd.classify(Obs(WL, "loop-dead"))
    child = vd.classify(Obs(CE, "child-nonzero", exit_code=-15))
    assert lost.status == child.status == "blocked"
    assert lost.resumable and child.resumable


def test_timeout_progress_vs_timeout():
    assert vd.classify(Obs(TO, "idle-timeout", progressed=True)).cls == "timeout-progress"
    assert vd.classify(Obs(TO, "idle-timeout", progressed=False)).cls == "timeout"


@pytest.mark.parametrize("cls", sorted(vd.REQUEUE_CLASSES))
def test_requeue_only_after_the_process_is_gone(cls):
    """Row 5: the worker side kills its own child at
    the deadline and the supervisor requeues only after the process is gone;
    a supervisor that cannot see the process (another machine) only marks the
    task lost. So requeue() refuses while the process may still run, and the
    caller must say which case it is (no default)."""
    assert vd.requeue(cls, 0, process_gone=True) is True
    assert vd.requeue(cls, 0, process_gone=False) is False
    with pytest.raises(TypeError):
        vd.requeue(cls, 0)  # pylint: disable=missing-kwoa


def test_timeout_retry_cap():
    v = vd.classify(Obs(TO, "idle-timeout"))
    g0 = 5
    n = vd.attempts_without_progress(g0 + 3, g0)
    assert n == 3
    assert vd.requeue(v.cls, n, process_gone=True) is False
    assert vd.human_step(v, n)
    assert vd.requeue(v.cls, 2, process_gone=True) is True and vd.human_step(v, 2) == ""


def test_timeout_progress_uncapped():
    """Progress is measured from the passes that covered units (one ``gen=``
    per progressing attempt), not from the attempt's own claim."""
    v = vd.classify(Obs(TO, "idle-timeout", progressed=True))
    # attempt 10, coverage increased on every attempt (passes gen 1..10)
    pg = vd.last_progress_gen("[running] host=h 9/9", range(1, 11), 1, 10)
    assert vd.requeue(v.cls, vd.attempts_without_progress(10, pg), process_gone=True) is True
    # no coverage increase on the last 3 attempts (passes gen 1..7)
    pg = vd.last_progress_gen("[running] host=h 7/9", range(1, 8), 1, 10)
    assert vd.attempts_without_progress(10, pg) == 3
    assert vd.requeue(v.cls, vd.attempts_without_progress(10, pg), process_gone=True) is False


def test_transient_cap_3():
    g0 = 7
    # Both heartbeat shapes (lease outcome); pg= in any other text is not
    # read.
    for outcome in ("[running] host=h pg=7 1/4",
                    "[running] host=h v=2 list 1/4 | 1/4 t0=2026-10-27T00:00:00Z pg=7 try=transient:1"):
        pg = vd.last_progress_gen(outcome, (), 1, g0 + 3)
        assert vd.requeue("transient", vd.attempts_without_progress(g0 + 3, pg), process_gone=True) is False
        pg = vd.last_progress_gen(outcome, (), 1, g0 + 2)
        assert vd.requeue("transient", vd.attempts_without_progress(g0 + 2, pg), process_gone=True) is True
    v = vd.classify(Obs(CE, "child-nonzero", exit_code=1, transient=True))
    assert vd.human_step(v, 3)


def test_attempt_count_from_dispatch_gen():
    assert vd.attempts_without_progress(9, 6) == 3
    assert vd.attempts_without_progress(6, 6) == 0
    v = vd.classify(Obs(WL, "loop-dead"))
    args = vd.task_update_args(v, vd.attempts_without_progress(8, 6))
    assert args["outcome"].startswith("[lost 2/3] ")
    assert set(args) == {"status", "outcome"}
    # "status" is the memory:status edge; the one property written is outcome.
    written = {V.MEMORY_OUTCOME}
    assert written <= ia_schema.allowed_properties(V.MEMORY_TASK)


def test_pg_overwrite_fails_safe(caplog):
    # heartbeat recorded pg=8; a foreign TaskUpdate(outcome="x") erases it →
    # fall back to the first claim (gen 5): every gen from the first claim on
    # counts, 5..9 = 5 attempts, so the count can only grow (the first
    # attempt counts as 1.)
    with_pg = vd.attempts_without_progress(9, vd.last_progress_gen("[running] host=h pg=8", (), 5, 9))
    erased = vd.attempts_without_progress(9, vd.last_progress_gen("x", (), 5, 9))
    assert (with_pg, erased) == (1, 5) and erased >= with_pg
    secret = "AKIA" + "ABCDEFGHIJKLMNOP"
    with caplog.at_level(logging.WARNING, logger=vd.__name__):
        for bad in (f"[running] host=h pg=zz {secret}", "[running] host=h pg=99"):
            pg = vd.last_progress_gen(bad, (), 5, 9)
            assert pg is None
            assert vd.attempts_without_progress(9, pg) == vd.CAP
            assert vd.requeue("lost", vd.attempts_without_progress(9, pg), process_gone=True) is False
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 2
    assert all(secret not in ln for ln in lines)


@pytest.mark.parametrize("outside", [
    "operator note pg=9",
    "[lost 2/3] the worker process was lost pg=9",
    "x\n[running] host=h pg=9",
    "[running] pg=9",
], ids=["note", "classifier_shape", "heartbeat_not_first", "no_host"])
def test_outside_pg_never_lowers_the_count(outside, caplog):
    """"an overwrite can only make the
    count larger". A ``pg=`` is read only from the executor's own heartbeat
    shape (``[running] host=<h> ...``); in any other outcome it is
    ignored, so an outside write carrying ``pg=<dispatch_gen>`` cannot reset
    the count to 0. First claim gen 7, dispatch_gen 9: the records give 3."""
    from_records = vd.attempts_without_progress(9, vd.last_progress_gen("x", (), 7, 9))
    assert from_records == 3
    with caplog.at_level(logging.WARNING, logger=vd.__name__):
        pg = vd.last_progress_gen(outside, (), 7, 9)
    assert pg == 6
    assert vd.attempts_without_progress(9, pg) == from_records
    assert vd.requeue("lost", vd.attempts_without_progress(9, pg), process_gone=True) is False
    assert not caplog.records  # not read at all, so not "malformed" either
    # the executor's own heartbeat is still trusted (progress in attempt 9)
    assert vd.attempts_without_progress(
        9, vd.last_progress_gen("[running] host=h pg=9", (), 7, 9)) == 0


def test_last_progress_gen_from_pass_lines():
    assert vd.last_progress_gen("[running] host=h 3/9", [4, 6, 6], 2, 9) == 6
    assert vd.attempts_without_progress(9, 6) == 3
    # no pass line, no pg=: the gen before the first claim
    assert vd.last_progress_gen("[running] host=h 0/9", [], 2, 9) == 1


def test_never_progressing_task_runs_3_attempts():
    """A task that never makes progress gets exactly 3 attempts ("[transient
    1/3]" after the first; after attempt 3 the unit is not requeued). First
    claim is gen 1, each Submit is one gen; attempt 4 never happens."""
    seen = []
    for dg in range(1, 4):
        n = vd.attempts_without_progress(dg, vd.last_progress_gen("[lost] x", [], 1, dg))
        seen.append((dg, n, vd.requeue("lost", n, process_gone=True)))
    assert seen == [(1, 1, True), (2, 2, True), (3, 3, False)]
    v = vd.classify(Obs(WL, "loop-dead"))
    assert vd.render_outcome(v, seen[0][1]).startswith("[lost 1/3] ")
    assert vd.render_outcome(v, seen[2][1]).startswith("[lost 3/3] ")
    assert vd.human_step(v, seen[2][1])
    # same bound when the first claim is not gen 1 (a task re-submitted later)
    n = vd.attempts_without_progress(7, vd.last_progress_gen("x", [], 5, 7))
    assert (n, vd.requeue("transient", n, process_gone=True)) == (3, False)
    n = vd.attempts_without_progress(6, vd.last_progress_gen("x", [], 5, 6))
    assert (n, vd.requeue("transient", n, process_gone=True)) == (2, True)


@pytest.mark.parametrize("pass_gens,first_claim", [
    ([12], 1),          # pass-line gen newer than dispatch_gen 9
    ([4, 10], 1),       # one stale line among good ones
    ([], 12),           # first-claim gen newer than dispatch_gen
], ids=["pass_newer", "pass_one_newer", "first_claim_newer"])
def test_own_gen_newer_than_dispatch_raises(pass_gens, first_claim):
    """The run's own records are not foreign
    text; a gen newer than dispatch_gen would count 0 forever (unbounded
    requeue), so it is malformed input and raises."""
    with pytest.raises(ValueError, match="newer than dispatch_gen"):
        vd.last_progress_gen("x", pass_gens, first_claim, 9)


@pytest.mark.parametrize("bad", ["abc", "\u00b2", 2.5, None, True, -1, 0, "0"],
                         ids=["word", "superscript", "float", "none", "bool", "negative",
                              "zero", "zero_str"])
def test_own_gen_malformed_raises(bad):
    with pytest.raises(ValueError, match="malformed"):
        vd.last_progress_gen("x", [bad], 1, 9)
    with pytest.raises(ValueError, match="malformed"):
        vd.last_progress_gen("x", [], bad, 9)


def test_own_gen_equal_to_dispatch_and_digit_string_accepted():
    # the current attempt's own pass line is the boundary, not an error
    assert vd.last_progress_gen("x", [9], 1, 9) == 9
    assert vd.attempts_without_progress(9, 9) == 0
    assert vd.last_progress_gen("x", ["7"], "3", 9) == 7
    # a superscript pg= (str.isdigit() is True for it) fails safe to the cap
    assert vd.last_progress_gen("[running] host=h pg=\u00b2", [], 1, 9) is None


def test_auth_exit4_attempts_excluded_from_cap():
    """Three [auth] attempts then one [lost] → count 1, requeue allowed. (The
    journaled-[auth] replay through _task_update_fenced is the executor's.)"""
    g0 = 10
    auth_gens = {g0 + 1, g0 + 2, g0 + 3}
    n = vd.attempts_without_progress(g0 + 4, g0, auth_gens)
    assert n == 1
    assert vd.requeue("lost", n, process_gone=True) is True
    assert vd.attempts_without_progress(g0 + 4, g0) == 4  # without the exclusion


def test_role_deadline_from_title():
    key = "code:github.com/example/pkg"
    assert vd.deadline_for(f"backfill-v2 work: {key}") == vd.idle_timeout_s("work")
    assert vd.deadline_for(f"backfill-v2 gate: {key}") == vd.idle_timeout_s("gate")
    for other in ("DECOMPOSE x", "backfill-v2work: k", "Backfill-v2 work: k",
                  "backfill-v2 report: k", "backfill-v2 work k", "", None):
        assert vd.deadline_for(other) is None
    assert list(inspect.signature(vd.deadline_for).parameters) == ["title"]
    assert vd.WALL_CAP_S == 24 * 3600  # the wall cap, read by the worker's deadline


def test_auth_expired_class():
    v = vd.classify(Obs(CE, "child-nonzero", exit_code=vd.EXIT_AUTH))
    assert (v.status, v.cls) == ("blocked", "auth")
    assert vd.requeue(v.cls, 0, process_gone=True) is False  # waits for the sign-in probe
    assert vd.render_outcome(v, 0).startswith("[auth] ")


def test_config_stays_failed():
    for event in ("malformed-session", "agent-config", "backend-refused"):
        v = vd.classify(Obs(RF, event))
        assert (v.status, v.resumable) == ("failed", False)
        assert vd.render_outcome(v, 0).startswith("[config] ")
        assert vd.requeue(v.cls, 0, process_gone=True) is False


def test_procedurerun_same_vocab():
    lost = vd.classify(Obs(WL, "loop-dead"))
    r = vd.run_reply(lost.status, vd.render_outcome(lost, 1), "daily-2026-10-25")
    assert r["resumable"] is True and r["class"] == "lost"
    assert "daily-2026-10-25" in r["remediation"]
    cfg = vd.classify(Obs(RF, "agent-config"))
    r = vd.run_reply(cfg.status, vd.render_outcome(cfg, 0), "daily-2026-10-25")
    assert r["resumable"] is False and r["class"] == "config"
    assert "new run_key" not in r["remediation"].lower()
    with pytest.raises(ValueError):
        vd.run_reply("active", "", None)


@pytest.mark.parametrize("outcome", [
    "Live dispatch failed",                      # live dispatch, no class
    "dependency cancelled: T-1",                 # cascade cancellation
    "the agent reported the task cannot be done",  # agent's own failed verdict
], ids=["row14", "cascade", "agent_failed"])
def test_unclassed_failed_reply_names_no_configuration(outcome):
    """Only [config] says "fix the configuration"; every other
    failed reply is permanent, never "new run_key"."""
    r = vd.run_reply("failed", outcome, "daily-1")
    assert r["resumable"] is False and r["class"] is None
    text = r["remediation"].lower()
    assert "configuration" not in text
    assert "new run_key" not in text
    assert "permanent" in text
    cfg = vd.run_reply("failed", "[config] the assistant's configuration was refused",
                       "daily-1")["remediation"]
    assert "fix the configuration" in cfg and cfg != r["remediation"]


def test_outcome_prefix_round_trip():
    for v, n in ((vd.classify(Obs(WL, "loop-dead")), 2),
                 (vd.classify(Obs(TO, "idle-timeout", progressed=True)), 0),
                 (vd.classify(Obs(CE, "child-nonzero", exit_code=1, transient=True)), 1)):
        cls, reason = vd.parse_outcome(vd.render_outcome(v, n))
        assert (cls, reason) == (v.cls, v.reason)
    plain = vd.classify(Obs(CE, "loop-exception"))
    assert vd.render_outcome(plain, 3) == plain.reason
    assert vd.parse_outcome("[note] hello") == (None, "[note] hello")
