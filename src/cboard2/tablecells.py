"""The dashboard's repo table as text: cells, column widths, tint and summary line.

No Textual import: every function here takes rows and returns
:class:`rich.text.Text`, and :mod:`cboard2.tui` writes the result to the widget.

An empty cell means nothing to report, and ``?`` that the origin was not read.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from zlib import crc32

from rich.cells import cell_len
from rich.text import Text

from cboard2.gitstate import NO_OPERATION
from cboard2.remote import (
    CHECKS_FAILING,
    ORIGIN,
    checks_mark,
    origin_key,
    worst_checks,
)

if TYPE_CHECKING:
    from collections.abc import Container, Mapping, Sequence

    from cboard2.board import Row

COLUMNS = (
    "Active",
    "Repo",
    "Branch",
    "State",
    "↑↓",
    "Remote",
    "PR",
    "Review",
    "Last commit",
)
"""Headings in a terminal of at least :data:`NARROW_BELOW` columns."""

_SHORT_HEADINGS = {"Active": "Act", "Review": "Rev", "Last commit": "Commit"}
"""Headings that are wider than their values, as shown in a narrow terminal."""

ACTIVE, REPO, BRANCH, STATE, _, REMOTE, PR, REVIEW, COMMIT = range(len(COLUMNS))

_RIGHT_ALIGNED = frozenset({ACTIVE, REVIEW})

NARROW_BELOW = 130
"""Terminal width in columns under which cells and headings are shortened."""

_REMOTE_MIN = {False: 17, True: 10}
"""Least width of Remote, wide and narrow, so a pull's status fits when it starts."""

_SUBJECT_WANTED = 20
_SUBJECT_MIN = 8
"""Commit column widths: the one other columns are cut for, and the least one."""

_CUTS = (
    (BRANCH, 14, _SUBJECT_WANTED),
    (REPO, 16, _SUBJECT_WANTED),
    (STATE, 12, _SUBJECT_MIN),
    (REMOTE, 10, _SUBJECT_MIN),
)
"""What is cut when the row is too wide: column, its least width, and the commit
column width at which the cutting stops. In this order."""

_HOUR = 3600.0
_DAY = 86400.0

FOLD_PREFIX = "fold:"
"""Prefix marking a table row key as a fold row rather than a repo path."""

_COMMIT_COUNT = re.compile(r"\b(\d+) (?:new|commits?)\b")
"""The number of commits in an :class:`cboard2.pull.Outcome` message."""


@dataclass(frozen=True, slots=True)
class Fold:
    """The fold row under a repo with more worktrees than ``worktree_limit``."""

    family: Path
    total: int
    hidden: int
    """Worktrees left off the table, and zero while the family is expanded."""

    @property
    def key(self) -> str:
        """The table row key, which no repo path collides with."""
        return f"{FOLD_PREFIX}{self.family}"


@dataclass(frozen=True, slots=True)
class PullStatus:
    """How far one repo's pull is."""

    state: Literal["queued", "running", "done", "failed"]
    text: str = ""
    """The git step while running, and the outcome's message afterwards."""


@dataclass(frozen=True, slots=True)
class Look:
    """What the cells of one render have in common."""

    now: float
    narrow: bool = False
    colors: bool = True
    """Whether a repo gets its origin's color, which ``origin_colors`` turns off."""

    slots: tuple[int, int, int] = (2, 2, 2)
    """Widths of the staged, unstaged and untracked counts in the State column."""


@dataclass(frozen=True, slots=True)
class Layout:
    """Column widths for one terminal width."""

    needed: tuple[int, ...]
    """Width of the widest cell per column, before anything was cut."""

    widths: tuple[int, ...]
    gap: int
    """Blank columns after every column except the last."""


def headings(*, narrow: bool) -> tuple[str, ...]:
    """Return the column headings, shortened for a narrow terminal."""
    if not narrow:
        return COLUMNS
    return tuple(_SHORT_HEADINGS.get(label, label) for label in COLUMNS)


def age(seconds: float) -> str:
    """Return an age as ``now``, ``42s``, ``5m``, ``3h`` or ``12d``."""
    span = int(max(0.0, seconds))
    if span < 5:
        return "now"
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if span >= size:
            return f"{span // size}{unit}"
    return f"{span}s"


_ORIGIN_COLORS = (
    "#5f87af",
    "#87af5f",
    "#af5f87",
    "#d7875f",
    "#5faf87",
    "#af87d7",
    "#afaf5f",
    "#5fafd7",
    "#d75f87",
    "#af875f",
    "#87d7af",
    "#8787d7",
)
"""Colors of the bar beside a repo name, one per origin host and owner.

Mid-tone, so they stay readable on a light terminal and on a dark one.
"""


@lru_cache(maxsize=256)
def _origin_color(key: str) -> str:
    """Return the color for an origin key, hashing each distinct key once.

    ``remote.origin`` changes only when a repo is first named or on a remote read, so
    the same handful of keys comes back on every row of every render.
    """
    return _ORIGIN_COLORS[crc32(key.encode()) % len(_ORIGIN_COLORS)]


def origin_style(row: Row) -> str:
    """Return the color for this repo's origin owner, or "" when it has no origin.

    Repos under the same host and owner share a color, so a glance down the
    name column groups them. crc32 rather than ``hash`` keeps a repo the same
    color between runs, which the salted builtin would not.
    """
    origin = row.remote.origin
    key = None if origin is None else origin_key(origin)
    if key is None:
        return ""
    return _origin_color(key)


def active_cell(row: Row, look: Look) -> Text:
    """Render how long ago the repo was active: bold in the last hour, dim after a day.

    A dormant repo is always dim, because its reading is old as well.
    """
    idle = look.now - row.active_at
    if row.state.dormant or idle >= _DAY:
        style = "dim"
    else:
        style = "bold" if idle < _HOUR else ""
    return Text(age(idle), style=style)


def name_cell(row: Row, look: Look, *, first: bool, last: bool) -> Text:
    """Render the name after a bar in its origin's color.

    A worktree is drawn as a branch of the repo above it. Where a filter hides that
    repo, the family's first row names it instead.
    """
    state = row.state
    if not Path(state.path).exists():
        return Text(f"✗ {state.label}", style="strike dim")
    bar = origin_style(row) if look.colors else ""
    parts: list[tuple[str, str]] = [("▎" if bar else " ", bar)]
    if state.main_git_dir is None:
        recent = look.now - row.active_at < _DAY
        parts.append((state.name, "bold" if recent else ""))
    elif first:
        parts.append((state.label, ""))
    else:
        parts += [("└ " if last else "├ ", "dim"), (state.name, "")]
    return Text.assemble(*parts)


def branch_cell(row: Row) -> Text:
    """Render the branch, dim when it is the default one."""
    state = row.state
    if not state.readable:
        return Text("unreadable", style="bold red")
    if state.detached:
        return Text("(detached)", style="yellow")
    default = row.remote.default_branch
    usual = ("main", "master") if default is None else (default,)
    return Text(state.branch or "", style="dim" if state.branch in usual else "")


def state_cell(row: Row, look: Look) -> Text:
    """Render the operation in progress, the dirty counts and the stash entries.

    Each count has its own slot, so ``M`` is always under ``M``. An operation in
    progress or an unmerged path comes first, in bold red, and takes the slots' place:
    that one has to be finished before anything else in the repo can move.
    """
    state = row.state
    counts = (
        ("S", state.staged, "green"),
        ("M", state.unstaged, "yellow"),
        ("?", state.untracked, ""),
    )
    marks = [(f"{mark}{count}", style) for mark, count, style in counts if count]
    notes: list[tuple[str, str]] = []
    if state.stashed:
        notes.append((f"stash {state.stashed}", "dim"))
    if state.dormant:
        notes.append((f"read {age(look.now - state.polled_at)}", "dim"))

    if state.halted:
        operation = [] if state.operation == NO_OPERATION else [state.operation]
        unmerged = [f"U{state.unmerged}"] if state.unmerged else []
        halted = [(word, "bold red") for word in (*operation, *unmerged)]
        return _spaced(*halted, *marks, *notes)
    if not marks:
        return _spaced(*notes)
    cell = _spaced(
        *(
            ((f"{mark}{count}" if count else "").ljust(width), style)
            for (mark, count, style), width in zip(counts, look.slots, strict=True)
        ),
    )
    if look.narrow or not notes:
        cell.rstrip()
    return Text(" ").join([cell, *(Text(word, style=style) for word, style in notes)])


def _spaced(*parts: tuple[str, str]) -> Text:
    """Join styled words with one space between them."""
    return Text(" ").join(Text(word, style=style) for word, style in parts)


def ahead_cell(row: Row) -> Text:
    """Render the commits ahead of and behind the upstream."""
    state = row.state
    parts: list[tuple[str, str]] = []
    if state.ahead:
        parts.append((f"+{state.ahead}", "cyan"))
    if state.behind:
        parts.append((f"-{state.behind}", "magenta"))
    return _spaced(*parts)


def remote_cell(row: Row, look: Look, *, first: bool) -> Text:
    """Render which branch is behind its branch on origin.

    The checked-out branch comes before the default one, and a merged pull request
    before both. The origin's branch is named only when it differs from the Branch
    column. The default branch is shared by the family, so only its first row says
    whether it is behind.
    """
    remote = row.remote
    behind = "↓ " if look.narrow else "behind "
    if remote.branch_merged_pr is not None:
        number = remote.branch_merged_pr.number
        label = f"#{number} merged" if look.narrow else f"PR #{number} merged"
        return Text(label, style="green")
    if remote.behind_branch:
        same = remote.branch_remote == row.state.branch
        where = ORIGIN if same else f"{ORIGIN}/{remote.branch_remote}"
        return _behind_text(
            f"{behind}{where}", "diverged", diverged=row.branch_diverged
        )
    if first and not remote.default_answered:
        return Text("?", style="dim")
    if first and remote.behind_default:
        name = remote.default_branch
        apart = "diverged" if look.narrow else f"{name} diverged"
        return _behind_text(f"{behind}{name}", apart, diverged=row.default_diverged)
    return Text()


def _behind_text(behind: str, apart: str, *, diverged: bool) -> Text:
    """Return ``behind``, or ``apart`` in its own color for a branch ``A`` skips."""
    return Text(apart, style="magenta") if diverged else Text(behind, style="yellow")


def pull_cell(status: PullStatus, *, narrow: bool) -> Text:
    """Render a repo's pull in the Remote column, where ``behind main`` was.

    Cut to the least width of that column, so no step moves the columns to its right.
    A failure shows no reason here: the summary line has it in full.
    """
    cell = _pull_text(status, narrow=narrow)
    cell.truncate(_REMOTE_MIN[narrow], overflow="ellipsis")
    return cell


def _pull_text(status: PullStatus, *, narrow: bool) -> Text:
    if status.state == "queued":
        return Text("· queued", style="dim")
    if status.state == "running":
        step = status.text or "starting"
        return Text(f"↻ {step.split()[0] if narrow else step}", style="cyan")
    if status.state == "failed":
        return Text("✗ failed", style="bold red")
    count = sum(int(found) for found in _COMMIT_COUNT.findall(status.text))
    if not count:
        return Text("✓ done", style="green")
    noun = "" if narrow else " commit" if count == 1 else " commits"
    return Text(f"✓ {count} new{noun}", style="green")


def pr_cell(row: Row, *, first: bool) -> Text:
    """Render the user's own open pull requests, on the family's first row.

    Red when one of them is failing its checks, which is the state here they have to
    act on themselves. The mark has a fixed slot, so the draft counts line up.
    """
    remote = row.remote
    if not first:
        return Text()
    if not (remote.prs_answered or remote.review_prs_answered):
        return Text("?", style="dim")
    if not remote.prs:
        return Text()
    worst = worst_checks(remote.prs)
    color = "red" if worst == CHECKS_FAILING else "cyan"
    cell = Text(f"{len(remote.prs)} {checks_mark(worst) or ' '}", style="")
    cell.stylize(color)
    if remote.draft_count:
        cell.append(f" {remote.draft_count} draft", style="dim")
    cell.rstrip()
    return cell


def review_cell(row: Row, *, first: bool) -> Text:
    """Render the number of review-requested pull requests, on the first row."""
    count = len(row.remote.review_prs) if first else 0
    return Text(str(count) if count else "", style="cyan")


def commit_cell(row: Row, look: Look) -> Text:
    """Render HEAD's age and subject, without the age when Active reads the same."""
    state = row.state
    committed = "" if state.head_time is None else age(look.now - state.head_time)
    if committed == age(look.now - row.active_at):
        committed = ""
    if not (committed or state.head_subject):
        return Text()
    return Text.assemble(f"{committed:>3} ", (state.head_subject or "", "dim"))


def row_cells(
    row: Row,
    look: Look,
    *,
    first: bool = True,
    last: bool = True,
    pull: PullStatus | None = None,
) -> tuple[Text, ...]:
    """Render one repo as the cells of a table row.

    ``first`` and ``last`` say where the row is in its family, and ``pull`` replaces
    the Remote cell while a pull or its result is shown.
    """
    remote = (
        remote_cell(row, look, first=first)
        if pull is None
        else pull_cell(pull, narrow=look.narrow)
    )
    return (
        active_cell(row, look),
        name_cell(row, look, first=first, last=last),
        branch_cell(row),
        state_cell(row, look),
        ahead_cell(row),
        remote,
        pr_cell(row, first=first),
        review_cell(row, first=first),
        commit_cell(row, look),
    )


def fold_cells(fold: Fold) -> tuple[Text, ...]:
    """Render a fold row: the hidden count, and the key that changes it."""
    if fold.hidden:
        plural = "" if fold.hidden == 1 else "s"
        label = f" └ {fold.hidden} more worktree{plural}"
        action = "enter to expand"
    else:
        label = f" └ {fold.total} worktrees"
        action = "enter to collapse"
    cells = [Text() for _ in COLUMNS]
    cells[REPO] = Text(label, style="dim")
    cells[BRANCH] = Text(action, style="dim")
    return tuple(cells)


def count_slots(entries: Sequence[Row | Fold]) -> tuple[int, int, int]:
    """Return the widths that fit the largest S, M and ? count of these rows."""
    states = [entry.state for entry in entries if not isinstance(entry, Fold)]
    staged = max((state.staged for state in states), default=0)
    unstaged = max((state.unstaged for state in states), default=0)
    untracked = max((state.untracked for state in states), default=0)
    return 1 + len(str(staged)), 1 + len(str(unstaged)), 1 + len(str(untracked))


def table_cells(
    entries: Sequence[Row | Fold],
    look: Look,
    pulls: Mapping[Path, PullStatus],
) -> list[tuple[str, tuple[Text, ...]]]:
    """Return the row key and the cells of every row, not yet cut to a width."""
    families = [_family(entry) for entry in entries]
    cells: list[tuple[str, tuple[Text, ...]]] = []
    for index, entry in enumerate(entries):
        if isinstance(entry, Fold):
            cells.append((entry.key, fold_cells(entry)))
            continue
        family = families[index]
        row = row_cells(
            entry,
            look,
            first=index == 0 or families[index - 1] != family,
            last=index + 1 == len(entries) or families[index + 1] != family,
            pull=pulls.get(entry.state.path),
        )
        cells.append((str(entry.state.path), row))
    return cells


def _family(entry: Row | Fold) -> Path:
    return entry.family if isinstance(entry, Fold) else entry.state.family


def fit_columns(
    cells: Sequence[tuple[str, tuple[Text, ...]]],
    available: int,
    *,
    narrow: bool,
    held: Layout | None = None,
) -> Layout:
    """Return the column widths that fit ``cells`` in ``available`` columns.

    The commit column takes what the others leave. ``held`` is the layout on screen:
    no column gets narrower than its widest cell so far, so a shorter value never
    moves the columns to its right.
    """
    needed = [cell_len(label) for label in headings(narrow=narrow)]
    needed[REMOTE] = max(needed[REMOTE], _REMOTE_MIN[narrow])
    for _, row in cells:
        for index, cell in enumerate(row):
            needed[index] = max(needed[index], cell_len(cell.plain))
    if held is not None:
        needed = [max(pair) for pair in zip(needed, held.needed, strict=True)]

    gap = 1 if narrow else 2
    widths = list(needed)
    spare = available - sum(widths[:COMMIT]) - gap * COMMIT
    for index, least, wanted in _CUTS:
        cut = min(wanted - spare, widths[index] - least)
        if cut > 0:
            widths[index] -= cut
            spare += cut
    widths[COMMIT] = max(_SUBJECT_MIN, spare)
    return Layout(needed=tuple(needed), widths=tuple(widths), gap=gap)


def fitted(cell: Text, index: int, layout: Layout, tint: str = "") -> Text:
    """Return ``cell`` cut or padded to its column, on a ``tint`` background.

    The padding is part of the text, so the tint has no gaps between columns.
    """
    width = layout.widths[index]
    shown = cell.copy()
    shown.truncate(width, overflow="ellipsis")
    pad = width - cell_len(shown.plain)
    if index in _RIGHT_ALIGNED:
        shown.pad_left(pad)
        pad = 0
    shown.pad_right(pad + (0 if index == COMMIT else layout.gap))
    if tint:
        shown.stylize_before(tint)
    return shown


def fitted_rows(
    cells: Sequence[tuple[str, tuple[Text, ...]]],
    entries: Sequence[Row | Fold],
    layout: Layout,
    *,
    front: Container[Path],
    tints: tuple[str, str],
) -> list[tuple[str, tuple[Text, ...]]]:
    """Cut every cell to its column and tint the rows of the families in ``front``.

    ``tints`` are the backgrounds of even and odd rows.
    """
    return [
        (
            key,
            tuple(
                fitted(
                    cell,
                    index,
                    layout,
                    tints[position % 2] if _family(entry) in front else "",
                )
                for index, cell in enumerate(row)
            ),
        )
        for position, ((key, row), entry) in enumerate(
            zip(cells, entries, strict=True),
        )
    ]


@dataclass(frozen=True, slots=True)
class Summary:
    """What the line above the table reports."""

    pulls: Sequence[tuple[str, PullStatus]] = ()
    """The label and status of each repo in the pull that is running or was last run."""

    ready: int = 0
    """Repos that ``A`` would pull now and that are not among ``pulls``."""

    hidden: int = 0
    """Repos that ``A`` would pull if no filter hid them."""

    diverged: int = 0
    """Branches that ``A`` leaves out because they have diverged from origin."""

    checking: bool = False
    """Whether a remote read is in progress."""

    unread: int = 0
    """Repos with an origin that no remote read has answered for."""

    read: bool = False
    """Whether any remote read has finished."""


def summary_text(summary: Summary) -> Text:
    """Return the line above the table, or an empty text when there is nothing to say.

    A result has the escape hint before the failures, each on a line of its own, so
    the hint is in view however many repos failed.
    """
    pulls = summary.pulls
    failures = [(label, pull.text) for label, pull in pulls if pull.state == "failed"]
    finished = sum(pull.state in {"done", "failed"} for _, pull in pulls)
    if not pulls:
        return _waiting_text(summary)

    more = _more_text(summary)
    failed = [Text(f"{len(failures)} failed", style="bold red")] if failures else []
    if finished < len(pulls):
        progress = Text(f"Pulling: {finished} of {len(pulls)} finished", "bold cyan")
        return _dotted(progress, *failed, *more)

    if not failures and len(pulls) == 1:
        label, pull = pulls[0]
        done = [Text.assemble((label, "bold green"), (f": {pull.text}", "green"))]
    elif not failures:
        done = [Text(f"All {len(pulls)} up to date", style="bold green")]
    elif len(failures) < len(pulls):
        done = [Text(f"{len(pulls) - len(failures)} pulled", style="bold green")]
    else:
        done = []
    text = _dotted(*done, *failed, *more, Text.assemble(("esc", "bold"), " dismisses"))
    for label, reason in failures:
        text.append(f"\n✗ {label}: {reason}", style="red")
    return text


def _waiting_text(summary: Summary) -> Text:
    """Return the line for a table with no pull to report on."""
    parts: list[Text] = []
    if summary.ready:
        what = " pulls it" if summary.ready == 1 else " pulls them all"
        parts.append(Text(f"{summary.ready} behind", style="bold yellow"))
        parts.append(Text.assemble(("A", "bold"), what))
        if summary.hidden:
            hidden = f"{summary.hidden} more hidden by filters"
            parts.append(Text(hidden, style="yellow"))
    elif summary.hidden:
        hidden = f"{summary.hidden} behind, hidden by filters"
        parts.append(Text(hidden, style="yellow"))
    elif summary.read and not summary.checking:
        rest = "Nothing to pull" if summary.diverged else "Nothing behind"
        parts.append(Text(rest, style="green"))
    if summary.diverged:
        parts.append(Text(f"{summary.diverged} diverged", style="magenta"))
    if summary.checking:
        parts.append(Text("checking origins…", style="dim"))
    elif summary.unread:
        plural = "" if summary.unread == 1 else "s"
        parts.append(Text(f"{summary.unread} origin{plural} not read", style="dim"))
    return _dotted(*parts)


def _more_text(summary: Summary) -> list[Text]:
    """Return the note on repos behind that the pull does not include."""
    if not summary.ready:
        return []
    what = " pulls it too" if summary.ready == 1 else " pulls them too"
    more = Text(f"{summary.ready} more behind, ", style="yellow")
    return [Text.assemble(more, ("A", "bold"), what)]


def _dotted(*parts: Text) -> Text:
    return Text(" · ", style="").join(parts)
