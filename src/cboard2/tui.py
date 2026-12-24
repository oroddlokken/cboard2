"""Textual dashboard over the live git poll.

Polling runs in a thread worker: 95 repos take about a quarter of a second, which is
a visible stall if it happens on the UI thread.

Textual is imported here and nowhere else; :mod:`cboard2.app` says why.
"""

from __future__ import annotations

import heapq
import time
from collections import deque
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, cast
from zlib import crc32

from rich.cells import cell_len
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import VerticalScroll
from textual.content import Content
from textual.css.query import NoMatches
from textual.screen import ModalScreen
from textual.widgets import DataTable, Footer, Header, Input, Static
from textual.widgets.data_table import CellDoesNotExist, RowDoesNotExist
from textual.worker import (
    NoActiveWorker,
    get_current_worker,  # pyright: ignore[reportUnknownVariableType]
)

from cboard2 import rowtext
from cboard2.activity import branches
from cboard2.board import group_families
from cboard2.config import ConfigError, config_path
from cboard2.configwrite import toggled, write_dormant
from cboard2.discovery import main_name
from cboard2.gitstate import NO_OPERATION
from cboard2.pull import Outcome, pull_default
from cboard2.remote import (
    CHECKS_FAILING,
    ORIGIN,
    checks_mark,
    origin_key,
    worst_checks,
)
from cboard2.rowtext import relative

if TYPE_CHECKING:
    from collections.abc import Callable, Container, Iterable, Sequence

    from textual.worker import Worker

    from cboard2.board import Board, Row
    from cboard2.remote import PullRequest

_COLUMNS = (
    "Repo",
    "Branch",
    "HEAD",
    "Last commit",
    "State",
    "↑↓",
    "Remote",
    "PR",
    "Active",
)

type Painted = dict[str, tuple[tuple[str, str], ...]]
"""The text and style last written per cell, so only changed cells are rewritten.

The style is stored with the text because a cell can keep its text and change
color, as the repo name does when its origin changes.
"""

_SORTS = ("recent", "name", "dirty")
"""Sort orders cycled by ``s``."""

_WINDOWS: tuple[tuple[str, float | None], ...] = (
    ("all", None),
    ("1h", 3600.0),
    ("1d", 86400.0),
    ("7d", 7 * 86400.0),
    ("30d", 30 * 86400.0),
)
"""Time windows cycled by ``t`` — label and lookback in seconds."""

# Default for a direct cap_worktrees call; the dashboard passes config.worktree_limit.
_WORKTREE_LIMIT = 5
"""Worktree rows rendered per repo before the rest are collapsed into one fold row."""

_FOLD_PREFIX = "fold:"
"""Prefix marking a table row key as a fold row rather than a repo path."""

_PULL_LIMIT = 4
"""Pulls allowed in flight at once.

Each one runs a git process for up to :data:`cboard2.pull.PULL_TIMEOUT`, so an
unbounded burst would run one subprocess per repo the user pressed ``P`` on.
"""

_DETAIL_FILE_LIMIT = 40
_DETAIL_ENTRY_LIMIT = 15
_ACTIVITY_LIMIT = 200
_ACTIVITY_COLUMNS = ("When", "Repo", "Verb", "Detail")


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
        return f"{_FOLD_PREFIX}{self.family}"


def cap_worktrees(
    rows: Sequence[Row],
    *,
    expanded: Container[Path] = frozenset[Path](),
    limit: int = _WORKTREE_LIMIT,
) -> list[Row | Fold]:
    """Fold each repo's worktrees down to the ``limit`` most recently active.

    The rest are collapsed into one fold row that shows their count. A family in
    ``expanded`` keeps every row and gets a fold row that collapses it again.
    """
    painted: list[Row | Fold] = []
    for family, block in _families(rows):
        worktrees = [row for row in block if row.state.main_git_dir is not None]
        if len(worktrees) <= limit:
            painted.extend(block)
            continue
        if family in expanded:
            painted.extend(block)
            painted.append(Fold(family=family, total=len(worktrees), hidden=0))
            continue
        kept = {id(row) for row in _most_recent(worktrees, limit)}
        painted.extend(
            row for row in block if row.state.main_git_dir is None or id(row) in kept
        )
        painted.append(
            Fold(family=family, total=len(worktrees), hidden=len(worktrees) - limit),
        )
    return painted


def _families(rows: Sequence[Row]) -> list[tuple[Path, list[Row]]]:
    """Split the rows into the families :func:`group_families` left them in."""
    blocks: list[tuple[Path, list[Row]]] = []
    for row in rows:
        family = row.state.family
        if blocks and blocks[-1][0] == family:
            blocks[-1][1].append(row)
        else:
            blocks.append((family, [row]))
    return blocks


def _most_recent(rows: Sequence[Row], limit: int) -> list[Row]:
    """Return the ``limit`` rows that were active most recently.

    Chosen by ``active_at`` rather than by position, so ``limit`` keeps the same
    worktrees under the name sort as under the most-recently-active sort.
    ``nlargest`` breaks ties the way a stable sort does, so equal timestamps
    keep the order the family was listed in.
    """
    return heapq.nlargest(limit, rows, key=lambda row: row.active_at)


def filter_rows(
    rows: Sequence[Row],
    *,
    name: str = "",
    dirty_only: bool = False,
    unpushed_only: bool = False,
    behind_only: bool = False,
    prs_only: bool = False,
    since: float | None = None,
) -> list[Row]:
    """Keep the rows matching every active filter.

    ``name`` is matched case-insensitively against the row's full label, so a
    worktree is reachable by its own directory and by the repo it belongs to.
    ``behind_only`` keeps a repo whose default or checked-out branch is behind
    origin. ``prs_only`` counts the user's own pull requests, not the
    review-requested ones. ``since`` is a unix time compared with ``active_at``.
    """
    kept = list(rows)
    if name:
        needle = name.casefold()
        kept = [row for row in kept if needle in row.state.label.casefold()]
    if dirty_only:
        kept = [row for row in kept if row.state.dirty]
    if unpushed_only:
        kept = [row for row in kept if row.state.ahead]
    if behind_only:
        kept = [
            row for row in kept if row.remote.behind_default or row.remote.behind_branch
        ]
    if prs_only:
        kept = [row for row in kept if row.remote.prs]
    if since is not None:
        kept = [row for row in kept if row.active_at >= since]
    return kept


def sort_rows(rows: Sequence[Row], order: str) -> list[Row]:
    """Return the rows in the named order, most interesting first.

    ``order`` is one of :data:`_SORTS`; any other value sorts as ``recent``.

    Every order ends in :func:`cboard2.board.group_families`, so a repo and its
    worktrees are rendered together as one family wherever the sort put them.
    """
    if order == "name":
        return group_families(sorted(rows, key=_name_key))
    if order == "dirty":
        return group_families(
            sorted(rows, key=lambda row: (-row.state.dirty, -row.active_at)),
        )
    return group_families(sorted(rows, key=lambda row: -row.active_at))


def _name_key(row: Row) -> tuple[str, int, str]:
    """Sort a repo by name, with its worktrees directly under it.

    Sorting a worktree by its own directory name scatters it away from the repo
    it belongs to, which is the one row the user is comparing it against.
    """
    state = row.state
    if state.main_git_dir is None:
        return state.name.lower(), 0, ""
    return main_name(state.main_git_dir).lower(), 1, state.name.lower()


def branch_text(row: Row) -> Text:
    """Render the branch, marking a detached HEAD or an unreadable repo."""
    state = row.state
    if not state.readable:
        style = "red"
    elif state.detached:
        style = "yellow"
    else:
        style = "" if state.branch else "dim"
    return Text(rowtext.branch_text(row), style=style)


def head_text(row: Row) -> Text:
    """Render HEAD's subject, truncated to the column width."""
    style = "" if row.state.head_subject else "dim"
    return Text(rowtext.head_text(row), style=style)


def state_text(row: Row) -> Text:
    """Render the operation in progress, the dirty counts and the stash entries.

    Red for a repo with an operation in progress or an unmerged path: that
    one has to be finished before anything else in it can move. A repo whose
    only mark is a stash reads dim, like a clean one.
    """
    state = row.state
    if state.halted:
        style = "red"
    elif state.dirty:
        style = "yellow"
    else:
        style = "dim"
    return Text(rowtext.state_text(row), style=style)


def ahead_behind_text(row: Row) -> Text:
    """Render the distance from upstream, or a dash when level."""
    state = row.state
    if state.ahead == 0 and state.behind == 0:
        return Text(rowtext.ahead_behind_text(row), style="dim")
    style = "cyan" if state.ahead else "magenta"
    return Text(rowtext.ahead_behind_text(row), style=style)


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
"""Colors a repo name takes, one per origin host and owner.

Mid-tone, so they stay readable on a light terminal and on a dark one, and
clear of the colors the other columns use for meaning: yellow for behind the
origin, cyan for ahead and for the PR count, magenta for behind the upstream.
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


def remote_text(row: Row) -> Text:
    """Render which branch is behind its branch on origin.

    A merged pull request reads green: the work on this branch is over, which
    is what the user does something about next.
    """
    remote = row.remote
    if remote.branch_merged_pr is not None:
        style = "green"
    elif remote.behind_branch or (remote.default_answered and remote.behind_default):
        style = "yellow"
    else:
        style = "dim"
    return Text(rowtext.remote_text(row), style=style)


def pr_text(row: Row) -> Text:
    """Render the user's own open pull requests and the review-requested count.

    Red when one of their own pull requests is failing its checks, which is the state in
    this cell they have to act on themselves.
    """
    remote = row.remote
    worst = worst_checks(remote.prs)
    label = rowtext.pr_text(row, worst)
    answered = remote.prs_answered or remote.review_prs_answered
    if not answered or not (remote.prs or remote.review_prs):
        return Text(label, style="dim")
    return Text(label, style="red" if worst == CHECKS_FAILING else "cyan")


def pr_content(pr: PullRequest, now: float) -> Content:
    """Return one pull request as a linked heading and a dim detail line.

    The heading contains an OSC 8 hyperlink, which the terminal renders as
    clickable and otherwise shows as plain text. The url stays spelled out
    below it, because there it is the only way to reach the PR.

    Assembled rather than written as markup: a PR title is whatever its author
    typed, and neither ``rich.markup.escape`` nor ``textual.markup.escape``
    escapes every bracket a parser would take for a tag.
    """
    heading = f"#{pr.number}  {pr.title}"
    parts: list[str | tuple[str, str]] = [
        (heading, f"link='{pr.url}'") if _linkable(pr.url) else heading,
    ]
    mark = checks_mark(pr.checks)
    if mark:
        parts.append(
            (
                f"  {mark} {pr.checks}",
                "red" if pr.checks == CHECKS_FAILING else "dim",
            ),
        )
    if pr.draft:
        parts.append(("  draft", "magenta"))
    age = "" if pr.updated_at is None else relative(now - pr.updated_at)
    parts.append("\n")
    parts.append((f"{age}  {pr.url}", "dim"))
    return Content.assemble(*parts)


def _joined(lines: Iterable[Content]) -> Content:
    return Content("\n").join(lines)


def _linkable(url: str) -> bool:
    """Return True when ``url`` can go inside a quoted link style untouched.

    A style value is read up to its closing quote, and there is no way to
    escape one inside it. A GitHub PR url contains no quote, so the guard only
    ever rejects something unexpected.
    """
    return bool(url) and "'" not in url


def active_text(row: Row, now: float) -> Text:
    """Render when the repo was last active, and how old a dormant reading is.

    A dormant repo is polled once per ``dormant_interval``, so its row would
    otherwise read as current when it is not.
    """
    label = relative(now - row.active_at)
    if not row.state.dormant:
        return Text(label)
    age = relative(now - row.state.polled_at)
    return Text(f"{label} (read {age})", style="dim")


def row_cells(row: Row, now: float, *, colors: bool = True) -> tuple[Text, ...]:
    """Render one repo as the cells of a table row.

    ``colors`` off leaves the name uncolored, which is what
    ``origin_colors = false`` asks for.
    """
    state = row.state
    exists = Path(state.path).exists()
    name = origin_style(row) if colors else ""
    return (
        Text(
            state.row_label if exists else f"✗ {state.row_label.lstrip()}",
            style=name if exists else "strike dim",
        ),
        branch_text(row),
        head_text(row),
        Text(
            "—" if state.head_time is None else relative(now - state.head_time),
            style="dim" if state.head_time is None else "",
        ),
        state_text(row),
        ahead_behind_text(row),
        remote_text(row),
        pr_text(row),
        active_text(row, now),
    )


def fold_cells(fold: Fold) -> tuple[Text, ...]:
    """Render a fold row: the hidden count, and the key that changes it."""
    if fold.hidden:
        plural = "" if fold.hidden == 1 else "s"
        label = f"  ⑂ {fold.hidden} more worktree{plural}"
        action = "enter to expand"
    else:
        label = f"  ⑂ {fold.total} worktrees"
        action = "enter to collapse"
    blanks = (Text("") for _ in range(len(_COLUMNS) - 2))
    return (Text(label, style="dim"), Text(action, style="dim"), *blanks)


def column_widths(cells: Sequence[tuple[str, tuple[Text, ...]]]) -> list[int]:
    """Return the width each column needs for ``cells``, header included.

    Textual grows an auto-width column when a row is added and leaves it alone
    when a cell is overwritten, so :meth:`CboardApp.write_changed` compares
    against these to find when a cell no longer fits.
    """
    widths = [cell_len(label) for label in _COLUMNS]
    for _, row in cells:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], cell_len(cell.plain))
    return widths


def _paint(cell: Text) -> tuple[str, str]:
    """Return what a cell shows, as the pair a repaint compares."""
    return cell.plain, str(cell.style)


def painted_row(
    entry: Row | Fold,
    now: float,
    *,
    colors: bool = True,
) -> tuple[str, tuple[Text, ...]]:
    """Return the table key and cells for a repo row or a fold row."""
    if isinstance(entry, Fold):
        return entry.key, fold_cells(entry)
    return str(entry.state.path), row_cells(entry, now, colors=colors)


def worker_cancelled() -> bool:
    """Return True when the running thread worker has been cancelled.

    Textual's ``exclusive`` cancels the awaiting task, not the executor thread
    already inside the callable, so a superseded worker runs to the end and its
    result would overwrite the newer one.
    """
    try:
        worker = cast("Worker[None]", get_current_worker())
    except NoActiveWorker:
        return False
    return worker.is_cancelled


def cursor_key(table: DataTable[str | Text]) -> str | None:
    """Return the row key under the cursor, or None when it is on no row."""
    if table.row_count == 0:
        return None
    try:
        cell = table.coordinate_to_cell_key(table.cursor_coordinate)
    except CellDoesNotExist:
        return None
    return cell.row_key.value


def restore_cursor(table: DataTable[str | Text], key: str | None) -> None:
    """Move the cursor back to ``key``, or leave it alone if that row is gone.

    A repo can be filtered out or deleted between two renders, and leaving the
    cursor on the top row, where clearing the table put it, is better than not
    rendering. ``scroll=False`` keeps the viewport where the user left it.
    """
    if key is None:
        return
    try:
        index = table.get_row_index(key)
    except RowDoesNotExist:
        return
    table.move_cursor(row=index, scroll=False)


class NameFilter(Input):
    """The one-line repo-name filter that ``/`` opens above the table."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "close_filter", "Clear filter", show=False),
    ]

    def action_close_filter(self) -> None:
        """Clear the text and hand the keyboard back to the table."""
        app = cast("CboardApp", self.app)  # pyright: ignore[reportUnknownMemberType]
        app.close_filter()


class DetailScreen(ModalScreen[None]):
    """One repo up close: its changed files, branches and HEAD movements."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape,q,enter", "dismiss_detail", "Close"),
    ]

    CSS = """
    DetailScreen { align: center middle; }
    #detail {
        width: 84%;
        height: 84%;
        border: round $accent;
        background: $surface;
        padding: 1 2;
    }
    .detail-heading { text-style: bold; margin-top: 1; }
    """

    def __init__(
        self,
        row: Row,
        board: Board,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__()
        self._row = row
        self._board = board
        self._clock = clock

    def compose(self) -> ComposeResult:
        """Lay out the repo's files, branches and recent HEAD movements.

        Every section builds a :class:`Content` rather than a markup string.
        Repo names, branch names, paths and commit subjects are all shown on
        this screen unescaped, and a subject as ordinary as ``[ci skip]`` parses
        as a style tag and makes the modal fail to render.
        """
        state = self._row.state
        now = self._clock()
        with VerticalScroll(id="detail"):
            yield Static(
                Content.assemble(
                    (state.label, "bold"),
                    "\n",
                    (str(state.path), "dim"),
                ),
            )
            yield Static("Remote", classes="detail-heading")
            yield Static(self.remote_content())
            yield Static("My open pull requests", classes="detail-heading")
            yield Static(self.prs_content(now))
            yield Static("Awaiting my review", classes="detail-heading")
            yield Static(self.review_content(now))
            yield Static("Working tree", classes="detail-heading")
            yield Static(self.working_content())
            yield Static("Changed files", classes="detail-heading")
            yield Static(self.files_content())
            yield Static("Branches", classes="detail-heading")
            yield Static(self.branches_content(now))
            yield Static("Recent HEAD movements", classes="detail-heading")
            yield Static(self.entries_content(now))

    def remote_content(self) -> Content:
        """Return what the origin says about this repo's branches.

        The checked-out branch comes first when its PR has merged or when it
        lags, and the default branch's line follows either way: a feature
        branch behind its own origin tip says nothing about whether ``main``
        here is current.
        """
        remote = self._row.remote
        if remote.origin is None:
            return Content.styled("no origin", "dim")
        color = origin_style(self._row) if self._board.config.origin_colors else ""
        label = (remote.slug or remote.origin, color)
        if not remote.default_answered:
            return Content.assemble(label, "  ", ("not read", "dim"))
        merged = remote.branch_merged_pr
        if merged is not None:
            return Content.assemble(
                label,
                "  ",
                (f"{remote.branch_remote} was merged in #{merged.number}", "green"),
                "\n",
                (f"{merged.title}  {merged.url}", "dim"),
                "\n",
                self._default_line(),
            )
        if remote.behind_branch:
            return Content.assemble(
                label,
                "  ",
                (
                    f"this branch is behind {ORIGIN}/{remote.branch_remote}",
                    "yellow",
                ),
                "\n",
                (f"origin tip {remote.branch_sha}", "dim"),
                "\n",
                self._default_line(),
            )
        return Content.assemble(label, "  ", self._default_line())

    def _default_line(self) -> Content:
        """Return whether the default branch is behind origin, without the label."""
        remote = self._row.remote
        if remote.behind_default:
            return Content.assemble(
                (
                    (
                        f"{remote.default_branch} is behind "
                        f"{ORIGIN}/{remote.default_branch}"
                    ),
                    "yellow",
                ),
                "\n",
                (f"origin tip {remote.default_sha}", "dim"),
            )
        return Content.styled(f"{remote.default_branch} is current", "dim")

    def prs_content(self, now: float) -> Content:
        """Return the user's open pull requests on this repo, newest number first."""
        remote = self._row.remote
        if not remote.prs_answered:
            return Content.styled("not read", "dim")
        if not remote.prs:
            return Content.styled("none open", "dim")
        return _joined(pr_content(pr, now) for pr in remote.prs)

    def review_content(self, now: float) -> Content:
        """Return the review-requested pull requests on this repo."""
        remote = self._row.remote
        if not remote.review_prs_answered:
            return Content.styled("not read", "dim")
        if not remote.review_prs:
            return Content.styled("none", "dim")
        return _joined(pr_content(pr, now) for pr in remote.review_prs)

    def working_content(self) -> Content:
        """Return the operation in progress, unmerged paths and stash entries."""
        state = self._row.state
        lines: list[Content] = []
        if state.operation != NO_OPERATION:
            lines.append(
                Content.styled(f"{state.operation} in progress, unfinished", "red"),
            )
        if state.unmerged:
            plural = "" if state.unmerged == 1 else "s"
            lines.append(
                Content.styled(f"{state.unmerged} unmerged path{plural}", "red"),
            )
        if state.stashed:
            entries = "entry" if state.stashed == 1 else "entries"
            lines.append(Content.styled(f"{state.stashed} stash {entries}", "yellow"))
        if not lines:
            return Content.styled("no operation in progress, no stash entries", "dim")
        return _joined(lines)

    def files_content(self) -> Content:
        """Return the dirty paths, capped, or a note that the working tree is clean."""
        paths = self._row.state.dirty_paths
        if not paths:
            return Content.styled("working tree clean", "dim")
        lines = [Content(path) for path in paths[:_DETAIL_FILE_LIMIT]]
        if len(paths) > _DETAIL_FILE_LIMIT:
            extra = len(paths) - _DETAIL_FILE_LIMIT
            lines.append(Content.styled(f"… and {extra} more", "dim"))
        return _joined(lines)

    def branches_content(self, now: float) -> Content:
        """Return the local branches with the age of each tip."""
        found = branches(self._row.state.path)
        if not found:
            return Content.styled("no local branches", "dim")
        return _joined(
            Content.assemble(
                branch.name,
                "  ",
                (relative(now - branch.committed_at), "dim"),
                "  ",
                branch.subject,
            )
            for branch in found
        )

    def entries_content(self, now: float) -> Content:
        """Return this repo's recent HEAD movements."""
        mine = self._board.entries(self._row.state.path, limit=_DETAIL_ENTRY_LIMIT)
        if not mine:
            return Content.styled("no reflog entries", "dim")
        return _joined(
            Content.assemble(
                (f"{relative(now - entry.at):>9}", "dim"),
                "  ",
                f"{entry.verb:<12} {entry.detail}",
            )
            for entry in mine
        )

    def action_dismiss_detail(self) -> None:
        """Close the detail modal."""
        self.dismiss()


class ActivityScreen(ModalScreen[None]):
    """The merged cross-repo reflog feed, newest first."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape,q,a", "dismiss_activity", "Close"),
    ]

    CSS = """
    ActivityScreen { align: center middle; }
    #activity {
        width: 92%;
        height: 84%;
        border: round $accent;
        background: $surface;
        padding: 1 2;
    }
    """

    def __init__(
        self,
        board: Board,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__()
        self._board = board
        self._clock = clock

    def compose(self) -> ComposeResult:
        """Lay out the feed table."""
        with VerticalScroll(id="activity"):
            yield Static("[b]Activity[/b] · newest first")
            yield DataTable[str](zebra_stripes=True)

    def on_mount(self) -> None:
        """Add the columns and fill the table once."""
        table = cast("DataTable[str]", self.query_one(DataTable))
        table.add_columns(*_ACTIVITY_COLUMNS)
        now = self._clock()
        for entry in self._board.activity(limit=_ACTIVITY_LIMIT):
            table.add_row(
                relative(now - entry.at),
                entry.repo_name,
                entry.verb,
                entry.detail,
            )

    def action_dismiss_activity(self) -> None:
        """Close the activity modal."""
        self.dismiss()


class CboardApp(App[None]):
    """Live dashboard of every repo under the configured roots.

    ``refresh_interval`` is the number of seconds between polls. ``config_file`` is
    the file ``D`` writes to, and defaults to :func:`cboard2.config.config_path`.
    """

    TITLE = "cboard2"

    AUTO_FOCUS = "DataTable"
    """The table takes the keyboard at startup.

    Textual's default focuses the first focusable widget, which is the name
    filter — every binding would then be typed into it instead of firing.
    """

    CSS = """
    DataTable {
        height: 1fr;
    }
    NameFilter {
        display: none;
    }
    NameFilter.open {
        display: block;
    }
    """
    """Without a height the table stops at its last row, leaving its own
    horizontal scrollbar stranded mid-screen above the footer. The filter is
    laid out above the table and takes its row only while ``/`` has opened it."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("q", "quit", "Quit"),
        Binding("d", "toggle_dirty", "Dirty only"),
        Binding("D", "toggle_dormant", "Dormant"),
        Binding("u", "toggle_unpushed", "Ahead only"),
        Binding("b", "toggle_behind", "Behind origin"),
        Binding("p", "toggle_prs", "Open PRs"),
        Binding("slash", "open_filter", "Filter by name"),
        Binding("P", "pull_default", "Pull default"),
        Binding("A", "pull_behind", "Pull behind"),
        Binding("s", "cycle_sort", "Sort"),
        Binding("t", "cycle_window", "Window"),
        Binding("a", "open_activity", "Activity"),
        Binding("r", "refresh_now", "Poll"),
        Binding("R", "refresh_all", "Poll all"),
    ]

    def __init__(
        self,
        board: Board,
        *,
        # Also fixed text in action_toggle_dormant and configwrite._ABSENT_BLOCK.
        refresh_interval: float = 2.0,
        clock: Callable[[], float] = time.time,
        config_file: Path | None = None,
    ) -> None:
        super().__init__()
        self._board = board
        self._refresh_interval = refresh_interval
        self._clock = clock
        self._config_file = config_file or config_path()
        self._rows: list[Row] = []
        self._name_filter = ""
        self._dirty_only = False
        self._unpushed_only = False
        self._behind_only = False
        self._prs_only = False
        self._sort = _SORTS[0]
        self._window_index = 0
        self._painted: Painted = {}
        self._widths: list[int] = [cell_len(label) for label in _COLUMNS]
        self._screen_keys: tuple[str, ...] = ()
        self._reorder = True
        self._pulling: set[Path] = set()
        self._pull_queue: deque[tuple[Path, str | None, bool]] = deque()
        self._pull_steps: dict[Path, str] = {}
        self._pulls_running: set[Path] = set()
        self._expanded: set[Path] = set()

    def compose(self) -> ComposeResult:
        """Lay out the header, name filter, repo table and footer."""
        yield Header()
        yield NameFilter(placeholder="repo name…", id="name-filter")
        yield DataTable[str | Text](zebra_stripes=True)
        yield Footer()

    def on_mount(self) -> None:
        """Add columns, poll once, then poll on the interval."""
        table = cast("DataTable[str | Text]", self.query_one(DataTable))
        table.cursor_type = "row"
        table.add_columns(*_COLUMNS)
        self.poll()
        self.set_interval(self._refresh_interval, self.poll)
        if self._board.config.remote:
            self.poll_remote()
            self.set_interval(self._board.config.remote_interval, self.poll_remote)

    @work(thread=True, exclusive=True, group="poll")
    def poll(self, *, force: bool = False, rescan: bool = False) -> None:
        """Read git in a worker thread, then hand the rows back to the UI.

        ``exclusive`` cancels a poll still running when the next poll starts. Its
        thread runs to the end, and :func:`worker_cancelled` keeps its rows from
        replacing the newer ones. Walking the roots happens in here too, which is
        why it must not run on the UI thread. ``force`` and ``rescan`` are passed to
        :meth:`cboard2.board.Board.refresh`.
        """
        try:
            rows = self._board.refresh(force=force, rescan=rescan)
        except Exception as exc:  # noqa: BLE001
            self.call_from_thread(self.worker_failed, "poll", exc)
            return
        if worker_cancelled():
            return
        self.call_from_thread(self.apply_rows, rows)

    @work(thread=True, exclusive=True, group="remote")
    def poll_remote(self, *, force: bool = False) -> None:
        """Read the origins in its own worker, then poll so the rows pick it up.

        A separate group from ``poll`` on purpose: the network calls take
        seconds, and sharing the exclusive poll worker would freeze the table
        for that long every interval. ``force`` reads again before
        ``remote_interval`` has elapsed.
        """
        try:
            changed = self._board.read_remote(force=force)
        except Exception as exc:  # noqa: BLE001
            self.call_from_thread(self.worker_failed, "remote read", exc)
            return
        if changed and not worker_cancelled():
            self.call_from_thread(self.poll)

    def worker_failed(self, what: str, exc: BaseException) -> None:
        """Report a worker's exception on the UI thread.

        Textual runs with ``exit_on_error``, so an exception left to escape a
        worker body closes the dashboard.
        """
        self.notify(f"{what} failed: {exc}", severity="error", timeout=10.0)

    def apply_rows(self, rows: Sequence[Row]) -> None:
        """Store the newest rows, drop those of repos removed from disk, render again.

        ``rows`` have to be in :meth:`cboard2.board.Board.refresh` order: the
        most-recently-active sort keeps the order they arrive in, as
        :meth:`visible_rows` explains.
        """
        self._rows = list(rows)
        self.forget_absent()
        self.render_rows()

    def forget_absent(self) -> None:
        """Drop expansion and pull state for repos the last walk no longer found.

        Both sets otherwise grow for the length of the session: a family
        toggled open and then deleted keeps its entry for good. A pull that is
        queued or running keeps its entry either way, because that is what
        stops a second ``P`` on the same repo.
        """
        self._expanded &= {row.state.family for row in self._rows}
        busy = self._pulls_running | {path for path, *_ in self._pull_queue}
        self._pulling &= {row.state.path for row in self._rows} | busy

    def visible_rows(self) -> list[Row]:
        """Return the rows the filters and sort leave on screen.

        The most-recently-active sort is skipped rather than run:
        :meth:`Board.refresh` already sorted on ``active_at`` and grouped the
        families, and :func:`filter_rows` only drops rows, which leaves both
        intact. Every other order re-sorts, so it groups again.
        """
        _, window = _WINDOWS[self._window_index]
        since = None if window is None else self._clock() - window
        kept = filter_rows(
            self._rows,
            name=self._name_filter,
            dirty_only=self._dirty_only,
            unpushed_only=self._unpushed_only,
            behind_only=self._behind_only,
            prs_only=self._prs_only,
            since=since,
        )
        if self._sort == "recent":
            return kept
        return sort_rows(kept, self._sort)

    def render_rows(self) -> None:
        """Write the changed cells, and rebuild only when the row set changes.

        A rebuild is the only way to change row order, and it can move every row
        while someone is reading the list. So the order refreshes only on an
        explicit key or when a repo is added to or removed from the visible rows.
        """
        try:
            table = cast("DataTable[str | Text]", self.query_one(DataTable))
        except NoMatches:
            return  # screen torn down mid-poll; nothing to draw

        visible = cap_worktrees(
            self.visible_rows(),
            expanded=self._expanded,
            limit=self._board.config.worktree_limit,
        )
        now = self._clock()
        cells = [
            painted_row(entry, now, colors=self._board.config.origin_colors)
            for entry in visible
        ]
        keys = tuple(key for key, _ in cells)
        folds = [entry for entry in visible if isinstance(entry, Fold)]

        if self._reorder or set(keys) != set(self._screen_keys):
            self.rebuild(table, cells)
            self._screen_keys = keys
        else:
            self.write_changed(table, cells)

        self._painted = {key: tuple(_paint(cell) for cell in row) for key, row in cells}
        self._reorder = False
        self.sub_title = self.status_text(
            len(visible) - len(folds),
            sum(fold.hidden for fold in folds),
        )

    def rebuild(
        self,
        table: DataTable[str | Text],
        cells: Sequence[tuple[str, tuple[Text, ...]]],
    ) -> None:
        """Clear and re-add every row, restoring the cursor and the scroll offset.

        Clearing resets both, so both are read first and put back after.
        """
        selected = cursor_key(table)
        offset = table.scroll_offset
        table.clear()
        for key, row in cells:
            table.add_row(*row, key=key)
        self._widths = column_widths(cells)
        restore_cursor(table, selected)
        table.scroll_to(offset.x, offset.y, animate=False)

    def write_changed(
        self,
        table: DataTable[str | Text],
        cells: Sequence[tuple[str, tuple[Text, ...]]],
    ) -> None:
        """Overwrite only the cells whose text or style differs from what was rendered.

        A cell wider than its column asks for the width back: the table opens
        before the first remote read, so ``PR`` starts at the width of its header
        and every longer reading after it would be cut. The ask is limited to
        cells that grew, because a narrower one sends Textual over every cell in
        the column, and the age columns shorten on the poll.
        """
        columns = list(table.columns)
        for key, row in cells:
            previous = self._painted.get(key)
            for index, cell in enumerate(row):
                if previous is not None and previous[index] == _paint(cell):
                    continue
                width = cell_len(cell.plain)
                grew = width > self._widths[index]
                if grew:
                    self._widths[index] = width
                table.update_cell(key, columns[index], cell, update_width=grew)

    def status_text(self, visible: int, folded: int = 0) -> str:
        """Describe what the table is showing, for the header's subtitle.

        ``visible`` is the number of repo rows shown and ``folded`` the number of
        worktrees collapsed out of view.
        """
        label, _ = _WINDOWS[self._window_index]
        parts = [f"{visible}/{len(self._rows)} repos", f"sort: {self._sort}"]
        active = [
            name
            for name, on in (
                ("dirty", self._dirty_only),
                ("ahead", self._unpushed_only),
                ("behind", self._behind_only),
                ("with PRs", self._prs_only),
            )
            if on
        ]
        if active:
            parts.append(f"{' + '.join(active)} only")
        if self._name_filter:
            parts.append(f"name ~ {self._name_filter}")
        if label != "all":
            parts.append(f"active <{label}")
        if folded:
            parts.append(f"{folded} worktrees collapsed")
        parts.extend(f"{path.name} {step}" for path, step in self._pull_steps.items())
        read_at = self._board.remote_read_at
        if read_at is not None:
            parts.append(f"remote read {relative(self._clock() - read_at)}")
        return " · ".join(parts)

    def action_toggle_dirty(self) -> None:
        """Show only repos with uncommitted changes."""
        self._dirty_only = not self._dirty_only
        self._reorder = True
        self.render_rows()

    def action_toggle_unpushed(self) -> None:
        """Show only repos whose branch is ahead of its upstream."""
        self._unpushed_only = not self._unpushed_only
        self._reorder = True
        self.render_rows()

    def action_toggle_behind(self) -> None:
        """Show only repos whose default or checked-out branch is behind its origin."""
        self._behind_only = not self._behind_only
        self._reorder = True
        self.render_rows()

    def action_toggle_prs(self) -> None:
        """Show only repos where the user has an open pull request."""
        self._prs_only = not self._prs_only
        self._reorder = True
        self.render_rows()

    def action_open_filter(self) -> None:
        """Open the name filter and put the cursor in it."""
        try:
            entry = self.query_one(NameFilter)
        except NoMatches:
            return
        entry.add_class("open")
        entry.focus()

    def close_filter(self) -> None:
        """Hide the name filter, drop its text and focus the table again.

        Bound to escape inside the input. The rows it filtered out are shown
        again on the repaint, and the cursor is placed on whichever of them it
        was on.
        """
        try:
            entry = self.query_one(NameFilter)
        except NoMatches:
            return
        entry.remove_class("open")
        entry.value = ""
        self._name_filter = ""
        self._reorder = True
        self.render_rows()
        try:
            self.query_one(DataTable).focus()
        except NoMatches:
            return

    def on_input_changed(self, event: Input.Changed) -> None:
        """Narrow the table as the filter text is typed."""
        if event.input.id != "name-filter":
            return
        self._name_filter = event.value
        self._reorder = True
        self.render_rows()

    def action_pull_default(self) -> None:
        """Check out the selected repo's default branch and pull it.

        No prompt: ``P`` and ``A`` are the only keys in the dashboard that write
        to a repo, and this one runs on the row under the cursor.
        """
        row = self.selected_row()
        if row is None:
            return
        if not self.queue_pull(row, move=True):
            self.notify(f"{row.state.name} is already being pulled")
            return

        if len(self._pulls_running) >= _PULL_LIMIT:
            self.notify(
                f"{row.state.name} is queued behind {len(self._pulls_running)} pulls"
            )
        else:
            self.notify(f"pulling {row.state.name}…")
        self.start_pulls()

    def action_pull_behind(self) -> None:
        """Bring the visible repos whose default branch is behind up to date.

        ``behind_default`` is one of the two markers ``b`` filters on, so a repo
        behind only on its checked-out branch is left alone. So is a repo with no
        finished remote read, rather than pulling every repo the dashboard lists.

        ``move=False`` keeps the branch the user has checked out: ``behind_default``
        is about the default branch, and one keypress covers every visible repo.
        """
        behind = [row for row in self.visible_rows() if row.remote.behind_default]
        if not behind:
            self.notify("no visible repo is behind its origin")
            return

        queued = [row for row in behind if self.queue_pull(row, move=False)]
        if not queued:
            self.notify("every repo behind its origin is already being pulled")
            return

        self.notify(f"pulling {len(queued)} repos…")
        self.start_pulls()

    def queue_pull(self, row: Row, *, move: bool) -> bool:
        """Put ``row`` in the pull queue, or return False if it is in it already.

        Two git processes in one repo both try to take ``index.lock``, so a path
        stays in ``self._pulling`` from here until :meth:`pulled` clears it.

        ``move`` is stored with each queued repo rather than being read at
        the worker, because ``P`` and ``A`` share the queue and ask for different
        things from the same path.
        """
        path = row.state.path
        if path in self._pulling:
            return False
        self._pulling.add(path)
        self._pull_queue.append((path, row.remote.default_branch, move))
        return True

    @work(thread=True, group="pull")
    def pull(self, path: Path, default_branch: str | None, *, move: bool) -> None:
        """Run the pull off the UI thread, then hand the outcome back.

        Not exclusive: pulling two repos one after the other should finish
        both, and a fetch already under way cannot be interrupted anyway.

        ``finally`` rather than ``except`` alone: :meth:`pulled` is what
        removes ``path`` from ``self._pulling``, so a path that skipped it
        would refuse every later pull for the rest of the session.
        """
        outcome = Outcome(ok=False, message="pull did not run")
        try:
            outcome = pull_default(
                path,
                default_branch=default_branch,
                move=move,
                on_step=lambda step: self.call_from_thread(self.pull_step, path, step),
            )
        except Exception as exc:  # noqa: BLE001
            outcome = Outcome(ok=False, message=f"pull could not run: {exc}")
        finally:
            self.call_from_thread(self.pulled, path, outcome)

    def start_pulls(self) -> None:
        """Start queued pulls up to :data:`_PULL_LIMIT`.

        The count needs no lock: every caller runs on the UI thread, either as
        a key action or as the callback a finished worker marshals back.
        """
        while self._pull_queue and len(self._pulls_running) < _PULL_LIMIT:
            path, branch, move = self._pull_queue.popleft()
            self._pulls_running.add(path)
            self.pull(path, branch, move=move)

    def pull_step(self, path: Path, step: str) -> None:
        """Name the git step ``path`` has reached, in the header subtitle."""
        self._pull_steps[path] = step
        self.render_rows()

    def pulled(self, path: Path, outcome: Outcome) -> None:
        """Report what the pull did, and poll after a success to show the new state.

        Also starts the next queued pull.
        """
        self._pulling.discard(path)
        self._pulls_running.discard(path)
        if self._pull_steps.pop(path, None) is not None:
            self.render_rows()
        self.start_pulls()
        label = f"{path.name}: {outcome.message}"
        if not outcome.ok:
            self.notify(label, severity="error", timeout=10.0)
            return
        self.notify(f"{label} ({outcome.branch})")
        self.poll()

    def selected_row(self) -> Row | None:
        """Return the row under the cursor, or None when it is on no repo row."""
        try:
            table = cast("DataTable[str | Text]", self.query_one(DataTable))
        except NoMatches:
            return None
        key = cursor_key(table)
        if key is None:
            return None
        return next((row for row in self._rows if str(row.state.path) == key), None)

    def action_cycle_sort(self) -> None:
        """Move to the next sort order."""
        self._sort = _SORTS[(_SORTS.index(self._sort) + 1) % len(_SORTS)]
        self._reorder = True
        self.render_rows()

    def action_cycle_window(self) -> None:
        """Move to the next time window."""
        self._window_index = (self._window_index + 1) % len(_WINDOWS)
        self._reorder = True
        self.render_rows()

    def action_refresh_now(self) -> None:
        """Walk the roots, poll now (honoring the dormant interval) and re-sort."""
        self._reorder = True
        self.poll(rescan=True)

    def action_refresh_all(self) -> None:
        """Walk the roots, poll every repo and run a remote read now, then re-sort."""
        self._reorder = True
        self.poll(force=True, rescan=True)
        if self._board.config.remote:
            self.poll_remote(force=True)

    def action_toggle_dormant(self) -> None:
        """Mark the selected repo dormant, or wake it if it already is.

        Writes the config so the choice is kept after the dashboard exits, and
        walks the roots again so the row shows the flag without a restart. No
        reorder flag is set: a repo changing its poll rate is not a reason to
        move every row.
        """
        try:
            table = cast("DataTable[str | Text]", self.query_one(DataTable))
        except NoMatches:
            return
        key = cursor_key(table)
        if key is None or key.startswith(_FOLD_PREFIX):
            return

        selected = Path(key)
        dormant = toggled(self._board.config.dormant, selected)
        try:
            write_dormant(self._config_file, dormant)
        except (ConfigError, OSError, ValueError) as exc:
            self.notify(f"could not write {self._config_file}: {exc}", severity="error")
            return

        self._board.config = replace(self._board.config, dormant=dormant)
        state = "dormant" if selected in dormant else "polled every 2 seconds"
        self.notify(f"{selected.name} is now {state}")
        self.poll(rescan=True)

    def action_open_activity(self) -> None:
        """Open the cross-repo activity feed."""
        self.push_screen(ActivityScreen(self._board, clock=self._clock))

    def toggle_fold(self, family: Path) -> None:
        """Render every worktree of ``family``, or at most ``worktree_limit`` again."""
        if family in self._expanded:
            self._expanded.discard(family)
        else:
            self._expanded.add(family)
        self._reorder = True
        self.render_rows()

    def on_data_table_row_selected(
        self,
        event: DataTable.RowSelected,
    ) -> None:
        """Open the detail modal, or fold the repo when the row is a fold row."""
        key = event.row_key.value
        if key is None:
            return
        if key.startswith(_FOLD_PREFIX):
            self.toggle_fold(Path(key.removeprefix(_FOLD_PREFIX)))
            return
        for row in self._rows:
            if str(row.state.path) == key:
                self.push_screen(DetailScreen(row, self._board, clock=self._clock))
                return
