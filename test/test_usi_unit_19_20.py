# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""USI v10.1 unit tests T-UNIT-19 / T-UNIT-20: the session id
has exactly ONE channel, {cwd}/neptune-memory-state/session-id, written only
by bin/tmux/nm-run-state.

  T-UNIT-19  static: no NEPTUNE_MEMORY_SESSION_ID in bin/ (incl. bin/tmux),
             hooks/ or neptune_memory/, except session_identity.py's module
             docstring and bin/setup's _strip_session_from_config (which
             removes a legacy copy); no code writes a session key into an
             mcpServers env block.
  T-UNIT-20  static: nothing but nm-run-state opens the session-id file for
             writing; session_identity.write_session_file invokes
             nm-run-state. Behaviour of `nm-run-state session-id` in temp dirs
             (exit 0/1/2/3, modes, no temp files left, atomic replace).

Pure unit tests: no graph, no network, no tmux. F9: graph/AWS env cleared.
"""
import ast
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
NM_RUN_STATE = REPO / "bin" / "tmux" / "nm-run-state"
ENV_VAR = "NEPTUNE_MEMORY_SESSION_ID"
STATE = "neptune-memory-state"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("NEPTUNE_GRAPH_ID", "AWS_PROFILE", "AWS_ACCESS_KEY_ID",
              "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", ENV_VAR,
              "NEPTUNE_MEMORY_WORKSPACE"):
        monkeypatch.delenv(k, raising=False)


# ── source inventory ──────────────────────────────────────────────────

def _code_files():
    """Text source files under bin/ (incl. bin/tmux), hooks/, neptune_memory/."""
    out = []
    for root in ("bin", "hooks", "neptune_memory"):
        for p in sorted((REPO / root).rglob("*")):
            if not p.is_file() or "__pycache__" in p.parts or p.suffix in (".pyc", ".md"):
                continue
            try:
                p.read_text()
            except (UnicodeDecodeError, OSError):
                continue
            out.append(p)
    return out


def _is_python(p: Path) -> bool:
    if p.suffix == ".py":
        return True
    try:
        first = p.read_text().split("\n", 1)[0]
    except (UnicodeDecodeError, OSError):
        return False
    return first.startswith("#!") and "python" in first


def _docstring_lines(p: Path) -> set:
    tree = ast.parse(p.read_text())
    doc = tree.body[0] if tree.body and isinstance(tree.body[0], ast.Expr) else None
    if doc is None or not isinstance(getattr(doc, "value", None), ast.Constant):
        return set()
    return set(range(doc.lineno, doc.end_lineno + 1))


def _assign_lines(p: Path, name: str) -> set:
    """Lines of the module-level assignment to *name*."""
    tree = ast.parse(p.read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            return set(range(node.lineno, node.end_lineno + 1))
    return set()


def _function_lines(p: Path, name: str) -> set:
    tree = ast.parse(p.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return set(range(node.lineno, node.end_lineno + 1))
    raise AssertionError(f"{p}: function {name} not found")


# ── T-UNIT-19: no session env var anywhere in the code ────────────────

class TestNoSessionEnvVar:

    def test_inventory_is_not_empty(self):
        files = {p.relative_to(REPO).as_posix() for p in _code_files()}
        for must in ("bin/setup", "bin/worker-loop", "bin/strands-worker",
                     "bin/tmux/tmux-dispatch-task", "bin/tmux/lib-launch-command.sh",
                     "hooks/stop", "neptune_memory/graph.py"):
            assert must in files, must

    def test_env_var_name_only_in_allowed_places(self):
        allowed = {
            REPO / "neptune_memory" / "session_identity.py":
                _docstring_lines(REPO / "neptune_memory" / "session_identity.py"),
            REPO / "bin" / "setup":
                _function_lines(REPO / "bin" / "setup", "_strip_session_from_config"),
            # The control center's launcher drops the variable from every
            # child's environment (it never reads it): its docstring and the
            # one constant that names it.
            REPO / "neptune_memory" / "control" / "envbuild.py":
                _docstring_lines(REPO / "neptune_memory" / "control" / "envbuild.py")
                | _assign_lines(REPO / "neptune_memory" / "control" / "envbuild.py", "SESSION_ENV"),
        }
        hits = []
        for p in _code_files():
            for i, ln in enumerate(p.read_text().splitlines(), 1):
                if ENV_VAR in ln and i not in allowed.get(p, set()):
                    hits.append(f"{p.relative_to(REPO)}:{i}: {ln.strip()}")
        assert not hits, "session env var outside the allowed places:\n" + "\n".join(hits)

    def test_strip_function_is_the_one_setup_reference(self):
        """The bin/setup exemption is a remover, not a writer."""
        src = (REPO / "bin" / "setup").read_text().splitlines()
        lines = _function_lines(REPO / "bin" / "setup", "_strip_session_from_config")
        body = "\n".join(src[i - 1] for i in sorted(lines))
        assert f'del env_block["{ENV_VAR}"]' in body
        assert not re.search(rf'\[\s*["\']{ENV_VAR}["\']\s*\]\s*=', body)

    def test_session_identity_has_no_env_constant(self):
        sys.path.insert(0, str(REPO))
        from neptune_memory import session_identity as si
        assert not hasattr(si, "ENV_SESSION")
        assert "ENV_SESSION" not in si.__all__

    def test_no_session_key_assigned_into_an_env_dict(self):
        """No code sets env['..SESSION..'] = ... or {'..SESSION..': ...} for an
        mcpServers env block or a child env (the dispatch/setup/worker python)."""
        pat_set = re.compile(r"""\[\s*['"]([A-Z0-9_]*SESSION[A-Z0-9_]*)['"]\s*\]\s*=(?!=)""")
        ok = {"AWS_SESSION_TOKEN",            # credentials, not the session id
              "NEPTUNE_DISPATCH_SESSION_ID"}  # worker-loop -> tmux-dispatch-task, which
                                              # hands it to nm-run-state --session only
        hits = []
        for p in _code_files():
            if p == NM_RUN_STATE:
                continue
            for i, ln in enumerate(p.read_text().splitlines(), 1):
                for m in pat_set.finditer(ln):
                    if m.group(1) not in ok:
                        hits.append(f"{p.relative_to(REPO)}:{i}: {ln.strip()}")
        assert not hits, "\n".join(hits)

    def test_dispatch_env_block_keys_have_no_session(self):
        src = (REPO / "bin" / "tmux" / "tmux-dispatch-task").read_text()
        start = src.index("for k, v in [(")
        block = src[start:src.index("]:", start)]
        keys = re.findall(r"\('([A-Z0-9_]+)'", block)
        assert keys and "NEPTUNE_GRAPH_ID" in keys, keys
        assert not [k for k in keys if "SESSION" in k], keys

    def test_worker_loop_mcp_env_has_no_session(self):
        src = (REPO / "bin" / "worker-loop").read_text()
        calls = re.findall(r"mcp_env=\{([^}]*)\}", src)
        assert calls, "worker-loop no longer stages an mcp_env (update this test)"
        for c in calls:
            assert "SESSION" not in c, c


# ── T-UNIT-20: nm-run-state is the one writer ─────────────────────────

_PY_WRITE = re.compile(
    r"""open\([^)]*['"](w|a|x|r\+|w\+|a\+)b?['"]|write_text\(|write_bytes\(|"""
    r"""O_WRONLY|O_RDWR|O_CREAT|os\.(rename|replace)\(|shutil\.(copy|move)""")
_SH_WRITE = re.compile(r"""(>{1,2}\s*\S*session-id)|\btee\b|\b(cp|mv|install|ln)\b""")
_SESSION_FILE_TOKENS = ("session-id", "_FILE_NAME", "_SESSION_FILE", "session_file(")


class TestOneWriter:

    def _python_write_sites(self, p: Path):
        lines = p.read_text().splitlines()
        sites = []
        for i, ln in enumerate(lines):
            if ln.lstrip().startswith("#") or not _PY_WRITE.search(ln):
                continue
            window = "\n".join(w for w in lines[max(0, i - 3):i + 2]
                                if not w.lstrip().startswith("#"))
            if any(t in window for t in _SESSION_FILE_TOKENS):
                sites.append(f"{p.relative_to(REPO)}:{i + 1}: {ln.strip()}")
        return sites

    def test_no_other_code_writes_the_session_file(self):
        hits = []
        for p in _code_files():
            if p == NM_RUN_STATE:
                continue
            if p.parent.name == "tmux" and p.name.startswith("test-"):
                continue  # shell test scripts (they only read the file)
            if _is_python(p):
                hits += self._python_write_sites(p)
            else:
                for i, ln in enumerate(p.read_text().splitlines(), 1):
                    if ln.lstrip().startswith("#") or "session-id" not in ln:
                        continue
                    if _SH_WRITE.search(ln) and "nm-run-state" not in ln and "_RUN_STATE" not in ln \
                            and '"$rs" session-id' not in ln:
                        hits.append(f"{p.relative_to(REPO)}:{i}: {ln.strip()}")
        # bin/setup's one-time move removes the OLD v7 {agent}/session-id with
        # os.unlink, which _PY_WRITE does not match; nothing else may appear.
        assert not hits, "session-id written outside nm-run-state:\n" + "\n".join(hits)

    def test_write_session_file_invokes_nm_run_state(self):
        src = (REPO / "neptune_memory" / "session_identity.py").read_text()
        tree = ast.parse(src)
        fn = next(n for n in ast.walk(tree)
                  if isinstance(n, ast.FunctionDef) and n.name == "write_session_file")
        body = ast.get_source_segment(src, fn)
        assert "_writer().main(" in body and '"session-id"' in body and '"--session"' in body
        assert not _PY_WRITE.search(body), "write_session_file must not write the file itself"
        loader = ast.get_source_segment(src, next(
            n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_writer"))
        assert "_nm_run_state()" in loader, "the writer module is bin/tmux/nm-run-state"

    def test_nm_run_state_resolves_to_repo_copy(self):
        sys.path.insert(0, str(REPO))
        from neptune_memory import session_identity as si
        assert Path(si._nm_run_state()).resolve() == NM_RUN_STATE.resolve()


# ── nm-run-state session-id behaviour (subprocess, temp dirs) ─────────

def _rs(*args, env=None):
    e = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp")}
    e.update(env or {})
    return subprocess.run([sys.executable, str(NM_RUN_STATE), *args],
                          capture_output=True, text=True, env=e, timeout=30)


def _ws(tmp_path, entries):
    p = tmp_path / "workspace.json"
    p.write_text(json.dumps({"windows": entries}))
    return p


def _file(d):
    return Path(d) / STATE / "session-id"


def _leftovers(d):
    sd = Path(d) / STATE
    return sorted(x.name for x in sd.iterdir() if x.name.startswith(".")) if sd.is_dir() else []


class TestNmRunStateExit0:

    def test_written_from_label(self, tmp_path):
        d = tmp_path / "run"
        d.mkdir()
        ws = _ws(tmp_path, [{"label": "L1", "session_id": "session/s-0123456789ab"}])
        r = _rs("session-id", "--dir", str(d), "--label", "L1", "--workspace", str(ws))
        assert r.returncode == 0, r.stderr
        assert _file(d).read_text() == "session/s-0123456789ab\n"

    def test_written_from_label_via_env_workspace(self, tmp_path):
        d = tmp_path / "run"
        d.mkdir()
        ws = _ws(tmp_path, [{"label": "L1", "session_id": "session/s-01234567"}])
        r = _rs("session-id", "--dir", str(d), "--label", "L1",
                env={"NEPTUNE_MEMORY_WORKSPACE": str(ws)})
        assert r.returncode == 0, r.stderr
        assert _file(d).read_text() == "session/s-01234567\n"

    def test_written_from_session(self, tmp_path):
        r = _rs("session-id", "--dir", str(tmp_path), "--session", "session/s-abcdef012345")
        assert r.returncode == 0, r.stderr
        assert _file(tmp_path).read_text() == "session/s-abcdef012345\n"

    @pytest.mark.parametrize("bare", ["s-abcdef012345", "s-abcdef01"])
    def test_bare_id_written_with_prefix(self, tmp_path, bare):
        r = _rs("session-id", "--dir", str(tmp_path), "--session", bare)
        assert r.returncode == 0, r.stderr
        assert _file(tmp_path).read_text() == f"session/{bare}\n"

    def test_bare_entry_id_written_with_prefix(self, tmp_path):
        ws = _ws(tmp_path, [{"label": "L1", "session_id": "s-0123456789ab"}])
        r = _rs("session-id", "--dir", str(tmp_path), "--label", "L1", "--workspace", str(ws))
        assert r.returncode == 0, r.stderr
        assert _file(tmp_path).read_text() == "session/s-0123456789ab\n"

    def test_modes_and_no_temp_files(self, tmp_path, monkeypatch):
        old = os.umask(0o022)
        try:
            r = _rs("session-id", "--dir", str(tmp_path), "--session", "session/s-0123456789ab")
        finally:
            os.umask(old)
        assert r.returncode == 0, r.stderr
        assert stat.S_IMODE(os.stat(tmp_path / STATE).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(_file(tmp_path)).st_mode) == 0o600
        assert _leftovers(tmp_path) == []

    def test_loose_existing_modes_tightened(self, tmp_path):
        sd = tmp_path / STATE
        sd.mkdir(mode=0o755)
        sd.chmod(0o755)
        r = _rs("session-id", "--dir", str(tmp_path), "--session", "session/s-0123456789ab")
        assert r.returncode == 0, r.stderr
        assert stat.S_IMODE(os.stat(sd).st_mode) == 0o700

    def test_replaces_old_content_atomically(self, tmp_path):
        """The old content is replaced, never left partial: readers only ever
        see a whole value. (No inode check: tmpfs/overlay may reuse it.)"""
        assert _rs("session-id", "--dir", str(tmp_path), "--session",
                   "session/s-aaaaaaaaaaaa").returncode == 0
        values = {"session/s-aaaaaaaaaaaa\n", "session/s-bbbbbbbbbbbb\n"}
        seen, stop = set(), threading.Event()

        def reader():
            while not stop.is_set():
                try:
                    seen.add(_file(tmp_path).read_text())
                except FileNotFoundError:
                    seen.add("<missing>")

        t = threading.Thread(target=reader)
        t.start()
        try:
            for i in range(6):
                v = "session/s-bbbbbbbbbbbb" if i % 2 == 0 else "session/s-aaaaaaaaaaaa"
                assert _rs("session-id", "--dir", str(tmp_path), "--session", v).returncode == 0
        finally:
            stop.set()
            t.join()
        assert seen <= values, f"reader saw a partial/missing value: {seen - values}"
        assert _file(tmp_path).read_text() == "session/s-aaaaaaaaaaaa\n"
        assert _leftovers(tmp_path) == []


class TestNmRunStateExit3:
    """Exit 3: no write, no file created (the launcher must not launch)."""

    def _assert_none(self, r, d):
        assert r.returncode == 3, (r.returncode, r.stderr)
        assert "session-id not written" in r.stderr
        assert not _file(d).exists()
        assert not (Path(d) / STATE).exists()

    def test_missing_entry(self, tmp_path):
        ws = _ws(tmp_path, [{"label": "Other", "session_id": "session/s-0123456789ab"}])
        self._assert_none(_rs("session-id", "--dir", str(tmp_path), "--label", "L1",
                              "--workspace", str(ws)), tmp_path)

    @pytest.mark.parametrize("entry", [{"label": "L1"}, {"label": "L1", "session_id": ""},
                                       {"label": "L1", "session_id": None}])
    def test_entry_without_session_id(self, tmp_path, entry):
        ws = _ws(tmp_path, [entry])
        r = _rs("session-id", "--dir", str(tmp_path), "--label", "L1", "--workspace", str(ws))
        self._assert_none(r, tmp_path)
        assert "run bin/setup" in r.stderr

    @pytest.mark.parametrize("bad", ["session/s-xyz", "session/s-0123", "s-0123456789abc",
                                     "session/s-../x", "other/s-01234567", "s-ABCDEF01",
                                     "session/s-0123456789ab\n", "x"])
    def test_malformed_id_session(self, tmp_path, bad):
        self._assert_none(_rs("session-id", "--dir", str(tmp_path), "--session", bad), tmp_path)

    @pytest.mark.parametrize("bad", ["session/s-xyz", 12345, ["session/s-0123456789ab"]])
    def test_malformed_id_entry(self, tmp_path, bad):
        ws = _ws(tmp_path, [{"label": "L1", "session_id": bad}])
        self._assert_none(_rs("session-id", "--dir", str(tmp_path), "--label", "L1",
                              "--workspace", str(ws)), tmp_path)

    def test_malformed_existing_file_untouched(self, tmp_path):
        """A rejected id leaves an existing file as it was."""
        assert _rs("session-id", "--dir", str(tmp_path), "--session",
                   "session/s-0123456789ab").returncode == 0
        r = _rs("session-id", "--dir", str(tmp_path), "--session", "bogus")
        assert r.returncode == 3
        assert _file(tmp_path).read_text() == "session/s-0123456789ab\n"

    @pytest.mark.parametrize("content", [None, "{not json", '{"windows": "nope"}', "[]"])
    def test_unreadable_workspace(self, tmp_path, content):
        ws = tmp_path / "workspace.json"
        if content is not None:
            ws.write_text(content)
        self._assert_none(_rs("session-id", "--dir", str(tmp_path), "--label", "L1",
                              "--workspace", str(ws)), tmp_path)

    def test_unreadable_workspace_permissions(self, tmp_path):
        """Runs everywhere: as a normal user directly; as root (Fargate) the
        writer runs as nobody, since root reads mode-000 files."""
        if os.getuid() != 0:
            ws = _ws(tmp_path, [{"label": "L1", "session_id": "session/s-0123456789ab"}])
            ws.chmod(0)
            try:
                self._assert_none(_rs("session-id", "--dir", str(tmp_path), "--label", "L1",
                                      "--workspace", str(ws)), tmp_path)
            finally:
                ws.chmod(0o600)
            return
        import tempfile
        nobody = 65534
        base = Path(tempfile.mkdtemp(prefix="nm-rs-nonroot-"))
        try:
            os.chmod(base, 0o755)
            run = base / "run"
            run.mkdir()
            os.chown(run, nobody, nobody)
            ws = _ws(base, [{"label": "L1", "session_id": "session/s-0123456789ab"}])
            os.chown(ws, nobody, nobody)
            ws.chmod(0)   # owned by nobody, readable by no one but root
            r = subprocess.run(
                [sys.executable, str(NM_RUN_STATE), "session-id", "--dir", str(run),
                 "--label", "L1", "--workspace", str(ws)],
                capture_output=True, text=True, timeout=30, user=nobody, group=nobody,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(base)})
            self._assert_none(r, run)
        finally:
            shutil.rmtree(base, ignore_errors=True)


class TestNmRunStateExit1:
    """Exit 1: unsafe path or I/O error; nothing followed, nothing written."""

    def test_symlinked_state_dir(self, tmp_path):
        target = tmp_path / "elsewhere"
        target.mkdir()
        run = tmp_path / "run"
        run.mkdir()
        (run / STATE).symlink_to(target)
        r = _rs("session-id", "--dir", str(run), "--session", "session/s-0123456789ab")
        assert r.returncode == 1, r.stderr
        assert list(target.iterdir()) == []

    def test_symlinked_session_file_target_unchanged(self, tmp_path):
        """By design (nm-run-state: "neither is followed if a symlink"): the
        symlink itself is replaced by rename, never followed; exit 0 and the
        target's content is unchanged."""
        target = tmp_path / "victim"
        target.write_text("precious\n")
        sd = tmp_path / STATE
        sd.mkdir(mode=0o700)
        (sd / "session-id").symlink_to(target)
        r = _rs("session-id", "--dir", str(tmp_path), "--session", "session/s-0123456789ab")
        assert target.read_text() == "precious\n"
        assert r.returncode == 0, r.stderr
        assert not (sd / "session-id").is_symlink()
        assert (sd / "session-id").read_text() == "session/s-0123456789ab\n"
        assert _leftovers(tmp_path) == []

    def test_state_dir_is_a_file(self, tmp_path):
        (tmp_path / STATE).write_text("not a dir")
        r = _rs("session-id", "--dir", str(tmp_path), "--session", "session/s-0123456789ab")
        assert r.returncode == 1, r.stderr
        assert (tmp_path / STATE).read_text() == "not a dir"

    @pytest.mark.skipif(os.getuid() != 0, reason="needs root to chown the state dir")
    def test_state_dir_not_owned(self, tmp_path):
        sd = tmp_path / STATE
        sd.mkdir(mode=0o700)
        os.chown(sd, 65534, 65534)
        r = _rs("session-id", "--dir", str(tmp_path), "--session", "session/s-0123456789ab")
        assert r.returncode == 1, r.stderr
        assert "not owned" in r.stderr
        assert not (sd / "session-id").exists()


class TestNmRunStateExit2:
    """Exit 2: usage error (argparse); nothing written."""

    @pytest.mark.parametrize("args", [
        [],
        ["session-id"],
        ["session-id", "--dir", "{d}"],                                  # neither source
        ["session-id", "--label", "L1", "--session", "s-01234567"],      # no --dir
        ["session-id", "--dir", "{d}", "--label", "L1", "--session", "s-01234567"],  # both
        ["no-such-subcommand", "--dir", "{d}"],
    ])
    def test_usage(self, tmp_path, args):
        r = _rs(*[a.replace("{d}", str(tmp_path)) for a in args])
        assert r.returncode == 2, (r.returncode, r.stderr)
        assert not (tmp_path / STATE).exists()


class TestWriteSessionFileWrapper:
    """session_identity.write_session_file maps nm-run-state's exits."""

    def test_writes_through_nm_run_state(self, tmp_path):
        sys.path.insert(0, str(REPO))
        from neptune_memory import session_identity as si
        p = si.write_session_file(tmp_path, "session/s-0123456789ab")
        assert p == _file(tmp_path) and p.read_text() == "session/s-0123456789ab\n"

    def test_malformed_raises_value_error(self, tmp_path):
        from neptune_memory import session_identity as si
        with pytest.raises(ValueError):
            si.write_session_file(tmp_path, "session/s-xyz")
        assert not (tmp_path / STATE).exists()

    def test_unsafe_raises_os_error(self, tmp_path):
        from neptune_memory import session_identity as si
        (tmp_path / "t").mkdir()
        (tmp_path / STATE).symlink_to(tmp_path / "t")
        with pytest.raises(OSError):
            si.write_session_file(tmp_path, "session/s-0123456789ab")
        assert list((tmp_path / "t").iterdir()) == []


from neptune_memory import session_identity as si  # noqa: E402


class TestReaderRefusesUnsafeFile:
    """the reader never blocks on a
    FIFO and never trusts a non-regular or group/world-writable file."""

    def _state(self, tmp_path):
        d = tmp_path / "neptune-memory-state"
        d.mkdir(mode=0o700)
        return d

    def test_fifo_is_ignored_without_blocking(self, tmp_path):
        import threading
        os.mkfifo(self._state(tmp_path) / "session-id")
        out = {}
        t = threading.Thread(target=lambda: out.setdefault("v", si.read_session_id(tmp_path)),
                             daemon=True)
        t.start(); t.join(5)
        assert not t.is_alive(), "read_session_id blocked on a FIFO"
        assert out["v"] is None

    def test_group_writable_file_is_ignored(self, tmp_path):
        f = self._state(tmp_path) / "session-id"
        f.write_text("session/s-0123456789ab\n")
        os.chmod(f, 0o620)
        assert si.read_session_id(tmp_path) is None

    def test_regular_0600_file_is_read(self, tmp_path):
        f = self._state(tmp_path) / "session-id"
        f.write_text("session/s-0123456789ab\n")
        os.chmod(f, 0o600)
        assert si.read_session_id(tmp_path) == "s-0123456789ab"
