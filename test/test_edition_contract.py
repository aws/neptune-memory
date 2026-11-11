# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Edition seam contract tests (R22, R2).

The public build loads no companion and uses the public ``Default*``
implementations. The internal edition is selected by a build-time constant
in ``neptune_memory/edition.py`` and refuses to start unless exactly one
companion with the pinned ``contract_version`` loads.

All companions here are synthetic stubs; no real plugin is imported.
"""
import importlib
import os
import re
import subprocess
import sys
import textwrap

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

# Edition of the tree under test, parsed (not imported) before any test runs.
# The checked-in source says "oss"; a tree stamped for an internal run
# (Fargate /app with build_edition=amazon) says "amazon". Tests compare
# against it, never a literal, so they check the same things in either tree.
with open(os.path.join(ROOT, "neptune_memory", "edition.py")) as _f:
    TREE_EDITION = re.search(r'^EDITION = "([a-z]+)"$', _f.read(),
                             re.MULTILINE).group(1)
TREE_EDITION_LINE = f'EDITION = "{TREE_EDITION}"'
OTHER_EDITION = "amazon" if TREE_EDITION == "oss" else "oss"

from neptune_memory import edition, plugins  # noqa: E402
from neptune_memory.plugins import (  # noqa: E402
    ENTRY_POINT_GROUP,
    DefaultEditionContext,
    EditionContext,
    EditionLoadError,
    load_edition_context,
)


class _FakeEntryPoint:
    """Stands in for importlib.metadata.EntryPoint."""

    def __init__(self, name, obj):
        self.name = name
        self.value = f"stub_companion:{name}"
        self.group = ENTRY_POINT_GROUP
        self._obj = obj

    def load(self):
        return self._obj


def _stub_companion(version):
    class StubCompanion(DefaultEditionContext):
        contract_version = version

        def identity_preflight(self, credentials_ok=True):
            return STUB_PREFLIGHT

    return StubCompanion


#: What the stub companions' identity_preflight answers: tells them apart
#: from the public default, which answers no checks.
STUB_PREFLIGHT = {"checks": [{"name": "stub", "ok": True, "detail": "stub"}],
                  "human_steps": []}


def _eps(*versions):
    return [_FakeEntryPoint(f"stub{i}", _stub_companion(v))
            for i, v in enumerate(versions)]


def test_public_build_zero_companions_uses_defaults():
    ctx = load_edition_context(edition_name="oss", entry_points=[])
    assert type(ctx) is DefaultEditionContext
    assert isinstance(ctx, EditionContext)
    assert ctx.contract_version == plugins.CONTRACT_VERSION
    # Public defaults: plain boto3 credential chain, no identity preflight,
    # no extra MCP servers.
    assert ctx.credential_source() == "boto3-default-chain"
    assert ctx.identity_preflight() == {"checks": [], "human_steps": []}
    assert ctx.extra_mcp_servers() == {}
    # The imported edition is the tree under test's (oss as checked in).
    assert edition.EDITION == TREE_EDITION
    # A public build ignores companions entirely (no plugin code runs).
    ctx = load_edition_context(edition_name="oss",
                               entry_points=_eps(plugins.CONTRACT_VERSION))
    assert type(ctx) is DefaultEditionContext


def test_amazon_edition_refuses_zero_and_two_companions_starts_with_one():
    with pytest.raises(EditionLoadError, match="exactly one"):
        load_edition_context(edition_name="amazon", entry_points=[])
    with pytest.raises(EditionLoadError, match="exactly one"):
        load_edition_context(
            edition_name="amazon",
            entry_points=_eps(plugins.CONTRACT_VERSION,
                              plugins.CONTRACT_VERSION))
    ctx = load_edition_context(edition_name="amazon",
                               entry_points=_eps(plugins.CONTRACT_VERSION))
    assert isinstance(ctx, EditionContext)
    assert type(ctx) is not DefaultEditionContext
    assert ctx.identity_preflight() == STUB_PREFLIGHT


def test_contract_version_mismatch_refuses_start():
    with pytest.raises(EditionLoadError, match="contract_version"):
        load_edition_context(edition_name="amazon",
                             entry_points=_eps(plugins.CONTRACT_VERSION + 1))
    # A companion that is not an EditionContext is refused too.
    bad = [_FakeEntryPoint("bad", object)]
    with pytest.raises(EditionLoadError):
        load_edition_context(edition_name="amazon", entry_points=bad)
    # An unknown edition value refuses to start.
    with pytest.raises(EditionLoadError, match="unknown edition"):
        load_edition_context(edition_name="other", entry_points=[])


def test_companion_must_declare_its_own_contract_version():
    """A companion that inherits contract_version from a core class would
    always match the running core, so the version check could never fail
    (design 5.4 landing order). The loader refuses it."""
    class Inherits(DefaultEditionContext):
        def identity_preflight(self, credentials_ok=True):
            return STUB_PREFLIGHT

    assert "contract_version" not in Inherits.__dict__
    with pytest.raises(EditionLoadError, match="declare its own contract_version"):
        load_edition_context(edition_name="amazon",
                             entry_points=[_FakeEntryPoint("inherits", Inherits)])

    # Declared on an intermediate companion class (not a core class): loads.
    class Base(DefaultEditionContext):
        contract_version = plugins.CONTRACT_VERSION

    class Leaf(Base):
        pass

    ctx = load_edition_context(edition_name="amazon",
                               entry_points=[_FakeEntryPoint("leaf", Leaf)])
    assert type(ctx) is Leaf


def test_edition_is_build_constant_not_env_at_runtime(monkeypatch, tmp_path):
    # Runtime environment never switches the edition: asking for the other
    # one leaves the tree's own.
    monkeypatch.setenv("NEPTUNE_MEMORY_BUILD_EDITION", OTHER_EDITION)
    monkeypatch.setenv("NEPTUNE_MEMORY_EDITION", OTHER_EDITION)
    importlib.reload(edition)
    assert edition.EDITION == TREE_EDITION
    # The default edition_name follows the tree: oss loads the defaults,
    # amazon refuses to start without its one companion.
    if TREE_EDITION == "oss":
        ctx = load_edition_context(entry_points=[])
        assert type(ctx) is DefaultEditionContext
    else:
        with pytest.raises(EditionLoadError, match="exactly one"):
            load_edition_context(entry_points=[])
    with open(edition.__file__) as f:
        src = f.read()
    for needle in ("import os", "os.environ", "getenv"):
        assert needle not in src

    # The build step rewrites the constant from NEPTUNE_MEMORY_BUILD_EDITION.
    out = tmp_path / "edition.py"
    out.write_text(open(edition.__file__).read())
    code = textwrap.dedent(f"""
        import sys
        sys.argv = ["setup.py", "--name"]
        sys.path.insert(0, {ROOT!r})
        import runpy
        ns = runpy.run_path({os.path.join(ROOT, "setup.py")!r},
                            run_name="nm_setup_probe")
        ns["rewrite_edition"]({str(out)!r})
    """)
    env = dict(os.environ, NEPTUNE_MEMORY_BUILD_EDITION=OTHER_EDITION)
    subprocess.run([sys.executable, "-c", code], check=True, env=env,
                   cwd=ROOT)
    assert f'EDITION = "{OTHER_EDITION}"' in out.read_text()

    env["NEPTUNE_MEMORY_BUILD_EDITION"] = "bogus"
    proc = subprocess.run([sys.executable, "-c", code], env=env, cwd=ROOT,
                          capture_output=True, text=True)
    assert proc.returncode != 0
    assert "bogus" in proc.stderr


# ---------------------------------------------------------------------------
# Real build paths. rewrite_edition() alone proves nothing about what ships:
# these tests drive setuptools through pip (PEP 517 wheel, PEP 660 editable)
# the way the package build, CI and developers do, on a throwaway copy of the tree so the
# worktree never gains build/ or *.egg-info. They need setuptools importable
# from sys.executable (--no-build-isolation keeps them offline).
# ---------------------------------------------------------------------------

#: RESERVED_PATHS: every public tree ships it, and setup.py refuses a
#: marked tree without it.
_BUILD_FILES = ("setup.py", "pyproject.toml", "setup.cfg", "RESERVED_PATHS")
_SRC_EDITION = os.path.join(ROOT, "neptune_memory", "edition.py")


def _copy_tree(dest):
    """Copy the files a build reads into ``dest`` and return its path."""
    import shutil

    dest.mkdir()
    for name in _BUILD_FILES:
        (dest / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(os.path.join(ROOT, name), dest / name)
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "_nm_setup_marker", os.path.join(ROOT, "setup.py"))
    nm_setup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(nm_setup)
    # A public tree holds nothing RESERVED_PATHS reserves (kiroom.py in the
    # internal tree), and setup.py's public path refuses it.
    with open(os.path.join(ROOT, "RESERVED_PATHS"), encoding="utf-8") as f:
        globs = nm_setup.parse_reserved(f.read())
    skip = shutil.ignore_patterns("__pycache__", "*.pyc")

    def ignore(d, names):
        rel = os.path.relpath(d, ROOT).replace(os.sep, "/")
        return set(skip(d, names)) | {
            n for n in names if nm_setup.reserved_matching(f"{rel}/{n}", globs)}
    shutil.copytree(
        os.path.join(ROOT, "neptune_memory"), dest / "neptune_memory", ignore=ignore)
    # The copy is a public tree (no edition/, no ci/); setup.py builds one
    # only when it carries the marker a public export has.
    # Its manifest lists every file the copy holds (setup.write_public_marker).
    nm_setup.write_public_marker(str(dest), [
        p.relative_to(dest).as_posix() for p in dest.rglob("*")
        if p.is_file() and not p.is_symlink()])
    return dest


def _build_env(value):
    env = dict(os.environ, PIP_DISABLE_PIP_VERSION_CHECK="1",
               PIP_NO_INPUT="1")
    env.pop("NEPTUNE_MEMORY_BUILD_EDITION", None)
    # Fargate sets PYTHONPATH=/app: it would make the build and the installed
    # check import that tree instead of the copy under test.
    env.pop("PYTHONPATH", None)
    if value is not None:
        env["NEPTUNE_MEMORY_BUILD_EDITION"] = value
    return env


def _read(path):
    with open(path) as f:
        return f.read()


@pytest.mark.parametrize("value, expected",
                         [(None, TREE_EDITION), ("oss", "oss"),
                          ("amazon", "amazon")])
def test_pep517_wheel_build_stamps_edition(tmp_path, value, expected):
    import zipfile

    src = _copy_tree(tmp_path / "src")
    out = tmp_path / "wheels"
    proc = subprocess.run(
        [sys.executable, "-m", "pip", "wheel", str(src), "--no-deps",
         "--no-build-isolation", "-w", str(out)],
        env=_build_env(value), capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    (wheel,) = list(out.glob("neptune_memory-*.whl"))
    with zipfile.ZipFile(wheel) as zf:
        built = zf.read("neptune_memory/edition.py").decode()
    assert f'EDITION = "{expected}"' in built
    # The build copy is stamped; the source copy and the worktree never are.
    assert TREE_EDITION_LINE in _read(src / "neptune_memory" / "edition.py")
    assert TREE_EDITION_LINE in _read(_SRC_EDITION)


def test_pep517_wheel_build_rejects_unknown_edition(tmp_path):
    src = _copy_tree(tmp_path / "src")
    proc = subprocess.run(
        [sys.executable, "-m", "pip", "wheel", str(src), "--no-deps",
         "--no-build-isolation", "-w", str(tmp_path / "wheels")],
        env=_build_env("bogus"), capture_output=True, text=True)
    assert proc.returncode != 0
    assert "bogus" in proc.stdout + proc.stderr
    assert not list(tmp_path.glob("wheels/*.whl"))


@pytest.fixture
def editable_venv(tmp_path):
    """A throwaway venv that sees only the test interpreter's setuptools.

    The test interpreter may itself be a venv, which --system-site-packages
    would skip, so setuptools is linked in by name. Nothing else from the
    test environment is visible, so a stray neptune_memory cannot mask a
    failed install.
    """
    import glob
    import setuptools

    venv = tmp_path / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip",
                    str(venv)], check=True)
    python = venv / "bin" / "python"
    site = subprocess.run(
        [str(python), "-c", "import sysconfig; print(sysconfig.get_paths()"
         "['purelib'])"], check=True, capture_output=True,
        text=True).stdout.strip()
    parent = os.path.dirname(os.path.dirname(setuptools.__file__))
    for pattern in ("setuptools", "setuptools-*.dist-info", "pkg_resources",
                    "_distutils_hack", "distutils-precedence.pth", "pip",
                    "pip-*.dist-info"):
        for path in glob.glob(os.path.join(parent, pattern)):
            os.symlink(path, os.path.join(site, os.path.basename(path)))
    return python


def _editable_install(python, src, value, *extra):
    return subprocess.run(
        [str(python), "-m", "pip", "install", "--no-deps",
         "--no-build-isolation", *extra, "-e", str(src)],
        env=_build_env(value), capture_output=True, text=True)


def _installed_edition(python, src):
    # Run from outside both trees so only the installed package can import.
    proc = subprocess.run(
        [str(python), "-c",
         "import neptune_memory.edition as e; print(e.__file__); "
         "print(e.EDITION)"],
        cwd=str(src.parent), env=_build_env(None), capture_output=True,
        text=True, check=True)
    path, value = proc.stdout.split()
    return path, value


def test_editable_install_public_edition_installs_oss(tmp_path,
                                                      editable_venv):
    src = _copy_tree(tmp_path / "src")
    proc = _editable_install(editable_venv, src, None)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    path, value = _installed_edition(editable_venv, src)
    assert os.path.realpath(path).startswith(os.path.realpath(src))
    # Editable imports the source copy, so it carries that tree's edition.
    assert value == TREE_EDITION


@pytest.mark.parametrize("mode", [(), ("--config-settings",
                                       "editable_mode=strict")])
def test_editable_install_amazon_edition_fails_loudly(tmp_path,
                                                      editable_venv, mode):
    # An editable install imports edition.py from the source tree, which is
    # always "oss". Stamping it is impossible without editing checked-in
    # source, so the build must refuse instead of silently shipping oss.
    src = _copy_tree(tmp_path / "src")
    proc = _editable_install(editable_venv, src, "amazon", *mode)
    output = proc.stdout + proc.stderr
    assert proc.returncode != 0, output
    assert "NEPTUNE_MEMORY_BUILD_EDITION=amazon" in output
    assert "editable" in output
    # Nothing was installed, and no link tree wrote through to the source.
    check = subprocess.run(
        [str(editable_venv), "-c", "import neptune_memory"],
        cwd=str(tmp_path), env=_build_env(None), capture_output=True)
    assert check.returncode != 0
    assert TREE_EDITION_LINE in _read(src / "neptune_memory" / "edition.py")
    assert TREE_EDITION_LINE in _read(_SRC_EDITION)




def test_edition_context_is_built_once_under_concurrent_first_use(monkeypatch):
    """Two threads on first use build the context once: a companion's
    __init__ may do I/O (review wave6-1a L6)."""
    import threading
    import time

    calls = []

    def slow_load():
        calls.append(1)
        time.sleep(0.2)
        return DefaultEditionContext()

    monkeypatch.setattr(plugins, "_current", None)
    monkeypatch.setattr(plugins, "load_edition_context", slow_load)
    seen = []
    threads = [threading.Thread(target=lambda: seen.append(plugins.edition_context()))
               for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1
    assert len({id(c) for c in seen}) == 1


# ---------------------------------------------------------------------------
# Contract 4 (edition hooks v4, E1): version compatibility both ways, the
# load-time shape validators, and load_tree_context on fixture trees.
# ---------------------------------------------------------------------------


def test_v3_companion_is_refused_by_the_v4_core(monkeypatch):
    """A companion still pinned to contract 3 (today's before E1) refuses to
    start against a contract-4 core, with the version named."""
    monkeypatch.setattr(plugins, "CONTRACT_VERSION", 4)
    with pytest.raises(EditionLoadError,
                       match="contract_version 3 != core contract_version 4"):
        load_edition_context(edition_name="amazon", entry_points=_eps(3))


def test_v4_companion_is_refused_by_a_v3_core(monkeypatch):
    """The other direction: a core still at contract 3 refuses a companion
    written for 4."""
    monkeypatch.setattr(plugins, "CONTRACT_VERSION", 3)
    with pytest.raises(EditionLoadError,
                       match="contract_version 4 != core contract_version 3"):
        load_edition_context(edition_name="amazon", entry_points=_eps(4))


def test_v3_shaped_companion_declaring_4_cannot_start():
    """Declaring 4 without the four new methods leaves them abstract."""
    class OnlyV3(EditionContext):
        contract_version = plugins.CONTRACT_VERSION

        def credential_source(self):
            return "x"

        def credential_hint(self, profile=None):
            return "x"

        def refresh_credentials(self, task_description=None):
            return False

        def identity_preflight(self, credentials_ok=True):
            return {"checks": [], "human_steps": []}

        def extra_mcp_servers(self):
            return {}

    with pytest.raises(EditionLoadError, match="cannot be instantiated"):
        load_edition_context(edition_name="amazon",
                             entry_points=[_FakeEntryPoint("v3", OnlyV3)])


# Contract 5: host_session. The core no longer imports an edition-only host
# module; the edition names the host thread through the companion.


def test_v4_companion_is_refused_by_the_current_core():
    with pytest.raises(EditionLoadError,
                       match="contract_version 4 != core contract_version "
                             f"{plugins.CONTRACT_VERSION}"):
        load_edition_context(edition_name="amazon", entry_points=_eps(4))


def test_contract_mismatch_says_how_to_fix(monkeypatch):
    """Review wave7 (v5 reconcile, info): the refusal names the fix, not
    only the versions. An older companion is told to update to the core's
    contract; a companion newer than the core is told the core is behind."""
    with pytest.raises(EditionLoadError) as old:
        load_edition_context(edition_name="amazon", entry_points=_eps(4))
    msg = str(old.value)
    assert (f"update the companion to contract {plugins.CONTRACT_VERSION}"
            in msg), msg
    assert "bin/setup" in msg, msg
    monkeypatch.setattr(plugins, "CONTRACT_VERSION", 3)
    with pytest.raises(EditionLoadError) as new:
        load_edition_context(edition_name="amazon", entry_points=_eps(4))
    msg = str(new.value)
    assert "update the core to contract 4" in msg, msg
    assert "update the companion to contract 3" in msg, msg


def test_v4_shaped_companion_declaring_current_cannot_start():
    """Declaring the current contract without host_session leaves it
    abstract."""
    v4_methods = {name: fn for name, fn in vars(DefaultEditionContext).items()
                  if callable(fn) and not name.startswith("_")
                  and name != "host_session"}
    OnlyV4 = type("OnlyV4", (EditionContext,),
                  {**v4_methods,
                   "contract_version": plugins.CONTRACT_VERSION})
    with pytest.raises(EditionLoadError, match="cannot be instantiated"):
        load_edition_context(edition_name="amazon",
                             entry_points=[_FakeEntryPoint("v4", OnlyV4)])


# Contract 6: the credential_session attribute. It has a
# default (None), so without the bump a contract-5 companion would load and
# silently lose credential session-file detection. The bump makes that mixed
# deploy refuse to start, with a message that says how to fix it.


def test_core_is_at_contract_6():
    assert plugins.CONTRACT_VERSION == 6


def test_v5_companion_is_refused_by_the_v6_core():
    """A complete contract-5 companion (every method, host_session included,
    no credential_session) is refused by a contract-6 core. The error names
    both versions and the fix, so a mixed deploy fails loudly at load."""
    class V5Companion(DefaultEditionContext):
        contract_version = 5

    assert "credential_session" not in V5Companion.__dict__
    with pytest.raises(EditionLoadError) as exc:
        load_edition_context(edition_name="amazon",
                             entry_points=[_FakeEntryPoint("v5", V5Companion)])
    msg = str(exc.value)
    assert "companion 'v5' contract_version 5 != core contract_version 6" \
        in msg, msg
    assert "update the companion to contract 6" in msg, msg
    assert "bin/setup" in msg, msg


def test_v6_companion_is_refused_by_a_v5_core(monkeypatch):
    """The other direction: a contract-6 companion against a core still at
    5 is told the core is behind."""
    monkeypatch.setattr(plugins, "CONTRACT_VERSION", 5)
    with pytest.raises(EditionLoadError) as exc:
        load_edition_context(edition_name="amazon", entry_points=_eps(6))
    msg = str(exc.value)
    assert "contract_version 6 != core contract_version 5" in msg, msg
    assert "update the core to contract 6" in msg, msg


def test_public_default_names_no_host_thread():
    assert DefaultEditionContext().host_session() is None


def _good_record(key="example-chat-mcp"):
    return {"key": key, "display_name": "Example chat", "category": "comms",
            "command": "example-chat", "args": (), "env_keys": {"X_MODE": None},
            "read_tools": ("search", "read_thread"),
            "resolve_paths": ("~/.example/bin",),
            "auth": {"kind": "sso", "probe": ("resolves", "not-quarantined"),
                     "human_steps": ({"tool": "example-login",
                                      "command": "example-login --refresh",
                                      "why": "a person signs in"},)},
            "roles": ("primary", "researcher")}


def _companion_returning(**answers):
    class Answers(DefaultEditionContext):
        contract_version = plugins.CONTRACT_VERSION

    for name, value in answers.items():
        if callable(value) and not isinstance(value, dict):
            setattr(Answers, name, lambda self, _f=value: _f())
        else:
            setattr(Answers, name, lambda self, _v=value: _v)
    return [_FakeEntryPoint("answers", Answers)]


def _boom():
    raise RuntimeError("companion bug")


@pytest.mark.parametrize("answers, needle", [
    ({"tool_catalog": {"example-chat-mcp": dict(_good_record(),
                                                category="games")}},
     "category"),
    ({"tool_catalog": {"x": _good_record("y")}}, "bad server key"),
    ({"tool_catalog": {"example-chat-mcp": dict(_good_record(),
                                                read_tools=("a", "a"))}},
     "read_tools"),
    ({"tool_catalog": {"example-chat-mcp": dict(_good_record(),
                                                roles=("admin",))}}, "roles"),
    ({"tool_catalog": {"example-chat-mcp": dict(_good_record(), extra=1)}},
     "unknown keys"),
    ({"host_tooling": {"bin_dir": ["~/x"]}}, "unknown key 'bin_dir'"),
    ({"host_tooling": {"preflight": lambda: []}}, "preflight(mode, cfg)"),
    ({"host_tooling": {"providers": [], "default_provider": "x"}},
     "default_provider"),
    ({"host_tooling": {"checkout_layouts": ["/abs"]}}, "checkout_layouts"),
    ({"host_tooling": {"credentials_check": "bin/x"}},
     "credentials_check(cfg, root)"),
    ({"host_tooling": {"credentials_check": lambda cfg: {}}},
     "credentials_check(cfg, root)"),
    # T272: the helper path key is gone; the edition answers the row itself.
    ({"host_tooling": {"credential_helper": "bin/x"}},
     "unknown key 'credential_helper'"),
    ({"agent_instructions": {"create-graph#credentials": "x" * 4097}},
     "4096 bytes"),
    ({"agent_instructions": {"create-graph": "no section"}}, "<doc>#<section>"),
    ({"app_extensions": {"pages": []}}, "unknown key 'pages'"),
    ({"app_extensions": {"routes": [{"method": "PATCH", "path": "/x",
                                     "handler": print}]}}, "routes"),
    ({"tool_catalog": _boom}, "raised RuntimeError: companion bug"),
])
def test_bad_contract_data_refuses_start(answers, needle):
    with pytest.raises(EditionLoadError, match="invalid contract data") as exc:
        load_edition_context(edition_name="amazon",
                             entry_points=_companion_returning(**answers))
    assert needle in str(exc.value)


def test_valid_contract_data_loads():
    eps = _companion_returning(
        tool_catalog={"example-chat-mcp": _good_record()},
        host_tooling={"bin_dirs": ["~/.example/bin"],
                      "providers": [{"value": "example-idp", "label": "IdP",
                                     "help": ""}],
                      "default_provider": "example-idp",
                      "discover_profile": lambda: "p",
                      "ensure_credentials": lambda cfg, io: True},
        agent_instructions={"create-graph#credentials": "Use the IdP."},
        app_extensions={"commands": [{"id": "example", "title": "Ex"}],
                        "skills": ["skills/example"]})
    ctx = load_edition_context(edition_name="amazon", entry_points=eps)
    assert ctx.tool_catalog()["example-chat-mcp"]["category"] == "comms"
    assert plugins.context_problems(ctx) == []


# --- load_tree_context on fixture trees ---------------------------------


def _fixture_tree(root, *, edition_line="oss", overlay_default=None,
                  companions=(), dist_info=()):
    """A minimal tree: neptune_memory/edition.py, optionally an overlay,
    source companions under edition/<pkg>/ and deploy-style dist-infos."""
    import uuid

    (root / "neptune_memory").mkdir(parents=True)
    (root / "neptune_memory" / "edition.py").write_text(
        f'EDITION = "{edition_line}"\n')
    if overlay_default is not None:
        (root / "edition").mkdir(exist_ok=True)
        (root / "edition" / "deploy_overlay.py").write_text(
            f"DEFAULT_EDITION = {overlay_default!r}\n")
    names = []

    def package(where, version):
        pkg = f"nmfix_{uuid.uuid4().hex[:10]}"
        (where / pkg).mkdir(parents=True)
        (where / pkg / "__init__.py").write_text(textwrap.dedent(f"""
            import os
            from neptune_memory.plugins import DefaultEditionContext
            with open(os.environ["NMFIX_SPY"], "a") as f:
                f.write(__name__ + "\\n")

            class Ctx(DefaultEditionContext):
                contract_version = {version}
            """))
        names.append(pkg)
        return pkg

    for version in companions:
        pkg = package(root / "edition", version)
        (root / "edition" / pkg / "pyproject.toml").write_text(textwrap.dedent(f"""
            [project]
            name = "{pkg}"
            version = "0.1.0"

            [project.entry-points."{ENTRY_POINT_GROUP}"]
            fixture = "{pkg}:Ctx"
            """))
    for version in dist_info:
        pkg = package(root, version)
        info = root / f"{pkg}-0.1.0.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: {pkg}\nVersion: 0.1.0\n")
        (info / "entry_points.txt").write_text(
            f"[{ENTRY_POINT_GROUP}]\nfixture = {pkg}:Ctx\n")
    return names


@pytest.fixture
def spy(tmp_path, monkeypatch):
    """File each fixture companion appends its module name to on import."""
    path = tmp_path / "imported.txt"
    path.write_text("")
    monkeypatch.setenv("NMFIX_SPY", str(path))
    before = set(sys.modules)
    yield path
    for name in set(sys.modules) - before:
        if name.startswith("nmfix_"):
            del sys.modules[name]


def test_tree_context_oss_tree_loads_no_plugin_code(tmp_path, spy):
    """A public tree gets the defaults even when a companion sits in it."""
    root = tmp_path / "tree"
    _fixture_tree(root, companions=[plugins.CONTRACT_VERSION],
                  dist_info=[plugins.CONTRACT_VERSION])
    assert plugins.tree_edition(str(root)) == "oss"
    ctx = plugins.load_tree_context(str(root))
    assert type(ctx) is DefaultEditionContext
    assert spy.read_text() == ""


@pytest.mark.parametrize("layout", ["source", "deploy"])
def test_tree_context_internal_tree_loads_its_one_companion(tmp_path, spy,
                                                            layout):
    root = tmp_path / "tree"
    if layout == "source":
        # An internal checkout: edition.py says oss, the overlay says amazon.
        names = _fixture_tree(root, overlay_default="amazon",
                              companions=[plugins.CONTRACT_VERSION])
    else:
        # A deploy copy: stamped edition.py, companion via its dist-info.
        names = _fixture_tree(root, edition_line="amazon",
                              dist_info=[plugins.CONTRACT_VERSION])
    assert plugins.tree_edition(str(root)) == "amazon"
    before = list(sys.path)
    ctx = plugins.load_tree_context(str(root))
    assert type(ctx).__module__ == names[0]
    assert spy.read_text().split() == names
    assert sys.path == before  # import dirs were removed again


def test_tree_context_internal_tree_refuses_zero_or_two(tmp_path, spy):
    none = tmp_path / "none"
    _fixture_tree(none, overlay_default="amazon")
    with pytest.raises(EditionLoadError, match="found 0"):
        plugins.load_tree_context(str(none))
    two = tmp_path / "two"
    _fixture_tree(two, overlay_default="amazon",
                  companions=[plugins.CONTRACT_VERSION,
                              plugins.CONTRACT_VERSION])
    with pytest.raises(EditionLoadError, match="found 2"):
        plugins.load_tree_context(str(two))
    assert spy.read_text() == ""


def test_tree_context_applies_the_version_check(tmp_path, spy):
    root = tmp_path / "tree"
    _fixture_tree(root, overlay_default="amazon", companions=[3])
    with pytest.raises(EditionLoadError, match="contract_version 3 != core"):
        plugins.load_tree_context(str(root))


def test_tree_context_explicit_edition_wins(tmp_path, spy):
    root = tmp_path / "tree"
    _fixture_tree(root, overlay_default="amazon",
                  companions=[plugins.CONTRACT_VERSION])
    assert type(plugins.load_tree_context(str(root), "oss")) is \
        DefaultEditionContext
    assert spy.read_text() == ""


def test_tree_context_refuses_a_companion_from_another_tree(tmp_path, spy):
    """With same_tree (the default) a companion package already imported
    from elsewhere is not paired with this tree's core."""
    first = tmp_path / "first"
    (pkg,) = _fixture_tree(first, overlay_default="amazon",
                           companions=[plugins.CONTRACT_VERSION])
    plugins.load_tree_context(str(first))
    second = tmp_path / "second"
    second.mkdir()
    import shutil
    shutil.copytree(first / "neptune_memory", second / "neptune_memory")
    shutil.copytree(first / "edition", second / "edition")
    with pytest.raises(EditionLoadError, match="not from the tree"):
        plugins.load_tree_context(str(second))
    # bin/setup's mode (checkout core, deploy companion) keeps loading.
    assert type(plugins.load_tree_context(str(second), same_tree=False)
                ).__module__ == pkg


def test_tree_context_broken_overlay_fails_closed(tmp_path):
    root = tmp_path / "tree"
    _fixture_tree(root)
    (root / "edition").mkdir()
    (root / "edition" / "deploy_overlay.py").write_text("raise ValueError\n")
    with pytest.raises(EditionLoadError, match="deploy overlay"):
        plugins.load_tree_context(str(root))


def test_tree_edition_of_this_checkout():
    """This tree's own answer: the internal checkout carries the overlay and
    is the amazon edition; the public export has none and is oss."""
    overlay = os.path.join(ROOT, "edition", "deploy_overlay.py")
    want = TREE_EDITION if TREE_EDITION != "oss" else (
        "amazon" if os.path.isfile(overlay) else "oss")
    assert plugins.tree_edition(ROOT) == want


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
