# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tantivy index schema for the episode index.

Defines the field layout used by the episode search daemon.
"""
import tantivy

TEXT_FIELDS = ("description", "abstract", "agent_response")
HIT_TEXT_LEN = 10000  # chars per field stored for, and returned in, a search hit


def build_schema() -> tantivy.Schema:
    """Build and return the Tantivy schema for episode indexing.

    Fields:
        episode_id      — KEYWORD (indexed + stored): dedup key, delete_term()
        created         — DATE (fast field, UTC): range queries, sort
        scope_id        — KEYWORD: exact match filter
        session_id      — KEYWORD: exact match filter
        cwd_slug        — KEYWORD: exact match filter
        audience        — KEYWORD: exact match filter (room posts: actor/ORG-…)
        description     — TEXT (BM25, not stored): full-text search (human_input)
        abstract        — TEXT (BM25, not stored): full-text search
        agent_response  — TEXT (BM25, not stored): full-text search
        {field}_hit     — BYTES (stored, not indexed): UTF-8 of the first
                          HIT_TEXT_LEN chars, returned in search hits

    Text is indexed in full but only HIT_TEXT_LEN chars per field are
    stored, so a search never loads full turns; full text is
    read by id (EpisodeGet). Changing this schema makes the daemon drop and
    rebuild the index from the JSONL files on its next start (_open_index).
    """
    builder = tantivy.SchemaBuilder()
    builder.add_text_field("episode_id", stored=True, tokenizer_name="raw")
    builder.add_date_field("created", stored=True, fast=True)
    builder.add_text_field("scope_id", stored=True, tokenizer_name="raw")
    builder.add_text_field("session_id", stored=True, tokenizer_name="raw")
    builder.add_text_field("cwd_slug", stored=True, tokenizer_name="raw")
    builder.add_text_field("audience", stored=True, tokenizer_name="raw")
    for name in TEXT_FIELDS:
        builder.add_text_field(name, stored=False)
        builder.add_bytes_field(name + "_hit", stored=True, indexed=False)
    return builder.build()
