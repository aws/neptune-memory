# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 code planner, unit tier (design R6, R42).

Covers:

* ``neptune_memory.backfill.planner``: deterministic task ids, titles, the
  brief, the shape validator, enabled-only planning;
* ``server._is_v2_pin`` / ``server._first_v2_template_number``: the pin's
  integer ``memory:template_version`` against the committed template ledger;
* ``server._decompose``: a v2 pin takes the code DAG (no DECOMPOSE prompt, no
  model), a legacy pin stays on the LLM path;
* ``graph.write_task_dag_atomic``: caller ids, MERGE on create, scope by
  ``dcterms:isPartOf`` only (no ``memory:scope_id``), every edge gated on the
  creation witness (``memory:writerNonce``), retries reuse
  the caller's ids.

Nothing here talks to a graph: graph calls are faked or captured.
"""
import hashlib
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
from neptune_memory import graph as G  # noqa: E402
from neptune_memory import vocab as V  # noqa: E402
from neptune_memory.backfill import planner  # noqa: E402
from neptune_memory.backfill import pin as P  # noqa: E402
from neptune_memory.backfill.owner_text import owner_text_ok  # noqa: E402
for _k, _v in _SAVED.items():
    if _v is None:
        os.environ.pop(_k, None)
    else:
        os.environ[_k] = _v

MIN_COLLECTED = 77

RS = "https://g.example/scope/S-0000aaaa0000"
A = planner.Source("code:github.com/example/pkg-a", True)
B = planner.Source("github:github.com/example/pkg-b", True)


@pytest.fixture(autouse=True)
def _no_graph(monkeypatch):
    """Ids resolve against a fake local graph; the task-label probe (a graph
    read) is replaced by its static form."""
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")
    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:1")
    monkeypatch.setattr(server, "_task_label_match",
                        lambda var="t": f"{var}:`{V.MEMORY_TASK}`")


def _md5_id(rs, key, role):
    raw = b"backfill-v2\x1f" + rs.encode() + b"\x1f" + key.encode() + b"\x1f" + role.encode()
    return "T-" + hashlib.md5(raw).hexdigest()[:12]


# ── planner (pure) ──────────────────────────────────────────────────────

def test_task_id_formula():
    key = "code:github.com/example/pkg"
    assert planner.task_id(RS, key, "work") == _md5_id(RS, key, "work")
    assert len(planner.task_id(RS, key, "work")) == len("T-") + 12


def test_task_id_differs_by_role_source_and_run_scope():
    ids = {planner.task_id(RS, "k", "work"), planner.task_id(RS, "k", "gate"),
           planner.task_id(RS, "k2", "work"), planner.task_id(RS + "x", "k", "work")}
    assert len(ids) == 4


def test_two_sources_shape():
    tasks = planner.plan([A, B], RS)
    assert len(tasks) == 4
    roles = sorted(t.role for t in tasks)
    assert roles == ["gate", "gate", "work", "work"]
    by_ref = {t.ref: t for t in tasks}
    edges = {(t.ref, d) for t in tasks for d in t.depends_on}
    want = set()
    for key in (A.source_key, B.source_key):
        w = next(t for t in tasks if t.source_key == key and t.role == "work")
        g = next(t for t in tasks if t.source_key == key and t.role == "gate")
        want.add((g.ref, w.ref))
        assert by_ref[w.ref].depends_on == ()
    assert edges == want
    assert "report" not in roles


def test_ids_match_formula():
    for t in planner.plan([A, B], RS):
        assert t.id == planner.task_id(RS, t.source_key, t.role)


def test_same_inputs_same_plan():
    assert planner.plan([A, B], RS) == planner.plan([B, A], RS)


def test_validator_accepts_plan():
    planner.validate_shape(planner.plan([A, B], RS), RS)


def test_validator_rejects_cross_source_edge():
    tasks = planner.plan([A, B], RS)
    ga = next(t for t in tasks if t.source_key == A.source_key and t.role == "gate")
    wb = next(t for t in tasks if t.source_key == B.source_key and t.role == "work")
    bad = [t if t is not ga else t._replace_deps(ga.depends_on + (wb.ref,)) for t in tasks]
    with pytest.raises(planner.ShapeError):
        planner.validate_shape(bad, RS)


def test_validator_rejects_extra_task():
    tasks = planner.plan([A], RS)
    extra = planner.PlannedTask(ref="report", id=planner.task_id(RS, A.source_key, "report"),
                                role="report", source_key=A.source_key,
                                title=planner.title("report", A.source_key), depends_on=())
    with pytest.raises(planner.ShapeError):
        planner.validate_shape(tasks + [extra], RS)


def test_validator_rejects_missing_gate():
    tasks = [t for t in planner.plan([A], RS) if t.role == "work"]
    with pytest.raises(planner.ShapeError):
        planner.validate_shape(tasks, RS)


def test_validator_rejects_foreign_id():
    tasks = planner.plan([A], RS)
    w = next(t for t in tasks if t.role == "work")
    forged = [t if t is not w else planner.PlannedTask(
        ref=w.ref, id="T-0000456789ab", role=w.role, source_key=w.source_key,
        title=w.title, depends_on=w.depends_on) for t in tasks]
    with pytest.raises(planner.ShapeError):
        planner.validate_shape(forged, RS)


def test_validator_rejects_work_depending_on_gate():
    tasks = planner.plan([A], RS)
    w = next(t for t in tasks if t.role == "work")
    g = next(t for t in tasks if t.role == "gate")
    bad = [t if t is not w else w._replace_deps((g.ref,)) for t in tasks]
    with pytest.raises(planner.ShapeError):
        planner.validate_shape(bad, RS)


def test_disabled_sources_excluded():
    tasks = planner.plan([A, planner.Source("code:github.com/example/off", False)], RS)
    assert len(tasks) == 2
    assert {t.source_key for t in tasks} == {A.source_key}


def test_duplicate_source_key_planned_once():
    tasks = planner.plan([A, planner.Source(A.source_key, True)], RS)
    assert len(tasks) == 2


def test_zero_enabled_raises():
    with pytest.raises(planner.NoEnabledSources):
        planner.plan([], RS)
    with pytest.raises(planner.NoEnabledSources):
        planner.plan([planner.Source("code:github.com/example/off", False)], RS)


def test_empty_source_key_not_planned():
    with pytest.raises(planner.NoEnabledSources):
        planner.plan([planner.Source("", True)], RS)


def test_titles():
    tasks = planner.plan([A], RS)
    titles = {t.role: t.title for t in tasks}
    assert titles == {"work": f"backfill-v2 work: {A.source_key}",
                      "gate": f"backfill-v2 gate: {A.source_key}"}


def test_title_prefix_is_the_classifier_prefix():
    """The verdict classifier keys its idle timeout on this prefix."""
    from neptune_memory.backfill import verdict
    for t in planner.plan([A], RS):
        assert t.title.startswith(verdict.TITLE_PREFIX)
        assert verdict.deadline_for(t.title) is not None


def test_brief_header():
    iri = "https://g.example/task/" + planner.task_id(RS, A.source_key, "work")
    d = planner.brief(iri, "9.9.9")
    assert d.startswith("requires neptune-memory >= 9.9.9")
    assert f"```\nneptune-memory-backfill exec --task {iri}\n```" in d


def test_bookkeeping_id_is_deterministic_and_not_a_source_task():
    b = planner.bookkeeping_id(RS)
    assert b == planner.bookkeeping_id(RS)
    assert b not in {t.id for t in planner.plan([A, B], RS)}


# ── template ledger: v2-pin detection ───────────────────

@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "template-ledger.json"
    path.write_text(json.dumps({"8": {"engine": "llm"}, "9": {"engine": "llm"},
                                "10": {"engine": "backfill-v2"},
                                "11": {"engine": "backfill-v2"}}))
    monkeypatch.setattr(server, "_TEMPLATE_LEDGER", path)
    return path


def test_first_v2_number_is_smallest_v2_key(ledger):
    assert server._first_v2_template_number() == 10


@pytest.mark.parametrize("tv,v2", [(10, True), (11, True), (12, True), (9, False),
                                   ("10", False), (True, False), (None, False), (10.0, False)])
def test_is_v2_pin(ledger, tv, v2):
    assert server._is_v2_pin(tv) is v2


def test_no_ledger_every_pin_legacy(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "_TEMPLATE_LEDGER", tmp_path / "absent.json")
    assert server._first_v2_template_number() is None
    assert server._is_v2_pin(10 ** 6) is False


def test_ledger_without_v2_entry_every_pin_legacy(tmp_path, monkeypatch):
    p = tmp_path / "l.json"
    p.write_text(json.dumps({"8": {"engine": "llm"}}))
    monkeypatch.setattr(server, "_TEMPLATE_LEDGER", p)
    assert server._is_v2_pin(9) is False


def test_shipped_tree_first_v2_number_is_ten():
    """The tree ships the v2 template and its ledger entry: the first v2
    number is the ledger's v2 key, 10, so a pin ``pin`` writes is planned in
    code."""
    assert server._first_v2_template_number() == 10
    assert server._is_v2_pin(10) and not server._is_v2_pin("8")


# ── _decompose branch ───────────────────────────────────────────────────

PID = "PR-0000aaaa"
RUN = "S-0000bbbb0000"
PROJECT = "S-0000cccc"
DIGEST = "d" * 64


class _Decompose:
    """Fakes for every graph call _decompose makes on either path."""

    def __init__(self, monkeypatch, *, template_version, sources=(), body="b", digest=DIGEST):
        self.stored = []
        self.dag_calls = []
        self.submitted = []
        self.source_reads = []

        def q(cypher, params=None):
            if "AS abstract" in cypher:
                return [{"title": "Proc", "abstract": "ABS"}]
            if "AS body" in cypher:
                return [{"body": body, "source": "", "template_version": template_version,
                         "template_digest": digest}]
            if V.MEMORY_SOURCE_REGISTRATION in cypher:
                self.source_reads.append((cypher, params))
                return [dict(s) for s in sources]
            if V.MEMORY_CONSTRAINT in cypher or V.MEMORY_DECISION in cypher:
                return []
            raise AssertionError(f"unexpected read: {cypher[:80]}")

        def store(doc, validate=True):
            self.stored.append(doc)
            return {"id": "https://g.example/task/T-0000cccc"}

        def dag(tasks, scope_id, max_retries=3):
            self.dag_calls.append((tasks, scope_id))
            return tasks[0]["id"], len(tasks)

        def sub(task_id, echo=False, validate=True):
            self.submitted.append(task_id)
            return json.dumps({"status": "submitted", "task_id": task_id, "dispatch_gen": 1})

        monkeypatch.setattr(server, "_query_read", q)
        monkeypatch.setattr(server, "_store_jsonld", store)
        monkeypatch.setattr(server, "_set_status", lambda *a, **k: None)
        monkeypatch.setattr(server, "_resolve_walk_scopes", lambda s, w: [s])
        monkeypatch.setattr(server, "write_task_dag_atomic", dag)
        monkeypatch.setattr(server, "Submit", sub)
        monkeypatch.setattr(server, "_dispatch_file_present", lambda iri, gen: True)

    def run(self, engine_key=None, inputs=None):
        """``engine_key`` defaults to the one ``step`` passes for this pin
        (the v2 planner refuses a run without it, design R42)."""
        if inputs is None:
            inputs = {"engine_key": engine_key if engine_key is not None
                      else P.engine_key(G._resolve_id(PROJECT), DIGEST)}
        return json.loads(server._decompose(PID, RUN, inputs=inputs, context_scope_id=PROJECT))


#: Each family's watermark kind, from the registry's own map.
from neptune_memory.backfill.register import KIND as _KIND  # noqa: E402


def _reg(rid, key, enabled, tagged=True):
    """A registration row as registry.READ returns it (v2 pins plan
    contract-2 registrations only)."""
    adapter, root = key.split(":", 1)
    return {"id": rid, "source_key": key, "adapter": adapter, "root_id": root,
            "enabled": enabled, "watermark": None,
            "watermark_kind": _KIND[adapter],
            "checked_at": None, "fetch": None, "fetch_command": None,
            "fetch_command_sha256": None,
            "description": "A source.\nnm-reg v2 | contract=2 | disabled=none" if tagged else "A source."}


_REGS = [_reg("https://g.example/entity/X-a", "code:github.com/example/pkg-a", True),
         _reg("https://g.example/entity/X-b", "github:github.com/example/pkg-b", True),
         _reg("https://g.example/entity/X-c", "code:github.com/example/off", False),
         _reg("https://g.example/entity/X-d", "code:github.com/example/str", "true")]


def test_legacy_pin_stays_on_llm_path(monkeypatch, ledger):
    f = _Decompose(monkeypatch, template_version="8", sources=_REGS)
    r = f.run()
    assert "error" not in r, r
    assert f.dag_calls == [] and f.source_reads == []
    assert f.stored and f.stored[-1]["title"] == "DECOMPOSE: Proc"
    assert f.submitted == ["https://g.example/task/T-0000cccc"]


def test_v2_pin_without_ledger_entry_stays_legacy(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_TEMPLATE_LEDGER", tmp_path / "absent.json")
    f = _Decompose(monkeypatch, template_version=10, sources=_REGS)
    f.run()
    assert f.dag_calls == [] and f.stored


def test_v2_pin_routes_code_planner(monkeypatch, ledger):
    f = _Decompose(monkeypatch, template_version=10, sources=_REGS)
    r = f.run()
    assert "error" not in r, r
    assert f.stored == [] and f.submitted == [], "v2 path must not write a DECOMPOSE prompt"
    (tasks, scope), = f.dag_calls
    run_iri = G._resolve_id(RUN)
    assert scope == run_iri
    titles = sorted(t["title"] for t in tasks)
    assert titles == ["DECOMPOSE: Proc",
                      "backfill-v2 gate: code:github.com/example/pkg-a",
                      "backfill-v2 gate: github:github.com/example/pkg-b",
                      "backfill-v2 work: code:github.com/example/pkg-a",
                      "backfill-v2 work: github:github.com/example/pkg-b"]
    book = next(t for t in tasks if t["title"].startswith("DECOMPOSE: "))
    assert book["status"] == "done" and not book.get("depends_on")
    assert book["id"] == G._resolve_id(planner.bookkeeping_id(run_iri))
    for t in tasks:
        if t is book:
            continue
        assert t["status"] == "backlog"
        role, key = t["title"][len("backfill-v2 "):].split(": ", 1)
        assert t["id"] == G._resolve_id(planner.task_id(run_iri, key, role))
        assert t["description"].startswith("requires neptune-memory >= ")
        assert f"exec --task {t['id']}" in t["description"]
    assert r["task_id"] == book["id"] and r["status"] == "done"
    assert r["planner"] == "backfill-v2"


def test_v2_source_read_is_bounded_and_scoped(monkeypatch, ledger):
    f = _Decompose(monkeypatch, template_version=10, sources=_REGS)
    f.run()
    (cypher, params), = f.source_reads
    assert "LIMIT" in cypher
    assert G._resolve_id(PROJECT) in json.dumps(params)
    assert V.DCTERMS_IS_PART_OF in cypher


def test_v2_source_read_is_ordered(monkeypatch, ledger):
    f = _Decompose(monkeypatch, template_version=10, sources=_REGS)
    f.run()
    (cypher, _), = f.source_reads
    assert cypher.index("ORDER BY") < cypher.index("LIMIT")


def test_v2_too_many_sources_refused_not_truncated(monkeypatch, ledger):
    """A project with more registrations than the read's
    bound is refused with a plain line, never planned from a partial list."""
    many = [_reg(f"x{i}", f"code:github.com/example/k{i:04d}", True)
            for i in range(server._V2_SOURCE_LIMIT + 1)]
    f = _Decompose(monkeypatch, template_version=10, sources=many)
    r = f.run()
    assert "error" in r and "too many sources" in r["error"].lower(), r
    assert f.dag_calls == []
    (cypher, _), = f.source_reads
    assert f"LIMIT {server._V2_SOURCE_LIMIT + 1}" in cypher


def test_v2_string_enabled_is_not_enabled(monkeypatch, ledger):
    """design R11: memory:enabled is a boolean; a string is malformed."""
    f = _Decompose(monkeypatch, template_version=10, sources=_REGS)
    f.run()
    (tasks, _), = f.dag_calls
    assert not any("code:str" in t["title"] or "code:off" in t["title"] for t in tasks)


def test_v2_zero_enabled_reply(monkeypatch, ledger):
    f = _Decompose(monkeypatch, template_version=10,
                   sources=[_reg("x", "code:github.com/example/off", False)])
    r = f.run()
    assert "error" in r and "no source is switched on" in r["error"].lower(), r
    assert f.dag_calls == [] and f.stored == [] and "submit_error" not in r


def test_v2_pin_with_untagged_registration_blocks(monkeypatch, ledger):
    """design R41/R42: an enabled registration without the contract=2
    line blocks the v2 plan with one plain line; nothing is written."""
    regs = _REGS + [_reg("https://g.example/entity/X-u", "code:github.com/example/legacy", True,
                         tagged=False)]
    f = _Decompose(monkeypatch, template_version=10, sources=regs)
    r = f.run()
    assert "error" in r and "needs to be moved to the new backfill first" in r["error"], r
    assert r.get("cause") == "needs-migration"
    assert f.dag_calls == [] and f.stored == [] and f.submitted == []


def test_v2_pin_untagged_but_disabled_does_not_block(monkeypatch, ledger):
    regs = _REGS + [_reg("https://g.example/entity/X-u", "code:github.com/example/legacy", False,
                         tagged=False)]
    f = _Decompose(monkeypatch, template_version=10, sources=regs)
    r = f.run()
    assert "error" not in r, r
    (tasks, _), = f.dag_calls
    assert not any("code:legacy" in t["title"] for t in tasks)


# ── engine_key (design R42; test plan g_planner::test_step_passes_engine_key_and_planner_accepts) ──

@pytest.mark.parametrize("inputs", [{}, {"engine_key": ""}, {"engine_key": "0" * 16},
                                    {"engine_key": 12345}, {"engine_key": "caf\u00e9" * 4}])
def test_v2_planner_refuses_without_matching_engine_key(monkeypatch, ledger, inputs):
    """A v2 pin is planned only when started by ``step`` for this
    project and this pin: no, an empty, a wrong or a non-string ``engine_key``
    is refused with a plain line, before any read; nothing is written."""
    f = _Decompose(monkeypatch, template_version=10, sources=_REGS)
    r = f.run(inputs=inputs)
    assert r.get("error") == server._V2_ENGINE_KEY_WORDS, r
    assert r.get("cause") == "engine-key" and r.get("planner") == "backfill-v2"
    assert f.dag_calls == [] and f.stored == [] and f.submitted == [] and f.source_reads == []
    assert owner_text_ok(r["error"])


def test_v2_engine_key_is_bound_to_project_and_digest(monkeypatch, ledger):
    """The key ``step`` would pass for another project, or for another pin
    digest of this project, is refused."""
    other = P.engine_key(G._resolve_id("S-0000dddd"), DIGEST)
    f = _Decompose(monkeypatch, template_version=10, sources=_REGS)
    assert f.run(engine_key=other).get("cause") == "engine-key"
    f = _Decompose(monkeypatch, template_version=10, sources=_REGS, digest="e" * 64)
    assert f.run().get("cause") == "engine-key"
    assert f.dag_calls == []


def test_v2_pin_without_digest_uses_empty_digest(monkeypatch, ledger):
    """A version with no ``template_digest`` keys on the empty digest, as
    ``step`` does from ``PinState.template_digest`` (default "")."""
    f = _Decompose(monkeypatch, template_version=10, sources=_REGS, digest=None)
    r = f.run(engine_key=P.engine_key(G._resolve_id(PROJECT), ""))
    assert "error" not in r, r
    assert f.dag_calls


def test_legacy_pin_ignores_engine_key(monkeypatch, ledger):
    """A legacy pin never reaches the check (its inputs go to the signature
    validator as before)."""
    f = _Decompose(monkeypatch, template_version="8", sources=_REGS)
    r = f.run(inputs={})
    assert "error" not in r, r
    assert f.dag_calls == [] and f.stored



def test_v2_fault_before_batch_writes_nothing(monkeypatch, ledger):
    calls = []

    def fp(point, k=None):
        calls.append(point)
        if point == "planner_before_batch":
            raise SystemExit(99)

    monkeypatch.setattr(server, "_bf2_fault_point", fp)
    f = _Decompose(monkeypatch, template_version=10, sources=_REGS)
    with pytest.raises(SystemExit):
        f.run()
    assert calls == ["planner_before_batch"] and f.dag_calls == []


# ── write_task_dag_atomic ───────────────────────────────

class _Capture:
    """Capture the one batch write_task_dag_atomic sends; fake its reads."""

    def __init__(self, monkeypatch, *, existing=(), won=None, conflict_first=False):
        self.batches = []
        self.reads = []
        self.existing = set(existing)
        self.won = won
        self.conflicts = 1 if conflict_first else 0

        def read(cypher, params=None):
            self.reads.append((cypher, params))
            if "AS id" in cypher and params and "ids" in params:
                return [{"id": i} for i in params["ids"] if i in self.existing]
            if "RETURN n.id AS id" in cypher:  # scope exists
                return [{"id": params["id"]}]
            return []

        def query(cypher, params=None, retry_on_conflict=False):
            self.batches.append((cypher, params, retry_on_conflict))
            if self.conflicts:
                self.conflicts -= 1
                raise _Conflict()
            n = self.won if self.won is not None else cypher.count("MERGE (n")
            return [{"won": n}]

        monkeypatch.setattr(G, "_query_read", read)
        monkeypatch.setattr(G, "_query", query)
        monkeypatch.setattr(G, "_embed", lambda text: [0.0] * 4)
        monkeypatch.setattr(G, "_validate_embedding", lambda e: None)
        monkeypatch.setattr(G, "_get_session_id", lambda: None)
        monkeypatch.setattr(G, "_ensure_agent_node", lambda: "https://g.example/actor/AG-1")
        monkeypatch.setattr(G, "_ensure_person_node", lambda: None)
        monkeypatch.setattr(G, "_is_conflict", lambda e: isinstance(e, _Conflict))
        monkeypatch.setattr(G.time, "sleep", lambda s: None)


class _Conflict(Exception):
    pass


def _dag(ids=True):
    rs = G._resolve_id(RUN)
    w = G._resolve_id(planner.task_id(rs, "k", "work"))
    g = G._resolve_id(planner.task_id(rs, "k", "gate"))
    tasks = [{"ref": "work", "title": "backfill-v2 work: k", "description": "dw"},
             {"ref": "gate", "title": "backfill-v2 gate: k", "description": "dg",
              "depends_on": ["work"]}]
    if ids:
        tasks[0]["id"], tasks[1]["id"] = w, g
    return tasks, w, g


def test_dag_caller_ids_used(monkeypatch):
    cap = _Capture(monkeypatch)
    tasks, w, g = _dag()
    root, n = G.write_task_dag_atomic(tasks, RUN)
    assert (root, n) == (w, 2)
    (cypher, params, _), = cap.batches
    assert w in json.dumps(params) and g in json.dumps(params)


def test_dag_merges_on_create_with_witness(monkeypatch):
    cap = _Capture(monkeypatch)
    tasks, w, g = _dag()
    G.write_task_dag_atomic(tasks, RUN)
    (cypher, params, retry), = cap.batches
    nonce = G._CREATE_GUARD_NONCE
    assert "CREATE (n:" not in cypher, "tasks must be MERGEd, never blind-CREATEd"
    assert cypher.count("MERGE (n:") == 2
    assert cypher.count(f"ON CREATE SET n += ") == 2
    assert f"n.`{nonce}` = " in cypher
    assert f"REMOVE m.`{nonce}`" in cypher
    # The outer attempt loop owns conflict retries (it decides whether ids are
    # reused); no second retry layer inside the batch.
    assert retry is False


def test_dag_every_edge_statement_gated_on_witness(monkeypatch):
    cap = _Capture(monkeypatch)
    tasks, _, _ = _dag()
    G.write_task_dag_atomic(tasks, RUN)
    cypher = cap.batches[0][0]
    nonce = G._CREATE_GUARD_NONCE
    for stmt in cypher.split("\nWITH 1 AS _\n"):
        if "]->(" in stmt and "CREATE (" in stmt:
            assert f"`{nonce}` = $" in stmt, f"edge statement not witness-gated: {stmt[:160]}"


def test_dag_scope_by_edge_only(monkeypatch):
    cap = _Capture(monkeypatch)
    tasks, _, _ = _dag()
    G.write_task_dag_atomic(tasks, RUN)
    cypher, params, _ = cap.batches[0]
    assert V.MEMORY_SCOPE_ID not in json.dumps(params) and V.MEMORY_SCOPE_ID not in cypher
    assert V.DCTERMS_IS_PART_OF in cypher


def test_dag_legacy_caller_no_scope_id_property(monkeypatch):
    """test_dag_atomic_legacy_shape's unit half: no caller ids -> random ids,
    same shape, still no memory:scope_id."""
    cap = _Capture(monkeypatch)
    tasks, w, g = _dag(ids=False)
    root, n = G.write_task_dag_atomic(tasks, RUN)
    assert n == 2 and root not in (w, g)
    cypher, params, _ = cap.batches[0]
    assert V.MEMORY_SCOPE_ID not in json.dumps(params)
    assert cypher.count("MERGE (n:") == 2


def test_dag_status_per_task(monkeypatch):
    cap = _Capture(monkeypatch)
    tasks, _, _ = _dag()
    tasks[0]["status"] = "done"
    G.write_task_dag_atomic(tasks, RUN)
    params = cap.batches[0][1]
    vals = json.dumps(params)
    assert V.STATUS_DONE in vals and V.STATUS_BACKLOG in vals


def test_dag_rejects_unknown_status(monkeypatch):
    cap = _Capture(monkeypatch)
    tasks, _, _ = _dag()
    tasks[0]["status"] = "active"
    with pytest.raises(G.GraphError, match="status"):
        G.write_task_dag_atomic(tasks, RUN)
    assert cap.batches == []


def test_dag_rejects_partial_caller_ids(monkeypatch):
    cap = _Capture(monkeypatch)
    tasks, _, _ = _dag()
    del tasks[1]["id"]
    with pytest.raises(G.GraphError, match="caller ids"):
        G.write_task_dag_atomic(tasks, RUN)
    assert cap.batches == []


def test_dag_replay_with_all_ids_present_writes_nothing(monkeypatch):
    tasks, w, g = _dag()
    cap = _Capture(monkeypatch, existing={w, g})
    root, n = G.write_task_dag_atomic(tasks, RUN)
    assert (root, n) == (w, 2)
    assert cap.batches == [], "a replay of existing caller ids must not send a batch"


def test_dag_partial_existing_caller_ids_refused(monkeypatch):
    tasks, w, g = _dag()
    cap = _Capture(monkeypatch, existing={w})
    with pytest.raises(G.GraphError):
        G.write_task_dag_atomic(tasks, RUN)
    assert cap.batches == []


def test_dag_conflict_retry_reuses_caller_ids(monkeypatch):
    cap = _Capture(monkeypatch, conflict_first=True)
    tasks, w, g = _dag()
    G.write_task_dag_atomic(tasks, RUN)
    assert len(cap.batches) == 2
    for _c, params, _r in cap.batches:
        s = json.dumps(params)
        assert w in s and g in s


def test_dag_lost_race_reads_back_as_replay(monkeypatch):
    """Zero won rows: another writer created the same ids. With caller ids
    that is the replay answer, not an error and not a second write."""
    tasks, w, g = _dag()
    cap = _Capture(monkeypatch, won=0)
    real_read = G._query_read

    def read(cypher, params=None):
        if cap.batches and params and "ids" in params:
            # after the batch: the other writer's nodes, no token of ours
            return [{"id": i, "w": None} for i in params["ids"]]
        return real_read(cypher, params)

    monkeypatch.setattr(G, "_query_read", read)
    root, n = G.write_task_dag_atomic(tasks, RUN)
    assert (root, n) == (w, 2) and len(cap.batches) == 1


def _batch_nonce(cap):
    """The raw writer token the one batch set ON CREATE."""
    params = cap.batches[0][1]
    (raw,) = {v for k, v in params.items() if re.fullmatch(r"nonce_\d+", k)}
    return raw


def _read_back(cap, monkeypatch, rows_for):
    """After the batch, the id-keyed read-back answers ``rows_for(ids, raw)``."""
    real_read = G._query_read
    writes = []

    def read(cypher, params=None):
        if cap.batches and params and "ids" in params:
            return rows_for(params["ids"], _batch_nonce(cap))
        return real_read(cypher, params)

    monkeypatch.setattr(G, "_query_read", read)
    monkeypatch.setattr(G, "_query_write",
                        lambda c, p=None, retry_on_conflict=False: writes.append((c, p)) or [])
    return writes


def test_a_gated_edge_miss_is_an_error_not_success(monkeypatch):
    """The won count fell short and our RAW
    token is on every task: the MERGEs committed but a gated edge, status or
    Interaction statement matched nothing, so the stage statement never ran.
    That is ``dag_write_incomplete``, never success + embedding_failed, and
    nothing is written to hide it (the token stays for a replay to see)."""
    tasks, w, g = _dag()
    cap = _Capture(monkeypatch, won=0)
    writes = _read_back(cap, monkeypatch, lambda ids, raw: [{"id": i, "w": raw} for i in ids])
    with pytest.raises(G.GraphError, match=r"^dag_write_incomplete: "):
        G.write_task_dag_atomic(tasks, RUN)
    assert writes == [] and len(cap.batches) == 1


def test_a_complete_write_whose_embedding_failed_still_succeeds(monkeypatch):
    """The read-back of a writer that really committed: our STAGED token on
    every task (structure complete, only the embedding zero-rowed). Success
    with the staged token removed, re-anchored on the ids."""
    tasks, w, g = _dag()
    cap = _Capture(monkeypatch, won=0)
    writes = _read_back(cap, monkeypatch,
                        lambda ids, raw: [{"id": i, "w": raw + ":staged"} for i in ids])
    assert G.write_task_dag_atomic(tasks, RUN) == (w, 2)
    ((cy, params),) = writes
    assert "REMOVE m.`" in cy and params["staged"] == _batch_nonce(cap) + ":staged"
    assert sorted(params["ids"]) == sorted([w, g])


def test_replay_refuses_a_torn_plan(monkeypatch):
    """Caller ids that all exist but carry a raw writer token were left
    incomplete by an earlier write: never adopted as a replay."""
    tasks, w, g = _dag()
    cap = _Capture(monkeypatch, existing={w, g})
    real_read = G._query_read
    monkeypatch.setattr(G, "_query_read", lambda c, p=None: (
        [{"id": i, "w": "f" * 32} for i in p["ids"]] if p and "ids" in p else real_read(c, p)))
    with pytest.raises(G.GraphError, match=r"^dag_write_incomplete: "):
        G.write_task_dag_atomic(tasks, RUN)
    assert cap.batches == []


def test_replay_adopts_a_complete_plan_with_a_staged_token(monkeypatch):
    """Another writer's staged token (its embedding failed, it has not yet
    removed the token) is a complete plan: the replay answer stands."""
    tasks, w, g = _dag()
    cap = _Capture(monkeypatch, existing={w, g})
    real_read = G._query_read
    monkeypatch.setattr(G, "_query_read", lambda c, p=None: (
        [{"id": i, "w": "f" * 32 + ":staged"} for i in p["ids"]]
        if p and "ids" in p else real_read(c, p)))
    assert G.write_task_dag_atomic(tasks, RUN) == (w, 2)
    assert cap.batches == []


def test_a_scope_deleted_mid_call_writes_nothing(monkeypatch):
    """The scope guard runs before the MERGEs: a scope gone since the pre-read
    stops the batch with nothing written, and the reply is Scope not found."""
    tasks, w, g = _dag()
    cap = _Capture(monkeypatch, won=0)
    calls = {"scope": 0}
    real_read = G._query_read

    def read(cypher, params=None):
        if params and "id" in params and "ids" not in params:
            calls["scope"] += 1
            return [{"id": params["id"]}] if calls["scope"] == 1 else []  # deleted after the pre-read
        if cap.batches and params and "ids" in params:
            return []
        return real_read(cypher, params)

    monkeypatch.setattr(G, "_query_read", read)
    with pytest.raises(G.GraphError, match=r"^Scope not found: "):
        G.write_task_dag_atomic(tasks, RUN)
    stmts = cap.batches[0][0].split("\nWITH 1 AS _\n")
    guard = next(i for i, s in enumerate(stmts) if s.startswith("MATCH (sg {id: $scope"))
    first_merge = next(i for i, s in enumerate(stmts) if s.startswith("MERGE (n:"))
    assert guard < first_merge, stmts[:4]


def test_stage_statement_follows_every_edge_and_status(monkeypatch):
    """The stage statement is after the last edge and status statement; only
    the embeddings and the REMOVE follow it, both gated on the staged token."""
    cap = _Capture(monkeypatch)
    tasks, _, _ = _dag()
    G.write_task_dag_atomic(tasks, RUN)
    cypher, params, _ = cap.batches[0]
    stmts = cypher.split("\nWITH 1 AS _\n")
    nonce = G._CREATE_GUARD_NONCE
    stage = [i for i, s in enumerate(stmts) if f"SET m.`{nonce}` = $staged" in s]
    assert len(stage) == 1, stmts
    (i,) = stage
    assert "WITH count(m) AS c WHERE c = $n_" in stmts[i], stmts[i]
    assert max(j for j, s in enumerate(stmts) if "]->(" in s) < i
    for s in stmts[i + 1:]:
        assert "]->(" not in s and f"`{nonce}` = $staged" in s, s
    raw = _batch_nonce(cap)
    assert {v for k, v in params.items() if re.fullmatch(r"staged_\d+", k)} == {raw + ":staged"}


def test_dag_batch_passes_the_destructive_guard_on_a_shared_graph(monkeypatch):
    """The token REMOVE is id-keyed, so the batch is accepted on
    a non-local graph (CypherBatch.add runs the guard per statement)."""
    cap = _Capture(monkeypatch)
    monkeypatch.setattr(G, "_is_local_endpoint", lambda: False)
    tasks, w, _ = _dag()
    assert G.write_task_dag_atomic(tasks, RUN)[0] == w
    assert len(cap.batches) == 1


# ── run_key rule (the step verb; design R15) ───────────────────────

def _runs(*specs):
    from neptune_memory.backfill.runs import RunInfo
    return [RunInfo(*s) for s in specs]


@pytest.mark.parametrize("case,runs,want", [
    ("no_run", [], "initial"),
    ("unsettled_resumed", [("initial", "2026-11-01T07:00:00Z", 2, 1)], "initial"),
    ("terminal_today", [("initial", "2026-11-01T07:00:00Z", 2, 2, "initial"),
                        ("inc-2026-11-02-1", "2026-11-02T07:00:00Z", 2, 2, "inc-2026-11-02-1"),
                        ("inc-2026-11-02-2", "2026-11-02T08:00:00Z", 2, 2, "inc-2026-11-02-2")],
     "inc-2026-11-02-3"),
    ("terminal_but_not_reported", [("initial", "2026-11-01T07:00:00Z", 2, 2)], "initial"),
    ("settled_with_blocked", [("initial", "2026-11-01T07:00:00Z", 2, 2, "initial")],
     "inc-2026-11-02-1"),
    ("empty_legacy_run_scope", [("initial", "2026-11-01T07:00:00Z", 2, 2, "initial"),
                                ("inc-2026-11-02-1", "2026-11-02T07:00:00Z", 0, 0)],
     "inc-2026-11-02-1"),
    ("repair_not_resumed", [("initial", "2026-11-01T07:00:00Z", 2, 2, "initial"),
                            ("repair-2026-11-02-1", "2026-11-02T07:00:00Z", 2, 0)],
     "inc-2026-11-02-1"),
])
def test_run_key_rule(case, runs, want):
    """``next_run_key``: the newest unsettled run is resumed; a settled run
    (every task terminal or source-blocked, and the status record reports its
    key) is never reused; a run scope without a ``backfill-v2 `` task is not a
    run; a repair key is never resumed."""
    from neptune_memory.backfill.runs import next_run_key
    assert next_run_key(_runs(*runs), today="2026-11-02") == want


def test_run_scope_id_matches_procedure_run():
    """``step`` finds its runs by the id ``ProcedureRun(run_key)`` derives."""
    import inspect
    from neptune_memory import server
    from neptune_memory.backfill import runs
    src = inspect.getsource(server._procedure_run_keyed)
    assert 'f"procedure-run\\x1f{resolved_pid}\\x1f{resolved_target_iri}"' in src
    assert 'f"\\x1f{run_key}".encode()).hexdigest()[:12]' in src
    import hashlib
    pid, tgt = "https://g/procedure/PR-1", "https://g/scope/S-0000456789ab"
    want = hashlib.md5(f"procedure-run\x1f{pid}\x1f{tgt}\x1finitial".encode()).hexdigest()[:12]
    assert runs.run_scope_hex(pid, tgt, "initial") == want
