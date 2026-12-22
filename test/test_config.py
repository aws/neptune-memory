# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for neptune_memory.config — local config.yaml management.

Policy (see the module docstring): absent file / section / key -> default;
anything present must be valid or ConfigError.
"""

import json
import os
import stat

import pytest

from neptune_memory.config import (
    ConfigError, WORKER_BACKENDS, load_config, save_config, ensure_defaults,
    get_supervisor_config, validate_config, _DEFAULTS,
    _UNPUBLISHED_DEFAULTS, get_mca_config, get_output_steering_config,
)
import neptune_memory.config as config_mod


@pytest.fixture(autouse=True)
def _isolate_config(monkeypatch, tmp_path):
    """Point CONFIG_DIR/CONFIG_PATH at a temp directory for every test
    (module attributes, not behaviour: the real code runs on a real file)."""
    monkeypatch.setattr(config_mod, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config_mod, "CONFIG_PATH", tmp_path / "config.yaml")


def _write(text: str) -> None:
    config_mod.CONFIG_PATH.write_text(text)


class TestAbsentMeansDefault:
    def test_missing_file(self):
        assert load_config() == {}
        assert get_supervisor_config() == _DEFAULTS["supervisor"]

    @pytest.mark.parametrize("text", ["", "\n", "# only a comment\n"])
    def test_file_with_no_settings(self, text):
        _write(text)
        assert load_config() == {}
        assert get_supervisor_config() == _DEFAULTS["supervisor"]

    def test_missing_section(self):
        _write("other:\n  x: 1\n")
        assert get_supervisor_config() == _DEFAULTS["supervisor"]

    def test_missing_keys_get_defaults_present_keys_kept(self):
        _write("supervisor:\n  max_workers: 32\n")
        cfg = get_supervisor_config()
        assert cfg["max_workers"] == 32
        assert cfg["worker_agent"] == "NeptuneMemory"
        assert cfg["worker_command"] == "kiro"

    def test_unknown_keys_ignored(self):
        _write("supervisor:\n  max_workers: 2\n  future_knob: yes\n")
        assert get_supervisor_config()["max_workers"] == 2


class TestPresentMustBeValid:
    def test_config_parent_is_a_file(self, monkeypatch, tmp_path):
        parent = tmp_path / "home"
        parent.touch()
        monkeypatch.setattr(config_mod, "CONFIG_PATH", parent / "config.yaml")
        with pytest.raises(ConfigError, match="cannot open"):
            get_supervisor_config()

    def test_config_parent_denies_access(self, monkeypatch):
        parent = config_mod.CONFIG_DIR / "private"
        parent.mkdir(mode=0o700)
        monkeypatch.setattr(config_mod, "CONFIG_PATH", parent / "config.yaml")
        _write("supervisor:\n  worker_command: strands\n")
        parent.chmod(0)
        try:
            if os.access(parent, os.X_OK):
                pytest.skip("process can traverse mode-000 directories")
            with pytest.raises(ConfigError, match="cannot open"):
                get_supervisor_config()
        finally:
            parent.chmod(0o700)

    @pytest.mark.parametrize("text, needle", [
        (":\n  - [\n", "not valid YAML"),
        ("42\n", "must be a mapping"),
        ("- a\n- b\n", "must be a mapping"),
        ("supervisor:\n", "'supervisor:' is blank"),
        ("supervisor: broken\n", "'supervisor' must be a mapping"),
        ("supervisor:\n  worker_command:\n", "supervisor.worker_command is blank"),
        ("supervisor:\n  worker_command: strandz\n", "worker_command='strandz'"),
        ("supervisor:\n  max_workers:\n", "supervisor.max_workers is blank"),
        ("supervisor:\n  max_workers: 0\n", "max_workers=0"),
        ("supervisor:\n  max_workers: four\n", "max_workers='four'"),
        ("supervisor:\n  max_workers: true\n", "max_workers=True"),
        ("supervisor:\n  worker_agent: ''\n", "worker_agent=''"),
        ("supervisor:\n  worker_options:\n", "supervisor.worker_options is blank"),
        ("supervisor:\n  worker_options: 7\n", "worker_options=7"),
    ])
    def test_invalid_is_an_error_naming_it(self, text, needle):
        _write(text)
        with pytest.raises(ConfigError) as ei:
            get_supervisor_config()
        assert needle in str(ei.value)
        assert str(config_mod.CONFIG_PATH) in str(ei.value)

    def test_every_backend_is_accepted(self):
        for b in WORKER_BACKENDS:
            _write(f"supervisor:\n  worker_command: {b}\n")
            assert get_supervisor_config()["worker_command"] == b

    def test_empty_worker_options_string_is_valid(self):
        _write("supervisor:\n  worker_options: ''\n")
        assert get_supervisor_config()["worker_options"] == ""

    def test_symlink_refused(self, tmp_path):
        real = tmp_path / "real.yaml"
        real.write_text("supervisor:\n  max_workers: 99\n")
        config_mod.CONFIG_PATH.symlink_to(real)
        with pytest.raises(ConfigError, match="symlink"):
            load_config()

    def test_dangling_symlink_refused_not_treated_as_absent(self, tmp_path):
        config_mod.CONFIG_PATH.symlink_to(tmp_path / "nowhere.yaml")
        with pytest.raises(ConfigError):
            load_config()

    def test_unreadable_path_is_an_error(self):
        config_mod.CONFIG_PATH.mkdir()   # a directory where the file should be
        with pytest.raises(ConfigError):
            load_config()

    def test_validate_does_not_touch_the_file(self):
        _write("supervisor:\n  worker_command:\n")
        before = config_mod.CONFIG_PATH.read_bytes()
        with pytest.raises(ConfigError):
            validate_config(load_config())
        assert config_mod.CONFIG_PATH.read_bytes() == before


class TestSaveConfig:
    def test_creates_directory_and_file(self):
        save_config({"supervisor": {"max_workers": 8}})
        assert load_config()["supervisor"]["max_workers"] == 8

    def test_file_permissions_0600(self):
        save_config({"supervisor": {"max_workers": 4}})
        mode = stat.S_IMODE(os.stat(config_mod.CONFIG_PATH).st_mode)
        assert mode == 0o600, f"Expected 0600, got {oct(mode)}"

    def test_header_preserved(self):
        save_config({"supervisor": {"max_workers": 4}})
        assert config_mod.CONFIG_PATH.read_text().startswith("# NeptuneMemory configuration")

    def test_round_trip(self):
        original = {"supervisor": {"max_workers": 16, "worker_agent": "Test",
                                   "worker_options": "--foo"}}
        save_config(original)
        assert load_config() == original


class TestEnsureDefaults:
    def test_empty_config_gets_all_defaults(self):
        cfg = {}
        assert ensure_defaults(cfg) is True
        assert cfg["supervisor"] == _DEFAULTS["supervisor"]

    def test_existing_values_not_overwritten(self):
        cfg = {"supervisor": {"max_workers": 32}}
        assert ensure_defaults(cfg) is True
        assert cfg["supervisor"]["max_workers"] == 32

    def test_full_config_no_change(self):
        """A config holding every published key is left untouched. Built
        from _DEFAULTS so adding a key cannot silently skip this check."""
        import copy
        cfg = copy.deepcopy(_DEFAULTS)
        cfg["supervisor"]["max_workers"] = 32
        assert ensure_defaults(cfg) is False

    def test_kiro_section_added_to_old_config(self):
        """Pre-2.38.1 config.yaml (supervisor only) gains kiro: additively."""
        cfg = {"supervisor": {"max_workers": 32}}
        assert ensure_defaults(cfg) is True
        assert cfg["kiro"] == {"disable_builtin_memory": True}
        assert cfg["supervisor"]["max_workers"] == 32

    def test_invalid_section_is_not_replaced(self):
        cfg = {"supervisor": "broken"}
        with pytest.raises(ConfigError):
            ensure_defaults(cfg)
        assert cfg == {"supervisor": "broken"}


class TestUnpublishedDefaults:
    """Feature gates default off without being written to config.yaml, so a
    later release can flip the default for every install that never set it."""

    @pytest.mark.parametrize("getter, section", [
        (get_mca_config, "mca"),
        (get_output_steering_config, "output_steering"),
    ])
    def test_enabled_defaults_false(self, getter, section):
        assert getter()["enabled"] is False
        assert _UNPUBLISHED_DEFAULTS[section]["enabled"] is False

    def test_ensure_defaults_never_writes_enabled(self):
        cfg = {}
        ensure_defaults(cfg)
        for section in _UNPUBLISHED_DEFAULTS:
            assert "enabled" not in cfg.get(section, {})

    def test_setup_round_trip_does_not_pin_enabled(self):
        """bin/setup's sequence: load, ensure_defaults, save. The file it
        writes must not carry the gate."""
        cfg = load_config()
        ensure_defaults(cfg)
        save_config(cfg)
        assert "enabled" not in config_mod.CONFIG_PATH.read_text()

    @pytest.mark.parametrize("getter, section", [
        (get_mca_config, "mca"),
        (get_output_steering_config, "output_steering"),
    ])
    def test_explicit_operator_value_wins(self, getter, section):
        _write(f"{section}:\n  enabled: true\n")
        assert getter()["enabled"] is True

    def test_nothing_mca_or_output_steering_is_published(self):
        """Design §9.1: every key is unpublished, so bin/setup freezes
        nothing into installs while the experiment runs."""
        assert "mca" not in _DEFAULTS and "output_steering" not in _DEFAULTS
        cfg = load_config()
        ensure_defaults(cfg)
        save_config(cfg)
        text = config_mod.CONFIG_PATH.read_text()
        assert "mca" not in text and "output_steering" not in text

    def test_critics_default_all(self):
        assert get_mca_config()["critics"] == [
            "domain_expert", "formal_spec", "ibis_connections"]

    def test_only_documented_keys(self):
        from neptune_memory.config import _RULES
        assert set(_RULES["mca"]) == {"enabled", "critics"}
        assert set(_RULES["output_steering"]) == {"enabled"}


class TestFeatureSectionValidation:
    @pytest.mark.parametrize("text, needle", [
        ("mca:\n  enabled: yes please\n", "mca.enabled="),
        ("mca:\n  enabled: 1\n", "mca.enabled=1"),
        ("mca:\n  critics: formal_spec\n", "mca.critics='formal_spec'"),
        ("mca:\n  critics: [lens_x]\n", "mca.critics=['lens_x']"),
        ("mca:\n  critics: [formal_spec, formal_spec]\n", "mca.critics="),
        ("mca:\n  critics: [1]\n", "mca.critics=[1]"),
        ("mca:\n  critics:\n", "mca.critics is blank"),
        ("output_steering:\n  enabled: 1\n", "output_steering.enabled=1"),
        ("output_steering:\n  enabled:\n", "output_steering.enabled is blank"),
    ])
    def test_invalid_is_an_error_naming_it(self, text, needle):
        _write(text)
        with pytest.raises(ConfigError) as ei:
            validate_config(load_config())
        assert needle in str(ei.value)

    @pytest.mark.parametrize("critics", [
        [], ["domain_expert"], ["ibis_connections", "formal_spec"],
        ["domain_expert", "formal_spec", "ibis_connections"]])
    def test_valid_critics_accepted(self, critics):
        _write("mca:\n  enabled: true\n  critics: " + json.dumps(critics) + "\n")
        cfg = get_mca_config()
        assert cfg == {"enabled": True, "critics": critics}

    def test_retired_keys_are_ignored_not_errors(self):
        """A dev install that ran an earlier build of this branch may carry
        the retired keys; they must not break config loading."""
        _write("mca:\n  enabled: true\n  cooldown_seconds: 5\n"
               "output_steering:\n  enabled: true\n  every_n_turns: 0\n")
        assert get_mca_config()["enabled"] is True
        assert get_output_steering_config()["enabled"] is True
        # ...and have no effect: cadence is a code constant (§9.3), in
        # turns.
        from neptune_memory.steering import (
            MCA_MIN_TURNS_BETWEEN, _read_mca_tempo)
        import neptune_memory.steering as st
        orig = st._MCA_TEMPO_PATH
        st._MCA_TEMPO_PATH = str(config_mod.CONFIG_DIR / "absent.json")
        try:
            tempo = _read_mca_tempo(get_mca_config())
        finally:
            st._MCA_TEMPO_PATH = orig
        assert "cooldown_seconds" not in tempo
        assert tempo["min_turns_between"] == MCA_MIN_TURNS_BETWEEN
        assert tempo["enabled"] is True

    @pytest.mark.parametrize("raw, key, want", [
        ({"min_turns_between": False}, "min_turns_between", None),  # bool rejected
        ({"min_turns_between": 0}, "min_turns_between", None),      # < 1 rejected
        ({"min_turns_between": -3}, "min_turns_between", None),
        ({"min_turns_between": "5"}, "min_turns_between", None),
        ({"min_turns_between": 5}, "min_turns_between", 5),
        ({"enabled": False}, "enabled", True),     # ignored: config.yaml is the only switch
    ])
    def test_legacy_tempo_file_types(self, raw, key, want):
        import neptune_memory.steering as st
        f = config_mod.CONFIG_DIR / ".mca-tempo.json"
        f.write_text(json.dumps(raw))
        orig = st._MCA_TEMPO_PATH
        st._MCA_TEMPO_PATH = str(f)
        try:
            tempo = st._read_mca_tempo({"enabled": True})
        finally:
            st._MCA_TEMPO_PATH = orig
        if want is None:
            want = st.MCA_MIN_TURNS_BETWEEN
        assert tempo[key] == want and type(tempo[key]) is type(want)

    @pytest.mark.parametrize("cooldown", [600, 0, True, "x"])
    def test_legacy_tempo_cooldown_seconds_is_ignored_with_one_warning(
            self, cooldown, monkeypatch):
        """cooldown_seconds is retired (no wall-clock cadence):
        a legacy .mca-tempo.json that still sets it loads, the key has no
        effect, and the process says so once."""
        import neptune_memory.steering as st
        f = config_mod.CONFIG_DIR / ".mca-tempo.json"
        f.write_text(json.dumps({"cooldown_seconds": cooldown, "min_turns_between": 4}))
        monkeypatch.setattr(st, "_MCA_TEMPO_PATH", str(f))
        monkeypatch.setattr(st, "_mca_retired_warned", set())
        said = []
        monkeypatch.setattr(st, "_diag", said.append)
        for _ in range(3):
            tempo = st._read_mca_tempo({"enabled": True})
            assert "cooldown_seconds" not in tempo
            assert tempo["min_turns_between"] == 4
        assert len(said) == 1 and "cooldown_seconds" in said[0] and "ignored" in said[0]

    def test_the_default_mca_cadence_is_turns(self):
        """A non-zero turn gate and no wall-clock constant."""
        import neptune_memory.steering as st
        assert type(st.MCA_MIN_TURNS_BETWEEN) is int and st.MCA_MIN_TURNS_BETWEEN >= 1
        assert not hasattr(st, "MCA_COOLDOWN_SECONDS")
        assert "cooldown_seconds" not in st._MCA_TEMPO_DEFAULTS
