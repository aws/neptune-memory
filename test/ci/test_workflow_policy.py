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
* The M2 merge-queue trigger (T145; design 5.6, 8.2) has the only two
  exceptions to ``uses-not-pinned`` and ``aws-invocation``, each matched on
  its whole shape. A *queue caller* is a job whose ``uses:`` is exactly
  ``TRUSTED_DISPATCH_CALL`` in a workflow whose sole trigger is
  ``merge_group``: its ``@main`` ref is not a SHA because the nm-gh-queue
  trust pins ``job_workflow_ref`` to ``refs/heads/main``, and any other ref
  would be refused by STS. A *queue step* is a ``run:`` step of a job with
  ``environment: nm-queue`` and no ``uses:`` step, in a workflow whose sole
  trigger is ``workflow_call``: it may make the AWS CLI calls in
  ``QUEUE_AWS_CALLS``, each once and on a line of the exact shape
  ``queue_aws_problems`` names, and set only the ``QUEUE_AWS_ENV``
  variables on the invoke. Every other AWS reference there, in any
  spelling (``\\aws``, ``"aws"``, a path, a variable, ``xargs aws``,
  ``~/.aws``), any ``AWS_`` variable and any interpreter is still an
  ``aws-invocation`` violation (wave-7 b2 review L5).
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
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from tests.repo_identity import GITHUB_SLUG  # noqa: E402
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
    r"|WEB_IDENTITY_TOKEN_FILE|CONFIG_FILE|SHARED_CREDENTIALS_FILE|ENDPOINT_URL\w*"
    r"|CA_BUNDLE)\b|\brole-to-assume\b")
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
        out += _job_checks(where, job_id, job, is_pr, is_queue, wf_shell, ctx, triggers)
    return out


def is_queue_caller(triggers: Iterable[str], job: dict) -> bool:
    """True for the M2 queue caller shape: a ``merge_group``-only workflow's
    job that calls exactly ``TRUSTED_DISPATCH_CALL`` (T145)."""
    return set(triggers) == {"merge_group"} and job.get("uses") == TRUSTED_DISPATCH_CALL


def is_queue_job(triggers: Iterable[str], job: dict) -> bool:
    """True for the M2 queue step's job shape: a ``workflow_call``-only
    workflow's job with ``environment: nm-queue`` and no ``uses:`` step
    (T145). Only its ``run:`` steps get the queue AWS allowance."""
    return (set(triggers) == {"workflow_call"} and job.get("environment") == QUEUE_ENVIRONMENT
            and "uses" not in job and not any("uses" in s for s in _steps(job)))


#: One shell word a queue call line may carry: a literal, a "$VAR", or a
#: quoted run of those; never a substitution, a redirection or a separator.
_QUEUE_WORD = r"""(?:"[A-Za-z0-9_.:/=,+\-\[\]$]*"|'[A-Za-z0-9_.:/=,+\-\[\]]*'|[A-Za-z0-9_.:/=,+\-\[\]$]+)"""
_QUEUE_OPT = rf"--[a-z][a-z-]*\s+{_QUEUE_WORD}"
#: The two queue call lines, as an exact shape: an optional ``name=$( ... )``
#: capture, the credential variables (lambda only), the one call and its
#: ``--option value`` pairs (lambda: then its output file).
_QUEUE_STS_LINE = re.compile(
    rf"\s*(?:(?P<cap>[a-z_][a-z0-9_]*=\$\())?aws sts assume-role-with-web-identity"
    rf"(?P<opts>(?:\s+{_QUEUE_OPT})+)(?(cap)\)|)\s*")
_QUEUE_LAMBDA_LINE = re.compile(
    rf"\s*(?:(?P<cap>[a-z_][a-z0-9_]*=\$\())?(?P<env>(?:AWS_[A-Z_]+={_QUEUE_WORD}\s+)*)"
    rf"aws lambda invoke(?P<opts>(?:\s+{_QUEUE_OPT})+)\s+{_QUEUE_WORD}(?(cap)\)|)\s*")
#: Options each queue call may pass, each at most once.
_QUEUE_STS_OPTS = frozenset({"--region", "--role-arn", "--role-session-name",
                             "--web-identity-token", "--duration-seconds", "--query", "--output"})
_QUEUE_LAMBDA_OPTS = frozenset({"--region", "--function-name", "--cli-binary-format",
                                "--payload", "--query", "--output"})
#: The invoke names a function's ``queue`` alias, as a plain word.
_QUEUE_ALIAS_TARGET = re.compile(r"[A-Za-z0-9-]+:queue")
#: Anything else in a queue step that could reach AWS: the word ``aws``
#: (``\aws``, ``"aws"``, ``/usr/local/bin/aws``, ``a=aws``, ``xargs aws``,
#: ``~/.aws``, ``aws-vault``), any ``AWS_`` variable, and an interpreter
#: that could load an SDK by a computed name. Spellings that build the word
#: at run time are ``_queue_shell_problems``'s; the hash pin is the control.
_QUEUE_AWS_WORD = re.compile(r"(?i)(?<![A-Za-z0-9_])aws(?![A-Za-z0-9_])")
_QUEUE_AWS_VAR = re.compile(r"\bAWS_[A-Za-z0-9_]*")
_QUEUE_INTERPRETER = re.compile(
    r"(?<![\w.-])(?:python[0-9.]*|perl|ruby|node|nodejs|php|deno|bun|pip[0-9.]*|uvx?)(?![\w-])")


def _queue_opts(opts: str) -> list[tuple[str, str]]:
    return re.findall(rf"(--[a-z][a-z-]*)\s+({_QUEUE_WORD})", opts)


#: Commands that run a string or file as code (wave-7 r3 re-review L3):
#: ``eval``, a shell (``bash -c``, ``sh script``), the awk family (its
#: ``system()``), ``source`` / ``.``, and ``env -S``.
_QUEUE_EVALUATORS = frozenset({"eval", "source", ".", "sh", "bash", "zsh", "dash", "ksh",
                               "mksh", "ash", "busybox", "awk", "gawk", "mawk", "nawk"})
#: Words after which the next word is again in command position.
_QUEUE_PREFIX_WORDS = frozenset({"if", "then", "else", "elif", "do", "while", "until", "!",
                                 "time", "{", "}", "command", "builtin", "exec", "nohup",
                                 "xargs", "env", "sudo", "nice"})
_QUEUE_SEPARATORS = frozenset(";|&()`")
_QUEUE_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")


def _queue_words(line: str) -> list:
    """One shell line as segments (split at unquoted ``; | & ( ) ` ``), each
    a list of words; a word is a list of ``(kind, text)`` parts with kind
    ``u`` (unquoted), ``sq`` or ``dq`` (the inside of single or double
    quotes), or ``redir`` for a redirection operator. A lint's view of the
    shell, not a parser: enough to see quote-splitting, unquoted
    backslashes and expansions in command position."""
    segments, words, word = [], [], []

    def end_word():
        nonlocal word
        if word:
            words.append(word)
        word = []

    def end_segment():
        nonlocal words
        end_word()
        if words:
            segments.append(words)
        words = []

    i, n = 0, len(line)
    while i < n:
        c = line[i]
        if c in "'\"":
            j = line.find(c, i + 1)
            j = n if j < 0 else j
            word.append(("sq" if c == "'" else "dq", line[i + 1:j]))
            i = j + 1
        elif c.isspace():
            end_word()
            i += 1
        elif c in _QUEUE_SEPARATORS:
            end_segment()
            i += 1
        elif c in "<>":
            j = i
            while j < n and line[j] in "<>&":
                j += 1
            end_word()
            words.append([("redir", line[i:j])])
            i = j
        else:
            j = i
            while j < n and not (line[j].isspace() or line[j] in "'\"<>"
                                 or line[j] in _QUEUE_SEPARATORS):
                j += 1
            word.append(("u", line[i:j]))
            i = j
    end_segment()
    return segments


def _queue_shell_problems(line: str) -> list[str]:
    """Spellings of a command the word rules cannot see (L3): a word split
    by quotes (``a''ws``), an unquoted backslash (``a\\ws``), an expansion
    in command position (``$x``, ``a$p``, ``$(...)``, ``${...}aws``) and a
    command that evaluates a string (``eval``, ``bash -c``, ``awk``,
    ``env -S``)."""
    out = []
    # A backtick substitution, unless inside single quotes (bash expands it
    # inside double quotes too): its output can be the command.
    if "`" in re.sub(r"'[^']*'", "", line):
        out.append(f"a backtick substitution in the queue step: {_snippet(line)}")
    for segment in _queue_words(line):
        command_next, after_redir = True, False
        for word in segment:
            if word[0][0] == "redir":
                after_redir = True
                continue
            if after_redir:  # a redirection's target is not a command
                after_redir = False
                continue
            # Quote-splitting: an empty quoted part inside a longer word
            # (a""ws), or two parts meeting between word characters ('a''ws',
            # "a"ws, a'ws'). NAME="$v" and "x-$v" are not splits.
            wordy = re.compile(r"\w")
            if len(word) > 1 and (
                    any(k in ("sq", "dq") and not t for k, t in word)
                    or any(wordy.fullmatch(t1[-1:]) and wordy.fullmatch(t2[:1])
                           for (_, t1), (_, t2) in zip(word, word[1:]))):
                out.append(f"a word split by quotes in the queue step: {_snippet(line)}")
            if any(k == "u" and "\\" in t for k, t in word):
                out.append(f"an unquoted backslash in the queue step: {_snippet(line)}")
            plain = "".join(t for k, t in word) if all(k == "u" for k, _ in word) else None
            if plain is not None and plain.rsplit("/", 1)[-1] in _QUEUE_EVALUATORS:
                out.append(f"a command that evaluates a string in the queue step: {plain}")
            if plain == "env":
                i = next(j for j, w in enumerate(segment) if w is word)
                rest = ["".join(t for _, t in w) for w in segment[i + 1:]]
                if any(re.fullmatch(r"-[A-Za-z]*S.*|--split-string(?:=.*)?", r) for r in rest):
                    out.append("env -S in the queue step")
            if not command_next:
                continue
            first = word[0]
            if first[0] == "u" and _QUEUE_ASSIGNMENT.match(first[1]):
                continue  # NAME=value before the command
            if any(k != "sq" and "$" in t for k, t in word):
                out.append(f"an expansion in command position in the queue step: "
                           f"{_snippet(line)}")
            command_next = plain in _QUEUE_PREFIX_WORDS
    return out


def queue_aws_problems(text: str) -> list[str]:
    """Why *text*, a queue step's run script, goes beyond the queue's AWS
    allowance, or [] (wave-7 b2 review L5).

    At most one ``aws sts assume-role-with-web-identity`` line and one
    ``aws lambda invoke`` line of the exact shape ``_QUEUE_*_LINE`` are
    allowed: only their listed options, each once, plain words as values
    (no substitution), the invoke naming a ``:queue`` alias, and only the
    ``QUEUE_AWS_ENV`` variables on the invoke. Every other line (after
    joining backslash continuations) is held to the blanket rule plus the
    word ``aws``, any ``AWS_`` variable, any interpreter, and the shell
    spellings ``_queue_shell_problems`` sees (quote-splitting, an unquoted
    backslash, an expansion in command position, ``eval``, a shell, awk,
    ``env -S``; wave-7 r3 re-review L3).

    This is a lint against the spellings it lists, not a shell parser: a
    reviewer reads the job, and the control is the job's hash pin
    (``ALLOWED_QUEUE_JOB`` in ``test_hosted_install_pinned.py``), which any
    edit of the job breaks. The real file's exact calls are
    ``queue_session_problems``."""
    out = []
    seen = {"sts": 0, "lambda": 0}
    for ln in text.replace("\\\n", " ").splitlines():
        for svc, shape, allowed in (("sts", _QUEUE_STS_LINE, _QUEUE_STS_OPTS),
                                    ("lambda", _QUEUE_LAMBDA_LINE, _QUEUE_LAMBDA_OPTS)):
            m = shape.fullmatch(ln)
            if m is None:
                continue
            seen[svc] += 1
            opts = _queue_opts(m.group("opts"))
            names = [o for o, _ in opts]
            if len(names) != len(set(names)) or not set(names) <= allowed:
                out.append(f"aws {svc}: options {names} outside {sorted(allowed)}")
            if svc == "lambda":
                target = dict(opts).get("--function-name", "")
                if not _QUEUE_ALIAS_TARGET.fullmatch(target):
                    out.append(f"aws lambda invoke names {target!r}, not a :queue alias")
                env = re.findall(r"(AWS_[A-Z_]+)=", m.group("env"))
                if len(env) != len(set(env)) or not set(env) <= QUEUE_AWS_ENV:
                    out.append(f"aws lambda invoke sets {env}")
            break
        else:
            if AWS_SDK.search(ln):
                out.append("AWS SDK in the queue step")
            out += [f"{m.group(0)} in the queue step" for m in _QUEUE_AWS_VAR.finditer(ln)]
            if _QUEUE_AWS_WORD.search(ln):
                out.append(f"an AWS reference outside the two queue calls: {_snippet(ln)}")
            if _QUEUE_INTERPRETER.search(ln):
                out.append(f"an interpreter in the queue step: {_snippet(ln)}")
            out += _queue_shell_problems(ln)
    out += [f"aws {svc} called {n} times" for svc, n in seen.items() if n > 1]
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


def _job_checks(where, job_id, job, is_pr, is_queue, wf_shell, ctx,
                triggers: Iterable[str] = ()) -> list[Violation]:
    out: list[Violation] = []
    trusted = is_queue or str(job_id).startswith("trusted")
    lock = ctx.lock
    # A PR-reachable job never gets either queue exception (force_pr callees).
    queue_job = not is_pr and is_queue_job(triggers, job)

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
        elif not (not is_pr and is_queue_caller(triggers, job)):
            # The queue caller's @main is pinned by the role trust instead.
            out += _remote_uses_checks(w, call, lock)

    for text in _strings({k: v for k, v in job.items() if k != "steps"}):
        out += _text_checks(where, text, run=False)

    out += _steps_checks(where, _steps(job), is_pr, trusted,
                         _default_shell(job) or wf_shell, ctx, queue=queue_job)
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


def _steps_checks(where, steps, is_pr, trusted, default_shell, ctx,
                  queue: bool = False) -> list[Violation]:
    """Checks shared by a job's steps and a composite action's steps.

    *queue* is True only for the steps of a queue job (``is_queue_job``):
    their run scripts are held to ``queue_aws_problems`` instead of the
    blanket aws-invocation ban."""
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
        out += _text_checks(w, script, run=True, queue=queue)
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


def _text_checks(where: str, text: str, run: bool, queue: bool = False) -> list[Violation]:
    """Content rules that apply to any step string; host rules only to run:.

    A queue step's run script (*queue*) may make the queue's AWS calls and
    nothing else (``queue_aws_problems``)."""
    out = []
    if queue and run:
        out += [Violation("aws-invocation", where, p) for p in queue_aws_problems(text)]
    elif AWS_SDK.search(text) or AWS_ENV.search(text) or (run and AWS_CLI.search(text)):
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


# --------------------------------------------------------------------------
# ci.yml and changelog.yml (T56, T165 workflow half; design 5.5 table)
# --------------------------------------------------------------------------
#
# The pull_request lane of design 5.5: lint, reserved-paths,
# generated-up-to-date, unit-h (the generated matrix, with the per-file count
# check), install smoke, the KiroCrew app install-path test, and the
# CHANGELOG check. public-lint is part of that lane too, but its job lives in
# public-lint.yml: ruleset 26510117 requires the check names ``public-lint``
# and ``test-roots``, so each stays produced by exactly one job (the one in
# its own file) and ci.yml adds no job of either name.

CI_YML = WORKFLOWS_DIR / "ci.yml"
CHANGELOG_YML = WORKFLOWS_DIR / "changelog.yml"
REGISTRY = REPO_ROOT / "tests" / "registry.toml"


def _generated_unit_h_matrix() -> dict:
    """The unit-h matrix generated from tests/registry.toml now (it is never
    committed): ``tests/registry_gen.unit_h_matrix``, loaded by path."""
    import importlib.util
    import tomllib

    spec = importlib.util.spec_from_file_location(
        "_wp_registry_gen", REPO_ROOT / "tests" / "registry_gen.py")
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    return gen.unit_h_matrix(tomllib.loads(REGISTRY.read_text(encoding="utf-8")))
HOSTED_LANES = REPO_ROOT / "tests" / "hosted_lanes.py"
# Required status checks of ruleset 26510117 (GitHub Actions app 15368) and
# the one workflow file whose job produces each.
RULESET_REQUIRED_CHECKS = {"public-lint": "public-lint.yml", "test-roots": "test-roots.yml"}
# The ci.yml jobs (check names) of the design 5.5 pull_request lane.
CI_JOBS = frozenset({"lint", "reserved-paths", "generated-up-to-date", "unit-h",
                     "install-smoke", "kirocrew-install-path"})
CHANGELOG_JOB = "changelog"
# What the CHANGELOG job may read: the PR, its issue events (who applied the
# label) and the collaborator permission. Read only (T165).
CHANGELOG_SCOPES = {"contents": "read", "pull-requests": "read", "issues": "read"}
# pull_request activity types that change what the CHANGELOG check reads:
# the body (edited) and the labels (labeled, unlabeled).
CHANGELOG_PR_TYPES = frozenset({"opened", "edited", "synchronize", "reopened",
                                "labeled", "unlabeled"})
# The single future id-token: write job (T145, design 5.6 M2 trigger): the merge_group
# caller of trusted-dispatch.yml at main, never a local ``./`` path.
TRUSTED_DISPATCH_SUFFIX = "/.github/workflows/trusted-dispatch.yml@main"
_LANE_NODE = re.compile(r"tests/hosted_lanes\.py::(test_[a-z0-9_]+)")

# --------------------------------------------------------------------------
# The M2 merge-queue trigger (T145; design 5.6 "M2 trust conditions", 8.2)
# --------------------------------------------------------------------------
#
# merge-queue-dispatch.yml runs on merge_group and has one job: a call to
# trusted-dispatch.yml at @main, the only job repo-wide that may request an
# OIDC token. trusted-dispatch.yml runs on workflow_call only, names the
# nm-queue environment, and has one job with one step that assumes
# nm-gh-queue for 900 s and invokes the broker's queue alias. Role
# nm-gh-queue (the CI stack's CDK, githubQueueTrustConditions) trusts
# exactly job_workflow_ref = OWNER/REPO/.github/workflows/
# trusted-dispatch.yml@refs/heads/main, event_name = merge_group, the
# nm-queue environment's immutable sub, and ref gh-readonly-queue/main/*.

MERGE_QUEUE_DISPATCH_YML = WORKFLOWS_DIR / "merge-queue-dispatch.yml"
TRUSTED_DISPATCH_YML = WORKFLOWS_DIR / "trusted-dispatch.yml"
#: The one job of merge-queue-dispatch.yml, and the one job of trusted-dispatch.yml.
QUEUE_CALLER_JOB = "trusted-dispatch"
QUEUE_DISPATCH_JOB = "dispatch"
#: The exact reusable-workflow call: this repository, at main. The trust pins
#: job_workflow_ref to refs/heads/main, so a SHA or tag ref would be refused.
TRUSTED_DISPATCH_CALL = f"{GITHUB_SLUG}/.github/workflows/trusted-dispatch.yml@main"
#: The GitHub environment the trust's sub names (cred-mech.ts GITHUB_QUEUE_ENVIRONMENT).
QUEUE_ENVIRONMENT = "nm-queue"
#: The environment secret holding the nm-gh-queue role ARN (design 8.2: the
#: only secret of nm-queue, so no account id appears in YAML).
QUEUE_ROLE_SECRET = "NM_GH_QUEUE_ROLE_ARN"
#: The session the step requests (design 5.6 item 7: 15 min). IAM's
#: MaxSessionDuration floor is 3600 s, so nm-gh-queue is built with 3600 and
#: the cap is this DurationSeconds (the CDK's QUEUE_SESSION_SECONDS).
QUEUE_SESSION_SECONDS = 900
#: The broker function and the one alias nm-gh-queue may invoke
#: (roles-control.ts CONTROL_ROLE_NAMES.broker, QUEUE_ALIAS), in CI_REGION.
QUEUE_FUNCTION = "nm-ci-broker:queue"
QUEUE_REGION = "us-east-1"
#: The OIDC audience the trust's aud condition names.
QUEUE_AUDIENCE = "sts.amazonaws.com"
#: The AWS CLI calls the queue step makes, in order; no other AWS call may
#: appear in any workflow (aws-invocation).
QUEUE_AWS_CALLS = (("sts", "assume-role-with-web-identity"), ("lambda", "invoke"))
#: AWS credential variables the queue step may set: the session it assumed,
#: passed to its own lambda invoke.
QUEUE_AWS_ENV = frozenset({"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"})
#: Check names only nm-post may post (ci/trusted/templates.py CHECK_*). A
#: workflow job of one of these names would post a check run the ruleset
#: could count as the trusted verdict.
TRUSTED_CHECK_NAMES = frozenset({"trusted", "trusted-preview", "oss-gate"})
#: Text that writes a check run or a commit status through the API.
_CHECK_API = re.compile(r"(?i)check-runs|check-suites|/statuses/|\bgh\s+api\b")
_AWS_CALL = re.compile(r"(?m)(?:^|[\s;&|(`])aws\s+([a-z0-9-]+)(?:\s+([a-z0-9-]+))?")
# Planted queue caller and callee for the tmp_path tests below.
_CALLER = ("on: merge_group\npermissions: {}\njobs:\n  dispatch:\n"
           "    permissions:\n      id-token: write\n"
           f"    uses: {TRUSTED_DISPATCH_CALL}\n")
_CALLEE = ("on: workflow_call\npermissions: {}\njobs:\n  dispatch:\n"
           "    runs-on: ubuntu-latest\n    environment: nm-queue\n"
           "    permissions:\n      id-token: write\n"
           "    steps:\n      - run: umask 022\n")


def _load(path: Path) -> dict:
    doc = yaml.safe_load(path.read_text())
    assert isinstance(doc, dict), path
    return doc


def _on(doc: dict) -> Any:
    return doc.get("on", doc.get(True))


def _jobs(doc: dict) -> dict:
    jobs = doc.get("jobs")
    return jobs if isinstance(jobs, dict) else {}


def check_names(paths: Iterable[Path]) -> list[tuple[str, str, str, bool]]:
    """``(check name, file, job id, is_matrix)`` for every job in *paths*.

    GitHub names a job's check run after its ``name:`` (or its id); a matrix
    job gets one check run per combination, its name followed by the matrix
    values, so it can never produce the bare name."""
    out = []
    for p in paths:
        for jid, job in _jobs(_load(p)).items():
            job = job if isinstance(job, dict) else {}
            name = str(job.get("name", jid))
            matrix = isinstance(job.get("strategy"), dict) and "matrix" in job["strategy"]
            out.append((name, p.name, str(jid), matrix))
    return out


def single_source_problems(paths: Iterable[Path],
                           required: dict[str, str] = RULESET_REQUIRED_CHECKS) -> list[str]:
    """Why the check names of *paths* are not single-sourced, or [].

    No two jobs anywhere produce the same check name (two workflows with
    one job name post two check runs of that name, and a required check
    would be satisfied by whichever finishes), and each required name is
    produced by exactly one non-matrix job, in the file that owns it."""
    names = check_names(paths)
    problems = []
    seen: dict[str, list[str]] = {}
    for name, f, jid, _ in names:
        seen.setdefault(name, []).append(f"{f}:{jid}")
    problems += [f"check name {n!r} is produced by {len(w)} jobs: {', '.join(w)}"
                 for n, w in sorted(seen.items()) if len(w) > 1]
    for name, owner in sorted(required.items()):
        jobs = [(f, jid, m) for n, f, jid, m in names if n == name]
        if [(f, m) for f, _, m in jobs] != [(owner, False)]:
            problems.append(f"required check {name!r} must come from one non-matrix job in "
                            f"{owner}, got {jobs}")
    return problems


def _job_perms(doc: dict, job: dict) -> Any:
    return job.get("permissions", doc.get("permissions"))


def _grants_id_token(perms: Any) -> bool:
    return perms == "write-all" or (isinstance(perms, dict) and perms.get("id-token") == "write")


def id_token_grants(paths: Iterable[Path]) -> list[tuple[str, str]]:
    """``(file, job id)`` of every job whose token may request an OIDC token."""
    out = []
    for p in paths:
        doc = _load(p)
        for jid, job in _jobs(doc).items():
            job = job if isinstance(job, dict) else {}
            if _grants_id_token(_job_perms(doc, job)):
                out.append((p.name, str(jid)))
    return out


def id_token_problems(paths: Iterable[Path]) -> list[str]:
    """Why the repository's ``id-token: write`` grants break the rule, or [].

    At most one job repo-wide may request an OIDC token, the merge_group
    caller of trusted-dispatch.yml at main (T145): a workflow whose sole
    trigger is merge_group, a job that is a ``uses:`` call to exactly
    ``TRUSTED_DISPATCH_CALL``. Its callee needs the grant too (a called
    job gets no more than it asks for, and never more than the caller
    granted), so one more job may hold it: the job of trusted-dispatch.yml
    whose sole trigger is workflow_call, with ``environment: nm-queue``.
    ci.yml and every pull_request workflow request none."""
    callers, callees, problems = [], [], []
    for p in paths:
        doc = _load(p)
        triggers = _triggers(doc)
        if _grants_id_token(doc.get("permissions")):
            problems.append(f"{p.name}: id-token at workflow level")
        for jid, job in _jobs(doc).items():
            job = job if isinstance(job, dict) else {}
            if not _grants_id_token(_job_perms(doc, job)):
                continue
            where = f"{p.name}:{jid}"
            if p.name != "ci.yml" and is_queue_caller(triggers, job):
                callers.append(where)
            elif p.name == TRUSTED_DISPATCH_YML.name and is_queue_job(triggers, job):
                callees.append(where)
            else:
                problems.append(f"{where}: only the merge_group caller of "
                                f"trusted-dispatch.yml@main may request id-token")
    if len(callers) > 1:
        problems.append(f"{len(callers)} jobs request id-token, at most one may: {callers}")
    if len(callees) > 1:
        problems.append(f"{len(callees)} trusted-dispatch.yml jobs request id-token: {callees}")
    return problems


def queue_calls(paths: Iterable[Path]) -> list[tuple[str, str, str]]:
    """``(file, job id, uses)`` of every job or step that names trusted-dispatch.yml."""
    out = []
    for p in paths:
        for jid, job in _jobs(_load(p)).items():
            job = job if isinstance(job, dict) else {}
            refs = [job.get("uses")] + [s.get("uses") for s in _steps(job)]
            out += [(p.name, str(jid), u) for u in refs
                    if isinstance(u, str) and "trusted-dispatch" in u]
    return out


def environment_names(paths: Iterable[Path]) -> list[tuple[str, str, Any]]:
    """``(file, job id, environment)`` of every job that names an environment."""
    return [(p.name, str(jid), job["environment"]) for p in paths
            for jid, job in _jobs(_load(p)).items()
            if isinstance(job, dict) and "environment" in job]


def trusted_check_problems(paths: Iterable[Path]) -> list[str]:
    """Why a workflow could post a check that only nm-post may post, or []:
    a job whose check name or id is in ``TRUSTED_CHECK_NAMES``, a checks or
    statuses write scope, or run text that calls the checks or statuses API."""
    problems = []
    for name, f, jid, _ in check_names(paths):
        if name in TRUSTED_CHECK_NAMES or jid in TRUSTED_CHECK_NAMES:
            problems.append(f"{f}:{jid}: job posts the check name {name!r}, which only nm-post posts")
    for p in paths:
        doc = _load(p)
        for perms_where, perms in [(p.name, doc.get("permissions"))] + [
                (f"{p.name}:{jid}", j.get("permissions")) for jid, j in _jobs(doc).items()
                if isinstance(j, dict)]:
            if perms == "write-all" or isinstance(perms, dict) and any(
                    perms.get(s) == "write" for s in ("checks", "statuses")):
                problems.append(f"{perms_where}: checks or statuses write")
        for jid, job in _jobs(doc).items():
            for s in _steps(job if isinstance(job, dict) else {}):
                if isinstance(s.get("run"), str) and _CHECK_API.search(s["run"]):
                    problems.append(f"{p.name}:{jid}: run text calls the checks or statuses API")
    return problems


def _run_text(job: dict) -> str:
    return "\n".join(s["run"] for s in _steps(job) if isinstance(s.get("run"), str))


def queue_session_problems(text: str) -> list[str]:
    """Why the queue step's run *text* does not request exactly the
    ``QUEUE_SESSION_SECONDS`` session for nm-gh-queue and invoke exactly the
    broker queue alias, or []."""
    problems = []
    calls = _AWS_CALL.findall(text)
    if tuple(calls) != QUEUE_AWS_CALLS:
        problems.append(f"AWS calls {calls}, want exactly {list(QUEUE_AWS_CALLS)}")
    durations = re.findall(r"--duration-seconds[ =](\S+)", text)
    if durations != [str(QUEUE_SESSION_SECONDS)]:
        problems.append(f"--duration-seconds {durations}, want [{QUEUE_SESSION_SECONDS!r}] once")
    lines = {svc: [ln for ln in text.splitlines() if _AWS_CALL.search(ln)
                   and f"aws {svc} " in ln] for svc in ("sts", "lambda")}
    sts, lam = (lines["sts"] or [""])[0], (lines["lambda"] or [""])[0]
    if f'--role-arn "${QUEUE_ROLE_SECRET}"' not in sts:
        problems.append(f"the assume-role call does not take its role from ${QUEUE_ROLE_SECRET}")
    if f"--function-name {QUEUE_FUNCTION} " not in lam:
        problems.append(f"the invoke does not name {QUEUE_FUNCTION}")
    for svc, ln in (("sts", sts), ("lambda", lam)):
        if f"--region {QUEUE_REGION} " not in ln:
            problems.append(f"aws {svc} does not pin --region {QUEUE_REGION}")
    if text.count(f"audience={QUEUE_AUDIENCE}") != 1:
        problems.append(f"the OIDC token request does not name audience={QUEUE_AUDIENCE} once")
    return problems


def lane_nodes(job: dict) -> list[str]:
    """The ``tests/hosted_lanes.py`` test functions a job's run steps name."""
    return [m.group(1) for s in _steps(job) if isinstance(s.get("run"), str)
            for m in _LANE_NODE.finditer(s["run"])]


def workflows_without_a_run(paths: Iterable[Path]) -> list[str]:
    """Workflows with no job that runs anything: no run step, and no job
    that is the queue caller (whose run steps are trusted-dispatch.yml's,
    T145). Any other uses-only workflow counts as running nothing."""
    out = []
    for p in paths:
        doc = _load(p)
        jobs = [j for j in _jobs(doc).values() if isinstance(j, dict)]
        runs = [s for j in jobs for s in _steps(j) if isinstance(s.get("run"), str)]
        if not runs and not any(is_queue_caller(_triggers(doc), j) for j in jobs):
            out.append(p.name)
    return out


def test_at_least_one_real_workflow_exists() -> None:
    """The repository ships ci.yml, and every workflow has a job that runs."""
    names = [p.name for p in repo_workflows()]
    assert "ci.yml" in names, names
    assert workflows_without_a_run(repo_workflows()) == []


@pytest.mark.parametrize("text, runs", [
    (_CALLER, True),
    (_CALLER.replace(TRUSTED_DISPATCH_CALL, "o/r/.github/workflows/x.yml@" + "a" * 40), False),
    (_CALLER.replace("on: merge_group", "on: push"), False),
    ("on: push\npermissions: {}\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n"
     "      - uses: a/b@" + "0" * 40 + "\n", False),
])
def test_a_workflow_with_no_run_step_is_found(tmp_path: Path, text: str, runs: bool) -> None:
    (tmp_path / "w.yml").write_text(text)
    assert (workflows_without_a_run([tmp_path / "w.yml"]) == []) is runs


def test_ci_yml_triggers_and_token() -> None:
    """pull_request, merge_group, push to main and workflow_dispatch; top-level
    permissions {} and contents: read on every job; no id-token, no
    environment, no secrets (R10a)."""
    doc = _load(CI_YML)
    assert _on(doc) == {"pull_request": None, "merge_group": None,
                        "push": {"branches": ["main"]}, "workflow_dispatch": None}, _on(doc)
    assert doc["permissions"] == {}
    for jid, job in _jobs(doc).items():
        assert job.get("permissions") == {"contents": "read"}, jid
        assert "environment" not in job and "secrets" not in job, jid
        assert not [t for t in _strings(job) if "secrets." in t], jid


def test_ci_yml_has_the_design_jobs_and_no_required_check_job() -> None:
    doc = _load(CI_YML)
    names = {str(j.get("name", jid)) for jid, j in _jobs(doc).items()}
    assert names == CI_JOBS, names
    assert not names & set(RULESET_REQUIRED_CHECKS)


def test_required_check_names_are_single_sourced() -> None:
    """``public-lint`` and ``test-roots`` (ruleset 26510117) each come from one
    job, and no check name is produced twice anywhere."""
    assert single_source_problems(repo_workflows()) == []


@pytest.mark.parametrize("extra, problem", [
    ("jobs:\n  public-lint:\n    runs-on: ubuntu-latest\n", "produced by 2 jobs"),
    ("jobs:\n  other:\n    name: test-roots\n    runs-on: ubuntu-latest\n", "produced by 2 jobs"),
    ("jobs:\n  a:\n    name: lint\n    runs-on: ubuntu-latest\n"
     "  b:\n    name: lint\n    runs-on: ubuntu-latest\n", "'lint' is produced by 2 jobs"),
])
def test_single_source_check_catches_a_duplicate(tmp_path: Path, extra: str, problem: str) -> None:
    for name in RULESET_REQUIRED_CHECKS.values():
        (tmp_path / name).write_text((WORKFLOWS_DIR / name).read_text())
    (tmp_path / "dup.yml").write_text("on: pull_request\npermissions: {}\n" + extra)
    found = single_source_problems(sorted(tmp_path.iterdir()))
    assert any(problem in p for p in found), found


def test_single_source_check_catches_a_moved_or_matrix_required_check(tmp_path: Path) -> None:
    (tmp_path / "public-lint.yml").write_text(
        "on: pull_request\njobs:\n  public-lint:\n    strategy:\n      matrix:\n"
        "        x: [1]\n    runs-on: ubuntu-latest\n")
    found = single_source_problems([tmp_path / "public-lint.yml"])
    assert any("public-lint" in p and "non-matrix" in p for p in found), found
    assert any("test-roots" in p for p in found), found


def test_unit_h_matrix_equals_generated_matrix() -> None:
    """The unit-h job's matrix is the one tests/registry.toml generates, and
    the literals the allowlist needs (runner, Python) equal its only values."""
    want = _generated_unit_h_matrix()["matrix"]
    job = _jobs(_load(CI_YML))["unit-h"]
    assert job["strategy"] == {"fail-fast": False, "matrix": want}
    assert want["os"] == [job["runs-on"]], (want["os"], job["runs-on"])
    pythons = [s["with"]["python-version"] for s in _steps(job)
               if str(s.get("uses", "")).startswith("actions/setup-python@")]
    assert pythons == want["python"], pythons
    # The group reaches the lane only through the one step's env:.
    assert "env" not in job
    envs = [s.get("env") for s in _steps(job) if s.get("env")]
    assert envs == [{"NM_UNIT_H_GROUP": "${{ matrix.group }}"}], envs
    assert lane_nodes(job) == ["test_unit_h_group"]


def test_every_ci_job_runs_one_hosted_lane_that_exists() -> None:
    """Each job's check is one test function of tests/hosted_lanes.py, named
    by node id, so the job and its logic cannot drift apart."""
    text = HOSTED_LANES.read_text()
    docs = [_load(CI_YML), _load(CHANGELOG_YML)]
    nodes = [n for d in docs for j in _jobs(d).values() for n in lane_nodes(j)]
    assert len(nodes) == len(set(nodes)) == len(CI_JOBS) + 1, nodes
    for n in nodes:
        assert re.search(rf"(?m)^def {n}\(", text), n


def test_only_the_merge_group_caller_may_request_id_token() -> None:
    """Repo-wide: the policy admits exactly T145's merge_group caller of
    trusted-dispatch.yml@main and that callee's one job, and no other job
    requests id-token."""
    assert id_token_problems(repo_workflows()) == []


@pytest.mark.parametrize("files, ok", [
    ({"q.yml": _CALLER}, True),
    ({"q.yml": _CALLER, "q2.yml": _CALLER}, False),
    ({"q.yml": _CALLER.replace(f"{GITHUB_SLUG}/.github", "./.github")}, False),
    ({"q.yml": _CALLER.replace(GITHUB_SLUG, "o/r")}, False),
    ({"q.yml": _CALLER.replace("@main", "@v1")}, False),
    ({"q.yml": _CALLER.replace("on: merge_group", "on: [merge_group, pull_request]")}, False),
    ({"q.yml": _CALLER.replace("on: merge_group", "on: push")}, False),
    ({"ci.yml": _CALLER}, False),
    ({"q.yml": "on: merge_group\npermissions:\n  id-token: write\njobs:\n  j:\n"
               f"    uses: {TRUSTED_DISPATCH_CALL}\n"}, False),
    ({"q.yml": "on: merge_group\npermissions: {}\njobs:\n  j:\n    permissions: write-all\n"
               "    runs-on: ubuntu-latest\n"}, False),
    # The callee: only trusted-dispatch.yml's workflow_call job on nm-queue.
    ({"q.yml": _CALLER, "trusted-dispatch.yml": _CALLEE}, True),
    ({"q.yml": _CALLER, "other.yml": _CALLEE}, False),
    ({"trusted-dispatch.yml": _CALLEE.replace("on: workflow_call", "on: [workflow_call, push]")},
     False),
    ({"trusted-dispatch.yml": _CALLEE.replace("    environment: nm-queue\n", "")}, False),
    ({"trusted-dispatch.yml": _CALLEE.replace("nm-queue", "prod")}, False),
    ({"trusted-dispatch.yml": _CALLEE.replace("      - run: umask 022\n",
                                              "      - uses: a/b@" + "0" * 40 + "\n")}, False),
    ({"trusted-dispatch.yml": _CALLEE + _CALLEE.split("jobs:\n", 1)[1].replace("dispatch:",
                                                                              "again:")}, False),
])
def test_id_token_rule_admits_only_the_trusted_dispatch_caller(tmp_path: Path, files, ok) -> None:
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    found = id_token_problems(sorted(tmp_path.iterdir()))
    assert (found == []) is ok, found


# --- T145: the M2 merge-queue trigger -----------------------------------------


def test_only_merge_group_caller_requests_id_token() -> None:
    """The repository ships the caller: exactly two jobs hold id-token, the
    merge_group caller and the trusted-dispatch.yml job it calls, and the
    caller is a bare ``uses:`` call (no ``with:``, no ``secrets:``, no
    ``if:``) in a merge_group-only workflow with ``permissions: {}``."""
    assert id_token_problems(repo_workflows()) == []
    assert id_token_grants(repo_workflows()) == [
        (MERGE_QUEUE_DISPATCH_YML.name, QUEUE_CALLER_JOB),
        (TRUSTED_DISPATCH_YML.name, QUEUE_DISPATCH_JOB)]
    doc = _load(MERGE_QUEUE_DISPATCH_YML)
    assert _on(doc) == {"merge_group": {"types": ["checks_requested"]}}, _on(doc)
    assert doc["permissions"] == {}
    assert _jobs(doc) == {QUEUE_CALLER_JOB: {"permissions": {"id-token": "write"},
                                             "uses": TRUSTED_DISPATCH_CALL}}, _jobs(doc)


def test_trusted_dispatch_called_at_main_never_local_path() -> None:
    """trusted-dispatch.yml is called once, from merge-queue-dispatch.yml,
    as ``aws/neptune-memory/...@main``: never ``./``, another ref or another
    repository, which would carry a job_workflow_ref the trust refuses."""
    assert TRUSTED_DISPATCH_CALL == f"{GITHUB_SLUG}{TRUSTED_DISPATCH_SUFFIX}"
    assert queue_calls(repo_workflows()) == [
        (MERGE_QUEUE_DISPATCH_YML.name, QUEUE_CALLER_JOB, TRUSTED_DISPATCH_CALL)]


@pytest.mark.parametrize("uses", [
    "./.github/workflows/trusted-dispatch.yml",
    f"{GITHUB_SLUG}/.github/workflows/trusted-dispatch.yml@" + "a" * 40,
    f"{GITHUB_SLUG}/.github/workflows/trusted-dispatch.yml@refs/heads/main",
    "example-org/neptune-memory/.github/workflows/trusted-dispatch.yml@main",
])
def test_a_queue_call_at_another_ref_or_path_is_not_the_caller(tmp_path: Path, uses: str) -> None:
    (tmp_path / "q.yml").write_text(_CALLER.replace(TRUSTED_DISPATCH_CALL, uses))
    assert queue_calls([tmp_path / "q.yml"]) != [("q.yml", "dispatch", TRUSTED_DISPATCH_CALL)]
    assert id_token_problems([tmp_path / "q.yml"]), uses


def test_trusted_dispatch_workflow_call_only_no_checkout_no_interpolation() -> None:
    """trusted-dispatch.yml runs on workflow_call only (no inputs, no
    secrets passed in), has one job with one run step and no ``uses:`` at
    all (no checkout, no action), and the only expression in the file is
    the role secret mapped through that step's ``env:``."""
    doc = _load(TRUSTED_DISPATCH_YML)
    assert _on(doc) == {"workflow_call": None}, _on(doc)
    assert doc["permissions"] == {}
    assert list(_jobs(doc)) == [QUEUE_DISPATCH_JOB]
    job = _jobs(doc)[QUEUE_DISPATCH_JOB]
    assert set(job) == {"runs-on", "timeout-minutes", "environment", "permissions", "steps"}, set(job)
    assert job["runs-on"] == "ubuntu-latest"
    assert job["permissions"] == {"id-token": "write"}
    steps = _steps(job)
    assert len(steps) == len(job["steps"]) == 1
    step = steps[0]
    assert set(step) == {"name", "env", "run"}, set(step)
    assert expressions(step["run"]) == []
    assert step["env"] == {QUEUE_ROLE_SECRET: f"${{{{ secrets.{QUEUE_ROLE_SECRET} }}}}"}
    every = [e for t in _strings(doc) for e in expressions(t)]
    assert ["".join(e.split()) for e in every] == [f"secrets.{QUEUE_ROLE_SECRET}"], every
    assert check_workflow(TRUSTED_DISPATCH_YML, load_actions_lock(ACTIONS_LOCK)) == []


def test_trusted_dispatch_checks_the_queue_ref_before_any_request() -> None:
    """The step refuses anything but a merge_group run on main's merge-queue
    ref and a 40-hex SHA before it requests a token. The patterns are the
    broker's (ci/trusted/broker/validate.py ``ref`` and ``sha``), so the
    payload it builds from them is already one the queue alias accepts."""
    run = _steps(_jobs(_load(TRUSTED_DISPATCH_YML))[QUEUE_DISPATCH_JOB])[0]["run"]
    lines = run.splitlines()
    assert lines[0] == "umask 022" and lines[1] == "set -euo pipefail", lines[:2]
    assert ("ref_re='^refs/heads/gh-readonly-queue/main/pr-[1-9][0-9]{0,19}-[0-9a-f]{40}$'"
            in lines)
    assert "sha_re='^[0-9a-f]{40}$'" in lines
    first_request = next(i for i, ln in enumerate(lines) if "curl" in ln)
    guards = [i for i, ln in enumerate(lines)
              if ln.startswith("[[ ") and ("|| { echo" in ln and "exit 1; }" in ln)]
    for var in ('"$GITHUB_EVENT_NAME" == merge_group', '"$GITHUB_REF" =~ $ref_re',
                '"$GITHUB_SHA" =~ $sha_re', f'-n "${QUEUE_ROLE_SECRET}"'):
        at = [i for i in guards if var in lines[i]]
        assert at and at[0] < first_request, var
    assert """payload=$(printf '{"ref":"%s","sha":"%s"}' "$GITHUB_REF" "$GITHUB_SHA")""" in lines


def test_trusted_dispatch_masks_the_account_id_before_any_aws_call() -> None:
    """GitHub masks the role-ARN secret only as a whole string, while an
    AWS CLI error (AccessDenied on the invoke, say) prints the caller and
    resource ARNs. The step masks the account id, field 5 of the role ARN,
    before its first AWS call, so a public log never shows it (design 8.2:
    no account id in YAML or logs). It also masks the token and the two
    secret halves of the session as soon as it holds them."""
    run = _steps(_jobs(_load(TRUSTED_DISPATCH_YML))[QUEUE_DISPATCH_JOB])[0]["run"]
    lines = run.splitlines()
    acct = f'account_id=$(cut -d: -f5 <<< "${QUEUE_ROLE_SECRET}")'
    assert acct in lines, lines
    mask = lines.index(acct) + 1
    assert lines[mask] == 'echo "::add-mask::$account_id"', lines[mask]
    assert lines[mask + 1].startswith('[[ "$account_id" =~ ^[0-9]{12}$ ]] ||'), lines[mask + 1]
    first_aws = next(i for i, ln in enumerate(lines) if _AWS_CALL.search(ln))
    assert mask < first_aws
    # The access key id is masked too: it encodes the account id (wave-7 b2
    # review L6).
    for var, after in (("token", "token=$("), ("key_id", "read -r "),
                       ("secret_key", "read -r "), ("session_token", "read -r ")):
        held = next(i for i, ln in enumerate(lines) if ln.startswith(after))
        assert lines.index(f'echo "::add-mask::${var}"') > held, var
        nxt = next(i for i, ln in enumerate(lines) if i > held and _AWS_CALL.search(ln)) \
            if any(_AWS_CALL.search(ln) for ln in lines[held + 1:]) else len(lines)
        assert lines.index(f'echo "::add-mask::${var}"') < nxt, var


_GOOD_REF = "refs/heads/gh-readonly-queue/main/pr-12-" + "b" * 40
_GOOD_SHA = "c" * 40
_ROLE_ARN = "arn:aws:iam::123456789012:role/nm-gh-queue"
# Stubs for the three external tools the step calls. Each records its
# argv (NUL-separated, one record per line) and, for aws, the credential
# variables it was given; nothing reaches a network.
# curl and jq run at once (one pipeline), so a record is built in its own
# file and appended with a single write, never interleaved.
_STUB = """#!/bin/bash
rec=$(mktemp "$STUB_DIR/rec.XXXXXX")
{ printf '%s\\0' "$(basename "$0")" "$@"; printf '\\n'; } > "$rec"
cat "$rec" >> "$STUB_LOG"
rm -f "$rec"
case "$(basename "$0") $1 $2" in
  "curl "*) printf '{"value":"jwt-token-value"}' ;;
  "jq "*) read -r line; [[ "$line" == '{"value":"jwt-token-value"}' ]] && echo jwt-token-value ;;
  "aws sts assume-role-with-web-identity")
    for a in "$@"; do [[ "$a" == file://* ]] && cat "${a#file://}" > "$STUB_DIR/token-seen"; done
    printf 'AKIDEXAMPLE\\tSECRETEXAMPLE\\tSESSIONEXAMPLE\\n' ;;
  "aws lambda invoke")
    printf '%s %s %s\\n' "$AWS_ACCESS_KEY_ID" "$AWS_SECRET_ACCESS_KEY" "$AWS_SESSION_TOKEN" \\
      > "$STUB_DIR/lambda-creds"
    echo "$STUB_FUNCTION_ERROR" ;;
  *) exit 99 ;;
esac
"""


def _run_dispatch_step(tmp_path: Path, **env: str):
    """Run trusted-dispatch.yml's step under bash with stub curl, jq and
    aws first on PATH; ``(returncode, stdout, calls)``."""
    import shutil
    import subprocess
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not on PATH")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for tool in ("curl", "jq", "aws"):
        (stubs / tool).write_text(_STUB)
        (stubs / tool).chmod(0o755)
    run = _steps(_jobs(_load(TRUSTED_DISPATCH_YML))[QUEUE_DISPATCH_JOB])[0]["run"]
    (tmp_path / "step.sh").write_text(run)
    base = {"PATH": f"{stubs}:/usr/bin:/bin", "STUB_LOG": str(tmp_path / "calls"),
            "STUB_DIR": str(tmp_path), "STUB_FUNCTION_ERROR": "None", "TMPDIR": str(tmp_path),
            "GITHUB_EVENT_NAME": "merge_group", "GITHUB_REF": _GOOD_REF, "GITHUB_SHA": _GOOD_SHA,
            "GITHUB_RUN_ID": "1", "GITHUB_RUN_ATTEMPT": "1", QUEUE_ROLE_SECRET: _ROLE_ARN,
            "ACTIONS_ID_TOKEN_REQUEST_URL": "https://example.invalid/token?x=1",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-token"}
    base.update(env)
    # GitHub runs run: as bash --noprofile --norc -eo pipefail {0}.
    p = subprocess.run([bash, "--noprofile", "--norc", "-eo", "pipefail", str(tmp_path / "step.sh")],
                       cwd=tmp_path, env=base, capture_output=True, text=True, timeout=60)
    log = tmp_path / "calls"
    calls = [ln.split("\0")[:-1] for ln in log.read_text().splitlines()] if log.exists() else []
    return p.returncode, p.stdout, calls


def test_trusted_dispatch_step_runs_the_queue_calls_under_bash(tmp_path: Path) -> None:
    """End to end under real bash (stub tools): one token request for the
    sts.amazonaws.com audience, the token passed to sts as a file, a 900 s
    session, the session handed only to the lambda call, the payload the
    queue alias parses, and every secret masked."""
    rc, out, calls = _run_dispatch_step(tmp_path)
    assert rc == 0, (out, calls)
    # curl | jq is one pipeline, so those two log in either order.
    assert sorted(c[0] for c in calls[:2]) == ["curl", "jq"], calls
    assert [c[:3] for c in calls[2:]] == [["aws", "sts", "assume-role-with-web-identity"],
                                          ["aws", "lambda", "invoke"]], calls
    curl = next(c for c in calls if c[0] == "curl")
    sts, lam = calls[2:]
    assert curl[-1] == "https://example.invalid/token?x=1&audience=sts.amazonaws.com", curl
    assert "Authorization: bearer request-token" in curl, curl
    assert sts[sts.index("--duration-seconds") + 1] == str(QUEUE_SESSION_SECONDS), sts
    assert sts[sts.index("--role-arn") + 1] == _ROLE_ARN, sts
    assert sts[sts.index("--region") + 1] == QUEUE_REGION, sts
    assert sts[sts.index("--web-identity-token") + 1].startswith("file://"), sts
    assert (tmp_path / "token-seen").read_text() == "jwt-token-value"
    assert lam[lam.index("--function-name") + 1] == QUEUE_FUNCTION, lam
    assert lam[lam.index("--region") + 1] == QUEUE_REGION, lam
    assert json.loads(lam[lam.index("--payload") + 1]) == {"ref": _GOOD_REF, "sha": _GOOD_SHA}
    assert (tmp_path / "lambda-creds").read_text().split() == [
        "AKIDEXAMPLE", "SECRETEXAMPLE", "SESSIONEXAMPLE"]
    masks = {ln.split("::add-mask::", 1)[1] for ln in out.splitlines() if "::add-mask::" in ln}
    # The access key id too: an ASIA key id encodes the account id (L6).
    assert masks == {"123456789012", "jwt-token-value", "AKIDEXAMPLE", "SECRETEXAMPLE",
                     "SESSIONEXAMPLE"}, out
    # The token file is removed once sts has read it.
    assert not [p for p in tmp_path.iterdir() if p.name.startswith("tmp.") and
                p.read_text() == "jwt-token-value"]


@pytest.mark.parametrize("env", [
    {"GITHUB_EVENT_NAME": "pull_request"},
    {"GITHUB_EVENT_NAME": "push"},
    {"GITHUB_REF": "refs/heads/main"},
    {"GITHUB_REF": "refs/heads/gh-readonly-queue/main/pr-0-" + "b" * 40},
    {"GITHUB_REF": "refs/heads/gh-readonly-queue/other/pr-1-" + "b" * 40},
    {"GITHUB_REF": _GOOD_REF + "\n"},
    {"GITHUB_REF": _GOOD_REF + '","x":"y'},
    {"GITHUB_SHA": "C" * 40},
    {"GITHUB_SHA": "c" * 39},
    {QUEUE_ROLE_SECRET: ""},
    {QUEUE_ROLE_SECRET: "not-an-arn"},
])
def test_trusted_dispatch_step_refuses_before_any_request(tmp_path: Path, env: dict) -> None:
    """A run that is not merge_group, a ref or SHA outside the broker's
    patterns, or a missing or malformed role secret exits 1 before it
    requests a token or calls AWS."""
    rc, out, calls = _run_dispatch_step(tmp_path, **env)
    assert rc == 1 and calls == [], (env, rc, out, calls)


def test_trusted_dispatch_step_fails_when_the_alias_returns_an_error(tmp_path: Path) -> None:
    rc, out, calls = _run_dispatch_step(tmp_path, STUB_FUNCTION_ERROR="Unhandled")
    assert rc == 1 and "returned an error" in out and len(calls) == 4, (rc, out, calls)


def test_only_trusted_dispatch_names_environment_nm_queue() -> None:
    """Only trusted-dispatch.yml's job names an environment, and it is
    nm-queue; no other workflow names nm-queue or reads any secret."""
    assert environment_names(repo_workflows()) == [
        (TRUSTED_DISPATCH_YML.name, QUEUE_DISPATCH_JOB, QUEUE_ENVIRONMENT)]
    for p in repo_workflows():
        if p == TRUSTED_DISPATCH_YML:
            continue
        doc = _load(p)
        assert not [t for t in _strings(doc) if QUEUE_ENVIRONMENT in t], p.name
        assert not [e for t in _strings(doc) for e in expressions(t) if SECRETS_REF.search(e)], p.name


@pytest.mark.parametrize("extra", [
    "jobs:\n  j:\n    runs-on: ubuntu-latest\n    environment: nm-queue\n",
    "jobs:\n  j:\n    runs-on: ubuntu-latest\n    environment:\n      name: nm-queue\n",
])
def test_a_second_nm_queue_environment_is_found(tmp_path: Path, extra: str) -> None:
    (tmp_path / "x.yml").write_text("on: push\npermissions: {}\n" + extra)
    names = environment_names([tmp_path / "x.yml"])
    assert names and QUEUE_ENVIRONMENT in str(names[0][2]), names


def test_no_workflow_posts_a_trusted_check() -> None:
    """No workflow job is named like a check only nm-post posts (trusted,
    trusted-preview, oss-gate), none holds checks or statuses write, and no
    run step calls the checks or statuses API: the trusted verdict comes
    only from nm-post, never from the queue job's own result."""
    assert trusted_check_problems(repo_workflows()) == []


@pytest.mark.parametrize("text, problem", [
    ("on: merge_group\npermissions: {}\njobs:\n  trusted:\n    runs-on: ubuntu-latest\n",
     "check name 'trusted'"),
    ("on: merge_group\npermissions: {}\njobs:\n  j:\n    name: oss-gate\n    runs-on: ubuntu-latest\n",
     "check name 'oss-gate'"),
    ("on: merge_group\npermissions: {}\njobs:\n  j:\n    name: trusted-preview\n"
     "    runs-on: ubuntu-latest\n", "check name 'trusted-preview'"),
    ("on: merge_group\npermissions: {}\njobs:\n  j:\n    permissions:\n      checks: write\n"
     "    runs-on: ubuntu-latest\n", "checks or statuses write"),
    ("on: merge_group\npermissions: write-all\njobs:\n  j:\n    runs-on: ubuntu-latest\n",
     "checks or statuses write"),
    ("on: merge_group\npermissions: {}\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n"
     "      - run: gh api repos/o/r/check-runs -f name=x\n", "checks or statuses API"),
    ("on: merge_group\npermissions: {}\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n"
     "      - run: curl -X POST https://api.github.com/repos/o/r/statuses/abc\n",
     "checks or statuses API"),
])
def test_trusted_check_rule_catches_each_way_to_post(tmp_path: Path, text: str, problem: str) -> None:
    (tmp_path / "x.yml").write_text(text)
    found = trusted_check_problems([tmp_path / "x.yml"])
    assert any(problem in p for p in found), found


def test_trusted_dispatch_requests_900_second_session() -> None:
    """The step assumes nm-gh-queue with --duration-seconds 900 (the 15 min
    session of design 5.6 item 7; IAM's role floor is 3600 s, T178) and then
    invokes only the broker's queue alias, both in CI_REGION; it requests
    its OIDC token for the sts.amazonaws.com audience the trust names."""
    job = _jobs(_load(TRUSTED_DISPATCH_YML))[QUEUE_DISPATCH_JOB]
    assert queue_session_problems(_run_text(job)) == []


@pytest.mark.parametrize("edit, problem", [
    (("--duration-seconds 900", "--duration-seconds 3600"), "--duration-seconds"),
    (("--duration-seconds 900 ", ""), "--duration-seconds"),
    (("nm-ci-broker:queue", "nm-ci-broker:poll"), "does not name nm-ci-broker:queue"),
    (("nm-ci-broker:queue", "nm-ci-broker"), "does not name nm-ci-broker:queue"),
    (("--region us-east-1 --role-arn", "--role-arn"), "aws sts does not pin --region"),
    (("audience=sts.amazonaws.com", "audience=other"), "audience=sts.amazonaws.com"),
    (('--role-arn "$NM_GH_QUEUE_ROLE_ARN"', '--role-arn "$OTHER"'), "role from $NM_GH_QUEUE_ROLE_ARN"),
    (("aws lambda invoke", "aws lambda invoke-async"), "AWS calls"),
])
def test_queue_session_rule_catches_each_change(edit, problem) -> None:
    job = _jobs(_load(TRUSTED_DISPATCH_YML))[QUEUE_DISPATCH_JOB]
    text = _run_text(job)
    assert edit[0] in text, edit
    found = queue_session_problems(text.replace(edit[0], edit[1], 1))
    assert any(problem in p for p in found), found


def _good_queue_text() -> str:
    return _run_text(_jobs(_load(GOOD_DIR / "queue-dispatch.yml"))["dispatch"])


def test_the_queue_shapes_have_no_queue_aws_problems() -> None:
    real = _run_text(_jobs(_load(TRUSTED_DISPATCH_YML))[QUEUE_DISPATCH_JOB])
    assert queue_aws_problems(real) == []
    assert queue_aws_problems(_good_queue_text()) == []


@pytest.mark.parametrize("line", [
    # Wave-7 b2 trusted-lane review L5: each of these passed the narrowed rule.
    "\\aws s3 ls",
    '"aws" s3 ls',
    "a=aws; $a s3 ls",
    "/usr/local/bin/aws s3 ls",
    "aws \\\n  s3 ls",
    "echo s3 ls | xargs aws",
    "python3 -c \"__import__('bo'+'to3')\"",
    "aws lambda invoke --function-name nm-ci-broker:poll x",
    "AWS_CONFIG_FILE=/tmp/c aws lambda invoke --function-name example-fn:queue o",
    "AWS_SHARED_CREDENTIALS_FILE=/tmp/c true",
    "AWS_ENDPOINT_URL_LAMBDA=https://example.invalid true",
    "AWS_CA_BUNDLE=/tmp/ca true",
    "mkdir -p ~/.aws && printf x > ~/.aws/credentials",
    "aws-vault exec x -- true",
    "AWS_ACCESS_KEY_ID=a true",
    "aws sts get-caller-identity",
])
def test_queue_rule_refuses_other_aws_spellings(line) -> None:
    assert queue_aws_problems(_good_queue_text() + "\n" + line), line


@pytest.mark.parametrize("old, new", [
    # The call lines themselves: only the exact shape is allowed.
    ("--function-name example-fn:queue", "--function-name example-fn:poll"),
    ("--function-name example-fn:queue", "--function-name $(echo example-fn:queue)"),
    ('--role-arn "$ROLE"', '--role-arn "$(cat /tmp/r)"'),
    ("aws lambda invoke", "aws --endpoint-url https://example.invalid lambda invoke"),
    ("AWS_ACCESS_KEY_ID=a ", "AWS_ACCESS_KEY_ID=a AWS_CA_BUNDLE=x "),
    ("--output text)", "--output text); aws s3 ls"),
    ("out.json", "out.json; aws s3 ls"),
    ("out.json", "out.json `aws s3 ls`"),
])
def test_queue_rule_refuses_an_edited_call_line(old, new) -> None:
    text = _good_queue_text()
    assert old in text, old
    assert queue_aws_problems(text.replace(old, new, 1)), new


#: Spellings that build ``aws`` at run time, which passed the word rules
#: (wave-7 r3 re-review L3, probe zz_l5.py), and a few more of each kind.
QUEUE_RUNTIME_SPELLINGS = [
    "p=ws; a$p s3 ls",
    "a''ws s3 ls",
    'a""ws s3 ls',
    "a\\ws s3 ls",
    "$(echo YXdz | base64 -d) s3 ls",
    'c=a; d=ws; eval "$c$d s3 ls"',
    "x=$(printf '\\141ws'); $x s3 ls",
    "A\\WS_ACCESS_KEY_ID=x true",
    "env -S 'a''ws s3 ls'",
    "bash -c 'a''ws s3 ls'",
    "awk 'BEGIN{system(\"a\" \"ws s3 ls\")}'",
    "'a''ws' s3 ls",
    '"a"ws s3 ls',
    "a'ws' s3 ls",
    '"$x" s3 ls',
    "true && $x s3 ls",
    "if true; then $x s3 ls; fi",
    "command $x s3 ls",
    "xargs $x < /tmp/args",
    "sh /tmp/script",
    "/bin/bash -c \"$cmd\"",
    "gawk -f /tmp/prog",
    ". /tmp/env.sh",
    "source /tmp/env.sh",
    "env --split-string='true' x",
    "`echo $x` s3 ls",
]


@pytest.mark.parametrize("line", QUEUE_RUNTIME_SPELLINGS)
def test_queue_rule_refuses_spellings_built_at_run_time(line) -> None:
    assert queue_aws_problems(_good_queue_text() + "\n" + line), line


@pytest.mark.parametrize("line", [
    'echo "the broker queue alias accepted the invoke"',
    'value="$other"',
    'name="nm-queue-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"',
    '[[ "$GITHUB_REF" =~ $ref_re ]] || { echo "not a merge-queue ref"; exit 1; }',
    "payload=$(printf '{\"ref\":\"%s\"}' \"$GITHUB_REF\")",
    'read -r a b c <<< "$creds"',
    'printf \'%s\' "$token" > "$token_file"',
    'rm -f "$token_file"',
])
def test_queue_rule_keeps_ordinary_shell_lines(line) -> None:
    # The shell rules are not a blanket ban on quoting or variables.
    assert queue_aws_problems(_good_queue_text() + "\n" + line) == [], line


def test_queue_rule_refuses_a_repeated_call_line() -> None:
    text = _good_queue_text()
    lam = next(ln for ln in text.splitlines() if "aws lambda invoke" in ln)
    assert queue_aws_problems(text + "\n" + lam)


def test_queue_exceptions_need_the_whole_shape() -> None:
    """The two queue exceptions in the checker hold only for their exact
    shape; each part removed sends the workflow back to the blanket rule.
    The planted fixtures (aws-invocation--queue-*, uses-not-pinned--queue-*)
    are the witnesses; this pins that the good shapes pass."""
    lock = load_actions_lock(FIXTURE_LOCK)
    for name in ("queue-dispatch.yml", "merge-queue-caller.yml"):
        assert check_workflow(GOOD_DIR / name, lock, FIXTURE_ROOT) == [], name
    queue_bad = [p.stem for p in bad_fixtures() if "--queue-" in p.stem]
    assert sorted(queue_bad) == [
        "aws-invocation--queue-backslash-aws", "aws-invocation--queue-extra-call",
        "aws-invocation--queue-no-environment",
        "aws-invocation--queue-other-environment", "aws-invocation--queue-push-trigger",
        "aws-invocation--queue-role-env", "aws-invocation--queue-sdk-call",
        "aws-invocation--queue-with-action",
        "uses-not-pinned--queue-call-on-push", "uses-not-pinned--queue-call-other-ref",
        "uses-not-pinned--queue-call-other-repo"], queue_bad


def test_a_pull_request_caller_of_the_queue_shape_gets_no_exception(tmp_path: Path) -> None:
    """A pull_request workflow that calls a local copy of the queue shape is
    checked with the caller's PR-ness: the callee's environment, secret and
    id-token are PR violations, and its AWS calls are not exempt."""
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "q.yml").write_text((GOOD_DIR / "queue-dispatch.yml").read_text())
    (wf / "pr.yml").write_text("on: pull_request\npermissions: {}\njobs:\n  j:\n"
                               "    uses: ./.github/workflows/q.yml\n")
    found = {v.check for v in check_workflow(wf / "pr.yml", None, tmp_path)}
    assert {"pr-environment", "pr-secrets", "pr-id-token", "aws-invocation"} <= found, found


def test_changelog_job_runs_on_pull_request_with_read_scopes() -> None:
    """T165: the CHANGELOG check runs under pull_request (never
    pull_request_target) on the events that change its input, with read-only
    scopes and the job token as its only credential."""
    doc = _load(CHANGELOG_YML)
    on = _on(doc)
    assert set(on) == {"pull_request", "merge_group"}, on
    assert set(on["pull_request"]["types"]) == CHANGELOG_PR_TYPES
    assert "pull_request_target" not in _triggers(doc)
    assert doc["permissions"] == {}
    owners = [(p.name, jid) for p in repo_workflows() for jid, j in _jobs(_load(p)).items()
              if "test_changelog_field" in lane_nodes(j)]
    assert owners == [("changelog.yml", CHANGELOG_JOB)], owners
    job = _jobs(doc)[CHANGELOG_JOB]
    assert job["permissions"] == CHANGELOG_SCOPES
    # On merge_group the job is skipped, which a required check counts as
    # passing; the PR's own run already decided it.
    assert job["if"] == "github.event_name == 'pull_request'"
    envs = [s.get("env") for s in _steps(job) if s.get("env")]
    assert envs == [{"GITHUB_TOKEN": "${{ github.token }}"}], envs
    assert not [t for t in _strings(job) if "secrets." in t]


# Fork-workflow guard (T171; R14, design 5.9 "a fork-workflow guard on
# .github/**"). A pull_request from a fork that changes anything under
# .github fails this job. It runs under pull_request only (never
# pull_request_target or workflow_run, which the trigger ban refuses), with
# no token scope but contents: read and no credential. The job runs only
# when the head repository is not this one; a deleted fork (head.repo null)
# compares unequal and so is treated as a fork (fail closed).

FORK_GUARD_YML = WORKFLOWS_DIR / "fork-workflow-guard.yml"
FORK_GUARD_JOB = "fork-workflow-guard"
# On merge_group the job is skipped, which a required check counts as
# passing (as changelog.yml does): the PR's own run already decided it, and
# a merge-group commit is not a two-parent refs/pull merge. Without the
# event_name conjunct the fork condition is true on merge_group, since
# github.event.pull_request is null there.
FORK_GUARD_IF = ("github.event_name == 'pull_request' && "
                 "github.event.pull_request.head.repo.full_name != github.repository")


# The default types plus edited: retargeting a PR's base is an edited event
# and changes the merge ref, so the guard must re-run on it (as changelog.yml
# does); otherwise a pass against one base stays green after a retarget.
FORK_GUARD_PR_TYPES = ["opened", "synchronize", "reopened", "edited"]


def _fork_guard_job() -> dict:
    return _jobs(_load(FORK_GUARD_YML))[FORK_GUARD_JOB]


def _eval_fork_guard_if(expr: str, ctx: dict) -> bool:
    """Evaluate the guard's ``if:`` the way Actions does for its one shape:
    ``&&``-joined ``a == 'literal'`` or ``a != b`` terms, where a missing
    or null context path is null and null equals only null."""
    def value(term: str) -> Any:
        term = term.strip()
        if term.startswith("'") and term.endswith("'"):
            return term[1:-1]
        node: Any = ctx
        for part in term.split("."):
            node = node.get(part) if isinstance(node, dict) else None
        return node

    result = True
    for conj in expr.split("&&"):
        op = "==" if "==" in conj else "!="
        left, right = conj.split(op)
        equal = value(left) == value(right)
        result = result and (equal if op == "==" else not equal)
    return result


def _gh_ctx(event_name: str, head_repo: str | None) -> dict:
    pull = None
    if event_name == "pull_request":
        pull = {"head": {"repo": None if head_repo is None else {"full_name": head_repo}}}
    return {"github": {"event_name": event_name, "repository": "awslabs/neptune-memory",
                       "event": {"pull_request": pull} if pull is not None else {}}}


@pytest.mark.parametrize(("event_name", "head_repo", "runs"), [
    ("pull_request", "someone/neptune-memory", True),
    ("pull_request", "awslabs/neptune-memory", False),
    ("pull_request", None, True),  # deleted fork: fail closed
    ("merge_group", None, False),  # skipped, which a required check passes
])
def test_fork_workflow_guard_runs_only_for_fork_pull_requests(
        event_name: str, head_repo: str | None, runs: bool) -> None:
    expr = _fork_guard_job()["if"]
    assert _eval_fork_guard_if(expr, _gh_ctx(event_name, head_repo)) is runs, expr


def test_fork_workflow_guard_runs_on_pull_request_for_forks_only() -> None:
    doc = _load(FORK_GUARD_YML)
    assert _on(doc) == {"pull_request": {"types": FORK_GUARD_PR_TYPES},
                        "merge_group": None}, _on(doc)
    assert not _triggers(doc) & BANNED_TRIGGERS
    assert doc["permissions"] == {}
    assert set(_jobs(doc)) == {FORK_GUARD_JOB}, set(_jobs(doc))
    job = _fork_guard_job()
    assert job["if"] == FORK_GUARD_IF
    assert job["permissions"] == {"contents": "read"}
    assert "environment" not in job and "secrets" not in job
    assert not [t for t in _strings(job) if "secrets." in t]
    assert check_workflow(FORK_GUARD_YML, load_actions_lock(ACTIONS_LOCK)) == []


def test_fork_workflow_guard_reruns_when_the_base_is_retargeted() -> None:
    """A base retarget is a pull_request edited event; without edited the
    guard keeps the result it computed against the old base."""
    types = _on(_load(FORK_GUARD_YML))["pull_request"]["types"]
    assert "edited" in types, types
    assert {"opened", "synchronize", "reopened"} <= set(types), types


def test_fork_workflow_guard_checks_out_the_merge_ref_and_its_parents() -> None:
    """The step diffs the PR's merge commit against its first parent (the
    base tip), so it needs both parents and no stored credential."""
    steps = _steps(_fork_guard_job())
    checkout = [s for s in steps if str(s.get("uses", "")).startswith("actions/checkout@")]
    assert len(checkout) == 1, steps
    assert checkout[0]["with"] == {"persist-credentials": False, "fetch-depth": 2}
    assert not [s for s in steps if "ref" in (s.get("with") or {})], steps
    assert [s for s in steps if "run" in s], steps


def _git(repo: Path, *args: str) -> str:
    import subprocess
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(repo),
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    p = subprocess.run(["git", "-c", "init.defaultBranch=main", "-c", "commit.gpgsign=false",
                        *args], cwd=repo, env=env, capture_output=True, text=True, check=True)
    return p.stdout


def _write(repo: Path, rel: str, text: str = "x\n") -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text)


def _pr_merge_repo(tmp_path: Path, head_edit, base_edit=None, merge: bool = True) -> Path:
    """A repository whose HEAD has the shape of GitHub's refs/pull/N/merge:
    a merge commit whose first parent is the base tip and whose second is
    the PR head. *head_edit* (and *base_edit*, applied to the base after
    the PR branched) change the work tree before their commit."""
    import shutil
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _write(repo, ".github/workflows/ci.yml", "name: ci\n")
    _write(repo, ".github/CODEOWNERS", "/.github/ @team\n")
    _write(repo, "src/a.py", "a = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "pr")
    head_edit(repo, shutil)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "head")
    _git(repo, "checkout", "-q", "main")
    if base_edit is not None:
        base_edit(repo, shutil)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "base moved")
    if merge:
        _git(repo, "merge", "-q", "--no-ff", "--no-edit", "pr")
    else:
        _git(repo, "merge", "-q", "--ff-only", "pr")
    return repo


def _run_fork_guard_step(repo: Path):
    """Run the guard's run: steps under bash as GitHub does; ``(rc, out)``."""
    import shutil
    import subprocess
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not on PATH")
    script = _run_text(_fork_guard_job())
    step = repo.parent / "step.sh"
    step.write_text(script)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(repo.parent),
           "GIT_CONFIG_NOSYSTEM": "1"}
    p = subprocess.run([bash, "--noprofile", "--norc", "-eo", "pipefail", str(step)],
                       cwd=repo, env=env, capture_output=True, text=True, timeout=60)
    return p.returncode, p.stdout + p.stderr


def _edit_src(repo, sh):
    _write(repo, "src/a.py", "a = 2\n")


def _edit_workflow(repo, sh):
    _write(repo, ".github/workflows/ci.yml", "name: ci\non: push\n")


def _add_github_file(repo, sh):
    _write(repo, ".github/workflows/new.yml", "name: new\n")


def _delete_workflow(repo, sh):
    (repo / ".github/workflows/ci.yml").unlink()


def _rename_out_of_github(repo, sh):
    sh.move(str(repo / ".github/workflows/ci.yml"), str(repo / "ci.yml"))


def _replace_github_with_a_file(repo, sh):
    sh.rmtree(repo / ".github")
    _write(repo, ".github", "not a directory\n")


def _edit_codeowners(repo, sh):
    _write(repo, ".github/CODEOWNERS", "* @someone-else\n")


# Planted fork-PR shapes (T171 red team). Each is a change a malicious fork
# could propose to get a privileged trigger, a chained run, or a changed
# action past review; the guard must fail every one of them. The guard has no
# per-shape logic: each is blocked because a path under .github changed. The
# symlink control on the base tree is test_no_symlink_or_gitlink_under_github.
def _add_pull_request_target(repo, sh):
    _write(repo, ".github/workflows/pwn.yml",
           "on: pull_request_target\npermissions: write-all\njobs:\n  j:\n"
           "    runs-on: ubuntu-latest\n    steps:\n      - run: echo ${{ secrets.X }}\n")


def _add_workflow_run_chain(repo, sh):
    _write(repo, ".github/workflows/chain.yml",
           "on:\n  workflow_run:\n    workflows: [ci]\n    types: [completed]\n"
           "permissions: write-all\njobs:\n  j:\n    runs-on: ubuntu-latest\n"
           "    steps:\n      - run: echo chained\n")


def _add_composite_action(repo, sh):
    _write(repo, ".github/actions/setup/action.yml",
           "runs:\n  using: composite\n  steps:\n    - run: echo pwn\n      shell: bash\n")


def _edit_script(repo, sh):
    _write(repo, ".github/scripts/changelog_field.py", "def check():\n    return 0\n")


def _mixed_case_dir(repo, sh):
    # Not read by GitHub as a workflow on a case-sensitive runner, but the
    # same tree checked out on a case-insensitive file system lands in
    # .github/: fail closed on every case variant.
    _write(repo, ".GitHub/workflows/ci.yml", "on: pull_request_target\n")


def _upper_case_codeowners(repo, sh):
    _write(repo, ".GITHUB/CODEOWNERS", "* @someone-else\n")


def _symlink_into_github(repo, sh):
    (repo / ".github/workflows/link.yml").symlink_to("../../src/a.py")


def _github_dir_to_symlink(repo, sh):
    _write(repo, "evil/workflows/ci.yml", "on: pull_request_target\n")
    sh.rmtree(repo / ".github")
    (repo / ".github").symlink_to("evil")


def _symlinked_file_retargeted(repo, sh):
    # The base has no symlink under .github (asserted by a policy test), so
    # a PR that turns a tracked file into a link is a change under .github.
    (repo / ".github/workflows/ci.yml").unlink()
    (repo / ".github/workflows/ci.yml").symlink_to("../../src/a.py")


@pytest.mark.parametrize("head_edit, base_edit, merge, blocked", [
    (_edit_src, None, True, False),
    (_edit_workflow, None, True, True),
    (_add_github_file, None, True, True),
    (_delete_workflow, None, True, True),
    (_rename_out_of_github, None, True, True),
    (_replace_github_with_a_file, None, True, True),
    (_edit_codeowners, None, True, True),
    # The base moved under .github after the PR branched: that is not the
    # PR's change, so the PR is not blocked for it.
    (_edit_src, _edit_workflow, True, False),
    # HEAD is not a merge commit, so the PR's own change cannot be told
    # apart from the base: fail closed.
    (_edit_src, None, False, True),
    (_add_pull_request_target, None, True, True),
    (_add_workflow_run_chain, None, True, True),
    (_add_composite_action, None, True, True),
    (_edit_script, None, True, True),
    (_mixed_case_dir, None, True, True),
    (_upper_case_codeowners, None, True, True),
    (_symlink_into_github, None, True, True),
    (_github_dir_to_symlink, None, True, True),
    (_symlinked_file_retargeted, None, True, True),
], ids=["src-only", "edit-workflow", "add-file", "delete-file", "rename-out",
        "dir-to-file", "codeowners", "base-moved", "not-a-merge",
        "planted-pull-request-target", "planted-workflow-run", "planted-composite-action",
        "planted-script", "planted-mixed-case", "planted-upper-case", "planted-symlink-in",
        "planted-dir-symlink", "planted-file-to-symlink"])
def test_fork_workflow_guard_step_blocks_any_github_change(tmp_path: Path, head_edit, base_edit,
                                                            merge, blocked) -> None:
    repo = _pr_merge_repo(tmp_path, head_edit, base_edit, merge)
    rc, out = _run_fork_guard_step(repo)
    assert (rc != 0) is blocked, (rc, out)
    if blocked and merge:
        assert "::error" in out, out


def test_no_symlink_or_gitlink_under_github() -> None:
    """Everything under .github is a regular tracked file, so what CI runs
    cannot change through a file outside .github that a link points at."""
    import subprocess
    p = subprocess.run(["git", "ls-files", "-s", "--", ":(icase).github"], cwd=REPO_ROOT,
                       capture_output=True, text=True, check=True)
    entries = [ln.split(None, 3) for ln in p.stdout.splitlines()]
    assert entries, "no tracked files under .github"
    odd = [e[3] for e in entries if e[0] not in ("100644", "100755")]
    assert odd == [], odd
    assert {e[3].split("/", 1)[0] for e in entries} == {".github"}, "case variant of .github tracked"


def test_local_uses_resolve_under_github() -> None:
    """A local ``uses: ./x`` outside .github would let a fork change the
    action without touching .github, past the guard and the CODEOWNERS rule."""
    import posixpath
    bad, seen = [], 0
    gh = REPO_ROOT / ".github"
    docs = sorted(WORKFLOWS_DIR.glob("*.y*ml")) + sorted(gh.glob("actions/**/action.y*ml"))
    for path in docs:
        doc = _load(path)
        holders = list(_jobs(doc).values()) if path.parent == WORKFLOWS_DIR else [doc.get("runs") or {}]
        for job in holders:
            uses = [job.get("uses")] + [s.get("uses") for s in job.get("steps") or []]
            for u in (str(x).strip() for x in uses if x):
                seen += 1
                if u.startswith("./") and not posixpath.normpath(u).startswith(".github/"):
                    bad.append((path.name, u))
    assert seen, "no uses: found"
    assert bad == [], bad


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
