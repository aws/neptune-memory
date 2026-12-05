# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Redaction: extended patterns for every caller, fail-closed for v2 harvested
text (U tier).

Extra regex patterns (GitHub tokens, JWTs, Slack app tokens) apply to every
caller of ``graph._redact_secrets``; refusing to write when the detect-secrets
scanner is missing applies only to v2 harvested text; legacy callers log a
warning and emit telemetry when the scanner is missing, and still write.

The cases that drive the v2 writer (``test_secrets_absent_after_write``,
``test_every_free_text_field_redacted``, and the writer-recorder half of
``test_scanner_absent_blocks_source``) run over
the in-memory store ``test/_bf2/mem_store.py``; the preflight half of the
last one (the scanner as a needed check) lands with the preflight need map.

Every fake secret is assembled at run time, so this file holds none whole.
"""
import ast
import io
import logging
import os
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
ROOT = TEST_DIR.parent
sys.path.insert(0, str(ROOT))

_SAVED = {k: os.environ.get(k) for k in ("NEPTUNE_GRAPH_ID", "NEPTUNE_ANALYTICS_ENDPOINT_URL")}
os.environ.setdefault("NEPTUNE_GRAPH_ID", "local")
# Unreachable local endpoint: nothing here may talk to a graph.
os.environ.setdefault("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:1")
import neptune_memory.graph as graph  # noqa: E402
import neptune_memory.server as server  # noqa: E402
from neptune_memory import redact, telemetry  # noqa: E402
from neptune_memory.backfill import cli, redaction  # noqa: E402
from neptune_memory.backfill.owner_text import owner_text_ok  # noqa: E402
for _k, _v in _SAVED.items():
    if _v is None:
        os.environ.pop(_k, None)
    else:
        os.environ[_k] = _v

MIN_COLLECTED = 35

# ── fake secrets (assembled, never whole in the source) ────────────────────
GHP = "gh" + "p_" + "Fk3" * 12                       # ghp_ + 36
GHO = "gh" + "o_" + "Zq9" * 12
GHS = "gh" + "s_" + "Lm2" * 12
GH_PAT = "github" + "_pat_" + "11ABCDEFG0" + "x" * 30
JWT = ("ey" + "JhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" + "."
       + "ey" + "JzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkZha2UifQ" + "."
       + "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c")
XAPP = "xa" + "pp-1-A0FAKE1234-1234567890123-" + "0f" * 16
XOXB = "xo" + "xb-123456789012-123456789012-" + "FakeFakeFake" * 2
AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"
AWS_SECRET = "".join(("wJalrXUtnFEMI/", "K7MDENG/bPxRfi", "CYEXAMPLEKEY"))
COOKIE_VALUE = "eyFAKEssoSession" + "0123456789abcdef" * 3
COOKIE_LINE = ("#HttpOnly_sso.example.com\tFALSE\t/\tTRUE\t1793545300\tsession\t"
                 + COOKIE_VALUE)

#: Row 31's three families, graph path: (name, text, secret, near miss kept).
GRAPH_PATTERNS = [
    ("github", f"token {GHP} and {GHO}, {GHS}, {GH_PAT}", [GHP, GHO, GHS, GH_PAT],
     "the ghp_ prefix marks a personal token"),
    ("jwt", f"Authorization header carried {JWT} today", [JWT],
     "a header starts eyJhbGciOiJIUzI1NiJ9 then a dot"),
    ("slack_app", f"socket mode uses {XAPP} and bots {XOXB}", [XAPP, XOXB],
     "xapp-1 is the app-level token prefix"),
]

#: Redaction pattern cases, on neptune_memory.redact.
REDACT_PATTERNS = [
    ("aws_key", f"id {AWS_KEY} ok", AWS_KEY, "AKIA is the access key prefix"),
    ("aws_secret", f"aws_secret_access_key={AWS_SECRET}", AWS_SECRET,
     "aws_secret_access_key=short"),
    ("ghp", f"push with {GHP}", GHP, "ghp_tooShort"),
    ("jwt", f"bearer-less {JWT} here", JWT, "eyJhbGciOiJIUzI1NiJ9.notajwt"),
    ("cookie_jar", COOKIE_LINE, COOKIE_VALUE,
     "sso.example.com\tis the sign-in host\tFALSE"),
    ("slack_xoxb", f"bot {XOXB}", XOXB, "xoxb- tokens start like this"),
]


@pytest.fixture(autouse=True)
def _no_graph(monkeypatch):
    """A fake local graph id and an unreachable endpoint; telemetry records
    are dropped (tests that count them patch ``telemetry.emit`` again)."""
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "local")
    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:1")
    monkeypatch.setattr(telemetry, "emit", lambda *a, **k: None)


@pytest.fixture
def no_scanner(monkeypatch):
    """detect-secrets not installed (the import fails)."""
    monkeypatch.setattr(graph, "_get_secrets_scanner", lambda: False)


@pytest.fixture
def fresh_scanner_warning(monkeypatch):
    """The once-per-process scanner-missing notice has not fired yet."""
    monkeypatch.setattr(graph, "_scanner_missing_reported", set())


def _has_detect_secrets() -> bool:
    try:
        import detect_secrets  # noqa: F401
    except ImportError:
        return False
    return True


needs_scanner = pytest.mark.skipif(not _has_detect_secrets(),
                                   reason="detect-secrets not installed")


# ── the new patterns reach every caller of graph._redact_secrets ───────────

@pytest.mark.parametrize("name,text,secrets,near_miss", GRAPH_PATTERNS,
                         ids=[p[0] for p in GRAPH_PATTERNS])
def test_graph_extended_patterns(name, text, secrets, near_miss):
    out, warnings = graph._redact_secrets(text)
    for s in secrets:
        assert s not in out
    assert "[REDACTED:" in out
    assert warnings
    kept, _ = graph._redact_secrets(near_miss)
    assert kept == near_miss


@pytest.mark.parametrize("name,text,secrets,near_miss", GRAPH_PATTERNS,
                         ids=[p[0] for p in GRAPH_PATTERNS])
def test_graph_extended_patterns_without_scanner(name, text, secrets, near_miss,
                                                 no_scanner, fresh_scanner_warning):
    out, _ = graph._redact_secrets(text)
    for s in secrets:
        assert s not in out
    assert "[REDACTED:" in out


@needs_scanner
def test_graph_detect_secrets_warning_text_unchanged():
    # A token detect-secrets already finds keeps its existing warning line;
    # the new pattern runs after it and finds nothing left.
    out, warnings = graph._redact_secrets(f"line one\nbot {XOXB}")
    assert XOXB not in out
    assert warnings == ["Line 2: redacted Slack Token"]


@pytest.mark.parametrize("scanner", ["installed", "missing"])
def test_graph_redacts_a_stateless_ghs_whole(scanner, monkeypatch):
    # ghs_<APPID>_<JWT> (GitHub's default since 2026-10-02): the old rule
    # stopped at the "_" after the app id and stored the whole token.
    from _gh_tokens import leaked_windows, stateless_ghs
    if scanner == "missing":
        monkeypatch.setattr(graph, "_get_secrets_scanner", lambda: False)
        monkeypatch.setattr(graph, "_scanner_missing_reported", set())
    tok = stateless_ghs()
    out, warnings = graph._redact_secrets(f"clone failed with {tok}. retrying")
    assert leaked_windows(tok, out) == [], out
    assert out.endswith("[REDACTED:GitHub Token]. retrying")
    assert any("GitHub Token" in w for w in warnings), warnings


def test_graph_kiro_key_still_redacted():
    key = "ks" + "k_" + "a1B2c3D4" * 4
    out, _ = graph._redact_secrets(f"KIRO_API_KEY={key}")
    assert key not in out and "[REDACTED:Kiro API Key]" in out


# ── redaction patterns (neptune_memory.redact) ─────────────────────────────

@pytest.mark.parametrize("name,text,secret,near_miss", REDACT_PATTERNS,
                         ids=[p[0] for p in REDACT_PATTERNS])
def test_redaction_patterns(name, text, secret, near_miss):
    out = redact.redact_text(text)
    assert secret not in out
    assert redact.REDACTED in out
    assert redact.redact_text(near_miss) == near_miss


def test_streaming_redactor_never_splits_a_jwt():
    # A JWT is self-identifying: a forced cut must not land inside it.
    r = redact.LineRedactor(max_pending=64)
    out = r.feed(("x" * 40 + " " + JWT).encode()) + r.flush()
    assert JWT.encode()[:24] not in out


def test_streaming_redactor_drops_an_overlong_cookie_line():
    # A cookie value has no marker of its own: a forced cut on a cookie line
    # longer than max_pending drops the rest of that line, and the next
    # line comes through.
    r = redact.LineRedactor(max_pending=64)
    value = "Q!" * 200                       # '!' is not a value character
    line = COOKIE_LINE.rsplit("\t", 1)[0] + "\t" + value
    out = b"".join(r.feed(line[i:i + 50].encode()) for i in range(0, len(line), 50))
    out += r.feed(b"\nnext line\n") + r.flush()
    assert b"Q!Q!" not in out
    assert out.endswith(b"\nnext line\n")
    assert out.startswith(b"#HttpOnly_sso.example.com")


# ── legacy callers: still write when the scanner is missing (warn + telemetry)

def test_legacy_caller_passes_through_without_scanner(no_scanner, fresh_scanner_warning,
                                                      monkeypatch):
    emitted = []
    monkeypatch.setattr(telemetry, "emit", lambda *a, **k: emitted.append((a, k)))
    text = "plain text with no secret in it\nsecond line"
    assert graph._redact_secrets(text) == (text, [])


def test_legacy_scanner_missing_warns_and_emits_once(no_scanner, fresh_scanner_warning,
                                                     monkeypatch, caplog):
    emitted = []
    monkeypatch.setattr(telemetry, "emit", lambda *a, **k: emitted.append((a, k)))
    monkeypatch.setattr(telemetry, "_HOOK_PROCESS", False)
    with caplog.at_level(logging.WARNING, logger=graph.__name__):
        graph._redact_secrets("first write")
        graph._redact_secrets("second write")
    assert len(emitted) == 1
    args, kwargs = emitted[0]
    assert args[0] == graph.SCANNER_MISSING_TELEMETRY
    assert kwargs["properties"]["mode"] == "legacy"
    notices = [r for r in caplog.records if "detect-secrets" in r.getMessage()]
    assert len(notices) == 1


def test_legacy_scanner_missing_no_log_in_hook_process(no_scanner, fresh_scanner_warning,
                                                       monkeypatch, caplog):
    # A hook's stderr reaches the model's context: the notice stays in telemetry
    # (whose hook records go to the JSONL only) and is not logged.
    emitted = []
    monkeypatch.setattr(telemetry, "emit", lambda *a, **k: emitted.append((a, k)))
    monkeypatch.setattr(telemetry, "_HOOK_PROCESS", True)
    with caplog.at_level(logging.WARNING, logger=graph.__name__):
        graph._redact_secrets("hook write")
    assert len(emitted) == 1
    assert not [r for r in caplog.records if "detect-secrets" in r.getMessage()]


def test_legacy_episode_create_uses_extended_patterns(monkeypatch):
    # The EpisodeCreate leg of the legacy-path check (local storage: no graph
    # call).
    written = []
    monkeypatch.setenv("NEPTUNE_MEMORY_EPISODE_STORAGE", "local")
    monkeypatch.setattr(server, "episode_write", written.append)
    monkeypatch.setattr(server, "daemon_index", lambda doc: None)
    server.EpisodeCreate(human_input=f"my token {GHP}", agent_response=f"jwt {JWT}")
    assert len(written) == 1
    blob = repr(written[0])
    assert GHP not in blob and JWT not in blob


def test_legacy_resource_create_uses_extended_patterns(monkeypatch):
    # ResourceCreate(content_body) leg: the upload is the first thing that sees
    # the body; it is captured and then fails, so nothing reaches the graph.
    uploaded = []

    def _upload(raw, rid, **kw):
        uploaded.append(raw)
        raise RuntimeError("stop after capture")

    monkeypatch.setattr(server, "_upload_resource_to_s3", _upload)
    monkeypatch.setattr(server, "_store_jsonld",
                        lambda *a, **k: pytest.fail("graph write after a failed upload"))
    reply = server.ResourceCreate(title="t", content_body=f"{GHP}\n{JWT}\n{XAPP}")
    assert "error" in reply
    assert len(uploaded) == 1
    body = uploaded[0].decode()
    assert GHP not in body and JWT not in body and XAPP not in body


# ── v2 harvested text: refuse to write ─────────────────────────────────────

def test_harvested_refuses_when_scanner_missing(no_scanner, fresh_scanner_warning):
    with pytest.raises(redaction.RedactionUnavailable) as ei:
        redaction.redact_harvested("an ordinary commit message")
    line = ei.value.owner_line
    assert line == redaction.SCANNER_MISSING
    assert "the secret scanner is not installed on this computer" in line.lower()
    assert owner_text_ok(line)


def test_harvested_refusal_does_not_report_legacy_telemetry(no_scanner, fresh_scanner_warning,
                                                            monkeypatch):
    emitted = []
    monkeypatch.setattr(telemetry, "emit", lambda *a, **k: emitted.append((a, k)))
    with pytest.raises(redaction.RedactionUnavailable):
        redaction.redact_harvested("text")
    assert [a[0] for a, _ in emitted] == [graph.SCANNER_MISSING_TELEMETRY]
    assert emitted[0][1]["properties"]["mode"] == "harvested"
    # The harvested record does not use up the legacy one.
    graph._redact_secrets("legacy write")
    assert [k["properties"]["mode"] for _, k in emitted] == ["harvested", "legacy"]


@needs_scanner
def test_harvested_refuses_when_a_detector_cannot_load(monkeypatch):
    monkeypatch.setattr(graph, "_KEPT_SECRET_DETECTORS",
                        graph._KEPT_SECRET_DETECTORS + ("NoSuchDetector",))
    with pytest.raises(redaction.RedactionUnavailable) as ei:
        redaction.redact_harvested("an ordinary commit message")
    assert ei.value.owner_line == redaction.SCANNER_FAILED
    assert owner_text_ok(ei.value.owner_line)


@needs_scanner
def test_harvested_refuses_when_the_scanner_raises(monkeypatch):
    import detect_secrets.core.scan as scan

    def _boom(line):
        raise ValueError("plugin crashed")

    monkeypatch.setattr(scan, "scan_line", _boom)
    with pytest.raises(redaction.RedactionUnavailable) as ei:
        redaction.redact_harvested("text")
    assert ei.value.owner_line == redaction.SCANNER_FAILED


@needs_scanner
def test_legacy_scanner_error_still_raises(monkeypatch):
    # Existing behaviour kept: a legacy caller sees the scanner's own error,
    # it is not turned into the harvested refusal.
    import detect_secrets.core.scan as scan
    monkeypatch.setattr(scan, "scan_line", lambda line: (_ for _ in ()).throw(ValueError("x")))
    with pytest.raises(ValueError):
        graph._redact_secrets("text")


@needs_scanner
def test_harvested_runs_both_redactors():
    text = "\n".join([f"key {AWS_KEY}", f"aws_secret_access_key={AWS_SECRET}", GHP, JWT,
                      COOKIE_LINE, XAPP])
    out = redaction.redact_harvested(text)
    for s in (AWS_KEY, AWS_SECRET, GHP, JWT, COOKIE_VALUE, XAPP):
        assert s not in out


@needs_scanner
def test_harvested_redacts_before_truncate():
    # A cut through the middle of a token leaves a fragment no pattern
    # matches: redaction must run on the whole text, then the cut.
    limit = 60
    text = "x" * (limit - 20) + " " + GHP + " tail"
    out = redaction.redact_harvested(text, limit=limit)
    assert len(out) <= limit
    assert GHP[:12] not in out


@needs_scanner
def test_harvested_clean_text_unchanged():
    text = "Merge the planner branch; keep the legacy path as it is."
    assert redaction.redact_harvested(text) == text


# ── the CLI: a refusal is exit 3 with one plain line and no verb output ────

def test_cli_refusal_exits_3_with_owner_line(monkeypatch, capsys):
    def handler(ctx):
        raise redaction.RedactionUnavailable(redaction.SCANNER_MISSING)

    env = {"NEPTUNE_GRAPH_ID": "local", "KIROCREW_HOME": "/nonexistent"}
    rows = [{"id": "https://x/scope/S-0000aaaa",
             "labels": ["http://aws.amazon.com/neptune/memory/vocab#Project"]}]
    code = cli.main(["step", "--scope", "S-0000aaaa"], environ=env,
                    handlers={"step": handler}, query=lambda *a, **k: rows)
    out = capsys.readouterr()
    assert code == cli.NEEDS_PERSON
    assert out.out.strip() == redaction.SCANNER_MISSING
    assert "RedactionUnavailable" in out.err


# ── which mode each write path uses ("a test pins the mode") ───────

def _redact_calls(path: Path):
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            name = f.id if isinstance(f, ast.Name) else getattr(f, "attr", None)
            if name == "_redact_secrets":
                yield node


def test_write_path_modes_pinned():
    pkg = ROOT / "neptune_memory"
    fail_closed, legacy = [], []
    for path in sorted(pkg.rglob("*.py")):
        for call in _redact_calls(path):
            kw = {k.arg: k.value for k in call.keywords}
            closed = "fail_closed" in kw and getattr(kw["fail_closed"], "value", None) is True
            (fail_closed if closed else legacy).append(str(path.relative_to(ROOT)))
    # The only fail-closed caller is the harvested-text redactor.
    assert fail_closed == ["neptune_memory/backfill/redaction.py"]
    # Every other caller is a legacy path (pass-through without the scanner).
    assert "neptune_memory/server.py" in legacy and "neptune_memory/audit.py" in legacy
    assert not any(p.startswith("neptune_memory/backfill/") for p in legacy)


# ── rows over the v2 writer ────────────────────────────────────────────────

sys.path.insert(0, str(TEST_DIR))
from _bf2.mem_store import BASE, MemStore  # noqa: E402
from neptune_memory.backfill import _stub_construer, construal, records, writer  # noqa: E402
from neptune_memory.backfill.units import Unit, UnitRef  # noqa: E402

_RULES = construal.RULE_NO_CHOICE + "\n" + construal.RULE_ONE_DECISION
_TAGS = {t: f"{BASE}concept/CT-{t}" for t in (
    records.TAG_UNIT, records.TAG_PASS, records.TAG_CONSTRUAL, records.TAG_CONSTRUED,
    records.TAG_DERIVED, records.TAG_MANIFEST)}


@pytest.fixture
def local_stub(monkeypatch):
    monkeypatch.setattr(graph, "_endpoint", None)
    monkeypatch.setattr(graph, "_client", None)


def _store():
    s = MemStore()
    proj = s.add_scope("scope/S-proj")
    s.add_scope("scope/S-harv", proj)
    s.plant("entity/X-reg", "SourceRegistration")
    for iri in _TAGS.values():
        s.plant(iri, "Concept")
    return s


def _writer(s, redact=None, mode="fixed"):
    ctx = records.Context(project=s.resolve("scope/S-proj"), harvested=s.resolve("scope/S-harv"),
                          registration=s.resolve("entity/X-reg"), source_key="code:repo",
                          tags=_TAGS)
    return writer.Writer(s, ctx, construer=_stub_construer.StubConstruer(mode), rules=_RULES,
                         redact=redact)


def _unit(text, title="repo: change"):
    sha = "ab" * 20
    return Unit(ref=UnitRef(adapter="code", root_id="repo", unit_id=sha, rev=sha),
                canonical_url=f"https://code.example/repo/commit/{sha}", title=title, body=text,
                complete=True)


def _strings(store):
    for n in store.nodes.values():
        for v in n["props"].values():
            if isinstance(v, str):
                yield v
    for body in store.objects.values():
        yield body.decode("utf-8", "replace")


@needs_scanner
def test_secrets_absent_after_write(local_stub):
    """Unit text holding an AWS key, an AWS secret and a
    cookie-jar line, cited by the construer -> none of the three in any
    string property of any record, nor in any stored object (pass body,
    construal JSON)."""
    text = (f"c1\nDECISION: Rotate {AWS_KEY}? => yes\n"
            f"DECISION: Keep aws_secret_access_key={AWS_SECRET}? => no\n{COOKIE_LINE}\n")
    s = _store()
    res = _writer(s).run([_unit(text, title=f"repo: rotate {AWS_KEY}")])
    assert res[0].blocked is None and res[0].construed
    assert len(s.of_type("Decision")) == 2
    for value in _strings(s):
        for secret in (AWS_KEY, AWS_SECRET, COOKIE_VALUE):
            assert secret not in value


def test_every_free_text_field_redacted(local_stub):
    """The writer's redactor is applied once to every free-text field
    it writes (WRITER_TEXT_FIELDS: titles, pass bodies, questions, answers,
    position text, claims, warrants, rebuttals, quotes)."""
    seen = []

    def spy(text):
        seen.append(text)
        return text + "\u00a7"
    s = _store()
    _writer(s, redact=spy).run([_unit("c1\nDECISION: Use X? => Yes\nQUESTION: Keep Y?\n")])
    by_type = {}
    for n in s.nodes.values():
        by_type.setdefault(n["type"], []).append(n)
    marker = "\u00a7"
    unit, pass_ = [n for n in by_type["Resource"] if n["props"].get("dcterms:title")][:2]
    assert unit["props"]["dcterms:title"].count(marker) == 1
    assert s.objects[next(iter(s.versions.values()))].decode().count(marker) == 1   # body
    for a in by_type["Argument"]:
        assert a["props"]["memory:claim"].endswith(marker)
        assert a["props"]["memory:warrant"].endswith(marker)
        assert a["props"]["memory:claim"].count(marker) == 1
    for t in ("Issue", "Position"):
        for n in by_type[t]:
            assert n["props"]["dcterms:description"].endswith(marker)
    for e in by_type["Evidence"]:
        assert marker in e["props"]["dcterms:description"]
    (d,) = by_type["Decision"]
    assert d["props"]["memory:question"].endswith(marker)
    assert d["props"]["memory:answer"].endswith(marker)
    assert set(records.WRITER_TEXT_FIELDS) >= {
        "title", "body", "question", "answer", "position", "claim", "warrant", "rebuttal", "quote"}


@needs_scanner
def test_citation_metadata_redacted(local_stub):
    """The fetcher's citation metadata (who, alias, where, when) is harvested
    text too: a token in it never reaches the Evidence. The link is the unit's canonical URL, stored as is."""
    u = _unit("c1\nDECISION: Use X? => Yes\n")
    cc = records.CitationContext(where=f"#eng {GHP}", link=u.canonical_url, who=f"Ann {XOXB}",
                                 alias="ann", when="2026-11-02T09:00:00Z")
    s = _store()
    res = _writer(s).run([u], citations={u.ref.key: cc})
    assert res[0].blocked is None
    ev = [n["props"]["dcterms:description"] for n in s.nodes.values() if n["type"] == "Evidence"]
    assert ev and all(GHP not in d and XOXB not in d for d in ev)
    assert all(d.count("said '") == 1 for d in ev)      # the attributed sentence, who + when known


def test_scanner_absent_blocks_source(no_scanner, fresh_scanner_warning, local_stub):
    """Writer half: with the scanner missing nothing harvested is
    written (writer recorder == []) and the source is refused with the plain
    line; the preflight half lands with the preflight need map."""
    s = _store()
    with pytest.raises(redaction.RedactionUnavailable) as exc:
        _writer(s).run([_unit("c1\nDECISION: Use X? => Yes\n")])
    assert s.calls == []
    # The work task's order writes the manifest first: it is refused too.
    run = s.add_scope("scope/S-run")
    with pytest.raises(redaction.RedactionUnavailable):
        _writer(s).run_listed(run, [], {"origin": "code", "until": "a" * 40, "contiguous": True,
                                        "exhausted": True}, [_unit("c1\n")])
    assert s.calls == []
    assert "the secret scanner is not installed on this computer" in str(exc.value).lower()
    assert owner_text_ok(str(exc.value))
