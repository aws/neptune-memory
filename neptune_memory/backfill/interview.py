# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 owner interview: the closed question list and its rendering
(design R12, R34 P9, C15).

The questions live in the KiroCrew bootstrap skill's
``resources/interview.json``; this module loads them, expands the per-family
and per-source questions from the recorded ``sources`` answer, and renders
each text. ``record-answers --open`` (``answers.py``) prints what it renders;
no SOP asks anything else.

* **Per-family reader questions** are keyed ``reader_<family>``, the answer
  ``register`` reads before it registers a source of that family: one for all
  code sources and one for all GitHub pull request and issue sources. A
  family read through a connection on this computer (an MCP server) would get
  one question per family; no such family ships.
* **Per-source horizon questions** are keyed ``horizon:<adapter>-<hex10>``,
  the first ten hex digits of the sha-256 of the source key, because a source
  key (``code:github.com/example/repo``) does not fit the answer-id grammar.

@module neptune_memory.backfill.interview
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Mapping, Optional

ROOT = Path(__file__).resolve().parents[2]
RESOURCES = ROOT / "integrations" / "kirocrew" / "skills" / "neptune-memory-bootstrap" / "resources"
INTERVIEW_PATH = RESOURCES / "interview.json"
FLOORS_PATH = RESOURCES / "floors.json"

#: The closed category set (design R12): the owner-level list plus
#: reader-confirmation, the sync categories and weekly-report.
CATEGORIES = frozenset({
    "project-name", "purpose", "design-links", "people", "sources", "horizon", "priority",
    "standing-instructions", "start-consent", "sign-in", "human-only-fix",
    "reader-confirmation", "sync-schedule", "sync-consent", "sync-incomplete", "weekly-report"})

#: Owner text never names the machinery (design R12 acceptance, PC10-6).
DENY = re.compile(r"(?i)fetch[_ ]command|mcp server|\breader\b|re-?pin|\bpin\b|template|drift"
                  r"|digest|watermark|cursor|canonical[- ]id|recorded yes")

#: Families read through a connection on this computer, and how the owner
#: hears each one named. None ships: every family below reads without one.
FAMILY_LABEL: dict = {}
#: Families read without a connection: ``code`` (git) and ``github`` (pull
#: requests and issues, through this computer's gh sign-in).
NO_CONNECTION = ("code", "github")
FAMILIES = NO_CONNECTION + tuple(FAMILY_LABEL)
#: The connection each connection family is read through when the owner named
#: sources as register lines (none ships).
DEFAULT_CONNECTION: dict = {}
#: How a source named by a register line is labelled to the owner.
_LINK_LABEL = {"code": "{root}", "github": "{root}"}
#: One ``<family> github.com/<owner>/<repo>`` part of a documents answer.
_LINK = re.compile(r"\b(code|github)[ \t]+(github\.com/[A-Za-z0-9][A-Za-z0-9-]{0,38}"
                   r"/[A-Za-z0-9._-]{1,100})")

#: The weekly report's suggested time, Mondays 08:00 UTC (R12).
DEFAULT_WEEKLY = "0 8 * * 1"

#: The project's place, said in the start question. Not asked (R12: the
#: workspace defaults to standalone).
WHERE = "standalone"

#: Plain read-time words by horizon, the longest of a project's sources wins.
_ESTIMATE = (("today", "a few minutes"), ("months", "an hour or so"),
             ("beginning", "a few hours"))

_HORIZON = re.compile(r"^(?:beginning|today|months:[1-9][0-9]{0,2})$")
_LABEL_MAX = 80
SOURCES_MAX = 4000

#: The order a bootstrap set is asked in; the reader and horizon questions
#: come right after ``sources``.
_BOOTSTRAP_ORDER = ("project_name", "purpose", "design_links", "people", "sources",
                    "priority", "standing_instructions")
#: Asked only when preflight returns ``choose``; never an open answer.
ASK_ONLY_WHEN_PRINTED = ("project_name_conflict",)
SETS = ("bootstrap", "consent", "human_step", "enable_sync")


class NeedsAnswer(LookupError):
    """A question cannot be rendered until another answer is recorded."""

    def __init__(self, qid: str):
        super().__init__(qid)
        self.qid = qid


@lru_cache(maxsize=1)
def load() -> dict:
    with open(INTERVIEW_PATH, encoding="utf-8") as f:
        return json.load(f)


def entries() -> list[tuple[str, dict]]:
    """Every (set name, entry) in file order."""
    return [(name, e) for name, items in load()["sets"].items() for e in items]


def template(qid: str) -> Optional[dict]:
    """The entry a concrete question id is asked from, or None."""
    by_id = {e["id"]: e for _, e in entries()}
    if qid in by_id:
        return by_id[qid]
    if qid.startswith("reader_") and qid[len("reader_"):] in FAMILY_LABEL:
        return by_id["reader_<family>"]
    if qid.startswith("horizon:"):
        return by_id["horizon:<source>"]
    return None


def said(e: Mapping, *, github: bool = False) -> str:
    """What is said after an entry's text: its one-line reason,
    then its default and how to take it; empty for an entry with neither.

    ``github`` is true when a github source is among the sources: the entry's
    ``reason_github`` (only ``readers`` has one) is said after its reason, so
    the public-text warning ``reader_github`` gives is also given when the
    reader questions are asked together as ``readers``.
    """
    out = f" {e['reason']}" if e.get("reason") else ""
    if github and e.get("reason_github"):
        out += f" {e['reason_github']}"
    if e.get("default"):
        out += f" Default: {e['default']}. Press enter to accept."
    return out


def default_answer(qid: str) -> Optional[str]:
    """The answer recorded when the owner takes ``qid``'s default, or None."""
    e = template(qid)
    return e.get("default_answer") if e else None


def _pattern(text: str) -> re.Pattern:
    parts = re.split(r"\{[a-z_]+\}", " ".join(text.split()))
    return re.compile("^" + ".+?".join(re.escape(p) for p in parts) + "$", re.DOTALL)


def categorise(text: str) -> Optional[str]:
    """The category of the interview question ``text`` was rendered from, or
    None for a question that is not in the list (an uncategorised ask)."""
    t = " ".join(str(text).split())
    for _, e in entries():
        # As printed, or asked without the reason and default after it.
        if _pattern(e["text"] + said(e)).match(t) or _pattern(e["text"]).match(t) or \
                (e.get("reason_github") and
                 _pattern(e["text"] + said(e, github=True)).match(t)):
            return e["category"]
    return None


def source_key(src: Mapping) -> str:
    return f"{src['adapter']}:{src['root_id']}"


def horizon_id(src: Mapping) -> str:
    return f"horizon:{src['adapter']}-{hashlib.sha256(source_key(src).encode()).hexdigest()[:10]}"


def parse_sources(value: str) -> list[dict]:
    """The recorded ``sources`` answer: a one-line JSON list of
    ``{adapter, root_id, label[, connection]}``.

    @raises ValueError on anything else (the answer is re-asked)
    """
    if not isinstance(value, str) or len(value) > SOURCES_MAX:
        raise ValueError("not a sources list")
    doc = json.loads(value)
    if not isinstance(doc, list) or not doc:
        raise ValueError("not a sources list")
    out, seen = [], set()
    for item in doc:
        if not isinstance(item, dict) or \
                set(item) - {"adapter", "root_id", "label", "connection"}:
            raise ValueError("a source is {adapter, root_id, label[, connection]}")
        adapter, root, label = item.get("adapter"), item.get("root_id"), item.get("label")
        conn = item.get("connection")
        if adapter not in FAMILIES or not isinstance(root, str) or not root.strip():
            raise ValueError("unknown family or empty root")
        if not isinstance(label, str) or not label.strip() or len(label) > _LABEL_MAX \
                or "\n" in label or "{" in label or "}" in label:
            # A brace would read as a placeholder when the label is rendered.
            raise ValueError("a label is one short line")
        if adapter in NO_CONNECTION:
            if conn is not None:
                raise ValueError("a code or GitHub source names no connection")
            # The same grammar register and the fetchers accept (no copy).
            from neptune_memory.backfill.fetchers.code import github_repo
            if github_repo(root) is None:
                raise ValueError("a code or GitHub source is github.com/<owner>/<repo>")
        elif not isinstance(conn, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", conn):
            raise ValueError("a connection family names its connection")
        src = {"adapter": adapter, "root_id": root, "label": label}
        if conn is not None:
            src["connection"] = conn
        if source_key(src) in seen:
            raise ValueError("a source is listed twice")
        seen.add(source_key(src))
        out.append(src)
    for fam in FAMILY_LABEL:
        if len({s["connection"] for s in out if s["adapter"] == fam}) > 1:
            # One reader question per family names one connection.
            raise ValueError("one family is read through one connection")
    return out


def check_horizon(value: str) -> bool:
    return bool(_HORIZON.match(value))


def sources_from_links(value, has_connection) -> Optional[list[dict]]:
    """The ``sources`` answer a documents answer already gives, or None (the
    owner pasted ``code github.com/<owner>/<repo>`` lines and would otherwise
    be asked for the sources again).

    Every part of ``value`` must be a ``<family> github.com/<owner>/<repo>``
    part, separated by spaces, commas or semicolons; any other word, a family
    whose :data:`DEFAULT_CONNECTION` ``has_connection`` refuses, or a list
    :func:`parse_sources` refuses gives None, and the sources question is
    asked as before.

    @param has_connection ``(name) -> bool``: the worker can resolve ``name``
    """
    if not isinstance(value, str):
        return None
    out, at = [], 0
    for m in _LINK.finditer(value):
        if value[at:m.start()].strip(" \t;,"):
            return None
        at = m.end()
        fam, root = m.group(1), m.group(2)
        src = {"adapter": fam, "root_id": root, "label": _LINK_LABEL[fam].format(root=root)}
        if fam in DEFAULT_CONNECTION:
            if not has_connection(DEFAULT_CONNECTION[fam]):
                return None
            src["connection"] = DEFAULT_CONNECTION[fam]
        out.append(src)
    if not out or value[at:].strip(" \t;,"):
        return None
    try:
        return parse_sources(json.dumps(out))
    except ValueError:
        return None


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def bootstrap_ids(sources: Optional[list[dict]]) -> list[str]:
    """The bootstrap set's question ids for these sources, in asking order."""
    ids = list(_BOOTSTRAP_ORDER[:5])
    if sources:
        fams = [f for f in FAMILY_LABEL if any(s["adapter"] == f for s in sources)]
        ids += [f"reader_{f}" for f in fams]
        for fam in NO_CONNECTION:
            if any(s["adapter"] == fam for s in sources):
                ids.append(f"reader_{fam}")
        ids += [horizon_id(s) for s in sources]
    return ids + list(_BOOTSTRAP_ORDER[5:])


def set_ids(name: str, sources: Optional[list[dict]] = None) -> list[str]:
    """The question ids ``--open --set <name>`` checks."""
    if name == "bootstrap":
        return bootstrap_ids(sources)
    return [e["id"] for e in load()["sets"][name] if "<" not in e["id"]]


def weekly_local_time(now: Optional[datetime] = None) -> str:
    """Mondays 08:00 UTC in this computer's time zone: ``HH:MM``, or
    ``<Weekday> HH:MM`` when the local day is not Monday."""
    now = now or datetime.now(timezone.utc)
    monday = (now + timedelta(days=(7 - now.weekday()) % 7)).replace(
        hour=8, minute=0, second=0, microsecond=0)
    local = monday.astimezone()
    return local.strftime("%H:%M") if local.weekday() == 0 else local.strftime("%A %H:%M")


def _fill(text: str, values: Mapping[str, str]) -> str:
    """One pass over the template's own placeholders: an owner's words that
    hold a brace are inserted as they are, never read as a placeholder."""
    missing = set(re.findall(r"\{([a-z_]+)\}", text)) - set(values)
    if missing:
        raise KeyError(sorted(missing)[0])
    return re.sub(r"\{([a-z_]+)\}", lambda m: values[m.group(1)], text)


def render(qid: str, answers: Mapping[str, str], *, project_key: str = "",
           now: Optional[datetime] = None) -> str:
    """The question ``qid`` in the owner's words, its placeholders filled from
    the recorded ``answers`` (question id -> value).

    @raises NeedsAnswer naming the answer the text needs first
    @raises KeyError for an id that is not in the interview
    """
    e = template(qid)
    if e is None:
        raise KeyError(qid)
    if qid in ASK_ONLY_WHEN_PRINTED:
        raise KeyError(qid)
    need = set(re.findall(r"\{([a-z_]+)\}", e["text"]))
    if not need:
        return e["text"] + said(e)
    values: dict = {}
    srcs = None
    if need & {"labels", "repos", "label", "plan", "estimate"} or qid == "readers":
        if "sources" not in answers:
            raise NeedsAnswer("sources")
        srcs = parse_sources(answers["sources"])
    github = False
    if qid == "readers":
        values["plan"] = readers_plan(srcs)
        github = any(s["adapter"] == "github" for s in srcs)
    elif qid.startswith("reader_"):
        fam = qid[len("reader_"):]
        mine = [s for s in srcs if s["adapter"] == fam]
        if not mine:
            raise KeyError(qid)
        values["labels"] = _join([s["label"] for s in mine])
        values["repos"] = "repo" if len(mine) == 1 else "repos"
        if fam in FAMILY_LABEL:
            values["family_label"] = FAMILY_LABEL[fam]
            values["connection"] = mine[0]["connection"]
    elif qid.startswith("horizon:"):
        hit = [s for s in srcs if horizon_id(s) == qid]
        if not hit:
            raise KeyError(qid)
        values["label"] = hit[0]["label"]
    elif qid == "start":
        if "project_name" not in answers:
            raise NeedsAnswer("project_name")
        values["project_name"] = answers["project_name"]
        values["where"] = WHERE
        read = [s for s in srcs if answers.get(f"reader_{s['adapter']}") == "yes"]
        values["plan"] = _join([s["label"] for s in read]) if read else "nothing yet"
        horizons = [answers.get(horizon_id(s), "") for s in read]
        values["estimate"] = next((words for key, words in reversed(_ESTIMATE)
                                   if any(h.startswith(key) for h in horizons)), "a few minutes")
    elif qid == "weekly_report":
        values["weekly_local_time"] = weekly_local_time(now)
    elif qid == "old_jobs_removed":
        if not project_key:
            raise NeedsAnswer("project_key")
        values["project_key"] = project_key
    else:
        raise NeedsAnswer(sorted(need)[0])
    return _fill(e["text"], values) + said(e, github=github)


def readers_plan(srcs: list[dict]) -> str:
    """Every source and how it is read, one part per reader question, for the
    one ``readers`` line."""
    parts = []
    for fam in FAMILY_LABEL:
        mine = [s for s in srcs if s["adapter"] == fam]
        if mine:
            parts.append(f"{_join([s['label'] for s in mine])} through {FAMILY_LABEL[fam]} "
                         f"'{mine[0]['connection']}'")
    code = [s["label"] for s in srcs if s["adapter"] == "code"]
    if code:
        parts.append(f"the {_join(code)} {'repo' if len(code) == 1 else 'repos'} the standard "
                     "NeptuneMemory way")
    gh = [s["label"] for s in srcs if s["adapter"] == "github"]
    if gh:
        parts.append(f"the {_join(gh)} pull requests and issues with this computer's GitHub "
                     "sign-in")
    return "; ".join(parts)


#: ``{existing_where}`` for a project scope with no parent.
TOP_LEVEL = "this graph"


def conflict_question(project_name: str, where: Optional[str], created) -> str:
    """``project_name_conflict`` filled from one lookup hit. Preflight prints
    it on its ``choose`` verdict, so the agent never reads the lookup's hits,
    which hold scope ids."""
    return _fill(template("project_name_conflict")["text"],
                 {"project_name": project_name, "existing_where": where or TOP_LEVEL,
                  "existing_created": str(created or "")[:10] or "earlier"})
