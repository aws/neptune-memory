# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The ``generated-up-to-date`` check, split by tree (R13, R27; design 5.5).

Runs every generator whose inputs the tree under test holds and fails when a
committed output differs from what the inputs generate. The check never writes:
the fix is to run the generator named in the failure message and commit its
output.

Two modes:

- ``hosted`` (the GitHub PR check): regenerates only outputs of public inputs,
  the trusted-lane shard lists from ``tests/registry.toml``. The unit-h
  matrix is not committed (``registry_gen.unit_h_matrix`` runs where it is
  read; test/ci/test_floors_baseline.py checks two generations are
  byte-identical), and the floors baseline is checked by the registry rules,
  not here. It reads no internal path and imports nothing from
  ``edition/``, so it runs on the public export as is, and an internal file in
  the tree (stale or broken) cannot affect it.
- ``internal`` (internal and vendoring CRs): checks the public outputs and the
  rest, ``ci/fargate/nm-suite.json`` from both registries and
  ``ci/fargate/nm-suite.infra.json``. It fails closed when the internal inputs
  are missing instead of falling back to hosted.

``--mode`` defaults to ``internal`` when ``edition/test/registry.internal.toml``
is present and ``hosted`` otherwise; CI jobs pass it explicitly.

A new generator joins by adding one row to ``CHECKS`` with the modes it runs
in. A generator whose inputs include an internal path is internal-only.

Exit codes: 0 current, 1 stale (diffs on stdout), 2 a generator could not run
(missing inputs or inconsistent registry; message on stderr).

Usage::

    python tests/check_generated.py [--mode hosted|internal] [--root PATH]

Standard library only. Generators are called through their public functions;
this module adds no generation logic of its own.
"""

import argparse
import sys
from pathlib import Path

# The generators live next to this file; import them from here so --root only
# chooses the inputs, never the code.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import registry_gen  # noqa: E402

REPO = registry_gen.REPO
MODES = ("hosted", "internal")


def _registry_outputs(root, mode):
    """Drift of the registry generator's outputs for ``mode``."""
    return registry_gen.drift(root, mode)


# (name, modes it runs in, fn(root, mode) -> list of diffs, command that fixes it)
CHECKS = (
    ("registry_gen", MODES, _registry_outputs, "python tests/registry_gen.py --mode {mode} --write"),
)

# Inputs internal mode needs; their absence is an error, not a pass.
INTERNAL_INPUTS = (registry_gen.INTERNAL_REGISTRY, registry_gen.INFRA)


class CheckError(Exception):
    """A generator could not run on this tree."""


def run(root=REPO, mode=None):
    """Return ``(mode, [(check name, fix command, diffs)])`` for stale checks.

    Raises CheckError when a check cannot run.
    """
    root = Path(root)
    mode = mode or registry_gen.default_mode(root)
    if mode not in MODES:
        raise CheckError(f"unknown mode {mode!r}")
    if mode == "internal":
        missing = [rel for rel in INTERNAL_INPUTS if not (root / rel).is_file()]
        if missing:
            raise CheckError(f"internal mode needs {', '.join(missing)}; not found under {root}")
    stale = []
    for name, modes, fn, fix in CHECKS:
        if mode not in modes:
            continue
        try:
            diffs = fn(root, mode)
        except (registry_gen.GeneratorError, OSError, ValueError) as exc:
            # tomllib.TOMLDecodeError and json.JSONDecodeError are ValueErrors.
            raise CheckError(f"{name}: {exc}") from exc
        if diffs:
            stale.append((name, fix.format(mode=mode), diffs))
    return mode, stale


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", default=str(REPO))
    ap.add_argument("--mode", choices=MODES)
    args = ap.parse_args(argv)
    try:
        mode, stale = run(args.root, args.mode)
    except CheckError as exc:
        print(f"check_generated: {exc}", file=sys.stderr)
        return 2
    if not stale:
        print(f"check_generated: generated outputs are current ({mode} mode)")
        return 0
    for name, fix, diffs in stale:
        sys.stdout.write("".join(diffs))
        print(f"check_generated: {name} outputs are stale ({mode} mode); run {fix} "
              f"and commit the result", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
