"""Textual dashboard over the live git poll.

Polling runs in a thread worker: 95 repos take about a quarter of a second, which is
a visible stall if it happens on the UI thread.

Textual is imported here and nowhere else; :mod:`cboard2.app` says why.
"""

from __future__ import annotations

import asyncio
import heapq
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, cast

from rich.cells import cell_len
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.color import Color
from textual.containers import VerticalScroll
from textual.content import Content
from textual.css.query import NoMatches
from textual.screen import ModalScreen
from textual.widgets import DataTable, Footer, Header, Input, Static
from textual.widgets.data_table import CellDoesNotExist, RowDoesNotExist
from textual.worker import (
    NoActiveWorker,
    Worker,
    get_current_worker,  # pyright: ignore[reportUnknownVariableType]
)

from cboard2.activity import branches
from cboard2.board import group_families
from cboard2.config import ConfigError, config_path
from cboard2.configwrite import toggled, write_dormant
from cboard2.constants import PULL_MAX_WORKERS
from cboard2.discovery import main_name
from cboard2.gitstate import NO_OPERATION
from cboard2.pull import Outcome, PullJob, plan_pulls, pull_default, run_job
from cboard2.remote import CHECKS_FAILING, ORIGIN, checks_mark
from cboard2.rowtext import relative
from cboard2.sshshare import SharedSshRunner
from cboard2.tablecells import (
    FOLD_PREFIX,
    NARROW_BELOW,
    Fold,
    Layout,
    Look,
    PullStatus,
    Summary,
    count_slots,
    fit_columns,
    fitted,
    fitted_rows,
    headings,
    origin_style,
    summary_text,
    table_cells,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Container, Iterable, Sequence

    from cboard2.board import Board, Row
    from cboard2.remote import PullRequest

type Paint = tuple[str, str, tuple[tuple[int, int, str], ...]]
"""A cell's text, its style, and the start, end and style of each styled part."""

type Painted = dict[str, tuple[Paint, ...]]
"""What was last written per cell, so only changed cells are rewritten.

The styles are stored with the text because a cell can keep its text and change
color, as the bar beside a repo name does when its origin changes.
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

_REMOTE_GROUP = "remote"
"""Worker group of the remote reads."""

_TABLE_EDGES = 2
"""Columns beside the table's cells: its left padding and its vertical scrollbar."""

_TINT_SHARES = (0.16, 0.11)
"""How much of the theme's warning color the behind-first rows get, even and odd."""

_DETAIL_FILE_LIMIT = 40
_DETAIL_ENTRY_LIMIT = 15
_ACTIVITY_LIMIT = 200
_ACTIVITY_COLUMNS = ("When", "Repo", "Verb", "Detail")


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


def _paint(cell: Text) -> Paint:
    """Return what a cell shows, in the form a repaint compares."""
    spans = tuple((span.start, span.end, str(span.style)) for span in cell.spans)
    return cell.plain, str(cell.style), spans


def _entry_key(entry: Row | Fold) -> str:
    """Return the table row key of a repo row or a fold row."""
    return entry.key if isinstance(entry, Fold) else str(entry.state.path)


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
            verb = self._verb(self._row.branch_diverged)
            return Content.assemble(
                label,
                "  ",
                (
                    f"this branch {verb} {ORIGIN}/{remote.branch_remote}",
                    "yellow",
                ),
                "\n",
                (f"origin tip {remote.branch_sha}", "dim"),
                "\n",
                self._default_line(),
            )
        return Content.assemble(label, "  ", self._default_line())

    @staticmethod
    def _verb(diverged: bool) -> str:  # noqa: FBT001
        return "has diverged from" if diverged else "is behind"

    def _default_line(self) -> Content:
        """Return whether the default branch is behind origin, without the label."""
        remote = self._row.remote
        if remote.behind_default:
            return Content.assemble(
                (
                    (
                        f"{remote.default_branch} "
                        f"{self._verb(self._row.default_diverged)} "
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
        padding-left: 1;
        scrollbar-size-vertical: 1;
    }
    DataTable > .datatable--header {
        background: $surface;
        color: $text-muted;
        text-style: none;
    }
    DataTable > .datatable--cursor, DataTable:focus > .datatable--cursor {
        background: $primary 45%;
        color: $text;
        text-style: none;
    }
    NameFilter {
        display: none;
    }
    NameFilter.open {
        display: block;
    }
    #summary-box {
        display: none;
        height: auto;
        max-height: 40%;
        padding: 0 1;
        background: $panel;
        scrollbar-size-vertical: 1;
    }
    #summary-box.asking {
        background: $warning-muted;
    }
    """
    """Without a height the table stops at its last row, leaving its own
    horizontal scrollbar stranded mid-screen above the footer. The filter is
    laid out above the table and takes its row only while ``/`` has opened it. The
    summary grows with the number of failed pulls, and scrolls past 40%."""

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
        Binding("escape", "dismiss_result", "Dismiss", show=False),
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
        self._layout: Layout | None = None
        self._narrow = False
        self._screen_keys: tuple[str, ...] = ()
        self._reorder = True
        self._front: frozenset[Path] = frozenset()
        self._order: dict[Path, int] | None = None
        self._read_unshown = False
        self._summary_shown = Text()
        self._switch_asked: tuple[Path, str | None] | None = None
        self._pull_runner = SharedSshRunner()
        # Not asyncio's default pool, which the polls use: on a machine with four
        # cores it has eight threads, and eight pulls would leave none for a poll.
        self._pull_pool = ThreadPoolExecutor(PULL_MAX_WORKERS, "pull")
        self._pulling: set[Path] = set()
        self._pull_queue: deque[tuple[PullJob, bool]] = deque()
        self._pulls_running: dict[Path, Path] = {}  # repo path to its family
        self._pulls: dict[Path, PullStatus] = {}  # kept until the result is dismissed
        self._expanded: set[Path] = set()

    async def run_async(self, **options: Any) -> None:
        """Run the app, then wait for the pulls that are still running.

        The wait is inside the event loop, because a pull hands its outcome back
        through it, and after Textual has restored the terminal.
        """
        try:
            await super().run_async(**options)
        finally:
            await asyncio.to_thread(self._pull_pool.shutdown)

    def compose(self) -> ComposeResult:
        """Lay out the header, name filter, summary line, repo table and footer.

        The table keeps a cell's own text color on the selected row, so the cursor
        does not hide which counts are red.
        """
        yield Header()
        yield NameFilter(placeholder="repo name…", id="name-filter")
        with VerticalScroll(id="summary-box", can_focus=False):
            yield Static(id="summary")
        yield DataTable[str | Text](
            zebra_stripes=True,
            cursor_type="row",
            cell_padding=0,
            cursor_foreground_priority="renderable",
            cursor_background_priority="css",
        )
        yield Footer()

    def on_resize(self) -> None:
        """Fit the columns to the new width, which ``size`` has after this message."""
        self.call_next(self.render_rows)

    def on_mount(self) -> None:
        """Poll once, then poll on the interval."""
        self.theme_changed_signal.subscribe(self, lambda _theme: self.render_rows())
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

    @work(thread=True, exclusive=True, group=_REMOTE_GROUP)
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
            self.call_from_thread(self.show_read)

    def show_read(self) -> None:
        """Poll after a remote read that changed something.

        Until the poll's rows arrive the read counts as in progress, because the line
        above the table would otherwise say that nothing is behind.
        """
        self._read_unshown = True
        self.poll()

    def worker_failed(self, what: str, exc: BaseException) -> None:
        """Report a worker's exception on the UI thread.

        Textual runs with ``exit_on_error``, so an exception left to escape a
        worker body closes the dashboard.
        """
        self._read_unshown = False
        self.notify(f"{what} failed: {exc}", severity="error", timeout=10.0)

    def apply_rows(self, rows: Sequence[Row]) -> None:
        """Store the newest rows, drop those of repos removed from disk, render again.

        ``rows`` have to be in :meth:`cboard2.board.Board.refresh` order: the
        most-recently-active sort keeps the order they arrive in, as
        :meth:`visible_rows` explains.
        """
        self._rows = list(rows)
        self._read_unshown = False
        self.forget_absent()
        if self._order is None:
            front = self.behind_families()
            if front != self._front:
                self._front = front
                self._reorder = True
        self.render_rows()

    def behind_families(self) -> frozenset[Path]:
        """Return the families with a repo that ``A`` would pull."""
        return frozenset(job.family for job in plan_pulls(self._rows))

    def forget_absent(self) -> None:
        """Drop expansion and pull state for repos the last walk no longer found.

        Both sets otherwise grow for the length of the session: a family
        toggled open and then deleted keeps its entry for good. A pull that is
        queued or running keeps its entry either way, because that is what
        stops a second ``P`` on the same repo.
        """
        self._expanded &= {row.state.family for row in self._rows}
        busy = {*self._pulls_running, *(job.path for job, _ in self._pull_queue)}
        self._pulling &= {row.state.path for row in self._rows} | busy

    def visible_rows(self) -> list[Row]:
        """Return the rows on screen: the matching ones, and those of the pull shown.

        A repo that was pulled stays until its result is dismissed, also when a
        filter such as "behind only" stops matching it.
        """
        kept = self.matching_rows()
        if self._pulls:
            matching = {row.state.path for row in kept}
            kept = [
                row
                for row in self._rows
                if row.state.path in matching or row.state.path in self._pulls
            ]
        return self.ordered(kept)

    def ordered(self, rows: Sequence[Row]) -> list[Row]:
        """Return the rows in the held order, or else in the selected sort order.

        The default sort has the families that are behind first, and the most
        recently active first within both parts. Its rows are not sorted here:
        :meth:`Board.refresh` already sorted on ``active_at`` and grouped the
        families, and dropping rows leaves both intact.
        """
        order = self._order
        if order is not None:
            end = len(order)
            return group_families(
                sorted(rows, key=lambda row: order.get(row.state.path, end)),
            )
        if self._sort != "recent":
            return sort_rows(rows, self._sort)
        return sorted(rows, key=lambda row: row.state.family not in self._front)

    def hold_order(self, shown: Iterable[str]) -> None:
        """Keep the rows in place until the result of the pull is dismissed.

        A pull changes both what the default sort uses: when the repo was last active
        and whether it is behind. ``shown`` is the row keys on screen, which are first
        in the held order. An order that is held already is left as it is.
        """
        if self._order is not None:
            return
        paths = [Path(key) for key in shown if not key.startswith(FOLD_PREFIX)]
        paths += [row.state.path for row in self.ordered(self._rows)]
        self._order = {path: index for index, path in enumerate(dict.fromkeys(paths))}

    def matching_rows(self) -> list[Row]:
        """Return the rows that match every filter, in the order of the last poll."""
        _, window = _WINDOWS[self._window_index]
        since = None if window is None else self._clock() - window
        return filter_rows(
            self._rows,
            name=self._name_filter,
            dirty_only=self._dirty_only,
            unpushed_only=self._unpushed_only,
            behind_only=self._behind_only,
            prs_only=self._prs_only,
            since=since,
        )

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

        visible = {
            _entry_key(entry): entry
            for entry in cap_worktrees(
                self.visible_rows(),
                expanded=self._expanded,
                limit=self._board.config.worktree_limit,
            )
        }
        moved = self._reorder or set(visible) != set(self._screen_keys)
        if moved:
            self._screen_keys = tuple(visible)
        # In screen order, which decides the tint and the lines between worktrees.
        entries = [visible[key] for key in self._screen_keys]

        narrow = self.size.width < NARROW_BELOW
        look = Look(
            now=self._clock(),
            narrow=narrow,
            colors=self._board.config.origin_colors,
            slots=count_slots(entries),
        )
        raw = table_cells(entries, look, self._pulls)
        layout = fit_columns(
            raw,
            self.size.width - _TABLE_EDGES,
            narrow=narrow,
            held=self.held_layout(moved=moved, narrow=narrow),
        )
        cells = fitted_rows(
            raw,
            entries,
            layout,
            front=self._front,
            tints=self.tints(),
        )
        if moved or self._layout is None or layout.widths != self._layout.widths:
            self.rebuild(table, cells, layout, headings(narrow=narrow))
        else:
            self.write_changed(table, cells)

        self._layout = layout
        self._narrow = narrow
        self._painted = {key: tuple(_paint(cell) for cell in row) for key, row in cells}
        self._reorder = False
        folds = [entry for entry in entries if isinstance(entry, Fold)]
        self.sub_title = self.status_text(
            len(entries) - len(folds),
            sum(fold.hidden for fold in folds),
        )
        self.render_summary()

    def held_layout(self, *, moved: bool, narrow: bool) -> Layout | None:
        """Return the layout whose column widths the next render must not go under.

        None when the rows are laid out afresh: on a key that sorts or filters, and
        when a resize changes which cells are shortened. While a pull or its
        result is shown, the widths are kept through every key as well.
        """
        if narrow != self._narrow or (moved and not self._pulls):
            return None
        return self._layout

    def tints(self) -> tuple[str, str]:
        """Return the backgrounds of even and odd rows in the behind-first block.

        Mixed from the theme's own colors, so the rows stay readable on a light
        theme. A theme that uses the terminal's colors gets no tint: those have no
        RGB value to mix.
        """
        variables = self.theme_variables
        surface = Color.parse(variables["surface"])
        warning = Color.parse(variables["warning"])
        if surface.ansi is not None or warning.ansi is not None:
            return "", ""
        even, odd = (surface.blend(warning, share).hex6 for share in _TINT_SHARES)
        return f"on {even}", f"on {odd}"

    def render_summary(self) -> None:
        """Write the line above the table: ``P``'s question, or the state of the pulls.

        The line is hidden when there is nothing to report, which is the case with
        ``remote`` off.
        """
        try:
            line = self.query_one("#summary", Static)
            box = self.query_one("#summary-box")
        except NoMatches:
            return
        question = self.switch_question()
        text = (
            summary_text(self.summary())
            if question is None
            else Text(question, style="bold")
        )
        box.set_class(question is not None, "asking")
        box.display = bool(text.plain)
        if self._summary_shown != text:
            self._summary_shown = text
            line.update(text)

    def summary(self) -> Summary:
        """Return what the line above the table reports."""
        states = {row.state.path: row.state for row in self._rows}
        labels = {
            path: states[path].label if path in states else path.name
            for path in self._pulls
        }
        shared = Counter(labels.values())
        planned = {
            job.path
            for job in plan_pulls(self.matching_rows())
            if job.path not in self._pulls
        }
        everywhere = {
            job.path for job in plan_pulls(self._rows) if job.path not in self._pulls
        }
        unread = {
            row.state.family
            for row in self._rows
            if row.remote.origin is not None and not row.remote.default_answered
        }
        diverged = sum(row.branch_diverged for row in self._rows)
        diverged += len(
            {row.state.family for row in self._rows if row.default_diverged},
        )
        return Summary(
            diverged=diverged,
            pulls=[
                # Two repos can have the same directory name.
                (label if shared[label] == 1 else str(path), self._pulls[path])
                for path, label in labels.items()
            ],
            ready=len(planned),
            hidden=max(0, len(everywhere) - len(planned)),
            checking=self.checking_origins(),
            unread=len(unread) if self._board.config.remote else 0,
            read=self._board.remote_read_at is not None,
        )

    def checking_origins(self) -> bool:
        """Return True until the rows show the remote read that is in progress."""
        return self._read_unshown or any(
            worker.group == _REMOTE_GROUP and not worker.is_finished
            for worker in cast("Iterable[Worker[object]]", self.workers)
        )

    def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        """Update the line above the table when a remote read starts or ends."""
        worker = cast(
            "Worker[object]",
            event.worker,  # pyright: ignore[reportUnknownMemberType]
        )
        if worker.group == _REMOTE_GROUP:
            self.render_summary()

    def rebuild(
        self,
        table: DataTable[str | Text],
        cells: Sequence[tuple[str, tuple[Text, ...]]],
        layout: Layout,
        labels: Sequence[str],
    ) -> None:
        """Clear and re-add every column and row, keeping the cursor and the scroll.

        Clearing resets both, so both are read first and put back after.
        """
        selected = cursor_key(table)
        offset = table.scroll_offset
        table.clear(columns=True)
        for index, label in enumerate(labels):
            heading = fitted(Text(label), index, layout)
            table.add_column(heading, width=cell_len(heading.plain))
        for key, row in cells:
            table.add_row(*row, key=key)
        restore_cursor(table, selected)
        table.scroll_to(offset.x, offset.y, animate=False)

    def write_changed(
        self,
        table: DataTable[str | Text],
        cells: Sequence[tuple[str, tuple[Text, ...]]],
    ) -> None:
        """Overwrite only the cells whose text or style differs from what was rendered.

        Every cell fits its column already: :func:`fit_columns` gives other widths
        when one does not, and :meth:`render_rows` then rebuilds the table.
        """
        columns = list(table.columns)
        for key, row in cells:
            previous = self._painted.get(key)
            for index, cell in enumerate(row):
                if previous is None or previous[index] != _paint(cell):
                    table.update_cell(key, columns[index], cell)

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

        A repo with another branch checked out needs a second ``P``: the first one
        sets the question that :meth:`switch_question` returns. A repo already on
        its default branch is pulled at once.
        """
        row = self.selected_row()
        if row is None:
            return
        asked = (row.state.path, row.state.branch)
        confirmed = self.switch_question() is not None and self._switch_asked == asked
        self._switch_asked = None
        on_default = (
            not row.state.detached
            and row.state.branch is not None
            and row.state.branch == row.remote.default_branch
        )
        if not (on_default or confirmed or row.state.path in self._pulling):
            self._switch_asked = asked
            self.render_rows()
            return
        if not self.queue_pull(row, move=True):
            self.notify(f"{row.state.name} is already being pulled")
            return

        if len(self._pulls_running) >= PULL_MAX_WORKERS:
            self.notify(
                f"{row.state.name} is queued behind {len(self._pulls_running)} pulls"
            )
        else:
            self.notify(f"pulling {row.state.name}…")
        self.start_pulls()

    def switch_question(self) -> str | None:
        """Return what ``P`` asks before it switches branches, or None.

        The question is dropped when the cursor is on another repo or when a poll
        found another branch checked out, so a second ``P`` never confirms a
        switch other than the one shown.
        """
        if self._switch_asked is None:
            return None
        row = self.selected_row()
        if row is None or self._switch_asked != (row.state.path, row.state.branch):
            self._switch_asked = None
            return None
        state = row.state
        where = "a detached HEAD" if state.detached else state.branch or "its branch"
        target = row.remote.default_branch or "its default branch"
        changes = ""
        if state.dirty:
            plural = "" if state.dirty == 1 else "s"
            changes = f" It has {state.dirty} uncommitted change{plural}."
        return (
            f"Switch {state.label} from {where} to {target} and pull?{changes}"
            " P again to go ahead, escape to cancel"
        )

    def cancel_switch(self) -> bool:
        """Drop the question ``P`` asked, and return whether there was one."""
        asked = self.switch_question() is not None
        self._switch_asked = None
        if asked:
            self.render_rows()
        return asked

    def on_data_table_row_highlighted(self) -> None:
        """Remove the question ``P`` asked when the cursor moves to another repo."""
        if self._switch_asked is not None and self.switch_question() is None:
            self.render_rows()

    def action_pull_behind(self) -> None:
        """Bring the visible repos that are behind their origin up to date.

        :func:`cboard2.pull.plan_pulls` picks the repos and the branches. A repo with
        no finished remote read is left alone, rather than pulling every repo the
        dashboard lists. No branch is checked out, because one keypress covers every
        visible repo.
        """
        jobs = plan_pulls(self.matching_rows())
        if not jobs:
            self.notify("no visible repo is behind its origin")
            return

        queued = [job for job in jobs if self.queue_job(job, move=False)]
        if not queued:
            self.notify("every repo behind its origin is already being pulled")
            return
        self.start_pulls()

    def queue_pull(self, row: Row, *, move: bool) -> bool:
        """Queue a pull of ``row``'s default branch, or return False if it is queued."""
        job = PullJob(
            path=row.state.path,
            family=row.state.family,
            default_branch=row.remote.default_branch,
            update_default=True,
        )
        return self.queue_job(job, move=move)

    def queue_job(self, job: PullJob, *, move: bool) -> bool:
        """Put ``job`` in the pull queue, or return False if its repo is in it already.

        Two git processes in one repo both try to take ``index.lock``, so a path
        stays in ``self._pulling`` from here until :meth:`pulled` clears it.

        ``move`` checks out the default branch. It is stored with each job rather
        than being read at the worker, because ``P`` and ``A`` share the queue and
        ask for different things from the same path.

        The first job after the last pull finished replaces the result on screen.
        """
        if job.path in self._pulling:
            return False
        if not self._pulling:
            self._pulls = {}
        self.hold_order(self._screen_keys)
        self._pulling.add(job.path)
        self._pulls[job.path] = PullStatus("queued")
        self._pull_queue.append((job, move))
        return True

    @work(group="pull")
    async def pull(self, job: PullJob, *, move: bool) -> None:
        """Run the pull in the pool for pulls, and wait for it.

        Not exclusive: pulling two repos one after the other should finish
        both, and a fetch already under way cannot be interrupted anyway.
        """
        await asyncio.get_running_loop().run_in_executor(
            self._pull_pool,
            partial(self.pull_in_thread, job, move=move),
        )

    def pull_in_thread(self, job: PullJob, *, move: bool) -> None:
        """Pull one repo off the UI thread, then hand the outcome back.

        ``finally`` rather than ``except`` alone: :meth:`pulled` is what
        removes the path from ``self._pulling``, so a path that skipped it
        would refuse every later pull for the rest of the session.
        """

        def report(step: str) -> None:
            self.call_from_thread(self.pull_step, job.path, step)

        outcome = Outcome(ok=False, message="pull did not run")
        try:
            if move:
                outcome = pull_default(
                    job.path,
                    default_branch=job.default_branch,
                    runner=self._pull_runner,
                    on_step=report,
                )
            else:
                outcome = run_job(job, runner=self._pull_runner, on_step=report)
        except Exception as exc:  # noqa: BLE001
            outcome = Outcome(ok=False, message=f"pull could not run: {exc}")
        finally:
            self.call_from_thread(self.pulled, job.path, outcome)

    def start_pulls(self) -> None:
        """Start queued pulls up to :data:`PULL_MAX_WORKERS`, and render their status.

        A job waits while another one of its family runs, because both write the same
        refs. The count needs no lock: every caller runs on the UI thread, either as
        a key action or as the callback a finished worker marshals back.
        """
        waiting: deque[tuple[PullJob, bool]] = deque()
        while self._pull_queue and len(self._pulls_running) < PULL_MAX_WORKERS:
            job, move = self._pull_queue.popleft()
            if job.family in self._pulls_running.values():
                waiting.append((job, move))
                continue
            self._pulls_running[job.path] = job.family
            self._pulls[job.path] = PullStatus("running")
            self.pull(job, move=move)
        self._pull_queue.extendleft(reversed(waiting))
        self.render_rows()

    def pull_step(self, path: Path, step: str) -> None:
        """Show the git step ``path`` has reached, in its Remote cell."""
        self._pulls[path] = PullStatus("running", step)
        self.render_rows()

    def pulled(self, path: Path, outcome: Outcome) -> None:
        """Show what the pull did, and poll after a success to show the new state.

        Also starts the next queued pull.
        """
        self._pulling.discard(path)
        self._pulls_running.pop(path, None)
        self._pulls[path] = PullStatus(
            "done" if outcome.ok else "failed",
            outcome.message,
        )
        self.start_pulls()
        if outcome.ok:
            self.poll()

    def action_dismiss_result(self) -> None:
        """Drop the question ``P`` asked, or else the result of the last pull.

        The rows are sorted again when the result is dismissed. A pull that is still
        running stays on screen.
        """
        if self.cancel_switch() or self._pulling or not self._pulls:
            return
        self._pulls = {}
        self._order = None
        self._front = self.behind_families()
        self._reorder = True
        self.render_rows()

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
        """Move to the next sort order.

        While a pull or its result is shown, the new order is kept from here on.
        """
        self._sort = _SORTS[(_SORTS.index(self._sort) + 1) % len(_SORTS)]
        if self._order is not None:
            self._order = None
            self.hold_order(())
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
        if key is None or key.startswith(FOLD_PREFIX):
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
        if key.startswith(FOLD_PREFIX):
            self.toggle_fold(Path(key.removeprefix(FOLD_PREFIX)))
            return
        for row in self._rows:
            if str(row.state.path) == key:
                self.push_screen(DetailScreen(row, self._board, clock=self._clock))
                return
