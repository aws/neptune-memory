# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Row 31 redaction against the sidecar (design R38).

G tier: runs only against the local sidecar, inside
``disposable_scope``, whose teardown fails the test on any write outside the
scope's footprint.

* A legacy write path (``TaskCreate``'s description goes through
  ``graph._redact_secrets``) stores the extended-pattern markers, never the
  GitHub token or the JWT, and still writes when detect-secrets is missing.
* A v2 harvested write refused for a missing scanner leaves nothing behind:
  the CLI exits 3 with the plain line and the scope's footprint is unchanged.
"""
import json
import os
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TEST_DIR))
sys.path.insert(0, str(TEST_DIR.parent))

from _bf2.scope import footprint, local_graph, disposable_scope  # noqa: E402,F401  (fixtures)
from neptune_memory import graph as G  # noqa: E402
from neptune_memory import server  # noqa: E402
from neptune_memory.backfill import cli, redaction  # noqa: E402

MIN_COLLECTED = 2

GHP = "gh" + "p_" + "Fk3" * 12
JWT = ("ey" + "JhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" + "."
       + "ey" + "JzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkZha2UifQ" + "."
       + "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c")


def _short(iri: str) -> str:
    return iri.rsplit("/", 1)[-1]


def test_legacy_write_stores_markers_without_scanner(disposable_scope, monkeypatch):
    monkeypatch.setattr(G, "_get_secrets_scanner", lambda: False)
    monkeypatch.setattr(G, "_scanner_missing_reported", set())
    r = json.loads(server.TaskCreate(title="row 31 legacy write",
                                     description=f"token {GHP} jwt {JWT}",
                                     scope_id=disposable_scope.id))
    assert "id" in r, r
    rows = G._query_read(f"MATCH (t {{id: $id}}) RETURN t.`{G.DCTERMS_DESC}` AS d",
                         {"id": r["id"]})
    stored = rows[0]["d"]
    assert GHP not in stored and JWT not in stored
    assert "[REDACTED:GitHub Token]" in stored and "[REDACTED:JSON Web Token]" in stored


def test_harvested_refusal_writes_nothing(disposable_scope, monkeypatch, capsys):
    monkeypatch.setattr(G, "_get_secrets_scanner", lambda: False)
    before = footprint(disposable_scope.id)
    reached = []

    def step(ctx):
        body = redaction.redact_harvested(f"commit message with {GHP}")
        reached.append(1)  # the write below must never run
        server.TaskCreate(title="harvested", description=body, scope_id=ctx.scope_iri)
        return cli.OK

    code = cli.main(["step", "--scope", _short(disposable_scope.id)],
                    environ=dict(os.environ), handlers={"step": step})
    out = capsys.readouterr()
    assert code == cli.NEEDS_PERSON, (out.out, out.err)
    assert reached == []
    assert out.out.strip() == redaction.SCANNER_MISSING
    assert footprint(disposable_scope.id) == before


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
