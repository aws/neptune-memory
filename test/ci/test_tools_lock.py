# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Policy tests for tests/tools.lock and tests/install_tools.py (R14, T10).

The lint/security tools the hosted `lint` job runs (actionlint, zizmor,
ruff) are pinned to an exact version and to a sha256 for every platform
artifact. The installer downloads an artifact, verifies its sha256
BEFORE anything else touches the bytes, and never hands a download to a
shell. These tests are offline: downloads are injected as bytes.
"""
import ast
import hashlib
import importlib.util
import io
import json
import os
import re
import sys
import tarfile
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LOCK = os.path.join(ROOT, "tests", "tools.lock")
INSTALLER = os.path.join(ROOT, "tests", "install_tools.py")

REQUIRED_TOOLS = {"actionlint", "zizmor", "ruff"}
REQUIRED_PLATFORMS = {"linux-x86_64", "linux-arm64", "darwin-x86_64", "darwin-arm64"}
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
EXACT_VERSION_RE = re.compile(r"^[0-9]+(\.[0-9]+)+$")


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_tools", INSTALLER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _lock():
    with open(LOCK, encoding="utf-8") as f:
        return json.load(f)


def test_every_tool_pinned_with_sha256():
    lock = _lock()
    tools = lock["tools"]
    assert REQUIRED_TOOLS <= set(tools), f"missing tools: {REQUIRED_TOOLS - set(tools)}"
    for name, tool in tools.items():
        assert EXACT_VERSION_RE.match(tool["version"]), f"{name}: version not exact: {tool['version']!r}"
        assert tool["kind"] in {"wheel", "tarball"}, f"{name}: unknown kind {tool['kind']!r}"
        artifacts = tool["artifacts"]
        assert REQUIRED_PLATFORMS <= set(artifacts), (
            f"{name}: missing platforms {REQUIRED_PLATFORMS - set(artifacts)}")
        for plat, art in artifacts.items():
            assert SHA256_RE.match(art["sha256"]), f"{name}/{plat}: bad sha256"
            assert art["url"].startswith("https://"), f"{name}/{plat}: url not https"
            # The pinned version must be the one the artifact actually is.
            assert tool["version"] in art["url"].rsplit("/", 1)[-1], (
                f"{name}/{plat}: url filename does not carry version {tool['version']}")
        if tool["kind"] == "tarball":
            assert tool.get("member"), f"{name}: tarball needs the binary member name"


def test_lock_every_sha256_unique():
    # A copy-pasted hash would pass the format check but pin nothing.
    shas = [a["sha256"] for t in _lock()["tools"].values() for a in t["artifacts"].values()]
    assert len(shas) == len(set(shas))


def _fake_lock(tmp, sha, kind="tarball", member="demo"):
    lock = {"schema": 1, "tools": {"demo": {
        "version": "1.2.3", "kind": kind, "member": member,
        "artifacts": {"linux-x86_64": {
            "url": "https://example.invalid/demo_1.2.3_linux_amd64.tar.gz",
            "sha256": sha}}}}}
    path = os.path.join(tmp, "tools.lock")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(lock, f)
    return path


def _tarball(member="demo", data=b"#!/bin/false\n"):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(member)
        info.size = len(data)
        info.mode = 0o755
        tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_installer_rejects_checksum_mismatch():
    inst = _load_installer()
    payload = _tarball()
    wrong = hashlib.sha256(b"something else").hexdigest()
    with tempfile.TemporaryDirectory() as tmp:
        lock = _fake_lock(tmp, wrong)
        dest = os.path.join(tmp, "bin")
        with pytest.raises(inst.ChecksumMismatch):
            inst.install("demo", lock_path=lock, dest=dest,
                         platform="linux-x86_64", fetch=lambda url: payload)
        # Nothing from the rejected download may be left behind.
        assert not os.path.exists(os.path.join(dest, "demo"))
        leftovers = [n for n in os.listdir(tmp) if n not in {"tools.lock", "bin"}]
        assert leftovers == []


def test_installer_installs_on_matching_checksum():
    inst = _load_installer()
    payload = _tarball()
    with tempfile.TemporaryDirectory() as tmp:
        lock = _fake_lock(tmp, hashlib.sha256(payload).hexdigest())
        dest = os.path.join(tmp, "bin")
        path = inst.install("demo", lock_path=lock, dest=dest,
                            platform="linux-x86_64", fetch=lambda url: payload)
        assert path == os.path.join(dest, "demo")
        assert os.access(path, os.X_OK)


@pytest.mark.parametrize("member", ["../demo", "bin/../../demo", "/tmp/demo"])
def test_installer_rejects_tarball_path_escape(member):
    """A lock member that would escape is refused by the member-path guard.

    The archive really contains that member and the hash matches, so the only
    thing that can stop the install is the path check (not "member not
    found" or a checksum mismatch). It must refuse before downloading.
    """
    inst = _load_installer()
    payload = _tarball(member=member)
    fetched = []

    def fetch(url):
        fetched.append(url)
        return payload

    with tempfile.TemporaryDirectory() as tmp:
        lock = _fake_lock(tmp, hashlib.sha256(payload).hexdigest(), member=member)
        dest = os.path.join(tmp, "bin")
        with pytest.raises(inst.InstallError, match="unsafe member path"):
            inst.install("demo", lock_path=lock, dest=dest,
                         platform="linux-x86_64", fetch=fetch)
        assert fetched == [], "path check must run before any download"
        assert not os.path.exists(os.path.join(tmp, "demo"))
        assert not os.path.exists(os.path.join(dest, "demo"))


def test_installer_rejects_non_https_url():
    inst = _load_installer()
    payload = _tarball()
    with tempfile.TemporaryDirectory() as tmp:
        lock = _fake_lock(tmp, hashlib.sha256(payload).hexdigest())
        with open(lock, encoding="utf-8") as f:
            data = json.load(f)
        data["tools"]["demo"]["artifacts"]["linux-x86_64"]["url"] = "http://example.invalid/demo_1.2.3.tar.gz"
        with open(lock, "w", encoding="utf-8") as f:
            json.dump(data, f)
        with pytest.raises(inst.InstallError):
            inst.install("demo", lock_path=lock, dest=os.path.join(tmp, "bin"),
                         platform="linux-x86_64", fetch=lambda url: payload)


def test_installer_never_pipes_to_a_shell():
    with open(INSTALLER, encoding="utf-8") as f:
        src = f.read()
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "shell":
            assert isinstance(node.value, ast.Constant) and node.value.value is False, (
                "installer passes shell=<non-False>")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in {"system", "popen"}, f"installer calls os.{node.func.attr}"
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert not re.search(r"\|\s*(ba|z|da)?sh\b", node.value), "pipe-to-shell string"
            assert node.value not in {"sh", "bash", "zsh", "/bin/sh", "/bin/bash"}, (
                "installer names a shell")


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
