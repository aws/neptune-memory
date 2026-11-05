#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Install the pinned lint/security tools from tests/tools.lock (R14, T10).

For each tool the installer downloads the artifact for this platform,
checks its sha256 against the lock BEFORE the bytes are parsed or
written anywhere, then extracts exactly one named member (the tool
binary) into the destination directory. It never runs a shell, never
executes the download, and never follows a redirect off https.

Usage:
    python tests/install_tools.py --dest .tools/bin            # all tools
    python tests/install_tools.py --dest .tools/bin ruff zizmor
"""
import argparse
import hashlib
import io
import json
import os
import platform as _platform
import stat
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile

LOCK_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools.lock")
MAX_BYTES = 200 * 1024 * 1024  # largest pinned artifact is ~25 MB


class InstallError(Exception):
    """The lock or the artifact cannot be installed safely."""


class ChecksumMismatch(InstallError):
    """The downloaded bytes do not match the pinned sha256."""


def current_platform():
    system = sys.platform
    machine = _platform.machine().lower()
    arch = {"x86_64": "x86_64", "amd64": "x86_64",
            "arm64": "arm64", "aarch64": "arm64"}.get(machine)
    if system.startswith("linux"):
        os_name = "linux"
    elif system == "darwin":
        os_name = "darwin"
    else:
        os_name = None
    if not (os_name and arch):
        raise InstallError(f"unsupported platform: {system}/{machine}")
    return f"{os_name}-{arch}"


class _HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise InstallError(f"refusing non-https redirect to {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def https_fetch(url):
    """Download url into memory, bounded by MAX_BYTES."""
    if not url.startswith("https://"):
        raise InstallError(f"refusing non-https url {url}")
    opener = urllib.request.build_opener(_HttpsOnlyRedirect)
    try:
        with opener.open(url, timeout=120) as resp:
            data = resp.read(MAX_BYTES + 1)
    except (urllib.error.URLError, OSError) as e:
        raise InstallError(f"{url}: download failed: {e}") from e
    if len(data) > MAX_BYTES:
        raise InstallError(f"{url}: larger than {MAX_BYTES} bytes")
    return data


def load_lock(lock_path=LOCK_PATH):
    with open(lock_path, encoding="utf-8") as f:
        lock = json.load(f)
    if lock.get("schema") != 1:
        raise InstallError(f"{lock_path}: unsupported schema {lock.get('schema')!r}")
    return lock


def _extract_member(kind, data, member):
    """Return the bytes and mode of exactly `member` from a verified artifact."""
    if kind == "tarball":
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
            for info in tf.getmembers():
                if info.name == member:
                    if not info.isfile():
                        raise InstallError(f"{member}: not a regular file")
                    return tf.extractfile(info).read()
        raise InstallError(f"member {member!r} not found in tarball")
    if kind == "wheel":
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            try:
                return zf.read(member)
            except KeyError:
                raise InstallError(f"member {member!r} not found in wheel") from None
    raise InstallError(f"unknown artifact kind {kind!r}")


def install(name, lock_path=LOCK_PATH, dest=None, platform=None, fetch=https_fetch):
    """Install one pinned tool; return the path of the installed binary."""
    tool = load_lock(lock_path)["tools"].get(name)
    if tool is None:
        raise InstallError(f"{name}: not in {lock_path}")
    plat = platform or current_platform()
    art = tool["artifacts"].get(plat)
    if art is None:
        raise InstallError(f"{name}: no artifact for {plat}")
    url, want = art["url"], art["sha256"].lower()
    if not url.startswith("https://"):
        raise InstallError(f"{name}: refusing non-https url {url}")
    member = tool.get("member") or name
    # The binary lands under its bare tool name; a member path must not
    # be able to choose where it is written.
    if os.path.isabs(member) or ".." in member.split("/"):
        raise InstallError(f"{name}: unsafe member path {member!r}")

    data = fetch(url)
    got = hashlib.sha256(data).hexdigest()
    if got != want:
        # Verify first: nothing below this line sees unverified bytes.
        raise ChecksumMismatch(f"{name} {tool['version']} ({plat}): sha256 {got} != pinned {want}")

    binary = _extract_member(tool["kind"], data, member)
    dest = dest or os.path.join(os.getcwd(), ".tools", "bin")
    os.makedirs(dest, exist_ok=True)
    target = os.path.join(dest, name)
    # Write to a temp file in dest and rename, so a failed write never
    # leaves a half-written binary under the tool's name.
    fd, tmp = tempfile.mkstemp(prefix=f".{name}.", dir=dest)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(binary)
        os.chmod(tmp, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
        os.replace(tmp, target)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return target


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("tools", nargs="*", help="tools to install (default: all in the lock)")
    ap.add_argument("--dest", default=os.path.join(".tools", "bin"))
    ap.add_argument("--lock", default=LOCK_PATH)
    args = ap.parse_args(argv)
    names = args.tools or sorted(load_lock(args.lock)["tools"])
    for name in names:
        try:
            path = install(name, lock_path=args.lock, dest=args.dest)
        except InstallError as e:
            print(f"install_tools: {e}", file=sys.stderr)
            return 1
        print(f"installed {name} -> {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
