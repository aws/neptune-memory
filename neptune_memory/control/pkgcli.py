# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run the package's own CLIs under the checkout venv, with a registry graph's env.

The control center never imports boto3 itself (its import contract is stdlib
only, so ``doctor`` works with a broken venv). Anything that talks to AWS goes
through the existing host-neutral CLIs, which already answer in JSON:

* ``bin/neptune-memory-project preflight`` — profile, graph, bucket and the
  edition's identity checks, when the tree ships that tool;
* ``bin/neptune-memory-context --list-scopes`` — the scope tree, and the
  graph check when the tree has no preflight tool.

@module neptune_memory.control.pkgcli
"""

from __future__ import annotations

import json
import re
import subprocess

from . import envbuild, paths

DEFAULT_TIMEOUT_S = 45.0


class PackageCliError(RuntimeError):
    """The package CLI could not be run or did not answer in JSON."""


def _parse_json_stdout(out: str):
    """The JSON document in a tool's (stripped) stdout.

    Tools may print log lines before their answer, and the answer may be
    multi-line (``output.emit_json`` uses ``indent=2``), and log lines may
    follow it. Try, in order: the whole output; one document
    decoded from each line that starts with ``{``, in order (``raw_decode``, so
    whatever follows it is ignored), returning the first that decodes — a log
    line that merely starts with ``{`` must not hide a later answer; the last line. Raises ``ValueError`` when none parses.
    """
    if not out:
        return {}
    try:
        return json.loads(out)
    except ValueError:
        pass
    lines = out.splitlines()
    decoder = json.JSONDecoder()
    for i, ln in enumerate(lines):
        if not ln.startswith("{"):
            continue
        try:
            obj, _end = decoder.raw_decode("\n".join(lines[i:]))
            return obj
        except ValueError:
            continue
    return json.loads(lines[-1])


def _spawn(tool: str, args, *, entry: dict, payload: dict | None,
           timeout_s: float) -> subprocess.CompletedProcess:
    """Run ``bin/<tool> *args`` under the venv with *entry*'s env.

    @raises PackageCliError when there is no venv, the tool is missing, the
        graph's launch environment cannot be built, it times out or it cannot
        be started
    """
    root = paths.checkout_root()
    py = paths.venv_python(root)
    if root is None or py is None:
        raise PackageCliError("no usable checkout venv — run `neptune-memory setup`")
    script = root / "bin" / tool
    if not script.is_file():
        raise PackageCliError(f"{script} is missing")
    from neptune_memory.embedding_providers import EmbeddingError

    from .registry import RegistryError

    try:
        env = envbuild.build(entry, purpose="mcp")
    except (RegistryError, EmbeddingError) as exc:
        # The graph's saved embedding settings no longer validate, e.g. its
        # plugin fails to load: one failing graph, not a crash.
        raise PackageCliError(f"cannot build the launch environment for {tool}: {exc}") from exc
    # The bin/neptune-memory-* tools re-exec into $NEPTUNE_MEMORY_HOME/.venv when
    # it is set; we already run them under the right venv.
    env.pop("NEPTUNE_MEMORY_HOME", None)
    env["_NEPTUNE_MEMORY_REEXEC"] = "1"
    stdin = json.dumps(payload).encode("utf-8") if payload is not None else None
    try:
        proc = subprocess.run(  # noqa: S603 — argv list, no shell
            [str(py), str(script), *args], input=stdin, capture_output=True, env=env,
            cwd=str(root), timeout=timeout_s, check=False)
    except subprocess.TimeoutExpired as exc:
        raise PackageCliError(f"{tool} timed out after {timeout_s:.0f}s") from exc
    except OSError as exc:
        raise PackageCliError(f"cannot run {tool}: {exc}") from exc
    return proc


def run_json(tool: str, args=(), *, entry: dict, payload: dict | None = None,
             timeout_s: float = DEFAULT_TIMEOUT_S) -> tuple[int, dict]:
    """Run ``bin/<tool> *args`` under the venv with *entry*'s env; parse stdout JSON.

    @returns ``(exit_code, document)``
    @raises PackageCliError when there is no venv, the tool is missing, the
        graph's launch environment cannot be built, the tool times out, exits
        non-zero with empty stdout, or stdout is not one JSON object
    """
    proc = _spawn(tool, args, entry=entry, payload=payload, timeout_s=timeout_s)
    out = (proc.stdout or b"").decode("utf-8", "replace").strip()
    if not out and proc.returncode != 0:
        # A crashed tool with no answer: surface its stderr
        # instead of returning {} (empty stdout with exit 0 still means {}).
        err = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
        raise PackageCliError(f"{tool} exited {proc.returncode} with no output: {err[0][:300]}")
    try:
        doc = _parse_json_stdout(out)
    except ValueError as exc:
        err = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
        raise PackageCliError(f"{tool} did not answer in JSON (exit {proc.returncode}): {err[0][:300]}") from exc
    if not isinstance(doc, dict):
        raise PackageCliError(f"{tool} answered with a non-object")
    return proc.returncode, doc


#: Package tools that answer the preflight envelope (``{ok, checks,
#: human_steps}``), tried in order; the first one the tree ships answers.
#: A tree with none falls back to :func:`_scope_listing_preflight`.
PREFLIGHT_TOOLS = ("neptune-memory-project",)


def preflight(entry: dict, *, scope_id: str = "", timeout_s: float = DEFAULT_TIMEOUT_S) -> dict:
    """The graph preflight for one graph entry (never raises).

    ``{ok, checks: [{name, ok, detail}], human_steps: [{tool, command, why}]}``,
    or ``{ok: False, error, ...}`` when no check could run at all (no venv, a
    missing tool, a timeout). Callers read the ``graph`` check.
    """
    payload = {"contract_version": 2}
    if scope_id:
        payload["scope_id"] = scope_id
    root = paths.checkout_root()
    try:
        for tool in PREFLIGHT_TOOLS:
            if root is not None and (root / "bin" / tool).is_file():
                _code, doc = run_json(tool, ["preflight"], entry=entry,
                                      payload=payload, timeout_s=timeout_s)
                return doc
        return _scope_listing_preflight(entry, timeout_s=timeout_s)
    except PackageCliError as exc:
        return {"ok": False, "error": str(exc), "checks": [], "human_steps": []}


def _scope_listing_preflight(entry: dict, *, timeout_s: float) -> dict:
    """The graph check from ``neptune-memory-context --list-scopes``: the graph
    answered a query with this entry's id, region and profile, or it did not
    (the failed check carries the tool's last stderr line). A failure that
    reads like a credential problem gets the edition's credential hint as a
    human step.

    @raises PackageCliError when the tool cannot run at all
    """
    proc = _spawn("neptune-memory-context", ["--list-scopes"], entry=entry, payload=None,
                  timeout_s=timeout_s)
    gid = entry.get("graph_id", "")
    if proc.returncode == 0:
        try:
            n = len(_parse_json_stdout((proc.stdout or b"").decode("utf-8", "replace").strip())
                    .get("scopes") or [])
        except (ValueError, AttributeError):
            n = 0
        return {"ok": True, "human_steps": [],
                "checks": [{"name": "graph", "ok": True, "detail": f"graph {gid} answered ({n} scopes)"}]}
    err = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
    detail = err[0].removeprefix("[neptune-memory-context] ")[:300] or f"exit {proc.returncode}"
    steps = []
    if CREDENTIAL_FAILURE.search(detail):
        hint = credential_hint(entry, timeout_s=min(timeout_s, 20.0))
        if hint:
            steps.append({"tool": hint.split()[0], "command": hint,
                          "why": "fixes the AWS credentials this graph uses"})
    return {"ok": False, "human_steps": steps,
            "checks": [{"name": "graph", "ok": False, "detail": detail}]}


#: Error text a credential refresh can fix.
CREDENTIAL_FAILURE = re.compile(
    r"ExpiredToken|NoCredentials|Unable to locate credentials|UnrecognizedClient|InvalidClientTokenId|"
    r"InvalidToken|AccessDenied|SignatureDoesNotMatch|security token|credentials? (?:have )?expired|"
    r"Forbidden|\b403\b|ProfileNotFound|could not be found|SSO session|Token has expired", re.I)

#: Asks the tree's edition (the credential seam) how to fix a credential
#: error, for the profile this graph uses. Runs in the venv: the control
#: center itself imports no edition code.
_HINT_CODE = (
    "import os, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "from neptune_memory import plugins\n"
    "print(plugins.edition_context().credential_hint("
    "os.environ.get('NEPTUNE_MEMORY_AWS_PROFILE') or None))\n")


def credential_hint(entry: dict, *, timeout_s: float = 20.0) -> str:
    """The edition's credential remedy for *entry*'s profile, or "" (never raises)."""
    root = paths.checkout_root()
    py = paths.venv_python(root)
    if root is None or py is None:
        return ""
    from neptune_memory.embedding_providers import EmbeddingError

    from .registry import RegistryError

    try:
        env = envbuild.build(entry, purpose="mcp")
    except (RegistryError, EmbeddingError):
        return ""
    env.pop("NEPTUNE_MEMORY_HOME", None)
    try:
        proc = subprocess.run(  # noqa: S603 — argv list, no shell
            [str(py), "-I", "-c", _HINT_CODE, str(root)], capture_output=True, env=env,
            cwd=str(root), timeout=timeout_s, check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ""
    lines = (proc.stdout or b"").decode("utf-8", "replace").strip().splitlines()
    return lines[-1].strip()[:300] if proc.returncode == 0 and lines else ""


def embedding_check(entry: dict, *, timeout_s: float = 90.0) -> dict:
    """``neptune-memory-embeddings --check`` for one graph entry (never raises):
    the provider the graph's launches use, checked against the graph's
    recorded identity, with one test embedding in the graph's Region."""
    try:
        _code, doc = run_json("neptune-memory-embeddings", ["--check", "--json"], entry=entry,
                              timeout_s=timeout_s)
        return doc
    except PackageCliError as exc:
        return {"ok": False, "error": str(exc)}


def list_scopes(entry: dict, *, timeout_s: float = DEFAULT_TIMEOUT_S) -> list:
    """The scope tree of one graph: ``[{id, label, kind, parent}]``."""
    code, doc = run_json("neptune-memory-context", ["--list-scopes"], entry=entry, timeout_s=timeout_s)
    if code != 0:
        raise PackageCliError(doc.get("error") or f"--list-scopes exited {code}")
    scopes = doc.get("scopes")
    return scopes if isinstance(scopes, list) else []
