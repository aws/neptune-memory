# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Control center: ``neptune-memory doctor``.

In-process (so network and crontab are monkeypatched away) against a temp
HOME. Nothing here reaches a graph: graph rows are either ``--offline`` or a
faked ``pkgcli.preflight``.
"""

from __future__ import annotations

import json
import os

import pytest

from _control_env import cc_env  # noqa: F401  (pytest fixture)

from neptune_memory.control import doctor, output, pkgcli, registry, services


@pytest.fixture(autouse=True)
def _offline_host(monkeypatch):
    monkeypatch.setattr(services, "read_crontab", lambda: "")


def _run(capsys, **opts) -> tuple[int, str]:
    rc = doctor.cmd_doctor(doctor.default_opts(**opts))
    return rc, capsys.readouterr().out


def _rows(**opts) -> list:
    return doctor.collect(doctor.default_opts(**opts))


def _by_name(rows, name):
    return [r for r in rows if r["name"] == name]


def test_default_opts_complete_and_validated():
    o = doctor.default_opts(offline=True)
    assert vars(o) == {"json": False, "offline": True, "fix": False, "yes": False, "graph": "",
                       "all_graphs": False, "section": "", "no_kirocrew": False, "verbose": False}
    with pytest.raises(TypeError):
        doctor.default_opts(bogus=1)


def test_json_shape(cc_env, capsys):
    rc, out = _run(capsys, json=True, offline=True, no_kirocrew=True)
    doc = json.loads(out)
    assert doc["schema"] == 1 and set(doc) >= {"ok", "checks", "counts"}
    assert rc == (0 if doc["ok"] else 1)
    assert set(doc["counts"]) == {"ok", "warn", "error", "skip"}
    sections = {r["section"] for r in doc["checks"]}
    assert {"install", "config", "graphs", "bindings", "services", "environment"} <= sections
    for r in doc["checks"]:
        assert set(r) >= {"name", "section", "status", "ok", "detail", "remedy"}
        assert r["status"] in ("ok", "warn", "error", "skip")
    assert not any(r["section"] == "harness:kirocrew" for r in doc["checks"])


def test_collect_prints_nothing(cc_env, capsys):
    _rows(offline=True, section="config")
    assert capsys.readouterr().out == ""


def test_exit_codes_warn_vs_error(cc_env, capsys, monkeypatch):
    monkeypatch.setattr(doctor, "collect", lambda o: [output.check("a", output.WARN, section="x"),
                                                      output.check("b", output.OK, section="x")])
    rc, out = _run(capsys)
    assert rc == 0 and "1 warning" in out
    monkeypatch.setattr(doctor, "collect", lambda o: [output.check("a", output.ERROR, section="x")])
    rc, out = _run(capsys, json=True)
    assert rc == 1 and json.loads(out)["ok"] is False


def test_offline_skips_network(cc_env, monkeypatch):
    registry.add_graph("loc", {"graph_id": "local", "endpoint_url": "http://localhost:1"})

    def boom(*a, **k):
        raise AssertionError("network check ran under --offline")

    monkeypatch.setattr(pkgcli, "preflight", boom)
    monkeypatch.setattr(doctor, "checkout_freshness", boom)
    rows = _rows(offline=True)
    assert _by_name(rows, "freshness")[0]["status"] == "skip"
    assert _by_name(rows, "loc")[0]["status"] == "skip"


def test_graph_preflight_rows_and_remedies(cc_env, monkeypatch):
    # A real (non-`local`) graph id: the local test graph runs no AWS checks.
    registry.add_graph("loc", {"graph_id": "g-example013", "verified_at": "2026-01-01T00:00:00Z"})
    monkeypatch.setattr(pkgcli, "preflight", lambda e: {
        "ok": False, "checks": [{"name": "profile", "ok": True, "detail": "default chain"},
                                {"name": "graph", "ok": False, "detail": "ExpiredTokenException: expired"}],
        "human_steps": [{"command": "aws sso login", "why": "SSO session expired"}]})
    rows = _rows(section="graphs")
    assert _by_name(rows, "loc: profile")[0]["status"] == "ok"
    g = _by_name(rows, "loc: graph")[0]
    assert g["status"] == "error" and "aws sso login" in g["remedy"]


def test_no_graph_is_a_warning(cc_env):
    rows = _rows(section="graphs")
    assert rows[0]["status"] == "warn" and "setup" in rows[0]["remedy"]


def test_polluted_partition_detection(cc_env):
    base = cc_env.home / ".local" / "share" / "neptune-memory"
    bad = base / "dispatch" / "g-abc NEPTUNE_MEMORY_AWS_PROFILE=x "
    bad.mkdir(parents=True)
    (base / "dispatch" / "localhost_32769").mkdir()
    (base / "episodes" / "g-ok").mkdir(parents=True)
    (base / "telemetry").mkdir()
    (base / "telemetry" / "upload-cursors.json").write_text("{}")  # files are not partitions
    row = _by_name(_rows(section="config"), "partition dirs")[0]
    assert row["status"] == "warn"
    assert row["paths_found"] == [str(bad)]


def test_environment_warnings(cc_env, monkeypatch, tmp_path):
    monkeypatch.setenv("NEPTUNE_GRAPH_ID", "g-envonly")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    junk = tmp_path / "junk"
    junk.mkdir()
    monkeypatch.setenv("NEPTUNE_MEMORY_HOME", str(junk))
    rows = {r["name"]: r for r in _rows(section="environment")}
    assert rows["NEPTUNE_GRAPH_ID"]["status"] == "warn"
    assert rows["NEPTUNE_GRAPH_ID"]["remedy"] == "neptune-memory graph import"
    assert rows["AWS_DEFAULT_REGION"]["status"] == "warn"
    assert rows["NEPTUNE_MEMORY_HOME"]["status"] == "warn"


def test_binding_states(cc_env, monkeypatch, tmp_path):
    registry.add_graph("loc", {"graph_id": "local", "endpoint_url": "http://localhost:1"})
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)

    def state():
        return _rows(section="bindings")[0]

    r = state()
    assert r["status"] == "warn" and "memory is OFF" in r["detail"] and "unbound" in r["detail"]
    registry.bind(str(work), "S-00000abc", "loc")
    # A binding no harness acts on is not "memory ON".
    r = state()
    assert r["status"] == "warn" and "no harness is bound" in r["detail"]
    registry.record_harness("claude-code", {"targets": {"user": {}}})
    r = state()
    assert r["status"] == "ok" and "memory is ON" in r["detail"] and "claude-code" in r["detail"]
    registry._write_scope_file(str(work), "scope/S-000089ab")  # changed behind our back
    assert "no longer matches" in state()["detail"]
    other = tmp_path / "other"
    other.mkdir()
    registry._write_scope_file(str(other), "scope/S-000089ab")  # nobody recorded it
    monkeypatch.chdir(other)
    r = state()
    assert r["status"] == "warn" and "untrusted" in r["detail"]


def test_adapter_import_error_becomes_error_row(cc_env, monkeypatch):
    from neptune_memory.control import adapters

    real_get = adapters.get

    def fake_get(name):
        if name == "tmux":
            raise ImportError("harness adapter tmux failed to load: boom")
        return real_get(name)

    monkeypatch.setattr(adapters, "get", fake_get)
    monkeypatch.setattr(adapters, "names", lambda: ["tmux"])
    rows = [r for r in _rows(section="harnesses") if r["section"] != "harness"]  # minus the auto-bind summary
    assert rows == [r for r in rows if r["section"] == "harness:tmux"]
    assert rows[0]["status"] == "error" and "boom" in rows[0]["detail"]


def test_kirocrew_skipped_with_flag(cc_env, monkeypatch):
    from neptune_memory.control import adapters

    seen = []
    monkeypatch.setattr(adapters, "names", lambda: ["kirocrew"])
    monkeypatch.setattr(adapters, "get", lambda n: seen.append(n))
    rows = _rows(section="harnesses", no_kirocrew=True)
    assert [r for r in rows if r["section"] != "harness"] == [] and seen == []


def test_contributor_exception_is_one_error_row(cc_env, monkeypatch):
    monkeypatch.setattr(services, "doctor_rows", lambda: 1 / 0)
    rows = _rows(section="services")
    assert any(r["status"] == "error" and "ZeroDivisionError" in r["detail"] for r in rows)


def _fixable(monkeypatch):
    monkeypatch.setattr(doctor, "collect", lambda o: [
        output.check("control dir", output.WARN, "missing", section="config", fix="control_dir")])


def test_fix_refuses_without_tty(cc_env, capsys, monkeypatch):
    _fixable(monkeypatch)
    monkeypatch.setattr(doctor, "_tty", lambda: False)
    rc = doctor.cmd_doctor(doctor.default_opts(fix=True))
    cap = capsys.readouterr()
    assert rc == 2
    assert "would:" in cap.out and "create" in cap.out
    assert "--yes" in cap.err
    assert not cc_env.control_dir.exists()


def test_fix_json_refusal_still_emits_one_json_document(cc_env, capsys, monkeypatch):
    """--json --fix without --yes and no TTY keeps stdout one JSON doc."""
    _fixable(monkeypatch)
    monkeypatch.setattr(doctor, "_tty", lambda: False)
    rc = doctor.cmd_doctor(doctor.default_opts(fix=True, json=True))
    cap = capsys.readouterr()
    assert rc == 2
    doc = json.loads(cap.out)
    assert doc["ok"] is False and "--yes" in doc["error"]
    assert [f["id"] for f in doc["planned"]] == ["control_dir"]
    assert doc["fixes"] == []
    assert not cc_env.control_dir.exists()


def test_fix_with_yes_applies(cc_env, capsys, monkeypatch):
    _fixable(monkeypatch)
    monkeypatch.setattr(doctor, "_tty", lambda: False)
    doctor.cmd_doctor(doctor.default_opts(fix=True, yes=True, json=True))
    cap = capsys.readouterr()
    assert cc_env.control_dir.is_dir()
    assert oct(cc_env.control_dir.stat().st_mode & 0o777) == "0o700"
    doc = json.loads(cap.out)
    assert doc["fixes"] == [{"id": "control_dir", "ok": True, "detail": str(cc_env.control_dir)}]


def test_fix_plan_launchers_and_repoint():
    rows = [output.check("launcher x", output.WARN, section="install", fix="launchers"),
            output.check("agents", output.WARN, remedy="neptune-memory harness refresh kiro-cli --repoint-only",
                         section="harness:kiro-cli")]
    ids = [f["id"] for f in doctor.plan_fixes(rows)]
    assert ids == ["launchers", "repoint:kiro-cli"]
    assert doctor.plan_fixes([output.check("launcher x", output.OK, fix="launchers")]) == []


def test_cli_doctor_offline_subprocess(cc_env):
    """The real launcher end to end (no network: --offline, no kirocrew)."""
    r = cc_env.run_cli(["doctor", "--json", "--offline", "--no-kirocrew", "--section", "config"],
                       env_extra={"PATH": os.environ.get("PATH", "")})
    doc = json.loads(r.stdout)
    assert r.returncode in (0, 1) and doc["schema"] == 1
    assert {c["section"] for c in doc["checks"]} == {"config"}


def test_doctor_git_calls_are_hardened(cc_env, tmp_path, monkeypatch):
    """Doctor's _git ran plain `git -C root`, so a planted
    checkout's core.fsmonitor or hooks would run on every doctor. Every call
    now carries the control center's git hardening and GIT_TERMINAL_PROMPT=0."""
    bindir, log = tmp_path / "fakebin", tmp_path / "git.log"
    bindir.mkdir()
    fake = bindir / "git"
    fake.write_text("#!/bin/sh\n{ printf 'ARGV'; printf ' [%s]' \"$@\"; "
                    "printf ' PROMPT=%s\\n' \"$GIT_TERMINAL_PROMPT\"; } >> " + str(log) + "\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.delenv("GIT_TERMINAL_PROMPT", raising=False)
    root = tmp_path / "checkout"
    root.mkdir()
    doctor.checkout_freshness(root)
    lines = log.read_text().splitlines()
    assert lines
    want = "[-c] [core.fsmonitor=] [-c] [core.hooksPath=/dev/null] [-c] [protocol.file.allow=never]"
    for line in lines:
        assert f"[-C] [{root}] {want} " in line, line
        assert line.endswith("PROMPT=0"), line


def _no_venv_install_rows(monkeypatch, *, launchers_present: bool) -> list:
    from neptune_memory.control import paths

    root = paths.checkout_root()
    monkeypatch.setattr(paths, "venv_python", lambda r: None)
    monkeypatch.setattr(doctor.shutil, "which",
                        lambda n: str(root / "bin" / n) if launchers_present else None)
    return doctor._install_rows(doctor.default_opts(offline=True))  # noqa: SLF001


@pytest.mark.parametrize("launchers_present", [True, False])
def test_r18_every_doctor_fix_remedy_has_a_planned_fix_without_a_venv(cc_env, monkeypatch, launchers_present):
    """With no .venv the "install gap" row said `doctor --fix`,
    but plan_fixes has no venv fix, so --fix reported nothing to do."""
    rows = _no_venv_install_rows(monkeypatch, launchers_present=launchers_present)
    planned = doctor.plan_fixes(rows)
    for r in rows:
        if "doctor --fix" in str(r.get("remedy", "")):
            assert planned, f"{r['name']} says `doctor --fix` but plan_fixes plans nothing"
    gap = _by_name(rows, "install gap")[0]
    assert gap["status"] == output.WARN and "venv" in gap["detail"]
    assert gap["remedy"] == "neptune-memory setup"
