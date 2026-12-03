# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""report-emit — the project report, built from the graph for a window.

Read-only by construction: a report run must never advance a watermark or
write an archive, because then a failed post would look like ingested progress.
It returns three things — ``markdown`` for a doc, Slack Block Kit ``blocks`` for
a channel, and the ``deliverables`` a run receipt can assert, so a receipt can
be checked against what the report actually contained rather than against "the
agent's turn finished".

@module neptune_memory.bootstrap_engine.report
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone

from neptune_memory.backfill.owner_text import (
    PRIVATE_SLACK, UNNAMED, mask, owner_text_ok, plain_problems, source_name,
)
from neptune_memory.bootstrap_engine import (
    MAX_SCOPE_DEPTH, WINDOW_DAYS_DEFAULT, WINDOW_DAYS_MAX, BootstrapError,
    bounded_int, graph_id, query, require_scope_id, resolve_id, short_id,
)
from neptune_memory.bootstrap_engine.sources import classify_rows, read_registry_rows
from neptune_memory.vocab import (
    DCTERMS_CREATED, DCTERMS_DESC, DCTERMS_IS_PART_OF, DCTERMS_SOURCE,
    DCTERMS_TITLE, MEMORY_ANSWER, MEMORY_CONSTRAINT, MEMORY_DECISION,
    MEMORY_QUESTION, MEMORY_RESOURCE, RDFS_LABEL, SKOS_NARROWER,
)

_ROW_LIMIT = 50
_TEXT_MAX = 240

#: Every string this module renders came out of Slack, a CR or a wiki. It is
#: data, so the characters that would let it break out of the markdown or Block
#: Kit context it is rendered into are dropped rather than escaped.
_STRIP_RE = re.compile(r"[`\x00-\x1f\x7f]|\$[{(]")


def _trim(value, limit: int = _TEXT_MAX) -> str:
    text = " ".join(_STRIP_RE.sub(" ", str(value or "")).split())
    return text[:limit - 3] + "..." if len(text) > limit else text


def _shown(value, limit: int = _TEXT_MAX) -> str:
    """Quoted graph text as this report shows it: trimmed, then masked
    (``owner_text.mask``: no internal id and no Slack key or channel id,
 ruling (c) and add-on 5). Masked before the trim: a cut
    through a whole id would leave a fragment the mask no longer matches,
    while a cut through the placeholder shows nothing. Not for links
    (``uri``)."""
    # Masked again after the cut: a token the mask did not match (a
    # 10-hex D-...) can become id-shaped once cut; neither placeholder can.
    return mask(_trim(mask(value), limit))


def _count(rows: list) -> str:
    """Row counts are LIMIT-capped, so say so instead of reporting the cap."""
    return f"{_ROW_LIMIT}+" if len(rows) > _ROW_LIMIT else str(len(rows))


def _in_window(label_iri: str, scope_iri: str, since: str, props: dict) -> list[dict]:
    """Nodes of one type in the scope subtree, created inside the window."""
    projection = ", ".join(f"n.`{iri}` AS {alias}" for alias, iri in props.items())
    return query(
        f"MATCH (root {{id: $sid}})-[:`{SKOS_NARROWER}`*0..{MAX_SCOPE_DEPTH}]->(s) "
        f"MATCH (n:`{label_iri}`)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
        f"WHERE n.`{DCTERMS_CREATED}` >= datetime($since) "
        f"RETURN DISTINCT n.id AS id, {projection} "
        f"ORDER BY id LIMIT {_ROW_LIMIT + 1}",
        {"sid": scope_iri, "since": since})


#: The heading's name when the scope has no label: the report's text never
#: shows the scope id (ruling (c)).
_NO_LABEL = "This project"
#: Broken sources named one by one, then a count (the Slack block's cap).
_BROKEN_SHOWN = 10


def _scope_label(scope_iri: str) -> str:
    rows = query("MATCH (s {id: $sid}) RETURN s.`" + RDFS_LABEL + "` AS label",
                 {"sid": scope_iri})
    return (rows[0].get("label") if rows else None) or _NO_LABEL


def _name(row: dict) -> str:
    """A source's name in this report, which leaves the host: its key, or
    the neutral label for a Slack channel or DM not recorded as public."""
    name = _trim(source_name(row.get("source_key"), row.get("adapter"), row.get("root_id"),
                             row.get("description")), 120)
    # Checked again after the trim: a cut key could end in a partial id.
    return name if owner_text_ok(name) else UNNAMED


#: A Slack link: a permalink host or a conversation path.
_SLACK_URI = re.compile(r"(?i:\bslack\.com/)|/archives/[CDG][A-Z0-9]{6,20}\b")


def _slack_source(resource: dict):
    """The ``slack:`` source key of a backfill v2 unit (its ``nm-unit``
    line), or None."""
    from neptune_memory.backfill import nm_lines
    line = nm_lines.parse(resource.get("desc"))
    key = line.fields.get("source_key") if isinstance(line, nm_lines.Line) \
        and line.kind == "nm-unit" else None
    return key if str(key or "").lower().startswith("slack:") else None


def _slack_item(resource: dict, public: set) -> bool:
    """True when an ingested item came from Slack and its source is not a
    recorded public channel (add-on 5): shown
    as the neutral label, with no title and no link. Slack is read from the
    item's ``nm-unit`` line (a backfill v2 unit) or its link (any other);
    an item with no v2 source key has no recorded privacy (ruling (a))."""
    key = _slack_source(resource)
    slack = bool(key) or bool(_SLACK_URI.search(str(resource.get("uri") or "")))
    return slack and not (key and key in public)


#: ``nm-`` line kinds of the backfill's bookkeeping Resources.
_BOOKKEEPING = ("nm-pass", "nm-construal", "nm-status", "nm-manifest", "nm-mig")


#: The title ``records.pass_doc`` gives a pass copy. Read from the title as
#: well as the ``nm-`` line: a summary edit (``ResourceUpdate(summary=...)``)
#: replaces the description, line included, but not the title.
_PASS_TITLE = re.compile(r"\(copy of \d{4}-\d{2}-\d{2}\)\s*$")


def _bookkeeping(resource: dict) -> bool:
    """A backfill record, not an ingested item: its last ``nm-`` line is a
    bookkeeping kind, its title is a pass copy's, or it has no title to show
    (an untitled bookmark is left out too)."""
    from neptune_memory.backfill import nm_lines
    last = nm_lines.last_line(resource.get("desc")) or ""
    title = str(resource.get("title") or resource.get("label") or "")
    return last.split(" ", 1)[0] in _BOOKKEEPING or bool(_PASS_TITLE.search(title)) \
        or not title.strip()


def _link(uri, public_slack: bool = False) -> str:
    """`` (<uri>)`` for a link an owner can open that shows no id, else
    nothing: a link is never masked (that would break it), so one that holds
    an id or a Slack id is left out (ruling (c), add-on 5). The channel id
    in a recorded public channel's permalink is allowed (``public_slack``)."""
    link = _trim(uri, 512)
    if not link or not re.match(r"(?i)https?://", link) or not owner_text_ok(link) \
            or (mask(link) != link and not public_slack):
        return ""
    return f" ({link})"


def _broken(rows: list[dict], malformed: list[dict]) -> list[str]:
    """``<name> — <plain reason>`` per malformed registration, named from its
    own row (the verdict carries only the node id, ruling (c))."""
    by_id = {short_id(r.get("id")): r for r in rows}
    return [f"{_name(by_id.get(m['id']) or {})} — {plain_problems(m['problems'])}"
            for m in malformed]


def _bullets(items: list[str]) -> dict:
    """A rich_text_list block element. Literal "• " renders as a stray glyph."""
    return {"type": "rich_text_list", "style": "bullet",
            "elements": [{"type": "rich_text_section",
                          "elements": [{"type": "text", "text": item}]}
                         for item in items]}


def _heading(text: str) -> dict:
    return {"type": "rich_text_section",
            "elements": [{"type": "text", "text": text, "style": {"bold": True}},
                         {"type": "text", "text": "\n"}]}


def run(payload: dict) -> dict:
    """Build the report. Reads only — no watermark moves, no archive is written."""
    graph_id()
    scope_id = require_scope_id(payload.get("scope_id"))
    scope_iri = resolve_id(scope_id)
    # Same fail-closed probe as registry_list: resolve_id only
    # constructs the IRI — a typo'd scope would otherwise render an empty
    # report an unattended run posts as a legitimate "quiet window".
    exists = query("MATCH (s {id: $sid}) RETURN s.id AS id LIMIT 1",
                   {"sid": scope_iri})
    if not exists:
        raise BootstrapError(
            f"scope not found in the graph: {scope_id} — an empty window and "
            f"a wrong scope must not look alike (resolved to {scope_iri})")
    window_days = bounded_int(payload.get("window_days"), WINDOW_DAYS_DEFAULT,
                              1, WINDOW_DAYS_MAX, "window_days")
    until = datetime.now(timezone.utc)
    since = until - timedelta(days=window_days)
    since_s = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    until_s = until.strftime("%Y-%m-%dT%H:%M:%SZ")

    # The label is user-authored graph data like every other rendered field —
    # a newline/backtick in it must not land in a Slack-posted heading.
    name = _shown(_scope_label(scope_iri))
    decisions = _in_window(MEMORY_DECISION, scope_iri, since_s,
                           {"question": MEMORY_QUESTION, "answer": MEMORY_ANSWER})
    constraints = _in_window(MEMORY_CONSTRAINT, scope_iri, since_s,
                             {"text": DCTERMS_DESC})
    # Resources carry dcterms:title (see the architecture skill's property
    # table); rdfs:label is kept as a fallback for hand-built nodes. Projecting
    # label alone rendered every "Knowledge ingested" bullet empty.
    resources = _in_window(MEMORY_RESOURCE, scope_iri, since_s,
                           {"title": DCTERMS_TITLE, "label": RDFS_LABEL,
                            "uri": DCTERMS_SOURCE, "desc": DCTERMS_DESC})
    rows = read_registry_rows(scope_iri)
    sources, malformed = classify_rows(rows)
    fresh = [s for s in sources
             if s.get("checked_at") and str(s["checked_at"]) >= since_s]
    descriptions = {r.get("id"): r.get("description") for r in rows}
    broken = _broken(rows, malformed)

    # ── markdown ────────────────────────────────────────────────────────
    md = [f"# {name} — {window_days}-day report",
          f"_Window {since_s} → {until_s}. Built from the graph; nothing was fetched._",
          "",
          "## Sources",
          f"{len(sources)} registered, {sum(1 for s in sources if s['enabled'])} enabled, "
          f"{len(fresh)} checked in the window."]
    for s in sources:
        state = ("disabled" if not s["enabled"]
                 else "awaiting bootstrap" if not s["watermark"] else "delta")
        # These three came off graph nodes and, before that, off external
        # source items (a watermark is derived from an ingested item's own
        # cursor at CAS-advance time). Same rule as every other rendered
        # string: data, so the breakout characters are dropped — a raw
        # newline/backtick here lands verbatim in a report that is posted to
        # Slack and read by unattended agents. The owner wording says "read up
        # to" where it said "watermark" (owner_text_ok), and a private
        # Slack source is the neutral label, not its key (add-on 5).
        label = _name(dict(s, description=descriptions.get(s.get("_iri"))))
        shown = f"`{label}`" if label == _trim(s["source_key"], 120) else label
        md.append(f"- {shown} — {state}, "
                  f"read up to {_shown(s['watermark'], 120) or 'nothing yet'}, "
                  f"checked {_shown(s['checked_at'], 120) or 'never'}")
    if broken:
        # By name, with the reason, not "N malformed registry node(s)".
        md.append(f"- **{len(broken)} source(s) need to be set up again** — not read, "
                  f"not assumed enabled; fix before the next run:")
        md += [f"  - {b}" for b in broken]

    md += ["", "## Decisions"]
    md += ([f"- {_shown(d.get('question'))} → {_shown(d.get('answer'))}"
            for d in decisions[:_ROW_LIMIT]] or ["- none in this window"])
    md += ["", "## Constraints"]
    md += ([f"- {_shown(c.get('text'))}" for c in constraints[:_ROW_LIMIT]]
           or ["- none in this window"])
    md += ["", "## Knowledge ingested"]
    public = {_name(r) for r in rows if str(r.get("source_key") or "").lower().startswith("slack:")}
    # The backfill's own records (pass copies, construals, status) are not
    # knowledge: their titles repeat a unit's (a private thread's channel name
    # and first message) and their links are storage keys holding ids. The
    # counts above and the receipt still count every Resource.
    items = [r for r in resources[:_ROW_LIMIT] if not _bookkeeping(r)]
    md += ([f"- {PRIVATE_SLACK}" if _slack_item(r, public) else
            f"- {_shown(r.get('title') or r.get('label'))}"
            + _link(r.get("uri"), public_slack=_slack_source(r) in public)
            for r in items] or ["- none in this window"])
    if len(resources) > _ROW_LIMIT:
        md.append(f"- …and more; {_ROW_LIMIT}-row cap reached")
    markdown = "\n".join(md) + "\n"

    # ── Slack blocks ────────────────────────────────────────────────────
    # ONE rich_text block, per the VC posting contract: link elements for
    # references, italic footer, no @-mentions.
    elements: list[dict] = [_heading(f"{name} — last {window_days} days")]
    elements.append(_bullets([
        f"Sources: {len(sources)} registered, "
        f"{sum(1 for s in sources if s['enabled'])} enabled, {len(fresh)} checked",
        f"Decisions recorded: {_count(decisions)}",
        f"Constraints added: {_count(constraints)}",
        f"Knowledge items ingested: {_count(resources)}",
    ]))
    if decisions:
        elements.append(_heading("Decisions"))
        elements.append(_bullets([
            f"{_shown(d.get('question'), 120)} → {_shown(d.get('answer'), 120)}"
            for d in decisions[:10]]))
    if not (decisions or constraints or resources):
        # The quiet-week branch: say so plainly instead of posting empty sections.
        elements.append({"type": "rich_text_section", "elements": [
            {"type": "text", "text": "Quiet window — no new decisions, "
                                     "constraints or ingested items."}]})
    if broken:
        shown = [f"Needs to be set up again: {b}" for b in broken[:_BROKEN_SHOWN]]
        if len(broken) > _BROKEN_SHOWN:
            shown.append(f"…and {len(broken) - _BROKEN_SHOWN} more that need to be set up again")
        elements.append(_bullets(shown))
    blocks = [
        {"type": "rich_text", "elements": elements},
        {"type": "context", "elements": [
            {"type": "mrkdwn",
             "text": f"_{name}: generated from the project's memory, "
                     f"window {since_s} → {until_s}._"}]},
    ]

    digest = hashlib.sha256(markdown.encode("utf-8")).hexdigest()[:12]
    deliverables = [
        f"report:markdown:{digest}",
        f"window:{since_s}..{until_s}",
        f"graph:decisions={_count(decisions)}",
        f"graph:constraints={_count(constraints)}",
        f"graph:resources={_count(resources)}",
        f"registry:sources={len(sources)}",
        f"registry:checked={len(fresh)}",
    ]
    if malformed:
        deliverables.append(f"registry:malformed={len(malformed)}")
    return {"ok": True, "markdown": markdown, "blocks": blocks,
            "deliverables": deliverables}
