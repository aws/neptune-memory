# Agent identity and AgentRuns

An agent is an actor; a scope is what it works on. Without AgentAssume, a
pane's identity and scope come from environment variables and from files in
the folder the harness started in, so several panes in one folder look like
one agent, and one agent moving between projects looks like several.

This is **identity resolution and attribution, not authentication.** With
shared credentials the graph records who an agent says it is.

## Tools

| Tool | What it does |
|---|---|
| `AgentAssume(agent, scope="", model="")` | Binds THIS pane to an agent (an `actor/AG-...` id, an IRI, or a name; an unknown name mints a `prov:SoftwareAgent`) and optionally a scope (id, IRI or case-insensitive name) and a model id. Opens an `AgentRun`. |
| `AgentRelease()` | Closes the run and clears the pane's agent, scope and model. Local state is cleared only after the graph confirms `prov:endedAtTime`. |
| `SetModel(model)` | Closes the current run and opens a successor with the new model: a switch is two intervals. The new run is `prov:wasInformedBy` the old one. |

Runs are opened and closed **only** by these tools. Interactions and graph
Episodes written during a run link to it (`dcterms:isPartOf`) only while it is
open and part of the same Session.

## What a pane is

The terminal surface: `NEPTUNE_MEMORY_SURFACE_ID`, else `CMUX_SURFACE_ID`,
`TMUX_PANE`, `WEZTERM_PANE`, `ZELLIJ_PANE_ID`, `KITTY_WINDOW_ID`,
`ITERM_SESSION_ID`, `WT_SESSION`, `TERM_SESSION_ID`. The graph stores only an
HMAC of it (per-host secret in `~/.neptune-memory/surface-key`). With no
surface, nothing is pinned to a pane (`stuck: false`) but attribution still
works.

Per-pane files (mode 0600, folders 0700), under `~/.neptune-memory/`:
`pane-agent/`, `pane-scope/`, `pane-model/` (named by the surface fingerprint)
and `pane-agent-run/` (the active run, keyed on session and surface).
Override with `NEPTUNE_MEMORY_PANE_DIR` and `NEPTUNE_MEMORY_AGENT_RUN_DIR`.

## Run replacement

No harness reports the end of a session, so when a run starts in a scope it
closes only: the same pane's run; a plain-terminal run (no surface) of the
same session; or a stale run (no activity for `NEPTUNE_MEMORY_RUN_STALE_HOURS`,
default 12). A run from another pane that is still active is never closed.

## Where the binding is used

- **Scope** (hooks and the server): worker `NEPTUNE_MEMORY_SCOPE_ID`, then the
  pane's AgentAssume scope, then the folder's `neptune-memory-state/scope-id`.
- **Attribution:** graph writes are attributed to the pane's agent.
- **Rooms:** `RoomPost` and room feeds take the agent from the pane binding
  before the launcher's `agent-iri` file, so an assumed agent can post.
- **Hooks:** the prompt hook saves the active run and the bound agent, scope,
  model and harness with the prompt; the stop hook files the turn under that run.

## Cross-agent work through rooms

Each agent (or each pane of one agent) assumes its own identity, then posts to
a shared room with `RoomPost`; readers see who posted and from which scope.
Keep the real decisions in the owning scope and put IDs in the post.

## Running the server in Docker

Hooks run on the host and the server may run in a container, so both must see the
same pane files and the same terminal pane. A launcher that containerises the server
needs three things:

1. Bind-mount the host `~/.neptune-memory` and set `NEPTUNE_MEMORY_HOME` to the mount
   point. Bindings (mode 0600) and active-run pointers are then shared with the hooks.
   On Docker Desktop for Mac, files written by root in the container appear as the host
   user's, so no `--user` flag is needed; on native Linux pass `--user "$(id -u):$(id -g)"`.
2. Forward the surface variables (`CMUX_SURFACE_ID`, `TMUX_PANE`, `WEZTERM_PANE`,
   `ZELLIJ_PANE_ID`, `KITTY_WINDOW_ID`, `ITERM_SESSION_ID`, `WT_SESSION`,
   `TERM_SESSION_ID`, `NEPTUNE_MEMORY_SURFACE_ID`) with a bare `--env NAME`, so the
   server fingerprints the same pane as the hooks. Each harness starts its own server
   process, so the surface is fixed for the process.
3. Keep one per-host `surface-key` (it lives in that folder, so the mount does this).

A harness that strips the terminal's environment gives the server no pane. The tools
still work, but the run is keyed to the session and the bindings are not pane-scoped.

## Known limits

- A binding-write failure closes the new run and restores the previous
  bindings, but the run the new one replaced was already closed by the same
  mutation (graph first, bindings after).
- The pane files live on the machine running the MCP server. A server in a
  container needs the pane directory mounted and the surface variables passed
  in, or it will see no pane.
- Nothing authenticates the assumption (see above).
- After a harness (server) restart in the same pane the session id changes. The pane's
  agent and scope bindings persist, but the old run belongs to the old session, so
  interactions stay unlinked until the next `AgentAssume` or `SetModel` opens a run for
  the new session. `AgentRelease` still closes the old run: it finds the pane's open run
  by its surface fingerprint when the session pointer no longer matches.
- `AgentAssume` creates the Session node if it does not exist yet (a fresh server has
  none until its first Interaction), since a run is part of its session.
