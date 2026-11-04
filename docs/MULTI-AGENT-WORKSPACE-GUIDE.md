# Tmux Multi-Agent Workspace

Manage multiple AI agents in a single tmux session. Each agent runs in
its own window with its own project directory, and the workspace system
provides:

- **Lifecycle scripts** — create, park, resume, checkpoint, and restart
  agents without losing context
- **Bell/heat attention system** — agents ring when they finish work;
  window tabs age from yellow to red the longer you wait
- **F-key navigation** — F1–F10 jump to windows; double-tap acknowledges

This guide covers the tmux workspace system. For NeptuneMemory
installation, graph setup, and MCP tools, see the
[project README](../README.md). For fleet operations, troubleshooting,
and internals, see the `tmux-workspace-management` skill (auto-deployed
by `bin/setup` to every agent's `.kiro/steering/`).

---

## Install

After installing NeptuneMemory per the [README](../README.md):

```bash
bin/tmux/install
```

Copies scripts to `~/.neptune-memory/bin/`, creates the workspace
registry, and installs cron jobs for bell aging.

To upgrade after `git pull`, re-run `bin/tmux/install`.

### Key Bindings (Optional)

Add to `~/.tmux.conf`:

```tmux
source-file ~/.neptune-memory/tmux-bell.conf
```

---

## Create the Session

```bash
tmux-setup
```

Creates the full tmux session from the workspace registry
(`~/.neptune-memory/workspace.json`), one window per agent.

---

## Add an Agent

```bash
tmux-window-create --label my-project --dir ~/my-project --group dev --start
```

Adds the agent to the workspace registry and creates its tmux window.
`--start` launches kiro immediately. `--after LABEL` positions the
window. Each agent must have its own directory.

---

## Park and Resume

Park agents you're not actively working with. Their context is fully
preserved — resume brings them back exactly where they left off.

```bash
tmux-window-park my-project       # saves context, removes window
tmux-window-resume my-project     # recreates window, resumes session
```

Keep a handful active, park the rest, resume when you need them.

---

## Bell/Heat System

When an agent finishes work, its window tab lights up and ages:

| Minutes | Color |
|---------|-------|
| 0–29 | Yellow |
| 30–89 | Gold |
| 90–239 | Orange |
| 240+ | Dark orange → Red |

Heat advances only while you're active in tmux. View analytics:
`tmux-heat`.

---

## Further Reading

- **Fleet operations** (rolling restart, troubleshooting, status
  detection, super agent): `tmux-workspace-management` skill
- **Agent lifecycle** (named workers, checkpoint, headless dispatch):
  `agent-fleet-management` skill
- **Async worker system**: [README](../README.md#async-worker-system)

Skills are auto-deployed by `bin/setup` to `.kiro/steering/` in each
agent's working directory.
