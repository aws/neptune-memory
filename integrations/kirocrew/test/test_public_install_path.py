# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""T38: the KiroCrew app's public install path, run for real in a throwaway home.

Fresh install and Update credentials on the PUBLIC edition, on a host with no
internal tooling on ``PATH`` (the names come from the edition's own record, so
this public file never spells them) and a plain AWS profile, and the installed
version equals the checkout.

What runs is the app's own Maintenance pipeline (``nmcore.admin.start``), in a
subprocess, from a public copy of this tree (the core plus the app, no
``edition/``), so the tree's edition is the public one and no plugin code is
loaded. The environment is built from nothing by ``test_e2e_isolated._env``
(HOME, KIROCREW_HOME, XDG and AWS files all under tmp), and the real home is
compared before and after with that file's ``_snapshot``. Nothing reaches the
network: the App Store clone is a local git repo holding a small package
with an in-tree, dependency-free build backend, ``pip`` runs with
``PIP_NO_INDEX=1``, and the ``aws`` CLI is a stub answering
``sts get-caller-identity`` (no real AWS).

Run: ``python3 -m pytest integrations/kirocrew/test/test_public_install_path.py -q``

@module test_public_install_path
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_e2e_isolated as _e2e  # noqa: E402  (the harness: _env, _snapshot)

APP_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = APP_ROOT.parent.parent
GIT = shutil.which("git")

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(not GIT, reason="git is not available"),
]

#: The fixture package's version: what "installed version equals the checkout" compares.
FIXTURE_VERSION = "4.38.0"

_BACKEND = '''
"""A PEP 517 backend with no build requirements: pip needs no index."""
import base64, hashlib, os, zipfile

NAME, VERSION = "nm_install_fixture", "%s"


def _record_line(path, data):
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    return f"{path},sha256={digest},{len(data)}"


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    dist = f"{NAME}-{VERSION}.dist-info"
    files = {
        f"{NAME}/__init__.py": f"__version__ = {VERSION!r}\\n".encode(),
        f"{dist}/METADATA": (f"Metadata-Version: 2.1\\nName: {NAME}\\nVersion: {VERSION}\\n"
                             "Provides-Extra: web\\n").encode(),
        f"{dist}/WHEEL": b"Wheel-Version: 1.0\\nGenerator: fixture\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n",
    }
    name = f"{NAME}-{VERSION}-py3-none-any.whl"
    record = [_record_line(p, d) for p, d in files.items()] + [f"{dist}/RECORD,,"]
    with zipfile.ZipFile(os.path.join(wheel_directory, name), "w") as zf:
        for path, data in files.items():
            zf.writestr(path, data)
        zf.writestr(f"{dist}/RECORD", "\\n".join(record) + "\\n")
    return name
''' % FIXTURE_VERSION

_PYPROJECT = """\
[build-system]
requires = []
build-backend = "fixture_backend"
backend-path = ["."]
"""

#: The checkout's launcher installer: records that it ran, with which python.
_INSTALL_LAUNCHERS = """\
import os, sys
from pathlib import Path
out = Path(os.environ["HOME"]) / ".local" / "bin"
out.mkdir(parents=True, exist_ok=True)
(out / "launchers-installed").write_text(sys.executable + "\\n", encoding="utf-8")
"""

_AWS_STUB = """\
#!/bin/sh
echo "$@" >> "$(dirname "$0")/aws-argv.log"
[ "$1 $2" = "sts get-caller-identity" ] || exit 2
echo "arn:aws:iam::123456789012:user/plain-profile"
"""

DRIVER = r'''
import json, os, sys, time
sys.path.insert(0, os.environ["NM_PUBLIC_APP"])
out = {}
try:
    import nmcore
    from nmcore import admin, edition
    ctx = edition.tree_context()
    out["edition_class"] = type(ctx).__name__
    out["edition_root"] = str(edition.app_root())
    out["tooling"] = sorted(getattr(nmcore, "host_tooling", lambda: {"<no hook>": 1})())
    cfg = json.loads(sys.argv[1])

    def run(mode):
        admin._reset_for_test()
        started = admin.start(mode, cfg)
        if not started.get("ok"):
            return {"status": "refused", "lines": [started.get("error", "")]}
        for _ in range(3000):
            job = admin.current()
            if job and job["status"] != "running":
                return {"status": job["status"], "lines": job["lines"]}
            time.sleep(0.1)
        return {"status": "timeout", "lines": (admin.current() or {}).get("lines", [])}

    out["fresh"] = run("fresh")
    out["credentials"] = run("credentials")
except Exception as exc:  # reported as evidence, never an unparseable crash
    import traceback
    out["fatal"] = f"{type(exc).__name__}: {exc}\n{traceback.format_exc()[-3000:]}"
print(json.dumps(out))
'''


def _git(cwd: Path, *args: str) -> str:
    env = {"PATH": "/usr/bin:/bin", "HOME": str(cwd), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    return subprocess.run([GIT, "-C", str(cwd), *args], capture_output=True, text=True,  # noqa: S603
                          timeout=60, check=True, env=env).stdout.strip()


def _store_clone(crew: Path) -> Path:
    """``<crew>/app-sources/neptune-memory``: what the App Store's install fetched."""
    src = crew / "app-sources" / "neptune-memory"
    (src / "bin").mkdir(parents=True)
    (src / "bin" / "setup").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (src / "bin" / "install-launchers").write_text(_INSTALL_LAUNCHERS, encoding="utf-8")
    (src / "pyproject.toml").write_text(_PYPROJECT, encoding="utf-8")
    (src / "fixture_backend.py").write_text(_BACKEND, encoding="utf-8")
    _git(src, "init", "--quiet", "-b", "main")
    _git(src, "add", "-A")
    _git(src, "commit", "--quiet", "-m", "fixture release")
    return src


def _public_tree(dest: Path) -> Path:
    """The core and the app, without ``edition/``: a public tree."""
    ignore = shutil.ignore_patterns("__pycache__", "test", "data", "node_modules")
    shutil.copytree(REPO_ROOT / "neptune_memory", dest / "neptune_memory", ignore=ignore)
    shutil.copytree(APP_ROOT, dest / "integrations" / "kirocrew", ignore=ignore)
    assert not (dest / "edition").exists()
    return dest / "integrations" / "kirocrew"


def _internal_tool_names() -> list:
    """The binaries the internal edition's tooling installs or calls.

    Read from the companion's own record when this tree carries it, so a
    public file never spells them; the public export has no companion and no
    such names to keep off PATH.
    """
    pkg = REPO_ROOT / "edition"
    found = sorted(p.parent for p in pkg.glob("*/host_tooling.py")) if pkg.is_dir() else []
    if not found:
        return []
    import importlib  # noqa: PLC0415

    sys.path.insert(0, str(pkg))
    try:
        ht = importlib.import_module(f"{found[0].name}.host_tooling")
    finally:
        sys.path.remove(str(pkg))
    return list(getattr(ht, "INTERNAL_TOOLS", ()))


@pytest.fixture(scope="module")
def install(tmp_path_factory) -> dict:
    root = Path(os.path.realpath(tmp_path_factory.mktemp("public-install")))
    before = _e2e._snapshot()
    env = _e2e._env(root)
    home, crew = Path(env["HOME"]), Path(env["KIROCREW_HOME"])
    store = _store_clone(crew)
    app = _public_tree(root / "tree")
    tools = root / "tools"
    tools.mkdir()
    aws = tools / "aws"
    aws.write_text(_AWS_STUB, encoding="utf-8")
    aws.chmod(0o755)
    data = crew / "apps" / "neptune-memory" / "data"
    data.mkdir(parents=True)
    (home / ".aws" / "config").write_text("[profile plain]\nregion = us-west-2\n", encoding="utf-8")
    env.update({
        "PATH": f"{tools}:{env['PATH']}",
        "NM_KIROCREW_DATA_DIR": str(data),
        "NM_PUBLIC_APP": str(app),
        "PIP_NO_INDEX": "1",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PIP_CONFIG_FILE": os.devnull,
    })
    checkout = home / "KiroCrew_NeptuneMemory"
    cfg = {"install_path": str(checkout), "aws_profile": "plain", "aws_region": "us-west-2"}
    driver = root / "driver.py"
    driver.write_text(textwrap.dedent(DRIVER), encoding="utf-8")
    proc = subprocess.run([sys.executable, str(driver), json.dumps(cfg)],  # noqa: S603
                          capture_output=True, timeout=900, env=env, check=False)
    raw = proc.stdout.decode("utf-8", "replace").strip().splitlines()
    assert raw, proc.stderr.decode("utf-8", "replace")[-3000:]
    out = json.loads(raw[-1])
    assert not out.get("fatal"), out["fatal"]
    out.update(root=root, env=env, home=home, crew=crew, store=store, app=app,
               tools=tools, checkout=checkout, before=before)
    return out


def _text(job: dict) -> str:
    return "\n".join(job["lines"])


def test_the_host_has_no_internal_tooling_and_the_tree_is_public(install):
    path_dirs = install["env"]["PATH"].split(os.pathsep)
    for name in _internal_tool_names():
        assert shutil.which(name, path=os.pathsep.join(path_dirs)) is None, name
    assert install["edition_class"] == "DefaultEditionContext"
    assert install["edition_root"] == str(install["app"].parents[1])
    assert install["tooling"] == []


def test_fresh_install_without_internal_tools_on_path(install):
    job = install["fresh"]
    assert job["status"] == "done", _text(job)
    text = _text(job)
    assert "git clone (from the App Store's clone)" in text
    assert "✓ package installed" in text
    assert "✓ launchers installed" in text
    assert "bin/setup deferred until a graph id is saved" in text
    venv_py = install["checkout"] / ".venv" / "bin" / "python3"
    assert venv_py.is_file()
    marker = install["home"] / ".local" / "bin" / "launchers-installed"
    assert marker.read_text(encoding="utf-8").strip().startswith(str(install["checkout"] / ".venv"))


def test_installed_version_matches_checkout_head(install):
    checkout, store = install["checkout"], install["store"]
    assert _git(checkout, "rev-parse", "HEAD") == _git(store, "rev-parse", "HEAD")
    assert _git(checkout, "status", "--porcelain", "--untracked-files=no") == ""
    venv_py = checkout / ".venv" / "bin" / "python3"
    got = subprocess.run(  # noqa: S603
        [str(venv_py), "-I", "-c",
         "import importlib.metadata as m; print(m.version('nm_install_fixture'))"],
        capture_output=True, text=True, timeout=60, check=True, env={"PATH": "/usr/bin:/bin"},
    ).stdout.strip()
    assert got == FIXTURE_VERSION


def test_update_credentials_checks_the_plain_profile_and_writes_nothing(install):
    job = install["credentials"]
    assert job["status"] == "done", _text(job)
    assert "✓ profile plain resolves to arn:aws:iam::123456789012:user/plain-profile" in _text(job)
    argv = (install["tools"] / "aws-argv.log").read_text(encoding="utf-8").splitlines()
    assert argv[-1].split() == ["sts", "get-caller-identity", "--profile", "plain",
                                "--query", "Arn", "--output", "text"]
    aws_dir = install["home"] / ".aws"
    assert sorted(p.name for p in aws_dir.iterdir()) == ["config"]
    assert (aws_dir / "config").read_text(encoding="utf-8") == "[profile plain]\nregion = us-west-2\n"


def test_the_real_home_is_untouched(install):
    # Scoped to what this run writes (T170): the live gateway's own writes to
    # the real crew home are not a failure; an installer artifact there is.
    produced = _e2e.produced_names(install["home"], install["crew"])
    assert produced["crew"], "the isolated crew home is empty: the scope would check nothing"
    assert _e2e.real_home_leaks(install["before"], _e2e._snapshot(), produced) == []


# --- T170: the real-home check under a concurrent writer ---------------------


@pytest.fixture
def fake_real_home(tmp_path, monkeypatch):
    crew, agents = tmp_path / "real" / ".kiro" / "crew", tmp_path / "real" / ".kiro" / "agents"
    (crew / "apps" / "neptune-memory").mkdir(parents=True)
    agents.mkdir(parents=True)
    (crew / "config.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(_e2e, "REAL_CREW", crew)
    monkeypatch.setattr(_e2e, "REAL_AGENTS", agents)
    return crew, agents


def _isolated(tmp_path, *crew_names, agents=()):
    home, crew = tmp_path / "iso", tmp_path / "iso" / "crew"
    (crew / "apps" / "neptune-memory").mkdir(parents=True)
    (home / ".kiro" / "agents").mkdir(parents=True)
    for name in crew_names:
        (crew / name).write_text("x", encoding="utf-8")
    for name in agents:
        (home / ".kiro" / "agents" / name).write_text("x", encoding="utf-8")
    return _e2e.produced_names(home, crew)


def test_a_concurrent_write_by_another_process_does_not_fail_the_check(fake_real_home, tmp_path):
    crew, agents = fake_real_home
    produced = _isolated(tmp_path, "crons.json", "config.json", agents=("nm-agent.json",))
    before = _e2e._snapshot()
    # The live gateway writes and removes its own files meanwhile.
    writer = subprocess.run(  # noqa: S603
        [sys.executable, "-c",
         "import pathlib, sys; c = pathlib.Path(sys.argv[1]); "
         "(c / 'session-7f3a.jsonl').write_text('{}'); (c / 'gateway.pid').write_text('1'); "
         "(pathlib.Path(sys.argv[2]) / 'kirocrew-default.json').write_text('{}')",
         str(crew), str(agents)], check=True, capture_output=True, timeout=60)
    assert writer.returncode == 0
    after = _e2e._snapshot()
    assert after != before, "the concurrent write did not happen"
    assert _e2e.real_home_leaks(before, after, produced) == []


@pytest.mark.parametrize("where, name, want", [
    ("crew", "crons.json", "crew/crons.json"),
    ("agents", "nm-agent.json", "agents/nm-agent.json"),
    ("app", "app-crons.json", "app/app-crons.json"),
])
def test_an_installer_artifact_in_the_real_home_still_fails(fake_real_home, tmp_path,
                                                             where, name, want):
    crew, agents = fake_real_home
    produced = _isolated(tmp_path, "crons.json", agents=("nm-agent.json",))
    produced["app"].add("app-crons.json")
    before = _e2e._snapshot()
    target = {"crew": crew, "agents": agents, "app": crew / "apps" / "neptune-memory"}[where]
    (target / name).write_text("{}", encoding="utf-8")
    assert _e2e.real_home_leaks(before, _e2e._snapshot(), produced) == [want]


def test_a_removed_installer_name_is_a_leak_and_crontab_must_match():
    produced = {"crew": {"config.json"}, "agents": set(), "app": set()}
    before = {"crew": ["config.json"], "agents": [], "app": [], "crontab": "a\n"}
    gone = {"crew": [], "agents": [], "app": [], "crontab": "a\n"}
    assert _e2e.real_home_leaks(before, gone, produced) == ["crew/config.json"]
    cron = {**before, "crontab": "a\n@reboot x\n"}
    assert _e2e.real_home_leaks(before, cron, produced) == ["crontab"]
