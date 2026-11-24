# NeptuneMemory — Showcase UI

A local, read-mostly web UI over a **live** NeptuneMemory graph: learning
cards with provenance audit trails, a wiki view of every Constraint,
Procedure, Decision and Issue, a graph explorer, and scope runs (which
scopes each session worked on, in order). Everything shown comes from the
graph; nothing is generated or estimated.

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
| `NEPTUNE_MEMORY_AWS_PROFILE` | _(unset)_ | Named AWS profile, if you use one |
| `NEPTUNE_MEMORY_AGENT_NAME` | `showcase-wiki` | Agent identity for edits and ratings made in the UI |

> ⚠️ **No authentication, loopback only.** The server serves the whole graph
> and accepts ratings and wiki edits, which write to it with your AWS
> credentials. `run.sh` binds only to loopback, and the app refuses requests
> from other machines and cross-origin writes from web pages. To use it from
> another machine, tunnel: `ssh -L 8900:127.0.0.1:8900 <host>`. Do not widen
> the bind.
>
> Loopback is not a boundary between users of the same host: on a shared
> machine, any local user or process can read the graph and write to it
> through the server. Run it only on a machine you alone use. To share it with
> others, put an authenticated tunnel in front of it that admits only them,
> never a wider bind.

> ⚠️ Do not set `NEPTUNE_ANALYTICS_ENDPOINT_URL` to the full graph host: the
> `neptune-graph` client prepends the graph id itself, so the full host doubles
> the prefix (`g-xxx.g-xxx.<region>…`). `app.py` drops that value; a local
> endpoint (a test container) is kept.

---

## What the server writes

Viewing is read-only. The graph is written only when a person acts in the UI,
always through the production tools (full provenance: Interaction → agent
`showcase-wiki` → on behalf of the human):

| Action | Tool | Effect |
|--------|------|--------|
| Rate a card | `AnnotationCreate` | One `oa:Annotation` on the node |
| Edit a Procedure page | `ProcedureUpdate` | New version; previous kept |
| Edit a Constraint page | `ConstraintUpdate` | New version; previous kept |

Edits send the version the page was loaded at (`expected_version`); if someone
else changed the page since, the edit fails with `version_conflict` and
nothing is written.

There is no background writer. Nodes without a `dcterms:title` (Constraints,
Decisions and Issues usually have none: their content is a description or a
question) get a headline derived from their text when shown
(`_fallback_title()` in `app.py`).

---

## Pages and panels

| Path | What it shows |
|------|---------------|
| `/` (also `/v2`) | Analytics, scope runs, cost (placeholder), travel, moments, reuse, task types, cards, wiki, graph explorer |
| `/wiki` | Every Constraint, Procedure, Decision and Issue as a page; typed edges as links |
| `/graph` | Scoped subgraph explorer, animated over creation time |
| `/onboarding` | Not available in this build (see below) |

**Cards.** Constraints (🔥 incident → learning), IBIS Issues (🕵️ deliberation),
Decisions (⚖️) and Procedures (📋). Each card can expand its provenance trail
(who minted it, in which session, the ordered writes of that session) and
show the subgraph and the exact openCypher that built it.

**Retrieval panels** ("memory in action", cross-pollination, memory moments)
read `memory:injectionCount` and `memory:lastInjectedAt` (which the
`userPromptSubmit` hook updates when it injects a constraint) and
`memory:retrievedInto` (which nothing in this package writes yet, so
cross-pollination stays empty). Counts are forward-only and never back-dated.

**Scope runs.** A scope run is a stretch of one session's turns (Episodes)
that all belong to the same scope; a new scope run starts only when the
session's next turn is in a different scope. They show the order in which one
agent moved between projects in a session. Scope runs are computed by
`scope_runs.py` each time the page asks, from data the core already stores;
nothing is written and there is no run id:
- the Episode's `dcterms:isPartOf` edges give its scope and its session, and
  its `dcterms:created` orders the session's turns;
- the session's `prov:wasAttributedTo` edges give the agent and the person;
- the Episode's `memory:engine` gives the harness (`claude-code`, `kiro-v2`,
  `kiro-v3`), shown as recorded;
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
- Episodes written before `memory:engine` existed show "engine not recorded".

**Task types** counts Tasks and Bugs by their task-type tags (`dcterms:subject`
Concepts in the task-type facet). Tasks with no task-type tag count as
"(unclassified)". Interactive turns have no task, so they carry no task type.

**Cost** is a placeholder. This build has no cost source, so `/api/cost`
answers `available: false` and the tab says cost is not available. A cost
source is a function registered with `cost.register_provider()`; it receives
`window` and `scope_id` and returns a table of declared dimensions and metrics
(see the docstring in `cost.py`). The tab draws whatever dimensions and
metrics the source declares, so the form cost data takes is left to the
source.

**Onboarding** (harness health checks and folder seeding) needs the host and
seeding modules (`neptune_memory.hosts`, `neptune_memory.seeding`,
`neptune_memory.seed_sources`), which are not part of this package yet. The
page and its endpoints answer with that message (HTTP 501).

---

## HTTP API reference

| Endpoint | Returns |
|----------|---------|
| `GET /api/cards` | `{ graph, hero, counts, memory_in_action, cards[], timeline[], cypher_queries[] }` |
| `GET /api/provenance/{kind}/{local}` | `{ has_provenance, author, session, seq, trail[], episodes[] }` |
| `GET /api/node/{kind}/{local}` | `{ type, ref, fields[], relations[] }` — the detail drawer |
| `GET /api/inspect/{kind}/{local}?depth=2` | `{ ref, depth, graph_shape: {nodes[], edges[]}, cypher_queries[] }` |
| `POST /api/rate/{kind}/{local}` | body `{rating: 1–5, comment?}` → `{ ok, id, new_avg_rating, operator }` |
| `GET /api/annotations/{kind}/{local}` | `{ ref, ratings[] }` |
| `GET /api/moments` | `{ moments[], count }` |
| `GET /api/effort` | `{ procedures[], totals }` |
| `GET /api/crosspollination` | `{ edges[], cross_count, tracking }` |
| `GET /api/scopes` | `{ scopes[] }` |
| `GET /api/graph?scope=S-…` | `{ scope, nodes[], edges[], node_count, edge_count, truncated }` (empty without `scope`) |
| `GET /api/scope-runs?window=7d\|30d\|90d\|all` | `{ window, runs[], summary, note }` (default 30d) |
| `GET /api/scopes/{scope}/runs` | `{ scope_id, runs[], sample_size, note }` |
| `GET /api/task-types?scope_id=…` | `{ scope_id, total_tasks, classified_tasks, coverage, totals, by_scope, note }` |
| `GET /api/cost?window=today\|7d\|30d\|all&scope_id=…` | `{ window, scope_id, available, note, source, as_of, dimensions[], metrics[], rows[] }` |
| `GET /api/wiki/index`, `GET /api/wiki/page/{kind}/{local}` | Wiki sections; one page with links, backlinks and `version` |
| `POST /api/wiki/page/{kind}/{local}/edit` | body `{body, expected_version}`; procedure and constraint pages only |
| `GET /healthz` | `{ ok, graph }` |

---

## Troubleshooting

| Symptom | Cause / fix |
|---------|-------------|
| `showcase: no graph configured` | Set `NEPTUNE_GRAPH_ID`, or create `integrations/showcase/.graph`. |
| `EndpointConnectionError: …g-xxx.g-xxx.<region>…` | `NEPTUNE_ANALYTICS_ENDPOINT_URL` holds the full graph host. Unset it. |
| `ExpiredTokenException` / credential errors | Refresh the AWS credentials for the graph's account. |
| `refusing SHOWCASE_HOST=…` | Intended: loopback only. Tunnel with `ssh -L` instead. |
| Edit or rating fails with `cross-origin writes are refused` | Intended: the request came from a page on another origin. Open the UI at the address the server runs on. |
| Edit fails with `version_conflict` | The page changed since it was loaded. Reload and edit again. |
| Retrieval panels empty | Expected until retrievals are recorded (forward-only). |
| Scope runs empty | Episodes are not in the graph: set `NEPTUNE_MEMORY_EPISODE_STORAGE=graph` or `both` for the agents. |
| Port in use | `SHOWCASE_PORT=8901 bash integrations/showcase/run.sh` |

---

## File map

```
integrations/showcase/
  app.py               FastAPI server: cards, provenance, node/inspect, ratings,
                       moments, effort, graph explorer, scope runs, task types, cost.
  scope_runs.py        Scope runs computed from Episodes (no graph writes).
  cost.py              Cost placeholder and the cost-source extension point.
  wiki.py              /wiki routes; edits through ProcedureUpdate/ConstraintUpdate.
  run.sh               uvicorn launcher (loopback only).
  static/index-v2.html Main page (vanilla HTML/CSS/JS, no build step).
  static/wiki.html     Wiki page.
  static/graph.html    Graph explorer page.
  README.md            This file.
```
