# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2: the operator end-to-end gate on the sidecar (E tier).

The pipeline as an operator runs it, with this tree's binaries as processes:
the owner's answers through ``record-answers``, the code source through
``register`` (a GitHub root with an ssh remote), the procedure through ``pin``
(the shipped v2 template and ledger), this tree's ``worker-supervisor`` ->
``worker-loop`` -> ``neptune-memory-backfill exec`` -> ``neptune-memory-fetch``
for the work and gate tasks ``step`` hands off, ``status --json`` polled to
done, ``settle``, and the next ``step`` starting an ``inc-`` run that reads
nothing new. The only stand-ins are GitHub's sshd (``operator_e2e.SSH_SHIM``,
because a test has no GitHub sign-in and the code fetcher refuses a
``file:`` remote) and the stub construer (``NM_CONSTRUER=stub:fixed``, local
endpoint only); S3 is the real bucket. See ``test/_bf2/operator_e2e.py``
for how the operator's shell is built.

Rows: done by status within the budget; covered == enumerated == 12 with the
watermark at the head; units listed = fetched = construed = written; claims
and Evidence in the project's harvested scope with their provenance chain back
to the registration; the attended writes are in the operator's Session; a
repeated ``step`` while the run is going plans nothing; after ``settle`` the
next ``step`` starts ``inc-<today>-2``, which writes no unit content and makes
no construer call; ``scope.check()`` clean after the supervisor stops; and no
write verb runs without the session file.
"""
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TEST_DIR))
sys.path.insert(0, str(TEST_DIR.parent))

from _bf2 import operator_e2e as OE  # noqa: E402
from _bf2 import repo_fixture  # noqa: E402
from _bf2 import scope as S  # noqa: E402
from _bf2.exec_g import need_git  # noqa: E402
from _bf2.scope import local_graph, disposable_scope  # noqa: E402,F401  (fixtures)
from neptune_memory import vocab as V  # noqa: E402
from neptune_memory.backfill import nm_lines, registry, settle as ST  # noqa: E402

MIN_COLLECTED = 2

#: Wall-clock budget for one run to reach done (the shard's is larger).
RUN_BUDGET_S = 600
UNITS = 12


@pytest.fixture
def operator(disposable_scope, tmp_path):
    need_git()
    env = OE.build(disposable_scope, tmp_path)
    disposable_scope.s3_exists = OE.s3_exists
    try:
        yield env
    finally:
        env.stop_supervisor()


# ── reads ──────────────────────────────────────────────────────────────────

def _units_and_passes(project):
    rows = S._q(f"MATCH (n:`{V.MEMORY_RESOURCE}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(p {{id: $p}}) "
                f"RETURN n.`{V.DCTERMS_DESC}` AS d LIMIT 500", {"p": project})
    kinds = [nm_lines.parse(r["d"]) for r in rows]
    return (sum(1 for k in kinds if k and k.kind == "nm-unit"),
            sum(1 for k in kinds if k and k.kind == "nm-pass"))


def _harvested(project):
    # ScopeCreate(parent_scope_id=project) links parent -> child by skos:narrower.
    rows = S._q(f"MATCH (p {{id: $p}})-[:`{V.SKOS_NARROWER}`]->(h) "
                f"WHERE h.`{V.RDFS_LABEL}` = 'harvested' RETURN h.id AS id LIMIT 2",
                {"p": project})
    assert len(rows) == 1, rows
    return rows[0]["id"]


def _count(label, scope):
    rows = S._q(f"MATCH (n:`{label}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(s {{id: $s}}) "
                f"RETURN count(n) AS c", {"s": scope})
    return int(rows[0]["c"]) if rows else 0


def _evidence_chains(harvested):
    """Evidence -> construal record -> pass -> unit -> registration, as rows."""
    D = V.PROV_DERIVED_FROM
    return S._q(
        f"MATCH (e:`{V.MEMORY_EVIDENCE}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(h {{id: $h}}) "
        f"MATCH (e)-[:`{D}`]->(rec)-[:`{D}`]->(ps)-[:`{D}`]->(u)-[:`{D}`]->(reg) "
        f"RETURN e.`{V.MEMORY_URI}` AS uri, reg.`{V.MEMORY}source_key` AS source, "
        f"u.`{V.DCTERMS_SOURCE}` AS unit_url LIMIT 50", {"h": harvested})


def _construals(harvested):
    """(model, provider) of every construal record in the harvested scope: the
    model is recorded on each construal (records.construal_doc)."""
    rows = S._q(f"MATCH (r:`{V.MEMORY_RESOURCE}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(h {{id: $h}}) "
                f"RETURN r.`{V.DCTERMS_DESC}` AS d LIMIT 500", {"h": harvested})
    lines = [nm_lines.parse(r["d"]) for r in rows]
    return [(ln.fields.get("model"), ln.fields.get("provider"))
            for ln in lines if ln and ln.kind == "nm-construal"]


def _session_of_generator(node_iri):
    """The Sessions of the Interactions that generated ``node_iri``."""
    rows = S._q(f"MATCH (n {{id: $n}})-[:`{V.PROV_GENERATED_BY}`]->(i:`{V.MEMORY_INTERACTION}`)"
                f"-[:`{V.DCTERMS_IS_PART_OF}`]->(s:`{V.MEMORY_SESSION}`) "
                f"RETURN DISTINCT s.id AS s LIMIT 10", {"n": node_iri})
    return {r["s"] for r in rows}


def _status_record(project):
    rid = S.full_iri(ST.record_id(project))
    rows = S._q(f"MATCH (r {{id: $r}}) RETURN r.`{V.DCTERMS_DESC}` AS d LIMIT 1", {"r": rid})
    return nm_lines.parse(rows[0]["d"]) if rows else None


def _run_keys(env):
    return sorted({str(t.get("run") or "").rsplit(":", 1)[-1] for t in env.tasks()})


def _inc_key(project):
    """The key the next ``step`` must mint (``inc-<today>-<n>``, n = 1 +
    runs settled today, ``initial`` included), with ``today`` read right
    before that ``step`` so a UTC midnight during the first run cannot make
    the expectation stale."""
    from neptune_memory.backfill import runs
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    created = [r.created[:10] for r in runs.list_runs(project) if r.key == "initial"]
    return f"inc-{today}-{2 if created == [today] else 1}"


def _poll_status_done(env, budget):
    import time
    t0, last = time.time(), None
    while time.time() - t0 < budget:
        last = env.status_json()
        if last.get("_exit") == 0 and last.get("verdict") == "done":
            return last, time.time() - t0
        time.sleep(5)
    raise AssertionError(f"status never said done in {budget} s: {last}\n{env.diagnostics()}")


# ── the operator's run ─────────────────────────────────────────────────────

def _set_up(env):
    """Answers, source, pin. Each verb's exit and owner line."""
    st = env.cli("record-answers", "--question", "start",
                 "--answer-file", env.answer_file("start", OE.START))
    assert (st.code, st.out.strip()) == (0, "The answer is recorded."), st
    st = env.cli("record-answers", "--question", "reader_code",
                 "--answer-file", env.answer_file("reader", OE.READER))
    assert (st.code, st.out.strip()) == (0, "The answer is recorded."), st
    st = env.cli("register", "--adapter", "code", "--root", OE.ROOT_ID,
                 "--branch", repo_fixture.BRANCH, "--remote", OE.REMOTE)
    assert (st.code, st.out.strip()) == (0, "The source is set up for the backfill."), st
    st = env.cli("pin", "--project-key", env.project_key)
    assert (st.code, st.out.strip()) == (0, "The project's backfill procedure is set up."), st


def test_operator_runs_code_backfill_end_to_end(operator):
    env = operator
    project = env.scope.id
    _set_up(env)
    reg = registry.read(project)
    assert [s["source_key"] for s in reg.sources] == [f"code:{OE.ROOT_ID}"]
    assert reg.sources[0]["fetch_command"] == (
        f"neptune-memory-fetch code --branch {repo_fixture.BRANCH} "
        f"--remote {OE.REMOTE} -- {OE.ROOT_ID}")
    # The attended writes are in the operator's Session (the file in its cwd).
    me = S.full_iri(env.session)
    assert _session_of_generator(reg.sources[0]["_iri"]) == {me}

    # The supervisor from this tree, then step (hand-off < 60 s).
    env.start_supervisor()
    st = env.cli("step")
    assert st.code == 0 and st.out.strip().endswith("is running in the background."), st
    assert st.seconds < 60, st.seconds
    assert _run_keys(env) == ["initial"]
    tasks_before = sorted(t["id"] for t in env.tasks())
    assert len(tasks_before) == 2, env.tasks()          # one work + one gate task
    # A repeated step while the run is going resumes it and plans nothing.
    st = env.cli("step")
    assert st.code == 0, st
    assert sorted(t["id"] for t in env.tasks()) == tasks_before

    # status --json until done, then the run's tasks.
    rep, waited = _poll_status_done(env, RUN_BUDGET_S)
    print(f"E2E-TIMING initial_done_s={waited:.1f}", flush=True)
    env.wait_done(":initial", 120)
    (src,) = rep["sources"]
    # Covered == enumerated, and listed = fetched = construed = written.
    assert (src["enumerated"], src["covered"], src["missing"]) == (UNITS, UNITS, []), src
    assert src["fetched"] == UNITS, src
    construed = env.construer_units()
    assert len(construed) == len(set(construed)) == UNITS, construed  # each unit once
    assert _units_and_passes(project) == (UNITS, UNITS)
    assert registry.read(project).sources[0]["watermark"] == env.repo.head
    harvested = _harvested(project)
    assert _count(V.MEMORY_DECISION, harvested) == 1
    assert _construals(harvested) == [("stub:fixed", "stub")] * UNITS
    chains = _evidence_chains(harvested)
    assert chains, "no Evidence with a full provenance chain"
    c06 = env.repo.commits["c06"]
    assert {c["source"] for c in chains} == {f"code:{OE.ROOT_ID}"}, chains
    assert any(c06 in (c["uri"] or "") for c in chains), chains
    assert all((c["unit_url"] or "").startswith(f"https://github.com/{OE.REPO}/commit/")
               for c in chains), chains
    # The registered remote really ran, through the code host's ssh.
    calls = env.ssh_calls()
    assert calls and all(c["ok"] and c["path"] == f"/{OE.REPO}.git" for c in calls), calls
    # The gate settled the run; settle again by hand reports it.
    st = env.cli("settle")
    assert st.code == 0, st
    assert _status_record(project).fields["reported"] == "initial"

    # The next step starts an inc- run that reads nothing new.
    units, calls_before = _units_and_passes(project), env.construer_calls()
    decisions = _count(V.MEMORY_DECISION, harvested)
    key = _inc_key(project)
    st = env.cli("step")
    assert st.code == 0, st
    assert _run_keys(env) == sorted(["initial", key]), env.tasks()
    waited = env.wait_done(f":{key}", RUN_BUDGET_S)
    print(f"E2E-TIMING inc_done_s={waited:.1f}", flush=True)
    _poll_status_done(env, 120)
    assert registry.read(project).sources[0]["watermark"] == env.repo.head
    assert env.construer_calls() == calls_before
    assert _units_and_passes(project) == units
    assert _count(V.MEMORY_DECISION, harvested) == decisions
    st = env.cli("settle")
    assert st.code == 0, st
    assert _status_record(project).fields["reported"] == key

    # Quiescence, then the explicit footprint check; teardown repeats it.
    env.stop_supervisor()
    findings = env.scope.check()
    assert findings == [], findings
    for s in env.steps:
        print(f"E2E-TIMING step rc={s.code} s={s.seconds:.1f} {' '.join(s.argv[2:3] + s.argv[5:7])}")


def test_write_verbs_refuse_without_the_session_file(operator):
    """Without the launcher-written session file a write verb exits 1 with the
    plain line and writes nothing: the file is what the launcher supplies, not a
    bypass of the verbs' own check."""
    env = operator
    (env.run_dir / "neptune-memory-state" / "session-id").unlink()
    st = env.cli("record-answers", "--question", "start",
                 "--answer-file", env.answer_file("start", OE.START))
    assert st.code == 1, st
    assert st.out.strip().startswith("This command has to be run from the assistant's session"), st
    st = env.cli("register", "--adapter", "code", "--root", OE.ROOT_ID,
                 "--branch", repo_fixture.BRANCH, "--remote", OE.REMOTE)
    assert st.code == 1, st
    assert registry.read(env.scope.id).sources == []
    assert _count(V.MEMORY_DECISION, env.scope.id) == 0


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
