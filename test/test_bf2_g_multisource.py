# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 with two sources in one project, on the sidecar (G tier).

Every other G module reads one source. These rows run the real registry,
writer, coverage reads, ``status`` (text, ``--json``, ``--diagnose``),
``disable``/``enable``, the weekly report and, for some rows, the real
executor and planner, on projects with two sources, with the stub
construer (no Bedrock) and contract-level fake fetchers over fixed units
(``ListFetcher``), so no git, no gh and no network.

Scenarios (``SCENARIOS``):

* ``github_shared``: github:github.com/example/a and github:github.com/example/b
  both list one pull request under the same canonical URL (as when one
  repository is registered under its old and its new name), each with its
  own text, so the bodies differ. Each source also reads one pull request
  of its own.
* ``code_two_roots``: code:github.com/example/repo-a and
  code:github.com/example/repo-b both hold one commit (same sha, same
  bytes, two canonical URLs, as a repository and its fork).
* ``issue_code``: an issue quotes a commit's URL in its text only (no linked
  prior); the commit is read by a code source.
* ``github_code``: a pull request and its commit, linked both ways (the pull
  request lists its commits, the commit's subject ends with ``(#N)``): the
  family written second is shown the first's claims (delta construal).

Orders: A then B, B then A, and batches interleaved (A1, B1, A2, B2), with
both manifests written before either source writes (two sources listed at
the same time). The executor reads one source per work task; interleaving
two attempts in one process would need them to step each other, so the
interleaved order runs at the writer level, in the executor's own sequence
(``unit_iri`` for the manifest before the first unit, then one
``Writer.run`` per batch).

Invariants after every order (``_check``): each source done N of N with its
own model-call and token numbers (each source's stub reports its own
token count per call); coverage recorded per (source, item); each item with
its own body construed once, by its own source, and never in the other's
prompts; replaying either source in the same run writes nothing at all
(whole-graph snapshot) and calls no model; a new run of either source makes
no model call and writes no item records; ``status``, ``--diagnose`` and the
weekly report name both sources and pass the plain-language check.

Separate rows: switching one source off and on leaves the other's records
and status untouched; a v1 concept both sources adopt (both listed before
either wrote) keeps one chain, each source reading its own pass (the
own-unit read skip never skips a read on a concept another source can
write); the second family of a pull request and its commit is shown the
first's claims, both orders; the executor end to end on two sources, both
orders, and its second run.

In ``github_shared`` the second source is shown the first's claims for the
pull request's own URL, and the stub construer leaves out a claim its prior
quotes, as a model is asked to (``construal.PRIOR_HEADER``); so no decision
and no open question is recorded twice in the project (asserted). The other
scenarios print the counts only.

``test_an_identical_body_is_construed_once_per_source`` pins what the
product does today: no construal is reused across sources (each source keeps
its own unit), so an identical body read by two sources is construed by each.
Whether a project should construe such a body only once is an open design
decision; an implementation that adds reuse fails this test, which then
changes with that decision.
"""
from __future__ import annotations

import argparse
import io
import json
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import List

import pytest

TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TEST_DIR))
sys.path.insert(0, str(TEST_DIR.parent))

from _bf2 import scope as S  # noqa: E402
from _bf2 import writer_g as WG  # noqa: E402
from _bf2.scope import local_graph, disposable_scope  # noqa: E402,F401  (fixtures)
from neptune_memory import graph as G  # noqa: E402
from neptune_memory import server  # noqa: E402
from neptune_memory import vocab as V  # noqa: E402
from neptune_memory.backfill import (  # noqa: E402
    _stub_construer, cli, construal, coverage, executor as EX, fetch_proc as FP, nm_lines,
    records as R, register, registry, status as ST, switch, tags as T, watermark_kinds as wk,
    writer as W,
)
from neptune_memory.backfill.fetchers import code as fc  # noqa: E402
from neptune_memory.backfill.fetchers import docs_core  # noqa: E402
from neptune_memory.backfill.fetchers import github as fg  # noqa: E402
from neptune_memory.backfill.owner_text import owner_text_ok  # noqa: E402
from neptune_memory.backfill.units import Unit, UnitRef  # noqa: E402

# Lower than the tree this was ported from: the scenarios use GitHub and code sources only,
# without the source families this repository does not ship (Slack, document folders, code
# reviews), so 5 scenarios became 4.
MIN_COLLECTED = 23

#: 2026-04-02T00:00:00Z in seconds: every fake item's revision is after it.
T0_S = 1775088000
H = 3600
#: A time after every fake item's revision (the run's frozen ``until``).
UNTIL_US = (T0_S + 72 * H) * 1_000_000
#: Tokens each source's stub reports per call (input, output): distinct per
#: source, so a source carrying the other's numbers is seen.
TOKENS = ((70, 50), (30, 20))
#: The branch the code sources' stored commands name (the fake fetcher
#: reads no branch).
BRANCH = "main"
#: The pull request both ``github_shared`` sources list.
SHARED_PR = 7


def _sha(n: int) -> str:
    return f"{n:040x}"


# ── items of each family ───────────────────────────────────────────────────

def _commit(root: str, n: int, text: str, subject: str = "") -> Unit:
    """A commit as the code fetcher gives it: ``git show`` text, and the pull
    request its subject names (``fetchers.code.commit_links``)."""
    sha = _sha(n)
    body = (f"commit {sha}\nAuthor: alice <alice@example.com>\n"
            f"Date:   Thu Apr 2 0{n % 10}:00:00 2026 +0000\n\n"
            f"    {subject or f'Change {n}'}\n\n"
            + "".join(f"    {ln}\n" for ln in text.splitlines())
            + f"\ndiff --git a/f{n} b/f{n}\n--- a/f{n}\n+++ b/f{n}\n@@ -0,0 +1 @@\n+{n}\n")
    ref = UnitRef(adapter="code", root_id=root, unit_id=sha, rev=sha)
    return Unit(ref=ref, canonical_url=fc.GITHUB_COMMIT_URL.format(repo=fc.github_repo(root),
                                                                   sha=sha),
                title=f"{root}: Change {n}", body=body, complete=True,
                linked_urls=fc.commit_links(body, root) or None)


def _item(root: str, kind: str, n: int, text: str, t: int, *, url_repo: str = "",
          links: List[str] = ()) -> Unit:
    """A pull request (``kind`` "pull") or issue ("issues") in the GitHub
    fetcher's document frame (``docs_core.document_text``). ``url_repo``: the
    repository its canonical URL names (default: its own)."""
    repo = fc.github_repo(root)
    rev = (T0_S + t) * 1_000_000
    url = f"{fg.CANONICAL_BASE}{url_repo or repo}/{kind}/{n}"
    body = docs_core.document_text(
        family_label="GitHub", noun="review" if kind == "pull" else "document",
        title=f"Item {n}", where=f"repository {repo}", url=url, editor="alice",
        edited=wk.format_us(rev, "iso-utc-us"), body=text)
    label = "PR" if kind == "pull" else "issue"
    return Unit(ref=UnitRef(adapter="github", root_id=root, unit_id=f"{kind}/{n}", rev=rev),
                canonical_url=url, title=f"{repo}: {label} #{n} Item {n}", body=body,
                complete=True, linked_urls=list(links) or None)


def _command(key: str) -> str:
    adapter, _, root = key.partition(":")
    if adapter == "code":
        return register.code_command(root, BRANCH, None)
    if adapter == "github":
        return fg.canonical_fetch_command(root)
    raise ValueError(key)


@dataclass
class Scenario:
    name: str
    #: source key -> its items in listing order
    sources: dict
    #: item keys whose body is identical to an item of the other source
    identical: frozenset = frozenset()


def _scenario(name: str) -> Scenario:
    if name == "github_shared":
        ra, rb = "github.com/example/a", "github.com/example/b"
        shared = "## Why\n\nDECISION: Split the proxy tests by repository? => Yes\n"
        a = [_item(ra, "pull", SHARED_PR, shared + "DECISION: Keep the A runner? => Yes\n"
                   "QUESTION: Ship both repositories together?\n", 2 * H, url_repo="example/a"),
             _item(ra, "pull", 1001, "DECISION: Own A 1? => Yes\nQUESTION: Later A 1?\n", 3 * H)]
        b = [_item(rb, "pull", SHARED_PR, shared + "DECISION: Keep the B harness? => Yes\n"
                   "QUESTION: Ship both repositories together?\n", 2 * H, url_repo="example/a"),
             _item(rb, "pull", 2002, "DECISION: Own B 2? => Yes\nQUESTION: Later B 2?\n", 4 * H)]
        # One URL, two bodies, each source's own text.
        assert a[0].canonical_url == b[0].canonical_url and a[0].body != b[0].body
        assert "Keep the A runner" in a[0].body and "Keep the B harness" not in a[0].body
        assert "Keep the B harness" in b[0].body and "Keep the A runner" not in b[0].body
        return Scenario(name, {f"github:{ra}": a, f"github:{rb}": b})
    if name == "code_two_roots":
        ra, rb = "github.com/example/repo-a", "github.com/example/repo-b"
        same = "DECISION: Vendor the codec? => Yes"
        a = [_commit(ra, 1, same), _commit(ra, 2, "DECISION: Keep A tests? => Yes")]
        b = [_commit(rb, 1, same), _commit(rb, 3, "QUESTION: Drop B shims?")]
        return Scenario(name, {f"code:{ra}": a, f"code:{rb}": b},
                        identical=frozenset({a[0].ref.key, b[0].ref.key}))
    if name == "issue_code":
        root = "github.com/example/pool"
        c = [_commit(root, 4, "DECISION: Use the pooled client? => Yes"),
             _commit(root, 5, "QUESTION: Bound the pool?")]
        d = [_item(root, "issues", 61, f"The change {c[0].canonical_url} adds the pool.\n"
                   "DECISION: Size the pool by cores? => Yes\n", 6 * H),
             _item(root, "issues", 62, "QUESTION: Who owns the pool metrics?\n", 7 * H)]
        return Scenario(name, {f"github:{root}": d, f"code:{root}": c})
    if name == "github_code":
        # The pull request links the commit (its commit list); the commit
        # links the pull request through its subject's ``(#N)``.
        root = "github.com/example/retry"
        c = [_commit(root, 11, "DECISION: Retry the flaky step once? => Yes",
                     subject="Retry the flaky step once (#33)"),
             _commit(root, 12, "QUESTION: Log each retry?")]
        r = [_item(root, "pull", 33, "DECISION: Retry the flaky step once? => Yes\n", 5 * H,
                   links=[c[0].canonical_url])]
        assert r[0].linked_urls == [c[0].canonical_url], r[0].linked_urls
        assert c[0].linked_urls == [r[0].canonical_url], c[0].linked_urls
        return Scenario(name, {f"github:{root}": r, f"code:{root}": c})
    raise ValueError(name)


SCENARIOS = ("github_shared", "code_two_roots", "issue_code", "github_code")
ORDERS = ("a_then_b", "b_then_a", "interleaved")


# ── the stub construer, with token numbers per source ─────────────────────

class TokenStub:
    """The ``fixed`` stub, logging to its own file and reporting ``usage``
    (the stub reports none), so each source's numbers are its own."""

    def __init__(self, log: Path, tokens: tuple):
        self.inner = _stub_construer.StubConstruer("fixed", log_path=str(log))
        self.usage = {"input_tokens": tokens[0], "output_tokens": tokens[1]}
        self.log = log

    def describe(self):
        return self.inner.describe()

    @property
    def prompts(self):
        return self.inner.prompts

    def complete(self, prompt):
        got = self.inner.complete(prompt)
        return construal.Completion(text=got.text, stop_reason=got.stop_reason, usage=self.usage)

    def calls(self) -> int:
        return len(self.log.read_text().splitlines()) if self.log.exists() else 0

    def keys(self) -> list:
        """Every item key this stub was asked about (a part key as its item)."""
        if not self.log.exists():
            return []
        out = []
        for ln in self.log.read_text().splitlines():
            out += [W._unit_of(k) for k in json.loads(ln)["batch_units"]]
        return out


# ── the project with two sources ───────────────────────────────────────────

@dataclass
class Src:
    key: str
    units: list
    reg: str
    stub: TokenStub
    tokens: tuple


@dataclass
class Multi:
    scope: object
    s3: WG.FakeS3
    project: str
    harvested: str
    tags: dict
    tmp: Path
    store: WG.RecordingStore = field(default_factory=WG.RecordingStore)
    srcs: dict = field(default_factory=dict)
    order: list = field(default_factory=list)

    def add(self, key: str, units: list) -> Src:
        cmd = _command(key)
        adapter, _, root = key.partition(":")
        rid = register.registration_id(self.project, key)
        doc = {"@type": "memory:SourceRegistration", "@id": rid, "dcterms:title": key,
               "memory:source_key": key, "memory:adapter": adapter, "memory:root_id": root,
               "memory:enabled": True, "memory:watermark_kind": register.KIND[adapter],
               "memory:fetch": "builtin", "memory:fetch_command": cmd,
               "memory:fetch_command_sha256": registry.command_sha(cmd),
               "dcterms:description": register.description(key, BRANCH),
               "dcterms:isPartOf": self.project}
        r = json.loads(server.CreateEntity(json.dumps(doc)))
        assert "id" in r, r
        tokens = TOKENS[len(self.srcs)]
        src = Src(key, units, S.full_iri(rid),
                  TokenStub(self.tmp / f"construer-{len(self.srcs)}.jsonl", tokens), tokens)
        self.srcs[key] = src
        self.order.append(key)
        return src

    def ctx(self, key: str) -> R.Context:
        return R.Context(project=self.project, harvested=self.harvested,
                         registration=self.srcs[key].reg, source_key=key, tags=self.tags, g=0)

    def writer(self, key: str) -> W.Writer:
        return W.Writer(self.store, self.ctx(key), construer=self.srcs[key].stub,
                        rules=WG.RULES)

    def run_scope(self) -> str:
        sid = f"scope/S-{uuid.uuid4().hex[:12]}"
        r = json.loads(server.CreateEntity(json.dumps({
            "@type": "memory:Project", "@id": sid, "rdfs:label": f"run {sid[-6:]}",
            "memory:contextScope": self.project})))
        assert "id" in r, r
        return S.full_iri(sid)

    def start(self, key: str, run: str) -> W.Writer:
        """A work attempt's start, as the executor does it: the manifest's
        unit IRIs (the adoption read), then the manifest, before any unit."""
        w = self.writer(key)
        units = self.srcs[key].units
        urls = [u.canonical_url for u in units]
        entries = [{"key": u.ref.key,
                    "cursor": u.ref.unit_id if u.ref.adapter == "code" else u.ref.rev,
                    "lookback": False,
                    "unit": w.unit_iri(u.canonical_url, u.ref.key, urls), "rev": u.ref.rev}
                   for u in units]
        # ``until``: the head sha for code, the window's end for time kinds
        # (``Executor._manifest``).
        until = units[-1].ref.unit_id if units[-1].ref.adapter == "code" else str(UNTIL_US)
        w.write_manifest(run, entries, {"origin": "code", "until": until,
                                        "contiguous": True, "exhausted": True})
        return w

    def batch(self, w: W.Writer, units: list) -> list:
        res = w.run(units)
        assert all(r.blocked is None for r in res), [(r.unit_key, r.blocked) for r in res]
        assert all(not r.skipped for r in res), [(r.unit_key, r.skipped) for r in res]
        return res

    def gate(self, key: str) -> None:
        """The source's gate task, as ``Executor.gate`` runs it: coverage
        read, ``core.gate`` over the manifest, the watermark CAS (write
        shape 1)."""
        from neptune_memory.backfill import core, watermark
        (entry,) = [e for e in registry.read(self.project).sources if e["source_key"] == key]
        reg_ev = coverage.read_evidence(self.project, registry.read(self.project))[key]
        kind = entry["watermark_kind"]
        repo = ListFetcher(key, self.srcs[key].units) if kind == "git-sha" else None
        lookback_s = 0 if kind == "git-sha" else \
            int(getattr(FP.parse(entry["fetch_command"]), "lookback_s", 0))
        m = reg_ev.manifest
        manifest = core.Manifest(m.source_key, kind, m.units, True, m.exhausted, lookback_s)
        res = core.gate(manifest, reg_ev.covered, entry.get("watermark"),
                        cas=lambda e, n: watermark.advance(self.project, entry, e, n, repo=repo),
                        compare=lambda x, y: wk.compare(x, y, kind, repo))
        assert res.exit_code == 0, (key, res)

    def read(self, order: str) -> dict:
        """Both sources, in ``order``, each followed by its gate; returns
        source key -> its run scope."""
        a, b = self.order
        runs = {a: self.run_scope(), b: self.run_scope()}
        if order == "interleaved":
            wa, wb = self.start(a, runs[a]), self.start(b, runs[b])
            for i in range(max(len(self.srcs[a].units), len(self.srcs[b].units))):
                for w, k in ((wa, a), (wb, b)):
                    if i < len(self.srcs[k].units):
                        self.batch(w, [self.srcs[k].units[i]])
            self.gate(a)
            self.gate(b)
            return runs
        for k in ((a, b) if order == "a_then_b" else (b, a)):
            self.batch(self.start(k, runs[k]), self.srcs[k].units)
            self.gate(k)
        return runs

    def replay(self, key: str, run: str) -> None:
        """The same run of one source again (a requeued attempt)."""
        self.batch(self.start(key, run), self.srcs[key].units)

    def other(self, key: str) -> str:
        (o,) = [k for k in self.order if k != key]
        return o


@pytest.fixture
def ms(disposable_scope, monkeypatch, tmp_path):
    """A project scope with its harvested child and the v2 tags, FX-S3 and a
    pinned session (``writer_g.writer_env`` without its code:pkg source)."""
    s3 = WG.FakeS3()
    monkeypatch.setenv("NEPTUNE_MEMORY_S3_BUCKET", WG.BUCKET)
    monkeypatch.setenv("HOME", str(tmp_path))
    for mod in (G, server):
        monkeypatch.setattr(mod, "_s3_client", lambda: s3, raising=False)
    monkeypatch.setattr(G, "_s3v_put", lambda *a, **k: None)
    monkeypatch.setattr(G, "_generate_abstract", lambda content, *a, **k: content[:200] + "...")
    G.pin_session_id("s-" + uuid.uuid4().hex[:12])
    project = S.full_iri(disposable_scope.id)
    h = json.loads(server.ScopeCreate("harvested", kind="component", ensure=True,
                                      parent_scope_id=project))
    assert "id" in h, h
    disposable_scope.s3_exists = lambda uri: WG._exists(s3, uri)
    yield Multi(scope=disposable_scope, s3=s3, project=project, harvested=S.full_iri(h["id"]),
                tags=T.ensure(), tmp=tmp_path)
    G.pin_session_id(None)


def _setup(ms: Multi, name: str) -> Scenario:
    sc = _scenario(name)
    for key, units in sc.sources.items():
        ms.add(key, units)
    return sc


# ── reads: status, evidence, report ────────────────────────────────────────

def _cli(ms: Multi, *extra) -> tuple:
    out = io.StringIO()
    ctx = cli.Context(verb="status", args=argparse.Namespace(scope=ms.project.rsplit("/", 1)[-1]),
                      scope_iri=ms.project, environ={}, extra=list(extra), out=out)
    code = ST.handler(ctx)
    return code, out.getvalue()


def _status(ms: Multi) -> dict:
    _code, text = _cli(ms, "--json")
    doc = json.loads(text)
    return {"verdict": doc["verdict"], "sources": {s["source_key"]: s for s in doc["sources"]}}


def _row(s: dict) -> tuple:
    """What must not move when the other source reads, replays or is
    switched: state, counts, missing items, damage counters, numbers."""
    return (s["state"], s["verdict"], s["covered"], s["enumerated"], tuple(s["missing"]),
            tuple(sorted((k, v) for k, v in (s.get("counters") or {}).items() if v)),
            s["construer_calls"], s["tokens"])


def _evidence(ms: Multi) -> dict:
    reg = registry.read(ms.project)
    return coverage.read_evidence(ms.project, reg)


def _report(ms: Multi) -> dict:
    from neptune_memory.bootstrap_engine import report
    return report.run({"contract_version": 2, "caller": "backfill-v2",
                       "scope_id": ms.project.rsplit("/", 1)[-1], "window_days": 7})


def _item_nodes(ms: Multi) -> int:
    """Every node in the project scope or its harvested scope: unit concepts
    and passes (project), construal and fill records, stamps and claims
    (harvested), registrations and the scope's own nodes. A run's manifest
    and the run scope are not in either (the manifest is in its run scope),
    so a new run that reads nothing again leaves this count unchanged."""
    return WG.count(f"MATCH (n)-[:`{V.DCTERMS_IS_PART_OF}`]->(s) WHERE s.id IN $s "
                    f"RETURN count(DISTINCT n) AS c", {"s": [ms.project, ms.harvested]})


def _duplicate_answers(ms: Multi) -> int:
    """Decisions in the harvested scope whose question another Decision there
    also answers (printed for a person to read; not asserted)."""
    rows = S._q(f"MATCH (d:`{V.MEMORY_DECISION}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(h {{id: $h}}) "
                f"RETURN d.`{V.MEMORY_QUESTION}` AS q LIMIT 500", {"h": ms.harvested})
    qs = [r["q"] for r in rows]
    return sum(qs.count(q) - 1 for q in set(qs))


def _duplicate_open_issues(ms: Multi) -> int:
    """Open Issues in the harvested scope whose question another open Issue
    there also asks."""
    rows = S._q(f"MATCH (i:`{V.IBIS_ISSUE}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(h {{id: $h}}) "
                f"MATCH (i)-[:`{V.MEMORY_STATUS}`]->(s {{id: $open}}) "
                f"RETURN i.`{V.DCTERMS_DESC}` AS q LIMIT 500",
                {"h": ms.harvested, "open": V.STATUS_OPEN})
    qs = [r["q"] for r in rows]
    return sum(qs.count(q) - 1 for q in set(qs))


def _check(ms: Multi, sc: Scenario, runs: dict, *, shared: frozenset = frozenset()) -> dict:
    """The invariants every order must leave; returns the status rows.
    ``shared``: unit concepts both sources may write on (a v1 concept both
    adopted)."""
    st = _status(ms)
    assert st["verdict"] == "done", st
    ev = _evidence(ms)
    for key, src in ms.srcs.items():
        row = st["sources"][key]
        n = len(src.units)
        # Done N of N, nothing missing, no damage counted.
        assert (row["state"], row["covered"], row["enumerated"], row["missing"]) == \
            ("done", n, n, []), row
        assert not {k: v for k, v in (row.get("counters") or {}).items() if v}, row
        # Its own model calls and tokens, never the other source's.
        calls = src.stub.calls()
        assert row["construer_calls"] == calls, (key, row, calls)
        assert row["tokens"] == calls * sum(src.tokens), (key, row)
        # Coverage per (source, item): this source's items, all of them.
        assert set(ev[key].covered) == {u.ref.key for u in src.units}, (key, ev[key].covered)
        # Each item with its own body construed once, by its own source.
        asked = src.stub.keys()
        mine = {u.ref.key for u in src.units}
        assert set(asked) <= mine, (key, set(asked) - mine)
        for k in mine:
            # Item keys carry the source's root, so an identical body under
            # two roots is still one item per source, asked once by it.
            assert asked.count(k) == 1, (key, k, asked)
    # The two sources' items never share a unit concept.
    a, b = ms.order
    iris = {k: {r["unit"] for r in _manifest_units(ms, k, runs[k])} for k in ms.order}
    assert not (iris[a] & iris[b]) - shared, iris
    # Replay of either source in the same run: no write at all, no model call.
    for key in ms.order:
        before, calls = S.snapshot(), {k: s.stub.calls() for k, s in ms.srcs.items()}
        puts = ms.s3.puts
        ms.replay(key, runs[key])
        d = S.diff(before, S.snapshot())
        assert d == {"added": [], "removed": [], "changed": [], "edges_added": [],
                     "edges_removed": []}, (key, d)
        assert ms.s3.puts == puts
        assert {k: s.stub.calls() for k, s in ms.srcs.items()} == calls
    st2 = _status(ms)
    assert {k: _row(r) for k, r in st2["sources"].items()} == \
        {k: _row(r) for k, r in st["sources"].items()}
    # A new run of either source: no model call, no item record, no claim.
    items, calls = _item_nodes(ms), {k: s.stub.calls() for k, s in ms.srcs.items()}
    for key in ms.order:
        ms.replay(key, ms.run_scope())
    assert _item_nodes(ms) == items
    assert {k: s.stub.calls() for k, s in ms.srcs.items()} == calls
    _owner_reads(ms)
    dup, dup_open = _duplicate_answers(ms), _duplicate_open_issues(ms)
    print(f"[multisource] {sc.name}: duplicate decisions in the project: {dup}")
    print(f"[multisource] {sc.name}: duplicate open issues in the project: {dup_open}")
    if sc.name == "github_shared" and not shared:
        # The second source is shown the first's claims for the pull
        # request's URL as prior, and the stub, as a model is asked to, does
        # not record them again. Not on a v1 concept both sources adopted
        # (``shared``): the own-URL read leaves out the claims of the concept
        # the unit is written on, and there that concept holds the other
        # source's passes too.
        assert dup == 0 and dup_open == 0, (dup, dup_open)
    return st2["sources"]


def _manifest_units(ms: Multi, key: str, run: str) -> list:
    rid = S.full_iri(R.manifest_id(run, key))
    rec = ms.store.record(rid)
    assert rec is not None, (key, rid)
    return json.loads(ms.store.load_json(rec["source"]).decode())["units"]


def _report_lines(doc: dict) -> list:
    """Every owner-visible line of a ``report-emit`` reply: the markdown's
    lines and each text of the Slack blocks (the rich text elements and the
    context footer). ``deliverables`` is the run receipt, not owner text."""
    out = [ln for ln in str(doc.get("markdown") or "").splitlines() if ln.strip()]

    def walk(node):
        if isinstance(node, dict):
            if node.get("type") in ("text", "mrkdwn", "plain_text") \
                    and isinstance(node.get("text"), str):
                out.extend(ln for ln in node["text"].splitlines() if ln.strip())
            for v in node.values():
                if isinstance(v, (dict, list)):
                    walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(doc.get("blocks") or [])
    return out


def _report_row(doc: dict) -> tuple:
    """(ok, detail) for one ``report-emit`` reply: ok true, output non-empty,
    and each line passes owner_text_ok."""
    lines = _report_lines(doc) if isinstance(doc, dict) else []
    bad = [ln for ln in lines if not owner_text_ok(ln)]
    ok = isinstance(doc, dict) and doc.get("ok") is True and bool(lines) and not bad
    return ok, {"report_ok": (doc or {}).get("ok") if isinstance(doc, dict) else None,
                "lines": len(lines), "jargon_lines": bad[:5],
                "error": (doc or {}).get("error") if isinstance(doc, dict) else str(doc)[:300]}


def _owner_reads(ms: Multi, off=()) -> None:
    """``status`` text, ``--diagnose`` and the weekly report: both sources
    named, every line plain."""
    code, text = _cli(ms)
    lines = [ln for ln in text.splitlines() if ln.strip()]
    assert code == cli.OK, text
    for key, src in ms.srcs.items():
        n = len(src.units)
        if key in off:
            assert f"{key}: disabled by the owner." in lines, text
        else:
            assert f"{key}: done, {n} items read." in lines, text
    bad = [ln for ln in lines if not owner_text_ok(ln)]
    assert not bad, bad
    _code, diag = _cli(ms, "--diagnose")
    dlines = [ln for ln in diag.splitlines() if ln.strip()]
    on = len(ms.srcs) - len(off)
    assert f"Nothing is stuck: {on} of {on} sources are done" in diag, diag
    assert not [ln for ln in dlines if not owner_text_ok(ln)], diag
    doc = _report(ms)
    ok, detail = _report_row(doc)
    assert ok, detail
    shown = "\n".join(_report_lines(doc))
    for key in ms.srcs:
        if key not in off:
            for u in ms.srcs[key].units:
                for c in _stub_construer.StubConstruer.claims_for({"key": u.ref.key,
                                                                    "text": u.body}):
                    if c["kind"] == "decision":
                        assert c["question"] in shown, (key, c["question"])


# ── the scenario rows ──────────────────────────────────────────────────────

@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("name", SCENARIOS)
def test_two_sources_each_keep_their_own_records(ms, name, order):
    """Every scenario in every order leaves each source done with its own
    numbers and coverage, each own-body item construed once, replays and
    new runs with no write and no model call, and plain owner text."""
    sc = _setup(ms, name)
    runs = ms.read(order)
    _check(ms, sc, runs)


@pytest.mark.parametrize("name", ("github_shared", "issue_code"))
def test_switching_one_source_off_and_on_leaves_the_other_untouched(ms, name):
    """``disable`` then ``enable`` of one source: the other source's
    registration, items, records and claims are unchanged, and so is its
    status row; the switched source reads off, then done again."""
    sc = _setup(ms, name)
    runs = ms.read("a_then_b")
    _check(ms, sc, runs)
    a, b = ms.order
    mine = _derived(ms.srcs[a].reg) | {ms.srcs[a].reg}
    row = _row(_status(ms)["sources"][a])
    before = S.snapshot()
    # The project key the verb's handler passes (``status._project_key``):
    # owner lines name the project by its key, never by a graph id.
    key = "multi-test"
    code, line = switch.switch(ms.project, b, False, "paused while the owner checks it", key)
    assert code == cli.OK and owner_text_ok(line), line
    st = _status(ms)
    assert st["sources"][b]["state"] == "off" and _row(st["sources"][a]) == row, st
    assert st["verdict"] == "done", st
    _owner_reads(ms, off=(b,))
    code, line = switch.switch(ms.project, b, True, "checked, read it again", key)
    assert code == cli.OK and owner_text_ok(line), line
    d = S.diff(before, S.snapshot())
    touched = set(d["changed"]) | set(d["removed"]) | \
        {n for e in d["edges_added"] + d["edges_removed"] for n in (e[0], e[2])}
    assert not touched & mine, sorted(touched & mine)
    assert ms.srcs[b].reg in d["changed"], d
    st = _status(ms)
    assert _row(st["sources"][a]) == row and st["sources"][b]["state"] == "done", st
    _owner_reads(ms)


def _derived(reg: str) -> set:
    """Every node derived from a registration: its units, passes, records,
    stamps and the claims of its records."""
    rows = S._q(f"MATCH (n)-[:`{V.PROV_DERIVED_FROM}`*1..6]->(r {{id: $r}}) "
                f"RETURN DISTINCT n.id AS id LIMIT 2000", {"r": reg})
    return {r["id"] for r in rows}


def test_a_v1_concept_both_sources_adopt_keeps_one_chain_and_each_own_pass(ms):
    """A v1 Resource for the shared pull request (no ``nm-unit``) and two
    sources that both listed before either wrote: both adopt it. Neither
    source's newest-pass read is skipped (the writer skips it only for a
    concept the source itself just created), so the second pass is chained
    after the first (one chain, no fork), and each source reads its own
    pass, done with its own numbers."""
    sc = _setup(ms, "github_shared")
    url = f"{fg.CANONICAL_BASE}example/a/pull/{SHARED_PR}"
    legacy = S.full_iri(f"resource/R-{uuid.uuid4().hex[:8]}")
    r = json.loads(server.CreateEntity(json.dumps({
        "@type": "memory:Resource", "@id": legacy, "dcterms:title": f"PR #{SHARED_PR} (v1)",
        "dcterms:source": url, "dcterms:description": f"Pull request #{SHARED_PR}, read by v1.",
        "dcterms:isPartOf": ms.project})))
    assert "id" in r, r
    runs = ms.read("interleaved")
    for key in ms.order:
        (shared,) = [e for e in _manifest_units(ms, key, runs[key])
                     if e["key"].endswith(f":pull/{SHARED_PR}")]
        assert shared["unit"] == legacy, shared
    rows = S._q(f"MATCH (p)-[:`{V.PROV_DERIVED_FROM}`]->(u {{id: $u}}) "
                f"OPTIONAL MATCH (p)-[:`{V.MEMORY_PRECEDED_BY}`]->(q) "
                f"RETURN p.id AS id, p.`{V.DCTERMS_DESC}` AS d, q.id AS prev LIMIT 20",
                {"u": legacy})
    passes = [x for x in rows if (nm_lines.parse(x["d"]) or SimpleNamespace(kind="")).kind
              == "nm-pass"]
    assert len(passes) == 2, passes
    heads = [p for p in passes if p["prev"] is None]
    assert len(heads) == 1, passes                      # one chain, no fork
    (second,) = [p for p in passes if p["prev"] is not None]
    assert second["prev"] == heads[0]["id"]
    _check(ms, sc, runs, shared=frozenset({legacy}))


@pytest.mark.parametrize("order", ("a_then_b", "b_then_a"))
def test_the_family_written_second_is_shown_the_first_familys_claims(ms, order):
    """A pull request and its commit (linked both ways): whichever is
    written second is shown the claims the first recorded (delta
    construal), and each source keeps its own records and numbers."""
    sc = _setup(ms, "github_code")
    runs = ms.read(order)
    first, second = ms.order if order == "a_then_b" else ms.order[::-1]
    def sent(key):
        k = ms.srcs[key].units[0].ref.key
        out = [u for p in ms.srcs[key].stub.prompts for u in p.units if W._unit_of(u.key) == k]
        assert out, (key, k)
        return out
    claim = "Retry the flaky step once?"
    assert all(any(claim in c for c in u.prior) for u in sent(second)), sent(second)
    assert all(not u.prior for u in sent(first)), sent(first)
    _check(ms, sc, runs)


@pytest.mark.parametrize("order", ("a_then_b", "b_then_a"))
def test_an_identical_body_is_construed_once_per_source(ms, order):
    """Today's behaviour: a commit reachable from two roots (same bytes) is
    construed by each source that reads it, because no construal is reused
    across sources. Construing it at most once per project is an open design
    decision (module docstring); adding that reuse fails this test."""
    sc = _setup(ms, "code_two_roots")
    ms.read(order)
    asked = [k for s in ms.srcs.values() for k in s.stub.keys() if k in sc.identical]
    assert asked, ms.srcs                # the identical commit was read at all
    assert len(asked) > 1, f"construed {len(asked)} time(s): {asked}"


# ── the executor end to end, two sources ──────────────────────────────────

V2 = 10
PIN_BODY = ("Backfill v2 pin (test).\n\n## Construal rules\n\n"
            "```construal-rules nm-norun reason=model-prompt\n" + WG.RULES + "\n```\n")


class ListFetcher:
    """A contract-level fetcher over fixed units (code or GitHub)."""

    def __init__(self, key: str, units: list):
        self.source_key = key
        self.units = {u.ref.key: u for u in units}
        self.order = [u.ref for u in units]
        self.skipped = {}

    def list_units(self, *args, **kw):
        return list(self.order)

    def cursor(self, ref):
        return ref.rev

    def is_lookback(self, ref, window):
        return False

    def canonical_url(self, ref):
        return self.units[ref.key].canonical_url

    def newest_change(self):
        last = self.order[-1].rev
        if isinstance(last, int):
            return wk.format_us(last, "iso-utc-us")
        return last

    def fetch_unit(self, ref):
        return self.units[ref.key]

    def is_ancestor(self, a, b):
        shas = [r.unit_id for r in self.order]
        return a in shas and b in shas and shas.index(a) <= shas.index(b)

    def close(self):
        pass


class MDeps(EX.Deps):
    """The production deps with the test seams of ``exec_g.GDeps``, for the
    source of one task."""

    def __init__(self, env: "MExec", key: str):
        self.env, self.key = env, key

    def pin(self, project):
        return SimpleNamespace(pinned=True, v2=True, version_id=self.env.version_id)

    def tags(self):
        return self.env.ms.tags

    def harvested(self, project):
        return self.env.ms.harvested

    def store(self):
        return self.env.ms.store

    def construer(self):
        return self.env.ms.srcs[self.key].stub

    def _fetcher(self, entry):
        return self.env.fetcher(entry["source_key"])

    def fetch(self, entry):
        fam = entry["source_key"].split(":", 1)[0]
        return FP.LocalFetch(FP.Session(self._fetcher(entry), fam))

    def repo(self, entry):
        return self._fetcher(entry) if entry.get("watermark_kind") == "git-sha" else None


@dataclass
class MExec:
    ms: Multi
    sc: Scenario
    procedure: str
    version_id: str

    def fetcher(self, key: str):
        return ListFetcher(key, self.sc.sources[key])

    def plan(self, run_key: str) -> dict:
        from neptune_memory.backfill import pin
        r = json.loads(server.ProcedureRun(procedure_id=self.procedure,
                                           scope_id=self.ms.scope.id, run_key=run_key,
                                           inputs={"engine_key": pin.engine_key(
                                               self.ms.scope.id, "")}))
        assert "error" not in r, r
        run = S.full_iri(r["run_scope_id"])
        rows = S._q(f"MATCH (t:`{V.MEMORY_TASK}`)-[:`{V.DCTERMS_IS_PART_OF}`]->(r {{id: $r}}) "
                    f"WHERE t.`{V.DCTERMS_TITLE}` STARTS WITH 'backfill-v2 ' "
                    f"RETURN t.id AS id, t.`{V.DCTERMS_TITLE}` AS title LIMIT 20", {"r": run})
        tasks = {}
        for row in rows:
            role, _, key = row["title"][len("backfill-v2 "):].partition(": ")
            tasks[(role, key)] = row["id"]
        return {"run": run, "key": run_key, "tasks": tasks}

    def gen(self, tid: str):
        rows = S._q(f"MATCH (t {{id: $t}}) RETURN t.`{V.MEMORY_DISPATCH_GEN}` AS gen LIMIT 1",
                    {"t": tid})
        return rows[0]["gen"]

    def source(self, run: dict, key: str, cwd: Path) -> None:
        for role in ("work", "gate"):
            tid = run["tasks"][(role, key)]
            r = json.loads(server.Claim(tid, gen=self.gen(tid), mode="status"))
            assert "error" not in r, r
            res = EX.Executor(tid, deps=MDeps(self, key), cwd=cwd, heartbeat_s=3600).run()
            assert (res.status, res.code) == ("done", 0), (key, role, res)


@pytest.fixture
def mexec(ms, disposable_scope, tmp_path, monkeypatch):
    ledger = tmp_path / "template-ledger.json"
    ledger.write_text(json.dumps({"8": {"engine": "llm"}, str(V2): {"engine": "backfill-v2"}}))
    monkeypatch.setattr(server, "_TEMPLATE_LEDGER", ledger)
    monkeypatch.setenv("NEPTUNE_MEMORY_DECOMPOSE_AWAIT_TIMEOUT", "1")
    monkeypatch.setattr(EX, "BATCH", 1)   # one item per batch: several batches per source
    pid = S.full_iri(json.loads(server.ProcedureCreate("bf2 multi-source pin", PIN_BODY,
                                                       scope_id=disposable_scope.id))["id"])
    rows = S._q(f"MATCH (p {{id: $p}})-[:`{V.IANA_LATEST_VER}`]->(v) "
                f"SET v.`{V.MEMORY_TEMPLATE_VER}` = $tv RETURN v.id AS vid", {"p": pid, "tv": V2})
    holder = {}

    def make(name: str) -> MExec:
        sc = _setup(ms, name)
        holder["env"] = MExec(ms=ms, sc=sc, procedure=pid, version_id=rows[0]["vid"])
        return holder["env"]
    yield make
    disposable_scope.release_dispatch()


@pytest.mark.parametrize("name,order", [("github_shared", "a_then_b"),
                                        ("github_shared", "b_then_a"),
                                        ("issue_code", "b_then_a")])
def test_the_executor_reads_two_sources_each_to_done_with_its_own_numbers(mexec, name, order,
                                                                        tmp_path):
    """The real planner plans one work and one gate task per source; the real
    executor reads each source (listing, manifest, writer, coverage, the
    watermark CAS, settle) in ``order``. Both are done with their own model
    calls and tokens; the next run reads nothing again."""
    env = mexec(name)
    ms = env.ms
    run = env.plan("initial")
    assert set(run["tasks"]) == {(r, k) for r in ("work", "gate") for k in ms.order}
    keys = ms.order if order == "a_then_b" else ms.order[::-1]
    for key in keys:
        env.source(run, key, tmp_path)
    st = _status(ms)
    assert st["verdict"] == "done", st
    for key, src in ms.srcs.items():
        row = st["sources"][key]
        n = len(src.units)
        assert (row["state"], row["covered"], row["enumerated"], row["missing"]) == \
            ("done", n, n, []), row
        assert row["construer_calls"] == src.stub.calls() == n, (key, row)
        assert row["tokens"] == n * sum(src.tokens), (key, row)
        assert registry.read(ms.project).sources and _watermark(ms, key), key
    _owner_reads(ms)
    if name == "github_shared":
        # The own-URL prior through the real executor (prefetch included).
        assert (_duplicate_answers(ms), _duplicate_open_issues(ms)) == (0, 0)
    items, calls = _item_nodes(ms), {k: s.stub.calls() for k, s in ms.srcs.items()}
    run2 = env.plan("inc-2026-11-16-1")
    for key in keys:
        env.source(run2, key, tmp_path)
    assert _item_nodes(ms) == items
    assert {k: s.stub.calls() for k, s in ms.srcs.items()} == calls
    st2 = _status(ms)
    assert {k: _row(r) for k, r in st2["sources"].items()} == \
        {k: _row(r) for k, r in st["sources"].items()}


def _watermark(ms: Multi, key: str):
    (s,) = [x for x in registry.read(ms.project).sources if x["source_key"] == key]
    return s.get("watermark")


def test_a_resumed_executor_attempt_writes_every_item_on_its_manifest_concept(
        mexec, tmp_path, monkeypatch):
    """Through the real executor: v1 Resources hold
    every URL of one source; its first work attempt stops right after the
    manifest (which names each v1 Resource) and is requeued. With one item
    per batch, the resumed attempt writes every item on the concept its
    manifest entry names (no new unit concept), so the gate reads the
    source done with one model call per item. Keeping only the first
    batch's adoption read would mint the later items new concepts, which
    status never reads, and the gate would stay short."""
    from neptune_memory.backfill import faults
    env = mexec("issue_code")
    ms = env.ms
    key = ms.order[0]
    src = ms.srcs[key]
    legacy = {}
    for u in src.units:
        iri = S.full_iri(f"resource/R-{uuid.uuid4().hex[:8]}")
        r = json.loads(server.CreateEntity(json.dumps({
            "@type": "memory:Resource", "@id": iri, "dcterms:title": f"{u.title} (v1)",
            "dcterms:source": u.canonical_url, "dcterms:description": "Read by v1.",
            "dcterms:isPartOf": ms.project})))
        assert "id" in r, r
        legacy[u.ref.key] = iri
    assert len(legacy) >= 2
    run = env.plan("initial")
    tid = run["tasks"][("work", key)]
    r = json.loads(server.Claim(tid, gen=env.gen(tid), mode="status"))
    assert "error" not in r, r
    monkeypatch.setattr(faults, "_fired", False)
    monkeypatch.setenv("NM_FAULT_AT", "after_manifest")
    monkeypatch.setenv("NM_FAULT_MODE", "exit")
    with pytest.raises(SystemExit):
        EX.Executor(tid, deps=MDeps(env, key), cwd=tmp_path, heartbeat_s=3600).run()
    monkeypatch.delenv("NM_FAULT_AT")
    assert {e["key"]: e["unit"] for e in _manifest_units(ms, key, run["run"])} == legacy
    assert src.stub.calls() == 0
    r = json.loads(server.TaskUpdate(tid, status="blocked", outcome="[lost] test reap"))
    assert "error" not in r, r
    r = json.loads(server.TaskUpdate(tid, status="backlog"))
    assert "error" not in r, r
    r = json.loads(server.Submit(tid))
    assert "error" not in r, r
    for k in ms.order:
        env.source(run, k, tmp_path)
    st = _status(ms)
    n = len(src.units)
    row = st["sources"][key]
    assert (row["state"], row["covered"], row["enumerated"]) == ("done", n, n), row
    assert row["construer_calls"] == src.stub.calls() == n, row
    for k, iri in legacy.items():
        rows = S._q(f"MATCH (p)-[:`{V.PROV_DERIVED_FROM}`]->(u {{id: $u}}) "
                    f"RETURN p.`{V.DCTERMS_DESC}` AS d LIMIT 20", {"u": iri})
        passes = [x for x in rows if (nm_lines.parse(x["d"]) or SimpleNamespace(kind="")).kind
                  == "nm-pass"]
        assert len(passes) == 1, (k, rows)
    made = S._q(f"MATCH (u)-[:`{V.PROV_DERIVED_FROM}`]->(r {{id: $r}}) "
                f"RETURN u.`{V.DCTERMS_DESC}` AS d LIMIT 50", {"r": src.reg})
    assert not [x for x in made if (nm_lines.parse(x["d"]) or SimpleNamespace(kind="")).kind
                == "nm-unit"], made                    # no new concept for this source
    assert st["verdict"] == "done", st
