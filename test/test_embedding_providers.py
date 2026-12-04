# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Offline provider contract, graph guards, discovery and installation tests."""
import importlib.util
from importlib.metadata import EntryPoint
from importlib.machinery import SourceFileLoader
import io
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from neptune_memory import embedding_providers as ep
from neptune_memory import embedding_setup as setup
from neptune_memory.local_embeddings import LocalEmbedder, LocalEmbeddingError


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in (ep.CONFIG_ENV, "NEPTUNE_MEMORY_EMBEDDING_MODEL", "NEPTUNE_MEMORY_OLLAMA_URL",
                 "NEPTUNE_MEMORY_OLLAMA_NUM_GPU"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def qwen():
    return {"schema_version": 1, "provider": "ollama",
            "model": "neptune-memory-qwen3-embedding:0.6b-q8-v1",
            "model_digest": "ac6da0dfba84a81fdbfbaf330198c33cd77c4cdfc53e8bc50eb581914a15621d",
            "dimensions": 1024, "context_length": 8192, "max_utf8_bytes": 8000,
            "query_instruction": "Given a question about software engineering or persistent agent memory, retrieve the passage that answers the question.",
            "normalization": "l2", "ollama_version": "0.40.19"}


def test_legacy_qwen_identity_unchanged(qwen):
    assert ep.create_provider(qwen).identity == "ollama:qwen3-embedding-0.6b:a5e008612c408f82122b0a0789efb1444f2907369b4a12afe4fe840c84f77f23"


def test_titan_default_contract():
    call = Mock(return_value={"embedding": [0.5] * 1024})
    provider = ep.configured_provider(ep.ProviderContext(invoke_bedrock=call))
    assert provider.identity == "amazon.titan-embed-text-v2:0"
    assert ep.embed(provider, "x" * 10000) == [0.5] * 1024
    model, body = call.call_args.args
    assert model == provider.identity
    assert body == {"inputText": "x" * ep.EMBED_INPUT_MAX_CHARS, "dimensions": 1024}


@pytest.mark.parametrize("purpose,wanted", [("document", "GENERIC_INDEX"), ("query", "TEXT_RETRIEVAL")])
def test_nova_native_contract(purpose, wanted):
    invoke = Mock(return_value={"embeddings": [{"embeddingType": "TEXT", "embedding": [0.5] * 1024}]})
    provider = ep.configured_provider(ep.ProviderContext(invoke), legacy_model=ep.NOVA_MODEL)
    assert isinstance(provider, ep.NovaProvider)
    assert ep.embed(provider, "text", purpose=purpose) == [0.5] * 1024
    assert invoke.call_args.args == (ep.NOVA_MODEL, {
        "taskType": "SINGLE_EMBEDDING", "singleEmbeddingParams": {
            "embeddingPurpose": wanted, "embeddingDimension": 1024,
            "text": {"truncationMode": "NONE", "value": "text"}}})


def test_query_dispatch_and_existing_nova_graph(monkeypatch):
    from neptune_memory import graph
    invoke = Mock(return_value={"embeddings": [{"embeddingType": "TEXT", "embedding": [1.0] * 1024}]})
    monkeypatch.setattr(graph, "_invoke_embedding_model", invoke)
    monkeypatch.setattr(graph, "_raw_query", lambda *a: [{"model": ep.NOVA_MODEL}])
    graph._embed_query("query")
    assert invoke.call_args.args[1]["singleEmbeddingParams"]["embeddingPurpose"] == "TEXT_RETRIEVAL"


def test_interactive_selection_and_probe_failure(tmp_path, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _: "nova")
    assert setup.select_config(interactive=True)["provider"] == "nova"
    monkeypatch.setattr(ep.TitanProvider, "embed", Mock(side_effect=ep.EmbeddingError("service unavailable")))
    output = tmp_path / "never-written.json"
    with pytest.raises(SystemExit) as error:
        setup.main(["--provider", "titan", "--probe", "--output", str(output)])
    assert error.value.code == 2
    assert not output.exists()


def test_provider_mismatch_prevents_local_inference(tmp_path, qwen, monkeypatch):
    from neptune_memory import graph
    monkeypatch.setenv(ep.CONFIG_ENV, str(setup.write_config(tmp_path / "local.json", qwen)))
    monkeypatch.setattr(graph, "_raw_query", lambda *a: [{"model": ep.DEFAULT_EMBEDDING_MODEL}])
    local = Mock()
    cloud = Mock()
    monkeypatch.setattr(ep.OllamaProvider, "embed", local)
    monkeypatch.setattr(graph, "_get_bedrock", cloud)
    with pytest.raises(ep.EmbeddingError):
        graph._embed("text")
    local.assert_not_called()
    cloud.assert_not_called()


@pytest.mark.parametrize("vector", [[0.0] * 1024, [1.0] * 1023, [float('nan')] * 1024,
                                   [float('inf')] * 1024, [True] * 1024, ["x"] * 1024, None])
def test_invalid_vectors_rejected(vector):
    provider = ep.create_provider(ep.TitanProvider.default_config(),
                                 ep.ProviderContext(invoke_bedrock=lambda *_: {"embedding": vector}))
    with pytest.raises(ep.EmbeddingError):
        ep.embed(provider, "text")


@pytest.mark.parametrize("text,purpose", [("", "document"), ("  ", "query"), (123, "document"), ("x", "wrong")])
def test_invalid_input_never_invokes(text, purpose):
    invoke = Mock()
    provider = ep.create_provider(ep.TitanProvider.default_config(), ep.ProviderContext(invoke))
    with pytest.raises(ep.EmbeddingError):
        ep.embed(provider, text, purpose=purpose)
    invoke.assert_not_called()


@pytest.mark.parametrize("field,value", [("dimensions", 512), ("dimensions", True),
                                         ("provider", "missing"), ("schema_version", True)])
def test_invalid_config(field, value):
    config = ep.TitanProvider.default_config()
    config[field] = value
    with pytest.raises(ep.EmbeddingError):
        ep.create_provider(config)


def test_external_package_discovered(tmp_path, monkeypatch):
    # Real importlib.metadata distribution discovery, not a registry edit.
    (tmp_path / "example_embed.py").write_text('''
from neptune_memory.embedding_providers import EmbeddingProvider, config_identity
class Provider(EmbeddingProvider):
    def __init__(self, config, context=None):
        self.config = config
        self.identity = config_identity("example", config)
    def embed(self, text, *, purpose="document"):
        return [1.0 if purpose == "document" else 2.0] * 1024
''', encoding="utf-8")
    dist = tmp_path / "example_embed-1.0.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text("Name: example-embed\nVersion: 1.0\n", encoding="utf-8")
    (dist / "entry_points.txt").write_text("[neptune_memory.embedding_providers]\nexample = example_embed:Provider\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    config = {"schema_version": 1, "provider": "example", "dimensions": 1024, "revision": "v1"}
    provider = ep.create_provider(config)
    assert ep.embed(provider, "document")[0] == 1.0
    assert ep.embed(provider, "query", purpose="query")[0] == 2.0
    assert ep.create_provider({**config, "revision": "v2"}).identity != provider.identity


def test_discovery_lazy_and_collision(monkeypatch):
    monkeypatch.setattr(ep.metadata, "entry_points", lambda **_: [EntryPoint(name="example", value="not_installed:Factory", group=ep.ENTRY_POINT_GROUP)])
    assert "example" in ep.provider_factories()
    assert ep.create_provider(ep.TitanProvider.default_config()).identity
    monkeypatch.setattr(ep.metadata, "entry_points", lambda **_: [EntryPoint(name="titan", value="not_installed:Factory", group=ep.ENTRY_POINT_GROUP)])
    with pytest.raises(ep.EmbeddingError, match="Duplicate"):
        ep.provider_factories()


def test_unsupported_plugin_contract(monkeypatch):
    class Future(ep.TitanProvider):
        contract_version = 2
    monkeypatch.setitem(ep.BUILTINS, "future", Future)
    with pytest.raises(ep.EmbeddingError, match="contract"):
        ep.provider_class("future")


@pytest.mark.parametrize("rows", [[], [{"model": "different", "state": "ready"}],
                                    [{"model": ep.DEFAULT_EMBEDDING_MODEL, "state": "migrating"}],
                                    [{"model": ep.DEFAULT_EMBEDDING_MODEL}] * 2])
def test_graph_rejects_incompatible_or_migrating(rows):
    with pytest.raises(ep.EmbeddingError):
        ep.require_graph_identity(ep.configured_provider(), rows)


def test_legacy_titan_ready_and_local_requires_state(qwen):
    ep.require_graph_identity(ep.configured_provider(), [{"model": ep.DEFAULT_EMBEDDING_MODEL}])
    provider = ep.create_provider(qwen)
    with pytest.raises(ep.EmbeddingError):
        ep.require_graph_identity(provider, [{"model": provider.identity}])
    ep.require_graph_identity(provider, [{"model": provider.identity, "state": "ready"}])


def test_ollama_requests_and_purpose(qwen, monkeypatch):
    local = LocalEmbedder(qwen)
    calls = []
    def request(path, payload=None):
        calls.append((path, payload))
        if path == "/api/version":
            return {"version": qwen["ollama_version"]}
        if path == "/api/tags":
            return {"models": [{"name": qwen["model"], "digest": qwen["model_digest"]}]}
        return {"embeddings": [[1.0] * 1024]}
    monkeypatch.setattr(local, "_request", request)
    assert local.embed("hello", "query") == [1 / 32] * 1024
    request_body = calls[2][1]
    assert request_body["input"] == [f"Instruct: {qwen['query_instruction']}\nQuery: hello"]
    assert request_body["truncate"] is False
    assert [c[0] for c in calls] == ["/api/version", "/api/tags", "/api/embed", "/api/version", "/api/tags"]
    assert local.prepare("hello", "document") == "hello"
    assert len(local.prepare("字" * 10000).encode()) <= 8000


@pytest.mark.parametrize("change", ["version", "digest", "count"])
def test_ollama_rejects_changed_runtime_and_bad_response(qwen, monkeypatch, change):
    local = LocalEmbedder(qwen)
    def request(path, payload=None):
        if path == "/api/version":
            return {"version": "wrong" if change == "version" else qwen["ollama_version"]}
        if path == "/api/tags":
            return {"models": [{"name": qwen["model"], "digest": "wrong" if change == "digest" else qwen["model_digest"]}]}
        return {"embeddings": []}
    monkeypatch.setattr(local, "_request", request)
    with pytest.raises(LocalEmbeddingError):
        local.embed("hello")


def test_generic_ollama_schema_has_separate_identity(qwen):
    generic = {**qwen, "schema_version": 2, "model": "another-model", "context_length": 4096, "query_instruction": ""}
    local = LocalEmbedder(generic)
    assert local.identity == ep.config_identity("ollama", generic)
    assert local.prepare("text", "query") == "text"
    assert local.identity != LocalEmbedder(qwen).identity


@pytest.mark.parametrize("url", ["https://example.com", "http://model.example.com:11434", "http://user:pass@localhost:11434", "http://localhost/api", "http://localhost?key=secret"])
def test_ollama_rejects_remote_or_credential_urls(qwen, url):
    with pytest.raises(LocalEmbeddingError):
        LocalEmbedder(qwen, endpoint=url)


def test_setup_persistence_and_migration_guard(tmp_path, qwen, monkeypatch):
    source = tmp_path / "source.json"
    source.write_text(json.dumps(qwen), encoding="utf-8")
    target = tmp_path / "target"
    path = setup.install_config(target, "ollama", str(source))
    source.unlink()
    monkeypatch.delenv(ep.CONFIG_ENV)
    assert setup.install_config(target) == path
    assert setup.runtime_environment()[ep.CONFIG_ENV] == str(path)
    with pytest.raises(ep.EmbeddingError, match="another vector space"):
        setup.write_config(path, ep.TitanProvider.default_config())
    assert json.loads(path.read_text()) == qwen


def test_setup_cli_titan_and_provider_mismatch(tmp_path, qwen):
    dest = tmp_path / "config.json"
    assert setup.main(["--provider", "titan", "--output", str(dest)]) == 0
    assert ep.create_provider(ep.read_config(dest)).identity == ep.DEFAULT_EMBEDDING_MODEL
    source = tmp_path / "local.json"
    source.write_text(json.dumps(qwen), encoding="utf-8")
    with pytest.raises(ep.EmbeddingError, match="differs"):
        setup.select_config("titan", source)


def test_bootstrap_new_and_existing_guard(tmp_path, qwen, monkeypatch):
    from neptune_memory.bootstrap import bootstrap
    from neptune_memory.vocab import MEMORY_GRAPH_VERSION_ID
    path = setup.write_config(tmp_path / "local.json", qwen)
    monkeypatch.setenv(ep.CONFIG_ENV, str(path))
    calls = []
    def query(cypher, params=None):
        calls.append((cypher, params))
        return [{"count": 0}] if "count(n)" in cypher else []
    result = bootstrap(query)
    assert result["embedding_model"] == ep.create_provider(qwen).identity
    create = next(p for c, p in calls if c.startswith("CREATE (gv:"))
    assert json.loads(create["config"]) == qwen
    incompatible = Mock(return_value=[{"id": MEMORY_GRAPH_VERSION_ID, "emb_model": ep.DEFAULT_EMBEDDING_MODEL}])
    with pytest.raises(ep.EmbeddingError):
        bootstrap(incompatible)
    assert incompatible.call_count == 1  # No mutation before compatibility check.


def test_bootstrap_refuses_unversioned_populated_graph(tmp_path, qwen, monkeypatch):
    from neptune_memory.bootstrap import bootstrap
    monkeypatch.setenv(ep.CONFIG_ENV, str(setup.write_config(tmp_path / "local.json", qwen)))
    query = Mock(side_effect=[[], [{"count": 5}]])
    with pytest.raises(ep.EmbeddingError, match="unversioned"):
        bootstrap(query)
    assert query.call_count == 2


def test_graph_checks_each_request_before_inference(monkeypatch):
    from neptune_memory import graph
    invoke = Mock(return_value={"embedding": [1.0] * 1024})
    monkeypatch.setattr(graph, "_invoke_embedding_model", invoke)
    query = Mock(side_effect=[[{"model": ep.DEFAULT_EMBEDDING_MODEL}],
                             [{"model": "changed", "state": "ready"}]])
    monkeypatch.setattr(graph, "_raw_query", query)
    assert graph._embed("hello") == [1.0] * 1024
    with pytest.raises(ep.EmbeddingError):
        graph._embed("hello")
    assert invoke.call_count == 1
    assert query.call_count == 2


def test_bedrock_stream_closed_on_invalid_json(monkeypatch):
    from neptune_memory import graph
    stream = io.BytesIO(b"invalid")
    client = Mock()
    client.invoke_model.return_value = {"body": stream}
    monkeypatch.setattr(graph, "_get_bedrock", lambda: client)
    with pytest.raises(ValueError):
        graph._invoke_embedding_model(ep.DEFAULT_EMBEDDING_MODEL, {"inputText": "x"})
    assert stream.closed


def test_claude_config_and_hooks_receive_provider(tmp_path, qwen, monkeypatch):
    path = str(setup.write_config(tmp_path / "config.json", qwen))
    monkeypatch.setenv(ep.CONFIG_ENV, path)
    loader = SourceFileLoader("embedding_bin_setup", str(Path(__file__).resolve().parents[1] / "bin" / "setup"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    config = module._claude_mcp_config("/deployment/bin/mcp-server", "test-graph", "us-east-1")
    assert config["env"][ep.CONFIG_ENV] == path
    assert ep.CONFIG_ENV in module._claude_hook_env_prefix(config["env"])
