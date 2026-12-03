# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The backfill's language model settings survive, and are set from, the app's Settings.

Incident 2026-11-29 15:19 UTC: a settings save from the app page rewrote
``config.json`` through ``nmcore.save_config``, which kept only
``DEFAULT_CONFIG`` keys plus three operational extras. It deleted
``construer_model_id``, ``construer_account``, ``construer_region`` and
``construal_concurrency``, which ``neptune_memory.backfill.construer_select``
reads from that same file, so every later backfill attempt stopped at once
with ``[config] the language model for the backfill is not set up on this
computer``.

This suite pins:

* a save whose payload lacks those keys keeps them, and keeps any other key
  already in the file that the app does not manage;
* the keys the app manages still update, and still clear on request;
* ``PUT /settings`` sets the backfill model fields with the same rules the
  backfill applies (``construer_bedrock.check_config``,
  ``construal.concurrency``) and never stores a value they would refuse;
* what the route stores is what ``construer_select.load_config`` reads back.

@module test.test_settings_construer
"""

from __future__ import annotations

import asyncio
import json
import sys
import types
from pathlib import Path

import pytest

try:  # aiohttp ships only in the gateway's venv; the handlers use three names.
    from aiohttp import web as _web  # noqa: F401
except ImportError:
    class _Resp:
        def __init__(self, *, text="", status=200):
            self.text, self.status = text, status

    _stub = types.SimpleNamespace(Response=_Resp, Request=object, json_response=lambda p, status=200:
                                  _Resp(text=json.dumps(p), status=status))
    sys.modules.update({"aiohttp": types.SimpleNamespace(web=_stub), "aiohttp.web": _stub})

from backend import routes as R  # noqa: E402

NM = R.nmcore

MODEL = "us.anthropic.claude-sonnet-4-5-20250929-v1:0"
ACCOUNT = "111122223333"
CONSTRUER = {
    "construer_model_id": MODEL,
    "construer_account": ACCOUNT,
    "construer_region": "us-west-2",
    "construal_concurrency": 2,
    "construer_max_tokens": 24576,
}


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    d = tmp_path / "data"
    d.mkdir()
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(d))
    return d


def _seed(data_dir: Path, **extra) -> None:
    """A config file as the live one looked before the incident save."""
    doc = {**NM.DEFAULT_CONFIG, "aws_profile": "dev", **CONSTRUER, **extra}
    (data_dir / "config.json").write_text(json.dumps(doc), encoding="utf-8")


def _on_disk(data_dir: Path) -> dict:
    return json.loads((data_dir / "config.json").read_text(encoding="utf-8"))


def _put(body: dict) -> tuple[int, dict]:
    req = types.SimpleNamespace(query={})

    async def _json():
        return body

    req.json = _json
    resp = asyncio.run(R.put_config(req, None))
    return resp.status, json.loads(resp.text)


# ---------------------------------------------------------------------------
# save_config: merge over the file, never delete a key it does not manage
# ---------------------------------------------------------------------------


def test_save_without_the_construer_keys_keeps_them(data_dir):
    """The incident: a payload that does not carry the backfill model keys."""
    _seed(data_dir)
    assert NM.save_config({**NM.DEFAULT_CONFIG, "aws_profile": "dev", "capture_enabled": False})
    disk = _on_disk(data_dir)
    for key, value in CONSTRUER.items():
        assert disk.get(key) == value, key
    assert disk["capture_enabled"] is False


def test_save_keeps_an_unknown_key_already_in_the_file(data_dir):
    _seed(data_dir, hand_edited_note="keep me")
    assert NM.save_config({"graph_id": "g-abcd1234"})
    disk = _on_disk(data_dir)
    assert disk["hand_edited_note"] == "keep me"
    assert disk["graph_id"] == "g-abcd1234"


def test_save_still_updates_and_clears_managed_keys(data_dir):
    _seed(data_dir, aws_profile="old", s3_bucket="b1")
    assert NM.save_config({"aws_profile": "", "construer_region": "us-east-1",
                           "construal_concurrency": None, "s3_bucket": ""})
    disk = _on_disk(data_dir)
    assert disk["aws_profile"] == ""
    assert disk["construer_region"] == "us-east-1"
    # A cleared extra is REMOVED: "" for construal_concurrency would be a bad
    # value the backfill refuses, where absent means the default (1).
    assert "construal_concurrency" not in disk
    assert "s3_bucket" not in disk
    assert disk["construer_model_id"] == MODEL


def test_save_leaves_an_unreadable_file_alone(data_dir):
    """Merging over a file that will not parse would see no keys and drop
    them all, the incident by another route."""
    half = '{"construer_model_id": "' + MODEL + '", "construer_acc'
    (data_dir / "config.json").write_text(half, encoding="utf-8")
    assert NM.save_config({**NM.DEFAULT_CONFIG, "capture_enabled": False}) is False
    assert (data_dir / "config.json").read_text(encoding="utf-8") == half
    status, res = _put({"capture_enabled": False})
    assert status == 500 and "unreadable" in res["error"], res
    assert (data_dir / "config.json").read_text(encoding="utf-8") == half


def test_concurrent_saves_keep_each_others_file_only_keys(data_dir, monkeypatch):
    """The read and the write are one step under the state lock: a save that
    read the file before another save wrote it must not write its stale copy
    over the other's change."""
    import threading

    _seed(data_dir)
    real_read = NM.read_json_checked
    first_read = threading.Event()
    release = threading.Event()

    def slow_read(path):
        out = real_read(path)
        if threading.current_thread().name == "a" and not first_read.is_set():
            first_read.set()
            release.wait(5)
        return out

    monkeypatch.setattr(NM, "read_json_checked", slow_read)
    a = threading.Thread(name="a", target=NM.save_config, args=({"capture_enabled": False},))
    b = threading.Thread(name="b", target=NM.save_config, args=({"construer_region": "us-east-2"},))
    a.start()
    assert first_read.wait(5)
    b.start()
    b.join(0.3)
    release.set()
    a.join(5)
    b.join(5)
    disk = _on_disk(data_dir)
    assert disk["capture_enabled"] is False
    assert disk["construer_region"] == "us-east-2"


def test_save_does_not_bring_in_an_unknown_key_from_the_payload(data_dir):
    _seed(data_dir)
    assert NM.save_config({**NM.load_config(), "injected": "no"})
    assert "injected" not in _on_disk(data_dir)


# ---------------------------------------------------------------------------
# PUT /settings
# ---------------------------------------------------------------------------


def test_put_without_the_construer_fields_keeps_them(data_dir):
    _seed(data_dir)
    status, res = _put({"capture_enabled": False})
    assert status == 200, res
    disk = _on_disk(data_dir)
    for key, value in CONSTRUER.items():
        assert disk.get(key) == value, key
    assert res["config"]["construer_model_id"] == MODEL


def test_put_sets_the_construer_fields(data_dir):
    _seed(data_dir)
    status, res = _put({"construer_model_id": " us.amazon.nova-pro-v1:0 ",
                        "construer_account": "987654321098",
                        "construer_region": "us-east-1",
                        "construal_concurrency": "3"})
    assert status == 200, res
    disk = _on_disk(data_dir)
    assert disk["construer_model_id"] == "us.amazon.nova-pro-v1:0"
    assert disk["construer_account"] == "987654321098"
    assert disk["construer_region"] == "us-east-1"
    assert disk["construal_concurrency"] == 3
    assert res["config"]["construal_concurrency"] == 3


def test_put_with_an_empty_field_clears_it(data_dir):
    _seed(data_dir)
    status, res = _put({"construer_region": "", "construal_concurrency": ""})
    assert status == 200, res
    disk = _on_disk(data_dir)
    assert "construer_region" not in disk
    assert "construal_concurrency" not in disk
    assert disk["construer_model_id"] == MODEL
    # The response is what the page puts in its draft: no null placeholders.
    assert None not in res["config"].values()


@pytest.mark.parametrize("field,value,needle", [
    ("construer_model_id", "anthropic.claude-sonnet-4-5-20250929-v1:0", "us.<vendor>.<model>"),
    ("construer_model_id", "global.anthropic.claude-sonnet-4-5-20250929-v1:0", "us.<vendor>.<model>"),
    ("construer_model_id", "us.anthropic.claude`id`", "us.<vendor>.<model>"),
    ("construer_model_id", "us.a." + "x" * 300, "us.<vendor>.<model>"),
    ("construer_account", "12345", "12 digits"),
    ("construer_region", "eu-west-1", "US region"),
    ("construer_region", "us-west-2; rm", "US region"),
    ("construal_concurrency", 0, "1 to 4"),
    ("construal_concurrency", 5, "1 to 4"),
    ("construal_concurrency", "two", "1 to 4"),
    ("construal_concurrency", True, "1 to 4"),
    ("construal_concurrency", 2.5, "1 to 4"),
])
def test_put_refuses_a_value_the_backfill_would_refuse(data_dir, field, value, needle):
    _seed(data_dir)
    before = _on_disk(data_dir)
    status, res = _put({field: value, "capture_enabled": False})
    assert status == 400, res
    assert field in res["error"] and needle in res["error"], res["error"]
    # Refused whole: neither the bad value nor the rest of the body is stored.
    assert _on_disk(data_dir) == before


# ---------------------------------------------------------------------------
# One rule, two places: the route and the backfill agree
# ---------------------------------------------------------------------------


def test_the_route_rules_are_the_backfill_rules():
    bedrock = pytest.importorskip("neptune_memory.backfill.construer_bedrock")
    construal = pytest.importorskip("neptune_memory.backfill.construal")
    assert R._CONSTRUER_MODEL_RE.pattern == bedrock._PROFILE.pattern
    assert R._CONSTRUER_REGION_RE.pattern == bedrock._US_REGION.pattern
    assert R._ACCOUNT_RE.pattern == bedrock._ACCOUNT.pattern
    assert R.CONSTRUAL_CONCURRENCY_MAX == construal.MAX_CONCURRENCY


def test_what_the_route_stores_is_what_the_backfill_reads(data_dir):
    select = pytest.importorskip("neptune_memory.backfill.construer_select")
    bedrock = pytest.importorskip("neptune_memory.backfill.construer_bedrock")
    (data_dir / "config.json").write_text(json.dumps(NM.DEFAULT_CONFIG), encoding="utf-8")
    env = {"NM_KIROCREW_DATA_DIR": str(data_dir)}
    assert select.load_config(env) is None
    status, res = _put({"construer_model_id": MODEL, "construer_account": ACCOUNT,
                        "construer_region": "us-east-2", "construal_concurrency": 4})
    assert status == 200, res
    cfg = select.load_config(env)
    assert (cfg.model_id, cfg.account, cfg.region) == (MODEL, ACCOUNT, "us-east-2")
    bedrock.check_config(cfg)
    assert select.concurrency_setting(env) == 4
    # A later save that does not name them (the incident) leaves them readable.
    status, _ = _put({"capture_enabled": False})
    assert status == 200
    assert select.load_config(env) == cfg
