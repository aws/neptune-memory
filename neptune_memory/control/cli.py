# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``neptune-memory`` — the NeptuneMemory control center CLI.

Core commands live here (``graph``, ``scope``, ``version`` and the hidden
launch contract ``mcp serve`` / ``hook``). The rest are pluggable modules,
each exposing ``register(subparsers)``: a module that fails to import
registers a stub that says so, so one broken command never takes the whole
CLI (and with it ``doctor``) down.

Exit codes: 0 ok · 1 failed / checks found errors · 2 usage · 78 not configured.

@module neptune_memory.control.cli
"""

from __future__ import annotations

import argparse
import importlib
import os
import sys

from . import CONTROL_SCHEMA_VERSION, output, paths, registry, session

#: Command modules, in help order. Each exposes ``register(subparsers)``.
COMMAND_MODULES = (
    "setup_cmd",
    "doctor",
    "status",
    "harness",
    "mcpmgmt",
    "update",
    "daemon",
    "services",
    "uninstall",
)

# The commands each COMMAND_MODULES entry registers, as (parser, name) with
# parser "top" for `neptune-memory <name>` and "mcp" for `neptune-memory mcp
# <name>`. A module's name is not its command name (services registers
# supervisor/index/telemetry/dispatch), so when a module fails to import every
# command it would have registered gets its own "(unavailable: ...)" stub
# instead of a ghost command named after the module. Keep in
# step with each module's register; a test pins this table against them.
MODULE_COMMANDS = {
    "setup_cmd": (("top", "setup"),),
    "doctor": (("top", "doctor"),),
    "status": (("top", "status"), ("top", "logs")),
    "harness": (("top", "harness"),),
    "mcpmgmt": (("mcp", "catalog"), ("mcp", "list"), ("mcp", "add"), ("mcp", "remove")),
    "update": (("top", "update"),),
    "daemon": (("top", "daemon"),),
    "services": (("top", "supervisor"), ("top", "index"), ("top", "telemetry"), ("top", "dispatch")),
    "uninstall": (("top", "uninstall"),),
}

EX_OK, EX_FAIL, EX_USAGE, EX_CONFIG = 0, 1, 2, 78


def _version_info() -> dict:
    import re
    import subprocess

    from .checkout import git_argv, git_env

    root = paths.checkout_root()
    info = {"package": "", "server_version": "", "checkout": str(root) if root else "",
            "git_sha": "", "git_branch": "", "control_schema": CONTROL_SCHEMA_VERSION}
    if root:
        try:
            m = re.search(r'^version\s*=\s*"([^"]+)"', (root / "pyproject.toml").read_text(), re.M)
            info["package"] = m.group(1) if m else ""
        except OSError:
            pass
        try:
            m = re.search(r'^SERVER_VERSION\s*=\s*"([^"]+)"',
                          (root / "neptune_memory" / "graph.py").read_text(), re.M)
            info["server_version"] = m.group(1) if m else ""
        except OSError:
            pass
        for key, args in (("git_sha", ["rev-parse", "--short=12", "HEAD"]),
                          ("git_branch", ["rev-parse", "--abbrev-ref", "HEAD"])):
            try:
                # Hardened like every control-center git call into a checkout
                #: `status` reads this, so no fsmonitor/hooks.
                out = subprocess.run(git_argv(root, *args), capture_output=True,
                                     text=True, timeout=5, check=False, env=git_env())
                info[key] = out.stdout.strip() if out.returncode == 0 else ""
            except (OSError, subprocess.SubprocessError):
                pass
    else:
        try:
            from importlib.metadata import version

            info["package"] = version("neptune-memory")
        except Exception:
            pass
    return info


def cmd_version(args) -> int:
    info = _version_info()
    if args.json:
        output.emit_json({"version": info})
        return EX_OK
    print(f"neptune-memory {info['package'] or '?'}"
          + (f" ({info['git_branch']} {info['git_sha']})" if info["git_sha"] else ""))
    if info["checkout"]:
        print(f"  checkout: {info['checkout']}")
    if info["server_version"]:
        print(f"  server:   {info['server_version']}")
    return EX_OK


# ---------------------------------------------------------------------- graph


def _entry_from_args(args) -> dict:
    entry = {"graph_id": args.graph_id, "aws_region": args.region or "", "aws_profile": args.profile or "",
             "account_id": args.account or "", "iam_role": args.role or "",
             "aws_provider": args.provider or "", "s3_bucket": args.bucket or "",
             "endpoint_url": args.endpoint_url or "", "episode_storage": args.storage or "both",
             "supervisor": not args.no_supervisor}
    return registry.validate_entry(entry)


def cmd_graph_add(args) -> int:
    try:
        entry = _entry_from_args(args)
        registry.validate_alias(args.alias)
    except registry.RegistryError as exc:
        output.error(str(exc))
        return EX_USAGE
    if not args.no_verify and entry.get("graph_id") == "local":
        # The local test graph (the repo's Neptune sidecar): there is nothing
        # on AWS to verify, and the preflight would probe AWS with your
        # credentials. Doctor skips it the same way.
        print("graph local is the local test graph: not verified against AWS")
    elif not args.no_verify:
        from . import pkgcli

        pf = pkgcli.preflight(entry)
        failed = [c for c in pf.get("checks", []) if not c.get("ok")]
        graph_ok = any(c.get("name") == "graph" and c.get("ok") for c in pf.get("checks", []))
        if pf.get("error") or not graph_ok:
            output.error(f"cannot reach graph {entry['graph_id']} in {entry['aws_region']}: "
                         + (pf.get("error") or "; ".join(f"{c.get('name')}: {c.get('detail')}" for c in failed)),
                         "check the id, region and profile (or pass --no-verify to register it anyway)")
            for step in pf.get("human_steps", []) or []:
                sys.stderr.write(f"    {step.get('command', '')}  # {step.get('why', '')}\n")
            return EX_FAIL
        entry["verified_at"] = __import__("time").strftime("%Y-%m-%dT%H:%M:%SZ", __import__("time").gmtime())
    try:
        registry.add_graph(args.alias, entry, make_current=True if args.use else None, replace=args.replace)
    except registry.RegistryError as exc:
        output.error(str(exc))
        return EX_FAIL
    data = registry.load()
    print(f"added graph {args.alias} ({entry['graph_id']}, {entry['aws_region']})"
          + (" — now the current graph" if data.get("current_graph") == args.alias else ""))
    # botocore's order: AWS_DEFAULT_PROFILE before AWS_PROFILE.
    var = next((v for v in ("AWS_DEFAULT_PROFILE", "AWS_PROFILE") if (os.environ.get(v) or "").strip()), "")
    shell_profile = (os.environ.get(var) or "").strip() if var else ""
    if shell_profile and not entry.get("aws_profile") and entry.get("graph_id") != "local":
        # "Ambient" differs per component: harnesses started from this shell
        # inherit the profile, supervisors and the daemon do not.
        print(f"note: no profile recorded, so each process uses its own credentials — this shell's "
              f"{var}={shell_profile} is not seen by supervisors or the daemon. To pin it, re-run "
              f"this command with --profile {shell_profile} --replace")
    return EX_OK


def cmd_graph_list(args) -> int:
    try:
        data = registry.load()
    except registry.RegistryError as exc:
        output.error(str(exc))
        return EX_FAIL
    res = registry.resolve(harness="")
    if args.json:
        output.emit_json({"current": data.get("current_graph", ""), "resolved": {
            "alias": res.alias, "source": res.source, "graph_id": res.entry.get("graph_id", ""),
            "error": res.error}, "graphs": {
            a: {k: e.get(k, "") for k in ("graph_id", "aws_region", "aws_profile", "account_id",
                                          "iam_role", "episode_storage", "supervisor", "endpoint_url")}
            for a, e in sorted(data["graphs"].items())}})
        return EX_OK
    if not data["graphs"]:
        print("no graphs registered — run `neptune-memory setup` or `neptune-memory graph add`")
        return EX_OK
    for alias, e in sorted(data["graphs"].items()):
        mark = "*" if alias == data.get("current_graph") else " "
        prof = e.get("aws_profile") or "(ambient credentials)"
        print(f"{mark} {alias:<16} {e.get('graph_id', ''):<16} {e.get('aws_region', ''):<11} {prof}")
    return EX_OK


def cmd_graph_use(args) -> int:
    try:
        registry.use_graph(args.alias)
    except registry.RegistryError as exc:
        output.error(str(exc))
        return EX_FAIL
    print(f"current graph: {args.alias} (new MCP servers and hooks pick it up on their next start)")
    return EX_OK


def cmd_graph_remove(args) -> int:
    if args.force:
        # --force unbinds directories and may drop the current graph: show
        # what it will do and confirm first, like `uninstall` and `doctor --fix`.
        try:
            data = registry.load()
        except registry.RegistryError as exc:
            output.error(str(exc))
            return EX_FAIL
        bound = sorted(d for d, b in (data.get("bindings") or {}).items()
                       if isinstance(b, dict) and b.get("graph") == args.alias)
        is_current = data.get("current_graph") == args.alias
        if (bound or is_current) and args.alias in (data.get("graphs") or {}):
            print(f"graph remove --force {args.alias} will:")
            if is_current:
                print(f"  stop using {args.alias} as the current graph")
            for d in bound:
                print(f"  unbind {d} (and remove its scope-id file when the control center wrote it)")
            if not args.yes:
                if not sys.stdin.isatty():
                    output.error("refusing to unbind without confirmation — re-run with --yes")
                    return EX_USAGE
                try:
                    answer = input("Proceed? [y/N] ").strip().lower()
                except EOFError:
                    answer = ""
                if answer not in ("y", "yes"):
                    print("nothing changed")
                    return EX_USAGE
    try:
        unbound = registry.remove_graph(args.alias, force=args.force)
    except registry.RegistryError as exc:
        output.error(str(exc))
        return EX_FAIL
    print(f"removed graph {args.alias}")
    for d, file_kept in unbound:
        print(f"  unbound {d}" + (" (its scope-id file is kept: the control center did not write it, or "
                                  "another binding uses it)" if file_kept else ""))
    return EX_OK


def cmd_graph_current(args) -> int:
    res = registry.resolve(flag_alias=args.graph or "", harness=args.harness or "")
    if args.json:
        output.emit_json({"alias": res.alias, "source": res.source, "graph_id": res.entry.get("graph_id", ""),
                          "ok": res.ok, "detail": res.describe()})
        return EX_OK if res.ok else EX_CONFIG
    print(res.describe())
    env_id = os.environ.get("NEPTUNE_GRAPH_ID", "")
    if env_id and res.source != "env-id":
        print(f"  note: NEPTUNE_GRAPH_ID={env_id} is exported but harness bindings ignore it; "
              "run `neptune-memory graph import` to register it")
    return EX_OK if res.ok else EX_CONFIG


def cmd_graph_import(args) -> int:
    """Register graphs this host already uses: the exported env and the KiroCrew app config."""
    from . import importers

    skipped: list = []
    found = importers.discover(skipped=skipped)
    for sk in skipped:  # a config or exported graph that cannot be used
        print(f"  skipped {sk['file']} ({sk['reason']})")
    if not found:
        print("nothing to import (no NEPTUNE_GRAPH_ID exported, no KiroCrew app config)")
        return EX_OK
    if not args.yes and not sys.stdin.isatty():
        # No terminal to ask on: show the plan and refuse, as `doctor --fix`
        # does, instead of registering every candidate without consent.
        for cand in found:
            print(f"  would register {cand['alias']}: {cand['entry']['graph_id']} "
                  f"({cand['entry'].get('aws_region')}) from {cand['source']}")
        output.error("refusing to register graphs without confirmation — re-run with --yes")
        return EX_USAGE
    added = 0
    try:
        data = registry.load()
    except registry.RegistryError as exc:
        output.error(str(exc))
        return EX_FAIL
    for cand in found:
        known = registry.alias_for_graph_id(data, cand["entry"]["graph_id"])
        if known:
            print(f"  {cand['entry']['graph_id']}: already registered as {known}")
            continue
        print(f"  {cand['alias']}: {cand['entry']['graph_id']} ({cand['entry'].get('aws_region')}) "
              f"from {cand['source']}")
        if cand.get("note"):  # e.g. a malformed exported region
            print(f"    note: {cand['note']}")
        if not args.yes and sys.stdin.isatty():
            if input("    register it? [Y/n] ").strip().lower() not in ("", "y", "yes"):
                continue
        # Each candidate's region is only a guess: find the one the graph
        # answers in.
        ver = importers.verify(cand["entry"], region_explicit=cand.get("region_explicit", False))
        entry = ver["entry"]
        if ver["verified"]:
            print(f"    verified: {ver['detail']}")
        else:
            print(f"    unverified ({ver['detail'] or 'no check ran'}) — registered with region "
                  f"{entry['aws_region']}; `neptune-memory doctor` checks it later")
        try:
            registry.add_graph(cand["alias"], entry)
            added += 1
        except registry.RegistryError as exc:
            output.error(str(exc))
    print(f"imported {added} graph(s)")
    return EX_OK


# ---------------------------------------------------------------------- scope


def _resolved_for_cli(args) -> registry.Resolved:
    res = registry.resolve(flag_alias=getattr(args, "graph", "") or "", harness="")
    if not res.ok:
        output.error(res.describe())
    return res


def cmd_scope_list(args) -> int:
    from . import pkgcli

    res = _resolved_for_cli(args)
    if not res.ok:
        return EX_CONFIG
    try:
        scopes = pkgcli.list_scopes(res.entry)
    except pkgcli.PackageCliError as exc:
        output.error(f"cannot list scopes: {exc}", "run `neptune-memory doctor`")
        return EX_FAIL
    if args.json:
        output.emit_json({"graph": res.alias, "scopes": scopes})
        return EX_OK
    by_parent: dict = {}
    for s in scopes:
        by_parent.setdefault(s.get("parent"), []).append(s)

    def _walk(parent, depth):
        for s in sorted(by_parent.get(parent, []), key=lambda x: str(x.get("label"))):
            print(f"{'  ' * depth}{str(s.get('id', '')).replace('scope/', ''):<16} {s.get('label', '')}"
                  f"  [{s.get('kind', '')}]")
            _walk(s.get("id"), depth + 1)

    _walk(None, 0)
    return EX_OK


def cmd_scope_bind(args) -> int:
    res = _resolved_for_cli(args)
    if not res.ok:
        return EX_CONFIG
    if not res.alias:
        output.error("the resolved graph has no alias in the registry",
                     "run `neptune-memory graph import` (or pass --graph ALIAS)")
        return EX_FAIL
    directory = os.path.abspath(args.dir or os.getcwd())
    try:
        scope = registry.validate_scope(args.scope)
    except registry.RegistryError as exc:
        output.error(str(exc))
        return EX_USAGE
    if not args.no_verify:
        from . import pkgcli

        try:
            known = {s.get("id") for s in pkgcli.list_scopes(res.entry)}
        except pkgcli.PackageCliError as exc:
            if res.entry.get("graph_id") == "local":  # Say why, not "--list-scopes exited 1"
                from .envbuild import LOCAL_GRAPH_ENDPOINT

                ep = res.entry.get("endpoint_url") or LOCAL_GRAPH_ENDPOINT
                output.error(f"cannot check the scope: the local test graph ({ep}) did not answer",
                             "start it, or pass --no-verify to bind anyway")
            else:
                output.error(f"cannot verify the scope exists in {res.alias}: {exc}",
                             "pass --no-verify to bind anyway")
            return EX_FAIL
        if scope not in known:
            output.error(f"{scope} is not a scope of graph {res.alias}",
                         "see `neptune-memory scope list` (or create it from your agent)")
            return EX_FAIL
    try:
        registry.bind(directory, scope, res.alias)
    except (registry.RegistryError, OSError) as exc:
        output.error(str(exc))
        return EX_FAIL
    _git_exclude(directory)
    print(f"bound {directory} → {scope} on graph {res.alias}")
    from .status import memory_here

    m = memory_here(directory)
    if m["on"]:
        print("  turns in this directory are now captured and get NeptuneMemory context")
    else:  # bound, but no harness acts on it yet
        print(f"  memory is still OFF here: no harness is bound ({m['remedy']})")
    return EX_OK


def _git_exclude(directory: str) -> None:
    """Keep the per-directory state out of `git status` (session.git_exclude)."""
    note = session.git_exclude(directory)
    if note:
        sys.stderr.write(f"note: {note}\n")


def cmd_scope_trust(args) -> int:
    res = _resolved_for_cli(args)
    if not res.ok:
        return EX_CONFIG
    if not res.alias:
        # _resolved_for_cli prints only when resolution fails; an env-id graph
        # resolves with no alias, so say why, as scope bind does.
        output.error("the resolved graph has no alias in the registry",
                     "run `neptune-memory graph import` (or pass --graph ALIAS)")
        return EX_CONFIG
    directory = os.path.abspath(args.dir or os.getcwd())
    try:
        rec = registry.trust(directory, res.alias)
    except (registry.RegistryError, OSError) as exc:
        output.error(str(exc))
        return EX_FAIL
    print(f"trusted {directory} → {rec['scope']} on graph {res.alias}")
    return EX_OK


def cmd_scope_unbind(args) -> int:
    directory = os.path.abspath(args.dir or os.getcwd())
    kept: list = []
    found = registry.unbind(directory, remove_file=not args.keep_file, kept=kept)
    if found:
        print(f"unbound {directory}" + (" (its scope-id file is kept: the control center did not write it, "
                                        "another binding uses it, or it was rewritten since)" if kept else ""))
        return EX_OK
    b = registry.binding_for(directory)
    if b.bound and b.directory != registry._dir_key(directory):  # noqa: SLF001
        # Covered by a parent's binding: say where it comes from.
        print(f"{directory} has no binding of its own; memory is on here via {b.directory} "
              f"(`neptune-memory scope unbind {b.directory}` turns it off for that whole tree)")
    else:
        print(f"{directory} was not bound")
    return EX_OK


def cmd_scope_show(args) -> int:
    from .status import memory_here, memory_text

    directory = os.path.abspath(args.dir or os.getcwd())
    m = memory_here(directory)
    b = m["binding"]
    res = registry.resolve(cwd=directory, harness="cli-show")
    if args.json:
        # "directory" is the one asked about; "via" names the binding's own
        # directory when it covers this one from above.
        output.emit_json({"directory": m["asked"], "state": b.state, "scope": b.scope, "graph": b.graph,
                          "memory": "on" if m["on"] else "off", "harnesses": m["harnesses"],
                          "via": m["via"], "resolved_graph": res.alias, "resolved_source": res.source})
        return EX_OK
    # ON only when a harness will act on the binding.
    print(memory_text(m))
    return EX_OK


# ------------------------------------------------------------- launch contract


def cmd_mcp_serve(args) -> int:
    from . import launch

    return launch.mcp_serve(graph_alias=args.graph or "", agent=args.agent or "",
                            harness=args.harness or "cli", argv_tail=args.server_args or ())


def cmd_hook(args) -> int:
    from . import launch

    return launch.run_hook(args.event, graph_alias=args.graph or "", agent=args.agent or "",
                           harness=args.harness or "cli")


# ----------------------------------------------------------------- the parser


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # exit 2 with the uniform error shape
        self.print_usage(sys.stderr)
        output.error(message)
        sys.exit(EX_USAGE)


def _add_json(p):
    p.add_argument("--json", action="store_true", help="machine-readable output")


def build_parser() -> argparse.ArgumentParser:
    p = _Parser(prog="neptune-memory",
                description="NeptuneMemory control center: setup, doctor, graphs, harness bindings, "
                            "updates and the background daemon.")
    p.add_argument("--version", action="store_true", help="print the version and exit")
    sub = p.add_subparsers(dest="command", metavar="<command>", parser_class=_Parser)

    v = sub.add_parser("version", help="version, checkout and git revision")
    _add_json(v)
    v.set_defaults(func=cmd_version)

    # graph
    g = sub.add_parser("graph", help="manage registered graphs (multi-graph)")
    gs = g.add_subparsers(dest="graph_cmd", metavar="<action>", parser_class=_Parser)
    ga = gs.add_parser("add", help="register a graph under an alias")
    ga.add_argument("alias", help="name to register the graph under")
    ga.add_argument("--graph-id", required=True, help="Neptune Analytics graph id (g-…)")
    ga.add_argument("--region", default="", help="AWS region (default: us-east-1)")
    ga.add_argument("--profile", default="", help="named AWS profile for this graph")
    ga.add_argument("--account", default="", help="AWS account id (sandbox credential hint)")
    ga.add_argument("--role", default="", help="IAM role (sandbox credential hint)")
    ga.add_argument("--provider", default="", help="credential provider name, for agent runtimes that broker credentials")
    ga.add_argument("--bucket", default="", help="S3 bucket override (default neptune-memory-<graph-id>)")
    ga.add_argument("--endpoint-url", default="", help="local test endpoint only (http://localhost:PORT)")
    ga.add_argument("--storage", choices=registry.STORAGE_MODES, default="both",
                    help="where episodes are written: local JSONL, the graph, or both")
    ga.add_argument("--no-supervisor", action="store_true", help="the daemon does not run a supervisor for it")
    ga.add_argument("--use", action="store_true", help="make it the current graph")
    ga.add_argument("--replace", action="store_true", help="overwrite an existing alias")
    ga.add_argument("--no-verify", action="store_true", help="skip the reachability preflight")
    ga.set_defaults(func=cmd_graph_add)
    gl = gs.add_parser("list", help="list graphs (* marks the current one)")
    _add_json(gl)
    gl.set_defaults(func=cmd_graph_list)
    gu = gs.add_parser("use", help="set the current graph")
    gu.add_argument("alias")
    gu.set_defaults(func=cmd_graph_use)
    gr = gs.add_parser("remove", help="unregister a graph")
    gr.add_argument("alias")
    gr.add_argument("--force", action="store_true",
                    help="remove it even when current, and unbind the directories bound to it")
    gr.add_argument("--yes", action="store_true",
                    help="with --force: do not ask before unbinding (required without a terminal)")
    gr.set_defaults(func=cmd_graph_remove)
    gc = gs.add_parser("current", help="which graph a session here would use, and why")
    gc.add_argument("--graph", default="")
    gc.add_argument("--harness", default="", help="resolve as a harness launch would")
    _add_json(gc)
    gc.set_defaults(func=cmd_graph_current)
    gi = gs.add_parser("import", help="register graphs this host already uses")
    gi.add_argument("--yes", action="store_true")
    gi.set_defaults(func=cmd_graph_import)
    g.set_defaults(func=lambda a: (g.print_help(), EX_USAGE)[1])

    # scope
    s = sub.add_parser("scope", help="bind directories to memory scopes")
    ss = s.add_subparsers(dest="scope_cmd", metavar="<action>", parser_class=_Parser)
    sl = ss.add_parser("list", help="scopes in the current graph")
    sl.add_argument("--graph", default="")
    _add_json(sl)
    sl.set_defaults(func=cmd_scope_list)
    sb = ss.add_parser("bind", help="bind a directory (default: cwd) to a scope")
    sb.add_argument("scope", help="S-<hex>, scope/S-<hex> or a scope IRI")
    sb.add_argument("--dir", default="", help="directory to bind (default: the current one)")
    sb.add_argument("--graph", default="", help="graph alias (default: the current graph)")
    sb.add_argument("--no-verify", action="store_true", help="do not check the scope exists")
    sb.set_defaults(func=cmd_scope_bind)
    st = ss.add_parser("trust", help="trust an existing scope-id file (written by tmux tooling)")
    st.add_argument("--dir", default="")
    st.add_argument("--graph", default="")
    st.set_defaults(func=cmd_scope_trust)
    su = ss.add_parser("unbind", help="remove a directory's binding")
    su.add_argument("--dir", default="")
    su.add_argument("--keep-file", action="store_true", help="leave the scope-id file in place")
    su.set_defaults(func=cmd_scope_unbind)
    sw = ss.add_parser("show", help="is memory on in this directory?")
    sw.add_argument("--dir", default="")
    _add_json(sw)
    sw.set_defaults(func=cmd_scope_show)
    # Bare `scope` is `scope show` for the cwd: give it show's own defaults,
    # which only the `show` subparser defines.
    s.set_defaults(func=cmd_scope_show, dir="", json=False)

    # launch contract (hidden from help: harnesses run these, people don't)
    m = sub.add_parser("mcp", help="MCP servers on the NeptuneMemory agents (catalog, add, list, remove)")
    ms = m.add_subparsers(dest="mcp_cmd", metavar="<action>", parser_class=_Parser)
    serve = ms.add_parser("serve", help=argparse.SUPPRESS)
    serve.add_argument("--graph", default="")
    serve.add_argument("--agent", default="")
    serve.add_argument("--harness", default="")
    serve.add_argument("server_args", nargs=argparse.REMAINDER)
    serve.set_defaults(func=cmd_mcp_serve)
    ms._choices_actions = [a for a in ms._choices_actions if a.dest != "serve"]  # as for `hook` below
    m.set_defaults(func=lambda a: (m.print_help(), EX_USAGE)[1], _mcp_sub=ms)

    h = sub.add_parser("hook", help=argparse.SUPPRESS)
    h.add_argument("event")
    h.add_argument("--graph", default="")
    h.add_argument("--agent", default="")
    h.add_argument("--harness", default="")
    h.set_defaults(func=cmd_hook)
    # argparse still lists a SUPPRESSed sub-command's name; drop its row.
    sub._choices_actions = [a for a in sub._choices_actions if a.dest != "hook"]

    for name in COMMAND_MODULES:
        try:
            mod = importlib.import_module(f"neptune_memory.control.{name}")
            mod.register(sub, ms)
        except Exception as exc:  # one broken module never takes the CLI down
            _stub(sub, name, exc, ms)
    try:
        from . import autobind

        autobind.attach(sub)  # harness sync|auto|ignore|unignore
    except Exception:  # noqa: BLE001 — the harness command still works without them
        pass
    return p


def _stub(sub, name: str, exc: Exception, mcp_sub=None) -> None:
    """Register an "(unavailable: ...)" stub for each command module *name*
    would have registered (MODULE_COMMANDS), skipping any it registered before
    failing. A module missing from the table stubs its own name."""
    for where, cmd in MODULE_COMMANDS.get(name, (("top", name),)):
        parser = mcp_sub if where == "mcp" else sub
        if parser is None or cmd in parser.choices:
            continue
        full = f"mcp {cmd}" if where == "mcp" else cmd
        stub = parser.add_parser(cmd, help=f"(unavailable: {type(exc).__name__})")

        def _run(_args, _exc=exc, _full=full):
            output.error(f"the {_full} command is unavailable in this build: {_exc}")
            return EX_FAIL

        stub.set_defaults(func=_run)


class _HookArgvError(Exception):
    """A malformed hook argv: argparse must not print usage and exit 2."""


class _LaunchParser(argparse.ArgumentParser):
    def error(self, message):  # noqa: D401 — argparse hook
        raise _HookArgvError(message)


def _launch_parser(event: bool = False) -> argparse.ArgumentParser:
    fast = _LaunchParser(prog="neptune-memory", add_help=False)
    if event:
        fast.add_argument("event", nargs="?", default="")
    fast.add_argument("--graph", default="")
    fast.add_argument("--agent", default="")
    fast.add_argument("--harness", default="")
    return fast


def _hook_main(rest: list) -> int:
    """``neptune-memory hook …``: always exit 0 with nothing on stderr, even for
    an argv no adapter writes."""
    try:
        args, _extra = _launch_parser(event=True).parse_known_args(rest)
        return cmd_hook(args)
    except BaseException as exc:  # noqa: BLE001 — the contract outranks any error
        try:
            from . import launch

            launch._log(f"hook argv {rest!r}: {type(exc).__name__}: {exc} (no-op)")
        except BaseException:  # noqa: BLE001
            pass
        return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # The launch contract is on every turn's path: dispatch it without building
    # the whole parser (and importing every command module).
    if argv[:1] == ["hook"]:
        return _hook_main(argv[1:])
    if argv[:2] == ["mcp", "serve"]:
        fast = _launch_parser()
        # _LaunchParser raises instead of exiting; a malformed argv here is a
        # usage error (EX_USAGE), never a traceback.
        try:
            args, extra = fast.parse_known_args(argv[2:])
        except _HookArgvError as exc:
            output.error(f"mcp serve: {exc}")
            return EX_USAGE
        args.server_args = [a for a in extra if a != "--"]
        return cmd_mcp_serve(args)
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "version", False) and not getattr(args, "command", None):
        args.json = False
        return cmd_version(args)
    func = getattr(args, "func", None)
    if func is None:
        parser.print_help()
        return EX_USAGE
    try:
        rc = func(args)
    except KeyboardInterrupt:
        return 130
    return int(rc or 0)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
