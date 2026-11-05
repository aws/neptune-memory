# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Local episodes keep the full turn text and are
readable by id from any directory (EpisodeGet).

Before: hooks/stop stored description[:2000] and agentResponse[:4000] in local
mode, the episode-index daemon refused bodies over 64KB and indexed 10000
chars per field, and nothing read a local episode by id.

Real processes and real files throughout: the stop hook runs as a subprocess,
the reader runs as a subprocess in another cwd, the daemon is the real ASGI app.
"""
import gzip
import hashlib
import json
import os
import subprocess
import sys

import pytest

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK = os.path.join(PROJECT, "hooks", "stop")
SID = "sess_0f8d2c1e-1111-4222-8333-944455556666"
NM_SID = "s-0123456789ab"
sys.path.insert(0, PROJECT)

# Distinct markers near the end of long texts: truncation would drop them.
_FAKE_KEY = "AKIA" + "Q" * 16


def _clean_env(home, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("NEPTUNE_", "KIRO_", "AWS_"))}
    # Keep the hooks off the caller's tmux server (NMC SHOULD, r6).
    for k in ("TMUX", "TMUX_PANE"):
        env.pop(k, None)
    # Never reach a live episode-index daemon on the host running the test.
    env["NEPTUNE_MEMORY_EPISODE_INDEX_SOCK"] = os.path.join(home, "no-daemon.sock")
    # The child must import what this process imports: the package build puts
    # dependencies (mcp, ...) on the path outside site-packages.
    pp = os.pathsep.join([PROJECT] + [x for x in sys.path if x and os.path.isdir(x)])
    env.update(HOME=home, NEPTUNE_MEMORY_EPISODE_STORAGE="local", NEPTUNE_MEMORY_BELL="/bin/true",
               NEPTUNE_MEMORY_USER_LOGIN="tester", PYTHONPATH=pp)
    env.update(extra)
    return env


def _rec(payload):
    return json.dumps({"timestamp": "2026-10-10T12:00:00.000Z", "payload": payload})


def _write_turn(home, cwd, prompt, response):
    d = os.path.join(home, ".kiro", "sessions", hashlib.sha256(cwd.encode()).hexdigest()[:16], SID)
    os.makedirs(d, exist_ok=True)
    lines = [_rec({"type": "user", "content": prompt}),
             _rec({"type": "turn_start", "executionId": "a"}),
             _rec({"type": "assistant", "operationType": "Say", "content": response})]
    with open(os.path.join(d, "messages.jsonl"), "w") as f:
        f.write("\n".join(lines) + "\n")
    st = os.path.join(cwd, "neptune-memory-state")
    os.makedirs(os.path.join(st, "default"), mode=0o700, exist_ok=True)
    with open(os.path.join(st, "session-id"), "w") as f:
        f.write(f"session/{NM_SID}\n")
    # The Stop for this session_id reads its own prompt file (2.44.0 prompt_file).
    from neptune_memory import prompt_file
    with open(os.path.join(st, "default", prompt_file.file_name({"session_id": SID})), "w") as f:
        json.dump({"prompt": prompt}, f)


def _episodes(home):
    out = []
    base = os.path.join(home, ".local", "share", "neptune-memory", "episodes")
    for root, _d, files in os.walk(base):
        for fn in files:
            op = gzip.open if fn.endswith(".gz") else open
            with op(os.path.join(root, fn), "rt") as f:
                out += [json.loads(line) for line in f if line.strip()]
    return out


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = str(tmp_path / "home")
    os.makedirs(h)
    monkeypatch.setenv("HOME", h)
    return h


@pytest.mark.parametrize("n_in,n_out", [(12_000, 20_000), (20_000, 70_000)])
def test_stop_hook_local_keeps_full_text_and_reads_by_id_elsewhere(home, tmp_path, n_in, n_out):
    cwd = str(tmp_path / "proj")
    os.makedirs(cwd)
    prompt = "p" * (n_in - 9) + " ENDINPUT"
    # A secret past the old 4000-char cut must still be redacted.
    response = "r" * (n_out - 40) + f" {_FAKE_KEY} ENDRESPONSE"
    _write_turn(home, cwd, prompt, response)
    r = subprocess.run([sys.executable, HOOK], cwd=cwd, env=_clean_env(home), capture_output=True,
                       text=True, timeout=120,
                       input=json.dumps({"hook_event_name": "Stop", "cwd": cwd, "session_id": SID}))
    assert r.returncode == 0, r.stderr

    eps = _episodes(home)
    assert len(eps) == 1, r.stderr
    ep = eps[0]
    assert ep["dcterms:description"] == prompt
    assert ep["memory:agentResponse"].endswith("ENDRESPONSE")
    assert _FAKE_KEY not in ep["memory:agentResponse"]
    assert len(ep["memory:agentResponse"]) >= n_out - 40

    # An anonymous worker in another directory (no session state there).
    other = tmp_path / "elsewhere"
    other.mkdir()
    code = ("import json,sys; from neptune_memory.episodes import episode_get; "
            "print(json.dumps(episode_get(sys.argv[1])))")
    eid = ep["@id"].split("/")[-1]
    for form in (eid, f"episode/{eid}", ep["@id"]):
        g = subprocess.run([sys.executable, "-c", code, form], cwd=str(other), env=_clean_env(home),
                           capture_output=True, text=True, timeout=60)
        assert g.returncode == 0, g.stderr
        got = json.loads(g.stdout)
        assert got["dcterms:description"] == prompt
        assert got["memory:agentResponse"] == ep["memory:agentResponse"]

    # The MCP tool itself, with no NEPTUNE_GRAPH_ID (local-only worker).
    tool = ("import json,sys; from neptune_memory.server import EpisodeGet; "
            "print(EpisodeGet(sys.argv[1]))")
    g = subprocess.run([sys.executable, "-c", tool, eid], cwd=str(other), env=_clean_env(home),
                       capture_output=True, text=True, timeout=120)
    assert g.returncode == 0, g.stderr
    got = json.loads(g.stdout.strip().splitlines()[-1])
    assert got["found_in"] == "local" and got["description"] == prompt, got
    assert got["agent_response"] == ep["memory:agentResponse"]
    g = subprocess.run([sys.executable, "-c", tool, "E-0000ffff"], cwd=str(other),
                       env=_clean_env(home), capture_output=True, text=True, timeout=120)
    assert json.loads(g.stdout.strip().splitlines()[-1])["error"] == "not_found", g.stderr


# ── episode_get unit behaviour on real files ─────────────────────────────

def _store(tmp_path, monkeypatch):
    base = tmp_path / "episodes"
    monkeypatch.setenv("NEPTUNE_MEMORY_EPISODE_DIR", str(base))
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-test")
    monkeypatch.setenv("NEPTUNE_MEMORY_USER_LOGIN", "tester")
    from neptune_memory import episodes
    host = base / "g-test" / "tester" / episodes._safe_component(episodes._HOST)
    return episodes, host


def _put(path, docs, gz=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = "".join(json.dumps(d) + "\n" for d in docs)
    if gz:
        with gzip.open(path, "wt") as f:
            f.write(data)
    else:
        path.write_text(data)


def test_episode_get_reads_gz_and_latest_revision_wins(tmp_path, monkeypatch):
    episodes, host = _store(tmp_path, monkeypatch)
    eid = "E-0000abcd"
    _put(host / "2026-10-01" / "a_s-1.jsonl.gz",
         [{"@id": f"https://x/episode/{eid}", "dcterms:description": "cut"},
          {"@id": "https://x/episode/E-0000abce", "dcterms:description": "other"}], gz=True)
    assert episodes.episode_get(eid)["dcterms:description"] == "cut"
    _put(host / "2026-10-24" / "repair_s-2.jsonl",
         [{"@id": f"https://x/episode/{eid}", "dcterms:description": "full",
           "memory:revised": "2026-10-24T00:00:00Z"}])
    assert episodes.episode_get(eid)["dcterms:description"] == "full"


def test_episode_get_rejects_bad_ids_and_misses(tmp_path, monkeypatch):
    episodes, host = _store(tmp_path, monkeypatch)
    _put(host / "2026-10-01" / "a_s-1.jsonl", [{"@id": "episode/E-0000abcd"}])
    for bad in ("", "E-xyz", "../E-0000abcd", "E-0000abcd/../x", "T-0000abcd"):
        assert episodes.episode_get(bad) is None
    assert episodes.episode_get("E-0000ffff") is None


def test_episode_get_ignores_symlinked_files(tmp_path, monkeypatch):
    episodes, host = _store(tmp_path, monkeypatch)
    real = tmp_path / "outside.jsonl"
    _put(real, [{"@id": "episode/E-0000abcd", "dcterms:description": "planted"}])
    (host / "2026-10-01").mkdir(parents=True)
    os.symlink(real, host / "2026-10-01" / "a_s-1.jsonl")
    assert episodes.episode_get("E-0000abcd") is None


# ── daemon: full-text index, bounded hits, rebuild skips not stops ───────

@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def client(tmp_path, monkeypatch):
    pytest.importorskip("tantivy")   # optional extra; skip only the daemon tests
    import httpx
    (tmp_path / "index").mkdir()
    monkeypatch.setenv("NEPTUNE_MEMORY_EPISODE_INDEX_PATH", str(tmp_path / "index"))
    monkeypatch.setenv("NEPTUNE_MEMORY_EPISODE_INDEX_SOCK", str(tmp_path / "d.sock"))
    for mod in list(sys.modules):
        if "neptune_memory.episode_index" in mod:
            del sys.modules[mod]
    from neptune_memory.episode_index.daemon import create_app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()),
                                 base_url="http://test") as c:
        yield c


def test_episode_get_bound_reports_full_length():
    from neptune_memory.server import _episode_get_bound
    out = _episode_get_bound({"description": "abcdef", "agent_response": "xy"}, 4)
    assert out == {"description": "abcd", "description_length": 6,
                   "agent_response": "xy", "truncated": True}
    full = {"description": "abcdef", "agent_response": "xy"}
    assert _episode_get_bound(dict(full), None) == full


@pytest.mark.anyio
async def test_daemon_indexes_large_episode_full_text(client):
    from neptune_memory.episode_index.client import jsonld_to_index_doc
    text = "filler " * 10_000 + "zebracorn"          # ~70k chars, marker at the end
    doc = jsonld_to_index_doc({"@id": "episode/E-00008002", "dcterms:created": "2026-10-24T00:00:00Z",
                               "dcterms:description": text, "memory:agentResponse": text})
    assert len(json.dumps(doc)) > 65536               # the old 64KB limit returned 413
    r = await client.post("/index", content=json.dumps(doc))
    assert r.status_code == 200, r.text
    r = await client.get("/search", params={"q": "zebracorn"})
    assert r.status_code == 200, r.text
    hits = r.json()
    assert [h["episode_id"] for h in hits] == ["episode/E-00008002"]
    assert hits[0]["description"] == text[:10_000]    # hit text bounded; full text via EpisodeGet


def test_rebuild_reader_skips_oversized_line_and_reads_the_rest(tmp_path, monkeypatch):
    pytest.importorskip("tantivy")
    from neptune_memory.episode_index import daemon
    monkeypatch.setattr(daemon, "_MAX_LINE_CHARS", 100)
    p = tmp_path / "f.jsonl"
    p.write_text(json.dumps({"n": 1}) + "\n" + json.dumps({"big": "x" * 200}) + "\n"
                 + json.dumps({"n": 2}) + "\n")
    assert daemon._read_jsonl(str(p)) == [{"n": 1}, {"n": 2}]


def test_episode_get_does_not_follow_symlinked_parent_dir(tmp_path, monkeypatch):
    """AutoSDE run-9f439f1dbbe0: a symlinked graph/user/host component is not followed."""
    episodes, host = _store(tmp_path, monkeypatch)
    elsewhere = tmp_path / "attacker" / "host"
    _put(elsewhere / "2026-10-01" / "a_s-1.jsonl",
         [{"@id": "episode/E-0000abcd", "dcterms:description": "planted"}])
    host.parent.mkdir(parents=True)
    os.symlink(elsewhere, host)
    assert episodes.episode_get("E-0000abcd") is None


def test_episode_get_skips_oversized_line(tmp_path, monkeypatch):
    episodes, host = _store(tmp_path, monkeypatch)
    monkeypatch.setattr(episodes, "_GET_MAX_LINE_CHARS", 100)
    p = host / "2026-10-01" / "a_s-1.jsonl"
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"@id": "episode/E-0000abcd", "dcterms:description": "x" * 500}) + "\n"
                 + json.dumps({"@id": "episode/E-0000abce", "dcterms:description": "ok"}) + "\n")
    assert episodes.episode_get("E-0000abcd") is None
    assert episodes.episode_get("E-0000abce")["dcterms:description"] == "ok"


def test_daemon_stores_only_hit_text_and_rebuilds_old_schema(tmp_path, monkeypatch):
    """An index written with the old schema (full text stored) is dropped and
    rebuilt from the JSONL files on daemon start; afterwards a 1M-char field is
    searchable by its last word while only 10000 chars are stored."""
    tantivy = pytest.importorskip("tantivy")
    idx_dir = tmp_path / "index"
    idx_dir.mkdir()
    b = tantivy.SchemaBuilder()
    for f in ("episode_id", "scope_id", "session_id", "cwd_slug", "audience"):
        b.add_text_field(f, stored=True, tokenizer_name="raw")
    b.add_date_field("created", stored=True, fast=True)
    for f in ("description", "abstract", "agent_response"):
        b.add_text_field(f, stored=True)
    old = tantivy.Index(b.build(), path=str(idx_dir))
    w = old.writer(15_000_000)
    w.commit()
    del w, old

    ep_dir = tmp_path / "episodes" / "g" / "u" / "h" / "2026-10-24"
    ep_dir.mkdir(parents=True)
    big = "word " * 199_990 + "zebracorn"
    (ep_dir / "proj_s-1.jsonl").write_text(json.dumps({
        "@id": "https://x/episode/E-00008002", "dcterms:created": "2026-10-24T00:00:00Z",
        "dcterms:description": big}) + "\n")
    monkeypatch.setenv("NEPTUNE_MEMORY_EPISODE_INDEX_PATH", str(idx_dir))
    for mod in list(sys.modules):
        if "neptune_memory.episode_index" in mod:
            del sys.modules[mod]
    from neptune_memory.episode_index import daemon
    from neptune_memory.episode_index.schema import build_schema
    index = daemon._open_index(build_schema(), str(idx_dir))   # old schema: dropped, recreated
    writer = index.writer(15_000_000)
    import threading
    daemon._bootstrap(index, writer, threading.Lock(), str(tmp_path / "episodes"))
    searcher = index.searcher()
    res = searcher.search(index.parse_query("zebracorn", ["description"]), 5)
    assert len(res.hits) == 1
    d = searcher.doc(res.hits[0][1])
    assert d["description"] == []                              # indexed, not stored
    assert d["description_hit"][0].decode() == big[:10_000]


def test_episode_get_survives_corrupt_gz_deep_nesting_and_non_dicts(tmp_path, monkeypatch):
    """NMC MUST 1 and SHOULD (d): a corrupt .gz (zlib.error), a
    deeply nested line (RecursionError) and non-dict JSON lines are skipped;
    the episode in another file is still found."""
    import random
    import zlib
    episodes, host = _store(tmp_path, monkeypatch)
    d = host / "2026-10-01"
    d.mkdir(parents=True)
    (d / "b_s-2.jsonl").write_text('["E-0000abcd"]\n"E-0000abcd"\n42\n'
                                   + json.dumps({"@id": "episode/E-0000abcd", "dcterms:description": "ok"})
                                   + "\n")
    (d / "c_s-3.jsonl").write_text("[" * 100_000 + '"E-0000abcd"' + "]" * 100_000 + "\n")
    good = gzip.compress(("".join(json.dumps({"@id": f"episode/E-0000{i:04x}",
                                              "dcterms:description": "E-0000abcd " * 50}) + "\n"
                                  for i in range(200))).encode())
    rng = random.Random(7)
    hit_zlib = False
    for _ in range(300):
        bad = bytearray(good)
        i = rng.randrange(10, len(bad) - 8)
        bad[i] ^= 0xFF
        try:
            gzip.decompress(bytes(bad))
        except zlib.error:
            hit_zlib = True
            (d / "a_s-1.jsonl.gz").write_bytes(bytes(bad))
            break
        except Exception:
            continue
    assert hit_zlib, "no corruption produced zlib.error"
    got = episodes.episode_get("E-0000abcd")
    assert got is not None and got["dcterms:description"] == "ok"


def test_daemon_index_413_is_counted(tmp_path, monkeypatch):
    """NMC SHOULD (a): an old daemon's 413 is recorded, not silent."""
    import socket
    import threading
    monkeypatch.setenv("HOME", str(tmp_path))
    sock = str(tmp_path / "d.sock")
    monkeypatch.setenv("NEPTUNE_MEMORY_EPISODE_INDEX_SOCK", sock)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock)
    srv.listen(1)

    def serve():
        c, _ = srv.accept()
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += c.recv(65536)
        # Read the whole body first, as the real daemon does before its 413.
        head, _, rest = buf.partition(b"\r\n\r\n")
        length = int([h.split(b":")[1] for h in head.split(b"\r\n")
                      if h.lower().startswith(b"content-length")][0])
        while len(rest) < length:
            rest += c.recv(65536)
        c.sendall(b"HTTP/1.1 413 Payload Too Large\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
        c.close()
    t = threading.Thread(target=serve, daemon=True)
    t.start()
    from neptune_memory.episode_index.client import daemon_index
    assert daemon_index({"episode_id": "episode/E-0000abcd", "created": "2026-10-24T00:00:00Z",
                         "description": "x" * 70_000}) is False
    t.join(5)
    srv.close()
    log = tmp_path / ".local" / "share" / "neptune-memory" / "episode-index-413.log"
    assert "episode/E-0000abcd" in log.read_text()



def test_413_log_does_not_follow_a_symlinked_parent(tmp_path, monkeypatch):
    """AutoSDE (r7): the 413 log walks its parents O_NOFOLLOW."""
    from neptune_memory.episode_index import client
    monkeypatch.setenv("HOME", str(tmp_path))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (tmp_path / ".local" / "share").mkdir(parents=True)
    os.symlink(elsewhere, tmp_path / ".local" / "share" / "neptune-memory")
    client._record_413("episode/E-0000abcd", 1)
    assert list(elsewhere.iterdir()) == []


# ── crash/compress races: torn last line, .jsonl + .jsonl.gz of one stem ──

def test_readers_skip_torn_trailing_line(tmp_path, monkeypatch):
    """a crash mid-append leaves a partial last line; both readers skip it."""
    episodes, host = _store(tmp_path, monkeypatch)
    p = host / "2026-10-01" / "a_s-1.jsonl"
    p.parent.mkdir(parents=True)
    whole = json.dumps({"@id": "episode/E-0000abcd", "dcterms:created": "2026-10-01T00:00:00Z",
                        "dcterms:description": "whole"}) + "\n"
    torn = json.dumps({"@id": "episode/E-0000abce", "dcterms:created": "2026-10-01T00:00:01Z",
                       "dcterms:description": "y" * 5000})[:3000]   # no closing brace, no newline
    p.write_text(whole + torn)
    assert episodes.episode_get("E-0000abcd")["dcterms:description"] == "whole"
    assert episodes.episode_get("E-0000abce") is None
    pytest.importorskip("tantivy")
    from neptune_memory.episode_index import daemon
    assert [d["dcterms:description"] for d in daemon._read_jsonl(str(p))] == ["whole"]


def test_episode_get_same_stem_plain_and_gz(tmp_path, monkeypatch):
    """mid-_compress both files exist; the episode is found once, not lost."""
    episodes, host = _store(tmp_path, monkeypatch)
    doc = {"@id": "episode/E-0000abcd", "dcterms:description": "same"}
    _put(host / "2026-10-01" / "a_s-1.jsonl", [doc])
    _put(host / "2026-10-01" / "a_s-1.jsonl.gz", [doc], gz=True)
    assert episodes.episode_get("E-0000abcd")["dcterms:description"] == "same"
    (host / "2026-10-01" / "a_s-1.jsonl").unlink()     # the unlink step of _compress
    assert episodes.episode_get("E-0000abcd")["dcterms:description"] == "same"


@pytest.mark.parametrize("n_desc,n_resp,revised,flag", [
    (2000, 10, False, True), (10, 4000, False, True), (1999, 3999, False, False),
    (2000, 4000, True, False)])
def test_episode_get_flags_a_possibly_cut_pre_2_45_record(tmp_path, n_desc, n_resp, revised, flag):
    """NMC MUST 3: a local record cut by a pre-2.45.0 writer (exactly 2000/4000
    chars) with no graph to read is returned with possibly_truncated."""
    home = str(tmp_path / "home")
    host = os.path.join(home, ".local", "share", "neptune-memory", "episodes", "unknown", "tester")
    from neptune_memory import episodes
    d = os.path.join(host, episodes._safe_component(episodes._HOST), "2026-10-01")
    os.makedirs(d)
    rec = {"@id": "episode/E-0000abcd", "dcterms:description": "d" * n_desc,
           "memory:agentResponse": "r" * n_resp}
    if revised:
        rec["memory:revised"] = "2026-10-28T00:00:00Z"
    with open(os.path.join(d, "a_s-1.jsonl"), "w") as f:
        f.write(json.dumps(rec) + "\n")
    tool = ("import json,sys; from neptune_memory.server import EpisodeGet; "
            "print(EpisodeGet(sys.argv[1]))")
    g = subprocess.run([sys.executable, "-c", tool, "E-0000abcd"], cwd=str(tmp_path),
                       env=_clean_env(home), capture_output=True, text=True, timeout=120)
    assert g.returncode == 0, g.stderr
    out = json.loads(g.stdout.strip().splitlines()[-1])
    assert out["found_in"] == "local", out
    assert len(out["description"]) == n_desc and len(out["agent_response"]) == n_resp
    assert out.get("possibly_truncated", False) is flag, out
