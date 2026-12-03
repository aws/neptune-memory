# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""FX-REPO-LOCAL: a small local git repo for the code-fetcher tests (test plan §2.8).

``build(tmp)`` makes a bare repository with 12 first-parent commits on
``main`` (``c01`` .. ``c12``, fixed author, committed at
``2026-01-01T00:00:00Z`` + k hours). ``c06``'s message holds
``DECISION: Use X? => Yes``; ``c11``'s message has a 6000-character body (the
"no body slicing" case, test plan §3.4 ``test_fetch_unit_complete_or_raise``);
``c08`` is a ``--no-ff`` merge of a 2-commit side branch started from ``c07``.

``rewrite_history(repo)`` is the force-push variant: ``c10`` .. ``c12`` are
replaced by new commits on top of ``c09``, so the old head is no longer an
ancestor of the new one. ``bigger(repo, n)`` adds ``n`` more first-parent
commits (the load case).

git runs hermetically (no system or global config, a private HOME). The bare
repo allows partial fetches (``uploadpack.allowFilter``), so the fetcher's
``--filter=blob:none`` mirror works against it. Test infrastructure only;
nothing here is shipped.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List

BRANCH = "main"
AUTHOR = ("Fixture Author", "fixture@example.com")
LONG_BODY_CHARS = 6000
DECISION_LINE = "DECISION: Use X? => Yes"
#: One 6000-char line; it ends in a non-space so git's message cleanup keeps it whole.
LONG_BODY = ("long-body-" * (LONG_BODY_CHARS // 10))[:LONG_BODY_CHARS]


def git_available() -> bool:
    return shutil.which("git") is not None


def _env(home: Path, hours: float = 0.0) -> Dict[str, str]:
    secs = int(hours * 3600)
    stamp = f"2026-01-01T{secs // 3600:02d}:{(secs % 3600) // 60:02d}:{secs % 60:02d}Z"
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": AUTHOR[0], "GIT_AUTHOR_EMAIL": AUTHOR[1],
        "GIT_COMMITTER_NAME": AUTHOR[0], "GIT_COMMITTER_EMAIL": AUTHOR[1],
        "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp,
    })
    return env


@dataclass
class Repo:
    """A built fixture.

    @property bare Path of the bare repository (the fetcher's remote)
    @property work Path of the working clone used to build it
    @property commits ``{"c01": sha, ...}`` first-parent commits, in order
    @property side The two side-branch shas, oldest first
    """

    root: Path
    bare: Path
    work: Path
    commits: Dict[str, str] = field(default_factory=dict)
    side: List[str] = field(default_factory=list)

    @property
    def first_parent(self) -> List[str]:
        return list(self.commits.values())

    @property
    def head(self) -> str:
        return self.first_parent[-1]

    @property
    def url(self) -> str:
        return self.bare.as_uri()

    def git(self, *args: str, cwd: Path = None, hours: float = 0.0) -> str:
        return _git(self.root, cwd or self.work, *args, hours=hours)


def _git(root: Path, cwd: Path, *args: str, hours: float = 0.0) -> str:
    home = root / "home"
    home.mkdir(parents=True, exist_ok=True)
    out = subprocess.run(["git", *args], cwd=str(cwd), env=_env(home, hours),
                         capture_output=True, text=True, check=True)
    return out.stdout.strip()


def _commit(repo: Repo, name: str, hours: float, message: str, path: str) -> str:
    f = repo.work / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(f"{name} at +{hours}h\n")
    repo.git("add", "--", path)
    repo.git("commit", "-q", "-m", message, hours=hours)
    return repo.git("rev-parse", "HEAD")


def _message(k: int) -> str:
    name = f"c{k:02d}"
    if k == 6:
        return f"{name}\n\n{DECISION_LINE}"
    if k == 11:
        return f"{name}\n\n{LONG_BODY}"
    return name


def build(tmp: Path) -> Repo:
    """Build FX-REPO-LOCAL under ``tmp`` and return it."""
    root = Path(tmp) / "fx-repo"
    work = root / "work"
    work.mkdir(parents=True)
    repo = Repo(root=root, bare=root / "remote.git", work=work)
    repo.git("init", "-q", "-b", BRANCH)
    for k in range(1, 13):
        name = f"c{k:02d}"
        if k == 8:
            repo.git("checkout", "-q", "-b", "side")
            repo.side.append(_commit(repo, "s1", 7.25, "s1", "side/a.txt"))
            repo.side.append(_commit(repo, "s2", 7.5, "s2", "side/b.txt"))
            repo.git("checkout", "-q", BRANCH)
            repo.git("merge", "-q", "--no-ff", "-m", name, "side", hours=8)
            repo.commits[name] = repo.git("rev-parse", "HEAD")
            continue
        repo.commits[name] = _commit(repo, name, float(k), _message(k), f"f{k:02d}.txt")
    _git(root, root, "clone", "-q", "--bare", str(work), str(repo.bare))
    _git(root, repo.bare, "config", "uploadpack.allowFilter", "true")
    _git(root, repo.bare, "config", "uploadpack.allowAnySHA1InWant", "true")
    return repo


def _push(repo: Repo, force: bool = False) -> None:
    args = ["push", "-q"] + (["--force"] if force else []) + [str(repo.bare), f"{BRANCH}:{BRANCH}"]
    repo.git(*args)


def rewrite_history(repo: Repo) -> Dict[str, str]:
    """Force-push variant: replace c10..c12 with new commits on c09.

    @returns The old first-parent map (the caller's ``repo.commits`` is updated)
    """
    old = dict(repo.commits)
    repo.git("reset", "-q", "--hard", repo.commits["c09"])
    for k in (10, 11, 12):
        name = f"c{k:02d}"
        repo.commits[name] = _commit(repo, f"{name}-rewritten", k + 0.5, f"{name} rewritten",
                                     f"f{k:02d}.txt")
    _push(repo, force=True)
    return old


def bigger(repo: Repo, n: int) -> List[str]:
    """Add ``n`` first-parent commits on the branch and push them."""
    added = []
    for i in range(n):
        name = f"x{i:03d}"
        sha = _commit(repo, name, 13 + i / 60.0, name, f"x/{i:03d}.txt")
        repo.commits[name] = sha
        added.append(sha)
    _push(repo)
    return added
