# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Credential seam, public half (T34; R22a, R7d, design 5.4).

The public build resolves AWS credentials with the boto3 default chain and
nothing else: no edition plugin is loaded, no credential broker is called,
and every credential error and hint names the boto3 chain's own check. The
internal edition's half lives under edition/test, which also scans these
outputs and this file for internal tool names (the names are internal test
data, so this exported file carries none of them).

No network, no graph.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import logging
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from neptune_memory import edition, plugins  # noqa: E402
from neptune_memory import graph as g  # noqa: E402

#: A per-session credentials file, in a neutral shape: which directory marks a
#: sandbox session is the edition's data (EditionContext.credential_session).
#: The internal tests put their edition's real session path here (T266).
SBOX = "/home/user/.agent-session/abc-123/creds"
#: Variables a credential sandbox sets that the core reads. The internal
#: tests add the broker's own variables to this dict before reusing the
#: helpers below.
SANDBOX_ENV = {"AWS_SHARED_CREDENTIALS_FILE": SBOX,
               "NEPTUNE_MEMORY_AWS_ACCOUNT_ID": "123456789012",
               "NEPTUNE_MEMORY_AWS_ROLE": "MyGraphRole"}
#: Prefixes of the variables the fixtures clear for a hermetic environment.
CLEARED_ENV_PREFIXES = ("AWS_", "NEPTUNE_MEMORY_AWS_")


@pytest.fixture
def public_context(monkeypatch, tmp_path):
    """A fresh edition context for this process, loaded from the build
    constant, with every plugin entry point refused, and a hermetic AWS
    environment (no host config, credentials or broker)."""
    def no_plugins():
        raise AssertionError("the public build must not look up plugins")

    # The public path explicitly, not the tree's build constant: a test
    # image stamped amazon (build_edition=amazon) runs these tests too, and
    # the amazon edition is covered by amazon_without_companion below and by
    # the internal companion tests (review wave6-1a M3).
    monkeypatch.setattr(edition, "EDITION", "oss")
    monkeypatch.setattr(plugins, "_current", None)
    monkeypatch.setattr(plugins, "_discover_entry_points", no_plugins)
    for name in list(os.environ):
        if name.startswith(CLEARED_ENV_PREFIXES):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-aws-config"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("NM_STATE_DIR", str(tmp_path / "state"))
    yield
    g._client = g._graph_id = g._endpoint = None


@pytest.fixture
def no_network(monkeypatch):
    """Fail any urllib request; return the list of attempted requests."""
    import urllib.request

    attempts = []

    def urlopen(req, *a, **k):
        attempts.append(getattr(req, "full_url", req))
        raise AssertionError(f"public build made a request: {attempts[-1]}")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return attempts


def _fake_boto3(get_graph=None, sts_error=None):
    client = mock.Mock()
    client.get_graph.side_effect = get_graph or (
        lambda graphIdentifier: {"endpoint": "g.example.neptune-graph.amazonaws.com"})
    if sts_error is not None:
        client.get_caller_identity.side_effect = sts_error
    session = mock.Mock()
    session.client.return_value = client
    boto3 = mock.Mock()
    boto3.Session.return_value = session
    return boto3


def _public_outputs(monkeypatch, tmp_path, caplog):
    """Every credential text the public build can show, keyed by case."""
    out = {}
    out["hint, no profile"] = g._credential_hint()
    monkeypatch.setenv("NEPTUNE_MEMORY_AWS_PROFILE", "neptune-memory")
    out["hint, static profile"] = g._credential_hint()
    cfg = tmp_path / "cp-config"
    cfg.write_text("[profile neptune-memory]\n"
                   "credential_process = /opt/x/bin/fetch-creds print\n")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(cfg))
    out["hint, credential_process profile"] = g._credential_hint()

    # Startup check failing outside a sandbox: the RuntimeError text.
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-000000000000")
    boto3 = _fake_boto3(sts_error=Exception("Unable to locate credentials"))
    with mock.patch.dict(sys.modules, {"boto3": boto3}):
        with pytest.raises(RuntimeError) as exc:
            g._validate_credentials()
    out["startup error"] = str(exc.value)

    # With a sandbox's variables set: the public build has no credential
    # session file (T148), so the profile stays pinned and the startup check
    # fails as it does anywhere else.
    for name, value in SANDBOX_ENV.items():
        monkeypatch.setenv(name, value)
    out["hint, sandbox variables"] = g._credential_hint()
    with mock.patch.dict(sys.modules, {"boto3": boto3}):
        with pytest.raises(RuntimeError) as exc:
            g._validate_credentials()
    out["startup error, sandbox variables"] = str(exc.value)

    # A credential error while resolving the endpoint: the RuntimeError text.
    def cred_error(**kw):
        raise Exception("Unable to locate credentials")

    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    g._client = g._graph_id = g._endpoint = None
    with mock.patch.dict(sys.modules, {"boto3": _fake_boto3(get_graph=cred_error)}):
        with pytest.raises(RuntimeError) as exc:
            g._get_client()
    out["endpoint error"] = str(exc.value)
    return out


#: Public files that run the credential paths (T148). How an edition's
#: credentials arrive belongs to the edition: these name no session broker.
CREDENTIAL_PATH_FILES = ("neptune_memory/graph.py", "bin/strands-worker")


@pytest.mark.parametrize("rel", CREDENTIAL_PATH_FILES)
def test_public_credential_paths_name_no_session_broker(rel):
    """T148: the session-file detection, its directory name and the broker
    that fills it come from the edition (EditionContext.credential_session),
    so the public graph client and strands worker spell none of it. The
    internal half scans the same files for the internal tool names."""
    text = (ROOT / rel).read_text()
    for word in ("sandbox", "sbox"):
        hits = [f"{i}: {line.strip()}" for i, line in enumerate(text.splitlines(), 1)
                if word in line.lower()]
        assert not hits, f"{rel} names {word!r}:\n" + "\n".join(hits[:20])


#: The KiroCrew integration (wave 7 review L7). It runs inside the agent
#: sandbox and names it, so "sandbox" itself is fine there, but which file is
#: the sandbox's session file is the edition's data, as in graph.py: no public
#: file of the integration spells the session-file directory. Its skills are
#: internal (edition/PATHS) and absent from the export.
KIROCREW_ROOT = ROOT / "integrations" / "kirocrew"
KIROCREW_SKIPPED_DIRS = frozenset({"skills", "node_modules", "__pycache__"})


def _kirocrew_public_files():
    for dirpath, dirnames, filenames in os.walk(KIROCREW_ROOT):
        if Path(dirpath) == KIROCREW_ROOT:
            dirnames[:] = [d for d in dirnames if d not in KIROCREW_SKIPPED_DIRS]
        else:
            dirnames[:] = [d for d in dirnames if d not in ("node_modules", "__pycache__")]
        for name in filenames:
            yield Path(dirpath) / name


def test_kirocrew_integration_names_no_session_file():
    """T148 extended to integrations/kirocrew (wave 7 review L7): the app's
    sandbox probe asks the tree's edition (nmcore.edition), so neither its
    code nor its tests spell the session-file directory."""
    files = list(_kirocrew_public_files())
    assert any(p.name == "__init__.py" and p.parent.name == "nmcore" for p in files)
    hits = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        hits += [f"{path.relative_to(ROOT)}:{i}: {line.strip()[:120]}"
                 for i, line in enumerate(text.splitlines(), 1)
                 if "sbox" in line.lower()]
    assert not hits, "\n".join(hits[:20])


def test_public_build_has_no_credential_session(public_context, monkeypatch):
    """The public edition has no credential session file: a path that looks
    like one changes nothing (the configured profile is used, nothing is
    refreshed)."""
    ctx = plugins.edition_context()
    assert ctx.credential_session is None
    assert plugins.credential_session(ctx) == {}
    for name, value in SANDBOX_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("NEPTUNE_MEMORY_AWS_PROFILE", "nm-profile")
    assert g._credential_session_in_use() is False
    assert g._get_profile() == "nm-profile"
    assert g._refresh_edition_credentials() is False


def test_public_build_uses_boto3_default_chain_only(public_context,
                                                    no_network, monkeypatch):
    ctx = plugins.edition_context()
    assert type(ctx) is plugins.DefaultEditionContext
    assert ctx.credential_source() == "boto3-default-chain"

    # Even with the variables a sandbox sets, nothing is
    # vended: the public provider never obtains credentials itself, and it
    # has no credential session file (T148).
    for name, value in SANDBOX_ENV.items():
        monkeypatch.setenv(name, value)
    assert g._credential_session_in_use() is False
    assert g._refresh_edition_credentials() is False
    assert g._refresh_edition_credentials("graph access") is False
    with mock.patch.object(g, "_invalidate_clients") as inval:
        g._refresh_credentials_for_retry()
    inval.assert_called_once_with()

    # The graph client is a plain boto3 Session on the configured profile
    # (none here) and region: the default chain resolves the credentials.
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-000000000000")
    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
    boto3 = _fake_boto3()
    g._client = g._graph_id = g._endpoint = None
    with mock.patch.dict(sys.modules, {"boto3": boto3}):
        _, graph_id = g._get_client()
    assert graph_id == "g-000000000000"
    boto3.Session.assert_called_once_with(profile_name=None,
                                          region_name="us-east-1")
    assert no_network == []


def test_public_build_credential_output_is_the_boto3_chain_check(
        public_context, no_network, monkeypatch, tmp_path, caplog):
    outputs = _public_outputs(monkeypatch, tmp_path, caplog)
    for case, text in outputs.items():
        assert text, case
    # Every hint is the boto3 chain's own check, on the profile in use. The
    # internal tests scan these same outputs for internal tool names.
    assert outputs["hint, no profile"] == "aws sts get-caller-identity"
    assert outputs["hint, static profile"] == \
        "aws sts get-caller-identity --profile neptune-memory"
    assert outputs["hint, credential_process profile"] == \
        "aws sts get-caller-identity --profile neptune-memory"
    assert outputs["hint, sandbox variables"] == \
        "aws sts get-caller-identity --profile neptune-memory"
    assert "aws sts get-caller-identity" in outputs["startup error"]
    assert "aws sts get-caller-identity --profile neptune-memory" in \
        outputs["startup error, sandbox variables"]
    assert no_network == []


@pytest.fixture
def amazon_without_companion(monkeypatch, tmp_path):
    """The internal edition with no companion installed: the loader must
    fail closed (design 5.4). Hermetic AWS environment."""
    monkeypatch.setattr(edition, "EDITION", "amazon")
    monkeypatch.setattr(plugins, "_current", None)
    monkeypatch.setattr(plugins, "_discover_entry_points", lambda: [])
    for name in list(os.environ):
        if name.startswith(CLEARED_ENV_PREFIXES):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-aws-config"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    yield
    g._client = g._graph_id = g._endpoint = None


@pytest.mark.parametrize("graph_id", ["local", "g-000000000000"])
def test_amazon_edition_without_companion_refuses_to_start(
        amazon_without_companion, monkeypatch, graph_id):
    """M1: the startup check loads the edition context first, so a missing
    companion stops the server with a clear error before it serves, for a
    local graph too (no credential call is needed to find it)."""
    from neptune_memory import server

    monkeypatch.setenv("NEPTUNE_GRAPH_ID", graph_id)
    with mock.patch.object(g, "_validate_credentials") as validate:
        with pytest.raises(plugins.EditionLoadError) as exc:
            server._startup_credential_check()
    validate.assert_not_called()
    text = str(exc.value)
    assert text.startswith("Refusing to start"), text
    assert "exactly one" in text and "NEPTUNE_MEMORY_BUILD_EDITION" in text
    # bin/mcp-server prints a RuntimeError and exits 1.
    assert isinstance(exc.value, RuntimeError)


def test_session_check_with_a_broken_edition_is_false_and_logs_once(
        amazon_without_companion, monkeypatch, caplog):
    """_get_profile runs the credential session check on every session it
    builds (T148). A broken edition makes it False (the profile is used, the
    startup check refuses to serve), and the error is logged once, not on
    every call."""
    monkeypatch.setattr(g, "_session_check_error_logged", False, raising=False)
    monkeypatch.setenv("NEPTUNE_MEMORY_AWS_PROFILE", "nm-profile")
    with caplog.at_level(logging.ERROR):
        for _ in range(3):
            assert g._credential_session_in_use() is False
            assert g._get_profile() == "nm-profile"
    errors = [r for r in caplog.records if "session check" in r.getMessage()]
    assert len(errors) == 1, [r.getMessage() for r in errors]


def test_credential_error_paths_never_raise_edition_load_error(
        amazon_without_companion, monkeypatch, caplog):
    """M1: the credential hint and self-vend run inside error handlers; a
    broken edition must not replace the error the caller expects."""
    from neptune_memory import server

    with caplog.at_level(logging.ERROR):
        hint = g._credential_hint()
    assert hint and "edition" in hint, hint
    assert "exactly one" in caplog.text

    for name, value in SANDBOX_ENV.items():
        monkeypatch.setenv(name, value)
    assert g._refresh_edition_credentials() is False
    assert g._refresh_edition_credentials("graph access") is False
    with mock.patch.object(g, "_invalidate_clients") as inval:
        g._refresh_credentials_for_retry()  # does not raise
    inval.assert_called_once_with()

    # The startup credential check still raises its own RuntimeError text.
    monkeypatch.delenv("AWS_SHARED_CREDENTIALS_FILE")
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-000000000000")
    boto3 = _fake_boto3(sts_error=Exception("Unable to locate credentials"))
    with mock.patch.dict(sys.modules, {"boto3": boto3}):
        with pytest.raises(RuntimeError) as exc:
            g._validate_credentials()
    assert type(exc.value) is RuntimeError
    assert str(exc.value).startswith("Credential validation failed")

    # A committed write's embedding failure keeps its documented shape: no
    # "\nRun:\n" in the message, so the hint is computed here.
    fields = server._embed_failure_fields(
        RuntimeError("Credential retry failed: ExpiredToken"))
    assert fields["warning"] == "embedding_failed: credentials"
    assert fields["credential_hint"] == hint


def test_amazon_strands_worker_without_companion_refuses_to_start(
        amazon_without_companion):
    """M1: an internal-edition Strands worker without its companion stops
    before it builds a model client or an MCP server."""
    loader = importlib.machinery.SourceFileLoader(
        "strands_worker_credential_seam", str(ROOT / "bin" / "strands-worker"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    worker = importlib.util.module_from_spec(spec)
    loader.exec_module(worker)
    result = worker.execute_task("T-00008010", "prompt")
    assert result["status"] == "error"
    assert result["phase"] == "edition"
    assert result["error"].startswith("Refusing to start"), result["error"]


def _load_setup():
    loader = importlib.machinery.SourceFileLoader(
        "bin_setup_credential_seam", str(ROOT / "bin" / "setup"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _tree_has_companion():
    """Whether this checkout carries the internal deploy overlay (edition/),
    which ships the amazon edition's companion. The public export has none,
    so an amazon deploy of it must refuse (bin/setup _edition_mcp_servers)."""
    return (ROOT / "edition" / "deploy_overlay.py").is_file()


@pytest.mark.parametrize("build_edition", ["oss", "amazon"])
def test_setup_credential_guidance_follows_the_deployed_edition(
        tmp_path, monkeypatch, setup_offline, build_edition, capsys):
    """R7d: bin/setup deploys the internal credential guidance steering file
    only for an amazon deploy of a tree that has it, and an oss deploy
    removes a stale copy. The edition is named explicitly, so the case holds
    in an image stamped either way (review wave6-1a M3). An amazon deploy of
    a tree without the companion (the public export) refuses to install."""
    setup = _load_setup()
    setup_offline(setup)
    monkeypatch.setenv("NEPTUNE_MEMORY_BUILD_EDITION", build_edition)
    target = tmp_path / "t"
    steer = target / ".kiro" / "steering" / "neptune-memory"
    steer.mkdir(parents=True)
    (steer / "AWS-CREDENTIALS.md").write_text("left by an earlier deploy\n")
    if build_edition == "amazon" and not _tree_has_companion():
        with pytest.raises(SystemExit) as exc:
            setup.install(str(target), graph_id="g-seamtest",
                          region="us-east-1")
        assert exc.value.code == 1
        assert "requires exactly one" in capsys.readouterr().err
        # The refused deploy left the stale copy alone: nothing was written.
        assert (steer / "AWS-CREDENTIALS.md").read_text() == \
            "left by an earlier deploy\n"
        return
    written = setup.install(str(target), graph_id="g-seamtest",
                            region="us-east-1")
    deployed = setup._deployed_edition_of(str(target / "neptune-memory"))
    assert deployed == build_edition
    source = ROOT / "AWS-CREDENTIALS.md"
    if build_edition == "amazon" and source.is_file():
        assert "AWS-CREDENTIALS.md" in written["steering"]
        assert (steer / "AWS-CREDENTIALS.md").read_text() == source.read_text()
        return
    assert "AWS-CREDENTIALS.md" not in written["steering"]
    if build_edition == "oss":
        assert not (steer / "AWS-CREDENTIALS.md").exists()


def test_tree_without_an_overlay_deploys_its_own_edition_only(
        tmp_path, monkeypatch):
    """The public export carries no edition/ overlay: bin/setup's CLI keeps
    the checked-in edition and the deploy holds exactly the core parts."""
    import shutil

    setup = _load_setup()
    src = tmp_path / "export"
    for part in ("bin", "neptune_memory", "hooks", "resources"):
        shutil.copytree(ROOT / part, src / part,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copy2(ROOT / "pyproject.toml", src / "pyproject.toml")
    stamp = setup._edition_stamp(str(src))
    stamp.rewrite_edition(stamp.edition_file(str(src)), "oss")
    assert not (src / "edition").exists()
    assert setup._edition_overlay(str(src)) is None
    env = {}
    assert setup._default_build_edition(str(src), env) is None
    assert env == {}
    monkeypatch.delenv("NEPTUNE_MEMORY_BUILD_EDITION", raising=False)
    deploy = tmp_path / "deploy"
    setup._deploy_package(str(src), str(deploy))
    assert setup._deployed_edition_of(str(deploy)) == "oss"
    assert sorted(p.name for p in deploy.iterdir()) == sorted(
        [".edition", ".setup.lock", "bin", "hooks", "neptune_memory", "pyproject.toml",
         "resources"])
    # No overlay, no edition host setup (T151), whatever edition is named:
    # nothing is written under HOME.
    home = tmp_path / "home-of-the-export"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for edition in ("oss", "amazon"):
        assert setup._edition_host_setup(str(src), edition) == []
    assert list(home.iterdir()) == []
