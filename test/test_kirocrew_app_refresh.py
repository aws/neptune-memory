# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Installed KiroCrew app copy refresh: U tier, no graph, no gateway.

Loads the stdlib-only nmcore/app_refresh.py by path so the plain test run needs no app install; the
Update code wiring is tested in integrations/kirocrew/test/test_admin.py.
"""
import importlib.util
import json
import os
import re
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location(
    "nm_app_refresh", ROOT / "integrations" / "kirocrew" / "nmcore" / "app_refresh.py")
R = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(R)

MANIFEST = {"name": "neptune-memory", "permissions": {"api": ["/api/apps/neptune-memory"]},
            "contributes": {"commands": [{"id": "bootstrap-project"}]}, "skills": ["skills/a"],
            "backend": {"hooks": {"routes": "backend.routes:register_routes", "on_startup": "backend.hooks:on_startup"}}}


def _tree(base: Path, files: dict, manifest: dict | None = None) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    (base / "app.json").write_text(json.dumps(manifest or MANIFEST), encoding="utf-8")
    for rel, body in files.items():
        p = base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    return base


@pytest.fixture
def pair(tmp_path):
    src = _tree(tmp_path / "co", {"backend/hooks.py": "new", "backend/routes.py": "r", "nmcore/x.py": "x2",
                                  "skills/a/SKILL.md": "s"})
    dst = _tree(tmp_path / "app", {"backend/hooks.py": "old", "backend/routes.py": "r", "nmcore/x.py": "x1",
                                   "nmcore/gone.py": "g", "skills/a/SKILL.md": "s",
                                   "installed.json": "{}", ".app_secret": "k", "approved-grants.json": "[]",
                                   "data/config.json": "c", "data/mcp-run/s-1/x": "y"})
    return src, dst


def test_excluded_names():
    for rel in (("data", "config.json"), (".app_secret",), ("installed.json",), ("approved-grants.json",),
                ("nmcore", "__pycache__", "a.pyc"), (".git",), ("ui", "node_modules"), (".kirocrew-deps-staging-1",)):
        assert R.excluded(rel), rel
    # A nested dir named data is app code, not the gateway's data/.
    for rel in (("nmcore", "admin.py"), ("backend", "data.py"), ("skills", "a", "data", "f.json"), ("app.json",)):
        assert not R.excluded(rel), rel


def test_fingerprint_ignores_gateway_owned_files(pair):
    src, dst = pair
    m = R.manifest(dst)
    assert not any(k.startswith(("data", ".app_secret", "installed.json", "approved-grants.json")) for k in m)
    (dst / "data" / "config.json").write_text("changed", encoding="utf-8")
    assert R.fingerprint(R.manifest(dst)) == R.fingerprint(m)
    a, b = _tree(src.parent / "a", {"x": "x"}), _tree(src.parent / "b", {"x": "x", "data/z": "z", "installed.json": "{}"})
    assert R.fingerprint(R.manifest(a)) == R.fingerprint(R.manifest(b))
    assert not any(R.plan(R.manifest(a), R.manifest(b)).values())


def test_refresh_syncs_and_keeps_gateway_files(pair):
    src, dst = pair
    (dst / "installed.json").write_text(json.dumps({"source": "registry:neptune-memory"}), encoding="utf-8")
    p = R.plan(R.manifest(src), R.manifest(dst), last=R.hook_files(MANIFEST))
    assert p["copy"] == ["nmcore/x.py", "backend/hooks.py"] and p["delete"] == ["nmcore/gone.py"]  # hooks last
    res = R.refresh(src, dst)
    assert res["recorded_source"] == "registry:neptune-memory"
    assert res["status"] == "synced" and res["verified"], res
    assert (dst / "backend/hooks.py").read_text() == "new" and not (dst / "nmcore/gone.py").exists()
    for keep in ("installed.json", ".app_secret", "approved-grants.json", "data/config.json", "data/mcp-run/s-1/x"):
        assert (dst / keep).exists(), keep
    assert res["hooks_changed"] is True
    assert R.refresh(src, dst)["status"] == "same"
    os.chmod(src / "nmcore" / "x.py", 0o755)  # a mode-only change is synced too
    assert R.refresh(src, dst)["copied"] == 1 and os.access(dst / "nmcore" / "x.py", os.X_OK)


@pytest.mark.parametrize("change", [
    {"permissions": {"api": ["/api/apps/neptune-memory", "/api/sessions"]}},
    {"contributes": {"commands": [], "messageActions": [{"id": "x"}]}},
    {"name": "other-app"},
])
def test_refresh_refuses_a_manifest_that_needs_owner_consent(pair, change):
    src, dst = pair
    (src / "app.json").write_text(json.dumps({**MANIFEST, **change}), encoding="utf-8")
    res = R.refresh(src, dst)
    assert res["status"] == "refused" and res["reason"], res
    assert (dst / "backend/hooks.py").read_text() == "old"


def test_registration_changes_ask_for_a_toggle(pair):
    src, dst = pair
    (src / "app.json").write_text(json.dumps({**MANIFEST, "skills": ["skills/a", "skills/b"],
                                              "notifications": {"channels": [{"id": "backfill"}]},
                                              "contributes": {"commands": []}}), encoding="utf-8")
    last = R.hook_files(MANIFEST) + ("app.json",)
    assert R.plan(R.manifest(src), R.manifest(dst), last=last)["copy"][-2:] == ["backend/hooks.py", "app.json"]
    assert R.refresh(src, dst)["toggle"] == ["contributes", "notifications", "skills"]


def test_refresh_skips_or_refuses_unsafe_targets(tmp_path):
    src = _tree(tmp_path / "co", {"nmcore/x.py": "x"})
    dst = _tree(tmp_path / "app", {"nmcore/x.py": "y"})
    assert R.refresh(src, dst)["status"] == "skipped"  # no installed.json: not a gateway copy
    assert (dst / "nmcore/x.py").read_text() == "y"
    (src / "installed.json").write_text("{}", encoding="utf-8")
    assert R.refresh(src, src)["status"] == "skipped"
    assert R.refresh(src, _tree(src / "inner", {"installed.json": "{}"}))["status"] == "refused"


def test_refresh_never_writes_through_a_symlinked_dir(pair, tmp_path):
    src, dst = pair
    (outside := tmp_path / "outside").mkdir()
    shutil.rmtree(dst / "nmcore")
    (dst / "nmcore").symlink_to(outside, target_is_directory=True)
    res = R.refresh(src, dst)
    assert res["status"] == "synced", res
    assert not (outside / "x.py").exists()
    assert (dst / "nmcore").is_dir() and not (dst / "nmcore").is_symlink()


def test_readme_upgrade_toggle_matches_the_job_line():
    """README "4. Upgrade" told the owner to toggle the app only when app.json
    "changed skills or commands". The Update code job asks for the
    toggle whenever any ``REGISTERED`` section changed and names it
    (admin.py ``_refresh_app_copy``); a ``commands`` change shows there as
    ``contributes``. So the README's toggle sentence may name only registered
    sections (or a ``contributes`` key), must not close its list short of
    ``REGISTERED`` (all named, or an open "..."), and gives both commands."""
    import json as _json
    base = ROOT / "integrations" / "kirocrew"
    text = (base / "README.md").read_text(encoding="utf-8")
    up = text.split("### 4. Upgrade\n", 1)[1].split("\n### ", 1)[0]
    flat = " ".join(up.split())
    sent = next(t for t in re.split(r"(?<=[.;:])\s+(?=[A-Z])", flat) if "off and on" in t)
    app = _json.loads((base / "app.json").read_text(encoding="utf-8"))
    sub = set(app.get("contributes") or {})
    keys = {k.lower(): k for k in set(app) | sub | set(R.REGISTERED)}
    named = {keys[w.lower()] for w in re.findall(r"[A-Za-z]+", sent) if w.lower() in keys}
    assert named and named <= set(R.REGISTERED) | sub, (sent, named)
    assert set(R.REGISTERED) <= named or "..." in sent, sent
    assert "kirocrew app disable neptune-memory" in flat and "kirocrew app enable neptune-memory" in flat
    admin = (base / "nmcore" / "admin.py").read_text(encoding="utf-8")
    assert "turn the app off and on" in admin and "res[\"toggle\"]" in admin

if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
