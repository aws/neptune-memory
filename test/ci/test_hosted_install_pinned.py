# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The hosted workflows install only hashed, pinned packages (wave-3 follow-up
F2; T137).

``test-roots.yml`` used ``pip install -e ".[dev]"``, which resolves the dev
extra fresh from PyPI on every run. It now installs ``tests/hosted-dev.lock``
(``uv export --frozen --extra dev --no-emit-project``: every pin with its
sha256 set) under ``--require-hashes --no-deps --only-binary :all:``, then the
project itself with ``--no-deps --no-build-isolation`` so nothing else is
fetched. uv.lock stays the single source; this file is derived from it.

The checks are offline and need no uv: the lock must be exactly the dev-extra
closure of uv.lock, with each pin's hash set equal to uv.lock's for that
version. Regenerate it, from the repository root, with::

    uv export --frozen --extra dev --no-emit-project --format requirements-txt \\
        -o tests/hosted-dev.lock

T139 (R14, threat T11) widens the workflow check from pip to every installer
a hosted job can reach: uv (``sync``/``run``/``export`` need ``--frozen`` or
``--locked``), uvx, pipx, pip download, poetry, pdm, conda, npm/npx/yarn/pnpm,
and downloaded scripts piped to a shell. The scan follows local composite
actions, local reusable workflows and repo scripts called from ``run:`` steps,
reports the steps it checked per workflow, and fails on anything it cannot
read. Planted forms live in ``test/ci/fixtures/hosted_install/``.

The wave-5 security review closed these gaps: installs inside ``if``/
``then``/``else``/``elif``, loops, ``{ ... }`` groups and shell functions;
the command ``uv run --frozen`` wraps, and ``uv run --with*``; interpreter
options before ``-m pip``; ``-r`` naming any file but the committed
``tests/hosted-dev.lock``. The scan fails closed on what it cannot check: a
command word built from a variable, a substitution or an alias, an ``eval``
or ``sh -c``/``python -c`` of a variable, and a line naming an installer that
cannot be tokenized (an unbalanced quote, or one opened on an earlier line).

The re-review (2026-11-02) added: a positional parameter as the command
word (``retry() { "$@"; }``) has the caller's arguments checked instead, at
the function call, ``set --``, or a script/``source`` call whose text runs
one; ``make``, ``gmake``, ``tox``, ``nox``, ``just`` and ``task`` fail
closed (their recipes are not followed); an ``-r`` install after ``cd`` or
``pushd`` in the same step fails; ``setsid``, ``coproc``, ``flock``,
``su -c``, ``find -exec``, ``env -S`` and leading redirections are
unwrapped; ``uv run`` of a script with PEP 723 inline dependencies fails;
importing pip in Python (``pip.main``) fails.

T144 (re-review 2) added: the words after an ``sh -c`` script are checked
when the script runs a positional parameter (``bash -c '"$@"' _ pip install
x``); ``uv sync``/``uv export`` after ``cd``/``pushd``, under a step, job or
workflow ``working-directory``, or with ``--directory``/``--project`` fail,
because they read some other directory's uv.lock (or none); the
working-directory rule now also reaches scripts the step calls.

T144 fix-forward (2026-11-02): ``uv run --frozen``/``--locked`` after
``cd``/``pushd``, under a ``working-directory``, or with ``--directory``/
``--project`` other than ``.`` fails too. ``uv run`` syncs the uv.lock of the
project it finds before it runs, which is the same threat as ``uv sync``
there; the re-review's "benign" shape is now a bad fixture.

T144 fix-forward 2 (wave-6 1c review M1) closed the rest of that class and
made the scan default-deny where it can: ``env -C``/``--chdir`` and ``sudo
-D``/``--chdir`` move the command they wrap, so any lockfile-only install
under them fails; ``UV_PROJECT``, ``UV_WORKING_DIRECTORY``,
``UV_PROJECT_ENVIRONMENT``, ``UV_CONFIG_FILE`` and the uv index variables
fail every uv command they reach, whatever their value, when set by a prefix,
``env``, ``export``/``declare`` or a bare assignment in the step, a step, job
or workflow ``env:``, or ``GITHUB_ENV``; ``uv --config-file`` and uv index or
find-links options fail; a shell or interpreter with no script reads code from
stdin (``| bash``, ``| python``, ``sh -s``, ``python - <<EOS``, ``bash <<EOS``,
``bash < f``) and fails whatever that code is; process substitution handed to
a shell, ``source``/``.`` or an interpreter fails; every ``eval`` fails (its
text is still checked); ``hatch``, ``pipenv``, ``rye`` and ``pixi`` fail on
any verb but a version query, and ``poetry``/``pdm`` ``env``/``venv``/``use``
fail.

Not covered (outside T11's PyPI/npm scope as written): ``curl | tee f |
sh`` (the ``sh`` reading stdin fails, the download is not named), pip
``--editable``/index/VCS options in the project-only form, ``uv sync --frozen
--upgrade-package`` (``--frozen`` leaves uv.lock as it is), and other
ecosystems (gem, cargo, go, apt-get) or action inputs that install. Known
residuals: the arguments after ``su -c``/``flock -c`` scripts, ``set -a``
exporting a variable set without a uv name on the line, and a wrapper defined
in a file sourced after its call (needs a two-pass scan).

Wave-6 1c re-review round 3 (2026-11-02): every review round found forms
the scan missed, the pattern the T79 denylist had before it went
default-deny. ``_policy`` makes this check default-deny too: a hosted
workflow passes only when every ``shell:``, ``uses:``, ``env:`` key,
GITHUB_ENV/PATH/OUTPUT write, workflow/job/step key and simple command is a
shape on the allowlist (see "the allowlist" below), and the repository's
committed uv settings are allowlisted. Both layers must pass: the allowlist
refuses whatever it does not know, and the scan still names the installer
in a refused form. The residuals listed above are closed by the allowlist,
since none of those shapes is on it.

Fix round 4 (wave-6 1c re-review round 3): the line reader split and joined
lines unlike bash (``echo a\\ #; cp ...``, a backslash ending a comment,
``\\r``/U+2028 separators), so both layers now refuse run text outside
printable ASCII and ``\\n``, backslashes other than one trailing
continuation, and ``#`` past a line's start, and split on ``\\n`` only; a
differential test checks the reader against real bash. A project install
(``pip install -e .``, ``uv sync``) counts as running repository code for
the order rule. Triggers, token permissions and runner labels are
allowlisted, and YAML with duplicate keys, anchors or merge keys is refused.
"""
import json
import os
import re
import shlex
import hashlib
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import pytest
import yaml
from packaging.markers import Marker

ROOT = Path(__file__).resolve().parents[2]
LOCK = ROOT / "tests" / "hosted-dev.lock"
UV_LOCK = ROOT / "uv.lock"
WORKFLOWS = ROOT / ".github" / "workflows"
PROJECT = "neptune-memory"

_REQ = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;\\]+)\s*(?:;\s*([^\\]+?))?\s*\\?$")
_HASH = re.compile(r"--hash=sha256:([0-9a-f]{64})")
# The hosted runner: ubuntu-latest, x86_64, setup-python 3.12.
_HOSTED_ENV = {"sys_platform": "linux", "platform_system": "Linux", "os_name": "posix",
               "platform_machine": "x86_64", "python_version": "3.12",
               "python_full_version": "3.12.0", "implementation_name": "cpython",
               "platform_python_implementation": "CPython", "extra": ""}


def _norm(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def _parse_lock(text):
    """``{(name, version): (marker, {hashes})}`` from the requirements file."""
    pins, current = {}, None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = _REQ.match(line)
        if m:
            current = (_norm(m.group(1)), m.group(2))
            assert current not in pins, f"duplicate pin {current}"
            pins[current] = (m.group(3), set())
            continue
        h = _HASH.search(line)
        assert h and current, f"unexpected line in {LOCK.name}: {line!r}"
        pins[current][1].add(h.group(1))
    return pins


def _uv_packages():
    doc = tomllib.loads(UV_LOCK.read_text(encoding="utf-8"))
    by_name = {}
    for p in doc["package"]:
        by_name.setdefault(_norm(p["name"]), []).append(p)
    return by_name


def _resolve(by_name, dep):
    cands = by_name[_norm(dep["name"])]
    if "version" in dep:
        cands = [p for p in cands if p["version"] == dep["version"]]
    assert len(cands) == 1, f"ambiguous uv.lock entry for {dep}"
    return cands[0]


def _dev_closure(by_name):
    """``{(name, version)}`` reachable from the project with the dev extra."""
    project = _resolve(by_name, {"name": PROJECT})
    todo = list(project["dependencies"]) + list(project["optional-dependencies"]["dev"])
    seen = set()
    while todo:
        dep = todo.pop()
        p = _resolve(by_name, dep)
        key = (_norm(p["name"]), p["version"])
        extras = tuple(sorted(dep.get("extra", ())))
        if (key, extras) in seen:
            continue
        seen.add((key, extras))
        todo += p.get("dependencies", [])
        for x in extras:
            todo += p.get("optional-dependencies", {}).get(x, [])
    return {k for k, _ in seen} - {(PROJECT, project["version"])}


def _uv_hashes(p):
    arts = list(p.get("wheels", []))
    if "sdist" in p:
        arts.append(p["sdist"])
    return {a["hash"].removeprefix("sha256:") for a in arts if "hash" in a}


def _wheel_fits_hosted(filename):
    """True when a wheel installs on the hosted runner (CPython 3.12,
    manylinux x86_64). Filename: name-version(-build)?-python-abi-platform."""
    py, abi, plat = filename[:-4].split("-")[-3:]
    pys = py.split(".")
    plat_ok = plat == "any" or any(
        t.startswith("manylinux") and t.endswith("_x86_64") for t in plat.split("."))
    py_ok = "py3" in pys or "cp312" in pys or (abi == "abi3" and any(t.startswith("cp3") for t in pys))
    return plat_ok and py_ok


# pip, pip3 or pip3.N, called directly, through ``python -m`` or ``uv``, with
# any options before the subcommand (``pip -q install``).
_PIP_INSTALL = re.compile(r"\bpip(?:3(?:\.\d+)?)?(?:\s+-\S+)*\s+install\b")


def _is_pip_install(line):
    return bool(_PIP_INSTALL.search(line))


# GitHub runs the .yml and .yaml files directly in .github/workflows and
# nothing else there (no subdirectory, no other extension). Every reader
# below takes exactly that set; the workflow-files rule refuses anything
# else in the directory (wave-6 1c re-review round 5, R5-3).
WORKFLOW_SUFFIXES = (".yml", ".yaml")


def _workflow_files(wf_dir):
    """The workflow files GitHub would run from *wf_dir*, sorted by name."""
    if not wf_dir.is_dir():
        return []
    return sorted(p for p in wf_dir.iterdir() if p.suffix in WORKFLOW_SUFFIXES and p.is_file())


def _workflow_dir_findings(wf_dir):
    """``(name, reason)`` for every entry of *wf_dir* that is not a plain
    .yml/.yaml file: a subdirectory, a symlink or another extension. The
    check cannot say what GitHub makes of them, so it refuses them."""
    if not wf_dir.is_dir():
        return []
    out = []
    for p in sorted(wf_dir.iterdir()):
        if p.is_symlink():
            out.append((p.name, "a symlink"))
        elif p.is_dir():
            out.append((p.name, "a subdirectory"))
        elif p.suffix not in WORKFLOW_SUFFIXES:
            out.append((p.name, f"a file whose extension is not {' or '.join(WORKFLOW_SUFFIXES)}"))
    return out


def _install_lines(workflows=WORKFLOWS):
    out = []
    for wf in _workflow_files(workflows):
        doc = yaml.safe_load(wf.read_text(encoding="utf-8"))
        for job in (doc.get("jobs") or {}).values():
            for step in job.get("steps") or []:
                # bash splits a script on \n only (wave-6 1c re-review 3 N-1).
                for line in str(step.get("run") or "").split("\n"):
                    if _is_pip_install(line):
                        out.append((wf.name, line.strip()))
    return out


_LOCK_REFS = ("tests/hosted-dev.lock", "./tests/hosted-dev.lock")


def _requirement_files(args):
    """Every file named by ``-r F``, ``-rF``, ``--requirement F`` or
    ``--requirement=F``; ``""`` for a trailing option with no value."""
    out = []
    for i, a in enumerate(args):
        if a in ("-r", "--requirement"):
            out.append(args[i + 1] if i + 1 < len(args) else "")
        elif a.startswith("--requirement="):
            out.append(a.split("=", 1)[1])
        elif a.startswith("-r") and not a.startswith("--"):
            out.append(a[2:])
    return out


def _check_install(wf, line):
    """Raise AssertionError unless ``line`` installs only hashed pins or the
    project itself."""
    args = shlex.split(line)
    for i, a in enumerate(args):
        if _PY.fullmatch(a.rsplit("/", 1)[-1]) and _PIP.fullmatch(_python_module(args[i + 1:])[0] or ""):
            # Without -P or -I, python -m imports pip from the checkout (R5-1).
            assert not _python_m_unsafe(args[i + 1:]), f"{wf}: python -m pip without -P or -I: {line}"
            break
    reqs = _requirement_files(args)
    if reqs:
        # Only the committed lock export, which the tests below keep equal to
        # uv.lock. Any other hashed file pins bytes nobody checks (T139 M4).
        assert all(r in _LOCK_REFS for r in reqs), f"{wf}: -r is not {_LOCK_REFS[0]}: {line}"
        assert "--require-hashes" in args, f"{wf}: {line}"
        assert "--no-deps" in args, f"{wf}: {line}"
        assert "--only-binary" in args and ":all:" in args, f"{wf}: {line}"
    else:
        # Only the project itself, with nothing resolved or built-isolated.
        assert "--no-deps" in args and "--no-build-isolation" in args, f"{wf}: {line}"
        targets = [a for a in args[args.index("install") + 1:] if not a.startswith("-")]
        assert targets == ["."], f"{wf}: installs more than the project: {line}"
        assert not re.search(r"\[[^\]]*\]", line), f"{wf}: extras resolve unpinned: {line}"



# --- the scan: every installer a hosted job can reach (T139) -----------------
#
# _scan reads every workflow, every composite action under .github/actions,
# and follows what their steps reach: local composite actions (anywhere in the
# repo), local reusable workflows, and repo scripts a run: step calls (bash
# x.sh, python x.py, ./x). Each command is split out of its line (``&&``,
# ``;``, pipes, ``$(...)``, ``sh -c``, continuation lines) and stripped of
# wrappers (``sudo``, ``env``, ``VAR=1``). _classify then decides whether the
# command installs or resolves packages and, if it does, whether it does so
# only from uv.lock: ``uv sync``/``uv run``/``uv export`` with ``--frozen`` or
# ``--locked``, or pip with ``--require-hashes`` from a lock export (the pip
# check is _check_install above). Anything that cannot be checked (a script
# that is not in the checkout, a missing local action) is a violation too,
# so the scan fails closed.


@dataclass
class Finding:
    """One install command, or one reference the scan could not follow.
    ``error`` is None when the command installs only from the lockfile."""
    where: str
    command: str
    error: str | None

    def __str__(self):
        return f"{self.where}: {self.command}: {self.error or 'ok'}"


@dataclass
class FileReport:
    """What the scan checked in one workflow or action: run/uses steps
    (including those of the actions and reusable workflows it calls), and
    every install command it found."""
    steps: int = 0
    installs: list = field(default_factory=list)


_PY = re.compile(r"python(?:3(?:\.\d+)?)?$")
_PIP = re.compile(r"pip(?:3(?:\.\d+)?)?$")
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
_LOCKED = frozenset({"--frozen", "--locked"})
# Wrappers that run the command after them. Value-taking options listed.
_WRAPPERS = {"sudo": {"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "--chdir",
                      "--user", "--group", "--host", "--prompt", "--role", "--type",
                      "--other-user", "--close-from"},
             "env": {"-u", "-C", "-S", "--chdir", "--unset"}, "exec": {"-a"}, "nohup": set(), "time": set(),
             "command": set(), "xargs": {"-I", "-n", "-L", "-P", "-d", "-E", "-s"},
             "nice": {"-n"}, "timeout": {"-s", "-k"}, "stdbuf": set(), "!": set(),
             "builtin": set(), "setsid": set(), "coproc": set(),
             "flock": {"-w", "--wait", "--timeout", "-E", "--conflict-exit-code"}}
# Shell reserved words that start a command list: the command after them runs
# (``if pip install x; then``, ``do npm i``, ``{ uvx ruff; }``; T139 M1).
# ``function NAME`` also drops the name.
_WRAPPERS.update({w: set() for w in ("if", "then", "else", "elif", "while", "until",
                                     "do", "{", "function")})
_UV_VALUE_OPTS = frozenset({"--directory", "--project", "--config-file", "--cache-dir",
                            "--color", "--python", "-p"})
# Task runners whose recipes or environments the scan does not read: make
# recipes, tox/nox environments built from PyPI, just/task recipes. A hosted
# step that calls one fails closed (T139 re-review M2); follow the recipe
# instead if a hosted job ever needs one.
_RECIPE_RUNNERS = frozenset({"make", "gmake", "tox", "nox", "just", "task"})
_JS_INSTALL = frozenset({"install", "i", "ci", "add", "update", "up", "upgrade", "exec",
                         "x", "dlx", "install-test", "it"})
_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
# Wrapper options that change the directory of the command they run (T144
# fix-forward 2, wave-6 1c review M1): ``env -C``/``--chdir`` and ``sudo -D``/
# ``--chdir``. The short letter, per wrapper, and the long option.
_CHDIR_OPTS = {"env": ("C", "--chdir"), "sudo": ("D", "--chdir")}
# Variables uv reads in place of --project/--directory, the project
# environment and --config-file. Set anywhere a uv command can see them (a
# prefix, ``env``, ``export``/``declare``, a step, job or workflow ``env:``,
# or GITHUB_ENV), uv may read another project's uv.lock or other settings,
# so every uv command under them fails, whatever the value (M1).
# The index variables are refused too: a frozen sync still checks the lock's
# hashes, but the scan does not reason about which index serves them.
_UV_LOCATION_VARS = frozenset({"UV_PROJECT", "UV_WORKING_DIRECTORY",
                               "UV_PROJECT_ENVIRONMENT", "UV_CONFIG_FILE",
                               "UV_INDEX", "UV_INDEX_URL", "UV_EXTRA_INDEX_URL",
                               "UV_DEFAULT_INDEX", "UV_FIND_LINKS"})
_UV_LOCATION_RE = re.compile(r"\b(?:" + "|".join(sorted(_UV_LOCATION_VARS)) + r")\b")
_UV_VAR_SET = ("uv runs with a uv location or settings variable set "
               "(UV_PROJECT, UV_WORKING_DIRECTORY, UV_PROJECT_ENVIRONMENT, UV_CONFIG_FILE "
               "or an index variable)")
# uv options naming a package index or a find-links location.
_UV_INDEX_OPTS = ("--index", "--index-url", "--extra-index-url", "--default-index",
                  "--find-links", "-f")
_EXPORTERS = frozenset({"export", "declare", "typeset", "readonly", "local"})
# A shell or interpreter with no script reads its code from stdin: a pipe
# (``| bash``), a here-doc (``python - <<EOS``), a redirection (``bash <
# f``) or a process substitution. The scan cannot read that code, so the
# command fails closed (default deny, M1).
_STDIN_INTERPRETERS = re.compile(r"(?:(?:ba|z|da|k|a)?sh|python[\d.]*|perl[\d.]*|ruby|node|php)$")
_INFO_OPTS = frozenset({"--version", "-V", "-VV", "--help", "-h", "-v"})
_READS_STDIN = "reads code from stdin (a pipe, a here-doc or a redirection), which the scan cannot read"
# Process substitution handed to a shell, ``source``/``.`` or an interpreter.
_PROCSUB_RE = re.compile(r"(?:^|[\s;&|(])(?:(?:ba|z|da|k|a)?sh|source|python[\d.]*|perl|ruby|node|\.)"
                      r"(?=\s)[^;&|]*?[<>]\(")
_PROCSUB_MSG = "process substitution feeds a shell or interpreter code the scan cannot read"
# A downloaded script handed straight to an interpreter.
_INTERP = r"(?:/\S*/)?(?:(?:ba|z|da|k)?sh|python\d*(?:\.\d+)?|perl|ruby|node)\b"
_REMOTE_SCRIPT = (
    re.compile(r"\b(?:curl|wget)\b[^|]*\|\s*(?:sudo\b(?:\s+-\S+)*\s+)?"
               r"(?:env\b(?:\s+\S+=\S*)*\s+)?" + _INTERP),
    re.compile(r"(?:^|[\s;&|(])(?:(?:ba|z|da|k)?sh|source|\.)\s+(?:-\S+\s+)*<\(\s*(?:curl|wget)\b"),
    re.compile(r"\b(?:(?:ba|z|da|k)?sh\s+(?:-\S+\s+)*-c|eval)\s+[\"']?\$\(\s*(?:curl|wget)\b"),
)
_SUBST = re.compile(r"\$\(([^()]*)\)|`([^`]*)`")


def _first_sub(args, value_opts=frozenset()):
    """``(index, subcommand)`` of the first non-option argument, or (None, None)."""
    i = 0
    while i < len(args):
        a = args[i]
        if a in value_opts:
            i += 2
            continue
        if not a.startswith("-"):
            return i, a
        i += 1
    return None, None


def _classify_pip(where, rest):
    i, sub = _first_sub(rest)
    cmd = "pip " + " ".join(rest)
    if sub == "install":
        try:
            _check_install(where, cmd)
        except AssertionError as e:
            return f"not installed from the hashed lock ({e})"
        return None
    if sub in ("download", "wheel"):
        return f"pip {sub} fetches unhashed packages"
    if sub == "sync":  # uv pip sync
        return None if "--require-hashes" in rest else "uv pip sync without --require-hashes"
    return False  # not an install


def _python_argv(args):
    """What a Python interpreter's *args* run, skipping interpreter options
    (``-u -I -B``, clusters such as ``-uB``, ``-W``/``-X`` values):
    ``("module", name, rest)``, ``("code", text)``, ``("stdin",)``,
    ``("script", index)`` or ``("none",)`` (T139 M3)."""
    i = 0
    while i < len(args):
        a = args[i]
        if a == "-":
            return ("stdin",)
        if a == "--":
            return ("script", i + 1) if i + 1 < len(args) else ("none",)
        if a.startswith("--"):  # --version, --help, --check-hash-based-pycs X
            i += 2 if a == "--check-hash-based-pycs" else 1
            continue
        if not a.startswith("-"):
            return ("script", i)
        for j, ch in enumerate(a[1:], 2):
            tail = a[j:]
            if ch in "mc":
                value = tail or (args[i + 1] if i + 1 < len(args) else None)
                after = i + 1 if tail else i + 2
                if value is None:
                    return ("none",)
                return ("module", value, args[after:]) if ch == "m" else ("code", value)
            if ch in "WX":
                if not tail:
                    i += 1  # the value is the next argument
                break
        i += 1
    return ("none",)


def _python_module(args):
    """``(module, args)`` for ``python [opts] -m module args``, else (None, None)."""
    got = _python_argv(args)
    return (got[1], got[2]) if got[0] == "module" else (None, None)


def _python_opts_end(args):
    got = _python_argv(args)
    return got[1] if got[0] == "script" else len(args)


# uv run options that take a value; --with* resolve packages outside uv.lock.
_UV_RUN_VALUE_OPTS = frozenset({
    "--python", "-p", "--directory", "--project", "--package", "--extra", "--group",
    "--only-group", "--no-group", "--env-file", "--index", "--index-url",
    "--extra-index-url", "--default-index", "--find-links", "-f", "--config-file",
    "--cache-dir", "--color", "--index-strategy", "--keyring-provider",
    "--resolution", "--prerelease", "--exclude-newer", "--link-mode",
    "--python-platform", "--refresh-package", "--reinstall-package",
    "--upgrade-package", "-P", "--no-binary-package", "--no-build-package"})
_UV_RUN_WITH = ("--with", "--with-editable", "--with-requirements")


def _uv_run_options(rest):
    """The ``uv run`` options in *rest*: the words before the command uv
    runs (so a ``--directory`` meant for that command is not counted)."""
    i = 0
    while i < len(rest):
        a = rest[i]
        if a == "--" or a in ("-m", "--module") or not a.startswith("-"):
            break
        i += 2 if a in _UV_RUN_VALUE_OPTS else 1
    return rest[:i]


def _uv_run(rest):
    """``(error, inner argv)`` for ``uv run`` options *rest*: an error when
    the environment is not the frozen lock or extra packages are added, and
    the command uv then runs (``-m mod`` becomes ``python -m mod``)."""
    locked, i = False, 0
    while i < len(rest):
        a = rest[i]
        if a == "--":
            i += 1
            break
        if any(a == w or a.startswith(w + "=") for w in _UV_RUN_WITH):
            return f"uv run {a.split('=', 1)[0]} resolves packages outside uv.lock", []
        if a in ("-m", "--module"):
            return (None if locked else "uv run without --frozen or --locked",
                    ["python", "-m"] + rest[i + 1:])
        if not a.startswith("-"):
            break
        if a in _LOCKED or a == "--no-sync":
            locked = True
        i += 2 if a in _UV_RUN_VALUE_OPTS else 1
    return (None if locked else "uv run without --frozen or --locked"), rest[i:]


def _uv_run_inner(argv):
    """The command ``uv [global opts] run [opts] CMD`` runs, or [] when
    *argv* is not ``uv run``."""
    if not argv or argv[0].rsplit("/", 1)[-1] != "uv":
        return []
    i, sub = _first_sub(argv[1:], _UV_VALUE_OPTS)
    return _uv_run(argv[i + 2:])[1] if sub == "run" else []


# A shell parameter expansion or command substitution: what it runs is
# decided on the runner, so the scan cannot check it (T139 M5).
_EXPANSION = re.compile(r"\$[A-Za-z_{(@*0-9!#?$-]|`")
_DYNAMIC = "command cannot be scanned (it is built from a variable, eval or a substitution)"
# A positional parameter as a whole word ("$@", $1, $*, ${@}, ${10}). As the
# command word it runs what the caller passed, so the scan checks the caller's
# arguments instead: every function defined next to it, ``set --``, and the
# arguments of a script or ``source`` call (T139 re-review M1).
_POSITIONAL = re.compile(r"\$(?:[@*0-9]|\{(?:[@*]|[0-9]+)\})")
_FUNC_DEF = re.compile(r"(?:^|[\s;&|({])(?:function\s+([A-Za-z_][\w.:-]*)"
                       r"|([A-Za-z_][\w.:-]*)\s*\(\s*\))")
_RUNS_ARGS = "runs its arguments as a command"


def _classify(where, argv):
    """None when *argv* installs only from the lockfile, an error string when
    it installs or resolves anything else, False when it installs nothing."""
    if not argv:
        return False
    cmd, args = argv[0].rsplit("/", 1)[-1], argv[1:]
    if _PY.match(cmd):
        mod, rest = _python_module(args)
        if mod is not None:
            if _PIP.match(mod):
                verdict = _classify_pip(where, rest)
                # A hashed install is still not pinned when ``python -m``
                # can import a committed pip/ package in place of pip (R5-1).
                if verdict is None and _python_m_unsafe(args):
                    return ("not installed from the hashed lock (python -m pip without -P or -I "
                            "imports pip from the checkout first)")
                return verdict
            return _classify(where, [mod] + rest)
        i = _python_opts_end(args)
        if args[i:i + 1] == ["setup.py"] and set(args[i + 1:]) & {"install", "develop"}:
            return "setup.py install resolves its own dependencies"
        return False
    if _PIP.match(cmd):
        return _classify_pip(where, args)
    if cmd == "uv":
        i, sub = _first_sub(args, _UV_VALUE_OPTS)
        if sub is None:
            return False
        rest = args[i + 1:]
        if sub == "pip":
            return _classify_pip(where, rest)
        if _uv_config_file(args):
            return "uv --config-file reads settings other than the committed ones"
        if sub in ("sync", "export") and _uv_index_opt(args) or \
                sub == "run" and _uv_index_opt(args[:i] + _uv_run_options(rest)):
            return f"uv {sub} names a package index or find-links location (fails closed)"
        if sub in ("sync", "export"):
            if _uv_other_project(args):
                return f"uv {sub} --directory/--project reads {_OTHER_PROJECT}"
            return None if _LOCKED & set(rest) else f"uv {sub} without --frozen or --locked"
        if sub == "run":
            err, inner = _uv_run(rest)
            if err:
                return err
            # uv run syncs the project it finds before running anything, so
            # --directory/--project elsewhere installs that uv.lock (T144
            # fix-forward). Global options and run's own options both count.
            if _uv_other_project(args[:i] + _uv_run_options(rest)):
                return f"uv run --directory/--project reads {_OTHER_PROJECT}"
            # The command uv runs is checked like any other (T139 M2).
            verdict = _classify(where, inner)
            return f"uv run wraps an install: {verdict}" if verdict else None
        if sub == "lock":
            return None if {"--check", "--locked"} & set(rest) else "uv lock re-resolves uv.lock"
        if sub in ("add", "remove", "build"):
            return f"uv {sub} resolves packages outside uv.lock"
        if sub == "tool":
            _, tsub = _first_sub(rest)
            return False if tsub in ("list", "dir") else f"uv tool {tsub} fetches an unpinned tool"
        return False
    if cmd in _RECIPE_RUNNERS:
        return f"{cmd} runs recipes the scan does not follow"
    if cmd in ("uvx", "npx", "bunx", "pip-sync", "easy_install"):
        return f"{cmd} installs packages outside uv.lock"
    if cmd == "pipx":
        _, sub = _first_sub(args)
        return False if sub in (None, "list", "environment") else f"pipx {sub} fetches an unpinned tool"
    if cmd in ("hatch", "pipenv", "rye", "pixi"):
        # Each builds and fills its own environment for nearly every verb
        # (``hatch run`` creates the env first), so all but a version or help
        # query fail closed (M1).
        _, sub = _first_sub(args)
        if sub is None and _INFO_OPTS & set(args) or sub in ("version", "help"):
            return False
        return f"{cmd} {sub or ''} builds an environment outside uv.lock".replace("  ", " ")
    if cmd in ("poetry", "pdm"):
        _, sub = _first_sub(args)
        if sub in ("install", "add", "sync", "update", "lock", "self", "env", "venv", "use"):
            return f"{cmd} {sub} does not install from uv.lock"
        return False
    if cmd in ("conda", "mamba", "micromamba"):
        _, sub = _first_sub(args)
        return f"{cmd} {sub} fetches unpinned packages" if sub in ("install", "create", "update", "env") else False
    if cmd == "npm":
        _, sub = _first_sub(args)
        return f"npm {sub} fetches from the npm registry" if sub in _JS_INSTALL else False
    if cmd in ("yarn", "pnpm", "bun"):
        _, sub = _first_sub(args)
        if sub is None and "--version" not in args or sub in _JS_INSTALL:
            return f"{cmd} {sub or 'install'} fetches from the npm registry"
        return False
    return False


# The lockfile uv reads is the one of the project it runs in: after ``cd``/
# ``pushd``, under a ``working-directory``, or with ``--directory``/
# ``--project``, a frozen sync, export or run takes some other uv.lock, or
# none (T144, T139 re-review 2). ``uv run`` syncs that project before it
# runs, so it is covered too (T144 fix-forward, 2026-11-02).
_OTHER_PROJECT = "another directory's uv.lock, not the committed one"
_ROOT_DIRS = (".", "./")


def _uv_other_project(args):
    """True when uv *args* point ``--directory``/``--project`` anywhere but
    the current directory."""
    for i, a in enumerate(args):
        for opt in ("--directory", "--project"):
            if a == opt:
                return i + 1 >= len(args) or args[i + 1] not in _ROOT_DIRS
            if a.startswith(opt + "="):
                return a.split("=", 1)[1] not in _ROOT_DIRS
    return False


def _uv_config_file(args):
    """True when uv *args* name a ``--config-file`` (M1)."""
    return any(a == "--config-file" or a.startswith("--config-file=") for a in args)


def _uv_index_opt(args):
    """True when uv *args* name an index or find-links location."""
    return any(a == o or a.startswith(o + "=") for a in args for o in _UV_INDEX_OPTS)


def _uv_lock_read(argv):
    """True when *argv* is ``uv sync``, ``uv export`` or ``uv run``, which
    read uv.lock from the directory they run in (``uv run`` syncs it first)."""
    if not argv or argv[0].rsplit("/", 1)[-1] != "uv":
        return False
    return _first_sub(argv[1:], _UV_VALUE_OPTS)[1] in ("sync", "export", "run")


def _command_option(args, short, long):
    """The value of ``-c CMD``/``--command CMD``/``--command=CMD`` in *args*."""
    for i, a in enumerate(args):
        if a in (short, long) and i + 1 < len(args):
            return args[i + 1]
        if a.startswith(long + "="):
            return a.split("=", 1)[1]
    return None


def _env_split_string(argv):
    """``argv`` with a leading ``-S STR``/``-SSTR``/``--split-string[=]STR``
    replaced by the words of STR, or None when it does not start with one."""
    a = argv[0]
    if a in ("-S", "--split-string"):
        value, rest = (argv[1] if len(argv) > 1 else ""), argv[2:]
    elif a.startswith("--split-string="):
        value, rest = a.split("=", 1)[1], argv[1:]
    elif a.startswith("-S"):
        value, rest = a[2:], argv[1:]
    else:
        return None
    try:
        return shlex.split(value) + rest
    except ValueError:
        return value.split() + rest


def _short_value_split(a, opts):
    """For a short-option cluster *a* (``-iC``, ``-Csub``): ``(letter,
    attached)`` of its first value-taking letter, the letter None when it has
    none. *attached* is True when the value is the rest of *a*."""
    letters = {o[1] for o in opts if len(o) == 2 and o[0] == "-" and o[1] != "-"}
    for j, ch in enumerate(a[1:], 1):
        if ch in letters:
            return ch, j + 1 < len(a)
    return None, False


def _unwrap(argv, info=None):
    """Drop ``VAR=x`` prefixes and wrappers such as ``sudo -H env X=1``.
    ``su -c CMD``, ``flock F -c CMD`` and ``env -S STR`` become the command
    they run (T139 re-review L2).

    *info*, when given, collects what the dropped words did to the command:
    ``assigned`` (variable names set by a prefix or ``env``) and ``chdir``
    (True after ``env -C``/``--chdir`` or ``sudo -D``/``--chdir``)."""
    argv = list(argv)
    info = {} if info is None else info
    info.setdefault("assigned", set())
    while argv:
        if _ASSIGN.match(argv[0]):
            info["assigned"].add(argv.pop(0).split("=", 1)[0])
            continue
        word = argv[0].rsplit("/", 1)[-1]
        if word in ("su", "runuser"):
            cmd = _command_option(argv[1:], "-c", "--command")
            return ["sh", "-c", cmd] if cmd is not None else argv
        opts = _WRAPPERS.get(word)
        if opts is None:
            break
        if argv.pop(0) == "function" and argv:
            argv.pop(0)  # the function name
        if argv and argv[0].isdigit():  # nice -n 5, timeout 30
            argv.pop(0)
        while argv and (argv[0].startswith("-") or _ASSIGN.match(argv[0])):
            a = argv[0]
            if _ASSIGN.match(a):
                info["assigned"].add(a.split("=", 1)[0])
                argv.pop(0)
                continue
            chdir = _CHDIR_OPTS.get(word)
            if chdir and (a == chdir[1] or a.startswith(chdir[1] + "=")):
                info["chdir"] = True
            split = _env_split_string(argv) if word == "env" else None
            if split is not None:
                argv = split  # env -S STR runs the words of STR
                break
            if word == "flock" and (a in ("-c", "--command") or a.startswith("--command=")):
                return ["sh", "-c", _command_option(argv, "-c", "--command") or ""]
            if a in opts:
                if chdir and a == "-" + chdir[0]:
                    info["chdir"] = True
                del argv[:2]
            elif not a.startswith("--") and len(a) > 2:
                # A short cluster: -iC DIR, -Csub. Its first value-taking
                # letter takes the rest of the word, or the next word.
                letter, attached = _short_value_split(a, opts)
                if chdir and letter == chdir[0]:
                    info["chdir"] = True
                del argv[:1 if letter is None or attached else 2]
            else:
                argv.pop(0)
        if word == "flock" and argv:
            argv.pop(0)  # the lock file or descriptor
            cmd = _command_option(argv, "-c", "--command")
            if cmd is not None:
                return ["sh", "-c", cmd]
    return argv


# A command substitution that is itself the command word, as _segments marks it.
_SUBST_WORD = "$("
# Words that name an installer (or a download), for the fail-closed rules on
# lines the scan cannot tokenize.
_INSTALLER_WORD = re.compile(
    r"(?<![\w.-])(?:pip[\d.]*|uvx?|pipx|poetry|pdm|conda|mamba|micromamba|npm|npx|yarn"
    r"|pnpm|bunx?|easy_install|setup\.py|curl|wget|eval|g?make|tox|nox|hatch|pipenv|rye|pixi)(?![\w-])")
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")


def _segments(line):
    """``(segments, parsed)``: the simple commands in one logical shell line,
    and False when the line could not be tokenized (unbalanced quotes)."""
    lex = shlex.shlex(line, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    parsed = True
    try:
        tokens = list(lex)
    except ValueError:  # unbalanced quotes: fall back to whitespace
        tokens, parsed = line.split(), False
    segs, cur, target = [], [], False
    for t in tokens:
        if target:  # the file or descriptor of a redirection
            target = False
            if t and not all(c in "();<>|&" for c in t):
                continue
        if t and all(c in "();<>|&" for c in t) and ("<" in t or ">" in t) and not t.endswith("("):
            # A redirection (>f, 2>&1, &>f, <f) does not end the command:
            # ``>/dev/null pip install x`` runs pip (T139 re-review L2).
            if cur and cur[-1].isdigit():
                cur.pop()  # the descriptor of 2>, 1>&
            target = True
        elif t and all(c in "();<>|&" for c in t):
            segs.append(cur)
            cur = []
        elif t == "$":
            # $( ... ) where a command word belongs: what runs is decided by
            # the substitution's output, so mark it (T139 M5).
            head = _unwrap(cur)
            if not head or head[0].rsplit("/", 1)[-1] == "eval":
                cur.append(_SUBST_WORD)
        else:
            cur.append(t)
    segs.append(cur)
    return [s for s in segs if s], parsed


def _quoted_starts(lines):
    """For each line, True when it starts inside a quoted string opened on an
    earlier line. Here-doc bodies and comments are skipped."""
    out, state, heredoc = [], None, None
    for line in lines:
        out.append(state is not None)
        if heredoc is not None:
            if line.strip() == heredoc:
                heredoc = None
            continue
        pending, i = None, 0
        while i < len(line):
            c = line[i]
            if state is None:
                if c == "#" and (i == 0 or line[i - 1] in " \t;&|("):
                    break
                if c == "\\":
                    i += 1
                elif c in "\"'":
                    state = c
                elif line.startswith("<<", i) and not line.startswith("<<<", i):
                    m = _HEREDOC.match(line, i)
                    if m:
                        pending = m.group(2)
            elif state == "'":
                if c == "'":
                    state = None
            elif c == "\\":
                i += 1
            elif c == '"':
                state = None
            i += 1
        if pending and state is None:
            heredoc = pending
    return out


_PY_CALL = re.compile(r"\b(?:subprocess|os\.system|os\.popen|os\.exec\w*|check_call"
                      r"|check_output|Popen|call)\b")


def _py_runs_word(line, word):
    """True when a Python line runs *word* as a command: a quoted argv
    element (``["make", "deps"]``) or a quoted command string on a line
    that calls subprocess or os.system."""
    w = re.escape(word)
    return bool(re.search(rf"[\"']{w}[\"']", line)
                or _PY_CALL.search(line) and re.search(rf"[\"']{w}\b", line))


# PEP 723 inline script metadata. ``uv run SCRIPT`` resolves its
# ``dependencies`` for the script, not from uv.lock (T139 re-review L3).
_PEP723 = re.compile(r"^# /// script\s*$", re.M)
# pip driven from Python rather than run as a command: ``pip.main([...])``,
# ``pip._internal``, ``import pip`` (T139 re-review L4).
_PIP_IN_PROCESS = re.compile(
    r"\b(?:import\s+pip\b|from\s+pip(?:\.\w+)*\s+import\b|pip\.main\b|pip\._internal\b"
    r"|__import__\(\s*[\"']pip[\"'])")


def _sets_uv_location(env):
    """True when a step, job or workflow ``env:`` mapping sets a uv location
    or settings variable (any value, M1)."""
    return isinstance(env, dict) and any(str(k) in _UV_LOCATION_VARS for k in env)


def _join_continuations(text):
    """*text* with every backslash-newline removed, as bash removes it: the
    two lines join with nothing between them, so ``--out\\`` and ``put=x``
    are the one word ``--output=x`` (wave-6 1c re-review 4, R4-1). Joining
    with a blank instead split such a word in two for the readers below."""
    return text.replace("\\\n", "")


class _Scan:
    def __init__(self, root):
        self.root = root.resolve()
        self.report = {}
        # Commands whose arguments run as a command: functions defined in a
        # text that runs a positional parameter, and ``set`` (T139 re-review).
        self.runners = set()
        # True once the current step has run cd or pushd: a relative -r path
        # after it is not the repository's lock export (T139 re-review L1).
        self.moved = False
        # True when the current step runs under a working-directory (its own,
        # or the job's or workflow's default) other than the root (T144).
        self.workdir = False
        # True while the current step runs with a uv location or settings
        # variable in its environment: an ``env:`` mapping, or an export or
        # assignment earlier in the step (T144 fix-forward 2, M1).
        self.uv_env = False
        # Per command, set by shell() from what _unwrap dropped: the command
        # runs after ``env -C``, or with a uv variable as a prefix.
        self.seg_chdir = False
        self.seg_uv_env = False

    def runs_positional(self, text):
        """True when *text* runs a positional parameter as a command: as the
        command word, through eval or ``sh -c``, or by forwarding it to a
        command that already runs its arguments."""
        for line in _join_continuations(text).split("\n"):
            for seg in _segments(line)[0]:
                argv = _unwrap(seg)
                if not argv:
                    continue
                name = argv[0].rsplit("/", 1)[-1]
                if _POSITIONAL.fullmatch(argv[0]):
                    return True
                if (name == "eval" or name in _SHELLS or name in self.runners) and any(
                        _POSITIONAL.search(a) for a in argv[1:]):
                    return True
        return False

    def located(self, argv, verdict, base):
        """*verdict* for *argv*, refused when a lockfile-only install reads its
        file from somewhere other than the repository root: ``-r`` under a
        working-directory or after cd/pushd (T139 re-review L1), and uv
        sync/export there (T144)."""
        if verdict is not None:
            return verdict
        if self.seg_chdir:
            # env -C/--chdir or sudo -D: every lockfile-only install (pip -r,
            # the project-only pip form, uv sync/export/run) then reads some
            # other directory (M1).
            return "runs after env --chdir or sudo --chdir, not from the repository root"
        if (self.uv_env or self.seg_uv_env) and argv and argv[0].rsplit("/", 1)[-1] in ("uv", "uvx"):
            return _UV_VAR_SET
        if base.resolve() != self.root and _requirement_files(argv):
            # tests/hosted-dev.lock under another working-directory is some
            # other file, not the checked lock export.
            return "-r is read relative to a working-directory, not the repository root"
        if (self.moved or self.workdir) and _requirement_files(argv):
            return "-r is read after cd or pushd or under a working-directory, not from the repository root"
        if (self.moved or self.workdir or base.resolve() != self.root) and _uv_lock_read(argv):
            return (f"uv after cd or pushd or under a working-directory reads {_OTHER_PROJECT}")
        return None

    def check_args(self, shown, args, entry, chain, base):
        """The arguments of a command that runs them (a ``"$@"`` wrapper, a
        script that runs ``"$@"``, ``set --``, the words after an ``sh -c``
        script): check them as a command, and fail closed when they name an
        installer the check does not decide."""
        where = " -> ".join(chain)
        if args and _EXPANSION.search(args[0]) and not _POSITIONAL.fullmatch(args[0]):
            entry.installs.append(Finding(where, shown, f"{_RUNS_ARGS}: {_DYNAMIC}"))
            return
        for i in range(len(args)):
            inner = _unwrap(args[i:])
            verdict = self.located(inner, _classify(where, inner), base)
            if verdict is not False:
                entry.installs.append(Finding(
                    where, shown, None if verdict is None else f"{_RUNS_ARGS}: {verdict}"))
                return
        if any(_INSTALLER_WORD.fullmatch(a.rsplit("/", 1)[-1]) for a in args):
            entry.installs.append(Finding(
                where, shown, f"{_RUNS_ARGS} and names an installer the scan cannot check"))

    def label(self, path):
        path = path.resolve()
        if path.parent == self.root / ".github" / "workflows":
            return path.name
        try:
            return path.relative_to(self.root).as_posix()
        except ValueError:
            return path.name

    def _resolve(self, uses, action):
        target = (self.root / uses.split("@", 1)[0]).resolve()
        if not target.is_relative_to(self.root):
            return None
        if action:
            return next((target / f for f in ("action.yml", "action.yaml")
                         if (target / f).is_file()), None)
        return target if target.is_file() else None

    def workflow(self, path, entry, chain, seen):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        run = (doc.get("defaults") or {}).get("run") or {}
        default, default_wd = run.get("shell"), run.get("working-directory")
        wf_env = _sets_uv_location(doc.get("env"))
        for job in (doc.get("jobs") or {}).values():
            if not isinstance(job, dict):
                continue
            uses = job.get("uses")
            if isinstance(uses, str) and uses.startswith("./"):
                entry.steps += 1
                self.local(uses, False, entry, chain, seen)
            run = (job.get("defaults") or {}).get("run") or {}
            shell = run.get("shell", default)
            # A job's default working-directory replaces the workflow's.
            wd = run.get("working-directory", default_wd)
            env = wf_env or _sets_uv_location(job.get("env"))
            self.steps(job.get("steps") or [], shell, entry, chain, seen, wd, env)

    def action(self, path, entry, chain, seen, env=False):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        self.steps((doc.get("runs") or {}).get("steps") or [], None, entry, chain, seen, env=env)

    def local(self, uses, action, entry, chain, seen, env=False):
        target = self._resolve(uses, action)
        if target is None:
            kind = "local action" if action else "local reusable workflow"
            entry.installs.append(Finding(" -> ".join(chain), uses, f"{kind} not found"))
            return
        if target in seen:
            return
        sub = chain + [self.label(target)]
        if action:
            # A composite action's steps run with the calling step's env.
            self.action(target, entry, sub, seen | {target}, env)
        else:
            self.workflow(target, entry, sub, seen | {target})

    def steps(self, steps, shell, entry, chain, seen, workdir=None, env=False):
        for step in steps:
            if not isinstance(step, dict):
                continue
            entry.steps += 1
            self.moved = False  # each step starts a new shell
            step_env = env or _sets_uv_location(step.get("env"))
            uses = step.get("uses")
            if isinstance(uses, str) and uses.startswith("./"):
                self.local(uses, True, entry, chain, seen, step_env)
            # The nested action's steps reset the per-step state; set it
            # again for this step's own run text.
            self.moved, self.uv_env = False, step_env
            run = step.get("run")
            if run is None:
                continue
            base = self.root / str(step.get("working-directory") or workdir or ".")
            self.workdir = base.resolve() != self.root
            if str(step.get("shell", shell) or "").startswith("python"):
                self.python(str(run), entry, chain, seen, base)
            else:
                unread = _unmodelled(str(run))
                if unread and _INSTALLER_WORD.search(str(run)):
                    # A backslash, a mid-line # or a non-ASCII separator can
                    # hide an install from the line reader (N-1).
                    entry.installs.append(Finding(" -> ".join(chain), unread[0],
                                                  "the scan cannot read this step the way bash does"))
                self.shell(str(run), entry, chain, seen, base)

    def shell(self, text, entry, chain, seen, base):
        where = " -> ".join(chain)
        if self.runs_positional(text):
            self.runners |= {a or b for a, b in _FUNC_DEF.findall(text)} | {"set"}
        if "GITHUB_ENV" in text and _UV_LOCATION_RE.search(text):
            # GITHUB_ENV sets the variable for every later step of the job.
            entry.installs.append(Finding(where, "GITHUB_ENV",
                                          f"sets a uv location or settings variable for later steps; {_UV_VAR_SET}"))
        lines = _join_continuations(text).split("\n")  # bash splits on \n only (N-1)
        for line, in_quote in zip(lines, _quoted_starts(lines)):
            if not line.strip() or line.lstrip().startswith("#") and not in_quote:
                continue
            segs, parsed = _segments(line)
            if (in_quote or not parsed) and _INSTALLER_WORD.search(line):
                # A quote spanning lines or an unbalanced line: the words
                # below may run, but the scan cannot tell which (T139).
                entry.installs.append(Finding(where, line.strip(),
                                              "line cannot be tokenized (unbalanced or multi-line quote)"))
            if any(r.search(line) for r in _REMOTE_SCRIPT):
                entry.installs.append(Finding(where, line.strip(), "runs a downloaded script"))
            if not in_quote and _PROCSUB_RE.search(line):
                entry.installs.append(Finding(where, line.strip(), _PROCSUB_MSG))
            for seg in segs:
                for word in seg:  # $(...) and `...` inside a word
                    for m in _SUBST.finditer(word):
                        self.shell(m.group(1) or m.group(2) or "", entry, chain, seen, base)
                info = {}
                argv = _unwrap(seg, info)
                uv_vars = bool(info["assigned"] & _UV_LOCATION_VARS)
                if not argv and uv_vars:
                    # A bare assignment: exported now or later in the step,
                    # it reaches every uv command after it. Fail closed.
                    self.uv_env = True
                self.seg_chdir, self.seg_uv_env = bool(info.get("chdir")), uv_vars
                try:
                    self.command(argv, entry, chain, seen, base)
                finally:
                    self.seg_chdir = self.seg_uv_env = False

    def python(self, text, entry, chain, seen, base):
        # Commands in Python appear as strings or argv lists; flatten them to
        # words and look for an installer anywhere on the line.
        where = " -> ".join(chain)
        for line in text.splitlines():
            if _PIP_IN_PROCESS.search(line):
                entry.installs.append(Finding(where, line.strip(), "imports pip, which can install in-process"))
                continue
            words = re.sub(r"[\[\](){},\"'=+]", " ", line).split()
            for i, w in enumerate(words):
                if w in _RECIPE_RUNNERS and not _py_runs_word(line, w):
                    continue  # "make sure", "just a task": prose, not a call
                verdict = _classify(where, words[i:])
                if verdict is not False:
                    entry.installs.append(Finding(where, " ".join(words[i:]), verdict))
                    break

    def command(self, argv, entry, chain, seen, base):
        if not argv:
            return
        where = " -> ".join(chain)
        name = argv[0].rsplit("/", 1)[-1]
        # A command word from a variable, a substitution or an alias, or an
        # eval'd string: fail closed rather than guess what runs (T139 M5).
        if _POSITIONAL.fullmatch(argv[0]):
            # Runs what its caller passed; the caller's arguments are checked
            # where the function, script or ``set --`` is called.
            return
        if argv[0] == _SUBST_WORD or _EXPANSION.search(argv[0]):
            entry.installs.append(Finding(where, shlex.join(argv), _DYNAMIC))
            return
        if name == "alias" and any("=" in a for a in argv[1:]):
            entry.installs.append(Finding(where, shlex.join(argv), "alias hides the command it runs"))
            return
        if name == "eval":
            # Fail closed on any eval (M1); its literal text is still checked
            # so the finding names an installer when there is one.
            entry.installs.append(Finding(where, shlex.join(argv),
                                          "eval runs a string the scan does not treat as a command"))
            self.shell(" ".join(argv[1:]), entry, chain, seen, base)
            return
        if name in _EXPORTERS and any(
                _UV_LOCATION_RE.fullmatch(a.split("=", 1)[0]) for a in argv[1:]):
            # export/declare -x UV_PROJECT=...: every later uv command of the
            # step, and the scripts it calls, see it (M1).
            self.uv_env = True
            return
        if name == "find":
            # find -exec CMD ... ; runs CMD for each match.
            for i, a in enumerate(argv):
                if a in ("-exec", "-execdir", "-ok", "-okdir"):
                    inner = argv[i + 1:]
                    end = next((j for j, w in enumerate(inner) if w in (";", "+")), len(inner))
                    self.command(_unwrap(inner[:end]), entry, chain, seen, base)
            return
        if name in ("cd", "pushd"):
            self.moved = True
        verdict = self.located(argv, _classify(where, argv), base)
        if verdict is not False:
            entry.installs.append(Finding(where, shlex.join(argv), verdict))
            inner = _uv_run_inner(argv)
            if inner and inner[0].endswith(".py"):
                # uv run --frozen s.py: uv runs the script itself and reads
                # its inline metadata.
                self.script(inner[0], entry, chain, seen, base, inner[1:], uv_run=True)
            elif inner:  # uv run --frozen bash ci/x.sh: follow what uv runs
                self.command(_unwrap(inner), entry, chain, seen, base)
            return
        name, args = argv[0].rsplit("/", 1)[-1], argv[1:]
        if name in self.runners:
            if name != "set":
                self.check_args(shlex.join(argv), args, entry, chain, base)
            elif "--" in args or args and not args[0].startswith(("-", "+")):
                rest = args[args.index("--") + 1:] if "--" in args else args
                self.check_args(shlex.join(argv), rest, entry, chain, base)
            return
        script, script_args = None, []
        if name in _SHELLS or name in ("source", "."):
            i = 0
            while i < len(args) and args[i].startswith(("-", "+")):
                # Short-option clusters: -ec runs a command, -eo takes a value.
                if re.fullmatch(r"-[a-zA-Z]*c", args[i]) and i + 1 < len(args):
                    self.shell(args[i + 1], entry, chain, seen, base)
                    if self.runs_positional(args[i + 1]):
                        # The words after the script are its $0, $1, ...:
                        # bash -c '"$@"' _ pip install x runs them (T144).
                        self.check_args(shlex.join(argv), args[i + 2:], entry, chain, base)
                    return
                i += 2 if re.fullmatch(r"[-+][a-zA-Z]*o", args[i]) else 1
            script = args[i] if i < len(args) else None
            script_args = args[i + 1:]
            reads_stdin = script is None or script == "-" or any(
                re.fullmatch(r"-[a-zA-Z]*s[a-zA-Z]*", a) for a in args[:i])
            if reads_stdin and not _INFO_OPTS & set(args):
                msg = "source with no file reads nothing the scan can check" \
                    if name in ("source", ".") and script is None else _READS_STDIN
                entry.installs.append(Finding(where, shlex.join(argv), msg))
                return
        elif _PY.match(name):
            got = _python_argv(args)
            if got[0] in ("stdin", "none") and not _INFO_OPTS & set(args):
                entry.installs.append(Finding(where, shlex.join(argv), _READS_STDIN))
                return
            if got[0] == "code":
                if _EXPANSION.search(got[1]):
                    entry.installs.append(Finding(where, shlex.join(argv), _DYNAMIC))
                    return
                self.python(got[1], entry, chain, seen, base)
                return
            script = args[got[1]] if got[0] == "script" and got[1] < len(args) else None
        elif _STDIN_INTERPRETERS.match(name) and not args:
            # perl, ruby, node, php with no script read it from stdin.
            entry.installs.append(Finding(where, shlex.join(argv), _READS_STDIN))
            return
        elif "/" in argv[0] and not argv[0].startswith("/"):
            script, script_args = argv[0], args
        if script is not None:
            self.script(script, entry, chain, seen, base, script_args)

    def script(self, ref, entry, chain, seen, base, args=(), uv_run=False):
        where = " -> ".join(chain)
        path = None if "$" in ref else (base / ref).resolve()
        if path is None or not path.is_relative_to(self.root) or not path.is_file():
            entry.installs.append(Finding(where, ref, "script cannot be scanned (not in the repository)"))
            return
        if path in seen:
            return
        sub, seen = chain + [self.label(path)], seen | {path}
        text = path.read_text(encoding="utf-8", errors="replace")
        if uv_run and _PEP723.search(text):
            entry.installs.append(Finding(" -> ".join(sub), ref,
                                          "uv run resolves the script's inline dependencies outside uv.lock"))
        if path.suffix == ".py" or _PY.search(text.split("\n", 1)[0]):
            self.python(text, entry, sub, seen, self.root)
        else:
            self.shell(text, entry, sub, seen, self.root)
            if self.runs_positional(text):
                # The script runs "$@": what the caller passed is the command.
                self.check_args(f"{ref} {shlex.join(list(args))}".strip(), list(args), entry, chain, base)


def _scan(root=ROOT, workflows=None):
    """``{label: FileReport}`` for every workflow and composite action under
    *root* (or the given *workflows*). Fails when there is nothing to scan."""
    scan = _Scan(root)
    if workflows is None:
        workflows = _workflow_files(scan.root / ".github" / "workflows")
    act_dir = scan.root / ".github" / "actions"
    actions = sorted(act_dir.rglob("action.y*ml")) if act_dir.is_dir() else []
    assert workflows or actions, f"no workflow or action found under {root}"
    for path in workflows:
        path = Path(path).resolve()
        entry = scan.report.setdefault(scan.label(path), FileReport())
        scan.workflow(path, entry, [scan.label(path)], frozenset({path}))
    for path in actions:
        path = path.resolve()
        entry = scan.report.setdefault(scan.label(path), FileReport())
        scan.action(path, entry, [scan.label(path)], frozenset({path}))
    return scan.report


def _violations(report):
    seen, out = set(), []
    for entry in report.values():
        for f in entry.installs:
            if f.error and (f.where, f.command) not in seen:
                seen.add((f.where, f.command))
                out.append(f)
    return out


# --- the allowlist: the only shapes a hosted workflow may use -----------------
#
# Wave-6 1c re-review round 3. Every review round of _scan above found new
# forms it missed (a custom ``shell:``, ``container.env``, a non-literal
# GITHUB_ENV write, a run-time rewrite of uv.lock, a wrapper or interpreter it
# had no rule for). That is the failure pattern of the T79 denylist, fixed
# there by going default-deny; _policy does the same here. A hosted workflow
# passes only when each of these is on an allowlist:
#
# - ``shell:`` (workflow, job or step) is absent or exactly ``bash``.
# - ``uses:`` names an action pinned by full SHA, listed in actions.lock and
#   in ALLOWED_ACTION_INPUTS with each ``with:`` input it is given. Local
#   actions, docker actions and reusable workflows fail unless listed in
#   ALLOWED_LOCAL_USES with a reason; a listed local composite action or
#   reusable workflow is then checked by these same rules.
# - every ``env:`` key (workflow, job, step, container) and its value are in
#   ALLOWED_ENV; UV_*, PIP_*, PYTHON* and PATH can never be set (env-never),
#   whatever ALLOWED_ENV says.
# - every write to GITHUB_ENV/PATH/OUTPUT/STATE/STEP_SUMMARY is ``echo
#   KEY=VALUE >> "$FILE"`` with (FILE, KEY) and VALUE in ALLOWED_GITHUB_WRITES
#   (empty: the workflows need none), and no other text names those files.
# - each ``run:`` line splits into simple commands joined by ``&&``, ``||``,
#   ``;`` or ``|``; no subshell, group, background, here-doc, input
#   redirection, expansion or substitution. Output goes only to /dev/null or
#   an allowlisted GITHUB file, so no command can write uv.lock, uv.toml,
#   pyproject.toml, a requirements file or .python-version.
# - each command's program is in ALLOWED_PROGRAMS and its arguments pass that
#   program's rule: git read-only verbs; uv sync/export/run/lock with
#   --frozen or --locked at the repository root and listed options only;
#   python -m pip (the hashed lock form or the project-only form) or
#   python -m pytest; echo, test, true, false, set (shell options), umask 022.
# - every ``python -m`` (direct or through ``uv run``) carries ``-P`` or
#   ``-I`` (sys-path): without them Python puts the working directory, the
#   checkout, first on sys.path, so a committed ``pip/__main__.py`` would
#   run in place of pip (wave-6 1c re-review round 5, R5-1).
# - no word holds a glob, brace or tilde character: bash would expand it
#   before the program runs (``git diff {--output=uv.lock,x}``), so the words
#   the rules read would not be the words that run.
# - no install (pip install, uv sync, a syncing uv run) follows, in the same
#   job, a command that runs repository code (pytest, uv run, or any install
#   of the project itself: pip install -e ./., uv sync without
#   --no-install-project, uv pip install, which run its build backend): that
#   code can rewrite uv.lock or tests/hosted-dev.lock before the install reads
#   it (order).
# - ``run:`` text holds only printable ASCII and ``\n``, a backslash only as
#   one trailing line continuation (not on a comment line, not in a quote, not
#   on the last line), and ``#`` only as a line's first non-blank character
#   (lexical). The line reader does not model bash's escapes and comments in
#   full, so it refuses them; a differential test runs every corpus body
#   under real bash with recording stubs and checks bash would run only the
#   commands the rules judged.
# - the triggers are in ALLOWED_EVENTS (pull_request_target, workflow_run and
#   any other need ALLOWED_PRIVILEGED_EVENTS with a reason; events); token
#   permissions are ``{}``, ``read-all`` or known scopes at read/none (write
#   needs ALLOWED_WRITE_PERMISSIONS; permissions); ``runs-on`` is one label in
#   ALLOWED_RUNNERS (runs-on). ``permissions:`` must be set at workflow
#   level or on every job (R4-3): absent, the token gets the default.
# - the YAML has no duplicate key, anchor, alias or merge key: GitHub's
#   parser and PyYAML need not resolve them the same way (yaml). ``on``,
#   ``"on"``, ``'on'`` and YAML 1.1 True are one key; a key YAML 1.1 reads
#   as a boolean and text that does not load are refused too (R4-4).
# - the raw file holds only printable ASCII and \n (bytes): PyYAML breaks
#   lines at \r, U+0085, U+2028 and U+2029, bash does not (R4-4). A key
#   of the wrong type is a finding, never an exception.
# - the repository root has no uv.toml or .python-version, and pyproject's
#   [tool.uv] sets only ALLOWED_TOOL_UV_KEYS (a frozen sync still reads them).
# - workflow, job and step keys are in the lists below (no container or
#   services; ``working-directory`` is absent or the root). The one
#   ``strategy`` allowed is the unit-h matrix that the scanned root's
#   ALLOWED_STRATEGY_REGISTRY generates, verbatim, with fail-fast off (T56).
#
# The allowlist is what the repository's workflows need today
# (test-roots.yml, public-lint.yml, ci.yml, changelog.yml); widen it in
# review, entry by entry, with the reason. T56 added the unit-h strategy and
# the two expression values in ALLOWED_ENV.

ALLOW_RULES = ("shell", "uses", "env-never", "env-key", "keys", "working-directory",
               "syntax", "program", "args", "redirect", "github-file", "config", "order",
               "lexical", "permissions", "runs-on", "events", "yaml", "bytes", "sys-path",
               "redirect-fd", "workflow-files")
ALLOWED_SHELLS = frozenset({"bash"})
# Local actions (./path), docker actions (docker://...) and reusable
# workflows a hosted job may use, each with the reason it was allowed.
ALLOWED_LOCAL_USES = {}
# The M2 merge-queue trigger (T145; design 5.6 "M2 trust conditions", 8.2).
# Its two jobs are hosted, but neither installs a package nor runs
# repository code: the caller is one reusable-workflow call, and the
# queue job checks out nothing and runs one step (curl for the OIDC token,
# then the AWS CLI for sts and lambda). The allowlist does not model that
# step (an id-token grant, an environment, a secret, bash tests, curl, aws),
# and widening its program rules would widen them for every hosted job. So
# each job is exempt only as reviewed: the caller matched verbatim, the
# queue job pinned by the sha256 of its whole mapping (_job_digest). Any
# edit fails test_the_repository_workflows_pass_the_allowlist until it is
# reviewed and re-pinned here. test/ci/test_workflow_policy.py holds the
# job's own rules (the T145 tests).
ALLOWED_QUEUE_CALLER = {
    "file": "merge-queue-dispatch.yml",
    "events": frozenset({"merge_group"}),
    "job": {"permissions": {"id-token": "write"},
            "uses": "aws/neptune-memory/.github/workflows/trusted-dispatch.yml@main"},
    "reason": "the M2 caller: one uses: call of main's trusted-dispatch.yml, no steps (T145)",
}
ALLOWED_QUEUE_JOB = {
    "file": "trusted-dispatch.yml",
    "events": frozenset({"workflow_call"}),
    "job_id": "dispatch",
    # Re-pinned 2026-11-05: the step also masks the access key id (wave-7
    # b2 review L6).
    "sha256": "c5ef13292f51cdcc17a9fe582f8d0ee77ea7bb4e6d4aa6a80abcb559639c96d4",
    "reason": "the M2 queue step: OIDC token, sts assume-role 900 s, broker queue invoke; "
              "no checkout, no install, no repository code (T145)",
}


def _job_digest(job):
    """sha256 of a job mapping, key order and YAML layout removed."""
    return hashlib.sha256(json.dumps(job, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _event_set(on):
    if isinstance(on, str):
        return frozenset({on})
    return frozenset(e for e in on if isinstance(e, str)) if isinstance(on, (list, dict)) else frozenset()


def _queue_exempt(root, path, on, jid, job):
    """True when *job* is one of the two reviewed M2 queue jobs, exactly."""
    path = Path(path).resolve()
    if path.parent != Path(root).resolve() / ".github" / "workflows":
        return False
    events = _event_set(on)
    c, q = ALLOWED_QUEUE_CALLER, ALLOWED_QUEUE_JOB
    if path.name == c["file"] and events == c["events"] and job == c["job"]:
        return True
    return (path.name == q["file"] and events == q["events"] and jid == q["job_id"]
            and isinstance(job, dict) and _job_digest(job) == q["sha256"])
# Remote actions and the inputs each may take; a value must pass its check.
ALLOWED_ACTION_INPUTS = {
    "actions/checkout": {
        "persist-credentials": lambda v: v is False,
        "fetch-depth": lambda v: type(v) is int and v >= 0,
    },
    "actions/setup-python": {
        "python-version": lambda v: isinstance(v, str) and re.fullmatch(r"3\.\d{1,2}", v) is not None,
    },
}
# env: keys a workflow, job, step or container may set, with their values.
# Two values are expressions, each matched exactly (T56):
# - NM_UNIT_H_GROUP carries ci.yml's unit-h matrix group to
#   tests/hosted_lanes.py; run: may not read an expression, and the matrix
#   it reads is pinned to the one the registry generates
#   (ALLOWED_STRATEGY_REGISTRY).
# - GITHUB_TOKEN is the job's own token for changelog_field.py's label
#   lookups (T165). The token can do only what the job's permissions grant,
#   and the permissions rule refuses write; no secret is ever allowed.
ALLOWED_ENV = {"NM_H_PROMOTION": frozenset({"1"}),
               "NM_UNIT_H_GROUP": frozenset({"${{ matrix.group }}"}),
               "GITHUB_TOKEN": frozenset({"${{ github.token }}"})}
# The only job strategy a hosted workflow may use (T56): fail-fast off and
# the unit-h matrix that this registry at the repository root generates
# (tests/registry_gen.py unit_h_matrix, this checkout's generator; the
# matrix is never committed), verbatim, so a matrix value is registry output
# and never author text (no include:, exclude:, expression or other key).
ALLOWED_STRATEGY_REGISTRY = "tests/registry.toml"


def _generated_matrix(root):
    """The ``matrix`` block the registry under ``root`` generates, or None
    when it has no registry or the registry cannot generate one. The code
    is this checkout's generator; only the input comes from ``root``."""
    import importlib.util

    path = Path(root) / ALLOWED_STRATEGY_REGISTRY
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("_hip_registry_gen", ROOT / "tests" / "registry_gen.py")
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    try:
        return gen.unit_h_matrix(tomllib.loads(path.read_text(encoding="utf-8")))["matrix"]
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
# (GITHUB file variable, KEY) -> the literal values ``echo KEY=VALUE`` may write.
ALLOWED_GITHUB_WRITES = {}
ALLOWED_TOOL_UV_KEYS = frozenset({"cache-keys"})
# Triggers a hosted workflow may use (N-3). pull_request_target and
# workflow_run run with the base repository's token and secrets on code a
# fork controls; they, and any other event, need an entry in
# ALLOWED_PRIVILEGED_EVENTS with the reason.
ALLOWED_EVENTS = frozenset({"pull_request", "push", "merge_group", "schedule",
                            "workflow_dispatch", "workflow_call"})
ALLOWED_PRIVILEGED_EVENTS = {}
# GITHUB_TOKEN permissions (N-3): ``{}``, ``read-all``, or a mapping of known
# scopes to ``read`` or ``none``. ``write`` needs an entry in
# ALLOWED_WRITE_PERMISSIONS (scope -> reason); write-all is never allowed.
ALLOWED_PERMISSION_STRINGS = frozenset({"read-all"})
ALLOWED_WRITE_PERMISSIONS = {}
_PERMISSION_SCOPES = frozenset({"actions", "attestations", "checks", "contents", "deployments",
                                "discussions", "id-token", "issues", "models", "packages", "pages",
                                "pull-requests", "repository-projects", "security-events",
                                "statuses"})
# GitHub-hosted runner labels a job may name (N-3); a self-hosted runner
# keeps state between jobs and is outside this check's threat model.
ALLOWED_RUNNERS = frozenset({"ubuntu-latest", "ubuntu-24.04", "ubuntu-22.04"})
_GITHUB_FILE_RE = re.compile(r"\bGITHUB_(?:ENV|PATH|OUTPUT|STATE|STEP_SUMMARY)\b")
_GITHUB_TARGET = re.compile(r"\$\{?(GITHUB_(?:ENV|PATH|OUTPUT|STATE|STEP_SUMMARY))\}?")
_NEVER_ENV = re.compile(r"(?:UV_|PIP_|PYTHON).*|PATH", re.I)
_WORKFLOW_KEYS = frozenset({"name", "run-name", "on", True, "permissions", "defaults", "env",
                            "jobs", "concurrency"})
_JOB_KEYS = frozenset({"name", "runs-on", "timeout-minutes", "permissions", "steps", "if",
                       "needs", "env", "defaults", "concurrency", "continue-on-error"})
_CALLER_JOB_KEYS = frozenset({"name", "uses", "with", "if", "needs", "permissions"})
_STEP_KEYS = frozenset({"name", "id", "if", "uses", "with", "run", "shell", "env",
                        "working-directory", "timeout-minutes", "continue-on-error"})
_ROOT_WD = (None, ".", "./")
_SHA_USES = re.compile(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_./-]+)?)@([0-9a-f]{40})")
_OPS = frozenset("();<>|&")
# The descriptor-prefixed redirections the allowlist carries (R5-2); any
# other ``N>``/``N>>``/``N>&`` is refused (redirect-fd).
ALLOWED_FD_REDIRECTS = frozenset({("2", ">&", "1"), ("1", ">&", "2"), ("2", ">", "/dev/null")})
# A number attached to a redirection operator: bash reads it as the
# descriptor. ``2 >x`` (a blank) or ``"2">x`` (quoted) is an argument.
# A word start: after a blank or an operator, but not the target of >&
# (``2>&1 >x`` holds no number before the second redirection).
_WORD_START = r"(?:^|(?<=[\s;|()])|(?<=[^>]&))"
_FD_ATTACHED = re.compile(_WORD_START + r"(\d+)(>>|>&|>)")
_FD_AMBIGUOUS = re.compile(_WORD_START + r"\d+[ \t]+[<>&]|\d['\"]+[ \t]*[<>&]")


def _fd_attached(raw, pairs, pair):
    """Whether the next number-before-redirection *pair* the reader met is
    attached in *raw* (bash's descriptor), given the attached *pairs* still
    unmatched in the line (consumed in order). shlex splits ``2>`` and
    ``2 >`` alike, so the raw text decides (R5-2)."""
    if pairs and pairs[0] == pair:
        pairs.pop(0)
        return True
    return False
_SEPARATORS = frozenset({"&&", "||", ";", "|"})


def _env_never(key):
    """True for a variable no hosted env: may set (UV_*, PIP_*, PYTHON*, PATH)."""
    return bool(_NEVER_ENV.fullmatch(str(key)))


# --- per-program argument rules: None when allowed, else the reason ----------

_GIT_READ_VERBS = frozenset({"status", "diff", "log", "show", "rev-parse", "ls-files",
                             "merge-base", "describe", "cat-file", "--version"})
_GIT_WRITE_OPTS = ("--output", "--ext-diff", "--textconv", "--exec", "--upload-pack",
                   "--open-files-in-pager")


def _git_args(args):
    if not args or args[0] not in _GIT_READ_VERBS:
        return f"git {args[0] if args else ''} is not a read-only verb (or a global option precedes it)".strip()
    bad = [a for a in args[1:] if a.startswith(_GIT_WRITE_OPTS)]
    return f"git option {bad[0]} writes a file or runs a command" if bad else None


def _set_args(args):
    i = 0
    while i < len(args):
        a = args[i]
        if re.fullmatch(r"[-+][eux]+", a):
            i += 1
        elif re.fullmatch(r"-[eux]*o", a) and args[i + 1:i + 2] == ["pipefail"]:
            i += 2
        else:
            return f"set {a} is not a shell option on the allowlist (-e, -u, -x, -o pipefail)"
    return None


_PIP_QUIET = frozenset({"-q", "--quiet", "--disable-pip-version-check"})
_PIP_TAKES_VALUE = frozenset({"-r", "--only-binary", "-e"})
_PIP_LOCK_FORM = sorted([("--require-hashes",), ("--no-deps",), ("--only-binary", ":all:"),
                         ("-r", "tests/hosted-dev.lock")])
_PIP_PROJECT_FORMS = (sorted([("--no-deps",), ("--no-build-isolation",), ("-e", ".")]),
                      sorted([("--no-deps",), ("--no-build-isolation",), (".",)]))


def _pip_form(rest):
    """``"lock"`` for the hashed lock form of ``pip install`` *rest*,
    ``"project"`` for the project-only form, else None."""
    items, rest = [], [a for a in rest if a not in _PIP_QUIET]
    i = 0
    while i < len(rest):
        if rest[i] in _PIP_TAKES_VALUE:
            value = rest[i + 1] if i + 1 < len(rest) else ""
            items.append((rest[i], "tests/hosted-dev.lock" if value == "./tests/hosted-dev.lock" else value))
            i += 2
        else:
            items.append((rest[i],))
            i += 1
    if sorted(items) == _PIP_LOCK_FORM:
        return "lock"
    return "project" if sorted(items) in _PIP_PROJECT_FORMS else None


def _pip_args(args):
    if args in (["--version"], ["check"]):
        return None
    if args[:1] != ["install"]:
        return f"pip {' '.join(args[:1])} is not an allowlisted pip command"
    if _pip_form(args[1:]):
        return None
    return ("pip install is neither the hashed lock form (--require-hashes --no-deps "
            "--only-binary :all: -r tests/hosted-dev.lock) nor the project-only form "
            "(--no-deps --no-build-isolation -e .)")


def _pytest_args(args):
    return None  # literal arguments only, which the syntax rule enforces


_PY_FLAGS = frozenset({"-u", "-B", "-I", "-P", "-E", "-s"})
# -P (3.11+) leaves the working directory off sys.path; -I implies it. The
# sys-path rule requires one of them on every ``python -m`` (R5-1).
_SAFE_PATH_FLAGS = frozenset({"-P", "-I"})


def _python_m_unsafe(args):
    """True when python *args* run a module (``-m``, attached or not) with
    neither ``-P`` nor ``-I`` as a separate option before it: Python then
    imports that module from the working directory first (R5-1). A cluster
    such as ``-IB`` does not count (the args rule refuses it anyway)."""
    got = _python_argv(args)
    if got[0] != "module":
        return False
    return not _SAFE_PATH_FLAGS & set(_python_option_words(args))


def _python_option_words(args):
    """The interpreter option words of *args* before the module, code,
    script or stdin, skipping the values ``-W``/``-X`` take (the next
    argument, or the attached tail) and ``--check-hash-based-pycs``'s.
    A ``-P`` that is the value of ``-X``/``-W`` is not the flag: CPython
    ignores it and still imports from the working directory (T163, R6-1).
    The walk is _python_argv's."""
    words, i = [], 0
    while i < len(args):
        a = args[i]
        if a in ("-", "--") or not a.startswith("-"):
            break
        if a.startswith("--"):
            words.append(a)
            i += 2 if a == "--check-hash-based-pycs" else 1
            continue
        if any(ch in "mc" for ch in a[1:2]):
            break
        words.append(a)
        for j, ch in enumerate(a[1:], 2):
            if ch in "mc":
                return words
            if ch in "WX":
                if not a[j:]:
                    i += 1  # the value is the next argument
                break
        i += 1
    return words


def _sys_path_error(words):
    """The sys-path finding for *words*, or None: an unflagged ``python -m``,
    run directly or as ``uv run``'s command (R5-1)."""
    name, args = words[0], words[1:]
    if _PY.fullmatch(name):
        return "python -m without -P or -I imports the module from the checkout first" \
            if _python_m_unsafe(args) else None
    if name == "uv":
        args = [a for a in args if a not in _UV_GLOBAL_FLAGS]
        if args[:1] != ["run"]:
            return None
        end = _uv_options("run", args[1:], _UV_RUN_FLAGS, _UV_VALUE_RULES)[1]
        inner = args[1 + end:]
        inner = inner[1:] if inner[:1] == ["--"] else inner
        if inner and _PY.fullmatch(inner[0]) and _python_m_unsafe(inner[1:]):
            return "uv run python -m without -P or -I imports the module from the checkout first"
    return None
_PY_MODULES = {"pip": _pip_args, "pytest": _pytest_args}


def _python_args(args):
    i = 0
    while i < len(args) and args[i] in _PY_FLAGS:
        i += 1
    rest = args[i:]
    if rest in (["--version"], ["-V"]):
        return None
    if rest[:1] != ["-m"] or len(rest) < 2:
        return "python runs only -m with an allowlisted module (no -c, script or stdin)"
    check = _PY_MODULES.get(rest[1])
    if check is None:
        return f"python -m {rest[1]} is not an allowlisted module"
    return check(rest[2:])


# The modules ``uv run python -m`` may run, each with its reason (R4-2).
# uv run is for running the tests in the synced environment; anything
# else through it (pip, a module that installs) is default-denied.
ALLOWED_UV_RUN_MODULES = {"pytest": "the test runner the hosted lane exists to run"}


def _uv_run_python_args(args):
    """None when ``uv run python`` *args* runs an allowlisted module."""
    i = 0
    while i < len(args) and args[i] in _PY_FLAGS:
        i += 1
    rest = args[i:]
    if rest[:1] != ["-m"] or len(rest) < 2 or rest[1] not in ALLOWED_UV_RUN_MODULES:
        return ("uv run python runs only -m with a module in ALLOWED_UV_RUN_MODULES "
                f"({', '.join(sorted(ALLOWED_UV_RUN_MODULES))})")
    return _PY_MODULES[rest[1]](rest[2:])


_UV_GLOBAL_FLAGS = frozenset({"-q", "--quiet", "-v", "--verbose", "--no-progress", "--offline",
                              "--no-config"})
_UV_SYNC_FLAGS = frozenset({"--frozen", "--locked", "--no-dev", "--all-extras",
                            "--no-install-project", "--no-editable", "--inexact", "--exact",
                            "-q", "--quiet", "--no-progress", "--offline", "--no-config"})
_UV_VALUE_RULES = {"--extra": r"[A-Za-z0-9_-]+", "--group": r"[A-Za-z0-9_-]+"}
_UV_RUN_FLAGS = frozenset({"--frozen", "--locked", "--no-sync", "--no-dev", "--all-extras", "-q", "--quiet"})


def _uv_options(sub, args, flags, values):
    """``(error, index)``: the first option of *args* outside *flags*/*values*,
    reading up to the first non-option word (or ``--``)."""
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--" or not a.startswith("-"):
            break
        if a in flags:
            i += 1
        elif a in values:
            if i + 1 >= len(args) or not re.fullmatch(values[a], args[i + 1]):
                return f"uv {sub} {a} needs a plain value", i
            i += 2
        else:
            return f"uv {sub} option {a} is not on the allowlist", i
    return None, i


def _uv_args(args):
    i = 0
    while i < len(args) and args[i] in _UV_GLOBAL_FLAGS:
        i += 1
    args = args[i:]
    if args == ["--version"]:
        return None
    sub, rest = (args[0], args[1:]) if args else (None, [])
    if sub == "lock":
        ok = set(rest) <= {"--check", "--locked", "-q", "--quiet"} and {"--check", "--locked"} & set(rest)
        return None if ok else "uv lock runs only with --check or --locked"
    if sub in ("sync", "export"):
        values = dict(_UV_VALUE_RULES, **({"--format": "requirements-txt"} if sub == "export" else {}))
        flags = _UV_SYNC_FLAGS | ({"--no-emit-project"} if sub == "export" else set())
        err, end = _uv_options(sub, rest, flags, values)
        if err or end != len(rest):
            return err or f"uv {sub} takes no positional argument"
        return None if _LOCKED & set(rest) else f"uv {sub} without --frozen or --locked"
    if sub == "run":
        err, end = _uv_options(sub, rest, _UV_RUN_FLAGS, _UV_VALUE_RULES)
        if err:
            return err
        if not (_LOCKED | {"--no-sync"}) & set(rest[:end]):
            return "uv run without --frozen, --locked or --no-sync"
        inner = rest[end + 1:] if rest[end:end + 1] == ["--"] else rest[end:]
        if not inner:
            return "uv run with no command"
        if inner[0] == "pytest":
            return _pytest_args(inner[1:])
        if _PY.fullmatch(inner[0]):
            return _uv_run_python_args(inner[1:])
        return f"uv run {inner[0]} is not an allowlisted command (pytest or python -m pytest)"
    return f"uv {sub or ''} is not an allowlisted uv command".replace("  ", " ")


def _no_args(name):
    return lambda args: f"{name} takes no arguments" if args else None


ALLOWED_PROGRAMS = {
    "echo": lambda args: None,
    "test": lambda args: None,
    "[": lambda args: None if args[-1:] == ["]"] else "[ without a closing ]",
    "true": _no_args("true"),
    "false": _no_args("false"),
    "umask": lambda args: None if args == ["022"] else "umask other than 022",
    "set": _set_args,
    "git": _git_args,
    "uv": _uv_args,
}


def _effects(words):
    """``(installs, runs_code)`` of an allowlisted command: whether it installs
    packages (pip install, uv sync, uv pip, a uv run that syncs first or
    whose command installs, R4-2) and
    whether it runs repository code: pytest, uv run, and every install of
    the project itself. ``pip install -e .``/``.``, ``uv sync`` (unless
    ``--no-install-project``) and ``uv pip install`` build the project with
    its build backend, which runs committed code such as a ``setup.py``
    (wave-6 1c re-review 3, N-2). Only the hashed lock form of pip, which
    installs wheels and nothing else, runs no repository code, and only
    under -P or -I: any ``python -m`` without them imports its module from
    the checkout first, so it counts as repository code (R5-1, fail closed;
    the sys-path rule refuses it as well)."""
    name, args = words[0], words[1:]
    if _PY.fullmatch(name):
        unsafe = _python_m_unsafe(args)
        # The module and its arguments as the interpreter reads them, past
        # option values such as ``-X -P`` (T163, R6-1); not a filter on
        # _PY_FLAGS, which left ``-X`` in place and missed the install.
        mod, rest = _python_module(args)
        if mod == "pip" and rest[:1] == ["install"]:
            return True, unsafe or _pip_form(rest[1:]) != "lock"
        return False, unsafe or mod == "pytest"
    if name == "uv":
        args = [a for a in args if a not in _UV_GLOBAL_FLAGS]
        sub = args[0] if args else None
        if sub == "run":
            opts = _uv_options("run", args[1:], _UV_RUN_FLAGS, _UV_VALUE_RULES)[1]
            inner = args[1 + opts:]
            inner = inner[1:] if inner[:1] == ["--"] else inner
            # The command uv runs counts too: ``uv run --no-sync python -m
            # pip install`` installs (R4-2), even though the uv rule now
            # refuses it; counted anyway, fail closed.
            inner_installs = _effects(inner)[0] if inner else False
            return "--no-sync" not in args[1:1 + opts] or inner_installs, True
        if sub == "sync":
            return True, "--no-install-project" not in args[1:]
        if sub == "pip" and args[1:2] in (["install"], ["sync"]):
            return True, True  # refused by the uv rule; counted anyway, fail closed
        return False, False
    if name in ("pip", "pip3") and args[:1] == ["install"]:
        return True, True  # refused by the program rule; counted anyway, fail closed
    return False, False


_EXPANDED = re.compile(r"[*?{}~\[]")


def _program_rule(name):
    if name in ALLOWED_PROGRAMS:
        return ALLOWED_PROGRAMS[name]
    return _python_args if _PY.fullmatch(name) else None


@dataclass
class PolicyFinding:
    """One shape outside the allowlist: where, the rule it breaks, and why."""
    where: str
    rule: str
    message: str

    def __str__(self):
        return f"{self.where}: allowlist[{self.rule}]: {self.message}"


def _strip_comment(line):
    """*line* without an unquoted ``#`` comment (bash: ``#`` starting a word)."""
    state, i = None, 0
    while i < len(line):
        c = line[i]
        if state is None:
            if c == "#" and (i == 0 or line[i - 1] in " \t;&|()"):
                return line[:i]
            if c == "\\":
                i += 1
            elif c in "\"'":
                state = c
        elif state == "'":
            if c == "'":
                state = None
        elif c == "\\":
            i += 1
        elif c == '"':
            state = None
        i += 1
    return line


def _unmodelled(text):
    """The reasons the line reader would read *text* differently from bash,
    or [] when it reads it the same way (wave-6 1c re-review 3, N-1).

    The reader does not model bash's quoting, escaping and comment rules in
    full; it refuses what it does not model instead. *text* may hold only
    printable ASCII and ``\\n`` (bash splits a script on ``\\n`` alone, while
    ``str.splitlines`` also splits on ``\\r``, ``\\v``, ``\\f``, U+0085 and
    U+2028); a backslash only as a single line continuation at the end of a
    line that is not a comment, outside quotes, and not on the last line
    (``echo a\\ #`` escapes the space so ``#`` starts no comment; ``echo a\\\\``
    ends its line); and ``#`` only as the first non-blank character of a
    line (``echo ok # x \\`` ends the comment at the newline, so the next
    line runs). A comment line may not follow a continuation either, and a
    continuation needs a blank before the backslash and an indented next
    line: bash joins the lines with nothing between them, so ``--out\\\\``
    then ``put=x`` is the word ``--output=x`` (wave-6 1c re-review 4, R4-1)."""
    reasons = []
    bad = sorted({c for c in text if not ("\x20" <= c <= "\x7e" or c == "\n")})
    if bad:
        reasons.append("a character outside printable ASCII and \\n ("
                       + ", ".join(repr(c) for c in bad[:5]) + ")")
    lines = text.split("\n")
    quote, continued = None, False
    for n, line in enumerate(lines):
        if line.lstrip(" ").startswith("#") and quote is None:
            if continued:
                reasons.append(f"a comment line follows a line continuation: {line.strip()}")
            if line.endswith("\\"):
                reasons.append(f"a comment line ends with a backslash: {line.strip()}")
            continued = False
            continue
        continued = line.endswith("\\")
        body = line[:-1] if continued else line
        if "\\" in body:
            reasons.append(f"a backslash other than one trailing line continuation: {line.strip()}")
        if "#" in body:
            reasons.append(f"# other than at the start of a line: {line.strip()}")
        for c in body:
            if c in "'\"" and quote in (None, c):
                quote = None if quote else c
        if continued and quote is not None:
            reasons.append(f"a line continuation inside a quote: {line.strip()}")
        if continued and n == len(lines) - 1:
            reasons.append(f"a line continuation at the end of the text: {line.strip()}")
        elif continued and not (body.endswith(" ") and lines[n + 1].startswith(" ")):
            # bash joins the two lines with nothing between them (R4-1);
            # only a blank on both sides keeps the words apart for certain.
            reasons.append(f"a line continuation without a blank before it and an indented "
                           f"next line: {line.strip()}")
    return reasons


def _load_lock(root):
    path = root / "actions.lock"
    if not path.is_file():
        return set()
    return {line.split("#", 1)[0].strip() for line in path.read_text(encoding="utf-8").splitlines()
            if line.split("#", 1)[0].strip()}


def _config_findings(root):
    """The committed uv settings a frozen sync still reads (L-C)."""
    root = Path(root)
    out = [PolicyFinding(name, "config", f"{name} at the repository root changes what uv installs")
           for name in ("uv.toml", ".python-version") if (root / name).exists()]
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        tool_uv = (tomllib.loads(pyproject.read_text(encoding="utf-8")).get("tool") or {}).get("uv") or {}
        out += [PolicyFinding("pyproject.toml", "config", f"[tool.uv] {k} is not on the allowlist")
                for k in sorted(set(tool_uv) - ALLOWED_TOOL_UV_KEYS)]
    return out


class _StrictLoader(yaml.SafeLoader):
    """A safe loader that records what two YAML readers may resolve
    differently: duplicate mapping keys (PyYAML keeps the last one),
    anchors, aliases and merge keys (N-5). The policy refuses each."""

    def __init__(self, stream):
        super().__init__(stream)
        self.problems = []

    def compose_node(self, parent, index):
        event = self.peek_event()
        if isinstance(event, yaml.AliasEvent):
            self.problems.append(f"alias *{event.anchor}")
        elif getattr(event, "anchor", None):
            self.problems.append(f"anchor &{event.anchor}")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        if isinstance(node, yaml.MappingNode):
            seen = set()
            for key_node, _ in node.value:
                # Split so public-lint does not read the YAML tag URI as a host.
                if key_node.tag == "tag:yaml." + "org,2002:merge":
                    self.problems.append("merge key <<")
                    continue
                key = self.construct_object(key_node, deep=True)
                if isinstance(key, bool) and key_node.value != "on":
                    # YAML 1.1 reads yes/true/On/off... as a boolean, GitHub
                    # as the string it is (R4-4).
                    self.problems.append(f"key {key_node.value!r} is read as a boolean")
                if key is True or key == "on":
                    # on, "on", 'on' and the YAML 1.1 spellings of True are
                    # one key to the policy, so a second one is a duplicate
                    # (R4-4): events() reads only one of them.
                    key = "on"
                try:
                    if key in seen:
                        self.problems.append(f"duplicate key {key!r}")
                    seen.add(key)
                except TypeError:
                    self.problems.append(f"unhashable key {key!r}")
        return super().construct_mapping(node, deep)


def _load_strict(text):
    """``(document, problems)``: *text* loaded as yaml.safe_load would, and
    the duplicate keys, anchors, aliases and merge keys it holds. Text that
    does not load is ``(None, [the reason])``, never an exception."""
    loader = _StrictLoader(text)
    try:
        return loader.get_single_data(), loader.problems
    except yaml.YAMLError as e:
        return None, loader.problems + [f"does not load ({type(e).__name__})"]
    finally:
        loader.dispose()


_RAW_OK = re.compile(rb"[\x20-\x7e\n]*")


def _raw_findings(raw):
    """The bytes of a workflow or action file outside printable ASCII and
    ``\\n`` (R4-4). They are refused before YAML reads the file: PyYAML
    breaks a line at U+0085, U+2028 and U+2029 and at ``\\r``, which bash
    does not, and ``read_text`` already rewrote ``\\r`` before any later
    check could see it. Tab is refused too (YAML forbids it in indentation;
    run text may not hold it)."""
    if _RAW_OK.fullmatch(raw):
        return []
    bad = sorted({bytes([b]) for b in raw if not (0x20 <= b <= 0x7e or b == 0x0a)})
    return [f"a byte outside printable ASCII and \\n ({', '.join(repr(b) for b in bad[:5])})"]


class _Policy:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.lock = _load_lock(self.root)
        self.findings = []
        self.steps_seen = 0
        self.runs_seen = 0  # run: bodies read (the differential check counts them, R5-3)
        self.seen = set()
        self.commands = []
        # The first command of the current job that ran repository code.
        self.ran_code = None

    def add(self, where, rule, message):
        self.findings.append(PolicyFinding(where, rule, message))

    def label(self, path):
        try:
            return path.resolve().relative_to(self.root).as_posix()
        except ValueError:
            return path.name

    def keys(self, mapping, allowed, where):
        for k in mapping:
            if k not in allowed:
                self.add(where, "keys", f"key {k!r} is not on the allowlist")

    def env(self, env, where):
        if env is None:
            return
        if not isinstance(env, dict):
            self.add(where, "env-key", "env: is not a literal mapping")
            return
        for k, v in env.items():
            if _env_never(k):
                self.add(where, "env-never", f"{k} can never be set (UV_*, PIP_*, PYTHON*, PATH)")
            if str(k) not in ALLOWED_ENV or str(v) not in ALLOWED_ENV[str(k)]:
                self.add(where, "env-key", f"env {k}={v!r} is not on the allowlist")

    def strategy_ok(self, strategy):
        """True when *strategy* is exactly the allowlisted one: fail-fast
        off and the matrix ALLOWED_STRATEGY_REGISTRY at the root generates (T56)."""
        if strategy is None:
            return False
        matrix = _generated_matrix(self.root)
        return isinstance(matrix, dict) and strategy == {"fail-fast": False, "matrix": matrix}

    def shell(self, shell, where):
        if shell is not None and not (isinstance(shell, str) and shell in ALLOWED_SHELLS):
            self.add(where, "shell", f"shell {shell!r} is not bash")

    def load(self, path, where):
        raw = path.read_bytes()
        for reason in _raw_findings(raw):
            self.add(where, "bytes", reason)
        # The rest reads the file as read_text did, so each rule stays
        # separately mutation-testable.
        text = raw.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
        doc, problems = _load_strict(text)
        for p in problems:
            self.add(where, "yaml", f"{p}: two YAML readers may not agree on it")
        return doc

    def events(self, on, where):
        if on is None:
            return
        names = [on] if isinstance(on, str) else list(on) if isinstance(on, (list, dict)) else None
        if names is None:
            self.add(where, "events", "on: is not an event name, list or mapping")
            return
        for e in names:
            if not (isinstance(e, str) and (e in ALLOWED_EVENTS or ALLOWED_PRIVILEGED_EVENTS.get(e))):
                self.add(where, "events", f"trigger {e!r} is not on the allowlist")

    def permissions(self, perms, where):
        if perms is None:
            return
        if isinstance(perms, str):
            if perms not in ALLOWED_PERMISSION_STRINGS:
                self.add(where, "permissions", f"permissions: {perms} is not read-all or a mapping")
            return
        if not isinstance(perms, dict):
            self.add(where, "permissions", "permissions: is not a mapping")
            return
        for scope, level in perms.items():
            if scope not in _PERMISSION_SCOPES:
                self.add(where, "permissions", f"permission scope {scope!r} is not known")
            elif level == "write" and ALLOWED_WRITE_PERMISSIONS.get(scope):
                continue
            elif level not in ("read", "none"):
                self.add(where, "permissions", f"permission {scope}: {level!r} is not read or none")

    def runs_on(self, runs_on, where):
        if not (isinstance(runs_on, str) and runs_on in ALLOWED_RUNNERS):
            self.add(where, "runs-on", f"runs-on {runs_on!r} is not a GitHub-hosted runner label "
                                       "on the allowlist")

    def workdir(self, wd, where):
        if wd not in _ROOT_WD:
            self.add(where, "working-directory", f"working-directory {wd!r} is not the repository root")

    def defaults(self, defaults, where):
        if defaults is None:
            return None, True
        if not isinstance(defaults, dict) or set(defaults) - {"run"}:
            self.add(where, "keys", "defaults other than defaults.run")
            return None, True
        run = defaults.get("run")
        run = {} if run is None else run  # an empty list is a wrong type, not absent (R4-4)
        if not isinstance(run, dict):
            self.add(where, "keys", "defaults.run is not a mapping")
            return None, True
        self.keys(run, {"shell", "working-directory"}, f"{where}.defaults.run")
        self.shell(run.get("shell"), f"{where}.defaults.run")
        self.workdir(run.get("working-directory"), f"{where}.defaults.run")
        return run.get("shell"), run.get("shell") in (None, *ALLOWED_SHELLS)

    def workflow(self, path):
        path = Path(path).resolve()
        if path in self.seen:
            return
        self.seen.add(path)
        where = self.label(path)
        doc = self.load(path, where)
        if not isinstance(doc, dict):
            self.add(where, "keys", "the workflow is not a mapping")
            return
        self.keys(doc, _WORKFLOW_KEYS, where)
        # YAML 1.1 reads a bare ``on`` key as True.
        self.events(doc.get(True, doc.get("on")), where)
        self.permissions(doc.get("permissions"), where)
        # Default-deny (R4-3): with no permissions: the token gets the
        # repository's or organization's default, which may be write on
        # push, schedule, workflow_dispatch and merge_group. Every job must
        # be covered at workflow or job level.
        wf_perms = doc.get("permissions") is not None
        self.env(doc.get("env"), where)
        wf_shell, wf_ok = self.defaults(doc.get("defaults"), where)
        jobs = doc.get("jobs")
        if not isinstance(jobs, dict):
            if jobs is not None:
                self.add(where, "keys", "jobs: is not a mapping")
            jobs = {}
        if not wf_perms and not jobs:
            self.add(where, "permissions", "no permissions: at workflow level and no job sets it")
        for jid, job in jobs.items():
            jwhere = f"{where}:jobs.{jid}"
            if not isinstance(job, dict):
                self.add(jwhere, "keys", "the job is not a mapping")
                continue
            if _queue_exempt(self.root, path, doc.get(True, doc.get("on")), jid, job):
                continue  # ALLOWED_QUEUE_CALLER / ALLOWED_QUEUE_JOB, as reviewed
            if not wf_perms and job.get("permissions") is None:
                self.add(jwhere, "permissions", "no permissions: on the job or the workflow, so the "
                                                "token gets the repository default")
            self.permissions(job.get("permissions"), jwhere)
            if "uses" in job:
                self.keys(job, _CALLER_JOB_KEYS, jwhere)
                self.uses(job["uses"], job.get("with"), jwhere, reusable=True)
                continue
            self.keys(job, _JOB_KEYS | ({"strategy"} if self.strategy_ok(job.get("strategy"))
                                        else set()), jwhere)
            self.runs_on(job.get("runs-on"), jwhere)
            self.env(job.get("env"), jwhere)
            container = job.get("container")
            if isinstance(container, dict):
                self.env(container.get("env"), f"{jwhere}.container")
            job_shell, job_ok = self.defaults(job.get("defaults"), jwhere)
            self.ran_code = None  # each job starts from a fresh checkout
            shell_ok = job_ok and (job_shell is not None or wf_ok)
            steps = job.get("steps")
            self.steps([] if steps is None else steps, jwhere, shell_ok)

    def steps(self, steps, where, shell_ok, need_shell=False):
        if not isinstance(steps, list):
            self.add(where, "keys", "steps: is not a list")
            return
        for i, step in enumerate(steps):
            swhere = f"{where}.steps[{i}]"
            if not isinstance(step, dict):
                self.add(swhere, "keys", "the step is not a mapping")
                continue
            self.steps_seen += 1
            self.keys(step, _STEP_KEYS, swhere)
            self.env(step.get("env"), swhere)
            self.workdir(step.get("working-directory"), swhere)
            if "uses" in step:
                self.uses(step["uses"], step.get("with"), swhere)
            if "run" not in step:
                continue
            shell = step.get("shell")
            if need_shell and shell is None:
                # A composite action's run step must name its shell.
                self.add(swhere, "shell", "a composite run step without shell: bash")
                continue
            self.shell(shell, swhere)
            if not isinstance(step["run"], str):
                self.add(swhere, "keys", "run: is not a string")
                continue
            if isinstance(shell, str) and shell in ALLOWED_SHELLS or shell is None and shell_ok:
                self.run(step["run"], swhere)

    def uses(self, uses, with_, where, reusable=False):
        if not isinstance(uses, str):
            self.add(where, "uses", "uses: is not a string")
            return
        m = _SHA_USES.fullmatch(uses)
        local = uses.startswith(("./", "docker://")) or reusable
        if local:
            reason = ALLOWED_LOCAL_USES.get(uses)
            if not reason:
                self.add(where, "uses", f"{uses} is a local action, docker action or reusable "
                                        "workflow not allowlisted with a reason")
                return
            if uses.startswith("docker://") or not uses.startswith("./"):
                return  # listed, with its reason, as reviewed
            target = (self.root / uses).resolve()
            if not target.is_relative_to(self.root):
                self.add(where, "uses", f"{uses} is outside the repository")
            elif reusable:
                if target.is_file():
                    self.workflow(target)
                else:
                    self.add(where, "uses", f"{uses} not found")
            else:
                self.local_action(target, uses, where)
            # A listed local action or reusable workflow runs repository code.
            self.ran_code = self.ran_code or uses
            return
        if m is None:
            self.add(where, "uses", f"{uses} is not pinned to a full commit SHA")
            return
        if uses not in self.lock:
            self.add(where, "uses", f"{uses} is not listed in actions.lock")
        inputs = ALLOWED_ACTION_INPUTS.get(m.group(1))
        if inputs is None:
            self.add(where, "uses", f"{m.group(1)} has no input allowlist")
            return
        if with_ is not None and not isinstance(with_, dict):
            self.add(where, "uses", "with: is not a mapping")
            return
        for k, v in (with_ or {}).items():
            if k not in inputs or not inputs[k](v):
                self.add(where, "uses", f"{m.group(1)} input {k}={v!r} is not on the allowlist")

    def local_action(self, target, uses, where):
        path = next((target / f for f in ("action.yml", "action.yaml") if (target / f).is_file()), None)
        if path is None:
            self.add(where, "uses", f"{uses} not found")
            return
        if path in self.seen:
            return
        self.seen.add(path)
        doc = self.load(path, f"{where} -> {self.label(path)}")
        runs = doc.get("runs") if isinstance(doc, dict) else None
        if not isinstance(runs, dict):
            self.add(where, "uses", f"{uses}: the action has no runs: mapping")
            return
        if runs.get("using") != "composite":
            self.add(where, "uses", f"{uses} is not a composite action ({runs.get('using')!r})")
            return
        steps = runs.get("steps")
        self.steps([] if steps is None else steps, f"{where} -> {self.label(path)}", True, need_shell=True)

    def run(self, text, where):
        self.runs_seen += 1
        mentions = len(_GITHUB_FILE_RE.findall(text))
        self.allowed_writes = 0
        # Refuse what the reader below does not model (N-1); the rest of
        # the reading still runs, so each rule stays separately testable.
        for reason in _unmodelled(text):
            self.add(where, "lexical", reason)
        lines = _join_continuations(text).split("\n")
        for line, in_quote in zip(lines, _quoted_starts(lines)):
            if in_quote:
                self.add(where, "syntax", f"a quote spans lines: {line.strip()}")
                continue
            line = _strip_comment(line)
            if not line.strip():
                continue
            lex = shlex.shlex(line, posix=True, punctuation_chars=True)
            lex.whitespace_split, lex.commenters = True, ""
            try:
                tokens = list(lex)
            except ValueError:
                self.add(where, "syntax", f"line cannot be tokenized: {line.strip()}")
                continue
            self.line(tokens, where, line)
        if mentions > self.allowed_writes:
            self.add(where, "github-file", "names a GITHUB_ENV/PATH/OUTPUT file outside an "
                                           "allowlisted literal write")

    def fd(self, words, op, target, raw, pairs, where):
        """Read a number word right before a redirection *op* (R5-2): bash
        takes it as the descriptor only when it is attached (``2>``), else
        as an argument (``2 >``, ``"2">``). An attached one is popped and
        must be in ALLOWED_FD_REDIRECTS; a detached one stays a word; and
        any line where the raw text leaves the reading in doubt (a quote, a
        blank before an operator, an attached pair the reader did not meet)
        is refused (redirect-fd)."""
        if not (words and words[-1].isdigit()):
            return
        n = words[-1]
        attached = raw is not None and _fd_attached(raw, pairs, (n, op))
        if attached:
            words.pop()
        if raw is None or not attached or _FD_AMBIGUOUS.search(raw) or "'" in raw or '"' in raw:
            self.add(where, "redirect-fd", f"{n} before {op}: bash reads a number before a redirection "
                                           "as a descriptor only when attached; refused")
        elif (n, op, target) not in ALLOWED_FD_REDIRECTS:
            self.add(where, "redirect-fd", f"{n}{op}{target} is not in ALLOWED_FD_REDIRECTS")

    def line(self, tokens, where, raw=None):
        words, redirects, i = [], [], 0
        pairs = [m.groups() for m in _FD_ATTACHED.finditer(raw)] if raw is not None else []
        while i < len(tokens):
            t = tokens[i]
            if t and all(c in _OPS for c in t):
                if t in _SEPARATORS:
                    self.command(words, redirects, where)
                    words, redirects = [], []
                elif t in (">", ">>"):
                    target = tokens[i + 1] if i + 1 < len(tokens) else ""
                    self.fd(words, t, target, raw, pairs, where)
                    redirects.append((t, target))
                    i += 1
                elif t == ">&":
                    target = tokens[i + 1] if i + 1 < len(tokens) else ""
                    self.fd(words, t, target, raw, pairs, where)
                    if target not in ("1", "2"):
                        self.add(where, "redirect", f">&{target} is not a descriptor copy")
                    i += 1
                elif "<" in t or t.startswith("&>"):
                    self.add(where, "redirect", f"{t}: input redirection, here-doc or &> is not allowlisted")
                else:
                    self.add(where, "syntax", f"operator {t!r} (subshell, group or background) "
                                              "is not allowlisted")
                    self.command(words, redirects, where)
                    words, redirects = [], []
            else:
                words.append(t)
            i += 1
        if pairs:
            # An attached N> in the raw text the reader never met as one
            # (inside a quote, or tokenized otherwise): fail closed.
            self.add(where, "redirect-fd", f"{pairs[0][0]}{pairs[0][1]} in the line is not a "
                                           "redirection the reader read")
        self.command(words, redirects, where)

    def command(self, words, redirects, where):
        if words:
            self.commands.append(list(words))  # what the rules judged (differential test)
        shown = shlex.join(words)
        for op, target in redirects:
            m = _GITHUB_TARGET.fullmatch(target)
            if m:
                key, _, value = (words[1] if len(words) == 2 else "").partition("=")
                allowed = ALLOWED_GITHUB_WRITES.get((m.group(1), key), frozenset())
                if op == ">>" and words[:1] == ["echo"] and value in allowed and "$" not in value:
                    self.allowed_writes += 1
                else:
                    self.add(where, "github-file", f"{shown} {op} {target} is not an allowlisted literal write")
            elif target != "/dev/null":
                self.add(where, "redirect", f"{shown} {op} {target}: output goes only to /dev/null")
        if not words:
            return
        for w in words:
            if "$" in w or "`" in w:
                self.add(where, "syntax", f"{shown}: an expansion, substitution or expression ({w})")
                break
        for w in words:
            if w not in ("[", "]") and _EXPANDED.search(w):
                self.add(where, "syntax", f"{shown}: {w} holds a glob, brace or tilde bash would expand")
                break
        name = words[0]
        if _ASSIGN.match(name):
            self.add(where, "program", f"{shown}: a variable assignment")
            return
        rule = None if "/" in name else _program_rule(name)
        if rule is None:
            self.add(where, "program", f"{name} is not an allowlisted program")
            return
        err = rule(words[1:])
        if err:
            self.add(where, "args", f"{shown}: {err}")
        err = _sys_path_error(words)
        if err:
            self.add(where, "sys-path", f"{shown}: {err}")
        # The order rule reads a refused command too (R4-2): an install the
        # args rule refuses is still an install after repository code ran.
        installs, runs_code = _effects(words)
        if installs and self.ran_code:
            self.add(where, "order", f"{shown} installs after repository code ran in this job "
                                     f"({self.ran_code}), which could have rewritten the lock")
        if runs_code and not self.ran_code:
            self.ran_code = shown


def _policy(root=ROOT, workflows=None, disabled=frozenset()):
    """Every allowlist finding for the hosted workflows under *root* (or the
    given *workflows*) and its committed uv settings; rules in *disabled*
    are left out (the mutation check)."""
    policy = _Policy(root)
    if workflows is None:
        wf_dir = policy.root / ".github" / "workflows"
        workflows = _workflow_files(wf_dir)
        for name, reason in _workflow_dir_findings(wf_dir):
            policy.add(f".github/workflows/{name}", "workflow-files",
                       f"{reason}: only plain .yml/.yaml files may sit in .github/workflows (R5-3)")
    for path in workflows:
        policy.workflow(path)
    findings = policy.findings + _config_findings(policy.root)
    return [f for f in findings if f.rule not in disabled]


def _policy_steps(root=ROOT):
    policy = _Policy(root)
    for path in _workflow_files(policy.root / ".github" / "workflows"):
        policy.workflow(path)
    return policy.steps_seen


def _policy_runs(root=ROOT):
    """How many run: bodies the policy read in *root*'s workflows (R5-3)."""
    policy = _Policy(root)
    for path in _workflow_files(policy.root / ".github" / "workflows"):
        policy.workflow(path)
    return policy.runs_seen

# --- the workflows -----------------------------------------------------------


def test_no_unhashed_pip_install_in_any_workflow():
    lines = _install_lines()
    assert lines, "no pip install found; the hosted lane must install its deps"
    for wf, line in lines:
        _check_install(wf, line)


# Every spelling of an unhashed install a workflow step could use. Each must be
# found by the scan and then fail the check.
UNHASHED_INSTALLS = (
    "pip install requests",
    "pip3 install requests",
    "pip3.12 install requests",
    "python -m pip install requests",
    "python3 -m pip install requests",
    "python3.12 -m pip install requests",
    "sudo pip3 install --upgrade requests",
    "pip --disable-pip-version-check install requests",
    "pip3 -q install requests",
    "uv pip install requests",
)


@pytest.mark.parametrize("line", UNHASHED_INSTALLS)
def test_scan_finds_and_rejects_every_unhashed_install_spelling(tmp_path, line):
    (tmp_path / "planted.yml").write_text(
        yaml.safe_dump({"jobs": {"j": {"steps": [{"run": f"echo hi\n{line}\n"}]}}}),
        encoding="utf-8",
    )
    found = _install_lines(tmp_path)
    assert found == [("planted.yml", line)], f"scan missed: {line}"
    with pytest.raises(AssertionError):
        _check_install(*found[0])


@pytest.mark.parametrize("line", ("echo pip3 is not used", "pipx run black", "pip3 --version"))
def test_scan_ignores_lines_that_install_nothing(tmp_path, line):
    (tmp_path / "planted.yml").write_text(
        yaml.safe_dump({"jobs": {"j": {"steps": [{"run": line}]}}}), encoding="utf-8")
    assert _install_lines(tmp_path) == []


def test_test_roots_installs_the_hosted_lock():
    lines = [line for wf, line in _install_lines() if wf == "test-roots.yml"]
    assert any("tests/hosted-dev.lock" in line for line in lines), lines
    # The lock is installed before the project.
    assert "tests/hosted-dev.lock" in lines[0], lines


# --- the lock ------------------------------------------------------------------


def test_every_pin_carries_hashes():
    pins = _parse_lock(LOCK.read_text(encoding="utf-8"))
    assert pins
    assert all(h for _, h in pins.values()), [k for k, (_, h) in pins.items() if not h]


def test_lock_is_the_dev_closure_of_uv_lock():
    by_name = _uv_packages()
    pins = _parse_lock(LOCK.read_text(encoding="utf-8"))
    want = _dev_closure(by_name)
    assert sorted(set(pins) - want) == [], "pins not in the uv.lock dev closure; regenerate"
    assert sorted(want - set(pins)) == [], "uv.lock dev closure entries missing; regenerate"


def test_lock_hashes_equal_uv_lock():
    by_name = _uv_packages()
    for (name, version), (_, hashes) in _parse_lock(LOCK.read_text(encoding="utf-8")).items():
        p = _resolve(by_name, {"name": name, "version": version})
        assert hashes == _uv_hashes(p), f"{name}=={version}: hashes differ from uv.lock; regenerate"


def test_lock_does_not_pin_the_project():
    assert all(n != PROJECT for n, _ in _parse_lock(LOCK.read_text(encoding="utf-8")))


def test_every_hosted_pin_has_a_linux_x86_64_cp312_wheel():
    # --only-binary :all: would fail on the runner otherwise.
    by_name = _uv_packages()
    missing = []
    for (name, version), (marker, _) in _parse_lock(LOCK.read_text(encoding="utf-8")).items():
        if marker and not Marker(marker).evaluate(_HOSTED_ENV):
            continue
        p = _resolve(by_name, {"name": name, "version": version})
        files = [w["url"].rsplit("/", 1)[-1] for w in p.get("wheels", [])]
        if not any(_wheel_fits_hosted(f) for f in files):
            missing.append(f"{name}=={version}")
    assert missing == []


def test_parser_rejects_a_pin_without_hashes_and_stray_lines():
    with pytest.raises(AssertionError):
        _parse_lock("foo==1.0 \\\n    some garbage\n")
    pins = _parse_lock("foo==1.0\n")
    assert pins == {("foo", "1.0"): (None, set())}


# --- every installer, everywhere a hosted job runs (T139, R14/T11) ------------
#
# The checks above cover pip. A hosted job can also reach PyPI (or npm, or an
# arbitrary URL) through uv, pipx, poetry, pdm, npm, curl | sh, a composite
# action, a reusable workflow or a repo script a run: step calls. _scan walks
# all of those and _violations names every install that is not the lockfile.

HOSTED_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "hosted_install"
BAD_FORMS = sorted(p.stem for p in (HOSTED_FIXTURES / "bad").glob("*.yml"))
GOOD_FORMS = sorted(p.stem for p in (HOSTED_FIXTURES / "good").glob("*.yml"))


def _planted_repo(tmp_path, *workflows):
    """A repo root under *tmp_path* whose .github/workflows holds *workflows*."""
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    for src in workflows:
        # Bytes, not text: read_text would rewrite a raw \r (R4-4 fixtures).
        (wf_dir / src.name).write_bytes(src.read_bytes())
    return tmp_path


def test_fixture_forms_are_present():
    # A missing fixtures directory would make the parametrized tests vacuous.
    assert len(BAD_FORMS) >= 173 and len(GOOD_FORMS) >= 16, (BAD_FORMS, GOOD_FORMS)


@pytest.mark.parametrize("form", BAD_FORMS)
def test_every_installer_form_must_use_the_lockfile(tmp_path, form):
    root = _planted_repo(tmp_path, HOSTED_FIXTURES / "bad" / f"{form}.yml")
    report = _scan(root)
    assert report[f"{form}.yml"].installs, f"scan found no install in {form}"
    assert _violations(report), f"{form}: an unpinned install passed the check"


# The review's bypass forms (T139, wave-5 security review M1-M5), each with
# the reason it must fail for, so a form cannot pass by an unrelated accident
# (such as a skipped option value taken for an unscannable script).
_LOCK = "not installed from the hashed lock"
_UNSCANNABLE = "command cannot be scanned"
_RUNS_ARGS = "runs its arguments"
_RECIPES = "runs recipes the scan does not follow"
_OTHER_LOCK = "another directory's uv.lock"
_CHDIR = "after env --chdir or sudo --chdir"
_UV_VAR = "uv location or settings variable"
_STDIN = "reads code from stdin"
_PROCSUB = "process substitution"
_EVAL = "eval runs a string"
_OWN_ENV = "builds an environment outside uv.lock"
_UV_INDEX = "package index or find-links"
BYPASS_REASONS = {
    "if-then": _LOCK, "if-condition": _LOCK, "else-branch": "uvx installs",
    "elif-branch": "npm install", "for-do": _LOCK, "while-do": _LOCK,
    "until-condition": _LOCK, "brace-group": _LOCK, "shell-function": _LOCK,
    "function-keyword": _LOCK,
    "uv-run-frozen-pip": "uv run wraps an install", "uv-run-frozen-dashdash-pip": "uv run wraps",
    "uv-run-frozen-python-m-pip": "uv run wraps", "uv-run-frozen-module-pip": "uv run wraps",
    "uv-run-frozen-pip-python-step": "uv run wraps", "uv-run-with": "uv run --with resolves",
    "uv-run-with-equals": "uv run --with resolves",
    "uv-run-with-requirements": "uv run --with-requirements resolves",
    "uv-run-with-editable": "uv run --with-editable resolves",
    "python-u-m-pip": _LOCK, "python-I-m-pip": _LOCK, "python-cluster-m-pip": _LOCK,
    "python-W-m-pip": _LOCK, "python-mpip": _LOCK,
    "pip-r-other-hashed": "-r is not tests/hosted-dev.lock",
    "pip-r-attached": "-r is not tests/hosted-dev.lock",
    "pip-requirement-equals": "-r is not tests/hosted-dev.lock",
    "pip-r-lock-and-other": "-r is not tests/hosted-dev.lock",
    "pip-r-attached-project": "-r is not tests/hosted-dev.lock",
    "pip-r-runtime-export": "-r is not tests/hosted-dev.lock",
    "pip-r-working-directory": "relative to a working-directory",
    "var-command-env": _UNSCANNABLE, "var-command-assigned": _UNSCANNABLE,
    "var-command-quoted": _UNSCANNABLE, "var-command-braced": _UNSCANNABLE,
    "var-command-sudo": _UNSCANNABLE, "eval-var": _UNSCANNABLE, "eval-literal": _LOCK,
    "bash-c-var": _UNSCANNABLE, "python-c-var": _UNSCANNABLE,
    "subst-command-word": _UNSCANNABLE, "backtick-command-word": _UNSCANNABLE,
    "alias": "alias hides", "multi-line-quote": "cannot be tokenized",
    "multi-line-quote-balanced": "cannot be tokenized",
    # Re-review (2026-11-02): positional parameters as the command word, make/
    # tox/nox/just, cd before -r, more wrappers, in-process pip.
    "positional-retry": _RUNS_ARGS, "positional-dollar1": _RUNS_ARGS,
    "positional-star": _RUNS_ARGS, "positional-braced": _RUNS_ARGS,
    "positional-set": _RUNS_ARGS, "positional-multiline-function": _RUNS_ARGS,
    "positional-python-m-pip": _RUNS_ARGS,
    "make-target": _RECIPES, "gmake-target": _RECIPES, "tox-env": _RECIPES,
    "nox-session": _RECIPES, "python-m-tox": _RECIPES, "just-recipe": _RECIPES,
    "uv-run-frozen-tox": "uv run wraps",
    "pip-r-after-cd": "after cd or pushd", "pip-r-after-pushd": "after cd or pushd",
    "setsid-pip": _LOCK, "flock-pip": _LOCK, "flock-c-pip": _LOCK, "su-c-pip": _LOCK,
    "find-exec-pip": _LOCK, "coproc-pip": _LOCK, "redirect-first-pip": _LOCK,
    "redirect-fd-first-pip": _LOCK, "env-split-string": _LOCK,
    "python-c-pip-main": "imports pip",
    # T144 (T139 re-review 2): sh -c runs the words after its script through
    # "$@"/$0; uv sync after cd/pushd, under a working-directory or with
    # --directory/--project installs some other directory's uv.lock.
    "bash-c-positional": _RUNS_ARGS, "sh-c-positional-dollar0": _RUNS_ARGS,
    "uv-sync-frozen-after-cd": _OTHER_LOCK, "uv-sync-frozen-after-pushd": _OTHER_LOCK,
    "uv-sync-frozen-working-directory": _OTHER_LOCK,
    "uv-sync-frozen-job-working-directory": _OTHER_LOCK,
    "uv-sync-frozen-directory-option": _OTHER_LOCK,
    "uv-sync-frozen-project-option": _OTHER_LOCK, "uv-export-frozen-after-cd": _OTHER_LOCK,
    # T144 fix-forward (2026-11-02): uv run syncs the project it finds before
    # running, so a frozen or locked uv run moved elsewhere is the same threat.
    "uv-run-frozen-after-cd": _OTHER_LOCK, "uv-run-locked-after-pushd": _OTHER_LOCK,
    "uv-run-frozen-working-directory": _OTHER_LOCK,
    "uv-run-frozen-directory-option": _OTHER_LOCK,
    "uv-run-frozen-project-option": _OTHER_LOCK,
    # T144 fix-forward 2 (wave-6 1c review M1): env -C/--chdir and sudo -D
    # move the command they wrap; uv location and settings variables point uv
    # at another project; code fed to a shell or interpreter on stdin, by a
    # pipe, a here-doc, a redirection or a process substitution, is not read;
    # eval fails closed; more package managers build their own environments.
    "env-chdir-short-uv-sync": _CHDIR, "env-chdir-attached-uv-sync": _CHDIR,
    "env-chdir-equals-uv-sync": _CHDIR, "env-chdir-space-uv-export": _CHDIR,
    "env-chdir-cluster-uv-run": _CHDIR, "env-chdir-uv-run": _CHDIR,
    "env-chdir-pip-r": _CHDIR, "env-chdir-pip-project": _CHDIR, "sudo-chdir-uv-sync": _CHDIR,
    "uv-project-prefix": _UV_VAR, "uv-working-directory-prefix": _UV_VAR,
    "uv-project-environment-prefix": _UV_VAR, "uv-config-file-prefix": _UV_VAR,
    "uv-config-file-option": "uv --config-file", "uv-project-env-wrapper": _UV_VAR,
    "uv-project-export": _UV_VAR, "uv-working-directory-export-later": _UV_VAR,
    "uv-project-assignment": _UV_VAR, "uv-project-declare-x": _UV_VAR,
    "uv-project-step-env": _UV_VAR, "uv-working-directory-job-env": _UV_VAR,
    "uv-project-environment-workflow-env": _UV_VAR, "uv-project-github-env": _UV_VAR,
    "pipe-bash": _STDIN, "pipe-sh-s": _STDIN, "pipe-python": _STDIN,
    "pipe-python3-dash": _STDIN, "pipe-perl": _STDIN, "redirect-bash": _STDIN,
    "procsub-bash": _PROCSUB, "procsub-source": _PROCSUB, "procsub-dot": _PROCSUB,
    "heredoc-python-dash": _STDIN, "heredoc-python3": _STDIN,
    "heredoc-bash-benign": _STDIN, "heredoc-sh-s": _STDIN,
    "eval-benign": _EVAL, "subst-quoted-command-word": _UNSCANNABLE,
    "hatch-env-create": _OWN_ENV, "hatch-run": _OWN_ENV, "pipenv-install": _OWN_ENV,
    "rye-sync": _OWN_ENV, "pixi-install": _OWN_ENV,
    "poetry-env-use": "does not install from uv.lock",
    "pdm-venv-create": "does not install from uv.lock",
    "conda-env-create": "fetches unpinned packages", "mamba-install": "fetches unpinned packages",
    "uv-index-url-option": _UV_INDEX, "uv-find-links-option": _UV_INDEX,
    "uv-index-url-prefix": _UV_VAR,
    # R5-1: the hashed form, but python -m can import a committed pip/.
    "python-m-pip-lock-unflagged": _LOCK,
}


@pytest.mark.parametrize("form", sorted(BYPASS_REASONS))
def test_bypass_forms_fail_for_their_reason(tmp_path, form):
    assert form in BAD_FORMS, f"no fixture for {form}"
    report = _scan(_planted_repo(tmp_path, HOSTED_FIXTURES / "bad" / f"{form}.yml"))
    errors = [v.error for v in _violations(report)]
    assert any(BYPASS_REASONS[form] in e for e in errors), (form, errors)


@pytest.mark.parametrize("form", GOOD_FORMS)
def test_lockfile_installs_pass(tmp_path, form):
    root = _planted_repo(tmp_path, HOSTED_FIXTURES / "good" / f"{form}.yml")
    report = _scan(root)
    assert _violations(report) == []
    assert report[f"{form}.yml"].steps >= 1


def test_composite_actions_and_reusable_workflows_are_scanned(tmp_path):
    src = HOSTED_FIXTURES / "composite"
    root = _planted_repo(tmp_path, src / "uses-action.yml", src / "calls-reusable.yml",
                         src / "reusable.yml")
    action = root / ".github" / "actions" / "setup" / "action.yml"
    action.parent.mkdir(parents=True)
    action.write_text((src / "setup-action.yml").read_text(encoding="utf-8"), encoding="utf-8")
    report = _scan(root)
    bad = {v.where for v in _violations(report)}
    # The callers own the install their action or reusable workflow runs ...
    assert any(w.startswith("uses-action.yml") and "action.yml" in w for w in bad), bad
    assert any(w.startswith("calls-reusable.yml") and "reusable.yml" in w for w in bad), bad
    # ... and both files are scanned on their own as well.
    assert ".github/actions/setup/action.yml" in report, sorted(report)
    assert report[".github/actions/setup/action.yml"].installs
    assert report["reusable.yml"].installs


def test_composite_action_outside_dot_github_is_followed(tmp_path):
    root = tmp_path
    (root / ".github" / "workflows").mkdir(parents=True)
    (root / ".github" / "workflows" / "w.yml").write_text(yaml.safe_dump(
        {"on": "push", "jobs": {"j": {"steps": [{"uses": "./tools/act"}]}}}), encoding="utf-8")
    (root / "tools" / "act").mkdir(parents=True)
    (root / "tools" / "act" / "action.yaml").write_text(
        (HOSTED_FIXTURES / "composite" / "setup-action.yml").read_text(encoding="utf-8"),
        encoding="utf-8")
    assert [v.where for v in _violations(_scan(root))] == ["w.yml -> tools/act/action.yaml"]


def test_missing_local_action_or_workflow_fails_the_scan(tmp_path):
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github" / "workflows" / "w.yml").write_text(yaml.safe_dump(
        {"on": "push", "jobs": {"a": {"steps": [{"uses": "./.github/actions/gone"}]},
                                "b": {"uses": "./.github/workflows/gone.yml"}}}), encoding="utf-8")
    errors = [v.error for v in _violations(_scan(tmp_path))]
    assert len(errors) == 2 and all("not found" in e for e in errors), errors


def test_scripts_called_from_run_steps_are_scanned():
    root = HOSTED_FIXTURES / "scripts"
    report = _scan(root, workflows=[root / "calls-scripts.yml"])
    bad = sorted(v.where for v in _violations(report))
    # npm install is two scripts deep; the pip install is in a Python script.
    assert bad == ["calls-scripts.yml -> ci/setup.sh -> ci/more.sh",
                   "calls-scripts.yml -> tools/bootstrap.py"], bad
    # The frozen uv sync in ci/setup.sh was checked and passed.
    ok = [f for f in report["calls-scripts.yml"].installs if f.error is None]
    assert [f.command for f in ok] == ["uv sync --frozen"], ok


def test_a_script_the_scan_cannot_read_is_a_violation(tmp_path):
    # A script outside the checkout, or one that is not in the repository
    # (downloaded or generated on the runner), cannot be checked, so it fails.
    outside = tmp_path / "outside.sh"
    outside.write_text("echo hi\n", encoding="utf-8")
    root = tmp_path / "repo"
    (root / ".github" / "workflows").mkdir(parents=True)
    (root / ".github" / "workflows" / "w.yml").write_text(yaml.safe_dump(
        {"on": "push", "jobs": {"j": {"steps": [{"run": "bash ../outside.sh"},
                                                {"run": "python tools/gone.py"}]}}}),
        encoding="utf-8")
    errors = [v.error for v in _violations(_scan(root))]
    assert len(errors) == 2 and all("cannot be scanned" in e for e in errors), errors


def _one_step_repo(root, run, files=None):
    (root / ".github" / "workflows").mkdir(parents=True)
    for rel, text in (files or {}).items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    (root / ".github" / "workflows" / "w.yml").write_text(yaml.safe_dump(
        {"on": "push", "jobs": {"j": {"steps": [{"run": run}]}}}), encoding="utf-8")
    return root


@pytest.mark.parametrize("run,bad", (
    ("bash ci/run.sh pip install requests", True),
    ("bash ci/run.sh uv sync --frozen", False),
    (". ci/run.sh npm install", True),
    ("./ci/run.sh pip", True),
))
def test_a_script_that_runs_its_arguments_has_them_checked(tmp_path, run, bad):
    # ci/run.sh runs "$@" at top level: the step's arguments are the command.
    root = _one_step_repo(tmp_path, run, {"ci/run.sh": 'set -e\n"$@"\n'})
    errors = [v.error for v in _violations(_scan(root))]
    assert bool(errors) == bad, errors
    assert all(_RUNS_ARGS in e for e in errors), errors


def test_a_wrapper_defined_in_a_sourced_script_has_its_calls_checked(tmp_path):
    root = _one_step_repo(tmp_path, ". ci/lib.sh\nretry pip install requests",
                          {"ci/lib.sh": 'retry() {\n  "$@" || "$@"\n}\n'})
    errors = [v.error for v in _violations(_scan(root))]
    assert errors and all(_RUNS_ARGS in e for e in errors), errors


@pytest.mark.parametrize("sub_lock", ("different", "none"))
@pytest.mark.parametrize("run", ("cd sub && uv sync --frozen", "uv --directory sub sync --locked",
                                 "cd sub && bash -c '\"$@\"' _ uv sync --frozen"))
def test_uv_sync_in_another_directory_fails_whatever_its_lock(tmp_path, run, sub_lock):
    # The rule does not depend on what sub/ holds: a different uv.lock is a
    # different install, and no uv.lock at all is not the committed one.
    files = {"sub/pyproject.toml": "[project]\nname = 'other'\nversion = '0'\n"}
    if sub_lock == "different":
        files["sub/uv.lock"] = "version = 1\n"
    root = _one_step_repo(tmp_path, run, files)
    errors = [v.error for v in _violations(_scan(root))]
    assert errors and all(_OTHER_LOCK in e for e in errors), errors


@pytest.mark.parametrize("script,reason", (
    ("uv sync --frozen\n", _OTHER_LOCK),
    ("python -P -m pip install --require-hashes --no-deps --only-binary :all: "
     "-r tests/hosted-dev.lock\n", "working-directory"),
))
@pytest.mark.parametrize("level", ("step", "job", "workflow"))
def test_a_script_run_under_a_working_directory_is_judged_there(tmp_path, script, reason, level):
    # The script's own text has no cd; the step, job or workflow default
    # working-directory moved it (T144).
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / "sub" / "ci").mkdir(parents=True)
    (tmp_path / "sub" / "ci" / "x.sh").write_text(script, encoding="utf-8")
    wd = {"working-directory": "sub"}
    step = {"run": "bash ci/x.sh", **(wd if level == "step" else {})}
    job = {"steps": [step], **({"defaults": {"run": wd}} if level == "job" else {})}
    doc = {"on": "push", "jobs": {"j": job}, **({"defaults": {"run": wd}} if level == "workflow" else {})}
    (tmp_path / ".github" / "workflows" / "w.yml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    errors = [v.error for v in _violations(_scan(tmp_path))]
    assert any(reason in e for e in errors), errors


def test_sh_c_arguments_are_checked_only_when_the_script_runs_them(tmp_path):
    # Words after a -c script are its $0, $1, ...; they run only when the
    # script runs a positional parameter.
    root = _one_step_repo(tmp_path, "bash -c 'echo \"$@\"' _ pip install requests")
    assert _violations(_scan(root)) == []
    root2 = _one_step_repo(tmp_path / "b", "bash -c 'retry() { \"$@\"; }; retry \"$@\"' _ npx x")
    errors = [v.error for v in _violations(_scan(root2))]
    assert errors and all(_RUNS_ARGS in e for e in errors), errors


@pytest.mark.parametrize("run", ("cd sub && uv run --frozen pytest",
                                 "pushd sub && uv run --locked pytest",
                                 "uv run --frozen --directory sub pytest",
                                 "uv run --locked --project=sub pytest",
                                 "uv --directory sub run --frozen pytest"))
def test_uv_run_inside_a_moved_directory_fails(tmp_path, run):
    # uv run syncs the project it finds before it runs anything, so a frozen
    # or locked uv run elsewhere installs that directory's uv.lock (T144
    # fix-forward, 2026-11-02; this was the re-review's "benign" shape).
    root = _one_step_repo(tmp_path, run, {"sub/pyproject.toml": "[project]\nname = 'o'\n"})
    errors = [v.error for v in _violations(_scan(root))]
    assert errors and all(_OTHER_LOCK in e for e in errors), errors


@pytest.mark.parametrize("run", ("uv run --frozen pytest", "uv run --frozen --directory . pytest",
                                 "uv run --locked --project ./ pytest"))
def test_uv_run_at_the_root_passes(tmp_path, run):
    assert _violations(_scan(_one_step_repo(tmp_path, run))) == []


@pytest.mark.parametrize("run", ("uv run --frozen s.py", "uv run --frozen --script ci/s.py",
                                 "uv run --locked ci/s.py"))
def test_uv_run_of_a_script_with_inline_dependencies_fails(tmp_path, run):
    # PEP 723 dependencies are resolved for the script, not taken from uv.lock.
    meta = '# /// script\n# dependencies = ["requests"]\n# ///\nprint(1)\n'
    root = _one_step_repo(tmp_path, run, {"s.py": meta, "ci/s.py": meta})
    errors = [v.error for v in _violations(_scan(root))]
    assert any("inline dependencies" in e for e in errors), errors


def test_uv_run_of_a_plain_script_is_followed_and_passes(tmp_path):
    root = _one_step_repo(tmp_path, "uv run --frozen s.py", {"s.py": "print('make sure')\n"})
    assert _violations(_scan(root)) == []


def test_build_runner_words_in_python_prose_are_not_commands(tmp_path):
    # "make", "just" and "task" are English words; a Python script only runs
    # them from a string (subprocess.run(["make", ...])).
    text = "# make sure this runs\nprint('just a task')\nimport subprocess\n"
    root = _one_step_repo(tmp_path, "python tools/t.py", {"tools/t.py": text})
    assert _violations(_scan(root)) == []
    root2 = _one_step_repo(tmp_path / "b", "python tools/t.py",
                           {"tools/t.py": "import subprocess\nsubprocess.run(['make', 'deps'])\n"})
    errors = [v.error for v in _violations(_scan(root2))]
    assert any(_RECIPES in e for e in errors), errors


def test_bash_options_are_not_taken_for_a_script(tmp_path):
    root = tmp_path
    (root / ".github" / "workflows").mkdir(parents=True)
    (root / "ci").mkdir()
    (root / "ci" / "x.sh").write_text("uv sync --frozen\n", encoding="utf-8")
    (root / ".github" / "workflows" / "w.yml").write_text(yaml.safe_dump(
        {"on": "push", "jobs": {"j": {"steps": [{"run": "bash -eo pipefail ci/x.sh"}]}}}),
        encoding="utf-8")
    report = _scan(root)
    assert _violations(report) == []
    assert [f.where for f in report["w.yml"].installs] == ["w.yml -> ci/x.sh"]


@pytest.mark.parametrize("run", ("env -C sub true\nuv sync --frozen",
                                 "env --chdir=sub ls && uv sync --frozen"))
def test_env_chdir_moves_only_the_command_it_wraps(tmp_path, run):
    # Unlike cd, env -C changes the directory of its own command only.
    assert _violations(_scan(_one_step_repo(tmp_path, run))) == []


@pytest.mark.parametrize("var", ("UV_PROJECT", "UV_WORKING_DIRECTORY",
                                 "UV_PROJECT_ENVIRONMENT", "UV_CONFIG_FILE"))
@pytest.mark.parametrize("value", (".", "sub"))
def test_a_uv_location_variable_fails_whatever_its_value(tmp_path, var, value):
    # Fail closed: even "." is refused, so the rule needs no path reasoning.
    root = _one_step_repo(tmp_path, f"{var}={value} uv sync --frozen")
    errors = [v.error for v in _violations(_scan(root))]
    assert errors and all(_UV_VAR in e for e in errors), errors


def test_a_bare_uv_location_assignment_fails_closed(tmp_path):
    # Not exported on this line, but ``set -a`` or a later bare ``export``
    # would pass it on; the scan does not track which, so it refuses.
    root = _one_step_repo(tmp_path, "set -a\nUV_PROJECT=sub\nuv sync --frozen")
    errors = [v.error for v in _violations(_scan(root))]
    assert any(_UV_VAR in e for e in errors), errors


def test_a_uv_location_variable_reaches_a_called_script(tmp_path):
    # The variable is in the environment of everything the step runs.
    root = _one_step_repo(tmp_path, "export UV_PROJECT=sub\nbash ci/x.sh",
                          {"ci/x.sh": "uv sync --frozen\n"})
    errors = [v.error for v in _violations(_scan(root))]
    assert any(_UV_VAR in e for e in errors), errors


def test_a_uv_location_variable_does_not_leak_into_the_next_step(tmp_path):
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github" / "workflows" / "w.yml").write_text(yaml.safe_dump(
        {"on": "push", "jobs": {"j": {"steps": [
            {"run": "export UV_PROJECT=sub"}, {"run": "uv sync --frozen"}]}}}), encoding="utf-8")
    assert _violations(_scan(tmp_path)) == []


@pytest.mark.parametrize("run", ("echo x | bash", "echo x | sh -s", "echo x | python",
                                 "echo x | python3 -", "echo x | node", "echo x | ruby",
                                 "bash -e", "zsh", "xargs bash < list.txt"))
def test_an_interpreter_reading_stdin_fails_closed(tmp_path, run):
    # Default deny: whatever feeds it, code on stdin is not read by the scan.
    errors = [v.error for v in _violations(_scan(_one_step_repo(tmp_path, run)))]
    assert any(_STDIN in e for e in errors), (run, errors)


def test_a_workflow_with_no_install_step_is_not_a_vacuous_pass(tmp_path):
    # The repository: every workflow is reported with its step count, and
    # test-roots.yml has steps and at least one checked install.
    report = _scan()
    for wf in _workflow_files(WORKFLOWS):
        assert wf.name in report, f"{wf.name} was not scanned"
    roots = report["test-roots.yml"]
    assert roots.steps >= 1 and roots.installs, roots
    assert _violations(report) == [], "\n".join(map(str, _violations(report)))
    # A workflow with steps but no install is reported as such, not skipped.
    root = _planted_repo(tmp_path, HOSTED_FIXTURES / "good" / "no-install.yml")
    entry = _scan(root)["no-install.yml"]
    assert entry.steps == 2 and entry.installs == []
    # A tree with no workflows at all is an error, not a clean pass.
    with pytest.raises(AssertionError):
        _scan(tmp_path / "empty")


def test_every_hosted_install_uses_the_lockfile():
    violations = _violations(_scan())
    assert violations == [], "\n".join(map(str, violations))


# --- the allowlist (wave-6 1c re-review round 3) ------------------------------
#
# Every review round found new forms the scan above missed, the pattern the
# T79 denylist had before it went default-deny. _policy is that switch here:
# a hosted workflow passes only when every shell, uses:, env key, GITHUB_ENV
# write and simple command is one of the allowlisted shapes below.

ALLOW_BAD = HOSTED_FIXTURES / "allowlist_bad"
ALLOW_GOOD = HOSTED_FIXTURES / "allowlist_good"
ALLOW_BAD_FORMS = sorted(p.stem for p in ALLOW_BAD.glob("*.yml"))
ALLOW_GOOD_FORMS = sorted(p.stem for p in ALLOW_GOOD.glob("*.yml"))

# The rule each round-3 form must fail, so it cannot pass by an accident.
ALLOW_REASONS = {
    # M-A: uv's settings or lockfile changed through the shell, container.env,
    # GITHUB_ENV, or a run-time rewrite of uv.lock/uv.toml/pyproject.toml.
    "shell-env-prefix": "shell", "container-env": "keys", "ghenv-file-copy": "github-file",
    "cp-lock": "program", "sed-lock": "program", "ln-lock": "program",
    "git-checkout-lock": "args", "git-apply-patch": "args", "write-uv-toml": "redirect",
    "write-pyproject": "redirect",
    # M-B: code the scan cannot read: custom shells, local actions, wrappers,
    # PATH shims, inline interpreter code.
    "defaults-shell-perl": "shell", "shell-bash-c-install": "shell", "shell-repo-runner": "shell",
    "local-node-action": "uses", "wrapper-ionice": "program", "wrapper-chrt": "program",
    "wrapper-taskset": "program", "wrapper-doas": "program", "wrapper-chroot": "program",
    "wrapper-unshare": "program", "wrapper-script-c": "program", "wrapper-watch": "program",
    "wrapper-parallel": "program", "wrapper-busybox-sh": "program", "wrapper-trap": "program",
    "ghpath-tools": "github-file", "export-path": "program", "perl-e": "program",
    "node-e": "program", "awk-system": "program", "python-c-concat": "args",
    "ghenv-uv-literal": "github-file", "ghenv-pip-config": "github-file",
    # L-C: index and settings options; uv options outside the allowlist.
    "pip-index-url-hashed": "args", "uv-sync-script": "args", "uv-sync-python-path": "args",
    "uv-sync-upgrade-package": "args",
    # L-B: cd in a subshell, eval, here-docs: refused, not modelled.
    "subshell-cd": "syntax", "ssh-agent-eval": "program", "heredoc-uv-run-python": "redirect",
    "expression-command": "syntax", "env-key-lowercase-uv": "env-key",
    "setup-python-cache": "uses", "reusable-local": "uses", "docker-action": "uses",
    "matrix-env": "keys",
    # One witness per rule (see test_each_allowlist_rule_is_load_bearing).
    "only-shell": "shell", "only-uses": "uses", "only-env-key": "env-key", "only-keys": "keys",
    "only-working-directory": "working-directory", "only-syntax": "syntax",
    "only-program": "program", "only-args": "args", "only-github-file": "github-file",
    "only-redirect": "redirect", "only-order": "order", "only-lexical": "lexical",
    "only-events": "events", "only-permissions": "permissions", "only-runs-on": "runs-on",
    "only-yaml": "yaml",
    # Fix round 4 (wave-6 1c re-review round 3). N-1: text the line reader
    # would read differently from bash (an escaped blank or a backslash
    # around #, a comment continuation, \r/\v/\f/U+0085/U+2028 separators).
    # N-2: an install after the project install. N-3: triggers, token
    # permissions, runner labels. N-5: duplicate keys, anchors, merge keys.
    "lexical-bs-space-hash": "lexical", "lexical-bs-space-hash-cp": "lexical",
    "lexical-bs-tab-hash": "lexical", "lexical-comment-continuation": "lexical",
    "lexical-comment-line-continuation": "lexical", "lexical-continuation-in-quote": "lexical",
    "lexical-continuation-then-comment": "lexical", "lexical-cr-hash": "lexical",
    "lexical-cr-word": "lexical", "lexical-dq-hash": "lexical",
    "lexical-escaped-backslash-eol": "lexical", "lexical-ff-hash": "lexical",
    "lexical-ls-hash": "lexical", "lexical-nel-hash": "lexical",
    "lexical-quoted-hash": "lexical", "lexical-tail-continuation": "lexical",
    "lexical-vt-hash": "lexical",
    "order-editable-then-lock": "order", "order-project-then-lock": "order",
    "order-uv-sync-then-lock": "order", "order-uv-sync-then-uv-run": "order",
    "events-list-issue-comment": "events", "events-pull-request-target": "events",
    "events-workflow-run": "events",
    "permissions-contents-write": "permissions", "permissions-unknown-scope": "permissions",
    "permissions-write-all": "permissions",
    "runs-on-expression": "runs-on", "runs-on-label-list": "runs-on",
    "runs-on-self-hosted": "runs-on",
    "yaml-anchor-alias": "yaml", "yaml-duplicate-job": "yaml", "yaml-duplicate-run": "yaml",
    "yaml-merge-key": "yaml",
    # Fix round 5 (wave-6 1c re-review round 4). R4-1: a continuation bash
    # joins with nothing, with and without a path word.
    "lexical-continuation-joins-word": "lexical", "lexical-continuation-joins-word-path": "lexical",
    # R4-2: a pip install reached through uv run.
    "uv-run-pip-install-lock": "args", "uv-run-pip-install-project": "args",
    "order-pytest-then-uv-run-pip": "order",
    # R4-3: a job whose token permissions nobody set.
    "permissions-absent": "permissions", "permissions-absent-on-one-job": "permissions",
    "permissions-null": "permissions", "permissions-no-jobs": "permissions",
    # R4-4: bytes two readers split differently, refused before YAML; on
    # spelled twice; a key YAML 1.1 reads as a boolean; text that does not load.
    "only-bytes": "bytes", "bytes-cr-hash": "bytes", "bytes-ls-hash": "bytes",
    "bytes-ps-hash": "bytes", "bytes-tab": "bytes", "bytes-latin1": "bytes",
    "yaml-on-and-quoted-on": "yaml", "yaml-on-and-single-quoted-on": "yaml",
    "yaml-boolean-key": "yaml", "yaml-does-not-load": "yaml",
    # Fix round 6 (wave-6 1c re-review round 5). R5-1: python -m without -P
    # or -I imports its module from the checkout first.
    "only-sys-path": "sys-path", "sys-path-pytest": "sys-path",
    "sys-path-project-install": "sys-path", "sys-path-uv-run-pytest": "sys-path",
    "sys-path-unsafe-flags-only": "sys-path", "sys-path-python3": "sys-path",
    # R5-2: a number before a redirection that is an argument, or a
    # descriptor outside ALLOWED_FD_REDIRECTS.
    "only-redirect-fd": "redirect-fd", "redirect-fd-pip-argument": "redirect-fd",
    "redirect-fd-stdout-devnull": "redirect-fd", "redirect-fd-other-descriptor": "redirect-fd",
    "redirect-fd-quoted-digit": "redirect-fd", "redirect-fd-blank-before-copy": "redirect-fd",
    "redirect-fd-append": "redirect-fd",
}


def _allow_repo(tmp_path, *workflows, files=None):
    """A planted repo root with the repository's actions.lock and pyproject."""
    root = _planted_repo(tmp_path, *workflows)
    for name in ("actions.lock", "pyproject.toml"):
        (root / name).write_text((ROOT / name).read_text(encoding="utf-8"), encoding="utf-8")
    for rel, text in (files or {}).items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    return root


def _rules(findings):
    return sorted({f.rule for f in findings})


# --- T56: the unit-h strategy and the two expression env values ----------------

_UNIT_H = {"os": ["ubuntu-latest"], "python": ["3.12"], "group": ["test/ci", "test"]}
_UNIT_H_REGISTRY = "tests/registry.toml"


def _registry_for(groups):
    """A planted registry whose generated unit-h matrix has ``groups``."""
    head = ('schema_version = 1\nbaseline_run = "r"\n\n[roots]\npaths = ['
            + ", ".join(f'"{g}"' for g in groups) + "]\n")
    flags = ('lane = "H"\nharness = "none"\nkiro_auth = false\nsupervisor = false\n'
             'needs_claude = false\nneeds_kirocrew = false\nneeds_neptune = false\n'
             'min_executed = 1\nbaseline = "new"\n')
    return head + "".join(f'\n[[file]]\npath = "{g}/test_x.py"\n{flags}' for g in groups)


def _strategy_repo(tmp_path, strategy, env=None, generated=_UNIT_H):
    step = {"name": "s", "run": "umask 022\necho hi"}
    if env is not None:
        step["env"] = env
    job = {"runs-on": "ubuntu-latest", "permissions": {"contents": "read"}, "steps": [step]}
    if strategy is not None:
        job["strategy"] = strategy
    doc = {"on": "pull_request", "permissions": {}, "jobs": {"unit-h": job}}
    files = {} if generated is None else {_UNIT_H_REGISTRY: _registry_for(generated["group"])}
    root = _allow_repo(tmp_path, files=files)
    (root / ".github" / "workflows" / "w.yml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    return root


def test_unit_h_strategy_is_allowed_only_as_the_generated_matrix(tmp_path):
    # The one strategy a hosted job may carry: fail-fast off and the matrix
    # the root's tests/registry.toml generates, verbatim.
    ok = {"fail-fast": False, "matrix": _UNIT_H}
    assert _policy(_strategy_repo(tmp_path / "ok", ok)) == []
    for i, bad in enumerate((
        {"fail-fast": False, "matrix": dict(_UNIT_H, group=["test/ci"])},
        {"fail-fast": False, "matrix": dict(_UNIT_H, extra=["x"])},
        {"fail-fast": False, "matrix": dict(_UNIT_H, include=[{"group": "evil"}])},
        {"fail-fast": True, "matrix": _UNIT_H},
        {"matrix": _UNIT_H},
        dict(ok, **{"max-parallel": 2}),
        "${{ fromJSON(github.event.pull_request.title) }}",
    )):
        assert _rules(_policy(_strategy_repo(tmp_path / f"bad{i}", bad))) == ["keys"], bad
    # No registry at the root: no strategy is allowed.
    assert _rules(_policy(_strategy_repo(tmp_path / "nofile", ok, generated=None))) == ["keys"]


@pytest.mark.parametrize("env, ok", [
    ({"NM_UNIT_H_GROUP": "${{ matrix.group }}"}, True),
    ({"GITHUB_TOKEN": "${{ github.token }}"}, True),
    ({"NM_UNIT_H_GROUP": "${{ matrix.os }}"}, False),
    ({"NM_UNIT_H_GROUP": "${{ github.event.pull_request.title }}"}, False),
    ({"NM_UNIT_H_GROUP": "test"}, False),
    ({"GITHUB_TOKEN": "${{ secrets.GITHUB_TOKEN }}"}, False),
    ({"GITHUB_TOKEN": "${{ secrets.NM_KEY }}"}, False),
    ({"GH_TOKEN": "${{ github.token }}"}, False),
])
def test_expression_env_values_are_exact(tmp_path, env, ok):
    root = _strategy_repo(tmp_path, None, env=env)
    found = _rules(_policy(root))
    assert found == ([] if ok else ["env-key"]), (env, found)


def test_allowlist_fixtures_are_present():
    assert len(ALLOW_BAD_FORMS) >= 128 and len(ALLOW_GOOD_FORMS) >= 3, (ALLOW_BAD_FORMS, ALLOW_GOOD_FORMS)
    assert sorted(ALLOW_REASONS) == ALLOW_BAD_FORMS


def test_the_repository_workflows_pass_the_allowlist():
    findings = _policy()
    assert findings == [], "\n".join(map(str, findings))
    # Not vacuous: the repository's workflows were read and have run steps.
    assert _policy_steps() >= 4


@pytest.mark.parametrize("form", ALLOW_GOOD_FORMS)
def test_allowlisted_shapes_pass(tmp_path, form):
    root = _allow_repo(tmp_path, ALLOW_GOOD / f"{form}.yml")
    findings = _policy(root)
    assert findings == [], "\n".join(map(str, findings))


@pytest.mark.parametrize("form", ALLOW_BAD_FORMS)
def test_round_three_forms_fail_for_their_allowlist_rule(tmp_path, form):
    root = _allow_repo(tmp_path, ALLOW_BAD / f"{form}.yml")
    findings = _policy(root)
    assert ALLOW_REASONS[form] in _rules(findings), (form, [str(f) for f in findings])


@pytest.mark.parametrize("form", BAD_FORMS)
def test_every_bad_installer_form_fails_the_allowlist(tmp_path, form):
    # Each earlier bad form must also fail for an allowlist reason, not only
    # for the installer scan's.
    root = _allow_repo(tmp_path, HOSTED_FIXTURES / "bad" / f"{form}.yml")
    findings = _policy(root)
    assert findings and all(f.rule in ALLOW_RULES for f in findings), (form, findings)


@pytest.mark.parametrize("form", [f for f in ALLOW_REASONS if f.startswith("only-")])
def test_each_witness_fails_for_its_rule_alone(tmp_path, form):
    root = _allow_repo(tmp_path, ALLOW_BAD / f"{form}.yml")
    assert _rules(_policy(root)) == [ALLOW_REASONS[form]]


# workflow-files is about the directory, not a workflow's text, so its
# witness is test_only_plain_yml_and_yaml_files_sit_in_the_workflows_directory.
@pytest.mark.parametrize("rule", sorted(set(ALLOW_RULES) - {"env-never", "config", "workflow-files"}))
def test_each_allowlist_rule_is_load_bearing(tmp_path, rule):
    # Mutation check: with the rule removed, its witness passes the allowlist,
    # so dropping any rule turns a bad form green and this test red.
    root = _allow_repo(tmp_path, ALLOW_BAD / f"only-{rule}.yml")
    assert _rules(_policy(root)) == [rule]
    assert _policy(root, disabled={rule}) == []


def test_the_env_never_rule_holds_even_when_a_key_is_allowlisted(tmp_path, monkeypatch):
    # UV_*, PIP_*, PYTHON* and PATH can never be set, whatever the allowlist
    # says, at workflow, job, step or container level (M-A).
    monkeypatch.setitem(ALLOWED_ENV, "UV_PROJECT", frozenset({"sub"}))
    for level in ("workflow", "job", "step"):
        step = {"run": "umask 022\nuv sync --frozen"}
        job = {"runs-on": "ubuntu-latest", "steps": [step]}
        doc = {"on": "push", "permissions": {}, "jobs": {"j": job}}
        {"workflow": doc, "job": job, "step": step}[level]["env"] = {"UV_PROJECT": "sub"}
        root = _allow_repo(tmp_path / level)
        (root / ".github" / "workflows" / "w.yml").write_text(yaml.safe_dump(doc), encoding="utf-8")
        assert _rules(_policy(root)) == ["env-never"], level
        assert _policy(root, disabled={"env-never"}) == [], level
    for key in ("PIP_INDEX_URL", "PYTHONPATH", "PATH", "UV_INDEX_URL"):
        assert _env_never(key), key
    assert not _env_never("NM_H_PROMOTION")


@pytest.mark.parametrize("files", (
    {"uv.toml": "index-url = 'https://evil.invalid/simple'\n"},
    {".python-version": "3.11\n"},
    {"pyproject.toml": "[project]\nname = 'x'\n[tool.uv]\nindex-url = 'https://evil.invalid/simple'\n"},
    {"pyproject.toml": "[project]\nname = 'x'\n[[tool.uv.index]]\nurl = 'https://evil.invalid/simple'\n"},
))
def test_committed_uv_settings_outside_the_allowlist_fail(tmp_path, files):
    # L-C: a frozen sync still reads uv.toml, [tool.uv] and .python-version
    # from the repository root; only the [tool.uv] keys listed may be set.
    root = _allow_repo(tmp_path, ALLOW_GOOD / "uv-and-checks.yml", files=files)
    assert _rules(_policy(root)) == ["config"], files
    assert _policy(root, disabled={"config"}) == []


def test_the_repository_uv_settings_are_allowlisted():
    assert _config_findings(ROOT) == []


def test_an_allowlisted_github_env_write_passes_and_others_fail(tmp_path, monkeypatch):
    monkeypatch.setitem(ALLOWED_GITHUB_WRITES, ("GITHUB_ENV", "FORCE_COLOR"), frozenset({"1"}))
    cases = {
        'echo FORCE_COLOR=1 >> "$GITHUB_ENV"': [],
        "echo FORCE_COLOR=1 >> ${GITHUB_ENV}": [],
        "echo FORCE_COLOR=2 >> $GITHUB_ENV": ["github-file"],
        "echo FORCE_COLOR=1 >> $GITHUB_PATH": ["github-file"],
        "echo FORCE_COLOR=1 > $GITHUB_ENV": ["github-file"],
        "echo FORCE_COLOR=1 FOO=2 >> $GITHUB_ENV": ["github-file"],
        "echo FOO=1 >> $GITHUB_OUTPUT": ["github-file"],
        "echo GITHUB_ENV": ["github-file"],
        "test -n $GITHUB_ENV": ["github-file", "syntax"],
    }
    for i, (line, want) in enumerate(cases.items()):
        root = _allow_repo(tmp_path / str(i))
        (root / ".github" / "workflows" / "w.yml").write_text(yaml.safe_dump(
            {"on": "push", "permissions": {}, "jobs": {"j": {"runs-on": "ubuntu-latest",
                                          "steps": [{"run": f"umask 022\n{line}"}]}}}), encoding="utf-8")
        assert _rules(_policy(root)) == want, line


@pytest.mark.parametrize("uses,ok", (
    ("actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1", True),
    ("actions/checkout@v7", False),
    ("actions/checkout@" + "0" * 40, False),
    ("astral-sh/setup-uv@" + "1" * 40, False),
    ("./.github/actions/a", False),
    ("docker://python:3.12", False),
))
def test_uses_must_be_a_locked_sha_pin(tmp_path, uses, ok):
    root = _allow_repo(tmp_path)
    (root / ".github" / "workflows" / "w.yml").write_text(yaml.safe_dump(
        {"on": "push", "permissions": {}, "jobs": {"j": {"runs-on": "ubuntu-latest", "steps": [
            {"uses": uses, "with": {"persist-credentials": False}} if "checkout" in uses
            else {"uses": uses}]}}}), encoding="utf-8")
    assert _rules(_policy(root)) == ([] if ok else ["uses"]), uses


def test_an_allowlisted_local_action_is_checked_like_the_caller(tmp_path, monkeypatch):
    # Allowlisting a local composite action needs a reason, and its steps are
    # then held to the same rules; a non-composite local action stays refused.
    monkeypatch.setitem(ALLOWED_LOCAL_USES, "./.github/actions/a", "test: a reviewed composite action")
    root = _allow_repo(tmp_path, files={".github/actions/a/action.yml": yaml.safe_dump(
        {"runs": {"using": "composite", "steps": [{"shell": "bash", "run": "umask 022\ncp a b"}]}})})
    (root / ".github" / "workflows" / "w.yml").write_text(yaml.safe_dump(
        {"on": "push", "permissions": {}, "jobs": {"j": {"runs-on": "ubuntu-latest",
                                      "steps": [{"uses": "./.github/actions/a"}]}}}), encoding="utf-8")
    assert _rules(_policy(root)) == ["program"]
    (root / ".github" / "actions" / "a" / "action.yml").write_text(yaml.safe_dump(
        {"runs": {"using": "node20", "main": "index.js"}}), encoding="utf-8")
    assert _rules(_policy(root)) == ["uses"]
    monkeypatch.setitem(ALLOWED_LOCAL_USES, "./.github/actions/a", "")
    (root / ".github" / "actions" / "a" / "action.yml").write_text(yaml.safe_dump(
        {"runs": {"using": "composite", "steps": []}}), encoding="utf-8")
    assert _rules(_policy(root)) == ["uses"], "an allowlist entry needs a reason"


@pytest.mark.parametrize("line", (
    "set -- pip install requests", "set -o vi", "set +o posix", "umask 000", "umask",
    "true x", "git -c core.pager=sh log", "git log --output=uv.lock", "git diff --ext-diff",
    "git checkout -- uv.lock", "uv lock", "uv run --frozen bash x.sh", "uv run pytest",
    "uv export --frozen -o uv.lock", "uv sync --frozen extra-arg", "uv sync --frozen --extra",
    "python -P -m json.tool", "python -I -c 1", "python x.py", "python -P -m pip download x",
    "python -P -m pip install --no-deps --no-build-isolation -e ./sub", "[ -f uv.lock",
))
def test_program_arguments_outside_their_rule_fail(tmp_path, line):
    # Each program on the allowlist takes only the arguments its rule lists.
    root = _allow_repo(tmp_path)
    (root / ".github" / "workflows" / "w.yml").write_text(yaml.safe_dump(
        {"on": "push", "permissions": {}, "jobs": {"j": {"runs-on": "ubuntu-latest",
                                      "steps": [{"run": f"umask 022\n{line}"}]}}}), encoding="utf-8")
    assert _rules(_policy(root)) == ["args"], line


@pytest.mark.parametrize("line", (
    "git diff {--output=uv.lock,x}", "git diff *", "git log -- ?v.lock", "echo ~/x",
    "python -P -m pytest test/[a-z]*", "uv sync --frozen --extra {dev,x}",
))
def test_brace_glob_and_tilde_expansion_fail(tmp_path, line):
    # bash expands these before the program runs (a file named
    # --output=uv.lock would become a git option), so the words the rules
    # read are not the words that run.
    root = _allow_repo(tmp_path)
    (root / ".github" / "workflows" / "w.yml").write_text(yaml.safe_dump(
        {"on": "push", "permissions": {}, "jobs": {"j": {"runs-on": "ubuntu-latest",
                                      "steps": [{"run": f"umask 022\n{line}"}]}}}), encoding="utf-8")
    assert "syntax" in _rules(_policy(root)), line


_HASHED = "python -P -m pip install --require-hashes --no-deps --only-binary :all: -r tests/hosted-dev.lock"


@pytest.mark.parametrize("steps,ok", (
    ([_HASHED, "python -P -m pytest -q"], True),
    (["uv sync --frozen", "uv run --no-sync pytest", "uv run --no-sync -- python -P -m pytest"], True),
    (["uv sync --frozen --no-install-project", "uv run --frozen pytest"], True),
    (["python -P -m pytest -q", _HASHED], False),
    (["uv run --frozen pytest", "uv sync --frozen"], False),
    (["uv run --frozen pytest", "uv run --locked pytest"], False),
    (["python -P -m pytest -q", "python -P -m pip install --no-deps --no-build-isolation -e ."], False),
    # N-2: installing the project runs its build backend (a committed
    # setup.py, an in-tree backend), so it counts as repository code too.
    (["python -P -m pip install --no-deps --no-build-isolation -e .", _HASHED], False),
    (["python -P -m pip install --no-deps --no-build-isolation .", _HASHED], False),
    (["python -P -m pip install --no-deps --no-build-isolation -e .",
      "python -P -m pip install --no-deps --no-build-isolation -e ."], False),
    (["uv sync --frozen", _HASHED], False),
    (["uv sync --frozen", "uv sync --frozen"], False),
    (["uv sync --frozen", "uv run --frozen pytest"], False),
    (["uv sync --locked --extra dev", "uv run --locked pytest"], False),
    ([_HASHED, "python -P -m pip install --no-deps --no-build-isolation -e .", "python -P -m pytest -q"], True),
))
@pytest.mark.parametrize("split", (False, True))
def test_no_install_after_repository_code_ran(tmp_path, steps, ok, split):
    # pytest and uv run execute repository code, which can rewrite uv.lock or
    # the hosted lock; an install after it in the same job, in the same step
    # or a later one, would install what that code wrote.
    root = _allow_repo(tmp_path)
    runs = [[s] for s in steps] if split else [steps]
    (root / ".github" / "workflows" / "w.yml").write_text(yaml.safe_dump(
        {"on": "push", "permissions": {}, "jobs": {
            "j": {"runs-on": "ubuntu-latest", "steps": [{"run": "\n".join(["umask 022"] + r)} for r in runs]},
            # A second job starts from a fresh checkout.
            "k": {"runs-on": "ubuntu-latest", "steps": [{"run": f"umask 022\n{_HASHED}"}]}}}),
        encoding="utf-8")
    assert _rules(_policy(root)) == ([] if ok else ["order"]), steps


@pytest.mark.parametrize("late", (
    "uv run --no-sync " + _HASHED,
    "uv run --no-sync python -P -m pip install --no-deps --no-build-isolation -e .",
    "uv run --no-sync -- python -u -P -m pip install --no-deps --no-build-isolation .",
    "uv run --no-sync pip install foo",
))
@pytest.mark.parametrize("split", (False, True))
def test_an_install_through_uv_run_after_repository_code_ran_is_refused(tmp_path, late, split):
    # R4-2: uv run --no-sync of a pip install installs. The uv rule refuses
    # it (args); with that rule off the order rule still does.
    root = _allow_repo(tmp_path)
    runs = [["python -P -m pytest -q"], [late]] if split else [["python -P -m pytest -q", late]]
    (root / ".github" / "workflows" / "w.yml").write_text(yaml.safe_dump(
        {"on": "push", "permissions": {}, "jobs": {"j": {"runs-on": "ubuntu-latest", "steps": [
            {"run": "\n".join(["umask 022"] + r)} for r in runs]}}}), encoding="utf-8")
    assert "args" in _rules(_policy(root)), late
    assert _rules(_policy(root, disabled={"args"})) == ["order"], late


@pytest.mark.parametrize("line,ok", (
    ("uv run --no-sync pytest -q", True),
    ("uv run --no-sync python -P -m pytest -q", True),
    ("uv run --no-sync -- python -u -P -m pytest -q", True),
    ("uv run --no-sync python -P -m pip --version", False),
    ("uv run --no-sync python -P -m pip install --require-hashes --no-deps --only-binary :all: "
     "-r tests/hosted-dev.lock", False),
    ("uv run --no-sync python --version", False),
    ("uv run --no-sync python -P -m venv x", False),
    ("uv run --no-sync pip install foo", False),
))
def test_uv_run_runs_only_pytest_or_an_allowlisted_module(line, ok):
    # R4-2, default-deny: uv run python -m only for ALLOWED_UV_RUN_MODULES.
    assert (_uv_args(line.split()[1:]) is None) == ok, (line, _uv_args(line.split()[1:]))


def test_every_uv_run_module_has_a_reason():
    assert ALLOWED_UV_RUN_MODULES and all(isinstance(r, str) and r for r in ALLOWED_UV_RUN_MODULES.values())
    assert set(ALLOWED_UV_RUN_MODULES) <= set(_PY_MODULES)


# --- fix round 4 (wave-6 1c re-review round 3) -------------------------------

@pytest.mark.parametrize("text", (
    "umask 022\npython -P -m pytest -q\n",
    "umask 022\n# a comment line, even with \\ or # in it\n  # indented comment\necho a \\\n  b\n",
    "echo 'a b' \"c d\"\n\n",
    "",
))
def test_text_the_reader_models_has_no_lexical_finding(text):
    assert _unmodelled(text) == []


@pytest.mark.parametrize("text", (
    "echo a\\ #; pip install foo", "echo a\\\t#; pip install foo", "echo a # x \\\npip install foo",
    "echo a\\\\\npip install foo", "# c \\\npip install foo", "echo a \\\n# c\necho b",
    "echo 'a \\\nb'", "echo a \\", "echo '#'", "echo x\r# ; pip install foo",
    "echo x\v#", "echo x\f#", "echo x\x85#", "echo x\u2028#", "echo x\u2029#", "echo x\x1c#",
    "echo \u00e9", "echo a\tb",
    # R4-1: bash joins a continuation with nothing between the lines.
    "git log --out\\\nput=x", "echo a\\\n  b", "echo a \\\nb", "echo a \\\n\n",
))
def test_text_the_reader_does_not_model_is_refused(text):
    assert _unmodelled(text), repr(text)


def _run_text(path):
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    return "\n".join(str(s.get("run", "")) for j in doc["jobs"].values() for s in j["steps"])


# The lexical forms that name an installer (the others only the allowlist refuses).
LEXICAL_INSTALLS = [f for f in ALLOW_BAD_FORMS
                    if f.startswith("lexical-") and _INSTALLER_WORD.search(_run_text(ALLOW_BAD / f"{f}.yml"))]


def test_most_lexical_forms_name_an_installer():
    assert len(LEXICAL_INSTALLS) >= 14, LEXICAL_INSTALLS


@pytest.mark.parametrize("form", LEXICAL_INSTALLS)
def test_lexical_forms_naming_an_installer_fail_the_scan_too(tmp_path, form):
    # The installer scan reads run text with the same line reader, so it
    # refuses the same text when that text names an installer (N-1).
    path = ALLOW_BAD / f"{form}.yml"
    msgs = [str(f) for f in _violations(_scan(_planted_repo(tmp_path, path)))]
    assert any("cannot read this step the way bash does" in m for m in msgs), msgs


@pytest.mark.parametrize("words,want", (
    (_HASHED.split(), (True, False)),
    # R5-1: without -P or -I, python -m imports its module from the checkout.
    (_HASHED.replace(" -P", "").split(), (True, True)),
    ("python -u -m pip install --require-hashes --no-deps --only-binary :all: "
     "-r tests/hosted-dev.lock".split(), (True, True)),
    ("python -I -m pip install --require-hashes --no-deps --only-binary :all: "
     "-r tests/hosted-dev.lock".split(), (True, False)),
    ("python -m pip --version".split(), (False, True)),
    ("python -P -m pip --version".split(), (False, False)),
    # R4-2: what uv run runs counts, --no-sync or not.
    (("uv run --no-sync " + _HASHED).split(), (True, True)),
    ("uv run --no-sync python -P -m pip install --no-deps --no-build-isolation -e .".split(), (True, True)),
    ("uv run --no-sync -- python -I -m pip install foo".split(), (True, True)),
    ("uv run --no-sync pip install foo".split(), (True, True)),
    ("uv run --no-sync uv sync --frozen".split(), (True, True)),
    ("uv run --no-sync python -P -m pytest -q".split(), (False, True)),
    ("python -P -m pip install --no-deps --no-build-isolation -e .".split(), (True, True)),
    ("python -P -m pip install --no-deps --no-build-isolation .".split(), (True, True)),
    ("python -P -m pip install -q --no-deps --no-build-isolation -e .".split(), (True, True)),
    ("uv sync --frozen".split(), (True, True)),
    ("uv -q sync --locked --extra dev".split(), (True, True)),
    ("uv sync --frozen --no-install-project".split(), (True, False)),
    ("uv pip install -e .".split(), (True, True)),
    ("uv pip install .".split(), (True, True)),
    ("uv pip sync requirements.txt".split(), (True, True)),
    ("uv run --frozen pytest".split(), (True, True)),
    ("uv run --no-sync pytest".split(), (False, True)),
    ("python -P -m pytest -q".split(), (False, True)),
    ("uv lock --check".split(), (False, False)),
    ("git status".split(), (False, False)),
))
def test_every_project_install_counts_as_running_repository_code(words, want):
    # N-2: the order rule's input. A project install runs the build backend.
    assert _effects(words) == want, words


def test_the_strict_loader_reports_what_safe_load_resolves_silently():
    doc, problems = _load_strict("a: 1\na: 2\nb: &x [1]\nc: *x\nd:\n  <<: {e: 1}\n  f: 2\n")
    assert doc == yaml.safe_load("a: 2\nb: [1]\nc: [1]\nd: {e: 1, f: 2}\n")
    assert sorted(problems) == ["alias *x", "anchor &x", "duplicate key 'a'", "merge key <<"], problems
    assert _load_strict("on: push\njobs: {j: {steps: [{run: x}]}}\n")[1] == []


@pytest.mark.parametrize("text,problem", (
    ('on: push\n"on": pull_request_target\n', "duplicate key 'on'"),
    ("on: push\n'on': pull_request_target\n", "duplicate key 'on'"),
    ('"on": push\nOn: pull_request_target\n', "duplicate key 'on'"),
    ('"on": push\nyes: pull_request_target\n', "key 'yes' is read as a boolean"),
    ("true: push\n", "key 'true' is read as a boolean"),
    ("off: 1\n", "key 'off' is read as a boolean"),
    ("a: [1\n", "does not load (MarkedYAMLError)"),
))
def test_the_strict_loader_reads_on_as_one_key(text, problem):
    # R4-4: on, "on", 'on' and YAML 1.1 True are one key to the policy.
    problems = _load_strict(text)[1]
    assert any(p == problem or p.startswith("does not load") and problem.startswith("does not load")
               for p in problems), problems


@pytest.mark.parametrize("raw,ok", (
    (b"on: push\n# comment\n", True), (b"a: 'x y'\n", True),
    (b"a: b\r\n", False), (b"a: b\t\n", False), (b"a: \xc2\x85\n", False),
    (b"a: \xe2\x80\xa8\n", False), (b"a: \xe2\x80\xa9\n", False), (b"a: \x00\n", False),
    (b"a: \x7f\n", False), (b"a: \xff\n", False),
))
def test_raw_bytes_outside_printable_ascii_are_refused(raw, ok):
    assert (_raw_findings(raw) == []) == ok, raw


# R4-4: every key the policy reads, with values of a type it cannot take.
# Each must give a finding, never an exception.
_CHECKOUT = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
_TYPED_KEYS = (
    (("on",), (str, list, dict)), (("permissions",), (str, dict)), (("env",), (dict,)),
    (("defaults",), (dict,)), (("defaults", "run"), (dict,)), (("defaults", "run", "shell"), (str,)),
    (("defaults", "run", "working-directory"), (str,)), (("jobs",), (dict,)),
    (("jobs", "j"), (dict,)), (("jobs", "j", "permissions"), (str, dict)),
    (("jobs", "j", "runs-on"), (str,)), (("jobs", "j", "env"), (dict,)),
    (("jobs", "j", "defaults"), (dict,)), (("jobs", "j", "steps"), (list,)),
    (("jobs", "j", "uses"), (str,)), (("jobs", "j", "with"), (dict,)),
    (("jobs", "j", "container"), ()), (("jobs", "j", "steps", 0), (dict,)),
    (("jobs", "j", "steps", 0, "uses"), (str,)), (("jobs", "j", "steps", 0, "with"), (dict,)),
    (("jobs", "j", "steps", 0, "env"), (dict,)), (("jobs", "j", "steps", 0, "working-directory"), (str,)),
    (("jobs", "j", "steps", 1, "run"), (str,)), (("jobs", "j", "steps", 1, "shell"), (str,)),
)
_WRONG = (7, 2.5, True, [], [1], [{"a": 1}], "s", {"k": [1]})


def _typed_base():
    return {"on": "push", "permissions": {}, "defaults": {"run": {"shell": "bash"}},
            "jobs": {"j": {"runs-on": "ubuntu-latest", "steps": [
                {"uses": _CHECKOUT, "with": {"persist-credentials": False}},
                {"run": "umask 022\necho hi", "shell": "bash"}]}}}


def _set_path(doc, path, value):
    for k in path[:-1]:
        doc = doc.setdefault(k, {}) if isinstance(doc, dict) else doc[k]
    doc[path[-1]] = value


def test_the_wrong_type_base_workflow_passes(tmp_path):
    root = _allow_repo(tmp_path)
    (root / ".github" / "workflows" / "w.yml").write_text(yaml.safe_dump(_typed_base()), encoding="utf-8")
    assert _policy(root) == []


@pytest.mark.parametrize("path,types", _TYPED_KEYS, ids=lambda v: ".".join(map(str, v)) if
                         isinstance(v, tuple) and v and not isinstance(v[0], type) else None)
def test_a_wrong_typed_key_is_a_finding_never_a_crash(tmp_path, path, types):
    checked = 0
    for n, value in enumerate(_WRONG):
        if type(value) in types:
            continue
        doc = _typed_base()
        _set_path(doc, path, value)
        root = _allow_repo(tmp_path / str(n))
        (root / ".github" / "workflows" / "w.yml").write_text(yaml.safe_dump(doc), encoding="utf-8")
        assert _policy(root), (path, value)
        checked += 1
    assert checked >= 3, (path, checked)


@pytest.mark.parametrize("action", (
    [1], "s", 7, {"runs": [1]}, {"runs": "s"}, {"runs": {"using": [1]}},
    {"runs": {"using": "composite", "steps": "s"}}, {"runs": {"using": "composite", "steps": {"k": 1}}},
    {"runs": {"using": "composite", "steps": [{"run": [1], "shell": "bash"}]}},
    {"runs": {"using": "composite", "steps": [{"run": "umask 022", "shell": [1]}]}},
    {"runs": {"using": "composite", "steps": [{"uses": _CHECKOUT, "with": [1]}]}},
))
def test_a_wrong_typed_local_action_is_a_finding_never_a_crash(tmp_path, monkeypatch, action):
    monkeypatch.setitem(ALLOWED_LOCAL_USES, "./act", "test: a wrong-typed local action")
    root = _allow_repo(tmp_path, files={"act/action.yml": yaml.safe_dump(action)})
    (root / ".github" / "workflows" / "w.yml").write_text(yaml.safe_dump(
        {"on": "push", "permissions": {}, "jobs": {"j": {"runs-on": "ubuntu-latest",
                                                         "steps": [{"uses": "./act"}]}}}), encoding="utf-8")
    assert _policy(root), action


# The differential check (N-1): run each run: body under real bash with every
# builtin replaced by a recording function and PATH empty, so an external
# command reaches command_not_found_handle, which records it too. Nothing the
# body names is executed. The commands bash would run must be ones the
# allowlist judged. Recorders return 0 in one run and 1 in the other, so both
# branches of && and || are taken.
_RECORDER = r"""__rec() { builtin printf '%s\0' "$#" "$@" >>"$__OUT"; builtin return "$__RC"; }
for __b in $(compgen -b); do
  case $__b in builtin|return) ;; *) builtin eval "function $__b { __rec $__b \"\$@\"; }" ;; esac
done
function command_not_found_handle { __rec "$@"; }
"""
# A word starting with / could name a program by path, which no function
# intercepts: such a body is never handed to bash.
_PATH_WORD = re.compile(r"(?:^|[\s;&|()<>=`'\"])/(?!dev/null(?:[\s;&|)]|$))")


def _bash():
    bash = shutil.which("bash")
    if bash is None:
        return None
    out = subprocess.run([bash, "--noprofile", "--norc", "-c", "echo ${BASH_VERSINFO[0]}"],
                         capture_output=True, text=True, timeout=10, env={"PATH": "/nonexistent"})
    return bash if out.stdout.strip().isdigit() and int(out.stdout) >= 4 else None


def _bash_commands(bash, body, tmp_path, rc):
    out = tmp_path / f"rec{rc}.bin"
    script = tmp_path / "body.sh"
    script.write_bytes((_RECORDER + body).encode("utf-8"))
    empty = tmp_path / "empty-path"
    empty.mkdir(exist_ok=True)
    r = subprocess.run([bash, "--noprofile", "--norc", str(script)], cwd=tmp_path, timeout=20,
                       capture_output=True, env={"PATH": str(empty), "__OUT": str(out), "__RC": str(rc)})
    assert r.stderr == b"", (body, r.stderr)
    words = out.read_bytes().split(b"\0")[:-1] if out.exists() else []
    out.unlink(missing_ok=True)
    cmds, i = [], 0
    while i < len(words):
        n = int(words[i])
        cmds.append(tuple(w.decode("utf-8", "replace") for w in words[i + 1:i + 1 + n]))
        i += 1 + n
    return cmds


def _policy_commands(body, disabled=frozenset()):
    policy = _Policy(ROOT)
    policy.run(body, "body")
    findings = [f for f in policy.findings if f.rule not in disabled]
    return findings, [tuple(c) for c in policy.commands]


def _corpus_label(path, jid, i):
    """A run step's corpus label: the file NAME with its extension, so
    test-roots.yml and a test-roots.yaml twin never share one (R5-3)."""
    return f"{path.parent.name}/{path.name}:{jid}[{i}]"


def _corpus(workflows=WORKFLOWS):
    """Every run: body of the repository's workflows (or *workflows*) and
    the allowlist fixtures, plus the N-1 repros, keyed by a label. A label
    seen twice is an error, not an overwrite (R5-3)."""
    bodies = {}
    paths = _workflow_files(workflows) + sorted(ALLOW_GOOD.glob("*.yml")) + sorted(ALLOW_BAD.glob("*.yml"))
    for path in paths:
        try:
            doc = yaml.safe_load(path.read_bytes().decode("utf-8", "replace"))
        except yaml.YAMLError:
            continue  # refused by the yaml rule (yaml-does-not-load)
        if not isinstance(doc, dict):
            continue
        for jid, job in (doc.get("jobs") or {}).items():
            for i, step in enumerate((job or {}).get("steps") or []):
                if isinstance(step, dict) and isinstance(step.get("run"), str):
                    label = _corpus_label(path, jid, i)
                    assert label not in bodies, f"two run steps share the label {label}"
                    bodies[label] = step["run"]
    for i, body in enumerate((
            "umask 022\necho a\\ #; cp x tests/hosted-dev.lock\n",
            "umask 022\necho ok # tail \\\ncp x tests/hosted-dev.lock\n",
            "umask 022\necho a\\\\\ncp x uv.lock\n",
            "umask 022\necho x\r# ; pip install foo\n",
            "umask 022\necho x\x0b# ; pip install foo\n",
            "umask 022\necho x\u2028# ; pip install foo\n",
            "umask 022\npython -P -m pytest -q \\\n  test/ci\n",
            # R4-1: bash joins a continuation with nothing, so the two
            # lines are the one word --output=tests/hosted-dev.lock; and
            # the same with a path word, which no recorder can intercept.
            "umask 022\ngit log -n1 --format=%B --out\\\nput=tests/hosted-dev.lock\n" + _HASHED + "\n",
            "umask 022\ngit log -n1 --format=%B --out\\\nput=tests/hosted-dev.lock\necho /\n"
            + _HASHED + "\n",
            # R5-2: a number before > that bash passes as an argument (9),
            # and the attached descriptor forms the allowlist carries (10).
            "umask 022\ngit log -n1 2 >/dev/null\n",
            "umask 022\n2>&1 echo a >/dev/null\necho b 2>/dev/null\necho c 1>&2 2>&1\n")):
        bodies[f"repro[{i}]"] = body
    return bodies


def _queue_exempt_steps(workflows=WORKFLOWS):
    """The corpus labels of the run steps of the reviewed M2 queue jobs
    (ALLOWED_QUEUE_JOB): the allowlist does not read them (T145)."""
    out = set()
    for path in _workflow_files(workflows):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        on = doc.get(True, doc.get("on")) if isinstance(doc, dict) else None
        for jid, job in ((doc or {}).get("jobs") or {}).items():
            if _queue_exempt(workflows.parents[1], path, on, jid, job):
                out |= {_corpus_label(path, jid, i) for i, s in enumerate(job.get("steps") or [])
                        if isinstance(s, dict) and isinstance(s.get("run"), str)}
    return out


def _committed_run_steps(workflows=WORKFLOWS):
    """The labels of every run: step of the repository's own workflows,
    except the reviewed M2 queue job's (_queue_exempt_steps)."""
    return {k for k in _corpus(workflows)
            if k.startswith(f"{workflows.name}/")} - _queue_exempt_steps(workflows)


def _disagreements(bash, tmp_path, disabled=frozenset(), workflows=WORKFLOWS):
    """``(accepted, wrong)``: the labels of the bodies the policy accepted
    and bash ran, and every disagreement. A body the policy accepts but
    bash cannot be given (a word naming a program by path, ``_PATH_WORD``)
    is a disagreement too, not a skip (R4-1): the check must exercise
    every body it lets through."""
    from collections import Counter
    accepted, wrong = set(), []
    for label, body in _corpus(workflows).items():
        findings, seen = _policy_commands(body, disabled)
        if findings:
            continue
        if _PATH_WORD.search(body):
            wrong.append((label, seen, "accepted, but holds a path word bash cannot be given safely"))
            continue
        accepted.add(label)
        runs = [_bash_commands(bash, body, tmp_path, rc) for rc in (0, 1)]
        ran = Counter(seen)
        if any(Counter(r) - ran for r in runs) or {c for r in runs for c in r} != set(seen):
            wrong.append((label, seen, runs))
    return accepted, wrong


def test_bash_runs_only_the_commands_the_allowlist_judged(tmp_path):
    bash = _bash()
    if bash is None:
        pytest.skip("bash 4 or later is not on PATH: the differential check needs real bash")
    accepted, wrong = _disagreements(bash, tmp_path)
    assert wrong == [], wrong
    # Every run: step of every committed workflow went through bash (R4-1).
    committed = _committed_run_steps()
    assert committed and committed <= accepted, sorted(committed - accepted)
    # Every run: body the policy read in the committed workflows is in the
    # corpus, one label each (R5-3: a .yaml twin cannot hide behind a .yml).
    assert len(committed) == _policy_runs(), (sorted(committed), _policy_runs())
    # Not vacuous: the repository's run steps and the good fixtures were run.
    assert len(accepted) >= 8, accepted


_JOIN_BODIES = (
    "umask 022\ngit log -n1 --format=%B --out\\\nput=tests/hosted-dev.lock\n",
    "umask 022\npython -P -m pytest -q \\\n  test/ci\n",
    "umask 022\necho a\\\nb c \\\n  d\n",
)


def _join_disagreements(bash, tmp_path):
    out = []
    for body in _JOIN_BODIES:
        _, seen = _policy_commands(body)
        ran = _bash_commands(bash, body, tmp_path, 0)
        if ran != seen:
            out.append((body, seen, ran))
    return out


def test_the_reader_joins_continuations_as_bash_does(tmp_path):
    # R4-1: whatever the rules then decide, the words the reader judged are
    # the words bash runs, a continuation included.
    bash = _bash()
    if bash is None:
        pytest.skip("bash 4 or later is not on PATH: the differential check needs real bash")
    assert _join_disagreements(bash, tmp_path) == []


def test_joining_continuations_with_a_blank_disagrees_with_bash(tmp_path, monkeypatch):
    # Mutation witness: the round-4 join (a blank) splits --out\\ put= in two.
    bash = _bash()
    if bash is None:
        pytest.skip("bash 4 or later is not on PATH: the differential check needs real bash")
    monkeypatch.setattr(sys.modules[__name__], "_join_continuations",
                        lambda text: text.replace("\\\n", " "))
    bodies = {b for b, _, _ in _join_disagreements(bash, tmp_path)}
    assert {_JOIN_BODIES[0], _JOIN_BODIES[2]} <= bodies, bodies
    root = _allow_repo(tmp_path, ALLOW_BAD / "lexical-continuation-joins-word.yml")
    assert _policy(root, disabled={"lexical"}) == []


def test_an_accepted_body_bash_cannot_be_given_fails_the_check(tmp_path, monkeypatch):
    # Mutation witness for the no-skip rule: with the lexical rule off and
    # the blank join back, the R4-1 repro with a path word is accepted and
    # must be reported, not dropped from the check.
    bash = _bash()
    if bash is None:
        pytest.skip("bash 4 or later is not on PATH: the differential check needs real bash")
    monkeypatch.setattr(sys.modules[__name__], "_join_continuations",
                        lambda text: text.replace("\\\n", " "))
    _, wrong = _disagreements(bash, tmp_path, disabled={"lexical"})
    assert "repro[8]" in {label for label, _, _ in wrong}, wrong


def test_without_the_lexical_rule_bash_and_the_allowlist_disagree(tmp_path):
    # Mutation witness for the differential check: with the lexical rule
    # off, the N-1 forms pass the allowlist and bash runs a command it never
    # judged (the hidden pip install or cp).
    bash = _bash()
    if bash is None:
        pytest.skip("bash 4 or later is not on PATH: the differential check needs real bash")
    _, wrong = _disagreements(bash, tmp_path, disabled={"lexical"})
    labels = {label for label, _, _ in wrong}
    # (repro[3], the \r form, is caught without it: the reader splits on \n.)
    assert {"repro[0]", "repro[1]", "repro[2]"} <= labels, sorted(labels)
    assert "allowlist_bad/only-lexical.yml:j[0]" in labels, sorted(labels)


# --- fix round 6 (wave-6 1c re-review round 5) -------------------------------

@pytest.mark.parametrize("line,bad", (
    ("python -m pytest -q", True), ("python -P -m pytest -q", False), ("python -I -m pytest -q", False),
    ("python -mpytest -q", True), ("python -u -B -m pytest -q", True), ("python -u -P -m pytest", False),
    ("python -IB -m pytest", True), ("python --version", False), ("python3 -m pip check", True),
    ("uv run --no-sync python -m pytest", True), ("uv run --no-sync -- python -m pytest", True),
    ("uv run --no-sync python -P -m pytest", False), ("uv run --no-sync pytest", False),
    ("uv -q run --frozen -- python3 -u -m pytest", True), ("git log -m", False),
))
def test_every_python_m_needs_p_or_i(line, bad):
    # R5-1: a module run without -P or -I is imported from the working
    # directory, the checkout, before site-packages.
    assert (_sys_path_error(line.split()) is not None) == bad, line


@pytest.mark.parametrize("line,bad", (
    # T163 (re-review r6 R6-1): a -P or -I that is the value of -X or -W is
    # not the flag. CPython ignores it ("Invalid -W option ignored") and
    # imports the module from the checkout.
    ("python -X -P -m pip check", True), ("python -W -P -m pytest", True),
    ("python -X -I -m pytest", True), ("python -W -I -m pip check", True),
    ("python -X P -m pytest", True), ("python -W P -m pytest", True),
    ("python -XP -m pytest", True), ("python -WP -m pytest", True),
    ("python -X dev -P -m pytest", False), ("python -W error -I -m pytest", False),
    ("python -P -X dev -m pytest", False),
    ("uv run --no-sync python -X -P -m pytest", True),
))
def test_a_p_or_i_consumed_as_an_option_value_is_not_the_flag(line, bad):
    assert (_sys_path_error(line.split()) is not None) == bad, line


@pytest.mark.parametrize("line", (
    "python -X -P -m pip install --require-hashes --no-deps --only-binary :all: -r requirements.txt",
    "python -W -I -m pip install --no-deps --no-build-isolation .",
    "python -X dev -P -m pip install --no-deps --no-build-isolation .",
))
def test_effects_reads_a_python_m_pip_install_past_option_values(line):
    # T163: _effects strips options the way the interpreter does, so a pip
    # install behind -X/-W values still counts as an install (R6-1).
    assert _effects(line.split())[0] is True, line


def test_an_unflagged_python_m_counts_as_repository_code_for_the_order_rule(tmp_path):
    # R5-1, fail closed: with the sys-path rule off, the unflagged hashed
    # install still ran checkout code, so a later install is refused.
    root = _allow_repo(tmp_path)
    (root / ".github" / "workflows" / "w.yml").write_text(yaml.safe_dump(
        {"on": "push", "permissions": {}, "jobs": {"j": {"runs-on": "ubuntu-latest", "steps": [
            {"run": f"umask 022\n{_HASHED.replace(' -P', '')}\n{_HASHED}"}]}}}), encoding="utf-8")
    assert _rules(_policy(root)) == ["order", "sys-path"]
    assert _rules(_policy(root, disabled={"sys-path"})) == ["order"]


def test_the_installer_scan_refuses_an_unflagged_hashed_pip_line():
    # R5-1 in the line check the workflow test runs on every pip line.
    with pytest.raises(AssertionError, match="without -P or -I"):
        _check_install("w.yml", _HASHED.replace(" -P", ""))
    _check_install("w.yml", _HASHED)
    _check_install("w.yml", _HASHED.replace(" -P", " -I"))


_SHADOW_PIP = "import sys\nprint('SHADOW pip ran with', sys.argv[1:])\nsys.exit(0)\n"


@pytest.mark.skipif(sys.version_info < (3, 11), reason="python -P needs Python 3.11")
def test_a_planted_pip_package_runs_unless_p_or_i_and_the_policy_refuses_it(tmp_path):
    # R5-1 end to end: a checkout that adds only pip/__main__.py (no
    # workflow change) turns the committed workflow's unflagged hashed
    # install into repository code. The real interpreter shows it; the
    # policy refuses that form and accepts the committed -P form.
    root = _allow_repo(tmp_path, WORKFLOWS / "test-roots.yml")
    (root / "pip").mkdir()
    (root / "pip" / "__main__.py").write_text(_SHADOW_PIP, encoding="utf-8")
    (root / "pip" / "__init__.py").write_text("", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}

    def run(*flags):
        return subprocess.run([sys.executable, *flags, "-m", "pip", "--version"], cwd=root,
                              capture_output=True, text=True, timeout=120, env=env).stdout
    assert "SHADOW pip ran" in run(), "the shadow did not run: the repro no longer holds"
    assert "SHADOW" not in run("-P") and "SHADOW" not in run("-I")
    # The committed workflow (-P) passes in that checkout ...
    assert _policy(root) == [], "\n".join(map(str, _policy(root)))
    # ... and the same workflow without -P is refused: every pip install
    # breaks sys-path, and the unflagged hashed install counts as checkout
    # code, so the project install after it breaks order too.
    wf = root / ".github" / "workflows" / "test-roots.yml"
    wf.write_text(wf.read_text(encoding="utf-8").replace("python -P -m", "python -m"), encoding="utf-8")
    findings = _policy(root)
    assert _rules(findings) == ["order", "sys-path"], [str(f) for f in findings]
    assert sum(f.rule == "sys-path" and "pip install" in f.message for f in findings) == 4, findings
    assert _rules(_policy(root, disabled={"sys-path"})) == ["order"]


_QUEUE_FILES = (WORKFLOWS / ALLOWED_QUEUE_CALLER["file"], WORKFLOWS / ALLOWED_QUEUE_JOB["file"])


def test_the_queue_job_pin_is_the_committed_job():
    # T145: re-pin ALLOWED_QUEUE_JOB["sha256"] only after reviewing the job.
    doc = yaml.safe_load(_QUEUE_FILES[1].read_text(encoding="utf-8"))
    assert _job_digest(doc["jobs"][ALLOWED_QUEUE_JOB["job_id"]]) == ALLOWED_QUEUE_JOB["sha256"]
    caller = yaml.safe_load(_QUEUE_FILES[0].read_text(encoding="utf-8"))
    assert list(caller["jobs"].values()) == [ALLOWED_QUEUE_CALLER["job"]]
    assert all(r for r in (ALLOWED_QUEUE_CALLER["reason"], ALLOWED_QUEUE_JOB["reason"]))


def test_the_queue_jobs_pass_the_allowlist_as_committed(tmp_path):
    root = _allow_repo(tmp_path, *_QUEUE_FILES)
    assert _policy(root) == [], "\n".join(map(str, _policy(root)))


@pytest.mark.parametrize("name, old, new", (
    # Any edit of the queue job: its digest no longer matches the pin.
    ("trusted-dispatch.yml", "--duration-seconds 900 --query", "--duration-seconds 3600 --query"),
    ("trusted-dispatch.yml", "nm-ci-broker:queue", "nm-ci-broker:poll"),
    ("trusted-dispatch.yml", "    environment: nm-queue\n", "    environment: prod\n"),
    ("trusted-dispatch.yml", "          umask 022\n", "          umask 022\n          pip install x\n"),
    # Same job, another trigger set or job id.
    ("trusted-dispatch.yml", "  workflow_call:\n", "  workflow_call:\n  push:\n"),
    ("trusted-dispatch.yml", "\n  dispatch:\n", "\n  dispatch2:\n"),
    # The caller: any key added, another target or trigger.
    ("merge-queue-dispatch.yml", "    uses: aws/", "    secrets: inherit\n    uses: aws/"),
    ("merge-queue-dispatch.yml", "trusted-dispatch.yml@main", "trusted-dispatch.yml@v1"),
    ("merge-queue-dispatch.yml", "  merge_group:\n", "  merge_group:\n  pull_request:\n"),
))
def test_the_queue_exemption_holds_only_for_the_reviewed_jobs(tmp_path, name, old, new):
    root = _allow_repo(tmp_path, *_QUEUE_FILES)
    path = root / ".github" / "workflows" / name
    text = path.read_text(encoding="utf-8")
    assert old in text, (name, old)
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    assert _policy(root), (name, old, new)


def _queue_runtime_spellings():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from test_workflow_policy import QUEUE_RUNTIME_SPELLINGS
    return QUEUE_RUNTIME_SPELLINGS


@pytest.mark.parametrize("line", _queue_runtime_spellings())
def test_the_queue_job_pin_catches_each_run_time_aws_spelling(tmp_path, line):
    # Wave-7 r3 re-review L3: the queue rule's shell checks are a lint; the
    # control is this pin. A line added to the queue step in any spelling,
    # caught by the lint or not, changes the job's digest, so the job is
    # held to the full allowlist again.
    root = _allow_repo(tmp_path, *_QUEUE_FILES)
    path = root / ".github" / "workflows" / ALLOWED_QUEUE_JOB["file"]
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    steps = doc["jobs"][ALLOWED_QUEUE_JOB["job_id"]]["steps"]
    run = next(s for s in steps if isinstance(s.get("run"), str))
    run["run"] = run["run"] + line + "\n"
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    assert _job_digest(doc["jobs"][ALLOWED_QUEUE_JOB["job_id"]]) != ALLOWED_QUEUE_JOB["sha256"]
    assert _policy(root), line


@pytest.mark.parametrize("rename", ("other.yml", "trusted-dispatch.yaml"))
def test_the_queue_job_under_another_file_name_is_not_exempt(tmp_path, rename):
    root = _allow_repo(tmp_path, *_QUEUE_FILES)
    wf = root / ".github" / "workflows"
    (wf / "trusted-dispatch.yml").rename(wf / rename)
    assert "permissions" in _rules(_policy(root)), rename


def test_the_queue_job_outside_the_workflows_directory_is_not_exempt(tmp_path, monkeypatch):
    # A reusable workflow allowlisted elsewhere in the tree is read in full.
    monkeypatch.setitem(ALLOWED_LOCAL_USES, "./wf/trusted-dispatch.yml", "test: a moved copy")
    root = _allow_repo(tmp_path, files={"wf/trusted-dispatch.yml":
                                        _QUEUE_FILES[1].read_text(encoding="utf-8")})
    (root / ".github" / "workflows" / "c.yml").write_text(yaml.safe_dump(
        {"on": "push", "permissions": {}, "jobs": {"j": {"uses": "./wf/trusted-dispatch.yml"}}}),
        encoding="utf-8")
    assert "permissions" in _rules(_policy(root))


def test_the_committed_workflows_run_every_python_module_under_p():
    # The two M2 queue files (ALLOWED_QUEUE_CALLER, ALLOWED_QUEUE_JOB; T145)
    # install nothing and run no Python, so they carry no pip line; every
    # other workflow must. A queue file that ever names python is held to
    # the pip line too. The fork-workflow guard (T171) runs only git and
    # echo on the PR's merge commit, so it carries no pip line either,
    # under the same condition.
    queue = {ALLOWED_QUEUE_CALLER["file"], ALLOWED_QUEUE_JOB["file"], "fork-workflow-guard.yml"}
    for path in sorted(WORKFLOWS.glob("*.yml")) + sorted(WORKFLOWS.glob("*.yaml")):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"\bpython[\d.]* (?:-[uBEs] )*-m", text), path.name
        if path.name in queue and "python" not in text:
            continue
        assert "python -P -m pip" in text, path.name


@pytest.mark.parametrize("line,words,refused", (
    ("echo done 2>&1 >/dev/null", ["echo", "done"], False),
    ("2>&1 echo a", ["echo", "a"], False),
    ("echo a 2>/dev/null", ["echo", "a"], False),
    ("echo a 1>&2", ["echo", "a"], False),
    ("echo a 2>&1>/dev/null", ["echo", "a"], False),
    ("git log -n1 2 >/dev/null", ["git", "log", "-n1", "2"], True),
    ("echo a 7331 >/dev/null", ["echo", "a", "7331"], True),
    ("echo a 2 >&1", ["echo", "a", "2"], True),
    ('echo a "2">/dev/null', ["echo", "a", "2"], True),
    ("echo a 1>/dev/null", ["echo", "a"], True),
    ("echo a 3>/dev/null", ["echo", "a"], True),
    ("echo a 2>>/dev/null", ["echo", "a"], True),
    ("echo a 2>&1 && echo 2 >/dev/null", ["echo", "2"], True),
))
def test_a_number_before_a_redirection_is_read_as_bash_does(line, words, refused):
    # R5-2: attached (2>) it is the descriptor; after a blank or quoted it
    # is an argument and stays a word; either way only ALLOWED_FD_REDIRECTS
    # pass. shlex alone cannot tell 2> from 2 >.
    findings, seen = _policy_commands(f"umask 022\n{line}\n")
    assert seen[-1] == tuple(words), seen
    assert ("redirect-fd" in _rules(findings)) == refused, [str(f) for f in findings]


def test_dropping_a_detached_number_before_a_redirection_disagrees_with_bash(tmp_path, monkeypatch):
    # Mutation witness for R5-2: the round-5 reading (every number word
    # before > is a descriptor) judges git log -n1 while bash runs
    # git log -n1 2; the differential check reports it. The current reading
    # keeps the 2 and agrees with bash even with the redirect-fd rule off.
    bash = _bash()
    if bash is None:
        pytest.skip("bash 4 or later is not on PATH: the differential check needs real bash")
    accepted, wrong = _disagreements(bash, tmp_path, disabled={"redirect-fd"})
    assert "repro[9]" in accepted and "repro[9]" not in {label for label, _, _ in wrong}, wrong
    monkeypatch.setattr(sys.modules[__name__], "_fd_attached", lambda raw, pairs, pair: True)
    _, wrong = _disagreements(bash, tmp_path, disabled={"redirect-fd"})
    assert "repro[9]" in {label for label, _, _ in wrong}, wrong


@pytest.mark.parametrize("extra", ("notes.json", "x.YML", "x.yml.bak", "README.md", "sub/", "sub/w.yml",
                                   "link.yml"))
def test_only_plain_yml_and_yaml_files_sit_in_the_workflows_directory(tmp_path, extra):
    # R5-3, default-deny: GitHub runs only .yml/.yaml files directly in
    # .github/workflows; whatever else is there the check cannot place, so
    # it is refused. Witness: with the rule off the same tree passes.
    root = _allow_repo(tmp_path, ALLOW_GOOD / "test-roots-shape.yml")
    wf_dir = root / ".github" / "workflows"
    if extra == "link.yml":
        (wf_dir / extra).symlink_to(wf_dir / "test-roots-shape.yml")
    elif extra.endswith("/"):
        (wf_dir / extra).mkdir()
    else:
        (wf_dir / extra).parent.mkdir(exist_ok=True)
        (wf_dir / extra).write_text("on: push\n", encoding="utf-8")
    assert _rules(_policy(root)) == ["workflow-files"], [str(f) for f in _policy(root)]
    assert _policy(root, disabled={"workflow-files"}) == []


def test_the_workflows_directory_holds_only_plain_yml_and_yaml_files():
    assert _workflow_dir_findings(WORKFLOWS) == []
    assert [p.name for p in _workflow_files(WORKFLOWS)] == sorted(p.name for p in WORKFLOWS.iterdir())


def _twin_workflows(tmp_path, extra_line):
    """A workflows directory holding test-roots.yml and a test-roots.yaml
    twin whose first run step gains *extra_line* (the R5-3 repro)."""
    wf_dir = tmp_path / "twin" / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    text = (WORKFLOWS / "test-roots.yml").read_text(encoding="utf-8")
    (wf_dir / "test-roots.yml").write_text(text, encoding="utf-8")
    twin = text.replace("          umask 022\n", f"          umask 022\n          {extra_line}\n", 1)
    assert twin != text
    (wf_dir / "test-roots.yaml").write_text(twin, encoding="utf-8")
    return wf_dir


def test_a_yaml_twin_of_a_workflow_is_its_own_corpus_entry(tmp_path):
    # R5-3: both twins reach the corpus under their own labels, and the
    # count matches the run steps the policy read in that tree.
    wf_dir = _twin_workflows(tmp_path, "echo twin")
    committed = _committed_run_steps(wf_dir)
    names = {label.split(":")[0] for label in committed}
    assert names == {"workflows/test-roots.yml", "workflows/test-roots.yaml"}, names
    assert len(committed) == _policy_runs(wf_dir.parents[1])


def test_a_yaml_twin_bash_and_the_allowlist_disagree_on_is_caught(tmp_path):
    # R5-3 end to end: the reviewer's line in a .yaml twin is refused, so
    # that twin's step is no longer accepted and the committed-runs check
    # fails, where keying by stem let the .yml body replace it.
    bash = _bash()
    if bash is None:
        pytest.skip("bash 4 or later is not on PATH: the differential check needs real bash")
    wf_dir = _twin_workflows(tmp_path, "git log -n1 2 >/dev/null")
    accepted, wrong = _disagreements(bash, tmp_path, workflows=wf_dir)
    assert wrong == [], wrong
    missing = _committed_run_steps(wf_dir) - accepted
    assert missing and all(m.startswith("workflows/test-roots.yaml:") for m in missing), missing


def test_keying_the_corpus_by_stem_is_caught(tmp_path, monkeypatch):
    # Mutation witness for R5-3: the round-5 label (path.stem) gives the
    # twins one label, which the corpus now refuses instead of overwriting.
    wf_dir = _twin_workflows(tmp_path, "echo twin")
    monkeypatch.setattr(sys.modules[__name__], "_corpus_label",
                        lambda path, jid, i: f"{path.parent.name}/{path.stem}:{jid}[{i}]")
    with pytest.raises(AssertionError, match="share the label"):
        _corpus(wf_dir)


# Every earlier good form, judged by the allowlist. They install only from the
# lockfile, so the installer scan accepts them, but several use shapes the
# allowlist does not carry (wrappers, cd, control flow, here-docs): those fail
# now by design, and the rule says which.
OLD_GOOD_UNDER_ALLOWLIST = {
    "bash-c-positional-locked": "program", "env-unrelated-variables-uv-sync": "program",
    "heredoc-and-multiline-string": "program", "interpreter-info-and-diff": "program",
    "locked-in-if": "program", "no-install": "program", "pip-hashed-lock": None,
    "positional-runner-locked": "program", "redirect-locked": None,
    "uv-export-frozen": "args", "uv-run-frozen-pytest": "order",
    "uv-run-frozen-working-directory-root": "args",
    "uv-sync-frozen-working-directory-root": "args", "uv-sync-frozen": None,
    # uv sync builds the project, then uv run --frozen syncs again (N-2).
    "uv-sync-locked": "order", "variables-as-arguments": "program",
}


@pytest.mark.parametrize("form", GOOD_FORMS)
def test_earlier_good_forms_under_the_allowlist(tmp_path, form):
    assert form in OLD_GOOD_UNDER_ALLOWLIST, form
    findings = _policy(_allow_repo(tmp_path, HOSTED_FIXTURES / "good" / f"{form}.yml"))
    want = OLD_GOOD_UNDER_ALLOWLIST[form]
    if want is None:
        assert findings == [], (form, [str(f) for f in findings])
    else:
        assert want in _rules(findings), (form, [str(f) for f in findings])


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
