# hosted_install fixtures (T139)

Planted workflows and scripts for `test/ci/test_hosted_install_pinned.py`.

- `bad/<form>.yml`: one unpinned installer form each; the scan must reject it.
  This includes forms the scan cannot check (a variable or substitution as
  the command word, `eval`, an alias, a quote spanning lines, `make`/`tox`/
  `nox`/`just`), which fail closed, and `positional-*` forms where a
  `"$@"`/`$1` wrapper is called with an installer, or an `sh -c` script
  runs `"$@"`/`$0` from the words after it (T144), and `uv-sync-*`/
  `uv-export-*`/`uv-run-*` forms run after `cd`/`pushd`, under a
  `working-directory` or with `--directory`/`--project` (T144; `uv run`
  added 2026-11-02, since it syncs that directory's uv.lock first). The
  T144 fix-forward 2 forms (wave-6 1c review M1): `env-chdir-*` and
  `sudo-chdir-*` (`env -C`/`--chdir`, `sudo -D`); `uv-project-*`,
  `uv-working-directory-*`, `uv-config-file-*` and `uv-index-*` (uv location,
  settings and index variables set by a prefix, `env`, `export`/`declare`,
  a bare assignment, a step/job/workflow `env:` or `GITHUB_ENV`, and the
  matching uv options); `pipe-*`, `redirect-bash`, `heredoc-*` (a shell or
  interpreter reading code from stdin, even when the code installs nothing:
  default deny); `procsub-*` (process substitution); `eval-benign` (every
  `eval` fails); and `hatch-*`, `pipenv-*`, `rye-*`, `pixi-*`, `poetry-env-*`,
  `pdm-venv-*`, `conda-env-*`, `mamba-*`.
- `good/<form>.yml`: lockfile-only installs (`uv sync --frozen`/`--locked`,
  the hashed pip form), a workflow with no install, unrelated variables and an
  `env -C` that wraps no install, and interpreters asked only for their
  version; the scan must accept.
- `allowlist_bad/<form>.yml`: the wave-6 1c re-review round-3 forms (a
  custom or env-prefixed `shell:`, `container.env`, GITHUB_ENV/GITHUB_PATH
  writes, run-time rewrites of `uv.lock`/`uv.toml`/`pyproject.toml`, local,
  docker and reusable `uses:`, unlisted wrappers and interpreters, `cd` in a
  subshell), plus one `only-<rule>` witness per allowlist rule. Each must fail
  `_policy` for the rule `ALLOW_REASONS` names; every `bad/` form must fail
  `_policy` too.
- `allowlist_good/<form>.yml`: the shapes the allowlist carries (the
  `test-roots.yml` steps, frozen uv commands, read-only git); `_policy` must
  accept them.
- `composite/`: a composite action and a reusable workflow that install from
  PyPI, plus callers. The test copies them into a temporary `.github` tree.
  The action file is not named `action.yml` here so that
  `test/ci/test_workflow_policy.py`'s repository scan does not pick it up.
- `scripts/`: a fixture repository root whose run steps call `ci/setup.sh`
  (which calls `ci/more.sh`) and `tools/bootstrap.py`.

None of these files run in CI; they are data.
