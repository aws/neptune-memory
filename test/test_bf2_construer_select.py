# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Construer selection: Bedrock only, by account and region (U tier).

A provider that is not detected is not selectable. Every harness binary on
PATH is reported and never run, and Bedrock is selected only in the approved
account and US region. ``test_provider_allowlist`` keeps one case per harness
provider and asserts that each is unselectable.

Also here: ``step``'s model-access check, the output budget read from the app
config, and the construer's handling of keys that expire or cannot be read
while it runs.
"""
import json
import os
import re
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

TEST_DIR = Path(__file__).resolve().parent
ROOT = TEST_DIR.parent
sys.path.insert(0, str(ROOT))

_SAVED = {k: os.environ.get(k) for k in ("NEPTUNE_GRAPH_ID", "NEPTUNE_ANALYTICS_ENDPOINT_URL")}
os.environ.setdefault("NEPTUNE_GRAPH_ID", "local")
os.environ.setdefault("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:1")
import boto3  # noqa: E402
import neptune_memory.graph as graph  # noqa: E402
from neptune_memory.backfill import construal, construer_bedrock, construer_select as cs  # noqa: E402
from neptune_memory.backfill._stub_construer import StubConstruer  # noqa: E402
from neptune_memory.backfill.owner_text import owner_text_ok  # noqa: E402
for _k, _v in _SAVED.items():
    if _v is None:
        os.environ.pop(_k, None)
    else:
        os.environ[_k] = _v

MIN_COLLECTED = 61

MODEL = "us.anthropic.claude-sonnet-5-5"   # a test config value
ACCOUNT = "111122223333"
REGION = "us-east-1"
CFG = construer_bedrock.ConstruerConfig(model_id=MODEL, region=REGION, account=ACCOUNT)


@pytest.fixture(autouse=True)
def _local(monkeypatch):
    monkeypatch.setattr(graph, "_endpoint", None)
    monkeypatch.setattr(graph, "_client", None)
    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", "http://localhost:1")


def _session():
    return boto3.Session(aws_access_key_id="AKIDTEST", aws_secret_access_key="x",
                         region_name=REGION)


@pytest.fixture
def fake_bin(tmp_path):
    """Fake harness binaries: each records any run to ``runs.log``."""
    d = tmp_path / "bin"
    d.mkdir()
    log = tmp_path / "runs.log"

    def make(name):
        p = d / name
        p.write_text(f"#!/bin/sh\necho \"{name} $*\" >> {log}\n")
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
        return p
    make.dir, make.log = d, log
    return make


def _which(d):
    import shutil
    return lambda name: shutil.which(name, path=str(d))


def _select(**kw):
    kw.setdefault("environ", {})
    kw.setdefault("config", CFG)
    kw.setdefault("identity", lambda: ACCOUNT)
    kw.setdefault("session", _session())
    kw.setdefault("which", lambda name: None)
    return cs.select(**kw)


# ── selection ──────────────────────────────────────────────────────────────

def test_falls_back_to_bedrock_on_bare_host():
    sel = _select()
    assert isinstance(sel.construer, construer_bedrock.BedrockConstruer)
    assert sel.kind == "bedrock" and sel.needs == ("bedrock",) and sel.notes == ()
    assert sel.as_status() == {"construer": "bedrock", "harness": "none", "model": MODEL,
                               "provider": f"bedrock:{ACCOUNT}:{REGION}",
                               "needs": ["bedrock"], "not_selectable": []}


@pytest.mark.parametrize("param", ["claude_anthropic_api", "claude_bedrock", "codex_openai",
                                   "codex_bedrock", "kirocli"])
def test_provider_allowlist(param, fake_bin):
    kind = {"claude": "claude", "codex": "codex", "kirocli": "kiro-cli"}[param.split("_")[0]]
    fake_bin(kind)
    # Found on PATH: reported, never run, Bedrock selected.
    sel = _select(which=_which(fake_bin.dir))
    assert sel.kind == "bedrock"
    assert any(n.startswith(f"{kind} found") and "not selectable" in n for n in sel.notes)
    # Asked for by name: refused, whatever its provider would be.
    with pytest.raises(construal.ConstruerUnavailable) as ei:
        _select(environ={"NM_CONSTRUER": f"harness:{kind}"}, which=_which(fake_bin.dir))
    assert ei.value.cause == "construer-not-allowed" and owner_text_ok(ei.value.owner_line)
    assert not fake_bin.log.exists()


def test_codex_never_selected_in_ci(fake_bin):
    """A CI run with codex on PATH selects Bedrock and never runs codex, and
    no CI workflow asks for a harness construer."""
    fake_bin("codex")
    sel = _select(environ={"CI": "true", "GITHUB_ACTIONS": "true"}, which=_which(fake_bin.dir))
    assert sel.kind == "bedrock" and not fake_bin.log.exists()
    workflows = sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
    assert workflows
    for wf in workflows:
        assert not re.search(r"NM_CONSTRUER\W+[\"']?harness:", wf.read_text()), wf.name


def test_private_source_never_unapproved_harness(fake_bin):
    for k in ("claude", "codex", "kiro-cli"):
        fake_bin(k)
    sel = _select(private=True, which=_which(fake_bin.dir))
    assert sel.kind == "bedrock" and len(sel.notes) == 3
    assert not fake_bin.log.exists()


# ── fail-closed selection ──────────────────────────────────────────────────

@pytest.mark.parametrize("account", [None, "222222222222"])
def test_bedrock_account_not_detected_or_other_unselectable(account):
    with pytest.raises(construal.ConstruerUnavailable) as ei:
        _select(identity=lambda: account)
    assert ei.value.cause == "construer-not-allowed"
    assert ei.value.verdict_class == "config" and owner_text_ok(ei.value.owner_line)
    assert (account or "not detected") in ei.value.detail


def test_identity_lookup_failure_is_not_detected():
    """An STS failure that is not a sign-in
    problem (endpoint down, access denied) is "account not detected"."""
    from botocore.exceptions import ClientError, EndpointConnectionError

    def down():
        raise EndpointConnectionError(endpoint_url="https://sts.us-east-1.amazonaws.com")

    def denied():
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}},
                          "GetCallerIdentity")
    for fn in (down, denied):
        with pytest.raises(construal.ConstruerUnavailable) as ei:
            _select(identity=fn)
        assert ei.value.cause == "construer-not-allowed" and "not detected" in ei.value.detail


def test_identity_signin_failure_stays_a_signin_error():
    """Expired or missing credentials are a sign-in problem (the CLI's exit 4),
    never relabelled as an account that is not permitted."""
    from botocore.exceptions import ClientError, NoCredentialsError
    from neptune_memory.backfill import cli
    from neptune_memory.backfill.owner_text import SIGNIN_AWS, translate

    def expired():
        raise ClientError({"Error": {"Code": "ExpiredToken", "Message": "expired"}},
                          "GetCallerIdentity")

    def none():
        raise NoCredentialsError()
    for fn in (expired, none):
        with pytest.raises(Exception) as ei:
            _select(identity=fn)
        assert not isinstance(ei.value, construal.ConstruerUnavailable)
        assert translate(cli._chain_text(ei.value)) == SIGNIN_AWS


@pytest.mark.parametrize("field,value", [("region", "eu-west-1"), ("region", ""),
                                         ("model_id", "global.anthropic.claude-sonnet-5-5"),
                                         ("account", "12345")])
def test_bedrock_setting_off_the_allowlist_unselectable(field, value):
    import dataclasses
    with pytest.raises(construal.ConstruerUnavailable) as ei:
        _select(config=dataclasses.replace(CFG, **{field: value}))
    assert ei.value.cause == "construer-setting" and owner_text_ok(ei.value.owner_line)


def test_no_approved_model_is_a_config_refusal(tmp_path):
    env = {"NM_KIROCREW_DATA_DIR": str(tmp_path)}
    (tmp_path / "config.json").write_text(json.dumps({"graph_id": "g", "aws_region": REGION}))
    with pytest.raises(construal.ConstruerUnavailable) as ei:
        _select(environ=env, config=None)
    assert ei.value.cause == "no-construer" and ei.value.owner_line == cs.NO_CONSTRUER
    assert owner_text_ok(cs.NO_CONSTRUER)


def test_config_read_from_app_config_json(tmp_path):
    env = {"NM_KIROCREW_DATA_DIR": str(tmp_path)}
    (tmp_path / "config.json").write_text(json.dumps(
        {"construer_model_id": MODEL, "construer_account": ACCOUNT, "aws_region": REGION}))
    assert cs.load_config(env) == CFG
    sel = _select(environ=env, config=None)
    assert sel.construer.cfg == CFG


@pytest.mark.parametrize("cfg, want", [
    ({"construer_region": "us-east-2", "aws_region": "us-west-2"}, "us-east-2"),  # its own wins
    ({"construer_region": " us-east-2 ", "aws_region": ""}, "us-east-2"),
    ({"aws_region": "us-east-1"}, "us-east-1"),              # the graph's US region
    ({"aws_region": ""}, cs.DEFAULT_CONSTRUER_REGION),       # none chosen (app default)
    ({}, cs.DEFAULT_CONSTRUER_REGION),
    ({"aws_region": "eu-west-1"}, cs.DEFAULT_CONSTRUER_REGION),  # no US region
    ({"construer_region": None, "aws_region": None}, cs.DEFAULT_CONSTRUER_REGION),
])
def test_construer_region_has_a_us_default(cfg, want):
    """ the app's aws_region now defaults to "" and may name
    a non-US region; the us. profiles need a US region, so a fresh install
    with a model and no construer_region must not stop with a [config] error."""
    assert cs.construer_region(cfg) == want
    assert cs.DEFAULT_CONSTRUER_REGION == "us-west-2"  # aws_region's default before schema 2


def test_a_fresh_install_without_a_construer_region_runs(tmp_path):
    env = {"NM_KIROCREW_DATA_DIR": str(tmp_path)}
    (tmp_path / "config.json").write_text(json.dumps(
        {"construer_model_id": MODEL, "construer_account": ACCOUNT, "aws_region": ""}))
    cfg = cs.load_config(env)
    assert cfg.region == cs.DEFAULT_CONSTRUER_REGION
    construer_bedrock.check_config(cfg)  # a [config] stop would raise here


def test_model_id_never_a_code_literal():
    """The model id is a config value. No v2 construer module spells one."""
    pat = re.compile(r"""["'](?:(?:us|global)\.)?anthropic\.[a-z]""")
    for name in ("construal.py", "construer_bedrock.py", "construer_select.py"):
        src = (ROOT / "neptune_memory" / "backfill" / name).read_text()
        assert not pat.search(src), name


@pytest.mark.parametrize("value,endpoint,expect", [
    ("bedrock", "http://localhost:1", "bedrock"),
    ("stub:fixed", "http://localhost:1", "stub"),
    ("bedrock", "https://g-x.us-east-1.neptune-graph.amazonaws.com", "bedrock"),
    ("nonsense", "https://g-x.us-east-1.neptune-graph.amazonaws.com", "bedrock"),
])
def test_override_local_only(value, endpoint, expect, monkeypatch):
    monkeypatch.setenv("NEPTUNE_ANALYTICS_ENDPOINT_URL", endpoint)
    sel = _select(environ={"NM_CONSTRUER": value})
    assert sel.kind == expect
    if expect == "stub":
        assert isinstance(sel.construer, StubConstruer)


def test_unknown_override_refused_on_local():
    with pytest.raises(construal.ConstruerUnavailable):
        _select(environ={"NM_CONSTRUER": "nonsense"})


def test_owner_lines_are_plain():
    for line in (cs.NO_CONSTRUER, cs.HARNESS_REFUSED, construer_bedrock.BAD_SETTING,
                 construal.TRUNCATED_TEMPLATE.format(n=3, source="#eng-team")):
        assert owner_text_ok(line), line


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-vs", "-p", "no:cacheprovider"]))


# ── step's model-access check ──────────────────────────────────────────────

def _bedrock_construer():
    import boto3
    from botocore.stub import Stubber
    from neptune_memory.backfill.construer_bedrock import BedrockConstruer, ConstruerConfig
    cfg = ConstruerConfig(model_id="us.vendor.model-x", region="us-east-1", account=ACCOUNT)
    session = boto3.Session(aws_access_key_id="AKIDTEST", aws_secret_access_key="x",
                            region_name="us-east-1")
    c = BedrockConstruer.from_config(cfg, session=session)
    return c, Stubber(c.client)


@pytest.mark.parametrize("code,cause", [("ValidationException", "construer-config"),
                                        ("ResourceNotFoundException", "model-not-found"),
                                        ("AccessDeniedException", "not-permitted"),
                                        ("ExpiredTokenException", "auth-expired")])
def test_bedrock_model_check_is_one_invoke(code, cause):
    c, stub = _bedrock_construer()
    stub.add_client_error("invoke_model", service_error_code=code, http_status_code=400)
    from neptune_memory.backfill import model_check as MC
    with stub, pytest.raises(MC.CheckFailed) as e:
        MC.probe(c)
    stub.assert_no_pending_responses()
    assert e.value.cause == cause and owner_text_ok(e.value.line)
    assert (e.value.exit_code == 4) == (cause == "auth-expired")


def test_bedrock_model_check_ok_and_stub_needs_none():
    import io
    from botocore.response import StreamingBody
    from neptune_memory.backfill import model_check as MC
    c, stub = _bedrock_construer()
    raw = json.dumps({"content": [{"type": "text", "text": "ok"}]}).encode()
    stub.add_response("invoke_model", {"body": StreamingBody(io.BytesIO(raw), len(raw)),
                                       "contentType": "application/json"})
    with stub:
        MC.probe(c)
    stub.assert_no_pending_responses()
    MC.probe(object())  # not a Bedrock construer (the local stub): nothing to check


# ── step's model check while the edition's credential session is in use ────

@pytest.mark.parametrize("name", ["PartialCredentialsError", "CredentialRetrievalError"])
def test_model_check_unreadable_keys_is_signin(name):
    """Keys the SDK cannot read (a half-written session file, a credential
    process that did not answer) are a sign-in, exit 4, not "the model did not
    answer" (exit 1)."""
    from botocore import exceptions as BE
    from neptune_memory.backfill import model_check as MC
    raised = {"PartialCredentialsError": BE.PartialCredentialsError(
                  provider="shared-credentials-file", cred_var="aws_secret_access_key"),
              "CredentialRetrievalError": BE.CredentialRetrievalError(
                  provider="custom-process", error_msg="no answer")}[name]

    class Client:
        def invoke_model(self, **kw):
            raise raised
    c, _ = _bedrock_construer()
    c.client = Client()
    with pytest.raises(MC.CheckFailed) as e:
        MC.probe(c)
    assert e.value.cause == "auth-expired" and e.value.exit_code == 4


#: The directory of a test edition's credential session file (the public
#: edition has none, so the test gives graph an edition that names one).
SESSION_DIR = "cred-session"


class _SessionEdition:
    """An edition with a credential session file and no way to refresh it."""
    credential_session = {"path_part": SESSION_DIR, "child_env": [],
                          "refresh_needs": "a session"}

    def refresh_credentials(self, task_description):
        return False

    def credential_hint(self, profile):
        return "aws sts get-caller-identity"


def _session_env(tmp_path, monkeypatch, **extra):
    """The edition's credential session file in use with nothing written to
    it yet: ``~/.aws`` absent, an empty session credentials file, and the app
    config naming an approved Bedrock model."""
    monkeypatch.setattr(graph, "_edition", lambda: _SessionEdition())
    home = tmp_path / "home"
    home.mkdir()
    creds = tmp_path / SESSION_DIR / "u1" / "credentials"
    creds.parent.mkdir(parents=True)
    creds.write_text("")
    data = tmp_path / "data"
    data.mkdir()
    (data / "config.json").write_text(json.dumps(
        {"construer_model_id": MODEL, "construer_account": ACCOUNT, "aws_region": REGION}))
    for k in [k for k in os.environ if k.startswith("AWS_")]:
        monkeypatch.delenv(k)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(creds))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-config"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("NM_KIROCREW_DATA_DIR", str(data))
    for k, v in extra.items():
        monkeypatch.setenv(k, v)
    assert graph._credential_session_in_use() and not graph._session_credentials_present()
    assert not (home / ".aws").exists()


@pytest.mark.parametrize("extra", [{}, {"AWS_PROFILE": "prof"}],
                         ids=["nothing-written", "named-profile-not-written"])
def test_step_model_check_in_credential_session_is_signin_not_a_crash(tmp_path, monkeypatch,
                                                                       capsys, extra):
    """No keys yet (STS answers NoCredentialsError) or a profile name the
    session file does not hold (boto3 raises ProfileNotFound): ``step``'s real
    model check, real selection and real boto3, stops with the sign-in line,
    exit 4, never a raw botocore error."""
    from neptune_memory.backfill import cli, step as SP
    from neptune_memory.backfill import model_check as MC
    from neptune_memory.backfill.owner_text import SIGNIN_AWS
    _session_env(tmp_path, monkeypatch, **extra)
    with pytest.raises(MC.CheckFailed) as e:
        SP.Deps().model_check(None)
    assert (e.value.cause, e.value.line, e.value.exit_code) == ("auth-expired", SIGNIN_AWS,
                                                                 cli.PAUSED_SIGNIN)
    err = capsys.readouterr().err
    assert "Traceback" not in err and len(err.splitlines()) <= 1, err


# ── the output budget is a config value ────────────────────────────────────

def test_max_tokens_read_from_app_config_json(tmp_path):
    env = {"NM_KIROCREW_DATA_DIR": str(tmp_path)}
    base = {"construer_model_id": MODEL, "construer_account": ACCOUNT, "aws_region": REGION}
    (tmp_path / "config.json").write_text(json.dumps(base))
    assert cs.load_config(env).max_tokens == construer_bedrock.DEFAULT_MAX_TOKENS
    # 28000: under the read-timeout bound; 40000 is refused.
    (tmp_path / "config.json").write_text(json.dumps(dict(base, construer_max_tokens=28000)))
    cfg = cs.load_config(env)
    assert cfg.max_tokens == 28000
    assert _select(environ=env, config=None).construer.cfg.max_tokens == 28000
    (tmp_path / "config.json").write_text(json.dumps(dict(base, construer_max_tokens=40000)))
    with pytest.raises(construal.ConstruerUnavailable):
        _select(environ=env, config=None)


@pytest.mark.parametrize("value", ["16384", 999_999, 12, None, False])
def test_bad_max_tokens_is_a_config_refusal_not_a_silent_default(tmp_path, value):
    env = {"NM_KIROCREW_DATA_DIR": str(tmp_path)}
    (tmp_path / "config.json").write_text(json.dumps(
        {"construer_model_id": MODEL, "construer_account": ACCOUNT, "aws_region": REGION,
         "construer_max_tokens": value}))
    with pytest.raises(construal.ConstruerUnavailable) as ei:
        _select(environ=env, config=None)
    assert ei.value.cause == "construer-setting" and ei.value.verdict_class == "config"
    assert owner_text_ok(ei.value.owner_line)


# ── keys that expire under a running executor ──────────────────────────────
#
# A construer client built once from the keys in ~/.aws/credentials
# (botocore's shared-file provider: static keys, never refreshed) keeps
# signing with the old keys after a credential tool writes new ones, until
# InvokeModel answers ExpiredTokenException and the attempt ends exit 4.
# These rows run the production path (``from_config`` with no session: a
# default boto3 Session over a real credentials file) and answer each request
# at botocore's ``before-send``, so nothing reaches the network.

# Split so the source holds no key-shaped literal (the oss-gate credential scan).
OLD_KEY = "AKIA" + "OLDOLDOLDOLD0000"
NEW_KEY = "AKIA" + "NEWNEWNEWNEW1111"


class _Raw:
    def __init__(self, data: bytes):
        self.data = data

    def stream(self, **_kw):
        yield self.data

    def read(self, *_a, **_kw):
        data, self.data = self.data, b""
        return data


def _creds_file(path, key):
    path.write_text(f"[default]\naws_access_key_id = {key}\n"
                    f"aws_secret_access_key = secret-{key}\n")


@pytest.fixture
def creds(tmp_path, monkeypatch):
    """A real credentials file for the default profile, and every request
    answered at ``before-send`` by the signing key: ``answers[key]`` is
    ``"ok"`` or an error code. ``seen`` lists the key of every request."""
    from botocore.awsrequest import AWSResponse
    path = tmp_path / "credentials"
    _creds_file(path, OLD_KEY)
    (tmp_path / "config").write_text("")
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE",
              "AWS_DEFAULT_PROFILE", "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
              "AWS_CONTAINER_CREDENTIALS_FULL_URI", "AWS_WEB_IDENTITY_TOKEN_FILE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(path))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    seen, answers = [], {OLD_KEY: "ExpiredTokenException", NEW_KEY: "ok"}

    def answer(request, **_kw):
        auth = request.headers.get("Authorization", b"")
        auth = auth.decode() if isinstance(auth, bytes) else auth
        key = re.search(r"Credential=([A-Z0-9]+)/", auth).group(1)
        seen.append(key)
        what = answers.get(key, "UnrecognizedClientException")
        if what == "ok":
            body = json.dumps({"content": [{"type": "text", "text": "answer"}],
                               "stop_reason": "end_turn"}).encode()
            return AWSResponse(request.url, 200, {"Content-Type": "application/json"},
                               _Raw(body))
        body = json.dumps({"message": f"{what} from the test"}).encode()
        return AWSResponse(request.url, 403, {"x-amzn-ErrorType": what,
                                              "Content-Type": "application/json"}, _Raw(body))

    real = boto3.Session

    def session(*a, **kw):
        s = real(*a, **kw)
        # Last, so the construer's own before-send hook (registered on the
        # client) runs before the answer short-circuits the send.
        s.events.register_last("before-send.bedrock-runtime.InvokeModel", answer)
        return s
    monkeypatch.setattr(boto3, "Session", session)
    return SimpleNamespace(path=path, seen=seen, answers=answers)


def _prompt():
    return SimpleNamespace(units=[], text="read this")


def test_expired_keys_are_read_again_from_the_credentials_file_and_the_call_retried(creds):
    c = construer_bedrock.BedrockConstruer.from_config(CFG)
    _creds_file(creds.path, NEW_KEY)  # new keys written after the client was built
    answer = c.complete(_prompt())
    assert answer.text == "answer"
    assert creds.seen == [OLD_KEY, NEW_KEY]
    # The rebuilt client is kept: the next call signs with the new keys at once.
    c.complete(_prompt())
    assert creds.seen == [OLD_KEY, NEW_KEY, NEW_KEY]


def test_the_retry_after_new_keys_is_made_once_then_the_error_is_raised(creds):
    from botocore.exceptions import ClientError
    creds.answers[NEW_KEY] = "ExpiredTokenException"
    c = construer_bedrock.BedrockConstruer.from_config(CFG)
    _creds_file(creds.path, NEW_KEY)
    with pytest.raises(ClientError) as ei:
        c.complete(_prompt())
    assert ei.value.response["Error"]["Code"] == "ExpiredTokenException"
    assert creds.seen == [OLD_KEY, NEW_KEY]


@pytest.mark.parametrize("code", ["UnrecognizedClientException", "InvalidClientTokenId"])
def test_keys_the_service_does_not_know_are_read_again_too(creds, code):
    creds.answers[OLD_KEY] = code
    c = construer_bedrock.BedrockConstruer.from_config(CFG)
    _creds_file(creds.path, NEW_KEY)
    assert c.complete(_prompt()).text == "answer"
    assert creds.seen == [OLD_KEY, NEW_KEY]


@pytest.mark.parametrize("code", ["AccessDeniedException", "ValidationException",
                                  "ThrottlingException"])
def test_other_errors_are_never_retried_with_new_keys(creds, code, monkeypatch):
    from botocore.exceptions import ClientError
    monkeypatch.setattr("time.sleep", lambda s: None)
    creds.answers[OLD_KEY] = code
    c = construer_bedrock.BedrockConstruer.from_config(
        construer_bedrock.ConstruerConfig(model_id=MODEL, region=REGION, account=ACCOUNT,
                                          max_attempts=1))
    _creds_file(creds.path, NEW_KEY)
    with pytest.raises(ClientError):
        c.complete(_prompt())
    # A throttle gets the embedding call's bounded retry on the same keys:
    # 1 + graph._EMBED_MAX_RETRIES requests; the others are sent once.
    sent = 1 + graph._EMBED_MAX_RETRIES if code == "ThrottlingException" else 1
    assert creds.seen == [OLD_KEY] * sent


def test_the_rebuilt_client_keeps_the_attempt_hook(creds):
    """The executor's progress touch fires before every HTTP attempt, on the
    rebuilt client too (the idle deadline must not see a retry as silence)."""
    c = construer_bedrock.BedrockConstruer.from_config(CFG)
    hooks = []
    c.on_attempt = lambda: hooks.append(len(creds.seen))
    _creds_file(creds.path, NEW_KEY)
    c.complete(_prompt())
    c.complete(_prompt())
    # One touch before each of the three requests (old, new, new).
    assert hooks == [0, 1, 2] and creds.seen == [OLD_KEY, NEW_KEY, NEW_KEY]


def test_an_injected_session_is_not_rebuilt(creds):
    """A caller that passes its own session (the model check, tests) gets the
    old behaviour: one request, the error raised."""
    from botocore.exceptions import ClientError
    c = construer_bedrock.BedrockConstruer.from_config(CFG, session=boto3.Session(
        region_name=REGION))
    _creds_file(creds.path, NEW_KEY)
    with pytest.raises(ClientError):
        c.complete(_prompt())
    assert creds.seen == [OLD_KEY]


def test_one_expiry_across_construal_threads_makes_one_new_client(creds, monkeypatch):
    """The construal threads call ``complete`` at once.
    When all of them fail on the expired keys, the keys are read again once
    and every thread's call is repeated on that one new client."""
    import threading
    n = 4
    c = construer_bedrock.BedrockConstruer.from_config(CFG)
    made = []
    real_new = c._new_session

    def counted():
        made.append(1)
        return real_new()
    monkeypatch.setattr(c, "_new_session", counted)
    _creds_file(creds.path, NEW_KEY)
    # Every thread sends on the old client before any rebuild: the old-key
    # answer waits until all n requests are in.
    barrier = threading.Barrier(n, timeout=10)
    first = c.client

    def hold(request, **_kw):
        auth = request.headers.get("Authorization", b"")
        auth = auth.decode() if isinstance(auth, bytes) else auth
        if OLD_KEY in auth:
            barrier.wait()
    first.meta.events.register_first("before-send.bedrock-runtime.InvokeModel", hold)
    texts, errors = [], []

    def call():
        try:
            texts.append(c.complete(_prompt()).text)
        except Exception as exc:  # noqa: BLE001 — collected for the assertion
            errors.append(exc)
    threads = [threading.Thread(target=call) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors and texts == ["answer"] * n
    assert len(made) == 1 and c.client is not first
    assert creds.seen.count(OLD_KEY) == n and creds.seen.count(NEW_KEY) == n


@pytest.mark.parametrize("name", ["NoCredentialsError", "PartialCredentialsError",
                                  "CredentialRetrievalError"])
def test_credentials_that_cannot_be_read_now_are_read_again(name):
    """A credentials file caught mid-rewrite can
    read as missing or partial, and a credential_process provider can fail to
    answer once; a fresh read may already succeed. The same names the
    project's credential classifier counts as auth (``telemetry.py``)."""
    import io
    from botocore import exceptions as BE
    raised = {"NoCredentialsError": BE.NoCredentialsError(),
              "PartialCredentialsError": BE.PartialCredentialsError(
                  provider="shared-credentials-file", cred_var="aws_secret_access_key"),
              "CredentialRetrievalError": BE.CredentialRetrievalError(
                  provider="custom-process", error_msg="the credential process timed out")}[name]
    made = []

    class Client:
        def __init__(self, fails):
            self.fails = fails

        def invoke_model(self, **kw):
            if self.fails:
                raise raised
            body = json.dumps({"content": [{"type": "text", "text": "ok"}]}).encode()
            return {"body": io.BytesIO(body)}

    def new_session():
        made.append(1)
        return SimpleNamespace(client=lambda *a, **kw: Client(fails=False))
    c = construer_bedrock.BedrockConstruer(Client(fails=True), CFG, None,
                                           new_session=new_session)
    assert c.complete(_prompt()).text == "ok" and made == [1]


@pytest.mark.parametrize("name", ["NoCredentialsError", "PartialCredentialsError",
                                  "CredentialRetrievalError"])
def test_model_check_credentials_that_cannot_be_read_are_a_sign_in(name):
    """step's model check must not call a partial or unreadable credential
    "unavailable" (exit 1, try again later): all three are the sign-in cause
    (exit 4), the names the construer reads again above."""
    from botocore import exceptions as BE
    from neptune_memory.backfill import model_check as MC
    raised = {"NoCredentialsError": BE.NoCredentialsError(),
              "PartialCredentialsError": BE.PartialCredentialsError(
                  provider="shared-credentials-file", cred_var="aws_secret_access_key"),
              "CredentialRetrievalError": BE.CredentialRetrievalError(
                  provider="custom-process", error_msg="the credential process timed out")}[name]

    class Client:
        def invoke_model(self, **kw):
            raise raised
    c = construer_bedrock.BedrockConstruer(Client(), CFG, None)
    with pytest.raises(MC.CheckFailed) as e:
        MC.probe(c)
    assert e.value.cause == "auth-expired"


# ── the construer's model call gets a bounded retry ────────────────────────

class _FlakyClient:
    """invoke_model raises ``codes`` in turn, then answers."""

    def __init__(self, codes):
        self.codes, self.sent = list(codes), 0

    def invoke_model(self, **kw):
        from botocore.exceptions import ClientError
        self.sent += 1
        if self.codes:
            raise ClientError({"Error": {"Code": self.codes.pop(0), "Message": "x"}},
                              "InvokeModel")
        return {"ok": True}


@pytest.mark.parametrize("codes,sent,ok", [
    ([], 1, True),
    (["ThrottlingException", "ServiceUnavailableException"], 3, True),
    (["ThrottlingException"] * 3, 4, True),
    (["ThrottlingException"] * 4, 4, False),          # 1 + 3 retries, then raised
    (["ValidationException"], 1, False),              # never retried
])
def test_a_throttled_model_call_is_retried_with_bounds(monkeypatch, codes, sent, ok):
    """With construal_concurrency > 1 Bedrock may throttle; the call is
    retried like the embedding call, then raised unchanged."""
    from botocore.exceptions import ClientError
    slept = []
    monkeypatch.setattr("time.sleep", slept.append)
    c = _FlakyClient(codes)
    if ok:
        assert construer_bedrock._invoke_retrying(c, {}) == {"ok": True}
    else:
        with pytest.raises(ClientError):
            construer_bedrock._invoke_retrying(c, {})
    assert c.sent == sent
    assert len(slept) == min(sent - 1, graph._EMBED_MAX_RETRIES) and sum(slept) <= 2.5


def test_sdk_never_retries_expired_keys_but_keeps_throttle_retries():
    # botocore's standard mode retries ExpiredToken once on the same keys in
    # newer releases; the construer's needs-retry hook stops that so the keys
    # are read again on the first expired answer. Throttling stays botocore's.
    from neptune_memory.backfill import construer_bedrock as cb
    for code in cb.REREAD_CODES:
        assert cb._no_retry_on_expired_keys(response=(None, {"Error": {"Code": code}})) is False
    for code in ("ThrottlingException", "ServiceUnavailableException", None):
        err = {"Error": {"Code": code}} if code else {}
        assert cb._no_retry_on_expired_keys(response=(None, err)) is None
    assert cb._no_retry_on_expired_keys(response=None) is None


def test_the_expired_keys_hook_is_registered_only_where_botocore_retries_them(monkeypatch):
    # Before botocore 1.43.3 a False needs-retry answer means "retry after 0 s":
    # registering the hook there would loop on expired keys. It is
    # registered only when botocore has its own ExpiredToken retry.
    from types import SimpleNamespace
    from botocore import utils
    from neptune_memory.backfill import construer_bedrock as cb
    def registered(has_checker):
        if has_checker:
            monkeypatch.setattr(utils, "INVALID_CREDENTIAL_ERROR_CODES",
                                frozenset({"ExpiredToken"}), raising=False)
        else:
            monkeypatch.delattr(utils, "INVALID_CREDENTIAL_ERROR_CODES", raising=False)
        names = []
        events = SimpleNamespace(register=lambda name, fn: names.append(name))
        cb.BedrockConstruer(SimpleNamespace(meta=SimpleNamespace(events=events)),
                            cb.ConstruerConfig.__new__(cb.ConstruerConfig))
        return names
    assert "needs-retry.bedrock-runtime.InvokeModel" in registered(True)
    assert "needs-retry.bedrock-runtime.InvokeModel" not in registered(False)
