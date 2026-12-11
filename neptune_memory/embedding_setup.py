# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Install-time provider selection. Configuration contains no credentials."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import stat
import sys

from neptune_memory.embedding_providers import (
    CONFIG_ENV, LEGACY_MODEL_ENV, EmbeddingError, ProviderContext, aws_error, create_provider, embed,
    legacy_config, provider_class, provider_factories, read_config, require_graph_identity,
)
from neptune_memory.vocab import DEFAULT_EMBEDDING_MODEL

#: Where bin/setup keeps a workspace's selected configuration. bin/setup adds
#: it to the global gitignore, as it does the state folder, so a clone never
#: brings another checkout's selection with it.
WORKSPACE_CONFIG = ".neptune-memory-embedding.json"
#: The text the embedding check embeds.
CHECK_TEXT = "NeptuneMemory embedding check"


def default_provider_name() -> str:
    """The provider an interactive or unattended selection starts from."""
    factories = provider_factories()
    for name in sorted(factories):
        if not hasattr(factories[name], "load") and getattr(factories[name], "is_interactive_default", False):
            return name
    raise EmbeddingError("No default embedding provider is registered")


def select_config(provider=None, config_path=None, *, interactive=False):
    if interactive:
        choices = sorted(provider_factories())
        default = default_provider_name()
        print("Embedding providers: " + ", ".join(choices))
        provider = input(f"Provider [{default}]: ").strip() or default
        if provider_class(provider).requires_config and not config_path:
            config_path = input("Path to shared provider JSON configuration: ").strip()
    if config_path:
        config = read_config(config_path)
        selected = create_provider(config)
        if provider and config["provider"] != provider:
            raise EmbeddingError(f"Selected provider {provider} differs from the configuration file "
                                 f"({config['provider']})")
    else:
        config = provider_class(provider or default_provider_name()).default_config()
        selected = create_provider(config)
    return selected.config


def _is_regular_file(path: Path) -> bool:
    """True for a regular file, False when nothing is there. A symbolic link
    (dangling or not) or any other kind of entry is refused: a link would make
    a read or a write land outside the folder."""
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return False
    if stat.S_ISREG(mode):
        return True
    kind = "a symbolic link" if stat.S_ISLNK(mode) else "not a regular file"
    raise EmbeddingError(f"{path} is {kind}; setup reads and writes embedding configurations only as "
                         "regular files. Remove it and run setup again.")


def write_config(path, config):
    """Never replace another embedding space as a side effect of installation.

    The file is created with O_CREAT | O_EXCL | O_NOFOLLOW and the path is not
    resolved first, so an existing link at that path (even a dangling one) is
    refused instead of followed."""
    provider = create_provider(config)
    path = Path(os.path.abspath(Path(path).expanduser()))
    if _is_regular_file(path):
        existing = create_provider(read_config(path))
        if existing.identity != provider.identity:
            raise EmbeddingError(f"Existing configuration {path} selects another vector space "
                                 f"({existing.identity}, not {provider.identity}); a re-embedding "
                                 "migration is required before replacing it")
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(config, indent=2, allow_nan=False) + "\n"
    # Exclusive creation prevents two installers overwriting different choices.
    try:
        # O_NOFOLLOW does not exist on Windows; _is_regular_file above still
        # refused a link there.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    except FileExistsError:
        _is_regular_file(path)  # a link created meanwhile is refused by name
        raise EmbeddingError(f"{path} was created by another setup while this one ran; run setup again") from None
    except OSError as exc:
        raise EmbeddingError(f"Cannot create embedding configuration {path}: {exc}") from exc
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(text)
    return path


def workspace_config(target) -> Path | None:
    """The workspace's saved configuration, if setup selected one (a link at
    that path is refused, not followed)."""
    path = Path(target).resolve() / WORKSPACE_CONFIG
    return path if _is_regular_file(path) else None


def install_config(target, provider=None, config_path=None, *, interactive=False, verify=None):
    """Save the selection for ``target``; return its path, or None for the default.

    Only an explicit selection (``provider``, ``config_path`` or interactive)
    writes a configuration. A reinstall keeps the workspace's saved file. A
    configuration exported in the shell is never adopted silently: it may
    belong to another graph.

    ``verify(provider, adopting=...)`` runs on a selected or saved
    configuration before anything is written (bin/setup checks the graph's
    recorded identity and makes one test embedding there), so a provider the
    graph refuses or that cannot embed leaves no workspace file behind to
    block the next attempt. ``adopting`` is True for a saved file nobody
    selected in this run: verify must refuse it when it cannot check it
    against the graph."""
    destination = Path(target).resolve() / WORKSPACE_CONFIG
    saved = _is_regular_file(destination)
    if not config_path and not provider and not interactive:
        # No selection: the saved file if any (checked), else the default,
        # which bootstrap resolves against the graph's recorded model itself.
        if verify and saved:
            verify(create_provider(read_config(destination)), adopting=True)
        return destination if saved else None
    config = select_config(provider, config_path, interactive=interactive)
    if verify:
        verify(create_provider(config), adopting=False)
    if saved:
        existing = create_provider(read_config(destination))
        if existing.identity != create_provider(config).identity:
            raise EmbeddingError(f"{destination} selects {existing.identity}, not the requested "
                                 f"{create_provider(config).identity}. If no graph has used it yet, "
                                 "remove the file and run setup again.")
    return write_config(destination, config)


def runtime_environment(config_path=None):
    """Non-secret settings a harness must pass to the MCP server and hooks.

    ``config_path`` is the selected configuration (None for the default
    provider, which needs nothing). The provider's machine-local runtime keys
    are taken from this shell and validated by the provider."""
    if not config_path:
        return {}
    path = str(Path(config_path).expanduser().resolve())
    # Validate now so a typo cannot become an unexplained MCP startup failure.
    config = read_config(path)
    create_provider(config)
    cls = provider_class(config["provider"])
    local = {key: os.environ[key] for key in cls.runtime_env_keys if os.environ.get(key)}
    return {CONFIG_ENV: path, **cls.validate_runtime_env(local)}


def bedrock_context(region, profile=None) -> ProviderContext:
    """A context whose Bedrock calls go to ``region`` (the graph's Region) with
    ``profile``, for the embedding check. Standard-mode retries cover
    throttling only, so an access error is reported at once."""
    import boto3
    from botocore.config import Config
    client = boto3.Session(profile_name=profile or None, region_name=region).client(
        "bedrock-runtime", config=Config(retries={"total_max_attempts": 2, "mode": "standard"},
                                         read_timeout=60))

    def invoke(model_id, payload):
        resp = client.invoke_model(modelId=model_id, contentType="application/json",
                                   accept="application/json", body=json.dumps(payload))
        stream = resp["body"]
        try:
            return json.loads(stream.read())
        finally:
            stream.close()
    return ProviderContext(invoke_bedrock=invoke)


def _error_text(exc) -> str:
    """The provider's or AWS's own message, one line, bounded."""
    code, message = aws_error(exc)
    if code:
        return " ".join(f"{code}: {message}".split())[:400]
    return " ".join(f"{type(exc).__name__}: {exc}".split())[:400]


def check_embedding(provider, *, region=None, graph_identity=None) -> list:
    """Embed CHECK_TEXT once with ``provider`` and check for a vector of the
    contract's dimensions; return it. On failure raise EmbeddingError naming
    the provider, the model, the error and the fix.

    ``graph_identity`` is the identity of the vectors an existing graph
    already holds (None for a new graph): its provider cannot be changed, so
    the fixes are restoring access to it or moving to a new graph."""
    try:
        return embed(provider, CHECK_TEXT, purpose="document")
    except Exception as exc:  # noqa: BLE001 - every failure gets the same explanation
        raise EmbeddingError(explain_check_failure(provider, exc, region=region,
                                                   graph_identity=graph_identity)) from exc


def explain_check_failure(provider, exc, *, region=None, graph_identity=None) -> str:
    config = getattr(provider, "config", {}) or {}
    name = config.get("provider", type(provider).__name__)
    others = sorted(n for n in provider_factories() if n != name)
    hint = type(provider).explain_failure(config, exc, region=region, alternatives=others)
    what = f"provider {name}" + (f", model {config['model']}" if config.get("model") else "")
    text = f"The embedding check failed ({what}, Region {region or '?'}): {_error_text(exc)}."
    if graph_identity:
        text += (f" This graph's vectors were made with {graph_identity}, and a graph's embedding provider "
                 "is fixed: no re-embedding migration ships yet. Restore access to that model"
                 + (f" ({hint})" if hint else "")
                 + ", or create a new graph with a provider that works and move the data over "
                 "(docs/embedding-providers.md).")
    elif hint:
        text += f" Fix: {hint}."
    return text


def check(provider_name=None, config_path=None, *, region=None, profile=None, read_graph=True) -> dict:
    """The selected configuration (``provider_name``/``config_path``), else this
    environment's (NEPTUNE_MEMORY_EMBEDDING_CONFIG, else the graph's recorded
    model), checked against the graph's recorded identity and with one test
    embedding. Returns a report; raises EmbeddingError with the fix."""
    if not region:
        # Bedrock runs in the graph's region: graph.py's own rule
        # (NEPTUNE_GRAPH_REGION, then AWS_DEFAULT_REGION, then us-east-1).
        from neptune_memory.graph import _aws_region
        region = _aws_region()
    profile = profile if profile is not None else os.environ.get("NEPTUNE_MEMORY_AWS_PROFILE")
    rows = None
    if read_graph and os.environ.get("NEPTUNE_GRAPH_ID"):
        from neptune_memory import graph
        rows = graph._graph_embedding_identity()
    stored = rows[0].get("model") if rows and len(rows) == 1 else None
    if provider_name or config_path:
        config = select_config(provider_name, config_path)
    elif os.environ.get(CONFIG_ENV):
        config = read_config(os.environ[CONFIG_ENV])
    else:
        config = legacy_config(stored or os.environ.get(LEGACY_MODEL_ENV) or DEFAULT_EMBEDDING_MODEL)
    provider = create_provider(config, bedrock_context(region, profile))
    if rows:
        require_graph_identity(provider, rows)
    existing = (stored or DEFAULT_EMBEDDING_MODEL) if rows else None
    check_embedding(provider, region=region, graph_identity=existing)
    return {"ok": True, "provider": config.get("provider"), "identity": provider.identity,
            "graph_identity": stored if rows else None, "region": region}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="List built-in and installed providers")
    parser.add_argument("--provider", help="A provider name from --list")
    parser.add_argument("--config", help="Shared JSON configuration (required by providers without a default)")
    parser.add_argument("--output", help="Configuration destination; defaults to embedding-config.json")
    parser.add_argument("--probe", action="store_true", help="Test document and query inference before saving")
    parser.add_argument("--check", action="store_true",
                        help="Check the selected (or this environment's) provider against the graph "
                             "(NEPTUNE_GRAPH_ID) and embed one short text; write nothing")
    parser.add_argument("--region", help="Bedrock Region for --check (default: the graph's, "
                                         "NEPTUNE_GRAPH_REGION, then AWS_DEFAULT_REGION, then us-east-1)")
    parser.add_argument("--json", action="store_true", help="With --check, answer in JSON")
    args = parser.parse_args(argv)
    if args.check:
        try:
            report = check(args.provider, args.config, region=args.region)
        except Exception as exc:  # noqa: BLE001 - the report names the failure
            report = {"ok": False, "error": str(exc) if isinstance(exc, EmbeddingError)
                      else f"{type(exc).__name__}: {exc}"}
        if args.json:
            print(json.dumps(report))
        else:
            print(f"Embedding check passed: {report['identity']}" if report["ok"]
                  else f"Embedding check failed: {report['error']}")
        return 0 if report["ok"] else 1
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
