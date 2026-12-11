# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``neptune-memory doctor`` — every check, sectioned, with safe fixes.

Sections: install · config · graphs · bindings · services · harnesses ·
environment (plus ``update`` / ``daemon`` rows when those modules exist).
Each check is one ``output.check`` row; a contributor that raises becomes one
ERROR row, so a broken module never hides the rest of the report. Exit 1 when
any row is ERROR.

``--fix`` applies only safe, idempotent repairs, each previewed and confirmed
(or ``--yes``); without a TTY and without ``--yes`` it prints the plan and
exits 2. Public API for other commands (``setup``): :func:`default_opts`,
:func:`collect`.

@module neptune_memory.control.doctor
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import output, paths, registry
from .checkout import git_argv, git_env

EX_OK, EX_FAIL, EX_USAGE = 0, 1, 2

SECTIONS = ("install", "config", "graphs", "bindings", "services", "harnesses", "environment")

#: Bare-name launchers on PATH: the control center's own plus the
#: ``bin/install-launchers`` set (hosts like KiRoom reference those). Every
#: tree ships these; :func:`launchers` adds the other ``neptune-memory-*``
#: launchers a tree ships, as ``bin/install-launchers`` links them.
LAUNCHERS = ("neptune-memory", "neptune-memory-mcp", "neptune-memory-capture",
             "neptune-memory-context")


def launchers(root) -> tuple:
    """:data:`LAUNCHERS`, then every other ``neptune-memory-*`` file in *root*/bin."""
    try:
        extra = sorted(p.name for p in (Path(root) / "bin").iterdir()
                       if p.name.startswith("neptune-memory-") and p.name not in LAUNCHERS and p.is_file())
    except OSError:
        extra = []
    return LAUNCHERS + tuple(extra)

#: Package data dirs whose children are graph-id partitions.
PARTITION_DIRS = ("episodes", "dispatch", "telemetry", "audit")

_SECRETISH = re.compile(r"(AKIA|ASIA)[0-9A-Z]{16}|(?i:aws_secret_access_key|aws_session_token)\S*")


def _redact(text: object, limit: int = 400) -> str:
    """Belt and braces: preflight details never carry secrets, but never print one."""
    return _SECRETISH.sub("<redacted>", str(text or ""))[:limit]


# ------------------------------------------------------------------- options


def default_opts(**overrides) -> argparse.Namespace:
    """A complete doctor options namespace with *overrides* applied."""
    opts = {"json": False, "offline": False, "fix": False, "yes": False, "graph": "",
            "all_graphs": False, "section": "", "no_kirocrew": False, "verbose": False}
    unknown = set(overrides) - set(opts)
    if unknown:
        raise TypeError(f"unknown doctor option(s): {', '.join(sorted(unknown))}")
    opts.update(overrides)
    return argparse.Namespace(**opts)


def _row(name, status, detail="", remedy="", section="", **extra) -> dict:
    return output.check(name, status, _redact(detail, 600), remedy, section, **extra)


# ------------------------------------------------------------------- install


def _git(root: Path, *args, timeout: float = 8.0) -> subprocess.CompletedProcess | None:
    # A credential prompt would hang doctor: fail fast instead (git_env sets
    # GIT_TERMINAL_PROMPT=0). The checkout may be untrusted, so the call
    # carries the control center's git hardening.
    env = git_env()
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    try:
        return subprocess.run(git_argv(root, *args), capture_output=True, text=True,
                              timeout=timeout, check=False, env=env)
    except (OSError, subprocess.SubprocessError):
        return None


def checkout_freshness(root: Path) -> dict:
    """``nmcore._checkout_freshness_uncached`` — state current|ahead|behind|unknown
    plus branch / mainline / dirty. Read-only (``ls-remote`` fetches nothing)."""
    out = {"state": "unknown", "local": "", "remote": "", "branch": "", "mainline": "",
           "dirty": False, "detail": ""}
    if not shutil.which("git"):
        out["detail"] = "git is not available"
        return out
    head = _git(root, "rev-parse", "HEAD")
    if head is None or head.returncode != 0:
        out["detail"] = "the checkout is not a git repository"
        return out
    local = head.stdout.strip()
    out["local"] = local[:12]
    br = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
    branch = br.stdout.strip() if br is not None and br.returncode == 0 else ""
    out["branch"] = "(detached)" if branch == "HEAD" else branch
    sym = _git(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if sym is not None and sym.returncode == 0:
        out["mainline"] = sym.stdout.strip().rpartition("/")[2]
    else:
        for cand in ("mainline", "main", "master"):
            r = _git(root, "show-ref", "--verify", "--quiet", f"refs/remotes/origin/{cand}")
            if r is not None and r.returncode == 0:
                out["mainline"] = cand
                break
    st = _git(root, "status", "--porcelain", "--untracked-files=no")
    out["dirty"] = bool(st is not None and st.returncode == 0 and st.stdout.strip())
    up = _git(root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    ref = up.stdout.strip() if up is not None and up.returncode == 0 else ""
    if ref and "/" in ref:
        remote_name, _, track = ref.partition("/")
        ls = _git(root, "ls-remote", "--quiet", remote_name, track)
    else:
        ls = _git(root, "ls-remote", "--quiet", "origin", "HEAD")
    first = ls.stdout.split() if ls is not None and ls.returncode == 0 else []
    if not first:
        out["detail"] = "the remote could not be reached (offline, or no remote configured)"
        return out
    remote = first[0]
    out["remote"] = remote[:12]
    if remote == local:
        out.update(state="current", detail="up to date with the remote")
    elif (_git(root, "cat-file", "-e", remote) or subprocess.CompletedProcess([], 1)).returncode == 0:
        anc = _git(root, "merge-base", "--is-ancestor", remote, local)
        if anc is not None and anc.returncode == 0:
            out.update(state="ahead", detail="local commits ahead of the remote")
        else:
            out.update(state="behind", detail="the remote moved past this checkout (or history diverged)")
    else:
        out.update(state="behind", detail="the remote moved past this checkout")
    return out


def _install_rows(opts) -> list:
    sec = "install"
    rows = []
    root = paths.checkout_root()
    if root is None:
        rows.append(_row("checkout", output.ERROR, "not running from a NeptuneMemory checkout (no bin/setup marker)",
                         "clone the repo and run `bin/neptune-memory setup` from it", sec))
        return rows
    rows.append(_row("checkout", output.OK, str(root), "", sec))
    py = paths.venv_python(root)
    if py is None:
        rows.append(_row("venv", output.ERROR, f"no executable {root / '.venv/bin/python3'}",
                         "neptune-memory setup", sec))
    else:
        code = ("import neptune_memory, boto3, mcp, os; "
                "print(os.path.dirname(os.path.dirname(os.path.realpath(neptune_memory.__file__))))")
        try:
            r = subprocess.run([str(py), "-c", code], capture_output=True, text=True, timeout=60,
                               cwd=str(root), check=False)
            if r.returncode != 0:
                err = (r.stderr.strip().splitlines() or ["?"])[-1]
                rows.append(_row("venv", output.ERROR, f"{py}: import failed — {err}", "neptune-memory setup", sec))
            elif os.path.realpath(r.stdout.strip()) != os.path.realpath(root):
                rows.append(_row("venv", output.WARN, f"{py} imports neptune_memory from {r.stdout.strip()}, "
                                 "not this checkout", "re-run `neptune-memory setup` (editable install)", sec))
            else:
                rows.append(_row("venv", output.OK, f"{py} (neptune_memory, boto3, mcp import)", "", sec))
        except (OSError, subprocess.SubprocessError) as exc:
            rows.append(_row("venv", output.ERROR, f"cannot run {py}: {exc}", "neptune-memory setup", sec))
    path_dirs = [os.path.realpath(d) for d in os.environ.get("PATH", "").split(os.pathsep) if d]
    missing, stale = [], []
    lb = os.path.realpath(paths.local_bin())
    off_path = []  # ours in ~/.local/bin, only the PATH entry is missing
    for name in launchers(root):
        found = shutil.which(name)
        want = root / "bin" / name
        local = paths.local_bin() / name
        if not found and os.path.lexists(local) and lb not in path_dirs:
            real_local = os.path.realpath(local)
            if real_local == os.path.realpath(want):
                off_path.append(name)
                continue
            if os.path.exists(real_local):
                # Another checkout's link with ~/.local/bin off PATH: neither
                # missing nor a gap doctor --fix closes (it keeps such links),
                # so the --repoint row, not "not on PATH".
                stale.append(name)
                rows.append(_row(f"launcher {name}", output.WARN, f"{local} resolves to {real_local}, "
                                 "not this checkout", f"python3 {root / 'bin' / 'install-launchers'} --repoint "
                                 "(moves it to this checkout)", sec))
                continue
        if not found:
            missing.append(name)
            # Say which: no file at all is not a PATH problem.
            what = ("not on PATH" if os.path.exists(local) else
                    f"{local} is a broken link" if os.path.islink(local) else f"missing ({local} does not exist)")
            rows.append(_row(f"launcher {name}", output.WARN, what,
                             _launcher_remedy(name, root), sec, fix="launchers"))
        elif os.path.realpath(found) != os.path.realpath(want):
            stale.append(name)
            rows.append(_row(f"launcher {name}", output.WARN,
                             f"{found} resolves to {os.path.realpath(found)}, not this checkout",
                             f"python3 {root / 'bin' / 'install-launchers'} --repoint (moves it to this "
                             "checkout; doctor --fix keeps another checkout's links)", sec))
        else:
            rows.append(_row(f"launcher {name}", output.OK, found, "", sec))
    if off_path:
        rows.append(_row("launchers", output.OK, f"{len(off_path)} installed in {paths.local_bin()} "
                         "(not on PATH yet, see below)", "", sec))
    rows.append(_row("~/.local/bin on PATH", output.OK if lb in path_dirs else output.WARN,
                     str(paths.local_bin()), "add it to PATH in your shell rc", sec))
    try:
        from .cli import _version_info

        v = _version_info()
        rows.append(_row("version", output.OK, f"{v.get('package') or '?'} ({v.get('git_branch') or '?'} "
                         f"{v.get('git_sha') or '?'}), server {v.get('server_version') or '?'}", "", sec))
    except Exception as exc:  # noqa: BLE001
        rows.append(_row("version", output.WARN, f"{type(exc).__name__}: {exc}", "", sec))
    if opts.offline:
        rows.append(_row("freshness", output.SKIP, "skipped (--offline)", "", sec))
    else:
        fr = checkout_freshness(root)
        notes = []
        if fr["state"] in ("behind", "ahead", "unknown"):
            notes.append(fr["detail"])
        if fr["branch"] and fr["mainline"] and fr["branch"] != fr["mainline"]:
            notes.append(f"on branch {fr['branch']}, not {fr['mainline']}")
        if fr["dirty"]:
            notes.append("uncommitted changes to tracked files")
        status = output.OK if not notes else output.WARN
        rows.append(_row("freshness", status, f"{fr['state']} ({fr['local'] or '?'})"
                         + (": " + "; ".join(notes) if notes else ""),
                         "neptune-memory update" if fr["state"] == "behind" else "", sec, **{"freshness": fr}))
    # The remedy must be one that closes the gap: plan_fixes has no venv fix,
    # so a missing .venv points at setup like the venv row.
    remedy = "neptune-memory doctor --fix"
    if py is None:
        gap, remedy = "the checkout has no .venv", "neptune-memory setup"
    elif missing:
        # A link kept because it belongs to another checkout (``stale``) is not
        # a gap `doctor --fix` closes: its own row names --repoint.
        gap = "launchers " + ", ".join(missing) + " missing"
    else:
        gap = ""
    rows.append(_row("install gap", output.WARN if gap else output.OK, gap or "none",
                     remedy if gap else "", sec))
    return rows


def _launcher_remedy(name: str, root: Path) -> str:
    if name == "neptune-memory":
        return f"ln -s {root / 'bin' / name} {paths.local_bin() / name}"
    # --keep-foreign: plain install-launchers would also repoint other
    # checkouts' links without asking.
    return f"python3 {root / 'bin' / 'install-launchers'} --keep-foreign (or `neptune-memory doctor --fix`)"


# -------------------------------------------------------------------- config


def _config_rows(opts) -> list:
    del opts
    sec = "config"
    rows = []
    cfg = paths.config_yaml()
    py = paths.venv_python(paths.checkout_root())
    if not cfg.exists():
        rows.append(_row("config.yaml", output.OK, f"{cfg} absent — package defaults", "", sec))
    elif py is None:
        rows.append(_row("config.yaml", output.SKIP, "no venv to validate it with", "", sec))
    else:
        code = "from neptune_memory.config import get_supervisor_config as g; g()"
        try:
            r = subprocess.run([str(py), "-c", code], capture_output=True, text=True, timeout=60,
                               check=False, cwd=str(paths.checkout_root()))
            if r.returncode == 0:
                rows.append(_row("config.yaml", output.OK, f"{cfg} valid", "", sec))
            else:
                err = (r.stderr.strip().splitlines() or ["?"])[-1]
                rows.append(_row("config.yaml", output.ERROR, f"{cfg}: {err}", f"fix {cfg}", sec))
        except (OSError, subprocess.SubprocessError) as exc:
            rows.append(_row("config.yaml", output.WARN, f"cannot validate: {exc}", "", sec))
    try:
        data = registry.load()
        rows.append(_row("control.json", output.OK,
                         f"{paths.control_file()}: {len(data['graphs'])} graph(s), "
                         f"{len(data['bindings'])} binding(s), current {data.get('current_graph') or '(none)'}",
                         "", sec))
    except registry.RegistryError as exc:
        rows.append(_row("control.json", output.ERROR, str(exc), "fix or move the file aside", sec))
    if not paths.control_dir().is_dir():
        rows.append(_row("control dir", output.WARN, f"{paths.control_dir()} does not exist",
                         "neptune-memory doctor --fix (or `neptune-memory setup`)", sec, fix="control_dir"))
    rows.append(polluted_partitions_row())
    return rows


def polluted_partitions() -> list:
    """Child dirs of the package's per-graph data dirs that fail the graph-id rule
    (e.g. a value with an embedded space and assignment — the F7 cron bug)."""
    bad = []
    for sub in PARTITION_DIRS:
        base = paths.data_dir() / sub
        try:
            entries = list(os.scandir(base))
        except OSError:
            continue
        for e in entries:
            try:
                if not e.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            if not (registry.REGISTRY_GRAPH_ID_RE.fullmatch(e.name)
                    and registry.PACKAGE_GRAPH_ID_RE.fullmatch(e.name)):
                bad.append(str(base / e.name))
    return sorted(bad)


def polluted_partitions_row() -> dict:
    bad = polluted_partitions()
    if not bad:
        return _row("partition dirs", output.OK, "all graph-id partition names are valid", "", "config")
    return _row("partition dirs", output.WARN, f"{len(bad)} polluted: " + "; ".join(repr(b) for b in bad[:10]),
                "inspect and remove them by hand (nothing writes there now)", "config", paths_found=bad)


# -------------------------------------------------------------------- graphs


def _graphs_rows(opts) -> list:
    sec = "graphs"
    try:
        data = registry.load()
    except registry.RegistryError as exc:
        return [_row("graphs", output.ERROR, f"cannot read the registry: {exc}", "", sec)]
    targets = []
    if opts.all_graphs:
        targets = sorted(data["graphs"].items())
    else:
        res = registry.resolve(flag_alias=opts.graph or "", data=data, harness="")
        if not res.ok:
            return [_row("graph", output.WARN if res.source == "none" else output.ERROR, res.describe(),
                         "neptune-memory setup", sec)]
        targets = [(res.alias or res.entry.get("graph_id"), res.entry)]
    if not targets:
        return [_row("graphs", output.WARN, "no graphs registered", "neptune-memory setup", sec)]
    rows = []
    for alias, entry in targets:
        if entry.get("graph_id") == LOCAL_GRAPH_ID:
            # The local test graph is not on AWS: probing it would reach
            # someone else's account with a derived bucket name.
            rows.append(_row(f"{alias}", output.SKIP, "local test graph — no AWS checks", "", sec))
            continue
        if not entry.get("verified_at"):
            rows.append(_row(f"{alias}: region", output.WARN,
                             f"region not verified — {entry.get('aws_region') or '?'} was registered without "
                             "a reachability check (imported offline, or --no-verify)",
                             f"neptune-memory graph add {alias} --graph-id {entry.get('graph_id', '')} "
                             f"--region REGION --replace", sec))
        if opts.offline:
            rows.append(_row(f"{alias}", output.SKIP, "preflight skipped (--offline)", "", sec))
            continue
        from . import pkgcli

        pf = pkgcli.preflight(entry)
        cred_remedy = "; ".join(f"{s.get('command', '')} ({s.get('why', '')})".strip()
                                for s in (pf.get("human_steps") or []) if isinstance(s, dict))
        if pf.get("error"):
            detail, remedy = _graph_failure(f"preflight failed: {pf['error']}", cred_remedy)
            rows.append(_row(f"{alias}", output.ERROR, detail, remedy or "neptune-memory setup", sec))
            continue
        for c in pf.get("checks") or []:
            if not isinstance(c, dict):
                continue
            ok = bool(c.get("ok"))
            detail, remedy = (c.get("detail", ""), "") if ok else _graph_failure(c.get("detail", ""), cred_remedy)
            rows.append(_row(f"{alias}: {c.get('name', '?')}", output.OK if ok else output.ERROR,
                             detail, remedy, sec))
        if pf.get("ok"):
            # Only once the graph answers: one test embedding with the
            # provider this graph's launches use, so a model that became
            # unavailable shows up here instead of as empty vector search.
            ec = pkgcli.embedding_check(entry)
            if ec.get("ok"):
                rows.append(_row(f"{alias}: embeddings", output.OK,
                                 f"{ec.get('identity')} in {ec.get('region')}", "", sec))
            else:
                rows.append(_row(f"{alias}: embeddings", output.ERROR, str(ec.get("error") or "failed"),
                                 "follow the fix in the message (docs/embedding-providers.md)", sec))
    return rows


LOCAL_GRAPH_ID = "local"

#: Failures a credential refresh can fix; only these get the credential remedy.
_CREDENTIAL_FAILURE = re.compile(
    r"ExpiredToken|NoCredentials|Unable to locate credentials|UnrecognizedClient|InvalidClientTokenId|"
    r"InvalidToken|AccessDenied|SignatureDoesNotMatch|security token|credentials? (?:have )?expired|"
    r"Forbidden|\b403\b|ProfileNotFound|could not be found|SSO session|Token has expired", re.I)
#: The remedy when the preflight named no human step: the boto3 chain check
#: the public edition's credential hint also gives.
_CREDENTIAL_REMEDY = ("refresh your AWS credentials (`aws sts get-caller-identity` shows "
                      "what the credential chain resolves)")
_BAD_GRAPH_ID = re.compile(r"ValidationException", re.I)


def _graph_failure(detail: str, cred_remedy: str) -> tuple:
    """(detail, remedy) for a failed graph check: the credential remedy only for
    a credential failure; a malformed graph id says so."""
    text = str(detail or "")
    if _BAD_GRAPH_ID.search(text) and re.search(r"graph|identifier", text, re.I):
        return ("not a Neptune Analytics graph id (g- and 10 letters or digits) — " + text,
                "check the id with `neptune-memory graph list` and re-register it")
    if _CREDENTIAL_FAILURE.search(text):
        return text, cred_remedy or _CREDENTIAL_REMEDY
    return text, "check the graph id, region and profile (`neptune-memory graph list`)"


# ------------------------------------------------------------------ bindings


def _bindings_rows(opts) -> list:
    del opts
    sec = "bindings"
    from .status import memory_here

    cwd = os.getcwd()
    m = memory_here(cwd)
    b = m["binding"]
    via = f" (via {m['via']})" if m["via"] else ""
    if b.state == "bound" and m["on"]:
        return [_row("this directory", output.OK, f"{b.directory} → {b.scope} on {b.graph}{via} — "
                     f"memory is ON here ({', '.join(m['harnesses'])})", "", sec)]
    if b.state == "bound":  # A binding nobody acts on is not memory
        return [_row("this directory", output.WARN, f"{b.directory} → {b.scope} on {b.graph}{via}, "
                     "but no harness is bound — memory is OFF", "neptune-memory setup (binds your harnesses)",
                     sec)]
    if b.state == "unbound":
        return [_row("this directory", output.WARN, f"{b.directory} is unbound — memory is OFF here",
                     "neptune-memory scope bind S-…", sec)]
    if b.state == "untrusted":
        return [_row("this directory", output.WARN,
                     f"untrusted scope-id file ({b.scope}) in {b.directory} — ignored, memory is OFF",
                     "neptune-memory scope trust (only if you wrote it)", sec)]
    return [_row("this directory", output.WARN,
                 f"the scope-id file in {b.directory} no longer matches its binding — memory is OFF",
                 "neptune-memory scope bind S-…", sec)]


# ---------------------------------------------------------------- services


def _optional_module(name: str):
    if importlib.util.find_spec(f"neptune_memory.control.{name}") is None:
        return None
    return importlib.import_module(f"neptune_memory.control.{name}")


def _services_rows(opts) -> list:
    rows = []
    try:
        from . import services

        rows.extend(services.doctor_rows())
    except Exception as exc:  # noqa: BLE001
        rows.append(_row("services", output.ERROR, f"{type(exc).__name__}: {exc}", "", "services"))
    try:
        mod = _optional_module("daemon")
        if mod is not None and hasattr(mod, "doctor_rows"):
            rows.extend(mod.doctor_rows())
    except Exception as exc:  # noqa: BLE001
        rows.append(_row("daemon", output.ERROR, f"{type(exc).__name__}: {exc}", "", "services"))
    try:
        mod = _optional_module("update")
        if mod is not None and hasattr(mod, "doctor_rows"):
            rows.extend(mod.doctor_rows(opts.offline))
    except Exception as exc:  # noqa: BLE001
        rows.append(_row("update", output.ERROR, f"{type(exc).__name__}: {exc}", "", "update"))
    return rows


# ---------------------------------------------------------------- harnesses


def _harness_rows(opts) -> list:
    from . import adapters

    rows = []
    for name in adapters.names():
        if opts.no_kirocrew and name == "kirocrew":
            continue
        sec = f"harness:{name}"
        try:
            ad = adapters.get(name)
        except ImportError as exc:
            rows.append(_row(name, output.ERROR, str(exc), "report this — the adapter is broken", sec))
            continue
        except Exception as exc:  # noqa: BLE001
            rows.append(_row(name, output.ERROR, f"{type(exc).__name__}: {exc}", "", sec))
            continue
        try:
            got = ad.doctor() or []
            for r in got:
                if isinstance(r, dict):
                    r.setdefault("section", sec)
                    r.setdefault("harness", name)
                    rows.append(r)
        except Exception as exc:  # noqa: BLE001
            rows.append(_row(name, output.ERROR, f"doctor() raised {type(exc).__name__}: {exc}", "", sec))
    try:
        from . import autobind

        rows.extend(autobind.doctor_rows())
    except Exception as exc:  # noqa: BLE001
        rows.append(_row("auto-bind", output.WARN, f"{type(exc).__name__}: {exc}", "", "harness"))
    return rows


# -------------------------------------------------------------- environment


def _environment_rows(opts) -> list:
    del opts
    sec = "environment"
    rows = []
    gid = os.environ.get("NEPTUNE_GRAPH_ID", "").strip()
    if gid:
        try:
            known = registry.alias_for_graph_id(registry.load(), gid)
        except registry.RegistryError:
            known = ""
        rows.append(_row("NEPTUNE_GRAPH_ID", output.WARN,
                         f"exported ({gid}) but harness bindings ignore it"
                         + (f"; registered as {known}" if known else "; not registered"),
                         "" if known else "neptune-memory graph import", sec))
    # Both are replaced by harness launches (envbuild._IDENTITY_VARS);
    # NEPTUNE_GRAPH_REGION is the one graph.py reads first.
    for var in ("NEPTUNE_GRAPH_REGION", "AWS_DEFAULT_REGION"):
        region = os.environ.get(var, "").strip()
        if region:
            rows.append(_row(var, output.WARN,
                             f"exported ({region}); harness launches replace it with each graph's registered region",
                             "nothing to do unless you expected it to choose the graph's region", sec))
    nmh = os.environ.get("NEPTUNE_MEMORY_HOME", "").strip()
    if nmh:
        p = Path(nmh).expanduser()
        is_cfg = p.is_dir() and (p / "config.yaml").exists()
        if not (paths.is_checkout(p) or is_cfg):
            rows.append(_row("NEPTUNE_MEMORY_HOME", output.WARN,
                             f"{nmh} is neither a checkout nor a config dir (no config.yaml)",
                             "unset it, or point it at the dir holding config.yaml", sec))
        else:
            rows.append(_row("NEPTUNE_MEMORY_HOME", output.OK, nmh, "", sec))
    if not rows:
        rows.append(_row("environment", output.OK, "no overriding variables exported", "", sec))
    return rows


_SECTION_FUNCS = {
    "install": _install_rows, "config": _config_rows, "graphs": _graphs_rows,
    "bindings": _bindings_rows, "services": _services_rows, "harnesses": _harness_rows,
    "environment": _environment_rows,
}


def collect(opts) -> list:
    """Every check row for *opts* (see :func:`default_opts`). Prints nothing."""
    wanted = [opts.section] if getattr(opts, "section", "") else list(SECTIONS)
    rows = []
    for sec in wanted:
        fn = _SECTION_FUNCS.get(sec)
        if fn is None:
            rows.append(_row(sec, output.ERROR, f"unknown section {sec!r}", "", sec))
            continue
        try:
            rows.extend(fn(opts))
        except Exception as exc:  # noqa: BLE001 — one broken section never hides the rest
            rows.append(_row(sec, output.ERROR, f"check failed: {type(exc).__name__}: {exc}", "", sec))
    return rows


# --------------------------------------------------------------------- fixes


def plan_fixes(rows: list) -> list:
    """Safe, idempotent fixes the rows call for: ``[{id, title, run}]``."""
    fixes = []
    root = paths.checkout_root()
    bad = [r for r in rows if r.get("status") in (output.WARN, output.ERROR)]
    if root is not None and any(r.get("fix") == "launchers" for r in bad):
        py = paths.venv_python(root) or Path(sys.executable)
        script = root / "bin" / "install-launchers"
        # --keep-foreign: never take over links another NeptuneMemory checkout
        # owns; the row's remedy names --repoint for those.
        fixes.append({"id": "launchers", "title": f"run {script} --keep-foreign (relink the bare-name launchers)",
                      "argv": [str(py), str(script), "--keep-foreign"]})
    stale_harnesses = sorted({r.get("harness") or str(r.get("section", "")).partition(":")[2]
                              for r in bad if r.get("fix") == "repoint"
                              or "--repoint-only" in str(r.get("remedy", ""))} - {""})
    for name in stale_harnesses:
        fixes.append({"id": f"repoint:{name}", "title": f"harness refresh {name} --repoint-only",
                      "harness": name})
    if any(r.get("fix") == "autobind" for r in bad):
        fixes.append({"id": "autobind", "title": "harness sync (bind the harnesses found here)"})
    if any(r.get("fix") == "control_dir" for r in bad):
        fixes.append({"id": "control_dir", "title": f"create {paths.control_dir()} (0700)"})
    return fixes


def apply_fix(fix: dict) -> dict:
    try:
        if fix["id"] == "launchers":
            r = subprocess.run(fix["argv"], capture_output=True, text=True, timeout=60, check=False)
            return {"id": fix["id"], "ok": r.returncode == 0,
                    "detail": (r.stdout + r.stderr).strip()[-600:]}
        if fix["id"].startswith("repoint:"):
            from . import adapters

            from .adapters.base import make_opts

            res = adapters.get(fix["harness"]).refresh(make_opts(repoint_only=True, yes=True,
                                                                 attended=output.attended()))
            return {"id": fix["id"], "ok": bool((res or {}).get("ok", True)), "detail": str(res)[:600]}
        if fix["id"] == "autobind":
            from . import autobind

            res = autobind.sync()
            bad = [r["name"] for r in res.get("results", []) if not r.get("ok")]
            return {"id": fix["id"], "ok": not bad and not res.get("error") and not res.get("skipped"),
                    "detail": res.get("error") or res.get("skipped") or (f"failed: {', '.join(bad)}" if bad else
                                                   f"{len(res.get('results', []))} harness(es) synced")}
        if fix["id"] == "control_dir":
            from . import fsutil

            fsutil.ensure_private_dir(paths.control_dir())
            return {"id": fix["id"], "ok": True, "detail": str(paths.control_dir())}
    except Exception as exc:  # noqa: BLE001
        return {"id": fix["id"], "ok": False, "detail": f"{type(exc).__name__}: {exc}"}
    return {"id": fix["id"], "ok": False, "detail": "unknown fix"}


# ------------------------------------------------------------------- command


def _summary(rows: list, verbose: bool = False) -> str:
    c = output.summary_counts(rows)
    text = f"{c[output.OK]} ok, {c[output.WARN]} warning(s), {c[output.ERROR]} error(s), {c[output.SKIP]} skipped"
    skipped = [r for r in rows if r.get("status") == output.SKIP]
    if skipped and not verbose:  # Say what was skipped
        names = [f"{r.get('section') + ': ' if r.get('section') else ''}{r.get('name', '?')}" for r in skipped]
        text += f" ({', '.join(names[:8])}{', …' if len(names) > 8 else ''}; -v shows them)"
    return text


def _tty() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def cmd_doctor(args) -> int:
    opts = default_opts(**{k: getattr(args, k) for k in vars(default_opts()) if hasattr(args, k)})
    rows = collect(opts)
    fix_results = []
    if opts.fix:
        fixes = plan_fixes(rows)
        stream = sys.stderr if opts.json else sys.stdout
        if not fixes:
            stream.write("doctor --fix: nothing safe to fix\n")
        else:
            stream.write("doctor --fix would:\n" + "".join(f"  - {f['title']}\n" for f in fixes))
            if not opts.yes and not _tty():
                output.error("refusing to apply fixes without a TTY", "re-run with --yes to apply them")
                if opts.json:
                    # stdout stays one JSON document even on this refusal
                    #: the plan plus the reason nothing ran.
                    counts = output.summary_counts(rows)
                    output.emit_json({"ok": False, "checks": rows, "counts": counts,
                                      "fixes": [], "planned": [{"id": f["id"], "title": f["title"]} for f in fixes],
                                      "error": "refusing to apply fixes without a TTY; re-run with --yes"})
                return EX_USAGE
            for f in fixes:
                if not opts.yes:
                    # On the preview's stream: under --json that is stderr, so
                    # stdout stays one JSON document.
                    try:
                        ans = output.ask(f"apply: {f['title']}? [y/N] ", stream=stream).strip().lower()
                    except EOFError:
                        ans = ""
                    if ans not in ("y", "yes"):
                        fix_results.append({"id": f["id"], "ok": False, "detail": "declined"})
                        continue
                res = apply_fix(f)
                fix_results.append(res)
                stream.write(f"  {'fixed' if res['ok'] else 'FAILED'}: {f['title']}\n")
            rows = collect(opts)
    counts = output.summary_counts(rows)
    ok = counts[output.ERROR] == 0
    if opts.json:
        payload = {"ok": ok, "checks": rows, "counts": counts}
        if opts.fix:
            payload["fixes"] = fix_results
        output.emit_json(payload)
    else:
        output.render_checks(rows, verbose=opts.verbose)
        print(f"\n{_summary(rows, opts.verbose)}")
    return EX_OK if ok else EX_FAIL


def register(sub, mcp_sub) -> None:
    del mcp_sub
    p = sub.add_parser("doctor", help="check the install, config, graphs, services and harness bindings",
                       description="Check this checkout's install, the registry, each graph, the background "
                                   "services and every harness binding, and say how to fix what fails.")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument("--offline", action="store_true", help="skip network checks (freshness, graph preflight)")
    p.add_argument("--fix", action="store_true", help="apply safe, idempotent fixes (previewed, confirmed)")
    p.add_argument("--yes", action="store_true", help="apply --fix without asking")
    p.add_argument("--graph", default="", help="check this graph alias")
    p.add_argument("--all-graphs", action="store_true", help="check every registered graph")
    p.add_argument("--section", choices=SECTIONS, default="", help="run one section only")
    p.add_argument("--no-kirocrew", action="store_true", help="skip the KiroCrew adapter (the app calls this)")
    p.add_argument("-v", "--verbose", action="store_true", help="show skipped checks too")
    p.set_defaults(func=cmd_doctor)
