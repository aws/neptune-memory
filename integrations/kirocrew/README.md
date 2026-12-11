# NeptuneMemory for KiroCrew

A KiroCrew App that adds NeptuneMemory as KiroCrew's **shared, cross-instance
memory tier**. KiroCrew's six local memory layers
(`docs/system-specs/modules/memory-skills-hooks.md`) are untouched; this adds the
one thing none of them can do, because all six are scoped to a single instance's
workspace — as KiroCrew's own RFCs record:

> Weights and preferences are per-workspace, like the rest of memory.
> — `docs/request-for-change/rfc-tips-kit.md`, listing cross-workspace and
> cross-instance learning as a non-goal

Every turn in a bound chat is captured as an Episode in a Neptune
Analytics graph, and every prompt in a bound chat is prefixed with that
scope's active constraints.

> **Lineage.** This integration was originally authored against MeshClaw, the
> pre-rebrand core. MeshClaw is now legacy and frozen, so this directory targets
> **KiroCrew only** — `kiro_crew` imports, `KIROCREW_*` environment variables,
> `~/.kiro/crew` paths — with no MeshClaw fallback anywhere.

---

## What it does

| Capability | Mechanism |
|---|---|
| **Context injection** | A `UserPromptSubmit` script hook prints the scope's constraint block on stdout. KiroCrew collects exit-0 stdout from that event and prepends it to the prompt as `[Hook context]`. |
| **Episode capture** | A `Stop` script hook pairs the response with the spooled prompt and pipes one episode document to `neptune-memory-capture`. |
| **Tool-call capture (off by default)** | `PreToolUse`/`PostToolUse` hooks spool the turn's tool calls, and Stop writes them as `ToolAction`s linked to the episode (content in S3). Opt in with **Capture tool calls as ToolActions** (`capture_tool_actions`). See below for why it is off. |
| **Agent-callable graph tools** | `neptune-memory-mcp` is registered as an MCP server behind a shim that resolves the session's scope before `exec`ing it. |
| **Scope binding + picker** | A **Memory scope** chip in the composer, beside the model and workspace pills, binding per chat or per KiroCrew folder. A dashboard page at **Apps → Neptune Memory** lists the graph's scopes as a read-only tree for sanity-checking the wiring. |
| **Maintenance** | Three jobs run from that page — point the AWS profile at an on-demand credential helper, pull + reinstall the checkout, or create the workspace from scratch — with a streaming log. Each starts with a preflight that lists every missing host prerequisite with its fix before changing anything. |
| **Edition commands** | An edition can add Command Bar commands, skills and backend routes to the app (`app_extensions()`); the public app adds none. See *Commands an edition adds*. |

Both hooks run as short-lived subprocesses per turn and **always exit 0** — a
non-zero exit from a `UserPromptSubmit` hook surfaces a warning to the user,
and exit 2 on a `PreToolUse` hook blocks the tool, so a memory subsystem must
never be able to interfere with a turn. Failures land in the app log instead.

---

## Install

### 1. Prerequisites

**Host tools.** Every Maintenance job starts with a preflight that checks what
that job needs, lists everything missing in one go with the command to fix it,
and stops before changing anything. The full set:

| Needed for | Tool | If missing |
|---|---|---|
| Fresh install, Update code, Update credentials | **Python 3.10–3.13** with `ensurepip` (3.12 recommended). 3.14 and later are **not** supported: `pip` refuses the package (`requires-python <3.14`), and Homebrew's `python3` is already newer than that. | Usually nothing: with no such Python on `PATH`, the job uses KiroCrew's own `uv` to install a uv-managed CPython 3.12 (once, about 70 MB, into `~/.local/share/uv/python`). That is how KiroCrew provisions Python for its own runtimes. If the download is blocked: macOS `brew install python@3.12`, AL2023 `sudo dnf install python3.12`, Debian/Ubuntu `sudo apt install python3.12 python3.12-venv`. |
| Fresh install, Update credentials | The credential helper your edition uses, and a current sign-in session for it | The preflight names the install and sign-in commands for the helper it checks. |
| Fresh install | `git` (cloning the App Store's copy) or your edition's workspace tool (no App Store copy) | `xcode-select --install` (macOS); the preflight names the workspace tool's install command |

The venv is never built on a Python that a KiroCrew or tool-manager update deletes:
the KiroCrew desktop app's bundled interpreter, or a tool manager's private
interpreter directory. A venv keeps pointing at its base interpreter, so it would
break at the next update. On macOS the bundled one also has no `ensurepip`.

**NeptuneMemory's three launchers on `PATH`** — `neptune-memory-context`,
`neptune-memory-capture`, `neptune-memory-mcp`:

```bash
cd /path/to/neptune-memory
bin/install-launchers          # installs to ~/.local/bin
```

Each one is reported as its own row by the app's status panel. A missing
launcher degrades that half of the app rather than erroring, so check the rows
rather than assuming.

**An AWS profile with graph access.** The app discovers it automatically from a
profile whose `credential_process` runs the edition's credential helper, or from an
older credential-refresh cron for that profile, so a machine that has been
through the NeptuneMemory installer usually needs no configuration. Otherwise set
the profile in the app's **Maintenance** section and run **Update credentials**.
It points the profile at the credential helper (see the top-level README,
*Multi-Account Credential Isolation*): AWS tools then run the helper whenever they need
credentials, so the app works again on the first call after you sign in again instead of
at the next cron tick. It also removes that profile's refresh cron line and
the static keys the cron wrote, which would otherwise shadow it.

> **Set the region in the app, not in the gateway's shell.** NeptuneMemory's
> graph client reads `NEPTUNE_GRAPH_REGION`, then `AWS_DEFAULT_REGION`, then
> uses us-east-1; it never reads `AWS_REGION`. The app sets
> `NEPTUNE_GRAPH_REGION` (and `AWS_REGION`) from **AWS region** in Graph
> connection, so entering the graph's region there is enough. A wrong region
> fails `GetGraph` with `AccessDeniedException` or `ResourceNotFoundException`
> **with the correct account id**, which reads like a permissions or graph-id
> problem. Before 2.53.0 the client read only `AWS_DEFAULT_REGION`, which the
> app never exports and drops when it inherits it, so the app could not reach
> a graph outside us-east-1.

**KiroCrew with the `contributes.sessionControls` capability.** The composer chip is the
only way to bind a scope, and it needs core support for app-contributed session
controls — both halves: the manifest slot in the core package
(`src/kiro_crew/apps/manifest.py`) and the host that renders it in the dashboard
(`website/`). On a KiroCrew without it the app installs and the Apps page works,
but no chip appears and nothing can be bound.

This is why `app.json` declares **no** `minKiroCrewVersion`. The seam has since
merged into KiroCrew (`contributes.sessionControls`, PR #7573), but a *release*
carrying it is what a floor would have to name, and naming one that has not
shipped would gate the app off entirely. The manifest gate is only applied when
the field is non-empty, so omitting it stays the honest and functional choice —
set a floor once a release contains the seam, and until then test the capability
instead of a version number.

A version number is not a reliable check here, so test the capability itself.
KiroCrew parses only the manifest fields it knows and silently drops the rest,
so if `sessionControls` survives the round trip through `/api/apps`, the slot is
supported — and if `statusPath` survives inside it, so is the chip's status
colour. Run this after step 2:

```bash
curl -s "http://127.0.0.1:5476/api/apps?token=$TOK" | python3 -c '
import json,sys
d=json.load(sys.stdin); apps = d if isinstance(d,list) else d.get("apps",[])
for a in apps:
    if a.get("name") == "neptune-memory":
        c = (a.get("manifest",{}).get("contributes",{}).get("sessionControls") or [{}])[0]
        print("slot supported:  ", bool(c))
        print("status supported:", "statusPath" in c)
'
```

### 2. Install and enable

```bash
kirocrew app install /path/to/neptune-memory/integrations/kirocrew

TOK=$(kirocrew token | grep -oE 'token=[^ ]+' | cut -d= -f2-)
curl -X POST "http://127.0.0.1:5476/api/apps/neptune-memory/enable?token=$TOK"
```

`install` validates `app.json`, copies the tree to
`~/.kiro/crew/apps/neptune-memory/`, and writes `installed.json`. There is no
build step: the UI ships as plain ESM resolved through the dashboard's import
map.

**Trust the app before enabling, or the enable is refused.** KiroCrew disables
third-party app execution by default, and this app is all execution — hooks, a
backend, an MCP shim. Without the grant, `install` warns
(`skipping executable resource registration`) and the enable fails
`400 blocked by execution policy`:

```bash
kirocrew config set agent.apps_trusted '["neptune-memory"]'
# no restart: the gateway re-reads the grant on its next reconcile tick (~15s)
```

Prefer that over `agent.apps_allow_third_party=true`, which grants execution to
**every** third-party app rather than this one. KiroCrew (0.8.0.6+) reads
`apps_trusted` fresh on every check, and its hook reconciler loads an enabled app
that was refused for trust once the grant appears, so no gateway restart is
needed. (Verified from KiroCrew source, `apps/execution.py` and
`apps/hook_reconcile.py`; if an enable is still refused right after the
grant, wait one reconcile tick and retry.)

**Enable over HTTP, not `kirocrew app enable`.** The CLI only flips the on-disk
flag. The wiring — two script hooks, the MCP registration, the app's routes —
runs in `on_startup` *inside the gateway*, so it executes on the HTTP endpoint
or at the next gateway boot. An app enabled by CLI alone looks installed and
captures nothing.

**The script hooks reach the live store during the enable call.**
In-gateway, `install_hooks` registers them through the live `ScriptHookStore`'s
public `create`/`delete` API, the same path the dashboard's hook editor uses,
which also persists `hooks.json`. The swap is all-or-nothing: the new hooks
are created before the old ones are deleted, and a failed create rolls back.
If it fails, the app reports a degraded health warning ("script hooks not
registered in the live store") and keeps whatever generation of our hooks was
there before. No fallback `hooks.json` is written (the live store would
overwrite it), so on a first install nothing is registered and a restart does
not help: fix the cause in `nm-kirocrew.log` and click **Re-wire**.

### 3. Verify

```bash
TOK=$(kirocrew token | grep -oE 'token=[^ ]+' | cut -d= -f2-)
B=http://127.0.0.1:5476/api/apps/neptune-memory

# Every doctor row, including each launcher and the graph connection
curl -s "$B/status?token=$TOK" | python3 -m json.tool

# The graph is actually reachable from the gateway
curl -s "$B/scopes?token=$TOK" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["scopes"]), "scopes")'

# The hooks are in the gateway's LIVE store — not just in hooks.json
curl -s "http://127.0.0.1:5476/api/hooks?token=$TOK" \
  | python3 -c 'import json,sys; [print(h["event"], h["name"]) for h in json.load(sys.stdin)["hooks"]]'
```

That last check matters. KiroCrew builds its script-hook store at startup, keeps
hooks in memory, and writes that in-memory set back over `hooks.json` after
every hook event — so a hook present in the file but absent from the live store
is deleted by the first turn. `/api/hooks` reads the live store.

Then open a chat, click the **Memory scope** chip in the composer, and pick a
scope. The chip turns green once one is in effect, and its tooltip names the
scope and whether it came from this chat or from the folder.

### 4. Upgrade

KiroCrew runs a copy of this directory under `~/.kiro/crew/apps/neptune-memory`;
`kirocrew app install` refuses an installed app. Run **Update code** (Maintenance):
it pulls the checkout and syncs `integrations/kirocrew` over the copy, keeping
`data/` and the gateway's files; hooks reload within ~15s, no restart. If the log
says app.json changed a section KiroCrew registers on enable (skills, contributes,
notifications, ...), turn the app off and on: `kirocrew app disable neptune-memory`,
then `kirocrew app enable neptune-memory`. A permissions or grants change is never
synced; it needs your consent:

```bash
kirocrew app update neptune-memory --source /path/to/.../integrations/kirocrew
# If refused: uninstall, then install from the directory (data/ is kept without --purge-data).
```

### Repair agent MCP entries already on disk

`bin/nm-repair-agent-mcp` exists because damage already shipped: **17 of the 104 configs
in `~/.kiro/agents` carry `NM_KIROCREW_DATA_DIR=/tmp/pytest-…`, naming a directory that
does not exist, plus an `args[0]` shim path from a deleted checkout** — so **no**
KiroCrew-managed agent can start the NeptuneMemory MCP server. That includes
`kirocrew-lite`, which is what a cron with no explicit `agent` runs. The installer now
refuses to *write* an entry that cannot start, and `repair_agent_mcp` restores an entry an agent
manager dropped; neither removes damage that is already there. This is the tool for that, once.

```bash
integrations/kirocrew/bin/nm-repair-agent-mcp            # dry run — the DEFAULT
integrations/kirocrew/bin/nm-repair-agent-mcp --apply    # the only path that writes
```

`--apply` is explicit, and every file it rewrites is backed up first — beside the original
as `<name>.json.nm-bak-<timestamp>`, mode 0600. Beside it, because the app's data dir is
one of the things being repaired and may not exist at all; and named outside the `*.json`
glob that kiro-cli, agent managers and the gateway read, so a backup can never load as an agent.
**They are safe to delete once the agents start** — nothing reads them.

An entry is repaired when a startable replacement exists and **removed** when one does
not: a declared server that cannot start is worse than an absent one, because kiro-cli
reports a failed MCP at every launch and KiroCrew quarantines it. A config with no
`neptune-memory` entry is left exactly as it is — adding one is the installer's job.

### Second instance

Everything is per-instance. Point `KIROCREW_HOME` and `KIROCREW_PORT` at the
target and the app follows, including its data dir:

```bash
KIROCREW_HOME=~/.kiro/crew-dev KIROCREW_PORT=5477 kirocrew app install .../integrations/kirocrew
```

The app resolves its data dir from `NM_KIROCREW_DATA_DIR`
(`<config>/apps/<name>/data`), falling back to `KIROCREW_HOME`. It deliberately
does **not** read `KIROCREW_CONFIG_DIR` — KiroCrew has no such variable, and
assuming it did once made a dev gateway write its hooks and MCP registration
into a production `~/.kiro/crew`.

### Uninstall

```bash
kirocrew app uninstall neptune-memory
```

Teardown reads the app's own install ledger and removes only what that inventory names —
nothing in KiroCrew records ownership of a `ScriptHook`, a per-agent `mcpServers` entry or
a `resources[]` glob, so re-deriving the list would be a guess. Hooks come off **first**,
because `repair_agent_mcp` fires from the `UserPromptSubmit` hook and would re-add the
per-agent MCP entries if the hook outlived them. Every other hook is left untouched.
Bindings and app state under `~/.kiro/crew/apps/neptune-memory/data/` go with the app
directory. One shared `unwire` serves both exits (`on_shutdown` and `setup.onUninstall`),
because four platform teardown paths disagree about which of them fires — treat
"`on_shutdown` may never run" as the design assumption.

Disabling the app, or revoking its trust, also stops the graph's worker supervisor:
workers already running finish their task, and queued tasks wait for the next enable,
which starts the supervisor again. A gateway restart or an app update runs the same
`on_shutdown` and leaves the supervisor running. **Update code** restarts it on the new
code when the pull moved the checkout: running tasks finish first (up to 10 minutes),
and the job log says so. Uninstall stops it with the other host sidecars.

> **Know this before running it:** uninstall does NOTHING to graph state, by design and by fact — there are zero AWS calls in the entire teardown chain. Graph cleanup is a separate, explicitly confirmed action.

`unwire(purge_graph=True)` returns the recorded graph and S3 effects as a *plan* and
executes nothing, mirroring how the platform demands `purge_data: true` for anything
destructive. There is no `keep_graph` flag, because not opting in already means keep.

---

## Architecture

```
                      ┌─────────────── KiroCrew gateway ───────────────┐
  dashboard page ───► │ backend/routes.py   9 routes under             │
  (ui/dist/page.mjs)  │                     /api/apps/neptune-memory/  │
                      │ backend/hooks.py    on_startup / on_shutdown   │
                      │        └─► nmcore/wiring.py                    │
                      │              ├─► ~/.kiro/crew/hooks.json        │
                      │              └─► ~/.kiro/crew/mcp.json          │
                      └───────┬────────────────────────────────────────┘
                              │ rebuild_agent_config()
                              ▼
                    ~/.kiro/agents/kirocrew.json   (includeMcpJson: false)
                              │
        ┌─────────────────────┼──────────────────────────┐
        ▼                     ▼                          ▼
  UserPromptSubmit         Stop                    kiro-cli session
  bin/nm-kirocrew-hook  bin/nm-kirocrew-hook   bin/nm-kirocrew-mcp-shim
        │                     │                          │
        │ stdout →            │ stdin →                  │ execve →
  neptune-memory-context  neptune-memory-capture   neptune-memory-mcp
```

`nmcore/` is shared by all three processes and is **pure stdlib on purpose**:
two of them are subprocesses spawned with a scrubbed environment, so importing
`kiro_crew` there would not resolve.

### Scope resolution

Precedence, most specific first: **chat → KiroCrew folder → nothing**.

There is no third level. No instance default, no workspace fallback: an unbound
chat has no scope — nothing is injected into it and nothing is captured. Both
hook halves exit silently (no spool, no log line). A default would quietly file
every conversation under one scope, and capturing unscoped wrote episodes that
were injected nowhere; binding a chat (or its folder) is the opt-in.

A binding may be the sentinel `"none"`, meaning *explicitly nothing* rather than
*not set*. That distinction is what lets one chat opt out of its folder's scope —
deleting its binding would just let the folder apply again. The sentinel is also
the **capture exclusion**: an explicitly-off chat (or a chat inheriting a
folder's `"none"`) has nothing injected AND nothing captured — its conversations
never leave the host, checked fresh at every Stop so an opt-out takes effect on
the turn it is made with no stale window. A merely-unbound chat behaves the
same for capture and injection. The chat keeps its graph tools either way —
only its own words stop leaving.

**NeptuneMemory agents only** (`nm_agents_only`, off by default) opts every
other agent out. On, an agent whose name does not start with `NeptuneMemory`
gets no `neptune-memory` MCP entry (in its `~/.kiro/agents` config or in crew
`mcp.json`, which reaches `kirocrew.json`), no context injection and no capture,
even when its chat is bound. The hook reads the chat's agent from KiroCrew's
`session_map.json` and kiro-cli's `~/.kiro/sessions/cli/<sid>.json`; an agent it
cannot identify is treated as opted out. Saving the setting rewires the MCP
entries at once; sessions already running keep their tools until restarted.

**Capture tool calls as ToolActions** (`capture_tool_actions`, off by default)
adds each turn's tool calls to its episode as `ToolAction` nodes. It is off
because KiroCrew's `PostToolUse` payload carries only a display title and the
output (cut at 2,000 chars) — no `tool_name`, `tool_input` or `tool_call_id` —
so the records add S3 writes and a per-turn spool for little information. Off,
the tool hooks stay registered but write nothing to disk, and Stop attaches no
tool events; episodes are unaffected. The setting latches off like the capture
exclusions: it must be on when the prompt is submitted and still on at Stop.

Orthogonal to the binding is **private mode** — the one-way valve, matching the
KiRoom plugin's capture-only exclusions. A private chat KEEPS its
scope: context is injected (with a "capture is off" notice so the agent never
claims the exchange was saved), graph tools read and write normally, and only
its own conversations stop leaving. The latch is asymmetric on purpose: an
opt-out covers the turn in flight, while a mid-turn opt-IN does not re-capture
it — a prompt submitted under a "not recorded" promise stays unrecorded.
Toggled per chat from the chip (**Private**),
carried folder-wide by **Apply to folder**, and stored as a parallel `private`
map in the bindings — a per-chat `false` is an explicit "record here" against a
private folder, the same shape as `"none"` against a folder scope. Three modes,
then: **bound** (read + record), **private** (read, don't record), **off**
(neither).

A **folder** is a KiroCrew folder id: a dashboard grouping with its own
identifier, **not a directory**. Every chat in an instance can share one working
directory (`project_dir` is routinely empty), so a directory cannot tell two
folders apart. Directory-keyed bindings from an earlier version are dropped on
load rather than migrated — there is no correct folder to migrate one to.

Folder identity comes from the dashboard, which knows a slot's `folder_id`
immediately. It cannot come from the gateway: KiroCrew writes a session's entry
in `session_map.json` only when the agent session is created (during the chat's
first turn), and a hook payload's `cwd` is `os.getcwd()` of the **gateway**,
identical for every session.

The scope is captured **at prompt time** and carried in the spool, so a rebind
mid-turn cannot file the episode under a scope the agent never read.

### Why the MCP shim exists

KiroCrew renders **one** agent config that every chat slot and every sub-agent
reads, so an MCP server's `env` block there is instance-wide — there is no
per-session env hook (KiRoom's `sessionMcp.setEnv` had one). The shim finds
the session it was launched for, resolves the scope, and `execve`s the real
server — no supervisor, no extra RSS.

**Finding the session.** The shim reads `KIROCREW_SESSION_LABEL` first. The
shim's entry opts into it with `"x-kirocrew-session-label": true`
([kirodotdev/KiroCrew#24002](https://github.com/kirodotdev/KiroCrew/pull/24002)),
and KiroCrew then starts the server with the key of the session it was started
for. The app writes the marker only when the gateway's KiroCrew implements it
(recorded in `interpreter.json` at startup), because an older KiroCrew's KAS
projection forwards unknown entry keys to the backend. KiroCrew leaves the
label off where it keeps a declaration native: on kiro-cli that includes an
`env` value holding a `${VAR}` reference, which this entry has (the sandbox
pass-through variables), so for now the label arrives on KAS only. A
sub-agent's label (`subagent:<id>`) is ignored: KiroCrew's hook events for a
sub-agent carry the spawning session as `parent_session_key`, which the capture
hook prefers, so its turns are captured under the parent, and the pid mapping
below names the parent too.

Without a label: KiroCrew puts `KIROCREW_SESSION_KEY` only into the
environment of its own managed MCP servers; this agent-config server never
gets it (measured 2026-10-25 on every live server). KiroCrew does write a
signed `~/.kiro/crew/session_pid_<pid>.txt` for each kiro-cli process, but per
turn, so a new process has already started its MCP servers before the mapping
exists. The shim runs under KiroCrew's own interpreter and asks KiroCrew's
identity ladder (`kiro_crew.mcp_caller.resolve_own_identity`, the one
kirocrew-core uses), falling back to the env var outside that interpreter. In
practice it finds the key only when a server restarts inside a live session; a
first launch mints its own id.

**Session identity (USI).** The server refuses to start without
`{cwd}/neptune-memory-state/session-id`, and every session's server runs in the
same gateway workspace, so the shim gives each session its own run directory,
`{data_dir}/mcp-run/s-{id}/`, writes the session file there through
NeptuneMemory's one writer (`nm-run-state`, loaded from the server's install)
and starts the server in it. With a session key the id is the shared
`derive_session_id(key)`, the same id the capture hook derives from its
payload's session key (`parent_session_key`, else `session_key`), so the
server's writes and the chat's turns are one session; without one, each launch mints its own (never shared, but not joined
to the chat's turns). Each server registers its pid
under the run dir's `pids/`; a run dir is pruned once none of its servers is
alive and it has been idle for 24 hours. Preparing, entering and pruning
run dirs happen under one lock (`mcp-run/.lock`), so a prune cannot remove a dir
another launch is entering; a launch that cannot get the lock within 10 s
proceeds unlocked and logs it. KiroCrew runs MCP servers in the host pid
namespace, so the pid check sees every live server. If the run dir cannot be prepared the
shim exits 1 with the reason on stderr (shown in the dashboard's MCP panel)
rather than start the server in the shared workspace; an install without
`neptune_memory/session_identity.py` (pre-USI) is started in place as before.
The install is `NEPTUNE_MEMORY_HOME` if set, else the launcher's real path, else
the checkout this app manages; if none has the module the stderr message says
to set `NEPTUNE_MEMORY_HOME`. The server's audit `cwd`
and file names therefore name its run dir, not the workspace.

**The shim must never be pooled.** KiroCrew's shared MCP gateway pools one
backend per PoolKey across concurrent sessions; a server whose scope is
per-session would leak one workspace's memory into another's. Pooling is
opt-in, so the app simply never sets `poolable: true` — there is a test
asserting the registered entry does not carry it.

---

## The dashboard page

**Apps → Neptune Memory**, eight cards top to bottom:

1. **Status** — one row per dependency (three CLIs, graph id, profile, checkout,
   bindings) with `Re-wire` and `Refresh`.
2. **MCP servers** — the wiring surface. One global selection: a checked server
   is wired into every NeptuneMemory agent config and kept there (a package
   update that rewrites the agents is repaired on the next turn); unchecking
   removes exactly what this app wired. Three tiers — the two **built-ins**
   (`neptune-memory`, `kirocrew-core`, reported with how many agent configs
   actually carry them), the **known** catalog servers, and servers **already
   on this host**, which selecting ADOPTS into the agent configs from the
   host's own entry. An *Add a custom server* form registers one this host does
   not have yet: it probes the server once, wires it, and refuses an env VALUE
   outright — names only.
3. **Getting started** — a short guide, not a wizard. A command an edition adds
   to the Command Bar gets a step that names it and Ctrl+K.
4. **Scopes** — the graph's scopes as a filterable tree (roots and nesting from
   the `parent` field), with scopes bound by any chat or folder marked `in use`.
   **Read-only**: clicking a scope changes no setting. It is a sanity check that
   the app is wired to the graph, not a binding surface — binding is per chat and
   belongs where the chat is.
5. **Graph connection** — graph id, profile, region, episode storage, and the
   two feature switches. Under the region field a warning appears when the
   NeptuneMemory agent configs for this graph name another region than the
   app uses (with no region chosen the app uses us-east-1): app sessions and
   CLI sessions would then reach different regions.
6. **Maintenance** — account / role / install path, then **Update credentials**,
   **Update code**, **Fresh install**, each behind a confirmation that names
   every side effect, with a live job log and `Cancel`.
7. **Backfill language model** — the Bedrock model the backfill reads with:
   `construer_model_id` (a US regional inference profile id,
   `us.<vendor>.<model>`), `construer_account` (the 12-digit account Bedrock
   is approved in), `construer_region` (a US region; empty uses `aws_region`
   when that is a US region, else us-west-2)
   and `construal_concurrency` (model calls per task at once, 1 to 4; empty
   means 1). The save refuses any value the backfill itself would refuse and
   stores nothing from that request. An unchanged field is not sent, and an
   emptied one is removed from `config.json`. Until a model id and an account
   are set, every backfill stops with `[config]`. `construer_max_tokens` has
   no field; set it in `config.json` by hand.
8. **Activity log** — the tail of the app log, where hook failures land.

Every save merges over `config.json`: a key the save does not carry, and any
key the app does not manage, stays as it is in the file.

## The composer chip

**Memory scope**, beside the model and workspace pills, contributed through the
core's `contributes.sessionControls` slot. This is where binding happens:

- picking a scope from the nested tree binds **this chat**;
- **Apply scope to folder** applies it to every chat in the chat's KiroCrew
  folder, clearing their own bindings so they actually follow it — a folder
  binding loses to a per-chat one, so leaving those in place would bind the
  folder and change nothing observable;
- **Turn off here** records an explicit opt-out for this chat alone;
- **Follow folder** drops this chat's own setting, in either direction.

There is no separate "unbind the folder" control: **Apply** carries whatever the
chat resolves to, including an opt-out, so turning off here and then applying
turns the folder off. The two controls compose.

The chip is tinted with `--ok` whenever a scope is in effect, and its tooltip
names the scope and whether it came from this chat or the folder. That state
arrives over the manifest's `statusPath`, polled by the dashboard — without it a
control can only report anything once its module is lazily imported on first
click, so a bound scope would look unset until you went looking for it.

Two deliberate differences from the KiRoom plugin's UI:

- **No top-bar chip.** KiroCrew's App Kit has no top-bar indicator capability
  (KiRoom's plugin API did), so the sidebar entry is the only ambient surface.
  Health still reaches the App Store card via the gateway's degraded status.
- **The confirmation is an in-page `role="alertdialog"`**, not
  `window.confirm` — it can enumerate every side effect, which a native dialog
  cannot. (KiRoom needed this for a different reason: `confirm()` is a silent
  no-op inside its sandboxed plugin iframe.)

---

## Commands an edition adds

The public app declares the backfill v2 commands and the bootstrap skill
(see "Bootstrapping a project"). An edition adds
its own through `EditionContext.app_extensions()` (contract 4): Command Bar
records, skill directories relative to the app, and backend routes. On every
enable `on_startup` merges the commands into KiroCrew's installed copy of the
manifest (`~/.kiro/crew/apps/neptune-memory/app.json`, the only copy it ever
writes; KiroCrew reads commands from there and has no runtime registration),
links the skills the way KiroCrew links a declared skill, and
`register_routes` declares the routes unless one collides with the app's own
or a path KiroCrew core owns. The page's getting-started guide gives each
command a step. The edition comes from the NeptuneMemory checkout the app is
paired with; an edition whose companion does not load adds nothing and the
health report says why. See `nmcore/extensions.py`.

## Credential handling: notes for developers

Adapted from the developer notes on GitHub PR 4.

- **The default setup is unchanged.** `bin/setup` works as before with any
  standard AWS credential source: environment variables, a named profile,
  SSO, `credential_process`, or a container or instance role.
- **Host-specific credential handling lives in the edition, not the core.**
  The core asks the edition through `EditionContext` (contract 6). An
  edition that supports a host whose credentials file is filled by another
  process after start names it in `credential_session` (`path_part`,
  `child_env`, `refresh_needs`). The core decides in one place whether that
  file is in use (`plugins.session_file_in_use`), and the server, the
  worker and this app all use that answer.
- **This app forwards the edition's variables.** The scope shim passes
  `nmcore.passthrough_env()`: the standard AWS file variables plus the
  edition's `credential_session.child_env`. The doctor's `aws_credentials`
  row is the edition's answer: `host_tooling()["credentials_check"](cfg,
  root)` returns `{ok, detail}`, and this app loads no helper file. The
  public edition has no check, so the row is "not checked".
- **Core and companion must agree on the contract.** A companion declares
  `contract_version` in its own class. A mismatch refuses to start and says
  which side to update; re-running `bin/setup` from one checkout deploys
  both halves together.
- **Testing.** Core tests use the stub companion in `test/edition_contract/`
  (`stub_companion.installed()` makes it the current edition for a block).
  A companion carries its own tests.
## Bootstrapping a project

Everything above binds a chat to a scope that **already exists**. Bootstrap is how the
scope, the sources behind it and the first fill of the graph come to exist. It runs
**Backfill v2**: an agent interviews a person in a dashboard chat, records the answers,
registers the sources, pins the project's procedure and hands the initial backfill to the
background worker. The method itself is `BACKFILL-v2.md` (deployed by `bin/setup` as the
`neptune-memory-backfill-v2` skill); every write goes through
`~/.local/bin/neptune-memory-backfill`.

One project is one NeptuneMemory **Scope** in a graph shared with every other project, so
every read, every count and every write is scope-filtered or it is wrong. A project is
partitioned by its `project_key` (`^[A-Za-z][A-Za-z0-9_-]{1,48}$`), one key per project
forever.

### The Ctrl+K commands

| Command | SOP it follows | Outcome |
|---|---|---|
| “Bootstrap a project into NeptuneMemory” (`bootstrap-project-v2`) | `sops/backfill-v2/bootstrap-project.sop.md` | answers recorded, sources registered, the procedure pinned, the backfill handed to the background worker by `neptune-memory-backfill step --project <project_key>`; the chat ends with the status line and a short closing note, and creates no jobs |
| “Enable scheduled sync for a project” (`enable-sync-v2`) | `sops/backfill-v2/enable-sync.sop.md` | the owner's old jobs removed, then the daily sync job `nm-<project_key>-sync` (made, or updated in place), and the `nm-<project_key>-weekly-report` job after the owner's yes in that chat and a named report channel |
| “Create a memory graph” (`create-memory-graph`) | `sops/create-graph.sop.md` | the Neptune Analytics graph itself, created with consent, and this install pointed at it |

The two backfill prompts read `sops/backfill-v2/INDEX.md` first. In a KiroCrew chat the
shell has no session file, so each has the agent call `ServerVersion` once and pass
`--session <session_id>` to its `register`, `pin` and `record-answers` commands:
all three for the bootstrap, and every `record-answers` command for enable-sync.

### The bootstrap

1. **Name and preflight.** The agent asks the project's name, then runs
   `neptune-memory-project preflight` (`"caller": "backfill-v2"`) with the key and that
   name. It says whether the key or name is already in use (and asks which project the
   owner means when it is), and lists the `human_steps[]` only a person can do (a
   sign-in, an `aws sts get-caller-identity` check). Those are shown verbatim and never attempted.
2. **Interview.** The agent asks only the questions in `resources/interview.json`, in their
   written words, and records each answer with `record-answers`. Answered is final: a
   changed answer is recorded with `--supersede`.
3. **Register.** One `register` per source the owner confirmed. Every source is a GitHub
   repository: its commits are read with `git`, and its pull requests and issues with the
   `gh` CLI. No other source family is supported.
4. **Start.** One start question shows the plan of what will be read. After the owner's yes,
   `pin` renders and pins the project's procedure, and the directive
   `neptune-memory-backfill step --project <project_key>` hands the run to the background
   worker. Nothing more is asked; the chat ends with the status line and a note that
   no daily job runs until “Enable scheduled sync for a project” makes one, and that
   uninstalling the app leaves the graph untouched.

`neptune-memory-backfill status --project <project_key>` says where the run stands, and
`--diagnose` names what a paused source needs. It answers in seconds: the run, each source's
step and the items read so far come first; it checks that every item was saved in full only
when a source's reading step has finished and the run has not ended (`--coverage` checks
now). The page's Status button shows the same, plus each step of the run with its state
and outcome (why a step is blocked), and keeps what status printed if it runs out of time.
The page's **Project key** is a list of this computer's backfill projects, read when the
page opens (`status --list-projects --json`, two graph reads) and grouped by the newest
run's steps: in progress (a step queued or running), needs attention (a step blocked or
failed, with the first words of why, or the run stopped by hand) and completed (every step
done). If the list cannot be read, the page says why and still lists this computer's keys.
After Status, a **Retry** button appears for each source status says is paused on a step
whose fix is `settle --retry` (not a torn node, a sign-in, or a running, done or
stopped-by-hand source). It asks first, showing the held item, why it stopped and the
SOP's warning that a retry without a fix fails the same way; then the app checks status
again, runs `settle --retry <source>` for that source only, and shows its answer and the
new status. The **backfill** notification channel
(`neptune-memory.backfill`) posts when a run starts, when each source is done or paused,
and when the run ends.

**There is no bootstrap wizard.** What the page carries instead is the **MCP servers**
card — the one thing the graph cannot hold, which servers this install's agents read
through — plus a short guide pointing at the Ctrl+K commands. The wiring is GLOBAL, not
per project: agent configs are host-global, so a per-project selection only ever pretended
to scope, and two projects deselecting the same server once cost each other their wiring.
The card writes exactly three: it wires the selection (`POST /mcp/servers`), it registers a
server this host does not have yet (`POST /mcp/servers/custom`), and the autonomy consent
goes in this install's config (`PUT /settings`).

### Keeping a project current

“Enable scheduled sync for a project” makes the **daily sync job**, `nm-<project_key>-sync`:
a KiroCrew *command* job, so no assistant runs and no language
model turn is spent. Every day at 03:00 UTC (plus KiroCrew's spread of up to an hour) it
runs, with `timeout=1800` (room past the server's 600 s decomposition await):

```bash
~/.local/bin/neptune-memory-backfill step --project <project_key> --scheduled
```

KiroCrew counts a non-zero exit as a failed run and, by its default (the job passes no
`auto_pause_after_failures`), pauses a job after five in a row. `--scheduled` therefore
turns the outcomes that wait for a person into exit 0: exit 3 (the background worker down
or too old, no source on, a run paused) and exit 4 (a sign-in failed) file one owner notice
a day per cause on the **backfill** channel; for a worker that is down or too old the
notice is the step's own line, since `status` names no next step for it. A project its
owner paused exits 0 with no notice. A missing or expired go-ahead (exit 2) exits 0 with a
daily `sync-consent` notice naming "Bootstrap a project into NeptuneMemory", so the job goes
on by itself once it is given again. Exit 1 (an error) and every other exit 2 (a project
still on the earlier backfill) stay failures, and the five-in-a-row pause is the alarm for
them. The local status file's `last_scheduled_attempt` keeps the terminal exit, with verb
`step --scheduled`; only the job writes it (`last_sync_attempt` records the last command
that writes one, `status` included). The job needs the background worker on this computer; `step` never
starts one. The SOP reads `status --project <project_key> --sync-job` first and, when this
computer already has the job, updates its agent and timeout in place with `cron_update`
(keeping the schedule the owner may have changed) instead of making a second one (KiroCrew
lets a chat change only the jobs it made, and `cron_update` changes neither a job's command
nor whether it is paused: a job made in another chat, one with another command, or one
KiroCrew paused is left for the owner in the Schedule view). A project with no selection
file on this computer is found through its pin in the graph; when that lookup itself fails
on a sign-in, no scope is known, no notice can be filed, and the exit 4 stands, so the
job's failure shows. `status --diagnose` says
`sync-not-armed` while a v2 project has no enabled `nm-<project_key>-sync` here, and names a
still-enabled `nm-<project_key>-daily-sync` of the earlier backfill.

A command job gets the gateway's environment and runs in KiroCrew's `cc` sandbox, which
hides the AWS directory except its `config` file, and other sign-in files;
`step` fills the graph id, region and AWS profile from the app's `config.json` as in a
terminal, so a `credential_process` profile resolves while its credential process can still
vend without the hidden files. When it cannot, the run is a sign-in failure: exit 0 and the
sign-in notice.

A person can still sync now by running the directive (or asking the assistant to run
`sops/backfill-v2/daily-sync.sop.md`, which runs it):

```bash
~/.local/bin/neptune-memory-backfill step --project <project_key>
```

The optional weekly report is the other job, made by “Enable scheduled sync for a project” in
an attended chat with `cron_add` on KiroCrew's own `kirocrew-cron` server. Its message
carries the project's `scope_id`, `project_key`, `graph_id` and report channel verbatim
(a cron run holds no scope binding) and runs `sops/backfill-v2/weekly-report.sop.md` on
the primary `NeptuneMemory` agent. The agent is named explicitly: an empty `agent` falls
back to `~/.kiro/agents/kirocrew.json`, a config any user can edit.

**Ownership:** `cron_add` sets no `created_by`, so each job is the PROJECT's, not the
app's — uninstalling the app does not remove it; the Schedule view does. The owner
switches on auto approval for it in the Schedule view, or each weekly run waits on every
tool approval.

### The skill folder

`app.json`'s `skills[]` entry links `skills/neptune-memory-bootstrap` into the crew skills
directory, so the SOPs land at a stable path a cron message can name
(`~/.kiro/crew/skills/neptune-memory-bootstrap/`). The v2 SOPs are under
`sops/backfill-v2/`, with the interview in `resources/interview.json`. The directory name
*is* the runtime path — renaming it moves every file a cron message points at — so a test
asserts every SOP path in every prompt is shipped.

`_register_skills` makes two links per skill: the flat one above and a namespaced
`skills/neptune-memory/neptune-memory-bootstrap/`. The flat one is the path to name — it is
the only level the skill scanner reads, and it is what the cron messages use.


---

## Findings from the live bring-up

Five contract mistakes, each now covered by a test:

1. **The graph's region must reach `graph.py`.** The graph's control-plane
   endpoint is regional (`g-<id>.us-east-1.neptune-graph.amazonaws.com`).
   Until 2.53.0 every client in `graph.py` read only `AWS_DEFAULT_REGION`
   (default us-east-1), so a graph elsewhere failed `GetGraph` — *with the
   correct account id in the message*, so it read like a permissions or
   graph-id problem. Fixed in: `graph.py` reads
   `NEPTUNE_GRAPH_REGION` first, and the app exports it from its own
   `aws_region` setting.
2. **`PUT /config` is shadowed.** KiroCrew core already owns
   `GET/PUT /api/apps/{name}/config`, and its route table dispatches to the
   first match, so an app route on that path never runs and its validation is
   silently skipped. This app uses `PUT /settings`.
3. **Relative imports break in app modules.** The loader imports
   `backend/routes.py` under a synthetic module name containing a hyphen, so
   `from . import wiring` fails with
   `No module named '_kirocrew_app_neptune-memory'`. Shared code lives in
   `nmcore/` and is imported absolutely.
4. **Capture field names.** The CLI requires `prompt` **and**
   `assistant_response` (both non-empty), and the scope arrives as `binding`,
   not `scope_id`. Anything else exits 2.
5. **The agents-dir fingerprint needed size, not just mtime.** `repair_agent_mcp`
   skips its work when the agents directory looks unchanged, and the fingerprint
   compared `st_mtime` at millisecond precision. A filesystem can hand several
   consecutive writes one timestamp — measured on this host's tmpdir: four
   writes, one distinct value at `.3f` — so an agent manager's rewrite landing in the same
   millisecond as our own install was invisible and the repair was skipped. The
   fingerprint now includes total size, which `stat()` already returns, so it
   costs nothing. This surfaced as a **flaky test** (failing 3 of 8 runs before
   the fix, 0 of 25 after) rather than as a field report, which is the only
   reason it was found.

Operational note: in the gateway, `nmcore` is re-imported fresh on every app
load (`backend/_nm.py`), and KiroCrew reloads the app when its hook signature
changes (`backend/hooks.py`, `backend/routes.py`, the app version or
`.app_secret`). A reinstall (`kirocrew app install`) changes `.app_secret`, so it
reloads. Copying only `nmcore/` over an installed app does NOT, and neither does
the Maintenance **Update** job (git pull + `bin/setup`) on a linked/dev install:
the gateway keeps the nmcore it loaded while the hook and shim, fresh
subprocesses per turn, run the new one. The doctor check `nmcore_current`
reports that skew (`loaded <hash> != on disk <hash>`); Re-wire or reinstall to
clear it. A reload is deferred while a Maintenance job is running, so the job
never mixes two generations of nmcore.

Hook swaps: Enable/Re-wire creates the new hooks before deleting the old ones,
so for a moment (or until the next Re-wire, after a crash in that window) both
generations fire. Each hook command carries its install generation, and the
hook script handles each event payload once across generations
(`nmcore.claim_hook_event`); the Stop half also claims the prompt and tool
spools by atomic rename. A surviving old hook degrades health, and the doctor
check `script_hooks` expects exactly one of our hooks per event. On a KiroCrew
whose hook store lacks the public `list_all`/`create`/`delete`, the app falls
back to the pre-API path below.

Also worth knowing: KiroCrew resolves who holds the dashboard port through
`lsof`/`netstat`, and on a host with neither it treats ownership as **undecidable**
rather than guessing — it refuses to hand a token to whatever answered
(`pod/runtime.py`). So on a host without `lsof`, expect restart/port commands to
decline with that message instead of silently doing the wrong thing; install
`lsof` to make ownership provable.

---

## Verified end to end

The seam is **merged** into KiroCrew as `contributes.sessionControls`
(PR #7573), so this no longer needs a core patch. Re-verified after that merge on
upstream `main` (`ab94ac23`), gateway live, against graph `g-example003`:

| Step | Result |
|---|---|
| Install + enable | 15 app routes registered, `hooks_startup: ok`. Refused first with `400 blocked by execution policy` until `agent.apps_trusted` named the app — see *Install* |
| Manifest round trip | `contributes.sessionControls` survives `GET /api/apps` with `statusPath` intact, and nothing remains under `ui` |
| Chip | Renders in the composer and binds — doctor reports `bindings: 1 folder, 1 session` |
| Control bundle | `GET /apps/neptune-memory/ui/dist/session-control.mjs` → 200 |
| Status route | `GET …/session-status` → 200 `{"state":"none","tooltip":"Memory scope: none — not captured"}` |
| Wiring | 4 hooks (UserPromptSubmit, Stop, PreToolUse, PostToolUse) in `hooks.json` **and** in the live store (`GET /api/hooks`) right after enable, each `last_status: ok` with a non-zero `run_count` once it has fired — see *Install* |
| Doctor | all checks ok: three launchers, `graph_id`, `aws_profile`, checkout, bindings |
| MCP shim | Runs per session and `execve`s the real server, but resolves **unbound** — see the warm-pool limitation below |
| Tests | 925 passed, 1 skipped (python3.12 — 3.7 on PATH fails on stdlib gaps) |

Earlier verification on 0.6.0 with the seam applied as a local patch also showed
`on_startup: hooks=2 mcp=True rebuild=rebuilt steering=True agent_mcp=92/101`,
38 scopes listed, `scope_id: "../etc/passwd"` rejected, a 4169-byte injection at
`UserPromptSubmit`, and episode `7b357934-…` captured into the graph attached to
a `Session` and to the `Project` labelled `SELinux` (`scope/S-0000f00f`).

**One trap worth knowing if you rebuild the dashboard.** The gateway serves the
compiled dashboard from `src/kiro_crew/static/dist/`, which is a build artifact
rather than a tracked file. A bundle built before the namespace migration still
reads `manifest.ui.sessionControls`, so the backend serves the control correctly
and **no chip renders** — the app's own page keeps working, because that is the
app's ESM module rather than the dashboard build. Rebuild the dashboard
(`npm run build` in `website/`, then the Makefile's copy into
`src/kiro_crew/static/dist`) and hard-reload.

**MCP shim scope resolution is a known gap on KiroCrew.** The shim reads
`KIROCREW_SESSION_KEY`, but KiroCrew warm-pools and re-keys agent sessions, so a
pooled process's environment does not carry the key of the chat it is currently
serving — the shim resolves unbound (it now logs only bound launches). Injection is
unaffected, because the hook receives the slot key in its stdin payload
(`parent_session_key`) rather than from the environment, and the injected block
names the scope explicitly — so the agent passes `scope_id` to the graph tools
itself.

Closing the gap is a **smaller ask than it looks**: core already has the
mechanism. `acp/client.py`'s `_append_member_dispatch_server` mounts an MCP
server session-level and additively, carrying `KIROCREW_SESSION_KEY` for strict
identity, without touching the on-disk agent spec — the analogue of KiRoom's
`sessionMcp.setEnv`. It is simply not app-facing: gated to
`ACP_BACKENDS_MEMBER_DISPATCH` (which excludes kiro-cli) and to member sessions,
and it mounts only core's own server. So the upstream request is to generalize an
accepted pattern to app-contributed servers, not to build a new one.
(2026-11-04: the request landed as
[kirodotdev/KiroCrew#24002](https://github.com/kirodotdev/KiroCrew/pull/24002);
see **Finding the session** above.)

---

## Test files parked in CI

Three files under `integrations/kirocrew/test/` are parked: they are registered in
`tests/registry.toml` with a `parked` disposition and are no longer members of the
KiroCrew suite wrapper (`test/test_kirocrew_suite.py`), so CI does not hold them to
a floor.

| File | Floor | Why it cannot run in CI yet |
|---|---|---|
| `test_e2e_isolated.py` | 36 | Needs `NM_KIROCREW_MIRROR`, a KiroCrew checkout with a built `.venv` and `src/`. Without it every case skips. |
| `test_manifest.py` | 55 | One case imports `kiro_crew`, whose dependencies (`croniter`, `cron-descriptor`, `pytz`, `aiohttp`) are not in the locked dependency set. |
| `test_hook_swap_safety.py` | 15 | Same `kiro_crew` import as `test_manifest.py`. |

The floors above are copied from the wrapper's `floor_reason` in
`tests/registry.toml`. If the two ever differ, the registry is the source of truth.

Run them on a development host that has a KiroCrew checkout. The suite wrapper
still runs the whole directory, so whatever they execute there counts on top of
its floor.

To re-enable them once CI can provide a KiroCrew environment:

1. Provide a KiroCrew checkout and set `NM_KIROCREW_MIRROR` to it, and add
   KiroCrew's dependencies to the locked set.
2. In `tests/registry.toml`, remove each file's `[file.disposition]` table and give
   it back `shard` and `via = "test/test_kirocrew_suite.py"`.
3. Remove the three files from the recorded dispositions in
   `test/ci/test_inventory.py` and `test/ci/test_registry_schema.py`.
4. Raise the wrapper's floor by the files' floors (1086 + 36 + 55 + 15 = 1192) and
   update its `floor_reason`.
5. Run `python tests/registry_gen.py --write` and check the result with
   `python tests/registry_gen.py --check`.

---

## Limitations

- **Folder identity is learned from the dashboard, not the gateway.** A chat's
  folder is recorded when its chip resolves, when it is bound, or on its first
  turn. A chat that has never been opened in a browser and whose first turn has
  not run yet is therefore unbound even if its folder has a scope. Recording it
  gateway-side would need a core change: nothing in the hook payload or
  `session_map.json` carries folder identity at the time it is needed.
- **`cwd` is the gateway's, not the session's.** KiroCrew's hook payload carries
  `os.getcwd()` of the gateway process, identical for every session, so it
  identifies nothing — it is deliberately neither recorded nor written onto
  episodes. Same gap as the KiRoom integration.
- **Hook registration on older KiroCrew reaches into a core internal.** Current
  KiroCrew (0.8.0.6+) is driven through `ScriptHookStore`'s public
  `list_all`/`create`/`delete`. On an older store without them (feature-
  detected), writing `hooks.json` is not enough: the gateway keeps hooks in
  memory and writes that set back over the file after every hook event, so the
  app reloads the store's private `_hooks` from the file, as it did before.
- **Sub-agent turns are not captured.** They do not fire `Stop` through the
  chat runner's hook path.
- **The page is dependency-free ESM, not React.** It themes from KiroCrew's CSS
  custom properties and uses `textContent` throughout (never `innerHTML`), but
  it does not use KiroCrew's shared component library. A React/Tailwind port is
  the right move if this is ever upstreamed into a first-party app.
- **Data classification.** This app changes where conversation content goes: a
  bound chat's turns are written to a shared Neptune graph, so they leave the
  machine. Whatever data classification and review your KiroCrew deployment
  operates under, that change needs its own review before this is used by more
  than its author — **confirm the classification for your deployment rather than
  inheriting an assumption from this file.** Capture is switchable per instance
  (`capture_enabled`) and no chat is captured until it is bound. Tool calls are
  not sent unless `capture_tool_actions` is turned on.
