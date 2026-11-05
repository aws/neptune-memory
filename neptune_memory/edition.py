# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Build edition of this NeptuneMemory tree.

``EDITION`` is a build-time constant, never a runtime switch (R22b). The
checked-in value is ``"oss"`` (the public build). The internal build sets
``NEPTUNE_MEMORY_BUILD_EDITION=amazon`` while packaging, and ``setup.py``
rewrites the assignment below in the built copy of this file. Nothing reads
the process environment here, so setting a variable at runtime cannot change
the edition of an installed tree.
"""

#: Editions a build may declare.
EDITIONS = ("oss", "amazon")

# The next line is rewritten at build time by setup.py (rewrite_edition);
# keep it a single plain assignment.
EDITION = "oss"
