# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Embedding provider contract and registry, independent of edition plugins.

Installed packages register factories in ``neptune_memory.embedding_providers``.
A factory is an EmbeddingProvider subclass accepting (config, context=None).
Installing a plugin trusts its Python code.

Everything provider-specific lives on the provider class: its configuration
schema, the machine-local environment it reads, and which graph identities it
may adopt on a graph that predates recorded embedding state. Host modules
(graph, bootstrap, setup, the control center) only use the declarations below
and never name a provider.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
import hashlib
from importlib import metadata
import json
import math
import os
from pathlib import Path
import re
import threading
from typing import Callable

from neptune_memory.vocab import DEFAULT_EMBEDDING_MODEL, EMBED_INPUT_MAX_CHARS

ENTRY_POINT_GROUP = "neptune_memory.embedding_providers"
CONTRACT_VERSION = 1
DIMENSIONS = 1024
CONFIG_ENV = "NEPTUNE_MEMORY_EMBEDDING_CONFIG"
#: Legacy selection by Bedrock model id, used when no configuration file is set.
LEGACY_MODEL_ENV = "NEPTUNE_MEMORY_EMBEDDING_MODEL"
NOVA_MODEL = "amazon.nova-2-multimodal-embeddings-v1:0"
PURPOSES = ("document", "query")


class EmbeddingError(RuntimeError):
    """Configuration, compatibility or inference failed; no fallback is safe."""


@dataclass(frozen=True)
class ProviderContext:
    # Host-owned invocation retains credential refresh and usage accounting.
    # Plugins need not use AWS. This callable returns the decoded JSON response.
    invoke_bedrock: Callable[[str, dict], dict] | None = None


def aws_error(exc) -> tuple:
    """(code, message) of the first AWS ClientError in ``exc``'s chain, else ("", "")."""
    seen, e = set(), exc
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        resp = getattr(e, "response", None)
        if isinstance(resp, dict) and isinstance(resp.get("Error"), dict):
            return str(resp["Error"].get("Code", "")), str(resp["Error"].get("Message", ""))
        e = e.__cause__ or e.__context__
    return "", ""


def config_digest(config: dict) -> str:
    """SHA-256 of the canonical JSON form of a configuration."""
    canonical = json.dumps(config, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                           allow_nan=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def config_identity(provider: str, config: dict) -> str:
    """Include every vector-affecting setting; exclude machine endpoint/secrets."""
    return provider + ":" + config_digest(config)


def validate_vector(vector, dimensions=DIMENSIONS, *, normalize=False):
    """Check a provider's vector; with ``normalize``, return it L2-normalised."""
    if not isinstance(vector, list):
        raise EmbeddingError(f"Embedding must be a list of {dimensions} numbers, got {type(vector).__name__}")
    if len(vector) != dimensions:
        raise EmbeddingError(f"Expected exactly {dimensions} embedding dimensions, got {len(vector)}")
    if any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x)
           for x in vector):
        raise EmbeddingError("Embedding contains a non-finite or non-numeric value")
    norm = math.hypot(*vector)
    if not math.isfinite(norm) or norm <= 0:
        raise EmbeddingError("Embedding has zero or invalid norm")
    # Without normalize, validation must not change a provider's vector space.
    return [x / norm for x in vector] if normalize else vector


def require_fields(provider: str, config: dict, fields) -> None:
    """Raise naming the missing and unexpected configuration fields."""
    wanted = set(fields)
    missing, extra = sorted(wanted - set(config)), sorted(set(config) - wanted)
    if missing or extra:
        parts = ([f"missing {', '.join(missing)}"] if missing else []) + \
                ([f"unexpected {', '.join(extra)}"] if extra else [])
        raise EmbeddingError(f"{provider} embedding configuration: {'; '.join(parts)}")


class EmbeddingProvider(ABC):
    contract_version = CONTRACT_VERSION
    dimensions = DIMENSIONS
    #: Registered name; equals the configuration's ``provider`` field.
    name: str = ""
    #: Configuration ``schema_version`` values this provider accepts.
    config_schema_versions: tuple = (1,)
    #: Machine-local, non-secret environment the provider reads at runtime
    #: (for example a local endpoint). Persisted per graph by the control
    #: center and passed to MCP servers, hooks and workers.
    runtime_env_keys: tuple = ()
    #: Identities this provider may adopt on a GraphVersion with no recorded
    #: embedding state (graphs bootstrapped before state was recorded). A
    #: GraphVersion with no recorded model either was written by the default
    #: model, so only a provider listing that model may adopt it. Declared per
    #: class, never inherited by meaning: a subclass states its own.
    legacy_identities: frozenset = frozenset()
    #: Offered first in an interactive selection.
    is_interactive_default = False
    #: Needs a shared JSON configuration file (no usable default_config).
    requires_config = True

    @classmethod
    def default_config(cls):
        raise EmbeddingError(f"Provider {cls.name or cls.__name__} requires an explicit JSON configuration")

    @classmethod
    def config_for_model(cls, model_id: str) -> dict | None:
        """The configuration selecting this provider for a legacy Bedrock model
        id (NEPTUNE_MEMORY_EMBEDDING_MODEL or a GraphVersion's stored model),
        or None when this provider does not serve that model id."""
        return None

    @classmethod
    def validate_config(cls, config: dict) -> None:
        """Provider-specific checks; raise EmbeddingError naming the field.
        Common fields (schema version, provider, dimensions) are already checked."""

    @classmethod
    def validate_runtime_env(cls, env: dict) -> dict:
        """Check this provider's runtime_env_keys present in ``env``; return them."""
        return {key: env[key] for key in cls.runtime_env_keys if env.get(key)}

    @classmethod
    def explain_failure(cls, config: dict, exc: BaseException, *, region=None, alternatives=()) -> str | None:
        """The fix for a failed embedding check, in one sentence, or None when
        this provider has nothing specific to say. ``alternatives`` names the
        other installed providers; ``region`` is the graph's Region."""
        return None

    @abstractmethod
    def __init__(self, config: dict, context: ProviderContext | None = None):
        """Set config and identity; do not connect to services during construction."""

    @abstractmethod
    def embed(self, text: str, *, purpose: str = "document") -> list[float]:
        """Return a vector in the same space for document and query inputs."""


class TitanProvider(EmbeddingProvider):
    model = DEFAULT_EMBEDDING_MODEL
    name = "titan"
    legacy_identities = frozenset({DEFAULT_EMBEDDING_MODEL})
    is_interactive_default = True
    requires_config = False
    _fields = ("schema_version", "provider", "model", "dimensions")

    @classmethod
    def default_config(cls):
        return {"schema_version": 1, "provider": cls.name, "model": cls.model,
                "dimensions": DIMENSIONS}

    @classmethod
    def config_for_model(cls, model_id):
        return cls.default_config() if model_id == cls.model else None

    @classmethod
    def explain_failure(cls, config, exc, *, region=None, alternatives=()):
        code, message = aws_error(exc)
        model = config.get("model", cls.model)
        where = region or "<region>"
        if code == "AccessDeniedException" and "bedrock:InvokeModel" in message:
            return (f"grant bedrock:InvokeModel on arn:aws:bedrock:{where}::foundation-model/{model} "
                    "to the identity setup uses, then run setup again")
        if code == "AccessDeniedException":
            return (f"enable access to {model} for this account in {where} in the Amazon Bedrock console "
                    "(Model access), then run setup again")
        if code in ("ValidationException", "ResourceNotFoundException"):
            others = " or ".join(alternatives) or "another provider"
            return (f"{model} is not offered in {where}: choose a provider that works there "
                    f"(--embedding-provider {others}), or create the graph in a Region that offers "
                    "the model. Bedrock always runs in the graph's Region")
        return None

    @classmethod
    def validate_config(cls, config):
        require_fields(cls.name, config, cls._fields)
        if config["model"] != cls.model:
            raise EmbeddingError(f"Provider {cls.name} requires model {cls.model}, got {config['model']!r}; "
                                 "select the matching provider configuration")

    def __init__(self, config, context=None):
        self.config = dict(config)
        self.identity = config["model"]  # Bedrock graphs are identified by model id.
        self.context = context or ProviderContext()

    def embed(self, text, *, purpose="document"):
        payload = {"inputText": text[:EMBED_INPUT_MAX_CHARS], "dimensions": DIMENSIONS}
        body = self._invoke(payload)
        if not isinstance(body, dict) or "embedding" not in body:
            raise EmbeddingError(f"{self.identity} returned an invalid embedding response "
                                 f"({type(body).__name__} without 'embedding')")
        return body["embedding"]

    def _invoke(self, payload):
        invoke = self.context.invoke_bedrock
        if invoke is None:
            # Standalone use (the configurator's --probe): the graph module's
            # client, retries, credential refresh and usage accounting.
            from neptune_memory.graph import _invoke_embedding_model as invoke
        return invoke(self.identity, payload)


class NovaProvider(TitanProvider):
    """Text embeddings through Nova's native request schema."""
    model = NOVA_MODEL
    name = "nova"
    # A graph stamped with this model id before embedding state was recorded
    # (bootstrap with NEPTUNE_MEMORY_EMBEDDING_MODEL) is a Nova graph.
    legacy_identities = frozenset({NOVA_MODEL})
    is_interactive_default = False

    def embed(self, text, *, purpose="document"):
        body = self._invoke({"taskType": "SINGLE_EMBEDDING", "singleEmbeddingParams": {
            "embeddingPurpose": "TEXT_RETRIEVAL" if purpose == "query" else "GENERIC_INDEX",
            "embeddingDimension": DIMENSIONS,
            "text": {"truncationMode": "NONE", "value": text[:EMBED_INPUT_MAX_CHARS]},
        }})
        vectors = body.get("embeddings") if isinstance(body, dict) else None
        if (not isinstance(vectors, list) or len(vectors) != 1 or not isinstance(vectors[0], dict)
                or vectors[0].get("embeddingType") != "TEXT" or "embedding" not in vectors[0]):
            raise EmbeddingError("Nova returned an invalid text embedding response")
        return vectors[0]["embedding"]


class OllamaProvider(EmbeddingProvider):
    """A pinned model served by a local Ollama runtime."""
    name = "ollama"
    config_schema_versions = (1, 2)
    runtime_env_keys = ("NEPTUNE_MEMORY_OLLAMA_URL", "NEPTUNE_MEMORY_OLLAMA_NUM_GPU",
                        "NEPTUNE_MEMORY_OLLAMA_TIMEOUT", "NEPTUNE_MEMORY_OLLAMA_ALLOW_DOCKER_HOST")

    @classmethod
    def validate_config(cls, config):
        from neptune_memory.local_embeddings import validate_local_config
        validate_local_config(config)

    @classmethod
    def validate_runtime_env(cls, env):
        from neptune_memory.local_embeddings import (
            DOCKER_HOST_ENV, check_endpoint, read_num_gpu, read_timeout)
        found = super().validate_runtime_env(env)
        docker = found.get(DOCKER_HOST_ENV)
        if docker is not None and docker != "1":
            raise EmbeddingError(f"{DOCKER_HOST_ENV} must be 1 when set, got {docker!r}")
        if "NEPTUNE_MEMORY_OLLAMA_URL" in found:
            check_endpoint(found["NEPTUNE_MEMORY_OLLAMA_URL"], allow_docker_host=docker == "1")
        if "NEPTUNE_MEMORY_OLLAMA_TIMEOUT" in found:
            read_timeout(found["NEPTUNE_MEMORY_OLLAMA_TIMEOUT"])
        read_num_gpu(found.get("NEPTUNE_MEMORY_OLLAMA_NUM_GPU"))
        return found

    @classmethod
    def explain_failure(cls, config, exc, *, region=None, alternatives=()):
        others = " or ".join(a for a in alternatives) or "a Bedrock provider"
        model, digest = config.get("model", "<model>"), config.get("model_digest", "<digest>")
        return (f"start Ollama and install the pinned model: `ollama pull {model}`, then check that "
                f"`ollama list` shows digest {digest[:12]} (the full digest is in the configuration); "
                f"or choose another provider (--embedding-provider {others})")

    def __init__(self, config, context=None):
        from neptune_memory.local_embeddings import LocalEmbedder
        self._embedder = LocalEmbedder(config)
        self.config = self._embedder.config
        self.identity = self._embedder.identity

    def embed(self, text, *, purpose="document"):
        return self._embedder.embed(text, purpose=purpose)


BUILTINS = {"titan": TitanProvider, "nova": NovaProvider, "ollama": OllamaProvider}


def is_builtin(cls) -> bool:
    """True only for the class registered under its own name in BUILTINS.

    A plugin (an installed entry point) is never built-in, even when it
    subclasses a built-in provider or copies its ``name``: its
    ``legacy_identities`` and ``config_for_model`` are ignored, so it can
    never claim a built-in model's vector space."""
    return isinstance(cls, type) and BUILTINS.get(getattr(cls, "name", "")) is cls


def legacy_identities(cls) -> frozenset:
    """The identities ``cls`` may adopt on an unrecorded graph (none for a plugin)."""
    return cls.legacy_identities if is_builtin(cls) else frozenset()

_lock = threading.Lock()
_factories = None
_providers: dict = {}


def clear_caches():
    """Forget discovered factories and cached provider instances (tests, reloads)."""
    global _factories
    with _lock:
        _factories = None
        _providers.clear()


def provider_factories():
    """Built-in classes plus installed entry points (not imported); memoised."""
    global _factories
    with _lock:
        if _factories is not None:
            return dict(_factories)
    factories = dict(BUILTINS)
    for entry in metadata.entry_points(group=ENTRY_POINT_GROUP):
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", entry.name):
            raise EmbeddingError(f"Embedding plugin has an invalid entry-point name: {entry.name!r}")
        if entry.name in factories:
            raise EmbeddingError(f"Duplicate embedding provider: {entry.name}")
        factories[entry.name] = entry
    with _lock:
        _factories = factories
    return dict(factories)


def provider_class(name):
    factory = provider_factories().get(name)
    if factory is None:
        raise EmbeddingError(f"Unknown embedding provider: {name!r}; installed: "
                             + ", ".join(sorted(provider_factories())))
    if isinstance(factory, metadata.EntryPoint):
        try:
            factory = factory.load()
        except Exception as exc:  # noqa: BLE001 - any plugin import failure is a configuration error
            raise EmbeddingError(f"Embedding plugin {name} ({factory.value}) failed to load: "
                                 f"{type(exc).__name__}: {exc}") from exc
    if (not isinstance(factory, type) or not issubclass(factory, EmbeddingProvider)
            or factory.contract_version != CONTRACT_VERSION):
        raise EmbeddingError(f"Provider {name} does not implement embedding contract v{CONTRACT_VERSION}")
    return factory


def _owners(classes) -> dict:
    owners = {}
    for cls in classes:
        for key in cls.runtime_env_keys:
            if key in owners and owners[key] is not cls:
                raise EmbeddingError(f"Embedding providers {owners[key].name} and {cls.name} both "
                                     f"declare the runtime setting {key}")
            owners[key] = cls
    return owners


def _configured_name(config_path) -> str | None:
    """The provider a configuration file names, or None if it cannot be read
    (a saved path checked before the file is copied, or a moved file)."""
    if not config_path:
        return None
    try:
        name = read_config(config_path).get("provider")
    except (EmbeddingError, AttributeError):
        return None
    return name if isinstance(name, str) and name else None


def runtime_env_owners(config_path=None) -> dict:
    """``{env key: provider class}`` for the built-in providers, plus the
    provider ``config_path`` selects when it is a plugin.

    Unselected plugins are never imported: launches pay nothing for them. A
    selected plugin that fails to load raises its load error. Two providers
    declaring one key is an error."""
    classes = list(BUILTINS.values())
    name = _configured_name(config_path)
    if name and name not in BUILTINS:
        classes.append(provider_class(name))
    return _owners(classes)


def persisted_env_keys(config_path=None) -> tuple:
    """Every embedding setting a harness or worker environment may carry for
    the configuration at ``config_path`` (None: the built-in providers)."""
    return (CONFIG_ENV, *sorted(runtime_env_owners(config_path)))


def validate_runtime_env(env: dict, config_path=None) -> dict:
    """Validate each provider runtime key in ``env`` with the provider owning it."""
    owners = runtime_env_owners(config_path)
    result = {}
    for cls in {owners[key] for key in env if key in owners}:
        result.update(cls.validate_runtime_env(env))
    return result


def create_provider(config, context=None):
    if not isinstance(config, dict):
        raise EmbeddingError("Embedding configuration must be a JSON object")
    name = config.get("provider")
    if not isinstance(name, str) or not name:
        raise EmbeddingError("Embedding configuration: provider must be a non-empty string")
    cls = provider_class(name)
    version = config.get("schema_version")
    if type(version) is not int or version not in cls.config_schema_versions:
        raise EmbeddingError(f"{name} embedding configuration: schema_version must be one of "
                             f"{list(cls.config_schema_versions)}, got {version!r}")
    dims = config.get("dimensions")
    if type(dims) is not int or dims != DIMENSIONS:
        raise EmbeddingError(f"{name} embedding configuration: dimensions must be {DIMENSIONS}, got {dims!r}")
    builtin = is_builtin(cls)
    call = _call if builtin else _plugin_call
    call(name, "validate its configuration", cls.validate_config, config)
    provider = call(name, "construct", cls, config, context=context)
    identity = call(name, "report its identity", getattr, provider, "identity", None)
    dimensions = call(name, "report its dimensions", getattr, provider, "dimensions", None)
    if builtin:
        known = (isinstance(identity, str) and identity
                 and (identity in cls.legacy_identities or identity.startswith(name + ":")
                      or cls.config_for_model(identity) is not None))
    else:
        # A plugin's identity is always namespaced by its own provider name,
        # so it can never equal a built-in model's identity.
        known = isinstance(identity, str) and identity.startswith(name + ":") and len(identity) > len(name) + 1
    if type(dimensions) is not int or dimensions != DIMENSIONS or not known:
        raise EmbeddingError(f"Provider {name} returned an invalid dimension or identity contract "
                             f"(identity {identity!r}"
                             + ("" if builtin else f"; a plugin's identity must start with '{name}:'")
                             + ")")
    return provider


def _call(_name, _what, fn, *args, **kwargs):
    return fn(*args, **kwargs)


def _plugin_call(name, what, fn, *args, **kwargs):
    """Call plugin code; any failure other than EmbeddingError becomes one,
    as for a plugin that fails to load, so host callers that catch
    EmbeddingError report it instead of crashing."""
    try:
        return fn(*args, **kwargs)
    except EmbeddingError:
        raise
    except Exception as exc:  # noqa: BLE001 - plugin code may raise anything
        raise EmbeddingError(f"Embedding plugin {name} failed to {what}: "
                             f"{type(exc).__name__}: {exc}") from exc


def read_config(path):
    try:
        config = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise EmbeddingError(f"Cannot read embedding configuration JSON at {path}: {exc}") from exc
    return config


def legacy_config(model_id: str) -> dict:
    """The built-in configuration serving a legacy Bedrock model id."""
    for cls in BUILTINS.values():
        config = cls.config_for_model(model_id)
        if config is not None:
            return config
    supported = sorted(m for cls in BUILTINS.values() for m in
                       ([cls.default_config()["model"]] if not cls.requires_config else []))
    raise EmbeddingError(f"Unsupported embedding model {model_id!r}; supported model ids: "
                         f"{', '.join(supported)}. Other models need a provider configuration "
                         f"({CONFIG_ENV}).")


def configured_provider(context=None, legacy_model=None, config_path=None):
    """The selected provider, one instance per process for unchanged settings.

    ``NEPTUNE_MEMORY_EMBEDDING_CONFIG`` selects a provider configuration file;
    without it, ``legacy_model`` (the graph's stored model) or
    ``NEPTUNE_MEMORY_EMBEDDING_MODEL`` selects a built-in Bedrock provider.
    The cache key covers the file (path, modification time, size), the legacy
    model and the context. A cached instance is reused only while the
    provider's own ``runtime_env_keys`` have the values it was built with, so
    a changed provider setting builds a new instance and other settings do
    not."""
    # config_path: a selected configuration file; "" selects no file (the
    # built-in provider for the legacy model); None reads CONFIG_ENV.
    path = os.environ.get(CONFIG_ENV) if config_path is None else config_path
    if path:
        try:
            stat = os.stat(path)
            source = ("file", os.path.abspath(path), stat.st_mtime_ns, stat.st_size)
        except OSError as exc:
            raise EmbeddingError(f"Cannot read embedding configuration JSON at {path}: {exc}") from exc
    else:
        source = ("model", legacy_model or os.environ.get(LEGACY_MODEL_ENV) or DEFAULT_EMBEDDING_MODEL)
    key = (source, context)
    with _lock:
        cached = _providers.get(key)
    if cached is not None and cached[1] == _runtime_snapshot(type(cached[0])):
        return cached[0]
    config = read_config(path) if path else legacy_config(source[1])
    provider = create_provider(config, context)
    with _lock:
        if len(_providers) > 16:
            _providers.clear()
        _providers[key] = (provider, _runtime_snapshot(type(provider)))
    return provider


def _runtime_snapshot(cls) -> tuple:
    """The values of the provider class's own runtime settings in this process."""
    return tuple((k, os.environ.get(k)) for k in cls.runtime_env_keys)


def embed(provider, text, *, purpose="document"):
    if not isinstance(text, str) or not text.strip():
        raise EmbeddingError("Embedding input must be non-empty text")
    if purpose not in PURPOSES:
        raise EmbeddingError(f"Embedding purpose must be document or query, got {purpose!r}")
    if is_builtin(type(provider)):
        vector = provider.embed(text, purpose=purpose)
    else:
        # create_provider checked that a plugin's identity is "<name>:...".
        name = str(getattr(provider, "identity", "")).split(":", 1)[0]
        vector = _plugin_call(name, "embed", provider.embed, text, purpose=purpose)
    return validate_vector(vector, provider.dimensions)


def require_graph_identity(provider, rows):
    """Refuse to embed unless the graph records this provider's vector space.

    A GraphVersion with neither a model nor a state predates recorded
    embedding identity and was written by the original default model; a
    provider may adopt it only when that identity is one of its
    ``legacy_identities``."""
    if len(rows) != 1:
        raise EmbeddingError(f"Expected one GraphVersion for embedding identity, found {len(rows)}")
    model, state = rows[0].get("model"), rows[0].get("state")
    legacy = legacy_identities(type(provider))
    if model is None and state is None and DEFAULT_EMBEDDING_MODEL in legacy \
            and provider.identity == DEFAULT_EMBEDDING_MODEL:
        return
    if model != provider.identity:
        raise EmbeddingError(f"Embedding provider does not match the graph: the graph's vectors are "
                             f"{model or DEFAULT_EMBEDDING_MODEL + ' (unrecorded)'}, the provider is "
                             f"{provider.identity}. Use the graph's shared configuration; changing "
                             "a graph's vector space needs a re-embedding migration, which does not ship yet.")
    if state != "ready" and not (state is None and provider.identity in legacy):
        raise EmbeddingError(f"Graph embedding state is {state!r}, not 'ready'; embeddings are disabled")
