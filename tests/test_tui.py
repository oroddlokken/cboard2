"""Tests for the dashboard, driven through Textual's pilot."""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from conftest import RecordingRunner, git
from textual.widgets import DataTable, Footer, Header, Static
from textual.worker import WorkerCancelled

from cboard2.board import Board, Row, group_families
from cboard2.config import Config, load_config
from cboard2.gitstate import Poller, RepoState
from cboard2.pull import Outcome, PullJob, plan_pulls
from cboard2.remote import UNKNOWN, MergedPR, PullRequest, RemoteState
from cboard2.rowtext import relative
from cboard2.tablecells import (
    ACTIVE,
    BRANCH,
    COLUMNS,
    COMMIT,
    PR,
    REMOTE,
    REPO,
    REVIEW,
    STATE,
    Fold,
    Look,
    PullStatus,
    Summary,
    _origin_color,
    age,
    fit_columns,
    fold_cells,
    origin_style,
    pr_cell,
    pull_cell,
    remote_cell,
    row_cells,
    state_cell,
    summary_text,
)
from cboard2.tui import (
    ActivityScreen,
    CboardApp,
    DetailScreen,
    NameFilter,
    _paint,
    cap_worktrees,
    cursor_key,
    filter_rows,
    pr_content,
    sort_rows,
    worker_cancelled,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from rich.text import Text
    from textual.content import Content
    from textual.notifications import SeverityLevel
    from textual.pilot import Pilot

NEVER = 100_000.0
"""A poll interval (``refresh_interval``) long enough that only explicit polls run."""


def _config(root: Path, *, dormant: tuple[Path, ...] = ()) -> Config:
    return Config(
        roots=(root,),
        max_depth=4,
        dormant=dormant,
        dormant_interval=4 * 3600.0,
        remote=False,
        remote_interval=300.0,
        origin_colors=True,
        worktrees=True,
        worktree_limit=5,
    )


def _board(root: Path, *, dormant: tuple[Path, ...] = ()) -> Board:
    return Board(_config(root, dormant=dormant))


def _row(
    name: str,
    *,
    dirty: int = 0,
    ahead: int = 0,
    active_at: float = 0.0,
    dormant: bool = False,
    polled_at: float = 0.0,
    remote: RemoteState = UNKNOWN,
    main_git_dir: Path | None = None,
) -> Row:
    state = RepoState(
        path=Path("/tmp") / name,  # noqa: S108 — never touched, only rendered
        name=name,
        dormant=dormant,
        readable=True,
        polled_at=polled_at,
        branch="main",
        unstaged=dirty,
        ahead=ahead,
        main_git_dir=main_git_dir,
    )
    return Row(state=state, moved_at=active_at, remote=remote)


async def _settle(app: CboardApp) -> None:
    """Wait for the poll worker so the table contains real readings.

    A superseded exclusive poll raises out of ``wait_for_complete``; that is
    the dashboard working, not a failure.
    """
    with contextlib.suppress(WorkerCancelled):
        await app.workers.wait_for_complete()  # pyright: ignore[reportUnknownMemberType]


def _table(app: CboardApp) -> DataTable[str | Text]:
    """Return the repo table, typed so its cells are not Unknown."""
    # Pyright needs the cast: without it the cells are Unknown.
    return cast("DataTable[str | Text]", app.query_one(DataTable))  # ty: ignore[redundant-cast]


def _cell(app: CboardApp, row: int, column: int) -> str:
    """Return one table cell's text without the padding that fills its column."""
    return str(_table(app).get_row_at(row)[column]).strip()


def _summary(app: CboardApp) -> str:
    """Return the line above the table, or "" while it is hidden."""
    if not app.query_one("#summary-box").display:
        return ""
    return str(app.query_one("#summary", Static).content)


@pytest.mark.asyncio
async def test_lists_every_repo_with_live_state(
    git_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    (git_repo / "loose.txt").write_text("new\n", encoding="utf-8")
    app = CboardApp(_board(git_repo.parent), refresh_interval=NEVER)

    async with app.run_test() as pilot:
        await _settle(app)
        await pilot.pause()
        table = _table(app)
        cells = [str(cell) for cell in table.get_row_at(0)]

    assert table.row_count == 1
    assert cells[REPO].strip() == git_repo.name
    assert cells[BRANCH].strip() == "main"
    assert cells[STATE].strip() == "?1"
    assert not (tmp_path / "cache" / "cboard2" / "remote.json").exists()


@pytest.mark.asyncio
async def test_dirty_filter_hides_clean_repos(git_repo: Path, tmp_path: Path) -> None:
    clean = tmp_path / "clean"
    clean.mkdir()
    git(clean, "init", "-b", "main", "-q")
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER)

    async with app.run_test() as pilot:
        await _settle(app)
        await pilot.pause()
        assert _table(app).row_count == 2

        (git_repo / "loose.txt").write_text("new\n", encoding="utf-8")
        await pilot.press("r")
        await _settle(app)
        await pilot.press("d")
        await pilot.pause()
        table = _table(app)
        remaining = table.row_count
        names = [_cell(app, 0, REPO)]

    assert remaining == 1
    assert names == [git_repo.name]


@pytest.mark.asyncio
async def test_unpushed_filter_hides_repos_level_with_upstream(
    git_repo: Path,
) -> None:
    app = CboardApp(_board(git_repo.parent), refresh_interval=NEVER)

    async with app.run_test() as pilot:
        await _settle(app)
        await pilot.press("u")
        await pilot.pause()
        rows = _table(app).row_count

    assert rows == 0


@pytest.mark.asyncio
async def test_an_external_commit_reaches_the_activity_feed(git_repo: Path) -> None:
    app = CboardApp(_board(git_repo.parent), refresh_interval=NEVER)

    async with app.run_test() as pilot:
        await _settle(app)
        (git_repo / "tracked.txt").write_text("more\n", encoding="utf-8")
        git(git_repo, "commit", "-qam", "Committed from another terminal")

        await pilot.press("r")
        await _settle(app)
        await pilot.press("a")
        await pilot.pause()

        screen = app.screen
        assert isinstance(screen, ActivityScreen)
        feed = cast("DataTable[str]", screen.query_one(DataTable))
        details = [str(feed.get_row_at(index)[3]) for index in range(feed.row_count)]

    assert "Committed from another terminal" in details


@pytest.mark.asyncio
async def test_a_deleted_repo_is_flagged_until_the_next_rescan(
    git_repo: Path,
    tmp_path: Path,
) -> None:
    keeper = tmp_path / "keeper"
    keeper.mkdir()
    git(keeper, "init", "-b", "main", "-q")
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER)

    async with app.run_test() as pilot:
        await _settle(app)
        shutil.rmtree(git_repo)

        # A plain poll stays inside the rescan interval, so the repo is still
        # in the repo list and renders struck through rather than vanishing.
        app.poll()
        await _settle(app)
        await pilot.pause()
        table = _table(app)
        names = [_cell(app, index, REPO) for index in range(table.row_count)]

    assert f"✗ {git_repo.name}" in names
    assert keeper.name in names


@pytest.mark.asyncio
async def test_a_rescan_drops_a_deleted_repo(
    git_repo: Path,
    tmp_path: Path,
) -> None:
    keeper = tmp_path / "keeper"
    keeper.mkdir()
    git(keeper, "init", "-b", "main", "-q")
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER)

    async with app.run_test() as pilot:
        await _settle(app)
        shutil.rmtree(git_repo)

        await pilot.press("r")
        await _settle(app)
        await pilot.pause()
        table = _table(app)
        names = [_cell(app, index, REPO) for index in range(table.row_count)]

    assert names == [keeper.name]


@pytest.mark.asyncio
async def test_pressing_r_picks_up_a_new_clone(
    git_repo: Path,
    tmp_path: Path,
) -> None:
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER)

    async with app.run_test() as pilot:
        await _settle(app)
        await pilot.pause()
        assert _table(app).row_count == 1

        fresh = tmp_path / "fresh"
        fresh.mkdir()
        git(fresh, "init", "-b", "main", "-q")

        await pilot.press("r")
        await _settle(app)
        await pilot.pause()
        table = _table(app)
        names = {_cell(app, index, REPO) for index in range(table.row_count)}

    assert names == {git_repo.name, "fresh"}


@pytest.mark.asyncio
async def test_shift_r_polls_a_dormant_repo_inside_its_dormant_interval(
    tmp_path: Path,
) -> None:
    runner = RecordingRunner({"status": "# branch.head main\n"})
    old = tmp_path / "old"
    old.mkdir()
    (old / ".git").mkdir()
    board = Board(
        _config(tmp_path, dormant=(old,)),
        poller=Poller(4 * 3600.0, runner=runner),
    )
    app = CboardApp(board, refresh_interval=NEVER)

    async with app.run_test() as pilot:
        await _settle(app)
        runner.calls.clear()

        await pilot.press("r")
        await _settle(app)
        assert runner.paths_for("status") == []

        await pilot.press("R")
        await _settle(app)

    assert runner.paths_for("status") == [old]


def test_detail_screen_reports_files_branches_and_movements(git_repo: Path) -> None:
    (git_repo / "loose.txt").write_text("new\n", encoding="utf-8")
    board = _board(git_repo.parent)
    screen = DetailScreen(board.refresh()[0], board)
    now = time.time()

    assert "loose.txt" in screen.files_content().plain
    assert "main" in screen.branches_content(now).plain
    assert "Add tracked file" in screen.branches_content(now).plain
    assert "commit" in screen.entries_content(now).plain


def test_detail_screen_says_so_when_the_tree_is_clean(git_repo: Path) -> None:
    board = _board(git_repo.parent)
    screen = DetailScreen(board.refresh()[0], board)

    assert "clean" in screen.files_content().plain


@pytest.mark.asyncio
async def test_the_cursor_stays_on_its_repo_across_a_poll(
    git_repo: Path,
    tmp_path: Path,
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-b", "main", "-q")
    (other / "seed.txt").write_text("one\n", encoding="utf-8")
    git(other, "add", "seed.txt")
    git(other, "commit", "-qm", "Seed the other repo")
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER)

    async with app.run_test() as pilot:
        await _settle(app)
        await pilot.pause()
        table = _table(app)
        table.move_cursor(row=1)
        selected = cursor_key(table)

        (git_repo / "loose.txt").write_text("new\n", encoding="utf-8")
        await pilot.press("r")
        await _settle(app)
        await pilot.pause()
        after = cursor_key(_table(app))

    assert selected is not None
    assert after == selected


@pytest.mark.asyncio
async def test_an_unchanged_poll_does_not_repaint(git_repo: Path) -> None:
    app = CboardApp(
        _board(git_repo.parent),
        refresh_interval=NEVER,
        clock=lambda: 1_800_000_000.0,
    )

    async with app.run_test() as pilot:
        await _settle(app)
        await pilot.pause()
        # A rebuild clears the table and mints fresh RowKey objects, so the
        # identity of the existing key is what proves nothing was redrawn.
        before = list(_table(app).rows)

        app.render_rows()

        assert next(iter(_table(app).rows)) is before[0]

        (git_repo / "loose.txt").write_text("new\n", encoding="utf-8")
        await pilot.press("r")
        await _settle(app)

        assert next(iter(_table(app).rows)) is not before[0]

        app.action_cycle_window()

    assert app.sub_title.endswith("active <1h")


@pytest.mark.asyncio
async def test_filtering_out_the_selected_repo_does_not_raise(
    git_repo: Path,
    tmp_path: Path,
) -> None:
    clean = tmp_path / "clean"
    clean.mkdir()
    git(clean, "init", "-b", "main", "-q")
    (git_repo / "loose.txt").write_text("new\n", encoding="utf-8")
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER)

    async with app.run_test() as pilot:
        await _settle(app)
        await pilot.pause()
        table = _table(app)
        table.move_cursor(row=table.get_row_index(str(clean)))

        await pilot.press("d")
        await pilot.pause()
        remaining = _table(app).row_count
        landed = cursor_key(_table(app))

    assert remaining == 1
    assert landed == str(git_repo)


def _keys(app: CboardApp) -> list[str | None]:
    """Return the row keys in the order the table is showing them."""
    return [key.value for key in _table(app).rows]


@pytest.mark.asyncio
async def test_an_active_at_change_does_not_move_the_row(tmp_path: Path) -> None:
    app = CboardApp(
        _board(tmp_path),
        refresh_interval=NEVER,
        clock=lambda: 1_800_000_000.0,
    )
    beta = str(Path("/tmp/beta"))  # noqa: S108 — never touched, only keyed on
    alpha = str(Path("/tmp/alpha"))  # noqa: S108

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows([_row("beta", active_at=100.0), _row("alpha", active_at=50.0)])
        await pilot.pause()
        assert _keys(app) == [beta, alpha]

        # alpha is now the most recent, so a rebuild would put it first.
        app.apply_rows(
            [_row("alpha", active_at=1_799_999_940.0), _row("beta", active_at=100.0)],
        )
        await pilot.pause()
        order = _keys(app)
        alpha_active = _cell(app, 1, ACTIVE)

    assert order == [beta, alpha]
    assert alpha_active == "1m"


@pytest.mark.asyncio
async def test_a_commit_updates_the_head_cell_in_place(
    git_repo: Path,
    tmp_path: Path,
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-b", "main", "-q")
    (other / "seed.txt").write_text("one\n", encoding="utf-8")
    git(other, "add", "seed.txt")
    git(other, "commit", "-qm", "Seed the other repo")
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER)

    async with app.run_test() as pilot:
        await _settle(app)
        await pilot.pause()
        order = _keys(app)

        (git_repo / "tracked.txt").write_text("two\n", encoding="utf-8")
        git(git_repo, "commit", "-qam", "Committed while the dashboard was open")
        app.poll()
        await _settle(app)
        await pilot.pause()

        table = _table(app)
        heads = {
            _cell(app, index, REPO): _cell(app, index, COMMIT)
            for index in range(table.row_count)
        }
        after = _keys(app)

    assert after == order
    assert "Committed while" in heads[git_repo.name]
    assert "Seed the other repo" in heads["other"]


@pytest.mark.asyncio
async def test_a_poll_leaves_the_scroll_offset_alone(tmp_path: Path) -> None:
    app = CboardApp(
        _board(tmp_path),
        refresh_interval=NEVER,
        clock=lambda: 1_800_000_000.0,
    )
    rows = [_row(f"repo{index:02d}", active_at=1000.0 - index) for index in range(40)]

    async with app.run_test(size=(120, 12)) as pilot:
        await _settle(app)
        app.apply_rows(rows)
        await pilot.pause()
        table = _table(app)
        table.scroll_to(y=8, animate=False)
        await pilot.pause()
        offset = table.scroll_offset

        app.apply_rows(
            [*rows[:5], _row("repo05", dirty=3, active_at=9000.0), *rows[6:]]
        )
        await pilot.pause()
        after = _table(app).scroll_offset

    assert offset.y > 0
    assert after == offset


@pytest.mark.asyncio
async def test_a_repo_joining_the_visible_set_reorders(tmp_path: Path) -> None:
    app = CboardApp(
        _board(tmp_path),
        refresh_interval=NEVER,
        clock=lambda: 1_800_000_000.0,
    )
    rows = [_row("beta", active_at=100.0), _row("alpha", active_at=50.0)]

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows(rows)
        await pilot.pause()
        assert _keys(app) == [str(Path("/tmp/beta")), str(Path("/tmp/alpha"))]  # noqa: S108

        # Board passes rows newest first, so gamma is the first row.
        app.apply_rows([_row("gamma", active_at=500.0), *rows])
        await pilot.pause()
        joined = _keys(app)

    assert joined[0] == str(Path("/tmp/gamma"))  # noqa: S108


@pytest.mark.asyncio
async def test_pressing_s_reorders_the_rows(tmp_path: Path) -> None:
    app = CboardApp(
        _board(tmp_path),
        refresh_interval=NEVER,
        clock=lambda: 1_800_000_000.0,
    )

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows([_row("beta", active_at=100.0), _row("alpha", active_at=50.0)])
        await pilot.pause()

        await pilot.press("s")
        await pilot.pause()
        sorted_by_name = _keys(app)

    assert app.sub_title.endswith("sort: name")
    assert sorted_by_name == [str(Path("/tmp/alpha")), str(Path("/tmp/beta"))]  # noqa: S108


class RecordingApp(CboardApp):
    """The dashboard, with a copy of each notification kept in ``told``.

    Toasts do not mount under ``run_test()``, so overriding ``notify`` is the
    only way to see what the dashboard told the user.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.told: list[str] = []

    def notify(
        self,
        message: str,
        *,
        title: str = "",
        severity: SeverityLevel = "information",
        timeout: float | None = None,
        markup: bool = True,
    ) -> None:
        """Record the message, then notify as the dashboard does."""
        self.told.append(message)
        super().notify(
            message,
            title=title,
            severity=severity,
            timeout=timeout,
            markup=markup,
        )


@pytest.mark.asyncio
async def test_pressing_shift_d_writes_the_repo_into_the_config(
    git_repo: Path,
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        "# keep me\nmax_depth = 1\ndormant = []\n",
        encoding="utf-8",
    )
    app = RecordingApp(
        _board(git_repo.parent),
        refresh_interval=NEVER,
        config_file=config_file,
    )

    async with app.run_test() as pilot:
        await _settle(app)
        await pilot.pause()
        _table(app).move_cursor(row=0)

        await pilot.press("D")
        await _settle(app)
        await pilot.pause()
        written = config_file.read_text(encoding="utf-8")
        told = list(app.told)
        rows = _table(app).row_count

    assert "# keep me" in written
    assert str(git_repo) in written or git_repo.name in written
    assert load_config(config_file).dormant == (git_repo,)
    assert app._board.config.dormant == (git_repo,)  # noqa: SLF001
    assert rows == 1
    assert any("dormant" in line for line in told)


@pytest.mark.asyncio
async def test_shift_d_reports_a_dormant_key_it_cannot_edit(
    git_repo: Path,
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "config.toml"
    original = 'dormant = "/one"\n'
    config_file.write_text(original, encoding="utf-8")
    app = RecordingApp(
        _board(git_repo.parent),
        refresh_interval=NEVER,
        config_file=config_file,
    )

    async with app.run_test() as pilot:
        await _settle(app)
        await pilot.pause()
        _table(app).move_cursor(row=0)

        await pilot.press("D")
        await _settle(app)
        await pilot.pause()
        told = list(app.told)
        running = app.is_running

    assert any("could not write" in line for line in told)
    assert running
    assert config_file.read_text(encoding="utf-8") == original
    assert app._board.config.dormant == ()  # noqa: SLF001


@pytest.mark.asyncio
async def test_pressing_shift_d_twice_wakes_the_repo(
    git_repo: Path,
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "config.toml"
    original = "max_depth = 1\ndormant = []\n"
    config_file.write_text(original, encoding="utf-8")
    app = CboardApp(
        _board(git_repo.parent),
        refresh_interval=NEVER,
        config_file=config_file,
    )

    async with app.run_test() as pilot:
        await _settle(app)
        await pilot.pause()
        _table(app).move_cursor(row=0)

        await pilot.press("D")
        await _settle(app)
        await pilot.press("D")
        await _settle(app)
        await pilot.pause()

    assert config_file.read_text(encoding="utf-8") == original
    assert load_config(config_file).dormant == ()


@pytest.mark.asyncio
async def test_a_repo_toggled_dormant_is_skipped_by_the_next_poll(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "shelf"
    repo.mkdir()
    (repo / ".git").mkdir()
    runner = RecordingRunner({"status": "# branch.head main\n"})
    board = Board(_config(tmp_path), poller=Poller(4 * 3600.0, runner=runner))
    config_file = tmp_path / "config.toml"
    app = CboardApp(board, refresh_interval=NEVER, config_file=config_file)

    async with app.run_test() as pilot:
        await _settle(app)
        await pilot.pause()
        _table(app).move_cursor(row=0)
        runner.calls.clear()

        await pilot.press("D")
        await _settle(app)
        await pilot.pause()
        polled = runner.paths_for("status")
        rows = _table(app).row_count

    assert load_config(config_file).dormant == (repo,)
    assert polled == []
    assert rows == 1


@pytest.mark.asyncio
async def test_the_toggle_does_not_reorder_the_rows(
    git_repo: Path,
    tmp_path: Path,
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-b", "main", "-q")
    config_file = tmp_path / "config.toml"
    app = CboardApp(
        _board(tmp_path),
        refresh_interval=NEVER,
        config_file=config_file,
    )

    async with app.run_test() as pilot:
        await _settle(app)
        await pilot.pause()
        order = _keys(app)
        _table(app).move_cursor(row=1)

        await pilot.press("D")
        await _settle(app)
        await pilot.pause()
        after = _keys(app)

    assert after == order
    assert set(after) == {str(git_repo), str(other)}


@pytest.mark.asyncio
async def test_an_unwritable_config_notifies_instead_of_raising(
    git_repo: Path,
    tmp_path: Path,
) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory\n", encoding="utf-8")
    app = RecordingApp(
        _board(git_repo.parent),
        refresh_interval=NEVER,
        config_file=blocker / "config.toml",
    )

    async with app.run_test() as pilot:
        await _settle(app)
        await pilot.pause()
        _table(app).move_cursor(row=0)

        await pilot.press("D")
        await _settle(app)
        await pilot.pause()
        told = list(app.told)

    assert any("could not write" in line for line in told)
    assert app._board.config.dormant == ()  # noqa: SLF001


def test_dirty_filter_keeps_only_dirty_rows() -> None:
    rows = [_row("clean"), _row("messy", dirty=3)]

    assert [row.state.name for row in filter_rows(rows, dirty_only=True)] == ["messy"]


def test_unpushed_filter_keeps_only_rows_ahead() -> None:
    rows = [_row("level"), _row("ahead", ahead=2)]

    assert [row.state.name for row in filter_rows(rows, unpushed_only=True)] == [
        "ahead"
    ]


def test_since_filter_drops_older_rows() -> None:
    rows = [_row("old", active_at=100.0), _row("new", active_at=500.0)]

    assert [row.state.name for row in filter_rows(rows, since=200.0)] == ["new"]


def test_sorts_by_recent_name_and_dirty() -> None:
    rows = [
        _row("beta", active_at=100.0, dirty=5),
        _row("alpha", active_at=500.0, dirty=1),
    ]

    assert [row.state.name for row in sort_rows(rows, "recent")] == ["alpha", "beta"]
    assert [row.state.name for row in sort_rows(rows, "name")] == ["alpha", "beta"]
    assert [row.state.name for row in sort_rows(rows, "dirty")] == ["beta", "alpha"]


def test_dormant_row_shows_the_age_of_its_reading() -> None:
    look = Look(now=100_000.0)
    dormant = _row("old", active_at=99_940.0, dormant=True, polled_at=92_800.0)
    live = _row("live", active_at=99_940.0, polled_at=100_000.0)

    assert state_cell(dormant, look).plain == "read 2h"
    assert state_cell(live, look).plain == ""
    assert str(row_cells(dormant, look)[ACTIVE].style) == "dim"
    assert str(row_cells(live, look)[ACTIVE].style) == "bold"


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(0.0, "just now"), (42.0, "42s ago"), (300.0, "5m ago"), (172800.0, "2d ago")],
)
def test_relative_renders_an_age(seconds: float, expected: str) -> None:
    assert relative(seconds) == expected


def _record_notes(
    app: CboardApp,
    notes: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def note(message: object, **_kwargs: object) -> None:
        notes.append(str(message))

    monkeypatch.setattr(app, "notify", note)


def _record_both(
    app: CboardApp,
    notes: list[str],
    severities: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def note(message: object, **kwargs: object) -> None:
        notes.append(str(message))
        severities.append(str(kwargs.get("severity", "information")))

    monkeypatch.setattr(app, "notify", note)


def _styles(content: Content) -> list[tuple[str, str]]:
    """Return each styled run as its text and its style, in document order."""
    return [
        (content.plain[span.start : span.end], str(span.style))
        for span in content.spans
    ]


def _pr(number: int, *, draft: bool = False) -> PullRequest:
    return PullRequest(
        number=number,
        title=f"Change {number}",
        url=f"https://github.com/acme/repo/pull/{number}",
        draft=draft,
        updated_at=1_799_999_940.0,
    )


BEHIND = RemoteState(
    origin="https://github.com/acme/repo.git",
    slug="acme/repo",
    default_branch="main",
    default_sha="f" * 40,
    behind_default=True,
    default_answered=True,
    prs_answered=True,
)
CURRENT = RemoteState(
    origin="https://github.com/acme/repo.git",
    slug="acme/repo",
    default_branch="main",
    default_sha="f" * 40,
    default_answered=True,
    prs_answered=True,
)
BEHIND_BRANCH = RemoteState(
    origin="https://github.com/acme/repo.git",
    slug="acme/repo",
    default_branch="main",
    default_sha="f" * 40,
    default_answered=True,
    prs_answered=True,
    branch="fix",
    branch_remote="fix",
    branch_sha="e" * 40,
    branch_answered=True,
    behind_branch=True,
)


def _remote(row: Row, *, first: bool = True, narrow: bool = False) -> str:
    return remote_cell(row, Look(now=0.0, narrow=narrow), first=first).plain


def test_remote_column_separates_behind_current_and_unknown() -> None:
    assert _remote(_row("a", remote=BEHIND)) == "behind main"
    assert _remote(_row("b", remote=CURRENT)) == ""
    assert _remote(_row("c")) == "?"
    assert _remote(_row("a", remote=BEHIND), narrow=True) == "↓ main"


MERGED_BRANCH = replace(
    BEHIND_BRANCH,
    branch_merged_pr=MergedPR(
        number=12,
        title="Fix the thing",
        url="https://github.com/acme/repo/pull/12",
        merged_at=1_799_999_940.0,
    ),
)


def test_remote_column_reports_a_merged_pr_ahead_of_both_behind_markers() -> None:
    behind_too = replace(MERGED_BRANCH, behind_default=True)
    merged = remote_cell(_row("c", remote=MERGED_BRANCH), Look(now=0.0), first=True)

    assert merged.plain == "PR #12 merged"
    assert str(merged.style) == "green"
    assert _remote(_row("b", remote=behind_too)) == "PR #12 merged"


def test_remote_column_names_the_branch_ahead_of_the_default() -> None:
    both = replace(BEHIND_BRANCH, behind_default=True)

    assert _remote(_row("a", remote=BEHIND_BRANCH)) == "behind origin/fix"
    assert _remote(_row("b", remote=both)) == "behind origin/fix"


def test_remote_column_leaves_out_a_branch_name_the_branch_column_has() -> None:
    row = _row("a", remote=BEHIND_BRANCH)
    on_fix = replace(row, state=replace(row.state, branch="fix"))

    assert _remote(on_fix) == "behind origin"


def test_origin_style_groups_repos_by_host_and_owner() -> None:
    ssh = _row("a", remote=replace(UNKNOWN, origin="git@github.com:ove/one.git"))
    https = _row("b", remote=replace(UNKNOWN, origin="https://github.com/ove/two"))
    other = _row("c", remote=replace(UNKNOWN, origin="https://gitlab.com/ove/x.git"))

    assert origin_style(ssh) == origin_style(https) != ""
    assert origin_style(other) != origin_style(ssh)
    assert origin_style(_row("d")) == ""


def test_the_origin_color_is_hashed_once_per_host_and_owner() -> None:
    _origin_color.cache_clear()
    ssh = _row("a", remote=replace(UNKNOWN, origin="git@github.com:ove/one.git"))
    https = _row("b", remote=replace(UNKNOWN, origin="https://github.com/ove/two"))

    color = origin_style(ssh)

    assert origin_style(https) == color
    assert origin_style(ssh) == color
    assert _origin_color.cache_info().misses == 1


def _on_disk(row: Row, path: Path) -> Row:
    return replace(row, state=replace(row.state, path=path))


def _bar(row: Row, *, colors: bool = True) -> tuple[str, str]:
    """Return the first character of the name cell and its color."""
    cell = row_cells(row, Look(now=0.0, colors=colors))[REPO]
    styles = [str(span.style) for span in cell.spans if span.start == 0]
    return cell.plain[0], "".join(styles)


def test_the_bar_beside_a_repo_name_has_the_origin_color(tmp_path: Path) -> None:
    row = _row("a", remote=replace(UNKNOWN, origin="git@github.com:ove/one.git"))
    gone = row_cells(_on_disk(row, tmp_path / "deleted"), Look(now=0.0))[REPO]

    assert _bar(_on_disk(row, tmp_path)) == ("▎", origin_style(row))
    assert gone.plain == "✗ a"
    assert str(gone.style) == "strike dim"


def test_origin_colors_off_leaves_out_the_bar(tmp_path: Path) -> None:
    row = _row("a", remote=replace(UNKNOWN, origin="git@github.com:ove/one.git"))

    assert _bar(_on_disk(row, tmp_path), colors=False) == (" ", "")


def test_a_repo_that_gains_an_origin_repaints_its_name(tmp_path: Path) -> None:
    plain = _on_disk(_row("a"), tmp_path)
    read = replace(plain, remote=replace(UNKNOWN, origin="git@github.com:ove/one.git"))
    moved = replace(plain, remote=replace(UNKNOWN, origin="git@gitlab.com:x/one.git"))
    paints = {
        _paint(row_cells(row, Look(now=0.0))[REPO]) for row in (plain, read, moved)
    }

    assert len(paints) == 3


def _prs(row: Row) -> str:
    return pr_cell(row, first=True).plain


def test_pr_column_counts_drafts_apart() -> None:
    two = RemoteState(prs_answered=True, prs=(_pr(9, draft=True), _pr(7)))
    plain = RemoteState(prs_answered=True, prs=(_pr(7),))

    assert _prs(_row("a", remote=two)) == "2   1 draft"
    assert _prs(_row("c", remote=plain)) == "1"
    assert _prs(_row("d", remote=RemoteState(prs_answered=True))) == ""
    assert _prs(_row("e")) == "?"


def _column_width(app: CboardApp, column: int) -> int:
    return list(_table(app).columns.values())[column].width


@pytest.mark.asyncio
async def test_a_remote_read_widens_the_pr_column(tmp_path: Path) -> None:
    """The table opens before the read, so the PR cell arrives wider than its column."""
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER)
    drafted = RemoteState(prs_answered=True, prs=(_pr(7, draft=True),))

    async with app.run_test(size=(160, 24)) as pilot:
        await _settle(app)
        app.apply_rows([_row("alpha", active_at=100.0)])
        await pilot.pause()
        unread = _column_width(app, PR)

        app.apply_rows([_row("alpha", active_at=100.0, remote=drafted)])
        await pilot.pause()
        read = _column_width(app, PR)
        cell = _cell(app, 0, PR)

    assert cell == "1   1 draft"
    assert unread < len(cell) < read


@pytest.mark.asyncio
async def test_a_shorter_cell_leaves_the_columns_where_they_are(tmp_path: Path) -> None:
    """A poll that shortens a value must not move the columns to its right."""
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER)
    drafted = RemoteState(prs_answered=True, prs=(_pr(7, draft=True),))

    async with app.run_test(size=(160, 24)) as pilot:
        await _settle(app)
        app.apply_rows([_row("alpha", active_at=100.0, remote=drafted)])
        await pilot.pause()
        wide = [_column_width(app, index) for index in range(len(COLUMNS))]

        app.apply_rows([_row("alpha", active_at=100.0)])
        await pilot.pause()
        after = [_column_width(app, index) for index in range(len(COLUMNS))]

    assert after == wide


def test_behind_filter_keeps_only_repos_missing_the_origin_tip() -> None:
    rows = [
        _row("stale", remote=BEHIND),
        _row("branch", remote=BEHIND_BRANCH),
        _row("fresh", remote=CURRENT),
        _row("mute"),
    ]

    kept = filter_rows(rows, behind_only=True)

    assert [row.state.name for row in kept] == ["stale", "branch"]


def test_prs_filter_keeps_only_repos_with_an_open_pr() -> None:
    with_pr = RemoteState(prs_answered=True, prs=(_pr(3),))
    rows = [
        _row("mine", remote=with_pr),
        _row("none", remote=RemoteState(prs_answered=True)),
        _row("mute"),
    ]

    kept = filter_rows(rows, prs_only=True)

    assert [row.state.name for row in kept] == ["mine"]


@pytest.mark.asyncio
async def test_pressing_b_and_p_narrow_the_table(tmp_path: Path) -> None:
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)
    with_pr = RemoteState(prs_answered=True, prs=(_pr(3),))

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows(
            [
                _row("stale", remote=BEHIND),
                _row("mine", remote=with_pr),
                _row("quiet", remote=CURRENT),
            ],
        )
        await pilot.pause()
        assert len(_keys(app)) == 3

        await pilot.press("b")
        assert _keys(app) == [str(Path("/tmp/stale"))]  # noqa: S108

        await pilot.press("b")
        await pilot.press("p")
        assert _keys(app) == [str(Path("/tmp/mine"))]  # noqa: S108


def test_the_detail_screen_lists_open_prs_and_the_remote_state(
    tmp_path: Path,
) -> None:
    state = RemoteState(
        origin="https://github.com/acme/repo.git",
        slug="acme/repo",
        default_branch="main",
        default_sha="f" * 40,
        behind_default=True,
        default_answered=True,
        prs=(_pr(9, draft=True), _pr(7)),
        prs_answered=True,
    )
    screen = DetailScreen(
        _row("repo", remote=state),
        _board(tmp_path),
        clock=lambda: 0.0,
    )

    remote = screen.remote_content().plain
    prs = screen.prs_content(0.0).plain

    assert "acme/repo" in remote
    assert "main is behind origin/main" in remote
    assert "#9" in prs
    assert "draft" in prs
    assert "#7" in prs
    assert "/pull/7" in prs


def test_the_detail_screen_reports_the_branch_and_the_default_branch(
    tmp_path: Path,
) -> None:
    screen = DetailScreen(
        _row("repo", remote=BEHIND_BRANCH),
        _board(tmp_path),
        clock=lambda: 0.0,
    )

    remote = screen.remote_content().plain

    assert "this branch is behind origin/fix" in remote
    assert f"origin tip {'e' * 40}" in remote
    assert "main is current" in remote


def test_the_detail_screen_labels_a_repo_off_github_by_its_origin(
    tmp_path: Path,
) -> None:
    state = RemoteState(
        origin="git@git.example.com:acme/repo.git",
        default_branch="trunk",
        default_sha="f" * 40,
        default_answered=True,
        prs_answered=True,
    )
    screen = DetailScreen(
        _row("repo", remote=state), _board(tmp_path), clock=lambda: 0.0
    )

    assert "git@git.example.com:acme/repo.git" in screen.remote_content().plain
    assert "trunk is current" in screen.remote_content().plain
    assert screen.prs_content(0.0).plain == "none open"


def test_the_detail_screen_says_so_when_there_is_no_origin(tmp_path: Path) -> None:
    screen = DetailScreen(_row("repo"), _board(tmp_path), clock=lambda: 0.0)

    assert screen.remote_content().plain == "no origin"


def test_a_pr_heading_has_a_link_and_the_url_stays_plain() -> None:
    pr = PullRequest(
        number=24,
        title="chore: bump alz-addon-resources",
        url="https://github.com/acme/repo/pull/24",
        draft=False,
        updated_at=0.0,
    )

    content = pr_content(pr, 90.0)

    assert content.plain.splitlines() == [
        "#24  chore: bump alz-addon-resources",
        "1m ago  https://github.com/acme/repo/pull/24",
    ]
    assert _styles(content) == [
        (
            "#24  chore: bump alz-addon-resources",
            "link='https://github.com/acme/repo/pull/24'",
        ),
        ("1m ago  https://github.com/acme/repo/pull/24", "dim"),
    ]


def test_a_draft_marker_is_outside_the_link() -> None:
    pr = PullRequest(
        number=9,
        title="Parked",
        url="https://github.com/acme/repo/pull/9",
        draft=True,
        updated_at=None,
    )

    content = pr_content(pr, 0.0)

    assert content.plain.splitlines()[0] == "#9  Parked  draft"
    assert _styles(content)[:2] == [
        ("#9  Parked", "link='https://github.com/acme/repo/pull/9'"),
        ("  draft", "magenta"),
    ]


def test_a_title_containing_markup_renders_literally() -> None:
    pr = PullRequest(
        number=3,
        title="Fix [WIP] handling of [a][b]",
        url="https://github.com/acme/repo/pull/3",
        draft=False,
        updated_at=None,
    )

    assert "Fix [WIP] handling of [a][b]" in pr_content(pr, 0.0).plain


def test_a_pr_with_no_url_is_not_linked() -> None:
    pr = PullRequest(number=5, title="No url", url="", draft=False, updated_at=None)

    assert _styles(pr_content(pr, 0.0))[0][1] != "link"
    assert not any("link" in style for _, style in _styles(pr_content(pr, 0.0)))


@pytest.mark.parametrize(
    "title",
    ["A change", "Hybrid søk", "Fix [WIP] parsing", "Don't break", "a=b:c"],
)
def test_a_pr_line_parses_through_textuals_markup(title: str) -> None:
    """A title is shown as typed, whatever characters it contains.

    The link value is quoted because Textual crashed on the colon in ``https:``
    without quotes. This test does not run that parser.
    """
    pr = PullRequest(
        number=7,
        title=title,
        url="https://github.com/acme/repo/pull/7",
        draft=True,
        updated_at=0.0,
    )

    content = pr_content(pr, 0.0)

    assert title in content.plain
    assert "#7" in content.plain
    assert "draft" in content.plain


def test_a_url_containing_a_quote_is_not_linked() -> None:
    pr = PullRequest(
        number=5,
        title="Odd url",
        url="https://example.invalid/it's",
        draft=False,
        updated_at=None,
    )

    assert _styles(pr_content(pr, 0.0))[0][1] != "link"
    assert not any("link" in style for _, style in _styles(pr_content(pr, 0.0)))


@pytest.mark.asyncio
async def test_the_table_fills_the_space_between_header_and_footer(
    tmp_path: Path,
) -> None:
    """A short repo list must not strand the table's scrollbar mid-screen."""
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test(size=(120, 30)) as pilot:
        await _settle(app)
        app.apply_rows([_row("one"), _row("two")])
        await pilot.pause()

        table = _table(app)
        header = app.query_one(Header)
        footer = app.query_one(Footer)
        expected = app.screen.size.height - header.size.height - footer.size.height

        assert table.row_count == 2
        assert table.size.height == expected
        assert table.region.bottom == app.screen.size.height - footer.size.height


@pytest.mark.asyncio
async def test_pressing_shift_p_pulls_the_selected_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[tuple[Path, str | None]] = []

    def fake_pull(
        root: Path,
        *,
        default_branch: str | None = None,
        **_kwargs: object,
    ) -> Outcome:
        asked.append((root, default_branch))
        return Outcome(ok=True, message="pulled 3 commits", branch="main")

    monkeypatch.setattr("cboard2.tui.pull_default", fake_pull)
    notes: list[str] = []
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows([_row("stale", remote=BEHIND)])
        await pilot.pause()
        _record_notes(app, notes, monkeypatch)

        await pilot.press("P")
        await _settle(app)
        await pilot.pause()

        summary = _summary(app)

    assert asked == [(Path("/tmp/stale"), "main")]  # noqa: S108
    assert notes == ["pulling stale…"]
    assert summary == "stale: pulled 3 commits · esc dismisses"


@pytest.mark.asyncio
async def test_a_second_shift_p_does_not_start_a_second_pull(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two git processes in one repo fight over index.lock."""
    started = threading.Event()
    release = threading.Event()
    runs: list[Path] = []

    def blocking_pull(
        root: Path,
        *,
        default_branch: str | None = None,
        **_kwargs: object,
    ) -> Outcome:
        assert default_branch == "main"
        runs.append(root)
        started.set()
        release.wait(timeout=5.0)
        return Outcome(ok=True, message="already up to date", branch="main")

    monkeypatch.setattr("cboard2.tui.pull_default", blocking_pull)
    notes: list[str] = []
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows([_row("stale", remote=BEHIND)])
        await pilot.pause()
        _record_notes(app, notes, monkeypatch)

        await pilot.press("P")
        assert started.wait(timeout=5.0)
        await pilot.press("P")
        await pilot.pause()
        second = list(notes)
        release.set()
        await _settle(app)

    assert len(runs) == 1
    assert "stale is already being pulled" in second


@pytest.mark.asyncio
async def test_a_failed_pull_shows_its_reason_above_the_table(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing_pull(_root: Path, **_kwargs: object) -> Outcome:
        return Outcome(
            ok=False,
            message="fetch failed: fatal: could not read from remote",
        )

    monkeypatch.setattr("cboard2.tui.pull_default", failing_pull)
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows([_row("stale", remote=BEHIND)])
        await pilot.press("P")
        await _settle(app)
        await pilot.pause()
        summary = _summary(app)
        cell = _cell(app, 0, REMOTE)

    assert summary.splitlines() == [
        "1 failed · esc dismisses",
        "✗ stale: fetch failed: fatal: could not read from remote",
    ]
    assert cell == "✗ failed"


@pytest.mark.asyncio
async def test_shift_p_on_an_empty_table_does_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs: list[Path] = []

    def recording_pull(root: Path, **_kwargs: object) -> Outcome:
        runs.append(root)
        return Outcome(ok=True, message="already up to date", branch="main")

    monkeypatch.setattr("cboard2.tui.pull_default", recording_pull)
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        await pilot.press("P")
        await pilot.pause()

    assert runs == []


@pytest.mark.asyncio
async def test_shift_a_pulls_every_visible_repo_that_is_behind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A repo already at the origin tip is left alone, and so is an unread one."""
    runs: list[Path] = []

    def recording_pull(job: PullJob, **_kwargs: object) -> Outcome:
        runs.append(job.path)
        return Outcome(ok=True, message="already up to date", branch="main")

    monkeypatch.setattr("cboard2.tui.run_job", recording_pull)
    notes: list[str] = []
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows(
            [
                _row("one", remote=BEHIND),
                _row("two", remote=BEHIND),
                _row("fresh", remote=CURRENT),
                _row("unread"),
            ]
        )
        await pilot.pause()
        _record_notes(app, notes, monkeypatch)

        await pilot.press("A")
        await _settle(app)
        await pilot.pause()

    assert sorted(path.name for path in runs) == ["one", "two"]
    assert notes == []


@pytest.mark.asyncio
async def test_shift_a_runs_the_planned_jobs_and_checks_nothing_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A repo behind only on its checked-out branch is pulled as well."""
    jobs: list[PullJob] = []

    def recording_job(job: PullJob, **_kwargs: object) -> Outcome:
        jobs.append(job)
        return Outcome(ok=True, message="already up to date", branch="main")

    def unwanted_pull(_root: Path, **_kwargs: object) -> Outcome:
        pytest.fail("A must not check out the default branch")

    monkeypatch.setattr("cboard2.tui.run_job", recording_job)
    monkeypatch.setattr("cboard2.tui.pull_default", unwanted_pull)
    rows = [_row("one", remote=BEHIND), _row("two", remote=BEHIND_BRANCH)]
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows(rows)
        await pilot.press("A")
        await _settle(app)
        await pilot.pause()

    assert sorted(jobs, key=lambda job: job.path) == plan_pulls(rows)


@pytest.mark.asyncio
async def test_shift_p_still_checks_out_the_default_branch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One row under the cursor is a repo the user named, so the checkout moves."""
    moves: list[bool] = []

    def recording_pull(root: Path, *, move: bool = True, **_kwargs: object) -> Outcome:
        assert root is not None
        moves.append(move)
        return Outcome(ok=True, message="pulled 1 commit", branch="main")

    monkeypatch.setattr("cboard2.tui.pull_default", recording_pull)
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows([_row("one", remote=BEHIND)])
        await pilot.pause()

        await pilot.press("P")
        await _settle(app)
        await pilot.pause()

    assert moves == [True]


@pytest.mark.asyncio
async def test_shift_a_pulls_nothing_when_no_repo_is_behind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The remote read is what says a pull is worth making."""
    runs: list[Path] = []

    def recording_pull(job: PullJob, **_kwargs: object) -> Outcome:
        runs.append(job.path)
        return Outcome(ok=True, message="already up to date", branch="main")

    monkeypatch.setattr("cboard2.tui.run_job", recording_pull)
    notes: list[str] = []
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows([_row("fresh", remote=CURRENT), _row("unread")])
        await pilot.pause()
        _record_notes(app, notes, monkeypatch)

        await pilot.press("A")
        await _settle(app)
        await pilot.pause()

    assert runs == []
    assert notes == ["no visible repo is behind its origin"]


@pytest.mark.asyncio
async def test_shift_a_pulls_only_the_behind_rows_the_filters_show(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A filter narrows the behind set further: ``d`` then ``A`` is one repo."""
    runs: list[Path] = []

    def recording_pull(job: PullJob, **_kwargs: object) -> Outcome:
        runs.append(job.path)
        return Outcome(ok=True, message="already up to date", branch="main")

    monkeypatch.setattr("cboard2.tui.run_job", recording_pull)
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows(
            [_row("stale", remote=BEHIND), _row("busy", dirty=2, remote=BEHIND)]
        )
        await pilot.pause()

        await pilot.press("d")
        await pilot.press("A")
        await _settle(app)
        await pilot.pause()

    assert [path.name for path in runs] == ["busy"]


@pytest.mark.asyncio
async def test_a_second_shift_a_does_not_queue_a_repo_twice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    runs: list[Path] = []

    def blocking_pull(job: PullJob, **_kwargs: object) -> Outcome:
        runs.append(job.path)
        started.set()
        release.wait(timeout=5.0)
        return Outcome(ok=True, message="already up to date", branch="main")

    monkeypatch.setattr("cboard2.tui.run_job", blocking_pull)
    notes: list[str] = []
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows([_row("stale", remote=BEHIND)])
        await pilot.pause()
        _record_notes(app, notes, monkeypatch)

        await pilot.press("A")
        assert started.wait(timeout=5.0)
        await pilot.press("A")
        await pilot.pause()
        second = list(notes)
        release.set()
        await _settle(app)

    assert len(runs) == 1
    assert "every repo behind its origin is already being pulled" in second


@pytest.mark.asyncio
async def test_shift_a_on_an_empty_table_pulls_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs: list[Path] = []

    def recording_pull(job: PullJob, **_kwargs: object) -> Outcome:
        runs.append(job.path)
        return Outcome(ok=True, message="already up to date", branch="main")

    monkeypatch.setattr("cboard2.tui.run_job", recording_pull)
    notes: list[str] = []
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        _record_notes(app, notes, monkeypatch)
        await pilot.press("A")
        await pilot.pause()

    assert runs == []
    assert notes == ["no visible repo is behind its origin"]


def test_name_order_puts_a_worktree_under_its_repo() -> None:
    rows = [
        _row("zulu"),
        _row("side", main_git_dir=Path("/tmp/mid/.git")),  # noqa: S108 — rendered only
        _row("alpha"),
        _row("mid"),
    ]

    ordered = sort_rows(rows, "name")

    assert [row.state.row_label for row in ordered] == [
        "alpha",
        "mid",
        "  ⑂ side",
        "zulu",
    ]


def test_every_order_keeps_a_repo_and_its_worktrees_together() -> None:
    mid = Path("/tmp/mid/.git")  # noqa: S108 — rendered only, never opened
    rows = [
        _row("zulu", active_at=50.0, dirty=9),
        _row("side", active_at=90.0, main_git_dir=mid),
        _row("alpha", active_at=70.0),
        _row("mid", active_at=10.0, dirty=1),
    ]

    for order in ("recent", "dirty", "name"):
        ordered = sort_rows(rows, order)
        names = [row.state.name for row in ordered]

        assert names.index("side") == names.index("mid") + 1, order


def test_grouping_leaves_a_worktree_whose_repo_is_filtered_out() -> None:
    rows = [_row("side", main_git_dir=Path("/tmp/mid/.git"))]  # noqa: S108 — rendered

    assert group_families(rows) == rows


_REPO = Path("/tmp/repo")  # noqa: S108 — never touched, only rendered
_REPO_GIT = _REPO / ".git"


def _family(count: int, *, newest: float = 1000.0) -> list[Row]:
    """Return the repo and ``count`` of its worktrees, newest first."""
    return [
        _row("repo", active_at=newest + 1),
        *(
            _row(f"tree{index:02d}", active_at=newest - index, main_git_dir=_REPO_GIT)
            for index in range(count)
        ),
    ]


def _names(painted: list[Row | Fold]) -> list[str]:
    return [entry.state.name for entry in painted if isinstance(entry, Row)]


def test_worktrees_over_the_limit_fold_into_one_row() -> None:
    painted = cap_worktrees(_family(15), limit=5)
    folds = [entry for entry in painted if isinstance(entry, Fold)]

    assert _names(painted) == ["repo", "tree00", "tree01", "tree02", "tree03", "tree04"]
    assert [(fold.family, fold.total, fold.hidden) for fold in folds] == [
        (_REPO_GIT, 15, 10),
    ]
    assert painted[-1] is folds[0]


def test_a_repo_at_the_limit_gets_no_fold_row() -> None:
    painted = cap_worktrees(_family(5), limit=5)

    assert not [entry for entry in painted if isinstance(entry, Fold)]
    assert len(_names(painted)) == 6


def test_the_fold_keeps_the_most_recently_active_worktrees() -> None:
    rows = _family(4)
    rows.append(_row("stale", active_at=1.0, main_git_dir=_REPO_GIT))
    rows.append(_row("fresh", active_at=5000.0, main_git_dir=_REPO_GIT))

    painted = cap_worktrees(sort_rows(rows, "name"), limit=2)

    assert _names(painted) == ["repo", "fresh", "tree00"]


def test_worktrees_tied_on_active_at_keep_the_listed_order() -> None:
    rows = [
        _row("repo", active_at=100.0),
        _row("first", active_at=7.0, main_git_dir=_REPO_GIT),
        _row("second", active_at=7.0, main_git_dir=_REPO_GIT),
        _row("third", active_at=7.0, main_git_dir=_REPO_GIT),
    ]

    painted = cap_worktrees(rows, limit=2)

    assert _names(painted) == ["repo", "first", "second"]


def test_an_expanded_family_paints_every_worktree() -> None:
    painted = cap_worktrees(_family(15), expanded={_REPO_GIT}, limit=5)
    folds = [entry for entry in painted if isinstance(entry, Fold)]

    assert len(_names(painted)) == 16
    assert [fold.hidden for fold in folds] == [0]


def test_the_fold_row_names_the_key_that_changes_it() -> None:
    collapsed = fold_cells(Fold(family=_REPO_GIT, total=15, hidden=10))
    expanded = fold_cells(Fold(family=_REPO_GIT, total=15, hidden=0))

    assert len(collapsed) == len(COLUMNS)
    assert collapsed[REPO].plain == " └ 10 more worktrees"
    assert collapsed[BRANCH].plain == "enter to expand"
    assert expanded[REPO].plain == " └ 15 worktrees"
    assert expanded[BRANCH].plain == "enter to collapse"


@pytest.mark.asyncio
async def test_enter_on_the_fold_row_expands_then_collapses(tmp_path: Path) -> None:
    app = CboardApp(
        _board(tmp_path),
        refresh_interval=NEVER,
        clock=lambda: 1_800_000_000.0,
    )

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows(_family(8))
        await pilot.pause()
        folded = _keys(app)

        _table(app).move_cursor(row=len(folded) - 1)
        await pilot.press("enter")
        await pilot.pause()
        expanded = _keys(app)
        subtitle_expanded = app.sub_title

        await pilot.press("enter")
        await pilot.pause()
        collapsed = _keys(app)
        subtitle_folded = app.sub_title

    fold_key = f"fold:{_REPO_GIT}"
    assert folded == [
        str(_REPO),
        *(str(Path("/tmp") / f"tree{index:02d}") for index in range(5)),  # noqa: S108
        fold_key,
    ]
    assert len(expanded) == 10
    assert expanded[-1] == fold_key
    assert collapsed == folded
    assert "3 worktrees collapsed" in subtitle_folded
    assert "folded" not in subtitle_expanded


@pytest.mark.asyncio
async def test_shift_d_on_the_fold_row_writes_nothing(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"
    app = CboardApp(
        _board(tmp_path),
        refresh_interval=NEVER,
        clock=lambda: 1_800_000_000.0,
        config_file=config_file,
    )

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows(_family(8))
        await pilot.pause()
        _table(app).move_cursor(row=len(_keys(app)) - 1)

        await pilot.press("D")
        await pilot.pause()

    assert not config_file.exists()
    assert app._board.config.dormant == ()  # noqa: SLF001


@pytest.mark.asyncio
async def test_slash_opens_the_name_filter_and_typing_narrows_the_table(
    tmp_path: Path,
) -> None:
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows([_row("keyforge"), _row("cboard2"), _row("notes")])
        await pilot.pause()

        await pilot.press("slash")
        await pilot.pause()
        entry = app.query_one(NameFilter)

        assert entry.has_class("open")
        assert app.focused is entry

        await pilot.press("f", "o", "r")
        await pilot.pause()

        assert _keys(app) == [str(Path("/tmp/keyforge"))]  # noqa: S108


@pytest.mark.asyncio
async def test_the_name_filter_matches_without_regard_to_case(tmp_path: Path) -> None:
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows([_row("KeyForge"), _row("notes")])
        await pilot.pause()

        await pilot.press("slash")
        await pilot.press("k", "e", "y")
        await pilot.pause()

        assert _keys(app) == [str(Path("/tmp/KeyForge"))]  # noqa: S108


@pytest.mark.asyncio
async def test_a_name_filter_matching_nothing_empties_the_table(
    tmp_path: Path,
) -> None:
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows([_row("keyforge"), _row("notes")])
        await pilot.pause()

        await pilot.press("slash")
        await pilot.press("z", "z", "z")
        await pilot.pause()

        assert _keys(app) == []
        assert _table(app).row_count == 0


@pytest.mark.asyncio
async def test_the_name_filter_composes_with_the_dirty_toggle(tmp_path: Path) -> None:
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows(
            [
                _row("keyforge", dirty=2),
                _row("keyforge-docs"),
                _row("notes", dirty=1),
            ],
        )
        await pilot.pause()

        await pilot.press("d")
        await pilot.press("slash")
        await pilot.press("k", "e", "y")
        await pilot.pause()

        assert _keys(app) == [str(Path("/tmp/keyforge"))]  # noqa: S108
        assert "name ~ key" in app.sub_title


@pytest.mark.asyncio
async def test_escape_clears_the_name_filter_and_restores_every_row(
    tmp_path: Path,
) -> None:
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows([_row("keyforge"), _row("cboard2"), _row("notes")])
        await pilot.pause()

        await pilot.press("slash")
        await pilot.press("k", "e", "y")
        await pilot.pause()
        assert len(_keys(app)) == 1

        await pilot.press("escape")
        await pilot.pause()
        entry = app.query_one(NameFilter)

        assert entry.value == ""
        assert not entry.has_class("open")
        assert len(_keys(app)) == 3
        assert app.focused is _table(app)


@pytest.mark.asyncio
async def test_the_name_filter_keeps_the_selected_row_selected(tmp_path: Path) -> None:
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows([_row("keyforge"), _row("keyforge-docs"), _row("notes")])
        await pilot.pause()
        _table(app).move_cursor(row=1)

        await pilot.press("slash")
        await pilot.press("k", "e", "y")
        await pilot.pause()

        assert cursor_key(_table(app)) == str(Path("/tmp/keyforge-docs"))  # noqa: S108


def test_a_worktree_matches_the_name_of_the_repo_it_belongs_to(
    tmp_path: Path,
) -> None:
    repo = _row("keyforge")
    tree = _row("fix", main_git_dir=tmp_path / "keyforge" / ".git")

    assert filter_rows([repo, tree], name="keyforge") == [repo, tree]
    assert filter_rows([repo, tree], name="fix") == [tree]


def _state_row(
    *,
    operation: str = "none",
    unmerged: int = 0,
    unstaged: int = 0,
    stashed: int = 0,
) -> Row:
    """Build a row with the working-tree fields the State column is rendered from."""
    state = RepoState(
        path=Path("/tmp/repo"),  # noqa: S108 — never touched, only rendered
        name="repo",
        dormant=False,
        readable=True,
        polled_at=0.0,
        branch="main",
        operation=operation,
        unmerged=unmerged,
        unstaged=unstaged,
        stashed=stashed,
    )
    return Row(state=state, moved_at=0.0)


def _colored(cell: Text) -> dict[str, str]:
    """Return the style of each styled word in a cell."""
    return {
        cell.plain[span.start : span.end].strip(): str(span.style)
        for span in cell.spans
        if cell.plain[span.start : span.end].strip()
    }


def test_the_state_cell_reds_a_repo_with_a_rebase_in_progress() -> None:
    row = _state_row(operation="rebase", unmerged=2, unstaged=1)
    cell = state_cell(row, Look(now=0.0))

    assert cell.plain == "rebase U2 M1"
    assert _colored(cell) == {"rebase": "bold red", "U2": "bold red", "M1": "yellow"}


def test_the_state_cell_puts_each_dirty_count_in_its_own_slot() -> None:
    look = Look(now=0.0, slots=(3, 2, 2))
    full = _state_row(unstaged=2)
    full = replace(full, state=replace(full.state, staged=12, untracked=4))

    assert state_cell(full, look).plain == "S12 M2 ?4"
    assert state_cell(_state_row(unstaged=2), look).plain == "    M2"
    assert _colored(state_cell(full, look)) == {"S12": "green", "M2": "yellow"}


def test_the_state_cell_is_empty_when_clean_and_dims_a_lone_stash() -> None:
    stashed = state_cell(_state_row(stashed=1), Look(now=0.0))

    assert stashed.plain == "stash 1"
    assert _colored(stashed) == {"stash 1": "dim"}
    assert state_cell(_state_row(), Look(now=0.0)).plain == ""


def test_the_detail_screen_reports_the_operation_in_progress_and_the_stash(
    tmp_path: Path,
) -> None:
    screen = DetailScreen(
        _state_row(operation="cherry-pick", unmerged=1, stashed=2),
        _board(tmp_path),
        clock=lambda: 0.0,
    )

    text = screen.working_content().plain

    assert "cherry-pick in progress, unfinished" in text
    assert "1 unmerged path" in text
    assert "2 stash entries" in text
    assert (
        "no operation in progress"
        in DetailScreen(
            _state_row(),
            _board(tmp_path),
            clock=lambda: 0.0,
        )
        .working_content()
        .plain
    )


def test_the_review_requested_prs_have_a_column_of_their_own() -> None:
    state = RemoteState(
        prs_answered=True,
        prs=(replace(_pr(3), checks="passing"),),
        review_prs_answered=True,
        review_prs=(_pr(8), _pr(9)),
    )

    cells = row_cells(_row("repo", remote=state), Look(now=0.0))

    assert cells[PR].plain == "1 ✓"
    assert _colored(cells[PR]) == {"1 ✓": "cyan"}
    assert cells[REVIEW].plain == "2"


def test_the_pr_cell_reds_a_failing_check_of_the_users_own() -> None:
    state = RemoteState(
        prs_answered=True,
        prs=(replace(_pr(3), checks="failing"),),
        review_prs_answered=True,
    )

    cell = pr_cell(_row("repo", remote=state), first=True)

    assert cell.plain == "1 ✗"
    assert _colored(cell) == {"1 ✗": "red"}


def test_the_pr_cell_stays_unknown_until_a_search_answers() -> None:
    answered = RemoteState(prs_answered=True, review_prs_answered=True)

    assert _prs(_row("repo")) == "?"
    assert _prs(_row("repo", remote=answered)) == ""


def test_the_detail_screen_lists_the_review_requested_prs(tmp_path: Path) -> None:
    state = RemoteState(
        prs_answered=True,
        review_prs_answered=True,
        review_prs=(replace(_pr(12), checks="failing"),),
    )
    screen = DetailScreen(
        _row("repo", remote=state), _board(tmp_path), clock=lambda: 0.0
    )

    text = screen.review_content(0.0).plain

    assert "#12" in text
    assert "✗ failing" in text
    assert screen.prs_content(0.0).plain == "none open"


def test_the_detail_screen_names_the_pr_that_merged_this_branch(
    tmp_path: Path,
) -> None:
    screen = DetailScreen(
        _row("repo", remote=MERGED_BRANCH), _board(tmp_path), clock=lambda: 0.0
    )

    text = screen.remote_content().plain

    assert "fix was merged in #12" in text
    assert "https://github.com/acme/repo/pull/12" in text
    assert "main is current" in text


def test_an_unread_review_search_says_so(tmp_path: Path) -> None:
    screen = DetailScreen(_row("repo"), _board(tmp_path), clock=lambda: 0.0)

    assert screen.review_content(0.0).plain == "not read"


@pytest.mark.asyncio
async def test_a_cancelled_poll_does_not_apply_its_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling stops the awaiting task, so the thread finishes with stale rows."""
    started = threading.Event()
    release = threading.Event()
    checked = threading.Event()
    seen: list[bool] = []
    applied: list[int] = []

    def blocking_refresh(**_kwargs: object) -> list[Row]:
        started.set()
        release.wait(timeout=5.0)
        return [_row("stale")]

    def watched() -> bool:
        answer = worker_cancelled()
        seen.append(answer)
        checked.set()
        return answer

    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        monkeypatch.setattr(app._board, "refresh", blocking_refresh)  # noqa: SLF001

        def record(rows: Sequence[Row]) -> None:
            applied.append(len(rows))

        monkeypatch.setattr(app, "apply_rows", record)
        monkeypatch.setattr("cboard2.tui.worker_cancelled", watched)

        worker = app.poll()
        assert await asyncio.to_thread(started.wait, 5.0)
        worker.cancel()
        release.set()
        assert await asyncio.to_thread(checked.wait, 5.0)
        await pilot.pause()

    assert seen == [True]
    assert applied == []


@pytest.mark.asyncio
async def test_a_poll_that_raises_notifies_and_leaves_the_dashboard_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def exploding_refresh(**_kwargs: object) -> list[Row]:
        message = "disk gone"
        raise OSError(message)

    notes: list[str] = []
    severities: list[str] = []
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        monkeypatch.setattr(app._board, "refresh", exploding_refresh)  # noqa: SLF001
        _record_both(app, notes, severities, monkeypatch)

        app.poll()
        await _settle(app)
        await pilot.pause()

        assert app.is_running

    assert notes[-1] == "poll failed: disk gone"
    assert severities[-1] == "error"


@pytest.mark.asyncio
async def test_a_remote_read_that_raises_notifies_and_leaves_the_dashboard_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def exploding_read(**_kwargs: object) -> bool:
        message = "gh is gone"
        raise OSError(message)

    notes: list[str] = []
    severities: list[str] = []
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        monkeypatch.setattr(app._board, "read_remote", exploding_read)  # noqa: SLF001
        _record_both(app, notes, severities, monkeypatch)

        app.poll_remote()
        await _settle(app)
        await pilot.pause()

        assert app.is_running

    assert notes[-1] == "remote read failed: gh is gone"
    assert severities[-1] == "error"


@pytest.mark.asyncio
async def test_a_pull_that_raises_releases_the_path_and_shows_the_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A path left in ``_pulling`` would block every later pull of that repo."""

    def exploding_pull(_root: Path, **_kwargs: object) -> Outcome:
        message = "git blew up"
        raise RuntimeError(message)

    monkeypatch.setattr("cboard2.tui.pull_default", exploding_pull)
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows([_row("stale", remote=BEHIND)])
        await pilot.pause()

        await pilot.press("P")
        await _settle(app)
        await pilot.pause()

        assert app.is_running
        assert app._pulling == set()  # noqa: SLF001

        assert "✗ stale: pull could not run: git blew up" in _summary(app)


async def _wait_for_a_pull(started: threading.Semaphore) -> bool:
    """Wait off the event loop for one more pull worker to call the patched pull."""
    return await asyncio.to_thread(started.acquire, timeout=5.0)


@pytest.mark.asyncio
async def test_pulls_past_the_cap_wait_their_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """More repos than workers: the rest run as the earlier ones finish."""
    started = threading.Semaphore(0)
    release = threading.Event()
    counter = threading.Lock()
    runs: list[Path] = []
    inflight = 0
    peak = 0

    def blocking_pull(root: Path, **_kwargs: object) -> Outcome:
        nonlocal inflight, peak
        with counter:
            inflight += 1
            peak = max(peak, inflight)
            runs.append(root)
        started.release()
        release.wait(timeout=5.0)
        with counter:
            inflight -= 1
        return Outcome(ok=True, message="already up to date", branch="main")

    monkeypatch.setattr("cboard2.tui.pull_default", blocking_pull)
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows([_row(f"repo{index}", remote=BEHIND) for index in range(10)])
        await pilot.pause()

        for _ in range(10):
            await pilot.press("P")
            await pilot.press("down")
        for _ in range(8):
            assert await _wait_for_a_pull(started)

        await pilot.pause()
        assert peak == 8
        assert len(runs) == 8

        release.set()
        for _ in range(2):
            assert await _wait_for_a_pull(started)
        await _settle(app)
        await pilot.pause()

        assert app._pulling == set()  # noqa: SLF001

    assert peak == 8
    assert len(runs) == 10


@pytest.mark.asyncio
async def test_a_poll_runs_while_every_pull_worker_is_busy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The polls use asyncio's default pool, which is small on a small machine."""
    # One thread for the poll and one for this test's own waits.
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(2))
    started = threading.Semaphore(0)
    release = threading.Event()
    polled = threading.Event()

    def blocking_pull(_root: Path, **_kwargs: object) -> Outcome:
        started.release()
        release.wait(timeout=10.0)
        return Outcome(ok=False, message="stopped", branch="main")

    def refresh(**_kwargs: object) -> list[Row]:
        polled.set()
        return []

    monkeypatch.setattr("cboard2.tui.pull_default", blocking_pull)
    board = _board(tmp_path)
    app = CboardApp(board, refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows([_row(f"repo{index}", remote=BEHIND) for index in range(8)])
        await pilot.pause()
        for _ in range(8):
            await pilot.press("P")
            await pilot.press("down")
        for _ in range(8):
            assert await _wait_for_a_pull(started)

        monkeypatch.setattr(board, "refresh", refresh)
        app.poll()
        ran = await asyncio.to_thread(polled.wait, 5.0)
        release.set()
        await _settle(app)

    assert ran


@pytest.mark.asyncio
async def test_quitting_waits_for_a_running_pull(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pull left in a thread could call back into an event loop that has stopped."""
    started = threading.Semaphore(0)
    finished = threading.Event()

    def slow_pull(_root: Path, **_kwargs: object) -> Outcome:
        started.release()
        time.sleep(0.5)
        finished.set()
        return Outcome(ok=False, message="stopped", branch="main")

    monkeypatch.setattr("cboard2.tui.pull_default", slow_pull)
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async def quit_during_a_pull(pilot: Pilot[None]) -> None:
        await _settle(app)
        app.apply_rows([_row("repo", remote=BEHIND)])
        await pilot.pause()
        await pilot.press("P")
        assert await _wait_for_a_pull(started)
        assert not finished.is_set()
        app.exit()

    await app.run_async(headless=True, auto_pilot=quit_during_a_pull)

    assert finished.is_set()


def test_the_pr_cell_reads_the_checks_state_once_per_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []

    def counting_worst(prs: object) -> str:
        calls.append(len(cast("tuple[PullRequest, ...]", prs)))
        return "failing"

    monkeypatch.setattr("cboard2.tablecells.worst_checks", counting_worst)
    state = RemoteState(
        prs_answered=True,
        prs=(replace(_pr(3), checks="failing"),),
        review_prs_answered=True,
        review_prs=(_pr(8),),
    )

    cell = row_cells(_row("repo", remote=state), Look(now=0.0))[PR]

    assert len(calls) == 1
    assert cell.plain == "1 ✗"


@pytest.mark.asyncio
async def test_the_remote_cell_names_the_step_a_pull_is_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()

    def blocking_pull(
        _root: Path,
        *,
        on_step: Callable[[str], None] = lambda _step: None,
        **_kwargs: object,
    ) -> Outcome:
        on_step("fetching")
        started.set()
        release.wait(timeout=5.0)
        return Outcome(ok=True, message="already up to date", branch="main")

    monkeypatch.setattr("cboard2.tui.pull_default", blocking_pull)
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows([_row("stale", remote=BEHIND)])
        await pilot.pause()

        await pilot.press("P")
        assert await asyncio.to_thread(started.wait, 5.0)
        await pilot.pause()
        during = _cell(app, 0, REMOTE)
        summary = _summary(app)

        release.set()
        await _settle(app)
        await pilot.pause()
        after = _summary(app)

    assert during == "↻ fetching"
    assert summary == "Pulling: 0 of 1 finished"
    assert after == "stale: already up to date · esc dismisses"


@pytest.mark.asyncio
async def test_a_family_that_leaves_disk_loses_its_expansion_state(
    tmp_path: Path,
) -> None:
    """Both sets would otherwise grow for the length of the session."""
    gone = _row("gone")
    kept = _row("kept")
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        app.apply_rows([gone, kept])
        app.toggle_fold(gone.state.family)
        app.toggle_fold(kept.state.family)
        app._pulling.add(gone.state.path)  # noqa: SLF001
        await pilot.pause()

        app.apply_rows([kept])
        await pilot.pause()

        assert app._expanded == {kept.state.family}  # noqa: SLF001
        assert app._pulling == set()  # noqa: SLF001


@pytest.mark.asyncio
async def test_a_queued_pull_keeps_its_entry_through_a_rescan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Semaphore(0)
    release = threading.Event()

    def blocking_pull(_root: Path, **_kwargs: object) -> Outcome:
        started.release()
        release.wait(timeout=5.0)
        return Outcome(ok=True, message="already up to date", branch="main")

    monkeypatch.setattr("cboard2.tui.pull_default", blocking_pull)
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        pulling = _row("pulling", remote=BEHIND)
        app.apply_rows([pulling])
        await pilot.pause()

        await pilot.press("P")
        assert await _wait_for_a_pull(started)

        app.apply_rows([])
        await pilot.pause()

        assert app._pulling == {pulling.state.path}  # noqa: SLF001

        release.set()
        await _settle(app)
        await pilot.pause()

    assert app._pulling == set()  # noqa: SLF001


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(-3.0, "now"), (4.0, "now"), (42.0, "42s"), (300.0, "5m"), (172800.0, "2d")],
)
def test_an_age_in_a_cell_has_one_unit_and_no_ago(
    seconds: float, expected: str
) -> None:
    assert age(seconds) == expected


def test_the_commit_age_is_left_out_when_active_reads_the_same() -> None:
    row = _row("repo", active_at=940.0)
    look = Look(now=1000.0)
    state = replace(row.state, head_subject="Fix it", head_time=940)
    same = replace(row, state=state)
    older = replace(row, state=replace(state, head_time=700))

    assert row_cells(same, look)[COMMIT].plain == "    Fix it"
    assert row_cells(older, look)[COMMIT].plain == " 5m Fix it"


def test_a_family_shows_its_shared_facts_once(tmp_path: Path) -> None:
    remote = replace(BEHIND, prs=(_pr(3),), review_prs=(_pr(8),))
    tree = _on_disk(_row("tree", remote=remote, main_git_dir=_REPO_GIT), tmp_path)
    look = Look(now=0.0)

    under = row_cells(tree, look, first=False, last=True)
    alone = row_cells(tree, look, first=True, last=True)

    assert [under[index].plain for index in (REMOTE, PR, REVIEW)] == ["", "", ""]
    assert under[REPO].plain.endswith("└ tree")
    assert [alone[index].plain for index in (REMOTE, PR, REVIEW)] == [
        "behind main",
        "1",
        "1",
    ]
    assert alone[REPO].plain.endswith("repo ⑂ tree")


@pytest.mark.parametrize(
    ("status", "wide", "narrow"),
    [
        (PullStatus("queued"), "· queued", "· queued"),
        (PullStatus("running", "fetching main"), "↻ fetching main", "↻ fetching"),
        (PullStatus("running"), "↻ starting", "↻ starting"),
        (PullStatus("done", "pulled 3 commits"), "✓ 3 new commits", "✓ 3 new"),
        (PullStatus("done", "1 new commit on fix"), "✓ 1 new commit", "✓ 1 new"),
        (
            PullStatus("done", "1 new on main; 2 new on fix"),
            "✓ 3 new commits",
            "✓ 3 new",
        ),
        (PullStatus("done", "already up to date"), "✓ done", "✓ done"),
        (PullStatus("failed", "a long reason"), "✗ failed", "✗ failed"),
    ],
)
def test_the_remote_cell_shows_how_far_a_pull_is(
    status: PullStatus,
    wide: str,
    narrow: str,
) -> None:
    assert pull_cell(status, narrow=False).plain == wide
    assert pull_cell(status, narrow=True).plain == narrow


OK = PullStatus("done", "pulled 1 commit")
BAD = PullStatus("failed", "main has diverged")
WAITING = PullStatus("queued")


@pytest.mark.parametrize(
    ("summary", "expected"),
    [
        (Summary(), ""),
        (Summary(read=True), "Nothing behind"),
        (Summary(checking=True), "checking origins…"),
        (Summary(ready=1), "1 behind · A pulls it"),
        (
            Summary(ready=6, checking=True),
            "6 behind · A pulls them all · checking origins…",
        ),
        (Summary(hidden=2, read=True), "2 behind, hidden by filters"),
        (
            Summary(ready=2, hidden=1),
            "2 behind · A pulls them all · 1 more hidden by filters",
        ),
        (Summary(unread=2, read=True), "Nothing behind · 2 origins not read"),
        (
            Summary(pulls=[("a", OK), ("b", BAD), ("c", WAITING)], ready=1),
            "Pulling: 2 of 3 finished · 1 failed · 1 more behind, A pulls it too",
        ),
        (Summary(pulls=[("a", OK), ("b", OK)]), "All 2 up to date · esc dismisses"),
        (
            Summary(pulls=[("a", OK), ("b", BAD), ("c", BAD)]),
            (
                "1 pulled · 2 failed · esc dismisses\n"
                "✗ b: main has diverged\n"
                "✗ c: main has diverged"
            ),
        ),
    ],
)
def test_the_summary_line(summary: Summary, expected: str) -> None:
    assert summary_text(summary).plain == expected


def _fixed_rows(
    app: CboardApp,
    rows: list[Row],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Make every poll return ``rows``, which the test may change in place."""

    def refresh(**_kwargs: object) -> list[Row]:
        return list(rows)

    monkeypatch.setattr(app._board, "refresh", refresh)  # noqa: SLF001


def _worst_rows() -> list[Row]:
    """Return rows with a long value in every column."""
    long_remote = replace(
        BEHIND_BRANCH,
        branch_remote="feature/a-long-branch-name",
        prs=tuple(_pr(number, draft=True) for number in range(12)),
        review_prs=tuple(_pr(number) for number in range(12)),
        review_prs_answered=True,
    )
    row = _row(
        "a-repo-with-a-rather-long-name",
        ahead=12,
        active_at=1.0,
        remote=long_remote,
    )
    state = replace(
        row.state,
        branch="feature/another-long-branch-name",
        operation="cherry-pick",
        unmerged=3,
        staged=12,
        unstaged=34,
        untracked=56,
        stashed=2,
        behind=34,
        head_time=1,
        head_subject="A commit subject that is much longer than the column " * 2,
    )
    return [replace(row, state=state), _row("small", active_at=2.0)]


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [(160, 48), (100, 30)])
async def test_the_table_fits_the_terminal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    size: tuple[int, int],
) -> None:
    app = CboardApp(
        _board(tmp_path), refresh_interval=NEVER, clock=lambda: 1_800_000_000.0
    )
    _fixed_rows(app, _worst_rows(), monkeypatch)

    async with app.run_test(size=size) as pilot:
        await _settle(app)
        await pilot.pause()
        table = _table(app)

        assert table.max_scroll_x == 0
        assert str(next(iter(table.columns.values())).label).strip() in {
            "Act",
            "Active",
        }

        await pilot.resize_terminal(130, 30)
        await pilot.pause()
        assert _table(app).max_scroll_x == 0


@pytest.mark.asyncio
async def test_repos_that_are_behind_are_first_once_the_origins_are_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [_row("new", active_at=30.0), _row("old", active_at=10.0)]
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 40.0)
    _fixed_rows(app, rows, monkeypatch)

    async with app.run_test() as pilot:
        await _settle(app)
        await pilot.pause()
        before = [_cell(app, index, REPO) for index in range(2)]

        rows[1] = replace(rows[1], remote=BEHIND)
        app.poll()
        await _settle(app)
        await pilot.pause()
        after = [_cell(app, index, REPO) for index in range(2)]
        behind, other = (_table(app).get_row_at(index)[REPO] for index in range(2))

        await pilot.press("s")
        by_name = [_cell(app, index, REPO) for index in range(2)]

    assert before == ["✗ new", "✗ old"]
    assert after == ["✗ old", "✗ new"]
    assert by_name == ["✗ new", "✗ old"]
    assert "on #" in str(cast("Text", behind).spans)
    assert "on #" not in str(cast("Text", other).spans)


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [(160, 48), (100, 30)])
async def test_shift_a_from_the_first_press_to_the_dismissed_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    size: tuple[int, int],
) -> None:
    """Rows and columns stay in place, and the result stays until escape."""
    now = 1000.0
    release = threading.Event()
    names = ("one", "two", "bad")
    rows = [
        _row("busy", active_at=900.0),
        *(
            _row(name, active_at=100.0 - index, remote=BEHIND)
            for index, name in enumerate(names)
        ),
    ]

    def job_result(
        job: PullJob,
        *,
        on_step: Callable[[str], None],
        **_kwargs: object,
    ) -> Outcome:
        on_step("fetching feature/a-branch-with-a-long-name")
        release.wait(timeout=5.0)
        if job.path.name == "bad":
            return Outcome(ok=False, message="main has diverged", branch="main")
        for index, row in enumerate(rows):
            if row.state.path == job.path:
                # A pull moves HEAD, so the repo is now the most recently active.
                rows[index] = replace(row, moved_at=999.0, remote=CURRENT)
        return Outcome(ok=True, message="pulled 2 commits", branch="main")

    monkeypatch.setattr("cboard2.tui.run_job", job_result)
    notes: list[str] = []
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: now)
    _fixed_rows(app, rows, monkeypatch)
    _record_notes(app, notes, monkeypatch)

    def picture() -> tuple[list[str | None], list[int]]:
        columns = _table(app).columns.values()
        return _keys(app), [column.width for column in columns]

    async with app.run_test(size=size) as pilot:
        await _settle(app)
        await pilot.pause()
        opened = picture()
        assert [Path(key or "").name for key in opened[0]] == [*names, "busy"]
        assert _summary(app).startswith("3 behind · A pulls them all")

        await pilot.press("A")
        await pilot.pause()
        assert _summary(app) == "Pulling: 0 of 3 finished"
        assert picture() == opened

        release.set()
        await _settle(app)
        await pilot.pause()
        result = "2 pulled · 1 failed · esc dismisses\n✗ bad: main has diverged"
        assert _summary(app) == result
        assert picture() == opened

        now += 15.0
        app.poll()
        await _settle(app)
        await pilot.press("b", "b")
        assert _summary(app) == result
        assert picture() == opened
        assert notes == []

        await pilot.press("escape")
        assert _summary(app).startswith("1 behind · A pulls it")
        assert [Path(key or "").name for key in _keys(app)] == [
            "bad",
            "busy",
            "one",
            "two",
        ]


@pytest.mark.asyncio
async def test_a_pulled_repo_stays_under_a_filter_until_the_result_is_dismissed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [_row("stale", remote=BEHIND), _row("other", remote=CURRENT)]

    def finish(_job: PullJob, **_kwargs: object) -> Outcome:
        rows[0] = replace(rows[0], remote=CURRENT)
        return Outcome(ok=True, message="pulled 1 commit", branch="main")

    monkeypatch.setattr("cboard2.tui.run_job", finish)
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)
    _fixed_rows(app, rows, monkeypatch)

    async with app.run_test() as pilot:
        await _settle(app)
        await pilot.press("b", "A")
        await _settle(app)
        await pilot.pause()
        shown = [_cell(app, index, REMOTE) for index in range(_table(app).row_count)]

        await pilot.press("escape")
        left = _table(app).row_count

    assert shown == ["✓ 1 new"]
    assert left == 0


@pytest.mark.asyncio
async def test_two_worktrees_of_one_repo_are_not_pulled_at_the_same_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both write the same refs."""
    counter = threading.Lock()
    inflight = 0
    peak = 0
    runs: list[str] = []

    def slow_job(job: PullJob, **_kwargs: object) -> Outcome:
        nonlocal inflight, peak
        with counter:
            inflight += 1
            peak = max(peak, inflight)
            runs.append(job.path.name)
        time.sleep(0.05)
        with counter:
            inflight -= 1
        return Outcome(ok=True, message="already up to date", branch="fix")

    monkeypatch.setattr("cboard2.tui.run_job", slow_job)
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)
    rows = [
        _row(name, remote=BEHIND_BRANCH, main_git_dir=_REPO_GIT)
        for name in ("one", "two", "three")
    ]
    _fixed_rows(app, rows, monkeypatch)

    async with app.run_test() as pilot:
        await _settle(app)
        await pilot.press("A")
        while app._pulling:  # noqa: SLF001
            await pilot.pause(0.02)

    assert sorted(runs) == ["one", "three", "two"]
    assert peak == 1


@pytest.mark.asyncio
async def test_failures_in_repos_with_the_same_name_show_their_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(_job: PullJob, **_kwargs: object) -> Outcome:
        return Outcome(ok=False, message="no")

    monkeypatch.setattr("cboard2.tui.run_job", fail)
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)
    twins = [_on_disk(_row("api", remote=BEHIND), tmp_path / org) for org in "ab"]
    _fixed_rows(app, twins, monkeypatch)

    async with app.run_test() as pilot:
        await _settle(app)
        await pilot.press("A")
        await _settle(app)
        await pilot.pause()
        lines = _summary(app).splitlines()

    assert lines[1:] == [f"✗ {tmp_path / org}: no" for org in "ab"]


@pytest.mark.asyncio
async def test_the_escape_hint_is_in_view_with_many_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(_job: PullJob, **_kwargs: object) -> Outcome:
        return Outcome(ok=False, message="fetch failed: " + "a long reason " * 12)

    monkeypatch.setattr("cboard2.tui.run_job", fail)
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)
    _fixed_rows(
        app,
        [_row(f"repo{index}", remote=BEHIND) for index in range(20)],
        monkeypatch,
    )

    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(app)
        await pilot.press("A")
        while app._pulling:  # noqa: SLF001
            await pilot.pause(0.02)
        box = app.query_one("#summary-box")
        # The box has no scroll range until the failures have been laid out.
        for _ in range(250):
            if box.max_scroll_y > 0:
                break
            await pilot.pause(0.02)

        assert _summary(app).splitlines()[0] == "20 failed · esc dismisses"
        assert box.scroll_y == 0
        assert box.max_scroll_y > 0
        assert _table(app).size.height > 10


@pytest.mark.asyncio
async def test_the_question_p_asks_is_shown_and_escape_drops_it_before_the_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def finish(_job: PullJob, **_kwargs: object) -> Outcome:
        return Outcome(ok=True, message="pulled 1 commit", branch="main")

    monkeypatch.setattr("cboard2.tui.run_job", finish)
    row = _row("api", remote=BEHIND)
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)
    _fixed_rows(
        app,
        [replace(row, state=replace(row.state, branch="fix/login"))],
        monkeypatch,
    )

    async with app.run_test(size=(60, 30)) as pilot:
        await _settle(app)
        await pilot.press("A")
        await _settle(app)
        await pilot.press("P")
        await pilot.pause()
        question = _summary(app)
        height = app.query_one("#summary-box").size.height

        await pilot.press("escape")
        result = _summary(app)
        await pilot.press("escape")
        dismissed = _summary(app)

    assert question == (
        "Switch api from fix/login to main and pull?"
        " P again to go ahead, escape to cancel"
    )
    assert height == 2
    assert result == "api: pulled 1 commit · esc dismisses"
    assert dismissed.startswith("1 behind")


@pytest.mark.asyncio
async def test_the_summary_says_that_a_remote_read_is_in_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The line does not say "Nothing behind" before the rows show the read."""
    release = threading.Event()
    rows = [_row("repo", remote=CURRENT)]
    seen: list[str] = []

    def slow_read(**_kwargs: object) -> bool:
        release.wait(timeout=5.0)
        rows[0] = _row("repo", remote=BEHIND)
        return True

    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)
    _fixed_rows(app, rows, monkeypatch)
    monkeypatch.setattr(app._board, "read_remote", slow_read)  # noqa: SLF001
    monkeypatch.setattr(Board, "remote_read_at", 0.0)

    async with app.run_test() as pilot:
        await _settle(app)
        assert _summary(app) == "Nothing behind"
        app.poll_remote()
        await pilot.pause()
        assert _summary(app) == "checking origins…"

        render = app.render_summary

        def watched() -> None:
            render()
            seen.append(_summary(app))

        monkeypatch.setattr(app, "render_summary", watched)
        release.set()
        await _settle(app)
        await pilot.pause()

    assert seen[-1] == "1 behind · A pulls it"
    assert not any("Nothing behind" in line for line in seen)


@pytest.mark.asyncio
async def test_a_pull_step_rewrites_one_cell(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stepped = threading.Event()
    release = threading.Event()

    def two_steps(
        _job: PullJob, *, on_step: Callable[[str], None], **_kwargs: object
    ) -> Outcome:
        on_step("fetching")
        stepped.set()
        release.wait(timeout=5.0)
        on_step("updating main")
        return Outcome(ok=False, message="no")

    monkeypatch.setattr("cboard2.tui.run_job", two_steps)
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)
    rows = [_row(f"repo{index}", remote=CURRENT) for index in range(30)]
    _fixed_rows(app, [_row("stale", remote=BEHIND), *rows], monkeypatch)
    written: list[str] = []

    async with app.run_test(size=(160, 48)) as pilot:
        await _settle(app)
        await pilot.press("A")
        assert await asyncio.to_thread(stepped.wait, 5.0)
        await pilot.pause()
        table = _table(app)
        update = table.update_cell

        def recording(
            row_key: str,
            column_key: str,
            value: str | Text,
            *,
            update_width: bool = False,
        ) -> None:
            written.append(str(value).strip())
            update(row_key, column_key, value, update_width=update_width)

        monkeypatch.setattr(table, "update_cell", recording)
        app.render_rows()
        assert written == []

        release.set()
        await _settle(app)
        await pilot.pause()

    assert written == ["↻ updating main", "✗ failed"]


@pytest.mark.asyncio
async def test_the_behind_rows_take_their_tint_from_the_theme(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = CboardApp(_board(tmp_path), refresh_interval=NEVER, clock=lambda: 0.0)
    _fixed_rows(app, [_row("stale", remote=BEHIND)], monkeypatch)

    def tint() -> str:
        cell = cast("Text", _table(app).get_row_at(0)[REPO])
        return str(cell.spans[0].style) if cell.spans else ""

    async with app.run_test() as pilot:
        await _settle(app)
        await pilot.pause()
        dark = tint()
        app.theme = "textual-light"
        await pilot.pause()
        await pilot.pause()
        light = tint()
        app.theme = "ansi-dark"
        await pilot.pause()
        await pilot.pause()
        terminal = tint()

    assert dark.startswith("on #")
    assert light.startswith("on #")
    assert light != dark
    assert terminal == ""


def test_columns_do_not_get_narrower_than_the_layout_they_are_held_to() -> None:
    long = [("a", row_cells(_worst_rows()[0], Look(now=0.0)))]
    short = [("a", row_cells(_row("a"), Look(now=0.0)))]
    wide = fit_columns(long, 300, narrow=False)

    assert fit_columns(short, 300, narrow=False, held=wide).widths == wide.widths
    assert fit_columns(short, 300, narrow=False).widths[REPO] < wide.widths[REPO]


def test_a_diverged_branch_says_so_and_is_not_counted_as_behind() -> None:
    remote = replace(BEHIND_BRANCH, diverged_branch=True)
    assert _remote(_row("a", remote=remote)) == "diverged"

    default = _row("b", remote=replace(BEHIND, diverged_default=True))
    aside = replace(default, state=replace(default.state, branch="fix"))
    assert _remote(aside) == "main diverged"
    assert _remote(aside, narrow=True) == "diverged"

    line = summary_text(Summary(diverged=1, read=True)).plain
    assert line == "Nothing to pull · 1 diverged"
