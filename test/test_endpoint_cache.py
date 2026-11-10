# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""test_endpoint_cache.py — cross-process cache for the discovered graph endpoint.

Proves the cache that removes ~294ms of ``get_graph`` from every short-lived
process (the per-turn ``neptune-memory-context`` / ``-capture`` CLIs), without
weakening CN-033: the endpoint is still DISCOVERED from the SDK and never
reconstructed, a stale entry is dropped rather than trusted, and the file is
0600 in a 0700 directory because the value is an infrastructure secret.

No network, no graph required — boto3 is faked and ``get_graph`` is injected,
following test_sandbox_credential_hints.py.

Run:
  python3 test/test_endpoint_cache.py
"""
import json
import os
import stat
import sys
import time
from unittest import mock

import pytest

# Add project root to path (same as harness.py)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("NEPTUNE_GRAPH_ID", "local")

from neptune_memory import graph as g  # noqa: E402

# Each test(name, fn) call registers one case; test_case at the end of the
# file runs every registered case as one pytest case, in registration order.
# A script run goes through pytest.main, so every lane counts the same cases.
_CASES = []


def test(name, fn):
    _CASES.append((name, fn))


test.__test__ = False  # the registering helper, not a case


EP = "https://g-testgraph01.us-east-1.neptune-graph.amazonaws.com"
GID = "g-testgraph01"


def _reset_client_globals():
    g._client = g._graph_id = g._endpoint = None


def _fake_boto3(get_graph_fn):
    """boto3 stand-in whose neptune-graph client.get_graph runs get_graph_fn."""
    fake_client = mock.Mock()
    fake_client.get_graph.side_effect = get_graph_fn
    fake_session = mock.Mock()
    fake_session.client.return_value = fake_client
    fake_boto3 = mock.Mock()
    fake_boto3.Session.return_value = fake_session
    return fake_boto3


def _env(tmp, **extra):
    """Env with the state dir redirected into tmp, so no test touches real HOME."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("NEPTUNE_ANALYTICS_ENDPOINT_URL", "NM_ENDPOINT_CACHE_TTL_S",
                        "NEPTUNE_MEMORY_AWS_PROFILE")}
    env.update({
        "NM_STATE_DIR": str(tmp),
        "NEPTUNE_GRAPH_ID": GID,
        "AWS_DEFAULT_REGION": "us-east-1",
    })
    env.update(extra)
    return env


def _tmpdir(suffix=""):
    import tempfile
    return tempfile.mkdtemp(prefix="nm-epcache-" + suffix)


# --- keying: an entry must never answer for a different graph -------------

def t_key_differs_by_graph_id():
    tmp = _tmpdir("gid")
    with mock.patch.dict(os.environ, _env(tmp), clear=True):
        _reset_client_globals()
        a = g._endpoint_cache_path()
        with mock.patch.dict(os.environ, {"NEPTUNE_GRAPH_ID": "g-other000000"}):
            b = g._endpoint_cache_path()
    assert a is not None and b is not None
    assert a != b, "same path for two different graph ids"


def t_key_differs_by_region():
    tmp = _tmpdir("region")
    with mock.patch.dict(os.environ, _env(tmp), clear=True):
        _reset_client_globals()
        a = g._endpoint_cache_path()
        with mock.patch.dict(os.environ, {"AWS_DEFAULT_REGION": "eu-west-1"}):
            b = g._endpoint_cache_path()
    assert a != b, "same path for two different regions"


def t_key_differs_by_profile():
    tmp = _tmpdir("profile")
    with mock.patch.dict(os.environ, _env(tmp), clear=True):
        _reset_client_globals()
        with mock.patch.object(g, "_get_profile", lambda: "prof-a"):
            a = g._endpoint_cache_path()
        with mock.patch.object(g, "_get_profile", lambda: "prof-b"):
            b = g._endpoint_cache_path()
    assert a != b, "same path for two different profiles — could cross accounts"


def t_filename_does_not_leak_graph_id():
    tmp = _tmpdir("leak")
    with mock.patch.dict(os.environ, _env(tmp), clear=True):
        _reset_client_globals()
        p = g._endpoint_cache_path()
    assert GID not in p.name, f"graph id present in filename: {p.name}"


def t_no_path_without_graph_id():
    tmp = _tmpdir("nogid")
    env = _env(tmp)
    env.pop("NEPTUNE_GRAPH_ID")
    with mock.patch.dict(os.environ, env, clear=True):
        _reset_client_globals()
        assert g._endpoint_cache_path() is None


# --- round trip, TTL, and shape validation -------------------------------

def t_write_then_read_round_trip():
    tmp = _tmpdir("rt")
    with mock.patch.dict(os.environ, _env(tmp), clear=True):
        _reset_client_globals()
        g._cached_endpoint_write(EP)
        assert g._cached_endpoint_read() == EP


def t_expired_entry_is_not_used():
    tmp = _tmpdir("ttl")
    with mock.patch.dict(os.environ, _env(tmp, NM_ENDPOINT_CACHE_TTL_S="1"), clear=True):
        _reset_client_globals()
        p = g._endpoint_cache_path()
        p.write_text(json.dumps({"endpoint": EP, "ts": time.time() - 3600}))
        assert g._cached_endpoint_read() == "", "stale entry was trusted"


def t_garbage_file_is_not_used():
    tmp = _tmpdir("garbage")
    with mock.patch.dict(os.environ, _env(tmp), clear=True):
        _reset_client_globals()
        p = g._endpoint_cache_path()
        p.write_text("{truncated")
        assert g._cached_endpoint_read() == ""


def t_non_https_value_is_rejected():
    tmp = _tmpdir("scheme")
    with mock.patch.dict(os.environ, _env(tmp), clear=True):
        _reset_client_globals()
        p = g._endpoint_cache_path()
        p.write_text(json.dumps({"endpoint": "http://evil.example", "ts": time.time()}))
        assert g._cached_endpoint_read() == "", "non-https endpoint accepted"


def t_missing_ts_is_rejected():
    tmp = _tmpdir("nots")
    with mock.patch.dict(os.environ, _env(tmp), clear=True):
        _reset_client_globals()
        p = g._endpoint_cache_path()
        p.write_text(json.dumps({"endpoint": EP}))
        assert g._cached_endpoint_read() == "", "entry without a timestamp accepted"


def t_drop_removes_and_is_idempotent():
    tmp = _tmpdir("drop")
    with mock.patch.dict(os.environ, _env(tmp), clear=True):
        _reset_client_globals()
        g._cached_endpoint_write(EP)
        g._cached_endpoint_drop()
        assert g._cached_endpoint_read() == ""
        g._cached_endpoint_drop()  # second drop must not raise


# --- the value is an infrastructure secret (CN-033) ----------------------

def t_permissions_are_0600_in_0700_dir():
    tmp = _tmpdir("perms")
    with mock.patch.dict(os.environ, _env(tmp), clear=True):
        _reset_client_globals()
        g._cached_endpoint_write(EP)
        p = g._endpoint_cache_path()
        fmode = stat.S_IMODE(os.stat(p).st_mode)
        dmode = stat.S_IMODE(os.stat(p.parent).st_mode)
    assert fmode == 0o600, f"cache file is {oct(fmode)}, want 0o600"
    assert dmode == 0o700, f"state dir is {oct(dmode)}, want 0o700"


def t_write_leaves_no_temp_file():
    tmp = _tmpdir("tmpfile")
    with mock.patch.dict(os.environ, _env(tmp), clear=True):
        _reset_client_globals()
        g._cached_endpoint_write(EP)
        leftovers = [f.name for f in g._state_dir().iterdir() if f.name.endswith(".tmp")]
    assert not leftovers, f"temp file left behind: {leftovers}"


def t_temp_file_is_unique_per_writer():
    """A temp name derived from the target is shared by every writer of the same
    entry, and both per-turn CLIs resolve the same key — two at once would open
    one inode with O_TRUNC, interleave, and each promote the result. os.replace
    is atomic only over a source nobody else is writing."""
    seen = []
    real_replace = os.replace

    def spy(src, dst):
        seen.append(src)
        return real_replace(src, dst)

    with mock.patch.dict(os.environ, _env(_tmpdir()), clear=True):
        _reset_client_globals()
        with mock.patch.object(g.os, "replace", spy):
            g._cached_endpoint_write(EP)
            g._cached_endpoint_write(EP)
    assert len(seen) == 2, seen
    assert seen[0] != seen[1], f"both writers used {seen[0]}"
    assert all(s.endswith(".tmp") for s in seen), seen


def t_prune_reclaims_aged_temp_files():
    """Unique temp names are what makes concurrent writes safe, but a writer
    killed between create and rename now leaves a stray instead of having the
    next write truncate it. Those age out like any other entry."""
    with mock.patch.dict(os.environ, _env(_tmpdir()), clear=True):
        _reset_client_globals()
        g._cached_endpoint_write(EP)
        d = g._state_dir()
        stray = d / "endpoint-deadbeefdeadbeef.json.999.tmp"
        stray.write_text("{partial")
        old = time.time() - (g._endpoint_ttl() * g._ENDPOINT_PRUNE_GRACE) - 60
        os.utime(str(stray), (old, old))
        g._cached_endpoint_write(EP)   # triggers the prune
        assert not stray.exists(), "aged stray temp survived the prune"


def t_prune_keeps_a_temp_from_a_write_in_flight():
    """A fresh temp belongs to a writer that may still be running."""
    with mock.patch.dict(os.environ, _env(_tmpdir()), clear=True):
        _reset_client_globals()
        g._cached_endpoint_write(EP)
        d = g._state_dir()
        inflight = d / "endpoint-deadbeefdeadbeef.json.998.tmp"
        inflight.write_text("{partial")
        g._cached_endpoint_write(EP)
        assert inflight.exists(), "prune took a temp that could still be in use"


def t_unwritable_state_dir_degrades_silently():
    """A cache is an optimisation: an unusable dir must not raise or block."""
    with mock.patch.dict(os.environ, _env("/proc/nonexistent/nm-state"), clear=True):
        _reset_client_globals()
        assert g._state_dir() is None
        assert g._cached_endpoint_read() == ""
        g._cached_endpoint_write(EP)   # must not raise
        g._cached_endpoint_drop()      # must not raise


def t_unresolvable_home_does_not_create_a_tilde_dir(tmp_cwd=None):
    """HOME unset AND no passwd entry for the uid — a container with an unmapped
    uid. expanduser("~") then returns the literal "~", so the base would be
    RELATIVE and mkdir would create a directory actually named "~" in the
    caller's cwd. The per-turn CLIs run from inside the user's project, so that
    litters the repo rather than degrading to the uncached path."""
    import tempfile
    env = _env("")
    env.pop(g._STATE_DIR_ENV, None)
    env.pop("HOME", None)
    with tempfile.TemporaryDirectory() as cwd:
        prev = os.getcwd()
        os.chdir(cwd)
        try:
            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch.object(g.os.path, "expanduser", lambda p: p):
                    _reset_client_globals()
                    assert g._state_dir() is None
                    assert g._endpoint_cache_path() is None
                    assert g._cached_endpoint_read() == ""
                    g._cached_endpoint_write(EP)   # must not raise
        finally:
            os.chdir(prev)
        assert os.listdir(cwd) == [], f"created {os.listdir(cwd)} in the cwd"


def t_relative_state_dir_override_is_refused():
    """A relative NM_STATE_DIR would follow the caller's cwd, so the same entry
    would be written in one directory and missed from another."""
    with mock.patch.dict(os.environ, _env("relative/nm-state"), clear=True):
        _reset_client_globals()
        assert g._state_dir() is None
        assert g._endpoint_cache_path() is None


# --- _get_client integration ---------------------------------------------

def _run_get_client(env, get_graph_fn):
    _reset_client_globals()
    boto3m = _fake_boto3(get_graph_fn)
    with mock.patch.dict(os.environ, env, clear=True):
        with mock.patch.dict(sys.modules, {"boto3": boto3m}):
            with mock.patch.object(g, "_credential_session_in_use", lambda: False):
                g._get_client()
                return boto3m.Session.return_value.client.return_value


def t_cold_cache_calls_get_graph_and_persists():
    tmp = _tmpdir("cold")
    env = _env(tmp)
    calls = {"n": 0}

    def get_graph(**kw):
        calls["n"] += 1
        return {"endpoint": EP.removeprefix("https://")}

    try:
        _run_get_client(env, get_graph)
        assert calls["n"] == 1, f"get_graph called {calls['n']}x, want 1"
        with mock.patch.dict(os.environ, env, clear=True):
            assert g._cached_endpoint_read() == EP, "endpoint not persisted"
    finally:
        _reset_client_globals()


def t_warm_cache_skips_get_graph():
    tmp = _tmpdir("warm")
    env = _env(tmp)
    with mock.patch.dict(os.environ, env, clear=True):
        _reset_client_globals()
        g._cached_endpoint_write(EP)
    calls = {"n": 0}

    def get_graph(**kw):
        calls["n"] += 1
        return {"endpoint": EP.removeprefix("https://")}

    try:
        _run_get_client(env, get_graph)
        assert calls["n"] == 0, "get_graph called despite a warm cache"
        assert g._endpoint == EP
    finally:
        _reset_client_globals()


def t_discovery_failure_drops_cache_and_client():
    """A failing discovery must not leave an entry making a broken graph look healthy.

    The pre-existing entry is written EXPIRED on purpose: a fresh entry short-
    circuits discovery entirely (that is the whole point of the cache), so the
    only way get_graph is reached with a file already on disk is a stale one.
    That is also the case where dropping matters — it proves the unlink runs
    against a real file rather than a missing one.
    """
    tmp = _tmpdir("fail")
    env = _env(tmp, NM_ENDPOINT_CACHE_TTL_S="1")
    with mock.patch.dict(os.environ, env, clear=True):
        _reset_client_globals()
        p = g._endpoint_cache_path()
        p.write_text(json.dumps({"endpoint": EP, "ts": time.time() - 3600}))
        assert p.exists()

    def boom(**kw):
        raise RuntimeError("service unavailable")

    try:
        raised = False
        try:
            _run_get_client(env, boom)
        except Exception:
            raised = True
        assert raised, "discovery failure did not propagate"
        assert g._client is None, "client cached despite unresolved endpoint"
        with mock.patch.dict(os.environ, env, clear=True):
            assert not g._endpoint_cache_path().exists(), "stale file survived a failure"
    finally:
        _reset_client_globals()


def t_fresh_entry_is_not_revalidated():
    """Characterisation: a fresh entry is trusted without contacting the service.

    This is the cache working as designed — and it is also the limit of the
    invalidation. A fresh entry that has become WRONG (graph recreated under the
    same id, region, and profile) is not corrected here; it surfaces as a query
    failure, and the TTL is the only backstop. Documented deliberately so the
    bound is a decision rather than a surprise.
    """
    tmp = _tmpdir("notrevalidated")
    env = _env(tmp)
    wrong = "https://g-stale000000.us-east-1.neptune-graph.amazonaws.com"
    with mock.patch.dict(os.environ, env, clear=True):
        _reset_client_globals()
        g._cached_endpoint_write(wrong)
    calls = {"n": 0}

    def get_graph(**kw):
        calls["n"] += 1
        return {"endpoint": EP.removeprefix("https://")}

    try:
        _run_get_client(env, get_graph)
        assert calls["n"] == 0, "fresh entry triggered a discovery call"
        assert g._endpoint == wrong, "fresh entry was not used"
    finally:
        _reset_client_globals()


def t_local_override_bypasses_cache_entirely():
    """NEPTUNE_ANALYTICS_ENDPOINT_URL is the local-container path (CN-033)."""
    tmp = _tmpdir("override")
    local = "https://localhost:9876"
    env = _env(tmp, NEPTUNE_ANALYTICS_ENDPOINT_URL=local)
    calls = {"n": 0}

    def get_graph(**kw):
        calls["n"] += 1
        return {"endpoint": "should-not-be-used"}

    try:
        _run_get_client(env, get_graph)
        assert calls["n"] == 0, "get_graph called despite an explicit override"
        assert g._endpoint == local
        with mock.patch.dict(os.environ, env, clear=True):
            assert g._cached_endpoint_read() == "", "override was written to the cache"
    finally:
        _reset_client_globals()


# --- eviction: the cache must not grow without bound --------------------

def _write_entry(tmp, gid, age_s, endpoint=None):
    """Write an entry for *gid* aged *age_s* seconds, return its path."""
    with mock.patch.dict(os.environ, _env(tmp, NEPTUNE_GRAPH_ID=gid), clear=True):
        _reset_client_globals()
        p = g._endpoint_cache_path()
        p.write_text(json.dumps({
            "endpoint": endpoint or f"https://{gid}.us-east-1.neptune-graph.amazonaws.com",
            "ts": time.time() - age_s,
        }))
        os.chmod(p, 0o600)
        return p


def t_prune_removes_entries_past_the_grace_window():
    tmp = _tmpdir("prune-old")
    ttl = 100
    old = _write_entry(tmp, "g-old000000001", age_s=ttl * g._ENDPOINT_PRUNE_GRACE + 60)
    with mock.patch.dict(os.environ, _env(tmp, NM_ENDPOINT_CACHE_TTL_S=str(ttl)), clear=True):
        _reset_client_globals()
        g._prune_endpoint_cache()
    assert not old.exists(), "entry past the grace window survived the prune"


def t_prune_keeps_fresh_entries():
    tmp = _tmpdir("prune-fresh")
    fresh = _write_entry(tmp, "g-fresh00000001", age_s=1)
    with mock.patch.dict(os.environ, _env(tmp, NM_ENDPOINT_CACHE_TTL_S="100"), clear=True):
        _reset_client_globals()
        g._prune_endpoint_cache()
    assert fresh.exists(), "a fresh entry was pruned"


def t_prune_respects_the_grace_window():
    """Expired but inside the grace window: raising the TTL should still recover it."""
    tmp = _tmpdir("prune-grace")
    ttl = 100
    recent = _write_entry(tmp, "g-grace00000001", age_s=ttl + 10)  # expired, < 2x TTL
    with mock.patch.dict(os.environ, _env(tmp, NM_ENDPOINT_CACHE_TTL_S=str(ttl)), clear=True):
        _reset_client_globals()
        g._prune_endpoint_cache()
    assert recent.exists(), "entry inside the grace window was deleted"


def t_prune_never_deletes_the_entry_just_written():
    tmp = _tmpdir("prune-keep")
    with mock.patch.dict(os.environ, _env(tmp, NM_ENDPOINT_CACHE_TTL_S="1"), clear=True):
        _reset_client_globals()
        g._cached_endpoint_write(EP)          # write triggers the prune
        assert g._cached_endpoint_read() == EP, "write pruned its own entry"


def t_write_triggers_the_prune():
    tmp = _tmpdir("prune-onwrite")
    ttl = 100
    old = _write_entry(tmp, "g-stale00000001", age_s=ttl * g._ENDPOINT_PRUNE_GRACE + 60)
    with mock.patch.dict(os.environ, _env(tmp, NM_ENDPOINT_CACHE_TTL_S=str(ttl)), clear=True):
        _reset_client_globals()
        g._cached_endpoint_write(EP)
        assert not old.exists(), "write did not prune an aged sibling"
        assert g._cached_endpoint_read() == EP


def t_prune_ignores_foreign_files():
    """The state dir may hold other caches; only this one's names are ours."""
    tmp = _tmpdir("prune-foreign")
    with mock.patch.dict(os.environ, _env(tmp), clear=True):
        _reset_client_globals()
        d = g._state_dir()
        foreign = d / "something-else.json"
        foreign.write_text(json.dumps({"ts": 0}))          # ancient
        subdir = d / "gv"
        subdir.mkdir()
        g._prune_endpoint_cache()
        assert foreign.exists(), "pruned a file this cache does not own"
        assert subdir.is_dir(), "pruned a directory this cache does not own"


def t_prune_ages_out_unreadable_entries_by_mtime():
    """A malformed entry can never be used, so it is exactly what prune is for."""
    tmp = _tmpdir("prune-garbage")
    with mock.patch.dict(os.environ, _env(tmp, NM_ENDPOINT_CACHE_TTL_S="100"), clear=True):
        _reset_client_globals()
        d = g._state_dir()
        bad = d / "endpoint-deadbeefdeadbeef.json"
        bad.write_text("{truncated")
        old = time.time() - (100 * g._ENDPOINT_PRUNE_GRACE + 60)
        os.utime(bad, (old, old))
        g._prune_endpoint_cache()
        assert not bad.exists(), "unreadable aged entry survived"


def t_prune_never_raises_without_a_state_dir():
    with mock.patch.dict(os.environ, _env("/proc/nonexistent/nm-state"), clear=True):
        _reset_client_globals()
        g._prune_endpoint_cache()   # must not raise


def t_many_graphs_converge_to_the_live_set():
    """The accumulation case: N ephemeral graphs must not leave N entries forever."""
    tmp = _tmpdir("prune-many")
    ttl = 100
    for i in range(12):
        _write_entry(tmp, f"g-eph{i:011d}", age_s=ttl * g._ENDPOINT_PRUNE_GRACE + 60)
    with mock.patch.dict(os.environ, _env(tmp, NM_ENDPOINT_CACHE_TTL_S=str(ttl),
                                          NEPTUNE_GRAPH_ID="g-live00000001"), clear=True):
        _reset_client_globals()
        g._cached_endpoint_write("https://g-live00000001.us-east-1.neptune-graph.amazonaws.com")
        remaining = sorted(p.name for p in g._state_dir().glob("endpoint-*.json"))
    assert len(remaining) == 1, f"expected only the live entry, got {remaining}"


print("endpoint cache — keying:")
test("key differs by graph id", t_key_differs_by_graph_id)
test("key differs by region", t_key_differs_by_region)
test("key differs by profile", t_key_differs_by_profile)
test("filename does not leak the graph id", t_filename_does_not_leak_graph_id)
test("no path without a graph id", t_no_path_without_graph_id)

print("\nendpoint cache — round trip, TTL, shape:")
test("write then read round trip", t_write_then_read_round_trip)
test("expired entry is not used", t_expired_entry_is_not_used)
test("garbage file is not used", t_garbage_file_is_not_used)
test("non-https value is rejected", t_non_https_value_is_rejected)
test("entry without a timestamp is rejected", t_missing_ts_is_rejected)
test("drop removes, and is idempotent", t_drop_removes_and_is_idempotent)

print("\nendpoint cache — secret handling (CN-033):")
test("file 0600 in a 0700 dir", t_permissions_are_0600_in_0700_dir)
test("write leaves no temp file", t_write_leaves_no_temp_file)
test("unwritable state dir degrades silently", t_unwritable_state_dir_degrades_silently)
test("temp file is unique per writer", t_temp_file_is_unique_per_writer)
test("prune reclaims aged temp files", t_prune_reclaims_aged_temp_files)
test("prune keeps a temp from a write in flight", t_prune_keeps_a_temp_from_a_write_in_flight)
test("unresolvable HOME creates no ~ dir in the cwd", t_unresolvable_home_does_not_create_a_tilde_dir)
test("relative NM_STATE_DIR override is refused", t_relative_state_dir_override_is_refused)

print("\nendpoint cache — eviction:")
test("prune removes entries past the grace window", t_prune_removes_entries_past_the_grace_window)
test("prune keeps fresh entries", t_prune_keeps_fresh_entries)
test("prune respects the grace window", t_prune_respects_the_grace_window)
test("prune never deletes the entry just written", t_prune_never_deletes_the_entry_just_written)
test("write triggers the prune", t_write_triggers_the_prune)
test("prune ignores foreign files and dirs", t_prune_ignores_foreign_files)
test("prune ages out unreadable entries by mtime", t_prune_ages_out_unreadable_entries_by_mtime)
test("prune never raises without a state dir", t_prune_never_raises_without_a_state_dir)
test("many ephemeral graphs converge to the live set", t_many_graphs_converge_to_the_live_set)

print("\nendpoint cache — _get_client integration:")
test("cold cache calls get_graph once and persists", t_cold_cache_calls_get_graph_and_persists)
test("warm cache skips get_graph", t_warm_cache_skips_get_graph)
test("discovery failure drops cache and client", t_discovery_failure_drops_cache_and_client)
test("fresh entry is not revalidated (TTL is the backstop)", t_fresh_entry_is_not_revalidated)
test("local override bypasses the cache entirely", t_local_override_bypasses_cache_entirely)



@pytest.mark.parametrize("fn", [fn for _, fn in _CASES], ids=[name for name, _ in _CASES])
def test_case(fn):
    fn()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
