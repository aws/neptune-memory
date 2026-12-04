# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""preflight — is this host able to bootstrap a project right now?

Reports; never repairs. A sign-in needs a human at a keyboard, so a fix comes
back as a ``human_steps`` item instead of being attempted: a bootstrap that
shells out to a sign-in tool hangs an unattended job for its whole timeout and
then fails anyway. An all-green preflight hands back no step.

@module neptune_memory.bootstrap_engine.preflight
"""

from __future__ import annotations

import os

from neptune_memory.bootstrap_engine import BootstrapError

#: Why each fix command needs a human, keyed by its executable.
_STEP_WHY = {
    "aws": "Shows why this computer's AWS credentials cannot be used; signing in "
           "again (for example aws sso login) needs a person at a terminal.",
}


def _check(name: str, ok: bool, detail: str) -> dict:
    return {"name": name, "ok": bool(ok), "detail": detail}


def _sanitize(exc: Exception) -> str:
    """One-line, secret-free error text for a check detail."""
    try:
        from neptune_memory.graph import _sanitize_error
        text = _sanitize_error(str(exc))
    except Exception:  # noqa: BLE001 — detail text must never be the failure
        text = str(exc)
    return f"{type(exc).__name__}: {text.splitlines()[0][:300]}" if text else type(exc).__name__


def _check_profile() -> dict:
    """Does the AWS profile the graph client will actually use resolve?

    Reads _get_profile() rather than the env var directly, so the answer
    matches the client: while the edition's credential session file is in use
    a pinned profile name is deliberately ignored in favour of its [default].

    While that file is in use and still empty it also asks the edition for
    credentials first, as the graph client does before its first call. This
    probe runs before the graph check, so without it a fresh, still-empty
    session file failed here as "resolves no credentials" while the graph
    check right after it refreshed and passed. A refresh that fails still
    leaves the probe failing.
    """
    try:
        import boto3

        from neptune_memory import graph
        from neptune_memory.graph import _get_profile
        if graph._credential_session_in_use() and not graph._session_credentials_present():
            # Best-effort and never raises, like the graph client's own refresh.
            graph._refresh_edition_credentials()
        profile = _get_profile()
        session = boto3.Session(profile_name=profile) if profile else boto3.Session()
        creds = session.get_credentials()
    except Exception as exc:  # noqa: BLE001 — ProfileNotFound and friends
        return _check("aws_profile", False, _sanitize(exc))
    label = profile or "default (sandbox/ambient)"
    if creds is None:
        return _check("aws_profile", False,
                      f"profile {label} resolves no credentials")
    return _check("aws_profile", True, f"profile {label} via {creds.method}")


def _check_graph() -> dict:
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if not gid:
        return _check("graph", False, "NEPTUNE_GRAPH_ID not set")
    try:
        from neptune_memory.graph import _query
        rows = _query("RETURN 1 AS probe")
    except Exception as exc:  # noqa: BLE001 — unreachable graph is a finding
        return _check("graph", False, f"{gid} unreachable — {_sanitize(exc)}")
    if not rows or rows[0].get("probe") != 1:
        # A silent empty result from a constant-return query means the endpoint
        # answered but is not serving this graph.
        return _check("graph", False, f"{gid} answered an empty result to RETURN 1")
    return _check("graph", True, f"{gid} reachable")


def _check_bucket() -> dict:
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
    bucket = os.environ.get("NEPTUNE_MEMORY_S3_BUCKET") or (
        f"neptune-memory-{gid}" if gid else "")
    if not bucket:
        return _check("s3_bucket", False,
                      "no bucket — set NEPTUNE_GRAPH_ID or NEPTUNE_MEMORY_S3_BUCKET")
    try:
        from neptune_memory.graph import _s3_client
        _s3_client().head_bucket(Bucket=bucket)
    except Exception as exc:  # noqa: BLE001 — 403/404/network are all findings
        return _check("s3_bucket", False, f"{bucket} — {_sanitize(exc)}")
    return _check("s3_bucket", True, f"{bucket} reachable")


def _human_steps(profile_ok: bool, graph_ok: bool) -> list[dict]:
    """The steps this host needs: none when the AWS credentials and the graph
    answer, else the one command that shows why the credentials fail."""
    if profile_ok and graph_ok:
        return []
    return [{"tool": "aws", "command": "aws sts get-caller-identity",
             "why": _STEP_WHY["aws"]}]


def _project_block(scope_id) -> dict:
    """Is this project already bootstrapped, according to the graph alone?

    Answered from the scope's project procedure (project_key + latest
    version), not a local flag: a flag on disk and the graph outlive each
    other, and this verdict is what an unattended run early-exits on.

    Degrades, never discards: this probe re-hits the graph AFTER the checks
    above have already built their diagnosis. On an unreachable graph or
    expired credentials — the exact host state preflight exists to diagnose —
    raising here would collapse the whole reply, discarding the check list
    and the human_steps the caller needs.
    """
    if not scope_id:
        scope_id = os.environ.get("NEPTUNE_MEMORY_SCOPE_ID", "").strip() or None
    if not scope_id:
        return {"scope_id": "", "scope_present": False, "bootstrapped": False,
                "detail": "no scope named and none bound to this session"}
    try:
        from neptune_memory.bootstrap_engine.pinning import project_state
        state = project_state(scope_id)
    except BootstrapError as e:
        # A scope that is not in the graph is the commonest answer here and
        # it is not an error — it is "not bootstrapped yet".
        return {"scope_id": str(scope_id), "scope_present": False,
                "bootstrapped": False, "detail": str(e)}
    except Exception as e:  # noqa: BLE001 — deliberate: degrade, never discard
        return {"scope_id": str(scope_id), "scope_present": "unknown",
                "bootstrapped": False,
                "detail": f"project probe failed — see the checks and "
                          f"human_steps above: {type(e).__name__}: {e}"}
    return {
        "scope_id": state["scope_id"],
        "scope_present": True,
        "project_key": state["project_key"],
        "procedure_id": state["procedure_id"],
        "version_id": state["version_id"],
        "procedure_pinned": state["pinned"],
        "version_present": state["version_present"],
        "drift": state["drift"],
        "bootstrapped": bool(state["pinned"] and state["version_present"]),
    }


def run(payload: dict) -> dict:
    """The existing preflight, then the backfill v2 modes.

    The v2 modes (``neptune_memory.backfill.preflight_v2``) apply only to a
    request carrying ``"caller": "backfill-v2"`` or to a pinned project whose
    pin is v2 by the template ledger; every other reply is the existing
    preflight's, and the v2 module is not even imported for an unmarked
    request on an unpinned scope. Like the existing preflight, they only read.

    A marked request first takes its graph id and region from the app's
    ``config.json`` when the environment does not export them, and with no
    graph id at all is refused as invalid input (exit 2, one owner line)
    before any probe runs (``preflight_v2.graph_env``).
    """
    from neptune_memory.backfill import preflight_v2
    from neptune_memory.bootstrap_engine import InvalidRequest
    if preflight_v2.marked(payload):
        preflight_v2.graph_env(os.environ)
    reply = _run_base(payload)
    if not preflight_v2.wanted(payload, reply):
        return reply
    try:
        return preflight_v2.apply(payload, reply)
    except InvalidRequest:
        raise
    except Exception as exc:  # noqa: BLE001 — degrade, never discard (fail closed)
        if not preflight_v2.marked(payload):
            # An unmarked caller on a pin the v2 modes could not classify: the
            # existing reply, as before backfill v2 (the gate only ever reads).
            return reply
        out = dict(reply)
        out["ok"] = False
        out["reason"] = preflight_v2.GENERIC
        out["v2_error"] = _sanitize(exc)
        return out


def exit_code(reply: dict) -> int:
    """The CLI exit for a preflight reply: 0, or the v2 lookup verdict's."""
    lookup = reply.get("lookup") if isinstance(reply, dict) else None
    if not lookup:
        return 0
    from neptune_memory.backfill import preflight_v2
    return preflight_v2.exit_code(reply)


def _run_base(payload: dict) -> dict:
    """Probe every dependency a bootstrap needs. Pure diagnosis, no mutation.

    ``ok`` is readiness, not "the command worked" — the shape mirrors
    nmcore.doctor so the app can render both through one component.

    The per-project ``project`` block answers "is this project bootstrapped"
    from the graph's own state (a project_key procedure with a live latest
    version, part of the scope). It degrades to a detail string on a graph
    fault rather than collapsing the reply.
    """
    profile = _check_profile()
    graph = _check_graph()
    checks = [profile, graph, _check_bucket()]
    return {
        "ok": all(c["ok"] for c in checks),
        # Top-level so consumers (enable-sync) read it directly instead of
        # scraping it out of a check's prose detail. Empty when unset — the
        # graph check above already reports that as a failure.
        "graph_id": os.environ.get("NEPTUNE_GRAPH_ID", ""),
        "checks": checks,
        "human_steps": _human_steps(profile["ok"], graph["ok"]),
        "project": _project_block(payload.get("scope_id")),
    }
