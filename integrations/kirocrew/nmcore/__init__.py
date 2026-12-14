# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""NeptuneMemory ⇄ KiroCrew shared core.

Pure stdlib. Imported by three separate processes that must agree exactly:

* the in-gateway backend (``backend/routes.py``, ``backend/hooks.py``),
* the script-hook entrypoint (``bin/nm-kirocrew-hook``), fired per turn,
* the MCP shim (``bin/nm-kirocrew-mcp-shim``), exec'd per agent session.

Because two of those three run as short-lived subprocesses spawned by
kiro-cli or by the gateway's hook runner, this module MUST NOT import
``kiro_crew`` or any third-party package: the hook runs inside the agent's
sandbox where KiroCrew's ``PYTHONPATH`` is stripped, and the shim is exec'd
by kiro-cli with a scrubbed environment.

Design invariant — **never fail a turn**. Every public function here returns
a safe default rather than raising. A broken graph, a missing CLI, an
unreadable binding file, or a malformed payload degrades to "no context /
no capture", never to a failed prompt.

@module nmcore
"""

from __future__ import annotations

import hashlib
import calendar
import json
import os
import uuid
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

# ============================================================================
# Constants
# ============================================================================

APP_NAME = "neptune-memory"

#: Contract version understood by ``neptune-memory-context``.
CONTEXT_CONTRACT_VERSION = 1
#: Contract version understood by ``neptune-memory-capture``.
CAPTURE_CONTRACT_VERSION = 1

#: Max constraints requested from the context CLI per prompt.
CONTEXT_MAX_CONSTRAINTS = 5

#: Spooled prompts older than this are pruned — a turn whose Stop never
#: fired (crash, force-stop) must not leak a file or pair with a later turn.
SPOOL_TTL_SECS = 3 * 60 * 60

#: Prompt/response text caps mirroring the capture CLI's own truncation, so
#: a runaway turn cannot put a multi-MB payload on a pipe.
MAX_PROMPT_CHARS = 32_000
MAX_RESPONSE_CHARS = 64_000

#: Bounded log so a hook firing every turn cannot fill the disk.
MAX_LOG_BYTES = 512_000

_BINDINGS_FILE = "bindings.json"
_CONFIG_FILE = "config.json"
_LOG_FILE = "nm-kirocrew.log"
_SPOOL_DIR = "spool"
_SESSION_FOLDER_FILE = "session-folder.json"
_CONTEXT_CACHE_DIR = "context-cache"

#: Minimum seconds between refresh attempts for one scope. The Stop hook claims
#: this window before spawning, so a scope is refreshed at most once per window
#: however many turns land in it.
DEFAULT_CONTEXT_REFRESH_S = 60
#: Age at which the PROMPT path stops serving from cache and fetches inline.
#: A re-fetch trigger, NOT a trust ceiling: an aged block is still served when
#: the fetch fails, because an hour-old constraint list beats none.
DEFAULT_CONTEXT_STALE_MAX_S = 3600
#: Multiple of ``context_stale_max_s`` after which an untouched cache entry is
#: DELETED rather than merely ignored. 2x rather than 1x: an entry just past the
#: ceiling is still the stale-fallback value, so pruning at the ceiling itself
#: would destroy exactly what the failure path needs, and raising the ceiling
#: would find its entries already gone.
_CONTEXT_PRUNE_GRACE_MULT = 2
#: Cap on a cached/injected context block. The CLI's output is already bounded
#: by ``max_constraints``, so this never bites in practice (~8 KB measured) —
#: it bounds the pathological case, which the cache would otherwise persist and
#: re-inject for a whole staleness window rather than for one turn.
MAX_CONTEXT_BLOCK_CHARS = 64_000

#: The aws_region default shipped before config_schema 2. It was a real
#: region doubling as "never configured", so a graph genuinely in us-west-2
#: could not be named. In a schema-1 file it still means "not set" until
#: migrate_legacy_region() works out what the user actually has.
_LEGACY_REGION_DEFAULT = "us-west-2"
#: Bumped when a stored value's meaning changes. 2: aws_region "" means
#: unset and any region is a choice. A file written before this key existed
#: is schema 1.
CONFIG_SCHEMA = 2

#: Shape of an AWS region name. The same pattern neptune_memory.graph
#: (AWS_REGION_RE) and bin/setup check, and the Settings route validates with.
REGION_RE = re.compile(r"^(?:[a-z]{2}|eusc-[a-z]{2})(-gov)?(-iso[a-z]?)?-[a-z]+-\d\Z")

DEFAULT_CONFIG: dict = {
    "graph_id": "",
    "aws_profile": "",
    # "" = never configured: the graph client then uses its own default,
    # us-east-1. Any value here is a choice and is honored as-is.
    "aws_region": "",
    "episode_storage": "both",
    # Maintenance-only fields — never reach the graph client, only the
    # Maintenance pipeline in nmcore.admin (and an edition's hooks there).
    "account_id": "",
    "iam_role": "Admin",
    # Federation provider, one of host_tooling()["providers"]: '' means
    # "never configured", NOT the edition's default. An edition applies its
    # default_provider at its own use sites, while graph_env stays silent on
    # '' so NeptuneMemory's own sandbox self-vend keeps its provider
    # auto-detect. Defaulting it here would pin the self-vend to the wrong
    # provider for users of the other one — the case the setting exists for.
    "aws_provider": "",
    "install_path": "",
    "capture_enabled": True,
    # Tool calls as graph ToolActions: OFF by default. KiroCrew's PostToolUse
    # payload carries no tool_name, tool_input or tool_call_id, so the records
    # are mostly a display title plus truncated output — not worth S3 writes
    # and a per-turn spool by default. Off means the tool hooks spool nothing
    # (no tool I/O on disk) and Stop attaches no tool events. Episodes are
    # unaffected. Turn on once the payload carries the real call.
    "capture_tool_actions": False,
    "inject_enabled": True,
    # Opt-out for every agent outside the NeptuneMemory* family: off by default,
    # so the MCP keeps reaching every agent (with the configured graph). On, a
    # non-NM agent gets no neptune-memory MCP entry, no context injection and
    # no capture — see agent_opted_out and wiring.scope_shim_spec.
    "nm_agents_only": False,
    # 1500 was sized for a blocking prompt-path fetch, where every extra ms was
    # charged to the turn. The fetch now happens on the Stop hook (write-behind
    # — see read_context), so a generous budget costs the user nothing, and an
    # overrun is what silently drops the context block. Measured cold-start for
    # the CLI is ~850ms, ~540ms once the graph endpoint cache is warm.
    "context_timeout_ms": 4000,
    "capture_timeout_ms": 10000,
    "context_refresh_s": DEFAULT_CONTEXT_REFRESH_S,
    "context_stale_max_s": DEFAULT_CONTEXT_STALE_MAX_S,
    # Consent for approval_mode=auto on the generated crons. Off until a human
    # says otherwise — an armed job runs with every tool pre-approved.
    # (This is the ONE bootstrap key the app itself reads. The project key,
    # report destination and enabled adapters live in the GRAPH — the
    # procedure pin, a scope decision, and the registry nodes — so offering
    # them here would create a second copy nothing reads.)
    "bootstrap_autonomy_consent": False,
    # Version of the stored config's meaning, not a setting. load_config
    # migrates an older file; save_config always writes the current one.
    "config_schema": CONFIG_SCHEMA,
}


# ============================================================================
# Paths
# ============================================================================


def data_dir() -> Path:
    """Resolve the app's data directory.

    The gateway passes it explicitly via ``NM_KIROCREW_DATA_DIR`` when it
    spawns hooks; standalone invocations fall back to the conventional
    location so the CLI-driven paths work without the gateway.

    @returns Path to the app data dir (not guaranteed to exist)
    """
    env = os.environ.get("NM_KIROCREW_DATA_DIR", "").strip()
    if env:
        return Path(env)
    root = os.environ.get("KIROCREW_HOME", "").strip() or os.path.expanduser("~/.kiro/crew")
    return Path(root) / "apps" / APP_NAME / "data"


def _ensure_dir(p: Path) -> None:
    try:
        p.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        pass


def log(msg: str) -> None:
    """Append a timestamped line to the app log, best-effort.

    Never raises. Truncates the file once it exceeds ``MAX_LOG_BYTES`` so an
    every-turn hook cannot grow it without bound.
    """
    try:
        d = data_dir()
        _ensure_dir(d)
        path = d / _LOG_FILE
        try:
            if path.stat().st_size > MAX_LOG_BYTES:
                path.unlink()
        except OSError:
            pass
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {msg}\n")
    except Exception:  # noqa: BLE001 — logging must never break a turn
        pass


# ============================================================================
# Atomic JSON read/write
# ============================================================================


def read_json(path: Path, default: dict) -> dict:
    """Read a JSON object, returning ``default`` on any failure.

    @param path File to read
    @param default Value returned when the file is absent/corrupt/non-object
    @returns The parsed object, or ``default``
    """
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else dict(default)
    except (OSError, json.JSONDecodeError, ValueError):
        return dict(default)


def read_json_checked(path: Path) -> tuple:
    """Read a JSON object, distinguishing "absent" from "unreadable".

    ``read_json`` cannot tell those apart, and for a ledger the difference
    decides whether a write is safe: an absent file means nothing was recorded
    yet, while a file that will not parse means a record exists and we cannot
    see it. Overwriting the second is how an inventory becomes a lie.

    @returns ``(doc, usable)`` — ``({}, True)`` when absent, ``({}, False)``
        when present but unparseable or not an object
    """
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}, True
    except (OSError, json.JSONDecodeError, ValueError):
        return {}, False
    return (data, True) if isinstance(data, dict) else ({}, False)


def now_iso() -> str:
    """UTC, second precision, ``Z``-suffixed. The one timestamp spelling here."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


#: A project key partitions one project's record forever, so it is a slug and
#: nothing else: no path separator, no case, no leading digit.
_PROJECT_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{1,48}$")


def validate_project_key(project_key: object) -> str:
    """@returns "" when *project_key* is a valid slug, else the reason why not."""
    if not isinstance(project_key, str) or not project_key:
        return "project_key is required"
    if not _PROJECT_KEY_RE.fullmatch(project_key):
        return (
            "project_key must be 2-49 chars of letters, digits, underscores "
            "and dashes, starting with a letter"
        )
    return ""


def line_error(field: str, text: object, max_chars: int) -> str:
    """Reject a value that cannot safely be one line of a record.

    Control characters are refused rather than escaped: every value passing
    through here is later interpolated into a generated prompt, a log line or a
    JSON field, and a newline smuggled into one of those splits a record in two.
    ``fullmatch`` semantics by construction — a scan for control bytes, not a
    pattern whose ``$`` would also match before a trailing newline.

    @returns "" when the value is usable, else the reason it is not
    """
    if not isinstance(text, str):
        return f"{field} must be a string"
    if len(text) > max_chars:
        return f"{field} exceeds {max_chars} characters"
    if any(ch <= "\x1f" or ch == "\x7f" for ch in text):
        return f"{field} must be a single line without control characters"
    # A backtick or ``${`` is refused, not escaped. These values are interpolated
    # into a generated cron prompt that later runs unattended holding graph write
    # and Slack write, and into shell-adjacent contexts on the way; a value that
    # can open a substitution is a value that can smuggle a command.
    if "`" in text or "${" in text or "$(" in text:
        return f"{field} must not contain a backtick, ${{ or $("
    return ""


def write_json(path: Path, payload: dict) -> bool:
    """Atomically write a JSON object (temp file + rename).

    The temp name comes from ``tempfile.mkstemp``, not the PID: the gateway
    backend is one long-lived process serving concurrent requests, so a
    PID-suffixed temp path is shared by every thread writing the same target
    and their write/fsync/rename sequences interleave.

    @returns True on success, False on any failure
    """
    try:
        _ensure_dir(path.parent)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return True
    except OSError:
        return False


# ============================================================================
# Config
# ============================================================================


def load_config() -> dict:
    """Load app config, filling every key from ``DEFAULT_CONFIG``.

    @returns A complete config dict — never missing a key
    """
    cfg = dict(DEFAULT_CONFIG)
    raw = read_json(data_dir() / _CONFIG_FILE, {})
    if not isinstance(raw, dict):
        raw = {}
    cfg.update(raw)
    cfg["config_schema"] = _stored_schema(raw)
    # Coerce the ints defensively: the config file is user-editable and a
    # string here would otherwise reach subprocess timeout= (or an arithmetic
    # comparison in the context cache) and raise.
    for key in ("context_timeout_ms", "capture_timeout_ms", "context_refresh_s",
                "context_stale_max_s"):
        try:
            cfg[key] = int(cfg[key])
        except (TypeError, ValueError):
            cfg[key] = DEFAULT_CONFIG[key]
    return cfg


def _stored_schema(raw: dict) -> int:
    """Schema of a stored config. No file (or an empty one) is a fresh
    install, so current; a file without the key predates it, so 1."""
    if not raw:
        return CONFIG_SCHEMA
    try:
        return int(raw.get("config_schema") or 1)
    except (TypeError, ValueError):
        return 1


def legacy_region_pending(cfg: dict) -> bool:
    """True when a schema-1 config holds a region nobody has confirmed.

    Before schema 2 the graph client never read aws_region at all (the app
    exported it only as AWS_REGION), so ANY stored region -- the shipped
    us-west-2 default or a value typed by hand -- had no effect, and turning
    it on unchecked could move a working us-east-1 graph's client away
   . Until migrate_legacy_region() confirms it, it behaves as unset.

    Only load_config marks a config as schema 1 (an old file); a dict built
    in memory without the key is current.
    """
    try:
        schema = int(cfg.get("config_schema", CONFIG_SCHEMA))
    except (TypeError, ValueError):
        schema = 1
    return schema < 2 and bool(str(cfg.get("aws_region") or "").strip())


#: Operational keys outside DEFAULT_CONFIG that save_config must carry
#: through: load_config preserves hand-edited keys and the supervisor
#: lifecycle reads them (_supervisor_env: s3_bucket; start_supervisor:
#: worker agent/options), so a settings-panel save that dropped them would
#: silently undo a deployment's worker shaping on the next write.
_PRESERVED_EXTRA_KEYS = ("s3_bucket", "supervisor_worker_agent",
                         "supervisor_worker_options")

#: The backfill's language model settings. Not in DEFAULT_CONFIG because the
#: app does not default them: ``neptune_memory.backfill.construer_select``
#: reads them from this same file (model, account and region in
#: ``load_config``, the per-task concurrency in ``concurrency_setting``, the
#: output budget in ``max_tokens_setting``), and an absent key there means
#: "not set up" or "use the default". PUT /settings validates and sets the
#: first four; ``construer_max_tokens`` is hand-edited only.
CONSTRUER_KEYS = ("construer_model_id", "construer_account", "construer_region",
                  "construal_concurrency", "construer_max_tokens")

#: Every key outside DEFAULT_CONFIG that a save may set or clear.
_SAVED_EXTRA_KEYS = _PRESERVED_EXTRA_KEYS + CONSTRUER_KEYS


def save_config(cfg: dict) -> bool:
    """Persist app config, merged over the file already on disk.

    The file on disk is the base, so a key that ``cfg`` does not carry is kept
    as it is, known or not. A settings save that rebuilt the file from
    DEFAULT_CONFIG alone deleted the backfill's language model keys on
    2026-11-29 and stopped every backfill on this computer.

    From ``cfg``, only DEFAULT_CONFIG keys and the extras in
    ``_SAVED_EXTRA_KEYS`` are taken: a caller can update the keys the app
    manages, never add an arbitrary one. An extra given as ``None`` or ``""``
    is removed, because absent is how its readers spell "unset" (an empty
    ``construal_concurrency`` would be a bad value the backfill refuses).
    A DEFAULT_CONFIG key is stored as given, an empty string included.

    A file that is present but will not parse (a half-finished hand edit) is
    left alone and the save returns False: merging over it would see no keys
    and drop every one of them. The read and the write run under the state
    lock, so two saves in this process cannot each merge over the same read
    and lose the other's file-only keys.

    @returns True when written, False when the file is unreadable or the
        write failed
    """
    path = data_dir() / _CONFIG_FILE
    with _STATE_LOCK:
        on_disk, usable = read_json_checked(path)
        if not usable:
            log(f"save_config: {path} is present but unreadable; not overwriting it")
            return False
        merged = dict(DEFAULT_CONFIG)
        merged.update(on_disk)
        for k in DEFAULT_CONFIG:
            if k in cfg:
                merged[k] = cfg[k]
        for k in _SAVED_EXTRA_KEYS:
            if k not in cfg:
                continue
            if cfg[k] is None or cfg[k] == "":
                merged.pop(k, None)
            else:
                merged[k] = cfg[k]
        # The schema: the caller's (load_config always sets it), else the
        # file's own. DEFAULT_CONFIG's must not stand in for a file that has
        # none, or a schema-1 file would be promoted unasked. Only an
        # undecided legacy region keeps a file at schema 1;
        # migrate_legacy_region() is what settles it.
        merged["config_schema"] = cfg.get("config_schema", _stored_schema(on_disk))
        if not legacy_region_pending(merged):
            merged["config_schema"] = CONFIG_SCHEMA
        return write_json(path, merged)


def config_for_display(cfg: dict) -> dict:
    """The config as the Settings page should show it: an undecided legacy
    region reads as empty, which is how it behaves (us-east-1)."""
    out = dict(cfg)
    if legacy_region_pending(out):
        out["aws_region"] = ""
    return out


# ============================================================================
# Legacy region migration (config_schema 1 -> 2)
# ============================================================================

#: How long an inconclusive probe waits before a later startup retries it.
#: The probe is a subprocess with a hard timeout, so this bounds how often a
#: host that cannot reach AWS pays that timeout at startup.
_REGION_PROBE_RETRY_S = 24 * 3600
#: After this many inconclusive startups the probe stops for good. The
#: config then stays undecided, which behaves as it always did (us-east-1).
_REGION_PROBE_MAX_ATTEMPTS = 7
_REGION_PROBE_STATE = "region-probe.json"
_REGION_PROBE_TIMEOUT_S = 12.0
#: Wall-clock budget for ALL probes of one startup together. The migration
#: runs on the region-settler thread (backend.hooks), and the supervisor is
#: armed only after it, so without the budget N disagreeing agent
#: configs on a host that cannot reach AWS would cost (N + 2) * 12 s.
#: Probes left out by the budget count as inconclusive (retried later).
_REGION_PROBE_BUDGET_S = 20.0
#: A probe is not started with less than this left: too short to answer.
_REGION_PROBE_MIN_S = 2.0

#: Asks AWS whether the graph exists in one region. Runs in the checkout's
#: venv (the AWS SDK lives there, not in the gateway). Prints exactly one of
#: found / absent / error:<what>.
_REGION_PROBE_SCRIPT = r"""
import sys
try:
    import boto3
    from botocore.config import Config
    from botocore.exceptions import ClientError
except Exception as e:
    print("error:" + type(e).__name__); sys.exit(0)
gid, region = sys.argv[1], sys.argv[2]
try:
    client = boto3.Session(region_name=region).client(
        "neptune-graph",
        config=Config(retries={"total_max_attempts": 1, "mode": "standard"},
                      connect_timeout=4, read_timeout=6))
    client.get_graph(graphIdentifier=gid)
    print("found")
except ClientError as e:
    code = e.response.get("Error", {}).get("Code", "")
    print("absent" if code == "ResourceNotFoundException" else "error:" + code)
except Exception as e:
    print("error:" + type(e).__name__)
"""


def _agent_config_regions(cfg: dict) -> set:
    """Regions the user's NeptuneMemory agent configs name for THIS graph.

    A user who got a non-us-east-1 graph working before schema 2 did it by
    putting the region into an agent config by hand (NEPTUNE_GRAPH_REGION,
    or AWS_DEFAULT_REGION in the neptune-memory MCP env). AWS_REGION is not
    read: older app versions wrote it from the legacy default itself.

    Only a config whose MCP env names the app's own graph id counts
    (bin/setup always writes NEPTUNE_GRAPH_ID there). A config for another
    graph on the same host says nothing about this one, and the migration
    adopts a single region without asking AWS.
    """
    graph_id = str(cfg.get("graph_id") or "").strip()
    if not graph_id:
        return set()
    dirs = [os.path.join(c, ".kiro", "agents") for c in checkout_candidates(cfg)]
    dirs.append(os.path.expanduser(os.path.join("~", ".kiro", "agents")))
    found: set = set()
    seen: set = set()
    for d in dirs:
        real = os.path.realpath(d)
        if real in seen or not os.path.isdir(real):
            continue
        seen.add(real)
        for path in sorted(Path(real).glob("NeptuneMemory*.json")):
            doc = read_json(path, {})
            try:
                env = doc["mcpServers"]["neptune-memory"].get("env") or {}
            except (KeyError, TypeError, AttributeError):
                continue
            if not isinstance(env, dict):
                continue
            if str(env.get("NEPTUNE_GRAPH_ID") or "").strip() != graph_id:
                continue
            for key in ("NEPTUNE_GRAPH_REGION", "AWS_DEFAULT_REGION"):
                val = str(env.get(key) or "").strip()
                if REGION_RE.match(val):
                    found.add(val)
                    break
    return found


def _probe_graph_region(cfg: dict, region: str, timeout_s: float = _REGION_PROBE_TIMEOUT_S):
    """Does the configured graph exist in ``region``?

    @param timeout_s Hard timeout for the probe subprocess
    @returns True (found), False (AWS says no such graph), or None when the
        question could not be asked or answered (no graph id, a private
        endpoint override, no checkout, no access, timeout).
    """
    graph_id = str(cfg.get("graph_id") or "").strip()
    if not graph_id or not REGION_RE.match(region):
        return None
    if os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL"):
        return None  # a private endpoint: GetGraph says nothing about it
    repo = checkout_root(cfg)
    venv_py = os.path.join(repo, ".venv", "bin", "python3") if repo else ""
    if not venv_py or not os.path.isfile(venv_py):
        return None
    env = dict(os.environ)
    env.update(graph_env(cfg))
    for name in ("AWS_REGION", "AWS_DEFAULT_REGION", "NEPTUNE_GRAPH_REGION"):
        env.pop(name, None)
    env.setdefault("AWS_EC2_METADATA_DISABLED", "true")
    try:
        proc = subprocess.run(  # noqa: S603 — argv list, no shell
            [venv_py, "-c", _REGION_PROBE_SCRIPT, graph_id, region],
            capture_output=True, text=True, env=env,
            timeout=timeout_s, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    lines = (proc.stdout or "").strip().splitlines()
    verdict = lines[-1] if lines else ""
    if verdict == "found":
        return True
    if verdict == "absent":
        return False
    log(f"region probe for {graph_id!r} in {region}: {verdict or 'no answer'!r}")
    return None


def _keep_construer_region(cfg: dict, decided: str) -> None:
    """Pin the backfill model's region before the migration moves aws_region.

    ``construer_select.construer_region`` reads this file raw: the model's
    own region, else aws_region when that is a US region, else us-west-2.
    So while the region was undecided the backfill model already ran in the
    stored region. Changing aws_region under a set-up model with no
    construer_region of its own could move it (to a confirmed us-east-1,
    say), where the account's model access may differ. So the stored
    region is copied into construer_region first, when it is one the model
    accepts (a US region), keeping the backfill exactly where it was. In
    place; the caller saves.

    Only the migration calls this. A region changed in Settings is the
    user's own change and is not pinned: with construer_region empty the
    model then follows the graph's region, as the Settings help says.
    """
    old = str(cfg.get("aws_region") or "").strip()
    if (old and old != decided and not cfg.get("construer_region")
            and cfg.get("construer_model_id") and cfg.get("construer_account")
            and _CONSTRUER_REGION_RE.match(old)):
        cfg["construer_region"] = old


#: The backfill model's region rule (``backend.routes._CONSTRUER_REGION_RE``,
#: ``construer_bedrock``): the us. inference profiles need a US region.
_CONSTRUER_REGION_RE = re.compile(r"^us-[a-z]+-\d\Z")


#: Start of the note ``migrate_legacy_region`` returns when IT wrote the region
#: (not when the config was decided meanwhile, the graph changed, or AWS gave no
#: answer). The startup settler restarts the supervisor only for such a write.
REGION_SET_NOTE = "legacy region: set to"


def migrate_legacy_region(now: float | None = None) -> str:
    """Settle a schema-1 config's unconfirmed region without asking the user.

    Order: (1) the one region the user's agent configs for this graph name;
    (2) ask AWS whether the graph exists in each region those configs name,
    then the stored region, then us-west-2, then us-east-1; a region the
    graph is found in is stored as written, us-east-1 included, and a graph
    found nowhere leaves "" (no choice);
    (3) otherwise leave it undecided, which behaves exactly as before
    (us-east-1), and retry on a later startup, at most daily and at most
    _REGION_PROBE_MAX_ATTEMPTS times. Without a graph id there is nothing
    to ask about, and no attempt is spent.

    Never raises. @returns a log note, or "" when there was nothing to do.
    """
    try:
        # Read-modify-writes of the config and the probe state run under the
        # state lock, as every other JSON-state write here does. The AWS
        # probes run OUTSIDE it (they can take _REGION_PROBE_BUDGET_S), so a
        # Settings save is never blocked by them; the write afterwards
        # re-reads the config and touches only aws_region, config_schema and,
        # when it pins the backfill model (_keep_construer_region),
        # construer_region, so a save made meanwhile is kept.
        with _STATE_LOCK:
            cfg = load_config()
            if not legacy_region_pending(cfg):
                return ""
        # The region decided below is evidence about THIS graph only.
        probed_graph = str(cfg.get("graph_id") or "").strip()
        if not probed_graph:
            # Nothing to ask about yet, and no attempt is spent: the daily
            # cap must not run out before a graph is set.
            return "legacy region: no graph configured, left undecided"
        regions = _agent_config_regions(cfg)
        decided, source = None, ""
        if len(regions) == 1:
            decided, source = next(iter(regions)), "agent config"
        else:
            state_path = data_dir() / _REGION_PROBE_STATE
            now = time.time() if now is None else now
            with _STATE_LOCK:
                state = read_json(state_path, {})
            if not isinstance(state, dict):
                state = {}
            try:
                last = state.get("last_inconclusive")
                last = float(last) if last is not None else None
                attempts = int(state.get("attempts") or 0)
            except (TypeError, ValueError):
                last, attempts = None, 0
            if attempts >= _REGION_PROBE_MAX_ATTEMPTS:
                return ""  # gave up: stays unset (us-east-1), as before
            if last is not None and now - last < _REGION_PROBE_RETRY_S:
                return "legacy region: probe retried later"
            inconclusive = False
            # The agent-config regions first, then the region the file holds
            # (any schema-1 value, not only the us-west-2 default),
            # then us-west-2, then us-east-1, unless one of those already
            # named it: finding the graph in us-east-1 settles it as us-east-1,
            # which is what most legacy installs have. GetGraph in a region
            # the role is not scoped to answers AccessDenied, not
            # ResourceNotFound, so "absent" alone rarely comes back. Each
            # region is asked once, and all probes share one wall-clock budget
            # (_REGION_PROBE_BUDGET_S).
            stored = str(cfg.get("aws_region") or "").strip()
            candidates = [r for r in dict.fromkeys(
                sorted(regions) + [stored, _LEGACY_REGION_DEFAULT, "us-east-1"])
                if REGION_RE.match(r)]
            deadline = time.monotonic() + _REGION_PROBE_BUDGET_S
            for region in candidates:
                left = deadline - time.monotonic()
                if left < _REGION_PROBE_MIN_S:
                    inconclusive = True  # out of time: ask again on a later startup
                    break
                hit = _probe_graph_region(
                    cfg, region, timeout_s=min(_REGION_PROBE_TIMEOUT_S, left))
                if hit is True:
                    decided, source = region, "GetGraph"
                    break
                if hit is None:
                    inconclusive = True
            if decided is None:
                if inconclusive:
                    with _STATE_LOCK:
                        state = read_json(state_path, {})
                        try:
                            prior = int(state.get("attempts") or 0) if isinstance(state, dict) else 0
                        except (TypeError, ValueError):
                            prior = 0
                        attempts = prior + 1
                        write_json(state_path, {"last_inconclusive": now, "attempts": attempts})
                    return f"legacy region: undecided (could not ask AWS, try {attempts})"
                # Found nowhere: no region is a choice here. "" means none was
                # made, so the clients use us-east-1 and bin/setup keeps the
                # region it was given, which is what the file meant before.
                decided, source = "", "GetGraph (graph in none of " + ", ".join(candidates) + ")"
        # A confirmed us-east-1 is stored as written, not as "": "" is "no
        # choice made" (a fresh install, or a probe that found nothing), and
        # _update_code passes --region only for a choice.
        with _STATE_LOCK:
            cfg = load_config()  # fresh: keep anything saved while we probed
            if not legacy_region_pending(cfg):
                return "legacy region: decided meanwhile, left as saved"
            if str(cfg.get("graph_id") or "").strip() != probed_graph:
                # A Settings save switched graphs while we probed. The region
                # was found for the old one; leave the new one pending so the
                # next startup asks about it.
                return "legacy region: graph changed meanwhile, left undecided"
            _keep_construer_region(cfg, decided)
            cfg["aws_region"] = decided
            cfg["config_schema"] = CONFIG_SCHEMA
            save_config(cfg)
        note = f"{REGION_SET_NOTE} {decided or 'none (us-east-1)'} from {source}"
        log(note)
        return note
    except Exception as exc:  # noqa: BLE001 — a migration must never break startup
        return f"legacy region: migration failed ({type(exc).__name__}: {exc})"


#: The agent credential sandbox's AWS file variables the scope shim's MCP
#: ``env`` block forwards as ``${VAR}`` (``wiring.SANDBOX_PASSTHROUGH_ENV`` is
#: this tuple). The sandbox broker's own variables are the edition's data
#: (``EditionContext.credential_session["child_env"]``, T181), added by
#: :func:`passthrough_env`; the public edition has none.
SANDBOX_PASSTHROUGH_ENV = (
    "AWS_SHARED_CREDENTIALS_FILE",
    "AWS_CONFIG_FILE",
)

#: Set once passthrough_env has logged an edition that cannot load.
_passthrough_error_logged = False


def passthrough_env() -> tuple:
    """Every variable the scope shim forwards as ``${VAR}``.

    :data:`SANDBOX_PASSTHROUGH_ENV` plus the app tree's edition's
    ``credential_session.child_env`` (T181), in that order, without
    duplicates. Read at install time and by the shim at startup, so the app
    names no edition's broker variable itself. Never raises (never fail an
    install or a turn): an edition that cannot load adds nothing, and the
    server's own startup check then refuses to serve. The error is logged once.
    """
    global _passthrough_error_logged
    keys = list(SANDBOX_PASSTHROUGH_ENV)
    try:
        from .edition import tree_context  # noqa: PLC0415

        session = getattr(tree_context(), "credential_session", None) or {}
        for key in session.get("child_env") or ():
            if isinstance(key, str) and key not in keys:
                keys.append(key)
    except Exception as exc:  # noqa: BLE001 — never fail a turn
        if not _passthrough_error_logged:
            _passthrough_error_logged = True
            log(f"credential pass-through: edition unavailable ({type(exc).__name__}: {exc})")
    return tuple(keys)


def scrub_inherited_region(env: dict, ours: dict) -> None:
    """Drop region variables a child would inherit from the gateway, in place.

    ``AWS_DEFAULT_REGION`` is always dropped: graph_env never emits it.
    ``NEPTUNE_GRAPH_REGION`` is dropped unless ``ours`` set it: with the
    app's region unset (us-east-1), an inherited one would outrank that in
    graph.py, the case envbuild already guards for the control
    center.

    @param env The child environment, after ``ours`` was merged into it
    @param ours The variables this app set (graph_env's result)
    """
    env.pop("AWS_DEFAULT_REGION", None)
    if not (ours or {}).get("NEPTUNE_GRAPH_REGION"):
        env.pop("NEPTUNE_GRAPH_REGION", None)


def drop_unexpanded_sandbox_env(environ) -> list[str]:
    """Remove sandbox pass-through vars that carry no real value, in place.

    The scope shim's ``env`` block sets each of :func:`passthrough_env`
    to ``${VAR}``. Outside a sandbox the host has nothing to expand, so the
    server would receive ``""`` or the literal ``${VAR}`` — and botocore given
    ``AWS_SHARED_CREDENTIALS_FILE=""`` stops looking at ``~/.aws/credentials``.
    Dropping them restores the unset state the rest of this module assumes.

    @param environ A mutable mapping, normally ``os.environ``
    @returns The keys removed, for the shim's log line
    """
    dropped = []
    for key in passthrough_env():
        val = environ.get(key)
        if val is not None and (not val.strip() or "${" in val):
            del environ[key]
            dropped.append(key)
    return dropped


#: Set once _in_credential_sandbox has logged an edition that cannot load: it
#: runs on every graph_env call, so the error is logged once per process.
_session_check_error_logged = False


def _in_credential_sandbox() -> bool:
    """True when credentials are vended into a per-session sandbox file.

    The same probe as ``neptune_memory.graph``'s (T148): the sandbox points
    ``AWS_SHARED_CREDENTIALS_FILE`` at a per-session file and masks
    ``~/.aws`` entirely. Which file that is belongs to the app tree's edition
    (``EditionContext.credential_session``), asked through
    :func:`nmcore.edition.credential_session_in_use`; the public edition has
    none. Never raises (never fail a turn): an edition that cannot load is
    False, as in graph.py, where the server's startup check then refuses to
    serve. The error is logged once.
    """
    global _session_check_error_logged
    try:
        from .edition import credential_session_in_use

        return credential_session_in_use(os.environ)
    except Exception as exc:  # noqa: BLE001 — never fail a turn
        if not _session_check_error_logged:
            _session_check_error_logged = True
            log(f"credential session check: edition unavailable ({type(exc).__name__}: {exc})")
        return False


def configured_region(cfg: dict) -> str:
    """The graph region the user configured, or "" for none.

    Blank means unset. A value that is not a region name also counts as
    unset: the config file is hand-editable, and this value reaches a
    subprocess argv (bin/setup --region) and every AWS client.
    """
    region = str(cfg.get("aws_region") or "").strip()
    if not REGION_RE.match(region):
        return ""
    if legacy_region_pending(cfg):
        # Not yet decided (migrate_legacy_region): behave exactly as before
        # schema 2, where this value never reached the graph client.
        return ""
    return region


def region_mismatch(cfg: dict) -> dict:
    """Say when the agent configs for this graph name another region than the app uses.

    The app's sessions use ``configured_region`` (us-east-1 when none is
    chosen), whatever the checkout's agent configs say; CLI sessions use what
    those configs name. So a checkout set up with ``bin/setup --region
    eu-west-1`` and an empty region here reach two regions, and one of them
    has no such graph. The Settings page shows the
    message under the region field.

    Pure diagnosis, safe for a UI poll: it reads the agent config files and
    never raises. @returns ``{}`` when they agree (or name no region), else
    ``{app_region, chosen, agent_regions, message}``.
    """
    try:
        chosen = configured_region(cfg)
        app = chosen or "us-east-1"
        others = sorted(_agent_config_regions(cfg) - {app})
        if not others:
            return {}
        named = ", ".join(others)
        if chosen:
            message = (f"The NeptuneMemory agent configs for this graph name {named}, but the app "
                       f"uses {app}, so app sessions and CLI sessions reach different regions. "
                       f"Run Update code in Maintenance to write {app} into the checkout's agent "
                       "configs, or change the region here.")
        else:
            message = (f"The NeptuneMemory agent configs for this graph name {named}, but no region "
                       f"is chosen here, so app sessions use us-east-1 while CLI sessions use "
                       f"{named}. Enter the graph's region here and save.")
        return {"app_region": app, "chosen": bool(chosen), "agent_regions": others,
                "message": message}
    except Exception as exc:  # noqa: BLE001 — a status poll must not fail on a hint
        log(f"region mismatch check failed ({type(exc).__name__}: {exc})")
        return {}


def graph_env(cfg: dict | None = None) -> dict:
    """Build the environment NeptuneMemory's CLIs and MCP server expect.

    Only non-empty values are emitted so an unset profile does not shadow an
    ambient one. ``AWS_SECRET*``/``AWS_SESSION*`` are deliberately absent —
    KiroCrew scrubs those from agent sessions in every sandbox mode, so
    credential resolution must go through the profile.

    @returns dict of env additions (does not include ``os.environ``)
    """
    cfg = cfg or load_config()
    env: dict[str, str] = {}
    if cfg.get("graph_id"):
        env["NEPTUNE_GRAPH_ID"] = str(cfg["graph_id"])
    if cfg.get("aws_profile") and not _in_credential_sandbox():
        # Only outside a credential sandbox. Inside one, ~/.aws is unreadable, so
        # naming a profile cannot help and actively hurts: botocore raises
        # ProfileNotFound before it ever consults the sandbox credentials file,
        # turning a recoverable "Unable to locate credentials" (with the
        # edition's credential hint) into a hard failure with no stated remedy.
        #
        # Measured: the gateway's own subprocesses resolve the configured
        # profile fine (that is where it is needed), while an agent's MCP server
        # runs inside kiro-cli's sandbox and cannot read ~/.aws at all.
        env["AWS_PROFILE"] = str(cfg["aws_profile"])
    # Named in the edition's credential-sandbox hint, so an agent can vend
    # credentials itself instead of being told to list profiles and then ask
    # the user. The hint falls back to that generic wording when either is
    # absent, which is a dead end in exactly the case the hint exists for: the
    # profile list is empty inside a sandbox.
    if cfg.get("account_id"):
        env["NEPTUNE_MEMORY_AWS_ACCOUNT_ID"] = str(cfg["account_id"])
    if cfg.get("iam_role"):
        env["NEPTUNE_MEMORY_AWS_ROLE"] = str(cfg["iam_role"])
    if cfg.get("aws_provider"):
        # Serves the edition's own credential self-vend inside the
        # credential sandbox, where auto-detect fails for users of a
        # non-default provider ("Account not found" — see the README). Emitted only when the
        # user actually chose a provider, so an unset value leaves the CLI's
        # auto-detect untouched. Inert outside the sandbox.
        env["NEPTUNE_MEMORY_AWS_PROVIDER"] = str(cfg["aws_provider"])
    region = configured_region(cfg)
    if region:
        # ONLY ``AWS_REGION`` — never also ``AWS_DEFAULT_REGION``.
        #
        # Root cause, established by bisection on 2026-08-23: the graph's
        # control-plane endpoint is regional
        # (``g-<id>.us-east-1.neptune-graph.amazonaws.com``), and
        # NeptuneMemory's client resolves that region itself. Exporting
        # ``AWS_DEFAULT_REGION`` pins botocore's region ahead of that
        # resolution, so ``GetGraph`` is issued against the wrong region and
        # fails with a misleading ``ResourceNotFoundException`` ("No graph
        # found for customer <acct> with graph id <id>") — the account is
        # right, so the error reads like a permissions or graph-id problem.
        #
        # Measured: identical argv, AWS_REGION alone → 35 scopes; both vars
        # set → 0 scopes. Any host that "helpfully" exports both loses graph
        # access. Filed against NeptuneMemory's graph.py; this stays as the
        # host-side guard regardless of that fix.
        env["AWS_REGION"] = region
        # The graph client's own region variable (graph.py reads it ahead of
        # AWS_DEFAULT_REGION and never reads AWS_REGION). Same value as
        # AWS_REGION, from the same rule, so the two can never disagree.
        env["NEPTUNE_GRAPH_REGION"] = region
    env["NEPTUNE_MEMORY_EPISODE_STORAGE"] = str(cfg.get("episode_storage") or "both")
    return env


# ============================================================================
# Bindings — scope resolution
# ============================================================================

#: Binding table. Two levels only, and no fallback below them: an unbound
#: session has NO scope, rather than inheriting an instance-wide default.
#: That is deliberate — a default scope silently files every conversation
#: somewhere, and "somewhere" is usually wrong.
#: Sentinel binding value meaning "explicitly no scope here".
#:
#: Needed because deleting a binding is not the same as switching memory off: a
#: chat with no binding inherits its folder's scope, so opting one chat out has
#: to be recorded as a decision rather than as an absence.
NO_SCOPE = "none"

DEFAULT_BINDINGS: dict = {
    "version": 5,
    "folders": {},
    "sessions": {},
    # Privacy is ORTHOGONAL to the scope binding: a private chat keeps its
    # scope — context is injected, graph tools work — and only capture stops.
    # Values are booleans; a per-chat False is an explicit "record here"
    # against a private folder, mirroring how NO_SCOPE opts out of a scope.
    "private": {"folders": {}, "sessions": {}},
}

#: Keys written by v1/v2 of this app, when instance-default and workspace
#: bindings existed. Dropped on load rather than migrated: there is no
#: meaningful translation from "everything defaults here" to a two-level model,
#: and silently converting one into a folder binding would scope conversations
#: the user never bound.
_LEGACY_BINDING_KEYS = ("default_scope", "workspaces")


def load_bindings() -> dict:
    """Load the binding table, dropping keys from retired levels and models.

    ``folders`` is keyed by KiroCrew folder id. An earlier version keyed it by
    working directory, which could not distinguish two folders — every chat in an
    instance may share one directory. Those path-shaped keys are dropped rather
    than migrated: there is no correct folder to migrate them to, and leaving
    them would show an inert binding the UI cannot explain.
    """
    # Built fresh, never from dict(DEFAULT_BINDINGS): a shallow copy aliases
    # the default's nested dicts, and the first in-place mutation of an
    # un-rebound level (a fresh install with no sessions on disk) would
    # pollute DEFAULT_BINDINGS for the process lifetime — a phantom binding,
    # including an explicit "none" capture exclusion, resurrecting silently.
    b: dict = {"version": DEFAULT_BINDINGS["version"], "folders": {}, "sessions": {}}
    raw = read_json(data_dir() / _BINDINGS_FILE, {})
    for key in ("folders", "sessions"):
        val = raw.get(key)
        if isinstance(val, dict):
            b[key] = {k: v for k, v in val.items() if isinstance(v, str) and v}
    b["folders"] = {
        k: v for k, v in b["folders"].items() if not (k.startswith("/") or k.startswith("~"))
    }
    # Only booleans survive in the private map: a truthy string there would
    # make "false" exclude, which is the wrong direction to fail in.
    priv = raw.get("private")
    clean: dict = {"folders": {}, "sessions": {}}
    if isinstance(priv, dict):
        for key in ("folders", "sessions"):
            val = priv.get(key)
            if isinstance(val, dict):
                clean[key] = {k: v for k, v in val.items() if isinstance(v, bool)}
    b["private"] = clean
    return b


def legacy_levels_present() -> dict:
    """Report retired bindings still on disk, so the UI can say they are inert.

    Returning them is not the same as honouring them: ``load_bindings`` drops
    them. This exists only so a user who set an instance default under an
    earlier version is told it no longer applies, instead of wondering why.

    @returns ``{default_scope: str, workspaces: dict}`` — empty when none
    """
    raw = read_json(data_dir() / _BINDINGS_FILE, {})
    out: dict = {}
    ds = raw.get("default_scope")
    if isinstance(ds, str) and ds:
        out["default_scope"] = ds
    ws = raw.get("workspaces")
    if isinstance(ws, dict) and ws:
        out["workspaces"] = {k: v for k, v in ws.items() if isinstance(v, str) and v}
    return out


def save_bindings(b: dict) -> bool:
    """Persist the binding table: the two scope levels plus the private map."""
    priv = b.get("private") or {}
    clean = {
        "version": DEFAULT_BINDINGS["version"],
        "folders": {k: v for k, v in (b.get("folders") or {}).items() if isinstance(v, str) and v},
        "sessions": {k: v for k, v in (b.get("sessions") or {}).items() if isinstance(v, str) and v},
        "private": {
            key: {k: v for k, v in (priv.get(key) or {}).items() if isinstance(v, bool)}
            for key in ("folders", "sessions")
        },
    }
    return write_json(data_dir() / _BINDINGS_FILE, clean)


# ---------------------------------------------------------------------------
# KiroCrew's own session map — the source of a session's directory
# ---------------------------------------------------------------------------


def kirocrew_config_dir() -> Path:
    """Resolve KiroCrew's config directory.

    Order matters, and the first branch is the one that makes this correct
    under multiple instances:

    1. **Derived from our own data dir.** The gateway hands the app
       ``<config>/apps/<name>/data`` and passes it to every subprocess as
       ``NM_KIROCREW_DATA_DIR``, so walking up three parents yields the config
       dir of *the instance that actually loaded us* — no env-var guessing.
    2. ``KIROCREW_HOME`` — KiroCrew's real override (``config/paths.py``).
    3. ``~/.kiro/crew``.

    Getting this wrong is not cosmetic. An earlier version keyed on a
    ``KIROCREW_CONFIG_DIR`` variable that KiroCrew does not define, so a second
    instance started with ``KIROCREW_HOME`` silently fell through to the
    default and wrote its hooks and MCP registration into the **production**
    instance's config — pointing production's hooks at the dev instance's
    bindings. Verified on 2026-08-24.
    """
    d = os.environ.get("NM_KIROCREW_DATA_DIR", "").strip()
    if d:
        p = Path(d)
        # .../<config>/apps/<name>/data — only trust the shape we wrote.
        if p.name == "data" and len(p.parents) >= 3 and p.parents[1].name == "apps":
            return p.parents[2]
    env = os.environ.get("KIROCREW_HOME", "").strip()
    return Path(env).expanduser() if env else Path(os.path.expanduser("~/.kiro/crew"))


def session_map() -> dict:
    """Read KiroCrew's ``session_map.json``.

    Maps ``session_key`` → ``{sid, provider, cwd, …}``. This is the only place
    a session's working directory is recorded, and it is on disk — which is
    what makes folder-scoped binding resolvable from a hook subprocess that
    cannot import ``kiro_crew``.

    Read-only. This file belongs to KiroCrew; the app never writes it.
    """
    data = read_json(kirocrew_config_dir() / "session_map.json", {})
    return {k: v for k, v in data.items() if isinstance(v, dict)}


#: Every agent whose name starts with this belongs to the NeptuneMemory family
#: (the base agent and its role configs). ``nm_agents_only`` never applies to
#: them.
NM_AGENT_PREFIX = "NeptuneMemory"

#: kiro-cli session ids are UUIDs; anything else is never used as a filename.
_SID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")


def is_nm_agent(name: object) -> bool:
    """Is *name* a NeptuneMemory* agent?"""
    return isinstance(name, str) and name.startswith(NM_AGENT_PREFIX)


def _kiro_sessions_dir() -> Path:
    """kiro-cli's per-session state directory (``~/.kiro/sessions/cli``)."""
    return Path(os.environ.get("HOME") or Path.home()) / ".kiro" / "sessions" / "cli"


def session_agent(session_key: str, hint: str = "") -> str:
    """The agent a KiroCrew session runs, or ``""`` when it cannot be told.

    A dashboard chat's hook payload carries no agent name (``agent_role`` is
    set only by sub-agent fires), so the answer is read from disk: KiroCrew's
    ``session_map.json`` maps the session key to the kiro-cli session id, and
    kiro-cli records ``session_state.agent_name`` in ``<sid>.json``. The
    ``discarded_sid`` fallback covers a chat whose live session was just
    recycled; it names the agent the chat last ran.

    Read-only — both files belong to their owners.
    """
    if hint:
        return hint
    if not session_key:
        return ""
    m = session_map()
    entry = m.get(_match_key(session_key, m)) or {}
    for sid in (entry.get("sid"), entry.get("discarded_sid")):
        if not isinstance(sid, str) or not _SID_RE.match(sid):
            continue
        doc = read_json(_kiro_sessions_dir() / f"{sid}.json", {})
        state = doc.get("session_state")
        name = state.get("agent_name") if isinstance(state, dict) else None
        if isinstance(name, str) and name:
            return name
    return ""


def agent_opted_out(session_key: str, hint: str = "", cfg: dict | None = None) -> bool:
    """Should NeptuneMemory stay out of this session entirely?

    True only when ``nm_agents_only`` is on and the session's agent is not a
    NeptuneMemory* agent. An agent that cannot be identified counts as
    "not NeptuneMemory": the user asked for the other agents to be left
    alone, so an unknown one is not silently recorded.
    """
    cfg = cfg or load_config()
    if not cfg.get("nm_agents_only"):
        return False
    return not is_nm_agent(session_agent(session_key, hint))


def _match_key(key: str, candidates) -> str:
    """Find *key* among *candidates*, tolerating a surface prefix difference.

    The dashboard identifies a chat as ``chat-2-1787557359`` while KiroCrew's
    own ``session_map.json`` keys the same chat as
    ``dashboard:chat-2-1787557359``. An exact-match lookup therefore fails
    depending on who is asking, which silently broke folder resolution: the
    binding was written, and every read returned "no directory".

    Compares the whole string first, then the segment after the last ``:``.

    @returns the matching candidate key, or ``""``
    """
    if not key:
        return ""
    keys = list(candidates)
    if key in keys:
        return key
    tail = key.rsplit(":", 1)[-1]
    for c in keys:
        if c.rsplit(":", 1)[-1] == tail:
            return c
    return ""


#: Serializes every read-modify-write of the shared JSON state files
#: (bindings, session-folder map). The gateway backend is one long-lived
#: process serving concurrent requests: without this, two turns each read the
#: same snapshot, mutate, and write — and the last writer silently drops the
#: other's change (a just-made scope binding, most visibly). Atomic rename in
#: :func:`write_json` prevents corruption, not lost updates. In-process only:
#: the subprocess entrypoints touching these files run one operation and exit.
def process_wide(key: str, factory):
    """One object per gateway PROCESS, surviving an app reload.

    An in-process reload evicts ``nmcore`` and imports it again, so a plain
    module-level lock exists once per generation, and old-generation code
    still in flight (a request thread, the admin job) stops serializing
    against the new one. Objects kept here live in a ``sys.modules`` entry
    neither KiroCrew nor ``backend._nm`` evicts.
    """
    holder = sys.modules.get("_nm_kirocrew_process_state")
    if holder is None:
        import types  # noqa: PLC0415
        holder = sys.modules.setdefault("_nm_kirocrew_process_state",
                                        types.ModuleType("_nm_kirocrew_process_state"))
    state = holder.__dict__
    if key not in state:
        state.setdefault(key, factory())  # setdefault: a racing creator wins once
    return state[key]


_STATE_LOCK = process_wide("state_lock", threading.RLock)


def nmcore_source_hash() -> str:
    """Digest of this package's ``.py`` sources as they are ON DISK now."""
    root = Path(__file__).resolve().parent
    h = hashlib.sha256()
    try:
        for f in sorted(root.rglob("*.py")):
            if "__pycache__" in f.parts:
                continue
            h.update(str(f.relative_to(root)).encode())
            h.update(b"\0")
            h.update(f.read_bytes())
    except OSError:
        return ""
    return h.hexdigest()[:16]


#: The sources this process LOADED. A Maintenance Update (git pull +
#: bin/setup) or a hand copy changes nmcore/ on disk without an app reload
#: (KiroCrew's hook signature does not cover it), so the gateway keeps
#: running the old code while per-turn hook subprocesses run the new one.
#: doctor() compares the two so that skew is visible instead of silent.
LOADED_SOURCE_HASH = nmcore_source_hash()


def state_lock() -> threading.RLock:
    """The shared state lock, for the few read-modify-writes living outside
    this module (``backend.routes.put_bindings``). Public accessor so callers
    never reach for the underscored module global."""
    return _STATE_LOCK


def remember_session_context(session_key: str, folder_id: str, folder_name: str = "") -> bool:
    """Record which KiroCrew folder a chat is filed in.

    The app keeps its own record because nothing else can answer the question at
    the moment it is asked:

    - KiroCrew's ``session_map.json`` gets an entry when the agent session is
      created — during a chat's first turn — so a new chat is absent from it.
    - A hook payload's ``cwd`` is ``os.getcwd()`` of the **gateway**, identical
      for every session, so it identifies nothing.

    The dashboard knows a slot's ``folder_id`` immediately, so that is the
    source. The name is stored only so the UI can say where a scope came from
    without a second lookup; it is never used for matching.

    Bounded: chats are ephemeral and this is written from the turn path.
    """
    if not session_key or not folder_id:
        return False
    path = data_dir() / _SESSION_FOLDER_FILE
    with _STATE_LOCK:
        m = read_json(path, {})
        entry = {"folder_id": folder_id, "folder_name": folder_name}
        if m.get(session_key) == entry:
            return True
        # Re-insert at the end: assigning to an existing key keeps its old dict
        # position, so eviction below would drop by original insertion order and
        # could evict a chat that was re-recorded seconds ago while a dead one
        # survived. Recency is only refreshed on a CHANGE — an unchanged touch
        # returns above without a write, so a chip poll costs no I/O.
        m.pop(session_key, None)
        m[session_key] = entry
        if len(m) > 512:
            m = dict(list(m.items())[-256:])
        return write_json(path, m)


def session_folder(session_key: str, preloaded: dict | None = None) -> dict:
    """The folder a chat is filed in, as ``{folder_id, folder_name}``.

    Empty ids mean "not in any folder", which is a real state: a chat at the top
    level of the sidebar belongs to no folder and so cannot inherit one.

    ``preloaded`` lets a caller iterating many keys read the map from disk once
    and reuse it, instead of one full-file parse per key.

    A chat missing from the map (one the dashboard never showed, such as a
    Bot's own chat) falls back to KiroCrew's transcript metadata
    (:func:`transcript_folder`), and a folder found there is recorded so later
    turns hit the map (only once its name resolves, so a transient
    ``folders.json`` failure is not cached). The map wins when both have an answer: the dashboard
    records a chat's folder the moment it changes.
    """
    if not session_key:
        return {"folder_id": "", "folder_name": ""}
    m = preloaded if preloaded is not None else read_json(
        data_dir() / _SESSION_FOLDER_FILE, {})
    hit = _match_key(session_key, m.keys())
    rec = m.get(hit) if hit else None
    if isinstance(rec, dict) and isinstance(rec.get("folder_id"), str):
        return {
            "folder_id": rec["folder_id"],
            "folder_name": str(rec.get("folder_name") or ""),
        }
    # A sweep over many keys (``preloaded``) stays a pure map lookup: it runs
    # under the state lock and must not read one transcript per key.
    if preloaded is None:
        fid = transcript_folder(session_key)
        if fid:
            name = kirocrew_folder_name(fid)
            # Recorded only with its name: a map entry is never re-read, so an
            # empty name (folders.json unreadable, or its row not written yet)
            # would stay in the map for a chat nothing else refreshes. Without
            # one, the next turn reads the transcript and folders.json again.
            if name:
                remember_session_context(session_key, fid, name)
            return {"folder_id": fid, "folder_name": name}
    return {"folder_id": "", "folder_name": ""}


#: Longest transcript metadata line read. The line is one JSON object of
#: session settings; anything larger is not a line KiroCrew wrote.
_TRANSCRIPT_META_MAX_BYTES = 256 * 1024

#: KiroCrew's transcript filename rule (``history_files._safe_key``).
_TRANSCRIPT_STEM_RE = re.compile(r"[^\w\-.]")


def transcript_folder(session_key: str) -> str | None:
    """The folder KiroCrew's own transcript records for a chat.

    The fallback for a chat the dashboard never showed us (a Bot's own chat,
    an agent-spawned peer): KiroCrew writes a chat's folder into the first
    line of its transcript, ``<config>/sessions/<stem>.jsonl``, a
    ``{"_type": "metadata", ..., "folder_id": ...}`` record. The hook payload
    carries no folder, so
    this file is the only place a hook subprocess can read it from.

    The format is KiroCrew's, not a published contract, so every failure
    reads as "unknown" rather than raising.

    Read-only. This file belongs to KiroCrew; the app never writes it.

    @returns The folder id; ``""`` when the chat is in no folder; ``None``
        when there is no readable metadata line to tell
    """
    if not session_key:
        return None
    path = kirocrew_config_dir() / "sessions" / (
        _TRANSCRIPT_STEM_RE.sub("_", session_key) + ".jsonl")
    try:
        with open(path, "rb") as fh:
            first = fh.readline(_TRANSCRIPT_META_MAX_BYTES)
        data = json.loads(first.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("_type") != "metadata":
        return None
    fid = data.get("folder_id", "")
    return fid if isinstance(fid, str) else None


def kirocrew_folder_name(folder_id: str) -> str:
    """A KiroCrew folder's display name, or ``""`` when it cannot be read.

    ``folders.json`` is a top-level list of folder rows, so ``read_json``
    (objects only) cannot read it. Used for display only, never matched on.
    """
    if not folder_id:
        return ""
    try:
        with open(kirocrew_config_dir() / "folders.json", encoding="utf-8") as fh:
            rows = json.load(fh)
    except (OSError, ValueError):
        return ""
    if not isinstance(rows, list):
        return ""
    for row in rows:
        if isinstance(row, dict) and row.get("id") == folder_id:
            name = row.get("name")
            return name if isinstance(name, str) else ""
    return ""


def folder_unknown(session_key: str) -> bool:
    """Is this chat's folder unknown while some folder has a binding?

    True only when neither the dashboard's record nor KiroCrew's transcript
    can say which folder the chat is in, and at least one folder binding
    exists, so the answer could change the chat's scope. A chat at the top
    level of the sidebar has a known folder (none) and is not counted.
    """
    if not session_key or not load_bindings()["folders"]:
        return False
    m = read_json(data_dir() / _SESSION_FOLDER_FILE, {})
    if _match_key(session_key, m.keys()):
        return False
    return transcript_folder(session_key) is None


def resolve_scope(session_key: str = "") -> str:
    """Resolve the scope a turn should read and write.

    Two levels, most specific first:

    1. a binding on this chat,
    2. a binding on the KiroCrew folder the chat is filed in.

    **There is no third level.** No instance default and no workspace fallback:
    an unbound chat has no scope — nothing is injected into it, and its
    episodes are captured UNSCOPED rather than filed under a default, because
    a default would quietly file every conversation under one scope, which is
    worse than filing none.

    A binding may be :data:`NO_SCOPE`, which means "explicitly nothing" rather
    than "not set". That distinction is what lets one chat opt out of its
    folder's scope: deleting its binding would just let the folder apply again.
    An explicit :data:`NO_SCOPE` also stops capture entirely — see
    :func:`capture_excluded` — which a merely-unbound chat does not.

    @param session_key KiroCrew session key (``parent_session_key`` in a hook
        payload, ``KIROCREW_SESSION_KEY`` in an agent session)
    @returns A scope id like ``scope/S-0000abc1``, or ``""`` when unbound
    """
    b = load_bindings()
    if session_key:
        k = _match_key(session_key, b["sessions"].keys())
        hit = b["sessions"].get(k) if k else None
        if isinstance(hit, str) and hit:
            return "" if hit == NO_SCOPE else hit
    fid = session_folder(session_key)["folder_id"]
    if fid:
        hit = b["folders"].get(fid)
        if isinstance(hit, str) and hit:
            return "" if hit == NO_SCOPE else hit
    return ""


def explain_scope(session_key: str = "") -> dict:
    """Resolve a scope **and** report which rule decided it.

    The chip shows this so a surprising binding explains itself rather than
    being something the user has to reverse-engineer.

    @returns ``{scope_id, source, detail, folder_id, folder_name}`` where source
        is ``session`` | ``folder`` | ``session-none`` | ``folder-none`` |
        ``unbound``. The two ``-none`` sources are deliberate opt-outs, not the
        absence of a decision, and the UI words them differently.
    """
    b = load_bindings()
    folder = session_folder(session_key)
    out = {"folder_id": folder["folder_id"], "folder_name": folder["folder_name"]}

    if session_key:
        k = _match_key(session_key, b["sessions"].keys())
        hit = b["sessions"].get(k) if k else None
        if isinstance(hit, str) and hit:
            if hit == NO_SCOPE:
                return {**out, "scope_id": "", "source": "session-none", "detail": k or session_key}
            return {**out, "scope_id": hit, "source": "session", "detail": k or session_key}

    if folder["folder_id"]:
        hit = b["folders"].get(folder["folder_id"])
        if isinstance(hit, str) and hit:
            label = folder["folder_name"] or folder["folder_id"]
            if hit == NO_SCOPE:
                return {**out, "scope_id": "", "source": "folder-none", "detail": label}
            return {**out, "scope_id": hit, "source": "folder", "detail": label}

    return {**out, "scope_id": "", "source": "unbound", "detail": ""}


def is_private(session_key: str = "") -> bool:
    """Is this chat in private mode — bound or not, its words are not recorded?

    Same two-level precedence as scope resolution: the chat's own private
    entry decides when present (a False there is an explicit "record here"
    against a private folder), else the folder's, else not private. Privacy is
    orthogonal to the binding — a private chat keeps its scope, its injected
    context and its graph tools; only capture stops.
    """
    b = load_bindings()
    priv = b["private"]
    if session_key:
        k = _match_key(session_key, priv["sessions"].keys())
        if k:
            return bool(priv["sessions"][k])
    fid = session_folder(session_key)["folder_id"]
    if fid and fid in priv["folders"]:
        return bool(priv["folders"][fid])
    return False


def folder_private(folder_id: str) -> bool:
    """Is this FOLDER marked private, ignoring any per-chat override?

    The chip needs the folder's own state separately from the chat's
    effective one: applying a recording chat to a private folder turns the
    folder's privacy OFF, and the one state where that disclosure matters is
    exactly the state where the chat's own ``is_private`` reads false.
    """
    if not folder_id:
        return False
    return bool(load_bindings()["private"]["folders"].get(folder_id))


def set_private(session_key: str, private: bool) -> dict:
    """Switch private mode for one chat.

    Turning it ON records an explicit True. Turning it OFF removes the chat's
    entry — and when the chat's folder is private, records an explicit False
    instead, because removing the entry alone would let the folder's privacy
    apply again and the toggle would appear to do nothing for exactly the
    chats that inherited it (the same shape as :data:`NO_SCOPE` vs deletion).

    @returns ``{ok, error?, private: bool}`` — the effective state after the write
    """
    if not session_key:
        return {"ok": False, "error": "no session"}
    with _STATE_LOCK:
        b = load_bindings()
        sessions = b["private"]["sessions"]
        k = _match_key(session_key, sessions.keys())
        if k:
            sessions.pop(k, None)
        if private:
            sessions[session_key] = True
        else:
            fid = session_folder(session_key)["folder_id"]
            if fid and b["private"]["folders"].get(fid):
                sessions[session_key] = False
        if not save_bindings(b):
            return {"ok": False, "error": "could not persist bindings"}
    log(f"private: session {session_key} -> {'on' if private else 'off'}")
    return {"ok": True, "private": is_private(session_key)}


def capture_exclusion_reason(session_key: str = "", cfg: dict | None = None) -> str:
    """Why this chat's turns are not captured, or ``""`` when they are.

    The reasons, in the order they are reported:

    - ``"capture disabled"`` — the app setting ``capture_enabled`` is off,
      for every chat. Treated as an exclusion (not only checked inside
      :func:`capture_episode`) so the prompt hook spools a marker instead of
      the prompt text, and the tool hooks write no tool I/O to disk;
    - ``"explicit none binding"`` — the chat's own, or inherited from its
      folder: memory off entirely, no injection, no capture;
    - ``"private mode"`` (:func:`is_private`) — the chat keeps its scope,
      injected context and graph tools; only its conversations stay local.
    """
    cfg = cfg if cfg is not None else load_config()
    if not cfg.get("capture_enabled", True):
        return "capture disabled"
    if explain_scope(session_key)["source"] in ("session-none", "folder-none"):
        return "explicit none binding"
    if is_private(session_key):
        return "private mode"
    return ""


def capture_excluded(session_key: str = "", cfg: dict | None = None) -> bool:
    """Has capture been turned off for this chat — app-wide, explicitly, or private?

    True on any of three deliberate decisions, and nothing else (see
    :func:`capture_exclusion_reason` for which one):

    - the app setting ``capture_enabled`` is off — no chat is captured, and
      no prompt or tool text is spooled to disk during the turn;
    - an explicit "none" binding (the chat's own, or inherited from its
      folder) — memory off entirely: no injection, no capture;
    - private mode (:func:`is_private`) — the chat keeps its scope, its
      injected context and its graph tools, and only its own conversations
      stop leaving the host. The KiRoom plugin ships the same one-way valve
      as capture-exclusion lists.

    A never-bound chat is NOT excluded: capturing unbound chats (unscoped) is
    deliberate, and only an explicit opt-out may stop a conversation leaving.

    Read fresh from the bindings on every call, and meant to be checked at
    Stop time: an opt-out made mid-turn already covers the turn being
    captured, so there is no stale window in which an excluded chat's words
    still leave.
    """
    return bool(capture_exclusion_reason(session_key, cfg))


def unbind_session(session_key: str) -> dict:
    """Opt one chat out of memory entirely.

    Writes :data:`NO_SCOPE` rather than deleting the chat's binding. Deleting it
    would let the folder's scope apply again, so the button would appear to do
    nothing for exactly the chats that inherited a scope — which is the case a
    user is most likely to want to escape.

    "Entirely" means both directions: nothing is injected into the chat, and
    its conversations are not captured — :func:`capture_excluded` is how the
    Stop hook honors this. The chat keeps its graph tools; only its own words
    stop leaving the host.

    @returns ``{ok, error?, scope_id: ""}``
    """
    if not session_key:
        return {"ok": False, "error": "no session"}
    with _STATE_LOCK:
        b = load_bindings()
        # Resolve the existing key first, mirroring set_private: the dashboard
        # and the session_map spell the same chat differently (chat-2-9 vs
        # dashboard:chat-2-9), and writing the raw incoming spelling beside an
        # existing one leaves two entries for one chat — a later clear then
        # pops the "none" entry and resurrects the stale scope binding.
        k = _match_key(session_key, b["sessions"].keys())
        if k and k != session_key:
            b["sessions"].pop(k, None)
        b["sessions"][session_key] = NO_SCOPE
        if not save_bindings(b):
            return {"ok": False, "error": "could not persist bindings"}
    log(f"unbind: session {session_key} -> none")
    return {"ok": True, "scope_id": ""}


def clear_session_binding(session_key: str) -> dict:
    """Drop a chat's own binding so it follows its folder again.

    The inverse of both :func:`unbind_session` and a per-chat scope choice —
    "stop deciding here" rather than "decide nothing here".
    """
    if not session_key:
        return {"ok": False, "error": "no session"}
    with _STATE_LOCK:
        b = load_bindings()
        k = _match_key(session_key, b["sessions"].keys())
        if k:
            b["sessions"].pop(k, None)
            if not save_bindings(b):
                return {"ok": False, "error": "could not persist bindings"}
            log(f"follow-folder: session {k} binding removed")
    return {"ok": True, **explain_scope(session_key)}


def apply_scope_to_folder(session_key: str) -> dict:
    """Apply whatever this chat resolves to — a scope, or nothing — to its folder.

    Pressing this means "everything in this folder does what this chat does". So
    it does three things:

    1. binds the folder to this chat's current value;
    2. **carries this chat's PRIVACY to the folder, in both directions**: a
       private chat makes the folder private, a recording chat turns folder
       privacy off — and per-chat private entries of the folder's chats are
       cleared for the same reason as their bindings below;
    3. **clears the per-chat binding of every chat in that folder**, including
       this one.

    Step 3 is the point. A per-chat binding wins over a folder binding, so
    leaving those in place would bind the folder and change nothing observable —
    the button would report success while every already-bound chat kept its own
    scope.

    It carries an opt-out the same way it carries a scope: applying from a chat
    that is explicitly unbound turns memory off for the whole folder. That is
    why there is no separate "unbind the folder" button — unbind here, then
    apply, and the two controls compose.

    A chat bound individually **afterwards** wins again, which is the escape
    hatch for one chat that needs something different.

    @returns ``{ok, error?, folder_id?, folder_name?, scope_id?, switched?, kept?}``
    """
    if not session_key:
        return {"ok": False, "error": "no session"}
    folder = session_folder(session_key)
    fid = folder["folder_id"]
    if not fid:
        return {"ok": False, "error": "this chat is not in a folder"}

    with _STATE_LOCK:
        b = load_bindings()
        k = _match_key(session_key, b["sessions"].keys())
        own = b["sessions"].get(k) if k else None
        if isinstance(own, str) and own:
            value = own
        else:
            # Nothing set here: carry whatever the folder already decided, so the
            # button is idempotent rather than an error.
            existing = b["folders"].get(fid)
            value = existing if isinstance(existing, str) and existing else ""
        if not value:
            return {"ok": False,
                    "error": "choose a scope for this chat first, or unbind it"}

        b["folders"][fid] = value
        # Privacy travels with the apply, by the same logic as the scope: the
        # button means "everything in this folder does what this chat does",
        # and what this chat does includes whether its words are recorded.
        # Per-chat private entries of the folder's chats are cleared for the
        # same reason per-chat scope bindings are — they would win over the
        # folder and make the apply change nothing observable.
        sp = b["private"]["sessions"]
        pk = _match_key(session_key, sp.keys())
        chat_private = bool(sp[pk]) if pk \
            else bool(b["private"]["folders"].get(fid))
        if chat_private:
            b["private"]["folders"][fid] = True
        else:
            b["private"]["folders"].pop(fid, None)
        switched, kept = [], []
        # One read for the whole sweep: session_folder per key would re-parse
        # the map from disk once per binding.
        fmap = read_json(data_dir() / _SESSION_FOLDER_FILE, {})
        for key in list(b["sessions"]):
            if key == session_key or session_folder(key, fmap)["folder_id"] == fid:
                b["sessions"].pop(key, None)
                switched.append(key)
            else:
                kept.append(key)
        for key in list(sp):
            if key == session_key or session_folder(key, fmap)["folder_id"] == fid:
                sp.pop(key, None)

        if not save_bindings(b):
            return {"ok": False, "error": "could not persist bindings"}
    label = folder["folder_name"] or fid
    log(
        f"apply-to-folder: {label} ({fid}) -> {value} "
        f"privacy={'on' if chat_private else 'off'} carried "
        f"(switched {len(switched)}: {', '.join(switched) or '-'}; kept {len(kept)} elsewhere)"
    )
    return {
        "ok": True,
        "folder_id": fid,
        "folder_name": folder["folder_name"],
        "scope_id": "" if value == NO_SCOPE else value,
        "unbound": value == NO_SCOPE,
        "switched": len(switched),
        "kept": len(kept),
    }


# ============================================================================
# Prompt spool — pairing the two halves of a turn
# ============================================================================


def _spool_path(session_key: str) -> Path:
    """Spool file for a session key.

    The key is hashed: a KiroCrew session key can contain ``/`` and ``:``
    (``slot:dashboard/3``), which would escape the spool directory if used
    as a filename directly.
    """
    digest = hashlib.sha256((session_key or "anon").encode("utf-8")).hexdigest()[:24]
    return data_dir() / _SPOOL_DIR / f"{digest}.json"


def spool_prompt(session_key: str, prompt: str, scope_id: str, cwd: str = "",
                 excluded: bool = False, tools: bool = False) -> bool:
    """Stash a prompt so the matching Stop event can pair with it.

    ``tools`` records, at prompt time, whether this turn's tool calls are
    captured (the ``capture_tool_actions`` setting). The tool hooks read it
    from the spool, so a turn that started with tool capture off spools no
    tool I/O even if the setting is turned on mid-turn.

    The scope is captured **here**, at prompt time, not re-resolved at Stop:
    a rebind mid-turn must not file the episode under a scope the prompt was
    never read against. ``excluded`` is captured here for the same reason, in
    the opposite direction: a prompt submitted while the chat promised "not
    recorded" must stay unrecorded even if the user opts back in mid-turn —
    otherwise the injected notice becomes retroactively false.
    """
    prune_spool()
    # A new turn starts from an empty tool spool. The tool spool is
    # append-only and normally consumed at Stop; when a turn's Stop never
    # fires (the session's kiro-cli was killed mid-turn), its calls would
    # otherwise be attached to the next turn's episode.
    try:
        _tool_spool_path(session_key).unlink()
    except OSError:
        pass
    return write_json(
        _spool_path(session_key),
        {
            "session_key": session_key,
            # An excluded turn spools a MARKER, never the text: the "not
            # recorded" promise covers this file too — a turn that crashes
            # between prompt and Stop would otherwise leave the private
            # prompt on disk for the full spool TTL. The Stop path never
            # reads an excluded record's prompt anyway; prompt_chars keeps
            # its log line honest.
            "prompt": "" if excluded else prompt[:MAX_PROMPT_CHARS],
            "prompt_chars": len(prompt),
            "scope_id": scope_id,
            "cwd": cwd,
            "excluded": bool(excluded),
            "tools": bool(tools) and not excluded,
            "ts": time.time(),
        },
    )


def _claim_file(path: Path) -> Path | None:
    """Atomically take ``path`` for this process: rename it to a unique name.

    Read-then-unlink lets two concurrent Stops (both hook generations firing
    during a swap) each read the same spool, so a turn is captured twice or
    loses its tools. ``rename`` is atomic: exactly one caller wins the file,
    the other sees it gone.

    @returns The claimed path (caller reads and unlinks it), or None
    """
    claimed = path.with_name(f"{path.name}.claim-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    try:
        os.rename(path, claimed)
    except OSError:
        return None
    return claimed


#: How long a claim marker counts. KiroCrew runs a store's hooks for one
#: event SEQUENTIALLY (``ScriptHookStore.fire``), so the second generation's
#: delivery arrives only after the first generation's hook finished: the
#: window must outlast the longest hook timeout.
HOOK_EVENT_CLAIM_SECS = 60.0  # > the 45s Stop/prompt hook timeout


def claim_hook_event(event: str, raw_payload: str, generation: str | None = None) -> bool:
    """Handle each hook event once even when two hook generations fire.

    Our hooks are swapped create-new-then-delete-old, so for a moment (or
    until the next install, after a crash in that window) KiroCrew fires both
    generations for one event, with the same stdin. Without this both would
    inject context, spool the tool call twice and replay the Stop half.

    Every hook command carries its install generation
    (``NM_KIROCREW_HOOK_GEN``). The first delivery writes a marker named by
    the payload hash holding its generation; a delivery of the same payload
    from a DIFFERENT generation within :data:`HOOK_EVENT_CLAIM_SECS` is the
    duplicate and stands down. The same generation seeing the same payload is
    a genuine repeat (``git status`` run twice) and is handled. Without a
    generation (hooks registered before this existed) nothing is suppressed.

    @returns True when this process should handle the event
    """
    gen = os.environ.get("NM_KIROCREW_HOOK_GEN", "") if generation is None else generation
    if not gen:
        return True
    digest = hashlib.sha256(f"{event}\0{raw_payload}".encode("utf-8", "replace")).hexdigest()[:32]
    d = data_dir() / _SPOOL_DIR / ".events"
    now = time.time()
    try:
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        marker = d / digest
        try:
            st = marker.lstat()
            if now - st.st_mtime < HOOK_EVENT_CLAIM_SECS:
                fd = os.open(marker, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                try:
                    owner = os.read(fd, 64).decode("ascii", "replace").strip()
                finally:
                    os.close(fd)
                if owner and owner != gen:
                    return False
        except FileNotFoundError:
            pass
        tmp = d / f".{digest}.{os.getpid()}"
        fd = os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY
                     | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            os.write(fd, gen.encode("ascii", "replace"))
        finally:
            os.close(fd)
        os.replace(tmp, marker)
        for old in d.iterdir():  # sweep: a handful of markers per turn
            try:
                if now - old.lstat().st_mtime > 2 * HOOK_EVENT_CLAIM_SECS:
                    old.unlink()
            except OSError:
                pass
    except OSError:
        return True  # never lose an event to marker bookkeeping
    return True


def take_prompt(session_key: str) -> dict:
    """Consume the spooled prompt for a session.

    Consumption is unconditional — an expired or unreadable entry is still
    removed, so a stale prompt can never be paired with a later turn's
    response.

    @returns The spooled record, or ``{}`` when absent/expired
    """
    claimed = _claim_file(_spool_path(session_key))
    if claimed is None:
        return {}  # absent, or a concurrent Stop already took it
    rec = read_json(claimed, {})
    try:
        claimed.unlink()
    except OSError:
        pass
    if not rec:
        return {}
    try:
        if time.time() - float(rec.get("ts", 0)) > SPOOL_TTL_SECS:
            return {}
    except (TypeError, ValueError):
        return {}
    return rec


#: Per-event caps for the tool spool. KiroCrew already bounds a PostToolUse
#: output at 2000 chars; inputs are not bounded (a file write carries the whole
#: file), so the serialized input is cut here.
MAX_TOOL_INPUT_CHARS = 16_000
MAX_TOOL_EVENTS_PER_TURN = 64
#: Per-turn spool cap. Past it a runaway loop no longer grows the spool with
#: tool I/O; each refused PostToolUse leaves a tiny overflow marker instead
#: (bounded by _TOOL_SPOOL_MARKER_ROOM) so Stop can count what it dropped.
MAX_TOOL_SPOOL_BYTES = 4 << 20
_TOOL_SPOOL_MARKER_ROOM = 256 << 10


def _tool_spool_path(session_key: str) -> Path:
    """Tool-event spool for a session — sibling of the prompt spool file."""
    p = _spool_path(session_key)
    return p.with_name(p.stem + ".tools.jsonl")


def spool_tool_event(session_key: str, phase: str, tool: str, data) -> bool:
    """Append one Pre/PostToolUse event for the session's current turn.

    Spooled only while a turn is being captured: the prompt half must have
    spooled a non-excluded record for this session, which already encodes
    every reason a turn is silent (unbound, agent opted out, private, explicit
    ``none``), and must have recorded ``tools`` — the ``capture_tool_actions``
    setting was on when the prompt was submitted. A record without the key
    (spooled before the setting existed) counts as off. One file read
    decides, so the per-tool-call cost stays small.

    @param phase ``"pre"`` (``data`` is the tool input) or ``"post"`` (the
        tool response)
    @returns True when the event was written
    """
    rec = read_json(_spool_path(session_key), {})
    if not rec or rec.get("excluded") or not rec.get("scope_id") or not rec.get("tools"):
        return False
    if phase == "pre":
        try:
            text = json.dumps(data, default=str)
        except (TypeError, ValueError):
            text = str(data)
        if len(text) > MAX_TOOL_INPUT_CHARS:
            data = {"truncated": True, "text": text[:MAX_TOOL_INPUT_CHARS]}
    ts = int(time.time() * 1000)
    line = json.dumps(
        {"phase": phase, "tool": str(tool or "unknown")[:256], "data": data,
         "ts": ts},
        default=str,
    )
    path = _tool_spool_path(session_key)
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # O_NOFOLLOW: never write a turn's tool I/O through a symlink planted
        # at the spool path (same guard as hooks/userPromptSubmit's writer).
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND
                     | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            size = os.fstat(fd).st_size
            if size >= MAX_TOOL_SPOOL_BYTES:
                # Over the per-turn cap: keep no I/O, only a count marker.
                if size < MAX_TOOL_SPOOL_BYTES + _TOOL_SPOOL_MARKER_ROOM:
                    os.write(fd, (json.dumps({"phase": "overflow", "of": phase,
                                              "ts": ts}) + "\n").encode())
                return False
            os.write(fd, (line + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        return True
    except OSError:
        return False


def _tool_display_name(tool) -> str:
    """Normalize a spooled tool title so a PreToolUse pairs with its PostToolUse.

    KiroCrew titles a shell call ``Running: <command>`` on PreToolUse and
    ``<command>`` on PostToolUse (it strips the prefix for its pending-tools
    map), so the raw titles never match.
    """
    name = str(tool or "unknown")
    if name.startswith("Running: "):
        name = name[len("Running: "):]
    return name or "unknown"


def _output_len(data) -> int:
    """Length of a spooled tool response, for picking the fullest update."""
    if isinstance(data, dict):
        data = data.get("output", data)
    return len(data) if isinstance(data, str) else len(json.dumps(data, default=str))


def take_tool_events(session_key: str, stats: dict | None = None) -> list[dict]:
    """Consume the session's spooled tool events as completed tool calls.

    Consumption is unconditional (like :func:`take_prompt`), so one turn's
    calls can never be attached to the next turn's episode. Each PostToolUse
    is paired with the earliest unmatched PreToolUse of the same tool to
    recover its input; a call with no PostToolUse (denied, cancelled) is not a
    completed call and is dropped. A nameless PostToolUse right after another
    PostToolUse is folded into that call (KiroCrew's per-update re-fires).

    @param stats optional dict filled with ``dropped`` (completed calls not
        returned: past :data:`MAX_TOOL_EVENTS_PER_TURN`, or refused by the
        spool cap) and ``merged`` (nameless posts folded into the previous
        call, see the fold below), so neither loss is silent
    @returns ``[{tool, input, output, ts}]`` in call order, at most
        :data:`MAX_TOOL_EVENTS_PER_TURN`
    """
    # Claimed by an atomic rename first, so of two concurrent Stops exactly
    # one gets the turn's calls (no duplicate ToolActions, no episode written
    # without its tools).
    path = _claim_file(_tool_spool_path(session_key))
    # O_NOFOLLOW on the read too, mirroring spool_tool_event: a symlink
    # planted at the spool path must not make Stop fold an arbitrary file
    # into the episode's ToolActions. A symlink fails the open (ELOOP), reads
    # as empty, and is still unlinked below.
    raw = ""
    if path is not None:
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as f:
                raw = f.read()
        except OSError:
            raw = ""
        try:
            path.unlink()
        except OSError:
            pass
    pending: list[dict] = []
    out: list[dict] = []
    prev_phase = ""
    merged = 0
    overflow = 0
    # Same TTL as take_prompt: an event older than the spool TTL belongs to a
    # dead turn, never to this one.
    cutoff_ms = (time.time() - SPOOL_TTL_SECS) * 1000
    for line in raw.splitlines():
        try:
            ev = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(ev, dict):
            continue
        try:
            if float(ev.get("ts") or 0) < cutoff_ms:
                continue
        except (TypeError, ValueError):
            continue
        phase = ev.get("phase")
        if phase == "overflow":
            overflow += ev.get("of") == "post"
            continue
        tool = _tool_display_name(ev.get("tool"))
        if phase == "pre":
            pending.append({**ev, "tool": tool})
            prev_phase = phase
            continue
        if phase != "post":
            continue
        if tool == "unknown" and out and prev_phase == "post":
            # KiroCrew fires PostToolUse once per tool_call_update, and only
            # the first carries the name (it pops the call's title), so a run
            # of nameless posts after a post is that same call's later output
            # updates. The last update is usually cumulative, so keep the
            # longest output. With no call id in the payload, two consecutive
            # nameless calls are indistinguishable from one call's updates and
            # merge: the second call's record is lost, only the longer of the
            # two outputs survives, and the merged record can pair the first
            # call's name and input with the second call's output (a
            # misattributed record). Counted in stats["merged"]; the real fix
            # is a tool_call_id from KiroCrew.
            data = ev.get("data") or {}
            if _output_len(data) >= _output_len(out[-1]["output"]):
                out[-1]["output"] = data
            merged += 1
            continue
        prev_phase = phase
        inp = {}
        for i, pre in enumerate(pending):
            if pre.get("tool") == tool:
                inp = pre.get("data") or {}
                del pending[i]
                break
        out.append({"tool": tool, "input": inp, "output": ev.get("data") or {},
                    "ts": ev.get("ts")})
    if stats is not None:
        stats["dropped"] = overflow + max(0, len(out) - MAX_TOOL_EVENTS_PER_TURN)
        stats["merged"] = merged
    return out[:MAX_TOOL_EVENTS_PER_TURN]


def prune_spool() -> None:
    """Delete spool entries older than the TTL. Best-effort."""
    try:
        d = data_dir() / _SPOOL_DIR
        if not d.is_dir():
            return
        cutoff = time.time() - SPOOL_TTL_SECS
        for f in d.iterdir():
            try:
                if f.is_file() and f.stat().st_mtime < cutoff:
                    f.unlink()
            except OSError:
                continue
    except OSError:
        pass


# ============================================================================
# NeptuneMemory CLI adapters
# ============================================================================


def _os_login() -> str:
    """Return the OS login without relying on USER/LOGNAME being exported.

    @returns The login name, or ``""`` when it cannot be determined
    """
    import getpass  # noqa: PLC0415

    try:
        return getpass.getuser() or ""
    except Exception:  # noqa: BLE001 — no pwd entry / unsupported platform
        return ""


def _run(argv: list[str], stdin_text: str, timeout_ms: int, cfg: dict) -> tuple[int, str, str]:
    """Run a NeptuneMemory CLI with a JSON document on stdin.

    @returns ``(exit_code, stdout, stderr)``; exit 127 means "could not run"
    """
    env = dict(os.environ)
    genv = graph_env(cfg)
    env.update(genv)
    # graph_env deliberately never emits AWS_DEFAULT_REGION — but graph.py
    # falls back to it when NEPTUNE_GRAPH_REGION is unset, so an inherited
    # one from the gateway's own environment would steer the client to
    # another region: the wrong-region GetGraph
    # -> 0 scopes this guard exists to prevent. Complete the guard: drop it,
    # and an inherited NEPTUNE_GRAPH_REGION graph_env did not set.
    scrub_inherited_region(env, genv)
    # The graph client must not try the EC2 metadata endpoint from inside an
    # agent sandbox: it has no route there and the 1s-per-attempt timeout is
    # charged straight to the turn.
    env.setdefault("AWS_EC2_METADATA_DISABLED", "true")
    # Person attribution. KiroCrew runs script hooks under a strict env
    # allowlist that omits USER/LOGNAME, so a CLI spawned from nm-kirocrew-hook
    # sees no login and graph.py skips Session -> Person attribution: every
    # KiroCrew-captured session was attributed to the agent only. getpass
    # falls back to the password database when the env vars are absent.
    if not (env.get("NEPTUNE_MEMORY_USER_LOGIN") or env.get("NEPTUNE_MEMORY_USER")
            or env.get("USER")):
        login = _os_login()
        if login:
            env["NEPTUNE_MEMORY_USER_LOGIN"] = login
    try:
        proc = subprocess.run(  # noqa: S603 — argv list, no shell
            argv,
            input=stdin_text.encode("utf-8"),
            capture_output=True,
            timeout=max(0.5, timeout_ms / 1000.0),
            env=env,
            check=False,
        )
        return (
            proc.returncode,
            proc.stdout.decode("utf-8", "replace"),
            proc.stderr.decode("utf-8", "replace"),
        )
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout_ms}ms"
    except (OSError, ValueError) as exc:
        return 127, "", str(exc)


def which_cli(name: str) -> str:
    """Resolve a NeptuneMemory CLI to an absolute path.

    Checks ``~/.local/bin`` first (where ``bin/install-launchers`` puts the
    three launchers) before falling back to PATH, because the agent sandbox
    can present a narrower PATH than the gateway's.

    @returns Absolute path, or ``""`` when not found
    """
    explicit = os.environ.get(f"NM_{name.replace('-', '_').upper()}", "").strip()
    if explicit and os.path.isfile(explicit) and os.access(explicit, os.X_OK):
        return explicit
    local = os.path.expanduser(f"~/.local/bin/{name}")
    if os.path.isfile(local) and os.access(local, os.X_OK):
        return local
    from shutil import which

    return which(name) or ""


def _fetch_context_raw(scope_id: str, cfg: dict) -> tuple[int, str]:
    """Run ``neptune-memory-context`` for a scope.

    @returns ``(exit_code, block)``. Exit 0 with an EMPTY block is a real
        answer — the scope has no context yet — and callers must be able to
        tell it from a failure: collapsing the two (as the old single-return
        signature did) makes an empty scope re-fetch on every single turn,
        because there is nothing cacheable to record. Exit 126 means "not
        attempted" (no scope, injection off, or the launcher is missing).
    """
    if not scope_id or not cfg.get("inject_enabled", True):
        return 126, ""
    cli = which_cli("neptune-memory-context")
    if not cli:
        log("context: neptune-memory-context not found on PATH")
        return 126, ""
    payload = json.dumps(
        {
            "contract_version": CONTEXT_CONTRACT_VERSION,
            "scope_id": scope_id,
            "max_constraints": CONTEXT_MAX_CONSTRAINTS,
        }
    )
    code, out, err = _run([cli], payload, int(cfg["context_timeout_ms"]), cfg)
    if code != 0:
        log(f"context: exit={code} scope={scope_id} err={err.strip()[:300]}")
        return code, ""
    block = out.strip()
    if len(block) > MAX_CONTEXT_BLOCK_CHARS:
        log(
            f"context: block truncated scope={scope_id} "
            f"chars={len(block)} cap={MAX_CONTEXT_BLOCK_CHARS}"
        )
        block = block[:MAX_CONTEXT_BLOCK_CHARS]
    return 0, block


# ============================================================================
# Context cache (write-behind)
# ============================================================================
#
# The prompt hook is a FRESH PROCESS on every turn, so it cannot hold a warm
# graph client or an in-memory cache the way KiRoom's in-process plugin does.
# Its ~850ms was charged straight to the user's wait. The split here moves the
# fetch to the Stop hook, where it costs nobody, and leaves the prompt path
# reading one small file.
#
# The cache is self-healing rather than dependent on the Stop refresh: a miss on
# the prompt path fetches inline AND writes, so even a chat whose Stop hook
# never refreshes (capture-excluded, or a turn with nothing to pair) pays at
# most one inline fetch per ``context_stale_max_s``.


def _context_cache_key(scope_id: str, cfg: dict) -> str:
    """Identity of a cached block: the scope plus everything that changes the
    CLI's answer.

    The graph/profile/region/storage quartet is what :func:`graph_env` feeds the
    CLI, so a profile switch must not serve the previous account's block. The
    two contract constants are in the key because a code upgrade that changes
    the requested shape must MISS rather than serve a block built to the old one.
    """
    return "|".join(
        [
            scope_id,
            str(cfg.get("graph_id", "")),
            str(cfg.get("aws_profile", "")),
            str(cfg.get("aws_region", "")),
            str(cfg.get("episode_storage", "")),
            f"c{CONTEXT_CONTRACT_VERSION}",
            f"m{CONTEXT_MAX_CONSTRAINTS}",
        ]
    )


def _context_cache_path(scope_id: str, cfg: dict) -> Path:
    """Cache file for a scope. Digest-named: a scope id is not a filesystem
    name (``scope/S-0000abc1`` contains a separator), and the block itself is
    graph content that has no business being described by a filename."""
    digest = hashlib.sha256(_context_cache_key(scope_id, cfg).encode("utf-8")).hexdigest()[:16]
    return data_dir() / _CONTEXT_CACHE_DIR / f"ctx-{digest}.json"


def _context_cache_read(scope_id: str, cfg: dict) -> dict:
    """The cached record for a scope, or ``{}`` when there is no usable one.

    The stored key is re-checked against the one computed now: the filename is a
    truncated digest, so without this a collision — or a hand-edited file —
    would serve another scope's context into the prompt. Any malformed record
    reads as absent rather than raising; a broken cache must degrade to a fetch.
    """
    rec = read_json(_context_cache_path(scope_id, cfg), {})
    if not isinstance(rec, dict) or rec.get("key") != _context_cache_key(scope_id, cfg):
        return {}
    if not isinstance(rec.get("block"), str):
        return {}
    try:
        rec["ts"] = float(rec.get("ts", 0) or 0)
        rec["attempt_ts"] = float(rec.get("attempt_ts", 0) or 0)
    except (TypeError, ValueError):
        return {}
    return rec


def prune_context_cache(cfg: dict) -> None:
    """Delete cache entries nothing will read again. Best-effort, never raises.

    Without this, every distinct (scope, graph, profile, region, storage,
    contract) leaves a file forever: a chat rebound ten times leaves ten
    entries, and each is ~8 KB of graph content — constraints and decisions —
    retained indefinitely. The read path only IGNORES an entry past the
    ceiling; nothing else would ever remove one.

    Ages by MTIME, not the record's ``ts``: a truncated or hand-edited file has
    no trustworthy timestamp and can never be used, which makes it exactly what
    this pass is for. Only ``ctx-*.json`` is considered, so a foreign file (or
    another cache added here later) survives.
    """
    try:
        d = data_dir() / _CONTEXT_CACHE_DIR
        if not d.is_dir():
            return
        ceiling = max(60, int(cfg.get("context_stale_max_s", DEFAULT_CONTEXT_STALE_MAX_S)))
        cutoff = time.time() - ceiling * _CONTEXT_PRUNE_GRACE_MULT
        for f in d.iterdir():
            try:
                if (
                    f.is_file()
                    and f.name.startswith("ctx-")
                    and f.name.endswith(".json")
                    and f.stat().st_mtime < cutoff
                ):
                    f.unlink()
            except OSError:
                continue
    except OSError:
        pass


def _context_cache_write(scope_id: str, cfg: dict, block: str) -> bool:
    """Record a successfully fetched block. ``write_json`` is atomic and chmods
    0600 inside a 0700 dir, which is what this content warrants.

    Prunes first — the same placement ``spool_prompt`` uses, and for the same
    reason: this path already touches the directory, and it runs at most once
    per refresh window per scope, so the sweep needs no clock of its own.
    """
    prune_context_cache(cfg)
    now = time.time()
    return write_json(
        _context_cache_path(scope_id, cfg),
        {
            "key": _context_cache_key(scope_id, cfg),
            "ts": now,
            "attempt_ts": now,
            "block": block,
        },
    )


def claim_refresh_window(scope_id: str, cfg: dict | None = None) -> bool:
    """Claim the right to refresh *scope_id* now, stamping the attempt clock.

    Stamps BEFORE the caller spawns anything, so a refresh that times out still
    consumes its window — otherwise a broken graph would have every Stop hook
    pay the full timeout. The stamp deliberately PRESERVES the cached block: the
    claim must not destroy the value the failure path falls back to.

    Best-effort across processes. Each hook is its own process, so two Stops
    landing inside one window can both claim it; the cost is one extra off-path
    read, which is why a lock file would be the wrong trade for it.

    @returns True when the caller should refresh
    """
    cfg = cfg or load_config()
    if not scope_id or not cfg.get("inject_enabled", True):
        return False
    rec = _context_cache_read(scope_id, cfg)
    interval = max(0, int(cfg.get("context_refresh_s", DEFAULT_CONTEXT_REFRESH_S)))
    if rec and time.time() - rec["attempt_ts"] < interval:
        return False
    write_json(
        _context_cache_path(scope_id, cfg),
        {
            "key": _context_cache_key(scope_id, cfg),
            "ts": rec.get("ts", 0.0) if rec else 0.0,
            "attempt_ts": time.time(),
            "block": rec.get("block", "") if rec else "",
        },
    )
    return True


def refresh_context(scope_id: str, cfg: dict | None = None) -> str:
    """Fetch a fresh block and cache it. Off-path caller: the Stop hook.

    A failure deliberately leaves the previous entry in place. Deleting it (or
    caching ``""``) would cost the NEXT turn its context over one transient
    timeout — the failure mode this whole cache exists to remove.

    @returns The new block, or ``""`` when the fetch did not succeed
    """
    cfg = cfg or load_config()
    code, block = _fetch_context_raw(scope_id, cfg)
    if code != 0:
        return ""
    _context_cache_write(scope_id, cfg, block)
    return block


def read_context(scope_id: str, cfg: dict | None = None) -> tuple[str, str]:
    """The block to inject, plus a short provenance string for the log.

    Spawns NOTHING unless the cache holds no usable entry for this scope — the
    point of the write-behind split. Keeping the reason in the return value is
    half the value of the change: ``injected_chars=0`` alone cannot distinguish
    "this scope has no constraints" from "the fetch timed out and the agent is
    now reasoning without the constraints it believes it has seen".

    @returns ``(block, provenance)`` — provenance is one of ``unbound``,
        ``off``, ``cache``/``cache-empty``, ``fetch``/``fetch-empty``,
        ``stale-fallback``, ``miss``
    """
    cfg = cfg or load_config()
    if not scope_id:
        return "", "unbound"
    if not cfg.get("inject_enabled", True):
        return "", "off"
    rec = _context_cache_read(scope_id, cfg)
    stale_max = max(0, int(cfg.get("context_stale_max_s", DEFAULT_CONTEXT_STALE_MAX_S)))
    age = int(time.time() - rec["ts"]) if rec else -1
    if rec and rec["ts"] > 0 and age < stale_max:
        kind = "cache" if rec["block"] else "cache-empty"
        return rec["block"], f"{kind} age={age}s"
    # No usable entry, or past the re-fetch age. Pay it here, once, and write —
    # so the next turn reads the cache even if no Stop refresh ever runs.
    code, block = _fetch_context_raw(scope_id, cfg)
    if code == 0:
        _context_cache_write(scope_id, cfg, block)
        return block, "fetch" if block else "fetch-empty"
    if rec and rec["block"]:
        # The age ceiling governs when we RE-FETCH, not when we stop trusting.
        return rec["block"], f"stale-fallback age={age}s"
    return "", "miss"


def capture_episode(
    *,
    scope_id: str,
    prompt: str,
    response: str,
    session_key: str,
    cwd: str,
    agent: str = "",
    tools_used: list | None = None,
    tool_events: list | None = None,
    tool_events_dropped: int = 0,
    tool_events_merged: int = 0,
    truncated: bool = False,
    end_reason: str = "",
    cfg: dict | None = None,
) -> bool:
    """Write one episode through ``neptune-memory-capture``.

    ``tool_events`` (from :func:`take_tool_events`) are sent as the CLI's
    ``tool_events`` field and written as ToolActions linked to the episode.

    Field names follow the CLI's stdin contract exactly: ``prompt`` and
    ``assistant_response`` are both required and must be non-empty, and the
    scope arrives as ``binding`` (the CLI MATCHes it, never creates it —
    ``ScopeCreate`` is not idempotent, so a stale binding must not mint a
    duplicate scope).

    @returns True when the CLI exited 0
    """
    cfg = cfg or load_config()
    if not cfg.get("capture_enabled", True):
        return False
    # Unbound turns are never captured, for every agent: an episode with no
    # scope edge is injected nowhere and only surfaces as unscoped noise.
    # Binding a chat to a scope is the opt-in.
    if not scope_id:
        return False
    # Both halves are required by the contract. A turn with only one half is
    # not a capturable episode, and sending it would spend a subprocess to
    # earn a guaranteed exit 2.
    if not prompt.strip() or not response.strip():
        return False
    cli = which_cli("neptune-memory-capture")
    if not cli:
        log("capture: neptune-memory-capture not found on PATH")
        return False
    doc = {
        "contract_version": CAPTURE_CONTRACT_VERSION,
        "prompt": prompt[:MAX_PROMPT_CHARS],
        "assistant_response": response[:MAX_RESPONSE_CHARS],
        "session_key": session_key or "kirocrew",
        # No getcwd() fallback: in this app the caller is the GATEWAY, whose
        # cwd is identical for every session and identifies nothing (see the
        # folder-record note above). The capture CLI treats cwd as optional.
        "cwd": cwd,
        "truncated": bool(truncated)
        or len(prompt) > MAX_PROMPT_CHARS
        or len(response) > MAX_RESPONSE_CHARS,
    }
    # An unbound scope is sent as absent, not as "": the capture CLI treats an
    # explicit-but-unmatched binding differently from no binding at all, and
    # only the no-binding case may fall back to a session's existing scope edge.
    if scope_id:
        doc["binding"] = scope_id
    if agent:
        doc["agent"] = agent
    if tools_used:
        doc["tools_used"] = list(tools_used)[:64]
    if tool_events_dropped > 0:
        doc["tool_events_dropped"] = int(tool_events_dropped)
    if tool_events_merged > 0:
        doc["tool_events_merged"] = int(tool_events_merged)
    if tool_events:
        doc["tool_events"] = list(tool_events)[:MAX_TOOL_EVENTS_PER_TURN]
        if not tools_used:
            # Distinct names, first-seen order — the episode's own summary.
            doc["tools_used"] = list(dict.fromkeys(
                str(e.get("tool") or "unknown") for e in tool_events))[:64]
    if end_reason:
        doc["end_reason"] = end_reason
    code, out, err = _run([cli], json.dumps(doc), int(cfg["capture_timeout_ms"]), cfg)
    if code != 0:
        log(f"capture: exit={code} scope={scope_id or '-'} err={err.strip()[:300]}")
        return False
    if tool_events:
        # The CLI reports ToolAction results on stdout and exits 0 even when
        # they failed (the episode is the primary record), so read it here.
        try:
            res = json.loads(out.strip().splitlines()[-1]) if out.strip() else {}
        except (json.JSONDecodeError, ValueError, IndexError):
            res = {}
        if res.get("tool_actions_error"):
            log(f"capture: tool_actions failed ({len(tool_events)} events): "
                f"{str(res['tool_actions_error'])[:300]}")
    return True


def list_scopes(cfg: dict | None = None, timeout_ms: int = 15000) -> list[dict]:
    """List bindable scopes from the graph.

    @returns A list of ``{id, name, kind, parent}`` dicts; ``[]`` on failure
    """
    cfg = cfg or load_config()
    cli = which_cli("neptune-memory-context")
    if not cli:
        return []
    code, out, err = _run([cli, "--list-scopes"], "", timeout_ms, cfg)
    if code != 0:
        log(f"list_scopes: exit={code} err={err.strip()[:300]}")
        return []
    try:
        data = json.loads(out)
    except (json.JSONDecodeError, ValueError):
        # Older builds print one "id\tname" pair per line.
        rows = []
        for line in out.splitlines():
            parts = line.strip().split("\t")
            if len(parts) >= 2 and parts[0].startswith("scope/"):
                rows.append({"id": parts[0], "name": parts[1], "kind": "", "parent": ""})
        return rows
    if isinstance(data, dict):
        data = data.get("scopes", [])
    if not isinstance(data, list):
        return []
    out_rows = []
    for row in data:
        if not isinstance(row, dict):
            continue
        sid = row.get("id") or row.get("scope_id") or ""
        if not isinstance(sid, str) or not sid:
            continue
        out_rows.append(
            {
                "id": sid,
                # ``label`` is what neptune-memory-context emits; ``name`` /
                # ``title`` are accepted so an older or newer CLI shape does
                # not silently render a tree of bare ids.
                "name": str(row.get("label") or row.get("name") or row.get("title") or sid),
                "kind": str(row.get("kind") or ""),
                # A root scope reports ``parent: null`` — normalize to "" so
                # the tree builder's "no parent" test is a simple falsy check.
                "parent": str(row.get("parent") or ""),
            }
        )
    return out_rows


def host_tooling() -> dict:
    """``EditionContext.host_tooling()`` of the tree this app runs from.

    ``{}`` on the public tree. Raises ``nmcore.edition.EditionUnavailable``
    when the tree carries a companion that cannot load; callers that change
    anything fail closed on it (``nmcore.admin``), read-only probes fall back
    to the public answer.
    """
    from .edition import tree_context

    return tree_context().host_tooling()


_tooling_warned: list = []


def _tooling_or_public() -> dict:
    """:func:`host_tooling` for a read-only probe: ``{}`` when it cannot load.

    Logged once per process: checkout resolution calls this on every probe.
    """
    try:
        return host_tooling()
    except Exception as exc:  # noqa: BLE001 — a probe never raises
        if not _tooling_warned:
            _tooling_warned.append(True)
            log(f"host tooling unavailable ({type(exc).__name__}: {exc})")
        return {}


def discover_profile() -> str:
    """The AWS profile the edition knows serves this host's graph access.

    First-run UX: guessing the profile wrong is the single most likely reason
    a first-run install reports a healthy CLI but an unreachable graph. The
    public tree has no such knowledge (``""``); an edition answers through
    ``host_tooling()["discover_profile"]``. Best-effort: any failure is ``""``.

    @returns The profile name, or ``""``
    """
    fn = _tooling_or_public().get("discover_profile")
    if not fn:
        return ""
    try:
        found = fn()
    except Exception as exc:  # noqa: BLE001 — best-effort
        log(f"discover_profile failed ({type(exc).__name__}: {exc})")
        return ""
    return found if isinstance(found, str) else ""


def checkout_root(cfg: dict) -> str:
    """Resolve the NeptuneMemory checkout, verified by a ``bin/setup`` marker.

    The marker matters: without it a stray path could become the target of
    ``git -C <root> pull`` in the maintenance pipeline. This is the ONE
    definition of that guard — ``admin`` delegates here rather than keeping a
    second copy that could drift on a security-relevant check.
    """
    for candidate in checkout_candidates(cfg):
        if os.path.isfile(os.path.join(candidate, "bin", "setup")):
            return candidate
    return ""


#: Where the maintenance pipeline puts the checkout when ``install_path`` is
#: blank and none exists yet. Named for what it is — the copy this KiroCrew
#: app manages — so it never reads as (or collides with) a developer's own
#: NeptuneMemory workspace.
DEFAULT_WORKSPACE = "~/KiroCrew_NeptuneMemory"


def checkout_layouts() -> tuple:
    """Where a checkout's package dir may sit inside a workspace.

    Relative paths from the edition's ``host_tooling()["checkout_layouts"]``;
    none on the public tree, where the checkout is the workspace itself.
    """
    out = []
    for layout in _tooling_or_public().get("checkout_layouts") or ():
        parts = Path(str(layout)).parts
        if parts and not Path(str(layout)).is_absolute() and ".." not in parts:
            out.append(parts)
    return tuple(out)


def workspace_root(cfg: dict) -> str:
    """The workspace ``install_path`` names, or the default.

    ``install_path`` may point at either the WORKSPACE root (the natural
    thing to type into "Installation path") or, for an edition with checkout
    layouts, the PACKAGE dir inside it (``<ws>/<layout>`` — what ``bin/setup``
    lives in). Both are accepted everywhere; this returns the workspace.
    """
    root = os.path.expanduser(str(cfg.get("install_path") or "").rstrip("/"))
    if not root:
        return os.path.expanduser(DEFAULT_WORKSPACE)
    parts = Path(root).parts
    for layout in checkout_layouts():
        if len(parts) > len(layout) and parts[-len(layout):] == layout:
            return str(Path(*parts[:-len(layout)]))
    return root


def checkout_candidates(cfg: dict) -> tuple:
    """Package-dir candidates for ``install_path``, most specific first.

    A blank path, a workspace root, or a package dir all resolve to the same
    set: the path itself (in case it IS the package), the workspace, and
    ``<ws>/<layout>`` for each of the edition's :func:`checkout_layouts` (in
    case it is the workspace). :func:`checkout_root` picks whichever carries
    the ``bin/setup`` marker.
    """
    root = os.path.expanduser(str(cfg.get("install_path") or "").rstrip("/"))
    ws = workspace_root(cfg)
    pkgs = [os.path.join(ws, *layout) for layout in checkout_layouts()]
    out = []
    # ``ws`` itself is a candidate even when install_path is blank: a git
    # clone (the App Store path) puts bin/setup at the root, an edition's
    # workspace puts it under one of its layouts. Omitting it made a default
    # clone invisible, so enable re-kicked the checkout job forever.
    for c in (root, ws, *pkgs):
        if c and c not in out:
            out.append(c)
    return tuple(out)


#: Where KiroCrew keeps the persistent clone every registry-installed app
#: EXECUTES from (``apps.registry.app_source_dir``). For a ``subdirectory``
#: app like ours that clone is the WHOLE NeptuneMemory repo — bin/setup,
#: pyproject and all — pinned to the commit the store installed.
APP_SOURCES_SUBDIR = "app-sources"


def store_source_clone() -> str:
    """The store's NeptuneMemory clone, or "" when there is none.

    Used as the SOURCE of a fresh checkout, never as the install itself: the
    tree is write-protected against agent edits, and ``kirocrew app update``
    moves the whole directory aside and re-clones — a venv, systemd unit or
    launcher pointing into it would vanish on the next update.
    """
    try:
        cand = kirocrew_config_dir() / APP_SOURCES_SUBDIR / "neptune-memory"
    except Exception:  # noqa: BLE001 — a locator never raises
        return ""
    if (cand / "bin" / "setup").is_file() and (cand / ".git").exists():
        return str(cand)
    return ""


#: Backward-compatible private alias; new callers use :func:`checkout_root`.
_checkout_root = checkout_root


#: The launchers the hooks, MCP wiring and backfill v2 call at runtime — what
#: doctor and install_gap require. ``neptune-memory-backfill`` is here because
#: every v2 prompt and the scheduled directive run it from ``~/.local/bin``.
#: ``neptune-memory-project`` is installed too (see LAUNCHER_NAMES, the
#: teardown set) but only an interactive SOP uses it, and
#: ``neptune-memory-fetch`` is run from its own checkout, never through PATH,
#: so neither one's absence is an unusable install.
RUNTIME_LAUNCHERS = ("neptune-memory-context", "neptune-memory-capture", "neptune-memory-mcp",
                     "neptune-memory-backfill")


def install_gap(cfg: dict) -> tuple:
    """What the install still lacks, as ``(job_mode, reason)`` — or ``("", "")``.

    ``("checkout", …)`` when no checkout resolves at all; ``("update", …)``
    when one does but the venv or a launcher is missing — the shape a job
    that failed AFTER cloning leaves behind. Without this, a half-finished
    install never retried: the checkout existed, so enable saw nothing to do,
    while the Status card stayed red until someone found "Update code".
    Pure diagnosis; the caller decides whether to act.
    """
    root = checkout_root(cfg)
    if not root:
        return ("checkout", "no NeptuneMemory checkout at the Installation path")
    if not os.path.isfile(os.path.join(root, ".venv", "bin", "python3")):
        return ("update", "the checkout has no .venv")
    missing = [n for n in RUNTIME_LAUNCHERS if not which_cli(n)]
    if missing:
        return ("update", "launchers missing: " + ", ".join(missing))
    return ("", "")


#: One result per checkout root, held for the TTL: the freshness probe costs a
#: network round-trip (``git ls-remote``), and the Status card re-reads
#: ``/status`` on every open. An explicit Refresh busts it with ``fresh=True``.
_VERSION_CACHE: dict = {"at": 0.0, "root": None, "result": None}
_VERSION_TTL_SECS = 600


def checkout_freshness(cfg: dict | None = None, timeout: int = 8, fresh: bool = False) -> dict:
    """Is the NeptuneMemory checkout on the remote's latest commit?

    The Status card's proactive "do I need Update code" answer. States:

    - ``missing`` — no checkout at all: Fresh install is the remedy.
    - ``current`` — local HEAD is the remote tip.
    - ``ahead``   — the remote tip is an ancestor of HEAD (local dev commits);
      not stale, and Update code would be a no-op or a merge.
    - ``behind``  — the remote moved past HEAD (or history diverged): Update
      code is the remedy.
    - ``unknown`` — no git, not a git checkout, or the remote unreachable. Said
      with the reason rather than guessed in either direction.

    Never raises, and read-only against the checkout: ``ls-remote`` asks the
    remote for its tip without fetching objects or moving any ref.

    @param fresh Bypass the cache (the Refresh button's path)
    @returns ``{state, local, remote, detail}`` — shas shortened to 12 chars
    """
    cfg = cfg or load_config()
    root = _checkout_root(cfg)
    now = time.time()
    if (
        not fresh
        and _VERSION_CACHE["result"] is not None
        and _VERSION_CACHE["root"] == root
        and now - _VERSION_CACHE["at"] < _VERSION_TTL_SECS
    ):
        return dict(_VERSION_CACHE["result"])
    result = _checkout_freshness_uncached(root, timeout)
    # One .update() with a single dict: dict.update is one C-level call under
    # the GIL, so a concurrent /status poll reads either the old snapshot or
    # the new one, never a torn mix of the three keys.
    _VERSION_CACHE.update({"at": now, "root": root, "result": dict(result)})
    return result


def _checkout_freshness_uncached(root: str, timeout: int) -> dict:
    from shutil import which

    def answer(state: str, local: str = "", remote: str = "", detail: str = "",
               branch: str = "", mainline: str = "") -> dict:
        return {
            "state": state, "local": local[:12], "remote": remote[:12], "detail": detail,
            # The branch identity rides on every git-readable answer: a checkout
            # parked on a side branch is a fact the operator wants beside the
            # freshness verdict, not instead of it.
            "branch": branch[:80], "mainline": mainline[:80],
            "on_mainline": bool(branch and mainline and branch == mainline),
        }

    if not root:
        return answer("missing", detail="no NeptuneMemory checkout — run Fresh install in Maintenance")
    git = which("git")
    if not git:
        return answer("unknown", detail="git is not available on this host")

    def run(*args: str):
        return subprocess.run(  # noqa: S603 — fixed argv, no shell
            [git, "-C", root, *args], capture_output=True, timeout=timeout, check=False
        )

    try:
        head = run("rev-parse", "HEAD")
        if head.returncode != 0:
            return answer("unknown", detail="the checkout is not a git repository")
        local = head.stdout.decode("utf-8", "replace").strip()

        # Branch identity. "HEAD" from --abbrev-ref means detached.
        br = run("rev-parse", "--abbrev-ref", "HEAD")
        branch = br.stdout.decode("utf-8", "replace").strip() if br.returncode == 0 else ""
        if branch == "HEAD":
            branch = "(detached)"
        # The remote's default branch: origin/HEAD when set, else the first of
        # the conventional names that exists as a remote ref — the same ladder
        # KiroCrew's own review scoping uses.
        mainline = ""
        sym = run("symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        if sym.returncode == 0:
            mainline = sym.stdout.decode("utf-8", "replace").strip().rpartition("/")[2]
        else:
            for cand in ("mainline", "main", "master"):
                if run("show-ref", "--verify", "--quiet",
                       f"refs/remotes/origin/{cand}").returncode == 0:
                    mainline = cand
                    break

        # Ask the TRACKED remote for its tip; fall back to origin's default
        # branch when the local branch tracks nothing.
        up = run("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
        ref = up.stdout.decode("utf-8", "replace").strip() if up.returncode == 0 else ""
        if ref and "/" in ref:
            remote_name, _, track = ref.partition("/")
            ls = run("ls-remote", "--quiet", remote_name, track)
        else:
            ls = run("ls-remote", "--quiet", "origin", "HEAD")
        first = ls.stdout.decode("utf-8", "replace").split()
        if ls.returncode != 0 or not first:
            return answer(
                "unknown", local,
                detail="the remote could not be reached (offline, or no remote configured)",
                branch=branch, mainline=mainline,
            )
        remote = first[0]
        if remote == local:
            return answer("current", local, remote, "up to date with the remote",
                          branch=branch, mainline=mainline)
        # Only decidable when the remote tip's object is already local; a bare
        # ls-remote fetches nothing, so an unknown sha means the remote moved.
        if run("cat-file", "-e", remote).returncode == 0:
            if run("merge-base", "--is-ancestor", remote, local).returncode == 0:
                return answer("ahead", local, remote, "local commits ahead of the remote",
                              branch=branch, mainline=mainline)
            detail = "the remote moved past this checkout — run Update code in Maintenance"
            if run("merge-base", "--is-ancestor", local, remote).returncode != 0:
                detail = "history diverged from the remote — run Update code in Maintenance"
            return answer("behind", local, remote, detail, branch=branch, mainline=mainline)
        return answer(
            "behind", local, remote,
            "the remote moved past this checkout — run Update code in Maintenance",
            branch=branch, mainline=mainline,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        return answer("unknown", detail=f"version check failed: {exc}")


# ============================================================================
# Worker supervisor — lifecycle owned by the app
# ============================================================================
#
# The incident this section exists to prevent: a supervisor manually started
# with a leftover test-container environment bound the wrong dispatch
# partition (dispatch/localhost_32769/ instead of dispatch/g-…/), so real
# sessions probed the real partition and found no supervisor. The app now
# (re)launches the supervisor whenever the graph is configured, with an
# EXPLICIT environment built from stored app config — never the inherited
# shell env — and reports its health through doctor().


#: Heartbeat younger than this means "a supervisor ticked just now" — the
#: supervisor touches the file every 1s tick, so 10s absorbs a loaded host
#: while staying far from the 60s cron re-launch cadence.
SUPERVISOR_HEARTBEAT_FRESH_S = 10.0
#: Heartbeat older than this while the lock is HELD means the loop stopped
#: ticking without releasing — wedged, not merely idle (idle still ticks).
SUPERVISOR_HEARTBEAT_WEDGED_S = 120.0


def _dispatch_base() -> Path:
    """Root of every dispatch partition — one definition for the partition
    resolver and the sibling-partition scanner, so they cannot drift."""
    return Path.home() / ".local" / "share" / "neptune-memory" / "dispatch"


def _dispatch_partition(graph_id: str, endpoint: str = "") -> Path:
    """The supervisor's dispatch partition directory for a graph.

    Mirrors ``neptune_memory.dispatch._dispatch_root`` exactly (the package is
    not importable from the gateway process): an endpoint override wins and
    names the partition ``<host>_<port>``; otherwise the graph id names it.
    """
    if endpoint:
        from urllib.parse import urlparse

        parsed = urlparse(endpoint)
        name = f"{parsed.hostname or 'localhost'}_{parsed.port or 8182}"
    else:
        name = str(graph_id)
    return _dispatch_base() / name


def _supervisor_env(graph_id: str, endpoint: str, cfg: dict) -> dict:
    """The explicit environment a detached supervisor is launched with.

    Built on :func:`graph_env` rather than a second hand-rolled list, so the
    rules that module already learned the hard way apply here too — most
    importantly the region rule: ONLY ``AWS_REGION``, never
    ``AWS_DEFAULT_REGION`` (measured incident 2026-08-23 — exporting the
    latter pins botocore's region ahead of the graph client's own regional
    endpoint resolution, so a us-west-2 config default plus a us-east-1 graph
    kills the supervisor at startup with a misleading
    ``ResourceNotFoundException``). graph_env also carries what workers need:
    ``NEPTUNE_MEMORY_EPISODE_STORAGE`` and the sandbox hint vars
    ``NEPTUNE_MEMORY_AWS_ACCOUNT_ID`` / ``NEPTUNE_MEMORY_AWS_ROLE`` when set.
    """
    env = {
        # The minimum a detached python subprocess needs, plus the graph
        # binding. PATH from our own env (the gateway's PATH is sane); HOME
        # anchors the dispatch partition and ~/.aws.
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.path.expanduser("~"),
        "USER": os.environ.get("USER", ""),
    }
    genv = graph_env(cfg)
    # The package's own credential-isolation variable, not AWS_PROFILE: the
    # supervisor imports neptune_memory.graph, which reads this.
    profile = genv.pop("AWS_PROFILE", "")
    env.update(genv)
    if profile:
        env["NEPTUNE_MEMORY_AWS_PROFILE"] = profile
    # The explicit arguments win over whatever the config holds.
    env["NEPTUNE_GRAPH_ID"] = str(graph_id)
    if endpoint:
        env["NEPTUNE_ANALYTICS_ENDPOINT_URL"] = str(endpoint)
    # A custom bucket is not in DEFAULT_CONFIG, but load_config preserves
    # unknown keys from a hand-edited file — honor one when present.
    if cfg.get("s3_bucket"):
        env["NEPTUNE_MEMORY_S3_BUCKET"] = str(cfg["s3_bucket"])
    return env


def start_supervisor(graph_id: str, endpoint: str = "", cfg: dict | None = None) -> dict:
    """(Re)launch ``bin/worker-supervisor`` for a graph, detached.

    The environment is built EXPLICITLY from stored app config — never
    ``os.environ`` wholesale — because an inherited env is exactly how the
    mis-bound supervisor happened: a leftover ``NEPTUNE_ANALYTICS_ENDPOINT_URL``
    from a test container silently redirected the partition.

    Uses the supervisor's own idempotent ``--ensure-running`` mode, so calling
    this when one already holds the partition lock is a no-op.

    Never raises. @returns ``{ok, partition, detail}``
    """
    cfg = cfg or load_config()
    partition = str(_dispatch_partition(graph_id, endpoint))
    if not graph_id:
        return {"ok": False, "partition": partition,
                "detail": "no graph id — the supervisor arms when one is configured"}
    repo = checkout_root(cfg)
    if not repo:
        return {"ok": False, "partition": partition,
                "detail": "no NeptuneMemory checkout — run Fresh install in Maintenance"}
    venv_py = os.path.join(repo, ".venv", "bin", "python3")
    if not os.path.isfile(venv_py):
        return {"ok": False, "partition": partition,
                "detail": f"no venv python at {venv_py} — run Fresh install in Maintenance"}

    env = _supervisor_env(graph_id, endpoint, cfg)

    supervisor = os.path.join(repo, "bin", "worker-supervisor")
    if not os.path.isfile(supervisor):
        return {"ok": False, "partition": partition,
                "detail": f"no worker-supervisor at {supervisor}"}
    # A child that dies at startup (bad venv, credential error, refused
    # endpoint) must leave a trace: DEVNULL made every launch failure
    # invisible. Appended, so a crash loop's history survives one relaunch.
    log_target = subprocess.DEVNULL
    log_fh = None
    try:
        _ensure_dir(Path(partition))
        log_fh = open(os.path.join(partition, "launch.log"), "ab")
        log_target = log_fh
    except OSError:
        pass  # logging is best-effort; the launch itself still proceeds
    try:
        # Worker shaping: workers run --no-interactive, where kiro-cli
        # approves only what the agent config's allowedTools carries. The
        # agent's ~50 @neptune-memory/<tool> grants (written by bin/setup,
        # preserved across app rewires since the removal-path fix) are the
        # default posture — scoped trust that keeps Floor 5 enforceable
        # (ProcedureUpdate withheld from unattended runners) and the shell
        # deniedCommands guardrails meaningful. supervisor_worker_options
        # can opt a deployment into "--trust-all-tools" (worker-install's
        # default and CI's flag) where grants are absent or wider trust is
        # wanted.
        worker_agent = str(cfg.get("supervisor_worker_agent") or "NeptuneMemory")
        worker_options = str(cfg.get("supervisor_worker_options") or "")
        argv = [venv_py, supervisor, "--ensure-running",
                "--worker-agent", worker_agent]
        if worker_options:
            argv.append(f"--worker-options={worker_options}")
        subprocess.Popen(  # noqa: S603 — argv list, explicit env, no shell
            argv,
            stdin=subprocess.DEVNULL,
            stdout=log_target,
            stderr=log_target,
            start_new_session=True,
            close_fds=True,
            cwd=repo,
            env=env,
        )
    except OSError as exc:
        log(f"supervisor: launch failed for {graph_id}: {exc}")
        return {"ok": False, "partition": partition, "detail": f"launch failed: {exc}"}
    finally:
        if log_fh is not None:
            log_fh.close()  # the child holds its own duplicated fd
    log(f"supervisor: ensure-running launched for {graph_id} (partition {partition})")
    return {"ok": True, "partition": partition,
            "detail": f"ensure-running launched for graph {graph_id}"}


def _read_lock_meta(lock_path: Path) -> dict:
    """The supervisor's binding metadata, or ``{}``.

    Prefers the sibling ``supervisor.meta`` (written atomically via
    ``os.replace`` — no torn-read window), falling back to the legacy
    bytes mirrored into the lock file itself. Read-only and non-acquiring —
    the flock is on the holder's fd, and reading takes nothing from it.
    """
    for path in (lock_path.parent / "supervisor.meta", lock_path):
        try:
            raw = path.read_text(encoding="utf-8", errors="replace").strip()
            if raw:
                meta = json.loads(raw)
                if isinstance(meta, dict):
                    return meta
        except (OSError, ValueError):
            continue
    return {}


def _ps_command(pid: int) -> str:
    """The command line of *pid* via ``ps -o command= -p`` — POSIX, so it is
    the same on BSD/macOS ``ps`` as on procps. "" when the pid is gone or
    ``ps`` is unavailable."""
    import subprocess

    try:
        r = subprocess.run(["ps", "-o", "command=", "-p", str(int(pid))],
                           capture_output=True, text=True, timeout=5)
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def _process_cmdline(pid: int, proc_root: str = "/proc", ps_command=None) -> str:
    """*pid*'s command line, or "" when it is not running.

    ``/proc/<pid>/cmdline`` where a procfs exists (Linux); otherwise — macOS,
    BSD — ``ps -o command=``. Without this branch every identity check on
    macOS read "not a supervisor", so ``stop_supervisor`` (graph change,
    uninstall, fresh install) never stopped anything there and leaked the
    process. ``proc_root`` is injectable so the /proc parse is testable
    against a fake layout; ``ps_command`` so the fallback is too.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return ""
    if os.path.isdir(proc_root):
        try:
            with open(os.path.join(proc_root, str(pid), "cmdline"), "rb") as fh:
                return fh.read().decode("utf-8", "replace")
        except OSError:
            return ""
    return (ps_command or _ps_command)(pid)


def _cmdline_is_supervisor(pid: int, proc_root: str = "/proc", ps_command=None) -> bool:
    """Does *pid* look like a live worker-supervisor? PID-recycling defense."""
    return "worker-supervisor" in _process_cmdline(pid, proc_root, ps_command)


def _cmdline_is_episode_index(pid: int, proc_root: str = "/proc", ps_command=None) -> bool:
    """Does *pid* look like a live episode-index daemon
    (``python -m neptune_memory.episode_index``)?"""
    return "neptune_memory.episode_index" in _process_cmdline(pid, proc_root, ps_command)


def episode_index_lock_path() -> str:
    """Where the daemon records its pid: ``<socket>.lock`` beside the socket
    (``neptune_memory.episode_index.__main__``). Mirrors the client's socket
    resolution so the app never imports the package it manages."""
    explicit = os.environ.get("NEPTUNE_MEMORY_EPISODE_INDEX_SOCK")
    if explicit:
        sock = explicit
    elif os.environ.get("XDG_RUNTIME_DIR"):
        sock = os.path.join(os.environ["XDG_RUNTIME_DIR"], "neptune-memory", "episode-index.sock")
    else:
        sock = os.path.join(os.path.expanduser("~"), ".local", "share", "neptune-memory",
                            "episode-index.sock")
    return sock + ".lock"


def stop_episode_index_daemon(*, lock_path: str | None = None, proc_root: str = "/proc",
                              ps_command=None, timeout_s: float = 3.0) -> dict:
    """Stop an UNSUPERVISED episode-index daemon (the no-systemd path).

    Where systemd is present the unit owns the process and ``systemctl
    disable --now`` stops it; on macOS and in containers ``bin/setup`` started
    it with ``Popen`` and nothing owns it. Reads the pid the daemon wrote into
    its lock file, verifies identity (PID-recycling defense), SIGTERMs, waits.
    Never raises. @returns ``{ok, stopped, pid?, detail}``.
    """
    import signal
    import time as _time

    path = lock_path or episode_index_lock_path()
    out: dict = {"ok": True, "stopped": False, "lock": path}
    try:
        pid = int(Path(path).read_text(encoding="utf-8").strip() or "0")
    except (OSError, ValueError):
        out["detail"] = "no daemon lock file — nothing to stop"
        return out
    if pid <= 1:
        out["detail"] = "no pid in the daemon lock — nothing to stop"
        return out
    out["pid"] = pid
    if not _cmdline_is_episode_index(pid, proc_root, ps_command):
        out["detail"] = f"pid {pid} is not a live episode-index daemon (exited, or recycled) — nothing to stop"
        return out
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        out["detail"] = f"pid {pid} exited before SIGTERM"
        return out
    except PermissionError as exc:
        out.update(ok=False, detail=f"could not signal pid {pid}: {exc}")
        return out
    deadline = _time.monotonic() + timeout_s
    while _time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            out.update(stopped=True, detail=f"episode-index daemon pid {pid} stopped")
            return out
        _time.sleep(0.1)
    out.update(ok=False, detail=f"episode-index daemon pid {pid} did not exit within {timeout_s:g}s")
    return out


def stop_supervisor(graph_id: str, endpoint: str = "", timeout_s: float = 3.0,
                    proc_root: str = "/proc") -> dict:
    """Stop the supervisor holding a graph's dispatch partition, best-effort.

    The missing half of the lifecycle the app owns: without it, clearing or
    changing ``graph_id`` leaks the old graph's supervisor forever — it keeps
    ticking against a graph the app no longer serves.

    Reads the partition's ``supervisor.lock`` JSON for the pid, verifies via
    ``/proc/<pid>/cmdline`` that the pid is still a worker-supervisor (PID
    recycling defense — SIGTERMing a recycled pid would kill an innocent
    process), SIGTERMs it, and waits briefly for death.

    Never raises. @returns ``{ok, stopped, partition, pid?, exited?, detail}`` —
    ``ok`` False only when a live supervisor was found and could not be
    stopped; "nothing to stop" is a success. ``exited`` is True only when the
    process was OBSERVED dead, which is what a same-partition restart needs:
    ``stopped`` alone also covers "signalled, still shutting down", and an
    ``--ensure-running`` launched then is a no-op against the held lock.
    """
    part = _dispatch_partition(graph_id, endpoint)
    out: dict = {"ok": True, "stopped": False, "partition": str(part)}
    meta = _read_lock_meta(part / "supervisor.lock")
    pid = meta.get("pid")
    if not isinstance(pid, int) or pid <= 1:
        out["detail"] = "no supervisor lock pid recorded — nothing to stop"
        return out
    out["pid"] = pid
    if not _cmdline_is_supervisor(pid, proc_root):
        out["detail"] = (f"pid {pid} is not a live worker-supervisor "
                         "(exited, or recycled) — nothing to stop")
        return out
    try:
        os.kill(pid, 15)  # SIGTERM
    except ProcessLookupError:
        out["detail"] = f"pid {pid} exited before the signal — nothing to stop"
        return out
    except OSError as exc:
        out["ok"] = False
        out["detail"] = f"could not signal pid {pid}: {exc}"
        return out
    deadline = time.time() + max(0.1, timeout_s)
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            out["stopped"] = True
            out["exited"] = True
            out["detail"] = f"supervisor pid {pid} stopped (partition {part})"
            log(f"supervisor: stopped pid {pid} on partition {part}")
            return out
        except OSError:
            break  # EPERM etc. — cannot observe it further
        time.sleep(0.1)
    # Signalled but not observed dead within the window. Report honestly:
    # SIGTERM was delivered, and the supervisor's own shutdown may still be
    # in flight — best-effort by contract, never an exception.
    out["stopped"] = True
    out["detail"] = (f"SIGTERM sent to supervisor pid {pid}; still shutting "
                     f"down after {timeout_s:.1f}s (partition {part})")
    log(f"supervisor: SIGTERM sent to pid {pid} on partition {part} (slow shutdown)")
    return out


#: Event → outcome bucket for the supervisor's JSONL log. The vocabulary is
#: bin/worker-supervisor's ``_log`` call sites: ``reconcile_done`` fires only
#: for graph status done; ``reconcile_stale`` carries the non-done
#: ``graph_status`` (blocked, backlog…); ``evict_blocked`` is the watchdog
#: force-marking a worker that died repeatedly; ``reap_crashed`` is a worker
#: process found dead; ``reconcile_kill`` accompanies failed/superseded.
_OUTCOME_WINDOW_S = 24 * 3600
_OUTCOME_LOG_TAIL_BYTES = 256 * 1024


def _recent_outcomes(partition: Path) -> dict:
    """Tally worker outcomes from the supervisor event log, last 24h.

    Reads the tail of the shared ``supervisor.jsonl`` (it lives beside the
    ``dispatch/`` base, one level above the partition). Entries carrying a
    ``partition`` field are filtered to this partition; older entries without
    one are counted best-effort. Never raises.
    """
    counts = {"done": 0, "blocked": 0, "failed": 0, "crashed": 0, "launched": 0}
    log_path = partition.parent.parent / "supervisor.jsonl"
    try:
        size = log_path.stat().st_size
        with open(log_path, "rb") as fh:
            if size > _OUTCOME_LOG_TAIL_BYTES:
                fh.seek(size - _OUTCOME_LOG_TAIL_BYTES)
                fh.readline()  # discard the partial line
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return counts
    cutoff = time.time() - _OUTCOME_WINDOW_S
    for line in lines:
        try:
            e = json.loads(line)
            # calendar.timegm treats the struct as UTC — time.mktime() -
            # time.timezone is DST-wrong for half the year (the correction
            # for a DST-local struct is altzone, not timezone).
            ts = calendar.timegm(time.strptime(e.get("ts", ""), "%Y-%m-%dT%H:%M:%SZ"))
        except (ValueError, TypeError, OverflowError):
            continue
        if ts < cutoff:
            continue
        part_field = e.get("partition")
        if part_field and part_field != partition.name:
            continue
        event = e.get("event", "")
        gs = str(e.get("graph_status", ""))
        if event == "launch":
            counts["launched"] += 1
        elif event == "reconcile_done":
            counts["done"] += 1
        elif event == "evict_blocked" or (event == "reconcile_stale" and gs.endswith("blocked")):
            counts["blocked"] += 1
        elif event == "reap_crashed":
            counts["crashed"] += 1
        elif event == "reconcile_kill" and gs.endswith("failed"):
            counts["failed"] += 1
        elif event in ("evict_unclaimable", "evict_soft"):
            counts["failed"] += 1
    return counts


def supervisor_status(graph_id: str, endpoint: str = "") -> dict:
    """Probe a graph's dispatch partition for supervisor health. Read-only.

    - ``running`` — decided by NON-ACQUIRING signals first: a heartbeat file
      touched within :data:`SUPERVISOR_HEARTBEAT_FRESH_S` means a supervisor
      ticked just now, and the flock probe is never attempted. Only when the
      heartbeat is stale or absent does this fall back to a non-blocking
      flock probe on ``supervisor.lock`` — the probe's LOCK_EX|LOCK_NB grab
      can STEAL the lock from a supervisor mid-startup (whose single-shot
      acquire then exits believing a peer runs), so it is the last resort,
      and the supervisor's own acquire retries for the same reason.
    - ``lock`` — the informational ``{pid, graph_id, endpoint, started}`` JSON
      the supervisor writes into the lock file (empty when absent/unreadable).
    - ``pending``/``active`` — queue depth from the partition's dirs.
    - ``heartbeat_age_s`` — seconds since the supervisor's last tick touched
      the partition's ``heartbeat`` file; None when it never has.
    - ``outcomes_24h`` — ``{done, blocked, failed, crashed, launched}`` tallied
      from the tail of the supervisor's event log. The queue dirs DRAIN on
      failure (the reaper cleans them as it marks the task failed in the
      graph), so counts alone render a morning of dead workers as a healthy
      "0 pending, 0 active" — the event log is where the bodies are.

    Never raises. @returns ``{partition, running, lock, pending, active,
        heartbeat_age_s, outcomes_24h}``
    """
    part = _dispatch_partition(graph_id, endpoint)
    status = {
        "partition": str(part),
        "running": False,
        "lock": {},
        "pending": 0,
        "active": 0,
        "heartbeat_age_s": None,
        "outcomes_24h": _recent_outcomes(part),
    }
    for key in ("pending", "active"):
        try:
            status[key] = len(os.listdir(part / key))
        except OSError:
            status[key] = 0
    try:
        status["heartbeat_age_s"] = max(0.0, time.time() - (part / "heartbeat").stat().st_mtime)
    except OSError:
        pass
    lock_path = part / "supervisor.lock"
    status["lock"] = _read_lock_meta(lock_path)
    hb = status["heartbeat_age_s"]
    if hb is not None and hb < SUPERVISOR_HEARTBEAT_FRESH_S:
        # A tick just happened — running, proven without touching the lock.
        status["running"] = True
        return status
    # Heartbeat stale or absent: fall back to the flock probe. Getting the
    # lock means nothing holds the partition; BlockingIOError means a holder.
    try:
        fd = os.open(str(lock_path), os.O_RDONLY)
    except OSError:
        fd = -1
    if fd >= 0:
        try:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # We got it — nothing holds the partition. Release at once.
                fcntl.flock(fd, fcntl.LOCK_UN)
            except BlockingIOError:
                status["running"] = True
        finally:
            os.close(fd)
    return status


# ── Restarting the supervisor after the app's Update code ──

#: How long a restart waits for the old supervisor's workers (the ``active/``
#: dir) to finish before it starts the new one.
SUPERVISOR_LEASE_S = 600.0
#: ``supervisor.meta`` as ``bin/worker-supervisor`` writes it at start. A
#: rewrite keeps what the running process advertises to other readers:
#: ``reexec`` (``neptune-memory update apply`` signals it rather than stopping
#: it during the app's drain) and ``backfill_v2`` (a supervisor that takes
#: backfill-v2 tasks says so).
_META_START_KEYS = ("pid", "graph_id", "endpoint", "started", "version", "head", "reexec", "backfill_v2")


def checkout_version(cfg: dict) -> str:
    """The checkout's ``[project] version``: what a supervisor it starts reports."""
    repo = checkout_root(cfg)
    try:
        text = Path(repo, "pyproject.toml").read_text(encoding="utf-8") if repo else ""
    except OSError:
        return ""
    m = re.search(r'(?ms)^\[project\]\s*$(?:(?!^\[).)*?^version\s*=\s*"([^"]+)"', text)
    return m.group(1) if m else ""


def checkout_head_of(cfg: dict) -> str:
    """The checkout's HEAD commit: what a supervisor it starts records as
    ``head``. "" when unknown. Never raises."""
    from .admin import checkout_head  # admin imports this package at load

    try:
        return checkout_head(checkout_root(cfg))
    except Exception:  # noqa: BLE001 — unknown, never stale for it
        return ""


def installed_head_of(cfg: dict) -> str:
    """The commit an update last installed into the checkout's venv (the
    stamp Update code and ``neptune-memory update apply`` write, which
    bin/worker-supervisor reads). "" when there is none. Never raises."""
    from .admin import INSTALLED_HEAD_STAMP  # admin imports this package at load

    repo = checkout_root(cfg)
    if not repo:
        return ""
    try:
        with open(os.path.join(repo, ".venv", INSTALLED_HEAD_STAMP), encoding="ascii") as f:
            return f.read(100).strip()
    except (OSError, ValueError):
        return ""


def _head_skew(cfg: dict, meta: dict) -> bool:
    """True when the running supervisor started on another commit than the
    one an update installed at the checkout's HEAD. Two commits of one release
    carry the same version, so the version check alone calls a supervisor
    left on old code after a pull current. A HEAD no update installed (a
    developer's commit, rebase or bisect in the checkout) is not skew: the
    supervisor's own watcher refuses those too, and restarting on each would
    leave no dispatcher for the drain.
    A supervisor that recorded no ``head`` (an older one, or a tree git cannot
    read) and an unreadable checkout HEAD are never skewed.

    The installed-head stamp (a file read) is checked before the checkout HEAD
    (a ``git rev-parse`` fork): skew needs ``installed == HEAD != have``, so no
    stamp, or a stamp equal to ``have`` (the usual healthy supervisor), is
    decided without forking git on every status poll."""
    have = str(meta.get("head") or "")
    if not have:
        return False
    installed = installed_head_of(cfg)
    if not installed or installed == have:
        return False
    return checkout_head_of(cfg) == installed


def _rewrite_meta_at_start(part: Path, meta: dict) -> bool:
    """``supervisor.meta`` in its start shape, ``started`` = now (os.replace)."""
    doc = {**meta, "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    tmp = ""
    try:  # a unique temp name: two requests are two gateway threads
        fd, tmp = tempfile.mkstemp(dir=str(part), prefix="supervisor.meta.")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps({k: doc[k] for k in _META_START_KEYS if k in doc},
                               separators=(",", ":")) + "\n")
        os.replace(tmp, part / "supervisor.meta")
        return True
    except OSError as exc:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)
        log(f"supervisor: meta rewrite failed ({type(exc).__name__})")
        return False


def _restore_meta(part: Path, prior: bytes | None) -> None:
    """Put ``supervisor.meta`` back as *prior* (None: remove it). Never raises."""
    path = part / "supervisor.meta"
    tmp = ""
    try:
        if prior is None:
            path.unlink(missing_ok=True)
            return
        fd, tmp = tempfile.mkstemp(dir=str(part), prefix="supervisor.meta.")
        with os.fdopen(fd, "wb") as f:
            f.write(prior)
        os.replace(tmp, path)
    except OSError as exc:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)
        log(f"supervisor: meta restore failed ({type(exc).__name__})")


def _relaunch_after_stop(graph_id: str, cfg: dict, part: Path, lease_s: float,
                         abort=None) -> dict:
    """Take the flock once the old supervisor frees it, hold it while ``active/``
    drains (<= ``lease_s``), RELEASE it, then start: ensure-running needs it free.

    ``abort``: called after the wait; a non-empty return is why nothing is
    started (the app was switched off meanwhile, say). The wait can last
    ``lease_s``, and a supervisor started after a disable would run until the
    next enable with nothing to reap it."""
    import fcntl

    deadline = time.monotonic() + max(0.0, lease_s)
    try:  # a thread body: nothing escapes it unlogged
        fd = os.open(str(part / "supervisor.lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            while time.monotonic() < deadline:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(0.5)
            while time.monotonic() < deadline and any((part / "active").glob("*")):
                time.sleep(1.0)
        finally:
            os.close(fd)  # releases the flock
        why = abort() if abort else ""
        if why:
            log(f"supervisor: relaunch for {graph_id} skipped: {why}")
            return {"ok": True, "detail": f"relaunch skipped: {why}"}
        return start_supervisor(graph_id, "", cfg)
    except Exception as exc:  # noqa: BLE001
        log(f"supervisor: relaunch for {graph_id} failed ({type(exc).__name__}: {exc})")
        return {"ok": False, "detail": type(exc).__name__}


def restart_supervisor_if_older(cfg: dict, force: bool = False, *,
                                lease_s: float = SUPERVISOR_LEASE_S, spawn=None,
                                abort=None) -> dict:
    """Restart the graph's supervisor when it runs another version than the
    checkout or started on another commit than the checkout's HEAD
    (:func:`_head_skew`); no holder is started. ``force`` (an app Update code
    that moved HEAD) skips both checks; an unknown checkout version never
    restarts. The
    meta is rewritten to its start shape BEFORE the SIGTERM or start, so a
    probe after this reads a fresh ``started``; the wait and the new start run
    on ``spawn`` (a thread), so running workers finish first (up to
    ``lease_s``) and nothing is killed, and ``abort`` (see
    ``_relaunch_after_stop``) can call the start off after the wait. Never
    raises. @returns ``{ok, action, detail}``."""
    graph_id = str(cfg.get("graph_id") or "")
    try:
        st = supervisor_status(graph_id) if graph_id else {}
        part = Path(st["partition"]) if st else None
        meta = _read_lock_meta(part / "supervisor.lock") if part else {}
        want = checkout_version(cfg)
        current = not want or (str(meta.get("version") or want) == want
                               and not _head_skew(cfg, meta))
        if not part or (not force and st.get("running") and current):
            return {"ok": bool(part), "action": "current" if part else "none",
                    "detail": "supervisor is current" if part else "no graph id"}
        try:
            prior = (part / "supervisor.meta").read_bytes()
        except OSError:
            prior = None   # none on disk (an older supervisor mirrors it into the lock)
        rewritten = _rewrite_meta_at_start(part, meta or {"graph_id": graph_id})
        if not st.get("running"):
            res = start_supervisor(graph_id, "", cfg)
            return {**res, "action": "relaunch" if force else "started", "rewritten": rewritten}
        stopped = stop_supervisor(graph_id, "", timeout_s=0.1)
        if isinstance(stopped, dict) and not stopped.get("ok", True):
            # It could not be signalled: it keeps running the code it has, and
            # a relaunch would only wait out the lease for a lock it never
            # gets. Say so, and put back the meta the probe reads, byte for
            # byte, or none when there was none.
            _restore_meta(part, prior)
            return {"ok": False, "action": "none", "refused": True, "rewritten": False,
                    "detail": str(stopped.get("detail") or "the running supervisor could not be signalled")}
        (spawn or (lambda fn: threading.Thread(target=fn, daemon=True).start()))(
            lambda: _relaunch_after_stop(graph_id, cfg, part, lease_s, abort))
        return {"ok": True, "action": "relaunch", "rewritten": rewritten, "requested": True,
                "detail": "relaunch requested"}
    except Exception as exc:  # noqa: BLE001 — a caller's helper never raises
        log(f"supervisor: restart for {graph_id} failed ({type(exc).__name__}: {exc})")
        return {"ok": False, "action": "none", "detail": type(exc).__name__}


#: Longest ``detail`` the aws_credentials row shows from an edition's answer.
CREDENTIALS_DETAIL_MAX = 500

# ── Backfill v2: the app restarts its own supervisor ──

#: A supervisor started this recently is still starting (its first heartbeat
#: can wait for the old workers' lease).
SUPERVISOR_STALE_S = 60.0 + SUPERVISOR_LEASE_S


def _meta_epoch(stamp) -> float | None:
    try:
        return float(calendar.timegm(time.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ")))
    except (ValueError, OverflowError):
        return None


def supervisor_cause(cfg: dict, *, now: float | None = None) -> str:
    """The background worker's state as a ``status --diagnose`` cause id, or
    ``starting``/``healthy``. Read-only; never raises."""
    graph = str(cfg.get("graph_id") or "")
    try:
        st = supervisor_status(graph) if graph else {}
        part = Path(st["partition"]) if st else None
        meta = _read_lock_meta(part / "supervisor.lock") if part else {}
        marker = (part / "auth-failed").stat().st_mtime if part and (
            part / "auth-failed").exists() else None
        creds = int(meta.get("cred_failures") or 0)
    except Exception as exc:  # noqa: BLE001 — a probe that cannot read sees no worker
        log(f"supervisor: cause probe failed ({type(exc).__name__}: {exc})")
        return "no-supervisor"
    now = time.time() if now is None else now
    started, hb = _meta_epoch(meta.get("started")), st.get("heartbeat_age_s")
    # A restart drops these fields and outdates the marker: the old failure is gone.
    if meta.get("exit_reason") == "auth" or creds >= 2 \
            or (st.get("running") and marker is not None and marker >= (started or 0)):
        return "supervisor-credentials"
    if started is not None and now - started < SUPERVISOR_STALE_S and (hb is None or now - hb < started):
        return "starting"  # (re)started and not ticked yet
    if not st.get("running"):
        return "no-supervisor"
    want = checkout_version(cfg)
    if want and str(meta.get("version") or "") != want:
        return "version-skew"
    if want and _head_skew(cfg, meta):
        return "version-skew"   # same version string, another commit
    return "supervisor-degraded" if hb is None or hb > SUPERVISOR_HEARTBEAT_WEDGED_S else "healthy"


def backfill_session_dir() -> str:
    """The cwd of the page's ``status --retry``: its session file (never env) names the app's own Session, sha256(app, host, data dir)."""
    base = data_dir() / "backfill-run"
    for d in (base, base / "neptune-memory-state"):
        if d.is_symlink():
            raise OSError(f"refusing a symlinked {d.name}")
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(d, 0o700)
    key = f"kirocrew-app:neptune-memory:{os.uname().nodename}:{data_dir()}"
    sid = "s-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:12] + "\n"
    fd = os.open(str(base / "neptune-memory-state" / "session-id"),
                 os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as f:
        f.write(sid)
    return str(base)


#: Seconds a ``neptune-memory-backfill`` call may take by default (``status``
#: prints its fast lines first, so a cut one still has an answer).
BACKFILL_TIMEOUT_S = 120
#: Most characters of a call's stdout kept by default: ``status``'s lines, where a
#: cut last line still leaves an answer. A JSON caller passes ``max_output``.
BACKFILL_OUTPUT_CHARS = 16000


def run_backfill(args: list, cfg: dict, *, cwd: str | None = None,
                 timeout: float = BACKFILL_TIMEOUT_S,
                 max_output: int = BACKFILL_OUTPUT_CHARS) -> dict:
    """``neptune-memory-backfill <args>``: fixed argv, no shell, the supervisor's
    explicit env, the app's config dir. Returns stdout, and from stderr (which
    has ids) only each step's state and outcome, without its id (``tasks``,
    :func:`backfill_task_lines`), and status's Retry offers (``retry``,
    :func:`backfill_retry_offers`). On a timeout, what was printed so far.
    ``max_output``: most characters of stdout kept (a JSON document cut short
    does not parse, so its caller raises it)."""
    exe = which_cli("neptune-memory-backfill")
    if not exe:
        return {"ok": False, "exit": None, "output": "",
                "error": "neptune-memory-backfill is not installed; run Update in Maintenance"}
    env = {**_supervisor_env(str(cfg.get("graph_id") or ""), "", cfg),
           "NM_KIROCREW_DATA_DIR": str(data_dir())}
    try:
        r = subprocess.run([exe, *map(str, args)], env=env, cwd=cwd,  # noqa: S603
                           stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=timeout, shell=False)
    except subprocess.TimeoutExpired as exc:
        # status prints its fast lines first (flushed), so what it wrote
        # before the timeout is the answer so far, not nothing.
        return {"ok": False, "exit": None, "output": _text_of(exc.stdout)[:max_output],
                "tasks": backfill_task_lines(_text_of(exc.stderr)),
                "retry": backfill_retry_offers(_text_of(exc.stderr)), "error": "TimeoutExpired"}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "exit": None, "output": "", "error": type(exc).__name__}
    return {"ok": True, "exit": r.returncode, "output": (r.stdout or "")[:max_output],
            "tasks": backfill_task_lines(r.stderr or ""),
            "retry": backfill_retry_offers(r.stderr or "")}


def _text_of(value) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value or ""


#: ``status``'s stderr line for each step of the run (``status.task_lines``):
#: ``[bf2-status] task <id> <role> <source>: <state>, attempt <n>, changed
#: <time>; outcome "<text>"``.
_TASK_LINE = re.compile(r"\A\[bf2-status\] task \S+ (\S+ \S+: .*)\Z")


def backfill_task_lines(stderr: str) -> list:
    """Each step of the run as ``status`` names it on stderr, without its
    graph id: ``<role> <source>: <state>, attempt <n>, changed <time>;
    outcome "<text>"`` (the work task's outcome, e.g. why it is blocked,
    which stdout gives only as the owner line). At most 20."""
    out = []
    for line in (stderr or "").splitlines():
        m = _TASK_LINE.match(line.strip())
        if m:
            out.append(m.group(1)[:600])
    return out[:20]


#: ``status``'s stderr line for each source the app may offer a Retry for
#: (``status.RETRY_OFFER``): the prefix, then one JSON object.
_OFFER_PREFIX = "[bf2-status] retry-offer "
#: The offer's fields the app keeps, each a string (``item`` may be absent).
_OFFER_FIELDS = ("source", "status", "cause", "outcome", "item", "reason")


def backfill_retry_offers(stderr: str) -> list:
    """status's Retry offers (``status.retry_offer``): one dict of string
    fields per source, at most 20, each capped at 400 characters. A line that
    is not a JSON object with a string ``source`` is dropped. The route checks
    each source against the project's own sources before showing it."""
    out = []
    for line in (stderr or "").splitlines():
        line = line.strip()
        if not line.startswith(_OFFER_PREFIX):
            continue
        try:
            doc = json.loads(line[len(_OFFER_PREFIX):])
        except ValueError:
            continue
        if not isinstance(doc, dict) or not isinstance(doc.get("source"), str):
            continue
        out.append({k: str(doc[k])[:400] for k in _OFFER_FIELDS
                    if isinstance(doc.get(k), str) and doc[k]})
    return out[:20]




def _credentials_check(cfg: dict) -> dict:
    """Doctor row: does the profile fetch credentials on demand?

    The edition answers it: ``host_tooling()["credentials_check"](cfg,
    root)`` returns ``{ok, detail}`` (T272). How it checks (a helper file,
    its state names) is the edition's; this app loads no helper. The check
    runs on the gateway's startup path, so the contract says it reads files
    only.

    A row that checked nothing has ``ok: None`` (neutral), not ``True``: the
    UI shows it grey, and it neither fails the doctor nor counts as missing
    (the sandbox row read as healthy). An edition check that raises, or
    answers anything but ``{ok: True|False|None, detail: str}``, is neutral
    too: a diagnosis never raises.
    """
    name = "aws_credentials"
    profile = str(cfg.get("aws_profile") or "")
    if not profile:
        return {"name": name, "ok": None, "detail": "not checked (no AWS profile configured)"}
    if _in_credential_sandbox():
        return {"name": name, "ok": None, "detail": "not checked inside the credential sandbox"}
    check = _tooling_or_public().get("credentials_check")
    if not callable(check):
        return {"name": name, "ok": None, "detail": "not checked (this edition has no credentials check)"}
    root = _checkout_root(cfg) or ""
    try:
        # A copy: the edition's check cannot change the app's settings.
        answer = check(dict(cfg), root)
    except Exception as exc:  # noqa: BLE001 -- a diagnosis must not raise
        return {"name": name, "ok": None, "detail": f"not checked ({type(exc).__name__}: {exc})"}
    if not (isinstance(answer, dict) and "ok" in answer and set(answer) <= {"ok", "detail"}
            and (answer["ok"] is None or type(answer["ok"]) is bool)
            and isinstance(answer.get("detail", ""), str)):
        return {"name": name, "ok": None,
                "detail": f"not checked (bad answer from the edition's credentials check: "
                          f"{type(answer).__name__})"}
    return {"name": name, "ok": answer["ok"], "detail": answer.get("detail", "")[:CREDENTIALS_DETAIL_MAX]}


#: Most transcripts the doctor's folder check reads per run. doctor() runs
#: on a UI poll, and each chat the dashboard never saw costs one file read.
_FOLDER_CHECK_MAX_READS = 50


def _folder_resolution_check(bindings: dict) -> dict:
    """Live chats whose folder is unknown while folder bindings exist.

    Such a chat skips every folder binding, so it is captured nowhere even
    when the chip on its folder says bound. Informational (``ok`` stays
    True): it is not an install fault, and a red row would mark the app not
    ready and make ``on_startup`` report the install incomplete.
    """
    name = "folder_resolution"
    if not bindings["folders"]:
        return {"name": name, "ok": True, "detail": "no folder bindings"}
    fmap = read_json(data_dir() / _SESSION_FOLDER_FILE, {})
    live = [k for k in session_map() if k.startswith("dashboard:")]
    unseen = [k for k in live if not _match_key(k, fmap.keys())]
    checked = unseen[:_FOLDER_CHECK_MAX_READS]
    unknown = [k for k in checked if transcript_folder(k) is None]
    capped = (f"; checked {len(checked)} of {len(unseen)} chats the dashboard never saw"
              if len(unseen) > len(checked) else "")
    if not unknown:
        return {"name": name, "ok": True,
                "detail": f"every live chat's folder is known ({len(live)} chats){capped}"}
    return {"name": name, "ok": True,
            "detail": (f"{len(unknown)} of {len(live)} live chats have an unknown "
                       "folder, so no folder binding applies to them "
                       f"(e.g. {unknown[0]}){capped}")}


def doctor(cfg: dict | None = None, *, control_center: bool = True) -> dict:
    """Probe every dependency the app needs and report per-check status.

    Pure diagnosis — no mutation, safe to call from a UI poll.

    @param control_center Append the ``control_center`` row (the checkout's
        ``neptune-memory doctor``). The control center itself passes False when
        it folds this doctor into its own, so the two never recurse.
    """
    cfg = cfg or load_config()
    checks: list[dict] = []
    # The remedy depends on how far the install got: no checkout → Fresh
    # install builds one; a checkout without launchers → Update code finishes.
    remedy = "run Update code in Maintenance" if _checkout_root(cfg) else "run Fresh install in Maintenance"
    for name in RUNTIME_LAUNCHERS:
        path = which_cli(name)
        checks.append(
            {
                "name": name,
                "ok": bool(path),
                "detail": path or f"not found in ~/.local/bin or PATH — {remedy}",
            }
        )
    checks.append(
        {
            "name": "graph_id",
            "ok": bool(cfg.get("graph_id")),
            "detail": str(cfg.get("graph_id") or "not configured"),
        }
    )
    checks.append(
        {
            "name": "aws_profile",
            "ok": bool(cfg.get("aws_profile")),
            "detail": str(cfg.get("aws_profile") or "not configured (env creds are scrubbed)"),
        }
    )
    checks.append(_credentials_check(cfg))
    checks.append(
        {
            "name": "checkout",
            "ok": bool(_checkout_root(cfg)),
            "detail": _checkout_root(cfg) or "no NeptuneMemory checkout found — run Fresh install in Maintenance",
        }
    )
    b = load_bindings()
    bound = len(b["folders"]) + len(b["sessions"])
    checks.append(
        {
            "name": "bindings",
            # Zero bindings is a legitimate state, not a fault: nothing is
            # captured until a scope is chosen, which is the intended default.
            "ok": True,
            "detail": (
                f"{len(b['folders'])} folder, {len(b['sessions'])} session"
                if bound
                else "none yet — pick a scope from the Memory scope chip in a chat"
            ),
        }
    )
    checks.append(_supervisor_check(cfg))
    checks.append(_folder_resolution_check(b))
    checks.append(_skill_drift_check(cfg))
    checks.append(_script_hooks_check())
    on_disk = nmcore_source_hash()
    checks.append({
        "name": "nmcore_current",
        "ok": not (on_disk and LOADED_SOURCE_HASH and on_disk != LOADED_SOURCE_HASH),
        "detail": (f"loaded {LOADED_SOURCE_HASH}" if on_disk == LOADED_SOURCE_HASH
                   else f"loaded {LOADED_SOURCE_HASH or '?'} != on disk {on_disk or '?'}: "
                        "nmcore changed since the app loaded; Re-wire, or "
                        "reinstall the app, so the gateway and the per-turn "
                        "hooks run the same code"),
    })
    if control_center:
        checks.append(_control_center_check(cfg))
    return {"ok": not doctor_failures({"checks": checks}), "checks": checks}


def doctor_failures(report: dict) -> list[str]:
    """Names of the doctor rows that failed. A neutral row (``ok: None``,
    nothing was checked) is not a failure."""
    return [c["name"] for c in report.get("checks", []) if c.get("ok") is False]


#: Bounds for the ``control_center`` row: the checkout's own doctor runs as a
#: child, and doctor() is a UI poll — a hung child must cost one bounded wait,
#: and a poll every few seconds must not spawn one each time.
CONTROL_CENTER_TIMEOUT_S = 20
CONTROL_CENTER_CACHE_S = 60
#: A failed row (timeout, no JSON, unrunnable launcher, error checks) is held
#: only this long: a transient failure must not pin ``ok: False`` on the
#: Status card for a full minute after the control center recovers.
CONTROL_CENTER_FAIL_CACHE_S = 5
#: ``launcher path -> (monotonic stamp, row)``; module-level, in-process only.
_CONTROL_CENTER_CACHE: dict = {}


def _control_center_check(cfg: dict) -> dict:
    """The checkout's ``neptune-memory doctor`` folded into one row. Never raises.

    ``--offline`` keeps it off the network and ``--no-kirocrew`` keeps it from
    calling back into this doctor (the control center's KiroCrew section is
    the one that would). A checkout older than the control center has no
    launcher; that is a legitimate state, not a fault.
    """
    try:
        root = checkout_root(cfg)
        launcher = os.path.join(root, "bin", "neptune-memory") if root else ""
        if not launcher or not os.path.isfile(launcher):
            return {"name": "control_center", "ok": True,
                    "detail": "control center not in this checkout (older NeptuneMemory)"}
        hit = _CONTROL_CENTER_CACHE.get(launcher)
        if hit:
            ttl = CONTROL_CENTER_CACHE_S if hit[1].get("ok") else CONTROL_CENTER_FAIL_CACHE_S
            if time.monotonic() - hit[0] < ttl:
                return dict(hit[1])
        row = _run_control_center_doctor(launcher)
        _CONTROL_CENTER_CACHE[launcher] = (time.monotonic(), row)
        return dict(row)
    except Exception as exc:  # noqa: BLE001 — diagnosis must not fail doctor()
        return {"name": "control_center", "ok": False,
                "detail": f"not checked — {type(exc).__name__}: {exc}"}


def _run_control_center_doctor(launcher: str) -> dict:
    try:
        proc = subprocess.run(  # noqa: S603 — argv list, checkout-local absolute path
            [launcher, "doctor", "--json", "--offline", "--no-kirocrew"],
            capture_output=True, text=True, timeout=CONTROL_CENTER_TIMEOUT_S, check=False,
            stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return {"name": "control_center", "ok": False,
                "detail": f"neptune-memory doctor timed out after {CONTROL_CENTER_TIMEOUT_S}s"}
    except (OSError, ValueError) as exc:
        return {"name": "control_center", "ok": False, "detail": f"cannot run {launcher}: {exc}"}
    try:
        doc = json.loads(proc.stdout or "")
    except ValueError:
        doc = None
    rows = doc.get("checks") if isinstance(doc, dict) else None
    if not isinstance(rows, list):
        return {"name": "control_center", "ok": False,
                "detail": f"neptune-memory doctor gave no JSON report (exit {proc.returncode})"}
    counts: dict = {}
    errors = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        status = str(r.get("status") or ("ok" if r.get("ok", True) else "error"))
        counts[status] = counts.get(status, 0) + 1
        if status == "error":
            errors.append(str(r.get("name") or "?"))
    detail = ", ".join(f"{counts[k]} {k}" for k in ("ok", "warn", "error", "skip") if counts.get(k))
    if errors:
        detail += " — " + ", ".join(errors[:3]) + (" …" if len(errors) > 3 else "")
    return {"name": "control_center", "ok": not errors,
            "detail": detail or "no checks reported"}


#: Where the app's skill dirs live inside a NeptuneMemory checkout.
CHECKOUT_APP_REL = Path("integrations") / "kirocrew"

_TEMPLATE_VERSION_RE = re.compile(r"^template_version:\s*(\S+)", re.MULTILINE)


def skill_source_root(cfg: dict, app_root: Path) -> Path:
    """The app root the skill links should point at.

    The checkout's ``integrations/kirocrew`` when it ships every skill dir
    (the app's own and the edition's, ``extensions.skill_dirs``), else
    ``app_root``. The installed NeptuneMemory package comes from the
    checkout (Update code pulls it and runs bin/setup there), so the SOPs and
    procedure templates the agents read must come from the same checkout —
    the App Store's copy of the app is only refreshed by a store Sync, and a
    stale copy once pinned template v3 while the package shipped v4.
    """
    from .extensions import skill_dirs  # noqa: PLC0415 — extensions imports this module

    root = checkout_root(cfg)
    if root:
        cand = Path(root) / CHECKOUT_APP_REL
        if all((cand / rel).is_dir() for rel in skill_dirs(cfg)):
            return cand
    return app_root


#: What a skill's agents actually read. Anything else in the tree (a macOS
#: .DS_Store, an editor swap file) must not read as drift.
_SKILL_CONTENT_SUFFIXES = (".md", ".json", ".yaml", ".yml")


def _tree_digest(path: Path) -> str:
    """sha256 over a skill tree's content files: relative paths and bytes."""
    h = hashlib.sha256()
    for f in sorted(p for p in path.rglob("*") if p.is_file()
                    and p.suffix in _SKILL_CONTENT_SUFFIXES
                    and not any(part.startswith(".") for part in p.relative_to(path).parts)):
        h.update(str(f.relative_to(path)).encode("utf-8") + b"\0")
        try:
            h.update(f.read_bytes())
        except OSError:
            h.update(b"<unreadable>")
        h.update(b"\0")
    return h.hexdigest()


def _template_version(skill_dir: Path) -> str:
    """The ``template_version:`` a skill's procedure template declares, or "?".

    The first one found in ``resources/procedures/*.md``, in name order: a
    skill that ships a procedure template names its version there. Any
    template, so the app names no template of its own.
    """
    try:
        templates = sorted((skill_dir / "resources" / "procedures").glob("*.md"))
    except OSError:
        return "?"
    for path in templates:
        try:
            m = _TEMPLATE_VERSION_RE.search(path.read_text(encoding="utf-8"))
        except OSError:
            continue
        if m:
            return m.group(1)
    return "?"


def _skill_drift_check(cfg: dict, crew_dir: Path | None = None) -> dict:
    """Do the skills agents load match the checkout the package came from?

    Pure diagnosis, never raises: doctor() is a UI poll, so a walk error
    (ELOOP on a symlink cycle, a permission error) degrades to a row. A
    missing checkout or link is not this row's failure — the checkout and
    launcher rows already report those.
    """
    try:
        return _skill_drift_check_inner(cfg, crew_dir)
    except Exception as exc:  # noqa: BLE001 — diagnosis must not fail doctor()
        return {"name": "skills_current", "ok": True,
                "detail": f"not checked — {type(exc).__name__}: {exc}"}


def _skill_drift_check_inner(cfg: dict, crew_dir: Path | None) -> dict:
    from .extensions import skill_dirs  # noqa: PLC0415

    root = checkout_root(cfg)
    if not root:
        return {"name": "skills_current", "ok": True,
                "detail": "not checked — no checkout"}
    skills_root = (crew_dir or kirocrew_config_dir()) / "skills"
    stale, fine = [], []
    for rel in skill_dirs(cfg):
        name = Path(rel).name
        ref = Path(root) / CHECKOUT_APP_REL / rel
        link = skills_root / name
        if not ref.is_dir() or not link.exists():
            continue
        loaded = link.resolve()
        if loaded == ref.resolve() or _tree_digest(loaded) == _tree_digest(ref):
            fine.append(name)
            continue
        stale.append(f"{name}: agents load {loaded} (template v{_template_version(loaded)}), "
                     f"the checkout ships template v{_template_version(ref)}")
    if stale:
        return {"name": "skills_current", "ok": False,
                "detail": ("; ".join(stale) + " — the loaded SOPs differ from the "
                           "installed package; run Update code in Maintenance to "
                           "re-link the skills to the checkout")}
    return {"name": "skills_current", "ok": True,
            "detail": ", ".join(fine) + " match the checkout" if fine else "not checked — no skill link"}


def _script_hooks_check() -> dict:
    """Our script hooks, counted per event: exactly one each.

    Two per event means a previous generation survived a swap (a crash
    between the creates and the deletes, or a failed delete), so the event
    fires twice. None registered at all is reported by the app's health on
    install, not here, so a disabled app is not a doctor failure.
    """
    try:
        from . import wiring  # noqa: PLC0415 — wiring imports this module
        counts = wiring.hook_counts()
        events = wiring.HOOK_EVENTS
    except Exception as exc:  # noqa: BLE001
        return {"name": "script_hooks", "ok": True, "detail": f"not checked ({exc})"}
    if counts is None:
        return {"name": "script_hooks", "ok": True, "detail": "hook store unreadable"}
    if not any(counts.get(e, 0) for e in events):
        return {"name": "script_hooks", "ok": True, "detail": "not registered"}
    wrong = {e: counts.get(e, 0) for e in events if counts.get(e, 0) != 1}
    detail = ", ".join(f"{e}={counts.get(e, 0)}" for e in events)
    if wrong:
        detail += " (expected 1 each; Re-wire replaces every one of ours)"
    return {"name": "script_hooks", "ok": not wrong, "detail": detail}


def _foreign_supervisor(own_partition: Path, proc_root: str = "/proc") -> dict:
    """A live supervisor bound to a DIFFERENT dispatch partition, or ``{}``.

    The mis-bound-supervisor incident detector that actually works: the old
    check compared the lock JSON's ``graph_id`` against the configured one
    *on the same partition* — unreachable, because the partition name and the
    lock metadata derive from the same environment. What CAN happen is a
    supervisor started with a leftover env binding a sibling partition
    (``dispatch/localhost_32769/`` instead of ``dispatch/g-…/``), so this
    scans the sibling directories for a live holder.

    Liveness is judged by non-acquiring signals only — a fresh heartbeat, or
    the lock JSON's pid being a live worker-supervisor — never a flock grab
    on a foreign partition.

    @returns ``{partition, graph_id, endpoint, pid}`` for the first live
        foreign holder found, else ``{}``
    """
    base = _dispatch_base()
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return {}
    for name in names:
        part = base / name
        if part == own_partition or not part.is_dir():
            continue
        meta = _read_lock_meta(part / "supervisor.lock")
        if not meta:
            continue
        alive = False
        try:
            hb_age = time.time() - (part / "heartbeat").stat().st_mtime
            alive = hb_age < SUPERVISOR_HEARTBEAT_FRESH_S
        except OSError:
            pass
        pid = meta.get("pid")
        if not alive and isinstance(pid, int) and pid > 1:
            alive = _cmdline_is_supervisor(pid, proc_root)
        if alive:
            return {
                "partition": str(part),
                "graph_id": str(meta.get("graph_id") or ""),
                "endpoint": str(meta.get("endpoint") or ""),
                "pid": pid,
            }
    return {}


def _launch_log_tail(partition: str, lines: int = 2) -> str:
    """The last few lines of the partition's ``launch.log``, or ``""``."""
    try:
        with open(os.path.join(partition, "launch.log"), "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 4096))
            text = fh.read().decode("utf-8", "replace")
    except OSError:
        return ""
    tail = [ln.strip() for ln in text.splitlines() if ln.strip()][-lines:]
    return " | ".join(tail)


def _supervisor_check(cfg: dict) -> dict:
    """The worker-supervisor row for doctor()'s check list.

    A supervisor holding a DIFFERENT dispatch partition while the configured
    graph's partition is empty is the mis-bound-supervisor incident and is
    ok:false with the foreign partition named. No graph configured is a
    legitimate fresh-install state: the supervisor simply arms later, so that
    reads ok:true. A held lock with a long-stale heartbeat is a wedged loop,
    not a healthy one.
    """
    gid = str(cfg.get("graph_id") or "")
    if not gid:
        return {"name": "worker supervisor", "ok": True,
                "detail": "not armed — arms when a graph is configured"}
    st = supervisor_status(gid)
    hb = st["heartbeat_age_s"]
    hb_txt = f"heartbeat {hb:.0f}s ago" if hb is not None else "no heartbeat yet"
    counts = f"{st['pending']} pending, {st['active']} active"
    oc = st.get("outcomes_24h") or {}
    bad = oc.get("blocked", 0) + oc.get("failed", 0) + oc.get("crashed", 0)
    if bad or oc.get("done"):
        # The queue dirs DRAIN on failure (the reaper cleans them as it marks
        # the task failed/blocked in the graph), so pending/active alone
        # render a morning of dead workers as a healthy "0 pending, 0
        # active". Say what actually became of the work.
        counts += (f"; last 24h: {oc.get('done', 0)} done, "
                   f"{oc.get('blocked', 0)} blocked, {oc.get('failed', 0)} failed"
                   + (f", {oc['crashed']} crashed" if oc.get("crashed") else ""))
    part = st["partition"]
    if st["running"]:
        if hb is not None and hb > SUPERVISOR_HEARTBEAT_WEDGED_S:
            return {"name": "worker supervisor", "ok": False,
                    "detail": (f"lock held but heartbeat stale — likely wedged: "
                               f"partition {part}, {hb_txt}, {counts}; "
                               "stop and re-save the graph setting to relaunch")}
        pid = (st["lock"] or {}).get("pid")
        who = f"pid {pid}" if pid else "lock held"
        if bad and not oc.get("done"):
            # Workers ran and NONE succeeded — the systemic signature (e.g.
            # every tool auto-rejected in headless mode). The supervisor
            # itself is alive, but the work plane is broken.
            return {"name": "worker supervisor", "ok": False,
                    "detail": (f"running ({who}) on partition {part} but every "
                               f"recent worker failed — {counts}, {hb_txt}; "
                               "inspect the newest ~/.local/share/neptune-memory/"
                               "runs/workers/<date>/<hour>/*/output.log for the reason")}
        return {"name": "worker supervisor", "ok": True,
                "detail": f"running ({who}) on partition {part} — {counts}, {hb_txt}"}
    # Not running on the configured partition. Before reporting a plain
    # outage, look for a supervisor bound ELSEWHERE — the incident class this
    # check exists for (a leftover test-container env redirected the
    # partition, so real sessions probe the real one and find nothing).
    foreign = _foreign_supervisor(Path(part))
    if foreign:
        where = foreign["endpoint"] or foreign["graph_id"] or "unknown binding"
        pid_txt = f" (pid {foreign['pid']})" if foreign.get("pid") else ""
        return {"name": "worker supervisor", "ok": False,
                "detail": (f"a supervisor is running but bound elsewhere: "
                           f"{foreign['partition']}, endpoint/graph {where}{pid_txt} "
                           f"— the configured graph {gid} has none on {part} "
                           f"({counts}, {hb_txt}); stop it and re-save the "
                           "graph setting to relaunch correctly")}
    detail = (f"not running on partition {part} — {counts}, {hb_txt}; "
              "re-save the graph setting to relaunch it")
    tail = _launch_log_tail(part)
    if tail:
        detail += f"; last launch output: {tail}"
    return {"name": "worker supervisor", "ok": False, "detail": detail}


if __name__ == "__main__":  # pragma: no cover — manual probe
    json.dump(doctor(), sys.stdout, indent=2)
    sys.stdout.write("\n")

# ============================================================================
# Host sidecars — what bin/setup starts outside the checkout, torn down on uninstall
# ============================================================================

EPISODE_INDEX_UNIT = "neptune-memory-episode-index.service"
LAUNCHER_NAMES = (
    "neptune-memory-mcp",
    "neptune-memory-capture",
    "neptune-memory-context",
    "neptune-memory-bootstrap",
    "neptune-memory-project",
    "neptune-memory-backfill",
    "neptune-memory-fetch",
)


def teardown_host_sidecars(cfg: dict | None = None, *, launchers_dir: str | None = None,
                           systemd_user_dir: str | None = None, run=None) -> dict:
    """Stop and remove the host-level sidecars ``bin/setup`` leaves behind.

    The Maintenance pipeline runs ``bin/setup``, which starts a worker
    supervisor on the graph's dispatch partition, installs and enables the
    episode-index ``systemd --user`` unit, and links the launchers into
    ``~/.local/bin``. ``unwire`` reported the host plane and left it alone —
    so an uninstall, or a fresh install into a new path, left the OLD
    checkout's supervisor ticking and the OLD unit pointing at a venv that
    may no longer exist.

    Best-effort and idempotent: each part is attempted independently and
    reported; nothing here raises. Only symlinks are removed for the
    launchers (a user's own binary of that name is not ours).

    @returns ``{supervisor, daemon, unit, launchers_removed, ok}``
    """
    import shutil
    import subprocess

    cfg = cfg or load_config()
    run = run or (lambda argv: subprocess.run(argv, capture_output=True, text=True, timeout=30))
    out: dict = {"ok": True}

    # 1. supervisor — via the PID-recycling-safe stopper the graph-change path uses
    gid = str(cfg.get("graph_id") or "")
    if gid:
        out["supervisor"] = stop_supervisor(gid)
        if not out["supervisor"].get("ok", True):
            out["ok"] = False
    else:
        out["supervisor"] = {"ok": True, "stopped": False, "detail": "no graph_id — nothing to stop"}

    # 2. episode-index daemon. Under systemd the unit owns it and disable --now
    # stops it; where bin/setup fell back to an unsupervised Popen (macOS,
    # containers) nothing owns it — stop it by the pid in its lock file. Both
    # are attempted; each is a no-op where it does not apply.
    out["daemon"] = stop_episode_index_daemon()
    if not out["daemon"].get("ok", True):
        out["ok"] = False
    unit_dir = Path(systemd_user_dir or os.path.expanduser("~/.config/systemd/user"))
    unit_file = unit_dir / EPISODE_INDEX_UNIT
    unit: dict = {"removed": False}
    if shutil.which("systemctl"):
        try:
            r = run(["systemctl", "--user", "disable", "--now", EPISODE_INDEX_UNIT])
            unit["disabled"] = r.returncode == 0
            run(["systemctl", "--user", "reset-failed", EPISODE_INDEX_UNIT])
        except Exception as exc:  # noqa: BLE001 — teardown reports, never raises
            unit["detail"] = f"systemctl: {exc}"
    try:
        if unit_file.exists() or unit_file.is_symlink():
            unit_file.unlink()
            unit["removed"] = True
    except OSError as exc:
        unit["detail"] = f"unit file: {exc}"
        out["ok"] = False
    if unit.get("removed") and shutil.which("systemctl"):
        # subprocess.TimeoutExpired is a SubprocessError, NOT an OSError — the
        # "never raises" contract needs the broad guard here too.
        try:
            run(["systemctl", "--user", "daemon-reload"])
        except Exception as exc:  # noqa: BLE001 — teardown reports, never raises
            unit["detail"] = f"daemon-reload: {exc}"
    out["unit"] = unit

    # 3. launchers — symlinks only
    ldir = Path(launchers_dir or os.path.expanduser("~/.local/bin"))
    removed = []
    for name in LAUNCHER_NAMES:
        link = ldir / name
        if link.is_symlink():
            try:
                link.unlink()
                removed.append(name)
            except OSError as exc:
                out["ok"] = False
                out.setdefault("errors", []).append(f"{name}: {exc}")
    out["launchers_removed"] = removed
    log(f"teardown_host_sidecars: {out}")
    return out

