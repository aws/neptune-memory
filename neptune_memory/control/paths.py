# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Where things live: the checkout, its venv, and the control center's state.

Every location is computed at CALL time from the environment, never cached at
import, so tests (and users) can redirect ``HOME``,
``NEPTUNE_MEMORY_CONTROL_DIR`` or ``XDG_STATE_HOME`` for one process.

``NEPTUNE_MEMORY_HOME`` is deliberately NOT used for the control center's own
files: it already means two different things (the ``config.yaml`` dir in
``neptune_memory/config.py`` and the install root in the ``bin/neptune-memory-*``
launchers), and a third meaning would let one override break the others.

@module neptune_memory.control.paths
"""

from __future__ import annotations

import os
from pathlib import Path

#: The marker that makes a directory a NeptuneMemory checkout — the same marker
#: ``nmcore.checkout_root`` uses.
CHECKOUT_MARKER = ("bin", "setup")

#: The control center's launcher, relative to the checkout.
LAUNCHER_REL = ("bin", "neptune-memory")

#: Environment override for the control directory (tests, multi-user setups).
CONTROL_DIR_ENV = "NEPTUNE_MEMORY_CONTROL_DIR"


#: Values of an opt-out variable (``NEPTUNE_MEMORY_NO_AUTO_BIND``,
#: ``NEPTUNE_MEMORY_NO_AUTO_UPDATE``) that do NOT opt out, compared
#: case-insensitively after stripping whitespace. Unset counts as not set.
OPT_OUT_FALSE = ("", "0", "false", "no", "off")


def opted_out(name: str, environ=None) -> bool:
    """Whether the opt-out variable *name* is set to opt out.

    One rule for every opt-out: unset, empty, ``0``,
    ``false``, ``no`` and ``off`` do not opt out; ``1``, ``true``, ``yes``,
    ``on`` and any other value do (someone set it, so honour it).
    """
    value = (os.environ if environ is None else environ).get(name, "")
    return str(value).strip().lower() not in OPT_OUT_FALSE


def home() -> Path:
    """The user's home, honoring ``HOME``."""
    return Path(os.path.expanduser("~"))


def control_dir() -> Path:
    """The control center's directory (``control.json``, backups).

    Defaults to ``~/.neptune-memory`` — beside ``config.yaml`` and the endpoint
    cache — unless ``NEPTUNE_MEMORY_CONTROL_DIR`` names another one.
    """
    env = os.environ.get(CONTROL_DIR_ENV, "").strip()
    return Path(env) if env else home() / ".neptune-memory"


def control_file() -> Path:
    """The graph registry + harness/binding records."""
    return control_dir() / "control.json"


def backups_dir() -> Path:
    """Where edited harness config files are backed up before a change."""
    return control_dir() / "backups"


def config_yaml() -> Path:
    """The package's ``config.yaml`` — ``neptune_memory/config.py``'s own rule."""
    env = os.environ.get("NEPTUNE_MEMORY_HOME", "").strip()
    return (Path(env) if env else home() / ".neptune-memory") / "config.yaml"


def state_dir() -> Path:
    """Runtime state: daemon lock/pid/snapshot, RMW locks, logs."""
    env = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(env) if env else home() / ".local" / "state"
    return base / "neptune-memory" / "control"


def log_dir() -> Path:
    """Control-center logs (launch.log, daemon.log, ...)."""
    return state_dir() / "logs"


def data_dir() -> Path:
    """The package's shared data root (dispatch, episodes, telemetry, ...)."""
    return home() / ".local" / "share" / "neptune-memory"


def dispatch_base() -> Path:
    """Root of every supervisor dispatch partition (``dispatch._dispatch_root``)."""
    return data_dir() / "dispatch"


def local_bin() -> Path:
    """Where ``bin/install-launchers`` puts bare-name launchers by default."""
    return home() / ".local" / "bin"


def is_checkout(path: Path) -> bool:
    """Does *path* carry the checkout marker and the package dir?"""
    try:
        return path.joinpath(*CHECKOUT_MARKER).is_file() and (path / "neptune_memory").is_dir()
    except OSError:
        return False


def checkout_root() -> Path | None:
    """The checkout this code runs from, or ``None``.

    Derived from this file's own resolved location
    (``<root>/neptune_memory/control/paths.py``) — never from an environment
    variable — so the CLI always manages the checkout it was launched from, and
    nothing a stranger can set chooses which code runs. ``None`` means a
    non-editable install (site-packages): update and harness install then have
    no checkout to manage.
    """
    root = Path(__file__).resolve().parents[2]
    return root if is_checkout(root) else None


def venv_python(root: Path | None) -> Path | None:
    """The checkout's venv interpreter, if it exists and is executable."""
    if root is None:
        return None
    py = root / ".venv" / "bin" / "python3"
    return py if py.exists() and os.access(py, os.X_OK) else None


def launcher(root: Path | None) -> Path | None:
    """``<root>/bin/neptune-memory`` — the absolute command harnesses register."""
    if root is None:
        return None
    path = root.joinpath(*LAUNCHER_REL)
    return path if path.is_file() else None
