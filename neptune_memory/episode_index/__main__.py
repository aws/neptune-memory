# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run the episode index daemon via python -m neptune_memory.episode_index."""
import atexit
import os
import sys

# Start budget FIRST — before uvicorn/tantivy are imported. Under launchd a
# crash at import time (a pruned episode-index extra) would otherwise respawn
# every ThrottleInterval forever; see start_budget for the contract.
from neptune_memory.episode_index import start_budget as _start_budget
from neptune_memory.episode_index.client import _sock_path

_refusal = _start_budget.check(_sock_path())
if _refusal is not None:
    print(_refusal, file=sys.stderr)
    sys.exit(0)  # a clean exit: SuccessfulExit=false leaves it stopped

import uvicorn  # noqa: E402

from neptune_memory.episode_index.daemon import (  # noqa: E402
    _acquire_lock,
    _check_existing_daemon,
    _episode_dir,
    _prepare_socket_path,
    _shutdown,
    create_app,
)


def main():
    sock_path = _sock_path()
    lock_path = sock_path + ".lock"

    if _check_existing_daemon(lock_path, sock_path):
        # Success, not failure — see _acquire_lock for why the exit status
        # matters under launchd.
        print("episode-index daemon already running", file=sys.stderr)
        sys.exit(0)

    # Ensure parent directory exists (e.g. $XDG_RUNTIME_DIR/neptune-memory/)
    os.makedirs(os.path.dirname(sock_path), mode=0o700, exist_ok=True)

    fd = _acquire_lock(lock_path)
    _prepare_socket_path(sock_path)

    # Create app BEFORE umask — create_app may mkdir for tantivy index
    application = create_app(bootstrap_dir=_episode_dir())

    # Register shutdown handler (cleanup lock, commit index)
    _shutdown_done = False

    def _on_exit(*_args):
        nonlocal _shutdown_done
        if _shutdown_done:
            return
        _shutdown_done = True
        _shutdown(application.state.index, fd, lock_path, getattr(application.state, "writer", None))

    atexit.register(_on_exit)

    # Restrict permissions — socket created by uvicorn with 0o600
    os.umask(0o177)

    uvicorn.run(
        application,
        uds=sock_path,
        log_level="info",
    )


if __name__ == "__main__":
    main()
