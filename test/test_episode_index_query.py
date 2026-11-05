# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for lexical-arm correctness: query parsing, scope_id form, hit size.

Three defects made the Tantivy arm silently useless for most real traffic:

  * index.parse_query was called on the raw query with no try/except and the app
    registered no exception handler, so any word-colon, unbalanced quote or
    bracket returned HTTP 500. The client never checked resp.status, so
    json.loads on a plain-text body raised and was swallowed to []. Measured:
    813 of 1,383 real stored prompts (58.8%) raise ValueError.
  * bootstrap indexed the raw full-IRI memory:scope_id into a tokenizer="raw"
    field while the server queries the short form scope/S-xxx, so every
    scope-filtered search got ZERO lexical hits. Measured: 419 docs matchable by
    IRI, 0 by the form the server sends.
  * merged daemon hits were never truncated while graph hits were cut to 200
    chars, so a default hybrid response reached 30,472 tokens.

In every case GraphSearch still reported method="vector" with no indication the
lexical arm was absent.
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

# daemon.py imports tantivy at module scope and tantivy is an optional extra
# ([episode-index]), so importing it unguarded turns a missing extra into a
# collection error — which aborts the whole run under test_all.py rather than
# skipping this file.
pytest.importorskip("tantivy")

from neptune_memory.episode_index.daemon import _sanitize_query, _short_scope_id
from neptune_memory.server import _merge_results


# ── scope_id must be indexed in the form the server queries ───────────────

def test_short_scope_id_compacts_a_full_iri():
    assert _short_scope_id(
        "https://g-example001.us-east-1.neptune-graph.amazonaws.com/scope/S-0000f004"
    ) == "scope/S-0000f004"


def test_short_scope_id_passes_through_short_form():
    assert _short_scope_id("scope/S-0000f004") == "scope/S-0000f004"


def test_short_scope_id_handles_empty_and_none():
    assert _short_scope_id("") == ""
    assert _short_scope_id(None) == ""


def test_short_scope_id_leaves_unrelated_iris_alone():
    """Only /scope/ is compacted — an episode or task IRI must not be mangled."""
    iri = "https://example.com/episode/E-00008012"
    assert _short_scope_id(iri) == iri


# ── query sanitization: a syntax error must not silence the arm ────────────

@pytest.mark.parametrize("q", [
    "error: connection refused",     # word-colon — tantivy field syntax
    "fix:daemon",
    "latency > 100ms",               # angle bracket
    "list[dict] type hints",         # brackets
    'unbalanced "quote',
    "a + b",
    "wildcard*",
    "paren (unclosed",
    "back\\slash",
    "what's the plan",               # apostrophe — 2 of 6 real prompts
    "</user> tags",                  # angle brackets from tag stripping
    "a AND(b)",                      # dangling boolean operator after stripping
])
def test_sanitize_makes_real_prompts_parseable(q):
    """These are shapes taken from the real 1,383-prompt corpus, 58.8% of which
    raised ValueError before sanitization."""
    s = _sanitize_query(q)
    for ch in ':[]{}()<>"*?^~\\+':
        assert ch not in s, f"{ch!r} survived in {s!r}"


def test_sanitize_preserves_the_search_terms():
    """Degrading to a plain term search is the point — the words must survive."""
    s = _sanitize_query("error: connection refused")
    assert "error" in s and "connection" in s and "refused" in s


def test_sanitize_leaves_a_clean_query_untouched():
    assert _sanitize_query("neptune memory graph search") == "neptune memory graph search"


def test_sanitize_collapses_to_empty_for_punctuation_only():
    """An all-punctuation query must yield empty, so the caller can choose
    all_query() rather than sending garbage to the parser."""
    assert _sanitize_query(":::[]{}").strip() == ""


def test_sanitize_handles_none_and_empty():
    assert _sanitize_query("") == ""
    assert _sanitize_query(None) == ""


# ── merged daemon hits must be size-capped like graph hits ────────────────

def _daemon_hit(eid, text_len):
    return {"@id": eid, "created": "2026-01-01T00:00:00Z", "score": 12.5,
            "description": "x" * text_len, "abstract": "y" * text_len,
            "agent_response": "z" * text_len}


def test_daemon_hits_are_truncated_when_max_text_length_set():
    """When max_text_length is passed, daemon hits are truncated."""
    merged = _merge_results([], [_daemon_hit("episode/E-1", 4000)], 10,
                            max_text_length=200)
    hit = merged["results"][0]
    for field in ("description", "abstract", "agent_response"):
        assert len(hit.get(field, "")) <= 200, f"{field} not truncated"


def test_daemon_hits_full_text_by_default():
    """Default (no max_text_length) returns full daemon text."""
    merged = _merge_results([], [_daemon_hit("episode/E-1", 4000)], 10)
    hit = merged["results"][0]
    for field in ("description", "abstract", "agent_response"):
        assert len(hit.get(field, "")) == 4000, f"{field} was truncated"


def test_truncation_keeps_the_head_not_the_tail():
    d = {"@id": "episode/E-1", "created": "2026-01-01T00:00:00Z",
         "description": "HEAD" + "x" * 4000}
    merged = _merge_results([], [d], 10, max_text_length=200)
    assert merged["results"][0]["description"].startswith("HEAD")


def test_truncation_does_not_touch_short_fields():
    d = {"@id": "episode/E-1", "created": "2026-01-01T00:00:00Z",
         "description": "short enough"}
    merged = _merge_results([], [d], 10)
    assert merged["results"][0]["description"] == "short enough"


def test_custom_max_text_length_overrides_default():
    """max_text_length parameter overrides the 200-char default."""
    merged = _merge_results([], [_daemon_hit("episode/E-1", 4000)], 10,
                            max_text_length=1000)
    hit = merged["results"][0]
    for field in ("description", "abstract", "agent_response"):
        assert len(hit.get(field, "")) == 1000, f"{field} not truncated to 1000"


def test_zero_max_text_length_disables_truncation():
    """max_text_length=0 returns full daemon text without any truncation."""
    merged = _merge_results([], [_daemon_hit("episode/E-1", 4000)], 10,
                            max_text_length=0)
    hit = merged["results"][0]
    for field in ("description", "abstract", "agent_response"):
        assert len(hit.get(field, "")) == 4000, f"{field} was truncated"


def test_truncation_preserves_non_text_fields():
    """Scores, ids and provenance must survive the size cap."""
    d = _daemon_hit("episode/E-1", 4000)
    merged = _merge_results([], [d], 10)
    hit = merged["results"][0]
    assert hit["@id"] == "episode/E-1"
    assert hit["bm25_score"] == 12.5
    assert hit["found_in"] == ["local"]


def test_merged_response_size_is_bounded():
    """With max_text_length=200, 100 daemon hits must not produce a ~120KB response."""
    hits = [_daemon_hit(f"episode/E-{i}", 3000) for i in range(100)]
    merged = _merge_results([], hits, 100, max_text_length=200)
    size = len(json.dumps(merged))
    assert size < 100_000, f"{size} bytes — cap is not being applied"


# ── regressions found by the pre-push review ──────────────────────────────

def test_sanitize_strips_apostrophe():
    """"what's the plan" failed parse_query while the apostrophe was missing."""
    from neptune_memory.episode_index.daemon import _QUERY_METACHARS
    assert "'" in _QUERY_METACHARS
    assert "'" not in _sanitize_query("what's the plan")


def test_sanitize_preserves_slash():
    """'/' was stripped on the false premise that it broke parse_query. It does
    not, and splitting "scope/S-xxxxxxxx" makes that raw term unmatchable.
    Asserted against the real parser — character membership is what encoded the
    wrong premise in the first place.
    """
    tantivy = pytest.importorskip("tantivy")
    from neptune_memory.episode_index.schema import build_schema
    from neptune_memory.episode_index.daemon import _QUERY_METACHARS
    assert "/" not in _QUERY_METACHARS
    assert "scope/S-0000f004" in _sanitize_query("scope/S-0000f004 what happened")
    assert "path/to/file.py" in _sanitize_query("path/to/file.py")
    idx = tantivy.Index(build_schema())
    fields = ["description", "abstract", "agent_response", "cwd_slug", "scope_id", "session_id"]
    for q in ["a/b", "path/to/file.py", "scope/S-0000f004", "</user> tags"]:
        idx.parse_query(_sanitize_query(q), fields)   # must not raise


def test_sanitize_drops_dangling_boolean_operators():
    """Stripping parens from "a AND(b)" leaves a trailing AND, which is an
    operator, not a term, and fails to parse on its own."""
    for q in ["a AND(b)", "x OR(y)", "foo NOT(bar)"]:
        for tok in _sanitize_query(q).split():
            assert tok not in {"AND", "OR", "NOT", "IN"}


def test_sanitize_output_actually_parses():
    """Not a tautology over the character set: feed the sanitized string to the
    real tantivy parser. This is what the character-membership assertions above
    cannot prove."""
    tantivy = pytest.importorskip("tantivy")
    from neptune_memory.episode_index.schema import build_schema
    schema = build_schema()
    idx = tantivy.Index(schema)
    fields = ["description", "abstract", "agent_response", "cwd_slug", "scope_id", "session_id"]
    for q in ["error: connection refused", "what's the plan", "</user> tags",
              "a AND(b)", "list[dict] type hints", 'unbalanced "quote']:
        cleaned = _sanitize_query(q)
        if not cleaned:
            continue
        idx.parse_query(cleaned, fields)   # must not raise


# ── B2 regression: namespace discipline in the daemon post-filter ──────────

def test_daemon_filter_compares_short_form_to_short_form():
    """scope_ids/tag_ids come from `RETURN n.id` (a full IRI) while daemon hits
    carry the short path form. Comparing across namespaces can never match, so
    the filter silently discarded EVERY lexical hit — worse than not filtering.
    """
    from neptune_memory.server import _to_short_form
    full = "https://g-x.us-east-1.neptune-graph.amazonaws.com/episode/E-00008012"
    short = "episode/E-00008012"
    assert _to_short_form(full) == short
    # The bug in one line: a short id is never a member of a full-IRI set.
    assert short not in {full}
    # The fix: normalize the set too, then membership works.
    assert short in {_to_short_form(full)}


# ── Review findings ────────────────────────────────────────────────────────

def test_client_sends_every_walk_expanded_scope(monkeypatch):
    """r2p3: _daemon_search was given only the EXACT scope while the post-filter
    compared against the walk-expanded set. A post-filter can only remove hits,
    so ancestor/descendant episodes were never returned and scope_walk stayed
    honoured on the graph half only — which the commit message denied.
    """
    import neptune_memory.episode_index.client as c
    seen = {}

    class _FakeResp:
        status = 200
        def read(self, n=None): return b"[]"

    class _FakeConn:
        def __init__(self, *a, **k): pass
        def request(self, method, path): seen["path"] = path
        def getresponse(self): return _FakeResp()
        def close(self): pass

    monkeypatch.setattr(c, "_UDSConnection", _FakeConn)
    c.daemon_search(query="x", scope_id=["scope/S-parent", "scope/S-child"])
    assert seen["path"].count("scope_id=") == 2, seen["path"]
    assert "scope%2FS-parent" in seen["path"] or "scope/S-parent" in seen["path"]
    assert "scope%2FS-child" in seen["path"] or "scope/S-child" in seen["path"]


def test_client_still_accepts_a_bare_scope_string(monkeypatch):
    """Backward compatibility: a single string must keep working."""
    import neptune_memory.episode_index.client as c
    seen = {}

    class _FakeResp:
        status = 200
        def read(self, n=None): return b"[]"

    class _FakeConn:
        def __init__(self, *a, **k): pass
        def request(self, method, path): seen["path"] = path
        def getresponse(self): return _FakeResp()
        def close(self): pass

    monkeypatch.setattr(c, "_UDSConnection", _FakeConn)
    c.daemon_search(query="x", scope_id="scope/S-only")
    assert seen["path"].count("scope_id=") == 1, seen["path"]


def test_client_fails_open_on_non_200(monkeypatch):
    """A JSON 400 body must not reach normalize_daemon_results as a dict."""
    import neptune_memory.episode_index.client as c

    class _FakeResp:
        status = 400
        def read(self, n=None): return b'{"error": "query contains no searchable terms"}'

    class _FakeConn:
        def __init__(self, *a, **k): pass
        def request(self, method, path): pass
        def getresponse(self): return _FakeResp()
        def close(self): pass

    monkeypatch.setattr(c, "_UDSConnection", _FakeConn)
    assert c.daemon_search(query=":::") == []

# ── AutoSDE r2p5: the transport must not silently truncate ─────────────────
# Route-level tests for the scope-OR and filter-only-degradation behaviour live
# in test_episode_index_integration.py, which has the daemon fixtures; a
# source-scraping test here was brittle and never exercised either path.

def test_client_reads_the_whole_body(monkeypatch):
    """r2p5: a fixed read cap truncated large result sets into invalid JSON,
    which was swallowed to [] — silently dropping the entire lexical arm."""
    import neptune_memory.episode_index.client as c
    payload = json.dumps([{"@id": f"episode/E-{i}", "created": "2026-01-01T00:00:00Z",
                           "description": "x" * 10000} for i in range(200)]).encode()
    assert len(payload) > 1_048_576, "fixture must exceed the old 1 MiB cap"

    class _FakeResp:
        status = 200
        def read(self, n=None):
            # Mimic http.client: honour a size arg if one is passed.
            return payload[:n] if n else payload

    class _FakeConn:
        def __init__(self, *a, **k): pass
        def request(self, m, p): pass
        def getresponse(self): return _FakeResp()
        def close(self): pass

    monkeypatch.setattr(c, "_UDSConnection", _FakeConn)
    got = c.daemon_search(query="x", limit=200)
    assert len(got) == 200, f"body was truncated: got {len(got)} hits"


# ── AutoSDE r3p5: daemon_index must honour its best-effort contract ────────

def _fake_conn(status, body):
    class _Resp:
        def __init__(self): self.status = status
        def read(self, n=None): return body
    class _Conn:
        def __init__(self, *a, **k): pass
        def request(self, *a, **k): pass
        def getresponse(self): return _Resp()
        def close(self): pass
    return _Conn


def test_daemon_index_returns_false_on_non_200(monkeypatch):
    """It is documented "Returns False on connection failure", but a non-200 with
    a plain-text body used to reach json.loads and raise straight out of it —
    daemon_search was hardened in this change and this path was not."""
    import neptune_memory.episode_index.client as c
    monkeypatch.setattr(c, "_UDSConnection", _fake_conn(400, b"body exceeds 64KB"))
    assert c.daemon_index({"episode_id": "episode/E-00008005",
                           "created": "2026-01-01T00:00:00Z"}) is False


def test_daemon_index_returns_false_on_unparseable_body(monkeypatch):
    import neptune_memory.episode_index.client as c
    monkeypatch.setattr(c, "_UDSConnection", _fake_conn(200, b"not json"))
    assert c.daemon_index({"episode_id": "episode/E-00008006",
                           "created": "2026-01-01T00:00:00Z"}) is False


def test_daemon_index_returns_false_on_non_dict_body(monkeypatch):
    """A JSON array parses fine but has no .get — must not raise AttributeError."""
    import neptune_memory.episode_index.client as c
    monkeypatch.setattr(c, "_UDSConnection", _fake_conn(200, b"[]"))
    assert c.daemon_index({"episode_id": "episode/E-00008007",
                           "created": "2026-01-01T00:00:00Z"}) is False


def test_daemon_index_still_reports_success(monkeypatch):
    import neptune_memory.episode_index.client as c
    monkeypatch.setattr(c, "_UDSConnection", _fake_conn(200, b'{"ok": true}'))
    assert c.daemon_index({"episode_id": "episode/E-00008008",
                           "created": "2026-01-01T00:00:00Z"}) is True


# ── the read bound must be enforced AND reported, not silent ───────────────

def test_oversized_response_is_reported_not_silently_truncated(monkeypatch, capsys):
    """The original defect was not the cap but that exceeding it produced
    truncated invalid JSON, swallowed to []. A bound is still needed so a
    malfunctioning daemon cannot exhaust this process — it just has to say so."""
    import neptune_memory.episode_index.client as c
    huge = b"[" + b'{"@id":"episode/E-00008005"},' * 3_000_000 + b"]"
    assert len(huge) > c._MAX_RESPONSE_BYTES

    class _Resp:
        status = 200
        def read(self, n=None): return huge[:n] if n else huge

    class _Conn:
        def __init__(self, *a, **k): pass
        def request(self, *a, **k): pass
        def getresponse(self): return _Resp()
        def close(self): pass

    monkeypatch.setattr(c, "_UDSConnection", _Conn)
    assert c.daemon_search(query="x") == []
    assert "exceeded" in capsys.readouterr().err, "over-limit was silent"


def test_a_legitimately_large_response_still_parses(monkeypatch):
    """Well under the bound but far over the old 1 MiB cap — the case that used
    to be silently discarded."""
    import neptune_memory.episode_index.client as c
    payload = json.dumps([{"@id": f"episode/E-{i:08x}", "created": "2026-01-01T00:00:00Z",
                           "description": "x" * 10000} for i in range(300)]).encode()
    assert 1_048_576 < len(payload) < c._MAX_RESPONSE_BYTES

    class _Resp:
        status = 200
        def read(self, n=None): return payload[:n] if n else payload

    class _Conn:
        def __init__(self, *a, **k): pass
        def request(self, *a, **k): pass
        def getresponse(self): return _Resp()
        def close(self): pass

    monkeypatch.setattr(c, "_UDSConnection", _Conn)
    assert len(c.daemon_search(query="x", limit=300)) == 300


# ── B1: every accepted scope form must index as the form the server queries ──

def test_all_three_scope_forms_index_as_the_queried_form():
    """The read side normalizes all three accepted forms to "scope/S-xxxxxxxx",
    so the write side must too. The bare form was passed through, making every
    episode filed with one invisible to scope-filtered lexical search — and not
    self-healing, since bootstrap re-derives it from immutable JSONL.
    """
    from neptune_memory.episode_index.client import jsonld_to_index_doc
    wire = "scope/S-00008008"
    for form in ("S-00008008", "scope/S-00008008",
                 "https://g-x.us-east-1.neptune-graph.amazonaws.com/scope/S-00008008"):
        assert _short_scope_id(form) == wire, f"bootstrap disagrees for {form!r}"
        doc = jsonld_to_index_doc({
            "@id": "https://g-x.us-east-1.neptune-graph.amazonaws.com/episode/E-0000f003",
            "dcterms:created": "2026-01-01T00:00:00Z",
            "memory:scope_id": form,
        })
        assert doc["scope_id"] == wire, f"client disagrees for {form!r}"


def test_bare_scope_form_is_not_confused_with_other_ids():
    """Only an S- local name becomes a scope path; s-/E-/non-hex must not."""
    assert _short_scope_id("s-abc12345") == "s-abc12345"
    assert _short_scope_id("E-00008012") == "E-00008012"
    assert _short_scope_id("S-nothex!!") == "S-nothex!!"
    assert _short_scope_id("") == ""
