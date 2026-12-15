# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""NeptuneMemory local configuration (~/.neptune-memory/config.yaml).

Created by bin/setup with defaults. Existing values are never overwritten.
New keys are added with defaults on setup re-run (additive migration).

Policy — defaults vs. errors:
  * No file, an empty file, a missing section or a missing key: the default.
    That is the additive migration bin/setup relies on.
  * Anything PRESENT must be valid: a file that does not parse, is not a
    mapping, is a symlink or cannot be read; a section that is not a
    mapping; a key that is blank, the wrong type or not an allowed value —
    each raises ConfigError naming the file/key. Nothing falls back to
    defaults silently, so a typo can never run a different backend.
  * Unknown keys are ignored (forward compatibility).
  Consumers: worker-supervisor refuses to start (exit 2), worker-loop fails
  the task, bin/setup reports the error and does not rewrite the file.

Usage:
    from neptune_memory.config import load_config, ensure_defaults

    config = load_config()                    # read current config
    max_w = config["supervisor"]["max_workers"]

    changed = ensure_defaults(config)         # add missing keys with defaults
    if changed:
        save_config(config)
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

CONFIG_DIR = Path(os.environ.get("NEPTUNE_MEMORY_HOME", Path.home() / ".neptune-memory"))
CONFIG_PATH = CONFIG_DIR / "config.yaml"

_HEADER = """\
# NeptuneMemory configuration
# Created by bin/setup. Edit freely — setup will not overwrite existing values.
# New keys are added with defaults when setup runs.
"""

# Anonymous-worker backends. bin/worker-loop and
# bin/worker-supervisor import this; it is the one list.
WORKER_BACKENDS = ("kiro", "kiro-v2", "kiro-v3", "strands")
# kiro-cli engine for launches of a named agent by parked dispatch (design G8:
# never left to kiro's default). A resume cannot cross engines,
# so this must match the engine the fleet's agents run.
AGENT_ENGINES = ("v2", "v3")

# Schema: section → key → default value
_DEFAULTS: dict[str, dict[str, Any]] = {
    "supervisor": {
        "max_workers": 4,
        "worker_agent": "NeptuneMemory",
        "worker_options": "--trust-all-tools",
        "worker_command": "kiro",   # one of WORKER_BACKENDS
        "named_agent_engine": "v2",  # one of AGENT_ENGINES (parked dispatch; must match the agents' engine — set v3 on V3 hosts)
    },
    "kiro": {
        # kiro-cli's built-in memory duplicates NeptuneMemory and injects its
        # own memories into every prompt. When true, bin/setup sets kiro-cli's
        # global memory.mode=disabled if (and only if) it is unset.
        "disable_builtin_memory": True,
    },
}

# Defaults applied when a key is absent but NEVER written to config.yaml by
# ensure_defaults(). bin/setup writes published defaults and never
# overwrites them, so a published `enabled: false` would pin every install
# to false forever. Keeping feature gates here lets a release flip the
# default; an operator who sets the key explicitly keeps their choice.
#
# MCA and output steering are experiments (mca-epoch2-deployment-design.md
# §9.1): every key is unpublished, so nothing is frozen into installs while
# we learn. Other MCA numbers are code constants (§9.3).
# Every known critic (what mca.critics may name). formal_spec is the F critic
# (unchanged in this release; the Models merge is a later change).
MCA_CRITICS = ("domain_expert", "formal_spec", "ibis_connections")
MCA_DEFAULT_CRITICS = ("domain_expert", "formal_spec", "ibis_connections")

_UNPUBLISHED_DEFAULTS: dict[str, dict[str, Any]] = {
    "mca": {"enabled": False, "critics": list(MCA_DEFAULT_CRITICS)},
    "output_steering": {"enabled": False},
}


class ConfigError(ValueError):
    """config.yaml is present but invalid. The message names the problem."""


def _positive_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 1


def _nonempty_str(v: Any) -> bool:
    return isinstance(v, str) and v.strip() != ""


def _bool(v: Any) -> bool:
    return isinstance(v, bool)


def _critic_list(v: Any) -> bool:
    """A list of known critic names, no duplicates (empty = run none)."""
    return (isinstance(v, list) and all(isinstance(c, str) for c in v)
            and set(v) <= set(MCA_CRITICS) and len(set(v)) == len(v))


# key -> (check, what the value must be). worker_options may be "" (no
# options) but not blank/None.
_RULES: dict[str, dict[str, tuple]] = {
    "supervisor": {
        "max_workers": (_positive_int, "an integer >= 1"),
        "worker_agent": (_nonempty_str, "a non-empty string"),
        "worker_options": (lambda v: isinstance(v, str), "a string"),
        "worker_command": (lambda v: v in WORKER_BACKENDS,
                           "one of " + ", ".join(WORKER_BACKENDS)),
        "named_agent_engine": (lambda v: v in AGENT_ENGINES,
                               "one of " + ", ".join(AGENT_ENGINES)),
    },
    "mca": {
        "enabled": (_bool, "true or false"),
        "critics": (_critic_list, "a list drawn from " + ", ".join(MCA_CRITICS)),
    },
    "output_steering": {
        "enabled": (_bool, "true or false"),
    },
    "kiro": {
        "disable_builtin_memory": (lambda v: isinstance(v, bool), "true or false"),
    },
}


def load_config() -> dict[str, Any]:
    """Load config.yaml.

    Returns {} when the file does not exist or holds no settings (empty or
    comments only). Raises ConfigError when it exists but cannot be used.
    """
    if not os.path.lexists(CONFIG_PATH):
        return {}
    try:
        fd = os.open(str(CONFIG_PATH), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as e:
        import errno
        hint = "; a symlink is refused" if e.errno == errno.ELOOP else ""
        raise ConfigError(f"{CONFIG_PATH}: cannot open ({e.strerror or e}){hint}") from e
    import stat as _stat
    try:
        regular = _stat.S_ISREG(os.fstat(fd).st_mode)
    except OSError as e:
        os.close(fd)
        raise ConfigError(f"{CONFIG_PATH}: cannot read ({e})") from e
    if not regular:
        os.close(fd)
        raise ConfigError(f"{CONFIG_PATH}: not a regular file")
    try:
        with os.fdopen(fd, "r") as f:   # owns and closes fd from here on
            data = yaml.safe_load(f)
    except OSError as e:
        raise ConfigError(f"{CONFIG_PATH}: cannot read ({e})") from e
    except (yaml.YAMLError, UnicodeDecodeError) as e:
        raise ConfigError(f"{CONFIG_PATH}: not valid YAML: {e}") from e
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{CONFIG_PATH}: top level must be a mapping, "
                          f"got {type(data).__name__}")
    return data


def validate_config(config: dict[str, Any]) -> None:
    """Raise ConfigError for any present-but-invalid section or key."""
    for section, rules in _RULES.items():
        if section not in config:
            continue
        sec = config[section]
        if sec is None:
            raise ConfigError(f"{CONFIG_PATH}: '{section}:' is blank — "
                              "remove it or give it keys")
        if not isinstance(sec, dict):
            raise ConfigError(f"{CONFIG_PATH}: '{section}' must be a mapping, "
                              f"got {type(sec).__name__}")
        for key, (ok, want) in rules.items():
            if key not in sec:
                continue
            val = sec[key]
            if val is None:
                raise ConfigError(f"{CONFIG_PATH}: {section}.{key} is blank — "
                                  f"remove the line for the default or set {want}")
            if not ok(val):
                raise ConfigError(f"{CONFIG_PATH}: {section}.{key}={val!r} must be {want}")


def save_config(config: dict[str, Any]) -> None:
    """Write config.yaml with header. Creates directory if needed. Mode 0600."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    CONFIG_DIR.chmod(0o700)  # enforce even if pre-existing
    tmp = CONFIG_PATH.with_suffix(".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(_HEADER)
            yaml.dump(config, f, default_flow_style=False, sort_keys=False)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    tmp.rename(CONFIG_PATH)


def ensure_defaults(config: dict[str, Any]) -> bool:
    """Add missing sections/keys with defaults. Never overwrites a present
    value — call validate_config() first; a present-but-invalid section is
    an error, not something to replace. Returns True if changed."""
    changed = False
    for section, keys in _DEFAULTS.items():
        if section not in config:
            config[section] = {}
            changed = True
        if not isinstance(config[section], dict):
            raise ConfigError(f"{CONFIG_PATH}: '{section}' must be a mapping")
        for key, default in keys.items():
            if key not in config[section]:
                config[section][key] = default
                changed = True
    return changed


def get_supervisor_config() -> dict[str, Any]:
    """Supervisor section, validated, with defaults for missing keys.
    Raises ConfigError if config.yaml is present but invalid."""
    config = load_config()
    validate_config(config)
    ensure_defaults(config)
    return config["supervisor"]


def _get_section(section: str) -> dict[str, Any]:
    """Validated section: unpublished defaults < published defaults < file.
    Raises ConfigError if config.yaml is present but invalid."""
    config = load_config()
    validate_config(config)
    ensure_defaults(config)
    merged = dict(_UNPUBLISHED_DEFAULTS.get(section, {}))
    merged.update(config.get(section) or {})
    return merged


def get_mca_config() -> dict[str, Any]:
    """MCA section. `enabled` defaults to False (unpublished)."""
    return _get_section("mca")


def get_output_steering_config() -> dict[str, Any]:
    """Output-matched steering section. `enabled` defaults to False
    (unpublished)."""
    return _get_section("output_steering")
