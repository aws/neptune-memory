# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Compressed episode/audit file names keep the session id when the run-dir
slug contains a dot.

USI anonymous run dirs are named ``<task>.<session-hex>``, so the episode and
audit file is ``<task>.<hex>_s-<hex>.jsonl``. ``Path.with_suffix`` cuts the
name at the LAST dot, so the old ``_compress`` produced ``<task>.jsonl.gz``:
the ``_s-<session>`` part was lost and every run of a task collided (sandbox
live fire F4, 2026-10-20).
"""
import gzip
import os

import pytest

from neptune_memory import audit


def _close_audit(path):
    """Compress path as audit_close does: audit._compress reads the file
    through an fd its caller opened and checked."""
    fd = os.open(str(path), os.O_RDWR | os.O_NOFOLLOW)
    try:
        assert audit._compress(path, fd)
    finally:
        os.close(fd)


#: The two ways a file is compressed: an episode file by episode_close (under
#: the file's lock), an audit file by audit_close.
_COMPRESS = {"episodes": audit._compress_episode, "audit": _close_audit}

# base64 of http://localhost:42581/task/T-0000da1e (a synthetic task id).
DOTTED = "aHR0cDovL2xvY2FsaG9zdDo0MjU4MS90YXNrL1QtMDAwMGRhMWU.98ea1660320a_s-98ea1660320a"


@pytest.mark.parametrize("kind", ["episodes", "audit"])
def test_dotted_slug_keeps_session(tmp_path, kind):
    src = tmp_path / f"{DOTTED}.jsonl"
    src.write_text('{"a":1}\n')
    _COMPRESS[kind](src)
    assert not src.exists()
    gz = tmp_path / f"{DOTTED}.jsonl.gz"
    assert gz.exists(), sorted(p.name for p in tmp_path.iterdir())
    assert gzip.open(gz, "rt").read() == '{"a":1}\n'


@pytest.mark.parametrize("kind", ["episodes", "audit"])
def test_dotted_slug_rotation(tmp_path, kind):
    for i in range(2):
        src = tmp_path / f"{DOTTED}.jsonl"
        src.write_text(f'{{"i":{i}}}\n')
        _COMPRESS[kind](src)
    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == [f"{DOTTED}.1.jsonl.gz", f"{DOTTED}.jsonl.gz"], names


@pytest.mark.parametrize("kind", ["episodes", "audit"])
def test_plain_slug_unchanged(tmp_path, kind):
    src = tmp_path / "A1_s-59213f1b675b.jsonl"
    src.write_text("{}\n")
    _COMPRESS[kind](src)
    assert (tmp_path / "A1_s-59213f1b675b.jsonl.gz").exists()
