# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""NeptuneMemory control center — the ``neptune-memory`` CLI.

One entry point for operating NeptuneMemory on any harness: ``doctor``,
``status``, the graph registry, harness binding, MCP management, the updater
and the optional user daemon. The README's "Control center" section is the
user guide.

Import contract: **standard library only** at import time. ``doctor`` must
run when the venv itself is broken, so nothing here imports boto3, yaml or
the MCP SDK at module level; graph and credential probes run the package's
own CLIs under the venv python and parse their JSON.

@module neptune_memory.control
"""

__all__ = ["CONTROL_SCHEMA_VERSION"]

#: Version of ``~/.neptune-memory/control.json``.
CONTROL_SCHEMA_VERSION = 1
