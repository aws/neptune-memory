# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""bin/setup layers edition notes onto the role prompts (edition hooks v4, E4).

A role whose prompt comes from ``resources/prompts/<doc>.md`` names that doc
(``prompt_doc``). ``EditionContext.agent_instructions()`` returns notes keyed
``<doc>#<section>``; when bin/setup writes the role configs, a note replaces
the prompt's ``## `` section whose heading slug is ``<section>``
(``_layer_prompt``). The public prompts are correct on their own and the
public edition has no notes, so a public install writes them unchanged.

These cases use neutral fixture notes. The internal notes, and the pin that
they reproduce the internal prompts exactly, are in
``edition/test/test_prompt_notes_internal.py``.
"""
import importlib.machinery
import importlib.util
import json
import os
import sys

import pytest

_setup_path = os.path.join(os.path.dirname(__file__), "..", "bin", "setup")
_loader = importlib.machinery.SourceFileLoader("bin_setup", _setup_path)
_spec = importlib.util.spec_from_loader("bin_setup", _loader)
_mod = importlib.util.module_from_spec(_spec)
sys.modules["bin_setup"] = _mod
_spec.loader.exec_module(_mod)

PROMPTS = os.path.join(os.path.dirname(__file__), "..", "resources", "prompts")

#: A prompt with three sections, one ``## `` line inside a code fence.
DOC = (
    "You are an example.\n"
    "\n"
    "## Rules\n"
    "- be brief\n"
    "\n"
    "## Bail-Out Rule: Missing Things\n"
    "1. look locally\n"
    "```bash\n"
    "## not a heading\n"
    "```\n"
    "\n"
    "## Last\n"
    "end\n"
)


def _base_config():
    return {
        "name": _mod.AGENT_NAME,
        "description": "Agent with NeptuneMemory context graph",
        "tools": ["@builtin", f"@{_mod.SERVER_NAME}"],
        "allowedTools": ["fs_read"],
        "mcpServers": {
            _mod.SERVER_NAME: {"command": "python3", "args": ["/fake/mcp-server"]},
        },
        "resources": [],
        "hooks": {},
    }


def _read(name):
    with open(os.path.join(PROMPTS, f"{name}.md")) as f:
        return f.read()


class TestLayerPrompt:
    def test_no_notes_leaves_the_prompt_unchanged(self):
        assert _mod._layer_prompt("example", DOC, None) == DOC
        assert _mod._layer_prompt("example", DOC, {}) == DOC

    def test_a_note_replaces_exactly_its_section(self):
        note = "## Bail-Out Rule: Missing Things\n1. edition step\n\n"
        out = _mod._layer_prompt(
            "example", DOC, {"example#bail-out-rule-missing-things": note})
        assert out == (
            "You are an example.\n\n## Rules\n- be brief\n\n" + note
            + "## Last\nend\n")

    def test_a_heading_inside_a_code_fence_is_not_a_section(self):
        # The fenced "## not a heading" stays inside the replaced section,
        # and a note for it finds nothing.
        out = _mod._layer_prompt(
            "example", DOC, {"example#bail-out-rule-missing-things": "## X\n\n"})
        assert "not a heading" not in out
        assert _mod._layer_prompt(
            "example", DOC, {"example#not-a-heading": "## Y\n"}) == DOC

    def test_the_last_section_runs_to_the_end(self):
        out = _mod._layer_prompt("example", DOC, {"example#last": "## Last\nnew\n"})
        assert out.endswith("\n\n## Last\nnew\n")
        assert out.count("## Last") == 1

    def test_several_notes_apply_together(self):
        out = _mod._layer_prompt("example", DOC, {
            "example#rules": "## Rules\n- edition rule\n\n",
            "example#last": "## Last\nedition end\n"})
        assert "- edition rule" in out and "edition end" in out
        assert "- be brief" not in out and "\nend\n" not in out
        assert "1. look locally" in out

    def test_notes_for_other_docs_are_ignored(self, capsys):
        notes = {"create-graph#credentials": "## Other\n",
                 "examples#rules": "## Rules\nwrong doc\n"}
        assert _mod._layer_prompt("example", DOC, notes) == DOC
        assert capsys.readouterr().out == ""

    def test_a_note_for_a_missing_section_is_warned_and_not_applied(self, capsys):
        out = _mod._layer_prompt("example", DOC, {"example#gone": "## Gone\n"})
        assert out == DOC
        printed = capsys.readouterr().out
        assert "example#gone" in printed and "not applied" in printed

    def test_a_note_without_a_final_newline_gets_one(self):
        out = _mod._layer_prompt("example", DOC, {"example#rules": "## Rules\n- x"})
        assert "## Rules\n- x\n## Bail-Out Rule" in out

    def test_section_slug(self):
        assert (_mod._section_slug("Bail-Out Rule: Missing Definitions\n")
                == "bail-out-rule-missing-definitions")
        assert _mod._section_slug("  Response Size Rules ") == "response-size-rules"


class TestRolePromptsFromDocs:
    def test_every_prompt_doc_exists_and_is_the_role_prompt(self):
        docs = {name: role["prompt_doc"] for name, role in _mod.ROLES.items()
                if role.get("prompt_doc")}
        assert set(docs.values()) == {"explorer", "builder", "librarian",
                                      "document-writer", "orchestrator"}
        for name, doc in docs.items():
            assert _mod.ROLES[name]["prompt"] == _read(doc), name

    def test_the_public_explorer_bail_out_rule_stands_on_its_own(self):
        """The public section names no particular tool: the cross-repository
        step applies only when the config grants a code-search tool."""
        text = _read("explorer")
        start = text.index("## Bail-Out Rule: Missing Definitions")
        section = text[start:text.index("\n## ", start + 1)]
        assert "**Cross-repository code search**, when your config grants a code-search tool" in section
        assert "skip this step when none is granted" in section
        assert '"attempts": ["local rg search", "cross-repository code search", "broader local search"]' in section
        assert "**STOP immediately**" in section


class TestWriteRoleConfigs:
    def _prompts(self, agent_dir):
        return {p[:-5]: json.load(open(os.path.join(agent_dir, p)))["prompt"]
                for p in os.listdir(agent_dir) if p.endswith(".json")}

    def test_notes_reach_the_role_config(self, tmp_path, capsys):
        note = "## Rules\n- an edition rule\n\n"
        _mod._write_role_configs(_base_config(), str(tmp_path),
                                 edition_notes={"explorer#rules": note})
        prompts = self._prompts(tmp_path)
        assert prompts["NeptuneMemoryExplorer"] == _mod._layer_prompt(
            "explorer", _read("explorer"), {"explorer#rules": note})
        assert "- an edition rule" in prompts["NeptuneMemoryExplorer"]
        assert "Search thoroughly" not in prompts["NeptuneMemoryExplorer"]
        assert prompts["NeptuneMemoryBuilder"] == _read("builder")
        assert "not applied" not in capsys.readouterr().out

    def test_without_notes_role_prompts_are_the_docs(self, tmp_path):
        _mod._write_role_configs(_base_config(), str(tmp_path))
        prompts = self._prompts(tmp_path)
        assert prompts["NeptuneMemoryExplorer"] == _read("explorer")
        assert prompts["NeptuneMemoryOrchestrator"] == _read("orchestrator")

    def test_role_prompts_text_still_follows_the_layered_prompt(self, tmp_path):
        servers = {"example-mcp": {"role_prompts": {
            "NeptuneMemoryExplorer": "Use example-mcp."}}}
        note = "## Rules\n- an edition rule\n\n"
        _mod._write_role_configs(_base_config(), str(tmp_path), servers,
                                 {"explorer#rules": note})
        prompt = self._prompts(tmp_path)["NeptuneMemoryExplorer"]
        assert prompt.endswith(" Use example-mcp.")
        assert "- an edition rule" in prompt


class TestPublicEdition:
    @pytest.fixture(autouse=True)
    def _offline(self, setup_offline):
        # Unstubbed, install() starts a real worker supervisor and adds it to
        # the user's crontab.
        setup_offline(_mod)

    def test_public_edition_has_no_notes(self, tmp_path):
        assert _mod._edition_agent_instructions(str(tmp_path / "none")) == {}

    def test_public_install_writes_the_public_explorer_prompt(self, tmp_path):
        _mod.install(str(tmp_path), graph_id="g-test123", region="us-east-1")
        cfg = json.loads((tmp_path / ".kiro" / "agents"
                          / "NeptuneMemoryExplorer.json").read_text())
        assert cfg["prompt"] == _read("explorer")


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
