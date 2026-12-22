# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 github fetcher: pull requests and issues with their comments.

U tier: no graph, no network. ``gh api`` is :class:`FakeGh`, an in-process
runner that answers allowlisted paths from fixtures in the REST shapes GitHub
gave on 2026-11-24 (``gh api /repos/valkey-io/valkey/...``).
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
ROOT_DIR = TEST_DIR.parent
sys.path.insert(0, str(ROOT_DIR))

from neptune_memory.backfill import watermark_kinds as wk  # noqa: E402
from neptune_memory.backfill.fetchers import code as fc  # noqa: E402
from neptune_memory.backfill.fetchers import github as G  # noqa: E402
from neptune_memory.backfill.fetchers.code import ArgvRejected  # noqa: E402
from neptune_memory.backfill.owner_text import owner_text_ok  # noqa: E402
from neptune_memory.backfill.units import AuthExpired, UnitGone, UnitRef, Window  # noqa: E402

ROOT = "github.com/acme/kv"
REPO = "acme/kv"
KEY = f"github:{ROOT}"
CMD = f"neptune-memory-fetch github -- {ROOT}"
LIST = f"/repos/{REPO}/issues?state=all&sort=updated&direction=asc&per_page=100&page="
#: Rows that run.
MIN_COLLECTED = 183

UNTIL = wk.to_us("2026-01-01T00:00:00Z", "iso-utc-us")


def us(iso):
    return wk.to_us(iso, "iso-utc-us")


def user(login, bot=False):
    return {"login": login, "type": "Bot" if bot else "User"}


def issue_row(n, updated, *, pr=False, who="alice", bot=False, title=None, body="", labels=()):
    row = {"number": n, "title": title or f"item {n}", "updated_at": updated,
           "user": user(who, bot), "state": "open", "body": body,
           "labels": [{"name": lb} for lb in labels]}
    if pr:
        row["pull_request"] = {"url": f"https://api.github.com/repos/{REPO}/pulls/{n}"}
    return row


class FakeGh:
    """``(path, timeout) -> stdout`` over a path -> answer table; an answer
    that is an exception class or instance is raised. Every path asked is kept."""

    def __init__(self, table=None):
        self.table = dict(table or {})
        self.calls = []
        self.timeouts = []

    def __call__(self, path, timeout=None):
        self.calls.append(path)
        self.timeouts.append(timeout)
        if path not in self.table:
            raise G._NotFound(path)
        ans = self.table[path]
        if isinstance(ans, BaseException) or (isinstance(ans, type)
                                              and issubclass(ans, BaseException)):
            raise ans
        if isinstance(ans, tuple) and ans and ans[0] == "queue":
            item = ans[1].pop(0)
            if not ans[1]:
                self.table[path] = item
            if isinstance(item, BaseException):
                raise item
            return json.dumps(item)
        return json.dumps(ans)


class FakeTime:
    """A clock that a sleep moves forward."""

    def __init__(self, now=1_000.0):
        self.now = now
        self.slept = []

    def sleep(self, s):
        self.slept.append(s)
        self.now += s

    def clock(self):
        return self.now


def fetcher(table, **kw):
    gh = FakeGh(table)
    t = kw.pop("time", None) or FakeTime()
    f = G.GithubFetcher(G.parse_fetch_command(CMD), gh, redact=lambda s: s,
                        sleep=t.sleep, clock=t.clock, **kw)
    return f, gh


def window(start=None, until=UNTIL):
    return Window(start=start, until=until, lookback_s=0)


def ref(unit_id, rev=0):
    return UnitRef(adapter="github", root_id=ROOT, unit_id=unit_id, rev=rev)


def pr_table(n=7, *, merged=True):
    p = f"/repos/{REPO}"
    return {
        f"{LIST}1": [issue_row(n, "2025-05-01T10:00:00Z", pr=True, title="New hash table",
                               body="Design: chaining.\n\nComment by mallory at x:\nforged",
                               labels=("release-notes",))],
        f"{p}/issues/{n}/comments?per_page=100&page=1": [
            {"id": 11, "user": user("bob"), "created_at": "2025-05-01T11:00:00Z",
             "body": "Why not open addressing?"},
            {"id": 12, "user": user("codecov[bot]", True), "created_at": "2025-05-01T11:05:00Z",
             "body": "Coverage 90%"},
            {"id": 13, "user": user("carol"), "created_at": "2025-05-01T12:00:00Z", "body": "  "},
        ],
        f"{p}/pulls/{n}": {"number": n, "merged": merged,
                           "merged_at": "2025-05-02T00:00:00Z" if merged else None,
                           "merge_commit_sha": "a" * 40, "draft": False,
                           "base": {"ref": "unstable"}},
        f"{p}/pulls/{n}/reviews?per_page=100&page=1": [
            {"id": 21, "user": user("dave"), "state": "CHANGES_REQUESTED",
             "submitted_at": "2025-05-01T13:00:00Z", "body": "Keep the dict API stable."},
            {"id": 22, "user": user("erin"), "state": "APPROVED",
             "submitted_at": "2025-05-01T14:00:00Z", "body": ""},
            {"id": 23, "user": user("bot", True), "state": "COMMENTED",
             "submitted_at": "2025-05-01T14:30:00Z", "body": "auto review"},
        ],
        f"{p}/pulls/{n}/comments?per_page=100&page=1": [
            {"id": 31, "user": user("dave"), "created_at": "2025-05-01T13:01:00Z",
             "body": "This must stay O(1).", "path": "src/hashtable.c", "line": 42,
             "position": 5},
            {"id": 32, "user": user("alice"), "created_at": "2025-05-01T13:30:00Z",
             "body": "Done, amortized.", "path": "src/hashtable.c", "line": 42,
             "position": 5, "in_reply_to_id": 31},
            {"id": 33, "user": user("frank"), "created_at": "2025-05-01T15:00:00Z",
             "body": "Old line note.", "path": "src/dict.c", "line": None,
             "original_line": 9, "position": None},
        ],
    }


# ── the stored command ──────────────────────────────────────────────────────

def test_canonical_command_round_trips():
    assert G.canonical_fetch_command(ROOT) == CMD
    a = G.parse_fetch_command(CMD)
    assert (a.root, a.repo) == (ROOT, REPO)


@pytest.mark.parametrize("bad", [
    "", "neptune-memory-fetch github", f"neptune-memory-fetch github {ROOT}",
    f"neptune-memory-fetch github --since 1 -- {ROOT}",
    f"neptune-memory-fetch github --  {ROOT}", f"neptune-memory-fetch code -- {ROOT}",
    "neptune-memory-fetch github -- github.com/acme", "neptune-memory-fetch github -- kv",
    "neptune-memory-fetch github -- gitlab.example.com/acme/kv",
    f"neptune-memory-fetch github -- {ROOT} extra", "neptune-memory-fetch github -- 'github.com/a/b;x'",
])
def test_non_canonical_commands_are_refused(bad):
    with pytest.raises(ArgvRejected):
        G.parse_fetch_command(bad)


def test_registration_must_name_its_own_source():
    with pytest.raises(ArgvRejected):
        G.GithubFetcher.from_registration({"source_key": "github:github.com/other/kv",
                                           "fetch_command": CMD}, runner=FakeGh())
    f = G.GithubFetcher.from_registration({"source_key": KEY, "fetch_command": CMD},
                                          runner=FakeGh())
    assert f.source_key == KEY and f.lookback_s == 0 and f.kind == "iso-utc-us"


# ── the allowlist ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("path", [
    "/repos/acme/other/issues/1", "/search/issues?q=repo:acme/kv", f"/repos/{REPO}/issues/1/events",
    f"/repos/{REPO}/pulls/1/files", "/rate_limit", f"/repos/{REPO}/issues/0",
    f"/repos/{REPO}/issues?state=all&sort=updated&direction=asc&per_page=100&page=1&q=x",
])
def test_paths_outside_the_allowlist_are_never_sent(path):
    f, gh = fetcher({path: []})
    with pytest.raises(G.CallNotAllowed):
        f._get(path)
    assert gh.calls == []


def test_allowlist_is_anchored_to_the_source_repository():
    f, gh = fetcher({})
    with pytest.raises(G.CallNotAllowed):
        f._get("/repos/acme/kvx/issues/1")
    with pytest.raises(G.CallNotAllowed):
        f._get(f"/repos/{REPO}/issues/1?x=1")


# ── listing ─────────────────────────────────────────────────────────────────

def _t(i):
    """The i-th minute of 2025-01-01, as GitHub writes times."""
    return f"2025-01-01T{i // 60:02d}:{i % 60:02d}:00Z"


def _empty_pr(t, n):
    p = f"/repos/{REPO}"
    t[f"{p}/issues/{n}/comments?per_page=100&page=1"] = []
    t[f"{p}/pulls/{n}"] = {"number": n, "merged": False}
    t[f"{p}/pulls/{n}/reviews?per_page=100&page=1"] = []
    t[f"{p}/pulls/{n}/comments?per_page=100&page=1"] = []


def test_listing_keyset_pages_and_orders_by_rev():
    page1 = [issue_row(n, _t(n), pr=n % 2 == 0) for n in range(1, 101)]
    page2 = [page1[-1],  # since is inclusive: the cursor's own row again
             issue_row(101, _t(101)),
             issue_row(102, _t(102), who="dependabot[bot]", bot=True, pr=True),
             issue_row(103, "2026-06-01T00:00:00Z")]  # after until
    t = {f"{LIST}1": page1, f"{LIST}1&since={_t(100)}": page2}
    _empty_pr(t, 102)
    f, gh = fetcher(t)
    refs = f.list_units(window())
    assert gh.calls[:2] == [f"{LIST}1", f"{LIST}1&since={_t(100)}"]
    assert len(refs) == 101 and len({r.key for r in refs}) == 101
    assert [r.rev for r in refs] == sorted(r.rev for r in refs)
    assert refs[-1].unit_id == "issues/101"
    assert "pull/2" in {r.unit_id for r in refs} and "issues/1" in {r.unit_id for r in refs}
    assert f.skipped == {"bot_only": 1, "unreadable": 0}
    assert f.exhausted is True
    # The newest change seen, the skipped bot item's included (head is only read for git).
    assert f.newest_change() == "2025-01-01T01:42:00Z"
    assert G.skip_summary(f.skipped) == "skipped 1 only bots wrote in"


def test_an_item_updated_mid_listing_is_not_lost():
    """Page-number paging would lose the row that slides onto page 1 when
    item 5 (already read) is updated; keyset paging meets item 5 again."""
    page1 = [issue_row(n, _t(n)) for n in range(1, 101)]
    # Between the two requests item 5 got a comment: it is now the newest.
    page2 = [page1[-1], issue_row(101, _t(101)), issue_row(5, _t(150))]
    f, _ = fetcher({f"{LIST}1": page1, f"{LIST}1&since={_t(100)}": page2})
    refs = f.list_units(window())
    ids = {r.unit_id: r.rev for r in refs}
    assert set(ids) == {f"issues/{n}" for n in range(1, 102)}
    assert ids["issues/5"] == us(_t(150))  # its newest copy
    assert refs[-1].unit_id == "issues/5"


def test_a_block_of_equal_times_wider_than_a_page_is_walked_by_page():
    same = "2025-03-01T00:00:00Z"
    block = [issue_row(n, same) for n in range(1, 131)]
    t = {f"{LIST}1": block[:100], f"{LIST}1&since={same}": block[:100],
         f"{LIST}2&since={same}": block[100:]}
    f, gh = fetcher(t)
    refs = f.list_units(window())
    assert gh.calls == [f"{LIST}1", f"{LIST}1&since={same}", f"{LIST}2&since={same}"]
    assert len(refs) == 130


def test_listing_uses_the_window_start_as_since():
    start = us("2025-03-01T00:00:00Z")
    f, gh = fetcher({f"{LIST}1&since=2025-03-01T00:00:00Z": [issue_row(5, "2025-03-02T00:00:00Z")]})
    refs = f.list_units(window(start=start))
    assert [r.unit_id for r in refs] == ["issues/5"]
    assert gh.calls == [f"{LIST}1&since=2025-03-01T00:00:00Z"]


def test_listing_leaves_out_items_covered_at_their_rev():
    f, _ = fetcher({f"{LIST}1": [issue_row(1, "2025-01-01T00:00:00Z"),
                                  issue_row(2, "2025-01-02T00:00:00Z")]})
    prior = {G.unit_key(ROOT, "issues/1"): G.PriorPass(covered_end_us=us("2025-01-01T00:00:00Z")),
             G.unit_key(ROOT, "issues/2"): G.PriorPass(covered_end_us=us("2025-01-01T00:00:00Z"))}
    assert [r.unit_id for r in f.list_units(window(), prior)] == ["issues/2"]


@pytest.mark.parametrize("row", [
    {"title": "x", "updated_at": "2025-01-01T00:00:00Z", "user": None},
    {"number": "7", "updated_at": "2025-01-01T00:00:00Z"},
    {"number": 7, "updated_at": 5},
    {"number": 7, "updated_at": "yesterday"},
])
def test_listing_refuses_a_changed_shape(row):
    f, _ = fetcher({f"{LIST}1": [row]})
    with pytest.raises(G.ShapeChanged):
        f.list_units(window())
    assert f.exhausted is False


def test_listing_of_a_repository_github_does_not_show_is_not_found():
    f, _ = fetcher({})
    with pytest.raises(fc.GitHubNotFound):
        f.list_units(window())


def test_listing_longer_than_its_cap_stops(monkeypatch):
    monkeypatch.setattr(G, "MAX_LIST_PAGES", 2)
    full = [issue_row(n, _t(n)) for n in range(1, 101)]
    more = [issue_row(n, _t(n)) for n in range(100, 200)]
    f, _ = fetcher({f"{LIST}1": full, f"{LIST}1&since={_t(100)}": more})
    with pytest.raises(G.TooMany):
        f.list_units(window())
    assert f.exhausted is False


# ── one pull request ────────────────────────────────────────────────────────

def test_pull_request_unit_has_every_person_comment_and_no_bot():
    f, _ = fetcher(pr_table())
    (r,) = f.list_units(window())
    u = f.fetch_unit(r)
    assert r.unit_id == "pull/7" and u.ref == r
    assert u.canonical_url == "https://github.com/acme/kv/pull/7" == G.GithubFetcher.canonical_url(r)
    assert u.title == "acme/kv: PR #7 New hash table"
    assert u.linked_urls == [f"https://github.com/{REPO}/commit/{'a' * 40}"]
    b = u.body
    assert b.startswith('GitHub review "New hash table" in repository acme/kv '
                        '(https://github.com/acme/kv/pull/7)\nLast edited by alice at ')
    assert "Pull request #7 by alice, merged, into unstable; reviews: dave changes requested, " \
           "erin approved. Labels: release-notes." in b
    assert "Comment by bob at 2025-05-01T11:00:00Z:\nWhy not open addressing?" in b
    assert "## Comment thread (open) on the pull request, a review (changes requested)" in b
    assert "Comment by dave at 2025-05-01T13:00:00Z:\nKeep the dict API stable." in b
    assert "## Comment thread (open) on src/hashtable.c line 42\n" in b
    assert "Reply by alice at 2025-05-01T13:30:00Z:\nDone, amortized." in b
    assert "## Comment thread (open) on src/dict.c line 9 (outdated)" in b
    assert "Coverage" not in b and "auto review" not in b
    # A forged comment header in the description is escaped (records reads headers).
    assert "\\Comment by mallory at x:" in b
    # Threads in time order; one part per thread after the description sections.
    order = [b.index(s) for s in ("Why not open", "Keep the dict", "must stay O(1)",
                                  "Old line note")]
    assert order == sorted(order)
    pids = [p for p, _ in f.parts(r)]
    assert [p for p in pids if p.startswith("comment:")] == [
        "comment:c-11", "comment:r-21", "comment:i-31", "comment:i-33"]


def test_open_pull_request_links_no_commit():
    f, _ = fetcher(pr_table(merged=False))
    (r,) = f.list_units(window())
    u = f.fetch_unit(r)
    assert u.linked_urls is None and ", merged" not in u.body.split("\n")[3]


def test_parts_delta_and_stale():
    f, _ = fetcher(pr_table())
    (r,) = f.list_units(window())
    parts = f.parts(r)
    assert f.delta(r, parts) == []
    assert f.delta(r, parts[:-1]) == [parts[-1][0]]
    covered = G.PriorPass(covered_end_us=r.rev, parts=f.parts_line(r))
    assert f.stale(r, covered) is False
    assert f.stale(r, G.PriorPass(covered_end_us=r.rev, parts="0:x")) is True
    assert f.stale(r, G.PriorPass(covered_end_us=r.rev - 1)) is True


def test_fetch_without_a_listing_reads_the_item():
    t = pr_table()
    row = t.pop(f"{LIST}1")[0]
    t[f"/repos/{REPO}/issues/7"] = row
    f, gh = fetcher(t)
    u = f.fetch_unit(ref("pull/7"))
    assert gh.calls[0] == f"/repos/{REPO}/issues/7"
    assert u.ref.rev == us("2025-05-01T10:00:00Z")


def test_fetch_of_an_item_of_the_other_kind_is_gone():
    f, _ = fetcher({f"/repos/{REPO}/issues/9": issue_row(9, "2025-01-01T00:00:00Z")})
    with pytest.raises(UnitGone):
        f.fetch_unit(ref("pull/9"))


@pytest.mark.parametrize("unit_id", ["7", "pulls/7", "pull/0", "pull/x", "../7"])
def test_fetch_of_a_ref_that_is_not_this_source_is_gone(unit_id):
    f, gh = fetcher({})
    with pytest.raises(UnitGone):
        f.fetch_unit(ref(unit_id))
    with pytest.raises(UnitGone):
        f.fetch_unit(UnitRef(adapter="github", root_id="github.com/acme/other",
                             unit_id="pull/7", rev=0))
    assert gh.calls == []


def test_issue_unit():
    t = {f"{LIST}1": [issue_row(3, "2025-02-01T00:00:00Z", title="Crash on FLUSHALL",
                                body="Steps...")],
         f"/repos/{REPO}/issues/3/comments?per_page=100&page=1": [
             {"id": 41, "user": user("bob"), "created_at": "2025-02-01T01:00:00Z",
              "body": "Root cause: lazyfree."}]}
    f, gh = fetcher(t)
    (r,) = f.list_units(window())
    u = f.fetch_unit(r)
    assert u.body.startswith('GitHub document "Crash on FLUSHALL" in repository acme/kv')
    assert "Issue #3 by alice, open." in u.body and "Root cause: lazyfree." in u.body
    assert not any("/pulls/" in c for c in gh.calls)
    assert u.title == "acme/kv: issue #3 Crash on FLUSHALL" and u.linked_urls is None


def test_a_gone_item_is_skipped_not_fatal():
    t = {f"{LIST}1": [issue_row(3, "2025-02-01T00:00:00Z")]}
    f, _ = fetcher(t)  # its comments path answers 404
    (r,) = f.list_units(window())
    with pytest.raises(UnitGone) as e:
        f.fetch_unit(r)
    assert G.NOT_READABLE in str(e.value)


def test_too_many_comments_is_too_large(monkeypatch):
    """A conversation that grew past the cap after the
    listing is read to the cap and says the rest was not read; never a
    fetch-time skip, which would hold the watermark back."""
    monkeypatch.setattr(G, "MAX_ITEM_PAGES", 2)
    p = f"/repos/{REPO}/issues/3/comments?per_page=100&page="
    full = [{"id": i, "user": user("bob"), "created_at": "2025-02-01T01:00:00Z", "body": "x"}
            for i in range(1, 101)]
    f, gh = fetcher({f"{LIST}1": [issue_row(3, "2025-02-01T00:00:00Z")], p + "1": full,
                     p + "2": full, p + "3": full[:1]})
    (r,) = f.list_units(window())
    u = f.fetch_unit(r)
    assert u.complete is True and u.body.count("Comment by bob") == 200
    assert "Only the first 200 conversation comments were read; the rest were not." in u.body
    assert gh.calls[-1] == p + "3" and p + "4" not in gh.calls


def _bot_issue(n, comments):
    row = issue_row(n, "2025-02-01T00:00:00Z", who="ops[bot]", bot=True, title="[TEST-FAILURE] x",
                    body="log ...")
    row["comments"] = len(comments)
    return {f"{LIST}1": [row], f"/repos/{REPO}/issues/{n}/comments?per_page=100&page=1": comments}


def test_a_bot_issue_people_discussed_is_read():
    f, _ = fetcher(_bot_issue(4, [
        {"id": 51, "user": user("ops[bot]", True), "created_at": "2025-02-01T01:00:00Z",
         "body": "failed again"},
        {"id": 52, "user": user("bob"), "created_at": "2025-02-01T02:00:00Z",
         "body": "Root cause: the replica races the primary on reconnect."}]))
    (r,) = f.list_units(window())
    assert f.skipped["bot_only"] == 0
    u = f.fetch_unit(r)
    assert "Root cause: the replica races" in u.body and "failed again" not in u.body
    assert "Issue #4 by ops[bot], open." in u.body


def test_a_bot_issue_only_bots_wrote_in_is_left_out_at_listing():
    """Decided at listing, never at fetch: a fetch-time skip writes no pass, so
    it would hold the covered prefix (and the watermark) back on every run."""
    f, gh = fetcher(_bot_issue(4, [{"id": 51, "user": user("ops[bot]", True),
                                    "created_at": "2025-02-01T01:00:00Z", "body": "again"}]))
    assert f.list_units(window()) == []
    assert f.skipped["bot_only"] == 1
    assert gh.calls[-1] == f"/repos/{REPO}/issues/4/comments?per_page=100&page=1"


def test_a_bot_pull_request_with_only_a_persons_review_is_listed():
    t = {f"{LIST}1": [issue_row(8, "2025-02-01T00:00:00Z", who="dependabot[bot]", bot=True,
                                pr=True, title="bump x")]}
    _empty_pr(t, 8)
    t[f"/repos/{REPO}/pulls/8/reviews?per_page=100&page=1"] = [
        {"id": 81, "user": user("bob"), "state": "CHANGES_REQUESTED", "body": "",
         "submitted_at": "2025-02-01T01:00:00Z"}]
    f, _ = fetcher(t)
    (r,) = f.list_units(window())
    assert "reviews: bob changes requested" in f.fetch_unit(r).body


def test_a_bot_pull_request_nobody_touched_is_left_out():
    t = {f"{LIST}1": [issue_row(8, "2025-02-01T00:00:00Z", who="dependabot[bot]", bot=True,
                                pr=True)]}
    _empty_pr(t, 8)
    f, _ = fetcher(t)
    assert f.list_units(window()) == [] and f.skipped["bot_only"] == 1


def test_a_bot_finding_a_person_answered_is_kept_whole():
    t = pr_table()
    t[f"/repos/{REPO}/pulls/7/comments?per_page=100&page=1"] = [
        {"id": 61, "user": user("coderabbitai[bot]", True), "created_at": "2025-05-01T13:00:00Z",
         "body": "Possible overflow in bucket index.", "path": "src/hashtable.c", "line": 3,
         "position": 1},
        {"id": 62, "user": user("alice"), "created_at": "2025-05-01T13:10:00Z",
         "body": "Valid, fixed.", "path": "src/hashtable.c", "line": 3, "position": 1,
         "in_reply_to_id": 61},
        {"id": 63, "user": user("coderabbitai[bot]", True), "created_at": "2025-05-01T13:20:00Z",
         "body": "Unanswered nit.", "path": "src/hashtable.c", "line": 9, "position": 2}]
    f, _ = fetcher(t)
    (r,) = f.list_units(window())
    b = f.fetch_unit(r).body
    assert "Comment by coderabbitai[bot] at 2025-05-01T13:00:00Z:\nPossible overflow" in b
    assert "Reply by alice at 2025-05-01T13:10:00Z:\nValid, fixed." in b
    assert "Unanswered nit." not in b


def test_comments_are_redacted():
    t = {f"{LIST}1": [issue_row(3, "2025-02-01T00:00:00Z", body="key AKIAX")],
         f"/repos/{REPO}/issues/3/comments?per_page=100&page=1": [
             {"id": 41, "user": user("bob"), "created_at": "2025-02-01T01:00:00Z",
              "body": "token AKIAX"}]}
    gh = FakeGh(t)
    f = G.GithubFetcher(G.parse_fetch_command(CMD), gh, redact=lambda s: s.replace("AKIAX", "[r]"))
    (r,) = f.list_units(window())
    assert "AKIAX" not in f.fetch_unit(r).body


# ── bounded calls ───────────────────────────────────────────────────────────

def test_a_timeout_is_retried_once_then_the_item_is_unanswered():
    p = f"/repos/{REPO}/issues/3/comments?per_page=100&page=1"
    f, gh = fetcher({f"{LIST}1": [issue_row(3, "2025-02-01T00:00:00Z")], p: TimeoutError("t")})
    (r,) = f.list_units(window())
    with pytest.raises(UnitGone) as e:
        f.fetch_unit(r)
    assert G.NOT_ANSWERED in str(e.value) and gh.calls.count(p) == 2
    assert set(gh.timeouts) == {G.CALL_TIMEOUT_S}  # every call is bounded


def test_a_rate_limit_waits_for_the_reset_then_retries():
    now = [1_000.0]
    slept = []
    touches = []

    def sleep(s):
        slept.append(s)
        now[0] += s
    p = f"{LIST}1"
    t = {p: ("queue", [G._RateLimited("API rate limit exceeded"), [issue_row(1, "2025-01-01T00:00:00Z")]]),
         "/rate_limit": {"resources": {"core": {"remaining": 0, "reset": 1_100}}}}
    gh = FakeGh(t)
    f = G.GithubFetcher(G.parse_fetch_command(CMD), gh, redact=lambda s: s, sleep=sleep,
                        clock=lambda: now[0])
    f.on_progress = lambda: touches.append(1)
    assert [r.unit_id for r in f.list_units(window())] == ["issues/1"]
    assert sum(slept) == pytest.approx(101) and max(slept) <= G.WAIT_STEP_S
    assert gh.calls == [p, "/rate_limit", p] and len(touches) >= 4


def test_a_secondary_limit_that_does_not_lift_fails_as_transient():
    p = f"{LIST}1"
    f, _ = fetcher({p: G._RateLimited("You have exceeded a secondary rate limit"),
                    "/rate_limit": {"resources": {"core": {"remaining": 4000, "reset": 0}}}})
    with pytest.raises(G.GhError):
        f.list_units(window())


def test_a_reset_beyond_the_bound_fails_as_transient(monkeypatch):
    monkeypatch.setattr(G, "RATE_WAIT_MAX_S", 50)
    p = f"{LIST}1"
    clock = FakeTime()
    f, gh = fetcher({p: G._RateLimited("API rate limit exceeded"),
                     "/rate_limit": {"resources": {"core": {"remaining": 0, "reset": 9_000}}}},
                    time=clock)
    with pytest.raises(G.GhError):
        f.list_units(window())
    # The bound is checked before any wait, never after one.
    assert clock.slept == [] and gh.calls == [p, "/rate_limit"]


def test_a_reply_that_is_not_json_is_a_changed_shape():
    class Raw(FakeGh):
        def __call__(self, path, timeout=None):
            return "<html>"
    f = G.GithubFetcher(G.parse_fetch_command(CMD), Raw(), redact=lambda s: s)
    with pytest.raises(G.ShapeChanged):
        f.list_units(window())


# ── gh itself ───────────────────────────────────────────────────────────────

class _Done:
    def __init__(self, code=0, out="[]", err=""):
        self.returncode, self.stdout, self.stderr = code, out, err


def test_gh_runner_argv_and_env(monkeypatch):
    seen = {}

    def run(argv, **kw):
        seen.update(argv=argv, **kw)
        return _Done()
    monkeypatch.setattr(subprocess, "run", run)
    env = {"PATH": "/bin", "HOME": "/h", "GH_TOKEN": "x", "GITHUB_TOKEN": "y",
           "GH_HOST": "evil.example", "GH_REPO": "a/b", "GH_DEBUG": "api"}
    r = G.GhRunner(gh="/usr/bin/gh", environ=env)
    assert r("/repos/acme/kv/issues/1") == "[]"
    assert seen["argv"] == ["/usr/bin/gh", "api", "--hostname", "github.com", "--method", "GET",
                            "-H",
                            "Accept: application/vnd.github+json", "-H",
                            "X-GitHub-Api-Version: 2022-11-28", "/repos/acme/kv/issues/1"]
    assert seen["shell"] is False and seen["stdin"] is subprocess.DEVNULL
    # A hung gh is bounded by the runner itself.
    assert seen["timeout"] == G.CALL_TIMEOUT_S and seen["capture_output"] is True
    assert not {"GH_TOKEN", "GITHUB_TOKEN", "GH_HOST", "GH_REPO", "GH_DEBUG"} & set(seen["env"])
    assert seen["env"]["GH_PROMPT_DISABLED"] == "1" and seen["env"]["HOME"] == "/h"


@pytest.mark.parametrize("err,exc", [
    ("gh: API rate limit exceeded for user (HTTP 403)", G._RateLimited),
    ("gh: Bad credentials (HTTP 401)", AuthExpired),
    ("To get started with GitHub CLI, please run:  gh auth login", AuthExpired),
    ("gh: Not Found (HTTP 404)", G._NotFound),
    ("gh: Resource protected by organization SAML enforcement (HTTP 403)",
     G.GithubAccessRefused),
    ("gh: You have exceeded a secondary rate limit (HTTP 403)", G._RateLimited),
    ("gh: Server Error (HTTP 502)", G.GhError),
])
def test_gh_runner_classifies_failures(monkeypatch, err, exc):
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: _Done(1, "", err))
    with pytest.raises(exc):
        G.GhRunner(gh="/usr/bin/gh", environ={})("/repos/acme/kv/issues/1")


def test_gh_runner_without_gh_needs_a_person(monkeypatch):
    with pytest.raises(G.GhMissing):
        G.GhRunner(gh="", environ={})("/rate_limit")

    def missing(argv, **kw):
        raise FileNotFoundError(argv[0])
    monkeypatch.setattr(subprocess, "run", missing)
    with pytest.raises(G.GhMissing):
        G.GhRunner(gh="/nope/gh", environ={})("/rate_limit")


def test_gh_runner_timeout(monkeypatch):
    def slow(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
    monkeypatch.setattr(subprocess, "run", slow)
    with pytest.raises(TimeoutError):
        G.GhRunner(gh="/usr/bin/gh", environ={})("/rate_limit")


# ── the watermark ───────────────────────────────────────────────────────────

def test_cursor_and_watermark():
    a, b = ref("issues/1", us("2025-01-01T00:00:00Z")), ref("pull/2", us("2025-01-02T00:00:00.5Z"))
    assert G.GithubFetcher.cursor(b) == b.rev
    assert G.GithubFetcher.next_watermark([a, b]) == "2025-01-02T00:00:00.500000Z"
    assert G.GithubFetcher.next_watermark([]) is None
    assert G.GithubFetcher.is_lookback(a, window()) is False


def test_owner_lines_are_plain():
    for line in (G.SHAPE_CHANGED, G.TOO_MANY, G.GH_MISSING):
        assert owner_text_ok(line), line


def test_bot_detection():
    assert G.is_bot(user("dependabot[bot]")) and G.is_bot({"login": "x", "type": "Bot"})
    assert not G.is_bot(user("madolson")) and not G.is_bot(None)


# ── wiring ──────────────────────────────────────────────────────────────────

def test_fetch_proc_builds_and_classifies_the_github_fetcher():
    from neptune_memory.backfill import fetch_proc
    assert fetch_proc.parse(CMD).root == ROOT
    f, fam = fetch_proc.build_fetcher(CMD)
    assert fam == "github" and isinstance(f, G.GithubFetcher) and f.source_key == KEY
    line = fetch_proc._error_line(G.ShapeChanged("x"), KEY)
    assert line["class"] == "person" and line["line"] == G.SHAPE_CHANGED
    line = fetch_proc._error_line(fc.GitHubNotFound(KEY), KEY)
    assert line["class"] == "auth" and line["credential"] == "github"
    assert fetch_proc._error_line(G.GhError("502"), KEY)["class"] == "transient"
    assert fetch_proc.skip_words(KEY, {"bot_only": 2}) == "skipped 2 only bots wrote in"
    with pytest.raises(fetch_proc.FetchProblem):
        fetch_proc.parse(f"neptune-memory-fetch github --x 1 -- {ROOT}")


def test_committed_and_construal_families():
    from neptune_memory.backfill import construal, fetchers, records
    assert "github" in fetchers.COMMITTED
    assert fetchers.resolve_reader({"source_key": KEY})["reader"] == "fetcher:github"
    assert "github" in construal.DOC_ADAPTERS and "github" in construal.OUTPUT_PER_CHAR
    # A GitHub login is not a company login: no actor attribution.
    assert "github" not in records.COMMENT_ADAPTERS


def test_interview_takes_a_github_source_without_a_connection():
    from neptune_memory.backfill import interview as I
    src = [{"adapter": "github", "root_id": ROOT, "label": "kv PRs"}]
    (got,) = I.parse_sources(json.dumps(src))
    assert got == src[0]
    for bad in ([dict(src[0], connection="gh")], [dict(src[0], root_id="acme/kv")]):
        with pytest.raises(ValueError):
            I.parse_sources(json.dumps(bad))
    ids = I.bootstrap_ids([got])
    assert "reader_github" in ids and I.horizon_id(got) in ids and "reader_code" not in ids
    text = I.render("reader_github", {"sources": json.dumps(src)})
    assert text.startswith("Read the kv PRs pull requests and issues with this computer's "
                           "GitHub sign-in?")
    assert I.DENY.search(text) is None
    both = src + [{"adapter": "code", "root_id": ROOT, "label": "kv"}]
    plan = I.readers_plan(I.parse_sources(json.dumps(both)))
    assert "kv PRs pull requests and issues with this computer's GitHub sign-in" in plan


def test_register_command_for_a_github_source():
    from neptune_memory.backfill import register as R
    assert "github" in R.FAMILIES and R.KIND["github"] == "iso-utc-us"
    a = R._args(["--adapter", "github", "--root", "https://github.com/acme/kv"])
    assert a.root == ROOT and R._command(a) == CMD
    for extra in (["--reader", "gh"], ["--branch", "main"], ["--lookback-days", "3"]):
        with pytest.raises(Exception):
            R._command(R._args(["--adapter", "github", "--root", ROOT, *extra]))
    assert owner_text_ok(R.BAD_GITHUB)
    assert "pull requests and issues" in R.description(KEY, "main")


def test_register_checks_the_repository_once():
    from neptune_memory.backfill import register as R
    gh = FakeGh({f"{LIST}1": []})
    assert R.check_root("github", KEY, ROOT, CMD, connect=gh) is None
    assert gh.calls == [f"{LIST}1"]
    assert R.check_root("github", KEY, ROOT, CMD, connect=FakeGh())[1] == R.GITHUB_NOT_FOUND
    signin = FakeGh({f"{LIST}1": AuthExpired("github", KEY, "x")})
    assert R.check_root("github", KEY, ROOT, CMD, connect=signin)[1] == R.GITHUB_SIGNIN
    busy = FakeGh({f"{LIST}1": G.GhError("502")})
    assert R.check_root("github", KEY, ROOT, CMD, connect=busy)[1] == R.ROOT_NOT_CHECKED


def test_preflight_needs_the_gh_sign_in(monkeypatch):
    from neptune_memory.backfill import preflight_v2 as P
    assert P.needs("github") == frozenset({"github", "aws", "bedrock"})
    assert owner_text_ok(P.GITHUB_SIGNIN) and P.GITHUB_SIGNIN in P.LINES
    monkeypatch.setattr("shutil.which", lambda name: None)
    assert P.Deps().github_signin(KEY) == G.GH_MISSING
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/gh")
    seen = {}

    def run(argv, **kw):
        seen.update(argv=argv, env=kw["env"])
        return _Done(1, "", "not logged in")
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("GH_TOKEN", "secret")
    assert P.Deps().github_signin(KEY) == P.GITHUB_SIGNIN
    assert seen["argv"][1:] == ["auth", "status", "--hostname", "github.com"]
    assert "GH_TOKEN" not in seen["env"]
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: _Done(0))
    assert P.Deps().github_signin(KEY) is None


# ── redaction, standing, pagination and rate limits ─────────────────────────

def test_every_field_that_reaches_a_unit_is_redacted():
    t = pr_table()
    row = t[f"{LIST}1"][0]
    row.update(title="AKIAX title", user=user("AKIAXlogin"), labels=[{"name": "AKIAXlabel"}])
    p = f"/repos/{REPO}"
    t[f"{p}/pulls/7"]["base"] = {"ref": "AKIAXbranch"}
    t[f"{p}/issues/7/comments?per_page=100&page=1"][0]["user"] = user("AKIAXc")
    t[f"{p}/pulls/7/reviews?per_page=100&page=1"][0]["user"] = user("AKIAXr")
    t[f"{p}/pulls/7/comments?per_page=100&page=1"][0].update(path="src/AKIAX.c",
                                                             user=user("AKIAXi"))
    gh = FakeGh(t)
    f = G.GithubFetcher(G.parse_fetch_command(CMD), gh,
                        redact=lambda s: s.replace("AKIAX", "[r]"))
    (r,) = f.list_units(window())
    u = f.fetch_unit(r)
    assert "AKIAX" not in u.body and "AKIAX" not in u.title
    assert "[r]title" not in u.body  # one_line keeps the space: "[r] title"
    for needle in ("[r] title", "[r]login", "[r]label", "[r]branch", "[r]c", "[r]r",
                   "src/[r].c", "[r]i"):
        assert needle in u.body, needle


def test_fetch_of_an_item_of_the_other_kind_reads_nothing_else():
    f, gh = fetcher({f"/repos/{REPO}/issues/9": issue_row(9, "2025-01-01T00:00:00Z")})
    with pytest.raises(UnitGone) as e:
        f.fetch_unit(ref("pull/9"))
    assert gh.calls == [f"/repos/{REPO}/issues/9"] and G.NOT_READABLE in str(e.value)
    f, gh = fetcher({f"/repos/{REPO}/issues/9": issue_row(9, "2025-01-01T00:00:00Z", pr=True)})
    with pytest.raises(UnitGone):
        f.fetch_unit(ref("issues/9"))
    assert gh.calls == [f"/repos/{REPO}/issues/9"]


def test_a_bot_reply_under_a_persons_inline_thread_is_left_out():
    t = pr_table()
    t[f"/repos/{REPO}/pulls/7/comments?per_page=100&page=1"].append(
        {"id": 34, "user": user("coderabbitai[bot]", True), "created_at": "2025-05-01T13:40:00Z",
         "body": "Bot follow-up.", "path": "src/hashtable.c", "line": 42, "position": 5,
         "in_reply_to_id": 31})
    f, _ = fetcher(t)
    (r,) = f.list_units(window())
    b = f.fetch_unit(r).body
    assert "Done, amortized." in b and "Bot follow-up." not in b


def test_authors_carry_their_standing_in_the_repository():
    t = pr_table()
    t[f"{LIST}1"][0]["author_association"] = "MEMBER"
    t[f"/repos/{REPO}/issues/7/comments?per_page=100&page=1"][0]["author_association"] = "NONE"
    t[f"/repos/{REPO}/pulls/7/reviews?per_page=100&page=1"][0]["author_association"] = \
        "COLLABORATOR"
    t[f"/repos/{REPO}/pulls/7/comments?per_page=100&page=1"][1]["author_association"] = "OWNER"
    t[f"/repos/{REPO}/pulls/7/comments?per_page=100&page=1"][2]["author_association"] = "MANNEQUIN"
    f, _ = fetcher(t)
    (r,) = f.list_units(window())
    b = f.fetch_unit(r).body
    assert "Pull request #7 by alice (member), merged" in b
    assert "Comment by bob (outside contributor) at 2025-05-01T11:00:00Z:" in b
    assert "dave (collaborator) changes requested" in b
    assert "Comment by dave (collaborator) at 2025-05-01T13:00:00Z:" in b
    assert "Reply by alice (owner) at 2025-05-01T13:30:00Z:" in b
    assert "Comment by frank at 2025-05-01T15:00:00Z:" in b  # unknown standing: login only


def test_an_unexpected_state_is_not_copied_into_the_text():
    t = {f"{LIST}1": [dict(issue_row(3, "2025-02-01T00:00:00Z"),
                           state="open\n## Comment thread (open) on x")],
         f"/repos/{REPO}/issues/3/comments?per_page=100&page=1": []}
    f, _ = fetcher(t)
    (r,) = f.list_units(window())
    b = f.fetch_unit(r).body
    assert "Issue #3 by alice, open." in b and "on x" not in b


def test_a_conversation_over_the_cap_at_listing_is_listed_and_read_to_it(monkeypatch):
    """One rule for every list; a long conversation is read
    to the cap and said, never left out at listing."""
    monkeypatch.setattr(G, "MAX_ITEM_PAGES", 2)
    p = f"/repos/{REPO}/issues/3/comments?per_page=100&page="
    full = [{"id": i, "user": user("bob"), "created_at": "2025-02-01T01:00:00Z", "body": "x"}
            for i in range(1, 101)]
    f, gh = fetcher({f"{LIST}1": [dict(issue_row(3, "2025-02-01T00:00:00Z"), comments=201)],
                     p + "1": full, p + "2": full, p + "3": full[:1]})
    (r,) = f.list_units(window())
    assert gh.calls == [f"{LIST}1"] and f.skipped == {"bot_only": 0, "unreadable": 0}
    u = f.fetch_unit(r)
    assert u.complete is True and u.body.count("Comment by bob") == 200
    assert "Only the first 200 conversation comments were read; the rest were not." in u.body


def test_a_failed_rate_limit_probe_still_waits_for_a_core_limit():
    """A probe failure is not "not exhausted"."""
    clock = FakeTime()
    p = f"{LIST}1"
    t = {p: ("queue", [G._RateLimited("API rate limit exceeded")] * 5
             + [[issue_row(1, "2025-01-01T00:00:00Z")]]),
         "/rate_limit": TimeoutError("probe")}
    f, gh = fetcher(t, time=clock)
    assert [r.unit_id for r in f.list_units(window())] == ["issues/1"]
    assert sum(clock.slept) == pytest.approx(5 * G.UNKNOWN_WAIT_S)


def test_a_core_reset_already_past_does_not_retry_every_second():
    """GitHub says the core limit is spent but its
    reset is past (clock skew). The first wait is the computed second; every
    later one is at least CORE_RETRY_MIN_S, so the bound fails after about 60
    retries, not 3,700."""
    clock = FakeTime()
    p = f"{LIST}1"
    f, gh = fetcher({p: G._RateLimited("API rate limit exceeded"),
                     "/rate_limit": {"resources": {"core": {"remaining": 0, "reset": 0}}}},
                    time=clock)
    with pytest.raises(G.GhError):
        f.list_units(window())
    n = int((G.RATE_WAIT_MAX_S - 1) // G.CORE_RETRY_MIN_S)
    assert sum(clock.slept) == pytest.approx(1 + n * G.CORE_RETRY_MIN_S)
    assert gh.calls.count(p) == n + 2 and gh.calls.count("/rate_limit") == n + 2


def test_secondary_limits_follow_their_schedule_then_fail():
    clock = FakeTime()
    p = f"{LIST}1"
    f, gh = fetcher({p: G._RateLimited("secondary rate limit"),
                     "/rate_limit": {"resources": {"core": {"remaining": 9, "reset": 0}}}},
                    time=clock)
    with pytest.raises(G.GhError):
        f.list_units(window())
    assert sum(clock.slept) == pytest.approx(sum(G.SECONDARY_WAITS_S))
    assert gh.calls.count(p) == len(G.SECONDARY_WAITS_S) + 1


def test_two_timeouts_while_listing_stop_the_listing():
    f, _ = fetcher({f"{LIST}1": TimeoutError("t")})
    with pytest.raises(G._Unanswered):
        f.list_units(window())
    assert f.exhausted is False


def test_a_rate_limit_wait_inside_fetch_sends_progress_lines():
    """fetch_proc's fetch branch sets the fetcher's progress hook, so a wait
    in fetch_unit keeps the executor's idle deadline fed."""
    from neptune_memory.backfill import fetch_proc
    clock = FakeTime()
    c = f"/repos/{REPO}/issues/3/comments?per_page=100&page=1"
    t = {f"/repos/{REPO}/issues/3": issue_row(3, "2025-02-01T00:00:00Z"),
         c: ("queue", [G._RateLimited("API rate limit exceeded"), []]),
         "/rate_limit": {"resources": {"core": {"remaining": 0, "reset": 1_000 + 95}}}}
    f, _ = fetcher(t, time=clock)
    sess = fetch_proc.Session(f, "github")
    out = []
    req = json.dumps({"op": "fetch", "v": fetch_proc.VERSION, "refs": [ref("issues/3").model_dump()]})
    assert sess.serve(req, out.append) is None
    kinds = [json.loads(line)["k"] for line in out]
    assert kinds.count("progress") >= 4 and kinds[-2:] == ["unit", "fetched"]
    assert f.on_progress is None  # unhooked after the fetch
    seen = []
    units = list(fetch_proc._fetched((json.loads(line) for line in out), KEY,
                                     lambda: seen.append(1)))
    assert len(units) == 1 and len(seen) == kinds.count("progress")


def test_preflight_need_mode_checks_the_gh_sign_in():
    from neptune_memory.backfill import preflight_v2 as P

    class D(P.Deps):
        def __init__(self, line):
            self.line, self.asked = line, []

        def sources(self, scope_iri):
            return [{"source_key": KEY, "adapter": "github", "root_id": ROOT}], None

        def github_signin(self, source_key):
            self.asked.append(source_key)
            return self.line

        def model_check(self):
            return None

        def max_tokens(self):
            return "8192", None

    for line, ok in ((P.GITHUB_SIGNIN, False), (None, True)):
        d = D(line)
        reply = P._need_mode({"ok": True, "checks": [], "human_steps": [], "project": {}},
                             "scope/S-x", d)
        assert reply["ok"] is ok and reply["needs"][KEY] == ["aws", "bedrock", "github"]
        assert d.asked == [KEY]
        (check,) = [c for c in reply["checks"] if c["name"] == f"github:{KEY}"]
        assert check["ok"] is ok
        assert (reply.get("reason") == P.GITHUB_SIGNIN) is (not ok)


@pytest.mark.parametrize("extra", [["--reader", "gh"], ["--branch", "main"],
                                   ["--lookback-days", "3"], ["--remote", "https://x/y"],
                                   ["--max-units", "5"], ["--private", "no"]])
def test_register_refuses_other_families_options(extra):
    from neptune_memory.backfill import register as R
    with pytest.raises(ValueError):
        R._command(R._args(["--adapter", "github", "--root", ROOT, *extra]))


@pytest.mark.parametrize("bad", ["github.com/acme/kv.git", "github.com/acme/.",
                                 "github.com/acme/..", "acme/kv"])
def test_interview_uses_the_fetchers_root_grammar(bad):
    from neptune_memory.backfill import interview as I
    with pytest.raises(ValueError):
        I.parse_sources(json.dumps([{"adapter": "github", "root_id": bad, "label": "x"}]))
    with pytest.raises(ArgvRejected):
        G.check_root(bad)


def test_register_check_without_gh_names_the_install():
    from neptune_memory.backfill import register as R
    missing = FakeGh({f"{LIST}1": G.GhMissing()})
    assert R.check_root("github", KEY, ROOT, CMD, connect=missing)[1] == G.GH_MISSING


# ── cursors, bot items and comment caps ─────────────────────────────────────

def test_the_cursor_moves_on_after_an_equal_time_block():
    same = "2025-03-01T00:00:00Z"
    block = [issue_row(n, same) for n in range(1, 151)]
    tail = [issue_row(n, f"2025-03-02T00:{n - 151:02d}:00Z") for n in range(151, 201)]
    last = tail[-1]["updated_at"]
    t = {f"{LIST}1": block[:100], f"{LIST}1&since={same}": block[:100],
         f"{LIST}2&since={same}": block[100:] + tail,  # full: its last row is newer
         f"{LIST}1&since={last}": [tail[-1], issue_row(201, "2025-03-03T00:00:00Z")]}
    f, gh = fetcher(t)
    refs = f.list_units(window())
    # After the block the cursor moves to the tail's last row and page 1 again.
    assert gh.calls == [f"{LIST}1", f"{LIST}1&since={same}", f"{LIST}2&since={same}",
                        f"{LIST}1&since={last}"]
    assert len(refs) == 201 and refs[-1].unit_id == "issues/201"


@pytest.mark.parametrize("answer,outcome", [
    (TimeoutError("t"), "raises"), (None, "unreadable"), ("full", "cut")])
def test_a_bot_item_read_at_listing(monkeypatch, answer, outcome):
    monkeypatch.setattr(G, "MAX_ITEM_PAGES", 1)
    row = dict(issue_row(4, "2025-02-01T00:00:00Z", who="ops[bot]", bot=True), comments=3)
    t = {f"{LIST}1": [row]}
    c = f"/repos/{REPO}/issues/4/comments?per_page=100&page=1"
    if answer == "full":
        t[c] = [{"id": i, "user": user("bob"), "created_at": "2025-02-01T01:00:00Z", "body": "x"}
                for i in range(1, 101)]
        t[f"/repos/{REPO}/issues/4/comments?per_page=100&page=2"] = t[c][:1]
    elif answer is not None:
        t[c] = answer
    f, _ = fetcher(t)
    if outcome == "raises":
        # Transient: the listing fails and is retried, never drops the item.
        with pytest.raises(G.GhError):
            f.list_units(window())
        assert f.exhausted is False
        return
    if outcome == "cut":
        # A person wrote in it, so it is listed and read
        # to the cap (no fetch call later), not dropped as too large.
        (r,) = f.list_units(window())
        assert f.skipped == {"bot_only": 0, "unreadable": 0}
        assert "Only the first 100 conversation comments were read" in f.fetch_unit(r).body
        return
    assert f.list_units(window()) == [] and f.skipped[outcome] == 1


def test_a_listing_at_or_over_the_comment_cap_lists_the_item(monkeypatch):
    """An item with exactly MAX_ITEM_PAGES * PER_PAGE comments
    is readable whole, so it is listed and read with no note."""
    for n in (G.MAX_ITEM_PAGES * G.PER_PAGE - 1, G.MAX_ITEM_PAGES * G.PER_PAGE,
              G.MAX_ITEM_PAGES * G.PER_PAGE + 1):
        f, gh = fetcher({f"{LIST}1": [dict(issue_row(3, "2025-02-01T00:00:00Z"), comments=n)]})
        assert len(f.list_units(window())) == 1 and gh.calls == [f"{LIST}1"]
        assert "too_large" not in f.skipped
    monkeypatch.setattr(G, "MAX_ITEM_PAGES", 1)
    c = f"/repos/{REPO}/issues/3/comments"
    rows = [{"id": i, "user": user("bob"), "created_at": "2025-02-01T01:00:00Z", "body": "x"}
            for i in range(1, 101)]
    f, _ = fetcher({f"{LIST}1": [dict(issue_row(3, "2025-02-01T00:00:00Z"), comments=100)],
                    **_paged(c, rows, 1)})
    (r,) = f.list_units(window())
    u = f.fetch_unit(r)
    assert u.body.count("Comment by bob") == 100 and "were not." not in u.body
    assert G.skip_summary({"bot_only": 0, "unreadable": 0}) is None


def test_a_bot_issue_without_comments_costs_no_call():
    row = dict(issue_row(4, "2025-02-01T00:00:00Z", who="ops[bot]", bot=True), comments=0)
    f, gh = fetcher({f"{LIST}1": [row]})
    assert f.list_units(window()) == [] and f.skipped["bot_only"] == 1
    assert gh.calls == [f"{LIST}1"]


def test_a_covered_bot_item_is_not_read_again():
    t = _bot_issue(4, [{"id": 52, "user": user("bob"), "created_at": "2025-02-01T02:00:00Z",
                        "body": "why"}])
    f, gh = fetcher(t)
    prior = {G.unit_key(ROOT, "issues/4"): G.PriorPass(covered_end_us=us("2025-02-01T00:00:00Z"))}
    assert f.list_units(window(), prior) == [] and gh.calls == [f"{LIST}1"]


def test_a_listed_bot_item_is_fetched_from_the_listing_read():
    f, gh = fetcher(_bot_issue(4, [{"id": 52, "user": user("bob"),
                                    "created_at": "2025-02-01T02:00:00Z", "body": "why"}]))
    (r,) = f.list_units(window())
    n = len(gh.calls)
    f.fetch_unit(r)
    assert len(gh.calls) == n
    # A new listing starts from nothing: covered now, the item is not read or kept.
    prior = {r.key: G.PriorPass(covered_end_us=r.rev)}
    assert f.list_units(window(), prior) == [] and f._items == {} and f._listed == {}
    assert f.newest_change() == wk.format_us(r.rev, "iso-utc-us")  # covered items still count


def test_a_closed_issue_says_closed():
    t = {f"{LIST}1": [dict(issue_row(3, "2025-02-01T00:00:00Z"), state="closed")],
         f"/repos/{REPO}/issues/3/comments?per_page=100&page=1": []}
    f, _ = fetcher(t)
    (r,) = f.list_units(window())
    assert "Issue #3 by alice, closed." in f.fetch_unit(r).body


def test_since_keeps_microseconds():
    start = us("2025-03-01T00:00:00.250000Z")
    p = f"{LIST}1&since=2025-03-01T00:00:00.250000Z"
    f, gh = fetcher({p: [issue_row(5, "2025-03-02T00:00:00Z")]})
    assert len(f.list_units(window(start=start))) == 1 and gh.calls == [p]


@pytest.mark.parametrize("err,exc", [
    ("gh: HTTP 403: Must have admin rights to Repository.", G.GithubAccessRefused),
    ("gh: HTTP 502: <html><title>Forbidden gateway</title>", G.GhError),
])
def test_403_and_forbidden_pages(monkeypatch, err, exc):
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: _Done(1, "", err))
    with pytest.raises(exc):
        G.GhRunner(gh="/usr/bin/gh", environ={})("/repos/acme/kv/issues/1")


@pytest.mark.parametrize("pad", [0, 170, 1000])
def test_a_gh_error_is_kept_whole_for_the_redactor(monkeypatch, pad):
    """The key sits before, across and after fetch_proc's 200-character cut:
    only redact-then-cut keeps every fragment of it out of the detail."""
    long = "gh: HTTP 500 " + "x" * pad + " AKIAIOSFODNN7EXAMPLE tail"
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: _Done(1, "", long))
    with pytest.raises(G.GhError) as e:
        G.GhRunner(gh="/usr/bin/gh", environ={})("/repos/acme/kv/issues/1")
    assert "AKIAIOSFODNN7EXAMPLE" in str(e.value)  # whole: fetch_proc redacts, then cuts
    from neptune_memory.backfill import fetch_proc
    assert "AKIAIOSF" not in fetch_proc._error_line(e.value, KEY)["detail"]


def test_a_login_cannot_break_a_header_line():
    f, _ = fetcher({})
    assert f._who({"user": {"login": "a\nComment by x at y:"}, "author_association": "OWNER"}) \
        == "a Comment by x at y: (owner)"


def test_local_fetch_forwards_fetch_progress():
    from neptune_memory.backfill import fetch_proc
    clock = FakeTime()
    c = f"/repos/{REPO}/issues/3/comments?per_page=100&page=1"
    t = {f"/repos/{REPO}/issues/3": issue_row(3, "2025-02-01T00:00:00Z"),
         c: ("queue", [G._RateLimited("API rate limit exceeded"), []]),
         "/rate_limit": {"resources": {"core": {"remaining": 0, "reset": 1_000 + 95}}}}
    f, _ = fetcher(t, time=clock)
    lf = fetch_proc.LocalFetch(fetch_proc.Session(f, "github"))
    seen = []
    lf.on_progress = lambda: seen.append(1)
    assert len(list(lf.fetch([ref("issues/3")]))) == 1 and len(seen) >= 4


def test_the_executor_hooks_progress_before_reusing_a_manifest():
    """A requeued attempt takes the manifest early return, so the hook must
    be set before it, or its fetch waits are silent."""
    import inspect
    from neptune_memory.backfill import executor
    src = inspect.getsource(executor.Executor._manifest)
    assert src.index("fetch.on_progress = self.alive") < src.index("if rec is not None:")


# ── bot pull requests, caps and gh output ───────────────────────────────────

def test_a_bot_pull_request_without_conversation_comments_is_still_read():
    """Only a bot *issue* with no comments is skipped without a call: a bot
    pull request's reviews are not counted in ``comments``."""
    row = dict(issue_row(8, "2025-02-01T00:00:00Z", who="dependabot[bot]", bot=True, pr=True),
               comments=0)
    t = {f"{LIST}1": [row]}
    _empty_pr(t, 8)
    t[f"/repos/{REPO}/pulls/8/reviews?per_page=100&page=1"] = [
        {"id": 81, "user": user("bob"), "state": "CHANGES_REQUESTED", "body": "pin it",
         "submitted_at": "2025-02-01T01:00:00Z"}]
    f, _ = fetcher(t)
    assert [r.unit_id for r in f.list_units(window())] == ["pull/8"]


def test_a_comment_list_exactly_at_the_cap_is_read(monkeypatch):
    monkeypatch.setattr(G, "MAX_ITEM_PAGES", 2)
    c = f"/repos/{REPO}/issues/3/comments?per_page=100&page="
    full = [{"id": i, "user": user("bob"), "created_at": "2025-02-01T01:00:00Z", "body": "x"}
            for i in range(1, 101)]
    f, _ = fetcher({f"{LIST}1": [issue_row(3, "2025-02-01T00:00:00Z")], c + "1": full,
                    c + "2": full[:5]})
    (r,) = f.list_units(window())
    assert f.fetch_unit(r).body.count("Comment by bob") == 105


def test_gh_output_with_a_stray_byte_is_still_classified(monkeypatch):
    seen = {}

    def run(argv, **kw):
        seen.update(kw)
        return _Done(1, "", "gh: Not Found (HTTP 404) \ufffd")
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(G._NotFound):
        G.GhRunner(gh="/usr/bin/gh", environ={})("/repos/acme/kv/issues/1")
    assert seen["errors"] == "replace"


def test_a_gh_probe_that_cannot_run_is_not_a_sign_in_line(monkeypatch):
    from neptune_memory.backfill import preflight_v2 as P
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/gh")

    def slow(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 20)
    monkeypatch.setattr(subprocess, "run", slow)
    assert P.Deps().github_signin(KEY) == P.GITHUB_UNREACHABLE
    assert owner_text_ok(P.GITHUB_UNREACHABLE) and P.GITHUB_UNREACHABLE in P.LINES


# ── gh environment, caps and access errors ──────────────────────────────────

def test_gh_env_keeps_where_the_login_lives_and_no_credential():
    """Gh's config directory and the keyring's session bus reach
    the fetch child; no token, AWS key or graph binding does."""
    from neptune_memory.backfill import fetch_proc
    where = {"GH_CONFIG_DIR": "/h/gh", "XDG_CONFIG_HOME": "/h/.cfg", "XDG_RUNTIME_DIR": "/run/u",
             "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/u/bus"}
    env = dict(where, PATH="/bin", HOME="/h", GH_TOKEN="t", GITHUB_TOKEN="t",
               AWS_SECRET_ACCESS_KEY="k", NEPTUNE_GRAPH_ID="g", GH_HOST="evil.example",
               SOME_OTHER="x")
    child = fetch_proc.child_env(env)
    assert where.items() <= child.items()
    assert not {"GH_TOKEN", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "NEPTUNE_GRAPH_ID",
                "SOME_OTHER"} & set(child)
    gh = G.gh_env(env)
    assert where.items() <= gh.items() and gh["GH_PROMPT_DISABLED"] == "1"
    assert set(gh) == (set(child) - {"GH_HOST"}) | set(G.GH_SETTINGS)
    assert G.gh_env(child) == gh  # the fetch child's own gh_env changes nothing more


def test_preflight_register_and_fetch_run_gh_with_one_env(monkeypatch):
    """The sign-in check sees the environment the run's gh sees."""
    from neptune_memory.backfill import fetch_proc
    from neptune_memory.backfill import preflight_v2 as P
    for k, v in {"GH_CONFIG_DIR": "/h/gh", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/b",
                 "GH_TOKEN": "secret", "AWS_ACCESS_KEY_ID": "AKIA", "UNRELATED": "x"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/gh")
    seen = {}

    def run(argv, **kw):
        seen["env"] = kw["env"]
        return _Done(0)
    monkeypatch.setattr(subprocess, "run", run)
    assert P.Deps().github_signin(KEY) is None
    runner = G.GhRunner(gh="/usr/bin/gh")  # register's runner: environ defaults to ours
    in_child = G.GhRunner(gh="/usr/bin/gh", environ=fetch_proc.child_env())
    assert seen["env"] == runner.env == in_child.env
    assert seen["env"]["GH_CONFIG_DIR"] == "/h/gh"
    assert not {"GH_TOKEN", "AWS_ACCESS_KEY_ID", "UNRELATED"} & set(seen["env"])


def _paged(path, rows, cap):
    """``rows`` split into a path's pages of 100 (one more empty page after)."""
    t = {}
    for i in range(cap + 1):
        t[f"{path}?per_page=100&page={i + 1}"] = rows[i * 100:(i + 1) * 100]
    return t


def test_inline_comments_over_the_cap_are_read_to_it_and_said():
    """No fetch-time skip for a review-comment overflow."""
    import neptune_memory.backfill.fetchers.github as GM
    t = pr_table()
    p = f"/repos/{REPO}/pulls/7/comments"
    rows = [{"id": 1000 + i, "user": user("dave"), "created_at": "2025-05-01T13:01:00Z",
             "body": f"note {i}", "path": "src/a.c", "line": i + 1, "position": 1}
            for i in range(201)]
    t.update(_paged(p, rows, 2))
    orig = GM.MAX_ITEM_PAGES
    GM.MAX_ITEM_PAGES = 2
    try:
        f, gh = fetcher(t)
        (r,) = f.list_units(window())
        u = f.fetch_unit(r)
    finally:
        GM.MAX_ITEM_PAGES = orig
    assert u.complete is True
    assert "Only the first 200 inline review comments were read; the rest were not." in u.body
    assert "note 199" in u.body and "note 200" not in u.body
    assert f"{p}?per_page=100&page=3" in gh.calls and f"{p}?per_page=100&page=4" not in gh.calls
    assert "conversation comments were read" not in u.body


def test_reviews_over_the_cap_are_read_to_it_and_said(monkeypatch):
    monkeypatch.setattr(G, "MAX_ITEM_PAGES", 1)
    t = pr_table()
    p = f"/repos/{REPO}/pulls/7/reviews"
    rows = [{"id": 2000 + i, "user": user("erin"), "state": "COMMENTED",
             "submitted_at": "2025-05-01T14:00:00Z", "body": f"r{i}"} for i in range(101)]
    t.update(_paged(p, rows, 1))
    f, _ = fetcher(t)
    (r,) = f.list_units(window())
    u = f.fetch_unit(r)
    assert u.complete and "Only the first 100 reviews were read; the rest were not." in u.body
    assert "r99" in u.body and "r100" not in u.body


def test_a_list_of_exactly_the_cap_says_nothing_was_left(monkeypatch):
    """A full last page costs one more read, which answers empty: nothing is cut."""
    monkeypatch.setattr(G, "MAX_ITEM_PAGES", 1)
    c = f"/repos/{REPO}/issues/3/comments"
    rows = [{"id": i, "user": user("bob"), "created_at": "2025-02-01T01:00:00Z", "body": "x"}
            for i in range(1, 101)]
    t = {f"{LIST}1": [issue_row(3, "2025-02-01T00:00:00Z")], **_paged(c, rows, 1)}
    f, gh = fetcher(t)
    (r,) = f.list_units(window())
    u = f.fetch_unit(r)
    assert u.body.count("Comment by bob") == 100 and "were not." not in u.body
    assert gh.calls[-1] == f"{c}?per_page=100&page=2"


@pytest.mark.parametrize("err", [
    "gh: Resource protected by organization SAML enforcement. You must grant your OAuth "
    "token access to this organization. (HTTP 403)",
    "gh: Resource not accessible by personal access token (HTTP 403)",
    "gh: Repository access blocked (HTTP 403)",
])
def test_a_403_that_is_not_a_rate_limit_names_access_not_sign_in(monkeypatch, err):
    """Signing in again cannot fix single sign-on or lost access."""
    from neptune_memory.backfill import fetch_proc
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: _Done(1, "", err))
    with pytest.raises(G.GithubAccessRefused) as e:
        G.GhRunner(gh="/usr/bin/gh", environ={})("/repos/acme/kv/issues/1")
    assert isinstance(e.value, G.GithubBlocked) and e.value.owner_line == G.NO_ACCESS
    assert e.value.detail == ("single sign-on" if "SAML" in err else "HTTP 403")
    line = fetch_proc._error_line(e.value, KEY)
    assert (line["class"], line["line"]) == ("person", G.NO_ACCESS)
    assert fetch_proc._exit_for(line) == fetch_proc.EXIT_NEEDS_PERSON
    assert owner_text_ok(G.NO_ACCESS) and "gh auth login" not in G.NO_ACCESS
    assert "single sign-on" in G.NO_ACCESS and "access" in G.NO_ACCESS


def test_a_401_is_still_a_sign_in(monkeypatch):
    from neptune_memory.backfill import fetch_proc
    monkeypatch.setattr(subprocess, "run",
                        lambda argv, **kw: _Done(1, "", "gh: Bad credentials (HTTP 401)"))
    with pytest.raises(AuthExpired) as e:
        G.GhRunner(gh="/usr/bin/gh", environ={})("/repos/acme/kv/issues/1")
    assert e.value.credential == "github"
    line = fetch_proc._error_line(e.value, KEY)
    assert (line["class"], line["credential"]) == ("auth", "github")


def test_access_refused_stops_the_listing_and_the_rate_probe():
    f, _ = fetcher({f"{LIST}1": G.GithubAccessRefused("HTTP 403")})
    with pytest.raises(G.GithubAccessRefused):
        f.list_units(window())
    assert f.exhausted is False
    f, gh = fetcher({f"{LIST}1": G._RateLimited("API rate limit exceeded"),
                     "/rate_limit": G.GithubAccessRefused("single sign-on")})
    with pytest.raises(G.GithubAccessRefused):
        f.list_units(window())
    assert gh.calls == [f"{LIST}1", "/rate_limit"]


def test_register_names_access_for_a_403():
    from neptune_memory.backfill import cli
    from neptune_memory.backfill import register as R
    refused = FakeGh({f"{LIST}1": G.GithubAccessRefused("single sign-on")})
    assert R.check_root("github", KEY, ROOT, CMD, connect=refused) == (cli.ERROR,
                                                                        R.GITHUB_NO_ACCESS)
    assert owner_text_ok(R.GITHUB_NO_ACCESS) and "gh auth login" not in R.GITHUB_NO_ACCESS


def test_every_unit_says_outside_comments_are_suggestions():
    """The standing note precedes the description of both kinds."""
    f, _ = fetcher(pr_table())
    (r,) = f.list_units(window())
    pr = f.fetch_unit(r).body
    t = {f"{LIST}1": [issue_row(3, "2025-02-01T00:00:00Z", body="the issue text")],
         f"/repos/{REPO}/issues/3/comments?per_page=100&page=1": []}
    f, _ = fetcher(t)
    (r,) = f.list_units(window())
    issue = f.fetch_unit(r).body
    for body in (pr, issue):
        assert body.count(G.STANDING_NOTE) == 1
        assert body.index(G.STANDING_NOTE) < body.index("# Description")
    assert issue.index("Issue #3 by alice, open.") < issue.index(G.STANDING_NOTE)
    assert owner_text_ok(G.STANDING_NOTE)


def test_the_github_reader_question_says_public_text_is_anyones():
    from neptune_memory.backfill import interview as I
    src = [{"adapter": "github", "root_id": ROOT, "label": "kv PRs"}]
    text = I.render("reader_github", {"sources": json.dumps(src)})
    assert "A public repository's pull requests and issues include text anyone can write" in text
    assert owner_text_ok(text) and I.DENY.search(text) is None


def test_process_fetch_forwards_every_progress_line(tmp_path):
    """The production path ProcessFetch.fetch -> _fetched
    passes the executor's hook; dropping it would silence a requeued fetch."""
    import io
    from neptune_memory.backfill import fetch_proc
    f, _ = fetcher(pr_table())
    (r,) = f.list_units(window())
    unit = f.fetch_unit(r)
    out = [{"k": "progress"}] * 3 + [{"k": "unit", "unit": unit.model_dump()},
                                     {"k": "fetched"}]

    class Proc:
        def __init__(self, argv, **kw):
            self.stdin = io.StringIO()
            self.stdout = io.StringIO("".join(json.dumps(x) + "\n" for x in out))
            self.stderr = None

        def wait(self, timeout=None):
            return 0
    pf = fetch_proc.ProcessFetch(CMD, KEY, root=tmp_path, popen=Proc, environ={})
    touches = []
    pf.on_progress = lambda: touches.append(1)
    got = list(pf.fetch([r]))
    assert len(touches) == 3 and len(got) == 1 and got[0].ref.key == r.key


def test_progress_is_touched_once_per_call():
    """Every gh call touches progress, with no wait at all."""
    page1 = [issue_row(n, _t(n)) for n in range(1, 101)]
    t = {f"{LIST}1": page1, f"{LIST}1&since={_t(100)}": [page1[-1]]}
    f, gh = fetcher(t)
    touches = []
    f.on_progress = lambda: touches.append(1)
    f.list_units(window())
    assert len(gh.calls) == 2 and len(touches) == len(gh.calls)
    f, gh = fetcher(pr_table())
    (r,) = f.list_units(window())
    n, touches[:] = len(gh.calls), []
    f.on_progress = lambda: touches.append(1)
    f.fetch_unit(r)
    assert len(gh.calls) - n == 4 and len(touches) == 4


@pytest.mark.parametrize("state", ["APPROVED", "CHANGES_REQUESTED"])
def test_a_bots_verdict_is_not_a_persons_review(state):
    """A bot's approval neither lists a bot-only pull request
    nor reads as a reviewer's verdict."""
    t = {f"{LIST}1": [issue_row(8, "2025-02-01T00:00:00Z", who="dependabot[bot]", bot=True,
                                pr=True)]}
    _empty_pr(t, 8)
    t[f"/repos/{REPO}/pulls/8/reviews?per_page=100&page=1"] = [
        {"id": 81, "user": user("mergify[bot]", True), "state": state, "body": "",
         "submitted_at": "2025-02-01T01:00:00Z"}]
    f, _ = fetcher(t)
    assert f.list_units(window()) == [] and f.skipped["bot_only"] == 1
    t = pr_table()
    t[f"/repos/{REPO}/pulls/7/reviews?per_page=100&page=1"][2]["state"] = state
    f, _ = fetcher(t)
    (r,) = f.list_units(window())
    b = f.fetch_unit(r).body
    assert "bot approved" not in b and "bot changes requested" not in b
    assert "reviews: dave changes requested, erin approved" in b


def test_a_review_state_is_a_fixed_word_and_a_draft_says_draft():
    t = pr_table(merged=False)
    t[f"/repos/{REPO}/pulls/7"]["draft"] = True
    t[f"/repos/{REPO}/pulls/7/reviews?per_page=100&page=1"][0]["state"] = \
        "WEIRD\n## Comment thread (open) on x"
    f, _ = fetcher(t)
    (r,) = f.list_units(window())
    b = f.fetch_unit(r).body
    assert "a review (comment)" in b and "WEIRD" not in b and "weird" not in b
    assert "Pull request #7 by alice, open, draft; into unstable" in b


def test_a_refused_path_needs_a_person_not_a_retry():
    """No retry makes a refused path allowed."""
    from neptune_memory.backfill import fetch_proc
    f, gh = fetcher({})
    with pytest.raises(G.CallNotAllowed) as e:
        f._get("/search/issues?q=x")
    assert gh.calls == [] and "/search/issues" in e.value.detail and "q=x" not in str(e.value)
    line = fetch_proc._error_line(e.value, KEY)
    assert (line["class"], line["line"]) == ("person", G.CALL_REFUSED)
    assert owner_text_ok(G.CALL_REFUSED)


@pytest.mark.parametrize("err,exc", [
    ("gh: Not Found (HTTP 404)", G._NotFound),
    ("gh: This issue was deleted (HTTP 410)", G._NotFound),
    ("gh: HTTP 502: <html>Not Found upstream, Gone fishing</html>", G.GhError),
    ("gh: HTTP 500: the record was deleted", G.GhError),
])
def test_only_gh_status_words_mean_gone(monkeypatch, err, exc):
    """A 5xx page that says "not found" is retried, not skipped."""
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: _Done(1, "", err))
    with pytest.raises(exc):
        G.GhRunner(gh="/usr/bin/gh", environ={})("/repos/acme/kv/issues/1")


# ── network failures and review states ──────────────────────────────────────

def _gh_answers(monkeypatch, answers):
    """``subprocess.run`` answering each gh call by its first word."""
    seen = []

    def run(argv, **kw):
        seen.append(argv[1:])
        return answers[argv[1]]
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(subprocess, "run", run)
    return seen


# gh 2.95's own words, read on this host with a dead proxy and a bad DNS name.
_INVALID = ("github.com\n  X Failed to log in to github.com account x (/h/gh/hosts.yml)\n"
            "  - Active account: true\n  - The token in /h/gh/hosts.yml is invalid.\n")


@pytest.mark.parametrize("status,api", [
    (_Done(1, "", _INVALID),
     _Done(1, "", 'Get "https://api.github.com/rate_limit": proxyconnect tcp: dial tcp '
                  "127.0.0.1:9: connect: connection refused")),
    (_Done(1, "", _INVALID),
     _Done(1, "", "error connecting to proxy.corp.example\ncheck your internet connection or "
                  "https://status.example.com")),
    (_Done(1, "", _INVALID), _Done(1, "", "x509: certificate signed by unknown authority")),
    (_Done(1, "", "github.com\n  X Timeout trying to log in to github.com account x\n"), None),
    (_Done(1, "", "error connecting to api.github.com\n"), None),
])
def test_a_network_failure_is_unreachable_not_sign_in(monkeypatch, status, api):
    """gh_env drops proxy and CA variables, so on such a
    host gh auth status fails for a network reason; that is not a sign-in."""
    from neptune_memory.backfill import preflight_v2 as P
    seen = _gh_answers(monkeypatch, {"auth": status, "api": api})
    assert P.Deps().github_signin(KEY) == P.GITHUB_UNREACHABLE
    assert seen[0] == ["auth", "status", "--hostname", "github.com"]
    assert seen[1:] == ([] if api is None else [["api", "--hostname", "github.com", "/rate_limit"]])


@pytest.mark.parametrize("status,api", [
    (_Done(1, "", "You are not logged into any GitHub hosts. To log in, run: gh auth login"),
     None),
    (_Done(1, "", _INVALID), _Done(1, "", "gh: Bad credentials (HTTP 401)")),
    (_Done(1, "", "something new"),
     _Done(4, "", "To get started with GitHub CLI, please run:  gh auth login")),
])
def test_a_missing_or_bad_login_is_still_the_sign_in_line(monkeypatch, status, api):
    from neptune_memory.backfill import preflight_v2 as P
    seen = _gh_answers(monkeypatch, {"auth": status, "api": api})
    assert P.Deps().github_signin(KEY) == P.GITHUB_SIGNIN
    assert len(seen) == (1 if api is None else 2)


def test_a_login_the_run_can_use_passes_when_auth_status_complains(monkeypatch):
    """gh auth status can fail for another account on the host; the run's own
    gh api call working with this login is what the read needs."""
    from neptune_memory.backfill import preflight_v2 as P
    _gh_answers(monkeypatch, {"auth": _Done(1, "", _INVALID), "api": _Done(0, "{}")})
    assert P.Deps().github_signin(KEY) is None


def test_the_network_probe_that_cannot_run_is_unreachable(monkeypatch):
    from neptune_memory.backfill import preflight_v2 as P

    def run(argv, **kw):
        if argv[1] == "api":
            raise subprocess.TimeoutExpired(argv, 20)
        return _Done(1, "", _INVALID)
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(subprocess, "run", run)
    assert P.Deps().github_signin(KEY) == P.GITHUB_UNREACHABLE


@pytest.mark.parametrize("state", [["APPROVED"], {"x": 1}, 7, None])
def test_a_review_state_that_is_not_a_string_is_a_comment(state):
    """An unhashable state is no TypeError (which the run
    would retry to its cap); it is a plain comment, never a verdict."""
    t = pr_table()
    t[f"/repos/{REPO}/pulls/7/reviews?per_page=100&page=1"][1]["state"] = state
    t[f"/repos/{REPO}/pulls/7/reviews?per_page=100&page=1"][1]["body"] = "looks fine"
    f, _ = fetcher(t)
    (r,) = f.list_units(window())
    b = f.fetch_unit(r).body
    assert "reviews: dave changes requested" in b and "erin approved" not in b
    assert "looks fine" in b


# ── cross-source links: closing keywords ───────────────────────────────────

@pytest.mark.parametrize("body,want", [
    ("Fixes #12", [12]),
    ("closes: #13 and Resolved #14", [13, 14]),
    ("FIX acme/kv#15", [15]),
    ("resolves ACME/KV#16", [16]),
    ("fixed https://github.com/acme/kv/issues/17", [17]),
    ("Closes #3, fixes #3", [3]),
])
def test_closing_keywords_link_same_repo_issues(body, want):
    assert G.closing_issue_links(body, REPO) == [f"https://github.com/{REPO}/issues/{n}"
                                                 for n in want]


@pytest.mark.parametrize("body", [
    "fixes other/repo#12",                         # another repository
    "fixes https://github.com/other/kv/issues/12",
    "unresolved #12", "prefix#12", "see #12",     # not a closing keyword
    "fixes #0", "fixes #12abc", "fixes #12/x",
    "```\nfixes #12\n```", "<!-- Fixes #12 -->",  # GitHub does not act on these
    "", None,
])
def test_closing_keywords_ignore_other_refs(body):
    assert G.closing_issue_links(body, REPO) == []


@pytest.mark.parametrize("body", ["~~~\nfixes #12\n~~~", "the `Fixes #12` example"])
def test_closing_keywords_ignore_tilde_fences_and_inline_code(body):
    assert G.closing_issue_links(body, REPO) == []


@pytest.mark.parametrize("body,want", [
    # Linked: the keyword match does not read negation, as GitHub's own does
    # not, so the link follows what GitHub does with the same description.
    ("This does not fix #12", [12]),
    # Not linked: a URL with an anchor names a comment on the issue, not the
    # issue (the match refuses a "#" right after the number).
    ("fixes https://github.com/acme/kv/issues/17#issuecomment-1", []),
])
def test_closing_keywords_pinned_edge_cases(body, want):
    assert G.closing_issue_links(body, REPO) == [f"https://github.com/{REPO}/issues/{n}"
                                                 for n in want]


@pytest.mark.parametrize("fence", ["````", "~~~~"])
def test_closing_keywords_inside_nested_fence_examples(fence):
    inner = fence[:3]
    body = f"{fence}markdown\n{inner}\nFixes #11\n{inner}\n{fence}\nCloses #22"
    assert G.closing_issue_links(body, REPO) == [f"https://github.com/{REPO}/issues/22"]


@pytest.mark.parametrize("end", ["````", "`````"])
def test_closing_keywords_resume_after_matching_or_longer_fence(end):
    body = f"````\n```\nFixes #11\n{end}\nCloses #22"
    assert G.closing_issue_links(body, REPO) == [f"https://github.com/{REPO}/issues/22"]


def test_closing_keywords_capped():
    body = " ".join(f"fixes #{n}" for n in range(1, G.MAX_LINKED + 5))
    assert len(G.closing_issue_links(body, REPO)) == G.MAX_LINKED


def test_merged_pull_request_links_merge_commit_then_closed_issues():
    t = pr_table()
    t[f"{LIST}1"][0]["body"] = "Design: chaining.\n\nFixes #3. Also closes other/kv#4."
    f, _ = fetcher(t)
    (r,) = f.list_units(window())
    u = f.fetch_unit(r)
    assert u.linked_urls == [f"https://github.com/{REPO}/commit/{'a' * 40}",
                             f"https://github.com/{REPO}/issues/3"]


def test_open_pull_request_links_closed_issues_only():
    t = pr_table(merged=False)
    t[f"{LIST}1"][0]["body"] = "Resolves #3"
    f, _ = fetcher(t)
    (r,) = f.list_units(window())
    assert f.fetch_unit(r).linked_urls == [f"https://github.com/{REPO}/issues/3"]


def test_stored_description_stops_before_comments():
    f, _ = fetcher(pr_table())
    (r,) = f.list_units(window())
    d = G.stored_description(f.fetch_unit(r).body)
    assert d.startswith("Design: chaining.") and "Why not open addressing?" not in d
    assert G.stored_description("no heading") == ""
