# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The public GitHub repository's identity (an owner decision).

NeptuneMemory's public repository is ``aws/neptune-memory`` (private until
go-public). These are the defaults for every GitHub owner, org, repository
and URL parameter in the CI, sync and trusted-component code; each caller
keeps its own parameter so a fork or a test can override them.

This module lives under ``tests/`` because it is public: ``ci/**`` is
internal and not exported, and the public community-file checks need these
values. ``ci/repo_identity.py`` re-exports them unchanged for the internal
CI, sync and trusted code.

Deliberately absent:

- The numeric repository id (and owner id). They are unknown until a GitHub
  read is authorised, and a check that pins the repository by id keys on
  them, so a guessed default would be a silent mis-trust. Callers that need them take them as
  required parameters.
- License and visibility. The license is Apache-2.0 (LICENSE, NOTICE);
  the IP review still has to record it in ``.license-hashes`` and
  integrations/kirocrew/app.json. Visibility is still an open owner
  decision (go-public).
"""

#: GitHub organisation that owns the repository; also the org whose teams
#: CODEOWNERS names.
GITHUB_ORG = "aws"
#: Repository owner (the same organisation).
GITHUB_OWNER = GITHUB_ORG
#: Repository name.
GITHUB_REPO = "neptune-memory"
#: ``owner/repo``, the form Emergency-Patch links and ``--upstream-repo`` use.
GITHUB_SLUG = f"{GITHUB_OWNER}/{GITHUB_REPO}"
#: Canonical web URL of the repository.
GITHUB_URL = f"https://github.com/{GITHUB_SLUG}"
