# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``--session`` on the backfill write verbs.

U tier: no graph. The scope read is injected (``query=``).

A KiroCrew chat's shell does not run in the NeptuneMemory server's run
directory, where the KiroCrew shim writes the session file
(``integrations/kirocrew/bin/nm-kirocrew-mcp-shim``), so ``register``, ``pin``
and ``record-answers`` refused there. The chat now reads its session from
``ServerVersion`` (``session_id``) and passes ``--session``. The flag wins over
the current directory's file; a malformed value is refused before any graph
call; the pin is cleared when the verb returns.
"""
import functools
import json
import os
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
ROOT = TEST_DIR.parent
sys.path.insert(0, str(ROOT))

from neptune_memory import graph, session_identity  # noqa: E402
from neptune_memory.backfill import answers, cli, verbs  # noqa: E402
from neptune_memory.backfill.owner_text import owner_text_ok  # noqa: E402

MIN_COLLECTED = 27

SCOPE = "S-0000456789ab"
SCOPE_IRI = f"https://g-x.us-east-1.neptune-graph.amazonaws.com/scope/{SCOPE}"
FILE_SID = "s-0000aaaaaaaa"
FLAG_SID = "s-0000456789ab"
WORDS = "Yes, go ahead and read the repository."
#: The write verbs that resolve the caller's Session (answers.session_id).
WRITE_VERBS = ("register", "pin", "record-answers", "settle", "revoke-run")


class Spy:
    """Scope read: records calls, answers with one Project row."""

    def __init__(self):
        self.calls = []

    def __call__(self, cypher, params=None, **kw):
        self.calls.append((cypher, params))
        return [{"id": SCOPE_IRI,
                 "labels": ["http://aws.amazon.com/neptune/memory/vocab#Project"]}]


@pytest.fixture(autouse=True)
def fresh_session(monkeypatch, tmp_path):
    """A clean process session state, and a cwd holding FILE_SID's session file
    written the way nm-run-state writes it (dir 0700, file 0600)."""
    monkeypatch.setattr(graph, "_session_id_cached", graph._SESSION_UNRESOLVED)
    monkeypatch.setattr(graph, "_session_pinned", None)
    monkeypatch.setattr(session_identity, "_pinned", None)
    monkeypatch.delenv("NEPTUNE_TASK_ID", raising=False)
    # The session IRI's base: no endpoint lookup (it calls AWS when no local
    # endpoint is set, as on a CI host).
    monkeypatch.setattr(graph, "_graph_endpoint", lambda: "https://g.example")
    run = tmp_path / "run"
    state = run / "neptune-memory-state"
    state.mkdir(parents=True)
    os.chmod(state, 0o700)
    f = state / "session-id"
    f.write_text(f"session/{FILE_SID}\n")
    os.chmod(f, 0o600)
    monkeypatch.chdir(run)
    yield run


def _seen():
    """A handler that records the session the verb resolves, as a verb does."""
    seen = []

    def h(ctx):
        seen.append(answers.session_id())
        return cli.OK
    return seen, h


def _main(argv, handlers, query=None):
    return cli.main(argv, environ={"NEPTUNE_GRAPH_ID": "g-x"}, handlers=handlers,
                    query=query or Spy())


# ── precedence: flag > cwd file ──────────────────────────────────────────

def test_cwd_file_used_without_flag():
    seen, h = _seen()
    assert _main(["record-answers", "--scope", SCOPE, "--question", "start"],
                 {"record-answers": h}) == cli.OK
    assert seen and seen[0].endswith(f"session/{FILE_SID}")


@pytest.mark.parametrize("verb", WRITE_VERBS)
def test_flag_overrides_cwd_file(verb):
    seen, h = _seen()
    assert _main([verb, "--scope", SCOPE, "--session", FLAG_SID], {verb: h}) == cli.OK
    assert seen and seen[0].endswith(f"session/{FLAG_SID}")


def test_flag_works_with_no_cwd_file(tmp_path, monkeypatch):
    """The KiroCrew case: the shell's cwd has no session file at all."""
    empty = tmp_path / "shared-workspace"
    empty.mkdir()
    monkeypatch.chdir(empty)
    seen, h = _seen()
    assert _main(["register", "--scope", SCOPE, "--session", FLAG_SID],
                 {"register": h}) == cli.OK
    assert seen[0].endswith(f"session/{FLAG_SID}")


@pytest.mark.parametrize("value", [f"session/{FLAG_SID}", "s-0000abcd"])
def test_flag_accepts_iri_and_8_hex(value):
    seen, h = _seen()
    assert _main(["pin", "--scope", SCOPE, "--session", value], {"pin": h}) == cli.OK
    assert seen[0].endswith("session/" + session_identity.short_id(value))


def test_flag_equals_form():
    seen, h = _seen()
    assert _main(["pin", "--scope", SCOPE, f"--session={FLAG_SID}"], {"pin": h}) == cli.OK
    assert seen[0].endswith(f"session/{FLAG_SID}")


def test_pin_cleared_after_verb_returns():
    """An in-process caller's next verb reads its own cwd file again."""
    seen, h = _seen()
    _main(["pin", "--scope", SCOPE, "--session", FLAG_SID], {"pin": h})
    assert graph._session_pinned is None and session_identity.pinned_session_id() is None
    assert answers.session_id().endswith(f"session/{FILE_SID}")


def test_pin_cleared_when_verb_crashes():
    def boom(ctx):
        raise RuntimeError("boom")
    assert _main(["pin", "--scope", SCOPE, "--session", FLAG_SID], {"pin": boom}) == cli.ERROR
    assert graph._session_pinned is None


# ── refusal ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value", [
    "", "s-", "s-xyz", "s-0000456789AB", "s-0000456789abc", "0000456789ab",
    "session/s-00004", "../s-0000456789ab", "s-0000456789ab;rm", "subagent:abc",
])
def test_malformed_flag_refused_before_graph(value, capsys):
    seen, h = _seen()
    q = Spy()
    assert _main(["record-answers", "--scope", SCOPE, "--session", value,
                  "--question", "start"], {"record-answers": h}, query=q) == cli.ERROR
    assert seen == [] and q.calls == []
    out = capsys.readouterr().out
    assert cli.BAD_SESSION in out
    assert graph._session_pinned is None


def test_bad_session_line_is_owner_text():
    assert owner_text_ok(cli.BAD_SESSION)


def test_flag_not_taken_by_read_verbs():
    """``status`` and ``step`` write nothing on the chat's Session: the flag is
    not theirs and reaches the verb's own parser (which refuses it)."""
    assert set(cli.SESSION_VERBS) == set(WRITE_VERBS)
    got = []

    def h(ctx):
        got.append((list(ctx.extra), graph._session_pinned))
        return cli.OK
    _main(["status", "--scope", SCOPE, "--session", FLAG_SID], {"status": h})
    assert got == [(["--session", FLAG_SID], None)]


def test_help_lists_session(capsys):
    assert verbs.main(["record-answers", "--help"]) == cli.OK
    assert "--session" in capsys.readouterr().out


# ── through the real record-answers handler ─────────────────────────────

class Tools:
    def __init__(self):
        self.records = []

    def read(self, cypher, params):
        return []

    def decision_record(self, **kw):
        self.records.append(kw)
        return {"id": "https://g.example/decision/D-00000001",
                "scaffold_issue": "https://g.example/issue/I-1",
                "scaffold_position": "https://g.example/position/P-1",
                "scaffold_argument": "https://g.example/argument/A-1",
                "scaffold_evidence": "https://g.example/evidence/EV-1"}

    def scope_add_member(self, scope, entity):
        return {"ok": True}


def test_record_answers_refuses_in_shared_cwd_without_flag(tmp_path, monkeypatch, capsys):
    """Base behaviour, kept: no file and no flag is still a refusal."""
    empty = tmp_path / "shared"
    empty.mkdir()
    monkeypatch.chdir(empty)
    f = tmp_path / "a.json"
    f.write_text(json.dumps({"answer": "yes", "human_statement": WORDS}))
    t = Tools()
    h = functools.partial(answers.handler, tools=t)
    assert _main(["record-answers", "--scope", SCOPE, "--question", "start",
                  "--answer-file", str(f)], {"record-answers": h}) == cli.ERROR
    assert t.records == [] and answers.NO_SESSION in capsys.readouterr().out


def test_record_answers_writes_with_flag_in_shared_cwd(tmp_path, monkeypatch, capsys):
    empty = tmp_path / "shared"
    empty.mkdir()
    monkeypatch.chdir(empty)
    f = tmp_path / "a.json"
    f.write_text(json.dumps({"answer": "yes", "human_statement": WORDS}))
    t = Tools()
    sessions = []

    def h(ctx):
        sessions.append(answers.session_id())
        return answers.handler(ctx, tools=t)
    assert _main(["record-answers", "--scope", SCOPE, "--session", FLAG_SID,
                  "--question", "start", "--answer-file", str(f)],
                 {"record-answers": h}) == cli.OK
    assert len(t.records) == 1 and sessions[0].endswith(f"session/{FLAG_SID}")
    for line in capsys.readouterr().out.splitlines():
        assert owner_text_ok(line), line
