# Embedding providers

NeptuneMemory can use Amazon Titan or Nova on Bedrock, a pinned Ollama model on the local
machine, or an installed Python provider plugin. Provider selection is independent
of the OSS/internal edition plugin system. Existing installations default to Titan
V2. The graph and S3 Vectors index currently require **1024 dimensions**.

## Choose during installation

The global control center supports the same provider selection:

```sh
neptune-memory setup --graph-id YOUR_GRAPH_ID --embedding-provider ollama \
  --embedding-config /path/to/shared-embedding.json
```

It copies the configuration into `~/.neptune-memory/embeddings/<graph-id>/` (or
`NEPTUNE_MEMORY_CONTROL_DIR/embeddings/<graph-id>/`) and records its absolute path
plus the local Ollama URL/GPU settings with that graph. MCP, hook and worker
launches reuse the saved settings after a restart, without relying on a GUI
client inheriting shell variables. Reinstall preserves the saved choice and
refuses a different vector space. Selecting another registered graph removes
the previous graph's inherited embedding settings. Worker passthrough retains
an explicitly supplied configuration.
Importing an existing `bin/setup` Kiro agent or exported graph environment also
preserves its provider settings; malformed pins are reported instead of dropped.

The direct workspace installer remains available:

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
default on a new installation and the saved selection on a reinstall. A
`NEPTUNE_MEMORY_EMBEDDING_CONFIG` exported in the shell is never adopted by an
install, because it may belong to another graph: setup warns and asks for
`--embedding-config` instead. The same holds for the control center's
`neptune-memory setup` on a graph with no saved selection.

Without a configuration file, `NEPTUNE_MEMORY_EMBEDDING_MODEL` (or a graph's
recorded model) selects a built-in Bedrock provider by model id. Supported ids:
`amazon.titan-embed-text-v2:0` (the default) and
`amazon.nova-2-multimodal-embeddings-v1:0`. Any other id fails with a message
listing these; other models need a provider configuration.

Setup stores the configuration at `<target>/.neptune-memory-embedding.json` and
passes its absolute path to Kiro and Claude Code MCP servers and Claude hooks.
The file is created without following links: a link at that path, even a
dangling one, stops setup before anything is written. Setup adds the file name
to the global gitignore (as it does `neptune-memory-state/`), so a clone does
not bring another checkout's selection. A saved file that nobody selected in
the current run is used only after it is checked against the graph: when the
graph cannot be read, setup refuses it and asks for `--embedding-provider` or
`--embedding-config`. The server interpreter must also
have the selected plugin installed. `--check` and `--check-only` remain read-only.

For other harnesses or a package installation, use the standalone configurator:

```sh
python -m neptune_memory.embedding_setup --list
python -m neptune_memory.embedding_setup --provider titan --output embedding-config.json
python -m neptune_memory.embedding_setup --provider ollama \
  --config shared-embedding.json --output embedding-config.json --probe
```

The configurator is `bin/neptune-memory-embeddings` in a checkout, or
`python -m neptune_memory.embedding_setup` anywhere the package is importable. `--probe` calls the
selected provider for both document and query inputs before saving. It does not
write a graph or migrate vectors. Configuration without `--probe` performs no
model inference. Titan inference uses the AWS SDK credential chain and incurs
normal Bedrock charges.

## Adopt the configuration in every harness

`bin/setup` configures Kiro and Claude Code. The control center
(`neptune-memory setup`) binds the harnesses it has adapters for (Kiro CLI,
Claude Code, KiroCrew, KiRoom and tmux) from the graph's saved settings. Any
other harness, Codex included, is configured by hand with the steps below.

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

For Docker Desktop, mount the configuration read-only, set
`NEPTUNE_MEMORY_OLLAMA_URL=http://host.docker.internal:11434`, and opt in with
`NEPTUNE_MEMORY_OLLAMA_ALLOW_DOCKER_HOST=1`. That name is not a loopback
address: without the opt-in it is refused, and with it every address it
resolves to must be private or loopback. On Linux, a host network container can
use loopback. These endpoints and GPU placement are machine-specific and do not
change the shared vector identity.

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
`truncate=false`, verifies the runtime version on first use and again once a
minute, checks the model digest (a local `/api/tags` call) before every
embedding request, because requests name the model and a re-pull changes the
build, and validates and L2-normalizes returned vectors. The client refuses
HTTP redirects, so whatever answers on the local port cannot send the request
or the pinned digest check to another host. Each request to the local runtime
times out after 10 seconds (`NEPTUNE_MEMORY_OLLAMA_TIMEOUT` to change it), so a
stalled runtime fails a turn's embedding quickly instead of holding the prompt.
No cloud fallback occurs on failure.

Local inference adds its latency to every search and every write that embeds,
including the prompt hook's steering match. Measure it on each machine before
adopting a local model for a whole team.

Existing schema-1 pinned Qwen configurations retain their exact fingerprint and
preprocessing. Do **not** convert an existing graph's configuration to schema 2
as housekeeping: it represents a new vector identity.

A Mac Studio, Windows GPU host, or older GTX host can run its own Ollama instance
with the same model/configuration. `NEPTUNE_MEMORY_OLLAMA_NUM_GPU=0` selects CPU
placement when needed. Validate semantic parity on each machine before writing;
a matching digest alone does not prove identical behavior across hardware.
The built-in adapter accepts loopback endpoints only: `127.0.0.1`, `::1`, or a
name such as `localhost` whose every address is loopback, on a port from 1 to
65535, plus `host.docker.internal` with the opt-in above.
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

The common configuration requires `schema_version`, `provider: "acme"`, and
`dimensions: 1024`. Include every model/revision/preprocessing setting that can
change vector meaning. Everything else about the provider is declared on its
class, and the host (graph, bootstrap, setup and the control center) uses only
these declarations:

| Class attribute or method | Purpose |
|---|---|
| `name` | The provider name; equals the configuration's `provider` |
| `config_schema_versions` | `schema_version` values accepted (default `(1,)`) |
| `validate_config(config)` | Provider-specific checks; raise `EmbeddingError` naming the field |
| `runtime_env_keys` | Machine-local, non-secret settings read at runtime (for example a local endpoint). The control center persists them per graph and passes them to MCP servers, hooks and workers |
| `validate_runtime_env(env)` | Checks those settings; the control center calls it before saving |
| `default_config()` / `requires_config` | Safe defaults; without them installation needs `--embedding-config` |
| `config_for_model(model_id)` | Built-ins only: serve a legacy Bedrock model id (ignored for plugins) |
| `legacy_identities` | Built-ins only: identities the provider may adopt on a graph with no recorded embedding state (ignored for plugins) |
| `explain_failure(config, exc, ...)` | Optional: the fix for a failed embedding check, in one sentence |
| `is_interactive_default` | Offered first in the interactive menu |

A plugin's `identity` must start with its provider name and a colon
(`config_identity("acme", config)` does this). A plugin's `legacy_identities`
and `config_for_model` are ignored, even when it subclasses a built-in
provider, so a plugin can never claim a built-in model's vectors.

Install the trusted package with pip into the MCP interpreter, then select it:

```sh
python -m pip install /path/to/acme-provider-package
python -m neptune_memory.embedding_setup --list
python bin/setup --graph-id YOUR_GRAPH_ID --target /path/to/workspace \
  --embedding-provider acme --embedding-config acme.json
```

Unselected providers are never imported: not by the server, and not by the
control center, which loads only the provider a graph's configuration names
when it validates, saves or launches that graph. A selected plugin that fails
to import reports its import error. Any other exception a plugin raises while
validating its configuration, constructing or embedding is reported as an
embedding error that names the plugin. Two providers declaring the same runtime
setting is an error. Duplicate names (including
built-in `titan`, `nova` and `ollama`), unsupported contracts, unknown providers, invalid
dimensions, nonnumeric/nonfinite vectors and zero vectors fail explicitly.
Plugins execute trusted Python code in the server process; entry points are an
extension mechanism, not a sandbox. Do not install untrusted packages.

A provider configuration file decides which installed plugin's code runs. The
control center, launches and bootstrap import the plugin a configuration names
(to read its runtime settings and build it) before anything compares it with
the graph's recorded identity. The graph check still runs before any
inference, but not before the plugin's import. Keep provider configuration
files where only you can write them, and install only plugins you trust.

## Existing graphs and migrations

Before inference, each embedding compares the provider identity with the
graph's GraphVersion. The graph's identity is read at most once a minute per
process (the same read as the schema version check), so the default path makes
no extra graph request per embedding. A mismatch re-reads the graph once,
because another harness may have changed it, and then stops the request before
any inference; the cached identity is dropped on every embedding failure.

A graph bootstrapped before the embedding model was recorded has neither a
model nor a state on its GraphVersion. Its vectors were made by the default
model, so the default provider keeps working on it and bootstrap records the
model; any other provider is refused. Graphs recorded with the Titan or Nova
model id but no state keep working with that model. Bootstrap records the
identity and configuration for every new graph (`embeddingState: ready`) and
refuses to relabel an existing vector space or an unversioned populated graph.

`bin/setup` and the control center's `neptune-memory setup` check a selected or
saved provider against the graph's recorded identity, read-only, and embed one
short text with it in the graph's Region, before they write the workspace
configuration, the registry pin or any harness configuration. A refused
provider, or one that cannot embed, stops setup with nothing written. Without a
selection, setup checks the graph's own provider the same way and warns on a
failure. `neptune-memory doctor` runs the same check for each reachable graph
(`neptune-memory-embeddings --check` runs it alone), so a model that later
becomes unavailable shows up there instead of as vector search that quietly
returns nothing. If a workspace file from an earlier attempt selects another
provider and no graph has used it, setup names the file to remove before
trying again.

When the check fails, the message names the provider, the model, the Region and
the error, and the fix:

| Case | Fix |
|---|---|
| New graph, Bedrock model access not enabled | Enable access to the model for this account and Region in the Bedrock console (Model access), then run setup again |
| New graph, IAM denies `bedrock:InvokeModel` | Grant it on the model's ARN (`arn:aws:bedrock:<region>::foundation-model/<model>`), then run setup again |
| New graph, model not offered in this Region | Choose a provider that works there (`--embedding-provider nova` or `ollama`), or create the graph in a Region that offers the model. Bedrock always runs in the graph's Region |
| Ollama not running, or the pinned model missing | Start Ollama and run the `ollama pull` command the message prints, then check that `ollama list` shows the pinned digest; or choose a Bedrock provider |
| Existing graph | Its provider is fixed, and no re-embedding migration ships yet. Restore access to the recorded model (the first two cases), or create a new graph with a provider that works and move the data over |

At runtime, Bedrock refusing the model (access, IAM or Region) is reported as
that, not as a credential problem: it does not go through the credential
refresh and retry.

A graph whose provider is not the default model also carries a second active
GraphVersion, `GV-002-embedding-providers`. Servers without embedding providers
require exactly `GV-001-v1-to-v2`, so they refuse such a graph with a version
error instead of failing on every embedding. Bootstrap creates the
GraphVersion with `MERGE` and reads it back, so when two hosts bootstrap one
new graph at once with different providers, the second is refused instead of
creating a second GraphVersion.

Installing a different provider is not a migration, and no re-embedding
migration tool ships yet: nothing in this release writes an embedding state
other than `ready`. Changing a graph's provider means stopping all writers,
re-embedding **both** the graph and the S3 vector tier, validating retrieval,
and restarting every harness with the new identity. Never change just the
GraphVersion label to bypass the guard.

References: [Python entry-point specification](https://packaging.python.org/en/latest/specifications/entry-points/),
[Titan embedding request contract](https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-titan-embed-text.html),
[Nova embedding request contract](https://docs.aws.amazon.com/nova/latest/userguide/embeddings-schema.html),
[Ollama embedding API](https://docs.ollama.com/api/embed).
