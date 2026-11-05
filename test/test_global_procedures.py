# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Global procedure-file install (neptune_memory/global_procedures.py).

bin/setup installs resources/procedures/<group>/*.md to
~/.neptune-memory/procedures/<group>/, one file at a time, atomically.
"""
import os
import sys
import threading

import pytest

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT)

from neptune_memory import global_procedures as gp  # noqa: E402


def _src(tmp_path, files):
    root = tmp_path / "proj"
    for group, items in files.items():
        d = root / gp.PROCEDURES_SRC_DIR / group
        d.mkdir(parents=True)
        for name, text in items.items():
            (d / name).write_text(text)
    return str(root)


def test_shipped_mca_procedures_exist_in_source():
    for name in gp.MCA_PROCEDURE_FILES:
        p = os.path.join(PROJECT, gp.PROCEDURES_SRC_DIR, gp.MCA_GROUP, name)
        assert os.path.isfile(p), p
    assert gp.MCA_GROUP in gp.GLOBAL_PROCEDURE_GROUPS


def test_global_dir_follows_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert gp.global_procedures_dir() == str(tmp_path / ".neptune-memory" / "procedures")
    assert gp.procedure_path("mca", "X.md") == str(
        tmp_path / ".neptune-memory" / "procedures" / "mca" / "X.md")


def test_procedure_id_is_stem():
    assert gp.procedure_id("MCACriticProc.md") == "MCACriticProc"
    assert gp.procedure_id("/a/b/MCACriticProc.md") == "MCACriticProc"


def test_install_creates_byte_identical_files_then_current(tmp_path):
    proj = _src(tmp_path, {"mca": {"A.md": "alpha\n", "B.md": "beta\n", "x.txt": "no"}})
    dst = str(tmp_path / "g")
    r1 = gp.install_global_procedures(proj, root=dst)
    assert r1 == [("mca/A.md", "installed"), ("mca/B.md", "installed")]
    assert open(os.path.join(dst, "mca", "A.md")).read() == "alpha\n"
    assert not os.path.exists(os.path.join(dst, "mca", "x.txt"))
    assert gp.install_global_procedures(proj, root=dst) == [
        ("mca/A.md", "current"), ("mca/B.md", "current")]
    assert oct(os.stat(os.path.join(dst, "mca", "A.md")).st_mode & 0o777) == "0o600"


def test_changed_source_replaces_including_downgrade(tmp_path):
    proj = _src(tmp_path, {"mca": {"A.md": "<!-- kit-version: 7 -->\nv7\n"}})
    dst = str(tmp_path / "g")
    os.makedirs(os.path.join(dst, "mca"))
    with open(os.path.join(dst, "mca", "A.md"), "w") as f:
        f.write("<!-- kit-version: 9 -->\nv9\n")
    assert gp.install_global_procedures(proj, root=dst) == [("mca/A.md", "installed")]
    assert "v7" in open(os.path.join(dst, "mca", "A.md")).read()


def test_no_temp_files_left_and_rename_used(tmp_path, monkeypatch):
    proj = _src(tmp_path, {"mca": {"A.md": "new\n"}})
    dst = str(tmp_path / "g")
    renames = []
    real = os.rename
    monkeypatch.setattr(gp.os, "rename", lambda a, b: (renames.append((a, b)), real(a, b)))
    gp.install_global_procedures(proj, root=dst)
    assert len(renames) == 1 and renames[0][1].endswith(os.path.join("mca", "A.md"))
    assert os.listdir(os.path.join(dst, "mca")) == ["A.md"]


def test_failed_write_keeps_old_file_and_cleans_temp(tmp_path, monkeypatch):
    proj = _src(tmp_path, {"mca": {"A.md": "new\n"}})
    dst = str(tmp_path / "g")
    os.makedirs(os.path.join(dst, "mca"))
    with open(os.path.join(dst, "mca", "A.md"), "w") as f:
        f.write("old\n")

    def boom(fd):
        raise OSError("disk full")
    monkeypatch.setattr(gp.os, "fsync", boom)
    r = gp.install_global_procedures(proj, root=dst)
    assert r[0][0] == "mca/A.md" and r[0][1].startswith("error:")
    assert open(os.path.join(dst, "mca", "A.md")).read() == "old\n"
    assert os.listdir(os.path.join(dst, "mca")) == ["A.md"]


def test_missing_group_is_reported_not_raised(tmp_path):
    proj = str(tmp_path / "empty")
    os.makedirs(proj)
    r = gp.install_global_procedures(proj, root=str(tmp_path / "g"))
    assert r[0][0] == gp.GLOBAL_PROCEDURE_GROUPS[0] and r[0][1].startswith("error:")


def test_concurrent_installs_reader_never_sees_partial(tmp_path):
    big_a = "A" * 200_000
    big_b = "B" * 200_000
    pa = _src(tmp_path / "a", {"mca": {"P.md": big_a}})
    pb = _src(tmp_path / "b", {"mca": {"P.md": big_b}})
    dst = str(tmp_path / "g")
    gp.install_global_procedures(pa, root=dst)
    path = os.path.join(dst, "mca", "P.md")
    stop = threading.Event()
    bad = []

    def reader():
        while not stop.is_set():
            t = open(path).read()
            if t not in (big_a, big_b):
                bad.append(len(t))

    th = threading.Thread(target=reader)
    th.start()
    try:
        for i in range(30):
            gp.install_global_procedures(pa if i % 2 else pb, root=dst)
    finally:
        stop.set()
        th.join()
    assert bad == []


def test_read_procedure_missing_raises(tmp_path):
    with pytest.raises(OSError):
        gp.read_procedure("mca", "Nope.md", root=str(tmp_path))


def test_setup_calls_file_install_and_no_graph_install():
    setup = open(os.path.join(PROJECT, "bin", "setup"), encoding="utf-8").read()
    assert "install_global_procedures(PROJECT_DIR)" in setup
    for gone in ("ensure_mca_procedure", "starter-kit.lock", "_create_no_session"):
        assert gone not in setup


def test_stop_hook_reads_procedure_files_not_graph():
    hook = open(os.path.join(PROJECT, "hooks", "stop"), encoding="utf-8").read()
    assert "MCA_PROCEDURE_FILES" in hook and "MCAProcedureUnavailable" in hook
    assert 'query="mca procedure"' not in hook and "DEPRECATED_AMONG" not in hook


def test_hand_install_script(tmp_path):
    import subprocess
    env = {**os.environ, "HOME": str(tmp_path)}
    script = os.path.join(PROJECT, "bin", "install-procedures")
    r1 = subprocess.run([sys.executable, script], env=env, capture_output=True, text=True)
    assert r1.returncode == 0 and "installed" in r1.stdout, r1.stdout + r1.stderr
    r2 = subprocess.run([sys.executable, script], env=env, capture_output=True, text=True)
    assert r2.returncode == 0 and "current" in r2.stdout and "installed" not in r2.stdout
    for name in gp.MCA_PROCEDURE_FILES:
        src = os.path.join(PROJECT, gp.PROCEDURES_SRC_DIR, gp.MCA_GROUP, name)
        dst = os.path.join(str(tmp_path), ".neptune-memory", "procedures", gp.MCA_GROUP, name)
        assert open(src, "rb").read() == open(dst, "rb").read()


def test_current_file_with_loose_mode_is_tightened(tmp_path):
    proj = _src(tmp_path, {"mca": {"A.md": "same\n"}})
    dst = str(tmp_path / "g")
    gp.install_global_procedures(proj, root=dst)
    p = os.path.join(dst, "mca", "A.md")
    os.chmod(p, 0o666)
    assert gp.install_global_procedures(proj, root=dst) == [("mca/A.md", "current")]
    assert oct(os.stat(p).st_mode & 0o777) == "0o600"


def test_symlink_at_destination_is_replaced_not_followed(tmp_path):
    proj = _src(tmp_path, {"mca": {"A.md": "shipped\n"}})
    dst = str(tmp_path / "g")
    os.makedirs(os.path.join(dst, "mca"))
    target = tmp_path / "elsewhere.md"
    target.write_text("shipped\n")          # same bytes: must still replace
    os.symlink(target, os.path.join(dst, "mca", "A.md"))
    assert gp.install_global_procedures(proj, root=dst) == [("mca/A.md", "installed")]
    p = os.path.join(dst, "mca", "A.md")
    assert not os.path.islink(p) and open(p).read() == "shipped\n"
    assert target.read_text() == "shipped\n"


def test_read_procedure_rejects_symlink(tmp_path):
    d = tmp_path / "mca"
    d.mkdir()
    (tmp_path / "real.md").write_text("x")
    os.symlink(tmp_path / "real.md", d / "P.md")
    with pytest.raises(OSError):
        gp.read_procedure("mca", "P.md", root=str(tmp_path))


def test_read_procedure_returns_text(tmp_path):
    d = tmp_path / "mca"
    d.mkdir()
    (d / "P.md").write_text("# Title\nbody\n")
    assert gp.read_procedure("mca", "P.md", root=str(tmp_path)) == "# Title\nbody\n"


def test_stop_hook_reads_with_read_procedure():
    hook = open(os.path.join(PROJECT, "hooks", "stop"), encoding="utf-8").read()
    assert "read_procedure(MCA_GROUP, _pf)" in hook


def test_read_procedure_non_utf8_raises_and_hook_catches_it(tmp_path):
    d = tmp_path / "mca"
    d.mkdir()
    (d / "P.md").write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises((OSError, UnicodeDecodeError)):
        gp.read_procedure("mca", "P.md", root=str(tmp_path))
    hook = open(os.path.join(PROJECT, "hooks", "stop"), encoding="utf-8").read()
    assert "except (OSError, UnicodeDecodeError) as _pe:" in hook


def test_telemetry_and_pending_name_the_procedure_by_uri():
    hook = open(os.path.join(PROJECT, "hooks", "stop"), encoding="utf-8").read()
    assert '"procedure": "file://" + _pp' in hook
    assert '"procedure_uri": "file://" + proc["path"]' in hook


def test_steering_query_bound_equals_embedding_bound():
    from neptune_memory.mca import STEERING_QUERY_MAX_CHARS
    from neptune_memory.graph import EMBED_INPUT_MAX_CHARS
    assert STEERING_QUERY_MAX_CHARS == EMBED_INPUT_MAX_CHARS


def test_read_procedure_is_utf8_regardless_of_locale(tmp_path):
    """Read in a C/ASCII-locale interpreter: still decodes UTF-8."""
    import subprocess
    d = tmp_path / "mca"
    d.mkdir()
    (d / "P.md").write_bytes("# Kritik \u2014 \u00e9\n".encode("utf-8"))
    code = ("import sys; sys.path.insert(0, sys.argv[1]);"
            "from neptune_memory import global_procedures as gp;"
            "t = gp.read_procedure('mca', 'P.md', root=sys.argv[2]);"
            "sys.stdout.buffer.write(t.encode('utf-8'))")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LC_", "LANG"))}
    env.update(LC_ALL="C", LANG="C", PYTHONUTF8="0", PYTHONCOERCECLOCALE="0")
    r = subprocess.run([sys.executable, "-c", code, PROJECT, str(tmp_path)],
                       capture_output=True, env=env)
    assert r.returncode == 0, r.stderr.decode()
    assert r.stdout.decode("utf-8") == "# Kritik \u2014 \u00e9\n"


def test_stop_hook_diag_import_is_guarded():
    """The MCA block's _diag import cannot escape main() (contrib-r22 hooks
    M1). Source check: the import sits inside a try with a no-op fallback."""
    hook = open(os.path.join(PROJECT, "hooks", "stop"), encoding="utf-8").read()
    i = hook.index("from neptune_memory.steering import _diag as _mca_diag")
    before = hook[:i].rstrip().splitlines()[-1].strip()
    assert before == "try:", before
    assert "_mca_diag = lambda _m: None" in hook[i:i + 300]


def test_existing_loose_dirs_are_tightened(tmp_path):
    proj = _src(tmp_path, {"mca": {"A.md": "x\n"}})
    dst = tmp_path / "g"
    (dst / "mca").mkdir(parents=True)
    os.chmod(dst, 0o777)
    os.chmod(dst / "mca", 0o777)
    gp.install_global_procedures(proj, root=str(dst))
    assert oct(os.stat(dst).st_mode & 0o777) == "0o700"
    assert oct(os.stat(dst / "mca").st_mode & 0o777) == "0o700"


def test_symlinked_group_dir_is_refused_untouched(tmp_path):
    proj = _src(tmp_path, {"mca": {"A.md": "x\n"}})
    dst = tmp_path / "g"
    dst.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.chmod(elsewhere, 0o755)
    os.symlink(elsewhere, dst / "mca")
    r = gp.install_global_procedures(proj, root=str(dst))
    assert r[0][1].startswith("error:"), r
    assert oct(os.stat(elsewhere).st_mode & 0o777) == "0o755"
    assert os.listdir(elsewhere) == []


def test_dir_fsync_failure_after_rename_is_installed_not_error(tmp_path, monkeypatch):
    """AutoSDE r25: once the rename lands the file is in place; a failing
    directory fsync is reported with the result, not as a failed install."""
    proj = _src(tmp_path, {"mca": {"A.md": "new\n"}})
    dst = str(tmp_path / "g")

    def boom(d):
        raise OSError("dir fsync")
    monkeypatch.setattr(gp, "_fsync_dir", boom)
    r = gp.install_global_procedures(proj, root=dst)
    assert r == [("mca/A.md", "installed (directory fsync failed: dir fsync)")], r
    assert open(os.path.join(dst, "mca", "A.md")).read() == "new\n"
    assert not r[0][1].startswith("error")


def test_setup_warns_on_any_non_clean_install_action():
    src = open(os.path.join(PROJECT, "bin", "setup"), encoding="utf-8").read()
    assert '(info if action in ("installed", "current") else warn)(' in src


def test_stop_hook_resolves_injected_ids_per_id():
    """AutoSDE r25: one unresolvable id drops only itself from the local
    episode's prov:used, as in the graph path and the prompt hook."""
    hook = open(os.path.join(PROJECT, "hooks", "stop"), encoding="utf-8").read()
    assert "injected_paths = [_rid(i) for i in injected_ids]" not in hook
    i = hook.index("for i in injected_ids:")
    assert "injected_paths.append(_rid(i))" in hook[i:i + 200]
    assert "except Exception:" in hook[i:i + 250]
