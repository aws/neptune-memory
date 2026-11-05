# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Workspace trust: unit tests (features/v3-workspace-trust-tests.md TR-U01..U20).

Design: features/v3-workspace-trust.md. The writer under test is
bin/tmux/nm-run-state (subcommand workspace-trust). Behaviour tests run it as
a real subprocess with a temp $HOME (never the user's real ~/.kiro); the path
functions are imported from the script via importlib, as
neptune_memory/session_identity.py loads it. Also: live_dispatch maps the
dispatch script's exit 7 to `failed` (TR-S05 outcome), using the same
patch.object(TaskUpdate) pattern as test/test_live_dispatch.py.
"""
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
RS = REPO / "bin" / "tmux" / "nm-run-state"
VECTORS = json.loads((REPO / "test" / "fixtures" / "kiro_trust_vectors.json").read_text())
TRUST_BODY = b"rules: []\nworkspaceTrusted: true\n"


def _load_rs():
    loader = importlib.machinery.SourceFileLoader("_nm_run_state_t", str(RS))
    spec = importlib.util.spec_from_loader("_nm_run_state_t", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


rs = _load_rs()


def h16(root):
    return hashlib.sha256(root.encode("utf-8")).hexdigest()[:16]


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir(mode=0o700)
    return h


def env_for(home, **extra):
    e = {k: v for k, v in os.environ.items() if k != "KIRO_HOME"}
    e["HOME"] = str(home)
    e.update(extra)
    return e


def trust(home, d, *args, py=sys.executable, pyflags=(), **extra):
    return subprocess.run([py, *pyflags, str(RS), "workspace-trust", "--dir", str(d), *args],
                          env=env_for(home, **extra), capture_output=True, text=True,
                          timeout=60)


def rec_dir(home, root, kiro=None):
    return Path(kiro or (Path(home) / ".kiro")) / "workspace-roots" / h16(root)


def tree(p):
    """Snapshot of every path under p: (type, mode, size, mtime_ns, bytes-hash)."""
    out = {}
    p = Path(p)
    if not p.exists():
        return out
    for dp, dns, fns in os.walk(p):
        for n in dns + fns:
            q = Path(dp) / n
            st = q.lstat()
            data = q.read_bytes() if stat.S_ISREG(st.st_mode) else b""
            out[str(q)] = (stat.S_IFMT(st.st_mode), st.st_mode & 0o7777, st.st_size,
                           st.st_mtime_ns, hashlib.sha256(data).hexdigest())
    return out


def rundir(home, name="run"):
    d = Path(home) / name
    d.mkdir(parents=True, exist_ok=True)
    return d


# --- TR-U01 / TR-U02: hash goldens ------------------------------------------

@pytest.mark.parametrize("v", VECTORS["vectors"], ids=lambda v: v["root"])
def test_u01_record_path_matches_kiro_golden(v, tmp_path):
    """TR-U01: the record path for a root equals the kiro-produced golden
    (fixture test/fixtures/kiro_trust_vectors.json; more vectors from TR-O01)."""
    d = rs.trust_record_dir(v["root"], {"HOME": str(tmp_path)})
    assert os.path.basename(d) == v["hash"]
    assert d == os.path.join(str(tmp_path), ".kiro", "workspace-roots", v["hash"])


@pytest.mark.parametrize("suffix", ["", "/", "//"])
def test_u01_trailing_slash_stripped(home, suffix):
    """TR-U01: a trailing '/' on --dir hashes the same root as without it."""
    d = rundir(home)
    root = os.path.realpath(d)
    r = trust(home, str(d) + suffix)
    assert r.returncode == 0, r.stderr
    assert (rec_dir(home, root) / "permissions.yaml").read_bytes() == TRUST_BODY
    assert len(list((home / ".kiro" / "workspace-roots").iterdir())) == 1


@pytest.mark.parametrize("name", ["with space", "n\u00e4me-\u65e5\u672c"])
def test_u01_spaces_and_non_ascii(home, name):
    """TR-U01: spaces and non-ASCII roots hash their UTF-8 bytes (16 lowercase
    hex). No kiro golden yet for these: TR-O01 adds them to the fixture."""
    d = rundir(home, name)
    r = trust(home, d)
    assert r.returncode == 0, r.stderr
    hashes = [p.name for p in (home / ".kiro" / "workspace-roots").iterdir()]
    assert hashes == [h16(os.path.realpath(d))]
    assert all(c in "0123456789abcdef" for c in hashes[0]) and len(hashes[0]) == 16


def test_u02_symlinked_dir_hashes_realpath(home):
    """TR-U02: a symlinked launch dir gets the record of its realpath."""
    real = rundir(home, "real")
    link = home / "link"
    link.symlink_to(real)
    r = trust(home, link)
    assert r.returncode == 0, r.stderr
    assert (rec_dir(home, os.path.realpath(real)) / "permissions.yaml").exists()
    assert not rec_dir(home, str(link)).exists()


def test_u02_golden_trailing_slash_normalised(tmp_path):
    """TR-U02 (golden): the root normaliser maps the golden root spelled with a
    trailing '/' to the same record as the golden (no trailing '/' kept)."""
    v = VECTORS["vectors"][0]
    if os.path.realpath(v["root"]) != v["root"]:
        pytest.skip("golden root is a symlink on this host")
    root = rs._realpath_dir(v["root"] + "/")
    assert os.path.basename(rs.trust_record_dir(root, {"HOME": str(tmp_path)})) == v["hash"]


# --- TR-U03 / TR-U04: policy home -------------------------------------------

def test_u03_kiro_home_unset(home):
    """TR-U03: KIRO_HOME unset -> $HOME/.kiro."""
    assert rs.kiro_home_dir({"HOME": str(home)}) == str(home / ".kiro")
    d = rundir(home)
    assert trust(home, d).returncode == 0
    assert (rec_dir(home, os.path.realpath(d)) / "permissions.yaml").exists()


def test_u04_kiro_home_outside_home_used(tmp_path, home):
    """TR-U04: an absolute KIRO_HOME outside $HOME is used; $HOME/.kiro untouched."""
    kh = tmp_path / "other" / "kh"
    (tmp_path / "other").mkdir(mode=0o700)
    d = rundir(home)
    r = trust(home, d, KIRO_HOME=str(kh))
    assert r.returncode == 0, r.stderr
    assert (rec_dir(home, os.path.realpath(d), kiro=kh) / "permissions.yaml").exists()
    assert not (home / ".kiro").exists()


@pytest.mark.parametrize("which", ["home", "ancestor", "relative", "root", "blank"])
def test_u04_kiro_home_fallbacks(tmp_path, home, which):
    """TR-U04: KIRO_HOME equal to $HOME, an ancestor of $HOME, relative, '/'
    or blank -> $HOME/.kiro (and the record is written there, nowhere else)."""
    kh = {"home": str(home), "ancestor": str(tmp_path), "relative": "rel/kiro",
          "root": "/", "blank": "  "}[which]
    assert rs.kiro_home_dir({"HOME": str(home), "KIRO_HOME": kh}) == str(home / ".kiro")
    d = rundir(home)
    r = trust(home, d, KIRO_HOME=kh)
    assert r.returncode == 0, r.stderr
    assert (rec_dir(home, os.path.realpath(d)) / "permissions.yaml").exists()
    assert not (tmp_path / "workspace-roots").exists()
    assert not (home / "workspace-roots").exists()


# --- TR-U05..U13: states ----------------------------------------------------

def test_u05_untrusted_dir_written(home):
    """TR-U05: an untrusted dir gets the trusted record; exit 0."""
    d = rundir(home)
    r = trust(home, d)
    assert r.returncode == 0, r.stderr
    assert (rec_dir(home, os.path.realpath(d)) / "permissions.yaml").read_bytes() == TRUST_BODY


@pytest.mark.parametrize("name,body", [
    ("permissions.yaml", TRUST_BODY),
    ("permissions.json", b'{"rules": [], "workspaceTrusted": true}\n')])
def test_u06_already_trusted_nothing_written(home, name, body):
    """TR-U06: already trusted (yaml or json): exit 0, nothing written."""
    d = rundir(home)
    rd = rec_dir(home, os.path.realpath(d))
    rd.mkdir(parents=True, mode=0o700)
    (rd / name).write_bytes(body)
    before = tree(home / ".kiro")
    r = trust(home, d)
    assert r.returncode == 0, r.stderr
    assert tree(home / ".kiro") == before


def test_u07_nested_dirs_own_records(home):
    """TR-U07: nested run dirs each get their own record; the parent's does not count."""
    parent = rundir(home, "p")
    child = rundir(home, "p/c")
    assert trust(home, parent).returncode == 0
    assert not rec_dir(home, os.path.realpath(child)).exists()
    assert trust(home, child).returncode == 0
    assert (rec_dir(home, os.path.realpath(child)) / "permissions.yaml").read_bytes() == TRUST_BODY


def foreign_dir(tmp_path):
    """A directory owned by another uid: as root (Fargate) a temp dir chowned
    to 65534; otherwise /usr, or None if the test user owns it."""
    if os.getuid() == 0:
        d = tmp_path / "foreign"
        d.mkdir(mode=0o755)
        os.chown(d, 65534, 65534)
        return d
    return Path("/usr") if os.stat("/usr").st_uid != os.getuid() else None


def test_u08_root_refused(home):
    """TR-U08: '/' is refused by path whatever the uid (never skipped)."""
    r = trust(home, "/")
    assert r.returncode == 11, (r.returncode, r.stderr)
    assert not (home / ".kiro").exists()


def test_u08_foreign_refused(home, tmp_path):
    """TR-U08: a dir owned by another uid: exit 11, nothing written."""
    d = foreign_dir(tmp_path)
    if d is None:
        pytest.skip("LOUD SKIP: no foreign-owned dir available (/usr owned by test user)")
    r = trust(home, d)
    assert r.returncode == 11, (r.returncode, r.stderr)
    assert not (home / ".kiro").exists()


def test_u09_home_and_symlink_to_home(home, tmp_path):
    """TR-U09: $HOME and a symlink to $HOME: exit 13, nothing written."""
    link = tmp_path / "homelink"
    link.symlink_to(home)
    for d in (home, link, str(home) + "/"):
        r = trust(home, d)
        assert r.returncode == 13, (d, r.returncode, r.stderr)
    assert not (home / ".kiro").exists()


@pytest.mark.parametrize("name,body", [
    ("permissions.json", b'{"rules": [{"tool": "x", "allow": true}], "workspaceTrusted": false, "mine": 1}\n'),
])
def test_u10_valid_mapping_with_rules_kept(home, name, body):
    """TR-U10: an existing valid mapping with user rules, untrusted: becomes
    trusted, other keys kept (design 6.1 step 5)."""
    d = rundir(home)
    rd = rec_dir(home, os.path.realpath(d))
    rd.mkdir(parents=True, mode=0o700)
    (rd / name).write_bytes(body)
    r = trust(home, d)
    assert r.returncode == 0, (r.returncode, r.stderr)
    new = (rd / name).read_text()
    assert "tool" in new and "x" in new, f"user rules lost: {new!r}"
    if name.endswith(".json"):
        obj = json.loads(new)
        assert obj["workspaceTrusted"] is True and obj.get("mine") == 1


@pytest.mark.parametrize("name,body", [
    ("permissions.yaml", b"{{{ not yaml\n"),
    ("permissions.yaml", b"workspaceTrusted: true\n"),
    ("permissions.json", b"{not json\n"),
    ("permissions.json", b'{"workspaceTrusted": false}\n'),
    ("permissions.json", b"[1, 2]\n"),
    # YAML with user rules: no stdlib YAML writer, so refused, never rewritten
    ("permissions.yaml", b"rules:\n  - tool: x\n    allow: true\nworkspaceTrusted: false\n")])
def test_u11_corrupt_record_untouched(home, name, body):
    """TR-U11: corrupt record / mapping without `rules`: exit 12, bytes and mtime unchanged."""
    d = rundir(home)
    rd = rec_dir(home, os.path.realpath(d))
    rd.mkdir(parents=True, mode=0o700)
    (rd / name).write_bytes(body)
    os.utime(rd / name, ns=(1_000_000_000, 1_000_000_000))
    before = tree(home / ".kiro")
    r = trust(home, d)
    assert r.returncode == 12, (r.returncode, r.stderr)
    assert tree(home / ".kiro") == before


def test_u12_trusted_json_only(home):
    """TR-U12: a trusted permissions.json alone: exit 0, no yaml created."""
    d = rundir(home)
    rd = rec_dir(home, os.path.realpath(d))
    rd.mkdir(parents=True, mode=0o700)
    (rd / "permissions.json").write_text('{"rules": [], "workspaceTrusted": true}')
    assert trust(home, d).returncode == 0
    assert not (rd / "permissions.yaml").exists()


@pytest.mark.parametrize("text", [
    '{"rules": [], "workspaceTrusted": true, "workspaceTrustCase": "x"}',
    '{"rules": [], "workspaceTrusted": "true"}'])
def test_u13_trust_case_and_string_not_trusted(text):
    """TR-U13: `workspaceTrustCase` present, or "true" as a string: not trusted."""
    assert rs._is_trusted_text("permissions.json", text) is not True


def test_u13_yaml_string_true_not_trusted():
    """TR-U13 (yaml): workspaceTrusted: "true" (a string) is not trusted."""
    assert rs._is_trusted_text("permissions.yaml", 'rules: []\nworkspaceTrusted: "true"\n') is not True


# --- TR-U14: symlinks / foreign components ----------------------------------

def test_u14_symlinked_kiro_home_refused(home, tmp_path):
    """TR-U14: $HOME/.kiro a symlink: refused, its target untouched."""
    target = tmp_path / "elsewhere"
    target.mkdir(mode=0o700)
    (home / ".kiro").symlink_to(target)
    d = rundir(home)
    r = trust(home, d)
    assert r.returncode != 0
    assert list(target.iterdir()) == []


def test_u14_symlinked_workspace_roots_refused(home, tmp_path):
    """TR-U14: workspace-roots a symlink: refused, target untouched."""
    target = tmp_path / "elsewhere"
    target.mkdir(mode=0o700)
    (home / ".kiro").mkdir(mode=0o700)
    (home / ".kiro" / "workspace-roots").symlink_to(target)
    r = trust(home, rundir(home))
    assert r.returncode != 0
    assert list(target.iterdir()) == []


def test_u14_symlinked_record_dir_with_trusted_target_refused(home, tmp_path):
    """TR-U14: the hash dir is a symlink to a dir holding a trusted record:
    refused (not read through the link and reported trusted)."""
    target = tmp_path / "elsewhere"
    target.mkdir(mode=0o700)
    (target / "permissions.yaml").write_bytes(TRUST_BODY)
    d = rundir(home)
    rd = rec_dir(home, os.path.realpath(d))
    rd.parent.mkdir(parents=True, mode=0o700)
    rd.symlink_to(target)
    before = tree(target)
    r = trust(home, d)
    assert r.returncode != 0, "followed a symlinked record dir and reported trusted"
    assert tree(target) == before


def test_u14_symlinked_record_file_refused(home, tmp_path):
    """TR-U14: permissions.yaml a symlink: refused, target untouched."""
    target = tmp_path / "victim"
    target.write_bytes(b"rules: []\n")
    d = rundir(home)
    rd = rec_dir(home, os.path.realpath(d))
    rd.mkdir(parents=True, mode=0o700)
    (rd / "permissions.yaml").symlink_to(target)
    r = trust(home, d)
    assert r.returncode != 0
    assert target.read_bytes() == b"rules: []\n"


def test_u14_world_writable_component_refused(home):
    """TR-U14: a component writable by others is refused (no fchmod of it)."""
    (home / ".kiro").mkdir(mode=0o700)
    os.chmod(home / ".kiro", 0o777)
    r = trust(home, rundir(home))
    assert r.returncode != 0
    assert not (home / ".kiro" / "workspace-roots").exists()
    assert stat.S_IMODE((home / ".kiro").stat().st_mode) == 0o777


# --- TR-U15: concurrency ----------------------------------------------------

def test_u15_concurrent_writers(home):
    """TR-U15: 8 concurrent writers x 50 rounds: exactly one exact file, no
    temp or lock left; a record created mid-run (as kiro would) is accepted."""
    py = sys.executable
    for rnd in range(50):
        d = rundir(home, f"r{rnd}")
        root = os.path.realpath(d)
        rd = rec_dir(home, root)
        procs = [subprocess.Popen(["nice", "-n", "10", py, str(RS), "workspace-trust",
                                   "--dir", str(d)], env=env_for(home),
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                 for _ in range(8)]
        if rnd % 2:  # a foreign writer (kiro) creates the record mid-run
            code = ("import os,sys\nd=sys.argv[1]\nos.makedirs(d,0o700,exist_ok=True)\n"
                    "try:\n fd=os.open(os.path.join(d,'permissions.yaml'),"
                    "os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)\n"
                    " os.write(fd,b'rules: []\\nworkspaceTrusted: true\\n');os.close(fd)\n"
                    "except FileExistsError: pass\n")
            procs.append(subprocess.Popen([py, "-c", code, str(rd)],
                                          stdout=subprocess.DEVNULL, stderr=subprocess.PIPE))
        rcs = [(p.wait(timeout=60), p.stderr.read().decode()) for p in procs]
        for p in procs:
            p.stderr.close()
        assert all(rc == 0 for rc, _ in rcs), (rnd, rcs)
        assert sorted(os.listdir(rd)) == ["permissions.yaml"], (rnd, os.listdir(rd))
        assert (rd / "permissions.yaml").read_bytes() == TRUST_BODY


# --- TR-U16..U20 -------------------------------------------------------------

def test_u16_modes_and_bytes_equal_oracle(home):
    """TR-U16: modes and bytes equal the oracle capture (fixture vector)."""
    v = VECTORS["vectors"][0]
    d = rundir(home)
    old_umask = os.umask(0o022)
    try:
        assert trust(home, d).returncode == 0
    finally:
        os.umask(old_umask)
    rd = rec_dir(home, os.path.realpath(d))
    f = rd / v["record"]
    assert f.read_bytes() == v["content"].encode()
    assert stat.S_IMODE(f.stat().st_mode) == int(v["file_mode"], 8)
    for p in (home / ".kiro", home / ".kiro" / "workspace-roots", rd):
        assert stat.S_IMODE(p.stat().st_mode) == int(v["dir_mode"], 8), p


def _states(home, tmp_path):
    """(name, dir, expected exit) for each state the writer distinguishes."""
    out = []
    d = rundir(home, "untrusted")
    out.append(("untrusted", d, 0))
    d = rundir(home, "trusted")
    rd = rec_dir(home, os.path.realpath(d)); rd.mkdir(parents=True, mode=0o700)
    (rd / "permissions.yaml").write_bytes(TRUST_BODY)
    out.append(("trusted", d, 0))
    d = rundir(home, "seed")
    rd = rec_dir(home, os.path.realpath(d)); rd.mkdir(parents=True, mode=0o700)
    (rd / "permissions.yaml").write_bytes(b"rules: []\n")
    out.append(("seed", d, 0))
    d = rundir(home, "corrupt")
    rd = rec_dir(home, os.path.realpath(d)); rd.mkdir(parents=True, mode=0o700)
    (rd / "permissions.yaml").write_bytes(b"{{{\n")
    out.append(("corrupt", d, 12))
    out.append(("home", home, 13))
    out.append(("root", Path("/"), 11))
    f = foreign_dir(tmp_path)
    if f is not None:
        out.append(("foreign", f, 11))
    out.append(("missing", home / "nope", 11))
    return out


def test_u17_check_never_writes(home, tmp_path):
    """TR-U17: --check never writes (whole temp HOME tree snapshot)."""
    states = _states(home, tmp_path)
    before = tree(home)
    for name, d, _ in states:
        trust(home, d, "--check")
    assert tree(home) == before


def test_u18_runs_without_pyyaml(home):
    """TR-U18: runs under a python3 with no site-packages (-S: no PyYAML)."""
    d = rundir(home)
    r = trust(home, d, pyflags=("-S", "-I"))
    assert r.returncode == 0, r.stderr
    assert "import yaml" not in RS.read_text()


def test_u20_check_matches_full_run(home, tmp_path):
    """TR-U20: --check exit code equals the full run's for each state."""
    for name, d, want in _states(home, tmp_path):
        c = trust(home, d, "--check").returncode
        f = trust(home, d).returncode
        assert (c, f) == (want, want), (name, c, f)


# --- c2 review S1..S10, c3 M1/M2: writer hardening -------------------------

def seed(home, d, name="permissions.yaml", body=b"rules: []\n"):
    rd = rec_dir(home, os.path.realpath(d))
    rd.mkdir(parents=True, mode=0o700, exist_ok=True)
    (rd / name).write_bytes(body)
    return rd


def test_s1_symlinked_home(tmp_path):
    """S1: $HOME itself a symlink: followed (base dir), record written."""
    real = tmp_path / "realhome"
    real.mkdir(mode=0o700)
    link = tmp_path / "linkhome"
    link.symlink_to(real)
    d = rundir(real)
    r = trust(link, d)
    assert r.returncode == 0, r.stderr
    assert (rec_dir(real, os.path.realpath(d)) / "permissions.yaml").read_bytes() == TRUST_BODY


def test_s2_unsafe_ancestor_refused(home, tmp_path):
    """S2: an ancestor writable by others without the sticky bit: exit 11."""
    shared = tmp_path / "shared"
    shared.mkdir()
    os.chmod(shared, 0o777)
    try:
        d = shared / "run"
        d.mkdir(mode=0o700)
        r = trust(home, d)
        assert r.returncode == 11, (r.returncode, r.stderr)
        assert "another user could replace it" in r.stderr
        assert not (home / ".kiro").exists()
        assert trust(home, d, "--check").returncode == 11
        os.chmod(shared, 0o1777)  # sticky: safe
        assert trust(home, d).returncode == 0
    finally:
        os.chmod(shared, 0o755)


def test_m1_lock_held_refused_unchanged(home):
    """S3/M1: a fresh foreign kiro lock on a seed: --check 0, write 1, the
    file and the lock dir untouched."""
    d = rundir(home)
    rd = seed(home, d)
    (rd / "permissions.yaml.lock").mkdir(mode=0o700)
    before = (rd / "permissions.yaml").read_bytes()
    assert trust(home, d, "--check").returncode == 0
    r = trust(home, d)
    assert r.returncode == 1, (r.returncode, r.stderr)
    assert "is held" in r.stderr
    assert (rd / "permissions.yaml").read_bytes() == before
    assert (rd / "permissions.yaml.lock").is_dir()


def test_not_a_directory_refused(home, tmp_path):
    """--dir naming a file exits 11, with or without --check."""
    f = tmp_path / "plainfile"
    f.write_text("x")
    assert trust(home, f, "--check").returncode == 11
    assert trust(home, f).returncode == 11


def test_too_large_message_names_real_path(home):
    """the too-large message carries the record path, not
    the exception sentence joined onto the directory."""
    d = rundir(home)
    rd = rec_dir(home, os.path.realpath(d))
    rd.mkdir(parents=True, mode=0o700)
    (rd / "permissions.yaml").write_bytes(b"#" * (rs.TRUST_READ_MAX + 1))
    r = trust(home, d)
    assert r.returncode == 12, r.stderr
    assert f"{rd / 'permissions.yaml'} is larger than" in r.stderr, r.stderr


def test_s3_stale_lock_broken(home):
    """S3: a lock older than 10 s is broken (as kiro does) and trust written."""
    d = rundir(home)
    rd = seed(home, d)
    lk = rd / "permissions.yaml.lock"
    lk.mkdir(mode=0o700)
    os.utime(lk, (1_000_000_000, 1_000_000_000))
    r = trust(home, d)
    assert r.returncode == 0, r.stderr
    assert (rd / "permissions.yaml").read_bytes() == TRUST_BODY
    assert not lk.exists()


def test_s3_symlink_lock_not_a_lock(home, tmp_path):
    """S3: a symlink named *.lock is not a lock: refused, never followed."""
    d = rundir(home)
    rd = seed(home, d)
    tgt = tmp_path / "t"
    tgt.mkdir()
    (rd / "permissions.yaml.lock").symlink_to(tgt)
    r = trust(home, d)
    assert r.returncode == 1 and "not a directory owned" in r.stderr, r.stderr
    assert (rd / "permissions.yaml").read_bytes() == b"rules: []\n"


def test_s4_fifo_record_does_not_hang(home):
    """S4: a FIFO named permissions.yaml: refused promptly (no blocking open)."""
    d = rundir(home)
    rd = rec_dir(home, os.path.realpath(d))
    rd.mkdir(parents=True, mode=0o700)
    os.mkfifo(rd / "permissions.yaml", 0o600)
    r = trust(home, d)  # subprocess timeout=60 would raise on a hang
    assert r.returncode == 12, (r.returncode, r.stderr)


@pytest.mark.parametrize("body", [b"", b"\n  \n"])
def test_s6_blank_record_rewritten(home, body):
    """S6: a blank permissions.yaml (kiro: absent) gets the trusted record."""
    d = rundir(home)
    rd = seed(home, d, body=body)
    r = trust(home, d)
    assert r.returncode == 0, (r.returncode, r.stderr)
    assert (rd / "permissions.yaml").read_bytes() == TRUST_BODY
    assert sorted(os.listdir(rd)) == ["permissions.yaml"]


@pytest.mark.parametrize("body,want", [
    (b'{"rules": [], "workspaceTrusted": true, "x": NaN}', 12),
    (b'{"rules": [], "workspaceTrusted": Infinity}', 12),
    (b'{"workspaceTrusted": true}', 0),  # kiro's trusted state needs no rules
    (b'{"rules": [], "policies": {}, "workspaceTrusted": false}', 12),
    (b'{"rules": [], "policies": [], "workspaceTrusted": false}', 0)])
def test_s7_json_fidelity(home, body, want):
    """S7: JSON read as JS JSON.parse would; trusted before the rules check;
    merge needs rules (and policies, if present) arrays."""
    d = rundir(home)
    rd = seed(home, d, "permissions.json", body)
    r = trust(home, d)
    assert r.returncode == want, (r.returncode, r.stderr)
    if want == 0:
        obj = json.loads((rd / "permissions.json").read_text())
        assert obj["workspaceTrusted"] is True
        assert "NaN" not in (rd / "permissions.json").read_text()


def test_s7_oversized_record_explicit_error(home):
    """S7: a record over 1 MiB: exit 12 with an explicit size error."""
    d = rundir(home)
    seed(home, d, "permissions.json",
         b'{"rules": [], "workspaceTrusted": false, "pad": "' + b"x" * (1 << 20) + b'"}')
    r = trust(home, d)
    assert r.returncode == 12, (r.returncode, r.stderr)
    assert "larger than" in r.stderr


def test_s8_kiro_home_rules(tmp_path):
    """S8: rel.startswith('..') (kiro), and KIRO_TEST_POLICY_HOME+KIRO_TEST_MODE."""
    home = tmp_path / "h"
    (home / "..x").mkdir(parents=True)
    # KIRO_HOME = $HOME/..x: a child of $HOME (rel "..", not "../"): kiro's
    # startsWith("..") says used, not default.
    kh = str(home / "..x")
    assert rs.kiro_home_dir({"HOME": str(home), "KIRO_HOME": kh}) == kh
    env = {"HOME": str(home), "KIRO_TEST_POLICY_HOME": str(tmp_path / "tp")}
    assert rs.kiro_home_dir(env) == str(home / ".kiro")
    env["KIRO_TEST_MODE"] = "1"
    assert rs.kiro_home_dir(env) == str(tmp_path / "tp")


def test_s10_not_a_directory_is_11(home):
    """S10: --dir naming a file: exit 11 (documented)."""
    f = home / "file"
    f.write_text("x")
    assert trust(home, f).returncode == 11
    assert "not a directory" in RS.read_text().split("def ")[0]


def test_s10_unexpected_error_no_traceback(home, monkeypatch, capsys):
    """S10: an unexpected exception: exit 1, one error line, no traceback."""
    d = rundir(home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("KIRO_HOME", raising=False)

    def boom(*a, **k):
        raise RuntimeError("synthetic")
    monkeypatch.setattr(rs, "_select_record", boom)
    assert rs.main(["workspace-trust", "--dir", str(d)]) == 1
    err = capsys.readouterr().err
    assert "Traceback" not in err and "synthetic" in err


def test_m2_verify_failure_fails_closed(home, monkeypatch):
    """M2: if what we write is not readable as trusted, exit 12 (TRUST_BODY patched in-process
    to a body the predicate rejects: our own constant, not a dependency)."""
    d = rundir(home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("KIRO_HOME", raising=False)
    monkeypatch.setattr(rs, "TRUST_BODY", b"workspaceTrusted: true\n")
    assert rs.main(["workspace-trust", "--dir", str(d)]) == 12


def test_m1_json_merge_race_keeps_concurrent_key(home):
    """M1: while the writer merges an untrusted JSON record, kiro (under its
    lock, tmp+rename) writes a trusted record with an extra key: the key
    survives and the record ends trusted, every round."""
    py = sys.executable
    kiro = ("import os,sys,time\nd=sys.argv[1]\nlk=os.path.join(d,'permissions.json.lock')\n"
            "while True:\n"
            "  try: os.mkdir(lk); break\n"
            "  except FileExistsError: time.sleep(0.005)\n"
            "t=os.path.join(d,'permissions.json.k.tmp')\n"
            "open(t,'w').write('{\"rules\": [], \"workspaceTrusted\": true, \"mine\": 2}')\n"
            "os.rename(t,os.path.join(d,'permissions.json'))\nos.rmdir(lk)\n")
    for rnd in range(20):
        d = rundir(home, f"m{rnd}")
        rd = seed(home, d, "permissions.json",
                  b'{"rules": [], "workspaceTrusted": false, "a": 1}')
        w = subprocess.Popen([py, str(RS), "workspace-trust", "--dir", str(d)],
                             env=env_for(home), stdout=subprocess.DEVNULL,
                             stderr=subprocess.PIPE)
        k = subprocess.Popen([py, "-c", kiro, str(rd)])
        assert k.wait(timeout=60) == 0
        rc = w.wait(timeout=60)
        err = w.stderr.read().decode()
        w.stderr.close()
        obj = json.loads((rd / "permissions.json").read_text())
        assert obj.get("mine") == 2, (rnd, obj, err)
        assert obj["workspaceTrusted"] is True
        assert rc in (0, 1), (rnd, rc, err)  # 1 only if kiro's lock outlived 500 ms
        assert sorted(os.listdir(rd)) == ["permissions.json"], (rnd, os.listdir(rd))


# --- TR-S05 outcome: live_dispatch maps rc 7 to failed ----------------------

def test_s05_live_dispatch_rc7_failed():
    """TR-S05/S07: _handle_dispatch_exit_code maps rc 7 to `failed` with the
    first `Error:` line as the outcome (same patch.object(TaskUpdate)
    pattern as test/test_live_dispatch.py; a recording function, no MagicMock)."""
    from unittest.mock import patch
    import neptune_memory.live_dispatch as ld
    calls = []
    err = ("[dispatch] waiting for parked agent prompt...\n"
           "Error: workspace trust not grantable for 'A' in /x — not dispatched\n"
           "Error: second line\n")
    dr = subprocess.CompletedProcess(["tmux-dispatch-task"], 7, "", err)
    with patch.object(ld, "TaskUpdate", lambda **kw: calls.append(kw)):
        assert ld._handle_dispatch_exit_code(dr, "T-00000007", "A") is False
    assert len(calls) == 1
    assert calls[0]["status"] == "failed"
    assert "workspace trust not grantable for 'A' in /x" in calls[0]["outcome"]
    assert "second line" not in calls[0]["outcome"]


def test_m7_rc7_attempt_outcome_trust_refused():
    """c3 M7: rc 7 is its own TaskAttempt outcome (final, not launch_failed)."""
    import neptune_memory.live_dispatch as ld
    from neptune_memory import attempt_telemetry as at
    assert ld._attempt_outcome_for_rc(7) == at.OUTCOME_TRUST_REFUSED == "trust_refused"
    assert at.OUTCOME_TRUST_REFUSED in at.OUTCOMES
    assert ld._attempt_outcome_for_rc(1) == at.OUTCOME_LAUNCH_FAILED


@pytest.mark.parametrize("mode", [0o775, 0o757, 0o777, 0o1777])
def test_writable_root_refused(home, mode):
    """a run dir the user owns but group/others can write
    (sticky or not) is refused (11), with or without --check; no record."""
    d = rundir(home, f"w{mode:o}")
    os.chmod(d, mode)
    rd = rec_dir(home, os.path.realpath(d))
    assert trust(home, d, "--check").returncode == 11
    r = trust(home, d)
    assert r.returncode == 11, (r.returncode, r.stderr)
    assert "writable by group/others" in r.stderr, r.stderr
    assert not rd.exists()


def test_private_root_still_granted(home):
    """Control for the writable-root refusal: 0700 and 0755 are granted."""
    for m in (0o700, 0o755):
        d = rundir(home, f"p{m:o}")
        os.chmod(d, m)
        assert trust(home, d).returncode == 0
