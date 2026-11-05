# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Test helper: write a run dir's scope-id with the production writer.

bin/tmux/nm-run-state is the one writer for neptune-memory-state/ (it is a
stdlib-only script, not a package module), so tests load it by path rather
than keep a second writer in the library.
"""

import importlib.machinery
import importlib.util
import os

_PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NM_RUN_STATE = os.path.join(_PROJECT_DIR, "bin", "tmux", "nm-run-state")

_loader = importlib.machinery.SourceFileLoader("nm_run_state", NM_RUN_STATE)
_spec = importlib.util.spec_from_loader("nm_run_state", _loader)
nm_run_state = importlib.util.module_from_spec(_spec)
_loader.exec_module(nm_run_state)


def write_scope_id(run_dir, scope):
    """Write scope (any accepted form) as run_dir's scope-id; return the stored form.

    Raises ValueError for an invalid scope, OSError for an unsafe path.
    """
    value = nm_run_state.normalise_scope(scope)
    if value is None:
        raise ValueError(f"not a scope reference: {scope!r}")
    os.makedirs(run_dir, exist_ok=True)  # launchers check the run dir exists
    nm_run_state.write_state_file(run_dir, "scope-id", value)
    return value
