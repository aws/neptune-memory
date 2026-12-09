# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``neptune-memory setup`` — one guided path from a checkout to "memory works".

Interactive on a terminal, scriptable with flags (``--yes``). Each step is
idempotent, so re-running ``setup`` repairs a half-finished install.

1. Preflight — interpreter, git (only ``update`` needs it: a missing git is
   a warning), which harnesses are on this machine.
2. Install — the checkout's venv (created/repaired) and the PATH launchers.
3. Graph — keep the current one, import what the host already uses
   (``graph import``), or register ``--graph-id``; verified with a preflight.
4. Graph bootstrap — schema, S3 bucket, S3Vectors index, log groups:
   ``bin/setup --bootstrap-only`` (the harness-neutral half of bin/setup).
5. Harnesses — every kiro-cli / Claude Code installation found is bound
   (autobind), and auto-bind stays on so harnesses and agents that appear
   later are bound too. Opt out with ``--skip-harness``/``--no-auto-bind``.
6. Project — optionally bind this directory to a scope.
7. Daemon — installed by default (it runs the later syncs); ``--no-daemon``.
8. Doctor — a summary and the next command to run.

@module neptune_memory.control.setup_cmd
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys

from . import checkout, output, paths, registry

EX_OK, EX_FAIL, EX_USAGE, EX_CONFIG = 0, 1, 2, 78


def _say(msg: str) -> None:
    print(msg, flush=True)


def _ask(question: str, *, default: bool, yes: bool) -> bool:
    if yes:
        return True
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return default
    hint = "[Y/n]" if default else "[y/N]"
    try:
        answer = input(f"{question} {hint} ").strip().lower()
    except EOFError:
        return default
    return default if not answer else answer in ("y", "yes")


def _prompt(question: str, default: str = "") -> str:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return default
    try:
        answer = input(f"{question}" + (f" [{default}]" if default else "") + ": ").strip()
    except EOFError:
        return default
    return answer or default


def adapter_opts(**overrides) -> argparse.Namespace:
    from .adapters.base import make_opts

    return make_opts(**overrides)


# ------------------------------------------------------------------- steps


def _pick_python() -> str:
    if (3, 10) <= sys.version_info[:2] < (3, 14):
        return sys.executable
    for cand in ("python3.13", "python3.12", "python3.11", "python3.10"):
        path = shutil.which(cand)
        if path:
            return path
    return ""


def _venv_healthy(py) -> bool:
    if py is None:
        return False
    try:
        r = subprocess.run([str(py), "-c", "import neptune_memory, boto3, mcp, yaml"],
                           capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def step_install(root, *, yes: bool) -> bool:
    py = paths.venv_python(root)
    if _venv_healthy(py):
        _say(f"  {output.glyph(output.OK)} venv ready ({py})")
    else:
        base = _pick_python()
        if not base:
            output.error("no Python 3.10-3.13 found to create the venv",
                         "install one and re-run setup: macOS `brew install python@3.12`, "
                         "Amazon Linux 2023 `sudo dnf install python3.12`, "
                         "Debian/Ubuntu `sudo apt install python3.12 python3.12-venv`")
            return False
        if not _ask(f"Create/repair the venv at {root / '.venv'} (pip install -e .)?", default=True, yes=yes):
            return False
        _say(f"  creating venv with {base} …")
        steps = [[base, "-m", "venv", "--clear", str(root / ".venv")],
                 [str(root / ".venv" / "bin" / "python3"), "-m", "pip", "install", "-q", "--upgrade", "pip"],
                 [str(root / ".venv" / "bin" / "python3"), "-m", "pip", "install", "-q", "-e", str(root)]]
        for argv in steps:
            r = subprocess.run(argv, cwd=str(root), capture_output=True, text=True, check=False)
            if r.returncode != 0:
                output.error(f"`{' '.join(argv[:4])} …` failed: {(r.stderr or r.stdout).strip()[-400:]}")
                return False
        _say(f"  {output.glyph(output.OK)} venv created")
    return True


def _interactive() -> bool:
    return output.attended()


def _ask_tty(question: str) -> bool:
    """A question only a person at a terminal can answer yes to (``--yes`` and
    no terminal both mean no)."""
    if not _interactive():
        return False
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def _run_install_launchers(root, flag: str) -> subprocess.CompletedProcess:
    return subprocess.run([str(paths.venv_python(root)), str(root / "bin" / "install-launchers"), flag],
                          capture_output=True, text=True, check=False)


def step_launchers(root, *, yes: bool, repoint: bool = False) -> None:
    """Link the bare-name launchers. Links owned by ANOTHER NeptuneMemory
    checkout (e.g. the KiroCrew app's clone) are kept unless the user asks to
    move them."""
    r = _run_install_launchers(root, "--repoint" if repoint else "--keep-foreign")
    kept = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip().startswith("kept")]
    if kept and not yes and _ask_tty(f"{len(kept)} launcher(s) in {paths.local_bin()} point at another "
                                     "NeptuneMemory checkout. Repoint them to this one?"):
        r = _run_install_launchers(root, "--repoint")
        kept = []
    _say(f"  {output.glyph(output.OK if r.returncode == 0 else output.WARN)} launchers "
         + ("installed in ~/.local/bin" if r.returncode == 0 else f"not installed: {r.stderr.strip()[-200:]}"))
    for ln in kept:
        _say(f"    {ln}")
    if kept:
        _say("    (setup --repoint-launchers moves them to this checkout)")
    if str(paths.local_bin()) not in os.environ.get("PATH", "").split(os.pathsep):
        _say(f"    note: add {paths.local_bin()} to PATH to run `neptune-memory` by name")


def step_worker_agent(root) -> bool:
    """Write the checkout-local agent config supervisor workers run:
    without it bin/worker-loop fails every task it claims. ``workeragent``
    keeps a config bin/setup (or anyone else) wrote."""
    from . import workeragent

    res = workeragent.ensure(root)
    glyph = output.OK if res["ok"] else output.WARN
    _say(f"  {output.glyph(glyph)} worker agent config {res['path'] or ''}: {res['detail']}".rstrip())
    return bool(res["ok"])


def step_graph(args) -> str:
    """Make sure a graph resolves; returns its alias ('' on failure)."""
    from . import cli, importers

    data = registry.load()
    if args.graph_id:
        alias = args.alias or "default"
        ns = argparse.Namespace(alias=alias, graph_id=args.graph_id, region=args.region, profile=args.profile,
                                account=args.account, role=args.role, provider=args.provider, bucket="",
                                endpoint_url="", storage="both", no_supervisor=False, use=True,
                                replace=args.replace, no_verify=args.no_verify)
        if alias in data["graphs"] and not args.replace:
            have = (data["graphs"][alias] or {}).get("graph_id", "")
            if have != args.graph_id:
                # Never set up against the OLD graph while the
                # user asked for a different one. Register/bind nothing.
                output.error(f"graph alias '{alias}' is registered to {have or '(no graph id)'}, "
                             f"not {args.graph_id}",
                             f"pass --replace to repoint '{alias}' at {args.graph_id}, "
                             f"or --alias NAME to register {args.graph_id} under another name")
                return ""
            # The alias is registered to the graph asked for.
            # Make it current, as a new registration does (use=True), so
            # launches resolve to it rather than to whatever was current.
            was = data.get("current_graph") or ""
            if was != alias:
                registry.use_graph(alias)
                _say(f"  graph {alias} already registered; now the current graph"
                     + (f" (was {was})" if was else ""))
            else:
                _say(f"  graph {alias} already registered")
        elif cli.cmd_graph_add(ns) != EX_OK:
            return ""
        return alias
    if data.get("current_graph"):
        _say(f"  {output.glyph(output.OK)} current graph: {data['current_graph']}")
        return data["current_graph"]
    skipped: list = []
    found = importers.discover(skipped=skipped)
    for sk in skipped:  # a config found but not usable is named, as `graph import` does
        _say(f"  {output.glyph(output.WARN)} skipped {sk['file']} ({sk['reason']})")
    for cand in found:
        e = cand["entry"]
        if not _ask(f"Register graph {e['graph_id']} ({e['aws_region']}) found in {cand['source']} "
                    f"as '{cand['alias']}'?", default=True, yes=args.yes):
            continue
        if not args.no_verify:
            # Same rule as `graph import`: take the region the graph answers in.
            # An explicit region (even the default one) is kept when unverified.
            ver = importers.verify(e, region_explicit=bool(cand.get("region_explicit")))
            e = ver["entry"]
            if not ver["verified"]:
                _say(f"  {output.glyph(output.WARN)} {e['graph_id']} is not reachable right now "
                     f"({ver['detail'] or 'graph check failed'}); registering it unverified in {e['aws_region']}")
        registry.add_graph(cand["alias"], e, make_current=True)
        _say(f"  {output.glyph(output.OK)} registered {cand['alias']}")
        return cand["alias"]
    gid = _prompt("Neptune Analytics graph id (g-…)")
    if not gid:
        output.error("no graph configured", "re-run with --graph-id g-… [--region …] [--profile …]")
        return ""
    args.graph_id = gid
    args.region = args.region or _prompt("Region", registry.DEFAULT_REGION)
    args.profile = args.profile or _prompt("AWS profile (blank for ambient credentials)")
    return step_graph(args)


def _say_region(args, alias: str) -> None:
    """Show the chosen region and where it came from."""
    try:
        entry = registry.load()["graphs"].get(alias) or {}
    except registry.RegistryError:
        return
    region = entry.get("aws_region") or registry.DEFAULT_REGION
    if getattr(args, "region", "") and args.region == region:
        why = "--region"
    elif entry.get("verified_at"):
        why = "verified"
    elif region == registry.DEFAULT_REGION:
        why = "default"
    else:
        why = "registered"
    _say(f"  region: {region} ({why})")


def step_bootstrap(root, alias: str, *, yes: bool) -> bool:
    from . import envbuild

    entry = registry.validate_entry(registry.load()["graphs"][alias])
    if entry.get("graph_id") == "local":
        _say("  graph bootstrap skipped for the local test graph")
        return True
    # The bootstrap also installs the per-user episode-index daemon: the
    # prompt names it, as the README does.
    if not _ask(f"Bootstrap graph {entry['graph_id']} (schema, S3 bucket, S3Vectors index; idempotent) "
                "and install the episode-index daemon (systemd --user unit or launchd agent; "
                "on systemd also loginctl enable-linger)?",
                default=True, yes=yes):
        return True
    env = envbuild.build(entry, purpose="mcp")
    env.pop("NEPTUNE_MEMORY_HOME", None)
    argv = [str(paths.venv_python(root)), str(root / "bin" / "setup"), "--bootstrap-only",
            "--graph-id", entry["graph_id"], "--region", entry["aws_region"]]
    r = subprocess.run(argv, cwd=str(root), env=env, capture_output=True, text=True, check=False)
    tail = [ln for ln in (r.stdout or "").splitlines() if ln.strip()][-6:]
    for ln in tail:
        _say(f"    {ln.strip()}")
    if r.returncode != 0:
        output.error("graph bootstrap failed", "check credentials with `neptune-memory doctor`, then re-run setup")
        return False
    return True


def check_embedding_selection(entry: dict, config: dict, runtime: dict) -> dict:
    """Run ``neptune-memory-embeddings --check`` for *config* on *entry*'s graph
    (its recorded identity and one test embedding, in the graph's Region),
    from a temporary copy of the configuration. Returns the report; raises
    EmbeddingError naming the failure and its fix."""
    import json
    import tempfile

    from neptune_memory.embedding_providers import CONFIG_ENV, EmbeddingError
    from . import pkgcli

    with tempfile.TemporaryDirectory(prefix="nm-embedding-check-") as tmp:
        candidate = os.path.join(tmp, "embedding-config.json")
        with open(candidate, "x", encoding="utf-8") as stream:
            json.dump(config, stream)
        check_entry = {**entry, "embedding_env": {CONFIG_ENV: candidate, **runtime}}
        try:
            code, report = pkgcli.run_json("neptune-memory-embeddings", ["--check", "--json"],
                                           entry=check_entry, timeout_s=90)
        except pkgcli.PackageCliError as exc:
            raise EmbeddingError(f"the embedding check could not run: {exc}") from exc
    if code != 0 or not report.get("ok"):
        raise EmbeddingError(report.get("error") or f"the embedding check failed (exit {code})")
    _say(f"  embedding check passed: {report.get('identity')} in {report.get('region')}")
    return report


def step_embeddings(args, alias: str) -> bool:
    """Persist provider settings per graph before bootstrap or harness binding."""
    from neptune_memory.embedding_providers import CONFIG_ENV, EmbeddingError
    from neptune_memory.embedding_providers import provider_class
    from neptune_memory.embedding_setup import select_config, write_config

    provider = getattr(args, "embedding_provider", None)
    source = getattr(args, "embedding_config", None)
    interactive = getattr(args, "choose_embedding_provider", False)
    entry = registry.validate_entry(registry.load()["graphs"][alias])
    previous = entry.get("embedding_env", {})
    # Re-running setup keeps this graph's saved choice. A configuration the
    # shell exports is never adopted: it may be another graph's.
    source = source or previous.get(CONFIG_ENV)
    if not source and not provider and not interactive:
        return True
    try:
        config = select_config(provider, source, interactive=interactive)
        if previous:
            # Refuse switching an existing pin, including if setup's managed
            # copy has been moved. Graph bootstrap adds the shared-state guard.
            from neptune_memory.embedding_providers import create_provider, read_config
            if create_provider(read_config(previous[CONFIG_ENV])).identity != create_provider(config).identity:
                raise EmbeddingError("Existing graph configuration selects another vector space; a "
                                     "re-embedding migration is required before switching")
        # Machine-local runtime settings the provider declares, from the saved
        # entry or this machine's shell.
        runtime = {}
        for key in provider_class(config["provider"]).runtime_env_keys:
            value = previous.get(key) or os.environ.get(key)
            if value:
                runtime[key] = value
        # Before either write: the graph's recorded identity and one test
        # embedding, as bin/setup's preflight does. A refused or broken
        # provider leaves no configuration file and no registry pin.
        if getattr(args, "no_verify", False):
            _say("  embedding check skipped (--no-verify)")
        else:
            check_embedding_selection(entry, config, runtime)
        destination = paths.control_dir() / "embeddings" / entry["graph_id"] / "embedding-config.json"
        path = write_config(destination, config)
        settings = registry.validate_embedding_env({CONFIG_ENV: str(path), **runtime})

        def save(data):
            current = data["graphs"][alias]
            if current["graph_id"] != entry["graph_id"] or current.get("embedding_env", {}) != previous:
                raise registry.RegistryError("Graph registration changed during embedding setup; re-run setup")
            current["embedding_env"] = settings

        registry.mutate(save)
    except (EmbeddingError, ValueError, OSError) as exc:
        output.error(f"embedding setup failed: {exc}")
        return False
    _say(f"  embedding provider: {config['provider']} ({path})")
    return True


def _say_notable(name: str, changes) -> None:
    from .harness import notable_changes

    for line in notable_changes(name, changes):
        _say(f"      {line}")


def _install_explicit(name: str, args) -> bool:
    from . import adapters
    from .adapters.base import AdapterError

    try:
        result = adapters.get(name).install(adapter_opts(yes=True, graph=args.harness_graph or "",
                                                         attended=_interactive()))
    except (AdapterError, KeyError, ImportError) as exc:
        output.error(f"{name}: {exc}")
        return False
    ok = bool((result or {}).get("ok", True))
    _say(f"  {output.glyph(output.OK if ok else output.WARN)} {name}: "
         f"{len((result or {}).get('changes') or [])} change(s)")
    _say_notable(name, (result or {}).get("changes"))
    return ok


def code_source_ok(args) -> bool:
    """Say which checkout every bound agent will run, and confirm an unusual
    one (a non-channel branch or a linked worktree). An
    accepted unusual checkout is recorded (``checkout.accept_checkout``); a refusal
    sets ``args.code_source_refused`` so setup installs no daemon from it."""
    root = paths.checkout_root()
    if root is None:
        return True
    src = checkout.code_source(root)
    _say(f"  agents will run code from {src['root']} (branch {src['branch'] or '?'}, {src['sha'] or '?'})")
    notes = checkout.unusual_notes(src)
    if not notes:
        return True
    _say(f"  {output.glyph(output.WARN)} " + "; ".join(notes))
    try:
        already = checkout.checkout_accepted(root)[0]
    except Exception:  # noqa: BLE001 — unknown: ask as before
        already = False
    if already:
        # Accepted on an earlier run: re-running setup is idempotent, so it
        # neither asks again nor claims to record it again.
        _say("  accepted earlier: harness sync and the daemon bind from this checkout")
        return True
    if args.yes and not _interactive():
        # `--yes` without a terminal binds for this run only: accepting the
        # checkout is standing consent the daemon acts on, so it needs a
        # person at a terminal.
        _say("  binding for this run only: without a terminal the checkout is not recorded as accepted, so "
             "harness sync and the daemon will not bind from it, and no daemon is installed from it")
        setattr(args, "code_source_unrecorded", True)
        return True
    if args.yes or _ask_tty("Bind your harnesses to this checkout anyway? (remembered: harness sync and the "
                            "daemon then bind from it too)"):
        try:
            checkout.accept_checkout(root)
        except (registry.RegistryError, OSError) as exc:
            _say(f"  {output.glyph(output.WARN)} could not record the acceptance: {exc}")
            # The daemon binds only from an accepted checkout: installing one
            # from here would leave a daemon that refuses.
            setattr(args, "code_source_unrecorded", True)
        else:
            # At a terminal --yes or a "y" is the person's consent, and it
            # stands: the daemon and harness sync bind from this checkout
            # later too. Say so either way.
            _say(f"  {'--yes recorded' if args.yes else 'recorded'} this checkout as accepted: from now on "
                 "harness sync and the daemon bind from it too")
        return True
    if not _interactive():
        # No one could be asked: say so, and what each option does.
        _say("  no terminal to confirm this checkout: harnesses not bound, and no daemon installed from it "
             "(run setup at a terminal to accept it, pass --yes to bind for this run only, or run setup "
             "from your main checkout)")
    else:
        _say("  harnesses not bound, and no daemon will be installed from this checkout "
             "(re-run setup from your main checkout, or pass --yes)")
    setattr(args, "code_source_refused", True)
    return False


def step_harnesses(args, alias: str) -> list:
    """Bind harnesses. Default: every auto-bindable harness found (one
    confirmation on a terminal; none with --yes or without a terminal)."""
    from . import autobind

    # Opt-outs are recorded before any early return (--no-harness, a refused
    # checkout): the daemon auto-binds from these settings, so skipping them
    # would bind what the user asked not to.
    if args.no_auto_bind:
        autobind.set_auto(False)
    skip = set(args.skip_harness or [])
    for name in skip:
        registry.set_harness_optout(name, True)
    if args.no_harness:
        _say("  skipped (--no-harness)")
        if not getattr(args, "no_daemon", False):
            # The daemon step keys on the flags code_source_ok sets, so an
            # unaccepted checkout must still be checked here, or --no-harness
            # would install a daemon running its code.
            code_source_ok(args)
        return []
    if not code_source_ok(args):
        return []
    rows = autobind.plan()
    # After `uninstall --all` every harness is opted out and
    # auto-bind is off, so a re-run would silently bind nothing.
    opted = [r["name"] for r in rows if r["optout"] and r["detected"] and r["name"] in autobind.AUTO_HARNESSES
             and r["name"] not in skip and not args.harness]
    if opted:
        if not args.yes and _ask_tty(f"re-enable {', '.join(opted)}?"):
            for name in opted:
                registry.set_harness_optout(name, False)
            if not args.no_auto_bind:
                autobind.set_auto(True)
            rows = autobind.plan()
        else:
            _say(f"  {output.glyph(output.WARN)} {', '.join(opted)} opted out (uninstalled or ignored) — "
                 f"re-enable with: neptune-memory harness unignore NAME && neptune-memory harness auto on")
    if args.harness:
        chosen = list(dict.fromkeys(args.harness))
        for row in rows:  # "only these": the other auto-bindable ones stay unbound
            if row["action"] == "install" and row["name"] not in chosen:
                registry.set_harness_optout(row["name"], True)
        return [n for n in chosen if _install_explicit(n, args)]
    todo = [r for r in rows if r["action"] in ("install", "refresh")]
    extra = [r["name"] for r in rows if args.all_harnesses and r["detected"] and not r["optout"]
             and r["name"] not in autobind.AUTO_HARNESSES and r["name"] not in autobind.SELF_MANAGED]
    for row in rows:
        if row in todo:
            verb = "bind" if row["action"] == "install" else "refresh"
        else:
            verb = "bind" if row["name"] in extra else "-"
        _say(f"  {verb:<8} {row['name']:<12} {row['reason']}".rstrip())
    if not todo and not extra:
        _say("  nothing to bind")
        return []
    if autobind.env_disabled():
        # Fleet hosts set this so bin/setup-wired agents are left alone
        # (CHANGELOG upgrade notes). `setup --yes` bound them anyway: only a person at a terminal who says yes overrides it.
        if args.yes or not _ask_tty(f"{autobind.ENV_OFF} is set (auto-bind off). Bind these harnesses anyway?"):
            _say(f"  {output.glyph(output.WARN)} not binding: {autobind.ENV_OFF} is set — bind one with "
                 f"neptune-memory harness install NAME")
            return []
    if not _ask("Bind these harnesses (and keep new ones bound automatically)?", default=True, yes=args.yes):
        return []
    if args.harness_graph:
        done = [r["name"] for r in todo if _install_explicit(r["name"], args)]
    else:
        # A person at a terminal running setup consents to this pass; `--yes` without a terminal does not.
        # explicit: code_source_ok above already decided this checkout may be
        # bound for this run.
        summary = autobind.sync(only=[r["name"] for r in todo], consented=_interactive(), explicit=True)
        done = []
        if summary.get("skipped") or summary.get("error"):
            _say(f"  {output.glyph(output.WARN)} not binding: {summary.get('skipped') or summary.get('error')}")
        for res in summary.get("results", []):
            ok = res.get("ok")
            _say(f"  {output.glyph(output.OK if ok else output.ERROR)} {res['name']}: "
                 + (res.get("error") or f"{len(res.get('changes') or [])} change(s)"))
            _say_notable(res["name"], res.get("changes"))
            for sk in res.get("skipped") or []:
                _say(f"      {output.glyph(output.WARN)} skip {sk.get('file', '')} — {sk.get('reason', '')}")
            if ok:
                done.append(res["name"])
    done += [n for n in extra if _install_explicit(n, args)]
    if autobind.enabled():
        _say("  auto-bind is on: harnesses and agents added later are bound too "
             "(neptune-memory harness auto off · harness ignore NAME)")
    return done


def step_project(args, alias: str) -> bool:
    """Bind the cwd when ``--bind-cwd`` is given. False when the bind failed
    (setup then exits non-zero); True otherwise."""
    if not args.bind_cwd:
        b = registry.binding_for(os.getcwd())
        if b.bound:  # Don't offer to bind what already is
            _say(f"  this directory is bound to {b.scope} on {b.graph}"
                 + (f" (via {b.directory})" if b.directory != registry._dir_key(os.getcwd()) else ""))  # noqa: SLF001
        else:
            _say("  nothing to bind (use --bind-cwd S-…)")
        return True
    from . import pkgcli

    try:
        scope = registry.validate_scope(args.bind_cwd)
    except registry.RegistryError as exc:
        output.error(str(exc), "see `neptune-memory scope list`")
        return False
    if not args.no_verify:
        entry = registry.validate_entry(registry.load()["graphs"][alias])
        try:
            known = {s.get("id") for s in pkgcli.list_scopes(entry)}
        except pkgcli.PackageCliError as exc:
            output.error(f"cannot verify {scope}: {exc}")
            return False
        if scope not in known:
            output.error(f"{scope} is not a scope of graph {alias}", "see `neptune-memory scope list`")
            return False
    try:
        registry.bind(os.getcwd(), scope, alias)
    except registry.RegistryError as exc:
        output.error(f"cannot bind {os.getcwd()}: {exc}")
        return False
    _say(f"  {output.glyph(output.OK)} bound {os.getcwd()} → {scope}")
    return True


def step_daemon(args) -> None:
    if args.no_daemon:
        _say("  skipped (--no-daemon): harnesses installed later are bound by `neptune-memory harness sync`")
        return
    if getattr(args, "code_source_refused", False):
        # Its unit would run this checkout's code.
        _say("  skipped: you did not accept this checkout as the code your agents run")
        return
    if getattr(args, "code_source_unrecorded", False):
        _say("  skipped: this checkout is not recorded as accepted (setup ran without a terminal)")
        return
    if not _ask("Install the background daemon (binds harnesses you install later, keeps "
                "worker supervisors running, checks for updates)?", default=True, yes=args.yes):
        return
    try:
        from . import daemon
    except ImportError as exc:
        output.error(f"daemon unavailable: {exc}")
        return
    rc = daemon.install(argparse.Namespace(yes=True, json=False, indent="  "))  # under "6/6"
    live = getattr(daemon, "_units_live", lambda: True)()
    if rc == 0 and not live:  # A unit nobody loaded is not an installed daemon
        _say(f"  {output.glyph(output.WARN)} daemon unit written, not loaded (render-only)")
    else:
        _say(f"  {output.glyph(output.OK if rc == 0 else output.WARN)} daemon "
             + ("installed" if rc == 0 else "not installed"))


def step_doctor() -> int:
    try:
        from . import doctor
    except ImportError:
        return EX_OK
    rows = doctor.collect(doctor.default_opts(offline=True))
    counts = output.summary_counts(rows)
    # Setup's doctor is offline, so it says nothing about the graph.
    _say(f"\n  doctor: {counts.get('ok', 0)} ok, {counts.get('warn', 0)} warnings, "
         f"{counts.get('error', 0)} errors (offline checks only — run neptune-memory doctor to check the graph)")
    return EX_FAIL if counts.get("error") else EX_OK


def cmd_setup(args) -> int:
    root = paths.checkout_root()
    if root is None:
        output.error("setup must run from a NeptuneMemory checkout (bin/neptune-memory)")
        return EX_FAIL
    _say(f"NeptuneMemory setup — checkout {root}\n")
    if shutil.which("git") is None:
        # Only `update` runs git; nothing setup installs needs it (a host
        # without git, such as a minimal container image, still gets memory).
        _say(f"  {output.glyph(output.WARN)} git is not installed — everything but `neptune-memory update` "
             "works; install git to get updates")
    _say("1/6 install")
    if not step_install(root, yes=args.yes):
        return EX_FAIL
    step_launchers(root, yes=args.yes, repoint=getattr(args, "repoint_launchers", False))
    step_worker_agent(root)
    _say("2/6 graph")
    alias = step_graph(args)
    if not alias:
        return EX_CONFIG
    _say_region(args, alias)
    if not step_embeddings(args, alias):
        return EX_CONFIG
    _say("3/6 graph bootstrap")
    if args.no_bootstrap:
        _say("  skipped (--no-bootstrap)")
    elif not step_bootstrap(root, alias, yes=args.yes):
        return EX_FAIL
    _say("4/6 harnesses")
    bound = step_harnesses(args, alias)
    _say("5/6 project")
    project_ok = step_project(args, alias)
    _say("6/6 background daemon")
    step_daemon(args)
    rc = step_doctor()
    if not project_ok:
        rc = EX_FAIL
    _say("\nNext:")
    nm = "neptune-memory"
    if str(paths.local_bin()) not in os.environ.get("PATH", "").split(os.pathsep):
        nm = str(paths.launcher(root) or root / "bin" / "neptune-memory")  # Not on PATH yet
    if getattr(args, "code_source_refused", False):
        _say("  re-run setup from your main checkout       # harnesses and daemon were left alone")
    elif getattr(args, "code_source_unrecorded", False):
        _say(f"  {nm} setup   (at a terminal, from this checkout)  # let auto-bind and the daemon use it")
    elif not bound:
        _say(f"  {nm} harness sync                          # bind the harnesses found here")
    _say(f"  {nm} scope list && {nm} scope bind S-…  # turn memory on in a project directory")
    if "kiro-cli" in bound:
        agent = _created_kiro_agent()
        # kiro-cli's built-in default agent is not a file in ~/.kiro/agents,
        # so a plain `kiro-cli chat` gets no memory.
        _say(f"  kiro-cli chat --agent {agent or '<agent>'}"
             + ("                 # plain `kiro-cli chat` runs kiro's built-in agent: no memory" if agent
                else "    # one of your agents in ~/.kiro/agents; kiro's built-in agent gets no memory"))
    _say(f"  {nm} status")
    return rc


def _created_kiro_agent() -> str:
    """The agent the kiro-cli adapter created because ``~/.kiro/agents``
    had none (``neptune-memory``), or ``""``."""
    try:
        rec = (registry.load().get("harnesses") or {}).get("kiro-cli") or {}
    except registry.RegistryError:
        return ""
    for target in (rec.get("targets") or {}).values():
        f = str(((target or {}).get("created_agent") or {}).get("file") or "")
        if f.endswith(".json") and os.path.exists(f):
            return os.path.basename(f)[:-5]
    return ""


def register(sub, mcp_sub) -> None:
    p = sub.add_parser("setup", help="guided setup: venv, graph, harness bindings, project binding",
                       description="Set up NeptuneMemory on this machine from this checkout: create its venv, "
                                   "register and bootstrap a graph, bind every kiro-cli and Claude Code "
                                   "installation found, and install the background daemon. Safe to re-run.")
    p.add_argument("--graph-id", default="", help="Neptune Analytics graph id (g-…); asked for when omitted")
    p.add_argument("--alias", default="", help="name to register the graph under (default: default)")
    p.add_argument("--region", default="", help="the graph's AWS region (default: us-east-1)")
    p.add_argument("--profile", default="",
                   help="AWS named profile for this graph (default: the standard credential chain)")
    p.add_argument("--account", default="", help="AWS account id, for agent runtimes that broker credentials")
    p.add_argument("--role", default="", help="IAM role name, for agent runtimes that broker credentials")
    p.add_argument("--provider", default="", help="credential provider name, for agent runtimes that broker credentials")
    p.add_argument("--replace", action="store_true", help="repoint an alias that is registered to another graph")
    p.add_argument("--no-verify", action="store_true", help="skip reachability checks")
    p.add_argument("--no-bootstrap", action="store_true", help="skip the graph bootstrap")
    p.add_argument("--embedding-provider",
                   help="embedding provider name (list them with bin/neptune-memory-embeddings --list)")
    p.add_argument("--embedding-config", help="shared provider JSON configuration (copied per graph)")
    p.add_argument("--choose-embedding-provider", action="store_true",
                   help="interactively select the graph's embedding provider")
    p.add_argument("--harness", action="append", help="bind only this harness (repeatable)")
    p.add_argument("--all-harnesses", action="store_true",
                   help="also bind detected harnesses that are never auto-bound (tmux)")
    p.add_argument("--skip-harness", action="append", help="never bind this harness (repeatable)")
    p.add_argument("--no-auto-bind", action="store_true",
                   help="do not bind harnesses that appear later")
    p.add_argument("--no-harness", action="store_true", help="bind no harness (graph and venv only)")
    p.add_argument("--harness-graph", default="", help="bake --graph ALIAS into the harness entries")
    p.add_argument("--bind-cwd", default="", metavar="SCOPE", help="bind the current directory to SCOPE")
    p.add_argument("--daemon", action="store_true", help=argparse.SUPPRESS)  # default now
    p.add_argument("--no-daemon", action="store_true", help="do not install the background daemon")
    p.add_argument("--repoint-launchers", action="store_true",
                   help="move ~/.local/bin launchers that point at another NeptuneMemory checkout to this one")
    p.add_argument("--yes", action="store_true", help="answer yes to every confirmation")
    p.set_defaults(func=cmd_setup)
