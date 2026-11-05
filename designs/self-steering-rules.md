# Self-Steering Rules — Design

## Problem

Agents repeatedly fail to use the right tool or follow the right
procedure for common tasks. Human has to intervene with the same
correction every time ("use the review tool for code reviews", "read the
procedure first", "don't run the login flow yourself"). These corrections are
predictable from the prompt content.

## Core Model

**Trigger text → Action text.**

A steering rule is a `memory:Resource` tagged `steering`:

- `title` = rule name (human label, e.g., "Read CR")
- `content_body` = trigger text (WHAT GETS EMBEDDED — the match surface)
- `description` = action text (WHAT GETS INJECTED when the trigger fires)
- `tags` = ["steering"]
- `scope_id` = workspace or project scope

No new types. No new properties. No new edges. Uses existing Resource
infrastructure: versioning, scope membership, tagging, status lifecycle.

### Embedding Behavior

`ResourceCreate` with `content_body` embeds the content_body text,
overriding the default all-properties embedding. So:

- Vector search matches user prompt against the trigger (content_body)
- The action text (description) is NOT in the embedding — no dilution

### One Trigger Per Resource

Each content_body is embedded as a SINGLE vector. Multiple triggers in
one content_body get averaged into one embedding.

**Decision rule for authors:** If a user would say trigger A *without*
saying trigger B, they need separate Resources. Near-synonyms can share
one Resource; distinct intents need separate ones (same action text,
different trigger text).

### Scope Matching

Scope determines which rules are **considered** — the candidate set
for vector matching. A rule fires if it's in the agent's current scope
or any ancestor scope (walk-up via `skos:narrower` in reverse, same
pattern as `ConstraintList(scope_walk="up")`).

Place rules at the level where they apply:
- Workspace-level: guidance for all agents in all projects
- Project-level: guidance for anyone working on that project
- Feature-level: guidance specific to one workstream

Most rules belong at the **project** or **workspace** level. Feature-
scoped rules are rare — only for guidance that would be noise outside
that specific workstream.

### Threshold

`STEERING_THRESHOLD = 1.2` (L2 distance; lower = closer match).

**Derivation.** For unit-normalized embeddings (Titan V2):

    L2² = 2(1 − cos θ)
    L2  = √(2(1 − cos θ))

Standard retrieval practice: cosine ≥ 0.3 for "meaningfully related."

    cosine 0.3 → L2 = √(2 × 0.7) = √1.4 ≈ 1.18
    cosine 0.4 → L2 = √(2 × 0.6) = √1.2 ≈ 1.10

Threshold 1.2 corresponds to cosine ≈ 0.28 — slightly generous but
validated empirically against production rules:

    Prompt: "read the CR and post comments"
      0.82  Post on CR        ← relevant
      1.06  CR creation       ← relevant
      1.07  Read CR           ← relevant
      1.30  Full paths/URLs   ← noise (correctly excluded at 1.2)

    Prompt: "send a message to tmux pane 5"
      0.66  Tmux addressing   ← relevant
      1.41  RHS shell idiom   ← noise (correctly excluded at 1.2)

Genuine semantic matches cluster 0.7–1.1. Noise starts above 1.2.

### Rule Authorship

Rules are managed by:
- Humans directing agents ("add a rule that...")
- Agents on their own behalf ("I didn't remember X, adding a rule")
- Seed scripts for initial deployment

All use `ResourceCreate(..., tags=["steering"])`. No special tool.

**Keep action text concise.** It gets injected into the agent's own
input context every time the rule fires. Verbose actions waste tokens
on every matching turn. Aim for 1-3 sentences. Reference a Procedure
ID or Resource ID rather than inlining detailed instructions.

## Injection Mechanism

### Hook Behavior

The existing `userPromptSubmit` hook (timeout: 15,000ms) fires at turn
start. Receives prompt on stdin, emits context on stdout. All output
concatenated into one `--- CONTEXT ENTRY BEGIN ---` block before the
user message.

Subagents spawned via the internal kiro `subagent` tool run IN THE SAME
PROCESS — they do NOT fire hooks independently. Only Submit()-dispatched
workers (separate kiro-cli processes) fire their own hooks.

### Steering Section (before constraints)

```python
# 3. Steering injection (5s timeout, fail gently)
if graph_id and prompt:
    t0 = time.monotonic()
    try:
        from neptune_memory.steering import match_steering
        stats = {}
        steering_json = match_steering(prompt, scope_id, state, stats=stats)
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        if steering_json:
            print(steering_json)
            _log_steering(audit_dir, {"event": "match", "turn": current_turn,
                                      "scope": scope_id, "elapsed_ms": elapsed_ms,
                                      "candidates": stats["candidates"],
                                      "cooldown_skips": stats["cooldown_skips"],
                                      "fired": stats["fired"], ...})
            print(f"Hook: steering fired ({stats['fired']} rules, {elapsed_ms}ms)",
                  file=sys.stderr)
        else:
            _log_steering(audit_dir, {"event": "miss", ...})
    except Exception as exc:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        print(f"Hook: steering failed ({elapsed_ms}ms): {exc}", file=sys.stderr)
        _log_steering(audit_dir, {"event": "error", ...})
```

If Bedrock times out (5s cap on the client), the exception is caught,
logged, and the hook continues. The agent loses steering that turn but
gets everything else.

### Output Format: JSON

```json
{"steering": [
  {"rule": "R-00008005", "title": "Read CR", "score": 0.82,
   "action": "Use the code-review agent (via subagent) to read code reviews..."}
]}
```

Steering-tagged Resources use `description` as action text (imperative
instruction). This is a documented convention for the `steering` tag —
other Resources use description as summary.

### Concrete Example — Full Turn

User types: `"read CR-<id> and post review comments"`

Hook embeds the prompt, vector searches Resources tagged `steering`
in scope (self + ancestors). Matches "Read CR" rule (score 0.82). Agent sees:

```
--- CONTEXT ENTRY BEGIN ---
This section (like others) contains important information...

{"steering": [
  {"rule": "R-00008005", "title": "Read CR", "score": 0.82,
   "action": "Use the code-review agent (via subagent) to read code reviews. Its review tools authenticate to the review service. Do NOT use curl: interactive auth is unreliable from agents."}
]}
Active constraints for scope S-0000f007
- Every release MUST bump version in pyproject.toml
--- CONTEXT ENTRY END ---

--- USER MESSAGE BEGIN ---
read CR-<id> and post review comments
--- USER MESSAGE END ---
```

## Scoring

### Vector Search (L2 Distance)

Neptune Analytics returns L2 distance (lower = closer match).
Threshold is the MAXIMUM distance to fire — candidates beyond this
are discarded.

```python
STEERING_THRESHOLD = 1.2  # L2 distance. Noise starts above this (see Threshold section).

matches = vector_search(
    prompt_embedding,
    types=["Resource"],
    tags=["steering"],
    scope_id=scope_id,   # self + ancestor scopes (walk-up)
)
# Filter: discard matches with distance > STEERING_THRESHOLD
# Sort: ascending by distance (closest first)
```

### Keyword Re-Ranking

After vector search returns candidates, apply keyword boost BEFORE
threshold filtering. Keywords are extracted from the rule's **title**
(split on commas and whitespace, filtered to ≥4 chars). Matches REDUCE
the L2 distance (making it a better match), allowing near-miss rules
with strong keyword overlap to be rescued into the passing window:

```python
KEYWORD_BOOST = 0.1   # reduce L2 distance per keyword hit
MAX_BOOST = 0.3       # cap total reduction — rescue window [THRESHOLD, THRESHOLD+0.3]

for match in matches:
    words = [w for w in re.split(r'[,\s]+', match.title.lower()) if len(w) >= 4]
    hits = sum(1 for w in words
               if re.search(r'\b' + re.escape(w) + r'\b', prompt_lower))
    match.score = max(0.0, match.score - min(hits * KEYWORD_BOOST, MAX_BOOST))

# Filter: discard matches with boosted distance > STEERING_THRESHOLD
# Sort: ascending by post-boost distance (closest first)
```

## Cross-Turn Dedup

### The Problem: Context Rot

Steering injected 20 turns ago has rotted out of the agent's context
window (compaction, or just distance). The agent no longer "remembers"
the guidance. Time is irrelevant — what matters is how many turns have
passed (the proxy for context rot).

### State File

Per-agent at `{NEPTUNE_MEMORY_PROJECT_DIR or cwd}/neptune-memory-state/{agent}/steering-state.json`:

```json
{
  "turn": 49,
  "last_fired": {
    "R-00008005": 47,
    "R-e5f6g7h8": 44
  },
  "constraints_hash": "ed7344c3e04411c56dff8f86efc5fe5c",
  "constraints_turn": 41
}
```

Values are turn numbers, not timestamps.

### State Lifecycle — Single Owner

Within one hook run the hook is the **sole owner** of the state dict: every
section mutates it, and only the end of the hook writes the file (State File
Safety covers hooks that run at the same time). This is the critical
invariant that prevents state clobbering between sections:

```
hook start:
    state = load_state(state_file)          # read at the start
    state["turn"] += 1                      # increment turn

    match_steering(prompt, scope_id, state, stats={})  # mutates state["last_fired"]
    constraint_dedup(state)                  # mutates state["constraints_*"]

    with locked(state_folder):              # at the end only
        now = load_state(state_file)        # what the file holds now
        if now["turn"] >= state["turn"] - 1:  # not a count lower than this turn read
            apply_this_turns_changes(now)   # turn, cooldowns started, constraint record
            save_state(state_file, now)     # ONE write to disk (atomic)
hook end
```

`match_steering` receives the state dict **by reference** and mutates
it in place. It NEVER reads from or writes to the file. The `stats`
dict receives telemetry counters (candidates, cooldown_skips, fired)
for the audit log. The function signature:

```python
def match_steering(prompt: str, scope_id: str | None, state: dict,
                   stats: dict) -> str | None:
    """Match prompt against steering rules, return JSON or None.

    Mutates state["last_fired"] in place. Caller owns file I/O.
    stats dict receives telemetry: candidates, cooldown_skips, fired.
    """
```

Hook owns state load/save; `match_steering` is a pure function over
the dict.

### Steering Dedup Logic

```python
COOLDOWN_TURNS = 10  # single constant for steering and constraints

# state["turn"] already incremented by hook before this runs
current_turn = state["turn"]

for match in matches:
    last_turn = state["last_fired"].get(match.id, -COOLDOWN_TURNS)
    if (current_turn - last_turn) < COOLDOWN_TURNS:
        continue  # still in context — skip
    emit(match)
    state["last_fired"][match.id] = current_turn
# state dict is mutated — hook will persist it
```

`COOLDOWN_TURNS` is a constant on the MCP server (the hook),
not a property of individual rules. If a rule fired within the last 10
turns on this agent, skip it — the guidance is likely still in context.
After 10 turns, re-inject (context rot is likely).

### Constraint Dedup Logic

Same cooldown as steering — constraints are suppressed after injection
and re-injected when they've aged out of attention. Hash punch-through
handles the rare case where constraints change mid-conversation.

```python
# Uses same COOLDOWN_TURNS constant and shared state dict
body_hash = md5(constraint_output)
prev_hash = state.get("constraints_hash", "")
last_constraint_turn = state.get("constraints_turn", -COOLDOWN_TURNS)
turns_since = current_turn - last_constraint_turn

if turns_since >= COOLDOWN_TURNS or body_hash != prev_hash:
    print(constraint_output)
    state["constraints_turn"] = current_turn
    state["constraints_hash"] = body_hash
# state dict is mutated — hook will persist it
```

Behavior:
- **Turn 1**: Always injected (no prior state)
- **Turns 2-10**: Suppressed (same hash, within cooldown)
- **Turn 11+**: Re-injected (attention decay — information is effectively lost)
- **Any turn with hash mismatch**: Immediately re-injected (new constraint added/removed)
- **Claude Code, constraints left out to fit its output limit**: shown on
  that session's next turn, and only they (`constraints_left_out` in the
  state file keeps one list per Claude Code session, for the 8 newest
  sessions; kiro-cli turns don't use it); the cooldown starts when all were
  shown. The dedup hash is taken over the whole constraint text, so a line
  cut for Claude Code is no change for a kiro-cli turn. A constraint longer
  than 2,000 characters is cut, with a pointer to `ConstraintList`, and a
  steering rule longer than 4,001 characters, with a pointer to
  `ResourceGet`; a line is cut only when the cut line is shorter.

### State File Safety

The sessions of one project share the state file (so do kiro-cli and
Claude Code for a role agent), and their prompt hooks can run at the same
time. The hook reads the file at its start; at its end it applies only this
turn's changes (the turn count, the cooldowns it started, the constraint
record) to what the file holds then, under the state folder's lock
(`neptune_memory.prompt_file.locked`, not held for the graph calls), and
saves it through a temp file and a rename. A cooldown or constraint record
the file holds from a newer turn (one that ran while this hook waited on the
graph) is kept, and so is another hook's cooldown for a rule this turn left
out. The changes go only onto a file whose turn count is not lower than the
one this turn read: the turn count only grows while a file lives, because a
save keeps the higher one. A lower count at the end (a missing file reads as
turn 0) means the file was deleted on purpose meanwhile (by hand, to reset it), maybe
made again by a turn that started after the delete. This turn's changes are
then dropped, so a deleted file is not written back. A new file whose count
has reached the one this turn read takes the changes; their turn numbers
then fit that file. A turn that read no file makes one. Corrupt or
missing JSON, or a turn count that is not a whole number of 0 or more →
`_load_state` returns safe defaults `{"turn": 0, "last_fired": {}}`
(cooldowns reset, rules re-fire once); a cooldown or constraints turn of
the wrong type, or later than the turn count, reads as missing. mca-state.json has two
writers too, the prompt hook and the Stop (deployment design DD5); each
applies only its own change, under the same lock
(`steering.update_mca_state`).

## Bedrock Client Timeout

The `_get_bedrock()` client MUST use `Config(read_timeout=5, connect_timeout=2)`
to ensure the hook completes within its 15s budget even when Bedrock is slow.
This is a pre-existing gap (current client uses default 60s timeout) that
affects the hook regardless of steering.

## Output-Matched Rules

### Why

Rules above fire on the human's prompt. Some anti-patterns are only visible
in the agent's *output* — "this is a pre-existing flaky test" with no
evidence, "should work" with no verification. The stop hook sees the output
after the turn is delivered, so the correction is teed up for the **next**
turn. This is reflexive pattern matching with the rule's pre-written
action — not MCA (no critic, no worker, no generation).

### Mechanism

Same rules, same graph Resources, same threshold, same cooldown, same STEERING
block — a second trigger source.

    stop hook (turn N)                         start hook (turn N+1)
    run_output_steering(agent_dir, scope,      consume_output_steering(agent_dir)
                        agent_response)          read output-steering-pending.json
      gate: output_steering.enabled              (safe_read: O_NOFOLLOW, uid)
      match_steering_output(...)                 delete it (safe_delete)
        vector match + keyword boost             inject "- {rule}: {action}"
        threshold = STEERING_THRESHOLD           before prompt-matched rules
        per-rule cooldown = COOLDOWN_TURNS
        write pending file (safe_write)
        or delete a stale one

The pending file lives in `{cwd}/neptune-memory-state/{NEPTUNE_MEMORY_AGENT}/` (USI),
which both hooks compute identically. It is not keyed by session ID, so it
survives session-ID changes between turns; it does not survive a change of
cwd or agent name between the stop hook and the next start hook.

### Every Turn, Throttled by the Existing Cooldown

Matching runs on every turn, like prompt matching: one Titan embed (~200ms,
after the turn is delivered). The throttle is the designed one — a rule that
fired within `COOLDOWN_TURNS` (10) on this agent, from prompt or output, is
skipped. The stop hook reads `steering-state.json` read-only; output fires are
recorded in the pending file and committed to `last_fired` by the start hook
when it injects them (the start hook remains the state file's single owner).

The embedded text is the agent response truncated to the Titan V2 input
limit used for every other embedding — no separate output length.

### Configuration (config.yaml `output_steering:`)

| Key | Default | Meaning |
|-----|---------|---------|
| `enabled` | `false` (unpublished) | Opt in. Never written by `bin/setup`. |

No other knobs. The threshold is the prompt threshold (derived above). Agent
output is longer and noisier than a prompt, so it may need its own threshold;
that is to be measured, not guessed: run the rules against stored agent
responses from the labeled correction corpus and examine the distance
distribution, as was done for prompts. Until then, false positives are
reported via SteeringFeedback("noise").

### Telemetry

The stop hook emits `OutputSteering` (component `hooks`) whenever it runs
past the enabled gate, with properties `outcome`
(`no_match|fired|config_error|error|unavailable`; `unavailable` = the
stop hook skips telemetry on ImportError), `fired`, `rules`, `turn`,
`scope_id`. The start hook's `HookExecution` carries
`output_steering_injected`. Fire rate × `steering_signal` (SteeringFeedback
telemetry) gives fleet-level precision per rule.

### Example Rules

```python
SteeringRuleCreate(
    trigger="test is flaky, pre-existing failure, not in our CR, not ours, "
            "fails on mainline too, known intermittent",
    action="A claim that a failure is pre-existing needs evidence: show the "
           "same failure on mainline at the same commit. A flaky test is a bug.",
    scope_id="S-0000f007")

SteeringRuleCreate(
    trigger="should work, probably fine, looks correct, I believe this works",
    action="Claims without verification are hypotheses. Run the build/test "
           "before asserting success.",
    scope_id="S-0000f007")

SteeringRuleCreate(
    trigger="want me to wait, come back later, should I wait for the results",
    action="You cannot wake up later. If work is running, wait for it; the "
           "human can always interrupt.",
    scope_id="S-0000f007")
```

### Failure Modes

| Failure | Result |
|---------|--------|
| Feature disabled (default) | No embedding, no telemetry, no pending file |
| Rule fired within the cooldown | Skipped, like prompt matching |
| Invalid config.yaml | Fails closed; outcome `config_error`; the key is named in `~/.local/share/neptune-memory/hook-diagnostics.log` (not stderr) |
| Graph/embedding error | Logged; outcome `error`; MCA steps continue |
| Pending file is a symlink / foreign-owned | Refused, left in place, logged each turn until removed |
| Feature disabled after a file was written | The start hook deletes the file and injects nothing |
| config.yaml unreadable at the start hook | Nothing injected; the file is kept for the next turn; `HookExecution` `output_steering=config_error` |
| Pending file malformed | Discarded (deleted) so it cannot error every turn |
| False positive | Agent sees an irrelevant line; report via SteeringFeedback("noise") |

### Tests

`test/test_mca_output_steering.py` (production functions + the real start
hook as a subprocess) and `test/test_steering_hook_subprocess.py` "Output
steering: stop matches output, next start injects" (real stop → real start
against a Neptune container).

## Creating Rules

### SteeringRuleCreate MCP Tool

Thin wrapper over `ResourceCreate` that makes the intent explicit.

```
SteeringRuleCreate(
    trigger: str,      # REQUIRED — text that gets embedded (the match surface)
    action: str,       # REQUIRED — text injected when rule fires (1-3 sentences)
    scope_id: str,     # REQUIRED — scope where rule applies (walks up to ancestors)
    title: str         # OPTIONAL — human label (defaults to first 50 chars of trigger)
)
```

Returns: the created Resource (same response shape as ResourceCreate).

**Implementation:** calls `ResourceCreate(title=title, content_body=trigger,
description=action, tags=["steering"], scope_id=scope_id)`. No new types,
no new properties. The resource is editable via `ResourceUpdate` as usual.

### Examples

```python
# Near-synonyms in one rule:
SteeringRuleCreate(
    trigger="read the CR, look at the CR diff, check the code review",
    action="Use the code-review agent (via subagent) and its review tools. Do NOT curl.",
    scope_id="S-0000f007",
    title="Read CR"
)

# Dissimilar trigger → separate rule, same action:
SteeringRuleCreate(
    trigger="CR-<id>",
    action="Use the code-review agent (via subagent) to read code reviews...",
    scope_id="S-0000f007",
    title="Read CR (by ID pattern)"
)

# Agent self-creating after forgetting something:
SteeringRuleCreate(
    trigger="where is the engine code, monorepo layout, find the config",
    action="Read the monorepo's AGENTS.md for repo structure.",
    scope_id="S-0000f00d"
)
```

## Initial Rule Set (production graph, seed manually)

| # | Title | Trigger (content_body) | Action (description) |
|---|-------|------------------------|----------------------|
| 1 | Read CR | read the CR, look at the CR diff, check the code review | Use the code-review agent (via subagent) and its review tools. Do NOT curl. |
| 2 | Post on CR | post comments on code review, add review feedback | Use the code-review agent and its comment tool. |
| 3 | Internal website | read the wiki page, internal link | Use the agent that has the internal-site reader. Direct curl needs interactive auth. |
| 4 | CR creation | create a code review, push for review, submit the CR | Feature branch. cr pushes for you. Always --open. Report full CR URL. |
| 5 | Design review | review the design, multi-reviewer review | ProcedureRun. Requires scope_id, design_doc, reviewers. |
| 6 | Metal instance | run on metal, bare-metal benchmark, perf counters | Read the metal-instance runbook. Record in AGENTS.md. Stop not terminate. numactl --interleave=all. |
| 7 | Search graph first | how did we handle, have we done this before | GraphSearch first. Check decisions, procedures, prior work. |
| 8 | Don't run the login flow | authenticate, login expired | CANNOT run the login flow: it needs the user's security key. Ask the user. |
| 9 | Collaborative doc | collab doc, shared design doc | The doc-editor MCP tools (need a login). Ask the user to paste if unavailable. |
| 10 | TLA+ disk safety | model check, TLC, TLA+ spec | Follow the TLA+ disk-safety constraint. Estimate state space. Declare disk limit. Clean up states/. |
| 11 | Engine feature flags | feature flag, durability gate | Follow the feature-flag procedure. Config header → config utils → engine bool. |
| 12 | Tmux addressing | restart agent, send to window, tmux send | IF $TMUX_PANE: absolute pane IDs (%NN). Use scripts. Verify prompt. |
| 13 | Full paths + URLs | created file, created CR, updated CR | Full absolute paths. Full CR URL always. |
| 14 | Agent restart | restart, crashed, flaked, resume | tmux-window-remove + create --resume. Absolute %NN. Verify in 30s. |
| 15 | RHS shell idiom | run in pane, shell pane, split window | IF $TMUX_PANE: RHS Protocol. Absolute, verify, single-line, poll. |
| 16 | Work (light) | quick fix, small change, spike | Spike scope, implement, review, ship. No full A&RD. |
| 17 | Work (full) | implement feature, major change, new module | Full Trident A&RD workflow. ProcedureRun for each phase. |

## Constants Summary

| Constant | Value | Where | Purpose |
|----------|-------|-------|---------|
| STEERING_THRESHOLD | 1.2 | steering.py | Max L2 distance to fire |
| COOLDOWN_TURNS | 10 | steering.py | Turns before re-injection (both steering and constraints) |
| KEYWORD_BOOST | 0.1 | steering.py | L2 reduction per keyword hit |
| MAX_BOOST | 0.3 | steering.py | Cap on keyword reduction |
| Bedrock read_timeout | 5s | graph.py | Fail gently on slow embed |
| Bedrock connect_timeout | 2s | graph.py | Fail fast on network issue |

## Latency & Token Budget

- Embed prompt: ~200ms (Bedrock Titan V2, 5s cap)
- Vector search + keyword re-rank: ~100ms
- Total: ~300-500ms typical, 5s worst case (Bedrock slow)
- Graceful failure: log + continue if timeout
- All eligible rules fire (no count cap) — dedup cooldown is the throttle
- Each rule: ~50-200 tokens; typical turn injects 1-3 rules
- Turn-based cooldown prevents redundant injection

## Telemetry

### Questions the telemetry answers

1. **Do steering rules fire?** The audit log records every hook invocation
   with `event: match` or `event: miss`. A fleet-wide grep for `"event":"match"`
   answers "is the feature working at all?"
2. **Which rules fire and how often?** Each `match` entry includes
   `rules[{id, score, title}]` — enables per-rule fire frequency analysis.
3. **What's the latency?** `elapsed_ms` on every entry. Alerts on degradation.
4. **Are rules being suppressed by cooldown?** `cooldown_skips` counts rules
   that matched but were suppressed. High cooldown_skips with low fired
   indicates the cooldown is too aggressive.
5. **Is scope isolation working?** `scope` field on every entry. Rules
   should only fire for their intended scope.
6. **Is the engine failing silently?** `event: error` with sanitized error
   message. Zero errors = healthy; errors = graph connectivity or embedding
   issues.

### Questions NOT yet answered (known gaps)

7. **Do agents follow the steering guidance?** Behavioral compliance requires
   correlating the steering injection with the agent's subsequent actions
   (stop hook episode). Not implemented — needs stop-hook correlation.
8. **Which rules are stale / never fire?** Requires a periodic audit query
   against the graph: compare all rules in scope vs rules that appear in
   the audit log. Not automated.
9. **Do agents create steering rules?** Trackable via episode provenance
   (episodes that called SteeringRuleCreate), but no dashboard.

### Audit log format

File: `~/.local/share/neptune-memory/steering-audit.jsonl`
One JSON line per hook invocation, plus a `fit` line when lines were left
out. Five event types:

- **match**: `{ts, turn, event, scope, elapsed_ms, candidates,
  cooldown_skips, fired, rules[{id, score, title}]}`
- **miss**: `{ts, turn, event, scope, elapsed_ms, candidates,
  cooldown_skips, fired}` (fired is always 0)
- **error**: `{ts, turn, event, scope, elapsed_ms, error}`
  (error field sanitized — endpoint URLs replaced with `<endpoint>`)
- **parse_error**: `{ts, turn, event, scope, elapsed_ms, error}`, when the
  steering result is not valid JSON (no lines are built from it, and the
  cooldowns of the turn are undone)
- **fit** (Claude Code only): `{ts, turn, event, scope, shown, left_out}`.
  Claude Code passes at most 10,000 characters (UTF-16 units) of hook
  output on whole, so the hook prints the lines that fit and records only
  those as shown: `shown` is the number of steering lines printed,
  `left_out` the ids of the rules, constraints and MCA reflections that
  were not (`note` for a line without an id). Constraints left out come
  again on that session's next turn, MCA reflections on the next turn; a
  rule left out gets
  no cooldown, so it can fire again. The graph write for the constraints
  shown (`injectionCount`) comes before the print, and the local records after
  it, the MCA record last: Claude Code drops the output of a hook it stops at
  its time limit.

### Human-visible output

stderr: `Hook: steering fired (N rules, Xms)` — visible inline in
kiro-cli chat thread for immediate human observability.

## Security Hardening

All file operations in the hook use symlink-safe patterns:

- **Writes**: the audit log with `O_NOFOLLOW | O_CREAT` at `0o600`. The saved
  prompt (`last-prompt-<session id>.json`, `neptune_memory/prompt_file.py`)
  through a `0o600` temp file and `os.replace`, under an flock on the state
  folder that the stop hook also takes. `_save_state` uses atomic tmpfile +
  `os.replace` with pre-replace symlink check.
- **Directories**: `makedirs(mode=0o700)` wrapped in `try/except`.
- **Error messages**: endpoint URLs sanitized via regex before writing to audit log.

## Implementation Surface

1. `neptune_memory/steering.py` (~175 lines): embed, search, re-rank, dedup, format, stats
2. ~170 lines in `userPromptSubmit` hook (state lifecycle, steering call, telemetry,
   constraint dedup, MCACritique, security hardening)
3. State file: `steering-state.json` (plain JSON, in the state folder with
   the saved prompt, `neptune-memory-state/{agent}/`). A redeploy does not
   touch it, so the turn count and the cooldowns go on after a setup run;
   delete the file to start them again.
4. Audit log: `~/.local/share/neptune-memory/steering-audit.jsonl`
5. Bedrock timeout: `Config(read_timeout=5, connect_timeout=2)` in `_get_bedrock()`
6. 26 steering rules in production graph (scoped to S-0000f007 and children)

No new MCP tool (SteeringRuleCreate added in v2.18.0). No new node type. No schema changes.

## Deployment

The hook and module are deployed via `bin/setup` to
`<target>/neptune-memory/hooks/userPromptSubmit`; for the global install
(`--target $HOME`) that is `~/neptune-memory/hooks/userPromptSubmit`. All agent configs
(`~/.kiro/agents/NeptuneMemory*.json`) reference this path — every
agent on the host shares the same hook file.

kiro-cli reads the hook file fresh on every prompt submission. An
update to `~/neptune-memory/hooks/userPromptSubmit` takes effect on
every agent's next turn — no restart required.

The `neptune_memory/steering.py` module is imported by the hook at
runtime from the deployed package at `~/neptune-memory/neptune_memory/`.

Deployment paths:
- Hook: `~/neptune-memory/hooks/userPromptSubmit` (global, all agents)
- Module: `~/neptune-memory/neptune_memory/steering.py` (global)
- State: `{NEPTUNE_MEMORY_PROJECT_DIR or cwd}/neptune-memory-state/{agent}/steering-state.json`
  (per agent per workspace; `{agent}` is `claude-code` for Claude Code)
- Audit: `~/.local/share/neptune-memory/steering-audit.jsonl` (global, all agents append)

## Relationship to Other Systems

```
                    ┌─────────────────┐
User prompt ──────►│ Self-Steering    │──► situational guidance
(userPromptSubmit)  │ (this system)    │    (vector+keyword, turn-deduped)
                    └─────────────────┘

                    ┌─────────────────┐
Agent response ───►│ Adaptive Steering│──► corrections for next turn
(stop hook)         │ (existing design)│    (anti-pattern detection)
                    └─────────────────┘

Always-loaded ────► .kiro/steering/     ──► universal invariants
(kiro-cli)          CRITICAL-THINKING.md     (branch discipline, etc.)
```
