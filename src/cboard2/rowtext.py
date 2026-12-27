"""Row-cell text, as plain strings, for the CLI table and the dashboard.

Must not import Textual: :mod:`cboard2.cli` imports this module for every
subcommand, and ``ls`` and ``busy`` must not spend ~0.2s on that import (see
:mod:`cboard2.app`). :mod:`cboard2.tui` wraps each string in a styled
:class:`rich.text.Text`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cboard2.gitstate import state_parts
from cboard2.remote import ORIGIN, checks_mark

if TYPE_CHECKING:
    from cboard2.board import Row

_HEAD_SUBJECT_MAX = 40
"""Characters of HEAD's subject a row shows."""


def relative(seconds: float) -> str:
    """Render an age as ``just now``, ``42s ago``, ``5m ago`` and so on."""
    span = max(0.0, seconds)
    if span < 5:
        return "just now"
    if span < 60:
        return f"{int(span)}s ago"
    if span < 3600:
        return f"{int(span // 60)}m ago"
    if span < 86400:
        return f"{int(span // 3600)}h ago"
    return f"{int(span // 86400)}d ago"


def branch_text(row: Row) -> str:
    """Return the branch, or a marker for a detached or unreadable repo."""
    if not row.state.readable:
        return "unreadable"
    if row.state.detached:
        return "(detached)"
    return row.state.branch or "—"


def head_text(row: Row) -> str:
    """Return HEAD's subject, truncated to fit the column."""
    subject = row.state.head_subject
    if not subject:
        return "—"
    if len(subject) <= _HEAD_SUBJECT_MAX:
        return subject
    return subject[: _HEAD_SUBJECT_MAX - 1] + "…"


def state_text(row: Row) -> str:
    """Return the operation in progress, the dirty counts and the stash entry count.

    The counts are ``U`` unmerged, ``S`` staged, ``M`` unstaged and ``?``
    untracked.
    """
    return " ".join(state_parts(row.state)) or "clean"


def ahead_behind_text(row: Row) -> str:
    """Return ``+ahead -behind`` against upstream, or a dash for neither."""
    state = row.state
    if state.ahead == 0 and state.behind == 0:
        return "—"
    parts = [
        f"{sign}{count}"
        for sign, count in (("+", state.ahead), ("-", state.behind))
        if count
    ]
    return " ".join(parts)


def remote_text(row: Row) -> str:
    """Return which branch is behind its branch on origin.

    The checked-out branch is reported ahead of the default branch, because it
    is the one the user has checked out, and a merged pull request on it
    outranks both behind markers. ``?`` and ``—`` are different answers: the
    first means no remote read covered this repo, the second that it is
    current.
    """
    remote = row.remote
    if remote.branch_merged_pr is not None:
        return f"PR #{remote.branch_merged_pr.number} merged"
    if remote.behind_branch:
        how = "diverged from" if row.branch_diverged else "behind"
        return f"{how} {ORIGIN}/{remote.branch_remote}"
    if not remote.default_answered:
        return "?"
    if remote.behind_default:
        name = remote.default_branch
        return f"{name} diverged" if row.default_diverged else f"behind {name}"
    return "—"


def pr_text(row: Row, worst: str) -> str:
    """Return the counts of the user's open and review-requested pull requests.

    The two are separate counts because they ask for different work: one is
    theirs to get merged, the other is somebody else's to unblock. ``?`` means
    neither search was answered, and ``—`` that no pull request was found.

    ``worst`` is passed on to :func:`own_pr_text`.
    """
    remote = row.remote
    if not (remote.prs_answered or remote.review_prs_answered):
        return "?"
    parts = [part for part in (own_pr_text(row, worst), review_pr_text(row)) if part]
    return "  ".join(parts) or "—"


def own_pr_text(row: Row, worst: str) -> str:
    """Return the user's open PR count, its drafts and ``worst`` as a glyph.

    ``worst`` is :func:`cboard2.remote.worst_checks` over ``row.remote.prs``,
    taken from the caller because the dashboard also colors the cell by it and
    this runs once per visible row per render.
    """
    remote = row.remote
    if not remote.prs:
        return ""
    label = str(len(remote.prs))
    drafts = remote.draft_count
    if drafts:
        label += f" ({drafts} draft{'s' if drafts > 1 else ''})"
    mark = checks_mark(worst)
    return f"{label} {mark}" if mark else label


def review_pr_text(row: Row) -> str:
    """Return the number of review-requested pull requests in this repo."""
    count = len(row.remote.review_prs)
    return f"{count} to review" if count else ""
