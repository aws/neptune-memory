# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 watermark kinds, unit tier (design R2, C7; test plan §3.3).

``neptune_memory.backfill.watermark_kinds``: the closed ``memory:watermark_kind``
dispatch (``git-sha`` by first-parent ancestry, ``slack-ts`` and ``iso-utc-us``
by integer microseconds). The kind rows of §3.3 come first; the four CAS-query
rows (``test_cas_*``) and the ``advance`` rows below cover
``neptune_memory.backfill.watermark`` (write shape 1).

The ``git-sha`` rows run git on FX-REPO-LOCAL: with ``NM_REQUIRE_GIT=1`` a
missing git FAILs them, otherwise they skip with ``git not available`` (R30).
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TEST_DIR))
sys.path.insert(0, str(TEST_DIR.parent))
from _bf2 import repo_fixture  # noqa: E402
from neptune_memory.backfill import watermark_kinds as wk  # noqa: E402
from neptune_memory.backfill.watermark_kinds import (  # noqa: E402
    HistoryRewritten, MalformedRegistration, compare, newer, to_us)
from neptune_memory.backfill.fetchers import code as code_fetcher  # noqa: E402
from neptune_memory.backfill.fetchers.code import GitError, GitRunner  # noqa: E402
import re  # noqa: E402

from neptune_memory import vocab as V  # noqa: E402
from neptune_memory.backfill import watermark as W  # noqa: E402
from neptune_memory.backfill import write_shapes as WS  # noqa: E402

PREFIXED = re.compile(r"`(?:skos|memory|dcterms|prov|iana|ibis|oa|rdfs):\w+`")

# The number of cases this file runs (plan §3.3 asks for at least 11): the
# kind rows, the CAS and advance rows, and the first-parent / mirror-failure rows.
MIN_COLLECTED = 31


def _need_git():
    if repo_fixture.git_available():
        return
    if os.environ.get("NM_REQUIRE_GIT") == "1":
        pytest.fail("git not available")
    pytest.skip("git not available")


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    _need_git()
    return repo_fixture.build(tmp_path_factory.mktemp("wm"))


def test_iso_us_newer_than_ms():
    a, b = "2026-10-21T10:00:27.858019Z", "2026-10-21T10:00:27.858Z"
    assert (a > b) is False            # the bytewise compare the template used
    assert newer(a, b, kind="iso-utc-us") is True


def test_iso_equal_across_precision():
    assert compare("2026-10-21T10:00:27.858000Z", "2026-10-21T10:00:27.858Z", "iso-utc-us") == 0
    # Naive time is UTC; +00:00 is the same instant.
    assert compare("2026-10-21T10:00:27.858", "2026-10-21T10:00:27.858+00:00", "iso-utc-us") == 0


def test_slack_ts_integer_us():
    a, b = "1000000000.100000", "999999999.900000"
    assert (a > b) is False
    assert newer(a, b, kind="slack-ts") is True
    assert to_us("1000000000.100000", "slack-ts") == 1_000_000_000_100_000


def test_iso_seeded_slack_wm_parsed_by_kind():
    assert to_us("2026-07-29T10:58:04Z", "iso-utc-us") == 1785322684000000
    # The value a Slack source was seeded with in ISO form is read by its kind;
    # read as a Slack ts it is malformed, never float()-parsed.
    with pytest.raises(MalformedRegistration):
        to_us("2026-07-29T10:58:04Z", "slack-ts")


def test_git_sha_ancestry(repo):
    c = repo.commits
    assert newer(c["c12"], c["c03"], "git-sha", repo.bare) is True
    assert newer(c["c03"], c["c12"], "git-sha", repo.bare) is False
    assert compare(c["c05"], c["c05"], "git-sha", repo.bare) == 0


def test_git_sha_force_push_reported(tmp_path):
    _need_git()
    r = repo_fixture.build(tmp_path)
    old = repo_fixture.rewrite_history(r)
    with pytest.raises(HistoryRewritten):
        compare(old["c12"], r.head, "git-sha", r.bare)
    # A sha the repository does not have is reported the same way.
    with pytest.raises(HistoryRewritten):
        compare("f" * 40, r.head, "git-sha", r.bare)


def test_git_sha_second_parent_only_not_on_line(repo):
    # s1/s2 reach the head only through c08's second parent: R2 compares by
    # first-parent ancestry, so they are not on the branch's line
    # (``merge-base --is-ancestor`` walks every parent and said yes).
    runner = GitRunner()
    for s in repo.side:
        assert runner.is_ancestor(str(repo.bare), s, repo.head) is False
    with pytest.raises(HistoryRewritten):
        compare(repo.side[1], repo.commits["c12"], "git-sha", repo.bare)


def test_git_sha_first_parent_ancestor(repo):
    runner = GitRunner()
    c = repo.commits
    for name in ("c01", "c07", "c08", "c12"):    # c08 is the merge itself
        assert runner.is_ancestor(str(repo.bare), c[name], repo.head) is True
    assert compare(c["c12"], c["c07"], "git-sha", repo.bare) == 1
    assert compare(c["c07"], c["c12"], "git-sha", repo.bare) == -1


class _GitRec:
    """Stands in for ``subprocess.run`` in the code fetcher: records the
    argv and keyword args, and answers with ``answer(argv)`` (a
    ``CompletedProcess``) or raises the exception it returns."""

    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append((list(argv), kw))
        out = self.answer(argv)
        if isinstance(out, BaseException):
            raise out
        return out


A, B = "a" * 40, "b" * 40


@pytest.mark.parametrize("case", ["not_a_repo", "locked", "missing_git", "hung"])
def test_git_sha_mirror_failure_is_git_error(case, tmp_path, monkeypatch):
    # A broken, locked, missing or hung mirror is retried (GitError), never
    # reported as a history rewrite that blocks the source.
    if case == "not_a_repo":
        _need_git()
        repo = tmp_path / "not-a-repo"        # real git: exit 128
        repo.mkdir()
    else:
        repo = tmp_path
        answers = {
            "locked": subprocess.CompletedProcess(
                [], 128, "", "fatal: Unable to create 'x/index.lock': File exists."),
            "missing_git": FileNotFoundError("git"),
            "hung": subprocess.TimeoutExpired("git", 60),
        }
        monkeypatch.setattr(code_fetcher.subprocess, "run",
                            _GitRec(lambda argv: answers[case]))
    with pytest.raises(GitError):
        compare(A, B, "git-sha", repo)


def test_git_sha_ancestry_argv_and_timeout(monkeypatch, tmp_path):
    rec = _GitRec(lambda argv: subprocess.CompletedProcess(argv, 0, f"{B}\n{A}\n", ""))
    monkeypatch.setattr(code_fetcher.subprocess, "run", rec)
    assert compare(A, B, "git-sha", tmp_path) == -1
    argv, kw = rec.calls[0]
    assert argv[0] == "git" and "rev-list" in argv and "--first-parent" in argv
    assert argv[argv.index("--git-dir") + 1] == str(tmp_path)
    assert argv[-2:] == ["--end-of-options", B]
    assert kw.get("timeout") and kw["timeout"] > 0


@pytest.mark.parametrize("case", ["not_on_line", "unknown_object"])
def test_git_sha_git_says_no_is_history_rewritten(case, monkeypatch, tmp_path):
    # git answered: the commit is not on the other's first-parent line, or
    # the mirror does not hold it (gone after a force push) -> rewritten.
    def answer(argv):
        if case == "not_on_line":
            return subprocess.CompletedProcess(argv, 0, f"{'c' * 40}\n", "")
        return subprocess.CompletedProcess(argv, 128, "", f"fatal: bad object {argv[-1]}")
    monkeypatch.setattr(code_fetcher.subprocess, "run", _GitRec(answer))
    with pytest.raises(HistoryRewritten):
        compare(A, B, "git-sha", tmp_path)


def test_unknown_or_missing_kind_malformed():
    for kind in ("date", None, ""):
        with pytest.raises(MalformedRegistration, match=r"(?i)unknown (watermark )?kind"):
            compare("1", "2", kind)
    with pytest.raises(MalformedRegistration, match=r"(?i)unknown (watermark )?kind"):
        wk.check_kind("date")
    assert wk.KINDS == ("git-sha", "slack-ts", "iso-utc-us")


@pytest.mark.parametrize("kind,value", [
    ("slack-ts", "1791358562.492329"),
    ("iso-utc-us", "2026-10-21T10:00:27.858019Z"),
])
def test_format_round_trips(kind, value):
    assert wk.format_us(to_us(value, kind), kind) == value


def test_malformed_values_rejected():
    for kind, bad in (("slack-ts", "1e9"), ("slack-ts", "abc"), ("iso-utc-us", "2026-13-01T00:00:00Z"),
                      ("iso-utc-us", "yesterday"), ("git-sha", "HEAD~1"), ("git-sha", "--all")):
        with pytest.raises(MalformedRegistration):
            wk.validate(bad, kind)
    with pytest.raises(MalformedRegistration):
        to_us("0" * 40, "git-sha")


# ── the watermark CAS (write shape 1) ─────────────────────────────────────

SCOPE = "https://g.example/scope/S-0000abcd"
PREP = {"sid": "https://g.example/session/s-0000abcd", "aid": "https://g.example/actor/AG-0000abcd",
        "iid": "https://g.example/interaction/int-0000abcd", "seq": 7, "summary": "s",
        "ts": "2026-11-01T10:00:00.000000Z"}


def _reg(**over):
    r = {"source_key": "slack:C0001", "adapter": "slack", "root_id": "C0001",
         "watermark_kind": "slack-ts"}
    r.update(over)
    return r


class _Rec:
    """Recording query function: writes return ``rows``; the zero-row
    read-back returns ``readback``."""

    def __init__(self, rows=None, readback=None):
        self.calls = []
        self.rows = [{"won": "x"}] if rows is None else rows
        self.readback = readback or []

    def write(self, cypher, params):
        self.calls.append(("write", cypher, params))
        return self.rows

    def read(self, cypher, params):
        self.calls.append(("read", cypher, params))
        return self.readback


def _advance(rec, reg=None, expected="1791358562.492329", new="1791358600.000000", **kw):
    return W.advance(SCOPE, reg or _reg(), expected, new, write_fn=rec.write,
                     read_fn=rec.read, prepare=lambda summary: dict(PREP), **kw)


def test_cas_cypher_full_iris():
    c = WS.WATERMARK_CAS.cypher
    assert PREFIXED.search(c) is None
    assert V.SKOS_NARROWER in c and V.MEMORY_SOURCE_REGISTRATION in c


def test_cas_validates_fields_before_write():
    rec = _Rec()
    reg = _reg()
    del reg["root_id"]
    with pytest.raises(W.MalformedRegistration):
        _advance(rec, reg=reg)
    assert rec.calls == []
    with pytest.raises(W.MalformedRegistration):
        _advance(rec, reg=_reg(source_key="slack:C9999"))  # != adapter:root_id
    assert rec.calls == []


def test_cas_sets_checked_at():
    assert re.search(r"SET [^\n]*`" + re.escape(V.MEMORY_CHECKED_AT) + "`", WS.WATERMARK_CAS.cypher)


def test_cas_anchored_by_id():
    c = WS.WATERMARK_CAS.cypher
    assert "{id: $scope}" in c
    assert f"`{V.MEMORY_SOURCE_KEY}`: $key" in c
    assert "LIMIT 1" in c


def test_cas_1_then_0_with_recorder():
    rec = _Rec()
    assert _advance(rec) == 1
    (_k, cypher, params), = rec.calls
    assert cypher == WS.WATERMARK_CAS.cypher
    assert params["expected"] == "1791358562.492329" and params["new"] == "1791358600.000000"
    assert params["iid"] == PREP["iid"] and params["kind"] == "slack-ts"
    lost = _Rec(rows=[], readback=[{"watermark": "1791358600.000000", "stamped": 0}])
    with pytest.raises(W.CasLost) as e:
        _advance(lost)
    assert e.value.observed == "1791358600.000000"
    assert [k for k, *_ in lost.calls] == ["write", "read"]


def test_zero_row_reads_back_the_interaction_before_loss():
    """A zero-row result whose Interaction stamp is present is the
    caller's own committed write (the reply was lost), not a loss."""
    rec = _Rec(rows=[], readback=[{"watermark": "1791358600.000000", "stamped": 1}])
    assert _advance(rec) == 1
    read = rec.calls[1]
    assert PREP["iid"] in str(read[2]) and V.PROV_INFLUENCED_BY in read[1]


def test_first_advance_from_absent_watermark():
    rec = _Rec()
    assert _advance(rec, expected=None) == 1
    assert rec.calls[0][2]["expected"] == ""


def test_advance_refuses_backwards_and_equal():
    rec = _Rec()
    with pytest.raises(W.NotForward):
        _advance(rec, expected="1791358600.000000", new="1791358562.492329")
    with pytest.raises(W.NotForward):
        _advance(rec, expected="1791358600.000000", new="1791358600.000000")
    assert rec.calls == []


def test_advance_refuses_without_a_session():
    """Every write is stamped with the run's
    Interaction; a process with no session writes nothing."""
    rec = _Rec()
    with pytest.raises(WS.NoSession):
        W.advance(SCOPE, _reg(), "1791358562.492329", "1791358600.000000",
                  write_fn=rec.write, read_fn=rec.read, prepare=lambda summary: None)
    assert rec.calls == []


def test_first_git_sha_advance_validates_the_sha():
    """A first advance (no expected value) of a
    git-sha source still refuses a malformed sha before any write."""
    rec = _Rec()
    reg = _reg(source_key="code:github.com/example/repo", adapter="code",
               root_id="github.com/example/repo", watermark_kind="git-sha")
    with pytest.raises(W.MalformedRegistration):
        _advance(rec, reg=reg, expected=None, new="not-a-sha")
    assert rec.calls == []
    assert _advance(rec, reg=reg, expected=None, new="a" * 40) == 1



def test_abbreviated_sha_refused_before_any_write():
    """A short sha never reaches the CAS (the kinds
    module reads git-sha as 40 hex)."""
    rec = _Rec()
    reg = _reg(source_key="code:github.com/example/repo", adapter="code",
               root_id="github.com/example/repo", watermark_kind="git-sha")
    with pytest.raises(MalformedRegistration):
        _advance(rec, reg=reg, expected=None, new="a" * 12)
    assert rec.calls == []



def test_registry_reads_the_canonical_code_command():
    """Contract between the registry and the code fetcher: the fetch_command
    a code registration stores (and its sha256) is exactly
    canonical_fetch_command(root_id, branch, remote), and the strict reader
    accepts it."""
    import hashlib
    from neptune_memory.backfill import registry as R
    from neptune_memory.backfill.fetchers.code import canonical_fetch_command, parse_fetch_command
    root = "github.com/example/repo"
    cmd = canonical_fetch_command(root)
    assert cmd == f"neptune-memory-fetch code --branch main -- {root}"
    assert canonical_fetch_command(root, "release") == \
        f"neptune-memory-fetch code --branch release -- {root}"
    parse_fetch_command(cmd)
    row = {"id": "x", "source_key": f"code:{root}", "adapter": "code", "root_id": root,
           "enabled": True, "watermark_kind": "git-sha", "fetch": "builtin",
           "fetch_command": cmd, "fetch_command_sha256": hashlib.sha256(cmd.encode()).hexdigest(),
           "description": "x\nnm-reg v2 | contract=2 | disabled=none"}
    (s,) = R.classify([row]).sources
    assert s["fetch_command"] == cmd and R.command_sha(cmd) == row["fetch_command_sha256"]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
