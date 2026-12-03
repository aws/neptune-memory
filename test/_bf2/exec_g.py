# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Sidecar fixtures for the v2 executor (G/C tier).

``exec_env`` extends ``writer_env`` (FX-S3, pinned session, v2 tags, the
project's harvested scope, a contract-2 code registration ``code:pkg``) with:

* FX-REPO-LOCAL (``repo_fixture``): 12 first-parent commits, one with a
  ``DECISION:`` line; git must be present (the shard sets ``NM_REQUIRE_GIT=1``);
* a temporary template ledger whose first v2 number is 10 (the shipped one
  has the same number; this one keeps the fixture's own body) and a v2 pin: a
  Procedure whose body carries the ``construal-rules``
  block, its version's ``memory:template_version`` = 10;
* ``plan(run_key)``: the real ``ProcedureRun`` (the code planner),
  which writes the work and gate task and their dispatch files;
* ``claim(task)``: the supervisor's ``Claim`` (the test plays the supervisor:
  only the supervisor claims; the executor never does);
* ``run(task)``: the real executor in-process, over the real graph store, the
  real coverage reads, watermark CAS and settle, with three seams: the code
  fetcher on the fixture (``fetch_proc.LocalFetch``, the same contract the
  ``bin/neptune-memory-fetch`` child serves), the pin state (the ledger is
  temporary) and the stub construer (no Bedrock in CI).

Dispatch files are released before ``disposable_scope``'s leftover check.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pytest

from _bf2 import repo_fixture, scope as S
from _bf2.writer_g import RULES, WriterEnv, writer_env  # noqa: F401  (fixture)
from neptune_memory import server
from neptune_memory import vocab as V
from neptune_memory.backfill import _stub_construer, executor as EX, fetch_proc as FP
from neptune_memory.backfill.fetchers import code as fc

V2 = 10
BODY = ("Backfill v2 pin (test).\n\n## Construal rules\n\n"
        "```construal-rules nm-norun reason=model-prompt\n" + RULES + "\n```\n")


class GDeps(EX.Deps):
    """The production deps with the three test seams."""

    def __init__(self, env: "ExecEnv"):
        self.env = env

    def pin(self, project):
        return SimpleNamespace(pinned=True, v2=True, version_id=self.env.version_id)

    def tags(self):
        return self.env.w.tags

    def harvested(self, project):
        return self.env.w.harvested

    def store(self):
        return self.env.w.store

    def construer(self):
        return _stub_construer.StubConstruer(self.env.mode, log_path=str(self.env.w.log))

    def fetch(self, entry):
        return FP.LocalFetch(FP.Session(self.env.fetcher(), "code"))

    def repo(self, entry):
        return self.env.fetcher()


@dataclass
class ExecEnv:
    w: WriterEnv
    repo: object
    mirror: Path
    procedure: str
    version_id: str
    mode: str = "fixed"
    runs: list = field(default_factory=list)

    def fetcher(self):
        args = fc.CodeArgs(root_id="pkg", branch=repo_fixture.BRANCH, remote=self.repo.url,
                           argv=())
        return fc.CodeFetcher(args, self.mirror,
                              runner=fc.GitRunner(allow_file=True, source_key="code:pkg"))

    def plan(self, run_key: str) -> dict:
        # The engine_key step passes (R42); this pin carries no digest.
        from neptune_memory.backfill import pin
        r = json.loads(server.ProcedureRun(procedure_id=self.procedure,
                                           scope_id=self.w.scope.id, run_key=run_key,
                                           inputs={"engine_key": pin.engine_key(
                                               self.w.scope.id, "")}))
        assert "error" not in r, r
        run = S.full_iri(r["run_scope_id"])
        rows = S._q(f"MATCH (t:`{V.MEMORY_TASK}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(r {{id: $r}}) "
                    f"WHERE t.`{V.DCTERMS_TITLE}` STARTS WITH 'backfill-v2 ' "
                    f"RETURN t.id AS id, t.`{V.DCTERMS_TITLE}` AS title LIMIT 10", {"r": run})
        tasks = {row["title"].split(" ", 2)[1].rstrip(":"): row["id"] for row in rows}
        out = {"run": run, "key": run_key, **tasks}
        self.runs.append(out)
        return out

    def task(self, tid: str) -> dict:
        rows = S._q(f"MATCH (t {{id: $t}}) OPTIONAL MATCH (t)-[:`{V.MEMORY_STATUS}`]->(s) "
                    f"RETURN s.id AS status, t.`{V.MEMORY_DISPATCH_GEN}` AS gen, "
                    f"t.`{V.MEMORY_OUTCOME}` AS outcome LIMIT 1", {"t": tid})
        return rows[0] if rows else {}

    def claim(self, tid: str) -> None:
        gen = self.task(tid).get("gen")
        r = json.loads(server.Claim(tid, gen=gen, mode="status"))
        assert "error" not in r, r

    def run(self, tid: str, cwd: Path) -> EX.Result:
        return EX.Executor(tid, deps=GDeps(self), cwd=cwd, heartbeat_s=3600).run()

    def requeue(self, tid: str) -> None:
        """What the supervisor's requeue or ``settle --retry`` does to a
        task a crashed attempt left: blocked, back to backlog, Submit."""
        if self.task(tid).get("status") == V.STATUS_ACTIVE:
            r = json.loads(server.TaskUpdate(tid, status="blocked", outcome="[lost] test reap"))
            assert "error" not in r, r
        r = json.loads(server.TaskUpdate(tid, status="backlog"))
        assert "error" not in r, r
        r = json.loads(server.Submit(tid))
        assert "error" not in r, r

    def construer_calls(self) -> int:
        return self.w.construer_calls()


def need_git() -> None:
    if repo_fixture.git_available():
        return
    if os.environ.get("NM_REQUIRE_GIT") == "1":
        pytest.fail("git not available")
    pytest.skip("git not available")


@pytest.fixture
def exec_env(writer_env, disposable_scope, tmp_path, monkeypatch):
    need_git()
    ledger = tmp_path / "template-ledger.json"
    ledger.write_text(json.dumps({"8": {"engine": "llm"}, str(V2): {"engine": "backfill-v2"}}))
    monkeypatch.setattr(server, "_TEMPLATE_LEDGER", ledger)
    monkeypatch.setenv("NEPTUNE_MEMORY_DECOMPOSE_AWAIT_TIMEOUT", "1")
    repo = repo_fixture.build(tmp_path / "fx")
    pid = json.loads(server.ProcedureCreate("bf2 exec pin", BODY,
                                            scope_id=disposable_scope.id))["id"]
    pid = S.full_iri(pid)
    rows = S._q(f"MATCH (p {{id: $p}})-[:`{V.IANA_LATEST_VER}`]->(v) "
                f"SET v.`{V.MEMORY_TEMPLATE_VER}` = $tv RETURN v.id AS vid",
                {"p": pid, "tv": V2})
    env = ExecEnv(w=writer_env, repo=repo, mirror=tmp_path / "mirror.git", procedure=pid,
                  version_id=rows[0]["vid"])
    yield env
    disposable_scope.release_dispatch()
