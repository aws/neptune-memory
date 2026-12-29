# NeptuneMemory

Persistent context graph memory for AI agents, backed by
[Amazon Neptune Analytics](https://docs.aws.amazon.com/neptune-analytics/latest/userguide/what-is-neptune-analytics.html).

Most AI agents lose everything between sessions — they repeat
mistakes, lose decisions, and can't share knowledge across a team.
NeptuneMemory gives agents long-term memory that persists across
sessions, teams, and projects.

- **Episodic memory** — what happened (conversations, tool calls, outcomes)
- **Decision context** — what was decided, why, and what happened next
- **Procedural memory** — reusable code, runbooks, SOPs — versioned and rated
- **Work management** — tasks, scopes, and focus across projects
- **Critical thinking** — tools that flag gaps in reasoning
- **Team collaboration** — shared graph with provenance, handoffs, and cross-session continuity

NeptuneMemory is an [MCP](https://modelcontextprotocol.io/) (Model
Context Protocol) server. Agents discover and call its tools through
the standard MCP interface. The information architecture is open and
extensible — agents can introduce new types, tag nodes with their own
classification schemes, and annotate any entity with critical reviews.

Questions, bug reports and feature requests: [GitHub issues](https://github.com/aws/neptune-memory/issues).

<!-- ---------------------------------------------------------------- -->

## Table of Contents

- [Getting Started](#getting-started)
  - [Install](#install)
  - [Legacy install: per-folder `bin/setup`](#legacy-install-per-folder-binsetup)
- [First Use](#first-use)
- [Features](#features)
  - [Web UI (Linked Data Browser)](#web-ui-linked-data-browser)
- [Architecture](#architecture)
- [Scenario: Two Engineers, Two Agents, One Project](#scenario-two-engineers-two-agents-one-project)
- [Safety](#safety)
- [Local Durability & Recovery](#local-durability--recovery)
- [Telemetry](#telemetry)
- [Testing](#testing)
- [Uninstall](#uninstall)
- [Host Integrations](#host-integrations)
- [kiro-cli Built-in Memory](#kiro-cli-built-in-memory)
- [Troubleshooting](#troubleshooting)
- [Documentation](#documentation)

<!-- ---------------------------------------------------------------- -->

## Getting Started

### Prerequisites

- git (the install runs from a clone; a GitHub ZIP or release tarball cannot
  be installed, see [Troubleshooting](docs/troubleshooting.md#install)).
- Python 3.10 to 3.13. Homebrew's default `python3` is 3.14 and does not work;
  Amazon Linux 2023's is 3.9. Install one that does and setup finds it:
  macOS `brew install python@3.12`, Amazon Linux 2023
  `sudo dnf install python3.12`, Debian/Ubuntu
  `sudo apt install python3.12 python3.12-venv`.
- An AWS account. The Neptune Analytics graph bills while it runs, about
  $0.48 an hour for the smallest size (see [docs/getting-a-graph.md](docs/getting-a-graph.md)).
- An Amazon Neptune Analytics graph, an S3 bucket and an S3 Vectors index
  ([docs/getting-a-graph.md](docs/getting-a-graph.md) creates them)
- An agent host that speaks MCP: kiro-cli or Claude Code (2.1.119 or
  later). The async worker supervisor runs its workers with kiro-cli.
- Amazon Bedrock model access, enabled in the graph's region, for the models
  NeptuneMemory calls:
  - the embedding model: Titan Text Embeddings V2
    (`amazon.titan-embed-text-v2:0`, the default) or Nova Embed
    (`amazon.nova-2-multimodal-embeddings-v1:0`, chosen with
    `NEPTUNE_MEMORY_EMBEDDING_MODEL`, see [Embedding Model Selection](#embedding-model-selection));
  - `amazon.nova-micro-v1:0`, which writes the short summaries of content
    over 4 KB (another model with `NEPTUNE_MEMORY_SUMMARY_MODEL`, or none
    with `NEPTUNE_MEMORY_SUMMARY_MODEL=off`);
  - for PDF resources only, the model `NEPTUNE_MEMORY_PDF_MODEL` names
    (default `anthropic.claude-sonnet-4-20250514`).
- AWS credentials (an IAM user or role) from the standard boto3 chain, with
  access to Neptune Analytics, Bedrock, S3 and S3 Vectors. The actions are
  listed in [docs/getting-a-graph.md](docs/getting-a-graph.md#permissions-iam).
- Optional, for the tmux multi-agent tooling (`bin/tmux/`): `tmux` and the
  util-linux `flock(1)` command, a runtime dependency of the tmux launch
  scripts. Stock macOS has no `flock`; install one (for example
  `brew install flock`).

> ℹ️ **Sandboxed agent runtimes**
>
> NeptuneMemory uses the standard boto3 credential chain. If your agent
> runtime hides `~/.aws`, have its credential broker write short-lived,
> least-privilege credentials to the session's
> `AWS_SHARED_CREDENTIALS_FILE` (or the standard `AWS_*` environment
> variables); NeptuneMemory picks them up with no extra configuration.

### Create a Graph

Follow [docs/getting-a-graph.md](docs/getting-a-graph.md). It creates the
graph (16 m-NCU, the smallest size, about $0.48 an hour while it runs), the S3
bucket and the S3 Vectors index; checks Bedrock model access; shows how to
stop paying without losing your memories; and removes everything when you are
done. Note the graph id it prints (for example `g-example010`).

The hosted-graph path (`bin/setup` against a Neptune Analytics graph in your
account) is not CI-tested: CI runs the graph tests against a local Neptune
Analytics engine only. See [Testing](#testing).

### Install

Install NeptuneMemory once per machine with the control center,
`neptune-memory`, from a clone of this repository. It needs the graph id from
[Create a Graph](#create-a-graph) (for example `g-example010`):

```bash
git clone https://github.com/aws/neptune-memory.git && cd neptune-memory
bin/neptune-memory setup --graph-id g-example010   # interactive; --yes accepts every default
```

If `neptune-memory` is not found afterwards, add `~/.local/bin` to your PATH
(setup says so) or run `<clone>/bin/neptune-memory`. Then turn memory on for
a project. A new graph has no scopes yet: start an agent and ask it to create
one (it calls `ScopeCreate`; `neptune-memory scope list` shows the result),
then bind the project directory to it:

```bash
cd ~/my-project && neptune-memory scope bind S-00008005
```

`setup` creates the clone's venv, puts `neptune-memory` in `~/.local/bin`,
checks and bootstraps the graph, binds kiro-cli and Claude Code (and binds
them again when you install one later), and installs a small background
daemon and the episode-index service (the local keyword index `GraphSearch`
combines with vector search). The episode-index service is a per-user
`systemd --user` unit (setup also runs `loginctl enable-linger`, so it keeps
running after logout) or a launchd agent; when that unit already runs another
clone's venv, setup leaves it and says so. Claude Code: a plain `claude` session gets the NeptuneMemory MCP
server and hooks. kiro-cli: every agent file in `~/.kiro/agents/` gets them;
if you have none, setup creates one named `neptune-memory`, so run
`kiro-cli chat --agent neptune-memory`. Memory is captured and injected only
in directories you bind with `scope bind` (or `setup --bind-cwd S-…`).
Then use `neptune-memory doctor`, `status`, `graph` (several graphs), `update` and
`uninstall --all`. KiroCrew binds itself (see
[Host Integrations](#host-integrations)).

Every bound agent runs the clone's code, so run setup from your main clone on
`main`: on another branch or in a linked worktree it asks first, or needs
`--yes`. At a terminal, `--yes` records that clone as accepted, so harness
sync and the daemon bind from it later too; without a terminal, `--yes` binds
for that run only. A `pip install` of the package installs no
`neptune-memory` command: the control center runs from the clone.

### Legacy install: per-folder `bin/setup`

Before the control center, NeptuneMemory was set up one project folder at a
time with `bin/setup`. It still works, and existing installs keep working, but
new installs should use the control center above. `bin/setup` writes a
`NeptuneMemory` agent, its role subagents, steering and skills, and a copy of
the code into each folder it sets up.

Install the package into a venv in the clone:

```bash fresh-install
python3 -m venv .venv && source .venv/bin/activate
pip install .
```

For the web UI (optional): `pip install ".[web]"`

The install puts these commands in the venv's `bin/`: `neptune-memory-mcp`
(the MCP server over stdio), `neptune-memory-capture`,
`neptune-memory-context`, `neptune-memory-episode-index` (the local search
daemon) and `neptune-memory-worker-supervisor`. They run under the venv's
Python, from any directory, so a host can start the server with the venv's
`neptune-memory-mcp` instead of a path into the clone. `bin/setup`
copies the clone into each project it sets up and runs that copy with the
Python that runs `bin/setup`, so run it with this venv active.

Check the install:

```bash fresh-install
NEPTUNE_GRAPH_ID=local python3 -c "import asyncio; from neptune_memory import server; print(len(asyncio.run(server.mcp.list_tools())), 'tools')"
```

With `NEPTUNE_GRAPH_ID=local` the server runs with no graph and no AWS
credentials: this check loads the installed server and lists its tools, which
shows that the install works. Storing memories needs a graph: see
[docs/getting-a-graph.md](docs/getting-a-graph.md).

Or with [uv](https://docs.astral.sh/uv/) for faster dependency resolution
(`pip install uv` to install):

```bash
uv sync                           # core deps only
uv sync --all-extras              # includes web UI (fastapi, uvicorn)
```

Then set up a project folder and launch:

```bash
# One-time setup (idempotent — safe to re-run)
NEPTUNE_GRAPH_ID=g-example010 python3 bin/setup

# Launch with kiro-cli
NEPTUNE_GRAPH_ID=g-example010 kiro-cli chat --agent NeptuneMemory

# Or set up and launch Claude Code
NEPTUNE_GRAPH_ID=g-example010 python3 bin/setup --target-type claude --target "$HOME"
claude --agent NeptuneMemory
```

Setup creates the agent config, registers hooks for automatic episodic
memory capture, bootstraps the graph schema (types, status vocabulary,
version tracking), creates the S3 bucket (`neptune-memory-{graph-id}`)
and S3Vectors index, and deploys the API guide as a steering skill.

It also starts two local background processes:

| Process | Purpose | Kept alive by |
|---|---|---|
| episode-index daemon | local BM25 index — the lexical half of `GraphSearch`'s hybrid ranking | a `systemd --user` unit (`neptune-memory-episode-index.service`, `Restart=always`, starts at boot) |
| worker supervisor | dispatches async `Submit`ted tasks to workers | Linux: a cron job `bin/setup` installs (1-min check). macOS: `bin/worker-install install` (a LaunchAgent), or the host that runs it |

On macOS there is no systemd; `bin/setup` installs a launchd LaunchAgent
instead (`~/Library/LaunchAgents/com.amazon.neptune-memory.episode-index.plist`,
`RunAtLoad`, restarted on crash, stderr in
`~/Library/Logs/neptune-memory/episode-index.log`). launchd has no
`StartLimitBurst`, so the daemon bounds itself: after 5 starts in 300s it
stays stopped with the reason in that log; fix the cause (usually a missing
dependency in the venv — re-run `pip install .`) and re-run
`bin/setup`, which clears the record and restarts the stopped agent. Inspect it with
`launchctl print gui/$(id -u)/com.amazon.neptune-memory.episode-index`; remove
it with `launchctl bootout gui/$(id -u)/com.amazon.neptune-memory.episode-index`.
`bin/setup` does not install a supervisor keepalive on macOS: run
`bin/worker-install install`, which installs a LaunchAgent (every 60s,
`--ensure-running`) in place of the cron line, or leave the supervisor to a
host that manages it (such as the KiroCrew app). Set
`NEPTUNE_MEMORY_NO_LAUNCHD=1` to skip both LaunchAgents.

Where neither systemd nor launchd is available (containers) the daemon falls
back to an unsupervised background process that will not survive a reboot —
re-run `bin/setup` to restart it. Set `NEPTUNE_MEMORY_NO_SYSTEMD=1` to force
that fallback. Useful commands:

```bash
systemctl --user status neptune-memory-episode-index          # is the lexical arm up?
journalctl --user-unit neptune-memory-episode-index -n 50     # why did it fail?
systemctl --user disable --now neptune-memory-episode-index
```

> Use `--user-unit`, not `--user -u`: on systemd 219 (Amazon Linux 2) `-u`
> filters system units and silently returns "No entries" for a user service.

The unit sends only stderr to the journal. Request logs go to stdout and are
discarded, because a `/search` query string contains your search text and the
journal is group-readable and not user-redactable.

The daemon rebuilds its index from the episode JSONL files on every start, so
restarting it is always safe. While it is down, `GraphSearch` still works but
silently loses its keyword arm — the `lexical` field in read telemetry reports
when that happened.

On Linux the supervisor is kept alive by a cron job installed by
`bin/setup`. The cron checks every minute and restarts the supervisor if
it has exited. On macOS the keepalive is the LaunchAgent that
`bin/worker-install install` adds (see above). Use
`bin/worker-install status` to verify, and `bin/worker-install uninstall`
to remove the keepalive if needed. `bin/worker-install` needs
`NEPTUNE_GRAPH_ID` set for every action.

**Claude Code** (2.1.119 or later; checked on 2.1.287 to 2.1.308). `--target-type claude` sets up
Claude Code from the same install: the `neptune-memory` MCP server, and the
`NeptuneMemory` agent with the same hooks as kiro-cli (episode capture, context
injection, token tracking, tooltrap), the steering and the skills. The eight
role subagents are for kiro-cli only. Setup renders the hooks, steering and
skills from the kiro-cli agent; the agent's instructions are setup's own. Setup runs the kiro
install for every target type, so a `claude` run writes the kiro agents too.
The hooks run only while that agent is active, so plain `claude` sessions get
none of them. `--target "$HOME"` installs for every project; a project path
installs for that project only, and Claude Code runs a project agent's hooks
only once the folder is trusted. Details:
[`docs/DEPLOYMENT_TARGETS.md`](docs/DEPLOYMENT_TARGETS.md) and
[`docs/harnesses.md`](docs/harnesses.md).

### What `bin/setup` changes on this host

This section is about the legacy per-folder install.
`<project>` is the `--target` directory (default: the current directory).
Re-running setup updates these in place.

| Where | What |
|---|---|
| `<project>/neptune-memory/` | a copy of the code, which the agents run (so editing the clone does not change running agents) |
| `<project>/neptune-memory-state/session-id` | the session file the MCP server needs to start in `<project>` |
| `<project>/.kiro/agents/NeptuneMemory*.json` | the `NeptuneMemory` agent and its role subagents, with the MCP server and the hooks |
| `<project>/.kiro/steering/neptune-memory/` | steering and skills |
| `~/.kiro/agents/`, `~/.kiro/skills/`, `~/.kiro/steering/neptune-memory/` | copies of the above, only with `--global-agents` |
| Claude Code files (`--target-type claude` only) | the agents in `<project>/.claude/agents/` (or the user folder for `--target "$HOME"`) and the `neptune-memory` MCP server in `<project>/.mcp.json` or Claude Code's user config |
| `~/.kiro/settings/cli.json` | kiro-cli's `memory.mode` set to `disabled`, only when you have not set it (see [kiro-cli Built-in Memory](#kiro-cli-built-in-memory)) |
| `~/.neptune-memory/config.yaml` | local settings; missing keys are added, existing values are kept |
| `~/.neptune-memory/procedures/` | the critical-thinking procedures |
| `~/.local/share/neptune-memory/` | local episodes, audit log and dispatch queue (your local memories) |
| your global git ignore file (`core.excludesfile`, else `~/.config/git/ignore`) | `neptune-memory-state/` and `neptune-memory/` added |
| Linux: `~/.config/systemd/user/neptune-memory-episode-index.service` | the episode-index daemon, as a `systemd --user` unit |
| macOS: `~/Library/LaunchAgents/com.amazon.neptune-memory.episode-index.plist` | the episode-index daemon, as a LaunchAgent |
| Linux: your crontab | a line marked `# neptune-memory-supervisor` that restarts the worker supervisor every minute |
| running processes | the episode-index daemon and the worker supervisor |

In your AWS account setup also bootstraps the graph's schema, creates the
S3 bucket and S3 Vectors index if they are missing, and creates the
`/neptune-memory/mcp-server` and `/neptune-memory/worker` CloudWatch log
groups if your credentials allow it. `NEPTUNE_MEMORY_NO_SYSTEMD=1`,
`NEPTUNE_MEMORY_NO_LAUNCHD=1` and `--no-supervisor` skip the daemon unit, the
LaunchAgents and the supervisor. [Uninstall](#uninstall) removes all of it.

### Environment Variables

| Variable | Required | Default | Description |
|---|---|---|---|
| `NEPTUNE_GRAPH_ID` | Yes | — | Neptune Analytics graph ID |
| `NEPTUNE_ANALYTICS_ENDPOINT_URL` | No | — | Override endpoint URL (local testing, private endpoints) |
| `NEPTUNE_GRAPH_REGION` | No | — | The graph's AWS region. Read first by the graph client and the Bedrock, S3 and S3 Vectors clients beside it (`graph.py`); `bin/setup --region` writes it into the agent configs' MCP env. The kiro hooks read it from the launching shell, as they read `NEPTUNE_GRAPH_ID`: export it there for a graph outside us-east-1 |
| `AWS_DEFAULT_REGION` | No | `us-east-1` | Fallback region when `NEPTUNE_GRAPH_REGION` is unset. The graph client does not read `AWS_REGION`. The older `bin/migrations` scripts (`framework.py`, `000`, `001`) read only this variable |
| `NEPTUNE_MEMORY_S3_BUCKET` | No | `neptune-memory-{graph-id}` | S3 bucket for content tiering |
| `NEPTUNE_MEMORY_EMBEDDING_MODEL` | No | `amazon.titan-embed-text-v2:0` | Bedrock embedding model for fresh graphs: `amazon.titan-embed-text-v2:0` or `amazon.nova-2-multimodal-embeddings-v1:0` |
| `NEPTUNE_MEMORY_PDF_MODEL` | No | `anthropic.claude-sonnet-4-20250514` | Bedrock model for PDF text extraction |
| `NEPTUNE_MEMORY_SUMMARY_MODEL` | No | `amazon.nova-micro-v1:0` | Bedrock model for generated abstracts; `off` cuts the content to length instead and calls no model (CI) |
| `NEPTUNE_MEMORY_EPISODE_STORAGE` | No | `local` | Episode write target: `local` (JSONL only), `graph` (Neptune only), `both` |
| `NEPTUNE_MEMORY_EPISODE_INDEX_PATH` | No | `~/.local/share/neptune-memory/episode-index/` | Tantivy index directory |
| `NEPTUNE_MEMORY_EPISODE_DIR` | No | `~/.local/share/neptune-memory/episodes/` | JSONL episode source directory |
| `NEPTUNE_MEMORY_EPISODE_INDEX_SOCK` | No | `$XDG_RUNTIME_DIR/neptune-memory/episode-index.sock` | Daemon UDS socket path |
| `NEPTUNE_MEMORY_NO_SYSTEMD` | No | — | Set to `1` to skip the `systemd --user` unit and run the episode-index daemon unsupervised |
| `NEPTUNE_MEMORY_NO_LAUNCHD` | No | — | macOS: set to `1` to skip the launchd LaunchAgents (episode-index daemon, supervisor keepalive) |
| `NEPTUNE_MEMORY_AWS_PROFILE` | No | — | AWS named profile for credential isolation (see below) |
| `NEPTUNE_MEMORY_INSTANCE_ID` | No | auto-detect | Override `service.instance.id` in telemetry. Auto-detects from ACR runtime ARN, ECS, Lambda, or hostname. |

### Local Configuration (`~/.neptune-memory/config.yaml`)

`bin/setup` creates `~/.neptune-memory/config.yaml` with defaults on first
run. Existing values are never overwritten — setup only adds new keys with
defaults (additive migration). Edit freely.

Both `bin/setup` and `bin/worker-supervisor` read from this file. CLI args
to `worker-supervisor` override config values. Crontab entries can omit
`--max-workers` etc. and let the config file provide defaults.

```yaml
# ~/.neptune-memory/config.yaml
supervisor:
  max_workers: 4           # increase for fleet deployments (e.g. 32)
  worker_agent: NeptuneMemory
  worker_options: "--trust-all-tools"
```

### Multi-Account Credential Isolation

If you run several agents that use different AWS accounts (e.g., one for
the graph, one for benchmarks), give the graph account its own named
profile so other tools writing the `[default]` profile cannot affect the
MCP server:

```bash
# Create a named profile for the graph account (any credential source works:
# static keys, SSO, or a credential_process helper)
aws configure --profile neptune-memory

# Tell the MCP server to use it
export NEPTUNE_MEMORY_AWS_PROFILE=neptune-memory
```

A `credential_process` entry in `~/.aws/config` that fetches short-lived
credentials on demand is the most robust option: botocore runs it whenever
the cached credentials expire, so no refresh job is needed.

**Single-account users**: No change needed. Omit `NEPTUNE_MEMORY_AWS_PROFILE`
and everything works as before.

### Embedding Model Selection

Install-time provider selection supports `--embedding-provider titan`, `nova`,
`ollama`, or a separately installed Python embedding plugin. Without a
provider configuration, `NEPTUNE_MEMORY_EMBEDDING_MODEL` accepts the Titan v2
and Nova model ids only. Use
`--choose-embedding-provider` for the interactive menu. See
[Embedding providers](docs/embedding-providers.md) for shared configuration,
local model pins, instructions for other harnesses, and the plugin contract.
Provider changes on an existing graph require a coordinated vector migration.

The embedding model is recorded on the graph at first setup and used for
all subsequent operations. You cannot change it after the graph has
vectors — different models produce incompatible vector spaces.

| Model | ID | Best for |
|---|---|---|
| Titan Embed V2 | `amazon.titan-embed-text-v2:0` | Keyword search, niche topics, stable across all query types |
| Nova Embed | `amazon.nova-2-multimodal-embeddings-v1:0` | Intent understanding, synonym recognition, cross-lingual (EN→other) |

To use Nova Embed on a fresh graph:

```bash
NEPTUNE_GRAPH_ID=g-example010 \
NEPTUNE_MEMORY_EMBEDDING_MODEL=amazon.nova-2-multimodal-embeddings-v1:0 \
python3 bin/setup
```

<!-- ---------------------------------------------------------------- -->

## First Use

The agent discovers tools automatically via MCP — no imports or
configuration needed. A typical bootstrap:

```
You:   "Set up a project for the payments API"
Agent: ScopeCreate(name="payments-api", kind="project")
```

```json
{
  "@context": { "...": "namespace mappings" },
  "@type": "memory:Project",
  "id": "scope/S-00008005",
  "label": "payments-api",
  "created": "2026-04-08T14:00:00Z"
}
```

Create tasks and record decisions:

```
Agent: TaskCreate(title="Implement auth module", scope_id="S-00008005")
Agent: TaskCreate(title="Set up CI pipeline", scope_id="S-00008005")
Agent: DecisionRecord(
  question="JWT or session cookies for auth?",
  answer="JWT — stateless, better for microservices",
  human_statement="We should use JWT because it's stateless and scales better for our microservices",
  scope_id="S-00008005"
)
```

Later, in a different session, find what was decided by meaning:

```
Agent: GraphSearch("authentication approach", types=["decision"])
→ { "results": [{"id": "decision/D-0000f010",
     "answer": "JWT — stateless, better for microservices",
     "score": 0.92}], "has_more": false }
```

Responses can include an `echo` field showing the openCypher queries
executed, so agents learn the graph vocabulary through normal use.  This
is off by default; pass echo=True to opt in.  Closed world validation
is on by default, but can be turned off with validate=False for open
world semantics.

<!-- ---------------------------------------------------------------- -->

## Features

### Episodic Memory

Every human-agent exchange is captured as an episode — the human's
input, the agent's response, which tools were called, which files were
modified, and a summary for search. Episodes are the raw material of
long-term memory: they record what actually happened, not what was
planned.

Capture is automatic. Setup (the control center, or the legacy `bin/setup`)
registers hooks that call
`EpisodeCreate` at the end of each interaction. Agents don't need to
remember to save — the system does it for them. Each episode links to
its project scope and to any IBIS issues discussed during the exchange,
so the deliberation history stays connected to the conversation that
produced it.

Content over 4 KB is automatically tiered to S3 with a
Bedrock-generated summary stored inline on the graph node. This keeps
the graph lean for traversal and vector search while preserving full
fidelity in cold storage. The summary is what gets embedded for
similarity search; the full content is retrieved on demand.

Episodic memory and long term memory make cross-session
continuity possible. When an agent starts a new session, it searches
for "what happened with the auth module last week?" and gets back
summaries with links to the decisions, procedures, and issues that
emerged from those conversations.

### Decision Support & Context Graphs

Every decision is recorded in a context graph: the question asked, the
answer chosen, the reasoning behind it, what actually happened, and who
was involved. Decisions link to precedents, creating a searchable chain
of institutional knowledge.

When an agent faces a similar problem later, it finds relevant past
decisions by semantic search — vector similarity over the decision's
text content, then graph traversal to retrieve the full reasoning chain.

For compliance-sensitive domains (ORR, security reviews, change
management), decisions can track approvals and constraint overrides with
full audit trail.

**Deep deliberation with IBIS.** Not every decision is straightforward.
When there are competing alternatives, conflicting evidence, or
tradeoffs that need structured reasoning, agents escalate to
[IBIS](https://en.wikipedia.org/wiki/Issue-based_information_system)
(Issue-Based Information System) deliberation. The flow is:

1. `IBISCreateIssue` — frame the question
2. `IBISAddPosition` — propose competing alternatives
3. `IBISAddArgument` — argue for or against each position using
   [Toulmin](https://en.wikipedia.org/wiki/Toulmin_model)
   argumentation (claim, warrant, evidence, qualifier, rebuttal)
4. `IBISAddEvidence` — attach data, observations, or references that
   ground the arguments
5. `IBISResolveIssue` — adopt a position; the others are marked rejected

The result is `DecisionCreate` with a required `rationale_issue`
pointing to the resolved IBIS issue (the complete chain must exist:
resolved Issue, adopted Position, warranted Argument with grounded
Evidence). Human-stated decisions (via `DecisionRecord`) and
fully-deliberated decisions (via `DecisionCreate`) both produce
complete IBIS provenance chains in the same graph.

**Constraints from decisions.** Decisions produce design invariants —
rules the solution must satisfy going forward. `ConstraintAdd` records
these with a required `source_decision` link to the Decision that
produced them, ensuring full traceability from constraint back through
the deliberation chain. Constraints can be scoped (global, project, or
session), marked as mechanically verifiable, and given a verification
method (e.g., "run test X", "grep for Y"). `ConstraintList` retrieves
active constraints by scope, giving agents guardrails they can check
before proposing changes.

### Procedural Memory

Agents extract working solutions into versioned procedures — executable
code, shell scripts, runbooks, checklists. Each procedure is classified
by domain and task type, rated by agents who've used it, and
discoverable by any agent in the project.

Code-as-procedure is a first-class pattern: procedures carry format
metadata (Python, shell, markdown) and success/failure annotations.
Versioning uses a stable-IRI model — the procedure concept holds the
title and embedding while immutable versions track the body over time.

### Classification & Discovery

The graph accumulates knowledge quickly. Classification and search keep
it navigable.

**Tagging.** `TagCreate` defines classification labels organized into
SKOS facets — `domain` (what area: auth, payments, infra), `task-type`
(what kind of work: debugging, migration, review), and `lifecycle`
(what stage: design, implementation, deprecated). Tags support
hierarchies (`broader`) and synonyms (`alt_labels`). They're
cross-cutting: a procedure can be tagged "auth" and "middleware"
regardless of which project scope it belongs to. `TagSearch` finds
existing tags by prefix match to prevent duplicates.

**Resources.** Not everything lives in the graph. `ResourceCreate`
registers external artifacts for discovery — either as bookmarks (URI
only), or with content uploaded to S3 (via `copy_to_s3` for files/URLs
or `content_body` for inline text). Text content is embedded for vector
search. This makes external knowledge discoverable alongside
graph-native entities.

**Annotations.** Any entity in the graph — procedures, decisions,
episodes, resources — can be annotated with `AnnotationCreate`. Each
annotation carries a 1–5 rating, an optional comment, and a context
field describing the situation the rating applies to. Annotations
follow the [W3C Web Annotation](https://www.w3.org/TR/annotation-model/)
model. Ratings feed into search ranking, so well-rated procedures
surface ahead of untested ones.

**Search.** `GraphSearch` is the primary discovery mechanism. It
combines vector similarity (Titan or Nova embeddings) with graph
filtering — by type, tags, scope, and time range. A query like
`GraphSearch("JWT validation", types=["procedure"], tags=["auth"])`
finds procedures about JWT auth by meaning, not just keyword match.
For content that overflowed to S3, `include_s3=True` extends the
search to the S3Vectors cold tier.

### Work Management

Tasks, bugs, and scopes follow standard agile terminology (project,
initiative, epic, feature, sprint, milestone, component). Focus scopes
give each person or agent a personal working set within a project —
a form of working memory for tracking what's active right now.

### Critical Thinking

**Deliberation audit.** The `MCACritique` tool monitors the
deliberation graph built by Decision Support and flags structural
problems:

- Unresolved design questions with competing approaches and no decision
- Arguments with no supporting evidence
- Open issues with no proposed solutions
- Evidence with no connection to any argument (orphaned research)

Decision Support builds the deliberation graph; Critical Thinking
audits it. Run `MCACritique` periodically or before major decisions to
catch gaps.

**Expert consultation.** `ConsultExpert` runs an independent expert
consult as its own task: it creates an anonymous task in your scope and
queues it with `Submit()`, then returns the task id. The expert answers
from parametric knowledge (principles, precedent, standard practice) and
gathers no evidence; it may read only the artifacts you list. Frame the
problem and options neutrally. Wait with `TaskAwait`; the answer is the
task outcome. For a panel, call once per expert. Research (reading code,
docs or logs) is a separate task, not a consult.

### Team Collaboration

The memory graph is shared across agents and sessions within a project
scope. This enables:

- Handoff between agents (agent B reads agent A's episodes and decisions)
- Shared procedures (one agent's solution is discoverable by all)
- Cross-session continuity (resume a multi-day task with full context)
- Organizational scoping (workspace → project → feature → component)

### Tmux Bell System (multi-agent attention management)
- **Heat-tracked bells** — agents ring when they need attention; window tabs
  age from yellow to red. See [`bin/tmux/README.md`](bin/tmux/README.md).
- **Multi-agent workspace** — manage a fleet of agents in tmux windows with
  lifecycle scripts, park/resume, and fleet operations. See
  [`docs/MULTI-AGENT-WORKSPACE-GUIDE.md`](docs/MULTI-AGENT-WORKSPACE-GUIDE.md).

**People and organizations.** `ActorCreate` registers people (by
login), software agents, and organizations as first-class graph
entities using [PROV-O](https://www.w3.org/TR/prov-o/) and the
[W3C Org Ontology](https://www.w3.org/TR/vocab-org/). Agents are
automatically registered on first use. Organizations support membership
(`ActorAddMember`, `ActorRemoveMember`) and nesting
(`ActorAddChild`, `ActorRemoveChild`), so team structure is
queryable alongside the knowledge it produces.

### Escape Hatches

The typed tools cover common operations, but the graph is open-world.
`GraphQuery` executes raw openCypher against Neptune Analytics for
anything the typed tools don't expose — custom traversals, aggregations,
or ad-hoc analysis. `CreateEntity` writes arbitrary JSON-LD documents
to the graph, letting agents introduce new types and relationships
without server changes. Both bypass closed-world validation by design.

### Web UI (Linked Data Browser)

Optional read-only web interface for browsing the knowledge graph.

```bash
pip install -e ".[web]"                          # install FastAPI + uvicorn
NEPTUNE_GRAPH_ID=g-example010 bash bin/start-web.sh  # start on localhost:8787
```

Browse to `http://localhost:8787/` for faceted navigation (type, status,
scope, tags, actors) or `http://localhost:8787/?q=search+terms` for vector
search. Entity pages at `/entity?iri=...`. Works in lynx (no JS required).

| Variable | Default | Purpose |
|----------|---------|---------|
| `NEPTUNE_GRAPH_ID` | *(required)* | Neptune Analytics graph identifier |
| `NEPTUNE_MEMORY_WEB_HOST` | `127.0.0.1` | Bind address (`0.0.0.0` for network) |
| `NEPTUNE_MEMORY_WEB_PORT` | `8787` | Listen port |

No authentication — localhost-only by default. Set `NEPTUNE_MEMORY_WEB_HOST=0.0.0.0`
only on trusted networks.

<!-- ---------------------------------------------------------------- -->

## Architecture

NeptuneMemory is an [MCP](https://modelcontextprotocol.io/) server
backed by Amazon Neptune Analytics, which provides both labeled property
graph storage and vector search in a single engine.

The information architecture is built on established standards, each
chosen for a specific capability:

| Standard | What it provides |
|---|---|
| [IBIS](https://en.wikipedia.org/wiki/Issue-based_information_system) | Structured deliberation — issues, positions, arguments |
| [Toulmin model](https://en.wikipedia.org/wiki/Toulmin_model) | Auditable argumentation — claim, warrant, evidence, rebuttal |
| [SKOS](https://www.w3.org/2004/02/skos/) | Extensible classification taxonomy (tags, facets, status) |
| [PROV-O](https://www.w3.org/TR/prov-o/) | Provenance chains — who did what, when, in which session |
| [Dublin Core](https://www.dublincore.org/specifications/dublin-core/dcmi-terms/) | Interoperable metadata (title, description, created, source) |
| [JSON-LD](https://json-ld.org/) | Self-describing responses any linked-data tool can consume |
| [W3C Org Ontology](https://www.w3.org/TR/vocab-org/) | People, agents, organizations, and membership |
| [Web Annotation](https://www.w3.org/TR/annotation-model/) | Ratings and comments on any entity |
| [IANA Link Relations](https://www.iana.org/assignments/link-relations/) | Procedure versioning (latest-version, predecessor-version) |

API responses use JSON-LD framing with `@context` so short property
names (like `title`, `created`, `description`) map to full IRIs. This
makes the data interoperable without requiring full IRIs in everyday
use. The architecture is open-world — agents can introduce new types
and predicates without schema changes or server modification.

The server exposes activity-oriented MCP tools for common operations
(create decisions, search by meaning, manage scopes) and escape hatches
(`GraphQuery` for raw openCypher, `CreateEntity` for arbitrary JSON-LD)
for anything the typed tools don't cover.

See `ARCHITECTURE.md` for the full schema: all node types, edge types,
properties, provenance model, and design guidelines.

<!-- ---------------------------------------------------------------- -->

## Scenario: Two Engineers, Two Agents, One Project

<details>
<summary>Alice and Bob build a payments service across three days, sharing
decisions, procedures, and open questions through the graph.</summary>

Alice and Bob are building a payments service. Each works with their own
AI agent, but both agents share the same NeptuneMemory graph.

**Day 1 — Alice sets up the project**

Alice's agent creates the project scope and records the first
architectural decision:

```
Alice's agent:
  ScopeCreate(name="payments-api", kind="project")           → S-a1b2c3
  ScopeCreate(name="auth-module", kind="feature")            → S-d4e5f6
  ScopeAddChild(parent="S-a1b2c3", child="S-d4e5f6")

  IBISCreateIssue("How should we authenticate API requests?") → I-001
  IBISAddPosition(addresses="I-001", text="JWT tokens — stateless, scalable")
  IBISAddPosition(addresses="I-001", text="Session cookies — simpler, server-side state")

  # Evidence must be created before referencing in grounds
  IBISAddEvidence(summary="Stateless tokens scale horizontally
    without shared state")                                    → EV-001
  IBISAddArgument(supports="P-001",
    claim="JWT eliminates session store dependency",
    warrant="Stateless tokens scale horizontally without shared state",
    grounds=["EV-001"])
  IBISResolveIssue(issue_id="I-001", adopted_position="P-001")

  DecisionCreate(
    question="API authentication mechanism",
    answer="JWT with RS256 signing",
    rationale_issue="I-001")                                  → D-001

  ProcedureCreate(
    title="JWT validation middleware",
    body="async def verify_jwt(token): ...",
    format="text/x-python",
    tags=["auth", "middleware"])                               → PR-001
```

**Day 2 — Bob picks up where Alice left off**

Bob's agent searches the graph to understand what's been decided:

```
Bob's agent:
  GraphSearch("authentication payments", types=["decision"])
  → Found: D-001 "JWT with RS256 signing" (score: 0.94)

  GraphSearch("JWT middleware", types=["procedure"])
  → Found: PR-001 "JWT validation middleware" (score: 0.91)
```

Bob's agent now has full context — the decision, the reasoning behind
it, and working code — without Alice being present. Bob extends the
work:

```
Bob's agent:
  TaskCreate(title="Add refresh token rotation", scope_id="S-d4e5f6")
  IBISCreateIssue("Where should we store refresh tokens?")    → I-002
  ScopeAddMember(scope="S-a1b2c3", entity="I-002")

  # Bob's agent finds Alice's JWT procedure and rates it
  AnnotationCreate(target_id="PR-001", rating=5,
    comment="Clean implementation, added refresh token support")
```

**Day 3 — Alice reviews Bob's work**

Alice's agent queries the project for updates since she last worked:

```
Alice's agent:
  GraphSearch("refresh token", scope_id="S-a1b2c3",
    since="2026-04-02")
  → Found: I-002 "Where should we store refresh tokens?"
  → Found: Episode from Bob's session about refresh token rotation

  IBISGetIssue(issue_id="I-002")
  → Shows Bob's positions, arguments, and evidence

  MCACritique()
  → "I-002 has 2 competing positions with no resolution"
  → "Argument A-005 has no supporting evidence"
```

Alice resolves the open issue and records the decision:

```
Alice's agent:
  IBISAddEvidence(summary="Redis TTL benchmarks show <5ms lookup",
    types=["memory:DataEvidence"])                             → EV-002
  IBISAddArgument(
    claim="Redis with TTL meets latency and expiry requirements",
    supports="P-003",
    warrant="Sub-5ms lookup keeps token validation off the critical path; TTL automates expiry without cron",
    grounds=["EV-002"])                                       → A-004
  IBISResolveIssue(issue_id="I-002", adopted_position="P-003")
  DecisionCreate(
    question="Refresh token storage",
    answer="Redis with 7-day TTL",
    rationale_issue="I-002",
    precedent="D-001")                                        → D-002
```

**What happened**: Two engineers worked asynchronously across three days.
Their agents shared decisions, procedures, evidence, and open questions
through the graph. No context was lost between sessions. The critical
thinking tools flagged gaps in reasoning. Decisions link to their
full deliberation history and to each other as precedent.

</details>

<!-- ---------------------------------------------------------------- -->

## Safety

- **Production destructive guard** — Unbounded `DELETE`, `REMOVE`, and
  `SET` (map replacement) queries are blocked on non-local endpoints.
  Only targeted operations that constrain nodes by identity
  (`{id: $param}` or `` {`~id`: $param} ``) are permitted.
  Blocked queries raise `GraphError` with remediation guidance.
  Local endpoints (localhost/127.0.0.1/[::1]) are exempt for testing.
- **Secrets redaction** — `detect-secrets` scans all content at write
  time. AWS keys, private keys, and auth credentials are automatically
  redacted with a warning to the agent.
- **S3 content tiering** — Large content (>4 KB) is stored in S3 with a
  Bedrock-generated summary inline, preventing graph bloat.
- **Provenance tracking** — Every graph mutation records which agent,
  which session, and timestamp via PROV-O provenance chains. All
  responses include JSON-LD `@context` for interoperability.
- **ACID transactions** — Multi-statement mutations (status swaps,
  version chains, tag replacements) are executed atomically.

## Local Durability & Recovery

All graph mutations and conversation episodes are recorded to local
JSONL files, providing a recovery path independent of the graph.

### What's Recorded

- **Audit log** — every graph-mutating MCP tool call (request + response)
- **Episodes** — every human/agent exchange (same content as graph episodes)

Both are written to `~/.local/share/neptune-memory/`:

```
~/.local/share/neptune-memory/
  audit/{graph}/{user}/{host}/{YYYY-MM-DD}/{cwd_slug}_{session}.jsonl[.gz]
  episodes/{graph}/{user}/{host}/{YYYY-MM-DD}/{cwd_slug}_{session}.jsonl[.gz]
```

Active files are plain JSONL (append-only). Completed sessions are
gzip-compressed. No network I/O occurs during writes — this is purely
local filesystem.

### S3 Backup

Local files are the primary recovery source. For long-term backup
(laptop loss, disk failure), sync compressed files to S3:

```bash
# Audit logs → graph bucket
aws s3 sync ~/.local/share/neptune-memory/audit/ \
  s3://neptune-memory-${NEPTUNE_GRAPH_ID}/audit/ \
  --exclude "*.jsonl" --include "*.jsonl.gz" --sse aws:kms

# Episodes → personal bucket
aws s3 sync ~/.local/share/neptune-memory/episodes/ \
  s3://my-episodes-bucket/episodes/ \
  --exclude "*.jsonl" --include "*.jsonl.gz" --sse aws:kms
```

Run manually after important sessions, or nightly via cron. The sync
is idempotent — only new files are uploaded.

### Disaster Recovery

If the graph is lost, replay the audit log to reconstruct state:

```bash
# Merge and sort all audit files into replay order
python3 bin/replay-audit.py --prepare ~/.local/share/neptune-memory/audit/

# Replay against a fresh graph
NEPTUNE_GRAPH_ID=g-newgraph python3 bin/replay-audit.py --replay prepared_output/
```

### Environment Variables (Local Durability)

| Variable | Default | Description |
|---|---|---|
| `NEPTUNE_MEMORY_AUDIT` | `1` | Set to `0` to disable audit logging |
| `NEPTUNE_MEMORY_AUDIT_DIR` | `~/.local/share/neptune-memory/audit` | Override audit directory |
| `NEPTUNE_MEMORY_EPISODE_DIR` | `~/.local/share/neptune-memory/episodes` | Override episode directory |
| `NEPTUNE_MEMORY_USER_LOGIN` | `$USER` | User identity in file paths |
| `NEPTUNE_MEMORY_AGENT_NAME` | `kiro-cli` (`claude-code` for the Claude Code target) | Agent name recorded in audit entries (`caller` field) |


## Telemetry

Every MCP tool call, supervisor tick, and worker lifecycle event emits
an EMF telemetry record to **stderr** and a **local JSONL file**.
Hook events go to the JSONL only, and nothing a hook process emits goes to
stderr: kiro-cli injects hook stderr into the model context (2.41.10).
Telemetry never breaks tool execution — all emission is soft-failure.

Local JSONL is always written:
`~/.local/share/neptune-memory/telemetry/{graph}/{user}/{host}/{YYYY-MM-DD}/{bucket}/{session}.jsonl`
(`{YYYY-MM-DD}` is the UTC date; `{bucket}` is the first two hex digits of the session id).

### CloudWatch Delivery (Optional)

```bash
bin/telemetry-install install    # 5-minute cron → PutLogEvents
bin/telemetry-install status     # check state
bin/telemetry-install uninstall  # remove
```

CloudWatch requires IAM permissions — `bin/setup` tests access and
prints the policy snippet if missing. Setup never fails due to
missing telemetry permissions.

| Condition | Behavior |
|---|---|
| No CloudWatch permissions | Local JSONL only. `bin/setup` warns and continues. |
| Permissions, no cron | JSONL accumulates locally. Useful for offline analysis. |
| Full setup | Local JSONL + CloudWatch Logs + CloudWatch Metrics. |

## Async Worker System

Agents delegate tasks for background execution via `Submit()`. The
worker supervisor dispatches tasks to workers, manages the dispatch
queue, and handles crash recovery. On Linux `bin/setup` installs the
supervisor cron automatically; on macOS run `bin/worker-install install`.
`neptune_memory/MCP_API_GUIDE.md` documents the task tools (`Submit`, `Claim`,
`TaskAwait`, `TaskCancel`) and the task states.

Operational commands:

```bash
NEPTUNE_GRAPH_ID=g-example010 bin/worker-install status   # check supervisor cron
bin/dispatch-status            # show dispatch queue state
```

## Testing

Two lanes of tests run on every pull request:

- **Hosted lane** — tests that need no graph, model or credentials. Anyone
  can run them from a git clone:

  ```bash
  python3 -m venv .venv && source .venv/bin/activate
  pip install --require-hashes --no-deps --only-binary :all: -r tests/hosted-dev.lock
  pip install --no-deps --no-build-isolation -e .
  python -m pytest test/ci test/edition_contract
  ```

- **Graph tests** (`test/test_all.py`, `make ci`, `make test`) — these run
  against a local Neptune Analytics container, never against a production
  or hosted graph. The container image is not publicly available, so they
  run only in the project's CI. `CONTRIBUTING.md` explains how to get a
  result for your pull request.

## Uninstall

With the control center, `neptune-memory uninstall --all` removes its harness
bindings, the daemon and the `neptune-memory` link (`neptune-memory uninstall
--help` lists the options). The rest of this section is for the legacy
per-folder install.

This removes what `bin/setup` put on this machine (see
[What `bin/setup` changes on this host](#what-binsetup-changes-on-this-host)).
It does not touch the graph, bucket or index in your AWS account: to stop
paying for those, or to delete them, follow
[docs/getting-a-graph.md](docs/getting-a-graph.md). Deleting
`~/.local/share/neptune-memory/` deletes your local episodes; keep it if you
may come back.

1. Stop the worker supervisor and remove its keepalive (the crontab line, or
   the macOS LaunchAgent), from the clone:

   ```bash
   NEPTUNE_GRAPH_ID=g-example010 bin/worker-install uninstall
   pkill -f bin/worker-supervisor
   ```

2. Remove the episode-index daemon. Linux:

   ```bash
   systemctl --user disable --now neptune-memory-episode-index
   rm ~/.config/systemd/user/neptune-memory-episode-index.service
   systemctl --user daemon-reload
   ```

   macOS:

   ```bash
   launchctl bootout gui/$(id -u)/com.amazon.neptune-memory.episode-index
   rm ~/Library/LaunchAgents/com.amazon.neptune-memory.episode-index.plist
   ```

3. Remove the files in each project you set up (`<project>` is the
   `--target` you used):

   ```bash
   rm -r <project>/neptune-memory <project>/neptune-memory-state
   rm -r <project>/.kiro/steering/neptune-memory
   rm <project>/.kiro/agents/NeptuneMemory*.json
   ```

   If you used `--global-agents`, also remove `~/.kiro/agents/NeptuneMemory*.json`,
   the NeptuneMemory skills in `~/.kiro/skills/` and
   `~/.kiro/steering/neptune-memory/`. For Claude Code, see
   [Removing the Claude Code target](docs/DEPLOYMENT_TARGETS.md#removing-the-claude-code-target).

4. Remove the local data and settings:

   ```bash
   rm -r ~/.neptune-memory ~/.local/share/neptune-memory
   ```

5. Optional: delete the `neptune-memory-state/` and `neptune-memory/` lines
   from your global git ignore file, and turn kiro-cli's own memory back on
   with `kiro-cli settings memory.mode read_write`.

6. Delete the clone, including its `.venv`.

## Host Integrations

NeptuneMemory works standalone with `kiro-cli` or Claude Code, and ships integrations that make
it a shared memory tier for multi-agent hosts. Each captures every turn as an
Episode and injects the bound scope's constraints into every prompt.

| Host | Location | Install |
|---|---|---|
| **KiroCrew** | `integrations/kirocrew/` | [Install guide](integrations/kirocrew/README.md#install) — a KiroCrew App: `kirocrew app install`, then enable over HTTP |

It binds a scope per conversation and uses the shared launchers
(`neptune-memory-context`, `neptune-memory-capture`, `neptune-memory-mcp`) and
the same stdin/stdout CLI contract, so nothing host-specific reaches the graph.

## kiro-cli Built-in Memory

kiro-cli has its own memory (the `memory.mode` setting exists in every
release tested, 2.24.0 through 2.29.1). It injects its stored memories into every
prompt and exposes a `memory` tool, and it runs alongside NeptuneMemory. The
result is two memory systems that compete with each other and can contradict
each other.

Setup (the control center, or the legacy `bin/setup`) turns kiro-cli's memory
off by default. It sets the global
`memory.mode` to `disabled`, but only when `memory.mode` is unset. If you have
already set it, setup leaves your value alone and prints a warning.
`bin/setup --check` also warns when built-in memory is on. The change takes
effect in new kiro-cli sessions.

To keep kiro-cli's memory, set it explicitly. An explicit value is never
changed by setup:

```bash
kiro-cli settings memory.mode read_write
```

Setting `kiro.disable_builtin_memory: false` in config.yaml also stops setup
from touching `memory.mode`, but it does not undo a `disabled` that setup
already wrote. Set `read_write` explicitly for that.

```yaml
# ~/.neptune-memory/config.yaml
kiro:
  disable_builtin_memory: false
```

Manual control:

```bash
kiro-cli settings memory.mode              # show (disabled | read_only | read_write)
kiro-cli settings memory.mode disabled     # off: no tool, nothing injected
kiro-cli settings memory.mode read_write   # on, and stays on across setup runs
```

Do not use `kiro-cli settings --delete memory.mode` to turn memory back on.
It leaves the setting unset, so the next setup run disables it again.
`memory.mode` is global only; kiro-cli rejects it at workspace level.
If a kiro-cli build has no `memory.mode` setting at all, setup reports that
there is nothing to do.

Taking `memory` out of an agent's `tools` list is not enough. That removes the
tool, but kiro-cli still injects the stored memories into the prompt. Only
`memory.mode disabled` stops both.

## Troubleshooting

See [docs/troubleshooting.md](docs/troubleshooting.md) for install,
credential, graph and runtime problems and their fixes.

## Documentation

| Document | Description |
|---|---|
| `ARCHITECTURE.md` | Information architecture — node types, edge types, properties, provenance model, design guidelines |
| `CONSTRAINTS.md` | Design constraints and invariants (CN-001 through CN-034) |
| `CONTRIBUTORS.md` | The pre-push review checklist the project's agents follow |
| `docs/getting-a-graph.md` | Create, price, pause and delete the graph, bucket and S3 Vectors index; Bedrock access; IAM |
| `docs/harnesses.md` | kiro-cli, Claude Code, KiroCrew and other MCP hosts |
| `docs/troubleshooting.md` | Symptoms, causes and fixes |
| `docs/DEPLOYMENT_TARGETS.md` | kiro-cli and Claude Code targets — setup and what gets rendered |
| `bin/tmux/README.md` | Tmux bell system — install, config, key bindings |
| `bin/tmux/DESIGN.md` | Bell system design — architecture, state files, installer |
| `neptune_memory/MCP_API_GUIDE.md` | Agent-facing tool reference; the MCP server sends it to clients as its instructions (package data) |
| `test/TEST_PLAN.md` | Scenario-based test plan (AuthService build, 8 phases) |
| `test/README.md` | Test layout and run commands (graph tests run in the project's CI) |
