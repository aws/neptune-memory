# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Skills agents load must come from the checkout the package was installed from.

the App Store's copy of the app (~/.kiro/crew/apps/neptune-memory)
is only refreshed by a store Sync, while Update code pulls the checkout and
runs bin/setup there. The skill links pointed at the store copy, so an agent
once pinned a procedure template v3 while the installed package shipped v4.
The skill here is a neutral fixture: the public app ships none, and an
edition's come through app_extensions() (E6), pinned by the autouse fixture.
These tests pin the two halves of the fix: Update code / Re-wire link the
skills to the checkout, and doctor() flags a loaded skill that differs from
the checkout's.
"""
from __future__ import annotations

import sys
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_ROOT))

import pytest  # noqa: E402

import nmcore  # noqa: E402
from nmcore import extensions, wiring  # noqa: E402

SKILL = "example-skill"


@pytest.fixture(autouse=True)
def edition_skill(monkeypatch):
    """The skill dirs an edition adds: this file's fixture skill only."""
    monkeypatch.setattr(extensions, "skill_dirs", lambda cfg=None: (f"skills/{SKILL}",))


def _skill(root: Path, template_version: str) -> Path:
    d = root / "skills" / SKILL
    (d / "sops").mkdir(parents=True)
    (d / "sops" / "example.sop.md").write_text("# SOP\n", encoding="utf-8")
    proc = d / "resources" / "procedures"
    proc.mkdir(parents=True)
    (proc / "project-template.md").write_text(
        f"# Procedure\n\n```\ntemplate_version: {template_version}\n```\n", encoding="utf-8")
    return d


def _checkout(tmp_path: Path, template_version: str = "4") -> Path:
    co = tmp_path / "checkout"
    (co / "bin").mkdir(parents=True)
    (co / "bin" / "setup").write_text("x", encoding="utf-8")
    _skill(co / nmcore.CHECKOUT_APP_REL, template_version)
    return co


class TestSkillSourceRoot:
    def test_prefers_the_checkout(self, tmp_path):
        co = _checkout(tmp_path)
        store = tmp_path / "store-app"
        _skill(store, "3")
        got = nmcore.skill_source_root({"install_path": str(co)}, store)
        assert got == co / nmcore.CHECKOUT_APP_REL

    def test_falls_back_to_app_root_without_a_checkout(self, tmp_path):
        store = tmp_path / "store-app"
        _skill(store, "3")
        got = nmcore.skill_source_root({"install_path": str(tmp_path / "nope")}, store)
        assert got == store

    def test_falls_back_when_the_checkout_lacks_the_skill(self, tmp_path):
        co = tmp_path / "checkout"
        (co / "bin").mkdir(parents=True)
        (co / "bin" / "setup").write_text("x", encoding="utf-8")
        store = tmp_path / "store-app"
        _skill(store, "3")
        assert nmcore.skill_source_root({"install_path": str(co)}, store) == store

    def test_install_skills_links_the_checkout_copy(self, tmp_path):
        co = _checkout(tmp_path)
        store = tmp_path / "store-app"
        _skill(store, "3")
        crew = tmp_path / "crew"
        wiring.install_skills(nmcore.skill_source_root({"install_path": str(co)}, store), crew)
        link = crew / "skills" / SKILL
        assert link.resolve() == (co / nmcore.CHECKOUT_APP_REL / "skills" / SKILL).resolve()


class TestSkillDriftCheck:
    def test_stale_store_copy_is_flagged_with_both_versions(self, tmp_path):
        co = _checkout(tmp_path, "4")
        store = tmp_path / "store-app"
        stale = _skill(store, "3")
        crew = tmp_path / "crew"
        (crew / "skills").mkdir(parents=True)
        (crew / "skills" / SKILL).symlink_to(stale)
        row = nmcore._skill_drift_check({"install_path": str(co)}, crew)
        assert row["name"] == "skills_current"
        assert row["ok"] is False
        assert "template v3" in row["detail"] and "template v4" in row["detail"]
        assert "Update code" in row["detail"]

    def test_link_to_the_checkout_is_current(self, tmp_path):
        co = _checkout(tmp_path)
        crew = tmp_path / "crew"
        (crew / "skills").mkdir(parents=True)
        (crew / "skills" / SKILL).symlink_to(co / nmcore.CHECKOUT_APP_REL / "skills" / SKILL)
        row = nmcore._skill_drift_check({"install_path": str(co)}, crew)
        assert row["ok"] is True and "match" in row["detail"]

    def test_identical_store_copy_is_current(self, tmp_path):
        co = _checkout(tmp_path, "4")
        store = tmp_path / "store-app"
        same = _skill(store, "4")
        crew = tmp_path / "crew"
        (crew / "skills").mkdir(parents=True)
        (crew / "skills" / SKILL).symlink_to(same)
        assert nmcore._skill_drift_check({"install_path": str(co)}, crew)["ok"] is True

    def test_sop_only_change_is_drift_too(self, tmp_path):
        """Same template version, different SOP text: still the wrong SOP."""
        co = _checkout(tmp_path, "4")
        store = tmp_path / "store-app"
        other = _skill(store, "4")
        (other / "sops" / "example.sop.md").write_text("# old SOP\n", encoding="utf-8")
        crew = tmp_path / "crew"
        (crew / "skills").mkdir(parents=True)
        (crew / "skills" / SKILL).symlink_to(other)
        assert nmcore._skill_drift_check({"install_path": str(co)}, crew)["ok"] is False

    def test_no_checkout_or_no_link_is_not_this_rows_failure(self, tmp_path):
        crew = tmp_path / "crew"
        assert nmcore._skill_drift_check({"install_path": str(tmp_path / "x")}, crew)["ok"] is True
        co = _checkout(tmp_path)
        assert nmcore._skill_drift_check({"install_path": str(co)}, crew)["ok"] is True

    def test_noise_files_are_not_drift(self, tmp_path):
        co = _checkout(tmp_path, "4")
        store = tmp_path / "store-app"
        same = _skill(store, "4")
        (same / ".DS_Store").write_bytes(b"\x00\x01")
        (same / "sops" / ".example.sop.md.swp").write_bytes(b"swap")
        crew = tmp_path / "crew"
        (crew / "skills").mkdir(parents=True)
        (crew / "skills" / SKILL).symlink_to(same)
        assert nmcore._skill_drift_check({"install_path": str(co)}, crew)["ok"] is True

    def test_walk_error_degrades_to_a_row(self, tmp_path, monkeypatch):
        co = _checkout(tmp_path)
        crew = tmp_path / "crew"
        (crew / "skills").mkdir(parents=True)
        (crew / "skills" / SKILL).symlink_to(_skill(tmp_path / "other", "3"))

        def boom(path):
            raise OSError(62, "Too many levels of symbolic links")
        monkeypatch.setattr(nmcore, "_tree_digest", boom)
        row = nmcore._skill_drift_check({"install_path": str(co)}, crew)
        assert row["ok"] is True and "not checked" in row["detail"]
