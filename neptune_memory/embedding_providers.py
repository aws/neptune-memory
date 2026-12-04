# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Embedding provider contract and registry, independent of edition plugins.

Installed packages register factories in ``neptune_memory.embedding_providers``.
A factory is an EmbeddingProvider subclass accepting (config, context=None).
Only the selected factory is imported. Installing a plugin trusts its Python code.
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
from typing import Callable

from neptune_memory.vocab import DEFAULT_EMBEDDING_MODEL, EMBED_INPUT_MAX_CHARS

ENTRY_POINT_GROUP = "neptune_memory.embedding_providers"
CONTRACT_VERSION = 1
DIMENSIONS = 1024
CONFIG_ENV = "NEPTUNE_MEMORY_EMBEDDING_CONFIG"
NOVA_MODEL = "amazon.nova-2-multimodal-embeddings-v1:0"


class EmbeddingError(RuntimeError):
    """Configuration, compatibility or inference failed; no fallback is safe."""


@dataclass(frozen=True)
class ProviderContext:
    # Host-owned invocation retains credential refresh and usage accounting.
    # Plugins need not use AWS. This callable returns the decoded JSON response.
    invoke_bedrock: Callable[[str, dict], dict] | None = None


class EmbeddingProvider(ABC):
    contract_version = CONTRACT_VERSION
    dimensions = DIMENSIONS

    @classmethod
    def default_config(cls):
        raise EmbeddingError("This provider requires an explicit JSON configuration")

    @abstractmethod
    def __init__(self, config: dict, context: ProviderContext | None = None):
        """Set config and identity; do not connect to services during construction."""

    @abstractmethod
    def embed(self, text: str, *, purpose: str = "document") -> list[float]:
        """Return a vector in the same space for document and query inputs."""


def config_identity(provider: str, config: dict) -> str:
    """Include every vector-affecting setting; exclude machine endpoint/secrets."""
    canonical = json.dumps(config, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                           allow_nan=False)
    return provider + ":" + hashlib.sha256(canonical.encode()).hexdigest()


def validate_vector(vector, dimensions=DIMENSIONS):
    if not isinstance(vector, list) or len(vector) != dimensions:
        raise EmbeddingError(f"Expected exactly {dimensions} embedding dimensions")
    if any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x)
           for x in vector):
        raise EmbeddingError("Embedding contains a non-finite or non-numeric value")
    norm = math.hypot(*vector)
    if not math.isfinite(norm) or norm <= 0:
        raise EmbeddingError("Embedding has zero or invalid norm")
    return vector  # Validation must not silently change a provider's vector space.


class TitanProvider(EmbeddingProvider):
    model = DEFAULT_EMBEDDING_MODEL
    name = "titan"
    @classmethod
    def default_config(cls):
        return {"schema_version": 1, "provider": cls.name, "model": cls.model,
                "dimensions": DIMENSIONS}

    def __init__(self, config, context=None):
        if set(config) != {"schema_version", "provider", "model", "dimensions"}:
            raise EmbeddingError(f"Unsupported {self.name} configuration fields")
        if config["model"] != self.model:
            raise EmbeddingError(f"Provider {self.name} requires model {self.model}; select the matching provider configuration")
        self.config = dict(config)
        self.identity = config["model"]  # Preserve existing Titan graph identity.
        self.context = context or ProviderContext()
        self._client = None

    def embed(self, text, *, purpose="document"):
        payload = {"inputText": text[:EMBED_INPUT_MAX_CHARS], "dimensions": DIMENSIONS}
        return self._invoke(payload)["embedding"]

    def _invoke(self, payload):
        if self.context.invoke_bedrock:
            body = self.context.invoke_bedrock(self.identity, payload)
        else:
            if self._client is None:
                import boto3
                from botocore.config import Config
                self._client = boto3.Session(
                    profile_name=os.environ.get("NEPTUNE_MEMORY_AWS_PROFILE") or None,
                    region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
                ).client("bedrock-runtime", config=Config(
                    connect_timeout=2, read_timeout=30,
                    retries={"mode": "standard", "total_max_attempts": 3}))
            response = self._client.invoke_model(modelId=self.identity,
                contentType="application/json", accept="application/json", body=json.dumps(payload))
            stream = response["body"]
            try:
                body = json.loads(stream.read())
            finally:
                stream.close()
        return body


class NovaProvider(TitanProvider):
    """Text embeddings through Nova's native request schema."""
    model = NOVA_MODEL
    name = "nova"

    def embed(self, text, *, purpose="document"):
        body = self._invoke({"taskType": "SINGLE_EMBEDDING", "singleEmbeddingParams": {
            "embeddingPurpose": "TEXT_RETRIEVAL" if purpose == "query" else "GENERIC_INDEX",
            "embeddingDimension": DIMENSIONS,
            "text": {"truncationMode": "NONE", "value": text[:EMBED_INPUT_MAX_CHARS]},
        }})
        vectors = body.get("embeddings")
        if not isinstance(vectors, list) or len(vectors) != 1 or vectors[0].get("embeddingType") != "TEXT":
            raise EmbeddingError("Nova returned an invalid text embedding response")
        return vectors[0]["embedding"]


class OllamaProvider(EmbeddingProvider):
    def __init__(self, config, context=None):
        from neptune_memory.local_embeddings import LocalEmbedder
        self._embedder = LocalEmbedder(config)
        self.config = self._embedder.config
        self.identity = self._embedder.identity

    def embed(self, text, *, purpose="document"):
        return self._embedder.embed(text, purpose=purpose)


BUILTINS = {"titan": TitanProvider, "nova": NovaProvider, "ollama": OllamaProvider}


def provider_factories():
    factories = dict(BUILTINS)
    for entry in metadata.entry_points(group=ENTRY_POINT_GROUP):
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", entry.name):
            raise EmbeddingError("Embedding plugin has an invalid entry-point name")
        if entry.name in factories:
            raise EmbeddingError(f"Duplicate embedding provider: {entry.name}")
        factories[entry.name] = entry
    return factories


def provider_class(name):
    factory = provider_factories().get(name)
    if factory is None:
        raise EmbeddingError(f"Unknown embedding provider: {name}")
    if isinstance(factory, metadata.EntryPoint):
        factory = factory.load()
    if (not isinstance(factory, type) or not issubclass(factory, EmbeddingProvider)
            or factory.contract_version != CONTRACT_VERSION):
        raise EmbeddingError(f"Provider {name} does not implement embedding contract v{CONTRACT_VERSION}")
    return factory


def create_provider(config, context=None):
    if (not isinstance(config, dict) or type(config.get("schema_version")) is not int
            or config["schema_version"] not in (1, 2)
            or not isinstance(config.get("provider"), str)
            or type(config.get("dimensions")) is not int or config["dimensions"] != DIMENSIONS):
        raise EmbeddingError("Provider configuration requires a schema version, provider and 1024 dimensions")
    if config["provider"] != "ollama" and config["schema_version"] != 1:
        raise EmbeddingError("Unsupported provider configuration schema")
    provider = provider_class(config["provider"])(config, context=context)
    if (type(provider.dimensions) is not int or provider.dimensions != DIMENSIONS
            or not isinstance(provider.identity, str) or not provider.identity
            or (config["provider"] not in {"titan", "nova"} and not provider.identity.startswith(config["provider"] + ":"))):
        raise EmbeddingError("Provider returned an invalid dimension or identity contract")
    return provider


def read_config(path):
    try:
        config = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise EmbeddingError("Cannot read embedding configuration JSON") from exc
    return config


def configured_provider(context=None, legacy_model=None):
    path = os.environ.get(CONFIG_ENV)
    if path:
        return create_provider(read_config(path), context)
    model = legacy_model or os.environ.get("NEPTUNE_MEMORY_EMBEDDING_MODEL") or DEFAULT_EMBEDDING_MODEL
    config = (NovaProvider if model == NOVA_MODEL else TitanProvider).default_config()
    config["model"] = model
    return create_provider(config, context)


def embed(provider, text, *, purpose="document"):
    if not isinstance(text, str) or not text.strip():
        raise EmbeddingError("Embedding input must be non-empty text")
    if purpose not in {"document", "query"}:
        raise EmbeddingError("Embedding purpose must be document or query")
    return validate_vector(provider.embed(text, purpose=purpose), provider.dimensions)


def require_graph_identity(provider, rows):
    if len(rows) != 1 or rows[0].get("model") != provider.identity:
        raise EmbeddingError("Embedding provider does not match the graph; use the shared configuration or coordinate a vector migration")
    state = rows[0].get("state")
    if state != "ready" and not (isinstance(provider, TitanProvider) and state is None):
        raise EmbeddingError("Graph embedding migration is incomplete; embeddings are disabled")
