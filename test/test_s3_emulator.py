# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""test/_s3_emulator.py: the opt-in loopback S3 endpoint for a test run.

Each case runs install() in a fresh interpreter, so this run's own
environment and any emulator it started are untouched.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent

_PROBE = r"""
import json, os, subprocess, sys
sys.path.insert(0, sys.argv[1])
import _s3_emulator
_s3_emulator.install()
out = {k: os.environ.get(k) for k in ("AWS_ENDPOINT_URL_S3", "AWS_ENDPOINT_URL_S3VECTORS",
                                       "NM_TEST_S3_EMULATOR_URL", "NO_PROXY", "no_proxy")}
import urllib.request
out["bypass_aws"] = bool(urllib.request.proxy_bypass_environment(
    "bedrock-runtime.us-east-1.amazonaws.com", urllib.request.getproxies_environment()))
if out["AWS_ENDPOINT_URL_S3"]:
    # A child process (as a worker subprocess is) writes and reads the bucket.
    child = subprocess.run([sys.executable, "-c",
        "import boto3, os;"
        "s3 = boto3.client('s3', region_name='us-east-1');"
        "b = os.environ['NEPTUNE_MEMORY_S3_BUCKET'];"
        "s3.put_object(Bucket=b, Key='k', Body=b'v');"
        "print(s3.get_object(Bucket=b, Key='k')['Body'].read().decode())"],
        capture_output=True, text=True)
    out["child"] = child.stdout.strip() or child.stderr[-500:]
print(json.dumps(out))
"""


def _run(extra_env):
    env = {k: v for k, v in os.environ.items()
           if k not in ("AWS_ENDPOINT_URL_S3", "AWS_ENDPOINT_URL_S3VECTORS",
                        "NM_TEST_S3_EMULATOR", "NM_TEST_S3_EMULATOR_URL")}
    env.update({"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test",
                "AWS_DEFAULT_REGION": "us-east-1",
                "NEPTUNE_MEMORY_S3_BUCKET": "nm-emulator-test-bucket"})
    env.pop("AWS_PROFILE", None)
    env.update(extra_env)
    r = subprocess.run([sys.executable, "-c", _PROBE, str(TEST_DIR)], env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-2000:]
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_off_by_default_sets_nothing():
    out = _run({})
    assert out["AWS_ENDPOINT_URL_S3"] is None
    assert out["NM_TEST_S3_EMULATOR_URL"] is None


def test_on_serves_loopback_s3_to_child_processes():
    out = _run({"NM_TEST_S3_EMULATOR": "1"})
    url = out["AWS_ENDPOINT_URL_S3"]
    assert url and url.startswith("http://127.0.0.1:"), url
    assert out["AWS_ENDPOINT_URL_S3VECTORS"] == url
    assert out["NM_TEST_S3_EMULATOR_URL"] == url
    assert "127.0.0.1" in out["NO_PROXY"].split(",")
    assert out["child"] == "v", out["child"]


def test_an_uppercase_only_no_proxy_list_keeps_its_entries():
    # A CI lane sets only NO_PROXY (with .amazonaws.com) and an HTTPS proxy
    # that refuses AWS hosts. Python prefers no_proxy when both are set, so
    # the emulator must not set a lowercase list that drops those entries.
    out = _run({"NM_TEST_S3_EMULATOR": "1", "HTTPS_PROXY": "http://proxy.invalid:1",
                "NO_PROXY": "localhost,.amazonaws.com"})
    for var in ("NO_PROXY", "no_proxy"):
        entries = out[var].split(",")
        assert {"localhost", ".amazonaws.com", "127.0.0.1"} <= set(entries), (var, entries)
    assert out["bypass_aws"] is True


def test_nested_run_reuses_the_outer_server():
    out = _run({"NM_TEST_S3_EMULATOR": "1",
                "NM_TEST_S3_EMULATOR_URL": "http://127.0.0.1:1"})
    assert out["AWS_ENDPOINT_URL_S3"] == "http://127.0.0.1:1"
    assert out["AWS_ENDPOINT_URL_S3VECTORS"] == "http://127.0.0.1:1"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
