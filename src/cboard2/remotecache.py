"""Read and write the remote cache file, so a restart and a repeat CLI call are free.

The file stores a :class:`cboard2.remote.Cached`.

Only what the remote read returned is stored, keyed by ``owner/name`` on GitHub and
by the origin URL elsewhere: the default branch and its tip, the tip of each
branch the read asked about by name, the merged pull request that came off each
of those branches, and the pull requests the user authored or was asked to
review with each one's checks state, and whether either search hit its
result limit. The two behind markers are
deliberately absent — they are derived from the local refs, so a cached copy
would keep reporting ``behind main`` after a pull.
:meth:`cboard2.remote.RemoteReader.refresh_local` recomputes them on load.

The key is the remote rather than the repo path because that is what the answer
is about. Two clones of one repo share an entry, and moving a clone does not
invalidate it.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, cast

from cboard2.remote import CHECKS_UNKNOWN, Cached, MergedPR, PullRequest, as_dict

if TYPE_CHECKING:
    from collections.abc import Mapping

_ENV_CACHE_PATH = "CBOARD2_CACHE"
"""Env var pointing at an alternate cache file, for tests and power users."""

VERSION = 6  # 6: the PR flag keys were renamed to prs_answered and review_prs_answered.
"""Schema version. A file written by another version is read as a cold cache.

Bumped whenever a stored field is added or changes meaning, so a file from an
older cboard2 is discarded rather than half-read.
"""


def cache_path() -> Path:
    """Return the cache file path.

    ``CBOARD2_CACHE`` is preferred over ``XDG_CACHE_HOME``, which is preferred
    over ``~/.cache`` — the same order :func:`cboard2.config.config_path` uses
    for its own file.
    """
    override = os.environ.get(_ENV_CACHE_PATH)
    if override:
        return Path(override)
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".cache"
    return base / "cboard2" / "remote.json"


def load(path: Path) -> Cached | None:
    """Read the cache, or return None when there is nothing usable to read.

    A missing, empty, truncated, mistyped or wrong-version file all read as
    None. Nothing here raises: a bad cache costs a remote read, not a
    traceback out of a poll.
    """
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None

    body = cast("dict[str, object]", payload)
    if body.get("version") != VERSION:
        return None
    read_at = body.get("read_at")
    if not isinstance(read_at, (int, float)) or isinstance(read_at, bool):
        return None

    defaults: dict[str, tuple[str, str]] = {}
    branches: dict[str, Mapping[str, str]] = {}
    prs: dict[str, tuple[PullRequest, ...]] = {}
    review: dict[str, tuple[PullRequest, ...]] = {}
    merged: dict[str, Mapping[str, MergedPR]] = {}
    for key, entry in as_dict(body.get("repos")).items():
        fields = as_dict(entry)
        branch = fields.get("default_branch")
        sha = fields.get("default_sha")
        if isinstance(branch, str) and isinstance(sha, str):
            defaults[key] = (branch, sha)
        tips = _tips(fields.get("branches"))
        if tips:
            branches[key] = tips
        found = _requests(fields.get("prs"))
        if found:
            prs[key] = found
        awaiting = _requests(fields.get("review_prs"))
        if awaiting:
            review[key] = awaiting
        merged_prs = _merged(fields.get("merged"))
        if merged_prs:
            merged[key] = merged_prs

    return Cached(
        read_at=float(read_at),
        defaults=defaults,
        branches=branches,
        prs=prs,
        prs_answered=body.get("prs_answered") is True,
        review_prs=review,
        review_prs_answered=body.get("review_prs_answered") is True,
        prs_truncated=body.get("prs_truncated") is True,
        review_prs_truncated=body.get("review_prs_truncated") is True,
        merged=merged,
    )


def save(path: Path, cached: Cached) -> bool:
    """Write the cache and report whether it was written.

    The write goes to a temp file in the same directory and is moved into
    place, so a dashboard reading the file never reads a half-written one. An
    unwritable directory returns False rather than raising: the process still
    has the remote state in memory, and losing the cache is not worth failing a
    poll over.
    """
    body = {
        "version": VERSION,
        "read_at": cached.read_at,
        "prs_answered": cached.prs_answered,
        "review_prs_answered": cached.review_prs_answered,
        "prs_truncated": cached.prs_truncated,
        "review_prs_truncated": cached.review_prs_truncated,
        "repos": {
            key: _entry(cached, key)
            for key in sorted(
                set(cached.defaults)
                | set(cached.branches)
                | set(cached.prs)
                | set(cached.review_prs)
                | set(cached.merged),
            )
        },
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=path.name,
            suffix=".tmp",
            delete=False,
        ) as handle:
            json.dump(body, handle, indent=2)
            temp = Path(handle.name)
    except OSError:
        return False

    try:
        os.replace(temp, path)  # noqa: PTH105 — Path has no atomic-replace method
    except OSError:
        temp.unlink(missing_ok=True)
        return False
    return True


def _entry(cached: Cached, key: str) -> dict[str, object]:
    """Return one remote's stored fields."""
    branch, sha = cached.defaults.get(key, (None, None))
    return {
        "default_branch": branch,
        "default_sha": sha,
        "branches": dict(cached.branches.get(key, {})),
        "prs": [_stored(pr) for pr in cached.prs.get(key, ())],
        "review_prs": [_stored(pr) for pr in cached.review_prs.get(key, ())],
        "merged": {
            name: _stored_merged(pr) for name, pr in cached.merged.get(key, {}).items()
        },
    }


def _stored(pr: PullRequest) -> dict[str, object]:
    """Return one pull request as the fields stored in the file."""
    return {
        "number": pr.number,
        "title": pr.title,
        "url": pr.url,
        "draft": pr.draft,
        "updated_at": pr.updated_at,
        "checks": pr.checks,
    }


def _stored_merged(pr: MergedPR) -> dict[str, object]:
    """Return one merged pull request as the fields stored in the file."""
    return {
        "number": pr.number,
        "title": pr.title,
        "url": pr.url,
        "merged_at": pr.merged_at,
    }


def _merged(value: object) -> dict[str, MergedPR]:
    """Read one remote's stored merged pull requests.

    An entry missing a number is skipped.
    """
    found: dict[str, MergedPR] = {}
    for branch, entry in as_dict(value).items():
        fields = as_dict(entry)
        number = fields.get("number")
        if not branch or not isinstance(number, int) or isinstance(number, bool):
            continue
        merged_at = fields.get("merged_at")
        found[branch] = MergedPR(
            number=number,
            title=_text(fields.get("title")),
            url=_text(fields.get("url")),
            merged_at=float(merged_at)
            if isinstance(merged_at, (int, float)) and not isinstance(merged_at, bool)
            else None,
        )
    return found


def _tips(value: object) -> dict[str, str]:
    """Read one remote's stored branch tips, skipping anything not two strings."""
    return {
        name: sha
        for name, sha in as_dict(value).items()
        if isinstance(sha, str) and name
    }


def _requests(value: object) -> tuple[PullRequest, ...]:
    """Read one remote's stored pull requests, skipping any entry missing a number."""
    if not isinstance(value, list):
        return ()
    found: list[PullRequest] = []
    for item in cast("list[object]", value):
        fields = as_dict(item)
        number = fields.get("number")
        if not isinstance(number, int) or isinstance(number, bool):
            continue
        updated = fields.get("updated_at")
        checks = fields.get("checks")
        found.append(
            PullRequest(
                number=number,
                title=_text(fields.get("title")),
                url=_text(fields.get("url")),
                draft=fields.get("draft") is True,
                updated_at=float(updated)
                if isinstance(updated, (int, float)) and not isinstance(updated, bool)
                else None,
                checks=checks if isinstance(checks, str) else CHECKS_UNKNOWN,
            ),
        )
    return tuple(found)


def _text(value: object) -> str:
    """Return ``value`` when it is a string, else the empty string."""
    return value if isinstance(value, str) else ""
