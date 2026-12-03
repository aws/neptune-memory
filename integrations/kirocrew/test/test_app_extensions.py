# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Commands, skills and routes an edition adds to the app (edition hooks v4, E6).

The public app declares none, and the public edition context adds none, so a
public install changes nothing here. These cases drive ``nmcore.extensions``
with a neutral stub context (``example-command``, ``example-skill``, one
``/example`` route) and pin what the app does with an edition's answer:

* the commands are merged into KiroCrew's installed manifest copy, and only
  that copy (a checkout's ``app.json`` is never written); a later answer with
  fewer commands removes the rest; a command the app itself declares is never
  replaced;
* the skill dirs are linked and unlinked the way KiroCrew's registration did;
* a route is declared unless it collides with the app's own or a core path;
* an edition that cannot load adds nothing and says why (fail closed).
"""

from __future__ import annotations

import asyncio
import json
from collections import namedtuple
from pathlib import Path

import pytest

import nmcore
from nmcore import extensions, wiring

APP_ROOT = Path(__file__).resolve().parent.parent
MANIFEST = json.loads((APP_ROOT / "app.json").read_text(encoding="utf-8"))
#: The manifest without the app's own commands and skill, so the merge tests
#: below see only the edition's commands.
BARE_MANIFEST = json.loads(json.dumps(MANIFEST))
BARE_MANIFEST.get("contributes", {}).pop("commands", None)
BARE_MANIFEST.pop("skills", None)

COMMAND = {"id": "example-command", "title": "Run the example command",
           "subtitle": "An edition adds it", "icon": "Bot",
           "prompt": "Do the example thing."}
OTHER = {"id": "other-command", "title": "Run the other command", "prompt": "Other."}

Route = namedtuple("Route", "method path handler")


class _Ctx:
    def __init__(self, ext):
        self._ext = ext

    def app_extensions(self):
        return self._ext


def _stub(monkeypatch, ext=None, error: Exception | None = None):
    """Make extensions.load() answer ``ext`` (or raise ``error``)."""
    def context(cfg):
        if error is not None:
            raise error
        return _Ctx(ext)

    monkeypatch.setattr(extensions, "_context", context)


def _installed(crew: Path, commands=None) -> Path:
    """A KiroCrew installed copy of this app under ``crew``."""
    app = crew / "apps" / nmcore.APP_NAME
    app.mkdir(parents=True)
    (app / "installed.json").write_text(json.dumps({"name": nmcore.APP_NAME}), encoding="utf-8")
    doc = json.loads(json.dumps(BARE_MANIFEST))
    if commands is not None:
        doc.setdefault("contributes", {})["commands"] = commands
    (app / "app.json").write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return app


def _commands(app: Path) -> list:
    doc = json.loads((app / "app.json").read_text(encoding="utf-8"))
    return (doc.get("contributes") or {}).get("commands") or []


@pytest.fixture
def crew(tmp_path, monkeypatch):
    path = tmp_path / "crew"
    path.mkdir()
    monkeypatch.setattr(nmcore, "kirocrew_config_dir", lambda: path)
    return path


class TestThePublicAppDeclaresOnlyTheBackfill:
    def test_only_the_backfill_commands_are_declared(self):
        ids = [c["id"] for c in MANIFEST.get("contributes", {}).get("commands") or []]
        assert ids == ["bootstrap-project-v2", "enable-sync-v2"]

    def test_only_the_bootstrap_skill_is_declared(self):
        assert MANIFEST.get("skills") == ["skills/neptune-memory-bootstrap"]
        assert wiring.SKILL_DIRS == ("skills/neptune-memory-bootstrap",)

    def test_the_public_context_adds_nothing(self, monkeypatch):
        from neptune_memory.plugins import DefaultEditionContext

        monkeypatch.setattr(extensions, "_context", lambda cfg: DefaultEditionContext())
        assert extensions.load({}) == {**extensions.EMPTY, "error": ""}

    def test_no_tree_adds_nothing(self, monkeypatch):
        monkeypatch.setattr(extensions, "edition_root", lambda cfg=None: None)
        assert extensions.load({}) == {**extensions.EMPTY, "error": ""}


class TestLoadFailsClosed:
    def test_an_edition_that_cannot_load_adds_nothing_and_says_why(self, monkeypatch):
        _stub(monkeypatch, error=RuntimeError("companion refused"))
        got = extensions.load({})
        assert got["commands"] == [] and got["skills"] == [] and got["routes"] == []
        assert "companion refused" in got["error"]

    def test_a_non_dict_answer_adds_nothing(self, monkeypatch):
        _stub(monkeypatch, ext=["not", "a", "dict"])
        got = extensions.load({})
        assert got["commands"] == [] and "not a dict" in got["error"]


class TestCommands:
    def test_merged_into_the_installed_copy(self, crew, tmp_path):
        app = _installed(crew)
        res = extensions.sync_commands([COMMAND], app, tmp_path / "data", base_ids=set())
        assert res["written"] and res["added"] == ["example-command"] and not res["error"]
        assert _commands(app) == [COMMAND]

    def test_a_second_run_writes_nothing(self, crew, tmp_path):
        app = _installed(crew)
        extensions.sync_commands([COMMAND], app, tmp_path / "data", base_ids=set())
        before = (app / "app.json").read_bytes()
        res = extensions.sync_commands([COMMAND], app, tmp_path / "data", base_ids=set())
        assert not res["written"] and (app / "app.json").read_bytes() == before

    def test_fewer_commands_remove_the_rest(self, crew, tmp_path):
        app = _installed(crew)
        extensions.sync_commands([COMMAND, OTHER], app, tmp_path / "data", base_ids=set())
        res = extensions.sync_commands([OTHER], app, tmp_path / "data", base_ids=set())
        assert [c["id"] for c in _commands(app)] == ["other-command"]
        assert res["removed"] == ["example-command"]
        extensions.sync_commands([], app, tmp_path / "data", base_ids=set())
        assert _commands(app) == []

    def test_an_app_declared_command_is_never_replaced(self, crew, tmp_path):
        own = {"id": "example-command", "title": "The app's own", "prompt": "Mine."}
        app = _installed(crew, commands=[own])
        res = extensions.sync_commands([COMMAND], app, tmp_path / "data",
                                       base_ids={"example-command"})
        assert _commands(app) == [own]
        assert res["skipped"] == [("example-command", "the app manifest declares this id")]

    def test_a_host_update_is_merged_again(self, crew, tmp_path):
        """An update replaces the installed copy with the source manifest; the
        next start merges the commands back."""
        app = _installed(crew)
        extensions.sync_commands([COMMAND], app, tmp_path / "data", base_ids=set())
        (app / "app.json").write_text(json.dumps(BARE_MANIFEST, indent=2) + "\n", encoding="utf-8")
        extensions.sync_commands([COMMAND], app, tmp_path / "data", base_ids=set())
        assert _commands(app) == [COMMAND]

    def test_a_checkout_manifest_is_never_written(self, crew, tmp_path):
        """Only <crew>/apps/neptune-memory with KiroCrew's installed.json is a
        target: this app's own tree, or any other, is left alone."""
        before = (APP_ROOT / "app.json").read_bytes()
        res = extensions.sync_commands([COMMAND], APP_ROOT, tmp_path / "data", base_ids=set())
        assert not res["written"] and (APP_ROOT / "app.json").read_bytes() == before
        stray = tmp_path / "elsewhere" / nmcore.APP_NAME
        stray.mkdir(parents=True)
        (stray / "installed.json").write_text("{}", encoding="utf-8")
        (stray / "app.json").write_text("{}", encoding="utf-8")
        assert extensions.installed_manifest(stray) is None
        assert extensions.installed_manifest(crew / "apps" / nmcore.APP_NAME) is None

    def test_the_host_validator_accepts_the_merged_manifest(self, crew, tmp_path):
        """The merged copy still parses with this app's own structural rules:
        every command keeps the keys it was given, the rest is untouched."""
        app = _installed(crew)
        extensions.sync_commands([COMMAND], app, tmp_path / "data", base_ids=set())
        doc = json.loads((app / "app.json").read_text(encoding="utf-8"))
        assert {k: v for k, v in doc.items() if k != "contributes"} == {
            k: v for k, v in BARE_MANIFEST.items() if k != "contributes"}
        assert doc["contributes"]["sessionControls"] == MANIFEST["contributes"]["sessionControls"]

    def test_base_ids_come_from_the_install_source(self, crew, tmp_path, monkeypatch):
        app = _installed(crew)
        src = tmp_path / "src"
        src.mkdir()
        (src / "app.json").write_text(json.dumps({"contributes": {"commands": [OTHER]}}),
                                      encoding="utf-8")
        (app / "installed.json").write_text(json.dumps({"source": str(src)}), encoding="utf-8")
        monkeypatch.setattr(extensions, "edition_root", lambda cfg=None: None)
        assert extensions.base_command_ids(app, {}) == {"other-command"}


class TestSkills:
    def test_the_edition_skill_is_linked_and_unlinked(self, tmp_path, monkeypatch):
        _stub(monkeypatch, ext={"skills": ["skills/example-skill"]})
        app = tmp_path / "app"
        (app / "skills" / "example-skill").mkdir(parents=True)
        crew = tmp_path / "crew"
        assert extensions.skill_dirs({}) == ("skills/neptune-memory-bootstrap",
                                             "skills/example-skill")
        res = wiring.install_skills(app, crew)
        # The app's own skill folder is missing from this bare app tree.
        assert res["linked"] == ["example-skill"]
        for link in (crew / "skills" / nmcore.APP_NAME / "example-skill",
                     crew / "skills" / "example-skill"):
            assert link.is_symlink()
        assert extensions.unlink_skills(crew) == ["example-skill"]
        assert not (crew / "skills" / "example-skill").exists()
        assert not (crew / "skills" / nmcore.APP_NAME / "example-skill").exists()

    def test_unlink_leaves_a_real_directory_alone(self, tmp_path):
        crew = tmp_path / "crew"
        real = crew / "skills" / "example-skill"
        real.mkdir(parents=True)
        (crew / "skills" / nmcore.APP_NAME).mkdir()
        (crew / "skills" / nmcore.APP_NAME / "example-skill").symlink_to(tmp_path)
        extensions.unlink_skills(crew)
        assert real.is_dir() and not real.is_symlink()

    def test_the_public_edition_links_only_the_apps_own_skill(self, tmp_path, monkeypatch):
        _stub(monkeypatch, ext={})
        app = tmp_path / "app"
        (app / "skills" / "neptune-memory-bootstrap").mkdir(parents=True)
        res = wiring.install_skills(app, tmp_path / "crew")
        assert res == {"linked": ["neptune-memory-bootstrap"], "skipped": []}


class TestRoutes:
    def test_a_route_is_declared_and_its_handler_runs(self):
        def handler(request, ctx):
            return {"ok": True, "path": request}

        rows, refused = extensions.app_routes(
            [{"method": "GET", "path": "/example", "handler": handler}],
            {("GET", "/status")}, ("/config",), Route)
        assert refused == [] and [(r.method, r.path) for r in rows] == [("GET", "/example")]
        assert asyncio.run(rows[0].handler("req", None)) == {"ok": True, "path": "req"}

    def test_an_async_handler_is_awaited(self):
        async def handler(request, ctx):
            return "done"

        rows, _ = extensions.app_routes(
            [{"method": "POST", "path": "/example", "handler": handler}], set(), (), Route)
        assert asyncio.run(rows[0].handler(None, None)) == "done"

    def test_a_collision_or_a_core_path_is_refused(self):
        def h(request, ctx):
            return None

        rows, refused = extensions.app_routes(
            [{"method": "GET", "path": "/status", "handler": h},
             {"method": "GET", "path": "/config/x", "handler": h},
             {"method": "GET", "path": "/x"}],
            {("GET", "/status")}, ("/config",), Route)
        assert rows == []
        assert [why for _, why in refused] == [
            "the app already serves it", "KiroCrew core owns this path",
            "not a {method, path, handler} record"]


class TestPageSummary:
    def test_the_page_gets_titles_subtitles_and_hints(self):
        cmd = dict(COMMAND, argument={"kind": "text", "hint": "One example argument."})
        got = extensions.summary({"commands": [cmd], "skills": ["skills/example-skill"],
                                  "error": ""})
        assert got == {"commands": [{"id": "example-command", "title": "Run the example command",
                                     "subtitle": "An edition adds it",
                                     "hint": "One example argument."}],
                       "skills": ["example-skill"], "error": ""}
