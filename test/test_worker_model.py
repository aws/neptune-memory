#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for per-task model selection (memory:model → kiro-cli --model).

Pure unit tests — no graph container. worker-loop can't be imported as a
module, so the real _task_model / _build_worker_cmd are extracted from
source and exec'd (same pattern as test_worker_loop_cmd.py).
"""
import ast
import os
import re
import shlex
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import neptune_memory.server as srv  # noqa: E402  (graph-free import, as test_graphquery_audit.py)

_BIN = Path(__file__).resolve().parent.parent / "bin"
_WL_SRC = (_BIN / "worker-loop").read_text()


def _extract_function(source: str, func_name: str) -> str:
    lines = source.split('\n')
    start = next(i for i, l in enumerate(lines) if l.startswith(f'def {func_name}('))
    body = [lines[start]]
    for line in lines[start + 1:]:
        if line and not line[0].isspace() and (
                line.startswith(('def ', 'class ', '# ---'))):
            break
        body.append(line)
    return '\n'.join(body)


@pytest.fixture(scope="module")
def task_model():
    ns = {"sys": sys, "re": re}
    exec(_extract_function(_WL_SRC, "_task_model"), ns)
    return ns["_task_model"]


class TestTaskModel:
    def test_absent_returns_none(self, task_model):
        assert task_model({}) is None
        assert task_model(None) is None
        assert task_model({"memory:model": ""}) is None

    def test_present(self, task_model):
        assert task_model({"memory:model": "claude-sonnet-4.6"}) == "claude-sonnet-4.6"

    def test_list_valued_takes_first(self, task_model):
        assert task_model({"memory:model": ["claude-haiku-4.5"]}) == "claude-haiku-4.5"

    @pytest.mark.parametrize("bad", [
        "claude; rm -rf /", "--trust-all-tools", "-x", "a b", "x" * 129, 42,
    ])
    def test_invalid_ignored(self, task_model, bad, capsys):
        assert task_model({"memory:model": bad}) is None
        assert "ignoring invalid task model" in capsys.readouterr().err

    def test_max_length_ok(self, task_model):
        assert task_model({"memory:model": "x" * 128}) == "x" * 128

    def test_trailing_newline_rejected(self, task_model, capsys):
        assert task_model({"memory:model": "claude\n"}) is None
        assert "ignoring invalid task model" in capsys.readouterr().err


def _extract_top_level(source: str, names) -> str:
    """Source of the named top-level defs/assignments, verbatim (as test_worker_loop_cmd.py)."""
    tree = ast.parse(source)
    keep = []
    for n in tree.body:
        if isinstance(n, ast.FunctionDef) and n.name in names:
            keep.append(n)
        elif isinstance(n, ast.Assign) and any(getattr(t, "id", "") in names for t in n.targets):
            keep.append(n)
    found = {getattr(n, "name", None) or n.targets[0].id for n in keep}
    assert found == set(names), f"missing from worker-loop: {set(names) - found}"
    return "\n\n".join(ast.get_source_segment(source, n) for n in keep)


@pytest.fixture(scope="module")
def build_cmd():
    """The real _build_worker_cmd (plus the globals it reads) from bin/worker-loop."""
    ns = {"sys": sys, "Path": Path, "_KIRO_CLI": "kiro-cli",
          "__file__": str(_BIN / "worker-loop")}
    exec(_extract_top_level(_WL_SRC, ("_KIRO_ENGINE_FLAG", "_STRANDS_WORKER",
                                      "_build_worker_cmd")), ns)
    return ns["_build_worker_cmd"]


_KIRO_BACKENDS = ["kiro", "kiro-v2", "kiro-v3"]
_ENGINE = {"kiro": [], "kiro-v2": ["--agent-engine", "v2"], "kiro-v3": ["--agent-engine", "v3"]}
_TID = "task/T-00008000"


def _base(backend):
    return ["kiro-cli", "chat", "--no-interactive", "--agent", "ag"] + _ENGINE[backend]


def _kiro(build_cmd, backend, options, model, prompt="PROMPT"):
    return build_cmd(backend, _TID, prompt, "ag", options, model=model)


@pytest.mark.parametrize("backend", _KIRO_BACKENDS)
class TestKiroCommandWiring:
    def test_no_model_passes_options_unchanged(self, build_cmd, backend, capsys):
        cmd = _kiro(build_cmd, backend, "--trust-all-tools --model claude-sonnet-4.6", None)
        assert cmd == _base(backend) + ["--trust-all-tools", "--model", "claude-sonnet-4.6", "PROMPT"]
        assert "overrides" not in capsys.readouterr().err

    @pytest.mark.parametrize("options", [
        "", "--trust-all-tools", "--trust-all-tools --model claude-sonnet-4.6",
        "--model=x --modelfoo y", "--model --trust-all-tools", "--trust-tools 'a b' --model",
    ])
    def test_no_model_identical_to_upstream_call(self, build_cmd, backend, options):
        # model=None / "" must be byte-identical to the upstream signature (no model kwarg).
        plain = build_cmd(backend, _TID, "PROMPT", "ag", options)
        assert _kiro(build_cmd, backend, options, None) == plain
        assert _kiro(build_cmd, backend, options, "") == plain
        assert plain == _base(backend) + shlex.split(options) + ["PROMPT"]

    def test_task_model_overrides_spaced_option(self, build_cmd, backend, capsys):
        cmd = _kiro(build_cmd, backend, "--trust-all-tools --model claude-sonnet-4.6", "claude-haiku-4.5")
        assert cmd.count("--model") == 1
        assert cmd[cmd.index("--model") + 1] == "claude-haiku-4.5"
        assert "claude-sonnet-4.6" not in cmd
        assert cmd == _base(backend) + ["--trust-all-tools", "--model", "claude-haiku-4.5", "PROMPT"]
        assert "task model claude-haiku-4.5 overrides --model" in capsys.readouterr().err

    def test_task_model_overrides_equals_option(self, build_cmd, backend, capsys):
        cmd = _kiro(build_cmd, backend, "--model=claude-sonnet-4.6 --trust-all-tools", "claude-haiku-4.5")
        assert [a for a in cmd if a.startswith("--model")] == ["--model"]
        assert cmd == _base(backend) + ["--trust-all-tools", "--model", "claude-haiku-4.5", "PROMPT"]
        assert "overrides --model" in capsys.readouterr().err

    def test_task_model_without_option_model(self, build_cmd, backend, capsys):
        cmd = _kiro(build_cmd, backend, "--trust-all-tools", "claude-haiku-4.5")
        assert cmd == _base(backend) + ["--trust-all-tools", "--model", "claude-haiku-4.5", "PROMPT"]
        assert "overrides" not in capsys.readouterr().err

    def test_task_model_empty_options(self, build_cmd, backend):
        cmd = _kiro(build_cmd, backend, "", "claude-haiku-4.5")
        assert cmd == _base(backend) + ["--model", "claude-haiku-4.5", "PROMPT"]

    @pytest.mark.parametrize("options, expected_opts", [
        # bare --model as the last token, no value
        ("--trust-all-tools --model", ["--trust-all-tools"]),
        # repeated --model in every form; -a kept
        ("--model a --model=b --model c -a", ["-a"]),
        # look-alike flags are not --model
        ("--modelfoo x", ["--modelfoo", "x"]),
        ("--model-x", ["--model-x"]),
        # quoted option stays one token
        ("--trust-tools 'a b'", ["--trust-tools", "a b"]),
        # bare --model followed by a flag: the flag is kept (review finding 1)
        ("--model --trust-all-tools", ["--trust-all-tools"]),
        ("-a --model -- x", ["-a", "--", "x"]),
    ])
    def test_task_model_edge_cases(self, build_cmd, backend, options, expected_opts):
        cmd = _kiro(build_cmd, backend, options, "M")
        assert cmd == _base(backend) + expected_opts + ["--model", "M", "PROMPT"]
        assert cmd.count("--model") == 1
        assert cmd[-1] == "PROMPT"

    def test_prompt_with_model_text_is_last_and_untouched(self, build_cmd, backend):
        cmd = _kiro(build_cmd, backend, "--model a", "M", prompt="--model z")
        assert cmd[-1] == "--model z"
        assert cmd[:-1] == _base(backend) + ["--model", "M"]


class TestEngineAndModelCompose:
    """Both strippers apply: one --agent-engine (backend's) and one --model (task's)."""

    @pytest.mark.parametrize("options", [
        "--agent-engine v2 --trust-all-tools --model claude-sonnet-4.6",
        "--model=claude-sonnet-4.6 --agent-engine=v2 --trust-all-tools",
        "--trust-all-tools --model claude-sonnet-4.6 --agent-engine v2",
    ])
    def test_kiro_v3_with_engine_and_model_in_options(self, build_cmd, options, capsys):
        cmd = _kiro(build_cmd, "kiro-v3", options, "claude-haiku-4.5")
        assert cmd.count("--agent-engine") == 1
        assert not any(a.startswith("--agent-engine=") for a in cmd)
        assert cmd[cmd.index("--agent-engine") + 1] == "v3"
        assert [a for a in cmd if a.startswith("--model")] == ["--model"]
        assert cmd[cmd.index("--model") + 1] == "claude-haiku-4.5"
        assert cmd == _base("kiro-v3") + ["--trust-all-tools", "--model", "claude-haiku-4.5", "PROMPT"]
        assert "overrides --model" in capsys.readouterr().err

    def test_kiro_v3_engine_stripped_without_task_model(self, build_cmd):
        # No task model: upstream behaviour — engine replaced, --model passed through.
        cmd = _kiro(build_cmd, "kiro-v3", "--agent-engine v2 --model claude-sonnet-4.6", None)
        assert cmd == _base("kiro-v3") + ["--model", "claude-sonnet-4.6", "PROMPT"]


class TestModelIgnoredOutsideKiro:
    def test_strands_gets_no_model(self, build_cmd, capsys):
        cmd = build_cmd("strands", _TID, "PROMPT", "ag", "--model a", model="claude-haiku-4.5")
        assert cmd == [sys.executable, str(_BIN / "strands-worker"), "--task", _TID, "PROMPT"]
        assert "overrides" not in capsys.readouterr().err

    @pytest.mark.parametrize("backend", ["strands", "kiro", "kiro-v3", None])
    def test_override_gets_no_model(self, build_cmd, backend):
        cmd = build_cmd(backend, _TID, "PROMPT", "ag", "--model a",
                        override="'/opt/my tools/fake-agent' --flag", model="claude-haiku-4.5")
        assert cmd == ["/opt/my tools/fake-agent", "--flag", "PROMPT"]


class TestCallSite:
    def test_execute_task_passes_task_model(self):
        src = _extract_function(_WL_SRC, "execute_task")
        assert "model=_task_model(task_data)" in src
        assert "_build_worker_cmd(" in src
        assert '"--model"' not in src  # no inline --model building left

    def test_no_separate_kiro_builder(self):
        assert "_build_kiro_cmd" not in _WL_SRC


_VALID_MODELS = [
    "claude-haiku-4.5", "us.anthropic.claude-sonnet-4-6", "a", "x" * 128, "a/b:c_d.e",
]
_INVALID_MODELS = [
    "", "-x", "--trust-all-tools", "a b", "claude\n", "x" * 129, "a;b",
]


class TestTaskCreateValidation:
    """Server (TaskCreate) and worker-loop must agree on what a model ID is."""

    @pytest.mark.parametrize("value", _VALID_MODELS)
    def test_valid_accepted_by_both(self, task_model, value):
        assert srv._MODEL_ID_RE.fullmatch(value)
        assert task_model({"memory:model": value}) == value

    @pytest.mark.parametrize("value", _INVALID_MODELS)
    def test_invalid_rejected_by_both(self, task_model, value):
        assert not srv._MODEL_ID_RE.fullmatch(value)
        assert task_model({"memory:model": value}) is None

    def test_parity_over_corpus(self, task_model):
        corpus = _VALID_MODELS + _INVALID_MODELS
        server_ok = {v for v in corpus if srv._MODEL_ID_RE.fullmatch(v)}
        worker_ok = {v for v in corpus if task_model({"memory:model": v}) is not None}
        assert server_ok == worker_ok == set(_VALID_MODELS)

    @pytest.mark.parametrize("value", ["", "   ", "\n", None])
    def test_empty_model_is_unset(self, value):
        assert srv._normalize_task_model(value) is None

    def test_model_is_stripped(self):
        assert srv._normalize_task_model("  claude-haiku-4.5\n") == "claude-haiku-4.5"

    # Non-empty after strip() and still invalid ("claude\n" strips to valid).
    @pytest.mark.parametrize("value", ["-x", "--trust-all-tools", "a b", "x" * 129, "a;b"])
    def test_invalid_raises(self, value):
        with pytest.raises(srv.GraphError, match="Invalid model"):
            srv._normalize_task_model(value)
