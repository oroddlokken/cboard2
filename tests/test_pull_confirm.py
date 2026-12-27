"""Tests for the question ``P`` asks before it switches branches."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from cboard2.board import Board, Row
from cboard2.config import Config
from cboard2.gitstate import RepoState
from cboard2.pull import Outcome
from cboard2.remote import UNKNOWN, RemoteState
from cboard2.tui import CboardApp

if TYPE_CHECKING:
    from pathlib import Path

    from textual.pilot import Pilot

NEVER = 100_000.0
CURRENT = RemoteState(default_branch="main", default_answered=True)


class FixedBoard(Board):
    """A board that returns the rows it was given."""

    def __init__(self, root: Path, rows: list[Row]) -> None:
        super().__init__(
            Config(
                roots=(root,),
                max_depth=1,
                dormant=(),
                dormant_interval=3600.0,
                remote=False,
                remote_interval=300.0,
                origin_colors=True,
                worktrees=True,
                worktree_limit=5,
            ),
        )
        self.rows = rows

    def refresh(
        self,
        *,
        force: bool = False,  # noqa: ARG002
        rescan: bool = False,  # noqa: ARG002
        now: float | None = None,  # noqa: ARG002
    ) -> list[Row]:
        """Return the fixed rows."""
        return list(self.rows)


def _row(
    root: Path,
    name: str,
    branch: str | None,
    *,
    changed: int = 0,
    remote: RemoteState = CURRENT,
) -> Row:
    state = RepoState(
        path=root / name,
        name=name,
        dormant=False,
        readable=True,
        polled_at=0.0,
        branch=branch,
        detached=branch is None,
        unstaged=changed,
    )
    return Row(state=state, moved_at=0.0, remote=remote)


@pytest.fixture
def pulled(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Replace the pull with one that records the repo's name."""
    names: list[str] = []

    def record(root: Path, **_kwargs: object) -> Outcome:
        names.append(root.name)
        return Outcome(ok=True, message="already up to date", branch="main")

    monkeypatch.setattr("cboard2.tui.pull_default", record)
    return names


def _app(root: Path, *rows: Row) -> CboardApp:
    return CboardApp(
        FixedBoard(root, list(rows)),
        refresh_interval=NEVER,
        clock=lambda: 0.0,
    )


async def _press(app: CboardApp, pilot: Pilot[None], *keys: str) -> None:
    await pilot.press(*keys)
    await app.workers.wait_for_complete()  # pyright: ignore[reportUnknownMemberType]
    await pilot.pause()


@pytest.mark.asyncio
async def test_the_first_p_on_another_branch_only_asks(
    tmp_path: Path,
    pulled: list[str],
) -> None:
    app = _app(tmp_path, _row(tmp_path, "api", "fix/login", changed=2))
    async with app.run_test() as pilot:
        await _press(app, pilot, "P")
        question = app.switch_question()

        assert pulled == []
        assert question is not None
        for part in ("api", "fix/login", "main", "2 uncommitted changes"):
            assert part in question

        await _press(app, pilot, "P")
        assert pulled == ["api"]
        assert app.switch_question() is None


@pytest.mark.asyncio
async def test_p_on_the_default_branch_pulls_at_once(
    tmp_path: Path,
    pulled: list[str],
) -> None:
    app = _app(tmp_path, _row(tmp_path, "api", "main"))
    async with app.run_test() as pilot:
        await _press(app, pilot, "P")
        assert pulled == ["api"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("branch", "remote"),
    [(None, CURRENT), ("main", UNKNOWN)],
    ids=["detached", "default branch unknown"],
)
async def test_p_asks_when_it_cannot_tell_that_the_branch_stays(
    tmp_path: Path,
    pulled: list[str],
    branch: str | None,
    remote: RemoteState,
) -> None:
    app = _app(tmp_path, _row(tmp_path, "api", branch, remote=remote))
    async with app.run_test() as pilot:
        await _press(app, pilot, "P")
        assert pulled == []
        assert app.switch_question() is not None


@pytest.mark.asyncio
async def test_moving_the_cursor_drops_the_question(
    tmp_path: Path,
    pulled: list[str],
) -> None:
    app = _app(tmp_path, _row(tmp_path, "one", "fix"), _row(tmp_path, "two", "fix"))
    async with app.run_test() as pilot:
        await _press(app, pilot, "P", "down")
        assert app.switch_question() is None

        await _press(app, pilot, "up")
        assert app.switch_question() is None

        await _press(app, pilot, "down", "P")
        question = app.switch_question()
        assert question is not None
        assert "two" in question
        assert pulled == []


@pytest.mark.asyncio
async def test_a_changed_checkout_drops_the_question(
    tmp_path: Path,
    pulled: list[str],
) -> None:
    row = _row(tmp_path, "api", "fix")
    app = _app(tmp_path, row)
    async with app.run_test() as pilot:
        await _press(app, pilot, "P")
        app.apply_rows([replace(row, state=replace(row.state, branch="other"))])
        assert app.switch_question() is None

        await _press(app, pilot, "P")
        assert pulled == []


@pytest.mark.asyncio
async def test_cancelling_reports_whether_there_was_a_question(
    tmp_path: Path,
    pulled: list[str],
) -> None:
    app = _app(tmp_path, _row(tmp_path, "api", "fix"))
    async with app.run_test() as pilot:
        assert not app.cancel_switch()
        await _press(app, pilot, "P")
        assert app.cancel_switch()
        assert not app.cancel_switch()

        await _press(app, pilot, "P")
        assert pulled == []
