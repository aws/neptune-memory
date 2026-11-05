# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Start budget for the episode-index daemon under launchd.

systemd bounds a crash loop with ``StartLimitBurst``/``StartLimitInterval``:
after five starts in five minutes the unit stays failed until an operator
intervenes. launchd has no equivalent — ``KeepAlive/SuccessfulExit=false``
respawns a crashing job every ``ThrottleInterval`` forever, as silent as
being dead. This module is the launchd side's bound, applied by the daemon
itself: ``python -m neptune_memory.episode_index`` records each start in a
small file next to the socket and, on the (burst+1)th start inside the
window, exits 0 with a message instead of running — which
``SuccessfulExit=false`` leaves stopped.

The check runs BEFORE the daemon's real imports (uvicorn, tantivy) so a
crash caused by a missing extra is bounded too: that crash happens at import
time, before any of the daemon's own code. Hence stdlib only.

Gated by ``NEPTUNE_MEMORY_START_BUDGET=1``, which the LaunchAgent plist sets;
systemd (already bounded), the unsupervised fallback and manual runs are
unaffected. ``bin/setup`` clears the record on every run (the analogue of
``systemctl reset-failed``), so "fix the cause, re-run bin/setup" recovers.
"""
import os
import time

# Same numbers as the systemd unit in bin/setup — a test pins the two together.
START_LIMIT_BURST = 5
START_LIMIT_INTERVAL = 300

ENV_GATE = "NEPTUNE_MEMORY_START_BUDGET"


def state_path(sock_path: str) -> str:
    return sock_path + ".starts"


def reset(sock_path: str) -> None:
    """Forget recorded starts (bin/setup does this on every run)."""
    try:
        os.unlink(state_path(sock_path))
    except FileNotFoundError:
        pass


def _read(path: str, now: float) -> list:
    try:
        with open(path) as f:
            raw = f.read().split()
    except FileNotFoundError:
        return []
    out = []
    for tok in raw:
        try:
            t = float(tok)
        except ValueError:
            continue
        if now - t < START_LIMIT_INTERVAL:
            out.append(t)
    return out


def check(sock_path: str, env=None, now=None):
    """Record this start; return a refusal message if the budget is spent.

    Returns None when the start may proceed (recorded), or a str explaining
    why it must not (not recorded: a refused start is not a start).
    """
    env = os.environ if env is None else env
    if env.get(ENV_GATE) != "1":
        return None
    now = time.time() if now is None else now
    path = state_path(sock_path)
    recent = _read(path, now)
    if len(recent) >= START_LIMIT_BURST:
        return (f"episode-index daemon started {len(recent)} times in the last "
                f"{START_LIMIT_INTERVAL}s and keeps exiting — staying stopped "
                f"(the systemd StartLimitBurst analogue; launchd has none). Fix the "
                f"cause (see the lines above), then re-run bin/setup, or remove "
                f"{path} and `launchctl kickstart -k gui/{os.getuid()}/"
                f"com.amazon.neptune-memory.episode-index`.")
    recent.append(now)
    os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(repr(t) for t in recent) + "\n")
    os.replace(tmp, path)
    return None
