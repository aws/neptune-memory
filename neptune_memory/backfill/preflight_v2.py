# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 modes of the bootstrap ``preflight`` read.

The bootstrap preflight gains the v2-pin need map, the model-access check, the
migrated-pin refusal for callers without ``"caller": "backfill-v2"`` and the
v2 project checks (design R10, R12 "Project lookup contract", R42). They are
modes of the existing read (three reads, no new verb), so this
module never writes to the graph: every graph touch is one bounded read
through ``write_shapes.graph_read``.

What changes for whom:

* **tv8 pins** (every pin made before the v2 template, because the first
  v2 number comes from the template ledger, never a constant): the reply is
  mainline's, unchanged. :func:`apply` returns it as it came.
* **A v2 pin and a request without the marker** (a leftover tv8 job, or the
  shipped bootstrap/enable-sync SOPs): ``ok: false``, ``project.migrated:
  true``, ``project.bootstrapped: false``, the plain reason and the R42
  moved-owner notice as one more ``human_steps`` item. This is the one
  legacy-visible change.
* **A v2 pin and a marked request**: ``ok`` is computed only over the checks
  the enabled sources need (the family need map, R10): an unneeded check
  never fails, a needed and absent credential fails, and the model-access
  check is one ``InvokeModel``. A failing reply carries exactly one plain
  owner line in ``reason``.
* **A marked request carrying ``project_key`` and ``project_name``**: the
  project lookup (one bounded read) and exactly one verdict, ``new``,
  ``resume``, ``tv8``, ``nested`` (the resumed project is inside,
  or above, another backfill project; one more bounded read) or ``choose``;
  :func:`exit_code` maps the verdict to the CLI exit (0, 0, 2, 2, 3).

The ``caller`` marker is a compatibility switch, not authentication, and is
never persisted (nothing here writes).

@module neptune_memory.backfill.preflight_v2
"""
from __future__ import annotations

import copy
import sys
from typing import Optional

from neptune_memory.backfill.owner_text import (
    GENERIC, PRIVATE_SLACK, SIGNIN_AWS, SIGNIN_GIT, UNNAMED, mask, source_name,
)
from neptune_memory.vocab import (
    DCTERMS_CREATED, DCTERMS_IS_PART_OF, IANA_LATEST_VER, MEMORY_PROC_VER, MEMORY_PROCEDURE,
    MEMORY_PROJECT, MEMORY_PROJECT_KEY, MEMORY_TEMPLATE_VER, RDFS_LABEL, SKOS_NARROWER,
)

#: The request marker every v2 caller sends (design R42, C23).
MARKER = "backfill-v2"

# ── the family need map (design R10, F21) ──────────────────────────────────

#: What each source family needs. ``bedrock`` is the model-access check:
#: Bedrock is the only selectable construer, so no harness check replaces it.
NEED_MAP = {
    "code": frozenset({"git-transport", "aws", "bedrock"}),
    # Pull requests and issues: this computer's gh sign-in (``github``).
    "github": frozenset({"github", "aws", "bedrock"}),
}

#: Seconds the ``git ls-remote`` probe may take (design R10 v3.2).
GIT_PROBE_TIMEOUT_S = 20.0


def needs(family: str, *, reader: Optional[str] = None) -> Optional[frozenset]:
    """The checks a source of ``family`` needs, or None for an unknown family.

    @param family The registration's adapter
    @param reader The code reader (unused: every code source reads GitHub
        with gh's sign-in or the operator's ssh key)
    """
    return NEED_MAP.get(family)


# ── owner lines (each passes owner_text_ok; asserted by test_bf2_auth) ──────

#: The migrated-pin refusal (test plan §3.31 ``test_tv8_request_on_v2_pin_not_ok``).
MIGRATED = "This project moved to the new backfill; its old scheduled job can be removed."
#: The R42 moved-owner notice. It follows the design's canonical literal
#: with two changes: it names the Ctrl+K entry by its title alone (the tv8 entry
#: with the same title, which the quoted subtitle told it apart from, is gone from
#: Ctrl+K); and, for R43, enable-sync makes the daily sync job too, so
#: the notice says it sets up both jobs and that the attended step syncs now.
NOTICE = ("This project moved to the new backfill. To sync it now, run the attended step: "
          "~/.local/bin/neptune-memory-backfill step --project <project_key>. Replace "
          "<project_key> with the project key shown in the last message of \"Enable scheduled sync for "
          "a project\". \"Enable scheduled sync for a project\" in Ctrl+K sets up its daily sync "
          "job and your weekly report. Do not bootstrap it again.")
GIT_UNREACHABLE = ("This computer could not reach a code repository this project reads. "
                   "Check the network, then retry.")
GITHUB_UNREACHABLE = ("This computer could not reach GitHub to check its sign-in. Check the "
                      "network, then retry.")
GITHUB_SIGNIN = ("This computer's GitHub sign-in, which this project's pull requests and "
                 "issues need, is missing or was refused. Sign in with gh auth login, then "
                 "retry.")
UNKNOWN_FAMILY = ("This project reads a kind of source this computer cannot check yet, so the "
                  "backfill cannot run.")
SOURCES_BROKEN = ("A source of this project needs to be set up again, so the backfill cannot "
                  "run.")
#: SOURCES_BROKEN with the sources named: each is ``owner_text.source_name``
#: and a plain reason.
SOURCES_BROKEN_NAMED = ("These sources of this project need to be set up again, so the "
                        "backfill cannot run: {names}.")
#: Broken sources named in one line before the rest are counted.
BROKEN_NAMED_MAX = 10
#: The reason for an enabled source whose stored read command does not parse.
UNREADABLE_COMMAND = "its read command could not be read"


def broken_line(named) -> str:
    """:data:`SOURCES_BROKEN_NAMED` for ``[(name, plain reason), ...]``; the
    unnamed :data:`SOURCES_BROKEN` when the list is empty. A reason that is not
    plain owner text is replaced, never echoed."""
    from neptune_memory.backfill.owner_text import owner_text_ok
    named = list(named)
    parts = []
    for name, reason in named[:BROKEN_NAMED_MAX]:
        if not isinstance(name, str) or not name or len(name) > 200 or not owner_text_ok(name):
            name = UNNAMED
        elif mask(name) != name and name != PRIVATE_SLACK:
            # A Slack key or id that did not come through source_name.
            name = PRIVATE_SLACK
        why = reason if isinstance(reason, str) and reason and owner_text_ok(reason) \
            else "it could not be read"
        parts.append(f"{name} ({why})")
    if not parts:
        return SOURCES_BROKEN
    extra = len(named) - BROKEN_NAMED_MAX
    if extra > 0:
        parts.append(f"and {extra} more")
    return SOURCES_BROKEN_NAMED.format(names="; ".join(parts))
PIN_UNREAD = ("This project's setup could not be read, so the backfill cannot run. Try again "
              "later.")
TV8_LOOKUP = "This project uses the earlier backfill; ask the operator to move it."
CHOOSE = ("A project with this name or key already exists. Choose that project or another "
          "name before anything is set up.")

# ── the project lookup (design R12 v3.4-v3.6) ──────────────────────────────

#: Rows per arm of the lookup read (the design's one bounded read, LIMIT 10).
LOOKUP_LIMIT = 10

_ARM = (f"OPTIONAL MATCH (par)-[:`{SKOS_NARROWER}`]->(s) "
        f"OPTIONAL MATCH (p:`{MEMORY_PROCEDURE}`)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
        f"WHERE p.`{MEMORY_PROJECT_KEY}` IS NOT NULL "
        f"OPTIONAL MATCH (p)-[:`{IANA_LATEST_VER}`]->(v:`{MEMORY_PROC_VER}`) "
        f"RETURN s.id AS scope_id, s.`{RDFS_LABEL}` AS label, s.`{DCTERMS_CREATED}` AS created, "
        f"par.`{RDFS_LABEL}` AS parent_label, p.`{MEMORY_PROJECT_KEY}` AS pin_key, "
        f"v.`{MEMORY_TEMPLATE_VER}` AS tv LIMIT {LOOKUP_LIMIT}")
#: Project scopes with this label, and every scope holding a pin with this key.
LOOKUP = (f"MATCH (s:`{MEMORY_PROJECT}`) WHERE s.`{RDFS_LABEL}` = $name {_ARM} UNION "
          f"MATCH (k:`{MEMORY_PROCEDURE}`)-[:`{DCTERMS_IS_PART_OF}`]->(s) "
          f"WHERE k.`{MEMORY_PROJECT_KEY}` = $key WITH DISTINCT s {_ARM}")


def is_v2(template_version, first: Optional[int]) -> bool:
    """``pin.is_v2``: an integer at or above the ledger's first v2 number."""
    if isinstance(template_version, bool) or not isinstance(template_version, int):
        return False
    return first is not None and template_version >= first


def existing(rows, first: Optional[int]) -> list:
    """The lookup rows, one entry per scope (first row per scope wins)."""
    out: dict = {}
    for r in rows or []:
        sid = r.get("scope_id")
        if not sid:
            continue
        e = out.setdefault(sid, {"scope_id": sid, "label": r.get("label"),
                                 "parent_label": r.get("parent_label"),
                                 "created": r.get("created"), "pin_key": None, "engine": None})
        if e["parent_label"] is None and r.get("parent_label") is not None:
            e["parent_label"] = r["parent_label"]
        if e["pin_key"] is None and r.get("pin_key"):
            e["pin_key"] = r["pin_key"]
            e["engine"] = "backfill-v2" if is_v2(r.get("tv"), first) else "tv8"
    return [out[k] for k in sorted(out)]


def verdict(hits: list, *, project_key: str, project_name: str) -> dict:
    """Exactly one verdict over the lookup hits (design R12, J4, DA5-M4).

    ``resume`` needs this key on the scope's pin, a v2 pin and the same label;
    a name answer alone never adopts. A hit pinned under another key is shown
    with that key and offered for rename only.
    """
    for h in hits:
        h["offer"] = (["rename"] if h["pin_key"] and h["pin_key"] != project_key
                      else ["use", "rename"])
    if any(h["pin_key"] == project_key and h["engine"] == "tv8" for h in hits):
        tv8 = next(h for h in hits if h["pin_key"] == project_key and h["engine"] == "tv8")
        return {"verdict": "tv8", "scope_id": tv8["scope_id"], "line": TV8_LOOKUP,
                "existing": hits}
    if not hits:
        return {"verdict": "new", "existing": []}
    if (len(hits) == 1 and hits[0]["pin_key"] == project_key
            and hits[0]["engine"] == "backfill-v2" and hits[0]["label"] == project_name):
        return {"verdict": "resume", "scope_id": hits[0]["scope_id"], "existing": hits}
    other = next((h for h in hits if h["pin_key"] == project_key
                  and h["label"] != project_name), None)
    line = CHOOSE if other is None else key_taken(project_key, other["label"], project_name)
    shown = next((h for h in hits if "use" in h["offer"]), hits[0])
    from neptune_memory.backfill.interview import conflict_question
    return {"verdict": "choose", "line": line, "existing": hits,
            "question": conflict_question(project_name, shown["parent_label"], shown["created"])}


#: Why ``record-answers --question project_name_conflict`` could not take
#: "use existing"; each is followed by the project name again.
NOT_USABLE = ("That project is set up under another project key, so it cannot be used here. "
              "Choose another name.")
SEVERAL = "More than one project has this name, so none was picked. Choose another name."
GONE = "No project with this name was found any more. Choose the name again."


def adopt(project_key: str, project_name: str, *, deps: "Deps" = None) -> tuple:
    """The scope "use existing" means: ``(scope IRI, None)`` when exactly one
    lookup hit may be used (a ``resume`` verdict's own scope included), else
    ``(None, owner line)``. The same lookup preflight ran, read again, so the
    agent never carries a scope id from the lookup to this answer (E-A1).

    @raises ValueError on a key or name the lookup refuses
    """
    from neptune_memory.bootstrap_engine import InvalidRequest
    deps = deps or Deps()
    try:
        v = _lookup({"project_key": project_key, "project_name": project_name}, deps,
                    deps.first_v2())
    except InvalidRequest as exc:
        raise ValueError(str(exc)) from None
    if v["verdict"] == "resume":
        return v["scope_id"], None
    if v["verdict"] == "tv8":
        return None, TV8_LOOKUP
    if v["verdict"] == "nested":
        return None, v["line"]
    use = [h for h in v["existing"] if "use" in h["offer"]]
    if len(use) == 1:
        return _unnested(use[0]["scope_id"], bool(use[0].get("pin_key")), deps)
    return None, (GONE if not v["existing"] else NOT_USABLE if not use else SEVERAL)


class NestedRefused(Exception):
    """:func:`name_scope` made or adopted a scope inside, or above, another
    backfill project: ``record-answers`` prints ``line`` and
    exits 2."""

    def __init__(self, line: str):
        super().__init__(line)
        self.line = line


def _unnested(scope_iri: str, pinned: bool, deps: "Deps") -> tuple:
    """``(scope IRI, None)``, or ``(None, owner line)`` when the scope the
    answer would take is inside, or above, another backfill project:
    refused before the answer, the selection file or a pin
    is written. A resume is checked by the lookup itself (verdict ``nested``)."""
    from neptune_memory.backfill import registry
    hit = deps.nested_project(scope_iri)
    if hit is None:
        return scope_iri, None
    return None, registry.nested_line(hit, pinned=pinned)


def name_scope(project_key: str, project_name: str, *, deps: "Deps" = None) -> tuple:
    """The scope the project-name answer means when preflight said ``new`` or
    ``resume``: ``(scope IRI, None)``, the ensured new project or
    the resumed one, else ``(None, owner line)``. It reads the lookup again, so
    a new scope is made only when no project has this name or key, and the
    agent never sees the id ``ScopeCreate`` returns.

    @raises ValueError on a key or name the lookup refuses
    """
    from neptune_memory.bootstrap_engine import InvalidRequest
    deps = deps or Deps()
    try:
        v = _lookup({"project_key": project_key, "project_name": project_name}, deps,
                    deps.first_v2())
    except InvalidRequest as exc:
        raise ValueError(str(exc)) from None
    if v["verdict"] == "resume":
        return v["scope_id"], None
    if v["verdict"] == "new":
        # A new project scope is made with no parent, but ``ScopeCreate``
        # adopts an existing scope with the same deterministic id (a project
        # whose label was changed, or an NFD name, which the lookup misses),
        # so the made scope is checked too before the answer is written.
        # A refusal here is exit 2, never 3: the lookup would say
        # ``new`` again, so routing back to preflight would loop;
        # an exit the name step does not list stops the bootstrap with the line.
        scope, line = _unnested(deps.ensure_scope(project_name), False, deps)
        if line is not None:
            raise NestedRefused(line)
        return scope, None
    return None, v.get("line") or CHOOSE


def agent_view(reply: dict) -> dict:
    """The preflight reply as the bootstrap CLI prints it: a
    project lookup's reply carries no scope id, since the agent reads every
    byte printed and echoed each id it was shown into owner text (E-A1).
    ``run`` keeps them; ``adopt`` and :func:`name_scope` read the lookup again."""
    if not isinstance(reply, dict) or not isinstance(reply.get("lookup"), dict):
        return reply
    out = copy.deepcopy(reply)
    lookup = out["lookup"]
    lookup.pop("scope_id", None)
    for e in lookup.get("existing") or []:
        if isinstance(e, dict):
            e.pop("scope_id", None)
    if isinstance(out.get("project"), dict) and "scope_id" in out["project"]:
        out["project"]["scope_id"] = ""
    return out


def key_taken(key: str, label, name: str) -> str:
    """The choose line when this key is already pinned under another project
    (test plan §3.31 ``test_same_key_other_project_refused``: names both labels)."""
    return (f"The project key {key} already belongs to the project \"{label}\", not "
            f"\"{name}\". Choose that project or another key before anything is set up.")


#: CLI exit per verdict (design R12: ``new``/``resume`` 0, ``tv8`` 2, ``choose`` 3;
#: ``nested`` 2, a resume of a project inside or above another one).
_EXIT = {"new": 0, "resume": 0, "tv8": 2, "nested": 2, "choose": 3}


def exit_code(reply: dict) -> int:
    """The bootstrap CLI's preflight exit: 0 unless a lookup verdict says otherwise."""
    lookup = reply.get("lookup") if isinstance(reply, dict) else None
    return _EXIT.get((lookup or {}).get("verdict"), 0)


# ── host and graph touches (tests override them) ───────────────────────────

class Deps:
    """Every graph, host and model touch of the v2 modes; tests override them."""

    def first_v2(self) -> Optional[int]:
        from neptune_memory.backfill.pin import _first_v2
        return _first_v2()

    def raw_version(self, version_id: str):
        from neptune_memory.backfill.pin import _raw_version
        return _raw_version(version_id)

    def sources(self, scope_iri: str):
        """(enabled contract-2 sources, one plain problem line or None)."""
        from neptune_memory.backfill import registry
        try:
            reg = registry.read(scope_iri)
        except registry.RegistryError:
            return [], SOURCES_BROKEN
        if reg.malformed:
            return [], broken_line([(m.get("name") or source_name(m.get("source_key")),
                                     m.get("plain") or m.get("reason")) for m in reg.malformed])
        if registry.blocks_v2(reg):
            return [], SOURCES_BROKEN
        return [s for s in reg.sources
                if s["contract"] == 2 and s["disabled"] == "none" and s["enabled"] is True], None

    def code_reader(self, source: dict):
        """(remote URL, branch) of a code source's stored command."""
        from neptune_memory.backfill.fetchers.code import parse_fetch_command
        args = parse_fetch_command(source.get("fetch_command") or "")
        return args.remote, args.branch

    def ls_remote(self, remote: str, branch: str, source_key: str) -> Optional[str]:
        """The hardened ``git ls-remote`` probe; None, or one plain line."""
        from neptune_memory.backfill.fetchers import code
        runner = code.runner_for(remote, source_key)
        try:
            proc = runner.call(["ls-remote", "--heads", "--", remote, branch],
                               timeout=GIT_PROBE_TIMEOUT_S)
        except code.GitMissing as exc:
            return exc.owner_line          # retrying cannot install git
        except code.GitError:
            return GIT_UNREACHABLE
        if proc.returncode == 0:
            return None
        for pattern, _credential in code._AUTH:
            if pattern.search(proc.stderr or ""):
                return SIGNIN_GIT
        return GIT_UNREACHABLE

    def github_signin(self, source_key: str) -> Optional[str]:
        """``gh auth status`` for github.com: None, or one plain line. A
        missing gh is its own line. gh runs with the environment the fetch
        child gives it (``github.gh_env``: no token variable), so a login the
        run cannot see is not reported as signed in.

        Only a missing or refused login is :data:`GITHUB_SIGNIN`; a GitHub
        this computer cannot reach (DNS, connection, proxy or TLS) is
        :data:`GITHUB_UNREACHABLE` (re-review SHOULD 2). gh 2.95's auth
        status prints "The token ... is invalid" for a network failure as
        well as for a bad token, so a failure that is not a plain "not logged
        in" is asked once more with ``gh api /rate_limit``, whose error text
        tells the two apart ("error connecting to" versus "HTTP 401").
        """
        import shutil
        import subprocess
        from neptune_memory.backfill.fetchers import github
        gh = shutil.which("gh")
        if not gh:
            return github.GH_MISSING
        env = github.gh_env()

        def run(argv):
            return subprocess.run([gh, *argv], env=env, stdin=subprocess.DEVNULL,  # noqa: S603
                                  capture_output=True, text=True, errors="replace",
                                  timeout=GIT_PROBE_TIMEOUT_S, shell=False)
        try:
            proc = run(["auth", "status", "--hostname", "github.com"])
            if proc.returncode == 0:
                return None
            said = f"{proc.stdout or ''}\n{proc.stderr or ''}"
            if github.NETWORK.search(said):
                return GITHUB_UNREACHABLE
            if github.NOT_LOGGED_IN.search(said):
                return GITHUB_SIGNIN
            probe = run(["api", "--hostname", "github.com", "/rate_limit"])
        except (OSError, subprocess.SubprocessError):
            # A timeout or a program that would not start says nothing about the login.
            return GITHUB_UNREACHABLE
        if github.NETWORK.search(f"{probe.stdout or ''}\n{probe.stderr or ''}"):
            return GITHUB_UNREACHABLE
        # The run's own gh api works with this login: what auth status
        # disliked (another account on the host) does not stop the read.
        return None if probe.returncode == 0 else GITHUB_SIGNIN

    def model_check(self) -> Optional[str]:
        """``step``'s model-access check (one ``InvokeModel``); None, or its line."""
        from neptune_memory.backfill import model_check
        from neptune_memory.backfill.step import Deps as StepDeps
        try:
            StepDeps().model_check(None)
        except model_check.CheckFailed as e:
            return e.line
        return None

    def max_tokens(self) -> tuple:
        """(operator line, warning or None) for ``construer_max_tokens``."""
        import os
        from neptune_memory.backfill.construer_select import max_tokens_text
        return max_tokens_text(os.environ)

    def ensure_scope(self, project_name: str) -> str:
        """The project scope ``ScopeCreate(ensure=True)`` makes or adopts (its IRI)."""
        import json
        from neptune_memory import server
        from neptune_memory.bootstrap_engine import resolve_id
        reply = json.loads(server.ScopeCreate(name=project_name, kind="project", ensure=True))
        if not isinstance(reply, dict) or reply.get("error") or not reply.get("id"):
            raise RuntimeError("the project scope was not made")
        return resolve_id(str(reply["id"]))

    def nested_project(self, scope_iri: str):
        """``registry.nested_project``: the other backfill project this scope
        is inside or holds, or None (one bounded read)."""
        from neptune_memory.backfill import registry
        return registry.nested_project(scope_iri)

    def lookup_rows(self, *, project_name: str, project_key: str) -> list:
        from neptune_memory.backfill.write_shapes import graph_read
        return graph_read(LOOKUP, {"name": project_name, "key": project_key})


# ── the modes ──────────────────────────────────────────────────────────────

def marked(payload: dict) -> bool:
    """True when the request carries the v2 marker (exact string match)."""
    return isinstance(payload, dict) and payload.get("caller") == MARKER


def graph_env(environ) -> None:
    """Fill a marked request's graph settings from the app config, or refuse.

    The other backfill verbs read the NeptuneMemory app's ``config.json`` for
    ``graph_id``, ``aws_region`` and ``aws_profile`` when the environment does
    not export them (``cli.fill_env``; an exported variable always wins). A
    marked preflight uses the same resolution, so an owner's shell needs no
    exports. With no graph id from either place, the request is invalid input
    (the bootstrap CLI's exit 2) with ``cli.NO_GRAPH`` as its one owner line;
    the v2 modes never run against an empty graph id (exit 0, ``ok: false`` and a boto ``ParamValidationError``).
    Unmarked callers never come here: their preflight stays mainline's.

    @param environ The process environment (mutated: unset keys are filled)
    @raises InvalidRequest when no graph id is set or configured
    """
    from neptune_memory.backfill import cli
    from neptune_memory.bootstrap_engine import InvalidRequest
    cli.fill_env(environ)
    if not environ.get("NEPTUNE_GRAPH_ID"):
        raise InvalidRequest(cli.NO_GRAPH)


def wanted(payload: dict, reply: dict) -> bool:
    """Whether :func:`apply` can change anything: a marked request, or a pin."""
    project = (reply or {}).get("project") or {}
    return marked(payload) or bool(project.get("procedure_pinned"))


def _check(name, ok, detail, needed=True) -> dict:
    return {"name": name, "ok": bool(ok), "detail": detail, "needed": bool(needed)}


def _mainline_line(check: dict) -> str:
    if check["name"] in ("aws_profile", "graph", "s3_bucket"):
        return SIGNIN_AWS if not check["ok"] else GENERIC
    return GENERIC


def _need_mode(reply: dict, scope_iri: str, deps: Deps) -> dict:
    """``ok`` over the checks the enabled sources need (design R10)."""
    sources, problem = deps.sources(scope_iri)
    wants: dict = {}
    extra: list = []
    lines: list = []
    unreadable: list = []
    for s in sources:
        key, family = s["source_key"], s["adapter"]
        if family == "code":
            try:
                remote, branch = deps.code_reader(s)
            except Exception:  # noqa: BLE001 - an unreadable command is a broken source
                unreadable.append((source_name(key, family, s.get("root_id"),
                                               s.get("_description")), UNREADABLE_COMMAND))
                continue
        need = needs(family)
        if need is None:
            extra.append(_check(f"family:{key}", False, UNKNOWN_FAMILY))
            lines.append(UNKNOWN_FAMILY)
            continue
        wants[key] = sorted(need)
        if "git-transport" in need:
            line = deps.ls_remote(remote, branch, key)
            extra.append(_check(f"git_transport:{key}", line is None, line or "reachable"))
            lines += [line] if line else []
        if "github" in need:
            line = deps.github_signin(key)
            extra.append(_check(f"github:{key}", line is None, line or "signed in"))
            lines += [line] if line else []
    needed = set().union(*(set(v) for v in wants.values())) if wants else set()
    if unreadable and not problem:
        problem = broken_line(unreadable)
    if problem:
        extra.insert(0, _check("sources", False, problem))
        lines.insert(0, problem)
    if "bedrock" in needed:
        line = deps.model_check()
        extra.append(_check("bedrock_model", line is None, line or "the language model answered"))
        lines += [line] if line else []
        # The output budget in use and where it came from (DevEx
        # D3): reported, never refused; a low one is an operator warning.
        budget, warn = deps.max_tokens()
        extra.append(_check("construer_max_tokens", warn is None, budget, needed=False))
        if warn:
            print(f"[bf2-preflight] warning: {warn}", file=sys.stderr)

    checks = []
    for c in reply.get("checks") or []:
        c = dict(c)
        c["needed"] = True
        if not c["ok"]:
            lines.insert(0, _mainline_line(c))
        checks.append(c)
    checks += extra

    steps = list(reply.get("human_steps") or [])

    reply["checks"] = checks
    reply["human_steps"] = steps
    reply["needs"] = wants
    reply["ok"] = all(c["ok"] for c in checks if c.get("needed", True))
    reply["project"]["migrated"] = False
    if not reply["ok"]:
        reply["reason"] = lines[0] if lines else GENERIC
    return reply


def _refuse(reply: dict) -> dict:
    """A v2 pin and a request without the marker (design R42, J1)."""
    reply["ok"] = False
    project = reply["project"]
    project.update(migrated=True, bootstrapped=False, detail=MIGRATED)
    reply["human_steps"] = list(reply.get("human_steps") or []) + [
        {"tool": "neptune-memory-backfill",
         "command": "~/.local/bin/neptune-memory-backfill step --scope <scope_id>",
         "why": NOTICE}]
    reply["reason"] = MIGRATED
    return reply


def _lookup(payload: dict, deps: Deps, first: Optional[int]) -> dict:
    from neptune_memory.bootstrap_engine import PROJECT_KEY_RE, InvalidRequest, safe_text
    key = payload.get("project_key")
    if not isinstance(key, str) or not PROJECT_KEY_RE.match(key):
        raise InvalidRequest("project_key must be a project key (letters, digits, _ or -)")
    name = safe_text(payload.get("project_name"), "project_name", 200)
    hits = existing(deps.lookup_rows(project_name=name, project_key=key), first)
    v = verdict(hits, project_key=key, project_name=name)
    if v["verdict"] == "resume":
        # A project set up inside, or above,
        # another backfill project is not resumed. Said here, so the
        # bootstrap's preflight step shows the line and stops (exit 2) rather
        # than the name step refusing and sending it back to preflight.
        from neptune_memory.backfill import registry
        hit = deps.nested_project(v["scope_id"])
        if hit is not None:
            return {"verdict": "nested", "line": registry.nested_line(hit, pinned=True),
                    "existing": hits}
    return v


def apply(payload: dict, reply: dict, *, deps: Deps = None) -> dict:
    """The reply with the backfill v2 modes applied; mainline's reply when none applies.

    @param payload The preflight request
    @param reply What mainline's preflight computed for it (not mutated)
    @raises InvalidRequest on a marked lookup request with a bad key or name
    """
    if not wanted(payload, reply):
        return reply
    deps = deps or Deps()
    out = copy.deepcopy(reply)
    first = deps.first_v2()
    if marked(payload) and ("project_key" in payload or "project_name" in payload):
        out["lookup"] = _lookup(payload, deps, first)
    project = out.get("project") or {}
    if not project.get("procedure_pinned") or first is None:
        return out if "lookup" in out else reply
    vid = project.get("version_id") or ""
    try:
        raw = deps.raw_version(vid) if vid else None
    except Exception:  # noqa: BLE001 - fail closed: a v2 ledger exists, the pin is unread
        out.update(ok=False, reason=PIN_UNREAD)
        return out
    if not is_v2(raw, first):
        return out if "lookup" in out else reply
    if not marked(payload):
        return _refuse(out)
    from neptune_memory.bootstrap_engine import resolve_id
    return _need_mode(out, resolve_id(project["scope_id"]), deps)


#: Every owner line this module can put in ``reason`` or ``human_steps``.
LINES = (MIGRATED, NOTICE, GIT_UNREACHABLE, GITHUB_SIGNIN, GITHUB_UNREACHABLE,
         UNKNOWN_FAMILY,
         SOURCES_BROKEN, PIN_UNREAD, TV8_LOOKUP, CHOOSE, NOT_USABLE, SEVERAL, GONE)
#: Also code.GIT_MISSING (from ls_remote), checked plain in test_bf2_fetch_code_github.
