# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Construer selection: Bedrock only, by account and region.

The only selectable construer is Bedrock in the account and region the
deployment approved; a provider that is not
detected is not selectable. Harness binaries found on this computer
(kiro-cli, ``claude``, ``codex``) are reported in the selection record and
never run. The harness construers (``HarnessConstruer``) are not
selectable yet.

The approved model, account and region come from the NeptuneMemory app's
``config.json`` (keys ``construer_model_id``, ``construer_account``,
``construer_region``; region falls back to ``aws_region``). There is no
default model id in code. ``construer_max_tokens`` sets
the output budget per call (optional; default and bounds in
``construer_bedrock``).

``NM_CONSTRUER`` is a test override honoured only on a local endpoint:
``stub:<mode>`` (the stub refuses anywhere else), ``bedrock``. ``harness:<kind>``
is refused on every endpoint.

@module neptune_memory.backfill.construer_select
"""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass, field
from typing import Callable, Mapping, Optional

from neptune_memory.backfill.construal import ConstruerUnavailable
from neptune_memory.backfill.construer_bedrock import BedrockConstruer, ConstruerConfig
from neptune_memory.backfill.owner_text import NOT_PERMITTED

ENV = "NM_CONSTRUER"
#: Harness binaries looked for, in preference order.
HARNESS_KINDS = ("kiro-cli", "claude", "codex")
#: Why a found harness is not selectable.
HARNESS_HELD = ("not selectable: Bedrock is the only construer model backend until this "
                "harness's model backend is reviewed")

#: Owner lines (each passes owner_text_ok; asserted by test_bf2_construer_select).
NO_CONSTRUER = ("The backfill has no approved language model set up on this computer, so "
                "nothing was read. Ask the person who set up NeptuneMemory to set one up, "
                "then retry.")
HARNESS_REFUSED = ("The backfill may only use the approved language model service for now, so "
                   "nothing was read. Ask the person who set up NeptuneMemory, then retry.")


@dataclass(frozen=True)
class Selection:
    """The construer for a run and what the status record says about it."""

    construer: object
    kind: str
    needs: tuple = ()
    notes: tuple = field(default_factory=tuple)

    def as_status(self) -> dict:
        """The selection as the status body records it."""
        return {"construer": self.kind, **self.construer.describe(),
                "needs": list(self.needs), "not_selectable": list(self.notes)}


#: Where the Bedrock construer runs when ``construer_region`` is empty and the
#: graph's ``aws_region`` is no US region: the ``us.`` inference profiles (row 8)
#: need one, and this was ``aws_region``'s own default before the app's
#: config_schema 2, so it is where every backfill without a region of its own
#: has run.
DEFAULT_CONSTRUER_REGION = "us-west-2"

_US_REGION = re.compile(r"^us-[a-z]+-\d\Z")


def construer_region(cfg: Mapping) -> str:
    """The region the backfill model runs in, from the app's ``config.json``.

    ``construer_region`` as written when set (``check_config`` refuses a bad
    one); else the graph's ``aws_region`` when that is a US region; else
    ``DEFAULT_CONSTRUER_REGION``. The app's ``aws_region`` now defaults to ""
    (us-east-1 by the client's own rule) and may name a non-US region, and
    neither is a region the model can run in.
    """
    own = cfg.get("construer_region")
    if isinstance(own, str) and own.strip():
        return own.strip()
    graph = cfg.get("aws_region")
    if isinstance(graph, str) and _US_REGION.match(graph.strip()):
        return graph.strip()
    return DEFAULT_CONSTRUER_REGION


def load_config(environ: Mapping[str, str]) -> Optional[ConstruerConfig]:
    """The approved construer from the app's ``config.json``, or None when it
    names no model or no account."""
    from neptune_memory.backfill.cli import config_path
    try:
        cfg = json.loads(config_path(environ).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(cfg, dict):
        return None
    model, account = cfg.get("construer_model_id"), cfg.get("construer_account")
    region = construer_region(cfg)
    if not (isinstance(model, str) and model and isinstance(account, str) and account):
        return None
    extra = {}
    if "construer_max_tokens" in cfg:
        # Passed through as written: check_config refuses a value that is not
        # a whole number in range, so a typo is a [config] stop, not a silent
        # fallback to the default.
        extra["max_tokens"] = cfg["construer_max_tokens"]
    return ConstruerConfig(model_id=model, account=account,
                           region=region, **extra)


def concurrency_setting(environ: Mapping[str, str]):
    """``construal_concurrency`` from the app's ``config.json`` as written,
    or None when the file or the key is absent. The executor
    checks it with ``construal.concurrency`` (1 to ``MAX_CONCURRENCY``,
    default ``DEFAULT_CONCURRENCY`` = 1): a bad value stops the work task
    ``[config]``, never a silent fallback."""
    from neptune_memory.backfill.cli import config_path
    try:
        cfg = json.loads(config_path(environ).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(cfg, dict):
        return None
    return cfg.get("construal_concurrency")


def max_tokens_setting(environ: Mapping[str, str]) -> tuple:
    """``(value, source)``: the ``construer_max_tokens`` a run uses and where
    it came from. ``source`` is the ``config.json`` path
    that holds the key, else ``"default"`` (``DEFAULT_MAX_TOKENS``). The value
    is returned as written; ``check_config`` refuses a bad one."""
    from neptune_memory.backfill.cli import config_path
    from neptune_memory.backfill.construer_bedrock import DEFAULT_MAX_TOKENS
    path = config_path(environ)
    try:
        cfg = json.loads(path.read_text())
    except (OSError, ValueError):
        cfg = None
    if isinstance(cfg, dict) and "construer_max_tokens" in cfg:
        return cfg["construer_max_tokens"], str(path)
    return DEFAULT_MAX_TOKENS, "default"


def max_tokens_text(environ: Mapping[str, str]) -> tuple:
    """``(operator line, warning or None)`` for status and preflight.

    The warning names a value below ``DEFAULT_MAX_TOKENS`` (an old config's
    8192 cut off 16 of one run's 37 calls): it never refuses."""
    from neptune_memory.backfill.construer_bedrock import DEFAULT_MAX_TOKENS
    value, source = max_tokens_setting(environ)
    where = "the default" if source == "default" else f"config file {source}"
    line = f"construer_max_tokens {value} (from {where})"
    low = isinstance(value, int) and not isinstance(value, bool) and value < DEFAULT_MAX_TOKENS
    warn = (f"construer_max_tokens {value} in {source} is below the default "
            f"{DEFAULT_MAX_TOKENS}: long items are cut off and split; set "
            f"{DEFAULT_MAX_TOKENS} there") if low else None
    return line, warn


def _override(env: Mapping[str, str]) -> Optional[str]:
    """``NM_CONSTRUER``, honoured only on a local endpoint.

    A stub request off a local endpoint is refused, never ignored; a harness
    request is refused everywhere.
    """
    from neptune_memory import graph as _graph
    value = (env.get(ENV) or "").strip()
    if not value:
        return None
    local = _graph._is_local_endpoint() and _graph._sending_graph_is_local()
    if value.startswith("harness:"):
        raise ConstruerUnavailable("construer-not-allowed", HARNESS_REFUSED,
                                   f"{ENV}={value}: harness construers are {HARNESS_HELD}")
    if value.startswith("stub:"):
        if not local:
            raise RuntimeError("stub construer refused: non-local endpoint")
        return value
    if not local:
        return None
    if value != "bedrock":
        raise ConstruerUnavailable("construer-setting", NO_CONSTRUER,
                                   f"{ENV}={value!r} is not stub:<mode>, bedrock")
    return value


def _caller_account(construer: BedrockConstruer) -> Optional[str]:
    sts = construer.session.client("sts", region_name=construer.cfg.region)
    return sts.get_caller_identity().get("Account")


def _detected_account(identity: Callable[[], Optional[str]]) -> Optional[str]:
    """The caller's account, or None when it cannot be detected.

    A sign-in failure (expired or missing credentials) is re-raised: the CLI
    turns it into "sign in again" (exit 4), and relabelling it as "not
    permitted" would send the owner to the wrong fix. Any other failure
    (endpoint down, access denied) means the account is not detected, so
    Bedrock is not selectable.
    """
    from neptune_memory.backfill.cli import _chain_text
    from neptune_memory.backfill.owner_text import SIGNIN_AWS, translate
    try:
        return identity()
    except Exception as exc:  # noqa: BLE001 — classified below
        if translate(_chain_text(exc)) == SIGNIN_AWS:
            raise
        return None


def select(*, environ: Optional[Mapping[str, str]] = None,
           config: Optional[ConstruerConfig] = None, private: bool = False,
           identity: Optional[Callable[[], Optional[str]]] = None, session=None,
           which: Callable[[str], Optional[str]] = shutil.which) -> Selection:
    """Select the construer for a run (preflight).

    @param environ Environment (default ``os.environ``): app config path and the
        local-only ``NM_CONSTRUER`` override
    @param config The approved construer; default :func:`load_config`
    @param private The source is private: kiro-cli or Bedrock only. Bedrock is
        the only selectable construer today, so this holds for every source.
    @param identity Returns the caller's account (default STS on the construer's
        session); an account that is not detected is not selectable
    @raises ConstruerUnavailable ``[config]``: no approved model, a refused
        setting, another account, or a harness request
    """
    env = os.environ if environ is None else environ
    notes = tuple(f"{k} found on this computer, {HARNESS_HELD}"
                  for k in HARNESS_KINDS if which(k))
    override = _override(env)
    if override and override.startswith("stub:"):
        from neptune_memory.backfill._stub_construer import StubConstruer
        stub = StubConstruer(override.split(":", 1)[1], log_path=env.get("NM_CONSTRUER_LOG"))
        return Selection(stub, "stub", (), notes)
    cfg = config if config is not None else load_config(env)
    if cfg is None:
        raise ConstruerUnavailable("no-construer", NO_CONSTRUER,
                                   "config.json names no construer_model_id/construer_account")
    construer = BedrockConstruer.from_config(cfg, session=session)
    account = _detected_account(identity or (lambda: _caller_account(construer)))
    if account != cfg.account:
        raise ConstruerUnavailable(
            "construer-not-allowed", NOT_PERMITTED,
            f"caller account {account or 'not detected'} is not the approved Bedrock "
            f"account {cfg.account}")
    return Selection(construer, "bedrock", ("bedrock",), notes)
