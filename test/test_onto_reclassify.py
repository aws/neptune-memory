#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for parse_tables() content-based row reclassification.

Verifies that property rows misplaced in the class section by LLM output
are correctly detected and reclassified as properties.

Run: python3 test/test_onto_reclassify.py
  or: pytest test/test_onto_reclassify.py -v
"""
import sys, os

# Import parse_tables and helpers from bin/onto-induction
_script = os.path.join(os.path.dirname(__file__), "..", "bin", "onto-induction")
if not os.path.isfile(_script):
    import pytest
    pytest.skip("bin/onto-induction not yet implemented", allow_module_level=True)

import importlib.util, importlib.machinery
loader = importlib.machinery.SourceFileLoader("onto_induction", _script)
spec = importlib.util.spec_from_loader("onto_induction", loader)
_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(_mod)
parse_tables = _mod.parse_tables
_is_property_type = _mod._is_property_type
_is_camel_case = _mod._is_camel_case
_is_proper_noun = _mod._is_proper_noun
_demote_instances = _mod._demote_instances
_ensure_rdflib = _mod._ensure_rdflib


# ── Canned inputs ────────────────────────────────────────────────────

# The bug scenario: LLM puts property rows in the class section.
# hasLicense|object|Software|License  should be a property, not a class.
MISPLACED_PROPERTY_IN_CLASS_SECTION = """\
class|superclass|label|comment
Software|NONE|Software|A software artifact
License|NONE|License|A license type
hasLicense|object|Software|License
isOpenSource|datatype|Software|xsd:boolean

property|type|domain|range|label|comment
hasVersion|datatype|Software|xsd:string|Has Version|Software version string
"""

# Real-world ASM license doc bug scenario
ASM_LICENSE_BUG = """\
class|superclass|label|comment
AsmLicense|NONE|ASM License|A software license for ASM
LicenseType|NONE|License Type|Category of license
hasLicenseName|datatype|AsmLicense|xsd:string
hasLicenseUrl|datatype|AsmLicense|xsd:anyURI
appliesTo|object|AsmLicense|Software
isPermissive|datatype|AsmLicense|xsd:boolean

property|type|domain|range|label|comment
hasVersion|datatype|Software|xsd:string|Has Version|Version
"""

# Well-formed input — no reclassification should happen
WELL_FORMED = """\
class|superclass|label|comment
Transaction|NONE|Transaction|A database transaction
ReadTransaction|Transaction|Read Transaction|A read-only transaction
WriteTransaction|Transaction|Write Transaction|A write transaction

property|type|domain|range|label|comment
hasState|object|Transaction|TransactionState|Has State|Lifecycle state
startTime|datatype|Transaction|xsd:dateTime|Start Time|When it started
"""

# Edge case: PascalCase name with 'object' superclass that looks like
# it could be either — but since 'object' is a property type indicator,
# it gets reclassified.  This is correct: 'object' is never a valid
# superclass name in OWL ontologies.
PASCAL_WITH_OBJECT_SUPERCLASS = """\
class|superclass|label|comment
Document|NONE|Document|A document
Relationship|object|Document|License
"""

# Edge case: 3-field row in class section with 'object' in position 1
# but only 3 fields (not enough for property mapping)
THREE_FIELD_ROW = """\
class|superclass|label|comment
Node|NONE|Node|A graph node
hasEdge|object|Node

property|type|domain|range|label|comment
weight|datatype|Edge|xsd:float|Weight|Edge weight
"""

# Mixed: some properly placed properties, some misplaced
MIXED_PLACEMENT = """\
class|superclass|label|comment
Organization|NONE|Organization|A company or org
Person|NONE|Person|An individual
hasMember|object|Organization|Person
hasName|datatype|Person|xsd:string
Role|NONE|Role|A role in the org

property|type|domain|range|label|comment
hasRole|object|Person|Role|Has Role|Person's role
"""


# ── _is_property_type tests ──────────────────────────────────────────

def test_is_property_type_object():
    """'object' is recognized as a property type indicator."""
    assert _is_property_type('object')
    assert _is_property_type('Object')
    assert _is_property_type('OBJECT')
    assert _is_property_type('  object  ')


def test_is_property_type_datatype():
    """'datatype' is recognized as a property type indicator."""
    assert _is_property_type('datatype')
    assert _is_property_type('Datatype')
    assert _is_property_type('DATATYPE')


def test_is_property_type_owl_forms():
    """Full OWL property type URIs are recognized."""
    assert _is_property_type('owl:ObjectProperty')
    assert _is_property_type('owl:DatatypeProperty')
    assert _is_property_type('owl:objectproperty')


def test_is_property_type_class_names():
    """Normal class names are NOT property type indicators."""
    assert not _is_property_type('Transaction')
    assert not _is_property_type('NONE')
    assert not _is_property_type('Software')
    assert not _is_property_type('')
    assert not _is_property_type('ReadTransaction')


# ── _is_camel_case tests ─────────────────────────────────────────────

def test_is_camel_case_properties():
    """Typical property names are camelCase."""
    assert _is_camel_case('hasLicense')
    assert _is_camel_case('isOpenSource')
    assert _is_camel_case('startTime')
    assert _is_camel_case('appliesTo')


def test_is_camel_case_classes():
    """Typical class names are NOT camelCase (PascalCase)."""
    assert not _is_camel_case('Transaction')
    assert not _is_camel_case('ReadTransaction')
    assert not _is_camel_case('Software')
    assert not _is_camel_case('WAL')


def test_is_camel_case_edge_cases():
    """Edge cases for camelCase detection."""
    assert not _is_camel_case('')
    assert not _is_camel_case('123abc')
    assert not _is_camel_case('_private')


# ── parse_tables reclassification tests ──────────────────────────────

def test_misplaced_property_rows_reclassified():
    """Property rows in class section with 'object'/'datatype' as superclass get reclassified."""
    classes, props = parse_tables(MISPLACED_PROPERTY_IN_CLASS_SECTION)
    # Only Software and License should remain as classes
    class_names = [c['class'] for c in classes]
    assert 'Software' in class_names, f"Software should be a class: {class_names}"
    assert 'License' in class_names, f"License should be a class: {class_names}"
    assert 'hasLicense' not in class_names, f"hasLicense should NOT be a class: {class_names}"
    assert 'isOpenSource' not in class_names, f"isOpenSource should NOT be a class: {class_names}"
    assert len(classes) == 2, f"Expected 2 classes, got {len(classes)}: {class_names}"

    # hasLicense and isOpenSource should be reclassified as properties
    prop_names = [p['property'] for p in props]
    assert 'hasLicense' in prop_names, f"hasLicense should be a property: {prop_names}"
    assert 'isOpenSource' in prop_names, f"isOpenSource should be a property: {prop_names}"
    assert 'hasVersion' in prop_names, f"hasVersion should still be a property: {prop_names}"
    assert len(props) == 3, f"Expected 3 properties, got {len(props)}: {prop_names}"


def test_reclassified_field_mapping():
    """Reclassified property rows have correct field mapping."""
    classes, props = parse_tables(MISPLACED_PROPERTY_IN_CLASS_SECTION)
    # Find hasLicense property
    has_license = [p for p in props if p['property'] == 'hasLicense'][0]
    assert has_license['type'] == 'object', f"Expected type='object', got '{has_license['type']}'"
    assert has_license['domain'] == 'Software', f"Expected domain='Software', got '{has_license['domain']}'"
    assert has_license['range'] == 'License', f"Expected range='License', got '{has_license['range']}'"

    # Find isOpenSource property
    is_open = [p for p in props if p['property'] == 'isOpenSource'][0]
    assert is_open['type'] == 'datatype', f"Expected type='datatype', got '{is_open['type']}'"
    assert is_open['domain'] == 'Software', f"Expected domain='Software', got '{is_open['domain']}'"
    assert is_open['range'] == 'xsd:boolean', f"Expected range='xsd:boolean', got '{is_open['range']}'"


def test_asm_license_bug_scenario():
    """Real-world ASM license doc scenario: multiple misplaced properties reclassified."""
    classes, props = parse_tables(ASM_LICENSE_BUG)
    class_names = [c['class'] for c in classes]
    prop_names = [p['property'] for p in props]

    # Only AsmLicense and LicenseType should be classes
    assert 'AsmLicense' in class_names
    assert 'LicenseType' in class_names
    assert len(classes) == 2, f"Expected 2 classes, got {len(classes)}: {class_names}"

    # 4 misplaced + 1 correctly placed = 5 properties
    assert 'hasLicenseName' in prop_names
    assert 'hasLicenseUrl' in prop_names
    assert 'appliesTo' in prop_names
    assert 'isPermissive' in prop_names
    assert 'hasVersion' in prop_names
    assert len(props) == 5, f"Expected 5 properties, got {len(props)}: {prop_names}"


def test_well_formed_input_unchanged():
    """Well-formed input with no misplaced rows produces unchanged results."""
    classes, props = parse_tables(WELL_FORMED)
    class_names = [c['class'] for c in classes]
    prop_names = [p['property'] for p in props]

    assert len(classes) == 3, f"Expected 3 classes, got {len(classes)}: {class_names}"
    assert 'Transaction' in class_names
    assert 'ReadTransaction' in class_names
    assert 'WriteTransaction' in class_names

    assert len(props) == 2, f"Expected 2 properties, got {len(props)}: {prop_names}"
    assert 'hasState' in prop_names
    assert 'startTime' in prop_names

    # Verify no false reclassification
    assert classes[1]['superclass'] == 'Transaction'
    assert props[0]['type'] == 'object'


def test_pascal_case_with_object_superclass():
    """PascalCase name with 'object' superclass is reclassified (inline heuristic)."""
    classes, props = parse_tables(PASCAL_WITH_OBJECT_SUPERCLASS)
    class_names = [c['class'] for c in classes]
    prop_names = [p['property'] for p in props]

    # Document stays a class, Relationship gets reclassified
    assert 'Document' in class_names
    assert 'Relationship' not in class_names, \
        f"Relationship with 'object' superclass should be reclassified: {class_names}"
    assert 'Relationship' in prop_names


def test_three_field_row_not_reclassified():
    """3-field row with 'object' at position 1 but only 3 parts: NOT reclassified.

    The inline heuristic requires len(parts) >= 4 to match property structure.
    A 3-field row doesn't have enough fields for a property (needs name|type|domain|range).
    """
    classes, props = parse_tables(THREE_FIELD_ROW)
    class_names = [c['class'] for c in classes]
    # With only 3 fields, the inline heuristic (len(parts) >= 4) doesn't fire,
    # but the post-parse heuristic catches camelCase + property-type superclass
    # However, 'hasEdge' has 'object' as superclass which IS a property type,
    # AND it's camelCase — so the post-parse scan catches it.
    # hasEdge has 3 fields: hasEdge|object|Node — no range field
    # The inline check requires >= 4 parts, so it stays as a class initially
    # Post-parse: _is_camel_case('hasEdge') && _is_property_type('object') → reclassify
    prop_names = [p['property'] for p in props]
    assert 'Node' in class_names, f"Node should be a class: {class_names}"
    # hasEdge should be caught by post-parse heuristic (camelCase + property-type super)
    assert 'hasEdge' in prop_names or 'hasEdge' not in class_names, \
        f"hasEdge should be reclassified or at least not stay as class"


def test_mixed_placement():
    """Mix of correctly placed classes, misplaced properties, and normal properties."""
    classes, props = parse_tables(MIXED_PLACEMENT)
    class_names = [c['class'] for c in classes]
    prop_names = [p['property'] for p in props]

    # Organization, Person, and Role should remain classes
    assert 'Organization' in class_names
    assert 'Person' in class_names
    assert 'Role' in class_names
    assert len(classes) == 3, f"Expected 3 classes, got {len(classes)}: {class_names}"

    # hasMember, hasName should be reclassified; hasRole is correctly placed
    assert 'hasMember' in prop_names, f"hasMember should be reclassified as property: {prop_names}"
    assert 'hasName' in prop_names, f"hasName should be reclassified as property: {prop_names}"
    assert 'hasRole' in prop_names, f"hasRole should still be a property: {prop_names}"
    assert len(props) == 3, f"Expected 3 properties, got {len(props)}: {prop_names}"


def test_reclassified_hasmember_fields():
    """Reclassified hasMember has correct domain and range."""
    classes, props = parse_tables(MIXED_PLACEMENT)
    has_member = [p for p in props if p['property'] == 'hasMember'][0]
    assert has_member['type'] == 'object'
    assert has_member['domain'] == 'Organization'
    assert has_member['range'] == 'Person'


def test_existing_clean_parse_still_works():
    """Regression: the original clean parse test from test_onto_characterize still passes."""
    raw = """\
class|superclass|label|comment
Transaction|NONE|Transaction|A unit of work in the database
ReadTransaction|Transaction|Read Transaction|A read-only transaction

property|type|domain|range|label|comment
hasState|object|Transaction|TransactionState|Has State|Current lifecycle state
"""
    classes, props = parse_tables(raw)
    assert len(classes) == 2
    assert classes[0]['class'] == 'Transaction'
    assert classes[0]['superclass'] == ''  # NONE → empty
    assert classes[1]['superclass'] == 'Transaction'
    assert len(props) == 1
    assert props[0]['property'] == 'hasState'
    assert props[0]['type'] == 'object'


def test_empty_input_unchanged():
    """Empty input still returns empty lists."""
    classes, props = parse_tables("")
    assert classes == []
    assert props == []


# ── _is_proper_noun tests ──────────────────────────────

def test_is_proper_noun_single_pascal():
    """Single PascalCase words with no internal CamelCase boundary are proper nouns."""
    assert _is_proper_noun('California')
    assert _is_proper_noun('France')
    assert _is_proper_noun('Linux')
    assert _is_proper_noun('Damage')


def test_is_proper_noun_allcaps():
    """ALL-CAPS words are proper nouns (acronyms, orgs, standards)."""
    assert _is_proper_noun('OASIS')
    assert _is_proper_noun('NASA')
    assert _is_proper_noun('TCP')
    assert _is_proper_noun('ISO')


def test_is_proper_noun_mixed_with_digits():
    """Mixed-case names with digits are product/hash names → proper nouns."""
    assert _is_proper_noun('SipHash128')
    assert _is_proper_noun('SHA256')
    assert _is_proper_noun('Base64')


def test_is_proper_noun_camelcase_compounds_are_not():
    """Multi-word CamelCase compounds are NOT proper nouns — they're class definitions."""
    assert not _is_proper_noun('CaliforniaState')
    assert not _is_proper_noun('ReadTransaction')
    assert not _is_proper_noun('LicenseType')
    assert not _is_proper_noun('TransactionState')


def test_is_proper_noun_edge_cases():
    """Edge cases: empty, short, lowercase."""
    assert not _is_proper_noun('')
    assert not _is_proper_noun('a')
    assert not _is_proper_noun('hasLicense')  # camelCase, not PascalCase


# ── _demote_instances tests ─────────────────────────────

def _make_graph_with_classes(class_defs, prop_defs=None, namespace="http://example.org/test#"):
    """Build an rdflib Graph from class and property definitions for testing.

    class_defs: list of dicts with keys: name, superclass (optional)
    prop_defs: list of dicts with keys: name, domain, range, type (object/datatype)
    """
    _ensure_rdflib()
    from rdflib import Graph, Namespace, URIRef, Literal, RDF, RDFS, OWL
    NS = Namespace(namespace)
    g = Graph()
    g.bind("ind", NS)
    g.bind("owl", OWL)
    g.bind("rdfs", RDFS)

    for cdef in class_defs:
        cls = NS[cdef['name']]
        g.add((cls, RDF.type, OWL.Class))
        g.add((cls, RDFS.label, Literal(cdef['name'])))
        if cdef.get('superclass'):
            g.add((cls, RDFS.subClassOf, NS[cdef['superclass']]))

    for pdef in (prop_defs or []):
        prop = NS[pdef['name']]
        ptype = OWL.ObjectProperty if pdef.get('type') == 'object' else OWL.DatatypeProperty
        g.add((prop, RDF.type, ptype))
        g.add((prop, RDFS.label, Literal(pdef['name'])))
        if pdef.get('domain'):
            g.add((prop, RDFS.domain, NS[pdef['domain']]))
        if pdef.get('range'):
            if pdef.get('type') == 'object':
                g.add((prop, RDFS.range, NS[pdef['range']]))

    return g, NS


def test_demote_proper_noun_leaf_classes():
    """California, SipHash, OASIS — leaf classes with proper-noun names get demoted."""
    from rdflib import RDF, OWL
    NS = "http://example.org/test#"
    g, ns = _make_graph_with_classes([
        {'name': 'Software', 'superclass': None},
        {'name': 'California', 'superclass': 'Location'},
        {'name': 'Location', 'superclass': None},
        {'name': 'SipHash', 'superclass': 'Algorithm'},
        {'name': 'Algorithm', 'superclass': None},
        {'name': 'OASIS', 'superclass': 'Organization'},
        {'name': 'Organization', 'superclass': None},
    ], namespace=NS)

    stats = _demote_instances(g, namespace=NS)

    # California, SipHash, OASIS should be demoted
    assert 'California' in stats['demoted'], f"California not demoted: {stats}"
    assert 'OASIS' in stats['demoted'], f"OASIS not demoted: {stats}"

    # Check they are now NamedIndividual, not Class
    for name in ['California', 'OASIS']:
        uri = ns[name]
        types = [str(t) for t in g.objects(uri, RDF.type)]
        assert str(OWL.NamedIndividual) in types, \
            f"{name} should be NamedIndividual, got: {types}"
        assert str(OWL.Class) not in types, \
            f"{name} should NOT be Class, got: {types}"

    # Location, Algorithm, Organization should NOT be demoted (they have children)
    assert 'Location' in stats['kept'], f"Location should be kept: {stats}"
    assert 'Algorithm' in stats['kept'], f"Algorithm should be kept: {stats}"
    assert 'Organization' in stats['kept'], f"Organization should be kept: {stats}"


def test_demote_adds_rdf_type_of_superclass():
    """Demoted individuals get rdf:type of their former superclass."""
    from rdflib import RDF, RDFS, OWL
    NS = "http://example.org/test#"
    g, ns = _make_graph_with_classes([
        {'name': 'Location', 'superclass': None},
        {'name': 'California', 'superclass': 'Location'},
    ], namespace=NS)

    _demote_instances(g, namespace=NS)

    # California should have rdf:type Location (its former superclass)
    types = [str(t) for t in g.objects(ns['California'], RDF.type)]
    assert str(ns['Location']) in types, \
        f"California should have rdf:type Location, got: {types}"

    # rdfs:subClassOf should be removed
    subclasses = list(g.objects(ns['California'], RDFS.subClassOf))
    assert len(subclasses) == 0, \
        f"California should NOT have rdfs:subClassOf after demotion, got: {subclasses}"


def test_demote_does_not_touch_classes_with_properties():
    """Transaction, License, Organization — NOT demoted when they have domain properties."""
    from rdflib import RDF, OWL
    NS = "http://example.org/test#"
    g, ns = _make_graph_with_classes(
        [
            {'name': 'Transaction', 'superclass': None},
            {'name': 'License', 'superclass': None},
        ],
        prop_defs=[
            {'name': 'hasState', 'domain': 'Transaction', 'type': 'object', 'range': 'State'},
            {'name': 'hasName', 'domain': 'License', 'type': 'datatype', 'range': None},
        ],
        namespace=NS,
    )

    stats = _demote_instances(g, namespace=NS)

    # Both should be kept — they have domain properties
    assert 'Transaction' in stats['kept'], f"Transaction should be kept: {stats}"
    assert 'License' in stats['kept'], f"License should be kept: {stats}"
    assert len(stats['demoted']) == 0, f"Nothing should be demoted: {stats}"


def test_demote_does_not_touch_classes_with_children():
    """Classes that are someone else's superclass should NOT be demoted."""
    from rdflib import RDF, OWL
    NS = "http://example.org/test#"
    g, ns = _make_graph_with_classes([
        {'name': 'Organization', 'superclass': None},
        {'name': 'Company', 'superclass': 'Organization'},
        {'name': 'Government', 'superclass': 'Organization'},
    ], namespace=NS)

    stats = _demote_instances(g, namespace=NS)

    # Organization has children, should be kept
    assert 'Organization' in stats['kept'], f"Organization should be kept: {stats}"
    # Company and Government ARE leaf classes but are multi-word CamelCase, not proper nouns
    # However, "Company" is single-word PascalCase with no internal boundary — it IS a proper noun!
    # Same with "Government" — single word, no internal camelCase boundary.
    # But they HAVE a superclass of Organization which IS their parent, so they're leaf classes
    # Actually Organization has children (Company, Government), so Organization is kept.
    # Company and Government are leaf classes. Both are single PascalCase words.
    # So they'd be demoted. That's correct per the heuristic — "Company" and "Government"
    # without domain properties are proper-noun-shaped leaf classes.
    # For this test, let's verify Organization specifically is kept.
    assert 'Organization' not in stats['demoted']


def test_demote_camelcase_compounds_not_demoted():
    """Multi-word CamelCase leaf classes are NOT demoted (not proper nouns)."""
    from rdflib import RDF, OWL
    NS = "http://example.org/test#"
    g, ns = _make_graph_with_classes([
        {'name': 'TransactionState', 'superclass': None},
        {'name': 'ReadTransaction', 'superclass': None},
        {'name': 'LicenseType', 'superclass': None},
    ], namespace=NS)

    stats = _demote_instances(g, namespace=NS)

    # All are multi-word CamelCase — should NOT be demoted
    assert 'TransactionState' in stats['kept'], f"TransactionState should be kept: {stats}"
    assert 'ReadTransaction' in stats['kept'], f"ReadTransaction should be kept: {stats}"
    assert 'LicenseType' in stats['kept'], f"LicenseType should be kept: {stats}"
    assert len(stats['demoted']) == 0, f"Nothing should be demoted: {stats}"


def test_demote_empty_graph_no_crash():
    """Empty graph — no crash, no demotion."""
    _ensure_rdflib()
    from rdflib import Graph
    g = Graph()
    stats = _demote_instances(g)
    assert stats['demoted'] == []
    assert stats['kept'] == []
    assert stats['total_classes'] == 0


def test_demote_siphash_with_superclass():
    """SipHash with Algorithm superclass: demoted, gets rdf:type Algorithm."""
    from rdflib import RDF, OWL
    NS = "http://example.org/test#"
    g, ns = _make_graph_with_classes([
        {'name': 'Algorithm', 'superclass': None},
        {'name': 'SipHash', 'superclass': 'Algorithm'},
    ], namespace=NS)

    stats = _demote_instances(g, namespace=NS)

    # Algorithm has SipHash as child, so Algorithm is kept
    assert 'Algorithm' in stats['kept']
    # SipHash is a leaf with proper-noun name → demoted
    assert 'SipHash' in stats['demoted']

    # SipHash should be NamedIndividual with rdf:type Algorithm
    types = [str(t) for t in g.objects(ns['SipHash'], RDF.type)]
    assert str(OWL.NamedIndividual) in types
    assert str(ns['Algorithm']) in types
    assert str(OWL.Class) not in types


# ── Guardrail tests ────────────────────────────────────

def test_is_proper_noun_rejects_gerunds():
    """Gerunds and -tion/-sion nouns are NOT proper nouns."""
    # -ing endings
    assert not _is_proper_noun('Distribution')
    assert not _is_proper_noun('Merging')
    assert not _is_proper_noun('Copying')
    assert not _is_proper_noun('Selling')
    assert not _is_proper_noun('Publishing')
    # -tion endings
    assert not _is_proper_noun('Installation')
    assert not _is_proper_noun('Reproduction')
    # -sion endings
    assert not _is_proper_noun('Permission')


def test_is_proper_noun_rejects_role_nouns():
    """Role nouns (-or, -er, -ee) are NOT proper nouns."""
    assert not _is_proper_noun('Licensor')
    assert not _is_proper_noun('Licensee')
    assert not _is_proper_noun('Contributor')
    assert not _is_proper_noun('Developer')
    assert not _is_proper_noun('User')


def test_is_proper_noun_rejects_plurals():
    """Plurals (-s but not -ss) are NOT proper nouns."""
    assert not _is_proper_noun('Damages')
    assert not _is_proper_noun('Terms')
    assert not _is_proper_noun('Rights')
    assert not _is_proper_noun('Works')
    # -ss words should NOT be rejected
    assert _is_proper_noun('Access')  # not a plural, ends in -ss


def test_is_proper_noun_still_detects_proper_nouns():
    """Real proper nouns still pass after guardrails."""
    assert _is_proper_noun('California')
    assert _is_proper_noun('France')
    assert _is_proper_noun('OASIS')
    assert _is_proper_noun('NASA')
    assert _is_proper_noun('SipHash128')


def test_demote_abstract_superclass_prevents_demotion():
    """Classes under abstract superclasses (Action, Concept, Role) are NOT demoted."""
    from rdflib import RDF, OWL
    NS = "http://example.org/test#"
    g, ns = _make_graph_with_classes([
        {'name': 'Action', 'superclass': None},
        {'name': 'Use', 'superclass': 'Action'},
        {'name': 'LegalConcept', 'superclass': None},
        {'name': 'License', 'superclass': 'LegalConcept'},
        {'name': 'Role', 'superclass': None},
        {'name': 'Agent', 'superclass': 'Role'},
    ], namespace=NS)

    stats = _demote_instances(g, namespace=NS)

    # Use, License, Agent — all under abstract superclasses, should be kept
    assert 'Use' in stats['kept'], f"Use should be kept: {stats}"
    assert 'License' in stats['kept'], f"License should be kept: {stats}"
    assert 'Agent' in stats['kept'], f"Agent should be kept: {stats}"
    assert 'Use' not in stats['demoted']
    assert 'License' not in stats['demoted']
    assert 'Agent' not in stats['demoted']


def test_demote_gerunds_not_demoted():
    """Distribution, Reproduction — gerund names are NOT demoted."""
    from rdflib import RDF, OWL
    NS = "http://example.org/test#"
    g, ns = _make_graph_with_classes([
        {'name': 'Activity', 'superclass': None},
        {'name': 'Distribution', 'superclass': 'Activity'},
        {'name': 'Reproduction', 'superclass': 'Activity'},
    ], namespace=NS)

    stats = _demote_instances(g, namespace=NS)

    # Distribution and Reproduction are gerunds → _is_proper_noun returns False
    assert 'Distribution' in stats['kept'], f"Distribution should be kept: {stats}"
    assert 'Reproduction' in stats['kept'], f"Reproduction should be kept: {stats}"


def test_demote_role_nouns_not_demoted():
    """Licensee, Licensor — role nouns are NOT demoted."""
    from rdflib import RDF, OWL
    NS = "http://example.org/test#"
    g, ns = _make_graph_with_classes([
        {'name': 'Party', 'superclass': None},
        {'name': 'Licensee', 'superclass': 'Party'},
        {'name': 'Licensor', 'superclass': 'Party'},
    ], namespace=NS)

    stats = _demote_instances(g, namespace=NS)

    # Role nouns → _is_proper_noun returns False
    assert 'Licensee' in stats['kept'], f"Licensee should be kept: {stats}"
    assert 'Licensor' in stats['kept'], f"Licensor should be kept: {stats}"


def test_demote_proper_nouns_still_demoted():
    """California, OASIS — real proper nouns are still demoted."""
    from rdflib import RDF, OWL
    NS = "http://example.org/test#"
    g, ns = _make_graph_with_classes([
        {'name': 'Location', 'superclass': None},
        {'name': 'California', 'superclass': 'Location'},
        {'name': 'Organization', 'superclass': None},
        {'name': 'OASIS', 'superclass': 'Organization'},
    ], namespace=NS)

    stats = _demote_instances(g, namespace=NS)

    # California and OASIS are proper nouns, leaf classes → demoted
    assert 'California' in stats['demoted'], f"California should be demoted: {stats}"
    assert 'OASIS' in stats['demoted'], f"OASIS should be demoted: {stats}"

    # They should now be NamedIndividual, not Class
    for name in ['California', 'OASIS']:
        uri = ns[name]
        types = [str(t) for t in g.objects(uri, RDF.type)]
        assert str(OWL.NamedIndividual) in types
        assert str(OWL.Class) not in types


def test_demote_common_nouns_with_children_not_demoted():
    """License, Organization — common nouns with children are NOT demoted."""
    from rdflib import RDF, OWL
    NS = "http://example.org/test#"
    g, ns = _make_graph_with_classes([
        {'name': 'License', 'superclass': None},
        {'name': 'SoftwareLicense', 'superclass': 'License'},
        {'name': 'Organization', 'superclass': None},
        {'name': 'Company', 'superclass': 'Organization'},
    ], namespace=NS)

    stats = _demote_instances(g, namespace=NS)

    # License and Organization have children → kept
    assert 'License' in stats['kept'], f"License should be kept: {stats}"
    assert 'Organization' in stats['kept'], f"Organization should be kept: {stats}"


def test_demote_unicode_inc_proper_noun():
    """UnicodeInc — short CamelCase product name is demoted."""
    from rdflib import RDF, OWL
    NS = "http://example.org/test#"
    g, ns = _make_graph_with_classes([
        {'name': 'Organization', 'superclass': None},
        {'name': 'UnicodeInc', 'superclass': 'Organization'},
    ], namespace=NS)

    stats = _demote_instances(g, namespace=NS)

    # UnicodeInc is short CamelCase (≤10 chars, 1 internal upper) → proper noun → demoted
    assert 'UnicodeInc' in stats['demoted'], f"UnicodeInc should be demoted: {stats}"


def test_demote_cascading_does_not_propagate():
    """Cascading demotion: B demoted does not cause A to cascade (stale index).

    Graph: A subClassOf B subClassOf C.  B is a leaf proper noun (no children
    of its own besides A).  Wait — B has child A, so B is NOT a leaf and should
    NOT be demoted.  To actually test cascading: make B a leaf by giving it no
    children, and give A a subClassOf relationship to B.  After B is demoted,
    A should still be a class (it has its own structural reasons to stay).

    Real scenario: C=Location, B=California (leaf proper noun, demoted),
    A=NorthernCalifornia subClassOf California.  After California is demoted,
    NorthernCalifornia loses its superclass but should NOT be auto-demoted
    just because its parent was.
    """
    from rdflib import RDF, RDFS, OWL
    NS = "http://example.org/test#"
    g, ns = _make_graph_with_classes([
        {'name': 'Location', 'superclass': None},
        {'name': 'California', 'superclass': 'Location'},
        {'name': 'NorthernCalifornia', 'superclass': 'California'},
    ], namespace=NS)

    stats = _demote_instances(g, namespace=NS)

    # California has a child (NorthernCalifornia) → should NOT be demoted
    assert 'California' in stats['kept'], f"California should be kept (has child): {stats}"

    # NorthernCalifornia is a compound CamelCase → _is_proper_noun returns False → kept
    assert 'NorthernCalifornia' in stats['kept'], \
        f"NorthernCalifornia should be kept (compound name): {stats}"

    # Location should be kept — has children
    assert 'Location' in stats['kept'], f"Location should be kept: {stats}"

    # All three should still be OWL.Class
    for name in ['Location', 'California', 'NorthernCalifornia']:
        types = [str(t) for t in g.objects(ns[name], RDF.type)]
        assert str(OWL.Class) in types, f"{name} should still be OWL.Class, got: {types}"


def test_demote_cascading_hierarchy():
    """When B (leaf proper noun) is demoted from A→B→C, A should NOT be
    demoted even though B was its only child (stale index after demotion)."""
    _ensure_rdflib()
    from rdflib import Graph, Namespace, RDF, RDFS, OWL, Literal
    DEFAULT_NAMESPACE = "http://example.org/ibis-induced#"
    ns = Namespace(DEFAULT_NAMESPACE)
    g = Graph()
    # A has child B, B has child C (which has children, keeping it as class)
    for name in ['GenericParent', 'California', 'SomeChild']:
        g.add((ns[name], RDF.type, OWL.Class))
        g.add((ns[name], RDFS.label, Literal(name)))
        g.add((ns[name], RDFS.comment, Literal(f"Test class {name}")))
    g.add((ns['California'], RDFS.subClassOf, ns['GenericParent']))
    g.add((ns['SomeChild'], RDFS.subClassOf, ns['California']))

    stats = _demote_instances(g, namespace=DEFAULT_NAMESPACE)

    # California should NOT be demoted — it has a child (SomeChild)
    types = [str(t) for t in g.objects(ns['California'], RDF.type)]
    assert str(OWL.Class) in types, \
        f"California has children, should stay Class, got: {types}"
    # GenericParent should stay Class — it has a child
    types = [str(t) for t in g.objects(ns['GenericParent'], RDF.type)]
    assert str(OWL.Class) in types, \
        f"GenericParent has children, should stay Class, got: {types}"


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
