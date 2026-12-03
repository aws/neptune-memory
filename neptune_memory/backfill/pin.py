# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 ``pin`` and the pin state every v2 verb checks (design R16, R42).

A project is on v2 when its pin's latest ProcedureVersion carries an integer
``memory:template_version`` at or above the first v2 template number of the
committed ledger (``server._first_v2_template_number``);
the raw property is read, because ``pinning.project_state`` casts it and the
tv8 pins wrote the string ``"8"``, which is never v2. ``register``, ``pin``
and ``step`` on a legacy pin exit 2 with :data:`LEGACY_LINE`.

``pin --scope S --project-key K`` (R16, R12 Order) renders the committed v2
template only, and writes the pin with typed tools plus sanctioned shape 3:

1. refusals before any write: inside a running task (Floor 5), no session
   file, no current yes to ``start`` (or one older than 90 days), a legacy pin,
   a scope inside or above another backfill project
   (``registry.nested_project``);
2. the template is the newest ``template-ledger.json`` entry with engine
   ``backfill-v2`` whose file's sha256 matches; that key is the integer
   ``template_version`` (never a constant). A leftover ``{{token}}`` exits 2
   ``unfilled placeholder``; a body without its ``construal-rules`` block, or
   at or above the 4096-byte tiering threshold, is refused;
3. a matching pin (same body, digest and version) is reused: 0 writes;
4. otherwise ``CreateEntity`` makes the project's Procedure with its
   ``memory:project_key`` and scope edge (deterministic id, so a replay lands
   on it), ``ProcedureUpdate`` writes the body as the next version (v/1 from
   ``expected_version=0`` on a new pin), and shape 3 sets
   ``template_digest``/``template_version`` on that version, compare-and-set
   on it still being the latest. ``ProcedureCreate`` cannot be used: the
   project key is a Procedure property no typed tool sets, and shape 3 writes
   the version only;
5. the stored body is read back and must equal the render byte for byte;
6. one DecisionRecord "Which backfill procedure does this project run?"
   quotes the owner's ``start`` words; its scaffold is scoped to the project.

@module neptune_memory.backfill.pin
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from neptune_memory.backfill import cli
from neptune_memory.backfill import registry
from neptune_memory.backfill.registry import MIGRATION_WORDS
from neptune_memory.vocab import MEMORY_TEMPLATE_VER

#: The owner line of every v2 verb refused on a legacy pin (R15, R42).
LEGACY_LINE = (f"{MIGRATION_WORDS[0].upper()}{MIGRATION_WORDS[1:]}: ask the person who looks "
               f"after NeptuneMemory on this computer to move it.")

_RAW_VERSION = (f"MATCH (v {{id: $vid}}) RETURN v.`{MEMORY_TEMPLATE_VER}` AS tv LIMIT 1")


@dataclass(frozen=True)
class PinState:
    pinned: bool
    v2: bool = False
    procedure_id: str = ""
    version_id: str = ""
    project_key: str = ""
    template_digest: str = ""
    template_version: object = None


def _project_state(scope_iri: str) -> dict:
    from neptune_memory.bootstrap_engine import pinning
    return pinning.project_state(scope_iri.rsplit("/", 1)[-1])


def _raw_version(version_iri: str):
    from neptune_memory.graph import _resolve_id
    from neptune_memory.backfill.write_shapes import graph_read
    rows = graph_read(_RAW_VERSION, {"vid": _resolve_id(version_iri)})
    return rows[0].get("tv") if rows else None


def _first_v2() -> Optional[int]:
    from neptune_memory.server import _first_v2_template_number
    return _first_v2_template_number()


def is_v2(template_version, first: Optional[int]) -> bool:
    """``server._is_v2_pin`` over an injected first number (the same rule)."""
    if isinstance(template_version, bool) or not isinstance(template_version, int):
        return False
    return first is not None and template_version >= first


def state(scope_iri: str, *, project_state: Callable = None, raw_version: Callable = None,
          first_v2: Callable = None) -> PinState:
    """The project's pin, read from the graph (read-only)."""
    st = (project_state or _project_state)(scope_iri)
    if not st.get("pinned"):
        return PinState(pinned=False)
    vid = st.get("version_id") or ""
    raw = (raw_version or _raw_version)(vid) if vid else None
    return PinState(pinned=True, v2=is_v2(raw, (first_v2 or _first_v2)()),
                    procedure_id=st.get("procedure_id") or "", version_id=vid,
                    project_key=st.get("project_key") or "",
                    template_digest=st.get("template_digest") or "", template_version=raw)


# ── the pin verb ──────────────────────────────────────────────────────────

#: The ledger and templates (server._TEMPLATE_LEDGER is the same file).
PROCEDURES = Path(__file__).resolve().parents[2] / "resources" / "procedures"
LEDGER = PROCEDURES / "template-ledger.json"
ENGINE = "backfill-v2"
#: Bodies at or above this are tiered to S3 and an old server would see only an
#: abstract (R16, RE2-H1), so pin refuses them.
MAX_BODY_BYTES = 4096
QUESTION = "Which backfill procedure does this project run?"
PROJECT_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{1,48}$")
_TOKEN = re.compile(r"\{\{\s*[A-Za-z0-9_.-]+\s*\}\}")
_RULES = re.compile(r"^```construal-rules nm-norun reason=model-prompt\n(.*?)^```$",
                    re.MULTILINE | re.DOTALL)
_RULES_MAX_LINES = 80

#: Owner lines (each passes owner_text_ok; asserted by test_bf2_pin_unit).
IN_TASK = ("The backfill cannot be pinned from inside a running task. Run this from the "
           "project chat instead.")
NO_TEMPLATE = ("This version of NeptuneMemory has no backfill procedure for the new backfill "
               "yet, so nothing was set up.")
PLACEHOLDER = "The backfill procedure has an unfilled placeholder, so nothing was set up."
NO_RULES = ("The backfill procedure is missing its construal rules, so nothing was set up. "
            "Reinstall NeptuneMemory, then retry.")
TOO_LONG = "The backfill procedure is too long to be stored safely, so nothing was set up."
BAD_KEY = "That project name is not accepted. Use letters, digits, - and _ only."
OTHER_KEY = ("This project is already set up under a different name, so nothing was changed. "
             "Ask the person who looks after NeptuneMemory on this computer.")
MISMATCH = ("The stored copy does not match the backfill procedure, so the setup stopped. "
            "Run this again; if it keeps failing, ask the person who set this up.")
MOVED_ON = "The project's procedure was changed by someone else meanwhile. Run this again."
PINNED = "The project's backfill procedure is set up."
SAME = "The project's backfill procedure is already set up this way; nothing changed."
FAILED = "The backfill procedure could not be set up. Try again; if it keeps failing, ask the person who set this up."
NOT_RECORDED = ("The project's backfill procedure is set up, but the record of that could not "
                "be saved. Run this again to save it.")


def procedure_id(scope_iri: str) -> str:
    """The deterministic id of a project's own backfill procedure."""
    h = hashlib.md5(f"backfill-v2-pin\x1f{scope_iri}".encode()).hexdigest()[:8]
    return f"procedure/PR-{h}"


def template_digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def render(template: str, *, project_key: str, scope_iri: str, template_version: int) -> str:
    values = {"project_key": project_key, "scope_id": scope_iri.rsplit("/", 1)[-1],
              "template_version": str(template_version)}
    out = template
    for k, v in values.items():
        out = re.sub(r"\{\{\s*" + re.escape(k) + r"\s*\}\}", lambda m, v=v: v, out)
    return out


class Refused(Exception):
    def __init__(self, code: int, line: str):
        super().__init__(line)
        self.code, self.line = code, line


def find_template(ledger, read: Callable) -> tuple[int, bytes]:
    """(template_version, template bytes) of the newest matching v2 entry.

    @raises Refused with exit 1 when no entry with engine ``backfill-v2`` has a
        file whose sha256 matches its record
    """
    best = None
    for key, entry in (ledger or {}).items() if isinstance(ledger, dict) else ():
        if not isinstance(entry, dict) or entry.get("engine") != ENGINE:
            continue
        try:
            num = int(key)
            data = read(str(entry.get("file") or ""))
        except (TypeError, ValueError, OSError):
            continue
        if data is not None and template_digest(data) == entry.get("sha256") \
                and (best is None or num > best[0]):
            best = (num, data)
    if best is None:
        raise Refused(cli.ERROR, NO_TEMPLATE)
    return best


def rules_block(body: str) -> Optional[str]:
    """The pinned body's ``construal-rules`` block, or None when it has none
    (or it is longer than the contract allows). The executor reads its rules
    from here (design R16 v3.3 G15: one authority, the pinned body)."""
    m = _RULES.search(body or "")
    if not m or len(m.group(1).splitlines()) > _RULES_MAX_LINES:
        return None
    return m.group(1)


def check_body(body: str) -> None:
    if _TOKEN.search(body):
        raise Refused(cli.REFUSED, PLACEHOLDER)
    m = _RULES.search(body)
    if not m or len(m.group(1).splitlines()) > _RULES_MAX_LINES:
        raise Refused(cli.ERROR, NO_RULES)
    if len(body.encode("utf-8")) >= MAX_BODY_BYTES:
        raise Refused(cli.ERROR, TOO_LONG)


class Deps:
    """Every graph and file touch of ``pin``; tests override the methods."""

    def session(self):
        from neptune_memory.backfill.answers import session_id
        return session_id()

    def in_worker(self) -> bool:
        # worker-loop exports the claimed task's id to its child (graph.py).
        return bool(os.environ.get("NEPTUNE_TASK_ID"))

    def consent(self, scope_iri):
        from neptune_memory.backfill.answers import consent
        return consent(scope_iri)

    def start_words(self, scope_iri):
        from neptune_memory.backfill.answers import statement
        return statement(scope_iri, "start")

    def pin_state(self, scope_iri):
        return state(scope_iri)

    def nested_project(self, scope_iri):
        return registry.nested_project(scope_iri)

    def ledger(self):
        try:
            return json.loads(LEDGER.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def read_template(self, name: str) -> Optional[bytes]:
        p = (PROCEDURES / name).resolve()
        if p.parent != PROCEDURES.resolve() or not p.is_file():
            return None
        return p.read_bytes()

    def create(self, doc):
        from neptune_memory import server
        return json.loads(server.CreateEntity(json.dumps(doc)))

    def procedure_update(self, pid, body, expected_version):
        from neptune_memory import server
        return json.loads(server.ProcedureUpdate(pid, body=body, format="text/markdown",
                                                 expected_version=expected_version))

    def procedure_get(self, pid):
        from neptune_memory import server
        return json.loads(server.ProcedureGet(pid))

    def write_digest(self, *, pid, vid, digest, tv) -> bool:
        from neptune_memory.backfill import write_shapes as WS
        from neptune_memory.graph import _resolve_id
        prep = WS.prepare_interaction("backfill pin digest")
        params = dict(WS.stamp_params(prep), pid=_resolve_id(pid), vid=_resolve_id(vid),
                      digest=digest, tv=tv)
        won, _ = WS.run(WS.PIN_DIGEST, params)
        return won

    def has_decision(self, scope_iri) -> bool:
        from neptune_memory.backfill.answers import ServerTools
        from neptune_memory.vocab import DCTERMS_IS_PART_OF, MEMORY_DECISION, MEMORY_QUESTION
        rows = ServerTools.read(
            f"MATCH (d:`{MEMORY_DECISION}`)-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) "
            f"WHERE d.`{MEMORY_QUESTION}` = $q RETURN d.id AS id LIMIT 1",
            {"sid": scope_iri, "q": QUESTION})
        return bool(rows)

    def decision_record(self, **kw):
        from neptune_memory.backfill.answers import ServerTools
        return ServerTools.decision_record(**kw)

    def scope_add_member(self, scope, entity):
        from neptune_memory.backfill.answers import ServerTools
        return ServerTools.scope_add_member(scope, entity)

    def notify(self, scope_iri, kind, **kw):
        from neptune_memory.backfill.notify import notify_local
        return notify_local(scope_iri, kind, **kw)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise cli._Usage(message)


def _err(reply) -> bool:
    return not isinstance(reply, dict) or bool(reply.get("error"))


def _pin(ctx, a, d: Deps) -> int:
    from neptune_memory.backfill.answers import CONSENT_LINES, NO_SESSION
    if d.in_worker():
        raise Refused(cli.REFUSED, IN_TASK)
    if not PROJECT_KEY.match(a.project_key):
        raise Refused(cli.ERROR, BAD_KEY)
    if not d.session():
        raise Refused(cli.ERROR, NO_SESSION)
    ok, cause = d.consent(ctx.scope_iri)
    if not ok:
        raise Refused(cli.REFUSED, CONSENT_LINES[cause])
    tv, data = find_template(d.ledger(), d.read_template)
    body = render(data.decode("utf-8"), project_key=a.project_key, scope_iri=ctx.scope_iri,
                  template_version=tv)
    check_body(body)
    digest = template_digest(data)

    st = d.pin_state(ctx.scope_iri)
    if st.pinned and st.version_id and not st.v2:
        d.notify(ctx.scope_iri, "needs-migration", project=st.project_key or a.project_key,
                 once_per_day="legacy-pin")
        raise Refused(cli.REFUSED, LEGACY_LINE)
    if st.pinned and st.project_key and st.project_key != a.project_key:
        raise Refused(cli.NEEDS_PERSON, OTHER_KEY)
    hit = d.nested_project(ctx.scope_iri)
    if hit is not None:
        print(registry.nested_detail("pin", hit), file=sys.stderr)
        raise Refused(cli.NEEDS_PERSON, registry.nested_line(hit, pinned=st.pinned))
    if st.pinned:
        pid = st.procedure_id if "/" in st.procedure_id else f"procedure/{st.procedure_id}"
    else:
        pid = procedure_id(ctx.scope_iri)

    expected = 0
    if st.pinned and st.version_id:
        got = d.procedure_get(pid)
        if _err(got):
            raise Refused(cli.ERROR, FAILED)
        if got.get("body") == body and st.template_digest == digest \
                and st.template_version == tv:
            if d.has_decision(ctx.scope_iri):
                return SAME_CODE
            # The pin was written but its record failed last time: save it
            # now, with no new version.
            return _record(ctx, d, pid, tv)
        expected = int(got.get("current_version") or 0)
    elif not st.pinned:
        doc = {"@type": "memory:Procedure", "@id": pid, "dcterms:title": f"Backfill {a.project_key}",
               "memory:project_key": a.project_key, "dcterms:isPartOf": ctx.scope_iri}
        reply = d.create(doc)
        if _err(reply) and "already exists" not in json.dumps(reply):
            raise Refused(cli.ERROR, FAILED)
    upd = d.procedure_update(pid, body, expected)
    if _err(upd) or not upd.get("version_id"):
        raise Refused(cli.NEEDS_PERSON if "version_conflict" in json.dumps(upd) else cli.ERROR,
                      MOVED_ON if "version_conflict" in json.dumps(upd) else FAILED)
    vid = upd["version_id"]
    if not d.write_digest(pid=pid, vid=vid, digest=digest, tv=tv):
        raise Refused(cli.NEEDS_PERSON, MOVED_ON)
    got = d.procedure_get(pid)
    if _err(got) or got.get("body") != body:
        raise Refused(cli.ERROR, MISMATCH)
    return _record(ctx, d, pid, tv)


def _record(ctx, d: "Deps", pid: str, tv: int) -> int:
    """The pin DecisionRecord, quoting the owner's ``start`` words (R16)."""
    from neptune_memory.backfill.answers import _scope_scaffold
    reply = d.decision_record(question=QUESTION,
                              answer=f"{pid} rendered from backfill template version {tv}",
                              human_statement=d.start_words(ctx.scope_iri) or
                              "The owner said yes to starting the backfill.",
                              scope_id=ctx.scope_iri)
    if _err(reply) or not reply.get("id"):
        raise Refused(cli.ERROR, NOT_RECORDED)
    _scope_scaffold(ctx.scope_iri, (reply.get("scaffold_position"), reply.get("scaffold_argument"),
                                    reply.get("scaffold_evidence")), d)
    return cli.OK


SAME_CODE = -1


def add_options(p) -> None:
    """The verb's own options (its parser and ``pin --help``)."""
    p.add_argument("--project-key", required=True)


def handler(ctx: cli.Context, *, deps: Deps = None) -> int:
    out = ctx.out
    p = _Parser(prog=f"{cli.PROG} pin", add_help=False)
    add_options(p)
    try:
        a = p.parse_args(ctx.extra)
    except cli._Usage:
        cli._say(out, cli.USAGE)
        return cli.ERROR
    try:
        code = _pin(ctx, a, deps or Deps())
    except Refused as r:
        cli._say(out, r.line)
        return r.code
    _remember_key(ctx.scope_iri, a.project_key)
    cli._say(out, SAME if code == SAME_CODE else PINNED)
    return cli.OK


def _remember_key(scope_iri: str, project_key: str) -> None:
    """Record the pinned key in the project's local status file: the KiroCrew
    app's ``/backfill/*`` routes find a project's scope by it."""
    from neptune_memory.backfill import local_status
    try:
        local_status.update(scope_iri, project_key=project_key)
    except Exception as e:  # noqa: BLE001 — a failed status write never undoes the pin
        print(f"[{cli.PROG}] local status file not written: {type(e).__name__}", file=sys.stderr)


def engine_key(scope_iri: str, template_digest: str) -> str:
    """The ``engine_key`` input ``step`` passes and the v2 planner checks (R42):
    ``sha256(<scope id> + <pin template digest>)[:16]``. The v2 template
    declares it "set by neptune-memory-backfill; never fill it by hand", so a
    v2 pin is planned only when started by this command for this project."""
    scope_short = str(scope_iri).rsplit("/", 1)[-1]
    return hashlib.sha256(f"{scope_short}{template_digest}".encode()).hexdigest()[:16]
