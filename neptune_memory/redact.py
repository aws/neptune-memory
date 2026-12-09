# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Line redaction for worker logs (output.log) — no heavy imports.

Used by bin/worker-loop (every byte a worker backend writes to output.log
passes through ``LineRedactor``) and by ci/fargate/worker_logs.py before
worker logs leave the container. Covered: AWS key ids; Kiro API keys (ksk_);
AWS secret, session and container-authorization values next to their names
(plain, quoted, JSON-escaped or URL-encoded); Authorization / Bearer tokens; PEM private
keys, as lines or inline; Slack and GitHub tokens; JSON Web Tokens;
cookie-jar line values; and exact values the caller names
(``LineRedactor(extra_values=...)``: a key with no self-identifying shape, used by
the trusted shard entrypoint). Also used by the Slack
bridge on every message it posts. Graph content is redacted separately at the upload
boundary (graph._redact_secrets).
"""
from __future__ import annotations

import re

REDACTED = "[REDACTED]"
_R = REDACTED.encode()

_KEY_ID = re.compile(rb"\b(?:AKIA|ASIA|AIDA|AROA|ANPA|AGPA|ANVA|APKA)[A-Z0-9]{16}\b")
# Kiro API keys (KIRO_API_KEY): ksk_ + alphanumerics, matched with no name
# needed, so a bare key in `env` output or a JSON blob is caught too.
_KIRO_KEY = re.compile(rb"ksk_[A-Za-z0-9]{8,}")
# Slack tokens (bot/user/app/refresh/config: xoxb-, xoxp-, xapp-, ...) and
# GitHub tokens (ghp_/gho_/ghu_/ghs_/ghr_, github_pat_): self-identifying, so
# matched with no name. A stateless installation token (ghs_<APPID>_<JWT>,
# about 520 characters, GitHub's default since 2026-10-02) has an "_" after
# the app id and dots in its JWT, so the body allows "_" and "-" and takes
# dot-joined segments; a trailing sentence dot is kept. The Slack bridge
# posts agent text through this redactor, and its own bot token lives in the
# environment of every hook.
# JSON Web Tokens (header.payload.signature, both JSON parts base64url of
# '{"' = eyJ) are self-identifying too.
_TOKEN = re.compile(rb"\b(?:xox[a-z]-[A-Za-z0-9-]{10,}|xapp-[A-Za-z0-9-]{10,}"
                    rb"|gh[pousr]_[A-Za-z0-9_-]{20,}(?:\.[A-Za-z0-9_-]+)*"
                    rb"|github_pat_[A-Za-z0-9_]{20,}"
                    rb"|eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*)")
# A Netscape cookie-jar line (curl, browser cookie exports): domain, flag,
# path, secure, expiry, name, value, tab-separated. The value is a live
# session cookie; the six fields before it stay readable. The value has no
# marker of its own, so a forced cut on an over-long cookie line drops the
# rest of that line (LineRedactor._dropping_line) instead of cutting in it.
_COOKIE_PREFIX = (rb"((?:#HttpOnly_)?[A-Za-z0-9.-]+\t(?:TRUE|FALSE)\t[^\t\n]*"
                  rb"\t(?:TRUE|FALSE)\t\d+\t[^\t\n]+\t)")
_COOKIE_JAR = re.compile(rb"(?m)^" + _COOKIE_PREFIX + rb"[^\t\r\n]+")
_COOKIE_LINE_START = re.compile(_COOKIE_PREFIX)
# Keys matched with no name: a forced cut must never land inside one.
_SELF_ID = re.compile(_KIRO_KEY.pattern + rb"|" + _TOKEN.pattern)
# Characters a secret value can contain — a cut is never made inside a run
# of these, so a value is never split across two emitted pieces.
_VALUE = rb"A-Za-z0-9/+=%._~-"
# Specific names match with any prefix (MY_AWS_SESSION_TOKEN=, xaws_secret...);
# the generic ones need a word boundary so "next_token" stays readable.
_NAMES = (rb"(?:aws_secret_access_key|secret_?access_?key|aws_session_token|session_?token"
          rb"|x-amz-security-token|aws_container_authorization_token|authorization_token)"
          rb"|\b(?:authorization|\"token\"|token)")
# name, separator (quotes may be JSON-escaped), optional "Bearer ", value.
_SEP = rb"\s*\\?[\"']?\s*[:=]\s*\\?[\"']?\s*(?:bearer\s+)?"
_KEY_CHARS = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
_VALUE_CHARS = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789/+=%._~-")
_NAMED_SECRET = re.compile(rb"(?i)(" + _NAMES + rb")(" + _SEP + rb")([" + _VALUE + rb"]{16,})")
_BEARER = re.compile(rb"(?i)(\bbearer\s+)([" + _VALUE + rb"]{16,})")
# A name and separator with no value yet — the value may be in the next feed.
_NAME_AT_END = re.compile(rb"(?i)(?:" + _NAMES + rb")" + _SEP + rb"$")
_PEM_BEGIN = re.compile(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_PEM_END = re.compile(rb"-----END [A-Z0-9 ]*PRIVATE KEY-----")
_PEM_MAX_LINES = 200          # a PEM block that never closes stops hiding output
_PEM_MAX_BYTES = 32768        # ... after this many lines or bytes (newline-free input)
_KEEP_TAIL = 4096             # held back when a no-newline line is flushed
_RESULT_LINE = re.compile(rb'^\s*\{"task_id":')   # a worker's result line always passes


#: Shortest exact value a caller may name; a shorter one would redact
#: ordinary words.
MIN_EXACT_VALUE = 8


def _exact_pattern(values) -> "re.Pattern[bytes] | None":
    """One regex matching any of ``values`` (longest first), or None."""
    encoded = []
    for v in values:
        if not isinstance(v, str):
            raise TypeError("extra_values holds strings only")
        if len(v) < MIN_EXACT_VALUE:
            raise ValueError(f"an exact value must be at least {MIN_EXACT_VALUE} characters")
        encoded.append(v.encode("utf-8"))
    if not encoded:
        return None
    encoded = sorted(set(encoded), key=len, reverse=True)
    return re.compile(b"|".join(re.escape(v) for v in encoded))


def redact_line(line: bytes, exact: "re.Pattern[bytes] | None" = None) -> bytes:
    """Redact one complete chunk of text (a line, or a whole file).

    ``exact`` (from ``LineRedactor(extra_values=...)``) also removes known
    secret values that have no self-identifying shape, e.g. a model key
    that is not ``ksk_``-shaped. It runs first, so a
    shape rule can never rewrite part of a known value and leave the rest.
    """
    if exact is not None:
        line = exact.sub(_R, line)
    line = _KEY_ID.sub(_R, line)
    line = _KIRO_KEY.sub(_R, line)
    line = _TOKEN.sub(_R, line)
    line = _COOKIE_JAR.sub(lambda m: m.group(1) + _R, line)
    line = _NAMED_SECRET.sub(lambda m: m.group(1) + m.group(2) + _R, line)
    return _BEARER.sub(lambda m: m.group(1) + _R, line)


def _safe_cut(buf: bytes, limit: int) -> int:
    """Largest cut <= limit that splits no value run and leaves no secret
    name dangling at the end of the emitted part; 0 if there is none."""
    floor = max(0, limit - _KEEP_TAIL)
    c = limit
    while c > floor:
        if buf[c - 1] not in _VALUE_CHARS and not _NAME_AT_END.search(buf[max(0, c - 128):c]):
            return c
        c -= 1
    return 0


class LineRedactor:
    """Streaming redactor: feed bytes, get redacted bytes back.

    Complete lines are redacted whole. A line with no newline that grows past
    ``max_pending`` is emitted only up to a safe cut (never inside a value,
    never between a secret's name and its value), keeping a tail for the next
    feed. PEM private keys are dropped from BEGIN to END — on lines or inline
    — and a block that never ends stops hiding output after
    _PEM_MAX_LINES lines. A worker's JSON result line is never dropped.
    """

    def __init__(self, max_pending: int = 65536, extra_values=()):
        self._pending = b""
        self._dropping_value = False   # inside a named secret's value run
        self._dropping_line = False    # inside an over-long cookie-jar line
        self._at_line_start = True     # _pending begins at the start of a line
        self._in_pem = False
        self._pem_lines = 0
        self._pem_bytes = 0
        self._max = max_pending
        # Exact secret values the caller holds: redacted wherever they
        # appear, and never split by a forced or safe cut.
        self._exact = _exact_pattern(extra_values)
        self._exact_values = tuple(sorted({v.encode("utf-8") for v in extra_values},
                                          key=len, reverse=True))

    def _exact_safe(self, buf: bytes, cut: int) -> int:
        """``cut`` moved back so the emitted part never ends with a prefix
        (or a straddled part) of an exact value; 0 when there is no such cut."""
        changed = True
        while changed and cut > 0:
            changed = False
            for v in self._exact_values:
                for k in range(min(len(v) - 1, cut), 0, -1):
                    if buf[cut - k:cut] == v[:k]:
                        cut -= k
                        changed = True
                        break
                if changed:
                    break
        return cut

    def _text(self, chunk: bytes) -> bytes:
        """Redact a chunk that may start or end a PEM block mid-chunk."""
        out = []
        while chunk:
            if self._in_pem:
                if _RESULT_LINE.match(chunk):
                    self._in_pem = False
                    continue
                m = _PEM_END.search(chunk)
                if not m:
                    self._pem_lines += chunk.count(b"\n")
                    self._pem_bytes += len(chunk)
                    if self._pem_lines > _PEM_MAX_LINES or self._pem_bytes > _PEM_MAX_BYTES:
                        self._in_pem = False
                        out.append(_R + b" (private key block never ended)\n")
                    return b"".join(out)
                self._in_pem = False
                chunk = chunk[m.end():]
                continue
            m = _PEM_BEGIN.search(chunk)
            if not m:
                out.append(redact_line(chunk, self._exact))
                break
            out.append(redact_line(chunk[:m.start()], self._exact) + _R + b" (private key)")
            self._in_pem, self._pem_lines, self._pem_bytes = True, 0, 0
            chunk = chunk[m.end():]
        return b"".join(out)

    def feed(self, data: bytes) -> bytes:
        if self._dropping_line:
            # Continue dropping the cookie-jar line cut off by the last flush;
            # its newline is kept so the line structure stays.
            i = data.find(b"\n")
            if i < 0:
                return b""
            self._dropping_line = False
            data = data[i:]
        if self._dropping_value:
            # Continue dropping the secret value cut off by the last flush.
            i = 0
            while i < len(data) and data[i] in _VALUE_CHARS:
                i += 1
            if i == len(data):
                return b""
            self._dropping_value = False
            data = data[i:]
        self._pending += data
        out = []
        i = self._pending.rfind(b"\n")
        if i >= 0:
            lines, self._pending = self._pending[:i + 1], self._pending[i + 1:]
            self._at_line_start = True
            for line in lines.splitlines(keepends=True):
                was_in_pem = self._in_pem
                red = self._text(line)
                if was_in_pem and not self._in_pem and not red.endswith(b"\n"):
                    red += b"\n"          # keep the line structure after a PEM end
                out.append(red)
        if len(self._pending) > self._max and self._at_line_start:
            m = _COOKIE_LINE_START.match(self._pending)
            if m:
                out.append(self._text(m.group(1)) + _R)
                self._pending = b""
                self._dropping_line = True
                return b"".join(out)
        if len(self._pending) > self._max:
            self._at_line_start = False
            limit = len(self._pending) - min(_KEEP_TAIL, self._max // 2)
            cut = _safe_cut(self._pending, limit)
            if cut and self._exact_values:
                cut = self._exact_safe(self._pending, cut)
            if cut:
                out.append(self._text(self._pending[:cut]))
                self._pending = self._pending[cut:]
            else:
                # One unbroken value-like run longer than the tail (names,
                # "_" and "=" are value characters too). Cut at the limit;
                # if a named secret's value runs up to the cut (or only its
                # name and separator are before it), the value continues
                # past the cut: drop it until a non-value character.
                # A key id is 20 [A-Z0-9] chars: cut where a neighbour is not
                # one of those, so the cut can never split a key id. (A longer
                # all-[A-Z0-9] run has no word boundary inside, so it holds no
                # key id and any cut in it is safe.)
                buf = self._pending
                c = limit
                while c > max(1, limit - 64) and buf[c - 1] in _KEY_CHARS and buf[c] in _KEY_CHARS:
                    c -= 1
                limit = c
                # A Kiro key (ksk_ + mixed-case alphanumerics), Slack or
                # GitHub token is not covered by the key-id rule: never cut
                # inside one. Cut at its start;
                # if it starts the buffer, cut after it, and if it runs to the
                # end of the buffer its continuation is dropped like a value.
                ksk_runs_on = False
                for m in _SELF_ID.finditer(buf):
                    if m.start() >= limit:
                        break
                    if m.start() < limit < m.end():
                        if m.start() > 0:
                            limit = m.start()
                        else:
                            limit = m.end()
                            ksk_runs_on = m.end() == len(buf)
                        break
                if self._exact_values:
                    # Never release part of an exact value. A value that
                    # starts the buffer and is complete is emitted whole
                    # (redacted); an incomplete one waits for more input.
                    safe = self._exact_safe(buf, limit)
                    if safe == 0:
                        m = self._exact.match(buf)
                        safe = m.end() if m is not None else 0
                    limit = safe
                head = self._pending[:limit]
                last = None
                for m in _NAMED_SECRET.finditer(head):
                    last = m
                in_value = (ksk_runs_on
                            or (last is not None and last.end() == len(head))
                            or bool(_NAME_AT_END.search(head[-128:])))
                emitted = self._text(head)
                if in_value and not emitted.endswith(_R):
                    emitted += _R
                out.append(emitted)
                rest = self._pending[limit:]
                if in_value:
                    j = 0
                    while j < len(rest) and rest[j] in _VALUE_CHARS:
                        j += 1
                    if j == len(rest):
                        self._dropping_value = True
                        rest = b""
                    else:
                        rest = rest[j:]
                self._pending = rest
        return b"".join(out)

    def flush(self) -> bytes:
        self._dropping_value = False
        self._dropping_line = False
        self._at_line_start = True
        rest, self._pending = self._pending, b""
        return self._text(rest) if rest else b""


def redact_text(text: str) -> str:
    r = LineRedactor()
    return (r.feed(text.encode("utf-8", "replace")) + r.flush()).decode("utf-8", "replace")
