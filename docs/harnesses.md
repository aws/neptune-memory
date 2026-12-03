# Agent harnesses

NeptuneMemory is an MCP server. A harness (the agent host) starts it over
stdio, and NeptuneMemory's hooks capture each turn as an episode and inject
context into each prompt. The control center configures every harness it
finds on the machine, once (README, "Install"):

```bash
bin/neptune-memory setup --graph-id g-example010
```

It binds kiro-cli and Claude Code, and its daemon binds them again when you
install one later. tmux is bound with `neptune-memory harness install tmux`;
KiroCrew and KiRoom bind themselves through their own NeptuneMemory app or
plugin. `neptune-memory harness status` shows what is bound. The
legacy per-folder install, `bin/setup`, is described under each harness below
for installs that still use it.

| Harness | Configured by | Hooks | Workers for `Submit` and `ProcedureRun` |
|---|---|---|---|
| kiro-cli | the control center (legacy: `bin/setup`) | yes, in bound directories | yes (kiro-cli runs them) |
| Claude Code (2.1.119 or later) | the control center (legacy: `bin/setup --target-type claude`) | yes, in bound directories (legacy: while the `NeptuneMemory` agent is active) | yes, if kiro-cli is installed |
| KiroCrew | its NeptuneMemory app | yes | yes |
| Another MCP host | by hand | no | yes, if kiro-cli is installed |

## kiro-cli

The control center adds the NeptuneMemory MCP server and hooks to every agent
in `~/.kiro/agents/`, so `kiro-cli chat` with any agent gets memory in a bound
directory. It leaves entries it did not write alone, including `bin/setup`'s.
When `~/.kiro/agents/` has no agent at all, the control center creates one
named `neptune-memory`; start it with `kiro-cli chat --agent neptune-memory`.
kiro-cli's built-in default agent is not a file there and gets no memory.

Legacy per-folder install:

```bash
NEPTUNE_GRAPH_ID=g-example010 python3 bin/setup --target "$HOME/my-project"
cd "$HOME/my-project" && kiro-cli chat --agent NeptuneMemory
```

Setup writes the `NeptuneMemory` agent and its role subagents to
`<project>/.kiro/agents/`, the steering and skills to
`<project>/.kiro/steering/neptune-memory/`, and a copy of the code to
`<project>/neptune-memory/`, which the agents run. `--target` defaults to the
current directory. With `--global-agents` setup also copies the agents to
`~/.kiro/agents/` so kiro-cli finds them from any directory.

Setup turns kiro-cli's built-in memory off when you have not set it (README,
"kiro-cli Built-in Memory"). Check the result with:

```bash
python3 bin/setup --check --target "$HOME/my-project"
```

## Claude Code

The control center registers the MCP server at user scope and adds its hooks
to Claude Code's user settings (`$CLAUDE_CONFIG_DIR`, else `~/.claude`), so a
plain `claude` session gets memory in a bound directory.

Legacy per-folder install:

```bash
NEPTUNE_GRAPH_ID=g-example010 python3 bin/setup --target-type claude --target "$HOME"
claude --agent NeptuneMemory
```

`--target "$HOME"` installs for every project: the MCP server at user scope
and the agents in Claude Code's user folder (`$CLAUDE_CONFIG_DIR`, else
`~/.claude`). A project path installs for that project only
(`<project>/.mcp.json` and `<project>/.claude/agents/`), and Claude Code runs
a project agent's hooks only after you trust the folder. Setup registers the
MCP server with the `claude` CLI; if `claude` is not on `PATH` it prints the
command to run by hand.

With the legacy install the hooks run only while the `NeptuneMemory` agent is
active, so a plain `claude` session gets none of them. Setup also writes the kiro-cli files,
because the Claude Code agent is rendered from them. The full list of what is
rendered, and how to remove the Claude Code target, is in
[DEPLOYMENT_TARGETS.md](DEPLOYMENT_TARGETS.md).

## KiroCrew

KiroCrew installs NeptuneMemory as an app and binds a scope to each
conversation. Install and verify it with the steps in
[integrations/kirocrew/README.md](../integrations/kirocrew/README.md#install).
It starts the server and the hooks through the console commands
`neptune-memory-mcp`, `neptune-memory-context` and `neptune-memory-capture`,
which `pip install .` puts in the venv's `bin/`.

## Another MCP host

Any host that runs stdio MCP servers can start `neptune-memory-mcp` from the
venv. The server needs:

- `NEPTUNE_GRAPH_ID` in its environment (many hosts, kiro-cli 2.26 and later
  among them, do not pass your shell's environment to MCP servers, so set it
  in the host's server entry);
- AWS credentials from the standard chain, or `NEPTUNE_MEMORY_AWS_PROFILE`;
- a session file in the directory the host starts it in. The control
  center's launcher (`neptune-memory mcp serve`) writes it itself, so a host
  entry that runs `neptune-memory mcp serve` needs nothing more. A host that
  runs `neptune-memory-mcp` directly needs `bin/setup` run once with
  `--target` set to that directory:

```bash
NEPTUNE_GRAPH_ID=g-example010 python3 bin/setup --target "$HOME/my-project"
```

A host without hook support gets the tools but no automatic episode capture
or context injection.
