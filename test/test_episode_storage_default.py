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

    # The files test_no_unregistered_readers scans, as git pathspecs (a "*"
    # also matches "/", so "*.py" is every .py file in the tree).
    TRACKED_PATTERNS = ("*.py", "bin/*", "hooks/*")

    def _manifest_files(self):
        """The tree's files from its PUBLIC_EXPORT_MARKER manifest, or None
        when the tree has no manifest (setup.read_manifest refuses it).

        A tree with no .git has no git to ask. The trusted lane checks the
        commit out without one and writes the manifest of the commit's
        regular files into the marker, as the sdist build does
        (setup.write_public_marker); setup.py builds such a tree from that
        list. It is the same list git ls-files gives in a checkout, and
        unlike a walk of the disk it holds no untracked file (the lane's
        .venv sits in the tree). The listed files are checked against the
        manifest's sha256 (setup.verify_manifest) before the list is used,
        so a manifest from another commit, or a tree edited after the
        export, fails the test instead of being trusted."""
        import fnmatch
        import importlib.util
        root = self._repo_root()
        spec = importlib.util.spec_from_file_location(
            "_nm_setup_manifest", os.path.join(root, "setup.py"))
        setup = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(setup)
        if not os.path.isfile(os.path.join(root, setup.PUBLIC_EXPORT_MARKER)):
            return None
        try:
            listed = setup.read_manifest(root)
        except setup.BuildRefused:
            return None
        files = sorted(f for f in listed
                       if any(fnmatch.fnmatchcase(f, p) for p in self.TRACKED_PATTERNS))
        try:
            setup.verify_manifest(root, files, "scanned files")
        except setup.BuildRefused as e:
            self.fail(f"the tree's manifest is stale, so it cannot stand in for git ls-files: {e}")
        return files

    def _tracked_files(self):
        """Repo-relative paths of the tracked files the scan covers: from git
        in a checkout, else from the tree's manifest. Skips when neither can
        answer."""
        import subprocess
        if not os.path.lexists(os.path.join(self._repo_root(), ".git")):
            files = self._manifest_files()
            if files is None:
                self.skipTest("not a git checkout and no manifest of the tree's files")
            return files
        try:
            result = subprocess.run(
                ["git", "ls-files", "--", *self.TRACKED_PATTERNS],
                capture_output=True, text=True, cwd=self._repo_root()
            )
        except FileNotFoundError:
            self.skipTest("git not available")
        if result.returncode != 0:
            self.skipTest("git ls-files failed")
        return result.stdout.strip().split("\n")

    def test_no_unregistered_readers(self):
        """No source file outside SOURCE_FILES should read EPISODE_STORAGE with a default."""
        tracked = self._tracked_files()
        # Not vacuous: the list holds the readers test_all_defaults_are_local checks.
        assert set(self.SOURCE_FILES) <= set(tracked), sorted(set(self.SOURCE_FILES) - set(tracked))

        # Use full repo-relative paths, not basenames
        known = set(self.SOURCE_FILES)
        unregistered = []
        for tracked_file in tracked:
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


def _manifest_tree(tmp_path):
    """A tree with no .git whose marker lists setup.py, a .py file and a
    bin/ file, and a test instance rooted at it."""
    import shutil
    import importlib.util
    root = os.path.join(os.path.dirname(__file__), "..")
    shutil.copy(os.path.join(root, "setup.py"), tmp_path / "setup.py")
    (tmp_path / "a.py").write_text("x = 1\n")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "tool").write_text("#!/bin/sh\n")
    (tmp_path / "README").write_text("not scanned\n")
    spec = importlib.util.spec_from_file_location("_nm_setup_t", tmp_path / "setup.py")
    setup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(setup)
    setup.write_public_marker(str(tmp_path), ["setup.py", "a.py", "bin/tool", "README"])
    case = TestEpisodeStorageDefault("test_no_unregistered_readers")
    case._repo_root = lambda: str(tmp_path)
    return case


def test_manifest_fallback_lists_the_matching_files(tmp_path):
    assert _manifest_tree(tmp_path)._manifest_files() == ["a.py", "bin/tool", "setup.py"]


@pytest.mark.parametrize("stale", ["edited", "deleted"])
def test_manifest_fallback_fails_on_a_stale_manifest(tmp_path, stale):
    case = _manifest_tree(tmp_path)
    if stale == "edited":
        (tmp_path / "a.py").write_text("x = 2\n")
    else:
        (tmp_path / "a.py").unlink()
    with pytest.raises(AssertionError, match="manifest is stale.*a.py"):
        case._manifest_files()


if __name__ == "__main__":
    # A script run goes through pytest, so every lane runs and counts
    # the same cases (T190).
    sys.exit(pytest.main([__file__, "-v", "-p", "no:cacheprovider"]))
