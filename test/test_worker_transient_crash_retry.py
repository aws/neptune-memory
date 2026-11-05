#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A nonzero worker exit is not automatically a permanent failure.

worker-loop marked ANY nonzero child exit `blocked` and broke out of the
retry loop with `# Non-zero exit - don't retry`. Correct for a deterministic
failure; wrong for a transient one. A Phase 3 EXTRACT worker did 15.7 minutes
of real work and then died exit 1 on a backend error its own host had already
labelled retryable:

    Error: A network error occurred ... (code -32000):
    {"errorType":"ClientNetworkError","retryErrorType":"TRANSIENT"}

The task went terminally `blocked` with the uninformative outcome "Worker
process exited with code 1", and because the DAG was a linear depends_on
chain, the eight tasks behind it could never run (f-BUG-3).

The discrimination is EVIDENCE, not inference: the host prints its own
retryability classification into output.log, which worker-loop already
captures and preserves in the crash dir. No mocks and no copies - the real
_crash_was_transient is extracted by name from bin/worker-loop (it imports
the graph at module level, so it is not imported whole), matching
test_worker_loop_cmd.py.
"""
import ast
import os
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
WORKER_LOOP = REPO / "bin" / "worker-loop"

_NAMES = ("_TRANSIENT_CRASH_MARKERS", "_TRANSIENT_ENVELOPE",
          "_TRANSIENT_TAIL_LINES", "_TRANSIENT_TAIL_BYTES",
          "_UNKNOWN_LOG_OFFSET", "_transient_verdict_in",
          "_crash_was_transient")

# The verbatim tail of the real crash that motivated this, from
# output.log in the preserved run dir of the dead Phase 3 worker.
REAL_CRASH_TAIL = (
    "[tool] @creds-agent/configure_aws_access\n"
    "[tool] status: InProgress\n"
    "[tool] status: Completed\n"
    "No profiles were returned. Let me check the NeptuneMemory tool list.\n"
    "\n"
    "[tool] status: Completed\n"
    "\n"
    "Error: A network error occurred. Please check your connection and try "
    'again. (code -32000): {"errorType":"ClientNetworkError",'
    '"retryErrorType":"TRANSIENT"}\n'
)


def _extract(path: Path, names) -> str:
    """Source of the named top-level defs/assignments, verbatim."""
    src = path.read_text()
    tree = ast.parse(src)
    keep = []
    for n in tree.body:
        if isinstance(n, ast.FunctionDef) and n.name in names:
            keep.append(n)
        elif isinstance(n, ast.Assign) and any(
                getattr(t, "id", "") in names for t in n.targets):
            keep.append(n)
    found = {getattr(n, "name", None) or n.targets[0].id for n in keep}
    assert found == set(names), f"missing from {path.name}: {set(names) - found}"
    return "\n\n".join(ast.get_source_segment(src, n) for n in keep)


@pytest.fixture(scope="module")
def wl():
    # `os` is injected because the extracted function seeks with os.SEEK_END.
    # An empty namespace is not a neutral choice here: it made every call
    # raise NameError, which the function's own `except Exception` turned into
    # a silent False, so five tests failed with "not transient" and none of
    # them said why. The production except is narrowed to OSError for the
    # same reason.
    ns = {"os": os}
    exec(compile(_extract(WORKER_LOOP, _NAMES), str(WORKER_LOOP), "exec"), ns)
    return ns


def _log(tmp_path, text, name="output.log"):
    p = tmp_path / name
    p.write_text(text)
    return p


class TestTransientDetection:

    def test_the_real_crash_is_recognised(self, wl, tmp_path):
        """The decisive case. If this regresses, the bug is back."""
        assert wl["_crash_was_transient"](
            _log(tmp_path, REAL_CRASH_TAIL)) is True

    def test_a_spaced_json_variant_is_recognised(self, wl, tmp_path):
        """A host that pretty-prints its JSON must not read as permanent."""
        assert wl["_crash_was_transient"](_log(
            tmp_path,
            'Error: something broke (code -32000): '
            '{"errorType":"X","retryErrorType": "TRANSIENT"}')) is True

    def test_an_agent_quoting_the_label_is_not_transient(self, wl, tmp_path):
        """The bug-catcher for AutoSDE's finding, and the reason the envelope
        is required.

        output.log is the child's MERGED stdout+stderr, so the agent's own
        output shares the stream with the host's verdict. A bare substring
        match anywhere in the tail is therefore not evidence: a worker
        reasoning about worker logs -- including one investigating this very
        bug -- prints this exact string, and if it then exits nonzero for an
        unrelated deterministic reason it would be retried MAX_ATTEMPTS times.
        That is precisely the "turn one wasted worker into three" outcome the
        narrowness exists to prevent.
        """
        echoed = (
            'Reading the crash: the host said {"errorType":"ClientNetworkError",'
            '"retryErrorType":"TRANSIENT"} which means it was retryable.\n'
            "Traceback (most recent call last):\n"
            "KeyError: 'scope_id'\n"
        )
        assert wl["_crash_was_transient"](_log(tmp_path, echoed)) is False

    def test_the_verdict_must_share_a_line_with_the_envelope(self, wl, tmp_path):
        """Envelope and label on DIFFERENT lines is not the host's verdict."""
        split = ('A previous error (code -32000): {"errorType":"X"}\n'
                 'and separately {"retryErrorType":"TRANSIENT"}\n')
        assert wl["_crash_was_transient"](_log(tmp_path, split)) is False

    def test_the_verdict_must_be_near_the_end(self, wl, tmp_path):
        """The host writes its classification last; anything buried further
        back is the agent's output, not the host's."""
        buried = REAL_CRASH_TAIL + "\n".join(
            f"[agent] step {i}" for i in range(wl["_TRANSIENT_TAIL_LINES"] + 4))
        assert wl["_crash_was_transient"](_log(tmp_path, buried)) is False

    def test_an_ordinary_crash_is_not_transient(self, wl, tmp_path):
        assert wl["_crash_was_transient"](_log(
            tmp_path, "Traceback (most recent call last):\n"
                      "KeyError: 'scope_id'\n")) is False

    def test_the_word_network_alone_is_not_enough(self, wl, tmp_path):
        """Matching loose prose would retry deterministic failures three
        times and turn one wasted worker into three."""
        assert wl["_crash_was_transient"](_log(
            tmp_path, "Error: a network error occurred. Giving up.")) is False

    def test_a_non_transient_retry_label_is_not_enough(self, wl, tmp_path):
        """The same field carries non-retryable classifications."""
        assert wl["_crash_was_transient"](_log(
            tmp_path, '{"retryErrorType":"NOT_RETRYABLE"}')) is False

    def test_an_empty_log_is_not_transient(self, wl, tmp_path):
        assert wl["_crash_was_transient"](_log(tmp_path, "")) is False

    def test_a_missing_log_is_not_transient(self, wl, tmp_path):
        """Absence of evidence is not evidence of retryability — guessing
        transient here would retry every crash that wrote no log."""
        assert wl["_crash_was_transient"](tmp_path / "nope.log") is False

    def test_a_none_path_is_not_transient(self, wl):
        assert wl["_crash_was_transient"](None) is False

    def test_only_the_tail_is_read(self, wl, tmp_path):
        """A marker from far earlier in a long log is not this crash."""
        assert wl["_crash_was_transient"](_log(
            tmp_path, REAL_CRASH_TAIL + ("x" * 8000))) is False


class TestAttemptScoping:
    """The log is opened in append mode on a retry, so attempt 1's label is
    still in the file when attempt 2 dies. Deciding attempt 2 on attempt 1's
    evidence would retry a deterministic crash on the strength of an error
    that is no longer happening."""

    def test_an_earlier_attempts_label_does_not_decide_this_one(
            self, wl, tmp_path):
        p = _log(tmp_path, REAL_CRASH_TAIL)
        offset = p.stat().st_size
        with open(p, "a") as fh:
            fh.write("\n[worker] RETRY attempt 2/3\n"
                     "Traceback...\nKeyError: 'scope_id'\n")
        assert wl["_crash_was_transient"](p, offset) is False, \
            "attempt 2 crashed deterministically"
        assert wl["_crash_was_transient"](p, 0) is True, \
            "and attempt 1 really was transient — the offset is what differs"

    def test_a_second_transient_attempt_is_still_transient(
            self, wl, tmp_path):
        p = _log(tmp_path, REAL_CRASH_TAIL)
        offset = p.stat().st_size
        with open(p, "a") as fh:
            fh.write("\n[worker] RETRY attempt 2/3\n" + REAL_CRASH_TAIL)
        assert wl["_crash_was_transient"](p, offset) is True

    def test_a_zero_offset_reads_from_the_start_of_a_short_log(self, wl, tmp_path):
        assert wl["_crash_was_transient"](
            _log(tmp_path, REAL_CRASH_TAIL), 0) is True


class TestBoundedTail:
    """The read is bounded, because the log of the worker this exists for
    can be many MB and the classification is always its last line."""

    def test_a_marker_in_the_tail_of_a_huge_log_is_found(self, wl, tmp_path):
        # 5 MB of noise then the real crash: the motivating case.
        big = "x" * (5 * 1024 * 1024) + "\n" + REAL_CRASH_TAIL
        assert wl["_crash_was_transient"](_log(tmp_path, big), 0) is True

    def test_only_the_bounded_tail_is_consulted(self, wl, tmp_path):
        # A marker further back than the bound is deliberately NOT found: the
        # host prints its classification as the LAST thing it writes, so a
        # label that far back belongs to earlier output, not to this crash.
        bound = wl["_TRANSIENT_TAIL_BYTES"]
        early = REAL_CRASH_TAIL + "y" * (bound * 2) + "\nplain traceback\n"
        assert wl["_crash_was_transient"](_log(tmp_path, early), 0) is False

    def test_the_bound_is_a_floor_not_a_ceiling_on_since(self, wl, tmp_path):
        # `since` always wins: an earlier attempt's label must never decide
        # this attempt, even when it falls inside the tail window.
        prefix = REAL_CRASH_TAIL
        p = _log(tmp_path, prefix + "deterministic KeyError\n")
        assert wl["_crash_was_transient"](p, len(prefix.encode())) is False

    def test_an_unreadable_log_is_not_transient(self, wl, tmp_path):
        assert wl["_crash_was_transient"](tmp_path / "absent.log", 0) is False

    def test_an_unknown_attempt_offset_fails_closed(self, wl, tmp_path):
        """A stat() failure must not admit an earlier attempt's label.

        The offset defaulted to 0 on OSError, which fails OPEN: the log is
        appended across attempts, so the classifier is handed output that
        belongs to a PREVIOUS attempt and its TRANSIENT marker decides THIS
        crash -- the contamination the offset exists to prevent. The tail
        bound does not save it, because the trailing window is read
        regardless and a short second attempt leaves the old marker inside
        it (AutoSDE).

        The log must exceed _TRANSIENT_TAIL_BYTES for this to bite: below
        that, a negative sentinel makes the seek raise and the OSError path
        already returns False, so a short log hides the defect.
        """
        bound = wl["_TRANSIENT_TAIL_BYTES"]
        # Attempt 1: padding, then the host's real verdict.
        attempt1 = ("[agent] working\n" * (bound // 10)) + REAL_CRASH_TAIL
        # Attempt 2 appends a DETERMINISTIC crash, a few lines only, so
        # attempt 1's marker still falls inside the trailing window.
        log = _log(tmp_path, attempt1 + "Traceback (most recent call last):\n"
                                        "KeyError: 'scope_id'\n")
        assert log.stat().st_size > bound, "log must exceed the tail bound"

        # With the true offset, attempt 1's label is correctly excluded.
        assert wl["_crash_was_transient"](
            log, len(attempt1.encode())) is False
        # With the offset UNKNOWN it must decline, not fall back to reading
        # the whole trailing window.
        assert wl["_crash_was_transient"](
            log, wl["_UNKNOWN_LOG_OFFSET"]) is False

    def test_the_sentinel_is_not_a_plausible_real_offset(self, wl):
        """It must be impossible for a genuine st_size to equal it."""
        assert wl["_UNKNOWN_LOG_OFFSET"] < 0

    def test_the_whole_log_is_not_materialized(self, wl, tmp_path):
        """The one assertion the behaviour tests above cannot make.

        Read-then-slice (`fh.read()[-4000:]`) and a bounded seek return the
        SAME verdict for every input, so every other test here passes against
        both and none of them catches the defect AutoSDE found. What differs
        is how much is pulled into memory: the motivating worker ran 15.7
        minutes and its output.log can be many MB, all of it materialized to
        keep the last few KB. So this measures the read itself.
        """
        bound = wl["_TRANSIENT_TAIL_BYTES"]
        big = "z" * (4 * 1024 * 1024) + "\n" + REAL_CRASH_TAIL
        p = _log(tmp_path, big)
        total = p.stat().st_size

        read_sizes = []
        real_open = open

        def counting_open(path, *a, **k):
            fh = real_open(path, *a, **k)
            if Path(path) == p:
                real_read = fh.read

                def read(*ra, **rk):
                    data = real_read(*ra, **rk)
                    read_sizes.append(len(data))
                    return data
                fh.read = read
            return fh

        ns = dict(wl)
        ns["open"] = counting_open
        ns["Path"] = Path
        exec(compile(_extract(WORKER_LOOP, _NAMES), str(WORKER_LOOP), "exec"), ns)
        assert ns["_crash_was_transient"](p, 0) is True

        got = max(read_sizes) if read_sizes else 0
        assert got <= bound + 64, (
            f"read {got} bytes of a {total}-byte log; the bound is {bound}. "
            "A read-then-slice implementation materializes the whole file.")

    def test_an_offset_past_the_end_finds_nothing(self, wl, tmp_path):
        """A truncated or rotated log must not throw or guess."""
        p = _log(tmp_path, REAL_CRASH_TAIL)
        assert wl["_crash_was_transient"](p, 10_000_000) is False


class TestTheRetryIsGuarded:
    """Source-level assertions on the branch, since the surrounding attempt
    loop needs a live graph. The guards are the part that makes retrying
    safe, so pin them rather than trusting the helper alone."""

    @pytest.fixture(scope="class")
    def branch(self, request):
        src = WORKER_LOOP.read_text()
        i = src.index('_log_metric("attempt_crash"')
        return src[i:i + 2600]

    def test_a_supervisor_sigterm_is_not_retried(self, branch):
        """SIGTERM is a graceful stop; retrying would fight the shutdown it
        is part of."""
        assert "not _shutdown" in branch

    def test_an_unkillable_child_is_not_retried(self, branch):
        """A child still in D state must not be respawned alongside itself."""
        assert "returncode is not None" in branch

    def test_the_retry_respects_the_attempt_cap(self, branch):
        assert "attempt < MAX_ATTEMPTS" in branch

    def test_an_exhausted_transient_crash_says_so_in_its_outcome(self, branch):
        """Otherwise the graph record reads as a permanent failure and sends
        the next reader to debug the task instead of the link."""
        assert "TRANSIENT" in branch
        assert "did not fail" in branch

    def test_the_pump_is_drained_before_the_log_is_read(self, branch):
        """_wait_child returns when the child exits, but the classification
        is the LAST line it wrote and may still be in the pipe."""
        pump = branch.index("_pump.join")
        read = branch.index("_crash_was_transient")
        assert pump < read, "the log is read before the pump is drained"

    def test_an_exhausted_transient_crash_is_not_telemetered_as_a_crash(self):
        """WorkerEnd must carry the transient verdict too, or the crash-rate
        signal counts a backend outage as a task defect."""
        src = WORKER_LOOP.read_text()
        i = src.index('if _transient:\n')
        end = src.index('_worker_end_emitted = True', i)
        worker_end = src[i:end]
        assert '"crashed_transient" if _transient' in worker_end

    def test_a_deterministic_crash_still_blocks_without_retrying(self):
        """The original behaviour must survive for the case it was right
        about — the fix adds a path, it does not remove one."""
        src = WORKER_LOOP.read_text()
        assert "break  # Non-zero exit" in src
        assert 'status="blocked"' in src
