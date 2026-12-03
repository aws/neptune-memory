# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 owner answers: ``record-answers`` (design R12, R32, C15).

Every owner answer is one DecisionRecord in the project scope whose question
starts ``[answer <question_id>] `` (the ``answer_prefix`` marker in
``nm_lines.json``) and whose Evidence is the owner's own words. Answers are:

* **read** by one exact-scope, prefix-keyed, bounded read (``STARTS WITH``,
  ``LIMIT 2``): the *current* answer is the one no later answer names as its
  precedent; two current answers are malformed and the question is re-asked.
  The read never walks down into the project's ``harvested`` child, so a
  harvested Decision can never pose as an owner answer (STM S4-H1);
* **replayed**: the same answer again writes no Decision, and re-adds the
  three scaffold nodes (Position, Argument, Evidence) that DecisionRecord does
  not scope itself, so a crash between the two steps heals on the next call;
* **superseded** only on request (``--supersede``): a new record whose
  ``precedent`` is the old one; an answer that differs without it is refused.

``consent`` reads the ``start`` answer: ``pin`` and ``step`` run only on a yes
no older than 90 days (R32).

Write verbs take their Session from the harness-written session file, never
argv or env, and refuse without one.

The interview: ``--open [--set <name>]`` prints every
question of the set that has no usable answer yet, rendered from the closed
list in ``interview.json`` (``interview.py``), and exits 3 when there is one;
it exits 5 when the owner declined (``start`` not yes, ``old_jobs_removed``
later) and 0 when every answer is in. In ``enable_sync``, ``report_channel``
is open only once ``weekly_report`` is yes or a schedule.
``--open --only <id>`` prints one
question and ``default=<recorded answer>`` and records nothing.
``--show --set enable_sync`` prints the two values the weekly job needs.

@module neptune_memory.backfill.answers
"""
from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from neptune_memory.backfill import cli
from neptune_memory.backfill import interview
from neptune_memory.backfill import nm_lines
from neptune_memory.vocab import (
    DCTERMS_CREATED, DCTERMS_DESC, DCTERMS_IS_PART_OF, IBIS_RESPONDS_TO, IBIS_SUPPORTS, MEMORY_ANSWER,
    MEMORY_DECISION, MEMORY_GROUNDS, MEMORY_PRECEDED_BY, MEMORY_QUESTION, MEMORY_RATIONALE_IN,
)

#: The question id grammar of the ``answer_prefix`` marker.
QUESTION_ID = re.compile(r"^[a-z][a-z0-9_:-]{0,63}$")

#: The owner's go-ahead lapses after this many days (R32).
CONSENT_TTL_DAYS = 90

_YES_NO = re.compile(r"^(?:yes|no)$")
_CHANNEL = re.compile(r"^(?:[CGD][A-Z0-9]{6,20}|none)$")

#: Value rules for the answers v2 code reads (R12). Any other question id takes
#: one plain line of at most 200 characters (``_MAX`` raises a few).
_RULES = {
    # "not now" is the interview's decline; "no" stays accepted.
    "start": re.compile(r"^(?:yes|no|not now)$"),
    "report_channel": _CHANNEL,
    # done | none | later (interview.json); the older yes and no still read.
    "old_jobs_removed": re.compile(r"^(?:done|none|later|yes|no)$"),
    # yes, no, or a five-field cron expression (R12 weekly_report wording);
    # crontab(5) allows names in the month and day-of-week fields.
    "weekly_report": re.compile(
        r"^(?:yes|no|(?:[0-9*/,-]+ +){3}[0-9*/,A-Za-z-]+ +[0-9*/,A-Za-z-]+)$"),
    # interview.json answer_shape (the answer picks the scope).
    "project_name_conflict": re.compile(r"^(?:use existing|another name: \S.*)$"),
    # One yes or no for every open reader question.
    "readers": _YES_NO,
}
#: The owner took the question's default: ``interview.default_answer``.
DEFAULT_WORD = "default"
#: The answers recorded with no ``--scope``: each picks the scope and writes it to this computer's selection file (``selection``).
CONFLICT_QID = "project_name_conflict"
NAME_QID = "project_name"
SCOPELESS = (CONFLICT_QID, NAME_QID)
#: Owner words that run long: a project's purpose, its documents, its notes,
#: and the sources list (one line of JSON).
_MAX = {"purpose": 2000, "design_links": 2000, "standing_instructions": 2000,
        "sources": 4000}

#: Owner lines (each passes owner_text_ok; asserted by test_bf2_interview).
CONSENT_LINES = {
    "no-consent": ("The owner has not said yes to starting this backfill yet. Ask the owner "
                   "in the project chat, then run this again."),
    "consent-expired": ("The owner's go-ahead for this backfill has expired; start it again "
                        "from the project."),
}
NO_SESSION = ("This command has to be run from the assistant's session, so the change can "
              "be recorded. Nothing was changed.")
RECORDED = "The answer is recorded."
UNCHANGED = "That answer was already recorded; nothing changed."
CONFLICT = ("A different answer to this question is already recorded. Ask the owner again "
            "and record the new answer as a replacement.")
MALFORMED = ("The recorded answer to this question cannot be used. Ask the owner again and "
             "record the answer as a replacement.")
BAD_INPUT = "That answer could not be read. Check the answer file, then retry."
#: The owner's words are under the 10 characters a DecisionRecord keeps (a
#: one-word "Yes."); BAD_INPUT sent the agent into the source (E-A3).
SHORT_WORDS = ("The owner's words in that answer file are too short to record. Write the "
               "question with the owner's reply as the owner's words, then retry.")
MIN_WORDS = 10
REASK = ("That is not an answer this question takes. Ask the owner again in the words "
         "the question was printed in, then record the new answer.")
DECLINED = {"start": "The owner did not agree to start the backfill now, so nothing was started.",
            "old_jobs_removed": ("The owner has not removed the old jobs yet, so the weekly "
                                 "report was not set up.")}
NOT_YET = "This question cannot be shown until an earlier answer is recorded."
NOT_SAVED = ("The answer could not be saved. Try again; if it keeps failing, ask the person "
             "who set this up.")
#: A sources answer naming a connection the worker
#: cannot find is asked again before any source is set up.
NO_CONNECTION = ("This computer has no connection named {name}, so the sources were not "
                 "recorded. It has: {names}. Ask the owner which one to read through, then "
                 "record the answer again.")
#: At most this many names in :data:`NO_CONNECTION`.
_NAMES_SHOWN = 12

READ = (
    f"MATCH (d:`{MEMORY_DECISION}`)-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) "
    f"WHERE d.`{MEMORY_QUESTION}` STARTS WITH $prefix "
    f"AND NOT ()-[:`{MEMORY_PRECEDED_BY}`]->(d) "
    f"RETURN d.id AS id, d.`{MEMORY_ANSWER}` AS answer, toString(d.`{DCTERMS_CREATED}`) AS created "
    f"ORDER BY created DESC LIMIT 2")

SCAFFOLD = (
    f"MATCH (d {{id: $did}})-[:`{MEMORY_RATIONALE_IN}`]->(i)"
    f"<-[:`{IBIS_RESPONDS_TO}`]-(p)<-[:`{IBIS_SUPPORTS}`]-(a)<-[:`{MEMORY_GROUNDS}`]-(e) "
    f"RETURN i.id AS issue, p.id AS position, a.id AS argument, e.id AS evidence, "
    f"e.`{DCTERMS_DESC}` AS words LIMIT 1")


class BadAnswer(ValueError):
    """A question id, value or statement that may not be recorded."""


class ShortWords(BadAnswer):
    """The owner's words are shorter than :data:`MIN_WORDS`."""


class AnswerConflict(RuntimeError):
    """A different current answer exists and no supersede was asked for."""


class Malformed(RuntimeError):
    """Two current answers to one question: re-ask."""


@dataclass(frozen=True)
class Answer:
    id: str
    value: str
    created: str


@dataclass(frozen=True)
class Result:
    written: int
    decision: Optional[str]


class ServerTools:
    """The typed tools, in-process (each lands in its own audit trail)."""

    @staticmethod
    def read(cypher, params):
        from neptune_memory.backfill.write_shapes import graph_read
        return graph_read(cypher, params)

    @staticmethod
    def decision_record(**kw):
        from neptune_memory import server
        return json.loads(server.DecisionRecord(**kw))

    @staticmethod
    def scope_add_member(scope, entity):
        from neptune_memory import server
        return json.loads(server.ScopeAddMember(scope, entity))


def prefix(qid: str) -> str:
    return f"[answer {qid}] "


def check_id(qid) -> str:
    if not isinstance(qid, str) or not QUESTION_ID.match(qid) \
            or not nm_lines.match_marker("answer_prefix", prefix(qid)):
        raise BadAnswer("not a question id")
    return qid


def check_value(qid: str, value) -> str:
    limit = _MAX.get(qid, 200)
    if not isinstance(value, str) or "\n" in value or not value.strip() or len(value) > limit:
        raise BadAnswer(f"an answer is one line of at most {limit} characters")
    rule = _RULES.get(qid) or (_YES_NO if qid.startswith("reader_") else None)
    if rule is not None and not rule.match(value):
        raise BadAnswer(f"not a valid answer to {qid}")
    if qid.startswith("horizon:") and not interview.check_horizon(value):
        raise BadAnswer(f"not a valid answer to {qid}")
    if qid == "sources":
        try:
            interview.parse_sources(value)
        except ValueError as exc:
            raise BadAnswer(f"not a valid answer to sources: {exc}") from None
    return value


def current(scope_iri: str, qid: str, *, read_fn: Callable = None) -> Optional[Answer]:
    """The current answer to ``qid`` in the project scope, or None.

    @raises Malformed when two answers are both current
    """
    check_id(qid)
    rows = (read_fn or ServerTools.read)(READ, {"sid": scope_iri, "prefix": prefix(qid)}) or []
    if len(rows) > 1:
        raise Malformed(f"two current answers to {qid}")
    if not rows:
        return None
    r = rows[0]
    return Answer(str(r.get("id")), str(r.get("answer") or ""), str(r.get("created") or ""))


def _scope_scaffold(scope_iri: str, ids, tools) -> None:
    for entity in ids:
        if entity:
            reply = tools.scope_add_member(scope_iri, entity)
            if isinstance(reply, dict) and reply.get("error"):
                raise RuntimeError(str(reply["error"]))


def record(scope_iri: str, qid: str, value: str, human_statement: str, *,
           question_text: str = "", supersede: bool = False, tools=None) -> Result:
    """Record one owner answer (replay-safe). See the module docstring."""
    tools = tools or ServerTools()
    check_id(qid)
    check_value(qid, value)
    if not isinstance(human_statement, str) or len(human_statement.strip()) < MIN_WORDS:
        raise ShortWords(f"the owner's words are needed (at least {MIN_WORDS} characters)")
    old = current(scope_iri, qid, read_fn=tools.read)
    if old is not None and not supersede:
        if old.value != value:
            raise AnswerConflict(f"{qid} already answered differently")
        rows = tools.read(SCAFFOLD, {"did": old.id}) or []
        if rows:
            r = rows[0]
            _scope_scaffold(scope_iri, (r.get("position"), r.get("argument"),
                                        r.get("evidence")), tools)
        return Result(0, old.id)
    text = " ".join((question_text or f"Owner answer: {qid}").split())[:300]
    kw = {"question": prefix(qid) + text, "answer": value,
          "human_statement": human_statement, "scope_id": scope_iri}
    if old is not None:
        kw["precedent"] = old.id
    reply = tools.decision_record(**kw)
    if not isinstance(reply, dict) or reply.get("error") or not reply.get("id"):
        raise RuntimeError(str(reply.get("message") or reply.get("error")
                               if isinstance(reply, dict) else reply))
    _scope_scaffold(scope_iri, (reply.get("scaffold_position"), reply.get("scaffold_argument"),
                                reply.get("scaffold_evidence")), tools)
    return Result(1, str(reply["id"]))


def statement(scope_iri: str, qid: str, *, read_fn: Callable = None) -> Optional[str]:
    """The owner's own words behind the current answer to ``qid`` (its Evidence)."""
    read_fn = read_fn or ServerTools.read
    ans = current(scope_iri, qid, read_fn=read_fn)
    if ans is None:
        return None
    rows = read_fn(SCAFFOLD, {"did": ans.id}) or []
    words = rows[0].get("words") if rows else None
    return words if isinstance(words, str) and words.strip() else None


def _parse_time(text: str) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def consent(scope_iri: str, *, now: Optional[str] = None,
            read_fn: Callable = None) -> tuple[bool, Optional[str]]:
    """(True, None) on a current yes to ``start`` younger than the TTL, else
    (False, cause) with cause ``no-consent`` or ``consent-expired``."""
    ans = current(scope_iri, "start", read_fn=read_fn)
    if ans is None or ans.value != "yes":
        return False, "no-consent"
    at = _parse_time(ans.created)
    t_now = _parse_time(now) if now else datetime.now(timezone.utc)
    if at is None or t_now is None or t_now - at > timedelta(days=CONSENT_TTL_DAYS):
        return False, "consent-expired"
    return True, None


def session_id() -> Optional[str]:
    """The caller's Session, from the harness-written session file only."""
    from neptune_memory.graph import _get_session_id
    return _get_session_id()


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise cli._Usage(message)


def add_options(p) -> None:
    """The verb's own options (its parser and ``record-answers --help``)."""
    p.add_argument("--question")
    p.add_argument("--answer-file")
    p.add_argument("--supersede", action="store_true")
    p.add_argument("--show", action="store_true")
    p.add_argument("--open", action="store_true")
    p.add_argument("--set", dest="set_name", choices=("bootstrap", "consent", "enable_sync"))
    p.add_argument("--only")
    # Renders old_jobs_removed (nm-<project_key>-daily-sync); the SOP's parameter.
    p.add_argument("--project-key", default="")


#: What ``--show --set enable_sync`` prints, from which answer.
SHOW_SETS = {"enable_sync": (("weekly_schedule", "weekly_report"),
                             ("report_channel", "report_channel"))}


def _show_value(name: str, value: str) -> str:
    if name == "weekly_schedule":
        return {"yes": interview.DEFAULT_WEEKLY, "no": "none"}.get(value, value)
    return value


def _usable(scope_iri: str, qid: str, read_fn) -> tuple[Optional[Answer], bool]:
    """(current answer, usable): a stored value another writer planted, or two
    current answers, is not usable and the question is asked again."""
    try:
        ans = current(scope_iri, qid, read_fn=read_fn)
        if ans is not None:
            check_value(qid, ans.value)
    except (Malformed, BadAnswer):
        return None, False
    return ans, ans is not None


def _open(ctx, a, read_fn) -> int:
    """``--open``: see the module docstring. Prints ``<id>: <question>`` per
    open question (the SOP asks in those words), or the decline line and
    ``declined=<id> decision=<iri>``."""
    out = ctx.out
    got: dict = {}
    usable: dict = {}
    printed: list = []

    def fetch(qid):
        if qid not in usable:
            ans, ok = _usable(ctx.scope_iri, qid, read_fn)
            usable[qid] = (ans, ok)
            if ok:
                got[qid] = ans.value
        return usable[qid]

    def sources():
        fetch("sources")
        try:
            return interview.parse_sources(got["sources"]) if "sources" in got else None
        except ValueError:
            return None

    def say(qid, depth=0, redirect=True) -> bool:
        """Print one question; under ``--open`` one that needs an earlier
        answer prints that earlier question instead (e.g. ``start`` before
        ``project_name``); under ``--only`` it says it cannot be shown yet."""
        try:
            text = interview.render(qid, got, project_key=a.project_key)
        except interview.NeedsAnswer as need:
            if need.qid == "project_key":
                raise cli._Usage("old_jobs_removed needs --project-key") from None
            if redirect and depth < 2 and interview.template(need.qid) is not None \
                    and need.qid not in printed:
                return say(need.qid, depth + 1)
            cli._say(out, NOT_YET)
            return False
        if qid not in printed:
            printed.append(qid)
            print(f"{qid}: {text}", file=out)
        return True

    if a.only:
        if interview.template(a.only) is None or a.only in interview.ASK_ONLY_WHEN_PRINTED:
            raise cli._Usage("not an interview question")
        for qid in interview.bootstrap_ids(sources()):
            fetch(qid)
        ans, _ok = fetch(a.only)
        try:
            interview.render(a.only, got, project_key=a.project_key)
        except KeyError:
            raise cli._Usage("not an interview question") from None
        except interview.NeedsAnswer as need:
            if need.qid == "project_key":
                raise cli._Usage("old_jobs_removed needs --project-key") from None
        if not say(a.only, redirect=False):
            return cli.NEEDS_PERSON
        print(f"default={got.get(a.only, '')}", file=out)
        return cli.OK

    names = [a.set_name] if a.set_name else ["bootstrap", "consent"]
    for name in names:
        ids = interview.set_ids(name, sources() if name in ("bootstrap", "consent") else None)
        if name == "consent":
            for qid in interview.bootstrap_ids(sources()):
                fetch(qid)
        missing = [q for q in ids if not fetch(q)[1]]
        if name == "enable_sync" and "report_channel" in missing:
            # The channel matters only for a weekly report the
            # owner wants (yes, or a schedule of their own); unanswered or
            # "no", it is not asked.
            weekly, ok = fetch("weekly_report")
            if not ok or weekly.value == "no":
                missing.remove("report_channel")
        if name == "consent" and missing == ["start"]:
            # The start question names the plan: every bootstrap answer first.
            missing = [q for q in interview.bootstrap_ids(sources()) if not fetch(q)[1]] \
                or missing
        for qid in ids:
            ans = fetch(qid)[0]
            declined = (qid == "start" and ans is not None and qid not in missing
                        and ans.value != "yes") or \
                       (qid == "old_jobs_removed" and ans is not None and ans.value == "later")
            if declined:
                cli._say(out, DECLINED[qid])
                print(f"declined={qid} decision={ans.id}", file=out)
                return cli.DECLINED
        if "start" in ids and fetch("start")[1] and "start" not in missing:
            ok, _cause = consent(ctx.scope_iri, read_fn=read_fn)
            if not ok:
                missing.append("start")  # expired: asked again
        if missing:
            open_readers = [q for q in missing if q.startswith("reader_")]
            if name == "bootstrap" and len(open_readers) > 1:
                # One line names every source and connection.
                at = missing.index(open_readers[0])
                missing = [q for q in missing if q not in open_readers]
                missing.insert(at, "readers")
            for qid in missing:
                say(qid)
            return cli.NEEDS_PERSON
    return cli.OK


def _show_set(ctx, name: str, read_fn) -> int:
    out = ctx.out
    lines, bad = [], []
    for key, qid in SHOW_SETS[name]:
        ans, ok = _usable(ctx.scope_iri, qid, read_fn)
        if not ok:
            bad.append(qid)
        else:
            lines.append(f"{key}={_show_value(key, ans.value)}")
    if bad:
        cli._say(out, MALFORMED)
        for qid in bad:
            print(f"open={qid}", file=out)
        return cli.NEEDS_PERSON
    for line in lines:
        # Validated values, printed as data for the SOP (not owner text).
        print(line, file=out)
    return cli.OK


def _args(extra):
    p = _Parser(prog=f"{cli.PROG} record-answers", add_help=False)
    add_options(p)
    return p.parse_args(extra)


def _scopeless(extra) -> bool:
    """True for the calls ``cli.main`` runs with neither ``--scope`` nor
    ``--project``: ``--question project_name_conflict|project_name
    --answer-file <path>``."""
    try:
        a = _args(extra)
    except cli._Usage:
        return False
    return (a.question in SCOPELESS and bool(a.answer_file) and not
            (a.open or a.show or a.supersede or a.set_name or a.only or a.project_key))


def _read_file(path: str, keys=("answer",)) -> Optional[dict]:
    """The answer file, or None when it is not a JSON object with string ``keys``."""
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return None
    # A file without an answer string is a file problem, not an answer to ask
    # again.
    ok = isinstance(doc, dict) and all(isinstance(doc.get(k), str) for k in keys)
    return doc if ok else None


def _record_doc(out, scope_iri: str, qid: str, doc: dict, *, supersede: bool,
                tools) -> tuple[Optional[int], Optional[Result]]:
    """Record ``doc``'s answer: ``(None, result)``, or ``(exit, None)`` after its line."""
    doc = with_default(qid, doc)
    try:
        check_value(qid, doc.get("answer"))
    except BadAnswer:
        # An answer outside the question's rule is asked again (R12, C15).
        cli._say(out, REASK)
        return cli.NEEDS_PERSON, None
    try:
        return None, record(scope_iri, qid, doc.get("answer"), doc.get("human_statement"),
                            question_text=str(doc.get("question") or ""), supersede=supersede,
                            tools=tools)
    except ShortWords:
        line, code = SHORT_WORDS, cli.ERROR
    except BadAnswer:
        line, code = BAD_INPUT, cli.ERROR
    except AnswerConflict:
        line, code = CONFLICT, cli.NEEDS_PERSON
    except Malformed:
        line, code = MALFORMED, cli.NEEDS_PERSON
    except (RuntimeError, ValueError):
        # A graph write the tools refused, or a reply that could not be read.
        line, code = NOT_SAVED, cli.ERROR
    cli._say(out, line)
    return code, None


def with_default(qid: str, doc: dict) -> dict:
    """``doc`` with ``answer`` the question's default answer when the owner's
    answer is the word ``default`` and the question has one."""
    value = doc.get("answer")
    if isinstance(value, str) and value.strip().lower() == DEFAULT_WORD:
        default = interview.default_answer(qid)
        if default is not None:
            return dict(doc, answer=default)
    return doc


def _readers(out, scope_iri: str, doc: dict, *, supersede: bool, tools) -> Optional[int]:
    """``--question readers``: the same answer to every reader question the
    recorded sources open. None after all are recorded, else the
    exit code after its line."""
    doc = with_default("readers", doc)
    try:
        check_value("readers", doc.get("answer"))
    except BadAnswer:
        cli._say(out, REASK)
        return cli.NEEDS_PERSON
    ans, ok = _usable(scope_iri, "sources", tools.read)
    if not ok:
        cli._say(out, NOT_YET)
        return cli.NEEDS_PERSON
    srcs = interview.parse_sources(ans.value)
    text = interview.render("readers", {"sources": ans.value})
    for rid in [q for q in interview.bootstrap_ids(srcs) if q.startswith("reader_")]:
        code, _res = _record_doc(out, scope_iri, rid, dict(doc, question=text),
                                 supersede=supersede, tools=tools)
        if code is not None:
            return code
    return None


def _sources_from_links(scope_iri: str, doc: dict, environ, tools) -> None:
    """After a ``design_links`` answer: when it already names the sources
    (``interview.sources_from_links``) and no sources answer is recorded,
    record that answer too, in the owner's same words. Anything
    else records nothing, and ``sources`` is asked."""
    from neptune_memory.backfill import mcp_client
    cfg = (environ.get("NM_MCP_CONFIG") or None) if environ is not None else None

    def has(name):
        try:
            mcp_client.host_entry(name, cfg)
        except mcp_client.ReaderIdentityMismatch:
            return False
        return True
    srcs = interview.sources_from_links(doc.get("answer"), has)
    if srcs is None or current(scope_iri, "sources", read_fn=tools.read) is not None:
        return
    record(scope_iri, "sources", json.dumps(srcs), doc.get("human_statement"),
           question_text="The sources named in the documents answer", tools=tools)


def _choose(ctx, a, tools, session, pick) -> int:
    """``record-answers --question project_name_conflict|project_name
    --answer-file <path>``, no ``--scope``. The answer file
    also carries the preflight request's ``project_key`` (and, for the
    conflict, its ``project_name``).

    The conflict answer: "use existing" reads the lookup again
    (``preflight_v2.adopt``) and records the answer in the one usable scope;
    "another name: ..." records nothing and prints nothing (exit 3), and so
    does a lookup with no single usable scope (its line printed). The name
    answer, after a ``new`` or ``resume`` verdict: the answer is the project's
    name; ``preflight_v2.name_scope`` makes the project scope or finds the
    resumed one, and any other verdict prints its line (exit 3).

    Either way the chosen scope goes to this computer's selection file, for
    the later ``--project`` commands, and nothing is printed (exit 0), so the
    agent has no scope id to repeat to the owner."""
    from neptune_memory.backfill import selection
    out, qid = ctx.out, a.question
    if not (session or session_id)():
        cli._say(out, NO_SESSION)
        return cli.ERROR
    keys = ("answer", "project_key") + (("project_name",) if qid == CONFLICT_QID else ())
    doc = _read_file(a.answer_file, keys)
    if doc is None:
        cli._say(out, BAD_INPUT)
        return cli.ERROR
    try:
        check_value(qid, doc["answer"])
    except BadAnswer:
        cli._say(out, REASK)
        return cli.NEEDS_PERSON
    if qid == CONFLICT_QID and doc["answer"] != "use existing":
        return cli.NEEDS_PERSON
    if not isinstance(doc.get("human_statement"), str) \
            or len(doc["human_statement"].strip()) < MIN_WORDS:
        cli._say(out, SHORT_WORDS)
        return cli.ERROR
    from neptune_memory.backfill import preflight_v2
    if pick is None:
        pick = preflight_v2.adopt if qid == CONFLICT_QID else preflight_v2.name_scope
    try:
        scope_iri, line = pick(doc["project_key"], doc.get("project_name", doc["answer"]))
    except preflight_v2.NestedRefused as exc:
        # Exit 2, so the bootstrap stops with the line
        # instead of sending the owner's same name back to preflight.
        cli._say(out, exc.line)
        return cli.REFUSED
    except ValueError:
        cli._say(out, BAD_INPUT)
        return cli.ERROR
    except RuntimeError:
        # ScopeCreate refused or returned no id.
        cli._say(out, NOT_SAVED)
        return cli.ERROR
    if scope_iri is None:
        cli._say(out, line)
        return cli.NEEDS_PERSON
    try:
        # First, so a recorded answer never lacks the selection the later
        # --project commands read; a retry rewrites it.
        selection.write(doc["project_key"], scope_iri, environ=ctx.environ)
    except (OSError, ValueError):
        cli._say(out, NOT_SAVED)
        return cli.ERROR
    code, _res = _record_doc(out, scope_iri, qid, doc, supersede=False, tools=tools)
    if code is not None:
        return code
    return cli.OK


def _missing_connection(value, environ) -> Optional[str]:
    """The :data:`NO_CONNECTION` line for the first connection of a ``sources``
    answer that ``register`` and the worker cannot resolve, else None (also
    for an answer that does not parse: ``_record_doc`` re-asks that one).

    The lookup is ``mcp_client.host_entry``, the one register and every
    fetcher use, under ``NM_MCP_CONFIG`` when set."""
    from neptune_memory.backfill import mcp_client
    try:
        srcs = interview.parse_sources(value)
    except (TypeError, ValueError):
        return None
    cfg = (environ.get("NM_MCP_CONFIG") or None) if environ is not None else None
    for src in srcs:
        conn = src.get("connection")
        if conn is None:
            continue
        try:
            mcp_client.host_entry(conn, cfg)
        except mcp_client.ReaderIdentityMismatch:
            seen = mcp_client.visible_connections(cfg)
            names = ", ".join(seen[:_NAMES_SHOWN]) or "none"
            if len(seen) > _NAMES_SHOWN:
                names += f" and {len(seen) - _NAMES_SHOWN} more"
            return NO_CONNECTION.format(name=f"'{conn}'", names=names)
    return None


def handler(ctx: cli.Context, *, tools=None, session: Callable = None,
            adopt: Callable = None) -> int:
    """``record-answers --scope S --question <id> --answer-file <path> [--supersede]``
    or ``record-answers --scope S --show --question <id>``; with no scope
    (``ctx.scope_iri`` None) only :func:`_choose`. ``adopt``: the scope pick
    (default ``preflight_v2.adopt`` for the conflict answer and
    ``preflight_v2.name_scope`` for the name answer)."""
    out = ctx.out
    tools = tools or ServerTools()
    if ctx.scope_iri is None:
        if not _scopeless(ctx.extra):
            cli._say(out, cli.USAGE)
            return cli.ERROR
        return _choose(ctx, _args(ctx.extra), tools, session, adopt)
    try:
        a = _args(ctx.extra)
        if a.open:
            if a.question or a.show or a.answer_file or a.supersede or (a.only and a.set_name):
                raise cli._Usage("--open takes --set or --only")
            from neptune_memory.backfill.pin import PROJECT_KEY
            if a.project_key and not PROJECT_KEY.match(a.project_key):
                raise cli._Usage("not a project key")
            if a.only:
                check_id(a.only)
            return _open(ctx, a, tools.read)
        if a.show and a.set_name:
            if a.question or a.set_name not in SHOW_SETS:
                raise cli._Usage("--show --set enable_sync")
            return _show_set(ctx, a.set_name, tools.read)
        if a.set_name or a.only or a.project_key:
            raise cli._Usage("--set, --only and --project-key go with --open")
        if not a.question:
            raise cli._Usage("--question is required")
        check_id(a.question)
    except (cli._Usage, BadAnswer):
        cli._say(out, cli.USAGE)
        return cli.ERROR
    if a.show:
        try:
            ans = current(ctx.scope_iri, a.question, read_fn=tools.read)
            if ans is not None:
                check_value(a.question, ans.value)
        except (Malformed, BadAnswer):
            cli._say(out, MALFORMED)
            return cli.NEEDS_PERSON
        if ans is not None:
            # A validated value, printed as data for the SOP (not owner text).
            print(f"{a.question}={ans.value}", file=out)
        return cli.OK
    if not a.answer_file:
        cli._say(out, cli.USAGE)
        return cli.ERROR
    if not (session or session_id)():
        cli._say(out, NO_SESSION)
        return cli.ERROR
    doc = _read_file(a.answer_file)
    if doc is None:
        cli._say(out, BAD_INPUT)
        return cli.ERROR
    if a.question == "sources":
        missing = _missing_connection(doc.get("answer"), ctx.environ)
        if missing is not None:
            cli._say(out, missing)
            return cli.NEEDS_PERSON
    if a.question == "readers":
        code = _readers(out, ctx.scope_iri, doc, supersede=a.supersede, tools=tools)
        if code is not None:
            return code
        cli._say(out, RECORDED)
        return cli.OK
    code, res = _record_doc(out, ctx.scope_iri, a.question, doc, supersede=a.supersede,
                            tools=tools)
    if code is not None:
        return code
    if a.question == "design_links":
        try:
            _sources_from_links(ctx.scope_iri, with_default(a.question, doc), ctx.environ,
                                tools)
        except (BadAnswer, AnswerConflict, Malformed, RuntimeError, ValueError):
            # The documents answer is recorded; sources is asked as before.
            pass
    cli._say(out, RECORDED if res.written else UNCHANGED)
    return cli.OK


handler.scopeless = _scopeless
