# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Attempt telemetry (USI v10 design 3c, 'Attempt' row; T-PROV-07).

Every execution attempt of a dispatched task emits one EMF event,
``Tool=TaskAttempt``, ``Component=supervisor``, including claim aborts
(StagingPool_v1 AgentBusy / NoSlot / LockLost). Telemetry only: no graph
write, and no task text or other content -- only ids and bounded enums.

Best-effort (design v10.2, decision row 27): each event is emitted at the
behaviour it reports. There are no on-disk markers and no exactly-once
guarantee across crashes: a crash may lose or repeat one.

Emitters:
  - bin/worker-supervisor: anonymous ``launched``; ``launch_failed`` when the
    worker-loop cannot be started or a named task has no session; ``lock_lost``
    when a worker-loop died while holding a staging slot before the agent
    was engaged (phase_reap_staging).
  - neptune_memory/live_dispatch + bin/worker-loop (the supervisor's
    named-dispatch arm, the "Sup*" actions of StagingPool_v1): named
    ``launched`` (agent engaged), ``agent_busy``, ``no_slot``,
    ``launch_failed``.
"""

from __future__ import annotations

from typing import Any

EVENT_NAME = "TaskAttempt"

KIND_ANONYMOUS = "anonymous"
KIND_NAMED = "named"
KINDS = frozenset({KIND_ANONYMOUS, KIND_NAMED})

OUTCOME_LAUNCHED = "launched"
OUTCOME_AGENT_BUSY = "agent_busy"
OUTCOME_NO_SLOT = "no_slot"
OUTCOME_LOCK_LOST = "lock_lost"
OUTCOME_LAUNCH_FAILED = "launch_failed"
# tmux-dispatch-task exit 7 (features/v3-workspace-trust.md 6.2): workspace
# trust refused or kiro at its trust dialog. The task is set `failed` (needs a
# human), so unlike launch_failed it is never retried.
OUTCOME_TRUST_REFUSED = "trust_refused"
OUTCOMES = frozenset({OUTCOME_LAUNCHED, OUTCOME_AGENT_BUSY, OUTCOME_NO_SLOT,
                      OUTCOME_LOCK_LOST, OUTCOME_LAUNCH_FAILED,
                      OUTCOME_TRUST_REFUSED})


def _short(value: str | None) -> str | None:
    if not value:
        return None
    return value.rstrip("/").rsplit("/", 1)[-1]


def emit_attempt(task_id: str, kind: str, outcome: str,
                 run_session_id: str | None = None,
                 server_version: str | None = None) -> dict[str, Any] | None:
    """Emit one TaskAttempt EMF event. Never raises; returns the record or None."""
    try:
        from neptune_memory.telemetry import emit
    except Exception:
        return None
    try:
        if kind not in KINDS:
            kind = "unknown"
        if outcome not in OUTCOMES:
            outcome = "unknown"
        props: dict[str, Any] = {
            "task_id": _short(task_id) or "",
            "attempt_kind": kind,
            "attempt_outcome": outcome,
        }
        sid = _short(run_session_id)
        if sid:
            props["run_session_id"] = sid
        if server_version:
            props["server_version"] = server_version
        # agent_busy / no_slot are backpressure, not failures (worker-loop's
        # WorkerEnd reports busy as success); only these are errors.
        status = "error" if outcome in (OUTCOME_LAUNCH_FAILED, OUTCOME_LOCK_LOST,
                                        OUTCOME_TRUST_REFUSED) else "success"
        error_type = None if status == "success" else "other"
        return emit(EVENT_NAME, 0, status, error_type,
                    component="supervisor", properties=props)
    except Exception:
        return None


# Paths that cannot emit (best-effort):
# - the supervisor is SIGKILLed between Claim and launch: no event for that
#   attempt; the crash-recovery relaunch emits its own;
# - a named worker-loop is SIGKILLed after its attempt was engaged
#   (PHASE=active) and before it reads the dispatch rc: `launched` was
#   already emitted, the final outcome is lost.
# - a named worker-loop that dies before it holds a staging slot: no
#   ``lock_lost`` (phase_reap_staging emits only for a held slot);
# - a staging slot whose swap-back fails is reaped again next tick and may
#   emit ``lock_lost`` twice.
