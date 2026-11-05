# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for MCA episode staging — mca-recent/ directory management in the stop hook.

Tests verify:
  1. Episode file written with correct JSON schema (episode_id, human_input,
     agent_response, created, scope_id)
  2. mca-recent/ directory creation with mode 0o700
  3. Pruning keeps latest 20 files, deletes oldest
  4. O_NOFOLLOW on unlink during pruning (CN-034)
  5. Symlink rejection in pruning path — symlinks are NOT followed/deleted
  6. Fewer than 3 staged episodes → insufficient context for MCA submission
  7. _safe_write atomic write (tmp + os.replace)
  8. _safe_read O_NOFOLLOW + fstat guard (CN-034)
"""

import re
import json
import os
import stat
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


# ---------------------------------------------------------------------------
# Helpers — replicate the staging logic from hooks/stop (lines ~583-612)
# ---------------------------------------------------------------------------
# We test the *logic* by extracting it into callable functions that mirror
# the stop hook's code.  This avoids importing the hook (which has side
# effects at module level).

from neptune_memory.mca import (
    safe_read as _safe_read,
    safe_write as _safe_write,
    stage_episode,
    prune_staged_episodes,
    has_sufficient_episodes,
    excerpt,
    EXCERPT_CHARS,
)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestEpisodeFileSchema:
    """Episode JSON files have the correct schema."""

    def test_episode_file_has_required_fields(self, tmp_path):
        """Staged episode file contains all required fields."""
        mca_dir = tmp_path / "mca-recent"
        ep_file = stage_episode(
            str(mca_dir),
            eid="episode/E-00008012",
            human_input="What is the best approach?",
            agent_response="I recommend using X because...",
            scope_id="scope/S-0000800d",
        )
        data = json.loads(Path(ep_file).read_text())
        assert data["episode_id"] == "episode/E-00008012"
        assert data["human_input"] == "What is the best approach?"
        assert data["agent_response"] == "I recommend using X because..."
        assert data["scope_id"] == "scope/S-0000800d"
        assert "created" in data
        # created should be a valid ISO timestamp
        datetime.fromisoformat(data["created"])

    def test_episode_file_excerpts_long_input_head_and_tail(self, tmp_path):
        """Long input/output keep first and last EXCERPT_CHARS + episode id."""
        n = EXCERPT_CHARS
        mca_dir = tmp_path / "mca-recent"
        long_text = "H" * n + "M" * 5000 + "T" * n
        ep_file = stage_episode(
            str(mca_dir),
            eid="episode/E-trunc001",
            human_input=long_text,
            agent_response=long_text,
            scope_id="scope/S-test",
        )
        data = json.loads(Path(ep_file).read_text())
        for k in ("human_input", "agent_response"):
            assert data[k].startswith("H" * n)
            assert data[k].endswith("T" * n)
            assert "M" not in data[k]
            assert "5000 chars omitted" in data[k]
            assert "episode/E-trunc001" in data[k]
            assert data[f"{k}_chars"] == len(long_text)
            assert data[f"{k}_truncated"] is True

    def test_episode_file_short_input_not_truncated(self, tmp_path):
        data = json.loads(Path(stage_episode(
            str(tmp_path / "m"), eid="episode/E-s", human_input="hi",
            agent_response="ok", scope_id="scope/S-t")).read_text())
        assert data["human_input_truncated"] is False
        assert data["agent_response_truncated"] is False
        assert data["human_input_chars"] == 2


    def test_episode_file_handles_empty_input(self, tmp_path):
        """Empty or None input produces empty string in JSON."""
        mca_dir = tmp_path / "mca-recent"
        ep_file = stage_episode(
            str(mca_dir),
            eid="episode/E-empty001",
            human_input="",
            agent_response="",
            scope_id="scope/S-test",
        )
        data = json.loads(Path(ep_file).read_text())
        assert data["human_input"] == ""
        assert data["agent_response"] == ""

    def test_episode_filename_contains_timestamp_and_id(self, tmp_path):
        """Filename is {YYYYMMDDTHHMMSSffffff}_{short_id}.json."""
        mca_dir = tmp_path / "mca-recent"
        ep_file = stage_episode(
            str(mca_dir),
            eid="episode/E-00008012",
            human_input="test",
            agent_response="test",
            scope_id="scope/S-test",
        )
        basename = os.path.basename(ep_file)
        assert basename.endswith(".json")
        # Should contain the short ID after underscore
        assert "E-00008012" in basename
        # Should start with a timestamp-like pattern
        parts = basename.split("_", 1)
        assert len(parts) == 2
        assert parts[0][0:8].isdigit()  # YYYYMMDD part
        assert re.fullmatch(r"\d{8}T\d{12}", parts[0]), parts[0]

    def test_same_second_turns_sort_in_staging_order(self, tmp_path):
        """Turns staged within one second sort chronologically, not by id hex."""
        mca_dir = tmp_path / "mca-recent"
        ids = ["E-0000801b", "E-00000000", "E-00008003"]  # reverse hex order
        made = [os.path.basename(stage_episode(
            str(mca_dir), eid=f"episode/{i}", human_input="q",
            agent_response="a", scope_id="scope/S-test")) for i in ids]
        assert sorted(made) == made

    def test_episode_id_without_slash(self, tmp_path):
        """eid without slash uses the full string as short_id."""
        mca_dir = tmp_path / "mca-recent"
        ep_file = stage_episode(
            str(mca_dir),
            eid="E-noslash1",
            human_input="test",
            agent_response="test",
            scope_id="scope/S-test",
        )
        assert "E-noslash1" in os.path.basename(ep_file)


class TestMcaRecentDirCreation:
    """mca-recent/ directory is created with correct permissions."""

    def test_dir_created_on_first_episode(self, tmp_path):
        """mca-recent/ is created if it doesn't exist."""
        mca_dir = tmp_path / "agent" / "mca-recent"
        assert not mca_dir.exists()
        stage_episode(
            str(mca_dir),
            eid="episode/E-first001",
            human_input="hello",
            agent_response="world",
            scope_id="scope/S-test",
        )
        assert mca_dir.is_dir()

    def test_dir_mode_0o700(self, tmp_path):
        """mca-recent/ is created with mode 0o700 (owner-only)."""
        mca_dir = tmp_path / "mca-recent"
        stage_episode(
            str(mca_dir),
            eid="episode/E-mode0001",
            human_input="hello",
            agent_response="world",
            scope_id="scope/S-test",
        )
        mode = os.stat(str(mca_dir)).st_mode & 0o777
        assert mode == 0o700, f"Expected 0o700, got {oct(mode)}"

    def test_dir_already_exists(self, tmp_path):
        """Staging succeeds when mca-recent/ already exists."""
        mca_dir = tmp_path / "mca-recent"
        mca_dir.mkdir(mode=0o700)
        # Should not raise
        ep_file = stage_episode(
            str(mca_dir),
            eid="episode/E-exist001",
            human_input="hello",
            agent_response="world",
            scope_id="scope/S-test",
        )
        assert os.path.isfile(ep_file)


class TestPruning:
    """Pruning keeps latest 20 files and deletes oldest."""

    def _populate(self, mca_dir, count):
        """Create `count` episode files with sequential timestamps."""
        files = []
        for i in range(count):
            ts = f"20260901T{100000 + i:06d}"
            short = f"E-{i:08x}"
            path = os.path.join(str(mca_dir), f"{ts}_{short}.json")
            data = {
                "episode_id": f"episode/{short}",
                "human_input": f"input {i}",
                "agent_response": f"response {i}",
                "created": "2026-09-01T00:00:00+00:00",
                "scope_id": "scope/S-test",
            }
            _safe_write(path, json.dumps(data))
            files.append(path)
        return files

    def test_prune_keeps_latest_20(self, tmp_path):
        """With 25 files, pruning keeps the 20 most recent."""
        mca_dir = tmp_path / "mca-recent"
        mca_dir.mkdir(mode=0o700)
        files = self._populate(mca_dir, 25)
        prune_staged_episodes(str(mca_dir), keep=20)
        remaining = sorted(os.listdir(str(mca_dir)))
        assert len(remaining) == 20
        # The 5 oldest should be gone
        for f in files[:5]:
            assert not os.path.exists(f), f"Expected {f} to be deleted"
        # The 20 newest should remain
        for f in files[5:]:
            assert os.path.exists(f), f"Expected {f} to still exist"

    def test_prune_no_op_under_limit(self, tmp_path):
        """With fewer than 20 files, pruning deletes nothing."""
        mca_dir = tmp_path / "mca-recent"
        mca_dir.mkdir(mode=0o700)
        files = self._populate(mca_dir, 15)
        prune_staged_episodes(str(mca_dir), keep=20)
        remaining = os.listdir(str(mca_dir))
        assert len(remaining) == 15

    def test_prune_exactly_20(self, tmp_path):
        """With exactly 20 files, pruning deletes nothing."""
        mca_dir = tmp_path / "mca-recent"
        mca_dir.mkdir(mode=0o700)
        self._populate(mca_dir, 20)
        prune_staged_episodes(str(mca_dir), keep=20)
        remaining = os.listdir(str(mca_dir))
        assert len(remaining) == 20

    def test_prune_deletes_by_sorted_order(self, tmp_path):
        """Pruning deletes based on sorted filename (timestamp order)."""
        mca_dir = tmp_path / "mca-recent"
        mca_dir.mkdir(mode=0o700)
        # Create files with specific timestamps to verify sort order
        early = os.path.join(str(mca_dir), "20260101T000000_E-early.json")
        late = os.path.join(str(mca_dir), "20261231T235959_E-late.json")
        _safe_write(early, json.dumps({"episode_id": "early"}))
        _safe_write(late, json.dumps({"episode_id": "late"}))
        prune_staged_episodes(str(mca_dir), keep=1)
        assert not os.path.exists(early), "Earliest should be pruned"
        assert os.path.exists(late), "Latest should remain"

    def test_prune_ignores_non_json_files(self, tmp_path):
        """Pruning only considers .json files."""
        mca_dir = tmp_path / "mca-recent"
        mca_dir.mkdir(mode=0o700)
        self._populate(mca_dir, 22)
        # Add a non-json file
        non_json = mca_dir / "readme.txt"
        non_json.write_text("not a json file")
        prune_staged_episodes(str(mca_dir), keep=20)
        # 20 json files remain + 1 non-json
        json_files = [f for f in os.listdir(str(mca_dir)) if f.endswith(".json")]
        assert len(json_files) == 20
        assert non_json.exists(), "Non-json files should not be pruned"


class TestPruningONofollow:
    """Pruning uses O_NOFOLLOW + fstat before unlink (CN-034)."""

    def test_symlink_in_mca_recent_not_followed(self, tmp_path):
        """A symlink posing as a .json file in mca-recent/ is NOT deleted.

        This tests the symlink fix: os.open with O_NOFOLLOW raises
        OSError on symlinks, preventing symlink-following attacks.
        """
        mca_dir = tmp_path / "mca-recent"
        mca_dir.mkdir(mode=0o700)
        # Create 22 real files
        for i in range(22):
            ts = f"20260901T{100000 + i:06d}"
            path = mca_dir / f"{ts}_E-{i:08x}.json"
            path.write_text(json.dumps({"episode_id": f"E-{i}"}))
        # Replace the OLDEST file with a symlink to a file outside
        target_file = tmp_path / "precious-data.txt"
        target_file.write_text("do not delete me")
        oldest = sorted(mca_dir.iterdir())[0]
        oldest.unlink()
        os.symlink(str(target_file), str(oldest))

        # Pruning should NOT follow the symlink
        prune_staged_episodes(str(mca_dir), keep=20)

        # The symlink itself should still exist (O_NOFOLLOW prevents open)
        assert oldest.is_symlink(), "Symlink should not be removed"
        # The target file should be unharmed
        assert target_file.read_text() == "do not delete me"
        # We should still have 21 items (20 real + 1 symlink that survived)
        all_items = list(mca_dir.iterdir())
        assert len(all_items) == 21  # 20 real kept + 1 symlink skipped

    def test_file_owned_by_other_user_not_deleted(self, tmp_path):
        """Pruning skips files not owned by current user (fstat uid check)."""
        mca_dir = tmp_path / "mca-recent"
        mca_dir.mkdir(mode=0o700)
        # Create 22 files (keep=20, so 2 will be pruned)
        for i in range(22):
            ts = f"20260901T{100000 + i:06d}"
            path = mca_dir / f"{ts}_E-{i:08x}.json"
            path.write_text(json.dumps({"episode_id": f"E-{i}"}))

        # Mock os.fstat to report a different uid for pruning candidates
        real_fstat = os.fstat
        my_uid = os.getuid()
        spoofed_uid = my_uid + 1  # Different uid

        def mock_fstat(fd):
            result = real_fstat(fd)
            # Return a modified stat result with a different uid
            return os.stat_result((
                result.st_mode, result.st_ino, result.st_dev,
                result.st_nlink, spoofed_uid, result.st_gid,
                result.st_size, result.st_atime, result.st_mtime,
                result.st_ctime))

        before_count = len(list(mca_dir.iterdir()))
        assert before_count == 22

        with mock.patch("os.fstat", side_effect=mock_fstat):
            prune_staged_episodes(str(mca_dir), keep=20)

        # No files should have been deleted — uid didn't match
        after_count = len(list(mca_dir.iterdir()))
        assert after_count == 22, f"Expected 22 files (uid mismatch prevents delete), got {after_count}"

    def test_prune_uses_o_nofollow_flag(self, tmp_path):
        """os.open in pruning uses O_NOFOLLOW flag."""
        mca_dir = tmp_path / "mca-recent"
        mca_dir.mkdir(mode=0o700)
        for i in range(22):
            ts = f"20260901T{100000 + i:06d}"
            path = mca_dir / f"{ts}_E-{i:08x}.json"
            path.write_text(json.dumps({"episode_id": f"E-{i}"}))

        real_open = os.open
        open_flags = []

        def tracking_open(path, flags, *args, **kwargs):
            open_flags.append(flags)
            return real_open(path, flags, *args, **kwargs)

        with mock.patch("os.open", side_effect=tracking_open):
            prune_staged_episodes(str(mca_dir), keep=20)

        # Every os.open call during pruning should include O_NOFOLLOW
        for flags in open_flags:
            assert flags & os.O_NOFOLLOW, (
                f"os.open flags {flags:#x} missing O_NOFOLLOW ({os.O_NOFOLLOW:#x})")


class TestSafeWriteRead:
    """_safe_write and _safe_read honor CN-034."""

    def test_safe_write_creates_file(self, tmp_path):
        """_safe_write creates a file with the given content."""
        path = str(tmp_path / "test.json")
        _safe_write(path, '{"hello": "world"}')
        assert os.path.isfile(path)
        assert json.loads(Path(path).read_text()) == {"hello": "world"}

    def test_safe_write_file_permissions(self, tmp_path):
        """_safe_write creates files with 0o600 permissions."""
        path = str(tmp_path / "perms.json")
        _safe_write(path, "content")
        mode = os.stat(path).st_mode & 0o777
        assert mode == 0o600, f"Expected 0o600, got {oct(mode)}"

    def test_safe_write_atomic_no_partial(self, tmp_path):
        """_safe_write uses tmp + replace — no partial writes on failure."""
        path = str(tmp_path / "atomic.json")
        _safe_write(path, "original")
        # Simulate failure during write by patching os.replace to raise
        with mock.patch("os.replace", side_effect=OSError("disk full")):
            with pytest.raises(OSError):
                _safe_write(path, "replacement")
        # Original content preserved
        assert Path(path).read_text() == "original"
        # No leftover tmp file
        tmp_files = [f for f in os.listdir(str(tmp_path)) if f.endswith(".tmp")]
        assert len(tmp_files) == 0, f"Leftover tmp files: {tmp_files}"

    def test_safe_write_creates_parent_dirs(self, tmp_path):
        """_safe_write creates parent directories."""
        path = str(tmp_path / "deep" / "nested" / "file.json")
        _safe_write(path, "nested content")
        assert Path(path).read_text() == "nested content"

    def test_safe_read_returns_content(self, tmp_path):
        """_safe_read returns file content for regular files."""
        path = str(tmp_path / "readable.json")
        _safe_write(path, '{"data": 42}')
        content = _safe_read(path)
        assert json.loads(content) == {"data": 42}

    def test_safe_read_rejects_symlink(self, tmp_path):
        """_safe_read rejects symlinks (leaf or parent)."""
        real = tmp_path / "real.json"
        real.write_text("real content")
        link = tmp_path / "link.json"
        os.symlink(str(real), str(link))
        with pytest.raises((ValueError, OSError)):
            _safe_read(str(link))

    def test_safe_read_rejects_non_regular_file(self, tmp_path):
        """_safe_read returns None for non-regular files (e.g., stat shows non-REG)."""
        # Create a normal file, then mock fstat to report it as non-regular
        test_file = tmp_path / "not-regular"
        test_file.write_text("data")

        real_fstat = os.fstat

        def mock_fstat(fd):
            result = real_fstat(fd)
            # Return stat with mode set to FIFO instead of regular
            return os.stat_result((
                stat.S_IFIFO | 0o600,  # FIFO mode, not S_IFREG
                result.st_ino, result.st_dev,
                result.st_nlink, result.st_uid, result.st_gid,
                result.st_size, result.st_atime, result.st_mtime,
                result.st_ctime))

        with mock.patch("os.fstat", side_effect=mock_fstat):
            content = _safe_read(str(test_file))

        assert content is None, "_safe_read should return None for non-regular file"


class TestFewEpisodesThreshold:
    """Exercise the production has_sufficient_episodes() gating function.

    MIN_EPISODES is defined in neptune_memory/mca.py (single source of truth,
    matching the MCACriticProc procedure body).
    """

    def test_zero_episodes_is_insufficient(self, tmp_path):
        """An empty mca-recent/ → insufficient."""
        mca_dir = tmp_path / "mca-recent"
        mca_dir.mkdir(mode=0o700)
        assert not has_sufficient_episodes(str(mca_dir))

    def test_one_episode_is_insufficient(self, tmp_path):
        """A single episode → insufficient."""
        mca_dir = tmp_path / "mca-recent"
        stage_episode(
            str(mca_dir), "episode/E-one00001",
            "hello", "world", "scope/S-test")
        assert not has_sufficient_episodes(str(mca_dir))

    def test_two_episodes_is_insufficient(self, tmp_path):
        """Two episodes → still insufficient."""
        mca_dir = tmp_path / "mca-recent"
        for i in range(2):
            stage_episode(
                str(mca_dir), f"episode/E-two{i:05d}",
                f"input {i}", f"response {i}", "scope/S-test")
            time.sleep(0.01)
        assert not has_sufficient_episodes(str(mca_dir))

    def test_three_episodes_is_sufficient(self, tmp_path):
        """Three episodes meets the minimum threshold."""
        mca_dir = tmp_path / "mca-recent"
        for i in range(3):
            stage_episode(
                str(mca_dir), f"episode/E-three{i:03d}",
                f"input {i}", f"response {i}", "scope/S-test")
            time.sleep(0.01)
        assert has_sufficient_episodes(str(mca_dir))

    def test_staging_accumulates_episodes(self, tmp_path):
        """Repeated staging accumulates files in mca-recent/."""
        mca_dir = tmp_path / "mca-recent"
        for i in range(5):
            stage_episode(
                str(mca_dir), f"episode/E-accum{i:03d}",
                f"input {i}", f"response {i}", "scope/S-test")
            time.sleep(0.01)
        staged = sorted(
            f for f in os.listdir(str(mca_dir)) if f.endswith(".json"))
        assert len(staged) == 5


class TestEdgeCases:
    """Edge cases in episode staging."""

    def test_concurrent_timestamps_produce_unique_files(self, tmp_path):
        """Files with same second-resolution timestamps still get unique names."""
        mca_dir = tmp_path / "mca-recent"
        # Two episodes with different eids but potentially same second
        f1 = stage_episode(str(mca_dir), "episode/E-0000800f",
                           "a", "b", "scope/S-test")
        f2 = stage_episode(str(mca_dir), "episode/E-00008018",
                           "c", "d", "scope/S-test")
        assert f1 != f2, "Different eids should produce different filenames"
        assert os.path.isfile(f1)
        assert os.path.isfile(f2)

    def test_episode_file_is_valid_json(self, tmp_path):
        """Every staged file is valid JSON."""
        mca_dir = tmp_path / "mca-recent"
        for i in range(5):
            stage_episode(str(mca_dir), f"episode/E-json{i:04d}",
                          f"input {i}", f"response {i}", "scope/S-test")
            time.sleep(0.01)
        for fname in os.listdir(str(mca_dir)):
            fpath = os.path.join(str(mca_dir), fname)
            content = Path(fpath).read_text()
            data = json.loads(content)  # should not raise
            assert "episode_id" in data
            assert "human_input" in data
            assert "agent_response" in data
            assert "created" in data
            assert "scope_id" in data

    def test_full_iri_episode_id(self, tmp_path):
        """Full IRI episode IDs use the part after the last slash."""
        mca_dir = tmp_path / "mca-recent"
        ep_file = stage_episode(
            str(mca_dir),
            eid="https://g-example001.us-east-1.neptune-graph.amazonaws.com/episode/E-fulliri1",
            human_input="test",
            agent_response="test",
            scope_id="scope/S-test",
        )
        assert "E-fulliri1" in os.path.basename(ep_file)
        data = json.loads(Path(ep_file).read_text())
        # Full IRI preserved in the JSON
        assert data["episode_id"].startswith("https://")


# ---------------------------------------------------------------------------
# Symlinked ancestors: trusted owners allowed, other owners refused
# ---------------------------------------------------------------------------

class TestSymlinkedAncestors:
    """AutoSDE ses-a61d2ec3f72e: rejecting every symlinked ancestor broke
    hosts with symlinked /tmp or home. Only foreign-owned links are refused."""

    def test_own_symlinked_ancestor_allowed(self, tmp_path):
        from neptune_memory.mca import safe_read, safe_write
        real = tmp_path / "real"
        real.mkdir()
        link = tmp_path / "link"
        os.symlink(real, link)
        f = link / "state.json"
        safe_write(str(f), "{}")
        assert safe_read(str(f)) == "{}"

    def test_foreign_owned_symlinked_ancestor_refused(self, tmp_path, monkeypatch):
        import errno
        import neptune_memory.mca as m
        real = tmp_path / "real"
        real.mkdir()
        (real / "state.json").write_text("{}")
        link = tmp_path / "link"
        os.symlink(real, link)
        real_lstat = os.lstat

        def lstat(p):
            st = real_lstat(p)
            if str(p) == str(link):
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev,
                                       st.st_nlink, os.getuid() + 1, st.st_gid,
                                       st.st_size, st.st_atime, st.st_mtime,
                                       st.st_ctime))
            return st
        monkeypatch.setattr(m.os, "lstat", lstat)
        with pytest.raises(OSError) as ei:
            m.safe_read(str(link / "state.json"))
        assert ei.value.errno == errno.ELOOP

    def test_missing_parent_chain_is_not_an_error(self, tmp_path):
        from neptune_memory.mca import _validate_path_no_symlink_parents
        _validate_path_no_symlink_parents(str(tmp_path / "a" / "b" / "c.json"))


class TestExcerpt:
    """excerpt(): head/tail of EXCERPT_CHARS, no overlap, marker names episode."""

    def test_constant_is_1024(self):
        assert EXCERPT_CHARS == 1024

    def test_empty_and_none(self):
        assert excerpt("", "E-1") == ("", 0, False)
        assert excerpt(None, "E-1") == ("", 0, False)

    @pytest.mark.parametrize("extra", [0, 1, EXCERPT_CHARS, 2 * EXCERPT_CHARS])
    def test_up_to_two_n_is_kept_whole(self, extra):
        """Boundary: anything <= 2n is whole (head and tail would overlap)."""
        text = "a" * min(extra, 2 * EXCERPT_CHARS)
        assert excerpt(text, "E-1") == (text, len(text), False)

    def test_exactly_two_n_plus_one_is_cut(self):
        text = "a" * EXCERPT_CHARS + "Z" + "b" * EXCERPT_CHARS
        out, length, cut = excerpt(text, "episode/E-9")
        assert cut is True and length == 2 * EXCERPT_CHARS + 1
        assert out.startswith("a" * EXCERPT_CHARS)
        assert out.endswith("b" * EXCERPT_CHARS)
        assert "Z" not in out
        assert "1 chars omitted" in out and "episode/E-9" in out

    def test_custom_n_uses_parameter_not_literal(self):
        out, _, cut = excerpt("abcdefghij", "E-1", n=2)
        assert cut is True
        assert out.startswith("ab") and out.endswith("ij")
        assert "6 chars omitted" in out

    def test_invalid_n_rejected(self):
        with pytest.raises(ValueError):
            excerpt("abc", "E-1", n=0)


class TestSteeringQueryText:
    """steering_query_text(): bounded, keeps both ends, no overlap."""

    def test_constant_is_8000(self):
        from neptune_memory.mca import STEERING_QUERY_MAX_CHARS
        assert STEERING_QUERY_MAX_CHARS == 8000

    def test_short_text_whole(self):
        from neptune_memory.mca import steering_query_text, STEERING_QUERY_MAX_CHARS
        t = "x" * STEERING_QUERY_MAX_CHARS
        assert steering_query_text(t) == t
        assert steering_query_text(None) == ""

    def test_long_text_keeps_head_and_tail_within_limit(self):
        from neptune_memory.mca import steering_query_text, STEERING_QUERY_MAX_CHARS
        t = "H" * 6000 + "M" * 10000 + "T" * 6000
        out = steering_query_text(t)
        assert len(out) == STEERING_QUERY_MAX_CHARS
        assert out.startswith("H") and out.endswith("T") and "M" not in out

    def test_custom_limit_and_odd_split(self):
        from neptune_memory.mca import steering_query_text, _STEERING_QUERY_SEP
        limit = len(_STEERING_QUERY_SEP) + 5
        out = steering_query_text("abcdefghij", limit=limit)
        assert len(out) == limit
        assert out.startswith("abc") and out.endswith("ij")

    def test_too_small_limit_rejected(self):
        from neptune_memory.mca import steering_query_text
        with pytest.raises(ValueError):
            steering_query_text("abc", limit=2)

    def test_steering_embeds_the_bounded_query(self):
        src = open(os.path.join(os.path.dirname(__file__), os.pardir,
                                "neptune_memory", "steering.py")).read()
        assert "_embed(steering_query_text(text))" in src
        assert "emb = _embed(text)" not in src


class TestPruneConversationReadNoFollow:
    """prune_staged_episodes reads conversation_id with O_NOFOLLOW (AutoSDE)."""

    def test_symlinked_episode_is_not_read_or_followed(self, tmp_path):
        mca_dir = tmp_path / "mca-recent"
        mca_dir.mkdir()
        target = tmp_path / "secret.json"
        target.write_text(json.dumps({"conversation_id": "c1"}))
        os.symlink(target, mca_dir / "20260101T000000_E-link.json")
        real = stage_episode(str(mca_dir), "episode/E-real", "q", "a",
                             "scope/S-1", conversation_id="c1")
        opened = []
        import builtins
        real_open = builtins.open

        def spy(p, *a, **k):
            opened.append(str(p))
            return real_open(p, *a, **k)

        with mock.patch("builtins.open", spy):
            prune_staged_episodes(str(mca_dir), keep=20, conversation_id="c1")
        assert not any("E-link" in p for p in opened), opened
        assert target.exists(), "symlink target must never be touched"
        assert os.path.exists(real)

    def test_other_conversation_is_pruned(self, tmp_path):
        mca_dir = tmp_path / "mca-recent"
        a = stage_episode(str(mca_dir), "episode/E-a", "q", "a", "s", conversation_id="old")
        b = stage_episode(str(mca_dir), "episode/E-b", "q", "a", "s", conversation_id="new")
        prune_staged_episodes(str(mca_dir), keep=20, conversation_id="new")
        assert not os.path.exists(a) and os.path.exists(b)


class TestSafeWriteUtf8:
    """safe_write encodes UTF-8 like safe_read decodes it, whatever the locale
    (contrib-r22 constants M1)."""

    def test_round_trip_in_c_locale(self, tmp_path):
        import subprocess
        p = tmp_path / "f.json"
        code = ("import sys; sys.path.insert(0, sys.argv[1]);"
                "from neptune_memory.mca import safe_write, safe_read;"
                "safe_write(sys.argv[2], '\\u2014 \\u00e9 \\U0001F600');"
                "assert safe_read(sys.argv[2]) == '\\u2014 \\u00e9 \\U0001F600'")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LC_", "LANG"))}
        env.update(LC_ALL="C", LANG="C", PYTHONUTF8="0", PYTHONCOERCECLOCALE="0")
        root = str(Path(__file__).resolve().parent.parent)
        r = subprocess.run([sys.executable, "-c", code, root, str(p)],
                           capture_output=True, env=env)
        assert r.returncode == 0, r.stderr.decode()
        assert p.read_bytes() == "\u2014 \u00e9 \U0001F600".encode("utf-8")
