# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 ``status --diagnose``: why a run is stuck, in plain words (design R27, §5.4).

Every source that waits for a person maps to one cause of the closed enum
:data:`CAUSES` (:func:`cause_of`): the requeue sweep's reason when it left
the step for a person, else the stopped step's outcome class; a final check
nothing picked up is ``never-queued``. Each line passes ``owner_text_ok``.
Causes that need the background worker's own records (``no-supervisor``,
``version-skew``, ``keepalive-broken``, ...) have lines here and are reached
by the app's Diagnose route and later slices.

@module neptune_memory.backfill.diagnose
"""
from __future__ import annotations

import re
from typing import Optional

#: The remedy every cause about the background worker ends with (design
#: O8-H1, O9-1; pinned by owner_text::test_cause_table_pinned).
RESTART = "Press Diagnose on the NeptuneMemory app page; it restarts the background worker."
#: Where a retried source's command is printed (the last line of the output).
RETRY_BELOW = "run the retry command below"
#: Where the command that starts the project's next run is printed: a source whose newest run finished without reading
#: every item, or was stopped by hand, has no stopped step to retry (a done
#: step cannot be started again); the next run reads what is not counted.
STEP_BELOW = "run the start command below"

#: cause id -> the owner line, with ``<source>``, ``<project>``, ``<reason>``,
#: ``<key>`` and ``<aws_profile>`` filled at print time. A line without
#: ``<source>`` is printed after ``<source>: `` when it is about a source.
CAUSES = {
    "worker-lost": ("<source> stopped because the program reading it on this computer was "
                    f"stopped before it finished. To start it again, {RETRY_BELOW}."),
    "claimed-elsewhere": ("<source> is being read by another run. To take it over, "
                          f"{RETRY_BELOW} on this computer."),
    "never-queued": ("A task that was ready to run was never queued. It is submitted again "
                     f"on its own; if it still waits, {RETRY_BELOW}."),
    "waiting-on-blocked": ("<source> is waiting on a step that stopped: <reason>. Fix the "
                           f"cause, then {RETRY_BELOW}."),
    "no-supervisor": f"Nothing is running the backfill's work on this computer. {RESTART}",
    "supervisor-degraded": ("The background worker on this computer is running but not "
                            f"making progress. {RESTART}"),
    "supervisor-credentials": ("The background worker cannot sign in. Sign in again to the "
                               "AWS profile <aws_profile> (for example aws sso login --profile "
                               "<aws_profile>), then press Diagnose on the NeptuneMemory app "
                               "page."),
    "keepalive-broken": ("The job that keeps the background worker running on this computer "
                         f"is missing. {RESTART}"),
    "version-skew": ("The background worker on this computer runs a different NeptuneMemory "
                     f"from the one this project needs. {RESTART}"),
    "timed-out": ("<source> ran for a long time without reading anything new and was "
                  f"stopped. If it keeps stopping, {RETRY_BELOW} once the cause is fixed."),
    "construal-pending": ("<source> has items the assistant has not finished reading yet; "
                          "the next run reads them."),
    "auth-expired": ("<source> is paused because a sign-in on this computer has expired. "
                     f"Sign in again, then {RETRY_BELOW}."),
    "reader-missing": ("<source> has no approved way to be read on this computer. Ask the "
                       "owner how it is read, then run the bootstrap again."),
    "history-rewritten": ("<source> is paused: the repository history was rewritten. Ask "
                          "the person who looks after the backfill to start it again from a "
                          "known point."),
    "not-permitted": ("<source> wasn't read: this computer's account is not allowed to use "
                      f"the language model. Ask for access, then {RETRY_BELOW}."),
    "legacy-run-on-v2-pin": ("an old nightly job on <where> is still syncing this project; "
                             "remove `nm-<key>-daily-sync` in <view>"),
    "run-outside-window": ("<source> belongs to a run that has gone on for too long, so "
                           "nothing in it is started again. The next step starts a new run."),
    "stalled": ("<source> has stopped several times without reading anything new. Once "
                f"the cause is fixed, {RETRY_BELOW}."),
    "needs-migration": ("This project needs to be moved to the new backfill first. Ask the "
                        "person who looks after the backfill to move it."),
    "consent-expired": ("The owner's go-ahead for this backfill has expired, so nothing in it "
                        "is started again. Start the backfill again from the project."),
    # Printed for every v2 project with no armed nm-<key>-sync job here (R43),
    # moved or bootstrapped on v2, so it names no move.
    "sync-not-armed": ("this project has no daily sync job switched on on this computer; run "
                       "'Enable scheduled sync for a project', or resume the job in the Schedule "
                       "view"),
    "torn-node": ("Some items from <source> could not be saved cleanly, so they were stopped "
                  "and nothing from them was counted. They stay stopped until the person who "
                  "looks after the backfill repairs them."),
    "construer-config": ("The assistant's settings on this computer could not be read, so the "
                         "backfill did not start it. Check ~/.kiro/settings/cli.json, then run "
                         "this again."),
    "construer-truncated": ("The assistant's answer for <n> items from <source> was cut off "
                            "twice, so nothing from them was saved. They will be tried again on "
                            "the next run; an item that keeps failing is skipped and named in "
                            "the report."),
    # The 11-16 run's "needs repair" source read
    # "Nothing is stuck". <reason> is :func:`repair_words`.
    # "may": a run reads the items not counted again (a malformed
    # record is not covered); a duplicate or overwritten node is not
    # repaired by a read (ops doc: no shipped repair), hence the ask below.
    "needs-repair": ("<source> needs a repair: <reason>. Reading it again may fix "
                     f"this; to do that now, {STEP_BELOW}. If this "
                     "line is still here after that run, ask the person who looks after the "
                     "backfill."),
    "revoked-run": ("<source>'s last run was stopped by hand, so nothing is reading it. To "
                    f"start a new run, {STEP_BELOW}."),
}

#: A repair counter (``status.REPAIR``) -> (one item, several items): what is
#: wrong with them, in plain words.
REPAIR_WORDS = {
    # Counted per saved record, not per item (coverage.py: one per torn
    # node, unreadable manifest, ...).
    "malformed": ("1 saved record that could not be read back",
                  "{n} saved records that could not be read back"),
    "duplicate_ids": ("1 record saved twice", "{n} records saved twice"),
    "clobbered_sources": ("1 record another run wrote over", "{n} records another run wrote over"),
    "unscoped_derived": ("1 record saved outside this project",
                         "{n} records saved outside this project"),
    "shrink_refused_unresolved": ("1 shorter list of items that was refused",
                                  "{n} shorter lists of items that were refused"),
    "unembedded": ("1 record that could not be made searchable",
                   "{n} records that could not be made searchable"),
}
#: The words when no counter is named (a row from an older status).
REPAIR_FALLBACK = "saved records that could not be checked"
#: The states a source can be in that need nobody: done, or still moving on
#: its own. Any other state is never "Nothing is stuck".
MOVING = frozenset({"done", "reading", "waiting", "not started"})

#: The requeue sweep's reason for leaving a step to a person -> cause.
_BY_WHY = {"auth": "auth-expired", "other-run": "claimed-elsewhere",
           "consent": "consent-expired", "over-budget": "run-outside-window",
           "crash": "worker-lost"}
#: A requeue class -> cause, for a stopped step the sweep did not decide on.
_BY_CLASS = {"lost": "worker-lost", "timeout": "timed-out", "timeout-progress": "timed-out",
             "transient": "stalled"}
_PLACEHOLDER = re.compile(r"<(source|project|reason|key|aws_profile|n|where|view)>")


def render(cause: str, **fields: str) -> str:
    """The owner line of ``cause`` with its placeholders filled; a line about
    a source that does not name it is prefixed ``<source>: ``."""
    text = CAUSES[cause]
    if "source" in fields and "<source>" not in text:
        text = "<source>: " + text
    return _PLACEHOLDER.sub(lambda m: str(fields.get(m.group(1), m.group(0))), text)


def legacy_line(key: str, job_host: Optional[str], this_host: Optional[str]) -> str:
    """The ``legacy-run-on-v2-pin`` line (design R27 v3.4, H5): "this
    computer" only when the job's host id is this computer's."""
    here = bool(job_host) and job_host == this_host
    return render("legacy-run-on-v2-pin", key=key,
                  where="this computer" if here else "another computer",
                  view="the Schedule view" if here else "that computer's Schedule view")


def sync_lines(key: str, environ=None) -> list:
    """(cause, None, owner line) for the project's scheduled jobs on this
    computer (R43, R27 H5): ``legacy-run-on-v2-pin`` while the tv8
    ``nm-<key>-daily-sync`` job is enabled, ``sync-not-armed`` while no enabled
    ``nm-<key>-sync`` job runs the scheduled step. None of them when the key is
    unknown or KiroCrew's job store cannot be read (``sync_job.jobs``)."""
    from neptune_memory.backfill import sync_job
    from neptune_memory.bootstrap_engine import PROJECT_KEY_RE
    if not (isinstance(key, str) and PROJECT_KEY_RE.match(key)):
        return []
    out = []
    if sync_job.legacy_enabled(key, environ):
        # The job is in this computer's own store, so it runs here.
        out.append(("legacy-run-on-v2-pin", None, legacy_line(key, "here", "here")))
    if sync_job.armed(key, environ) is False:
        out.append(("sync-not-armed", None, render("sync-not-armed")))
    return out


def _reason(outcome: str) -> str:
    from neptune_memory.backfill import verdict as V
    from neptune_memory.backfill.owner_text import owner_text_ok
    from neptune_memory.backfill.requeue import REASON_FALLBACK
    why = V.parse_outcome(outcome or "")[1].strip().rstrip(".")
    return why if why and owner_text_ok(why) else REASON_FALLBACK


def repair_words(counters: Optional[dict]) -> str:
    """The plain words for a ``needs repair`` row's repair counters."""
    from neptune_memory.backfill.owner_text import owner_text_ok
    got = []
    for name, (one, many) in REPAIR_WORDS.items():
        n = (counters or {}).get(name)
        if isinstance(n, int) and not isinstance(n, bool) and n > 0:
            got.append(one if n == 1 else many.format(n=n))
    tail = ", so some of its items do not count as read"
    text = "it has " + (" and ".join(got) if got else REPAIR_FALLBACK) + tail
    return text if owner_text_ok(text) else "it has " + REPAIR_FALLBACK + tail


def _names(outcome: str, owner_line: str) -> bool:
    """Whether ``outcome`` carries the first sentence of ``owner_line``, as
    the executor writes it (cut at its first ". ", the first letter in either
    case: ``executor.first_held`` lowers a plain first word)."""
    first = owner_line.split(". ", 1)[0].strip().rstrip(".")
    return bool(first) and first.lower() in outcome.lower()


def cause_of(row: dict, *, over_budget: bool = False) -> Optional[str]:
    """The cause of one ``status`` source row, or None when the source waits
    for nothing (done, reading, starting again on its own, switched off)."""
    state = row.get("state")
    if state == "gate waiting":
        return "never-queued"
    if state == "needs repair":
        return "needs-repair"
    if state == "revoked":
        return "revoked-run"
    if state != "blocked":
        return None
    if over_budget and not row.get("blocked_task"):
        return "run-outside-window"
    rq = row.get("requeue") or {}
    if rq.get("state") == "needs a person" and rq.get("why") in _BY_WHY:
        return _BY_WHY[rq["why"]]
    from neptune_memory.backfill import executor, fetch_proc, requeue, writer
    outcome = row.get("blocked_outcome") or ""
    k, cls = requeue.kind(row.get("blocked_status") or "blocked", outcome)
    reason = _reason(outcome)
    if k == "crash":
        return "worker-lost"
    if k in ("auth", "other-run"):
        return {"auth": "auth-expired", "other-run": "claimed-elsewhere"}[k]
    if k == "requeue":
        return "torn-node" if "torn-node" in outcome else _BY_CLASS.get(cls, "stalled")
    if _names(outcome, writer.DAMAGED_ITEM):
        # Review-2 M1: the executor words a torn (or untrusted) item as a
        # needs-a-person stop whose held item is writer.DAMAGED_ITEM
        # ("[config] 1 of N items need a person ...; the first is <key>: a
        # record of this item was left half written ..."); no repair exists.
        return "torn-node"
    if reason.startswith(executor.NOT_PERMITTED):
        return "not-permitted"
    if "history was rewritten" in reason or _names(outcome, fetch_proc.HISTORY_REWRITTEN):
        # fetch_proc's own words (review-2 M1); the first test also keeps a
        # shorter wording ("the repository history was rewritten").
        return "history-rewritten"
    if "cli.json" in outcome:
        return "construer-config"
    return "waiting-on-blocked"


def lines(rep, *, project: str, signin: bool = False, aws_profile: str = "default") -> list:
    """(cause, task, owner line) per stuck source of ``rep`` (a ``status.Report``),
    the project's own causes first."""
    out = []
    if rep.cause == "needs-migration":
        out.append(("needs-migration", None, render("needs-migration", project=project)))
    if signin and rep.verdict != "done":
        out.append(("supervisor-credentials", None,
                    render("supervisor-credentials", aws_profile=aws_profile)))
    for r in rep.sources:
        cause = cause_of(r, over_budget=rep.over_budget)
        if cause is None:
            continue
        task = r.get("blocked_task") or (r.get("gate_waiting") or {}).get("task")
        reason = repair_words(r.get("counters")) if cause == "needs-repair" \
            else _reason(r.get("blocked_outcome") or "")
        out.append((cause, task, render(cause, source=r["source_key"], project=project,
                                        reason=reason)))
    return out


def stalled_line(key: str, gap: str, item: Optional[str], log: Optional[str]) -> str:
    """A source still running whose last item finished long ago: how long, the item in hand and, when it passes the owner
    check, the attempt's last log line for that item."""
    from neptune_memory.backfill.owner_text import owner_text_ok
    line = f"{key} is still running, but no item has finished for {gap}"
    if item and owner_text_ok(item):
        line += f"; it is reading {item}"
    line += "."
    if item and log and owner_text_ok(item) and owner_text_ok(log):
        line += f" Its last log line for that item: {log}"
    return line


def counts_line(rep, stuck: int, *, project_cause: bool = False) -> str:
    """One line of counts over the enabled sources. "Nothing is stuck" only
    when every one is done or still moving on its own (:data:`MOVING`): a
    state with no cause line yet is counted as waiting for a person, never
    hidden."""
    rows = [r for r in rep.sources if r.get("verdict") != "off"]
    done = sum(1 for r in rows if r.get("verdict") == "done")
    if not stuck:
        stuck = sum(1 for r in rows if r.get("state") not in MOVING)
    if not stuck and project_cause:
        return f"{done} of {len(rows)} sources are done; the others wait for the step above."
    if not stuck:
        return (f"Nothing is stuck: {done} of {len(rows)} sources are done and the rest are "
                "still reading or start again on their own.")
    return (f"{stuck} of {len(rows)} sources need a person; {done} are done and "
            f"{len(rows) - done - stuck} are still reading.")
