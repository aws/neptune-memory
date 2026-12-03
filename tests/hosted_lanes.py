# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Hosted lane drivers: one test function per ci.yml / changelog.yml job
(T56, T165; design 5.5 "pull_request" row).

The hosted install policy (``test/ci/test_hosted_install_pinned.py``) lets a
workflow ``run:`` step call only allowlisted programs with literal
arguments: ``python -P -m pip`` in the hashed forms and ``python -P -m
pytest``, no script, no expansion, no substitution. So every hosted check is
a test function in this file, and each job runs exactly one of them by node
id::

    python -P -m pytest -q -p no:cacheprovider tests/hosted_lanes.py::test_lint

``test/ci/test_workflow_policy.py`` checks that each job names one function
that exists here, and ``test/ci/test_hosted_lanes.py`` tests the helpers.
``tests/`` is not a test root, so test-roots never collects this file, and
these functions are not registry entries: each is a whole job, and a skip
would hide it, so every one fails (never skips) when its input is missing.

The inputs come from what GitHub sets in every job, never from an
expression in a ``run:`` step: ``GITHUB_EVENT_NAME`` and the event payload
at ``GITHUB_EVENT_PATH``; the unit-h matrix group arrives as
``NM_UNIT_H_GROUP`` (a step ``env:`` mapped from ``matrix.group``), the
CHANGELOG job token as ``GITHUB_TOKEN``.

Lanes:

- ``test_lint``: the pinned tools of ``tests/tools.lock`` (installed by
  checksum with ``tests/install_tools.py``): actionlint and ``zizmor
  --offline`` over ``.github/workflows``, ruff for syntax errors on the whole
  tree plus undefined names on the CI code (``RUFF_*`` below); the registry
  schema; no gitlinks at HEAD.
- ``test_reserved_paths``: ``.github/scripts/reserved_paths.py`` over the
  event's range (``diff_base`` ... HEAD).
- ``test_gitleaks`` (gitleaks.yml): gitleaks from ``tests/tools.lock`` over
  the full history of HEAD, findings redacted.
- ``test_generated_up_to_date``: ``tests/check_generated.py`` in hosted mode.
- ``test_unit_h_group``: every hosted file of one registry root (a group of
  the unit-h matrix, generated here from ``tests/registry.toml``; it is never
  committed), each in its own child, then the per-file count gate
  (``tests/count_gate.py``) over that group's hosted floors from the merged
  registry and floors baseline (an H/T file's ``hosted_min_executed``). It
  prints one line per child (exit code, executed count, seconds) as it
  finishes and, after the gate, a path | executed | floor | status table,
  also appended to ``$GITHUB_STEP_SUMMARY`` when set.
- ``test_install_smoke``: the installed (not the checkout's) package starts
  with ``NEPTUNE_GRAPH_ID=local`` and no AWS identity, and registers tools.
- ``test_kirocrew_install_path``: the KiroCrew app's public install path test
  (T38) in a child, held to its registry floor.
- ``test_changelog_field``: ``.github/scripts/changelog_field.py`` on the
  pull_request event.
"""
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    # Repository code is imported on purpose: every lane runs after the
    # job's installs, and running the tree's checks is what the lane is for.
    sys.path.insert(0, str(ROOT))

WORKFLOWS = ROOT / ".github" / "workflows"
SCRIPTS = ROOT / ".github" / "scripts"
KIROCREW_INSTALL_PATH = "integrations/kirocrew/test/test_public_install_path.py"
# ruff: syntax errors and undefined names (F82) on the whole tree. F82 was
# scoped to the CI code until the product tree's F821 findings were fixed
# (T174, T185); it now gates every path, so a new undefined name is red here.
RUFF_SYNTAX = ("--select", "E9,F63,F7")
RUFF_CI = ("--select", "E9,F63,F7,F82")
RUFF_CI_PATHS = (".",)
# actionlint's shellcheck and pyflakes integrations run only when those tools
# happen to be on PATH, so a local and a hosted run would differ; they are
# off, and the hosted allowlist already bounds what a run: step may hold.
ACTIONLINT_FLAGS = ("-shellcheck=", "-pyflakes=")
# gitleaks over the history of HEAD, default rules. --redact: the job log is
# public and a finding may be a live secret, so the matched value is never
# printed (the rule, file, line and commit are). --exit-code 1 on a finding.
GITLEAKS_FLAGS = ("--log-opts=HEAD", "--redact", "--verbose", "--no-banner", "--no-color",
                  "--exit-code", "1")
CHILD_TIMEOUT = 1200
_SHA = re.compile(r"[0-9a-f]{40}")
_GROUP = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*")
# pytest 9's builtin subtests plugin adds "N subtests passed" (and skipped,
# xfailed) parts to the summary. A subtest is not a case: those parts are
# matched so the line still parses, and not counted.
_PYTEST_SUMMARY = re.compile(
    r"^=*\s*(?P<body>(?:\d+ (?:subtests )?(?:passed|failed|errors?|skipped|xfailed|xpassed|"
    r"deselected|warnings?)(?:, )?)+) in [\d.]+s", re.M)
_PYTEST_NONE = re.compile(r"^=*\s*no tests ran in [\d.]+s", re.M)
_PYTEST_PART = re.compile(
    r"(\d+) (subtests )?(passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?)")
# Script-mode result lines (a file that does not run under pytest:
# exec_proof.uses_pytest_runner is false), the shapes the trusted lane's
# shard logs are counted from: the file's own "X passed, Y failed" line,
# unittest's "Ran N tests" with its OK/FAILED line, and "All N ... tests
# passed". A script that drives pytest itself prints pytest's summary
# (_PYTEST_SUMMARY). The last such line in the output is the file's count.
_SCRIPT_RESULTS = re.compile(r"\b(\d+)\s+passed,\s*(\d+)\s+failed\b")
_UNITTEST_RAN = re.compile(r"^Ran (\d+) tests? in [\d.]+s\s*$")
_UNITTEST_END = re.compile(r"^(?:OK|FAILED)(?: \((?P<parts>[^)]*)\))?\s*$")
_ALL_PASSED = re.compile(r"\bAll\s+(\d+)\b[^\n]*\btests?\s+passed\b")
_TMUX_HEADER = re.compile(r"^=== Running (.+) test ===\s*$")
_TMUX_NAME = re.compile(r"[a-z0-9]+(?:[ -][a-z0-9]+)*")
_CHECK = re.compile(r"^\s*[✓✗] ")
# Colour codes (SGR) some suites print around the mark, as in "\x1b[32m✓\x1b[0m".
_SGR = re.compile(r"\x1b\[[0-9;]*m")
# The via harnesses whose output says which script each case belongs to.
VIA_PARSERS = {"test/test_tmux_shell.py": "tmux"}
_TMUX_SCRIPT = re.compile(r"bin/tmux/test-([a-z0-9]+(?:-[a-z0-9]+)*)\.sh")


class LaneError(AssertionError):
    """A lane cannot decide: an input is missing or malformed (fail closed)."""


# --- inputs ----------------------------------------------------------------------


def event():
    """``(event name, payload)`` from GitHub's own job environment."""
    name = os.environ.get("GITHUB_EVENT_NAME", "")
    path = os.environ.get("GITHUB_EVENT_PATH", "")
    if not name or not path:
        raise LaneError("GITHUB_EVENT_NAME and GITHUB_EVENT_PATH must be set (a GitHub job)")
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LaneError(f"cannot read the event payload: {exc}") from exc
    if not isinstance(payload, dict):
        raise LaneError("the event payload is not an object")
    return name, payload


def diff_base(name, payload):
    """The base of the range a PR-like event changes; HEAD is the head.

    pull_request: the PR's base commit (HEAD is the merge commit, so
    base...HEAD is the PR's change). merge_group: the queue entry's base.
    push: ``before`` (a new branch has none: refused). workflow_dispatch:
    the parent of HEAD. Any other event, or a value that is not a commit id,
    fails closed."""
    def sha(value, what):
        if not (isinstance(value, str) and _SHA.fullmatch(value) and value != "0" * 40):
            raise LaneError(f"{name}: {what} is not a commit id: {value!r}")
        return value

    if name == "pull_request":
        pr = payload.get("pull_request") or {}
        return sha((pr.get("base") or {}).get("sha"), "pull_request.base.sha")
    if name == "merge_group":
        return sha((payload.get("merge_group") or {}).get("base_sha"), "merge_group.base_sha")
    if name == "push":
        return sha(payload.get("before"), "before")
    if name == "workflow_dispatch":
        return "HEAD^"
    raise LaneError(f"event {name!r} has no diff range")


def git(*args):
    proc = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise LaneError(f"git {' '.join(args)}: {proc.stderr.strip()}")
    return proc.stdout.strip()


def _script(name):
    """Import one ``.github/scripts`` module by path."""
    spec = importlib.util.spec_from_file_location(f"hosted_{name}", SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- per-file counts -------------------------------------------------------------


def pytest_executed(output, returncode):
    """Executed cases (passed + failed + errors, as the count line defines)
    from a child pytest's final summary; None when the file failed to
    collect or the output has no summary."""
    if returncode not in (0, 1, 5):
        return None  # interrupted (a collection error), internal or usage error
    found = list(_PYTEST_SUMMARY.finditer(output))
    if not found:
        return 0 if returncode == 5 and _PYTEST_NONE.search(output) else None
    parts = {}
    for n, subtests, word in _PYTEST_PART.findall(found[-1].group("body")):
        if subtests:
            continue
        word = "error" if word.startswith("error") else word
        parts[word] = parts.get(word, 0) + int(n)
    return parts.get("passed", 0) + parts.get("failed", 0) + parts.get("error", 0)


def script_executed(output):
    """Executed cases of a script-mode file from its output, or None when it
    printed no result line: the last result line wins (see _SCRIPT_RESULTS).
    unittest's ``Ran N`` counts skipped cases too, so its ``skipped=`` part is
    taken off; an "X passed, Y failed" line counts both."""
    found = None
    lines = output.splitlines()
    for i, line in enumerate(lines):
        if _PYTEST_SUMMARY.match(line):
            found = pytest_executed(line, 0)
            continue
        m = _UNITTEST_RAN.match(line)
        if m:
            ran, skipped = int(m.group(1)), 0
            for nxt in lines[i + 1:i + 4]:
                end = _UNITTEST_END.match(nxt)
                if end:
                    for part in (end.group("parts") or "").split(","):
                        key, _, n = part.strip().partition("=")
                        if key == "skipped" and n.isdigit():
                            skipped = int(n)
                    break
            found = ran - skipped
            continue
        hits = _SCRIPT_RESULTS.findall(line)
        if hits:
            passed, failed = hits[-1]
            found = int(passed) + int(failed)
            continue
        m = _ALL_PASSED.search(line)
        if m:
            found = int(m.group(1))
    return found


def tmux_sections(output):
    """``{bin/tmux/test-<name>.sh: checks}`` from run-tests-safe.sh output:
    each ``✓``/``✗`` line counts for the ``=== Running <name> test ===``
    header above it (a name with a blank maps to a hyphen; colour codes
    around the mark are ignored). Lines before the
    first header (the isolation checks) belong to no script."""
    counts, current = {}, None
    for line in output.splitlines():
        m = _TMUX_HEADER.match(line)
        if m:
            name = m.group(1)
            if not _TMUX_NAME.fullmatch(name):
                raise LaneError(f"tmux header {name!r} is not a script name")
            current = f"bin/tmux/test-{name.replace(' ', '-')}.sh"
            counts.setdefault(current, 0)
        elif current and _CHECK.match(_SGR.sub("", line)):
            counts[current] += 1
    return counts


def via_args(parser, paths):
    """The argv a *parser* harness gets to run only *paths*: the tmux runner
    takes suite names, so the hosted lane runs the suites its registry group
    lists and no trusted-only suite (run-tests-safe.sh with no name runs all)."""
    if parser != "tmux":
        return []
    names = []
    for p in paths:
        m = _TMUX_SCRIPT.fullmatch(p)
        if not m:
            raise LaneError(f"{p!r} is not a bin/tmux/test-<name>.sh suite")
        names.append(m.group(1))
    return names


def child_run(kind, path, args=(), root=ROOT, timeout=CHILD_TIMEOUT):
    """``(output, returncode)`` of one child: ``pytest`` runs the file with
    ``python -P -m pytest`` from *root*, ``script`` runs it as a script with
    *args*, and ``pyscript`` runs a script-mode test file as the trusted
    lane's shard runner does (``python -u <file>`` from *root* with *root*
    on ``PYTHONPATH``, so the tree's ``test`` package shadows the standard
    library's)."""
    env = None
    if kind == "pytest":
        argv = [sys.executable, "-P", "-m", "pytest", "-q", "-p", "no:cacheprovider", path]
    elif kind == "script":
        argv = [sys.executable, path, *args]
    elif kind == "pyscript":
        argv = [sys.executable, "-u", path]
        env = {**os.environ, "PYTHONPATH": str(root)}
    else:
        raise ValueError(kind)
    try:
        proc = subprocess.run(argv, cwd=root, capture_output=True, text=True, timeout=timeout,
                              check=False, env=env)
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout or ""
        out = out.decode("utf-8", "replace") if isinstance(out, bytes) else out
        return out + f"\ntimed out after {timeout}s\n", 124
    return proc.stdout + proc.stderr, proc.returncode


def runs_as_script(path, root=ROOT):
    """True for a test file the trusted lane runs as a script, not under
    pytest (``tests.exec_proof.uses_pytest_runner`` is false for its source).
    A file that cannot be read is left to pytest."""
    from tests import exec_proof

    try:
        src = (Path(root) / path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return not exec_proof.uses_pytest_runner(src)


def entry_counts(entries, run=child_run, root=ROOT, report=None):
    """``(counts, failures)`` for registry *entries* of the unit-h matrix.

    A script-mode file (``runs_as_script``) runs as a script, as the trusted
    lane runs it, and its count is ``script_executed`` of its output; under
    pytest such a file would count its ``test_*`` functions, not its cases.
    A pytest file runs on its own (its ``via``, when set, names the
    trusted-lane wrapper that collects it; the file's cases are the same).
    Any other file runs through its ``via`` harness, once per harness, given
    the group's files of that harness (``via_args``), and its count is attributed from the harness's output by ``VIA_PARSERS``; a
    harness with no parser gives no count. A file with no count is left out
    of *counts*, which the count gate reads as a loss.

    *report*, when set, is called once per child as it finishes, with
    ``(path, returncode, executed, seconds)``: the file (or, for a via
    harness, the harness), its exit code, its count (None when it has none;
    for a harness the checks it attributed to the group's files, None when
    it printed no section or its output does not parse) and its wall time.
    A harness is reported before a parse error propagates. It changes
    nothing the function returns."""
    counts, failures, via_out = {}, [], {}

    def timed(kind, path, *args):
        t = time.monotonic()
        out, rc = run(kind, path, *args)
        return out, rc, time.monotonic() - t

    for e in entries:
        path = e["path"]
        if path.endswith(".py") and runs_as_script(path, root):
            out, rc, secs = timed("pyscript", path)
            n = script_executed(out)
            if report:
                report(path, rc, n, secs)
            if n is not None:
                counts[path] = n
            if rc != 0:
                failures.append(f"{path}: exit {rc}\n{out[-3000:]}")
            continue
        if path.endswith(".py"):
            out, rc, secs = timed("pytest", path)
            n = pytest_executed(out, rc)
            if report:
                report(path, rc, n, secs)
            if n is not None:
                counts[path] = n
            if rc != 0:
                failures.append(f"{path}: exit {rc}\n{out[-3000:]}")
            continue
        via = e.get("via")
        parser = VIA_PARSERS.get(via)
        if parser is None:
            failures.append(f"{path}: via {via!r} has no per-file attribution on unit-h")
            continue
        if via not in via_out:
            out, rc, secs = timed("script", via, via_args(
                parser, [x["path"] for x in entries if x.get("via") == via
                         and not x["path"].endswith(".py")]))
            try:
                via_out[via] = tmux_sections(out)
            finally:
                # Reported even when the output does not parse (tmux_sections
                # raises), and with no count (None) when the harness printed
                # no section, as a crash before its first suite does.
                if report:
                    sections = via_out.get(via)
                    report(via, rc, sum(sections.values()) if sections else None, secs)
            if rc != 0 or re.search(r"(?m)^\s*(?:SKIP|FAIL):", out):
                failures.append(f"{via}: exit {rc}, SKIP:/FAIL: lines count as a failure\n"
                                f"{out[-3000:]}")
        if path in via_out[via]:
            counts[path] = via_out[via][path]
    return counts, failures


def unit_h_matrix(root=ROOT):
    """The unit-h matrix of the tree at ``root``, generated from its
    ``tests/registry.toml`` alone (``registry_gen.unit_h_matrix``)."""
    from tests import registry_gen, registry_lib

    return registry_gen.unit_h_matrix(
        registry_lib.load(Path(root) / "tests" / "registry.toml", floors=False))


def group_entries(group, matrix):
    """The hosted entries of one unit-h matrix group."""
    if not (isinstance(group, str) and _GROUP.fullmatch(group) and ".." not in group):
        raise LaneError(f"NM_UNIT_H_GROUP {group!r} is not a group name")
    if group not in (matrix.get("matrix") or {}).get("group", []):
        raise LaneError(f"group {group!r} is not in the unit-h matrix of tests/registry.toml")
    return matrix["groups"][group]


# --- install smoke ---------------------------------------------------------------

# Run in a child from a scratch directory, so neither the checkout nor this
# file is on sys.path; prints one JSON line the verdict reads.
SMOKE_SCRIPT = r"""
import asyncio, hashlib, json, os
import neptune_memory
from neptune_memory import server
server._startup_credential_check()
tools = asyncio.run(server.mcp.list_tools())
print(json.dumps({"module": neptune_memory.__file__, "tools": len(tools),
                  "instructions": len(server.mcp.instructions or ""),
                  "instructions_sha256": hashlib.sha256(
                      (server.mcp.instructions or "").encode()).hexdigest(),
                  "graph_id": os.environ.get("NEPTUNE_GRAPH_ID")}))
"""


def smoke_env(home, environ):
    """The child's environment: local graph mode, a scratch HOME, and no AWS
    or Neptune endpoint setting, the way a fresh hosted runner looks."""
    keep = {k: v for k, v in environ.items()
            if not k.startswith(("AWS_", "NEPTUNE_", "NM_")) and k not in ("HOME",)}
    keep.update({"HOME": str(home), "NEPTUNE_GRAPH_ID": "local"})
    return keep


def smoke_problems(report, root):
    """Why the smoke report does not show a working install, or []."""
    problems = []
    module = report.get("module")
    if not isinstance(module, str):
        return ["no module path reported"]
    if Path(module).resolve().is_relative_to(Path(root).resolve()):
        problems.append(f"neptune_memory was imported from the checkout ({module}), "
                        "not from the installed package")
    if not (isinstance(report.get("tools"), int) and report["tools"] > 0):
        problems.append(f"no MCP tools registered ({report.get('tools')!r})")
    # The MCP instructions are package data (neptune_memory/MCP_API_GUIDE.md):
    # an install that drops them serves no guide to its clients.
    if not (isinstance(report.get("instructions"), int) and report["instructions"] > 0):
        problems.append(f"no MCP instructions loaded ({report.get('instructions')!r})")
    # Not just non-empty: the served text must be the guide this checkout
    # packages, so a stale, truncated or substituted copy fails too.
    guide = Path(root) / "neptune_memory" / "MCP_API_GUIDE.md"
    expected = hashlib.sha256(guide.read_text(encoding="utf-8").encode()).hexdigest()
    if report.get("instructions_sha256") != expected:
        problems.append(f"MCP instructions are not {guide.relative_to(root)} "
                        f"(sha256 {report.get('instructions_sha256')!r}, expected {expected})")
    if report.get("graph_id") != "local":
        problems.append(f"NEPTUNE_GRAPH_ID is {report.get('graph_id')!r}, not local")
    return problems


def ruff_runs(ruff):
    """The lint lane's ruff argv lists, run from ROOT with ``ruff`` the binary."""
    return [
        [ruff, "check", "--isolated", *RUFF_SYNTAX,
         "--extend-exclude", "**/fixtures/**", "."],
        [ruff, "check", "--isolated", *RUFF_CI,
         "--extend-exclude", "**/fixtures/**", *RUFF_CI_PATHS],
    ]


# --- the lanes (one per job) -------------------------------------------------------


def test_lint():
    from tests import install_tools, registry_lib

    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "bin"
        assert install_tools.main(["--dest", str(dest), "actionlint", "zizmor", "ruff"]) == 0
        workflows = sorted(str(p.relative_to(ROOT)) for p in WORKFLOWS.iterdir()
                           if p.suffix in (".yml", ".yaml"))
        assert workflows, "no workflow to lint"
        runs = [
            [str(dest / "actionlint"), *ACTIONLINT_FLAGS, *workflows],
            [str(dest / "zizmor"), "--offline", ".github/workflows/"],
            *ruff_runs(str(dest / "ruff")),
        ]
        failed = []
        for argv in runs:
            proc = subprocess.run(argv, cwd=ROOT, capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                failed.append(f"{Path(argv[0]).name} exit {proc.returncode}:\n"
                              f"{proc.stdout[-4000:]}{proc.stderr[-2000:]}")
        assert not failed, "\n".join(failed)
    problems = registry_lib.validate(registry_lib.load())
    assert problems == [], problems
    head = git("rev-parse", "HEAD")
    assert _script("no_gitlinks").main(["--git-dir", git("rev-parse", "--absolute-git-dir"),
                                        "--commit", head]) == 0


def test_gitleaks():
    from tests import install_tools

    # The full history of HEAD, never --all: actions/checkout with
    # fetch-depth 0 also fetches every branch, and a finding on another
    # branch is not this change's. On pull_request HEAD is the merge commit,
    # so the PR's own commits are in it.
    git("rev-parse", "--verify", "HEAD^{commit}")
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "bin"
        assert install_tools.main(["--dest", str(dest), "gitleaks"]) == 0
        argv = [str(dest / "gitleaks"), "git", *GITLEAKS_FLAGS, "."]
        proc = subprocess.run(argv, cwd=ROOT, capture_output=True, text=True,
                              timeout=CHILD_TIMEOUT, check=False)
    print(proc.stdout[-20000:], proc.stderr[-4000:], sep="\n")
    assert proc.returncode == 0, (
        f"gitleaks exit {proc.returncode}: see the redacted findings above. Remove the "
        "value from every commit of the change (a later commit that deletes it is not "
        "enough), or build a test fixture from pieces at run time.")


def test_reserved_paths():
    name, payload = event()
    base = git("rev-parse", "--verify", f"{diff_base(name, payload)}^{{commit}}")
    head = git("rev-parse", "HEAD")
    rc = _script("reserved_paths").main(["--git-dir", git("rev-parse", "--absolute-git-dir"),
                                         "--base", base, "--head", head])
    assert rc == 0, f"reserved-paths exit {rc}"


def test_generated_up_to_date():
    from tests import check_generated

    assert check_generated.main(["--mode", "hosted", "--root", str(ROOT)]) == 0


def log_safe(text):
    """*text* as one log line the Actions runner cannot read as a workflow
    command: CR and LF are shown escaped (``\\r``, ``\\n``), so a value cannot
    start a line of its own, and a ``::`` at the start (after any blanks,
    which the runner trims) gets a backslash in front."""
    text = str(text).replace("\r", "\\r").replace("\n", "\\n")
    return "\\" + text if text.lstrip().startswith("::") else text


def check_entry_paths(entries, schema=None):
    """Raise LaneError unless each unit-h entry's ``path`` (and ``via``, a
    registered file's path) matches the registry schema's path pattern.

    ``unit_h_matrix`` reads tests/registry.toml without the schema (the count
    gate applies it later), and these paths reach the child argv, the job log
    and the step summary, so a path with a line break or a ``::`` stops the
    job before any child runs."""
    from tests import registry_lib

    schema = registry_lib.load_schema() if schema is None else schema
    pattern = re.compile(schema["$defs"]["entry"]["properties"]["path"]["pattern"], re.ASCII)
    for e in entries:
        if not isinstance(e, dict):
            raise LaneError(f"unit-h entry {e!r} is not a table")
        for key in ("path", "via"):
            if key == "via" and key not in e:
                continue
            value = e.get(key)
            if not (isinstance(value, str) and pattern.fullmatch(value)):
                raise LaneError(f"unit-h entry {key} {value!r} does not match the registry "
                                "schema's path pattern")


def child_line(path, rc, n, secs):
    """The log line unit-h prints as each child finishes. Only our own
    fields: no child output is echoed, and the line passes ``log_safe``, so
    neither a child nor a path can emit a workflow command (a ``::`` line)
    through it."""
    return log_safe(
        f"unit-h: {path}: exit {rc}, executed {'no count' if n is None else n}, {secs:.1f}s")


def gate_table(entries, counts, failures, problems, registry):
    """``(path, executed, floor, status)`` per entry of one unit-h group,
    after the count gate: FAIL when the file failed, a non-.py file's via
    harness failed (a .py file runs on its own, never through its via), or
    the gate names it in a problem, else OK. ``executed`` is ``-`` for a
    file with no count; ``floor`` is its hosted floor, ``-`` for an entry
    too incomplete to have one (the gate reports those itself)."""
    from tests import registry_lib

    floors = {e["path"]: registry_lib.hosted_floor(e) for e in registry_lib.entries(registry)
              if isinstance(e, dict) and isinstance(e.get("path"), str)
              and "lane" in e and "min_executed" in e}
    # Failures and gate problems start with "<path>: " (a via failure with
    # the harness's path); a problem with no path prefix names no row.
    named = {line.split(": ", 1)[0] for line in [*failures, *problems]}
    rows = []
    for e in entries:
        path = e["path"]
        bad = path in named or (not path.endswith(".py") and e.get("via") in named)
        n = counts.get(path)
        floor = floors.get(path)
        rows.append((path, "-" if n is None else str(n), "-" if floor is None else str(floor),
                     "FAIL" if bad else "OK"))
    return rows


def table_text(rows):
    """*rows* as a plain-text table for the job log, each cell and line
    through ``log_safe``."""
    head = ("path", "executed", "floor", "status")
    rows = [tuple(log_safe(v) for v in r) for r in [head, *rows]]
    width = max(len(r[0]) for r in rows)
    return "\n".join(log_safe(f"{r[0]:<{width}} | {r[1]:>8} | {r[2]:>5} | {r[3]}") for r in rows)


def table_markdown(group, rows):
    """*rows* as a markdown table for the job's step summary (``|`` and
    backticks in a value are escaped and CR/LF shown as ``\\r``/``\\n``, so a
    value stays one cell)."""
    def cell(v):
        return (v.replace("\\", "\\\\").replace("|", "\\|").replace("`", "\\`")
                .replace("\r", "\\r").replace("\n", "\\n"))

    lines = [f"### unit-h {cell(group)}", "", "| path | executed | floor | status |",
             "|---|---:|---:|---|"]
    lines += [f"| {' | '.join(cell(v) for v in r)} |" for r in rows]
    return "\n".join(lines) + "\n"


def print_child(*args):
    """``entry_counts``'s report callback for the job: one ``child_line``.
    Reporting only, so an error here prints one line and never fails a
    child."""
    try:
        print(child_line(*args), flush=True)
    except Exception as exc:
        print(f"unit-h: cannot print a child line: {type(exc).__name__}", flush=True)


def report_group(group, entries, counts, failures, result, registry):
    """Print the count gate's problems and the floor table, and append the
    table to ``$GITHUB_STEP_SUMMARY`` when set. Reporting only: any error
    here prints one line and returns, so the asserts that follow decide the
    job exactly as they would without it."""
    try:
        # Problems with no path prefix (schema, quarantine caps) mark no row,
        # so they are printed above the table, which could otherwise read OK.
        for p in result.problems:
            print(log_safe(f"count gate problem: {p}"))
        rows = gate_table(entries, counts, failures, result.problems, registry)
        # The blank line after keeps pytest's progress dot (-q -s) out of
        # the table.
        print(f"{table_text(rows)}\n", flush=True)
        summary = os.environ.get("GITHUB_STEP_SUMMARY", "")
        if summary:
            try:
                with open(summary, "a", encoding="utf-8") as fh:
                    fh.write(table_markdown(group, rows))
            except OSError as exc:
                print(log_safe(f"unit-h: cannot write the step summary: {exc}"))
    except Exception as exc:
        print(log_safe(f"unit-h: cannot print the floor table: {type(exc).__name__}: {exc}"),
              flush=True)


def test_unit_h_group():
    from tests import count_gate, registry_lib

    group = os.environ.get("NM_UNIT_H_GROUP", "")
    entries = group_entries(group, unit_h_matrix())
    check_entry_paths(entries)
    # One line per child as it finishes. The job runs pytest with -s, so the
    # lines stream: a hung file is the next entry after the last line printed.
    counts, failures = entry_counts(entries, report=print_child)
    registry = registry_lib.load()
    result = count_gate.gate(registry, counts, files={e["path"] for e in entries},
                             hosted=True)
    for w in result.warnings:
        print(log_safe(f"count gate: {w}"))
    report_group(group, entries, counts, failures, result, registry)
    assert not failures, "\n\n".join(failures)
    assert result.ok, "\n".join(result.problems)


def test_install_smoke():
    with tempfile.TemporaryDirectory() as tmp:
        proc = subprocess.run([sys.executable, "-P", "-c", SMOKE_SCRIPT], cwd=tmp,
                              env=smoke_env(tmp, os.environ), capture_output=True, text=True,
                              timeout=300, check=False)
    assert proc.returncode == 0, proc.stderr[-4000:]
    report = json.loads(proc.stdout.strip().splitlines()[-1])
    assert smoke_problems(report, ROOT) == []


def test_kirocrew_install_path():
    from tests import registry_lib

    floor = next(e["min_executed"] for e in registry_lib.entries(registry_lib.load())
                 if e["path"] == KIROCREW_INSTALL_PATH)
    out, rc = child_run("pytest", KIROCREW_INSTALL_PATH)
    assert rc == 0, out[-4000:]
    executed = pytest_executed(out, rc)
    assert executed is not None and executed >= floor, (executed, floor, out[-2000:])


def test_changelog_field():
    name, _ = event()
    if name != "pull_request":
        raise LaneError(f"the CHANGELOG check reads a pull_request event, not {name!r}")
    rc = _script("changelog_field").main(["--event", os.environ["GITHUB_EVENT_PATH"]])
    assert rc == 0, f"changelog-field exit {rc}"
