# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Discover graphs a host already uses, for ``graph import`` and ``setup``.

Sources, each read-only:

* the exported environment (``NEPTUNE_GRAPH_ID`` + profile/account/role);
* the KiroCrew app config (``<crew>/apps/neptune-memory/data/config.json``);
* bin/setup's kiro-cli agent (``~/.kiro/agents/NeptuneMemory.json``, its
  ``neptune-memory`` server env).

Region: none of these sources names the graph's region reliably. KiroCrew's
``aws_region`` defaulted to us-west-2 before the app's config_schema 2 and was
NOT the graph's region — the
graph client always used ``AWS_DEFAULT_REGION`` or us-east-1 (``graph.py``), so
that is what these sessions actually reached, and what is imported. ``graph
import`` and ``setup`` then look for the region the graph really answers in
(:func:`verify`); an entry that could not be verified is registered without
``verified_at`` and ``doctor`` warns about it. Endpoint overrides are
imported only when they are loopback (``registry.is_local_endpoint``).

@module neptune_memory.control.importers
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from . import fsutil, paths, registry

_ALIAS_SAFE = re.compile(r"[^a-z0-9_-]+")


def _alias_for(graph_id: str, taken: set) -> str:
    base = _ALIAS_SAFE.sub("-", graph_id.lower()).strip("-")[:32] or "graph"
    if not base[0].isalpha():
        base = ("g-" + base)[:32]
    alias, n = base, 2
    while alias in taken:
        alias = f"{base[:28]}-{n}"
        n += 1
    taken.add(alias)
    return alias


def _clean(entry: dict, source: str = "", skipped: list | None = None) -> dict | None:
    """*entry* validated, or None. A candidate that cannot be registered is
    recorded in *skipped* as ``{file: source, reason}`` (*source* is the
    config path), so ``graph import`` says why instead of reporting nothing
    to import."""
    if entry.get("endpoint_url") and not registry.is_local_endpoint(entry["endpoint_url"]):
        entry["endpoint_url"] = ""
    try:
        return registry.validate_entry(entry)
    except registry.RegistryError as exc:
        if skipped is not None:
            skipped.append({"file": source, "reason": str(exc)})
        return None


def _from_env(env, skipped: list | None = None) -> list:
    """The exported graph, or nothing.

    The region is only a guess, as for the file importers (which never take
    one from their source): a malformed ``NEPTUNE_GRAPH_REGION`` /
    ``AWS_DEFAULT_REGION`` falls back to ``registry.DEFAULT_REGION`` so
    :func:`verify` still probes for the real one, and the candidate carries a
    ``note`` saying so. Any other invalid value (the graph id included)
    skips the candidate, recorded in *skipped* as ``{file, reason}`` like an
    unusable config file, so ``graph import`` says why.
    """
    gid = (env.get("NEPTUNE_GRAPH_ID") or "").strip()
    if not gid:
        return []
    source = "the exported environment"
    note = ""
    region = (env.get("NEPTUNE_GRAPH_REGION") or env.get("AWS_DEFAULT_REGION") or "").strip()
    if region and not registry.is_valid_region(region):
        var = "NEPTUNE_GRAPH_REGION" if env.get("NEPTUNE_GRAPH_REGION") else "AWS_DEFAULT_REGION"
        note = (f"{var}={region!r} is not an AWS region; using {registry.DEFAULT_REGION} "
                "and probing for the graph's real region")
        region = ""
    entry = {
        "graph_id": gid,
        "aws_region": region or registry.DEFAULT_REGION,
        "aws_profile": env.get("NEPTUNE_MEMORY_AWS_PROFILE") or env.get("AWS_PROFILE") or "",
        "account_id": env.get("NEPTUNE_MEMORY_AWS_ACCOUNT_ID", ""),
        "iam_role": env.get("NEPTUNE_MEMORY_AWS_ROLE", ""),
        "aws_provider": env.get("NEPTUNE_MEMORY_AWS_PROVIDER", ""),
        "s3_bucket": env.get("NEPTUNE_MEMORY_S3_BUCKET", ""),
        "endpoint_url": env.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", ""),
        "episode_storage": env.get("NEPTUNE_MEMORY_EPISODE_STORAGE") or "both",
        **_embedding_fields(env),
    }
    if entry["endpoint_url"] and not registry.is_local_endpoint(entry["endpoint_url"]):
        entry["endpoint_url"] = ""
    try:
        clean = registry.validate_entry(entry)
    except registry.RegistryError as exc:
        if skipped is not None:
            skipped.append({"file": source, "reason": str(exc)})
        return []
    cand = {"source": source, "entry": clean, "region_explicit": bool(region)}
    if note:
        cand["note"] = note
    return [cand]


def kirocrew_data_dir(env=None) -> Path:
    """The KiroCrew app's data dir — ``nmcore.data_dir``'s own rule."""
    env = os.environ if env is None else env
    explicit = (env.get("NM_KIROCREW_DATA_DIR") or "").strip()
    if explicit:
        return Path(explicit)
    root = (env.get("KIROCREW_HOME") or "").strip() or str(paths.home() / ".kiro" / "crew")
    return Path(root) / "apps" / "neptune-memory" / "data"


def _read_config(path: Path, skipped: list | None):
    """A harness config's parsed JSON, read the way the adapters read it
    (:func:`fsutil.read_json`: a symlink is followed to a regular file, the
    size is capped, and a FIFO or device is never opened, so one planted at
    either path cannot hang `graph import` or setup).

    A missing file is silent. Any other file that cannot be used is recorded
    in *skipped* as ``{file, reason}``.
    """
    data, err = fsutil.read_json(path)
    if err and skipped is not None:
        head = f"{path} is "
        skipped.append({"file": str(path), "reason": err[len(head):] if err.startswith(head) else err})
    return data


def _from_kirocrew(env, skipped: list | None = None) -> list:
    cfg_path = kirocrew_data_dir(env) / "config.json"
    cfg = _read_config(cfg_path, skipped)
    if not isinstance(cfg, dict) or not cfg.get("graph_id"):
        return []
    entry = {
        "graph_id": str(cfg.get("graph_id")),
        # Not cfg["aws_region"] — see the module docstring.
        "aws_region": registry.DEFAULT_REGION,
        "aws_profile": str(cfg.get("aws_profile") or ""),
        "account_id": str(cfg.get("account_id") or ""),
        "iam_role": str(cfg.get("iam_role") or ""),
        "aws_provider": str(cfg.get("aws_provider") or ""),
        "s3_bucket": str(cfg.get("s3_bucket") or ""),
        "episode_storage": str(cfg.get("episode_storage") or "both"),
    }
    clean = _clean(entry, str(cfg_path), skipped)
    return ([{"source": f"the KiroCrew app ({cfg_path})", "entry": clean, "region_explicit": False}]
            if clean else [])


def _from_bin_setup_agent(skipped: list | None = None) -> list:
    agent = paths.home() / ".kiro" / "agents" / "NeptuneMemory.json"
    doc = _read_config(agent, skipped)
    server = (doc.get("mcpServers") or {}).get("neptune-memory") if isinstance(doc, dict) else None
    env = server.get("env") if isinstance(server, dict) else None
    if not isinstance(env, dict) or not env.get("NEPTUNE_GRAPH_ID"):
        return []
    entry = {
        "graph_id": str(env["NEPTUNE_GRAPH_ID"]),
        "aws_region": registry.DEFAULT_REGION,
        # NeptuneMemory's own pin wins over the generic AWS_PROFILE, as in
        # _from_env.
        "aws_profile": str(env.get("NEPTUNE_MEMORY_AWS_PROFILE") or env.get("AWS_PROFILE") or ""),
        "endpoint_url": str(env.get("NEPTUNE_ANALYTICS_ENDPOINT_URL") or ""),
        **_embedding_fields(env),
    }
    clean = _clean(entry, str(agent), skipped)
    return ([{"source": f"bin/setup's agent ({agent})", "entry": clean, "region_explicit": False}]
            if clean else [])


def _embedding_fields(env: dict) -> dict:
    """Keep an existing install's provider when adopting the control center.

    Validation happens with the graph entry, so a malformed pin, or a plugin
    pin that fails to load, rejects the candidate (recorded in ``skipped``)
    instead of silently importing it as a default-provider graph or stopping
    discovery. Never raises.
    """
    from neptune_memory.embedding_providers import CONFIG_ENV, EmbeddingError, persisted_env_keys
    if not env.get(CONFIG_ENV):
        return {}
    try:
        keys = persisted_env_keys(env[CONFIG_ENV])
    except EmbeddingError:
        # validate_entry raises the same error as a RegistryError, which the
        # caller records in skipped.
        keys = (CONFIG_ENV,)
    return {"embedding_env": {key: env[key] for key in keys if env.get(key)}}


def discover(env=None, skipped: list | None = None) -> list:
    """Candidates ``[{alias, source, entry}]``, deduplicated by graph id.

    *skipped*, when given, collects the config files that exist but could not
    be used, and an exported graph that could not (``{file, reason}``), so
    the caller can say so. A candidate may carry a ``note`` to print.

    Each candidate carries ``region_explicit``: True only when its source
    named a valid region (the exported ``NEPTUNE_GRAPH_REGION`` /
    ``AWS_DEFAULT_REGION``), False when the region is the default (the file
    importers, or a malformed exported region). It lives on the candidate,
    never in ``entry``, so it is not written to control.json; pass it to
    :func:`verify`."""
    env = os.environ if env is None else env
    try:
        taken = set(registry.load().get("graphs", {}))
    except registry.RegistryError:
        taken = set()
    seen: set = set()
    out = []
    for cand in _from_env(env, skipped) + _from_kirocrew(env, skipped) + _from_bin_setup_agent(skipped):
        gid = cand["entry"]["graph_id"]
        if gid in seen:
            continue
        seen.add(gid)
        cand["alias"] = _alias_for(gid, taken)
        out.append(cand)
    return out


def ambient_region(env=None) -> str:
    """The shell's region: the first of ``NEPTUNE_GRAPH_REGION`` /
    ``AWS_DEFAULT_REGION`` / ``AWS_REGION`` that is a valid region, else "".
    The first two are graph.py's own order (``_aws_region``). A malformed value
    is skipped, as :func:`_from_env` skips one: used as a probe or as the
    unverified fallback it would fail ``validate_entry`` and drop the graph."""
    env = os.environ if env is None else env
    for key in ("NEPTUNE_GRAPH_REGION", "AWS_DEFAULT_REGION", "AWS_REGION"):
        region = (env.get(key) or "").strip()
        if region and registry.is_valid_region(region):
            return region
    return ""


def verify(entry: dict, env=None, region_explicit: bool | None = None) -> dict:
    """Find the region an imported graph really answers in.

    Tries the candidate's own region, then the ambient ``AWS_DEFAULT_REGION`` /
    ``AWS_REGION``, then the default, with ``pkgcli.preflight``. The first region
    whose graph check passes wins and the entry gets ``verified_at``. When none
    passes, or the preflight cannot run at all (no credentials, offline, no
    venv), the entry keeps the source's explicit region, else the ambient one,
    else the default — and no ``verified_at`` (``doctor`` warns about it).

    *region_explicit* is the candidate's ``region_explicit`` from
    :func:`discover`: when True the entry's region is kept even if it is the
    default, when False it is a guess and the ambient region replaces it.
    ``None`` (a caller that does not know) treats a non-default region as
    explicit and the default as a guess, which cannot tell an explicit
    us-east-1 from a defaulted one.

    @returns ``{"entry", "verified": bool, "detail"}``; never raises.
    """
    import time

    from . import pkgcli

    own = entry.get("aws_region") or registry.DEFAULT_REGION
    ambient = ambient_region(env)
    regions = list(dict.fromkeys(r for r in (own, ambient, registry.DEFAULT_REGION) if r))
    detail = ""
    for region in regions:
        cand = dict(entry, aws_region=region)
        pf = pkgcli.preflight(cand)
        if any(c.get("name") == "graph" and c.get("ok") for c in pf.get("checks") or []
               if isinstance(c, dict)):
            cand["verified_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            return {"entry": cand, "verified": True, "detail": f"reachable in {region}"}
        if pf.get("error"):  # the check itself could not run: other regions won't either
            detail = str(pf["error"])
            break
        detail = next((str(c.get("detail") or "") for c in pf.get("checks") or []
                       if isinstance(c, dict) and c.get("name") == "graph"), "graph check failed")
    explicit = (own != registry.DEFAULT_REGION) if region_explicit is None else bool(region_explicit)
    fallback = own if explicit else (ambient or own)
    out = dict(entry, aws_region=fallback)
    out.pop("verified_at", None)
    return {"entry": out, "verified": False, "detail": detail}
