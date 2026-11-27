# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Telemetry epic F7/F8: cron-line quoting, worker-loop graph-id validation,
and the NEPTUNE_MEMORY_WORKER_METRICS override.

- bin/worker-install shell-quotes each env value in the cron line, so a value
  containing spaces (or quotes, or $) round-trips through `sh -c ... env`.
- bin/worker-loop refuses to start on a malformed NEPTUNE_GRAPH_ID.

worker-install runs against a fake `crontab` on PATH with HOME/XDG dirs in a
temp dir — the real crontab is never read or written.

A pytest file: no graph, no network.
"""

import os
import re
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
WORKER_INSTALL = REPO / "bin" / "worker-install"
WORKER_LOOP = REPO / "bin" / "worker-loop"
MARKER = "# neptune-memory-supervisor"

TRICKY = {
    "NEPTUNE_GRAPH_ID": "g-test1234",
    "NEPTUNE_MEMORY_AWS_PROFILE": "has space NEPTUNE_X=injected ",
    "NEPTUNE_TMUX_SESSION": "it's $HOME `id` \"q\"",
    "AWS_DEFAULT_REGION": "us-west-2",
    "NEPTUNE_MEMORY_AGENT_NAME": "pct%d 100%",
}


def _tmp_env(tmp: str) -> dict:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("NEPTUNE_", "AWS_PROFILE"))}
    env.update({
        "HOME": tmp,
        "XDG_RUNTIME_DIR": os.path.join(tmp, "run"),
        "XDG_DATA_HOME": os.path.join(tmp, "data"),
        "TMPDIR": tmp,
        "NEPTUNE_MEMORY_NO_LAUNCHD": "1",
        "NEPTUNE_MEMORY_TELEMETRY_DIR": os.path.join(tmp, "telemetry"),
        "NEPTUNE_MEMORY_AUDIT_DIR": os.path.join(tmp, "audit"),
        "NEPTUNE_MEMORY_SUPERVISOR_LOG": os.path.join(tmp, "supervisor.jsonl"),
        "NEPTUNE_MEMORY_WORKER_METRICS": os.path.join(tmp, "worker-metrics.jsonl"),
    })
    os.makedirs(env["XDG_RUNTIME_DIR"], exist_ok=True)
    return env


def _install(tmp: str, extra: dict):
    fakebin = Path(tmp, "fakebin")
    fakebin.mkdir()
    captured = Path(tmp, "crontab.out")
    crontab = fakebin / "crontab"
    crontab.write_text(textwrap.dedent(f"""\
        #!/bin/sh
        if [ "$1" = "-l" ]; then echo "no crontab for test" >&2; exit 1; fi
        cat > '{captured}'
        """))
    crontab.chmod(0o755)
    env = _tmp_env(tmp)
    env["PATH"] = f"{fakebin}{os.pathsep}{env.get('PATH', '/usr/bin:/bin')}"
    env.update(extra)
    p = subprocess.run(["bash", str(WORKER_INSTALL), "install"], env=env,
                       capture_output=True, text=True, timeout=60)
    return p, env, captured


# ── Cron-line quoting ────────────────────────────────────────────────

def test_values_with_spaces_round_trip_through_sh_env():
    with tempfile.TemporaryDirectory() as tmp:
        p, env, captured = _install(tmp, TRICKY)
        assert p.returncode == 0, p.stdout + p.stderr

        lines = [ln for ln in captured.read_text().splitlines() if MARKER in ln]
        assert len(lines) == 1, captured.read_text()
        line = lines[0]
        assert line.startswith("* * * * * "), line
        # cron turns every unescaped % into a newline: all must be \%.
        assert not re.search(r"(?<!\\)%", line), line
        # Simulate cron: it strips the backslash from \% before /bin/sh.
        cmd = line[len("* * * * * "):].replace("\\%", "%")
        # Replace the supervisor invocation with `env`, keep the assignments.
        idx = cmd.index(" --ensure-running")
        head = cmd[:idx]
        # head = "<assignments> <python> <supervisor>": drop the last two words.
        assigns = head.rsplit(" ", 2)[0]
        out = subprocess.run(["sh", "-c", f"{assigns} env"], capture_output=True,
                             text=True, env={}, timeout=30)
        assert out.returncode == 0, out.stderr
        got = dict(ln.split("=", 1) for ln in out.stdout.splitlines() if "=" in ln)
        for k, v in TRICKY.items():
            assert got.get(k) == v, f"{k} did not round-trip: {line}"
        assert "NEPTUNE_X" not in got
        assert got.get("PATH") == env["PATH"]


def test_newline_in_value_is_rejected():
    with tempfile.TemporaryDirectory() as tmp:
        p, _env, captured = _install(
            tmp, {"NEPTUNE_GRAPH_ID": "g-test1234",
                  "NEPTUNE_TMUX_SESSION": "work\n* * * * * evil"})
        assert p.returncode != 0, p.stdout + p.stderr
        assert "NEPTUNE_TMUX_SESSION contains a newline" in p.stderr
        assert not captured.exists(), "crontab must not be written"


def test_checkout_path_with_space_and_percent_is_quoted():
    """The python and supervisor paths are quoted like the env values."""
    import shutil
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp, "my repo 100%x")
        (repo / "bin").mkdir(parents=True)
        shutil.copy(WORKER_INSTALL, repo / "bin" / "worker-install")
        marker = Path(tmp, "ran")
        sup = repo / "bin" / "worker-supervisor"
        sup.write_text(f"import sys; open({str(marker)!r}, 'w').write(' '.join(sys.argv[1:]))\n")
        fakebin = Path(tmp, "fakebin"); fakebin.mkdir()
        # No .venv in this fake checkout, so the cron line runs bare
        # `python3`; the build fleet may have none on PATH. An exec shim,
        # not a symlink: on the package build sys.executable is a wrapper that needs
        # its own location and runtime env (same approach as
        # test_worker_install_cron.py).
        import shlex
        shim = ["#!/bin/sh"]
        for var in ("ENVROOT", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "PYTHONHOME"):
            if os.environ.get(var):
                shim.append(f"{var}={shlex.quote(os.environ[var])}; export {var}")
        shim.append(f'exec {shlex.quote(sys.executable)} "$@"')
        (fakebin / "python3").write_text("\n".join(shim) + "\n")
        (fakebin / "python3").chmod(0o700)
        captured = Path(tmp, "crontab.out")
        (fakebin / "crontab").write_text(textwrap.dedent(f"""\
            #!/bin/sh
            if [ "$1" = "-l" ]; then echo "no crontab for test" >&2; exit 1; fi
            cat > '{captured}'
            """))
        (fakebin / "crontab").chmod(0o755)
        env = _tmp_env(tmp)
        env["NEPTUNE_GRAPH_ID"] = "g-test1234"
        env["PATH"] = f"{fakebin}{os.pathsep}{env.get('PATH', '/usr/bin:/bin')}"
        subprocess.run(["bash", str(repo / "bin" / "worker-install"), "install"],
                       env=env, capture_output=True, text=True, timeout=60)
        lines = [ln for ln in captured.read_text().splitlines() if MARKER in ln]
        assert len(lines) == 1, captured.read_text()
        assert not re.search(r"(?<!\\)%", lines[0]), lines[0]
        cmd = lines[0][len("* * * * * "):].split(" " + MARKER)[0].replace("\\%", "%")
        # Cron-like minimal PATH: only the shim dir and /bin.
        out = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True,
                             env={"PATH": f"{fakebin}{os.pathsep}/bin",
                                  "HOME": tmp}, timeout=60)
        assert out.returncode == 0, out.stderr
        assert marker.read_text() == "--ensure-running"


# ── worker-loop graph-id validation ──────────────────────────────────

def _run(graph_id: str, *args: str):
    with tempfile.TemporaryDirectory() as tmp:
        env = _tmp_env(tmp)
        env["NEPTUNE_GRAPH_ID"] = graph_id
        return subprocess.run([sys.executable, str(WORKER_LOOP), *args], env=env,
                              capture_output=True, text=True, timeout=120)


def test_refuses_bad_graph_id():
    bad = "g-example001 NEPTUNE_MEMORY_AWS_PROFILE=neptune-memory "
    p = _run(bad, "--task", "T-00000000")
    assert p.returncode != 0
    assert "NEPTUNE_GRAPH_ID" in p.stderr
    assert repr(bad) in p.stderr


def test_refuses_trailing_newline_and_slash():
    # fullmatch: re.match's "$" would admit a trailing "\n".
    # Every value is checked; the case fails if any one is admitted.
    failures = []
    for bad in ("g-abc\n", "g-x/../y", "g x"):
        p = _run(bad, "--task", "T-00000000")
        if p.returncode == 0:
            failures.append(f"{bad!r}: exit 0")
        elif "refusing to start" not in p.stderr:
            failures.append(f"{bad!r}: no 'refusing to start' in {p.stderr[-500:]!r}")
    assert not failures, failures


def test_empty_graph_id_is_treated_as_unset():
    # Matches worker-supervisor: "" is unset, not malformed.
    p = _run("", "--help")
    assert "refusing to start" not in p.stderr


def test_good_graph_id_passes_check():
    p = _run("local", "--help")
    assert p.returncode == 0, p.stderr[-2000:]
    assert "refusing to start" not in p.stderr


# ── NEPTUNE_MEMORY_WORKER_METRICS override ───────────────────────────

def test_env_overrides_metrics_path():
    with tempfile.TemporaryDirectory() as tmp:
        env = _tmp_env(tmp)
        env["NEPTUNE_GRAPH_ID"] = "local"
        code = textwrap.dedent(f"""\
            import importlib.machinery, importlib.util
            ld = importlib.machinery.SourceFileLoader("wl", {str(WORKER_LOOP)!r})
            spec = importlib.util.spec_from_loader("wl", ld)
            m = importlib.util.module_from_spec(spec); ld.exec_module(m)
            print(m._WORKER_METRICS_LOG)
            """)
        p = subprocess.run([sys.executable, "-c", code], env=env,
                           capture_output=True, text=True, timeout=120)
        assert p.returncode == 0, p.stderr[-2000:]
        assert p.stdout.strip().splitlines()[-1] == env["NEPTUNE_MEMORY_WORKER_METRICS"]


# ── Named worker end status ──────────────────────────────────────────

def test_failed_dispatch_is_error():
    with tempfile.TemporaryDirectory() as tmp:
        env = _tmp_env(tmp)
        env["NEPTUNE_GRAPH_ID"] = "local"
        code = textwrap.dedent(f"""\
            import importlib.machinery, importlib.util
            ld = importlib.machinery.SourceFileLoader("wl", {str(WORKER_LOOP)!r})
            spec = importlib.util.spec_from_loader("wl", ld)
            m = importlib.util.module_from_spec(spec); ld.exec_module(m)
            f = m._named_end_status
            print(f(False, "failed"), f(False, "blocked"), f(True, None), f(False, None), f(False, "busy"))
            """)
        p = subprocess.run([sys.executable, "-c", code], env=env,
                           capture_output=True, text=True, timeout=120)
        assert p.returncode == 0, p.stderr[-2000:]
        assert (p.stdout.strip().splitlines()[-1]
                == "('error', 'other') ('error', 'other') ('error', 'other') ('success', None) ('success', None)")


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
