# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Isolation for every test in this suite — ``HOME`` included.

A convention did not hold. ``test_kirocrew_app.py``'s ``_run`` helper handed a
hook subprocess ``{**os.environ}``, and ``wiring._kiro_agents_dir()`` reads
``HOME``, so one pytest tmpdir was written into 17 real files in
``~/.kiro/agents`` and no KiroCrew-managed agent could start the NeptuneMemory
MCP server for three days. Isolating ``KIROCREW_HOME`` would not have stopped
it — ``HOME`` is the variable that decides.

So this is a fixture rather than a rule in a docstring, and it is autouse so it
also covers the test nobody reviewed. Two guards back it up, because the failure
mode is silent by construction:

* an in-process guard on the app's write primitives, which refuses a path under
  the real ``~/.kiro`` / ``~/.aws`` and names it at the call site;
* a post-test scan of the files this app writes outside its own tree, which
  catches what a **subprocess** did — the half no monkeypatch can reach.

@module test.conftest
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

APP_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_ROOT))


#: Env vars that identify the Fargate CI image. ``NM_SHARD_ID`` is exported by
#: ``ci/fargate/run-shard.py`` for every shard; ``NM_GIT_SHA`` is baked into the
#: image by ``docker/build-nm-test-image.sh`` (so ``make ci`` INSIDE the image
#: is covered too). Neither is set on a dev host, where the suite must run.
CI_IMAGE_MARKERS = ("NM_SHARD_ID", "NM_GIT_SHA")
FORCE_VAR = "NM_KIROCREW_SUITE_FORCE"


def ci_image_reason(environ=None) -> str:
    """Why this suite is skipped here, or "" to run it.

    The KiroCrew app suite exercises a gateway-shaped host: git, a python >= 3.10
    on PATH, ~/.local/bin launchers, a kiro_crew interpreter, permission bits
    that mean something. The CI image (python:3.12-slim, root, none of those)
    is not that host, and the suite failed there one container-sensitive test at
    a time — each fixed after the fact, none preventing the next. It is exercised
    on every dev host that runs it; in the image it is skipped WHOLESALE and
    visibly (every item reported as skipped with this reason), never run
    partially. ``NM_KIROCREW_SUITE_FORCE=1`` runs it anyway.
    """
    env = os.environ if environ is None else environ
    if env.get(FORCE_VAR) == "1":
        return ""
    for var in CI_IMAGE_MARKERS:
        if env.get(var):
            return f"KiroCrew app suite does not run in the Fargate CI image ({var} is set; {FORCE_VAR}=1 overrides)"
    return ""


def pytest_collection_modifyitems(config, items):
    reason = ci_image_reason()
    if not reason:
        return
    marker = pytest.mark.skip(reason=reason)
    for item in items:
        item.add_marker(marker)


def pytest_configure(config):
    """Register this suite's custom marks — an unregistered mark warns on every run."""
    config.addinivalue_line("markers", "slow: long-running end-to-end test")


import nmcore  # noqa: E402
from nmcore import ledger, wiring  # noqa: E402

#: Resolved at import, before any fixture can move ``HOME``. Resolved because
#: ``~`` is a symlink on this host (``/home/<user>`` -> ``/local/home/<user>``),
#: and a guard comparing unresolved paths misses every write that arrives by the
#: other name.
REAL_HOME = Path(os.path.realpath(os.environ.get("HOME") or Path.home()))

#: No test may write under these, by any route.
_GUARDED_ROOTS = (REAL_HOME / ".kiro", REAL_HOME / ".aws")

#: Everything this app writes outside its own directory — the exact blast radius
#: of the leak. Globbed under the real home and scanned after every test.
_BLAST_RADIUS = (
    # Also the only guard over ``bin/nm-repair-agent-mcp``: it rewrites these
    # with its own ``os.open``, so it reaches no primitive a fixture can patch.
    ".kiro/agents/*.json",
    ".kiro/crew/hooks.json",
    ".kiro/crew/mcp.json",
    ".kiro/crew/apps/neptune-memory/data/*.json",
    ".kiro/crew/apps/neptune-memory/data/ledger/*.json",
    # Nothing writes this any more — the receipt store went with the write-back
    # routes. Kept as a tripwire: a re-added run store would append to it
    # directly rather than through ``write_json``, so the scan is the only guard
    # that could ever see it.
    ".kiro/crew/apps/neptune-memory/data/runs.jsonl",
    ".kiro/settings/mcp.json",
    ".kiro/steering/neptune-memory/*.md",
)


def _isolated_env(root: Path) -> dict:
    """Every variable that can turn a relative-to-the-user path into a real one.

    ``NM_KIROCREW_DATA_DIR`` is deliberately absent: several tests assert how it
    resolves, and with ``KIROCREW_HOME`` pinned here its fallback is already
    inside the tmp tree.
    """
    return {
        "HOME": str(root),
        "KIROCREW_HOME": str(root / ".kiro" / "crew"),
        "XDG_CONFIG_HOME": str(root / ".config"),
        "XDG_CACHE_HOME": str(root / ".cache"),
        "XDG_DATA_HOME": str(root / ".local" / "share"),
        "XDG_STATE_HOME": str(root / ".local" / "state"),
        "XDG_RUNTIME_DIR": str(root / "run"),
        "AWS_CONFIG_FILE": str(root / ".aws" / "config"),
        "AWS_SHARED_CREDENTIALS_FILE": str(root / ".aws" / "credentials"),
    }


def _inside(child: str, parent: Path) -> bool:
    """Is ``child`` ``parent`` or below it, after resolving both?"""
    c = os.path.realpath(str(child))
    p = os.path.realpath(str(parent))
    return c == p or c.startswith(p + os.sep)


def _guarded_root_of(path: object) -> str:
    """The guarded root ``path`` falls under, or ``""``."""
    for root in _GUARDED_ROOTS:
        if _inside(str(path), root):
            return str(root)
    return ""


def _refuse_real_home(write):
    """Wrap a write primitive so a real-home destination fails at the call site."""

    def guarded(path, *args, **kwargs):
        root = _guarded_root_of(path)
        if root:
            raise AssertionError(
                f"refused to write {path}: it is under the real {root}. Pin HOME "
                "and KIROCREW_HOME to tmp_path — this suite's autouse fixture "
                "does it for the test process, a subprocess needs them in the "
                "env it is spawned with."
            )
        return write(path, *args, **kwargs)

    return guarded


def _stat_map(root: Path = REAL_HOME) -> dict:
    """``{path: (mtime_ns, size)}`` for the blast radius under ``root``.

    ``root`` is a parameter so the guard itself is testable against a fabricated
    home instead of the one it exists to protect.
    """
    out = {}
    for pattern in _BLAST_RADIUS:
        for path in root.glob(pattern):
            try:
                st = path.stat()
            except OSError:
                continue
            out[path] = (st.st_mtime_ns, st.st_size)
    return out


def _rescan(state: dict, needles: tuple, root: Path = REAL_HOME) -> list:
    """Report blast-radius files that changed and now name a test path.

    Content, not mere change: the live gateway rewrites ``hooks.json`` on every
    turn, and a guard that fails on someone else's write gets switched off.
    ``state`` rolls forward so each external write is read once, not once per
    test, and so a leak is reported against the test that caused it.
    """
    hits = []
    for path, sig in _stat_map(root).items():
        if state.get(path) == sig:
            continue
        state[path] = sig
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for needle in needles:
            if needle in text:
                hits.append(f"{path} now names {needle}")
                break
    return hits


@pytest.fixture(scope="session")
def _real_home_state() -> dict:
    """Baseline for the post-test scan, rolled forward as the run proceeds."""
    return _stat_map()


@pytest.fixture(autouse=True)
def isolate_home(tmp_path, monkeypatch, _real_home_state):
    """Pin every user-rooted path under ``tmp_path``, then prove nothing escaped.

    @returns The isolated ``HOME``, for tests that want to populate it
    """
    root = Path(os.path.realpath(tmp_path)) / "nm-home"
    (root / ".aws").mkdir(parents=True, exist_ok=True)
    for key, value in _isolated_env(root).items():
        monkeypatch.setenv(key, value)
    # The gateway exports NM_KIROCREW_DATA_DIR to every child it spawns, and it
    # outranks KIROCREW_HOME in kirocrew_config_dir(). Inherited, it points the
    # suite at the real ~/.kiro/crew. Tests that need it set it themselves.
    monkeypatch.delenv("NM_KIROCREW_DATA_DIR", raising=False)
    monkeypatch.delenv("NM_KIROCREW_GATEWAY_PID", raising=False)

    # One entry per module, not per function: ``wiring`` and
    # ``ledger`` each do ``from . import write_json``, so each holds its own
    # binding and patching ``nmcore``'s leaves theirs live. A store added later
    # needs a line here — the guard covers what it names.
    for module, name in (
        (nmcore, "write_json"),
        (wiring, "write_json"),
        (wiring, "_write"),
        (ledger, "write_json"),  # install inventory, data/ledger/<key>.json
    ):
        monkeypatch.setattr(module, name, _refuse_real_home(getattr(module, name)))

    yield root

    # HOME first: a test that pointed it back at the real home is the whole bug,
    # and saying so is more useful than reporting whatever it then wrote.
    home = os.environ.get("HOME", "")
    assert home and _inside(home, tmp_path), (
        f"HOME left the tmp tree during this test (HOME={home!r}). Any subprocess "
        f"spawned with it writes into the real {REAL_HOME}."
    )
    # The run's whole basetemp, not just this test's tmp_path: a leak written
    # from a path captured in an earlier test is the same defect.
    basetemp = tmp_path.parent
    leaks = _rescan(_real_home_state, (str(basetemp), os.path.realpath(basetemp)))
    assert not leaks, (
        "a test path leaked into the real home — a subprocess was spawned with an "
        "un-isolated HOME:\n  " + "\n  ".join(leaks)
    )


def _load_stub_companion():
    """The core's stub companion (``test/edition_contract/stub_companion.py``)."""
    import importlib.util

    path = APP_ROOT.parent.parent / "test" / "edition_contract" / "stub_companion.py"
    spec = importlib.util.spec_from_file_location("edition_contract_stub_companion", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def stub_edition(monkeypatch):
    """Make the stub companion this app's edition: it manages
    ``stub.MANAGED_CREDS`` and names ``EXAMPLE_CREDS_BROKER_URL``. Returns the
    stub module."""
    import nmcore.edition as edition

    stub = _load_stub_companion()
    ctx = stub.StubEditionContext()
    monkeypatch.setattr(edition, "tree_context", lambda *a, **k: ctx)
    return stub
