# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""README fresh install (R7a, R7b, R7d; T43, T175).

A clean clone of the public tree, with the README's install steps run
verbatim: the fenced blocks whose info string is ``bash fresh-install``, in
order, in one ``bash -euo pipefail`` shell started at the clone's root. They
build ``.venv``, ``pip install .`` from public PyPI only and list the server's
tools with ``NEPTUNE_GRAPH_ID=local`` (no graph, no AWS credentials).

The clone source is a parameter: ``NM_README_CLONE_SOURCE`` names a local
repository to clone. Unset, the test clones the local checkout. In the
internal tree that is the public export of HEAD (``ci.sync.export_tree``),
because the README describes the public tree; in the public tree it is the
checkout itself. Both are the committed HEAD, never the worktree, and never
the GitHub URL. Needs network access to pypi.org (registry lane H, no trusted
shard).
"""
from __future__ import annotations

import importlib.util
import inspect
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

#: The only index the install may use (design R7: no internal index).
PUBLIC_INDEX = "https://pypi.org/simple"
#: Info string that marks a README block the fresh install runs.
INSTALL_TAG = "fresh-install"
#: The public server registers more tools than this.
MIN_TOOLS = 50
#: The graph id the README's examples use (a placeholder; nothing is reached).
EXAMPLE_GRAPH = "g-example010"
#: Steering file of the internal credential seam; never deployed by the public
#: tree (R7d).
CREDS_STEERING = "AWS-CREDENTIALS.md"

#: OD-16 (design 5.8): whether the weekly ``setup-smoke`` job that runs the
#: hosted-graph path is built and enabled. Until it is, README says that path
#: is not CI-tested. Flip this when OD-16 is answered and the job is wired.
SETUP_SMOKE_ENABLED = False
NOT_CI_TESTED_SENTENCE = (
    "The hosted-graph path (`bin/setup` against a Neptune Analytics graph in "
    "your account) is not CI-tested: CI runs the graph tests against a local "
    "Neptune Analytics engine only.")
#: README's sentence on NEPTUNE_GRAPH_ID=local (r3-pm N3-7), matched on its
#: key phrases with whitespace collapsed.
LOCAL_SENTENCE_PARTS = ("`NEPTUNE_GRAPH_ID=local`", "no graph", "lists its tools",
                        "Storing memories needs a graph",
                        "docs/getting-a-graph.md")


def _clean_env(**extra: str) -> dict:
    """The parent's environment minus anything that would point the install
    at another index, venv, graph or AWS identity."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("AWS_", "NEPTUNE_", "NM_", "PIP_", "UV_"))
           and k not in ("PYTHONPATH", "VIRTUAL_ENV", "PYTHONHOME")}
    env.update(extra)
    return env


def _flat(text: str) -> str:
    return " ".join(text.split())


def fenced_blocks(text: str, tag: str) -> list[str]:
    """Bodies of the fenced blocks whose info string names ``tag`` after the
    language word (```bash fresh-install), in document order."""
    out, body, inside = [], [], False
    for line in text.splitlines():
        stripped = line.strip()
        if not inside and stripped.startswith("```"):
            info = stripped[3:].split()
            inside, keep = True, tag in info[1:]
            body = []
            continue
        if inside and stripped.startswith("```"):
            inside = False
            if keep:
                out.append("\n".join(body) + "\n")
            continue
        if inside:
            body.append(line)
    return out


def _section(text: str, heading: str) -> str:
    """The Markdown section under ``heading`` up to the next heading of the
    same or a higher level."""
    level = len(heading) - len(heading.lstrip("#"))
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == heading)
    end = len(lines)
    for i in range(start + 1, len(lines)):
        m = re.match(r"(#+) ", lines[i])
        if m and len(m.group(1)) <= level:
            end = i
            break
    return "\n".join(lines[start:end])


# ── Clone source and the install itself ──────────────────────────────

def _clone_source(work: Path) -> str:
    """The repository the test clones: ``NM_README_CLONE_SOURCE``, else the
    public export of HEAD (internal tree) or the checkout (public tree)."""
    given = os.environ.get("NM_README_CLONE_SOURCE")
    if given:
        if re.match(r"[a-z+]+://|git@", given):
            pytest.fail(f"NM_README_CLONE_SOURCE must be a local repository, not {given!r}")
        return given
    if (ROOT / "ci" / "sync" / "export_tree.py").is_file():
        out = work / "export"
        proc = subprocess.run([sys.executable, "-m", "ci.sync.export_tree", "--out", str(out)],
                              cwd=str(ROOT), env=_clean_env(PYTHONPATH=str(ROOT)),
                              capture_output=True, text=True, timeout=600)
        assert proc.returncode == 0, (proc.stdout + proc.stderr)[-4000:]
        return str(out)
    return str(ROOT)


def _python_dir(work: Path) -> Path:
    """A directory whose ``python3`` is the base interpreter running this
    test (3.10 to 3.13, as README requires), so the README's ``python3 -m
    venv`` gets a real interpreter and not this test's venv."""
    bindir = work / "pybin"
    bindir.mkdir()
    base = getattr(sys, "_base_executable", None) or sys.executable
    (bindir / "python3").symlink_to(os.path.realpath(base))
    return bindir


@pytest.fixture(scope="module")
def fresh(tmp_path_factory):
    """Clone, then run the README's fresh-install blocks verbatim.

    Returns a dict with the clone, the home directory, the PATH used and the
    completed process."""
    work = tmp_path_factory.mktemp("readme")
    source = _clone_source(work)
    clone = work / "clone"
    subprocess.run(["git", "clone", "--quiet", source, str(clone)], check=True,
                   capture_output=True, timeout=300, env=_clean_env())
    blocks = fenced_blocks((clone / "README.md").read_text("utf-8"), INSTALL_TAG)
    home = work / "home"
    home.mkdir()
    path = f"{_python_dir(work)}{os.pathsep}/usr/bin{os.pathsep}/bin"
    script = "set -euo pipefail\n" + "".join(blocks)
    env = _clean_env(HOME=str(home), PATH=path,
                     PIP_INDEX_URL=PUBLIC_INDEX, PIP_CONFIG_FILE=os.devnull,
                     PIP_DISABLE_PIP_VERSION_CHECK="1",
                     AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
                     AWS_EC2_METADATA_DISABLED="true")
    proc = subprocess.run(["bash", "-c", script], cwd=str(clone), env=env,
                          capture_output=True, text=True, timeout=1800)
    return {"clone": clone, "home": home, "path": path, "blocks": blocks,
            "proc": proc, "work": work}


def _venv_env(fresh: dict, **extra: str) -> dict:
    """The environment after the README's ``source .venv/bin/activate``."""
    venv = fresh["clone"] / ".venv"
    return _clean_env(HOME=str(fresh["home"]), VIRTUAL_ENV=str(venv),
                      PATH=f"{venv / 'bin'}{os.pathsep}{fresh['path']}",
                      AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
                      # No instance role either: the check must see no credentials.
                      AWS_EC2_METADATA_DISABLED="true",
                      NEPTUNE_MEMORY_NO_SYSTEMD="1", NEPTUNE_MEMORY_NO_LAUNCHD="1",
                      **extra)


def test_readme_steps_verbatim_from_clean_clone(fresh):
    """R7a/R7b: README's install blocks, run verbatim from a clean clone,
    exit 0, build ``<clone>/.venv`` and list the public tools with
    ``NEPTUNE_GRAPH_ID=local``; README explains what that check shows."""
    assert len(fresh["blocks"]) >= 2, "README has no install and check blocks tagged fresh-install"
    joined = "".join(fresh["blocks"])
    assert "pip install ." in joined and "NEPTUNE_GRAPH_ID=local" in joined, joined
    proc = fresh["proc"]
    assert proc.returncode == 0, (proc.stdout + proc.stderr)[-6000:]
    assert (fresh["clone"] / ".venv" / "bin" / "python").exists()
    m = re.search(r"^(\d+) tools$", proc.stdout, flags=re.M)
    assert m, proc.stdout[-3000:]
    assert int(m.group(1)) >= MIN_TOOLS, proc.stdout[-3000:]
    readme = _flat((fresh["clone"] / "README.md").read_text("utf-8"))
    for part in LOCAL_SENTENCE_PARTS:
        assert part in readme, part


# ── R7d: no internal hint in the output ──────────────────────────────

def _internal_vocabulary() -> set[str]:
    """Words that only the internal edition's credential hints use.

    The internal tree's companion (the one ``edition/<pkg>/`` project) writes
    those hints. The words taken from them are the tool-like ones: the
    commands each hint tells the reader to run, words in backticks, names
    joined by ``/`` or containing ``_``, and hidden path names (``~/.x``),
    less any word the public README uses. A public tree has no companion and
    no code that writes them, so the set is empty there and only the steering
    file name is checked."""
    edition = ROOT / "edition"
    projects = sorted(edition.glob("*/pyproject.toml")) if edition.is_dir() else []
    if not projects:
        return set()
    (project,) = projects
    pkg = project.parent
    spec = importlib.util.spec_from_file_location(
        f"{pkg.name}.credentials", pkg / "credentials.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # Every public zero-argument hint the companion writes, found by shape
    # so this public test names no companion-only function (T266).
    hints = [f for name, f in inspect.getmembers(mod, inspect.isfunction)
             if name.endswith("_hint") and not name.startswith("_")
             and f.__module__ == mod.__name__
             and all(p.default is not p.empty for p in inspect.signature(f).parameters.values())]
    assert hints, "the companion writes no zero-argument hint"
    texts = [f() for f in hints] + [mod.fallback_refresh_hint(None)]
    tool_like = set()
    for text in texts:
        for command in text.split("&&"):
            tool_like.update(command.split()[:1])
        tool_like.update(re.findall(r"`([^`\s]+)`", text))
        for group in re.findall(r"\b\w+(?:/\w+)+\b", text):
            tool_like.update(group.split("/"))
        tool_like.update(re.findall(r"\b\w*_\w+\b", text))
        tool_like.update(re.findall(r"~/\.([A-Za-z][\w-]*)", text))
    public = {w.lower() for w in _WORD.findall((ROOT / "README.md").read_text("utf-8"))}
    vocab = {w.lower() for w in tool_like if _WORD.fullmatch(w)} - public
    assert vocab, "the companion's hints name no word README does not use"
    return vocab


_WORD = re.compile(r"[A-Za-z][\w-]*[A-Za-z0-9]")


def _hint_hits(text: str, vocab: set[str]) -> list[str]:
    hits = []
    for i, line in enumerate(text.splitlines(), 1):
        found = {w.lower() for w in _WORD.findall(line)} & vocab
        if found or CREDS_STEERING in line:
            hits.append(f"{i}: {sorted(found)} {line.strip()[:160]}")
    return hits


_OFFLINE_INSTALL = r"""
import importlib.machinery, importlib.util, sys
loader = importlib.machinery.SourceFileLoader("nm_bin_setup", sys.argv[1])
spec = importlib.util.spec_from_loader(loader.name, loader)
setup = importlib.util.module_from_spec(spec)
loader.exec_module(setup)
# No daemon: the fallback starts an unsupervised background process.
setup._ensure_daemon = lambda: True
setup.install(sys.argv[2], graph_id=None, no_supervisor=True, print_launch=False)
"""


def _offline_install(fresh: dict, target: Path) -> subprocess.CompletedProcess:
    """The clone's bin/setup ``install()`` with no graph (nothing in AWS is
    touched), no supervisor and no daemon, under the clone's venv."""
    driver = fresh["work"] / "offline_install.py"
    driver.write_text(_OFFLINE_INSTALL)
    target.mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        [str(fresh["clone"] / ".venv" / "bin" / "python"), str(driver),
         str(fresh["clone"] / "bin" / "setup"), str(target)],
        cwd=str(fresh["clone"]), env=_venv_env(fresh), capture_output=True,
        text=True, timeout=600)


def test_install_output_has_no_internal_hint_text(fresh, tmp_path):
    """R7d: the fresh install, ``bin/setup --check-only`` with no usable AWS
    credentials, and an offline ``install()`` print no internal credential
    hint and do not name the internal credential steering file."""
    vocab = _internal_vocabulary()
    proc = fresh["proc"]
    assert proc.returncode == 0, (proc.stdout + proc.stderr)[-4000:]
    outputs = {"fresh install": proc.stdout + proc.stderr}
    check = subprocess.run(
        ["python3", "bin/setup", "--check-only", "--target", str(tmp_path / "t1")],
        cwd=str(fresh["clone"]), env=_venv_env(fresh, NEPTUNE_GRAPH_ID=EXAMPLE_GRAPH),
        capture_output=True, text=True, timeout=300)
    assert check.returncode != 0, check.stdout + check.stderr
    outputs["setup --check-only"] = check.stdout + check.stderr
    assert "aws sts get-caller-identity" in outputs["setup --check-only"], outputs
    install = _offline_install(fresh, tmp_path / "t2")
    assert install.returncode == 0, (install.stdout + install.stderr)[-4000:]
    outputs["offline install"] = install.stdout + install.stderr
    for name, text in outputs.items():
        hits = _hint_hits(text, vocab)
        assert not hits, f"{name} output:\n" + "\n".join(hits[:20])


def test_aws_credentials_md_not_deployed(fresh, tmp_path):
    """R7d: the public tree ships no AWS-CREDENTIALS.md, and its bin/setup
    deploys none and removes a copy an earlier internal deploy left."""
    assert not (fresh["clone"] / CREDS_STEERING).exists()
    target = tmp_path / "project"
    stale = target / ".kiro" / "steering" / "neptune-memory" / CREDS_STEERING
    stale.parent.mkdir(parents=True)
    stale.write_text("left by an earlier deploy\n")
    install = _offline_install(fresh, target)
    assert install.returncode == 0, (install.stdout + install.stderr)[-4000:]
    assert (target / ".kiro" / "steering" / "neptune-memory" / "CRITICAL-THINKING.md").is_file()
    found = [str(p) for base in (target, fresh["home"])
             for p in base.rglob(CREDS_STEERING)]
    assert not found, found


# ── README content (no install needed) ───────────────────────────────

def _smoke_alias_refuses() -> bool | None:
    """Whether the broker's smoke alias still refuses to run (NotWired); None
    in a tree without the CI broker (the public export)."""
    if not (ROOT / "ci" / "trusted" / "broker" / "aliases" / "smoke.py").is_file():
        return None
    sys.path.insert(0, str(ROOT))
    try:
        from ci.trusted.broker import scheduled
        from ci.trusted.broker.aliases import smoke
    finally:
        sys.path.remove(str(ROOT))
    try:
        smoke.handle({})
    except scheduled.NotWired:
        return True
    return False


def test_not_ci_tested_sentence_present_when_smoke_disabled():
    """R7c (OD-16): while ``setup-smoke`` is disabled, README says the
    hosted-graph path is not CI-tested; the flag agrees with the broker,
    whose smoke alias is not wired."""
    readme = _flat((ROOT / "README.md").read_text("utf-8"))
    sentence = _flat(NOT_CI_TESTED_SENTENCE)
    if SETUP_SMOKE_ENABLED:
        assert sentence not in readme, "setup-smoke runs the hosted path; drop the sentence"
        return
    assert sentence in readme
    assert _smoke_alias_refuses() in (True, None), \
        "the smoke alias is wired: answer OD-16 and set SETUP_SMOKE_ENABLED"


def test_readme_prerequisites_name_flock():
    """T175: the tmux launch scripts call flock(1) (util-linux), which stock
    macOS does not ship, so README's prerequisites name it with a way to
    install it."""
    prereq = _section((ROOT / "README.md").read_text("utf-8"), "### Prerequisites")
    lines = [line for line in prereq.splitlines() if "flock" in line]
    assert lines, prereq
    flat = _flat(prereq)
    assert "flock(1)" in flat and "bin/tmux" in flat and "brew install flock" in flat, flat


def test_readme_names_no_absent_tool():
    """Every repo script and console command README tells a reader to run
    exists in this tree (R7e)."""
    import tomllib
    readme = (ROOT / "README.md").read_text("utf-8")
    scripts = set(tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))
                  ["project"].get("scripts", {}))
    missing = sorted({m for m in re.findall(r"(?<![\w/.])bin/[\w./-]+", readme)
                      if not (ROOT / m.rstrip(".")).exists()})
    assert not missing, missing
    named = set(re.findall(r"\bneptune-memory-(?:mcp|capture|context|episode-index|"
                           r"worker-supervisor)\b", readme))
    assert named <= scripts, named - scripts
