# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Guarded whole-graph wipe for the local test sidecar (backfill v2).

Several existing suites wipe the graph with ``MATCH (n) DETACH DELETE n``
(``harness._clear`` before every ``@test``, plus three self-wiping files).
Their only protection was an import-time hostname check, which misses two
cases (test plan §2.1):

1. the endpoint changed after import (a test mutating ``os.environ`` or
   reassigning ``graph._endpoint``) and is never re-checked;
2. ``localhost`` is an SSH tunnel or port-forward to a real graph, which a
   hostname check cannot tell apart from the sidecar.

``guarded_wipe`` re-checks, at CALL time, all three of: the shared local
predicate ``graph._is_local_endpoint()`` and the endpoint of the client that
will send the query; the graph id the query uses is ``local``;
and the presence of the **sidecar sentinel** scope. The sentinel is written
only by test infrastructure right after it starts a sidecar (start the
local graph container, then run ``python test/_wipe.py write-sentinel``), never by
product code and never by ``test_all.py`` — so a tunnelled real graph never
carries one and is never wiped. The wipe preserves the sentinel.

The sentinel's authority is a nonce held OUTSIDE the graph (design R28):
the writer keeps a random value in a 0600 file in the run
dir (``nonce_path()``) and stores the same value in the sentinel node's
``dcterms:description``. A node counts only when its value equals the
file's. ``CreateEntity(validate=False)`` with an explicit ``@id``, or a raw
``GraphQuery``, can make a node with the sentinel's id but cannot know the
nonce, so it never satisfies the guard. Residual (accepted): a same-user
process that reads the file can forge it: the same-UID trust boundary.
"""
from __future__ import annotations

import os
import secrets
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

# The sentinel is a Workspace node whose local id is outside the product's
# scope-id grammar (``S-{hex8}`` minted, ``S-{hex12}`` for
# ScopeCreate(ensure=True)), so ScopeCreate never makes it;
# and it counts only when its ``dcterms:description`` equals the nonce in the
# run dir's nonce file, which no product write path can know. No new graph
# property marks the sentinel.
SENTINEL_LABEL = "__nm-local-test-sidecar"
SENTINEL_LOCAL_ID = "__nm-local-test-sidecar"

# The nonce file: ``$NM_SIDECAR_NONCE_FILE``, else ``<run dir>/.ci-sidecar-nonce``
# where the run dir is the tree this file lives in (the project root). 0600, owned by
# the current user; anything else is refused.
NONCE_FILE_ENV = "NM_SIDECAR_NONCE_FILE"
NONCE_FILE_NAME = ".ci-sidecar-nonce"

_MEMORY = "http://aws.amazon.com/neptune/memory/vocab#"
_WORKSPACE = f"{_MEMORY}Workspace"
_SCOPE = f"{_MEMORY}Scope"
_RDFS_LABEL = "http://www.w3.org/2000/01/rdf-schema#label"
_DCTERMS_CREATED = "http://purl.org/dc/terms/created"
_DCTERMS_DESCRIPTION = "http://purl.org/dc/terms/description"

QueryFn = Callable[..., list]


def _rows(result) -> list:
    """Normalise a query function's result to a list of row dicts."""
    if result is None:
        return []
    if isinstance(result, dict):  # some callers return {"results": [...]}
        return list(result.get("results") or [])
    return list(result)


_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


def _is_local_url(url: str | None) -> bool:
    from urllib.parse import urlparse
    try:
        return bool(url) and urlparse(url).hostname in _LOCAL_HOSTS
    except ValueError:
        return False


def _local_graph_problems() -> list[str]:
    """The endpoint/graph-id half of the guard: an empty list means local.

    Checks the client that will actually SEND the query, not
    only the env and the cached ``_endpoint`` that build IRIs: the cached
    ``graph._client``'s own endpoint URL when one is built, else the env
    endpoint ``graph._get_client`` would build it from; and the graph id the
    query will carry (the cached ``graph._graph_id``, else the env). A client
    built for a remote graph is refused even when the env and ``_endpoint``
    were later pointed at localhost.
    """
    from neptune_memory import graph as _graph
    problems = []
    if not _graph._is_local_endpoint():
        ep = _graph._endpoint or os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
        problems.append(f"endpoint is not local ({ep!r})")
    client = _graph._client
    if client is not None:
        sending = getattr(getattr(client, "meta", None), "endpoint_url", None)
        if not _is_local_url(sending):
            problems.append(f"the graph client sends to a non-local endpoint ({sending!r})")
    elif not _is_local_url(os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL")):
        problems.append("the graph client would be built for a non-local endpoint "
                        f"({os.environ.get('NEPTUNE_ANALYTICS_ENDPOINT_URL', '')!r})")
    gid = _graph._graph_id or os.environ.get("NEPTUNE_GRAPH_ID", "")
    if gid != "local":
        problems.append(f"NEPTUNE_GRAPH_ID is {gid!r}, not 'local' (the id the query uses)")
    return problems


def _is_sentinel_id(iri: str) -> bool:
    # The id's base is the graph endpoint (localhost:<port>, local.localhost,
    # ...), which differs between writers of the same sidecar; the local
    # part is what is fixed.
    return isinstance(iri, str) and iri.endswith(f"/scope/{SENTINEL_LOCAL_ID}")


def nonce_path() -> Path:
    """Where the sidecar nonce lives (see ``NONCE_FILE_ENV``)."""
    given = os.environ.get(NONCE_FILE_ENV)
    if given:
        return Path(given)
    return Path(__file__).resolve().parent.parent / NONCE_FILE_NAME


def _nonce_file_problem(path: Path) -> str | None:
    """Why ``path`` is not a usable nonce file, or None."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        return f"the sidecar nonce file {str(path)!r} is absent"
    except OSError as e:
        return f"the sidecar nonce file {str(path)!r} is unreadable ({e})"
    if not stat.S_ISREG(st.st_mode):
        return f"the sidecar nonce file {str(path)!r} is not a regular file"
    if st.st_mode & 0o077 or st.st_uid != os.getuid():
        return (f"the sidecar nonce file {str(path)!r} is not 0600 and owned by this user "
                f"(mode {stat.S_IMODE(st.st_mode):o})")
    return None


def read_nonce(path: Path | None = None) -> str | None:
    """The nonce in the run dir's nonce file, or None when there is no usable
    file (absent, not 0600, not ours, empty)."""
    path = path or nonce_path()
    if _nonce_file_problem(path):
        return None
    try:
        value = path.read_text().strip()
    except OSError:
        return None
    return value or None


def ensure_nonce(path: Path | None = None) -> str:
    """The run dir's nonce, created (0600, random) when there is no usable
    file. A re-bootstrap of the same sidecar reuses the file's value."""
    path = path or nonce_path()
    value = read_nonce(path)
    if value:
        return value
    path.unlink(missing_ok=True)  # a wrong-mode or empty leftover is replaced
    value = secrets.token_hex(32)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(value + "\n")
    return value


def sentinel_ids(query_fn: QueryFn, nonce: str | None = None) -> list[str]:
    """Ids of sentinel nodes present in the graph (nonce match, bounded).

    A node counts only if its ``dcterms:description`` equals the out-of-graph
    nonce (``nonce``, else the nonce file's) AND it has the sentinel's local
    id. With no usable nonce file there is no sentinel, whatever the graph
    holds.
    """
    nonce = nonce or read_nonce()
    if not nonce:
        return []
    rows = _rows(query_fn(
        f"MATCH (s:`{_WORKSPACE}`) WHERE s.`{_DCTERMS_DESCRIPTION}` = $nonce "
        f"RETURN s.id AS id LIMIT 10",
        {"nonce": nonce}))
    return sorted(r["id"] for r in rows if _is_sentinel_id(r.get("id")))


def write_sentinel(query_fn: QueryFn) -> str:
    """Create (MERGE) the sentinel scope with the run dir's nonce; returns its id.

    Test infrastructure only (the static test
    ``test_bf2_static::test_sidecar_sentinel_written_only_by_test_infra``
    pins the callers). Refuses unless the endpoint is local and the graph id
    is ``local``: a sentinel on a real graph would defeat the wipe guard.
    The nonce file is created (0600) when absent; the node's description is
    SET every time, so a node forged with the sentinel's id is overwritten.
    """
    problems = _local_graph_problems()
    if problems:
        raise RuntimeError("refusing to write the sidecar sentinel: " + "; ".join(problems))
    from neptune_memory import graph as _graph
    nonce = ensure_nonce()
    sid = _graph._iri("scope", SENTINEL_LOCAL_ID)
    query_fn(
        f"MERGE (s:`{_WORKSPACE}`:`{_SCOPE}` {{id: $sid}}) "
        f"ON CREATE SET s.`{_RDFS_LABEL}` = $label, "
        f"s.`{_DCTERMS_CREATED}` = datetime($ts) "
        f"SET s.`{_DCTERMS_DESCRIPTION}` = $nonce RETURN s.id AS id",
        {"sid": sid, "label": SENTINEL_LABEL, "nonce": nonce,
         "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    if sid not in sentinel_ids(query_fn, nonce):
        raise RuntimeError(f"sidecar sentinel MERGE did not land ({sid})")
    return sid


def wipe_refusal(query_fn: QueryFn) -> str | None:
    """Why a wipe must be refused right now, or None when it is safe."""
    problems = _local_graph_problems()
    if problems:
        return "; ".join(problems)
    file_problem = _nonce_file_problem(nonce_path())
    if file_problem:
        return (f"{file_problem}, so no sidecar sentinel can be trusted; "
                "start the local graph container and run `python test/_wipe.py write-sentinel`")
    if not sentinel_ids(query_fn):
        return (f"the sidecar sentinel scope ({SENTINEL_LABEL!r}) is absent or does not "
                "carry this run's nonce; start the local graph container and run "
                "`python test/_wipe.py write-sentinel`")
    return None


def guarded_wipe(query_fn: QueryFn) -> None:
    """Delete every node except the sidecar sentinel, after the call-time guard.

    ``query_fn(cypher, params)`` is the caller's raw query function
    (``server._raw_query``, ``graph._query``, ...). Raises
    ``RuntimeError("refusing to wipe: ...")`` when the guard fails; nothing is
    deleted in that case.
    """
    why = wipe_refusal(query_fn)
    if why:
        raise RuntimeError(f"refusing to wipe: {why}")
    keep = sentinel_ids(query_fn)
    # ``n.id IS NULL OR``: for a node with no id, ``NOT n.id IN $keep`` is
    # null, so it would survive every wipe; only the
    # sentinel is kept.
    query_fn("MATCH (n) WHERE n.id IS NULL OR NOT n.id IN $keep DETACH DELETE n", {"keep": keep})


def _main(argv: list[str]) -> int:
    """``python test/_wipe.py write-sentinel`` — run once the local graph container is up.

    Reads the endpoint from the environment like every other graph client.
    The project root is put on sys.path so the script runs from anywhere.
    """
    import sys
    if argv[1:] != ["write-sentinel"]:
        print("usage: _wipe.py write-sentinel", file=sys.stderr)
        return 2
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.insert(0, root)
    try:
        # Inside the try: an interpreter without the project's dependencies
        # reports one line, not a traceback.
        from neptune_memory.graph import _raw_query
        sid = write_sentinel(_raw_query)
    except Exception as e:  # noqa: BLE001 — report and fail the caller
        print(f"sidecar sentinel not written: {e}", file=sys.stderr)
        return 1
    print(f"sidecar sentinel present: {sid}")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(_main(sys.argv))
