# Troubleshooting

Each entry gives the symptom, its usual cause, and the fix. Start with
`neptune-memory doctor`: it checks the install, the graphs, the bindings, the
daemon and each harness, and `neptune-memory doctor --fix` repairs what it can.
Entries that name `bin/setup` are for the legacy per-folder install; their
commands assume you are in the clone with its virtual environment active, and
that `NEPTUNE_GRAPH_ID` is set to your graph's id.

## Install

| Symptom | Cause | Fix |
|---|---|---|
| `neptune-memory: no Python 3.10-3.13 found` | No supported interpreter on PATH (Amazon Linux 2023's `python3` is 3.9) | Install one (macOS `brew install python@3.12`, Amazon Linux 2023 `sudo dnf install python3.12`, Debian/Ubuntu `sudo apt install python3.12 python3.12-venv`) and run setup again |
| `pip install` fails with "build from a git clone of the repository" | The source is a GitHub ZIP or a release tarball, which cannot be installed | Clone the repository with git and install from the clone |
| `requires a different Python: 3.14.x not in '<3.14,>=3.10'` | The venv was built on Python 3.14 or newer (Homebrew's `python3` is) | Install Python 3.12 (`brew install python@3.12`, or your distribution's `python3.12` package), then delete `.venv` and create it again with that interpreter |
| `NeptuneMemory requires Python 3.10+` | `bin/setup` ran under an older Python | Activate the clone's `.venv` first, or run setup with a 3.10 to 3.13 interpreter |
| `externally-managed-environment` from `pip install .` | PEP 668: the system Python refuses packages outside a virtual environment | Create and activate the venv the README's Install step shows, then run `pip install .` again |
| `Missing dependencies: ...` from `bin/setup` | `bin/setup` ran with a Python that does not have the package installed | Activate `.venv`, or run `pip install .` in the Python that runs setup |
| `flock: command not found` from the tmux scripts | Stock macOS has no `flock(1)` | `brew install flock` |

## Credentials and the graph

| Symptom | Cause | Fix |
|---|---|---|
| `bin/setup` or `neptune-memory setup` stops with a credential error | Missing or expired AWS credentials | Run `aws sts get-caller-identity`; it shows the identity in use or the credential error |
| `Graph not reachable` right after creating the graph | The graph is still being created (a few minutes) | Wait with `aws neptune-graph wait graph-available --graph-identifier "$NEPTUNE_GRAPH_ID"` |
| `ResourceNotFoundException` for a graph id you know exists | The command ran in another region | Pass the graph's region: `python3 bin/setup --region us-east-1`, or set `AWS_DEFAULT_REGION` |
| `AccessDeniedException` on Bedrock calls | No `bedrock:InvokeModel` permission, or the model is not available in the region | Check the model with `aws bedrock get-foundation-model-availability --model-id amazon.titan-embed-text-v2:0`, and see [Getting a graph](getting-a-graph.md#permissions-iam) for the IAM actions |
| Vector search returns no results | The graph has no vectors yet, or the embedding model differs from the graph's | Run `python3 bin/setup --check`; the embedding model is fixed when the graph is first set up |
| `bin/setup --check` reports problems | An earlier setup stopped part way | Run `python3 bin/setup` again; it is safe to repeat |

## Running

| Symptom | Cause | Fix |
|---|---|---|
| `no NeptuneMemory session id in <dir>/neptune-memory-state/session-id; run bin/setup` | The MCP server was started directly (not through `neptune-memory mcp serve`, which writes the file) in a directory `bin/setup` was not run for | Install with the control center, or run `python3 bin/setup --target <dir>` for the directory the agent host starts the server in |
| `GraphSearch` finds less than before, and read telemetry reports `lexical` as down | The episode-index daemon is not running | Linux: `systemctl --user status neptune-memory-episode-index` and `journalctl --user-unit neptune-memory-episode-index -n 50`. macOS: `launchctl print gui/$(id -u)/com.amazon.neptune-memory.episode-index`. Then run `python3 bin/setup` again to restart it |
| `journalctl --user -u ...` says "No entries" on Amazon Linux 2 | systemd 219 reads `-u` as a system unit there | Use `journalctl --user-unit neptune-memory-episode-index` |
| `Submit`ted tasks stay pending | The worker supervisor is not running, or kiro-cli (which runs the workers) is not installed | `bin/worker-install status` shows the keepalive and the supervisor; `bin/worker-install install` adds the keepalive. Install kiro-cli if it is missing |
| `bin/worker-install` stops with `Set NEPTUNE_GRAPH_ID` | It needs the graph id in the environment | Run it with `NEPTUNE_GRAPH_ID` set |
| kiro-cli's own memory answers alongside NeptuneMemory | kiro-cli's built-in memory is on | `kiro-cli settings memory.mode disabled` (README, "kiro-cli Built-in Memory") |

If none of these fit, open an issue with the command you ran, its full
output, your OS and the output of `neptune-memory doctor` (or, for the legacy
install, `python3 bin/setup --check`).
