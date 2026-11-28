# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""H? promotion tests (R10, R13; design 7.4 "H? promotion", test-plan 5).

An ``H?`` file belongs on the hosted lane, but its Linux hosted simulation
failed for a named environmental reason (test-lane-map.md "H?"). It is a
hypothesis until it runs on ``ubuntu-latest``. Two rules follow:

- Until its promotion test passes, the registry pins the file to a
  trusted-lane shard whose derived role is ``nm-ci-test``, never
  ``nm-ci-kiro`` (``test_kirocrew_suite`` installs KiroCrew HEAD, and the
  key-holding role never gets it), so its cases are never orphaned.
- Each of the 5 H? files has a promotion test: run the file in a child
  process on a host with no AWS environment and no graph, the way a hosted
  runner sees it, and compare the result with its registry entry. The file
  is proven when it exits 0 with no failure, no ``SKIP:`` and at least
  ``min_executed`` cases executed. Only a run on a GitHub-hosted Linux
  runner (``ubuntu-latest``) counts as evidence: there a proven H? file
  fails this test until its entry says ``lane = "H"``, and an ``H`` file
  that is no longer proven fails too. Off the hosted runner the run is
  reported, never used to move a lane.

The test passes when the registry lane agrees with the evidence, so it
never skips and never xfails (both would lower this file's executed count
under the per-file count gate). Off the hosted runner no child runs at all:
the run would be no evidence, and the children cost
up to about 35 minutes of timeouts on a trusted shard, so the test checks
the pin only. ``test_credential_isolation`` is the exception: its case also
checks that the probe environment carries no identity, which holds anywhere.
``NM_H_PROMOTION=1`` forces the children off the runner too, for a local
report.

The children run only with ``NM_H_PROMOTION=1``, even on the hosted
runner: ``test_tmux_shell`` alone runs about 15 minutes (an inner 900 s cap),
and the five caps sum to 3300 s. The opt-in is set by the ``h-promotion``
job of ``test-roots.yml``, which runs this file alone on pull_request, on push
to main and on a schedule, never on merge_group and never as a required
check, with step and job
timeouts above the sum of the caps plus a margin (an
earlier version had put the children in the required ``test-roots`` step, whose 25
minutes covered the heavy cap but not the sum). The required ``test-roots``
job runs ``test/ci`` without the opt-in, so this file checks the pins there
and runs only the ``test_credential_isolation`` case below.

This file itself runs every H? file as a child inside its own shard, so the
pin check covers it too: its trusted shard must derive ``nm-ci-test`` and
carry no shard flag (no key, Claude, KiroCrew or graph), and moving it fails
``test_the_promotion_file_itself_is_pinned_key_free``.
"""
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import registry_gen, registry_lib  # noqa: E402

# The 5 H? files of test-lane-map.md "H?: test/ (5)", each with the hypothesis
# its promotion run settles, how its output counts cases, and its timeout.
# "checks" counts a script's ``✓``/``✗`` lines; "pytest" reads the summary of a
# file that runs pytest (``output_mode`` checks each entry against its file).
PROMOTION = {
    "test/test_credential_isolation.py": {
        "why": "sim exported a dummy AWS_ACCESS_KEY_ID; expected H with no AWS env",
        # A script run goes through pytest.main since T190.
        "output": "pytest", "timeout": 300, "heavy": False,
    },
    # The two suite wrappers are pytest files whose floor counts their own
    # cases (one per wrapped file), so they are run under pytest, as the
    # hosted lane runs them; their script mode counts the wrapped files'
    # cases instead.
    "test/test_kirocrew_suite.py": {
        "why": "needs a public kirodotdev/KiroCrew checkout",
        "output": "pytest", "runner": "pytest", "timeout": 1200, "heavy": False,
    },
    "test/test_placeholder.py": {
        "why": "tmux environment in a slim image",
        "output": "pytest", "timeout": 300, "heavy": False,
    },
    "test/test_process_name.py": {
        "why": "tmux default shell /bin/sh in a slim image",
        "output": "pytest", "timeout": 300, "heavy": False,
    },
    "test/test_tmux_shell.py": {
        "why": "inner 900 s run; agent-iri/agent-scope sections use the graph when present",
        "output": "pytest", "runner": "pytest", "timeout": 1200, "heavy": True,
    },
}

HEAVY_OPT_IN = "NM_H_PROMOTION"
# This file: it runs the H? files as children, so its own shard is pinned too.
SELF = "test/ci/test_h_promotion.py"
# A port nothing listens on: the child sees NEPTUNE_GRAPH_ID=local with no
# graph behind it, as on a hosted runner (no public engine, design 2 "graph").
NO_GRAPH_ENDPOINT = "http://127.0.0.1:9"
# Variables that carry an AWS identity, a graph id or a model key. AWS_ also
# covers the ECS task-role and web-identity variables a Fargate shard has.
SCRUBBED_PREFIXES = registry_lib._SCRUBBED_ENV
# Variables that would point a child tmux at the caller's own server.
TMUX_VARS = ("TMUX", "TMUX_PANE")

_CHECK_PASS = re.compile(r"^\s*✓ ")
_CHECK_FAIL = re.compile(r"^\s*✗ ")
_SKIP_LINE = re.compile(r"^\s*SKIP:", re.M)
_PYTEST_SUMMARY = re.compile(
    r"^=*\s*(?P<body>(?:\d+ (?:passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?)"
    r"(?:, )?)+) in [\d.]+s", re.M)
_PYTEST_PART = re.compile(r"(\d+) (passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?)")


# --- the hosted host -----------------------------------------------------------


def on_hosted_ubuntu(environ=None):
    """True only on a GitHub-hosted Linux runner, the one host whose run is
    promotion evidence (design 7.4: "a promotion test on ubuntu-latest")."""
    env = os.environ if environ is None else environ
    return (env.get("GITHUB_ACTIONS") == "true" and env.get("RUNNER_OS") == "Linux"
            and env.get("RUNNER_ENVIRONMENT") == "github-hosted")


def probe_env(home, tmux_dir, environ=None):
    """The child environment of a promotion run: no AWS identity, no model
    key, no graph, a fresh HOME (no ``~/.aws``) and a private tmux server."""
    env = os.environ if environ is None else environ
    out = {k: v for k, v in env.items()
           if not k.startswith(SCRUBBED_PREFIXES) and k not in TMUX_VARS}
    out.update({
        "HOME": str(home),
        "TMUX_TMPDIR": str(tmux_dir),
        "NEPTUNE_GRAPH_ID": "local",
        "NEPTUNE_ANALYTICS_ENDPOINT_URL": NO_GRAPH_ENDPOINT,
        # No instance-metadata fallback either: the host has no AWS at all.
        "AWS_EC2_METADATA_DISABLED": "true",
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    return out


def env_problems(env):
    """Names of variables in ``env`` that give a child an AWS identity, a
    graph other than the dead local one, a model key, or the caller's tmux."""
    bad = []
    for k, v in env.items():
        if k in TMUX_VARS:
            bad.append(k)
        elif k == "AWS_EC2_METADATA_DISABLED":
            if v != "true":
                bad.append(k)
        elif k == "NEPTUNE_GRAPH_ID":
            if v != "local":
                bad.append(k)
        elif k == "NEPTUNE_ANALYTICS_ENDPOINT_URL":
            if v != NO_GRAPH_ENDPOINT:
                bad.append(k)
        elif k.startswith(SCRUBBED_PREFIXES):
            bad.append(k)
    return sorted(bad)


# --- reading a run -------------------------------------------------------------


def parse_run(output, kind, returncode):
    """``{executed, failed, skip, returncode}`` from a child's output.

    ``checks``: one ``✓`` or ``✗`` line per executed case. ``pytest``: the
    final summary line; executed is passed + failed + errors. ``skip`` is
    True when the file printed a ``SKIP:`` line (a precondition missing).
    ``executed`` is None when the output has no countable result at all.
    """
    if kind == "checks":
        lines = output.splitlines()
        ok = sum(1 for line in lines if _CHECK_PASS.match(line))
        bad = sum(1 for line in lines if _CHECK_FAIL.match(line))
        executed = ok + bad if ok + bad else None
        failed = bad
    elif kind == "pytest":
        found = list(_PYTEST_SUMMARY.finditer(output))
        if not found:
            executed, failed = None, 0
        else:
            parts = {}
            for n, word in _PYTEST_PART.findall(found[-1].group("body")):
                parts[word.rstrip("s") if word.startswith("error") else word] = int(n)
            failed = parts.get("failed", 0) + parts.get("error", 0)
            executed = parts.get("passed", 0) + failed
    else:
        raise ValueError(f"unknown output kind {kind!r}")
    return {"executed": executed, "failed": failed,
            "skip": bool(_SKIP_LINE.search(output)), "returncode": returncode}


def proven(run, floor):
    """Why ``run`` does not prove the file hosted-clean, or "" when it does."""
    if run["returncode"] != 0:
        return f"exit {run['returncode']}"
    if run["skip"]:
        return "printed SKIP: (a precondition is missing)"
    if run["executed"] is None:
        return "no countable result"
    if run["failed"]:
        return f"{run['failed']} case(s) failed"
    if run["executed"] < floor:
        return f"executed {run['executed']} < min_executed {floor}"
    return ""


# A file that runs pytest when executed as a script, in-process or as a child.
_RUNS_PYTEST = re.compile(r"\bpytest\.main\(|[\"']-m[\"']\s*,\s*[\"']pytest[\"']")


def output_mode(source):
    """The ``output`` kind a file's script run prints: "pytest" when it runs
    pytest (``pytest.main`` or ``python -m pytest``), else "checks" (its own
    ``✓``/``✗`` lines). A PROMOTION entry that disagrees reads no countable
    result, which fails the push-to-main ``h-promotion`` job only."""
    return "pytest" if _RUNS_PYTEST.search(source) else "checks"


def lane_problem(lane, why_not, hosted):
    """The disagreement between a registry lane and a promotion run, or "".

    Only a hosted run moves a lane: there a proven ``H?`` file must be
    promoted and an unproven ``H`` file must go back. Elsewhere nothing is
    evidence, so no lane disagrees with it.
    """
    if lane not in ("H", "H?"):
        return f"lane {lane!r}: a promotion file is H? until proven, then H"
    if not hosted:
        return ""
    if lane == "H?" and not why_not:
        return "proven on ubuntu-latest: set lane = \"H\" in tests/registry.toml"
    if lane == "H" and why_not:
        return f"lane H but not proven on ubuntu-latest ({why_not}): set lane = \"H?\""
    return ""


def run_promotion(path, root, tmp, environ=None):
    """Run ``path`` the way the hosted lane would and read the result."""
    spec = PROMOTION[path]
    home, tmux_dir = tmp / "home", tmp / "tmux"
    home.mkdir(parents=True, exist_ok=True)
    tmux_dir.mkdir(parents=True, exist_ok=True)
    try:
        argv = ([sys.executable, "-P", "-m", "pytest", "-q", "-p", "no:cacheprovider", path]
                if spec.get("runner") == "pytest" else [sys.executable, path])
        proc = subprocess.run(
            argv, cwd=root, env=probe_env(home, tmux_dir, environ),
            capture_output=True, text=True, timeout=spec["timeout"],
        )
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or b"")
        out = out.decode("utf-8", "replace") if isinstance(out, bytes) else out
        return {**parse_run(out, spec["output"], -1), "returncode": "timeout"}
    return parse_run(proc.stdout + proc.stderr, spec["output"], proc.returncode)


# --- the pin -------------------------------------------------------------------


def pin_problems(public, committed):
    """Every ``H?`` entry runs on a trusted shard under ``nm-ci-test`` (a
    wrapped file with no shard of its own, through its wrapper's shard) and
    never on the hosted unit-h lane.

    ``committed`` is the generated ``trusted_shards.json``; the role is also
    derived straight from the registry so a stale generated file cannot hide
    a wrong one.
    """
    by_id = {s["id"]: s for s in committed.get("shards", [])}
    hosted = {item["path"] for group in registry_gen.unit_h_matrix(public)["groups"].values()
              for item in group}
    problems = []
    for e in registry_lib.entries(public):
        if e["lane"] != "H?":
            continue
        path, sid = e["path"], e.get("shard")
        wrapper = None
        if not sid and e.get("via"):
            # A wrapped file with no shard of its own runs as a case of its
            # wrapper: the wrapper's shard and role are the ones that count.
            wrapper = next((w for w in registry_lib.entries(public) if w["path"] == e["via"]), None)
            sid = (wrapper or {}).get("shard")
        if not sid:
            problems.append(f"{path}: H? with no trusted shard; its cases would run nowhere")
            continue
        flags_of = wrapper or e
        try:
            role = registry_gen.task_role({f: flags_of[f] for f in registry_gen.SHARD_FLAGS})
        except registry_gen.GeneratorError as exc:
            problems.append(f"{path}: {exc}")
            continue
        if role != registry_gen.ROLE_TEST:
            problems.append(f"{path}: shard {sid} derives {role}, not {registry_gen.ROLE_TEST}")
        shard = by_id.get(sid)
        listed_path = wrapper["path"] if wrapper else path
        listed = shard and listed_path in (shard.get("files", []) + shard.get("wrapped", []))
        if not listed:
            problems.append(f"{path}: not in {registry_gen.TRUSTED_SHARDS} under {sid}")
        elif shard["task_role"] != registry_gen.ROLE_TEST:
            problems.append(f"{path}: {registry_gen.TRUSTED_SHARDS} gives {sid} "
                            f"{shard['task_role']}, not {registry_gen.ROLE_TEST}")
        if path in hosted:
            problems.append(f"{path}: H? is in the hosted unit-h matrix before it is proven")
    if any(e["path"] == SELF for e in registry_lib.entries(public)):
        problems += self_pin_problems(public, committed)
    return problems


def self_pin_problems(public, committed):
    """Why this file's own trusted shard could hand its children a key, or
    [] when it cannot: one registry entry, a shard, no shard flag at all, the
    role ``nm-ci-test`` derived from the entry, and the generated
    ``trusted_shards.json`` listing it under that shard with that role."""
    found = [e for e in registry_lib.entries(public) if e["path"] == SELF]
    if len(found) != 1:
        return [f"{SELF}: {len(found)} registry entries, want exactly one (no registry entry pins it)"
                if not found else f"{SELF}: {len(found)} registry entries"]
    e, problems = found[0], []
    sid = e.get("shard")
    if not sid:
        return [f"{SELF}: no trusted shard; it must run on a key-free nm-ci-test shard"]
    flags = [f for f in registry_gen.SHARD_FLAGS if e.get(f)]
    if flags:
        problems.append(f"{SELF}: shard {sid} sets {', '.join(flags)}; its children "
                        f"must run where no key, Claude, KiroCrew or graph is reachable")
    try:
        role = registry_gen.task_role({f: e.get(f, False) for f in registry_gen.SHARD_FLAGS})
    except registry_gen.GeneratorError as exc:
        role = None
        problems.append(f"{SELF}: {exc}")
    if role is not None and role != registry_gen.ROLE_TEST:
        problems.append(f"{SELF}: shard {sid} derives {role}, not {registry_gen.ROLE_TEST}")
    shard = {s["id"]: s for s in committed.get("shards", [])}.get(sid)
    if not shard or SELF not in shard.get("files", []) + shard.get("wrapped", []):
        problems.append(f"{SELF}: not in {registry_gen.TRUSTED_SHARDS} under {sid}")
    elif shard["task_role"] != registry_gen.ROLE_TEST:
        problems.append(f"{SELF}: {registry_gen.TRUSTED_SHARDS} gives {sid} "
                        f"{shard['task_role']}, not {registry_gen.ROLE_TEST}")
    return problems


def _public():
    return registry_lib.load()


def _committed_shards():
    import json
    return json.loads((ROOT / registry_gen.TRUSTED_SHARDS).read_text("utf-8"))


def _entry_of(public, path):
    found = [e for e in registry_lib.entries(public) if e["path"] == path]
    assert len(found) == 1, f"{path}: {len(found)} registry entries"
    return found[0]


# --- tests: the pin ------------------------------------------------------------


def test_unpromoted_h_question_files_pinned_to_nm_ci_test():
    public = _public()
    assert [e for e in registry_lib.entries(public) if e["lane"] == "H?"], \
        "no H? entries: the pin check would pass vacuously"
    assert pin_problems(public, _committed_shards()) == []


def _h(path, shard="s-1", lane="H?", via=None, **on):
    e = {"path": path, "lane": lane, "shard": shard, "harness": "none",
         "min_executed": 1, "baseline": "new",
         **{f: False for f in registry_gen.SHARD_FLAGS}, **on}
    if via:
        e["via"] = via
    return e


def _doc(*entries):
    return {"roots": {"paths": ["test"]}, "file": list(entries)}


def test_pin_check_passes_a_pinned_file():
    public = _doc(_h("test/test_a.py"))
    assert pin_problems(public, registry_gen.trusted_shards(public)) == []


@pytest.mark.parametrize("flag", ["kiro_auth", "supervisor"])
def test_pin_check_refuses_a_key_holding_shard(flag):
    public = _doc(_h("test/test_a.py", **{flag: True}))
    problems = pin_problems(public, registry_gen.trusted_shards(public))
    assert any("nm-ci-kiro" in p for p in problems), problems


def test_pin_check_refuses_a_kirocrew_file_on_a_key_shard():
    # The real case: test_kirocrew_suite installs KiroCrew HEAD.
    public = _doc(_h("test/test_a.py", needs_kirocrew=True, kiro_auth=True))
    problems = pin_problems(public, {"shards": []})
    assert any("needs_kirocrew" in p for p in problems), problems


def test_pin_check_refuses_a_claude_shard():
    public = _doc(_h("test/test_a.py", needs_claude=True))
    problems = pin_problems(public, registry_gen.trusted_shards(public))
    assert any("nm-ci-claude" in p for p in problems), problems


def test_pin_check_refuses_an_unsharded_file():
    public = _doc(_h("test/test_a.py", shard=None))
    problems = pin_problems(public, {"shards": []})
    assert any("no trusted shard" in p for p in problems), problems


def test_pin_check_refuses_a_stale_generated_file():
    public = _doc(_h("test/test_a.py"))
    assert any("not in" in p for p in pin_problems(public, {"shards": []}))
    stale = registry_gen.trusted_shards(public)
    stale["shards"][0]["task_role"] = "nm-ci-kiro"
    assert any("gives s-1 nm-ci-kiro" in p for p in pin_problems(public, stale))


def test_pin_check_derives_the_role_from_the_registry():
    # A generated file that still says nm-ci-test does not hide a key flag
    # the registry entry now carries.
    public = _doc(_h("test/test_a.py", kiro_auth=True))
    stale = registry_gen.trusted_shards(_doc(_h("test/test_a.py")))
    assert stale["shards"][0]["task_role"] == "nm-ci-test"
    problems = pin_problems(public, stale)
    assert any("derives nm-ci-kiro" in p for p in problems), problems


def test_pin_check_covers_wrapped_files():
    public = _doc(_h("test/test_w.py"), _h("test/test_x.py", via="test/test_w.py"))
    committed = registry_gen.trusted_shards(public)
    assert pin_problems(public, committed) == []
    committed["shards"][0]["wrapped"] = []
    assert any("test/test_x.py" in p for p in pin_problems(public, committed))


def test_h_question_files_never_reach_unit_h():
    # The generator, not only this check, keeps H? off the hosted lane.
    public = _doc(_h("test/test_a.py"), _h("test/test_b.py", lane="H"))
    paths = {i["path"] for g in registry_gen.unit_h_matrix(public)["groups"].values() for i in g}
    assert paths == {"test/test_b.py"}


def test_pin_check_refuses_h_question_on_unit_h(monkeypatch):
    # If the generator ever schedules H? hosted, the pin check says so.
    monkeypatch.setattr(registry_gen, "HOSTED_LANES", registry_gen.HOSTED_LANES + ("H?",))
    public = _doc(_h("test/test_a.py"))
    problems = pin_problems(public, registry_gen.trusted_shards(public))
    assert any("hosted unit-h matrix" in p for p in problems), problems


def _self_entry(shard="s-9", **on):
    return {"path": SELF, "lane": "H", "shard": shard, "harness": "none", "min_executed": 1,
            "baseline": "new", **{f: False for f in registry_gen.SHARD_FLAGS}, **on}


def _sdoc(*entries):
    # test/ci is its own root, as in tests/registry.toml.
    return {"roots": {"paths": ["test", "test/ci"]}, "file": list(entries)}


def test_the_promotion_file_itself_is_pinned_key_free():
    # It runs every H? file as a child inside its own shard, so
    # its shard must be nm-ci-test with no key, Claude, KiroCrew or
    # graph flag: moving it to a key-holding shard must fail here.
    public = _public()
    assert self_pin_problems(public, _committed_shards()) == []


def test_self_pin_passes_a_key_free_shard():
    public = _sdoc(_h("test/test_a.py"), _self_entry())
    assert self_pin_problems(public, registry_gen.trusted_shards(public)) == []
    assert pin_problems(public, registry_gen.trusted_shards(public)) == []


@pytest.mark.parametrize("flag", registry_gen.SHARD_FLAGS)
def test_self_pin_refuses_any_shard_flag(flag):
    public = _sdoc(_h("test/test_a.py"), _self_entry(**{flag: True}))
    try:
        committed = registry_gen.trusted_shards(public)
    except registry_gen.GeneratorError:
        committed = {"shards": []}
    problems = self_pin_problems(public, committed)
    assert any(flag in p for p in problems), problems
    # The general pin check, which the repository test runs, includes it.
    assert any(SELF in p for p in pin_problems(public, committed)), problems


def test_self_pin_refuses_a_key_shard_in_the_generated_file():
    public = _sdoc(_self_entry())
    stale = registry_gen.trusted_shards(public)
    stale["shards"][0]["task_role"] = "nm-ci-kiro"
    assert any("gives s-9 nm-ci-kiro" in p for p in self_pin_problems(public, stale))


def test_self_pin_refuses_a_missing_or_unsharded_entry():
    assert any("no registry entry" in p for p in self_pin_problems(_sdoc(), {"shards": []}))
    public = _sdoc(_self_entry(shard=None))
    assert any("no trusted shard" in p for p in self_pin_problems(public, {"shards": []}))
    public = _sdoc(_self_entry())
    assert any("not in" in p for p in self_pin_problems(public, {"shards": []}))


def test_self_pin_refuses_a_shard_that_omits_it():
    public = _sdoc(_self_entry())
    committed = registry_gen.trusted_shards(public)
    committed["shards"][0]["files"] = ["test/test_other.py"]
    assert any("not in" in p for p in self_pin_problems(public, committed))


def test_self_pin_rederives_the_role(monkeypatch):
    # The role comes from task_role, not only the flags: if the derivation
    # ever gives this shard a key role, the check says so.
    public = _sdoc(_self_entry())
    committed = registry_gen.trusted_shards(public)
    monkeypatch.setattr(registry_gen, "task_role", lambda flags: registry_gen.ROLE_KIRO)
    assert any("derives nm-ci-kiro" in p for p in self_pin_problems(public, committed))


def _test_roots_workflow():
    import yaml
    return yaml.safe_load((ROOT / ".github" / "workflows" / "test-roots.yml").read_text("utf-8"))


def _pytest_steps(job):
    # ``python -P -m pytest`` in the committed workflow; the plain form too.
    return [step for step in job.get("steps", [])
            if re.search(r"\bpython (?:-P )?-m pytest\b", str(step.get("run", "")))]


# The promotion job runs on pull_request, on push to main and on the schedule,
# never on merge_group, and it is not a required check, so its children never
# sit on a required check or the merge queue. It runs
# on pull_request because its passing push runs took 5.4-6.7 minutes, and a PR
# that breaks a promotion run would otherwise only fail after the merge.
PROMOTION_JOB = "h-promotion"
PROMOTION_IF = ("github.event_name == 'pull_request' || github.event_name == 'schedule' || "
                "(github.event_name == 'push' && github.ref == 'refs/heads/main')")
# Seconds the promotion job keeps above the sum of the children's caps, for
# checkout, the install and pytest itself.
PROMOTION_MARGIN = 600


def test_the_promotion_children_run_in_their_own_job():
    # Without the opt-in on a hosted job, test_tmux_shell could never be
    # promoted: ubuntu-latest is the only host whose run is evidence.
    # The children together cap at the SUM of their timeouts, so that job's
    # step and job timeouts are checked against the sum plus a margin.
    doc = _test_roots_workflow()
    job = doc["jobs"][PROMOTION_JOB]
    assert job.get("if") == PROMOTION_IF, job.get("if")
    assert job.get("permissions") == {"contents": "read"}, job.get("permissions")
    assert "secrets" not in str(job), "the promotion job carries no secret"
    (step,) = _pytest_steps(job)
    assert str((step.get("env") or {}).get(HEAVY_OPT_IN)) == "1", step
    assert step["run"].split()[-1] == SELF, step["run"]
    total = sum(spec["timeout"] for spec in PROMOTION.values())
    assert step["timeout-minutes"] * 60 >= total + PROMOTION_MARGIN // 2, (step, total)
    assert job["timeout-minutes"] * 60 >= total + PROMOTION_MARGIN, (job, total)
    assert job["timeout-minutes"] > step["timeout-minutes"], (job, step)
    # Every event the job's if: names reaches the workflow; the merge queue
    # never runs the children.
    on = doc.get("on", doc.get(True))
    assert "schedule" in on and "pull_request" in on and on["push"]["branches"] == ["main"], on
    assert "merge_group" not in job["if"], job["if"]


def test_the_required_test_roots_job_runs_no_promotion_child():
    # test-roots is the required check on pull_request and merge_group: it
    # must not wait on up to 55 minutes of children.
    job = _test_roots_workflow()["jobs"]["test-roots"]
    assert "if" not in job
    (step,) = _pytest_steps(job)
    assert HEAVY_OPT_IN not in (step.get("env") or {}), step
    assert HEAVY_OPT_IN not in str(job.get("env") or {}), job
    # Without the opt-in only test_credential_isolation's probe runs (its own
    # case below, capped at its timeout), well inside the step.
    assert step["timeout-minutes"] * 60 > PROMOTION["test/test_credential_isolation.py"]["timeout"]


def test_the_timeout_sum_check_catches_a_job_below_the_sum():
    total = sum(spec["timeout"] for spec in PROMOTION.values())
    assert total == 3300
    assert not 25 * 60 >= total + PROMOTION_MARGIN  # the old 25-minute step


# --- tests: the promotion runs -------------------------------------------------


def test_every_h_question_file_has_a_promotion_test():
    public = _public()
    direct = {e["path"] for e in registry_lib.entries(public)
              if e["lane"] == "H?" and not e.get("via")}
    # An H? file with no promotion test can never leave H?; a promotion test
    # for a file that is neither H? nor H was promoted wrongly or removed.
    assert direct <= set(PROMOTION), sorted(direct - set(PROMOTION))
    for path in PROMOTION:
        assert _entry_of(public, path)["lane"] in ("H", "H?"), path


@pytest.mark.parametrize("path", sorted(PROMOTION))
def test_promotion_output_kind_matches_the_file(path):
    # The required test-roots job never runs the children, so this static
    # check is what catches a suite converted to pytest (or back) while its
    # PROMOTION entry keeps the old kind (PR 9: test_placeholder and
    # test_process_name moved to pytest.main, still declared "checks").
    if PROMOTION[path].get("runner") == "pytest":
        # Run under pytest (a suite wrapper): its output is pytest's, whatever
        # its script mode prints.
        assert PROMOTION[path]["output"] == "pytest", path
        assert "import pytest" in (ROOT / path).read_text(encoding="utf-8"), path
        return
    source = (ROOT / path).read_text(encoding="utf-8")
    assert PROMOTION[path]["output"] == output_mode(source), path


@pytest.mark.parametrize("source, kind", [
    ('if __name__ == "__main__":\n    sys.exit(pytest.main([__file__, "-v"]))\n', "pytest"),
    ('subprocess.run([sys.executable, "-m", "pytest", "-q", d])\n', "pytest"),
    ('subprocess.run(["bash", harness, *suites])\n', "checks"),
    ('print("  ✓ ok")\n', "checks"),
])
def test_output_mode(source, kind):
    assert output_mode(source) == kind


def test_probe_env_has_no_aws_identity_graph_key_or_tmux():
    planted = {
        "PATH": "/usr/bin", "AWS_ACCESS_KEY_ID": "AKIAEXAMPLE", "AWS_SECRET_ACCESS_KEY": "x",
        "AWS_SESSION_TOKEN": "x", "AWS_PROFILE": "p", "AWS_REGION": "us-east-1",
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/v2/creds", "AWS_WEB_IDENTITY_TOKEN_FILE": "/t",
        "AWS_EC2_METADATA_DISABLED": "false",
        "NEPTUNE_GRAPH_ID": "g-example011", "NEPTUNE_ANALYTICS_ENDPOINT_URL": "https://x",
        "NEPTUNE_MEMORY_AWS_PROFILE": "p", "KIRO_API_KEY": "k", "ANTHROPIC_API_KEY": "k",
        "TMUX": "/tmp/tmux-1/default,1,0", "TMUX_PANE": "%1", "HOME": "/Users/someone",
    }
    env = probe_env("/tmp/h", "/tmp/t", planted)
    assert env_problems(env) == []
    assert env["HOME"] == "/tmp/h" and env["TMUX_TMPDIR"] == "/tmp/t"
    assert env["PATH"] == "/usr/bin"
    # And the check itself sees each planted variable.
    assert set(env_problems(planted)) == set(planted) - {"PATH", "HOME"}


def test_probe_env_reaches_the_child(tmp_path, monkeypatch):
    # What the child actually sees, not what the parent built.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAEXAMPLE")
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-example011")
    monkeypatch.setenv("TMUX", "/tmp/tmux-1/default,1,0")
    out = subprocess.run(
        [sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
        env=probe_env(tmp_path / "h", tmp_path / "t"), capture_output=True, text=True, check=True,
    ).stdout
    import json
    child = json.loads(out)
    assert env_problems(child) == []
    assert "AWS_ACCESS_KEY_ID" not in child and "TMUX" not in child


@pytest.mark.parametrize("environ, hosted", [
    ({"GITHUB_ACTIONS": "true", "RUNNER_OS": "Linux", "RUNNER_ENVIRONMENT": "github-hosted"}, True),
    ({"GITHUB_ACTIONS": "true", "RUNNER_OS": "macOS", "RUNNER_ENVIRONMENT": "github-hosted"}, False),
    ({"GITHUB_ACTIONS": "true", "RUNNER_OS": "Linux", "RUNNER_ENVIRONMENT": "self-hosted"}, False),
    ({"RUNNER_OS": "Linux", "RUNNER_ENVIRONMENT": "github-hosted"}, False),
    ({"NM_SHARD_ID": "nm-shard-14"}, False),
    ({}, False),
])
def test_only_a_github_hosted_linux_run_is_evidence(environ, hosted):
    assert on_hosted_ubuntu(environ) is hosted


@pytest.mark.parametrize("output, kind, rc, want", [
    ("  ✓ a\n  ✓ b\n  ✗ c: boom\n14 passed, 1 failed\n", "checks", 0,
     {"executed": 3, "failed": 1, "skip": False}),
    ("SKIP: tmux not available\n", "checks", 0, {"executed": None, "failed": 0, "skip": True}),
    ("....\n1336 passed, 56 skipped in 57.05s\n", "pytest", 0,
     {"executed": 1336, "failed": 0, "skip": False}),
    ("== 3 failed, 10 passed, 2 errors in 1.0s ==\n", "pytest", 1,
     {"executed": 15, "failed": 5, "skip": False}),
    ("collected 0 items\n", "pytest", 5, {"executed": None, "failed": 0, "skip": False}),
])
def test_parse_run(output, kind, rc, want):
    assert parse_run(output, kind, rc) == {**want, "returncode": rc}


@pytest.mark.parametrize("run, floor, reason", [
    ({"executed": 16, "failed": 0, "skip": False, "returncode": 0}, 16, ""),
    ({"executed": 17, "failed": 0, "skip": False, "returncode": 0}, 16, ""),
    ({"executed": 15, "failed": 0, "skip": False, "returncode": 0}, 16, "executed 15 < min_executed 16"),
    ({"executed": 16, "failed": 2, "skip": False, "returncode": 0}, 16, "2 case(s) failed"),
    ({"executed": 16, "failed": 0, "skip": True, "returncode": 0}, 16, "printed SKIP"),
    ({"executed": None, "failed": 0, "skip": False, "returncode": 0}, 16, "no countable result"),
    ({"executed": 16, "failed": 0, "skip": False, "returncode": 1}, 16, "exit 1"),
    ({"executed": 16, "failed": 0, "skip": False, "returncode": "timeout"}, 16, "exit timeout"),
])
def test_proven(run, floor, reason):
    got = proven(run, floor)
    assert (got == "") if not reason else got.startswith(reason), got


@pytest.mark.parametrize("lane, why_not, hosted, problem", [
    ("H?", "2 case(s) failed", True, ""),
    ("H?", "", True, "set lane = \"H\""),
    ("H", "", True, ""),
    ("H", "exit 1", True, "set lane = \"H?\""),
    ("H?", "", False, ""),
    ("H", "exit 1", False, ""),
    ("T", "", True, "lane 'T'"),
    ("T", "", False, "lane 'T'"),
])
def test_lane_problem(lane, why_not, hosted, problem):
    got = lane_problem(lane, why_not, hosted)
    assert (got == "") if not problem else problem in got, got


def _promotion_case(path, tmp_path, run=None):
    """Run one promotion test: the file under the hosted-like environment,
    compared with its registry entry. ``run`` reuses a run already made."""
    public = _public()
    e = _entry_of(public, path)
    spec = PROMOTION[path]
    hosted = on_hosted_ubuntu()
    opted_in = os.environ.get(HEAVY_OPT_IN) == "1"
    if run is None and not opted_in:
        # No evidence gathered here, so no lane can move: the pin is what
        # keeps an unproven file's cases running. Off ubuntu-latest a child
        # run would only be reported, so it is not made; on it, the
        # children run only in the h-promotion job, which sets the opt-in,
        # never in the required test-roots job.
        print(f"{path}: lane {e['lane']}; no promotion run "
              f"({'set ' + HEAVY_OPT_IN + '=1 (the h-promotion job)' if hosted else 'not ubuntu-latest'}); "
              f"pin checked")
        if e["lane"] == "H?":
            assert [p for p in pin_problems(public, _committed_shards()) if p.startswith(path)] == []
        return
    if run is None:
        run = run_promotion(path, ROOT, tmp_path)
    why_not = proven(run, e["min_executed"])
    print(f"{path}: lane {e['lane']}; run {run}; "
          f"{'proven' if not why_not else 'not proven: ' + why_not}; "
          f"{'hosted evidence' if hosted else 'not ubuntu-latest, reported only'}; "
          f"hypothesis: {spec['why']}")
    assert lane_problem(e["lane"], why_not, hosted) == ""
    if e["lane"] == "H?":
        assert [p for p in pin_problems(public, _committed_shards()) if p.startswith(path)] == []


def test_off_the_hosted_runner_no_child_runs(tmp_path, monkeypatch):
    # Off ubuntu-latest a run is no evidence, so it is not made: only the
    # pin is checked, which is what keeps an unproven file's cases running.
    monkeypatch.delenv(HEAVY_OPT_IN, raising=False)
    monkeypatch.setattr(sys.modules[__name__], "on_hosted_ubuntu", lambda environ=None: False)

    def no_run(*a, **k):
        raise AssertionError("a promotion child ran off the hosted runner")
    monkeypatch.setattr(sys.modules[__name__], "run_promotion", no_run)
    for path in PROMOTION:
        _promotion_case(path, tmp_path)


@pytest.mark.parametrize("hosted, opt_in, heavy_runs, light_runs", [
    (True, "1", True, True), (True, None, False, False),
    (False, "1", True, True), (False, None, False, False),
])
def test_which_promotion_children_run(tmp_path, monkeypatch, hosted, opt_in, heavy_runs, light_runs):
    if opt_in is None:
        monkeypatch.delenv(HEAVY_OPT_IN, raising=False)
    else:
        monkeypatch.setenv(HEAVY_OPT_IN, opt_in)
    monkeypatch.setattr(sys.modules[__name__], "on_hosted_ubuntu", lambda environ=None: hosted)
    ran = []

    def fake_run(path, root, tmp, environ=None):
        ran.append(path)
        return {"executed": None, "failed": 0, "skip": False, "returncode": 1}
    monkeypatch.setattr(sys.modules[__name__], "run_promotion", fake_run)
    public = _public()
    for path in PROMOTION:
        if _entry_of(public, path)["lane"] != "H?":
            continue  # an unproven fake run would rightly fail an H entry
        ran.clear()
        _promotion_case(path, tmp_path)
        want = heavy_runs if PROMOTION[path]["heavy"] else light_runs
        assert bool(ran) is want, (path, ran)


def test_credential_isolation_runs_without_aws_env(tmp_path, monkeypatch):
    # Plant an identity in the parent: the probe must not pass it on, and the
    # file must still run to its summary rather than die on credentials.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "planted")
    path = "test/test_credential_isolation.py"
    run = run_promotion(path, ROOT, tmp_path)
    assert run["returncode"] != "timeout", run
    assert run["executed"] is not None, f"{path} produced no countable result: {run}"
    _promotion_case(path, tmp_path, run)


@pytest.mark.parametrize("path", [p for p in PROMOTION if p != "test/test_credential_isolation.py"])
def test_h_question_file_promotion(path, tmp_path):
    _promotion_case(path, tmp_path)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
