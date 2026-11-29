# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A loopback S3 and S3 Vectors endpoint for a test run, on request.

The trusted CI lane's task roles may write no S3 bucket (no task role
writes any bucket), and its graph is a local engine. Code under test that
stores content in S3 (ToolAction bodies, tiered content, S3 Vectors
entries) runs in worker subprocesses that no in-process mock reaches, so
those writes were denied and the records never reached the graph.

install() does nothing unless ``NM_TEST_S3_EMULATOR=1``. Then it starts a
moto server bound to 127.0.0.1 on a free port, points
``AWS_ENDPOINT_URL_S3`` and ``AWS_ENDPOINT_URL_S3VECTORS`` at it for this
process and every child, and creates the run's bucket
(``NEPTUNE_MEMORY_S3_BUCKET``, else ``neptune-memory-<graph id>``). AWS
credentials are left alone: other services (Bedrock) still need the real
ones, and the emulator does not check signatures. In-process ``mock_aws``
tests still intercept their own calls. A requested emulator that cannot
start raises, so the run fails rather than writing to real S3.

A nested test run (a test that starts pytest) finds ``NM_TEST_S3_EMULATOR_URL``
already set and reuses that server.
"""
import atexit
import os

_ENV_ON = "NM_TEST_S3_EMULATOR"
_ENV_URL = "NM_TEST_S3_EMULATOR_URL"
_ENDPOINT_VARS = ("AWS_ENDPOINT_URL_S3", "AWS_ENDPOINT_URL_S3VECTORS")
_HOST = "127.0.0.1"

_server = None


def _bucket() -> str:
    bucket = os.environ.get("NEPTUNE_MEMORY_S3_BUCKET")
    if bucket:
        return bucket
    gid = os.environ.get("NEPTUNE_GRAPH_ID")
    if not gid:
        raise RuntimeError(f"{_ENV_ON}=1 needs NEPTUNE_MEMORY_S3_BUCKET or NEPTUNE_GRAPH_ID")
    return f"neptune-memory-{gid}"


def _bypass_proxy(host: str) -> None:
    """Keep loopback requests off any configured HTTP proxy.

    Adds ``host`` to the bypass list without dropping an entry: the two
    spellings are merged and both set to the result. Python's proxy lookup
    prefers ``no_proxy`` to ``NO_PROXY`` when both are set, so setting only
    the lowercase one (to just ``host``) would hide every entry of an
    uppercase-only list, such as a CI lane's ``.amazonaws.com``, and send
    those requests through the proxy."""
    entries = []
    for var in ("NO_PROXY", "no_proxy"):
        for e in os.environ.get(var, "").split(","):
            e = e.strip()
            if e and e not in entries:
                entries.append(e)
    if host not in entries:
        entries.append(host)
    merged = ",".join(entries)
    os.environ["NO_PROXY"] = merged
    os.environ["no_proxy"] = merged


def _start_with_signals_blocked(server) -> None:
    """Start the server with SIGINT, SIGTERM and SIGHUP blocked in its threads.

    Threads take the creating thread's signal mask, so the server thread and
    the request threads it starts never receive a process-directed signal;
    the main thread does, as it would with no emulator. Code under test that
    holds signals with a per-thread mask (bin/setup's _signals_held) relies on
    being the only thread that can take them."""
    import signal
    held = {getattr(signal, n) for n in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, n)}
    try:
        old = signal.pthread_sigmask(signal.SIG_BLOCK, held)
    except (AttributeError, OSError, ValueError):
        old = None
    try:
        server.start()
    finally:
        if old is not None:
            signal.pthread_sigmask(signal.SIG_SETMASK, old)


def install() -> None:
    global _server
    if os.environ.get(_ENV_ON) != "1":
        return
    url = os.environ.get(_ENV_URL)
    if url:  # nested run: the outer run's server
        for var in _ENDPOINT_VARS:
            os.environ[var] = url
        return
    import logging

    from moto.server import ThreadedMotoServer

    # One request line per call on stderr would bury the test output.
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    _server = ThreadedMotoServer(ip_address=_HOST, port=0, verbose=False)
    _start_with_signals_blocked(_server)
    atexit.register(_server.stop)
    host, port = _server.get_host_and_port()
    url = f"http://{host}:{port}"
    _bypass_proxy(host)
    os.environ[_ENV_URL] = url
    for var in _ENDPOINT_VARS:
        os.environ[var] = url

    import boto3

    region = os.environ.get("AWS_DEFAULT_REGION") or os.environ.get("AWS_REGION") or "us-east-1"
    s3 = boto3.client("s3", region_name=region, endpoint_url=url)
    if region == "us-east-1":
        s3.create_bucket(Bucket=_bucket())
    else:
        s3.create_bucket(Bucket=_bucket(),
                         CreateBucketConfiguration={"LocationConstraint": region})
