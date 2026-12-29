# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Self-steering rules — vector-matched prompt injection.

Matches user prompts against Resource[steering] triggers in the graph.
Returns JSON to inject into agent context via userPromptSubmit hook.
"""
import json
import os
import re

# Named constants (server-level, not per-rule)
STEERING_THRESHOLD = 1.2  # L2 distance — lower is closer. Calibrated: good matches 0.7-1.1, noise starts at 1.3.
COOLDOWN_TURNS = 10  # turns before re-injection (steering and constraints)
KEYWORD_BOOST = 0.1  # reduce score (L2 distance) per keyword hit
MAX_BOOST = 0.3  # max reduction from keyword hits

_DIAG_MAX_BYTES = 1_000_000


def _diag_clean(msg: str) -> str:
    """One redacted, single-line record (no forged lines, no secrets)."""
    text = " ".join(str(msg).replace("\r", " ").split("\n"))
    try:
        from neptune_memory.redact import redact_text
        text = redact_text(text)
    except Exception:
        pass
    return text.rstrip() + "\n"


# Clock-skew allowance between the stop hook's host (submitted_at) and the
# writer of the Resource (dcterms:created). Graph provenance is the real
# gate; the time check only rejects clearly older Resources.
MCA_CREATED_SKEW_SECONDS = 300


def _created_since(created, since, skew=MCA_CREATED_SKEW_SECONDS):
    """True when ISO time ``created`` is at or after ``since`` minus ``skew``
    seconds. Missing, unparsable or offset-less values fail closed."""
    from datetime import datetime as _dt, timedelta as _td
    try:
        c = _dt.fromisoformat(str(created).replace("Z", "+00:00"))
        s = _dt.fromisoformat(str(since).replace("Z", "+00:00"))
        if c.tzinfo is None or s.tzinfo is None:
            return False
        return c >= s - _td(seconds=skew)
    except (TypeError, ValueError):
        return False


def _generated_by_task_run(rid, task_id):
    """True when Resource ``rid`` was created by a session that ran
    ``task_id``: Resource -prov:wasGeneratedBy-> Interaction
    -dcterms:isPartOf-> Session -dcterms:isPartOf-> Task. The edges are
    written by the server for the calling session, so another agent's
    Resource does not qualify. Returns None when the check itself failed
    (graph error): the caller retries next turn instead of dropping."""
    try:
        from neptune_memory.graph import _query, _resolve_id
        from neptune_memory.vocab import PROV_GENERATED_BY, DCTERMS_IS_PART_OF
        rows = _query(
            f"MATCH (r {{id: $rid}})-[:`{PROV_GENERATED_BY}`]->(i)"
            f"-[:`{DCTERMS_IS_PART_OF}`]->(s)"
            f"-[:`{DCTERMS_IS_PART_OF}`]->(t {{id: $tid}}) "
            f"RETURN count(*) AS n",
            {"rid": _resolve_id(rid), "tid": _resolve_id(task_id)})
        return bool(rows) and int((rows[0] or {}).get("n") or 0) > 0
    except Exception:
        return None


def _reflection_from_this_run(res_json, rid, task_id, submitted_at):
    """Provenance gate 2: the cited reflection was created by a session of
    this critic task (graph provenance) and after its submission.
    True / False, or None when the provenance query failed (retry).

    Graph provenance is the authoritative gate. The time check only rejects
    a Resource clearly older than this submission (a named agent's session
    joins many tasks); it applies only when submitted_at is present, which
    every pending entry the stop hook writes has."""
    if submitted_at and not _created_since(res_json.get("created"), submitted_at):
        return False
    return _generated_by_task_run(rid, task_id)


def _report_stale_reflection(task_id, rid):
    """Telemetry + diag for a cited reflection that this task's run did not
    create (graph provenance or creation time)."""
    _diag(f"Hook: MCA skipped {rid}: not created by task {task_id}\n")
    try:
        from neptune_memory import telemetry as _t
        from neptune_memory.graph import _resolve_id
        _t.emit("MCAReflectionNotFromTask", 0, "error", error_type="other",
                component="hooks",
                properties={"task_id": task_id, "resource": _resolve_id(rid)})
    except Exception:
        pass


def _noncompliance_reason(outcome):
    """A fixed reason code for a non-compliant outcome (no content)."""
    if not isinstance(outcome, str) or not outcome.strip():
        return "empty"
    body = [ln for ln in outcome.splitlines()
            if ln.strip() and not ln.strip().startswith("MCA-ERROR:")]
    if len(body) > 1:
        return "multi_line"
    if body and body[0].strip().startswith("NOTHING"):
        return "nothing_with_text"
    return "bad_token"


def _critic_verdict(outcome, errors, compliant):
    """fire / nothing / error for MCACriticRun (no content)."""
    from neptune_memory.mca import parse_critic_outcome
    if not compliant:
        return "error"
    ids = parse_critic_outcome(outcome)[0]
    if ids:
        return "fire"
    return "error" if errors else "nothing"


def _report_critic_run(task_id, proc_id, outcome, errors, compliant,
                       submitted_at="", critics=None):
    """MCACriticRun: one structure-only record per finished critic task.
    critics: the critics this run
    covered, as the stop hook recorded them; absent (an entry from an older
    hook) falls back to the procedure's whole set. Never raises."""
    try:
        from neptune_memory import telemetry as _t
        from neptune_memory.global_procedures import MCA_PROCEDURE_CRITICS
        from datetime import datetime, timezone
        name = str(proc_id).rsplit("/", 1)[-1]
        # Pending keys are procedure ids (file name without .md).
        if not name.endswith(".md"):
            name = f"{name}.md"
        own = MCA_PROCEDURE_CRITICS.get(name, ())
        if isinstance(critics, list) and critics:
            # Only known names of this procedure: never free text. None
            # known (mapping changed since submission): the whole set.
            critics = [c for c in critics if c in own] or list(own)
        else:
            critics = list(own)
        verdict = _critic_verdict(outcome, errors, compliant)
        dur = 0
        if submitted_at:
            try:
                started = datetime.fromisoformat(
                    str(submitted_at).replace("Z", "+00:00"))
                dur = max(0, int((datetime.now(timezone.utc)
                                  - started).total_seconds() * 1000))
            except (ValueError, TypeError):
                dur = 0
        props = {"task_id": task_id, "procedure": proc_id,
                 "critic": ",".join(critics), "verdict": verdict}
        _t.emit("MCACriticRun", dur,
                "error" if verdict == "error" else "success",
                error_type="other" if verdict == "error" else None,
                component="hooks", properties=props)
    except Exception:
        pass


def _report_critic_outcome(task_id, proc_id, outcome, errors, compliant,
                           submitted_at="", critics=None):
    """Telemetry for a finished critic task: MCACriticRun, one
    MCACriticError record per MCA-ERROR line, and MCAOutcomeNonCompliant
    when the outcome breaks the contract
    (neptune_memory.mca.parse_critic_outcome). Never raises."""
    _report_critic_run(task_id, proc_id, outcome, errors, compliant,
                       submitted_at, critics)
    try:
        from neptune_memory import telemetry as _t
        # Structure only, never outcome text: the critic writes
        # it after reading conversation excerpts. The text goes to the local
        # diagnostics log.
        props = {"task_id": task_id, "procedure": proc_id,
                 "outcome_chars": len(outcome) if isinstance(outcome, str) else 0,
                 "error_count": len(errors)}
        for i, e in enumerate(errors):
            _t.emit("MCACriticError", 0, "error", error_type="other",
                    component="hooks", properties={**props, "error_index": i})
            _diag(f"Hook: MCA critic error ({task_id}): {e}\n")
        if not compliant:
            _t.emit("MCAOutcomeNonCompliant", 0, "error", error_type="other",
                    component="hooks",
                    properties={**props, "reason": _noncompliance_reason(outcome)})
            _diag(f"Hook: MCA outcome non-compliant ({task_id}): {outcome}\n")
    except Exception:
        pass


def _diag(msg: str) -> None:
    """Write a 'Hook: ...' diagnostic. Never raises, never blocks.

    In a kiro hook process (telemetry.mark_hook_process) stderr is injected
    into the agent's context (52d64cef), so diagnostics go to
    ~/.local/share/neptune-memory/hook-diagnostics.log instead: dir 0700 and
    not a symlink, file opened O_NOFOLLOW|O_NONBLOCK and fstat-checked as a
    regular file owned by us (as telemetry.py/audit.py do), redacted, one
    line per message, rotated to .1 past ~1 MB. Elsewhere (tests, CLI) the
    message goes to stderr as before.
    """
    import stat as _stat
    import sys as _s
    line = _diag_clean(msg)
    try:
        from neptune_memory import telemetry as _t
        in_hook = bool(getattr(_t, "_HOOK_PROCESS", False))
    except Exception:
        # Unknown: fail closed to the log file (stderr would reach the
        # agent's context if this is a hook).
        in_hook = True
    if not in_hook:
        _s.stderr.write(line)
        return
    try:
        d = os.path.join(os.path.expanduser("~"), ".local", "share",
                         "neptune-memory")
        # Every parent component, before makedirs can traverse it (a
        # symlink planted by another user under ~ would redirect the log).
        from neptune_memory.mca import _validate_path_no_symlink_parents
        _validate_path_no_symlink_parents(os.path.join(d, "x"))
        os.makedirs(d, mode=0o700, exist_ok=True)
        if os.path.islink(d):
            return
        dst = os.stat(d)
        if dst.st_uid != os.getuid():
            return
        if dst.st_mode & 0o077:
            os.chmod(d, 0o700)   # tighten a pre-existing looser directory
        p = os.path.join(d, "hook-diagnostics.log")
        try:
            if os.lstat(p).st_size > _DIAG_MAX_BYTES:
                os.replace(p, p + ".1")
        except FileNotFoundError:
            pass  # absent, or a concurrent hook rotated it first
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND
                     | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            st = os.fstat(fd)
            if not _stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                return
            os.write(fd, line.encode("utf-8", "replace"))
        finally:
            os.close(fd)
    except Exception:
        pass  # diagnostics never break a hook


def match_steering(prompt: str, scope_id: str | None, state: dict,
                   stats: dict, agent_ctx: dict | None = None) -> str | None:
    """Match prompt against steering rules, return JSON or None.

    Mutates state["last_fired"] in place. Caller owns file I/O.

    Args:
        prompt: The user's prompt text (may include context entries)
        scope_id: Current scope ID (self + ancestor scopes via walk-up)
        state: Shared state dict (hook owns load/save). Must have "turn" key.
        stats: Dict to receive telemetry counters (mutated in place):
            candidates: int — rules that passed threshold
            cooldown_skips: int — rules suppressed by cooldown
            fired: int — rules that actually fired
        agent_ctx: Ephemeral agent context (not persisted). Keys:
            iri: str — agent's SoftwareAgent IRI in the graph
            name: str — NEPTUNE_MEMORY_AGENT env var value
            dir: str — agent's neptune-memory directory on disk
            cwd: str — agent's working directory
            episode_storage: str — "local" | "graph" | "both"

    Returns:
        JSON string with steering matches, or None if no matches.
    """
    # Initialize stats so early returns report zeros, not empty dict
    stats["candidates"] = 0
    stats["cooldown_skips"] = 0
    stats["fired"] = 0

    results = []  # accumulates both steering rules and MCA injections

    # --- Prompt-matched steering rules (graph-dependent) ---
    try:
        results.extend(_match_steering_rules(prompt, scope_id, state, stats))
    except Exception as e:
        stats["steering_error"] = repr(e)
        import sys as _sys
        _diag(f"Hook: steering rule match failed: {e!r}")

    # --- MCA injection (may be file-based, no graph needed) ---
    # Gated like every other MCA path (mca.mca_gate): off by default, off
    # on an invalid config.yaml.
    try:
        from neptune_memory.mca import mca_gate
        if mca_gate()[0]:
            mca_results = _mca_inject(agent_ctx)
            if mca_results:
                results.extend(mca_results)
    except Exception as mca_err:
        stats["mca_error"] = repr(mca_err)
        import sys as _sys
        _diag(f"Hook: MCA injection failed: {mca_err!r}")

    if not results:
        return None
    return json.dumps({"steering": results})


def _steering_candidates(text: str, scope_id: str | None) -> list[dict]:
    """The one steering match used for prompts and agent output: steering
    rules in scope (self + ancestors), vector top-K, keyword boost, then
    ``STEERING_THRESHOLD``. Returns rows ``{id, score, title, action}``
    sorted best first; [] when no rule is in scope or none passes.
    """
    from neptune_memory.graph import _embed, _query, _resolve_scope_ancestors
    from neptune_memory.vocab import (
        DCTERMS_SUBJECT, DCTERMS_DESC, DCTERMS_IS_PART_OF, DCTERMS_TITLE,
        SKOS_CONCEPT, SKOS_PREF_LABEL,
    )

    # 1. Get IDs of Resources tagged "steering" in scope (self + ancestors)
    steering_ids = _get_steering_ids(scope_id, _query, _resolve_scope_ancestors,
                                     DCTERMS_SUBJECT, DCTERMS_IS_PART_OF,
                                     SKOS_CONCEPT, SKOS_PREF_LABEL)
    if not steering_ids:
        return []

    # 2. Embed text and vector search with ID push-down filter. The
    # embedding input is bounded; keep BOTH ends of a long text (critical
    # items are often last in agent output), never just the first part.
    from neptune_memory.mca import steering_query_text
    emb = _embed(steering_query_text(text), purpose="query")
    emb_str = "[" + ",".join(str(x) for x in emb) + "]"
    id_list = json.dumps(list(steering_ids))
    vf = f'{{in:{{property: "id", value: {id_list}}}}}'
    try:
        rows = _query(
            f"CALL neptune.algo.vectors.topK.byEmbedding("
            f"{{embedding: {emb_str}, topK: {len(steering_ids)}, vertexFilter: {vf}}}) "
            f"YIELD node, score "
            f"RETURN node.id AS id, score, "
            f"node.`{DCTERMS_TITLE}` AS title, "
            f"node.`{DCTERMS_DESC}` AS action",
            {})
    except Exception as exc:
        # Fallback: old API without vertexFilter (local container / older Neptune)
        if "topK.byEmbedding" not in str(exc) and "vertexFilter" not in str(exc):
            raise
        rows = _query(
            f"CALL neptune.algo.vectors.topKByEmbedding({emb_str}, {{topK: {len(steering_ids)}}}) "
            f"YIELD node, score "
            f"WHERE node.id IN $id_list "
            f"RETURN node.id AS id, score, "
            f"node.`{DCTERMS_TITLE}` AS title, "
            f"node.`{DCTERMS_DESC}` AS action",
            {"id_list": list(steering_ids)})

    # 3. Keyword boost BEFORE threshold — short prompts produce high L2
    #    distances even for correct matches; keyword overlap rescues them.
    #    MAX_BOOST caps the rescue window at [THRESHOLD, THRESHOLD+MAX_BOOST].
    text_lower = text.lower()
    for r in rows:
        if not r.get("id"):
            continue
        title = (r.get("title") or "").lower()
        words = [w for w in re.split(r'[,\s]+', title) if len(w) >= 4]
        hits = sum(1 for w in words if re.search(r'\b' + re.escape(w) + r'\b', text_lower))
        r["score"] = max(0.0, r["score"] - min(hits * KEYWORD_BOOST, MAX_BOOST))

    # 4. Filter by threshold (L2: lower = closer, after keyword boost),
    #    then sort by post-boost score so best matches come first.
    candidates = [r for r in rows
                  if r.get("id") and r["score"] <= STEERING_THRESHOLD]
    candidates.sort(key=lambda c: c["score"])
    return candidates


def _match_steering_rules(prompt: str, scope_id: str | None,
                          state: dict, stats: dict) -> list[dict]:
    """Prompt-matched steering rules. Graph-dependent.

    Returns list of result dicts, or [] if no matches.
    """
    if not prompt or not prompt.strip():
        return []

    # Extract just the user message if context structure is present
    if "--- USER MESSAGE BEGIN ---" in prompt:
        parts = prompt.split("--- USER MESSAGE BEGIN ---", 1)
        if len(parts) > 1:
            user_part = parts[1].split("--- USER MESSAGE END ---", 1)[0]
            prompt = user_part.strip()
    if not prompt:
        return []

    current_turn = state.get("turn", 1)

    candidates = _steering_candidates(prompt, scope_id)
    if not candidates:
        return []

    # 5. Turn-based dedup (mutates state["last_fired"] in place)
    last_fired = state.setdefault("last_fired", {})
    results = []
    cooldown_skips = 0
    for c in candidates:
        rid = c["id"].rsplit("/", 1)[-1] if "/" in c["id"] else c["id"]
        last_turn = last_fired.get(rid, -COOLDOWN_TURNS)  # never-fired = always eligible
        if (current_turn - last_turn) < COOLDOWN_TURNS:
            cooldown_skips += 1
            continue
        results.append({
            "rule": rid,
            "title": c.get("title", ""),
            "score": round(c["score"], 3),
            "action": c.get("action", ""),
        })
        last_fired[rid] = current_turn

    stats["candidates"] = len(candidates)
    stats["cooldown_skips"] = cooldown_skips
    stats["fired"] = len(results)

    return results


def rollback_uninjected_cooldowns(last_fired: dict, current_turn: int,
                                  rules: list, injected_rule_ids: set,
                                  keep: set = frozenset()) -> None:
    """Undo cooldown advances for prompt-matched rules that were not
    injected. Mutates ``last_fired`` in place.

    With no injected ids (parse failure / no lines built), every entry
    advanced this turn is rolled back EXCEPT ``keep`` — the output-matched
    rules the start hook already injected and committed this turn.
    """
    if not injected_rule_ids:
        for rid, turn in list(last_fired.items()):
            if turn == current_turn and rid not in keep:
                del last_fired[rid]
        return
    for r in rules:
        rid = r.get("rule", "") if isinstance(r, dict) else ""
        if rid and rid not in injected_rule_ids and rid not in keep:
            last_fired.pop(rid, None)


OUTPUT_PENDING_FILENAME = "output-steering-pending.json"


def match_steering_output(agent_response: str, scope_id: str | None,
                          pending_file: str, *, turn: int = 0,
                          last_fired: dict | None = None,
                          stats: dict | None = None) -> list[dict]:
    """Match agent output against steering rules.

    Same vector match, keyword boost, ``STEERING_THRESHOLD`` and per-rule
    ``COOLDOWN_TURNS`` as prompt-matched rules (designs/self-steering-rules.md
    § Output-Matched Rules). ``last_fired`` is read, never written: the start
    hook owns steering-state.json and records output fires when it injects
    them. Writes fired rules to ``pending_file`` for the next turn's start
    hook, or removes a stale pending file when nothing fires.

    Returns the fired rules (empty list when none).
    """
    if stats is None:
        stats = {}
    stats.setdefault("cooldown_skips", 0)
    from neptune_memory.mca import safe_delete, safe_write

    if not agent_response or not agent_response.strip():
        safe_delete(pending_file)   # nothing fires: clear a stale file
        return []

    # _embed applies the Titan input limit; no separate output length.
    rows = _steering_candidates(agent_response, scope_id)

    last_fired = last_fired if isinstance(last_fired, dict) else {}
    candidates = []
    for r in rows:
        rid = r["id"].rsplit("/", 1)[-1]
        last = last_fired.get(rid, -COOLDOWN_TURNS)
        if not isinstance(last, int) or (turn - last) >= COOLDOWN_TURNS:
            candidates.append(r)
        else:
            stats["cooldown_skips"] += 1
    # The consumer drops empty actions; filter here so the pending file,
    # telemetry and cooldown all agree.
    candidates = [c for c in candidates if (c.get("action") or "").strip()]
    if not candidates:
        safe_delete(pending_file)
        return []

    fired = [{
        "rule": c["id"].rsplit("/", 1)[-1],
        "title": c.get("title") or "",
        "score": round(c["score"], 3),
        "action": c.get("action") or "",
        "source": "output",
    } for c in candidates]
    safe_write(pending_file, json.dumps(fired))
    return fired


def run_output_steering(agent_dir: str, scope_id: str | None,
                        agent_response: str, *, cfg: dict | None = None) -> dict:
    """Stop-hook entry point: gate, match, write. Never raises ConfigError.

    Reads the turn counter and ``last_fired`` from ``steering-state.json``
    READ-ONLY — the start hook is that file's single owner.

    Returns ``{"outcome": disabled|config_error|no_match|fired,
    "turn": int, "fired": int, "rules": [ids], "cooldown_skips": int}``.
    """
    result = {"outcome": "disabled", "turn": 0, "fired": 0, "rules": [],
              "cooldown_skips": 0}
    if cfg is None:
        try:
            from neptune_memory.config import get_output_steering_config
            cfg = get_output_steering_config()
        except Exception as e:
            import sys
            _diag(f"Hook: output steering disabled — config unreadable: {e}")
            result["outcome"] = "config_error"   # fail closed
            return result
    if not cfg.get("enabled", False):
        return result
    state = _safe_read_json(os.path.join(agent_dir, "steering-state.json"))
    turn = state.get("turn", 0) if isinstance(state, dict) else 0
    result["turn"] = turn if isinstance(turn, int) else 0
    last_fired = state.get("last_fired", {}) if isinstance(state, dict) else {}
    stats: dict = {}
    fired = match_steering_output(
        agent_response, scope_id,
        os.path.join(agent_dir, OUTPUT_PENDING_FILENAME),
        turn=result["turn"], last_fired=last_fired, stats=stats)
    result["cooldown_skips"] = stats.get("cooldown_skips", 0)
    result["outcome"] = "fired" if fired else "no_match"
    result["fired"] = len(fired)
    result["rules"] = [f["rule"] for f in fired]
    return result


def consume_output_steering(agent_dir: str) -> list[dict]:
    """Start-hook entry point: read and delete the pending file (one-shot).

    Returns ``[{"rule": id, "action": text}]`` for well-formed entries.
    A symlinked or foreign-owned file is refused and left in place
    (``safe_read`` returns None); a malformed file is deleted so it cannot
    error on every turn.
    """
    import sys
    from neptune_memory.mca import safe_delete, safe_read
    pending_file = os.path.join(agent_dir, OUTPUT_PENDING_FILENAME)
    try:
        raw = safe_read(pending_file)
    except FileNotFoundError:
        return []
    except OSError as e:
        _diag(f"Hook: output steering read refused: {e}")
        return []
    if raw is None:
        _diag("Hook: output steering file refused (symlink/owner/type)")
        return []
    safe_delete(pending_file)
    try:
        entries = json.loads(raw) if raw.strip() else []
    except (json.JSONDecodeError, ValueError) as e:
        _diag(f"Hook: output steering file malformed, discarded: {e}")
        return []
    if not isinstance(entries, list):
        return []
    out = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        rule, action = e.get("rule"), e.get("action")
        if isinstance(rule, str) and rule and isinstance(action, str) and action.strip():
            out.append({"rule": rule, "action": " ".join(action.split())})
    return out


# Code constants, not config (mca-epoch2-deployment-design.md §9.3): cadence
# is unresolved and should be decided from live data before it is published.
# Cadence is counted in turns, never wall-clock time: a procedure is submitted when it is not pending and at least
# MCA_MIN_TURNS_BETWEEN turns have passed since its last submission in this
# conversation. 2 = the median number of turns per 600 s of the stop hooks'
# telemetry (2026-10-11..11-04), the old 600 s cooldown's cadence.
MCA_MIN_TURNS_BETWEEN = 2
MCA_TIMEOUT_SECONDS = 3600   # wall-clock seconds before a pending task is cancelled
MAX_MCA_INJECT_CHARS = 4000  # safety cap; length is shaped by MCACriticProc
MCA_INJECTED_CAP = 500       # mca_injected moving window (§5.3)

# Default tempo — config.yaml mca.enabled, then the legacy
# ~/.neptune-memory/.mca-tempo.json (which may still set min_turns_between).
_MCA_TEMPO_DEFAULTS = {
    "min_turns_between": MCA_MIN_TURNS_BETWEEN,  # >= 1; the only cadence gate
    "enabled": False,         # off by default (unpublished; config.py)
}

# Retired tempo keys: accepted in .mca-tempo.json and ignored, with one
# diagnostic per process (the wall-clock cooldown).
_MCA_RETIRED_TEMPO_KEYS = ("cooldown_seconds",)
_mca_retired_warned: set = set()

# Legacy path — kept for backward compatibility with existing deployments
_MCA_TEMPO_PATH = os.path.join(
    os.path.expanduser("~"), ".neptune-memory", ".mca-tempo.json")


def _read_mca_tempo(cfg: dict | None = None) -> dict:
    """Read MCA tempo config.

    Resolution order (later overrides earlier):
    1. Built-in defaults (_MCA_TEMPO_DEFAULTS)
    2. config.yaml [mca] section (canonical)
    3. ~/.neptune-memory/.mca-tempo.json (legacy override)

    Re-read on every stop-hook invocation so changes take effect
    without restart.

    config.yaml sets only ``mca.enabled`` here (§9.2).

    Legacy .mca-tempo.json still works:
        {"min_turns_between": 5}
    Its ``enabled`` key is ignored, and so is ``cooldown_seconds`` (retired:
    no wall-clock cadence,; one diagnostic per process). A
    min_turns_between below 1 is rejected (the default is used).
    """
    result = dict(_MCA_TEMPO_DEFAULTS)

    # Layer 1: config.yaml [mca] section. Callers pass the dict mca_gate()
    # already validated so a hook run reads config.yaml once.
    try:
        if cfg is None:
            from neptune_memory.config import get_mca_config
            cfg = get_mca_config()
        # Only `enabled` comes from config.yaml; cadence keys are code
        # constants (§9.3), so retired keys left in a file are ignored.
        if isinstance(cfg.get("enabled"), bool):
            result["enabled"] = cfg["enabled"]
    except Exception:
        pass  # config.py not available or broken — use defaults

    # Layer 2: .mca-tempo.json (legacy cadence override). Its `enabled`
    # key is ignored: config.yaml mca.enabled is the only switch (§9.4).
    raw = _safe_read_json(_MCA_TEMPO_PATH)
    if isinstance(raw, dict):
        for key in _MCA_RETIRED_TEMPO_KEYS:
            if key in raw and key not in _mca_retired_warned:
                _mca_retired_warned.add(key)
                _diag(f"Hook: MCA tempo key '{key}' is retired and ignored "
                      f"(cadence is min_turns_between turns)")
        for key in _MCA_TEMPO_DEFAULTS:
            if key == "enabled":
                continue
            if key in raw:
                val = raw[key]
                expected = type(_MCA_TEMPO_DEFAULTS[key])
                # bool is an int subclass: reject it for numeric keys (§6.2a);
                # a turn gate below 1 would not gate.
                if isinstance(val, expected) and not (
                        expected is int and isinstance(val, bool)) and not (
                        key == "min_turns_between" and val < 1):
                    result[key] = val
                else:
                    _diag(f"Hook: MCA tempo key '{key}' is {val!r} "
                          f"({type(val).__name__}), expected {expected.__name__}"
                          f"{' >= 1' if key == 'min_turns_between' else ''} "
                          f"— using default {_MCA_TEMPO_DEFAULTS[key]}")
    return result


def _safe_read_json(path):
    """Read JSON file with O_NOFOLLOW + fstat validation (CN-034)."""
    import stat as _stat_mod
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        st = os.fstat(fd)
        if not _stat_mod.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            os.close(fd)
            return {}
        with os.fdopen(fd, "r") as f:
            return json.load(f)
    except (OSError, ValueError, json.JSONDecodeError):
        return {}


def _save_mca_state(path, state):
    """Atomic save of MCA state to its own file (separate from steering
    state). Returns True when the file was written."""
    if not path:
        return False
    try:
        import tempfile as _tf
        fd, tmp = _tf.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(state, f)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
            return True
        except Exception:
            try: os.unlink(tmp)
            except OSError: pass
            raise
    except Exception as save_err:
        import sys as _sys
        _diag(f"Hook: MCA state save failed: {save_err!r}\n")
        return False


def _resource_body(res_json: dict) -> str:
    """Body text from a ResourceGet(include_content=True) response.

    Unversioned Resources (every fresh MCA reflection) carry it as
    ``content``; versioned ones as ``version.body`` (server.py ResourceGet).
    """
    body = res_json.get("content")
    if not body:
        ver = res_json.get("version")
        body = ver.get("body") if isinstance(ver, dict) else None
    return body if isinstance(body, str) else ""


# Injection prefix per critic tag (mca-epoch2-deployment-design.md §9.2).
# Keys are lowercase: the server normalizes tag labels on write
# (server._resolve_tags lowercases), so a Resource created with "mca-P" reads
# back as "mca-p". Compare via _norm_tag.
MCA_CRITIC_PREFIX = {"mca-p": "[domain expert]", "mca-f": "[formal spec]",
                     "mca-i": "[ibis connections]"}
# Tags that mark a Resource as an MCA reflection (MCACriticProc writes
# mca-injection plus one critic tag); anything else is never injected.
MCA_REFLECTION_TAGS = frozenset({"mca-injection", *MCA_CRITIC_PREFIX})


def _norm_tag(tag) -> str:
    """Same normalization as server._resolve_tags."""
    return str(tag).lower().strip().replace(" ", "-")


def _mca_condition_title(tags: list | None) -> str:
    """Derive MCA injection title from Resource tags.

    §4.2: Resources are tagged mca-P, mca-F, or mca-I by the
    MCACriticProc. Map to a human-readable title with the condition
    prefix so the agent (and formatting layer) can identify the source
    condition.

    Returns:
        "MCA reflection [domain expert]", "MCA reflection [formal spec]",
        "MCA reflection [ibis connections]", or "MCA reflection" (no
        condition tag). Names per mca-epoch2-deployment-design.md §9.2.
    """
    if not tags:
        return "MCA reflection"
    for tag in tags:
        t = _norm_tag(tag)
        if t in MCA_CRITIC_PREFIX:
            return f"MCA reflection {MCA_CRITIC_PREFIX[t]}"
    return "MCA reflection"


def update_mca_state(path, change):
    """Apply change(state), which edits the dict in place, to what
    mca-state.json holds now, and save it, all under the state folder's lock
    (neptune_memory.prompt_file.locked).

    The prompt hook and the Stop both change this file, and they can run at
    the same time: Claude Code runs the prompt hook for a message sent while a
    turn runs, and the sessions of one project share the folder (kiro-cli
    and Claude Code too, when their hooks run with the same
    NEPTUNE_MEMORY_AGENT). A copy read
    earlier and saved whole loses what the other hook wrote in the meantime,
    so each hook applies only its own change to the file as it is now. The
    lock is held for the read and the write only, not for graph calls. A
    change can also decide on what the file holds now: the Stop takes a
    procedure that way before it submits a task for it, so two Stops of one
    folder that end at the same moment submit one task. When another process
    holds the lock too long, nothing is changed or saved (locked's
    skip_if_busy): without the lock this save could undo the holder's.
    Returns True when the file was written."""
    if not path:
        return False
    from neptune_memory import prompt_file
    try:
        with prompt_file.locked(os.path.dirname(path), skip_if_busy=True):
            state = _safe_read_json(path)
            if not isinstance(state, dict):
                state = {}
            change(state)
            return _save_mca_state(path, state)
    except prompt_file.LockBusy:
        return False


def _record_mca_poll(path, pending_before, completed, fetched, reported=()):
    """Save a poll of the MCA tasks (see update_mca_state): remove the pending
    entries it ended, and mark the ones whose outcome it reported
    (outcome_reported), unless a Stop has put another task in one since; add
    the reflections it fetched to mca_injected, keeping the newest
    MCA_INJECTED_CAP."""
    def same(entry, seen):  # the entry the poll read, not a newer task's
        if isinstance(entry, dict) and isinstance(seen, dict):
            return entry.get("task_id") == seen.get("task_id")
        return entry is not None and entry == seen  # a corrupt entry

    def change(state):
        pending = state.get("mca_pending")
        pending = pending if isinstance(pending, dict) else {}
        for proc_id in reported:
            entry = pending.get(proc_id)
            if isinstance(entry, dict) and same(entry, pending_before.get(proc_id)):
                entry["outcome_reported"] = True
        for proc_id in completed:
            if same(pending.get(proc_id), pending_before.get(proc_id)):
                del pending[proc_id]
        state["mca_pending"] = pending
        injected = state.get("mca_injected")
        injected = injected if isinstance(injected, list) else []
        injected = injected + [r for r in fetched if r not in injected]
        state["mca_injected"] = injected[-MCA_INJECTED_CAP:]
    update_mca_state(path, change)


def _mca_inject(agent_ctx: dict | None) -> list[dict]:
    """Check for pending MCA injections and return results.

    Two paths:
    1. Task-based: poll pending MCA tasks (submitted by stop hook).
       Multiple procedures can be pending simultaneously. Each is
       polled independently. Wall-clock timeout triggers TaskCancel.
       mca-state.json is in the project folder, so only tasks titled
       "MCA: " (the stop hook's title) are acted on.
    2. File-drop queue: read mca-injection.md from agent_dir, only with
       NEPTUNE_MEMORY_MCA_FILE_DROP=1. Testing primitive for manual
       injection without graph Resources; opt-in because a cloned
       repository could ship the file in its project folder.

    With agent_ctx["defer_mca_commit"] set, nothing is recorded here: the
    caller gets agent_ctx["mca_commit"] and calls it with the ids of the MCA
    lines it printed (not of the rule lines: see "kind" below). Only those
    reflections are recorded as delivered; the others are offered again on
    the next turn.

    Returns list of result dicts in the steering JSON format, with
    "kind": "mca". A reflection's id is a Resource id, as a rule's is, and an
    MCA task's outcome can name a steering rule the task made, so one id can
    be on a rule line and on a reflection line; the kind tells them apart:
        [{"rule": "R-...", "title": "...", "score": 0, "action": "...",
          "kind": "mca"}]
    """
    if not agent_ctx:
        return []

    import time as _time
    from datetime import datetime as _dt
    from neptune_memory.server import ResourceGet, TaskGet, TaskCancel

    results = []
    defer = bool(agent_ctx.get("defer_mca_commit"))
    held = {}            # reflection id -> the procedure whose task gave it
    state_changed = False
    file_read = None     # (st_dev, st_ino, had content) of the file drop read

    # Path 1: Task-based MCA reflection (§3b two-hook cooperation)
    agent_dir = agent_ctx.get("dir")
    mca_state = {}
    mca_state_file = None
    if agent_dir:
        mca_state_file = os.path.join(agent_dir, "mca-state.json")
        # Known limit (not seen in use): this read takes no lock, and a
        # reflection is recorded as delivered only later: after the graph
        # calls below, or, with defer_mca_commit, once it is printed. So two
        # sessions of one folder whose prompt hooks run at the same moment
        # can both show the same reflection.
        mca_state = _safe_read_json(mca_state_file)

    mca_pending = mca_state.get("mca_pending", {}) if isinstance(mca_state, dict) else {}
    if not isinstance(mca_pending, dict):
        mca_pending = {}  # corrupt state — treat as nothing pending
    pending_before = dict(mca_pending)
    completed_procs = []  # the procedures whose pending entry this poll ends
    reported = []         # the procedures whose task outcome it reported
    fetched = []          # the reflections it handled, for mca_injected
    if mca_pending:
        now_ts = _time.time()

        for proc_id, entry in list(mca_pending.items()):
            if not isinstance(entry, dict):
                completed_procs.append(proc_id)
                state_changed = True
                continue
            task_id = entry.get("task_id", "")
            submitted_at = entry.get("submitted_at", "")
            if not task_id:
                completed_procs.append(proc_id)
                state_changed = True
                continue

            try:
                task_json = json.loads(TaskGet(task_id=task_id, mode="status"))
                task = task_json.get("task", {})
                status = task.get("status", "")

                if task and not str(task.get("title") or "").startswith("MCA: "):
                    _diag(
                        f"Hook: MCA pending task {task_id} ({proc_id}) is not "
                        f"an MCA task — dropped\n")
                    completed_procs.append(proc_id)
                    state_changed = True

                elif status == "done":
                    outcome = task.get("outcome") or ""
                    if not isinstance(outcome, str):
                        outcome = ""
                    from neptune_memory.mca import parse_critic_outcome
                    resource_ids, _crit_errs, _compliant = \
                        parse_critic_outcome(outcome)
                    # Once per task: a done task stays pending while a
                    # ResourceGet retries, and is re-polled every turn.
                    if not entry.get("outcome_reported"):
                        _report_critic_outcome(
                            task_id, entry.get("procedure_uri") or proc_id, outcome,
                            _crit_errs, _compliant, submitted_at,
                            entry.get("critics"))
                        entry["outcome_reported"] = True
                        reported.append(proc_id)
                        state_changed = True
                    _prev = mca_state.get("mca_injected", [])
                    if not isinstance(_prev, list):
                        _prev = []
                        mca_state["mca_injected"] = []
                    prev_injected = set(_prev)
                    injected = set(prev_injected)
                    _n_results = len(results)
                    for rid in resource_ids:
                        if rid in injected:
                            continue
                        try:
                            res_json = json.loads(ResourceGet(
                                resource_id=rid, include_content=True))
                            _tags = [t for t in (res_json.get("tags") or [])
                                     if isinstance(t, str)]
                            # Provenance gate: inject only MCA reflections,
                            # never an arbitrary Resource an outcome cites.
                            if not ({_norm_tag(t) for t in _tags}
                                    & MCA_REFLECTION_TAGS):
                                injected.add(rid)
                                fetched.append(rid)
                                _diag(
                                    f"Hook: MCA skipped {rid}: not tagged "
                                    f"as an MCA reflection\n")
                                continue
                            # Provenance gate 2: created by a session of this
                            # task (prov:wasGeneratedBy chain) after it was
                            # submitted; any other tagged Resource cited by
                            # the outcome is dropped.
                            _prov = _reflection_from_this_run(
                                res_json, rid, task_id, submitted_at)
                            if _prov is None:
                                # Transient check error: not marked fetched,
                                # so the entry stays pending and retries
                                # (bounded by MCA_TIMEOUT_SECONDS).
                                _diag(f"Hook: MCA provenance check for {rid} "
                                      f"failed; retrying next turn\n")
                                continue
                            if not _prov:
                                injected.add(rid)
                                fetched.append(rid)
                                _report_stale_reflection(task_id, rid)
                                continue
                            content = (_resource_body(res_json)
                                       or res_json.get("summary")
                                       or res_json.get("title", ""))
                            # Always mark as fetched — empty content is a
                            # legitimate outcome, not a reason to retry
                            # forever.
                            injected.add(rid)
                            fetched.append(rid)
                            if content:
                                if len(content) > MAX_MCA_INJECT_CHARS:
                                    content = content[:MAX_MCA_INJECT_CHARS] + "…"
                                # Derive condition prefix from Resource tags
                                # (§9.2: mca-P → [domain expert],
                                #  mca-F → [formal spec], mca-I → [ibis connections])
                                title = _mca_condition_title(_tags)
                                # Prefix the action with the condition tag
                                # so agents see it in the STEERING block
                                # (DD2: "- R-xxx: [domain expert] content")
                                prefix = ""
                                for t in map(_norm_tag, _tags):
                                    if t in MCA_CRITIC_PREFIX:
                                        prefix = MCA_CRITIC_PREFIX[t] + " "
                                        break
                                results.append({
                                    "rule": rid,
                                    "title": title,
                                    "score": 0,
                                    "action": f"{prefix}{content}",
                                    "kind": "mca",
                                })
                                held[rid] = proc_id
                        except Exception as rg_err:
                            _diag(
                                f"Hook: MCA ResourceGet({rid}) failed: "
                                f"{rg_err!r}\n")
                    # Bounded moving window (§5.3): keep the
                    # newest MCA_INJECTED_CAP ids, preserving prior order.
                    ordered = [r for r in mca_state.get("mca_injected", [])
                               if r in injected]
                    ordered += [r for r in resource_ids
                                if r in injected and r not in prev_injected
                                and r not in ordered]
                    mca_state["mca_injected"] = ordered[-MCA_INJECTED_CAP:]
                    # Only clear pending if all resources were fetched
                    # (transient ResourceGet failure → retry next turn)
                    all_fetched = all(rid in injected for rid in resource_ids)
                    # Delivered = actually added to the block; ids marked
                    # fetched but gated out or empty are not "injected".
                    delivered = len(results) - _n_results
                    if delivered > 0:
                        _diag(
                            f"Hook: MCA injected {delivered} reflection(s) "
                            f"from {proc_id} task {task_id}\n")
                    elif resource_ids:
                        _diag(
                            f"Hook: MCA done task {task_id} ({proc_id}) "
                            f"yielded no content (IDs: {resource_ids})\n")
                    if all_fetched or not resource_ids:
                        completed_procs.append(proc_id)
                    elif submitted_at:
                        # Wall-clock timeout for done tasks with unfetched
                        # resources — don't retry forever if ResourceGet
                        # keeps failing (same timeout as active/backlog).
                        try:
                            sub_ts = _dt.fromisoformat(
                                submitted_at.replace("Z", "+00:00")
                            ).timestamp()
                            if now_ts - sub_ts > MCA_TIMEOUT_SECONDS:
                                _diag(
                                    f"Hook: MCA done task {task_id} "
                                    f"({proc_id}) timed out — clearing\n")
                                completed_procs.append(proc_id)
                        except (ValueError, OSError):
                            pass
                    state_changed = True

                elif status in ("failed", "blocked", "superseded"):
                    _diag(
                        f"Hook: MCA task {task_id} ({proc_id}) "
                        f"terminal: {status}\n")
                    completed_procs.append(proc_id)
                    state_changed = True

                else:
                    # active or backlog — check wall-clock timeout
                    if submitted_at:
                        try:
                            sub_ts = _dt.fromisoformat(
                                submitted_at.replace("Z", "+00:00")
                            ).timestamp()
                            if now_ts - sub_ts > MCA_TIMEOUT_SECONDS:
                                _diag(
                                    f"Hook: MCA task {task_id} ({proc_id}) "
                                    f"timed out — cancelling\n")
                                try:
                                    TaskCancel(task_id=task_id)
                                except Exception:
                                    pass
                                completed_procs.append(proc_id)
                                state_changed = True
                        except (ValueError, OSError):
                            pass

            except Exception as poll_err:
                _diag(
                    f"Hook: MCA poll {task_id} ({proc_id}) failed: "
                    f"{poll_err!r}\n")

        # Remove completed entries
        for proc_id in completed_procs:
            mca_pending.pop(proc_id, None)
        if state_changed and not defer:
            _record_mca_poll(mca_state_file, pending_before, completed_procs,
                             fetched, reported)

    # Path 2: File-drop queue (testing fallback, opt-in)
    mca_file = os.path.join(agent_dir, "mca-injection.md") if agent_dir else None
    if mca_file and os.environ.get("NEPTUNE_MEMORY_MCA_FILE_DROP") == "1":
        fd = -1
        try:
            fd = os.open(mca_file, os.O_RDONLY | os.O_NOFOLLOW)
            # CN-034: fstat — verify regular file owned by us
            st = os.fstat(fd)
            import stat as stat_mod
            if not stat_mod.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                raise OSError("not a regular file or wrong owner")
            with os.fdopen(fd, "r") as f:
                fd = -1  # fdopen now owns the fd
                content = f.read(MAX_MCA_INJECT_CHARS + 1).strip()
            if content:
                if len(content) > MAX_MCA_INJECT_CHARS:
                    content = content[:MAX_MCA_INJECT_CHARS] + "…"
                results.append({
                    "rule": "MCA-file",
                    "title": "MCA file-drop injection",
                    "score": 0,
                    "action": content,
                    "kind": "mca",
                })
            if defer:
                file_read = (st.st_dev, st.st_ino, bool(content))
            else:
                os.replace(mca_file, mca_file + ".injected")
        except (OSError, ValueError):
            pass
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    if defer:
        def commit(shown):
            """Record as delivered the reflections whose id is in shown (the
            ids of the MCA lines printed)."""
            # A reflection left out is fetched again next turn: its procedure
            # stays pending, and it is not recorded as injected.
            cut = {rid for rid in held if rid not in shown}
            again = {held[rid] for rid in cut}
            if state_changed:
                _record_mca_poll(mca_state_file, pending_before,
                                 [p for p in completed_procs if p not in again],
                                 [r for r in fetched if r not in cut], reported)
            if file_read and ("MCA-file" in shown or not file_read[2]):
                try:  # only the file that was read (not one dropped since)
                    now = os.stat(mca_file, follow_symlinks=False)
                    if (now.st_dev, now.st_ino) == file_read[:2]:
                        os.replace(mca_file, mca_file + ".injected")
                except OSError:
                    pass
        agent_ctx["mca_commit"] = commit

    return results


def _get_steering_ids(scope_id, _query, _resolve_scope_ancestors,
                      DCTERMS_SUBJECT, DCTERMS_IS_PART_OF,
                      SKOS_CONCEPT, SKOS_PREF_LABEL) -> set:
    """Get id property values of Resources tagged 'steering' in scope (self + ancestors).

    Returns id values (IRIs) suitable for vertexFilter {in: {property: "id", ...}}.
    """
    from neptune_memory.vocab import MEMORY_STATUS, STATUS_DEPRECATED

    # Get all nodes tagged "steering". An absent status edge is active
    # (architecture skill); only a deprecated rule is left out, here, before
    # the vector top-K, so it takes no slot and is never injected.
    tagged = _query(
        f"MATCH (n)-[:`{DCTERMS_SUBJECT}`]->(c:`{SKOS_CONCEPT}` "
        f"{{`{SKOS_PREF_LABEL}`: 'steering'}}) "
        f"WHERE NOT (n)-[:`{MEMORY_STATUS}`]->({{id: '{STATUS_DEPRECATED}'}}) "
        f"RETURN n.id AS id",
        {})

    if not tagged:
        return set()

    tagged_ids = {r["id"] for r in tagged if r.get("id")}

    # If no scope, return all steering-tagged
    if not scope_id:
        return tagged_ids

    # Walk up scope hierarchy (reuses graph._resolve_scope_ancestors)
    try:
        ancestor_scopes = _resolve_scope_ancestors(scope_id)
    except Exception as exc:
        import sys
        _diag(f"Hook: _get_steering_ids scope walk failed: {exc}")
        return set()

    # Filter to resources in any ancestor scope
    scoped = _query(
        f"MATCH (n)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
        f"WHERE s.id IN $scope_ids "
        f"RETURN DISTINCT n.id AS id",
        {"scope_ids": list(ancestor_scopes)})

    scoped_ids = {r["id"] for r in scoped if r.get("id")}

    return tagged_ids & scoped_ids
