# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fake GitHub tokens for redaction tests, built at runtime (no token literal).

A stateless GitHub App installation token (GitHub's default since 2026-10-02)
is ``ghs_<APPID>_<header>.<payload>.<signature>``: a JWT after the numeric
app id, about 520 characters. ``stateless_ghs()`` returns one of about 514
characters whose segments are base64url and contain ``-`` and ``_``.
"""
from __future__ import annotations

import base64
import hashlib


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _filler(n: int, salt: bytes) -> bytes:
    """n deterministic pseudo-random bytes."""
    out, block = b"", salt
    while len(out) < n:
        block = hashlib.sha256(block).digest()
        out += block
    return out[:n]


def stateless_ghs(app_id: str = "123456") -> str:
    header = _b64url(b'{"alg":"RS256","typ":"JWT"}')
    payload = _b64url(b'{"iss":"' + app_id.encode() + b'","x":"' + _filler(69, b"p") + b'"}')
    signature = _b64url(_filler(256, b"s"))
    token = "gh" + "s_" + app_id + "_" + ".".join((header, payload, signature))
    body = token[len("ghs_" + app_id + "_"):]
    assert token.count(".") == 2 and "-" in body and "_" in body, token
    assert 500 <= len(token) <= 530, len(token)
    return token


def legacy_ghs() -> str:
    """A legacy 40-character installation token (ghs_ + 36 alphanumerics)."""
    return "gh" + "s_" + "Lm2Qx9" * 6


def leaked_windows(token: str, out: str, width: int = 8) -> list[str]:
    """Every width-character slice of token still present in out."""
    return [token[i:i + width] for i in range(len(token) - width + 1)
            if token[i:i + width] in out]
