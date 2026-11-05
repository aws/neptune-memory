#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The JSON-LD validator and the storage path must agree on what is an edge.

Two exclusion sets exist for URI-valued properties: _NON_EDGE_REF_KEYS holds
the compact context terms ("source"), _NON_EDGE_REF_IRIS the expanded IRIs
(DCTERMS_SOURCE) — its own comment says it "catches prefixed forms like
dcterms:source in CreateEntity". _store_jsonld consults BOTH. The validator
consulted only the first, so the identical property stored fine spelled
"source" and was rejected "Unknown edge: dcterms:source" in the prefixed
spelling the architecture skill documents — making the documented
SourceRegistration property set unwritable in one CreateEntity call
(f-BUG-1).

Pure-function tests: no graph, no endpoint.
"""
import pytest

from neptune_memory import graph as G
from neptune_memory.vocab import (
    DCTERMS_SOURCE, DCTERMS_TITLE, MEMORY_SOURCE_REGISTRATION, MEMORY_URI,
)

CTX = G._JSONLD_CONTEXT


def _errors(doc):
    return G._validate_jsonld_doc(doc, {**CTX, **doc.get("@context", {})})


def _unknown_edge(errs):
    return [e for e in errs if e.startswith("Unknown edge")]


class TestPrefixedUriPropertiesAreNotEdges:

    def test_the_registry_node_the_ia_documents_validates(self):
        """The whole point: the documented registry property set, written in
        one call, in the prefixed form the skill shows."""
        errs = _errors({
            "@type": "memory:SourceRegistration",
            "dcterms:source": "https://github.com/valkey-io/valkey-bloom",
            "dcterms:title": "valkey-bloom",
            "memory:source_key": "github:valkey-io/valkey-bloom",
            "memory:adapter": "github",
            "memory:root_id": "valkey-io/valkey-bloom",
            "memory:enabled": True,
        })
        assert errs == [], errs

    def test_prefixed_dcterms_source_is_not_reported_as_an_unknown_edge(self):
        errs = _errors({"@type": "memory:SourceRegistration",
                        "dcterms:source": "https://example.com/x"})
        assert _unknown_edge(errs) == []

    def test_the_full_iri_spelling_is_also_accepted(self):
        """JSON-LD callers may send the expanded IRI directly; it expands to
        the same property and must classify the same way."""
        errs = _errors({"@type": "memory:SourceRegistration",
                        DCTERMS_SOURCE: "https://example.com/x"})
        assert _unknown_edge(errs) == []

    def test_the_compact_form_still_validates(self):
        """The spelling that always worked must keep working — the fix adds a
        path, it does not move one."""
        errs = _errors({"@type": "memory:SourceRegistration",
                        "source": "https://example.com/x"})
        assert errs == [], errs

    def test_both_spellings_agree(self):
        """The bug WAS the disagreement, so pin the equivalence rather than
        each side separately."""
        compact = _errors({"@type": "memory:SourceRegistration",
                           "source": "https://example.com/x"})
        prefixed = _errors({"@type": "memory:SourceRegistration",
                            "dcterms:source": "https://example.com/x"})
        assert compact == prefixed == []

    @pytest.mark.parametrize("key", ["memory:uri", MEMORY_URI])
    def test_other_uri_properties_classify_the_same_way(self, key):
        """memory:uri is in the same exclusion set and reached the same bad
        branch, so it must not be left behind by a source-only fix."""
        errs = _errors({"@type": "memory:Resource", key: "s3://b/k"})
        assert _unknown_edge(errs) == []

    def test_the_two_spellings_diverge_on_a_FORBIDDING_type_by_design(self):
        """AutoSDE flagged this divergence as unpinned. It is deliberate, and
        making the two symmetric would be a regression.

        On a type that forbids the property the prefixed spelling errors while
        the compact one passes silently, because the compact set is consulted
        as part of `skip` (never validated) and the IRI set is consulted by the
        new branch (validated against `allowed`).

        The asymmetry cannot be removed by routing both through the same check:
        `_NON_EDGE_REF_KEYS` also carries RESPONSE-ONLY keys -- `interaction`,
        `version_id`, `prev_version_id`, `scaffold_*` -- which exist so a
        caller can round-trip a response document back in without it being
        rejected for properties the server itself added. Validating the compact
        set would start failing exactly that round-trip.

        Nor is the prefixed side a regression: before the fix those same
        prefixed keys were rejected too, just as "Unknown edge" instead of as a
        disallowed property. The accept/reject outcome is unchanged; only the
        message improved.
        """
        prefixed = _errors({"@type": "ibis:Issue",
                            "dcterms:description": "q?",
                            "dcterms:source": "https://example.com/x"})
        compact = _errors({"@type": "ibis:Issue",
                           "dcterms:description": "q?",
                           "source": "https://example.com/x"})
        # Prefixed: rejected, and as a disallowed property rather than an edge.
        assert any("not allowed" in e for e in prefixed)
        assert _unknown_edge(prefixed) == []
        # Compact: skipped outright, so no error. If this ever starts erroring,
        # check what it does to response round-tripping before accepting it.
        assert compact == []

    def test_a_response_only_compact_key_round_trips(self):
        """The reason the compact set is skipped rather than validated."""
        for key in ("interaction", "version_id", "scaffold_issue"):
            errs = _errors({"@type": "memory:Resource", key: "resource/R-1"})
            assert errs == [], f"{key} must round-trip, got {errs}"


class TestTheFixDoesNotWeakenValidation:

    def test_a_real_unknown_edge_is_still_rejected(self):
        errs = _errors({"@type": "memory:SourceRegistration",
                        "memory:notAnEdgeAtAll": "resource/R-1"})
        assert errs, "an undeclared property must still be reported"

    def test_a_uri_property_on_a_type_that_forbids_it_still_errors(self):
        """The excluded-IRI branch falls through to the allowed-property
        check on purpose. Skipping validation outright would let any type
        carry any URI property — a silently wrong write, which is worse than
        the rejection this bug was about."""
        errs = _errors({"@type": "ibis:Issue",
                        "dcterms:source": "https://example.com/x"})
        assert errs, "dcterms:source is not an Issue property"
        assert _unknown_edge(errs) == [], \
            "and it must be reported as a disallowed PROPERTY, not an edge"
        assert any("not allowed" in e for e in errs), errs

    def test_the_two_exclusion_sets_cover_the_same_properties(self):
        """A property added to one set and not the other reopens exactly this
        bug, in whichever direction was missed."""
        from_keys = {G._expand_term(k, CTX) for k in G._NON_EDGE_REF_KEYS}
        assert from_keys == set(G._NON_EDGE_REF_IRIS), (
            "compact-key set and expanded-IRI set disagree: "
            f"{from_keys ^ set(G._NON_EDGE_REF_IRIS)}")

    def test_dcterms_source_is_an_allowed_registry_property(self):
        """The premise of the bug: ia_schema permits it on the node, so a
        rejection was never the schema's intent."""
        import neptune_memory.ia_schema as S
        allowed = S._PROPS[MEMORY_SOURCE_REGISTRATION]
        assert DCTERMS_SOURCE in allowed
        assert DCTERMS_TITLE in allowed

    def test_dcterms_source_is_not_a_known_edge(self):
        """The other premise: it is not in KNOWN_EDGES, which is why the
        edge branch rejected it. If this ever becomes an edge, the fix above
        is wrong and this test says so."""
        import neptune_memory.ia_schema as S
        assert DCTERMS_SOURCE not in S.KNOWN_EDGES
