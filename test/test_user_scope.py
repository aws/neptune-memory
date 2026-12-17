# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""neptune_memory/user_scope.py: the human user's /Users/{login}.

Unit tests, no graph: ScopeCreate and _resolve_id are replaced. The graph path
(the ensured scope, the agent's scope-id, adoption refused) is covered end to
end by bin/tmux/test-window.sh SC01, SC06 and SC07.

US01 login = NEPTUNE_MEMORY_USER_LOGIN, else the OS user (getpass); lower-cased
US02 no login, "unknown" (any case) or a non-token login (space, "/", backtick,
     "..", "@", too long) -> None, and ensure_user_scope refuses
     (LoginRequired) without calling ScopeCreate: never the unknown user scope
US03 ensure: root "Users" (workspace, ensure, no parent), then the login as a
     feature child of that root (ensure, parent = the root's id)
US04 a ScopeCreate error is raised, not returned as an id
US05 a returned id other than the derived one (an adopted same-named scope)
     is refused (UserScopeConflict), for the root and for the child
US07 a derived id taken by a non-scope ({"error": "... is taken by ..."}) is
     UserScopeConflict; other errors are RuntimeError with only the error text
US06 derived_scope_id matches the server's recipe (server._scope_ensure)
"""

import hashlib
import json
import os
import sys
import unittest

import pytest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from neptune_memory import user_scope  # noqa: E402

BASE = "https://g.example/"


def _iri(sid):
    return BASE + "scope/" + sid


ROOT = user_scope.derived_scope_id("workspace", "Users")


def _child(login):
    return user_scope.derived_scope_id("feature", login, _iri(ROOT))


class _Recorder:
    def __init__(self, replies):
        self.calls, self.replies = [], list(replies)

    def __call__(self, **kw):
        self.calls.append(kw)
        return json.dumps(self.replies.pop(0))


def _patched(rec):
    server = mock.MagicMock()
    server.ScopeCreate = rec
    graph = mock.MagicMock()
    graph._resolve_id = lambda s: s if s.startswith("http") else BASE + s
    return mock.patch.dict(sys.modules, {"neptune_memory.server": server,
                                         "neptune_memory.graph": graph})


class TestUserScope(unittest.TestCase):
    def test_us01_login_env_then_os_user(self):
        with mock.patch.dict(os.environ, {"NEPTUNE_MEMORY_USER_LOGIN": " Alice "}):
            self.assertEqual(user_scope.user_login(), "alice")
        with mock.patch.dict(os.environ, {"NEPTUNE_MEMORY_USER_LOGIN": ""}), \
                mock.patch("getpass.getuser", return_value="bob"):
            self.assertEqual(user_scope.user_login(), "bob")

    def test_us02_unusable_login_refuses(self):
        rec = _Recorder([])
        with mock.patch.dict(os.environ, {"NEPTUNE_MEMORY_USER_LOGIN": ""}), \
                mock.patch("getpass.getuser", side_effect=OSError("no user")), \
                _patched(rec):
            self.assertIsNone(user_scope.user_login())
            with self.assertRaises(user_scope.LoginRequired):
                user_scope.ensure_user_scope()
        for v in ("unknown", "UNKNOWN", " Unknown ", "john smith", "a/b", "..",
                  "x`y", "alice@REALM", "CORP\\alice", "a" * 65):
            with mock.patch.dict(os.environ, {"NEPTUNE_MEMORY_USER_LOGIN": v}), _patched(rec):
                self.assertIsNone(user_scope.user_login(), v)
                with self.assertRaises(user_scope.LoginRequired, msg=v):
                    user_scope.ensure_user_scope()
                with self.assertRaises(user_scope.LoginRequired, msg=v):
                    user_scope.ensure_user_scope(v)
        self.assertEqual(rec.calls, [])

    def test_us03_root_then_child(self):
        rec = _Recorder([{"id": _iri(ROOT)}, {"id": _iri(_child("carol"))}])
        with _patched(rec):
            sid = user_scope.ensure_user_scope("Carol")
        self.assertEqual(sid, "scope/" + _child("carol"))
        self.assertEqual(rec.calls[0], {"name": "Users", "kind": "workspace", "ensure": True,
                                        "parent_scope_id": None, "echo": False})
        self.assertEqual(rec.calls[1], {"name": "carol", "kind": "feature", "ensure": True,
                                        "parent_scope_id": "scope/" + ROOT, "echo": False})

    def test_us04_error_raised(self):
        rec = _Recorder([{"error": "boom"}])
        with _patched(rec), self.assertRaises(RuntimeError):
            user_scope.ensure_user_scope("dave")

    def test_us05_adopted_scope_refused(self):
        rec = _Recorder([{"id": _iri("S-0000aaaaaaaa")}])
        with _patched(rec), self.assertRaises(user_scope.UserScopeConflict):
            user_scope.ensure_user_scope("erin")
        rec = _Recorder([{"id": _iri(ROOT)}, {"id": _iri("S-0000bbbbbbbb")}])
        with _patched(rec), self.assertRaises(user_scope.UserScopeConflict):
            user_scope.ensure_user_scope("erin")

    def test_us07_taken_id_and_error_text(self):
        rec = _Recorder([{"error": "S-0000aaaaaaaa is taken by a node that is not a workspace scope named 'Users'"}])
        with _patched(rec), self.assertRaises(user_scope.UserScopeConflict):
            user_scope.ensure_user_scope("fay")
        rec = _Recorder([{"error": "boom", "extra": "do-not-show"}])
        with _patched(rec), self.assertRaises(RuntimeError) as cm:
            user_scope.ensure_user_scope("fay")
        self.assertNotIsInstance(cm.exception, user_scope.UserScopeConflict)
        self.assertIn("boom", str(cm.exception))
        self.assertNotIn("do-not-show", str(cm.exception))

    def test_us06_recipe_matches_server(self):
        src = (Path(__file__).resolve().parent.parent / "neptune_memory" / "server.py").read_text()
        self.assertIn('return "S-" + _hashlib.md5("\\x1f".join(parts).encode()).hexdigest()[:12]', src)
        self.assertIn('_iri("scope", _local(kind, name, parent_iri))', src)
        self.assertEqual(user_scope.derived_scope_id("workspace", "Users"),
                         "S-" + hashlib.md5("workspace\x1fUsers".encode()).hexdigest()[:12])


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases.
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
