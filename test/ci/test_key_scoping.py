# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Secrets and keys stay scoped: no workflow carries a model key, a signing
key or a gate key (R15; threat T13; design 5.3, 5.6).

- R15a/b: the Kiro key and any other model key live only with ``nm-ci-kiro``
  (or are fetched at run time in the isolated account, or are replaced by
  native kiro-cli against the account's Bedrock). No hosted workflow
  references one, so the Claude Code job cannot receive the Kiro key and no
  model key is a repository or organization secret.
- No workflow passes secrets wholesale. Workflows are read as YAML (anchors,
  aliases and merge keys resolved; block scalars included), and every
  reference to the ``secrets`` or ``vars`` context inside a ``${{ }}``
  expression, or in an ``if:`` value, must be exactly ``secrets.<NAME>`` or
  ``vars.<NAME>`` with NAME allowlisted: ``toJSON(secrets)``, an index, a
  filter, a grouping or the bare context each fail. A job's ``secrets:`` key
  is checked structurally: ``inherit`` fails however it is spelled, and any
  value that is not a mapping (an expression, a tagged scalar) fails too.
- The App private keys and the ruleset signing key are non-extractable KMS
  keys held by one principal each, outside GitHub (design 5.3 "Ruleset
  integrity", 5.6). No workflow references a private key, a PEM or a
  signing key, and no public file carries a private-key block.
- Every secret a workflow names is in ``ALLOWED_SECRETS`` with the reason it
  is not a key; a new one is a reviewed change to this file. A variable is
  plaintext, so a key-shaped variable name is refused outright.
- The scripts workflows run (``.github/**/*.py``) name no model or signing
  key, and no workflow or script carries the Kiro key's literal shape, even
  in a comment.

Not covered here: R15a for the Fargate lanes is
``edition/test/test_fargate_key_split.py``; the repository and organization
secret settings themselves are checked at go-live (R14 snapshot). A value
built at run time from pieces (``base64 -d``, string splitting in a shell
step) is outside any text scan.

Every planted key name and value below is synthetic.
"""
import itertools
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_workflow_policy import repo_actions  # noqa: E402  (read-only use of its finder)

#: Secrets a workflow may name, each with why it is not a key.
ALLOWED_SECRETS = {
    "GITHUB_TOKEN": "the job's own token, scoped by each job's permissions block",
    "NM_GH_QUEUE_ROLE_ARN": "a role ARN, not a credential; the token comes from OIDC (T145)",
}
#: Variables a workflow may name, each with why it is not a key. Variables are
#: plaintext, so a key-shaped name is refused even here.
ALLOWED_VARS = {}

# Model-key names (the Kiro key, Claude/Anthropic, OpenAI, Bedrock bearer
# tokens) and the Kiro key's literal prefix.
_MODEL_KEY = re.compile(
    r"\b(?:KIRO_API_KEY|ANTHROPIC_API_KEY|ANTHROPIC_AUTH_TOKEN|CLAUDE_API_KEY|CLAUDE_CODE_OAUTH_TOKEN"
    r"|OPENAI_API_KEY|AWS_BEARER_TOKEN_BEDROCK)\b", re.IGNORECASE)
_KSK = re.compile(r"\bksk_[A-Za-z0-9]", re.IGNORECASE)
_KEYISH = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PRIVATE|PEM|SIGN|CREDENTIAL", re.IGNORECASE)
_SIGNING_KEY = re.compile(
    r"\b(?:[A-Za-z0-9_]*PRIVATE_KEY[A-Za-z0-9_]*|[A-Za-z0-9_]*SIGNING_KEY[A-Za-z0-9_]*"
    r"|APP_KEY|APP_PEM|[A-Za-z0-9_]*_PEM)\b", re.IGNORECASE)
_PRIVATE_KEY_BLOCK = re.compile(rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")


# --- workflow text: parsed YAML and ${{ }} expressions --------------------------------

_CONTEXT_REF = re.compile(r"(?<![\w.$-])(secrets|vars)(?![\w-])", re.IGNORECASE)
_CANONICAL_REF = re.compile(r"(secrets|vars)\.([A-Za-z_][A-Za-z0-9_]*)(?![\w.\[*(-])", re.IGNORECASE)
_LITERAL = re.compile(r"'(?:[^']|'')*'")


def expressions(text):
    """``[(offset, body)]`` for each ``${{ ... }}`` in ``text``. A ``}}``
    inside a single-quoted literal does not end the expression; an
    unterminated ``${{`` runs to the end of ``text``."""
    out, i = [], 0
    while (j := text.find("${{", i)) != -1:
        k, quoted = j + 3, False
        while k < len(text):
            c = text[k]
            if quoted:
                if c == "'":
                    if text.startswith("''", k):
                        k += 2
                        continue
                    quoted = False
            elif c == "'":
                quoted = True
            elif text.startswith("}}", k):
                break
            k += 1
        out.append((j, text[j + 3:k]))
        i = k + 2
    return out


def context_refs(body):
    """``[(context, name or None)]`` for each reference to the ``secrets``
    or ``vars`` context in expression ``body``, string literals removed.
    ``name`` is set only for the exact form ``<context>.<NAME>``; every other
    form (an index, a filter, a grouping, a function argument, the bare
    context, spaces around the dot) gives None."""
    code = _LITERAL.sub("''", body)
    out = []
    for m in _CONTEXT_REF.finditer(code):
        c = _CANONICAL_REF.match(code, m.start())
        out.append((m.group(1).lower(), c.group(2).upper() if c else None))
    return out


class Scalar:
    """One YAML scalar: its value, its role (``key``, ``value``, or ``if``
    for the value of an ``if:`` key) and where it starts."""

    def __init__(self, node, kind):
        self.node, self.value, self.kind = node, node.value, kind

    def line_at(self, offset=0):
        """The 1-based file line of character ``offset`` of the value. The
        content of a literal or folded block scalar starts on the line after
        its indicator; a folded scalar's lines are approximate."""
        extra = 1 if self.node.style in ("|", ">") else 0
        return self.node.start_mark.line + 1 + extra + self.value.count("\n", 0, offset)


def yaml_walk(text):
    """``(scalars, inherits)`` for every document in ``text``: every scalar
    after anchors, aliases and merge keys resolve, and ``(line, rule)`` for
    each ``secrets:`` key whose value is not a mapping: ``secrets-inherit``
    when it is ``inherit`` (any quoting, tag, block or flow style), else
    ``secrets-not-a-mapping`` (an expression, a ``!!binary`` or other tagged
    scalar, a list, an empty value). Raises yaml.YAMLError when ``text`` does
    not parse."""
    scalars, inherits, seen = [], [], set()

    def walk(node, kind):
        # Dedupe on (node, role), not node alone: an aliased scalar first seen
        # as a plain value is an expression again where it is an if: value.
        # Three roles keep a recursive alias finite.
        if (id(node), kind) in seen:
            return
        seen.add((id(node), kind))
        if isinstance(node, yaml.ScalarNode):
            scalars.append(Scalar(node, kind))
        elif isinstance(node, yaml.SequenceNode):
            for child in node.value:
                walk(child, "value")
        elif isinstance(node, yaml.MappingNode):
            for k, v in node.value:
                key = k.value.strip().casefold() if isinstance(k, yaml.ScalarNode) else None
                if key == "secrets" and not isinstance(v, yaml.MappingNode):
                    plain = isinstance(v, yaml.ScalarNode) and v.value.strip().casefold() == "inherit"
                    inherits.append((k.start_mark.line + 1,
                                     "secrets-inherit" if plain else "secrets-not-a-mapping"))
                walk(k, "key")
                walk(v, "if" if key == "if" else "value")

    for doc in yaml.compose_all(text, Loader=yaml.SafeLoader):
        if doc is not None:
            walk(doc, "value")
    return scalars, inherits


def expression_problems(sc, allowed_secrets, allowed_vars):
    """``[(line, rule)]`` for the ``secrets``/``vars`` references of one
    scalar: each must be exactly ``secrets.<ALLOWED>`` or ``vars.<ALLOWED>``.
    The value of an ``if:`` key is an expression even without ``${{ }}``."""
    exprs = expressions(sc.value)
    if sc.kind == "if" and not exprs:
        exprs = [(0, sc.value)]
    out = []
    for off, body in exprs:
        for ctx, name in context_refs(body):
            line = sc.line_at(off)
            if name is None:
                out.append((line, "secrets-expression" if ctx == "secrets" else "var-expression"))
            elif ctx == "secrets" and name not in allowed_secrets:
                out.append((line, "secret-not-allowed"))
            elif ctx == "vars":
                if _KEYISH.search(name):
                    out.append((line, "key-in-variable"))
                if name not in allowed_vars:
                    out.append((line, "var-not-allowed"))
    return out


def workflow_problems(text, allowed_secrets=None, allowed_vars=None):
    """``[(line, rule)]`` for every key-scoping violation in workflow or
    composite-action text, read as YAML: every scalar (block scalars
    included, so a ``#`` line inside ``run: |`` is checked) and every
    ``secrets:`` key. A YAML comment carries no value GitHub evaluates, but
    it is public text: the Kiro key's literal shape is refused anywhere, in
    the raw text and in every decoded scalar (so a YAML escape cannot hide
    it)."""
    allowed_secrets = ALLOWED_SECRETS if allowed_secrets is None else allowed_secrets
    allowed_vars = ALLOWED_VARS if allowed_vars is None else allowed_vars
    out = [(text.count("\n", 0, m.start()) + 1, "model-key") for m in _KSK.finditer(text)]
    try:
        scalars, inherits = yaml_walk(text)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        return sorted(set(out + [((mark.line + 1) if mark else 1, "yaml-unparseable")]))
    out += inherits
    for sc in scalars:
        # The raw-text pass above covers comments; this one covers a value or
        # key whose YAML escapes (\x6B, \u006B) decode to the key's shape.
        for rx, rule in ((_MODEL_KEY, "model-key"), (_KSK, "model-key"), (_SIGNING_KEY, "signing-key")):
            out += [(sc.line_at(m.start()), rule) for m in rx.finditer(sc.value)]
        out += expression_problems(sc, allowed_secrets, allowed_vars)
    return sorted(set(out))


def script_problems(text):
    """``[(line, rule)]`` for a script a workflow runs (``.github/**/*.py``):
    a model-key name or the Kiro key's shape, or a signing-key name, anywhere
    in the text (comments included: the file is public)."""
    out = []
    for rx, rule in ((_MODEL_KEY, "model-key"), (_KSK, "model-key"), (_SIGNING_KEY, "signing-key")):
        out += [(text.count("\n", 0, m.start()) + 1, rule) for m in rx.finditer(text)]
    return sorted(set(out))


def read_text(path):
    """A tracked file's text as git publishes it: a symlink's target string,
    never the file it points to."""
    if path.is_symlink():
        return os.readlink(path)
    return path.read_text(encoding="utf-8", errors="replace")


def file_problems(path):
    text = read_text(path)
    if path.suffix.casefold() == ".py":
        return script_problems(text)
    return workflow_problems(text)


def workflow_files(root=ROOT):
    """Every YAML and Python file under ``.github/`` (any suffix case,
    symlinks included) plus every ``action.yml``."""
    found = set()
    gh = root / ".github"
    if gh.is_dir():
        found |= {p for p in gh.rglob("*")
                  if p.suffix.casefold() in (".yml", ".yaml", ".py")
                  and (p.is_symlink() or p.is_file())}
    found |= set(repo_actions(root))
    return sorted(found)


def _tracked():
    try:
        out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, check=True,
                             capture_output=True).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    return [p for p in out.split("\0") if p]


def public_files(paths):
    """The paths published under any open-decision answer; every path in a
    tree with no export classifier (the published tree)."""
    try:
        from ci.sync import od_params
        from ci.sync import paths as classifier
    except ImportError:
        return sorted(paths)
    keys = sorted(od_params.ALLOWED)
    out = set()
    for answers in itertools.product(*(od_params.ALLOWED[k] for k in keys)):
        internal, public = classifier.effective_globs(ROOT, dict(zip(keys, answers)))
        out |= set(classifier.classify(list(paths), internal, public).public)
    return sorted(out)


# --- the checker on synthetic workflows ---------------------------------------------

_FAKE_KSK = "ksk_" + "0" * 4 + "SYNTHETIC"
#: A workflow whose values decode, through YAML double-quote escapes, to the
#: Kiro key's shape and to an s3:// URI; the raw text carries neither.
ESCAPED_WORKFLOW = ('on: push\njobs:\n  a:\n    runs-on: x\n    env:\n'
                    '      K: "\\x6Bsk_0000SYNTHETIC"\n'
                    '      S: "s3:\\x2F/b/k"\n')


@pytest.mark.parametrize("text,rule", [
    ("      env:\n        KIRO_API_KEY: ${{ secrets.KIRO_API_KEY }}\n", "model-key"),
    ("        ANTHROPIC_API_KEY: x\n", "model-key"),
    ("        claude_code_oauth_token: ${{ vars.X }}\n", "model-key"),
    ("        AWS_BEARER_TOKEN_BEDROCK: x\n", "model-key"),
    (f"      run: echo {_FAKE_KSK}\n", "model-key"),
    # The Kiro key's literal shape is public text even in a YAML comment.
    (f"a: 1  # pasted {_FAKE_KSK}\n", "model-key"),
    (f"run: |\n  # {_FAKE_KSK}\n", "model-key"),
    ("    secrets: inherit\n", "secrets-inherit"),
    ("    secrets: 'inherit'\n", "secrets-inherit"),
    # secrets: inherit however YAML spells it (anchor, alias, flow map,
    # quoted key, next-line value, tag, block scalar, merge key).
    ("    secrets: &s2 inherit\n", "secrets-inherit"),
    ("x-anchor: &inh inherit\njobs:\n  c:\n    secrets: *inh\n", "secrets-inherit"),
    ("jobs:\n  c: {uses: ./.github/workflows/ci.yml, secrets: inherit}\n", "secrets-inherit"),
    ('    "secrets": inherit\n', "secrets-inherit"),
    ("    secrets:\n      inherit\n", "secrets-inherit"),
    ("    secrets: !!str inherit\n", "secrets-inherit"),
    ("    secrets: >-\n      inherit\n", "secrets-inherit"),
    ("x: &j {secrets: inherit}\njobs:\n  c:\n    <<: *j\n", "secrets-inherit"),
    ("jobs: {c: {'secrets': \"inherit\"}}\n", "secrets-inherit"),
    # A job's secrets: is a mapping or inherit; any other value (an
    # expression that may yield inherit, a tagged or binary scalar, a list)
    # is refused.
    ("    secrets: ${{ 'inherit' }}\n", "secrets-not-a-mapping"),
    ("    secrets: !!binary aW5oZXJpdA==\n", "secrets-not-a-mapping"),
    ("    secrets: [inherit]\n", "secrets-not-a-mapping"),
    # Every other way to name the secrets context is refused (allowlist).
    ("      ALL: ${{ toJSON(secrets) }}\n", "secrets-expression"),
    ("      ALL: ${{ tojson( secrets ) }}\n", "secrets-expression"),
    ("      ALL: ${{ toJSON((secrets)) }}\n", "secrets-expression"),
    ("      ALL: ${{ toJSON(secrets.*) }}\n", "secrets-expression"),
    ("      K: ${{ (secrets)[format('{0}_{1}', 'KIRO_API', 'KEY')] }}\n", "secrets-expression"),
    ("      K: ${{ secrets[matrix.key] }}\n", "secrets-expression"),
    ("      K: ${{ secrets['NM_GH_QUEUE_ROLE_ARN'] }}\n", "secrets-expression"),
    ("      K: ${{ secrets }}\n", "secrets-expression"),
    ("      K: ${{ format('{0}', secrets) }}\n", "secrets-expression"),
    ("      K: ${{ secrets . NM_GH_QUEUE_ROLE_ARN }}\n", "secrets-expression"),
    ("      K: ${{ secrets.NM_GH_QUEUE_ROLE_ARN.x }}\n", "secrets-expression"),
    ("      K: ${{ format('}}', toJSON(secrets)) }}\n", "secrets-expression"),
    ("      K: \"${{\n        toJSON(secrets) }}\"\n", "secrets-expression"),
    # A '#' line inside a block scalar is string content GitHub evaluates.
    ("      CMT: |\n        # ${{ toJSON(secrets) }} ${{ secrets.KIRO_API_KEY }}\n", "secrets-expression"),
    ("      run: |\n        # ${{ secrets.SOME_OTHER_THING }}\n", "secret-not-allowed"),
    ("      K: ${{ secrets.NM_APP_PRIVATE_KEY }}\n", "signing-key"),
    ("      K: ${{ secrets.RULESET_SIGNING_KEY }}\n", "signing-key"),
    ("      APP_PEM: x\n", "signing-key"),
    ("      K: ${{ secrets.SOME_OTHER_THING }}\n", "secret-not-allowed"),
    ("      K: ${{ secrets.nm_app_private_key }}\n", "secret-not-allowed"),
    ("      K: ${{ vars.GATE_TOKEN }}\n", "key-in-variable"),
    ("      K: ${{ vars.model_key_id }}\n", "key-in-variable"),
    ("      K: ${{ vars.ANY_NAME }}\n", "var-not-allowed"),
    ("      K: ${{ vars['MODEL_TOKEN'] }}\n", "var-expression"),
    ("      K: ${{ toJSON(vars) }}\n", "var-expression"),
    ("    if: vars.ANY_NAME == 'x'\n", "var-not-allowed"),
    ("    if: ${{ toJSON(secrets) != '' }}\n", "secrets-expression"),
    ("a: [\n", "yaml-unparseable"),
    # An alias used as an if: value is an expression there, even when the
    # anchored scalar was first seen as a plain value.
    ("x: &a toJSON(secrets) != ''\njobs:\n  a:\n    if: *a\n", "secrets-expression"),
    ("x: &a startsWith(secrets.OTHER_THING, 'a')\njobs:\n  a:\n    if: *a\n", "secret-not-allowed"),
    ("x: &a vars.GATE_TOKEN == 'x'\njobs:\n  a:\n    if: *a\n", "key-in-variable"),
    # A YAML escape spells the Kiro key's shape in a value or a key.
    ('      K: "\\x6Bsk_0000SYNTHETIC"\n', "model-key"),
    ('      "\\u006Bsk_0000SYNTHETIC": x\n', "model-key"),
])
def test_checker_finds_a_planted_violation(text, rule):
    assert rule in {r for _, r in workflow_problems(text)}, text


@pytest.mark.parametrize("text", [
    "      NM_GH_QUEUE_ROLE_ARN: ${{ secrets.NM_GH_QUEUE_ROLE_ARN }}\n",
    "      GITHUB_TOKEN: ${{ github.token }}\n",
    "      GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}\n",
    "      GH_TOKEN: ${{ SECRETS.github_token }}\n",
    "      REGION: ${{ vars.AWS_REGION }}\n",
    "      X: ${{ format('{0} secrets vars', github.ref) }}\n",
    "      X: ${{ steps.vars.outputs.secrets }}\n",
    "# no job here sees KIRO_API_KEY or secrets: inherit\n",
    "      run: echo \"::add-mask::$session_token\"\n",
    "      run: 'echo \"secrets: inherit is refused\"'\n",
    "    permissions: {}\n",
    "    secrets:\n      NM_GH_QUEUE_ROLE_ARN: ${{ secrets.NM_GH_QUEUE_ROLE_ARN }}\n",
])
def test_checker_passes_allowed_text(text):
    assert workflow_problems(text, allowed_vars={"AWS_REGION": "a region, not a key"}) == [], text


def test_checker_reports_the_line():
    assert workflow_problems("a: 1\n# c\nsecrets: inherit\n") == [(3, "secrets-inherit")]
    assert workflow_problems("a: 1\nrun: |\n  ok\n  ${{ secrets.X }}\n") == [(4, "secret-not-allowed")]


def test_no_allowed_name_is_key_shaped():
    assert not [n for n in ALLOWED_VARS if _KEYISH.search(n)]
    assert not [n for n in ALLOWED_SECRETS if _MODEL_KEY.search(n) or _SIGNING_KEY.search(n)]


@pytest.mark.parametrize("text,rule", [
    ('KEY = os.environ["KIRO_API_KEY"]\n', "model-key"),
    (f"# {_FAKE_KSK}\n", "model-key"),
    ("p = load('APP_PEM')\n", "signing-key"),
])
def test_script_checker_finds_a_planted_violation(text, rule):
    assert rule in {r for _, r in script_problems(text)}, text


def test_script_checker_passes_plain_code():
    assert script_problems("import os\nprint(os.environ.get('GITHUB_SHA'))\n") == []


def test_scanned_files_cover_github_scripts_and_read_symlink_targets(tmp_path):
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github" / "scripts").mkdir()
    (tmp_path / ".github" / "workflows" / "a.YML").write_text("on: push\n")
    (tmp_path / ".github" / "scripts" / "s.py").write_text("x = 1\n")
    (tmp_path / ".github" / "workflows" / "l.yml").symlink_to(_FAKE_KSK)
    rels = {p.relative_to(tmp_path).as_posix() for p in workflow_files(tmp_path)}
    assert {".github/workflows/a.YML", ".github/scripts/s.py", ".github/workflows/l.yml"} <= rels
    assert read_text(tmp_path / ".github" / "workflows" / "l.yml") == _FAKE_KSK
    assert "model-key" in {r for _, r in file_problems(tmp_path / ".github" / "workflows" / "l.yml")}


def test_an_escaped_key_shape_in_a_workflow_fixture_is_found(tmp_path):
    wf = tmp_path / ".github" / "workflows" / "esc.yml"
    wf.parent.mkdir(parents=True)
    wf.write_text(ESCAPED_WORKFLOW)
    assert "ksk_" not in wf.read_text().casefold()
    assert (6, "model-key") in file_problems(wf)


# --- the tree ----------------------------------------------------------------------


def test_no_workflow_references_model_key_or_secrets_inherit():
    files = workflow_files()
    assert any(f.parent.name == "workflows" for f in files), "no workflow found: the scan would pass vacuously"
    found = []
    for f in files:
        found += [f"{f.relative_to(ROOT)}:{line}: {rule}" for line, rule in file_problems(f)]
    assert found == [], "workflows break key scoping:\n" + "\n".join(found)


def _line_of(data, pos):
    return data.count(b"\n", 0, pos) + 1


def test_no_public_file_carries_a_private_key_block():
    files = public_files(_tracked())
    assert len(files) > 100, f"only {len(files)} public files: the scan would pass vacuously"
    found = []
    for rel in files:
        path = ROOT / rel
        if path.is_symlink():
            data = os.fsencode(os.readlink(path))  # git publishes the target string
        elif path.is_file():
            data = path.read_bytes()
        else:
            continue
        found += [f"{rel}:{_line_of(data, m.start())}" for m in _PRIVATE_KEY_BLOCK.finditer(data)]
    assert found == [], "private-key blocks in public files:\n" + "\n".join(found)


def test_private_key_block_checker_finds_a_planted_block():
    planted = b"x\n-----BEGIN " + b"RSA PRIVATE" + b" KEY-----\nAAAA\n"
    assert [m.start() for m in _PRIVATE_KEY_BLOCK.finditer(planted)] == [2]
    assert not _PRIVATE_KEY_BLOCK.search(b"-----BEGIN PUBLIC KEY-----")


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
