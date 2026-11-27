# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One turn's usage (model, tokens, credits, duration) from the harness's
own records, for the per-turn telemetry records the hooks emit.

Usage is telemetry, not graph data: hooks/stop emits one ``TurnUsage``
record per captured turn, and ``TurnCredits`` records for kiro-cli V3, into
the local telemetry JSONL that bin/telemetry-upload sends to CloudWatch Logs.
Nothing here writes to the graph, and cost is never computed here: a reader
prices tokens or credits when it reads the records.

What each harness records:

* **Claude Code** writes a transcript (``transcript_path`` in the Stop hook
  input). Each main-loop assistant record carries ``message.usage`` (input,
  output, cache read, cache write), as the model provider reported it, and
  ``message.model``. A streamed message is written as several records with
  the same ``message.id`` and the same usage, so each id is counted once.
  Subagent (Task/Agent tool) tokens are NOT measured: where Claude Code
  records them is not verified. A turn that ran a subagent is marked
  ``usage_partial`` and ``subagents_unmeasured``.
* **kiro-cli V3** writes no token counts. Its session log names the model on
  ``Reasoning`` records (``reasoningModelId``) and, after each turn, writes a
  ``usage_summary`` record whose ``promptTurnSummaries`` hold the credits the
  turn was charged. The list is empty for accounts that are not billed in
  credits. kiro runs Stop hooks before it writes the turn's ``turn_end`` and
  ``usage_summary``, so a Stop usually sees the previous turn's credits, not
  its own: :func:`kiro_v3_turn_usage` returns both, and a reader keeps one
  record per kiro turn id.
* **The Strands worker** (bin/strands-worker) passes the turn's model id and
  token counts in the Stop payload (``nm_usage``), from the Strands agent's
  metrics, which hold the usage Bedrock returned for each model call.

A worker turn also carries its ``task_id`` (NEPTUNE_TASK_ID).

The Claude Code transcript and the kiro session log are undocumented formats
that a release of either tool can change. Every reader here returns nothing
rather than raise.
"""

from __future__ import annotations

import json
import os
import re
import stat as stat_mod
import time
from datetime import datetime
from typing import Optional

from . import kiro_v3_turn

#: Longest turn accepted. A saved prompt older than this is a leftover (a
#: turn with no Stop), not the start of this turn.
MAX_TURN_MS = 24 * 3600 * 1000

#: How far back from the end of a transcript or session log a reader looks.
LOG_MAX_BYTES = kiro_v3_turn.TURN_MAX_BYTES

# The harness values written to the ``engine`` property. They are plain
# telemetry strings defined here; no graph term stands behind them.
# ENGINE_UNKNOWN is a harness this module does not recognise: its turn is
# recorded with no usage rather than read as another harness's.
ENGINE_CLAUDE_CODE = "claude-code"
ENGINE_KIRO_V3 = "kiro-v3"
ENGINE_KIRO_V2 = "kiro-v2"
ENGINE_STRANDS = "strands"
ENGINE_UNKNOWN = "unknown"

SOURCE_CLAUDE_TRANSCRIPT = "claude-code-transcript"
SOURCE_KIRO_SESSION_LOG = "kiro-session-log"
SOURCE_STRANDS = "strands-agent-metrics"

# 8 hex, or 12 for deterministically derived ids (the backfill v2 planner).
_TASK_ID_RE = re.compile(r"T-[0-9a-f]{8}(?:[0-9a-f]{4})?$")

# Claude Code's usage keys -> the property names emitted.
_CLAUDE_FIELDS = {
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cache_read_input_tokens": "cached_input_tokens",
    "cache_creation_input_tokens": "cache_creation_input_tokens",
}
COUNT_KEYS = tuple(_CLAUDE_FIELDS.values())

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_UNSAFE_RE = re.compile(r"[^\x20-\x7e]")
_MAX_TEXT = 128


def now_ms() -> int:
    return int(time.time() * 1000)


def clean_text(value: object) -> str:
    """One printable ASCII line of at most 128 characters, cut at the first
    control character. Used for model ids and kiro turn ids, which reach
    telemetry; anything else is dropped."""
    if not isinstance(value, str):
        return ""
    text = _CONTROL_RE.split(value.strip(), 1)[0].strip()
    return _UNSAFE_RE.sub("", text)[:_MAX_TEXT]


def turn_duration_ms(started_at: object, ended_at_ms: int) -> Optional[int]:
    """Milliseconds from the saved turn start to ``ended_at_ms``, or None
    when the start is missing, not a number, in the future, or older than
    MAX_TURN_MS."""
    if isinstance(started_at, bool) or not isinstance(started_at, (int, float)):
        return None
    duration = int(ended_at_ms - started_at)
    if duration <= 0 or duration > MAX_TURN_MS:
        return None
    return duration


def _parse_ts_ms(value: object) -> Optional[int]:
    """An ISO-8601 timestamp (``...Z``) as epoch ms, or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


def _count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return 0
    return int(value)


def _owned_regular(f) -> bool:
    try:
        st = os.fstat(f.fileno())
    except OSError:
        return False
    return stat_mod.S_ISREG(st.st_mode) and st.st_uid == os.getuid()


# ── Claude Code ──────────────────────────────────────────────────────────

def _claude_roots() -> list[str]:
    """Folders a Claude Code transcript may live in: <config>/projects, the
    config being $CLAUDE_CONFIG_DIR or ~/.claude."""
    roots = [os.path.join(os.path.expanduser("~"), ".claude", "projects")]
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        roots.append(os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects"))
    return [os.path.realpath(r) for r in roots]


def _open_transcript(path: object):
    """The transcript opened for reading, or None. Only a regular file this
    user owns, inside a Claude Code projects folder, opened without following
    a symlink at the leaf."""
    if not isinstance(path, str) or not path.endswith(".jsonl"):
        return None
    real = os.path.realpath(path)
    if not any(real.startswith(root + os.sep) for root in _claude_roots()):
        return None
    try:
        fd = os.open(real, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        f = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        return None
    if not _owned_regular(f):
        f.close()
        return None
    return f


def _is_prompt_record(rec: dict) -> bool:
    """A user record typed by the person (not a tool result, not meta)."""
    if rec.get("type") != "user" or rec.get("isSidechain") or rec.get("isMeta"):
        return False
    content = (rec.get("message") or {}).get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return any(isinstance(c, dict) and c.get("type") == "text" for c in content)
    return False


#: Claude Code's subagent tool, by the names its releases have used.
_SUBAGENT_TOOLS = frozenset({"Task", "Agent"})


def _starts_subagent(msg: dict) -> bool:
    """An assistant message that calls the subagent tool."""
    content = msg.get("content")
    return isinstance(content, list) and any(
        isinstance(c, dict) and c.get("type") == "tool_use"
        and c.get("name") in _SUBAGENT_TOOLS for c in content)


def claude_code_usage(transcript_path: object, since_ms: Optional[int] = None) -> Optional[dict]:
    """Token counts of the current Claude Code turn, or None when there are
    none to read.

    The turn is every main-loop assistant record written at or after
    ``since_ms`` (the prompt hook's start time); without it, every record
    after the last prompt the person typed. Returns ``{"model", "partial",
    "input_tokens", "output_tokens", "cached_input_tokens",
    "cache_creation_input_tokens", "models"}``: the counts are the turn's
    totals over every model; ``model`` is the model with the most tokens;
    ``models`` lists ``{"model", <counts>}`` per model, most tokens first.
    ``subagents`` is True when the turn ran a subagent (a Task/Agent tool
    call, or a sidechain record): subagent tokens are not read, so the
    counts are the main loop's only. ``partial`` is True then, and when the
    turn's start lies beyond LOG_MAX_BYTES.
    """
    f = _open_transcript(transcript_path)
    if f is None:
        return None
    per_model: dict[str, dict] = {}
    seen_ids: set = set()
    reached_start = False
    subagents = False
    with f:
        try:
            size = os.fstat(f.fileno()).st_size
            for line in kiro_v3_turn.iter_lines_reverse(f, LOG_MAX_BYTES):
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                if since_ms is not None:
                    ts = _parse_ts_ms(rec.get("timestamp"))
                    if ts is not None and ts < since_ms:
                        reached_start = True
                        break
                elif _is_prompt_record(rec):
                    reached_start = True
                    break
                if rec.get("type") != "assistant":
                    continue
                msg = rec.get("message")
                if rec.get("isSidechain"):
                    subagents = True   # a subagent's record: its tokens are not read
                    continue
                if not isinstance(msg, dict):
                    continue
                if _starts_subagent(msg):
                    subagents = True
                if not isinstance(msg.get("usage"), dict):
                    continue
                model = clean_text(msg.get("model"))
                # "<synthetic>" assistant messages (errors, interrupts) carry
                # zero usage: not a model call.
                if not model or model.startswith("<"):
                    continue
                mid = msg.get("id")
                if mid:
                    if mid in seen_ids:
                        continue
                    seen_ids.add(mid)
                acc = per_model.setdefault(model, dict.fromkeys(COUNT_KEYS, 0))
                for src, dst in _CLAUDE_FIELDS.items():
                    acc[dst] += _count(msg["usage"].get(src))
        except OSError:
            return None
    per_model = {m: c for m, c in per_model.items() if any(c.values())}
    if not per_model:
        return None
    ranked = sorted(per_model, key=lambda m: (-sum(per_model[m].values()), m))
    truncated = not reached_start and size > LOG_MAX_BYTES
    totals = {k: sum(c[k] for c in per_model.values()) for k in COUNT_KEYS}
    return {"model": ranked[0], "partial": truncated or subagents,
            "subagents": subagents, **totals,
            "models": [{"model": m, **per_model[m]} for m in ranked]}


# ── kiro-cli V3 ──────────────────────────────────────────────────────────

def _open_kiro_file(cwd: str, session_id: str, name: str):
    root = kiro_v3_turn.session_root(cwd)
    try:
        fd = kiro_v3_turn._open_log(os.path.dirname(root),
                                    (os.path.basename(root), session_id, name))
    except (OSError, ValueError, UnicodeEncodeError):
        return None
    try:
        f = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        return None
    if not _owned_regular(f):
        f.close()
        return None
    return f


def _credits(summary: dict) -> Optional[float]:
    """The credits a ``usage_summary`` payload charged, or None when it
    names none (an account not billed in credits)."""
    items = summary.get("promptTurnSummaries")
    if not isinstance(items, list):
        return None
    total, found = 0.0, False
    for item in items:
        if not isinstance(item, dict) or item.get("unit") != "credit":
            continue
        usage = item.get("usage")
        if isinstance(usage, bool) or not isinstance(usage, (int, float)) or usage < 0:
            continue
        total += float(usage)
        found = True
    return total if found else None


def kiro_v3_turn_usage(cwd: object, session_id: object) -> Optional[dict]:
    """What kiro-cli V3's session log says about the current turn, or None
    when there is no readable log.

    Returns ``{"turn_id", "model", "credits"}``:

    * ``turn_id``: the current turn's ``executionId`` (from its
      ``turn_start``), or None when the start is not within LOG_MAX_BYTES;
    * ``model``: the newest ``reasoningModelId`` in the current turn, else
      the session's ``modelId`` from session.json; raw (for example
      ``qdev::claude-opus-5.5``) or None;
    * ``credits``: a list of ``{"turn_id", "credits"}``, one per
      ``usage_summary`` found with credits: the current turn's, if kiro has
      already written it, and the previous turn's. Empty for accounts not
      billed in credits.
    """
    sid = str(session_id or "")
    if not isinstance(cwd, str) or not cwd or not kiro_v3_turn.SESSION_ID_RE.fullmatch(sid):
        return None
    f = _open_kiro_file(cwd, sid, "messages.jsonl")
    if f is None:
        return None
    turn_id = model = None
    # Passed the current turn's turn_start, whether or not its executionId
    # was readable: the boundary, kept apart from turn_id so a start with no
    # usable id still ends the current turn and the scan stops one turn back.
    seen_start = False
    pending: list[tuple[str, float]] = []   # summaries after the current start
    credits: list[dict] = []
    with f:
        try:
            for line in kiro_v3_turn.iter_lines_reverse(f, LOG_MAX_BYTES):
                if (b'"turn_start"' not in line and b'"reasoningModelId"' not in line
                        and b'"usage_summary"' not in line):
                    continue
                try:
                    p = json.loads(line).get("payload")
                except (ValueError, AttributeError):
                    continue
                if not isinstance(p, dict):
                    continue
                kind = p.get("type")
                if kind == "usage_summary":
                    tid = clean_text(p.get("executionId") or p.get("turnId"))
                    amount = _credits(p)
                    if not seen_start:
                        if tid and amount is not None:
                            pending.append((tid, amount))
                    else:
                        # The newest summary before the current turn's start
                        # is the previous turn's.
                        if tid and amount is not None:
                            credits.append({"turn_id": tid, "credits": amount})
                        break
                elif kind == "turn_start":
                    if seen_start:
                        break       # the previous turn had no usage_summary
                    seen_start = True
                    turn_id = clean_text(p.get("executionId")) or None
                    # The current turn's own summary, if kiro already wrote
                    # it; with no usable id it cannot be matched, so none.
                    credits = ([{"turn_id": t, "credits": a}
                                for t, a in pending if t == turn_id]
                               if turn_id else [])
                elif not seen_start and model is None:
                    model = clean_text(p.get("reasoningModelId")) or None
        except OSError:
            return None
    if model is None:
        model = _session_model(cwd, sid)
    return {"turn_id": turn_id, "model": model, "credits": credits}


def _session_model(cwd: str, sid: str) -> Optional[str]:
    f = _open_kiro_file(cwd, sid, "session.json")
    if f is None:
        return None
    with f:
        try:
            if os.fstat(f.fileno()).st_size > 1024 * 1024:
                return None
            data = json.loads(f.read())
        except (OSError, ValueError):
            return None
    return clean_text(data.get("modelId") if isinstance(data, dict) else None) or None


# ── the records the stop hook emits ──────────────────────────────────────

def engine_of(hook_input: dict, *, claude_code: bool) -> str:
    """The harness engine that ran this turn, or ENGINE_UNKNOWN.

    Claude Code and the Strands worker are told by NEPTUNE_MEMORY_CLIENT
    (bin/setup's hook commands, bin/strands-worker's hook env). With no
    client set, kiro-cli V2 is recognised by its assistant_response key and
    kiro-cli V3, as in hooks/stop, by the Stop payload having no response
    key. Anything else (another client, or last_assistant_message without
    the Claude Code client) is unknown, never guessed."""
    if claude_code:
        return ENGINE_CLAUDE_CODE
    client = os.environ.get("NEPTUNE_MEMORY_CLIENT")
    if client == ENGINE_STRANDS:
        return ENGINE_STRANDS
    if client:
        return ENGINE_UNKNOWN
    if "last_assistant_message" in hook_input:
        return ENGINE_UNKNOWN
    if "assistant_response" in hook_input:
        return ENGINE_KIRO_V2
    return ENGINE_KIRO_V3


# Strands' Usage keys (strands.types.event_loop.Usage) -> the names emitted.
_STRANDS_FIELDS = {
    "inputTokens": "input_tokens",
    "outputTokens": "output_tokens",
    "cacheReadInputTokens": "cached_input_tokens",
    "cacheWriteInputTokens": "cache_creation_input_tokens",
}


def strands_usage(hook_input: dict) -> Optional[dict]:
    """The turn's model and token counts that bin/strands-worker passes in
    the Stop payload (``nm_usage``), read by Strands from Bedrock's
    responses; None when there are none."""
    raw = hook_input.get("nm_usage")
    if not isinstance(raw, dict):
        return None
    counts = {dst: _count(raw.get(src)) for src, dst in _STRANDS_FIELDS.items()}
    if not any(counts.values()):
        return None
    model = clean_text(raw.get("model"))
    return {**({"model": model} if model else {}), **counts}


#: Per-model slots on a TurnUsage record: model_1 .. model_<MAX_MODEL_SLOTS>.
MAX_MODEL_SLOTS = 3


def model_slots(models: list[dict]) -> dict:
    """Flat per-model properties for a TurnUsage record, most tokens first:
    ``model_<n>`` and ``model_<n>_<count key>`` for n = 1..MAX_MODEL_SLOTS,
    and ``model_count``. Flat keys, like the server's bedrock_{purpose}_*
    telemetry, so a Logs Insights query can price each slot by its model.
    When a turn used more models than there are slots, ``model_slots_partial``
    is True: the turn totals still count every model, the slots do not."""
    out: dict = {"model_count": len(models)}
    for n, entry in enumerate(models[:MAX_MODEL_SLOTS], start=1):
        out[f"model_{n}"] = entry["model"]
        for key in COUNT_KEYS:
            out[f"model_{n}_{key}"] = entry.get(key, 0)
    if len(models) > MAX_MODEL_SLOTS:
        out["model_slots_partial"] = True
    return out


def task_id() -> Optional[str]:
    """The worker's task (NEPTUNE_TASK_ID, set by bin/worker-loop), in the
    bare ``T-xxxxxxxx`` (or 12-hex) form the server's tool telemetry uses; None outside
    a worker run."""
    value = os.environ.get("NEPTUNE_TASK_ID") or ""
    m = _TASK_ID_RE.search(value)
    if not m or not (value == m.group(0) or value.endswith("/" + m.group(0))):
        return None
    return m.group(0)


def turn_usage(hook_input: dict, *, claude_code: bool, started_at: object,
               ended_at_ms: Optional[int] = None) -> tuple[dict, list[dict]]:
    """This turn's ``TurnUsage`` properties, and the ``TurnCredits``
    properties of each kiro turn whose credits the log holds.

    Only what is known is included; a missing key means not recorded.
    ``turn_duration_ms`` is in the first dict when the start is known.
    Never raises.
    """
    props: dict = {}
    credit_records: list[dict] = []
    try:
        ended = ended_at_ms if ended_at_ms is not None else now_ms()
        engine = engine_of(hook_input, claude_code=claude_code)
        props["engine"] = engine
        tid = task_id()
        if tid:
            props["task_id"] = tid
        duration = turn_duration_ms(started_at, ended)
        if duration is not None:
            props["turn_duration_ms"] = duration
        if engine == ENGINE_CLAUDE_CODE:
            # Tokens only for a turn whose start is known. A Claude Code turn
            # with no saved prompt (a Stop-hook continuation, a message typed
            # while the previous answer was written) has none, and the
            # last-typed-prompt boundary could reach into the previous turn,
            # which its own record already counted.
            usage = (claude_code_usage(hook_input.get("transcript_path"), started_at)
                     if duration is not None else None)
            if usage:
                props["model"] = usage["model"]
                for key in COUNT_KEYS:
                    props[key] = usage[key]
                props.update(model_slots(usage["models"]))
                props["usage_source"] = SOURCE_CLAUDE_TRANSCRIPT
                if usage["partial"]:
                    props["usage_partial"] = True
                if usage["subagents"]:
                    props["subagents_unmeasured"] = True
        elif engine == ENGINE_STRANDS:
            usage = strands_usage(hook_input)
            if usage:
                props.update(usage)
                if usage.get("model"):
                    props.update(model_slots([usage]))
                props["usage_source"] = SOURCE_STRANDS
        elif engine == ENGINE_KIRO_V3:
            info = kiro_v3_turn_usage(hook_input.get("cwd"), hook_input.get("session_id"))
            if info:
                if info["model"]:
                    props["model"] = info["model"]
                if info["turn_id"]:
                    props["kiro_turn_id"] = info["turn_id"]
                for c in info["credits"]:
                    credit_records.append({
                        "kiro_turn_id": c["turn_id"], "credits": c["credits"],
                        "engine": engine, "usage_source": SOURCE_KIRO_SESSION_LOG})
    except Exception:  # noqa: BLE001 — the hook must never fail on usage
        pass
    return props, credit_records
