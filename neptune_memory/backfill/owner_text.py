# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Owner text: the plain-language check and tool-error translation (design C13).

Every line ``bin/neptune-memory-backfill`` shows an owner must pass
:func:`owner_text_ok` (R13): no Floor or phase numbers, no graph ids, no
internal terms and no operator vocabulary. Owners reported exactly these as
the jargon that made the old backfill unreadable.

:func:`translate` turns a raw git, MCP or botocore error into one plain line.
It never echoes the raw text, because raw errors carry ids, ARNs and paths;
the caller keeps the raw text for operator output.

The patterns are test plan §1.5 J (jargon) and OPS (operator terms), with one
strengthening: J's ``Floor\\s*\\d\\b`` lets ``Floor 12`` through, so this reads
``\\d+``. The diagnose cause table and the wording table land with diagnose.

@module neptune_memory.backfill.owner_text
"""

from __future__ import annotations

import re

#: Test plan §1.5 J. Ids are case-sensitive (graph ids are minted with these
#: exact prefixes and lowercase hex); the term list is case-insensitive.
_JARGON = (
    re.compile(r"\bFloor\s*\d+\b", re.IGNORECASE),
    re.compile(r"\b(?:CN|D|I|T|PR|R|S|EV|A|P|X|E|AG|U)-[0-9a-f]{8}(?:[0-9a-f]{4})?\b"),
    # The Neptune Analytics graph id (g- + 10 lowercase alphanumerics) is a
    # graph id too; the entity-id pattern above does not match it.
    re.compile(r"\bg-[0-9a-z]{10}\b"),
    # A requirement number (R36, R6): design vocabulary the owner never sees.
    # The id pattern above needs 8 hex digits, so it let "R36" through. Not
    # after ":", "/" or "-", so a source key or path naming a package "R2"
    # (``code:R2``) is not mistaken for one; such a name in prose still is.
    re.compile(r"(?<![:/-])\bR\d{1,3}\b"),
    re.compile(r"\bPhase\s*\d+[a-c]?\b", re.IGNORECASE),
    re.compile(r"\b(?:check|gate)\s*\d+\b", re.IGNORECASE),
    re.compile(r"\b(?:watermark|fetch_command|SourceRegistration|run_key|DECOMPOSE)\b",
               re.IGNORECASE),
)

#: Test plan §1.5 OPS: operator vocabulary. Owner lines must not use it;
#: ``status --operator`` output is exempt and is not checked here.
_OPS = re.compile(
    r"(?i)\b(?:supervisor|partition|keep-?alive|lease|dispatch|version[- ]skew|heartbeat)\b")


def owner_text_ok(text: str) -> bool:
    """True when ``text`` is fit to show an owner (R13).

    @param text One or more lines of owner-facing text
    @returns False on any J or OPS match
    @raises TypeError if ``text`` is not a string (a None here is a caller bug,
        not "nothing to show")
    """
    if not isinstance(text, str):
        raise TypeError(f"owner text must be a string, not {type(text).__name__}")
    if _OPS.search(text) or _ID_RE.search(text):
        return False
    return not any(p.search(text) for p in _JARGON)


#: The plain lines :func:`translate` can return. Each passes owner_text_ok
#: (asserted by test_bf2_owner_text).
SIGNIN_GIT = "The sign-in for reading this code repository has expired. Sign in again, then retry."
SIGNIN_AWS = ("This computer's sign-in for the memory service has expired. "
              "Sign in again, then retry.")
NOT_PERMITTED = "This computer's account is not allowed to use the language model."
GENERIC = "Something went wrong. Try again; if it keeps failing, ask the person who set this up."

#: (pattern over the raw error, owner line). First match wins, so the more
#: specific botocore codes come before the generic credential phrases.
_TRANSLATIONS = (
    (re.compile(r"AccessDenied(?:Exception)?\b|not authorized to perform"), NOT_PERMITTED),
    (re.compile(r"ExpiredToken|InvalidClientTokenId|NoCredentials|Unable to locate credentials"
                r"|CredentialRetrievalError"
                r"|security token included in the request is expired", re.IGNORECASE),
     SIGNIN_AWS),
    (re.compile(r"could not read Username|Permission denied \(publickey\)"
                r"|Authentication failed|Host key verification failed", re.IGNORECASE),
     SIGNIN_GIT),
)


#: How a report that can leave this computer names a private Slack channel or
#: direct message: its source key embeds the private
#: channel id, and the weekly report is posted to a channel. One label for
#: both, so the label does not say which of the two it is.
PRIVATE_SLACK = "a private Slack conversation"
#: A source whose recorded name cannot be shown (missing, or not plain text).
UNNAMED = "a source whose name cannot be shown"

#: Plain wording for registry-list's problem codes (``sources.classify_rows``),
#: first match wins. The texts are the backfill registry's own reasons
#: (``registry._strict``), so one broken source reads the same everywhere.
_PROBLEMS = (
    (re.compile(r"^enabled\("), "it is switched on or off with a value that is not a yes/no"),
    (re.compile(r"^fetch_command\(missing\)"), "there is no approved way to read this source"),
    (re.compile(r"^fetch_command\(tampered"), "its read command changed since it was approved"),
    (re.compile(r"^fetch_command\("), "its read command is not one safe line"),
    (re.compile(r"^adapter\("), "its source family name is not valid"),
    (re.compile(r"^duplicate source_key"), "two registrations share this name"),
)
#: A required field (``REGISTRY_REQUIRED``) is reported by its bare name.
_REQUIRED_PART = "a required part of its registration is missing"


def plain_problems(problems) -> str:
    """One plain reason for registry-list's ``problems`` list: each distinct
    plain wording once, in order. Never echoes a code (they name fields,
    ``fetch_command`` among them, and a duplicate's source key)."""
    out: list = []
    for p in problems or []:
        text = next((line for rx, line in _PROBLEMS if rx.search(str(p))), _REQUIRED_PART)
        if text not in out:
            out.append(text)
    return "; ".join(out) or _REQUIRED_PART


def _slack_public(root, description) -> bool:
    """True only when the registration records the channel as not private
    (an ``nm-reg`` line with ``private=false``) and its id is not a direct
    message or a legacy private channel (``D``/``G``). Anything else, the
    privacy not recorded included, reads as private (conductor ruling (a),
    fail closed). ``register`` writes no ``private`` field today, so every
    Slack source reads as private until it does."""
    if not isinstance(root, str) or not root or root[0].upper() in "DG":
        return False
    from neptune_memory.backfill import nm_lines  # lazy: keep this module cheap
    line = nm_lines.parse(description)
    if not isinstance(line, nm_lines.Line) or line.kind != "nm-reg":
        return False
    return line.fields.get("private") is False


def source_name(source_key=None, adapter=None, root_id=None, description=None) -> str:
    """How a report that can leave this computer names one source.

    A Slack source is :data:`PRIVATE_SLACK` unless its registration records
    a public channel (:func:`_slack_public`); this holds for a broken source
    too (ruling (b)). Any other source is named by its key, or by
    ``adapter:root_id`` when the key is missing; a name that is missing or
    fails :func:`owner_text_ok` is :data:`UNNAMED` (ruling (c): no internal
    ids, and the node id is never a fallback).

    @param source_key The registration's ``memory:source_key`` (may be None)
    @param adapter Its ``memory:adapter``
    @param root_id Its ``memory:root_id``
    @param description Its ``dcterms:description`` (the ``nm-reg`` line)
    @returns A line fragment that passes :func:`owner_text_ok`
    """
    key = source_key.strip() if isinstance(source_key, str) and source_key.strip() else None
    fam = adapter.strip().lower() if isinstance(adapter, str) else ""
    root = root_id.strip() if isinstance(root_id, str) else ""
    if key is None and fam and root:
        key = f"{fam}:{root}"
    suffix = key[len("slack:"):] if key and key.lower().startswith("slack:") else ""
    # Slack when any part says so, a channel-id-shaped key included (fail
    # closed: a hand-built row may name a channel under another family).
    if fam == "slack" or suffix:
        # Shown only as ``slack:<root>`` of a recorded public channel: a key
        # whose id differs from the root (a hand-built row) is not shown.
        root = root or suffix  # no root recorded: the key's id is the only one
        if not (suffix and suffix == root and not _HIDDEN.search(key)
                and _slack_public(root, description)):
            return PRIVATE_SLACK
        return f"slack:{root}"
    if key and _SLACK_KEY_RE.search(_INVISIBLE.sub("", key)):
        # A channel-id-shaped key under another family: its privacy cannot be
        # read at all (fail closed).
        return PRIVATE_SLACK
    if key is None or _HIDDEN.search(key) or mask(key) != key or not owner_text_ok(key):
        return UNNAMED
    return key


#: What :func:`mask` puts where an internal id was.
INTERNAL_REF = "(an internal reference)"
#: A graph id with its optional path or IRI prefix (``procedure/PR-…``,
#: ``https://<graph>/decision/D-…``), and the graph's own id (``g-…``).
_ID_RE = re.compile(
    r"(?:https?://[^\s/]+/)?(?:[a-z]+/)*"
    r"(?<![A-Za-z0-9])(?:(?:ORG|CN|CT|AN|AG|EV|PR|D|I|T|R|S|A|P|X|E|U)-[0-9a-f]{8}"
    r"(?:[0-9a-f]{4}){0,2}|s-(?:[0-9a-f]{12}|[0-9a-f]{8})|int-[0-9a-f]{8})"
    r"(?![A-Za-z0-9])(?:/v/\d+)?"
    r"|(?<![A-Za-z0-9])g-[0-9a-z]{10}(?![A-Za-z0-9])")
#: Characters that hide or reorder text (Unicode default-ignorable code
#: points, bidi controls, C1 controls). A name carrying one is not shown, and
#: :func:`mask` drops them from quoted text before it looks for ids.
_INVISIBLE_CHARS = ("\x80-\x9f\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f"
                    "\u200b-\u200f\u2028-\u202e\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff"
                    "\uffa0\ufff0-\ufffb\U0001bca0-\U0001bca3\U0001d173-\U0001d17a"
                    "\U000e0000-\U000e0fff")
_INVISIBLE = re.compile(f"[{_INVISIBLE_CHARS}]")
_HIDDEN = re.compile(f"[\x00-\x1f\x7f`{_INVISIBLE_CHARS}]")
#: A Slack source key, and a bare channel or DM id (``C``/``G``/``D`` and 8
#: to 11 upper-case letters and digits, at least one digit), bounded only by
#: upper-case letters and digits: ``_``, a lower-case letter or a joined word
#: next to it does not hide it (a false positive only hides text).
_SLACK_RE = re.compile(r"(?i:slack:)[A-Za-z0-9]+"
                       r"|(?<![A-Z0-9])[CDG](?=[A-Z0-9]*\d)[A-Z0-9]{8,11}(?![A-Z0-9])")
#: The same channel id inside a source key.
_SLACK_KEY_RE = re.compile(r"(?<![A-Z0-9])[CDG](?=[A-Z0-9]*\d)[A-Z0-9]{8,11}(?![A-Z0-9])")
#: The ids :func:`mask` hides, with the same tolerant bounds: an id is found
#: next to a lower-case letter or ``_`` (a word joined to it) and ended by any
#: character that is not hex. The optional path prefix starts at a non-letter
#: and is bounded (four segments of up to 32 letters), so long input stays
#: linear.
_MASK_ID_RE = re.compile(
    r"(?:https?://[^\s/]{1,253}/)?(?:(?<![a-z])(?:[a-z]{1,32}/){1,4})?"
    r"(?:(?<![A-Z0-9])(?:ORG|CN|CT|AN|AG|EV|PR|D|I|T|R|S|A|P|X|E|U)-[0-9a-f]{8}"
    r"(?:[0-9a-f]{4}){0,2}|(?<![A-Za-z0-9])(?:s-(?:[0-9a-f]{12}|[0-9a-f]{8})|int-[0-9a-f]{8}))"
    r"(?![0-9a-f])(?:/v/\d+)?"
    r"|(?<![A-Za-z0-9])g-[0-9a-z]{10}(?![0-9a-z])")


#: Line and paragraph separators: a space, as the report's whitespace collapse
#: reads them, not dropped (two words would merge).
_SEPARATORS = re.compile("[\x85\u2028\u2029]")


def _mask_once(text: str) -> str:
    return _SLACK_RE.sub(PRIVATE_SLACK, _MASK_ID_RE.sub(INTERNAL_REF, text))


def mask(text) -> str:
    """Quoted graph text (a decision, constraint or title) for a report that
    leaves the host: each internal id is :data:`INTERNAL_REF` (ruling (c))
    and each Slack key or channel id is :data:`PRIVATE_SLACK` (add-on 5,
    ruling (a): its privacy is not known here). Line separators become
    spaces; other invisible format characters are dropped. Other words are
    kept: a report does not rewrite what people wrote.

    Two passes: on the text as written (a mark next to an id is a boundary
    there), then with the marks dropped (a mark no longer splits an id).
    Neither placeholder holds an id-shaped run, so the second pass cannot
    make one. Not caught: a mark that both splits an id and is its only
    boundary from an upper-case word (``NOTE<mark>D-0123<mark>abcd``)."""
    text = _SEPARATORS.sub(" ", str(text or ""))
    return _mask_once(_INVISIBLE.sub("", _mask_once(text)))


def _rejected_keys(raw: str) -> bool:
    """``graph._is_rejected_keys`` (one shared test, 7p): imported here, not at
    module top, so this module stays cheap to import; never raises."""
    try:
        from neptune_memory.graph import _is_rejected_keys
    except Exception:  # noqa: BLE001 — no graph module: nothing is refused keys
        return False
    return _is_rejected_keys(raw)


def translate(raw: str) -> str:
    """One plain owner line for a raw tool error; never the raw text itself.

    Keys Neptune Analytics refused (AccessDenied "Authentication Failed") are
    a sign-in failure, checked before the not-permitted pattern that every
    other AccessDenied matches (7p).

    @param raw The tool's error text (stderr line, exception string)
    @returns A line that passes :func:`owner_text_ok`
    """
    if raw and _rejected_keys(raw):
        return SIGNIN_AWS
    for pattern, line in _TRANSLATIONS:
        if raw and pattern.search(raw):
            return line
    return GENERIC
