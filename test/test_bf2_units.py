# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 unit model, unit tier (design C1, R1, R4, R26, R40;
test plan §3.1).

``neptune_memory.backfill.units``: the frozen, JSON-only ``UnitRef`` / ``Unit``
/ ``Window`` models every fetcher returns and the run core reads, and the typed
errors a fetcher raises instead of returning an empty or partial unit.
Pure: no graph, no git, no network.
"""
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from neptune_memory.backfill import units  # noqa: E402
from neptune_memory.backfill.units import (  # noqa: E402
    AuthExpired, IncompleteUnit, Unit, UnitGone, UnitRef, Window)

# Plan §3.1 MIN 6 (met); +1 for Window.listing_since_us.
MIN_COLLECTED = 7

SHA = "0123456789abcdef0123456789abcdef01234567"
REPO = "github.com/example/repo"


def _ref(**kw):
    base = dict(adapter="code", root_id=REPO, unit_id=SHA, rev=SHA)
    base.update(kw)
    return UnitRef(**base)


def test_unitref_frozen_json_only():
    u = _ref()
    with pytest.raises(ValidationError):
        u.unit_id = "other"
    assert UnitRef.model_validate_json(u.model_dump_json()) == u
    with pytest.raises(ValidationError):
        _ref(rev=object())
    with pytest.raises(ValidationError):
        _ref(root_id=object())


def test_unit_key_identity_only():
    u = _ref()
    assert u.key == f"code:{REPO}:{SHA}"
    other = _ref(rev="f" * 40)
    assert other.key == u.key
    assert other != u          # rev is data, not identity


def test_slack_unit_key_shape():
    u = UnitRef(adapter="slack", root_id="C123", unit_id="1791358562.492329",
                rev=1791358570000000)
    assert u.key == "slack:C123:1791358562.492329"
    assert isinstance(u.rev, int) and u.rev == 1791358570000000
    # A Slack rev is integer microseconds, never a float or a numeric string.
    with pytest.raises(ValidationError):
        UnitRef(adapter="slack", root_id="C123", unit_id="1791358562.492329", rev=1.5)


def test_window_until_frozen():
    w = Window(start=1_700_000_000_000_000, until=1_800_000_000_000_000, lookback_s=1209600)
    with pytest.raises(ValidationError):
        w.until = 1
    assert w.until == 1_800_000_000_000_000
    assert w.lookback_s == 1209600
    assert Window.model_validate_json(w.model_dump_json()) == w


def test_typed_errors_fields():
    k = f"code:{REPO}:{SHA}"
    e = IncompleteUnit(k, missing=["p2"])
    assert e.missing == ["p2"] and e.unit_key == k
    assert UnitGone(k).unit_key == k
    a = AuthExpired("git-https", f"code:{REPO}", "x")
    assert (a.credential, a.source_key, a.detail) == ("git-https", f"code:{REPO}", "x")
    # None of them reads as an empty result: each is an Exception subclass.
    for exc in (e, UnitGone(k), a):
        assert isinstance(exc, units.FetchError)


def test_schema_version_mismatch_rejected():
    good = dict(ref=_ref().model_dump(), canonical_url=f"https://{REPO}/commit/{SHA}",
                title="repo: c01", body="commit ...", complete=True)
    assert Unit.model_validate(good).schema_version == units.SCHEMA_VERSION
    with pytest.raises(ValidationError):
        Unit.model_validate({**good, "schema_version": 99})
    with pytest.raises(ValidationError):
        UnitRef.model_validate({**_ref().model_dump(), "schema_version": 99})


def test_window_listing_since():
    """The listing bound is the run core's, never the fetcher's (R4
    Amended): the older of the watermark and the lookback edge; None on a
    first run; a sha start has no time."""
    day = 86_400 * 1_000_000
    w = Window(start=10 * day, until=30 * day, lookback_s=14 * 86_400)
    assert w.listing_since_us() == 10 * day
    w = Window(start=25 * day, until=30 * day, lookback_s=14 * 86_400)
    assert w.listing_since_us() == 16 * day
    assert Window(until=30 * day).listing_since_us() is None
    with pytest.raises(TypeError):
        Window(start=SHA, until=30 * day).listing_since_us()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
