# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Procedure files shipped with the deploy (neptune_memory/global_procedures.py).

Each agent reads the procedure in its own deploy, <dir>/neptune-memory/
resources/procedures; the stop hook pins a copy per task in the
agent's state folder. Nothing writes ~/.neptune-memory/procedures.
"""
import os
import sys

import pytest

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT)

from neptune_memory import global_procedures as gp  # noqa: E402


def test_shipped_mca_procedures_exist_in_source():
    for name in gp.MCA_PROCEDURE_FILES:
        p = os.path.join(PROJECT, gp.PROCEDURES_SRC_DIR, gp.MCA_GROUP, name)
        assert os.path.isfile(p), p


def test_procedure_path_is_inside_this_deploy(monkeypatch, tmp_path):
    """The default root is the package's own resources/procedures, never
    $HOME: a different HOME does not move it."""
    monkeypatch.setenv("HOME", str(tmp_path))
    want = os.path.join(PROJECT, gp.PROCEDURES_SRC_DIR, "mca", "X.md")
    assert gp.procedure_path("mca", "X.md") == want
    assert ".neptune-memory" not in gp.procedure_path("mca", "X.md")
    for name in gp.MCA_PROCEDURE_FILES:
        assert gp.read_procedure(gp.MCA_GROUP, name) == open(
            os.path.join(PROJECT, gp.PROCEDURES_SRC_DIR, gp.MCA_GROUP, name),
            encoding="utf-8").read()


def test_pin_writes_owner_only_copy_named_by_sha(tmp_path):
    import hashlib
    text = "# P\nbody \u2014 v1\n"
    path, sha = gp.pin_procedure(str(tmp_path), "MCACriticProc.md", text)
    assert sha == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert path == os.path.join(str(tmp_path), gp.PINNED_DIR_NAME,
                                f"MCACriticProc.{sha[:12]}.md")
    assert open(path, encoding="utf-8").read() == text
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    # Same text again: same file, still one copy.
    assert gp.pin_procedure(str(tmp_path), "MCACriticProc.md", text) == (path, sha)
    assert os.listdir(os.path.dirname(path)) == [os.path.basename(path)]


def test_pin_survives_a_redeploy_of_the_source(tmp_path):
    """ the deploy is replaced on relaunch. The pinned copy is in
    the state folder, so removing or changing the deploy's file leaves it."""
    deploy = tmp_path / "deploy" / "mca"
    deploy.mkdir(parents=True)
    (deploy / "P.md").write_text("v1\n")
    text = gp.read_procedure("mca", "P.md", root=str(tmp_path / "deploy"))
    path, _ = gp.pin_procedure(str(tmp_path / "state"), "P.md", text)
    (deploy / "P.md").write_text("v2\n")
    os.unlink(deploy / "P.md")
    assert open(path).read() == "v1\n"


def test_pin_keeps_previous_version_prunes_older_only_this_procedure(tmp_path):
    """A worker of the previous version may still read its pin (a failed
    TaskCancel, a blocked task re-dispatched): keep PIN_KEEP_PREVIOUS (1)."""
    p1, _ = gp.pin_procedure(str(tmp_path), "P.md", "v1\n")
    os.utime(p1, (1_000, 1_000))   # explicit order, not mtime granularity
    other, _ = gp.pin_procedure(str(tmp_path), "Q.md", "q\n")
    look_alike = os.path.join(os.path.dirname(p1), "P.x.0123456789ab.md")
    open(look_alike, "w").write("other procedure 'P.x'\n")
    p2, _ = gp.pin_procedure(str(tmp_path), "P.md", "v2\n")
    assert os.path.exists(p1) and os.path.exists(p2)      # previous kept
    os.utime(p2, (2_000, 2_000))
    p3, _ = gp.pin_procedure(str(tmp_path), "P.md", "v3\n")
    assert not os.path.exists(p1)                         # older removed
    assert os.path.exists(p2) and os.path.exists(p3)
    assert os.path.exists(other) and os.path.exists(look_alike)


def test_pin_removes_its_leftover_temp_files(tmp_path):
    path, _ = gp.pin_procedure(str(tmp_path), "P.md", "v1\n")
    stale = path + ".4242.tmp"
    open(stale, "w").write("partial")
    gp.pin_procedure(str(tmp_path), "P.md", "v1\n")
    assert not os.path.exists(stale) and os.path.exists(path)


def test_pin_replaces_a_planted_symlink_without_following(tmp_path):
    text = "real\n"
    sha = gp.procedure_sha256(text)
    d = tmp_path / gp.PINNED_DIR_NAME
    d.mkdir()
    target = tmp_path / "elsewhere.md"
    target.write_text("attacker\n")
    os.symlink(target, d / f"P.{sha[:12]}.md")
    path, _ = gp.pin_procedure(str(tmp_path), "P.md", text)
    assert not os.path.islink(path) and open(path).read() == text
    assert target.read_text() == "attacker\n"


def test_setup_never_writes_host_procedures():
    """ no host-global install left in setup, no hand-install
    script."""
    setup = open(os.path.join(PROJECT, "bin", "setup"), encoding="utf-8").read()
    for gone in ("install_global_procedures", "_install_global_procedures",
                 "global_procedures_dir", "ensure_mca_procedure",
                 "starter-kit.lock", "_create_no_session"):
        assert gone not in setup, gone
    assert not os.path.exists(os.path.join(PROJECT, "bin", "install-procedures"))


def test_stop_hook_pins_after_claim_and_names_the_copy():
    hook = open(os.path.join(PROJECT, "hooks", "stop"), encoding="utf-8").read()
    i = hook.index("if not _claim(short_id):")
    j = hook.index("pin_procedure(", i)
    k = hook.index("TaskCreate(", j)
    assert i < j < k
    assert "Run the MCA procedure in file {_pin_path} " in hook
    assert "(sha256 {_pin_sha};" in hook
    assert "Run the MCA procedure in file {proc['path']}" not in hook


def test_procedure_id_is_stem():
    assert gp.procedure_id("MCACriticProc.md") == "MCACriticProc"
    assert gp.procedure_id("/a/b/MCACriticProc.md") == "MCACriticProc"


def test_read_procedure_missing_raises(tmp_path):
    with pytest.raises(OSError):
        gp.read_procedure("mca", "Nope.md", root=str(tmp_path))


def test_stop_hook_reads_procedure_files_not_graph():
    hook = open(os.path.join(PROJECT, "hooks", "stop"), encoding="utf-8").read()
    assert "MCA_PROCEDURE_FILES" in hook and "MCAProcedureUnavailable" in hook
    assert 'query="mca procedure"' not in hook and "DEPRECATED_AMONG" not in hook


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
    assert '"procedure_pin": _pin_path' in hook
    assert '"procedure_sha256": _pin_sha' in hook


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


def test_stop_hook_resolves_injected_ids_per_id():
    """One unresolvable id drops only itself from the local
    episode's prov:used, as in the graph path and the prompt hook."""
    hook = open(os.path.join(PROJECT, "hooks", "stop"), encoding="utf-8").read()
    assert "injected_paths = [_rid(i) for i in injected_ids]" not in hook
    i = hook.index("for i in injected_ids:")
    assert "injected_paths.append(_rid(i))" in hook[i:i + 200]
    assert "except Exception:" in hook[i:i + 250]
