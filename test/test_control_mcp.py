# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``neptune-memory mcp catalog|list|add|remove`` (neptune_memory/control/mcpmgmt.py).

Everything runs against the throwaway HOME of ``_control_env``: fake
``~/.kiro/agents``, fake KiroCrew home, fake config.yaml. The probe tests start
a tiny real MCP server (``FAKE_SERVER``) so the whole path — nmbridge child,
``mcp_catalog.probe_command``, tools/list gating — is exercised for real.
"""

from __future__ import annotations

import fcntl
import json
import os
import stat
import sys
from pathlib import Path

import pytest

from _control_env import REPO, cc_env  # noqa: F401  (pytest fixture)
from neptune_memory.control import cli, fsutil, mcpmgmt, nmbridge

FAKE_SERVER = """#!{py}
import json, sys
TOOLS = {tools!r}
for line in sys.stdin:
    try:
        msg = json.loads(line)
    except ValueError:
        continue
    if "id" not in msg:
        continue
    if msg.get("method") == "initialize":
        res = {{"protocolVersion": "2024-11-05", "capabilities": {{}}, "serverInfo": {{"name": "fake", "version": "1"}}}}
    elif msg.get("method") == "tools/list":
        res = {{"tools": [{{"name": t, "inputSchema": {{"type": "object"}}}} for t in TOOLS]}}
    else:
        res = {{}}
    sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": msg["id"], "result": res}}) + "\\n")
    sys.stdout.flush()
"""


def _server(tmp_path: Path, tools=("get_thing", "list_things", "delete_thing"), name="fake-mcp",
            dump: Path | None = None) -> str:
    """A fake MCP server; with *dump*, it writes its environment there as JSON
    the moment it starts (proof that it was spawned, and with what env)."""
    p = tmp_path / "bin" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    text = FAKE_SERVER.format(py=sys.executable, tools=list(tools))
    if dump is not None:
        shebang, rest = text.split("\n", 1)
        text = (f"{shebang}\nimport json as _j, os as _o\n"
                f"open({str(dump)!r}, 'w').write(_j.dumps(dict(_o.environ)))\n{rest}")
    p.write_text(text)
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return str(p)


def _agent(env, name="NeptuneMemory", **doc) -> Path:
    d = env.home / ".kiro" / "agents"
    d.mkdir(parents=True, exist_ok=True)
    base = {"name": name, "tools": ["fs_read"], "allowedTools": ["fs_read"], "mcpServers": {}}
    base.update(doc)
    p = d / f"{name}.json"
    p.write_text(json.dumps(base, indent=2))
    return p


def _worker_options(env, value):
    cfg = env.home / ".neptune-memory"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "config.yaml").write_text(f"graph_id: local\nsupervisor:\n  enabled: true\n  worker_options: {value}\n")


def _run(*argv) -> int:
    return cli.main(["mcp", *argv])


def _doc(p: Path) -> dict:
    return json.loads(p.read_text())


# ------------------------------------------------------------------ validation


class TestValidation:
    @pytest.mark.parametrize("name", ["ok-name", "a", "A.b_c-9", "x" * 64])
    def test_good_names(self, name):
        assert mcpmgmt.validate_name(name) == name

    @pytest.mark.parametrize("name", ["", "-lead", "has space", "x" * 65, "ok\n", "a:b", "neptune-memory"])
    def test_bad_names_including_trailing_newline_and_reserved(self, name):
        with pytest.raises(mcpmgmt.McpError):
            mcpmgmt.validate_name(name)

    def test_command_must_be_absolute_executable(self, tmp_path):
        with pytest.raises(mcpmgmt.McpError):
            mcpmgmt.validate_command("cat")
        with pytest.raises(mcpmgmt.McpError):
            mcpmgmt.validate_command("/bin/cat\n")
        f = tmp_path / "noexec"
        f.write_text("x")
        f.chmod(0o600)
        with pytest.raises(mcpmgmt.McpError):
            mcpmgmt.validate_command(str(f))
        assert mcpmgmt.validate_command("/bin/cat") == "/bin/cat"

    @pytest.mark.parametrize("arg", ["a\nb", "x\x00", "end\n"])
    def test_args_reject_nul_and_newline(self, arg):
        with pytest.raises(mcpmgmt.McpError):
            mcpmgmt.validate_arg(arg)

    @pytest.mark.parametrize("bad", ["a\tb", "\x1b[31mred", "bell\x07", "bs\x08", "del\x7f", "\x1f"])
    def test_args_and_command_reject_every_c0_control_and_del(self, bad):
        """Tab, ESC, BEL, BS and DEL passed `_no_ctl` into the
        agent JSON and plan output (terminal-escape injection)."""
        with pytest.raises(mcpmgmt.McpError, match="invalid argument"):
            mcpmgmt.validate_arg(bad)
        with pytest.raises(mcpmgmt.McpError, match="invalid command"):
            mcpmgmt.validate_command("/bin/cat" + bad)
        assert mcpmgmt.validate_arg("plain --flag=x y") == "plain --flag=x y"

    @pytest.mark.parametrize("key", ["LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "PYTHONPATH", "PYTHONSTARTUP",
                                     "NODE_OPTIONS", "BASH_ENV", "ENV", "AWS_ENDPOINT_URL",
                                     "AWS_ENDPOINT_URL_S3", "NEPTUNE_GRAPH_ID", "NEPTUNE_MEMORY_SCOPE_ID"])
    def test_denylisted_env_keys(self, key):
        with pytest.raises(mcpmgmt.McpError, match="not allowed"):
            mcpmgmt.validate_env(key, "x")

    @pytest.mark.parametrize("key", ["NODE_PATH", "GCONV_PATH", "LOCPATH", "HOSTALIASES", "TERMINFO",
                                     "PERL5LIB", "RUBYOPT", "JAVA_TOOL_OPTIONS", "CLASSPATH",
                                     "GIT_SSH_COMMAND", "GIT_EXEC_PATH"])
    def test_r24_loader_and_runtime_search_path_keys_are_denied(self, key):
        """The stored env is used on every real launch, and these
        keys change which code the server or its children load or run."""
        with pytest.raises(mcpmgmt.McpError, match=f"env key {key} is not allowed"):
            mcpmgmt.validate_env(key, "/tmp/evil")
        assert mcpmgmt.validate_env("NODE_ENV", "production") == ("NODE_ENV", "production")

    @pytest.mark.parametrize("key", ["PATH", "IFS"])
    def test_path_and_ifs_are_denied_and_named(self, key):
        """PATH picks the binaries a server's children run and
        IFS changes shell word splitting — both change what code runs."""
        with pytest.raises(mcpmgmt.McpError, match=f"env key {key} is not allowed"):
            mcpmgmt.validate_env(key, "/tmp/evil")
        assert mcpmgmt.validate_env("PATHLIKE_ALIAS", "x") == ("PATHLIKE_ALIAS", "x")  # exact keys only

    @pytest.mark.parametrize("key", ["lower", "1LEAD", "A-B", "OK\n"])
    def test_malformed_env_keys(self, key):
        with pytest.raises(mcpmgmt.McpError):
            mcpmgmt.validate_env(key, "x")

    def test_env_values(self):
        assert mcpmgmt.validate_env("SLACK_ALIAS", "me") == ("SLACK_ALIAS", "me")
        for bad in ("a\nb", "trailing\n", "x" * 1025, "nul\x00"):
            with pytest.raises(mcpmgmt.McpError):
                mcpmgmt.validate_env("OK_KEY", bad)
        assert mcpmgmt.parse_env_pairs(["A_B=x=y"]) == {"A_B": "x=y"}
        with pytest.raises(mcpmgmt.McpError):
            mcpmgmt.parse_env_pairs(["NOEQUALS"])

    @pytest.mark.parametrize("bad", ["\x1b[31mred", "bell\x07", "del\x7f", "a\tb", "bs\x08"])
    def test_env_values_reject_every_c0_control_and_del(self, cc_env, bad):
        """Env values only refused NUL/CR/LF, so ESC, BEL and
        DEL reached the agent JSON and the plan output like command/args did
        before c3 #1 (terminal-escape injection)."""
        with pytest.raises(mcpmgmt.McpError, match="invalid value for OK_KEY") as ei:
            mcpmgmt.validate_env("OK_KEY", bad)
        assert ei.value.usage and "control characters" in str(ei.value)
        p = _agent(cc_env)
        before = p.read_bytes()
        assert _run("add", "--name", "srv", "--command", "/bin/cat", "--no-probe", "--yes",
                    "--env", f"OK_KEY={bad}") == 2
        assert p.read_bytes() == before

    @pytest.mark.parametrize("tool", ["get_x", "a.b-c"])
    def test_read_tool_ok(self, tool):
        assert mcpmgmt.validate_read_tool(tool) == tool

    @pytest.mark.parametrize("tool", ["", "a b", "x\n", "@srv/tool", "x" * 129])
    def test_read_tool_bad(self, tool):
        with pytest.raises(mcpmgmt.McpError):
            mcpmgmt.validate_read_tool(tool)

    def test_reserved_server_name_via_cli(self, cc_env):
        _agent(cc_env)
        assert _run("add", "--name", "neptune-memory", "--command", "/bin/cat", "--no-probe", "--yes") == 2

    def test_no_probe_forbids_read_tool(self, cc_env):
        _agent(cc_env)
        assert _run("add", "--name", "srv", "--command", "/bin/cat", "--no-probe", "--read-tool", "x",
                    "--yes", "--allow-unattended") == 2


class TestWorkerOptions:
    def test_default_when_absent(self, cc_env):
        assert mcpmgmt.worker_options() == "--trust-all-tools"

    def test_reads_the_nested_scalar(self, cc_env):
        _worker_options(cc_env, "'--trust-tools=fs_read'")
        assert mcpmgmt.worker_options() == "--trust-tools=fs_read"

    def test_other_section_key_is_not_read(self, cc_env):
        p = cc_env.home / ".neptune-memory"
        p.mkdir(parents=True)
        (p / "config.yaml").write_text("index:\n  worker_options: nope\nsupervisor:\n  enabled: true\n")
        assert mcpmgmt.worker_options() == "--trust-all-tools"


    @staticmethod
    def _config(env, body: str) -> None:
        cfg = env.home / ".neptune-memory"
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / "config.yaml").write_text("graph_id: local\nsupervisor:\n  enabled: true\n" + body)

    @pytest.mark.parametrize("yaml_available", [True, False])
    def test_block_scalar_trust_all_is_seen(self, cc_env, monkeypatch, yaml_available):
        """B-4: the raw token after the colon ('>-') must never stand in for the value."""
        if not yaml_available:
            monkeypatch.setitem(sys.modules, "yaml", None)  # import yaml -> ImportError
        self._config(cc_env, "  worker_options: >-\n    --trust-all-tools\n")
        assert "--trust-all-tools" in mcpmgmt.worker_options().split()
        self._config(cc_env, "  worker_options:\n    --trust-all-tools\n")  # bare key, value below
        assert "--trust-all-tools" in mcpmgmt.worker_options().split()

    def test_fallback_reader_fails_closed_on_what_it_cannot_parse(self, cc_env, monkeypatch):
        monkeypatch.setitem(sys.modules, "yaml", None)
        for value in (">-\n    --trust-tools=fs_read\n", "*anchor\n", "[a, b]\n", "!!str x\n"):
            self._config(cc_env, f"  worker_options: {value}")
            assert mcpmgmt.worker_options() == "--trust-all-tools", value
        self._config(cc_env, "  worker_options: '--trust-tools=fs_read'\n")
        assert mcpmgmt.worker_options() == "--trust-tools=fs_read"

    def test_fallback_reader_keeps_a_quoted_hash(self, cc_env, monkeypatch):
        """' #' starts a comment only outside quotes."""
        monkeypatch.setitem(sys.modules, "yaml", None)
        self._config(cc_env, "  worker_options: '--flag=a #b'  # trailing comment\n")
        assert mcpmgmt.worker_options() == "--flag=a #b"
        self._config(cc_env, '  worker_options: "--x #y"\n')
        assert mcpmgmt.worker_options() == "--x #y"
        self._config(cc_env, "  worker_options: --trust-tools=fs_read  # unquoted comment\n")
        assert mcpmgmt.worker_options() == "--trust-tools=fs_read"

    def test_yaml_reader_reads_a_folded_safe_value(self, cc_env):
        self._config(cc_env, "  worker_options: >-\n    --trust-tools=fs_read\n")
        assert mcpmgmt.worker_options() == "--trust-tools=fs_read"

    def test_worker_agent_setting(self, cc_env):
        assert mcpmgmt.worker_agent() == "NeptuneMemory"
        self._config(cc_env, "  worker_agent: MyWorker\n")
        assert mcpmgmt.worker_agent() == "MyWorker"

    @pytest.mark.parametrize("yaml_available", [True, False])
    def test_readers_agree_on_nested_and_direct_keys(self, cc_env, monkeypatch, yaml_available):
        """Only a DIRECT child of `supervisor:` is the setting; a
        nested `worker_options` must not change the --trust-all-tools gate."""
        if not yaml_available:
            monkeypatch.setitem(sys.modules, "yaml", None)  # import yaml -> ImportError
        self._config(cc_env, "  nested:\n    worker_options: --trust-tools=fs_read\n"
                             "    worker_agent: Nested\n")
        assert mcpmgmt._supervisor_setting("worker_options") is None
        assert mcpmgmt.worker_options() == "--trust-all-tools"
        assert mcpmgmt.worker_agent() == "NeptuneMemory"
        self._config(cc_env, "  nested:\n    worker_options: --nested\n"
                             "  worker_options: --trust-tools=fs_read\n")
        assert mcpmgmt._supervisor_setting("worker_options") == "--trust-tools=fs_read"
        assert mcpmgmt.worker_options() == "--trust-tools=fs_read"


# ------------------------------------------------------------- add / remove


class TestAddRemove:
    def test_add_leaves_a_non_object_mcpservers_alone(self, cc_env, tmp_path):
        """An agent file whose mcpServers is not an object (a
        hand-edited list, say) had it replaced by {name: entry}, destroying
        what was there. That file is skipped and left untouched, as the
        kiro-cli and Claude Code adapters do, both at plan time and when the
        locked re-read finds it so."""
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        nm = _agent(cc_env)
        odd = _agent(cc_env, "NeptuneMemoryOdd")
        doc = _doc(odd)
        doc["mcpServers"] = ["hand", "edited"]
        odd.write_text(json.dumps(doc))
        before = odd.read_text()
        assert _run("add", "--name", "fake", "--command", server, "--yes") == 0
        assert odd.read_text() == before
        assert _doc(nm)["mcpServers"]["fake"]["command"] == server
        rec = cc_env.control_json()["services"]["mcp"]["fake"]
        assert [Path(a).name for a in rec["agents"]] == ["NeptuneMemory.json"]
        # The locked re-read in _apply_add guards it too (a file that turned
        # odd between plan and lock).
        spec = {"name": "other", "entry": {"command": server, "args": []}, "read_tools": []}
        done = mcpmgmt._apply_add(spec, [odd], backup=None)
        assert odd.read_text() == before and str(odd) not in done["agents"]

    def test_probe_gates_read_tools_and_allowed_rules(self, cc_env, tmp_path):
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        nm = _agent(cc_env)
        star = _agent(cc_env, "NeptuneMemoryStar", tools=["*"])
        bare = _agent(cc_env, "NeptuneMemoryBare")
        bare_doc = _doc(bare)
        del bare_doc["tools"], bare_doc["allowedTools"]
        bare.write_text(json.dumps(bare_doc))

        # Not advertised → refused before any write.
        assert _run("add", "--name", "fake", "--command", server, "--read-tool", "nope", "--yes") == 2
        assert "fake" not in _doc(nm)["mcpServers"]

        assert _run("add", "--name", "fake", "--command", server, "--read-tool", "get_thing",
                    "--read-tool", "list_things", "--yes") == 0
        d = _doc(nm)
        assert d["mcpServers"]["fake"] == {"command": server, "args": []}
        assert d["tools"] == ["fs_read", "@fake"]
        assert d["allowedTools"] == ["fs_read", "@fake/get_thing", "@fake/list_things"]
        assert "@fake" not in d["allowedTools"]  # never the bare ref
        s = _doc(star)
        assert s["tools"] == ["*"]  # '*' already covers it
        b = _doc(bare)
        assert "tools" not in b and "allowedTools" not in b  # never created
        assert b["mcpServers"]["fake"]["command"] == server

        rec = cc_env.control_json()["services"]["mcp"]["fake"]
        assert rec["entry"] == {"command": server, "args": []}
        assert sorted(Path(a).name for a in rec["agents"]) == sorted(
            ["NeptuneMemory.json", "NeptuneMemoryStar.json", "NeptuneMemoryBare.json"])
        assert [Path(a).name for a in rec["tools_ref_added"]] == ["NeptuneMemory.json"]
        # allowedTools exists on NeptuneMemory and NeptuneMemoryStar ('*' only skips the tools ref)
        assert {Path(k).name: v for k, v in rec["allowed_added"].items()} == {
            "NeptuneMemory.json": ["@fake/get_thing", "@fake/list_things"],
            "NeptuneMemoryStar.json": ["@fake/get_thing", "@fake/list_things"]}

        # A user edit beside ours survives the removal.
        d["allowedTools"].append("@fake/delete_thing")
        nm.write_text(json.dumps(d))
        assert _run("remove", "fake", "--yes") == 0
        d = _doc(nm)
        assert "fake" not in d["mcpServers"]
        assert d["tools"] == ["fs_read"]
        assert d["allowedTools"] == ["fs_read", "@fake/delete_thing"]
        assert "fake" not in _doc(star)["mcpServers"] and _doc(star)["tools"] == ["*"]
        assert "fake" not in cc_env.control_json()["services"].get("mcp", {})

    def test_foreign_same_name_is_refused(self, cc_env, tmp_path):
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        nm = _agent(cc_env, mcpServers={"fake": {"command": "/usr/bin/other", "args": []}})
        before = nm.read_bytes()
        assert _run("add", "--name", "fake", "--command", server, "--yes") == 1
        assert nm.read_bytes() == before
        assert "mcp" not in cc_env.control_json().get("services", {})

    def test_remove_leaves_an_entry_changed_since_we_wrote_it(self, cc_env, tmp_path):
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        nm = _agent(cc_env)
        assert _run("add", "--name", "fake", "--command", server, "--yes") == 0
        d = _doc(nm)
        d["mcpServers"]["fake"]["args"] = ["--edited"]
        nm.write_text(json.dumps(d))
        assert _run("remove", "fake", "--yes") == 1
        assert _doc(nm)["mcpServers"]["fake"]["args"] == ["--edited"]
        assert "fake" in cc_env.control_json()["services"]["mcp"]

    def test_remove_unknown_name(self, cc_env):
        assert _run("remove", "never-added", "--yes") == 1

    def test_remove_keeps_the_record_for_an_agent_it_cannot_read(self, cc_env, tmp_path):
        """A file skipped for a read error was dropped
        from the record when nothing else was left, orphaning our entry in it
        (``left`` came from matching "changed" in the skip reason)."""
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        nm = _agent(cc_env)
        other = _agent(cc_env, name="NeptuneMemoryStar", tools=["*"])
        assert _run("add", "--name", "fake", "--command", server, "--yes") == 0
        nm.write_text("{ not json")
        assert _run("remove", "fake", "--yes") == 1
        assert "fake" not in _doc(other)["mcpServers"]
        rec = cc_env.control_json()["services"]["mcp"]["fake"]
        assert [Path(a).name for a in rec["agents"]] == ["NeptuneMemory.json"]
        assert [Path(a).name for a in rec["tools_ref_added"]] == ["NeptuneMemory.json"]
        nm.write_text(json.dumps({"name": "NeptuneMemory", "tools": ["fs_read", "@fake"],
                                  "mcpServers": {"fake": rec["entry"]}}))
        assert _run("remove", "fake", "--yes") == 0  # once it is readable again, it is reversed
        assert "fake" not in _doc(nm)["mcpServers"] and "@fake" not in _doc(nm)["tools"]
        assert "fake" not in cc_env.control_json()["services"].get("mcp", {})

    def test_remove_with_a_write_failure_keeps_that_file_recorded(self, cc_env, tmp_path, monkeypatch, capsys):
        """An OSError writing one agent during `mcp remove`
        escaped as a traceback mid-loop, so the registry was never updated
        for the files already reverted."""
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        nm = _agent(cc_env)
        other = _agent(cc_env, name="NeptuneMemoryStar")
        assert _run("add", "--name", "fake", "--command", server, "--yes") == 0
        real_write = fsutil.atomic_write_text

        def flaky(path, doc, **kw):
            if Path(path).name == "NeptuneMemory.json":
                raise PermissionError(13, "Permission denied", str(path))
            return real_write(path, doc, **kw)

        monkeypatch.setattr(fsutil, "atomic_write_text", flaky)
        assert _run("remove", "fake", "--yes") == 1
        assert "could not write" in capsys.readouterr().err
        assert "fake" in _doc(nm)["mcpServers"] and "fake" not in _doc(other)["mcpServers"]
        rec = cc_env.control_json()["services"]["mcp"]["fake"]
        assert [Path(a).name for a in rec["agents"]] == ["NeptuneMemory.json"]
        monkeypatch.setattr(fsutil, "atomic_write_text", real_write)
        assert _run("remove", "fake", "--yes") == 0
        assert "fake" not in _doc(nm)["mcpServers"]

    def test_remove_counts_only_the_agent_files_it_changed(self, cc_env, tmp_path, capsys):
        """A recorded agent file that no longer held anything of
        ours was counted in "removed NAME from N agent(s)" though it was not
        written. It is still dropped from the record, but not counted."""
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        nm = _agent(cc_env)
        other = _agent(cc_env, name="NeptuneMemoryStar")
        assert _run("add", "--name", "fake", "--command", server, "--yes") == 0
        other.write_text(json.dumps({"name": "NeptuneMemoryStar"}))  # ours removed by hand
        before = other.read_bytes()
        capsys.readouterr()
        assert _run("remove", "fake", "--yes") == 0
        assert "removed fake from 1 agent(s)" in capsys.readouterr().out
        assert "fake" not in _doc(nm)["mcpServers"] and other.read_bytes() == before
        assert "fake" not in cc_env.control_json()["services"].get("mcp", {})

    def test_remove_drops_an_agent_file_that_is_gone(self, cc_env, tmp_path):
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        nm = _agent(cc_env)
        assert _run("add", "--name", "fake", "--command", server, "--yes") == 0
        nm.unlink()
        assert _run("remove", "fake", "--yes") == 0
        assert "fake" not in cc_env.control_json()["services"].get("mcp", {})

    def test_remove_keeps_a_symlinked_agent_whose_target_is_missing(self, cc_env, tmp_path):
        """A dangling symlink (dotfiles repo moved,
        volume unmounted) read as "missing", so the record was dropped and our
        entry orphaned when the target came back."""
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        real = tmp_path / "dotfiles" / "NeptuneMemory.json"
        real.parent.mkdir()
        real.write_text(json.dumps({"name": "NeptuneMemory", "tools": ["fs_read"], "mcpServers": {}}))
        nm = cc_env.home / ".kiro" / "agents" / "NeptuneMemory.json"
        nm.parent.mkdir(parents=True, exist_ok=True)
        nm.symlink_to(real)
        assert _run("add", "--name", "fake", "--command", server, "--yes") == 0
        moved = real.with_suffix(".away")
        real.rename(moved)  # the link now dangles
        assert _run("remove", "fake", "--yes") == 1
        rec = cc_env.control_json()["services"]["mcp"]["fake"]
        assert [Path(a).name for a in rec["agents"]] == ["NeptuneMemory.json"]
        moved.rename(real)  # back: now it is reversed
        assert _run("remove", "fake", "--yes") == 0
        assert "fake" not in _doc(real)["mcpServers"]

    def test_trust_all_gate_requires_allow_unattended(self, cc_env, tmp_path, capsys):
        server = _server(tmp_path)
        nm = _agent(cc_env)  # no config.yaml → default --trust-all-tools
        assert _run("add", "--name", "fake", "--command", server, "--yes") == 1
        out = capsys.readouterr()
        assert "--allow-unattended" in out.err
        assert "fake" not in _doc(nm)["mcpServers"]
        assert _run("add", "--name", "fake", "--command", server, "--yes", "--allow-unattended") == 0
        assert "get_thing, list_things, delete_thing" in capsys.readouterr().out  # the probed tool list is shown
        assert "fake" in _doc(nm)["mcpServers"]

    def test_trust_all_gate_does_not_refuse_a_dry_run_or_a_no_op(self, cc_env, tmp_path, capsys):
        """The refusal guards a real write only. A --dry-run
        prints the plan (with the unattended warning) and exits 0; a re-add
        that changes nothing is "nothing to do", not a refusal."""
        server = _server(tmp_path)
        nm = _agent(cc_env)  # no config.yaml -> default --trust-all-tools
        before = nm.read_bytes()
        assert _run("add", "--name", "fake", "--command", server, "--dry-run") == 0
        out = capsys.readouterr()
        assert "refusing" not in out.err
        assert "will auto-run there without a prompt" in out.out  # the warning is still in the plan
        assert nm.read_bytes() == before
        assert _run("add", "--name", "fake", "--command", server, "--yes", "--allow-unattended") == 0
        after = nm.read_bytes()
        capsys.readouterr()
        assert _run("add", "--name", "fake", "--command", server, "--yes") == 0  # no-op: nothing to refuse
        assert "refusing" not in capsys.readouterr().err
        assert nm.read_bytes() == after

    def test_trust_all_gate_covers_the_configured_worker_agent(self, cc_env, tmp_path, capsys):
        """B-4: the gate is keyed on what workers actually run as, not only on
        NeptuneMemory* file names."""
        cfg = cc_env.home / ".neptune-memory"
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / "config.yaml").write_text("graph_id: local\nsupervisor:\n  enabled: true\n"
                                         "  worker_agent: MyWorker\n")
        server = _server(tmp_path)
        worker = _agent(cc_env, "MyWorker")
        assert _run("add", "--name", "fake", "--command", server, "--agents", "MyWorker*", "--yes") == 1
        assert "--allow-unattended" in capsys.readouterr().err
        assert "fake" not in _doc(worker)["mcpServers"]
        assert _run("add", "--name", "fake", "--command", server, "--agents", "MyWorker*", "--yes",
                    "--allow-unattended") == 0

    def test_trust_all_gate_skipped_for_non_nm_targets(self, cc_env, tmp_path):
        server = _server(tmp_path)
        other = _agent(cc_env, "MyAgent")
        assert _run("add", "--name", "fake", "--command", server, "--agents", "MyAgent*", "--yes") == 0
        assert "fake" in _doc(other)["mcpServers"]

    def test_unparseable_agent_is_never_overwritten(self, cc_env, tmp_path):
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        good = _agent(cc_env)
        broken = cc_env.home / ".kiro" / "agents" / "NeptuneMemoryBroken.json"
        broken.write_text("{not json")
        assert _run("add", "--name", "fake", "--command", server, "--yes") == 0
        assert broken.read_text() == "{not json"
        assert "fake" in _doc(good)["mcpServers"]

    def test_plan_shows_what_will_run(self, cc_env, tmp_path, capsys):
        """The confirmation named only the files it writes, not
        the command, args and env it will run. Env values stay hidden."""
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        _agent(cc_env)
        assert _run("add", "--name", "fake", "--command", server, "--arg=--port", "--arg", "9",
                    "--env", "FAKE_TOKEN=s3cr3t-value", "--dry-run") == 0
        out = capsys.readouterr().out
        assert f"runs: {server} --port 9" in out, out
        assert "env keys: FAKE_TOKEN" in out, out
        # Information, not a warning.
        lines = {ln.strip() for ln in out.splitlines()}
        assert f"runs: {server} --port 9" in lines and "env keys: FAKE_TOKEN" in lines, out
        assert "s3cr3t-value" not in out

    def test_dry_run_writes_nothing(self, cc_env, tmp_path):
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        nm = _agent(cc_env)
        before = nm.read_bytes()
        assert _run("add", "--name", "fake", "--command", server, "--dry-run") == 0
        assert nm.read_bytes() == before

    def test_without_yes_and_no_tty_refuses(self, cc_env, tmp_path):
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        nm = _agent(cc_env)
        before = nm.read_bytes()
        assert _run("add", "--name", "fake", "--command", server) == 2
        assert nm.read_bytes() == before

    def test_a_write_failure_records_the_agents_already_written(self, cc_env, tmp_path, monkeypatch, capsys):
        """A write failing part-way through `mcp add` escaped as a
        traceback and left the agents written before it unrecorded, so `mcp
        remove` could never reverse them."""
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        nm = _agent(cc_env)
        star = _agent(cc_env, name="NeptuneMemoryStar")
        star_before = star.read_bytes()
        real_write = fsutil.atomic_write_text

        def flaky(path, doc, **kw):
            if Path(path).name == "NeptuneMemoryStar.json":
                raise PermissionError(13, "Permission denied", str(path))
            return real_write(path, doc, **kw)

        monkeypatch.setattr(fsutil, "atomic_write_text", flaky)
        assert _run("add", "--name", "fake", "--command", server, "--yes") == 1
        assert "could not write" in capsys.readouterr().err
        assert "fake" in _doc(nm)["mcpServers"] and star.read_bytes() == star_before
        rec = cc_env.control_json()["services"]["mcp"]["fake"]
        assert [Path(a).name for a in rec["agents"]] == ["NeptuneMemory.json"]
        assert all(Path(f).name == "NeptuneMemory.json"
                   for f in list(rec["tools_ref_added"]) + list(rec["allowed_added"]))
        monkeypatch.setattr(fsutil, "atomic_write_text", real_write)
        assert _run("remove", "fake", "--yes") == 0
        assert "fake" not in _doc(nm)["mcpServers"]
        assert "fake" not in cc_env.control_json()["services"].get("mcp", {})

    def test_a_registry_failure_after_the_write_is_reported_not_raised(self, cc_env, tmp_path, monkeypatch,
                                                                       capsys):
        """`_record_add` raising after the agent files were
        written escaped as a traceback, leaving the entry live but unrecorded
        with no word on how to undo it."""
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        nm = _agent(cc_env)

        def broken(fn, **kw):
            raise mcpmgmt.registry.RegistryError("control.json: not a JSON object")

        monkeypatch.setattr(mcpmgmt.registry, "mutate", broken)
        assert _run("add", "--name", "fake", "--command", server, "--yes") == 1
        out = capsys.readouterr()
        assert "fake" in _doc(nm)["mcpServers"]
        assert "could not be recorded" in out.err and "not a JSON object" in out.err
        assert f"unrecorded: {nm}" in out.out and "mcpServers.fake" in out.out

    def test_a_registry_failure_during_remove_is_reported_not_raised(self, cc_env, tmp_path, monkeypatch,
                                                                     capsys):
        """`mcp remove` reverted the agent files, then an
        unguarded registry.mutate raised RegistryError as a traceback with the
        record stale. It is a one-line error naming the reverted files and
        the remedy, a non-zero exit, and a re-run converges."""
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        nm = _agent(cc_env)
        assert _run("add", "--name", "fake", "--command", server, "--yes") == 0
        real_mutate = mcpmgmt.registry.mutate

        def broken(fn, **kw):
            raise mcpmgmt.registry.RegistryError("control.json: not a JSON object")

        monkeypatch.setattr(mcpmgmt.registry, "mutate", broken)
        capsys.readouterr()
        assert _run("remove", "fake", "--yes") == 1
        out = capsys.readouterr()
        assert "Traceback" not in out.err
        assert "not a JSON object" in out.err and str(nm) in out.err, out.err
        assert "mcp remove fake" in out.err
        assert "fake" not in _doc(nm)["mcpServers"]  # the file was reverted
        assert "fake" in cc_env.control_json()["services"]["mcp"]  # the record is stale
        monkeypatch.setattr(mcpmgmt.registry, "mutate", real_mutate)
        before = nm.read_bytes()
        assert _run("remove", "fake", "--yes") == 0  # a re-run converges
        assert "fake" not in cc_env.control_json()["services"].get("mcp", {})
        assert nm.read_bytes() == before  # and nothing else changes

    def _race(self, monkeypatch, victims):
        """Make `_file_changes` see a foreign same-named entry, in the LOCKED
        pass only, for the agent files named in `victims`."""
        real = mcpmgmt._file_changes
        real_apply = mcpmgmt._apply_add

        def racing_apply(spec, files, backup):
            def locked_changes(doc, name, entry, read_tools):
                ch = real(doc, name, entry, read_tools)
                if doc.get("name") in victims:
                    ch = dict(ch, foreign=True)
                return ch

            monkeypatch.setattr(mcpmgmt, "_file_changes", locked_changes)
            try:
                return real_apply(spec, files, backup)
            finally:
                monkeypatch.setattr(mcpmgmt, "_file_changes", real)

        monkeypatch.setattr(mcpmgmt, "_apply_add", racing_apply)

    def test_every_target_raced_is_a_failure_and_records_nothing(self, cc_env, tmp_path, monkeypatch, capsys):
        """An all-raced pass printed 'added to 0 agent(s)',
        exited 0 and recorded an empty services.mcp.<name>."""
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        _agent(cc_env)
        _agent(cc_env, name="NeptuneMemoryStar")
        self._race(monkeypatch, {"NeptuneMemory", "NeptuneMemoryStar"})
        assert _run("add", "--name", "fake", "--command", server, "--yes") == 1
        out = capsys.readouterr()
        assert out.out.count("skipped ") == 2 and "not added to any agent" in out.err
        assert "fake" not in (cc_env.control_json().get("services") or {}).get("mcp", {})

    def test_a_partial_race_is_warned_and_only_the_written_agent_recorded(self, cc_env, tmp_path, monkeypatch,
                                                                          capsys):
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        nm = _agent(cc_env)
        _agent(cc_env, name="NeptuneMemoryStar")
        self._race(monkeypatch, {"NeptuneMemoryStar"})
        assert _run("add", "--name", "fake", "--command", server, "--yes") == 0
        out = capsys.readouterr().out
        assert "skipped " in out and "NeptuneMemoryStar.json" in out
        rec = cc_env.control_json()["services"]["mcp"]["fake"]
        assert [Path(a).name for a in rec["agents"]] == [Path(nm).name]

    def test_backup_taken_before_the_first_edit(self, cc_env, tmp_path):
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        nm = _agent(cc_env)
        before = nm.read_bytes()
        assert _run("add", "--name", "fake", "--command", server, "--yes") == 0
        saved = [p for p in (cc_env.control_dir / "backups").rglob("NeptuneMemory.json")]
        assert saved and saved[0].read_bytes() == before

    def test_kirocrew_wiring_lock_is_held_during_the_write(self, cc_env, tmp_path, monkeypatch):
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        _agent(cc_env)
        data = cc_env.kirocrew_home / "apps" / "neptune-memory" / "data"
        data.mkdir(parents=True)
        lock = data / ".wiring.lock"
        seen = {}
        real_write = fsutil.atomic_write_text

        def spy(path, doc, **kw):
            if not str(path).endswith("NeptuneMemory.json"):
                return real_write(path, doc, **kw)  # control.json etc.
            # A second open file description on the same lock must be refused
            # while mcp add holds it (flock is per open file description).
            fd = os.open(str(lock), os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen["held"] = False
                fcntl.flock(fd, fcntl.LOCK_UN)
            except BlockingIOError:
                seen["held"] = True
            finally:
                os.close(fd)
            return real_write(path, doc, **kw)

        monkeypatch.setattr(fsutil, "atomic_write_text", spy)
        assert _run("add", "--name", "fake", "--command", server, "--yes") == 0
        assert seen == {"held": True}


class TestReviewR15:
    """Rules for `mcp add`/`mcp remove`."""

    def test_dry_run_never_starts_the_server(self, cc_env, tmp_path, capsys):
        """A dry run must not run the user's server binary: its plan names the
        read tools a probed run would approve instead."""
        _worker_options(cc_env, '""')
        started = tmp_path / "started.json"
        server = _server(tmp_path, dump=started)
        nm = _agent(cc_env)
        before = nm.read_bytes()
        assert _run("add", "--name", "fake", "--command", server, "--read-tool", "get_thing", "--dry-run") == 0
        assert not started.exists(), "the dry run spawned the server"
        assert nm.read_bytes() == before
        out = capsys.readouterr().out
        assert "get_thing" in out and "dry run" in out

    def test_a_declined_confirmation_never_starts_the_server(self, cc_env, tmp_path, monkeypatch):
        from neptune_memory.control.adapters import base

        _worker_options(cc_env, '""')
        started = tmp_path / "started.json"
        server = _server(tmp_path, dump=started)
        nm = _agent(cc_env)
        before = nm.read_bytes()
        monkeypatch.setattr(base, "confirm", lambda plan, **kw: False)
        assert _run("add", "--name", "fake", "--command", server) == 2  # a refusal
        assert not started.exists(), "the server was spawned before the user confirmed"
        assert nm.read_bytes() == before

    def test_a_confirmed_run_probes_and_approves_only_advertised_tools(self, cc_env, tmp_path):
        _worker_options(cc_env, '""')
        started = tmp_path / "started.json"
        server = _server(tmp_path, dump=started)
        nm = _agent(cc_env)
        assert _run("add", "--name", "fake", "--command", server, "--read-tool", "get_thing", "--yes") == 0
        assert started.exists()
        assert _doc(nm)["allowedTools"] == ["fs_read", "@fake/get_thing"]

    def test_the_probed_server_gets_a_minimal_environment(self, cc_env, tmp_path, monkeypatch):
        """The probed server is still untrusted: it must not see the caller's
        credentials, only PATH/HOME/locale and the entry's own env."""
        _worker_options(cc_env, '""')
        for k in ("AWS_SECRET_ACCESS_KEY", "KIRO_API_KEY", "SLACK_BOT_TOKEN", "UNRELATED_AMBIENT"):
            monkeypatch.setenv(k, "leak-" + k.lower())
        monkeypatch.setenv("LANG", "en_US.UTF-8")
        started = tmp_path / "started.json"
        server = _server(tmp_path, dump=started)
        _agent(cc_env)
        assert _run("add", "--name", "fake", "--command", server, "--env", "MY_ENTRY_MODE=hello", "--yes") == 0
        seen = json.loads(started.read_text())
        for k in ("AWS_SECRET_ACCESS_KEY", "KIRO_API_KEY", "SLACK_BOT_TOKEN", "UNRELATED_AMBIENT"):
            assert k not in seen, k
        assert not any(v.startswith("leak-") for v in seen.values())
        assert seen.get("MY_ENTRY_MODE") == "hello"
        assert seen.get("PATH") == os.environ["PATH"] and seen.get("HOME") == os.environ["HOME"]
        assert seen.get("LANG") == "en_US.UTF-8"

    @pytest.mark.parametrize("pair,warned", [
        ("API_TOKEN=plainvalue123", True),
        ("DB_PASSWORD=hunter2hunter2", True),
        ("MY_CREDENTIALS=x1y2z3", True),
        ("MODE_X=" + "AKIA" + "IOSFODNN7EXAMPLE", True),  # split: no literal key in the tree
        ("ALIAS_X=" + "xox" + "b-1234-abcdefgh", True),
        ("ALIAS_X=ghp_abcdefghijklmn", True),
        ("ALIAS_X=github_pat_11ABCDEFG", True),
        ("BLOB_X=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLE", True),
        ("SLACK_ALIAS=jdoe42", False),
        ("SOME_DIR=/opt/homebrew/share/some-long-directory-name", False),
    ])
    def test_secret_looking_env_is_warned_and_never_echoed(self, cc_env, tmp_path, capsys, pair, warned):
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        nm = _agent(cc_env)
        key, value = pair.split("=", 1)
        assert _run("add", "--name", "fake", "--command", server, "--env", pair, "--yes") == 0
        assert _doc(nm)["mcpServers"]["fake"]["env"] == {key: value}  # a warning, not a refusal
        out = capsys.readouterr()
        text = out.out + out.err
        assert value not in text
        if warned:
            assert f"--env {key}" in text and "plaintext" in text
        else:
            assert "plaintext" not in text

    def test_add_and_remove_keep_the_agent_files_format(self, cc_env, tmp_path):
        """add/remove reformatted the user's agent file to 2-space indent and
        escaped non-ASCII text; they now keep its style, as the adapters do."""
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        d = cc_env.home / ".kiro" / "agents"
        d.mkdir(parents=True, exist_ok=True)
        nm = d / "NeptuneMemory.json"
        doc = {"name": "NeptuneMemory", "description": "Agent für Résumé 名前", "tools": ["fs_read"],
               "allowedTools": ["fs_read"], "mcpServers": {}}
        nm.write_text(json.dumps(doc, indent=4, ensure_ascii=False) + "\n", encoding="utf-8")
        mode = 0o640
        nm.chmod(mode)

        def _check():
            text = nm.read_text(encoding="utf-8")
            assert "Agent für Résumé 名前" in text and "\\u" not in text
            assert '\n    "name": "NeptuneMemory"' in text and text.endswith("\n")
            assert stat.S_IMODE(nm.stat().st_mode) == mode
            return text

        assert _run("add", "--name", "fake", "--command", server, "--yes") == 0
        text = _check()
        assert '\n        "fake": {' in text
        assert _run("remove", "fake", "--yes") == 0
        text = _check()
        assert "fake" not in json.loads(text)["mcpServers"]


# ----------------------------------------------------------------- catalog


class TestReviewR17:
    """A declined confirmation is a refusal, exit 2 (EX_USAGE),
    as everywhere else in the control center, not 1 ("failed")."""

    def test_r17_declined_add_exits_usage_and_changes_nothing(self, cc_env, tmp_path, monkeypatch, capsys):
        from neptune_memory.control.adapters import base

        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        nm = _agent(cc_env)
        before = nm.read_bytes()
        monkeypatch.setattr(base, "confirm", lambda plan, **kw: False)
        assert _run("add", "--name", "fake", "--command", server) == 2
        assert nm.read_bytes() == before
        assert "nothing changed" in capsys.readouterr().out

    def test_r17_declined_remove_exits_usage_and_changes_nothing(self, cc_env, tmp_path, monkeypatch, capsys):
        from neptune_memory.control.adapters import base

        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        nm = _agent(cc_env)
        assert _run("add", "--name", "fake", "--command", server, "--yes") == 0
        before = nm.read_bytes()
        monkeypatch.setattr(base, "confirm", lambda plan, **kw: False)
        assert _run("remove", "fake") == 2
        assert nm.read_bytes() == before
        assert "fake" in cc_env.control_json()["services"]["mcp"]


class TestCatalogPath:
    def _fake_bridge(self, monkeypatch, server, tools):
        cat = {"fake-cat": {"key": "fake-cat", "display_name": "Fake", "category": "comms",
                            "command": "fake-mcp", "args": ["--stdio"],
                            "env_keys": {"FAKE_MODE": "ro", "FAKE_ALIAS": None, "FAKE_SECRETISH": None},
                            "read_tools": ["get_thing", "gone_tool"]}}
        monkeypatch.setattr(nmbridge, "catalog", lambda **kw: {"ok": True, "result": cat})
        monkeypatch.setattr(nmbridge, "resolve", lambda key: {"ok": True, "result": server if key == "fake-cat" else ""})
        monkeypatch.setattr(nmbridge, "probe_command",
                            lambda c, a=(), **kw: {"ok": True, "result": {"started": True, "tools": list(tools), "error": ""}})

    def test_a_secret_looking_catalog_value_is_warned_and_never_echoed(self, cc_env, tmp_path, monkeypatch, capsys):
        """The plaintext-secret warning covered --env
        pairs only. A catalog pass-through copies a token-shaped value from the
        shell into the agent file too, and now gets the same warning."""
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        self._fake_bridge(monkeypatch, server, ["get_thing"])
        shaped = "Ab3dE9fGh2JkL7mN0pQr5StUv8WxYz1aB4cD6eF9"
        monkeypatch.setenv("FAKE_ALIAS", shaped)
        monkeypatch.delenv("FAKE_SECRETISH", raising=False)
        nm = _agent(cc_env)
        assert _run("add", "fake-cat", "--yes") == 0
        assert _doc(nm)["mcpServers"]["fake-cat"]["env"]["FAKE_ALIAS"] == shaped  # a warning, not a refusal
        out = capsys.readouterr()
        text = out.out + out.err
        assert shaped not in text
        assert "env FAKE_ALIAS (from the catalog entry or your shell)" in text and "plaintext" in text
        assert "FAKE_MODE" not in text.split("plaintext")[0].rsplit("\n", 1)[-1]

    def test_catalog_entry_resolved_and_read_tools_filtered_by_probe(self, cc_env, tmp_path, monkeypatch):
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        self._fake_bridge(monkeypatch, server, ["get_thing", "list_things"])
        monkeypatch.setenv("FAKE_ALIAS", "me")
        monkeypatch.setenv("FAKE_SECRETISH", "has spaces and $")
        nm = _agent(cc_env)
        assert _run("add", "fake-cat", "--read-tool", "list_things", "--yes") == 0
        d = _doc(nm)
        assert d["mcpServers"]["fake-cat"] == {"command": server, "args": ["--stdio"],
                                               "env": {"FAKE_MODE": "ro", "FAKE_ALIAS": "me"}}
        # catalog's gone_tool is not advertised → not approved
        assert d["allowedTools"] == ["fs_read", "@fake-cat/get_thing", "@fake-cat/list_things"]

    @pytest.mark.parametrize("pinned", [5, True, ["ro"], {"v": "ro"}])
    def test_a_non_string_env_keys_value_is_a_catalog_error(self, cc_env, tmp_path, monkeypatch, capsys, pinned):
        """An env_keys value is a pinned string or None
        (pass-through). Anything else is a malformed catalog, refused, never
        a pass-through that skips the secret-shape check."""
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        self._fake_bridge(monkeypatch, server, ["get_thing"])
        cat = nmbridge.catalog()["result"]
        cat["fake-cat"]["env_keys"] = {"FAKE_ODD": pinned}
        monkeypatch.setenv("FAKE_ODD", "has spaces and $")
        nm = _agent(cc_env)
        before = nm.read_bytes()
        assert _run("add", "fake-cat", "--yes") == 1
        err = capsys.readouterr().err
        assert "FAKE_ODD" in err and "catalog" in err
        assert nm.read_bytes() == before

    def test_unknown_or_uninstalled_catalog_key(self, cc_env, tmp_path, monkeypatch):
        self._fake_bridge(monkeypatch, "", [])
        _agent(cc_env)
        assert _run("add", "nope", "--yes") == 2
        assert _run("add", "fake-cat", "--yes") == 1  # resolves to ""

    def test_key_and_command_are_exclusive(self, cc_env, tmp_path, monkeypatch):
        self._fake_bridge(monkeypatch, _server(tmp_path), [])
        _agent(cc_env)
        assert _run("add", "fake-cat", "--command", "/bin/cat", "--yes") == 2

    def test_no_probe_approves_no_catalog_read_tool(self, cc_env, tmp_path, monkeypatch, capsys):
        """Approvals need the server's own
        tools/list, so --no-probe approves none, the catalog's read tools
        included, and says which ones a probed run would approve."""
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        self._fake_bridge(monkeypatch, server, ["get_thing"])
        probed = []
        monkeypatch.setattr(nmbridge, "probe_command", lambda c, a=(), **kw: probed.append(c) or {"ok": False})
        nm = _agent(cc_env)
        assert _run("add", "fake-cat", "--no-probe", "--yes") == 0
        d = _doc(nm)
        assert "fake-cat" in d["mcpServers"] and probed == []
        assert d["allowedTools"] == ["fs_read"]
        out = capsys.readouterr().out
        assert "--no-probe: no tool is pre-approved" in out and "get_thing, gone_tool" in out

    def test_catalog_command_json(self, cc_env, monkeypatch, capsys):
        monkeypatch.setattr(nmbridge, "catalog", lambda **kw: {"ok": True, "result": {"k": {"display_name": "K"}}})
        assert _run("catalog", "--json") == 0
        assert json.loads(capsys.readouterr().out)["catalog"] == {"k": {"display_name": "K"}}


class TestList:
    def test_owners(self, cc_env, tmp_path, capsys):
        _worker_options(cc_env, '""')
        server = _server(tmp_path)
        _agent(cc_env, mcpServers={
            "slack-mcp": {"command": "/x/slack-mcp", "args": []},
            "random": {"command": "/x/random", "args": []},
            "neptune-memory": {"command": "/py", "args": ["/x/nm-kirocrew-mcp-shim"]},
        })
        inv = cc_env.kirocrew_home / "apps" / "neptune-memory" / "data"
        inv.mkdir(parents=True)
        (inv / "mcp-servers.json").write_text(json.dumps({"servers": {"slack-mcp": {"entry": {}}}}))
        assert _run("add", "--name", "fake", "--command", server, "--yes") == 0
        capsys.readouterr()
        assert _run("list", "--json") == 0
        rows = {r["name"]: r for r in json.loads(capsys.readouterr().out)["servers"]}
        assert rows["fake"]["owner"] == "ours"
        assert rows["slack-mcp"]["owner"] == "kirocrew"
        assert rows["neptune-memory"]["owner"] == "kirocrew"
        assert rows["random"]["owner"] == "other"
        assert rows["fake"]["agents"] == 1


class TestBridgeForReal:
    """The real nmbridge child against the real nmcore (no network)."""

    def test_probe_command_lists_the_fake_servers_tools(self, cc_env, tmp_path):
        server = _server(tmp_path, tools=("a_tool", "b_tool"))
        res = nmbridge.probe_command(server, [])
        assert res["ok"], res
        assert res["result"]["started"] and res["result"]["tools"] == ["a_tool", "b_tool"]
        # the child's nmcore data dir is private, never the KiroCrew home
        assert (cc_env.state_dir / "neptune-memory" / "control" / "nmcore").is_dir()
        assert not (cc_env.kirocrew_home / "apps").exists()

    def test_catalog_has_records(self, cc_env):
        # The records come from the tree's edition, which may ship none: the
        # bridge must return exactly what nmcore answers in-process.
        sys.path.insert(0, str(Path(REPO) / "integrations" / "kirocrew"))
        try:
            from nmcore import mcp_catalog
        finally:
            sys.path.pop(0)
        res = nmbridge.catalog()
        assert res["ok"] and isinstance(res["result"], dict), res
        assert sorted(res["result"]) == sorted(mcp_catalog.catalog()), res

    def test_child_marker_follows_mark(self, cc_env, tmp_path, monkeypatch):
        """The child hard-coded "@@NMBRIDGE@@" while the parent
        parsed with `_MARK`, so changing `_MARK` silently broke every call.
        The replacement marker carries `%` and braces like the template does."""
        monkeypatch.setattr(nmbridge, "_MARK", "@@NM%s{x}'\"BRIDGE2@@")
        server = _server(tmp_path, tools=("a_tool",))
        res = nmbridge.probe_command(server, [])
        assert res["ok"], res
        assert res["result"]["tools"] == ["a_tool"]

    def test_failure_is_a_dict_not_a_raise(self, cc_env, monkeypatch):
        monkeypatch.setattr(nmbridge, "app_root", lambda: None)
        assert nmbridge.catalog() == {"ok": False, "error": "no integrations/kirocrew/nmcore in this checkout"}

    def test_a_timed_out_probe_still_reaps_the_server_it_started(self, cc_env, monkeypatch, tmp_path):
        """On its budget, _call SIGKILLed only the child, so the
        probe's own cleanup (its finally reaps the server it started, in that
        server's own session) never ran, and the server was left running. The
        child now gets SIGTERM first, which unwinds that finally, then SIGKILL
        for its whole process group."""
        import signal
        import textwrap
        import time

        app = tmp_path / "app"
        (app / "nmcore").mkdir(parents=True)
        pidfile = tmp_path / "server.pid"
        (app / "nmcore" / "__init__.py").write_text("")
        (app / "nmcore" / "mcp_catalog.py").write_text(textwrap.dedent(f"""
            import os, signal, subprocess, sys, time
            def probe_command(command, args):
                proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                                        start_new_session=True)
                with open({str(pidfile)!r}, "w") as fh:
                    fh.write(str(proc.pid))
                try:
                    time.sleep(120)  # a probe stuck past the caller's budget
                finally:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
        """))
        monkeypatch.setattr(nmbridge, "app_root", lambda: app)
        res = nmbridge._call("probe_command", {"command": "/bin/true"}, data_dir=tmp_path, timeout=3)
        assert res["ok"] is False and "timed out" in res["error"], res
        pid = int(pidfile.read_text())
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.2)
            else:
                pytest.fail(f"the probed server (pid {pid}) is still running after the timeout")
        finally:
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass

    @staticmethod
    def _is_zombie(pid: int) -> bool:
        # /proc on Linux: the Fargate CI image (python:3.12-slim) has no ps.
        try:
            with open(f"/proc/{pid}/stat") as fh:
                return fh.read().rsplit(")", 1)[1].split()[0] == "Z"
        except FileNotFoundError:
            if os.path.isdir("/proc/self"):
                return False  # Linux, and the process is gone (reaped)
        except OSError:
            return False
        import shutil
        import subprocess
        if not shutil.which("ps"):
            pytest.skip("no /proc and no ps to read a process state")
        out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
        return out.strip().startswith("Z")

    def _stop_and_record(self, monkeypatch, child_src: str):
        import signal
        import subprocess

        proc = subprocess.Popen([sys.executable, "-c", child_src + "\nimport time; time.sleep(60)"],
                                stdout=subprocess.PIPE, text=True, start_new_session=True)
        assert proc.stdout.readline().strip() == "ready"  # its handlers are set
        seen = []
        real_killpg = os.killpg

        def killpg(pgid, sig):
            if pgid == proc.pid:
                seen.append({"returncode": proc.returncode, "zombie": self._is_zombie(proc.pid)})
            return real_killpg(pgid, sig)
        monkeypatch.setattr(os, "killpg", killpg)
        try:
            nmbridge._stop_child(proc)
        finally:
            if proc.returncode is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()
        return proc, seen, signal

    def test_r18_group_kill_runs_before_the_child_is_reaped(self, monkeypatch):
        """_stop_child reaped the child (proc.wait) before
        os.killpg(proc.pid); once the leader is reaped its pid (== pgid) may be
        recycled, so the group kill could hit an unrelated group. The child's
        exit is now awaited WITHOUT reaping it: the zombie keeps the pid
        reserved while killpg runs, and only then is it reaped."""
        proc, seen, signal = self._stop_and_record(monkeypatch, "print('ready', flush=True)")
        assert seen, "the group kill was skipped"
        assert seen[0]["returncode"] is None, seen
        assert seen[0]["zombie"], seen
        assert proc.returncode == -signal.SIGTERM  # reaped after the group kill

    def test_r18_a_child_ignoring_sigterm_is_group_killed_after_the_grace(self, monkeypatch):
        monkeypatch.setattr(nmbridge, "_STOP_GRACE", 0.5)
        src = "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True)"
        proc, seen, signal = self._stop_and_record(monkeypatch, src)
        assert seen and seen[0]["returncode"] is None and not seen[0]["zombie"], seen
        assert proc.returncode == -signal.SIGKILL

    def test_timeout_is_a_dict(self, cc_env, monkeypatch):
        monkeypatch.setitem(nmbridge.TIMEOUTS, "catalog", 0.001)
        res = nmbridge.catalog()
        assert res["ok"] is False and "timed out" in res["error"]


def test_register_adds_the_four_actions():
    import argparse

    p = argparse.ArgumentParser()
    sub = p.add_subparsers()
    m = sub.add_parser("mcp").add_subparsers()
    mcpmgmt.register(sub, m)
    assert {"catalog", "list", "add", "remove"} <= set(m.choices)


def test_mcp_help_lists_the_management_actions_not_serve(cc_env):
    """MCP management's actions show in `mcp --help`; the launch contract's
    `serve` stays hidden (review: manager finding 7)."""
    out = cc_env.run_cli(["mcp", "--help"])
    rows = {ln.split()[0] for ln in out.stdout.splitlines() if ln.startswith("    ") and ln.split()}
    assert out.returncode == 0 and "catalog" in rows and "serve" not in rows and "SUPPRESS" not in out.stdout


@pytest.mark.parametrize("field,value", [("env_keys", ["FAKE_MODE"]), ("env_keys", "FAKE_MODE"),
                                         ("args", "--stdio"), ("read_tools", "get_thing")])
def test_r20_a_malformed_catalog_container_is_a_catalog_error(cc_env, tmp_path, monkeypatch, capsys, field, value):
    """A catalog record whose env_keys is not an object raised
    AttributeError (a traceback), and a string args/read_tools was iterated
    one character at a time. Each is now refused as a catalog error."""
    _worker_options(cc_env, '""')
    server = _server(tmp_path)
    rec = {"key": "fake-cat", "display_name": "Fake", "command": "fake-mcp", "args": ["--stdio"],
           "env_keys": {}, "read_tools": []}
    rec[field] = value
    monkeypatch.setattr(nmbridge, "catalog", lambda **kw: {"ok": True, "result": {"fake-cat": rec}})
    monkeypatch.setattr(nmbridge, "resolve", lambda key: {"ok": True, "result": server})
    monkeypatch.setattr(nmbridge, "probe_command",
                        lambda c, a=(), **kw: {"ok": True, "result": {"started": True, "tools": [], "error": ""}})
    nm = _agent(cc_env)
    before = nm.read_bytes()
    assert _run("add", "fake-cat", "--yes") == 1
    assert "catalog error" in capsys.readouterr().err
    assert nm.read_bytes() == before


# ------------------------------------------------
def _r21_block_scalar_worker_agent(env, monkeypatch):
    """No PyYAML (the fallback line reader) and a worker_agent it cannot read."""
    monkeypatch.setitem(sys.modules, "yaml", None)  # import yaml -> ImportError
    cfg = env.home / ".neptune-memory"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "config.yaml").write_text("graph_id: local\nsupervisor:\n  enabled: true\n"
                                     "  worker_agent: >-\n    MyWorker\n")


def test_r21_unreadable_worker_agent_fails_safe_for_the_custom_worker(cc_env, tmp_path, monkeypatch, capsys):
    """Worker_agent unreadable by the fallback reader must not
    fall back to 'NeptuneMemory' and skip the --allow-unattended refusal for
    the agent the workers really run as."""
    _r21_block_scalar_worker_agent(cc_env, monkeypatch)
    assert mcpmgmt._supervisor_setting("worker_agent") is mcpmgmt._UNKNOWN
    server = _server(tmp_path)
    worker = _agent(cc_env, "MyWorker")
    assert _run("add", "--name", "fake", "--command", server, "--agents", "MyWorker*", "--yes") == 1
    err = capsys.readouterr().err
    assert "--allow-unattended" in err and "supervisor.worker_agent could not be read" in err, err
    assert "fake" not in _doc(worker)["mcpServers"]
    assert _run("add", "--name", "fake", "--command", server, "--agents", "MyWorker*", "--yes",
                "--allow-unattended") == 0
    assert "fake" in _doc(worker)["mcpServers"]


def test_r21_readable_or_absent_worker_agent_is_unchanged(cc_env, tmp_path, monkeypatch):
    """The fail-safe applies only to an unreadable value: absent (default) and a
    readable string keep the gate keyed on NeptuneMemory* and that name."""
    monkeypatch.setitem(sys.modules, "yaml", None)
    server = _server(tmp_path)
    other = _agent(cc_env, "MyAgent")
    cfg = cc_env.home / ".neptune-memory"
    cfg.mkdir(parents=True, exist_ok=True)
    for body in ("", "  worker_agent: MyWorker\n"):
        (cfg / "config.yaml").write_text("graph_id: local\nsupervisor:\n  enabled: true\n" + body)
        assert mcpmgmt.worker_agent() in ("NeptuneMemory", "MyWorker")
        assert not mcpmgmt.worker_agent_unknown()
    assert _run("add", "--name", "fake", "--command", server, "--agents", "MyAgent*", "--yes") == 0
    assert "fake" in _doc(other)["mcpServers"]


@pytest.mark.parametrize("value", [
    "prefix-" + "AKIA" + "ABCDEFGHIJKLMNOP",  # split: no literal key in the tree
    "Bearer " + "xox" + "b-1234-abcd-efgh",
    "token=" + "ghp_" + "abcdefABCDEF0123456789",
])
def test_r25_a_known_credential_inside_a_value_is_secret_looking(value):
    """The well-known credential shapes were matched only at the
    start of the value, so `prefix-AKIA...` escaped the plaintext warning."""
    from neptune_memory.control import mcpmgmt
    assert mcpmgmt.env_looks_secret("SOME_SETTING", value)


@pytest.mark.parametrize("key", ["GLIBC_TUNABLES", "OPENSSL_CONF", "OPENSSL_MODULES", "NPM_CONFIG_NODE_OPTIONS"])
def test_env_denylist_covers_the_review_keys(key):
    """These change what a server
    loads (glibc tunables, OpenSSL config and providers, npm's node options)
    and still passed the denylist."""
    from neptune_memory.control import mcpmgmt

    assert mcpmgmt.env_key_denied(key)


@pytest.mark.parametrize("key", [
    "NPM_CONFIG_REGISTRY", "npm_config_userconfig", "NPM_CONFIG_SCRIPT_SHELL", "UV_INDEX_URL",
    "UV_EXTRA_INDEX_URL", "PIP_INDEX_URL", "PIP_CONFIG_FILE", "PIPX_HOME", "OPENSSL_ENGINES",
    "GEM_PATH", "GEM_HOME", "BUNDLE_GEMFILE", "JAVA_HOME", "AWS_CONFIG_FILE",
    "AWS_SHARED_CREDENTIALS_FILE", "AWS_CONTAINER_CREDENTIALS_FULL_URI", "AWS_CA_BUNDLE",
    "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "HOME", "ZDOTDIR", "XDG_CONFIG_HOME"])
def test_env_denylist_covers_fetch_trust_and_config_redirects(key):
    """These pick what a server fetches or loads, where its AWS config and
    credentials come from, or whom it trusts over TLS, and passed the
    denylist."""
    from neptune_memory.control import mcpmgmt

    assert mcpmgmt.env_key_denied(key)


@pytest.mark.parametrize("key", ["AWS_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION", "LOG_LEVEL"])
def test_env_denylist_keeps_documented_aws_profile_and_region(key):
    """AWS_PROFILE / AWS_REGION are the documented way to point an MCP server
    at a profile of the user's own config (docs/DEPLOYMENT_TARGETS.md)."""
    from neptune_memory.control import mcpmgmt

    assert not mcpmgmt.env_key_denied(key)


def test_plaintext_env_warning_reaches_the_plan_without_a_secret_named_source(cc_env, tmp_path, capsys):
    """CodeQL (py/clear-text-logging-sensitive-data) flagged print_plan: the
    warning came from a call and a spec field named "secret", which CodeQL
    treats as a secret. It is a key NAME (``env keys:`` lists every key), so
    the call and field are named for what they report. The printed warning
    still names the key and never the value, and no plan warning/info line
    in neptune_memory/control is built from a secret-named call or field."""
    import re

    from neptune_memory.control import mcpmgmt as mm
    assert not hasattr(mm, "secret_env_warning")
    text = mm.plaintext_env_warning("MY_API_KEY")
    assert text.startswith("--env MY_API_KEY looks like a secret") and "plaintext" in text
    assert mm.plaintext_env_warning("MY_API_KEY", from_catalog=True).startswith(
        "env MY_API_KEY (from the catalog entry or your shell)")

    _worker_options(cc_env, '""')
    server = _server(tmp_path)
    _agent(cc_env)
    value = "ghp_" + "abcdefABCDEF0123456789"  # split: no literal token in the tree
    assert _run("add", "--name", "fake", "--command", server, "--env", f"MY_API_KEY={value}",
                "--dry-run") == 0
    out = capsys.readouterr()
    shown = out.out + out.err
    assert "--env MY_API_KEY looks like a secret" in shown and value not in shown

    sensitive = re.compile(r"secret|passw|credential", re.I)
    pkg = Path(mm.__file__).resolve().parent
    hits = []
    for src in sorted(pkg.rglob("*.py")):
        for n, line in enumerate(src.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r'\["(warnings|info)"\]\.append\(', line) and sensitive.search(line):
                hits.append(f"{src.relative_to(pkg)}:{n}: {line.strip()}")
    assert not hits, hits
