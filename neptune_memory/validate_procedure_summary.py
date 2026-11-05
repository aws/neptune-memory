# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Procedure Summary Format validator.

Validates dcterms:abstract against the Procedure Summary Format Specification.
"""

import re

# Well-known parameters that must NOT be declared
WELL_KNOWN_PARAMS = frozenset({'scope_id', 'working_directory', 'constraints', 'decisions'})

# Valid requiredness values
VALID_REQUIREDNESS = frozenset({'required', 'optional'})

# Section headers in required order
SECTIONS_ORDER = ['Parameters:', 'Outputs:', 'Exit Criteria:']

# Valid identifier pattern
IDENT_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')


def _validate_procedure_summary(abstract: str) -> list[str]:
    """Validate a procedure summary against the format spec.

    Returns a list of violation strings. Empty list = valid.
    """
    if not abstract or not abstract.strip():
        return ['Docstring is required (summary cannot be empty)']

    violations = []
    lines = abstract.rstrip('\n').split('\n')

    # --- Parse docstring (lines before first blank line or section header) ---
    docstring_lines = []
    rest_start = 0
    for i, line in enumerate(lines):
        # Check if this line is a section header
        if line.strip() in SECTIONS_ORDER:
            rest_start = i
            break
        # Check for blank line separating docstring from sections
        if line.strip() == '' and docstring_lines:
            rest_start = i + 1
            break
        if line.strip():
            docstring_lines.append(line)
        elif not docstring_lines:
            # Leading blank lines — skip
            continue
        else:
            # Blank line after docstring content
            rest_start = i + 1
            break
    else:
        # No sections found — entire thing is docstring
        rest_start = len(lines)

    if not docstring_lines:
        violations.append('Docstring is required (at least one non-empty line before sections)')
        return violations

    # --- Parse sections ---
    remaining = lines[rest_start:]

    # Skip blank lines between docstring and first section
    while remaining and remaining[0].strip() == '':
        remaining.pop(0)

    # Track section order
    seen_sections = []
    current_section = None
    section_lines = {}

    i = 0
    while i < len(remaining):
        line = remaining[i]

        # Check if this is a section header
        if line.strip() in SECTIONS_ORDER:
            header = line.strip()

            # Check order
            if seen_sections:
                last_idx = SECTIONS_ORDER.index(seen_sections[-1])
                this_idx = SECTIONS_ORDER.index(header)
                if this_idx <= last_idx:
                    violations.append(
                        f'Section "{header}" out of order '
                        f'(must come after "{seen_sections[-1]}")')

            if header in seen_sections:
                violations.append(f'Duplicate section: {header}')

            seen_sections.append(header)
            current_section = header
            section_lines[header] = []
            i += 1
            continue

        # Check for unexpected section headers
        if line.strip().endswith(':') and line.strip() not in SECTIONS_ORDER and not line.startswith('  '):
            # Only flag if it looks like a section header (no indent, ends with colon)
            stripped = line.strip()
            if stripped and stripped[0].isupper() and ' ' not in stripped[:-1]:
                violations.append(f'Unknown section header: "{stripped}" '
                                  f'(allowed: {", ".join(SECTIONS_ORDER)})')

        # Content line
        if current_section:
            if line.strip():  # non-empty content
                section_lines[current_section].append(line)
            # blank lines within sections are tolerated
        elif line.strip():
            violations.append(f'Content outside any section: "{line.strip()[:60]}"')

        i += 1

    # --- Validate each section ---

    # Parameters section
    if 'Parameters:' in section_lines:
        params = section_lines['Parameters:']
        if not params:
            violations.append('Parameters section is empty (remove it or add parameters)')
        for line in params:
            # Must be indented
            if not line.startswith('  ') or line.startswith('  -'):
                violations.append(f'Parameter line must be indented (not bullet): "{line.strip()[:60]}"')
                continue
            tokens = line.split()
            if len(tokens) < 4:
                violations.append(
                    f'Parameter line needs 4+ fields (name type required|optional description): '
                    f'"{line.strip()[:60]}"')
                continue
            name, ptype, req = tokens[0], tokens[1], tokens[2]
            desc = ' '.join(tokens[3:])

            if not IDENT_RE.match(name):
                violations.append(f'Parameter name is not a valid identifier: "{name}"')
            if name in WELL_KNOWN_PARAMS:
                violations.append(
                    f'Parameter "{name}" is well-known (always injected by ProcedureRun) '
                    f'— do not declare it')
            if req not in VALID_REQUIREDNESS:
                violations.append(
                    f'Parameter "{name}" requiredness must be "required" or "optional", '
                    f'got "{req}"')
            if not desc:
                violations.append(f'Parameter "{name}" is missing a description')

    # Outputs section
    if 'Outputs:' in section_lines:
        outputs = section_lines['Outputs:']
        if not outputs:
            violations.append('Outputs section is empty (remove it or add outputs)')
        for line in outputs:
            if not line.startswith('  - '):
                violations.append(f'Output line must start with "  - ": "{line.strip()[:60]}"')

    # Exit Criteria section
    if 'Exit Criteria:' in section_lines:
        criteria = section_lines['Exit Criteria:']
        if not criteria:
            violations.append('Exit Criteria section is empty (remove it or add criteria)')
        for line in criteria:
            if not line.startswith('  - '):
                violations.append(f'Exit Criteria line must start with "  - ": "{line.strip()[:60]}"')

    return violations


def validate_and_report(abstract: str) -> dict:
    """Validate and return structured result."""
    violations = _validate_procedure_summary(abstract)
    return {
        'valid': len(violations) == 0,
        'violations': violations,
        'violation_count': len(violations),
    }


# --- CLI usage ---
if __name__ == '__main__':
    import sys
    import json

    if len(sys.argv) < 2:
        print('Usage: python validate_procedure_summary.py <file_or_text>')
        sys.exit(1)

    arg = sys.argv[1]
    if arg == '-' :
        text = sys.stdin.read()
    elif '\n' in arg:
        text = arg
    else:
        with open(arg) as f:
            text = f.read()

    result = validate_and_report(text)
    if result['valid']:
        print('VALID')
    else:
        print(f'INVALID ({result["violation_count"]} violations):')
        for v in result['violations']:
            print(f'  - {v}')
    sys.exit(0 if result['valid'] else 1)
