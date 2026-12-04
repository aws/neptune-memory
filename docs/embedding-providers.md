# Embedding providers

NeptuneMemory can use Amazon Titan or Nova on Bedrock, a pinned Ollama model on the local
machine, or an installed Python provider plugin. Provider selection is independent
of the OSS/internal edition plugin system. Existing installations default to Titan
V2. The graph and S3 Vectors index currently require **1024 dimensions**.

## Choose during installation

For a new graph, select Titan explicitly:

```sh
python bin/setup --graph-id YOUR_GRAPH_ID --target /path/to/workspace --embedding-provider titan
```

For a pinned local model, prepare the shared configuration described below:

```sh
python bin/setup --graph-id YOUR_GRAPH_ID --target /path/to/workspace \
  --embedding-provider ollama --embedding-config /path/to/shared-embedding.json
```

Use `--embedding-provider nova` for Nova text embeddings on a new graph.
Use `--choose-embedding-provider` for an interactive selection. The menu includes
installed third-party providers. Use `--embedding-provider NAME --embedding-config
FILE` for unattended installations. Omitting these flags preserves the Titan
default on a new installation and the saved selection on a reinstall.

Setup stores the configuration at `<target>/.neptune-memory-embedding.json` and
passes its absolute path to Kiro and Claude Code MCP servers and Claude hooks.
Keep this non-secret file with the workspace. The server interpreter must also
have the selected plugin installed. `--check` and `--check-only` remain read-only.

For other harnesses or a package installation, use the standalone configurator:

```sh
python -m neptune_memory.embedding_setup --list
python -m neptune_memory.embedding_setup --provider titan --output embedding-config.json
python -m neptune_memory.embedding_setup --provider ollama \
  --config shared-embedding.json --output embedding-config.json --probe
```

The installed console command is `neptune-memory-embeddings`. `--probe` calls the
selected provider for both document and query inputs before saving. It does not
write a graph or migrate vectors. Configuration without `--probe` performs no
model inference. Titan inference uses the AWS SDK credential chain and incurs
normal Bedrock charges.

## Adopt the configuration in every harness

1. Point every harness at the same Neptune graph and reuse its project scope IDs.
2. Install this version of NeptuneMemory and any provider package into the Python
   environment that actually launches the MCP server.
3. Copy the **identical shared JSON** to each machine. Set
   `NEPTUNE_MEMORY_EMBEDDING_CONFIG` in the MCP server's environment to that
   machine's absolute file path. Do not rely on a GUI harness inheriting a shell.
4. Supply AWS credentials through the existing credential mechanism. Credentials
   and API tokens never belong in the shared provider JSON.
5. Run the configurator's `--probe` on each machine, restart its MCP server, and
   verify a scoped semantic `GraphSearch` against the existing graph. A list-only
   search with an empty query does not verify embeddings.

POSIX shell:

```sh
export NEPTUNE_MEMORY_EMBEDDING_CONFIG="/absolute/path/embedding-config.json"
export NEPTUNE_MEMORY_OLLAMA_URL="http://127.0.0.1:11434"
neptune-memory-mcp
```

PowerShell:

```powershell
$env:NEPTUNE_MEMORY_EMBEDDING_CONFIG = 'C:\NeptuneMemory\embedding-config.json'
$env:NEPTUNE_MEMORY_OLLAMA_URL = 'http://127.0.0.1:11434'
neptune-memory-mcp
```

For Docker Desktop, mount the configuration read-only and use
`NEPTUNE_MEMORY_OLLAMA_URL=http://host.docker.internal:11434`. On Linux, a host
network container can use loopback. These endpoints and GPU placement are
machine-specific and do not change the shared vector identity.

## Pin a local model

Install Ollama and the selected embedding model separately. This installer never
downloads models or starts a public inference server. Obtain the exact runtime
version from `/api/version` and full model manifest SHA256 from `/api/tags`, then
agree on one shared configuration before bootstrapping a new graph. A model must
support 1024-dimensional output and the selected input/context limits.

Example configuration shape (replace both pin placeholders with verified values):

```json
{
  "schema_version": 2,
  "provider": "ollama",
  "model": "your-pinned-embedding-model:revision",
  "model_digest": "REPLACE_WITH_FULL_LOWERCASE_SHA256",
  "dimensions": 1024,
  "context_length": 8192,
  "max_utf8_bytes": 8000,
  "query_instruction": "",
  "normalization": "l2",
  "ollama_version": "REPLACE_WITH_VERIFIED_RUNTIME_VERSION"
}
```

Set `query_instruction` only when the model expects instruction-prefixed queries.
With a nonempty instruction, query inputs use `Instruct: ...\nQuery: ...`;
documents remain unprefixed. UTF-8 input limits include the prefix. Inference uses
`truncate=false`, checks runtime/model pins before and after each request, and
validates and L2-normalizes returned vectors. No cloud fallback occurs on failure.

Existing schema-1 pinned Qwen configurations retain their exact fingerprint and
preprocessing. Do **not** convert an existing graph's configuration to schema 2
as housekeeping: it represents a new vector identity.

A Mac Studio, Windows GPU host, or older GTX host can run its own Ollama instance
with the same model/configuration. `NEPTUNE_MEMORY_OLLAMA_NUM_GPU=0` selects CPU
placement when needed. Validate semantic parity on each machine before writing;
a matching digest alone does not prove identical behavior across hardware.
The built-in adapter accepts loopback and Docker Desktop host endpoints only.
For a shared host, use an authenticated tunnel terminating on local loopback, or
implement a provider with an explicitly secured remote transport. Do not expose
an unauthenticated Ollama port on the network.

This selection controls **embeddings**. Other optional Bedrock features, such as
summary generation, retain their own configuration. Provide explicit summaries
when using a deployment that disables Bedrock summary generation.

## Implement another provider

Create a Python package with an entry point in its `pyproject.toml`:

```toml
[project.entry-points."neptune_memory.embedding_providers"]
acme = "acme_embeddings:AcmeProvider"
```

The entry point must load a subclass of
`neptune_memory.embedding_providers.EmbeddingProvider` with contract version 1:

```python
from neptune_memory.embedding_providers import EmbeddingProvider, config_identity

class AcmeProvider(EmbeddingProvider):
    contract_version = 1

    def __init__(self, config, context=None):
        # Validate your allowed fields, immutable model revision, preprocessing,
        # normalization and service response contract here. Do not call a service.
        self.config = dict(config)
        self.identity = config_identity("acme", config)

    def embed(self, text, *, purpose="document"):
        # Call your actual inference backend and return a list of 1024 numbers.
        # Honor document/query preprocessing from the shared configuration.
        # Read credentials and machine endpoints separately from the environment.
        raise NotImplementedError("Implement the actual backend invocation")
```

The common configuration requires `schema_version: 1`, `provider: "acme"`, and
`dimensions: 1024`. Include every model/revision/preprocessing setting that can
change vector meaning. Define `default_config()` if the provider has safe defaults;
otherwise installation requires `--embedding-config`.

Install the trusted package with pip into the MCP interpreter, then select it:

```sh
python -m pip install /path/to/acme-provider-package
python -m neptune_memory.embedding_setup --list
python bin/setup --graph-id YOUR_GRAPH_ID --target /path/to/workspace \
  --embedding-provider acme --embedding-config acme.json
```

Discovery does not import unselected providers. Duplicate names (including
built-in `titan`, `nova` and `ollama`), unsupported contracts, unknown providers, invalid
dimensions, nonnumeric/nonfinite vectors and zero vectors fail explicitly.
Plugins execute trusted Python code in the server process; entry points are an
extension mechanism, not a sandbox. Do not install untrusted packages.

## Existing graphs and migrations

Each embedding request compares the provider identity with a fresh GraphVersion
read before inference. A mismatched identity or non-ready migration state stops
the request. Legacy Titan graphs without an embedding-state property continue
working. Bootstrap records the identity/configuration for an empty new graph;
it refuses to relabel an existing vector space or an unversioned populated graph.

Installing a different provider is not a migration. To change providers, stop
all writers, preserve source content and a recovery plan, re-embed **both** graph
and S3 vector tiers under coordinated migration tooling, validate retrieval, and
restart all harnesses with the agreed identity. Setup does not perform this
operation. Never change just the GraphVersion label to bypass the guard.

References: [Python entry-point specification](https://packaging.python.org/en/latest/specifications/entry-points/),
[Titan embedding request contract](https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-titan-embed-text.html),
[Nova embedding request contract](https://docs.aws.amazon.com/nova/latest/userguide/embeddings-schema.html),
[Ollama embedding API](https://docs.ollama.com/api/embed).
