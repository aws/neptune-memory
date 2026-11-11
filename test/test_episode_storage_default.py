# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Test that NEPTUNE_MEMORY_EPISODE_STORAGE defaults to 'local'.

Privacy constraint: people's conversations must not go to a remote graph
by default. Every code path that reads the env var must default to 'local'.
"""
import os
import re
import sys
import unittest

import pytest


class TestEpisodeStorageDefault(unittest.TestCase):
    """Verify: EPISODE_STORAGE default MUST be 'local'."""

    # Every source file that reads the env var and the expected default.
    # If you add a new reader, add it here (repo-relative paths).
    SOURCE_FILES = [
        "neptune_memory/server.py",
        "bin/neptune-memory-capture",
        "hooks/stop",
        "hooks/userPromptSubmit",
    ]

    @staticmethod
    def _repo_root():
        return os.path.join(os.path.dirname(__file__), "..")

    @staticmethod
    def _resolve(path):
        """Resolve a repo-relative path, trying cwd first then repo root."""
        if os.path.isfile(path):
            return path
        alt = os.path.join(os.path.dirname(__file__), "..", path)
        if os.path.isfile(alt):
            return alt
        return None

    @staticmethod
    def _scan_file(filepath):
        """Read entire file and find all EPISODE_STORAGE defaults.

        Uses a multi-line regex to handle os.environ.get() calls split
        across lines.

        Returns list of (lineno, default_value) tuples.
        """
        with open(filepath) as f:
            content = f.read()
        # Multi-line pattern: match os.environ.get with the env var name
        # and a string default, allowing whitespace/newlines between tokens
        pattern = re.compile(
            r'os\.environ\.get\(\s*'
            r'["\']NEPTUNE_MEMORY_EPISODE_STORAGE["\']\s*,\s*'
            r'["\'](\w+)["\']\s*\)',
            re.MULTILINE
        )
        results = []
        for match in pattern.finditer(content):
            # Count newlines before match to get line number
            lineno = content[:match.start()].count('\n') + 1
            results.append((lineno, match.group(1)))
        return results

    def test_all_defaults_are_local(self):
        """Every os.environ.get('NEPTUNE_MEMORY_EPISODE_STORAGE', ...) must default to 'local'."""
        violations = []
        for path in self.SOURCE_FILES:
            resolved = self._resolve(path)
            if not resolved:
                self.fail(f"Source file not found: {path}")
            matches = self._scan_file(resolved)
            # Every known source file MUST have at least one match
            # (catches scan bugs or refactored-away reads)
            if not matches:
                violations.append(
                    f"  {path}: no EPISODE_STORAGE reader found (expected at least 1)"
                )
            for lineno, default_val in matches:
                if default_val != "local":
                    violations.append(
                        f"  {path}:{lineno}: default='{default_val}' (must be 'local')"
                    )
        if violations:
            self.fail(
                f"Constraint violation — EPISODE_STORAGE default must be 'local':\n"
                + "\n".join(violations)
            )

    def test_no_unregistered_readers(self):
        """No source file outside SOURCE_FILES should read EPISODE_STORAGE with a default."""
        import subprocess
        try:
            result = subprocess.run(
                ["git", "ls-files", "--", "*.py", "bin/*", "hooks/*"],
                capture_output=True, text=True, cwd=self._repo_root()
            )
        except FileNotFoundError:
            self.skipTest("git not available")
        if result.returncode != 0:
            self.skipTest("git ls-files failed")

        # Use full repo-relative paths, not basenames
        known = set(self.SOURCE_FILES)
        unregistered = []
        for tracked_file in result.stdout.strip().split("\n"):
            if not tracked_file or tracked_file in known:
                continue
            full = os.path.join(self._repo_root(), tracked_file)
            if not os.path.isfile(full):
                continue
            try:
                matches = self._scan_file(full)
                if matches:
                    unregistered.append(f"  {tracked_file}:{matches[0][0]}")
            except (UnicodeDecodeError, PermissionError):
                continue
        if unregistered:
            self.fail(
                "Unregistered EPISODE_STORAGE readers found — add to SOURCE_FILES:\n"
                + "\n".join(unregistered)
            )


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
