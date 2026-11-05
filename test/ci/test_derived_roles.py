# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Derived trusted-lane task role per shard (R11, R15; design 5.5, threat T13).

The registry carries today's shard flags as columns; the generator derives
each trusted shard's task role from them and writes it as ``task_role`` in
``tests/generated/trusted_shards.json``:

- ``kiro_auth`` or ``supervisor`` -> ``nm-ci-kiro`` (the only role that reads
  the model key),
- ``needs_claude`` -> ``nm-ci-claude``,
- otherwise ``nm-ci-test``.

KiroCrew HEAD is never installed in an ``nm-ci-kiro`` task (design 5.6), so a
``needs_kirocrew`` shard must never derive ``nm-ci-kiro``; today the only such
shard is ``nm-shard-8b``. The Fargate ``nm-suite.json`` is not changed: the
role is a trusted-lane column only.
"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import registry_gen, registry_lib  # noqa: E402

NO_FLAGS = {f: False for f in registry_gen.SHARD_FLAGS}


def _flags(**on):
    return {**NO_FLAGS, **on}


def _entry(path, shard, **on):
    return {"path": path, "lane": "H", "shard": shard, "harness": "none",
            "min_executed": 1, "baseline": "new", **_flags(**on)}


def _public(*entries):
    return {"roots": {"paths": ["test"]}, "file": list(entries)}


@pytest.mark.parametrize("on, role", [
    ({}, "nm-ci-test"),
    ({"needs_neptune": True}, "nm-ci-test"),
    ({"kiro_auth": True}, "nm-ci-kiro"),
    ({"supervisor": True}, "nm-ci-kiro"),
    ({"kiro_auth": True, "supervisor": True}, "nm-ci-kiro"),
    ({"kiro_auth": True, "needs_neptune": True}, "nm-ci-kiro"),
    ({"needs_claude": True}, "nm-ci-claude"),
    ({"needs_claude": True, "needs_neptune": True}, "nm-ci-claude"),
    ({"needs_kirocrew": True}, "nm-ci-test"),
    ({"needs_kirocrew": True, "needs_neptune": True}, "nm-ci-test"),
])
def test_flag_to_role_mapping(on, role):
    assert registry_gen.task_role(_flags(**on)) == role


@pytest.mark.parametrize("on", [
    {"needs_kirocrew": True, "kiro_auth": True},
    {"needs_kirocrew": True, "supervisor": True},
])
def test_kirocrew_shard_with_a_key_flag_is_refused(on):
    # The key-holding role never gets KiroCrew HEAD: refuse, never pick one.
    with pytest.raises(registry_gen.GeneratorError, match="needs_kirocrew"):
        registry_gen.task_role(_flags(**on))


@pytest.mark.parametrize("on", [
    {"needs_claude": True, "kiro_auth": True},
    {"needs_claude": True, "supervisor": True},
])
def test_claude_shard_with_a_key_flag_is_refused(on):
    # nm-ci-claude never reads the Kiro key (R15a) and nm-ci-kiro has no
    # Bedrock Claude: no single role serves both, so refuse.
    with pytest.raises(registry_gen.GeneratorError, match="needs_claude"):
        registry_gen.task_role(_flags(**on))


def test_task_role_needs_every_flag():
    flags = dict(NO_FLAGS)
    del flags["kiro_auth"]
    with pytest.raises(registry_gen.GeneratorError, match="kiro_auth"):
        registry_gen.task_role(flags)


def test_generated_trusted_shards_carry_the_derived_role():
    out = registry_gen.trusted_shards(_public(
        _entry("test/test_a.py", "s-kiro", kiro_auth=True),
        _entry("test/test_b.py", "s-sup", supervisor=True),
        _entry("test/test_c.py", "s-claude", needs_claude=True),
        _entry("test/test_d.py", "s-kc", needs_kirocrew=True),
        _entry("test/test_e.py", "s-plain"),
    ))
    roles = {s["id"]: s["task_role"] for s in out["shards"]}
    assert roles == {"s-kiro": "nm-ci-kiro", "s-sup": "nm-ci-kiro",
                     "s-claude": "nm-ci-claude", "s-kc": "nm-ci-test",
                     "s-plain": "nm-ci-test"}


def test_generator_refuses_a_kirocrew_shard_that_would_get_the_key():
    public = _public(_entry("test/test_a.py", "s-bad", needs_kirocrew=True, kiro_auth=True))
    with pytest.raises(registry_gen.GeneratorError, match="s-bad"):
        registry_gen.trusted_shards(public)


def test_committed_trusted_shards_match_the_derivation():
    committed = json.loads((ROOT / registry_gen.TRUSTED_SHARDS).read_text("utf-8"))
    assert committed["shards"], "no trusted shards generated"
    for s in committed["shards"]:
        flags = {f: s[f] for f in registry_gen.SHARD_FLAGS}
        assert s["task_role"] == registry_gen.task_role(flags), s["id"]


def test_no_needs_kirocrew_shard_maps_to_nm_ci_kiro():
    committed = json.loads((ROOT / registry_gen.TRUSTED_SHARDS).read_text("utf-8"))
    kirocrew = [s for s in committed["shards"] if s["needs_kirocrew"]]
    # Today's only such shard (design 5.5). If one is added this test still
    # holds; the id check keeps the evidence from silently disappearing.
    assert "nm-shard-8b" in {s["id"] for s in kirocrew}
    for s in kirocrew:
        assert s["task_role"] != "nm-ci-kiro", s["id"]
    # And straight from the registry, so a stale generated file cannot hide it.
    public = registry_lib.load()
    for e in registry_lib.entries(public):
        if e.get("shard") and e["needs_kirocrew"]:
            assert registry_gen.task_role({f: e[f] for f in registry_gen.SHARD_FLAGS}) \
                != "nm-ci-kiro", e["path"]


def test_fargate_suite_has_no_role_column():
    # The role is a trusted-lane column; nm-suite.json stays byte-identical.
    path = ROOT / registry_gen.SUITE
    if not path.is_file():
        pytest.skip("nm-suite.json exists only in the internal tree")
    suite = json.loads(path.read_text("utf-8"))
    assert all("task_role" not in s for s in suite["shards"])


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
