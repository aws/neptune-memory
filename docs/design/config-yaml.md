# Design: Local Configuration (`config.yaml`)

**Version:** 2.32.6
**Status:** Approved

## Problem

Supervisor settings (`--max-workers`, `--worker-agent`, `--worker-options`)
were hardcoded in three independent locations:

1. `bin/setup` — the `Popen` call that launches the supervisor
2. Crontab `--ensure-running` entries — repeated on every machine
3. Manual starts — typed ad-hoc at the shell

When a setting changes (e.g., max_workers from 4 to 32), all three must be
edited. They drift. The crontab entry and setup's Popen had already diverged
at the time of this feature (setup: 4, crontab examples: 32).

## Solution

A single YAML file at `~/.neptune-memory/config.yaml`, created by `bin/setup`,
read by all consumers. CLI arguments override file values. The file is the
single source of truth; consumers that cannot read it fall back to hardcoded
defaults identical to the pre-feature behavior.

### File Location

```
~/.neptune-memory/config.yaml
```

Overridable via `NEPTUNE_MEMORY_HOME` environment variable (same as other
NeptuneMemory state). The env var is evaluated at import time — changing it
after `import neptune_memory.config` has no effect. File permissions: `0600`.
Directory permissions: `0700`.

### Schema

Two-level YAML: sections containing flat key-value pairs.

```yaml
# ~/.neptune-memory/config.yaml
supervisor:
  max_workers: 4
  worker_agent: NeptuneMemory
  worker_options: "--trust-all-tools"
```

The canonical defaults live in `neptune_memory/config.py::_DEFAULTS`. This is
the single definition — all other references (bin/setup, supervisor fallback,
tests, this doc) derive from it.

## Contracts

### C1: Never Overwrite

`ensure_defaults(config)` adds missing keys with their defaults. It never
modifies a key that already exists. A user who sets `max_workers: 32` keeps
that value forever, regardless of how many times `bin/setup` runs or what
`_DEFAULTS` says.

**Consequence:** Changing a default value in `_DEFAULTS` does NOT propagate to
existing installations. See [Extension Guide](#changing-a-default) below.

### C2: Fail-Safe Load

`load_config()` returns `{}` (empty dict) for every failure mode:
- File does not exist
- File is empty
- File contains invalid YAML
- File contains valid YAML that is not a mapping (scalar, list)
- File is unreadable (permissions, deleted between check and open)
- File is a symlink (rejected atomically via `O_NOFOLLOW` — no TOCTOU)

No exception escapes `load_config()`. The `except` clause covers both
`yaml.YAMLError` and `OSError` (which includes `PermissionError`,
`FileNotFoundError`, `IsADirectoryError`). Symlinks are rejected atomically
by `O_NOFOLLOW` on the `os.open` call. Callers always get a dict.

### C3: Atomic Write

`save_config()` writes to a `.tmp` file then renames into place. Readers never
see a partial write. On write failure, the temp file is cleaned up and the
original is untouched. The `.tmp` file is opened with `O_NOFOLLOW` to reject
symlink attacks. The directory permissions are enforced to `0700` on every save,
even if the directory pre-existed with weaker permissions.

**Note:** Atomic write prevents partial file visibility but does NOT serialize
concurrent writers. Two concurrent `bin/setup` runs both doing load → modify →
save can lose intermediate changes (last writer wins). This is acceptable
because setup rarely runs concurrently. No file locking is used.

### C4: CLI Overrides Config

`bin/worker-supervisor` uses config values as `argparse` defaults. Any CLI
argument overrides the config value. This preserves backward compatibility —
existing scripts with explicit `--max-workers 4` behave identically.

## Fallback Chain

Three layers ensure that the absence of `config.yaml` is never a failure:

```
Layer 1: config.yaml exists → load it → ensure_defaults fills gaps
Layer 2: config.yaml missing/broken → load_config returns {} → ensure_defaults fills all keys from _DEFAULTS
Layer 3: config.py import fails → worker-supervisor except block uses hardcoded dict
```

**Layer 3** exists in `bin/worker-supervisor::main()`:

```python
try:
    from neptune_memory.config import get_supervisor_config
    cfg = get_supervisor_config()
except Exception:
    cfg = {"max_workers": 4, "worker_agent": "NeptuneMemory",
           "worker_options": "--trust-all-tools"}
```

This catches broken installations where `neptune_memory` is not importable at
all (e.g., missing `pyyaml` dependency). The hardcoded values MUST match
`_DEFAULTS["supervisor"]`.

### Invariant: Fallback ≡ Defaults

The hardcoded fallback dict in `worker-supervisor` MUST match
`_DEFAULTS["supervisor"]` in `config.py`. If `_DEFAULTS` is updated, the
fallback must be updated in the same commit. Tests should enforce this (see
[Testing Gaps](#testing-gaps)).

## Deployment Safety

### Fresh Install (No Prior State)

1. User runs `bin/setup`
2. `_ensure_config()` → `load_config()` returns `{}` → `ensure_defaults({})` adds all keys → `save_config()` writes file
3. `_ensure_supervisor()` reads config → launches with config values
4. Result: Identical to pre-feature behavior (defaults = previous hardcoded values)

### Upgrade (Code Updated, Setup Not Yet Run)

1. New code deployed, `bin/setup` not yet re-run
2. `config.yaml` does not exist
3. Supervisor starts → imports `get_supervisor_config` → `load_config()` returns `{}` → `ensure_defaults` fills from `_DEFAULTS` → returns defaults
4. Result: Identical to pre-feature behavior, except `--worker-options` defaults
   to `"--trust-all-tools"` (previously empty string in argparse, but all
   existing deployments already pass this flag via crontab/manual invocation —
   this codifies operational reality, not a behavior change for any known
   deployment)

### Upgrade (Code Updated, Setup Re-run)

1. `bin/setup` runs → `_ensure_config()` creates `config.yaml` with defaults
2. Supervisor restarts → reads config → same values
3. Result: Identical to pre-feature behavior, now with a config file for future edits

### User Has Customized Config

1. User previously set `max_workers: 32`
2. New code adds a key to `_DEFAULTS` (e.g., `tick_interval: 1`)
3. `bin/setup` runs → `ensure_defaults` adds `tick_interval: 1`, leaves `max_workers: 32`
4. Result: Customization preserved, new key added

### Concurrent Setup and Cron

`bin/setup` calls `_ensure_config()` (step 6) then `_ensure_supervisor()` (step
7). The cron `--ensure-running` can fire between these steps. This is safe:
`save_config()` uses atomic rename (C3), and `ensure_defaults()` is idempotent.
The cron-launched supervisor reads either the pre-update file or the
post-update file — never a partial write. Both are valid states.

## Rollforward and Rollback

### Rolling Forward (v2.32.5 → v2.32.6)

- **Before setup runs:** Supervisor uses Layer 2/3 fallback → identical behavior
- **After setup runs:** `config.yaml` created → identical behavior (defaults match)
- **No coordination required:** The supervisor, setup, and crontab can be updated in any order
- **New dependency:** `pyyaml>=6.0,<7` — must be installed before `config.py` can be imported. If not installed, Layer 3 catches the `ImportError`

### Rolling Back (v2.32.6 → v2.32.5)

- **config.yaml file persists:** The old code does not read it. It sits inert at `~/.neptune-memory/config.yaml`. No harm.
- **Supervisor reverts:** Old `worker-supervisor` has hardcoded defaults in argparse. No config.py import. Works exactly as before.
- **bin/setup reverts:** Old setup does not call `_ensure_config()`. Does not touch `config.yaml`.
- **pyyaml dependency:** Remains installed. No conflict — it's not imported by old code.
- **Cleanup (optional):** `rm ~/.neptune-memory/config.yaml` removes the inert file. Not required.

### Partial Rollback (Mixed Versions)

If `bin/setup` is at v2.32.6 but `worker-supervisor` is at v2.32.5 (or vice versa):

- **Setup v2.32.6 + Supervisor v2.32.5:** Setup creates `config.yaml`. Old supervisor ignores it (no import). Uses its hardcoded defaults. Safe.
- **Setup v2.32.5 + Supervisor v2.32.6:** No `config.yaml` exists. New supervisor's `get_supervisor_config()` returns `{}` → defaults applied. Safe.

**Conclusion:** No version coordination is required. Every combination of old/new setup + old/new supervisor produces correct behavior.

## Extension Guide

### Adding a New Key to an Existing Section

1. Add the key and default to `_DEFAULTS` in `config.py`
2. Update the fallback dict in `worker-supervisor::main()` (if in the `supervisor` section)
3. Update this design doc's schema example
4. Consumers read it via `config["supervisor"]["new_key"]`
5. Existing installations get the key on next `bin/setup` run

### Adding a New Section

1. Add the section to `_DEFAULTS`:
   ```python
   _DEFAULTS = {
       "supervisor": { ... },
       "episode_search": {"daemon_port": 9200},
   }
   ```
2. Add a convenience function (like `get_supervisor_config`) if warranted
3. Consumer reads via `config["episode_search"]["daemon_port"]`
4. Existing installations get the section on next `bin/setup` run

### Changing a Default

`ensure_defaults` will NOT propagate the change to existing files (C1: Never
Overwrite). Options:

- **Document in CHANGELOG:** "Default for X changed from A to B. Edit
  `~/.neptune-memory/config.yaml` to adopt the new default."
- **One-time migration:** Add logic in `ensure_defaults` or a dedicated
  migration function that detects the old default and replaces it. This
  violates C1 and MUST be documented with a comment explaining why.
- **Rename the key:** Add the new-named key with the new default. Deprecate
  the old key. Consumers check new key first, fall back to old key.

### Removing a Key

Dead keys sit harmlessly in the file. `ensure_defaults` does not remove
unknown keys. If cleanup is desired, add a migration step. Not urgent —
stale keys are benign.

## Testing Gaps

The current test suite covers the config.py module thoroughly (20 tests
including PermissionError recovery, symlink rejection, and fallback invariant).
Addressed gaps:

1. **Fallback invariant:** `TestFallbackInvariant` parses `worker-supervisor`
   source and asserts the hardcoded fallback dict matches `_DEFAULTS["supervisor"]`.
2. **PermissionError:** `test_permission_error_returns_empty` confirms
   `load_config()` returns `{}` when the file is unreadable.
3. **Symlink rejection:** `test_symlink_refused` confirms `load_config()`
   returns `{}` when config.yaml is a symlink.

Remaining gap:

1. **bin/setup integration:** No test verifies that `_ensure_config()` +
   `_ensure_supervisor()` correctly passes config values to the supervisor
   Popen call. This is tested implicitly by Fargate CI (supervisor starts
   and works), but a unit test would catch regressions faster.

## Future Considerations

- **Schema version field:** If migration logic grows beyond "add missing keys,"
  a `version: 1` field in the yaml would let `ensure_defaults` know what shape
  to expect. For three supervisor keys, this is premature. For ten sections
  with breaking changes, it becomes necessary.
- **Additional consumers:** The episode-index daemon, steering hooks, and
  audit subsystem could all benefit from config.yaml settings. The extension
  guide above covers how to add them.
- **Environment variable override per-key:** Currently only `NEPTUNE_MEMORY_HOME`
  affects config.py (the directory). Per-key env overrides (e.g.,
  `NEPTUNE_MEMORY_MAX_WORKERS`) are not implemented. Add if needed.
