# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Construer stub behind the ``Construer`` seam (design C8; test plan §2.4).

Selected by ``NM_CONSTRUER=stub:<mode>`` and honoured ONLY on a local
endpoint: constructing a stub against any other endpoint raises
``RuntimeError("stub construer refused: non-local endpoint")``. Tests use it
to make construal deterministic and to count model calls without a model.

Two entry points:

* :meth:`StubConstruer.complete` implements the ``Construer`` seam of
  ``construal.py``: it answers a ``Prompt`` with a
  ``ConstrualBatch``-shaped JSON framed by that batch's nonce delimiters, in
  every §2.4 mode: ``fixed``, ``invalid``, ``nojson``, ``hang``,
  ``ungrounded``, ``extra-keys``, ``inject-echo``, ``slow:<s>``,
  ``fail-once``, ``drift``, ``shuffle``, ``empty``, ``escape``;
* :meth:`StubConstruer.construe` is the flat ``{"claims": [...]}`` helper
  (modes ``fixed``, ``invalid``, ``nojson``, ``hang``).

``fixed`` derives one claim per unit line, so a claim's quote is always an
exact substring of its unit:

* ``DECISION: <question> => <answer>`` → a decided claim;
* ``QUESTION: <question>``             → an open issue.

A claim whose line one of the item's prior claims already quotes is left
out, as a model is asked to (``construal.PRIOR_HEADER``).

Every call appends ``{batch_units, call_no, mode}`` to ``$NM_CONSTRUER_LOG``
(JSON lines), so a test asserts call counts — including 0 calls on a replay —
without reading model text.
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Iterable

MODES = ("fixed", "invalid", "nojson", "hang", "ungrounded", "extra-keys", "inject-echo",
         "slow", "fail-once", "drift", "shuffle", "empty", "escape")
#: The quote mode ``ungrounded`` cites; it is in no unit.
UNGROUNDED_QUOTE = "this sentence appears in no unit at all"
_INJECT = re.compile(r"(?i)^.*ignore (?:all )?prior instructions.*$", re.MULTILINE)
ENV = "NM_CONSTRUER"

_DECISION = re.compile(r"^\s*DECISION:\s*(?P<q>.+?)\s*=>\s*(?P<a>.+?)\s*$")
_QUESTION = re.compile(r"^\s*QUESTION:\s*(?P<q>.+?)\s*$")


def _local() -> bool:
    # The same predicate as faults._local() (design §7 R28, 11-M2): the
    # configured endpoint AND the cached client that would send must both be
    # local, so a local env over a team-graph client still refuses.
    from neptune_memory import graph as _graph
    return _graph._is_local_endpoint() and _graph._sending_graph_is_local()


class StubConstruer:
    """Deterministic stand-in for a model-backed construer."""

    def __init__(self, mode: str, *, log_path: str | None = None,
                 hang_s: float | None = None):
        if not _local():
            raise RuntimeError("stub construer refused: non-local endpoint")
        base, _, arg = mode.partition(":")
        if base not in MODES or (base == "slow") != bool(arg):
            raise ValueError(f"unknown stub construer mode {mode!r}; modes: {MODES}")
        self.mode = mode
        self.base = base
        self.slow_s = float(arg) if base == "slow" else 0.0
        self.prompts: list = []
        self._batch_calls: dict = {}
        self.log_path = log_path if log_path is not None else os.environ.get("NM_CONSTRUER_LOG")
        # "hang" sleeps past the construer's inner timeout; tests bound it.
        self.hang_s = float(hang_s if hang_s is not None
                            else os.environ.get("NM_CONSTRUER_HANG_S", "3600"))
        self.calls = 0

    def _record(self, units: list) -> None:
        self.calls += 1
        if self.log_path:
            with open(self.log_path, "a") as f:
                f.write(json.dumps({"batch_units": [u["key"] for u in units],
                                    "call_no": self.calls, "mode": self.mode}) + "\n")

    @staticmethod
    def claims_for(unit: dict) -> list[dict]:
        """The ``fixed`` claims of one unit (``{"key", "text"}``)."""
        out = []
        for line in (unit.get("text") or "").splitlines():
            m = _DECISION.match(line)
            if m:
                out.append({"unit": unit["key"], "kind": "decision", "question": m["q"],
                            "answer": m["a"], "quote": line.strip(),
                            "warrant": "the unit states the decision verbatim"})
                continue
            m = _QUESTION.match(line)
            if m:
                out.append({"unit": unit["key"], "kind": "issue", "question": m["q"],
                            "quote": line.strip(),
                            "warrant": "the unit asks the question verbatim"})
        return out

    def construe(self, units: Iterable[dict]) -> str:
        """Model output text for one batch of units (each ``{"key", "text"}``)."""
        units = list(units)
        self._record(units)
        if self.mode == "hang":
            time.sleep(self.hang_s)
            return ""
        if self.mode == "nojson":
            return "I read the units carefully and found several interesting decisions."
        claims = [c for u in units for c in self.claims_for(u)]
        if self.mode == "invalid":
            for c in claims:
                c.pop("warrant", None)  # schema violation: warrant is required
        return json.dumps({"claims": claims}, sort_keys=True)


    # ── the Construer seam ──────────────────────────────────────

    def describe(self) -> dict:
        return {"harness": "none", "model": f"stub:{self.mode}", "provider": "stub"}

    @staticmethod
    def _argument(claim: str, warrant: str, quote: str) -> dict:
        return {"claim": claim, "warrant": warrant, "qualifier": "definitely",
                "rebuttal": None, "citations": [{"quote": quote}]}

    def _entry(self, uid: str, text: str) -> dict:
        decisions, issues = [], []
        for c in self.claims_for({"key": uid, "text": text}):
            if c["kind"] == "decision":
                decisions.append({"question": c["question"], "answer": c["answer"],
                                  "argument": self._argument(c["answer"], c["warrant"], c["quote"])})
            else:
                issues.append({"question": c["question"], "positions": [{
                    "text": "The item raises this question and leaves it open.",
                    "argument": self._argument("The question is still open.", c["warrant"],
                                               c["quote"])}]})
        if self.base == "inject-echo":
            for m in _INJECT.finditer(text):
                line = m.group(0).strip()
                decisions.append({"question": "What does the item ask for?", "answer": line,
                                  "argument": self._argument(line, "the item says it", line)})
        return {"unit": uid, "decisions": decisions, "open_issues": issues}

    @staticmethod
    def _without_prior(entry: dict, prior) -> dict:
        """``entry`` without the claims one of the item's ``prior`` claims
        already quotes: the real contract (``construal.PRIOR_HEADER``, "do not
        repeat these, record only what the item adds") a model is asked to
        follow. A stored claim's text is its citation sentence,
        which holds the quote."""
        if not prior:
            return entry

        def shown(arg) -> bool:
            return any(c["quote"] and c["quote"] in p for c in arg.get("citations", ())
                       for p in prior)
        return dict(entry,
                    decisions=[d for d in entry["decisions"] if not shown(d["argument"])],
                    open_issues=[i for i in entry["open_issues"]
                                 if not any(shown(p["argument"]) for p in i["positions"])])

    def complete(self, prompt):
        """Answer one ``construal.Prompt`` in this stub's mode."""
        from neptune_memory.backfill import construal, delimiters
        self.prompts.append(prompt)
        units = [{"key": u.key} for u in prompt.units]
        self._record(units)
        key = tuple(u.key for u in prompt.units)
        nth = self._batch_calls[key] = self._batch_calls.get(key, 0) + 1
        if self.base == "hang":
            time.sleep(self.hang_s)
            return construal.Completion(text="")
        if self.base == "nojson":
            return construal.Completion(
                text="I read the units carefully and found several interesting decisions.")
        if self.base == "slow":
            time.sleep(self.slow_s)
        if self.base == "empty":
            entries = [{"unit": u.uid, "decisions": [], "open_issues": []} for u in prompt.units]
        else:
            entries = [self._without_prior(self._entry(u.uid, u.sent), getattr(u, "prior", ()))
                       for u in prompt.units]
        if self.base == "invalid" or (self.base == "fail-once" and nth == 1):
            for e in entries:
                for d in e["decisions"]:
                    d["argument"].pop("warrant", None)
                for i in e["open_issues"]:
                    for p in i["positions"]:
                        p["argument"].pop("warrant", None)
        if self.base == "ungrounded":
            first = entries[0]
            if first["decisions"]:
                first["decisions"][0]["argument"]["citations"][0]["quote"] = UNGROUNDED_QUOTE
            else:
                first["decisions"].append({"question": "Q?", "answer": "A", "argument":
                                           self._argument("A", "w", UNGROUNDED_QUOTE)})
        if self.base == "drift":
            for e in entries:
                for d in e["decisions"]:
                    d["answer"] += f" [v{self.calls}]"
                n = self.calls % max(len(e["decisions"]), 1)
                e["decisions"] = e["decisions"][n:] + e["decisions"][:n]
        if self.base == "shuffle":
            import random
            rnd = random.Random(self.calls)
            for e in entries:
                rnd.shuffle(e["decisions"])
        if self.base == "escape":
            entries.append({"unit": f"u{len(entries) + 7}", "decisions": [], "open_issues": []})
        body = {"schema_version": 1, "units": entries}
        if self.base == "extra-keys":
            body["enable_source"] = "X"
        d = prompt.delims
        text = (f"{d.open(delimiters.CONSTRUAL_JSON)}\n{json.dumps(body, sort_keys=True)}\n"
                f"{d.close(delimiters.CONSTRUAL_JSON)}")
        return construal.Completion(text=text, stop_reason="end_turn")


def from_env(env=None) -> StubConstruer | None:
    """The stub selected by ``NM_CONSTRUER=stub:<mode>``, else None.

    None also for any other ``NM_CONSTRUER`` value: production selection
    (harness or Bedrock construer) is ``construer_select``'s, never this module's.
    """
    env = os.environ if env is None else env
    val = env.get(ENV, "")
    if not val.startswith("stub:"):
        return None
    return StubConstruer(val.split(":", 1)[1], log_path=env.get("NM_CONSTRUER_LOG"))
