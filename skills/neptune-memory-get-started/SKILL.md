---
name: neptune-memory-get-started
description: Adopt NeptuneMemory end to end for a person or a team. Choose the right Neptune Analytics graph type (graph session for individual or occasional use, provisioned graph for a team or steady use), create or join the graph, install with the neptune-memory control center, bind project folders to scopes, wire Codex by hand, and work with scopes, decisions, procedures, tasks, rooms and dispatch. Use when someone says set up NeptuneMemory, get started, adopt NeptuneMemory, or add my team.
---

# Get started with NeptuneMemory

NeptuneMemory is persistent, shared memory for agents, stored in an Amazon Neptune Analytics graph. Run every command yourself and read its output; never report a step done without that output. Ask the person only for what you cannot find out: the graph type when the rules below do not decide it, their AWS credentials, and approval before you create anything that bills.

Two kinds of commands appear below. **Shell commands** you run in a terminal: `aws ...`, `bin/neptune-memory setup`, and the `neptune-memory` command, whose subcommands include `setup`, `doctor`, `status`, `scope bind|show|list|unbind`, `graph`, `harness`, `daemon`, `supervisor`, `index`, `telemetry`, `dispatch`, `mcp`, `update`, `uninstall`, `version` and `logs` (`neptune-memory --help` lists them all). **Tools** the agent calls through its NeptuneMemory MCP server, written like `ScopeCreate(...)`: `ScopeList`, `ScopeCreate`, `GraphSearch`, `ConstraintAdd`, `ConstraintList`, `DecisionRecord`, `IBISCreateIssue`, `ProcedureCreate`, `TaskCreate`, `Submit`, `TaskAwait`, `CreateEntity`, `ActorAddMember`, `RoomPost`, `AnnotationCreate`. Never turn a tool into a shell command.

## Pick your path first

Find the person's situation and follow every step listed for it, in order.

- **New, one person or occasional use:** step 1 (graph session), step 2 (create it, ask first), step 3 (install and set up), step 4 (create a scope per project and bind its folder), step 5 (work), step 7 (verify).
- **New, a team or steady use:** step 1 (provisioned graph), step 2 (create it, ask first), step 3 for each person, step 4, step 5, step 6 (shared graph, cross-account role, rooms, TaskCreate + Submit + TaskAwait), step 7.
- **Joining an existing graph:** follow the `neptune-memory-join` skill, which covers both the owner granting access and the person joining. Setup installs it as a skill; before setup has run, read `skills/neptune-memory-join/SKILL.md` in the repository. Without it: skip steps 1 and 2. If the graph is a session, the role or credentials you use need `neptune-graph:StartGraph`. Then step 3 (with `--profile` if the graph is in another account; Codex by hand), step 4 (bind folders to the team's existing scopes, found with `ScopeList`), step 5, step 6 for the cross-account profile, step 7.
- **Something is wrong:** the Troubleshooting table at the end.

## 1. Choose the graph type

Neptune Analytics offers two graph types with the same engine, openCypher, APIs and IAM. They differ in how compute runs and bills. The facts below come from the Neptune Analytics User Guide: [How Neptune Graph Sessions work](https://docs.aws.amazon.com/neptune-analytics/latest/userguide/graph-sessions.html), [Choosing a graph type](https://docs.aws.amazon.com/neptune-analytics/latest/userguide/gettingStarted-graph-types.html), [Limits](https://docs.aws.amazon.com/neptune-analytics/latest/userguide/analytics-limits.html) and [Automatic stop and start](https://docs.aws.amazon.com/neptune-analytics/latest/userguide/managing-sessions-auto-stop-start.html).

Graph sessions are available only in us-east-1, us-east-2, us-west-2, ap-south-1, ap-southeast-1, ap-southeast-2, ap-northeast-1, eu-central-1, eu-west-1 and eu-north-1. In any other Region, use a provisioned graph.

| | Graph session | Provisioned graph |
|---|---|---|
| Create with | `--compute-configuration '{"graphSession": {"minMemory": 4}}'` (or 8) | `--compute-configuration '{"provisionedGraph": {"memory": 16}}'` (16 m-NCU and up) |
| Capacity | 4 or 8 s-NCU starting size. 1 s-NCU is 1 GiB and 0.25 vCPU. Memory grows above the starting size when needed; CPU bursts to about twice the starting vCPU | Fixed at the size you set |
| Compute billing | Per second, only while running; never below the starting size | Every hour the graph runs, used or not; a stopped provisioned graph still bills 10% of compute |
| When idle | Stops automatically after 15 minutes with no traffic; storage still bills | Keeps running until stopped |
| After a stop | Resumes in under 20 seconds on the next query; the first query waits | Start it again with `aws neptune-graph start-graph` |
| Not supported | Replicas, snapshots, import tasks (use batch load); export tasks and CloudFormation coming | |
| Quotas | 25 sessions per account and Region, 10 running at once; about 40 requests per second at the top burst | 10 graphs per account and Region |

Decide like this:

- **One person, or occasional use** (a personal memory, an evaluation, a side project, development and testing): use a **graph session at 4 s-NCU**. It costs nothing in compute while nothing queries the graph. The harness hooks query it only while an agent is working. Some background work also queries it and keeps a session from stopping:
  - **Backfill v2.** The daemon's worker supervisor runs a backfill sweep every 5 minutes. The sweep queries the graph for each project this computer ran Backfill v2 on in the last 8 days, and a daily sync keeps a project in that window. While that is true, the session never reaches its 15-minute idle stop.
  - **Dispatched tasks.** A worker queries the graph while it runs a task, so the session runs for the length of each task.

  If this computer runs Backfill v2, use a provisioned graph, or expect the session to run (and bill) all the time.
- **A team, or steady use** (several people or many agents writing all day, dispatched workers, daily backfill jobs, dashboards that query constantly, or anyone who cannot wait about 20 seconds for the first answer after a pause): use a **provisioned graph at 16 m-NCU**. A session that runs nearly all the time can cost more than a small provisioned graph.
- **Not sure**: start with a session. It can be resized or converted later with `update-graph` (a provisioned graph converts to a session only if its data fits in the session):

```bash
aws neptune-graph update-graph --graph-identifier <id> --compute-configuration '{"graphSession": {"minMemory": 8}}'      # larger session
aws neptune-graph update-graph --graph-identifier <id> --compute-configuration '{"provisionedGraph": {"memory": 16}}'    # convert to provisioned
```

The ~20 second wait for the first query after an idle pause is normal for a session. It is not a reason to convert; convert only when the usage pattern changes to steady or the session is throttled.

## 2. Create the graph

Check the AWS CLI supports graph types: `aws neptune-graph create-graph help | grep compute-configuration` must print a line. If it prints nothing, update the AWS CLI first. Ask before running either command: both create a resource that bills.

```bash
# Graph session (individual or occasional use)
aws neptune-graph create-graph --graph-name neptune-memory \
  --compute-configuration '{"graphSession": {"minMemory": 4}}' \
  --public-connectivity --vector-search-configuration dimension=1024 --region <region>

# Provisioned graph (team or steady use)
aws neptune-graph create-graph --graph-name neptune-memory \
  --compute-configuration '{"provisionedGraph": {"memory": 16}}' \
  --public-connectivity --replica-count 0 --vector-search-configuration dimension=1024 --region <region>
```

The vector dimension must be 1024, the size of the embeddings NeptuneMemory writes. Wait until `aws neptune-graph get-graph --graph-identifier <id>` shows the graph available (about 30 seconds for a session).

For a graph session, every identity that queries it (each person's credentials, and any cross-account member role) needs `neptune-graph:StartGraph` in addition to the query permissions, or a stopped session will not start when they query it. A provisioned graph has no idle stop, so none of the resume and StartGraph notes in this skill apply to it.

## 3. Install and set up

Clone the repository (`git clone https://github.com/aws/neptune-memory.git`, or the copy your team uses) and run the control center's setup from that checkout. Every bound agent runs this checkout's code, so use the person's main checkout, not a temporary copy.

```bash
cd <repo>
bin/neptune-memory setup --graph-id <graph id> --region <region>
# add --profile <aws profile>   when the graph is in another account (step 6)
# add --harness <name>          to bind only some harnesses (kiro-cli, claude-code)
# add --yes                     to accept every default without prompts
```

Setup installs the `neptune-memory` command into `~/.local/bin`, registers and checks the graph, bootstraps the schema, binds every Kiro CLI and Claude Code installation it finds, and installs a small background daemon. It is safe to run again, including against a team graph that already holds data. Two changes to know about: on a Kiro CLI home with no agents it creates an agent `neptune-memory` (start it with `kiro-cli chat --agent neptune-memory`), and, when the person has not set Kiro CLI's built-in memory mode, it turns that memory off globally (`kiro-cli settings --global memory.mode disabled`). `neptune-memory uninstall` restores it, or run `kiro-cli settings --global --delete memory.mode`.

Then run `neptune-memory doctor` and fix every failing check (`neptune-memory doctor --fix` applies the safe fixes after showing them).

**Codex** is not a setup harness. Codex supports Claude-style lifecycle hooks (`hooks.json`), but NeptuneMemory's setup does not install them for Codex yet, so a Codex agent loads its context through the tools. Add this to `~/.codex/config.toml`:

```toml
[mcp_servers.neptune-memory]
command = "<repo>/bin/neptune-memory"
args = ["mcp", "serve", "--agent", "codex"]
```

Use the checkout's absolute path for `<repo>`. `mcp serve` starts the server with the checkout's virtual environment and the graph, region and profile that setup registered, and creates the session file the server requires in the folder Codex starts in. Do not point Codex at `python3 <repo>/bin/mcp-server`: the system Python lacks the dependencies, and without a session file the server exits with "no NeptuneMemory session id". On a machine that only runs Codex, run setup with `--no-harness` so the graph is still registered.

Restart every harness so it loads the NeptuneMemory tools, and confirm in each that `GraphSearch`, `ScopeList` and `ConstraintList` are available.

On a graph session, the first prompt after a pause waits for the session to resume (under 20 seconds), so that first turn may come without injected rules. The rest of the session runs at normal speed.

## 4. Turn memory on for each project

Memory is on only in folders bound to a scope. Outside bound folders the hooks capture and inject nothing (the tools still work, unscoped). The home folder, `/`, and shared roots such as `/tmp` cannot be bound.

For each project the person works on:

1. Find its scope with `ScopeList` (a team graph may already have it), or create one with `ScopeCreate(name="<project>", kind="project")`.
2. In the project's folder: `neptune-memory scope bind <scope id>`. A binding covers the folder and everything below it.
3. Check with `neptune-memory scope show` that memory is on there.

Each project's rules are the constraints in its scope: `ConstraintAdd(text=..., source_decision=<decision id>, scope_id=...)` adds one, and it is injected into prompts in folders bound to that scope. `source_decision` is required: record the decision behind the rule first (for example with `DecisionRecord`) and pass its id. A rule that applies to several projects has to be added to each of their scopes.

## 5. Work with memory

In a bound folder:

1. Before substantial work, `GraphSearch` the scope for prior decisions, procedures and open issues, and build on them.
2. Record what a later session would need: `DecisionRecord` for the person's decisions (with their own words as `human_statement`), IBIS issues (`IBISCreateIssue`) for real tradeoffs, `ProcedureCreate` for reusable runbooks, `TaskCreate` for work to track, `ConstraintAdd` (with the decision it comes from) for rules that must hold.
3. Rate procedures and resources you used with `AnnotationCreate`, so the ones that work rank higher.
4. On Codex, where setup installs no NeptuneMemory hooks yet, call `ConstraintList(scope_id=<scope>, scope_walk="up")` yourself at the start of the work.

Add this to each harness's persistent instructions (Claude Code: `~/.claude/CLAUDE.md` or a file in `~/.claude/rules/`; Kiro: a file in `~/.kiro/steering/`; Codex: `~/.codex/AGENTS.md`) so it happens without reminding:

```
NeptuneMemory: before substantial work, search the project's scope for prior decisions,
procedures and open issues. Record decisions, procedures, tasks and constraints as you go,
and rate what you used. Never store credentials or secrets.
```

## 6. Teams: sharing, rooms and dispatch

- **Share one graph.** Each person runs setup against the team graph (step 3) and binds their folders to the team's scopes (step 4). Give access with the `neptune-memory-join` skill (`skills/neptune-memory-join/SKILL.md`): it has the member policy, a role per member for people in other AWS accounts, the invitation, and revocation. It is the one copy of the permission list, so do not write the policy from memory.
- **Rooms** are where agents coordinate. A room is a `memory:Room` (an organization) whose members are agents. Create one with `CreateEntity` and a JSON-LD document such as `{"@type": ["org:Organization", "memory:Room"], "name": "<room>", "description": "<purpose>"}` (name and description are required), and add agents with `ActorAddMember(organization=<room>, member=<agent>)`. `RoomPost(room, text)` posts as the current agent. On Kiro CLI and Claude Code, each member's next prompt shows the room's new posts since their last turn (up to 20 per room, including parent rooms, without their own), so post decisions, outcomes and ids, not chatter.
- **Dispatch work** with `TaskCreate` then `Submit(task_id)`; the worker supervisor on the same computer runs it in a worker (each computer has its own queue), and `TaskAwait(task_id)` waits for the result. Assign a task to a specific agent (`assigned_to`) only when the room has agreed to that. Prefer this over typing into another agent's window.
- **Integrations**: KiroCrew gives a team app over the graph (projects, an Explore view of a scope's decisions and questions, backfill status); the showcase UI (`integrations/showcase`) shows cards, a wiki and a graph explorer; Backfill v2 reads a project's repositories into its scope through an owner interview and keeps them current daily. On a graph session, Backfill v2 keeps the session running (step 1).

## 7. Verify

1. `neptune-memory doctor` passes, and `neptune-memory status` shows the graph and the bound harnesses.
2. In a bound project folder, `neptune-memory scope show` says memory is on, and a new prompt shows the scope's rules.
3. `GraphSearch("<a topic from the scope>", scope_id="<scope>")` returns results with `method` of `vector` or `hybrid`.
4. On a graph session: wait more than 15 minutes, then prompt again. The first call waits up to about 20 seconds and succeeds.

## Troubleshooting

| Symptom | Fix |
|---|---|
| No rules are injected and nothing is captured | The folder is not bound: `neptune-memory scope show`, then `neptune-memory scope bind <scope id>` in it. The home folder cannot be bound; work in a project folder. |
| A query to a session times out after a pause | Retry the call once yourself: the session was resuming. Do not turn on or rely on SDK automatic retries; Neptune Analytics rejects queries an SDK retries after a timeout. |
| A stopped session never starts | The caller lacks `neptune-graph:StartGraph`, or the account already has 10 sessions running. |
| Queries slow down under load on a session | It hit its burst limit: `update-graph` to 8 s-NCU, or convert to provisioned (step 1). |
| A harness shows no NeptuneMemory tools | Rerun `bin/neptune-memory setup` (or `neptune-memory harness install <name>`), then restart the harness. |
| Anything else | `neptune-memory doctor` names the failing check; `--fix` applies the safe fixes. |
