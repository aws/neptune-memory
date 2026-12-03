# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Code-repo fetcher (design C2; R3, R26, R30, R39, R40).

Reads one branch of one GitHub repository into units, one per first-parent
commit, without an agent and without a shell:

* **Stored command.** A code registration's ``memory:fetch_command`` is the
  canonical argv ``neptune-memory-fetch code --branch <b> [--remote <url>]
  [--lookback-days <n>] [--max-units <n>] [--commit-range <base>..<tip>] --
  github.com/<owner>/<repo>`` (:func:`canonical_fetch_command`). ``--commit-range`` pins the
  source to the first-parent commits after ``<base>`` up to ``<tip>`` (full
  commit ids): the same registration lists the same commits
  on every day, and a new commit on the branch is never read. It replaces the
  two count bounds. The two bounds limit a source's **first**
  read (no watermark yet): first-parent commits newer than ``n`` days, the
  newest ``n`` first-parent commits, or both. Once a watermark exists every
  commit after it is listed, so a bound never makes a later run skip commits.
  :func:`parse_fetch_command`
  accepts exactly that grammar and requires ``shlex.join`` of the validated
  argv to equal the stored string byte for byte (Floor 6's verify method).
  Anything else (a legacy ``git clone ... && git log`` pipeline, an option
  smuggled into a value, an ``ext::`` remote, a host off the allowlist) is
  :class:`ArgvRejected` with the plain line "this source needs to be set up
  again", and no git process starts (R39).
* **Git.** Every git call goes through :class:`GitRunner`: an argv list (never
  a shell), ``--end-of-options`` before the first ref or remote name, and a
  hermetic environment (no system or global config, no prompts, BatchMode
  ssh, only the https and ssh transports). Nothing from the host git config
  is carried over.
* **Mirror.** A bare, partial (``--filter=blob:none``) mirror per remote is
  updated with ``git fetch``, never cloned again (R3).
* **Units.** ``list_units`` is ``rev-list --first-parent --reverse`` from the
  watermark (or the first-read bound) to the fetched head; a watermark that is not on the head's
  first-parent line (history rewritten) raises ``HistoryRewritten`` and the
  source blocks; a mirror git cannot read is ``GitError`` and is retried.
  ``fetch_unit`` is ``git show --diff-merges=first-parent`` (a merge's body is
  its first-parent diff, R4) with ``--full-index`` (blob ids whole, so the text
  does not change as the mirror grows) and is checked for completeness: a cut diff
  raises ``IncompleteUnit``, never a shorter body (R26). Nothing in this path
  slices a body. Each ``show`` is bounded by :data:`UNIT_TIMEOUT_S`: on the
  ``blob:none`` mirror it fetches the commit's blobs over the network, and an
  unbounded fetch once hung ~15 min until worker-loop's idle deadline killed
  the attempt. The ssh command bounds the connect and
  probes a silent server for the same reason.
* **Sign-in.** An ssh ``publickey`` refusal is ``AuthExpired("git-ssh")``; an
  https credential failure is ``AuthExpired("git-https")`` (R40). v2 never
  runs a sign-in tool.
* **GitHub.** A root ``github.com/<owner>/<repo>`` reads that repository on
  github.com only (https by default, or ``ssh://git@github.com/...`` with the
  operator's key). Its https sign-in is the gh CLI's stored login through
  ``gh auth git-credential``; no host git config and no token variable
  (:data:`TOKEN_ENV`) is passed. A refusal is ``AuthExpired("github")`` and a
  repository GitHub does not show is :class:`GitHubNotFound`; both stop the
  source ``[auth]``.

@module neptune_memory.backfill.fetchers.code
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from neptune_memory.backfill.units import AuthExpired, IncompleteUnit, Unit, UnitGone, UnitRef
from neptune_memory.backfill.watermark_kinds import HistoryRewritten

#: Remote hosts a code source may read from (R39). A committed constant: never
#: read from the environment, a config file or the graph (test_allowlist_is_constant).
HOST_ALLOWLIST = frozenset({"github.com"})
#: The one code host. A source's root is ``github.com/<owner>/<repo>``, its
#: remote that repository on this host, and its sign-in the gh CLI's own login
#: (:class:`GitRunner` ``github``).
GITHUB_HOST = "github.com"

#: Where a person opens a commit (R3, R25; ``{repo}`` is ``<owner>/<repo>``).
GITHUB_COMMIT_URL = "https://github.com/{repo}/commit/{sha}"


def commit_links(text: str, root_id: str) -> List[str]:
    """The units a commit's message names: its pull requests
    (:func:`pull_links`). A pull request unit (``fetchers.github``) links its
    commits, and each commit links its pull request here, so whichever family
    is written second is shown the other's claims as prior
    (``Writer._linked_prior``). The ``link`` verb reads the same function over
    a commit's stored copy."""
    return pull_links(text, github_repo(root_id))


#: A pull request URL on github.com (``fetchers.github`` canonical URL).
GITHUB_PULL_URL = "https://github.com/{repo}/pull/{n}"
#: ``(#N)`` at the end of the subject: GitHub's squash merge ends the subject
#: with the pull request's number this way. Only the subject's last ``(#N)``
#: is read: a body line, or a ``(#N)`` earlier in the subject, can be a
#: ported or cherry-picked change's number in another repository (valkey
#: ports redis commits whose subjects end in ``(#N)``).
_PULL_PAREN = re.compile(r"\(#([1-9][0-9]{0,9})\)\s*$")
#: The subject of a GitHub merge commit: ``Merge pull request #N from ...``.
_PULL_MERGE = re.compile(r"Merge pull request #([1-9][0-9]{0,9}) from \S")
#: Lines of ``_SHOW_FORMAT`` before the message (commit, Author, Date, blank).
_SHOW_HEADER_LINES = 4


def pull_links(text: str, repo: Optional[str]) -> List[str]:
    """The pull request of ``repo`` a GitHub commit's subject names, as its
    canonical URL (cross-source links): a ``(#N)`` ending the subject, or the
    ``Merge pull request #N from`` subject. The subject is the first
    non-empty message line (after the four header lines of ``_SHOW_FORMAT``);
    the body and the diff are never read, so a body line naming a pull
    request, of this repository or a ported one, links nothing.

    ``owner/repo#N`` and URLs of other repositories are not matched, so a
    reference to another repository is never linked. ``#N`` numbers issues
    and pull requests alike; a number that names an issue gives a pull URL
    no unit has, so it links nothing (``Writer._link``). Empty for a root
    that is not on github.com (``repo`` None)."""
    if not repo:
        return []
    m = re.search(r"^diff --git ", text or "", re.MULTILINE)
    msg = (text or "")[:m.start()] if m else (text or "")
    subject = next((ln.strip() for ln in msg.split("\n")[_SHOW_HEADER_LINES:] if ln.strip()), "")
    hit = _PULL_MERGE.match(subject) or _PULL_PAREN.search(subject)
    return [GITHUB_PULL_URL.format(repo=repo, n=int(hit.group(1)))] if hit else []

#: argv[0:2] of every code fetch command; argv[0] maps to <own root>/bin (R39).
ENTRY = ("neptune-memory-fetch", "code")
DEFAULT_BRANCH = "main"
WATERMARK_KIND = "git-sha"

#: Owner line for every refused stored command (passes owner_text_ok).
SETUP_AGAIN = ("This source needs to be set up again: the backfill cannot run "
               "the way it was told to read it.")

#: ``github.com/<owner>/<repo>``: GitHub's own owner (39) and repository (100) name rules.
_GITHUB_ROOT = re.compile(r"github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100})")
#: Token variables gh and git would read; never passed to git or the gh helper,
#: so a run and ``register`` both use gh's stored login.
TOKEN_ENV = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
_SHA = re.compile(r"[0-9a-f]{40}")
_HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")

#: git's own sign-in failures, by credential (R40).
_AUTH = (
    (re.compile(r"Permission denied \(publickey|Host key verification failed"), "git-ssh"),
    (re.compile(r"could not read Username|Authentication failed|terminal prompts disabled",
                re.IGNORECASE), "git-https"),
)

#: GitHub answers "not found" for a repository the sign-in may not see as well
#: as for one that does not exist; both stop the source for a person.
_GITHUB_NOT_FOUND = re.compile(r"Repository not found|repository '[^']*' not found")

#: git's messages for an object the mirror does not hold (a rewritten branch).
#: Any other ancestry failure is GitError (the mirror, not the history).
_UNKNOWN_OBJECT = re.compile(
    r"(?i)not a valid (?:object|commit) name|bad (?:object|revision)|unknown revision")

#: Seconds an ancestry walk may take before the mirror counts as hung.
ANCESTRY_TIMEOUT_S = 60.0
#: Seconds one ``git show`` (with its lazy blob fetch) may take: well inside
#: worker-loop's 900 s idle deadline (verdict.IDLE_TIMEOUT_S), so a stalled
#: fetch is a retried GitError, never a killed attempt.
UNIT_TIMEOUT_S = 300.0
#: ssh options that end a dead connection: connect within 30 s; a server that
#: answers no keepalive for 4 x 15 s is gone. BatchMode is always on.
SSH_OPTIONS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=30",
               "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4")
#: First-read bounds a code source may carry.
MAX_LOOKBACK_DAYS = 3650
MAX_UNITS_BOUND = 100_000
_COUNT = re.compile(r"[1-9][0-9]{0,5}")


class ArgvRejected(Exception):
    """A stored fetch command, or one of its values, is not one this fetcher runs.

    ``owner_line`` is the plain sentence to show the owner; ``detail`` says
    which part failed (operator output only).
    """

    def __init__(self, detail: str):
        super().__init__(f"{SETUP_AGAIN} ({detail})")
        self.detail = detail
        self.owner_line = SETUP_AGAIN


class GitError(Exception):
    """git failed for a reason other than sign-in (redacted, bounded detail)."""


class NoDefaultBranch(GitError):
    """The remote's HEAD names no branch (an empty repository), or one that is
    not a plain branch name: only ``--branch`` gets past it."""


#: The owner line when this computer has no git.
GIT_MISSING = ("This computer has no git program, so code repositories cannot be read. "
               "Install git, then retry.")


class GitMissing(GitError):
    """No git program on PATH. A GitError, so every caller that retries or
    reports one still catches it; ``owner_line`` is the plain reason and the
    fetch script reports it as needing a person, not as a retried error
    (some build hosts and owners' machines have no git)."""

    def __init__(self):
        super().__init__("git is not installed on this computer")
        self.owner_line = GIT_MISSING


class GitHubNotFound(AuthExpired):
    """GitHub shows no such repository to this sign-in: a wrong
    name, or a private repository the gh login cannot read."""

    def __init__(self, source_key: str):
        super().__init__("github", source_key, "GitHub did not show the repository")


# ── the stored command ─────────────────────────────────────────────────────

def github_repo(root_id) -> Optional[str]:
    """``<owner>/<repo>`` of a ``github.com/<owner>/<repo>`` root, else None."""
    m = _GITHUB_ROOT.fullmatch(root_id) if isinstance(root_id, str) else None
    if m is None or m.group(2) in (".", "..") or m.group(2).lower().endswith(".git"):
        return None
    return f"{m.group(1)}/{m.group(2)}"


def root_from_input(value):
    """The root id of a GitHub address as an owner may paste it
    (``https://github.com/<owner>/<repo>``, with or without ``.git`` or a
    trailing ``/``): ``github.com/<owner>/<repo>``. Any other value is
    returned unchanged (and validated later)."""
    if isinstance(value, str) and value.startswith("https://github.com/"):
        rest = value[len("https://"):].rstrip("/")
        return rest[:-len(".git")] if rest.endswith(".git") else rest
    return value


def validate_root(root_id: str) -> str:
    if github_repo(root_id) is None:
        raise ArgvRejected(f"root {root_id!r} is not github.com/<owner>/<repo>")
    return root_id


def validate_branch(branch: str) -> str:
    """A branch name git accepts and no option can hide in (R39)."""
    if (not isinstance(branch, str) or not _BRANCH.fullmatch(branch) or ".." in branch
            or "//" in branch or branch.endswith(("/", ".", ".lock"))):
        raise ArgvRejected(f"branch {branch!r} is not a plain branch name")
    return branch


def validate_remote(url: str, root_id: Optional[str] = None) -> str:
    """An https or ssh URL on an allowlisted host (R39); never ``ext::`` or ``file:``.

    With ``root_id``, the remote must be the root's own repository on
    :data:`GITHUB_HOST`, with no port, query or sign-in in the URL
    (``ssh://git@github.com/...`` names the ssh user only).
    """
    if not isinstance(url, str) or url.startswith("-") or any(c.isspace() for c in url):
        raise ArgvRejected(f"remote {url!r} is not a URL")
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        raise ArgvRejected(f"remote {url!r} is not a URL") from None
    if parts.scheme not in ("https", "ssh") or host not in HOST_ALLOWLIST:
        raise ArgvRejected(f"remote {url!r} is not on an allowed code host")
    if root_id is None:
        return url
    repo = github_repo(validate_root(root_id))
    path = parts.path.strip("/")
    path = path[:-len(".git")] if path.endswith(".git") else path
    user_ok = parts.username is None if parts.scheme == "https" else parts.username == "git"
    if (host != GITHUB_HOST or port is not None or parts.password is not None or not user_ok
            or parts.query or parts.fragment or path.lower() != repo.lower()):
        raise ArgvRejected(f"remote {url!r} is not the GitHub repository {repo}")
    return url


def validate_bound(name: str, value, ceiling: int) -> int:
    """A first-read bound: an int 1..ceiling (never a bool or a string)."""
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= ceiling:
        raise ArgvRejected(f"{name} must be a whole number from 1 to {ceiling}")
    return value


def default_remote(root_id: str) -> str:
    """The https remote of a GitHub root (signed in with gh)."""
    return f"https://{GITHUB_HOST}/{github_repo(validate_root(root_id))}.git"


@dataclass(frozen=True)
class CodeArgs:
    """The typed fields of a validated code fetch command."""

    root_id: str
    branch: str
    remote: str
    argv: Tuple[str, ...]
    #: First-read bounds (None: unbounded). Honoured only without a watermark.
    lookback_days: Optional[int] = None
    max_units: Optional[int] = None
    #: ``(base, tip)`` full commit ids: the pinned range, or None.
    commit_range: Optional[Tuple[str, str]] = None


def validate_commit_range(value) -> Tuple[str, str]:
    """``(base, tip)`` of ``<base>..<tip>``: two different full commit ids.

    @raises ArgvRejected otherwise
    """
    if isinstance(value, (tuple, list)) and len(value) == 2:
        base, tip = value
    elif isinstance(value, str) and value.count("..") == 1 and "..." not in value:
        base, tip = value.split("..")
    else:
        raise ArgvRejected("--commit-range takes <base>..<tip>")
    if not (isinstance(base, str) and _SHA.fullmatch(base)
            and isinstance(tip, str) and _SHA.fullmatch(tip)):
        raise ArgvRejected("--commit-range takes two full 40-character commit ids")
    if base == tip:
        raise ArgvRejected("--commit-range names no commits")
    return base, tip


#: A commit id as an owner may type it: 7 to 40 hex characters.
_ABBREV = re.compile(r"[0-9a-f]{7,40}")


class CommitAmbiguous(ArgvRejected):
    """A short commit id of ``--commit-range`` names more than one commit."""

    def __init__(self, commit: str):
        super().__init__(f"commit id {commit} names more than one commit")
        self.commit = commit


class CommitUnknown(ArgvRejected):
    """A commit id of ``--commit-range`` names no commit of the source."""

    def __init__(self, commit: str):
        super().__init__(f"commit id {commit} names no commit")
        self.commit = commit


def resolve_commit_range(value, root_id: str, branch: str = DEFAULT_BRANCH,
                         remote: Optional[str] = None, *, mirror_root: Optional[Path] = None,
                         runner: Optional["GitRunner"] = None) -> str:
    """``value`` (``<base>..<tip>``) with short commit ids written out in
    full, for the register verb (``--commit-range`` stores only 40
    character ids). Two full ids are returned as they are, with no git call.
    Otherwise the source's mirror (the one its fetches use) is fetched and
    each short id looked up there; the stored command always holds full ids
    (:func:`validate_commit_range`).

    @raises ArgvRejected for a value that is not two ids of 7 to 40 hex
        characters; CommitAmbiguous, CommitUnknown; AuthExpired or GitError
        when the mirror cannot be fetched
    """
    if not (isinstance(value, str) and value.count("..") == 1 and "..." not in value):
        raise ArgvRejected("--commit-range takes <base>..<tip>")
    base, tip = value.split("..")
    if _SHA.fullmatch(base) and _SHA.fullmatch(tip):
        return value
    if not (_ABBREV.fullmatch(base) and _ABBREV.fullmatch(tip)):
        raise ArgvRejected("--commit-range takes commit ids of 7 to 40 characters")
    reg = {"source_key": f"code:{root_id}", "root_id": root_id,
           "fetch_command": canonical_fetch_command(root_id, branch, remote)}
    f = CodeFetcher.from_registration(reg, mirror_root=mirror_root, runner=runner)
    f.fetch()
    return f"{f.resolve(base)}..{f.resolve(tip)}"


def canonical_fetch_command(root_id: str, branch: str = DEFAULT_BRANCH,
                            remote: Optional[str] = None, *,
                            lookback_days: Optional[int] = None,
                            max_units: Optional[int] = None,
                            commit_range=None) -> str:
    """The stored ``memory:fetch_command`` for a code source (the register verb writes it).

    @param root_id ``github.com/<owner>/<repo>``; the source key is
        ``code:<root_id>``
    @param branch The branch to read
    @param remote Only when it differs from :func:`default_remote`
    @param lookback_days First read only: commits newer than this many days
    @param max_units First read only: the newest this many commits
    @param commit_range ``<base>..<tip>`` (or a pair): only the first-parent
        commits after base up to tip; not with the two count bounds
    @raises ArgvRejected for a value the grammar refuses
    """
    validate_root(root_id)
    if commit_range is not None and (lookback_days is not None or max_units is not None):
        raise ArgvRejected("--commit-range replaces --lookback-days and --max-units")
    argv = [*ENTRY, "--branch", validate_branch(branch)]
    if remote is not None:
        argv += ["--remote", validate_remote(remote, root_id)]
    if lookback_days is not None:
        argv += ["--lookback-days",
                 str(validate_bound("--lookback-days", lookback_days, MAX_LOOKBACK_DAYS))]
    if max_units is not None:
        argv += ["--max-units", str(validate_bound("--max-units", max_units, MAX_UNITS_BOUND))]
    if commit_range is not None:
        base, tip = validate_commit_range(commit_range)
        argv += ["--commit-range", f"{base}..{tip}"]
    argv += ["--", root_id]
    return shlex.join(argv)


def parse_fetch_command(stored: str) -> CodeArgs:
    """Validate a stored code fetch command; never runs anything.

    @raises ArgvRejected unless ``stored`` is the canonical command for its
        own fields (byte-equal after ``shlex.join``)
    """
    if not isinstance(stored, str) or not stored:
        raise ArgvRejected("no stored command")
    try:
        argv = shlex.split(stored)
    except ValueError as exc:
        raise ArgvRejected(f"unparseable: {exc}") from None
    if tuple(argv[:2]) != ENTRY:
        raise ArgvRejected("not a code fetch command")
    opts = {"--branch": None, "--remote": None, "--lookback-days": None, "--max-units": None,
            "--commit-range": None}
    i = 2
    while i < len(argv) and argv[i] != "--":
        name = argv[i]
        if name not in opts or opts[name] is not None or i + 1 >= len(argv):
            raise ArgvRejected(f"unexpected argument {name!r}")
        value = argv[i + 1]
        if value.startswith("-"):
            raise ArgvRejected(f"{name} value starts with '-'")
        opts[name] = value
        i += 2
    if i >= len(argv) or len(argv) != i + 2:
        raise ArgvRejected("expected '--' then exactly one repository")
    root = validate_root(argv[i + 1])
    branch = validate_branch(opts["--branch"] or "")
    remote = validate_remote(opts["--remote"], root) if opts["--remote"] is not None else None
    bounds = {}
    for name, ceiling in (("--lookback-days", MAX_LOOKBACK_DAYS), ("--max-units", MAX_UNITS_BOUND)):
        raw = opts[name]
        if raw is None:
            bounds[name] = None
        elif not _COUNT.fullmatch(raw):
            raise ArgvRejected(f"{name} value {raw!r} is not a whole number")
        else:
            bounds[name] = validate_bound(name, int(raw), ceiling)
    days, units = bounds["--lookback-days"], bounds["--max-units"]
    rng = validate_commit_range(opts["--commit-range"]) \
        if opts["--commit-range"] is not None else None
    # Byte-equal to the canonical form: option order and number spelling too.
    if shlex.join(argv) != stored or canonical_fetch_command(
            root, branch, remote, lookback_days=days, max_units=units,
            commit_range=rng) != stored:
        raise ArgvRejected("not in canonical form")
    return CodeArgs(root_id=root, branch=branch, remote=remote or default_remote(root),
                    argv=tuple(argv), lookback_days=days, max_units=units, commit_range=rng)


# ── git ────────────────────────────────────────────────────────────────────

def _host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


class GitRunner:
    """Runs git with an argv list in a hermetic environment (R39).

    @param ssh The ssh program; BatchMode is always appended
    @param config_pairs ``(key, value)`` pairs passed as ``-c key=value``
    @param allow_file Tests only (FX-REPO-LOCAL): also allow the file transport
    @param source_key Named in AuthExpired
    @param github A GitHub source: https sign-in is the gh CLI's
        stored login only (``gh auth git-credential``, found on ``PATH``),
        every other credential helper is cleared for github.com, and an https
        refusal is ``AuthExpired("github")``. No gh means no helper: a
        private repository then fails closed as a sign-in, never a prompt.
    """

    def __init__(self, *, ssh: str = "ssh", config_pairs: Iterable[Tuple[str, str]] = (),
                 allow_file: bool = False, source_key: str = "code", github: bool = False):
        self.ssh = ssh
        self.config_pairs = tuple(config_pairs)
        self.allow_file = allow_file
        self.source_key = source_key
        self.github = github
        self.gh = shutil.which("gh") if github else None
        self.calls: List[List[str]] = []

    def env(self) -> dict:
        # No token variable reaches git or the gh helper (TOKEN_ENV): the
        # fetch child never has them (fetch_proc.child_env), so register
        # must not succeed on one a run would not see.
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("GIT_") and k not in TOKEN_ENV}
        env.update({
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "/bin/false",
            "SSH_ASKPASS": "/bin/false",
            "GIT_ALLOW_PROTOCOL": "https:ssh:file" if self.allow_file else "https:ssh",
            "GIT_SSH_COMMAND": " ".join([shlex.quote(self.ssh), *SSH_OPTIONS]),
            # The command above is OpenSSH-compatible (it may carry a port);
            # say so, so git does not fall back to the "simple" variant.
            "GIT_SSH_VARIANT": "ssh",
            "LC_ALL": "C",
        })
        return env

    def argv(self, args: Sequence[str]) -> List[str]:
        pre = ["git"]
        for key, value in self.config_pairs:
            pre += ["-c", f"{key}={value}"]
        if self.allow_file:
            pre += ["-c", "protocol.file.allow=always"]
        if self.github:
            # An empty value clears the helpers set so far for this URL.
            scope = f"credential.https://{GITHUB_HOST}.helper"
            pre += ["-c", f"{scope}="]
            if self.gh:
                pre += ["-c", f"{scope}={shlex.quote(self.gh)} auth git-credential"]
        return pre + list(args)

    def call(self, args: Sequence[str],
             timeout: Optional[float] = None) -> subprocess.CompletedProcess:
        argv = self.argv(args)
        self.calls.append(argv)
        try:
            return subprocess.run(argv, env=self.env(), capture_output=True, text=True,
                                  errors="replace", timeout=timeout)
        except FileNotFoundError:
            raise GitMissing() from None
        except subprocess.TimeoutExpired:
            raise GitError(f"git did not answer within {timeout:g} s") from None

    def run(self, args: Sequence[str]) -> str:
        """stdout of a git call that must succeed.

        @raises AuthExpired on a sign-in failure, GitError otherwise
        """
        proc = self.call(args)
        if proc.returncode != 0:
            self._raise(proc.stderr or "")
        return proc.stdout

    def _raise(self, stderr: str):
        if self.github and _GITHUB_NOT_FOUND.search(stderr):
            raise GitHubNotFound(self.source_key)
        for pattern, credential in _AUTH:
            if pattern.search(stderr):
                if self.github and credential == "git-https":
                    credential = "github"
                raise AuthExpired(credential, self.source_key, "git sign-in was refused")
        from neptune_memory.redact import redact_text
        tail = redact_text(stderr.strip())
        raise GitError(tail[-400:] if len(tail) > 400 else tail)

    def is_ancestor(self, git_dir: str, a: str, b: str) -> bool:
        """``a`` is on ``b``'s first-parent line (or equal to ``b``) in ``git_dir`` (R2).

        A commit reachable only through a merge's second parent is not:
        ``merge-base --is-ancestor`` walks every parent, so ``b``'s
        first-parent line is listed instead and ``a`` looked up in it.

        @raises HistoryRewritten when git says either commit is not in the
            repository (gone after a force push)
        @raises GitError when git cannot answer (no git, a hung, locked or
            broken mirror): retried, never a rewrite that blocks the source
        """
        proc = self.call(["--git-dir", git_dir, "rev-list", "--first-parent",
                          "--end-of-options", b], timeout=ANCESTRY_TIMEOUT_S)
        if proc.returncode == 0:
            return a in proc.stdout.split()
        if _UNKNOWN_OBJECT.search(proc.stderr or ""):
            raise HistoryRewritten(f"commit {a[:12]} or {b[:12]} is not in this repository")
        self._raise(proc.stderr or f"git exited {proc.returncode}")


def runner_for(remote: str, source_key: str) -> GitRunner:
    """The runner for ``remote``: a GitHub one (no host config, gh sign-in)
    for :data:`GITHUB_HOST`, else a plain one (no host config either)."""
    return GitRunner(source_key=source_key, github=_host_of(remote) == GITHUB_HOST)


# ── the fetcher ────────────────────────────────────────────────────────────

def _check_complete(text: str, sha: str, key: str) -> None:
    """A ``git show`` text is complete: it starts with this commit and every
    hunk holds as many lines as its header says (R26)."""
    lines = text.split("\n")
    if not lines or lines[0] != f"commit {sha}":
        raise IncompleteUnit(key, missing=["header"])
    i, n = 0, len(lines)
    while i < n:
        m = _HUNK.match(lines[i]) if lines[i].startswith("@@ ") else None
        if not m:
            i += 1
            continue
        old = int(m.group(1)) if m.group(1) is not None else 1
        new = int(m.group(2)) if m.group(2) is not None else 1
        i += 1
        while old > 0 or new > 0:
            if i >= n:
                raise IncompleteUnit(key, missing=["diff"], detail="diff ends inside a hunk")
            line = lines[i]
            if line.startswith(" "):
                old, new = old - 1, new - 1
            elif line.startswith("-"):
                old -= 1
            elif line.startswith("+"):
                new -= 1
            elif line.startswith("\\"):
                pass
            elif line == "":
                # git writes an empty context line as " "; a bare "" inside a
                # hunk is the end of a cut text.
                raise IncompleteUnit(key, missing=["diff"], detail="diff ends inside a hunk")
            else:
                raise IncompleteUnit(key, missing=["diff"], detail="hunk shorter than its header")
            if old < 0 or new < 0:
                raise IncompleteUnit(key, missing=["diff"], detail="hunk longer than its header")
            i += 1
        # After a hunk: a "no newline" marker, the next hunk or file, or the end.
        while i < n and lines[i].startswith("\\"):
            i += 1
        if i < n and not (lines[i].startswith(("@@ ", "diff --git ")) or (lines[i] == "" and i == n - 1)):
            raise IncompleteUnit(key, missing=["diff"], detail="hunk longer than its header")


#: ``git show`` header: the commit line the completeness check anchors on, then
#: the message indented 4 spaces (as ``git show`` prints it), so no message
#: line can pass for a diff or hunk line.
_SHOW_FORMAT = "commit %H%nAuthor: %an <%ae>%nDate:   %aI%n%n%w(0,4,4)%B"


class CodeFetcher:
    """One code source: list its new commits, fetch one commit as a unit.

    Build it with :meth:`from_registration` (validates the stored command) or
    directly with already-validated :class:`CodeArgs` (tests).
    """

    kind = WATERMARK_KIND

    def __init__(self, args: CodeArgs, mirror_dir: Path, runner: Optional[GitRunner] = None,
                 source_key: Optional[str] = None):
        self.args = args
        self.mirror = Path(mirror_dir)
        self.source_key = source_key or f"code:{args.root_id}"
        self.runner = runner or GitRunner(source_key=self.source_key)
        self._head: Optional[str] = None

    @classmethod
    def from_registration(cls, registration: Mapping, mirror_root: Optional[Path] = None,
                          runner: Optional[GitRunner] = None) -> "CodeFetcher":
        """Validate a code registration and its stored command.

        @param registration ``source_key``, ``root_id``, ``fetch_command``
        @raises ArgvRejected before any git process starts
        """
        args = parse_fetch_command(registration.get("fetch_command") or "")
        key = registration.get("source_key")
        if key != f"code:{args.root_id}" or registration.get("root_id", args.root_id) != args.root_id:
            raise ArgvRejected("the stored command names another source")
        root = Path(mirror_root) if mirror_root else (
            Path.home() / ".local" / "share" / "neptune-memory" / "backfill-mirrors")
        name = hashlib.sha256(args.remote.encode()).hexdigest()[:16] + ".git"
        runner = runner or runner_for(args.remote, key)
        return cls(args, root / name, runner=runner, source_key=key)

    def resolve(self, commit: str) -> str:
        """The full id of ``commit`` (a full id, or 7 to 39 hex characters
        of one) in the mirror, which must be fetched. Read-only.

        @raises CommitAmbiguous when it names more than one commit;
            CommitUnknown when it names none; AuthExpired or GitError when
            git cannot answer
        """
        if _SHA.fullmatch(commit or ""):
            return commit
        if not _ABBREV.fullmatch(commit or ""):
            raise ArgvRejected("--commit-range takes commit ids of 7 to 40 characters")
        proc = self.runner.call(["--git-dir", str(self.mirror), "rev-parse", "--verify",
                                 "--end-of-options", f"{commit}^{{commit}}"],
                                timeout=ANCESTRY_TIMEOUT_S)
        sha = (proc.stdout or "").strip()
        if proc.returncode == 0 and _SHA.fullmatch(sha):
            return sha
        # git 2.47 (LC_ALL=C): "error: short object ID <id> is ambiguous" and
        # its candidates, then "fatal: Needed a single revision"; the second
        # line alone for an id that names no commit.
        err = proc.stderr or ""
        if "is ambiguous" in err:
            raise CommitAmbiguous(commit)
        if "Needed a single revision" in err or _UNKNOWN_OBJECT.search(err):
            raise CommitUnknown(commit)
        self.runner._raise(err or f"git exited {proc.returncode}")

    # git helpers ----------------------------------------------------------

    def _git(self, *args: str) -> str:
        return self.runner.run(["--git-dir", str(self.mirror), *args])

    @property
    def _tracking(self) -> str:
        return f"refs/remotes/origin/{self.args.branch}"

    def _ensure_mirror(self) -> None:
        if not (self.mirror / "HEAD").exists():
            self.mirror.parent.mkdir(parents=True, exist_ok=True)
            self.runner.run(["init", "-q", "--bare", "--end-of-options", str(self.mirror)])
            for key, value in (("core.repositoryformatversion", "1"),
                               ("remote.origin.url", self.args.remote),
                               ("remote.origin.promisor", "true"),
                               ("remote.origin.partialclonefilter", "blob:none"),
                               ("extensions.partialClone", "origin")):
                self._git("config", "--end-of-options", key, value)

    def fetch(self) -> str:
        """Update the mirror and return the fetched head sha."""
        self._ensure_mirror()
        self._git("fetch", "-q", "--no-tags", "--filter=blob:none", "--end-of-options", "origin",
                  f"+refs/heads/{self.args.branch}:{self._tracking}")
        head = self._git("rev-parse", "--verify", "--end-of-options",
                         f"{self._tracking}^{{commit}}").strip()
        if not _SHA.fullmatch(head):
            raise GitError("the branch head is not a commit")
        self._head = head
        return head

    def is_ancestor(self, a: str, b: str) -> bool:
        return self.runner.is_ancestor(str(self.mirror), a, b)

    # the fetcher contract (R3) --------------------------------------------

    def list_units(self, wm: Optional[str] = None, horizon_us: Optional[int] = None) -> List[UnitRef]:
        """First-parent commits after ``wm`` up to the fetched head, oldest first.

        @param wm The watermark sha; None lists from the horizon (all when None)
        @param horizon_us Only commits committed at or after this time (µs UTC)
        @raises HistoryRewritten when ``wm`` is not an ancestor of the head

        Without a watermark (a first read), the command's ``--max-units`` keeps
        only the newest that many commits (``--max-count`` is applied before
        ``--reverse``, so the result is still oldest first).
        """
        head = self.fetch()
        if self.args.commit_range is not None:
            return self._list_range(head, wm)
        args = ["rev-list", "--first-parent", "--reverse"]
        if horizon_us is not None:
            args.append(f"--since=@{int(horizon_us) // 1_000_000}")
        if wm is None and self.args.max_units is not None:
            args.append(f"--max-count={int(self.args.max_units)}")
        args += ["--end-of-options", head]
        if wm is not None:
            if not isinstance(wm, str) or not _SHA.fullmatch(wm):
                raise HistoryRewritten("the saved position is not a commit id")
            if not self.is_ancestor(wm, head):
                raise HistoryRewritten("the saved commit is no longer in this branch's history")
            args.append(f"^{wm}")
        shas = [s for s in self._git(*args).split() if s]
        return [UnitRef(adapter="code", root_id=self.args.root_id, unit_id=s, rev=s) for s in shas]

    def _list_range(self, head: str, wm: Optional[str]) -> List[UnitRef]:
        """The pinned range's first-parent commits after ``wm`` (else its
        base) up to its tip, oldest first. The tip must be
        on the fetched branch and the base before it; the tip is then this
        source's newest change, so a run ends at the tip.

        @raises HistoryRewritten when the range or ``wm`` is not on that line
        """
        base, tip = self.args.commit_range
        # First-parent membership, not ancestry: a commit
        # reached only through a merge's second parent would not bound the
        # first-parent walk, so the list would not be the range documented.
        line = self._git("rev-list", "--first-parent", "--end-of-options", head).split()
        if tip not in line:
            raise HistoryRewritten("the pinned last commit is not on this branch's line")
        upto = line[line.index(tip):]   # tip, then its first-parent ancestors, newest first
        if base not in upto[1:]:
            raise HistoryRewritten("the pinned first commit is not before the pinned last one")
        start = base
        if wm is not None:
            if not isinstance(wm, str) or not _SHA.fullmatch(wm):
                raise HistoryRewritten("the saved position is not a commit id")
            if wm not in upto:
                raise HistoryRewritten("the saved commit is not in the pinned range")
            if upto.index(wm) < upto.index(base):
                start = wm
        self._head = tip
        shas = [s for s in self._git("rev-list", "--first-parent", "--reverse",
                                     "--end-of-options", tip, f"^{start}").split() if s]
        return [UnitRef(adapter="code", root_id=self.args.root_id, unit_id=s, rev=s) for s in shas]

    def canonical_url(self, ref: UnitRef) -> str:
        repo = github_repo(self.args.root_id)
        if repo is not None:
            return GITHUB_COMMIT_URL.format(repo=repo, sha=ref.unit_id)
        # Only a hand-built CodeArgs (a test's local repository) has another
        # root: name the commit under its remote.
        return f"{self.args.remote.rstrip('/')}/commit/{ref.unit_id}"

    def branch_exists(self) -> bool:
        """The branch is on the remote (one ``ls-remote``, no mirror write;
        the GitHub register check). Bounded by
        :data:`ANCESTRY_TIMEOUT_S`: an https connection has no ssh keepalive,
        so a stalled one would hold ``register``.

        @raises AuthExpired (GitHubNotFound), or GitError (also on a timeout)
        """
        proc = self.runner.call(["ls-remote", "--heads", "--end-of-options", self.args.remote,
                                 f"refs/heads/{self.args.branch}"], timeout=ANCESTRY_TIMEOUT_S)
        if proc.returncode != 0:
            self.runner._raise(proc.stderr or f"git exited {proc.returncode}")
        return bool((proc.stdout or "").strip())

    def default_branch(self) -> str:
        """The branch the remote's HEAD names (one ``ls-remote --symref``, no
        mirror write; register's default for a GitHub source with no
        ``--branch``). Bounded like :meth:`branch_exists`.

        @raises AuthExpired (GitHubNotFound), or GitError (also on a
            timeout); NoDefaultBranch when HEAD names no branch, or one that
            is not a plain branch name
        """
        proc = self.runner.call(["ls-remote", "--symref", "--end-of-options", self.args.remote,
                                 "HEAD"], timeout=ANCESTRY_TIMEOUT_S)
        if proc.returncode != 0:
            self.runner._raise(proc.stderr or f"git exited {proc.returncode}")
        for line in (proc.stdout or "").splitlines():
            ref, _, name = line.partition("\t")
            if name == "HEAD" and ref.startswith("ref: refs/heads/"):
                try:
                    return validate_branch(ref[len("ref: refs/heads/"):])
                except ArgvRejected as exc:
                    raise NoDefaultBranch(str(exc)) from None
        raise NoDefaultBranch("the remote's HEAD names no branch")

    def fetch_unit(self, ref: UnitRef) -> Unit:
        """The commit as one complete unit (message + first-parent diff).

        @raises IncompleteUnit when git's output is cut; UnitGone when the
            commit is not in the mirror
        """
        sha = ref.unit_id
        if not _SHA.fullmatch(sha):
            raise UnitGone(ref.key, "not a commit id")
        # --full-index: the blob ids of the "index" lines whole, so the text
        # does not change as the mirror grows and git lengthens its
        # shortening (valkey-github, 2026-11-29: 8 became 9 characters). A
        # pass read before this flag is matched by the writer
        # (records.same_code_body).
        proc = self.runner.call(["--git-dir", str(self.mirror), "show", "--no-color",
                                 "--no-ext-diff", "--no-textconv", "--diff-merges=first-parent",
                                 "--patch", "--full-index", f"--format={_SHOW_FORMAT}",
                                 "--end-of-options", sha],
                                timeout=UNIT_TIMEOUT_S)
        if proc.returncode != 0:
            if "bad object" in (proc.stderr or "") or "unknown revision" in (proc.stderr or ""):
                raise UnitGone(ref.key, "commit not found")
            self.runner._raise(proc.stderr or "")
        text = proc.stdout
        _check_complete(text, sha, ref.key)
        subject = next((ln.strip() for ln in text.split("\n")[4:] if ln.strip()), "")
        return Unit(ref=ref, canonical_url=self.canonical_url(ref),
                    title=f"{self.args.root_id}: {subject}", body=text, complete=True,
                    linked_urls=commit_links(text, self.args.root_id) or None)

    def newest_change(self) -> str:
        """The head sha of the last fetch (fetches when none happened yet);
        the pinned tip for a ``--commit-range`` source."""
        if self.args.commit_range is not None:
            return self.args.commit_range[1]
        return self._head or self.fetch()

    @staticmethod
    def next_watermark(covered_prefix: Sequence[UnitRef]) -> Optional[str]:
        """The watermark after a covered prefix: its last commit, or None."""
        return covered_prefix[-1].unit_id if covered_prefix else None
