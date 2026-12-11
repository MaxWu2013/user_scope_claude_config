"""Cheap reviewer-name reader for the PR-review lane policy.

Stdlib only. Callers on the guard fast path must not import _review_lane.
Falls back to the hard-coded defaults on any problem and never raises.
"""

import json
import os
import re
import stat

DEFAULT_OPUS_REVIEWER = "opus-pr-reviewer"
DEFAULT_SONNET_REVIEWER = "sonnet-pr-reviewer"
REVIEWER_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}-pr-reviewer\Z")
RESERVED_AGENT_TYPES = frozenset({
    "general-purpose",
    "Plan",
    "Explore",
    "claude",
    "statusline-setup",
    "claude-code-guide",
    "file-reader",
    "file-writer",
    "opus-judge",
    "opus-planner",
    "web-fetch",
    "slack-sync",
})
_DEFAULTS = (DEFAULT_OPUS_REVIEWER, DEFAULT_SONNET_REVIEWER)
_cache = None


def _policy_path():
    return os.path.join(
        os.path.expanduser("~"), ".claude", "hooks", "data", "opus-pr-review-policy.json",
    )


def valid_reviewer_agent_type(name):
    """True when name matches the reviewer pattern and is not a reserved type."""
    if not isinstance(name, str) or not REVIEWER_TYPE_RE.fullmatch(name):
        return False
    if name in RESERVED_AGENT_TYPES:
        return False
    return True


def _parse_names(data):
    if not isinstance(data, dict):
        return _DEFAULTS
    opus = data.get("reviewer_agent_type")
    sonnet = data.get("sonnet_reviewer_agent_type")
    if not valid_reviewer_agent_type(opus) or not valid_reviewer_agent_type(sonnet):
        return _DEFAULTS
    if opus == sonnet:
        return _DEFAULTS
    return (opus, sonnet)


def reviewer_names():
    """(opus reviewer, sonnet reviewer) from the lane policy, or the defaults.

    Cached per process on the policy file's path, mtime and size.
    """
    global _cache
    try:
        path = _policy_path()
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
            return _DEFAULTS
        key = (path, info.st_mtime, info.st_size)
        cached = _cache
        if cached is not None and cached[0] == key:
            return cached[1]
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        pair = _parse_names(data)
        _cache = (key, pair)
        return pair
    except Exception:
        return _DEFAULTS
