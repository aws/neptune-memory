# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""MCA helpers — importable from hooks and tests.

Extracted from hooks/stop to eliminate test reimplementations that drift
from production.
"""

import errno
import json
import re
import os
import stat
from datetime import datetime, timezone


def _validate_path_no_symlink_parents(path):
    """Reject a path whose parent chain contains a symlink planted by
    another user.

    Symlinked ancestors owned by root (macOS /tmp -> /private/tmp, /var) or
    by the current user (a symlinked home or project mount) are the
    operator's own layout and are allowed. A symlink owned by anyone else
    could redirect our reads/writes, so it raises OSError (ELOOP) — caught by
    the OSError handlers in every caller. The final component is checked
    separately by O_NOFOLLOW.
    """
    parent = os.path.dirname(os.path.abspath(path))
    current = "/"
    trusted = {0, os.getuid()}
    for component in parent.split(os.sep):
        if not component:
            continue
        current = os.path.join(current, component)
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            return  # rest of the chain does not exist yet
        if stat.S_ISLNK(st.st_mode) and st.st_uid not in trusted:
            raise OSError(
                errno.ELOOP, f"Untrusted symlink in path component: {current}")


def safe_read(path):
    """Read file with O_NOFOLLOW + fstat (CN-034).

    Returns file content as string, or None if the file is a symlink,
    not a regular file, or owned by a different user.
    Raises FileNotFoundError (subclass of OSError) if the file doesn't exist.
    Raises OSError (ELOOP) if a parent is a symlink owned by another user.
    """
    _validate_path_no_symlink_parents(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            os.close(fd)
            return None
    except Exception:
        os.close(fd)
        raise
    # Explicit UTF-8: every staged/state/procedure file is written as UTF-8;
    # the locale's encoding must not change how it is read.
    with os.fdopen(fd, "r", encoding="utf-8") as f:
        return f.read()


def safe_write(path, content):
    """Write file atomically: tmp + os.replace (CN-034).

    Writes to a temporary file in the same directory, then atomically
    replaces the target.  Prevents zero-byte files on SIGKILL/OOM.
    Raises OSError (ELOOP) if a parent is a symlink owned by another user.
    """
    _validate_path_no_symlink_parents(path)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def safe_delete(path):
    """Delete file with O_NOFOLLOW + fstat + uid check (CN-034).

    Returns True if deleted, False if skipped (wrong type/owner/OSError),
    None if file didn't exist.
    Raises OSError (ELOOP) if a parent is a symlink owned by another user.
    """
    _validate_path_no_symlink_parents(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            st = os.fstat(fd)
            if stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid():
                os.unlink(path)
                return True
            return False
        finally:
            os.close(fd)
    except FileNotFoundError:
        return None
    except OSError:
        return False


# Minimum staged episodes before MCA runs — a code constant
# (mca-epoch2-deployment-design.md §9.3), matching MCACriticProc's rule.
MIN_EPISODES = 3


def mca_gate(stderr=None):
    """The one MCA on/off predicate for every MCA path (both hooks).

    Returns ``(enabled, cfg)``. config.yaml is the only switch (§9.4): off
    when ``mca.enabled`` is not exactly True (default false, unpublished),
    or when config.yaml is unreadable or invalid (fails closed). ``cfg`` is
    the validated mca section, or {} when off for a config error — callers
    reuse it so one hook run reads config.yaml once.
    """
    try:
        from neptune_memory.config import get_mca_config
        cfg = get_mca_config()
    except Exception as e:
        if stderr is not None:
            print(f"Hook: MCA disabled — config unreadable: {e}", file=stderr)
        else:
            from neptune_memory.steering import _diag
            _diag(f"Hook: MCA disabled — config unreadable: {e}")
        return False, {"_config_error": True}
    return cfg.get("enabled") is True, cfg


def enabled_critics(cfg=None):
    """The configured critics (validated). Absent or invalid config yields
    the default list (config.MCA_DEFAULT_CRITICS)."""
    from neptune_memory.config import MCA_CRITICS, MCA_DEFAULT_CRITICS
    if cfg is None:
        try:
            from neptune_memory.config import get_mca_config
            cfg = get_mca_config()
        except Exception:
            cfg = {}
    critics = cfg.get("critics", list(MCA_DEFAULT_CRITICS))
    if not isinstance(critics, list) or not set(critics) <= set(MCA_CRITICS):
        critics = list(MCA_DEFAULT_CRITICS)
    return list(dict.fromkeys(critics))  # drop duplicates, keep order


def procedure_critics(procedure_file, cfg=None):
    """The enabled critics a procedure file serves, in config order. Empty
    means the stop hook does not submit that procedure."""
    from neptune_memory.global_procedures import MCA_PROCEDURE_CRITICS
    own = MCA_PROCEDURE_CRITICS.get(procedure_file, ())
    return [c for c in enabled_critics(cfg) if c in own]


def format_mca_critics(cfg=None, procedure_file=None):
    """Render the enabled critics for a critic task description.

    The procedure is an LLM prompt and cannot read config.yaml, so the stop
    hook names the critics to run (§9.2). With procedure_file, only that
    procedure's own critics are listed.
    """
    critics = (procedure_critics(procedure_file, cfg) if procedure_file
               else enabled_critics(cfg))
    return "Critics: " + (", ".join(critics) if critics else "none") + "."


def has_sufficient_episodes(mca_recent_dir, min_episodes=MIN_EPISODES):
    """Check if mca-recent/ has enough episodes for MCA analysis.

    Returns True if the directory has >= min_episodes JSON files.
    This is the production gating check matching MCACriticProc's
    "If fewer than 3 episode files exist" guard.
    """
    if not os.path.isdir(mca_recent_dir):
        return False
    staged = [f for f in os.listdir(mca_recent_dir) if f.endswith(".json")]
    return len(staged) >= min_episodes


# Characters kept from EACH end of a turn's input and output when staging it
# for MCA critics. A longer text keeps its first and last EXCERPT_CHARS with
# an omission marker naming the full episode; a text up to 2 * EXCERPT_CHARS
# is kept whole (head and tail never overlap).
EXCERPT_CHARS = 1024


def excerpt(text, episode_id, n=EXCERPT_CHARS):
    """Return (excerpt_text, original_length, truncated).

    Keeps text whole when len(text) <= 2 * n. Otherwise returns the first n
    and last n characters joined by a marker that states how many characters
    were omitted and which episode holds the full text.
    """
    if n < 1:
        raise ValueError("excerpt size must be >= 1")
    text = text or ""
    length = len(text)
    if length <= 2 * n:
        return text, length, False
    marker = (f"\n[... {length - 2 * n} chars omitted; full text in "
              f"{episode_id} ...]\n")
    return text[:n] + marker + text[-n:], length, True


# Upper bound on the text hook-side steering embeds per query (prompt or
# agent output): the embedding input bound, vocab.EMBED_INPUT_MAX_CHARS.
from neptune_memory.vocab import EMBED_INPUT_MAX_CHARS as STEERING_QUERY_MAX_CHARS  # noqa: E402
# Separator between the head and tail of a cut steering query.
_STEERING_QUERY_SEP = "\n...\n"


def steering_query_text(text, limit=STEERING_QUERY_MAX_CHARS):
    """Text for a steering similarity query, at most ``limit`` chars.

    Whole when it fits; otherwise the first and the last parts (no overlap)
    with a short separator, so the end of a long agent output still counts.
    """
    if limit <= len(_STEERING_QUERY_SEP) + 1:
        raise ValueError("steering query limit too small")
    text = text or ""
    if len(text) <= limit:
        return text
    room = limit - len(_STEERING_QUERY_SEP)
    head = room - room // 2
    tail = room // 2
    return text[:head] + _STEERING_QUERY_SEP + text[-tail:]


def stage_episode(mca_recent_dir, eid, human_input, agent_response,
                  scope_id, conversation_id=None):
    """Stage an episode to mca-recent/ for MCACriticProc.

    Input and output are excerpted with ``excerpt`` (first and last
    EXCERPT_CHARS each); ``*_chars`` and ``*_truncated`` record the original
    length and whether the critic must read the full episode.

    Returns the path to the written file.
    """
    os.makedirs(mca_recent_dir, mode=0o700, exist_ok=True)
    # Microseconds: the prune and MCACriticProc order turns by filename, and
    # two turns staged in one second would otherwise tie on the timestamp and
    # sort by the random episode hex.
    ep_ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    ep_short = eid.rsplit("/", 1)[-1] if "/" in eid else eid
    ep_file = os.path.join(mca_recent_dir, f"{ep_ts}_{ep_short}.json")
    hi, hi_len, hi_cut = excerpt(human_input, eid)
    ar, ar_len, ar_cut = excerpt(agent_response, eid)
    ep_data = {
        "episode_id": eid,
        "human_input": hi,
        "human_input_chars": hi_len,
        "human_input_truncated": hi_cut,
        "agent_response": ar,
        "agent_response_chars": ar_len,
        "agent_response_truncated": ar_cut,
        "created": datetime.now(timezone.utc).isoformat(),
        "scope_id": scope_id,
        "conversation_id": conversation_id,
    }
    safe_write(ep_file, json.dumps(ep_data))
    return ep_file


def prune_staged_episodes(mca_recent_dir, keep=20, conversation_id=None):
    """Prune mca-recent/ to keep the latest N files.

    With a conversation_id, episodes staged by any other conversation (or
    with none recorded) are removed first: the critic must only review the
    conversation the agent is in, not history it no longer has (MCA live
    fire 2026-10-23: both reflections on stale episodes were rated wrong).

    Uses O_NOFOLLOW + fstat + uid check before unlink (CN-034).
    Raises OSError (ELOOP) if the directory path contains symlinks.
    """
    _validate_path_no_symlink_parents(mca_recent_dir)
    if os.path.islink(mca_recent_dir):
        raise OSError(
            errno.ELOOP, f"mca_recent_dir is a symlink: {mca_recent_dir}")
    staged = sorted(
        f for f in os.listdir(mca_recent_dir) if f.endswith(".json"))
    stale = []
    if conversation_id:
        for f in staged:
            try:
                # O_NOFOLLOW + fstat (CN-034): a planted symlink is never read
                # (safe_read returns None) and is then treated as stale; the
                # O_NOFOLLOW unlink below refuses to touch it.
                raw = safe_read(os.path.join(mca_recent_dir, f))
                if raw is None or \
                        json.loads(raw).get("conversation_id") != conversation_id:
                    stale.append(f)
            except (OSError, ValueError, AttributeError):
                stale.append(f)
        staged = [f for f in staged if f not in stale]
    for old in stale + staged[:-keep]:
        old_path = os.path.join(mca_recent_dir, old)
        try:
            fd = os.open(old_path, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                st = os.fstat(fd)
                if stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid():
                    os.unlink(old_path)
            finally:
                os.close(fd)
        except OSError:
            pass


# ── Critic outcome contract ───────────────────────────────────────────────
# A critic task's outcome is, after any MCA-ERROR lines:
#   - comma-separated Resource ids, full IRIs preferred (…/resource/R-xxxxxxxx)
#     or bare R-xxxxxxxx (accepted until the fleet converges on IRIs), or
#   - NOTHING, optionally followed by " — <reason>".
# Each line starting with MCA_ERROR_PREFIX reports a critic that could not get
# the information it needed or could not fulfil its function; the consuming
# hook turns each into an MCACriticError telemetry record.
MCA_ERROR_PREFIX = "MCA-ERROR:"
# The lookahead rejects an over-long token instead of truncating it to a
# valid-looking id.
_RID = r"(?<![A-Za-z0-9-])R-[a-f0-9]{8}(?![a-f0-9])"
_RID_TOKEN = re.compile(rf"^(?:https?://\S+/resource/)?({_RID})$")
_NOTHING = re.compile(r"^NOTHING(?:\s+[—-]\s+\S.*)?$")


def parse_critic_outcome(outcome):
    """Return (resource_ids, errors, compliant).

    resource_ids: every R-id found anywhere (salvaged even when non-compliant).
    errors: the text after MCA_ERROR_PREFIX on each error line.
    compliant: the non-error part matches the contract above.
    """
    if not isinstance(outcome, str):
        return [], [], False
    errors, body = [], []
    for line in outcome.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith(MCA_ERROR_PREFIX):
            errors.append(s[len(MCA_ERROR_PREFIX):].strip())
        else:
            body.append(s)
    ids = list(dict.fromkeys(re.findall(_RID, "\n".join(body))))
    text = " ".join(body)
    if len(body) == 1 and _NOTHING.match(text):
        compliant = True
    elif len(body) == 1:
        toks = [t.strip() for t in text.split(",")]
        compliant = bool(toks) and all(_RID_TOKEN.match(t) for t in toks)
    else:
        compliant = False
    return ids, errors, compliant
