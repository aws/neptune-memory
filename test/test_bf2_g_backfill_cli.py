# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The ``neptune-memory-backfill`` skeleton against the sidecar.

G tier: runs only against the local sidecar, inside
``disposable_scope``, whose teardown fails the test on any graph write or
escape. The skeleton's only graph contact is the shared scope read, so every
case here must leave the footprint unchanged.
"""
import os
import sys
import uuid
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TEST_DIR))
sys.path.insert(0, str(TEST_DIR.parent))

from _bf2.fault_proxy import FaultProxy  # noqa: E402
from _bf2.scope import local_graph, disposable_scope  # noqa: E402,F401  (fixtures)
from neptune_memory import graph as G  # noqa: E402
from neptune_memory.backfill import cli  # noqa: E402
from neptune_memory.backfill.owner_text import owner_text_ok  # noqa: E402

MIN_COLLECTED = 4


def _short(iri: str) -> str:
    return iri.rsplit("/", 1)[-1]


def test_skeleton_resolves_disposable_scope_read_only(disposable_scope, capsys):
    seen = []
    code = cli.main(["status", "--scope", _short(disposable_scope.id)],
                    environ=dict(os.environ),
                    handlers={"status": lambda ctx: seen.append(ctx.scope_iri) or cli.OK})
    assert code == cli.OK, capsys.readouterr()
    assert seen == [disposable_scope.id]


def test_unknown_scope_exits_1_plain(disposable_scope, capsys):
    missing = f"S-{uuid.uuid4().hex[:12]}"
    called = []
    code = cli.main(["status", "--scope", missing], environ=dict(os.environ),
                    handlers={"status": lambda ctx: called.append(1) or cli.OK})
    out = capsys.readouterr()
    assert code == cli.ERROR and called == []
    assert out.out.strip() == cli.NO_PROJECT
    assert all(owner_text_ok(line) for line in (out.out + out.err).splitlines())


def test_graph_id_from_app_config_reaches_sidecar(disposable_scope, tmp_path, monkeypatch, capsys):
    """An unset NEPTUNE_GRAPH_ID comes from the app's config.json."""
    gid = os.environ["NEPTUNE_GRAPH_ID"]
    data = tmp_path / "crew" / "apps" / "neptune-memory" / "data"
    data.mkdir(parents=True)
    (data / "config.json").write_text('{"graph_id": "%s"}' % gid)
    monkeypatch.delenv("NEPTUNE_GRAPH_ID")
    monkeypatch.delenv("NM_KIROCREW_DATA_DIR", raising=False)
    monkeypatch.setenv("KIROCREW_HOME", str(tmp_path / "crew"))
    seen = []
    code = cli.main(["status", "--scope", _short(disposable_scope.id)],
                    handlers={"status": lambda ctx: seen.append(ctx.environ["NEPTUNE_GRAPH_ID"])
                              or cli.OK})
    assert code == cli.OK, capsys.readouterr()
    assert seen == [gid] and os.environ["NEPTUNE_GRAPH_ID"] == gid


def test_expired_graph_credentials_exit_4(disposable_scope, monkeypatch, capsys):
    """The fault proxy answers the scope read (and the graph layer's one
    credential retry) with 403 ExpiredTokenException: the skeleton exits 4
    with the plain sign-in line, the verb never runs, nothing is written."""
    upstream = os.environ["NEPTUNE_ANALYTICS_ENDPOINT_URL"]
    called = []
    try:
        with FaultProxy(upstream) as proxy:
            monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", proxy.url)
            monkeypatch.setattr(G, "_client", None)
            monkeypatch.setattr(G, "_endpoint", None)
            proxy.http_error(403, {"__type": "ExpiredTokenException",
                                   "message": "The security token included in the request is expired"},
                             count=10)
            code = cli.main(["status", "--scope", _short(disposable_scope.id)],
                            environ=dict(os.environ),
                            handlers={"status": lambda ctx: called.append(1) or cli.OK})
            injected = list(proxy.injected)
    finally:
        # Endpoint back on the sidecar BEFORE the client is reset, so the
        # disposable_scope teardown never rebuilds a client on the dead proxy port.
        monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", upstream)
        monkeypatch.setattr(G, "_client", None)
        monkeypatch.setattr(G, "_endpoint", None)
    out = capsys.readouterr()
    assert code == cli.PAUSED_SIGNIN, (out.out, out.err)
    assert called == []
    assert injected, "the proxy answered no request: the read never reached the graph layer"
    assert "sign-in" in out.out
    assert all(owner_text_ok(line) for line in (out.out + out.err).splitlines())


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
