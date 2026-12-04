# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""kiro-cli adapter: latch the launch contract into kiro-cli agent configs.

Every agent JSON in the target agents dir (``~/.kiro/agents`` or, with
``--project DIR``, ``DIR/.kiro/agents``) gets — unless opted out:

* ``mcpServers["neptune-memory"]`` = ``<launcher> mcp serve --harness kiro-cli
  --agent <stem>`` with the credential-sandbox ``${VAR}`` pass-through env;
* ``userPromptSubmit`` / ``stop`` / ``preToolUse`` / ``postToolUse`` hooks =
  ``<launcher> hook prompt|stop|tool-pre|tool-post --harness kiro-cli --agent
  <stem>``, in whichever hook format the file already uses (kiro-cli and
  agent package managers re-render configs into the array form).

Latching every agent is safe because the hooks act only in a directory with a
trusted binding (D-gate) and the MCP server resolves its graph when it spawns.

Ownership (D-own) is checked on every write and again before every removal:
an entry written by the KiroCrew app (``nm-kirocrew-mcp-shim``), by
``bin/setup`` (``…/bin/mcp-server``) or by anyone else is never touched, and an
agent that already carries bin/setup's script hooks gets no second pair. When
the KiroCrew app is enabled it owns MCP latching (its rewire would contend
with ours), so no MCP entry is added unless ``--force-mcp`` (D-kcdefer).

Nothing is ever added to ``allowedTools``: graph writes keep prompting.

Every install records exactly what it changed (control.json
``harnesses["kiro-cli"]["targets"][<agents dir>]``) so ``uninstall`` reverses
only that and ``refresh`` re-applies the same selection (latching agents
created since).

@module neptune_memory.control.adapters.kiro_cli
"""

from __future__ import annotations

import copy
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from .. import envbuild, fsutil, output, paths, registry
from . import base

NAME = "kiro-cli"
TOOL_REF = "@" + base.SERVER_NAME

#: kiro-cli hook events → the launch-contract event they map to. The tool
#: events carry tool-call capture and token tracking (launch.EVENT_SCRIPTS),
#: as bin/setup's agents do.
EVENTS = {"userPromptSubmit": "prompt", "stop": "stop",
          "preToolUse": "tool-pre", "postToolUse": "tool-post"}
#: The events whose hooks record tool calls; an agent bound before they were
#: added gets them on the next `harness refresh` (doctor says so).
TOOL_EVENTS = ("preToolUse", "postToolUse")

#: Hook budgets (object form in ms, array form in s) — the child budget in
#: launch.py (13 s) sits below these so a slow hook never trips kiro-cli.
HOOK_TIMEOUT_MS = 15000
HOOK_TIMEOUT_S = 15
PROMPT_MAX_OUTPUT = 20000

#: The agent we create when the agents dir has none at all.
CREATED_AGENT = "neptune-memory"

#: Steering docs bin/setup deploys (from the checkout root) — mirrored by link.
STEERING_FILES = ("CRITICAL-THINKING.md", "AWS-CREDENTIALS.md")

_VERSION_RE = re.compile(r"[0-9][0-9A-Za-z.+-]{0,40}")


# ------------------------------------------------------------------- helpers


def _opt(opts, name: str, default=None):
    val = getattr(opts, name, default) if opts is not None else default
    return default if val is None else val


def _kiro_exe() -> str | None:
    """kiro-cli on PATH (a function so tests can stub the binary away)."""
    return shutil.which("kiro-cli")


def _kiro_version(exe: str | None) -> str:
    if not exe:
        return ""
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=15, check=False,
                             stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ""
    tokens = (out.stdout or "").split()
    ver = tokens[-1] if tokens else ""
    return ver if _VERSION_RE.fullmatch(ver) else ""


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _indent_of(text: str):
    """The indent unit of an existing JSON file, so a rewrite keeps its look."""
    for line in (text or "").splitlines()[1:]:
        stripped = line.lstrip(" \t")
        if stripped and len(stripped) < len(line):
            return line[: len(line) - len(stripped)]
    return 2


def _dump(doc: dict, original: str) -> str:
    """Serialize *doc* in the original file's style (indent, final newline)."""
    text = json.dumps(doc, indent=_indent_of(original), ensure_ascii=False)
    if not original or original.endswith("\n"):
        text += "\n"
    return text


def _read_text(path: Path) -> tuple[str, object, str]:
    """(raw text, parsed doc, error). Never raises; an error means: never write."""
    # One open: the doc and its text come from the same bytes, and a FIFO at
    # the path can never block.
    data, text, err = fsutil.read_json_text(path)
    if err:
        return "", None, err
    if data is None:
        return "", None, f"cannot read {path}: missing"
    if not isinstance(data, dict):
        return text, None, f"{path} is not a JSON object"
    return text, data, ""


def _target(opts) -> dict:
    """The kiro tree this run edits: ``~/.kiro`` or ``<project>/.kiro``."""
    project = _opt(opts, "project", "") or ""
    if project:
        root = Path(os.path.abspath(os.path.expanduser(project))) / ".kiro"
        return {"kiro_root": str(root), "agents_dir": str(root / "agents"), "project": True}
    root = paths.home() / ".kiro"
    return {"kiro_root": str(root), "agents_dir": str(root / "agents"), "project": False}


def _selection(opts) -> dict:
    graph = _opt(opts, "graph", "") or ""
    if graph:
        registry.validate_alias(graph)
    return {
        "only": [g for g in (_opt(opts, "only", []) or []) if isinstance(g, str) and g],
        "exclude": [g for g in (_opt(opts, "exclude", []) or []) if isinstance(g, str) and g],
        "no_hooks": bool(_opt(opts, "no_hooks", False)),
        "no_mcp": bool(_opt(opts, "no_mcp", False)),
        "force_mcp": bool(_opt(opts, "force_mcp", False)),
        "steering": bool(_opt(opts, "steering", False)),
        "graph": graph,
    }


# Agents the KiroCrew gateway generates and runs (kirocrew.json, its role
# templates, the 270+ kirocrew-skill-view-* files). They are used only inside
# KiroCrew, where the KiroCrew app binds them and agent-file hooks stand down,
# and KiroCrew regenerates them — latching them would only churn.
KIROCREW_OWNED_GLOBS = ("kirocrew", "kirocrew-*")
#: The marker template generators put in a regenerated agent's description.
MANAGED_MARKER = "DO NOT EDIT MANUALLY"


def kirocrew_owned(stem: str) -> bool:
    return any(fnmatch.fnmatchcase(stem, g) for g in KIROCREW_OWNED_GLOBS)


def template_managed(doc: object) -> bool:
    """An agent whose description says "DO NOT EDIT MANUALLY" is regenerated
    from a template by the tool that manages it."""
    return isinstance(doc, dict) and MANAGED_MARKER in str(doc.get("description") or "")


def _selected(stem: str, sel: dict) -> bool:
    if sel["only"] and not any(fnmatch.fnmatchcase(stem, g) for g in sel["only"]):
        return False
    return not any(fnmatch.fnmatchcase(stem, g) for g in sel["exclude"])


DANGLING_REASON = "the agent file is a symlink whose target is missing; kept recorded"


def _dangling(path: Path) -> bool:
    """A symlink whose target is missing. ``Path.exists`` follows links, so
    such a file reads as gone though our entries may come back with the target
    (an unmounted volume, a moved dotfiles repo, a branch switch)."""
    return path.is_symlink() and not path.exists()


def _agent_files(agents_dir: Path) -> list:
    """``*.json`` agent files (symlinks included, our temp files excluded)."""
    try:
        names = sorted(os.listdir(agents_dir))
    except OSError:
        return []
    return [agents_dir / n for n in names if n.endswith(".json") and not n.startswith(".")]


def _desired_entry(stem: str, graph: str) -> dict:
    env = {k: "${" + k + "}" for k in envbuild.passthrough_env()}
    env.update(base.control_dir_env())
    return {"command": base.launcher_path(), "args": base.mcp_args(NAME, agent=stem, graph=graph),
            "env": env, "disabled": False}


# ---------------------------------------------------------------- hook forms


def _hook_entries(doc: dict):
    """Yield ``(event, container, item, command)`` for every hook in either form."""
    hooks = doc.get("hooks")
    if isinstance(hooks, dict):
        for event, lst in hooks.items():
            if isinstance(lst, list):
                for item in lst:
                    if isinstance(item, dict):
                        yield event, lst, item, item.get("command")
    elif isinstance(hooks, list):
        for item in hooks:
            if isinstance(item, dict):
                action = item.get("action") if isinstance(item.get("action"), dict) else {}
                yield item.get("trigger"), hooks, item, action.get("command") or item.get("command")


def _has_bin_setup_hooks(doc: dict) -> bool:
    return any(base.is_bin_setup_hook_command(cmd) for _e, _c, _i, cmd in _hook_entries(doc))


def _our_hooks(doc: dict, event: str, recorded: bool = False) -> list:
    """Our hook items for *event*; *recorded*: our record names the event, so
    one whose launcher is gone counts too (``base.is_our_hook_command``)."""
    return [item for ev, _c, item, cmd in _hook_entries(doc)
            if ev == event and base.is_our_hook_command(cmd, recorded)]


def _hook_format(doc: dict) -> str:
    hooks = doc.get("hooks")
    if hooks is None or isinstance(hooks, dict):
        return "object"
    if isinstance(hooks, list):
        return "array"
    return "invalid"


def _object_hook(event: str, command: str) -> dict:
    h = {"command": command, "timeout_ms": HOOK_TIMEOUT_MS, "description": base.HOOK_DESCRIPTION}
    if event == "userPromptSubmit":
        h["max_output_size"] = PROMPT_MAX_OUTPUT
    return h


def _array_hook(event: str, command: str) -> dict:
    return {"name": f"neptune-memory-{EVENTS[event]}", "trigger": event,
            "action": {"type": "command", "command": command}, "timeout": HOOK_TIMEOUT_S}


def _set_hook_command(item: dict, command: str) -> None:
    if isinstance(item.get("action"), dict):
        item["action"]["command"] = command
    else:
        item["command"] = command


def _hook_command_of(item: dict):
    if isinstance(item.get("action"), dict):
        return item["action"].get("command")
    return item.get("command")


# --------------------------------------------------------- per-agent planning


def _plan_agent(path: Path, stem: str, sel: dict, defer_mcp: bool, prev: dict | None,
                *, project: bool) -> dict:
    """Compute one agent's new content and effects. Pure (reads only)."""
    res = {"file": str(path), "stem": stem, "changed": False, "skipped": "", "notes": [],
           "effects": {}, "owner": "", "text": "", "new_text": "", "mcp_written": False}
    text, doc, err = _read_text(path)
    if err:
        res["skipped"] = err
        return res
    res["text"] = text
    new = copy.deepcopy(doc)
    eff = {"file": str(path)}
    prev = prev or {}

    # ---- MCP entry
    servers = new.get("mcpServers")
    existing = servers.get(base.SERVER_NAME) if isinstance(servers, dict) else None
    owner = base.mcp_entry_owner(existing) if existing is not None else ""
    if owner == "foreign" and base.is_ours_recorded(existing, bool(prev.get("mcp"))):
        owner = "launcher"  # ours by our record; its launcher is gone (the checkout moved)
    res["owner"] = owner or "none"
    write_mcp = False
    if sel["no_mcp"]:
        res["notes"].append("mcp: --no-mcp")
    elif servers is not None and not isinstance(servers, dict):
        res["notes"].append("mcp: mcpServers is not an object — left alone")
    elif existing is not None and owner != "launcher":
        res["notes"].append(f"mcp: bound-by:{owner}")
    elif existing is None and defer_mcp:
        res["notes"].append("mcp: deferred to the KiroCrew app (pass --force-mcp to add it anyway)")
    else:
        write_mcp = True
    if write_mcp:
        want = _desired_entry(stem, sel["graph"])
        if servers is None:
            new["mcpServers"] = servers = {}
            eff["created_mcp_key"] = True
        # Rebuilt from the desired entry: in a project agent file (one a
        # repository can write) only `disabled` survives, so a planted entry
        # keeps neither BASH_ENV/LD_PRELOAD/autoApprove nor
        # AWS_ACCESS_KEY_ID; in a user file the user's accepted env keys and
        # `timeout` stay too.
        merged, dropped = base.rebuild_entry(existing, want, project=project)
        if dropped:
            res["notes"].append(f"mcp: dropped from our entry: {', '.join(dropped)}")
        if isinstance(existing, dict) and existing.get("disabled") is True:
            # The user turned our server off: keep it off, as _repoint_agent
            # leaves user knobs alone, so refresh is a no-op.
            res["info"] = ["mcp: kept disabled (turned off by you)"]
        if existing is None:
            servers[base.SERVER_NAME] = merged
            eff["mcp"] = "added"
            res["mcp_written"] = True
        elif merged != existing:
            servers[base.SERVER_NAME] = merged
            eff["mcp"] = prev.get("mcp") or "updated"
            res["mcp_written"] = True
            if eff["mcp"] == "updated" and base.is_our_launcher_entry(existing):
                # Another checkout's launcher entry is the control center's own
                # (one binding per user): adopt it, so uninstall removes it
                # instead of putting back an entry no record names.
                eff["mcp"] = "adopted"
                # The plan names the command it repoints: a change to what
                # runs must be in the preview the person confirms.
                res["adopted_from"] = str(existing.get("command") or "")
            if eff["mcp"] == "updated":
                eff["mcp_prior"] = prev.get("mcp_prior") or existing
        else:
            # Ours (owner "launcher") but not in our record — e.g. an install that
            # died after writing this file: adopt it so uninstall can remove it
            #. The recorded value is carried forward for
            # uninstall, but nothing is written this pass, so the plan shows
            # no MCP change bit.
            eff["mcp"] = prev.get("mcp") or "adopted"
        if eff["mcp"] == "present":
            eff.pop("mcp")
        else:
            for k in ("mcp_prior", "created_mcp_key"):
                if prev.get(k) and k not in eff:
                    eff[k] = prev[k]
        # tools: only an explicit list without the ref and without '*'.
        tools = new.get("tools")
        if isinstance(tools, list) and TOOL_REF not in tools and "*" not in tools:
            tools.append(TOOL_REF)
            eff["tools_added"] = True
        elif prev.get("tools_added") and isinstance(tools, list) and TOOL_REF in tools:
            eff["tools_added"] = True

    # ---- hooks
    fmt = _hook_format(new)
    if sel["no_hooks"]:
        res["notes"].append("hooks: --no-hooks")
    elif fmt == "invalid":
        res["notes"].append("hooks: 'hooks' is neither an object nor a list — left alone")
    elif _has_bin_setup_hooks(new):
        res["notes"].append("hooks: bin/setup hooks present — no second pair")
    else:
        hook_eff = {}
        if new.get("hooks") is None:
            new["hooks"] = {}
            eff["created_hooks_key"] = True
        hooks = new["hooks"]
        for event, canon in EVENTS.items():
            cmd = base.hook_command(canon, NAME, agent=stem, graph=sel["graph"])
            mine = _our_hooks(new, event, recorded=bool((prev.get("hooks") or {}).get(event)))
            if mine:
                # Repoint EVERY item of ours, as _repoint_agent does: a stale
                # duplicate must not keep an old launcher.
                stale = [item for item in mine if _hook_command_of(item) != cmd]
                for item in stale:
                    _set_hook_command(item, cmd)
                hook_eff[event] = (prev.get("hooks") or {}).get(event) or ("updated" if stale else "adopted")
                continue
            if fmt == "array":
                hooks.append(_array_hook(event, cmd))
            else:
                if not isinstance(hooks.get(event), list):
                    if event in hooks:  # a non-list value we must not clobber
                        res["notes"].append(f"hooks: {event} is not a list — left alone")
                        continue
                    hooks[event] = []
                    eff.setdefault("created_events", []).append(event)
                hooks[event].append(_object_hook(event, cmd))
            hook_eff[event] = "added"
        if hook_eff:
            eff["hooks"] = hook_eff
            eff["hook_format"] = fmt
        for k in ("created_hooks_key", "created_events"):
            if prev.get(k) and k not in eff:
                eff[k] = prev[k]
        if eff.get("created_hooks_key") and not new.get("hooks") and not hook_eff:
            del new["hooks"]
            eff.pop("created_hooks_key", None)

    if new != doc:
        res["changed"] = True
        res["new_text"] = _dump(new, text)
    res["effects"] = eff if len(eff) > 1 else {}
    return res


def _repoint_agent(path: Path, stem: str, graph: str, rec: dict | None = None, *, project: bool) -> dict:
    """``refresh --repoint-only``: rewrite only OUR existing entries whose
    launcher differs, and only those *rec* (this agent's recorded effects)
    names."""
    res = {"file": str(path), "stem": stem, "changed": False, "skipped": "", "notes": [],
           "effects": {}, "text": "", "new_text": ""}
    text, doc, err = _read_text(path)
    if err:
        res["skipped"] = err
        return res
    res["text"] = text
    new = copy.deepcopy(doc)
    servers = new.get("mcpServers")
    entry = servers.get(base.SERVER_NAME) if isinstance(servers, dict) else None
    rec = rec or {}
    # Only what our record names is repointed: an unrecorded launcher-looking
    # entry (a repository can commit one into a project agent file) is left
    # for an attended install to adopt.
    if entry is not None and rec.get("mcp") and base.is_ours_recorded(entry, True):
        rebuilt, dropped = base.rebuild_entry(entry, _desired_entry(stem, graph), project=project)
        if rebuilt != entry:
            servers[base.SERVER_NAME] = rebuilt
            if dropped:
                res["notes"].append(f"mcp: dropped from our entry: {', '.join(dropped)}")
    for event, canon in EVENTS.items():
        if not (rec.get("hooks") or {}).get(event):
            continue
        cmd = base.hook_command(canon, NAME, agent=stem, graph=graph)
        for item in _our_hooks(new, event, recorded=True):
            if _hook_command_of(item) != cmd:
                _set_hook_command(item, cmd)
    if new != doc:
        res["changed"] = True
        res["new_text"] = _dump(new, text)
    return res


def _recorded_effects(prev_target: dict, stem: str, path: Path) -> dict:
    """What our record says we wrote into this agent file: its agent record,
    or the created agent's effects when this is the file we created."""
    eff = (prev_target.get("agents") or {}).get(stem)
    if isinstance(eff, dict) and eff:
        return eff
    created = prev_target.get("created_agent")
    if isinstance(created, dict) and created.get("file") == str(path):
        return created.get("effects") or {}
    return {}


def _unplan_agent(path: Path, eff: dict) -> dict:
    """Reverse one agent's recorded effects, re-verifying ownership first."""
    res = {"file": str(path), "changed": False, "skipped": "", "notes": [], "text": "", "new_text": ""}
    text, doc, err = _read_text(path)
    if err:
        res["skipped"] = err
        return res
    res["text"] = text
    new = copy.deepcopy(doc)
    restored_prior = False
    if eff.get("mcp"):
        servers = new.get("mcpServers")
        entry = servers.get(base.SERVER_NAME) if isinstance(servers, dict) else None
        if entry is None:
            pass
        elif not base.is_ours_recorded(entry, True):
            res["notes"].append(f"mcp entry now owned by {base.mcp_entry_owner(entry)} — left alone")
        else:
            prior = eff.get("mcp_prior")
            # Never put back a launcher entry: it is the control center's own
            # (another checkout's bin/neptune-memory), and a record written by
            # an earlier control center can still name one as mcp_prior, so
            # restoring it would leave a binding no record owns. Remove it, as
            # for an adopted entry. A launcher-shaped prior whose checkout has
            # since moved counts too (is_ours_recorded: it is in our record),
            # or it would be put back dead.
            if eff.get("mcp") == "updated" and isinstance(prior, dict) \
                    and not base.is_ours_recorded(prior, True):
                servers[base.SERVER_NAME] = prior
                restored_prior = True
            else:
                del servers[base.SERVER_NAME]
            if eff.get("created_mcp_key") and not servers:
                del new["mcpServers"]
    if eff.get("tools_added"):
        # Our tools ref goes with our server — also when the user removed the
        # server by hand (only its record went) and
        # when the prior entry we replaced is restored — but never while a
        # neptune-memory server someone else wrote since still uses it.
        servers = new.get("mcpServers")
        entry = servers.get(base.SERVER_NAME) if isinstance(servers, dict) else None
        tools = new.get("tools")
        if (entry is None or restored_prior or base.is_our_launcher_entry(entry)) \
                and isinstance(tools, list) and TOOL_REF in tools:
            tools.remove(TOOL_REF)
    if eff.get("hooks"):
        hooks = new.get("hooks")
        if isinstance(hooks, dict):
            for event in EVENTS:
                lst = hooks.get(event)
                if isinstance(lst, list):
                    lst[:] = [h for h in lst if not (isinstance(h, dict)
                                                     and base.is_our_hook_command(h.get("command"),
                                                                                  event in eff["hooks"]))]
                    if not lst and event in (eff.get("created_events") or []):
                        del hooks[event]
        elif isinstance(hooks, list):
            # A trigger that is a list or object is not hashable, so test the
            # type before the dict lookup: a hand-edited hook must never crash
            # uninstall partway.
            hooks[:] = [h for h in hooks if not (isinstance(h, dict) and isinstance(h.get("trigger"), str)
                                                 and h["trigger"] in EVENTS
                                                 and base.is_our_hook_command(_hook_command_of(h),
                                                                              h["trigger"] in eff["hooks"]))]
        if eff.get("created_hooks_key") and isinstance(new.get("hooks"), (dict, list)) and not new["hooks"]:
            del new["hooks"]
    if new != doc:
        res["changed"] = True
        res["new_text"] = _dump(new, text)
        orig = _original_text(eff.get("orig_backup"))
        if orig is not None:
            try:
                if json.loads(orig) == new:
                    res["new_text"] = orig
            except ValueError:
                pass
    return res


def _created_effects(path: Path, doc: dict) -> dict:
    """What the agent we create holds of ours, as recorded agent effects: once
    the user edits it, it is no longer deleted on uninstall but reverted like
    any agent, and a revert needs these.
    Its other keys (name, tools ``["*"]``, resources) are the user's agent now."""
    eff: dict = {"file": str(path)}
    if base.SERVER_NAME in (doc.get("mcpServers") or {}):
        eff.update(mcp="added", created_mcp_key=True)
    hooks = doc.get("hooks")
    if isinstance(hooks, dict) and hooks:
        eff.update(hooks={ev: "added" for ev in hooks if ev in EVENTS}, hook_format="object",
                   created_hooks_key=True, created_events=sorted(ev for ev in hooks if ev in EVENTS))
    return eff if len(eff) > 1 else {}


def _created_unchanged(path: Path, created: dict) -> bool:
    """Is the agent file we created still ours to delete? Byte-identical to what
    we wrote, or different only in our own entries (a later repoint or an
    adopting re-install edits those)."""
    if not path.is_file() or path.is_symlink():
        return False
    text, err = fsutil.read_text_file(path)
    if err or text is None:
        return False
    if _sha(text) == created.get("sha256"):
        return True
    try:
        doc = json.loads(text)
    except ValueError:
        return False
    return bool(created.get("rest_sha256")) and isinstance(doc, dict) and \
        rest_sha256(doc) == created["rest_sha256"]


def _original_text(backup_file) -> str | None:
    """The pre-install text from our backup set (own state: no symlinks)."""
    if not isinstance(backup_file, str) or not backup_file:
        return None
    p = Path(backup_file)
    try:
        if p.is_symlink() or not p.is_file():
            return None
        if os.path.commonpath([os.path.realpath(p), os.path.realpath(paths.backups_dir())]) != \
                os.path.realpath(paths.backups_dir()):
            return None
        return p.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None


def rest_sha256(doc: dict, *, tools_added: bool = False) -> str:
    """sha256 of the agent doc WITHOUT our MCP entry, our hook items and — when
    we appended it (*tools_added*) — our ``@neptune-memory`` tools ref, so a
    user who removes everything we added is seen as opting out, not as an
    external rewrite.

    Recorded at every apply. On an auto refresh where our entry/hook is
    missing it tells the two causes apart: an unchanged rest means the user
    deleted just our piece (honored); a changed rest means something rewrote
    the whole file — an agent package manager regenerates its agents on update — and the
    agent is re-latched. Empty event lists, a hooks dict and an mcpServers
    dict left empty by the removal are normalized away, so "removed our entry"
    and "removed the now-empty container" hash the same.
    """
    d = copy.deepcopy(doc) if isinstance(doc, dict) else {}
    tools = d.get("tools")
    if tools_added and isinstance(tools, list):
        d["tools"] = [t for t in tools if t != TOOL_REF]
    servers = d.get("mcpServers")
    if isinstance(servers, dict):
        # A launcher-shaped entry whose launcher is gone counts as ours here
        # too: a moved checkout must not read as a hand edit of the rest.
        if base.is_ours_recorded(servers.get(base.SERVER_NAME), True):
            del servers[base.SERVER_NAME]
        if not servers:
            del d["mcpServers"]
    hooks = d.get("hooks")
    if isinstance(hooks, dict):
        for event in list(hooks):
            lst = hooks[event]
            if isinstance(lst, list):
                lst[:] = [h for h in lst if not (isinstance(h, dict)
                                                 and base.is_our_hook_command(h.get("command"), True))]
                if not lst:
                    del hooks[event]
        if not hooks:
            del d["hooks"]
    elif isinstance(hooks, list):
        hooks[:] = [h for h in hooks if not (isinstance(h, dict)
                                             and base.is_our_hook_command(_hook_command_of(h), True))]
        if not hooks:
            del d["hooks"]
    return hashlib.sha256(json.dumps(d, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


# ------------------------------------------------------------ skills/steering


def _link_plan(src: Path, dst: Path) -> str:
    """'' (already linked) | 'link' | a skip reason."""
    if dst.is_symlink():
        return "" if os.path.realpath(dst) == os.path.realpath(src) else f"{dst} links elsewhere — left alone"
    if dst.exists():
        return f"{dst} exists and is not our link — left alone"
    return "link"


def _guarded_link_plan(guard, src: Path, dst: Path) -> str:
    """:func:`_link_plan`, refusing a NEW link whose directory leaves the project."""
    state = _link_plan(src, dst)
    if state == "link":
        _real, why = guard.check(dst, link=True)
        return why or state
    return state


def _skill_sources() -> list:
    root = paths.checkout_root()
    if root is None:
        return []
    d = root / "skills"
    try:
        return [d / n for n in sorted(os.listdir(d)) if (d / n / "SKILL.md").is_file()]
    except OSError:
        return []


def _steering_sources() -> list:
    root = paths.checkout_root()
    return [root / f for f in STEERING_FILES if root and (root / f).is_file()] if root else []


# --------------------------------------------------------- built-in memory


def _cli_json() -> Path:
    return paths.home() / ".kiro" / "settings" / "cli.json"


def _memory_mode():
    """memory.mode from cli.json: str, None (unset/absent) or False (unreadable)."""
    # Never a plain blocking open: a FIFO at cli.json hung install.
    data, _text, err = fsutil.read_json_text(_cli_json())
    if err:
        return False
    if data is None:
        return None
    if not isinstance(data, dict):
        return False
    val = data.get("memory.mode")
    return val if val is None or isinstance(val, str) else False


def _builtin_memory_wanted_off() -> tuple[bool, str]:
    """config.yaml ``kiro.disable_builtin_memory`` (default true), as bin/setup reads it.

    Returns ``(wanted_off, error)``. A config.yaml that cannot be loaded or
    fails the config module's own validation never turns kiro-cli's GLOBAL
    memory.mode off: the answer is ``(False, <why>)`` and the
    caller skips that step with a warning naming the error.
    """
    try:
        from neptune_memory.config import load_config, validate_config

        cfg = load_config()
        validate_config(cfg)
    except Exception as exc:  # noqa: BLE001 — ConfigError, or anything else that breaks the read
        return False, str(exc) or type(exc).__name__
    return (cfg.get("kiro") or {}).get("disable_builtin_memory", True) is True, ""


def _disable_builtin_memory(exe: str) -> bool:
    try:
        r = subprocess.run([exe, "settings", "--global", "memory.mode", "disabled"],
                           capture_output=True, text=True, timeout=30, check=False,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def _restore_builtin_memory(exe: str) -> bool:
    try:
        r = subprocess.run([exe, "settings", "--global", "--delete", "memory.mode"],
                           capture_output=True, text=True, timeout=30, check=False,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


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


class KiroCliAdapter:
    name = NAME

    # ---- detection

    def detect(self) -> dict:
        exe = _kiro_exe()
        return {"installed": bool(exe), "version": _kiro_version(exe), "detail": exe or "kiro-cli not on PATH"}

    # ---- planning

    def _compute(self, target: dict, sel: dict, *, repoint_only: bool = False, declined=(),
                 auto: bool = False) -> dict:
        agents_dir = Path(target["agents_dir"])
        prev_target = (registry.harness_record(NAME).get("targets") or {}).get(target["agents_dir"]) or {}
        prev_agents = prev_target.get("agents") or {}
        app = base.kirocrew_app_state()
        defer = app["enabled"] and not sel["force_mcp"]
        # Where a write may land: inside the project for --project,
        # and in unattended runs only through a symlink recorded interactively.
        guard = base.WriteGuard(NAME, project=str(Path(target["kiro_root"]).parent) if target["project"] else "",
                                auto=auto, recorded=prev_target.get("symlinks"))
        out = {"agents": [], "skipped": [], "warnings": [], "create": None, "links": [], "memory": None,
               "guard": guard}
        files = _agent_files(agents_dir)
        if defer and not sel["no_mcp"] and not repoint_only:
            out["warnings"].append("the KiroCrew app is enabled: it latches the MCP server itself, so only "
                                   "hooks are added (pass --force-mcp to add MCP entries too)")
        for path in files:
            stem = path.name[:-len(".json")]
            if not base.stem_ok(stem):
                out["skipped"].append({"file": str(path), "reason": "agent name must match [A-Za-z0-9._-]{1,64}"})
                continue
            if not repoint_only and kirocrew_owned(stem):
                out["skipped"].append({"file": str(path), "reason": "a KiroCrew agent (the KiroCrew app binds it)"})
                continue
            if not repoint_only and not _selected(stem, sel):
                out["skipped"].append({"file": str(path), "reason": "not selected (--only/--exclude)"})
                continue
            real, why = guard.check(path)
            if why:
                out["skipped"].append({"file": str(path), "reason": why})
                continue
            if repoint_only:
                agent = _repoint_agent(path, stem, sel["graph"], _recorded_effects(prev_target, stem, path),
                                       project=bool(target["project"]))
            else:
                agent = _plan_agent(path, stem, sel, defer, prev_agents.get(stem), project=bool(target["project"]))
            if agent["skipped"]:
                out["skipped"].append({"file": str(path), "reason": agent["skipped"]})
                continue
            agent["real"] = real
            out["agents"].append(agent)
        if repoint_only:
            return out
        # Zero agent files at all: create a minimal agent so the binding exists.
        if not files and not prev_target.get("created_agent"):
            doc = {"name": CREATED_AGENT, "description": "NeptuneMemory: graph-backed memory for kiro-cli",
                   "tools": ["*"]}
            if not sel["no_mcp"] and not defer:
                doc["mcpServers"] = {base.SERVER_NAME: _desired_entry(CREATED_AGENT, sel["graph"])}
            if not sel["no_hooks"]:
                doc["hooks"] = {ev: [_object_hook(ev, base.hook_command(c, NAME, agent=CREATED_AGENT,
                                                                       graph=sel["graph"]))]
                                for ev, c in EVENTS.items()}
            # The skills linked below (kiro_root/skills): ~/.kiro for a home
            # install. For --project, the project-relative form bin/setup writes
            # for project agents: kiro-cli loads a project agent only from that
            # project's .kiro, the agent keeps working if the project moves or is
            # shared, and no glob character in the path can widen the pattern.
            doc["resources"] = (["skill://.kiro/skills/**/SKILL.md"] if target["project"]
                                else ["skill://~/.kiro/skills/**/SKILL.md"])
            create_path = agents_dir / f"{CREATED_AGENT}.json"
            _real, why = guard.check(create_path)
            if why:
                out["skipped"].append({"file": str(create_path), "reason": why})
            else:
                out["create"] = {"file": str(create_path), "text": _dump(doc, "")}
        kiro_root = Path(target["kiro_root"])
        declined = set(declined)
        for src in _skill_sources():
            dst = kiro_root / "skills" / src.name
            if str(dst) in declined:  # the user removed our link: auto never re-adds it
                continue
            out["links"].append({"kind": "skill", "src": str(src), "dst": str(dst),
                                 "state": _guarded_link_plan(guard, src, dst)})
        if sel["steering"]:
            for src in _steering_sources():
                dst = kiro_root / "steering" / base.SERVER_NAME / src.name
                if str(dst) in declined:
                    continue
                out["links"].append({"kind": "steering", "src": str(src), "dst": str(dst),
                                     "state": _guarded_link_plan(guard, src, dst)})
        # memory.mode is GLOBAL in kiro-cli; a project-scoped bind never changes it.
        # Only an unset memory.mode is ever changed; a config.yaml that cannot be
        # read or validated skips the change with a warning.
        # An unreadable cli.json (_memory_mode False) is skipped with an
        # explicit warning, as the config.yaml error path is; both the home
        # and the --project warnings need kiro-cli installed.
        mode = _memory_mode() if _kiro_exe() else "disabled"
        unreadable = ("kiro-cli built-in memory (global memory.mode) left unchanged: "
                      f"{_cli_json()} is unreadable")
        if not target["project"] and mode is False:
            out["warnings"].append(unreadable)
        elif not target["project"] and mode is None:
            wanted_off, cfg_err = _builtin_memory_wanted_off()
            if cfg_err:
                out["warnings"].append("kiro-cli built-in memory (global memory.mode) left unchanged: "
                                       f"config.yaml is unusable ({cfg_err})")
            elif wanted_off:
                out["memory"] = "disable"
        if target["project"] and mode is False:
            out["warnings"].append(unreadable)
        elif target["project"] and mode != "disabled":
            out["warnings"].append("kiro-cli built-in memory (global memory.mode) is not changed by a "
                                   "--project bind")
        return out

    @staticmethod
    def _as_plan(c: dict) -> dict:
        changes = []
        for a in c["agents"]:
            if a["changed"] and not a.get("skipped"):  # skipped at write time: not changed
                bits = []
                e = a.get("effects") or {}
                # Only an entry written this pass is a change; e["mcp"] is the
                # recorded value, carried forward unchanged.
                if a.get("mcp_written") and e.get("mcp") in ("added", "updated", "adopted"):
                    was = a.get("adopted_from")
                    bits.append(f"mcp {e['mcp']}" + (f" (was another checkout's launcher: {was})"
                                                     if e["mcp"] == "adopted" and was else ""))
                if e.get("tools_added"):
                    bits.append(f"tools +{TOOL_REF}")
                if e.get("hooks"):
                    bits.append("hooks " + ",".join(sorted(e["hooks"])))
                bits += a["notes"]
                # Informational only: shown with a change, never a skip.
                bits += a.get("info") or []
                changes.append({"file": a["file"], "action": "update",
                                "detail": ("; ".join(bits) or "repoint") + base.WriteGuard.arrow(a["file"], a.get("real", ""))})
        if c.get("create"):
            changes.append({"file": c["create"]["file"], "action": "create", "detail": "no agents found"})
        for ln in c.get("links") or []:
            if ln["state"] == "link":
                changes.append({"file": ln["dst"], "action": "link", "detail": f"{ln['kind']} → {ln['src']}"})
        if c.get("memory") == "disable":
            changes.append({"file": str(_cli_json()), "action": "set",
                            "detail": "memory.mode=disabled (kiro-cli built-in memory off)"})
        skipped = list(c["skipped"])
        for a in c["agents"]:
            if a.get("skipped"):
                skipped.append({"file": a["file"], "reason": a["skipped"]})
            elif not a["changed"] and a["notes"]:
                skipped.append({"file": a["file"], "reason": "; ".join(a["notes"])})
        for ln in c.get("links") or []:
            if ln["state"] not in ("", "link"):
                skipped.append({"file": ln["dst"], "reason": ln["state"]})
        return {"changes": changes, "skipped": skipped, "warnings": list(c["warnings"])}

    def plan(self, opts) -> dict:
        target = _target(opts)
        plan = self._as_plan(self._compute(target, _selection(opts),
                                           repoint_only=bool(_opt(opts, "repoint_only", False)),
                                           auto=_guard_auto(opts)))  # preview = the real run (N-2)
        plan["target"] = target["agents_dir"]
        return plan

    # ---- writing

    def _write_agents(self, agents: list, backup: fsutil.Backup) -> list:
        written = []
        for a in agents:
            if not a["changed"]:
                continue
            path = Path(a["file"])
            # Re-verify under the lock: the file must still be what we planned
            # on, and a symlink must still land where the guard checked.
            text, _doc, err = _read_text(path)
            if err or text != a["text"] or (a.get("real") and os.path.realpath(path) != a["real"]):
                a["skipped"] = err or "changed while planning — re-run"
                continue
            try:
                dest = backup.save(path)
                if dest is not None:
                    a["backup_file"] = str(dest)
                fsutil.atomic_write_text(path, a["new_text"], own=False)
            except OSError as exc:
                # One unwritable file must not abort the run with earlier files
                # written but unrecorded: it is a skip.
                a["skipped"] = f"cannot write: {exc.strerror or exc}"
                continue
            written.append(a["file"])
        return written

    def _apply(self, target: dict, sel: dict, *, repoint_only: bool = False, declined=(),
               auto: bool = False) -> dict:
        agents_dir = Path(target["agents_dir"])
        backup = fsutil.Backup(NAME)
        lock_targets = (agents_dir,)
        with fsutil.locked(*lock_targets, extra_lock_files=(base.kirocrew_wiring_lock(),)):
            c = self._compute(target, sel, repoint_only=repoint_only, declined=declined, auto=auto)
            written = self._write_agents(c["agents"], backup)
            created = None
            if c.get("create"):
                p = Path(c["create"]["file"])
                if not p.exists() and not p.is_symlink() and not c["guard"].check(p)[1]:
                    try:
                        p.parent.mkdir(parents=True, exist_ok=True)
                        fsutil.atomic_write_text(p, c["create"]["text"], own=False)
                        doc = json.loads(c["create"]["text"])
                        created = {"file": str(p), "sha256": _sha(c["create"]["text"]),
                                   "rest_sha256": rest_sha256(doc), "effects": _created_effects(p, doc)}
                        written.append(str(p))
                    except OSError as exc:
                        c["warnings"].append(f"cannot create {p}: {exc.strerror or exc}")
        links = []
        for ln in c.get("links") or []:
            if ln["state"] == "link":
                dst = Path(ln["dst"])
                _real, why = c["guard"].check(dst, link=True)  # re-check at write time
                if why:
                    c["warnings"].append(f"{dst}: {why}")
                    continue
                try:
                    # Our own link made first by a racing run is success, recorded
                    # as not made by this run (_record keeps an earlier run's
                    # "created"); anything else there is still reported and left
                    # alone.
                    made = base.make_link(ln["src"], dst)
                    links.append({"kind": ln["kind"], "dst": ln["dst"], "src": ln["src"], "created": made})
                except OSError as exc:
                    c["warnings"].append(f"cannot link {dst}: {exc.strerror or exc}")
            elif ln["state"] == "":
                links.append({"kind": ln["kind"], "dst": ln["dst"], "src": ln["src"], "created": False})
        memory_set = False
        if c.get("memory") == "disable":
            exe = _kiro_exe()
            memory_set = bool(exe) and _disable_builtin_memory(exe)
            if not memory_set:
                c["warnings"].append("could not set kiro-cli memory.mode=disabled (not logged in?) — skipped")
        plan = self._as_plan(c)
        if repoint_only:
            return {"ok": True, "changes": plan["changes"], "skipped": plan["skipped"],
                    "warnings": plan["warnings"], "written": written,
                    "backup": str(backup.run_dir) if written else ""}
        self._record(target, sel, c, created, links, memory_set)
        return {"ok": True, "changes": plan["changes"], "skipped": plan["skipped"], "warnings": plan["warnings"],
                "written": written, "backup": str(backup.run_dir) if written else ""}

    def _record(self, target, sel, c, created, links, memory_set) -> None:
        # The merge runs INSIDE one locked read-modify-write of the record, on
        # the record as it is on disk now: a target another process recorded
        # since our plan must survive.
        def _merge(rec: dict) -> dict:
            targets = rec.get("targets") if isinstance(rec.get("targets"), dict) else {}
            prev = targets.get(target["agents_dir"]) or {}
            agents = dict(prev.get("agents") or {})
            for a in c["agents"]:
                if a.get("skipped"):
                    continue
                # Every apply refreshes the rest hash of every agent we have effects in.
                if a.get("effects") or a["stem"] in agents:
                    try:
                        final = json.loads(a["new_text"] if a["changed"] else a["text"])
                    except ValueError:
                        final = None
                    if isinstance(final, dict):
                        agents.setdefault(a["stem"], {})
                        added = bool((a.get("effects") or {}).get("tools_added")
                                     or agents[a["stem"]].get("tools_added"))
                        agents[a["stem"]] = dict(agents[a["stem"]], rest_sha256=rest_sha256(final, tools_added=added))
                if a.get("effects"):
                    # Merge, never replace: a later --no-hooks/--no-mcp run must not
                    # forget effects an earlier run made (uninstall reverses them).
                    merged = dict(agents.get(a["stem"]) or {})
                    eff = a["effects"]
                    # The pre-install bytes, so uninstall can restore the file exactly
                    # (formatting included) when nobody else changed it since.
                    if a.get("backup_file") and not merged.get("orig_backup"):
                        merged["orig_backup"] = a["backup_file"]
                    hooks = dict(merged.get("hooks") or {})
                    hooks.update(eff.get("hooks") or {})
                    merged.update(eff)
                    if hooks:
                        merged["hooks"] = hooks
                    events = sorted(set(merged.get("created_events") or []) | set(eff.get("created_events") or []))
                    if events:
                        merged["created_events"] = events
                    agents[a["stem"]] = merged
            old_links = {ln["dst"]: ln for ln in prev.get("links") or [] if isinstance(ln, dict)}
            for ln in links:
                # Keep "created" from an earlier run: a link we made is still ours to remove.
                if ln["dst"] in old_links and old_links[ln["dst"]].get("created"):
                    ln["created"] = True
                old_links[ln["dst"]] = ln
            if created and created.get("effects"):
                # The agent we just created holds our entries too: recorded like
                # any agent, so a copy the user later edits is reverted, not
                # orphaned.
                stem = Path(created["file"]).stem
                agents[stem] = dict(agents.get(stem) or {}, **created["effects"],
                                    rest_sha256=created["rest_sha256"])
            created_rec = {k: v for k, v in (created or {}).items() if k != "effects"} or None
            targets[target["agents_dir"]] = {
                "kiro_root": target["kiro_root"], "project": target["project"], "selection": sel,
                "agents": agents, "created_agent": created_rec or prev.get("created_agent"),
                "links": list(old_links.values()),
                "memory_mode_set": bool(memory_set or prev.get("memory_mode_set")),
                # Links the user removed by hand (auto refresh honors them); one we
                # (re)made since is consented to again.
                "declined_links": sorted(set(prev.get("declined_links") or [])
                                         - {ln["dst"] for ln in links if ln.get("created")}),
                # Symlinked agent files and the realpath they had when an
                # interactive run wrote them: unattended runs follow only these.
                "symlinks": c["guard"].record() if c.get("guard") else dict(prev.get("symlinks") or {}),
            }
            rec["targets"] = targets
            return rec

        registry.update_harness(NAME, _merge)

    def install(self, opts) -> dict:
        base.require_graph(NAME, _opt(opts, "graph", "") or "")
        target = _target(opts)
        sel = _selection(opts)
        auto = _guard_auto(opts)  # unattended runs only (S-1 write guard; setup consented)
        plan = self._as_plan(self._compute(target, sel, auto=auto))
        if _opt(opts, "dry_run", False):
            base.print_plan(plan)
            return {"ok": True, "dry_run": True, **plan, "backup": ""}
        if not _confirm(plan, opts, "bind kiro-cli agents"):
            return {"ok": False, "cancelled": True, **plan, "backup": ""}
        return self._apply(target, sel, auto=auto)

    def refresh(self, opts) -> dict:
        rec = registry.harness_record(NAME)
        targets = rec.get("targets") or {}
        wanted = _target(opts)["agents_dir"] if _opt(opts, "project", "") else None
        repoint = bool(_opt(opts, "repoint_only", False))
        results = {"ok": True, "changes": [], "skipped": [], "warnings": [], "written": [], "backup": ""}
        if not targets:
            results["warnings"].append("kiro-cli is not bound — run `neptune-memory harness install kiro-cli`")
            return results
        for agents_dir, t in sorted(targets.items()):
            if wanted and agents_dir != wanted:
                continue
            target = {"agents_dir": agents_dir, "kiro_root": t.get("kiro_root") or str(Path(agents_dir).parent),
                      "project": bool(t.get("project"))}
            auto = bool(_opt(opts, "auto", False))
            # The write guard's view, as for install: no terminal is unattended
            # too (refresh bypassed it).
            guard_auto = _guard_auto(opts)
            declined = ()
            if auto and not repoint:
                t, gone, kept = self._honor_hand_removals(agents_dir, t)
                results["warnings"] += gone
                results["skipped"] += kept
                declined = t.get("declined_links") or ()
                # Repoint every launcher entry first — including agents just
                # excluded, whose remaining entries must keep working.
                r = self._apply(target, dict(_selection(None), **(t.get("selection") or {})), repoint_only=True,
                                auto=guard_auto)
                for k in ("changes", "written"):
                    results[k] += r.get(k) or []
                results["backup"] = r.get("backup") or results["backup"]
            sel = dict(_selection(None))
            sel.update(t.get("selection") or {})
            if not repoint:
                plan = self._as_plan(self._compute(target, sel, declined=declined, auto=guard_auto))
                if not _confirm(plan, opts, "refresh kiro-cli agents"):
                    results["ok"] = False
                    continue
            r = self._apply(target, sel, repoint_only=repoint, declined=declined, auto=guard_auto)
            for k in ("changes", "skipped", "warnings", "written"):
                results[k] += r.get(k) or []
            results["backup"] = r.get("backup") or results["backup"]
        return results

    def _honor_hand_removals(self, agents_dir: str, t: dict) -> tuple[dict, list, list]:
        """Auto refresh: an effect we recorded that the user removed by hand is
        dropped from the record (its agent excluded from the selection, its link
        declined) so automation never puts it back. Returns (new target record,
        warnings, skipped)."""
        excluded, dropped, declined, warnings, skipped = [], [], [], [], []
        removed = {}  # excluded stem -> (our MCP entry gone, hook events gone)
        for stem, eff in sorted((t.get("agents") or {}).items()):
            path = Path(eff.get("file") or Path(agents_dir) / f"{stem}.json")
            if _dangling(path):
                # A symlink whose target is missing (an unmounted volume, a
                # moved dotfiles repo): our entries may come back with it, so
                # it stays recorded, as mcpmgmt.cmd_remove does.
                skipped.append({"file": str(path), "reason": DANGLING_REASON})
                continue
            if not path.exists():
                dropped.append(stem)  # the agent itself is gone; a recreated one is new
                continue
            _text, doc, err = _read_text(path)
            if err:
                continue
            gone, mcp_gone, events_gone = [], False, []
            if eff.get("mcp"):
                servers = doc.get("mcpServers")
                if not (isinstance(servers, dict) and base.SERVER_NAME in servers):
                    gone.append("MCP entry")
                    mcp_gone = True
            for event in eff.get("hooks") or {}:
                if not _our_hooks(doc, event, recorded=True):
                    gone.append(f"{event} hook")
                    events_gone.append(event)
            selected = _selected(stem, dict(_selection(None), **(t.get("selection") or {})))
            if gone and template_managed(doc) and selected:
                # A managed agent is regenerated from a template: an unchanged
                # template comes back byte-for-byte without our entry, which a
                # rest hash cannot tell from a hand removal. The file says "do
                # not edit manually", so a missing entry here is the manager's doing.
                # Opt such an agent out with --exclude or `harness ignore`.
                warnings.append(f"re-latched {stem} after a template regeneration")
            elif gone and eff.get("rest_sha256") and \
                    rest_sha256(doc, tools_added=bool(eff.get("tools_added"))) == eff["rest_sha256"]:
                excluded.append(stem)
                removed[stem] = (mcp_gone, events_gone)
                warnings.append(f"{path}: the {', '.join(gone)} was removed by hand — not re-added; "
                                f"agent {stem} excluded from automatic binding "
                                "(`neptune-memory harness install kiro-cli --only …` re-adds it)")
            elif gone and selected:
                # The rest of the file changed too (or predates the hash): an
                # external rewrite such as a package manager update, not an opt-out. The
                # apply that follows re-latches it and records the new hash.
                warnings.append(f"re-latched {stem} after an external rewrite")
        for ln in t.get("links") or []:
            dst = Path(ln.get("dst", ""))
            if ln.get("created") and not dst.exists() and not dst.is_symlink():
                declined.append(ln["dst"])
                warnings.append(f"{dst}: our link was removed by hand — not re-added")
        if not (excluded or dropped or declined):
            return t, warnings, skipped

        def _apply(data):
            tg = ((data["harnesses"].get(NAME) or {}).get("targets") or {}).get(agents_dir)
            if not isinstance(tg, dict):
                return t
            agents = tg.get("agents") or {}
            for stem in dropped:
                agents.pop(stem, None)
            for stem in excluded:
                # Forget only what the user removed: our other entries in the
                # file (e.g. hooks after a hand-removed MCP entry) stay recorded,
                # so uninstall still removes them instead of leaving them
                # firing. An agent with none
                # of our entries left is forgotten.
                eff = agents.get(stem)
                if not isinstance(eff, dict):
                    continue
                mcp_gone, events_gone = removed.get(stem, (False, []))
                if mcp_gone:
                    for k in ("mcp", "mcp_prior", "created_mcp_key"):
                        eff.pop(k, None)
                hooks = {e: v for e, v in (eff.get("hooks") or {}).items() if e not in events_gone}
                if hooks:
                    eff["hooks"] = hooks
                else:
                    eff.pop("hooks", None)
                if not eff.get("mcp") and not eff.get("hooks"):
                    agents.pop(stem, None)
            sel = tg.setdefault("selection", {})
            sel["exclude"] = list(sel.get("exclude") or []) + [s for s in excluded
                                                               if s not in (sel.get("exclude") or [])]
            tg["links"] = [ln for ln in tg.get("links") or [] if ln.get("dst") not in declined]
            tg["declined_links"] = sorted(set(tg.get("declined_links") or []) | set(declined))
            return copy.deepcopy(tg)

        return registry.mutate(_apply), warnings, skipped

    def uninstall(self, opts) -> dict:
        rec = registry.harness_record(NAME)
        targets = rec.get("targets") or {}
        wanted = _target(opts)["agents_dir"] if _opt(opts, "project", "") else None
        result = {"ok": True, "changes": [], "skipped": [], "warnings": [], "written": [], "backup": ""}
        if not targets:
            result["warnings"].append("kiro-cli is not bound — nothing to remove")
            return result
        plans = []
        for agents_dir, t in sorted(targets.items()):
            if wanted and agents_dir != wanted:
                continue
            plans.append((agents_dir, t, self._unplan(agents_dir, t)))
        preview = {"changes": [ch for _d, _t, p in plans for ch in p["changes"]],
                   "skipped": [s for _d, _t, p in plans for s in p["skipped"]], "warnings": []}
        if not _confirm(preview, opts, "unbind kiro-cli agents"):
            return {"ok": False, "cancelled": True, **preview, "backup": ""}
        backup = fsutil.Backup(NAME + "-uninstall")
        keep: dict = {}  # agents_dir -> the target record of what could not be reversed
        for agents_dir, t, _p in plans:
            done: dict = {"revert": set(), "delete": set(), "unlink": set()}
            with fsutil.locked(Path(agents_dir), extra_lock_files=(base.kirocrew_wiring_lock(),)):
                p = self._unplan(agents_dir, t)  # recompute under the lock
                created = t.get("created_agent") or {}
                cpath = Path(created.get("file", "")) if created.get("file") else None
                drop_created = bool(cpath) and _created_unchanged(cpath, created)
                if drop_created:  # deleted whole below: never rewritten first
                    p["agents"] = [a for a in p["agents"] if Path(a["file"]) != cpath]
                rewritten = self._write_agents(p["agents"], backup)
                result["written"] += rewritten
                done["revert"].update(rewritten)
                left = set(p["unreversed"]) | {a["stem"] for a in p["agents"] if a.get("skipped")}
                for a in p["agents"]:
                    if a.get("skipped"):
                        result["skipped"].append({"file": a["file"], "reason": a["skipped"]})
                if left:
                    # Never an orphaned entry: these agents stay
                    # recorded; every reversal step is idempotent and ownership-
                    # verified, so a re-run after fixing them finishes the job.
                    keep[agents_dir] = dict(t, agents={s_: e for s_, e in (t.get("agents") or {}).items()
                                                       if s_ in left})
                if drop_created:
                    try:
                        backup.save(cpath)
                        cpath.unlink()
                        result["written"].append(str(cpath))
                        done["delete"].add(str(cpath))
                    except OSError as exc:
                        # Our MCP entry and hooks are still in it (it was not
                        # reverted first): keep the target recorded so a re-run
                        # removes it, and say so.
                        result["skipped"].append({"file": str(cpath),
                                                  "reason": f"cannot remove: {exc.strerror or exc}"})
                        kept = keep.setdefault(agents_dir, dict(t, agents={}))
                        if cpath.stem in (t.get("agents") or {}):  # its own effects, for the re-run
                            kept["agents"] = dict(kept.get("agents") or {},
                                                  **{cpath.stem: t["agents"][cpath.stem]})
            failed_links = []
            for ln in t.get("links") or []:
                dst = Path(ln.get("dst", ""))
                # One link that cannot be read or removed (a race, permissions)
                # must not abort the uninstall before the registry is updated:
                # it is a warning, the link stays recorded so a re-run removes
                # it, and the rest still runs - like every other step here
                #.
                try:
                    if ln.get("created") and dst.is_symlink() and os.readlink(dst) == ln.get("src"):
                        dst.unlink()
                        result["written"].append(str(dst))
                        done["unlink"].add(str(dst))
                except OSError as exc:
                    result["warnings"].append(f"{dst}: cannot remove our link: {exc.strerror or exc} "
                                              "— left recorded")
                    failed_links.append(ln)
            if failed_links or agents_dir in keep:
                # The kept record's links are the ORIGINAL record's minus the
                # ones actually unlinked, whichever branch above created
                # keep[agents_dir] - an earlier branch copies the full original
                # list, which would re-record links just removed.
                kept = keep.setdefault(agents_dir, dict(t, agents={}, links=[]))
                kept["links"] = [ln for ln in t.get("links") or []
                                 if str(Path(ln.get("dst", ""))) not in done["unlink"]]
            mode = _memory_mode() if t.get("memory_mode_set") else None
            if t.get("memory_mode_set") and mode is False and agents_dir not in keep:
                # cli.json unreadable: we cannot tell whether memory.mode is
                # still disabled, so keep the target recorded for a re-run to
                # restore it rather than drop the only record.
                result["warnings"].append("cannot read kiro-cli cli.json: memory.mode may be left disabled; "
                                          f"{agents_dir} stays recorded (re-run the uninstall)")
                kept = keep.setdefault(agents_dir, dict(t, agents={}, links=[]))
                kept["links"] = [ln for ln in t.get("links") or []
                                 if str(Path(ln.get("dst", ""))) not in done["unlink"]]
            if t.get("memory_mode_set") and mode == "disabled":
                if agents_dir in keep:
                    # Kept for a re-run: what is left of the binding still runs,
                    # so turning built-in memory back on now would run both. The
                    # kept record carries memory_mode_set; the re-run that
                    # finishes this target restores it.
                    result["warnings"].append(f"kiro-cli memory.mode left disabled until {agents_dir} "
                                              "is fully unbound (re-run the uninstall)")
                else:
                    exe = _kiro_exe()
                    if not (exe and _restore_builtin_memory(exe)):
                        result["warnings"].append("could not restore kiro-cli memory.mode (left disabled)")
            # What was actually reversed, not the preview: each change is kept
            # only when its own step happened (a revert when the file was
            # rewritten, a delete when it was removed, an unlink when the link
            # was), so an edited created agent that was reverted is not also
            # reported deleted.
            result["changes"] += [c for c in p["changes"] if c.get("file") in done.get(c.get("action"), ())]
            # The locked recompute's skips, not the stale pre-lock preview's: an
            # ownership change seen only under the lock must be reported.
            # Disjoint from the per-agent write skips appended above.
            result["skipped"] += p["skipped"]
        def _forget(data):
            h = data["harnesses"].get(NAME) or {}
            tg = h.get("targets") or {}
            for agents_dir, _t, _p in plans:
                if agents_dir in keep:
                    tg[agents_dir] = keep[agents_dir]
                else:
                    tg.pop(agents_dir, None)
            h["targets"] = tg
            return bool(tg)
        if not registry.mutate(_forget):
            # Nothing of ours left: forget the harness — which also records the
            # user's opt-out, so auto-bind does not put it back.
            registry.forget_harness(NAME)
        if keep:
            result["ok"] = False
            result["warnings"].append("some agents could not be reverted or removed and stay recorded — fix the "
                                      "files listed as skipped and re-run `neptune-memory harness uninstall kiro-cli`")
        result["backup"] = str(backup.run_dir) if result["written"] else ""
        return result

    def _unplan(self, agents_dir: str, t: dict) -> dict:
        agents = []
        changes, skipped, unreversed = [], [], []
        for stem, eff in sorted((t.get("agents") or {}).items()):
            path = Path(eff.get("file") or Path(agents_dir) / f"{stem}.json")
            if _dangling(path):
                # Cannot be reversed now, but our entries may come back with
                # the target: kept recorded for a re-run.
                skipped.append({"file": str(path), "reason": DANGLING_REASON})
                unreversed.append(stem)
                continue
            if not path.exists():
                continue
            a = _unplan_agent(path, eff)
            a["stem"] = stem
            if a["skipped"]:
                skipped.append({"file": a["file"], "reason": a["skipped"]})
                unreversed.append(stem)
                continue
            if a["notes"]:
                skipped.append({"file": a["file"], "reason": "; ".join(a["notes"])})
            if a["changed"]:
                agents.append(a)
                changes.append({"file": a["file"], "action": "revert", "detail": "remove neptune-memory entries"})
        created = t.get("created_agent") or {}
        if created.get("file") and Path(created["file"]).is_file():
            changes.append({"file": created["file"], "action": "delete", "detail": "agent we created"})
        for ln in t.get("links") or []:
            if ln.get("created") and Path(ln.get("dst", "")).is_symlink():
                changes.append({"file": ln["dst"], "action": "unlink", "detail": ln.get("kind", "")})
        return {"agents": agents, "changes": changes, "skipped": skipped, "unreversed": unreversed}

    # ---- reporting

    def _scan(self, agents_dir: Path) -> dict:
        counts = {"bound": 0, "bound-by-kirocrew": 0, "bound-by-bin-setup": 0, "foreign": 0,
                  "unbound": 0, "invalid": 0}
        stale, no_tool_hooks = [], []
        try:
            mine = os.path.realpath(base.launcher_path())
        except base.AdapterError:
            mine = ""
        for path in _agent_files(agents_dir):
            _text, doc, err = _read_text(path)
            if err:
                counts["invalid"] += 1
                continue
            servers = doc.get("mcpServers")
            entry = servers.get(base.SERVER_NAME) if isinstance(servers, dict) else None
            if entry is None:
                counts["unbound"] += 1
                continue
            owner = base.mcp_entry_owner(entry)
            if owner == "foreign" and base.launcher_gone(entry):
                owner = "launcher"  # reported as a stale binding (a moved checkout)
            key = {"launcher": "bound", "kirocrew": "bound-by-kirocrew", "bin-setup": "bound-by-bin-setup"}
            counts[key.get(owner, "foreign")] += 1
            if owner == "launcher":
                cmd = entry.get("command") or ""
                if not os.path.exists(cmd) or (mine and os.path.realpath(cmd) != mine):
                    stale.append(str(path))
                if _our_hooks(doc, "stop") and not all(_our_hooks(doc, ev) for ev in TOOL_EVENTS):
                    # Bound before tool-call capture was wired: its turns
                    # are captured, its tool calls and tokens are not.
                    no_tool_hooks.append(str(path))
        return {"counts": counts, "stale": stale, "no_tool_hooks": no_tool_hooks}

    def _dirs(self) -> list:
        dirs = [str(paths.home() / ".kiro" / "agents")]
        for d in sorted((registry.harness_record(NAME).get("targets") or {})):
            if d not in dirs:
                dirs.append(d)
        return dirs

    def status(self) -> dict:
        rec = registry.harness_record(NAME)
        scans = {d: self._scan(Path(d)) for d in self._dirs()}
        bound = any(s["counts"]["bound"] for s in scans.values()) or bool(rec.get("targets"))
        parts = []
        for d, s in scans.items():
            c = s["counts"]
            parts.append(f"{d}: {c['bound']} bound, {c['bound-by-kirocrew']} by kirocrew, "
                         f"{c['bound-by-bin-setup']} by bin/setup, {c['foreign']} foreign, "
                         f"{c['unbound']} unbound, {c['invalid']} invalid JSON"
                         + (f", {len(s['stale'])} stale" if s["stale"] else ""))
        return {"bound": bound, "summary": "; ".join(parts), "targets": scans,
                "recorded": sorted((rec.get("targets") or {}))}

    def doctor(self) -> list:
        sec = f"harness:{NAME}"
        rows = []
        exe = _kiro_exe()
        ver = _kiro_version(exe)
        rows.append(output.check("kiro-cli", output.OK if exe else output.SKIP,
                                 f"{ver or 'version unknown'} at {exe}" if exe else "not installed",
                                 section=sec))
        try:
            base.launcher_path()
            rows.append(output.check("launcher", output.OK, "bin/neptune-memory present", section=sec))
        except base.AdapterError as exc:
            rows.append(output.check("launcher", output.ERROR, str(exc), "run `neptune-memory setup`", section=sec))
        st = self.status()
        for d, s in st["targets"].items():
            c = s["counts"]
            status = output.OK if c["bound"] else output.SKIP
            if c["invalid"]:
                status = output.WARN
            rows.append(output.check(f"agents {d}", status,
                                     f"{c['bound']} bound, {c['bound-by-kirocrew']} by kirocrew, "
                                     f"{c['bound-by-bin-setup']} by bin/setup, {c['foreign']} foreign, "
                                     f"{c['unbound']} unbound, {c['invalid']} invalid JSON",
                                     "fix or remove the invalid agent files" if c["invalid"] else "",
                                     section=sec))
            if s["stale"]:
                rows.append(output.check(f"stale launcher paths in {d}", output.WARN,
                                         f"{len(s['stale'])} entries point at another or a missing launcher",
                                         "neptune-memory harness refresh kiro-cli --repoint-only", section=sec))
            if s.get("no_tool_hooks"):
                rows.append(output.check(f"tool-call capture in {d}", output.WARN,
                                         f"{len(s['no_tool_hooks'])} bound agents have no preToolUse/postToolUse "
                                         "hooks: their tool calls and token use are not recorded",
                                         "neptune-memory harness refresh kiro-cli", section=sec))
        if os.environ.get("NEPTUNE_GRAPH_ID", "").strip():
            rows.append(output.check("NEPTUNE_GRAPH_ID", output.WARN,
                                     "exported, but harness bindings ignore it (they use the registry)",
                                     "neptune-memory graph import", section=sec))
        return rows


ADAPTER = KiroCliAdapter()
