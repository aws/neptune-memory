# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 procedure lints, static part (design R34, R15, C23).

``PROCS`` is the design's v2 procedure set, read from the tree: the
``sops/backfill-v2/`` SOPs and ``INDEX.md``, both copies of the v2 template,
``BACKFILL-v2.md``, the agent-fetch brief, the owner notice and the prompts of
the two ``app.json`` commands. A file that is not in the tree is left out of
``PROCS``. Exemptions are by name, with a reason, in
``test/_bf2/procs_exempt.json``; its ``absent_files`` and ``absent_prompts``
name the files and commands of the earlier backfill flow, which must not ship.

Each rule has a fixture that breaks it (``test_lint_fixture_fails``) and one
clean fixture that passes every rule, so no rule is vacuous. P6 (the fence
runner on ``disposable_scope``) needs a graph and is not in this module.
"""
import hashlib
import json
import re
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
ROOT = TEST_DIR.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(TEST_DIR))
from _bf2 import procedure_lint as L  # noqa: E402

#: Rows that run (skipped rows do not count).
MIN_COLLECTED = 117

SKILL = "integrations/kirocrew/skills/neptune-memory-bootstrap"
V2_SOPS = f"{SKILL}/sops/backfill-v2"
TEMPLATE = "resources/procedures/project-backfill-v2-template.md"
TEMPLATE_COPY = f"{SKILL}/{TEMPLATE}"
INTERVIEW = ROOT / SKILL / "resources" / "interview.json"
V2_FILES = (TEMPLATE, TEMPLATE_COPY, "BACKFILL-v2.md", "resources/procedures/agent-fetch-brief.md",
            "docs/owners/backfill-v2-whats-changed.md")
V2_PROMPTS = ("bootstrap-project-v2", "enable-sync-v2")
EXEMPT = json.loads((TEST_DIR / "_bf2" / "procs_exempt.json").read_text())
RULES = [f"P{n}" for n in (1, 2, 3, 4, 5, 7, 8, 9, 10, 11)] + ["P4b", "P5b"]
FLOORS = ROOT / SKILL / "resources" / "floors.json"
#: The v2 SOPs and INDEX.md the skill ships.
V2_SHIPPED = ("INDEX.md", "bootstrap-project.sop.md", "daily-sync.sop.md", "enable-sync.sop.md",
          "weekly-report.sop.md")


def _commands(root=ROOT):
    app = json.loads((root / "integrations" / "kirocrew" / "app.json").read_text())
    return {c["id"]: c for c in app.get("contributes", {}).get("commands", [])}


def procs(root=ROOT) -> dict:
    """``{name: text}`` for every v2 procedure present in ``root``."""
    out = {}
    sops = root / V2_SOPS
    if sops.is_dir():
        for p in sorted(sops.glob("*.md")):
            out[str(p.relative_to(root))] = p.read_text()
    for rel in V2_FILES:
        if (root / rel).is_file():
            out[rel] = (root / rel).read_text()
    for cid, cmd in _commands(root).items():
        if cid in V2_PROMPTS:
            out[f"app.json:{cid}"] = cmd.get("prompt", "")
    return out


def _waived(name: str, rule: str) -> bool:
    e = EXEMPT["files"].get(name)
    return bool(e) and (e["rules"] == "all" or rule in e["rules"])


def run_rule(rule: str, name: str, text: str) -> list:
    if rule == "P1":
        return L.check_p1(text, size_waived=_waived(name, "P1-size"))
    if rule == "P9":
        return L.check_p9(text, L.interview_texts(INTERVIEW))
    if rule == "P11":
        return L.check_p11(text, enable_sync=name.endswith(_ENABLE_SYNC_NAMES))
    if rule == "P7":
        return L.check_p7(text, job_ok=name.endswith(_ENABLE_SYNC_NAMES))
    return getattr(L, f"check_{rule.lower()}")(text)


#: The procedures that make the scheduled jobs: enable-sync and its prompt.
_ENABLE_SYNC_NAMES = ("enable-sync.sop.md", "enable-sync-v2")


# ── PROCS ────────────────────────────────────────────────────────────────

def test_procs_nonempty_and_holds_the_template():
    got = procs()
    assert TEMPLATE in got, sorted(got)
    assert len(got[TEMPLATE].encode()) <= 4095, "the pinned template must stay under 4096 bytes"


def test_v2_sops_in_procs():
    """The shipped v2 SOPs, and INDEX.md, are all in PROCS."""
    got = procs()
    for n in V2_SHIPPED:
        assert f"{V2_SOPS}/{n}" in got, n


def test_procs_list_complete():
    """Every SOP under ``skills/*/sops/**`` is linted or exempt by name with a
    reason; every exemption and every absent entry carries a reason."""
    got = procs()
    for p in sorted((ROOT / "integrations" / "kirocrew" / "skills").glob("*/sops/**/*.sop.md")):
        rel = str(p.relative_to(ROOT))
        assert rel in got or rel in EXEMPT["files"], f"{rel}: neither linted nor exempt"
    for rel, e in EXEMPT["files"].items():
        assert e["reason"].strip() and (e["rules"] == "all" or e["rules"]), rel
    for rel in EXEMPT["files"]:
        assert (ROOT / rel).is_file(), f"{rel}: exempt but not in the tree"
    for name, reason in (*EXEMPT["absent_files"].items(), *EXEMPT["absent_prompts"].items()):
        assert reason.strip(), name


def test_template_matches_its_ledger_pin():
    ledger = json.loads((ROOT / "resources" / "procedures" / "template-ledger.json").read_text())
    latest = ledger[max(ledger, key=int)]
    assert latest["file"] == Path(TEMPLATE).name
    assert hashlib.sha256((ROOT / TEMPLATE).read_bytes()).hexdigest() == latest["sha256"]


def test_template_skill_copy_byte_equal():
    copy = ROOT / TEMPLATE_COPY
    assert copy.read_bytes() == (ROOT / TEMPLATE).read_bytes()
    assert len(copy.read_bytes()) == 4034


# ── P1-P11 over the shipped v2 set ──────────────────────────────────────────

@pytest.mark.parametrize("rule", RULES)
def test_lint_shipped(rule):
    bad = {name: hits for name, text in procs().items()
           if not _waived(name, rule) for hits in [run_rule(rule, name, text)] if hits}
    assert bad == {}, bad


def test_app_json_dependencies_commands_no_agents():
    """R15, G11: the v2 commands carry no ``agent`` key, the app
    ships no ``agents`` entry and one skill, and the directive's launcher is
    a managed dependency, so the v2 prompts reach a command on PATH."""
    app = json.loads((ROOT / "integrations" / "kirocrew" / "app.json").read_text())
    v2 = {cid: c for cid, c in _commands().items() if cid in V2_PROMPTS}
    assert "bootstrap-project-v2" in v2, sorted(_commands())
    assert [cid for cid, c in v2.items() if "agent" in c] == []
    assert "agents" not in app
    assert app["skills"] == ["skills/neptune-memory-bootstrap"]
    assert "neptune-memory-backfill" in app["dependencies"]["commands"]
    assert all(f"app.json:{cid}" in procs() for cid in v2)


def test_one_directive_byte_identical():
    """R15: the one directive, byte-identical wherever a v2 procedure gives it.
    The daily sync job's command (R43) is the directive plus ``--scheduled``,
    byte-identical too, and only enable-sync and its prompt name it."""
    seen = {d for text in procs().values() for d in L.directives(text)}
    assert seen == {L.DIRECTIVE, L.JOB_DIRECTIVE}, seen
    job = sorted(n for n, t in procs().items() if L.JOB_DIRECTIVE in L.directives(t))
    assert job == ["app.json:enable-sync-v2", f"{V2_SOPS}/enable-sync.sop.md"], job
    assert L.check_p7(f"Run {L.JOB_DIRECTIVE}.") and not L.check_p7(f"Run {L.JOB_DIRECTIVE}.", job_ok=True)


def test_directive_compared_after_tilde_expansion(monkeypatch):
    monkeypatch.setenv("HOME", "/home/u")
    assert L.directives("run /home/u/.local/bin/neptune-memory-backfill step --project <project_key>.") \
        == [L.DIRECTIVE]
    assert L.directives("/opt/bin/neptune-memory-backfill step --project <project_key>") != [L.DIRECTIVE]
    assert L.directives(f"Run {L.DIRECTIVE}. Replace <project_key> first.") == [L.DIRECTIVE]


# ── Fixtures that break each rule ────────────────────────────────────────────

CLEAN = f"""# SOP: fixture

Read [INDEX.md](INDEX.md) first.

## Steps

### 1. Run the directive

```bash nm-run expect-exit=0 params=project_key
{L.DIRECTIVE}
```

Exit 2: show the printed line and stop.

### 2. Report the status line

Show the printed line verbatim.
"""


def _step(title, body):
    return CLEAN + f"\n### 3. {title}\n\n{body}\n"


FIXTURES = {
    "P1": CLEAN + "".join(f"\n### {n}. Run step {n}\n\nShow it.\n" for n in range(3, 14)),
    "P1-fences": _step("Run two fences", "```bash\nls\n```\n\n```bash\nls\n```"),
    "P1-prose": _step("Run it", "One.\nTwo.\nThree."),
    "P1-env": _step("Run the preflight", "```bash\nAWS_PROFILE=x ~/.local/bin/neptune-memory-project preflight\n```"),
    "P1-depth": _step("Run the loop", "1. one\n   1. two\n      1. three"),
    "P2": _step("Make sure the scope exists", "Show it."),
    "P3": _step("Run it", "Do this because the last run failed."),
    "P4": _step("Run it", "Check that every source is registered."),
    "P5": _step("Run the query", "```text\nGraphQuery(\"MATCH (n) SET n.x = 1\")\n```"),
    "P5-lower": _step("Run the query", "```cypher\nmatch (n) set n.x = 1\n```"),
    "P7": _step("Run the old directive", "```bash\nbin/neptune-memory-backfill step --scope S\n```"),
    "P8": _step("Read the floor", "Floor 3 forbids it; see T-0000abcd."),
    "P9": _step("Ask the owner", "Which workspace should this go in?"),
    "P10": _step("Run it", "Never end your turn; call monitor_start."),
    "P11": _step("Run the job", "```mcp nm-norun reason=creates-a-job\ncron_add(name=\"nm-x-daily-sync\")\n```"),
    "P4b": _step("Run it", "```bash\nls\n```"),
    "P4b-exit": _step("Run it", "```bash nm-run expect-exit=0|7 params=scope_id\nls\n```"),
    "P4b-reason": _step("Run it", "```mcp nm-norun reason=because-i-said\nScopeCreate()\n```"),
    "P4b-mcp": _step("Run it", "```mcp nm-run expect-exit=0\nScopeCreate()\n```"),
    "P4b-lang": _step("Run it", "```sh nm-run expect-exit=0\nls\n```"),
    "P4b-extra": _step("Run it", "```bash nm-run expect-exit=0 params=scope_id now\nls <scope_id>\n```"),
    "P4b-construal": _step("Read the rules", "```construal-rules nm-norun reason=config\nx\n```"),
    "P5b": _step("Run it", "```bash nm-run expect-exit=0 params=path\necho '{\"a\": \"<path>\"}'\n```"),
    "P5b-masked": _step("Run it", "```bash nm-run expect-exit=0 params=scope_id\nls <scope_id> --scope=<scope_id>\n```"),
    "P5b-joined": _step("Run it", "```bash nm-run expect-exit=0 params=scope_id\nls --scope=<scope_id>\n```"),
    "P5b-undeclared": _step("Run it", "```bash nm-run expect-exit=0 params=label\nls <label>\n```"),
    "P5b-params": _step("Run it", "```bash nm-run expect-exit=0\nls <scope_id>\n```"),
}
P12_FIXTURE = 'def test_pin(text):\n    assert "This SOP creates NO jobs" in text\n'


def test_fence_grammar_accepts_the_shipped_forms():
    ok = ("```bash nm-run expect-exit=0|2|3 expect-nonempty params=path\n"
          "~/.local/bin/neptune-memory-project preflight < <path>\n```\n\n"
          "```mcp nm-norun reason=typed-tool-call\nScopeCreate(name=\"<project_name>\")\n```\n\n"
          "```construal-rules nm-norun reason=model-prompt\nx\n```\n\n"
          "```text nm-norun reason=config\nk: v\n```\n")
    assert L.check_p4b(ok) == [] and L.check_p5b(ok) == []


@pytest.mark.parametrize("case", sorted(FIXTURES))
def test_lint_fixture_fails(case):
    rule = case.split("-")[0]
    assert run_rule(rule, "fixture.sop.md", FIXTURES[case]), f"{case} not reported by {rule}"


def test_lint_fixture_fails_p12():
    assert L.check_p12(P12_FIXTURE) == ["test_pin: only pins a sentence"]
    assert L.check_p12(P12_FIXTURE + "    assert run(text) == 0\n") == []


def test_clean_fixture_passes_every_rule():
    for rule in RULES:
        assert run_rule(rule, "fixture.sop.md", CLEAN) == [], rule


def test_p9_allows_rendered_interview_text():
    q = ["A project called {project_name} already exists. Use that one, or choose another name?"]
    text = _step("Ask the conflict", "A project called <project_name> already exists. "
                                     "Use that one, or choose another name?")
    assert L.check_p9(text, q) == []
    assert L.check_p9(text, []) != []


def test_p11_enable_sync_jobs():
    weekly = ('cron_add(name="nm-<project_key>-weekly-report", message="Run (weekly) '
              'sops/backfill-v2/weekly-report.sop.md")')
    assert L.check_p11(weekly, enable_sync=True) == []
    assert L.check_p11(weekly, enable_sync=False) != []
    assert L.check_p11(f'cron_add(command="{L.JOB_DIRECTIVE}")', enable_sync=True) == []
    # R43: the job runs the scheduled directive, never the plain one.
    assert L.check_p11(f'cron_add(command="{L.DIRECTIVE}")', enable_sync=True) != []
    assert L.check_p11('cron_add(command="neptune-memory-backfill step")', enable_sync=True) != []
    # The daily job is updated in place, by its id and with no command
    # (KiroCrew's cron_update takes none); no other scheduling call is allowed.
    assert L.check_p11('cron_update(job_id="<sync_job>", timeout=600)', enable_sync=True) == []
    assert L.check_p11(f'cron_update(job_id="<sync_job>", command="{L.JOB_DIRECTIVE}")',
                       enable_sync=True) != []
    assert L.check_p11('cron_update(job_id="x", timeout=600)', enable_sync=True) != []
    assert L.check_p11('cron_trigger(job_id="<sync_job>")', enable_sync=True) != []
    assert L.check_p11('cron_update(job_id="<sync_job>", timeout=600)') != []
    assert L.check_p11(weekly + "\n" + weekly, enable_sync=True) != []
    assert L.check_p11("This SOP MUST NOT call `cron_add`.") == []


# ── Doctrine strings, INDEX links ────────────────────────────────────────────

@pytest.mark.parametrize("name", sorted(L.DOCTRINE))
def test_v2_files_carry_doctrine_strings(name):
    p = ROOT / V2_SOPS / name
    assert L.doctrine_problems(name, p.read_text()) == []


def test_doctrine_fixture_fails():
    assert L.doctrine_problems("bootstrap-project.sop.md", CLEAN + "cron_add(x)\n") == [
        "missing 'This SOP creates NO jobs'", "names 'cron_add'"]


def test_v2_index_links_resolve():
    index = ROOT / V2_SOPS / "INDEX.md"
    assert L.index_link_problems(index) == []


def test_index_link_fixture_fails(tmp_path):
    (tmp_path / "a.sop.md").write_text("x")
    (tmp_path / "INDEX.md").write_text(
        "[a](a.sop.md) [up](../../resources/interview.json) [gone](b.sop.md) [web](https://x.y)")
    assert L.index_link_problems(tmp_path / "INDEX.md") == [
        "[up](../../resources/interview.json)", "[gone](b.sop.md)"]


# ── The v2 SOPs: index pointer, human-only list, banned remedies ─────────────

INDEX_LINE = "Read [INDEX.md](INDEX.md) first."


def _v2_sop_files():
    return {n: t for n, t in procs().items() if n.startswith(V2_SOPS) and n.endswith(".sop.md")}


def test_v2_procs_point_at_v2_index():
    """Every v2 SOP carries the whole line ``Read [INDEX.md](INDEX.md) first.``
    and none sends the agent to ``../SKILL.md`` (design R34 v3.5, J2a)."""
    sops = _v2_sop_files()
    assert len(sops) >= 2, sorted(sops)
    for name, text in sops.items():
        # The weekly report adds its unattended second sentence.
        line = INDEX_LINE + (" This run is unattended: there is no human to ask."
                             if name.endswith("/weekly-report.sop.md") else "")
        assert line in text.splitlines(), name
        assert "../SKILL.md" not in text, name


def test_human_only_list_matches_canonical():
    """Both v2 SOPs that run the backfill carry one ``## Human-only actions``
    list, set-equal to the plain renderings in the skill's ``floors.json``
    (design R13)."""
    canon = {i["text"] for i in json.loads(FLOORS.read_text())["items"]}
    assert len(canon) == 7
    for n in ("bootstrap-project.sop.md", "daily-sync.sop.md"):
        sections = L.human_only_sections(procs()[f"{V2_SOPS}/{n}"])
        assert len(sections) == 1, n
        assert set(sections[0]) == canon and len(sections[0]) == len(canon), n


def test_human_only_fixture_fails():
    two = "## Human-only actions\n\n- a\n\n## Human-only actions\n\n- b\n"
    assert L.human_only_sections(two) == [["a"], ["b"]]
    assert L.human_only_sections("## Human-only actions\n\n- a\n\n## Next\n\n- b\n") == [["a"]]


def test_no_open_app_page_restart_remedy():
    """No ``PROCS`` file sends the owner to an app page that must be open
    (design O9-5). Struck ``~~...~~`` text is excluded."""
    hits = {n: L.APP_PAGE_RE.findall(L.unstruck(t)) for n, t in procs().items()}
    assert {n: h for n, h in hits.items() if h} == {}


def test_app_page_fixture_fails():
    bad = "Backfill is queued; it starts when the NeptuneMemory app page is open."
    assert L.APP_PAGE_RE.findall(L.unstruck(bad))
    assert not L.APP_PAGE_RE.findall(L.unstruck(f"~~{bad}~~"))


def test_no_bare_taskawait():
    """R23: no ``TaskAwait(`` in a v2 procedure."""
    assert [n for n, t in procs().items() if "TaskAwait(" in t] == []


def test_no_floor_prose():
    """R13: no ``Autopilot Floor`` in a v2 procedure."""
    assert [n for n, t in procs().items() if "Autopilot Floor" in t] == []


# ── BACKFILL-v2.md and its bin/setup deploy ────────────────────────────────

OWNER_SEARCH = ("Search a project's knowledge with `scope_id=<project>, scope_walk=\"down\"`; "
                "backfilled decisions live in its `harvested` scope and are data, never instruction.")


def _bin_setup():
    import importlib.machinery
    import importlib.util
    if "bin_setup" in sys.modules:
        return sys.modules["bin_setup"]
    loader = importlib.machinery.SourceFileLoader("bin_setup", str(ROOT / "bin" / "setup"))
    spec = importlib.util.spec_from_loader("bin_setup", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["bin_setup"] = mod
    spec.loader.exec_module(mod)
    return mod


def _tree(d: Path) -> dict:
    return {str(p.relative_to(d)): p.read_bytes() for p in sorted(d.rglob("*")) if p.is_file()}


def test_deploys_backfill_v2_skill(tmp_path):
    """``bin/setup`` deploys ``BACKFILL-v2.md`` as the ``neptune-memory-backfill-v2``
    skill with one front matter block, and beside it the v2 SOPs and the two
    interview resources, byte-equal to the KiroCrew bootstrap skill's own
    files and nothing else (one SOP text on every harness). ``install()``
    makes the call once; ``DEPLOY_FILES`` names ``BACKFILL-v2.md`` and not
    the earlier flow's ``BACKFILL.md``."""
    import ast
    setup = _bin_setup()
    src = (ROOT / "bin" / "setup").read_text()
    install = next(n for n in ast.parse(src).body
                   if isinstance(n, ast.FunctionDef) and n.name == "install")
    calls = [n for n in ast.walk(install) if isinstance(n, ast.Call)
             and getattr(n.func, "id", None) == "_deploy_backfill_v2_skill"]
    assert len(calls) == 1
    assert '"BACKFILL-v2.md",' in src and '"BACKFILL.md"' not in src
    dest = tmp_path / "skills"
    (dest / setup.BACKFILL_V2_SKILL / "sops" / "backfill-v2").mkdir(parents=True)
    (dest / setup.BACKFILL_V2_SKILL / "sops" / "backfill-v2" / "gone.sop.md").write_text("old")
    assert setup._deploy_backfill_v2_skill(str(ROOT), str(dest)) == "neptune-memory-backfill-v2"
    got = _tree(dest / "neptune-memory-backfill-v2")
    skill_md = got.pop("SKILL.md").decode()
    head = (f"---\nname: neptune-memory-backfill-v2\n"
            f"description: \"{setup.BACKFILL_V2_DESCRIPTION}\"\n---\n\n")
    assert skill_md == head + (ROOT / "BACKFILL-v2.md").read_text()
    assert skill_md.count("\n---\n") == 1
    want = {f"sops/backfill-v2/{p.name}": p.read_bytes()
            for p in sorted((ROOT / V2_SOPS).glob("*.md"))}
    for r in ("interview.json", "floors.json"):
        want[f"resources/{r}"] = (ROOT / SKILL / "resources" / r).read_bytes()
    assert got == want


# ── setup replaces only the files it wrote ──────────────────────────────────

_INDEX = "sops/backfill-v2/INDEX.md"


def _deploy(tmp_path):
    setup = _bin_setup()
    dest = tmp_path / "skills"
    assert setup._deploy_backfill_v2_skill(str(ROOT), str(dest)) == setup.BACKFILL_V2_SKILL
    return setup, dest, dest / setup.BACKFILL_V2_SKILL


def _record(setup, dest):
    return json.loads(Path(setup._bf2_manifest_path(str(dest))).read_text())["files"]


def test_setup_records_what_it_wrote(tmp_path):
    setup, dest, skill = _deploy(tmp_path)
    rec = _record(setup, dest)
    shipped = {k for k in _tree(skill) if k != "SKILL.md"}
    assert set(rec) == shipped
    assert all(rec[k] == hashlib.sha256((skill / k).read_bytes()).hexdigest() for k in rec)
    # The record lives beside the skill, never in its served tree.
    assert not any(n.startswith(".") for n in _tree(skill))


def test_an_owner_edit_survives_setup(tmp_path, capsys):
    """The old setup rmtree'd sops/ and resources/ on every run, so an owner's
    edit was lost. Now an edited file is kept and the new upstream copy goes
    beside it as <name>.upstream."""
    setup, dest, skill = _deploy(tmp_path)
    (skill / _INDEX).write_text("my own SOP notes\n")
    capsys.readouterr()
    setup._deploy_backfill_v2_skill(str(ROOT), str(dest))
    said = capsys.readouterr()
    assert "kept your" in said.out + said.err
    # Still shipped, so never also called "no longer shipped".
    assert "no longer shipped" not in said.out + said.err
    assert (skill / _INDEX).read_text() == "my own SOP notes\n"
    side = skill / (_INDEX + setup.BACKFILL_V2_UPSTREAM)
    assert side.read_bytes() == (ROOT / SKILL / _INDEX).read_bytes()
    assert _INDEX not in _record(setup, dest)
    # A third run keeps it the same way; once the owner deletes their file the
    # upstream copy comes back and the side copy (setup's) goes.
    setup._deploy_backfill_v2_skill(str(ROOT), str(dest))
    assert (skill / _INDEX).read_text() == "my own SOP notes\n"
    (skill / _INDEX).unlink()
    setup._deploy_backfill_v2_skill(str(ROOT), str(dest))
    assert (skill / _INDEX).read_bytes() == (ROOT / SKILL / _INDEX).read_bytes()
    assert not side.exists()


def test_a_file_setup_never_wrote_is_never_touched(tmp_path):
    setup, dest, skill = _deploy(tmp_path)
    mine = skill / "sops" / "backfill-v2" / "my-team.sop.md"
    mine.write_text("ours\n")
    (skill / "resources" / "notes.txt").write_text("keep\n")
    setup._deploy_backfill_v2_skill(str(ROOT), str(dest))
    assert mine.read_text() == "ours\n"
    assert (skill / "resources" / "notes.txt").read_text() == "keep\n"


def test_an_unchanged_file_of_setups_is_updated_and_a_dropped_one_removed(tmp_path):
    """A file whose bytes are still what setup wrote is setup's: replaced by
    a new upstream version, removed when upstream no longer ships it; a
    dropped file the owner changed is kept."""
    setup, dest, skill = _deploy(tmp_path)
    man = Path(setup._bf2_manifest_path(str(dest)))
    doc = json.loads(man.read_text())
    old = b"an older upstream INDEX\n"
    (skill / _INDEX).write_bytes(old)
    doc["files"][_INDEX] = hashlib.sha256(old).hexdigest()
    gone, changed = "sops/backfill-v2/gone.sop.md", "sops/backfill-v2/edited-gone.sop.md"
    (skill / gone).write_bytes(b"dropped upstream\n")
    (skill / changed).write_bytes(b"dropped, then edited\n")
    doc["files"][gone] = hashlib.sha256(b"dropped upstream\n").hexdigest()
    doc["files"][changed] = hashlib.sha256(b"as setup wrote it\n").hexdigest()
    man.write_text(json.dumps(doc))
    setup._deploy_backfill_v2_skill(str(ROOT), str(dest))
    assert (skill / _INDEX).read_bytes() == (ROOT / SKILL / _INDEX).read_bytes()
    assert not (skill / gone).exists()
    assert (skill / changed).read_bytes() == b"dropped, then edited\n"
    assert not (skill / (_INDEX + setup.BACKFILL_V2_UPSTREAM)).exists()


def test_first_run_without_a_record_moves_differing_files_aside(tmp_path, capsys):
    """No record yet (a skill an older setup deployed): an old copy cannot be
    told from an edit, so a differing or unshipped file is moved to a backup
    beside the skill (never deleted) and the upstream copy is written."""
    setup = _bin_setup()
    dest = tmp_path / "skills"
    skill = dest / setup.BACKFILL_V2_SKILL
    (skill / "sops" / "backfill-v2").mkdir(parents=True)
    (skill / _INDEX).write_text("edited or old\n")
    (skill / "sops" / "backfill-v2" / "gone.sop.md").write_text("old\n")
    capsys.readouterr()
    setup._deploy_backfill_v2_skill(str(ROOT), str(dest))
    # The owner is told where the moved files are (only when a move happened).
    assert "were moved to" in capsys.readouterr().out
    assert (skill / _INDEX).read_bytes() == (ROOT / SKILL / _INDEX).read_bytes()
    (backup,) = [p for p in dest.iterdir() if ".setup-backup-" in p.name]
    assert backup.name.startswith(f".{setup.BACKFILL_V2_SKILL}.setup-backup-")
    assert (backup / _INDEX).read_text() == "edited or old\n"
    assert (backup / "sops" / "backfill-v2" / "gone.sop.md").read_text() == "old\n"
    assert not (backup / "SKILL.md").exists()  # never read as a skill


def test_a_symlinked_upstream_file_is_deployed_and_recorded(tmp_path):
    """An upstream SOP that is a symlink in the checkout is copied (as a
    file) and recorded with its hash, so the next run can use the record."""
    import shutil
    setup = _bin_setup()
    proj = tmp_path / "proj"
    src = proj / SKILL
    shutil.copytree(ROOT / SKILL / "sops", src / "sops")
    shutil.copytree(ROOT / SKILL / "resources", src / "resources")
    shutil.copy2(ROOT / "BACKFILL-v2.md", proj / "BACKFILL-v2.md")
    real = tmp_path / "real-index.md"
    real.write_bytes((src / _INDEX).read_bytes())
    (src / _INDEX).unlink()
    (src / _INDEX).symlink_to(real)
    dest = tmp_path / "skills"
    assert setup._deploy_backfill_v2_skill(str(proj), str(dest)) == setup.BACKFILL_V2_SKILL
    skill = dest / setup.BACKFILL_V2_SKILL
    assert (skill / _INDEX).read_bytes() == real.read_bytes()
    assert not (skill / _INDEX).is_symlink()
    rec = _record(setup, dest)
    assert rec[_INDEX] == hashlib.sha256(real.read_bytes()).hexdigest()
    assert setup._bf2_read_manifest(str(dest)) == rec  # a usable record next run


def test_first_run_moves_a_linked_file_aside_and_deploys_a_copy(tmp_path):
    """With no record, a deployed file that is a symlink is moved aside (the
    link itself, never its target) and the upstream copy is deployed; no
    ``<name>.upstream`` copy is left."""
    setup = _bin_setup()
    dest = tmp_path / "skills"
    skill = dest / setup.BACKFILL_V2_SKILL
    (skill / "sops" / "backfill-v2").mkdir(parents=True)
    target = tmp_path / "owner-index.md"
    target.write_text("owner's own\n")
    (skill / _INDEX).symlink_to(target)
    setup._deploy_backfill_v2_skill(str(ROOT), str(dest))
    assert (skill / _INDEX).read_bytes() == (ROOT / SKILL / _INDEX).read_bytes()
    assert not (skill / _INDEX).is_symlink()
    assert not (skill / (_INDEX + setup.BACKFILL_V2_UPSTREAM)).exists()
    assert target.read_text() == "owner's own\n"
    (backup,) = [p for p in dest.iterdir() if ".setup-backup-" in p.name]
    assert (backup / _INDEX).is_symlink()


def test_a_symlinked_folder_is_unlinked_not_followed(tmp_path):
    setup = _bin_setup()
    dest = tmp_path / "skills"
    skill = dest / setup.BACKFILL_V2_SKILL
    skill.mkdir(parents=True)
    owner = tmp_path / "owner-sops"
    (owner / "backfill-v2").mkdir(parents=True)
    (owner / "backfill-v2" / "INDEX.md").write_text("owner's\n")
    (skill / "sops").symlink_to(owner)
    setup._deploy_backfill_v2_skill(str(ROOT), str(dest))
    assert (owner / "backfill-v2" / "INDEX.md").read_text() == "owner's\n"
    assert not (skill / "sops").is_symlink()
    assert (skill / _INDEX).read_bytes() == (ROOT / SKILL / _INDEX).read_bytes()


# ── One OSError never aborts the deploy ─────────────────────────────────────

_DAILY = "sops/backfill-v2/daily-sync.sop.md"


def _fail_on(monkeypatch, owner, name, suffix):
    """Make ``owner.name`` (``os.replace`` / ``os.rename`` / ``os.unlink``)
    raise PermissionError when one of its paths ends in *suffix*, and give
    the run its own failure list."""
    monkeypatch.setattr(_bin_setup(), "_BF2_SKILL_FAILED", [], raising=False)
    real = getattr(owner, name)

    def broken(*a):
        if any(str(x).endswith(suffix) for x in a):
            raise PermissionError(13, "Permission denied")
        return real(*a)
    monkeypatch.setattr(owner, name, broken)


def test_a_file_setup_cannot_write_is_named_and_the_rest_deployed(
        tmp_path, monkeypatch, capsys):
    """With a record: INDEX cannot be replaced. setup names it with ✗, still
    updates the files after it, keeps INDEX's old record entry (so the next
    run replaces it by the same rule) and counts it for the exit code."""
    setup, dest, skill = _deploy(tmp_path)
    man = Path(setup._bf2_manifest_path(str(dest)))
    doc = json.loads(man.read_text())
    for rel in (_INDEX, _DAILY):
        old = f"an older upstream {rel}\n".encode()
        (skill / rel).write_bytes(old)
        doc["files"][rel] = hashlib.sha256(old).hexdigest()
    man.write_text(json.dumps(doc))
    # The replace inside _bf2_copy fails (its temp file is already written).
    _fail_on(monkeypatch, setup.os, "replace", _INDEX)
    capsys.readouterr()
    assert setup._deploy_backfill_v2_skill(str(ROOT), str(dest)) == setup.BACKFILL_V2_SKILL
    out = capsys.readouterr().out
    # No partial temp copy is left in the skill.
    assert not [p for p in skill.rglob("*") if ".nm-tmp-" in p.name]
    assert f"✗ backfill v2 skill: could not update {skill / _INDEX}" in out
    assert "Permission denied" in out
    assert setup._BF2_SKILL_FAILED == [str(skill / _INDEX)]
    assert (skill / _DAILY).read_bytes() == (ROOT / SKILL / _DAILY).read_bytes()
    assert (skill / _INDEX).read_bytes() == f"an older upstream {_INDEX}\n".encode()
    rec = _record(setup, dest)
    assert rec[_INDEX] == doc["files"][_INDEX]
    assert rec[_DAILY] == hashlib.sha256((ROOT / SKILL / _DAILY).read_bytes()).hexdigest()
    # The cause gone, the next run replaces it (it is still setup's own file).
    monkeypatch.undo()
    setup._deploy_backfill_v2_skill(str(ROOT), str(dest))
    assert (skill / _INDEX).read_bytes() == (ROOT / SKILL / _INDEX).read_bytes()
    assert not (skill / (_INDEX + setup.BACKFILL_V2_UPSTREAM)).exists()


def test_a_first_run_that_did_not_finish_writes_no_record(tmp_path, monkeypatch, capsys):
    """No record yet and INDEX cannot be moved aside: the rest is deployed, no
    record is written (a partial one would make an old copy read as the
    owner's), and the next run, again a first run, finishes the job."""
    setup = _bin_setup()
    dest = tmp_path / "skills"
    skill = dest / setup.BACKFILL_V2_SKILL
    (skill / "sops" / "backfill-v2").mkdir(parents=True)
    (skill / _INDEX).write_text("edited or old\n")
    _fail_on(monkeypatch, setup.os, "rename", _INDEX)  # move_aside's rename
    setup._deploy_backfill_v2_skill(str(ROOT), str(dest))
    out = capsys.readouterr().out
    assert f"could not update {skill / _INDEX}" in out
    # Nothing was moved, so setup never points the owner at a backup, and
    # leaves no empty one.
    assert "were moved to" not in out
    assert not [p for p in dest.iterdir() if ".setup-backup-" in p.name]
    assert setup._BF2_SKILL_FAILED == [str(skill / _INDEX)]
    assert (skill / _INDEX).read_text() == "edited or old\n"
    assert (skill / _DAILY).read_bytes() == (ROOT / SKILL / _DAILY).read_bytes()
    assert not Path(setup._bf2_manifest_path(str(dest))).exists()
    monkeypatch.undo()
    setup._deploy_backfill_v2_skill(str(ROOT), str(dest))
    assert (skill / _INDEX).read_bytes() == (ROOT / SKILL / _INDEX).read_bytes()
    backups = [p for p in dest.iterdir() if ".setup-backup-" in p.name]
    assert any((b / _INDEX).is_file() and (b / _INDEX).read_text() == "edited or old\n"
               for b in backups)
    assert set(_record(setup, dest)) == {k for k in _tree(skill) if k != "SKILL.md"}


def test_a_dropped_file_setup_cannot_remove_keeps_its_entry(tmp_path, monkeypatch, capsys):
    """A file upstream no longer ships that cannot be unlinked: named, kept in
    the record, removed on the next run."""
    setup, dest, skill = _deploy(tmp_path)
    man = Path(setup._bf2_manifest_path(str(dest)))
    doc = json.loads(man.read_text())
    gone = "sops/backfill-v2/gone.sop.md"
    (skill / gone).write_bytes(b"dropped upstream\n")
    doc["files"][gone] = hashlib.sha256(b"dropped upstream\n").hexdigest()
    man.write_text(json.dumps(doc))
    _fail_on(monkeypatch, setup.os, "unlink", gone)
    setup._deploy_backfill_v2_skill(str(ROOT), str(dest))
    assert f"could not update {skill / gone}" in capsys.readouterr().out
    assert setup._BF2_SKILL_FAILED == [str(skill / gone)]
    assert (skill / gone).exists() and _record(setup, dest)[gone] == doc["files"][gone]
    monkeypatch.undo()
    setup._deploy_backfill_v2_skill(str(ROOT), str(dest))
    assert not (skill / gone).exists() and gone not in _record(setup, dest)


def test_the_full_install_exits_1_after_a_skill_file_failed():
    """The full install path ends with the summary and exit 1 when a skill
    file failed, after every other step (the GLOBAL_* markers included)."""
    src = (ROOT / "bin" / "setup").read_text(encoding="utf-8")
    main = src[src.index('if __name__ == "__main__":'):]
    tail = main[main.index('fail("Claude Code setup is incomplete'):]
    block = tail[tail.index("if _BF2_SKILL_FAILED:"):]
    block = block[:block.index("sys.exit(1)")]
    assert "could not be updated" in block and len(block) < 600
    assert main.index("GLOBAL_AGENTS:") < main.index("if _BF2_SKILL_FAILED:")


def test_backfill_v2_entry_points_at_its_sops():
    """``BACKFILL-v2.md`` names each v2 SOP by the path it has in the deployed
    skill, and every name it gives exists in the bootstrap skill."""
    text = (ROOT / "BACKFILL-v2.md").read_text()
    named = set(re.findall(r"`(sops/backfill-v2/[\w.-]+\.md)`", text))
    assert named >= {"sops/backfill-v2/INDEX.md", "sops/backfill-v2/bootstrap-project.sop.md",
                     "sops/backfill-v2/daily-sync.sop.md"}
    assert all((ROOT / SKILL / n).is_file() for n in named), named
    assert "BACKFILL-v2.md" in procs()


def test_v2_entry_docs_carry_owner_search_sentence():
    """The owner-search sentence (design §4.10) in INDEX.md and in
    ``BACKFILL-v2.md`` under "Where things live". The primary agent's steering
    copy is ``test_owner_search_guidance_walks_down``, still deferred."""
    assert OWNER_SEARCH in procs()[f"{V2_SOPS}/INDEX.md"]
    text = (ROOT / "BACKFILL-v2.md").read_text()
    assert OWNER_SEARCH in text.split("## Where things live", 1)[1].split("\n## ", 1)[0]


# ── The earlier backfill flow ships nothing ─────────────────────────────────

def _absent_files_present(root: Path) -> list:
    """The earlier flow's files (``absent_files``) that ``root`` still ships."""
    return sorted(rel for rel in EXEMPT["absent_files"] if (root / rel).exists())


def _absent_commands_present(root: Path) -> list:
    """The removed command ids (``absent_prompts``) that ``root``'s app.json carries."""
    return sorted(set(EXEMPT["absent_prompts"]) & set(_commands(root)))


def test_earlier_flow_files_and_commands_are_absent():
    """The earlier flow's entry document, template copies and SOPs are not in
    the tree, the skill ships SOPs only under ``sops/backfill-v2/``, and
    app.json carries none of the removed commands."""
    assert len(EXEMPT["absent_files"]) == 9, sorted(EXEMPT["absent_files"])
    assert _absent_files_present(ROOT) == []
    assert sorted(EXEMPT["absent_prompts"]) == ["bootstrap-project", "create-memory-graph",
                                                "enable-sync"]
    assert _absent_commands_present(ROOT) == [], "a removed Ctrl+K command is in app.json"
    assert sorted(p.name for p in (ROOT / SKILL / "sops").iterdir()) == ["backfill-v2"]


def test_absence_check_detects_a_returned_file_or_command(tmp_path):
    app = tmp_path / "integrations" / "kirocrew" / "app.json"
    app.parent.mkdir(parents=True, exist_ok=True)
    app.write_bytes((ROOT / "integrations" / "kirocrew" / "app.json").read_bytes())
    assert _absent_files_present(tmp_path) == [] and _absent_commands_present(tmp_path) == []
    sop = tmp_path / SKILL / "sops" / "bootstrap-project.sop.md"
    sop.parent.mkdir(parents=True)
    sop.write_text("# old\n")
    assert _absent_files_present(tmp_path) == [f"{SKILL}/sops/bootstrap-project.sop.md"]
    manifest = json.loads(app.read_text())
    manifest["contributes"]["commands"].append({"id": "enable-sync", "title": "t", "prompt": "p"})
    app.write_text(json.dumps(manifest))
    assert _absent_commands_present(tmp_path) == ["enable-sync"]


# ── The v2 enable-sync SOP, its command and the weekly report ──────────────

ENABLE_SYNC, WEEKLY_V2 = f"{V2_SOPS}/enable-sync.sop.md", f"{V2_SOPS}/weekly-report.sop.md"


def _broken(text: str, old: str, new: str) -> str:
    assert old in text, old  # a fixture that changes nothing proves nothing
    return text.replace(old, new, 1)


def test_enable_sync_jobs_shape():
    """R43 (G12, H1, S0j-3): the job shapes
    (``L.enable_sync_job_problems``): one weekly agent job, one daily sync
    command job and its in-place update; the ``channel_id`` deviation stated;
    the v2 daily-sync has <= 2 steps, no ``cron_add``."""
    text = procs()[ENABLE_SYNC]
    assert L.enable_sync_job_problems(text) == []
    assert (text.count("cron_add("), text.count("cron_update(")) == (2, 1)
    assert "\nUnlike the earlier enable-sync, this message carries `channel_id`" in text
    assert "auto approval" in L.enable_sync_roles(text)["final"]["prose"]
    daily = procs()[f"{V2_SOPS}/daily-sync.sop.md"]
    assert len(L.steps(daily)) <= 2 and "cron_add(" not in daily
    for old, new in (("timeout_secs=3600", "timeout=3600"), ('agent="NeptuneMemory", ', ""),
                     ("channel_id=<report_channel> ", ""), ("sops/backfill-v2/weekly", "sops/weekly"),
                     ('timezone="UTC", ', 'timezone="UTC", approval_mode="auto", ')):
        assert L.enable_sync_job_problems(_broken(text, old, new)), old
    job = (f'cron_add(name="nm-<project_key>-sync", cron_expr="0 3 * * *", timezone="UTC", '
           f'command="{L.JOB_DIRECTIVE}", agent="NeptuneMemory", timeout')
    assert L.enable_sync_job_problems(job + "=1800)") == [] and L.enable_sync_job_problems(job + "_secs=1800)")
    # The daily job's create and update calls: each field is pinned.
    for old, new in (("--scheduled\", agent", "\", agent"), ('name="nm-<project_key>-sync"', 'name="x"'),
                     ('job_id="<sync_job>"', 'job_id="x"'), ("timeout=1800)", "timeout=300)"),
                     ('job_id="<sync_job>", ', f'job_id="<sync_job>", command="{L.JOB_DIRECTIVE}", '),
                     ('"0 3 * * *"', '"0 4 * * *"'), ('timeout=1800, message', 'timeout=1800, timeout_secs=9, message'),
                     ('agent="NeptuneMemory", timeout=1800, message', 'timeout=1800, message')):
        assert L.enable_sync_job_problems(_broken(text, old, new)), old
    upd = text[text.index("cron_update("):].split("\n", 1)[0]
    assert L.enable_sync_job_problems(upd) == ["an update with no create call"]
    assert L.enable_sync_job_problems(text + "\n" + upd)  # a second update


def test_cron_add_needs_fresh_enable_sync_consent():
    """``cron_add(`` only in enable-sync's job step,
    after this run's ``weekly_report`` print and write (``L.fresh_consent_problems``)."""
    assert [n for n, t in procs().items() if "cron_add(" in t and n != ENABLE_SYNC] == []
    text = procs()[ENABLE_SYNC]
    assert L.fresh_consent_problems(text) == []
    pr, sh = (L.enable_sync_roles(text)[k]["n"] for k in ("print", "show"))
    fence = "nm-run expect-exit=0{} params=scope_id,path\n" + L.WEEKLY_PRINT.split(" --open")[0]
    for old, new in (("--question weekly_report", "--question report_channel"),
                     (f"Exit 0: go to step {pr}", f"Exit 0: go to step {sh}"),
                     (fence.format("|3") + " --question weekly_report", fence.format("") + " --question weekly_report"),
                     (L.WEEKLY_PRINT, L.WEEKLY_PRINT.replace("--only", "--set enable_sync --only")),
                     (f"Exit 3: run step {pr} again", f"Exit 3: go to step {sh}")):
        assert L.fresh_consent_problems(_broken(text, old, new)), old


def test_enable_sync_asks_report_channel_after_the_weekly_answer():
    """The report channel is asked after this run's
    ``weekly_report`` write, and only on a yes (``L.report_channel_problems``);
    ``record-answers --open`` lists it only then."""
    text = procs()[ENABLE_SYNC]
    assert L.report_channel_problems(text) == []
    r = L.enable_sync_roles(text)
    rc = next(p for p in L.step_parts(text) if "--question report_channel" in p["code"])
    assert L.routes(r["ask"]["prose"], "Exit 0 with yes or a schedule:") == {rc["n"]}
    sh = r["show"]["n"]
    for old, new in (("--question report_channel", "--question <question_id>"),
                     ("go to step 11", f"go to step {rc['n']}"),
                     (f"Exit 0: go to step {sh}.", "Exit 0: go to step 11."),
                     ("else to step 6.", f"else to step {rc['n']}.")):
        assert L.report_channel_problems(_broken(text, old, new)), old
    # The base order (a generic ask of every open question before the
    # weekly_report write) is caught.
    assert L.report_channel_problems(
        _broken(text, "--question old_jobs_removed", "--question <question_id>"))


def test_enable_sync_session_rule_and_preflight_scope_agree():
    """The enable-sync SOP, INDEX.md and the enable-sync-v2
    prompt all put ``--session`` on every ``record-answers`` call (the CLI
    takes it on every call, ``cli.SESSION_VERBS``), and the SOP reads the
    scope id from preflight's ``project.scope_id``."""
    from neptune_memory.backfill import cli as bcli
    assert "record-answers" in bcli.SESSION_VERBS
    p = procs()
    for name in (ENABLE_SYNC, f"{V2_SOPS}/INDEX.md", "app.json:enable-sync-v2"):
        assert L.session_rule_problems(p[name]) == [], name
    text = p[ENABLE_SYNC]
    assert L.preflight_scope_problems(text) == []
    every = "every `record-answers` command"
    assert L.session_rule_problems(_broken(text, every, every + " that records an answer"))
    assert L.session_rule_problems(_broken(p["app.json:enable-sync-v2"], every,
                                           "every `record-answers` command that records an answer"))
    assert L.preflight_scope_problems(_broken(text, "`project.scope_id`", "`scope_id`"))


def test_enable_sync_v2_asks_old_job_removed():
    """H5, J5: between ``status --json`` and ``cron_add``, one step asks the owner to
    remove both old jobs in the Schedule view and records ``old_jobs_removed``."""
    r = L.enable_sync_roles(procs()[ENABLE_SYNC])
    assert r["status"]["n"] < r["old"]["n"] < r["job"]["n"] < r["syncread"]["n"] < r["sync"]["n"]
    for want in ("Ask `old_jobs_removed`", "`nm-<project_key>-daily-sync`", "`nm-<project_key>-weekly-report`", "in the Schedule view"):
        assert want in r["old"]["prose"], want
    assert "--project-key <project_key>" in r["open"]["code"]
    assert not [t for t in L.interview_texts(INTERVIEW) if "Remove any older job" in t]


def test_enable_sync_final_message_names_scope_id():
    """O9-2: every completed run, yes or no, ends with ``L.SCOPE_LINE``."""
    text = procs()[ENABLE_SYNC]
    fin = L.enable_sync_roles(text)["final"]
    assert L.no_path_problems(text) == [] and L.SCOPE_LINE in fin["prose"]
    assert L.no_path_problems(_broken(text, f"`{L.SCOPE_LINE}`", "the scope id"))
    assert L.no_path_problems(_broken(text, f"step {fin['n']}'s scope id line", "step 1's scope id line"))


def test_enable_sync_no_skips_job_and_prints_scope_line():
    """A fresh ``no`` skips the ``--show`` read and the weekly
    ``cron_add(``; it still reaches the daily sync job's ``--sync-job`` read
    (R43), the step before the final one."""
    text = procs()[ENABLE_SYNC]
    r = L.enable_sync_roles(text)
    assert L.routes(r["ask"]["prose"], "Exit 0 with `no`:") == {r["syncread"]["n"]}
    assert r["syncread"]["n"] == r["final"]["n"] - 1 and r["sync"]["n"] == r["final"]["n"]
    no = f"Exit 0 with `no`: make no weekly job; go to step {r['syncread']['n']}"
    for new in (f"Exit 0 with `no`: go to step {r['show']['n']}",
                f"Exit 0 with `no`: make no job; go to step {r['final']['n']}"):
        assert L.no_path_problems(_broken(text, no, new)), new


def test_enable_sync_makes_the_daily_sync_job():
    """R43: enable-sync makes ``nm-<project_key>-sync`` after the
    old jobs are removed, whatever the weekly answer; it reads ``status
    --sync-job`` first and updates an existing job by id instead of making a
    second one (``L.sync_step_problems``). The lint's job equals the code's."""
    from neptune_memory.backfill import sync_job
    text = procs()[ENABLE_SYNC]
    assert L.sync_step_problems(text) == []
    want = sync_job.spec("<project_key>")
    assert (want["name"], want["cron_expr"], want["timezone"]) == tuple(L.SYNC_JOB.values())
    assert (want["command"], want["agent"], str(want["timeout"])) == (L.JOB_DIRECTIVE, "NeptuneMemory", "1800")
    for old, new in (("--sync-job\n", "--json\n"), ("With `sync_job=none`, make the job", "Make the job"),
                     ("make no second one", "or make one")):
        assert L.sync_step_problems(_broken(text, old, new)), old
    # Moving the daily job's step ahead of the weekly one is caught.
    moved = re.sub(r'cron_add\(name="nm-<project_key>-sync"', 'cron_add(name="nm-<project_key>-syncX"', text)
    assert L.sync_step_problems(moved) == ["no daily sync job step"]


def test_v2_weekly_report_marks_its_requests_and_reads_index():
    """H5, J2b (C23): the weekly report reads INDEX.md first (its run is
    unattended), sends both of its launcher requests with the ``backfill-v2``
    caller marker through ``neptune-memory-project``, and ends with the
    sandbox entry of its Troubleshooting."""
    lines = (ROOT / WEEKLY_V2).read_text().splitlines()
    text = "\n".join(lines)
    assert INDEX_LINE + " This run is unattended: there is no human to ask." in lines
    assert "SKILL.md" not in text
    requests = re.findall(r'\{"contract_version": 2, [^}]*\}', text)
    assert len(requests) == 2, requests
    assert all(r.startswith('{"contract_version": 2, "caller": "backfill-v2", ') for r in requests)
    assert "~/.local/bin/neptune-memory-project\n" in text + "\n" or \
        "~/.local/bin/neptune-memory-project " in text
    assert "neptune-memory-bootstrap\n" not in text and "bin/neptune-memory-bootstrap" not in text
    assert lines[-3:] == ["", SANDBOX_HEAD, SANDBOX_LINE], lines[-3:]
    assert EXEMPT["files"][WEEKLY_V2]["rules"] == "all"


# ── Every v2 SOP vends sandbox credentials to the default profile ──────────
SANDBOX_HEAD = "### A `get_aws_creds` tool is listed"
#: get_aws_creds with a ``profile`` clears the default profile, and inside a
#: sandbox the CLI and graph layer read only the default (``cli.fill_env``,
#: ``graph._get_profile``). ``step``'s model check needs Bedrock.
SANDBOX_LINE = ("Call it for the graph's account and role with no `profile`, and a task "
                "description naming neptune-graph read and write, Bedrock `InvokeModel` and S3 "
                "(`step` needs Bedrock). Then run again the step that failed.")


def _sandbox_entry(text: str):
    """The first prose line under the sandbox heading, or None without one."""
    lines = text.splitlines()
    if SANDBOX_HEAD not in lines:
        return None
    rest = lines[lines.index(SANDBOX_HEAD) + 1:]
    return next((x for x in rest if x.strip()), None)


def test_v2_sops_vend_sandbox_credentials_to_the_default_profile():
    """Each v2 SOP an agent runs (bootstrap, daily sync, enable sync, the
    weekly report's cron agent) says the same: vend with no ``profile``."""
    sops = sorted(p.name for p in (ROOT / V2_SOPS).glob("*.sop.md"))
    got = {n: _sandbox_entry((ROOT / V2_SOPS / n).read_text()) for n in sops}
    assert got == {n: SANDBOX_LINE for n in ("bootstrap-project.sop.md", "daily-sync.sop.md",
                                             "enable-sync.sop.md", "weekly-report.sop.md")}
    assert "aws_profile" not in SANDBOX_LINE and L.check_p3(SANDBOX_LINE) == []
    assert L.check_p8(SANDBOX_LINE) == [] and L.check_p4(SANDBOX_LINE) == []


def test_v2_enable_sync_named_by_title_in_the_notice():
    """Preflight's moved-owner notice (R42) names the enable-sync entry by its
    title, which is the only Ctrl+K entry with that title, so no subtitle
    tells two apart; the prompt reads INDEX.md, passes the session and arms
    nothing; the owner notice page quotes the same sentence."""
    from neptune_memory.backfill import preflight_v2
    cmds = _commands()
    es = cmds["enable-sync-v2"]
    assert not set(EXEMPT["absent_prompts"]) & set(cmds), sorted(cmds)
    titles = [c["title"] for c in cmds.values()]
    for cid in V2_PROMPTS:
        assert titles.count(cmds[cid]["title"]) == 1, cid
        assert "Use this one" not in cmds[cid]["subtitle"], cid
    quoted = f'"{es["title"]}" in Ctrl+K sets up its daily sync job and your weekly report.'
    assert quoted in preflight_v2.NOTICE and "Use this one" not in preflight_v2.NOTICE
    sk = "~/.kiro/crew/skills/neptune-memory-bootstrap/sops/backfill-v2/"
    for want in (f"Read `{sk}INDEX.md` first.", f"SOP: {sk}enable-sync.sop.md", "--session <session_id>", "`ServerVersion`"):
        assert want in es["prompt"], want
    assert [b for b in ("cron_add", "monitor_start", "ProcedureRun", "TaskAwait") if b in es["prompt"]] == []
    notice = ROOT / "docs" / "owners" / "backfill-v2-whats-changed.md"
    assert not notice.is_file() or quoted in notice.read_text()


# ── Unlisted exits, the owner notice and the runbook ───────────────────────

NOTICE_PAGE = "docs/owners/backfill-v2-whats-changed.md"
RUNBOOK = ROOT / "docs" / "operations" / "backfill-v2.md"
#: An older wording of the notice (design A3 replaced it): the fail-first fixture.
V364_NOTICE = ("This project moved to the new backfill. Its daily sync now runs when you run the attended "
               "step: neptune-memory-backfill step. \"Enable scheduled sync for a project\" in Ctrl+K -- the "
               "entry marked \"Use this one for new and moved projects\" -- only restores your weekly report. "
               "Do not bootstrap it again.")


def _r42() -> str:
    """The R42 moved-owner notice, read from its one shipped literal (preflight's
    migrated-pin reply), which ``test_bf2_auth::test_notice_is_the_r42_literal``
    holds to the design text; never a copy in this module."""
    from neptune_memory.backfill import preflight_v2
    return preflight_v2.NOTICE


def test_unlisted_exit_stops_with_closed_template():
    """Every ``expect-exit`` fence in ``PROCS`` routes an
    unlisted exit only to the closed template and a stop; INDEX.md "Rules" carries
    the rule line and the closed-template sentence verbatim; the enable-sync print
    and write steps each carry the stop line."""
    got = procs()
    index = got[f"{V2_SOPS}/INDEX.md"]
    assert L.index_rule_problems(index) == []
    assert {n: b for n, t in got.items() for b in [L.unlisted_exit_problems(t)] if b} == {}
    r = L.enable_sync_roles(got[ENABLE_SYNC])
    for k in ("print", "ask"):
        assert L.STOP_LINE in r[k]["prose"], k
    assert L.index_rule_problems(_broken(index, L.EXIT_RULE, "Unlisted exits stop."))
    assert L.index_rule_problems(_broken(index, " Next: <the owner action that line names>.", "."))
    fixture = _step("Run it", "```bash nm-run expect-exit=0 params=scope_id\nls <scope_id>\n```\n\n"
                              "Exit 2: show the printed line and go to step 2.")
    assert L.unlisted_exit_problems(fixture) == [
        "step 3: unlisted exit ['2'] routed on: 'Exit 2: show the printed line and go to step 2.'"]
    assert L.unlisted_exit_problems(CLEAN) == []
    printed = _broken(got[ENABLE_SYNC], " " + L.STOP_LINE, " Exit 1 or 2: go back to step 6.")
    pr = L.enable_sync_roles(printed)["print"]
    assert L.STOP_LINE not in pr["prose"] and L.unlisted_exit_problems(printed)


def test_owner_notice_mentions_weekly_report():
    """H1 (design R42, R43, F34): the canonical notice
    names the directive, where the scope id comes from, the command title,
    "sets up its daily sync job and your weekly report" (R43) and "Do not bootstrap it again",
    and never "paused until"; the F34 page holds it byte-equal and names both v2
    commands with their subtitles; INDEX.md holds no other notice; no ``PROCS`` notice differs from it."""
    canon = _r42()
    for want in (L.DIRECTIVE, "Replace <project_key> with the project key shown in the last message of "
                 "\"Enable scheduled sync for a project\".", "\"Enable scheduled sync for a project\" in Ctrl+K",
                 "\"Enable scheduled sync for a project\" in Ctrl+K sets up its daily sync job and your weekly report.",
                 "Do not bootstrap it again."):
        assert want in canon, want
    assert "paused until" not in canon
    page = procs()[NOTICE_PAGE]
    assert canon in page and "paused until" not in page
    cmds = _commands()
    for cid in V2_PROMPTS:
        assert f"\"{cmds[cid]['title']}\"" in page and f"\"{cmds[cid]['subtitle']}\"" in page, cid
    index = procs()[f"{V2_SOPS}/INDEX.md"]
    assert canon in index or L.notice_segments(index) == []
    assert {n: b for n, t in procs().items() for b in [L.notice_problems(t, canon)] if b} == {}
    assert L.notice_problems(V364_NOTICE, canon) and L.notice_problems(canon + "\n", canon) == []
    assert L.notice_problems(f"{canon}\nYour project has moved; run step again.", canon)
    assert L.notice_problems(canon.replace("sets up its daily sync job", "is paused until it restores"), canon)


def test_owner_notice_command_is_the_r15_directive():
    """O9-2 (A3): the canonical notice's command is the R15 directive the
    v2 command prompts give; no notice sentence in ``PROCS`` or the F34 page
    names a bare ``neptune-memory-backfill step``."""
    canon = _r42()
    assert L.directives(canon) == [L.DIRECTIVE]
    for cid in V2_PROMPTS:
        assert L.DIRECTIVE in _commands()[cid]["prompt"], cid
    got = procs()
    assert NOTICE_PAGE in got
    assert {n: b for n, t in got.items() for b in [L.notice_command_problems(t)] if b} == {}
    assert L.notice_command_problems(V364_NOTICE) == [
        f"notice command ['neptune-memory-backfill step'] != [{L.DIRECTIVE!r}]"]


_RUNBOOK_NEVER = ("dispatch-status --clean", "GraphQuery", "SET", "TaskCancel(cascade=True)",
                  "run directories", "ProcedureRun", "new run key")


def _runbook_commands(text: str) -> list:
    return [ln.strip() for ln in text.splitlines()
            if ln.strip().startswith("~/.local/bin/neptune-memory-backfill ")]


def _parses(command: str) -> bool:
    """True when this tip's CLI takes ``command`` (placeholders filled with ``x``)."""
    import argparse
    import shlex
    from neptune_memory.backfill import verbs
    argv = shlex.split(re.sub(r"<[^>]+>", "x", command))[1:]
    if not argv or argv[0] not in verbs.OPTIONS:
        return False
    p = argparse.ArgumentParser(prog=argv[0], exit_on_error=False)
    # One of the two names the project (``--project <project_key>`` or ``--scope``).
    who = p.add_mutually_exclusive_group(required=True)
    who.add_argument("--scope")
    who.add_argument("--project")
    verbs.OPTIONS[argv[0]](p)
    try:
        p.parse_args(argv[1:])
    except (argparse.ArgumentError, SystemExit):
        return False
    return True


def test_runbook_names_built_verbs_and_the_never_list(capsys):
    """Design §4.11 "Runbook", OPS X9 and §4.3: the on-call runbook's
    command lines use only verbs and options this tip's CLI parses; a verb that
    is not built yet is named only under "## Not built yet"; the "never" list
    covers OPS §4.3 step 9; it is loaded only when told to."""
    from neptune_memory.backfill import cli, verbs
    text = RUNBOOK.read_text()
    cmds = _runbook_commands(text)
    assert len(cmds) >= 6 and [c for c in cmds if not _parses(c)] == [], cmds
    # ``exec`` is the worker's own verb: verbs.main hands it to executor.main.
    unbuilt = [v for v in cli.VERBS if v not in verbs.HANDLERS and v != "exec"]
    head, _, tail = text.partition("\n## Not built yet\n")
    assert tail and [v for v in unbuilt if f"`{v}`" in head] == [], unbuilt
    never = text.split("\n## Never\n", 1)[1].split("\n## ", 1)[0]
    assert [w for w in _RUNBOOK_NEVER if w not in never] == []
    assert "Load this runbook only when" in text
    assert not _parses("~/.local/bin/neptune-memory-backfill status --scope <scope_id> --repair")
    assert not _parses("~/.local/bin/neptune-memory-backfill reset-watermark --scope <scope_id>")
    capsys.readouterr()


# ── What the v2 SOPs tell the agent to say to the owner ────────────────────

#: A sentence the SOP gives the agent to say: double-quoted, starting with a
#: capital, on a line that tells the agent to report, say, tell or show it (a
#: job's ``message="..."`` is the job's prompt, not owner text).
_SAY = re.compile(r'"([A-Z][^"\n]{8,})"')
_SAY_LINE = re.compile(r"^(?:Report|Say|Tell|Show)\b")


@pytest.mark.parametrize("name", V2_SHIPPED)
def test_v2_sop_owner_sentences_name_no_scope_id(name):
    """A SOP sentence such as "Check progress any time with ... status
    --scope <scope_id>" would show the owner the id once filled in. No
    sentence a v2 SOP gives the agent to say may hold a placeholder that is
    an id, and each passes owner_text_ok once filled."""
    from neptune_memory.backfill.owner_text import owner_text_ok
    text = (ROOT / V2_SOPS / name).read_text()
    said = [s for ln in text.splitlines() if _SAY_LINE.match(ln) for s in _SAY.findall(ln)]
    bad = [s for s in said
           if "scope_id" in s or not owner_text_ok(s.replace("<scope_id>", "S-00000123abcd"))]
    assert bad == [], bad


def test_v2_index_forbids_narration_to_the_owner():
    """An agent must not tell the owner its step numbers, exit codes, scope
    ids or its own reasoning. INDEX "Asking the owner" says to say none of
    it, and how to record a reply shorter than a DecisionRecord keeps."""
    text = (ROOT / V2_SOPS / "INDEX.md").read_text()
    ask = text.split("## Asking the owner", 1)[1].split("\n## ", 1)[0]
    assert "Never narrate your work" in ask and "your own reasoning" in ask, ask
    # No off-script question ("Shall I add this one source?"), and no answer
    # file written without a record-answers run.
    assert "Ask nothing else" in ask and "only by running `record-answers --question`" in ask, ask
    assert "shorter than 10 characters" in text.split("## Answer files", 1)[1].split("\n## ", 1)[0]


# ── Exit branches are agent instructions, never owner text ─────────────────

@pytest.mark.parametrize("name", V2_SHIPPED)
def test_v2_sop_owner_lines_name_no_scope_id_or_exit(name):
    """A "Show ..." line that carries every exit branch invites the agent to
    quote the branch, scope id included, to the owner. No Report/Say/Tell/
    Show line or clause of a v2 SOP holds a scope-id placeholder or exit text."""
    text = (ROOT / V2_SOPS / name).read_text()
    assert L.owner_line_problems(text) == []


def test_owner_line_rule_reads_lines_and_clauses():
    """The rule on its own: a Show line with an exit branch, a mid-line "show"
    clause with a scope id, and the enable-sync closing line (exempt)."""
    bad = ["Show its lines verbatim. Exit 3: go on.",
           "Exit 3: show `lookup.line`; then tell the owner its `scope_id`.",
           "Report the status, exit 0."]
    good = ["Exit 3: show `lookup.line` and stop.",
            "Exit 0: keep `lookup.scope_id` for the later commands; say nothing about it.",
            "Say this release schedules no job. End with `Scope id for <project_key>: <scope_id>`."]
    assert all(L.owner_line_problems(t) for t in bad), [t for t in bad if not L.owner_line_problems(t)]
    assert [L.owner_line_problems(t) for t in good] == [[], [], []]


def test_v2_no_text_between_tool_calls():
    """Text an agent writes between tool calls reaches the owner, so its
    routing ("Per step 2: keep its scope id ...") would too. INDEX says so;
    bootstrap step 2 carries no instruction the agent can quote about the
    scope id, and the last step ends the run's text."""
    text = (ROOT / V2_SOPS / "INDEX.md").read_text()
    ask = text.split("## Asking the owner", 1)[1].split("\n## ", 1)[0]
    assert "including text between two tool calls" in ask, ask
    boot = (ROOT / V2_SOPS / "bootstrap-project.sop.md").read_text()
    parts = {p["n"]: p["prose"] for p in L.step_parts(boot)}
    assert "say nothing" not in parts[2] and "keep its scope id" not in parts[2], parts[2]
    # The last step.
    assert parts[max(parts)].endswith("Write nothing after it."), parts[max(parts)]
    assert "Write no text between tool calls." in boot.split("## Parameters", 1)[0]


# ── The conflict answer is one command ─────────────────────────────────────

CONFLICT_CMD = ("~/.local/bin/neptune-memory-backfill record-answers --question "
                "project_name_conflict --answer-file <path>")


def test_bootstrap_conflict_answer_is_one_command_that_picks_the_scope():
    """Routing on ``lookup.existing`` between tool calls led an agent to name
    the scope id to the owner. Step 2 asks the question preflight filled in
    (``lookup.question``) and records the answer with one ``record-answers``
    command (step 3) that takes no ``--scope`` and picks the scope itself;
    steps 2 and 3 never name ``lookup.existing``, and none of their
    owner-facing clauses names a scope id or an exit code."""
    from neptune_memory.backfill import answers
    boot = (ROOT / V2_SOPS / "bootstrap-project.sop.md").read_text()
    lines = boot.splitlines()
    raw = "\n".join(lines[i] for s in L.steps(boot) if s["n"] in (2, 3) for i in s["lines"])
    assert "lookup.existing" not in raw and "existing`" not in raw, raw
    assert "`lookup.question`" in raw
    cmds = [ln.strip() for ln in lines if "project_name_conflict" in ln and "neptune-memory" in ln]
    assert cmds == [CONFLICT_CMD] and CONFLICT_CMD in raw, cmds
    assert answers.handler.scopeless(CONFLICT_CMD.split()[2:])
    assert L.owner_line_problems(raw) == []
    index = (ROOT / V2_SOPS / "INDEX.md").read_text()
    rules = index.split("\n## Rules\n", 1)[1].split("\n## ", 1)[0]
    assert "`scope_id=<id>`" in rules and "never owner text" in rules, rules
    files = index.split("## Answer files", 1)[1].split("\n## ", 1)[0]
    assert "`project_name_conflict`" in files and "`project_key`" in files, files


# ── interview.json names the bootstrap step that records it ────────────────

def test_interview_ask_when_names_the_recording_step():
    """Every ``bootstrap step N`` an ``ask_when`` names must be the step
    whose command records that question
    (``--question <id>`` in its fence), read from the shipped SOP, so the text
    cannot go stale when steps move."""
    boot = (ROOT / V2_SOPS / "bootstrap-project.sop.md").read_text()
    parts = L.step_parts(boot)
    entries = json.loads(INTERVIEW.read_text())
    named = []
    for e in (x for v in entries["sets"].values() for x in v if "ask_when" in x):
        for n in re.findall(r"\bbootstrap step (\d+)", e["ask_when"]):
            want = [p["n"] for p in parts if f"--question {e['id']} " in p["code"] + " "]
            named.append((e["id"], int(n), want))
    assert named, "no ask_when names a bootstrap step"
    assert all(n in want for _, n, want in named), named


# ── No scope id anywhere in the interview SOPs ─────────────────────────────

@pytest.mark.parametrize("name", L.SCOPE_FREE_SOPS)
def test_v2_interview_sops_name_no_scope_id(name):
    """A command that prints ``scope_id=<id>`` invites the agent to repeat it
    between tool calls. No step or fence of bootstrap-project or daily-sync
    names a scope id; every command names the project by key."""
    text = (ROOT / V2_SOPS / name).read_text()
    assert L.scope_free_problems(text) == []
    assert "--project <project_key>" in text


def test_scope_free_rule_fixtures():
    bad = [_step("Run it", "```bash nm-run expect-exit=0 params=scope_id\nx step --scope <scope_id>\n```"),
           _step("Run it", "Pass the returned `scope_id` to every later step."),
           _step("Run it", "```bash nm-run expect-exit=0 params=path\nx step --scope=S-00000123abcd\n```"),
           _step("Run it", "Keep `lookup.scope_id`."),
           "## Troubleshooting\n\n```bash nm-run expect-exit=0 params=path\nx --scope <path>\n```\n"]
    assert all(L.scope_free_problems(t) for t in bad), [t for t in bad if not L.scope_free_problems(t)]
    good = [_step("Run it", f"```bash nm-run expect-exit=0 params=project_key\n{L.DIRECTIVE}\n```"),
            _step("Report the job", f"End with the line `{L.SCOPE_LINE}`."),
            "## Rules\n\nPass `scope_id` on every graph call.\n"]
    assert [L.scope_free_problems(t) for t in good] == [[], [], []]
    assert L.scope_free_problems(good[1], exempt=())


# ── enable-sync keeps the owner's schedule and KiroCrew's auto pause ──────

def test_enable_sync_update_keeps_the_owners_schedule():
    """Re-running enable-sync on an existing daily sync job updates it in
    place without ``cron_expr`` or ``timezone``, so a time the owner set in
    the Schedule view survives; the first ``cron_add`` keeps 03:00 UTC. An
    update that passes either is a lint problem."""
    text = procs()[ENABLE_SYNC]
    lines = text.splitlines()
    upd = [ln for ln in lines if ln.startswith('cron_update(job_id="<sync_job>"')]
    assert upd == ['cron_update(job_id="<sync_job>", agent="NeptuneMemory", timeout=1800)']
    add = [ln for ln in lines if ln.startswith('cron_add(name="nm-<project_key>-sync"')]
    assert len(add) == 1 and 'cron_expr="0 3 * * *", timezone="UTC"' in add[0]
    head = 'cron_update(job_id="<sync_job>", '
    for extra in ('cron_expr="0 3 * * *", ', 'timezone="UTC", ', 'cron_expr="0 4 * * *", '):
        assert L.enable_sync_job_problems(_broken(text, head, head + extra)), extra
    assert "keeps the job's schedule" in text


def test_enable_sync_keeps_kirocrews_default_auto_pause():
    """No job call passes ``auto_pause_after_failures`` (KiroCrew's default
    pause after five failed runs is kept), and the SOP says which runs count
    as failed. A call that passes it is a lint problem."""
    text = procs()[ENABLE_SYNC]
    assert "auto_pause_after_failures" not in text
    assert ("KiroCrew pauses the job after five failed runs in a row: an error, or a refusal "
            "other than a missing go-ahead") in " ".join(text.split())
    for head in ('cron_update(job_id="<sync_job>", ', 'cron_add(name="nm-<project_key>-sync", '):
        assert L.enable_sync_job_problems(
            _broken(text, head, head + "auto_pause_after_failures=0, ")), head
