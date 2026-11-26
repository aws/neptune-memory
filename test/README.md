# Test Setup

> **⚠️ Graph tests MUST run against a local Neptune Analytics test engine.**
> Tests clear the entire graph on startup. There is NO override flag to
> run against production or hosted graphs.

> **Where these tests run.** The graph tests need a Neptune Analytics test
> engine that is not publicly available, so they run only in the project's
> CI. Outside contributors run the hosted lane, which needs no graph or
> credentials:
>
> ```bash
> pip install --require-hashes --no-deps --only-binary :all: -r tests/hosted-dev.lock
> pip install --no-deps --no-build-isolation -e .
> python -m pytest test/ci test/edition_contract
> ```
>
> `CONTRIBUTING.md` explains how to get a graph-test result for a pull
> request. The rest of this file describes how the graph suites behave, for
> reading their results.

## Quick Start

In the project's CI, with the test engine listening on port 9876:

```bash
NEPTUNE_GRAPH_ID=local \
NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:9876 \
NEPTUNE_MEMORY_S3_BUCKET=neptune-memory-local \
AWS_DEFAULT_REGION=us-east-1 \
  python3 test/test_all.py
```

`test_all.py` runs `bin/setup --no-supervisor` automatically before the
first suite. It checks the graph backend is reachable before doing anything.
**`kiro-cli` is required** — `test_all.py` exits with FATAL if not installed.

## Supervisor Lifecycle

`test_all.py` manages supervisors carefully to avoid cross-suite races:

1. **No supervisor at startup.** `bin/setup --no-supervisor` ensures no
   supervisor is running when tests begin. Worker tests (Submit/Claim)
   and supervisor E2E tests need exclusive dispatch queue access.

2. **Stale supervisor cleanup.** Before any suite runs, `test_all.py`
   checks for a leftover supervisor from a previous run (daemonized,
   PPID=1) on the test container's dispatch queue. It uses `flock` to
   detect a held lock, then `fuser` + `/proc/pid/cmdline` verification
   to kill only actual supervisor processes. Five retry attempts with
   hard-fail on exhaustion.

3. **On-demand supervisor.** Suites listed in `_SUPERVISOR_SUITES`
   (currently only `test_procedure_run_integ.py`) get a supervisor
   started before the suite and stopped after, in a try/finally block.

4. **Orphaned worker cleanup.** After stopping the supervisor, workers
   launched with `start_new_session=True` survive. The finally block
   iterates `dispatch/pids/`, extracts PIDs from filenames, verifies
   via starttime, and sends SIGTERM only to confirmed live workers.

5. **Dispatch queue isolation.** Each graph endpoint has its own queue
   at `~/.local/share/neptune-memory/dispatch/{endpoint}/`. The test
   container (`localhost_{port}`) never shares a queue with the live
   graph supervisor.

## Test Families

    Family          File(s)                            What it tests                          How
    ──────          ───────                            ─────────────                          ───
    Install         test_000_install.py                pip install . into venv,                Subprocess (no graph)
                                                       all lib modules importable

    Coverage        test_010_tool_coverage.py          Every server.py tool registered         AST parsing (no graph)
                                                       in bin/setup

    Unit            test_020_ltm.py                    Individual MCP tool functions,          Direct Python calls
                                                       IBIS, scoping, workload, JSON-LD,      against local container
                                                       graph version, internals

    Edge ops        test_030_edge_ops.py               Edge create/delete/query                Direct Python calls

    IBIS depth      test_040_ibis_depth.py             Toulmin argument depth                  Direct Python calls

    People/Focus    test_050_people_focus.py           Actors, focus scopes, workload          Direct Python calls

    Scenario        test_060_scenario.py               Multi-tool workflow: 8-phase            MCP client over stdio
                                                       AuthService build exercising            (real MCP protocol)
                                                       all tools

    README          test_070_readme_scenario.py        README walkthrough scenario             MCP client over stdio

    Hooks           test_080_hooks_kiro_cli.py         Hook edge cases: empty prompt,          Subprocess calls to
                                                       missing prompt file, missing             hook scripts
                                                       response, prompt consumed

    ACID            test_090_acid.py                   Transaction isolation, batching         Direct Python calls

    S3              test_100_s3.py                     S3 tiering (_tier_to_s3, tool           Direct Python calls,
                                                       integration)                            requires S3 bucket

    Integration     test_110_integration_kiro_cli.py   Deployed agent works end-to-end:        kiro-cli --no-interactive
                                                       setup deploys config, MCP tool           with sandbox deploy
                                                       call writes to graph, hooks
                                                       capture episode

    Web UI          test_120_web.py                    Faceted browse, entity dereference,     FastAPI TestClient,
                                                       recursive scope counts, pagination,     requires pip install .[web]
                                                       XHTML validity, vector search

    Steering        test_steering.py                   match_steering logic: threshold,        Mocked graph (no container)
                                                       cooldown, dedup, scope isolation
                    test_steering_rule_create.py       SteeringRuleCreate tool API            Mocked ResourceCreate
                    test_steering_hook_wiring.py       Hook source structure regression        Static source parsing (no graph)
                    test_steering_hook_subprocess.py   Hook E2E: steering fires, audit log,   Subprocess + local container
                                                       constraint dedup, error paths
                    test_steering_integration.py       Real embeddings + vector search         Direct calls + local container

    Tmux            test_tmux_shell.py                 Bell, heat, window, install, setup,    Isolated tmux server (no graph)
                                                       park/resume — runs bin/tmux/test-*.sh
                                                       via run-tests-safe.sh

## Suite Execution Order

`test_all.py` runs suites in numeric order:

    000  test_000_install.py          — pip install (no graph needed)
    010  test_010_tool_coverage.py    — AST check (no graph needed)
    020  test_020_ltm.py             — must run first among graph tests (test 0 verifies post-deploy state)
    030  test_030_edge_ops.py
    040  test_040_ibis_depth.py
    050  test_050_people_focus.py
    060  test_060_scenario.py        — MCP integration
    070  test_070_readme_scenario.py
    080  test_080_hooks_kiro_cli.py
    090  test_090_acid.py
    100  test_100_s3.py              — uses moto (no real AWS needed)
    110  test_110_integration_kiro_cli.py — requires kiro-cli (hard-fail if missing)
    112  test_112_integration_claude_code.py — requires the claude CLI (fails if missing,
                                          unless NM_SKIP_CLAUDE_CODE=1); calls Amazon Bedrock
                                          with the AWS credentials it runs with
    120  test_120_web.py             — requires pip install .[web]
    130  test_130_episodes.py        — local episode search
    140  test_140_episode_index.py   — tantivy daemon (requires pip install .[dev])
    ---  test_tmux_shell.py         — tmux shell tests (no graph, requires tmux)

test_020_ltm.py test 0 ("Setup: graph bootstrapped with GraphVersion and
StatusScheme") verifies that `bin/setup` correctly bootstrapped the graph.
It must run on a freshly deployed graph before any other suite touches it.

## Suite Backends

    Suite                              Backend           Skip condition
    ─────                              ───────           ──────────────
    test_000_install.py                No graph          —
    test_010_tool_coverage.py          No graph          —
    test_020_ltm.py                    Local container   —
    test_060_scenario.py               Local container   —
    test_080_hooks_kiro_cli.py         Local container   —
    test_100_s3.py                     Moto (in-process)  —
    test_110_integration_kiro_cli.py   Local container   FATAL if kiro-cli not installed
    test_112_integration_claude_code.py Local container  FATAL if the claude CLI is not installed (SKIP with NM_SKIP_CLAUDE_CODE=1)
    test_claude_parity.py              No graph          — (pytest; bin/setup's Claude Code target)
    test_120_web.py                    Local container   requires pip install .[web]
    test_tmux_shell.py                 No graph          tmux not installed (skips locally)

## Prerequisites

- Python 3.10+
- A local Neptune Analytics test engine (available only in the project's CI;
  see "Test Engine" below)
- AWS credentials with access to Bedrock (for Titan V2 embeddings)
- `mcp[cli]` Python package (for test_060_scenario.py MCP client)
- S3 access (for test_100_s3.py only)
- kiro-cli installed (required — `test_all.py` hard-fails without it)
- The Claude Code CLI (`claude`) installed (required — `test_all.py` hard-fails
  without it; set `NM_SKIP_CLAUDE_CODE=1` to skip the Claude Code test instead)

## Test Engine

The graph suites run against a local Neptune Analytics test engine, never a
hosted graph. The engine is configured with vector search enabled (dimension
1024, for Titan V2 embeddings) and the query plan cache disabled. The query
plan cache is off because it caused term-lookup failures under the suites'
repeated delete-all and recreate cycles; `test/repro_dictgc_qpc.py`
reproduces it.

The engine image is not publicly available, so the project's CI provides
the engine.

## Running Individual Suites

```bash
NEPTUNE_GRAPH_ID=local \
NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:9876 \
AWS_DEFAULT_REGION=us-east-1 \
  python3 test/test_020_ltm.py
```

When running individual suites, run `bin/setup` first:

```bash
NEPTUNE_GRAPH_ID=local \
NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:9876 \
  python3 bin/setup --target .
```

`test_all.py` does this automatically.

## Hosted Graph (Production / Development)

For production or personal development graphs (NOT for running tests):

```bash
aws neptune-graph create-graph \
  --graph-name neptune-memory-$(whoami) \
  --provisioned-memory 16 \
  --public-connectivity \
  --replica-count 0 \
  --vector-search-configuration dimension=1024 \
  --no-deletion-protection \
  --region us-east-1
```

Wait ~3 minutes for it to become available:

```bash
aws neptune-graph get-graph --graph-identifier <graph-id> --region us-east-1 --query status
```

Do NOT use another team member's graph. Each developer creates their
own. `bin/setup` creates the S3 bucket (`neptune-memory-{graph-id}`)
automatically.

## CI

The project's CI runs the graph suites in parallel shards, each against its
own test engine. How to get a result for a pull request is in
`CONTRIBUTING.md`.

## Tmux Shell Tests

The tmux bell system, window management, and park/resume scripts have
their own shell test suite at `bin/tmux/test-*.sh`, run by the
`bin/tmux/run-tests-safe.sh` harness. The harness creates a fully
isolated tmux server (private socket, PATH shim, TMUX env unset) so no real sessions
are touched.

In CI these tests run through `test/test_tmux_shell.py`, a Python wrapper
that calls `run-tests-safe.sh all`. No graph connection needed.
The wrapper skips gracefully if tmux is not installed.

To run locally:

```bash
python3 test/test_tmux_shell.py                  # all suites
bash bin/tmux/run-tests-safe.sh park             # single suite
bash bin/tmux/run-tests-safe.sh all              # all suites (direct)
```

## Reproducer Files

    File                        Purpose
    ────                        ───────
    repro_dictgc_qpc.py         Standalone QPC+DictGC bug reproducer (boto3 only)
    repro_query_log.json        Captured query log for replay (4MB, 5697 queries)
    capture_queries.py          Script that generated the query log

## Tear Down

To delete a hosted development graph you no longer need:

```bash
aws neptune-graph delete-graph --graph-identifier <graph-id> --region us-east-1
```
