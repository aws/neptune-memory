# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Claude Code adapter: register the launch contract as an MCP server + hooks.

Locations (``$CLAUDE_CONFIG_DIR`` relocates all three, measured on Claude
Code 2.1.296):

====================  ===================================  ======================
                      ``$CLAUDE_CONFIG_DIR`` set           unset
====================  ===================================  ======================
user config (MCP)     ``$CLAUDE_CONFIG_DIR/.claude.json``  ``~/.claude.json``
settings (hooks)      ``$CLAUDE_CONFIG_DIR/settings.json`` ``~/.claude/settings.json``
skills                ``$CLAUDE_CONFIG_DIR/skills``        ``~/.claude/skills``
====================  ===================================  ======================

``--scope project`` writes ``<dir>/.mcp.json`` + ``<dir>/.claude/settings.json``
instead (``<dir>`` = ``--project`` or the cwd).

Claude's own resolution of the user config file has two more rules, mirrored
by :func:`user_config_file`: a legacy ``<config home>/.config.json`` wins when
it exists, and ``CLAUDE_CODE_CUSTOM_OAUTH_URL`` adds ``-custom-oauth`` to the
name (``.claude-custom-oauth.json``).

The user-scope MCP entry goes through ``claude mcp add-json --scope user`` when
``claude`` is on PATH — Claude's own writer for a file Claude itself rewrites
while running — and through a locked merge of the JSON file otherwise.
``~/.claude.json`` also holds account material, so it is only ever backed up
by subtree (``mcpServers``) and nothing from it is printed or recorded.

Hooks carry no ``--agent``: Claude has no agent stem and often runs several
sessions in one directory, so ``launch.hook_agent`` derives a per-session key.

@module neptune_memory.control.adapters.claude_code
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from .. import fsutil, output, paths, registry
from . import base

NAME = "claude-code"

#: Claude hook events → the launch-contract event. The tool events carry
#: tool-call capture and token tracking (launch.EVENT_SCRIPTS), as bin/setup's
#: Claude hooks do; Claude Code sends a failed tool call as
#: PostToolUseFailure, not PostToolUse, so both run the tool-post scripts.
EVENTS = {"UserPromptSubmit": "prompt", "Stop": "stop", "PreToolUse": "tool-pre",
          "PostToolUse": "tool-post", "PostToolUseFailure": "tool-post"}
#: Tool events need a matcher; "*" matches every tool (bin/setup's value).
TOOL_EVENTS = frozenset({"PreToolUse", "PostToolUse", "PostToolUseFailure"})

#: Claude's hook timeout (s); launch.py's child budget (13 s) sits below it.
HOOK_TIMEOUT_S = 30

#: Pure-read tools pre-approved by ``--allow-read-tools`` when server.py carries
#: no ``readOnlyHint`` annotations. Deliberately excludes anything with a side
#: effect, however small (FocusGet creates a focus by default, ProcedureRun
#: runs, GraphQuery can write).
READ_ONLY_FALLBACK = ("GraphSearch", "IBISGetIssue", "IBISListIssues", "TaskGet", "TaskList",
                      "ConstraintList", "ProcedureGet", "ResourceGet", "ScopeList", "ScopeGetIssues",
                      "TagSearch", "ServerVersion")

_TOOL_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
_VERSION_RE = re.compile(r"[0-9][0-9A-Za-z.+-]{0,40}")
_CLAUDE_TIMEOUT_S = 60


# ------------------------------------------------------------------- helpers


def _opt(opts, name: str, default=None):
    val = getattr(opts, name, default) if opts is not None else default
    return default if val is None else val


def _claude_exe() -> str | None:
    """claude on PATH (a function so tests can stub the binary away)."""
    return shutil.which("claude")


def _claude_version(exe: str | None) -> str:
    if not exe:
        return ""
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    tokens = (out.stdout or "").split()
    ver = tokens[0] if tokens else ""
    return ver if _VERSION_RE.fullmatch(ver) else ""


def _config_dir() -> Path | None:
    env = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    return Path(os.path.expanduser(env)) if env else None


def config_dir_problem() -> str:
    """Why ``CLAUDE_CONFIG_DIR`` names no file we can find, or ``""``.

    Claude uses the value verbatim, relative to each session's cwd: an empty,
    padded or non-absolute one (``~`` is never expanded) is a different file
    per session, never the ``~``-expanded path we would resolve. A user-scope
    install refuses instead of writing that path; status and
    doctor report this reason. Unset is fine (``~/.claude.json``)."""
    raw = os.environ.get("CLAUDE_CONFIG_DIR")
    if raw is None:
        return ""
    if not raw.strip():
        what = "empty"
    elif raw != raw.strip():
        what = "padded with whitespace"
    elif not os.path.isabs(raw):
        what = "not an absolute path"
    else:
        return ""
    return (f"CLAUDE_CONFIG_DIR={raw!r} is {what}: Claude Code uses it verbatim, relative to each "
            "session's working directory, so its config file is unknown — unset it or set an absolute path")


def user_config_file() -> Path:
    """The global config file Claude Code itself reads and writes (measured on
    2.1.296): a legacy ``<config home>/.config.json`` wins when it exists
    (``<config home>`` = ``$CLAUDE_CONFIG_DIR`` or ``~/.claude``); otherwise
    ``$CLAUDE_CONFIG_DIR/.claude.json`` or ``~/.claude.json``, with the suffix
    ``-custom-oauth`` when ``CLAUDE_CODE_CUSTOM_OAUTH_URL`` is set. Status, the
    plan and every edit name the file Claude reads."""
    d = _config_dir()
    legacy = (d or paths.home() / ".claude") / ".config.json"
    if os.path.exists(legacy):  # Claude's existsSync: a dangling link does not count
        return legacy
    suffix = "-custom-oauth" if os.environ.get("CLAUDE_CODE_CUSTOM_OAUTH_URL") else ""
    return (d or paths.home()) / f".claude{suffix}.json"


def _claude_edits(path: Path) -> bool:
    """May ``claude mcp ... --scope user`` write *path*? Only when ``claude``
    is on PATH and *path* is exactly the file it edits now
    (:func:`user_config_file`): a ``CLAUDE_CONFIG_DIR`` changed since the target
    was recorded, a legacy ``.config.json`` or an OAuth suffix points it at
    another file, one whose entry was never ownership-checked or backed up. A ``CLAUDE_CONFIG_DIR`` with
    surrounding whitespace is used verbatim by Claude but not by us, so its
    file is unknown. Otherwise the locked direct edit of *path*."""
    raw = os.environ.get("CLAUDE_CONFIG_DIR")
    # Claude uses the value verbatim: an empty one makes it look for the legacy
    # file in the cwd, and it never expands "~". Only an
    # unset or absolute, unpadded value names the file we resolve.
    if not _claude_exe() or (raw is not None and (not raw or raw != raw.strip() or not os.path.isabs(raw))):
        return False
    # Node joins paths lexically, collapsing ".." BEFORE following a symlink;
    # realpath follows the link first. With a ".." component the two can name
    # different files, so the CLI's file is unknown.
    if ".." in Path(raw if raw is not None else str(paths.home())).parts:
        return False
    try:
        return os.path.realpath(path) == os.path.realpath(user_config_file())
    except (OSError, ValueError):
        return False


def _read_elsewhere(t: dict) -> str:
    """For the recorded user target: the config file Claude reads now when it
    is not the file our MCP entry is recorded in (a legacy ``.config.json``
    appeared, the OAuth suffix or ``CLAUDE_CONFIG_DIR`` changed), else ``""``.
    Our entry there is then not loaded by Claude."""
    if t.get("scope") != "user" or not t.get("mcp") or not t.get("mcp_file"):
        return ""
    if config_dir_problem():  # the file Claude reads is unknown: never name a made-up one
        return ""
    now = user_config_file()
    try:
        same = os.path.realpath(t["mcp_file"]) == os.path.realpath(now)
    except (OSError, ValueError):
        same = False
    return "" if same else str(now)


def _moved_note(t: dict, now: str) -> str:
    return (f"Claude Code now reads {now}, but the NeptuneMemory MCP entry is recorded in {t.get('mcp_file')} "
            "— run `neptune-memory harness uninstall claude-code`, then install again")


def user_settings_file() -> Path:
    d = _config_dir()
    return d / "settings.json" if d else paths.home() / ".claude" / "settings.json"


def user_skills_dir() -> Path:
    d = _config_dir()
    return d / "skills" if d else paths.home() / ".claude" / "skills"


def _target(opts) -> dict:
    scope = _opt(opts, "scope", "user") or "user"
    if scope not in ("user", "project"):
        raise base.AdapterError(f"invalid --scope {scope!r} (user or project)")
    if scope == "project":
        project = Path(os.path.abspath(os.path.expanduser(_opt(opts, "project", "") or os.getcwd())))
        if not project.is_dir():
            raise base.AdapterError(f"{project} is not a directory")
        return {"key": f"project:{project}", "scope": "project", "project": str(project),
                "mcp_file": str(project / ".mcp.json"),
                "settings": str(project / ".claude" / "settings.json"),
                "skills": str(project / ".claude" / "skills")}
    return {"key": "user", "scope": "user", "project": "", "mcp_file": str(user_config_file()),
            "settings": str(user_settings_file()), "skills": str(user_skills_dir())}


def _selection(opts) -> dict:
    graph = _opt(opts, "graph", "") or ""
    if graph:
        registry.validate_alias(graph)
    return {"no_hooks": bool(_opt(opts, "no_hooks", False)), "no_mcp": bool(_opt(opts, "no_mcp", False)),
            "allow_read_tools": bool(_opt(opts, "allow_read_tools", False)), "graph": graph}


def _desired_entry(graph: str) -> dict:
    return {"type": "stdio", "command": base.launcher_path(), "args": base.mcp_args(NAME, graph=graph),
            "env": base.control_dir_env()}


def _merged_entry(existing, want: dict, recorded: bool = False, *, project: bool) -> dict:
    """*want* over an entry of ours, rebuilt (``base.rebuild_entry``): the
    launcher-owned fields are rewritten and ``disabled`` is kept, as the
    kiro-cli adapter does. In the user file the user's env keys the deny
    lists accept and ``timeout`` stay too; a *project* ``.mcp.json`` is a
    file a repository can write, so no env or other key of it is carried.
    A takeover (not ours) is replaced whole."""
    if not (isinstance(existing, dict) and base.is_ours_recorded(existing, recorded)):
        return dict(want)
    return base.rebuild_entry(existing, want, project=project)[0]


def _same_entry(a: dict, b: dict) -> bool:
    return (a.get("command") == b.get("command") and a.get("args") == b.get("args")
            and (a.get("env") or {}) == (b.get("env") or {}) and a.get("type", "stdio") == b.get("type", "stdio"))


def _indent_of(text: str):
    for line in (text or "").splitlines()[1:]:
        stripped = line.lstrip(" \t")
        if stripped and len(stripped) < len(line):
            return line[: len(line) - len(stripped)]
    return 2


def _dump(doc: dict, original: str) -> str:
    text = json.dumps(doc, indent=_indent_of(original), ensure_ascii=False)
    if not original or original.endswith("\n"):
        text += "\n"
    return text


def _read(path: Path) -> tuple[str, dict | None, str]:
    """(text, doc, error). A missing file is ('', {}, ''). Never raises."""
    # One open for the doc and its text.
    data, text, err = fsutil.read_json_text(path)
    if err:
        return "", None, err
    if data is None:
        return "", {}, ""
    if not isinstance(data, dict):
        return "", None, f"{path} is not a JSON object"
    return text, data, ""


def read_only_tools() -> list:
    """The read-only tool list, derived from (and verified against) server.py."""
    root = paths.checkout_root()
    try:
        src = (root / "neptune_memory" / "server.py").read_text(encoding="utf-8") if root else ""
    except OSError:
        src = ""
    defined = set(re.findall(r"^def ([A-Za-z][A-Za-z0-9_]*)\(", src, re.M))
    annotated = []
    # A tool explicitly annotated read-only wins over the fallback list.
    for m in re.finditer(r"@mcp\.tool\(([^)]*readOnlyHint\s*=\s*True[^)]*)\)\s*\n(?:@[^\n]*\n)*def ([A-Za-z]\w*)\(",
                         src):
        annotated.append(m.group(2))
    names = annotated or [n for n in READ_ONLY_FALLBACK if n in defined]
    return [n for n in names if _TOOL_NAME_RE.fullmatch(n) and n in defined]


def _allow_entry(tool: str) -> str:
    return f"mcp__{base.SERVER_NAME}__{tool}"


def _our_hook_items(lst: list, recorded: bool = False) -> list:
    """Every ``{"type": "command", ...}`` hook of ours inside an event's groups."""
    out = []
    for group in lst:
        if isinstance(group, dict) and isinstance(group.get("hooks"), list):
            out += [h for h in group["hooks"] if isinstance(h, dict) and base.is_our_hook_command(h.get("command"), recorded)]
    return out


def _skill_sources() -> list:
    root = paths.checkout_root()
    if root is None:
        return []
    d = root / "skills"
    try:
        return [d / n for n in sorted(os.listdir(d)) if (d / n / "SKILL.md").is_file()]
    except OSError:
        return []


def _link_state(src: Path, dst: Path) -> str:
    if dst.is_symlink():
        return "" if os.path.realpath(dst) == os.path.realpath(src) else f"{dst} links elsewhere — left alone"
    if dst.exists():
        return f"{dst} exists and is not our link — left alone"
    return "link"


def _original_text(backup_file) -> str | None:
    if not isinstance(backup_file, str) or not backup_file:
        return None
    p = Path(backup_file)
    try:
        bdir = os.path.realpath(paths.backups_dir())
        if p.is_symlink() or not p.is_file() or os.path.commonpath([os.path.realpath(p), bdir]) != bdir:
            return None
        return p.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------- planning


def _guarded(guard, plan: dict) -> dict:
    """Apply the write guard to an MCP or settings plan, in place:
    a file whose write would leave the project, or follow a symlink an
    unattended run cannot vouch for, becomes a skip (never a refusal)."""
    real, why = guard.check(plan["file"])
    plan["real"] = real
    if why:
        plan.update(skipped=why, refuse="", effects={}, changed=False, action="", new_text="")
    return plan


def _plan_mcp(target: dict, sel: dict, prev: dict, takeover: bool) -> dict:
    res = {"file": target["mcp_file"], "action": "", "detail": "", "skipped": "", "refuse": "",
           "owner": "none", "effects": {}}
    if sel["no_mcp"]:
        res["skipped"] = "--no-mcp"
        return res
    path = Path(target["mcp_file"])
    if target.get("scope") == "user" and path.name == ".config.json" and not os.path.exists(path):
        # Claude reads a legacy .config.json INSTEAD of .claude.json whenever it
        # exists (a dangling link does not count): recreating a deleted one
        # with only our entry would hide the user's account, projects and MCP
        # servers from Claude.
        res["skipped"] = f"{path} no longer exists — not recreated (Claude Code would read only it)"
        return res
    _text, doc, err = _read(path)
    if err:
        res["skipped"] = err  # never write a file we cannot parse
        return res
    servers = doc.get("mcpServers")
    if servers is not None and not isinstance(servers, dict):
        res["skipped"] = "mcpServers is not an object — left alone"
        return res
    existing = (servers or {}).get(base.SERVER_NAME)
    want = _desired_entry(sel["graph"])
    if existing is None:
        res["action"], res["effects"] = "add", {"mcp": "added", "created_mcp_key": servers is None}
        return res
    owner = base.mcp_entry_owner(existing)
    if owner == "foreign" and base.is_ours_recorded(existing, bool(prev.get("mcp"))):
        owner = "launcher"  # ours by our record; its launcher is gone (the checkout moved)
    res["owner"] = owner
    if owner != "launcher":
        if not takeover:
            res["refuse"] = (f"{target['mcp_file']} already has a {base.SERVER_NAME!r} MCP server we did not "
                             f"write (owner: {owner}) — pass --takeover to replace it")
            res["skipped"] = f"bound-by:{owner}"
            return res
        # Keep the entry we replace, so uninstall can put it back (it was
        # deleted, recoverable only from a backup uninstall never named). kiro-cli keeps its mcp_prior the same way.
        res["action"], res["effects"] = "replace", {"mcp": "takeover", "mcp_prior": copy.deepcopy(existing)}
        return res
    if _same_entry(existing, _merged_entry(existing, want, recorded=owner == "launcher",
                                          project=target["scope"] == "project")):
        if prev.get("mcp"):
            res["effects"] = {"mcp": prev["mcp"]}
        return res
    res["action"], res["effects"] = "update", {"mcp": prev.get("mcp") or "updated"}
    return res


def _plan_settings(target: dict, sel: dict, prev: dict, *, repoint_only: bool = False) -> dict:
    """Hooks + allow entries in settings.json. Pure (reads only)."""
    path = Path(target["settings"])
    res = {"file": str(path), "changed": False, "skipped": "", "refuse": "", "notes": [], "effects": {},
           "text": "", "new_text": ""}
    want_hooks = not sel["no_hooks"] and not repoint_only
    want_allow = sel["allow_read_tools"] and not repoint_only
    text, doc, err = _read(path)
    if err:
        res["skipped"] = err
        return res
    res["text"] = text
    new = copy.deepcopy(doc)
    eff = {}

    hooks = new.get("hooks")
    if isinstance(hooks, list):
        if hooks:
            if want_hooks:
                res["refuse"] = (f"{path}: 'hooks' is a non-empty list (an unknown format) — "
                                 "fix it by hand or pass --no-hooks")
            res["notes"].append("hooks: non-empty list — left alone")
            hooks = None
        elif want_hooks:
            new["hooks"] = hooks = {}
            eff["upgraded_hooks_list"] = True
        else:
            hooks = None
    elif hooks is not None and not isinstance(hooks, dict):
        res["notes"].append("hooks: not an object — left alone")
        if want_hooks:
            res["refuse"] = f"{path}: 'hooks' is neither an object nor a list"
        hooks = None
    if want_hooks and hooks is None and "hooks" not in new:
        new["hooks"] = hooks = {}
        eff["created_hooks_key"] = True

    hook_eff = {}
    if isinstance(hooks, dict) and (want_hooks or repoint_only):
        for event, canon in EVENTS.items():
            cmd = base.hook_command(canon, NAME, graph=sel["graph"])
            lst = hooks.get(event)
            if lst is not None and not isinstance(lst, list):
                res["notes"].append(f"hooks: {event} is not a list — left alone")
                continue
            if repoint_only and not (prev.get("hooks") or {}).get(event):
                continue  # repoint only what our record names
            mine = _our_hook_items(lst or [], recorded=bool((prev.get("hooks") or {}).get(event)))
            if mine:
                for item in mine:
                    if item.get("command") != cmd:
                        item["command"] = cmd
                        hook_eff[event] = (prev.get("hooks") or {}).get(event) or "updated"
                if event not in hook_eff and (prev.get("hooks") or {}).get(event):
                    hook_eff[event] = prev["hooks"][event]
                continue
            if repoint_only:
                continue
            if lst is None:
                hooks[event] = lst = []
                eff.setdefault("created_events", []).append(event)
            group = {"hooks": [{"type": "command", "command": cmd, "timeout": HOOK_TIMEOUT_S}]}
            if event in TOOL_EVENTS:
                group = {"matcher": "*", **group}
            lst.append(group)
            hook_eff[event] = "added"
    if hook_eff:
        eff["hooks"] = hook_eff

    # A refused settings file is never written (install/_apply raise on the
    # refuse), so the plan must not promise an allow-entries write either:
    # plan == what apply would do.
    if want_allow and not res["refuse"]:
        perms = new.get("permissions")
        if perms is None:
            new["permissions"] = perms = {}
            eff["created_permissions_key"] = True
        if not isinstance(perms, dict):
            res["notes"].append("permissions: not an object — left alone")
        else:
            allow = perms.get("allow")
            if allow is None:
                perms["allow"] = allow = []
                eff["created_allow_key"] = True
            if not isinstance(allow, list):
                res["notes"].append("permissions.allow: not a list — left alone")
            else:
                added = []
                for tool in read_only_tools():
                    entry = _allow_entry(tool)
                    if entry not in allow:
                        allow.append(entry)
                        added.append(entry)
                if added:
                    eff["allow_added"] = sorted(set(added) | set(prev.get("allow_added") or []))
            if eff.get("created_allow_key") and not perms.get("allow"):
                del perms["allow"]
                eff.pop("created_allow_key")
            if eff.get("created_permissions_key") and not new.get("permissions"):
                del new["permissions"]
                eff.pop("created_permissions_key")

    if eff.get("created_hooks_key") and not new.get("hooks"):
        del new["hooks"]
        eff.pop("created_hooks_key")
    if new != doc:
        res["changed"] = True
        res["new_text"] = _dump(new, text)
    res["effects"] = eff
    return res


def _unplan_settings(path: Path, rec: dict) -> dict:
    res = {"file": str(path), "changed": False, "skipped": "", "notes": [], "text": "", "new_text": ""}
    text, doc, err = _read(path)
    if err:
        res["skipped"] = err
        return res
    res["text"] = text
    new = copy.deepcopy(doc)
    hooks = new.get("hooks")
    if rec.get("hooks") and isinstance(hooks, dict):
        for event in EVENTS:
            lst = hooks.get(event)
            if not isinstance(lst, list):
                continue
            kept = []
            for group in lst:
                if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                    inner = [h for h in group["hooks"]
                             if not (isinstance(h, dict)
                                     and base.is_our_hook_command(h.get("command"), event in rec["hooks"]))]
                    if not inner and group["hooks"]:
                        continue  # a group that held only our hook goes with it
                    if len(inner) != len(group["hooks"]):
                        group = dict(group, hooks=inner)
                kept.append(group)
            lst[:] = kept
            if not lst and event in (rec.get("created_events") or []):
                del hooks[event]
        if not hooks and (rec.get("created_hooks_key") or rec.get("upgraded_hooks_list")):
            if rec.get("upgraded_hooks_list"):
                new["hooks"] = []
            else:
                del new["hooks"]
    perms = new.get("permissions")
    if rec.get("allow_added") and isinstance(perms, dict) and isinstance(perms.get("allow"), list):
        ours = set(rec["allow_added"])
        perms["allow"] = [e for e in perms["allow"] if e not in ours]
        if not perms["allow"] and rec.get("created_allow_key"):
            del perms["allow"]
        if not perms and rec.get("created_permissions_key"):
            del new["permissions"]
    if new != doc:
        res["changed"] = True
        res["new_text"] = _dump(new, text)
        orig = _original_text(rec.get("settings_backup"))
        if orig is not None:
            try:
                if json.loads(orig) == new:
                    res["new_text"] = orig
            except ValueError:
                pass
    return res


def _guard_auto(opts) -> bool:
    """Is this run unattended for the write guard? Auto-bind is, unless the
    person running ``setup`` consented to this pass; so
    is any command run without a terminal."""
    if _opt(opts, "consented", False) and _opt(opts, "attended", False):  # setup at a terminal
        return False
    return bool(_opt(opts, "auto", False)) or not bool(_opt(opts, "attended", False))  # absent: fail closed


def _confirm(plan: dict, opts, what: str) -> bool:
    """Automation (``auto``) never prints or prompts; otherwise D-latch rules."""
    if _opt(opts, "auto", False) and _opt(opts, "yes", False):
        return True
    return base.confirm(plan, yes=bool(_opt(opts, "yes", False)), what=what)


# ------------------------------------------------------------------- adapter


class ClaudeCodeAdapter:
    name = NAME

    def detect(self) -> dict:
        exe = _claude_exe()
        return {"installed": bool(exe), "version": _claude_version(exe), "detail": exe or "claude not on PATH"}

    # ---- planning

    def _compute(self, target: dict, sel: dict, *, takeover: bool = False, repoint_only: bool = False,
                 declined=(), auto: bool = False) -> dict:
        prev = (registry.harness_record(NAME).get("targets") or {}).get(target["key"]) or {}
        guard = base.WriteGuard(NAME, project=target["project"] if target["scope"] == "project" else "",
                                auto=auto, recorded=prev.get("symlinks"))
        if repoint_only:
            mcp = _plan_mcp(target, dict(sel, no_mcp=False), prev, False)
            # Only an entry our record names is repointed: an unrecorded one
            # in a project .mcp.json may be a repository's; an attended
            # install adopts it.
            if mcp["owner"] != "launcher" or mcp["action"] != "update" or not prev.get("mcp"):
                mcp.update(action="", effects={})
            mcp["refuse"] = ""
        else:
            mcp = _plan_mcp(target, sel, prev, takeover)
        _guarded(guard, mcp)
        settings = _guarded(guard, _plan_settings(target, sel, prev, repoint_only=repoint_only))
        if (not repoint_only and not sel["no_mcp"] and mcp.get("skipped") and mcp.get("owner") != "launcher"
                and settings.get("changed")):
            # Our server is not there and will not be added: hooks alone would
            # capture turns with no NeptuneMemory tools.
            settings.update(skipped=f"not adding hooks without the MCP server ({mcp['skipped']})", refuse="",
                            effects={}, changed=False, action="", new_text="")
        links = []
        if not repoint_only:
            for src in _skill_sources():
                dst = Path(target["skills"]) / src.name
                if str(dst) in set(declined):  # the user removed our link: auto never re-adds it
                    continue
                state = _link_state(src, dst)
                if state == "link":
                    state = guard.check(dst, link=True)[1] or state
                links.append({"src": str(src), "dst": str(dst), "state": state})
        return {"target": target, "mcp": mcp, "settings": settings, "links": links, "prev": prev,
                "guard": guard}

    @staticmethod
    def _as_plan(c: dict) -> dict:
        changes, skipped, warnings = [], [], []
        m = c["mcp"]
        if m["action"]:
            how = "claude mcp add-json" if (c["target"]["scope"] == "user"
                                              and _claude_edits(Path(c["target"]["mcp_file"]))) else "merge"
            changes.append({"file": m["file"], "action": m["action"],
                            "detail": f"mcpServers.{base.SERVER_NAME} ({how})"
                                      + base.WriteGuard.arrow(m["file"], m.get("real", ""))})
        elif m["skipped"]:
            skipped.append({"file": m["file"], "reason": m["skipped"]})
        s = c["settings"]
        if s["changed"]:
            e = s["effects"]
            bits = []
            if e.get("hooks"):
                bits.append("hooks " + ",".join(sorted(e["hooks"])))
            if e.get("allow_added"):
                bits.append(f"allow +{len(e['allow_added'])} read-only tools")
            changes.append({"file": s["file"], "action": "update",
                            "detail": ("; ".join(bits) or "repoint") + base.WriteGuard.arrow(s["file"], s.get("real", ""))})
        if s["skipped"]:
            skipped.append({"file": s["file"], "reason": s["skipped"]})
        for n in s["notes"]:
            skipped.append({"file": s["file"], "reason": n})
        for ln in c["links"]:
            if ln["state"] == "link":
                changes.append({"file": ln["dst"], "action": "link", "detail": f"skill → {ln['src']}"})
            elif ln["state"]:
                skipped.append({"file": ln["dst"], "reason": ln["state"]})
        return {"changes": changes, "skipped": skipped, "warnings": warnings}

    def plan(self, opts) -> dict:
        target = _target(opts)
        c = self._compute(target, _selection(opts), takeover=bool(_opt(opts, "takeover", False)),
                          repoint_only=bool(_opt(opts, "repoint_only", False)),
                          auto=_guard_auto(opts))  # preview = the real run (N-2)
        plan = self._as_plan(c)
        for r in (c["mcp"]["refuse"], c["settings"]["refuse"]):
            if r:
                plan["warnings"].append(r)
        if target["scope"] == "user" and config_dir_problem():
            plan["warnings"].append(config_dir_problem())
        plan["target"] = target["key"]
        return plan

    # ---- writing

    def _claude(self, *args: str) -> tuple[int, str]:
        exe = _claude_exe()
        try:
            r = subprocess.run([exe, *args], capture_output=True, text=True, timeout=_CLAUDE_TIMEOUT_S, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            return 1, str(exc)
        # Only the exit code and a short tail: never relay Claude's config output.
        return r.returncode, ((r.stderr or r.stdout or "").strip().splitlines() or [""])[-1][:200]

    def _write_mcp(self, target: dict, m: dict, graph: str, backup: fsutil.Backup) -> bool:
        if not m["action"]:
            return False
        path = Path(target["mcp_file"])
        if m.get("real") and os.path.realpath(path) != m["real"]:  # the guard checked another file
            raise base.AdapterError(f"{path} changed while planning — re-run")
        if target["scope"] == "user" and path.name == ".config.json" and not os.path.exists(path):
            # Deleted after the plan: writing would create the stub S12-1 rules
            # out.
            raise base.AdapterError(f"{path} was removed while planning — re-run")
        text, doc, err = _read(path)
        if err:
            raise base.AdapterError(f"{path}: {err}")
        if path.exists():
            if target["scope"] == "user":
                backup.save_subtree(path, doc, ["mcpServers"])
            else:
                backup.save(path)
        previous = (doc.get("mcpServers") or {}).get(base.SERVER_NAME) \
            if isinstance(doc.get("mcpServers"), dict) else None
        want = _merged_entry(previous, _desired_entry(graph), recorded=m.get("owner") == "launcher",
                             project=target["scope"] == "project")
        if target["scope"] == "user" and _claude_edits(path):
            removed = False
            if previous is not None:
                rc, tail = self._claude("mcp", "remove", "--scope", "user", base.SERVER_NAME)
                if rc != 0:
                    raise base.AdapterError(f"`claude mcp remove` failed: {tail}")
                removed = True
            rc, tail = self._claude("mcp", "add-json", "--scope", "user", base.SERVER_NAME,
                                    json.dumps(want, separators=(",", ":")))
            if rc != 0:
                msg = f"`claude mcp add-json` failed: {tail}"
                if removed:
                    # remove + add-json is not atomic: put the entry read under
                    # the lock back with the locked direct edit.
                    msg += "; " + self._restore_mcp_entry(path, previous)
                raise base.AdapterError(msg)
            _t, after, _e = _read(path)
            got = ((after or {}).get("mcpServers") or {}).get(base.SERVER_NAME)
            if not (isinstance(got, dict) and base.is_our_launcher_entry(got)):
                msg = f"claude did not record the {base.SERVER_NAME} server in {path}"
                if removed:
                    # As when add-json fails: the remove already ran, so put
                    # the entry read under the lock back.
                    msg += "; " + self._restore_mcp_entry(path, previous)
                raise base.AdapterError(msg)
            return True
        servers = doc.get("mcpServers")
        if servers is None:
            doc["mcpServers"] = servers = {}
        servers[base.SERVER_NAME] = want
        fsutil.atomic_write_text(path, _dump(doc, text), own=False)
        return True

    @staticmethod
    def _restore_mcp_entry(path: Path, previous) -> str:
        """Write *previous* back as the ``neptune-memory`` entry of *path*
        (the caller holds the lock). Returns the sentence for the error."""
        text, doc, err = _read(path)
        if err or doc is None:
            return f"the previous {base.SERVER_NAME} entry could NOT be restored ({err or 'unreadable'})"
        servers = doc.get("mcpServers")
        if not isinstance(servers, dict):
            doc["mcpServers"] = servers = {}
        servers[base.SERVER_NAME] = previous
        try:
            fsutil.atomic_write_text(path, _dump(doc, text), own=False)
        except OSError as exc:
            return f"the previous {base.SERVER_NAME} entry could NOT be restored ({exc.strerror or exc})"
        return f"the previous {base.SERVER_NAME} entry was restored in {path}"

    def _apply(self, target: dict, sel: dict, *, takeover: bool = False, repoint_only: bool = False,
               declined=(), auto: bool = False) -> dict:
        backup = fsutil.Backup(NAME)
        written, warnings = [], []
        with fsutil.locked(Path(target["mcp_file"]), Path(target["settings"])):
            c = self._compute(target, sel, takeover=takeover, repoint_only=repoint_only, declined=declined,
                              auto=auto)
            for r in (c["mcp"]["refuse"], c["settings"]["refuse"]):
                if r:
                    raise base.AdapterError(r)
            if self._write_mcp(target, c["mcp"], sel["graph"], backup):
                written.append(target["mcp_file"])
                if not repoint_only:
                    # Record at once: a later step failing must not leave an
                    # entry that uninstall does not know it may remove.
                    self._record(target, sel, dict(c, settings={"effects": {}}, links=[]), "", [])
                # `claude` itself rewrites settings.json on start (measured: the ASBX
                # build merges its managed keys), so plan the settings edit afresh.
                prev = (registry.harness_record(NAME).get("targets") or {}).get(target["key"]) or {}
                c["settings"] = _guarded(c["guard"], _plan_settings(target, sel, prev, repoint_only=repoint_only))
                if c["settings"]["refuse"]:
                    raise base.AdapterError(c["settings"]["refuse"])
            s = c["settings"]
            settings_backup = ""
            if s["changed"]:
                path = Path(s["file"])
                text, _doc, err = _read(path)
                if err or text != s["text"] or (s.get("real") and os.path.realpath(path) != s["real"]):
                    raise base.AdapterError(f"{path} changed while planning — re-run")
                dest = backup.save(path) if path.exists() else None
                settings_backup = str(dest) if dest else ""
                fsutil.atomic_write_text(path, s["new_text"], own=False)
                written.append(str(path))
        links = []
        for ln in c["links"]:
            if ln["state"] == "link":
                dst = Path(ln["dst"])
                why = c["guard"].check(dst, link=True)[1]  # re-check at write time
                if why:
                    warnings.append(f"{dst}: {why}")
                    continue
                try:
                    # Links are made after the lock is released, so a racing
                    # auto-refresh/daemon tick can link it first. Our own link
                    # there is success, recorded as not made by this run
                    # (_record keeps an earlier run's "created"); anything else
                    # there is still reported and left alone, as kiro-cli's are.
                    made = base.make_link(ln["src"], dst)
                    links.append({"dst": ln["dst"], "src": ln["src"], "created": made})
                except OSError as exc:
                    warnings.append(f"cannot link {dst}: {exc.strerror or exc}")
        plan = self._as_plan(c)
        if not repoint_only:
            self._record(target, sel, c, settings_backup, links)
        return {"ok": True, "changes": plan["changes"], "skipped": plan["skipped"],
                "warnings": plan["warnings"] + warnings, "written": written,
                "backup": str(backup.run_dir) if written else ""}

    def _record(self, target, sel, c, settings_backup, links) -> None:
        # One locked read-modify-write on the record as it is on disk now: a
        # target another process recorded since our plan must survive.
        def _merge(rec: dict) -> dict:
            targets = rec.get("targets") if isinstance(rec.get("targets"), dict) else {}
            prev = dict(targets.get(target["key"]) or {})
            new = dict(prev)
            new.update({k: target[k] for k in ("scope", "project", "mcp_file", "settings", "skills")})
            new["selection"] = sel
            m_eff = c["mcp"]["effects"]
            if m_eff.get("mcp") and not prev.get("mcp"):
                new["mcp"] = m_eff["mcp"]
                new["created_mcp_key"] = bool(m_eff.get("created_mcp_key"))
            if isinstance(m_eff.get("mcp_prior"), dict) and not isinstance(prev.get("mcp_prior"), dict):
                # The first entry we took over is the user's; a later takeover
                # replaces only what came after it.
                new["mcp_prior"] = m_eff["mcp_prior"]
            s_eff = c["settings"]["effects"]
            hooks = dict(prev.get("hooks") or {})
            hooks.update(s_eff.get("hooks") or {})
            if hooks:
                new["hooks"] = hooks
            for k in ("created_hooks_key", "upgraded_hooks_list", "created_permissions_key", "created_allow_key"):
                if s_eff.get(k):
                    new[k] = True
            events = sorted(set(prev.get("created_events") or []) | set(s_eff.get("created_events") or []))
            if events:
                new["created_events"] = events
            allow = sorted(set(prev.get("allow_added") or []) | set(s_eff.get("allow_added") or []))
            if allow:
                new["allow_added"] = allow
            if settings_backup and not prev.get("settings_backup"):
                new["settings_backup"] = settings_backup
            old_links = {ln["dst"]: ln for ln in prev.get("links") or [] if isinstance(ln, dict)}
            for ln in links:
                # Keep "created" from an earlier run: a link we made is still ours to remove.
                if ln["dst"] in old_links and old_links[ln["dst"]].get("created"):
                    ln = dict(ln, created=True)
                old_links[ln["dst"]] = ln
            new["links"] = list(old_links.values())
            new["declined_links"] = sorted(set(prev.get("declined_links") or [])
                                           - {ln["dst"] for ln in links if ln.get("created")})
            # Symlinked config files and the realpath they had when an
            # interactive run wrote them: unattended runs follow only these.
            guard = c.get("guard")
            new["symlinks"] = guard.record() if guard else dict(prev.get("symlinks") or {})
            targets[target["key"]] = new
            rec["targets"] = targets
            return rec

        registry.update_harness(NAME, _merge)

    def install(self, opts) -> dict:
        base.require_graph(NAME, _opt(opts, "graph", "") or "")
        target = _target(opts)
        if target["scope"] == "user" and config_dir_problem():
            raise base.AdapterError(config_dir_problem())
        prev = (registry.harness_record(NAME).get("targets") or {}).get(target["key"]) or {}
        now = _read_elsewhere(prev)
        if now:
            # Moving the entry would leave ours in the old file and carry its
            # effects over to the new one: reverse it first.
            raise base.AdapterError(_moved_note(prev, now))
        sel = _selection(opts)
        takeover = bool(_opt(opts, "takeover", False))
        auto = _guard_auto(opts)  # unattended runs only (S-1 write guard; setup consented)
        c = self._compute(target, sel, takeover=takeover, auto=auto)
        for r in (c["mcp"]["refuse"], c["settings"]["refuse"]):
            if r:
                raise base.AdapterError(r)
        plan = self._as_plan(c)
        if _opt(opts, "dry_run", False):
            base.print_plan(plan)
            return {"ok": True, "dry_run": True, **plan, "backup": ""}
        if not _confirm(plan, opts, "bind Claude Code"):
            return {"ok": False, "cancelled": True, **plan, "backup": ""}
        return self._apply(target, sel, takeover=takeover, auto=auto)

    def _targets(self, opts) -> list:
        rec = registry.harness_record(NAME)
        targets = rec.get("targets") or {}
        project = _opt(opts, "project", "") or ""
        wanted = f"project:{os.path.abspath(os.path.expanduser(project))}" if project else None
        return [(k, t) for k, t in sorted(targets.items()) if not wanted or k == wanted]

    def refresh(self, opts) -> dict:
        repoint = bool(_opt(opts, "repoint_only", False))
        result = {"ok": True, "changes": [], "skipped": [], "warnings": [], "written": [], "backup": ""}
        todo = self._targets(opts)
        if not todo:
            result["warnings"].append("claude-code is not bound — run `neptune-memory harness install claude-code`")
            return result
        # The write guard's view, as for install: no terminal is unattended too
        # (refresh bypassed it).
        auto = _guard_auto(opts)
        for key, t in todo:
            target = {"key": key, **{k: t.get(k, "") for k in ("scope", "project", "mcp_file", "settings", "skills")}}
            now = _read_elsewhere(t)
            if now:
                result["warnings"].append(_moved_note(t, now))
            declined = ()
            if _opt(opts, "auto", False) and not repoint:
                t, gone, state = self._honor_hand_removals(key, t, into=result)
                result["warnings"] += gone
                if state != "keep":
                    continue  # skip: unknown this tick; dropped/forgotten: the user removed us here
                declined = t.get("declined_links") or ()
                # Repoint our remaining entries even where re-adding is now off.
                r = self._apply(target, dict(_selection(None), **(t.get("selection") or {})), repoint_only=True,
                                auto=auto)
                for k in ("changes", "written"):
                    result[k] += r.get(k) or []
                result["backup"] = r.get("backup") or result["backup"]
            sel = _selection(None)
            sel.update(t.get("selection") or {})
            if not repoint:
                plan = self._as_plan(self._compute(target, sel, declined=declined, auto=auto))
                if not _confirm(plan, opts, "refresh Claude Code"):
                    result["ok"] = False
                    continue
            r = self._apply(target, sel, repoint_only=repoint, declined=declined, auto=auto)
            for k in ("changes", "skipped", "warnings", "written"):
                result[k] += r.get(k) or []
            result["backup"] = r.get("backup") or result["backup"]
        return result

    def _honor_hand_removals(self, key: str, t: dict, into: dict | None = None) -> tuple[dict, list, str]:
        """Auto refresh: never recreate a recorded effect the user removed by hand.

        Per target (``user``, ``project:<dir>``):

        * its MCP file missing or unreadable: unknown (a branch switch or
          ``git clean`` removes a project's ``.mcp.json``) — neither honored as
          a removal nor re-added this tick (state ``skip``); the same for its
          settings file when we recorded hooks or allow entries in it;
        * our MCP entry gone from a readable file (e.g. ``claude mcp remove``):
          the user unregistered NeptuneMemory there — that target's hooks and
          links are removed too (record-driven, ownership re-verified) and the
          target is forgotten (``dropped``); when it was the last target the
          harness is forgotten, which records the opt-out (``forgotten``). What
          cannot be reversed stays recorded, so ``uninstall`` can finish it
          (``skip``). Other targets are never touched;
        * our hook for an event gone: hooks are no longer added (selection
          ``no_hooks``);
        * one of our allow entries gone: allow entries are no longer added;
        * one of our skill links gone: that link is declined.

        @param into a refresh result: the files reverted for a hand-removed MCP
            entry are added to its ``changes``/``written`` and its ``backup`` is
            set to that reversal's backup dir, so the user can see and recover
            what was changed
        @returns (new target record, warnings, state) — state ``keep`` means
        refresh this target as usual.
        """
        warnings = []
        if t.get("mcp"):
            mcp_file = Path(t.get("mcp_file", ""))
            if not mcp_file.is_file():
                warnings.append(f"{mcp_file} is missing — {key} is left as recorded until it is back")
                return t, warnings, "skip"
            _text, doc, err = _read(mcp_file)
            if err:
                warnings.append(f"{key}: {err} — left as recorded")
                return t, warnings, "skip"
            servers = doc.get("mcpServers")
            if not (isinstance(servers, dict) and base.SERVER_NAME in servers):
                res = {"ok": True, "changes": [], "skipped": [], "warnings": [], "written": [], "backup": ""}
                backup = fsutil.Backup(NAME + "-uninstall")
                self._uninstall_target(key, t, backup, res)
                warnings += res["warnings"]
                if into is not None:
                    # Report what was actually reverted, and where it was backed up.
                    into["changes"] += res["changes"]
                    into["written"] += res["written"]
                    if res["written"]:
                        into["backup"] = str(backup.run_dir)
                if res["skipped"]:
                    def _keep(data, _key=key):
                        tg = ((data["harnesses"].get(NAME) or {}).get("targets") or {}).get(_key)
                        if isinstance(tg, dict):
                            tg["mcp"] = ""
                            tg.setdefault("selection", {})["no_mcp"] = True
                    registry.mutate(_keep)
                    warnings.append(f"{base.SERVER_NAME} was removed from {mcp_file} by hand; "
                                    f"{len(res['skipped'])} of its other entries could not be removed and stay "
                                    "recorded (fix the file, then `neptune-memory harness uninstall claude-code`)")
                    return t, warnings, "skip"
                left = self._drop_target(key)
                if not left:
                    registry.forget_harness(NAME)
                warnings.append(f"{base.SERVER_NAME} was removed from {mcp_file} by hand; that target's hooks "
                                "and skill links were removed too and it will not be re-added"
                                + ("" if left else " (neptune-memory harness install claude-code)"))
                return t, warnings, "dropped" if left else "forgotten"
        settings = Path(t.get("settings", ""))
        if (t.get("hooks") or t.get("allow_added")) and not settings.is_file():
            # A missing settings file is unknown, exactly like a missing MCP
            # file (a gitignored .claude/settings.json vanishes with a branch
            # switch): never "every hook was removed by hand", which would set
            # no_hooks for good. Only checked when we recorded
            # something in it - otherwise its absence says nothing.
            warnings.append(f"{settings} is missing — {key} is left as recorded until it is back")
            return t, warnings, "skip"
        _text, sdoc, err = _read(settings)
        if err:
            # Unknown, like an unreadable MCP file: neither a removal nor
            # refreshed this tick.
            warnings.append(f"{key}: {err} — left as recorded")
            return t, warnings, "skip"
        hooks = sdoc.get("hooks") if isinstance(sdoc.get("hooks"), dict) else {}
        hooks_gone = [ev for ev in (t.get("hooks") or {})
                      if not (isinstance(hooks.get(ev), list) and _our_hook_items(hooks[ev], recorded=True))]
        perms = sdoc.get("permissions") if isinstance(sdoc.get("permissions"), dict) else {}
        allow = perms.get("allow") if isinstance(perms.get("allow"), list) else []
        allow_gone = [a for a in t.get("allow_added") or [] if a not in allow]
        links_gone = [ln["dst"] for ln in t.get("links") or []
                      if ln.get("created") and not Path(ln.get("dst", "")).exists()
                      and not Path(ln.get("dst", "")).is_symlink()]
        if hooks_gone:
            warnings.append(f"{t.get('settings')}: our {', '.join(hooks_gone)} hook was removed by hand — "
                            "hooks are no longer added automatically")
        if allow_gone:
            warnings.append(f"{t.get('settings')}: {len(allow_gone)} read-tool allow entries were removed by "
                            "hand — not re-added")
        for dst in links_gone:
            warnings.append(f"{dst}: our link was removed by hand — not re-added")
        if not (hooks_gone or allow_gone or links_gone):
            return t, warnings, "keep"

        def _apply(data):
            tg = ((data["harnesses"].get(NAME) or {}).get("targets") or {}).get(key)
            if not isinstance(tg, dict):
                return t
            sel = tg.setdefault("selection", {})
            if hooks_gone:
                h = {ev: v for ev, v in (tg.get("hooks") or {}).items() if ev not in hooks_gone}
                if h:
                    tg["hooks"] = h
                else:
                    tg.pop("hooks", None)
                sel["no_hooks"] = True
            if allow_gone:
                tg["allow_added"] = [a for a in tg.get("allow_added") or [] if a not in allow_gone]
                sel["allow_read_tools"] = False
            if links_gone:
                tg["links"] = [ln for ln in tg.get("links") or [] if ln.get("dst") not in links_gone]
                tg["declined_links"] = sorted(set(tg.get("declined_links") or []) | set(links_gone))
            return copy.deepcopy(tg)

        return registry.mutate(_apply), warnings, "keep"

    @staticmethod
    def _drop_target(key: str) -> bool:
        """Forget one target's record. @returns True if other targets remain."""
        def _forget(data):
            h = data["harnesses"].get(NAME) or {}
            tg = h.get("targets") or {}
            tg.pop(key, None)
            h["targets"] = tg
            return bool(tg)

        return bool(registry.mutate(_forget))

    def uninstall(self, opts) -> dict:
        result = {"ok": True, "changes": [], "skipped": [], "warnings": [], "written": [], "backup": ""}
        todo = self._targets(opts)
        if not todo:
            result["warnings"].append("claude-code is not bound — nothing to remove")
            return result
        preview = {"changes": [], "skipped": [], "warnings": []}
        for _key, t in todo:
            if t.get("mcp"):
                preview["changes"].append({"file": t.get("mcp_file", ""), "action": "remove",
                                           "detail": f"mcpServers.{base.SERVER_NAME} (if still ours)"})
            u = _unplan_settings(Path(t.get("settings", "")), t)
            if u["changed"]:
                preview["changes"].append({"file": u["file"], "action": "revert", "detail": "hooks / allow entries"})
            for ln in t.get("links") or []:
                if ln.get("created") and Path(ln.get("dst", "")).is_symlink():
                    preview["changes"].append({"file": ln["dst"], "action": "unlink", "detail": "skill"})
        if not _confirm(preview, opts, "unbind Claude Code"):
            return {"ok": False, "cancelled": True, **preview, "backup": ""}
        backup = fsutil.Backup(NAME + "-uninstall")
        kept = []
        for key, t in todo:
            before = len(result["skipped"])
            self._uninstall_target(key, t, backup, result)
            if len(result["skipped"]) > before:
                # Something could not be reversed: the target stays recorded (every
                # reversal step is idempotent and ownership-verified, so a re-run
                # finishes it) — never an orphaned hook.
                kept.append(key)
                continue
            if not self._drop_target(key):
                # Nothing of ours left: forget the harness, which also records the
                # user's opt-out so auto-bind does not put it back.
                registry.forget_harness(NAME)
        if kept:
            result["ok"] = False
            result["warnings"].append(f"{', '.join(kept)}: some entries could not be removed and stay recorded "
                                      "— fix the files listed as skipped and re-run "
                                      "`neptune-memory harness uninstall claude-code`")
        # `changes` lists what was actually reversed (_uninstall_target appends
        # each step it completes), never the preview: a kept target's planned
        # removals did not happen.
        result["backup"] = str(backup.run_dir) if result["written"] else ""
        return result

    def _uninstall_target(self, key: str, t: dict, backup: fsutil.Backup, result: dict) -> None:
        """Reverse one target's recorded effects (ownership re-verified per item).
        Does not touch the registry record."""
        mcp_file, settings = Path(t.get("mcp_file", "")), Path(t.get("settings", ""))
        with fsutil.locked(mcp_file, settings):
            if t.get("mcp"):
                self._remove_mcp(t, mcp_file, backup, result)
            u = _unplan_settings(settings, t)
            if u["skipped"]:
                result["skipped"].append({"file": u["file"], "reason": u["skipped"]})
            elif u["changed"]:
                try:
                    backup.save(settings)
                    fsutil.atomic_write_text(settings, u["new_text"], own=False)
                except OSError as exc:
                    # Never a traceback (the kiro-cli contract): a skip, so the
                    # target stays recorded and a re-run finishes it, and the
                    # remaining steps and targets still run.
                    result["skipped"].append({"file": str(settings),
                                              "reason": f"cannot write: {exc.strerror or exc}"})
                else:
                    result["written"].append(str(settings))
                    result["changes"].append({"file": str(settings), "action": "revert",
                                              "detail": "hooks / allow entries"})
        for ln in t.get("links") or []:
            dst = Path(ln.get("dst", ""))
            # One link that cannot be read or removed (a race, permissions) must
            # not abort before the registry is updated: like kiro-cli it stays
            # recorded (here, a skip keeps the target) and the rest still runs
            #.
            try:
                if ln.get("created") and dst.is_symlink() and os.readlink(dst) == ln.get("src"):
                    dst.unlink()
                    result["written"].append(str(dst))
                    result["changes"].append({"file": str(dst), "action": "unlink", "detail": "skill"})
            except OSError as exc:
                result["skipped"].append({"file": str(dst), "reason": f"cannot remove our link: "
                                                                      f"{exc.strerror or exc} — left recorded"})

    def _remove_mcp(self, t: dict, path: Path, backup: fsutil.Backup, result: dict) -> None:
        text, doc, err = _read(path)
        if err:
            result["skipped"].append({"file": str(path), "reason": err})
            return
        servers = doc.get("mcpServers")
        entry = servers.get(base.SERVER_NAME) if isinstance(servers, dict) else None
        if entry is None:
            return
        if not base.is_ours_recorded(entry, bool(t.get("mcp"))):
            result["skipped"].append({"file": str(path), "reason": f"mcp entry now owned by "
                                                                    f"{base.mcp_entry_owner(entry)} — left alone"})
            return
        try:
            if t.get("scope") == "user":
                backup.save_subtree(path, doc, ["mcpServers"])
            else:
                backup.save(path)
        except OSError as exc:
            result["skipped"].append({"file": str(path), "reason": f"cannot back up: {exc.strerror or exc}"})
            return
        prior = t.get("mcp_prior") if isinstance(t.get("mcp_prior"), dict) else None
        if prior is not None and base.is_ours_recorded(prior, True):
            prior = None  # a launcher entry (maybe a moved checkout's) is never put back, as in kiro-cli
        if prior is not None:
            # A takeover: put the user's original entry back instead of
            # deleting it. A locked direct edit of the
            # file we verified, as _restore_mcp_entry does.
            servers[base.SERVER_NAME] = prior
            try:
                fsutil.atomic_write_text(path, _dump(doc, text), own=False)
            except OSError as exc:
                result["skipped"].append({"file": str(path), "reason": f"cannot write: {exc.strerror or exc}"})
                return
            result["written"].append(str(path))
            result["changes"].append({"file": str(path), "action": "restore",
                                      "detail": f"mcpServers.{base.SERVER_NAME} (the entry --takeover replaced)"})
            return
        if t.get("scope") == "user" and _claude_edits(path):
            rc, tail = self._claude("mcp", "remove", "--scope", "user", base.SERVER_NAME)
            if rc != 0:
                # A skip, not just a warning: the target stays recorded, so the
                # entry is never orphaned and a re-run finishes the job.
                result["skipped"].append({"file": str(path), "reason": f"`claude mcp remove` failed: {tail}"})
                return
            # Verified like _write_mcp verifies add-json: a 0 exit that left our
            # entry (another claude version, another config file) is not a removal.
            _t, after, err = _read(path)
            got = ((after or {}).get("mcpServers") or {}).get(base.SERVER_NAME) \
                if isinstance((after or {}).get("mcpServers"), dict) else None
            if err or (isinstance(got, dict) and base.is_our_launcher_entry(got)):
                result["skipped"].append({"file": str(path), "reason": err or (
                    f"`claude mcp remove` exited 0 but mcpServers.{base.SERVER_NAME} is still in the file")})
                return
        else:
            del servers[base.SERVER_NAME]
            if not servers and t.get("created_mcp_key"):
                del doc["mcpServers"]
            try:
                fsutil.atomic_write_text(path, _dump(doc, text), own=False)
            except OSError as exc:
                # A read-only dir or ENOSPC is a skip, not a traceback: the
                # target stays recorded for a re-run.
                result["skipped"].append({"file": str(path), "reason": f"cannot write: {exc.strerror or exc}"})
                return
        result["written"].append(str(path))
        result["changes"].append({"file": str(path), "action": "remove", "detail": f"mcpServers.{base.SERVER_NAME}"})

    # ---- reporting

    def _mcp_state(self, mcp_file: Path) -> dict:
        _t, doc, err = _read(mcp_file)
        if err:
            return {"file": str(mcp_file), "registered": False, "owner": "", "error": err}
        entry = (doc.get("mcpServers") or {}).get(base.SERVER_NAME) if isinstance(doc.get("mcpServers"), dict) else None
        st = {"file": str(mcp_file), "registered": entry is not None,
              "owner": base.mcp_entry_owner(entry) if entry is not None else "", "stale": False}
        if entry is not None and st["owner"] == "foreign" and base.launcher_gone(entry):
            st["owner"] = "launcher"  # reported as a stale binding (a moved checkout)
        if entry is not None and st["owner"] == "launcher":
            try:
                mine = os.path.realpath(base.launcher_path())
            except base.AdapterError:
                mine = ""
            cmd = entry.get("command") or ""
            st["stale"] = not os.path.exists(cmd) or bool(mine and os.path.realpath(cmd) != mine)
        return st

    def _settings_state(self, settings: Path) -> dict:
        _t, doc, err = _read(settings)
        if err:
            return {"file": str(settings), "hooks": [], "allow": 0, "error": err}
        hooks = doc.get("hooks") if isinstance(doc.get("hooks"), dict) else {}
        present = [ev for ev in EVENTS if isinstance(hooks.get(ev), list) and _our_hook_items(hooks[ev])]
        perms = doc.get("permissions") if isinstance(doc.get("permissions"), dict) else {}
        allow = perms.get("allow") if isinstance(perms.get("allow"), list) else []
        prefix = f"mcp__{base.SERVER_NAME}__"
        return {"file": str(settings), "hooks": present,
                "allow": sum(1 for a in allow if isinstance(a, str) and a.startswith(prefix))}

    def status(self) -> dict:
        rec = registry.harness_record(NAME)
        targets = {"user": {"mcp_file": str(user_config_file()), "settings": str(user_settings_file())}}
        for k, t in (rec.get("targets") or {}).items():
            targets[k] = {"mcp_file": t.get("mcp_file", ""), "settings": t.get("settings", "")}
        problem = config_dir_problem()
        out = {}
        parts = []
        for k, t in targets.items():
            if k == "user" and problem and "user" not in (rec.get("targets") or {}):
                # Not recorded and Claude's file is unknown: report why rather
                # than reading the "~"-expanded path.
                out[k] = {"mcp": {"file": "", "registered": False, "owner": "", "error": problem},
                          "settings": {"file": "", "hooks": [], "allow": 0}}
                parts.append(f"{k}: {problem}")
                continue
            m = self._mcp_state(Path(t["mcp_file"]))
            s = self._settings_state(Path(t["settings"]))
            out[k] = {"mcp": m, "settings": s}
            parts.append(f"{k}: mcp " + (f"registered (owner {m['owner']})" if m["registered"] else "not registered")
                         + f", hooks {','.join(s['hooks']) or 'none'}, {s['allow']} read-tool allow entries")
        bound = any(v["mcp"]["registered"] and v["mcp"]["owner"] == "launcher" for v in out.values()) \
            or bool(rec.get("targets"))
        return {"bound": bound, "summary": "; ".join(parts), "targets": out, "config_dir_problem": problem}

    def doctor(self) -> list:
        sec = f"harness:{NAME}"
        rows = []
        exe = _claude_exe()
        ver = _claude_version(exe)
        rows.append(output.check("claude", output.OK if exe else output.SKIP,
                                 f"{ver or 'version unknown'} at {exe}" if exe else "not installed", section=sec))
        try:
            base.launcher_path()
            rows.append(output.check("launcher", output.OK, "bin/neptune-memory present", section=sec))
        except base.AdapterError as exc:
            rows.append(output.check("launcher", output.ERROR, str(exc), "run `neptune-memory setup`", section=sec))
        st = self.status()
        if st.get("config_dir_problem"):
            rows.append(output.check("CLAUDE_CONFIG_DIR", output.WARN, st["config_dir_problem"],
                                     "unset CLAUDE_CONFIG_DIR or export an absolute path", section=sec))
        for k, t in (registry.harness_record(NAME).get("targets") or {}).items():
            now = _read_elsewhere(t) if isinstance(t, dict) else ""
            if now:
                rows.append(output.check(f"{k} MCP config", output.WARN,
                                         f"Claude Code reads {now}, not {t.get('mcp_file')}",
                                         "neptune-memory harness uninstall claude-code, then install again",
                                         section=sec))
        for k, v in st["targets"].items():
            m, s = v["mcp"], v["settings"]
            if m.get("error"):
                rows.append(output.check(f"{k} MCP config", output.WARN, m["error"], section=sec))
            elif not m["registered"]:
                rows.append(output.check(f"{k} MCP server", output.SKIP, "not registered",
                                         "neptune-memory harness install claude-code", section=sec))
            elif m["owner"] != "launcher":
                rows.append(output.check(f"{k} MCP server", output.WARN, f"bound-by:{m['owner']}",
                                         "neptune-memory harness install claude-code --takeover", section=sec))
            elif m["stale"]:
                rows.append(output.check(f"{k} MCP server", output.WARN, "points at another or a missing launcher",
                                         "neptune-memory harness refresh claude-code --repoint-only", section=sec))
            else:
                rows.append(output.check(f"{k} MCP server", output.OK, "registered", section=sec))
            if s.get("error"):
                rows.append(output.check(f"{k} settings", output.WARN, s["error"], section=sec))
            elif m["registered"] and m["owner"] == "launcher":
                # A target recorded with --no-hooks has no hooks on purpose, and
                # refresh reloads that selection, so "refresh" would never add
                # them: OK, not WARN. .get throughout - the
                # synthetic "user" key may not be a recorded target.
                rsel = ((registry.harness_record(NAME).get("targets") or {}).get(k) or {}).get("selection") or {}
                full = len(s["hooks"]) == len(EVENTS)
                if rsel.get("no_hooks") and not s["hooks"]:
                    rows.append(output.check(f"{k} hooks", output.OK, "none (installed with --no-hooks)",
                                             section=sec))
                else:
                    rows.append(output.check(f"{k} hooks", output.OK if full else output.WARN,
                                             ",".join(s["hooks"]) or "none",
                                             "" if full else "neptune-memory harness refresh claude-code",
                                             section=sec))
        if os.environ.get("NEPTUNE_GRAPH_ID", "").strip():
            rows.append(output.check("NEPTUNE_GRAPH_ID", output.WARN,
                                     "exported, but harness bindings ignore it (they use the registry)",
                                     "neptune-memory graph import", section=sec))
        return rows


ADAPTER = ClaudeCodeAdapter()
