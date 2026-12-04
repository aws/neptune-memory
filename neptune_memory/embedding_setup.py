# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Install-time provider selection. Configuration contains no credentials."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from neptune_memory.embedding_providers import (
    CONFIG_ENV, EmbeddingError, create_provider, embed, provider_class,
    provider_factories, read_config,
)


def select_config(provider=None, config_path=None, *, interactive=False):
    if interactive:
        choices = sorted(provider_factories())
        print("Embedding providers: " + ", ".join(choices))
        provider = input("Provider [titan]: ").strip() or "titan"
        if provider not in {"titan", "nova"} and not config_path:
            config_path = input("Path to shared provider JSON configuration: ").strip()
    if config_path:
        config = read_config(config_path)
        selected = create_provider(config)
        if provider and config["provider"] != provider:
            raise EmbeddingError("Selected provider differs from the configuration file")
    else:
        config = provider_class(provider or "titan").default_config()
        selected = create_provider(config)
    return selected.config


def write_config(path, config):
    """Never replace another embedding space as a side effect of installation."""
    provider = create_provider(config)
    path = Path(path).expanduser().resolve()
    if path.exists():
        existing = create_provider(read_config(path))
        if existing.identity != provider.identity:
            raise EmbeddingError("Existing configuration selects another vector space; coordinate a migration before replacing it")
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation prevents two installers overwriting different choices.
    with path.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(config, indent=2, allow_nan=False) + "\n")
    return path


def install_config(target, provider=None, config_path=None, *, interactive=False):
    destination = Path(target).resolve() / ".neptune-memory-embedding.json"
    source = config_path or os.environ.get(CONFIG_ENV)
    if not source and not provider and not interactive and destination.exists():
        source = str(destination)
    if not source and not provider and not interactive:
        return None  # Existing unattended installs retain the Titan default.
    config = select_config(provider, source, interactive=interactive)
    path = write_config(destination, config)
    os.environ[CONFIG_ENV] = str(path)
    return path


def runtime_environment():
    """Only non-secret runtime settings are persisted in harness configuration."""
    result = {}
    if os.environ.get(CONFIG_ENV):
        # Validate now so a typo cannot become an unexplained MCP startup failure.
        create_provider(read_config(os.environ[CONFIG_ENV]))
        result[CONFIG_ENV] = str(Path(os.environ[CONFIG_ENV]).expanduser().resolve())
        for key in ("NEPTUNE_MEMORY_OLLAMA_URL", "NEPTUNE_MEMORY_OLLAMA_NUM_GPU"):
            if os.environ.get(key):
                result[key] = os.environ[key]
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="List built-in and installed providers")
    parser.add_argument("--provider", help="titan, nova, ollama, or an installed provider name")
    parser.add_argument("--config", help="Shared JSON configuration (required for Ollama and custom models)")
    parser.add_argument("--output", help="Configuration destination; defaults to embedding-config.json")
    parser.add_argument("--probe", action="store_true", help="Test document and query inference before saving")
    args = parser.parse_args(argv)
    try:
        if args.list:
            print("\n".join(sorted(provider_factories())))
            return 0
        interactive = not args.provider and not args.config and sys.stdin.isatty()
        config = select_config(args.provider, args.config, interactive=interactive)
        provider = create_provider(config)
        if args.probe:
            for purpose in ("document", "query"):
                embed(provider, "Persistent agent memory", purpose=purpose)
        path = write_config(args.output or "embedding-config.json", config)
        print(f"Provider: {config['provider']}\nIdentity: {provider.identity}\n{CONFIG_ENV}={path}")
        return 0
    except (EmbeddingError, ValueError, OSError) as exc:
        parser.exit(2, f"Embedding setup failed: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
