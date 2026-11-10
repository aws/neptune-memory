#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""public-lint: default-deny scan of the public tree for internal data
(design 5.3 "Defence in depth": hosted ``public-lint`` on every PR).

It runs on GitHub with public rules only, so a fork sees red in seconds. The
OSS gate (inside Amazon) stays the authority; this is the early signal.

Default deny. A finding is reported unless the exact value is allowed by
``tests/public-lint.allow``, which lists, each with a reason:

- ``host``: every hostname in a URL (``scheme://host``), in an ``ssh``/scp
  remote and every bare dotted name ending in a common top-level domain
  must be an allowed public host (``host example.org``) or under an allowed
  suffix (``host *.amazonaws.com``). A host nobody listed is a finding,
  whoever owns it.
- ``email``: every e-mail address must have an allowed domain, or be
  listed whole (``email someone@host.example``): a whole address allows
  that address only, never its domain.
- ``user``: every user name in a home or temp path (``/home/<u>``,
  ``/Users/<u>``, ``pytest-of-<u>``) must be an allowed placeholder.
- ``value``: an exact synthetic value a pattern rule would otherwise flag
  (a test fixture's fake account id). Nothing else is exempt, apart from
  the reserved synthetic forms below.

Pattern rules (each flags every match not listed as an allowed value):

- ``account-id``: a run of exactly 12 digits (an AWS account id shape);
- ``graph-id``: a Neptune Analytics graph id (``g-`` + 10 base-36 chars);
- ``entity-id``: a NeptuneMemory graph entity id (``D-``, ``I-``, ``T-``,
  ``S-``, ``CN-``, ``PR-``, ``R-``, ``E-``, ``EV-``, ``AN-`` + 8 or 12 hex
  digits);
- ``cr-id``: an internal code review id (``CR-`` + digits);
- ``alias``: any name from an internal alias list. The list is private and
  never committed: ``--aliases FILE`` or ``$NM_PUBLIC_LINT_ALIASES``. On
  GitHub there is no list, and the ``user`` rule above still catches a
  personal home path.

Reserved synthetic forms (``SYNTHETIC``), the only shape exemptions. Fixtures
and examples use them; the production OSS gate ruleset exempts exactly the
same forms (research-staging/gate/build_prod_ruleset.py, kept in step):

- entity id: the hex starts with ``0000`` (``T-0000a001``, ``S-0000f00acafe``).
  A random id has that prefix with probability 1/65536;
- graph id: ``g-example`` + 3 base-36 chars (``g-example001``).

Files: ``git ls-files`` of ``--root`` (default: the checkout this file is
in), or the paths given. A binary file (NUL in its first 8 KiB) is scanned
by name only; a file over ``MAX_BYTES`` is a finding (``too-large``), never
skipped silently. File names are scanned like content.

Exit 0 clean, 1 findings, 2 any other condition (an unreadable allow file,
no files to scan). Output: one ``path:line: rule: value`` line per finding.

    python tests/public_lint.py [--root DIR] [--aliases FILE] [PATH ...]

The hosted workflow runs it as ``python -P -m pytest tests/public_lint.py``
(``test_public_tree_is_clean`` below), because the hosted install policy
(test/ci/test_hosted_install_pinned.py) allows ``python -P -m pytest`` and no
script form. Its unit tests are test/ci/test_public_lint.py.
"""

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ALLOW_FILE = ROOT / "tests" / "public-lint.allow"
ALIASES_ENV = "NM_PUBLIC_LINT_ALIASES"
MAX_BYTES = 4 * 1024 * 1024
EXIT_CLEAN, EXIT_FINDINGS, EXIT_ERROR = 0, 1, 2

ALLOW_KINDS = ("host", "email", "user", "value")

# Top-level domains that mark a bare dotted name, or the domain after an
# ``@``, as a host or an e-mail address. Without this bound every
# ``module.attr``, ``file.sh`` and ``pkg@3.12`` would be a "host". A URL with
# a network scheme (``NETWORK_SCHEMES``) is checked whatever its TLD.
TLDS = frozenset({
    "com", "net", "org", "io", "dev", "aws", "co", "uk", "de", "jp", "fr", "it", "es",
    "cn", "in", "ca", "au", "br", "app", "cloud", "ai", "me", "us", "gov", "edu",
    "corp", "internal", "lan", "intranet",
})
# URL schemes whose authority is a network host. Other schemes (``s3://``,
# ``file://``, custom ones) name buckets, paths or ids, not hosts.
NETWORK_SCHEMES = frozenset({"http", "https", "ssh", "git", "git+ssh", "ssh+git", "ws", "wss",
                             "ftp", "ftps", "sftp", "rsync", "ldap", "ldaps"})
# A URL host holding one of these is a template or a pattern, not a name.
_TEMPLATE_CHARS = frozenset("${}<>%*()|\\…")

_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_URL = re.compile(r"\b([A-Za-z][A-Za-z0-9+.-]{1,15})://(?:[^/\s@'\"<>]*@)?(\[[0-9A-Fa-f:.]+\]|[^/\s:?#'\"<>)\]}`,;\\]+)")
_SCP = re.compile(r"(?<![\w./-])[A-Za-z0-9._-]+@(" + _LABEL + r"(?:\." + _LABEL + r")+):(?!//)")
_EMAIL = re.compile(r"(?<![\w.+-])[A-Za-z0-9._%+-]+@(" + _LABEL + r"(?:\." + _LABEL + r")+)")
_BARE = re.compile(r"(?<![\w@/.-])((?:" + _LABEL + r"\.)+([A-Za-z]{2,24}))(?![\w-])")
_USER_PATH = re.compile(r"(?:/home/|/Users/|pytest-of-)([A-Za-z0-9._-]+)")

PATTERNS = {
    "account-id": re.compile(r"(?<![0-9A-Za-z_.-])\d{12}(?![0-9A-Za-z_])"),
    "graph-id": re.compile(r"(?<![0-9A-Za-z_-])g-[0-9a-z]{10}(?![0-9A-Za-z_-])"),
    "entity-id": re.compile(r"(?<![0-9A-Za-z_])(?:D|I|T|S|CN|PR|R|E|EV|AN)-(?:[0-9a-f]{12}|[0-9a-f]{8})(?![0-9A-Za-z_-])"),
    "cr-id": re.compile(r"(?<![0-9A-Za-z_])CR-\d{3,}(?![0-9A-Za-z_])"),
}
# The reserved synthetic forms (see the module docstring), matched against a
# whole PATTERNS match. No other shape is exempt.
SYNTHETIC = {
    "entity-id": re.compile(r"[A-Z]{1,2}-0000(?:[0-9a-f]{4}|[0-9a-f]{8})"),
    "graph-id": re.compile(r"g-example[0-9a-z]{3}"),
}


def is_synthetic(rule, value):
    """Whether ``value`` (a whole match of PATTERNS[rule]) is a reserved
    synthetic form."""
    form = SYNTHETIC.get(rule)
    return form is not None and form.fullmatch(value) is not None
# ``*.invalid``, ``*.example``, ``*.test``, ``*.localhost``: the RFC 2606 /
# 6761 reserved names, which can never resolve to anyone's host.
_SINGLE_LABEL_SUFFIXES = frozenset({"*.invalid", "*.example", "*.test", "*.localhost"})
RULES = ("host", "email", "user", *PATTERNS, "alias", "too-large")


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: str
    value: str

    def format(self):
        return f"{self.path}:{self.line}: {self.rule}: {self.value}"


class LintError(Exception):
    """Configuration or input error (exit 2)."""


def _suffix_ok(name, exact, suffixes):
    name = name.lower().rstrip(".")
    return name in exact or any(name.endswith(s) for s in suffixes)


@dataclass
class Allow:
    hosts: frozenset
    host_suffixes: tuple
    emails: frozenset
    email_suffixes: tuple
    users: frozenset
    values: frozenset
    # Whole e-mail addresses (an ``email`` line with an ``@``): each allows
    # that one address, never the rest of its domain.
    addresses: frozenset = frozenset()

    def host_ok(self, host):
        return _suffix_ok(host, self.hosts, self.host_suffixes)

    def email_ok(self, domain):
        return _suffix_ok(domain, self.emails, self.email_suffixes)


def load_allow(path=ALLOW_FILE):
    """Parse the allow file: ``<kind> <value>  # reason`` per line. Every
    entry needs a reason; an unknown kind or a bare entry is an error."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise LintError(f"allow file unreadable: {type(e).__name__}") from None
    got = {k: set() for k in ALLOW_KINDS}
    addresses = set()
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        entry, sep, reason = line.partition("#")
        parts = entry.split()
        if not sep or not reason.strip():
            raise LintError(f"allow file line {n}: entry without a '# reason'")
        if len(parts) != 2 or parts[0] not in ALLOW_KINDS:
            raise LintError(f"allow file line {n}: expected '<{'|'.join(ALLOW_KINDS)}> <value>  # reason'")
        kind, value = parts
        if kind == "email" and "@" in value:
            if value.startswith("*") or not _EMAIL.fullmatch(value):
                raise LintError(f"allow file line {n}: not a whole e-mail address")
            addresses.add(value.lower())
            continue
        if kind in ("host", "email") and value.startswith("*.") and value.count(".") < 2 \
                and value not in _SINGLE_LABEL_SUFFIXES:
            raise LintError(f"allow file line {n}: a suffix needs two labels (*.example.org)")
        got[kind].add(value if kind == "value" else value.lower())
    def split(names):
        return (frozenset(h for h in names if not h.startswith("*.")),
                tuple(sorted(h[1:] for h in names if h.startswith("*."))))

    hosts, host_suffixes = split(got["host"])
    emails, email_suffixes = split(got["email"])
    return Allow(hosts, host_suffixes, emails, email_suffixes, frozenset(got["user"]), frozenset(got["value"]),
                 frozenset(addresses))


def load_aliases(path):
    """The private alias list: one name per line, ``#`` comments."""
    if not path:
        return ()
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise LintError(f"alias list unreadable: {type(e).__name__}") from None
    names = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if not names:
        raise LintError("alias list is empty")
    return tuple(names)


def _alias_re(aliases):
    if not aliases:
        return None
    return re.compile(r"(?<![A-Za-z0-9])(" + "|".join(re.escape(a) for a in aliases) + r")(?![A-Za-z0-9])",
                      re.IGNORECASE)


# Company legal names that contain a dotted name but are not a host: the
# copyright holder in NOTICE ("Copyright <company>, Inc. or its
# affiliates."). Matched case-sensitively as the whole bare name followed by
# the exact suffix, so a URL, an e-mail address, a bare mention of the
# domain or any subdomain is still a finding. The name is assembled so this
# file does not name the domain itself.
LEGAL_NAMES = {"Amazon" + ".com": ", Inc."}


def _is_legal_name(line, m):
    """Whether the bare-name match ``m`` in ``line`` is a ``LEGAL_NAMES``
    company name rather than a host."""
    suffix = LEGAL_NAMES.get(m.group(1))
    return suffix is not None and line.startswith(suffix, m.end())


def scan_text(path, text, allow, aliases=(), first_line=1):
    """Findings in one text: a file's content, or (``first_line=0``) its
    name or link target."""
    out = []
    alias_re = _alias_re(aliases)
    for n, line in enumerate(text.split("\n"), first_line):
        hosts = set()
        for m in _URL.finditer(line):
            scheme, host = m.group(1).lower(), m.group(2).strip("[]").lower().rstrip(".")
            if scheme not in NETWORK_SCHEMES or not host or _TEMPLATE_CHARS & set(host):
                continue
            # A single-label name (``http://otherhost``) is a placeholder,
            # not an internet name; IPv6 literals keep their colons.
            if "." in host or ":" in m.group(2):
                hosts.add(host)
        for m in _SCP.finditer(line):
            hosts.add(m.group(1).lower())
        emails = set()
        for m in _EMAIL.finditer(line):
            domain = m.group(1).lower()
            if domain.rsplit(".", 1)[-1] in TLDS:
                emails.add((domain, m.group(0).lower()))
        for m in _BARE.finditer(line):
            # A bare name preceded by ``@`` is an address domain (email rule).
            if _is_legal_name(line, m):
                continue
            if m.group(2).lower() in TLDS:
                hosts.add(m.group(1).lower())
        for host in sorted(hosts):
            if host not in allow.values and not allow.host_ok(host):
                out.append(Finding(path, n, "host", host))
        for domain in sorted({d for d, a in emails if a not in allow.addresses and not allow.email_ok(d)}):
            out.append(Finding(path, n, "email", domain))
        for m in _USER_PATH.finditer(line):
            user = m.group(1).lower()
            if user not in allow.users and m.group(0) not in allow.values:
                out.append(Finding(path, n, "user", m.group(0)))
        for rule, pattern in PATTERNS.items():
            for m in pattern.finditer(line):
                if m.group(0) not in allow.values and not is_synthetic(rule, m.group(0)):
                    out.append(Finding(path, n, rule, m.group(0)))
        if alias_re is not None:
            for m in alias_re.finditer(line):
                out.append(Finding(path, n, "alias", m.group(1)))
    return out


def scan_file(root, rel, allow, aliases=()):
    out = scan_text(rel, rel, allow, aliases, first_line=0)  # the name itself
    p = Path(root, rel)
    try:
        if p.is_symlink():
            return out + scan_text(rel, os.readlink(p), allow, aliases, first_line=0)
        size = p.stat().st_size
        if size > MAX_BYTES:
            return out + [Finding(rel, 0, "too-large", str(size))]
        data = p.read_bytes()
    except OSError as e:
        raise LintError(f"cannot read {rel}: {type(e).__name__}") from None
    if b"\0" in data[:8192]:
        return out
    return out + scan_text(rel, data.decode("utf-8", "replace"), allow, aliases)


def tracked_files(root):
    r = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True)
    if r.returncode != 0:
        raise LintError("git ls-files failed")
    return [p for p in r.stdout.decode("utf-8", "surrogateescape").split("\0") if p]


def scan(root=ROOT, files=None, allow=None, aliases=()):
    allow = allow or load_allow(Path(root) / "tests" / "public-lint.allow")
    files = list(files) if files is not None else tracked_files(root)
    if not files:
        raise LintError("nothing to scan")
    findings = []
    for rel in sorted(set(files)):
        findings.extend(scan_file(root, rel, allow, aliases))
    return findings


def main(argv=None):
    p = argparse.ArgumentParser(prog="public-lint", description=__doc__.split("\n")[0])
    p.add_argument("--root", default=str(ROOT))
    p.add_argument("--allow", help="allow file (default: <root>/tests/public-lint.allow)")
    p.add_argument("--aliases", default=os.environ.get(ALIASES_ENV))
    p.add_argument("--summary", action="store_true", help="print counts per rule only")
    p.add_argument("paths", nargs="*")
    args = p.parse_args(argv)
    try:
        allow = load_allow(args.allow or Path(args.root) / "tests" / "public-lint.allow")
        found = scan(args.root, args.paths or None, allow, load_aliases(args.aliases))
    except LintError as e:
        print(f"public-lint: error: {e}", file=sys.stderr)
        return EXIT_ERROR
    if args.summary:
        counts = {}
        for f in found:
            counts[f.rule] = counts.get(f.rule, 0) + 1
        for rule in RULES:
            if counts.get(rule):
                print(f"{rule}: {counts[rule]}")
    else:
        for f in found:
            print(f.format())
    files = len({f.path for f in found})
    print(f"public-lint: {len(found)} findings in {files} files", file=sys.stderr)
    return EXIT_FINDINGS if found else EXIT_CLEAN


def test_public_tree_is_clean():
    """The hosted ``public-lint`` check: the checkout has no finding."""
    found = scan(ROOT, aliases=load_aliases(os.environ.get(ALIASES_ENV)))
    assert not found, f"{len(found)} public-lint findings:\n" + "\n".join(f.format() for f in found[:200])


if __name__ == "__main__":
    sys.exit(main())
