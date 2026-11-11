# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The user docs' commands exist (R7e, R25; T44; design 7.9 "Docs").

``docs/getting-a-graph.md``, ``docs/troubleshooting.md`` and
``docs/harnesses.md`` tell a reader what to run. Every command in their
fenced shell blocks, and every inline code span that starts with a known
command, must exist:

* ``aws <service> <operation>`` and ``aws <service> wait <waiter>`` are
  checked against botocore's service models, and so is each ``--option``
  (or ``--no-<option>`` for a boolean);
* ``aws s3 <command>`` is one of the CLI's own s3 commands;
* ``bin/<script>`` is a file in this tree, and each ``bin/setup`` option is
  one its argument parser declares;
* ``neptune-memory-*`` is a console script in ``pyproject.toml``;
* any other program is on a short list of system tools and agent hosts this
  test cannot check, so a new one is a reviewed addition here.

No network, no AWS credentials: botocore's models ship with botocore.
"""
from __future__ import annotations

import re
import shlex
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DOCS = ("docs/getting-a-graph.md", "docs/troubleshooting.md", "docs/harnesses.md")
GRAPH_DOC = "docs/getting-a-graph.md"
#: Fenced blocks with one of these languages are shell.
SHELL_LANGS = {"bash", "sh", "shell", "console"}
#: Programs the docs may name that this test cannot check: system tools and
#: the agent hosts. Adding one is a reviewed change.
EXTERNAL = {
    "brew", "cd", "claude", "crontab", "echo", "export", "git", "id", "journalctl",
    "kiro-cli", "kirocrew", "launchctl", "pip", "pkill", "python3", "rm",
    "source", "systemctl", "tmux", "uv", "which",
}
#: The AWS CLI's own s3 commands (not in botocore) and their options used.
AWS_S3_COMMANDS = {"ls": set(), "rb": {"--force"}, "mb": set()}
#: Options every aws command takes.
AWS_GLOBAL = {"--region", "--query", "--output", "--profile", "--no-cli-pager",
              "--endpoint-url", "--debug", "--cli-binary-format"}
#: CLI names that differ from the botocore service name.
AWS_SERVICE_ALIAS = {"s3api": "s3"}
#: Inline code spans starting with one of these are commands too. (A span
#: such as `neptune-memory-<graph id>` names a resource, not a command.)
INLINE_HEADS = ("aws ", "bin/", "kiro-cli ", "claude ", "python3 bin/",
                "systemctl ", "journalctl ", "launchctl ", "crontab ")


def _read(rel: str) -> str:
    return (ROOT / rel).read_text("utf-8")


def fenced(text: str) -> list[tuple[list[str], str]]:
    """(info words, body) of every fenced block, in order."""
    out, body, info, inside = [], [], [], False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            if not inside:
                inside, info, body = True, stripped[3:].split(), []
            else:
                inside = False
                out.append((info, "\n".join(body)))
            continue
        if inside:
            body.append(line)
    return out


def _strip_comment(line: str) -> str:
    """Drop a trailing ``# comment`` that is outside quotes."""
    quote = None
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1].isspace()):
            return line[:i]
    return line


def _substitutions(line: str) -> tuple[str, list[str]]:
    """Replace each ``$( ... )`` with a placeholder; return the commands
    inside them as well."""
    inner = []
    while "$(" in line:
        start = line.index("$(")
        depth, j = 0, start + 1
        for j in range(start + 1, len(line)):
            if line[j] == "(":
                depth += 1
            elif line[j] == ")":
                depth -= 1
                if depth == 0:
                    break
        inner.append(line[start + 2:j])
        line = line[:start] + "SUBST" + line[j + 1:]
    return line, inner


def commands(script: str) -> list[list[str]]:
    """The simple commands of a shell snippet, as argument lists, with
    leading ``NAME=value`` assignments removed."""
    joined = re.sub(r"\\\n", " ", script)
    pending = [_strip_comment(line) for line in joined.splitlines()]
    out = []
    while pending:
        line = pending.pop(0)
        if not line.strip():
            continue
        line, inner = _substitutions(line)
        pending.extend(inner)
        for part in re.split(r"&&|\|\||;|\|", line):
            try:
                words = shlex.split(part)
            except ValueError as exc:
                raise AssertionError(f"cannot parse {part!r}: {exc}") from exc
            while words and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[0]):
                words.pop(0)
            if words and words[0] not in ("{", "}", "then", "fi", "do", "done"):
                out.append(words)
    return out


def doc_commands(rel: str) -> list[list[str]]:
    text = _read(rel)
    found = []
    for info, body in fenced(text):
        if info and info[0] in SHELL_LANGS:
            found += commands(body)
    no_fences = re.sub(r"```.*?```", "", text, flags=re.S)
    for span in re.findall(r"`([^`\n]+)`", no_fences):
        if span.startswith(INLINE_HEADS) and " " in span:
            found += commands(span)
    return found


# ── Checkers ─────────────────────────────────────────────────────────

def _botocore():
    import botocore.session
    return botocore.session.get_session()


def _kebab(name: str) -> str:
    from botocore import xform_name
    return xform_name(name, "-")


def _aws_problem(words: list[str]) -> str | None:
    if len(words) < 3:
        return f"incomplete aws command: {words}"
    cli_service, action = words[1], words[2]
    opts = [w.split("=", 1)[0] for w in words[3:] if w.startswith("--")]
    if cli_service == "s3":
        if action not in AWS_S3_COMMANDS:
            return f"aws s3 {action}: not an aws s3 command"
        bad = set(opts) - AWS_S3_COMMANDS[action] - AWS_GLOBAL
        return f"aws s3 {action}: unknown options {sorted(bad)}" if bad else None
    session = _botocore()
    service = AWS_SERVICE_ALIAS.get(cli_service, cli_service)
    if service not in session.get_available_services():
        return f"aws {cli_service}: no such service"
    model = session.get_service_model(service)
    if action == "wait":
        names = {_kebab(n): n for n in session.get_waiter_model(service).waiter_names}
        if len(words) < 4 or words[3] not in names:
            return f"aws {cli_service} wait {words[3:4]}: no such waiter"
        waiter = session.get_waiter_model(service).get_waiter(names[words[3]])
        op = model.operation_model(waiter.operation)
        opts = [w.split("=", 1)[0] for w in words[4:] if w.startswith("--")]
    else:
        ops = {_kebab(n): n for n in model.operation_names}
        if action not in ops:
            return f"aws {cli_service} {action}: no such operation"
        op = model.operation_model(ops[action])
    members = op.input_shape.members if op.input_shape else {}
    allowed = set(AWS_GLOBAL)
    for name, shape in members.items():
        allowed.add("--" + _kebab(name))
        if shape.type_name == "boolean":
            allowed.add("--no-" + _kebab(name))
    bad = set(opts) - allowed
    return f"aws {' '.join(words[1:3])}: unknown options {sorted(bad)}" if bad else None


def _setup_options() -> set[str]:
    text = _read("bin/setup")
    return set(re.findall(r"add_argument\(\s*\"(--[a-z][a-z0-9-]*)\"", text)) | {"--help"}


def _worker_install_actions() -> set[str]:
    m = re.search(r"Usage: \$0 \{([a-z|]+)\}", _read("bin/worker-install"))
    return set(m.group(1).split("|")) if m else set()


def _script_problem(words: list[str]) -> str | None:
    rel = words[0]
    if not (ROOT / rel).is_file():
        return f"{rel}: no such file in the tree"
    if rel == "bin/setup":
        bad = {w.split("=", 1)[0] for w in words[1:] if w.startswith("--")} - _setup_options()
        if bad:
            return f"bin/setup: unknown options {sorted(bad)}"
    if rel == "bin/worker-install" and len(words) > 1 and words[1] not in _worker_install_actions():
        return f"bin/worker-install {words[1]}: not one of {sorted(_worker_install_actions())}"
    return None


def _console_scripts() -> set[str]:
    return set(tomllib.loads(_read("pyproject.toml"))["project"].get("scripts", {}))


def command_problem(words: list[str]) -> str | None:
    head = words[0]
    if head == "aws":
        return _aws_problem(words)
    if head == "python3" and len(words) > 1 and words[1].startswith("bin/"):
        return _script_problem(words[1:])
    if head.startswith("bin/"):
        return _script_problem(words)
    if head.startswith("neptune-memory-"):
        return None if head in _console_scripts() else f"{head}: not a console script"
    if head in EXTERNAL:
        return None
    return f"{head}: unknown program (add it to EXTERNAL if it is a system tool)"


# ── Tests ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("rel", DOCS)
def test_every_command_in_docs_exists(rel):
    """Every command the doc names exists, with the options it uses."""
    found = doc_commands(rel)
    assert found, f"{rel} names no command"
    problems = [f"{' '.join(w)}\n    -> {p}" for w in found if (p := command_problem(w))]
    assert not problems, f"{rel}:\n" + "\n".join(problems)


def test_checker_rejects_a_made_up_command():
    """The checker is not vacuous: a wrong operation, option, waiter, script,
    setup option or program is reported."""
    bad = [
        "aws neptune-graph create-grap --graph-name x",
        "aws neptune-graph create-graph --graph-name x --provisioned-memory 16 --colour red",
        "aws neptune-graph wait graph-ready --graph-identifier g",
        "aws s3 shred s3://b",
        "bin/no-such-script",
        "python3 bin/setup --no-such-flag",
        "frobnicate --now",
    ]
    for line in bad:
        (words,) = commands(line)
        assert command_problem(words), line
    good = ("aws neptune-graph delete-graph --graph-identifier g --skip-snapshot "
            "--region us-east-1")
    (words,) = commands(good)
    assert command_problem(words) is None


def test_command_parser_reads_substitutions_and_continuations():
    script = ('GRAPH_ID=$(aws neptune-graph create-graph \\\n  --graph-name x '
              '--provisioned-memory 16 --query id --output text)  # make it\n'
              'NEPTUNE_GRAPH_ID="$GRAPH_ID" python3 bin/setup --check-only && echo-not')
    heads = [w[:3] for w in commands(script)]
    assert ["aws", "neptune-graph", "create-graph"] in heads, heads
    assert ["python3", "bin/setup", "--check-only"] in heads, heads
    assert ["echo-not"] in heads, heads


def _sections(text: str, level: int = 2) -> dict[str, str]:
    """Heading text -> section body for headings of exactly ``level``."""
    out, current, body, in_fence = {}, None, [], False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
        m = None if in_fence else re.match(r"(#+) (.*)", line)
        if m and len(m.group(1)) <= level:
            if current is not None:
                out[current] = "\n".join(body)
            current, body = (m.group(2).strip() if len(m.group(1)) == level else None), []
            continue
        body.append(line)
    if current is not None:
        out[current] = "\n".join(body)
    return out


def _ops(text: str) -> set[str]:
    """``service action`` pairs of the aws commands in a doc fragment."""
    pairs = set()
    for info, body in fenced(text):
        if info and info[0] in SHELL_LANGS:
            pairs |= {f"{w[1]} {w[2]}" for w in commands(body) if w[0] == "aws" and len(w) > 2}
    return pairs


def test_getting_a_graph_has_create_and_delete_for_each_resource():
    """Each billed resource has a create and a delete command; Bedrock access
    has an enable step and a revoke-or-ignore step; the doc states the IAM
    actions, the price with its source and date, and a final check that
    nothing is left billing (design 5.8)."""
    text = _read(GRAPH_DOC)
    ops = _ops(text)
    pairs = {
        "graph": ("neptune-graph create-graph", "neptune-graph delete-graph"),
        "S3 bucket": ("s3api create-bucket", "s3 rb"),
        "S3 Vectors bucket": ("s3vectors create-vector-bucket", "s3vectors delete-vector-bucket"),
        "S3 Vectors index": ("s3vectors create-index", "s3vectors delete-index"),
        "graph snapshot": ("neptune-graph create-graph-snapshot",
                           "neptune-graph delete-graph-snapshot"),
    }
    for resource, (create, delete) in pairs.items():
        assert create in ops, f"{resource}: no `aws {create}`"
        assert delete in ops, f"{resource}: no `aws {delete}`"
    sections = _sections(text)
    titles = {t.lower(): t for t in sections}
    bedrock = next((sections[t] for k, t in titles.items() if "bedrock" in k), "")
    assert "bedrock get-foundation-model-availability" in _ops(bedrock), "no Bedrock enable check"
    flat = " ".join(bedrock.split()).lower()
    assert "revoke" in flat and "ignore" in flat and "bedrock:invokemodel" in flat, flat
    iam = next((sections[t] for k, t in titles.items() if "permission" in k or "iam" in k), "")
    for action in ("neptune-graph:", "bedrock:InvokeModel", "s3:", "s3vectors:"):
        assert action in iam, f"IAM section does not name {action}"
    cost = next((sections[t] for k, t in titles.items() if "cost" in k or "price" in k), "")
    assert "$0.48" in cost and "https://aws.amazon.com/neptune/pricing/" in cost, cost
    assert re.search(r"\b20\d\d-\d\d-\d\d\b", cost), "price has no date"
    billing = next((sections[t] for k, t in titles.items() if "billing" in k), "")
    left = _ops(billing)
    for check in ("neptune-graph list-graphs", "neptune-graph list-graph-snapshots",
                  "s3vectors list-vector-buckets"):
        assert check in left, f"the nothing-left-billing check lacks `aws {check}`"


def test_keep_my_memories_keeps_bucket_and_has_smoke_tagged_repoint_block():
    """The keep-my-memories section keeps the S3 bucket and S3 Vectors index
    (it deletes neither), snapshots before the delete, restores, and
    re-points the install at the restored graph's new id in a block tagged
    ``smoke`` (design 5.8, revision 4)."""
    text = _read(GRAPH_DOC)
    sections = _sections(text)
    title = next((t for t in sections if "keep my memories" in t.lower()), None)
    assert title, sorted(sections)
    body = sections[title]
    flat = " ".join(body.split()).lower()
    assert "keep the s3 bucket" in flat and "s3 vectors index" in flat, flat
    ops = _ops(body)
    for op in ("neptune-graph create-graph-snapshot", "neptune-graph delete-graph",
               "neptune-graph restore-graph-from-snapshot"):
        assert op in ops, f"keep-my-memories lacks `aws {op}`"
    for gone in ("s3 rb", "s3vectors delete-vector-bucket", "s3vectors delete-index"):
        assert gone not in ops, f"keep-my-memories must keep the bucket and index: `aws {gone}`"
    blocks = [(info, b) for info, b in fenced(body) if info and info[0] in SHELL_LANGS]
    restore = [i for i, (_info, b) in enumerate(blocks)
               if re.search(r"\bGRAPH_ID=\$\(aws neptune-graph restore-graph-from-snapshot", b)]
    assert restore, "the restore does not capture the new graph id in GRAPH_ID"
    repoint = [i for i, (info, b) in enumerate(blocks)
               if "smoke" in info[1:] and i > restore[0]
               and re.search(r'NEPTUNE_GRAPH_ID="\$GRAPH_ID"[^\n]*bin/setup',
                             re.sub(r"\\\n\s*", " ", b))]
    assert repoint, "no smoke-tagged block re-points bin/setup at the restored graph"
    assert "smoke" in blocks[restore[0]][0][1:], "the restore block is not tagged smoke"
