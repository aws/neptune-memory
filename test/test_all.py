#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run all NeptuneMemory test suites.

Tests MUST run against a local Neptune Analytics container. There is no
override to run against production or hosted graphs.

Usage:
  NEPTUNE_GRAPH_ID=local NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:9876 \
    AWS_DEFAULT_REGION=us-east-1 python3 test/test_all.py
"""
import os, signal, shutil, subprocess, sys, time

_dir = os.path.dirname(os.path.abspath(__file__))
_project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# PYTHONPATH is only needed for test_steering_integration.py (module-level
# mock.patch on neptune_memory.graph before sys.path.insert runs).
_PYTHONPATH_SUITES = {"test_steering_integration.py"}

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _cron_guard  # noqa: E402
_cron_guard.install()  # before _env: every suite inherits the crontab shim
import _path_guard  # noqa: E402
_GUARD_DIR = _path_guard.install()  # before _env: suites never write production paths
_env = dict(os.environ, PYTHONUNBUFFERED="1")

# F8 check: snapshot production log sizes; at the end, nothing
# this run wrote may appear there. The live fleet appends too, so only lines
# naming this run's graph id are attributed to the run.
_PROD = os.path.expanduser("~/.local/share/neptune-memory")
_PROD_LOGS = [os.path.join(_PROD, n) for n in ("supervisor.jsonl", "worker-metrics.jsonl")]
_PROD_DIRS = [os.path.join(_PROD, n) for n in ("audit", "tool-events")]
_prod_sizes = {p: (os.path.getsize(p) if os.path.exists(p) else 0) for p in _PROD_LOGS}
_run_gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
# Only attribute production writes to this run when no live fleet shares the
# graph id (a hosted run against the fleet's graph would see fleet writes).
_live_lock = os.path.join(_PROD, "dispatch", _run_gid, "supervisor.lock") if _run_gid else ""
if _run_gid and os.path.exists(_live_lock):
    try:
        import fcntl as _fcntl
        with open(_live_lock) as _lf:
            try:
                _fcntl.flock(_lf, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                _fcntl.flock(_lf, _fcntl.LOCK_UN)
            except BlockingIOError:
                print(f"  INFO: live supervisor holds {_run_gid}; production-path leak check skipped")
                _run_gid = ""
    except OSError:
        pass
_prod_tel_run = os.path.join(_PROD, "telemetry", _run_gid) if _run_gid else ""
_prod_tel_before = set()
_prod_dir_before = {}
for _pd in _PROD_DIRS:
    _seen = set()
    if _run_gid and os.path.isdir(os.path.join(_pd, _run_gid)):
        for _r, _d, _f in os.walk(os.path.join(_pd, _run_gid)):
            _seen.update(os.path.join(_r, x) for x in _f)
    _prod_dir_before[_pd] = _seen
if _prod_tel_run and os.path.isdir(_prod_tel_run):
    for _r, _d, _f in os.walk(_prod_tel_run):
        _prod_tel_before.update(os.path.join(_r, x) for x in _f)


def _prod_path_leaks():
    """Return descriptions of test output that reached production paths."""
    leaks = []
    if not _run_gid:
        return leaks
    for p in _PROD_LOGS:
        if not os.path.exists(p):
            continue
        with open(p, "rb") as f:
            f.seek(_prod_sizes[p])
            for line in f:
                if f'"{_run_gid}"'.encode() in line or f"localhost_".encode() in line:
                    leaks.append(f"{p}: {line[:120]!r}")
                    break
    for pd in _PROD_DIRS:
        # Both trees are per-graph ({dir}/{graph}/...); only the run's graph
        # is ours — fleet sessions on other graphs write there legitimately.
        sub = os.path.join(pd, _run_gid)
        if os.path.isdir(sub):
            for _r, _d, _f in os.walk(sub):
                new = [x for x in _f if os.path.join(_r, x) not in _prod_dir_before[pd]]
                if new:
                    leaks.append(f"new file {os.path.join(_r, new[0])}")
                    break
    if _prod_tel_run and os.path.isdir(_prod_tel_run):
        for _r, _d, _f in os.walk(_prod_tel_run):
            for x in _f:
                fp = os.path.join(_r, x)
                if fp not in _prod_tel_before:
                    leaks.append(f"new telemetry file {fp}")
                    break
    return leaks


# ── R12: execution proof ────────────────────────────────────────────
# Exit 0 is not evidence a suite ran anything (an all-skipped pytest file, a
# script that only defines test_* functions, a "SKIP:" on a precondition the
# lane provides). The checks are the public tests/exec_proof.py, which the
# Fargate shard runner (run-shard.py) imports too, so the two lanes run one
# implementation and cannot drift apart (T140).
if _project_root not in sys.path:
    sys.path.append(_project_root)
from tests import exec_proof  # noqa: E402

# Preconditions test_all.py itself checks before it runs a suite of this kind
# (it exits FATAL without kiro-cli; it runs CLAUDE_CODE suites only with
# claude on PATH). Inside such a suite a "SKIP:" naming them is a broken suite.
SUITE_PROVIDES = {"KIRO_CLI": "kiro-cli", "CLAUDE_CODE": "claude"}


def _run_suite(path, requires_env, env) -> tuple:
    """Run one registered suite; return (status, note), status PASS or FAIL.

    PASS needs exit 0 AND evidence that at least one case executed (R12).
    Output still streams to our stdout/stderr; a copy is kept for the checks.
    """
    # What this lane provides: the lane's own declaration, plus what
    # test_all.py checked before starting this kind of suite.
    provides = ",".join(t for t in (env.get(exec_proof.LANE_PROVIDES_ENV, ""),
                                    SUITE_PROVIDES.get(requires_env, "")) if t)
    t0 = time.time()
    res = exec_proof.run_file(path, cwd=None, env=env, timeout=None, provides=provides,
                              uses_pytest=requires_env == "PYTEST")
    elapsed = time.time() - t0
    if res.unrun:
        note = (f"R12: defines {', '.join(res.unrun)} but has no __main__ block, so a "
                "script run executes none of them: 0 executed")
        print(f"  FAILED ({note})")
        return "FAIL", note
    if res.returncode != 0:
        return "FAIL", f"{elapsed:.1f}s"
    if res.why:
        note = f"R12: exited 0 but {res.why}"
        print(f"  FAILED ({note})")
        return "FAIL", note
    return "PASS", f"{elapsed:.1f}s"


# Suite definitions: (script, description, requires_hosted)

SUITES = [
    ("test_000_install.py",              "Install (pip)",              None),
    ("test_010_tool_coverage.py",        "Tool coverage",              None),
    ("test_telemetry_epic.py",           "Telemetry epic unit tests",  "PYTEST"),
    ("test_supervisor_rollup.py",        "SupervisorTick rollup",      "PYTEST"),
    ("test_hooks_telemetry_epic.py",     "Hook telemetry timing",      "PYTEST"),
    ("test_worker_install_quoting.py",   "Cron env quoting + graph id", "PYTEST"),
    ("test_check_destructive.py",        "Destructive guard",          None),
    ("test_020_ltm.py",                  "Unit tests (LTM)",           None),
    ("test_025_resource_versioning.py",  "Resource versioning",        None),
    ("test_030_constraint_decision_versioning.py", "Constraint/Decision versioning", None),
    ("test_031_ve_signature_promotion.py", "VE signature / absent-status promotion", None),
    ("test_versioned_entity.py",         "Versioned entity engine",    None),
    ("test_030_edge_ops.py",             "Edge operations",            None),
    ("test_035_worker.py",               "Async worker (Submit/Claim)", None),
    ("test_036_worker_obs.py",           "Worker observability",        None),
    ("test_037_worker_retry.py",         "Worker retry/resilience",     None),
    ("test_worker_prompt.py",            "Worker prompt ARG_MAX",       None),
    ("test_038_future_semantics.py",     "Future semantics (cancel)",   None),
    ("test_telemetry_epic_e2e.py",       "Telemetry statuses E2E (container)", None),
    ("test_039_dag_frontier.py",         "DAG frontier expansion",      None),
    ("test_dispatch_gen.py",             "Dispatch generations", None),
    ("test_queue_loss.py",               "Queue loss: file-first Submit + dep poll", None),
    ("test_decompose_integ.py",          "Decompose() integration",     None),
    ("test_procedure_run_integ.py",      "ProcedureRun() integration",  None),
    ("test_procedure_run_integ_pipeline.py", "ProcedureRun pipeline",   None),
    ("test_procedure_run_integ_scope.py",    "ProcedureRun scope",      None),
    ("test_procedure_run_integ_pr18.py",     "ProcedureRun PR-18",      None),
    ("test_procedure_run_integ_pr19.py",     "ProcedureRun PR-19",      None),
    ("test_procedure_run_integ_pr20.py",     "ProcedureRun PR-20",      None),
    ("test_procedure_run_integ_schema.py",   "ProcedureRun schema",     None),
    ("test_procedure_signature.py",      "Procedure signature",         None),
    ("test_supervisor_e2e.py",           "Supervisor E2E (subprocess)", None),
    ("test_040_ibis_depth.py",           "IBIS/Toulmin depth",         None),
    ("test_050_people_focus.py",         "People/Focus/Actors",        None),
    ("test_060_scenario.py",             "Scenario (MCP client)",      None),
    ("test_070_readme_scenario.py",      "README scenario",            None),
    ("test_080_hooks_kiro_cli.py",       "Hooks (kiro-cli)",           None),
    ("test_081_hooks_claude_code.py",    "Hooks (Claude Code)",        None),
    ("test_085_deployment.py",           "Deployment (bin/setup)",     None),
    ("test_claude_parity.py",            "Claude Code target parity",  "PYTEST"),
    ("test_episode_index_symlink.py",    "Episode-index symlink paths", None),
    ("test_090_acid.py",                 "ACID transactions",          None),
    ("test_095_atomic_batch.py",          "Atomic batch (deferred)",    None),
    ("test_091_audit.py",                "Audit log + replay",         None),
    ("test_096_decision_provenance.py",  "Decision provenance",        None),
    ("test_ibis_scope_placement_integ.py", "IBIS scope placement (graph)", None),
    ("test_097_conflict_retry.py",       "ConflictException retry",    None),
    ("_batch1_tests.py",                 "Audit: unit gaps (P1-5)",    None),
    ("_batch2_tests.py",                 "Audit: decorator gaps (P6)", None),
    ("_batch3_tests.py",                 "Audit: prepare gaps (P7)",   None),
    ("_batch4_tests.py",                 "Audit: filtering gaps (P8)", None),
    ("_batch56_tests.py",                "Audit: replay handlers (P9-10)", None),
    ("_batch7_tests.py",                 "Audit: idempotency (P11)",   None),
    ("_batch8_path_episode_tests.py",    "Audit: path+episode (P12)",  None),
    ("test_099_lifecycle_timestamps.py", "Lifecycle timestamps",       None),
    ("test_worker_model_integ.py",       "Per-task worker model (graph)", None),
    ("test_100_s3.py",                   "S3 tiering",                 None),
    ("test_credential_isolation.py",     "Credential isolation",       None),
    ("test_endpoint_cache.py",          "Endpoint cache",              None),
    ("test_graph_region.py",            "Graph AWS region resolution", "PYTEST"),
    ("test_setup_region.py",            "setup: graph region in configs + cron", "PYTEST"),
    ("test_graphsearch_max_text_length.py", "GraphSearch max_text_length", None),
    ("test_graphsearch_empty_query.py", "GraphSearch empty query", "PYTEST"),
    ("test_ibis_scope_placement.py",    "IBIS scope placement (graph-free)", "PYTEST"),
    ("test_110_integration_kiro_cli.py", "Integration (kiro-cli)",     "KIRO_CLI"),
    ("test_111_tooltrap_integration.py", "Integration (tooltrap)",     "KIRO_CLI"),
    ("test_slack_bridge_kiro_integration.py", "Integration (Slack bridge, kiro V2+V3)", "KIRO_CLI"),
    ("test_112_integration_claude_code.py", "Integration (Claude Code)", "CLAUDE_CODE"),
    ("test_120_web.py",                  "Web UI",                     "FASTAPI"),
    ("test_130_episodes.py",             "Episodes (local search)",    None),
    ("test_140_episode_index.py",         "Episode index (daemon)",     None),
    ("test_150_telemetry_unit.py",        "Telemetry (unit)",           None),
    ("test_151_telemetry_decorator.py",  "Telemetry (decorator)",      None),
    ("test_152_telemetry_upload.py",     "Telemetry (upload)",         None),
    ("test_153_telemetry_scenario.py",   "Telemetry (scenario)",       None),
    # Unit tests (pytest) — no graph/daemon required
    ("test_merge_results.py",            "Merge results (RRF)",        "PYTEST"),
    ("test_display_name.py",             "Display-name resolver",      "PYTEST"),
    ("test_episode_index_query.py",      "Lexical arm query/scope/size", "PYTEST"),
    ("test_episode_index_normalize.py",  "Episode index normalize",    "PYTEST"),
    ("test_episode_index_daemon_fixes.py", "Episode-index daemon fixes", "PYTEST"),
    ("test_bin_setup_daemon.py",         "bin/setup daemon",           "PYTEST"),
    ("test_graphquery_audit.py",         "GraphQuery mutation audit",  "PYTEST"),
    ("test_procinfo.py",                 "Process ancestry (procfs/ps)", "PYTEST"),
    ("test_tmux_pane_owned.py",          "Hook pane ownership (bells)", "PYTEST"),
    ("test_tmux_context_capture.py",     "Context level at park/stop", "PYTEST"),
    ("test_tmux_dotted_label.py",        "Dotted window label refused", "PYTEST"),
    ("test_start_budget.py",             "Episode-index launchd start budget", "PYTEST"),
    ("test_slack_bridge_skill.py",       "Slack bridge skill",         "PYTEST"),
    ("test_episode_index_client.py",     "Episode index client",       "PYTEST"),
    ("test_episode_index_lifecycle.py",  "Episode index lifecycle",    "PYTEST"),
    ("test_episode_index_uds_security.py", "Episode index UDS security", "PYTEST"),
    ("test_dual_backend.py",             "Dual backend routing",       "PYTEST"),
    ("test_episode_create_storage_mode.py", "Episode storage mode",    "PYTEST"),
    ("test_episode_storage_default.py",    "Episode storage default",   "PYTEST"),
    ("test_stop_hook_storage_mode.py",   "Stop hook storage mode",     "PYTEST"),
    ("test_episode_fulltext.py",         "Local episode full text",    "PYTEST"),
    ("test_stop_hook_tooltrap.py",      "Stop hook tooltrap",         "PYTEST"),
    ("test_session_identity.py",       "Unified session identity resolver", "PYTEST"),
    ("test_kiroom_session.py",         "KiRoom thread session",       "PYTEST"),
    ("test_kirocrew_shim_real_server.py", "KiroCrew shim + real MCP server", "PYTEST"),
    ("test_kirocrew_app_refresh.py",     "KiroCrew app copy refresh (unit)", "PYTEST"),
    ("test_prov_submit.py",            "Dispatch provenance: Submit order (T-PROV-01..03)", "PYTEST"),
    ("test_prov_frontier.py", "Dispatch provenance: frontier hop (T-PROV-04)", "PYTEST"),
    ("test_usi_attempt_telemetry.py", "Attempt telemetry (T-PROV-07)", "PYTEST"),
    ("test_hang_watchdog.py", "Per-test hang watchdog", "PYTEST"),
    ("test_worker_session_identity.py", "Worker session identity (3a/3b)", "PYTEST"),
    ("test_stop_hook_session.py",       "Stop hook session identity (4c/4d)", "PYTEST"),
    ("test_usi_unit_gaps.py",           "USI unit gaps (T-UNIT-03/10/11/12)", "PYTEST"),
    ("test_usi_unit_19_20.py",          "USI one channel/one writer (T-UNIT-19/20)", "PYTEST"),
    ("test_usi_relaunch_link.py",       "USI M2: relaunch fails closed on a session link failure", "PYTEST"),
    ("test_prov_attribution_walk.py",   "Dispatch provenance: attribution walk (T-PROV-06)", "PYTEST"),
    ("test_model_01.py",                "Formal models: TLC manifest coverage (T-MODEL-01)", "PYTEST"),
    ("test_named_agent_engine.py",      "Parked dispatch engine explicit (G8)", "PYTEST"),
    ("test_compress_dotted_name.py",    "Compressed log names keep the session (dotted run dirs)", "PYTEST"),
    ("test_worker_agent_config.py",     "Worker agent config from own install", "PYTEST"),
    ("test_stop_hook_v3.py",            "Stop hook kiro V3 engine",   "PYTEST"),
    ("test_stop_early_return.py",       "Stop hook early returns",    "PYTEST"),
    ("test_bin_setup_bridge_hooks.py",  "setup: Slack bridge hooks registered once", "PYTEST"),
    ("test_storage_mode_matrix.py",      "Storage mode matrix",        "PYTEST"),
    ("test_tooltrap.py",                  "Tooltrap hook (tool capture)", "PYTEST"),
    ("test_tooltrap_stage.py",             "Tooltrap S3 staging",         "PYTEST"),
    ("test_host_capture_toolactions.py",  "Host-capture ToolActions",    "PYTEST"),
    ("test_stitch_episode_chain.py",       "Stitch episode chain",        "PYTEST"),
    ("test_setup_retired_roles.py",      "Setup retired roles",        "PYTEST"),
    ("test_setup_tool_grants.py",        "Setup tool grants pin",      "PYTEST"),
    # Host integration: the KiroCrew app. Registered because the contract both
    # hosts depend on was otherwise ungated — and one of these suites is what
    # wrote a pytest tmpdir into 17 real ~/.kiro/agents configs.
    #
    # The whole directory, not a file per suite: a per-file list goes stale the
    # moment someone adds a suite, and a suite nobody registered is the exact
    # bug this entry exists to fix. Its conftest.py isolates HOME per test.
    ("../integrations/kirocrew/test",     "KiroCrew app",               "PYTEST"),
    # Integration tests — need graph container
    ("test_tooltrap_stage_integ.py",       "Tooltrap staging integ",      None),
    ("test_episode_search_since_until.py", "Episode search since/until", None),
    ("test_graphsearch_since_until.py",  "GraphSearch since/until",    None),
    ("test_hooks_kiro_cli_subprocess.py", "Hooks subprocess",          None),
    ("test_token_tracking.py",            "Token tracking",            None),
    ("test_scope_walk.py",                 "GraphSearch scope_walk",    None),
    ("test_context_scope.py",              "contextScope inheritance",  None),
    ("test_steering.py",                   "Steering (unit)",           "PYTEST"),
    ("test_steering_rule_create.py",       "SteeringRuleCreate (unit)", "PYTEST"),
    ("test_mca_staging.py",                "MCA episode staging",       "PYTEST"),
    ("test_mca_inject.py",                 "MCA start hook injection",  "PYTEST"),
    ("test_mca_critic_proc.py",            "MCA critic procedure",      "PYTEST"),
    ("test_global_procedures.py",          "Global procedure files",    "PYTEST"),
    ("test_mca_outcome.py",                "MCA critic outcome contract", "PYTEST"),
    ("test_mca_setup_integ.py",            "MCA procedures via real bin/setup + stop hook (container)", None),
    ("test_mca_output_steering.py",        "MCA output-matched steering", "PYTEST"),
    ("test_steering_hook_wiring.py",       "Steering hook wiring",      "PYTEST"),
    ("test_run_scope.py",                  "Run-dir scope-id",          "PYTEST"),
    ("test_state_trust.py",                "Run-dir state file trust",  "PYTEST"),
    # Control center (neptune-memory CLI + daemon) — temp HOMEs, no graph
    ("test_control_core.py",            "Control center: registry, bindings, launch contract", "PYTEST"),
    ("test_control_status.py",          "Control center: status + logs",      "PYTEST"),
    ("test_control_services.py",        "Control center: service wrappers",   "PYTEST"),
    ("test_control_core_hardening.py", "Control center: review hardening (registry, bindings, launch, CLI)", "PYTEST"),
    ("test_control_harness_kiro.py",    "Control center: kiro-cli adapter",   "PYTEST"),
    ("test_control_harness_claude.py",  "Control center: Claude Code adapter", "PYTEST"),
    ("test_control_harness_others.py",  "Control center: KiroCrew/tmux/KiRoom adapters", "PYTEST"),
    ("test_control_mcp.py",             "Control center: MCP management",     "PYTEST"),
    ("test_control_harness_hardening.py", "Control center: review hardening (harness adapters)", "PYTEST"),
    ("test_control_tool_hooks.py",      "Control center: tool-call capture + token tracking hooks", "PYTEST"),
    ("test_control_integ_kiro_cli.py",  "Control center: real kiro-cli turn via the launcher", "KIRO_CLI"),
    ("test_control_integ_claude_code.py", "Control center: real Claude Code turn via the launcher", "CLAUDE_CODE"),
    ("test_control_autobind.py",        "Control center: harness discovery + auto-bind", "PYTEST"),
    ("test_control_setup.py",           "Control center: setup + uninstall",  "PYTEST"),
    ("test_control_doctor.py",          "Control center: doctor",             "PYTEST"),
    ("test_control_update.py",          "Control center: updater",            "PYTEST"),
    ("test_control_update_refresh.py",  "Control center: post-update refresh (index daemon, tmux)", "PYTEST"),
    ("test_control_workeragent.py",     "Control center: supervisor worker agent config", "PYTEST"),
    ("test_control_daemon.py",          "Control center: daemon",             "PYTEST"),
    ("test_control_ops_hardening.py",  "Control center: review hardening (setup, doctor, updater, daemon)", "PYTEST"),
    ("test_showcase_unit.py",              "Showcase UI (in-process)",  "PYTEST"),
    ("test_human_active_heat_reset.py",    "Human-active heat reset",   "PYTEST"),
    ("test_steering_hook_subprocess.py",   "Steering hook subprocess",  None),
    ("test_steering_feedback.py",          "Steering feedback",         None),
    ("test_meaculpa.py",                  "MeaCulpa tool",              None),
    ("test_consult_expert.py",            "ConsultExpert submits a consult", None),
    ("test_meaculpa_bootstrap.py",        "MeaCulpa bootstrap",         None),
    ("test_meaculpa_setup_integ.py",      "MeaCulpa MI-05 real bin/setup bootstrap", None),
    ("test_scope_list_system.py",         "ScopeList system scopes",    None),
    ("test_meaculpa_docs.py",             "MeaCulpa docs",              None),
    ("test_steering_integration.py",       "Steering (integration)",    None),
    # Integration tests (pytest) — need daemon + graph
    ("test_episode_index_integration.py", "Episode index integration", "PYTEST"),
    # Unit tests (pytest) — no graph needed
    ("test_server_version.py",            "ServerVersion tool",         "PYTEST"),
    # Named worker tests
    ("test_named_worker.py",              "Named worker (unit)",        None),
    ("test_named_worker_integ.py",        "Named worker (integration)", None),
    ("test_live_dispatch.py",             "Live dispatch (unit)",       None),
    ("test_dispatch_budgets.py",          "Parked dispatch readiness budgets", "PYTEST"),
    ("test_mcp_ready.py",                 "MCP readiness marker", "PYTEST"),
    ("test_staging_dispatch.py",          "Staging dispatch (unit)",    None),
    ("test_game_day_live_dispatch.py",    "Game day live dispatch (E2E)", None),
    ("test_kiro_live_dispatch.py",       "Kiro-CLI live dispatch (real agent)", None),
    ("test_meaculpa_rca_live.py",        "MeaCulpa MI-03/04 real RCA (supervisor + worker + kiro-cli)", "KIRO_CLI"),
    ("test_consult_expert_live.py",      "ConsultExpert CE-L1 real consult (supervisor + worker + kiro-cli)", "KIRO_CLI"),
    ("test_session_continuity.py",        "Session continuity (parked agent)", None),
    # USI integration gates (kiro-cli V2; cases in _sess_integration.py)
    ("test_sess_11.py",                   "USI T-SESS-11 interactive convergence", None),
    ("test_sess_12.py",                   "USI T-SESS-12 redeploy survival", None),
    ("test_sess_13.py",                   "USI T-SESS-13 launch-path contract", None),
    ("test_sess_14.py",                   "USI T-SESS-14 named dispatch session", None),
    ("test_named_v3_marker_e2e.py",       "Real V3 parked dispatch waits for the MCP readiness marker", None),
    ("test_sess_09.py",                   "USI T-SESS-09 bare CLI convergence", None),
    ("test_sess_15.py",                   "USI T-SESS-15 engine switch keeps the session", None),
    # Shell tests — no graph needed, requires tmux
    ("test_process_name.py",              "Process name (tmux)",        None),
    ("test_placeholder.py",               "Placeholder (tmux)",         None),
    ("test_tmux_shell.py",                "Tmux shell tests",           None),
    # AST enforcement — no graph needed
    ("test_query_read_write.py",          "Query read/write separation", "PYTEST"),
    # Strands anonymous workers — pure mock, no graph
    ("test_cron_guard.py",                "Crontab guard active",        "PYTEST"),
    ("test_worker_install_cron.py",       "worker-install cron line has no setting flags", "PYTEST"),
    ("test_bin_setup_kiro_memory.py",     "setup disables kiro-cli built-in memory", "PYTEST"),
    ("test_bin_setup_kiro_memory_real.py", "setup kiro memory vs real kiro-cli", "PYTEST"),
    ("test_tmux_install_link.py",         "tmux install links tmux-window-create", "PYTEST"),
    ("test_nm_run_state.py",              "nm-run-state agent-iri writer", "PYTEST"),
    ("test_worker_install_launchd.py",    "worker-install LaunchAgent has no setting flags", "PYTEST"),
    ("test_redact.py",                    "output.log redactor",         "PYTEST"),
    ("test_strands_worker.py",            "Strands worker (unit)",       "PYTEST"),
    ("test_strands_capture.py",           "Strands worker capture",      "PYTEST"),
    ("test_worker_contract_kiro_v2.py",   "Worker contract (kiro-cli V2)", "KIRO_CLI"),
    ("test_usi_worker_gates.py",          "USI worker gates T-SESS-01/02/03/04/07/10 (kiro-cli V2)", "KIRO_CLI"),
    # test_worker_contract_kiro_v3.py: parked until V3 workers pass
    ("test_worker_contract_strands.py",   "Worker contract (Strands)",   None),
    ("test_strands_worker_integ.py",      "Strands worker failure paths (integration)", None),
    ("test_worker_loop_cmd.py",           "Worker-loop backend + cmd construction", "PYTEST"),
    ("test_worker_model.py",              "Per-task worker model",        "PYTEST"),
    ("test_jsonld_uri_property_validation.py", "Prefixed URI property validation (BUG-1)", "PYTEST"),
    ("test_worker_transient_crash_retry.py", "Worker transient-crash retry (BUG-3)", "PYTEST"),
    ("test_worker_retry_prompt.py",       "Retry prompt resumes, not redoes", "PYTEST"),
    ("test_slack_bridge_format.py",       "Slack bridge formatting + time", "PYTEST"),
    ("test_slack_bridge_dead_panes.py",   "Slack bridge dead panes (labels, prune)", "PYTEST"),
    # Backfill v2: every file is PYTEST; graph-backed ones are also in
    # conftest.FLEET_UNSAFE_PYTEST.
    ("test_bf2_g_scope_fixture.py",       "Backfill v2: local_graph/disposable_scope self-test (graph)", "PYTEST"),
    ("test_bf2_fault_proxy.py",          "Backfill v2: fault proxy + NM_FAULT_AT seam (graph)", "PYTEST"),
    ("test_bootstrap_engine.py",         "Bootstrap engine CLI", "PYTEST"),
    ("test_bf2_server_fixes.py",         "Backfill v2: server fixes, unit tier", "PYTEST"),
    ("test_bf2_owner_text.py",           "Backfill v2: owner text check", "PYTEST"),
    ("test_bf2_backfill_cli.py",         "Backfill v2: neptune-memory-backfill skeleton", "PYTEST"),
    ("test_bf2_session_flag.py",         "Backfill v2: --session on the write verbs", "PYTEST"),
    ("test_bf2_g_body.py",               "Backfill v2: full DECOMPOSE body (graph)", "PYTEST"),
    ("test_bf2_g_submit.py",             "Backfill v2: Submit failure surfaced (graph)", "PYTEST"),
    ("test_bf2_g_cancel_await.py",       "Backfill v2: cascade guard + run await (graph)", "PYTEST"),
    ("test_bf2_g_resources.py",          "Backfill v2: explicit-@id MERGE guard (graph)", "PYTEST"),
    ("test_bf2_g_backfill_cli.py",       "Backfill v2: backfill CLI scope read (graph)", "PYTEST"),
    ("test_bf2_verdict.py",              "Backfill v2: crash classifier", "PYTEST"),
    ("test_bf2_redaction.py",            "Backfill v2: redaction", "PYTEST"),
    ("test_bf2_g_redaction.py",          "Backfill v2: redaction (graph)", "PYTEST"),
    ("test_bf2_planner.py",              "Backfill v2: code planner", "PYTEST"),
    ("test_bf2_g_planner.py",            "Backfill v2: code planner (graph)", "PYTEST"),
    ("test_bf2_units.py",                "Backfill v2: unit model", "PYTEST"),
    ("test_bf2_core.py",                 "Backfill v2: run core gate", "PYTEST"),
    ("test_bf2_watermark.py",            "Backfill v2: watermark kinds and CAS", "PYTEST"),
    ("test_bf2_fetch_code.py",           "Backfill v2: code fetcher", "PYTEST"),
    ("test_bf2_fetch_code_github.py",    "Backfill v2: GitHub code source", "PYTEST"),
    ("test_bf2_procedure_lint.py",       "Backfill v2: procedure lints P1-P12, static", "PYTEST"),
    ("test_bf2_construal.py",            "Backfill v2: construal", "PYTEST"),
    ("test_bf2_construer_select.py",     "Backfill v2: construer selection", "PYTEST"),
    ("test_bf2_g_construal.py",          "Backfill v2: construal (graph)", "PYTEST"),
    ("test_bf2_nm_lines.py",             "Backfill v2: nm-line registry", "PYTEST"),
    ("test_bf2_registry.py",             "Backfill v2: registry dual reader", "PYTEST"),
    ("test_bf2_g_watermark_cas.py",      "Backfill v2: watermark CAS (graph)", "PYTEST"),
    ("test_bf2_g_registry.py",           "Backfill v2: registry (graph)", "PYTEST"),
    ("test_bf2_g_tags.py",               "Backfill v2: tag identity (graph)", "PYTEST"),
    ("test_bf2_notify.py",               "Backfill v2: local notify outbox", "PYTEST"),
    ("test_bf2_status_consumers.py",     "Backfill v2: status done predicate", "PYTEST"),
    ("test_bf2_interview.py",            "Backfill v2: record-answers", "PYTEST"),
    ("test_bf2_pin_unit.py",             "Backfill v2: pin", "PYTEST"),
    ("test_bf2_step.py",                 "Backfill v2: step", "PYTEST"),
    ("test_bf2_g_status.py",             "Backfill v2: status and answers (graph)", "PYTEST"),
    ("test_bf2_g_pin.py",                "Backfill v2: pin (graph)", "PYTEST"),
    ("test_bf2_fetch_github.py",         "Backfill v2: github pull request and issue fetcher", "PYTEST"),
    ("test_bf2_auth.py",                 "Backfill v2: preflight need map, lookup, refusal", "PYTEST"),
    ("test_bf2_g_preflight.py",          "Backfill v2: preflight (graph)", "PYTEST"),
    ("test_bf2_writer.py",               "Backfill v2: writer and coverage reads", "PYTEST"),
    ("test_bf2_link.py",                 "Backfill v2: link verb, cross-source links of units already written", "PYTEST"),
    ("test_bf2_enrich.py",               "Backfill v2: enrichment of linked units' claims, enrich verb", "PYTEST"),
    ("test_bf2_c_idempotency.py",        "Backfill v2: writer crash points and replay (graph)", "PYTEST"),
    ("test_bf2_exec.py",                 "Backfill v2: executor, fetcher contract, settle", "PYTEST"),
    ("test_bf2_g_exec.py",               "Backfill v2: executor end to end (graph)", "PYTEST"),
    ("test_bf2_status_fast.py",          "Backfill v2: status fast lines, gated and batched coverage check", "PYTEST"),
    ("test_bf2_status_panel.py",         "Backfill v2: status Retry offer and --list-projects for the panel", "PYTEST"),
    ("test_bf2_g_multisource.py",        "Backfill v2: two sources in one project (graph)", "PYTEST"),
    ("test_bf2_e2e_operator.py",         "Backfill v2: operator end to end, CLI + supervisor (graph)", "PYTEST"),
    ("test_embedding_providers.py",      "Embedding provider plugins", "PYTEST"),
    ("test_user_scope.py",               "User private scope /Users/{login}", "PYTEST"),
    # Rooms (graph + real episode-index daemon)
    ("test_rooms_create.py", "Rooms: create", None),
    ("test_rooms_feed_modes.py", "Rooms: feed modes", None),
    ("test_rooms_kiro_live.py", "Rooms: K1-K8 real kiro-cli agents (fleet launcher)", None),
    ("test_rooms_feed_render.py", "Rooms: feed render", None),
    ("test_rooms_feed_state.py", "Rooms: feed state", None),
    ("test_rooms_post_concurrent.py", "Rooms: post concurrent", None),
    ("test_rooms_post_errors.py", "Rooms: post errors", None),
    ("test_rooms_post_graph.py", "Rooms: post graph", None),
    ("test_rooms_migrate_to_graph.py", "Rooms: rooms-migrate-to-graph", None),
]

results = []

# ── Safety guard: ONLY local containers allowed ───────────────────────
# Tests clear the graph on startup. Running against a production graph
# will destroy all data. There is NO override — use the local test engine.
ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL", "")
gid = os.environ.get("NEPTUNE_GRAPH_ID", "")
sys.path.insert(0, os.path.dirname(_dir))
from neptune_memory.graph import _is_local_endpoint
if not ep or not _is_local_endpoint():
    print(f"FATAL: Tests MUST run against a local Neptune Analytics container.")
    print(f"  Tests CLEAR THE ENTIRE GRAPH on startup. All data will be destroyed.")
    print(f"  Start the test engine and run with:")
    print(f"    NEPTUNE_ANALYTICS_ENDPOINT_URL=http://localhost:9876 NEPTUNE_GRAPH_ID=local python3 test/test_all.py")
    print(f"  See test/README.md: the test engine runs only in the project's CI.")
    sys.exit(1)

# Pre-condition: graph backend is reachable
ep = os.environ.get("NEPTUNE_ANALYTICS_ENDPOINT_URL")
if ep:
    import urllib.request, urllib.error
    try:
        urllib.request.urlopen(f"{ep}/status", timeout=5)
    except (urllib.error.URLError, OSError) as e:
        print(f"FATAL: Cannot reach {ep}: {e}")
        sys.exit(1)

# Deploy sandbox before running tests — no supervisor for the test container.
# Suites that need a supervisor (ProcedureRun) start their own on-demand.
# This avoids races with worker tests (Submit→Claim) and supervisor E2E
# tests (which need exclusive dispatch queue access via --run-once).
setup = os.path.join(os.path.dirname(_dir), "bin", "setup")
proc = subprocess.run([sys.executable, setup, "--target", os.path.dirname(_dir),
                       "--no-supervisor"], env=_env)
if proc.returncode != 0:
    print("FATAL: bin/setup failed")
    sys.exit(1)

# Kill any stale supervisor on the TEST CONTAINER's dispatch queue.
# Previous runs may have left one alive (daemonized, PPID=1).
# This does NOT touch the live-graph supervisor (different queue).
import fcntl as _fcntl
sys.path.insert(0, _project_root)
from neptune_memory.dispatch import _dispatch_root as _get_dispatch_root
_dispatch_dir = _get_dispatch_root()
_test_lock = str(_dispatch_dir / "supervisor.lock")
if os.path.exists(_test_lock):
    for _attempt in range(5):
        _fd = os.open(_test_lock, os.O_RDWR)
        try:
            _fcntl.flock(_fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            _fcntl.flock(_fd, _fcntl.LOCK_UN)
            os.close(_fd)
            break  # lock is free — no supervisor
        except BlockingIOError:
            os.close(_fd)
            import re as _re
            _fuser = subprocess.run(["fuser", _test_lock], capture_output=True, text=True)
            if _fuser.returncode != 0:
                time.sleep(1.5)
                continue
            for _tok in _re.findall(r'\b(\d+)\b', _fuser.stdout):
                _pid = int(_tok)
                if _pid <= 100:
                    continue
                # Verify it's actually a supervisor before killing
                try:
                    with open(f"/proc/{_pid}/cmdline", "rb") as _cf:
                        _cmdline = _cf.read().decode("utf-8", errors="replace")
                    if "worker-supervisor" not in _cmdline:
                        continue
                except OSError:
                    continue
                try:
                    os.kill(_pid, signal.SIGTERM)
                    print(f"INFO: killed stale test-container supervisor (PID {_pid})")
                except ProcessLookupError:
                    pass
            time.sleep(1.5)
    else:
        print("FATAL: could not free test-container supervisor lock after 5 attempts")
        sys.exit(1)

# Suites that need a running supervisor to claim decompose tasks.
_SUPERVISOR_SUITES = {
    "test_procedure_run_integ.py",
    "test_procedure_run_integ_pipeline.py",
    "test_procedure_run_integ_scope.py",
    "test_procedure_run_integ_pr18.py",
    "test_procedure_run_integ_pr19.py",
    "test_procedure_run_integ_pr20.py",
    "test_procedure_run_integ_schema.py",
}

for script, desc, requires_env in SUITES:
    # A registered suite missing from DISK is a delivery gap and must be
    # surfaced as MISSING regardless of env availability — placed BEFORE the
    # env-gated SKIP branches, or a missing+env-gated suite reads as SKIP
    # and the gap this check exists for is hidden.
    _early_path = os.path.join(_dir, script)
    if not os.path.exists(_early_path):
        results.append((desc, "MISSING", f"registered but not on disk: {script}"))
        continue

    if requires_env == "PYTEST":
        pass  # pytest is a dev dep, always available; run via pytest below
    elif requires_env and not os.environ.get(requires_env):
        if requires_env == "KIRO_CLI":
            if not shutil.which("kiro-cli"):
                print("FATAL: kiro-cli not installed. Integration tests require kiro-cli.")
                print("  Install: npm install -g @anthropic-ai/kiro-cli")
                sys.exit(1)
        elif requires_env == "CLAUDE_CODE":
            # As with kiro-cli: a missing CLI must not let the run read as
            # passed. NM_SKIP_CLAUDE_CODE=1 is the explicit way to skip it.
            if not shutil.which("claude"):
                if os.environ.get("NM_SKIP_CLAUDE_CODE") == "1":
                    results.append((desc, "SKIP", "NM_SKIP_CLAUDE_CODE=1"))
                    continue
                print("FATAL: claude CLI not installed. The Claude Code integration test requires it.")
                print("  Install Claude Code, or set NM_SKIP_CLAUDE_CODE=1 to skip that test.")
                sys.exit(1)
        elif requires_env == "FASTAPI":
            try:
                import fastapi  # noqa: F401
            except ImportError:
                results.append((desc, "SKIP", "pip install .[web] not done"))
                continue
        else:
            results.append((desc, "SKIP", f"set {requires_env}"))
            continue

    path = os.path.join(_dir, script)

    env = dict(_env)

    # Scope PYTHONPATH to suites that need it (steering integration test
    # does module-level mock.patch before sys.path.insert runs).
    if script in _PYTHONPATH_SUITES:
        _pythonpath = _project_root + (os.pathsep + os.environ["PYTHONPATH"] if "PYTHONPATH" in os.environ else "")
        env["PYTHONPATH"] = _pythonpath

    # Start supervisor on-demand for suites that need it
    _supervisor_proc = None
    if script in _SUPERVISOR_SUITES:
        _log_fd = os.open(os.path.join(_dir, "supervisor-procrun.log"),
                          os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        _sup_log = os.fdopen(_log_fd, "w")
        _supervisor_proc = subprocess.Popen(
            [sys.executable, "-u", os.path.join(os.path.dirname(_dir), "bin", "worker-supervisor"),
             "--max-workers", "2", "--worker-agent", "NeptuneMemory",
             "--worker-options=--trust-all-tools",
             # Deliberate local-container use — without this the supervisor
             # refuses the localhost endpoint override with exit 2.
             "--allow-local"],
            env=env, cwd=os.path.dirname(_dir),
            stdout=_sup_log, stderr=subprocess.STDOUT
        )
        time.sleep(3)
        if _supervisor_proc.poll() is not None:
            print(f"  WARNING: supervisor exited (rc={_supervisor_proc.returncode})")
            _supervisor_proc = None
            _sup_log.close()
        else:
            print(f"  INFO: supervisor started (PID {_supervisor_proc.pid})")

    print(f"\n{'='*60}")
    print(f"  {desc}  ({script})")
    print(f"{'='*60}\n")

    try:
        # R12: PASS needs exit 0 and evidence that a case executed.
        status, note = _run_suite(path, requires_env, env)
        results.append((desc, status, note))
    finally:
        # Stop supervisor if we started one (even on interrupt)
        if _supervisor_proc is not None:
            _supervisor_proc.terminate()
            try:
                _supervisor_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                _supervisor_proc.kill()
                _supervisor_proc.wait()
            # Kill orphaned workers (launched with start_new_session=True).
            # PID files are named {encoded_task_iri}.{pid} — extract PID
            # from the filename suffix, then verify via starttime before kill.
            from neptune_memory.dispatch import process_alive_with_pid_file
            _active_dir = str(_dispatch_dir / "pids")
            if os.path.isdir(_active_dir):
                for _pidfile in os.listdir(_active_dir):
                    _pidpath = os.path.join(_active_dir, _pidfile)
                    # PID is the suffix after the last dot
                    _parts = _pidfile.rsplit(".", 1)
                    if len(_parts) != 2 or not _parts[1].isdigit():
                        continue
                    _wpid = int(_parts[1])
                    if process_alive_with_pid_file(_wpid, _pidpath):
                        try:
                            os.kill(_wpid, signal.SIGTERM)
                        except (ProcessLookupError, OSError):
                            pass
                time.sleep(1)
            _sup_log.close()
            print(f"  INFO: supervisor stopped (PID {_supervisor_proc.pid})")

# Summary
print(f"\n{'='*60}")
print(f"  ALL SUITES")
print(f"{'='*60}\n")

total_pass = sum(1 for _, s, _ in results if s == "PASS")
total_fail = sum(1 for _, s, _ in results if s == "FAIL")
total_skip = sum(1 for _, s, _ in results if s == "SKIP")
total_missing = sum(1 for _, s, _ in results if s == "MISSING")

for desc, status, note in results:
    mark = {"PASS": "✓", "FAIL": "✗", "SKIP": "○", "MISSING": "?"}[status]
    print(f"  {mark} {desc:<35} {status}  {note}")

print()
line = f"Total: {total_pass} passed, {total_fail} failed, {total_skip} skipped"
if total_missing:
    line += f", {total_missing} missing"
w = len(line) + 4
print("┌" + "─" * w + "┐")
print(f"│  {line}  │")
print("└" + "─" * w + "┘")

_cron_violations = _cron_guard.violations()
if _cron_violations:
    print("\nFAIL: crontab write attempted during tests:\n" + _cron_violations)
_leaks = _prod_path_leaks()
if _leaks:
    print("\nFAIL: test output reached production paths:\n  " + "\n  ".join(_leaks[:10]))
sys.exit(1 if total_fail or total_missing or _cron_violations or _leaks else 0)
