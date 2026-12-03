# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""registry-list — the source registry read, per project. Fail-closed.

``registry-list`` is the scope-isolation fix. The shared procedure's read is
``MATCH (n:SourceRegistration) RETURN ...`` with no scope filter, which is
latent only because all 12 live registrations sit in one project: the moment a
second project exists, its nightly run enumerates the first project's sources
and CAS-advances the first project's watermarks. Every read here walks
``skos:narrower`` down from the project scope and takes only the registry nodes
that hang off that subtree.

Discovery (the retired ``sources-discover``) is the attended interview's own
work now: enumerating candidate roots with the user, with ambient auth state
from ``preflight``'s checks. Registering a source, and above all enabling one,
is a trust decision made by a human.

@module neptune_memory.bootstrap_engine.sources
"""

from __future__ import annotations

from neptune_memory.bootstrap_engine import (
    ADAPTER_RE, FETCH_BUILTIN, FETCH_COMMAND_MAX, MEMORY_ADAPTER,
    MEMORY_CHECKED_AT, MEMORY_ENABLED, MEMORY_FETCH, MEMORY_FETCH_COMMAND,
    MEMORY_SOURCE_REGISTRATION, MEMORY_ROOT_ID, MEMORY_SOURCE_KEY,
    MEMORY_WATERMARK, MEMORY_WATERMARK_KIND, REGISTRY_REQUIRED,
    REGISTRY_SCOPE_DEPTH, ROOT_ID_RE, BootstrapError, InvalidRequest,
    _UNSAFE_TEXT_RE,
    graph_id, query, require_adapter, require_root_id, require_scope_id,
    resolve_id, safe_text, short_id,
)
from neptune_memory.vocab import (
    DCTERMS_DESC, DCTERMS_IS_PART_OF, RDFS_LABEL, SCOPE_KIND_LABELS, SKOS_NARROWER,
 MEMORY_FETCH_CMD_SHA,)

_LABEL_MAX = 300
_MAX_CANDIDATES = 200


# ── Registry read ───────────────────────────────────────────────────────


def read_registry(scope_iri: str) -> tuple[list[dict], list[dict]]:
    """Return (sources, malformed) for one project scope.

    The scope walk is the filter, and the depth is bounded: registry nodes hang
    off the project scope itself in the VC precedent and off a per-source
    Component one or two hops down in the scope template. A deeper walk would
    reach a nested project.
    """
    return classify_rows(read_registry_rows(scope_iri))


def read_registry_rows(scope_iri: str) -> list[dict]:
    """The registry rows :func:`read_registry` classifies, as read.

    ``report-emit`` names a broken source from its own row: the
    malformed verdicts carry only the node id, which owner text must not show.
    The description is read for the ``nm-reg`` line's ``private`` field
   ; :func:`classify_rows` does not use it.
    """
    return query(
        f"MATCH (root {{id: $sid}})-[:`{SKOS_NARROWER}`*0..{REGISTRY_SCOPE_DEPTH}]->(s) "
        f"MATCH (w:`{MEMORY_SOURCE_REGISTRATION}`)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
        f"RETURN DISTINCT w.id AS id, "
        f"w.`{MEMORY_SOURCE_KEY}` AS source_key, "
        f"w.`{MEMORY_ADAPTER}` AS adapter, "
        f"w.`{MEMORY_ROOT_ID}` AS root_id, "
        f"w.`{MEMORY_ENABLED}` AS enabled, "
        f"w.`{MEMORY_WATERMARK}` AS watermark, "
        f"w.`{MEMORY_WATERMARK_KIND}` AS watermark_kind, "
        f"w.`{MEMORY_CHECKED_AT}` AS checked_at, "
        f"w.`{MEMORY_FETCH}` AS fetch, "
        f"w.`{MEMORY_FETCH_COMMAND}` AS fetch_command, "
        f"w.`{MEMORY_FETCH_CMD_SHA}` AS fetch_command_sha256, "
        f"w.`{DCTERMS_DESC}` AS description",
        {"sid": scope_iri})


def classify_rows(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """The registry-list verdicts for already-read registry rows (pure).

    Split out of :func:`read_registry` unchanged, so the Backfill v2 dual
    reader (``neptune_memory.backfill.registry``) gives an untagged
    (contract-1) registration exactly today's verdict.
    """
    sources: dict[str, dict] = {}
    malformed: list[dict] = []
    dup_keys: set[str] = set()
    for row in rows:
        node_id = row.get("id")
        builtin = row.get("fetch") == FETCH_BUILTIN
        problems = [f for f in REGISTRY_REQUIRED if row.get(f) in (None, "")]
        # enabled must be a real boolean. A string "false" read as truthy is
        # how an unattended run starts fetching a source nobody enabled, so a
        # non-boolean is malformed rather than coerced.
        if "enabled" not in problems and not isinstance(row.get("enabled"), bool):
            problems.append("enabled(not a boolean)")
        if builtin:
            # A builtin-fetched source dispatches through no MCP server, so
            # its adapter is only a family label. What it cannot go without is
            # the command: that is WHAT the run agent fetches, vetted at
            # interview time, and it must still be one safe line when it comes
            # back out — a command that grew a newline, a backtick or ``${``
            # since registration is not run, it is reported.
            cmd = row.get("fetch_command")
            if not isinstance(cmd, str) or not cmd.strip():
                problems.append("fetch_command(missing)")
            elif len(cmd) > FETCH_COMMAND_MAX:
                problems.append(f"fetch_command(exceeds {FETCH_COMMAND_MAX} chars)")
            elif _UNSAFE_TEXT_RE.search(cmd):
                problems.append("fetch_command(unsafe: newline, backtick, "
                                "control character or ${)")
            else:
                # Integrity, when the registration recorded it: character
                # classes cannot catch a tampered command that stays within
                # the class (a changed repo, an appended pipe — pipes are
                # legitimate shell the human wrote). The sha256 detects ANY
                # change since the human vetted the command. Absent hash =
                # legacy registration, hygiene checks only.
                import hashlib as _hl
                recorded = row.get("fetch_command_sha256")
                if recorded and _hl.sha256(cmd.encode("utf-8")).hexdigest() != str(recorded):
                    problems.append("fetch_command(tampered: sha256 mismatch "
                                    "with the registration-time hash)")
        elif not (isinstance(row.get("adapter"), str)
                  and ADAPTER_RE.match(row["adapter"])):
            # SHAPE, not membership: the registry is open, and a per-project
            # family this engine has never heard of is the run agent's to
            # fetch (daily-sync's "a recorded per-project override wins").
            # What is refused is a family name that could not have come out
            # of the interview's validation — wrong case, spaces, injection.
            problems.append("adapter(malformed)")
        if problems:
            malformed.append({"id": short_id(node_id), "problems": problems})
            continue
        key = row["source_key"]
        if key in dup_keys:
            # The key was already flagged as duplicated. Without this, an odd
            # number (>=3) of nodes sharing one key lets the LAST one back in
            # as valid — sources.pop below removed the key, so the third
            # occurrence finds no prior — and an unattended run would fetch it
            # and CAS-advance its watermark, the precise hazard this guard
            # exists to prevent.
            malformed.append({"id": short_id(node_id),
                              "problems": [f"duplicate source_key {key}"]})
            continue
        prior = sources.get(key)
        if prior is not None:
            # Two nodes with one source_key would both be hit by a CAS keyed on
            # source_key, so the advance count would be 2 and the pass would
            # look wrong. Neither node is usable until a human picks one.
            dup_keys.add(key)
            malformed.append({"id": short_id(node_id),
                              "problems": [f"duplicate source_key {key}"]})
            malformed.append({"id": prior["_id"],
                              "problems": [f"duplicate source_key {key}"]})
            sources.pop(key)
            continue
        entry = {
            # Full IRI for id-bound writes; watermark nodes are entity/X-* and
            # their ~id is a UUID, so the property is the only handle.
            "_iri": node_id,
            "_id": short_id(node_id),
            "source_key": key,
            "adapter": row["adapter"],
            "root_id": row["root_id"],
            "enabled": row["enabled"],
            "watermark": row.get("watermark"),
            "watermark_kind": row.get("watermark_kind"),
            "checked_at": row.get("checked_at"),
        }
        if builtin:
            # Surfaced so a run reads the command from the registry reply and
            # from nowhere else. Absent on engine-dispatched sources: their
            # reply shape is unchanged byte for byte.
            entry["fetch"] = FETCH_BUILTIN
            entry["fetch_command"] = row["fetch_command"]
        sources[key] = entry
    ordered = [sources[k] for k in sorted(sources)]
    malformed.sort(key=lambda m: (m["id"] or "", m["problems"][0]))
    return ordered, malformed


def registry_list(payload: dict) -> dict:
    """registry-list — the enabled/watermark state of this project's sources."""
    graph_id()
    scope_iri = resolve_id(require_scope_id(payload.get("scope_id")))
    # Fail closed on a scope that does not exist:
    # resolve_id only CONSTRUCTS the IRI — a typo'd scope_id would otherwise
    # answer {ok: true, sources: []}, indistinguishable from an empty
    # registry, and an unattended sync passing a bad scope would conclude
    # "nothing to fetch" and silently do nothing forever.
    exists = query("MATCH (s {id: $sid}) RETURN s.id AS id LIMIT 1",
                   {"sid": scope_iri})
    if not exists:
        raise BootstrapError(
            f"scope not found in the graph: {payload.get('scope_id')} — "
            f"an empty registry and a wrong scope must not look alike; "
            f"check the scope_id (resolved to {scope_iri})")
    sources, malformed = read_registry(scope_iri)
    return {
        "ok": True,
        "sources": [{k: v for k, v in s.items() if not k.startswith("_")}
                    for s in sources],
        # Reported, never acted on: a caller must surface these rather than
        # quietly running with a shorter source list than the project has.
        "malformed": malformed,
    }
