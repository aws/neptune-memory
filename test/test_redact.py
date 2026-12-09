# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""neptune_memory.redact — the output.log redactor (no graph, no mocks)."""
import pytest

from neptune_memory.redact import LineRedactor, redact_text

from _gh_tokens import leaked_windows, legacy_ghs, stateless_ghs

KEY_ID = "AKIA" + "ABCDEFGHIJKLMNOP"
TMP_KEY_ID = "ASIA" + "QRSTUVWXYZ234567"
SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
TOKEN = "IQoJb3JpZ2" + "luX2VjEJr" + "A" * 40


@pytest.mark.parametrize("line", [
    f"key={KEY_ID}",
    f"temporary {TMP_KEY_ID} in a message",
    f"aws_secret_access_key = {SECRET}",
    f'{{"SecretAccessKey": "{SECRET}", "Token": "{TOKEN}"}}',
    f"aws_session_token={TOKEN}",
    f"X-Amz-Security-Token: {TOKEN}",
])
def test_secrets_are_redacted(line):
    out = redact_text(line + "\n")
    for s in (KEY_ID, TMP_KEY_ID, SECRET, TOKEN):
        assert s not in out, out
    assert "[REDACTED]" in out


def test_names_survive_and_ordinary_text_is_untouched():
    out = redact_text(f"aws_secret_access_key = {SECRET}\nGraphSearch took 12 ms\n")
    assert out.startswith("aws_secret_access_key = [REDACTED]")
    assert out.endswith("GraphSearch took 12 ms\n")
    plain = "task=T-00008000 session=session/s-0123456789ab completed\n"
    assert redact_text(plain) == plain


def test_pem_block_removed_whole():
    pem = ("before\n-----BEGIN RSA " "PRIVATE KEY-----\nMIIEow" + "x" * 60 +
           "\nmore\n-----END RSA PRIVATE KEY-----\nafter\n")
    out = redact_text(pem)
    assert "MIIEow" not in out and "more" not in out
    assert out.startswith("before\n") and out.endswith("after\n")


def test_secret_split_across_chunks_is_still_redacted():
    data = f"leading text {KEY_ID} trailing\n".encode()
    red = LineRedactor()
    out = b"".join(red.feed(data[i:i + 3]) for i in range(0, len(data), 3)) + red.flush()
    assert KEY_ID.encode() not in out and b"[REDACTED]" in out


def test_long_line_without_newline_is_flushed_not_held():
    red = LineRedactor(max_pending=100)
    out = red.feed(b"." * 150)
    assert 0 < len(out) < 150            # most of it, minus the held tail
    assert len(out) + len(red.flush()) == 150


def test_secret_straddling_the_no_newline_flush_is_redacted():
    """A long line with no newline is flushed in pieces; a secret across the
    cut must still be matched."""
    red = LineRedactor(max_pending=1000)
    blob = b"x" * 990 + f"aws_session_token={TOKEN} rest".encode()
    out = b""
    for i in range(0, len(blob), 7):
        out += red.feed(blob[i:i + 7])
    out += red.flush()
    assert TOKEN.encode() not in out and b"[REDACTED]" in out


# ── review findings ─────────────────────────────────────────────

def _stream(data: bytes, chunk: int, max_pending: int = 65536, extra_values=()) -> bytes:
    red = (LineRedactor(max_pending=max_pending, extra_values=extra_values) if extra_values
           else LineRedactor(max_pending=max_pending))
    out = b"".join(red.feed(data[i:i + chunk]) for i in range(0, len(data), chunk))
    return out + red.flush()


@pytest.mark.parametrize("offset", range(0, 60, 3))
def test_secret_straddling_a_no_newline_cut_never_leaks(offset):
    """Cut points land everywhere across the secret (name, separator, value):
    a 64 KiB-style read of one huge no-newline line."""
    filler = b"y" * (2000 + offset)
    secret_part = f" aws_session_token={TOKEN} ".encode()
    blob = (filler + secret_part) * 3 + b"z" * 500
    out = _stream(blob, chunk=97, max_pending=1000)
    assert TOKEN.encode() not in out
    for k in range(16, len(TOKEN), 8):        # no fragment of it either
        assert TOKEN[:k].encode() not in out
        assert TOKEN[-k:].encode() not in out


@pytest.mark.parametrize("line", [
    f'"{{\\"SecretAccessKey\\": \\"{SECRET}\\"}}"',          # JSON inside a JSON string
    f"X-Amz-Security-Token={TOKEN[:20]}%2F{TOKEN[20:40]}%2B{TOKEN[40:]}",
    f"AWS_CONTAINER_AUTHORIZATION_TOKEN={TOKEN}",
    f"Authorization: Bearer {TOKEN}",
    f"curl -H 'authorization: {TOKEN}'",
])
def test_more_secret_spellings(line):
    out = redact_text(line + "\n")
    assert TOKEN[20:40] not in out and SECRET not in out and TOKEN not in out, out


def test_pem_that_never_ends_stops_hiding_output():
    lines = ["-----BEGIN " "PRIVATE KEY-----"] + [f"line {i}" for i in range(400)] + ["visible again"]
    out = redact_text("\n".join(lines) + "\n")
    assert "line 0\n" not in out and "visible again" in out
    assert "private key block never ended" in out


def test_result_line_survives_an_open_pem_block():
    text = ("-----BEGIN RSA " "PRIVATE KEY-----\nMIIsecret\n"
            '{"task_id": "T-00008000", "status": "success", "capture_failures": 0}\n')
    out = redact_text(text)
    assert "MIIsecret" not in out and '"capture_failures": 0' in out


def test_inline_pem_in_one_long_line():
    pem = ('{"k": "-----BEGIN ' 'PRIVATE KEY-----\\nMII' + "A" * 3000 +
           '\\n-----END PRIVATE KEY-----\\n", "after": 1}')
    out = _stream(pem.encode() + b"\n", chunk=512, max_pending=1000).decode()
    assert "MIIAAAA" not in out and '"after": 1' in out


def test_named_secret_in_an_unbreakable_run_is_dropped_across_feeds():
    """Name + value + more value chars with no break anywhere, longer
    than the held tail — the cut must not leave the value's tail in the clear."""
    long_value = ("Qk9PTV" * 2000)            # 12000 value chars, no separators
    blob = ("x_" * 10 + "aws_session_token=" + long_value + " after\n").encode()
    out = _stream(blob, chunk=1024, max_pending=2000)
    assert long_value[:16].encode() not in out
    assert long_value[-16:].encode() not in out
    assert b"Qk9PTVQk9PTV" not in out
    assert out.endswith(b" after\n")


def test_unbreakable_blob_without_a_name_is_kept():
    blob = ("Qk9PTV" * 2000 + "\n").encode()
    assert _stream(blob, chunk=1024, max_pending=2000) == blob


def test_pem_header_in_newline_free_stream_stops_hiding_after_a_bound():
    blob = b"-----BEGIN " b"PRIVATE KEY-----" + b"A" * 50000 + b" visible tail"
    out = _stream(blob, chunk=4096, max_pending=8192)
    assert b"visible tail" in out and b"never ended" in out
    assert b"A" * 1000 not in out[:out.find(b"never ended")]


@pytest.mark.parametrize("shift", range(0, 24))
def test_key_id_inside_an_unbreakable_run_across_a_forced_cut(shift):
    """A bare key id in a value-char run (no safe cut) must not be
    split by the forced cut."""
    run = ("ab/" * 3000)                      # value chars only: no safe cut
    # With 1024-byte feeds and max_pending 6000, forced cuts land at absolute
    # offsets 3144, 6216, ...: put the key across the second one.
    blob = (run[:6216 - 20 + shift] + "/" + KEY_ID + "/" + run).encode() + b"\n"
    out = _stream(blob, chunk=1024, max_pending=6000)
    assert KEY_ID.encode() not in out
    for k in range(4, 20):
        assert KEY_ID[k:].encode() not in out, k


# Kiro API keys (KIRO_API_KEY) — built at runtime so no literal key is in the repo.
KIRO_KEY = "ksk_" + "Ab3dEf6hIj9kLm2nOp5qRs8tUv1wXy4z"


@pytest.mark.parametrize("line", [
    f"KIRO_API_KEY={KIRO_KEY}",
    f"bare {KIRO_KEY} in env output",
    f'{{"env": {{"KIRO_API_KEY": "{KIRO_KEY}"}}}}',
])
def test_kiro_api_key_is_redacted(line):
    out = redact_text(line + "\n")
    assert KIRO_KEY not in out and KIRO_KEY[4:] not in out, out
    assert "[REDACTED]" in out


def test_short_ksk_word_is_untouched():
    assert redact_text("ksk_abc and ksk_ alone\n") == "ksk_abc and ksk_ alone\n"


def test_cut_never_lands_between_ksk_prefix_and_value():
    # A key is one value run ('_' is a value char), so a streaming cut never
    # releases "ksk_" without the value that follows it.
    from neptune_memory.redact import _safe_cut
    buf = b"x " * 50 + KIRO_KEY.encode() + b" tail"
    start = buf.index(b"ksk_")
    for limit in range(start + 5, start + len(KIRO_KEY)):
        c = _safe_cut(buf, limit)
        assert not buf[:c].endswith(b"ksk_"), (limit, c)
        assert c <= start


def test_kiro_key_split_across_feeds_is_redacted():
    out = _stream(f"KIRO_API_KEY={KIRO_KEY}\n".encode(), chunk=3)
    assert KIRO_KEY[4:].encode() not in out


def _assert_no_kiro_fragment(out: bytes):
    body = KIRO_KEY[4:]
    for k in range(0, len(body) - 3):
        assert body[k:k + 4].encode() not in out, (k, out[-200:])


@pytest.mark.parametrize("shift", range(0, len(KIRO_KEY) + 4))
def test_kiro_key_inside_an_unbreakable_run_across_a_forced_cut(shift):
    """The forced-cut fallback must not split a ksk_ key, whose
    mixed-case body the key-id no-split rule does not cover."""
    run = "ab/" * 3000                         # value chars only: no safe cut
    blob = (run[:6216 - len(KIRO_KEY) + shift] + KIRO_KEY + "/" + run).encode() + b"\n"
    _assert_no_kiro_fragment(_stream(blob, chunk=1024, max_pending=6000))


@pytest.mark.parametrize("chunk", [1, 7, 64, 1024])
def test_kiro_key_at_buffer_start_across_a_forced_cut(chunk):
    # A key that starts the pending buffer and runs past the forced cut:
    # emitted redacted whole, and no continuation leaks in later feeds.
    blob = ("ab/" * 40 + KIRO_KEY + KIRO_KEY[4:] * 3 + "/" + "ab/" * 40).encode() + b"\n"
    _assert_no_kiro_fragment(_stream(blob, chunk=chunk, max_pending=48))


# ── Slack / GitHub tokens (Slack bridge posts through this redactor) ───────
@pytest.mark.parametrize("token", [
    "xox" "b-1234567890-0987654321-AbCdEfGhIjKlMnOp",
    "xox" "p-1234567890-AbCdEfGhIjKl",
    "xox" "e-1-AbCdEfGhIjKlMnOpQrStUv",   # refresh token
    "xox" "c-1234567890-AbCdEfGhIjKl",    # client token
    "xa" "pp-1-A0123456789-0123456789-abcdef",
    "ghp_" + "a1B2" * 9,
    "github_pat_11ABCDEFG0" + "x" * 30,
])
def test_slack_and_github_tokens_are_redacted(token):
    out = redact_text(f"my token is {token} ok\n")
    assert token not in out and "[REDACTED]" in out and out.endswith(" ok\n")


@pytest.mark.parametrize("text", ["xoxb-short", "the ghp_ prefix", "proxoxb-", "xapp-"])
def test_token_lookalikes_are_untouched(text):
    assert redact_text(text + "\n") == text + "\n"


def test_slack_token_split_across_feeds_is_redacted():
    tok = "xox" "b-1234567890-0987654321-AbCdEfGhIjKlMnOp"
    r = LineRedactor()
    out = r.feed(f"a {tok[:12]}".encode()) + r.feed(f"{tok[12:]} b\n".encode()) + r.flush()
    assert tok.encode() not in out and b"[REDACTED]" in out


@pytest.mark.parametrize("tok", ["xox" "b-1234567890-0987654321-AbCdEfGhIjKlMnOp",
                                 "ghp_" + "a1B2c3D4" * 5])
@pytest.mark.parametrize("shift", range(-40, 41, 8))
def test_token_inside_an_unbreakable_run_across_a_forced_cut(tok, shift):
    # The forced-cut fallback must not split a
    # Slack or GitHub token any more than a Kiro key.
    run = "ab/" * 3000                         # value chars only: no safe cut
    blob = (run[:6216 - len(tok) + shift] + "/" + tok + "/" + run).encode() + b"\n"   # "/": word boundary
    out = _stream(blob, chunk=1024, max_pending=6000)
    for i in range(0, len(tok) - 12):
        assert tok[i:i + 12].encode() not in out, (shift, tok[i:i + 12])


# ── Exact known values (the trusted shard redacts the key it holds) ──────
# A key value that has no self-identifying shape (not ksk_, not a key id):
# the shard entrypoint passes the exact value it holds, and the redactor
# removes it wherever it appears. Built at runtime; no literal key here.
EXACT_KEY = "Qm7" + "-not-a-ksk-shape-" + "Zx41Vb8Np2Lw6Hc"


@pytest.mark.parametrize("line", [
    f"KIRO_API_KEY={EXACT_KEY}",
    f"bare {EXACT_KEY} in a message",
    f'{{"key": "{EXACT_KEY}"}}',
    f"prefix{EXACT_KEY}suffix",
])
def test_exact_non_ksk_key_value_redacted(line):
    r = LineRedactor(extra_values=(EXACT_KEY,))
    out = (r.feed((line + "\n").encode()) + r.flush()).decode()
    assert EXACT_KEY not in out and "[REDACTED]" in out, out


def test_exact_value_is_not_redacted_without_being_named():
    # Without the value the shape-based rules leave it alone: this is why
    # the shard must pass the exact value.
    assert EXACT_KEY in redact_text(f"bare {EXACT_KEY} in a message\n")


@pytest.mark.parametrize("chunk", [1, 3, 7, 64])
def test_exact_value_split_across_feeds_is_redacted(chunk):
    out = _stream(f"say {EXACT_KEY} done\n".encode(), chunk=chunk,
                  extra_values=(EXACT_KEY,))
    assert EXACT_KEY.encode() not in out and b"[REDACTED]" in out


def _assert_no_exact_fragment(out: bytes, value: str = EXACT_KEY, width: int = 8):
    for k in range(0, len(value) - width + 1):
        assert value[k:k + width].encode() not in out, (k, out[-200:])


@pytest.mark.parametrize("shift", range(0, len(EXACT_KEY) + 4))
def test_exact_value_across_a_forced_cut_never_leaks_a_fragment(shift):
    # No newline and no safe cut nearby: the forced cut must not release
    # any prefix of the value.
    run = "ab/" * 3000
    blob = (run[:6216 - len(EXACT_KEY) + shift] + EXACT_KEY + "/" + run).encode() + b"\n"
    _assert_no_exact_fragment(_stream(blob, chunk=1024, max_pending=6000,
                                      extra_values=(EXACT_KEY,)))


@pytest.mark.parametrize("shift", range(-24, 25, 3))
def test_exact_value_with_spaces_across_a_safe_cut_never_leaks_a_fragment(shift):
    # A value can hold characters a safe cut may land on (here a space).
    value = "Lp3 Wq8 Er5 Ty1 Ui9 Op2"
    filler = "word " * 2000
    blob = (filler[:3000 + shift] + value + " " + filler).encode() + b"\n"
    _assert_no_exact_fragment(_stream(blob, chunk=512, max_pending=1000, extra_values=(value,)),
                              value=value, width=7)


@pytest.mark.parametrize("bad", ["", "short", None, 123])
def test_extra_values_must_be_long_strings(bad):
    with pytest.raises((ValueError, TypeError)):
        LineRedactor(extra_values=(bad,))


# ── stateless GitHub App installation tokens (ghs_<APPID>_<JWT>) ───────────
# GitHub's default since 2026-10-02: an "_" after the numeric app id and a
# dotted JWT, about 520 characters. The old rule stopped at that "_" (6
# characters, under its 20 minimum) and let the whole token through.
GHS_STATELESS = stateless_ghs()


def test_bare_stateless_ghs_is_fully_masked():
    out = redact_text(f"fetch failed with {GHS_STATELESS} done\n")
    assert leaked_windows(GHS_STATELESS, out) == [], out
    assert out == "fetch failed with [REDACTED] done\n"


@pytest.mark.parametrize("line", [
    "token={tok}",
    '{{"token": "{tok}"}}',
    "Authorization: Bearer {tok}",
    "x-access-token {tok}",
])
def test_named_stateless_ghs_is_fully_masked(line):
    out = redact_text(line.format(tok=GHS_STATELESS) + "\n")
    assert leaked_windows(GHS_STATELESS, out) == [], out
    assert "[REDACTED]" in out


def test_stateless_ghs_split_across_feeds_is_fully_masked():
    r = LineRedactor(max_pending=256)
    out = (r.feed(f"push failed {GHS_STATELESS[:200]}".encode())
           + r.feed(f"{GHS_STATELESS[200:]} retrying\n".encode()) + r.flush()).decode()
    assert leaked_windows(GHS_STATELESS, out) == [], out
    assert out == "push failed [REDACTED] retrying\n"


@pytest.mark.parametrize("chunk", [17, 64, 200])
def test_stateless_ghs_across_a_forced_cut_is_fully_masked(chunk):
    # No newline until the end: the line outgrows max_pending, so the
    # redactor must cut, and it must never cut inside the token.
    blob = ("log " * 20 + GHS_STATELESS + " done" + " tail" * 20 + "\n").encode()
    out = _stream(blob, chunk=chunk, max_pending=256).decode()
    assert leaked_windows(GHS_STATELESS, out) == [], (chunk, out)
    assert "[REDACTED]" in out and out.endswith(" tail\n")


def test_legacy_ghs_is_still_masked():
    tok = legacy_ghs()
    assert len(tok) == 40
    out = redact_text(f"installation token {tok} ok\n")
    assert out == "installation token [REDACTED] ok\n"


def test_trailing_sentence_dot_after_stateless_ghs_is_kept():
    out = redact_text(f"token was {GHS_STATELESS}. retrying\n")
    assert out == "token was [REDACTED]. retrying\n"
