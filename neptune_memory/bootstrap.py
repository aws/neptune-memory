# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Graph bootstrap for NeptuneMemory.

Shared by bin/setup (deploy) and tests (preamble).
All functions take a query callable: q(cypher, params=None) -> list[dict].
"""

from neptune_memory.vocab import (MEMORY, RDFS, SKOS, MEMORY_GRAPH_VERSION,
                   MEMORY_GRAPH_VERSION_ID as GRAPH_VERSION_ID,
                   MEMORY_GRAPH_VERSION_EMBEDDINGS_ID, DEFAULT_EMBEDDING_MODEL,
                   MEMORY_EMBEDDING_MODEL, MEMORY_EMBEDDING_STATE, MEMORY_EMBEDDING_CONFIG,
                   SKOS_CONCEPT, SKOS_CONCEPT_SCHEME, RDFS_LABEL, SKOS_IN_SCHEME,
                   SKOS_PREF_LABEL, SKOS_NARROWER,
                   RDFS_SUB_CLASS_OF,
                   MEMORY_SCOPE_TYPE, MEMORY_WORKSPACE, MEMORY_FEATURE,
                   MEMORY_COMPONENT, MEMORY_FOCUS, MEMORY_INITIATIVE,
                   MEMORY_EPIC, MEMORY_SPRINT, MEMORY_MILESTONE,
                   MEMORY_PROJECT, MEMORY_TASK, MEMORY_BUG,
                   MEMORY_TOOL_ACTION, MEMORY_RESOURCE,
                   MEMORY_SOURCE_REGISTRATION,
                   MEMORY_ROOM, ORG_ORGANIZATION,
                   MEMORY_AGENT_RUN, MEMORY_HARNESS_VERSION, MEMORY_MODEL_VERSION,
                   MEMORY_SCOPE_CONTEXT_SNAPSHOT, PROV_ACTIVITY, PROV_ENTITY,
                   FACET_DOMAIN, FACET_LIFECYCLE,
                   MEMORY_MEACULPA, OA_ANNOTATION, DCTERMS_CREATED,
                   MEACULPA_SCHEMES, meaculpa_concept_iri,
                   MCA_SCOPE_NAME, mca_scope_local)

STATUSES = [
    "open", "resolved", "superseded",
    "exploring", "adopted", "rejected",
    "active", "upheld", "revised", "deprecated",
    "backlog", "ready", "blocked", "done",
    "failed",
]

SCOPE_SUBTYPES = [
    MEMORY_PROJECT, MEMORY_WORKSPACE, MEMORY_FEATURE, MEMORY_COMPONENT,
    MEMORY_FOCUS, MEMORY_INITIATIVE, MEMORY_EPIC, MEMORY_SPRINT,
    MEMORY_MILESTONE,
]


# -- Bootstrap ----------------------------------------------------------------

def bootstrap(q, embedding_model=None, config_path=None):
    """Idempotent bootstrap: GraphVersion + StatusScheme + ScopeHierarchy.

    Args:
        q: callable(cypher, params=None) -> list[dict]
        embedding_model: Legacy Bedrock model ID. Explicit model/configuration
            must match an existing graph. New graphs use the selected provider.
            Changing an existing vector space requires a separate migration.
        config_path: Provider configuration file; "" for none (the built-in
            provider of the legacy model); None reads
            NEPTUNE_MEMORY_EMBEDDING_CONFIG.

    Returns:
        dict with keys: graph_version, status_count, embedding_model

    Raises:
        RuntimeError: if graph has a different GraphVersion (needs migration)
    """
    import os
    import json
    from neptune_memory.embedding_providers import (
        CONFIG_ENV, LEGACY_MODEL_ENV, EmbeddingError, configured_provider, legacy_identities,
        require_graph_identity,
    )
    # config_path: the selected provider configuration ("" for none);
    # None reads NEPTUNE_MEMORY_EMBEDDING_CONFIG, as the server does.
    if config_path is None:
        config_path = os.environ.get(CONFIG_ENV, "")
    configured = bool(config_path)
    explicit_model = embedding_model or os.environ.get(LEGACY_MODEL_ENV)

    def _provider(stored=None):
        # A configuration file wins; otherwise an explicit legacy model id,
        # else the graph's recorded model, else the default.
        provider = configured_provider(legacy_model=None if configured else (explicit_model or stored),
                                       config_path=config_path)
        if configured and embedding_model and embedding_model != provider.identity:
            raise EmbeddingError(f"Explicit embedding model {embedding_model} conflicts with the provider "
                                 f"configuration ({provider.identity})")
        return provider

    # GraphVersion
    all_gv = q(f"MATCH (gv:`{MEMORY_GRAPH_VERSION}`) RETURN gv.id AS id, gv.status AS status, "
               f"gv.`{MEMORY_EMBEDDING_MODEL}` AS emb_model, "
               f"gv.`{MEMORY_EMBEDDING_STATE}` AS embedding_state")
    ids = {r["id"] for r in all_gv}
    matching = [r for r in all_gv if r["id"] == GRAPH_VERSION_ID]
    if len(matching) > 1:
        # Two hosts bootstrapped one new graph at once before bootstrap used
        # MERGE. Embedding refuses such a graph, so bootstrap must too.
        raise EmbeddingError(f"Found {len(matching)} GraphVersion nodes with id {GRAPH_VERSION_ID}; "
                             "keep the one whose embedding model the graph's vectors use and delete the others")
    if GRAPH_VERSION_ID in ids:
        gv = matching[0]
        stored = gv.get("emb_model")
        provider = _provider(stored)
        # Refuses another vector space; a graph with no recorded model or
        # state is adopted only by the original default model.
        require_graph_identity(provider, [{"model": stored, "state": gv.get("embedding_state")}])
        if not stored:
            q(f"MATCH (gv:`{MEMORY_GRAPH_VERSION}` {{id: $id}}) "
              f"SET gv.`{MEMORY_EMBEDDING_MODEL}` = $m",
              {"id": GRAPH_VERSION_ID, "m": provider.identity})
        model = stored or provider.identity
        _mark_embedding_providers(q, model)
    elif not all_gv:
        provider = _provider()  # refuses an unsupported model before any write
        if provider.identity not in legacy_identities(type(provider)):
            # An unversioned populated graph has no trustworthy vector identity.
            count = q("MATCH (n) RETURN count(n) AS count")
            if not count or count[0].get("count") != 0:
                raise EmbeddingError(f"Cannot assign provider {provider.identity} to a populated "
                                     "unversioned graph")
        # MERGE, then check what the graph holds: when two hosts bootstrap one
        # new graph at once, one GraphVersion is created and the host whose
        # provider lost is refused here instead of writing other vectors.
        rows = q(f"MERGE (gv:`{MEMORY_GRAPH_VERSION}` {{id: $id}}) "
                 f"ON CREATE SET gv.status = 'active', gv.`{MEMORY_EMBEDDING_MODEL}` = $m, "
                 f"gv.`{MEMORY_EMBEDDING_STATE}` = 'ready', gv.`{MEMORY_EMBEDDING_CONFIG}` = $config "
                 f"RETURN gv.`{MEMORY_EMBEDDING_MODEL}` AS model, gv.`{MEMORY_EMBEDDING_STATE}` AS state",
                 {"id": GRAPH_VERSION_ID, "m": provider.identity,
                  "config": json.dumps(provider.config, sort_keys=True)})
        # A graph always answers MERGE ... RETURN with the one node; a
        # recording query function (tests, ci/bf2's surface capture) may
        # answer nothing, which leaves nothing to compare.
        if rows:
            require_graph_identity(provider, rows)
        model = provider.identity
        _mark_embedding_providers(q, model)
    else:
        raise RuntimeError(
            f"Graph has version(s) {ids} but this server requires {GRAPH_VERSION_ID}. "
            f"The graph needs migration — see bin/migrations/README.md")

    # StatusScheme
    scheme_id = f"{MEMORY}StatusScheme"
    q(f"MERGE (s:`{SKOS_CONCEPT_SCHEME}` {{id: $id}}) SET s.`{RDFS_LABEL}` = 'StatusScheme'",
      {"id": scheme_id})

    # Status concepts + inScheme edges
    for s in STATUSES:
        sid = f"{MEMORY}status-{s}"
        q(f"MERGE (c:`{SKOS_CONCEPT}` {{id: $id}}) "
          f"SET c.`{RDFS_LABEL}` = $lbl, c.`{SKOS_PREF_LABEL}` = $lbl",
          {"id": sid, "lbl": s})
        q(f"MATCH (c {{id: $cid}}), (s {{id: $sid}}) MERGE (c)-[:`{SKOS_IN_SCHEME}`]->(s)",
          {"cid": sid, "sid": scheme_id})

    # Scope hierarchy: memory:Scope root + rdfs:subClassOf edges
    q(f"MERGE (n {{id: $id}})", {"id": MEMORY_SCOPE_TYPE})
    for sub in SCOPE_SUBTYPES:
        q(f"MERGE (n {{id: $id}})", {"id": sub})
        q(f"MATCH (sub {{id: $sub}}), (root {{id: $root}}) "
          f"MERGE (sub)-[:`{RDFS_SUB_CLASS_OF}`]->(root)",
          {"sub": sub, "root": MEMORY_SCOPE_TYPE})

    # Task hierarchy: memory:Bug rdfs:subClassOf memory:Task
    q(f"MERGE (c {{id: $c}}) MERGE (p {{id: $p}}) "
      f"MERGE (c)-[:`{RDFS_SUB_CLASS_OF}`]->(p)",
      {"c": MEMORY_BUG, "p": MEMORY_TASK})

    # Resource hierarchy: memory:ToolAction rdfs:subClassOf memory:Resource
    q(f"MERGE (c {{id: $c}}) MERGE (p {{id: $p}}) "
      f"MERGE (c)-[:`{RDFS_SUB_CLASS_OF}`]->(p)",
      {"c": MEMORY_TOOL_ACTION, "p": MEMORY_RESOURCE})

    # Source registry: memory:SourceRegistration rdfs:subClassOf memory:Resource
    q(f"MERGE (c {{id: $c}}) MERGE (p {{id: $p}}) "
      f"MERGE (c)-[:`{RDFS_SUB_CLASS_OF}`]->(p)",
      {"c": MEMORY_SOURCE_REGISTRATION, "p": MEMORY_RESOURCE})

    # Room hierarchy: memory:Room rdfs:subClassOf org:Organization
    q(f"MERGE (c {{id: $c}}) MERGE (p {{id: $p}}) "
      f"MERGE (c)-[:`{RDFS_SUB_CLASS_OF}`]->(p)",
      {"c": MEMORY_ROOM, "p": ORG_ORGANIZATION})

    # Agent runs: memory:AgentRun is a prov:Activity; the records of what a
    # run used (harness, model, scope context) are prov:Entity subclasses.
    for _c, _p in ((MEMORY_AGENT_RUN, PROV_ACTIVITY),
                   (MEMORY_HARNESS_VERSION, PROV_ENTITY),
                   (MEMORY_MODEL_VERSION, PROV_ENTITY),
                   (MEMORY_SCOPE_CONTEXT_SNAPSHOT, PROV_ENTITY)):
        q(f"MERGE (c {{id: $c}}) MERGE (p {{id: $p}}) "
          f"MERGE (c)-[:`{RDFS_SUB_CLASS_OF}`]->(p)",
          {"c": _c, "p": _p})

    # Steering feedback SKOS hierarchy (MCA Epoch 1, §2)
    # Parent concept in lifecycle facet + 4 signal children + cross-scope-dependency in domain facet
    for facet_id, facet_label in [(FACET_LIFECYCLE, "lifecycle"), (FACET_DOMAIN, "domain")]:
        q(f"MERGE (s:`{SKOS_CONCEPT_SCHEME}` {{id: $id}}) SET s.`{RDFS_LABEL}` = $lbl",
          {"id": facet_id, "lbl": facet_label})

    _STEERING_TAGS = {
        "steering-feedback": {"facet": FACET_LIFECYCLE, "children": [
            "steering-aha", "steering-known", "steering-noise", "steering-wrong"]},
        "cross-scope-dependency": {"facet": FACET_DOMAIN, "children": []},
    }
    def _concept_id_for(label):
        """Vocabulary-namespace concept ID — merge-safe across graphs.
        Uses memory: namespace like status concepts (memory:status-open)."""
        return f"{MEMORY}{label}"
    for label, info in _STEERING_TAGS.items():
        cid = _concept_id_for(label)
        q(f"MERGE (c:`{SKOS_CONCEPT}` {{id: $cid}}) "
          f"SET c.`{SKOS_PREF_LABEL}` = $lbl, c.`{RDFS_LABEL}` = $lbl",
          {"lbl": label, "cid": cid})
        q(f"MATCH (c {{id: $cid}}), (s {{id: $sid}}) "
          f"MERGE (c)-[:`{SKOS_IN_SCHEME}`]->(s)",
          {"cid": cid, "sid": info["facet"]})
        for child in info["children"]:
            child_cid = _concept_id_for(child)
            q(f"MERGE (c:`{SKOS_CONCEPT}` {{id: $cid}}) "
              f"SET c.`{SKOS_PREF_LABEL}` = $lbl, c.`{RDFS_LABEL}` = $lbl",
              {"lbl": child, "cid": child_cid})
            q(f"MATCH (c {{id: $cid}}), (s {{id: $sid}}) "
              f"MERGE (c)-[:`{SKOS_IN_SCHEME}`]->(s)",
              {"cid": child_cid, "sid": info["facet"]})
            q(f"MATCH (p {{id: $pid}}), (c {{id: $cid}}) "
              f"MERGE (p)-[:`{SKOS_NARROWER}`]->(c)",
              {"pid": cid, "cid": child_cid})

    bootstrap_meaculpa(q)

    return {"graph_version": GRAPH_VERSION_ID, "status_count": len(STATUSES),
            "embedding_model": model}


def mca_scope_iri():
    """Full IRI of the /__MCA system scope (same id ScopeCreate(ensure) derives)."""
    from neptune_memory.graph import _iri
    return _iri("scope", mca_scope_local())


def bootstrap_meaculpa(q):
    """MeaCulpa vocabulary and the /__MCA scope.

    Four SKOS schemes with their concepts, memory:MeaCulpa rdfs:subClassOf
    oa:Annotation, and the /__MCA workspace scope. Idempotent: MERGE only,
    and the scope's created timestamp is set ON CREATE. Batched (UNWIND) so
    the per-test preamble stays cheap.
    """
    schemes = [{"id": sch, "lbl": sch[len(MEMORY):]} for sch in MEACULPA_SCHEMES]
    concepts = [{"cid": meaculpa_concept_iri(sch, lbl), "lbl": lbl, "sch": sch}
                for sch, lbls in MEACULPA_SCHEMES.items() for lbl in lbls]
    q(f"UNWIND $rows AS r MERGE (s:`{SKOS_CONCEPT_SCHEME}` {{id: r.id}}) "
      f"SET s.`{RDFS_LABEL}` = r.lbl", {"rows": schemes})
    q(f"UNWIND $rows AS r MERGE (c:`{SKOS_CONCEPT}` {{id: r.cid}}) "
      f"SET c.`{SKOS_PREF_LABEL}` = r.lbl, c.`{RDFS_LABEL}` = r.lbl", {"rows": concepts})
    q(f"UNWIND $rows AS r MATCH (c {{id: r.cid}}), (s {{id: r.sch}}) "
      f"MERGE (c)-[:`{SKOS_IN_SCHEME}`]->(s)", {"rows": concepts})

    q(f"MERGE (c {{id: $c}}) MERGE (p {{id: $p}}) "
      f"MERGE (c)-[:`{RDFS_SUB_CLASS_OF}`]->(p)",
      {"c": MEMORY_MEACULPA, "p": OA_ANNOTATION})

    # The scope IRI needs the graph endpoint. A caller whose q reaches a real
    # graph has already resolved it; only a recording q with no graph (the
    # bootstrap surface capture) lands here without one. The MeaCulpa tool
    # ensures /__MCA on first use either way.
    try:
        mca_iri = mca_scope_iri()
    except Exception as e:  # noqa: BLE001
        import sys
        print(f"bootstrap: /__MCA scope skipped, no graph endpoint ({type(e).__name__})",
              file=sys.stderr)
        return
    import datetime as _dt
    q(f"MERGE (m:`{MEMORY_WORKSPACE}`:`{MEMORY_SCOPE_TYPE}` {{id: $mca}}) "
      f"ON CREATE SET m.`{RDFS_LABEL}` = $name, m.`{DCTERMS_CREATED}` = datetime($ts)",
      {"mca": mca_iri, "name": MCA_SCOPE_NAME,
       "ts": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})


def _mark_embedding_providers(q, model):
    """On a graph whose vectors are not the default model's, keep the second
    active GraphVersion that older servers refuse (they require exactly
    GV-001), so they fail with a version error, not on every embedding."""
    if model == DEFAULT_EMBEDDING_MODEL:
        return
    q(f"MERGE (gv:`{MEMORY_GRAPH_VERSION}` {{id: $id}}) ON CREATE SET gv.status = 'active'",
      {"id": MEMORY_GRAPH_VERSION_EMBEDDINGS_ID})


# -- Verify -------------------------------------------------------------------

def verify(q):
    """Verify bootstrap state. Returns dict of checks, raises on failure."""
    # GraphVersion
    gv = q(f"MATCH (gv:`{MEMORY_GRAPH_VERSION}` {{id: $id}}) RETURN gv.status AS s",
           {"id": GRAPH_VERSION_ID})
    if not gv or gv[0]["s"] not in ("active", "expand"):
        raise RuntimeError(f"GraphVersion check failed: {gv}")

    # StatusScheme
    scheme_id = f"{MEMORY}StatusScheme"
    schemes = q(f"MATCH (s:`{SKOS_CONCEPT_SCHEME}` {{id: $id}}) RETURN s.id AS id", {"id": scheme_id})
    if not schemes:
        raise RuntimeError("StatusScheme not found")

    # Status concepts
    concepts = q(f"MATCH (c)-[:`{SKOS_IN_SCHEME}`]->(s {{id: $id}}) "
                 f"RETURN c.`{RDFS_LABEL}` AS label, c.`{SKOS_PREF_LABEL}` AS prefLabel",
                 {"id": scheme_id})
    if len(concepts) < len(STATUSES):
        raise RuntimeError(f"Expected at least {len(STATUSES)} status concepts, got {len(concepts)}")
    missing_pref = [r["label"] for r in concepts if not r.get("prefLabel")]
    if missing_pref:
        raise RuntimeError(f"Status concepts missing skos:prefLabel: {missing_pref}")

    # Scope hierarchy
    scope_edges = q(
        f"MATCH (sub)-[:`{RDFS_SUB_CLASS_OF}`]->(root {{id: $rid}}) RETURN sub.id AS id",
        {"rid": MEMORY_SCOPE_TYPE})
    if len(scope_edges) < len(SCOPE_SUBTYPES):
        raise RuntimeError(f"Expected {len(SCOPE_SUBTYPES)} scope subclass edges, got {len(scope_edges)}")

    # Steering feedback concepts
    steering_parent_id = f"{MEMORY}steering-feedback"
    steering_check = q(
        f"MATCH (p {{id: $pid}})-[:`{SKOS_NARROWER}`]->(c) "
        f"RETURN c.`{SKOS_PREF_LABEL}` AS label",
        {"pid": steering_parent_id})
    steering_labels = {r["label"] for r in steering_check}
    expected_labels = {"steering-aha", "steering-known", "steering-noise", "steering-wrong"}
    if not expected_labels.issubset(steering_labels):
        raise RuntimeError(
            f"Steering SKOS concepts incomplete: have {steering_labels}, "
            f"need {expected_labels}")

    return {"graph_version": GRAPH_VERSION_ID, "status_count": len(concepts),
            "labels": sorted(r["label"] for r in concepts)}
