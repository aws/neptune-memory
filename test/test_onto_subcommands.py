#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Subcommand tests for bin/onto-induction.

Tests the CLI interface by invoking bin/onto-induction via subprocess.
No graph container needed. Requires rdflib ([ontology] dep group).

Run: python3 test/test_onto_subcommands.py
  or: pytest test/test_onto_subcommands.py -v
"""
import json, os, subprocess, sys, tempfile

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "bin", "onto-induction")

# Skip if script doesn't exist yet (RED phase)
if not os.path.isfile(SCRIPT):
    if "pytest" in sys.modules or "py.test" in sys.argv[0:1]:
        import pytest
        pytest.skip("bin/onto-induction not yet implemented", allow_module_level=True)

def run(args, input_text=None):
    """Run bin/onto-induction with args, return CompletedProcess."""
    return subprocess.run(
        [sys.executable, SCRIPT] + args,
        capture_output=True, text=True, timeout=30,
        input=input_text,
    )

# ── Canned inputs ────────────────────────────────────────────────────

CLEAN_RAW = """\
class|superclass|label|comment
Transaction|NONE|Transaction|A unit of work
ReadTransaction|Transaction|Read Transaction|Read-only

property|type|domain|range|label|comment
hasState|object|Transaction|TransactionState|Has State|Lifecycle state
"""

PARSED_JSON = json.dumps({
    "classes": [
        {"class": "Transaction", "superclass": "", "label": "Transaction", "comment": "A unit of work"},
        {"class": "ReadTransaction", "superclass": "Transaction", "label": "Read Transaction", "comment": "Read-only"},
    ],
    "properties": [
        {"property": "hasState", "type": "object", "domain": "Transaction",
         "range": "TransactionState", "label": "Has State", "comment": "Lifecycle state"},
    ]
})

GOOD_TTL = """\
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ind: <http://test.example.org/onto#> .

ind:Transaction a owl:Class ; rdfs:label "Transaction" .
ind:ReadTransaction a owl:Class ; rdfs:subClassOf ind:Transaction ; rdfs:label "Read Transaction" .
"""

BAD_TTL = "this is not valid turtle @#$%"

EMPTY_ALIGNMENT = json.dumps({"collisions": [], "near_misses": []})

# ── Helper: write temp file ──────────────────────────────────────────

def tmpwrite(content, suffix=".txt"):
    f = tempfile.NamedTemporaryFile(mode="w", suffix=suffix, delete=False)
    f.write(content)
    f.close()
    return f.name

# ── S01: extract-parse clean ─────────────────────────────────────────

def test_extract_parse_clean():
    """S01: Clean LLM output produces valid parsed JSON."""
    inpath = tmpwrite(CLEAN_RAW)
    outpath = tmpwrite("", suffix=".json")
    try:
        r = run(["extract-parse", "--input", inpath, "--output", outpath])
        assert r.returncode == 0, f"Expected exit 0, got {r.returncode}: {r.stderr}"
        with open(outpath) as f:
            data = json.load(f)
        assert len(data["classes"]) == 2
        assert len(data["properties"]) == 1
        assert data["classes"][0]["class"] == "Transaction"
    finally:
        os.unlink(inpath)
        os.unlink(outpath)

# ── S02: extract-parse empty input ───────────────────────────────────

def test_extract_parse_empty():
    """S02: Empty input produces empty lists (graceful, not error)."""
    inpath = tmpwrite("")
    outpath = tmpwrite("", suffix=".json")
    try:
        r = run(["extract-parse", "--input", inpath, "--output", outpath])
        assert r.returncode == 0
        with open(outpath) as f:
            data = json.load(f)
        assert data["classes"] == []
        assert data["properties"] == []
    finally:
        os.unlink(inpath)
        os.unlink(outpath)

# ── S03: extract-parse nonexistent file ──────────────────────────────

def test_extract_parse_no_file():
    """S03: Nonexistent input file → exit 1."""
    r = run(["extract-parse", "--input", "/nonexistent/file.txt", "--output", "/dev/null"])
    assert r.returncode == 1

# ── S04: assemble basic ─────────────────────────────────────────────

def test_assemble_basic():
    """S04: Parsed JSON assembles into valid Turtle."""
    inpath = tmpwrite(PARSED_JSON, suffix=".json")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        r = run(["assemble", "--input", inpath, "--output", outpath, "--namespace", "http://test.example.org/onto#"])
        assert r.returncode == 0, f"Expected exit 0: {r.stderr}"
        with open(outpath) as f:
            content = f.read()
        assert "owl:Class" in content
        assert "Transaction" in content
    finally:
        os.unlink(inpath)
        os.unlink(outpath)

# ── S05: assemble with namespace ─────────────────────────────────────

def test_assemble_with_namespace():
    """S05: --namespace flag changes the ontology IRI."""
    inpath = tmpwrite(PARSED_JSON, suffix=".json")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        r = run(["assemble", "--input", inpath, "--output", outpath, "--namespace", "http://test.example.org/onto#",
                 "--namespace", "http://example.org/test#"])
        assert r.returncode == 0
        with open(outpath) as f:
            content = f.read()
        assert "http://example.org/test#" in content
    finally:
        os.unlink(inpath)
        os.unlink(outpath)

# ── S06: assemble bad JSON ───────────────────────────────────────────

def test_assemble_bad_json():
    """S06: Invalid JSON input → exit 1."""
    inpath = tmpwrite("not valid json {{{", suffix=".json")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        r = run(["assemble", "--input", inpath, "--output", outpath, "--namespace", "http://test.example.org/onto#"])
        assert r.returncode == 1
    finally:
        os.unlink(inpath)
        os.unlink(outpath)

# ── S07: validate clean ─────────────────────────────────────────────

def test_validate_clean():
    """S07: Valid Turtle → exit 0, parse_ok=true."""
    inpath = tmpwrite(GOOD_TTL, suffix=".ttl")
    try:
        r = run(["validate", "--input", inpath, "--json"])
        assert r.returncode == 0
        report = json.loads(r.stdout)
        assert report["parse_ok"] is True
    finally:
        os.unlink(inpath)

# ── S08: validate bad ────────────────────────────────────────────────

def test_validate_bad():
    """S08: Invalid Turtle → exit 1, parse_ok=false."""
    inpath = tmpwrite(BAD_TTL, suffix=".ttl")
    try:
        r = run(["validate", "--input", inpath, "--json"])
        assert r.returncode == 1
        report = json.loads(r.stdout)
        assert report["parse_ok"] is False
    finally:
        os.unlink(inpath)

# ── S09: validate counts ────────────────────────────────────────────

def test_validate_counts():
    """S09: Validate reports correct class/property counts."""
    inpath = tmpwrite(GOOD_TTL, suffix=".ttl")
    try:
        r = run(["validate", "--input", inpath, "--json"])
        assert r.returncode == 0
        report = json.loads(r.stdout)
        assert report["classes"] == 2
    finally:
        os.unlink(inpath)

# ── S10: align-apply merge ───────────────────────────────────────────

def test_align_apply_merge():
    """S10: Alignment with merge action merges equivalent entities."""
    # Input has both Transaction and ReadTransaction — merge ReadTransaction into Transaction
    alignment = json.dumps({
        "collisions": [],
        "near_misses": [
            {"entity_a": "ind:ReadTransaction", "entity_b": "ind:Transaction",
             "classification": "EQUIVALENT", "action": "merge"}
        ]
    })
    align_path = tmpwrite(alignment, suffix=".json")
    ttl_a = tmpwrite(GOOD_TTL, suffix=".ttl")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        r = run(["align-apply", "--alignment", align_path,
                 "--input", ttl_a, "--output", outpath, "--json"])
        assert r.returncode == 0, f"Expected exit 0: {r.stderr}"
        report = json.loads(r.stdout)
        assert report.get("merges", 0) >= 1, f"Expected at least 1 merge, got: {report}"
        with open(outpath) as f:
            content = f.read()
        # After merge, ReadTransaction should have owl:equivalentClass to Transaction
        assert "equivalentClass" in content or "sameAs" in content, \
            f"Expected equivalentClass/sameAs in output, got: {content[:200]}"
    finally:
        os.unlink(align_path)
        os.unlink(ttl_a)
        os.unlink(outpath)

# ── S11: align-apply empty ───────────────────────────────────────────

def test_align_apply_empty():
    """S11: Empty alignment report → passthrough."""
    align_path = tmpwrite(EMPTY_ALIGNMENT, suffix=".json")
    ttl_path = tmpwrite(GOOD_TTL, suffix=".ttl")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        r = run(["align-apply", "--alignment", align_path,
                 "--input", ttl_path, "--output", outpath])
        assert r.returncode == 0
        with open(outpath) as f:
            content = f.read()
        assert "Transaction" in content  # Content preserved
    finally:
        os.unlink(align_path)
        os.unlink(ttl_path)
        os.unlink(outpath)

# ── S12: missing rdflib ─────────────────────────────────────────────
# Difficult to test without actually uninstalling rdflib.
# We verify that exit 2 is documented behavior by testing exit codes.

# ── S18: discover basic ───────────────────────────────────────────────

def test_discover_basic():
    """S18: Discover finds files and deduplicates."""
    # Create a temp directory with some test files
    import shutil
    tmpdir = tempfile.mkdtemp()
    try:
        # Create test files
        for name in ["doc1.md", "doc2.md", "doc3.md"]:
            with open(os.path.join(tmpdir, name), "w") as f:
                f.write(f"# Document {name}\n" + "x" * 2000)
        # Create a duplicate
        shutil.copy(os.path.join(tmpdir, "doc1.md"), os.path.join(tmpdir, "doc1_copy.md"))
        outpath = os.path.join(tmpdir, "manifest.json")
        r = run(["discover", "--source-dirs", tmpdir, "--glob", "*.md",
                 "--min-size", "100", "--output", outpath, "--json"])
        assert r.returncode == 0, f"Expected exit 0: {r.stderr}"
        stats = json.loads(r.stdout)
        assert stats["found"] == 4  # 3 originals + 1 copy
        assert stats["unique"] == 3  # deduped
        assert stats["deduped"] == 1
        with open(outpath) as f:
            manifest = json.load(f)
        assert len(manifest["files"]) == 3
    finally:
        shutil.rmtree(tmpdir)

def test_discover_no_files():
    """S19: Discover with no matching files → exit 1."""
    tmpdir = tempfile.mkdtemp()
    try:
        outpath = os.path.join(tmpdir, "manifest.json")
        r = run(["discover", "--source-dirs", tmpdir, "--glob", "*.md",
                 "--output", outpath])
        assert r.returncode == 1
    finally:
        os.rmdir(tmpdir)

def test_discover_bad_dir():
    """S20: Discover with nonexistent directory → exit 1."""
    r = run(["discover", "--source-dirs", "/nonexistent/dir",
             "--output", "/dev/null"])
    assert r.returncode == 1

# ── S20b: discover excludes by path component, not substring ─

def test_discover_exclude_substring():
    """S20b: Exclude patterns match path components, not substrings.

    Regression: '.git' used to match 'staging.github.md' and 'build' matched
    'rebuild.md' because the old code did `if any(ex in f ...)` — substring
    matching on the full path string.  The fix splits the path into components.
    """
    import shutil
    tmpdir = tempfile.mkdtemp()
    try:
        # Dirs that SHOULD be excluded (path components match exclude patterns)
        git_dir = os.path.join(tmpdir, ".git")
        build_dir = os.path.join(tmpdir, "build")
        os.makedirs(git_dir)
        os.makedirs(build_dir)
        with open(os.path.join(git_dir, "config.md"), "w") as f:
            f.write("x" * 2000)
        with open(os.path.join(build_dir, "output.md"), "w") as f:
            f.write("x" * 2000)

        # Files that should NOT be excluded (substring overlap, but not a component match)
        for name in ["staging.github.md", "rebuild.md", "builder-hub.md"]:
            with open(os.path.join(tmpdir, name), "w") as f:
                f.write(f"# {name}\n" + "x" * 2000)

        outpath = os.path.join(tmpdir, "manifest.json")
        r = run(["discover", "--source-dirs", tmpdir, "--glob", "**/*.md",
                 "--min-size", "100", "--output", outpath, "--json"])
        assert r.returncode == 0, f"Expected exit 0: {r.stderr}"
        stats = json.loads(r.stdout)
        with open(outpath) as f:
            manifest = json.load(f)
        paths = [entry["path"] for entry in manifest["files"]]
        basenames = [os.path.basename(p) for p in paths]

        # These must be INCLUDED (not false-positive excluded)
        assert "staging.github.md" in basenames, (
            f"staging.github.md should NOT be excluded (substring '.git' != component '.git'). "
            f"Found: {basenames}")
        assert "rebuild.md" in basenames, (
            f"rebuild.md should NOT be excluded (substring 'build' != component 'build'). "
            f"Found: {basenames}")
        assert "builder-hub.md" in basenames, (
            f"builder-hub.md should NOT be excluded. Found: {basenames}")

        # These must be EXCLUDED (their parent dir IS an excluded component)
        assert "config.md" not in basenames, (
            f".git/config.md should be excluded. Found: {basenames}")
        assert "output.md" not in basenames, (
            f"build/output.md should be excluded. Found: {basenames}")
    finally:
        shutil.rmtree(tmpdir)


def test_discover_exclude_component():
    """S20c: 'build' dir excluded, 'builder' dir NOT excluded (component match, not prefix match).

    Regression: 'build' substring appeared inside 'builder', causing
    builder/ contents to be false-positive excluded.  The fix checks
    path components, not substrings.
    """
    import shutil
    tmpdir = tempfile.mkdtemp()
    try:
        # build dir → EXCLUDED (exact component match)
        build_dir = os.path.join(tmpdir, "build")
        os.makedirs(build_dir)
        with open(os.path.join(build_dir, "artifact.md"), "w") as f:
            f.write("x" * 2000)

        # builder dir → NOT excluded (different component, even though 'build' is a substring)
        builder_dir = os.path.join(tmpdir, "builder")
        os.makedirs(builder_dir)
        with open(os.path.join(builder_dir, "guide.md"), "w") as f:
            f.write("x" * 2000)

        outpath = os.path.join(tmpdir, "manifest.json")
        r = run(["discover", "--source-dirs", tmpdir, "--glob", "**/*.md",
                 "--min-size", "100", "--output", outpath, "--json"])
        assert r.returncode == 0, f"Expected exit 0: {r.stderr}"
        with open(outpath) as f:
            manifest = json.load(f)
        paths = [entry["path"] for entry in manifest["files"]]
        basenames = [os.path.basename(p) for p in paths]

        # builder/guide.md should be INCLUDED
        assert "guide.md" in basenames, (
            f"builder/guide.md should NOT be excluded ('builder' != 'build' as component). "
            f"Found: {basenames}")

        # build/artifact.md should be EXCLUDED
        assert "artifact.md" not in basenames, (
            f"build/artifact.md should be excluded. Found: {basenames}")
    finally:
        shutil.rmtree(tmpdir)


# ── S21: unify basic ─────────────────────────────────────────────────

def test_unify_basic():
    """S21: Unify merges multiple Turtle files."""
    ttl_a = tmpwrite(GOOD_TTL, suffix=".ttl")
    ttl_b = tmpwrite("""
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ind: <http://test.example.org/onto#> .

ind:WAL a owl:Class ; rdfs:label "Write-Ahead Log" .
ind:LogEntry a owl:Class ; rdfs:subClassOf ind:WAL ; rdfs:label "Log Entry" .
ind:containsEntry a owl:ObjectProperty ; rdfs:domain ind:WAL ; rdfs:range ind:LogEntry ; rdfs:label "Contains Entry" .
""", suffix=".ttl")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        r = run(["unify", "--namespace", "http://test.example.org/onto#", "--input", ttl_a, ttl_b, "--output", outpath, "--json"])
        assert r.returncode == 0, f"Expected exit 0: {r.stderr}"
        stats = json.loads(r.stdout)
        assert stats["classes"] >= 4  # Transaction, ReadTransaction, WAL, LogEntry + auto-declared
        assert stats["input_files"] == 2
        # Verify output is valid Turtle
        r2 = run(["validate", "--input", outpath, "--json"])
        assert r2.returncode == 0
        report = json.loads(r2.stdout)
        assert report["parse_ok"] is True
    finally:
        os.unlink(ttl_a)
        os.unlink(ttl_b)
        os.unlink(outpath)

def test_unify_with_alignment():
    """S22: Unify with alignment report applies actions."""
    # Both entities must exist in the graph for the merge guard
    ttl_content = """\
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ind: <http://test.example.org/onto#> .

ind:Transaction a owl:Class ; rdfs:label "Transaction" .
ind:ReadTransaction a owl:Class ; rdfs:subClassOf ind:Transaction ; rdfs:label "Read Transaction" .
ind:Txn a owl:Class ; rdfs:label "Txn" .
"""
    ttl_path = tmpwrite(ttl_content, suffix=".ttl")
    alignment = json.dumps({
        "collisions": [],
        "near_misses": [
            {"entity_a": "ind:Transaction", "entity_b": "ind:Txn",
             "classification": "EQUIVALENT", "action": "merge"}
        ],
        "classes": [],
        "properties": []
    })
    align_path = tmpwrite(alignment, suffix=".json")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        r = run(["unify", "--namespace", "http://test.example.org/onto#", "--input", ttl_path, "--alignment", align_path,
                 "--output", outpath, "--json"])
        assert r.returncode == 0
        stats = json.loads(r.stdout)
        assert stats.get("alignment_applied", {}).get("merge", 0) >= 1
    finally:
        os.unlink(ttl_path)
        os.unlink(align_path)
        os.unlink(outpath)

def test_unify_single_file():
    """S23: Unify with single input passes through."""
    ttl_path = tmpwrite(GOOD_TTL, suffix=".ttl")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        r = run(["unify", "--namespace", "http://test.example.org/onto#", "--input", ttl_path, "--output", outpath, "--json"])
        assert r.returncode == 0
        stats = json.loads(r.stdout)
        assert stats["classes"] >= 2
    finally:
        os.unlink(ttl_path)
        os.unlink(outpath)

# ── S15: validate with --robot flag (no Docker) ─────────────────────

def test_validate_robot_no_docker():
    """S15: --robot with unavailable Docker image reports failure.

    Two cases depending on whether Docker daemon is running:
    - Docker available but image missing: robot_available=true, ql_profile_ok=false
      → exit 1 since ROBOT was requested and failed
    - Docker not available: robot_available=false or robot_error present
      → exit 2 since ROBOT was requested but unavailable (environment error)
    """
    inpath = tmpwrite(GOOD_TTL, suffix=".ttl")
    try:
        r = run(["validate", "--input", inpath, "--json",
                 "--robot", "docker:nonexistent-image-12345"])
        report = json.loads(r.stdout)
        assert report["parse_ok"] is True
        if report.get("robot_available"):
            # Docker available, image missing → ROBOT ran and failed → exit 1
            assert r.returncode == 1
        else:
            # Docker unavailable → ROBOT requested but unavailable → exit 2
            assert r.returncode == 2
            assert "robot_available" in report or "robot_error" in report
    finally:
        os.unlink(inpath)

# ── S16: validate with --robot local path (nonexistent) ──────────────

def test_validate_robot_bad_path():
    """S16: --robot with nonexistent local binary reports error."""
    inpath = tmpwrite(GOOD_TTL, suffix=".ttl")
    try:
        r = run(["validate", "--input", inpath, "--json",
                 "--robot", "/nonexistent/robot"])
        assert r.returncode == 2  # ROBOT requested but unavailable → exit 2
        report = json.loads(r.stdout)
        assert report["parse_ok"] is True
        assert report.get("robot_available") is False
    finally:
        os.unlink(inpath)

# ── S17: validate without --robot (rdflib only) ─────────────────────

def test_validate_no_robot():
    """S17: Without --robot, no ROBOT fields in output."""
    inpath = tmpwrite(GOOD_TTL, suffix=".ttl")
    try:
        r = run(["validate", "--input", inpath, "--json"])
        assert r.returncode == 0
        report = json.loads(r.stdout)
        assert report["parse_ok"] is True
        assert "robot_available" not in report
        assert "ql_profile_ok" not in report
    finally:
        os.unlink(inpath)

# ── S13: no subcommand ──────────────────────────────────────────────

def test_no_subcommand():
    """S13: No subcommand → exit 2, usage message."""
    r = run([])
    assert r.returncode == 2

# ── S14: unknown subcommand ──────────────────────────────────────────

def test_unknown_subcommand():
    """S14: Unknown subcommand → exit 2, error message."""
    r = run(["bogus-command"])
    assert r.returncode == 2

# ── S24: datatype range — bare "string" → xsd:string ───

def test_assemble_bare_string_range():
    """S24: Datatype property with bare 'string' range → xsd:string in output."""
    data = json.dumps({
        "classes": [{"class": "Event", "superclass": "", "label": "Event", "comment": ""}],
        "properties": [
            {"property": "eventName", "type": "datatype", "domain": "Event",
             "range": "string", "label": "Event Name", "comment": "Name of the event"}
        ]
    })
    inpath = tmpwrite(data, suffix=".json")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        r = run(["assemble", "--input", inpath, "--output", outpath, "--namespace", "http://test.example.org/onto#",
                 "--namespace", "http://example.org/test#"])
        assert r.returncode == 0, f"Expected exit 0: {r.stderr}"
        with open(outpath) as f:
            content = f.read()
        assert "rdfs:range xsd:string" in content, (
            f"Expected 'rdfs:range xsd:string' in output, got:\n{content}")
    finally:
        os.unlink(inpath)
        os.unlink(outpath)

# ── S25: datatype range — empty → defaults to xsd:string ─

def test_assemble_empty_range_defaults():
    """S25: Datatype property with empty range → defaults to xsd:string."""
    data = json.dumps({
        "classes": [{"class": "Thing", "superclass": "", "label": "Thing", "comment": ""}],
        "properties": [
            {"property": "code", "type": "datatype", "domain": "Thing",
             "range": "", "label": "Code", "comment": "Identifier code"}
        ]
    })
    inpath = tmpwrite(data, suffix=".json")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        r = run(["assemble", "--input", inpath, "--output", outpath, "--namespace", "http://test.example.org/onto#",
                 "--namespace", "http://example.org/test#"])
        assert r.returncode == 0, f"Expected exit 0: {r.stderr}"
        with open(outpath) as f:
            content = f.read()
        assert "rdfs:range xsd:string" in content, (
            f"Expected 'rdfs:range xsd:string' for empty range, got:\n{content}")
        # Validate it parses as valid Turtle
        r2 = run(["validate", "--input", outpath, "--json"])
        assert r2.returncode == 0
        report = json.loads(r2.stdout)
        assert report["parse_ok"] is True
    finally:
        os.unlink(inpath)
        os.unlink(outpath)

# ── S26: datatype range — "boolean" → xsd:integer (QL safe) ─

def test_assemble_boolean_to_integer():
    """S26: Datatype property with 'boolean' range → xsd:integer (QL safe)."""
    data = json.dumps({
        "classes": [{"class": "Feature", "superclass": "", "label": "Feature", "comment": ""}],
        "properties": [
            {"property": "isActive", "type": "datatype", "domain": "Feature",
             "range": "boolean", "label": "Is Active", "comment": "Whether the feature is active"}
        ]
    })
    inpath = tmpwrite(data, suffix=".json")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        r = run(["assemble", "--input", inpath, "--output", outpath, "--namespace", "http://test.example.org/onto#",
                 "--namespace", "http://example.org/test#"])
        assert r.returncode == 0, f"Expected exit 0: {r.stderr}"
        with open(outpath) as f:
            content = f.read()
        assert "rdfs:range xsd:integer" in content, (
            f"Expected 'rdfs:range xsd:integer' for boolean→integer QL mapping, got:\n{content}")
    finally:
        os.unlink(inpath)
        os.unlink(outpath)

# ── S27: superclass='owl:Thing' → no subClassOf, no ind:owl_Thing ─

def test_assemble_superclass_owl_thing():
    """S27: superclass 'owl:Thing' is treated as top-level — no rdfs:subClassOf, no ind:owl_Thing."""
    data = json.dumps({
        "classes": [
            {"class": "Document", "superclass": "owl:Thing", "label": "Document",
             "comment": "A document in the system"},
            {"class": "Report", "superclass": "Document", "label": "Report",
             "comment": "A report document"},
        ],
        "properties": []
    })
    inpath = tmpwrite(data, suffix=".json")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        r = run(["assemble", "--input", inpath, "--output", outpath, "--namespace", "http://test.example.org/onto#",
                 "--namespace", "http://example.org/test#"])
        assert r.returncode == 0, f"Expected exit 0: {r.stderr}"
        with open(outpath) as f:
            content = f.read()
        # Document should NOT have rdfs:subClassOf (owl:Thing is top class)
        assert "ind:Document a owl:Class" in content, "Document class should exist"
        # No subClassOf for Document (whose superclass was owl:Thing)
        doc_section = content.split("ind:Document")[1].split(".\n")[0]
        assert "subClassOf" not in doc_section, (
            f"Document should NOT have rdfs:subClassOf (owl:Thing is top class), "
            f"got: {doc_section}")
        # No ind:owl_Thing class should exist
        assert "ind:owl_Thing" not in content, (
            f"ind:owl_Thing should NOT be created as a local class, got:\n{content}")
        # Report should still have subClassOf Document
        assert "rdfs:subClassOf ind:Document" in content, (
            "Report should still have rdfs:subClassOf ind:Document")
        # Validate it parses as valid Turtle
        r2 = run(["validate", "--input", outpath, "--json"])
        assert r2.returncode == 0
        report = json.loads(r2.stdout)
        assert report["parse_ok"] is True
    finally:
        os.unlink(inpath)
        os.unlink(outpath)

# ── S28: superclass='Thing' → no subClassOf, no ind:Thing ──

def test_assemble_superclass_thing():
    """S28: superclass 'Thing' is treated as top-level — no rdfs:subClassOf, no ind:Thing auto-declared."""
    data = json.dumps({
        "classes": [
            {"class": "Animal", "superclass": "Thing", "label": "Animal",
             "comment": "An animal entity"},
            {"class": "Dog", "superclass": "Animal", "label": "Dog",
             "comment": "A dog"},
        ],
        "properties": []
    })
    inpath = tmpwrite(data, suffix=".json")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        r = run(["assemble", "--input", inpath, "--output", outpath, "--namespace", "http://test.example.org/onto#",
                 "--namespace", "http://example.org/test#"])
        assert r.returncode == 0, f"Expected exit 0: {r.stderr}"
        with open(outpath) as f:
            content = f.read()
        # Animal should NOT have rdfs:subClassOf (Thing is top class)
        animal_section = content.split("ind:Animal")[1].split(".\n")[0]
        assert "subClassOf" not in animal_section, (
            f"Animal should NOT have rdfs:subClassOf (Thing is top class), "
            f"got: {animal_section}")
        # No auto-declared ind:Thing class (check no 'ind:Thing a owl:Class')
        assert "ind:Thing a owl:Class" not in content, (
            f"ind:Thing should NOT be auto-declared as a local class, got:\n{content}")
        # Dog should still have subClassOf Animal
        assert "rdfs:subClassOf ind:Animal" in content
        # Validate it parses
        r2 = run(["validate", "--input", outpath, "--json"])
        assert r2.returncode == 0
    finally:
        os.unlink(inpath)
        os.unlink(outpath)

# ── S29: class named 'Thing' with label+comment → allowed ──

def test_assemble_class_named_thing_allowed():
    """S29: A class NAMED 'Thing' (as an extracted entity) is allowed — it has label+comment."""
    data = json.dumps({
        "classes": [
            {"class": "Thing", "superclass": "", "label": "Generic Thing",
             "comment": "A generic entity in the domain"},
            {"class": "SpecificThing", "superclass": "Thing", "label": "Specific Thing",
             "comment": "A more specific thing"},
        ],
        "properties": []
    })
    inpath = tmpwrite(data, suffix=".json")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        r = run(["assemble", "--input", inpath, "--output", outpath, "--namespace", "http://test.example.org/onto#",
                 "--namespace", "http://example.org/test#"])
        assert r.returncode == 0, f"Expected exit 0: {r.stderr}"
        with open(outpath) as f:
            content = f.read()
        # Thing should exist as a declared class (it's an explicit extraction)
        assert "ind:Thing a owl:Class" in content, (
            "Explicitly declared class 'Thing' should exist in output")
        assert 'rdfs:label "Generic Thing"' in content
        # SpecificThing should be subclass of Thing
        assert "rdfs:subClassOf ind:Thing" in content
        # Validate
        r2 = run(["validate", "--input", outpath, "--json"])
        assert r2.returncode == 0
    finally:
        os.unlink(inpath)
        os.unlink(outpath)

# ── S30: unify merges prefixed concepts into single canonical name ─

def test_unify_prefix_merge():
    """S30: asm_License + cldr_License + License → single License class in unified output."""
    # Three input files: one with asm_ prefix, one with cldr_ prefix, one unprefixed
    ttl_asm = tmpwrite("""\
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ind: <http://test.example.org/onto#> .

ind:asm_License a owl:Class ; rdfs:label "License (ASM)" ; rdfs:comment "A license from ASM spec" .
ind:asm_Organization a owl:Class ; rdfs:label "Organization (ASM)" ; rdfs:comment "An org from ASM" .
""", suffix=".ttl")
    ttl_cldr = tmpwrite("""\
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ind: <http://test.example.org/onto#> .

ind:cldr_License a owl:Class ; rdfs:label "License (CLDR)" ; rdfs:comment "A license from CLDR data" .
ind:cldr_Organization a owl:Class ; rdfs:label "Organization (CLDR)" ; rdfs:comment "An org from CLDR" .
""", suffix=".ttl")
    ttl_plain = tmpwrite("""\
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ind: <http://test.example.org/onto#> .

ind:License a owl:Class ; rdfs:label "License" ; rdfs:comment "A legal license for software" .
""", suffix=".ttl")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        r = run(["unify", "--namespace", "http://test.example.org/onto#", "--input", ttl_asm, ttl_cldr, ttl_plain,
                 "--output", outpath, "--json"])
        assert r.returncode == 0, f"Expected exit 0: {r.stderr}"
        stats = json.loads(r.stdout)
        # Should have exactly 2 classes: License and Organization (merged, not 5)
        assert stats["classes"] == 2, (
            f"Expected 2 classes (License + Organization), got {stats['classes']}. "
            f"Prefixed names should merge into canonical unprefixed form.")
        # Verify output is valid Turtle
        r2 = run(["validate", "--input", outpath, "--json"])
        assert r2.returncode == 0
        report = json.loads(r2.stdout)
        assert report["parse_ok"] is True
        # Verify the output contains 'License' but not 'asm_License' or 'cldr_License'
        with open(outpath) as f:
            content = f.read()
        assert "ind:License" in content, "Canonical 'License' should appear in output"
        assert "ind:asm_License" not in content, "Prefixed 'asm_License' should NOT appear"
        assert "ind:cldr_License" not in content, "Prefixed 'cldr_License' should NOT appear"
    finally:
        for p in [ttl_asm, ttl_cldr, ttl_plain, outpath]:
            os.unlink(p)


# ── S31: unify preserves legitimate underscore names ────

def test_unify_preserves_snake_case():
    """S31: Legitimate snake_case names like write_ahead_log are preserved."""
    ttl_a = tmpwrite("""\
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
@prefix ind: <http://test.example.org/onto#> .

ind:write_ahead_log a owl:Class ; rdfs:label "Write-Ahead Log" ; rdfs:comment "WAL for durability" .
ind:log_entry a owl:Class ; rdfs:subClassOf ind:write_ahead_log ; rdfs:label "Log Entry" ; rdfs:comment "A single WAL entry" .
ind:hasSequenceNumber a owl:DatatypeProperty ; rdfs:domain ind:log_entry ; rdfs:range xsd:integer ; rdfs:label "Sequence Number" ; rdfs:comment "LSN" .
""", suffix=".ttl")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        r = run(["unify", "--namespace", "http://test.example.org/onto#", "--input", ttl_a, "--output", outpath, "--json"])
        assert r.returncode == 0, f"Expected exit 0: {r.stderr}"
        with open(outpath) as f:
            content = f.read()
        # Snake_case names should be preserved (not stripped)
        assert "write_ahead_log" in content, (
            "Legitimate snake_case 'write_ahead_log' should be preserved")
        assert "log_entry" in content, (
            "Legitimate snake_case 'log_entry' should be preserved")
        # Validate output
        r2 = run(["validate", "--input", outpath, "--json"])
        assert r2.returncode == 0
    finally:
        os.unlink(ttl_a)
        os.unlink(outpath)


# ── S32: unified output has zero prefixed class names ───

def test_unify_zero_prefixed_names():
    """S32: After unification, detected doc prefixes are stripped from names.

    Only prefixes that meet the >50% detection threshold are stripped.
    Short prefixes that don't meet the threshold are preserved.
    """
    import re
    # Create inputs with various prefixed names
    ttl_a = tmpwrite("""\
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ind: <http://test.example.org/onto#> .

ind:asm_License a owl:Class ; rdfs:label "License" ; rdfs:comment "ASM License" .
ind:asm_Damage a owl:Class ; rdfs:label "Damage" ; rdfs:comment "ASM Damage" .
ind:asm_hasType a owl:ObjectProperty ; rdfs:domain ind:asm_License ; rdfs:range ind:asm_Damage ; rdfs:label "Has Type" ; rdfs:comment "type link" .
""", suffix=".ttl")
    ttl_b = tmpwrite("""\
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ind: <http://test.example.org/onto#> .

ind:cldr_License a owl:Class ; rdfs:label "License" ; rdfs:comment "CLDR License" .
ind:iso_Damage a owl:Class ; rdfs:label "Damage" ; rdfs:comment "ISO Damage" .
""", suffix=".ttl")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        r = run(["unify", "--namespace", "http://test.example.org/onto#", "--input", ttl_a, ttl_b, "--output", outpath, "--json"])
        assert r.returncode == 0, f"Expected exit 0: {r.stderr}"
        with open(outpath) as f:
            content = f.read()
        # asm_ prefix is detected (>50% in ttl_a) and stripped.
        # cldr_ and iso_ are NOT detected (<= 50% in ttl_b) so preserved.
        asm_prefixed = re.findall(r'ind:asm_[A-Z]\w*', content)
        assert len(asm_prefixed) == 0, (
            f"Expected 0 asm-prefixed names in unified output, found {len(asm_prefixed)}: {asm_prefixed}")
    finally:
        os.unlink(ttl_a)
        os.unlink(ttl_b)
        os.unlink(outpath)


# ── S30: unify preserves NamedIndividuals ───────────────

def test_unify_preserves_named_individuals():
    """S30: Unify preserves NamedIndividuals from per-doc files."""
    ttl_a = tmpwrite("""\
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix ind: <http://test.example.org/onto#> .

ind:Algorithm a owl:Class ; rdfs:label "Algorithm" .
ind:SipHash a ind:Algorithm, owl:NamedIndividual ;
    rdfs:label "SipHash" ;
    rdfs:comment "Hash algorithm for hash tables" .
ind:SHA256 a owl:NamedIndividual ;
    rdfs:label "SHA-256" ;
    rdfs:comment "Cryptographic hash function" .
""", suffix=".ttl")
    ttl_b = tmpwrite("""\
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix ind: <http://test.example.org/onto#> .

ind:Protocol a owl:Class ; rdfs:label "Protocol" .
ind:HTTP2 a ind:Protocol, owl:NamedIndividual ;
    rdfs:label "HTTP/2" ;
    rdfs:comment "HTTP version 2 protocol" .
""", suffix=".ttl")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        r = run(["unify", "--namespace", "http://test.example.org/onto#", "--input", ttl_a, ttl_b, "--output", outpath, "--json"])
        assert r.returncode == 0, f"unify failed: {r.stderr}"
        stats = json.loads(r.stdout)
        # Must have NIs in stats
        assert stats.get("named_individuals", 0) >= 3, (
            f"Expected ≥3 named_individuals, got {stats}")
        # Parse the output and verify NIs are present
        import rdflib
        g = rdflib.Graph()
        g.parse(outpath, format='turtle')
        ni_names = set()
        for ni in g.subjects(rdflib.RDF.type, rdflib.OWL.NamedIndividual):
            local = str(ni).rsplit("#", 1)[-1] if "#" in str(ni) else str(ni).rsplit("/", 1)[-1]
            ni_names.add(local)
        assert "SipHash" in ni_names, f"SipHash missing from NIs: {ni_names}"
        assert "SHA256" in ni_names, f"SHA256 missing from NIs: {ni_names}"
        assert "HTTP2" in ni_names, f"HTTP2 missing from NIs: {ni_names}"
        # SipHash should have Algorithm as class type
        siphash = rdflib.URIRef("http://test.example.org/onto#SipHash")
        types = set(str(t) for t in g.objects(siphash, rdflib.RDF.type))
        assert str(rdflib.OWL.NamedIndividual) in types
        assert "http://test.example.org/onto#Algorithm" in types
    finally:
        os.unlink(ttl_a)
        os.unlink(ttl_b)
        os.unlink(outpath)


def test_unify_class_wins_over_ni():
    """S31: When same name is Class in doc A and NI in doc B, emitted as Class (class-wins)."""
    ttl_class = tmpwrite("""\
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ind: <http://test.example.org/onto#> .

ind:Widget a owl:Class ; rdfs:label "Widget" ; rdfs:comment "A UI element" .
""", suffix=".ttl")
    ttl_ni = tmpwrite("""\
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ind: <http://test.example.org/onto#> .

ind:Widget a owl:NamedIndividual ; rdfs:label "Widget" ; rdfs:comment "A specific widget" .
""", suffix=".ttl")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        r = run(["unify", "--namespace", "http://test.example.org/onto#", "--input", ttl_class, ttl_ni, "--output", outpath, "--json"])
        assert r.returncode == 0, f"unify failed: {r.stderr}"
        stats = json.loads(r.stdout)
        # Class-wins: Widget should be emitted as Class, not NI
        assert stats.get("ni_skipped_class_wins", 0) >= 1, (
            f"Expected ni_skipped_class_wins >= 1: {stats}")
        # Parse output and verify Widget is a Class, not NamedIndividual
        import rdflib
        g = rdflib.Graph()
        g.parse(outpath, format='turtle')
        widget = rdflib.URIRef("http://test.example.org/onto#Widget")
        types = set(str(t) for t in g.objects(widget, rdflib.RDF.type))
        assert str(rdflib.OWL.Class) in types, f"Widget should be Class, types: {types}"
        assert str(rdflib.OWL.NamedIndividual) not in types, (
            f"Widget should NOT be NamedIndividual, types: {types}")
    finally:
        os.unlink(ttl_class)
        os.unlink(ttl_ni)
        os.unlink(outpath)


def test_unify_ni_loss_rate():
    """S32: NI loss rate is <10% (count NIs in unified vs sum of per-doc NIs)."""
    # Create 3 docs with distinct NIs, plus some overlap to test dedup
    ttl_a = tmpwrite("""\
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ind: <http://test.example.org/onto#> .

ind:Alpha a owl:NamedIndividual ; rdfs:label "Alpha" .
ind:Beta a owl:NamedIndividual ; rdfs:label "Beta" .
ind:Gamma a owl:NamedIndividual ; rdfs:label "Gamma" .
""", suffix=".ttl")
    ttl_b = tmpwrite("""\
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ind: <http://test.example.org/onto#> .

ind:Delta a owl:NamedIndividual ; rdfs:label "Delta" .
ind:Alpha a owl:NamedIndividual ; rdfs:label "Alpha" .
ind:Epsilon a owl:NamedIndividual ; rdfs:label "Epsilon" .
""", suffix=".ttl")
    ttl_c = tmpwrite("""\
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ind: <http://test.example.org/onto#> .

ind:Zeta a owl:NamedIndividual ; rdfs:label "Zeta" .
ind:Eta a owl:NamedIndividual ; rdfs:label "Eta" .
ind:Theta a owl:NamedIndividual ; rdfs:label "Theta" .
ind:Iota a owl:NamedIndividual ; rdfs:label "Iota" .
""", suffix=".ttl")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        r = run(["unify", "--namespace", "http://test.example.org/onto#", "--input", ttl_a, ttl_b, ttl_c, "--output", outpath, "--json"])
        assert r.returncode == 0, f"unify failed: {r.stderr}"
        stats = json.loads(r.stdout)
        # Unique NIs across docs: Alpha, Beta, Gamma, Delta, Epsilon, Zeta, Eta, Theta, Iota = 9
        unique_ni_count = 9
        unified_ni_count = stats.get("named_individuals", 0)
        # Loss rate < 10%
        loss_rate = (unique_ni_count - unified_ni_count) / unique_ni_count if unique_ni_count > 0 else 0
        assert loss_rate < 0.10, (
            f"NI loss rate {loss_rate:.1%}: {unique_ni_count} unique → {unified_ni_count} unified")
        # Also verify exact count: should be exactly 9 (all unique names preserved)
        assert unified_ni_count == unique_ni_count, (
            f"Expected {unique_ni_count} NIs, got {unified_ni_count}")
    finally:
        os.unlink(ttl_a)
        os.unlink(ttl_b)
        os.unlink(ttl_c)
        os.unlink(outpath)


# ── S33: unify strips cryptix_ prefixes via auto-detection ─

def test_unify_cryptix_prefix_stripped():
    """S33: cryptix_ prefixed entities are stripped via auto-detection (>50% threshold)."""
    ttl_cryptix = tmpwrite("""\
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ind: <http://test.example.org/onto#> .

ind:cryptix_Software a owl:Class ; rdfs:label "Software" ; rdfs:comment "A software program" .
ind:cryptix_License a owl:Class ; rdfs:label "License" ; rdfs:comment "A legal license" .
ind:cryptix_Organization a owl:Class ; rdfs:label "Organization" ; rdfs:comment "An org" .
ind:cryptix_Damage a owl:Class ; rdfs:label "Damage" ; rdfs:comment "Damage type" .
ind:cryptix_hasLicense a owl:ObjectProperty ; rdfs:domain ind:cryptix_Software ; rdfs:range ind:cryptix_License ; rdfs:label "Has License" ; rdfs:comment "license link" .
""", suffix=".ttl")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        r = run(["unify", "--namespace", "http://test.example.org/onto#", "--input", ttl_cryptix, "--output", outpath, "--json"])
        assert r.returncode == 0, f"Expected exit 0: {r.stderr}"
        with open(outpath) as f:
            content = f.read()
        # All cryptix_ prefixes should be stripped
        assert "cryptix_" not in content, (
            f"cryptix_ prefix should have been stripped from output, but found in:\n{content}")
        # The canonical names should appear
        assert "ind:Software" in content, "Canonical 'Software' should appear"
        assert "ind:License" in content, "Canonical 'License' should appear"
        assert "ind:Organization" in content, "Canonical 'Organization' should appear"
        assert "ind:Damage" in content, "Canonical 'Damage' should appear"
        assert "ind:hasLicense" in content, "Canonical 'hasLicense' should appear"
    finally:
        os.unlink(ttl_cryptix)
        os.unlink(outpath)


# ── S34: unify preserves legitimate underscore names even with prefix detection ─

def test_unify_preserves_snake_case_with_detection():
    """S34: Legitimate snake_case names like write_ahead_log are NOT stripped even with auto-detection active."""
    ttl_a = tmpwrite("""\
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
@prefix ind: <http://test.example.org/onto#> .

ind:write_ahead_log a owl:Class ; rdfs:label "Write-Ahead Log" ; rdfs:comment "WAL for durability" .
ind:log_entry a owl:Class ; rdfs:subClassOf ind:write_ahead_log ; rdfs:label "Log Entry" ; rdfs:comment "A single WAL entry" .
ind:hasSequenceNumber a owl:DatatypeProperty ; rdfs:domain ind:log_entry ; rdfs:range xsd:integer ; rdfs:label "Sequence Number" ; rdfs:comment "LSN" .
ind:Transaction a owl:Class ; rdfs:label "Transaction" ; rdfs:comment "A unit of work" .
""", suffix=".ttl")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        r = run(["unify", "--namespace", "http://test.example.org/onto#", "--input", ttl_a, "--output", outpath, "--json"])
        assert r.returncode == 0, f"Expected exit 0: {r.stderr}"
        with open(outpath) as f:
            content = f.read()
        # Snake_case names should be preserved (remainder starts lowercase → not a prefix pattern)
        assert "write_ahead_log" in content, (
            "Legitimate snake_case 'write_ahead_log' should be preserved")
        assert "log_entry" in content, (
            "Legitimate snake_case 'log_entry' should be preserved")
    finally:
        os.unlink(ttl_a)
        os.unlink(outpath)


# ── S35: unified output has zero document-derived prefixes including long ones ─

def test_unify_zero_doc_prefixed_names():
    """S35: After unification, no class/property names carry document-derived prefixes (including long ones like cryptix_)."""
    import re
    # Mix of short and long prefixes across different files
    ttl_asm = tmpwrite("""\
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ind: <http://test.example.org/onto#> .

ind:asm_License a owl:Class ; rdfs:label "License" ; rdfs:comment "ASM License" .
ind:asm_Damage a owl:Class ; rdfs:label "Damage" ; rdfs:comment "ASM Damage" .
ind:asm_hasType a owl:ObjectProperty ; rdfs:domain ind:asm_License ; rdfs:range ind:asm_Damage ; rdfs:label "Has Type" ; rdfs:comment "type link" .
""", suffix=".ttl")
    ttl_cryptix = tmpwrite("""\
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ind: <http://test.example.org/onto#> .

ind:cryptix_License a owl:Class ; rdfs:label "License" ; rdfs:comment "Cryptix License" .
ind:cryptix_Software a owl:Class ; rdfs:label "Software" ; rdfs:comment "Cryptix Software" .
ind:cryptix_Organization a owl:Class ; rdfs:label "Organization" ; rdfs:comment "Cryptix Org" .
""", suffix=".ttl")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        r = run(["unify", "--namespace", "http://test.example.org/onto#", "--input", ttl_asm, ttl_cryptix, "--output", outpath, "--json"])
        assert r.returncode == 0, f"Expected exit 0: {r.stderr}"
        with open(outpath) as f:
            content = f.read()
        # Count names that match any doc-prefix pattern: lowercase+ _ UpperCase
        # This catches both short (asm_) and long (cryptix_) prefixes
        prefixed = re.findall(r'ind:([a-z]+_[A-Z]\w*)', content)
        assert len(prefixed) == 0, (
            f"Expected 0 prefixed names in unified output, found {len(prefixed)}: {prefixed}")
    finally:
        os.unlink(ttl_asm)
        os.unlink(ttl_cryptix)
        os.unlink(outpath)


def test_unify_property_type_conflict_deterministic():
    """S36: Property type conflict (object vs datatype) resolved deterministically.

    When the same property appears as ObjectProperty in one file and
    DatatypeProperty in another, unify() uses majority vote.  With a 1:1
    tie the result should still be deterministic across repeated runs.
    """
    ttl_a = tmpwrite("""\
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ind: <http://test.example.org/onto#> .

ind:Transaction a owl:Class ; rdfs:label "Transaction" .
ind:hasStatus a owl:ObjectProperty ; rdfs:domain ind:Transaction ; rdfs:label "Has Status" .
""", suffix=".ttl")
    ttl_b = tmpwrite("""\
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ind: <http://test.example.org/onto#> .

ind:Transaction a owl:Class ; rdfs:label "Transaction" .
ind:hasStatus a owl:DatatypeProperty ; rdfs:domain ind:Transaction ; rdfs:label "Has Status" .
""", suffix=".ttl")
    outpath = tmpwrite("", suffix=".ttl")
    try:
        # Run unify multiple times and verify output is identical each time
        results = []
        for _ in range(3):
            r = run(["unify", "--namespace", "http://test.example.org/onto#", "--input", ttl_a, ttl_b, "--output", outpath, "--json"])
            assert r.returncode == 0, f"Expected exit 0: {r.stderr}"
            with open(outpath) as f:
                content = f.read()
            results.append(content)

        # All three runs must produce identical output
        assert results[0] == results[1], "Unify output differs between run 1 and run 2"
        assert results[1] == results[2], "Unify output differs between run 2 and run 3"

        # The property should exist in the output (as either type — just verify determinism)
        assert "hasStatus" in results[0], "hasStatus property missing from unified output"
    finally:
        os.unlink(ttl_a)
        os.unlink(ttl_b)
        os.unlink(outpath)


# ── Runner ───────────────────────────────────────────────────────────

if __name__ == "__main__":
    tests = [(name, obj) for name, obj in sorted(globals().items())
             if name.startswith("test_") and callable(obj)]
    passed = failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"  ✓ {name}")
            passed += 1
        except Exception as e:
            print(f"  ✗ {name}: {e}")
            failed += 1
    print(f"\n  {passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
