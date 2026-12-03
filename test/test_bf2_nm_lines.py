# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 ``nm-*`` line grammar (test plan §3.58, design §4.3 C27).

U tier. ``neptune_memory/backfill/nm_lines.json`` is the one registry of the
machine lines v2 records carry in ``dcterms:description`` (the
working carrier of design D13). ``nm_lines.parse`` reads only the
last ``nm-`` line of a description and fails closed: an unknown field, a bad
type, a missing required field or an oversize line is ``Malformed``, never a
partial dict.

``test_every_writer_field_in_registry`` (an AST scan over every v2 writer,
``files_scanned >= 14``) covers the writer.
"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from neptune_memory.backfill import nm_lines as N  # noqa: E402
from neptune_memory.backfill import planner, verdict  # noqa: E402

# Plan §3.58 MIN 7. The 4 fail-closed params + 4 catalog rows + the rows below.
MIN_COLLECTED = 25

KINDS = {"nm-unit": 2, "nm-pass": 2, "nm-manifest": 2, "nm-construal": 1,
         "nm-reg": 2, "nm-mig": 1, "nm-status": 1}
MARKERS = ("answer_prefix", "claim_marker", "outcome_verdict", "outcome_running",
           "brief_header")
SHA = "a" * 64


def _reg(**over):
    fields = {"contract": "2", "disabled": "none"}
    fields.update(over)
    return N.render("nm-reg", fields)


@pytest.mark.parametrize("case", ["unknown", "badtype", "missing", "oversize"])
def test_parser_fails_closed(case):
    """Each bad line is Malformed (never a partial dict); a description with
    two nm- lines is read from the last one only."""
    good = N.render("nm-manifest", {"source_key": "code:pkg", "origin": "code",
                                    "until": "abc123", "contiguous": True,
                                    "exhausted": True, "units": 3, "sha256": SHA})
    if case == "unknown":
        bad = good + " | colour=blue"
    elif case == "badtype":
        bad = good.replace("units=3", "units=abc")
    elif case == "missing":
        bad = good.replace(" | units=3", "")
    else:
        bad = good + " | " + " | ".join(f"x{i}=1" for i in range(17))
        assert len(bad.encode()) > 512 or bad.count("|") > 16
    got = N.parse(f"One human sentence.\n{bad}")
    assert isinstance(got, N.Malformed), got
    assert got.reason
    # Last line only: a good line followed by a bad one is Malformed; a bad
    # line followed by a good one reads the good one.
    assert isinstance(N.parse(f"Sentence.\n{good}\n{bad}"), N.Malformed)
    ok = N.parse(f"Sentence.\n{bad}\n{good}")
    assert not isinstance(ok, N.Malformed), ok
    assert ok.kind == "nm-manifest" and ok.fields["units"] == 3


def test_oversize_by_bytes_is_malformed():
    line = N.render("nm-unit", {"source_key": "code:pkg", "unit_key": "code:pkg:" + "a" * 40})
    padded = line.replace("unit_key=", "unit_key=" + "b" * 600)
    got = N.parse(padded)
    assert isinstance(got, N.Malformed) and "512" in got.reason


def test_registry_lists_every_kind():
    """Every kind and marker is registered; each committed example round-trips."""
    reg = N.registry()
    assert {k: v["version"] for k, v in reg["kinds"].items()} == KINDS
    for kind, entry in reg["kinds"].items():
        parsed = N.parse(entry["example"])
        assert not isinstance(parsed, N.Malformed), (kind, parsed)
        assert parsed.kind == kind and parsed.version == entry["version"]
        assert N.render(kind, parsed.fields) == entry["example"]
    for name in MARKERS:
        entry = reg["markers"][name]
        assert N.match_marker(name, entry["example"]) is not None, name


def test_v3_3_fields_registered():
    """Design C27 v3.3 fields, each with a type, each example round-tripping."""
    reg = N.registry()["kinds"]
    names = {k: {f["name"]: f for f in v["fields"]} for k, v in reg.items()}
    assert {"run", "reported", "ledger_sha256", "last_sync_attempt"} <= set(names["nm-status"])
    assert {"gen", "unemb", "construed_bytes"} <= set(names["nm-pass"])
    assert "reader_tools_sha256" in names["nm-reg"]
    assert {"harness", "model", "provider"} <= set(names["nm-construal"])
    for kind in names:
        for f in names[kind].values():
            assert f["type"] in N.TYPES, (kind, f)
    assert N.match_marker("answer_prefix", "[answer report_channel] Which channel?")


def test_render_refuses_what_parse_would_reject():
    """A writer cannot emit a line the reader would count malformed."""
    with pytest.raises(N.LineError):
        _reg(colour="blue")
    with pytest.raises(N.LineError):
        _reg(disabled="bogus")
    with pytest.raises(N.LineError):
        N.render("nm-reg", {"disabled": "none"})  # contract missing
    with pytest.raises(N.LineError):
        N.render("nm-unit", {"source_key": "code:pkg", "unit_key": "a | b"})
    with pytest.raises(N.LineError):
        N.render("nm-unit", {"source_key": "code:pkg", "unit_key": "a\nb"})
    with pytest.raises(N.LineError):
        N.render("nm-unit", {"source_key": "code:pkg", "unit_key": "x" * 600})


def test_render_orders_fields_by_registry():
    line = N.render("nm-reg", {"disabled": "auth", "contract": "2"})
    assert line == "nm-reg v2 | contract=2 | disabled=auth"


def test_typed_values_read_back_typed():
    line = N.render("nm-pass", {"unit": "https://g.example/resource/R-0000456789ab",
                                "rev": "1785322684000000", "coverage": "0/1785322684000000",
                                "sha256": SHA, "bytes": 42, "parts": "1:" + "b" * 64,
                                "complete": False, "gen": 0})
    p = N.parse(line)
    assert p.fields["bytes"] == 42 and p.fields["complete"] is False and p.fields["gen"] == 0


def test_unknown_kind_and_version_malformed():
    assert isinstance(N.parse("nm-zebra v1 | a=1"), N.Malformed)
    assert "version" in N.parse("nm-reg v1 | disabled=none").reason
    assert isinstance(N.parse("nm-reg v2"), N.Malformed)


def test_no_nm_line_is_absent_not_malformed():
    """A description without an nm- line has no machine line (the caller
    decides what that means: an untagged legacy registration, say)."""
    assert N.parse("Just a sentence.") is None
    assert N.parse(None) is None
    assert N.parse("") is None


def test_description_over_1kb_malformed():
    desc = "x" * 1100 + "\n" + _reg()
    got = N.parse(desc)
    assert isinstance(got, N.Malformed) and "1024" in got.reason


def test_outcome_and_brief_markers_match_the_shipped_renderers():
    """The registry's outcome and brief grammar agree with what
    verdict.render_outcome and planner.brief already emit."""
    v = verdict.Verdict("blocked", verdict.TRANSIENT, "the source did not answer", "step")
    out = verdict.render_outcome(v, 1)
    m = N.match_marker("outcome_verdict", out)
    assert m and m.group("cls") == "transient" and m.group("n") == "1"
    header = planner.brief("https://g.example/task/T-0000456789ab", "2.47.0").splitlines()[0]
    assert N.match_marker("brief_header", header)
    assert N.match_marker("outcome_running",
                          "[running] host=h1 v=2.47.0 list 2/7 | 1/7 t0=2026-11-01T10:00:00Z "
                          "pg=3 try=transient:1")
    assert N.match_marker("claim_marker", "[pass 0123abcd g0 claim 2 node evidence] quote")


def test_registry_file_is_strict_json_with_limits():
    raw = (ROOT / "neptune_memory" / "backfill" / "nm_lines.json").read_text()
    reg = json.loads(raw)
    assert reg["limits"] == {"line_bytes": 512, "fields": 16, "description_bytes": 1024,
                             "outcome_bytes": 512}
    for kind, entry in reg["kinds"].items():
        assert len(entry["fields"]) <= 16, kind
        assert [f["name"] for f in entry["fields"]] == list(
            dict.fromkeys(f["name"] for f in entry["fields"])), f"duplicate field in {kind}"



@pytest.mark.parametrize("value", [b"nm-reg v2 | contract=2 | disabled=none", 7,
                                   ["x", "nm-reg v2 | contract=2 | disabled=none"]])
def test_non_string_description_is_absent_not_a_crash(value):
    """parse never raises; a non-string description
    (bytes, a number, a multi-valued property) has no machine line."""
    assert N.parse(value) is None


@pytest.mark.parametrize("ch", ["\x0b", "\x0c", "\x1c", "\x85", "\u2028", "\u2029"])
def test_text_refuses_every_line_boundary(ch):
    """A text value may not hold any character
    str.splitlines() splits on, or the one-line carrier would break."""
    with pytest.raises(N.LineError):
        N.render("nm-unit", {"source_key": "code:pkg", "unit_key": f"a{ch}b"})


# ── every writer renders through the registry ──────────────────────────────

#: Rendered call sites in V2_CODE today: the writer's four record lines
#: (records.py: nm-unit, nm-pass, nm-construal, nm-manifest) and register's
#: nm-reg. The plan's ">= 6" also counts settle's nm-status, which does
#: not exist yet.
MIN_RENDER_SITES = 5
_LINE_LITERAL = __import__("re").compile(r"^nm-[a-z]+ v[0-9]+ \|")
#: Marker shapes and the one function each may be built in; each is checked
#: against the registry by test_outcome_and_brief_markers_match_the_shipped_renderers
#: (verdict, planner). The claim marker ``[pass ...]`` may be built nowhere
#: (claim descriptions are plain text); the registry keeps its shape so
#: coverage.prior_claims can drop it from claims written before.
_MARKER_PREFIXES = {"[pass ": set(), "requires neptune-memory >= ": {"brief"}}


def _v2_code():
    files = sorted((ROOT / "neptune_memory" / "backfill").rglob("*.py"))
    assert len(files) >= 14, [str(p) for p in files]
    return files


def _str_prefix(node):
    """The leading literal text of a str constant or an f-string."""
    import ast
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr) and node.values and isinstance(node.values[0], ast.Constant):
        return str(node.values[0].value)
    return None


def _scan(paths):
    """(render sites, problems) over ``paths``."""
    import ast
    kinds = N.registry()["kinds"]
    sites, problems = [], []
    for path in paths:
        tree = ast.parse(path.read_text())
        funcs = {}
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for sub in ast.walk(fn):
                    funcs.setdefault(id(sub), fn.name)
        rel = path.name
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                f = node.func
                name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
                owner = getattr(f.value, "id", None) if isinstance(f, ast.Attribute) else None
                if name == "render" and owner in ("nm_lines", "N") and node.args:
                    kind = node.args[0]
                    if not (isinstance(kind, ast.Constant) and kind.value in kinds):
                        problems.append(f"{rel}:{node.lineno} render kind is not a registry literal")
                        continue
                    if len(node.args) < 2 or not isinstance(node.args[1], ast.Dict):
                        problems.append(f"{rel}:{node.lineno} render fields are not a dict literal")
                        continue
                    allowed = {fd["name"] for fd in kinds[kind.value]["fields"]}
                    for k in node.args[1].keys:
                        if not (isinstance(k, ast.Constant) and k.value in allowed):
                            problems.append(f"{rel}:{node.lineno} {kind.value} field "
                                            f"{getattr(k, 'value', k)!r} not in the registry")
                    sites.append((rel, node.lineno, kind.value))
            text = _str_prefix(node) if isinstance(node, (ast.Constant, ast.JoinedStr)) else None
            if text is None:
                continue
            if _LINE_LITERAL.match(text) and rel != "nm_lines.py":
                problems.append(f"{rel}:{getattr(node, 'lineno', '?')} hand-written nm- line")
            if isinstance(node, ast.JoinedStr):
                for prefix, allowed_fns in _MARKER_PREFIXES.items():
                    if text.startswith(prefix) and funcs.get(id(node)) not in allowed_fns:
                        problems.append(f"{rel}:{node.lineno} marker {prefix!r} built outside "
                                        f"{sorted(allowed_fns)}")
    return sites, problems


def test_every_writer_field_in_registry():
    """D13 working carrier (C27): every ``nm-`` line a v2 writer emits is
    rendered by ``nm_lines.render(<kind literal>, {<literal keys>})`` with
    every key in that kind's registry entry; no v2 module hand-writes an
    ``nm-`` line; the brief marker is built only by ``planner.brief``, and the
    claim marker nowhere."""
    import ast
    sites, problems = _scan(_v2_code())
    assert not problems, problems
    assert len(sites) >= MIN_RENDER_SITES, sites
    assert {k for _f, _l, k in sites} >= {"nm-unit", "nm-pass", "nm-construal", "nm-manifest",
                                          "nm-reg"}
    # The scan is not vacuous: a planted bad call and a hand-written line fail it.
    bad = ROOT / "test" / "_bf2_nm_lines_fixture_tmp.py"
    try:
        bad.write_text('from neptune_memory.backfill import nm_lines\n'
                       'X = nm_lines.render("nm-pass", {"nope": 1})\n'
                       'Y = "nm-pass v2 | unit=x"\n'
                       'def f(a):\n    return f"[pass {a} g0 claim 1 node issue] "\n')
        _sites, found = _scan([bad])
        assert len(found) == 3, found
    finally:
        bad.unlink()
    assert ast  # imported for the scan
