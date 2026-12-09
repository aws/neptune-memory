# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""test_credential_isolation.py — verify named profile isolation.

Proves: MCP server reads from NEPTUNE_MEMORY_AWS_PROFILE, not [default],
even after _invalidate_clients() forces a Session re-creation.

Requires:
  - Local Neptune container on port 9876

Run:
  NEPTUNE_GRAPH_ID=local NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:9876 \
    python3 test/test_credential_isolation.py
"""
import os, re, sys

# Add project root to path (same as harness.py)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Safety: refuse to run against production
gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
if gid.startswith("g-") and len(gid) == 12:
    print("REFUSED: will not run against production graph", file=sys.stderr)
    sys.exit(1)

os.environ.setdefault("NEPTUNE_GRAPH_ID", "local")
os.environ.setdefault("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:9876")

import pytest  # noqa: E402

# --- Tests ---
# Each test_* function is one pytest case, run in definition order. A script
# run goes through pytest.main, so every lane runs and counts the same cases
# (T190).

def _outside_the_sandbox():
    """Context: AWS_SHARED_CREDENTIALS_FILE cleared for the block. The
    profile cases test the non-sandbox path; inside an agent credential
    sandbox (a session credentials file, graph._in_credential_sandbox)
    _get_profile deliberately ignores the pinned profile, so on such a host
    these cases failed with an empty message (T162). The sandbox path has
    its own cases (test_credential_seam.py)."""
    import contextlib
    @contextlib.contextmanager
    def _cm():
        old = os.environ.pop("AWS_SHARED_CREDENTIALS_FILE", None)
        try:
            yield
        finally:
            if old is not None:
                os.environ["AWS_SHARED_CREDENTIALS_FILE"] = old
    return _cm()

def test_get_profile_reads_env():
    """_get_profile() returns NEPTUNE_MEMORY_AWS_PROFILE when set."""
    from neptune_memory.graph import _get_profile
    old = os.environ.get("NEPTUNE_MEMORY_AWS_PROFILE")
    try:
        os.environ["NEPTUNE_MEMORY_AWS_PROFILE"] = "test-profile"
        with _outside_the_sandbox():
            assert _get_profile() == "test-profile"
    finally:
        if old: os.environ["NEPTUNE_MEMORY_AWS_PROFILE"] = old
        else: os.environ.pop("NEPTUNE_MEMORY_AWS_PROFILE", None)

def test_get_profile_returns_none_when_unset():
    """_get_profile() returns None when no profile env vars set."""
    from neptune_memory.graph import _get_profile
    old_nm = os.environ.pop("NEPTUNE_MEMORY_AWS_PROFILE", None)
    try:
        assert _get_profile() is None
    finally:
        if old_nm: os.environ["NEPTUNE_MEMORY_AWS_PROFILE"] = old_nm

def test_get_profile_ignores_aws_profile():
    """_get_profile() does NOT read AWS_PROFILE — boto3 handles that natively."""
    from neptune_memory.graph import _get_profile
    old_nm = os.environ.pop("NEPTUNE_MEMORY_AWS_PROFILE", None)
    old_aws = os.environ.get("AWS_PROFILE")
    try:
        os.environ["AWS_PROFILE"] = "should-be-ignored"
        assert _get_profile() is None
    finally:
        if old_nm: os.environ["NEPTUNE_MEMORY_AWS_PROFILE"] = old_nm
        if old_aws: os.environ["AWS_PROFILE"] = old_aws
        else: os.environ.pop("AWS_PROFILE", None)

def test_isolation_after_invalidate():
    """After _invalidate_clients(), server recreates Session via _get_profile()."""
    from neptune_memory.graph import _invalidate_clients, _raw_query
    _invalidate_clients()
    results = _raw_query("RETURN 1 AS n")
    assert results == [{"n": 1}], f"Expected [{{n: 1}}], got {results}"

def test_credential_hint_with_profile():
    """_credential_hint() includes profile name when set."""
    from neptune_memory.graph import _credential_hint
    old = os.environ.get("NEPTUNE_MEMORY_AWS_PROFILE")
    try:
        os.environ["NEPTUNE_MEMORY_AWS_PROFILE"] = "neptune-memory"
        with _outside_the_sandbox():
            hint = _credential_hint()
        assert "--profile neptune-memory" in hint
        # no hardcoded account IDs. Any 12-digit run, not one
        # named id, so the check holds for every account (and names none).
        assert not re.search(r"(?<![0-9])[0-9]{12}(?![0-9])", hint), hint
    finally:
        if old: os.environ["NEPTUNE_MEMORY_AWS_PROFILE"] = old
        else: os.environ.pop("NEPTUNE_MEMORY_AWS_PROFILE", None)

def test_credential_hint_without_profile():
    """_credential_hint() omits --profile when no profile configured."""
    from neptune_memory.graph import _credential_hint
    old = os.environ.pop("NEPTUNE_MEMORY_AWS_PROFILE", None)
    try:
        hint = _credential_hint()
        assert "--profile" not in hint
    finally:
        if old: os.environ["NEPTUNE_MEMORY_AWS_PROFILE"] = old

def test_validate_credentials_skips_local():
    """_validate_credentials() is a no-op for graph_id=local."""
    from neptune_memory.graph import _validate_credentials
    old = os.environ.get("NEPTUNE_GRAPH_ID")
    try:
        os.environ["NEPTUNE_GRAPH_ID"] = "local"
        _validate_credentials()  # should not raise, should not call STS
    finally:
        if old: os.environ["NEPTUNE_GRAPH_ID"] = old

def test_validate_credentials_startup_budget_does_not_hang():
    """F1: a slow STS call is bounded. _validate_credentials gives up after
    NEPTUNE_STARTUP_CRED_BUDGET_SECS and serves instead of blocking startup.
    (The mock puts the delay in get_caller_identity; the credential_process
    case, where botocore blocks inside client creation, is the next test.)"""
    from unittest.mock import patch, MagicMock
    import time as _t
    import neptune_memory.graph as _g
    import boto3

    slow = MagicMock()
    def _hang():
        _t.sleep(30)                      # far longer than the budget below
    slow.client.return_value.get_caller_identity.side_effect = _hang

    env = {"NEPTUNE_GRAPH_ID": "g-abcdef123456",
           "NEPTUNE_STARTUP_CRED_BUDGET_SECS": "0.3",
           "AWS_DEFAULT_REGION": "us-east-1"}
    old = {k: os.environ.get(k) for k in env}
    try:
        os.environ.update(env)
        with patch.object(boto3, "Session", return_value=slow):
            start = _t.monotonic()
            _g._validate_credentials()    # must return, not raise, not hang
            elapsed = _t.monotonic() - start
        assert elapsed < 5, f"startup blocked {elapsed:.1f}s past the budget"
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

def test_validate_credentials_budget_covers_credential_process():
    """F1 (AL2 run of rev 10): the budget covers the credential_process.

    botocore runs a profile's credential_process eagerly, inside
    Session.create_client, so the budget has to start before the STS client
    is created. A real botocore session with a credential_process that sleeps
    far past a 1 s budget: startup must give up after the budget and serve.
    Against rev 10 (client created before the budget) this blocks for the
    whole sleep and then fails with "Credential validation failed".
    """
    import shlex
    import tempfile
    import time as _t
    import neptune_memory.graph as _g

    tmp = tempfile.mkdtemp(prefix="nm-f1-")
    cfg = os.path.join(tmp, "config")
    creds = os.path.join(tmp, "credentials")
    slow = shlex.quote(sys.executable) + ' -c "import sys, time; time.sleep(8); sys.exit(1)"'
    with open(cfg, "w") as fh:
        fh.write("[profile nm-f1-slow]\ncredential_process = " + slow + "\n")
    open(creds, "w").close()
    env = {"NEPTUNE_GRAPH_ID": "g-abcdef123456",
           "NEPTUNE_STARTUP_CRED_BUDGET_SECS": "1",
           "NEPTUNE_MEMORY_AWS_PROFILE": "nm-f1-slow",
           "AWS_CONFIG_FILE": cfg,
           "AWS_SHARED_CREDENTIALS_FILE": creds,
           "AWS_DEFAULT_REGION": "us-east-1",
           "AWS_EC2_METADATA_DISABLED": "true"}
    cleared = ("AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
               "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN")
    old = {k: os.environ.get(k) for k in list(env) + list(cleared)}
    try:
        for k in cleared:
            os.environ.pop(k, None)
        os.environ.update(env)
        start = _t.monotonic()
        error = None
        try:
            _g._validate_credentials()    # must return (serving), not raise
        except Exception as exc:  # noqa: BLE001 — reported by the asserts
            error = exc
        elapsed = _t.monotonic() - start
        assert elapsed < 5, (f"startup blocked {elapsed:.1f}s with a 1 s budget "
                             f"(error: {str(error)[:120]!r})")
        assert error is None, f"startup failed instead of serving: {str(error)[:160]}"
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

def test_validate_credentials_budget_zero_runs_unbounded():
    """A 0 budget disables the bound: the probe runs inline and its result
    (here, a clean success) is honored."""
    from unittest.mock import patch, MagicMock
    import neptune_memory.graph as _g
    import boto3

    sess = MagicMock()
    sess.client.return_value.get_caller_identity.return_value = {"Account": "1"}
    env = {"NEPTUNE_GRAPH_ID": "g-abcdef123456",
           "NEPTUNE_STARTUP_CRED_BUDGET_SECS": "0",
           "AWS_DEFAULT_REGION": "us-east-1"}
    old = {k: os.environ.get(k) for k in env}
    try:
        os.environ.update(env)
        with patch.object(boto3, "Session", return_value=sess):
            _g._validate_credentials()
        sess.client.return_value.get_caller_identity.assert_called_once()
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

# --- Sanitize error tests ---

def test_sanitize_error_strips_access_keys():
    """_sanitize_error strips AKIA/ASIA key IDs."""
    from neptune_memory.graph import _sanitize_error
    msg = "Error with key AKIAIOSFODNN7EXAMPLE in request"
    assert "AKIAIOSFODNN7EXAMPLE" not in _sanitize_error(msg)
    assert "[REDACTED_KEY]" in _sanitize_error(msg)
    msg2 = "ExpiredToken: " + "ASIA" + "123456EXAMPLE000 is expired"
    assert "ASIA123456EXAMPLE000" not in _sanitize_error(msg2)

def test_sanitize_error_strips_arns():
    """_sanitize_error strips ARNs containing account IDs."""
    from neptune_memory.graph import _sanitize_error
    msg = "User: arn:aws:sts::123456789012:assumed-role/NeptuneMemory/session is not authorized"
    sanitized = _sanitize_error(msg)
    assert "123456789012" not in sanitized
    assert "[REDACTED_ARN]" in sanitized
    # Regional ARN (region contains hyphens)
    msg2 = "arn:aws:iam:us-east-1:987654321098:role/Admin denied"
    assert "987654321098" not in _sanitize_error(msg2)

def test_sanitize_error_passthrough_clean():
    """_sanitize_error passes through messages without credentials."""
    from neptune_memory.graph import _sanitize_error
    msg = "Connection timed out after 30s"
    assert _sanitize_error(msg) == msg

# --- Retry path tests (mock-based) ---

def _clear_embedding_env():
    """The default Titan provider must be selected; this file also runs as a
    plain script (test_all.py), so no pytest monkeypatch fixture is used."""
    for key in ("NEPTUNE_MEMORY_EMBEDDING_CONFIG", "NEPTUNE_MEMORY_EMBEDDING_MODEL"):
        os.environ.pop(key, None)


def test_embed_retry_success():
    """_embed retries on ExpiredToken and succeeds."""
    from unittest.mock import patch, MagicMock
    import json as _json, io
    from botocore.exceptions import ClientError
    import neptune_memory.graph as _g
    from neptune_memory.graph import _embed, _invalidate_clients
    _clear_embedding_env()
    _invalidate_clients()
    mock_bedrock = MagicMock()
    err = ClientError({"Error": {"Code": "ExpiredTokenException", "Message": "Token expired"}}, "InvokeModel")
    resp_body = io.BytesIO(_json.dumps({"embedding": [0.1, 0.2] * 512}).encode())
    mock_bedrock.invoke_model.side_effect = [err, {"body": resp_body}]
    # Make exceptions.ClientError match botocore.exceptions.ClientError
    mock_bedrock.exceptions.ClientError = ClientError
    _g._bedrock = mock_bedrock
    with patch.object(_g, "_get_bedrock", return_value=mock_bedrock), \
         patch.object(_g, "_raw_query", return_value=[{"model": _g.DEFAULT_EMBEDDING_MODEL}]):
        result = _embed("test text")
    assert result == [0.1, 0.2] * 512
    assert resp_body.closed
    assert mock_bedrock.invoke_model.call_count == 2, "Expected retry (2 calls)"
    _invalidate_clients()  # cleanup

def test_embed_retry_failure_raises():
    """_embed raises RuntimeError on second failure."""
    from unittest.mock import patch, MagicMock
    from botocore.exceptions import ClientError
    import neptune_memory.graph as _g
    from neptune_memory.graph import _embed, _invalidate_clients
    _clear_embedding_env()
    _invalidate_clients()
    mock_bedrock = MagicMock()
    err = ClientError({"Error": {"Code": "ExpiredTokenException", "Message": "Token expired"}}, "InvokeModel")
    mock_bedrock.invoke_model.side_effect = [err, Exception("Still expired")]
    mock_bedrock.exceptions.ClientError = ClientError
    _g._bedrock = mock_bedrock
    with patch.object(_g, "_get_bedrock", return_value=mock_bedrock), \
         patch.object(_g, "_raw_query", return_value=[{"model": _g.DEFAULT_EMBEDDING_MODEL}]):
        try:
            _embed("test text")
            assert False, "Should have raised RuntimeError"
        except RuntimeError as e:
            assert "Credential retry failed" in str(e)
    _invalidate_clients()  # cleanup

# --- Transient Bedrock errors (ModelErrorException) ---

def _embed_with(side_effect):
    """Run _embed against a stub client; return (result or exception, calls, sleeps)."""
    from unittest.mock import patch, MagicMock
    import neptune_memory.graph as _g
    from neptune_memory.graph import _embed, _invalidate_clients
    _invalidate_clients()
    mock_bedrock = MagicMock()
    mock_bedrock.invoke_model.side_effect = side_effect
    sleeps = []
    try:
        with patch.object(_g, "_get_bedrock", return_value=mock_bedrock), \
             patch.object(_g, "_raw_query", return_value=[{"model": _g.DEFAULT_EMBEDDING_MODEL}]), \
             patch.object(_g.time, "sleep", side_effect=sleeps.append):
            try:
                out = _embed("test text")
            except Exception as e:  # noqa: BLE001 - the test inspects it
                out = e
    finally:
        _invalidate_clients()
    return out, mock_bedrock.invoke_model.call_count, sleeps

def _bedrock_err(code):
    from botocore.exceptions import ClientError
    return ClientError({"Error": {"Code": code, "Message": "The system encountered an "
                                  "unexpected error during processing. Try your request again."}},
                       "InvokeModel")

def _ok_body():
    import json as _json, io
    return {"body": io.BytesIO(_json.dumps({"embedding": [0.1] * 1024}).encode())}

def test_embed_transient_retry_then_success():
    """ModelErrorException and ThrottlingException are retried with backoff."""
    out, calls, sleeps = _embed_with(
        [_bedrock_err("ModelErrorException"), _bedrock_err("ThrottlingException"), _ok_body()])
    assert out == [0.1] * 1024, f"expected the embedding, got {out!r}"
    assert calls == 3, f"expected 3 calls, got {calls}"
    assert len(sleeps) == 2 and sleeps[0] < sleeps[1], f"expected growing backoff, got {sleeps}"

def test_embed_transient_gives_up_after_max():
    """After 3 retries the original ClientError surfaces unchanged."""
    from botocore.exceptions import ClientError
    out, calls, sleeps = _embed_with([_bedrock_err("ModelErrorException")] * 10)
    assert isinstance(out, ClientError), f"expected ClientError, got {out!r}"
    assert out.response["Error"]["Code"] == "ModelErrorException"
    assert calls == 4, f"expected 1 try + 3 retries, got {calls}"
    assert sum(sleeps) <= 3.0, f"backoff budget exceeded: {sleeps}"

def test_embed_non_transient_not_retried():
    """ValidationException is raised on the first call, with no sleep."""
    from botocore.exceptions import ClientError
    out, calls, sleeps = _embed_with([_bedrock_err("ValidationException"), _ok_body()])
    assert isinstance(out, ClientError), f"expected ClientError, got {out!r}"
    assert calls == 1 and sleeps == [], f"calls={calls} sleeps={sleeps}"

def test_invalidate_preserves_graph_id():
    """_invalidate_clients preserves _graph_id and _endpoint."""
    from neptune_memory import graph
    from neptune_memory.graph import _invalidate_clients, _raw_query
    # Ensure client is initialized
    _raw_query("RETURN 1 AS n")
    old_gid = graph._graph_id
    old_ep = graph._endpoint
    _invalidate_clients()
    assert graph._graph_id == old_gid
    assert graph._endpoint == old_ep

if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
