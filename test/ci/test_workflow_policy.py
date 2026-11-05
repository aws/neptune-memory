# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""GitHub Actions workflow policy: the checker and its fixture-driven tests.

Every workflow under ``.github/workflows/`` must pass every check below. The
checks are proved non-vacuous by planted-bad fixtures: each file in
``fixtures/workflows/bad/`` violates exactly one policy, named by its file
stem (``<check-id>`` or ``<check-id>--<variant>``), and the checker must
report that check and nothing else. Files in ``fixtures/workflows/good/``
must pass every check. All fixture content (hosts, action names, SHAs and
digests) is synthetic.

This module is also the policy library for ``test_trusted_triggers.py`` and
``test_workflow_hardening.py``; they import it and call
``assert_checks_enforced`` for their own subset of check ids, so there is a
single implementation of every rule.

Policy definitions used here:

* A *pull_request workflow* is any workflow with a ``pull_request*``
  trigger (``pull_request``, ``pull_request_review``,
  ``pull_request_review_comment``, ...). Every job in it is treated as
  reachable from a fork PR, whatever its ``if:`` says (conservative).
* Local references are followed. A step ``uses: ./path`` is resolved to the
  composite action at ``<root>/path/action.yml`` and its ``runs.steps`` get
  the same step checks as the calling job, with the caller's PR-ness. A job
  ``uses: ./.github/workflows/x.yml`` is resolved to that reusable workflow,
  and its jobs are checked with the caller's PR-ness, so a callee of a
  pull_request workflow is PR-reachable (its ``environment:`` and secrets
  are checked). An unresolvable local reference is a ``workflow-parse``
  violation (fail closed). Every ``action.yml``/``action.yaml`` in the
  repository is also scanned on its own.
* An *injection sink* is a ``run:`` script or the ``script`` input of a
  script-evaluating action (``SCRIPT_ACTIONS``), in a workflow or a local
  composite action. A sink may contain no ``${{ ... }}`` expression at all
  (the zizmor template-injection idea, applied strictly): values reach a
  script only through ``env:`` mapped from an expression and read as a
  shell (or ``process.env``) variable. No taint tracking is attempted, so
  indirection through ``env.X``, ``inputs.*``, ``steps.*.outputs.*`` or
  ``matrix.*`` is rejected like ``github.event`` is. The only exceptions
  are the exact expression bodies in ``SINK_EXPRESSION_ALLOWLIST``. Any
  sink expression is a ``run-injection`` violation. Expressions are split
  with a quote-aware scanner, so a ``}}`` inside a string literal does not
  end them.
* A *trusted job* is a job in a workflow triggered by ``merge_group``, or a
  job whose id starts with ``trusted``. Trusted jobs may not publish an
  artifact or restore a cache.
* ``actions.lock`` (repo root, optional) is an allowlist: one
  ``owner/repo[/path]@<40-hex-sha>`` per line, ``#`` comments and blank
  lines ignored. When it exists, every remote ``uses:`` must appear in it.
  A lock never substitutes for a pin: every remote ``uses:`` must still be
  a full 40-hex commit SHA, because a tag can be moved after review.
* GitHub-hosted jobs reach only the allowlisted public hosts in
  ``ALLOWED_FETCH_HOSTS``; any other host in a ``run:`` script is a
  violation, so no workflow fetches from a private source host.
"""
from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator

import pytest
import yaml

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
ACTIONS_LOCK = REPO_ROOT / "actions.lock"
FIXTURES = HERE / "fixtures" / "workflows"
GOOD_DIR = FIXTURES / "good"
BAD_DIR = FIXTURES / "bad"
FIXTURE_LOCK = FIXTURES / "actions.lock"
# Local ``./`` references in the fixtures resolve against this directory,
# which holds the synthetic composite actions and reusable workflows.
FIXTURE_ROOT = FIXTURES / "root"
# Directories never scanned for action.yml: VCS and build output, and the
# fixture tree, whose planted-bad actions are checked through their callers.
_ACTION_SCAN_SKIP = frozenset({".git", "build", "node_modules", ".venv", "venv",
                               "__pycache__", ".tox", ".mypy_cache"})

# Every check the policy enforces. A bad fixture must exist for each one.
CHECK_IDS = (
    "workflow-parse",
    "trigger-banned",
    "pr-secrets",
    "pr-id-token",
    "pr-environment",
    "top-permissions",
    "uses-not-pinned",
    "uses-not-locked",
    "image-not-digest",
    "checkout-persist-credentials",
    "run-injection",
    "write-scope",
    "aws-invocation",
    "codebuild-runner",
    "reserved-path",
    "ssm-read",
    "external-fetch",
    "umask-missing",
    "trusted-artifact",
    "trusted-cache",
)

# Triggers a fork can fire that run with base-repository privileges.
BANNED_TRIGGERS = frozenset({"pull_request_target", "issue_comment", "workflow_run"})
WRITE_SCOPES = ("checks", "statuses", "contents", "pull-requests")
ALLOWED_FETCH_HOSTS = frozenset({
    "github.com",
    "api.github.com",
    "codeload.github.com",
    "raw.githubusercontent.com",
    "objects.githubusercontent.com",
    "pypi.org",
    "files.pythonhosted.org",
    "localhost",
    "127.0.0.1",
})
ALLOWED_FETCH_SUFFIXES = (".githubusercontent.com",)

SHA_PINNED_USES = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}$")
IMAGE_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")
LOCK_LINE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}$")
# Expression bodies (whitespace-normalised, exact match) allowed inside an
# injection sink. Everything else must go through env:. The one entry is
# needed by the good fixture good/push-smoke.yml (`echo "ref ${{ github.sha }}"`):
# github.sha is a 40-hex commit id set by GitHub, never author text. Do not
# widen this to other contexts: env/inputs/steps/matrix values can all carry
# attacker text by indirection.
SINK_EXPRESSION_ALLOWLIST = frozenset({"github.sha"})
# Actions whose named inputs are evaluated as code; treated like run:.
SCRIPT_ACTIONS = {"actions/github-script": ("script",)}
SECRETS_REF = re.compile(r"\bsecrets\b(?!\s*\.\s*GITHUB_TOKEN\b)")
AWS_CLI = re.compile(r"(?m)(?:^|[\s;&|(`])aws\s+[a-z0-9-]+")
AWS_SDK = re.compile(r"\b(?:boto3|botocore)\b")
AWS_ENV = re.compile(
    r"\bAWS_(?:ACCESS_KEY_ID|SECRET_ACCESS_KEY|SESSION_TOKEN|ROLE_ARN|PROFILE"
    r"|WEB_IDENTITY_TOKEN_FILE)\b|\brole-to-assume\b")
SSM = re.compile(r"(?i)\bssm\b|parameter[-_ ]?store")
RESERVED_PATH = re.compile(r"(?<![\w./-])(?:\./)?ci/")
URL_HOST = re.compile(r"\b(?:https?|ssh|git|ftp)://(?:[^@/\s\"']+@)?([A-Za-z0-9.-]+)")
SCP_HOST = re.compile(r"\b[\w.-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,}):")
UPLOAD_ARTIFACT = re.compile(r"(?i)upload-(?:pages-)?artifact")
CACHE_ACTION = re.compile(r"(?i)^actions/cache(?:/|@)")


@dataclass(frozen=True)
class Violation:
    check: str
    where: str
    detail: str

    def __str__(self) -> str:
        return f"[{self.check}] {self.where}: {self.detail}"


# --------------------------------------------------------------------------
# Loading helpers
# --------------------------------------------------------------------------

def repo_workflows() -> list[Path]:
    """Every workflow file the repository ships (may be empty early on)."""
    if not WORKFLOWS_DIR.is_dir():
        return []
    return sorted(p for p in WORKFLOWS_DIR.iterdir()
                  if p.suffix in (".yml", ".yaml") and p.is_file())


def repo_actions(root: Path = REPO_ROOT, skip: Iterable[Path] = (FIXTURES,)) -> list[Path]:
    """Every ``action.yml``/``action.yaml`` under *root*, outside *skip*."""
    skip_dirs = {Path(p).resolve() for p in skip}
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if d not in _ACTION_SCAN_SKIP
                             and (here / d).resolve() not in skip_dirs)
        found += [here / f for f in filenames if f in ("action.yml", "action.yaml")]
    return sorted(found)


def load_actions_lock(path: Path) -> set[str] | None:
    """Parse an ``actions.lock`` allowlist; None when the file is absent."""
    if not path.is_file():
        return None
    entries = set()
    for raw in path.read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if not LOCK_LINE.match(line):
            raise ValueError(f"{path}: malformed lock line {raw!r}")
        entries.add(line.lower())
    return entries


def bad_fixtures() -> list[Path]:
    return sorted(BAD_DIR.glob("*.yml"))


def good_fixtures() -> list[Path]:
    return sorted(GOOD_DIR.glob("*.yml"))


def expected_check(fixture: Path) -> str:
    return fixture.stem.split("--", 1)[0]


def _triggers(doc: dict) -> set[str]:
    # PyYAML (YAML 1.1) loads the bare key `on` as boolean True.
    on = doc.get("on", doc.get(True))
    if isinstance(on, str):
        return {on}
    if isinstance(on, list):
        return {str(t) for t in on}
    if isinstance(on, dict):
        return {str(t) for t in on}
    return set()


def _strings(node: Any) -> Iterator[str]:
    """Every string key and value under a YAML node."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for k, v in node.items():
            if isinstance(k, str):
                yield k
            yield from _strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from _strings(v)


def _steps(job: dict) -> list[dict]:
    steps = job.get("steps") or []
    return [s for s in steps if isinstance(s, dict)]


def _default_shell(node: dict) -> str | None:
    defaults = node.get("defaults")
    if isinstance(defaults, dict) and isinstance(defaults.get("run"), dict):
        shell = defaults["run"].get("shell")
        return shell if isinstance(shell, str) else None
    return None


def expressions(text: str) -> list[str]:
    """Bodies of every ``${{ ... }}`` in *text*, split with quote awareness.

    GitHub expression strings are single-quoted with ``''`` as the escape,
    so a ``}}`` inside one does not close the expression. An unterminated
    expression runs to the end of the text (fail closed: its body is still
    inspected).
    """
    out, i, n = [], 0, len(text)
    while True:
        start = text.find("${{", i)
        if start < 0:
            return out
        j, in_str = start + 3, False
        while j < n:
            c = text[j]
            if in_str:
                if c == "'":
                    if j + 1 < n and text[j + 1] == "'":
                        j += 1
                    else:
                        in_str = False
            elif c == "'":
                in_str = True
            elif text.startswith("}}", j):
                break
            j += 1
        out.append(text[start + 3:j])
        i = j + 2


def sink_expression_allowed(expr: str) -> bool:
    """True only for an exact ``SINK_EXPRESSION_ALLOWLIST`` body.

    Matching is on the whole body with whitespace removed, so
    ``format('{0}', github.sha)`` or ``github.sha || env.X`` is not allowed.
    """
    return "".join(expr.split()) in SINK_EXPRESSION_ALLOWLIST


def _first_command(script: str) -> str:
    for line in script.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            return line
    return ""


def _is_false(value: Any) -> bool:
    return value is False or (isinstance(value, str) and value.strip().lower() == "false")


# --------------------------------------------------------------------------
# The checker
# --------------------------------------------------------------------------

def _is_pr(triggers: Iterable[str]) -> bool:
    """Any pull_request* trigger makes a workflow PR-reachable."""
    return any(t.startswith("pull_request") for t in triggers)


def check_workflow(path: Path, lock: set[str] | None = None,
                   root: Path | None = None) -> list[Violation]:
    """Return every policy violation in one workflow file.

    *root* is the directory local ``./`` references resolve against; it
    defaults to the repository root that contains ``.github/workflows/``.
    """
    ctx = _Ctx(lock, root if root is not None else _default_root(path), set())
    return _dedupe(_check_workflow(path, path.name, ctx, force_pr=False))


@dataclass
class _Ctx:
    lock: set[str] | None
    root: Path
    seen: set  # (resolved path, is_pr) already expanded, to stop cycles


def _default_root(path: Path) -> Path:
    path = path.resolve()
    if path.parent.name == "workflows" and path.parent.parent.name == ".github":
        return path.parent.parent.parent
    return REPO_ROOT


def _resolve_local(root: Path, uses: str, action: bool) -> Path | None:
    """The file a ``./`` reference names, or None when it does not exist or
    escapes *root*."""
    target = (root / uses.split("@", 1)[0]).resolve()
    try:
        target.relative_to(root.resolve())
    except ValueError:
        return None
    if action:
        for fname in ("action.yml", "action.yaml"):
            if (target / fname).is_file():
                return target / fname
        return None
    return target if target.is_file() else None


def _check_workflow(path: Path, name: str, ctx: "_Ctx", force_pr: bool) -> list[Violation]:
    try:
        doc = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        return [Violation("workflow-parse", name, f"YAML error: {exc}")]
    if not isinstance(doc, dict) or not _triggers(doc) or not isinstance(doc.get("jobs"), dict):
        return [Violation("workflow-parse", name, "not a workflow mapping with on: and jobs:")]

    out: list[Violation] = []
    triggers = _triggers(doc)
    is_pr = force_pr or _is_pr(triggers)
    is_queue = "merge_group" in triggers
    wf_perms = doc.get("permissions", None)

    for trig in sorted(triggers & BANNED_TRIGGERS):
        out.append(Violation("trigger-banned", name, f"trigger {trig!r}"))

    if not (isinstance(wf_perms, dict) and not wf_perms):
        out.append(Violation("top-permissions", name,
                             f"workflow permissions must be {{}}, got {wf_perms!r}"))

    out += _permission_checks(name, wf_perms, is_pr)

    if is_pr:
        for text in _strings({k: v for k, v in doc.items() if k != "jobs"}):
            out += _secret_refs(name, text)

    wf_shell = _default_shell(doc)
    for job_id, job in doc["jobs"].items():
        if not isinstance(job, dict):
            out.append(Violation("workflow-parse", f"{name}:{job_id}", "job is not a mapping"))
            continue
        where = f"{name}:{job_id}"
        out += _job_checks(where, job_id, job, is_pr, is_queue, wf_shell, ctx)
    return out


def _permission_checks(where: str, perms: Any, is_pr: bool) -> list[Violation]:
    out = []
    if perms == "write-all":
        out.append(Violation("write-scope", where, "permissions: write-all"))
        if is_pr:
            out.append(Violation("pr-id-token", where, "write-all grants id-token"))
    elif isinstance(perms, dict):
        for scope in WRITE_SCOPES:
            if perms.get(scope) == "write":
                out.append(Violation("write-scope", where, f"{scope}: write"))
        if is_pr and perms.get("id-token") == "write":
            out.append(Violation("pr-id-token", where, "id-token: write"))
    return out


def _secret_refs(where: str, text: str) -> list[Violation]:
    out = []
    for expr in expressions(text):
        if SECRETS_REF.search(expr):
            out.append(Violation("pr-secrets", where, f"expression ${{{{{expr.strip()}}}}}"))
    return out


def _job_checks(where, job_id, job, is_pr, is_queue, wf_shell, ctx) -> list[Violation]:
    out: list[Violation] = []
    trusted = is_queue or str(job_id).startswith("trusted")
    lock = ctx.lock

    out += _permission_checks(where, job.get("permissions"), is_pr)

    if is_pr:
        if "environment" in job:
            out.append(Violation("pr-environment", where, f"environment {job['environment']!r}"))
        if "secrets" in job:
            out.append(Violation("pr-secrets", where, f"secrets: {job['secrets']!r}"))
        for text in _strings(job):
            out += _secret_refs(where, text)

    labels = job.get("runs-on")
    for label in _strings(labels):
        if "codebuild" in label.lower():
            out.append(Violation("codebuild-runner", where, f"runs-on {label!r}"))

    out += _image_checks(where, job)

    call = job.get("uses")
    if isinstance(call, str):
        w = f"{where}:uses"
        if call.startswith("./"):
            out += _expand_local_workflow(w, call, is_pr, ctx)
        else:
            out += _remote_uses_checks(w, call, lock)

    for text in _strings({k: v for k, v in job.items() if k != "steps"}):
        out += _text_checks(where, text, run=False)

    out += _steps_checks(where, _steps(job), is_pr, trusted,
                         _default_shell(job) or wf_shell, ctx)
    return _dedupe(out)


def _remote_uses_checks(w: str, uses: str, lock: set[str] | None) -> list[Violation]:
    out = []
    if uses.startswith("docker://"):
        if not IMAGE_DIGEST.search(uses):
            out.append(Violation("image-not-digest", w, uses))
        return out
    if not SHA_PINNED_USES.match(uses):
        out.append(Violation("uses-not-pinned", w, uses))
    elif lock is not None and uses.lower() not in lock:
        out.append(Violation("uses-not-locked", w, uses))
    if uses.lower().startswith("aws-actions/"):
        out.append(Violation("aws-invocation", w, uses))
    return out


def _expand_local_workflow(w: str, uses: str, is_pr: bool, ctx: "_Ctx") -> list[Violation]:
    """Check a local reusable workflow with its caller's PR-ness."""
    target = _resolve_local(ctx.root, uses, action=False)
    if target is None:
        return [Violation("workflow-parse", w, f"local reusable workflow not found: {uses}")]
    key = (target, is_pr)
    if key in ctx.seen:
        return []
    ctx.seen.add(key)
    return _check_workflow(target, f"{w}->{uses}", ctx, force_pr=is_pr)


def _expand_local_action(w: str, uses: str, is_pr: bool, trusted: bool,
                         ctx: "_Ctx") -> list[Violation]:
    """Apply the step checks to a local composite action's steps."""
    target = _resolve_local(ctx.root, uses, action=True)
    if target is None:
        return [Violation("workflow-parse", w, f"local action not found: {uses}")]
    key = (target, is_pr, trusted)
    if key in ctx.seen:
        return []
    ctx.seen.add(key)
    return _action_checks(target, f"{w}->{uses}", is_pr, trusted, ctx)


def check_action(path: Path, lock: set[str] | None = None,
                 root: Path | None = None) -> list[Violation]:
    """Return every policy violation in one ``action.yml`` on its own."""
    ctx = _Ctx(lock, root if root is not None else REPO_ROOT, set())
    return _dedupe(_action_checks(path, path.name, False, False, ctx))


def _action_checks(path: Path, where: str, is_pr: bool, trusted: bool,
                   ctx: "_Ctx") -> list[Violation]:
    try:
        doc = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        return [Violation("workflow-parse", where, f"YAML error: {exc}")]
    runs = doc.get("runs") if isinstance(doc, dict) else None
    if not isinstance(runs, dict):
        return [Violation("workflow-parse", where, "action has no runs: mapping")]
    using = str(runs.get("using", ""))
    out: list[Violation] = []
    if using == "composite":
        steps = runs.get("steps")
        if not isinstance(steps, list):
            return [Violation("workflow-parse", where, "composite action has no steps:")]
        out += _steps_checks(where, [s for s in steps if isinstance(s, dict)],
                             is_pr, trusted, None, ctx)
    elif using == "docker":
        image = runs.get("image")
        if isinstance(image, str) and image.startswith("docker://") \
                and not IMAGE_DIGEST.search(image):
            out.append(Violation("image-not-digest", f"{where}:runs.image", image))
    for text in _strings({k: v for k, v in runs.items() if k != "steps"}):
        out += _text_checks(where, text, run=False)
    return out


def _sink_checks(w: str, text: str, sink: str) -> list[Violation]:
    out = []
    for expr in expressions(text):
        if not sink_expression_allowed(expr):
            out.append(Violation("run-injection", w,
                                 f"${{{{{expr.strip()}}}}} in {sink} (map it through env:)"))
    return out


def _steps_checks(where, steps, is_pr, trusted, default_shell, ctx) -> list[Violation]:
    """Checks shared by a job's steps and a composite action's steps."""
    out: list[Violation] = []
    for i, step in enumerate(steps):
        w = f"{where}:steps[{i}]"
        if isinstance(step.get("uses"), str):
            uses = step["uses"]
            if uses.startswith("./"):
                out += _expand_local_action(w, uses, is_pr, trusted, ctx)
            else:
                out += _remote_uses_checks(w, uses, ctx.lock)

    for i, step in enumerate(steps):
        w = f"{where}:steps[{i}]"
        uses = step.get("uses") if isinstance(step.get("uses"), str) else ""
        with_ = step.get("with") if isinstance(step.get("with"), dict) else {}
        if uses.lower().startswith("actions/checkout@") and not _is_false(
                with_.get("persist-credentials")):
            out.append(Violation("checkout-persist-credentials", w,
                                 "actions/checkout without persist-credentials: false"))
        wd = step.get("working-directory")
        if isinstance(wd, str) and (wd == "ci" or RESERVED_PATH.search(wd)):
            out.append(Violation("reserved-path", w, f"working-directory {wd!r}"))
        if trusted:
            if UPLOAD_ARTIFACT.search(uses):
                out.append(Violation("trusted-artifact", w, uses))
            if CACHE_ACTION.match(uses):
                out.append(Violation("trusted-cache", w, uses))
            elif with_.get("cache") not in (None, False, "", "none", "false"):
                out.append(Violation("trusted-cache", w, f"cache: {with_.get('cache')!r}"))
        step_text = list(_strings({k: v for k, v in step.items() if k != "run"}))
        for text in step_text:
            out += _text_checks(w, text, run=False)
        if is_pr:
            for text in _strings(step):
                out += _secret_refs(w, text)
        action = uses.split("@", 1)[0].lower()
        for inp in SCRIPT_ACTIONS.get(action, ()):
            if isinstance(with_.get(inp), str):
                out += _sink_checks(w, with_[inp], f"with.{inp}")

    for i, step in enumerate(steps):
        if not isinstance(step.get("run"), str):
            continue
        script = step["run"]
        w = f"{where}:steps[{i}]"
        out += _sink_checks(w, script, "run:")
        out += _text_checks(w, script, run=True)
        shell = step.get("shell") if isinstance(step.get("shell"), str) else default_shell
        if not ((shell and "umask 022" in shell)
                or _first_command(script).startswith("umask 022")):
            out.append(Violation("umask-missing", w, "run step without umask 022"))
    return _dedupe(out)


def _image_checks(where: str, job: dict) -> list[Violation]:
    out = []
    images = []
    container = job.get("container")
    if isinstance(container, str):
        images.append(("container", container))
    elif isinstance(container, dict) and isinstance(container.get("image"), str):
        images.append(("container", container["image"]))
    services = job.get("services")
    if isinstance(services, dict):
        for svc, spec in services.items():
            if isinstance(spec, str):
                images.append((f"services.{svc}", spec))
            elif isinstance(spec, dict) and isinstance(spec.get("image"), str):
                images.append((f"services.{svc}", spec["image"]))
    for w, image in images:
        if not IMAGE_DIGEST.search(image):
            out.append(Violation("image-not-digest", f"{where}:{w}", image))
    return out


def _text_checks(where: str, text: str, run: bool) -> list[Violation]:
    """Content rules that apply to any step string; host rules only to run:."""
    out = []
    if AWS_SDK.search(text) or AWS_ENV.search(text) or (run and AWS_CLI.search(text)):
        out.append(Violation("aws-invocation", where, _snippet(text)))
    if SSM.search(text):
        out.append(Violation("ssm-read", where, _snippet(text)))
    if RESERVED_PATH.search(text):
        out.append(Violation("reserved-path", where, _snippet(text)))
    if run:
        for host in URL_HOST.findall(text) + SCP_HOST.findall(text):
            h = host.lower().rstrip(".")
            if h not in ALLOWED_FETCH_HOSTS and not h.endswith(ALLOWED_FETCH_SUFFIXES):
                out.append(Violation("external-fetch", where, f"host {h!r}"))
    return out


def _snippet(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= 120 else text[:117] + "..."


def _dedupe(items: Iterable[Violation]) -> list[Violation]:
    seen, out = set(), []
    for v in items:
        key = (v.check, v.where, v.detail)
        if key not in seen:
            seen.add(key)
            out.append(v)
    return out


# --------------------------------------------------------------------------
# Shared assertion used by the sibling policy test files
# --------------------------------------------------------------------------

def assert_checks_enforced(check_ids: Iterable[str]) -> None:
    """Assert a group of checks is both enforced and non-vacuous.

    1. Every shipped workflow is free of these violations.
    2. Every bad fixture planted for these checks is rejected by its check.
    3. Every good fixture is free of these violations.
    """
    ids = set(check_ids)
    unknown = ids - set(CHECK_IDS)
    assert not unknown, f"unknown check ids {sorted(unknown)}"

    lock = load_actions_lock(ACTIONS_LOCK)
    shipped = [v for p in repo_workflows() for v in check_workflow(p, lock) if v.check in ids]
    shipped += [v for p in repo_actions() for v in check_action(p, lock) if v.check in ids]
    assert not shipped, "workflow policy violations:\n" + "\n".join(map(str, shipped))

    fixture_lock = load_actions_lock(FIXTURE_LOCK)
    planted = [p for p in bad_fixtures() if expected_check(p) in ids]
    assert {expected_check(p) for p in planted} == ids, (
        f"checks with no planted-bad fixture: {sorted(ids - {expected_check(p) for p in planted})}")
    missed = [p.name for p in planted
              if expected_check(p) not in {v.check for v in check_workflow(p, fixture_lock, FIXTURE_ROOT)}]
    assert not missed, f"planted-bad fixtures not rejected: {missed}"

    good = [v for p in good_fixtures() for v in check_workflow(p, fixture_lock, FIXTURE_ROOT)
            if v.check in ids]
    assert not good, "good fixtures flagged:\n" + "\n".join(map(str, good))


# --------------------------------------------------------------------------
# Tests
# --------------------------------------------------------------------------

@pytest.mark.parametrize("fixture", bad_fixtures(), ids=lambda p: p.stem)
def test_each_bad_fixture_is_rejected(fixture: Path) -> None:
    """Each planted-bad fixture trips exactly the one check it is named for."""
    found = {v.check for v in check_workflow(fixture, load_actions_lock(FIXTURE_LOCK),
                                             FIXTURE_ROOT)}
    assert found == {expected_check(fixture)}, (
        f"{fixture.name}: expected only {expected_check(fixture)!r}, got {sorted(found)}")


def test_every_check_has_a_bad_fixture() -> None:
    planted = {expected_check(p) for p in bad_fixtures()}
    assert planted == set(CHECK_IDS), (
        f"missing fixtures: {sorted(set(CHECK_IDS) - planted)}; "
        f"fixtures for unknown checks: {sorted(planted - set(CHECK_IDS))}")


def test_good_fixtures_pass_every_check() -> None:
    assert good_fixtures(), "no good fixtures"
    lock = load_actions_lock(FIXTURE_LOCK)
    found = [v for p in good_fixtures() for v in check_workflow(p, lock, FIXTURE_ROOT)]
    assert not found, "\n".join(map(str, found))


def test_actions_lock_is_well_formed() -> None:
    """The fixture lock and, once it exists, the repo lock parse cleanly."""
    assert load_actions_lock(FIXTURE_LOCK), "fixture actions.lock missing or empty"
    load_actions_lock(ACTIONS_LOCK)  # raises on a malformed line


def test_repo_workflows_pass_every_check() -> None:
    lock = load_actions_lock(ACTIONS_LOCK)
    found = [v for p in repo_workflows() for v in check_workflow(p, lock)]
    found += [v for p in repo_actions() for v in check_action(p, lock)]
    assert not found, "workflow policy violations:\n" + "\n".join(map(str, found))


def test_repo_scan_finds_composite_actions_anywhere(tmp_path: Path) -> None:
    """Every action.yml in the tree is scanned on its own, and one hiding an
    unpinned action or an injection is rejected."""
    for name in ("unpinned", "inject"):
        dest = tmp_path / "some" / "dir" / name
        dest.mkdir(parents=True)
        (dest / "action.yml").write_text(
            (FIXTURE_ROOT / ".github" / "actions" / name / "action.yml").read_text())
    (tmp_path / ".git" / "x").mkdir(parents=True)
    (tmp_path / ".git" / "x" / "action.yml").write_text("not scanned")
    found = repo_actions(tmp_path, skip=())
    assert [p.parent.name for p in found] == ["inject", "unpinned"]
    checks = {p.parent.name: {v.check for v in check_action(p, None, tmp_path)}
              for p in found}
    assert checks == {"inject": {"run-injection"}, "unpinned": {"uses-not-pinned"}}


def test_fixture_composite_actions_are_not_in_the_repo_scan() -> None:
    assert not [p for p in repo_actions() if FIXTURES.resolve() in p.resolve().parents]


@pytest.mark.parametrize("expr, unsafe", [
    (" github.sha ", False),
    ("github.sha", False),
    (" github.event_name == 'push' ", True),
    (" format('{0}', github.run_id) ", True),
    (" format('{0}', github.sha) ", True),
    (" 'github.event' ", True),
    (" github.run_id ", True),
    (" env.T ", True),
    (" inputs.title ", True),
    (" steps.s.outputs.result ", True),
    (" matrix.t ", True),
    (" github.sha || env.T ", True),
    (" github.event.issue.title ", True),
    (" github.head_ref ", True),
    (" github.ref_name ", True),
    (" toJSON(github) ", True),
    (" toJSON(github.event) ", True),
    (" fromJSON(toJSON(github)).event.pull_request.title ", True),
    (" github['sha'] ", True),
    (" github.sha.x ", True),
])
def test_injection_rule_allows_only_named_expressions(expr: str, unsafe: bool) -> None:
    """Only exact SINK_EXPRESSION_ALLOWLIST bodies may appear in a sink."""
    assert sink_expression_allowed(expr) is not unsafe


def test_expression_scanner_respects_string_literals() -> None:
    text = "echo ${{ format('}}', github.event.issue.title) }} ${{ 'it''s }}' }} ${{ x"
    assert expressions(text) == [
        " format('}}', github.event.issue.title) ", " 'it''s }}' ", " x"]


def test_pull_request_jobs_no_secrets() -> None:
    """No pull_request job sees a secret, an OIDC token or an environment."""
    assert_checks_enforced({"pr-secrets", "pr-id-token", "pr-environment"})


def test_violation_report_is_json_serialisable() -> None:
    """Reports stay plain data so a CI step can print them as JSON."""
    found = check_workflow(BAD_DIR / "trigger-banned--workflow_run.yml")
    assert json.loads(json.dumps([v.__dict__ for v in found]))


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
