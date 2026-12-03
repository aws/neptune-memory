# NeptuneMemory — Showcase UI

A local, read-only web UI over a **live** NeptuneMemory graph: learning
cards with provenance audit trails, a wiki view of every Constraint,
Procedure, Decision and Issue, a graph explorer, scope runs (which
scopes each session worked on, in order) and backfill v2 projects with their
newest run. Everything shown comes from the
graph, except the Cost tab, which reads this machine's usage telemetry;
nothing is generated or estimated.

It reads the graph through the production client (`neptune_memory.graph`), so
if the NeptuneMemory MCP server works in this checkout, the showcase does too:
same credentials, same endpoint discovery.

---

## Quick start

From the repo root:

```bash
pip install ".[web]"                   # the showcase needs the optional web extra (fastapi, uvicorn)
aws sts get-caller-identity            # credentials for the graph's account
NEPTUNE_GRAPH_ID=g-example001 AWS_DEFAULT_REGION=us-west-2 bash integrations/showcase/run.sh
open http://127.0.0.1:8900
```

Instead of the environment, the graph can come from a gitignored
`integrations/showcase/.graph` file (line 1: graph id, line 2: region). Deployment
coordinates are never committed.

---

## Configuration

| Variable | Default | Meaning |
|----------|---------|---------|
| `NEPTUNE_GRAPH_ID` | _(required, or `integrations/showcase/.graph`)_ | Target Neptune Analytics graph id |
| `AWS_DEFAULT_REGION` | `us-east-1` | Region of the graph |
| `SHOWCASE_HOST` | `127.0.0.1` | Bind host: loopback only (`127.0.0.1`, `localhost`, `::1`); `run.sh` refuses anything else |
| `SHOWCASE_PORT` | `8900` | Bind port |
| `SHOWCASE_CACHE_TTL` | `30` | Seconds `/api/cards` is cached in the process |
| `NEPTUNE_MEMORY_TELEMETRY_DIR` | `~/.local/share/neptune-memory/telemetry` | Telemetry files the Cost tab reads (the writer's own setting); the tab reads `<dir>/<graph id>/` |
| `NEPTUNE_MEMORY_AWS_PROFILE` | _(unset)_ | Named AWS profile, if you use one |

> ⚠️ **No authentication, loopback only.** The server reads the whole graph
> with your AWS credentials and serves it to anyone who can reach it. `run.sh`
> binds only to loopback, and the app refuses requests from other machines and
> cross-origin requests other than GET from web pages. To use it from
> another machine, tunnel: `ssh -L 8900:127.0.0.1:8900 <host>`. Do not widen
> the bind.
>
> Loopback is not a boundary between users of the same host: on a shared
> machine, any local user or process can read the graph through the
> server. Run it only on a machine you alone use. To share it with
> others, put an authenticated tunnel in front of it that admits only them,
> never a wider bind.

> ⚠️ Do not set `NEPTUNE_ANALYTICS_ENDPOINT_URL` to the full graph host: the
> `neptune-graph` client prepends the graph id itself, so the full host doubles
> the prefix (`g-xxx.g-xxx.<region>…`). `app.py` drops that value; a local
> endpoint (a test container) is kept.

---

## Read-only

The showcase never writes to the graph: no route creates, updates or rates
anything. Agents change memories through the MCP tools (`ProcedureUpdate`,
`ConstraintUpdate`, `AnnotationCreate`), which keep the history and the
provenance; the showcase shows the result. Ratings on cards are the
`oa:Annotation`s agents wrote.

Every query the showcase runs goes through `neptune_memory.graph.read_query`,
which refuses mutating clauses, and references are turned into IRIs with
`neptune_memory.graph.resolve_id`. Procedure bodies come from `ProcedureGet`,
which also reads S3-tiered bodies.

Nodes without a `dcterms:title` (Constraints, Decisions and Issues usually
have none: their content is a description or a question) get a headline
derived from their text when shown (`_fallback_title()` in `app.py`).

The pages load nothing from another site. The graph explorer uses d3, a
pinned copy of which ships in `static/vendor/d3/` (ISC license, in
`static/vendor/d3/LICENSE`; see `static/vendor/d3/README.md`), and the pages
use system fonts.

---

## Pages and panels

| Path | What it shows |
|------|---------------|
| `/` | Analytics, scope runs, moments, reuse, task types, cards, wiki, graph explorer, backfill (`/v2` redirects here) |
| `/wiki` | Every Constraint, Procedure, Decision and Issue as a page; typed edges as links |
| `/graph` | Scoped subgraph explorer, animated over creation time |
| `/onboarding` | Not available in this build (see below) |

**Cards.** Constraints (🔥 incident → learning), IBIS Issues (🕵️ deliberation),
Decisions (⚖️) and Procedures (📋). Each card can expand its provenance trail
(who minted it, in which session, the ordered writes of that session) and
show the subgraph and the exact openCypher that built it. Deprecated
Constraints and Procedures, and deprecated or superseded Decisions, are left
out; an item with no status is active. Each card's project is the nearest
Project above the item's Scope (`skos:narrower`), or a Workspace when there is
none.

**Retrieval panels** ("memory in action", memory moments) read
`memory:injectionCount` and `memory:lastInjectedAt`, which the
`userPromptSubmit` hook updates when it injects a constraint. Counts are
forward-only and never back-dated. Where a memory was retrieved into is not
shown: the core records no edge for it.

**Procedure runs** (the Reuse tab and the "on demand" strip) read
`memory:executionCount`, which `ProcedureRun` increments. Reading a
procedure with `ProcedureGet` is not counted, and the core keeps no counter
for reads of Decisions or deliberations, so those show "not tracked".

**Scope runs.** A scope run is a stretch of one session's turns (Episodes)
that all belong to the same scope; a new scope run starts only when the
session's next turn is in a different scope. They show the order in which one
agent moved between projects in a session. Scope runs are computed by
`scope_runs.py` each time the page asks, from data the core already stores;
nothing is written and there is no run id:
- the Episode's `dcterms:isPartOf` edges give its scope and its session, and
  its `dcterms:created` orders the session's turns;
- the session's `prov:wasAttributedTo` edges give the agent and the person;
- for a worker session, its task (`dcterms:isPartOf`) and the task's
  task-type tags.

Limits:
- **Episodes must be in the graph.** The stop hook writes them there only
  with `NEPTUNE_MEMORY_EPISODE_STORAGE=graph` or `both`. With the default,
  `local`, there are no scope runs to show.
- An Episode is written when its turn ends, so a run's start and end are the
  ends of its first and last turns, and a one-turn run spans zero seconds.
- Turns with no scope form scope runs of their own, shown as "(no scope)".
- The agent is the session's agent, which is found by
  `NEPTUNE_MEMORY_AGENT_NAME`; agents left on the default name share one.

**Backfill.** Every backfill v2 project in the graph, grouped in progress,
needs attention and completed, newest run first in each group. It is the
backfill's own project list (`neptune-memory-backfill status --list-projects`),
so the section and the CLI agree on a project's state. Selecting a project
shows its newest run's steps (each source's work and gate step, its state,
attempt and outcome) and its sources: whether each is on, how far it has read
(its progress marker) and when it was last checked, plus any registration the
backfill cannot use and why. The section loads when it is first opened, and
again on Refresh.

Limits:
- **Read-only.** It cannot start, stop or retry a backfill: use the Kiro Crew
  app or `neptune-memory-backfill`.
- It reads only the graph, not this computer's backfill files. A stopped
  step that the backfill starts again on its own (its requeue file says so)
  can show as needing attention here, as in `status --list-projects` run
  without that file.
- A scope pinned under two project keys is left out of the list, as the
  CLI leaves it out; its own page names both keys.

**Task types** counts Tasks and Bugs by their task-type tags (`dcterms:subject`
Concepts in the task-type facet). Tasks with no task-type tag count as
"(unclassified)". Interactive turns have no task, so they carry no task type.

**Cost** shows the agent usage that the telemetry records
(`usage.py`; see "Agent usage per turn" in
`skills/neptune-memory-telemetry/SKILL.md`): turns, minutes, input, output,
cache-read and cache-write tokens, and kiro credits, by scope, engine and
model, for today, the last 7 or 30 days, or all time. It reads:
- `TurnUsage`, one record per turn from the stop hook. Tokens are split by
  model with the per-model slots (`model_1` to `model_3`); a turn's count and
  minutes go to its main model (`model`).
- `TurnCredits` (kiro-cli V3), kept once per `kiro_turn_id` and joined to
  that turn's `TurnUsage` for its scope and model.
- The server's own Bedrock calls (`bedrock_{embed,summary,pdf}_*`), shown as
  `(server)` rows.

Limits:
- **This machine only.** The tab reads the local telemetry files of the
  showcase's graph (`<NEPTUNE_MEMORY_TELEMETRY_DIR>/<graph id>/`). Records
  other hosts uploaded to CloudWatch are not read.
- **Not priced.** The telemetry records tokens and credits, not cost.
- kiro records credits but no tokens, and a kiro turn's credits usually
  arrive with the next turn. kiro-v2 turns have a count and minutes only.
- Claude Code subagent tokens are not counted; the note says how many turns
  ran one.

The tab draws the table its source returns (`cost.register_provider()`, see
the docstring in `cost.py`); without a source, `/api/cost` answers
`available: false` and the tab is hidden.

**Onboarding** (harness health checks and folder seeding) needs the host and
seeding modules (`neptune_memory.hosts`, `neptune_memory.seeding`,
`neptune_memory.seed_sources`), which are not part of this package yet. The
page and its endpoints answer with that message (HTTP 501), and the Setup tab
is hidden.

---

## HTTP API reference

| Endpoint | Returns |
|----------|---------|
| `GET /api/cards` | `{ graph, hero, counts, memory_in_action, cards[], timeline[], cypher_queries[] }` |
| `GET /api/provenance/{kind}/{local}` | `{ has_provenance, author, session, seq, trail[], episodes[] }` |
| `GET /api/node/{kind}/{local}` | `{ type, ref, fields[], relations[] }` — the detail drawer |
| `GET /api/inspect/{kind}/{local}?depth=2` | `{ ref, depth, graph_shape: {nodes[], edges[]}, cypher_queries[] }` |
| `GET /api/annotations/{kind}/{local}` | `{ ref, ratings[] }` |
| `GET /api/moments` | `{ moments[], count }` |
| `GET /api/effort` | `{ procedures[], totals }` |
| `GET /api/scopes` | `{ scopes[] }`: id (full IRI), name, kind |
| `GET /api/graph?scope=…` | `{ scope, nodes[], edges[], node_count, edge_count, truncated }` (empty without `scope`) |
| `GET /api/scope-runs?window=7d\|30d\|90d\|all` | `{ window, runs[], summary, note }` (default 30d) |
| `GET /api/scopes/{scope}/runs` | `{ scope_id, runs[], sample_size, note }` |
| `GET /api/task-types?scope_id=…` | `{ scope_id, total_tasks, classified_tasks, coverage, totals, by_scope, note }` |
| `GET /api/cost?window=today\|7d\|30d\|all&scope_id=…` | `{ window, scope_id, available, note, source, as_of, dimensions[], metrics[], rows[] }` |
| `GET /api/backfill/projects` | `{ projects[], groups[], counts, truncated }`: each project's scope_id, name, project_key, run_key, run_started, group, reason |
| `GET /api/backfill/projects/{scope}` | `{ scope_id, name, project_key, project_keys[], run, steps[], sources[], unusable[], needs_migration, error }`; 404 for a scope that is not a backfill project |
| `GET /api/wiki/index`, `GET /api/wiki/page/{kind}/{local}` | Wiki sections; one page with links and backlinks |
| `GET /healthz` | `{ ok, graph }` |

---

## Troubleshooting

| Symptom | Cause / fix |
|---------|-------------|
| `showcase: no graph configured` | Set `NEPTUNE_GRAPH_ID`, or create `integrations/showcase/.graph`. |
| `EndpointConnectionError: …g-xxx.g-xxx.<region>…` | `NEPTUNE_ANALYTICS_ENDPOINT_URL` holds the full graph host. Unset it. |
| `ExpiredTokenException` / credential errors | Refresh the AWS credentials for the graph's account. |
| `refusing SHOWCASE_HOST=…` | Intended: loopback only. Tunnel with `ssh -L` instead. |
| Retrieval panels empty | Expected until retrievals are recorded (forward-only). |
| Scope runs empty | Episodes are not in the graph: set `NEPTUNE_MEMORY_EPISODE_STORAGE=graph` or `both` for the agents. |
| Port in use | `SHOWCASE_PORT=8901 bash integrations/showcase/run.sh` |

---

## File map

```
integrations/showcase/
  app.py               FastAPI server: cards, provenance, node/inspect, ratings
                       (read), moments, effort, graph explorer, scope runs, task
                       types, cost.
  scope_runs.py        Scope runs computed from Episodes (no graph writes).
  cost.py              The Cost tab's source extension point.
  usage.py             The Cost tab's source: agent usage from local telemetry.
  wiki.py              /wiki routes (read-only).
  run.sh               uvicorn launcher (loopback only).
  static/index.html    Main page (vanilla HTML/CSS/JS, no build step).
  static/wiki.html     Wiki page.
  static/graph.html    Graph explorer page.
  static/vendor/d3/    Pinned d3 build (third-party, ISC) and its LICENSE.
  README.md            This file.
```
