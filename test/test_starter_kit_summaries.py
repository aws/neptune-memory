# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Validate starter kit procedure summaries against the format spec.

Reads summaries.yaml and validates each abstract with the procedure
summary validator. Pure Python — no graph, no container needed.
"""

import sys
import os
import re
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from neptune_memory.validate_procedure_summary import _validate_procedure_summary

# ─── Load summaries.yaml (minimal parser — no PyYAML dependency) ─────────

SUMMARIES_PATH = os.path.join(
    os.path.dirname(__file__), '..', 'features', 'starter-kits',
    'trident-ard', 'summaries.yaml'
)


def parse_summaries(path):
    """Parse the summaries.yaml file into [{file, abstract}] entries."""
    with open(path) as f:
        content = f.read()

    entries = []
    # Split on --- separator
    blocks = re.split(r'^---$', content, flags=re.MULTILINE)

    for block in blocks:
        block = block.strip()
        if not block or block.startswith('#'):
            continue

        file_match = re.search(r'^file:\s*(.+)$', block, re.MULTILINE)
        abstract_match = re.search(r'^abstract:\s*\|\s*\n((?:  .+\n?)*)', block, re.MULTILINE)

        if file_match and abstract_match:
            filename = file_match.group(1).strip()
            # Remove 2-space indent from YAML block scalar
            abstract_lines = abstract_match.group(1).split('\n')
            abstract = '\n'.join(
                line[2:] if line.startswith('  ') else line
                for line in abstract_lines
            ).strip()
            entries.append({'file': filename, 'abstract': abstract})

    return entries


# ─── Tests ───────────────────────────────────────────────────────────────

def main():
    entries = parse_summaries(SUMMARIES_PATH)
    print(f"Loaded {len(entries)} summaries from {os.path.basename(SUMMARIES_PATH)}")
    print()

    passed = 0
    failed = 0

    for entry in entries:
        filename = entry['file']
        abstract = entry['abstract']
        violations = _validate_procedure_summary(abstract)

        if violations:
            failed += 1
            print(f"  ✗ {filename}")
            for v in violations:
                print(f"      {v}")
        else:
            passed += 1
            print(f"  ✓ {filename}")

    print(f"\n{'='*50}")
    print(f"Results: {passed} passed, {failed} failed out of {len(entries)} procedures")

    # Verify we have the expected count
    EXPECTED_MIN = 9
    if len(entries) < EXPECTED_MIN:
        print(f"\n  WARNING: Expected at least {EXPECTED_MIN} entries, got {len(entries)}")
        failed += 1

    # Verify all referenced files exist on disk
    proc_dir = os.path.join(
        os.path.dirname(__file__), '..', 'features', 'starter-kits',
        'trident-ard', 'procedures'
    )
    missing_files = []
    for entry in entries:
        fpath = os.path.join(proc_dir, entry['file'])
        if not os.path.exists(fpath):
            missing_files.append(entry['file'])
    if missing_files:
        print(f"\n  WARNING: Referenced files not found on disk:")
        for f in missing_files:
            print(f"    - {f}")
        failed += 1

    if failed:
        sys.exit(1)


if __name__ == '__main__':
    main()
