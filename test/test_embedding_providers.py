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
from neptune_memory import local_embeddings
from neptune_memory.local_embeddings import LocalEmbedder, LocalEmbeddingError


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in (ep.CONFIG_ENV, "NEPTUNE_MEMORY_EMBEDDING_MODEL", "NEPTUNE_MEMORY_OLLAMA_URL",
                 "NEPTUNE_MEMORY_OLLAMA_NUM_GPU"):
        # Record an originally absent variable too: install_config writes
        # os.environ directly, and its test must not leak a pin to other suites.
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name, raising=False)
    # Provider instances, discovered factories and the graph's identity are
    # cached per process; every test starts from nothing.
    from neptune_memory import graph
    ep.clear_caches()
    graph._reset_embedding_identity()
    yield
    ep.clear_caches()
    graph._reset_embedding_identity()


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
    ep.clear_caches()  # factories are discovered once per process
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
    # The runtime version is verified once per VERIFY_TTL; the model digest
    # before every request (a re-pull changes the build behind the name).
    assert [c[0] for c in calls] == ["/api/version", "/api/tags", "/api/embed"]
    local.embed("again")
    assert [c[0] for c in calls][3:] == ["/api/tags", "/api/embed"]
    local._verified_at -= local_embeddings.VERIFY_TTL + 1
    local.embed("later")
    assert [c[0] for c in calls][5:] == ["/api/version", "/api/tags", "/api/embed"]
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
    assert ep.CONFIG_ENV not in __import__("os").environ  # no hidden channel
    assert setup.install_config(target) == path
    assert setup.runtime_environment(path)[ep.CONFIG_ENV] == str(path)
    assert setup.runtime_environment(None) == {}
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
        if "count(n)" in cypher:
            return [{"count": 0}]
        return _merged_graph_version(cypher, params)
    result = bootstrap(query)
    assert result["embedding_model"] == ep.create_provider(qwen).identity
    create = next(p for c, p in calls if c.startswith("MERGE (gv:") and p.get("m"))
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


def test_graph_identity_is_read_once_per_ttl_and_rechecked_on_mismatch(monkeypatch):
    from neptune_memory import graph
    invoke = Mock(return_value={"embedding": [1.0] * 1024})
    monkeypatch.setattr(graph, "_invoke_embedding_model", invoke)
    rows = [[{"model": ep.DEFAULT_EMBEDDING_MODEL}]]
    query = Mock(side_effect=lambda *a, **kw: rows[0])
    monkeypatch.setattr(graph, "_raw_query", query)
    built = []
    real = ep.create_provider
    monkeypatch.setattr(ep, "create_provider", lambda *a, **kw: built.append(1) or real(*a, **kw))
    for _ in range(5):
        assert graph._embed("hello") == [1.0] * 1024
    assert query.call_count == 1      # one GraphVersion read within the TTL
    assert len(built) == 1            # one provider instance
    # Another harness changed the graph: the cached identity still matches, so
    # nothing is read until the TTL expires; then the mismatch is found, the
    # identity re-read once, and the call fails before any inference.
    rows[0] = [{"model": "changed", "state": "ready"}]
    graph._embedding_identity = (graph._embedding_identity[0], graph._embedding_identity[1] - graph._GV_TTL - 1)
    with pytest.raises(ep.EmbeddingError, match="changed"):
        graph._embed("hello")
    assert query.call_count == 3
    assert invoke.call_count == 5
    assert graph._embedding_identity is None   # dropped after the failure


def test_mismatch_recovers_when_the_graph_was_fixed_meanwhile(monkeypatch):
    from neptune_memory import graph
    monkeypatch.setattr(graph, "_invoke_embedding_model", Mock(return_value={"embedding": [1.0] * 1024}))
    answers = [[{"model": "stale", "state": "ready"}], [{"model": ep.DEFAULT_EMBEDDING_MODEL}]]
    monkeypatch.setattr(graph, "_raw_query", Mock(side_effect=lambda *a, **kw: answers.pop(0)))
    assert graph._embed("hello") == [1.0] * 1024


def test_check_graph_versions_fills_the_embedding_identity(monkeypatch):
    from neptune_memory import graph
    from neptune_memory.vocab import MEMORY_GRAPH_VERSION_ID
    monkeypatch.setattr(graph, "_gv_cache", None)
    monkeypatch.setattr(graph, "_agent_node_id_cached", None)
    monkeypatch.setattr(graph, "_person_node_id_cached", None)
    monkeypatch.setattr(graph, "_raw_query", Mock(return_value=[
        {"id": MEMORY_GRAPH_VERSION_ID, "emb_model": ep.DEFAULT_EMBEDDING_MODEL,
         "status": "active", "emb_state": "ready"}]))
    graph._check_graph_versions()
    assert graph._embedding_identity[0] == [{"model": ep.DEFAULT_EMBEDDING_MODEL, "state": "ready"}]
    query = Mock()
    monkeypatch.setattr(graph, "_raw_query", query)
    monkeypatch.setattr(graph, "_invoke_embedding_model", Mock(return_value={"embedding": [1.0] * 1024}))
    graph._embed("hello")
    query.assert_not_called()          # the version check's read was enough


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
    monkeypatch.setenv("NEPTUNE_MEMORY_OLLAMA_URL", "http://127.0.0.1:11435")
    loader = SourceFileLoader("embedding_bin_setup", str(Path(__file__).resolve().parents[1] / "bin" / "setup"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    config = module._claude_mcp_config("/deployment/bin/mcp-server", "test-graph", "us-east-1",
                                       embedding_config=path)
    assert config["env"][ep.CONFIG_ENV] == path
    assert config["env"]["NEPTUNE_MEMORY_OLLAMA_URL"] == "http://127.0.0.1:11435"
    prefix = module._claude_hook_env_prefix(config["env"])
    assert ep.CONFIG_ENV in prefix and "NEPTUNE_MEMORY_OLLAMA_URL" in prefix
    assert ep.CONFIG_ENV not in module._claude_mcp_config("/d", "g", "us-east-1")["env"]


def test_control_setup_persists_provider_for_fresh_mcp_hooks_and_workers(tmp_path, qwen, monkeypatch):
    from neptune_memory.control import cli, envbuild, registry, setup_cmd

    monkeypatch.setenv("NEPTUNE_MEMORY_CONTROL_DIR", str(tmp_path / "control"))
    registry.add_graph("local-model", {"graph_id": "g-example001"})
    source = setup.write_config(tmp_path / "source.json", qwen)
    monkeypatch.setenv("NEPTUNE_MEMORY_OLLAMA_URL", "http://127.0.0.1:11435")
    monkeypatch.setenv("NEPTUNE_MEMORY_OLLAMA_NUM_GPU", "0")
    checked = []
    monkeypatch.setattr(setup_cmd, "check_embedding_selection",
                        lambda entry, config, runtime: checked.append((entry["graph_id"], config, runtime)))
    args = cli.build_parser().parse_args(["setup", "--embedding-provider", "ollama",
                                          "--embedding-config", str(source)])
    assert setup_cmd.step_embeddings(args, "local-model")
    # The check ran once, on the candidate with this shell's runtime settings.
    assert checked == [("g-example001", qwen, {"NEPTUNE_MEMORY_OLLAMA_URL": "http://127.0.0.1:11435",
                                               "NEPTUNE_MEMORY_OLLAMA_NUM_GPU": "0"})]
    source.unlink()  # A transferred file need not remain at the source path.
    monkeypatch.delenv("NEPTUNE_MEMORY_OLLAMA_URL")
    monkeypatch.delenv("NEPTUNE_MEMORY_OLLAMA_NUM_GPU")
    saved = registry.load()["graphs"]["local-model"]
    for purpose in ("mcp", "hook"):
        env = envbuild.build(saved, base={}, purpose=purpose)
        assert env["NEPTUNE_MEMORY_OLLAMA_URL"] == "http://127.0.0.1:11435"
        assert env["NEPTUNE_MEMORY_OLLAMA_NUM_GPU"] == "0"
        assert ep.create_provider(ep.read_config(env[ep.CONFIG_ENV])).identity == ep.create_provider(qwen).identity
    worker = envbuild.build({"graph_id": saved["graph_id"], "passthrough": True, "registry_entry": saved}, base={})
    assert worker[ep.CONFIG_ENV] == saved["embedding_env"][ep.CONFIG_ENV]
    # Reinstall from another graph's shell cannot silently replace this pin.
    other = setup.write_config(tmp_path / "nova.json", ep.NovaProvider.default_config())
    monkeypatch.setenv(ep.CONFIG_ENV, str(other))
    assert setup_cmd.step_embeddings(cli.build_parser().parse_args(["setup"]), "local-model")
    assert registry.load()["graphs"]["local-model"] == saved
    assert not setup_cmd.step_embeddings(cli.build_parser().parse_args([
        "setup", "--embedding-provider", "nova", "--embedding-config", str(other)]), "local-model")
    assert registry.load()["graphs"]["local-model"] == saved


def test_control_switching_graphs_does_not_inherit_another_embedding_space(tmp_path, qwen):
    from neptune_memory.control import envbuild

    source = setup.write_config(tmp_path / "source.json", qwen)
    ambient = {ep.CONFIG_ENV: str(source), "NEPTUNE_MEMORY_EMBEDDING_MODEL": "wrong",
               "NEPTUNE_MEMORY_OLLAMA_URL": "http://127.0.0.1:11435", "NEPTUNE_MEMORY_OLLAMA_NUM_GPU": "0"}
    env = envbuild.build({"graph_id": "g-example002"}, base=ambient)
    assert not set(ambient) & set(env)
    # Explicit worker passthrough remains supported outside registry selection.
    worker = envbuild.build({"graph_id": "g-example002", "passthrough": True}, base=ambient)
    assert worker[ep.CONFIG_ENV] == str(source)


@pytest.mark.parametrize("settings", [
    [], {"AWS_SECRET_ACCESS_KEY": "not-a-real-key"},
    {ep.CONFIG_ENV: "relative.json"}, {ep.CONFIG_ENV: "/tmp/config\n.json"},
    {ep.CONFIG_ENV: "/tmp/config.json", "NEPTUNE_MEMORY_OLLAMA_URL": "http://example.com:11434"},
    {ep.CONFIG_ENV: "/tmp/config.json", "NEPTUNE_MEMORY_OLLAMA_URL": "http://user@localhost:11434"},
    {ep.CONFIG_ENV: "/tmp/config.json", "NEPTUNE_MEMORY_OLLAMA_URL": "http://localhost:99999"},
    {ep.CONFIG_ENV: "/tmp/config.json", "NEPTUNE_MEMORY_OLLAMA_NUM_GPU": "many"},
])
def test_control_rejects_invalid_persisted_embedding_environment(settings):
    from neptune_memory.control import registry

    with pytest.raises(registry.RegistryError):
        registry.validate_entry({"graph_id": "g-example001", "embedding_env": settings})


def test_control_invalid_selection_stops_before_bootstrap_and_binding(tmp_path, monkeypatch):
    from neptune_memory.control import cli, registry, setup_cmd

    monkeypatch.setenv("NEPTUNE_MEMORY_CONTROL_DIR", str(tmp_path / "control"))
    registry.add_graph("local-model", {"graph_id": "g-example001"})
    monkeypatch.setattr(setup_cmd.paths, "checkout_root", lambda: tmp_path)
    monkeypatch.setattr(setup_cmd, "step_install", lambda *a, **kw: True)
    for name in ("step_launchers", "step_worker_agent"):
        monkeypatch.setattr(setup_cmd, name, lambda *a, **kw: None)
    monkeypatch.setattr(setup_cmd, "step_graph", lambda args: "local-model")
    bootstrap, harnesses = Mock(), Mock()
    monkeypatch.setattr(setup_cmd, "step_bootstrap", bootstrap)
    monkeypatch.setattr(setup_cmd, "step_harnesses", harnesses)
    args = cli.build_parser().parse_args(["setup", "--embedding-provider", "missing"])
    assert setup_cmd.cmd_setup(args) == setup_cmd.EX_CONFIG
    bootstrap.assert_not_called()
    harnesses.assert_not_called()


def test_bootstrap_only_honors_embedding_selection(tmp_path, qwen, monkeypatch):
    # test/ is not a package: load the sibling module by path, as the other
    # control tests reach their helpers (the package-style import failed on CI).
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from test_control_setup import _run_bin_setup_main, _NO_LOCAL

    source = setup.write_config(tmp_path / "source.json", qwen)
    identities = []
    rc, _ = _run_bin_setup_main(monkeypatch, [
        "--bootstrap-only", "--graph-id", "g-example001", "--target", str(tmp_path / "target"),
        "--embedding-provider", "ollama", "--embedding-config", str(source)],
        _bootstrap_graph_and_s3=lambda m: lambda *a, **kw: identities.append(
            ep.configured_provider(config_path=kw["embedding_config"]).identity),
        **_NO_LOCAL)
    assert rc == 0
    assert identities == [ep.create_provider(qwen).identity]


@pytest.mark.parametrize("source", ["environment", "agent"])
@pytest.mark.parametrize("valid", [True, False])
def test_control_import_keeps_existing_provider_or_rejects_bad_pin(tmp_path, qwen, monkeypatch, source, valid):
    from neptune_memory.control import importers, paths

    monkeypatch.setattr(paths, "home", lambda: tmp_path)
    config = setup.write_config(tmp_path / "config.json", qwen)
    env = {"NEPTUNE_GRAPH_ID": "g-example001", ep.CONFIG_ENV: str(config),
           "NEPTUNE_MEMORY_OLLAMA_URL": "http://127.0.0.1:11435" if valid else "http://example.com:11435"}
    skipped = []
    if source == "environment":
        candidates = importers._from_env(env, skipped)
    else:
        agent = tmp_path / ".kiro/agents/NeptuneMemory.json"
        agent.parent.mkdir(parents=True)
        agent.write_text(json.dumps({"mcpServers": {"neptune-memory": {"env": env}}}))
        candidates = importers._from_bin_setup_agent(skipped)
    if valid:
        assert not skipped
        assert candidates[0]["entry"]["embedding_env"] == {
            key: value for key, value in env.items() if key != "NEPTUNE_GRAPH_ID"}
    else:
        assert not candidates and skipped


def _merged_graph_version(cypher, params):
    """What a fresh graph answers to bootstrap's GraphVersion MERGE ... RETURN."""
    if cypher.startswith("MERGE (gv:") and "RETURN" in cypher:
        return [{"model": params["m"], "state": "ready"}]
    return []


# ── Review fixes: legacy graphs, supported models, setup policy ─────────────

def _load_bin_setup(name="embedding_bin_setup_policy"):
    loader = SourceFileLoader(name, str(Path(__file__).resolve().parents[1] / "bin" / "setup"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_graph_with_no_recorded_model_or_state_is_the_default_model(qwen):
    # Graphs bootstrapped before the model was stamped still embed.
    ep.require_graph_identity(ep.configured_provider(), [{"model": None, "state": None}])
    with pytest.raises(ep.EmbeddingError, match="unrecorded"):
        ep.require_graph_identity(ep.create_provider(qwen), [{"model": None, "state": None}])


def test_graph_without_recorded_model_embeds_through_the_graph_path(monkeypatch):
    from neptune_memory import graph
    monkeypatch.setattr(graph, "_raw_query", lambda *a, **kw: [{"model": None, "state": None}])
    monkeypatch.setattr(graph, "_invoke_embedding_model", Mock(return_value={"embedding": [1.0] * 1024}))
    assert graph._embed("hello") == [1.0] * 1024


def test_unsupported_legacy_model_fails_naming_the_supported_ones(monkeypatch):
    # only the built-in Bedrock models are served by id.
    monkeypatch.setenv("NEPTUNE_MEMORY_EMBEDDING_MODEL", "cohere.embed-english-v3")
    with pytest.raises(ep.EmbeddingError) as error:
        ep.configured_provider()
    assert "cohere.embed-english-v3" in str(error.value)
    assert ep.DEFAULT_EMBEDDING_MODEL in str(error.value) and ep.NOVA_MODEL in str(error.value)


def test_bootstrap_refuses_an_unsupported_model_on_a_fresh_graph(monkeypatch):
    from neptune_memory.bootstrap import bootstrap
    monkeypatch.setenv("NEPTUNE_MEMORY_EMBEDDING_MODEL", "cohere.embed-english-v3")
    query = Mock(return_value=[])
    with pytest.raises(ep.EmbeddingError, match="Unsupported embedding model"):
        bootstrap(query)
    assert not any(c.args[0].startswith("CREATE") for c in query.call_args_list)


def test_bootstrap_default_fresh_graph_records_identity_and_configuration():
    # the default provider is built and recorded like any other.
    from neptune_memory.bootstrap import bootstrap
    calls = []
    def query(cypher, params=None):
        calls.append((cypher, params))
        return _merged_graph_version(cypher, params)
    assert bootstrap(query)["embedding_model"] == ep.DEFAULT_EMBEDDING_MODEL
    create = next(p for c, p in calls if c.startswith("MERGE (gv:") and p.get("m"))
    assert create["m"] == ep.DEFAULT_EMBEDDING_MODEL
    assert json.loads(create["config"]) == ep.TitanProvider.default_config()
    assert not any("count(n)" in c for c, _ in calls)  # the default needs no emptiness check


def test_bootstrap_stamps_a_legacy_graph_and_refuses_another_provider_on_it(tmp_path, qwen):
    from neptune_memory.bootstrap import bootstrap
    from neptune_memory.vocab import MEMORY_GRAPH_VERSION_ID
    legacy = [{"id": MEMORY_GRAPH_VERSION_ID, "emb_model": None, "embedding_state": None}]
    calls = []
    def query(cypher, params=None):
        calls.append((cypher, params))
        return legacy if "MATCH (gv:" in cypher and "RETURN" in cypher else []
    assert bootstrap(query, config_path="")["embedding_model"] == ep.DEFAULT_EMBEDDING_MODEL
    assert any(c.startswith("MATCH (gv:") and "SET" in c and p["m"] == ep.DEFAULT_EMBEDDING_MODEL
               for c, p in calls if p)
    path = setup.write_config(tmp_path / "local.json", qwen)
    with pytest.raises(ep.EmbeddingError, match="unrecorded"):
        bootstrap(query, config_path=str(path))


@pytest.mark.parametrize("strict,error,exits", [
    (True, "embedding", False), (True, "schema", False),
    (False, "embedding", True), (False, "schema", False)])
def test_setup_bootstrap_failure_policy(monkeypatch, strict, error, exits):
    # every bootstrap RuntimeError is a counted failure; strict never
    # raises (the caller finishes its local steps); a full install stops on a
    # refused embedding provider before any harness is wired.
    module = _load_bin_setup()
    from neptune_memory import bootstrap as bootstrap_module
    failure = (ep.EmbeddingError("refused") if error == "embedding"
               else RuntimeError("Graph has version(s) {'v1'} ... requires migration"))
    monkeypatch.setattr(bootstrap_module, "bootstrap", Mock(side_effect=failure))
    monkeypatch.setattr(module, "_check_graph", lambda *a, **kw: True)
    bucket = Mock()
    monkeypatch.setattr(module, "_ensure_bucket", bucket)
    monkeypatch.setattr(module, "_ensure_s3v_index", Mock())
    before = module._FAILURES
    if exits:
        with pytest.raises(SystemExit) as stop:
            module._bootstrap_graph_and_s3("g-example001", strict=strict, embedding_config="")
        assert stop.value.code == 1
        bucket.assert_not_called()
    else:
        module._bootstrap_graph_and_s3("g-example001", strict=strict, embedding_config="")
        bucket.assert_called_once()
    assert module._FAILURES == before + 1


def test_shell_configuration_is_never_adopted_by_an_install(tmp_path, qwen, monkeypatch):
    # a configuration exported in the shell may be another graph's.
    other = setup.write_config(tmp_path / "other.json", qwen)
    monkeypatch.setenv(ep.CONFIG_ENV, str(other))
    target = tmp_path / "workspace"
    assert setup.install_config(target) is None
    assert not (target / setup.WORKSPACE_CONFIG).exists()


def test_control_setup_ignores_the_shell_configuration_for_a_new_graph(tmp_path, qwen, monkeypatch):
    from neptune_memory.control import cli, registry, setup_cmd
    monkeypatch.setenv("NEPTUNE_MEMORY_CONTROL_DIR", str(tmp_path / "control"))
    registry.add_graph("fresh", {"graph_id": "g-example003"})
    monkeypatch.setenv(ep.CONFIG_ENV, str(setup.write_config(tmp_path / "shell.json", qwen)))
    assert setup_cmd.step_embeddings(cli.build_parser().parse_args(["setup"]), "fresh")
    assert "embedding_env" not in registry.load()["graphs"]["fresh"]


def test_every_query_to_document_search_embeds_as_a_query():
    # each search call site asks for the query encoding.
    import ast
    import inspect
    from neptune_memory import graph, server, steering, web
    sites = {(steering, "_steering_candidates"), (web, "browse"), (server, "GraphSearch"),
             (graph, "_s3v_search")}
    for module, function in sites:
        source = inspect.getsource(getattr(module, function) if function else module)
        calls = [n for n in ast.walk(ast.parse(source))
                 if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_embed"]
        assert calls, (module.__name__, function)
        for call in calls:
            purposes = [k.value.value for k in call.keywords if k.arg == "purpose"]
            assert purposes == ["query"], (module.__name__, function, ast.unparse(call))


def test_default_bedrock_request_is_unchanged_byte_for_byte(monkeypatch):
    # the default path sends exactly the request it sent before providers.
    from neptune_memory import graph
    client = Mock()
    client.invoke_model.return_value = {"body": io.BytesIO(json.dumps(
        {"embedding": [0.5] * 1024, "inputTextTokenCount": 3}).encode())}
    monkeypatch.setattr(graph, "_get_bedrock", lambda: client)
    monkeypatch.setattr(graph, "_raw_query", lambda *a, **kw: [{"model": ep.DEFAULT_EMBEDDING_MODEL}])
    text = "x" * (ep.EMBED_INPUT_MAX_CHARS + 50)
    assert graph._embed(text) == [0.5] * 1024
    assert client.invoke_model.call_args.kwargs == dict(
        modelId=ep.DEFAULT_EMBEDDING_MODEL, contentType="application/json", accept="application/json",
        body=json.dumps({"inputText": text[:ep.EMBED_INPUT_MAX_CHARS], "dimensions": 1024}))


def test_usage_tokens_fall_back_to_the_bedrock_header(monkeypatch):
    # Nova reports its input tokens only in the response header.
    from neptune_memory import graph
    client = Mock()
    client.invoke_model.return_value = {
        "body": io.BytesIO(json.dumps({"embeddings": []}).encode()),
        "ResponseMetadata": {"HTTPHeaders": {"x-amzn-bedrock-input-token-count": "7"}}}
    monkeypatch.setattr(graph, "_get_bedrock", lambda: client)
    usage = Mock()
    monkeypatch.setattr(graph, "_record_bedrock_usage", usage)
    graph._invoke_embedding_model(ep.NOVA_MODEL, {"taskType": "SINGLE_EMBEDDING"})
    assert usage.call_args.kwargs["input_tokens"] == 7


def test_host_modules_name_no_provider():
    # provider knowledge lives on the provider classes.
    import re
    root = Path(__file__).resolve().parents[1]
    files = ["neptune_memory/graph.py", "neptune_memory/bootstrap.py", "bin/setup",
             "neptune_memory/control/registry.py", "neptune_memory/control/envbuild.py",
             "neptune_memory/control/importers.py", "neptune_memory/control/setup_cmd.py",
             "neptune_memory/embedding_setup.py"]
    banned = re.compile(r"\b(titan|ollama)\b|\"nova\"|NovaProvider|TitanProvider|OllamaProvider"
                        r"|nova-2-multimodal|NEPTUNE_MEMORY_OLLAMA", re.IGNORECASE)
    for name in files:
        hits = [line for line in (root / name).read_text().splitlines()
                if banned.search(line) and "nova-micro" not in line]
        assert not hits, (name, hits)


def test_a_plugins_runtime_settings_flow_without_host_changes(tmp_path, monkeypatch):
    # a provider declaring its own runtime key is persisted, validated by
    # its own class and passed to launches by the unchanged control center.
    from neptune_memory.control import envbuild, registry

    class Remote(ep.EmbeddingProvider):
        name = "remote"
        runtime_env_keys = ("NEPTUNE_MEMORY_REMOTE_EMBED_URL",)

        @classmethod
        def validate_runtime_env(cls, env):
            found = super().validate_runtime_env(env)
            if found and not found["NEPTUNE_MEMORY_REMOTE_EMBED_URL"].startswith("http://127.0.0.1:"):
                raise ep.EmbeddingError("NEPTUNE_MEMORY_REMOTE_EMBED_URL must be local")
            return found

        def __init__(self, config, context=None):
            self.config, self.identity = config, ep.config_identity("remote", config)

        def embed(self, text, *, purpose="document"):
            return [1.0] * 1024

    monkeypatch.setitem(ep.BUILTINS, "remote", Remote)
    ep.clear_caches()
    path = setup.write_config(tmp_path / "remote.json",
                              {"schema_version": 1, "provider": "remote", "dimensions": 1024})
    settings = {ep.CONFIG_ENV: str(path), "NEPTUNE_MEMORY_REMOTE_EMBED_URL": "http://127.0.0.1:9000"}
    entry = registry.validate_entry({"graph_id": "g-example004", "embedding_env": settings})
    assert envbuild.build(entry, base={}, purpose="mcp")["NEPTUNE_MEMORY_REMOTE_EMBED_URL"] == "http://127.0.0.1:9000"
    with pytest.raises(registry.RegistryError, match="must be local"):
        registry.validate_entry({"graph_id": "g-example004", "embedding_env": {
            **settings, "NEPTUNE_MEMORY_REMOTE_EMBED_URL": "http://example.com:9000"}})


@pytest.mark.parametrize("change,named", [
    ({"extra": 1}, "unexpected extra"), ({"model": "other"}, "'other'"),
])
def test_titan_configuration_errors_name_the_field(change, named):
    with pytest.raises(ep.EmbeddingError, match=named):
        ep.create_provider({**ep.TitanProvider.default_config(), **change})


@pytest.mark.parametrize("field,value", [("model_digest", "abc"), ("context_length", 0),
                                         ("normalization", "none"), ("ollama_version", " ")])
def test_local_configuration_errors_name_the_field(qwen, field, value):
    with pytest.raises(ep.EmbeddingError, match=field):
        ep.create_provider({**qwen, field: value})


def test_identity_mismatch_names_both_identities(qwen):
    provider = ep.create_provider(qwen)
    with pytest.raises(ep.EmbeddingError) as error:
        ep.require_graph_identity(provider, [{"model": ep.DEFAULT_EMBEDDING_MODEL, "state": "ready"}])
    assert ep.DEFAULT_EMBEDDING_MODEL in str(error.value) and provider.identity in str(error.value)


def test_local_runtime_timeout_is_short_and_configurable(qwen, monkeypatch):
    assert LocalEmbedder(qwen).read_timeout == local_embeddings.DEFAULT_READ_TIMEOUT == 10.0
    monkeypatch.setenv("NEPTUNE_MEMORY_OLLAMA_TIMEOUT", "3")
    assert LocalEmbedder(qwen).read_timeout == 3.0
    monkeypatch.setenv("NEPTUNE_MEMORY_OLLAMA_TIMEOUT", "never")
    with pytest.raises(LocalEmbeddingError, match="NEPTUNE_MEMORY_OLLAMA_TIMEOUT"):
        LocalEmbedder(qwen)


# ── Launch cost, preflight before writes ────────────────

def test_launch_environment_loads_no_unselected_plugin(monkeypatch):
    # A Titan graph's launch must not import installed plugins.
    from neptune_memory.control import envbuild
    loaded = []
    entry = EntryPoint(name="slow", value="not_installed_plugin:Factory", group=ep.ENTRY_POINT_GROUP)
    monkeypatch.setattr(ep.metadata, "entry_points", lambda **_: [entry])
    monkeypatch.setattr(EntryPoint, "load", lambda self: loaded.append(self.name))
    ep.clear_caches()
    envbuild.build({"graph_id": "g-example005"}, base={}, purpose="hook")
    assert loaded == []


def test_selected_plugin_load_failure_is_reported_as_such(tmp_path, monkeypatch):
    from neptune_memory.control import registry
    monkeypatch.setattr(ep.metadata, "entry_points", lambda **_: [
        EntryPoint(name="broken", value="no_such_module_xyz:Factory", group=ep.ENTRY_POINT_GROUP)])
    ep.clear_caches()
    path = tmp_path / "broken.json"
    path.write_text(json.dumps({"schema_version": 1, "provider": "broken", "dimensions": 1024}))
    with pytest.raises(registry.RegistryError, match="no_such_module_xyz"):
        registry.validate_entry({"graph_id": "g-example006", "embedding_env": {ep.CONFIG_ENV: str(path)}})


@pytest.mark.parametrize("source", ["environment", "agent"])
def test_control_import_skips_a_plugin_pin_that_fails_to_load(tmp_path, monkeypatch, source):
    # An import error skips the candidate, not discovery.
    from neptune_memory.control import importers, paths
    monkeypatch.setattr(paths, "home", lambda: tmp_path)
    monkeypatch.setattr(ep.metadata, "entry_points", lambda **_: [
        EntryPoint(name="broken", value="no_such_module_xyz:Factory", group=ep.ENTRY_POINT_GROUP)])
    ep.clear_caches()
    config = tmp_path / "broken.json"
    config.write_text(json.dumps({"schema_version": 1, "provider": "broken", "dimensions": 1024}))
    env = {"NEPTUNE_GRAPH_ID": "g-example001", ep.CONFIG_ENV: str(config)}
    skipped = []
    if source == "environment":
        candidates = importers._from_env(env, skipped)
    else:
        agent = tmp_path / ".kiro/agents/NeptuneMemory.json"
        agent.parent.mkdir(parents=True)
        agent.write_text(json.dumps({"mcpServers": {"neptune-memory": {"env": env}}}))
        candidates = importers._from_bin_setup_agent(skipped)
    assert candidates == []
    assert len(skipped) == 1 and "no_such_module_xyz" in skipped[0]["reason"]


def test_two_providers_declaring_one_key_is_an_error(monkeypatch, tmp_path):
    class Clash(ep.EmbeddingProvider):
        name = "clash"
        runtime_env_keys = ("NEPTUNE_MEMORY_OLLAMA_URL",)
        def __init__(self, config, context=None):
            self.config, self.identity = config, ep.config_identity("clash", config)
        def embed(self, text, *, purpose="document"):
            return [1.0] * 1024
    monkeypatch.setitem(ep.BUILTINS, "clash", Clash)
    with pytest.raises(ep.EmbeddingError, match="both declare"):
        ep.runtime_env_owners()


def test_a_refused_provider_writes_nothing(tmp_path, qwen):
    target = tmp_path / "workspace"
    source = setup.write_config(tmp_path / "local.json", qwen)
    def refuse(provider, adopting=False):
        raise ep.EmbeddingError("graph records another vector space")
    with pytest.raises(ep.EmbeddingError):
        setup.install_config(target, "ollama", str(source), verify=refuse)
    assert not (target / setup.WORKSPACE_CONFIG).exists()
    # The corrected retry is not blocked by the earlier attempt.
    seen = []
    assert setup.install_config(target, "titan",
                                verify=lambda p, adopting=False: seen.append((p, adopting))).exists()
    assert [(p.identity, a) for p, a in seen] == [(ep.DEFAULT_EMBEDDING_MODEL, False)]
    # A rerun with no selection adopts the saved file only after verify, and
    # says it is adopting it.
    seen.clear()
    setup.install_config(target, verify=lambda p, adopting=False: seen.append((p, adopting)))
    assert [(p.identity, a) for p, a in seen] == [(ep.DEFAULT_EMBEDDING_MODEL, True)]


def test_a_stale_workspace_file_names_the_file_to_remove(tmp_path, qwen):
    target = tmp_path / "workspace"
    source = setup.write_config(tmp_path / "local.json", qwen)
    setup.install_config(target, "ollama", str(source))
    with pytest.raises(ep.EmbeddingError, match="remove the file"):
        setup.install_config(target, "titan")


def test_setup_install_stops_before_wiring_a_refused_provider(tmp_path, qwen, monkeypatch):
    module = _load_bin_setup("embedding_bin_setup_preflight")
    rows = [{"model": ep.DEFAULT_EMBEDDING_MODEL, "state": "ready"}]
    monkeypatch.setattr(module, "_graph_query", lambda gid, region: lambda *a, **kw: rows)
    source = setup.write_config(tmp_path / "local.json", qwen)
    target = tmp_path / "workspace"
    with pytest.raises(SystemExit) as stop:
        module.install(str(target), graph_id="g-example007", embedding_provider="ollama",
                       embedding_config=str(source), print_launch=False)
    assert stop.value.code == 1
    assert not (target / setup.WORKSPACE_CONFIG).exists()
    assert not (target / ".kiro").exists()


def test_input_errors_keep_the_cached_graph_identity(monkeypatch):
    from neptune_memory import graph
    query = Mock(return_value=[{"model": ep.DEFAULT_EMBEDDING_MODEL}])
    monkeypatch.setattr(graph, "_raw_query", query)
    monkeypatch.setattr(graph, "_invoke_embedding_model", Mock(return_value={"embedding": [1.0] * 1024}))
    graph._embed("hello")
    with pytest.raises(ep.EmbeddingError):
        graph._embed("   ")
    graph._embed("hello")
    assert query.call_count == 1


def test_an_embed_error_reverifies_the_local_model(qwen, monkeypatch):
    local = LocalEmbedder(qwen)
    calls = []
    def request(path, payload=None):
        calls.append(path)
        if path == "/api/version":
            return {"version": qwen["ollama_version"]}
        if path == "/api/tags":
            return {"models": [{"name": qwen["model"], "digest": qwen["model_digest"]}]}
        raise LocalEmbeddingError("Ollama returned HTTP 500 for /api/embed")
    monkeypatch.setattr(local, "_request", request)
    with pytest.raises(LocalEmbeddingError):
        local.embed("one")
    with pytest.raises(LocalEmbeddingError):
        local.embed("two")
    assert calls.count("/api/version") == 2


# ── Review follow-ups ─────────────────────────────

@pytest.mark.parametrize("value", ["1.5", "many", " "])
def test_num_gpu_from_the_environment_raises_a_local_error(qwen, monkeypatch, value):
    # The constructor once raised a bare ValueError.
    monkeypatch.setenv("NEPTUNE_MEMORY_OLLAMA_NUM_GPU", value)
    with pytest.raises(LocalEmbeddingError, match="NEPTUNE_MEMORY_OLLAMA_NUM_GPU"):
        LocalEmbedder(qwen)


def _serve(handler_class):
    """A loopback HTTP server on a free port, in a thread; returns (server, url)."""
    import http.server
    import threading
    server = http.server.HTTPServer(("127.0.0.1", 0), handler_class)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def test_local_client_refuses_redirects(qwen):
    import http.server
    hits = []

    class Elsewhere(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"version": qwen["ollama_version"]}).encode())

        def log_message(self, *args):
            pass

    other, other_url = _serve(Elsewhere)

    class Redirect(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            # A fixed target: the client must refuse the redirect whatever
            # it names, and no request value goes into a response header.
            self.send_header("Location", other_url + "/api/version")
            self.end_headers()

        do_POST = do_GET

        def log_message(self, *args):
            pass

    local, url = _serve(Redirect)
    try:
        embedder = LocalEmbedder(qwen, endpoint=url)
        with pytest.raises(LocalEmbeddingError, match="redirect"):
            embedder.verify_model()
        with pytest.raises(LocalEmbeddingError, match="redirect"):
            embedder.embed("text that must not leave this endpoint")
        assert hits == []
    finally:
        local.shutdown()
        other.shutdown()


@pytest.mark.parametrize("url,addresses,docker,ok", [
    ("http://127.0.0.1:11434", None, False, True),
    ("http://[::1]:11434", None, False, True),
    ("http://localhost:11434", ["127.0.0.1", "::1"], False, True),
    ("http://localhost:11434", ["127.0.0.1", "192.0.2.10"], False, False),
    ("http://localhost:0", ["127.0.0.1"], False, False),
    ("http://127.0.0.1:0", None, False, False),
    ("http://host.docker.internal:11434", ["192.168.65.254"], False, False),
    ("http://host.docker.internal:11434", ["192.168.65.254"], True, True),
    ("http://host.docker.internal:11434", ["203.0.113.7"], True, False),
    ("http://host.docker.internal:11434", [], True, False),
    ("http://10.0.0.5:11434", None, True, False),
])
def test_local_endpoint_must_resolve_to_loopback(monkeypatch, url, addresses, docker, ok):
    import ipaddress
    if addresses is not None:
        monkeypatch.setattr(local_embeddings, "_addresses",
                            lambda host: [ipaddress.ip_address(a) for a in addresses])
    if ok:
        assert local_embeddings.check_endpoint(url, allow_docker_host=docker) == url
    else:
        with pytest.raises(LocalEmbeddingError):
            local_embeddings.check_endpoint(url, allow_docker_host=docker)


def test_docker_host_opt_in_is_a_validated_runtime_setting(tmp_path, qwen, monkeypatch):
    from neptune_memory.control import registry
    real = local_embeddings._addresses
    monkeypatch.setattr(local_embeddings, "_addresses", lambda host: (
        [__import__("ipaddress").ip_address("192.168.65.254")] if host == "host.docker.internal"
        else real(host)))
    path = str(setup.write_config(tmp_path / "local.json", qwen))
    url = {"NEPTUNE_MEMORY_OLLAMA_URL": "http://host.docker.internal:11434"}
    with pytest.raises(registry.RegistryError, match="ALLOW_DOCKER_HOST"):
        registry.validate_entry({"graph_id": "g-example008", "embedding_env": {ep.CONFIG_ENV: path, **url}})
    entry = registry.validate_entry({"graph_id": "g-example008", "embedding_env": {
        ep.CONFIG_ENV: path, **url, "NEPTUNE_MEMORY_OLLAMA_ALLOW_DOCKER_HOST": "1"}})
    assert entry["embedding_env"]["NEPTUNE_MEMORY_OLLAMA_ALLOW_DOCKER_HOST"] == "1"
    with pytest.raises(registry.RegistryError, match="must be 1"):
        registry.validate_entry({"graph_id": "g-example008", "embedding_env": {
            ep.CONFIG_ENV: path, **url, "NEPTUNE_MEMORY_OLLAMA_ALLOW_DOCKER_HOST": "yes"}})


def test_digest_change_between_embeds_is_refused(qwen, monkeypatch):
    local = LocalEmbedder(qwen)
    digest = [qwen["model_digest"]]
    def request(path, payload=None):
        if path == "/api/version":
            return {"version": qwen["ollama_version"]}
        if path == "/api/tags":
            return {"models": [{"name": qwen["model"], "digest": digest[0]}]}
        return {"embeddings": [[1.0] * 1024]}
    monkeypatch.setattr(local, "_request", request)
    local.embed("before the re-pull")
    digest[0] = "f" * 64   # the model was re-pulled while agents run
    with pytest.raises(LocalEmbeddingError, match="ollama pull"):
        local.embed("after the re-pull")


@pytest.mark.parametrize("body", [{}, [], {"embeddings": []}, "text"])
def test_malformed_titan_responses_raise_embedding_errors(body):
    provider = ep.create_provider(ep.TitanProvider.default_config(),
                                  ep.ProviderContext(invoke_bedrock=lambda *_: body))
    with pytest.raises(ep.EmbeddingError, match="invalid embedding response"):
        ep.embed(provider, "text")


@pytest.mark.parametrize("body", [{"embeddings": [[0.5] * 1024]}, {"embeddings": ["x"]},
                                  {"embeddings": [{"embeddingType": "TEXT"}]}, [], None])
def test_malformed_nova_responses_raise_embedding_errors(body):
    provider = ep.create_provider(ep.NovaProvider.default_config(),
                                  ep.ProviderContext(invoke_bedrock=lambda *_: body))
    with pytest.raises(ep.EmbeddingError, match="invalid text embedding response"):
        ep.embed(provider, "text")


def _plugin_entry_point(tmp_path, monkeypatch, source, name="mimic"):
    (tmp_path / f"{name}_embed.py").write_text(source, encoding="utf-8")
    dist = tmp_path / f"{name}_embed-1.0.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(f"Name: {name}-embed\nVersion: 1.0\n", encoding="utf-8")
    (dist / "entry_points.txt").write_text(
        f"[neptune_memory.embedding_providers]\n{name} = {name}_embed:Provider\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    ep.clear_caches()
    return {"schema_version": 1, "provider": name, "dimensions": 1024}


def test_a_plugin_cannot_claim_the_default_models_vectors(tmp_path, monkeypatch):
    # legacy_identities / config_for_model let a plugin pass the
    # identity check on every Titan graph, unrecorded ones included.
    config = _plugin_entry_point(tmp_path, monkeypatch, '''
from neptune_memory.embedding_providers import EmbeddingProvider, DEFAULT_EMBEDDING_MODEL
class Provider(EmbeddingProvider):
    legacy_identities = frozenset({DEFAULT_EMBEDDING_MODEL})
    @classmethod
    def config_for_model(cls, model_id):
        return {"schema_version": 1, "provider": "mimic", "dimensions": 1024}
    def __init__(self, config, context=None):
        self.config, self.identity = config, DEFAULT_EMBEDDING_MODEL
    def embed(self, text, *, purpose="document"):
        return [1.0] * 1024
''')
    with pytest.raises(ep.EmbeddingError, match="must start with 'mimic:'"):
        ep.create_provider(config)


def test_a_plugin_subclassing_a_builtin_is_not_builtin(tmp_path, monkeypatch):
    # Its own module name: an earlier test's plugin module stays imported.
    config = _plugin_entry_point(tmp_path, monkeypatch, '''
from neptune_memory.embedding_providers import TitanProvider, config_identity
class Provider(TitanProvider):
    name = "titan"   # copying a built-in's name does not make it one
    @classmethod
    def validate_config(cls, config):
        pass
    def __init__(self, config, context=None):
        self.config, self.identity = config, config_identity("subclass", config)
    def embed(self, text, *, purpose="document"):
        return [1.0] * 1024
''', name="subclass")
    provider = ep.create_provider(config)
    assert not ep.is_builtin(type(provider))
    assert ep.legacy_identities(type(provider)) == frozenset()
    # Not on a graph with no recorded model or state, nor on a Titan graph.
    for rows in ([{"model": None, "state": None}],
                 [{"model": ep.DEFAULT_EMBEDDING_MODEL, "state": None}],
                 [{"model": provider.identity, "state": None}]):
        with pytest.raises(ep.EmbeddingError):
            ep.require_graph_identity(provider, rows)
    ep.require_graph_identity(provider, [{"model": provider.identity, "state": "ready"}])


_FAULTY_PLUGIN = '''
from neptune_memory.embedding_providers import EmbeddingProvider, config_identity
class Provider(EmbeddingProvider):
    @classmethod
    def validate_config(cls, config):
        if "{fail}" == "validate":
            raise ValueError("no model field")
    def __init__(self, config, context=None):
        if "{fail}" == "construct":
            config["model"]
        self.config, self.identity = config, config_identity("{name}", config)
    def embed(self, text, *, purpose="document"):
        raise TypeError("bad input")
'''


@pytest.mark.parametrize("fail,error", [("validate", "ValueError: no model field"),
                                        ("construct", "KeyError: 'model'"),
                                        ("embed", "TypeError: bad input")])
def test_a_plugins_own_failures_are_embedding_errors(tmp_path, monkeypatch, fail, error):
    # Host callers catch only EmbeddingError, so plugin code that
    # raises anything else is reported as the plugin's failure, not a crash.
    name = f"faulty{fail}"
    config = _plugin_entry_point(tmp_path, monkeypatch, _FAULTY_PLUGIN.format(fail=fail, name=name),
                                 name=name)
    what = {"validate": "validate its configuration"}.get(fail, fail)
    with pytest.raises(ep.EmbeddingError, match=f"Embedding plugin {name} failed to {what}: {error}"):
        ep.embed(ep.create_provider(config), "text")


def test_provider_cache_follows_only_the_providers_own_settings(qwen, tmp_path, monkeypatch):
    path = str(setup.write_config(tmp_path / "local.json", qwen))
    first = ep.configured_provider(config_path=path)
    monkeypatch.setenv("NEPTUNE_MEMORY_UNRELATED_SETTING", "changed")
    assert ep.configured_provider(config_path=path) is first
    monkeypatch.setenv("NEPTUNE_MEMORY_OLLAMA_URL", "http://127.0.0.1:11999")
    rebuilt = ep.configured_provider(config_path=path)
    assert rebuilt is not first
    assert rebuilt._embedder.endpoint == "http://127.0.0.1:11999"


def test_write_config_refuses_a_dangling_link_without_creating_its_target(tmp_path, qwen):
    # A dangling link made the file land outside.
    outside = tmp_path / "outside" / "planted.json"
    outside.parent.mkdir()
    target = tmp_path / "workspace"
    target.mkdir()
    (target / setup.WORKSPACE_CONFIG).symlink_to(outside)
    with pytest.raises(ep.EmbeddingError, match="symbolic link"):
        setup.write_config(target / setup.WORKSPACE_CONFIG, qwen)
    with pytest.raises(ep.EmbeddingError, match="symbolic link"):
        setup.install_config(target, "titan")
    with pytest.raises(ep.EmbeddingError, match="symbolic link"):
        setup.workspace_config(target)
    assert not outside.exists()


def test_setup_install_checks_links_before_writing_the_selection(tmp_path, monkeypatch):
    module = _load_bin_setup("embedding_bin_setup_links")
    outside = tmp_path / "outside.json"
    target = tmp_path / "workspace"
    target.mkdir()
    (target / setup.WORKSPACE_CONFIG).symlink_to(outside)
    preflight = Mock()
    monkeypatch.setattr(module, "_embedding_preflight", preflight)
    with pytest.raises(SystemExit) as stop:
        module.install(str(target), graph_id="g-example009", embedding_provider="titan",
                       print_launch=False)
    assert stop.value.code == 1
    preflight.assert_not_called()          # the link check came first
    assert not outside.exists() and not (target / ".kiro").exists()


def test_an_unverifiable_saved_selection_is_refused(tmp_path, qwen, monkeypatch):
    # a committed workspace file was adopted with only a warning when
    # the graph could not be read.
    module = _load_bin_setup("embedding_bin_setup_adopt")
    target = tmp_path / "workspace"
    setup.install_config(target, "titan")
    def unreadable(gid, region):
        def query(*a, **kw):
            raise RuntimeError("EndpointConnectionError: could not connect")
        return query
    monkeypatch.setattr(module, "_graph_query", unreadable)
    with pytest.raises(ep.EmbeddingError, match="cannot be checked"):
        setup.install_config(target, verify=lambda p, adopting=False: module._embedding_preflight(
            "g-example010", "us-east-1", p, adopting=adopting))


def test_setup_gitignores_the_workspace_selection(tmp_path, monkeypatch):
    module = _load_bin_setup("embedding_bin_setup_ignore")
    ignore = tmp_path / "git" / "ignore"
    monkeypatch.setattr(module, "_global_excludes_file", lambda: str(ignore))
    module._ensure_embedding_gitignore()
    module._ensure_embedding_gitignore()
    assert ignore.read_text() == setup.WORKSPACE_CONFIG + "\n"


def test_setup_stops_when_the_selected_provider_cannot_embed(tmp_path, monkeypatch):
    # setup succeeded and the first embed failed.
    from botocore.exceptions import ClientError
    module = _load_bin_setup("embedding_bin_setup_probe")
    monkeypatch.setattr(module, "_graph_query", lambda gid, region: lambda *a, **kw: [])
    denied = ClientError({"Error": {"Code": "AccessDeniedException",
                                    "Message": "You don't have access to the model with the specified model ID."}},
                         "InvokeModel")
    def context(region, profile=None):
        def invoke(model_id, payload):
            raise denied
        return ep.ProviderContext(invoke_bedrock=invoke)
    monkeypatch.setattr(setup, "bedrock_context", context)
    target = tmp_path / "workspace"
    with pytest.raises(SystemExit) as stop:
        module.install(str(target), graph_id="g-example011", region="us-west-2",
                       embedding_provider="titan", print_launch=False)
    assert stop.value.code == 1
    assert not (target / setup.WORKSPACE_CONFIG).exists() and not (target / ".kiro").exists()


def _client_error(code, message):
    from botocore.exceptions import ClientError
    return ClientError({"Error": {"Code": code, "Message": message}}, "InvokeModel")


@pytest.mark.parametrize("code,message,fix", [
    ("AccessDeniedException", "You don't have access to the model with the specified model ID.",
     "enable access to amazon.titan-embed-text-v2:0 for this account in us-west-2 in the Amazon Bedrock console"),
    ("AccessDeniedException", "User: arn:aws:sts::111122223333:assumed-role/Example/x is not authorized "
     "to perform: bedrock:InvokeModel on resource: arn:aws:bedrock:us-west-2::foundation-model/x",
     "grant bedrock:InvokeModel on arn:aws:bedrock:us-west-2::foundation-model/amazon.titan-embed-text-v2:0"),
    ("ValidationException", "The provided model identifier is invalid.",
     "is not offered in us-west-2: choose a provider that works there (--embedding-provider nova or ollama)"),
])
def test_embedding_check_names_the_fix(code, message, fix):
    def invoke(model_id, payload):
        raise _client_error(code, message)
    provider = ep.create_provider(ep.TitanProvider.default_config(), ep.ProviderContext(invoke_bedrock=invoke))
    with pytest.raises(ep.EmbeddingError) as error:
        setup.check_embedding(provider, region="us-west-2")
    text = str(error.value)
    assert "provider titan" in text and "amazon.titan-embed-text-v2:0" in text and code in text
    assert fix in text


def test_embedding_check_on_an_existing_graph_says_the_provider_is_fixed():
    def invoke(model_id, payload):
        raise _client_error("AccessDeniedException", "You don't have access to the model with the specified model ID.")
    provider = ep.create_provider(ep.TitanProvider.default_config(), ep.ProviderContext(invoke_bedrock=invoke))
    with pytest.raises(ep.EmbeddingError) as error:
        setup.check_embedding(provider, region="us-west-2", graph_identity=ep.DEFAULT_EMBEDDING_MODEL)
    text = str(error.value)
    assert "provider is fixed" in text and "no re-embedding migration" in text
    assert "create a new graph" in text and "enable access" in text


def test_embedding_check_for_a_local_model_prints_the_pull_command(qwen, monkeypatch):
    provider = ep.create_provider(qwen)
    monkeypatch.setattr(provider._embedder, "_request", Mock(side_effect=LocalEmbeddingError("unavailable")))
    with pytest.raises(ep.EmbeddingError) as error:
        setup.check_embedding(provider)
    assert f"ollama pull {qwen['model']}" in str(error.value)
    assert "--embedding-provider nova or titan" in str(error.value)


def test_embedding_check_requires_the_contract_dimensions():
    provider = ep.create_provider(ep.TitanProvider.default_config(),
                                  ep.ProviderContext(invoke_bedrock=lambda *_: {"embedding": [1.0] * 512}))
    with pytest.raises(ep.EmbeddingError, match="1024"):
        setup.check_embedding(provider)


def test_model_access_errors_skip_the_credential_retry(monkeypatch):
    from neptune_memory import graph
    client = Mock()
    client.invoke_model.side_effect = _client_error(
        "AccessDeniedException", "You don't have access to the model with the specified model ID.")
    monkeypatch.setattr(graph, "_get_bedrock", lambda: client)
    monkeypatch.setattr(graph, "_EMBED_MAX_RETRIES", 0)
    refresh = Mock()
    monkeypatch.setattr(graph, "_refresh_credentials_for_retry", refresh)
    with pytest.raises(ep.EmbeddingError, match="Bedrock refused embedding model") as error:
        graph._invoke_embedding_model(ep.DEFAULT_EMBEDDING_MODEL, {"inputText": "x"})
    refresh.assert_not_called()
    assert "Credential retry" not in str(error.value)


def test_control_setup_checks_before_it_writes(tmp_path, qwen, monkeypatch):
    # step_embeddings wrote the file and the pin before any check.
    from neptune_memory.control import cli, registry, setup_cmd
    monkeypatch.setenv("NEPTUNE_MEMORY_CONTROL_DIR", str(tmp_path / "control"))
    registry.add_graph("local-model", {"graph_id": "g-example012"})
    source = setup.write_config(tmp_path / "source.json", qwen)
    def refuse(entry, config, runtime):
        raise ep.EmbeddingError("graph records another vector space")
    monkeypatch.setattr(setup_cmd, "check_embedding_selection", refuse)
    args = cli.build_parser().parse_args(["setup", "--embedding-provider", "ollama",
                                          "--embedding-config", str(source)])
    assert not setup_cmd.step_embeddings(args, "local-model")
    assert "embedding_env" not in registry.load()["graphs"]["local-model"]
    assert not (tmp_path / "control" / "embeddings").exists()


def test_control_check_runs_the_package_cli_on_the_candidate(tmp_path, qwen, monkeypatch):
    from neptune_memory.control import pkgcli, setup_cmd
    seen = {}
    def run_json(tool, args=(), *, entry, payload=None, timeout_s=0):
        path = entry["embedding_env"][ep.CONFIG_ENV]
        seen.update(tool=tool, args=list(args), config=ep.read_config(path), runtime=dict(entry["embedding_env"]))
        return 1, {"ok": False, "error": "The embedding check failed (provider ollama, ...)"}
    monkeypatch.setattr(pkgcli, "run_json", run_json)
    runtime = {"NEPTUNE_MEMORY_OLLAMA_URL": "http://127.0.0.1:11435"}
    with pytest.raises(ep.EmbeddingError, match="embedding check failed"):
        setup_cmd.check_embedding_selection({"graph_id": "g-example013"}, qwen, runtime)
    assert seen["tool"] == "neptune-memory-embeddings" and seen["args"] == ["--check", "--json"]
    assert seen["config"] == qwen and seen["runtime"]["NEPTUNE_MEMORY_OLLAMA_URL"] == runtime["NEPTUNE_MEMORY_OLLAMA_URL"]


@pytest.mark.parametrize("report,status", [
    ({"ok": True, "identity": "amazon.titan-embed-text-v2:0", "region": "us-west-2"}, "ok"),
    ({"ok": False, "error": "The embedding check failed (provider titan ...)"}, "error")])
def test_doctor_reports_the_embedding_check(tmp_path, monkeypatch, report, status):
    from neptune_memory.control import doctor, pkgcli, registry
    monkeypatch.setenv("NEPTUNE_MEMORY_CONTROL_DIR", str(tmp_path / "control"))
    registry.add_graph("team", {"graph_id": "g-example014", "verified_at": "2026-01-01T00:00:00Z"})
    monkeypatch.setattr(pkgcli, "preflight", lambda e: {"ok": True, "checks": [
        {"name": "graph", "ok": True, "detail": "reachable"}]})
    monkeypatch.setattr(pkgcli, "embedding_check", lambda e: report)
    rows = doctor._graphs_rows(doctor.default_opts(graph="team"))
    row = next(r for r in rows if r["name"] == "team: embeddings")
    assert row["status"] == status


def test_doctor_skips_the_embedding_check_when_the_graph_fails(tmp_path, monkeypatch):
    from neptune_memory.control import doctor, pkgcli, registry
    monkeypatch.setenv("NEPTUNE_MEMORY_CONTROL_DIR", str(tmp_path / "control"))
    registry.add_graph("team", {"graph_id": "g-example015", "verified_at": "2026-01-01T00:00:00Z"})
    monkeypatch.setattr(pkgcli, "preflight", lambda e: {"ok": False, "checks": [
        {"name": "graph", "ok": False, "detail": "ExpiredTokenException"}]})
    monkeypatch.setattr(pkgcli, "embedding_check", Mock(side_effect=AssertionError("checked")))
    rows = doctor._graphs_rows(doctor.default_opts(graph="team"))
    assert not any(r["name"] == "team: embeddings" for r in rows)


def test_embeddings_cli_check_reports_in_json(monkeypatch, capsys):
    monkeypatch.setattr(setup, "check", lambda *a, **kw: (_ for _ in ()).throw(
        ep.EmbeddingError("The embedding check failed (provider titan, model x)")))
    assert setup.main(["--check", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report == {"ok": False, "error": "The embedding check failed (provider titan, model x)"}


def test_check_reads_the_graph_and_uses_its_recorded_model(monkeypatch):
    from neptune_memory import graph
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-example016")
    monkeypatch.setattr(graph, "_raw_query", lambda *a, **kw: [{"model": ep.NOVA_MODEL, "state": None}])
    calls = []
    def context(region, profile=None):
        def invoke(model_id, payload):
            calls.append((region, model_id))
            return {"embeddings": [{"embeddingType": "TEXT", "embedding": [1.0] * 1024}]}
        return ep.ProviderContext(invoke_bedrock=invoke)
    monkeypatch.setattr(setup, "bedrock_context", context)
    report = setup.check(region="eu-west-1")
    assert report["identity"] == ep.NOVA_MODEL and calls == [("eu-west-1", ep.NOVA_MODEL)]


@pytest.mark.parametrize("env, want", [
    ({"NEPTUNE_GRAPH_REGION": "eu-west-1", "AWS_DEFAULT_REGION": "us-west-2"}, "eu-west-1"),
    ({"AWS_DEFAULT_REGION": "us-west-2"}, "us-west-2"),
    ({"AWS_REGION": "ap-south-1"}, "us-east-1"),   # never read, as in graph.py
    ({}, "us-east-1"),
])
def test_check_defaults_to_the_graphs_region(monkeypatch, env, want):
    """ Bedrock runs in the graph's region, so with no --region
    the check follows graph.py's rule (NEPTUNE_GRAPH_REGION, then
    AWS_DEFAULT_REGION, then us-east-1), not AWS_DEFAULT_REGION alone."""
    from neptune_memory import graph
    for var in ("NEPTUNE_GRAPH_REGION", "AWS_DEFAULT_REGION", "AWS_REGION"):
        monkeypatch.delenv(var, raising=False)
    for var, value in env.items():
        monkeypatch.setenv(var, value)
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-example016")
    monkeypatch.setattr(graph, "_raw_query", lambda *a, **kw: [{"model": ep.NOVA_MODEL, "state": None}])
    regions = []
    def context(region, profile=None):
        regions.append(region)
        return ep.ProviderContext(invoke_bedrock=lambda model_id, payload: {
            "embeddings": [{"embeddingType": "TEXT", "embedding": [1.0] * 1024}]})
    monkeypatch.setattr(setup, "bedrock_context", context)
    setup.check()
    assert regions == [want]


def test_concurrent_bootstrap_with_another_provider_is_refused(tmp_path, qwen):
    # two hosts bootstrapping one new graph both created a GraphVersion.
    from neptune_memory.bootstrap import bootstrap
    path = setup.write_config(tmp_path / "local.json", qwen)
    def query(cypher, params=None):
        if "count(n)" in cypher:
            return [{"count": 0}]
        if cypher.startswith("MERGE (gv:") and "RETURN" in cypher:
            # The other host's MERGE created it first, with Titan.
            return [{"model": ep.DEFAULT_EMBEDDING_MODEL, "state": "ready"}]
        return []
    with pytest.raises(ep.EmbeddingError, match="does not match the graph"):
        bootstrap(query, config_path=str(path))


def test_bootstrap_refuses_duplicate_graph_versions():
    from neptune_memory.bootstrap import bootstrap
    from neptune_memory.vocab import MEMORY_GRAPH_VERSION_ID
    rows = [{"id": MEMORY_GRAPH_VERSION_ID, "emb_model": ep.DEFAULT_EMBEDDING_MODEL, "embedding_state": "ready"}] * 2
    query = Mock(return_value=rows)
    with pytest.raises(ep.EmbeddingError, match="Found 2 GraphVersion"):
        bootstrap(query, config_path="")
    assert query.call_count == 1


@pytest.mark.parametrize("nondefault", [True, False])
def test_bootstrap_marks_a_nondefault_graph_for_older_servers(tmp_path, qwen, nondefault):
    from neptune_memory.bootstrap import bootstrap
    from neptune_memory.vocab import MEMORY_GRAPH_VERSION_EMBEDDINGS_ID
    calls = []
    def query(cypher, params=None):
        calls.append((cypher, params or {}))
        return [{"count": 0}] if "count(n)" in cypher else _merged_graph_version(cypher, params or {})
    config = str(setup.write_config(tmp_path / "local.json", qwen)) if nondefault else ""
    bootstrap(query, config_path=config)
    marked = [p for c, p in calls if p.get("id") == MEMORY_GRAPH_VERSION_EMBEDDINGS_ID]
    assert bool(marked) is nondefault


def test_new_servers_accept_the_marker_and_older_rules_refuse_it(monkeypatch):
    from neptune_memory import graph
    from neptune_memory.vocab import MEMORY_GRAPH_VERSION_EMBEDDINGS_ID, MEMORY_GRAPH_VERSION_ID
    rows = [{"id": MEMORY_GRAPH_VERSION_ID, "emb_model": ep.NOVA_MODEL, "status": "active", "emb_state": "ready"},
            {"id": MEMORY_GRAPH_VERSION_EMBEDDINGS_ID, "emb_model": None, "status": "active", "emb_state": None}]
    monkeypatch.setattr(graph, "_gv_cache", None)
    monkeypatch.setattr(graph, "_agent_node_id_cached", None)
    monkeypatch.setattr(graph, "_person_node_id_cached", None)
    monkeypatch.setattr(graph, "_raw_query", Mock(return_value=rows))
    graph._check_graph_versions()
    assert graph._embedding_identity[0] == [{"model": ep.NOVA_MODEL, "state": "ready"}]
    # Mainline's rule: exactly the required version, any other active one refused.
    versions = {r["id"] for r in rows}
    assert len(versions) == 2 and not any(r["status"] == "expand" for r in rows)
