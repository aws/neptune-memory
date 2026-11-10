# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``[project].version`` of a ``pyproject.toml``, read without a TOML library.

Tests compare what the server reports (initialize's ``serverInfo.version``,
``ServerVersion``) with the version pyproject.toml declares. They read it
here rather than through ``neptune_memory._identity`` so the check does not
reuse the reader it checks, and without ``tomllib``/``tomli`` because
requires-python allows 3.10, which has no ``tomllib``, and ``tomli`` is not a
declared dependency. One helper keeps every suite's reading the same.
"""

import os
import re

_TABLE = re.compile(r"^\s*\[\s*([^\]\s]+)\s*\]\s*(#.*)?$")
_VERSION = re.compile(r"""^\s*version\s*=\s*(["'])([^"']+)\1\s*(#.*)?$""")


def pyproject_version(path):
    """The ``version`` key of the ``[project]`` table in the file at ``path``.

    ``path`` is a pyproject.toml file or the directory that holds one. Only
    a plain one-line quoted string is accepted, which is how this project
    writes it; anything else raises AssertionError so a test fails loudly
    instead of comparing against a wrong value.
    """
    if os.path.isdir(path):
        path = os.path.join(path, "pyproject.toml")
    table = None
    with open(path, encoding="utf-8") as f:
        for line in f:
            m = _TABLE.match(line)
            if m:
                table = m.group(1)
                continue
            if table == "project":
                m = _VERSION.match(line)
                if m:
                    return m.group(2)
    raise AssertionError(f"{path} has no [project] version string")
