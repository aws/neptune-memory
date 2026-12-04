# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Owner text: ``owner_text_ok``, ``translate``, ``source_name`` and ``mask``
(U tier), and the owner lines of the diagnose cause table and the owner
notice page.

The jargon check reads ``Floor\\s*\\d+``, so ``Floor 12`` fails as well as
``Floor 6``.
"""
import re
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TEST_DIR.parent))

from neptune_memory.backfill.owner_text import owner_text_ok, translate  # noqa: E402

MIN_COLLECTED = 57

#: A refusal and two phase labels of the earlier backfill that owners quoted back.
OLD_QUOTES = [
    "Floor 6 (CN-0000c4e7) does not allow reading this source.",
    "Arguments (Phase 3b)",
    "Final check (Phase 5)",
]

PLAIN_REWRITES = [
    "This source is read by committed code, so nothing more is needed from you.",
    "Weighing the arguments for each decision.",
    "Final check of what was recorded.",
]


@pytest.mark.parametrize("quote", OLD_QUOTES)
def test_rejects_old_backfill_quotes(quote):
    assert owner_text_ok(quote) is False


@pytest.mark.parametrize("text", PLAIN_REWRITES)
def test_accepts_plain_rewrites(text):
    assert owner_text_ok(text) is True


def test_rejects_ids_all_prefixes():
    for prefix in ("CN", "D", "I", "T", "PR", "R", "S", "EV", "A", "P", "X", "E", "AG", "U"):
        for hexpart in ("0000abcd", "0000456789ab"):
            text = f"See {prefix}-{hexpart} for details."
            assert owner_text_ok(text) is False, text
    # A word that only looks like a prefix is fine.
    assert owner_text_ok("Decisions were recorded for the T-shirt project.") is True


def test_rejects_neptune_graph_ids():
    """"No graph ids" covers the Neptune graph identifier too (g- + 10 alnum)."""
    assert not owner_text_ok("The memory graph g-example001 is not reachable.")
    assert not owner_text_ok("g-example002")
    assert owner_text_ok("The memory graph is not reachable.")


def test_rejects_internal_terms():
    for term in ("watermark", "Watermark", "fetch_command", "SourceRegistration",
                 "run_key", "DECOMPOSE", "decompose"):
        assert owner_text_ok(f"The {term} moved.") is False, term


def test_rejects_floor_numbers_of_any_width():
    assert owner_text_ok("Floor 12 says no.") is False
    assert owner_text_ok("check 3 failed") is False
    assert owner_text_ok("gate 2 failed") is False
    assert owner_text_ok("The floor of the building.") is True


def test_rejects_requirement_numbers():
    """A requirement number (R36, R6) is design vocabulary. The id pattern
    above needs 8 hex digits, so it alone would let "R36" through."""
    for text in ("the R36 run budget is 7 days", "R6: one writer per source", "see R144"):
        assert owner_text_ok(text) is False, text
    for text in ("Read 36 items.", "R&D notes", "The ROI page", "R2D2 is not a number",
                 "code:R2: 3 items, ~1m of reading if nothing stops it"):
        assert owner_text_ok(text) is True, text


def test_operator_terms_rejected():
    for text in ("supervisor degraded", "lease expired", "keep-alive broken",
                 "keepalive broken", "partition mismatch", "version skew",
                 "version-skew", "heartbeat missed", "dispatch failed"):
        assert owner_text_ok(text) is False, text
    for text in ("The background worker is not running.",
                 "Press Diagnose on the NeptuneMemory app page; it restarts the background worker.",
                 "A task that was ready to run was never queued."):
        assert owner_text_ok(text) is True, text


def test_empty_and_non_string_text():
    assert owner_text_ok("") is True
    with pytest.raises(TypeError):
        owner_text_ok(None)


#: (raw tool error, regex the owner line must match). Each raw line carries
#: an id or path that must never reach the owner.
TOOL_ERRORS = [
    ("fatal: could not read Username for 'https://git.example.com/T-0000abcd': "
     "terminal prompts disabled", r"(?i)sign-in"),
    ("git@git.example.com: Permission denied (publickey).", r"(?i)sign-in"),
    ("An error occurred (ExpiredTokenException) when calling the ExecuteQuery "
     "operation: The security token included in the request is expired", r"(?i)sign-in"),
    ("Unable to locate credentials", r"(?i)sign-in"),
    ("An error occurred (AccessDeniedException) when calling the InvokeModel "
     "operation: User arn:aws:iam::111122223333:role/x is not authorized",
     r"(?i)not allowed"),
    # Keys Neptune Analytics refuses are AccessDenied "Authentication Failed",
    # a sign-in failure, never "not allowed". The cli joins the chain with
    # newlines; one link says both.
    ("RuntimeError: Credential retry failed: An error occurred (AccessDeniedException) "
     "when calling the ExecuteQuery operation (reached max retries: 0): Authentication "
     "Failed\nClientError: An error occurred (AccessDeniedException) when calling the "
     "ExecuteQuery operation: Authentication Failed", r"(?i)sign-in"),
    # A missing IAM permission on the graph stays not-permitted.
    ("ClientError: An error occurred (AccessDeniedException) when calling the ExecuteQuery "
     "operation: User: arn:aws:sts::111122223333:assumed-role/R/s is not authorized to "
     "perform: neptune-graph:ReadDataViaQuery", r"(?i)not allowed"),
]


@pytest.mark.parametrize("raw,want", TOOL_ERRORS)
def test_translates_tool_errors(raw, want):
    line = translate(raw)
    assert owner_text_ok(line), line
    assert re.search(want, line), line
    for leak in ("T-0000abcd", "111122223333", "ExecuteQuery", "InvokeModel", "git@"):
        assert leak not in line, (leak, line)


def test_mcp_not_logged_in_is_the_generic_line():
    """No source family reads through an MCP connection's sign-in, so an MCP
    tool's "not logged in" is the generic line, and the tool is never named."""
    from neptune_memory.backfill.owner_text import GENERIC
    for raw in ("mcp: docs-mcp exited 1: not logged in",
                "RuntimeError: docs-mcp tool call failed\nAuthError: not logged in"):
        line = translate(raw)
        assert line == GENERIC and owner_text_ok(line) and "docs-mcp" not in line, raw


def test_translate_unknown_error_is_generic_and_never_echoes():
    raw = "KeyError: 'S-0000456789ab' in /Users/x/.kiro/crew/workspace/thing.py:12"
    line = translate(raw)
    assert owner_text_ok(line), line
    assert "S-0000456789ab" not in line and "/Users/" not in line and "KeyError" not in line
    assert translate("") == line


# ── the diagnose cause table ───────────────────────────────────────────────

_PIN_RESTART = "Press Diagnose on the NeptuneMemory app page; it restarts the background worker."
_PIN_CREDS = ("The background worker cannot sign in. Sign in again to the AWS profile "
              "<aws_profile> (for example aws sso login --profile <aws_profile>), then press "
              "Diagnose on the NeptuneMemory app page.")
_PIN_TORN = ("Some items from <source> could not be saved cleanly, so they were stopped and "
             "nothing from them was counted. They stay stopped until the person who looks "
             "after the backfill repairs them.")


def test_cause_table_pinned():
    """Every line passes owner_text_ok, filled or not; the expected literals
    are byte-equal; none says "open the app page"."""
    from neptune_memory.backfill import diagnose as DG
    assert len(DG.CAUSES) >= 21
    assert set("""worker-lost claimed-elsewhere never-queued waiting-on-blocked no-supervisor
        supervisor-degraded keepalive-broken version-skew timed-out construal-pending
        auth-expired reader-missing history-rewritten not-permitted legacy-run-on-v2-pin
        run-outside-window stalled needs-migration consent-expired sync-not-armed
        supervisor-credentials torn-node""".split()) <= set(DG.CAUSES)
    for cause, text in DG.CAUSES.items():
        filled = DG.render(cause, source="code:pkg", project="pkg", reason="it stopped",
                           key="pkg", aws_profile="default", n="3", where="this computer",
                           view="the Schedule view")
        assert owner_text_ok(text) and owner_text_ok(filled), cause
        assert not DG._PLACEHOLDER.search(filled), (cause, filled)
        low = text.lower()
        assert "open the neptunememory app page" not in low and "app page is open" not in low
        assert "it will restart the background worker" not in low
    assert DG.CAUSES["never-queued"].startswith("A task that was ready to run was never queued.")
    for cause in ("no-supervisor", "supervisor-degraded", "version-skew"):
        assert DG.CAUSES[cause].endswith(_PIN_RESTART), cause
    assert DG.CAUSES["supervisor-credentials"] == _PIN_CREDS
    assert DG.CAUSES["supervisor-credentials"] != DG.CAUSES["auth-expired"]
    assert DG.CAUSES["torn-node"] == _PIN_TORN
    # Printed for any v2 project with no armed daily sync job here, so it
    # does not say the project moved.
    assert DG.CAUSES["sync-not-armed"] == ("this project has no daily sync job switched on on "
                                           "this computer; run 'Enable scheduled sync for a "
                                           "project', or resume the job in the Schedule view")
    assert "partition" not in DG.CAUSES["version-skew"]


def test_legacy_job_line_names_this_computer():
    """The job's host id equal to this computer's names this computer and
    its Schedule view; a foreign host id keeps "another computer"."""
    from neptune_memory.backfill import diagnose as DG
    here = DG.legacy_line("pkg", "1b4e28ba-2fa1-11d2-883f-0016d3cca427",
                          "1b4e28ba-2fa1-11d2-883f-0016d3cca427")
    assert here == ("an old nightly job on this computer is still syncing this project; "
                    "remove `nm-pkg-daily-sync` in the Schedule view")
    away = DG.legacy_line("pkg", "1b4e28ba-2fa1-11d2-883f-0016d3cca427", "another-id")
    assert "another computer" in away and "this computer" not in away
    assert DG.legacy_line("pkg", None, None) == away
    assert owner_text_ok(here) and owner_text_ok(away)


def test_sync_held_worker_notices_carry_the_steps_line():
    """The daily sync job's notices for a worker that is down or too old are
    the step's own line after the same opening, so the owner reads the next
    step there; each passes owner_text_ok."""
    from neptune_memory.backfill import notify as N
    from neptune_memory.backfill import step as SP
    assert SP.SCHEDULED_HELD_KIND == {SP.NO_WORKER: "sync-held-no-worker",
                                      SP.NO_WORKER_APP: "sync-held-worker-app",
                                      SP.WORKER_TOO_OLD: "sync-held-worker-old"}
    for line, kind in SP.SCHEDULED_HELD_KIND.items():
        assert N.TEMPLATES[kind] == SP.SCHEDULED_HELD_OPENING + line, kind
        text = N.render(kind, project="pkg")
        assert owner_text_ok(text) and line.format(project="pkg") in text, text
    assert N.TEMPLATES["sync-held"] == ("The daily sync for {project} did not start: it needs "
                                        "a person. Run the status command for the next step.")


# ── the owner notice page ──────────────────────────────────────────────────

def test_owner_notice_passes_owner_text_ok():
    """Every line of ``docs/owners/backfill-v2-whats-changed.md`` passes
    owner_text_ok (0 OPS matches); the page says which source families are read
    by committed code and which by the assistant, and what the "listed by the
    assistant, not verified" label means. The migration notice that links the
    page is ``migrate-project``'s, which is not built at this tip."""
    page = TEST_DIR.parent / "docs" / "owners" / "backfill-v2-whats-changed.md"
    text = page.read_text()
    assert [ln for ln in text.splitlines() if not owner_text_ok(ln)] == []
    how = text.split("\n## Which sources are read, and how\n", 1)[1].split("\n## ", 1)[0]
    code = how.split("Read by committed code:", 1)[1].split("\n\n", 1)[0]
    for family in ("Code repositories", "GitHub pull requests and issues"):
        assert family in code, family
    assert "Read by the assistant:" in how and "listed by the assistant, not verified" in how
    assert not owner_text_ok(text + "\nThe supervisor restarted.")


# ── how a report that leaves the host names a source ──────────────────────

_PRIV = "Slack.\nnm-reg v2 | contract=2 | disabled=none | private=true"
_PUB = "Slack.\nnm-reg v2 | contract=2 | disabled=none | private=false"


@pytest.mark.parametrize("case,key,root,description,want", [
    ("private channel", "slack:C0PRIV0001", "C0PRIV0001", _PRIV, "label"),
    ("direct message", "slack:D0DMDM0001", "D0DMDM0001", _PUB, "label"),
    ("legacy private channel id", "slack:G0PRIV0001", "G0PRIV0001", _PUB, "label"),
    ("privacy not recorded", "slack:C0UNKN0001", "C0UNKN0001", "Slack channel.", "label"),
    ("no description at all", "slack:C0UNKN0002", "C0UNKN0002", None, "label"),
    ("public channel", "slack:C0PUBL0001", "C0PUBL0001", _PUB, "key"),
])
def test_source_name_neutral_label_for_private_slack(case, key, root, description, want):
    """Only a Slack source whose registration records a public channel is
    named by its key; every other Slack source is the neutral label."""
    from neptune_memory.backfill.owner_text import PRIVATE_SLACK, source_name
    got = source_name(key, "slack", root, description)
    assert got == (key if want == "key" else PRIVATE_SLACK), case
    assert owner_text_ok(got)
    # The key alone (adapter or root missing) decides the same way.
    assert source_name(key, None, None, description) == got, case


def test_source_name_never_shows_an_internal_id():
    """No node id, and no name that fails owner_text_ok."""
    from neptune_memory.backfill.owner_text import UNNAMED, source_name
    assert source_name("code:pkg", "code", "pkg") == "code:pkg"
    assert source_name(None, "code", "pkg") == "code:pkg"
    assert source_name(None, None, None) == UNNAMED
    assert source_name("", "code", None) == UNNAMED
    assert source_name("code:R-0000abcd", "code", "R-0000abcd") == UNNAMED
    assert source_name("code:a`b", "code", "a`b") == UNNAMED
    assert owner_text_ok(UNNAMED)


@pytest.mark.parametrize("problems,want", [
    (["root_id"], "a required part of its registration is missing"),
    (["source_key", "adapter"], "a required part of its registration is missing"),
    (["enabled(not a boolean)"], "it is switched on or off with a value that is not a yes/no"),
    (["fetch_command(missing)"], "there is no approved way to read this source"),
    (["fetch_command(exceeds 2048 chars)"], "its read command is not one safe line"),
    (["fetch_command(tampered: sha256 mismatch with the registration-time hash)"],
     "its read command changed since it was approved"),
    (["adapter(malformed)"], "its source family name is not valid"),
    (["duplicate source_key slack:C0PRIV0001"], "two registrations share this name"),
])
def test_plain_problems_never_echo_a_problem_code(problems, want):
    """registry-list's problem codes in plain words (they name fields,
    fetch_command among them, and a duplicate's key)."""
    from neptune_memory.backfill.owner_text import plain_problems
    got = plain_problems(problems)
    assert got == want and owner_text_ok(got)
    assert "C0PRIV0001" not in got and "_" not in got


def test_source_name_reads_a_line_without_private_as_not_recorded():
    """A ``register`` line with no ``private`` field (register writes no
    Slack source; its line for any other family has none), and a hand-built
    row whose key and root differ or whose prefix case differs: the neutral
    label."""
    from neptune_memory.backfill import register as RG
    from neptune_memory.backfill.owner_text import PRIVATE_SLACK, source_name
    line = RG.description("slack:C0PUBL0001", "main")
    assert "private" not in line.split("\n")[-1]
    assert source_name("slack:C0PUBL0001", "slack", "C0PUBL0001", line) == PRIVATE_SLACK
    assert source_name("slack:D0DMDM0001", "slack", "C0PUBL0001", _PUB) == PRIVATE_SLACK
    assert source_name("Slack:G0PRIV0001", "Slack", "G0PRIV0001", _PUB) == PRIVATE_SLACK


@pytest.mark.parametrize("text,want", [
    ("procedure/PR-0000cd34 rendered from backfill template version 15",
     "(an internal reference) rendered from backfill template version 15"),
    ("see https://g-example001.example/decision/D-0000abcd/v/2 first",
     "see (an internal reference) first"),
    ("graph g-example001, scope scope/S-0000456789ab", "graph (an internal reference), scope "
                                                       "(an internal reference)"),
    ("How is the source slack:C0PRIV0001 read?",
     "How is the source a private Slack conversation read?"),
    ("With the committed reader: neptune-memory-fetch slack --private no -- D0DMDM0001",
     "With the committed reader: neptune-memory-fetch slack --private no -- a private Slack "
     "conversation"),
    ("DEPRECATED Phase-out of ABC-12 by Friday", "DEPRECATED Phase-out of ABC-12 by Friday"),
])
def test_mask_hides_internal_ids_and_slack_ids_only(text, want):
    """Quoted graph text loses its internal ids and Slack
    ids; every other word is kept (an upper-case word is not a channel id)."""
    from neptune_memory.backfill.owner_text import mask
    assert mask(text) == want


def test_source_name_fails_closed_on_hand_built_rows():
    """Whitespace, case, a zero-width mark, a Slack adapter
    over another key, or a channel-id-shaped key under another family never
    show a Slack id."""
    from neptune_memory.backfill.owner_text import PRIVATE_SLACK, UNNAMED, source_name
    assert source_name(" slack:D0DMDM0001", "slack", "D0DMDM0001") == PRIVATE_SLACK
    assert source_name("slack:D0DMDM0001", "slack ", None) == PRIVATE_SLACK
    assert source_name("slack:C0PUBL0001", "SLACK", "C0PUBL0002", _PUB) == PRIVATE_SLACK
    assert source_name("chan:D0DMDM0001", "slack", "C0PUBL0001", _PUB) == PRIVATE_SLACK
    assert source_name("chan:D0DMDM0001", "chan", "D0DMDM0001") == PRIVATE_SLACK
    assert source_name(None, "slack", None, None) == PRIVATE_SLACK
    assert source_name("slack:\u200bD0DMDM0001", "slack", "D0DMDM0001") == PRIVATE_SLACK
    assert source_name("code:p\u200bkg", "code", "pkg") == UNNAMED
    assert source_name(" code:pkg ", "code", "pkg") == "code:pkg"


@pytest.mark.parametrize("text", [
    "annotation/AN-0000abcd", "concept/CT-0000456789abcdef", "actor/ORG-0000abcd",
    "session/s-0000456789ab", "session/s-0000abcd", "interaction/int-0000abcd",
])
def test_mask_covers_every_minted_id_prefix(text):
    from neptune_memory.backfill.owner_text import INTERNAL_REF, mask
    assert mask(f"see {text} now") == f"see {INTERNAL_REF} now"



def test_source_name_strip_and_case_decide_and_ids_stay_hidden():
    """The strip and case-folding decide these (a public key
    is shown as exactly slack:<root>); an id split by an invisible mark or
    touching a word character is still found; every minted id prefix fails
    owner_text_ok, so the report's re-check sees it."""
    from neptune_memory.backfill.owner_text import PRIVATE_SLACK, mask, source_name
    assert source_name(" slack:C0PUBL0001 ", "slack", "C0PUBL0001", _PUB) == "slack:C0PUBL0001"
    assert source_name(None, " Slack", "C0PUBL0001", _PUB) == "slack:C0PUBL0001"
    assert source_name("SLACK:C0PUBL0001", "slack", "C0PUBL0001", _PUB) == "slack:C0PUBL0001"
    assert source_name("chan:pub", "SLACK ", "C0PUBL0001", _PUB) == PRIVATE_SLACK
    for mark in ("\u2066", "\u200b", "\ufe0f", "\U000e0041", "\x85"):
        assert source_name(f"chan:D0DM{mark}DM0001", "chan", "x") == PRIVATE_SLACK, repr(mark)
        # NEL is a line break in quoted text (a space), not a hidden mark.
        want = "x D0DM DM0001 y" if mark == "\x85" else f"x {PRIVATE_SLACK} y"
        assert mask(f"x D0DM{mark}DM0001 y") == want, repr(mark)
    assert source_name("wiki:C0PRIV0001_notes", "wiki", "x") == PRIVATE_SLACK
    assert source_name("chan:xD0DMDM0001", "chan", "x") == PRIVATE_SLACK
    assert mask("line one\nline two") == "line one\nline two"
    for ident in ("AN-0000abcd", "CT-0000456789abcdef", "ORG-0000abcd", "s-0000abcd",
                  "s-0000456789ab", "int-0000abcd"):
        assert not owner_text_ok(f"see {ident}"), ident
        assert source_name(f"code:{ident}", "code", ident) != f"code:{ident}", ident


def test_mask_finds_ids_split_or_joined_by_invisible_marks():
    """Ids are found on the text as written and again with
    invisible marks dropped (split or joined), next to a joined word, "_" or
    a Hangul filler; a split slack: key or long id is masked whole; line
    separators read as spaces; ordinary words, dates, shas, Slack ts, ticket
    numbers and hyphenated English are kept."""
    from neptune_memory.backfill.owner_text import INTERNAL_REF, PRIVATE_SLACK, mask, source_name
    R, L = INTERNAL_REF, PRIVATE_SLACK
    cases = {
        "Approved\u2028D-0000abcd": f"Approved {R}",
        "D-0000abcd\u2028decided": f"{R} decided",
        "NOTE\u200bD-0000abcd": f"NOTE{R}",
        "Row 2\u2028D-0000abcd": f"Row 2 {R}",
        "see\u200bg-example002": f"see{R}",
        "g-example002\u200bnow": f"{R}now",
        "NOTE\u200bC0PRIV0001": f"NOTE{L}",
        "C0PRIV0001\u200bNOTED": f"{L}NOTED",
        "see D-0000abcdx": f"see {R}x",
        "a/b/c/d/e/f/procedure/PR-0000cd34": f"a/b/c/{R}",  # prefix: four segments at most
        "builds-20261114 and sprint-20261114": "builds-20261114 and sprint-20261114",
        "ABC-12345678 is open": "ABC-12345678 is open",
        "line one\u2028line two": "line one line two",
        "see\u200bC0PRIV0001": f"see{L}",
        "see D-0000abcd_v2": f"see {R}_v2",
        "x D0DM\U000e0100DM0001 y": f"x {L} y",
        "Approved\u200bD-0000\u200babcd": f"Approved{R}",
        "2026-11-14T00:05:11Z at 1750000000.000100, sha " + "a" * 40:
            "2026-11-14T00:05:11Z at 1750000000.000100, sha " + "a" * 40,
        "see\u200bC0PRIV\u200b0001": f"see{L}",
        "D-0000\U0001d173abcd": R,
        "archive C0PRIV0001_notes": f"archive {L}_notes",
        "see\u3164C0PRIV0001": f"see{L}",
        "line one\nline two": "line one\nline two",
        "a strong-preference for long-standing rules": "a strong-preference for long-standing rules",
    }
    for text, want in cases.items():
        assert mask(text) == want, repr(text)
    assert source_name("code:pkg_D-0000abcd", "code", "pkg") != "code:pkg_D-0000abcd"
    assert source_name("code:pkgD-0000abcd", "code", "pkg") != "code:pkgD-0000abcd"
    assert source_name("chan:D0DM\U000e0100DM0001", "chan", "x") == PRIVATE_SLACK
