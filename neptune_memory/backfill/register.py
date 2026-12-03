# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 ``register``: write a contract-2 source registration (design R11, R12).

``register --scope S --adapter code --root github.com/<owner>/<repo> [--branch B]
[--remote URL] [--lookback-days N] [--max-units N] [--commit-range BASE..TIP]
[--update --answer-file F]``

``register --scope S --adapter github --root github.com/<owner>/<repo>
[--update --answer-file F]``

For both, ``--root`` may also be the ``https://github.com/...`` address. A
code source's ``--branch`` defaults to the repository's own default branch,
read with one ``ls-remote``, and the repository's branch is checked with gh's
login first. ``--lookback-days`` (1..3650) and ``--max-units`` (1..100000)
bound the source's first read (no watermark yet); they are part of the stored
command.

The only writer of registrations (R11):

* **Session.** Refused without the harness-written session file; nothing is
  written.
* **Order** (R12): the owner has confirmed the reader for this family
  (``[answer reader_<family>]`` = yes) before anything is registered; a missing
  or "no" answer exits 3 and names the person's step.
* **Nested project**: a scope inside, or above, another backfill project (a
  pin, or a project scope with a registration of its own,
  ``registry.nested_project``) exits 3 with a line naming that project, before
  the reader answer and any write. The project's own pin never counts, so a
  re-run is unchanged.
* **Legacy pin**: exit 2, "this project needs to be moved to the new backfill
  first" (R42); a registration written the old way is also exit 2, because
  moving it is ``migrate-project``'s job, not a silent rewrite here.
* **Command.** The stored ``memory:fetch_command`` is the committed fetcher's
  canonical argv (``fetchers.code.canonical_fetch_command``); its sha256 is
  computed here, never taken from a caller; the description ends in
  ``nm-reg v2 | contract=2 | disabled=none``. Values the fetcher grammar
  refuses never reach the graph.
* **Create** is one ``CreateEntity`` with a deterministic id per (project,
  source key), so a replay or a race lands on the same node (the explicit-id
  MERGE guard); the result is read back through the strict reader.
* **Update** (``--update``): a different command for an existing source is
  written by sanctioned shape 2, compare-and-set on the sha that was read (a
  run that changed it first wins and this call writes nothing), then one
  DecisionRecord quoting the owner's words (R11).
* **A run still reading the source**: a changed command reaches only a run
  that lists the source after it, and ``step`` resumes the newest unfinished
  run, whose list is already made. So ``--update`` is refused, before any
  write, while that run still has a step of this source that is not done; the
  line names the run and ``revoke-run``. ``--revoke-run <run key>`` (naming
  that same run) stops it first, with the owner's words as the reason, then
  updates.

Families: ``code`` (a repository's commits) and ``github`` (its pull requests
and issues).

@module neptune_memory.backfill.register
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from typing import Optional

from neptune_memory.backfill import answers, cli, nm_lines, notify
from neptune_memory.backfill import pin as pins
from neptune_memory.backfill import registry

#: Owner lines (each passes owner_text_ok; asserted by test_bf2_registry).
REGISTERED = "The source is set up for the backfill."
UNCHANGED = "This source is already set up this way; nothing changed."
UPDATED = "The source's setup is changed."
NEEDS_READER = ("The owner has not confirmed how this source may be read yet. Ask the owner "
                "in the project chat, then run this again.")
DIFFERENT = ("This source is already set up a different way. To change it, run this again "
             "as an update with the owner's answer.")
CHANGED_MEANWHILE = ("This source's setup was changed by another run while this one was "
                     "working, so nothing was changed. Run this again.")
DAMAGED = ("This source's setup is damaged, so it was not changed. Ask the person who looks "
           "after NeptuneMemory on this computer to repair it.")
NOT_YET = "This kind of source cannot be set up in this version of NeptuneMemory yet."
BAD_SOURCE = "That source name, branch or address is not accepted. Check it, then retry."
#: A refused code source: names what a code source takes (the old line did not say days were not accepted for code).
BAD_CODE = ("That code source is not accepted. A code source takes a GitHub "
            "repository written github.com/owner/name, a branch, its address on GitHub, "
            "and to limit its first read either a number of "
            "days from 1 to 3650 or a number of changes from 1 to 100000, or instead a fixed "
            "range of two commit ids (at least 7 characters each) written first..last. Check "
            "them, then retry.")
#: The line after BAD_CODE when the root itself was refused. It
#: names the value given and what to pass instead (an agent
#: gave the repository's local folder, read BAD_CODE, and never ran register
#: again). ``{given}`` is the value as given, masked and cut; ``{example}`` is
#: a root register accepts, taken from the value.
CODE_ROOT_FOLDER = ('"{given}" is a folder on this computer, not a GitHub repository. Run '
                    'register again with the repository written github.com/owner/name{example}.')
CODE_ROOT_ADDRESS = ('"{given}" is an address, not github.com/owner/name. Run '
                     'register again with {what}{example}.')
CODE_ROOT_OTHER = ('"{given}" is not a GitHub repository written '
                   'github.com/owner/name. Run register again with one.')
#: A domain name part (a host-laid-out folder).
_DOMAIN = re.compile(r"(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}")
#: Code hosts a host-laid-out folder may name.
_CODE_HOSTS = frozenset({"github.com", "gitlab.com", "bitbucket.org"})
#: GitHub pages whose first path part is not an owner.
_GITHUB_PAGES = frozenset({"orgs", "settings", "topics", "users", "features", "marketplace",
                           "sponsors", "apps", "login", "search", "explore", "notifications",
                           "issues", "pulls", "trending", "collections", "enterprises"})
#: How much of the given value the line shows.
_GIVEN_MAX = 120
#: --update while a run still reads the source (passes owner_text_ok).
RUN_STILL_READING = ("The run {run} is still reading this source, so a change would not "
                     "reach it. Stop that run first with revoke-run --run {run}, or run this "
                     "again with --revoke-run {run}.")
NOT_SAVED = "The source could not be saved. Try again; if it keeps failing, ask the person who set this up."

FAMILIES = ("code", "github")
#: The watermark kind each family's registration carries (R2). A pull
#: request's or issue's revision is its update time (``iso-utc-us``).
KIND = {"code": "git-sha", "github": "iso-utc-us"}
#: The github family's refusal line (pull requests and issues of one repository).
BAD_GITHUB = ("That GitHub source is not accepted. A GitHub pull request and issue source "
              "takes a repository as github.com/<owner>/<repo>, and nothing else. Check it, "
              "then retry.")
ROOT_SIGNIN = ("The sign-in for that connection was refused, so the source was not set up. "
               "Sign in again, then retry.")
ROOT_NOT_CHECKED = ("The source could not be checked with that connection right now, so it "
                    "was not set up. Try again; if it keeps failing, ask the person who set "
                    "this up.")
#: A short commit id of --commit-range matches several commits, or none.
RANGE_AMBIGUOUS = ("One of the two commit ids is too short to name one commit: it matches more "
                   "than one. Give more of its characters, then retry.")
RANGE_UNKNOWN = ("One of the two commit ids names no commit of that repository on GitHub, "
                 "so the source was not set up. Check the ids, then retry.")
#: A GitHub source is checked at register with gh's login (one
#: ls-remote of the branch); each line passes owner_text_ok.
GITHUB_NOT_FOUND = ("GitHub shows no repository with that name to this computer's GitHub "
                    "sign-in, so the source was not set up. Check the name, or sign in with "
                    "gh auth login as an account that can read it, then retry.")
GITHUB_NO_BRANCH = ("That GitHub repository has no branch with that name, so the source was not "
                    "set up. Name one of its branches with --branch, or leave --branch out to "
                    "use its default branch, then retry.")
#: The repository's HEAD names no branch (an empty repository) or
#: one register cannot use; only --branch gets past it.
GITHUB_NO_DEFAULT = ("That GitHub repository names no default branch this computer can use, so the "
                     "source was not set up. Name its branch with --branch, then retry.")
GITHUB_SIGNIN = ("This computer's GitHub sign-in is missing or was refused, so the source was "
                 "not set up. Sign in with gh auth login, then retry.")
#: A 403 that is not a rate limit: signing in again
#: does not fix it, so the line never says gh auth login.
GITHUB_NO_ACCESS = ("GitHub refused this computer's GitHub sign-in for that repository, so the "
                    "source was not set up. The organization may require its single sign-on "
                    "for the sign-in, or the account has no access to the repository: "
                    "authorize the GitHub CLI for the organization's single sign-on on "
                    "github.com, or ask an owner of the repository for access, then retry.")
#: A private-content option is refused for every family.
PRIVATE_NOT_YET = ("This kind of source has no private option, so it was not set up. Run "
                   "this again without --private.")


def registration_id(scope_iri: str, source_key: str) -> str:
    """The deterministic id of a project's registration of one source."""
    h = hashlib.md5(f"backfill-v2-registration\x1f{scope_iri}\x1f{source_key}".encode())
    return f"entity/X-{h.hexdigest()[:12]}"


class Deps:
    """Every graph touch of ``register``; tests override the methods."""

    def session(self):
        return answers.session_id()

    def pin_state(self, scope_iri):
        return pins.state(scope_iri)

    def nested_project(self, scope_iri):
        return registry.nested_project(scope_iri)

    def answer(self, scope_iri, qid):
        return answers.current(scope_iri, qid)

    def read_registry(self, scope_iri):
        return registry.read(scope_iri)

    def create(self, doc: dict) -> dict:
        from neptune_memory import server
        return json.loads(server.CreateEntity(json.dumps(doc)))

    def update_fields(self, **kw):
        return registry.update_fields(**kw)

    def has_decision(self, scope_iri, question, answer) -> bool:
        from neptune_memory.vocab import (DCTERMS_IS_PART_OF, MEMORY_ANSWER, MEMORY_DECISION,
                                          MEMORY_QUESTION)
        rows = answers.ServerTools.read(
            f"MATCH (d:`{MEMORY_DECISION}`)-[:`{DCTERMS_IS_PART_OF}`]->(s {{id: $sid}}) "
            f"WHERE d.`{MEMORY_QUESTION}` = $q AND d.`{MEMORY_ANSWER}` = $a "
            f"RETURN d.id AS id LIMIT 1", {"sid": scope_iri, "q": question, "a": answer})
        return bool(rows)

    def decision_record(self, **kw):
        return answers.ServerTools.decision_record(**kw)

    def scope_add_member(self, scope, entity):
        return answers.ServerTools.scope_add_member(scope, entity)

    def notify(self, scope_iri, kind, **kw):
        return notify.notify_local(scope_iri, kind, **kw)

    def unfinished_run(self, scope_iri, source_key) -> Optional[str]:
        """The key of the run ``step`` would resume when it still has a step
        of ``source_key`` that is not done or superseded; else None."""
        from neptune_memory.backfill import runs, settle
        newest = sorted((r for r in runs.list_runs(scope_iri,
                                                   reported=settle.reported_key(scope_iri))
                         if r.tasks > 0 and not r.key.startswith("repair-")),
                        key=lambda r: r.created, reverse=True)
        if not newest or runs.settled(newest[0]) or not newest[0].id:
            return None
        from neptune_memory.vocab import STATUS_DONE, STATUS_SUPERSEDED
        closed = {STATUS_DONE, STATUS_SUPERSEDED}
        mine = [t for t in _run_tasks(newest[0].id)
                if (t.get("title") or "").endswith(f": {source_key}")]
        return newest[0].key if any((t.get("status") or "") not in closed for t in mine) \
            else None

    def revoke(self, scope_iri, run_key, reason):
        """Stop ``run_key`` (``revoke.revoke``); returns (exit code, owner line)."""
        from neptune_memory.backfill import revoke
        return revoke.revoke(scope_iri, run_key, reason)

    def check_root(self, adapter: str, key: str, root: str, cmd: str):
        """``None`` when the repository a source names can be read with this
        computer's GitHub sign-in; else ``(exit code, owner line)``. One
        read-only call per root; nothing is written."""
        return check_root(adapter, key, root, cmd, mcp_config=self.mcp_config())

    def default_branch(self, root: str, remote=None):
        """``(branch, None)``: the default branch of GitHub repository ``root``,
        read through ``remote`` (the source's own ``--remote``, else https);
        else ``(None, (exit code, owner line))`` (:func:`default_branch`).
        One read-only ``ls-remote``; nothing is written."""
        return default_branch(root, remote)

    def login(self) -> Optional[str]:
        """This computer's login: the person registering, who reads with their
        own sign-in."""
        import getpass
        try:
            return getpass.getuser() or None
        except Exception:  # noqa: BLE001 — no login name on this host
            return None

    def mcp_config(self):
        """The host MCP settings file (``NM_MCP_CONFIG``, else kiro-cli's default)."""
        import os
        return os.environ.get("NM_MCP_CONFIG") or None

    def resolve_commit_range(self, root: str, branch: str, remote, value: str) -> str:
        """``value`` with short commit ids written out in full (``fetchers.code.resolve_commit_range``)."""
        from neptune_memory.backfill.fetchers.code import resolve_commit_range
        return resolve_commit_range(value, root, branch, remote)


def _take_default_branch(a, d) -> Optional[tuple]:
    """Set ``a.branch`` to the GitHub repository's default branch;
    ``None`` on success, else ``(exit code, owner line)``. Malformed input is
    refused as ``BAD_CODE`` first, with no lookup. Nothing is written.

    The pre-check leaves out ``--commit-range``: its short ids are written
    out in full only after this, and the full command is checked
    again then."""
    try:
        _command(argparse.Namespace(**{**vars(a), "commit_range": None}))
    except Exception:  # noqa: BLE001 — ArgvRejected and its kin: the input's own refusal
        return cli.ERROR, BAD_CODE
    branch, bad = d.default_branch(a.root, a.remote)
    if bad is not None:
        return bad
    a.branch, a.default_branch = branch, False
    return None


def _stored_branch(found) -> Optional[str]:
    """The branch of a registered code source's stored command, or None when
    it cannot be read (a re-run with no --branch keeps it)."""
    from neptune_memory.backfill.fetchers import code as fc
    try:
        return fc.parse_fetch_command(found.get("fetch_command") or "").branch
    except Exception:  # noqa: BLE001 — unreadable: the caller looks the branch up
        return None


def _resolve_range(a, d) -> Optional[tuple]:
    """Write ``a.commit_range``'s short ids out in full; ``None``
    on success, else ``(exit code, owner line)``. Nothing is written."""
    from neptune_memory.backfill.fetchers import code as fc
    from neptune_memory.backfill.units import AuthExpired
    try:
        a.commit_range = d.resolve_commit_range(a.root, a.branch, a.remote, a.commit_range)
    except fc.CommitAmbiguous as exc:
        print(f"[bf2-register] code:{a.root}: {exc.detail}", file=sys.stderr)
        return cli.ERROR, RANGE_AMBIGUOUS
    except fc.CommitUnknown as exc:
        print(f"[bf2-register] code:{a.root}: {exc.detail}", file=sys.stderr)
        return cli.ERROR, RANGE_UNKNOWN
    except fc.ArgvRejected:
        return cli.ERROR, BAD_CODE
    except fc.GitHubNotFound:
        return cli.ERROR, GITHUB_NOT_FOUND
    except AuthExpired:
        return cli.PAUSED_SIGNIN, GITHUB_SIGNIN if fc.github_repo(a.root) else ROOT_SIGNIN
    except fc.GitMissing as exc:
        return cli.ERROR, exc.owner_line
    except fc.GitError as exc:
        print(f"[bf2-register] code:{a.root}: the commit ids could not be looked up: {exc}",
              file=sys.stderr)
        return cli.ERROR, ROOT_NOT_CHECKED
    return None


def check_root(adapter: str, key: str, root: str, cmd: str, *, mcp_config=None,
               connect=None):
    """See :meth:`Deps.check_root`. ``connect`` is the GitHub fetcher's test seam.

    A code source's branch is checked with one ``ls-remote``
    (:func:`_check_github`), a pull request and issue source's repository with
    one read (:func:`_check_github_items`). ``mcp_config`` is unused: no
    family reads through an MCP connection."""
    if adapter == "code":
        return _check_github(key, root, cmd)
    if adapter == "github":
        return _check_github_items(key, root, cmd, runner=connect)
    return None


def _check_github(key: str, root: str, cmd: str, *, runner=None):
    """None when the GitHub repository's branch can be read with gh's login;
    else ``(exit code, owner line)``. One ``ls-remote``, nothing written."""
    from neptune_memory.backfill.fetchers import code as fc
    from neptune_memory.backfill.units import AuthExpired
    try:
        f = fc.CodeFetcher.from_registration(
            {"source_key": key, "root_id": root, "fetch_command": cmd}, runner=runner)
        if f.branch_exists():
            return None
        print(f"[bf2-register] {key}: no branch {f.args.branch} on GitHub", file=sys.stderr)
        return cli.ERROR, GITHUB_NO_BRANCH
    except fc.GitHubNotFound:
        print(f"[bf2-register] {key}: GitHub shows no such repository to gh's login",
              file=sys.stderr)
        return cli.ERROR, GITHUB_NOT_FOUND
    except AuthExpired:
        return cli.PAUSED_SIGNIN, GITHUB_SIGNIN
    except fc.GitMissing as exc:
        return cli.ERROR, exc.owner_line
    except (fc.ArgvRejected, fc.GitError) as exc:
        print(f"[bf2-register] {key}: root not checked: {type(exc).__name__}: "
              f"{str(exc)[:200]}", file=sys.stderr)
        return cli.ERROR, ROOT_NOT_CHECKED


def default_branch(root: str, remote=None, *, runner=None):
    """``(branch, None)`` with the branch GitHub repository ``root``'s HEAD
    names, read through ``remote`` (None: https with gh's login), else
    ``(None, (exit code, owner line))`` with the GitHub check's own lines.
    One ``ls-remote``, nothing written."""
    from neptune_memory.backfill.fetchers import code as fc
    from neptune_memory.backfill.units import AuthExpired
    key = f"code:{root}"
    try:
        # The command's branch is a placeholder: only its remote is read.
        cmd = fc.canonical_fetch_command(root, "main", remote)
        f = fc.CodeFetcher.from_registration(
            {"source_key": key, "root_id": root, "fetch_command": cmd}, runner=runner)
        return f.default_branch(), None
    except fc.GitHubNotFound:
        print(f"[bf2-register] {key}: GitHub shows no such repository to gh's login",
              file=sys.stderr)
        return None, (cli.ERROR, GITHUB_NOT_FOUND)
    except AuthExpired:
        return None, (cli.PAUSED_SIGNIN, GITHUB_SIGNIN)
    except fc.GitMissing as exc:
        return None, (cli.ERROR, exc.owner_line)
    except fc.NoDefaultBranch as exc:
        print(f"[bf2-register] {key}: no usable default branch: {str(exc)[:200]}",
              file=sys.stderr)
        return None, (cli.ERROR, GITHUB_NO_DEFAULT)
    except (fc.ArgvRejected, fc.GitError) as exc:
        print(f"[bf2-register] {key}: default branch not read: {type(exc).__name__}: "
              f"{str(exc)[:200]}", file=sys.stderr)
        return None, (cli.ERROR, ROOT_NOT_CHECKED)


def _check_github_items(key: str, root: str, cmd: str, *, runner=None):
    """None when the repository's issues list can be read with gh's login;
    else ``(exit code, owner line)``. One read-only call, nothing written."""
    from neptune_memory.backfill.fetchers import github as fg
    from neptune_memory.backfill.units import AuthExpired
    try:
        f = fg.GithubFetcher.from_registration(
            {"source_key": key, "root_id": root, "fetch_command": cmd}, runner=runner)
        f.check_repository()
        return None
    except fg.GitHubNotFound:
        print(f"[bf2-register] {key}: GitHub shows no such repository to gh's login",
              file=sys.stderr)
        return cli.ERROR, GITHUB_NOT_FOUND
    except AuthExpired:
        return cli.PAUSED_SIGNIN, GITHUB_SIGNIN
    except fg.GithubAccessRefused as exc:
        print(f"[bf2-register] {key}: GitHub refused access ({exc.detail})", file=sys.stderr)
        return cli.ERROR, GITHUB_NO_ACCESS
    except fg.GhMissing as exc:
        return cli.ERROR, exc.owner_line
    except Exception as exc:  # noqa: BLE001 — a rate limit, a timeout: not a verdict on the root
        from neptune_memory.backfill.fetch_proc import redact_detail
        print(f"[bf2-register] {key}: root not checked: {type(exc).__name__}: "
              f"{redact_detail(str(exc)[:4096])[:200]}", file=sys.stderr)
        return cli.ERROR, ROOT_NOT_CHECKED


def _run_tasks(run_scope: str) -> list:
    """A run's ``backfill-v2`` tasks (one bounded read, ``settle.RUN_TASKS``)."""
    from neptune_memory.backfill import settle
    from neptune_memory.backfill.write_shapes import graph_read
    return graph_read(settle.RUN_TASKS, {"run": run_scope}) or []


def code_command(root: str, branch: str, remote: Optional[str], *,
                 lookback_days: Optional[int] = None, max_units: Optional[int] = None,
                 commit_range: Optional[str] = None) -> str:
    """The committed code fetcher's canonical command (one definition).

    ``lookback_days`` and ``max_units`` bound the source's first read.
    """
    from neptune_memory.backfill.fetchers.code import canonical_fetch_command
    return canonical_fetch_command(root, branch, remote, lookback_days=lookback_days,
                                   max_units=max_units, commit_range=commit_range)


def description(source_key: str, branch: str) -> str:
    fam, _, root = source_key.partition(":")
    where = {"code": f"branch {branch}",
             "github": "pull requests and issues"}.get(fam, fam)
    sentence = f"Backfill v2 source {source_key} ({where})."
    return sentence + "\n" + nm_lines.render("nm-reg", {"contract": "2", "disabled": "none"})


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise cli._Usage(message)


def _args(extra):
    p = _Parser(prog=f"{cli.PROG} register", add_help=False)
    add_options(p)
    a = p.parse_args(extra)
    github = False
    if a.adapter == "github":
        # The pasted https://github.com/<owner>/<repo> form is accepted, as
        # for a GitHub code source; a malformed one is refused later.
        from neptune_memory.backfill.fetchers import code as fc
        a.root = fc.root_from_input(a.root)
    if a.adapter == "code":
        # https://github.com/<owner>/<repo> is stored as its root
        # id github.com/<owner>/<repo>; a malformed one is refused later.
        from neptune_memory.backfill.fetchers import code as fc
        a.root_typed = a.root  # what a refusal quotes
        a.root = fc.root_from_input(a.root)
        github = fc.github_repo(a.root) is not None
    # A code source with no --branch takes the repository's default branch,
    # which the handler reads once the input is known to be well formed;
    # "main" stands in until then. A github source takes no --branch.
    a.branch_given = a.branch is not None
    a.default_branch = github and a.branch is None
    if a.branch is None:
        a.branch = "main"
    return a


def add_options(p) -> None:
    """The verb's own options (its parser and ``register --help``)."""
    p.add_argument("--adapter", required=True)
    p.add_argument("--root", required=True)
    # None: the repository's default branch.
    p.add_argument("--branch")
    p.add_argument("--remote")
    p.add_argument("--update", action="store_true")
    p.add_argument("--answer-file")
    p.add_argument("--reader")
    p.add_argument("--lookback-days", type=int)
    p.add_argument("--max-units", type=int)
    p.add_argument("--private")
    p.add_argument("--revoke-run")
    # Code only: pins the source to <base>..<tip>.
    p.add_argument("--commit-range")


def _given(value: str) -> str:
    """``value`` as a code-root line shows it: ids masked, control characters
    (a line break, an escape) shown as ``?`` so the value cannot split or
    forge a line, cut to _GIVEN_MAX."""
    import unicodedata
    from neptune_memory.backfill.owner_text import mask
    shown = "".join("?" if unicodedata.category(c) == "Cc" else c for c in mask(value))
    if len(shown) > _GIVEN_MAX:
        half = (_GIVEN_MAX - 3) // 2
        shown = shown[:half] + "..." + shown[-half:]
    return shown


def _strip_git(part: str) -> str:
    return part[:-len(".git")] if part.lower().endswith(".git") else part


def code_root_hint(root, typed=None) -> Optional[str]:
    """:func:`_code_root_line`, plain: when the value given is not fit to show
    an owner even masked (a word or number the plain-language check refuses),
    the line says "That value" instead of quoting it. ``root`` is the root as
    register reads it (a pasted GitHub address already rewritten), ``typed``
    the value as given, which the line quotes and reads (default ``root``)."""
    from neptune_memory.backfill.owner_text import owner_text_ok
    typed = root if typed is None else typed
    line = _code_root_line(root, typed)
    if line is None or (owner_text_ok(line) and not _signs_in(typed)):
        return line
    return "That value" + line[len(f'"{_given(typed)}"'):]


def _signs_in(value) -> bool:
    """True when ``value`` carries sign-in details before its host (a token
    or password in ``https://user:token@host/...``): it is never quoted.
    git's own ssh user (``git@``, ``ssh://git@``) is not one."""
    if not isinstance(value, str):
        return False
    # The part before the first "/" after any scheme: a user (and maybe a
    # token) sits there before an "@", with or without a scheme (pass 5).
    rest = value.split("://", 1)[1] if "://" in value else value
    head = re.split(r"[/?#\\]", rest, maxsplit=1)[0]
    if "@" in head and head.rsplit("@", 1)[0].lower() != "git":
        return True
    # A token or password passed in the address's query (pass 6).
    return bool(re.search(r"[?#&][^=&#]*(?:token|password|passwd|secret|key)[^=&#]*=",
                          value, re.IGNORECASE))


def _code_root_line(root, typed) -> Optional[str]:
    """The line after BAD_CODE when ``root`` is not a code root;
    None when the root is accepted (another value was refused).

    A folder laid out by host (``.../github.com/<owner>/<name>``) and an
    address on GitHub suggest ``github.com/<owner>/<name>``. The suggestion is
    given only when register accepts it and it is plain text; another folder,
    host or value gets no guess. Nothing here reads the disk or runs git."""
    import re
    from urllib.parse import urlsplit
    from neptune_memory.backfill.fetchers import code as fc
    from neptune_memory.backfill.owner_text import mask, owner_text_ok
    if not isinstance(root, str) or not isinstance(typed, str):
        return None
    try:
        fc.validate_root(root)
        return None
    except fc.ArgvRejected:
        pass
    given, root = _given(typed), typed

    def example(cand: str, form: str = " (for example --root {cand})") -> str:
        # Only a root register accepts that reads plainly unmasked (an id
        # would be masked in the quote but not here).
        try:
            ok = (cand != root and fc.validate_root(cand) == cand and owner_text_ok(cand)
                  and mask(cand) == cand)
        except fc.ArgvRejected:
            ok = False
        # In parentheses, so no sentence mark touches the value to copy.
        return form.format(cand=cand) if ok else ""

    scheme = re.match(r"[A-Za-z][A-Za-z0-9+.-]*://", root)
    # git's short ssh form: [user@]host:path. Without a user the host must be
    # a domain name, so a Windows drive (C:\x) stays a folder.
    scp = (re.match(r"[\w.-]+@([\w.-]+):(?!//)(.*)", root)
           or re.match(r"((?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}):(?!//)(.*)", root))
    first_raw = re.split(r"[/\\]", root, maxsplit=1)[0]
    # A user before the host (git@github.com/o/r) does not make it a folder (pass 6).
    first = first_raw.rsplit("@", 1)[-1]
    # A domain name; a clone folder (bf2e2e.git/) is not one.
    hostlike = (re.fullmatch(r"(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}", first) and "/" in root
                and not first.lower().endswith(".git"))
    if root.lower().startswith("file:") or not (scheme or scp or hostlike):
        if root.lower().startswith("file:"):
            try:
                path = urlsplit(root).path
            except ValueError:
                return CODE_ROOT_FOLDER.format(given=given, example="")
        elif root.startswith(("/", "~", ".")) or "/" in root or "\\" in root:
            path = root
        else:
            return CODE_ROOT_OTHER.format(given=given)
        parts = [p for p in re.split(r"[/\\]", path) if p]
        # A folder laid out by host (GOPATH, ghq: .../github.com/<owner>/<name>)
        # names its repository; any other domain part names a host whose
        # package is not known, so no guess.
        # A part is a host only when it is a known code host; a dotted user
        # or repository name (john.doe, hello.world) is not one (pass 5).
        hosts = [n for n, p in enumerate(parts) if p.lower() in _CODE_HOSTS]
        if hosts:
            n = hosts[-1]
            if parts[n].lower() == fc.GITHUB_HOST and len(parts) == n + 3:
                cand = f"github.com/{parts[n + 1]}/{_strip_git(parts[n + 2])}"
                if fc.github_repo(cand):
                    return CODE_ROOT_FOLDER.format(given=given, example=example(cand))
        return CODE_ROOT_FOLDER.format(given=given, example="")
    try:
        if scp:
            host, path = scp.group(1).lower(), scp.group(2)
        elif scheme:
            parts = urlsplit(root)
            host, path = (parts.hostname or "").lower(), parts.path
        else:
            host, path = first.lower(), root[len(first_raw):]
    except ValueError:
        return CODE_ROOT_OTHER.format(given=given)
    segs = [s for s in re.split(r"[/\\]", path) if s]
    if host == fc.GITHUB_HOST and len(segs) >= 2 and segs[0].lower() not in _GITHUB_PAGES:
        cand = f"github.com/{segs[0]}/{_strip_git(segs[1])}"
        return CODE_ROOT_ADDRESS.format(given=given, what="github.com/owner/name",
                                        example=example(cand) if fc.github_repo(cand) else "")
    return CODE_ROOT_OTHER.format(given=given)


def _say_bad_code(out, a) -> None:
    """BAD_CODE, then the line naming a refused root."""
    cli._say(out, BAD_CODE)
    try:
        hint = code_root_hint(a.root, getattr(a, "root_typed", None))
    except Exception:  # noqa: BLE001 — the hint is help only; BAD_CODE and its exit code stand
        hint = None
    if hint is not None:
        cli._say(out, hint)


def _command(a, *, mcp_config=None) -> str:
    """The family's canonical command; raises for a value its grammar refuses."""
    if getattr(a, "commit_range", None) is not None and a.adapter != "code":
        raise ValueError("a commit range on a source that is not a code source")
    if a.reader or a.private is not None:
        raise ValueError("connection or private options on a GitHub repository source")
    if a.adapter == "github":
        if a.remote or getattr(a, "branch_given", False) or a.max_units is not None \
                or a.lookback_days is not None:
            raise ValueError("code options on a GitHub pull request and issue source")
        from neptune_memory.backfill.fetchers.github import canonical_fetch_command
        return canonical_fetch_command(a.root)
    return code_command(a.root, a.branch, a.remote, lookback_days=a.lookback_days,
                        max_units=a.max_units, commit_range=getattr(a, "commit_range", None))


def _find(reg, key):
    for s in reg.sources:
        if s["source_key"] == key:
            return s, None
    for m in reg.malformed:
        if m.get("source_key") == key:
            return None, m
    return None, None


def _statement(path) -> Optional[str]:
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError, TypeError):
        return None
    words = doc.get("human_statement") if isinstance(doc, dict) else None
    return words if isinstance(words, str) and len(words.strip()) >= 10 else None


def _question(key: str) -> str:
    return f"How is the source {key} read?"


def _answer(cmd: str) -> str:
    return f"With the committed reader: {cmd}"


def _record_update(ctx, a, d, key, cmd, words=None) -> int:
    """The DecisionRecord of a command change, quoting the owner (R11)."""
    out = ctx.out
    words = words or (_statement(a.answer_file) if a.answer_file else None)
    if words is None:
        cli._say(out, answers.BAD_INPUT)
        return cli.ERROR
    reply = d.decision_record(question=_question(key), answer=_answer(cmd),
                              human_statement=words, scope_id=ctx.scope_iri)
    if not isinstance(reply, dict) or not reply.get("id"):
        cli._say(out, NOT_SAVED)
        return cli.ERROR
    answers._scope_scaffold(ctx.scope_iri, (reply.get("scaffold_position"),
                                            reply.get("scaffold_argument"),
                                            reply.get("scaffold_evidence")), d)
    cli._say(out, UPDATED)
    return cli.OK


def handler(ctx: cli.Context, *, deps: Deps = None) -> int:
    out, d = ctx.out, deps or Deps()
    try:
        a = _args(ctx.extra)
    except cli._Usage:
        cli._say(out, cli.USAGE)
        return cli.ERROR
    if a.revoke_run and not a.update:
        cli._say(out, cli.USAGE)
        return cli.ERROR
    if a.adapter not in FAMILIES:
        cli._say(out, NOT_YET)
        return cli.ERROR
    if a.private not in (None, "no"):
        cli._say(out, PRIVATE_NOT_YET)
        return cli.REFUSED
    # A GitHub source with no --branch has its branch chosen after
    # the registry read below (the stored one, else the repository's default),
    # and only then are --commit-range's short ids written out from it.
    defer = a.adapter == "code" and a.default_branch
    if a.adapter == "code" and getattr(a, "commit_range", None) is not None and not defer:
        # Short commit ids are written out in full from the
        # source's own mirror; two full ids make no git call.
        bad = _resolve_range(a, d)
        if bad is not None:
            if bad[1] == BAD_CODE:
                _say_bad_code(out, a)
            else:
                cli._say(out, bad[1])
            return bad[0]
    try:
        # Deferred: the input's own checks now, with the placeholder branch
        # and no range; the command itself is built once the branch is chosen.
        cmd = _command(argparse.Namespace(**{**vars(a), "commit_range": None}) if defer else a,
                       mcp_config=d.mcp_config())
    except Exception:  # noqa: BLE001 — ArgvRejected and its kin: refused before any write
        if a.adapter == "code":
            _say_bad_code(out, a)
        else:
            cli._say(out, BAD_GITHUB if a.adapter == "github" else BAD_SOURCE)
        return cli.ERROR
    key = f"{a.adapter}:{a.root}"
    if not d.session():
        cli._say(out, answers.NO_SESSION)
        return cli.ERROR
    pin = d.pin_state(ctx.scope_iri)
    if pin.pinned and not pin.v2:
        d.notify(ctx.scope_iri, "needs-migration", project=pin.project_key or key,
                 once_per_day="legacy-pin")
        cli._say(out, pins.LEGACY_LINE)
        return cli.REFUSED
    hit = d.nested_project(ctx.scope_iri)
    if hit is not None:
        # Before the reader answer, the registry read
        # and any write; the project itself never counts (a re-run is unchanged).
        print(registry.nested_detail("register", hit), file=sys.stderr)
        cli._say(out, registry.nested_line(hit, pinned=pin.pinned))
        return cli.NEEDS_PERSON
    reader = d.answer(ctx.scope_iri, f"reader_{a.adapter}")
    if reader is None or reader.value != "yes":
        cli._say(out, NEEDS_READER)
        return cli.NEEDS_PERSON

    reg = d.read_registry(ctx.scope_iri)
    if key in reg.needs_migration:
        cli._say(out, pins.LEGACY_LINE)
        return cli.REFUSED
    found, broken = _find(reg, key)
    if broken is not None:
        cli._say(out, DAMAGED)
        return cli.NEEDS_PERSON
    if defer:
        # A registered source keeps its own branch (a re-run makes
        # no call and never moves it); a new one takes the repository's default.
        stored = _stored_branch(found) if found is not None else None
        if stored is not None:
            a.branch, a.default_branch = stored, False
            bad = None
        else:
            bad = _take_default_branch(a, d)
        if bad is None and getattr(a, "commit_range", None) is not None:
            bad = _resolve_range(a, d)
        if bad is None:
            try:
                cmd = _command(a, mcp_config=d.mcp_config())
            except Exception:  # noqa: BLE001 — the grammar refused the full command
                bad = (cli.ERROR, BAD_CODE)
        if bad is not None:
            if bad[1] == BAD_CODE:
                _say_bad_code(out, a)
            else:
                cli._say(out, bad[1])
            return bad[0]
    if found is None or (a.update and found.get("fetch_command") != cmd):
        # A wrong root fails here, not after step as a
        # retried [transient] stop. Only before a write: an unchanged source
        # makes no call.
        bad = d.check_root(a.adapter, key, a.root, cmd)
        if bad is not None:
            cli._say(out, bad[1])
            return bad[0]
    if found is not None:
        if found.get("fetch_command") == cmd:
            if a.update and not d.has_decision(ctx.scope_iri, _question(key), _answer(cmd)):
                # A previous update changed the command but its record failed:
                # write the missing provenance now.
                return _record_update(ctx, a, d, key, cmd)
            cli._say(out, UNCHANGED)
            return cli.OK
        if not a.update:
            cli._say(out, DIFFERENT)
            return cli.NEEDS_PERSON
        words = _statement(a.answer_file) if a.answer_file else None
        if words is None:
            cli._say(out, answers.BAD_INPUT)
            return cli.ERROR
        running = d.unfinished_run(ctx.scope_iri, key)
        if running:
            # The resumed run would never list the source again.
            if a.revoke_run != running:
                cli._say(out, RUN_STILL_READING.format(run=running))
                short = ctx.scope_iri.rsplit("/", 1)[-1]
                print(f"[bf2-register] {key}: run {running} is unfinished; next: {cli.PROG} "
                      f"revoke-run --scope {short} --run {running} --reason <why>",
                      file=sys.stderr)
                return cli.NEEDS_PERSON
            code, line = d.revoke(ctx.scope_iri, running, words)
            cli._say(out, line)
            if code != cli.OK:
                return code
        old = found.get("fetch_command") or ""
        try:
            d.update_fields(reg_iri=found["_iri"], expected_sha=registry.command_sha(old)
                            if old else None, fetch_command=cmd, enabled=found["enabled"],
                            description=description(key, a.branch))
        except registry.RegistrationChanged:
            cli._say(out, CHANGED_MEANWHILE)
            return cli.NEEDS_PERSON
        return _record_update(ctx, a, d, key, cmd, words)

    doc = {"@type": "memory:SourceRegistration", "@id": registration_id(ctx.scope_iri, key),
           "dcterms:title": key, "memory:source_key": key, "memory:adapter": a.adapter,
           "memory:root_id": a.root, "memory:enabled": True,
           "memory:watermark_kind": KIND[a.adapter],
           "memory:fetch": "builtin", "memory:fetch_command": cmd,
           "memory:fetch_command_sha256": registry.command_sha(cmd),
           "dcterms:description": description(key, a.branch), "dcterms:isPartOf": ctx.scope_iri}
    reply = d.create(doc)
    if isinstance(reply, dict) and reply.get("error") \
            and "already exists" not in str(reply.get("error")) + str(reply.get("message", "")):
        cli._say(out, NOT_SAVED)
        return cli.ERROR
    # Read back through the strict reader: a replayed or raced create lands on
    # the same id, and only a valid contract-2 entry with this command counts.
    found, _ = _find(d.read_registry(ctx.scope_iri), key)
    if found is None or found.get("contract") != 2 or found.get("fetch_command") != cmd:
        cli._say(out, NOT_SAVED)
        return cli.ERROR
    cli._say(out, REGISTERED)
    return cli.OK
