# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Backfill v2 ``nm-*`` machine lines (design §4.3 C27).

Machine fields that have no allowlisted property travel in ONE line at the
end of a record's ``dcterms:description``: ``nm-<kind> v<n> | key=value | ...``
(the working carrier; the carrier itself is D13). ``nm_lines.json`` beside this module is the only grammar: per kind the
version, the ordered fields, each field's type and whether it is required,
plus the markers (answer prefix, claim marker, task outcome, brief header).

:func:`render` refuses to emit what :func:`parse` would reject, and
:func:`parse` fails closed: an unknown field, a bad type, a missing required
field or an oversize line or description is :class:`Malformed`, never a
partial result. The caller counts such a record ``malformed`` (gating).

Pure: no graph access.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Optional

REGISTRY_PATH = Path(__file__).with_name("nm_lines.json")

#: The field types the registry may name.
TYPES = frozenset({"int", "bool", "sha256", "enum", "iri", "cursor", "token", "text"})

_LINE_RE = re.compile(r"^(?P<kind>nm-[a-z]+) v(?P<version>[0-9]+)(?P<rest>(?: \| .*)?)$")
_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_INT_RE = re.compile(r"^(?:0|[1-9][0-9]{0,18})$")
# An IRI in a line is a full http(s) IRI or the path form (scope/S-..., task/T-...).
_IRI_RE = re.compile(r"^(?:https?://[^\s|]{1,400}|[a-z]+/[A-Za-z0-9._/-]{1,200})$")
# A watermark-like cursor: a sha, a Slack ts, an integer microsecond count or
# an ISO time. One token, no separator.
_CURSOR_RE = re.compile(r"^[A-Za-z0-9._:+-]{1,64}$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:/@+-]{1,200}$")
_SEP = " | "


class LineError(ValueError):
    """A writer asked :func:`render` for a line the grammar does not allow."""


@dataclass(frozen=True)
class Malformed:
    """A line that is present but does not fit the grammar."""
    reason: str

    def __bool__(self) -> bool:  # a Malformed is never a usable value
        return False


@dataclass(frozen=True)
class Line:
    kind: str
    version: int
    fields: dict = field(default_factory=dict)


@lru_cache(maxsize=1)
def registry() -> dict:
    """The parsed ``nm_lines.json`` (read once per process)."""
    return json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))


def _limits() -> dict:
    return registry()["limits"]


def _entry(kind: str) -> Optional[dict]:
    return registry()["kinds"].get(kind)


def _check_value(spec: dict, raw: str) -> tuple[bool, object, str]:
    """(ok, typed value, reason) for one field's string value."""
    t = spec["type"]
    if t == "int":
        return (True, int(raw), "") if _INT_RE.match(raw) else (False, None, "not an integer")
    if t == "bool":
        if raw in ("true", "false"):
            return True, raw == "true", ""
        return False, None, "not true/false"
    if t == "sha256":
        return (True, raw, "") if _SHA_RE.match(raw) else (False, None, "not a sha256")
    if t == "enum":
        return (True, raw, "") if raw in spec["values"] else (False, None, "not an allowed value")
    if t == "iri":
        return (True, raw, "") if _IRI_RE.match(raw) else (False, None, "not an IRI")
    if t == "cursor":
        return (True, raw, "") if _CURSOR_RE.match(raw) else (False, None, "not a cursor")
    if t == "token":
        return (True, raw, "") if _TOKEN_RE.match(raw) else (False, None, "not a token")
    if t == "text":
        # Every str.splitlines() boundary (\v, \f, \x1c-\x1e, \x85, \u2028 ...),
        # not only \n: last_line() splits with splitlines().
        if not raw or "|" in raw or raw != "".join(raw.splitlines()):
            return False, None, "empty or holds a separator or line break"
        if len(raw) > spec.get("max", 200):
            return False, None, f"longer than {spec.get('max', 200)}"
        return True, raw, ""
    return False, None, f"unknown type {t}"


def _to_text(spec: dict, value) -> str:
    if spec["type"] == "bool":
        if not isinstance(value, bool):
            raise LineError(f"{spec['name']}: not a bool")
        return "true" if value else "false"
    if spec["type"] == "int":
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise LineError(f"{spec['name']}: not a non-negative int")
        return str(value)
    if not isinstance(value, str):
        raise LineError(f"{spec['name']}: not a string")
    return value


def render(kind: str, fields: dict) -> str:
    """The canonical line for ``kind``: registry field order, required fields
    present, every value of its type, within the size bounds."""
    entry = _entry(kind)
    if entry is None:
        raise LineError(f"unknown kind {kind}")
    specs = {f["name"]: f for f in entry["fields"]}
    unknown = sorted(set(fields) - set(specs))
    if unknown:
        raise LineError(f"{kind}: unknown field(s) {unknown}")
    parts = [f"{kind} v{entry['version']}"]
    for spec in entry["fields"]:
        name = spec["name"]
        if name not in fields or fields[name] is None:
            if spec["required"]:
                raise LineError(f"{kind}: missing required field {name}")
            continue
        text = _to_text(spec, fields[name])
        ok, _v, why = _check_value(spec, text)
        if not ok:
            raise LineError(f"{kind}: {name} {why}")
        parts.append(f"{name}={text}")
    line = _SEP.join(parts)
    lim = _limits()
    if len(line.encode("utf-8")) > lim["line_bytes"]:
        raise LineError(f"{kind}: line longer than {lim['line_bytes']} bytes")
    if len(parts) - 1 > lim["fields"]:
        raise LineError(f"{kind}: more than {lim['fields']} fields")
    return line


def last_line(description: Optional[str]) -> Optional[str]:
    """The last line of ``description`` that starts ``nm-``, or None (also for
    a value that is not a string: bytes, a number, a multi-valued property)."""
    if not isinstance(description, str) or not description:
        return None
    for line in reversed(description.splitlines()):
        if line.startswith("nm-"):
            return line
    return None


def parse(description: Optional[str]):
    """Parse the last ``nm-`` line of ``description``.

    Returns None when there is no ``nm-`` line, a :class:`Malformed` when there
    is one that does not fit the grammar (or the description is oversize), and
    a :class:`Line` otherwise. Never raises on bad input.
    """
    line = last_line(description)
    if line is None:
        return None
    lim = _limits()
    if len(description.encode("utf-8")) > lim["description_bytes"]:
        return Malformed(f"description longer than {lim['description_bytes']} bytes")
    if len(line.encode("utf-8")) > lim["line_bytes"]:
        return Malformed(f"line longer than {lim['line_bytes']} bytes")
    m = _LINE_RE.match(line)
    if not m:
        return Malformed("not an nm- line")
    kind, version = m.group("kind"), int(m.group("version"))
    entry = _entry(kind)
    if entry is None:
        return Malformed(f"unknown kind {kind}")
    if version != entry["version"]:
        return Malformed(f"{kind}: unknown version v{version} (registry has v{entry['version']})")
    rest = m.group("rest")
    items = rest[len(_SEP):].split(_SEP) if rest else []
    if len(items) > lim["fields"]:
        return Malformed(f"{kind}: more than {lim['fields']} fields")
    specs = {f["name"]: f for f in entry["fields"]}
    out: dict = {}
    for item in items:
        key, eq, raw = item.partition("=")
        if not eq or not _KEY_RE.match(key):
            return Malformed(f"{kind}: field {item[:40]!r} is not key=value")
        if key not in specs:
            return Malformed(f"{kind}: unknown field {key}")
        if key in out:
            return Malformed(f"{kind}: field {key} given twice")
        ok, value, why = _check_value(specs[key], raw)
        if not ok:
            return Malformed(f"{kind}: {key} {why}")
        out[key] = value
    for spec in entry["fields"]:
        if spec["required"] and spec["name"] not in out:
            return Malformed(f"{kind}: missing required field {spec['name']}")
    return Line(kind, version, out)


@lru_cache(maxsize=None)
def _marker_re(name: str) -> re.Pattern:
    return re.compile(registry()["markers"][name]["regex"])


def match_marker(name: str, text: Optional[str]):
    """``re.Match`` of a registered marker (answer prefix, claim marker,
    outcome, brief header) at the start of ``text``, or None."""
    if not isinstance(text, str):
        return None
    return _marker_re(name).match(text)
