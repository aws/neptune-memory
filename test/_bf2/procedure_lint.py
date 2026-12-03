# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Static procedure lints P1-P5 and P7-P12 (design R34).

Each ``check_pN(text, ...)`` returns a list of human-readable
violations; an empty list is a pass. The rules are the design's (R34 and its
v3.2-v3.6 corrections), read as follows where the design leaves a choice:

- P1: steps are numbered ``### N. Title`` headings (else top-level ``N.`` list
  items); a step body runs to the next ``#``-``###`` heading. Per step at most
  one fence and two non-blank prose lines; at most 12 steps and 150 lines per
  file; a numbered list inside a step is sub-procedure level 1 and a nested one
  level 2, deeper fails; a step fence that sets ``AWS_PROFILE=``/``AWS_REGION=``
  fails (v3.5: ``preflight`` resolves the graph env itself).
- P5: Cypher fences are ``cypher``/``opencypher`` fences or fences holding
  ``GraphQuery(`` or a ``MATCH``.
- P11: a scheduling call is a ``cron_add(``/``cron_update(``/``cron_trigger(``
  call shape or a ``crontab``/``launchctl``/``systemctl`` fence line; a
  negated mention ("MUST NOT call `cron_add`", a doctrine string) is not a
  call. enable-sync may hold command-mode jobs whose command is the directive
  (the daily sync job, R43) and at most one agent job
  ``nm-<project_key>-weekly-report`` naming ``weekly-report.sop.md``.
- P12 runs over Python test source, not procedures: a test whose every assert
  is ``"<literal>" in x`` pins a sentence.

- P4b (design R34 v3.3-v3.6): every fence's info string is
  ``bash nm-run expect-exit=<n>(|<n>)* [expect-nonempty] [params=a,b]`` or
  ``<lang> nm-norun reason=<slug>``; languages {bash, mcp, text,
  construal-rules}; exit codes from the table 0-6; an ``mcp`` fence is always
  ``nm-norun``; the ``construal-rules`` fence is ``reason=model-prompt``.
- P5b (design R34 v3.3, v3.5): inside an ``nm-run`` fence a
  ``<placeholder>`` is a whole argv token or a redirect target, its name is in
  ``PLACEHOLDERS`` and in the fence's ``params=``. ``PLACEHOLDERS`` adds
  ``adapter`` and ``root_id`` to the design's four: ``register`` takes them as
  required options at the tip (``register.py`` ``--adapter``, ``--root``).

P6 (the fence runner on ``disposable_scope``) is not here; it needs a graph.
"""
from __future__ import annotations

import ast
import json
import os
import re
from pathlib import Path

DIRECTIVE = "~/.local/bin/neptune-memory-backfill step --project <project_key>"
#: The daily sync job's command (R43): the directive plus
#: ``--scheduled``, which makes ``step`` exit only 0, 1 or 2 and notify the
#: owner. KiroCrew passes a command job no marker of its own (no env, no
#: argument), so the flag is the only way ``step`` can tell it runs as the job.
#: It is the job's command, never a person's: it may appear only in
#: enable-sync's job calls and the enable-sync-v2 prompt (P7, R15).
JOB_DIRECTIVE = DIRECTIVE + " --scheduled"
#: The daily sync job's name and schedule (``neptune_memory.backfill.sync_job``).
SYNC_JOB = {"name": "nm-<project_key>-sync", "cron_expr": "0 3 * * *", "timezone": "UTC"}
STEP_VERBS = {"Run", "Read", "Write", "Ask", "Stop", "Report", "Record", "Confirm", "Show"}
MAX_STEPS, MAX_LINES, MAX_LEVELS = 12, 150, 2

P3_RE = re.compile(r"(?i)\b(because|so that|this ensures|the reason|lesson|incident|"
                   r"this (exists|is) (for|why))\b")
P4_RE = re.compile(r"(?i)\b(count|verify|confirm|check) (that|the|every)\b")
P5_RE = re.compile(r"(?i)\b(SET|CREATE|MERGE|DELETE)\b")  # Cypher keywords are case-blind
# The entity id forms P8 refuses, plus the graph-local id form.
P8_RES = [re.compile(p) for p in (
    r"\bFloor\s*\d\b",
    r"\b(?:CN|D|I|T|PR|R|S|EV|A|P|X|E|AG|U)-[0-9a-f]{8}(?:[0-9a-f]{4})?\b",
    r"\bPhase\s*\d[a-c]?\b",
    r"(?i)\b(?:check|gate)\s*\d\b",
    r"(?i)\b(?:watermark|fetch_command|SourceRegistration|run_key|DECOMPOSE)\b",
    r"\b[A-Z]{1,2}-[0-9a-f]{8}\b",
)]
P10_RE = re.compile(r"(?i)never end your turn|ending a turn is stopping|monitor_start|"
                    r"monitor_stop|keep the turn")
_CALL_RE = re.compile(r"\b(cron_add|cron_update|cron_trigger)\s*\(")
_SHELL_SCHED_RE = re.compile(r"\b(crontab|launchctl|systemctl)\b")
_HOOK_EDIT_RE = re.compile(r"(?i)\b(edit|write|change|update|add)\b[^.\n]{0,60}"
                           r"(settings\.json|\.kiro/hooks|hooks\.json)")
_DIRECTIVE_RE = re.compile(r"(?:[~\w./$-]*/)?neptune-memory-backfill step\b(?:(?!\.\s)[^`\"'\n])*")
_FENCE_RE = re.compile(r"^(\s*)(```+|~~~+)(.*)$")
_STEP_HEAD_RE = re.compile(r"^###\s+(\d+)\.\s+(.*)$")
_LIST_STEP_RE = re.compile(r"^(\d+)[.)]\s+(.*)$")
_SUB_LIST_RE = re.compile(r"^(\s*)\d+[.)]\s+")
_HEAD_RE = re.compile(r"^(#{1,6})\s")


def split_fences(text: str):
    """``(prose_lines, fences)``: prose as ``(lineno, line)`` outside fences;
    fences as ``{"start", "info", "body"}`` (``start`` is the 0-based opener line)."""
    prose, fences, cur = [], [], None
    for i, line in enumerate(text.splitlines()):
        m = _FENCE_RE.match(line)
        if cur is None:
            if m:
                cur = {"start": i, "marker": m.group(2), "info": m.group(3).strip(), "body": []}
            else:
                prose.append((i, line))
        elif m and m.group(2).startswith(cur["marker"]) and not m.group(3).strip():
            fences.append(cur)
            cur = None
        else:
            cur["body"].append(line)
    if cur is not None:  # an unclosed fence: its text is still checked as a fence
        fences.append(cur)
    return prose, fences


def prose_text(text: str) -> str:
    return "\n".join(line for _, line in split_fences(text)[0])


def steps(text: str):
    """The procedure's steps: ``[{"n", "title", "lines": [0-based line numbers]}]``."""
    lines = text.splitlines()
    fenced = {i for f in split_fences(text)[1]
              for i in range(f["start"], f["start"] + len(f["body"]) + 2)}
    heads = [(i, m) for i, l in enumerate(lines) if i not in fenced
             for m in [_STEP_HEAD_RE.match(l)] if m]
    out = []
    if heads:
        for i, m in heads:
            end = next((j for j in range(i + 1, len(lines)) if j not in fenced
                        and (h := _HEAD_RE.match(lines[j])) and len(h.group(1)) <= 3),
                       len(lines))
            out.append({"n": int(m.group(1)), "title": m.group(2), "lines": list(range(i + 1, end))})
        return out
    items = [(i, m) for i, l in enumerate(lines) if i not in fenced
             for m in [_LIST_STEP_RE.match(l)] if m]
    for k, (i, m) in enumerate(items):
        end = items[k + 1][0] if k + 1 < len(items) else len(lines)
        out.append({"n": int(m.group(1)), "title": m.group(2), "lines": list(range(i + 1, end))})
    return out


def check_p1(text: str, *, size_waived: bool = False) -> list:
    """The R34 bound. ``size_waived`` (INDEX.md, by name) keeps only nesting."""
    bad, lines = [], text.splitlines()
    fences = split_fences(text)[1]
    st = steps(text)
    if not size_waived:
        if len(st) > MAX_STEPS:
            bad.append(f"{len(st)} steps > {MAX_STEPS}")
        if len(lines) > MAX_LINES:
            bad.append(f"{len(lines)} lines > {MAX_LINES}")
    for s in st:
        body = set(s["lines"])
        own = [f for f in fences if f["start"] in body]
        infence = {i for f in own for i in range(f["start"], f["start"] + len(f["body"]) + 2)}
        prose = [i for i in s["lines"] if i not in infence and lines[i].strip()
                 and not _SUB_LIST_RE.match(lines[i])]
        if not size_waived and len(own) > 1:
            bad.append(f"step {s['n']}: {len(own)} fences > 1")
        if not size_waived and len(prose) > 2:
            bad.append(f"step {s['n']}: {len(prose)} prose lines > 2")
        for f in own:
            if any(re.match(r"\s*(export\s+)?AWS_(PROFILE|REGION)=", b) for b in f["body"]):
                bad.append(f"step {s['n']}: fence sets AWS_PROFILE/AWS_REGION")
        indents = sorted({len(m.group(1)) for i in s["lines"] if i not in infence
                          for m in [_SUB_LIST_RE.match(lines[i])] if m})
        if len(indents) > MAX_LEVELS:
            bad.append(f"step {s['n']}: {len(indents)} sub-procedure levels > {MAX_LEVELS}")
    return bad


def check_p2(text: str) -> list:
    return [f"step {s['n']} starts with {(s['title'].split() or [''])[0]!r}"
            for s in steps(text)
            if (s["title"].split() or [""])[0].strip("*`") not in STEP_VERBS]


def _hits(rx, text: str, what: str) -> list:
    return [f"{what}: {m.group(0)!r}" for m in rx.finditer(text)]


def check_p3(text: str) -> list:
    return _hits(P3_RE, prose_text(text), "self-justification")


def check_p4(text: str) -> list:
    return _hits(P4_RE, prose_text(text), "mechanical check in prose")


def check_p5(text: str) -> list:
    bad = []
    for f in split_fences(text)[1]:
        body = "\n".join(f["body"])
        lang = (f["info"].split() or [""])[0].lower()
        if lang in ("cypher", "opencypher") or "GraphQuery(" in body \
                or re.search(r"(?im)^\s*(OPTIONAL\s+)?MATCH\s*\(", body):
            bad += _hits(P5_RE, body, f"write Cypher in fence at line {f['start'] + 1}")
    return bad


FENCE_LANGS = {"bash", "mcp", "text", "construal-rules"}
NORUN_REASONS = {"typed-tool-call", "creates-a-job", "reader-tool-named-at-run-time",
                 "model-prompt", "config", "format-reference"}
PLACEHOLDERS = {"scope_id", "question_id", "project_key", "path", "adapter", "root_id"}
_EXPECT_RE = re.compile(r"expect-exit=([0-6](?:\|[0-6])*)")
_PARAMS_RE = re.compile(r"params=([a-z_]+(?:,[a-z_]+)*)")
_REASON_RE = re.compile(r"reason=([a-z-]+)")
_PLACEHOLDER_RE = re.compile(r"<([A-Za-z_][A-Za-z0-9_]*)>")


def fence_mode(info: str) -> dict:
    """``{"lang", "mode", "rest"}`` from a fence info string."""
    toks = info.split()
    return {"lang": toks[0] if toks else "", "mode": toks[1] if len(toks) > 1 else "",
            "rest": toks[2:]}


def check_p4b(text: str) -> list:
    bad = []
    for f in split_fences(text)[1]:
        at, m = f"fence at line {f['start'] + 1}", fence_mode(f["info"])
        if m["lang"] not in FENCE_LANGS:
            bad.append(f"{at}: language {m['lang']!r} not in {sorted(FENCE_LANGS)}")
            continue
        if m["mode"] == "nm-run":
            if m["lang"] != "bash":
                bad.append(f"{at}: nm-run on a {m['lang']} fence")
            rest = list(m["rest"])
            if not rest or not _EXPECT_RE.fullmatch(rest[0]):
                bad.append(f"{at}: nm-run needs expect-exit=<n>(|<n>)* first")
                continue
            rest = rest[1:]
            if rest and rest[0] == "expect-nonempty":
                rest = rest[1:]
            if rest and _PARAMS_RE.fullmatch(rest[0]):
                rest = rest[1:]
            if rest:
                bad.append(f"{at}: unexpected {' '.join(rest)!r}")
        elif m["mode"] == "nm-norun":
            r = _REASON_RE.fullmatch(m["rest"][0]) if len(m["rest"]) == 1 else None
            if r is None or r.group(1) not in NORUN_REASONS:
                bad.append(f"{at}: nm-norun needs one reason=<slug> from {sorted(NORUN_REASONS)}")
            elif m["lang"] == "construal-rules" and r.group(1) != "model-prompt":
                bad.append(f"{at}: construal-rules must be reason=model-prompt")
        else:
            bad.append(f"{at}: no nm-run or nm-norun in {f['info']!r}")
        if m["lang"] == "mcp" and m["mode"] != "nm-norun":
            bad.append(f"{at}: an mcp fence is never run")
    return bad


def check_p5b(text: str) -> list:
    bad = []
    for f in split_fences(text)[1]:
        m = fence_mode(f["info"])
        if m["mode"] != "nm-run":
            continue
        at = f"fence at line {f['start'] + 1}"
        params = set()
        for t in m["rest"]:
            p = _PARAMS_RE.fullmatch(t)
            if p:
                params = set(p.group(1).split(","))
        for line in f["body"]:
            for ph in _PLACEHOLDER_RE.finditer(line):
                name, whole = ph.group(1), ph.group(0)
                s, e = ph.span()  # each occurrence on its own
                if not ((s == 0 or line[s - 1].isspace()) and (e == len(line) or line[e].isspace())):
                    bad.append(f"{at}: {whole} is not a whole token")
                elif name not in PLACEHOLDERS:
                    bad.append(f"{at}: {whole} is not a declared placeholder")
                elif name not in params:
                    bad.append(f"{at}: {whole} is not in params=")
    return bad


def directives(text: str) -> list:
    """Every ``neptune-memory-backfill step`` invocation, ``$HOME`` folded to ``~``."""
    home = os.path.expanduser("~")
    out = []
    for m in _DIRECTIVE_RE.finditer(text):
        d = m.group(0).strip().rstrip(".,;:)")
        for prefix in (home + "/", "$HOME/"):
            if d.startswith(prefix):
                d = "~/" + d[len(prefix):]
        out.append(d)
    return out


def check_p7(text: str, *, job_ok: bool = False) -> list:
    """Every directive is :data:`DIRECTIVE`; with ``job_ok`` (enable-sync and
    its prompt) the daily sync job's :data:`JOB_DIRECTIVE` is allowed too."""
    allowed = {DIRECTIVE, JOB_DIRECTIVE} if job_ok else {DIRECTIVE}
    bad = [f"directive {d!r} != {DIRECTIVE!r}" for d in directives(text) if d not in allowed]
    lines = text.splitlines()
    for s in steps(text):
        # The job's command is a job's field, not a directive the step gives;
        # enable-sync's job step names it in its create call and its update call.
        n = len([d for d in directives("\n".join(lines[i] for i in s["lines"]))
                 if not (job_ok and d == JOB_DIRECTIVE)])
        if n > 1:
            bad.append(f"step {s['n']}: {n} directives > 1")
    return bad


def check_p8(text: str) -> list:
    return [h for rx in P8_RES for h in _hits(rx, text, "jargon or graph-local id")]


def interview_texts(path) -> list:
    """Every question ``text`` in ``interview.json`` (empty when the file is absent)."""
    p = Path(path)
    if not p.exists():
        return []
    sets = json.loads(p.read_text()).get("sets", {})
    return [q["text"] for qs in sets.values() for q in qs if isinstance(q.get("text"), str)]


def check_p9(text: str, allowed=()) -> list:
    """No ``?``-sentence outside fences or inline code unless it equals a
    question sentence of an interview.json text (``{placeholder}`` matches any
    text, so a ``<placeholder>`` or a rendered value fills it)."""
    split = re.compile(r"(?<=[.!?])\s+|\n")
    pats = [re.compile(re.sub(r"\\\{\w+\\\}", ".+?", re.escape(s.strip())))
            for t in allowed for s in split.split(t) if s.strip().endswith("?")]
    body = re.sub(r"`[^`\n]*`", "", prose_text(text))
    bad = []
    for sent in split.split(body):
        sent = sent.strip().lstrip("#>-*| ").strip()
        if not sent.endswith("?"):
            continue
        if not any(p.fullmatch(sent) for p in pats):
            bad.append(f"question not from interview.json: {sent!r}")
    return bad


def check_p10(text: str) -> list:
    return _hits(P10_RE, text, "keep-the-turn")


def _call_text(text: str, pos: int) -> str:
    """``name(...)`` from ``pos`` to its balanced ``)``; quoted text is skipped."""
    depth, quote, i = 0, None, text.index("(", pos)
    while i < len(text):
        c = text[i]
        if quote:
            quote = None if c == quote else quote
        elif c in "\"'":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return text[pos:i + 1]
        i += 1
    return text[pos:]


def check_p11(text: str, *, enable_sync: bool = False) -> list:
    bad = []
    calls = [(m.start(), m.group(1)) for m in _CALL_RE.finditer(text)]
    for f in split_fences(text)[1]:
        for b in f["body"]:
            if _SHELL_SCHED_RE.search(b):
                bad.append(f"scheduling shell line: {b.strip()!r}")
    bad += _hits(_HOOK_EDIT_RE, prose_text(text), "settings/hooks edit")
    if not enable_sync:
        return bad + [f"scheduling call {name}(" for _, name in calls]
    agent_jobs = 0
    for pos, name in calls:
        call = _call_text(text, pos)
        cmd = re.search(r"command\s*=\s*[\"']([^\"']*)[\"']", call)
        # cron_update only reshapes the daily sync job in place, by the id
        # ``status --sync-job`` printed (R43: idempotent enable-sync); KiroCrew's
        # cron_update takes no command. Any other scheduling call is refused.
        if name == "cron_update":
            if _kw(call, "job_id") != "<sync_job>" or cmd:
                bad.append(f"enable-sync calls {name}( on another job or with a command")
            continue
        if name != "cron_add":
            bad.append(f"enable-sync calls {name}(")
            continue
        if cmd:
            if directives(cmd.group(1)) != [JOB_DIRECTIVE] or cmd.group(1).strip() not in (
                    JOB_DIRECTIVE, JOB_DIRECTIVE.replace("~", os.path.expanduser("~"), 1)):
                bad.append(f"command job is not the scheduled directive: {cmd.group(1)!r}")
        else:
            agent_jobs += 1
            if "nm-<project_key>-weekly-report" not in call or "weekly-report.sop.md" not in call:
                bad.append("agent job is not nm-<project_key>-weekly-report on weekly-report.sop.md")
    if agent_jobs > 1:
        bad.append(f"{agent_jobs} agent jobs > 1")
    return bad


def check_p12(source: str) -> list:
    """Tests whose every assert only pins a sentence (``"<literal>" in x``)."""
    bad = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.FunctionDef) and node.name.startswith("test")):
            continue
        asserts = [n for n in ast.walk(node) if isinstance(n, ast.Assert)]

        def pin(a):
            t = a.test
            return (isinstance(t, ast.Compare) and len(t.ops) == 1 and isinstance(t.ops[0], ast.In)
                    and isinstance(t.left, ast.Constant) and isinstance(t.left.value, str))
        if asserts and all(pin(a) for a in asserts):
            bad.append(f"{node.name}: only pins a sentence")
    return bad


# ── Doctrine strings (test_manifest.py:741-746, 749-755, 764-768; design R34 v3.3) ──

DOCTRINE = {
    "bootstrap-project.sop.md": (["This SOP creates NO jobs"], ["cron_add", "cron_trigger"]),
    "INDEX.md": (["nm-<project_key>-daily-sync", "nm-<project_key>-weekly-report",
                  "AFTER the initial backfill", "The bootstrap SOP itself creates NO jobs"], []),
    "daily-sync.sop.md": (["MUST NOT call `cron_add`", "attended act"], []),
}


def doctrine_problems(name: str, text: str) -> list:
    need, banned = DOCTRINE[name]
    return ([f"missing {s!r}" for s in need if s not in text]
            + [f"names {s!r}" for s in banned if s in text])


def index_link_problems(index: Path) -> list:
    """Every relative link in INDEX.md resolves to a file in its own directory."""
    bad, base = [], index.parent.resolve()
    for label, target in re.findall(r"\[([^\]]*)\]\(([^)\s]+)\)", index.read_text()):
        if re.match(r"[a-z]+:", target) or target.startswith("#"):
            continue
        path = target.split("#", 1)[0]
        dest = (base / path).resolve()
        if ".." in Path(path).parts or dest.parent != base or not dest.is_file():
            bad.append(f"[{label}]({target})")
    return bad


def human_only_sections(text: str) -> list:
    """The bullet texts of each ``## Human-only actions`` section, one list per section."""
    out, cur = [], None
    for _, line in split_fences(text)[0]:
        if re.match(r"^##\s+Human-only actions\s*$", line):
            cur = []
            out.append(cur)
        elif re.match(r"^#{1,2}\s", line):
            cur = None
        elif cur is not None and line.startswith("- "):
            cur.append(line[2:].strip())
    return out


#: Remedies that send the owner to an app page that must be open
#: (``test_no_open_app_page_restart_remedy``; design O9-5).
APP_PAGE_RE = re.compile(r"(?i)open the NeptuneMemory app page|open the app page|"
                         r"app page is open|the app page or")


def unstruck(text: str) -> str:
    return re.sub(r"~~.*?~~", "", text, flags=re.S)


# ── The v2 enable-sync flow ────────────────────────────────────────────────

#: The print before every ask of ``weekly_report``, byte-equal.
WEEKLY_PRINT = "~/.local/bin/neptune-memory-backfill record-answers --scope <scope_id> --open --only weekly_report"
SCOPE_LINE = "Scope id for <project_key>: <scope_id>"
_ROLES = {"status": "status --scope <scope_id> --json", "open": "--open --set enable_sync",
          "old": "--question old_jobs_removed", "show": "--show --set enable_sync",
          "job": 'cron_add(name="nm-<project_key>-weekly-report"',
          "syncread": "--sync-job", "sync": 'cron_add(name="nm-<project_key>-sync"'}
_REF = re.compile(r"\bstep (\d+)\b")


def step_parts(text: str) -> list:
    """``[{"n", "prose", "info", "code"}]``: each step's prose on one line and its fence."""
    lines, fences, out = text.splitlines(), split_fences(text)[1], []
    for s in steps(text):
        own = [f for f in fences if f["start"] in set(s["lines"])]
        inf = {i for f in own for i in range(f["start"], f["start"] + len(f["body"]) + 2)}
        out.append({"n": s["n"], "info": own[0]["info"] if own else "", "code": "\n".join(own[0]["body"]) if own else "",
                    "prose": " ".join(lines[i].strip() for i in s["lines"] if i not in inf and lines[i].strip())})
    return out


def routes(prose: str, prefix: str) -> set:
    """The step numbers named by the sentences of ``prose`` that start with ``prefix``."""
    return {int(n) for t in re.split(r"(?<=\.)\s+(?=[A-Z`])", prose) if t.startswith(prefix) for n in _REF.findall(t)}


def enable_sync_roles(text: str) -> dict:
    """Each role's step, found by its fence (never by number); ``final`` is the last step."""
    parts = step_parts(text)
    got = {r: next((p for p in parts if k in p["code"]), None) for r, k in _ROLES.items()}
    got["print"] = next((p for p in parts if p["code"].strip() == WEEKLY_PRINT), None)
    got["ask"] = next((p for p in parts if "--question weekly_report" in p["code"] and "--supersede" in p["code"]), None)
    got["final"] = parts[-1] if parts else None
    return got


def fresh_consent_problems(text: str) -> list:
    """Only this run's ``weekly_report`` write reaches the job."""
    r = enable_sync_roles(text)
    bad = [f"no {k} step" for k in ("open", "print", "ask", "show", "job") if r[k] is None]
    if bad:
        return bad
    a, pr, sh, jb = (r[k]["n"] for k in ("ask", "print", "show", "job"))
    checks = [(a == pr + 1, "the step before the weekly_report write is not the print"),
              ("3" in _EXPECT_RE.search(r["ask"]["info"]).group(1).split("|"), "the write does not list exit 3"),
              (routes(r["ask"]["prose"], "Exit 3:") == {pr}, "exit 3 of the write does not go back to the print"),
              (routes(r["open"]["prose"], "Exit 0:") == {pr}, "exit 0 of the open step does not re-ask"),
              ("No earlier recorded `weekly_report` answer stands in" in r["open"]["prose"], "no-consent line missing"),
              (a < sh == jb - 1, "the --show read and the job do not follow the write"),
              (text.count("--question weekly_report") == 1, "weekly_report is recorded by two fences")]
    bad = [why for ok, why in checks if not ok]
    for p in step_parts(text):
        if p["n"] < a and {sh, jb} & {int(n) for n in _REF.findall(p["prose"])}:
            bad.append(f"step {p['n']}: reaches the --show read or the job before the write")
        # The daily sync job's step (R43) makes the one job the weekly
        # consent does not gate; it is checked by sync_step_problems.
        if p["n"] not in (jb, (r["sync"] or {}).get("n")) and "cron_add(" in p["code"] + p["prose"]:
            bad.append(f"step {p['n']}: cron_add outside the step that creates the job")
    return bad


def report_channel_problems(text: str) -> list:
    """``report_channel`` is asked only after this run's
    ``weekly_report`` write and before the ``--show`` read, by its own
    fence; a ``no`` never reaches it."""
    r = enable_sync_roles(text)
    rc = next((p for p in step_parts(text) if "--question report_channel" in p["code"]), None)
    if rc is None or r["ask"] is None or r["show"] is None:
        return ["no report_channel step after the weekly_report write"]
    a, n, sh = r["ask"]["n"], rc["n"], r["show"]["n"]
    checks = [(a < n < sh, "report_channel is not asked between the weekly_report write and --show"),
              (n not in routes(r["ask"]["prose"], "Exit 0 with `no`:"), "a no reaches report_channel"),
              (text.count("--question report_channel") == 1, "report_channel is recorded by two fences"),
              (routes(rc["prose"], "Exit 0:") == {sh}, "the report_channel step's exit 0 does not go to --show"),
              (r["open"] is not None and bool(routes(r["open"]["prose"], "Exit 3:"))
               and n not in routes(r["open"]["prose"], "Exit 3:"),
               "the open step's exit 3 does not route, or sends report_channel ahead of the weekly_report write"),
              (not [p["n"] for p in step_parts(text) if p["n"] < a and "--question <question_id>" in p["code"]],
               "a generic question step before the weekly_report write can ask report_channel")]
    return [why for ok, why in checks if not ok]


#: Words that would narrow the --session rule to some
#: ``record-answers`` calls; every call takes ``--session`` (cli.SESSION_VERBS).
_SESSION_NARROWED = re.compile(r"(?i)\bthat records? an answer|answer-recording|records an answer\b")


def session_rule_problems(text: str) -> list:
    """The ``--session <session_id>`` sentence names every
    ``record-answers`` command, with no qualifier that leaves some out."""
    said = [t for t in re.split(r"(?<=\.)\s+", " ".join(text.split()))
            if "--session <session_id>" in t and "record-answers" in t]
    if not said:
        return ["no --session sentence naming record-answers"]
    bad = []
    for t in said:
        if "every" not in t:
            bad.append(f"the --session sentence does not say every: {t[:80]}")
        if _SESSION_NARROWED.search(t):
            bad.append(f"the --session sentence narrows record-answers: {t[:80]}")
    return bad


def preflight_scope_problems(text: str) -> list:
    """The step that runs preflight takes the scope id from
    ``project.scope_id``, where the reply carries it; there is no top-level
    ``scope_id`` (``bootstrap_engine.preflight``)."""
    step = next((p for p in step_parts(text) if "neptune-memory-project preflight" in p["code"]), None)
    if step is None:
        return ["no preflight step"]
    checks = [("`project.scope_id`" in step["prose"], "the preflight step does not read `project.scope_id`"),
              ("`scope_id`" not in step["prose"], "the preflight step reads a top-level `scope_id`")]
    return [why for ok, why in checks if not ok]


def sync_step_problems(text: str) -> list:
    """R43: after the old jobs are removed and after the weekly
    job step, one step reads ``status --sync-job`` and the next, the final
    step, creates the daily sync job only on ``sync_job=none`` and updates it
    by id otherwise."""
    r = enable_sync_roles(text)
    if r["sync"] is None or r["syncread"] is None:
        return ["no daily sync job step"]
    s, rd = r["sync"], r["syncread"]
    checks = [(r["old"] is not None and r["old"]["n"] < rd["n"], "the old jobs are not removed first"),
              (r["job"] is not None and r["job"]["n"] < rd["n"], "the weekly job step is not before it"),
              (s["n"] == rd["n"] + 1 == r["final"]["n"], "the --sync-job read, then the job in the final step"),
              ("With `sync_job=none`, make the job" in s["prose"], "no create-on-none line"),
              ("make no second one" in s["prose"], "no update-in-place line"),
              ('cron_update(job_id="<sync_job>"' in s["code"], "the update is not in the job's step")]
    return [why for ok, why in checks if not ok]


def no_path_problems(text: str) -> list:
    """A ``no`` makes no weekly job and ends on the final step's scope id line."""
    r = enable_sync_roles(text)
    if r["ask"] is None:
        return ["no weekly_report write"]
    fin = r["final"]["n"]
    # A no still makes the daily sync job (R43): it goes to that job's
    # --sync-job read, the step before the final one (sync_step_problems).
    to = r["syncread"]["n"] if r["syncread"] is not None else fin
    refs = {int(n) for n in re.findall(r"\bstep (\d+)'s scope id line", text)}
    return [why for ok, why in (
        (routes(r["ask"]["prose"], "Exit 0 with `no`:") == {to},
         "a no does not go to the daily sync job's read (or, with none, the final step)"),
        (SCOPE_LINE in r["final"]["prose"], f"the final step has no {SCOPE_LINE!r}"),
        (refs <= {fin}, f"the scope id line is named on step {sorted(refs - {fin})}")) if not ok]


def _kw(call: str, key: str):
    m = re.search(rf"\b{key}\s*=\s*(\"[^\"]*\"|'[^']*'|[^,)\s]+)", call)
    return None if m is None else m.group(1).strip("\"'")


def _sync_job_bad(c: str, *, update: bool) -> bool:
    """The daily sync job's create call (``name``, :data:`JOB_DIRECTIVE`) or
    in-place update (``job_id="<sync_job>"``, no ``command``: KiroCrew's
    cron_update cannot change one) is not exactly R43's command job
    (:data:`SYNC_JOB`, ``agent="NeptuneMemory"``, ``timeout=1800``, no
    ``timeout_secs``). The update passes no ``cron_expr`` and no
    ``timezone``, so a time the owner set in the Schedule view survives a
    re-run; neither call passes
    ``auto_pause_after_failures``: KiroCrew's default pause after five
    failed runs is the alarm for real failures."""
    named = _kw(c, "job_id") == "<sync_job>" if update else _kw(c, "name") == SYNC_JOB["name"]
    command = None if update else JOB_DIRECTIVE
    when = (None, None) if update else (SYNC_JOB["cron_expr"], SYNC_JOB["timezone"])
    return (not named or (_kw(c, "command"), _kw(c, "agent"), _kw(c, "timeout"),
                          _kw(c, "cron_expr"), _kw(c, "timezone"))
            != (command, "NeptuneMemory", "1800") + when
            or _kw(c, "timeout_secs") is not None or _kw(c, "auto_pause_after_failures") is not None
            or _kw(c, "channel") not in (None, "<report_channel>"))


def enable_sync_job_problems(text: str) -> list:
    """R43 job shapes: at most one daily sync command job (created, or updated
    in place by ``job_id``) and at most one weekly agent job. No
    call sets ``approval_mode``: KiroCrew refuses ``auto`` from an agent, so
    the owner sets it in the Schedule view."""
    found = [(m.group(1), _call_text(text, m.start())) for m in _CALL_RE.finditer(text)]
    calls = [c for n, c in found if n == "cron_add"]
    upd = [c for n, c in found if n == "cron_update"]
    cmd = [c for c in calls if _kw(c, "command") is not None]
    agent = [c for c in calls if _kw(c, "command") is None]
    bad = [] if len(cmd) <= 1 and len(agent) <= 1 and len(upd) <= 1 else [
        f"{len(cmd)} command, {len(agent)} agent jobs, {len(upd)} updates"]
    bad += [f"enable-sync calls {n}(" for n, _ in found if n not in ("cron_add", "cron_update")]
    bad += ["an update with no create call"] if upd and not cmd else []
    bad += [f"command job: {c}" for c in cmd if _sync_job_bad(c, update=False)]
    bad += [f"command job update: {c}" for c in upd if _sync_job_bad(c, update=True)]
    bad += [f"weekly job: {c}" for c in agent if (_kw(c, "name"), _kw(c, "agent"))
            != ("nm-<project_key>-weekly-report", "NeptuneMemory") or _kw(c, "timeout_secs") is None
            or _kw(c, "timeout") is not None or "channel_id=<report_channel>" not in (_kw(c, "message") or "")
            or "/sops/backfill-v2/weekly-report.sop.md" not in (_kw(c, "message") or "")]
    return bad + (["a call sets approval_mode"] if any("approval_mode" in c for _, c in found) else [])


# ── Unlisted exits and the R42 moved-owner notice ─────────────────────────

#: The two INDEX.md "Rules" lines, verbatim.
EXIT_RULE = ("An exit code that a step's `expect-exit` fence does not list stops the SOP with the "
             "closed template; it never falls through to the next step.")
CLOSED_TEMPLATE = ("In an attended SOP the closed template is the fixed stop message `Stopped at exit "
                   "<n>: <the line the command printed>. Next: <the owner action that line names>.`, "
                   "which names the exit, the cause and the next owner action; show it and stop.")
STOP_LINE = "Exit 1 or 2: stop with the closed template; make no job."
_EXIT_SENT = re.compile(r"(?:Exits?|Any other exit|Other exits)\b([^:]*):")
_FORWARD = re.compile(r"\bgo (?:on|to|back)\b|\bcontinue\b|\bstep \d+\b|--show|cron_add\(")
#: A sentence that starts a moved-owner notice.
NOTICE_START = re.compile(r"This project moved to the new backfill\.|Your project\b[^.\n]*\bmoved\b")


def index_rule_problems(index_text: str) -> list:
    """The exit rule and the closed-template sentence, each a whole line of INDEX.md "Rules"."""
    rules = index_text.split("\n## Rules\n", 1)[-1].split("\n## ", 1)[0] if "\n## Rules\n" in index_text else ""
    lines = {ln.strip().lstrip("-* ").strip() for ln in rules.splitlines()}
    return [f"INDEX.md Rules lacks {w[:40]!r}..." for w in (EXIT_RULE, CLOSED_TEMPLATE) if w not in lines]


def unlisted_exit_problems(text: str) -> list:
    """Every ``expect-exit`` fence: a sentence of its step that names an exit the
    fence does not list (or "any other exit") may only stop, never route on."""
    bad = []
    for p in step_parts(text):
        m = _EXPECT_RE.search(p["info"])
        if not m:
            continue
        listed = set(m.group(1).split("|"))
        for sent in re.split(r"(?<=\.)\s+(?=[A-Z`])", p["prose"]):
            h = _EXIT_SENT.match(sent)
            if not h:
                continue
            ex = set(re.findall(r"[0-6]", h.group(1))) or {"other"}
            if ex - listed and _FORWARD.search(sent[h.end():]):
                bad.append(f"step {p['n']}: unlisted exit {sorted(ex - listed)} routed on: {sent[:80]!r}")
    return bad


def notice_segments(text: str) -> list:
    """Each moved-owner notice in ``text``: from its first sentence to the end of the line."""
    return [text[m.start():].split("\n", 1)[0] for m in NOTICE_START.finditer(text)]


def notice_problems(text: str, canon: str) -> list:
    """A notice that is not the canonical text, or that says "paused until"."""
    bad = [f"notice differs from the R42 text: {s[:60]!r}" for s in notice_segments(text)
           if not s.startswith(canon)]
    return bad + [f"says 'paused until': {s[:60]!r}" for s in notice_segments(text) if "paused until" in s]


def notice_command_problems(text: str) -> list:
    """Each notice names the R15 directive, and no other ``neptune-memory-backfill step``."""
    bad = []
    for s in notice_segments(text):
        got = directives(s)
        if got != [DIRECTIVE]:
            bad.append(f"notice command {got!r} != [{DIRECTIVE!r}]")
    return bad


# ── What a v2 SOP tells the agent to say ───────────────────────────────────

#: A sentence or clause that tells the agent to put something in front of the owner.
SAY_VERB = re.compile(r"(?i)^(?:(?:then|and)\s+)?(?:report|say|tell|show)\s")
#: A scope-id placeholder (``scope_id``, ``<scope_id>``, ``lookup.scope_id``) or a filled-in id.
_SAY_SCOPE = re.compile(r"scope_id|\bS-[0-9a-f]{8}")
#: Exit-code text: "Exit 3", "exits 3 or 4", "exit code 2".
_SAY_EXIT = re.compile(r"(?i)\bexit(?:s| code)?\s+\d")


def owner_line_problems(text: str) -> list:
    """An agent that quotes an exit branch to the owner quotes the scope id
    with it. A prose line that starts with Report/Say/Tell/Show, and any sentence or
    clause of a line that starts with one, holds no scope-id placeholder and
    no exit-code text: exit branches are instructions to the agent, on lines
    of their own. Enable-sync's closing ``SCOPE_LINE`` is shown by design
    (O9-2) and is the one exemption."""
    bad = []
    for no, line in split_fences(text)[0]:
        body = line.strip().lstrip("-*>0123456789.) ").replace(SCOPE_LINE, "")
        parts = [body] if SAY_VERB.match(body) else []
        parts += [c for c in re.split(r"(?<=[.;:])\s+", body)[1:] if SAY_VERB.match(c)]
        for part in parts:
            for rx, what in ((_SAY_SCOPE, "a scope id"), (_SAY_EXIT, "an exit code")):
                if rx.search(part):
                    bad.append(f"line {no + 1}: an owner-facing line names {what}: {part[:80]!r}")
    return bad


# ── The interview SOPs name no scope id ────────────────────────────────────

#: A scope id in any form: the placeholder or key (``scope_id``, ``<scope_id>``,
#: ``lookup.scope_id``), the ``--scope`` option, or an ``S-`` id or placeholder.
_SCOPE_ANY = re.compile(r"scope_id|--scope\b|(?<![\w-])S-[0-9A-Za-z<]")
#: The v2 SOPs whose every step and fence is held to it: the two an owner
#: drives through the interview with the project key. enable-sync makes the
#: weekly job, whose message carries the scope id the unattended weekly-report
#: run passes to its graph tool calls, so both still name it.
SCOPE_FREE_SOPS = ("bootstrap-project.sop.md", "daily-sync.sop.md")


def scope_free_problems(text: str, exempt=(SCOPE_LINE,)) -> list:
    """Every step line (prose and fence) and every fence (info string and
    body) of ``text`` names no scope id: an agent repeats to the owner every
    scope id it reads, whatever the SOP says about it. ``exempt`` lines are
    removed first: enable-sync's closing ``SCOPE_LINE`` shows the scope id by
    design (O9-2) and is the one exemption."""
    lines = text.splitlines()
    seen = {i for s in steps(text) for i in s["lines"]}
    for f in split_fences(text)[1]:
        seen |= set(range(f["start"], f["start"] + len(f["body"]) + 1))
    bad = []
    for i in sorted(seen):
        line = lines[i] if i < len(lines) else ""
        for e in exempt:
            line = line.replace(e, "")
        m = _SCOPE_ANY.search(line)
        if m:
            bad.append(f"line {i + 1}: names a scope id ({m.group(0)!r}): {line.strip()[:80]!r}")
    return bad
