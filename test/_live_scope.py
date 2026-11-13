# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A scope for live agent tests (kiro-cli, Claude Code) that create IBIS nodes.

IBISCreateIssue / IBISAddEvidence / DecisionRecord need a scope: an explicit
scope_id, an anchor, or the caller's active scope. A live test's sandbox run
directory has no active scope, so its prompts pass this scope explicitly. The scope node is MERGEd through
the test's own query function, so it exists whatever wiped the graph before.
"""
import time

MEMORY_WORKSPACE = "http://aws.amazon.com/neptune/memory/vocab#Workspace"
RDFS_LABEL = "http://www.w3.org/2000/01/rdf-schema#label"
DCTERMS_CREATED = "http://purl.org/dc/terms/created"
LIVE_SCOPE = "S-7e57ac7e0001"


def ensure_live_scope(query) -> str:
    """MERGE the live-test scope with ``query(cypher, params)``; return its
    short id for prompts (``scope_id='S-...'``)."""
    from neptune_memory.graph import _iri
    query(f"MERGE (s:`{MEMORY_WORKSPACE}` {{id: $id}}) "
          f"ON CREATE SET s.`{RDFS_LABEL}` = 'live test scope', "
          f"s.`{DCTERMS_CREATED}` = datetime($ts)",
          {"id": _iri("scope", LIVE_SCOPE),
           "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    return LIVE_SCOPE
