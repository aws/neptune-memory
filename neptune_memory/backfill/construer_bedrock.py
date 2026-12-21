# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Bedrock construer: a direct ``InvokeModel`` call with no tool channel.

Rules:

* Claude Sonnet 5.5 through the **US regional** inference
  profile (``us.``), never the global profile, because the routing profile
  decides where internal content is processed. The model id is a config value
  (``construer_model_id`` in the app's ``config.json``), never a code literal.
* Bedrock, by account and region, is the only provider. The account check lives in
  ``construer_select``; the region check is here.

The call shape follows an early trial: the inference-profile id, no sampling
parameters (the 5.5 models reject ``temperature``), a ``max_tokens`` output
budget, the first ``text`` block of the answer (never ``content[0]``: a
thinking block may come first), ``read_timeout`` >= 300 s, and an explicit
``retries`` setting so SDK retries are never a default nobody chose. The
client is this construer's own, never the graph layer's Bedrock client, and
the request carries no ``tools`` or ``toolConfig``.

Output budget: the trial's ``max_tokens`` 4096 per
12-unit batch cut off the first 12-commit batch twice. The budget is now
``construer_max_tokens`` in the app's ``config.json`` (default
:data:`DEFAULT_MAX_TOKENS`, at most :data:`MAX_OUTPUT_TOKENS`, the model
card's cap for Claude Sonnet 5.5: "Max output tokens: 128K", Bedrock user
guide ``model-card-anthropic-claude-sonnet-5-5.html``). The same card says
adaptive thinking is on by default, and thinking is output: a request that
omits ``thinking`` spends part of this budget on it. The default stays well
under the cap so one non-streamed answer fits inside the read timeout; a
batch cut off is halved by ``construal.construe_halving`` (a single item cut
off alone is split further). Each answer's
``usage`` block is passed back on the :class:`~construal.Completion`.

Attempts and the idle deadline: one ``complete``
may take ``max_attempts x (read_timeout + connect)``; the default (2 x 310 s)
stays below worker-loop's 900 s idle deadline, where 3 x 300 s did not. The
executor's ``on_attempt`` hook also fires before every HTTP attempt botocore
makes (its ``before-send`` event), so each attempt restarts the deadline.

@module neptune_memory.backfill.construer_bedrock
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from typing import Optional

from neptune_memory.backfill.construal import (
    MAX_UNITS, READ_TIMEOUT, Completion, ConstruerUnavailable, Prompt,
)

ANTHROPIC_VERSION = "bedrock-2023-05-31"
#: The original output budget per batch of at most MAX_UNITS
#: units. Kept as the floor of the configurable budget.
MAX_TOKENS = 4096
#: Default output budget per batch: 24576. A run with ``construer_max_tokens``
#: 8192 in its config had 16 of its 37 calls cut off. It stays far below the cap
#: (128K) because a non-streamed answer has to arrive inside ``read_timeout``
#: (300 s), and a timed-out call costs ``max_attempts`` x 310 s (it is then
#: halved like a cut-off answer, and :data:`SAFE_TOKENS_PER_S` bounds the
#: budget). One measured run's output rate was 150 to 163 tokens/s (output
#: tokens over each batch's construal time, from its worker log and
#: telemetry), so 24576
#: tokens take about 164 s at the slowest, 55% of ``read_timeout``; 32768
#: would take 218 s (73%).
DEFAULT_MAX_TOKENS = 24576
#: Claude Sonnet 5.5's output cap on Bedrock ("Max output tokens: 128K",
#: model card, read 2026-11-03). A configured budget above it is refused.
MAX_OUTPUT_TOKENS = 128_000
#: The 12-unit p95 was 11.5 s; the floor leaves room for a slow region.
MIN_READ_TIMEOUT_S = 300
#: Output tokens per second the budget check assumes: about 2/3 of the
#: slowest rate one test run measured (150 to 163 tokens/s, at
#: per-task concurrency 1 and from batch averages). A ``construer_max_tokens``
#: above ``read_timeout`` x this rate (30,000 at the 300 s floor) is refused
#: by :func:`check_config`: a non-streamed answer that long may not arrive in
#: time. The budget is capped rather than the timeout raised, because a
#: longer timeout stretches every hung call toward the 900 s idle deadline
#: (``max_attempts`` x (read_timeout + connect) must stay under it).
SAFE_TOKENS_PER_S = 100
#: Seconds to open the connection (botocore ``connect_timeout``).
CONNECT_TIMEOUT_S = 10

#: The US regional inference profile only: ``us.<vendor>.<model>``.
_PROFILE = re.compile(r"^us\.[a-z0-9-]+\.[A-Za-z0-9._:-]+$")
_ACCOUNT = re.compile(r"^\d{12}$")
_US_REGION = re.compile(r"^us-[a-z]+-\d$")

#: Owner line for a construer setting the backfill may not use. Passes
#: owner_text_ok (asserted by test_bf2_construer_select).
BAD_SETTING = ("The language model setting for the backfill on this computer is not one it "
               "may use, so nothing was read. Ask the person who set up NeptuneMemory to "
               "fix it, then retry.")


@dataclass(frozen=True)
class ConstruerConfig:
    """Where the Bedrock construer may run: the model, account and region the
    deployment approved."""

    model_id: str
    region: str
    account: str
    #: Total attempts per call, the first one included. 2 x (300 + 10) s fits
    #: inside the 900 s idle deadline; 3 x 300 s equalled it.
    max_attempts: int = 2
    read_timeout: int = MIN_READ_TIMEOUT_S
    #: Output budget per call (``construer_max_tokens``).
    max_tokens: int = DEFAULT_MAX_TOKENS


def check_config(cfg: ConstruerConfig) -> None:
    """Refuse a configuration the model and region rules do not allow, before any request.

    @raises ConstruerUnavailable (``[config]``) naming the rule broken
    """
    def refuse(detail: str):
        raise ConstruerUnavailable("construer-setting", BAD_SETTING, detail)

    if not _PROFILE.match(cfg.model_id or ""):
        refuse("construer_model_id must be a US regional inference profile id "
               "(us.<vendor>.<model>); a bare foundation-model id or the global. "
               "profile is refused")
    if not _US_REGION.match(cfg.region or ""):
        refuse("construer_region must be a US region for the us. profile")
    if not _ACCOUNT.match(cfg.account or ""):
        refuse("construer_account must be the 12-digit account Bedrock is approved in")
    if not isinstance(cfg.max_attempts, int) or not 1 <= cfg.max_attempts <= 10:
        refuse("construer max_attempts must be 1 to 10")
    if not isinstance(cfg.read_timeout, int) or cfg.read_timeout < MIN_READ_TIMEOUT_S:
        refuse(f"construer read_timeout must be at least {MIN_READ_TIMEOUT_S} s")
    if isinstance(cfg.max_tokens, bool) or not isinstance(cfg.max_tokens, int) \
            or not MAX_TOKENS <= cfg.max_tokens <= MAX_OUTPUT_TOKENS:
        refuse(f"construer_max_tokens must be a whole number from {MAX_TOKENS} to "
               f"{MAX_OUTPUT_TOKENS} (the model's output cap)")
    if cfg.max_tokens > safe_max_tokens(cfg.read_timeout):
        refuse(f"construer_max_tokens must be at most {safe_max_tokens(cfg.read_timeout)}: "
               f"an answer that long may not arrive inside the {cfg.read_timeout} s read "
               f"timeout at {SAFE_TOKENS_PER_S} tokens/s")


def safe_max_tokens(read_timeout: int) -> int:
    """The largest output budget that arrives inside ``read_timeout`` at
    :data:`SAFE_TOKENS_PER_S`."""
    return int(read_timeout) * SAFE_TOKENS_PER_S


#: Error codes that mean "these keys are no longer good" (expired, or not
#: known to the service: a key pair replaced under us). Only these make the
#: construer read the credentials file again; AccessDenied is a permission,
#: not a sign-in, and is never retried (the same split as model_check._AUTH).
REREAD_CODES = frozenset({"ExpiredToken", "ExpiredTokenException",
                          "UnrecognizedClientException", "InvalidClientTokenId"})
#: botocore errors raised before any request, when the keys cannot be read.
REREAD_ERRORS = frozenset({"NoCredentialsError", "PartialCredentialsError",
                           "CredentialRetrievalError"})


def _keys_expired(exc: BaseException) -> bool:
    """True when ``exc`` says the client's keys are no longer good."""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = (response.get("Error") or {}).get("Code")
        if code:
            return code in REREAD_CODES
    # The keys could not be read right now: the file was empty or half
    # written for a moment (a credential tool rewriting it), or a credential
    # process did not answer once. A fresh read may already succeed. The same
    # names the project's credential classifier counts as auth (telemetry.py).
    return type(exc).__name__ in REREAD_ERRORS


def _sdk_retries_expired_keys() -> bool:
    """True when this botocore's standard mode retries ExpiredToken itself.

    The checker ships with ``botocore.utils.INVALID_CREDENTIAL_ERROR_CODES``
    (botocore 1.45.0 and later). Only such a botocore gets the hook: botocore before
    1.43.3 reads a ``False`` needs-retry answer as "retry after 0 s", so the
    hook would loop on the same expired keys there. Every botocore with the
    checker reads ``False`` as "no retry"."""
    try:
        from botocore import utils
    except ImportError:
        return False
    return hasattr(utils, "INVALID_CREDENTIAL_ERROR_CODES")


def _no_retry_on_expired_keys(response=None, **_kwargs):
    """botocore ``needs-retry`` for InvokeModel: no SDK retry for a
    :data:`REREAD_CODES` answer. botocore's standard mode retries
    ExpiredToken / ExpiredTokenException once on the same keys (its
    ``InvalidCredentialRetryableChecker``, in newer releases); that request
    can only fail again, so :meth:`BedrockConstruer.complete` reads the keys
    again at once instead. ``False`` stops the retry (botocore's endpoint
    treats it as "no retry" and stops at the first non-None answer); ``None``
    leaves every other error, throttling included, to botocore."""
    if not response:
        return None
    parsed = response[1] if isinstance(response, tuple) and len(response) > 1 else None
    code = ((parsed or {}).get("Error") or {}).get("Code") if isinstance(parsed, dict) else None
    return False if code in REREAD_CODES else None


def _client_for(session, cfg: ConstruerConfig):
    from botocore.config import Config
    return session.client(
        "bedrock-runtime", region_name=cfg.region,
        config=Config(read_timeout=cfg.read_timeout, connect_timeout=CONNECT_TIMEOUT_S,
                      # total_max_attempts, not max_attempts: botocore stores
                      # max_attempts as total_max_attempts = n + 1.
                      retries={"total_max_attempts": cfg.max_attempts,
                               "mode": "standard"}))


class BedrockConstruer:
    """``Construer`` over Bedrock ``InvokeModel``.

    Keys that expire under a long run: a
    ``boto3.Session`` over keys in ``~/.aws/credentials`` holds them as static
    credentials and never reads the file again, so a client built when an
    exec starts signs with the same keys until they expire (for example one
    hour), even after a credential tool has written new ones. When a call is
    answered with one of :data:`REREAD_CODES` and this construer made its own
    session (``new_session``), it makes a new session (which reads the file
    again), builds a new client on it and repeats the call once. The new
    client is kept for later calls. A second failure is raised. An injected
    session (the model check, tests) is never replaced: one request, as before.
    """

    name = "bedrock"

    def __init__(self, client, cfg: ConstruerConfig, session=None, *, new_session=None):
        import threading
        self.client = client
        self.cfg = cfg
        self.session = session
        #: Makes a session that reads the credentials again; None: never rebuilt.
        self._new_session = new_session
        #: Serialises the rebuild: the construal threads call ``complete`` at
        #: once, and one expiry must make one new client, not one per thread.
        self._rebuild_lock = threading.Lock()
        #: Called before every HTTP attempt (the executor's progress touch);
        #: None outside an executor.
        self.on_attempt = None
        self._register(client)

    def _register(self, client) -> None:
        events = getattr(getattr(client, "meta", None), "events", None)
        if events is not None:
            events.register("before-send.bedrock-runtime.InvokeModel", self._before_send)
            if _sdk_retries_expired_keys():
                # Registered on the operation event, so it runs before
                # botocore's service-level standard retry handler and its
                # answer wins.
                events.register("needs-retry.bedrock-runtime.InvokeModel",
                                _no_retry_on_expired_keys)

    def _fresh_client(self, failed):
        """A client over keys read again, made once per expiry: a thread whose
        call failed on a client another thread has already replaced uses the
        replacement."""
        with self._rebuild_lock:
            if self.client is failed:
                session = self._new_session()
                client = _client_for(session, self.cfg)
                self._register(client)
                self.session, self.client = session, client
                print("[bf2-construe] keys read again after an expired sign-in",
                      file=sys.stderr)
            return self.client

    def _before_send(self, **_kwargs):
        """botocore ``before-send``: one call per attempt, retries included.
        Returns None so the request is sent; a failing hook never stops it."""
        hook = self.on_attempt
        if hook is not None:
            try:
                hook()
            except Exception:  # noqa: BLE001 — progress bookkeeping never fails a call
                pass
        return None

    @classmethod
    def from_config(cls, cfg: ConstruerConfig, *, session=None) -> "BedrockConstruer":
        """The construer exactly as production builds it.

        @param session A ``boto3.Session``; default one for ``cfg.region``
        @raises ConstruerUnavailable for a configuration the model and region rules refuse
        """
        check_config(cfg)
        import boto3

        new_session = None
        if session is None:
            # Ours to replace: a later expired call reads the keys again.
            # boto3.Session is looked up at call time.
            def new_session():
                return boto3.Session(region_name=cfg.region)
            session = new_session()
        client = _client_for(session, cfg)
        return cls(client, cfg, session, new_session=new_session)

    def describe(self) -> dict:
        """What the construal record names (the model on each construal)."""
        return {"harness": "none", "model": self.cfg.model_id,
                "provider": f"bedrock:{self.cfg.account}:{self.cfg.region}"}

    def complete(self, prompt: Prompt) -> Completion:
        if len(prompt.units) > MAX_UNITS:
            raise ValueError(f"a Bedrock construal batch holds at most {MAX_UNITS} units")
        body = {"anthropic_version": ANTHROPIC_VERSION, "max_tokens": self.cfg.max_tokens,
                "messages": [{"role": "user", "content": prompt.text}]}
        kw = dict(modelId=self.cfg.model_id, contentType="application/json",
                  accept="application/json", body=json.dumps(body))
        client = self.client
        try:
            resp = _invoke_retrying(client, kw)
        except Exception as exc:  # noqa: BLE001 — only expired keys are retried
            if _read_timed_out(exc):
                # Handled as a cut-off answer: the
                # batch is halved and its write batch's other batches kept,
                # where the error used to discard every batch of it.
                print("[bf2-construe] the answer did not arrive inside the read timeout",
                      file=sys.stderr, flush=True)
                return Completion(text=None, stop_reason=READ_TIMEOUT, usage=None)
            if self._new_session is None or not _keys_expired(exc):
                raise
            # The service refused the request's signature, so no answer came
            # back to use: the same request is sent once more on the new keys.
            resp = _invoke_retrying(self._fresh_client(client), kw)
        raw = resp["body"]
        data = json.loads(raw.read() if hasattr(raw, "read") else raw)
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else None
        return Completion(text=first_text(data.get("content")), stop_reason=data.get("stop_reason"),
                          usage=usage)


def _invoke_retrying(client, kw: dict):
    """``client.invoke_model(**kw)`` with a bounded retry:
    a transient Bedrock error (throttling, busy, the model's own retryable
    errors: ``graph._EMBED_TRANSIENT_CODES``) left after botocore's own
    attempts is retried up to ``graph._EMBED_MAX_RETRIES`` times with the same
    backoff and jitter as the embedding call (at most about 2.5 s of sleep).
    Any other error, or the last transient one, is raised unchanged; the
    executor then blocks the task [transient] (``executor.MODEL_BUSY``)."""
    import random
    import time
    from neptune_memory import graph
    for attempt in range(graph._EMBED_MAX_RETRIES + 1):
        try:
            return client.invoke_model(**kw)
        except Exception as exc:  # noqa: BLE001 — classified below
            if attempt >= graph._EMBED_MAX_RETRIES or not graph._is_transient_bedrock_error(exc):
                raise
            delay = graph._EMBED_BASE_DELAY * (2 ** attempt) + random.uniform(
                0, graph._EMBED_BASE_DELAY)
            print(f"[bf2-construe] the language model service is busy "
                  f"({exc.response['Error']['Code']}); retry {attempt + 1} of "
                  f"{graph._EMBED_MAX_RETRIES} in {delay:.2f} s", file=sys.stderr, flush=True)
            time.sleep(delay)


def _read_timed_out(exc: BaseException) -> bool:
    """True for botocore's read timeout (``ReadTimeoutError``), after its
    own retries."""
    return type(exc).__name__ == "ReadTimeoutError"


def first_text(content) -> Optional[str]:
    """The first ``text`` block of an Anthropic Messages answer, or None."""
    for block in content or ():
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(
                block.get("text"), str):
            return block["text"]
    return None
