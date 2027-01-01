"""Tests for the ls / json / busy / pull subcommands."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from conftest import git

from cboard2.board import Board, Row
from cboard2.cli import (
    _TRUNCATED_NOTE,
    as_dict,
    build_parser,
    cmd_busy,
    cmd_json,
    cmd_ls,
    cmd_pull,
    format_table,
    relative,
    state_text,
)
from cboard2.config import Config
from cboard2.gitstate import RepoState
from cboard2.pull import Outcome, PullJob
from cboard2.remote import (
    LS_REMOTE_TIMEOUT,
    PR_SEARCH_LIMIT,
    PROBE_TIMEOUT,
    PullRequest,
    RemoteReader,
    RemoteState,
)
from cboard2.remotecache import load as load_cache
from cboard2.remotecache import save as save_cache

if TYPE_CHECKING:
    from collections.abc import Sequence

    from conftest import RepoFactory

NOW = 1_800_000_000.0
"""A fixed clock, for the tests that only check rendering."""


def _now() -> float:
    """Real time, for the tests whose window has to contain a just-made commit."""
    return time.time()


def _board(root: Path, *, remote: bool = False) -> Board:
    config = Config(
        roots=(root,),
        max_depth=4,
        dormant=(),
        dormant_interval=4 * 3600.0,
        remote=remote,
        remote_interval=300.0,
        origin_colors=True,
        worktrees=True,
        worktree_limit=5,
    )
    return Board(config)


class _RecordingGh:
    """A gh runner that records every call and answers from a script.

    Keyed by gh subcommand, except that a ``review`` entry answers the
    review-requested search on its own; without one both searches share the
    ``search`` entry.
    """

    def __init__(self, answers: dict[str, str]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, args: Sequence[str]) -> str | None:
        self.calls.append(tuple(args))
        if args[0] == "search" and "--review-requested=@me" in args:
            return self.answers.get("review", self.answers.get("search"))
        return self.answers.get(args[0])


def _remote_board(
    root: Path,
    gh: _RecordingGh,
    *,
    cache: Path | None = None,
) -> Board:
    """Return a board whose remote reads go to ``gh`` instead of the network."""
    config = Config(
        roots=(root,),
        max_depth=4,
        dormant=(),
        dormant_interval=4 * 3600.0,
        remote=True,
        remote_interval=300.0,
        origin_colors=True,
        worktrees=True,
        worktree_limit=5,
    )
    reader = RemoteReader(
        300.0,
        gh=gh,
        load=None if cache is None else lambda: load_cache(cache),
        save=None if cache is None else (lambda cached: save_cache(cache, cached)),
    )
    return Board(config, remote=reader)


def test_ls_prints_a_row_per_repo(
    git_repo: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cmd_ls(_board(git_repo.parent), None, now=NOW) == 0

    lines = capsys.readouterr().out.splitlines()

    assert lines[0].split() == [
        "REPO",
        "BRANCH",
        "HEAD",
        "STATE",
        "AHEAD/BEHIND",
        "ACTIVE",
    ]
    assert len(lines) == 2
    assert git_repo.name in lines[1]
    assert "main" in lines[1]
    assert "clean" in lines[1]


def test_json_matches_ls_on_the_same_window(
    git_repo: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    board = _board(git_repo.parent)
    moment = _now()
    assert cmd_json(board, 3600.0, now=moment) == 0
    payload = json.loads(capsys.readouterr().out)

    assert cmd_ls(board, 3600.0, now=moment) == 0
    table = capsys.readouterr().out

    assert [entry["name"] for entry in payload] == [str(git_repo.name)]
    assert payload[0]["path"] == str(git_repo)
    assert payload[0]["branch"] == "main"
    assert payload[0]["readable"] is True
    assert payload[0]["name"] in table


def test_json_window_excludes_an_older_repo(
    git_repo: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cmd_json(_board(git_repo.parent), 3600.0, now=_now() + 86400 * 30) == 0

    assert json.loads(capsys.readouterr().out) == []


def test_busy_exits_zero_inside_the_window(git_repo: Path) -> None:
    assert cmd_busy(_board(git_repo.parent), 86400.0, now=_now()) == 0


def test_busy_exits_one_outside_the_window(git_repo: Path) -> None:
    assert cmd_busy(_board(git_repo.parent), 30.0, now=_now() + 86400 * 30) == 1


def test_dirty_and_ahead_columns_render(
    git_repo: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (git_repo / "tracked.txt").write_text("edited\n", encoding="utf-8")
    (git_repo / "loose.txt").write_text("new\n", encoding="utf-8")
    git(git_repo, "add", "loose.txt")

    assert cmd_ls(_board(git_repo.parent), None, now=NOW) == 0

    row = capsys.readouterr().out.splitlines()[1]

    assert "S1" in row
    assert "M1" in row


def test_a_long_name_does_not_break_the_columns(
    tree: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name in ("a", "a-name-long-enough-to-widen-the-first-column"):
        repo = tree / name
        repo.mkdir()
        git(repo, "init", "-b", "main", "-q")

    assert cmd_ls(_board(tree), None, now=NOW) == 0

    lines = capsys.readouterr().out.splitlines()
    starts = {
        line.index("unreadable" if "unreadable" in line else "main")
        for line in lines[1:]
    }

    assert len(starts) == 1


def test_unreadable_repo_is_labelled(tree: Path) -> None:
    (tree / "broken").mkdir()
    (tree / "broken" / ".git").mkdir()

    rows = _board(tree).refresh(now=NOW)

    assert format_table(rows, NOW).splitlines()[1].split()[1] == "unreadable"


@pytest.mark.parametrize("text", ["42", "30s", "5m", "2h", "1d"])
def test_since_accepts_every_duration_form(text: str) -> None:
    args = build_parser().parse_args(["ls", "--since", text])

    assert args.since > 0


def test_since_rejects_nonsense_with_a_usage_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        build_parser().parse_args(["ls", "--since", "5x"])

    assert exit_info.value.code == 2
    assert "--since" in capsys.readouterr().err


def test_a_bare_invocation_selects_the_dashboard() -> None:
    assert build_parser().parse_args([]).command is None


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (0.0, "just now"),
        (4.9, "just now"),
        (42.0, "42s ago"),
        (300.0, "5m ago"),
        (7200.0, "2h ago"),
        (172800.0, "2d ago"),
        (-10.0, "just now"),
    ],
)
def test_relative_renders_an_age(seconds: float, expected: str) -> None:
    assert relative(seconds) == expected


def _graphql(
    branch: str,
    oid: str,
    tip: str | None = None,
    checks: dict[str, str] | None = None,
    merged: int | None = None,
) -> str:
    """Build a one-repo answer, with ``tip`` as ``b0`` and ``checks`` as ``c<n>``.

    ``merged`` is the number of the PR that came off the asked-about branch,
    answered as ``m0``.
    """
    entry: dict[str, object] = {
        "defaultBranchRef": {"name": branch, "target": {"oid": oid}},
    }
    if tip is not None:
        entry["b0"] = {"target": {"oid": tip}}
    if merged is not None:
        entry["m0"] = {
            "nodes": [
                {
                    "number": merged,
                    "title": "A change",
                    "url": f"https://github.com/acme/repo/pull/{merged}",
                    "mergedAt": "2026-09-04T12:00:35Z",
                },
            ],
        }
    for alias, state in (checks or {}).items():
        entry[alias] = {
            "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": state}}}]},
        }
    return json.dumps({"data": {"r0": entry}})


def _search_pr(number: int, *, draft: bool = False) -> dict[str, object]:
    """Build one ``gh search prs`` result on ``acme/repo``."""
    return {
        "number": number,
        "title": f"Change {number}",
        "url": f"https://github.com/acme/repo/pull/{number}",
        "isDraft": draft,
        "updatedAt": "2026-09-04T12:00:35Z",
        "repository": {"name": "repo", "nameWithOwner": "acme/repo"},
    }


def test_bare_ls_leaves_the_remote_columns_out(
    git_repo: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    gh = _RecordingGh({})
    board = _remote_board(git_repo.parent, gh)

    assert cmd_ls(board, None, now=NOW) == 0

    header = capsys.readouterr().out.splitlines()[0].split()
    assert "REMOTE" not in header
    assert "PR" not in header
    assert gh.calls == []


def test_remote_flag_adds_the_two_columns(
    git_repo: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    git(git_repo, "remote", "add", "origin", "https://github.com/acme/repo.git")
    gh = _RecordingGh(
        {
            "api": _graphql("main", "f" * 40),
            "search": json.dumps(
                [
                    {
                        "number": 12,
                        "title": "A change",
                        "url": "https://github.com/acme/repo/pull/12",
                        "isDraft": True,
                        "updatedAt": "2026-09-04T12:00:35Z",
                        "repository": {
                            "name": "repo",
                            "nameWithOwner": "acme/repo",
                        },
                    },
                ],
            ),
        },
    )
    board = _remote_board(git_repo.parent, gh)
    board.rescan()
    assert board.read_remote(force=True) is True

    assert cmd_ls(board, None, now=NOW, remote=True) == 0

    lines = capsys.readouterr().out.splitlines()
    assert "REMOTE" in lines[0].split()
    assert "behind main" in lines[1]
    assert "1 (1 draft)" in lines[1]
    assert [args[0] for args in gh.calls] == ["search", "search", "api"]


def test_the_remote_column_names_a_branch_behind_its_origin_tip(
    git_repo: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    git(git_repo, "remote", "add", "origin", "https://github.com/acme/repo.git")
    git(git_repo, "checkout", "-q", "-b", "fix")
    gh = _RecordingGh({"api": _graphql("main", "f" * 40, "e" * 40), "search": "[]"})
    board = _remote_board(git_repo.parent, gh)
    board.rescan()
    assert board.read_remote(force=True) is True

    assert cmd_ls(board, None, now=NOW, remote=True) == 0

    assert "behind origin/fix" in capsys.readouterr().out.splitlines()[1]


def test_the_remote_column_reports_the_pr_that_merged_this_branch(
    git_repo: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    git(git_repo, "remote", "add", "origin", "https://github.com/acme/repo.git")
    git(git_repo, "checkout", "-q", "-b", "fix")
    gh = _RecordingGh(
        {"api": _graphql("main", "f" * 40, merged=12), "search": "[]"},
    )
    board = _remote_board(git_repo.parent, gh)
    board.rescan()
    assert board.read_remote(force=True) is True

    assert cmd_ls(board, None, now=NOW, remote=True) == 0

    assert "PR #12 merged" in capsys.readouterr().out.splitlines()[1]


def test_a_disabled_remote_config_makes_no_call(git_repo: Path) -> None:
    gh = _RecordingGh({})
    board = _board(git_repo.parent)
    board._remote = RemoteReader(gh=gh)  # noqa: SLF001 — _board() passes no RemoteReader to Board
    board.rescan()

    assert board.read_remote(force=True) is False
    assert gh.calls == []


def test_json_always_has_the_remote_object(
    git_repo: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cmd_json(_board(git_repo.parent), None, now=NOW) == 0

    rows = json.loads(capsys.readouterr().out)

    assert rows[0]["remote"] == {
        "origin": None,
        "slug": None,
        "default_branch": None,
        "default_sha": None,
        "default_answered": False,
        "behind_default": False,
        "origin_branch": None,
        "branch_sha": None,
        "branch_answered": False,
        "behind_branch": False,
        "branch_merged_pr": None,
        "prs_row": str(git_repo),
        "prs_answered": False,
        "prs": [],
        "prs_truncated": False,
        "review_prs_answered": False,
        "review_prs": [],
        "review_prs_truncated": False,
    }


def test_the_parser_defaults_both_remote_flags_off() -> None:
    parser = build_parser()

    args = parser.parse_args(["ls"])

    assert args.remote is False
    assert args.refresh is False
    assert parser.parse_args(["ls", "--refresh"]).refresh is True
    assert parser.parse_args(["busy"]).remote is False
    assert parser.parse_args(["busy"]).refresh is False


def test_a_warm_cache_serves_ls_remote_with_no_gh_call(
    git_repo: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    git(git_repo, "remote", "add", "origin", "https://github.com/acme/repo.git")
    cache = tmp_path / "remote.json"
    head = git(git_repo, "rev-parse", "HEAD").strip()

    first = _RecordingGh(
        {
            "api": _graphql("main", head),
            "search": json.dumps([]),
        },
    )
    board = _remote_board(git_repo.parent, first, cache=cache)
    assert board.read_remote() is True
    assert [args[0] for args in first.calls] == ["search", "search", "api"]

    second = _RecordingGh({})
    warm = _remote_board(git_repo.parent, second, cache=cache)

    assert warm.read_remote() is True
    assert second.calls == []
    assert cmd_ls(warm, None, now=NOW, remote=True) == 0

    lines = capsys.readouterr().out.splitlines()
    assert "REMOTE" in lines[0].split()
    assert "behind" not in lines[1]


def test_refresh_ignores_a_warm_cache(
    git_repo: Path,
    tmp_path: Path,
) -> None:
    git(git_repo, "remote", "add", "origin", "https://github.com/acme/repo.git")
    cache = tmp_path / "remote.json"
    head = git(git_repo, "rev-parse", "HEAD").strip()
    answers = {"api": _graphql("main", head), "search": json.dumps([])}

    board = _remote_board(git_repo.parent, _RecordingGh(answers), cache=cache)
    board.read_remote()

    forced = _RecordingGh(answers)
    again = _remote_board(git_repo.parent, forced, cache=cache)

    assert again.read_remote(force=True) is True
    assert [args[0] for args in forced.calls] == ["search", "search", "api"]


def test_a_pull_clears_behind_from_the_cache_alone(
    git_repo: Path,
    tmp_path: Path,
) -> None:
    """The cache stores the origin tip, never the derived behind marker."""
    git(git_repo, "remote", "add", "origin", "https://github.com/acme/repo.git")
    cache = tmp_path / "remote.json"
    ahead_sha = git(git_repo, "rev-parse", "HEAD").strip()

    # A read taken while local main was at the origin tip.
    (git_repo / "tracked.txt").write_text("two\n", encoding="utf-8")
    git(git_repo, "commit", "-qam", "Move main forward")
    moved = git(git_repo, "rev-parse", "HEAD").strip()
    gh = _RecordingGh({"api": _graphql("main", moved), "search": json.dumps([])})
    board = _remote_board(git_repo.parent, gh, cache=cache)
    board.read_remote()
    assert board.refresh(now=NOW)[0].remote.behind_default is False

    # Move local main back one commit, so the stored origin tip is ahead of it.
    git(git_repo, "reset", "-q", "--hard", ahead_sha)
    cold = _remote_board(git_repo.parent, _RecordingGh({}), cache=cache)

    assert cold.read_remote() is True
    assert cold.refresh(now=NOW)[0].remote.behind_default is True


def test_ls_and_json_name_the_repo_a_worktree_belongs_to(
    git_repo: Path,
    worktree: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    board = _board(git_repo.parent)

    assert cmd_ls(board, None, now=_now()) == 0
    printed = capsys.readouterr().out.splitlines()

    assert [line for line in printed if line.startswith(f"  ⑂ {worktree.name}")]
    assert [line for line in printed if line.startswith(git_repo.name)]

    assert cmd_json(board, None, now=_now()) == 0
    rows = {row["name"]: row for row in json.loads(capsys.readouterr().out)}

    assert rows[worktree.name]["worktree_of"] == str(git_repo / ".git")
    assert rows[worktree.name]["branch"] == "side"
    assert rows[git_repo.name]["worktree_of"] is None


def _dirty_row(
    *,
    operation: str = "none",
    unmerged: int = 0,
    unstaged: int = 0,
    stashed: int = 0,
) -> Row:
    """Build a row with no repo behind it, for the renderers alone."""
    state = RepoState(
        path=Path("/tmp/repo"),  # noqa: S108 — never touched, only rendered
        name="repo",
        dormant=False,
        readable=True,
        polled_at=NOW,
        branch="main",
        operation=operation,
        unmerged=unmerged,
        unstaged=unstaged,
        stashed=stashed,
    )
    return Row(state=state, moved_at=NOW)


def test_the_state_column_names_the_operation_in_progress_and_the_unmerged_paths() -> (
    None
):
    row = _dirty_row(operation="rebase", unmerged=2, unstaged=1)

    assert state_text(row) == "rebase U2 M1"


def test_the_state_column_shows_a_stash_on_a_clean_tree() -> None:
    assert state_text(_dirty_row(stashed=3)) == "stash 3"
    assert state_text(_dirty_row()) == "clean"


def test_json_has_the_conflict_operation_and_stash_fields(
    git_repo: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cmd_json(_board(git_repo.parent), None, now=NOW) == 0
    row = json.loads(capsys.readouterr().out)[0]

    assert row["unmerged"] == 0
    assert row["operation"] == "none"
    assert row["stashed"] == 0


def test_the_pr_column_separates_own_prs_from_the_review_requested_prs(
    git_repo: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    git(git_repo, "remote", "add", "origin", "https://github.com/acme/repo.git")
    head = git(git_repo, "rev-parse", "HEAD").strip()
    gh = _RecordingGh(
        {
            "api": _graphql("main", head),
            "search": json.dumps([_search_pr(4)]),
            "review": json.dumps([_search_pr(9), _search_pr(11)]),
        },
    )
    board = _remote_board(git_repo.parent, gh)
    assert board.read_remote(force=True) is True

    assert cmd_ls(board, None, now=NOW, remote=True) == 0
    lines = capsys.readouterr().out.splitlines()

    assert "1" in lines[1]
    assert "2 to review" in lines[1]


def test_the_pr_column_marks_a_failing_check(
    git_repo: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    git(git_repo, "remote", "add", "origin", "https://github.com/acme/repo.git")
    head = git(git_repo, "rev-parse", "HEAD").strip()
    gh = _RecordingGh(
        {
            "api": _graphql("main", head, checks={"c0": "FAILURE"}),
            "search": json.dumps([_search_pr(4)]),
            "review": json.dumps([]),
        },
    )
    board = _remote_board(git_repo.parent, gh)
    assert board.read_remote(force=True) is True

    assert cmd_ls(board, None, now=NOW, remote=True) == 0

    assert "1 ✗" in capsys.readouterr().out.splitlines()[1]


def test_busy_remote_exits_zero_for_a_repo_behind_with_no_local_activity(
    git_repo: Path,
    tmp_path: Path,
) -> None:
    git(git_repo, "remote", "add", "origin", "https://github.com/acme/repo.git")
    gh = _RecordingGh(
        {"api": _graphql("main", "f" * 40), "search": json.dumps([])},
    )
    board = _remote_board(git_repo.parent, gh, cache=tmp_path / "remote.json")
    assert board.read_remote(force=True) is True
    later = _now() + 86400 * 30

    assert cmd_busy(board, 30.0, now=later) == 1
    assert cmd_busy(board, 30.0, now=later, remote=True) == 0


def test_busy_remote_exits_zero_for_a_repo_with_an_open_pr(
    git_repo: Path,
    tmp_path: Path,
) -> None:
    git(git_repo, "remote", "add", "origin", "https://github.com/acme/repo.git")
    head = git(git_repo, "rev-parse", "HEAD").strip()
    gh = _RecordingGh(
        {
            "api": _graphql("main", head),
            "search": json.dumps([_search_pr(4)]),
            "review": json.dumps([]),
        },
    )
    board = _remote_board(git_repo.parent, gh, cache=tmp_path / "remote.json")
    assert board.read_remote(force=True) is True

    assert cmd_busy(board, 30.0, now=_now() + 86400 * 30, remote=True) == 0


def test_busy_remote_exits_one_when_nothing_is_waiting(
    git_repo: Path,
    tmp_path: Path,
) -> None:
    git(git_repo, "remote", "add", "origin", "https://github.com/acme/repo.git")
    head = git(git_repo, "rev-parse", "HEAD").strip()
    gh = _RecordingGh(
        {"api": _graphql("main", head), "search": json.dumps([])},
    )
    board = _remote_board(git_repo.parent, gh, cache=tmp_path / "remote.json")
    assert board.read_remote(force=True) is True

    assert cmd_busy(board, 30.0, now=_now() + 86400 * 30, remote=True) == 1


def test_busy_remote_reads_the_cache_without_invoking_gh(
    git_repo: Path,
    tmp_path: Path,
) -> None:
    git(git_repo, "remote", "add", "origin", "https://github.com/acme/repo.git")
    cache = tmp_path / "remote.json"
    first = _RecordingGh(
        {"api": _graphql("main", "f" * 40), "search": json.dumps([])},
    )
    assert _remote_board(git_repo.parent, first, cache=cache).read_remote() is True

    second = _RecordingGh({})
    warm = _remote_board(git_repo.parent, second, cache=cache)
    assert warm.read_remote() is True

    assert second.calls == []
    assert cmd_busy(warm, 30.0, now=_now() + 86400 * 30, remote=True) == 0


def test_busy_without_remote_keeps_todays_exit_codes(
    git_repo: Path,
    tmp_path: Path,
) -> None:
    git(git_repo, "remote", "add", "origin", "https://github.com/acme/repo.git")
    gh = _RecordingGh(
        {"api": _graphql("main", "f" * 40), "search": json.dumps([])},
    )
    board = _remote_board(git_repo.parent, gh, cache=tmp_path / "remote.json")
    assert board.read_remote(force=True) is True

    assert cmd_busy(board, 86400.0, now=_now()) == 0
    assert cmd_busy(board, 30.0, now=_now() + 86400 * 30) == 1


def test_busy_takes_the_two_remote_flags() -> None:
    parser = build_parser()

    assert parser.parse_args(["busy", "--remote"]).remote is True
    assert parser.parse_args(["busy", "--refresh"]).refresh is True


def test_json_limit_bounds_the_row_count(
    make_repo: RepoFactory,
    tree: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name in ("one", "two", "three"):
        make_repo(name)
    board = _board(tree)

    assert cmd_json(board, None, now=NOW) == 0
    assert len(json.loads(capsys.readouterr().out)) == 3

    assert cmd_json(board, None, now=NOW, limit=2) == 0

    assert len(json.loads(capsys.readouterr().out)) == 2


def test_the_limit_flag_defaults_off_and_rejects_zero(
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = build_parser()

    assert parser.parse_args(["json"]).limit is None
    assert parser.parse_args(["json", "--limit", "5"]).limit == 5

    with pytest.raises(SystemExit) as exit_info:
        parser.parse_args(["json", "--limit", "0"])

    assert exit_info.value.code == 2
    assert "--limit" in capsys.readouterr().err


def test_json_emits_a_family_pr_arrays_once(
    git_repo: Path,
    worktree: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    git(git_repo, "remote", "add", "origin", "https://github.com/acme/repo.git")
    head = git(git_repo, "rev-parse", "HEAD").strip()
    gh = _RecordingGh(
        {
            "api": _graphql("main", head),
            "search": json.dumps([_search_pr(4)]),
            "review": json.dumps([_search_pr(9)]),
        },
    )
    board = _remote_board(git_repo.parent, gh)
    assert board.read_remote(force=True) is True

    assert cmd_json(board, None, now=_now()) == 0
    rows = {row["name"]: row for row in json.loads(capsys.readouterr().out)}

    leader = rows[git_repo.name]["remote"]
    follower = rows[worktree.name]["remote"]

    assert leader["prs_row"] == str(git_repo)
    assert [pr["number"] for pr in leader["prs"]] == [4]
    assert [pr["number"] for pr in leader["review_prs"]] == [9]
    assert follower["prs_row"] == str(git_repo)
    assert follower["prs"] is None
    assert follower["review_prs"] is None
    assert follower["prs_answered"] is True


def _at_limit_row() -> Row:
    """Build a row whose own-PR search filled PR_SEARCH_LIMIT."""
    prs = tuple(
        PullRequest(
            number=number,
            title=f"Change {number}",
            url=f"https://github.com/acme/repo/pull/{number}",
            draft=False,
            updated_at=None,
        )
        for number in range(1, PR_SEARCH_LIMIT + 1)
    )
    state = RepoState(
        path=Path("/tmp/repo"),  # noqa: S108 — never touched, only rendered
        name="repo",
        dormant=False,
        readable=True,
        polled_at=NOW,
        branch="main",
    )
    remote = RemoteState(prs=prs, prs_answered=True, prs_truncated=True)
    return Row(state=state, moved_at=NOW, remote=remote)


def test_json_flags_a_pr_search_that_hit_the_limit() -> None:
    payload = json.loads(json.dumps(as_dict(_at_limit_row())))

    assert len(payload["remote"]["prs"]) == PR_SEARCH_LIMIT
    assert payload["remote"]["prs_truncated"] is True
    assert payload["remote"]["review_prs_truncated"] is False


def test_ls_notes_a_pr_search_that_hit_the_limit() -> None:
    lines = format_table([_at_limit_row()], NOW, remote=True).splitlines()

    assert f"{PR_SEARCH_LIMIT}-result limit" in lines[-1]
    assert len(lines) == 3


def test_ls_leaves_the_note_out_when_nothing_was_truncated() -> None:
    assert _TRUNCATED_NOTE not in format_table([_dirty_row()], NOW)


class _PullBoard(Board):
    """A board with fixed rows, which records whether the origins were read."""

    def __init__(self, rows: list[Row], *, remote: bool = True) -> None:
        super().__init__(_board(Path("/nowhere"), remote=remote).config)
        self.rows = rows
        self.forced: list[bool] = []
        self.probe_timeouts: list[float | None] = []

    def read_remote(
        self,
        *,
        force: bool = False,
        now: float | None = None,
        probe_timeout: float | None = None,
    ) -> bool:
        del now
        self.forced.append(force)
        self.probe_timeouts.append(probe_timeout)
        return True

    def refresh(
        self,
        *,
        force: bool = False,
        rescan: bool = False,
        now: float | None = None,
    ) -> list[Row]:
        del force, rescan, now
        assert self.forced, "the origins are read before the rows are taken"
        return self.rows


def _pull_row(
    name: str,
    *,
    behind: bool = True,
    answered: bool = True,
    origin: str | None = "git@example.invalid:o/r.git",
    main_git_dir: Path | None = None,
    checkout: str | None = None,
    unread_reason: str | None = None,
) -> Row:
    """Build a row behind on its default branch, or on ``checkout`` when it is set."""
    state = RepoState(
        path=Path("/nowhere") / name,
        name=name,
        dormant=False,
        readable=True,
        polled_at=NOW,
        branch=checkout or "main",
        main_git_dir=main_git_dir,
    )
    remote = RemoteState(
        origin=origin,
        default_branch="main" if answered else None,
        default_answered=answered,
        unread_reason=unread_reason,
        behind_default=behind and checkout is None,
        branch=checkout,
        branch_remote=checkout,
        behind_branch=behind and checkout is not None,
    )
    return Row(state=state, moved_at=NOW, remote=remote)


def _succeed(_job: PullJob) -> Outcome:
    return Outcome(ok=True, message="pulled 1 commit", branch="main")


def test_pull_prints_each_result_and_exits_one_after_a_failure(
    capsys: pytest.CaptureFixture[str],
) -> None:
    def run(job: PullJob) -> Outcome:
        if job.path.name == "bad":
            return Outcome(ok=False, message="fetch failed: no route")
        return _succeed(job)

    board = _PullBoard(
        [_pull_row("good-one"), _pull_row("bad"), _pull_row("current", behind=False)],
    )

    assert cmd_pull(board, run=run) == 1

    printed = capsys.readouterr()
    assert board.forced == [True]
    assert printed.out == "good-one  pulled 1 commit\n1 pulled, 1 failed\n"
    assert printed.err == "bad       failed: fetch failed: no route\n"


def test_pull_with_nothing_behind_prints_one_line(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rows = [
        _pull_row("current", behind=False),
        _pull_row("local", behind=False, answered=False, origin=None),
    ]

    assert cmd_pull(_PullBoard(rows), run=_succeed) == 0

    printed = capsys.readouterr()
    assert printed.out == "Nothing is behind its origin\n"
    assert printed.err == ""


def test_pull_names_the_origins_it_could_not_read(
    capsys: pytest.CaptureFixture[str],
) -> None:
    gone = _pull_row("gone", behind=False, answered=False)
    side = _pull_row(
        "side",
        behind=False,
        answered=False,
        main_git_dir=gone.state.family,
    )
    rows = [_pull_row("current", behind=False), gone, side]

    assert cmd_pull(_PullBoard(rows), run=_succeed) == 0

    printed = capsys.readouterr()
    assert printed.out == "Nothing to pull from the origins that were read\n"
    assert printed.err == "1 origin could not be read: gone\n"


def test_pull_prints_why_an_origin_could_not_be_read(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rows = [
        _pull_row("current", behind=False),
        _pull_row(
            "slow", behind=False, answered=False, unread_reason="timed out after 15s"
        ),
        _pull_row("unexplained", behind=False, answered=False),
    ]

    assert cmd_pull(_PullBoard(rows), run=_succeed) == 0

    err = capsys.readouterr().err
    assert err == (
        "2 origins could not be read: slow (timed out after 15s), unexplained\n"
    )


def test_pull_waits_longer_for_the_probes_than_the_dashboard() -> None:
    board = _PullBoard([_pull_row("current", behind=False)])

    assert cmd_pull(board, run=_succeed) == 0

    assert board.probe_timeouts == [LS_REMOTE_TIMEOUT]
    assert LS_REMOTE_TIMEOUT > PROBE_TIMEOUT


def test_pull_exits_one_when_no_origin_could_be_read(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rows = [_pull_row(f"r{n}", behind=False, answered=False) for n in range(7)]

    assert cmd_pull(_PullBoard(rows), run=_succeed) == 1

    err = capsys.readouterr().err
    assert err == "7 origins could not be read: r0, r1, r2, r3, r4 and 2 more\n"


def test_pull_with_remote_off_reads_nothing_and_exits_two(
    capsys: pytest.CaptureFixture[str],
) -> None:
    board = _PullBoard([_pull_row("one")], remote=False)

    assert cmd_pull(board, run=_succeed) == 2

    assert board.forced == []
    assert "remote is false" in capsys.readouterr().err


def test_pull_reports_an_exception_as_a_failed_pull(
    capsys: pytest.CaptureFixture[str],
) -> None:
    def run(_job: PullJob) -> Outcome:
        msg = "boom"
        raise RuntimeError(msg)

    assert cmd_pull(_PullBoard([_pull_row("one")]), run=run) == 1

    assert "one  failed: pull could not run: boom" in capsys.readouterr().err


def test_pull_runs_eight_repos_at_once_and_one_per_family(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The first eight slots go to eight families, though one family has three jobs."""
    main = _pull_row("main")
    trees = [
        _pull_row(name, main_git_dir=main.state.family, checkout=name)
        for name in ("t0", "t1")
    ]
    others = [_pull_row(f"r{n}") for n in range(9)]
    lock = threading.Lock()
    active: Counter[Path] = Counter()
    most: list[int] = []
    # Passes only when eight jobs run at once, and breaks after 5 s otherwise.
    first_eight = threading.Barrier(8)
    started: list[PullJob] = []

    def run(job: PullJob) -> Outcome:
        with lock:
            active[job.family] += 1
            most.append(active.total())
            assert active[job.family] == 1
            started.append(job)
            early = len(started) <= 8
        if early:
            first_eight.wait(timeout=5)
        time.sleep(0.01)
        with lock:
            active[job.family] -= 1
        return _succeed(job)

    assert cmd_pull(_PullBoard([main, *trees, *others]), run=run) == 0

    assert max(most) == 8
    assert len(started) == 12
    assert capsys.readouterr().out.endswith("12 pulled\n")


def test_ctrl_c_finishes_the_running_pulls_and_starts_no_other(
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = signal.getsignal(signal.SIGINT)
    first_eight = threading.Barrier(8)
    interrupted = threading.Event()

    def run(job: PullJob) -> Outcome:
        if first_eight.wait(timeout=5) == 0:
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0.2)
            interrupted.set()
        interrupted.wait(timeout=5)
        return _succeed(job)

    rows = [_pull_row(f"r{n}") for n in range(10)]

    assert cmd_pull(_PullBoard(rows), run=run) == 130

    printed = capsys.readouterr()
    assert printed.out.endswith("8 pulled\n")
    assert printed.err == "cboard: interrupted, 2 not started\n"
    assert signal.getsignal(signal.SIGINT) is before


def test_ctrl_c_during_the_remote_read_pulls_nothing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    board = _PullBoard([_pull_row("one")])

    def interrupt(**_kwargs: object) -> bool:
        raise KeyboardInterrupt

    monkeypatch.setattr(board, "read_remote", interrupt)

    assert cmd_pull(board, run=_succeed) == 130
    assert capsys.readouterr().err == "cboard: interrupted, nothing was pulled\n"


def test_the_pull_command_does_not_import_textual() -> None:
    code = (
        "import sys; from cboard2 import cli; "
        "cli.build_parser().parse_args(['pull']); "
        "sys.exit(any(m in sys.modules for m in ('textual', 'cboard2.tui')))"
    )

    done = subprocess.run([sys.executable, "-c", code], check=False)  # noqa: S603

    assert done.returncode == 0


def test_pull_names_the_diverged_branches_it_left_out(
    capsys: pytest.CaptureFixture[str],
) -> None:
    row = _pull_row("api", checkout="fix")
    row = replace(row, remote=replace(row.remote, diverged_branch=True))

    assert cmd_pull(_PullBoard([row]), run=_succeed) == 0
    assert capsys.readouterr().out == "Nothing to pull\n1 diverged, not pulled: api\n"


def test_pull_excludes_a_repo_with_its_worktrees(
    capsys: pytest.CaptureFixture[str],
) -> None:
    api = _pull_row("api")
    tree = _pull_row("api-fix", main_git_dir=api.state.family, checkout="fix")
    gone = _pull_row("gone", behind=False, answered=False)
    fork = _pull_row("fork", checkout="fix")
    fork = replace(fork, remote=replace(fork.remote, diverged_branch=True))
    board = _PullBoard([api, tree, gone, fork, _pull_row("other")])
    pulled: list[str] = []

    def run(job: PullJob) -> Outcome:
        pulled.append(job.path.name)
        return _succeed(job)

    assert cmd_pull(board, exclude=["api", "gone", "fork"], run=run) == 0

    printed = capsys.readouterr()
    assert pulled == ["other"]
    assert printed.out == "other  pulled 1 commit\n1 pulled\n"
    assert printed.err == ""


@pytest.mark.parametrize("name", ["api", "api-fix"])
def test_pull_excludes_a_family_by_any_of_its_names(name: str) -> None:
    """The repo of a worktree can be outside the roots, and then has no row."""
    git_dir = Path("/elsewhere/api/.git")
    rows = [
        _pull_row(tree, main_git_dir=git_dir, checkout=tree)
        for tree in ("api-fix", "api-new")
    ]
    pulled: list[PullJob] = []

    def run(job: PullJob) -> Outcome:
        pulled.append(job)
        return _succeed(job)

    assert cmd_pull(_PullBoard(rows), exclude=[name], run=run) == 0
    assert pulled == []


@pytest.mark.parametrize(("answered", "code"), [(True, 0), (False, 1)])
def test_pull_notes_an_excluded_name_that_matches_no_repo(
    capsys: pytest.CaptureFixture[str],
    *,
    answered: bool,
    code: int,
) -> None:
    board = _PullBoard([_pull_row("one", behind=answered, answered=answered)])

    assert cmd_pull(board, exclude=["absent"], run=_succeed) == code

    err = capsys.readouterr().err
    assert err.startswith("cboard: --exclude absent: no repo has this name\n")


def test_pull_exclude_can_be_given_more_than_once() -> None:
    parser = build_parser()

    args = parser.parse_args(["pull", "--exclude", "a b", "--exclude", "c"])

    assert args.exclude == ["a b", "c"]
    assert parser.parse_args(["pull"]).exclude == []
