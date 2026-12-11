# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Maintenance pipeline — provision and repair NeptuneMemory from the UI.

The counterpart of the KiRoom plugin's job runner. Without this the app can
only *report* that NeptuneMemory is unconfigured; with it the dashboard can
actually fix that, which is the whole adoption argument for a UI over a bash
script.

Three jobs:

``credentials``  Check that the configured AWS profile resolves credentials
                 (``aws sts get-caller-identity``, or the checkout venv's
                 boto3). Nothing is written to ``~/.aws``.
``update``       ``git pull --ff-only`` in the checkout, then venv + editable
                 install + launchers + ``bin/setup``, then refresh the
                 installed app copy from the checkout (nmcore/app_refresh.py).
``fresh``        ``git clone`` of the App Store's clone when no checkout
                 exists, then everything ``update`` does.

Edition hooks (contract 4, ``EditionContext.host_tooling()``): an edition
may replace the credentials step (``ensure_credentials``) and the checkout
step (``create_checkout``), add preflight rows (``preflight``), extra binary
dirs (``bin_dirs``), provider choices (``providers``) and checkout layouts.
The public tree supplies none of them, so the behaviour above is the whole
public pipeline. When the app tree carries a companion that cannot load,
every job refuses to start (fail closed) instead of falling back to the
public behaviour.

Design rules, all learned from reviewing the KiRoom equivalent:

* **Preflight first.** Every job starts with :func:`preflight`, which checks
  every prerequisite its mode needs and reports all the missing ones at once,
  each with a fix command, before any step changes anything.
* **One job at a time.** A second start while one runs is refused, not queued —
  two concurrent pipelines against one checkout and one crontab is the failure
  this guard exists to prevent.
* **Cancellation is checked at step boundaries**, and the cancel flag is owned
  separately from the test reset seam. (In KiRoom, ``destroy()`` called a
  ``*ForTest`` helper that set ``cancelled = False`` immediately after
  cancelling — so teardown mid-install kept spawning credentialed subprocesses.)
* **Every argv is a list and every user-derived value is regex-validated**
  before it reaches a subprocess. No ``shell=True`` anywhere.
* **Edition code runs inside the job.** Each hook is called on the job
  thread with an ``io`` dict of this module's say/step/run functions, so its
  steps honour cancellation, its argv is a list and its output is bounded
  like the app's own.

@module nmcore.admin
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import (REGION_RE, checkout_root, configured_region, graph_env, load_config,
               log, scrub_inherited_region, store_source_clone, workspace_root)
from .edition import EditionUnavailable

# ============================================================================
# Validation — every value that reaches a subprocess
# ============================================================================

_ACCOUNT_RE = re.compile(r"^\d{12}$")
_ROLE_RE = re.compile(r"^[A-Za-z0-9+=,.@_-]{1,64}$")
_PROFILE_RE = re.compile(r"^[A-Za-z0-9._+=@:/-]{1,64}$")
_PATH_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")
#: A bare binary name an edition hook may ask ``io["which"]`` to resolve.
_BIN_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _tooling() -> dict:
    """The app tree's host tooling (``EditionContext.host_tooling()``).

    ``{}`` on the public tree. Raises :class:`EditionUnavailable` when the
    tree's companion cannot load: callers fail closed. Tests replace it.
    """
    from . import host_tooling

    return host_tooling()


def _provider_values(tooling: dict) -> list:
    return [str(p.get("value")) for p in tooling.get("providers") or []]

#: Only these binaries may be invoked by the app itself, and only by resolved
#: absolute path. Edition hooks resolve their own through ``io["which"]``.
_ALLOWED = ("git", "uv", "aws", "python3",
            "python3.13", "python3.12", "python3.11", "python3.10")
#: Interpreter search order for the venv. bin/setup refuses below 3.10, and
#: on many hosts bare ``python3`` is older than that (Amazon Linux 2: 3.7).
_PYTHON_CANDIDATES = ("python3.13", "python3.12", "python3.11", "python3.10", "python3")
#: The package's ``requires-python`` (pyproject.toml: ``>=3.10,<3.14``). Both
#: ends matter: below the floor bin/setup refuses, and at or above the ceiling
#: ``pip install .`` refuses ("requires a different Python: 3.14.7 not in
#: '<3.14,>=3.10'"). A fresh Mac is that second host: Homebrew's ``python3``
#: is 3.15. test_admin pins both ends to pyproject so they cannot drift.
_MIN_PYTHON = (3, 10)
_MAX_PYTHON = (3, 14)  # exclusive

#: Runtime extras the checkout venv needs — see _ensure_venv.
VENV_EXTRAS = "[web]"

_STEP_TIMEOUT = 900  # 15 min — an edition's workspace create is genuinely slow


def validate(cfg: dict, mode: str = "fresh", tooling: dict | None = None) -> str:
    """Validate the maintenance-relevant config FOR ONE MODE.

    ``credentials`` and ``fresh`` check credentials, so they need the profile;
    an edition that vends credentials (``ensure_credentials``) also needs the
    account and role. ``update`` and ``checkout`` only run ``git``,
    ``bin/setup`` and the launcher install — none of which touch the account
    or role, and demanding them blocked "Update code" on hosts with a working
    checkout that never configured the account fields.

    The provider must be one the edition offers (``providers``); '' (never
    configured) is always valid, and the public tree offers none.

    @param tooling host tooling; read from the app tree when omitted
    @returns "" when valid, else a human-readable reason
    """
    root = str(cfg.get("install_path") or "")
    if root:
        if not _PATH_RE.match(root):
            return "Installation path must be absolute and free of unusual characters"
        if ".." in Path(root).parts:
            return 'Installation path must not contain ".." segments'
    if mode in ("update", "checkout"):
        return ""
    tooling = _tooling() if tooling is None else tooling
    prof = str(cfg.get("aws_profile") or "")
    acct = str(cfg.get("account_id") or "")
    role = str(cfg.get("iam_role") or "")
    vends = "ensure_credentials" in tooling
    if not _PROFILE_RE.match(prof):
        return "AWS profile is missing or contains unsupported characters"
    if (vends or acct) and not _ACCOUNT_RE.match(acct):
        return "AWS account ID must be 12 digits"
    if (vends or role) and not _ROLE_RE.match(role):
        return "IAM role is missing or contains unsupported characters"
    prov = str(cfg.get("aws_provider") or "")
    values = _provider_values(tooling)
    if prov and prov not in values:
        if not values:
            return "this edition has no AWS provider setting; clear it in Settings"
        return f"AWS provider must be {' or '.join(values)}"
    return ""


def _which(name: str) -> str:
    """Resolve an allowlisted binary to an absolute path."""
    if name not in _ALLOWED:
        return ""
    return _resolve_bin(name)


def _resolve_bin(name: str) -> str:
    """Any bare binary name on :func:`_search_path`, as an absolute path.

    ``io["which"]`` for edition hooks: they resolve their own tools, which are
    not on the app's allowlist.
    """
    if not _BIN_NAME_RE.match(name or ""):
        return ""
    found = shutil.which(name, path=_search_path()) or ""
    return found if (not found or _PATH_RE.match(found)) else ""


def _edition_bin_dirs() -> list:
    """The edition's extra install dirs (``bin_dirs``); [] when unavailable."""
    try:
        return [str(d) for d in _tooling().get("bin_dirs") or []]
    except EditionUnavailable:
        return []


#: Directories searched AFTER the gateway's own PATH. A gateway started by
#: launchd (macOS) or a systemd unit inherits a minimal PATH, and there
#: /usr/bin/python3 is Apple's 3.9 — while the python3.12 the user installed
#: sits in Homebrew's prefix. Homebrew links versioned ``python3.X`` binaries
#: into its bin, so no ``python@3.X`` path (which _PATH_RE would reject) is
#: needed. ``~/.local/bin`` is where a user-local python (or pipx) lands.
_EXTRA_BIN_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "~/.local/bin")


def _search_path() -> str:
    """PATH, then the usual user install dirs, then the edition's ``bin_dirs``."""
    dirs = [d for d in (os.environ.get("PATH") or "").split(os.pathsep) if d]
    for extra in (*_EXTRA_BIN_DIRS, *_edition_bin_dirs()):
        e = os.path.expanduser(extra)
        if e not in dirs:
            dirs.append(e)
    return os.pathsep.join(dirs)


# ============================================================================
# Job state
# ============================================================================


class Job:
    """A single maintenance run. In-memory; the log is also mirrored to disk."""

    def __init__(self, mode: str):
        self.mode = mode
        self.status = "running"  # running | done | failed | cancelled
        self.started = time.time()
        self.finished = 0.0
        self.lines: list[str] = []
        self.step = ""

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "status": self.status,
            "step": self.step,
            "started": self.started,
            "finished": self.finished,
            "lines": self.lines[-400:],
        }


# Process-wide (survives an app reload): the admin job thread of one
# generation and the routes of the next must share one lock. The job slot
# itself is protected by backend._nm deferring the reload while a job runs.
from . import process_wide as _process_wide  # noqa: E402

_lock = _process_wide("admin_lock", threading.Lock)
_job: Job | None = None
_cancelled = False


LAST_JOB_FILE = "last-job.json"


def _last_job_path() -> Path:
    from . import data_dir

    return data_dir() / LAST_JOB_FILE


def _persist(job: "Job | None") -> None:
    """Write the finished job beside the config, so a failure that happened
    while the page was closed — or before a gateway restart — is still shown
    by the Maintenance card instead of vanishing with the process."""
    if job is None:
        return
    try:
        path = _last_job_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(job.to_dict()), encoding="utf-8")
        os.replace(tmp, path)
    except (OSError, TypeError, ValueError) as exc:  # best-effort: a job must not fail on its receipt
        log(f"job {job.mode}: could not persist last-job.json ({exc})")


def _load_last() -> dict | None:
    try:
        d = json.loads(_last_job_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or d.get("status") == "running":
        return None  # a process died mid-job; "running" from a dead process is a lie
    d["persisted"] = True
    return d


def current() -> dict | None:
    """Snapshot of the current/last job — from memory, else the persisted last
    run (``persisted: true``) — or None when none has ever run."""
    with _lock:
        if _job:
            return _job.to_dict()
    return _load_last()


def running() -> bool:
    with _lock:
        return bool(_job and _job.status == "running")


def cancel() -> bool:
    """Request cancellation. Honoured at the next step boundary.

    Deliberately does NOT clear ``_job``: a caller that nulls the single-slot
    guard while a pipeline is still winding down lets a second pipeline start
    against the same checkout.
    """
    global _cancelled
    with _lock:
        if not (_job and _job.status == "running"):
            return False
        _cancelled = True
        _emit("⚠ cancellation requested — stopping at the next step boundary")
        return True


def _clear_job_slot() -> None:
    """Release the single-job slot without touching the cancel flag.

    Separate from ``_reset_for_test`` on purpose — see the module docstring.
    """
    global _job
    with _lock:
        _job = None


def _reset_for_test() -> None:  # pragma: no cover — test seam
    global _job, _cancelled
    with _lock:
        _job = None
        _cancelled = False


def _emit(line: str) -> None:
    """Append a log line to the running job (assumes the lock is held or that
    the caller is the job thread)."""
    if _job is None:
        return
    stamp = time.strftime("%H:%M:%S")
    _job.lines.append(f"[{stamp}] {line}")
    if len(_job.lines) > 2000:
        del _job.lines[:1000]


def _say(line: str) -> None:
    with _lock:
        _emit(line)


def _run(argv: list[str], cwd: str = "", env_extra: dict | None = None,
         quiet: bool = False, stdout_only: bool = False) -> tuple[int, str]:
    """Run an allowlisted command, streaming a bounded tail into the job log.

    ``quiet`` suppresses the output tail for steps whose stdout/stderr can
    carry credential material (a credential helper's output): the job log is user-visible and persisted
    on disk, so those steps log only their exit status.

    ``stdout_only`` returns stdout alone, for a step whose result is parsed
    from stdout: stderr is appended after it otherwise, so a line there
    could be read as the result.

    @returns ``(exit_code, combined_output_tail)``
    """
    env = dict(os.environ)
    env.update(env_extra or {})
    # A maintenance subprocess must not inherit the gateway's PYTHONPATH: a
    # NeptuneMemory pip install that imports KiroCrew's site-packages first
    # resolves the wrong dependency tree.
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    # graph_env deliberately never emits AWS_DEFAULT_REGION (graph.py falls
    # back to it when NEPTUNE_GRAPH_REGION is unset — the measured
    # wrong-region incident), but an inherited one from the gateway would
    # pass straight through to bin/setup's schema bootstrap. Drop it, like
    # the MCP shim and _supervisor_env do, and an inherited
    # NEPTUNE_GRAPH_REGION the caller did not set.
    scrub_inherited_region(env, env_extra or {})
    try:
        proc = subprocess.run(  # noqa: S603 — argv list, absolute paths, no shell
            argv,
            capture_output=True,
            cwd=cwd or None,
            env=env,
            timeout=_STEP_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        _say(f"✗ timed out after {_STEP_TIMEOUT}s: {os.path.basename(argv[0])}")
        return 124, "timeout"
    except (OSError, ValueError) as exc:
        _say(f"✗ could not run {os.path.basename(argv[0])}: {exc}")
        return 127, str(exc)
    stdout = proc.stdout.decode("utf-8", "replace")
    out = (stdout if stdout_only else stdout + proc.stderr.decode("utf-8", "replace")).strip()
    if not quiet:
        for line in out.splitlines()[-25:]:
            _say(f"    {line}")
    return proc.returncode, out


def _step(name: str) -> bool:
    """Mark the start of a step; returns False when cancellation is pending."""
    with _lock:
        if _cancelled:
            _emit(f"⨯ skipped (cancelled): {name}")
            return False
        if _job:
            _job.step = name
        _emit(f"▶ {name}")
    return True


# ============================================================================
# Steps
# ============================================================================


def _io(cfg: dict) -> dict:
    """The job interface an edition hook gets (``host_tooling`` contract).

    Late-bound, so a hook's say/step/run are this module's current ones.
    """
    return {
        "say": lambda line: _say(line),
        "step": lambda name: _step(name),
        "run": lambda argv, **kw: _run(argv, **kw),
        "which": lambda name: _resolve_bin(name),
        "checkout": lambda: _resolve_root(cfg),
        "store_clone": lambda: store_source_clone(),
        "create_venv": lambda root: _create_venv(root),
        "clone_from_store": lambda dest: _clone_from_store(cfg, dest),
        "last_json": lambda text: _last_json_object(text),
    }


def _call_hook(tooling: dict, name: str, *args) -> bool:
    """Run one edition hook on the job thread; a raise is a failed step."""
    try:
        return bool(tooling[name](*args))
    except Exception as exc:  # noqa: BLE001 — an edition bug must not kill the job thread
        _say(f"✗ edition {name} failed ({type(exc).__name__}: {exc})")
        log(f"admin: edition {name} raised {type(exc).__name__}: {exc}")
        return False


def _ensure_credentials(cfg: dict, tooling: dict | None = None, strict: bool = True) -> bool:
    """The credentials step: the edition's ``ensure_credentials``, else the
    public check of the configured profile (:func:`_check_profile`)."""
    tooling = _tooling() if tooling is None else tooling
    if "ensure_credentials" in tooling:
        return _call_hook(tooling, "ensure_credentials", cfg, _io(cfg))
    return _check_profile(cfg, strict=strict)


#: Asks boto3 who the profile is, in the checkout venv. Prints one JSON object:
#: ``{Arn, Account}`` or ``{error}``; exit 3 when boto3 is not installed yet.
_STS_SRC = (
    "import json, sys\n"
    "try:\n"
    "    import boto3\n"
    "except ImportError:\n"
    "    print(json.dumps({'error': 'boto3 is not installed in the checkout venv'}))\n"
    "    sys.exit(3)\n"
    "try:\n"
    "    r = boto3.Session(profile_name=sys.argv[1]).client('sts').get_caller_identity()\n"
    "    print(json.dumps({'Arn': r['Arn'], 'Account': r['Account']}))\n"
    "except Exception as e:\n"
    "    print(json.dumps({'error': f'{type(e).__name__}: {e}'}))\n"
    "    sys.exit(1)\n"
)


def _check_profile(cfg: dict, strict: bool = True) -> bool:
    """Public credentials step: does the configured profile resolve credentials?

    ``aws sts get-caller-identity --profile <p>`` when the AWS CLI is on the
    search path, else the same call through the checkout venv's boto3.
    Writes nothing: the credential chain is the user's, and its own error is
    shown so they can fix the setting it names.

    ``strict`` is False inside Fresh install, where the venv is not populated
    yet: a profile that cannot be checked then is reported and left to
    ``bin/setup``, which checks it next, instead of failing the install.
    """
    profile = str(cfg.get("aws_profile") or "")
    if not _step(f"check that AWS profile {profile} resolves credentials"):
        return False
    env = {}
    # One region pattern (nmcore.REGION_RE, graph.py's), so this argv never
    # accepts a value the graph client then skips.
    region = str(cfg.get("aws_region") or "").strip()
    if REGION_RE.match(region):
        env["AWS_REGION"] = region
    aws = _which("aws")
    if aws:
        argv = [aws, "sts", "get-caller-identity", "--profile", profile,
                "--query", "Arn", "--output", "text"]
    else:
        root = _resolve_root(cfg)
        py = os.path.join(root, ".venv", "bin", "python3") if root else ""
        if not (py and os.path.isfile(py)):
            if not strict:
                _say("⚠ not checked yet: no AWS CLI and no checkout venv; bin/setup checks the profile next")
                return True
            _say("✗ cannot check the profile: no AWS CLI on PATH and no checkout venv — install the "
                 "AWS CLI, or run Update code first")
            return False
        argv = [py, "-I", "-c", _STS_SRC, profile]
    # quiet: the result is reported below; stdout only, so a stderr note is
    # never read as the result.
    code, out = _run(argv, env_extra=env, quiet=True, stdout_only=bool(not aws))
    if aws:
        first = (out.splitlines() or [""])[0].strip()
        result = {"Arn": first} if first.startswith("arn:") else {}
    else:
        result = _last_json_object(out)
    if code == 0 and result.get("Arn"):
        _say(f"✓ profile {profile} resolves to {result['Arn']}")
        return True
    if code == 3 and not aws and not strict:
        _say("⚠ not checked yet: the checkout venv has no boto3 until Update code; bin/setup checks "
             "the profile next")
        return True
    reason = result.get("error") or "\n".join(out.splitlines()[-5:]) or f"exit {code}"
    _say(f"✗ profile {profile} does not resolve credentials: {reason}")
    _say("    fix the setting the error names (~/.aws/config, AWS_* variables, an SSO login), "
         "then run Update credentials again")
    return False


def _last_json_object(text: str) -> dict:
    """The last line of *text* that is a JSON object, or ``{}``."""
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                return obj
    return {}


def _resolve_root(cfg: dict) -> str:
    """The NeptuneMemory checkout root, or "" when the marker check fails.

    Delegates to :func:`nmcore.checkout_root` — the guard that keeps a path
    like ``/usr`` from becoming the target of ``git -C <root> pull`` lives in
    ONE place, because two copies of a security-relevant check drift.
    """
    return checkout_root(cfg)


#: One subprocess answers everything the venv decision needs: the version, and
#: whether ``ensurepip`` and ``pip`` are importable. ``-I`` keeps the gateway's
#: PYTHONPATH and the user's site-packages out of the answer.
_PROBE_SRC = (
    "import sys, importlib.util as u\n"
    "def has(m):\n"
    "    try:\n"
    "        return u.find_spec(m) is not None\n"
    "    except Exception:\n"
    "        return False\n"
    "print(sys.version_info[0], sys.version_info[1], int(has('ensurepip')), int(has('pip')))\n"
)


def _probe_python(py: str) -> dict:
    """What *py* is: ``{"version": (major, minor), "ensurepip": bool, "pip": bool}``.

    ``{}`` when it cannot be run at all — a dangling venv symlink whose base
    interpreter was deleted or upgraded away, a non-executable file.
    """
    try:
        r = subprocess.run(  # noqa: S603 — fixed argv, no shell
            [py, "-I", "-c", _PROBE_SRC], capture_output=True, text=True, timeout=20, check=False
        )
        if r.returncode == 0:
            major, minor, ensurepip, pip = (int(x) for x in r.stdout.split())
            return {"version": (major, minor), "ensurepip": bool(ensurepip), "pip": bool(pip)}
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return {}


def _in_range(probe: dict) -> bool:
    return bool(probe) and _MIN_PYTHON <= tuple(probe["version"]) < _MAX_PYTHON


def _range_text() -> str:
    return f"{_MIN_PYTHON[0]}.{_MIN_PYTHON[1]}–{_MAX_PYTHON[0]}.{_MAX_PYTHON[1] - 1}"


def _version_text(probe: dict) -> str:
    return "%d.%d" % tuple(probe["version"])


def _python_verdict(py: str, probe: dict) -> str:
    """Why an interpreter can or cannot carry the venv, in a few words."""
    if not probe:
        return "does not run"
    if not _in_range(probe):
        return f"{_version_text(probe)}, outside the supported {_range_text()}"
    if not probe["ensurepip"]:
        return f"{_version_text(probe)} without ensurepip, so a venv built on it has no pip"
    if _replaced_on_update(py):
        return f"{_version_text(probe)}, but a KiroCrew or tool-manager update deletes it"
    return _version_text(probe)


def _scan_pythons():
    """Every interpreter the venv could be built on, best first, each probed.

    The versioned names on PATH (newest first), bare ``python3``, then the
    gateway's own interpreter. One binary reached by two names
    (``python3`` → ``python3.12``) is probed once.

    A generator, probed as it is consumed: each probe is a subprocess with a
    20 s timeout, so :func:`_find_python` stops at the first interpreter that
    qualifies instead of probing them all. Wrap it in
    ``list()`` to see every candidate.

    @yields ``(path, probe)``
    """
    paths = [_which(n) for n in _PYTHON_CANDIDATES]
    if _PATH_RE.match(sys.executable or ""):
        paths.append(sys.executable)
    seen: set = set()
    for py in paths:
        if not py:
            continue
        real = os.path.realpath(py)
        if real in seen:
            continue
        seen.add(real)
        yield py, _probe_python(py)


def _replaced_on_update(py: str) -> bool:
    """Does *py* live where a KiroCrew or tool-manager update deletes it?

    A venv keeps pointing at its base interpreter, so one built on such a
    python dangles after the next update. Two places, judged by real path so
    an alias on PATH counts too:

    * KiroCrew's desktop bundle. KiroCrew's own sentinel for it is a
      ``backend-dist`` path component (``platform_compat.BUNDLED_BACKEND_DIST_DIRNAME``).
      That bundle's ``bin`` is on PATH in agent shells (measured), so its
      ``python3.12`` turns up as an ordinary PATH candidate.
    * A tool manager's payload: the ``tools`` dir beside one of the edition's
      ``bin_dirs`` (``<manager>/bin`` links into
      ``<manager>/tools/<tool>/<version>/``, which the next update replaces).
    """
    real = Path(os.path.realpath(py))
    if "backend-dist" in real.parts:
        return True
    payloads = {Path(os.path.realpath(os.path.expanduser(d))).parent / "tools"
                for d in _edition_bin_dirs()}
    return any(p in real.parents for p in payloads)


def _find_python() -> str:
    """The first interpreter that can carry the venv: in range, with
    ``ensurepip``, and not deleted by a KiroCrew or tool-manager update.

    Candidates are the versioned names on PATH, bare ``python3``, then the
    gateway's own interpreter (see :func:`_scan_pythons`). Version alone used
    to decide, so a newer python (Homebrew's ``python3`` is 3.15) built a venv
    the package refuses, and KiroCrew's bundled python (no ``ensurepip`` on
    macOS) built one with no pip.
    """
    global _last_found
    for py, probe in _scan_pythons():
        if _in_range(probe) and probe["ensurepip"] and not _replaced_on_update(py):
            _last_found = (py, probe)
            return py
    return ""


#: The ``(path, probe)`` :func:`_find_python` last returned, so
#: :func:`_venv_base` does not probe the winner a second time.
_last_found: tuple = ("", {})


#: The Python a uv-built venv gets: what KiroCrew uses for its own runtime,
#: and the version this package's CI runs.
_UV_PYTHON = "3.12"


def _uv() -> str:
    """KiroCrew's own ``uv``, else one on the search path, else "".

    uv is a declared dependency of KiroCrew, and its wheel puts the binary in
    the same directory as the interpreter the gateway runs on. That covers both
    the desktop bundle (``…/backend-dist/…/bin/uv``) and a pip-installed
    KiroCrew. That directory is not necessarily on the gateway's PATH.
    """
    beside = os.path.join(os.path.dirname(sys.executable or ""), "uv")
    if sys.executable and _PATH_RE.match(beside) and os.path.isfile(beside) and os.access(beside, os.X_OK):
        return beside
    return _which("uv")


def _venv_base() -> tuple:
    """What a new ``.venv`` is built on: ``(kind, path, probe)``, with *kind*
    ``"python"``, ``"uv"`` or ``""`` (nothing usable). The preflight and the
    job both ask this, so they cannot disagree.

    1. A Python that can carry the venv (:func:`_find_python`). Nothing is
       downloaded.
    2. Otherwise, KiroCrew's uv, which installs a uv-managed CPython 3.12 once
       into ``~/.local/share/uv/python`` (about 70 MB). This is how KiroCrew
       provisions Python for its own local model runtime
       (``uv venv --python 3.12``). The result survives KiroCrew updates.
    """
    global _last_found
    _last_found = ("", {})  # only this call's find counts
    py = _find_python()
    if py:
        found, probe = _last_found
        return "python", py, probe if found == py else _probe_python(py)
    uv = _uv()
    if uv:
        return "uv", uv, {}
    return "", "", {}


def _venv_state(root: str) -> tuple:
    """``(state, detail, probe)`` for the checkout's ``.venv``.

    * ``missing`` — there is no ``.venv``.
    * ``ok`` — its python runs, is in range and has pip.
    * ``nopip`` — its python runs and is in range, but has no pip: a venv made
      by ``uv``, or one whose ``venv`` run failed at the pip bootstrap.
    * ``broken`` — anything else: the python does not run (its base moved or
      was deleted) or is outside the supported range.

    A venv in any state but ``ok`` used to be reused as long as
    ``.venv/bin/python3`` existed, so one failed attempt failed every later
    Update code the same way, even after the right python was installed.
    """
    venv_dir = os.path.join(root, ".venv")
    venv_py = os.path.join(venv_dir, "bin", "python3")
    if not os.path.lexists(venv_dir):
        return "missing", "no .venv", {}
    probe = _probe_python(venv_py) if os.path.lexists(venv_py) else {}
    if not probe:
        return "broken", "its python does not run (base interpreter moved or deleted)", probe
    if not _in_range(probe):
        return "broken", f"its python is {_version_text(probe)}, outside the supported {_range_text()}", probe
    if not probe["pip"]:
        return "nopip", f"its python ({_version_text(probe)}) has no pip", probe
    return "ok", _version_text(probe), probe


def _clear_refusal(venv_dir: str) -> str:
    """"" when *venv_dir* may be wiped and rebuilt, else the reason it may not.

    ``venv --clear`` deletes the directory's contents. Through a symlinked
    ``.venv`` that is somebody else's directory, and a ``.venv`` with no
    ``pyvenv.cfg`` is not a venv at all. Both are left to a human.
    """
    if os.path.islink(venv_dir):
        return f"it is a symlink to {os.path.realpath(venv_dir)}"
    if not os.path.isfile(os.path.join(venv_dir, "pyvenv.cfg")):
        return "it has no pyvenv.cfg, so it is not a venv"
    return ""


def _venv_plan(root: str) -> tuple:
    """What :func:`_ensure_venv` will do with the checkout's ``.venv``:
    ``(action, detail, probe)``.

    ``reuse`` (healthy), ``repair`` (add pip in place), ``create`` (none yet),
    ``rebuild`` (``--clear`` then build), or ``refuse`` (unhealthy and not ours
    to wipe). The preflight reads the same answer, so a job cannot pass the
    preflight and then refuse the venv.

    A ``.venv`` is written to, by repair or rebuild, only when it is a real,
    non-symlinked venv (:func:`_clear_refusal`). A symlinked one is somebody
    else's environment, and ensurepip into an interpreter that is not a venv
    installs pip into that interpreter's own environment.
    """
    venv_dir = os.path.join(root, ".venv")
    state, detail, probe = _venv_state(root)
    if state == "ok":
        return "reuse", detail, probe
    if state == "missing":
        return "create", detail, probe
    refusal = _clear_refusal(venv_dir)
    if refusal:
        return "refuse", f"{detail}; it will not be touched: {refusal}", probe
    if state == "nopip" and probe.get("ensurepip"):
        return "repair", detail, probe
    return "rebuild", detail, probe


def _build_venv(base: tuple, venv_dir: str, rebuild: bool, root: str) -> int:
    """Build *venv_dir* on *base* (from :func:`_venv_base`); returns the exit code."""
    kind, path, _ = base
    clear = ["--clear"] if rebuild else []
    if kind == "uv":
        # --managed-python: the interpreter uv downloads once into
        # ~/.local/share/uv/python, never one that happens to be on PATH
        # (_venv_base already looked there). --seed puts pip in the venv,
        # which pip install and Update code use from then on.
        return _run([path, "venv", "--quiet", "--managed-python", "--python", _UV_PYTHON,
                     "--seed", *clear, venv_dir], cwd=root)[0]
    return _run([path, "-m", "venv", *clear, venv_dir], cwd=root)[0]


def _base_label(base: tuple) -> str:
    kind, path, probe = base
    if kind == "uv":
        return f"a uv-managed CPython {_UV_PYTHON}, installed by KiroCrew's uv ({path})"
    return f"{path} ({_version_text(probe)})" if probe else path


def _create_venv(root: str) -> str:
    """The checkout's ``.venv`` python, made usable but not populated.

    Creates, repairs or rebuilds the venv as :func:`_venv_plan` says (a new
    one is built on :func:`_venv_base`, which falls back to KiroCrew's uv).
    No ``pip install``: :func:`_ensure_venv` populates it, so a Fresh install
    runs it once. The credentials step calls this alone, because the helper
    it records in the stanza is stdlib-only.

    @returns the venv python path, or "" after saying why
    """
    venv_dir = os.path.join(root, ".venv")
    venv_py = os.path.join(venv_dir, "bin", "python3")
    action, detail, _ = _venv_plan(root)
    if action == "refuse":
        _say(f"✗ .venv is unusable ({detail}) — remove it and retry")
        return ""
    if action == "repair":
        if not _step(f"add pip to .venv in place ({detail})"):
            return ""
        code, _ = _run([venv_py, "-m", "ensurepip", "--default-pip"], cwd=root)
        state, detail, _ = _venv_state(root)
        if code != 0 or state != "ok":
            # The venv's python is valid and carries ensurepip, so a rebuild
            # would not fix what failed, and --clear would wipe a working
            # (uv) environment. Stop and say so.
            _say(f"✗ could not add pip to .venv in place ({detail}); it was left as it is — "
                 "retry, or remove .venv to have it rebuilt")
            return ""
    if action in ("create", "rebuild"):
        base = _venv_base()
        if not base[0]:
            _say(f"✗ no Python {_range_text()} that can build a venv, and no uv to install one — "
                 "install one (e.g. python3.12) and retry")
            return ""
        rebuild = action == "rebuild"
        if not _step(f"{'rebuild' if rebuild else 'create'} .venv on {_base_label(base)}"
                     + (f" — {detail}" if rebuild else "")):
            return ""
        code = _build_venv(base, venv_dir, rebuild, root)
        state, detail, _ = _venv_state(root)
        if code != 0 or state != "ok":
            if base[0] == "uv":
                _say(f"✗ uv could not build .venv on CPython {_UV_PYTHON} (output above; a blocked "
                     f"download is the usual cause). Install Python {_UV_PYTHON} yourself "
                     f"({_python_fix(_host_os(), [])}) and retry")
            else:
                _say(f"✗ building .venv failed ({detail})")
            return ""
        _say(f"✓ venv {'rebuilt' if rebuild else 'created'}")
    return venv_py


def _ensure_venv(root: str) -> str:
    """The checkout's ``.venv`` python, created, repaired, then populated.

    ``bin/setup`` refuses to run outside an environment that has the package
    installed ("Missing dependencies: mcp, detect-secrets") — the README's
    install sequence is venv → ``pip install .`` → ``bin/setup``, and a FRESH
    checkout has done none of it. A healthy venv is reused, so a re-run of
    Update code costs one ``pip install .`` (a no-op when nothing changed).

    An unhealthy one is repaired, never reused (see :func:`_venv_plan`). Pip
    is added in place when the venv's own python carries ``ensurepip``; if that
    fails, the venv is left as it is. Otherwise it is rebuilt with ``--clear``,
    which is required: ``venv`` over a venv whose interpreter symlink dangles
    fails with ``[Errno 2] No such file or directory`` (measured). A new venv
    is built on :func:`_venv_base`.

    @returns the venv python path, or "" after saying why
    """
    venv_py = _create_venv(root)
    if not venv_py:
        return ""
    # The episode-index deps (tantivy, starlette, uvicorn) are now core
    # dependencies — a bare `pip install .` includes them. `web` is the
    # optional browser UI (FastAPI), cheap to carry. Same set the
    # Makefile's `make install` uses, minus `dev`.
    if not _step(f"pip install .{VENV_EXTRAS} (into .venv)"):
        return ""
    code, _ = _run([venv_py, "-m", "pip", "install", "--quiet", f".{VENV_EXTRAS}"], cwd=root)
    if code != 0:
        _say("✗ pip install . failed")
        return ""
    _say("✓ package installed")
    return venv_py


#: The lock file the control center's ``neptune-memory update apply`` holds for
#: its whole apply, under the checkout's git COMMON dir so every
#: worktree of one clone shares it. Both writers pull, rebuild the venv and run
#: bin/setup in the same tree; interleaved, one's ``pip install`` runs against
#: the other's half-pulled sources.
#:
#: Mirrored from control/update.py ``LOCK_NAME`` on purpose, not imported: this
#: app UPDATES the checkout, so it must not import the code it is about to
#: replace (a half-pulled ``neptune_memory`` could fail to import mid-update).
#: The drift guard ``test_lock_contract_matches_update_py`` pins the two equal.
UPDATE_LOCK_NAME = "neptune-memory-update.lock"
UPDATE_LOCK_BUSY = "another NeptuneMemory update is running (neptune-memory update apply)"


#: The env keys ``neptune-memory update apply`` drops before every git call
#: (control/checkout.py ``GIT_LOCATION_ENV``, via update.py ``_git_env``). The
#: app runs outside that package, so the set is mirrored here IN FULL; both
#: sides must resolve the SAME common dir or they take different update locks.
#: Mirrored, not imported, for the same reason as
#: ``UPDATE_LOCK_NAME``; the same drift guard pins the two sets equal.
_GIT_REDIRECT_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                     "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
                     "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM")


class _CommonDirError(Exception):
    """*root* is (or may be) a git tree, but its common dir could not be resolved."""


def _git_common_dir(root: str) -> str:
    """Absolute ``git rev-parse --git-common-dir`` for *root*, or "" (not a git tree).

    Any OTHER failure (git missing in a tree that has ``.git``, a spawn error or
    timeout, an unexpected git error, unusable output) raises
    :class:`_CommonDirError`, so the caller fails CLOSED like
    ``update.checkout_lock`` does: an update must never run without the shared
    lock just because git was flaky.
    """
    has_git_entry = os.path.lexists(os.path.join(root, ".git"))
    git = _which("git")
    if not git:
        if has_git_entry:
            raise _CommonDirError("git is not on PATH")
        return ""
    # A stray GIT_DIR / GIT_WORK_TREE / GIT_CEILING_DIRECTORIES ... would point
    # git at another repo, or none.
    env = {k: v for k, v in os.environ.items() if k not in _GIT_REDIRECT_ENV}
    try:
        proc = subprocess.run([git, "-C", root, "rev-parse", "--git-common-dir"],  # noqa: S603
                              capture_output=True, text=True, timeout=10, check=False, env=env)
    except OSError as exc:
        # git could not be started at all: the same case as git missing. A
        # tree with no .git entry is then not a git tree (no lock to take),
        # as before; a tree that has one still fails closed.
        if has_git_entry:
            raise _CommonDirError(f"cannot run git: {exc}") from exc
        return ""
    except subprocess.SubprocessError as exc:
        raise _CommonDirError(f"git rev-parse failed: {exc}") from exc
    out = (proc.stdout or "").strip()
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        if "not a git repository" in err.lower():
            return ""  # a tarball / copied tree: there is no shared lock to take
        raise _CommonDirError(f"git rev-parse exited {proc.returncode}: {err.splitlines()[-1] if err else ''}")
    if not out or "\n" in out:
        raise _CommonDirError("git rev-parse gave unusable output")
    path = out if os.path.isabs(out) else os.path.join(root, out)
    if not os.path.isdir(path):
        raise _CommonDirError(f"{path} is not a directory")
    return os.path.realpath(path)


def _acquire_update_lock(root: str):
    """Take the shared checkout update lock without waiting.

    @returns ``(fd, "")`` held (``fd`` is -1 when the tree has no git dir, so
        there is no shared lock to take), or ``(None, reason)`` when busy or
        unsafe. The caller releases with :func:`_release_update_lock`.
    """
    import fcntl

    try:
        common = _git_common_dir(root)
    except _CommonDirError as exc:
        return None, f"cannot resolve the git common dir of {root} for the update lock: {exc}"
    if not common:
        return -1, ""
    path = os.path.join(common, UPDATE_LOCK_NAME)
    try:
        # O_NOFOLLOW: a planted symlink must not turn the lock into a write elsewhere.
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        return None, f"cannot open the update lock {path}: {exc.strerror or exc}"
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None, UPDATE_LOCK_BUSY
    except OSError as exc:
        os.close(fd)
        return None, f"cannot take the update lock {path}: {exc.strerror or exc}"
    return fd, ""


def _release_update_lock(fd) -> None:
    import fcntl

    if isinstance(fd, int) and fd >= 0:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def checkout_head(root: str) -> str:
    """``git rev-parse HEAD`` of *root*, or "" when it cannot be read (no git,
    not a git tree, git failed). Never raises."""
    git = _which("git")
    if not git or not root:
        return ""
    env = {k: v for k, v in os.environ.items() if k not in _GIT_REDIRECT_ENV}
    try:
        proc = subprocess.run([git, "-C", root, "rev-parse", "HEAD"],  # noqa: S603 — fixed argv
                              capture_output=True, text=True, timeout=10, check=False, env=env)
    except (OSError, subprocess.SubprocessError):
        return ""
    out = (proc.stdout or "").strip()
    return out if proc.returncode == 0 and out and "\n" not in out else ""


def _update_code(cfg: dict) -> bool:
    """Pull, then re-install the venv, launchers, and agents — under the shared
    checkout update lock, so it never interleaves with ``update apply``. When
    the pull moved HEAD, the background worker is restarted on the new code
    afterwards (:func:`_restart_supervisor_after_update`)."""
    root = _resolve_root(cfg)
    if not root:
        _say("✗ no NeptuneMemory checkout found — run Fresh install instead")
        return False
    fd, reason = _acquire_update_lock(root)
    if fd is None:
        _say(f"✗ {reason}")
        return False
    try:
        # Read under the lock: no other updater can move HEAD before the pull.
        before = checkout_head(root)
        ok = _update_code_locked(cfg, root)
        if ok:
            _stamp_installed_head(root)
    finally:
        _release_update_lock(fd)
    _restart_supervisor_after_update(cfg, root, before, ok)
    return ok


#: bin/worker-supervisor's INSTALLED_HEAD_STAMP: the commit an update last
#: installed into the venv. A supervisor re-execs itself onto a fast-forward
#: only when this names it, so a developer's commits never restart it.
INSTALLED_HEAD_STAMP = "neptune-memory-installed-head"


def _stamp_installed_head(root: str) -> None:
    """Record the checkout HEAD as installed in ``<root>/.venv``. Best-effort."""
    head = checkout_head(root)
    venv = os.path.join(root, ".venv")
    if not head or not os.path.isdir(venv):
        return
    tmp = os.path.join(venv, f".{INSTALLED_HEAD_STAMP}.{os.getpid()}")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(head + "\n")
        os.replace(tmp, os.path.join(venv, INSTALLED_HEAD_STAMP))
    except OSError as exc:
        log(f"update: installed-head stamp not written ({type(exc).__name__}: {exc})")
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _restart_supervisor_after_update(cfg: dict, root: str, before: str, ok: bool) -> None:
    """Restart the graph's worker supervisor when the update moved HEAD.

    Nothing else does it: bin/setup's ensure-running and the app's on_startup
    see the held partition lock and leave the old process running the code
    it imported, and its version string does not change between two commits
    of one release, so only a disable/enable replaced it. Runs after the
    update lock is released, and only after a successful pipeline (a failed
    one may have left the venv half installed). ``force=True`` goes through
    :func:`nmcore.restart_supervisor_if_older`'s safe sequence: SIGTERM, wait
    for the lock, let in-flight work drain up to the lease, then start with
    the app's env. Never raises."""
    try:
        after = checkout_head(root)
        if not before or not after or before == after:
            return
        if not ok:
            _say("⚠ the code changed but the update did not finish — "
                 "the background worker was not restarted")
            return
        if not cfg.get("graph_id"):
            return   # no graph, no supervisor: it starts once one is saved
        from . import SUPERVISOR_LEASE_S, restart_supervisor_if_older

        res = restart_supervisor_if_older(cfg, force=True)
        # Say what happened, not what was hoped for: a relaunch is only
        # requested here (the drain and the start run afterwards), and a stop
        # the running worker refused leaves it on the old code.
        if res.get("ok") and res.get("requested"):
            _say("✓ background worker restart requested: running tasks finish first, then it "
                 f"starts on the new code (within {int(SUPERVISOR_LEASE_S // 60)} minutes)")
        elif res.get("ok"):
            _say("✓ background worker started on the new code")
        elif res.get("refused"):
            _say(f"⚠ could not signal the running background worker ({res.get('detail')}) — it "
                 "keeps the old code; disable and enable the app to restart it")
        else:
            _say(f"⚠ background worker restart failed ({res.get('detail')}) — "
                 "disable and enable the app to restart it")
    except Exception as exc:  # noqa: BLE001 — the update itself already succeeded
        _say(f"⚠ background worker restart failed ({type(exc).__name__}: {exc})")


def _update_code_locked(cfg: dict, root: str) -> bool:
    """The update pipeline proper; the caller holds the update lock."""
    _say(f"    checkout: {root}")

    git = _which("git")
    if git and _step("git pull --ff-only"):
        code, out = _run([git, "-C", root, "pull", "--ff-only"])
        if code != 0:
            # A branch with no upstream, or a non-fast-forward, is expected on a
            # working branch — warn and continue rather than fail the pipeline.
            _say("⚠ git pull --ff-only skipped (no upstream or not fast-forward) — continuing")
        else:
            _say("✓ pulled")

    setup = os.path.join(root, "bin", "setup")
    py = _ensure_venv(root)
    if not py:
        return False

    if not cfg.get("graph_id"):
        # bin/setup refuses without NEPTUNE_GRAPH_ID (it bootstraps the graph
        # schema and bakes the id into the agent config). Everything before
        # this point needs no AWS at all, so an install can land the checkout,
        # venv and launchers first and finish once a graph is configured —
        # put_config kicks that Update automatically when the id arrives.
        _say("    no graph configured — bin/setup deferred until a graph id is saved in Settings")
    else:
        if not _step("bin/setup (venv + install + skills + agents)"):
            return False
        # bin/setup reads --region and writes it into the agent configs.
        # Without it setup keeps the region an earlier run stored for this
        # graph, else uses us-east-1 (_run drops an inherited
        # NEPTUNE_GRAPH_REGION and AWS_DEFAULT_REGION, so setup's two
        # environment sources are empty here). Passed explicitly so the graph
        # check and the rendered configs name the graph's region.
        # Passed only for a choice. "" is none (a fresh install, a probe that
        # found the graph nowhere, or a Settings field left empty), and then
        # bin/setup keeps the region it was given, as `bin/setup --region
        # eu-west-1` on the checkout. A move back to us-east-1 is a
        # choice: typed in Settings, or confirmed by the migration, it is
        # stored as "us-east-1" and reaches the agent configs here.
        region = configured_region(cfg)
        region_args = ["--region", region] if region else []
        code, _ = _run([py, setup, "--global-agents", *region_args], cwd=root, env_extra=graph_env(cfg))
        if code != 0:
            _say("⚠ bin/setup --global-agents failed — retrying without the flag")
            if not _step("bin/setup (fallback)"):
                return False
            code, _ = _run([py, setup, *region_args], cwd=root, env_extra=graph_env(cfg))
            if code != 0:
                _say("✗ bin/setup failed")
                return False
        _say("✓ setup complete")
        if _step("re-wire agent MCP entries"):
            _rewire_agent_mcp()

    launchers = os.path.join(root, "bin", "install-launchers")
    if os.path.isfile(launchers) and _step("install launchers into ~/.local/bin"):
        # --keep-foreign: never move another checkout's launchers (the user's
        # own control-center checkout) onto this store clone.
        code, _ = _run([py, launchers, "--keep-foreign"], cwd=root)
        _say("✓ launchers installed" if code == 0 else "⚠ launcher install reported a problem")

    # The SOP skill links under <crew>/skills are created by KiroCrew's
    # registration and by nothing else — a fresh install whose link was
    # removed stayed unlinked until a disable/enable. Restore them here so a
    # Maintenance run leaves the skills agents load pointing at THIS checkout's
    # installed copy.
    if _step("restore skill links"):
        from . import wiring

        from . import skill_source_root

        # Link to the CHECKOUT's skills, not the App Store copy: the package
        # bin/setup just installed came from the checkout, and the procedure
        # template its pin compares against must match it.
        app_root = skill_source_root(cfg, Path(__file__).resolve().parent.parent)
        _say(f"    skills from: {app_root}")
        result = wiring.install_skills(app_root)
        for name, reason in result.get("skipped", []):
            _say(f"⚠ skill {name}: {reason}")
        _say(f"✓ skill links: {', '.join(result.get('linked', [])) or 'none'}")
    if _step("refresh installed app copy"):
        return _refresh_app_copy(root)
    return True


def _installed_app_root() -> Path:
    """The app tree this gateway runs: KiroCrew's installed copy (or a dev tree)."""
    return Path(__file__).resolve().parent.parent


def _refresh_app_copy(root: str) -> bool:
    """Sync the checkout's integrations/kirocrew over the installed app copy
    (nmcore/app_refresh.py). @returns False when it failed or did not converge."""
    from . import CHECKOUT_APP_REL, app_refresh

    try:
        res = app_refresh.refresh(Path(root) / CHECKOUT_APP_REL, _installed_app_root())
    except OSError as exc:
        _say(f"✗ app copy refresh stopped part way ({exc}); run Update code again to finish it")
        return False
    owner = (f"run: kirocrew app update neptune-memory --source {res['src']} (if KiroCrew refuses "
             "it, uninstall the app and install it from that directory; data/ is kept)")
    if res["status"] != "synced":  # skipped, same, or refused (nothing was written)
        _say({"skipped": f"    app copy: nothing to refresh ({res['reason']})",
              "same": f"✓ app copy {res['dst']} already matches the checkout ({res.get('after')})"}.get(
            res["status"], f"⚠ app copy {res['dst']} not refreshed: {res['reason']}. {owner}"))
        return True
    reload = "; KiroCrew reloads its hooks within ~15 s, no restart" if res["hooks_changed"] else ""
    _say(f"✓ app copy {res['dst']} refreshed: {res['copied']} written, {res['deleted']} removed "
         f"({res['before']} → {res['after']}){reload}")
    if res["toggle"]:
        _say(f"⚠ app.json changed {', '.join(res['toggle'])}: turn the app off and on "
             "(kirocrew app disable neptune-memory, then enable) so KiroCrew registers them")
    if res.get("recorded_source", "").startswith("registry:"):
        _say(f"⚠ KiroCrew records {res['recorded_source']} as the source, so a store Update would put "
             f"the registry's code back. To record the checkout: {owner}")
    if not res["verified"]:
        _say("✗ app copy still differs from the checkout after the sync; run Update code again")
    return res["verified"]


def _rewire_agent_mcp() -> bool:
    """Put the app's MCP entries back after ``bin/setup --global-agents``.

    bin/setup rewrites every NeptuneMemory* agent config with its own
    ``neptune-memory`` entry (direct mcp-server, AWS_PROFILE) — the form that
    cannot resolve credentials inside the KiroCrew sandbox. The app's on_startup
    wiring replaces it with the scope shim, but a Maintenance job no longer
    ends in a gateway restart, so nothing re-ran that wiring. The per-turn
    repair cannot cover for it: it runs inside the kiro-cli sandbox, which
    denies writes to ~/.kiro/agents. This job runs in the gateway, so it can.

    Mirrors backend/hooks.py on_startup: pin the interpreter first, then the
    scope shim, then kirocrew-core/cron. Best-effort — a failure is reported
    in the job log, not raised, since setup itself succeeded.

    @returns True when every write landed
    """
    from . import data_dir, wiring

    app_root = Path(__file__).resolve().parent.parent
    shim = app_root / "bin" / "nm-kirocrew-mcp-shim"
    try:
        agents = wiring.rewire_agent_configs(shim, data_dir())
    except Exception as exc:  # noqa: BLE001 — report, never fail a finished setup
        _say(f"⚠ agent MCP re-wire failed ({type(exc).__name__}: {exc}) — Re-wire in Settings")
        log(f"admin: agent MCP re-wire failed ({type(exc).__name__}: {exc})")
        return False
    added = agents.get("added") or []
    skipped = int(agents.get("skipped") or 0)
    _say(f"✓ agent MCP entries: {len(added)} rewired, {skipped} skipped")
    if skipped:
        _say("⚠ some agent configs were not rewired — see nm-kirocrew.log")
    return not skipped


def _stop_stale_supervisor(cfg: dict) -> None:
    """A supervisor from a PREVIOUS checkout may still hold this graph's dispatch
    partition; bin/setup would then report "already running" and the new
    checkout's venv would never serve dispatch. Stop it so setup starts ours."""
    gid = str(cfg.get("graph_id") or "")
    if gid and _step("stop any stale worker supervisor"):
        from . import stop_supervisor

        res = stop_supervisor(gid)
        _say(("✓ " if res.get("stopped") else "    ") + str(res.get("detail", "")))


def _clone_from_store(cfg: dict, dest: str) -> bool:
    """Create the checkout at *dest* from the App Store's own clone.

    The store install already fetched the whole repo (pinned to the commit it
    installed) into ``<crew>/app-sources/neptune-memory``; cloning THAT is a
    local copy — no second network fetch, and the install is the
    same bytes the app runs. ``origin`` is re-pointed at the real remote so
    Update code's ``git pull`` survives the store moving its clone aside.
    """
    src = store_source_clone()
    if not src:
        return False
    git = _which("git")
    if not git:
        _say("✗ git not found — cannot clone the store's checkout")
        return False
    if not _step(f"git clone (from the App Store's clone) into {dest}"):
        return False
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    code, _ = _run([git, "clone", "--quiet", src, dest])
    if code != 0:
        _say("✗ git clone failed")
        return False
    code, remote = _run([git, "-C", src, "remote", "get-url", "origin"], quiet=True)
    remote = remote.strip()
    if code == 0 and remote and remote != src:
        code, _ = _run([git, "-C", dest, "remote", "set-url", "origin", remote], quiet=True)
        # The store clone is single-branch; a plain set-url would make the next
        # `git pull` fetch EVERY branch of the remote. Track just the one.
        bcode, branch = _run([git, "-C", dest, "rev-parse", "--abbrev-ref", "HEAD"], quiet=True)
        branch = branch.strip()
        if code == 0 and bcode == 0 and branch and branch != "HEAD":
            _run([git, "-C", dest, "config", "remote.origin.fetch",
                  f"+refs/heads/{branch}:refs/remotes/origin/{branch}"], quiet=True)
        _say(f"✓ cloned; origin → {remote}" if code == 0 else "✓ cloned (origin left at the store clone)")
    else:
        _say("✓ cloned")
    return True


def _workspace_marker(tooling: dict) -> str:
    """The file that marks an edition's existing workspace (``text``), or ""."""
    return str((tooling.get("text") or {}).get("workspace_marker") or "")


def _is_edition_workspace(ws: str, tooling: dict) -> bool:
    marker = _workspace_marker(tooling)
    return bool(marker) and os.path.isfile(os.path.join(ws, marker))


def _checkout_target_refusal(cfg: dict, tooling: dict | None = None) -> str:
    """"" when a new checkout may be created at the Installation path, else why not.

    Shared by :func:`_ensure_checkout` and the preflight, so a target the job
    refuses cannot pass the preflight first. An existing
    checkout, or an edition's existing workspace (its ``workspace_marker``),
    is fine. A non-empty directory holding anything else is the user's files
    and is never turned into a checkout.
    """
    tooling = _tooling() if tooling is None else tooling
    if _resolve_root(cfg):
        return ""
    ws = workspace_root(cfg)
    if _is_edition_workspace(ws, tooling):
        return ""
    try:
        foreign = os.path.isdir(ws) and bool(os.listdir(ws))
    except OSError as exc:
        return f"{ws} cannot be read ({exc.strerror or exc})"
    if foreign:
        return f"{ws} exists and is not empty, and holds no NeptuneMemory checkout"
    return ""


#: Shown when there is no checkout and nothing to clone it from.
_NO_SOURCE_FIX = ("clone the NeptuneMemory repository into the Installation path with git, "
                  "then run Update code")


def _ensure_checkout(cfg: dict, tooling: dict | None = None) -> bool:
    """Make sure a NeptuneMemory checkout exists at the Installation path.

    Blank path = ``~/KiroCrew_NeptuneMemory``. An existing checkout is
    reused; a non-empty directory holding anything else is refused rather
    than turned into a checkout over the user's files. The edition's
    ``create_checkout`` makes the checkout when it has one; otherwise it is a
    ``git clone`` of the App Store's clone (what a store user has).
    """
    tooling = _tooling() if tooling is None else tooling
    if _resolve_root(cfg):
        _say("    checkout already present — skipping checkout creation")
        return True
    refusal = _checkout_target_refusal(cfg, tooling)
    if refusal:
        _say(f"✗ {refusal} — pick an empty or new path")
        return False
    ws = workspace_root(cfg)
    _stop_stale_supervisor(cfg)
    if "create_checkout" in tooling:
        return _call_hook(tooling, "create_checkout", cfg, ws, _io(cfg))
    if store_source_clone():
        return _clone_from_store(cfg, ws)
    _say(f"✗ no App Store clone on this host to create the checkout from: {_NO_SOURCE_FIX}")
    return False


def _fresh_install(cfg: dict, tooling: dict | None = None) -> bool:
    """Create the checkout when absent, then run the update path."""
    return _ensure_checkout(cfg, tooling) and _update_code(cfg)


# ============================================================================
# Preflight — every prerequisite, checked before anything changes
# ============================================================================

#: Package-manager fixes per host family, for the tools the jobs invoke.
#: AL2023 ships without cronie, and its crond is not enabled once installed:
#: without the systemctl half the refresh cron is written and never runs.
_PKG_FIX = {
    "git": {
        "macos": "xcode-select --install",
        "amzn2": "sudo yum install git",
        "amzn2023": "sudo dnf install git",
        "debian": "sudo apt install git",
    },
}


def _host_os(os_release: str = "/etc/os-release") -> str:
    """``macos``, ``amzn2``, ``amzn2023``, ``debian`` (the Debian/Ubuntu family) or ``linux``."""
    if sys.platform == "darwin":
        return "macos"
    fields = {}
    try:
        for line in Path(os_release).read_text(encoding="utf-8").splitlines():
            key, sep, val = line.partition("=")
            if sep:
                fields[key.strip()] = val.strip().strip("\"'")
    except OSError:
        return "linux"
    if fields.get("ID") == "amzn" and fields.get("VERSION_ID") in ("2", "2023"):
        return "amzn" + fields["VERSION_ID"]
    if fields.get("ID") in ("debian", "ubuntu") or "debian" in fields.get("ID_LIKE", "").split():
        return "debian"
    return "linux"


def _pkg_fix(tool: str, host: str) -> str:
    return _PKG_FIX[tool].get(host, f"install {tool} with this host's package manager")


def _python_fix(host: str, scanned: list) -> str:
    if host == "debian":
        # An in-range python whose only gap is ensurepip: Debian and Ubuntu
        # split it into the -venv package for that exact version.
        for _, probe in scanned:
            if _in_range(probe) and not probe["ensurepip"]:
                return "sudo apt install python%d.%d-venv" % tuple(probe["version"])
        return "sudo apt install python3.12 python3.12-venv"
    if host == "macos":
        return "brew install python@3.12"
    if host == "amzn2023":
        return "sudo dnf install python3.12"
    return (f"install Python 3.12 (any {_range_text()} with ensurepip) and put it on PATH — "
            "this OS has no python3.12 package; pyenv can build one")


def _python_label(py: str) -> str:
    return "KiroCrew's own python" if py == sys.executable else py


#: Keys of a preflight row, an edition's included.
_ROW_KEYS = ("name", "ok", "blocking", "detail", "fix")


def _edition_rows(mode: str, cfg: dict, tooling: dict, facts: dict) -> list:
    """The edition's own preflight rows (``host_tooling.preflight``).

    It gets *cfg* plus ``_host``: the facts this preflight already resolved
    (``workspace``, ``checkout``, ``store_clone``) and the app's binary
    resolver (``which``), so its rows follow the same decisions. A raise or a
    malformed row is one blocking ``edition`` row, never a pass.
    """
    if "preflight" not in tooling:
        return []
    try:
        rows = tooling["preflight"](mode, {**cfg, "_host": dict(facts)})
        if not isinstance(rows, list) or not all(
                isinstance(r, dict) and set(r) == set(_ROW_KEYS) for r in rows):
            raise ValueError("rows must be {name, ok, blocking, detail, fix} records")
    except Exception as exc:  # noqa: BLE001 — reported as a blocking row
        return [{"name": "edition", "ok": False, "blocking": True,
                 "detail": f"the edition preflight failed ({type(exc).__name__}: {exc})",
                 "fix": "reinstall the app, or report the error"}]
    return [{"name": str(r["name"]), "ok": bool(r["ok"]),
             "blocking": bool(r["blocking"] and not r["ok"]),
             "detail": str(r["detail"]), "fix": "" if r["ok"] else str(r["fix"])} for r in rows]


def preflight(mode: str, cfg: dict, tooling: dict | None = None) -> dict:
    """Every prerequisite *mode* needs, checked before any step changes anything.

    Read-only: resolves binaries and probes interpreters, plus whatever the
    edition's ``preflight`` reads. It reports ALL the gaps at once. Without
    it the job failed on the first gap (or partway through, after cloning),
    and the user found the next one only after fixing that and retrying.

    A check that cannot reach a verdict is a warning, never a block: a
    preflight that refuses a working host is worse than none.

    Edition rows come first, then the app's own.

    @returns ``{"ok": bool, "checks": [{name, ok, blocking, detail, fix}]}``
    """
    tooling = _tooling() if tooling is None else tooling
    host = _host_os()
    checks: list = []

    def add(name: str, ok, detail: str, fix: str = "", blocking: bool = True) -> None:
        checks.append({"name": name, "ok": bool(ok), "blocking": bool(blocking and not ok),
                       "detail": detail, "fix": "" if ok else fix})

    root = _resolve_root(cfg)
    ws = workspace_root(cfg)
    store = store_source_clone()
    checks += _edition_rows(mode, cfg, tooling,
                            {"workspace": ws, "checkout": root, "store_clone": store,
                             "which": lambda name: _resolve_bin(name)})
    if mode in ("update", "credentials"):
        # Both jobs run on an existing checkout (the credentials check runs on
        # its venv when there is no AWS CLI); Fresh install creates one first.
        add("checkout", root, root or "no NeptuneMemory checkout at the Installation path",
            "run Fresh install instead")
    if mode in ("credentials", "fresh") and "ensure_credentials" not in tooling:
        aws = _which("aws")
        add("aws_cli", aws, aws or "not found; the profile is checked with the checkout venv's "
            "boto3 instead", "install the AWS CLI (optional)", blocking=False)
    if mode == "update":
        if root and not _which("git"):
            add("git", False, "not found, so Update code reinstalls without pulling",
                _pkg_fix("git", host), blocking=False)
    elif mode in ("checkout", "fresh") and not root:
        refusal = _checkout_target_refusal(cfg, tooling)
        if refusal:
            add("install_path", False, refusal,
                "set an empty or new Installation path in Maintenance, or move those files away")
        # The same source choice _ensure_checkout makes: the edition's
        # create_checkout reports its own rows; it clones the App Store's
        # checkout too unless an edition workspace is there.
        if store and not _is_edition_workspace(ws, tooling):
            git = _which("git")
            add("git", git, git or "not found; it is needed to clone the App Store's checkout",
                _pkg_fix("git", host))
        elif "create_checkout" not in tooling:
            add("source", False, "no App Store clone on this host to create the checkout from",
                _NO_SOURCE_FIX)

    # credentials too: its check (or an edition's helper) runs on the
    # checkout's .venv python, which that job creates or rebuilds when it is
    # missing or broken.
    venv_modes = ("update", "checkout", "fresh") + (
        ("credentials",) if "ensure_credentials" in tooling else ())
    if mode in venv_modes:
        action, detail, _ = _venv_plan(root) if root else ("create", "", {})
        if action == "reuse":
            add("python", True, f".venv is ready (python {detail})")
        elif action == "repair":
            add("python", True, f".venv has no pip yet; it will be added in place (python {detail})")
        elif action == "refuse":
            venv_dir = os.path.join(root, ".venv")
            add("python", False, f".venv is unusable ({detail})", f"remove {venv_dir}, then run this job again")
        else:
            base = _venv_base()
            if base[0] == "uv":
                add("python", True, f"no Python {_range_text()} on PATH; the .venv will be built on "
                    f"{_base_label(base)}, a one-time download of about 70 MB")
            elif base[0]:
                add("python", True, f"the .venv will be built on {_base_label(base)}")
            else:
                scanned = list(_scan_pythons())
                found = "; ".join(f"{_python_label(py)}: {_python_verdict(py, p)}" for py, p in scanned)
                add("python", False, f"no Python {_range_text()} that can build a venv, and no uv to "
                    f"install one (found {found or 'no python3 at all'})", _python_fix(host, scanned))

    return {"ok": not any(c["blocking"] for c in checks), "checks": checks}


def _preflight_step(mode: str, cfg: dict, tooling: dict | None = None) -> bool:
    """Run :func:`preflight` as the job's first step and log every row."""
    if not _step(f"preflight ({mode}): check every prerequisite before changing anything"):
        return False
    report = preflight(mode, cfg, tooling)
    for c in report["checks"]:
        mark = "✓" if c["ok"] else ("✗" if c["blocking"] else "⚠")
        _say(f"{mark} {c['name']}: {c['detail']}")
        if c["fix"]:
            _say(f"    fix: {c['fix']}")
    missing = [c["name"] for c in report["checks"] if c["blocking"]]
    if missing:
        log(f"job {mode}: preflight missing {', '.join(missing)}")
        _say(f"✗ preflight: {len(missing)} prerequisite{'' if len(missing) == 1 else 's'} missing "
             f"({', '.join(missing)}). Nothing was changed: fix the ✗ rows above, then run this job again")
        return False
    _say("✓ preflight passed")
    return True


# ============================================================================
# Entry point
# ============================================================================

#: ``checkout`` is ``fresh`` minus the credential vend: create the checkout,
#: venv and launchers (none of which touch AWS), running bin/setup only when a
#: graph is already configured. It is what enable kicks automatically on a
#: host with no checkout, and needs none of the account fields.
MODES = ("credentials", "update", "fresh", "checkout")


def start(mode: str, cfg: dict | None = None) -> dict:
    """Start a maintenance job on a background thread.

    Refuses, before any thread starts, when the app tree's edition companion
    cannot load: an internal tree never falls back to the public pipeline.

    @param mode One of ``MODES``
    @returns ``{ok, error?}`` — refuses when a job is already running
    """
    global _job, _cancelled
    if mode not in MODES:
        return {"ok": False, "error": f"unknown mode {mode!r}"}
    cfg = cfg or load_config()
    try:
        tooling = _tooling()
    except EditionUnavailable as exc:
        log(f"job {mode}: refused, edition unavailable ({exc})")
        return {"ok": False, "error": f"the app's edition companion did not load, so no "
                                      f"Maintenance job can run: {exc}"}
    reason = validate(cfg, mode, tooling)
    if reason:
        return {"ok": False, "error": reason}

    with _lock:
        if _job and _job.status == "running":
            return {"ok": False, "error": f"a {_job.mode} job is already running"}
        _cancelled = False
        _job = Job(mode)
        _emit(f"starting {mode}")

    def worker() -> None:
        ok = False
        finished: Job | None = None
        try:
            if not _preflight_step(mode, cfg, tooling):
                ok = False
            elif mode == "credentials":
                ok = _ensure_credentials(cfg, tooling)
            elif mode == "update":
                ok = _update_code(cfg)
            elif mode == "checkout":
                ok = _fresh_install(cfg, tooling)
            else:
                # The credentials check (or an edition's helper) runs on the
                # checkout's venv, so the checkout comes first; bin/setup
                # (inside _update_code) is the first step that needs AWS.
                ok = (_ensure_checkout(cfg, tooling)
                      and _ensure_credentials(cfg, tooling, strict=False)
                      and _update_code(cfg))
        except Exception as exc:  # noqa: BLE001 — a job must not kill the gateway
            _say(f"✗ unhandled {type(exc).__name__}: {exc}")
            ok = False
        with _lock:
            if _job:
                _job.status = "cancelled" if _cancelled else ("done" if ok else "failed")
                _job.finished = time.time()
                _emit(f"{_job.status}")
                log(f"job {mode}: {_job.status}")
                finished = _job
        _persist(finished)

    threading.Thread(target=worker, name="nm-kirocrew-admin", daemon=True).start()
    return {"ok": True, "mode": mode}
