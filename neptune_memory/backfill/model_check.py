# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 model-access check: one Bedrock ``InvokeModel`` (design R10).

``step`` runs this before it hands a run off, so a run never starts for a
model this computer cannot call. Exactly one
``InvokeModel`` with the configured id and ``max_tokens`` 1; no
``ListFoundationModels``. The outcome classes follow S0a:

* ``ValidationException`` -> ``construer-config`` (the configured name is wrong);
* ``ResourceNotFoundException`` -> ``model-not-found``;
* ``AccessDeniedException`` -> ``not-permitted`` (never a sign-in problem);
* an expired or missing credential -> ``auth-expired`` (exit 4).

None of the first three is ``[auth]``; none requeues on a passing probe.
A construer that is not Bedrock (the local test stub) needs no check.

Not here: the preflight need map that lists this check per source family
(its own CR).

@module neptune_memory.backfill.model_check
"""
from __future__ import annotations

import json

from neptune_memory.backfill import cli
from neptune_memory.backfill.owner_text import NOT_PERMITTED, SIGNIN_AWS

LINES = {
    "construer-config": ("The language model name set up on this computer is not right, so "
                         "the backfill did not start. Ask the person who set this up to fix it."),
    "model-not-found": ("The language model set up on this computer could not be found, so "
                        "the backfill did not start. Ask the person who set this up to fix it."),
    "not-permitted": NOT_PERMITTED,
    "auth-expired": SIGNIN_AWS,
    "unavailable": ("The language model did not answer, so the backfill did not start. "
                    "Try again later."),
}
_BY_CODE = {"ValidationException": "construer-config",
            "ResourceNotFoundException": "model-not-found",
            "AccessDeniedException": "not-permitted"}
_AUTH = ("ExpiredToken", "ExpiredTokenException", "InvalidClientTokenId",
         "UnrecognizedClientException")
#: Failures before any request that mean "sign in again": keys that
#: cannot be read now, and a named profile the credentials file does not hold.
#: Inside an agent credential sandbox the last is a vend to a named profile
#: while this process reads the default one.
_SIGNIN_TYPES = ("NoCredentialsError", "PartialCredentialsError",
                 "CredentialRetrievalError", "ProfileNotFound")


def signin_failure(exc: BaseException) -> bool:
    """True when ``exc``, raised while the model check is set up, means a
    person must sign in again (the CLI's own reading, ``owner_text.translate``,
    plus :data:`_SIGNIN_TYPES`)."""
    from neptune_memory.backfill.owner_text import translate
    return type(exc).__name__ in _SIGNIN_TYPES or translate(cli._chain_text(exc)) == SIGNIN_AWS


class CheckFailed(Exception):
    def __init__(self, cause: str):
        super().__init__(cause)
        self.cause = cause
        self.line = LINES[cause]
        self.exit_code = cli.PAUSED_SIGNIN if cause == "auth-expired" else (
            cli.ERROR if cause == "unavailable" else cli.NEEDS_PERSON)


def probe(construer) -> None:
    """One ``InvokeModel``; raises :class:`CheckFailed` when it fails."""
    from neptune_memory.backfill.construer_bedrock import ANTHROPIC_VERSION, BedrockConstruer
    if not isinstance(construer, BedrockConstruer):
        return
    from botocore.exceptions import (BotoCoreError, ClientError, CredentialRetrievalError,
                                     NoCredentialsError, PartialCredentialsError)
    body = {"anthropic_version": ANTHROPIC_VERSION, "max_tokens": 1,
            "messages": [{"role": "user", "content": "ok"}]}
    try:
        construer.client.invoke_model(modelId=construer.cfg.model_id,
                                      contentType="application/json",
                                      accept="application/json", body=json.dumps(body))
    except ClientError as e:
        code = str(e.response.get("Error", {}).get("Code") or "")
        if code in _AUTH:
            raise CheckFailed("auth-expired") from None
        raise CheckFailed(_BY_CODE.get(code, "unavailable")) from None
    except (NoCredentialsError, PartialCredentialsError, CredentialRetrievalError):
        # Missing, half-written or unreadable credentials are a sign-in, the
        # same names construer_bedrock reads again;
        # BotoCoreError below would call them a model outage.
        raise CheckFailed("auth-expired") from None
    except BotoCoreError:
        raise CheckFailed("unavailable") from None
