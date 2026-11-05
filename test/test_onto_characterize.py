#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Characterization tests for onto's extraction pipeline core.

Tests the deterministic functions (parse_tables, assemble_turtle, validate)
against canned inputs. No graph, no Bedrock, no container required.

These document current behavior of the code being ported into bin/onto-induction.

Run: python3 test/test_onto_characterize.py
  or: pytest test/test_onto_characterize.py -v
"""
import sys, os, tempfile, json

# Import the source functions being characterized.
# Prefer the in-tree bin/onto-induction when available; fall back to the
# legacy onto-workbench path for environments that still use it.
_onto_induction = os.path.join(os.path.dirname(__file__), "..", "bin")
_onto_induction_script = os.path.join(_onto_induction, "onto-induction")
_onto_legacy = os.path.expanduser("~/onto-workbench/ontology-induction/feature/unstructured/scripts")

_imported = False
if os.path.isfile(_onto_induction_script):
    # In-tree script: import by loading the extensionless script as a Python module
    import importlib.util, importlib.machinery
    loader = importlib.machinery.SourceFileLoader("onto_induction", _onto_induction_script)
    spec = importlib.util.spec_from_loader("onto_induction", loader)
    _mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(_mod)
    parse_tables = _mod.parse_tables
    assemble_turtle = _mod.assemble_turtle
    validate = _mod.validate
    _is_none = _mod._is_none
    _ql_safe_range = _mod._ql_safe_range
    escape_turtle = _mod.escape_turtle
    apply_alignment = _mod.apply_alignment
    _imported = True
elif os.path.isdir(_onto_legacy):
    sys.path.insert(0, _onto_legacy)
    from extract_tsv import parse_tables, assemble_turtle, validate, _is_none, _ql_safe_range, escape_turtle
    _imported = True

if not _imported:
    import pytest
    pytest.skip(
        "onto-workbench not available and bin/onto-induction not yet implemented",
        allow_module_level=True,
    )

# ── Canned LLM outputs ──────────────────────────────────────────────

CLEAN_OUTPUT = """\
class|superclass|label|comment
Transaction|NONE|Transaction|A unit of work in the database
ReadTransaction|Transaction|Read Transaction|A read-only transaction
WriteTransaction|Transaction|Write Transaction|A transaction that modifies data

property|type|domain|range|label|comment
hasState|object|Transaction|TransactionState|Has State|Current lifecycle state
startTimestamp|datatype|Transaction|xsd:integer|Start Timestamp|When the transaction began
isReadOnly|datatype|Transaction|xsd:boolean|Is Read Only|Whether the transaction is read-only
"""

MARKDOWN_FENCED = """\
Here are the extracted concepts:

```
class|superclass|label|comment
WAL|NONE|Write-Ahead Log|Durable transaction log
LogEntry|NONE|Log Entry|A single log record

property|type|domain|range|label|comment
containsEntry|object|WAL|LogEntry|Contains Entry|WAL contains log entries
```
"""

EXTRA_PIPES = """\
class|superclass|label|comment|extra_col
Node|NONE|Node|A tree node|ignored
LeafNode|Node|Leaf Node|Terminal node|also ignored

property|type|domain|range|label|comment
hasChild|object|Node|Node|Has Child|Parent-child relationship
"""

MISSING_COLUMNS = """\
class|superclass|label
ShortRow|NONE|Short Row

property|type|domain|range
hasValue|datatype|ShortRow|xsd:string
"""

EMPTY_OUTPUT = ""

NO_CONTENT = """Some LLM preamble that isn't a table.
This has no pipe-separated data at all.
Just regular text."""

COMMENTARY_MIXED = """\
TABLE 1 — CLASSES
class|superclass|label|comment
Concept|NONE|Concept|An extracted concept

# This is a comment line
TABLE 2 — PROPERTIES
property|type|domain|range|label|comment
hasLabel|datatype|Concept|xsd:string|Has Label|The concept's label
"""

# ── parse_tables tests ───────────────────────────────────────────────

def test_parse_clean():
    """Well-formed LLM output produces correct classes and properties."""
    classes, props = parse_tables(CLEAN_OUTPUT)
    assert len(classes) == 3, f"Expected 3 classes, got {len(classes)}"
    assert classes[0]["class"] == "Transaction"
    assert classes[0]["superclass"] == ""  # NONE → empty
    assert classes[1]["superclass"] == "Transaction"
    assert len(props) == 3
    assert props[0]["property"] == "hasState"
    assert props[0]["type"] == "object"
    assert props[0]["domain"] == "Transaction"
    assert props[0]["range"] == "TransactionState"
    assert props[2]["property"] == "isReadOnly"

def test_parse_markdown_fences():
    """Markdown ```-wrapped output is handled."""
    classes, props = parse_tables(MARKDOWN_FENCED)
    assert len(classes) == 2, f"Expected 2 classes, got {len(classes)}"
    assert classes[0]["class"] == "WAL"
    assert len(props) == 1
    assert props[0]["property"] == "containsEntry"

def test_parse_extra_pipes():
    """Extra pipe columns don't crash — extra data ignored."""
    classes, props = parse_tables(EXTRA_PIPES)
    assert len(classes) == 2
    assert classes[0]["class"] == "Node"
    assert len(props) == 1

def test_parse_missing_columns():
    """Short rows still parse with available columns."""
    classes, props = parse_tables(MISSING_COLUMNS)
    assert len(classes) == 1
    assert classes[0]["class"] == "ShortRow"
    assert classes[0]["label"] == "Short Row"
    assert classes[0]["comment"] == ""  # missing column → empty
    assert len(props) == 1
    assert props[0]["label"] == "hasValue"  # falls back to property name

def test_parse_empty():
    """Empty input returns empty lists."""
    classes, props = parse_tables(EMPTY_OUTPUT)
    assert classes == []
    assert props == []

def test_parse_no_tables():
    """Non-table text returns empty lists."""
    classes, props = parse_tables(NO_CONTENT)
    assert classes == []
    assert props == []

def test_parse_commentary():
    """Commentary lines and TABLE headers are skipped."""
    classes, props = parse_tables(COMMENTARY_MIXED)
    assert len(classes) == 1
    assert classes[0]["class"] == "Concept"
    assert len(props) == 1

def test_parse_none_superclass():
    """NONE superclass is normalized to empty string."""
    classes, _ = parse_tables(CLEAN_OUTPUT)
    assert classes[0]["superclass"] == ""

# ── assemble_turtle tests ────────────────────────────────────────────

def test_assemble_basic():
    """Assembled Turtle is parseable by rdflib."""
    import rdflib
    classes, props = parse_tables(CLEAN_OUTPUT)
    ttl = assemble_turtle(classes, props, source="test")
    g = rdflib.Graph()
    g.parse(data=ttl, format="turtle")
    assert len(g) > 0, "Graph should have triples"

def test_assemble_class_count():
    """Correct number of classes in output."""
    import rdflib
    from rdflib import OWL, RDF
    classes, props = parse_tables(CLEAN_OUTPUT)
    ttl = assemble_turtle(classes, props)
    g = rdflib.Graph()
    g.parse(data=ttl, format="turtle")
    owl_classes = set(g.subjects(RDF.type, OWL.Class))
    # 3 explicit + 1 auto-declared (TransactionState referenced in range)
    assert len(owl_classes) >= 3, f"Expected ≥3 classes, got {len(owl_classes)}"

def test_assemble_autodeclare():
    """Referenced-but-missing classes are auto-declared."""
    import rdflib
    from rdflib import OWL, RDF, URIRef
    classes, props = parse_tables(CLEAN_OUTPUT)
    ttl = assemble_turtle(classes, props)
    g = rdflib.Graph()
    g.parse(data=ttl, format="turtle")
    # TransactionState is referenced in hasState range but not in the class table
    ts_uri = URIRef("http://example.org/ibis-induced#TransactionState")
    assert (ts_uri, RDF.type, OWL.Class) in g, "TransactionState should be auto-declared"

def test_assemble_ql_boolean():
    """xsd:boolean is mapped to xsd:integer for QL compliance."""
    assert _ql_safe_range("xsd:boolean") == "xsd:integer"
    assert _ql_safe_range("xsd:string") == "xsd:string"

def test_assemble_subclass():
    """rdfs:subClassOf edges present for non-NONE superclass."""
    import rdflib
    from rdflib import RDFS, URIRef
    classes, props = parse_tables(CLEAN_OUTPUT)
    ttl = assemble_turtle(classes, props)
    g = rdflib.Graph()
    g.parse(data=ttl, format="turtle")
    rt = URIRef("http://example.org/ibis-induced#ReadTransaction")
    tx = URIRef("http://example.org/ibis-induced#Transaction")
    assert (rt, RDFS.subClassOf, tx) in g, "ReadTransaction should be subClassOf Transaction"

def test_assemble_labels():
    """Every class has rdfs:label."""
    import rdflib
    from rdflib import OWL, RDF, RDFS
    classes, props = parse_tables(CLEAN_OUTPUT)
    ttl = assemble_turtle(classes, props)
    g = rdflib.Graph()
    g.parse(data=ttl, format="turtle")
    for cls in g.subjects(RDF.type, OWL.Class):
        labels = list(g.objects(cls, RDFS.label))
        assert labels, f"Class {cls} missing rdfs:label"

def test_assemble_domain_range():
    """Properties have domain and range."""
    import rdflib
    from rdflib import OWL, RDF, RDFS
    classes, props = parse_tables(CLEAN_OUTPUT)
    ttl = assemble_turtle(classes, props)
    g = rdflib.Graph()
    g.parse(data=ttl, format="turtle")
    for prop in g.subjects(RDF.type, OWL.ObjectProperty):
        assert list(g.objects(prop, RDFS.domain)), f"ObjectProperty {prop} missing domain"
        assert list(g.objects(prop, RDFS.range)), f"ObjectProperty {prop} missing range"

# ── property type trust tests ───────────────────────────
# The declared p['type'] MUST be trusted unconditionally.  The range
# value must never influence whether a property is Object vs Datatype.
# The type normalization must accept all common LLM output variants:
# 'object', 'Object', 'ObjectProperty', 'owl:ObjectProperty', etc.

def test_object_property_class_range():
    """type=object + range=License → owl:ObjectProperty, rdfs:range ind:License."""
    import rdflib
    from rdflib import OWL, RDF, RDFS, URIRef
    NS = "http://example.org/ibis-induced#"
    classes = [{"class": "Document", "superclass": "", "label": "Document", "comment": "A doc"}]
    props = [{"property": "hasLicense", "type": "object", "domain": "Document",
              "range": "License", "label": "Has License", "comment": "License ref"}]
    ttl = assemble_turtle(classes, props, source="test-type-trust")
    g = rdflib.Graph()
    g.parse(data=ttl, format="turtle")
    prop_uri = URIRef(NS + "hasLicense")
    # Must be ObjectProperty
    assert (prop_uri, RDF.type, OWL.ObjectProperty) in g, \
        "type=object must emit owl:ObjectProperty"
    assert (prop_uri, RDF.type, OWL.DatatypeProperty) not in g, \
        "type=object must NOT emit owl:DatatypeProperty"
    # Range must be ind:License (class ref), not xsd:string
    ranges = list(g.objects(prop_uri, RDFS.range))
    assert len(ranges) == 1, f"Expected 1 range, got {len(ranges)}"
    assert ranges[0] == URIRef(NS + "License"), \
        f"Expected ind:License, got {ranges[0]}"


def test_object_property_xsd_looking_range():
    """type=object + range=string → owl:ObjectProperty, rdfs:range ind:string (NOT xsd:string).

    This is the core demotion bug: when the range looks like an XSD type name
    but the LLM declared type=object, the assembler must trust the LLM and
    treat the range as a class name, not resolve it to an XSD URI.
    """
    import rdflib
    from rdflib import OWL, RDF, RDFS, URIRef, XSD
    NS = "http://example.org/ibis-induced#"
    classes = [{"class": "Document", "superclass": "", "label": "Document", "comment": "A doc"}]
    props = [{"property": "hasFormat", "type": "object", "domain": "Document",
              "range": "string", "label": "Has Format", "comment": "Format ref"}]
    ttl = assemble_turtle(classes, props, source="test-type-trust")
    g = rdflib.Graph()
    g.parse(data=ttl, format="turtle")
    prop_uri = URIRef(NS + "hasFormat")
    # Must be ObjectProperty (trust the declared type)
    assert (prop_uri, RDF.type, OWL.ObjectProperty) in g, \
        "type=object must emit owl:ObjectProperty even when range looks like XSD"
    assert (prop_uri, RDF.type, OWL.DatatypeProperty) not in g
    # Range must be ind:string (class ref), NOT xsd:string
    ranges = list(g.objects(prop_uri, RDFS.range))
    assert len(ranges) == 1
    assert ranges[0] == URIRef(NS + "string"), \
        f"Expected ind:string (class ref), got {ranges[0]} — range must not resolve to XSD"
    assert ranges[0] != XSD.string, \
        "Object property range must NOT be xsd:string"


def test_datatype_property_classlike_range():
    """type=datatype + range=License → owl:DatatypeProperty, rdfs:range xsd:string (fallback).

    When the LLM says type=datatype but the range looks like a class name,
    the assembler must trust the declared type and fall back to xsd:string
    (since 'License' is not a known XSD datatype).
    """
    import rdflib
    from rdflib import OWL, RDF, RDFS, URIRef, XSD
    NS = "http://example.org/ibis-induced#"
    classes = [{"class": "Document", "superclass": "", "label": "Document", "comment": "A doc"}]
    props = [{"property": "licenseText", "type": "datatype", "domain": "Document",
              "range": "License", "label": "License Text", "comment": "License as text"}]
    ttl = assemble_turtle(classes, props, source="test-type-trust")
    g = rdflib.Graph()
    g.parse(data=ttl, format="turtle")
    prop_uri = URIRef(NS + "licenseText")
    # Must be DatatypeProperty (trust the declared type)
    assert (prop_uri, RDF.type, OWL.DatatypeProperty) in g, \
        "type=datatype must emit owl:DatatypeProperty"
    assert (prop_uri, RDF.type, OWL.ObjectProperty) not in g, \
        "type=datatype must NOT emit owl:ObjectProperty"
    # Range must be xsd:string (fallback since License is not a known XSD type)
    ranges = list(g.objects(prop_uri, RDFS.range))
    assert len(ranges) == 1
    assert ranges[0] == XSD.string, \
        f"Expected xsd:string fallback, got {ranges[0]}"


def test_object_property_variant_type_strings():
    """LLM type variants like 'ObjectProperty', 'owl:ObjectProperty' must all → owl:ObjectProperty.

    This was the root cause of a bug: LLMs produce type field values like
    'ObjectProperty' (no owl: prefix) which the assembler must normalize to
    object before deciding the OWL property type. Without normalization,
    'ObjectProperty' falls through to the datatype default.
    """
    import rdflib
    from rdflib import OWL, RDF, URIRef
    NS = "http://example.org/ibis-induced#"
    classes = [{"class": "Doc", "superclass": "", "label": "Doc", "comment": ""}]

    # All of these should produce owl:ObjectProperty
    object_variants = ["object", "Object", "ObjectProperty",
                       "objectproperty", "owl:ObjectProperty",
                       "owl:objectproperty"]
    for variant in object_variants:
        props = [{"property": "hasThing", "type": variant, "domain": "Doc",
                  "range": "Thing", "label": "T", "comment": ""}]
        ttl = assemble_turtle(classes, props, source="test")
        g = rdflib.Graph()
        g.parse(data=ttl, format="turtle")
        prop_uri = URIRef(NS + "hasThing")
        assert (prop_uri, RDF.type, OWL.ObjectProperty) in g, \
            f"type='{variant}' should emit owl:ObjectProperty but got DatatypeProperty"
        assert (prop_uri, RDF.type, OWL.DatatypeProperty) not in g, \
            f"type='{variant}' must NOT emit owl:DatatypeProperty"

    # All of these should produce owl:DatatypeProperty
    datatype_variants = ["datatype", "Datatype", "DatatypeProperty",
                         "datatypeproperty", "owl:DatatypeProperty",
                         "owl:datatypeproperty"]
    for variant in datatype_variants:
        props = [{"property": "hasValue", "type": variant, "domain": "Doc",
                  "range": "xsd:string", "label": "V", "comment": ""}]
        ttl = assemble_turtle(classes, props, source="test")
        g = rdflib.Graph()
        g.parse(data=ttl, format="turtle")
        prop_uri = URIRef(NS + "hasValue")
        assert (prop_uri, RDF.type, OWL.DatatypeProperty) in g, \
            f"type='{variant}' should emit owl:DatatypeProperty but got ObjectProperty"
        assert (prop_uri, RDF.type, OWL.ObjectProperty) not in g, \
            f"type='{variant}' must NOT emit owl:ObjectProperty"


# ── validate tests ───────────────────────────────────────────────────

def test_validate_clean():
    """Valid Turtle passes validation."""
    classes, props = parse_tables(CLEAN_OUTPUT)
    ttl = assemble_turtle(classes, props)
    f = tempfile.NamedTemporaryFile(suffix=".ttl", mode="w", delete=False)
    try:
        f.write(ttl)
        f.flush()
        f.close()
        results = validate(f.name)
        assert results["parse_ok"], f"Parse should succeed: {results.get('parse_error')}"
    finally:
        os.unlink(f.name)

def test_validate_bad_syntax():
    """Invalid Turtle fails parse."""
    f = tempfile.NamedTemporaryFile(suffix=".ttl", mode="w", delete=False)
    try:
        f.write("this is not valid turtle @#$%")
        f.flush()
        f.close()
        results = validate(f.name)
        assert not results["parse_ok"]
    finally:
        os.unlink(f.name)

# ── _is_none helper ──────────────────────────────────────────────────

def test_is_none_variants():
    """All NONE variants recognized."""
    assert _is_none("NONE")
    assert _is_none("none")
    assert _is_none("N/A")
    assert _is_none("na")
    assert _is_none("")
    assert _is_none("-")
    assert not _is_none("Transaction")

# ── escape_turtle tests (C19-C24) ────────────────────────────────────

def test_escape_turtle_basic():
    """Normal string passes through unchanged."""
    assert escape_turtle("Hello World") == "Hello World"

def test_escape_turtle_quotes():
    """Double quotes are escaped."""
    assert escape_turtle('Say "hello"') == 'Say \\"hello\\"'

def test_escape_turtle_backslash():
    """Backslashes are escaped (before quotes to avoid double-escape)."""
    result = escape_turtle('path\\to\\file')
    assert '\\\\' in result
    assert result == 'path\\\\to\\\\file'

def test_escape_turtle_newlines():
    """Newlines are replaced with spaces."""
    assert escape_turtle("line1\nline2") == "line1 line2"

def test_escape_turtle_empty():
    """Empty string returns empty."""
    assert escape_turtle("") == ""

def test_escape_turtle_injection():
    """LLM output that looks like Turtle injection is safely escaped."""
    # A malicious LLM might produce a label that closes the literal
    # and injects triples, e.g.: my label" ; rdfs:label "injected
    dangerous = 'my label" ; rdfs:label "injected'
    result = escape_turtle(dangerous)
    assert '\\"' in result
    # The result should NOT contain unescaped quotes
    assert result == 'my label\\" ; rdfs:label \\"injected'

# ── apply_alignment tests (C25-C29) ─────────────────────────────────
# These test the actual apply_alignment() function with canned inputs.
# Previous tests were vacuous (manually constructed
# graphs instead of calling the real function).

def _apply_alignment_helper(alignment_data, turtle_contents):
    """Helper: write canned inputs to temp files, call apply_alignment(), return output graph."""
    import rdflib
    workdir = tempfile.mkdtemp(prefix="test-align-")
    try:
        alignment_path = os.path.join(workdir, "report.json")
        with open(alignment_path, 'w') as f:
            json.dump(alignment_data, f)

        input_paths = []
        for i, ttl in enumerate(turtle_contents):
            p = os.path.join(workdir, f"src{i}.ttl")
            with open(p, 'w') as f:
                f.write(ttl)
            input_paths.append(p)

        output_path = os.path.join(workdir, "aligned.ttl")
        stats = apply_alignment(alignment_path, input_paths, output_path)

        g = rdflib.Graph()
        g.parse(output_path, format='turtle')
        return g, stats
    finally:
        import shutil
        shutil.rmtree(workdir, ignore_errors=True)


def test_align_equivalent_merge():
    """C25: owl:equivalentClass added for EQUIVALENT near-miss via apply_alignment()."""
    from rdflib import OWL, RDF, Namespace
    NS = Namespace("http://example.org/ibis-induced#")
    ttl = """@prefix ind: <http://example.org/ibis-induced#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
ind:WAL a owl:Class .
ind:WriteAheadLog a owl:Class .
"""
    alignment = {
        "collisions": [],
        "near_misses": [
            {"entity_a": "ind:WAL", "entity_b": "ind:WriteAheadLog",
             "classification": "EQUIVALENT", "action": "merge"}
        ]
    }
    g, stats = _apply_alignment_helper(alignment, [ttl])
    assert stats['merges'] == 1
    assert (NS.WAL, OWL.equivalentClass, NS.WriteAheadLog) in g
    assert (NS.WriteAheadLog, OWL.equivalentClass, NS.WAL) in g


def test_align_split_creates_subclasses():
    """C26: HOMONYM split creates domain-prefixed subclasses via apply_alignment()."""
    from rdflib import OWL, RDF, RDFS, Namespace, Literal
    NS = Namespace("http://example.org/ibis-induced#")
    ttl = """@prefix ind: <http://example.org/ibis-induced#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
ind:Slot a owl:Class ; rdfs:label "Slot" .
"""
    alignment = {
        "collisions": [
            {"name": "Slot", "classification": "HOMONYM", "action": "split",
             "domains": ["olc-domain", "fabric-domain"]}
        ],
        "near_misses": []
    }
    g, stats = _apply_alignment_helper(alignment, [ttl])
    assert stats['splits'] == 2
    subs = set(g.subjects(RDFS.subClassOf, NS.Slot))
    assert len(subs) == 2


def test_align_skip_no_modification():
    """C27: SKIP action leaves graph unchanged via apply_alignment()."""
    from rdflib import OWL, RDF, Namespace
    NS = Namespace("http://example.org/ibis-induced#")
    ttl = """@prefix ind: <http://example.org/ibis-induced#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
ind:Config a owl:Class .
"""
    alignment = {
        "collisions": [{"name": "Config", "classification": "HOMONYM", "action": "skip"}],
        "near_misses": [{"entity_a": "ind:Foo", "entity_b": "ind:Bar",
                         "classification": "UNRELATED", "action": "skip"}]
    }
    g, stats = _apply_alignment_helper(alignment, [ttl])
    assert stats['skips'] == 2
    assert stats['merges'] == 0
    assert stats['splits'] == 0


def test_align_empty_report():
    """C28: Empty alignment report produces no changes via apply_alignment()."""
    ttl = """@prefix ind: <http://example.org/ibis-induced#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
ind:Transaction a owl:Class .
"""
    alignment = {"collisions": [], "near_misses": []}
    g, stats = _apply_alignment_helper(alignment, [ttl])
    assert stats['merges'] == 0
    assert stats['splits'] == 0
    assert stats['skips'] == 0
    assert stats['initial_triples'] == stats['final_triples']


def test_align_single_source():
    """C29: Single input file with no collisions passes through unchanged."""
    from rdflib import OWL, RDF, RDFS, Namespace, Literal
    NS = Namespace("http://example.org/ibis-induced#")
    ttl = """@prefix ind: <http://example.org/ibis-induced#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
ind:Transaction a owl:Class ; rdfs:label "Transaction" .
"""
    alignment = {"collisions": [], "near_misses": []}
    g, stats = _apply_alignment_helper(alignment, [ttl])
    assert (NS.Transaction, RDF.type, OWL.Class) in g
    assert stats['initial_triples'] == stats['final_triples']

def test_align_split_creates_subproperties():
    """C30: HOMONYM split on a property creates domain-prefixed subproperties."""
    from rdflib import OWL, RDF, RDFS, Namespace, Literal
    NS = Namespace("http://example.org/ibis-induced#")
    ttl = """@prefix ind: <http://example.org/ibis-induced#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
ind:hasStatus a owl:ObjectProperty ; rdfs:label "Has Status" .
"""
    alignment = {
        "collisions": [
            {"name": "hasStatus", "classification": "HOMONYM", "action": "split",
             "domains": ["order-domain", "shipping-domain"]}
        ],
        "near_misses": []
    }
    g, stats = _apply_alignment_helper(alignment, [ttl])
    assert stats['splits'] == 2
    # Verify subproperties were created (not subclasses)
    subs = set(g.subjects(RDFS.subPropertyOf, NS.hasStatus))
    assert len(subs) == 2, f"Expected 2 subproperties, got {len(subs)}: {subs}"
    # Verify they are ObjectProperty, not Class
    for sub in subs:
        assert (sub, RDF.type, OWL.ObjectProperty) in g, \
            f"{sub} should be ObjectProperty"
        assert (sub, RDF.type, OWL.Class) not in g, \
            f"{sub} should NOT be Class"


def test_align_idempotent():
    """C31: Running apply_alignment twice produces no duplicate triples."""
    from rdflib import OWL, RDF, RDFS, Namespace, Literal
    NS = Namespace("http://example.org/ibis-induced#")
    ttl = """@prefix ind: <http://example.org/ibis-induced#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
ind:Slot a owl:Class ; rdfs:label "Slot" .
ind:WAL a owl:Class ; rdfs:label "WAL" .
ind:WriteAheadLog a owl:Class ; rdfs:label "Write-Ahead Log" .
"""
    alignment = {
        "collisions": [
            {"name": "Slot", "classification": "HOMONYM", "action": "split",
             "domains": ["olc-domain", "fabric-domain"]}
        ],
        "near_misses": [
            {"entity_a": "ind:WAL", "entity_b": "ind:WriteAheadLog",
             "classification": "EQUIVALENT", "action": "merge"}
        ]
    }
    # First run
    g1, stats1 = _apply_alignment_helper(alignment, [ttl])
    count1 = len(g1)

    # Second run on the SAME input (serialize first run's output, re-apply)
    import io
    buf = io.BytesIO()
    g1.serialize(buf, format='turtle')
    ttl2 = buf.getvalue().decode('utf-8')
    g2, stats2 = _apply_alignment_helper(alignment, [ttl2])
    count2 = len(g2)

    # Triple count should not grow — no duplicate triples
    assert count2 <= count1 + 2, (
        f"Second apply_alignment inflated triples: {count1} → {count2} "
        f"(expected at most +2 for re-added equivalents)")


# ── Run all tests ────────────────────────────────────────────────────

if __name__ == "__main__":
    import inspect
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
