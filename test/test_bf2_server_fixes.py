# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 server fixes, unit tier -- test plan rows 12.1, 12.2, 12.7, 12.8, 12.10.

Row 12.4b's cases live with that row's own tests.
"""
import json
import os
import re
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TEST_DIR))
sys.path.insert(0, str(TEST_DIR.parent))

_SAVED = {k: os.environ.get(k) for k in ("NEPTUNE_GRAPH_ID", "NEPTUNE_ANALYTICS_ENDPOINT_URL")}
os.environ.setdefault("NEPTUNE_GRAPH_ID", "local")
# Unreachable local endpoint: nothing here may talk to a graph.
os.environ.setdefault("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:1")
import neptune_memory.server as server  # noqa: E402
from neptune_memory import vocab as V  # noqa: E402
for _k, _v in _SAVED.items():
    if _v is None:
        os.environ.pop(_k, None)
    else:
        os.environ[_k] = _v

# Floor: 78, the cases of rows 12.10, 12.1, 12.2, 12.7 and 12.8 (R23 and the one
# bounded read per poll, row 27); later cases are not counted in the floor.
MIN_COLLECTED = 78

QUEUE_FULL_RE = re.compile(r"(?i)queue (is )?full|could not (be )?queued")
NO_SUPERVISOR_RE = re.compile(r"(?i)no worker supervisor")
TAIL = "SENTINEL-BODY-TAIL-7f3a"
PID = "PR-0000aaaa"
SCOPE = "S-0000bbbb"


@pytest.fixture(autouse=True)
def _no_graph(monkeypatch):
    """Ids resolve against a fake local graph; the task-label probe (a graph
    read) is replaced by its static form."""
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")
    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:1")
    monkeypatch.setattr(server, "_task_label_match",
                        lambda var="t": f"{var}:`{V.MEMORY_TASK}`")


# ── telemetry id regex (12.10) ──────────────────────────────────────────

@pytest.mark.parametrize("value", [
    "T-0000ef123456", "task/T-0000ef123456", "https://g.example/task/T-0000ef123456",
    "T-0000ef12"])
def test_bare_task_id_accepts_8_and_12_hex(value):
    assert server._bare_task_id(value) == value.rsplit("/", 1)[-1]


@pytest.mark.parametrize("value", [
    "T-0000ef123", "T-0000ef1234", "T-0000ef12345", "T-0000ef1234567",
    "task/T-0000ef1234567", "T-0000EF123456"])
def test_bare_task_id_rejects_other_widths(value):
    assert server._bare_task_id(value) is None


# ── _decompose fakes ────────────────────────────────────────────────────

class _Decompose:
    """Fakes for every graph call _decompose makes; records what it stored."""

    def __init__(self, monkeypatch, *, body, source="", abstract="ABSTRACT",
                 template_version=None, constraints=(), s3_body=None,
                 submit=None, file_present=True, status_after=V.STATUS_BACKLOG):
        self.stored = []
        self.fetched = []
        self.submitted = []

        def q(cypher, params=None):
            if "AS abstract" in cypher:
                return [{"title": "Proc", "abstract": abstract}]
            if "AS body" in cypher:
                return [{"body": body, "source": source, "template_version": template_version}]
            if V.MEMORY_CONSTRAINT in cypher:
                return [dict(c) for c in constraints]
            if V.MEMORY_DECISION in cypher:
                return []
            if "AS status" in cypher:
                return [{"status": status_after}]
            raise AssertionError(f"unexpected read: {cypher[:80]}")

        def fetch(src, holder, key="body"):
            self.fetched.append(src)
            if s3_body is not None:
                holder[key] = s3_body

        def store(doc, validate=True):
            self.stored.append(doc)
            return {"id": "https://g.example/task/T-0000cccc"}

        def sub(task_id, echo=False, validate=True):
            self.submitted.append(task_id)
            return json.dumps(submit if submit is not None else
                              {"status": "submitted", "task_id": task_id, "dispatch_gen": 1})

        monkeypatch.setattr(server, "_query_read", q)
        monkeypatch.setattr(server, "_fetch_version_body", fetch)
        monkeypatch.setattr(server, "_store_jsonld", store)
        monkeypatch.setattr(server, "_set_status", lambda *a, **k: None)
        monkeypatch.setattr(server, "_resolve_walk_scopes", lambda s, w: [s])
        monkeypatch.setattr(server, "Submit", sub)
        monkeypatch.setattr(server, "_dispatch_file_present", lambda iri, gen: file_present, raising=False)

    def run(self, inputs=None):
        return json.loads(server._decompose(PID, SCOPE, inputs=inputs))

    @property
    def description(self):
        assert self.stored, "no DECOMPOSE task was stored"
        return self.stored[-1]["dcterms:description"]


# ── R7: full body (12.1) ────────────────────────────────────────────────

def test_decompose_fetches_s3_body_although_abstract_is_local(monkeypatch):
    full = "x" * 5000 + TAIL
    f = _Decompose(monkeypatch, body="ABSTRACT", source="s3://neptune-memory-local/overflow/k",
                   s3_body=full)
    r = f.run()
    assert "error" not in r, r
    assert f.fetched == ["s3://neptune-memory-local/overflow/k"]
    assert full in f.description, "DECOMPOSE description lacks the S3 body"


def test_decompose_signature_read_from_s3_body(monkeypatch):
    head = "Parameters:\n  p_head  String  optional  head\n"
    full = head + "".join("  filler\n" for _ in range(700)) + "  p_tail  String  required  tail\n"
    f = _Decompose(monkeypatch, body=head, abstract=head,
                   source="s3://neptune-memory-local/overflow/k", s3_body=full)
    r = f.run(inputs={"p_tail": "x"})
    assert "error" not in r, r


def test_decompose_non_s3_source_not_fetched(monkeypatch):
    f = _Decompose(monkeypatch, body="LOCAL BODY", source="https://example.com/doc")
    f.run()
    assert f.fetched == []
    assert "LOCAL BODY" in f.description


@pytest.mark.parametrize("s3_body", [None, ""], ids=["unreadable", "empty"])
def test_decompose_failed_fetch_fails_the_run(monkeypatch, s3_body):
    """An unreadable S3 body fails the run with an
    error naming the key; the abstract is never decomposed in its place and
    no DECOMPOSE task is written. An empty object counts as unreadable: only
    bodies over 4 KB are tiered, so an empty one is never the real text, and
    accepting it would fall back to the abstract."""
    src = "s3://neptune-memory-local/overflow/PR-0000aaaa_v_3"
    f = _Decompose(monkeypatch, body="ABSTRACT TEXT", source=src, s3_body=s3_body)
    r = f.run()
    assert src in r.get("error", ""), r
    assert f.stored == [] and f.submitted == [], (f.stored, f.submitted)


def test_procedurerun_releases_claim_when_body_unreadable(monkeypatch):
    released = _procedure_run_fakes(monkeypatch, {
        "error": "The full procedure text could not be read from s3://b/k, so the run "
                 "was not started.", "body_source": "s3://b/k"})
    r = json.loads(server.ProcedureRun(PID, SCOPE, run_key="k"))
    assert len(released) == 1 and "s3://b/k" in r["error"], (released, r)


# ── R8: Submit surfaced (12.2) ──────────────────────────────────────────

def test_decompose_queue_full_is_error(monkeypatch):
    f = _Decompose(monkeypatch, body="b", submit={"error": "queue_full", "message": "x"})
    r = f.run()
    assert QUEUE_FULL_RE.search(r.get("error", "")), r
    assert r.get("status") != "submitted", r
    assert r["task_id"].endswith("T-0000cccc")


def test_decompose_submitted_without_file_is_error(monkeypatch):
    f = _Decompose(monkeypatch, body="b", file_present=False)
    r = f.run()
    assert QUEUE_FULL_RE.search(r.get("error", "")) or "not queued" in r.get("error", ""), r
    assert r.get("status") != "submitted", r


def test_decompose_claimed_without_file_counts_submitted(monkeypatch):
    # The supervisor claimed it between the enqueue and the check.
    f = _Decompose(monkeypatch, body="b", file_present=False, status_after=V.STATUS_ACTIVE)
    r = f.run()
    assert "error" not in r and r["status"] == "submitted", r


def test_decompose_warning_reaches_caller(monkeypatch):
    f = _Decompose(monkeypatch, body="b",
                   submit={"status": "submitted", "dispatch_gen": 1, "warning": "No supervisor"})
    r = f.run()
    assert NO_SUPERVISOR_RE.search(r.get("warning", "")), r


def test_dispatch_file_present_gen_and_bare(monkeypatch):
    import neptune_memory.dispatch as d
    iri = "https://g.example/task/T-0000dddd"
    entries = {"pending": [(iri, 3, "x.g3")], "active": []}
    monkeypatch.setattr(d, "_entries", lambda sub, t=None: entries[sub])
    monkeypatch.setattr(d, "list_active_entries", lambda t=None: entries["active"])
    monkeypatch.setattr(d, "supervisor_reads_gen", lambda: True)
    assert server._dispatch_file_present(iri, 3)
    assert not server._dispatch_file_present(iri, 4)
    entries["pending"] = [(iri, 0, "x")]
    assert not server._dispatch_file_present(iri, 4)   # gen-aware: bare is stale
    monkeypatch.setattr(d, "supervisor_reads_gen", lambda: False)
    assert server._dispatch_file_present(iri, 4)       # pre-gen supervisor: bare counts
    entries["pending"], entries["active"] = [], [(iri, 4, "x.g4")]
    monkeypatch.setattr(d, "supervisor_reads_gen", lambda: True)
    assert server._dispatch_file_present(iri, 4)


def _procedure_run_fakes(monkeypatch, decompose_reply):
    released = []
    monkeypatch.setattr(server, "ProcedureGet", lambda **k: json.dumps({"title": "Proc"}))
    monkeypatch.setattr(server, "_procedure_run_keyed", lambda *a, **k: (
        None, {"run_scope_iri": "https://g.example/scope/S-0000eeee0000", "claim_token": "tok"}))
    monkeypatch.setattr(server, "_run_claim_release", lambda *a: released.append(a))
    monkeypatch.setattr(server, "_ensure_execution_partition", lambda *a, **k: "S-0000ffff")
    monkeypatch.setattr(server, "ScopeAddChild", lambda **k: json.dumps({"ok": True}))
    monkeypatch.setattr(server, "_store_edge", lambda *a, **k: None)
    monkeypatch.setattr(server, "_decompose", lambda **k: json.dumps(decompose_reply))
    return released


def test_procedurerun_keeps_claim_when_decompose_submit_failed(monkeypatch):
    released = _procedure_run_fakes(monkeypatch, {
        "error": "The task could not be queued because the dispatch queue is full",
        "submit_error": "queue_full", "task_id": "https://g.example/task/T-0000cccc"})
    r = json.loads(server.ProcedureRun(PID, SCOPE, run_key="k"))
    assert released == [], "claim released although the DECOMPOSE task exists"
    assert QUEUE_FULL_RE.search(r["error"]) and r["decompose_task_id"].endswith("T-0000cccc"), r
    assert r["run_scope_id"] == "S-0000eeee0000"


def test_procedurerun_releases_claim_when_no_task_was_made(monkeypatch):
    released = _procedure_run_fakes(monkeypatch, {"error": "Input validation failed"})
    server.ProcedureRun(PID, SCOPE, run_key="k")
    assert len(released) == 1


def test_procedurerun_counts_only_queued_dag_tasks(monkeypatch):
    _procedure_run_fakes(monkeypatch, {"task_id": "https://g.example/task/T-0000cccc",
                                       "status": "submitted"})
    monkeypatch.setattr(server, "TaskAwait", lambda **k: json.dumps({"status": "done"}))
    dag = [{"id": "https://g.example/task/T-00000001", "title": "a"},
           {"id": "https://g.example/task/T-00000002", "title": "b"}]
    monkeypatch.setattr(server, "_query_read", lambda c, p=None: dag)
    monkeypatch.setattr(server, "_query_write", lambda *a, **k: [])
    replies = {"T-00000001": {"error": "queue_full", "message": "x"},
               "T-00000002": {"status": "submitted", "dispatch_gen": 1,
                              "warning": "No supervisor detected."}}
    monkeypatch.setattr(server, "Submit", lambda task_id, **k: json.dumps(
        replies[task_id.rsplit("/", 1)[-1]]))
    monkeypatch.setattr(server, "_dispatch_file_present", lambda iri, gen: True, raising=False)
    r = json.loads(server.ProcedureRun(PID, SCOPE, run_key="k"))
    assert r["submitted"] == 1, r
    # One task queued: the run is live, so the failure is named in
    # submit_warning and no top-level error.
    assert QUEUE_FULL_RE.search(r.get("submit_warning", "")), r
    assert "error" not in r, r
    assert [e["task_id"] for e in r["submit_errors"]] == [dag[0]["id"]]
    assert NO_SUPERVISOR_RE.search(r.get("warning", "")), r



@pytest.mark.parametrize("run_key,retry", [("k", "same run_key"), (None, "Submit(task_id)")])
def test_procedurerun_message_does_not_say_await_unqueued_roots(monkeypatch, run_key, retry):
    """The fresh-path reply's message must not tell the
    caller only to await the roots when some could not be queued; it says
    how to retry first (keyed: re-call; unkeyed: Submit the listed tasks)."""
    _procedure_run_fakes(monkeypatch, {"task_id": "https://g.example/task/T-0000cccc",
                                       "status": "submitted"})
    monkeypatch.setattr(server, "TaskAwait", lambda **k: json.dumps({"status": "done"}))
    dag = [{"id": "https://g.example/task/T-00000001", "title": "a"},
           {"id": "https://g.example/task/T-00000002", "title": "b"}]
    monkeypatch.setattr(server, "_query_read", lambda c, p=None: dag)
    monkeypatch.setattr(server, "_query_write", lambda *a, **k: [])
    replies = {"T-00000001": {"error": "queue_full", "message": "x"},
               "T-00000002": {"status": "submitted", "dispatch_gen": 1}}
    monkeypatch.setattr(server, "Submit", lambda task_id, **k: json.dumps(
        replies[task_id.rsplit("/", 1)[-1]]))
    monkeypatch.setattr(server, "_dispatch_file_present", lambda iri, gen: True, raising=False)
    # Unkeyed run: no claim, a fresh run scope from ScopeCreate.
    monkeypatch.setattr(server, "ScopeCreate", lambda **k: json.dumps(
        {"id": "https://g.example/scope/S-0000eeee"}))
    r = json.loads(server.ProcedureRun(PID, SCOPE, run_key=run_key))
    assert r["submit_errors"], r
    assert "not queued" in r["message"] and retry in r["message"], r


def test_procedurerun_submit_raise_is_reported(monkeypatch):
    """A DAG task whose Submit raises (an enqueue/graph
    fault, not a dependency wait: those are checked at Claim) is listed in
    submit_errors, never silently dropped from the reply."""
    _procedure_run_fakes(monkeypatch, {"task_id": "https://g.example/task/T-0000cccc",
                                       "status": "submitted"})
    monkeypatch.setattr(server, "TaskAwait", lambda **k: json.dumps({"status": "done"}))
    dag = [{"id": "https://g.example/task/T-00000001", "title": "a"},
           {"id": "https://g.example/task/T-00000002", "title": "b"}]
    monkeypatch.setattr(server, "_query_read", lambda c, p=None: dag)
    monkeypatch.setattr(server, "_query_write", lambda *a, **k: [])

    def submit(task_id, **k):
        if task_id.endswith("01"):
            raise RuntimeError("boom secret-ish detail")
        return json.dumps({"status": "submitted", "dispatch_gen": 1})
    monkeypatch.setattr(server, "Submit", submit)
    monkeypatch.setattr(server, "_dispatch_file_present", lambda iri, gen: True, raising=False)
    r = json.loads(server.ProcedureRun(PID, SCOPE, run_key="k"))
    assert [e["task_id"] for e in r.get("submit_errors", [])] == [dag[0]["id"]], r
    assert "boom" not in json.dumps(r), r  # plain words, no raw exception text
    assert r["submitted"] == 1, r


def test_resume_submit_raise_is_reported(monkeypatch):
    """Resume path: same rule as the fresh path."""
    def reply(t):
        if t.endswith("01"):
            raise RuntimeError("boom")
        return {"status": "submitted", "dispatch_gen": 1}
    dtid = "https://g.example/task/T-0000cccc"
    dag = ["https://g.example/task/T-00000001", "https://g.example/task/T-00000002"]

    def q(cypher, params=None):
        if "unsatisfied" in cypher:
            return [{"id": d} for d in dag]
        if "AS title" in cypher and "NOT (t)" in cypher:
            return [{"id": dag[0], "title": "t"}]
        if "AS title" in cypher:
            return [{"id": dtid, "title": "DECOMPOSE: Proc"}] + [{"id": d, "title": "t"} for d in dag]
        return [{"status": V.STATUS_DONE}]
    monkeypatch.setattr(server, "_query_read", q)
    monkeypatch.setattr(server, "_dispatch_file_present", lambda iri, gen: True, raising=False)
    monkeypatch.setattr(server, "Submit", lambda task_id, **k: json.dumps(reply(task_id)))
    raw, _ = server._resume_keyed_run("https://g.example/scope/S-x", "k", "0000eeee0000",
                                      "run:x", echo=False, validate=True)
    r = json.loads(raw)
    assert [e["task_id"] for e in r.get("submit_errors", [])] == [dag[0]], r
    assert "boom" not in raw and r["resubmitted"] == 1, r

def test_procedurerun_terminal_dag_task_is_not_error(monkeypatch):
    """Submit's `terminal` for a DAG task that is
    already done/superseded goes under already_terminal, not error."""
    _procedure_run_fakes(monkeypatch, {"task_id": "https://g.example/task/T-0000cccc",
                                       "status": "submitted"})
    monkeypatch.setattr(server, "TaskAwait", lambda **k: json.dumps({"status": "done"}))
    dag = [{"id": "https://g.example/task/T-00000001", "title": "a"},
           {"id": "https://g.example/task/T-00000002", "title": "b"}]
    monkeypatch.setattr(server, "_query_read", lambda c, p=None: dag)
    monkeypatch.setattr(server, "_query_write", lambda *a, **k: [])
    replies = {"T-00000001": {"error": "terminal", "message": "x"},
               "T-00000002": {"status": "submitted", "dispatch_gen": 1}}
    monkeypatch.setattr(server, "Submit", lambda task_id, **k: json.dumps(
        replies[task_id.rsplit("/", 1)[-1]]))
    monkeypatch.setattr(server, "_dispatch_file_present", lambda iri, gen: True, raising=False)
    r = json.loads(server.ProcedureRun(PID, SCOPE, run_key="k"))
    assert "error" not in r and "submit_errors" not in r, r
    assert r["already_terminal"] == [dag[0]["id"]] and r["submitted"] == 1, r


def test_procedurerun_not_ready_dag_task_stays_error(monkeypatch):
    """Only `terminal` (done/superseded) maps to
    already_terminal; `not_ready` (a failed or blocked DAG task) stays a
    per-task submit error, named in submit_warning (the other
    task was queued, so the run is live and carries no top-level error)."""
    _procedure_run_fakes(monkeypatch, {"task_id": "https://g.example/task/T-0000cccc",
                                       "status": "submitted"})
    monkeypatch.setattr(server, "TaskAwait", lambda **k: json.dumps({"status": "done"}))
    dag = [{"id": "https://g.example/task/T-00000001", "title": "a"},
           {"id": "https://g.example/task/T-00000002", "title": "b"}]
    monkeypatch.setattr(server, "_query_read", lambda c, p=None: dag)
    monkeypatch.setattr(server, "_query_write", lambda *a, **k: [])
    replies = {"T-00000001": {"error": "not_ready", "message": "x"},
               "T-00000002": {"status": "submitted", "dispatch_gen": 1}}
    monkeypatch.setattr(server, "Submit", lambda task_id, **k: json.dumps(
        replies[task_id.rsplit("/", 1)[-1]]))
    monkeypatch.setattr(server, "_dispatch_file_present", lambda iri, gen: True, raising=False)
    r = json.loads(server.ProcedureRun(PID, SCOPE, run_key="k"))
    assert r.get("submit_warning") and "error" not in r, r
    assert [e["task_id"] for e in r["submit_errors"]] == [dag[0]["id"]], r
    assert not r.get("already_terminal") and r["submitted"] == 1, r


def test_procedurerun_error_only_when_nothing_was_queued(monkeypatch):
    """A top-level error says the call started
    nothing. Every DAG task of a new run refused: error + submit_errors."""
    _procedure_run_fakes(monkeypatch, {"task_id": "https://g.example/task/T-0000cccc",
                                       "status": "submitted"})
    monkeypatch.setattr(server, "TaskAwait", lambda **k: json.dumps({"status": "done"}))
    dag = [{"id": "https://g.example/task/T-00000001", "title": "a"},
           {"id": "https://g.example/task/T-00000002", "title": "b"}]
    monkeypatch.setattr(server, "_query_read", lambda c, p=None: dag)
    monkeypatch.setattr(server, "_query_write", lambda *a, **k: [])
    monkeypatch.setattr(server, "Submit", lambda task_id, **k: json.dumps(
        {"error": "queue_full", "message": "x"}))
    monkeypatch.setattr(server, "_dispatch_file_present", lambda iri, gen: True, raising=False)
    r = json.loads(server.ProcedureRun(PID, SCOPE, run_key="k"))
    assert r["submitted"] == 0, r
    assert QUEUE_FULL_RE.search(r.get("error", "")), r
    assert [e["task_id"] for e in r["submit_errors"]] == [d["id"] for d in dag], r
    assert "submit_warning" not in r, r


def test_resume_with_a_refused_task_is_not_an_error(monkeypatch):
    """A keyed resume never sets a top-level error: the run
    exists and its other tasks may be running. The refused task is listed in
    submit_errors and named in submit_warning."""
    r, dag = _resume_dag_fakes(monkeypatch, lambda t: (
        {"error": "queue_full"} if t.endswith("01") else {"status": "submitted", "dispatch_gen": 1}))
    assert "error" not in r, r
    assert QUEUE_FULL_RE.search(r.get("submit_warning", "")), r
    assert [e["task_id"] for e in r["submit_errors"]] == [dag[0]], r


def test_resume_with_every_task_refused_is_not_an_error(monkeypatch):
    r, dag = _resume_dag_fakes(monkeypatch, lambda t: {"error": "queue_full"})
    assert "error" not in r and r["resubmitted"] == 0, r
    assert [e["task_id"] for e in r["submit_errors"]] == dag, r
    assert QUEUE_FULL_RE.search(r.get("submit_warning", "")), r


def test_decompose_terminal_submit_stays_error(monkeypatch):
    f = _Decompose(monkeypatch, body="b", submit={"error": "terminal", "message": "x"})
    r = f.run()
    assert QUEUE_FULL_RE.search(r.get("error", "")), r


def _resume_dag_fakes(monkeypatch, submit_reply):
    dtid = "https://g.example/task/T-0000cccc"
    dag = ["https://g.example/task/T-00000001", "https://g.example/task/T-00000002"]

    def q(cypher, params=None):
        if "unsatisfied" in cypher:
            return [{"id": d} for d in dag]
        if "AS title" in cypher and "NOT (t)" in cypher:
            return [{"id": dag[0], "title": "t"}]
        if "AS title" in cypher:
            return [{"id": dtid, "title": "DECOMPOSE: Proc"}] + [
                {"id": d, "title": "t"} for d in dag]
        return [{"status": V.STATUS_DONE}]
    monkeypatch.setattr(server, "_query_read", q)
    monkeypatch.setattr(server, "_dispatch_file_present", lambda iri, gen: True, raising=False)
    monkeypatch.setattr(server, "Submit", lambda task_id, **k: json.dumps(
        submit_reply(task_id)))
    reply, _ = server._resume_keyed_run("https://g.example/scope/S-x", "k", "0000eeee0000",
                                        "run:x", echo=False, validate=True)
    return json.loads(reply), dag


def test_resume_frontier_terminal_is_not_error(monkeypatch):
    r, dag = _resume_dag_fakes(monkeypatch, lambda t: (
        {"error": "terminal"} if t.endswith("01") else {"status": "submitted", "dispatch_gen": 1}))
    assert "error" not in r and r["already_terminal"] == [dag[0]], r
    assert r["resubmitted"] == 1, r



def test_resume_note_does_not_say_await_unqueued_roots(monkeypatch):
    """A root that could not be queued is in both
    submit_errors and root_tasks; the note must not tell the caller to just
    await the roots (nothing runs that root), it says to re-call first."""
    r, dag = _resume_dag_fakes(monkeypatch, lambda t: (
        {"error": "queue_full"} if t.endswith("01") else {"status": "submitted", "dispatch_gen": 1}))
    assert [e["task_id"] for e in r["submit_errors"]] == [dag[0]], r
    assert "frontier was re-submitted" not in r["note"], r
    assert "not queued" in r["note"] and "same run_key" in r["note"], r
    # Shape unchanged for callers that read root_tasks.
    assert [t["id"] for t in r["root_tasks"]] == [dag[0]], r

def test_dispatch_file_present_newer_gen_counts(monkeypatch):
    """A newer generation's file means the task is still queued."""
    import neptune_memory.dispatch as d
    iri = "https://g.example/task/T-0000dddd"
    monkeypatch.setattr(d, "_entries",
                        lambda sub, t=None: [(iri, 5, "x.g5")] if sub == "pending" else [])
    monkeypatch.setattr(d, "list_active_entries", lambda t=None: [])
    monkeypatch.setattr(d, "supervisor_reads_gen", lambda: True)
    assert server._dispatch_file_present(iri, 4)
    assert not server._dispatch_file_present(iri, 6)


def test_submit_outcome_status_read_error_is_reported(monkeypatch):
    """A graph error on the fallback read is a per-task error,
    not an exception that aborts the run."""
    monkeypatch.setattr(server, "_dispatch_file_present", lambda iri, gen: False, raising=False)

    def boom(c, p=None):
        raise RuntimeError("transient")
    monkeypatch.setattr(server, "_query_read", boom)
    st, err = server._submit_outcome("https://g.example/task/T-00000001",
                                     {"status": "submitted", "dispatch_gen": 1})
    assert st == "error" and "could not be confirmed" in err


def test_resume_resubmits_unqueued_decompose_task(monkeypatch):
    dtid = "https://g.example/task/T-0000cccc"

    def q(cypher, params=None):
        if "AS title" in cypher:
            return [{"id": dtid, "title": "DECOMPOSE: Proc"}]
        return [{"status": V.STATUS_BACKLOG}]

    calls = []
    monkeypatch.setattr(server, "_query_read", q)
    monkeypatch.setattr(server, "_dispatch_task_queued", lambda iri: False, raising=False)
    monkeypatch.setattr(server, "_dispatch_file_present", lambda iri, gen: True, raising=False)
    monkeypatch.setattr(server, "Submit", lambda task_id, **k: (
        calls.append(task_id) or json.dumps({"status": "submitted", "dispatch_gen": 2})))
    reply, tok = server._resume_keyed_run("https://g.example/scope/S-x", "k", "0000eeee0000",
                                          "run:x", echo=False, validate=True)
    r = json.loads(reply)
    assert calls == ["T-0000cccc"], calls
    assert r.get("resubmitted") == 1 and r.get("decompose_in_progress") is True, r


def _resume_decompose_only(monkeypatch, status, submit):
    dtid = "https://g.example/task/T-0000cccc"
    monkeypatch.setattr(server, "_query_read", lambda c, p=None: (
        [{"id": dtid, "title": "DECOMPOSE: Proc"}] if "AS title" in c
        else [{"status": status}]))
    monkeypatch.setattr(server, "_dispatch_task_queued", lambda iri: False, raising=False)
    monkeypatch.setattr(server, "_dispatch_file_present", lambda iri, gen: True, raising=False)
    monkeypatch.setattr(server, "Submit", submit)
    reply, _ = server._resume_keyed_run("https://g.example/scope/S-x", "k", "0000eeee0000",
                                        "run:x", echo=False, validate=True)
    return json.loads(reply)


def test_resume_never_resubmits_active_decompose(monkeypatch):
    """An ACTIVE DECOMPOSE (claimed; its pending file is gone)
    is never re-submitted; only a stuck backlog one is."""
    r = _resume_decompose_only(monkeypatch, V.STATUS_ACTIVE,
                               lambda **k: pytest.fail("re-submitted an active task"))
    assert r["decompose_in_progress"] is True and "resubmitted" not in r, r


def test_resume_resubmit_keeps_no_supervisor_warning(monkeypatch):
    """The re-call's re-submit keeps the no-supervisor warning."""
    r = _resume_decompose_only(monkeypatch, V.STATUS_BACKLOG, lambda **k: json.dumps(
        {"status": "submitted", "dispatch_gen": 2, "warning": "No supervisor detected."}))
    assert r.get("resubmitted") == 1 and NO_SUPERVISOR_RE.search(r.get("warning", "")), r


def test_resume_leaves_queued_decompose_task(monkeypatch):
    dtid = "https://g.example/task/T-0000cccc"
    monkeypatch.setattr(server, "_query_read", lambda c, p=None: (
        [{"id": dtid, "title": "DECOMPOSE: Proc"}] if "AS title" in c
        else [{"status": V.STATUS_BACKLOG}]))
    monkeypatch.setattr(server, "_dispatch_task_queued", lambda iri: True, raising=False)
    monkeypatch.setattr(server, "Submit", lambda **k: pytest.fail("re-submitted a queued task"))
    reply, _ = server._resume_keyed_run("https://g.example/scope/S-x", "k", "0000eeee0000",
                                        "run:x", echo=False, validate=True)
    assert json.loads(reply)["decompose_in_progress"] is True


def test_resume_resubmit_failure_is_error(monkeypatch):
    dtid = "https://g.example/task/T-0000cccc"
    monkeypatch.setattr(server, "_query_read", lambda c, p=None: (
        [{"id": dtid, "title": "DECOMPOSE: Proc"}] if "AS title" in c
        else [{"status": V.STATUS_BACKLOG}]))
    monkeypatch.setattr(server, "_dispatch_task_queued", lambda iri: False, raising=False)
    monkeypatch.setattr(server, "Submit", lambda **k: json.dumps({"error": "queue_full"}))
    reply, _ = server._resume_keyed_run("https://g.example/scope/S-x", "k", "0000eeee0000",
                                        "run:x", echo=False, validate=True)
    r = json.loads(reply)
    assert QUEUE_FULL_RE.search(r.get("error", "")) and "decompose_in_progress" not in r, r


# ── R22: TaskCancel cascade guard (12.7) ────────────────────────────────

T = "https://g.example/task/T-0000aa"
_ST = {"done": V.STATUS_DONE, "failed": V.STATUS_FAILED, "active": V.STATUS_ACTIVE,
       "backlog": V.STATUS_BACKLOG, "blocked": V.STATUS_BLOCKED,
       "superseded": V.STATUS_SUPERSEDED}


def _skip_set(params):
    """Statuses the cascade write skips, from either cypher shape: ``$skip``
    (row 12.7) or the pre-12.7 ``$done``/``$guard_failed``/``$guard_superseded``
    parameters, so the legacy pins below also run against the earlier server."""
    if "skip" in params:
        return set(params["skip"])
    return {params[k] for k in ("done", "guard_failed", "guard_superseded") if k in params}


class _CancelGraph:
    """An in-memory task graph that honours the cascade queries: the
    dependents read returns every transitive dependent with its statuses and
    direct requires, and the cascade write fails exactly the transitive
    dependents its own WHERE admits (``$fail_ids`` when given, status not in
    ``$skip`` or the pre-12.7 guard parameters; _skip_set). So a test sees
    the graph the shipped cypher would leave (a fake that ignored the
    query would not)."""

    def __init__(self, monkeypatch, root, nodes):
        # nodes: {short: (status, [required shorts])}; root is a short id.
        self.root = T + root
        self.status = {T + k: _ST[s] for k, (s, _r) in nodes.items()}
        self.requires = {T + k: [T + u for u in r] for k, (_s, r) in nodes.items()}
        self.writes = []
        monkeypatch.setattr(server, "_query_read", lambda c, p=None: [
            {"status": self.status[p["id"]], "title": "R"}])
        monkeypatch.setattr(server, "_vlp_query_read", self._read)
        monkeypatch.setattr(server, "_query_write", self._write)
        monkeypatch.setattr(server, "_next_interaction", lambda *a, **k: None)

    def _deps(self, target):
        out, stack = [], [target]
        while stack:
            n = stack.pop()
            for k, ups in self.requires.items():
                if n in ups and k not in out and k != target:
                    out.append(k)
                    stack.append(k)
        return out

    def _read(self, cypher, params=None):
        deps = self._deps(params["id"])
        if "AS requires" not in cypher:
            # The earlier read shape (active dependents only), kept so a
            # fail-first run on the earlier server fails by behaviour, not by fake.
            return [{"id": d} for d in deps if self.status[d] == V.STATUS_ACTIVE]
        return [{"id": d, "statuses": [self.status[d]], "requires": self.requires[d]}
                for d in deps]

    def _write(self, cypher, params=None, **k):
        self.writes.append((cypher, params))
        if "dependency cancelled" not in str(params.get("outcome")):
            self.status[params["id"]] = V.STATUS_FAILED  # root transition
            return [{"id": params["id"]}]
        only = params.get("fail_ids") if "$fail_ids" in cypher else None
        hit = [d for d in self._deps(params["id"])
               if (only is None or d in only) and self.status[d] not in _skip_set(params)]
        for d in hit:
            self.status[d] = V.STATUS_FAILED
        return [{"id": d} for d in hit]

    def st(self, short):
        return self.status[T + short].split("status-")[-1]

    def cancel(self):
        return json.loads(server.TaskCancel(self.root, cascade=True))


@pytest.mark.parametrize("root", ["done", "superseded"])
def test_cancel_done_root_spares_active_dependents(monkeypatch, root):
    g = _CancelGraph(monkeypatch, "a0", {"a0": (root, []), "a1": ("active", ["a0"]),
                                         "a2": ("backlog", ["a0"])})
    r = g.cancel()
    assert g.st("a1") == "active" and g.st("a2") == "failed", g.status
    assert r["left_running"] == [T + "a1"], r
    assert r["cancelled_ids"] == [T + "a2"], r


@pytest.mark.parametrize("root", ["done", "superseded"])
def test_cancel_finished_root_two_level_chain_kept(monkeypatch, root):
    """A done <- X active <- Y backlog leaves Y backlog."""
    g = _CancelGraph(monkeypatch, "a0", {"a0": (root, []), "a1": ("active", ["a0"]),
                                         "a2": ("backlog", ["a1"]),
                                         "a3": ("blocked", ["a2"])})
    r = g.cancel()
    assert (g.st("a1"), g.st("a2"), g.st("a3")) == ("active", "backlog", "blocked"), g.status
    assert r["left_running"] == [T + "a1"] and r["cancelled_ids"] == [], r


def test_cancel_finished_root_diamond(monkeypatch):
    """Y requires X (active) and Z (backlog): Z has an active-free path and is
    failed, so Y (reachable through Z) is failed too; W behind X only stays."""
    g = _CancelGraph(monkeypatch, "a0", {
        "a0": ("done", []), "a1": ("active", ["a0"]), "a2": ("backlog", ["a0"]),
        "a3": ("backlog", ["a1", "a2"]), "a4": ("backlog", ["a1"]),
        "a5": ("backlog", ["a4", "a1"])})
    r = g.cancel()
    assert (g.st("a1"), g.st("a2"), g.st("a3"), g.st("a4"), g.st("a5")) == (
        "active", "failed", "failed", "backlog", "backlog"), g.status
    assert sorted(r["cancelled_ids"]) == [T + "a2", T + "a3"], r


def test_cancel_finished_root_left_running_lists_only_active(monkeypatch):
    """left_running names active dependents only, not backlog ones."""
    g = _CancelGraph(monkeypatch, "a0", {"a0": ("done", []), "a1": ("active", ["a0"]),
                                         "a2": ("backlog", ["a1"]),
                                         "a3": ("active", ["a2"])})
    r = g.cancel()
    assert r["left_running"] == [T + "a1", T + "a3"], r


def test_cancel_finished_root_through_terminal_intermediate(monkeypatch):
    """A done intermediate does not shield its dependents (the existing cascade)."""
    g = _CancelGraph(monkeypatch, "a0", {"a0": ("done", []), "a1": ("done", ["a0"]),
                                         "a2": ("backlog", ["a1"])})
    g.cancel()
    assert g.st("a2") == "failed"


def test_cancel_finished_root_through_superseded_intermediate(monkeypatch):
    """A superseded intermediate does not shield
    its dependents either; only an active task does."""
    g = _CancelGraph(monkeypatch, "a0", {"a0": ("done", []), "a1": ("superseded", ["a0"]),
                                         "a2": ("backlog", ["a1"])})
    r = g.cancel()
    assert (g.st("a1"), g.st("a2")) == ("superseded", "failed"), g.status
    assert r["cancelled_ids"] == [T + "a2"], r


@pytest.mark.parametrize("root", ["done", "superseded"])
def test_cancel_finished_root_fails_blocked_dependent(monkeypatch, root):
    """A reached blocked dependent is not final;
    it is failed. No active task is involved, so this does not depend on
    the open question of a diamond-shaped graph (both answers fail it)."""
    g = _CancelGraph(monkeypatch, "a0", {"a0": (root, []), "a1": ("blocked", ["a0"])})
    r = g.cancel()
    assert g.st("a1") == "failed", g.status
    assert r["cancelled_ids"] == [T + "a1"] and "left_running" not in r, r


def test_cancel_finished_root_write_rechecks_active(monkeypatch):
    """A dependent claimed between the plan read and the cascade write is
    not failed: the write keeps active in $skip."""
    g = _CancelGraph(monkeypatch, "a0", {"a0": ("done", []), "a1": ("backlog", ["a0"])})
    read = g._read

    def read_then_claim(cypher, params=None):
        rows = read(cypher, params)
        g.status[T + "a1"] = V.STATUS_ACTIVE
        return rows
    monkeypatch.setattr(server, "_vlp_query_read", read_then_claim)
    r = g.cancel()
    assert g.st("a1") == "active" and r["cancelled_ids"] == [], (g.status, r)


def test_cancel_finished_root_nothing_to_fail_writes_nothing(monkeypatch):
    g = _CancelGraph(monkeypatch, "a0", {"a0": ("done", []), "a1": ("active", ["a0"])})
    g.cancel()
    assert g.writes == []


def test_cancel_active_root_cascade_unchanged(monkeypatch):
    """Legacy pin (row 12.7): an active root cascades as before; passes
    on the earlier server too."""
    g = _CancelGraph(monkeypatch, "a0", {"a0": ("active", []), "a1": ("active", ["a0"]),
                                         "a2": ("backlog", ["a1"])})
    r = g.cancel()
    assert len(g.writes) == 2  # root transition + cascade
    cypher, params = g.writes[1]
    assert "fail_ids" not in cypher and "fail_ids" not in params
    assert _skip_set(params) == {V.STATUS_DONE, V.STATUS_FAILED, V.STATUS_SUPERSEDED}
    assert (g.st("a0"), g.st("a1"), g.st("a2")) == ("failed", "failed", "failed")
    assert "left_running" not in r


def test_cancel_failed_root_cascades_active(monkeypatch):
    """Legacy pin (row 12.7): a failed root still cascades its active
    dependents; passes on the earlier server too."""
    g = _CancelGraph(monkeypatch, "a0", {"a0": ("failed", []), "a1": ("active", ["a0"]),
                                         "a2": ("backlog", ["a1"])})
    r = g.cancel()
    assert V.STATUS_ACTIVE not in _skip_set(g.writes[0][1])
    assert (g.st("a1"), g.st("a2")) == ("failed", "failed") and "left_running" not in r


def test_cancel_plan_write_passes_destructive_guard(monkeypatch):
    """The finished-root write must keep the {id: $id} anchor the
    production destructive-mutation guard requires."""
    from neptune_memory import graph as G
    g = _CancelGraph(monkeypatch, "a0", {"a0": ("done", []), "a1": ("backlog", ["a0"])})
    g.cancel()
    monkeypatch.setattr(G, "_is_local_endpoint", lambda: False)
    monkeypatch.setattr(G, "_sending_graph_is_local", lambda: False)
    (cypher, _p), = g.writes
    G._check_destructive(cypher)  # raises GraphError when unbounded


# ── R23: TaskAwait(mode="run") (12.8) ───────────────────────────────────

A, B, C = (f"https://g.example/task/T-0000b00{i}" for i in (1, 2, 3))


def _rows(**st):
    m = {"done": V.STATUS_DONE, "blocked": V.STATUS_BLOCKED, "failed": V.STATUS_FAILED,
         "backlog": V.STATUS_BACKLOG, "active": V.STATUS_ACTIVE,
         "superseded": V.STATUS_SUPERSEDED}
    ids = {"a": A, "b": B, "c": C}
    return [{"id": ids[k], "status": m[v]} for k, v in st.items()]


@pytest.mark.parametrize("rows,final,expect", [
    (_rows(a="blocked", b="backlog", c="backlog"), False, ("blocked", [A])),
    (_rows(a="done", b="blocked"), False, ("blocked", [B])),
    (_rows(a="blocked"), False, ("blocked", [A])),
    (_rows(a="done"), False, ("done", [])),
    (_rows(a="done", b="superseded"), False, ("done", [])),
    (_rows(a="done", b="failed", c="backlog"), False, ("incomplete", [])),
    (_rows(a="done", b="active"), True, ("incomplete", [])),
])
def test_run_verdict(rows, final, expect):
    v = server._run_await_verdict(A, rows, final=final)
    assert (v["status"], v["blocked"]) == expect, v
    assert v["task_status"] == rows[0]["status"].split("status-")[-1]
    if v["status"] == "incomplete" and not v["failed"]:
        assert v["timed_out"] is True and v["pending"] == [B]


def test_run_verdict_waits_on_pending():
    assert server._run_await_verdict(A, _rows(a="done", b="active"), final=False) is None


def test_run_verdict_failed_outranks_blocked():
    """Failed outranks blocked (design R23 does not say; this is the chosen order)."""
    v = server._run_await_verdict(A, _rows(a="failed", b="blocked"), final=False)
    assert v["status"] == "incomplete" and v["failed"] == [A] and v["blocked"] == [B], v
    assert "timed_out" not in v, v


def test_taskawait_run_counts_real_polls(monkeypatch):
    """Polls is the number of reads, not a constant."""
    seq = [_rows(a="done", b="active"), _rows(a="done", b="active"), _rows(a="done", b="done")]
    monkeypatch.setattr(server, "_run_await_rows", lambda t: seq.pop(0), raising=False)
    monkeypatch.setattr(server.time, "sleep", lambda s: None)
    r = json.loads(server.TaskAwait(A, mode="run", timeout=30))
    assert r["status"] == "done" and r["polls"] == 3, r


def test_taskawait_run_returns_on_first_poll(monkeypatch):
    slept = []
    monkeypatch.setattr(server, "_run_await_rows", lambda t: _rows(a="blocked", b="backlog"), raising=False)
    monkeypatch.setattr(server.time, "sleep", lambda s: slept.append(s))
    r = json.loads(server.TaskAwait(A, mode="run", timeout=30))
    assert r["status"] == "blocked" and r["blocked"] == [A] and r["polls"] == 1, r
    assert slept == []


def test_taskawait_run_not_found(monkeypatch):
    monkeypatch.setattr(server, "_run_await_rows", lambda t: None, raising=False)
    assert json.loads(server.TaskAwait(A, mode="run", timeout=1))["error"] == "not_found"


def test_run_rows_merge_root_deps_and_run_peers(monkeypatch):
    """Dependents (requires, bounded depth) and run peers (contextScope run
    scope) come from the same read as the root."""
    seen = []

    def q(cypher, params=None):
        seen.append(cypher)
        return [{"id": A, "status": V.STATUS_DONE}, {"id": B, "status": V.STATUS_BLOCKED},
                {"id": C, "status": V.STATUS_BACKLOG}, {"id": A, "status": V.STATUS_DONE}]
    monkeypatch.setattr(server, "_query_read", q)
    monkeypatch.setattr(server, "_vlp_query_read", q)
    rows = server._run_await_rows(A)
    assert [r["id"] for r in rows] == [A, B, C]
    (c,) = seen
    assert f"*1..{server.MAX_CASCADE_DEPTH}]" in c and f"`{V.MEMORY_CONTEXT_SCOPE}`" in c, c


def test_run_rows_keep_tasks_without_status(monkeypatch):
    """The status read is OPTIONAL, so a task with no status
    edge is returned and holds the run open instead of vanishing."""
    seen = []

    def q(cypher, params=None):
        seen.append(cypher)
        return [{"id": A, "status": None}, {"id": B, "status": None}]
    monkeypatch.setattr(server, "_query_read", q)
    monkeypatch.setattr(server, "_vlp_query_read", q)
    rows = server._run_await_rows(A)
    assert [r["id"] for r in rows] == [A, B]
    assert all(f"OPTIONAL MATCH (y)-[:`{V.MEMORY_STATUS}`]->(s)" in c for c in seen), seen
    assert server._run_await_verdict(A, rows, final=False) is None


def test_invalid_mode_names_run():
    assert "'run'" in json.loads(server.TaskAwait(A, mode="nope", timeout=1))["message"]


def test_run_rows_one_bounded_read_per_poll(monkeypatch):
    """Row 27 add-on 1 (§4.9): each poll is one bounded graph read -- root,
    transitive dependents and run peers in a single query with a LIMIT."""
    calls = []

    def q(cypher, params=None):
        calls.append((cypher, params))
        return [{"id": A, "status": V.STATUS_DONE}, {"id": B, "status": V.STATUS_BLOCKED},
                {"id": C, "status": V.STATUS_BACKLOG}]
    monkeypatch.setattr(server, "_query_read", q)
    monkeypatch.setattr(server, "_vlp_query_read", q)
    rows = server._run_await_rows(A)
    assert len(calls) == 1, [c for c, _ in calls]
    cypher, params = calls[0]
    assert V.DCTERMS_REQUIRES in cypher and V.MEMORY_CONTEXT_SCOPE in cypher, cypher
    assert re.search(r"\bLIMIT \$limit\b", cypher), cypher
    assert params["limit"] == server._RUN_AWAIT_MAX_TASKS + 1, params
    assert [r["id"] for r in rows] == [A, B, C]


def test_run_rows_root_missing_is_none(monkeypatch):
    """An id that is not a task returns no rows: not_found, not an empty run."""
    monkeypatch.setattr(server, "_query_read", lambda c, p=None: [])
    monkeypatch.setattr(server, "_vlp_query_read", lambda c, p=None: [])
    assert server._run_await_rows(A) is None


def test_run_rows_root_first_and_deduplicated(monkeypatch):
    """A task with two status edges, or reached twice, is one row; the
    awaited task leads (task_status reads it)."""
    rows_in = [{"id": B, "status": V.STATUS_BLOCKED}, {"id": A, "status": V.STATUS_DONE},
               {"id": B, "status": V.STATUS_ACTIVE}]
    monkeypatch.setattr(server, "_query_read", lambda c, p=None: rows_in)
    monkeypatch.setattr(server, "_vlp_query_read", lambda c, p=None: rows_in)
    rows = server._run_await_rows(A)
    assert [r["id"] for r in rows] == [A, B], rows


def test_run_verdict_truncated_never_done(monkeypatch):
    """Over the cap the read is cut short, so an all-done page cannot prove
    the run done: keep waiting, and at the deadline answer incomplete with
    truncated set. A failed or blocked task seen still answers at once."""
    monkeypatch.setattr(server, "_RUN_AWAIT_MAX_TASKS", 2)
    done3 = [{"id": i, "status": V.STATUS_DONE} for i in (A, B, C)]
    assert server._run_await_verdict(A, done3, final=False) is None
    v = server._run_await_verdict(A, done3, final=True)
    assert v["status"] == "incomplete" and v["truncated"] is True and v["timed_out"] is True, v
    assert v["total"] == 3, v
    v = server._run_await_verdict(A, _rows(a="done", b="done", c="blocked"), final=False)
    assert v["status"] == "blocked" and v["truncated"] is True, v


def test_run_rows_limit_counts_tasks_not_status_rows(monkeypatch):
    """One row per task (head(collect(status))), so the LIMIT is a task cap."""
    seen = []
    monkeypatch.setattr(server, "_vlp_query_read", lambda c, p=None: seen.append(c) or [
        {"id": A, "status": V.STATUS_DONE}])
    monkeypatch.setattr(server, "_query_read", lambda c, p=None: seen.append(c) or [])
    server._run_await_rows(A)
    (c,) = seen
    assert "head(collect(s.id)) AS status" in c and "collect(DISTINCT" not in c, c


def test_run_rows_root_cut_by_limit_reads_pending(monkeypatch):
    """Past the cap the awaited task's own row can be cut: it is kept as
    pending, never reported not_found."""
    monkeypatch.setattr(server, "_RUN_AWAIT_MAX_TASKS", 1)
    page = [{"id": B, "status": V.STATUS_DONE}, {"id": C, "status": V.STATUS_DONE}]
    monkeypatch.setattr(server, "_vlp_query_read", lambda c, p=None: page)
    monkeypatch.setattr(server, "_query_read", lambda c, p=None: page)
    rows = server._run_await_rows(A)
    assert rows[0] == {"id": A, "status": None}, rows
    v = server._run_await_verdict(A, rows, final=True)
    assert v["status"] == "incomplete" and v["truncated"] is True and v["task_status"] == "unknown", v



# ── every Submit status a run reports ─────────────────────────────────────────
# Fail-first on the earlier server: _submit_outcome returned (status, None) for any
# status other than "submitted", so a "timeout" or an unknown status was
# neither counted nor listed in submit_errors.

DAG2 = [{"id": "https://g.example/task/T-00000001", "title": "a"},
        {"id": "https://g.example/task/T-00000002", "title": "b"}]


def _fresh_run_with_replies(monkeypatch, replies):
    """A keyed fresh ProcedureRun whose two DAG tasks get ``replies``
    (short id -> Submit reply)."""
    _procedure_run_fakes(monkeypatch, {"task_id": "https://g.example/task/T-0000cccc",
                                       "status": "submitted"})
    monkeypatch.setattr(server, "TaskAwait", lambda **k: json.dumps({"status": "done"}))
    monkeypatch.setattr(server, "_query_read", lambda c, p=None: DAG2)
    monkeypatch.setattr(server, "_query_write", lambda *a, **k: [])
    monkeypatch.setattr(server, "Submit", lambda task_id, **k: json.dumps(
        replies[task_id.rsplit("/", 1)[-1]]))
    monkeypatch.setattr(server, "_dispatch_file_present", lambda iri, gen: True, raising=False)
    return json.loads(server.ProcedureRun(PID, SCOPE, run_key="k"))


@pytest.mark.parametrize("reply,status", [
    ({"status": "timeout", "task_id": "x"}, "timeout"),
    ({"status": "some-new-status", "message": "why it said so"}, "some-new-status"),
    ({}, "unknown"),
], ids=["timeout", "unknown-status", "no-status"])
def test_submit_outcome_names_every_status_that_is_not_queued(reply, status):
    st, err = server._submit_outcome("https://g.example/task/T-00000001", reply)
    assert st == status and err, (st, err)
    assert f"'{status}'" in err and "not confirmed as queued" in err, err
    if reply.get("message"):
        assert reply["message"] in err, err  # Submit's own reason is kept


def test_already_submitted_is_still_queued():
    st, err = server._submit_outcome("https://g.example/task/T-00000001",
                                     {"status": "already_submitted"})
    assert (st, err) == ("already_submitted", None)


@pytest.mark.parametrize("bad", [{"status": "timeout", "task_id": "x"},
                                 {"status": "mystery", "reason": "new server"}],
                         ids=["timeout", "unknown-status"])
def test_procedurerun_reports_a_status_that_is_not_queued(monkeypatch, bad):
    """A DAG task whose Submit answers timeout or an unknown status is a
    per-task failure with that status named; the queued task still counts,
    so the run is live (submit_warning, no top-level error)."""
    r = _fresh_run_with_replies(monkeypatch, {
        "T-00000001": bad, "T-00000002": {"status": "submitted", "dispatch_gen": 1}})
    assert r["submitted"] == 1, r
    (e,) = r["submit_errors"]
    assert e["task_id"] == DAG2[0]["id"] and e["submit_status"] == bad["status"], r
    assert f"'{bad['status']}'" in e["error"], r
    assert bad["status"] in r.get("submit_warning", "") and "error" not in r, r


def test_procedurerun_with_no_task_queued_is_an_error(monkeypatch):
    r = _fresh_run_with_replies(monkeypatch, {
        "T-00000001": {"status": "timeout"}, "T-00000002": {"status": "whatever"}})
    assert r["submitted"] == 0 and "timeout" in r.get("error", ""), r
    assert [e["submit_status"] for e in r["submit_errors"]] == ["timeout", "whatever"], r


def test_procedurerun_loop_has_a_branch_for_every_status(monkeypatch):
    """The loop never drops a status it has no branch for, even one that
    _submit_outcome returned without error words."""
    monkeypatch.setattr(server, "_submit_outcome", lambda tid, resp, terminal_ok=False: (
        "mystery", None) if tid.endswith("01") else ("submitted", None))
    r = _fresh_run_with_replies(monkeypatch, {
        "T-00000001": {"status": "mystery"}, "T-00000002": {"status": "submitted"}})
    assert r["submitted"] == 1, r
    assert [(e["task_id"], e["submit_status"]) for e in r["submit_errors"]] == [
        (DAG2[0]["id"], "mystery")], r


@pytest.mark.parametrize("outcome", [None, ("mystery", None)], ids=["timeout", "no-branch"])
def test_resume_reports_a_status_that_is_not_queued(monkeypatch, outcome):
    if outcome is not None:
        monkeypatch.setattr(server, "_submit_outcome", lambda tid, resp, terminal_ok=False: (
            outcome if tid.endswith("01") else ("submitted", None)))
    r, dag = _resume_dag_fakes(monkeypatch, lambda t: (
        {"status": "timeout" if outcome is None else "mystery"} if t.endswith("01")
        else {"status": "submitted", "dispatch_gen": 1}))
    assert r["resubmitted"] == 1 and "error" not in r, r
    (e,) = r["submit_errors"]
    assert e["task_id"] == dag[0] and e["submit_status"] in ("timeout", "mystery"), r
    assert r.get("submit_warning"), r


def test_decompose_submit_timeout_is_an_error_naming_it(monkeypatch):
    f = _Decompose(monkeypatch, body="b", submit={"status": "timeout", "task_id": "x"})
    r = f.run()
    assert "'timeout'" in r.get("error", ""), r
    assert r["submit_status"] == "timeout" and r["submit_error"] == "unconfirmed_status", r
    assert r.get("status") is None, r


def test_procedurerun_keeps_claim_when_decompose_submit_timed_out(monkeypatch):
    """The DECOMPOSE task exists, so a keyed re-call must resume it: the
    claim is kept, as for any other Submit failure (R8)."""
    released = _procedure_run_fakes(monkeypatch, {
        "error": "The task was not confirmed as queued: Submit answered status 'timeout'",
        "submit_error": "unconfirmed_status", "submit_status": "timeout",
        "task_id": "https://g.example/task/T-0000cccc"})
    r = json.loads(server.ProcedureRun(PID, SCOPE, run_key="k"))
    assert released == [] and r["submit_status"] == "timeout", (released, r)


def test_resume_decompose_resubmit_timeout_is_error(monkeypatch):
    """_resume_keyed_run re-submits an unqueued DECOMPOSE task; a timeout
    reply is an error naming the status, never 'queued now'."""
    r = _resume_decompose_only(monkeypatch, V.STATUS_BACKLOG,
                               lambda **k: json.dumps({"status": "timeout"}))
    assert "'timeout'" in r.get("error", "") and r["submit_status"] == "timeout", r
    assert r["submit_error"] == "unconfirmed_status" and "resubmitted" not in r, r


# ── no backfill task is queued for an older running supervisor ────────────────
# Fail-first on the earlier server: only step and the retries read supervisor.meta's
# backfill_v2, so a direct Submit, ProcedureRun, frontier expansion after a
# supervisor restart, or the sweep queued backfill tasks for a supervisor
# whose worker-loop would run them as an assistant prompt.

BF2_TITLE = "backfill-v2 work: code:pkg"
TASK = "https://g.example/task/T-00000009"


class _Stop(Exception):
    """Raised by a fake past the supervisor-version guard: Submit went on to queue."""


def _submit_fakes(monkeypatch, *, title, too_old):
    from neptune_memory import dispatch as D
    monkeypatch.setattr(D, "running_supervisor_too_old_for_backfill_v2", lambda: too_old)
    monkeypatch.setattr(server, "_query_read", lambda c, p=None: [
        {"id": TASK, "status": V.STATUS_BACKLOG, "title": title}])

    def no_write(*a, **k):
        raise AssertionError("Submit wrote although it refused")
    monkeypatch.setattr(server, "_query_write", no_write)

    def past_guard():
        raise _Stop()
    monkeypatch.setattr(server, "_dispatch_pending_count", past_guard)


#: The server's words for a worker_too_old refusal. That they equal step's
#: WORKER_TOO_OLD line is pinned in test_bf2_exec.py: this server-tier
#: module does not import neptune_memory.backfill.step.
def _too_old_words():
    return server._submit_error_words({"error": "worker_too_old"})


def test_submit_refuses_a_backfill_task_for_an_older_supervisor(monkeypatch):
    _submit_fakes(monkeypatch, title=BF2_TITLE, too_old=True)
    r = json.loads(server.Submit(TASK))
    assert r == {"error": "worker_too_old", "message": _too_old_words()}, r
    assert "too old" in r["message"] or "older version" in r["message"], r


@pytest.mark.parametrize("title,too_old", [
    ("Write the docs", True), (None, True), (BF2_TITLE, False)],
    ids=["other-task-old-supervisor", "untitled-old-supervisor", "bf2-task-new-supervisor"])
def test_submit_guard_only_stops_backfill_tasks_for_an_older_supervisor(
        monkeypatch, title, too_old):
    _submit_fakes(monkeypatch, title=title, too_old=too_old)
    with pytest.raises(_Stop):
        server.Submit(TASK)


def test_frontier_expansion_queues_no_backfill_task_for_an_older_supervisor(monkeypatch):
    """A worker-loop that outlived a supervisor restart from an older
    checkout finishes a work task: its gate is not queued (it stays in
    backlog; the sweep or a keyed step re-submits it once a current
    supervisor runs)."""
    _submit_fakes(monkeypatch, title="backfill-v2 gate: code:pkg", too_old=True)
    monkeypatch.setattr(server, "_frontier_ready_rows", lambda tid: [{"id": TASK}])
    assert server._expand_frontier("https://g.example/task/T-00000008", "s-0000aaaa0000") == []


def test_procedurerun_names_the_worker_too_old_refusal(monkeypatch):
    WORKER_TOO_OLD = _too_old_words()
    r = _fresh_run_with_replies(monkeypatch, {
        "T-00000001": {"error": "worker_too_old", "message": "x"},
        "T-00000002": {"error": "worker_too_old", "message": "x"}})
    assert r["submitted"] == 0 and r["error"].endswith(WORKER_TOO_OLD), r
    assert [e["submit_error"] for e in r["submit_errors"]] == ["worker_too_old"] * 2, r
    assert all(e["error"] == WORKER_TOO_OLD for e in r["submit_errors"]), r


def test_procedurerun_releases_claim_when_planner_refused_old_supervisor(monkeypatch):
    released = _procedure_run_fakes(monkeypatch, {
        "error": "too old", "cause": "worker-too-old", "planner": "backfill-v2"})
    r = json.loads(server.ProcedureRun(PID, SCOPE, run_key="k"))
    assert len(released) == 1 and r["cause"] == "worker-too-old", (released, r)


def test_running_supervisor_too_old_rule(tmp_path, monkeypatch):
    """dispatch.running_supervisor_too_old_for_backfill_v2: True only when a
    supervisor runs AND its meta lacks backfill_v2 (step's rule)."""
    from neptune_memory import dispatch as D
    monkeypatch.setattr(D, "_dispatch_root", lambda: tmp_path)
    meta = tmp_path / "supervisor.meta"
    for running, field, want in ((True, None, True), (True, D.BACKFILL_V2_RUNNER, False),
                                 (False, None, False), (False, D.BACKFILL_V2_RUNNER, False)):
        monkeypatch.setattr(D, "supervisor_running", lambda r=running: r)
        meta.write_text(json.dumps({"pid": 1} if field is None
                                   else {"pid": 1, "backfill_v2": field}))
        assert D.running_supervisor_too_old_for_backfill_v2() is want, (running, field)
