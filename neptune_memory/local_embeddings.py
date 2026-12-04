# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Pinned local embeddings. No cloud fallback and no automatic model downloads.

Endpoint and CPU/GPU placement are machine-local. The canonical configuration
identity is shared in GraphVersion so different writers cannot mix spaces.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request


from neptune_memory.embedding_providers import EmbeddingError


class LocalEmbeddingError(EmbeddingError):
    pass


def validate_vector(vector, dimensions):
    if not isinstance(vector, list) or len(vector) != dimensions:
        raise LocalEmbeddingError(f"Expected exactly {dimensions} embedding dimensions")
    if any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) for x in vector):
        raise LocalEmbeddingError("Embedding contains a non-finite or non-numeric value")
    norm = math.sqrt(sum(x*x for x in vector))
    if not math.isfinite(norm) or norm <= 0:
        raise LocalEmbeddingError("Embedding has zero or invalid norm")
    return [x / norm for x in vector]


class LocalEmbedder:
    def __init__(self, config, endpoint=None, num_gpu=None):
        self.config = dict(config)
        required = {"schema_version", "provider", "model", "model_digest", "dimensions", "context_length",
                    "max_utf8_bytes", "query_instruction", "normalization", "ollama_version"}
        if set(config) != required or type(config['schema_version']) is not int or config['schema_version'] not in (1, 2) or config['provider'] != 'ollama':
            raise LocalEmbeddingError("Unsupported local embedding configuration")
        if (type(config['dimensions']) is not int or config['dimensions'] != 1024
                or type(config['context_length']) is not int or not 1 <= config['context_length'] <= 32768
                or type(config['max_utf8_bytes']) is not int or not 1 <= config['max_utf8_bytes'] <= 8000
                or config['normalization'] != 'l2'
                or not isinstance(config['query_instruction'], str)
                or len(config['query_instruction'].encode('utf-8')) + 20 >= config['max_utf8_bytes']):
            raise LocalEmbeddingError("Unsupported dimension/context/preprocessing contract")
        if config['schema_version'] == 1 and (config['context_length'] != 8192 or config['max_utf8_bytes'] != 8000):
            raise LocalEmbeddingError("Legacy Qwen configuration requires its original preprocessing contract")
        if any(not isinstance(config[key], str) or not config[key].strip() for key in ('model', 'ollama_version')):
            raise LocalEmbeddingError("Model and Ollama version must be pinned")
        if not isinstance(config['model_digest'], str) or len(config['model_digest']) != 64 or any(c not in '0123456789abcdef' for c in config['model_digest']):
            raise LocalEmbeddingError("Model digest must be a complete lowercase SHA256")
        canonical = json.dumps(config, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
        namespace = 'ollama:qwen3-embedding-0.6b:' if config['schema_version'] == 1 else 'ollama:'
        self.identity = namespace + hashlib.sha256(canonical.encode()).hexdigest()
        self.endpoint = (endpoint or os.environ.get('NEPTUNE_MEMORY_OLLAMA_URL', 'http://127.0.0.1:11434')).rstrip('/')
        url = urllib.parse.urlsplit(self.endpoint)
        if (url.scheme != 'http' or url.hostname not in {'localhost', '127.0.0.1', '::1', 'host.docker.internal'}
                or url.username or url.password or url.path or url.query or url.fragment):
            raise LocalEmbeddingError("Local embedding endpoint must be loopback or host.docker.internal, with no credentials or path")
        self.num_gpu = num_gpu
        if self.num_gpu is None and os.environ.get('NEPTUNE_MEMORY_OLLAMA_NUM_GPU') is not None:
            self.num_gpu = int(os.environ['NEPTUNE_MEMORY_OLLAMA_NUM_GPU'])
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @classmethod
    def from_environment(cls):
        path = os.environ.get('NEPTUNE_MEMORY_EMBEDDING_CONFIG')
        if not path:
            return None
        return cls(json.loads(Path(path).read_text(encoding='utf-8')))

    def _request(self, path, payload=None):
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode('utf-8')
        req = urllib.request.Request(self.endpoint+path, data=data, headers={'Content-Type': 'application/json'})
        try:
            with self.opener.open(req, timeout=120) as response:
                raw = response.read(4*1024*1024+1)
            if len(raw) > 4*1024*1024:
                raise LocalEmbeddingError("Ollama response exceeded the size limit")
            result = json.loads(raw)
        except urllib.error.HTTPError as exc:
            # Do not echo the request text or arbitrary service response bodies.
            raise LocalEmbeddingError(f"Ollama returned HTTP {exc.code}; check the model and input limits") from exc
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise LocalEmbeddingError("Local Ollama unavailable or returned invalid JSON; start Ollama and run local-embedding doctor") from exc
        if not isinstance(result, dict) or result.get('error'):
            raise LocalEmbeddingError("Ollama returned an invalid response")
        return result

    def verify_model(self):
        version = self._request('/api/version').get('version')
        if version != self.config['ollama_version']:
            raise LocalEmbeddingError(f"Ollama version mismatch: expected {self.config['ollama_version']}, got {version}; validate a coordinated runtime upgrade first")
        entries = self._request('/api/tags').get('models', [])
        model = next((m for m in entries if m.get('name') == self.config['model']), None)
        if model is None or model.get('digest') != self.config['model_digest']:
            raise LocalEmbeddingError("Pinned model missing or digest mismatch; install the configured artifact before writing vectors")
        return {'identity': self.identity, 'model': self.config['model'], 'digest': model['digest'], 'ollama_version': version}

    def prepare(self, text, purpose='document'):
        if not isinstance(text, str) or not text.strip():
            raise LocalEmbeddingError("Embedding input must be non-empty text")
        if purpose not in {'document', 'query'}:
            raise LocalEmbeddingError("Embedding purpose must be document or query")
        instructed = self.config['schema_version'] == 1 or self.config['query_instruction']
        prefix = f"Instruct: {self.config['query_instruction']}\nQuery: " if purpose == 'query' and instructed else ''
        # Fixed byte bound avoids token overflow even for non-Latin text. UTF-8
        # is cut only at a complete code point. The prefix is inside the bound.
        return (prefix+text).encode('utf-8')[:self.config['max_utf8_bytes']].decode('utf-8', errors='ignore')

    def embed(self, text, purpose='document'):
        return self.embed_many([text], purpose)[0]

    def embed_many(self, texts, purpose='document'):
        if not texts or len(texts) > 32:
            raise LocalEmbeddingError("Embedding batches must contain 1 to 32 inputs")
        prepared = [self.prepare(text, purpose) for text in texts]
        # Verify every request, including after a model tag is changed locally.
        self.verify_model()
        options = {'num_ctx': self.config['context_length']}
        if self.num_gpu is not None:
            options['num_gpu'] = self.num_gpu
        result = self._request('/api/embed', {'model': self.config['model'], 'input': prepared,
            'dimensions': self.config['dimensions'], 'truncate': False, 'keep_alive': '10m', 'options': options})
        vectors = result.get('embeddings')
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            raise LocalEmbeddingError("Ollama returned the wrong number of embeddings")
        # Recheck the manifest after inference to catch a concurrent tag change.
        self.verify_model()
        return [validate_vector(vector, self.config['dimensions']) for vector in vectors]
