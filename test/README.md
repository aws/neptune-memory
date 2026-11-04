# Test Setup

> **⚠️ Tests MUST run against a local Neptune Analytics container.**
> Tests clear the entire graph on startup. There is NO override flag to
> run against production or hosted graphs. See "Local Container" below.

> **Where these tests run.** The graph tests need the Neptune Analytics test
> container image, which is not publicly available, so they run only in the
> project's CI. The container tooling (`bin/test-container`), the image build
> (`docker/`), the Fargate CI configuration (`ci/`) and its runner
> (`tests/nm-test-runner`) that the sections below describe are not in this
> repository either. Outside contributors run the hosted lane, which needs no
> graph or credentials:
>
> ```bash
> pip install --require-hashes --no-deps --only-binary :all: -r tests/hosted-dev.lock
> pip install --no-deps --no-build-isolation -e .
> python -m pytest test/ci test/edition_contract
> ```
>
> `CONTRIBUTING.md` explains how to get a graph-test result for a pull
> request.

## Quick Start

```bash
# 1. Start local container (see "Local Container" below)
# 2. Run all tests:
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
                                          unless NM_SKIP_CLAUDE_CODE=1); in its Fargate shard,
                                          nm-shard-10c, bundle mode (the pipeline gate) installs
                                          the Claude Code release the orchestrator picks, and image mode copies the
                                          local one; calls Amazon Bedrock with the shell's AWS
                                          credentials (in Fargate, the shard's own task role)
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
- A local Neptune Analytics container for testing (see "Local Container" below)
- AWS credentials with access to Bedrock (for Titan V2 embeddings)
- `mcp[cli]` Python package (for test_060_scenario.py MCP client)
- S3 access (for test_100_s3.py only)
- kiro-cli installed (required — `test_all.py` hard-fails without it)
- The Claude Code CLI (`claude`) installed (required — `test_all.py` hard-fails
  without it; set `NM_SKIP_CLAUDE_CODE=1` to skip the Claude Code test instead)

## Local Container

The local Neptune Analytics container must have vector search enabled
and query plan cache disabled.

### Container image and memory

Use `bin/test-container` (via `make container`) which handles config
overrides automatically. Required environment variables, where
`<image-registry>` is the container registry that hosts the Neptune Analytics
test image:

    NEPTUNE_TEST_IMAGE=<image-registry>/neptune-request-node:<image-tag>
    NEPTUNE_TEST_MEMORY=48g

The default memory (24g) is insufficient for the full suite with
embeddings. Use 48g. Some image builds crash with SIGILL on hosts without
AVX-512; pin an `<image-tag>` known to run on your hosts.

### Create the config

```bash
docker run --rm \
  <image-registry>/neptune-request-node:<image-tag> \
  cat /opt/amazon/resources/p8-config.json \
  | python3 -c "import json,sys; c=json.load(sys.stdin); c['catalog']['numVssIndices']='1'; c['query']['planCache']['mode']='disabled'; json.dump(c,sys.stdout)" \
  > /tmp/p8-config-vector.json
```

QPC must be disabled. QPC + DictGC interact to cause
DictionaryTermNotFoundException under repeated delete-all + recreate
cycles. See `test/repro_dictgc_qpc.py` for the standalone reproducer.

### Start the container

```bash
docker run -d --name neptune-memory-local \
  -p 9876:8192 \
  -e SERVER_SSL_ENABLED=false \
  -v /tmp/p8-config-vector.json:/opt/amazon/resources/p8-config.json:ro \
  <image-registry>/neptune-request-node:<image-tag> \
  /opt/amazon/bin/p8-launcher.sh -c /opt/amazon/resources/p8-config.json -m SERVER
```

### Verify

```bash
curl -s http://localhost:9876/status
# Should include: "features":{"vectorsearch":{"dimension":"1024"}}
```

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

## Fargate CI

Parallel sharded test execution on ECS Fargate. Each shard runs in its
own ECS task with a Neptune Analytics server container and a test
container sharing an ephemeral volume.

### Configuration

All Fargate CI config lives in `ci/fargate/nm-suite.json`:

| Key | Description |
|-----|-------------|
| `log_s3_bucket` | S3 bucket for test output and server logs |
| `cluster` | ECS cluster ARN |
| `subnets` | VPC subnets for Fargate tasks |
| `task_role_arn` | IAM role for containers (Neptune, S3, Bedrock, Secrets Manager) |
| `neptune_image` | Neptune Analytics container image URI |

### Log Bucket

Each Fargate run produces two logs per shard, uploaded to S3:

    s3://{log_s3_bucket}/{run_id}/{shard_id}.log          — test output
    s3://{log_s3_bucket}/{run_id}/{shard_id}-server.log   — Neptune Analytics server log

Test output is uploaded incrementally after each test file (crash
resilience) and finally at exit. Server logs are read from a shared
ECS ephemeral volume (`/server-logs`) and uploaded at exit.

For failed shards, `nm-test-runner` fetches the test output from S3
and prints it inline. Notable server log lines (ForwardMap, dict_gc,
OC RequestFailed, errors) are also printed for failed shards.

### Log Bucket Lifecycle Policy (required)

**New deployments MUST configure a 30-day expiration** on the log
bucket. CI logs accumulate 20 objects per run (10 test + 10 server,
~5-10 MB total). Without a lifecycle policy they grow indefinitely.

```bash
aws s3api put-bucket-lifecycle-configuration \
  --bucket $LOG_BUCKET \
  --lifecycle-configuration '{
    "Rules": [{
      "ID": "expire-ci-logs-30d",
      "Status": "Enabled",
      "Expiration": {"Days": 30},
      "Filter": {"Prefix": "nm-"}
    }]
  }'
```

Scope the expiration to the `nm-` prefix to avoid affecting other
objects in the bucket (coredumps, auth tokens, etc.).

### Current Deployment

The current Fargate CI runs in a single AWS account with a
single log bucket. This is a personal deployment — there is no team
service principal for CI yet. Other developers running `nm-test-runner`
with the `neptune-fargate-team` profile will share this bucket and
account.

When a team CI service is established, each deployment should:
1. Create its own log bucket (e.g., `neptune-test-logs-{account_id}`)
2. Apply the 30-day lifecycle policy
3. Update `nm-suite.json` with its own bucket, cluster, and role ARNs

### Manually Fetching Logs

Failed-shard logs are printed inline by `nm-test-runner`. For passing
shards or deeper investigation, see "Fetch Logs from S3" in the
**fargate-ci-setup** skill. Key detail: the bucket is in **us-west-2**
(not us-east-1), profile `neptune-fargate-team`.

### Docker Image

The test Docker image is built by `docker/build-nm-test-image.sh`.
The script generates `docker/Dockerfile.nm-test` from an inline
heredoc — **do not edit the Dockerfile directly** (edits are
overwritten on every build). To add system packages, modify the
`apt-get` line in the heredoc inside `build-nm-test-image.sh`.

Current system packages: `curl`, `jq`, `tmux`.

### Tmux Shell Tests

The tmux bell system, window management, and park/resume scripts have
their own shell test suite at `bin/tmux/test-*.sh`, run by the
`bin/tmux/run-tests-safe.sh` harness. The harness creates a fully
isolated tmux server (private socket, PATH shim, TMUX env unset) so no real sessions
are touched.

These tests run on Fargate via `test/test_tmux_shell.py` — a Python
wrapper that calls `run-tests-safe.sh all`. No graph connection needed.
The wrapper skips gracefully if tmux is not installed.

To run locally:

```bash
python3 test/test_tmux_shell.py                  # all suites
bash bin/tmux/run-tests-safe.sh park             # single suite
bash bin/tmux/run-tests-safe.sh all              # all suites (direct)
```

### Setup (first time)

Fargate CI runs remotely on ECS and requires build artifacts and
credentials not checked into git. See the **fargate-ci-setup** skill
for the complete setup guide:

    .kiro/steering/neptune-memory/skills/fargate-ci-setup/SKILL.md

Covers: required build artifacts, cross-workspace usage, AWS
credentials, Docker image build, S3 log fetching, and common failures.

### Running

```bash
make ci-fargate          # all shards in parallel, ~10 min wall-clock
```

## Reproducer Files

    File                        Purpose
    ────                        ───────
    repro_dictgc_qpc.py         Standalone QPC+DictGC bug reproducer (boto3 only)
    repro_query_log.json        Captured query log for replay (4MB, 5697 queries)
    capture_queries.py          Script that generated the query log

## Tear Down

```bash
# Local container:
docker stop neptune-memory-local

# Hosted graph:
aws neptune-graph delete-graph --graph-identifier <graph-id> --region us-east-1
```
