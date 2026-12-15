# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for MCACriticProc (resources/procedures/mca/MCACriticProc.md) — P+F+I three-condition architecture.

Tests T1.1–T1.10 from mca-epoch2-test-spec.md, Unit 1.

MCACriticProc is an LLM-executed markdown procedure, so its routing cannot be
run directly. These tests exercise ``run_mca_critic``, a Python MODEL of the
routing written in this file — not the published procedure. Only the
constants parsed from MCACriticProc.md (MIN_EPISODES, SPEC_TAGS, the IBIS
limit) and the text checks (critic names, Critics: parameter, no char caps)
track the file itself; if the markdown's logic changes, update the model.
The worker:

  1. Reads episodes from mca-recent/
  2. Discovers scope context (specs, IBIS) via GraphSearch
  3. Runs up to three independent conditions: P (always), F (if specs), I (if IBIS)
  4. Creates one Resource per condition that fires, tagged mca-injection + mca-{P,F,I}
  5. Records comma-separated Resource IDs in the task outcome

We model the procedure logic as a testable function (run_mca_critic) and
mock GraphSearch, ResourceCreate, ResourceGet, IBISGetIssue at the boundary.
"""

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import pytest

# ---------------------------------------------------------------------------
# Procedure logic under test
# ---------------------------------------------------------------------------
# The MCACriticProc v/5 body is a graph procedure executed by an LLM worker.
# We extract its routing logic into deterministic Python so we can unit-test
# the condition gating, Resource creation, and outcome assembly without
# invoking Bedrock.  The LLM prompt-building is tested separately via T1.10.
#
# This mirrors the procedure body in §2 of the deployment design.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Constants — derived from the procedure file (single source of truth).
# The MCACriticProc procedure body lives in the starter kit directory;
# these constants are parsed from it so tests stay in sync with the
# published procedure without hand-copying values.
# ---------------------------------------------------------------------------

_PROC_FILE = os.path.join(
    os.path.dirname(__file__), os.pardir,
    "resources", "procedures", "mca", "MCACriticProc.md")

_PARSE_MISSES = []   # asserted by TestProcedureParse, not at import time


def _parse_proc_constant(text, pattern, default):
    """Extract a numeric constant from the procedure markdown.
    A miss is recorded (TestProcedureParse fails) and the default is used,
    so a wording change fails one test instead of breaking collection.
    """
    import re
    m = re.search(pattern, text)
    if not m:
        _PARSE_MISSES.append(pattern)
        return default
    return int(m.group(1))

_PROC_TEXT = Path(_PROC_FILE).read_text() if Path(_PROC_FILE).exists() else ""
if not _PROC_TEXT:
    _PARSE_MISSES.append("MCACriticProc.md missing")

# Minimum episodes required for MCA analysis
MIN_EPISODES = _parse_proc_constant(_PROC_TEXT, r"fewer than (\d+) episode", 3)

# Max IBIS results for I condition
# Anchor to the ibis_results GraphSearch block (Step 5), not the specs block (Step 4)
MAX_IBIS_RESULTS = _parse_proc_constant(
    _PROC_TEXT[_PROC_TEXT.find("ibis_results"):] if "ibis_results" in _PROC_TEXT else "",
    r"limit=(\d+)", 5)

# Formal-spec tags searched by F (Step 4) — parsed so tests track the file.
import re as _re
_m = _re.search(r'for tag in \[([^\]]+)\]', _PROC_TEXT)
if not _m:
    _PARSE_MISSES.append("Step 4 formal-spec tag list")
SPEC_TAGS = ([t.strip().strip('"') for t in _m.group(1).split(",")] if _m
             else ["formal-model", "tla+", "tlaplus"])


class TestProcedureParse:
    """Drift guard: every value parsed from MCACriticProc.md was found."""

    def test_procedure_constants_parsed(self):
        assert not _PARSE_MISSES, (
            f"MCACriticProc.md no longer matches: {_PARSE_MISSES}. "
            f"Procedure wording changed — update the regexes.")

CRITICS = ("domain_expert", "formal_spec", "ibis_connections")


def _read_episodes(mca_recent_dir: str, limit: int = 15) -> list[dict]:
    """Read episode files from mca-recent/, sorted chronologically."""
    if not os.path.isdir(mca_recent_dir):
        return []
    files = sorted(f for f in os.listdir(mca_recent_dir) if f.endswith(".json"))
    episodes = []
    for fname in files[-limit:]:
        fpath = os.path.join(mca_recent_dir, fname)
        try:
            with open(fpath) as f:
                episodes.append(json.load(f))
        except (json.JSONDecodeError, OSError):
            pass
    return episodes


def _build_trajectory_summary(episodes: list[dict], max_chars: int = 500) -> str:
    """Build a trajectory summary from recent episodes for IBIS discovery."""
    parts = []
    for ep in episodes[-3:]:
        resp = ep.get("agent_response", "")
        parts.append(resp[:200])
    return " ".join(parts)[:max_chars]


def _build_condition_prompt(condition: str, episodes: list[dict],
                            extra_context: str = "") -> str:
    """Build the prompt for a condition. No char caps (design §9.3):
    context is selected by relevance, output shaped by instructions."""
    trajectory_text = "\n".join(json.dumps({
        "human_input": ep.get("human_input", ""),
        "agent_response": ep.get("agent_response", ""),
    }) for ep in episodes)

    if condition == "P":
        template = (
            "You are a domain expert reviewer. Review the agent's recent "
            "trajectory for metacognitive errors, missed considerations, "
            "and quality issues.\n\nTrajectory:\n{trajectory}\n\n"
            "Provide corrections as a numbered list. If none, say NONE."
        )
    elif condition == "F":
        template = (
            "You are a formal methods critic. Given these formal specifications "
            "and the agent's recent work, identify any violations of specified "
            "invariants, safety properties, or liveness conditions.\n\n"
            "Specifications:\n{extra}\n\nTrajectory:\n{trajectory}\n\n"
            "Cite the specific spec and property for each violation. "
            "If none, say NONE."
        )
    elif condition == "I":
        template = (
            "You are an IBIS connectivity critic. Given this prior deliberation "
            "context and the agent's recent work, identify contradictions with "
            "prior decisions, constraint violations, unresolved issues being "
            "ignored, or missed considerations.\n\n"
            "IBIS Context:\n{extra}\n\nTrajectory:\n{trajectory}\n\n"
            "Cite specific entity IDs. If none, say NONE."
        )
    else:
        raise ValueError(f"Unknown condition: {condition}")

    return template.format(trajectory=trajectory_text, extra=extra_context)


def run_mca_critic(
    mca_recent_dir: str,
    scope_id: str,
    domain_tag: str,
    *,
    graph_search,       # callable: (query, types, scope_id, ...) -> dict
    resource_create,    # callable: (title, content, tags, scope_id) -> dict
    resource_get,       # callable: (resource_id, include_content) -> dict
    ibis_get_issue,     # callable: (issue_id) -> dict
    llm_call=None,      # callable: (prompt) -> str  (None = return prompt for testing)
    critics=CRITICS,    # from the task's Critics: line (absent = all)
) -> str:
    """Execute MCACriticProc v/5 logic.  Returns task outcome string.

    Outcome format:
    - "R-xxx,R-yyy,R-zzz" — comma-separated Resource IDs (one per condition)
    - "NOTHING" — no condition produced findings
    - "NOTHING — insufficient episodes" — below MIN_EPISODES threshold
    """
    # Step 1: Read episodes
    episodes = _read_episodes(mca_recent_dir)

    if len(episodes) < MIN_EPISODES:
        return "NOTHING — insufficient episodes"

    # Step 2: Run conditions and collect Resource IDs
    resource_ids = []

    trajectory_summary = _build_trajectory_summary(episodes)

    # --- Condition P: Parametric Domain Expert (domain_expert) ---
    p_result = "NONE"
    if "domain_expert" in critics:
        p_prompt = _build_condition_prompt("P", episodes)
        p_result = llm_call(p_prompt) if llm_call else "NONE"

    if p_result and p_result.strip().upper() != "NONE":
        res = resource_create(
            title=f"MCA reflection (P): domain review",
            content_body=p_result,
            tags=["mca-injection", "mca-P", domain_tag],
            scope_id=scope_id,
        )
        rid = res.get("id", "")
        if rid:
            resource_ids.append(rid)

    # --- Condition F: Formal Methods Critic (formal_spec; only if specs) ---
    # One search per tag (tags are AND-only), query = trajectory summary,
    # merged by best (lowest) score, most relevant first.
    ranked = []
    if "formal_spec" in critics:
        best = {}
        for tag in SPEC_TAGS:
            for r in graph_search(query=trajectory_summary, types=["Resource"],
                                  tags=[tag], limit=10).get("results", []):
                rid_ = r.get("id", "")
                if rid_:
                    sc = r.get("score", 0.0)
                    best[rid_] = min(sc, best.get(rid_, sc))
        ranked = sorted(best, key=best.get)

    if ranked:
        spec_bodies = []
        for spec_id in ranked:
            try:
                spec_detail = resource_get(
                    resource_id=spec_id, include_content=True)
                # Real ResourceGet shape: "content" (unversioned) or
                # "version.body" (versioned) — server.py ResourceGet.
                body = (spec_detail.get("content")
                        or (spec_detail.get("version") or {}).get("body")
                        or spec_detail.get("summary", ""))
                if body:
                    spec_bodies.append(body)
            except Exception:
                pass  # skip failed spec fetches

        if spec_bodies:
            extra = "\n---\n".join(spec_bodies)
            f_prompt = _build_condition_prompt("F", episodes, extra)
            if llm_call:
                f_result = llm_call(f_prompt)
            else:
                f_result = "NONE"

            if f_result and f_result.strip().upper() != "NONE":
                res = resource_create(
                    title=f"MCA reflection (F): formal methods review",
                    content_body=f_result,
                    tags=["mca-injection", "mca-F", domain_tag],
                    scope_id=scope_id,
                )
                rid = res.get("id", "")
                if rid:
                    resource_ids.append(rid)

    # --- Condition I: IBIS Connectivity Critic (ibis_connections) ---
    ibis_hits = []
    if "ibis_connections" in critics:
        ibis_hits = graph_search(
            query=trajectory_summary,
            types=["Issue", "Position", "Argument", "Evidence", "Decision"],
            scope_id=scope_id,
            scope_walk="up",
            limit=MAX_IBIS_RESULTS,
        ).get("results", [])

    if ibis_hits:
        ibis_context_parts = []
        for hit in ibis_hits:
            hit_type = hit.get("type", "")
            hit_id = hit.get("id", "")
            if "Issue" in str(hit_type):
                try:
                    detail = ibis_get_issue(issue_id=hit_id)
                    ibis_context_parts.append(json.dumps(detail))
                except Exception:
                    pass
            else:
                ibis_context_parts.append(json.dumps(hit))

        if ibis_context_parts:
            extra = "\n".join(ibis_context_parts)
            i_prompt = _build_condition_prompt("I", episodes, extra)
            if llm_call:
                i_result = llm_call(i_prompt)
            else:
                i_result = "NONE"

            if i_result and i_result.strip().upper() != "NONE":
                res = resource_create(
                    title=f"MCA reflection (I): IBIS connectivity review",
                    content_body=i_result,
                    tags=["mca-injection", "mca-I", domain_tag],
                    scope_id=scope_id,
                )
                rid = res.get("id", "")
                if rid:
                    resource_ids.append(rid)

    # Step 3: Assemble outcome
    if not resource_ids:
        return "NOTHING"
    return ",".join(resource_ids)


# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------

def _make_episode(idx: int, human: str = "What next?",
                  agent: str = "I suggest X.") -> dict:
    """Create a synthetic episode dict."""
    return {
        "episode_id": f"episode/E-{idx:08x}",
        "human_input": human,
        "agent_response": agent,
        "created": datetime.now(timezone.utc).isoformat(),
        "scope_id": "scope/S-test0001",
    }


def _stage_episodes(tmp_path, count: int, char_per_response: int = 500):
    """Create staged episode files in a temp mca-recent/ dir."""
    mca_dir = tmp_path / "mca-recent"
    mca_dir.mkdir(mode=0o700, exist_ok=True)
    for i in range(count):
        ts = f"20260901T{100000 + i:06d}"
        ep = _make_episode(i, agent="A" * char_per_response)
        fpath = mca_dir / f"{ts}_E-{i:08x}.json"
        fpath.write_text(json.dumps(ep))
    return str(mca_dir)


@pytest.fixture
def mca_dir_5(tmp_path):
    """mca-recent/ with 5 episodes (standard scenario)."""
    return _stage_episodes(tmp_path, 5)


@pytest.fixture
def mca_dir_2(tmp_path):
    """mca-recent/ with 2 episodes (below threshold)."""
    return _stage_episodes(tmp_path, 2)


@pytest.fixture
def mca_dir_15_large(tmp_path):
    """mca-recent/ with 15 episodes, 8000 chars each (context budget test)."""
    return _stage_episodes(tmp_path, 15, char_per_response=8000)


class MockGraphAPI:
    """Configurable mock for graph API calls.

    Tracks all calls for assertion.  Configurable to return specific
    results for GraphSearch specs/IBIS and to simulate ResourceCreate.
    """

    def __init__(self, *, specs=None, ibis=None, resource_counter=None,
                 specs_by_tag=None):
        """
        Args:
            specs: list of spec dicts for GraphSearch formal-model results
            ibis: list of IBIS result dicts for GraphSearch IBIS results
            resource_counter: starting Resource ID counter (default 1)
        """
        self.specs = specs or []
        # Optional per-tag results; default: all specs under formal-model.
        self.specs_by_tag = specs_by_tag
        self.ibis = ibis or []
        self._resource_counter = resource_counter or 1
        self.graph_search_calls = []
        self.resource_create_calls = []
        self.resource_get_calls = []
        self.ibis_get_issue_calls = []

    def graph_search(self, query, types, scope_id=None, scope_walk=None,
                     tags=None, limit=10):
        """Mock GraphSearch — routes based on tags/types."""
        self.graph_search_calls.append({
            "query": query, "types": types, "scope_id": scope_id,
            "scope_walk": scope_walk, "tags": tags, "limit": limit,
        })
        # Route: a formal-spec tag → spec results
        if tags and set(tags) & set(SPEC_TAGS):
            if self.specs_by_tag is not None:
                return {"results": self.specs_by_tag.get(tags[0], [])}
            return {"results": self.specs if "formal-model" in tags else []}
        # Route: IBIS types → IBIS results
        ibis_types = {"Issue", "Position", "Argument", "Evidence", "Decision"}
        if ibis_types.intersection(set(types or [])):
            return {"results": self.ibis}
        return {"results": []}

    def resource_create(self, title, content_body, tags, scope_id):
        """Mock ResourceCreate — returns a new Resource ID."""
        rid = f"R-{self._resource_counter:08x}"
        self._resource_counter += 1
        self.resource_create_calls.append({
            "id": rid, "title": title, "content_body": content_body,
            "tags": tags, "scope_id": scope_id,
        })
        return {"id": rid}

    def resource_get(self, resource_id, include_content=False):
        """Mock ResourceGet — returns spec body by matching against specs."""
        self.resource_get_calls.append({
            "resource_id": resource_id, "include_content": include_content,
        })
        pool = list(self.specs)
        for v in (self.specs_by_tag or {}).values():
            pool.extend(v)
        for spec in pool:
            if spec.get("id") == resource_id:
                body = spec.get("body", "")
                return {
                    "id": resource_id,
                    "content": body,
                    "summary": body[:200] if body else "",
                }
        return {"id": resource_id, "summary": ""}

    def ibis_get_issue(self, issue_id):
        """Mock IBISGetIssue — returns a minimal CBD."""
        self.ibis_get_issue_calls.append({"issue_id": issue_id})
        return {
            "id": issue_id,
            "description": f"Issue {issue_id}",
            "positions": [
                {"id": f"position/P-{issue_id[-8:]}",
                 "description": "A proposed approach"}
            ],
        }


def _llm_finds(text: str):
    """Return an LLM callable that always produces findings."""
    return lambda prompt: text


def _llm_none():
    """Return an LLM callable that always says NONE (no findings)."""
    return lambda prompt: "NONE"


# ---------------------------------------------------------------------------
# Tests — T1.1 through T1.10
# ---------------------------------------------------------------------------

class TestT1_1_PConditionAlwaysRuns:
    """T1.1: P condition always runs."""

    def test_p_fires_with_findings(self, mca_dir_5):
        """P condition produces corrections and creates a Resource."""
        api = MockGraphAPI()
        outcome = run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("1. Agent missed consideration X."),
        )
        # ResourceCreate called with tags containing "mca-P"
        assert len(api.resource_create_calls) >= 1
        p_calls = [c for c in api.resource_create_calls if "mca-P" in c["tags"]]
        assert len(p_calls) == 1, "Exactly one P Resource should be created"
        assert "mca-injection" in p_calls[0]["tags"]
        assert "mca-P" in p_calls[0]["tags"]

    def test_p_fires_even_without_specs_or_ibis(self, mca_dir_5):
        """P runs regardless of whether F or I conditions have context."""
        api = MockGraphAPI(specs=[], ibis=[])
        outcome = run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("1. Minor style issue."),
        )
        p_calls = [c for c in api.resource_create_calls if "mca-P" in c["tags"]]
        assert len(p_calls) == 1

    def test_p_empty_corrections_no_resource(self, mca_dir_5):
        """P condition with NONE result creates no Resource (may be empty)."""
        api = MockGraphAPI()
        outcome = run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_none(),
        )
        p_calls = [c for c in api.resource_create_calls if "mca-P" in c["tags"]]
        assert len(p_calls) == 0, "No P Resource when LLM says NONE"


class TestT1_2_FConditionRunsWhenSpecsExist:
    """T1.2: F condition runs only when specs exist."""

    def test_f_runs_when_specs_found(self, mca_dir_5):
        """F condition fires when scope has formal-model Resources."""
        specs = [
            {"id": "resource/R-spec0001", "title": "OLCSlot TLA+",
             "body": "INVARIANT SlotTransitionSafety == ..."},
        ]
        api = MockGraphAPI(specs=specs)
        outcome = run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Violation of SlotTransitionSafety."),
        )
        # Verify GraphSearch called with tags=["formal-model"]
        spec_searches = [c for c in api.graph_search_calls
                         if c.get("tags") and "formal-model" in c["tags"]]
        assert len(spec_searches) == 1

        # Verify ResourceCreate called with mca-F tag
        f_calls = [c for c in api.resource_create_calls if "mca-F" in c["tags"]]
        assert len(f_calls) == 1
        assert "mca-injection" in f_calls[0]["tags"]

    def test_f_fetches_spec_bodies_via_resource_get(self, mca_dir_5):
        """F condition calls ResourceGet to retrieve spec content."""
        specs = [
            {"id": "resource/R-spec0001", "title": "OLCSlot TLA+",
             "body": "INVARIANT Safety == ..."},
            {"id": "resource/R-spec0002", "title": "P8 spec",
             "body": "INVARIANT Liveness == ..."},
        ]
        api = MockGraphAPI(specs=specs)
        run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Violation found."),
        )
        # ResourceGet called for each spec
        assert len(api.resource_get_calls) == 2
        fetched_ids = {c["resource_id"] for c in api.resource_get_calls}
        assert "resource/R-spec0001" in fetched_ids
        assert "resource/R-spec0002" in fetched_ids


class TestT1_3_FSkipsSilentlyWhenNoSpecs:
    """T1.3: F condition skips silently when no specs."""

    def test_f_skips_when_no_formal_model_resources(self, mca_dir_5):
        """No formal-model Resources in scope → no F Resource created."""
        api = MockGraphAPI(specs=[], ibis=[])
        outcome = run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Something found."),
        )
        f_calls = [c for c in api.resource_create_calls if "mca-F" in c["tags"]]
        assert len(f_calls) == 0, "No F Resource when no specs exist"
        # No error logged — silent skip
        # Only P Resource should exist (if P found something)
        p_calls = [c for c in api.resource_create_calls if "mca-P" in c["tags"]]
        assert len(p_calls) == 1  # P always runs

    def test_f_skips_no_resource_get_calls(self, mca_dir_5):
        """No specs → no ResourceGet calls for spec bodies."""
        api = MockGraphAPI(specs=[], ibis=[])
        run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Found something."),
        )
        # ResourceGet should not be called for specs (only IBIS might call it)
        # With no IBIS either, there should be zero ResourceGet calls
        assert len(api.resource_get_calls) == 0


class TestT1_4_IConditionRunsWhenIBISExists:
    """T1.4: I condition runs only when IBIS content exists."""

    def test_i_runs_when_ibis_content_found(self, mca_dir_5):
        """I condition fires when scope has Issues/Decisions."""
        ibis = [
            {"id": "issue/I-ibis0001", "type": "Issue",
             "description": "How should auth tokens be managed?"},
            {"id": "decision/D-00008001", "type": "Decision",
             "description": "Use short-lived tokens"},
        ]
        api = MockGraphAPI(ibis=ibis)
        outcome = run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Contradicts Decision D-00008001."),
        )
        # Verify GraphSearch called with IBIS types
        ibis_searches = [c for c in api.graph_search_calls
                         if "Issue" in (c.get("types") or [])]
        assert len(ibis_searches) == 1

        # Verify ResourceCreate called with mca-I tag
        i_calls = [c for c in api.resource_create_calls if "mca-I" in c["tags"]]
        assert len(i_calls) == 1
        assert "mca-injection" in i_calls[0]["tags"]

    def test_i_calls_ibis_get_issue_for_issues(self, mca_dir_5):
        """I condition calls IBISGetIssue for Issue-type results."""
        ibis = [
            {"id": "issue/I-ibis0001", "type": "Issue",
             "description": "Design question"},
            {"id": "decision/D-00008001", "type": "Decision",
             "description": "Resolved approach"},
        ]
        api = MockGraphAPI(ibis=ibis)
        run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Found issue."),
        )
        # IBISGetIssue called for the Issue, not the Decision
        assert len(api.ibis_get_issue_calls) == 1
        assert api.ibis_get_issue_calls[0]["issue_id"] == "issue/I-ibis0001"


class TestT1_5_ISkipsSilentlyWhenNoIBIS:
    """T1.5: I condition skips silently when no IBIS content."""

    def test_i_skips_when_no_ibis_entities(self, mca_dir_5):
        """No IBIS entities in scope → no I Resource, no error."""
        api = MockGraphAPI(specs=[], ibis=[])
        outcome = run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Something."),
        )
        i_calls = [c for c in api.resource_create_calls if "mca-I" in c["tags"]]
        assert len(i_calls) == 0, "No I Resource when no IBIS content"
        # Only P should fire
        p_calls = [c for c in api.resource_create_calls if "mca-P" in c["tags"]]
        assert len(p_calls) == 1

    def test_i_skips_no_ibis_get_issue_calls(self, mca_dir_5):
        """No IBIS content → no IBISGetIssue calls."""
        api = MockGraphAPI(specs=[], ibis=[])
        run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Something."),
        )
        assert len(api.ibis_get_issue_calls) == 0


class TestT1_6_SeparateResourcesWithCorrectTags:
    """T1.6: Each condition creates separate Resource with correct tags."""

    def test_three_conditions_three_resources(self, mca_dir_5):
        """When P, F, and I all fire, 3 separate Resources are created."""
        specs = [
            {"id": "resource/R-spec0001", "title": "Spec A",
             "body": "INVARIANT Safety == ..."},
        ]
        ibis = [
            {"id": "issue/I-ibis0001", "type": "Issue",
             "description": "Key design question"},
        ]
        api = MockGraphAPI(specs=specs, ibis=ibis)
        outcome = run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Issue found by this condition."),
        )
        assert len(api.resource_create_calls) == 3, (
            f"Expected 3 Resources, got {len(api.resource_create_calls)}")

        # Verify tags per Resource
        tag_sets = {tuple(sorted(c["tags"])) for c in api.resource_create_calls}
        expected_p = tuple(sorted(["mca-injection", "mca-P", "test-domain"]))
        expected_f = tuple(sorted(["mca-injection", "mca-F", "test-domain"]))
        expected_i = tuple(sorted(["mca-injection", "mca-I", "test-domain"]))
        assert expected_p in tag_sets, f"Missing P tag set in {tag_sets}"
        assert expected_f in tag_sets, f"Missing F tag set in {tag_sets}"
        assert expected_i in tag_sets, f"Missing I tag set in {tag_sets}"

    def test_each_resource_has_domain_tag(self, mca_dir_5):
        """Each Resource is tagged with the domain slug (DD4)."""
        specs = [{"id": "resource/R-s1", "title": "S1", "body": "spec"}]
        ibis = [{"id": "issue/I-i1", "type": "Issue", "description": "Q"}]
        api = MockGraphAPI(specs=specs, ibis=ibis)
        run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="DDL-monorepo",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Finding."),
        )
        for call in api.resource_create_calls:
            assert "DDL-monorepo" in call["tags"], (
                f"Missing domain tag in {call['tags']}")

    def test_all_resources_tagged_mca_injection(self, mca_dir_5):
        """Every Resource gets the mca-injection tag."""
        specs = [{"id": "resource/R-s1", "title": "S1", "body": "spec"}]
        ibis = [{"id": "issue/I-i1", "type": "Issue", "description": "Q"}]
        api = MockGraphAPI(specs=specs, ibis=ibis)
        run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Finding."),
        )
        for call in api.resource_create_calls:
            assert "mca-injection" in call["tags"]


class TestT1_7_TaskOutcomeCommaSeparated:
    """T1.7: Task outcome contains comma-separated Resource IDs."""

    def test_two_conditions_two_ids(self, mca_dir_5):
        """P and F fire, I skips → outcome = 'R-xxx,R-yyy'."""
        specs = [
            {"id": "resource/R-spec0001", "title": "Spec",
             "body": "INVARIANT X"},
        ]
        api = MockGraphAPI(specs=specs, ibis=[])
        outcome = run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Violation found."),
        )
        parts = outcome.split(",")
        assert len(parts) == 2, f"Expected 2 IDs, got: {outcome}"
        # Each part is a valid Resource ID pattern
        import re
        for part in parts:
            assert re.match(r'^R-[a-f0-9]{8}$', part), (
                f"Invalid Resource ID format: {part}")

    def test_three_conditions_three_ids(self, mca_dir_5):
        """All conditions fire → outcome = 'R-xxx,R-yyy,R-zzz'."""
        specs = [{"id": "resource/R-s1", "title": "S1", "body": "spec"}]
        ibis = [{"id": "issue/I-i1", "type": "Issue", "description": "Q"}]
        api = MockGraphAPI(specs=specs, ibis=ibis)
        outcome = run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Issue."),
        )
        parts = outcome.split(",")
        assert len(parts) == 3

    def test_single_condition_single_id(self, mca_dir_5):
        """Only P fires → outcome = 'R-xxx' (single ID, no comma)."""
        api = MockGraphAPI(specs=[], ibis=[])
        outcome = run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Minor issue."),
        )
        assert "," not in outcome
        import re
        assert re.match(r'^R-[a-f0-9]{8}$', outcome), (
            f"Expected single Resource ID, got: {outcome}")

    def test_resource_ids_are_unique(self, mca_dir_5):
        """Each condition creates a distinct Resource ID."""
        specs = [{"id": "resource/R-s1", "title": "S1", "body": "spec"}]
        ibis = [{"id": "issue/I-i1", "type": "Issue", "description": "Q"}]
        api = MockGraphAPI(specs=specs, ibis=ibis)
        outcome = run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Issue."),
        )
        parts = outcome.split(",")
        assert len(parts) == len(set(parts)), "Resource IDs must be unique"


class TestT1_8_NothingWhenNoConditionFires:
    """T1.8: NOTHING when no condition fires."""

    def test_nothing_when_all_conditions_return_none(self, mca_dir_5):
        """All conditions produce NONE → outcome = 'NOTHING'."""
        specs = [{"id": "resource/R-s1", "title": "S1", "body": "spec"}]
        ibis = [{"id": "issue/I-i1", "type": "Issue", "description": "Q"}]
        api = MockGraphAPI(specs=specs, ibis=ibis)
        outcome = run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_none(),
        )
        assert outcome == "NOTHING"

    def test_nothing_no_resources_created(self, mca_dir_5):
        """NOTHING outcome means no ResourceCreate calls."""
        api = MockGraphAPI()
        outcome = run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_none(),
        )
        assert outcome == "NOTHING"
        assert len(api.resource_create_calls) == 0, (
            "No Resources created when outcome is NOTHING")

    def test_nothing_p_only_domain_no_specs_no_ibis(self, mca_dir_5):
        """P-only domain, P says NONE → NOTHING."""
        api = MockGraphAPI(specs=[], ibis=[])
        outcome = run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_none(),
        )
        assert outcome == "NOTHING"


class TestT1_9_InsufficientEpisodes:
    """T1.9: Insufficient episodes → NOTHING."""

    def test_two_episodes_insufficient(self, mca_dir_2):
        """2 episodes (below 3 minimum) → NOTHING — insufficient episodes."""
        api = MockGraphAPI(
            specs=[{"id": "resource/R-s1", "title": "S1", "body": "spec"}],
            ibis=[{"id": "issue/I-i1", "type": "Issue", "description": "Q"}],
        )
        outcome = run_mca_critic(
            mca_recent_dir=mca_dir_2,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Should not be called."),
        )
        assert "insufficient" in outcome.lower(), (
            f"Expected 'insufficient' in outcome, got: {outcome}")

    def test_insufficient_no_conditions_run(self, mca_dir_2):
        """Below threshold → no graph API calls at all."""
        api = MockGraphAPI()
        run_mca_critic(
            mca_recent_dir=mca_dir_2,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Should not be called."),
        )
        assert len(api.graph_search_calls) == 0, "No GraphSearch when insufficient"
        assert len(api.resource_create_calls) == 0, "No ResourceCreate when insufficient"
        assert len(api.ibis_get_issue_calls) == 0, "No IBISGetIssue when insufficient"

    def test_zero_episodes_insufficient(self, tmp_path):
        """Empty mca-recent/ → NOTHING — insufficient episodes."""
        mca_dir = str(tmp_path / "mca-recent")
        os.makedirs(mca_dir, mode=0o700)
        api = MockGraphAPI()
        outcome = run_mca_critic(
            mca_recent_dir=mca_dir,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Should not be called."),
        )
        assert "insufficient" in outcome.lower()

    def test_nonexistent_mca_dir_insufficient(self, tmp_path):
        """Nonexistent mca-recent/ → NOTHING — insufficient episodes."""
        mca_dir = str(tmp_path / "nonexistent" / "mca-recent")
        api = MockGraphAPI()
        outcome = run_mca_critic(
            mca_recent_dir=mca_dir,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Should not be called."),
        )
        assert "insufficient" in outcome.lower()

    def test_exactly_three_episodes_sufficient(self, tmp_path):
        """3 episodes (at threshold) → conditions run."""
        mca_dir = _stage_episodes(tmp_path, 3)
        api = MockGraphAPI()
        outcome = run_mca_critic(
            mca_recent_dir=mca_dir,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Found issue."),
        )
        assert "insufficient" not in outcome.lower()
        # P should have fired
        p_calls = [c for c in api.resource_create_calls if "mca-P" in c["tags"]]
        assert len(p_calls) == 1


class TestT1_10_FormalSpecRelevance:
    """T1.10: F selects specs by relevance to the trajectory (design DD1)."""

    def _run(self, mca_dir, api, **kw):
        return run_mca_critic(
            mca_recent_dir=mca_dir, scope_id="scope/S-test0001",
            domain_tag="test-domain", graph_search=api.graph_search,
            resource_create=api.resource_create, resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue, **kw)

    def test_searches_every_spec_tag_with_trajectory(self, mca_dir_5):
        api = MockGraphAPI()
        self._run(mca_dir_5, api, llm_call=_llm_none())
        spec_calls = [c for c in api.graph_search_calls
                      if c["tags"] and set(c["tags"]) & set(SPEC_TAGS)]
        assert sorted(c["tags"][0] for c in spec_calls) == sorted(SPEC_TAGS)
        assert set(SPEC_TAGS) == {"formal-model", "tla+", "tlaplus"}
        # Query is the trajectory, not a fixed "formal specification" string
        traj = _build_trajectory_summary(_read_episodes(mca_dir_5))
        assert all(c["query"] == traj for c in spec_calls)
        # No scope filter (bug: tags + scope_id -> 0 hits)
        assert all(c.get("scope_id") is None and c.get("scope_walk") is None
                   for c in spec_calls)

    def test_spec_tagged_only_tla_is_found(self, mca_dir_5):
        api = MockGraphAPI(specs_by_tag={"tla+": [
            {"id": "resource/R-tla", "score": 0.9, "body": "INVARIANT T"}]})
        out = self._run(mca_dir_5, api, llm_call=_llm_finds("Violates T."))
        assert any("mca-F" in c["tags"] for c in api.resource_create_calls), out

    def test_merged_ranked_by_best_score_no_duplicates(self, mca_dir_5):
        a = {"id": "resource/R-aaa", "score": 1.1, "body": "A"}
        a_close = {"id": "resource/R-aaa", "score": 0.4, "body": "A"}
        b = {"id": "resource/R-bbb", "score": 0.7, "body": "B"}
        api = MockGraphAPI(specs_by_tag={"formal-model": [a, b],
                                         "tla+": [a_close]})
        self._run(mca_dir_5, api, llm_call=_llm_none())
        got = [c["resource_id"] for c in api.resource_get_calls]
        assert got == ["resource/R-aaa", "resource/R-bbb"]

    def test_proc_has_no_char_caps(self):
        """Design §9.3: no spec/IBIS/context char caps in the procedure."""
        for pat in (r"Truncate", r"\d+K chars", r"\d,000 chars", r"up to \d+ specs"):
            assert not _re.search(pat, _PROC_TEXT), pat


class TestCriticSelection:
    """Only the critics named in the task's Critics: line run (§9.2)."""

    def _run(self, mca_dir, api, critics):
        return run_mca_critic(
            mca_recent_dir=mca_dir, scope_id="scope/S-test0001",
            domain_tag="test-domain", graph_search=api.graph_search,
            resource_create=api.resource_create, resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Finding."), critics=critics)

    def _api(self):
        return MockGraphAPI(
            specs=[{"id": "resource/R-s1", "body": "INVARIANT X"}],
            ibis=[{"id": "issue/I-00000001", "type": "Issue"}])

    @pytest.mark.parametrize("critics,tags", [
        (CRITICS, {"mca-P", "mca-F", "mca-I"}),
        (("domain_expert",), {"mca-P"}),
        (("formal_spec",), {"mca-F"}),
        (("ibis_connections",), {"mca-I"}),
        (("domain_expert", "ibis_connections"), {"mca-P", "mca-I"}),
    ])
    def test_only_selected_critics_create_resources(self, mca_dir_5, critics, tags):
        api = self._api()
        self._run(mca_dir_5, api, critics)
        got = {t for c in api.resource_create_calls for t in c["tags"]
               if t in ("mca-P", "mca-F", "mca-I")}
        assert got == tags

    def test_unselected_critics_do_no_graph_reads(self, mca_dir_5):
        api = self._api()
        self._run(mca_dir_5, api, ("domain_expert",))
        assert api.graph_search_calls == []
        assert api.resource_get_calls == [] and api.ibis_get_issue_calls == []

    def test_no_critics_nothing(self, mca_dir_5):
        assert self._run(mca_dir_5, self._api(), ()) == "NOTHING"

    def test_procedure_keeps_non_issue_ibis_hits(self):
        """Step 5 must not drop Position/Argument/Evidence results: each is
        resolved to its Issue (so status rules
        apply, 3p contrib-r22 IBIS M1) or kept marked status unknown."""
        step5 = _PROC_TEXT[_PROC_TEXT.find("### 5."):_PROC_TEXT.find("### 6.")]
        assert "else:                                    # Position, Argument, Evidence" in step5
        assert "issues.update(found)" in step5
        assert '"status": "unknown — do not cite as guidance"' in step5
        assert "responds-to" in step5 and "supports" in step5 and "grounds" in step5
        assert "IBISGetIssue(issue_id=iid)" in step5

    def test_calibration_examples_cite_no_real_ids(self):
        """Examples must not cite a real entity for a consideration it does
        not state: every decision id in the procedure is a synthetic
        placeholder (leading 0000, as public-lint's synthetic ids)."""
        assert not _re.search(r"\bD-(?!0000)[0-9a-f]{8}\b", _PROC_TEXT)

    def test_procedure_reads_results_consistently(self):
        """Every GraphSearch in the procedure is consumed via .results."""
        import re
        calls = re.findall(r"GraphSearch\((?:[^()]|\([^()]*\))*\)(\.results)?", _PROC_TEXT)
        assert calls and all(c == ".results" for c in calls), calls

    def test_procedure_names_each_critic(self):
        for c in CRITICS:
            assert f"`{c}`" in _PROC_TEXT, c
        params = _PROC_TEXT.split("## Parameters", 1)[1].split("## ", 1)[0]
        assert "Critics:" in params


# ---------------------------------------------------------------------------
# Additional edge case tests (complement T1.1–T1.10)
# ---------------------------------------------------------------------------

class TestEdgeCases:
    """Edge cases: partial failures, empty spec bodies, IBISGetIssue errors."""

    def test_resource_get_failure_for_spec_skips_gracefully(self, mca_dir_5):
        """If ResourceGet fails for a spec, remaining specs still work."""
        specs = [
            {"id": "resource/R-fail", "title": "Failing spec", "body": ""},
            {"id": "resource/R-ok01", "title": "Good spec",
             "body": "INVARIANT X == ..."},
        ]
        call_count = [0]

        def failing_resource_get(resource_id, include_content=False):
            call_count[0] += 1
            if resource_id == "resource/R-fail":
                raise Exception("ResourceGet failed")
            return {"id": resource_id, "content": "INVARIANT X == ..."}

        api = MockGraphAPI(specs=specs)
        outcome = run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=failing_resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Violation."),
        )
        # F should still fire with the one good spec
        f_calls = [c for c in api.resource_create_calls if "mca-F" in c["tags"]]
        assert len(f_calls) == 1

    def test_ibis_get_issue_failure_continues(self, mca_dir_5):
        """If IBISGetIssue fails for one issue, others still provide context."""
        ibis = [
            {"id": "issue/I-fail001", "type": "Issue", "description": "Q1"},
            {"id": "issue/I-ok000001", "type": "Issue", "description": "Q2"},
        ]

        def failing_ibis_get(issue_id):
            if issue_id == "issue/I-fail001":
                raise Exception("IBISGetIssue failed")
            return {"id": issue_id, "description": f"Issue {issue_id}",
                    "positions": []}

        api = MockGraphAPI(ibis=ibis)
        outcome = run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=failing_ibis_get,
            llm_call=_llm_finds("Issue found."),
        )
        # I should still fire with the one good issue
        i_calls = [c for c in api.resource_create_calls if "mca-I" in c["tags"]]
        assert len(i_calls) == 1

    def test_empty_spec_body_skipped(self, mca_dir_5):
        """Spec with empty content_body is skipped, others still used."""
        specs = [
            {"id": "resource/R-empty1", "title": "Empty spec", "body": ""},
            {"id": "resource/R-good01", "title": "Good spec",
             "body": "INVARIANT Y == ..."},
        ]
        api = MockGraphAPI(specs=specs)
        prompts_seen = []

        def capturing_llm(prompt):
            prompts_seen.append(prompt)
            return "Violation of Y."

        outcome = run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=capturing_llm,
        )
        f_calls = [c for c in api.resource_create_calls if "mca-F" in c["tags"]]
        assert len(f_calls) == 1

    def test_all_specs_empty_f_does_not_fire(self, mca_dir_5):
        """If all spec bodies are empty, F condition does not fire."""
        specs = [
            {"id": "resource/R-empty1", "title": "Empty", "body": ""},
            {"id": "resource/R-empty2", "title": "Also empty", "body": ""},
        ]
        api = MockGraphAPI(specs=specs)
        outcome = run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-test0001",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Issue."),
        )
        f_calls = [c for c in api.resource_create_calls if "mca-F" in c["tags"]]
        assert len(f_calls) == 0, "F should not fire when all spec bodies are empty"

    def test_scope_id_propagated_to_resource_create(self, mca_dir_5):
        """Each ResourceCreate call uses the correct scope_id."""
        api = MockGraphAPI()
        run_mca_critic(
            mca_recent_dir=mca_dir_5,
            scope_id="scope/S-myproject",
            domain_tag="test-domain",
            graph_search=api.graph_search,
            resource_create=api.resource_create,
            resource_get=api.resource_get,
            ibis_get_issue=api.ibis_get_issue,
            llm_call=_llm_finds("Issue."),
        )
        for call in api.resource_create_calls:
            assert call["scope_id"] == "scope/S-myproject"


# ---------------------------------------------------------------------------
# Critics reach the worker: config.yaml mca.critics → task description
# ---------------------------------------------------------------------------

class TestCriticsInTaskDescription:
    """MCACriticProc is an LLM prompt and cannot read config.yaml; the stop
    hook names the enabled critics in the task description (§9.2)."""

    @pytest.fixture(autouse=True)
    def _isolate(self, monkeypatch, tmp_path):
        import neptune_memory.config as cfg
        monkeypatch.setattr(cfg, "CONFIG_DIR", tmp_path)
        monkeypatch.setattr(cfg, "CONFIG_PATH", tmp_path / "config.yaml")
        self.path = tmp_path / "config.yaml"

    def test_default_is_all_critics(self):
        from neptune_memory.mca import format_mca_critics
        assert format_mca_critics() == (
            "Critics: domain_expert, formal_spec, ibis_connections.")

    def test_operator_selection_rendered(self):
        from neptune_memory.mca import format_mca_critics
        self.path.write_text("mca:\n  critics: [formal_spec]\n")
        assert format_mca_critics() == "Critics: formal_spec."

    def test_empty_list_renders_none(self):
        from neptune_memory.mca import format_mca_critics
        self.path.write_text("mca:\n  critics: []\n")
        assert format_mca_critics() == "Critics: none."

    def test_invalid_config_falls_back_to_all(self):
        from neptune_memory.mca import format_mca_critics
        self.path.write_text("mca:\n  critics: [bogus]\n")
        assert format_mca_critics().startswith("Critics: domain_expert")

    def test_names_match_config_and_proc(self):
        from neptune_memory.config import MCA_DEFAULT_CRITICS
        from neptune_memory.global_procedures import MCA_PROCEDURE_CRITICS
        assert tuple(MCA_DEFAULT_CRITICS) == CRITICS
        assert MCA_PROCEDURE_CRITICS["MCACriticProc.md"] == CRITICS

    def test_stop_hook_sends_critics_and_no_agent_iri_gate(self):
        src = (Path(__file__).resolve().parent.parent / "hooks" / "stop").read_text()
        assert "format_mca_critics(_mca_cfg)" in src   # the gated, validated dict
        assert 'os.environ.get("NEPTUNE_MEMORY_AGENT_IRI")' not in src
        assert "if not agent_iri" not in src


class TestICriticStalenessChecks:
    """Step 5 carries the three I-critic checks from the wrong-rating
    analysis (i-critic-wrong-analysis.md): staleness, self-dedup, recency.
    Text checks only: the procedure is LLM-executed."""

    STEP5 = _PROC_TEXT[_PROC_TEXT.find("### 5."):_PROC_TEXT.find("### 6.")]
    EXAMPLES = _PROC_TEXT[_PROC_TEXT.find("## Calibration Examples"):]

    def test_kit_version_bumped(self):
        import re
        m = re.match(r"<!-- kit-version: (\d+) -->", _PROC_TEXT)
        assert m and int(m.group(1)) >= 11

    def test_staleness_check(self):
        s = self.STEP5
        assert "Staleness check" in s
        assert 'types=["Decision", "Issue"]' in s
        assert "since=<cited entity's created>" in s
        assert "newest first" in s
        assert "git log refs/mca/mainline" in s and "--grep=<cited id>" in s
        assert "git fetch origin mainline && git update-ref refs/mca/mainline FETCH_HEAD" in s
        assert "mainline:refs/mca/mainline" not in s
        assert "do not cite it as current" in s
        # the check runs before a finding cites the entity
        assert s.find("Staleness check") < s.find("Rules for the I critic")

    def test_recency_window(self):
        s = self.STEP5
        assert "Recency" in s
        assert 'ep["conversation_id"] == current_conv' in s
        # no wall-clock bound
        assert "24h" not in s and "24 h" not in s and "now -" not in s
        assert "query=i_trajectory" in s.split("ibis_results = GraphSearch(", 1)[1][:40]
        assert "Never cite a turn by its\nnumber" in s

    def test_analysis_uses_window(self):
        # M1: the analysis and grounding name i_trajectory, not trajectory
        s = self.STEP5
        assert "With the IBIS context and `i_trajectory`, analyze" in s
        assert "grounded in `i_trajectory`" in s
        assert "work in `i_trajectory`" in s
        assert "the trajectory" not in s

    def test_no_time_window_anywhere(self):
        # no step selects, expires or throttles by
        # wall-clock duration.
        import re
        s = _PROC_TEXT
        assert "i_support" not in s
        assert not re.search(r"<= ?\d+ ?(h|hours?|min|minutes?|days?)\b", s)

    def test_hazard_class_not_suppressed(self):
        # M2
        s = self.STEP5
        assert "repeats the same hazard class" in s
        assert "Suppress only a finding about the already-fixed instance." in s

    def test_no_self_dedup_step(self):
        # rating-driven dedup is its own feature
        s = self.STEP5
        assert "Self-dedup" not in s
        assert 'tags=["mca-I"]' not in s
        assert "oa#hasTarget" not in s

    def test_one_calibration_example_per_check(self):
        e = self.EXAMPLES
        for tag in ("(5a)", "(5c)"):
            assert tag in e, tag

    def test_existing_step5_rules_kept(self):
        s = self.STEP5
        for rule in ("Treat `rejected` Positions and `superseded` Decisions as rejected",
                     "A `revised`\n  Decision is in force",
                     "Only report an Issue as ignored if its status is `open`.",
                     "Never invent a consideration a cited entity does not state",
                     "Do not assert a supports/opposes/grounds direction",
                     "**If no IBIS content found: skip.**",
                     "MCA-ERROR: I: <tool> failed for <id>: <error>",
                     'tags=["mca-injection", "mca-I", "{domain-slug}"]'):
            assert rule in s, rule


# ---------------------------------------------------------------------------
# I critic v3: lifecycle hops, falsifier confirmation, v2 review SHOULDs
# ---------------------------------------------------------------------------

def _code_block_after(text, marker):
    """Return the first fenced code block that contains ``marker``."""
    start = text.find(marker)
    assert start >= 0, marker
    a = text.rfind("```", 0, start)
    b = text.find("```", start)
    return text[a + 3:b]


_MEM = "http://aws.amazon.com/neptune/memory/vocab#"
_G = "https://g.example/"


class TestICriticV3:
    STEP5 = _PROC_TEXT[_PROC_TEXT.find("### 5."):_PROC_TEXT.find("### 6.")]

    def _decision_ns(self):
        ns = {"MEM": _MEM}
        exec(_code_block_after(self.STEP5, "def decision_state"), ns)
        return ns

    def test_kit_version_14(self):
        assert _PROC_TEXT.startswith("<!-- kit-version: 14 -->")

    def test_position_status_hop(self):
        s = self.STEP5
        assert "Lifecycle hops (MUST" in s
        assert "read the status of EVERY Position" in s
        assert "Only an `adopted` Position is the plan" in s
        # the hop runs before the staleness check and the analysis
        assert s.find("Lifecycle hops") < s.find("#### 5c.") < s.find("analyze:")

    def test_decision_chain_query_shape(self):
        q = self._decision_ns()["DECISION_CHAIN"]
        for edge in ("vocab#status`", "vocab#precededBy`]->(d)",
                     "vocab#overrides`", "relation/latest-version`"):
            assert edge in q, edge
        assert q.count("{") == q.count("}")
        # no unexpanded prefixes in raw Cypher
        assert "memory:" not in q and "iana:" not in q and "dcterms:" not in q

    def test_decision_state_behaviour(self):
        # Rows shaped like live DECISION_CHAIN results.
        st = self._decision_ns()["decision_state"]
        sup = {"status": _MEM + "status-superseded",
               "newer": [{"id": _G + "decision/D-b", "status": _MEM + "status-active"}]}
        assert st(sup) == "history"
        # revised stays in force
        assert st({**sup, "status": _MEM + "status-revised"}) == "check-newer"
        assert st({"status": _MEM + "status-revised", "newer": []}) == "current"
        chk = {"status": _MEM + "status-active",
               "newer": [{"id": _G + "decision/D-n", "status": _MEM + "status-active"}]}
        assert st(chk) == "check-newer"
        # absent status edge on the newer decision = active
        assert st({"status": None, "newer": [{"id": _G + "d/D-n", "status": None}]}) == "check-newer"
        # OPTIONAL MATCH with no newer decision yields one all-null map
        assert st({"status": _MEM + "status-active",
                   "newer": [{"id": None, "status": None, "created": None}]}) == "current"
        # a newer revised decision is still read before citing
        assert st({"status": None, "newer": [
            {"id": _G + "d/D-n", "status": _MEM + "status-revised"}]}) == "check-newer"
        assert st({"status": None, "newer": []}) == "current"
        assert st({"status": _MEM + "status-upheld", "newer": []}) == "current"
        assert st({"status": _MEM + "status-upheld", "newer": [
            {"id": _G + "d/D-n", "status": _MEM + "status-active"}]}) == "check-newer"
        # a newer decision that is itself superseded does not override
        assert st({"status": None, "newer": [
            {"id": _G + "d/D-n", "status": _MEM + "status-superseded"}]}) == "current"

    def test_window_behaviour(self):
        # Execute 5a's window code on synthetic staged episodes.
        from datetime import timedelta
        code = _code_block_after(self.STEP5, "i_episodes = [")
        code = (code.replace("<trajectory built as in step 1, from i_episodes only>",
                             "[e['episode_id'] for e in i_episodes]"))
        now = datetime(2026, 10, 29, 12, tzinfo=timezone.utc)
        def ep(eid, conv, hours):
            return {"episode_id": eid, "conversation_id": conv,
                    "created": (now - timedelta(hours=hours)).isoformat()}
        eps = [ep("E-old-other", "c1", 50), ep("E-old-same", "c2", 30),
               ep("E-new-other", "c1", 2), ep("E-new-1", "c2", 3), ep("E-new-2", "c2", 1)]
        ns = {"recent_episodes": eps}
        exec(code, ns)
        # the conversation bounds it; a 30 h-old turn of it is kept
        assert [e["episode_id"] for e in ns["i_episodes"]] == [
            "E-old-same", "E-new-1", "E-new-2"]

    def test_falsifier_confirmation(self):
        s = self.STEP5
        assert "#### 5d. Confirm a falsifying fact" in s
        assert "A fact the agent only reports, suspects or is still investigating is not\nconfirmed" in s
        assert "not as the expected failure of a\n  negative or mutation config" in s
        assert "phrase it as a check, never a\n  claim" in s
        assert "give\n  no reopen or supersede directive" in s
        assert s.find("#### 5d.") < s.find("Rules for the I critic")

    def test_current_code_before_history(self):
        s = self.STEP5
        assert "git show refs/mca/mainline:<file>" in s
        assert s.find("git show refs/mca/mainline:<file>") < s.find("--grep=<cited id>")
        assert "-S <symbol> -- <files>" in s
        assert "Read a commit's diff only when 1 and 2 disagree" in s
        assert "git log refs/mca/mainline --oneline -- <files" not in s

    def test_examples_for_v3(self):
        e = _PROC_TEXT[_PROC_TEXT.find("## Calibration Examples"):]
        assert "Example 12" in e and "(5b)" in e
        assert "Example 13" in e and "(5d)" in e

    # -- v3 review SHOULDs 1, 2, 4 ------------------------------------------

    def test_decision_chain_contract(self):
        s = self.STEP5
        assert "`$did` is the Decision's full IRI" in s
        assert "Never pass a short `D-`" in s
        st = self._decision_ns()["decision_state"]
        assert st(None) == "failed"
        assert "zero rows, so the read failed" in s
        assert "never call it active" in s

    def test_decision_chain_bounded(self):
        q = self._decision_ns()["DECISION_CHAIN"]
        assert "})[0..10] AS newer" in q
        assert "collect(DISTINCT o.id)[0..10] AS overrides" in q
        assert "ORDER BY n.`http://purl.org/dc/terms/created` DESC" in q
        assert q.find("ORDER BY") < q.find("AS newer")
        assert "capped at 10 entries each" in self.STEP5

    def _falsifier_form(self):
        ns = {}
        exec(_code_block_after(self.STEP5, "def falsifier_form"), ns)
        return ns["falsifier_form"]

    def test_5e_confirmed_falsifier_is_claim(self):
        f = self._falsifier_form()
        for src in ("neptune_memory/graph.py:120@abc1234", "D-00000008",
                    "EV-00000001", "T-00008027", "E-00000042"):
            assert f(src) == "claim", src

    def test_5e_unconfirmed_falsifier_is_check_never_suppressed(self):
        f = self._falsifier_form()
        for src in (None, ""):
            form = f(src)
            assert form == "check"
            assert form is not None   # 5d never silences a finding

    def test_5e_examples_have_no_reopen_directive(self):
        e = _PROC_TEXT[_PROC_TEXT.find("### Example 13"):
                       _PROC_TEXT.find("## Important")]
        refl = e[e.find("I reflection:"):e.find("Contrast:")]
        assert refl.strip().startswith("I reflection: \"If ")
        assert "confirm" in refl
        # the check names the affected records, but directs nothing
        assert "I-0000000a" in refl and "P-00000009" in refl
        for directive in ("Reopen ", "reopen I-", "supersede ", "Supersede "):
            assert directive not in refl, directive
        e12 = _PROC_TEXT[_PROC_TEXT.find("### Example 12"):
                         _PROC_TEXT.find("### Example 13")]
        for directive in ("Reopen ", "reopen I-", "Supersede "):
            assert directive not in e12, directive


class TestCriticBugfix1:
    """Live critic bugs from critics-eval/TRIAGE.md.
    Text checks only: the procedure is LLM-executed."""

    STEP3 = _PROC_TEXT[_PROC_TEXT.find("### 3."):_PROC_TEXT.find("### 4.")]
    STEP4A = _PROC_TEXT[_PROC_TEXT.find("#### 4a."):_PROC_TEXT.find("#### 4b.")]
    STEP6 = _PROC_TEXT[_PROC_TEXT.find("### 6."):_PROC_TEXT.find("## Calibration Examples")]

    def test_step6_forbids_other_lines(self):
        s = " ".join(self.STEP6.split())
        assert "No other lines (MUST)" in s
        for banned in ("Run summary:", "`P:` / `F:` / `I:`", "bullet list"):
            assert banned in s, banned

    def test_outcome_example_right_is_compliant_wrong_is_not(self):
        from neptune_memory.mca import parse_critic_outcome
        e = _PROC_TEXT[_PROC_TEXT.find("### Example 5b"):
                       _PROC_TEXT.find("### Example 6")]
        blocks = e.split("```")
        wrong, right = blocks[1].strip(), blocks[3].strip()
        assert parse_critic_outcome(wrong)[2] is False
        ids, errors, ok = parse_critic_outcome(right)
        assert ok is True and ids == [] and len(errors) == 1

    def test_live_multiline_outcome_is_noncompliant(self):
        from neptune_memory.mca import parse_critic_outcome
        live = ("NOTHING\nRun summary: 20 episodes.\nP: skip.\n"
                "F: silent. Searches: formal-model/up 0\nI: 5 hits.")
        assert parse_critic_outcome(live)[2] is False

    def test_p_checks_constraint_status_before_citing(self):
        s = self.STEP3
        assert "#### 3a. Constraint status (MUST" in s
        q = _code_block_after(s, "overridden_by")
        assert "vocab#status`]->(s)" in q and "vocab#overrides`]->(c)" in q
        assert "memory:" not in q and "dcterms:" not in q   # full IRIs only
        assert 'types=["Decision"]' in q and "since=<row created>" in q
        flat = " ".join(s.split())
        assert "#status-superseded` (the legacy state" in flat
        assert "NOT in force" in flat
        assert "MCA-ERROR: P: constraint status check failed" in flat
        # the check precedes writing the reflection
        assert s.find("#### 3a.") < s.find("write the reflection")

    def test_p_absent_constraint_status_is_active(self):
        # a row whose status is null matched no
        # 3a bullet. Per the IA, absent status means active, and the
        # newer-Decision check still applies to such a row.
        s = self.STEP3
        sec = s[s.find("#### 3a."):s.find("#### 3b.")]
        flat = " ".join(sec.split())
        assert "Status null (no status edge): absent status means `active`" in flat
        assert "still apply the newer-Decision check" in flat
        # the null-status rule comes before the newer-Decision bullet it defers to
        assert flat.find("Status null") < flat.find("A newer `active` Decision")
        # "no row" (id not found) is distinct from a row with null status
        assert "returns no row (the id matched no node)" in flat

    _VOCAB = "http://aws.amazon.com/neptune/memory/vocab#"

    def _p3a(self):
        s = self.STEP3
        sec = s[s.find("#### 3a."):s.find("#### 3b.")]
        return sec, " ".join(sec.split())

    def _bullet(self, flat, start):
        """The 3a sub-bullet that starts with start (up to the next one)."""
        i = flat.find(start)
        assert i >= 0, start
        j = flat.find(" - ", i + len(start))
        return flat[i:j if j >= 0 else len(flat)]

    def test_p_status_is_compared_as_vocabulary_iri(self):
        # The graph's constraint status nodes are vocabulary IRIs (58 active,
        # 4 deprecated, 2 superseded; the rest have no status edge): 3a
        # returns s.id and compares the whole IRI, not a label.
        sec, flat = self._p3a()
        q = _code_block_after(sec, "overridden_by")
        assert "RETURN s.id AS status" in " ".join(q.split())
        assert "prefLabel" not in q
        assert "`status` is the status concept's IRI (`s.id`)" in flat
        assert "Compare the whole IRI, never a label or a suffix" in flat

    @pytest.mark.parametrize("status", ["status-deprecated", "status-superseded"])
    def test_p_deprecated_and_superseded_are_not_in_force(self, status):
        _, flat = self._p3a()
        b = self._bullet(flat, f"`{self._VOCAB}status-deprecated`")
        assert f"`{self._VOCAB}{status}`" in b
        assert "NOT in force. Do not cite it against the work." in b

    def test_p_active_is_in_force_with_the_decision_check(self):
        _, flat = self._p3a()
        b = self._bullet(flat, f"`{self._VOCAB}status-active`:")
        assert "in force, subject to the newer-Decision check below" in b
        assert "NOT in force" not in b

    def test_p_absent_status_is_active(self):
        _, flat = self._p3a()
        b = self._bullet(flat, "Status null (no status edge)")
        assert "absent status means `active` (IA)" in b
        assert "still apply the newer-Decision check" in b
        assert "MCA-ERROR" not in b

    def test_p_unknown_status_is_a_check_and_an_error(self):
        _, flat = self._p3a()
        b = self._bullet(flat, "Any other value")
        assert "Do not drop the constraint silently" in b
        assert "do not cite it as in force" in b
        assert '"confirm CN-x is still in force: its status is <status>"' in b
        assert "`MCA-ERROR: P: unknown constraint status <status> for <id>` (1c)" in b
        # every known status is named in full, so a label never matches
        for st in ("status-active", "status-deprecated", "status-superseded"):
            assert f"`{self._VOCAB}{st}`" in flat
        assert "`active`, `deprecated`)" not in flat   # the old label list

    def test_p_override_counts_only_from_a_decision_in_force(self):
        # any overriding node made the constraint
        # not in force, even a superseded Decision. 3a returns each
        # overriding Decision with its status IRI and gates on it.
        sec, flat = self._p3a()
        q = " ".join(_code_block_after(sec, "overridden_by").split())
        assert "(d)-[:`http://aws.amazon.com/neptune/memory/vocab#status`]->(ds)" in q
        assert "collect(DISTINCT {id: d.id, status: ds.id}) WHERE o.id IS NOT NULL" in q
        assert "collect(DISTINCT d.id)" not in q
        assert "or an `overridden_by` entry that is in force (below)" in flat
        b = self._bullet(flat, "Each `overridden_by` entry")
        assert "status is null (absent means active)" in b
        for st in ("status-active", "#status-upheld", "#status-revised"):
            assert st in b
        assert f"does NOT override when its status is `{self._VOCAB}status-superseded`" in b
        assert "`MCA-ERROR: P: unknown decision status <status> for <decision id>` (1c)" in b

    def test_p_confirms_premise_or_phrases_check(self):
        flat = " ".join(self.STEP3.split())
        assert "#### 3b. Confirm a premise" in flat
        assert ("git fetch origin mainline && git update-ref "
                "refs/mca/mainline FETCH_HEAD") in flat
        assert "git show refs/mca/mainline:<file>" in flat
        assert "phrase it as a check, never a claim" in flat
        assert "never presented as a finding" in flat
        assert self.STEP3.find("#### 3b.") < self.STEP3.find("write the reflection")

    def test_p_has_no_self_dedup_step(self):
        # rating-driven dedup is its own feature
        s = self.STEP3
        assert "Self-dedup" not in s
        assert 'tags=["mca-P"],' not in s

    def test_f_4a_tag_searches_have_no_scope_filter(self):
        q = _code_block_after(self.STEP4A, "for tag in [")
        assert "scope_id" not in q.replace("tags + scope_id", "")
        assert "scope_walk" not in q and "parents" not in q
        flat = " ".join(self.STEP4A.split())
        assert "EXACTLY these 4 rows" in flat
        assert "/up" not in flat and "/down" not in flat
        # the repo find of *.tla is kept
        assert "-name '*.tla'" in self.STEP4A
