# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The OSS gate ruleset and the private marker list never enter the public
tree (R5; threat T25; design 5.3, 9 "T25 / R5 ruleset").

The gate's ruleset is fetched at run time from a private location, and that
location (a bucket or a package) is a secret or variable held by the trusted
lanes, never a literal in a public file (R5a). GitHub compute never touches
the ruleset at all: no hosted role has a ruleset or bucket grant. So:

- no public file names a configured ruleset location;
- no workflow or composite action under ``.github/`` names a gate input
  (``NM_OSS_GATE_*``), a secret or variable about the ruleset or the marker
  list, or an ``s3://`` URI;
- no public file is a ruleset (the signed JSON the gate loads) or the private
  marker list, by name or by shape;
- when the operator's private marker list is available, no public file
  carries one of its markers.

Ruleset locations are never written here. The checks read them at run time
from ``NM_OSS_GATE_RULESET_LOCATIONS`` (bucket or package names separated by
commas, semicolons or white space) and from the bucket of an ``s3://`` URI in
``NM_OSS_GATE_RULESET`` or ``NM_OSS_GATE_SIG``. A failure prints the path and
line, or an opaque id, never the location or the marker (R5b).

The checks against the real tree's configured locations and markers live
in ``edition/test/test_ruleset_never_public_trusted.py``, which runs only
where those private inputs are provided (they are never in a public lane).
This file checks the scanners on planted fixtures and the real tree for the
shapes that need no private input.

Every planted name and marker below is synthetic and built at run time.

In a checkout that carries the export classifier (``ci/sync``) the public
files are those it classifies public under every combination of OD-7, OD-8
and OD-9 answers. In the published tree, which has no classifier, every
tracked file is public.
"""
import codecs
import functools
import hashlib
import itertools
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_key_scoping as ks  # noqa: E402  (shared tree and YAML helpers)

#: Operator-supplied ruleset locations (bucket or package names).
LOCATIONS_VAR = "NM_OSS_GATE_RULESET_LOCATIONS"
#: Gate inputs whose ``s3://`` bucket is a ruleset location.
URI_VARS = ("NM_OSS_GATE_RULESET", "NM_OSS_GATE_SIG")
#: The private marker list (same variable and default as the internal gate).
MARKERS_VAR = "NM_OSS_GATE_MARKERS"
MARKERS_DEFAULT = "~/.config/neptune-memory/oss-gate-markers"
#: Basename of the marker list; a tracked file of that name is a leak.
MARKERS_BASENAME = "oss-gate-markers"
#: Set to 1 in a lane that provides the location or the marker list: a
#: missing input then fails the check instead of skipping it.
REQUIRE_VAR = "NM_OSS_GATE_REQUIRE"
#: Shortest location name accepted: an S3 bucket name is at least 3 long.
MIN_LOCATION_LENGTH = 3
#: Bytes read per step of a name scan. Files of any size are scanned.
CHUNK_BYTES = 1 << 20

_S3_BUCKET = re.compile(r"^s3://([^/]+)", re.IGNORECASE)


# --- configuration ---------------------------------------------------------------


class Protected(list):
    """A list of configured locations or markers whose repr shows only its
    length, so ``pytest -l`` (which prints the locals of a failing frame)
    and assertion introspection cannot print a protected value."""

    def __repr__(self):
        return f"<{len(self)} protected values>"

    __str__ = __repr__


class ScanError(RuntimeError):
    """A scan over protected values raised. It carries only the function
    name and the exception type, never the value being scanned."""


def _opaque_errors(fn):
    """Run ``fn``; on any exception raise a ``ScanError`` instead, from a
    frame that holds no protected value. The scan loops hold a configured
    name or marker (and the file text around it) as plain locals, and
    ``pytest -l`` prints the locals of every frame in a traceback, so the
    original traceback must not reach it. ``pytest.fail`` and ``skip`` are
    BaseExceptions and pass through unchanged."""

    @functools.wraps(fn)
    def run(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as e:  # noqa: BLE001 -- re-raised below, opaquely
            kind = type(e).__name__
        # Outside the except block: no __context__, and no local holds a value.
        del args, kwargs
        raise ScanError(f"{fn.__name__} raised {kind}")

    return run


def location_names(env):
    """The configured ruleset locations in ``env``, deduplicated, casefolded.
    A name shorter than ``MIN_LOCATION_LENGTH`` is a misconfiguration (it
    would match almost every file), so it raises instead of scanning."""
    # ``env`` may be os.environ, which holds the locations, and ``pytest -l``
    # prints the locals of every frame in a traceback. So ``env`` is dropped
    # before this frame raises anything: a parse failure is caught here and
    # raised again as a fresh ScanError (no __context__, no inner frame)
    # only after ``del env``, and the too-short check runs after it too.
    failure = None
    try:
        out, too_short = _location_names(env)
    except ScanError as e:
        failure = str(e)  # the function name and exception type only
    del env
    if failure is not None:
        raise ScanError(failure)
    if too_short:
        raise ValueError(f"{LOCATIONS_VAR}: a name shorter than {MIN_LOCATION_LENGTH} characters")
    return out


@_opaque_errors
def _location_names(env):
    out, too_short = Protected(), False
    found = [n for n in re.split(r"[,;\s]+", env.get(LOCATIONS_VAR, "")) if n]
    found += [m.group(1) for var in URI_VARS if (m := _S3_BUCKET.match(env.get(var, "").strip()))]
    for n in found:
        too_short = too_short or len(n) < MIN_LOCATION_LENGTH
        if n.casefold() not in out:
            out.append(n.casefold())
    return out, too_short


def opaque_id(text):
    """The id a failure prints in place of a location or marker (the same
    form as the internal gate's private-marker rule ids)."""
    digest = hashlib.sha256(f"oss-gate:private-marker:v1\0{text.casefold()}".encode()).hexdigest()
    return "R" + digest[:8]


@_opaque_errors
def parse_markers(text):
    """Markers in the private list format: one per line, blank lines and
    ``#`` comments skipped, compared case-insensitively."""
    out = Protected()
    for raw in text.split("\n"):
        line = raw.strip()
        if line and not line.startswith("#") and line.casefold() not in out:
            out.append(line.casefold())
    return out


# --- checkers ----------------------------------------------------------------------


@_opaque_errors
def name_hits(text, names):
    """``[(line, opaque id)]`` for every configured name in ``text``,
    case-insensitive. The name itself is never returned."""
    folded = text.casefold()
    out = []
    for name in names:
        start = 0
        while (pos := folded.find(name, start)) != -1:
            out.append((folded.count("\n", 0, pos) + 1, opaque_id(name)))
            start = pos + 1
    return sorted(out)


@_opaque_errors
def stream_name_hits(chunks, names):
    """``name_hits`` over text that arrives in ``chunks`` (bytes), so a file
    of any size is scanned in bounded memory. A name split across two chunks
    is found once: each step keeps the last ``longest - 1`` characters of
    the previous one and counts only hits that end past them."""
    longest = max((len(n) for n in names), default=0)
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    tail, lines_before_tail, out = "", 0, []
    for chunk in itertools.chain(chunks, [None]):
        new = decoder.decode(b"", final=True) if chunk is None else decoder.decode(chunk)
        text = tail + new.casefold()
        for name in names:
            start = 0
            while (pos := text.find(name, start)) != -1:
                if pos + len(name) > len(tail):
                    out.append((lines_before_tail + text.count("\n", 0, pos) + 1, opaque_id(name)))
                start = pos + 1
        keep = max(longest - 1, 0)
        new_tail = text[len(text) - keep:] if keep else ""
        lines_before_tail += text.count("\n", 0, len(text) - len(new_tail))
        tail = new_tail
    return sorted(out)


# A gate input, or a secret or variable whose name is about the ruleset or
# the marker list. "ruleset" alone is not enough: the repository ruleset that
# requires checks on GitHub (a settings object, not the gate's ruleset) is
# named in workflow comments.
_GATE_INPUT = re.compile(r"\bNM_OSS_GATE_[A-Za-z0-9_]*")
_RULESET_WORD = re.compile(r"RULESET|MARKER|OSS_GATE|NM_OSS", re.IGNORECASE)
_RULESET_KEY = re.compile(r"ruleset|oss[_-]?gate[_-]?markers?", re.IGNORECASE)
# A location shape, checked on the raw text: comments included, since a
# comment in a public workflow or script is public text.
_LOCATION_SHAPES = (
    ("s3-uri", re.compile(r"\bs3://", re.IGNORECASE)),
    # Virtual-hosted and path-style S3 endpoints (bucket.s3.amazonaws.com,
    # bucket.s3-us-west-2..., s3.us-west-2.amazonaws.com), not sts or s3vectors.
    # The label class leaves out "-", so each separator has one reading: with
    # "-" in both, a run of dashes after "s3" backtracks exponentially.
    ("s3-url", re.compile(r"\bs3(?:[.-][a-z0-9]+)*\.amazonaws\.com(?:\.cn)?\b", re.IGNORECASE)),
    ("s3-arn", re.compile(r"\barn:aws[a-z-]*:s3:::", re.IGNORECASE)),
)


def _shape_hits(text):
    return [(text.count("\n", 0, m.start()) + 1, rule)
            for rule, rx in _LOCATION_SHAPES for m in rx.finditer(text)]


def workflow_hits(text, script=False):
    """``[(line, rule)]`` for every ruleset reference in a workflow or action
    (read as YAML: every scalar and key after aliases resolve, every
    ``${{ }}`` expression) or, with ``script``, in a script a workflow runs
    (read as raw text). A YAML comment carries no value GitHub evaluates, so
    only the location shapes are checked in comments. The location shapes are
    checked on the raw text and on every decoded scalar, so a YAML escape
    cannot hide one."""
    out = _shape_hits(text)
    if script:
        out += [(text.count("\n", 0, m.start()) + 1, "gate-input") for m in _GATE_INPUT.finditer(text)]
        return sorted(set(out))
    try:
        scalars, _ = ks.yaml_walk(text)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        return sorted(set(out + [((mark.line + 1) if mark else 1, "yaml-unparseable")]))
    for sc in scalars:
        # The raw-text pass covers comments; this one covers a value or key
        # whose YAML escapes (s3:\x2F/) decode to a location shape.
        out += [(sc.line_at(m.start()), rule) for rule, rx in _LOCATION_SHAPES for m in rx.finditer(sc.value)]
        out += [(sc.line_at(m.start()), "gate-input") for m in _GATE_INPUT.finditer(sc.value)]
        if sc.kind == "key" and _RULESET_KEY.search(sc.value):
            out.append((sc.line_at(), "ruleset-key"))
        exprs = ks.expressions(sc.value)
        if sc.kind == "if" and not exprs:
            exprs = [(0, sc.value)]
        for off, body in exprs:
            if not _RULESET_WORD.search(body):
                continue
            # The body with its string literals: a name can be built by
            # format() or indexed, so the literals count here.
            refs = ks.context_refs(body)
            out.append((sc.line_at(off), "ruleset-secret-or-var" if refs else "ruleset-expression"))
    return sorted(set(out))


def _strip_bom(data):
    return data[3:] if data.startswith(b"\xef\xbb\xbf") else data


def is_ruleset_shaped(data):
    """True when ``data`` parses as the gate's ruleset document: a JSON
    object with a ``rules`` list and ``classes`` or ``canaries`` (a UTF-8
    byte-order mark and leading space allowed)."""
    data = _strip_bom(data)
    if not data.lstrip().startswith(b"{"):
        return False
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    return (isinstance(doc, dict) and isinstance(doc.get("rules"), list)
            and ("classes" in doc or "canaries" in doc))


def artifact_problem(rel, data):
    """Why the file at ``rel`` is the marker list or a ruleset, or None."""
    if Path(rel).name.casefold() == MARKERS_BASENAME:
        return "marker-list-name"
    if is_ruleset_shaped(data):
        return "ruleset-shaped"
    return None


# --- the tree ----------------------------------------------------------------------


def _tracked(root=ROOT):
    try:
        out = subprocess.run(["git", "ls-files", "-z"], cwd=root, check=True,
                             capture_output=True).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    return [p for p in out.split("\0") if p]


public_files = ks.public_files


def _chunks(root, rel, chunk_bytes):
    """A tracked file's bytes as git publishes them, in chunks: a symlink is
    its target string (never the file it points to); a file of any size is
    read whole, one chunk at a time; anything else is empty."""
    path = root / rel
    if path.is_symlink():
        yield os.fsencode(os.readlink(path))
        return
    if not path.is_file():
        return
    with open(path, "rb") as f:
        while chunk := f.read(chunk_bytes):
            yield chunk


def scan_names(root, files, names, chunk_bytes=None):
    """``path:line: id`` for every configured location in ``files``."""
    found = []
    for rel in files:
        hits = stream_name_hits(_chunks(root, rel, chunk_bytes or CHUNK_BYTES), names)
        found += [f"{rel}:{line}: {rid}" for line, rid in hits]
    return found


def scan_artifacts(root, files):
    """``path: why`` for every file that is the marker list (checked by name
    first, before any read) or a ruleset (by shape)."""
    found = []
    for rel in files:
        if Path(rel).name.casefold() == MARKERS_BASENAME:
            found.append(f"{rel}: marker-list-name")
            continue
        chunks = _chunks(root, rel, CHUNK_BYTES)
        head = next(chunks, b"")
        if not _strip_bom(head).lstrip().startswith(b"{"):
            continue  # not JSON-object shaped: no need to read the rest
        if why := artifact_problem(rel, head + b"".join(chunks)):
            found.append(f"{rel}: {why}")
    return found


def github_files(root=ROOT):
    """Every YAML and Python file under ``.github/`` (workflows, composite
    actions, templates, the scripts workflows run; symlinks included) plus
    every ``action.yml`` anywhere in the tree."""
    return ks.workflow_files(root)


def tracked(root=ROOT):
    """The tracked paths of the checkout at ``root``."""
    return _tracked(root)


def markers_path():
    """Where the operator's private marker list is read from."""
    return os.path.expanduser(os.environ.get(MARKERS_VAR) or MARKERS_DEFAULT)


def assert_no_location(root, files, names):
    """Fail when a public file names a configured ruleset location. The
    failure lists ``path:line: id`` only."""
    assert len(files) > 100, f"only {len(files)} public files: the scan would pass vacuously"
    found = scan_names(root, files, names)
    assert found == [], "public files name a ruleset location:\n" + "\n".join(found)


def assert_no_marker(root, files, markers):
    """Fail when a public file carries a private marker (``path:line: id``)."""
    assert len(files) > 100, f"only {len(files)} public files: the scan would pass vacuously"
    found = scan_names(root, files, markers)
    assert found == [], "public files carry private markers:\n" + "\n".join(found)


def missing_input(why, env=None):
    """Skip a check whose private input is not configured here, or fail it
    when ``NM_OSS_GATE_REQUIRE=1``: a lane that is meant to provide the
    input must not pass by skipping (R5a)."""
    env = os.environ if env is None else env
    if env.get(REQUIRE_VAR, "").strip() == "1":
        pytest.fail(f"{why}, and {REQUIRE_VAR}=1 says this lane provides it")
    pytest.skip(why)


# --- the checkers on synthetic input ------------------------------------------------

# Synthetic locations and markers, built at run time.
_FAKE_BUCKET = "-".join(["synthetic", "ruleset", "bucket", "0000"])
_FAKE_PACKAGE = "Synthetic" + "Ruleset" + "Package"


def test_location_names_come_from_the_environment():
    env = {
        LOCATIONS_VAR: f" {_FAKE_PACKAGE} ,\n{_FAKE_BUCKET}\n",
        "NM_OSS_GATE_RULESET": f"s3://{_FAKE_BUCKET}/v3/ruleset.json",
        "NM_OSS_GATE_SIG": "/local/path/ruleset.sig",
    }
    assert location_names(env) == [_FAKE_PACKAGE.casefold(), _FAKE_BUCKET]
    assert location_names({}) == []
    assert location_names({"NM_OSS_GATE_SIG": f"s3://{_FAKE_BUCKET}2/k"}) == [_FAKE_BUCKET + "2"]
    assert location_names({"NM_OSS_GATE_SIG": f"S3://{_FAKE_BUCKET.upper()}/k"}) == [_FAKE_BUCKET]
    assert location_names({LOCATIONS_VAR: f"{_FAKE_BUCKET} {_FAKE_PACKAGE};x{_FAKE_BUCKET}\t"}) == [
        _FAKE_BUCKET, _FAKE_PACKAGE.casefold(), "x" + _FAKE_BUCKET]


def test_a_too_short_location_name_is_refused():
    with pytest.raises(ValueError) as e:
        location_names({LOCATIONS_VAR: "ab"})
    assert "ab" not in str(e.value).replace(LOCATIONS_VAR, "")


@pytest.mark.parametrize("text", [
    f"bucket = {_FAKE_BUCKET}",
    f"aws s3 cp s3://{_FAKE_BUCKET.upper()}/r.json .",
    f'  "package": "{_FAKE_PACKAGE}",',
    f"see {_FAKE_PACKAGE.lower()}-1.0",
])
def test_checker_finds_a_planted_location(text):
    hits = name_hits(text, location_names({LOCATIONS_VAR: f"{_FAKE_BUCKET},{_FAKE_PACKAGE}"}))
    assert hits, text


def test_a_finding_prints_an_opaque_id_never_the_location():
    names = location_names({LOCATIONS_VAR: _FAKE_BUCKET})
    hits = name_hits(f"a\nb\nx {_FAKE_BUCKET} y\n", names)
    assert hits == [(3, opaque_id(_FAKE_BUCKET))]
    assert _FAKE_BUCKET not in repr(hits)


@pytest.mark.parametrize("text,rule", [
    ("        env:\n          NM_OSS_GATE_RULESET: x\n", "gate-input"),
    ("      run: oss-gate --ruleset \"$NM_OSS_GATE_RULESET\"\n", "gate-input"),
    ("      R: ${{ secrets.GATE_RULESET_URI }}\n", "ruleset-secret-or-var"),
    ("      M: ${{ vars.oss_gate_markers }}\n", "ruleset-secret-or-var"),
    ("      ruleset_bucket: anything\n", "ruleset-key"),
    ("        - 'ruleset-uri': y\n", "ruleset-key"),
    ("      run: aws s3 cp S3://anything/key .\n", "s3-uri"),
    ("      L: ${{ vars['GATE_RULESET_LOCATION'] }}\n", "ruleset-secret-or-var"),
    ("      L: ${{ secrets['OSS_GATE_MARKERS'] }}\n", "ruleset-secret-or-var"),
    ("      N: ${{ format('NM_OSS_{0}', 'GATE_RULESET') }}\n", "ruleset-expression"),
    ("      CFG: {ruleset_uri: x}\n", "ruleset-key"),
    ("jobs:\n  a:\n    env: {NM_OSS_GATE_SIG: x}\n", "gate-input"),
    (f"      U: https://{_FAKE_BUCKET}.s3.amazonaws.com/ruleset.json\n", "s3-url"),
    (f"      U: https://{_FAKE_BUCKET}.S3-us-west-2.amazonaws.com/k\n", "s3-url"),
    ("      U: https://s3.us-west-2.amazonaws.com/b/k\n", "s3-url"),
    (f"      A: arn:aws:s3:::{_FAKE_BUCKET}\n", "s3-arn"),
    # A comment in a public workflow is public text.
    (f"      run: |\n        # s3://{_FAKE_BUCKET}/r.json\n", "s3-uri"),
    (f"# fetch s3://{_FAKE_BUCKET}/r.json\n", "s3-uri"),
    ("a: [\n", "yaml-unparseable"),
    # An alias used as an if: value is an expression there.
    ("x: &a vars.NM_RULESET_X == 'y'\njobs:\n  a:\n    if: *a\n", "ruleset-secret-or-var"),
    # A YAML escape spells a location shape in a value or a key.
    ('      S: "s3:\\x2F/b/k"\n', "s3-uri"),
    ('      "arn:aws:s3:\\x3A:b": x\n', "s3-arn"),
])
def test_workflow_checker_finds_a_planted_reference(text, rule):
    assert rule in {r for _, r in workflow_hits(text)}, text


@pytest.mark.parametrize("text,rule", [
    ('ruleset = os.environ["NM_OSS_GATE_RULESET"]\n', "gate-input"),
    (f'URL = "s3://{_FAKE_BUCKET}/r.json"\n', "s3-uri"),
    (f"# https://{_FAKE_BUCKET}.s3.amazonaws.com/\n", "s3-url"),
])
def test_script_checker_finds_a_planted_reference(text, rule):
    assert rule in {r for _, r in workflow_hits(text, script=True)}, text


@pytest.mark.parametrize("text", [
    "# ruleset 26510117 requires these checks by name\n",
    "    # the OSS gate stays the required check; NM_OSS_GATE_RULESET never here\n",
    "      run: python .github/scripts/public_lint.py\n",
    "      NM_GH_QUEUE_ROLE_ARN: ${{ secrets.NM_GH_QUEUE_ROLE_ARN }}\n",
    "      run: curl \"$URL&audience=sts.amazonaws.com\"\n",
    "      run: echo s3vectors.us-east-1.amazonaws.com\n",
])
def test_workflow_checker_passes_unrelated_text(text):
    assert workflow_hits(text) == [], text


@pytest.mark.parametrize("text", [
    "s3" + "-" * 5000 + "!",
    "# s3 " + "-" * 5000 + "\n",
    "s3" + "-a" * 5000 + "!",
])
def test_the_s3_url_shape_scans_a_long_dash_run_quickly(text):
    # The s3-url pattern once backtracked exponentially on "s3" followed by
    # dashes; a comment divider like this would hang the gate.
    rx = dict(_LOCATION_SHAPES)["s3-url"]
    start = time.perf_counter()
    assert rx.search(text) is None
    assert workflow_hits(text, script=True) == []
    assert time.perf_counter() - start < 1.0


@pytest.mark.parametrize("host,hit", [
    (f"{_FAKE_BUCKET}.s3.amazonaws.com", True),
    (f"{_FAKE_BUCKET}.S3-us-west-2.amazonaws.com", True),
    ("s3.us-west-2.amazonaws.com", True),
    ("s3.dualstack.us-east-1.amazonaws.com", True),
    ("s3vectors.us-east-1.amazonaws.com", False),
    ("sts.amazonaws.com", False),
])
def test_the_s3_url_shape_keeps_its_matches(host, hit):
    rx = dict(_LOCATION_SHAPES)["s3-url"]
    assert bool(rx.search(f"https://{host}/k")) is hit, host


def _ruleset_doc():
    return json.dumps({"canaries": [], "classes": ["internal-name"],
                       "rules": [{"id": "R00000000", "class": "internal-name", "pattern": "x"}]})


@pytest.mark.parametrize("rel,data,why", [
    ("docs/oss-gate-markers", b"SyntheticMarkerOne\n", "marker-list-name"),
    ("x/OSS-GATE-MARKERS", b"", "marker-list-name"),
    ("ci/gate/rules.json", None, "ruleset-shaped"),
    ("ci/gate/rules.txt", None, "ruleset-shaped"),
    ("ci/gate/bom.json", b"\xef\xbb\xbf", "ruleset-shaped"),
    ("ci/gate/ws.json", b"\n  ", "ruleset-shaped"),
])
def test_artifact_checker_finds_a_planted_ruleset_or_marker_list(rel, data, why):
    doc = _ruleset_doc().encode()
    if data is None:
        data = doc
    elif why == "ruleset-shaped":
        data += doc  # a prefix (a BOM, leading space) before the ruleset
    assert artifact_problem(rel, data) == why


@pytest.mark.parametrize("data", [
    b'{"rules": "not a list", "classes": []}',
    b'{"rules": []}',
    b'[{"rules": [], "classes": []}]',
    b"not json {",
    b"\xff\xfe{",
])
def test_artifact_checker_passes_other_files(data):
    assert artifact_problem("a/b.json", data) is None


def test_a_missing_input_skips_by_default():
    with pytest.raises(pytest.skip.Exception):
        missing_input("no ruleset location configured", env={})


@pytest.mark.parametrize("value", ["1", " 1\n"])
def test_a_missing_input_fails_when_the_lane_requires_it(value):
    with pytest.raises(pytest.fail.Exception) as e:
        missing_input("no ruleset location configured", env={REQUIRE_VAR: value})
    assert REQUIRE_VAR in str(e.value)


def _git_tree(tmp_path, files):
    for rel, data in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    return _tracked(tmp_path)


# --- the tree ----------------------------------------------------------------------


def test_location_scan_finds_a_planted_location(tmp_path):
    """The scan finds a location planted in a tracked file of a fixture tree.
    The real tree is scanned with the configured names where they are
    provided, by edition/test/test_ruleset_never_public_trusted.py."""
    planted = tmp_path / "planted"
    tracked = _git_tree(planted, {
        "README.md": b"clean\n",
        "ci/notes.md": f"fetch from s3://{_FAKE_BUCKET}/v1\n".encode(),
    })
    names = location_names({LOCATIONS_VAR: _FAKE_BUCKET})
    assert scan_names(planted, tracked, names) == [f"ci/notes.md:1: {opaque_id(_FAKE_BUCKET)}"]


def test_an_escaped_s3_uri_in_a_workflow_fixture_is_found(tmp_path):
    wf = tmp_path / ".github" / "workflows" / "esc.yml"
    wf.parent.mkdir(parents=True)
    wf.write_text(ks.ESCAPED_WORKFLOW)
    assert "s3://" not in wf.read_text().casefold()
    files = github_files(tmp_path)
    assert files == [wf]
    assert (7, "s3-uri") in workflow_hits(ks.read_text(wf))


def test_no_workflow_names_the_ruleset_or_a_gate_input():
    files = github_files()
    assert any(f.parent.name == "workflows" for f in files), "no workflow found: the scan would pass vacuously"
    found = []
    for f in files:
        hits = workflow_hits(ks.read_text(f), script=f.suffix.casefold() == ".py")
        found += [f"{f.relative_to(ROOT)}:{line}: {rule}" for line, rule in hits]
    assert found == [], "workflows reference the ruleset:\n" + "\n".join(found)


def test_no_public_file_is_a_ruleset_or_the_marker_list(tmp_path):
    planted = tmp_path / "planted"
    tracked = _git_tree(planted, {
        "README.md": b"clean\n",
        "conf/oss-gate-markers": b"SyntheticMarkerOne\n",
        "conf/r.json": _ruleset_doc().encode(),
    })
    assert scan_artifacts(planted, tracked) == [
        "conf/oss-gate-markers: marker-list-name", "conf/r.json: ruleset-shaped"]

    files = public_files(_tracked())
    assert len(files) > 100, f"only {len(files)} public files: the scan would pass vacuously"
    found = scan_artifacts(ROOT, files)
    assert found == [], "a ruleset or the marker list is public:\n" + "\n".join(found)


def test_a_symlink_is_checked_by_name_and_by_its_target(tmp_path):
    planted = tmp_path / "planted"
    (planted / "docs").mkdir(parents=True)
    (planted / "README.md").write_bytes(b"clean\n")
    (planted / "docs" / "oss-gate-markers").symlink_to("nowhere")
    (planted / "docs" / "link").symlink_to(_FAKE_BUCKET)
    tracked = _git_tree(planted, {})
    assert "docs/oss-gate-markers: marker-list-name" in scan_artifacts(planted, tracked)
    names = location_names({LOCATIONS_VAR: _FAKE_BUCKET})
    assert scan_names(planted, tracked, names) == [f"docs/link:1: {opaque_id(_FAKE_BUCKET)}"]


def test_a_large_file_is_scanned_not_skipped(tmp_path):
    planted = tmp_path / "planted"
    planted.mkdir()
    with open(planted / "big.txt", "wb") as f:
        f.write(b"x" * (17 * 1024 * 1024) + b"\n" + _FAKE_BUCKET.encode() + b"\n")
    tracked = _git_tree(planted, {})
    names = location_names({LOCATIONS_VAR: _FAKE_BUCKET})
    assert scan_names(planted, tracked, names) == [f"big.txt:2: {opaque_id(_FAKE_BUCKET)}"]


@pytest.mark.parametrize("cut", [1, 5, 12, len(_FAKE_BUCKET) - 1])
def test_a_name_across_a_chunk_boundary_is_found_once(tmp_path, cut):
    planted = tmp_path / "planted"
    head = b"a\n" + b"y" * (64 - 2 - cut)
    tracked = _git_tree(planted, {"f.txt": head + _FAKE_BUCKET.upper().encode() + b"\n"})
    names = location_names({LOCATIONS_VAR: _FAKE_BUCKET})
    assert scan_names(planted, tracked, names, chunk_bytes=64) == [
        f"f.txt:2: {opaque_id(_FAKE_BUCKET)}"]


_SHOWLOCALS_CHILD = '''
import os, sys
sys.path.insert(0, {ci!r})
import test_ruleset_never_public as scan

def test_location():
    names = scan.location_names(os.environ)
    files = scan.tracked(scan.Path({tree!r}))
    scan.assert_no_location(scan.Path({tree!r}), files * 101, names)

def test_marker():
    with open(os.environ["NM_OSS_GATE_MARKERS"], encoding="utf-8") as f:
        markers = scan.parse_markers(f.read())
    files = scan.tracked(scan.Path({tree!r}))
    scan.assert_no_marker(scan.Path({tree!r}), files * 101, markers)
'''


# The same two cases with the scan forced to raise once a name is bound
# (opaque_id runs on each hit, inside the scan loops).
_RAISING_CHILD = _SHOWLOCALS_CHILD + '''

def _boom(*_):
    raise RuntimeError("forced mid-scan")


import pytest


@pytest.fixture(autouse=True)
def _raise_mid_scan(monkeypatch):
    monkeypatch.setattr(scan, "opaque_id", _boom)
'''


# The same two cases with the name parsing forced to raise while
# location_names holds ``env`` (os.environ, which carries the location).
_RAISING_NAMES_CHILD = _SHOWLOCALS_CHILD + '''

class _Boom(list):
    def __init__(self, *_):
        raise RuntimeError("forced in location parsing")


import pytest


@pytest.fixture(autouse=True)
def _raise_in_location_names(monkeypatch):
    monkeypatch.setattr(scan, "Protected", _Boom)
'''


@pytest.mark.parametrize("child_src,expect_ids",
                         [(_SHOWLOCALS_CHILD, True), (_RAISING_CHILD, False), (_RAISING_NAMES_CHILD, False)],
                         ids=["assertion", "exception-mid-scan", "exception-in-location-names"])
def test_a_failure_shows_no_location_or_marker_even_with_showlocals(tmp_path, child_src, expect_ids):
    """``pytest -l`` prints every local of a failing frame; the configured
    names and markers must not be among what it can print, whether the scan
    fails its assertion or raises part way through."""
    marker = "Synthetic" + "Private" + "Marker" + "Nine"
    tree = tmp_path / "tree"
    _git_tree(tree, {"a.md": f"{_FAKE_BUCKET} {marker}\n".encode()})
    (tmp_path / "markers").write_text(marker + "\n")
    child = tmp_path / "test_child.py"
    child.write_text(child_src.format(ci=str(Path(__file__).resolve().parent), tree=str(tree)))
    env = {k: v for k, v in os.environ.items() if not k.startswith("NM_OSS_GATE_")}
    env.update({LOCATIONS_VAR: _FAKE_BUCKET, MARKERS_VAR: str(tmp_path / "markers"),
                "PYTHONDONTWRITEBYTECODE": "1"})
    r = subprocess.run([sys.executable, "-m", "pytest", str(child), "-l", "-vv", "-p", "no:cacheprovider",
                        "-o", "addopts=", "--rootdir", str(tmp_path)],
                       cwd=tmp_path, env=env, capture_output=True, text=True, timeout=300)
    out = (r.stdout + r.stderr).casefold()
    assert "2 failed" in out, out[-3000:]
    if expect_ids:
        assert opaque_id(_FAKE_BUCKET).casefold() in out and opaque_id(marker).casefold() in out
    else:
        assert "scanerror" in out and "runtimeerror" in out, out[-3000:]
    assert _FAKE_BUCKET not in out and marker.casefold() not in out, "a protected value was printed"


def test_marker_checker_finds_a_planted_marker(tmp_path):
    marker = "Synthetic" + "Private" + "Marker" + "Seven"
    planted = tmp_path / "planted"
    tracked = _git_tree(planted, {"a.py": f"x = '{marker.lower()}'\n".encode()})
    assert scan_names(planted, tracked, parse_markers(f"# list\n\n{marker}\n")) == [
        f"a.py:1: {opaque_id(marker)}"]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
