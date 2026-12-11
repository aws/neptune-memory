# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The ``neptune-memory-backfill`` skeleton.

U tier: no graph. The scope read is injected (``query=``); the bin script is
run as a subprocess only on paths that exit before any graph call.

What the skeleton owns: the launcher, the config.json fill of unset
``NEPTUNE_GRAPH_ID`` / ``AWS_PROFILE`` / ``AWS_REGION``, the exit table, the
verb table, the scope resolution every verb shares, and the rule that every
line it prints passes ``owner_text_ok``. No verb is implemented here: the
verbs are passed in through ``main(handlers=...)``.
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
ROOT = TEST_DIR.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "integrations" / "kirocrew"))

from neptune_memory.backfill import cli  # noqa: E402
from neptune_memory.backfill.owner_text import owner_text_ok  # noqa: E402

MIN_COLLECTED = 81

BIN = ROOT / "bin" / "neptune-memory-backfill"
#: A program every host has (``/bin/true`` on Linux, ``/usr/bin/true`` on macOS):
#: a reader entry whose program is missing is a different mismatch.
TRUE = shutil.which("true") or "/usr/bin/true"
SCOPE = "S-0000abcd"
SCOPE_IRI = f"https://g-x.us-east-1.neptune-graph.amazonaws.com/scope/{SCOPE}"


class Spy:
    """A query function that records calls and answers from a script."""

    def __init__(self, rows=None, exc=None):
        self.calls = []
        self.rows = rows if rows is not None else [
            {"id": SCOPE_IRI, "labels": ["http://aws.amazon.com/neptune/memory/vocab#Project"]}]
        self.exc = exc

    def __call__(self, cypher, params=None, **kw):
        self.calls.append((cypher, params))
        if self.exc:
            raise self.exc
        return self.rows


def _run(argv, *, environ=None, handlers=None, query=None, capsys=None):
    env = {"NEPTUNE_GRAPH_ID": "g-x"} if environ is None else environ
    code = cli.main(argv, environ=env, handlers=handlers or {}, query=query or Spy())
    out = capsys.readouterr() if capsys else None
    return code, out


def _lines_ok(text):
    for line in text.splitlines():
        assert owner_text_ok(line), line


# ── exit table and verbs ──────────────────────────────────────────────────

def test_exit_table_matches_design():
    assert (cli.OK, cli.ERROR, cli.REFUSED, cli.NEEDS_PERSON, cli.PAUSED_SIGNIN,
            cli.DECLINED, cli.PROGRESSED) == (0, 1, 2, 3, 4, 5, 6)
    assert sorted(cli.EXIT_MEANING) == list(range(7))


@pytest.mark.parametrize("code,want", [(0, 0), (1, 1), (2, 2), (3, 0), (4, 0), (5, 5), (6, 0)])
def test_scheduled_exit_maps_3_4_6_to_0(code, want):
    assert cli.scheduled_exit(code) == want


def test_verbs_match_design():
    assert cli.VERBS == ("step", "status", "exec", "settle", "register", "pin",
                         "record-answers", "revoke-run", "pause", "resume", "disable",
                         "enable", "link", "enrich", "reset-watermark", "migrate-project")


# ── usage errors are 1, never argparse's 2 (2 means "refused") ───────────

@pytest.mark.parametrize("argv", [[], ["bogus"], ["step"], ["status", "--scope"]])
def test_usage_error_exits_1_not_2(argv, capsys):
    q = Spy()
    code, out = _run(argv, query=q, capsys=capsys)
    assert code == cli.ERROR
    assert q.calls == []


def _scopeless_handler(seen):
    def h(ctx):
        seen.append(ctx.scope_iri)
        return cli.OK
    h.scopeless = lambda extra: extra[:2] == ["--question", "project_name_conflict"]
    return h


@pytest.mark.parametrize("argv", [["record-answers", "--question", "start"],
                                  ["record-answers", "--open"], ["status"], ["step"]])
def test_missing_scope_still_a_usage_error_beside_a_scopeless_handler(argv, capsys):
    """Only a verb whose handler takes the call without a scope
    (record-answers' project-name conflict answer) runs with no ``--scope``."""
    seen, q = [], Spy()

    def plain(ctx):
        seen.append(ctx.scope_iri)
        return cli.OK
    handlers = {"record-answers": _scopeless_handler(seen), "status": plain, "step": plain}
    code, out = _run(argv, query=q, handlers=handlers, capsys=capsys)
    assert code == cli.ERROR and seen == [] and q.calls == []
    assert cli.USAGE in out.out


def test_conflict_answer_runs_without_a_scope_and_reads_none(capsys):
    seen, q = [], Spy()
    code, out = _run(["record-answers", "--question", "project_name_conflict", "--answer-file",
                      "a.json", "--session", "s-0000abcd"], query=q,
                     handlers={"record-answers": _scopeless_handler(seen)}, capsys=capsys)
    assert code == cli.OK and seen == [None] and q.calls == []
    code, _ = _run(["record-answers", "--question", "project_name_conflict", "--answer-file",
                    "a.json"], environ={}, query=q,
                   handlers={"record-answers": _scopeless_handler(seen)}, capsys=capsys)
    assert code == cli.ERROR and seen == [None]  # still needs the graph id


@pytest.mark.parametrize("argv", [["--help"], ["status", "--help"]])
def test_help_returns_0_in_process(argv, capsys):
    """argparse's help exits through parser.exit(); main() must return, not raise SystemExit."""
    q = Spy()
    code, out = _run(argv, query=q, capsys=capsys)
    assert code == cli.OK
    assert "--scope" in out.out or "status" in out.out
    assert q.calls == []


def test_bad_scope_id_exits_1_before_graph(capsys):
    q = Spy()
    code, out = _run(["status", "--scope", "not-a-scope"], query=q, capsys=capsys,
                     handlers={"status": lambda ctx: 0})
    assert code == cli.ERROR and q.calls == []
    _lines_ok(out.out + out.err)


# ── a verb not yet in this build ──────────────────────────────────────────

def test_unimplemented_verb_exits_1_plain_without_graph(capsys):
    q = Spy()
    code, out = _run(["step", "--scope", SCOPE], query=q, capsys=capsys)
    assert code == cli.ERROR
    assert q.calls == []
    assert "not available" in out.out
    _lines_ok(out.out + out.err)


# ── config.json fill (unset values come from the app config) ─────────────

def _config(tmp_path, **cfg):
    data = tmp_path / "crew" / "apps" / "neptune-memory" / "data"
    data.mkdir(parents=True)
    (data / "config.json").write_text(json.dumps(cfg))
    return {"KIROCREW_HOME": str(tmp_path / "crew")}


def test_config_fills_unset_env(tmp_path):
    env = _config(tmp_path, graph_id="g-cfg", aws_profile="prof", aws_region="us-east-1")
    filled = cli.fill_env(env)
    assert env["NEPTUNE_GRAPH_ID"] == "g-cfg"
    assert env["AWS_PROFILE"] == "prof"
    assert env["AWS_REGION"] == "us-east-1"
    assert "AWS_DEFAULT_REGION" not in env  # nmcore.graph_env's rule: never both
    assert set(filled) == {"NEPTUNE_GRAPH_ID", "AWS_PROFILE", "AWS_REGION"}


def test_a_decided_region_fills_neptune_graph_region(tmp_path, monkeypatch):
    """ graph.py reads NEPTUNE_GRAPH_REGION, never AWS_REGION, so a
    backfill run from a terminal needs it, as nmcore.graph_env sets it."""
    import nmcore
    env = _config(tmp_path, graph_id="g-cfg", aws_region="eu-west-1", config_schema=2)
    assert "NEPTUNE_GRAPH_REGION" in cli.fill_env(env)
    assert env["NEPTUNE_GRAPH_REGION"] == "eu-west-1"
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(tmp_path / "crew" / "apps" / "neptune-memory" / "data"))
    assert nmcore.graph_env(nmcore.load_config())["NEPTUNE_GRAPH_REGION"] == "eu-west-1"


@pytest.mark.parametrize("cfg", [
    {"aws_region": "us-west-2"},                       # schema 1: still undecided
    {"aws_region": "eu-west-1", "config_schema": 1},   # schema 1: any value is
    {"aws_region": "", "config_schema": 2},            # none chosen
    {"aws_region": "not a region", "config_schema": 2},
])
def test_an_undecided_or_unset_region_fills_none(tmp_path, monkeypatch, cfg):
    import nmcore
    env = _config(tmp_path, graph_id="g-cfg", **cfg)
    cli.fill_env(env)
    assert "NEPTUNE_GRAPH_REGION" not in env
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(tmp_path / "crew" / "apps" / "neptune-memory" / "data"))
    assert "NEPTUNE_GRAPH_REGION" not in nmcore.graph_env(nmcore.load_config())


def test_an_exported_graph_region_is_kept(tmp_path):
    env = _config(tmp_path, graph_id="g-cfg", aws_region="eu-west-1", config_schema=2)
    env["NEPTUNE_GRAPH_REGION"] = "ap-south-1"
    cli.fill_env(env)
    assert env["NEPTUNE_GRAPH_REGION"] == "ap-south-1"


def test_another_graphs_region_is_not_filled(tmp_path):
    """The config's region belongs to the config's graph. An exported
    NEPTUNE_GRAPH_ID for another graph must not get it: unlike the AWS_REGION
    fill, which graph.py never reads, this one moves the graph client."""
    env = _config(tmp_path, graph_id="g-cfg", aws_region="eu-west-1", config_schema=2)
    env["NEPTUNE_GRAPH_ID"] = "g-env"
    assert "NEPTUNE_GRAPH_REGION" not in cli.fill_env(env)
    assert "NEPTUNE_GRAPH_REGION" not in env and env["NEPTUNE_GRAPH_ID"] == "g-env"


def test_a_config_without_a_graph_fills_no_region(tmp_path):
    env = _config(tmp_path, aws_region="eu-west-1", config_schema=2)
    env["NEPTUNE_GRAPH_ID"] = "g-env"
    cli.fill_env(env)
    assert "NEPTUNE_GRAPH_REGION" not in env


def test_config_never_overrides_set_env(tmp_path):
    env = _config(tmp_path, graph_id="g-cfg", aws_profile="prof", aws_region="us-east-1")
    env.update(NEPTUNE_GRAPH_ID="g-env", AWS_PROFILE="mine", AWS_REGION="eu-west-1")
    assert cli.fill_env(env) == []
    assert (env["NEPTUNE_GRAPH_ID"], env["AWS_PROFILE"], env["AWS_REGION"]) == (
        "g-env", "mine", "eu-west-1")


#: The credential session file of a test edition: the public edition has none,
#: so a test that needs one gives graph an edition that names this directory.
SESSION_DIR = "cred-session"


def _session_edition(monkeypatch):
    """graph._edition() returns an edition whose credential session file is
    any ``AWS_SHARED_CREDENTIALS_FILE`` under a ``cred-session`` directory."""
    import types
    from neptune_memory import graph
    session = {"path_part": SESSION_DIR, "child_env": [], "refresh_needs": "a session"}
    monkeypatch.setattr(graph, "_edition",
                        lambda: types.SimpleNamespace(credential_session=dict(session)))


def test_config_profile_skipped_in_credential_session(tmp_path, monkeypatch):
    _session_edition(monkeypatch)
    env = _config(tmp_path, graph_id="g-cfg", aws_profile="prof")
    env["AWS_SHARED_CREDENTIALS_FILE"] = f"/Users/x/{SESSION_DIR}/abc/credentials"
    assert cli._credential_session_in_use(env)
    cli.fill_env(env)
    assert "AWS_PROFILE" not in env and env["NEPTUNE_GRAPH_ID"] == "g-cfg"


def test_public_edition_has_no_credential_session(tmp_path):
    """The public edition names no session file: any shared credentials file
    keeps the configured profile."""
    env = _config(tmp_path, graph_id="g-cfg", aws_profile="prof")
    env["AWS_SHARED_CREDENTIALS_FILE"] = f"/Users/x/{SESSION_DIR}/abc/credentials"
    assert not cli._credential_session_in_use(env)
    cli.fill_env(env)
    assert env["AWS_PROFILE"] == "prof"


def test_inherited_default_profile_does_not_override_filled_profile(tmp_path, monkeypatch):
    """botocore reads AWS_DEFAULT_PROFILE before AWS_PROFILE
    (configprovider: ``'profile': (None, ['AWS_DEFAULT_PROFILE', 'AWS_PROFILE'], ...)``),
    so a profile filled from the config must not lose to an inherited one."""
    import botocore.session
    env = _config(tmp_path, graph_id="g-cfg", aws_profile="pinned")
    env["AWS_DEFAULT_PROFILE"] = "other"
    cli.fill_env(env)
    for k in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        monkeypatch.delenv(k, raising=False)
    for k in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        if k in env:
            monkeypatch.setenv(k, env[k])
    # The profile the graph client's boto3 Session resolves (profile_name=None).
    assert botocore.session.Session().get_config_variable("profile") == "pinned"


def test_config_path_matches_nmcore_data_dir(tmp_path, monkeypatch):
    """The app's own resolution (nmcore.data_dir) and ours never disagree."""
    import nmcore
    for env in ({"KIROCREW_HOME": str(tmp_path / "a")},
                {"NM_KIROCREW_DATA_DIR": str(tmp_path / "b")},
                {"KIROCREW_HOME": str(tmp_path / "a"), "NM_KIROCREW_DATA_DIR": str(tmp_path / "b")},
                {}):
        for k in ("KIROCREW_HOME", "NM_KIROCREW_DATA_DIR"):
            monkeypatch.delenv(k, raising=False)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        assert cli.config_path(dict(env)) == nmcore.data_dir() / "config.json", env


def test_config_path_reads_home_from_the_passed_environ(tmp_path, monkeypatch):
    """With no KIROCREW_HOME, the app config is under the passed environ's
    HOME, the same HOME ``sync_job`` reads the job store under; the process's
    home only when the environ has none."""
    from neptune_memory.backfill import sync_job
    for k in ("KIROCREW_HOME", "NM_KIROCREW_DATA_DIR"):
        monkeypatch.delenv(k, raising=False)
    other = tmp_path / "other-home"
    env = {"HOME": str(other)}
    want = other / ".kiro" / "crew" / "apps" / "neptune-memory" / "data" / "config.json"
    assert cli.config_path(env) == want
    assert cli.config_path(env).parents[3] == sync_job.kirocrew_home(env)
    assert cli.config_path({}) == (Path(os.path.expanduser("~")) / ".kiro" / "crew" / "apps"
                                   / "neptune-memory" / "data" / "config.json")


@pytest.mark.parametrize("session", [False, True])
def test_fill_agrees_with_nmcore_graph_env(tmp_path, monkeypatch, session):
    """Parity: for every key the CLI fills, it gives what the app gives."""
    import nmcore
    cfg = {"graph_id": "g-cfg", "aws_profile": "prof", "aws_region": "us-east-1",
           "account_id": "111122223333", "iam_role": "Ops", "aws_provider": "example-provider"}
    env = _config(tmp_path, **cfg)
    if session:
        _session_edition(monkeypatch)
        monkeypatch.setattr(nmcore, "_in_credential_sandbox", lambda: True)
        env["AWS_SHARED_CREDENTIALS_FILE"] = f"/tmp/{SESSION_DIR}/x/credentials"
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", env["AWS_SHARED_CREDENTIALS_FILE"])
    else:
        monkeypatch.delenv("AWS_SHARED_CREDENTIALS_FILE", raising=False)
    cli.fill_env(env)
    keys = [var for _, var in cli._CONFIG_ENV]
    want = {k: v for k, v in nmcore.graph_env(dict(nmcore.DEFAULT_CONFIG, **cfg)).items()
            if k in keys}
    assert {k: env[k] for k in want} == want
    assert ("AWS_PROFILE" in env) == ("AWS_PROFILE" in want) == (not session)
    assert {"NEPTUNE_MEMORY_AWS_ACCOUNT_ID", "NEPTUNE_MEMORY_AWS_ROLE",
            "NEPTUNE_MEMORY_AWS_PROVIDER"} <= set(want)


def test_session_fill_names_account_and_role_and_reads_default(tmp_path, monkeypatch):
    """While the edition's credential session file is in use (``~/.aws``
    absent), the CLI's fill gives the edition the account and role, and sets
    no profile, so boto3 reads the default profile, the one the session file's
    credentials are written to."""
    import botocore.session
    from neptune_memory import graph
    _session_edition(monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    env = _config(tmp_path, graph_id="g-cfg", aws_profile="prof", aws_region="us-east-1",
                  account_id="111122223333", iam_role="Ops")
    env.update(HOME=str(home),
               AWS_SHARED_CREDENTIALS_FILE=str(tmp_path / SESSION_DIR / "u" / "credentials"))
    filled = cli.fill_env(env)
    assert "AWS_PROFILE" not in env and "AWS_PROFILE" not in filled
    assert env["NEPTUNE_MEMORY_AWS_ACCOUNT_ID"] == "111122223333"
    assert env["NEPTUNE_MEMORY_AWS_ROLE"] == "Ops"
    for k in [k for k in os.environ if k.startswith(("AWS_", "NEPTUNE_MEMORY_AWS_"))]:
        monkeypatch.delenv(k)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("NEPTUNE_MEMORY_AWS_PROFILE", "prof")
    assert graph._credential_session_in_use() and not (home / ".aws").exists()
    assert not graph._session_credentials_present()  # the file is not written yet
    assert graph._get_profile() is None  # a pinned profile would miss the session's keys
    assert botocore.session.Session().get_config_variable("profile") is None


def test_config_without_account_fills_no_account(tmp_path):
    """No ``account_id`` in the config: nothing is filled for it."""
    env = _config(tmp_path, graph_id="g-cfg", account_id="", iam_role="Admin")
    cli.fill_env(env)
    assert "NEPTUNE_MEMORY_AWS_ACCOUNT_ID" not in env and env["NEPTUNE_MEMORY_AWS_ROLE"] == "Admin"


def test_no_graph_anywhere_exits_1_before_graph(tmp_path, capsys):
    env = _config(tmp_path)  # config without graph_id
    q = Spy()
    code, out = _run(["status", "--scope", SCOPE], environ=env, query=q, capsys=capsys,
                     handlers={"status": lambda ctx: 0})
    assert code == cli.ERROR and q.calls == []
    assert "memory graph" in out.out
    _lines_ok(out.out + out.err)


def test_unreadable_config_is_no_config(tmp_path):
    env = _config(tmp_path)
    cli.config_path(env).write_text("{not json")
    assert cli.fill_env(env) == [] and "NEPTUNE_GRAPH_ID" not in env


# ── scope resolution and handler dispatch ────────────────────────────────

def test_handler_gets_resolved_scope_and_its_exit(capsys):
    seen = []

    def status(ctx):
        seen.append((ctx.verb, ctx.scope_iri, ctx.args.scope, ctx.extra))
        return cli.NEEDS_PERSON

    q = Spy()
    code, _ = _run(["status", "--scope", SCOPE, "--json"], query=q, capsys=capsys,
                   handlers={"status": status})
    assert code == cli.NEEDS_PERSON
    assert seen == [("status", SCOPE_IRI, SCOPE, ["--json"])]
    assert len(q.calls) == 1
    cypher, params = q.calls[0]
    assert params == {"suffix": f"/scope/{SCOPE}"}


def test_unknown_scope_exits_1_plain(capsys):
    called = []
    code, out = _run(["status", "--scope", SCOPE], query=Spy(rows=[]), capsys=capsys,
                     handlers={"status": lambda ctx: called.append(1) or 0})
    assert code == cli.ERROR and called == []
    assert "No project" in out.out
    _lines_ok(out.out + out.err)


def test_expired_graph_credentials_exit_4(capsys):
    from botocore.exceptions import ClientError
    exc = ClientError({"Error": {"Code": "ExpiredTokenException",
                                 "Message": "The security token included in the request is expired"}},
                      "ExecuteQuery")
    code, out = _run(["status", "--scope", SCOPE], query=Spy(exc=exc), capsys=capsys,
                     handlers={"status": lambda ctx: 0})
    assert code == cli.PAUSED_SIGNIN
    assert "sign-in" in out.out
    _lines_ok(out.out + out.err)


def test_wrapped_credential_retry_failure_exit_4(capsys):
    """graph._raw_query wraps a failed credential retry in a RuntimeError;
    the botocore code is only on its __cause__."""
    from botocore.exceptions import ClientError
    cause = ClientError({"Error": {"Code": "ExpiredTokenException", "Message": "expired"}},
                        "ExecuteQuery")
    try:
        try:
            raise cause
        except ClientError as e:
            raise RuntimeError("Credential retry failed: <redacted>") from e
    except RuntimeError as wrapped:
        exc = wrapped
    code, out = _run(["status", "--scope", SCOPE], query=Spy(exc=exc), capsys=capsys,
                     handlers={"status": lambda ctx: 0})
    assert code == cli.PAUSED_SIGNIN
    _lines_ok(out.out + out.err)


def test_signin_failure_names_its_cause_for_the_operator(capsys, monkeypatch):
    """The operator line names which credential failed, not only the
    exception type ("RuntimeError")."""
    from botocore.exceptions import ClientError
    monkeypatch.setenv("AWS_PROFILE", "nm-worker")
    monkeypatch.delenv("NEPTUNE_MEMORY_AWS_PROFILE", raising=False)
    cause = ClientError({"Error": {"Code": "ExpiredTokenException", "Message":
                                   "token expired for arn:aws:iam::111122223333:role/x "
                                   "read from /Users/x/.aws/credentials"}}, "ExecuteQuery")
    try:
        try:
            raise cause
        except ClientError as e:
            raise RuntimeError("Credential retry failed: x\nRun:\n  hint") from e
    except RuntimeError as wrapped:
        exc = wrapped
    code, out = _run(["status", "--scope", SCOPE], query=Spy(exc=exc), capsys=capsys,
                     handlers={"status": lambda ctx: 0})
    assert code == cli.PAUSED_SIGNIN
    err = out.err.strip().splitlines()[-1]
    assert err.startswith("[neptune-memory-backfill] RuntimeError: code=ExpiredTokenException; "
                          "ClientError: ")
    assert "token expired" in err and err.endswith("; profile=nm-worker (AWS_PROFILE)")
    assert "arn:aws" not in err and "/Users/" not in err and "hint" not in err
    _lines_ok(out.out + out.err)


def test_signin_cause_drops_text_that_would_carry_an_id():
    exc = RuntimeError("Credential error while resolving graph endpoint: graph g-example001")
    line = cli.signin_cause(exc, environ={})
    assert line == "RuntimeError; no AWS profile set" and owner_text_ok(line)
    # The graph client's order: NEPTUNE_MEMORY_AWS_PROFILE before AWS_PROFILE.
    env = {"AWS_PROFILE": "a", "NEPTUNE_MEMORY_AWS_PROFILE": "nm"}
    assert cli.signin_cause(exc, environ=env).endswith("profile=nm (NEPTUNE_MEMORY_AWS_PROFILE)")


def test_access_denied_is_error_not_signin(capsys):
    """AccessDenied is [config] not-permitted, never a sign-in pause."""
    from botocore.exceptions import ClientError
    exc = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "nope"}},
                      "ExecuteQuery")
    code, out = _run(["status", "--scope", SCOPE], query=Spy(exc=exc), capsys=capsys,
                     handlers={"status": lambda ctx: 0})
    assert code == cli.ERROR
    assert "not allowed" in out.out
    _lines_ok(out.out + out.err)


@pytest.mark.parametrize("form", ["wrapped", "raw"])
def test_rejected_graph_keys_exit_4(capsys, form):
    """Keys Neptune Analytics refuses answer AccessDenied "Authentication
    Failed". That is a sign-in failure: the owner is told to sign in again and
    the CLI exits 4, which the supervisor's marker counts. It is never the
    "not allowed to use the language model" line with exit 1."""
    from botocore.exceptions import ClientError
    cause = ClientError({"Error": {"Code": "AccessDeniedException",
                                   "Message": "Authentication Failed"}}, "ExecuteQuery")
    exc = cause
    if form == "wrapped":
        try:
            try:
                raise cause
            except ClientError as e:
                raise RuntimeError(
                    "Credential retry failed: An error occurred (AccessDeniedException) "
                    "when calling the ExecuteQuery operation (reached max retries: 0): "
                    "Authentication Failed\nRun:\n  hint") from e
        except RuntimeError as wrapped:
            exc = wrapped
    code, out = _run(["status", "--scope", SCOPE], query=Spy(exc=exc), capsys=capsys,
                     handlers={"status": lambda ctx: 0})
    assert code == cli.PAUSED_SIGNIN
    assert "sign-in" in out.out and "not allowed" not in out.out
    assert out.err.strip().splitlines()[-1].startswith(
        f"[neptune-memory-backfill] {type(exc).__name__}: code=AccessDeniedException")
    _lines_ok(out.out + out.err)


def test_a_missing_graph_permission_is_still_error_not_signin(capsys):
    """The AccessDenied a missing IAM permission returns is not-permitted
    (exit 1), never a sign-in pause."""
    from botocore.exceptions import ClientError
    exc = ClientError({"Error": {"Code": "AccessDeniedException", "Message":
                                 "User: arn:aws:sts::111122223333:assumed-role/R/s is not "
                                 "authorized to perform: neptune-graph:ReadDataViaQuery"}},
                      "ExecuteQuery")
    code, out = _run(["status", "--scope", SCOPE], query=Spy(exc=exc), capsys=capsys,
                     handlers={"status": lambda ctx: 0})
    assert code == cli.ERROR
    assert "not allowed" in out.out
    _lines_ok(out.out + out.err)


def test_handler_exception_exits_1_plain_never_echoed(capsys):
    def boom(ctx):
        raise RuntimeError("T-0000abcd broke at /Users/x/thing.py")

    code, out = _run(["status", "--scope", SCOPE], capsys=capsys, handlers={"status": boom})
    assert code == cli.ERROR
    assert "T-0000abcd" not in out.out + out.err and "/Users/" not in out.out + out.err
    _lines_ok(out.out + out.err)


# ── the bin script ────────────────────────────────────────────────────────

def _bin(args, tmp_path):
    env = {k: v for k, v in os.environ.items()
           if k not in ("NEPTUNE_GRAPH_ID", "NM_KIROCREW_DATA_DIR", "NEPTUNE_MEMORY_HOME")}
    env["KIROCREW_HOME"] = str(tmp_path / "no-crew")
    return subprocess.run([sys.executable, str(BIN), *args], env=env, capture_output=True,
                          text=True, timeout=60)


def test_bin_help_exits_0(tmp_path):
    r = _bin(["--help"], tmp_path)
    assert r.returncode == 0, r.stderr
    for verb in cli.VERBS:
        assert verb in r.stdout


def test_bin_without_graph_exits_1_plain(tmp_path):
    r = _bin(["status", "--scope", SCOPE], tmp_path)
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert "memory graph" in r.stdout
    _lines_ok(r.stdout + r.stderr)


# ── each verb's --help lists its own options ──────────────────────────────
#
# The verb parsers use add_help=False, so the top-level parser alone would
# list only --scope and "settle --help" would never name --retry.

@pytest.mark.parametrize("verb,opts", [
    ("settle", ["--source", "--retry", "--sweep"]),
    ("revoke-run", ["--run", "--reason", "--dry-run"]),
    ("status", ["--json", "--project"]),
    ("step", ["--repair", "--from", "--to"]),
    ("register", ["--adapter", "--root", "--lookback-days"]),
    ("pin", ["--project-key"]),
    ("record-answers", ["--question", "--answer-file"]),
])
def test_each_verb_help_lists_its_own_options(verb, opts, capsys):
    from neptune_memory.backfill import verbs
    q = Spy()
    assert verbs.main([verb, "--help"], query=q) == cli.OK
    out = capsys.readouterr().out
    for o in ["--scope"] + opts:
        assert o in out, (verb, o, out)
    assert q.calls == []


def test_verb_options_still_reach_the_verb_with_full_help(capsys):
    """The verb's options are not parsed by the top-level parser: they still
    reach the handler in ctx.extra."""
    from neptune_memory.backfill import verbs
    got = []
    code = cli.main(["settle", "--scope", SCOPE, "--retry", "code:a"],
                    environ={"NEPTUNE_GRAPH_ID": "g-x"}, query=Spy(), options=verbs.OPTIONS,
                    handlers={"settle": lambda ctx: got.append(ctx.extra) or 0})
    assert code == cli.OK and got == [["--retry", "code:a"]]


def test_settle_sweep_help_prints_help_and_does_not_sweep(monkeypatch, capsys):
    from neptune_memory.backfill import requeue, verbs
    monkeypatch.setattr(requeue, "main", lambda argv: pytest.fail("the sweep ran"))
    assert verbs.main(["settle", "--sweep", "--help"]) == cli.OK
    assert "--retry" in capsys.readouterr().out


def test_bin_settle_help_lists_retry(tmp_path):
    r = _bin(["settle", "--help"], tmp_path)
    assert r.returncode == 0, r.stderr
    assert "--retry" in r.stdout and "--source" in r.stdout


# ── EMF records stay off an operator's terminal ──────────────────────────

def test_telemetry_quiet_keeps_only_the_emf_line_off_stderr(monkeypatch, capsys):
    """NEPTUNE_MEMORY_TELEMETRY_QUIET=1 drops the stderr copy of the record;
    the JSONL sink still gets the same line. Unset, nothing changes."""
    from neptune_memory import telemetry as T
    sunk = []
    monkeypatch.setattr(T, "_write_jsonl", lambda line, sid: sunk.append(line))
    monkeypatch.delenv(T.QUIET_STDERR_ENV, raising=False)
    rec = T.emit("BackfillQuiet", 1, "success", component="worker")
    loud = capsys.readouterr().err
    assert rec is not None and json.loads(loud) == json.loads(sunk[-1])
    monkeypatch.setenv(T.QUIET_STDERR_ENV, "1")
    assert T.emit("BackfillQuiet", 1, "success", component="worker") is not None
    assert capsys.readouterr().err == "" and len(sunk) == 2
    a, b = json.loads(sunk[0]), json.loads(sunk[1])
    assert a["_aws"]["CloudWatchMetrics"] == b["_aws"]["CloudWatchMetrics"]  # same record shape
    monkeypatch.setenv(T.QUIET_STDERR_ENV, "0")
    T.emit("BackfillQuiet", 1, "success", component="worker")
    assert capsys.readouterr().err.strip()


def test_bin_sets_telemetry_quiet_unless_the_operator_did(tmp_path):
    """The backfill command (operator verbs, exec under worker-loop, the
    sweep under the supervisor) sets the switch; a value already set wins."""
    code = ("import os, runpy, sys\n"
            "import neptune_memory.backfill.verbs as v\n"
            "v.main = lambda: print(os.environ.get('NEPTUNE_MEMORY_TELEMETRY_QUIET')) or 0\n"
            f"sys.argv = ['x']\nrunpy.run_path({str(BIN)!r}, run_name='__main__')\n")
    for preset, want in ((None, "1"), ("0", "0")):
        env = {k: v for k, v in os.environ.items() if k != "NEPTUNE_MEMORY_TELEMETRY_QUIET"}
        # Prepend the repo to the inherited PYTHONPATH, never replace it: a
        # build may supply the dependencies (pydantic, ...) only through
        # PYTHONPATH, so dropping it breaks the child's imports.
        env.update(_NEPTUNE_MEMORY_REEXEC="1", PYTHONPATH=os.pathsep.join(
            p for p in (str(ROOT), os.environ.get("PYTHONPATH", "")) if p))
        if preset is not None:
            env["NEPTUNE_MEMORY_TELEMETRY_QUIET"] = preset
        r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True,
                           text=True, timeout=60, cwd=str(tmp_path))
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip() == want


# ── the MCP settings file a supervisor and a reader use ───────────────────

def _supervisor_fork_env():
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("_bf2_sup_fork", str(ROOT / "bin" /
                                                                       "worker-supervisor"))
    spec = importlib.util.spec_from_loader("_bf2_sup_fork", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod._fork_env


def test_fork_env_carries_nm_mcp_config():
    """A supervisor forked by ``--ensure-running`` keeps the operator's
    MCP settings file and data dir (else its workers read the default file
    and stop every docs source with a reader mismatch)."""
    env = _supervisor_fork_env()({"NM_MCP_CONFIG": "/op/mcp.json",
                                  "NM_KIROCREW_DATA_DIR": "/op/data", "PATH": "/bin"})
    assert env["NM_MCP_CONFIG"] == "/op/mcp.json"
    assert env["NM_KIROCREW_DATA_DIR"] == "/op/data"


def test_reader_mismatch_names_the_settings_file(tmp_path):
    """A missing or changed reader names the MCP settings file it read,
    within the 200 characters the worker log keeps."""
    from neptune_memory.backfill import mcp_client as M
    cfg = tmp_path / "mcp.json"
    cfg.write_text(json.dumps({"mcpServers": {"other": {"command": TRUE}}}))
    with pytest.raises(M.ReaderIdentityMismatch) as e:
        M.host_entry("docs-mcp", cfg)
    assert str(cfg) in str(e.value)[:200] and str(cfg) in e.value.detail
    assert e.value.owner_line == M.READER_MISSING
    with pytest.raises(M.ReaderIdentityMismatch) as e:
        M.host_entry("docs-mcp", tmp_path / "absent.json")
    assert str(tmp_path / "absent.json") in str(e.value)[:200]
    cfg.write_text(json.dumps({"mcpServers": {"docs-mcp": {"command": TRUE}}}))
    with pytest.raises(M.ReaderIdentityMismatch) as e:
        M.verify_reader("docs-mcp", "0" * 64, cfg)
    assert str(cfg) in str(e.value)[:200] and e.value.owner_line == M.READER_CHANGED


# ── the KiroCrew app's connections resolve ────────────────────────────────
#
# The app installs MCP connections into ~/.kiro/crew/mcp.json and
# ~/.kiro/agents/kirocrew.json; register and the worker must read those as
# well as ~/.kiro/settings/mcp.json.

def _home_files(home, settings=None, crew=None, agent=None):
    for rel, servers in ((".kiro/settings/mcp.json", settings), (".kiro/crew/mcp.json", crew),
                         (".kiro/agents/kirocrew.json", agent)):
        if servers is not None:
            p = home / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"mcpServers": servers}))
    return home


@pytest.mark.parametrize("where", ["crew", "agent"])
def test_app_connection_resolves_for_register_and_fetch(tmp_path, monkeypatch, where):
    """A connection only the app configured resolves, and the fetch-time
    check (verify_reader, under the same HOME) accepts its digest."""
    from neptune_memory.backfill import mcp_client as M
    entry = {"command": TRUE, "args": ["--x"]}
    _home_files(tmp_path, settings={"other-mcp": {"command": "/bin/false"}},
                **{where: {"docs-mcp": entry}})
    monkeypatch.setenv("HOME", str(tmp_path))
    assert M.host_entry("docs-mcp") == entry
    got = M.verify_reader("docs-mcp", M.reader_digest(entry))
    assert got["command"] == TRUE


def test_connection_chain_first_match_wins(tmp_path, monkeypatch):
    """kiro-cli's settings come first, so registrations made before the
    chain keep their digests; then the app's crew file, then its agent."""
    from neptune_memory.backfill import mcp_client as M
    s, c, a = ({"command": f"/bin/{n}"} for n in ("s", "c", "a"))
    _home_files(tmp_path, settings={"x": s}, crew={"x": c, "y": c}, agent={"x": a, "y": a, "z": a})
    monkeypatch.setenv("HOME", str(tmp_path))
    assert [M.host_entry(n) for n in "xyz"] == [s, c, a]
    assert M.visible_connections() == ["x", "y", "z"]


def test_connection_chain_miss_names_every_file(tmp_path, monkeypatch):
    """A name in no file names the files read, inside the 200 characters the
    worker log keeps; NM_MCP_CONFIG still means that one file only."""
    from neptune_memory.backfill import mcp_client as M
    _home_files(tmp_path, crew={"docs-mcp": {"command": TRUE}})
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(M.ReaderIdentityMismatch) as e:
        M.host_entry("absent-mcp")
    head = str(e.value)[:200]
    first, *rest = M.config_chain()
    assert str(first) in head and all(str(p.relative_to(tmp_path / ".kiro")) in head for p in rest)
    assert e.value.owner_line == M.READER_MISSING
    only = _home_files(tmp_path / "op", settings={"other": {"command": TRUE}})
    with pytest.raises(M.ReaderIdentityMismatch):
        M.host_entry("docs-mcp", only / ".kiro" / "settings" / "mcp.json")
    assert M.visible_connections(only / ".kiro" / "settings" / "mcp.json") == ["other"]


# ── --project names the scope; no command needs a scope id ────────────────
#
# An agent repeats to the owner every scope id a command prints. Every verb takes
# ``--project <project_key>``: the scope this computer's bootstrap chose (the
# selection file), else the one scope holding a pin under the key.

def _select(tmp_path, monkeypatch, key="proxy-b", scope=SCOPE, graph="g-x"):
    from neptune_memory.backfill import selection
    monkeypatch.setenv("HOME", str(tmp_path))
    return selection.write(key, scope, environ={"NEPTUNE_GRAPH_ID": graph})


def _seen_handler(seen, code=cli.OK):
    def h(ctx):
        seen.append(ctx.scope_iri)
        return code
    return h


def test_project_names_the_selected_scope(tmp_path, monkeypatch, capsys):
    p = _select(tmp_path, monkeypatch)
    assert oct(p.stat().st_mode & 0o777) == "0o600"
    seen, q = [], Spy()
    code, out = _run(["step", "--project", "proxy-b"], query=q, capsys=capsys,
                     handlers={"step": _seen_handler(seen)})
    assert code == cli.OK and seen == [SCOPE_IRI] and out.out == ""
    assert [params for _c, params in q.calls] == [{"suffix": f"/scope/{SCOPE}"}]


def test_project_with_no_selection_takes_the_pinned_scope(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    seen, q = [], Spy()
    code, _ = _run(["status", "--project", "proxy-b"], query=q, capsys=capsys,
                   handlers={"status": _seen_handler(seen)})
    assert code == cli.OK and seen == [SCOPE_IRI]
    assert q.calls[0][1] == {"key": "proxy-b"}


@pytest.mark.parametrize("pins", [[], [{"id": SCOPE_IRI}, {"id": SCOPE_IRI[:-1] + "c"}]])
def test_project_with_no_single_scope_exits_1_plain(pins, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    seen = []
    code, out = _run(["step", "--project", "proxy-b"], query=Spy(rows=pins), capsys=capsys,
                     handlers={"step": _seen_handler(seen)})
    assert code == cli.ERROR and seen == []
    assert out.out.splitlines() == [cli.NO_KEY] and owner_text_ok(cli.NO_KEY)


def test_selection_for_another_graph_is_not_read(tmp_path, monkeypatch, capsys):
    _select(tmp_path, monkeypatch, graph="g-other")
    seen = []
    code, out = _run(["step", "--project", "proxy-b"], query=Spy(rows=[]), capsys=capsys,
                     handlers={"step": _seen_handler(seen)})
    assert code == cli.ERROR and seen == [] and cli.NO_KEY in out.out
    # A file bound to another graph inside this graph's own directory is not
    # read either: the graph_id check, not only the directory.
    from neptune_memory.backfill import selection
    env = {"NEPTUNE_GRAPH_ID": "g-x"}
    p = selection.path("proxy-b", environ=env)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"project_key": "proxy-b", "scope_id": SCOPE.rsplit("/", 1)[-1],
                             "graph_id": "g-other"}))
    assert selection.read("proxy-b", environ=env) is None


@pytest.mark.parametrize("argv,line", [
    (["step", "--project", "bad key"], "BAD_KEY"),
    (["step", "--project", "proxy-b", "--scope", SCOPE], "USAGE"),
])
def test_project_usage_errors_exit_1_before_the_graph(argv, line, capsys):
    line = getattr(cli, line)
    q, seen = Spy(), []
    code, out = _run(argv, query=q, capsys=capsys, handlers={"step": _seen_handler(seen)})
    assert code == cli.ERROR and seen == [] and q.calls == []
    assert out.out.splitlines() == [line] and owner_text_ok(line)


@pytest.mark.parametrize("verb", ["step", "status", "pin", "register", "record-answers", "settle"])
def test_every_verb_help_names_project(verb, capsys):
    from neptune_memory.backfill import verbs
    assert verbs.main([verb, "--help"], query=Spy()) == cli.OK
    import re
    assert re.search(r"--project(?![-\w])", capsys.readouterr().out)


def test_selection_file_rules(tmp_path, monkeypatch):
    """Keyed by project key, separate from the status file, never through a symlink."""
    from neptune_memory.backfill import local_status, selection
    p = _select(tmp_path, monkeypatch)
    # One directory per graph.
    assert p.parent.parent.name == selection.SUBDIR and p.parent.name == "g-x"
    assert p.name == "proxy-b.json"
    assert p.parent != local_status.path(SCOPE_IRI).parent
    assert selection.read("proxy-b", environ={"NEPTUNE_GRAPH_ID": "g-x"}) == SCOPE
    assert selection.read("other-key", environ={}) is None
    with pytest.raises(ValueError):
        selection.path("bad key")
    p.unlink()
    p.symlink_to(tmp_path / "elsewhere.json")
    with pytest.raises(OSError):
        selection.write("proxy-b", SCOPE, environ={"NEPTUNE_GRAPH_ID": "g-x"})
    assert selection.read("proxy-b", environ={"NEPTUNE_GRAPH_ID": "g-x"}) is None


def test_unreadable_selection_is_no_selection(tmp_path, monkeypatch, capsys):
    """A bad key or a selection path that cannot be read
    is no selection (``read`` returns None), so ``--project`` falls back to
    the pin and then says NO_KEY, never a traceback."""
    from neptune_memory.backfill import selection
    monkeypatch.setenv("HOME", str(tmp_path))
    assert selection.read("bad key", environ={}) is None
    d = tmp_path / ".local" / "share" / "neptune-memory" / selection.SUBDIR / "proxy-b.json"
    d.mkdir(parents=True)  # a directory where the file should be
    assert selection.read("proxy-b", environ={}) is None
    code, out = _run(["step", "--project", "proxy-b"], query=Spy(rows=[]), capsys=capsys,
                     handlers={"step": _seen_handler([])})
    assert code == cli.ERROR and out.out.splitlines() == [cli.NO_KEY]
