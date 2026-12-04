# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 preflight modes: the need map, the model-access check, the
migrated-pin refusal and the project lookup.

U tier: no graph, no git, no model. ``preflight_v2.Deps`` is replaced by a
fake, and the base preflight's probes are replaced the way
``test_bootstrap_engine`` replaces them. The graph-backed cases are in
``test_bf2_g_preflight``.

The model-access call and its causes are pinned on ``step``'s probe in
``test_bf2_construer_select``, which this module reuses
(``test_preflight_model_check_is_steps_probe``).
"""
import copy
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
ROOT = TEST_DIR.parent
sys.path.insert(0, str(ROOT))

from neptune_memory.backfill import preflight_v2 as PV  # noqa: E402
from neptune_memory.backfill.owner_text import SIGNIN_GIT, owner_text_ok  # noqa: E402
from neptune_memory.bootstrap_engine import InvalidRequest  # noqa: E402
from neptune_memory.bootstrap_engine import preflight as PF  # noqa: E402

# Lower than the tree this was ported from: its cases for corporate sign-in and for source
# families this repository does not ship (Slack, document folders, code reviews) are gone; GitHub
# cases replace some of them.
MIN_COLLECTED = 83

SCOPE = "scope/S-0000abcd"
REPO = "github.com/octo-org/hello-world"
CODE_KEY = f"code:{REPO}"
CMD = f"neptune-memory-fetch code --branch main -- {REPO}"
REMOTE = f"https://{REPO}.git"


def _reply(*, pinned=True, steps=()):
    """A base preflight reply (the shape preflight._run_base returns)."""
    return {
        "ok": True,
        "graph_id": "g-test",
        "checks": [{"name": "aws_profile", "ok": True, "detail": "p"},
                   {"name": "graph", "ok": True, "detail": "g"},
                   {"name": "s3_bucket", "ok": True, "detail": "b"}],
        "human_steps": list(steps),
        "project": ({"scope_id": SCOPE, "scope_present": True, "project_key": "pkg",
                     "procedure_id": "procedure/PR-0000000a",
                     "version_id": "procedure/PR-0000000a/v/1", "procedure_pinned": True,
                     "version_present": True, "drift": False, "bootstrapped": True}
                    if pinned else
                    {"scope_id": SCOPE, "scope_present": True, "procedure_pinned": False,
                     "bootstrapped": False}),
    }


def _src(key=CODE_KEY, adapter="code", cmd=CMD):
    return {"source_key": key, "adapter": adapter, "root_id": key.split(":", 1)[1],
            "enabled": True, "contract": 2, "disabled": "none", "fetch_command": cmd}


class Fake(PV.Deps):
    """Every touch recorded; nothing reaches a graph, git, gh or a model."""

    def __init__(self, *, first=10, tv=12, sources=(), problem=None, git=None, model=None,
                 gh=None, rows=()):
        self.first, self.tv, self._sources, self.problem = first, tv, list(sources), problem
        self.git, self.model, self.gh, self.rows = git, model, gh, list(rows)
        self.calls = []

    def first_v2(self):
        return self.first

    def raw_version(self, vid):
        self.calls.append(("raw", vid))
        if isinstance(self.tv, Exception):
            raise self.tv
        return self.tv

    def sources(self, scope_iri):
        self.calls.append(("sources", scope_iri))
        return list(self._sources), self.problem

    def ls_remote(self, remote, branch, key):
        self.calls.append(("git", remote, branch, key))
        return self.git

    def github_signin(self, key):
        self.calls.append(("gh", key))
        return self.gh

    def model_check(self):
        self.calls.append(("model",))
        return self.model

    def lookup_rows(self, *, project_name, project_key):
        self.calls.append(("lookup", project_name, project_key))
        return list(self.rows)

    nested = None

    def nested_project(self, scope_iri):
        # Hermetic: the other backfill project a test gives.
        self.calls.append(("nested", scope_iri))
        return self.nested


@pytest.fixture(autouse=True)
def _iri(monkeypatch):
    import neptune_memory.bootstrap_engine as BE
    monkeypatch.setattr(BE, "resolve_id", lambda s: f"https://g.example/{s}")


#: What a marked preflight reads from the environment or the app config.
_GRAPH_VARS = ("NEPTUNE_GRAPH_ID", "AWS_REGION", "AWS_PROFILE", "NM_KIROCREW_DATA_DIR")


@pytest.fixture(autouse=True)
def _graph_env(monkeypatch, tmp_path):
    """A marked preflight needs a graph id: every row gets one,
    and no row can read the host's real app config."""
    monkeypatch.setenv("KIROCREW_HOME", str(tmp_path / "kirocrew"))
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-test")


def _unset(monkeypatch, *names):
    """Unset ``names`` so monkeypatch restores them even if the code sets them."""
    for name in names:
        monkeypatch.setenv(name, "x")
        monkeypatch.delenv(name)


def _app_config(tmp_path, **cfg):
    path = tmp_path / "kirocrew" / "apps" / "neptune-memory" / "data" / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg))
    return path


MARK = {"contract_version": 2, "caller": "backfill-v2", "scope_id": SCOPE}
BARE = {"contract_version": 2, "scope_id": SCOPE}


# ── the need map and its checks ────────────────────────────────────────────

def test_github_source_needs_the_gh_signin():
    """A github source (pull requests and issues) needs this computer's gh
    sign-in: a refused one gives ``ok is False`` and the one gh line; a
    signed-in one passes. It needs no git probe."""
    deps = Fake(sources=[_src(f"github:{REPO}", "github", None)], gh=PV.GITHUB_SIGNIN)
    r = PV.apply(MARK, _reply(), deps=deps)
    assert r["ok"] is False and r["reason"] == PV.GITHUB_SIGNIN and owner_text_ok(r["reason"])
    (g,) = [c for c in r["checks"] if c["name"] == f"github:github:{REPO}"]
    assert g["needed"] is True and g["ok"] is False
    assert r["needs"] == {f"github:{REPO}": ["aws", "bedrock", "github"]}
    assert ("gh", f"github:{REPO}") in deps.calls
    assert not [c for c in deps.calls if c[0] == "git"]
    ok = PV.apply(MARK, _reply(), deps=Fake(sources=[_src(f"github:{REPO}", "github", None)]))
    assert ok["ok"] is True and "reason" not in ok


def test_code_source_probes_its_own_remote_and_needs_no_gh_check():
    """A code source on GitHub is probed on its own remote and branch; the gh
    sign-in check is the github family's, not the code family's."""
    deps = Fake(sources=[_src()])
    r = PV.apply(MARK, _reply(), deps=deps)
    assert r["needs"] == {CODE_KEY: ["aws", "bedrock", "git-transport"]}
    assert ("git", REMOTE, "main", CODE_KEY) in deps.calls
    assert not [c for c in deps.calls if c[0] == "gh"]
    assert not [c for c in r["checks"] if c["name"].startswith("github:")]


def test_preflight_probe_uses_the_github_runner(monkeypatch):
    from neptune_memory.backfill.fetchers import code as fc
    seen = []
    monkeypatch.setattr(fc.GitRunner, "call", lambda self, args, timeout=None: seen.append(
        self.github) or subprocess.CompletedProcess(args, 0, "", ""))
    assert PV.Deps().ls_remote(REMOTE, "main", CODE_KEY) is None
    # A hand-built remote on another host gets the plain runner.
    assert PV.Deps().ls_remote("ssh://git.example.com/pkg/pkg", "main", "code:pkg") is None
    assert seen == [True, False]


def test_model_access_is_needed_check():
    """A code project lists ``bedrock_model``; one check per preflight."""
    deps = Fake(sources=[_src()])
    r = PV.apply(MARK, _reply(), deps=deps)
    assert "bedrock_model" in {c["name"] for c in r["checks"]}
    assert deps.calls.count(("model",)) == 1
    assert r["needs"] == {CODE_KEY: ["aws", "bedrock", "git-transport"]}


def test_family_need_map():
    """The full map: only the code and github families are known."""
    assert set(PV.NEED_MAP) == {"code", "github"}
    assert PV.needs("code", reader="ssh") == {"git-transport", "aws", "bedrock"}
    assert PV.needs("code", reader="https") == {"git-transport", "aws", "bedrock"}
    assert PV.needs("github") == {"github", "aws", "bedrock"}
    for family in ("slack", "jira"):
        assert PV.needs(family) is None, family


def test_code_probe_is_ls_remote(monkeypatch):
    """The code probe is ``git ls-remote --heads -- <remote> <branch>`` with the
    hardened env and a 20 s cap; an ssh publickey refusal is the git sign-in line."""
    seen = {}

    def fake_run(argv, env=None, timeout=None, **kw):
        seen.update(argv=argv, env=env, timeout=timeout)
        return subprocess.CompletedProcess(argv, 128, "", "Permission denied (publickey).\n")
    monkeypatch.setattr("neptune_memory.backfill.fetchers.code.subprocess.run", fake_run)
    ssh = f"ssh://git@{REPO}.git"
    line = PV.Deps().ls_remote(ssh, "main", CODE_KEY)
    # The GitHub runner puts its credential-helper ``-c`` pairs before the verb.
    assert seen["argv"][0] == "git"
    assert seen["argv"][-5:] == ["ls-remote", "--heads", "--", ssh, "main"]
    assert seen["timeout"] == 20.0
    env = seen["env"]
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert "BatchMode=yes" in env["GIT_SSH_COMMAND"] and env["GIT_ALLOW_PROTOCOL"] == "https:ssh"
    assert line == SIGNIN_GIT


def test_code_probe_failure_fails_preflight_with_one_line():
    r = PV.apply(MARK, _reply(), deps=Fake(sources=[_src()], git=SIGNIN_GIT))
    assert r["ok"] is False and r["reason"] == SIGNIN_GIT
    (g,) = [c for c in r["checks"] if c["name"] == f"git_transport:{CODE_KEY}"]
    assert g == {"name": f"git_transport:{CODE_KEY}", "ok": False, "detail": SIGNIN_GIT,
                 "needed": True}


def test_code_probe_unreachable_and_no_git(monkeypatch):
    def boom(argv, **kw):
        raise FileNotFoundError("git")
    monkeypatch.setattr("neptune_memory.backfill.fetchers.code.subprocess.run", boom)
    # No git is not the network: the line names git and what to install.
    from neptune_memory.backfill.fetchers import code as fc
    assert PV.Deps().ls_remote(REMOTE, "main", CODE_KEY) == fc.GIT_MISSING

    def other(argv, **kw):
        return subprocess.CompletedProcess(argv, 128, "", "fatal: unable to access\n")
    monkeypatch.setattr("neptune_memory.backfill.fetchers.code.subprocess.run", other)
    assert PV.Deps().ls_remote(REMOTE, "main", CODE_KEY) == PV.GIT_UNREACHABLE


def test_code_probe_https_auth_is_signin(monkeypatch):
    def deny(argv, **kw):
        return subprocess.CompletedProcess(argv, 128, "", "fatal: could not read Username\n")
    monkeypatch.setattr("neptune_memory.backfill.fetchers.code.subprocess.run", deny)
    assert PV.Deps().ls_remote(REMOTE, "main", CODE_KEY) == SIGNIN_GIT


def test_model_failure_fails_preflight():
    line = "This computer's account is not allowed to use the language model."
    r = PV.apply(MARK, _reply(), deps=Fake(sources=[_src()], model=line))
    assert r["ok"] is False and r["reason"] == line
    (m,) = [c for c in r["checks"] if c["name"] == "bedrock_model"]
    assert m["ok"] is False and m["needed"] is True


def test_preflight_model_check_is_steps_probe(monkeypatch):
    """preflight's model check is ``step``'s (one InvokeModel through the
    construer selection; the call and its causes are pinned in
    test_bf2_construer_select): a CheckFailed's own line becomes the reply's reason."""
    import neptune_memory.backfill.model_check as MC
    import neptune_memory.backfill.step as SP
    calls = []

    def failing(self, scope_iri):
        calls.append(scope_iri)
        raise MC.CheckFailed("model-not-found")
    monkeypatch.setattr(SP.Deps, "model_check", failing)
    assert PV.Deps().model_check() == MC.LINES["model-not-found"] and calls == [None]
    monkeypatch.setattr(SP.Deps, "model_check", lambda self, s: None)
    assert PV.Deps().model_check() is None


def test_no_sources_needs_no_model_or_probe():
    deps = Fake(sources=[])
    r = PV.apply(MARK, _reply(), deps=deps)
    assert r["ok"] is True and r["needs"] == {}
    assert ("model",) not in deps.calls and not [c for c in deps.calls if c[0] == "git"]


def test_slack_source_is_an_unknown_family():
    """No Slack source family exists: an enabled Slack registration fails closed."""
    r = PV.apply(MARK, _reply(), deps=Fake(sources=[_src("slack:C0123456", "slack", None)]))
    assert r["ok"] is False and r["reason"] == PV.UNKNOWN_FAMILY


def test_unknown_family_fails_closed():
    r = PV.apply(MARK, _reply(), deps=Fake(sources=[_src("jira:P1", "jira", None)]))
    assert r["ok"] is False and r["reason"] == PV.UNKNOWN_FAMILY


def test_broken_sources_fail_closed():
    r = PV.apply(MARK, _reply(), deps=Fake(problem=PV.SOURCES_BROKEN))
    assert r["ok"] is False and r["reason"] == PV.SOURCES_BROKEN


def test_unparseable_code_command_fails_closed():
    r = PV.apply(MARK, _reply(), deps=Fake(sources=[_src(cmd="rm -rf /")]))
    # The broken source is named.
    assert r["ok"] is False and r["reason"] == PV.broken_line([(CODE_KEY, PV.UNREADABLE_COMMAND)])
    assert f"{CODE_KEY} (its read command could not be read)" in r["reason"]
    assert owner_text_ok(r["reason"])


# ── broken sources by name ─────────────────────────────────────────────────

def _reg_rows():
    line = "nm-reg v2 | contract=2 | disabled=none"
    cmd = f"neptune-memory-fetch code --branch main -- {REPO}"
    return [
        {"id": "https://g.example/entity/X-0000000a", "source_key": CODE_KEY, "adapter": "code",
         "root_id": REPO, "enabled": True, "watermark_kind": "git-sha", "fetch": "builtin",
         "fetch_command": cmd, "fetch_command_sha256": "0" * 64,
         "description": f"Code.\n{line}"},
        {"id": "https://g.example/entity/X-0000000b", "source_key": "slack:C0PRIV0001",
         "adapter": "slack", "root_id": "C0PRIV0001", "enabled": "yes",
         "watermark_kind": "slack_last_delta_ts", "description": "Slack."},
    ]


def test_preflight_names_broken_sources(monkeypatch):
    """preflight's line names each broken source with a plain reason; a
    Slack channel whose privacy is not recorded is the neutral label; no node
    id, channel id or problem code."""
    from neptune_memory.backfill import registry as R
    from neptune_memory.backfill.owner_text import PRIVATE_SLACK
    monkeypatch.setattr(R, "read", lambda iri, **k: R.classify(_reg_rows()))
    srcs, line = PV.Deps().sources("https://g.example/scope/S-0000000a")
    assert srcs == [] and line.startswith("These sources of this project need to be set up again")
    assert f"{CODE_KEY} (its read command changed since it was approved)" in line
    assert f"{PRIVATE_SLACK} (it is switched on or off with a value that is not a yes/no)" in line
    for leak in ("X-0000000a", "X-0000000b", "C0PRIV0001", "enabled(", "fetch_command"):
        assert leak not in line, leak
    assert owner_text_ok(line)
    r = PV.apply(MARK, _reply(), deps=Fake(problem=line))
    assert r["ok"] is False and r["reason"] == line
    assert [c["detail"] for c in r["checks"] if c["name"] == "sources"] == [line]


def test_preflight_broken_line_caps_and_never_echoes_a_raw_reason():
    named = [(f"code:p{i}", "its source family name is not valid") for i in range(12)]
    line = PV.broken_line(named)
    assert "code:p9 (" in line and "code:p10" not in line and line.endswith("; and 2 more.")
    raw = PV.broken_line([("code:pkg", "fetch_command(missing)")])
    assert raw == PV.SOURCES_BROKEN_NAMED.format(names="code:pkg (it could not be read)")
    assert PV.broken_line([]) == PV.SOURCES_BROKEN
    from neptune_memory.backfill.owner_text import UNNAMED
    assert PV.broken_line([("slack:R-0000abcd", "its source family name is not valid")]) == \
        PV.SOURCES_BROKEN_NAMED.format(names=f"{UNNAMED} (its source family name is not valid)")
    from neptune_memory.backfill.owner_text import PRIVATE_SLACK
    assert PV.broken_line([("slack:C0PRIV0001", "its source family name is not valid")]) == \
        PV.SOURCES_BROKEN_NAMED.format(names=f"{PRIVATE_SLACK} (its source family name is not valid)")
    assert owner_text_ok(line) and owner_text_ok(raw)


def test_base_failure_reason_first():
    rep = _reply()
    rep["checks"][1].update(ok=False, detail="g-test unreachable")
    r = PV.apply(MARK, rep, deps=Fake(sources=[_src()], git=SIGNIN_GIT))
    assert r["ok"] is False
    assert r["reason"] == "This computer's sign-in for the memory service has expired. " \
                          "Sign in again, then retry."


def test_tv8_pin_reply_is_the_base_reply():
    """A tv8 pin's reply is the base preflight's, unchanged and unread past
    the pin."""
    for tv in ("8", 8, True, None, 9):
        for payload in (BARE, MARK):
            base = _reply()
            deps = Fake(tv=tv)
            out = PV.apply(payload, base, deps=deps)
            assert out is base and out == _reply()
            assert [c[0] for c in deps.calls] == ["raw"]


def test_no_v2_ledger_entry_all_pins_tv8():
    """No ``backfill-v2`` ledger entry: every pin is tv8, the pin is not
    even read, the reply is the base preflight's."""
    for payload in (BARE, MARK):
        base = _reply()
        deps = Fake(first=None, tv=10 ** 6)
        assert PV.apply(payload, base, deps=deps) is base and deps.calls == []


def test_ledger_number_moves_the_gate():
    assert PV.apply(BARE, _reply(), deps=Fake(first=12, tv=11)) == _reply()
    assert PV.apply(BARE, _reply(), deps=Fake(first=12, tv=12))["project"]["migrated"] is True


def test_unpinned_bare_request_is_untouched():
    base = _reply(pinned=False)
    assert PV.wanted(BARE, base) is False
    assert PV.apply(BARE, base, deps=Fake()) is base


def test_tv8_request_on_v2_pin_not_ok():
    deps = Fake()
    r = PV.apply(BARE, _reply(), deps=deps)
    assert r["ok"] is False and r["project"]["migrated"] is True
    assert r["reason"].lower().startswith(
        "this project moved to the new backfill; its old scheduled job can be removed")
    # Refusing reads nothing more than the pin: no registry, git or model call.
    assert [c[0] for c in deps.calls] == ["raw"]


def test_unmarked_request_on_migrated_pin_bootstrapped_false():
    base = _reply(steps=[{"tool": "aws", "command": "aws x", "why": "y"}])
    r = PV.apply(BARE, base, deps=Fake())
    assert r["project"]["bootstrapped"] is False and r["project"]["migrated"] is True
    assert r["human_steps"][0]["tool"] == "aws"  # the base steps kept, in order
    assert r["human_steps"][-1]["why"] == PV.NOTICE
    assert base == _reply(steps=[{"tool": "aws", "command": "aws x", "why": "y"}])  # not mutated
    m = PV.apply(MARK, _reply(), deps=Fake())
    assert m["project"]["bootstrapped"] is True and m["project"]["migrated"] is False


def test_v2_marked_request_on_v2_pin_ok():
    r = PV.apply(MARK, _reply(), deps=Fake(sources=[_src()]))
    assert r["ok"] is True and r["project"]["migrated"] is False
    assert r["project"]["bootstrapped"] is True


def test_marker_must_be_the_exact_string():
    for caller in ("Backfill-v2", "backfill-v2 ", 1, ["backfill-v2"], None):
        r = PV.apply(dict(BARE, caller=caller), _reply(), deps=Fake())
        assert r["project"]["migrated"] is True, caller


def test_notice_is_the_moved_owner_literal():
    """The moved-owner notice names the attended step, the Ctrl+K entry by its
    title alone, says that enable-sync sets up the daily sync job and the
    weekly report, ends "Do not bootstrap it again", and never promises a
    paused daily sync."""
    n = PV.NOTICE
    assert "~/.local/bin/neptune-memory-backfill step --project <project_key>" in n
    assert '"Enable scheduled sync for a project" in Ctrl+K sets up its daily sync job and your weekly report.' in n
    assert "only restores" not in n  # enable-sync makes the daily sync job too
    assert "Use this one" not in n  # the tv8 entry it told apart from is gone from Ctrl+K
    assert n.endswith("Do not bootstrap it again.") and "paused" not in n
    assert "\u2014" not in n and "\u201c" not in n  # ASCII: no em dash, straight quotes


def test_every_owner_line_passes_owner_text_ok():
    assert all(owner_text_ok(t) for t in PV.LINES)


def test_pin_unread_with_a_v2_ledger_fails_closed():
    r = PV.apply(BARE, _reply(), deps=Fake(tv=RuntimeError("graph down")))
    assert r["ok"] is False and r["reason"] == PV.PIN_UNREAD


# ── project lookup ─────────────────────────────────────────────────────────

def _hit(sid, label, key=None, tv=None, parent=None):
    return {"scope_id": f"https://g.example/scope/{sid}", "label": label, "parent_label": parent,
            "created": "2026-10-01T00:00:00Z", "pin_key": key, "tv": tv}


LOOK = dict(MARK, project_key="proxy-b", project_name="Proxy")


@pytest.mark.parametrize("rows,verdict,code", [
    ([], "new", 0),
    ([_hit("S-0000000a", "Proxy", "proxy-b", 12)], "resume", 0),
    ([_hit("S-0000000a", "Proxy", "proxy-b", "8")], "tv8", 2),
    ([_hit("S-0000000a", "Proxy")], "choose", 3),
    ([_hit("S-0000000a", "Proxy", "proxy-a", 12)], "choose", 3),
    ([_hit("S-0000000a", "Proxy", "proxy-b", 12), _hit("S-0000000b", "Proxy")], "choose", 3),
    ([_hit("S-0000000a", "Other", "proxy-b", 12)], "choose", 3),
    ([_hit("S-0000000a", "Other", "proxy-b", "8"), _hit("S-0000000b", "Proxy")], "tv8", 2),
])
def test_lookup_verdicts(rows, verdict, code):
    r = PV.apply(LOOK, _reply(pinned=False), deps=Fake(rows=rows))
    assert r["lookup"]["verdict"] == verdict and PV.exit_code(r) == code
    assert PF.exit_code(r) == code
    for e in r["lookup"]["existing"]:
        assert set(e) == {"scope_id", "label", "parent_label", "created", "pin_key", "engine",
                          "offer"}


def test_lookup_other_key_offers_rename_only():
    rows = [_hit("S-0000000a", "Proxy", "proxy-a", 12), _hit("S-0000000b", "Proxy")]
    by = {e["scope_id"]: e for e in
          PV.apply(LOOK, _reply(pinned=False), deps=Fake(rows=rows))["lookup"]["existing"]}
    assert by["https://g.example/scope/S-0000000a"]["offer"] == ["rename"]
    assert by["https://g.example/scope/S-0000000a"]["pin_key"] == "proxy-a"
    assert by["https://g.example/scope/S-0000000b"]["offer"] == ["use", "rename"]


def test_lookup_same_key_other_label_line_names_both():
    r = PV.apply(LOOK, _reply(pinned=False), deps=Fake(rows=[_hit("S-0000000a", "Other", "proxy-b", 12)]))
    line = r["lookup"]["line"]
    assert '"Other"' in line and '"Proxy"' in line and "proxy-b" in line and owner_text_ok(line)
    assert PV.apply(LOOK, _reply(pinned=False),
                    deps=Fake(rows=[_hit("S-0000000a", "Proxy")]))["lookup"]["line"] == PV.CHOOSE


def test_lookup_merges_rows_of_one_scope():
    """The two arms of the read can return the same scope; one entry per scope."""
    rows = [_hit("S-0000000a", "Proxy"), _hit("S-0000000a", "Proxy", "proxy-b", 12, parent="ws")]
    r = PV.apply(LOOK, _reply(pinned=False), deps=Fake(rows=rows))
    assert r["lookup"]["verdict"] == "resume"
    (e,) = r["lookup"]["existing"]
    assert e["pin_key"] == "proxy-b" and e["engine"] == "backfill-v2" and e["parent_label"] == "ws"


def test_lookup_only_for_marked_requests_with_identity():
    deps = Fake()
    assert "lookup" not in PV.apply(dict(BARE, project_key="k1", project_name="P"),
                                    _reply(pinned=False), deps=deps)
    assert "lookup" not in PV.apply(MARK, _reply(pinned=False), deps=deps)
    assert not [c for c in deps.calls if c[0] == "lookup"]
    assert PV.exit_code(_reply()) == 0 and PF.exit_code(_reply()) == 0


@pytest.mark.parametrize("bad", [{"project_key": "1bad", "project_name": "P"},
                                 {"project_key": "ok-key", "project_name": "a`b"},
                                 {"project_key": "ok-key"}])
def test_lookup_rejects_bad_identity(bad):
    with pytest.raises(InvalidRequest):
        PV.apply(dict(MARK, **bad), _reply(pinned=False), deps=Fake())


def test_lookup_read_is_one_bounded_read():
    q = PV.LOOKUP
    assert q.count(f"LIMIT {PV.LOOKUP_LIMIT}") == 2 and PV.LOOKUP_LIMIT == 10
    assert q.count(" UNION ") == 1
    assert not re.search(r"\b(?:CREATE|MERGE|SET|DELETE|REMOVE)\b", q)


# ── the preflight entry point and the CLI ──────────────────────────────────

def _base_reply(monkeypatch, reply):
    monkeypatch.setattr(PF, "_run_base", lambda payload: copy.deepcopy(reply))


def test_run_without_marker_or_pin_never_imports_v2(monkeypatch):
    _base_reply(monkeypatch, _reply(pinned=False))
    monkeypatch.setattr(PV, "apply", lambda *a, **k: pytest.fail("v2 mode applied"))
    assert PF.run(BARE) == _reply(pinned=False)


def test_run_applies_v2_modes(monkeypatch):
    _base_reply(monkeypatch, _reply())
    monkeypatch.setattr(PV, "Deps", lambda: Fake())
    r = PF.run(BARE)
    assert r["ok"] is False and r["project"]["migrated"] is True


def test_run_degrades_unmarked_to_mainline_and_fails_marked_closed(monkeypatch):
    _base_reply(monkeypatch, _reply())

    def boom(*a, **k):
        raise RuntimeError("v2 bug")
    monkeypatch.setattr(PV, "apply", boom)
    assert PF.run(BARE) == _reply()
    r = PF.run(MARK)
    assert r["ok"] is False and owner_text_ok(r["reason"])


def test_cli_exit_code_follows_the_verdict(monkeypatch, capsys):
    import importlib.machinery
    import importlib.util
    path = ROOT / "bin" / "neptune-memory-project"
    loader = importlib.machinery.SourceFileLoader("nm_bootstrap_cli_exit", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    for rows, code in (([], 0), ([_hit("S-0000000a", "Proxy", "proxy-b", "8")], 2),
                       ([_hit("S-0000000a", "Proxy")], 3)):
        _base_reply(monkeypatch, _reply(pinned=False))
        monkeypatch.setattr(PV, "Deps", lambda rows=rows: Fake(rows=rows))
        monkeypatch.setattr(mod, "_read_payload", lambda: dict(LOOK))
        with pytest.raises(SystemExit) as e:
            mod.main(["preflight"])
        assert e.value.code == code
        assert json.loads(capsys.readouterr().out)["lookup"]["verdict"] in ("new", "tv8", "choose")


# ── the graph id of a marked request ───────────────────────────────────────

def _load_cli(name):
    import importlib.machinery
    import importlib.util
    path = ROOT / "bin" / "neptune-memory-project"
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _seen_by_base(monkeypatch):
    """Replace the base probes; record the graph settings they would read."""
    import os
    seen = {}

    def fake(payload):
        seen.update(gid=os.environ.get("NEPTUNE_GRAPH_ID"), region=os.environ.get("AWS_REGION"))
        return _reply(pinned=False)
    monkeypatch.setattr(PF, "_run_base", fake)
    return seen


def _cli_preflight(monkeypatch, capsys, payload, name):
    mod = _load_cli(name)
    monkeypatch.setattr(mod, "_read_payload", lambda: dict(payload))
    with pytest.raises(SystemExit) as e:
        mod.main(["preflight"])
    return e.value.code, capsys.readouterr()


def test_marked_preflight_reads_graph_id_from_app_config(monkeypatch, tmp_path, capsys):
    """Env unset, config present: the v2 caller's preflight uses the config's
    graph id and region (the backfill CLI's ``fill_env``), and the lookup runs."""
    _unset(monkeypatch, *_GRAPH_VARS)
    _app_config(tmp_path, graph_id="g-cfg", aws_region="us-east-1")
    seen = _seen_by_base(monkeypatch)
    monkeypatch.setattr(PV, "Deps", lambda: Fake(rows=[]))
    code, out = _cli_preflight(monkeypatch, capsys, LOOK, "nm_bootstrap_cli_gid_cfg")
    assert seen == {"gid": "g-cfg", "region": "us-east-1"}
    assert code == 0 and json.loads(out.out)["lookup"]["verdict"] == "new"


def test_marked_preflight_without_graph_id_exits_2_with_one_line(monkeypatch, tmp_path,
                                                                 capsys):
    """Neither env nor config: exit 2 (the CLI's documented missing-graph exit)
    and one owner line, before any probe or graph read; never exit 0 with
    ``ok: false`` and a ParamValidationError."""
    from neptune_memory.backfill import cli
    _unset(monkeypatch, *_GRAPH_VARS)
    monkeypatch.setattr(PF, "_run_base", lambda p: pytest.fail("probed without a graph"))
    monkeypatch.setattr(PV, "Deps", lambda: pytest.fail("v2 mode ran without a graph"))
    code, out = _cli_preflight(monkeypatch, capsys, LOOK, "nm_bootstrap_cli_gid_none")
    assert code == 2
    assert len(out.out.strip().splitlines()) == 1
    doc = json.loads(out.out)
    assert doc == {"ok": False, "error": f"preflight: {cli.NO_GRAPH}"}
    assert owner_text_ok(cli.NO_GRAPH)
    # A config without a graph id is the same as no config.
    _app_config(tmp_path, aws_region="us-east-1")
    code, out = _cli_preflight(monkeypatch, capsys, MARK, "nm_bootstrap_cli_gid_none2")
    assert code == 2 and json.loads(out.out)["error"].endswith(cli.NO_GRAPH)


def test_marked_preflight_exported_env_wins_over_config(monkeypatch, tmp_path):
    _unset(monkeypatch, *_GRAPH_VARS)
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-env")
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    _app_config(tmp_path, graph_id="g-cfg", aws_region="us-east-1")
    seen = _seen_by_base(monkeypatch)
    monkeypatch.setattr(PV, "Deps", lambda: Fake(rows=[]))
    PF.run(LOOK)
    assert seen == {"gid": "g-env", "region": "us-west-2"}


def test_unmarked_preflight_stays_mainline_and_reads_no_config(monkeypatch, tmp_path, capsys):
    """A caller without the marker (tv8 job, shipped SOPs) is unchanged: no
    config read, the base preflight's reply, exit 0 (tv8 stays byte-equal)."""
    _unset(monkeypatch, *_GRAPH_VARS)
    _app_config(tmp_path, graph_id="g-cfg", aws_region="us-east-1")
    seen = _seen_by_base(monkeypatch)
    code, out = _cli_preflight(monkeypatch, capsys, BARE, "nm_bootstrap_cli_gid_bare")
    assert seen == {"gid": None, "region": None}
    assert code == 0 and json.loads(out.out) == _reply(pinned=False)


# ── the conflict question and the scope it picks ──────────────────────────

def test_choose_carries_the_filled_question_and_no_scope_id():
    """An agent that fills ``project_name_conflict`` from ``lookup.existing``
    reads, and can repeat, the scope id. The ``choose`` verdict carries the
    question filled in, so the agent never reads ``existing``."""
    from neptune_memory.backfill import interview
    r = PV.apply(LOOK, _reply(pinned=False), deps=Fake(rows=[_hit("S-0000000a", "Proxy", parent="Team")]))
    q = r["lookup"]["question"]
    assert q == ("A project called Proxy already exists (in Team, created 2026-10-01). "
                 "Use that one, or choose another name?")
    assert interview.categorise(q) == "project-name" and "S-" not in q
    top = PV.apply(LOOK, _reply(pinned=False), deps=Fake(rows=[_hit("S-0000000a", "Proxy")]))
    assert "(in this graph, created 2026-10-01)" in top["lookup"]["question"]
    for rows in ([], [_hit("S-0000000a", "Proxy", "proxy-b", 12)]):
        assert "question" not in PV.apply(LOOK, _reply(pinned=False), deps=Fake(rows=rows))["lookup"]


@pytest.mark.parametrize("rows,scope,line", [
    ([_hit("S-0000000a", "Proxy")], "https://g.example/scope/S-0000000a", None),
    ([_hit("S-0000000a", "Proxy", "proxy-b", 12)], "https://g.example/scope/S-0000000a", None),
    ([_hit("S-0000000a", "Proxy", "proxy-a", 12), _hit("S-0000000b", "Proxy")], "https://g.example/scope/S-0000000b", None),
    ([_hit("S-0000000a", "Proxy"), _hit("S-0000000b", "Proxy", parent="Team")], None, "SEVERAL"),
    ([_hit("S-0000000a", "Proxy", "proxy-a", 12)], None, "NOT_USABLE"),
    ([], None, "GONE"),
    ([_hit("S-0000000a", "Proxy", "proxy-b", "8")], None, "TV8_LOOKUP"),
])
def test_adopt_picks_exactly_one_usable_scope(rows, scope, line):
    got = PV.adopt("proxy-b", "Proxy", deps=Fake(rows=rows))
    assert got == (scope, getattr(PV, line) if line else None)
    assert line is None or owner_text_ok(getattr(PV, line))


def test_adopt_refuses_a_bad_key_or_name():
    for key, name in (("bad key", "Proxy"), ("proxy-b", "")):
        with pytest.raises(ValueError):
            PV.adopt(key, name, deps=Fake())


# ── no scope id in what the agent reads ───────────────────────────────────

class _Ensure(Fake):
    def ensure_scope(self, name):
        self.calls.append(("ensure", name))
        return "https://g.example/scope/S-0000beef"


@pytest.mark.parametrize("rows,scope,line,ensured", [
    ([], "https://g.example/scope/S-0000beef", None, True),
    ([_hit("S-0000000a", "Proxy", "proxy-b", 12)], "https://g.example/scope/S-0000000a", None, False),
    ([_hit("S-0000000a", "Proxy")], None, "CHOOSE", False),
    ([_hit("S-0000000a", "Proxy", "proxy-b", "8")], None, "TV8_LOOKUP", False),
])
def test_name_scope_ensures_only_a_new_project(rows, scope, line, ensured):
    deps = _Ensure(rows=rows)
    got = PV.name_scope("proxy-b", "Proxy", deps=deps)
    assert got == (scope, getattr(PV, line) if line else None)
    assert (("ensure", "Proxy") in deps.calls) is ensured
    with pytest.raises(ValueError):
        PV.name_scope("bad key", "Proxy", deps=_Ensure())


# ── the bootstrap never takes a project nested in another ─────────────────

def _other(rel="inside"):
    return {"relation": rel, "scope_id": "https://g.example/scope/S-0000a1b2",
            "label": "Team", "project_key": "team"}


@pytest.mark.parametrize("rel", ["inside", "contains"])
@pytest.mark.parametrize("pick,rows,pinned", [
    ("name", [_hit("S-0000000a", "Proxy", "proxy-b", 12)], True),          # resume
    ("adopt", [_hit("S-0000000a", "Proxy", "proxy-b", 12)], True),         # resume via "use existing"
    ("adopt", [_hit("S-0000000a", "Proxy")], False),                       # an unpinned same-name scope
    # One usable pinned hit beside another key's (verdict choose, not resume).
    ("adopt", [_hit("S-0000000a", "Proxy", "proxy-b", 12), _hit("S-0000000b", "Proxy", "proxy-a", 12)], True),
])
def test_resume_or_use_existing_refuses_a_nested_scope(pick, rows, pinned, rel, capsys):
    """The existing scope the answer would take is checked (one read) and
    refused with the line naming the other project; nothing is made and no
    scope id is printed (the agent reads stderr too)."""
    from neptune_memory.backfill import registry
    deps = _Ensure(rows=rows)
    deps.nested = _other(rel)
    fn = PV.name_scope if pick == "name" else PV.adopt
    got = fn("proxy-b", "Proxy", deps=deps)
    assert got == (None, registry.nested_line(_other(rel), pinned=pinned))
    assert owner_text_ok(got[1]) and '"Team"' in got[1]
    assert ("nested", "https://g.example/scope/S-0000000a") in deps.calls
    assert not [c for c in deps.calls if c[0] == "ensure"]
    out = capsys.readouterr()
    assert "S-" not in out.out + out.err


def test_a_new_project_is_checked_after_ensure_and_before_the_answer():
    """A ``new`` verdict's ``ScopeCreate`` (no parent) can adopt an existing
    scope with the same deterministic id, so the made scope is checked too; a
    refusal returns before the selection or the answer is written, as
    ``NestedRefused`` (exit 2, since the lookup would say ``new`` again). An
    unnested resume is taken as before."""
    deps = _Ensure(rows=[])
    deps.nested = _other("contains")
    with pytest.raises(PV.NestedRefused) as got:
        PV.name_scope("proxy-b", "Proxy", deps=deps)
    assert got.value.line == registry_line(_other("contains"), pinned=False)
    assert [c[0] for c in deps.calls if c[0] in ("ensure", "nested")] == ["ensure", "nested"]
    assert ("nested", "https://g.example/scope/S-0000beef") in deps.calls
    deps = _Ensure(rows=[])
    assert PV.name_scope("proxy-b", "Proxy", deps=deps) == (
        "https://g.example/scope/S-0000beef", None)
    deps = _Ensure(rows=[_hit("S-0000000a", "Proxy", "proxy-b", 12)])
    assert PV.name_scope("proxy-b", "Proxy", deps=deps) == ("https://g.example/scope/S-0000000a", None)
    assert PV.adopt("proxy-b", "Proxy", deps=deps) == ("https://g.example/scope/S-0000000a", None)
    assert [c for c in deps.calls if c[0] == "nested"] == [
        ("nested", "https://g.example/scope/S-0000000a")] * 2


def registry_line(hit, **kw):
    from neptune_memory.backfill import registry
    return registry.nested_line(hit, **kw)


@pytest.mark.parametrize("rel", ["inside", "contains"])
def test_preflight_says_nested_for_a_resume_and_exits_2(rel):
    """The bootstrap's preflight step stops on exit 2 and
    shows ``lookup.line``; a resume of a nested project is said there, so the
    name step never refuses it and sends the agent back to preflight."""
    deps = Fake(rows=[_hit("S-0000000a", "Proxy", "proxy-b", 12)])
    deps.nested = _other(rel)
    r = PV.apply(LOOK, _reply(pinned=False), deps=deps)
    want = registry_line(_other(rel), pinned=True)
    assert r["lookup"]["verdict"] == "nested" and r["lookup"]["line"] == want
    assert PV.exit_code(r) == 2 and owner_text_ok(want)
    shown = json.dumps(PV.agent_view(r))
    assert "S-0000a1b2" not in shown and "S-0000000a" not in shown
    assert PV.name_scope("proxy-b", "Proxy", deps=deps) == (None, want)
    assert PV.adopt("proxy-b", "Proxy", deps=deps) == (None, want)
    plain = Fake(rows=[_hit("S-0000000a", "Proxy", "proxy-b", 12)])
    assert PV.apply(LOOK, _reply(pinned=False), deps=plain)["lookup"]["verdict"] == "resume"
    assert ("nested", "https://g.example/scope/S-0000000a") in plain.calls


def test_preflight_deps_asks_the_registry_check(monkeypatch):
    from neptune_memory import graph
    from neptune_memory.backfill import registry
    asked = []
    # The variable-length read with its retry.
    monkeypatch.setattr(graph, "_vlp_query_read", lambda q, p: asked.append((q, p)) or [])
    assert PV.Deps().nested_project("https://g.example/scope/S-0000000a") is None
    assert asked == [(registry.NESTED, {"sid": "https://g.example/scope/S-0000000a"})]


@pytest.mark.parametrize("rows", [
    [], [_hit("S-0000000a", "Proxy", "proxy-b", 12)], [_hit("S-0000000a", "Proxy", "proxy-b", "8")],
    [_hit("S-0000000a", "Proxy"), _hit("S-0000000b", "Proxy", parent="Team")],
])
def test_printed_lookup_names_no_scope_id(rows, monkeypatch, capsys):
    """An agent repeats every scope id it is shown. The bootstrap CLI prints
    a lookup reply with none; ``run`` keeps them for in-process callers."""
    _base_reply(monkeypatch, dict(_reply(pinned=False), project={"scope_id": "S-0000e0e0"}))
    monkeypatch.setattr(PV, "Deps", lambda rows=rows: Fake(rows=rows))
    code, out = _cli_preflight(monkeypatch, capsys, LOOK, "nm_bootstrap_cli_noid")
    assert "S-" not in out.out and "scope/" not in out.out, out.out
    assert json.loads(out.out)["lookup"]["verdict"] in ("new", "resume", "tv8", "choose")
    kept = PF.run(dict(LOOK))
    assert [e["scope_id"] for e in kept["lookup"]["existing"]] == [r["scope_id"] for r in rows]
