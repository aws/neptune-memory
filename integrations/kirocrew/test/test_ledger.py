# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the install ledger.

Two properties carry the weight. First, the ledger is **not** trusted: ``data/``
survives ``uninstall_app(keep_data=True)``, so a reinstall must invalidate every
record written by the previous install — that is what the epoch tests pin.
Second, ``verify`` must run with no network and no graph, reporting ``unknown``
rather than guessing, and must report a disagreement when the host has lost an
effect the ledger claims.

``HOME`` and ``KIROCREW_HOME`` are isolated in every test: the default prober
reads KiroCrew's config dir *and* kiro-cli's ``HOME``-rooted agent directory.

Run: ``python3 -m pytest integrations/kirocrew/test/test_ledger.py -q``

@module test_ledger
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

APP_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_ROOT))

from nmcore import ledger  # noqa: E402

KEY = "elasticache-version-currency"
SCOPE = "scope/S-0000f00a"


@pytest.fixture(autouse=True)
def crew(tmp_path, monkeypatch):
    """An isolated HOME + KIROCREW_HOME + XDG_CONFIG_HOME + app data dir.

    ``XDG_CONFIG_HOME`` is pinned to the same tmp home rather than unset,
    because the default prober honours it when looking for a systemd ``--user``
    unit — leaving it pointing anywhere else would make that check read a
    directory this test never wrote.
    """
    home = Path(os.path.realpath(tmp_path)) / "home"
    crew_dir = home / ".kiro" / "crew"
    app = crew_dir / "apps" / "neptune-memory"
    (app / "data").mkdir(parents=True)
    (home / ".kiro" / "agents").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("KIROCREW_HOME", str(crew_dir))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(app / "data"))
    return crew_dir


def installed(crew_dir, at="2026-09-07T05:19:20Z"):
    """Write the ``installed.json`` the gateway writes beside the data dir."""
    path = crew_dir / "apps" / "neptune-memory" / "installed.json"
    path.write_text(json.dumps({"name": "neptune-memory", "installedAt": at}), encoding="utf-8")
    return path


def record_scope():
    return ledger.record(KEY, "graph", [{"kind": "scope", "id": SCOPE, "detail": "project"}])


def always(observed):
    return lambda plane, kind, effect_id: observed


# ============================================================================
# Validation — every rejection
# ============================================================================


class TestValidation:
    @pytest.mark.parametrize("bad", ["", "Bad Key", "../etc", None])
    def test_rejects_a_bad_project_key(self, bad):
        assert ledger.record(bad, "disk", [])["ok"] is False
        assert ledger.inventory(bad)["ok"] is False
        assert ledger.verify(bad)["ok"] is False
        assert ledger.epoch(bad) == ""

    @pytest.mark.parametrize("bad", ["", "DISK", "network", "local", None])
    def test_rejects_a_plane_outside_the_closed_set(self, bad):
        res = ledger.record(KEY, bad, [])
        assert res["ok"] is False
        assert "plane must be one of" in res["error"]

    def test_the_closed_set_is_exactly_the_contract(self):
        assert ledger.PLANES == ("disk", "graph", "s3", "kirocrew", "host")

    @pytest.mark.parametrize(
        "plane,kind",
        [
            ("disk", "cron"),  # right kind, wrong plane
            ("graph", "hook"),
            ("s3", "bucket"),
            ("kirocrew", "systemd-unit"),
            ("host", "file"),
        ],
    )
    def test_rejects_a_kind_that_does_not_belong_to_the_plane(self, plane, kind):
        res = ledger.record(KEY, plane, [{"kind": kind, "id": "whatever", "detail": ""}])
        assert res["recorded"] == 0
        assert "kind must be one of" in res["rejected"][0]["reason"]

    @pytest.mark.parametrize(
        "plane,kind,bad_id",
        [
            ("disk", "file", "relative/path"),
            ("disk", "file", "/etc/../root/.ssh/id_rsa"),
            ("disk", "hook", "id with space"),
            ("disk", "steering-resource", "file:///steering/../../etc/*.md"),
            ("graph", "scope", "S-x"),
            ("graph", "procedure-version", "PR-0000f009/v/x"),
            ("s3", "prefix", "/leading-slash"),
            ("s3", "prefix", "cr-diffs/../../secrets"),
            ("kirocrew", "cron", "Daily-Sync"),
            ("kirocrew", "mcp-entry", "neptune memory"),
            ("host", "systemd-unit", "nm-episode-index"),
            ("host", "crontab-line", "short"),
        ],
    )
    def test_rejects_an_id_that_does_not_match_its_kind(self, plane, kind, bad_id):
        res = ledger.record(KEY, plane, [{"kind": kind, "id": bad_id, "detail": ""}])
        assert res["recorded"] == 0
        assert res["rejected"][0]["reason"]

    @pytest.mark.parametrize(
        "value",
        ["two\nlines", "back`tick", "${SECRET}", "null\x00byte"],
    )
    def test_rejects_injection_shapes_in_a_detail(self, value):
        res = ledger.record(KEY, "graph", [{"kind": "scope", "id": SCOPE, "detail": value}])
        assert res["recorded"] == 0

    def test_rejects_a_non_object_effect(self):
        res = ledger.record(KEY, "disk", ["/tmp/thing"])
        assert res["recorded"] == 0
        assert "must be an object" in res["rejected"][0]["reason"]

    def test_rejects_a_non_list_payload(self):
        assert ledger.record(KEY, "disk", {"kind": "file"})["ok"] is False

    def test_caps_the_batch_size(self):
        batch = [{"kind": "file", "id": f"/tmp/f{i}"} for i in range(ledger.MAX_PER_CALL + 1)]
        assert ledger.record(KEY, "disk", batch)["ok"] is False

    def test_ledger_path_refuses_to_compose_a_path_from_a_bad_key(self):
        with pytest.raises(ValueError):
            ledger.ledger_path("../../etc")


class TestAcceptsRealEffects:
    """The exact inventory the VC deployment produced, one effect per kind."""

    EFFECTS = {
        "disk": [
            {"kind": "hook", "id": "a1b2c3d4", "detail": "UserPromptSubmit"},
            {"kind": "agent-config", "id": "/home/u/.kiro/agents/NeptuneMemory.json"},
            {"kind": "steering-resource", "id": "file:///home/u/.kiro/steering/nm/*.md"},
            {"kind": "file", "id": "/home/u/.kiro/crew/hooks.json"},
        ],
        "graph": [
            {"kind": "scope", "id": SCOPE},
            {"kind": "registry-node", "id": "entity/X-52a92541"},
            {"kind": "procedure-version", "id": "PR-0000f009/v/8"},
        ],
        "s3": [{"kind": "prefix", "id": "slack-threads/C0123ABCDEF/"}],
        "kirocrew": [
            {"kind": "cron", "id": "daily-sync"},
            {"kind": "mcp-entry", "id": "neptune-memory:bootstrap"},
            {"kind": "agent", "id": "neptune-memory--NeptuneMemory"},
            {"kind": "skill", "id": "neptune-memory-bootstrap"},
        ],
        "host": [
            {"kind": "systemd-unit", "id": "nm-episode-index.service"},
            {"kind": "crontab-line", "id": "*/10 * * * * /home/u/bin/refresh-credentials --profile nm"},
        ],
    }

    def test_every_plane_accepts_its_kinds(self):
        for plane, effects in self.EFFECTS.items():
            res = ledger.record(KEY, plane, effects)
            assert res["rejected"] == [], (plane, res["rejected"])
            assert res["recorded"] == len(effects)
        inv = ledger.inventory(KEY)
        assert inv["counts"] == {"disk": 4, "graph": 3, "s3": 1, "kirocrew": 4, "host": 2}

    def test_recording_the_same_effect_twice_is_a_no_op(self):
        ledger.record(KEY, "disk", self.EFFECTS["disk"])
        before = ledger.ledger_path(KEY).read_text(encoding="utf-8")
        res = ledger.record(KEY, "disk", self.EFFECTS["disk"])
        assert res["recorded"] == 4
        assert res["changed"] is False
        assert ledger.ledger_path(KEY).read_text(encoding="utf-8") == before

    def test_a_duplicate_within_one_request_is_recorded_once(self):
        one = self.EFFECTS["kirocrew"][0]
        res = ledger.record(KEY, "kirocrew", [one, dict(one)])
        assert res["recorded"] == 2  # both requests are satisfied
        assert ledger.inventory(KEY)["counts"]["kirocrew"] == 1  # one row on disk

    def test_the_ledger_file_is_0600(self):
        record_scope()
        assert stat.S_IMODE(ledger.ledger_path(KEY).stat().st_mode) == 0o600

    def test_every_plane_key_is_always_present(self):
        assert set(ledger.inventory(KEY)["planes"]) == set(ledger.PLANES)


# ============================================================================
# Install epoch
# ============================================================================


class TestEpoch:
    def test_unknown_without_installed_json(self):
        record_scope()
        assert ledger.epoch(KEY) == ""
        assert ledger.inventory(KEY)["stale"] is True

    def test_unknown_without_a_project_scope(self, crew):
        installed(crew)
        ledger.record(KEY, "kirocrew", [{"kind": "cron", "id": "daily-sync"}])
        assert ledger.epoch(KEY) == ""
        assert ledger.inventory(KEY)["stale"] is True

    def test_keyed_on_installed_at_plus_the_scope(self, crew):
        installed(crew)
        record_scope()
        assert ledger.epoch(KEY) == "2026-09-07T05:19:20Z|S-0000f00a"
        assert ledger.inventory(KEY)["stale"] is False

    def test_both_spellings_of_a_scope_id_yield_one_epoch(self, crew):
        installed(crew)
        ledger.record(KEY, "graph", [{"kind": "scope", "id": "S-0000f00a"}])
        assert ledger.epoch(KEY) == "2026-09-07T05:19:20Z|S-0000f00a"

    def test_a_reinstall_invalidates_every_recorded_effect(self, crew):
        installed(crew)
        record_scope()
        ledger.record(KEY, "kirocrew", [{"kind": "cron", "id": "daily-sync"}])
        first = ledger.epoch(KEY)
        assert ledger.inventory(KEY)["stale"] is False

        # uninstall_app(keep_data=True) leaves data/ in place; the reinstall only
        # rewrites installedAt.
        installed(crew, at="2026-10-01T00:00:00Z")
        assert ledger.epoch(KEY) != first
        inv = ledger.inventory(KEY)
        assert inv["stale"] is True
        assert all(e["stale"] for rows in inv["planes"].values() for e in rows)

    def test_effects_recorded_before_the_epoch_was_knowable_are_upgraded(self, crew):
        """"" means "not established", not "recorded under another install"."""
        installed(crew)
        ledger.record(KEY, "kirocrew", [{"kind": "cron", "id": "daily-sync"}])
        assert ledger.inventory(KEY)["stale"] is True
        record_scope()
        inv = ledger.inventory(KEY)
        assert inv["stale"] is False
        assert inv["planes"]["kirocrew"][0]["epoch"] == ledger.epoch(KEY)

    def test_a_malformed_installed_at_is_not_an_epoch(self, crew):
        path = crew / "apps" / "neptune-memory" / "installed.json"
        path.write_text(json.dumps({"installedAt": "yesterday|forged"}), encoding="utf-8")
        record_scope()
        assert ledger.epoch(KEY) == ""


# ============================================================================
# Unreadable ledger
# ============================================================================


class TestUnreadableLedger:
    @pytest.fixture()
    def corrupt(self):
        path = ledger.ledger_path(KEY)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"planes": {', encoding="utf-8")
        return path

    def test_record_refuses_rather_than_replacing_the_inventory(self, corrupt):
        before = corrupt.read_text(encoding="utf-8")
        res = ledger.record(KEY, "graph", [{"kind": "scope", "id": SCOPE}])
        assert res["ok"] is False
        assert "refusing to overwrite" in res["error"]
        assert corrupt.read_text(encoding="utf-8") == before

    def test_inventory_fails_soft_and_says_so(self, corrupt):
        inv = ledger.inventory(KEY)
        assert inv["ok"] is True
        assert inv["unreadable"] is True
        assert inv["counts"] == dict.fromkeys(ledger.PLANES, 0)

    def test_verify_of_an_unreadable_ledger_claims_nothing(self, corrupt):
        res = ledger.verify(KEY, prober=always("absent"))
        assert res["effects"] == []
        assert res["agrees"] is True

    def test_a_hand_edited_effect_that_never_passed_validation_is_dropped(self):
        path = ledger.ledger_path(KEY)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "planes": {
                        "disk": [
                            {"kind": "file", "id": "/etc/../root/.ssh/id_rsa"},
                            {"kind": "file", "id": "/tmp/legit"},
                            {"kind": "bucket", "id": "/tmp/other"},
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        rows = ledger.inventory(KEY)["planes"]["disk"]
        assert [r["id"] for r in rows] == ["/tmp/legit"]


# ============================================================================
# Verify
# ============================================================================


class TestVerify:
    def test_reports_per_effect_agreement(self, crew):
        installed(crew)
        record_scope()
        ledger.record(KEY, "kirocrew", [{"kind": "cron", "id": "daily-sync"}])
        res = ledger.verify(KEY, prober=always("present"))
        assert res["agrees"] is True
        assert res["summary"] == {"present": 2, "absent": 0, "unknown": 0}
        for effect in res["effects"]:
            assert effect["agrees"] is True
            assert effect["observed"] == "present"
            assert effect["recorded"] in (SCOPE, "daily-sync")

    def test_reports_disagreement_when_the_host_lost_an_effect(self, crew):
        installed(crew)
        record_scope()
        ledger.record(KEY, "kirocrew", [{"kind": "cron", "id": "daily-sync"}])

        def prober(plane, kind, effect_id):
            return "absent" if kind == "cron" else "present"

        res = ledger.verify(KEY, prober=prober)
        assert res["agrees"] is False
        assert res["summary"]["absent"] == 1
        lost = [e for e in res["effects"] if e["agrees"] is False]
        assert [e["recorded"] for e in lost] == ["daily-sync"]

    def test_unknown_is_neither_agreement_nor_disagreement(self, crew):
        installed(crew)
        record_scope()
        res = ledger.verify(KEY, prober=always("unknown"))
        assert res["effects"][0]["agrees"] is None
        assert res["summary"]["unknown"] == 1
        # Not a disagreement, and not done either: a caller needs agrees AND
        # no unknowns AND not stale.
        assert res["agrees"] is True
        assert res["summary"]["unknown"] != 0

    def test_a_garbage_observation_degrades_to_unknown(self, crew):
        installed(crew)
        record_scope()
        res = ledger.verify(KEY, prober=always("probably"))
        assert res["effects"][0]["observed"] == "unknown"

    def test_a_prober_that_raises_does_not_fail_the_verify(self, crew):
        installed(crew)
        record_scope()

        def boom(plane, kind, effect_id):
            raise RuntimeError("no graph access")

        res = ledger.verify(KEY, prober=boom)
        assert res["ok"] is True
        assert res["effects"][0]["observed"] == "unknown"

    def test_staleness_is_reported_alongside_agreement(self, crew):
        installed(crew)
        record_scope()
        installed(crew, at="2026-10-01T00:00:00Z")
        res = ledger.verify(KEY, prober=always("present"))
        assert res["agrees"] is True
        assert res["stale"] is True

    def test_verify_of_an_empty_ledger_is_vacuously_fine(self):
        res = ledger.verify(KEY, prober=always("absent"))
        assert res == {
            "ok": True,
            "project_key": KEY,
            "epoch": "",
            "stale": False,
            "agrees": True,
            "summary": {"present": 0, "absent": 0, "unknown": 0},
            "effects": [],
        }


class TestDefaultProber:
    """Local reads only — no network, no graph, no subprocess."""

    def test_graph_and_s3_degrade_to_unknown(self, crew):
        installed(crew)
        record_scope()
        ledger.record(KEY, "s3", [{"kind": "prefix", "id": "slack-threads/C0123ABCDEF/"}])
        res = ledger.verify(KEY)
        assert {e["observed"] for e in res["effects"]} == {"unknown"}
        assert res["summary"]["unknown"] == 2

    def test_finds_a_hook_by_entry_id_and_misses_a_removed_one(self, crew):
        (crew / "hooks.json").write_text(
            json.dumps({"hooks": [{"id": "a1b2c3d4", "name": "NeptuneMemory · context"}]}),
            encoding="utf-8",
        )
        ledger.record(
            KEY,
            "disk",
            [{"kind": "hook", "id": "a1b2c3d4"}, {"kind": "hook", "id": "deadbeef"}],
        )
        observed = {e["recorded"]: e["observed"] for e in ledger.verify(KEY)["effects"]}
        assert observed == {"a1b2c3d4": "present", "deadbeef": "absent"}

    def test_finds_a_cron_by_name_in_the_store(self, crew):
        (crew / "crons.json").write_text(
            json.dumps({"jobs": [{"id": "j-1", "name": "daily-sync"}]}), encoding="utf-8"
        )
        ledger.record(
            KEY,
            "kirocrew",
            [{"kind": "cron", "id": "daily-sync"}, {"kind": "cron", "id": "weekly-report"}],
        )
        observed = {e["recorded"]: e["observed"] for e in ledger.verify(KEY)["effects"]}
        assert observed == {"daily-sync": "present", "weekly-report": "absent"}

    def test_finds_an_mcp_entry(self, crew):
        (crew / "mcp.json").write_text(
            json.dumps({"mcpServers": {"neptune-memory:bootstrap": {"command": "python3"}}}),
            encoding="utf-8",
        )
        ledger.record(
            KEY,
            "kirocrew",
            [
                {"kind": "mcp-entry", "id": "neptune-memory:bootstrap"},
                {"kind": "mcp-entry", "id": "neptune-memory:gone"},
            ],
        )
        observed = {e["recorded"]: e["observed"] for e in ledger.verify(KEY)["effects"]}
        assert observed == {"neptune-memory:bootstrap": "present", "neptune-memory:gone": "absent"}

    def test_finds_a_skill_directory_and_an_agent_file(self, crew):
        (crew / "skills" / "neptune-memory-bootstrap").mkdir(parents=True)
        agents = Path(os.environ["HOME"]) / ".kiro" / "agents"
        (agents / "neptune-memory--NeptuneMemory.json").write_text("{}", encoding="utf-8")
        ledger.record(
            KEY,
            "kirocrew",
            [
                {"kind": "skill", "id": "neptune-memory-bootstrap"},
                {"kind": "skill", "id": "not-shipped"},
                {"kind": "agent", "id": "neptune-memory--NeptuneMemory"},
                {"kind": "agent", "id": "neptune-memory--Missing"},
            ],
        )
        observed = {e["recorded"]: e["observed"] for e in ledger.verify(KEY)["effects"]}
        assert observed["neptune-memory-bootstrap"] == "present"
        assert observed["not-shipped"] == "absent"
        assert observed["neptune-memory--NeptuneMemory"] == "present"
        assert observed["neptune-memory--Missing"] == "absent"

    def test_finds_a_created_file(self, crew, tmp_path):
        real = Path(os.path.realpath(tmp_path)) / "created.json"
        real.write_text("{}", encoding="utf-8")
        ledger.record(
            KEY,
            "disk",
            [{"kind": "file", "id": str(real)}, {"kind": "file", "id": f"{real}.gone"}],
        )
        observed = {e["recorded"]: e["observed"] for e in ledger.verify(KEY)["effects"]}
        assert observed[str(real)] == "present"
        assert observed[f"{real}.gone"] == "absent"

    def test_finds_a_systemd_user_unit(self, crew):
        unit_dir = Path(os.environ["XDG_CONFIG_HOME"]) / "systemd" / "user"
        unit_dir.mkdir(parents=True)
        (unit_dir / "nm-episode-index.service").write_text("[Unit]\n", encoding="utf-8")
        ledger.record(
            KEY,
            "host",
            [
                {"kind": "systemd-unit", "id": "nm-episode-index.service"},
                {"kind": "systemd-unit", "id": "nm-worker.service"},
            ],
        )
        observed = {e["recorded"]: e["observed"] for e in ledger.verify(KEY)["effects"]}
        assert observed["nm-episode-index.service"] == "present"
        assert observed["nm-worker.service"] == "absent"

    def test_a_crontab_line_is_unknown_rather_than_shelling_out(self, crew):
        line = "*/10 * * * * /home/u/bin/refresh-credentials --profile nm --once"
        ledger.record(KEY, "host", [{"kind": "crontab-line", "id": line}])
        assert ledger.verify(KEY)["effects"][0]["observed"] == "unknown"

    def test_steering_checks_the_directory_the_glob_names(self, crew):
        steering = Path(os.environ["HOME"]) / ".kiro" / "steering" / "neptune-memory"
        steering.mkdir(parents=True)
        ledger.record(
            KEY,
            "disk",
            [
                {"kind": "steering-resource", "id": f"file://{steering}/*.md"},
                {"kind": "steering-resource", "id": "file:///nowhere/at/all/*.md"},
            ],
        )
        observed = {e["recorded"]: e["observed"] for e in ledger.verify(KEY)["effects"]}
        assert observed[f"file://{steering}/*.md"] == "present"
        assert observed["file:///nowhere/at/all/*.md"] == "absent"

    def test_a_missing_config_dir_is_absent_not_a_crash(self, crew):
        ledger.record(KEY, "disk", [{"kind": "hook", "id": "a1b2c3d4"}])
        assert ledger.verify(KEY)["effects"][0]["observed"] == "absent"
