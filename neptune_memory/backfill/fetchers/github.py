# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""GitHub pull request and issue fetcher (goal: GitHub PR/issue reader).

Reads the pull requests and issues of one GitHub repository into units, one
per pull request or issue, with every person's comment: the conversation,
each review's summary and every inline review thread. It reads through the
``gh`` CLI's own stored login, without an agent and without a shell. It has
the document fetcher interface: ``list_units`` /
``fetch_unit`` / ``parts`` / ``delta`` / ``stale`` / ``canonical_url`` /
``cursor`` / ``is_lookback`` / ``newest_change`` / ``next_watermark``,
watermark kind ``iso-utc-us`` (an existing kind), and reuses ``docs_core``
for the unit text and its comment threads.

* **Stored command** (R39). ``neptune-memory-fetch github --
  github.com/<owner>/<repo>`` (:func:`canonical_fetch_command`), accepted
  only byte-equal to its canonical form; otherwise
  :class:`~fetchers.code.ArgvRejected` and nothing starts. The source key is
  ``github:github.com/<owner>/<repo>``.
* **Reader.** The ``gh`` program on ``PATH`` and its stored login, as the
  code family's GitHub path signs in: no token variable
  (``code.TOKEN_ENV``) reaches it, prompts and update checks are off. There
  is no MCP connection, so the family has no ``--reader``; ``register``
  checks the repository with the same login. gh runs with one environment
  everywhere (:func:`gh_env`): the fetch child's allowlist
  (``fetch_proc.child_env``), which keeps the variables that say where gh's
  login lives (:data:`fetch_proc.GH_LOGIN_ENV`: its config directory and the
  keyring's session bus), so the sign-in check in ``preflight`` and
  ``register`` sees the login the run will use.
* **Read-only allowlist.** Every call is ``gh api --method GET`` of one path
  matching :data:`ALLOWED_PATHS` for this source's repository, checked
  before the call (:class:`CallNotAllowed`). The Search API is never used
  (its 1000-result cap); the issues list is paged whole.
* **Listing.** ``GET /repos/<repo>/issues?state=all&sort=updated&direction=
  asc&per_page=100&page=1&since=<cursor>``, keyset-paged: after a full page
  the cursor moves to its last row's ``updated_at`` and page 1 is asked
  again, so an item updated mid-listing is met again rather than lost; pull
  requests come back in it with a ``pull_request`` key. A unit's rev is its
  ``updated_at`` (integer µs; what moves it is below), so the listing alone
  knows every rev and the watermark filters it
  (the first ``since`` is the run's start, the watermark; a first read has
  none and lists the whole history: the interview's horizon answer is not
  applied by any family yet). A unit changed after the run's frozen
  ``until`` waits for the next run; one covered at its rev by an earlier
  pass is left out. Every bot-opened item and every conversation too long to
  read is decided at listing, so those skips do not hold the covered prefix
  back. A person's item is read at fetch, so a fetch that GitHub does not
  answer, an item deleted in between, or a review-comment overflow (under
  Bounded calls) is a fetch-time skip, which the next run lists again. GitHub's ``since`` is inclusive
  ("updated at or after", checked live 2026-11-24). Inside a block of more
  than 100 items with the same ``updated_at`` second the walk is by page
  number, so an update between two of its pages can still shift one row out
  of that block's listing; it is read when it next changes.
* **What moves the rev** (checked live 2026-11-25 on valkey-io/valkey). On 51 open pull requests with reviews or inline
  comments and 8 merged ones, the issue record's ``updated_at`` was never
  older than the newest review ``submitted_at`` or inline comment
  ``created_at`` (replies included; e.g. #5585: review and its two inline
  comments 07:28:31-32Z, issue 07:28:32Z), and the pull request record's
  ``updated_at`` equalled the issue record's on all 51, so listing
  ``/pulls?sort=updated`` as well would find nothing newer. 132 edited
  conversation comments were all at or before their issue's ``updated_at``.
  One edit of an inline review comment moved neither record (#5572: edited
  18:50:43Z, issue and pull request 18:48:42Z): an edited inline comment is
  read with its new text only when the item next changes.
* **Units.** ``unit_id`` is ``pull/<n>`` or ``issues/<n>`` (the item's own
  path); the key is ``github:github.com/<o>/<r>:pull/<n>`` and the canonical
  URL ``https://github.com/<o>/<r>/pull/<n>``. The text is the docs frame
  (``docs_core.document_text``; noun ``review`` for a pull request,
  ``document`` for an issue), a line naming the item, its state, labels and
  reviews, the description, then the comment threads: each conversation
  comment, each review with a summary, and each inline thread (a reply
  joins its root through ``in_reply_to_id``, pinned to its file and line,
  ``outdated`` when the line is gone), every comment headed by its author
  and time, with the author's standing in the repository (``alice
  (member)``, ``bob (outside contributor)``), so the construer can tell a
  maintainer's decision from anyone's suggestion; a line before the
  description says so (:data:`STANDING_NOTE`). A GitHub login is not a
  NeptuneMemory login, so no claim is attributed to an actor (``github`` is
  not in ``records.COMMENT_ADAPTERS``). Parts are the description's sections and one
  ``comment:<kind>-<id>`` part per thread. REST gives no thread resolution,
  so every thread is ``open``.
* **People only.** An author with ``type`` ``Bot`` or a login ending
  ``[bot]`` is a bot: its comments are left out, except an inline review
  thread a bot started and a person answered, which is kept whole (the
  person's reply only makes sense with it). A pull request or issue a bot opened is read at listing and
  listed only when a person wrote in it or reviewed it (a CI failure report
  people diagnosed); one only bots wrote in is left out and counted
  (``bot_only``).
* **Bounded calls.** Every call waits at most :data:`CALL_TIMEOUT_S` and is
  made once more after a timeout. A rate limit waits for GitHub's reset
  (``GET /rate_limit``), touching progress, at most :data:`RATE_WAIT_MAX_S`
  per call; past that the read fails as transient and the run retries. A
  core limit refused again after its wait waits at least
  :data:`CORE_RETRY_MIN_S`, so a reset already past is not retried each second.
  The waits touch progress during listing and fetch alike. No list makes a
  skip, at listing or at fetch: the conversation, the reviews and the inline
  review comments are each read to :data:`MAX_ITEM_PAGES` pages of
  :data:`PER_PAGE` (10,000 rows). A list of exactly 10,000 is read whole;
  when GitHub has more, the unit says in one line that the rest was not read
  (:data:`NOT_ALL_READ`). The unit is complete either way, so it covers and
  the watermark moves (re-review nit 3 removed the
  listing-time skip of a long conversation, which dropped a readable item).
  An item GitHub no longer shows is ``unreadable``.
* **Dedupe** with the code family: a merged pull request's
  ``merge_commit_sha`` is in :attr:`Unit.linked_urls` as the code family's
  canonical commit URL, so claims its squash commit already gave are shown
  to the construer as ``prior``. A pull request's body also links the issues
  of the same repository its closing keywords name (``Fixes #12``,
  :func:`closing_issue_links`). The writer records each link as a
  ``dcterms:references`` edge to the linked unit when it exists
  (``Writer._link``). The timeline API (``cross-referenced`` and ``closed``
  events) is not read, so a closure made elsewhere is not linked.
* **Redaction** (R38). Titles, bodies, logins, paths and comments go through
  ``redaction.redact_harvested`` (fail closed) before anything is hashed,
  cached or returned.
* **Sign-in** (R40). A refused or missing gh login (401, "not logged in") is
  ``AuthExpired("github")``; a 403 that is not a rate limit (the
  organization's single sign-on, lost access to the repository) is
  :class:`GithubAccessRefused`, which a person fixes and signing in again
  does not; every call is ``gh api --hostname
  github.com``; a repository GitHub does not show is
  :class:`~fetchers.code.GitHubNotFound`. v2 never runs a sign-in tool.

@module neptune_memory.backfill.fetchers.github
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from neptune_memory.backfill import watermark_kinds as wk
from neptune_memory.backfill.core import ListingBlocked
from neptune_memory.backfill.fetchers import code as code_fetcher
from neptune_memory.backfill.fetchers import docs_core
from neptune_memory.backfill.fetchers.code import ArgvRejected, GitHubNotFound
from neptune_memory.backfill.redaction import redact_harvested
from neptune_memory.backfill.units import AuthExpired, Unit, UnitGone, UnitRef, Window

FAMILY = "github"
#: argv[0:2] of every stored github fetch command.
ENTRY = ("neptune-memory-fetch", FAMILY)
WATERMARK_KIND = "iso-utc-us"
CANONICAL_BASE = "https://github.com/"
API_VERSION = "2022-11-28"
PER_PAGE = 100
#: Longest one gh call may take; one more try after a timeout.
CALL_TIMEOUT_S = 120
#: Calls of the issues list one listing makes at most (100 items each).
MAX_LIST_PAGES = 5000
#: Pages of one item's comment list (100 each) read; past them the unit says
#: the rest was not read (:data:`NOT_ALL_READ`).
MAX_ITEM_PAGES = 100
#: Longest wait for a rate limit to reset, per call.
RATE_WAIT_MAX_S = 3700
#: How often a long wait touches progress.
WAIT_STEP_S = 30
#: Secondary-limit waits when GitHub gives no reset time.
SECONDARY_WAITS_S = (60, 120, 300)
#: The wait when the rate-limit probe itself fails (a core limit may be on).
UNKNOWN_WAIT_S = 60
#: The least wait for a core limit refused again after a wait for its reset:
#: a reset already past (clock skew, or GitHub still refusing after it) would
#: otherwise make every wait one second.
CORE_RETRY_MIN_S = 60
MAX_LINKED = 20
#: How much of a failed call's stdout is scanned (and kept) with its stderr.
ERR_SCAN = 2000

_N = r"[1-9][0-9]{0,8}"
_PAGE = r"per_page=100&page=" + _N
_ISO_Q = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z"
#: The only paths a fetcher may GET; ``{repo}`` is the source's own repository.
ALLOWED_PATHS = (
    r"/repos/{repo}/issues\?state=all&sort=updated&direction=asc&" + _PAGE
    + r"(?:&since=" + _ISO_Q + ")?",
    r"/repos/{repo}/issues/" + _N,
    r"/repos/{repo}/issues/" + _N + r"/comments\?" + _PAGE,
    r"/repos/{repo}/pulls/" + _N,
    r"/repos/{repo}/pulls/" + _N + r"/reviews\?" + _PAGE,
    r"/repos/{repo}/pulls/" + _N + r"/comments\?" + _PAGE,
    r"/rate_limit",
)
_UNIT = re.compile(r"(pull|issues)/(" + _N + ")")
#: GitHub's closing keywords before an issue of the same repository: ``#N``,
#: ``owner/repo#N`` or the issue's URL (GitHub's "Linking a pull request to an
#: issue" list; case-insensitive, an optional colon). ``unresolved #3`` is not
#: one: the keyword must start a word.
_CLOSING = re.compile(
    r"(?<![\w-])(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?):?[ \t]+"
    r"(?:https://github\.com/(?P<uo>[A-Za-z0-9-]+)/(?P<ur>[A-Za-z0-9._-]+)/issues/(?P<un>" + _N + r")"
    r"|(?:(?P<so>[A-Za-z0-9-]+)/(?P<sr>[A-Za-z0-9._-]+))?#(?P<n>" + _N + r"))(?![\w/#])",
    re.IGNORECASE)
#: Text GitHub does not act on: fenced code blocks (``` and ~~~), inline code
#: and HTML comments (a pull request template's ``<!-- Fixes #123 -->`` or
#: `` `Fixes #123` `` example).
_NOT_ACTED = re.compile(r"```.*?(?:```|\Z)|~~~.*?(?:~~~|\Z)|<!--.*?(?:-->|\Z)|`[^`\n]*`",
                        re.DOTALL)
_RATE = re.compile(r"(?i)rate limit|HTTP 429|abuse detection")
_AUTH = re.compile(r"(?i)HTTP 401|Bad credentials|gh auth login|not logged in|"
                   r"authentication required|requires authentication")
#: gh could not reach GitHub at all: DNS, connection, proxy or TLS failure,
#: as gh 2.95 prints it ("error connecting to <host>", "proxyconnect tcp: dial
#: tcp ...: connection refused", "x509: ...") and its auth-status timeout entry.
#: Preflight says "could not reach GitHub" for these, not "sign in" (re-review
#: SHOULD 2).
NETWORK = re.compile(r"(?i)error connecting to|check your internet connection|dial tcp|"
                     r"proxyconnect|no such host|connection refused|connection reset|"
                     r"i/o timeout|network is unreachable|TLS handshake|x509:|"
                     r"certificate signed by unknown authority|Timeout trying to log in")
#: ``gh auth status``'s own words for a host with no login at all.
NOT_LOGGED_IN = re.compile(r"(?i)not logged in")
#: gh's own status words only: a bare "Not Found" or "Gone" in a 5xx or 403
#: body is not an item that is gone (security review nit 8).
_NOT_FOUND = re.compile(r"\bHTTP 4(?:04|10)\b")
_FORBIDDEN = re.compile(r"(?i)HTTP 403|Resource protected by organization SAML")
_SSO = re.compile(r"(?i)SAML|single sign-on|\bSSO\b")
#: GitHub's ``author_association`` in words: the author's standing in the repository.
STANDING = {"OWNER": "owner", "MEMBER": "member", "COLLABORATOR": "collaborator",
            "CONTRIBUTOR": "contributor", "FIRST_TIME_CONTRIBUTOR": "first-time contributor",
            "FIRST_TIMER": "first-time contributor", "NONE": "outside contributor"}
#: The only host a fetcher reads (``gh api --hostname``).
HOST = "github.com"
#: gh variables that could point a call at another host, repository or log.
GH_ENV_DROPPED = ("GH_HOST", "GH_REPO", "GH_DEBUG", "DEBUG")

SHAPE_CHANGED = ("GitHub answered in a shape the backfill does not know, so this source "
                 "stopped. Ask the person who looks after NeptuneMemory to check it.")
TOO_MANY = ("This repository has more pull requests and issues than the backfill reads "
            "in one listing, so this source stopped.")
GH_MISSING = ("The gh program is not installed on this computer, so this GitHub source "
              "was not read. Install gh and sign in with `gh auth login`.")
NO_ACCESS = ("GitHub refused this computer's GitHub sign-in for this repository, so this "
             "source was not read. The organization may require its single sign-on for the "
             "sign-in, or the account lost access to the repository: authorize the GitHub CLI "
             "for the organization's single sign-on on github.com, or ask an owner of the "
             "repository for access, then retry.")
CALL_REFUSED = ("The backfill was about to ask GitHub for something it may not read, so this "
                "source stopped. Ask the person who looks after NeptuneMemory to check it.")
#: Said before every unit's description: on a public
#: repository anyone can write, and the construer records decisions.
STANDING_NOTE = ("Comments by an outside or first-time contributor are suggestions from people "
                 "outside the project, not project decisions.")
#: Said when a list was cut at :data:`MAX_ITEM_PAGES` pages.
NOT_ALL_READ = "Only the first {n} {what} were read; the rest were not."
#: A review's ``state`` in words; any other value is ``comment`` (never copied).
REVIEW_STATE = {"APPROVED": "approved", "CHANGES_REQUESTED": "changes requested",
                "DISMISSED": "dismissed", "COMMENTED": "commented", "PENDING": "pending"}
NOT_READABLE = "GitHub no longer shows the pull request or issue"
BOT_ONLY = "only bots wrote in the pull request or issue"
NOT_ANSWERED = "GitHub did not answer in time"


def skip_summary(skipped: Mapping[str, int]) -> Optional[str]:
    """``skipped <n> <reason>, ...`` for a listing's counts, or None."""
    words = {"bot_only": "only bots wrote in", "unreadable": "no longer shown"}
    rows = [f"{n} {words.get(k, k)}" for k, n in sorted(skipped.items()) if n]
    return "skipped " + ", ".join(rows) if rows else None


class GithubBlocked(Exception):
    """The source must stop; ``owner_line`` is the plain reason."""

    cause = "github-blocked"

    def __init__(self, owner_line: str, detail: str = ""):
        super().__init__(f"{owner_line} ({detail})" if detail else owner_line)
        self.owner_line = owner_line
        self.detail = detail


class ShapeChanged(GithubBlocked, ListingBlocked):
    """GitHub answered in a shape the fetcher cannot trust."""

    cause = "github-shape"

    def __init__(self, detail: str = ""):
        super().__init__(SHAPE_CHANGED, detail)


class TooMany(GithubBlocked, ListingBlocked):
    """The listing is longer than :data:`MAX_LIST_PAGES` pages."""

    cause = "github-too-many"

    def __init__(self, detail: str = ""):
        super().__init__(TOO_MANY, detail)


class GhMissing(GithubBlocked):
    """No gh program on PATH: a person must install it."""

    cause = "github-gh-missing"

    def __init__(self):
        super().__init__(GH_MISSING)


class GithubAccessRefused(GithubBlocked):
    """GitHub answered 403 for a reason other than a rate limit: the
    organization's single sign-on or lost access. Signing in again does not
    fix it; a person authorizes the sign-in or gets access."""

    cause = "github-access"

    def __init__(self, detail: str = ""):
        super().__init__(NO_ACCESS, detail)


class CallNotAllowed(GithubBlocked):
    """A path outside :data:`ALLOWED_PATHS` (never sent). No retry can make
    it allowed, so the source stops for a person (security review nit 6)."""

    cause = "github-call-refused"

    def __init__(self, detail: str = ""):
        super().__init__(CALL_REFUSED, detail)


class GhError(RuntimeError):
    """gh failed for a reason other than sign-in, a rate limit or a missing item."""


class _RateLimited(Exception):
    pass


def closing_issue_links(body, repo: str) -> List[str]:
    """The issues of ``repo`` a pull request's body closes with a GitHub
    closing keyword, as their canonical URLs, in order, each once, at most
    :data:`MAX_LINKED`. A reference to another repository is never linked;
    fenced code and HTML comments are not read (:data:`_NOT_ACTED`). Only
    numbers leave this function, so the raw body may be passed."""
    if not isinstance(body, str) or not body:
        return []
    text = _NOT_ACTED.sub(" ", body)
    out: List[str] = []
    for m in _CLOSING.finditer(text):
        if m.group("un"):
            owner, name, num = m.group("uo"), m.group("ur"), m.group("un")
        else:
            owner, name, num = m.group("so"), m.group("sr"), m.group("n")
        if owner is not None and f"{owner}/{name}".lower() != repo.lower():
            continue
        url = f"{CANONICAL_BASE}{repo}/issues/{int(num)}"
        if url not in out and len(out) < MAX_LINKED:
            out.append(url)
    return out


def stored_description(text: str) -> str:
    """The description of a pull request or issue unit's stored copy: the
    text after its ``# Description`` heading, before its comments (the
    ``link`` verb reads closing keywords there; comments do not close
    issues). Empty when the copy has no description heading."""
    head = "\n# Description\n\n"
    i = (text or "").find(head)
    if i < 0:
        return ""
    rest = text[i + len(head):]
    j = rest.find("\n" + docs_core.COMMENTS_HEADING + "\n")
    return rest if j < 0 else rest[:j]


class _NotFound(Exception):
    pass


class _Unanswered(Exception):
    pass


class _BotOnly(Exception):
    pass


# ── the stored command ─────────────────────────────────────────────────────

@dataclass(frozen=True)
class GithubArgs:
    """The typed fields of a validated github fetch command."""

    root: str
    repo: str
    argv: Tuple[str, ...] = ()


def check_root(root) -> str:
    """``root`` if it is ``github.com/<owner>/<repo>``.

    @raises ArgvRejected otherwise
    """
    if not isinstance(root, str) or code_fetcher.github_repo(root) is None:
        raise ArgvRejected(f"root {root!r} is not github.com/<owner>/<repo>")
    return root


def canonical_fetch_command(root: str) -> str:
    """The stored ``memory:fetch_command`` for a github source (``register`` writes it).

    @raises ArgvRejected for a root the grammar refuses
    """
    check_root(root)
    return shlex.join([*ENTRY, "--", root])


def parse_fetch_command(stored: str) -> GithubArgs:
    """Validate a stored github fetch command; never runs anything.

    @raises ArgvRejected unless ``stored`` is the canonical command
    """
    if not isinstance(stored, str) or not stored:
        raise ArgvRejected("no stored command")
    try:
        argv = shlex.split(stored)
    except ValueError as exc:
        raise ArgvRejected(f"unparseable: {exc}") from None
    if tuple(argv[:2]) != ENTRY:
        raise ArgvRejected("not a github fetch command")
    if len(argv) != 4 or argv[2] != "--":
        raise ArgvRejected("expected '--' then exactly one repository")
    root = check_root(argv[3])
    if canonical_fetch_command(root) != stored:
        raise ArgvRejected("not in canonical form")
    return GithubArgs(root=root, repo=code_fetcher.github_repo(root), argv=tuple(argv))


def unit_key(root: str, unit_id: str) -> str:
    return f"{FAMILY}:{root}:{unit_id}"


# ── gh ─────────────────────────────────────────────────────────────────────

#: Settings every gh call runs with: no prompt, no update check, no colour or pager.
GH_SETTINGS = {"GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1", "NO_COLOR": "1",
               "GH_PAGER": "", "PAGER": "cat"}


def gh_env(environ: Optional[Mapping[str, str]] = None) -> dict:
    """The one environment gh runs with, in the fetch child, ``register``
    and ``preflight`` alike: the fetch child's
    allowlist (``fetch_proc.child_env``, which keeps where gh's login lives),
    without a token variable or a variable that points gh elsewhere
    (:data:`GH_ENV_DROPPED`), plus :data:`GH_SETTINGS`."""
    from neptune_memory.backfill.fetch_proc import child_env
    env = {k: v for k, v in child_env(os.environ if environ is None else environ).items()
           if k not in code_fetcher.TOKEN_ENV and k not in GH_ENV_DROPPED}
    env.update(GH_SETTINGS)
    return env


class GhRunner:
    """Runs ``gh api --method GET <path>``: an argv list, never a shell, with
    no token variable and prompts off. Returns stdout; classifies failures.

    @raises GhMissing, AuthExpired, GithubAccessRefused, _RateLimited, _NotFound,
        TimeoutError, GhError
    """

    def __init__(self, gh: Optional[str] = None, source_key: str = FAMILY,
                 environ: Optional[Mapping[str, str]] = None):
        self.gh = gh if gh is not None else shutil.which("gh")
        self.source_key = source_key
        self.env = gh_env(environ)

    def __call__(self, path: str, timeout: float = CALL_TIMEOUT_S) -> str:
        if not self.gh:
            raise GhMissing()
        argv = [self.gh, "api", "--hostname", HOST, "--method", "GET",
                "-H", "Accept: application/vnd.github+json",
                "-H", f"X-GitHub-Api-Version: {API_VERSION}", path]
        try:
            # errors="replace": a stray byte in an error body must not escape the classifier.
            r = subprocess.run(argv, env=self.env, stdin=subprocess.DEVNULL,  # noqa: S603
                               capture_output=True, text=True, errors="replace",
                               timeout=timeout, shell=False)
        except subprocess.TimeoutExpired:
            raise TimeoutError(path) from None
        except FileNotFoundError:
            raise GhMissing() from None
        if r.returncode == 0:
            return r.stdout
        # Error text only (never a unit body): stdout bounded, stderr whole.
        err = f"{r.stderr or ''}\n{(r.stdout or '')[:ERR_SCAN]}"
        if _RATE.search(err):
            raise _RateLimited(err)
        if _AUTH.search(err):
            raise AuthExpired("github", self.source_key, "the gh sign-in was refused")
        if _NOT_FOUND.search(err):
            raise _NotFound(path)
        if _FORBIDDEN.search(err):
            # Not a rate limit (checked first): the organization's single sign-on
            # or lost access. Signing in again cannot help;
            # a person authorizes the sign-in or is given access.
            raise GithubAccessRefused("single sign-on" if _SSO.search(err) else "HTTP 403")
        # Not cut here: fetch_proc redacts the whole text before it cuts it.
        raise GhError(err.strip())


# ── the fetcher ────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class PriorPass:
    """What the newest pass record of a unit says."""

    covered_end_us: Optional[int] = None
    parts: Optional[str] = None


@dataclass
class _Item:
    unit: Unit
    parts: List[Tuple[str, str]]


def _int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _need(cond, what: str) -> None:
    if not cond:
        raise ShapeChanged(what)


def _login(user) -> str:
    if not isinstance(user, dict):
        return "ghost"  # a deleted account
    login = user.get("login")
    return login if isinstance(login, str) and login else "ghost"


def is_bot(user) -> bool:
    """True for a GitHub App or bot account."""
    if not isinstance(user, dict):
        return False
    login = user.get("login") if isinstance(user.get("login"), str) else ""
    return user.get("type") == "Bot" or login.endswith("[bot]")


def _us(value, what: str) -> int:
    try:
        return wk.to_us(value, WATERMARK_KIND)
    except wk.MalformedRegistration:
        raise ShapeChanged(f"{what} is not a time") from None


class GithubFetcher:
    """One github source: list its pull requests and issues, fetch one as a unit.

    @param runner ``(path, timeout) -> stdout`` (:class:`GhRunner` in production)
    @param sleep, clock Waits and time (tests)
    """

    kind = WATERMARK_KIND

    def __init__(self, args: GithubArgs, runner: Callable[..., str], *,
                 source_key: Optional[str] = None,
                 redact: Optional[Callable[[str], str]] = None,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.time):
        self.args = args
        self.source_key = source_key or f"{FAMILY}:{args.root}"
        self.redact = redact or redact_harvested
        self._run = runner
        self._sleep = sleep
        self._clock = clock
        self._allowed = tuple(re.compile(p.replace("{repo}", re.escape(args.repo)))
                              for p in ALLOWED_PATHS)
        self._listed: Dict[str, Mapping] = {}
        self._items: Dict[str, _Item] = {}
        self._newest: Optional[int] = None
        self.skipped: Dict[str, int] = {"bot_only": 0, "unreadable": 0}
        self.exhausted = False
        self.on_progress: Optional[Callable[[], None]] = None

    @classmethod
    def from_registration(cls, registration: Mapping, *, runner=None) -> "GithubFetcher":
        """Validate a github registration and its stored command.

        @raises ArgvRejected before anything is started
        """
        args = parse_fetch_command(registration.get("fetch_command") or "")
        key = registration.get("source_key")
        if key != f"{FAMILY}:{args.root}" or registration.get("root_id", args.root) != args.root:
            raise ArgvRejected("the stored command names another source")
        return cls(args, runner or GhRunner(source_key=key), source_key=key)

    @property
    def lookback_s(self) -> int:
        return 0

    def close(self) -> None:
        """Nothing stays open between calls."""

    def _progress(self) -> None:
        hook = self.on_progress
        if hook is not None:
            try:
                hook()
            except Exception:  # noqa: BLE001 — progress never fails a listing
                pass

    # calls ------------------------------------------------------------------

    def _wait(self, seconds: float) -> None:
        end = self._clock() + max(0.0, seconds)
        while True:
            left = end - self._clock()
            if left <= 0:
                return
            self._progress()
            self._sleep(min(WAIT_STEP_S, left))

    def _reset_in(self) -> Tuple[str, Optional[float]]:
        """``("core", seconds to its reset)``, ``("free", None)`` when the core
        limit is not exhausted (so the refusal was a secondary limit), or
        ``("unknown", None)`` when the probe itself failed."""
        try:
            doc = json.loads(self._run("/rate_limit", timeout=CALL_TIMEOUT_S))
            core = doc["resources"]["core"]
            if core.get("remaining", 1) > 0:
                return "free", None
            return "core", max(0.0, float(core["reset"]) - self._clock()) + 1
        except (AuthExpired, GithubBlocked):
            raise
        except Exception:  # noqa: BLE001 — the probe failed; a core limit may still be on
            return "unknown", None

    def _get(self, path: str):
        """One allowlisted GET as JSON, with a timeout retry and rate-limit waits.

        @raises CallNotAllowed, _NotFound, _Unanswered, AuthExpired, GhMissing,
            GithubAccessRefused, GhError (transient), ShapeChanged
        """
        if not any(p.fullmatch(path) for p in self._allowed) or path == "/rate_limit":
            raise CallNotAllowed(f"GET {path.split('?')[0]} is not a read the backfill may call")
        waited = 0.0
        secondary = 0
        core_waits = 0
        timeouts = 0
        while True:
            self._progress()
            try:
                text = self._run(path, timeout=CALL_TIMEOUT_S)
            except TimeoutError:
                timeouts += 1
                if timeouts >= 2:
                    raise _Unanswered(path) from None
                continue
            except _RateLimited:
                kind, wait = self._reset_in()
                if kind == "unknown":
                    wait = UNKNOWN_WAIT_S
                elif kind == "core":
                    if core_waits:
                        wait = max(wait, CORE_RETRY_MIN_S)
                    core_waits += 1
                elif kind == "free":
                    if secondary >= len(SECONDARY_WAITS_S):
                        raise GhError("GitHub kept refusing calls for a rate limit") from None
                    wait = SECONDARY_WAITS_S[secondary]
                    secondary += 1
                if waited + wait > RATE_WAIT_MAX_S:
                    raise GhError("the GitHub rate limit did not reset in time") from None
                print(f"[bf2-fetch] {self.source_key}: GitHub rate limit, waiting "
                      f"{int(wait)} s", file=sys.stderr, flush=True)
                self._wait(wait)
                waited += wait
                continue
            except _NotFound:
                if path.startswith(f"/repos/{self.args.repo}/issues?"):
                    raise GitHubNotFound(self.source_key) from None
                raise
            try:
                return json.loads(text)
            except (TypeError, ValueError):
                raise ShapeChanged(f"GET {path.split('?')[0]}: the reply is not JSON") from None

    def _pages(self, path: str, cap: int) -> Tuple[List[Mapping], bool]:
        """(the rows of a paged list's first ``cap`` pages, True when GitHub has
        more after them). After ``cap`` full pages one more page is read to
        tell a list of exactly ``cap`` pages from a longer one; its rows are
        not kept (correctness review S1: a cut list is read, never skipped)."""
        out: List[Mapping] = []
        sep = "&" if "?" in path else "?"
        for page in range(1, cap + 2):
            rows = self._get(f"{path}{sep}per_page={PER_PAGE}&page={page}")
            _need(isinstance(rows, list), f"{path.split('?')[0]} is not a list")
            for r in rows:
                _need(isinstance(r, dict), f"{path.split('?')[0]} has a row that is not an object")
            if page > cap:
                return out, bool(rows)
            out += rows
            if len(rows) < PER_PAGE:
                return out, False
        return out, False  # not reached: the cap + 1 page returns

    # listing ----------------------------------------------------------------

    def check_repository(self) -> None:
        """One read of the listing's first page (``register``'s root check).

        @raises GitHubNotFound, AuthExpired, GhMissing, ShapeChanged, GhError
        """
        rows = self._get(f"/repos/{self.args.repo}/issues?state=all&sort=updated"
                         f"&direction=asc&per_page={PER_PAGE}&page=1")
        _need(isinstance(rows, list), "the issues list is not a list")

    def list_units(self, window: Window,
                   prior: Optional[Mapping[str, PriorPass]] = None) -> List[UnitRef]:
        """The source's pull requests and issues up to the run's frozen end,
        oldest rev first.

        Keyset paging over ``sort=updated&direction=asc``: after each full page
        the next request is page 1 again with ``since`` = the last row's
        ``updated_at`` (inclusive), so an item updated while the listing runs
        moves past the cursor and is met again, never skipped (a page-number
        walk would shift every later row one place earlier and lose one).
        Only a block of more than one page of equal ``updated_at`` is walked
        by page number. A row seen twice keeps its newest copy.

        A bot-opened item is read here, so that one no person wrote in is
        left out of the listing (``bot_only``) instead of being skipped at
        fetch time, where it would hold the watermark back on every run.

        @param window The run's ``Window``: ``start`` (µs, the watermark) is
            the first ``since``, ``until`` the frozen end
        @param prior Unit key -> the newest pass's coverage; an item whose rev
            is not past its covered end is left out
        @raises TooMany, ShapeChanged, AuthExpired, GitHubNotFound, GhMissing,
            GhError, redaction.RedactionUnavailable; nothing is listed then
        """
        self.exhausted = False
        self.skipped = {"bot_only": 0, "unreadable": 0}
        self._listed = {}
        self._items = {}
        base = f"/repos/{self.args.repo}/issues?state=all&sort=updated&direction=asc"
        cursor = wk.format_us(window.start, WATERMARK_KIND) if _int(window.start) else None
        rows_by_id: Dict[str, Mapping] = {}
        page = 1
        for _call in range(MAX_LIST_PAGES):
            since = f"&since={cursor}" if cursor else ""
            rows = self._get(f"{base}&per_page={PER_PAGE}&page={page}{since}")
            _need(isinstance(rows, list), "the issues list is not a list")
            for row in rows:
                rows_by_id[self._unit_id(row)] = row
            if len(rows) < PER_PAGE:
                break
            last = rows[-1]["updated_at"]
            if last == cursor:
                page += 1  # a block of equal times wider than one page
            else:
                cursor, page = last, 1
        else:
            raise TooMany(f"more than {MAX_LIST_PAGES} calls of {PER_PAGE} items")
        listed: List[UnitRef] = []
        newest: Optional[int] = None
        for unit_id, row in rows_by_id.items():
            ref = UnitRef(adapter=FAMILY, root_id=self.args.root, unit_id=unit_id,
                          rev=_us(row["updated_at"], "updated_at"))
            if ref.rev > window.until:
                continue  # changed after the frozen end: the next run reads it
            newest = ref.rev if newest is None else max(newest, ref.rev)
            if not self._newer(ref, (prior or {}).get(ref.key)):
                continue  # covered at this rev (when a caller passes prior; Session does not)
            self._listed[unit_id] = row
            if is_bot(row.get("user")) and not self._worth_reading(unit_id, row):
                continue
            listed.append(ref)
        refs = sorted(listed, key=lambda r: (r.rev, int(r.unit_id.split("/")[1])))
        self._newest = newest
        self.exhausted = True
        return refs

    def _worth_reading(self, unit_id: str, row: Mapping) -> bool:
        """Read a bot-opened item now: True when a person wrote in it (its
        unit is kept for fetch_unit); False, counted, when not. A bot issue
        with no comments has no one else in it: no call is made.

        @raises GhError when GitHub does not answer twice: the listing fails
            and the run retries it, rather than leave the item out (the
            watermark would pass it and it would not be listed again)"""
        if unit_id.startswith("issues/") and row.get("comments") == 0:
            self.skipped["bot_only"] += 1
            self._listed.pop(unit_id, None)
            return False
        self._progress()
        try:
            self._read(unit_id)
            return True
        except _BotOnly:
            self.skipped["bot_only"] += 1
        except _NotFound:
            self.skipped["unreadable"] += 1
        except _Unanswered:
            raise GhError(f"GitHub did not answer for {unit_id}") from None
        self._listed.pop(unit_id, None)
        return False

    @staticmethod
    def _unit_id(row) -> str:
        """A listed row's ``pull/<n>`` or ``issues/<n>`` (its shape checked)."""
        _need(isinstance(row, dict), "an issues row is not an object")
        _need(_int(row.get("number")) and row["number"] > 0, "an issues row has no number")
        _need(isinstance(row.get("updated_at"), str), "an issues row has no updated_at")
        _us(row["updated_at"], "updated_at")
        kind = "pull" if isinstance(row.get("pull_request"), dict) else "issues"
        return f"{kind}/{row['number']}"

    @staticmethod
    def _newer(ref: UnitRef, prior: Optional[PriorPass]) -> bool:
        return prior is None or prior.covered_end_us is None or ref.rev > prior.covered_end_us

    # reading one item ---------------------------------------------------------

    def _r(self, text) -> str:
        return self.redact(text if isinstance(text, str) else "")

    def _when(self, value, what: str) -> str:
        return wk.format_us(_us(value, what), WATERMARK_KIND)

    def _who(self, c: Mapping) -> str:
        """The author's login and, when GitHub gives it, their standing in the
        repository (``alice (member)``, ``bob (outside contributor)``): on a
        public repository anyone can write, so the construer is told who is
        a maintainer."""
        who = docs_core.one_line(self._r(_login(c.get("user"))))
        word = STANDING.get(c.get("author_association"))
        return f"{who} ({word})" if word else who

    def _block(self, i: int, c: Mapping, what: str) -> str:
        return docs_core.comment_block(
            docs_core.COMMENT if i == 0 else docs_core.REPLY, self._who(c),
            self._when(c.get("created_at"), f"{what} created_at"), self._r(c.get("body")))

    def _conversation(self, number: int) -> Tuple[List[Tuple[int, str, str]], bool]:
        """(conversation threads, True when the list was cut)."""
        rows, cut = self._pages(f"/repos/{self.args.repo}/issues/{number}/comments",
                                MAX_ITEM_PAGES)
        out = []
        for c in rows:
            _need(_int(c.get("id")), "a comment has no id")
            if is_bot(c.get("user")) or not (c.get("body") or "").strip():
                continue
            text = docs_core.thread_text("open", "the conversation", [self._block(0, c, "comment")])
            out.append((_us(c.get("created_at"), "comment created_at"), f"comment:c-{c['id']}",
                        text))
        return out, cut

    def _reviews(self, number: int) -> Tuple[List[Tuple[int, str, str]], List[str], bool]:
        """(review threads with a summary, ``<login> <state>`` words for every
        person's review, True when the list was cut)."""
        rows, cut = self._pages(f"/repos/{self.args.repo}/pulls/{number}/reviews",
                                MAX_ITEM_PAGES)
        threads, verdicts = [], []
        for r in rows:
            _need(_int(r.get("id")), "a review has no id")
            if is_bot(r.get("user")):
                continue
            # A fixed word, never GitHub's own string (security review nit 4).
            # A state that is not a string (a GitHub shape change) is a plain
            # comment too, never a TypeError (re-review nit 4).
            raw = r.get("state")
            state = REVIEW_STATE.get(raw, "comment") if isinstance(raw, str) else "comment"
            who = self._who(r)
            if state in ("approved", "changes requested", "dismissed"):
                verdicts.append(f"{who} {state}")
            if not (r.get("body") or "").strip() or not r.get("submitted_at"):
                continue
            c = {"user": r.get("user"), "created_at": r.get("submitted_at"), "body": r.get("body"),
                 "author_association": r.get("author_association")}
            anchor = f"the pull request, a review ({state})"
            threads.append((_us(r["submitted_at"], "review submitted_at"),
                            f"comment:r-{r['id']}",
                            docs_core.thread_text("open", anchor, [self._block(0, c, "review")])))
        return threads, verdicts, cut

    def _inline(self, number: int) -> Tuple[List[Tuple[int, str, str]], bool]:
        """(inline review threads, True when the list was cut)."""
        rows, cut = self._pages(f"/repos/{self.args.repo}/pulls/{number}/comments",
                                MAX_ITEM_PAGES)
        by_id = {}
        for c in rows:
            _need(_int(c.get("id")), "a review comment has no id")
            by_id[c["id"]] = c
        groups: Dict[int, List[Mapping]] = {}
        for c in rows:
            root, seen = c, 0
            while _int(root.get("in_reply_to_id")) and root["in_reply_to_id"] in by_id \
                    and seen < 1000:
                root, seen = by_id[root["in_reply_to_id"]], seen + 1
            groups.setdefault(root["id"], []).append(c)
        out = []
        for rid, posts in groups.items():
            people = [c for c in posts if not is_bot(c.get("user"))]
            if is_bot(by_id[rid].get("user")) and people:
                people = posts  # a bot's finding a person answered: the whole thread
            kept = sorted((c for c in people if (c.get("body") or "").strip()),
                          key=lambda c: (_us(c.get("created_at"), "review comment created_at"),
                                         c["id"]))
            if not kept:
                continue
            head = by_id[rid]
            path = docs_core.one_line(self._r(head.get("path"))) or "a file"
            line = head.get("line") if _int(head.get("line")) else head.get("original_line")
            anchor = f"{path} line {line}" if _int(line) else path
            if not _int(head.get("line")) and head.get("position") is None:
                anchor += " (outdated)"
            blocks = [self._block(i, c, "review comment") for i, c in enumerate(kept)]
            out.append((_us(kept[0].get("created_at"), "review comment created_at"),
                        f"comment:i-{rid}", docs_core.thread_text("open", anchor, blocks)))
        return out, cut

    def _read(self, unit_id: str) -> _Item:
        """Read one pull request or issue whole and build its unit.

        @raises _NotFound, _Unanswered, _BotOnly, ShapeChanged, AuthExpired
        """
        kind, num = _UNIT.fullmatch(unit_id).groups()
        number = int(num)
        row = self._listed.get(unit_id)
        if row is None:
            row = self._get(f"/repos/{self.args.repo}/issues/{number}")
            _need(isinstance(row, dict), "an issue is not an object")
            if ("pull" if isinstance(row.get("pull_request"), dict) else "issues") != kind:
                raise _NotFound(unit_id)
        _need(isinstance(row.get("title"), str), "an item has no title")
        _need(isinstance(row.get("updated_at"), str), "an item has no updated_at")
        rev = _us(row["updated_at"], "updated_at")
        author = self._who(row)
        state = row.get("state") if row.get("state") in ("open", "closed") else "open"
        labels = [self._r(docs_core.one_line(lb.get("name")))
                  for lb in (row.get("labels") or []) if isinstance(lb, dict)
                  and isinstance(lb.get("name"), str)]
        threads, conversation_cut = self._conversation(number)
        cut_lists = ["conversation comments"] if conversation_cut else []
        linked: List[str] = []
        words = []
        if kind == "pull":
            pr = self._get(f"/repos/{self.args.repo}/pulls/{number}")
            _need(isinstance(pr, dict), "a pull request is not an object")
            merged = pr.get("merged") is True or bool(pr.get("merged_at"))
            if merged:
                state = "merged"
                sha = pr.get("merge_commit_sha")
                if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha):
                    linked.append(code_fetcher.GITHUB_COMMIT_URL.format(repo=self.args.repo,
                                                                        sha=sha))
            # The issues it closes come after its merge commit (cross-source
            # links; the raw body: only issue numbers are kept).
            linked += [u for u in closing_issue_links(row.get("body"), self.args.repo)
                       if u not in linked]
            if pr.get("draft") is True:
                words.append("draft")
            base = (pr.get("base") or {}).get("ref") if isinstance(pr.get("base"), dict) else None
            if isinstance(base, str) and base:
                words.append(f"into {self._r(docs_core.one_line(base))}")
            review_threads, verdicts, reviews_cut = self._reviews(number)
            inline_threads, inline_cut = self._inline(number)
            threads += review_threads + inline_threads
            cut_lists += (["reviews"] if reviews_cut else []) \
                + (["inline review comments"] if inline_cut else [])
            if verdicts:
                words.append("reviews: " + ", ".join(verdicts))
        if is_bot(row.get("user")) and not threads \
                and not any(w.startswith("reviews: ") for w in words):
            raise _BotOnly(unit_id)  # a bot's item no person wrote in
        threads.sort(key=lambda t: (t[0], t[1]))
        noun_word = "Pull request" if kind == "pull" else "Issue"
        head = f"{noun_word} #{number} by {author}, {state}"
        if words:
            head += ", " + "; ".join(words)
        if labels:
            head += f". Labels: {', '.join(labels)}"
        description = docs_core.escape_markers(self._r(row.get("body")))
        if description and not description.endswith("\n"):
            description += "\n"
        notes = [STANDING_NOTE] + [NOT_ALL_READ.format(n=MAX_ITEM_PAGES * PER_PAGE, what=what)
                                   for what in cut_lists]
        body = f"{head}.\n" + "\n".join(notes) + f"\n\n# Description\n\n{description}"
        title = self._r(docs_core.one_line(row["title"])) or f"#{number}"
        url = f"{CANONICAL_BASE}{self.args.repo}/{unit_id}"
        text = docs_core.document_text(
            family_label="GitHub", noun="review" if kind == "pull" else "document",
            title=title, where=f"repository {self.args.repo}", url=url, editor=author,
            edited=wk.format_us(rev, WATERMARK_KIND),
            body=docs_core.with_comments(body, [t for _, _, t in threads]))
        unit = Unit(ref=UnitRef(adapter=FAMILY, root_id=self.args.root, unit_id=unit_id, rev=rev),
                    canonical_url=url,
                    title=f"{self.args.repo}: {'PR' if kind == 'pull' else 'issue'} #{number} "
                          f"{title}",
                    body=text, complete=True, linked_urls=linked[:MAX_LINKED] or None)
        item = _Item(unit=unit, parts=docs_core.parts(
            docs_core.split_sections(body)
            + [docs_core.Section(pid, t) for _, pid, t in threads]))
        self._items[unit_id] = item
        return item

    # units ------------------------------------------------------------------

    def _cached(self, ref: UnitRef) -> _Item:
        if ref.adapter != FAMILY or ref.root_id != self.args.root \
                or not isinstance(ref.unit_id, str) or not _UNIT.fullmatch(ref.unit_id):
            raise UnitGone(ref.key, "not a pull request or issue of this source")
        got = self._items.get(ref.unit_id)
        if got is not None:
            return got
        try:
            return self._read(ref.unit_id)
        except _Unanswered:
            raise UnitGone(ref.key, NOT_ANSWERED) from None
        except _NotFound:
            raise UnitGone(ref.key, NOT_READABLE) from None
        except _BotOnly:
            raise UnitGone(ref.key, BOT_ONLY) from None

    def fetch_unit(self, ref: UnitRef) -> Unit:
        """The pull request or issue as one complete unit.

        @raises UnitGone, ShapeChanged, AuthExpired, GithubAccessRefused, GhError
        """
        return self._cached(ref).unit

    def parts(self, ref: UnitRef) -> List[Tuple[str, str]]:
        return list(self._cached(ref).parts)

    def parts_line(self, ref: UnitRef) -> str:
        return docs_core.parts_digest(self._cached(ref).parts)

    def delta(self, ref: UnitRef, prior_parts: Sequence[Tuple[str, str]]) -> List[str]:
        return docs_core.delta(self._cached(ref).parts, prior_parts)

    def stale(self, ref: UnitRef, prior: Optional[PriorPass]) -> bool:
        if self._newer(ref, prior):
            return True
        return prior.parts is not None and self.parts_line(ref) != prior.parts

    @staticmethod
    def canonical_url(ref: UnitRef) -> str:
        return f"{CANONICAL_BASE}{code_fetcher.github_repo(ref.root_id)}/{ref.unit_id}"

    @staticmethod
    def cursor(ref: UnitRef) -> int:
        return int(ref.rev)

    @staticmethod
    def is_lookback(ref: UnitRef, window: Window) -> bool:
        return False

    def newest_change(self) -> Optional[str]:
        return None if self._newest is None else wk.format_us(self._newest, WATERMARK_KIND)

    @staticmethod
    def next_watermark(covered_prefix: Sequence[UnitRef]) -> Optional[str]:
        if not covered_prefix:
            return None
        return wk.format_us(GithubFetcher.cursor(covered_prefix[-1]), WATERMARK_KIND)
