# NeptuneMemory Deployment Targets

## Supported Targets

| Target | Hook Format | MCP Config | Launch |
|--------|-------------|------------|--------|
| kiro-cli | `assistant_response` (V2; V3 sends no answer field) | `.kiro/agents/*.json` | `kiro-cli chat --agent NeptuneMemory --trust-all-tools` |
| Claude Code | `last_assistant_message` | `.claude/agents/*.md` + MCP (user scope or `.mcp.json`) | `claude --agent NeptuneMemory` |

## Hook Compatibility

The stop hook (`hooks/stop`) supports both formats:
```python
assistant_response = hook_input.get("assistant_response") or hook_input.get("last_assistant_message", "")
```

### kiro-cli hook input (Stop)
```json
{"hook_event_name": "stop", "cwd": "/path", "assistant_response": "..."}
```

### Claude Code hook input (Stop)
```json
{"hook_event_name": "Stop", "cwd": "/path", "last_assistant_message": "...",
 "session_id": "uuid", "transcript_path": "/path/to/session.jsonl",
 "permission_mode": "bypassPermissions", "stop_hook_active": false}
```

## Claude Code Deployment Requirements

Claude Code 2.1.119 or later. Versions before 2.1.116 don't run an agent's
frontmatter hooks under `claude --agent`, and 2.1.119 is the first version whose
changelog shows the `PostToolUseFailure` event that the agent's hooks use.
Setup was checked on releases 2.1.287 to 2.1.308 only, and it does not check
the version.

### Automated setup

Install with the control center (README, "Install"). It registers the
NeptuneMemory MCP server at user scope and adds its hooks to Claude Code's
user settings, so every `claude` session gets memory in a bound directory:

```bash
bin/neptune-memory setup --graph-id <graph-id>
```

### Legacy per-folder setup

`bin/setup` provisions Claude Code the same way it does kiro-cli. Scope
follows `--target`:

```bash
# Global (available in every project): user-scope MCP + user-level agents
NEPTUNE_GRAPH_ID=<graph-id> uv run python bin/setup --target-type claude --target "$HOME"

# Project-scoped (only inside <project>, and it wins there over a global one):
NEPTUNE_GRAPH_ID=<graph-id> uv run python bin/setup --target-type claude --target /path/to/project

# kiro-cli (with the Slack bridge, if it is set up) and Claude Code, in one run:
NEPTUNE_GRAPH_ID=<graph-id> uv run python bin/setup --target-type kiro --target-type claude --target "$HOME"
```

`--target-type` names one platform; give it once per platform. With none,
setup configures kiro-cli only. Each platform is its own name, so adding one
(for example Codex) adds a name, not a combined value.

The Claude Code files are rendered from the kiro install, so every target type
runs it: `--target-type claude` also writes the kiro agent configs, deploys the
isolated package copy to `<target>/neptune-memory`, and sets up the shared
infrastructure, including the worker supervisor. The supervisor runs kiro-cli
workers, so `Submit` and `ProcedureRun` need kiro-cli; setup warns when it is
missing (pass `--no-supervisor` to skip it). A run without `--target-type
kiro` never turns on the kiro Slack bridge; add `--target-type kiro` for that
(it turns the bridge on when `~/.neptune-memory/slack-bridge/.env` exists, or
with `--slack-bridge`).

**Workers.** The Claude Code target is for interactive sessions. Tasks from
`Submit` and `ProcedureRun` run on the workers the supervisor starts, as for
kiro-cli: `bin/worker-loop` runs `kiro-cli chat --no-interactive` for a task
with no named worker, or `bin/strands-worker` when `supervisor.worker_command`
is `strands`. A named worker gets its task in a kiro-cli tmux pane: a parked
one gets a new kiro-cli pane, and a live one must show the kiro-cli prompt
(`bin/tmux/tmux-dispatch-task`). So a Claude Code user who submits tasks needs
kiro-cli, or the Strands worker, on the host. There is no Claude Code worker;
the place for one is the `worker_command` choice in `bin/worker-loop`, next to
`kiro` and `strands`.

Then setup registers the `neptune-memory` MCP server with Claude Code and writes
the `NeptuneMemory` agent to `<target>/.claude/agents/NeptuneMemory.md`, or to
the user-level agents folder for a global install (`$CLAUDE_CONFIG_DIR/agents`,
else `~/.claude/agents`), so it appears in Claude Code's agent picker. A global
install is recognised by the real path, so a home folder reached through a
symlink counts. Launch with:

```bash
claude --agent NeptuneMemory
```

Scope precedence: Claude Code resolves a project-scoped `neptune-memory` (from
`<project>/.mcp.json` + `<project>/.claude/agents`) ahead of the user-scope one when
you run `claude` inside that project; elsewhere the global (user-scope) one applies.
Interactive `claude` asks once to approve a project `.mcp.json` server;
`claude -p` loads it without asking. A user-scope server starts in every Claude
Code session, including plain `claude` sessions.

The MCP server and the Stop hook need the session file,
`neptune-memory-state/session-id`, in the folder Claude Code runs in. Setup
writes it in `<target>` only (the tmux launchers write it in the folders they
launch in). In a folder without it, the server exits at startup with "run
bin/setup", and the Stop hook saves no episode. kiro-cli works the same way.
So a user-scope install works only in `<target>` and in the folders a
launcher started an agent in. To use it in another folder, give that folder
its session file without a deploy. Run this in the NeptuneMemory checkout
(setup needs Python 3.10 or later; `python3` on `PATH` can be older):

```bash
uv run python bin/setup --session-only --target /path/to/folder
```

In Claude Code, the Stop hook's message in such a folder gives the command
to run: the Python setup ran with, the install's own `bin/setup` and the
folder, each shell-quoted.

`--session-only` takes the same id a full run would: the folder's
`workspace.json` entry's id, else the folder's own file, else a new one. As a
full run does, it first gives every `workspace.json` entry without a session
id one, and it adds `neptune-memory-state/` to the global git ignore file. It
deploys nothing into the folder, leaves the folder's `.kiro/agents` configs
alone and needs no graph id. It exits 1 when the folder has no session file
the hooks and the MCP server accept afterwards. Restart the agent in that
folder afterwards: the MCP server reads the file when it starts.

Agents that run in one folder share its session. The Stop of each agent
takes all tool calls logged for that session, so one agent's episode can
hold another agent's tool calls.

Setup exits non-zero when the Claude Code part is incomplete: the `claude` CLI
is missing or `claude mcp add-json` fails (setup prints the command to run by
hand), or the main kiro agent config (`NeptuneMemory.json`) can't be read.
`bin/setup --check --target-type claude` checks the agent file, its
hook scripts, the `.mcp.json` entry of a project install, and the
status and scope `claude mcp get` reports.

### What setup does (manual equivalent)

The examples below use `us-east-1`. For a graph in another region, set
`NEPTUNE_GRAPH_REGION` to the graph's region (it wins over
`AWS_DEFAULT_REGION`; `AWS_REGION` is not read).

**MCP server** (user scope shown; a specific `--target` writes `<project>/.mcp.json`
via `--scope project` instead):
```bash
claude mcp add-json --scope user neptune-memory \
  '{"command":"<venv>/bin/python3","args":["<target>/neptune-memory/bin/mcp-server"],"env":{
    "NEPTUNE_GRAPH_ID":"<graph-id>",
    "AWS_DEFAULT_REGION":"us-east-1",
    "NEPTUNE_GRAPH_REGION":"us-east-1",
    "AWS_PROFILE":"<profile>",
    "AWS_EC2_METADATA_DISABLED":"true",
    "NEPTUNE_MEMORY_AGENT_NAME":"claude-code"}}'
```
(`AWS_EC2_METADATA_DISABLED` comes with a profile setup was given; see below.)
The env **bakes** the graph id, the region and the AWS profile, so the server
uses the graph, region and profile setup ran with; without them it would get
the launching shell's environment plus the `env` from Claude Code's settings
files. The region goes in both `NEPTUNE_GRAPH_REGION`, which NeptuneMemory's
AWS clients read first, and `AWS_DEFAULT_REGION`, so a `NEPTUNE_GRAPH_REGION`
the launching shell exports for another graph cannot outrank it; the clients
never read `AWS_REGION`, so an `AWS_REGION` set for Bedrock does not move the
server. The region is baked
when setup was given one (`--region`, or `NEPTUNE_GRAPH_REGION` or
`AWS_DEFAULT_REGION` in its environment), else the one the kiro config keeps
for this graph from an earlier run: with neither, the server and the hooks
use `NEPTUNE_GRAPH_REGION`, then `AWS_DEFAULT_REGION`, where Claude Code runs,
else `us-east-1`. The kiro config bakes the graph id too, the profile when one
is set, and the region as `NEPTUNE_GRAPH_REGION`. After an upgrade or a change of graph, rerun
setup with `--target-type claude`: a kiro-only run deploys the new hook
scripts but leaves the Claude Code files as they were, with the old hook
commands and graph.

The profile is `NEPTUNE_MEMORY_AWS_PROFILE`, else `AWS_PROFILE`, from the shell
that runs setup, baked as `AWS_PROFILE`, with `AWS_EC2_METADATA_DISABLED=true`
in the MCP env (as for kiro-cli: a profile the server cannot read fails instead
of using the instance role). With neither set, setup bakes `default`
if that profile exists (so a profile in Claude Code's settings `env` doesn't
reach the server), and otherwise none: the server and hooks then use the
launching shell's credentials (for example an instance role) or an
`AWS_PROFILE` in Claude Code's settings `env`. Two things in the launching
shell still win over the baked profile: `NEPTUNE_MEMORY_AWS_PROFILE` (the
server passes it to boto3 by name), and without it, AWS access keys in the
environment (boto3 prefers them to a profile set by `AWS_PROFILE`).
`NEPTUNE_MEMORY_EPISODE_STORAGE` is not
baked: the server and the hooks read it from the launching shell and use
`local` (episodes stay on this machine) when it is unset.

**Agent definition** — `<target>/.claude/agents/NeptuneMemory.md`. The
frontmatter carries the hooks; each hook command bakes the same graph id,
profile, region and agent name as the MCP env, sets
`NEPTUNE_MEMORY_AGENT=claude-code` and `NEPTUNE_MEMORY_CLIENT=claude-code` (the
hooks tell Claude Code by it: kiro-cli V3 sends the same event names), and passes the project root as
`NEPTUNE_MEMORY_PROJECT_DIR` (from `CLAUDE_PROJECT_DIR`): Claude Code's hook
input `cwd` follows a `cd` the agent runs. The hooks keep the turn's state in
`<project>/neptune-memory-state/claude-code/`: the saved prompt
(`last-prompt-<session id>.json`), `chain-head-episode`, `steering-state.json`
and `mca-state.json`. kiro-cli keeps its own in
`neptune-memory-state/default/`. The NeptuneMemory session belongs to the project folder,
not to the agent: every agent there reads
`<project>/neptune-memory-state/session-id`, which only `bin/setup` and the
launchers write. So Claude Code and kiro-cli in one project folder write their
episodes to one session. The body is setup's NeptuneMemory instructions, which are
graph-agnostic, followed by the steering and the always-on skill. Setup
rewrites the file on every run; a file kept as a symlink stays one (the file
it points to is written).

The files hold machine-specific values: absolute paths, the graph id and the
profile. Don't commit them; in a git project, add `.mcp.json`,
`.claude/agents/NeptuneMemory*.md`, `.claude/skills/neptune-memory-*` and
`.claude/skills/agent-fleet-management` to `.gitignore`. The hooks of both
targets keep their state, which holds prompt text, in a
`neptune-memory-state/` folder in each project folder they run in; setup adds
`neptune-memory-state/` to the global git excludes file.

### Rendered from the kiro-cli agent

`bin/setup` translates what the kiro install wrote under `<target>/.kiro/` this
run:

| kiro-cli (written by `install()`) | Claude Code (written by `install_claude()`) |
|---|---|
| NeptuneMemory hooks in `.kiro/agents/NeptuneMemory.json`: prompt save + context injection, episode capture, token tracking, tooltrap | `hooks:` in the frontmatter of `.claude/agents/NeptuneMemory.md` (`UserPromptSubmit`, `Stop`, `PreToolUse`, `PostToolUse`, and `PostToolUseFailure` with the `PostToolUse` hooks: Claude Code runs `PostToolUse` only for a tool call that succeeds) |
| Role subagents `.kiro/agents/NeptuneMemory<Role>.json` (scoped tools, prompt, and the main agent's `resources`) | None: the roles are for kiro-cli only. Setup deletes the `.claude/agents/NeptuneMemory<Role>.md` files an earlier setup wrote (before 2.52.2), only in the target it installs to: files a `--target "$HOME"` install wrote go at the next `--target "$HOME"` run |
| Steering `.kiro/steering/neptune-memory/*.md`, loaded every turn | Inlined in the body of the agent |
| Always-on skill `neptune-memory-architecture` (`EAGER_SKILLS`), a `resources` entry of every kiro NeptuneMemory agent | Inlined in the body of the agent. Claude Code's `skills:` frontmatter field is not used: `claude --agent NeptuneMemory` does not apply it |
| Skills `.kiro/steering/neptune-memory/skills/*/SKILL.md` | `.claude/skills/<name>/` (the user-level skills folder for a global install) |
| `--global-agents`: `~/.kiro/skills/`, `~/.kiro/steering/neptune-memory/` | Also `rules/neptune-memory/` and `skills/` in `$CLAUDE_CONFIG_DIR` (else `~/.claude`). Every Claude Code session loads those rules; the agent body then names them instead of inlining them. `skills/` gets the skills `~/.kiro/skills` gets |
| `NEPTUNE_MEMORY_AGENT_NAME` from the setup shell, else the `kiro-cli` default | `claude-code` in the MCP server env and in each hook command, unless `NEPTUNE_MEMORY_AGENT_NAME` is set for setup. It is the `caller` in audit entries and the creator on graph writes |
| `NEPTUNE_MEMORY_AGENT` unset: the hooks' state folder is `neptune-memory-state/default/`; a role sets its name | `claude-code` in each hook command (not in the MCP env), so the state folder is `neptune-memory-state/claude-code/`. The session file, `neptune-memory-state/session-id`, is one per project folder for both |

`KIRO_TO_CLAUDE_EVENTS` in `bin/setup` maps kiro hook events to Claude Code
hook events. When mainline adds a kiro hook event that is not in it, setup warns
and `test/test_claude_parity.py` fails. The hook scripts read Claude Code's input
themselves: `hooks/track-tokens.py` and `hooks/tooltrap.py` map its PascalCase
event names, and `hooks/stop` reads `last_assistant_message`. Steering and
skills that an earlier setup left in the kiro tree are not carried over.

Frontmatter hooks run only while that agent is active, so plain `claude`
sessions get none of them. They capture the turn only for the session agent
(`claude --agent NeptuneMemory`): a subagent's turn ends with `SubagentStop`,
which the episode hook skips, so a subagent records notable exchanges with
`EpisodeCreate` itself. A message sent while a turn runs is added to that
turn's saved prompt, and the prompt of a turn that ended without a Stop hook
(an interrupt) goes into the next episode together with the next prompt. A
message typed while a turn's last answer is still streaming goes into that
turn's episode; when Claude Code then runs it as a turn of its own, that
turn's episode gets the placeholder prompt. The notice of a finished background task, which
Claude Code passes to the prompt hook too, is not saved as a prompt. A turn with
no saved prompt (Claude Code started it, for example to answer such a notice)
still gets an episode, with a placeholder prompt and an abstract taken from the
answer; a turn whose last message had no text gets one with a placeholder
answer. When a turn's episode was not saved, the Stop hook prints a JSON
`systemMessage`, which Claude Code shows the user as a warning:
`NeptuneMemory: this turn's episode was not saved: <reason>`, or in `both` mode
`NeptuneMemory: the graph copy of this turn's episode was not saved: <reason>;
the local copy was written`. When the episode was saved but the graph copy of
the turn's tool calls was not, it prints `NeptuneMemory: the graph copy of
this turn's tool calls was not saved: <reason>`.

Scope: as on kiro-cli, the hooks take the agent's scope from
`NEPTUNE_MEMORY_SCOPE_ID`, else from `<project>/neptune-memory-state/scope-id`,
where `<project>` is the folder Claude Code started in (`CLAUDE_PROJECT_DIR`),
also after the agent runs `cd`. Setup writes neither. For a window in a tmux
workspace, `nm-run-state scope-id` writes the file from the window's
`workspace.json` entry (see the `agent-fleet-management` skill). In another
project, write one line that names the scope, for example `scope/S-0000f003`,
to that file. The folder and the file must be yours and not writable by
others, and the file must not be committed to git, or the hooks and the
MCP server ignore them. With no scope, the Stop hook files the
graph copy of the episode (in `graph` and `both` mode) under the graph
session's scope, if the session has one; the local copy then has no scope.

Trust: Claude Code runs the hooks of a user-level agent with no trust step, but
(from Claude Code 2.1.218) a project agent's hooks only in a folder it trusts,
keyed by the git repository root (for a git worktree, the main checkout's
root or the bare repository folder), or the folder itself outside a
repository. Trusting a parent folder does not
count, and `claude -p` cannot show the trust prompt, so in a folder that was
never trusted the hooks are skipped, with a note only in Claude Code's debug
log. Start `claude` in the project once and accept the prompt; if no prompt
appears, set `projects["<path>"].hasTrustDialogAccepted` to `true` in
`~/.claude.json` (`$CLAUDE_CONFIG_DIR/.claude.json` when that is set). Setup
warns when the target is not trusted yet.

Known differences:

- The agent body replaces Claude Code's default system prompt for a
  `claude --agent NeptuneMemory` session. kiro-cli adds the steering to its own
  prompt instead (the kiro agent has no `prompt` of its own).
- Not carried over: the kiro agent's other MCP servers (any an edition
  adds) and its `allowedTools`. Claude Code asks for tool permission instead;
  pre-approve with `permissions.allow` or `--allowedTools`.
- On Linux and macOS, Claude Code leaves `Glob` and `Grep` out for an agent
  that also has `Bash` (it searches through `Bash`), and `WebSearch` is not
  available on Amazon Bedrock.
- Claude Code passes at most 10,000 characters (UTF-16 code units) of a hook's
  output on whole; a longer one goes to a file, and Claude sees a
  2,000-character preview. So the context injection goes through its lines in
  order and keeps each one that still fits, with a note when lines were left
  out. A steering rule left out fires again at its next match, constraints left
  out come on that session's next turn, and an MCA reflection left out is
  offered again. A constraint longer than 2,000 characters is cut, with a
  pointer to `ConstraintList`, and a steering rule longer than 4,001 characters
  (the most an MCA reflection can be), with a pointer to `ResourceGet`; a line
  is cut only when the cut line is shorter. kiro-cli's limit is the hook's
  `max_output_size` (20,000).

### Upgrading from the manual setup

Versions before 2.44 described a manual Claude Code setup: the MCP server in
`.mcp.json`, and the `UserPromptSubmit` and `Stop` hooks in
`.claude/settings.json` through wrapper scripts. After `bin/setup
--target-type claude`, remove those hooks (and the wrapper scripts): settings
hooks run in every session, so with the agent's own hooks both would run on
each of its turns. A project install replaces the `neptune-memory` entry in
the project's `.mcp.json`; a global install registers the server in the user
scope, so remove the old project entry by hand
(`claude mcp remove neptune-memory -s project`).

### Removing the Claude Code target

Setup has no uninstall. By hand:

```bash
claude mcp remove neptune-memory -s user        # global install
(cd <project> && claude mcp remove neptune-memory -s project)   # project install
rm <claude-dir>/agents/NeptuneMemory*.md
rm -r <claude-dir>/skills/neptune-memory-* <claude-dir>/skills/agent-fleet-management
rm -r <claude-home>/rules/neptune-memory        # written by --global-agents
```

`<claude-home>` is `$CLAUDE_CONFIG_DIR`, else `~/.claude`. `<claude-dir>` is
`<project>/.claude`, or `<claude-home>` for a global install. A project install
with `--global-agents` also writes the skills to `<claude-home>/skills`; remove
them there too. Remove the rules folder only when no Claude Code install of
NeptuneMemory uses `--global-agents` any more. The kiro files and
`<target>/neptune-memory` are shared with the kiro target. The hooks' state is in
`neptune-memory-state/claude-code/` in each project folder Claude Code ran them
in; it holds prompt text, so remove those folders too. Keep
`neptune-memory-state/session-id`: kiro-cli uses it too. The audit log, episodes and tool
events under `~/.local/share/neptune-memory/` are shared with kiro-cli and stay.

Remove the target this way before going back to a NeptuneMemory version
without it: an older setup leaves the Claude Code files in place, and the older
hooks they would then run do not handle Claude Code's input (its event names,
`SubagentStop`, the project folder).

### Project Instructions (`CLAUDE.md`)
Optional. Equivalent to kiro-cli steering — place project-specific guidance in
`CLAUDE.md` at the project root.

## Running Tests

```bash
# Against the local test engine, as in the project's CI (both targets):
NEPTUNE_GRAPH_ID=local \
NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:9878 \
AWS_DEFAULT_REGION=us-east-1 \
NEPTUNE_MEMORY_S3_BUCKET=neptune-memory-local \
  python3 test/test_all.py
# Requests to the local test engine are still SigV4-signed, so some AWS
# credentials must be set, but any values work: no STS check is needed.

# Individual target tests:
python3 test/test_080_hooks_kiro_cli.py     # kiro-cli hooks
python3 test/test_081_hooks_claude_code.py  # Claude Code hooks
uv run --extra dev python -m pytest test/test_claude_parity.py  # setup's Claude Code target, no graph
NEPTUNE_GRAPH_ID=<graph-id> python3 test/test_112_integration_claude_code.py
```

`test_all.py` runs `test_112_integration_claude_code.py`, and stops when
`claude` is not on PATH (`NM_SKIP_CLAUDE_CODE=1` skips the test instead). In
the project's CI it runs in its own shard, only with credentials that may
call Bedrock, and is reported as skipped where those credentials or Claude
Code are missing. There it installs the public Claude Code release, signature-checked, at least
`claude_min_age_days` (default 3) old (when none of the last 40 patch
releases in its minor is that old, as right after a new minor, the newest
one that old at or below the release the `stable` channel names). It calls
Amazon Bedrock (us-west-2 by default; CI pins Claude Haiku 4.5) with the
shell's AWS credentials, through a Claude Code config folder of its own.
It runs `claude` locked down: `--disallowedTools` turns off every built-in
tool (Bash, file, web and agent tools), and `--permission-mode dontAsk` denies
every call not in `--allowedTools` (only `IBISCreateIssue`, in one of the two
turns). The test fails when Claude Code offers the model any tool outside the
NeptuneMemory MCP server. In the gate the shard runs on a network of its own
when the CI config names one (`claude_subnets` with `claude_security_groups`,
and no public IP unless `claude_assign_public_ip`), else on the shared one.
Those keys go in the CI config only after this version is deployed, and come
out first on a rollback: an older gate rejects config keys it does not know.
Its audit log, episodes and tool events go to temp folders, and it runs with
no `TMUX` or `TMUX_PANE` and a `TMUX_TMPDIR` of its own, so its hooks do not
reach your tmux server. But it runs with your HOME: setup adds its defaults to `~/.neptune-memory/config.yaml`, the
hooks write `graph-health.json`, `steering-audit.jsonl` and telemetry under
HOME, and when no episode-index daemon answers on your socket, setup starts
one, which keeps running.

## Key Differences

| Aspect | kiro-cli | Claude Code |
|--------|----------|-------------|
| Hook and MCP env | MCP server: its config `env` only; hooks: the launching shell's env | Both get the launching shell's env plus Claude Code's settings `env`; setup bakes graph, profile and a given region into the MCP env and each hook command |
| Hook event names | camelCase (V2); PascalCase (V3) | PascalCase |
| Response field | `assistant_response` (V2); none in V3, the Stop reads the session log | `last_assistant_message` |
| Config location | `.kiro/agents/` | `.claude/agents/` + MCP (user scope or `.mcp.json`) |
| Trust model | `--trust-all-tools` | Folder trust for project agents' hooks, then permission prompts, `permissions.allow` or `--allowedTools` |
| Project dir | CWD-based | `CLAUDE_PROJECT_DIR` (the session's project root) |
| Subagents | `subagent` tool + `.kiro/agents/NeptuneMemory<Role>.json` | `Agent` tool; setup writes no NeptuneMemory role subagents |
| Async workers (`Submit`, `ProcedureRun`) | kiro-cli (or the Strands worker); named workers in kiro-cli panes | None of its own: the same kiro-cli or Strands workers run the tasks |
