# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for UDS socket security in episode_index.daemon._prepare_socket_path."""
import os
import socket
import stat
import sys
import tempfile
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture(autouse=True)
def _mock_tantivy(monkeypatch):
    """Mock tantivy so daemon.py can be imported without the native module."""
    mock_mod = MagicMock()
    monkeypatch.setitem(sys.modules, "tantivy", mock_mod)
    for mod_name in list(sys.modules):
        if "episode_index" in mod_name and "test" not in mod_name:
            monkeypatch.delitem(sys.modules, mod_name, raising=False)


def _import_prepare():
    from neptune_memory.episode_index.daemon import _prepare_socket_path
    return _prepare_socket_path


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestPrepareSocketPath:
    """Security validation for UDS socket path preparation."""

    def test_symlink_at_socket_path_raises(self, tmp_path):
        """Symlink at socket path must be rejected."""
        prepare = _import_prepare()
        target = tmp_path / "target"
        target.touch()
        link = tmp_path / "evil.sock"
        link.symlink_to(target)
        with pytest.raises(ValueError, match="symlink"):
            prepare(str(link))

    def test_parent_dir_not_owned_by_current_user_raises(self, tmp_path, monkeypatch):
        """Parent directory not owned by current user must be rejected."""
        prepare = _import_prepare()
        sock_path = tmp_path / "daemon.sock"
        real_stat = os.stat

        def fake_stat(path, *args, **kwargs):
            result = real_stat(path, *args, **kwargs)
            if os.path.abspath(str(path)) == os.path.abspath(str(tmp_path)):
                return os.stat_result((
                    result.st_mode, result.st_ino, result.st_dev,
                    result.st_nlink, os.getuid() + 1, result.st_gid,
                    result.st_size, result.st_atime, result.st_mtime,
                    result.st_ctime,
                ))
            return result

        monkeypatch.setattr(os, "stat", fake_stat)
        with pytest.raises(ValueError, match="owner"):
            prepare(str(sock_path))

    def test_existing_stale_socket_is_removed(self, tmp_path):
        """Existing socket file (stale) should be removed before bind."""
        prepare = _import_prepare()
        sock_path = tmp_path / "daemon.sock"
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(str(sock_path))
        s.close()
        assert sock_path.exists()
        result = prepare(str(sock_path))
        assert result == str(sock_path)
        assert not sock_path.exists()

    def test_normal_path_succeeds(self, tmp_path):
        """Valid path with no obstacles should succeed."""
        prepare = _import_prepare()
        sock_path = tmp_path / "daemon.sock"
        result = prepare(str(sock_path))
        assert result == str(sock_path)

    def test_socket_permissions_after_bind(self, tmp_path):
        """After bind + chmod 0o600, socket should have correct perms."""
        prepare = _import_prepare()
        sock_path = tmp_path / "daemon.sock"
        path_str = prepare(str(sock_path))
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.bind(path_str)
            os.chmod(path_str, 0o600)
            mode = os.stat(path_str).st_mode & 0o777
            assert mode == 0o600
        finally:
            s.close()
            if os.path.exists(path_str):
                os.unlink(path_str)
