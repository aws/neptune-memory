# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Public cases of the maintenance pipeline added with edition hooks v4 (E3).

``test_admin.py`` is a statically baselined file whose case count is pinned,
so the cases E3 added for the public pipeline and the ``host_tooling`` seam
live here: the public credentials check (``aws sts get-caller-identity`` on
the configured profile, nothing written), the public preflight rows, the
neutral fixture edition that proves the app calls each hook in order and
honours its answers, and the fail-closed start.

The fixtures and helpers are test_admin.py's own (taken from that module, not
copied), so these cases run under exactly the same isolation: every case gets
the PUBLIC host tooling unless it asks for ``fixture_tooling``.

@module test_admin_host_tooling
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_admin as _base  # noqa: E402

# test_admin.py's autouse fixtures, so every case here is isolated the same way.
isolate = _base.isolate
stub_host_probes = _base.stub_host_probes
public_tooling = _base.public_tooling
fixture_tooling = _base.fixture_tooling

admin = _base.admin
nmcore = _base.nmcore
REAL_PREFLIGHT = _base.REAL_PREFLIGHT
REAL_TOOLING = _base.REAL_TOOLING
REAL_HOST_TOOLING = _base.REAL_HOST_TOOLING
HEALTHY = _base.HEALTHY
GOOD = _base.GOOD
_checkout_cfg = _base._checkout_cfg
_refuse_real_home = _base._refuse_real_home
_only_these_on_path = _base._only_these_on_path
_fake_python = _base._fake_python


class TestFreshInstallStopsAStaleSupervisor:
    def test_stop_supervisor_runs_before_the_clone(self, tmp_path, monkeypatch):
        order = []

        def fake_run(argv, cwd=None, env_extra=None, **kw):
            order.append(argv[1])
            return 0, ""

        monkeypatch.setattr(admin, "_run", fake_run)
        monkeypatch.setattr(admin, "_which", lambda n: f"/usr/bin/{n}")
        monkeypatch.setattr(admin, "_resolve_bin", lambda n: f"/usr/bin/{n}")
        monkeypatch.setattr(admin, "_update_code", lambda cfg, *a, **k: True)
        monkeypatch.setattr(admin, "_step", lambda label: True)
        monkeypatch.setattr(admin, "_say", lambda *a, **k: None)
        monkeypatch.setattr(admin, "store_source_clone", lambda: str(tmp_path / "store"))
        monkeypatch.setattr(nmcore, "stop_supervisor", lambda gid: order.append(f"stop:{gid}") or {"ok": True, "stopped": True, "detail": "d"})
        target = tmp_path / "t"
        target.mkdir()
        assert admin._fresh_install({"install_path": str(target), "graph_id": "g-xyz"}) is True
        assert "stop:g-xyz" in order and order.index("stop:g-xyz") < order.index("clone")



# ============================================================================
# Edition hooks v4 (task E3): the public pipeline, and the host_tooling seam
# ============================================================================


def _fake_aws(bindir: Path, arn: str = "arn:aws:iam::123456789012:user/example", code: int = 0,
              err: str = "") -> Path:
    """An ``aws`` CLI stand-in that answers ``sts get-caller-identity``."""
    bindir.mkdir(parents=True, exist_ok=True)
    aws = bindir / "aws"
    body = f"echo '{err}' >&2\nexit {code}\n" if code else f"echo '{arn}'\n"
    aws.write_text("#!/bin/sh\necho \"$@\" >> \"$(dirname \"$0\")/argv.log\"\n" + body, encoding="utf-8")
    aws.chmod(0o755)
    return aws


class TestPublicCredentialsCheck:
    """The public credentials step checks the profile and writes nothing."""

    @pytest.fixture
    def said(self, monkeypatch):
        lines = []
        monkeypatch.setattr(admin, "_say", lines.append)
        monkeypatch.setattr(admin, "_step", lambda name: True)
        return lines

    def test_validate_needs_only_a_profile(self):
        assert admin.validate({"aws_profile": "dev"}, "credentials") == ""
        assert admin.validate({"aws_profile": "dev", "account_id": "", "iam_role": ""}, "fresh") == ""
        assert "profile" in admin.validate({"aws_profile": ""}, "credentials")
        # A value that is set is still checked before it reaches anything.
        assert "12 digits" in admin.validate({"aws_profile": "dev", "account_id": "12"}, "credentials")

    def test_the_aws_cli_answers_and_nothing_is_written(self, tmp_path, monkeypatch, said):
        aws = _fake_aws(tmp_path / "bin")
        monkeypatch.setattr(admin, "_which", lambda n: str(aws) if n == "aws" else "")
        aws_dir = Path(os.path.expanduser("~/.aws"))
        before = sorted(aws_dir.rglob("*")) if aws_dir.exists() else []
        assert admin._ensure_credentials({"aws_profile": "dev", "aws_region": "us-west-2"}) is True
        assert any("resolves to arn:aws:iam::123456789012:user/example" in s for s in said)
        argv = (tmp_path / "bin" / "argv.log").read_text().split()
        assert argv == ["sts", "get-caller-identity", "--profile", "dev", "--query", "Arn",
                        "--output", "text"]
        after = sorted(aws_dir.rglob("*")) if aws_dir.exists() else []
        assert before == after

    def test_the_chains_own_error_is_shown(self, tmp_path, monkeypatch, said):
        aws = _fake_aws(tmp_path / "bin", code=255,
                        err="The config profile (dev) could not be found")
        monkeypatch.setattr(admin, "_which", lambda n: str(aws) if n == "aws" else "")
        assert admin._ensure_credentials({"aws_profile": "dev"}) is False
        assert any("could not be found" in s for s in said)

    def test_without_the_cli_the_checkout_venv_answers(self, tmp_path, monkeypatch, said):
        root = tmp_path / "co"
        venv_py = root / ".venv" / "bin" / "python3"
        venv_py.parent.mkdir(parents=True)
        venv_py.write_text("", encoding="utf-8")
        monkeypatch.setattr(admin, "_which", lambda n: "")
        monkeypatch.setattr(admin, "_resolve_root", lambda cfg: str(root))
        ran = []

        def fake_run(argv, **kw):
            ran.append(list(argv))
            return 0, json.dumps({"Arn": "arn:aws:sts::123456789012:assumed-role/r/s",
                                  "Account": "123456789012"})

        monkeypatch.setattr(admin, "_run", fake_run)
        assert admin._ensure_credentials({"aws_profile": "dev"}) is True
        assert ran[0][:3] == [str(venv_py), "-I", "-c"] and ran[0][-1] == "dev"

    def test_the_venv_probe_really_runs_and_reports_a_missing_boto3(self, tmp_path, monkeypatch, said):
        """The real snippet on an interpreter without boto3 (``-I`` keeps the
        suite's own site-packages out): strict fails, Fresh install defers."""
        root = tmp_path / "co"
        venv_py = root / ".venv" / "bin" / "python3"
        venv_py.parent.mkdir(parents=True)
        venv_py.write_text(f"#!/bin/sh\nexec {sys.executable} -S \"$@\"\n", encoding="utf-8")
        venv_py.chmod(0o755)
        monkeypatch.setattr(admin, "_which", lambda n: "")
        monkeypatch.setattr(admin, "_resolve_root", lambda cfg: str(root))
        assert admin._ensure_credentials({"aws_profile": "dev"}) is False
        assert any("boto3 is not installed" in s for s in said)
        said.clear()
        assert admin._ensure_credentials({"aws_profile": "dev"}, strict=False) is True
        assert any("bin/setup checks the profile next" in s for s in said)

    def test_no_cli_and_no_venv(self, monkeypatch, said):
        monkeypatch.setattr(admin, "_which", lambda n: "")
        monkeypatch.setattr(admin, "_resolve_root", lambda cfg: "")
        assert admin._ensure_credentials({"aws_profile": "dev"}) is False
        assert any("install the AWS CLI" in s for s in said)
        assert admin._ensure_credentials({"aws_profile": "dev"}, strict=False) is True


class TestPublicPreflight:
    @pytest.fixture
    def host(self, tmp_path, monkeypatch):
        monkeypatch.setattr(admin, "preflight", REAL_PREFLIGHT, raising=False)
        monkeypatch.setattr(admin, "_host_os", lambda *a: "macos")
        state = {"bins": {}, "pythons": [("/p/python3.12", dict(HEALTHY))]}
        monkeypatch.setattr(admin, "_which", lambda n: state["bins"].get(n, ""))
        monkeypatch.setattr(admin, "_scan_pythons", lambda: list(state["pythons"]))
        monkeypatch.setattr(admin, "_uv", lambda: "", raising=False)
        monkeypatch.setattr(admin, "store_source_clone", lambda: "", raising=False)
        monkeypatch.setattr(nmcore, "DEFAULT_WORKSPACE", str(tmp_path / "no-checkout"))
        return state

    @staticmethod
    def _rows(report):
        return {c["name"]: c for c in report["checks"]}

    def test_no_store_clone_blocks_with_a_git_clone_fix(self, host):
        rows = self._rows(admin.preflight("checkout", {}))
        assert rows["source"]["blocking"] and "git" in rows["source"]["fix"]

    def test_a_store_clone_needs_git(self, host, monkeypatch):
        monkeypatch.setattr(admin, "store_source_clone", lambda: "/store/clone")
        host["bins"] = {"git": "/usr/bin/git"}
        report = admin.preflight("fresh", {})
        assert report["ok"] is True
        assert set(self._rows(report)) == {"aws_cli", "git", "python"}

    def test_a_missing_aws_cli_only_warns(self, host, tmp_path):
        rows = self._rows(admin.preflight("credentials", _checkout_cfg(tmp_path)))
        assert rows["aws_cli"]["ok"] is False and rows["aws_cli"]["blocking"] is False
        # No venv is built for the public check, so no python row either.
        assert set(rows) == {"aws_cli", "checkout"}

    def test_a_bare_host_reports_every_public_gap_and_nothing_runs(self, host, tmp_path, monkeypatch):
        host["pythons"] = []
        ran = []
        monkeypatch.setattr(admin, "_run", lambda argv, **kw: ran.append(argv) or (0, ""))
        admin._reset_for_test()
        assert admin.start("fresh", {"aws_profile": "dev"})["ok"] is True
        for _ in range(250):
            job = admin.current()
            if job and job["status"] != "running":
                break
            time.sleep(0.02)
        text = "\n".join(job["lines"])
        assert job["status"] == "failed"
        for gap in ("✗ python:", "✗ source:", "⚠ aws_cli:"):
            assert gap in text, text
        assert ran == []


class TestHostToolingHooks:
    """The app calls each ``host_tooling`` hook in order and honours it
    (neutral fixture edition, ``fixture_tooling``)."""

    def _wait(self):
        for _ in range(250):
            job = admin.current()
            if job and job["status"] != "running":
                return job
            time.sleep(0.02)
        raise AssertionError("job did not finish")

    def test_an_edition_that_vends_needs_the_account_and_role(self, fixture_tooling):
        assert "12 digits" in admin.validate({"aws_profile": "dev"}, "credentials")
        assert "role" in admin.validate({"aws_profile": "dev", "account_id": "123456789012",
                                         "iam_role": ""}, "fresh")
        assert admin.validate(GOOD, "credentials") == ""

    def test_providers_come_from_the_edition(self, fixture_tooling):
        assert admin.validate({**GOOD, "aws_provider": "example-idp"}) == ""
        assert admin.validate({**GOOD, "aws_provider": ""}) == ""
        assert "example-idp" in admin.validate({**GOOD, "aws_provider": "other"})

    def test_fresh_calls_preflight_checkout_credentials_in_order(self, fixture_tooling, tmp_path,
                                                                monkeypatch):
        monkeypatch.setattr(admin, "preflight", REAL_PREFLIGHT, raising=False)
        monkeypatch.setattr(admin, "_scan_pythons", lambda: [("/p/python3.12", dict(HEALTHY))])
        monkeypatch.setattr(admin, "_update_code", lambda cfg, *a, **k: True)
        monkeypatch.setattr(admin, "store_source_clone", lambda: "")
        cfg = {**GOOD, "install_path": str(tmp_path / "new")}
        admin._reset_for_test()
        assert admin.start("fresh", cfg)["ok"] is True
        job = self._wait()
        assert job["status"] == "done", job["lines"]
        names = [c[0] for c in fixture_tooling["calls"]]
        assert names == ["preflight", "create_checkout", "ensure_credentials"]
        host = fixture_tooling["calls"][0][2]
        assert host["workspace"] == str(tmp_path / "new") and host["checkout"] == ""
        assert callable(host["which"])
        assert fixture_tooling["calls"][1][1] == str(tmp_path / "new")
        io_keys = ["checkout", "clone_from_store", "create_venv", "last_json", "run", "say",
                   "step", "store_clone", "which"]
        assert fixture_tooling["calls"][1][2] == io_keys
        assert fixture_tooling["calls"][2][1] == io_keys
        assert any("example-idp credentials ready" in line for line in job["lines"])

    def test_an_edition_row_blocks_the_job(self, fixture_tooling, monkeypatch):
        monkeypatch.setattr(admin, "preflight", REAL_PREFLIGHT, raising=False)
        monkeypatch.setattr(admin, "_scan_pythons", lambda: [("/p/python3.12", dict(HEALTHY))])
        fixture_tooling["rows"] = [{"name": "example-login", "ok": False, "blocking": True,
                                    "detail": "signed out", "fix": "example-login --refresh"}]
        admin._reset_for_test()
        assert admin.start("credentials", GOOD)["ok"] is True
        job = self._wait()
        text = "\n".join(job["lines"])
        assert job["status"] == "failed"
        assert "✗ example-login: signed out" in text and "fix: example-login --refresh" in text
        assert [c[0] for c in fixture_tooling["calls"]] == ["preflight"]

    def test_edition_rows_come_first(self, fixture_tooling, tmp_path):
        fixture_tooling["rows"] = [{"name": "example-login", "ok": True, "blocking": False,
                                    "detail": "ok", "fix": ""}]
        report = REAL_PREFLIGHT("update", {"install_path": str(tmp_path / "x")})
        assert report["checks"][0]["name"] == "example-login"

    @pytest.mark.parametrize("bad", [
        "not a list",
        [{"name": "x"}],
        [{"name": "x", "ok": True, "blocking": False, "detail": "", "fix": "", "extra": 1}],
    ])
    def test_a_malformed_edition_answer_is_one_blocking_row(self, fixture_tooling, bad):
        fixture_tooling["tooling"]["preflight"] = lambda mode, cfg: bad
        report = REAL_PREFLIGHT("update", {})
        row = report["checks"][0]
        assert row["name"] == "edition" and row["blocking"] and report["ok"] is False

    def test_a_raising_edition_preflight_blocks(self, fixture_tooling):
        def boom(mode, cfg):
            raise RuntimeError("companion bug")

        fixture_tooling["tooling"]["preflight"] = boom
        row = REAL_PREFLIGHT("update", {})["checks"][0]
        assert row["name"] == "edition" and "companion bug" in row["detail"]

    def test_a_raising_hook_fails_the_step_not_the_gateway(self, fixture_tooling, monkeypatch):
        said = []
        monkeypatch.setattr(admin, "_say", said.append)

        def boom(cfg, io):
            raise ValueError("bad io")

        fixture_tooling["tooling"]["ensure_credentials"] = boom
        assert admin._ensure_credentials(GOOD) is False
        assert any("edition ensure_credentials failed (ValueError: bad io)" in s for s in said)

    def test_a_failed_checkout_hook_stops_fresh_install(self, fixture_tooling, tmp_path, monkeypatch):
        fixture_tooling["checkout"] = False
        monkeypatch.setattr(admin, "_say", lambda line: None)
        monkeypatch.setattr(admin, "_update_code", lambda cfg: pytest.fail("must not run"))
        assert admin._fresh_install({"install_path": str(tmp_path / "n")}) is False

    def test_the_workspace_marker_makes_a_non_empty_dir_a_target(self, fixture_tooling, tmp_path):
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "notes.txt").write_text("x", encoding="utf-8")
        assert "not empty" in admin._checkout_target_refusal({"install_path": str(ws)})
        (ws / "example.workspace").write_text("", encoding="utf-8")
        assert admin._checkout_target_refusal({"install_path": str(ws)}) == ""

    def test_checkout_layouts_resolve_either_spelling(self, fixture_tooling, tmp_path):
        ws = tmp_path / "ws"
        pkg = ws / "pkgs" / "NeptuneMemory"
        (pkg / "bin").mkdir(parents=True)
        (pkg / "bin" / "setup").write_text("x", encoding="utf-8")
        assert admin._resolve_root({"install_path": str(ws)}) == str(pkg)
        assert admin._resolve_root({"install_path": str(pkg)}) == str(pkg)
        assert nmcore.workspace_root({"install_path": str(pkg)}) == str(ws)

    def test_the_public_tree_has_no_layouts(self, tmp_path):
        ws = tmp_path / "ws"
        pkg = ws / "pkgs" / "NeptuneMemory"
        (pkg / "bin").mkdir(parents=True)
        (pkg / "bin" / "setup").write_text("x", encoding="utf-8")
        assert admin._resolve_root({"install_path": str(ws)}) == ""
        assert nmcore.workspace_root({"install_path": str(pkg)}) == str(pkg)

    def test_bin_dirs_are_searched_after_path(self, fixture_tooling, monkeypatch):
        monkeypatch.setenv("PATH", "/usr/bin")
        monkeypatch.setattr(admin, "_EXTRA_BIN_DIRS", ())
        monkeypatch.setattr(admin.os.path, "expanduser", lambda p: p.replace("~", "/h"))
        assert admin._search_path() == "/usr/bin:/h/.example-tools/bin"

    def test_a_python_in_a_tool_managers_payload_is_never_a_base(self, fixture_tooling, tmp_path,
                                                                 monkeypatch):
        payload = Path(os.path.expanduser("~/.example-tools/tools/py/1.0/bin"))
        _refuse_real_home(payload)
        _only_these_on_path(monkeypatch, payload)
        _fake_python(payload / "python3.12", 3, 12)
        assert admin._find_python() == ""

    def test_the_public_tree_keeps_such_a_python(self, tmp_path, monkeypatch):
        payload = Path(os.path.expanduser("~/.example-tools/tools/py/1.0/bin"))
        _refuse_real_home(payload)
        _only_these_on_path(monkeypatch, payload)
        py = _fake_python(payload / "python3.12", 3, 12)
        assert admin._find_python() == str(py)


class TestFailClosed:
    """An app tree whose companion cannot load runs no Maintenance job."""

    def test_start_refuses_before_any_thread(self, monkeypatch):
        from nmcore.edition import EditionUnavailable

        def unavailable():
            raise EditionUnavailable("companion import failed")

        monkeypatch.setattr(admin, "_tooling", unavailable)
        monkeypatch.setattr(admin.threading, "Thread",
                            lambda **kw: pytest.fail("must not start a job thread"))
        for mode in admin.MODES:
            res = admin.start(mode, GOOD)
            assert res["ok"] is False and "companion import failed" in res["error"]

    def test_the_real_accessor_raises_rather_than_answering_public(self, monkeypatch):
        """admin._tooling reads nmcore.host_tooling, which reads the tree
        context: a load failure propagates, it is never turned into ``{}``."""
        from nmcore import edition

        def broken(*a, **k):
            raise edition.EditionUnavailable("contract_version 3 != 4")

        # Put back the real accessors public_tooling replaced.
        monkeypatch.setattr(admin, "_tooling", REAL_TOOLING)
        monkeypatch.setattr(nmcore, "host_tooling", REAL_HOST_TOOLING)
        monkeypatch.setattr(edition, "tree_context", broken)
        with pytest.raises(edition.EditionUnavailable):
            admin._tooling()
        # Read-only probes fall back to the public answer instead.
        assert nmcore.discover_profile() == ""
        assert nmcore.checkout_layouts() == ()


class TestDiscoverProfile:
    """Seed-time profile discovery goes through ``host_tooling()["discover_profile"]``.

    The public tree knows no profile and reads nothing to find one; an edition
    answers through the hook, and a hook that misbehaves is ``""``.
    """

    def test_the_public_tree_discovers_nothing_and_reads_nothing(self, tmp_path, monkeypatch):
        cfg = tmp_path / "config"
        cfg.write_text("[profile nm-graph]\ncredential_process = /co/bin/helper print\n",
                       encoding="utf-8")
        monkeypatch.setenv("AWS_CONFIG_FILE", str(cfg))
        monkeypatch.setattr(_base.subprocess, "run",
                            lambda *a, **k: pytest.fail("the public tree must not run anything"))
        assert nmcore.discover_profile() == ""

    def test_the_editions_answer_is_adopted(self, fixture_tooling):
        calls = []
        fixture_tooling["tooling"]["discover_profile"] = lambda: calls.append(1) or "example-graph"
        assert nmcore.discover_profile() == "example-graph"
        assert calls == [1]

    @pytest.mark.parametrize("answer", [None, 7, ["example-graph"]])
    def test_a_non_string_answer_is_empty(self, fixture_tooling, answer):
        fixture_tooling["tooling"]["discover_profile"] = lambda: answer
        assert nmcore.discover_profile() == ""

    def test_a_raising_hook_is_empty(self, fixture_tooling):
        def boom():
            raise OSError("no crontab binary")

        fixture_tooling["tooling"]["discover_profile"] = boom
        assert nmcore.discover_profile() == ""
