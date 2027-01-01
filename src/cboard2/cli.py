"""Non-interactive subcommands: a table, JSON, an exit code, and a pull of every repo.

``ls``, ``json`` and ``busy`` only read, for tmux statuslines, watch-loops and shell
guards. ``pull`` is the only one that writes to a repo: it does what the dashboard's
``A`` key does. ``prune``, ``add`` and
``forget`` from changeboard have no counterpart here: there is no store to
prune, the walk replaces registration, and the ``dormant`` config key replaces
unregistration.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from functools import partial
from typing import TYPE_CHECKING, Protocol

from cboard2.board import Board
from cboard2.config import ConfigError, load_config
from cboard2.constants import PULL_MAX_WORKERS
from cboard2.discovery import main_name
from cboard2.duration import parse_duration
from cboard2.pull import Outcome, plan_pulls, run_job
from cboard2.remote import LS_REMOTE_TIMEOUT, PR_SEARCH_LIMIT, worst_checks
from cboard2.rowtext import (
    ahead_behind_text,
    branch_text,
    head_text,
    pr_text,
    relative,
    remote_text,
    state_text,
)
from cboard2.sshshare import SharedSshRunner

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from concurrent.futures import Future
    from pathlib import Path

    from cboard2.board import Row
    from cboard2.pull import PullJob
    from cboard2.remote import MergedPR, PullRequest, RemoteState

_BUSY_DEFAULT = 30.0
"""Seconds ``busy`` looks back over when no window is given."""

_TRUNCATED_NOTE = (
    f"Pull request search hit its {PR_SEARCH_LIMIT}-result limit; "
    "some pull requests are missing."
)
"""Printed under the table when a search dropped results."""

_UNREAD_NAMES = 5
"""Repos named when their origins could not be read; the rest are counted."""

_INTERRUPTED = 130
"""Exit code after Ctrl-C, as a shell reports it: 128 plus SIGINT's number."""

_HEADERS = ("REPO", "BRANCH", "HEAD", "STATE", "AHEAD/BEHIND", "ACTIVE")
_REMOTE_HEADERS = ("REMOTE", "PR")
"""Columns ``--remote`` adds, between AHEAD/BEHIND and ACTIVE."""


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments and run the requested subcommand.

    Opens the dashboard when there is none. ``argv`` defaults to the process
    arguments. Returns the exit code: 2 for an unusable config, 1 when ``busy``
    finds no busy repo, the codes of :func:`cmd_pull` for ``pull``, and 0 otherwise.
    """
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = load_config()
    except ConfigError as exc:
        sys.stderr.write(f"cboard: {exc}\n")
        return 2

    if args.command is None:
        from cboard2.app import launch  # noqa: PLC0415 — Textual costs ~0.2s to import

        return launch()

    board = Board(config)
    if args.command == "pull":
        return cmd_pull(
            board,
            exclude=args.exclude,
            run=partial(run_job, runner=SharedSshRunner()),
        )
    since: float | None = args.since
    remote = args.remote or args.refresh
    if remote:
        board.read_remote(force=args.refresh)
    if args.command == "busy":
        window = _BUSY_DEFAULT if since is None else since
        return cmd_busy(board, window, remote=remote)
    if args.command == "json":
        return cmd_json(board, since, limit=args.limit)
    return cmd_ls(board, since, remote=remote)


def duration(text: str) -> float:
    """Parse a ``--since`` value.

    Wrapped so argparse's usage error reads ``invalid duration value`` and not
    ``invalid parse_duration value``.
    """
    return parse_duration(text)


def row_limit(text: str) -> int:
    """Parse a ``--limit`` value, rejecting zero and below.

    Raises :class:`ValueError`, which argparse reports as a usage error.
    """
    value = int(text)
    if value < 1:
        msg = f"limit must be 1 or more: {text!r}"
        raise ValueError(msg)
    return value


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser. A bare ``cboard`` opens the dashboard."""
    parser = argparse.ArgumentParser(
        prog="cboard",
        description="Report the git state of every repo under the configured roots.",
    )
    sub = parser.add_subparsers(dest="command")

    for name, help_text in (
        ("ls", "print a table of repos, most recently active first"),
        ("json", "print the same rows as JSON"),
        ("busy", "exit 0 if any repo was active within the window"),
    ):
        child = sub.add_parser(name, help=help_text)
        child.add_argument(
            "--since",
            metavar="DUR",
            type=duration,
            help="only count repos active within this window, e.g. 30s, 5m, 2h, 1d",
        )
        child.add_argument(
            "--remote",
            action="store_true",
            help=(
                "also read whether a branch is behind its branch on origin and "
                "which pull requests are open, served from the cache when it is "
                "younger than remote_interval; without it no remote state is read"
            ),
        )
        child.add_argument(
            "--refresh",
            action="store_true",
            help=(
                "query GitHub and the origins now, ignoring the cache; implies --remote"
            ),
        )
        if name == "json":
            child.add_argument(
                "--limit",
                metavar="N",
                type=row_limit,
                help="print at most N rows; without it every row is printed",
            )
    pull = sub.add_parser(
        "pull",
        help="pull every repo that is behind its origin",
        description=(
            "Read the origins now and pull every repo that is behind, as the "
            "dashboard's A key does. No branch is checked out. Exits 0 when no pull "
            "failed, 1 when a pull failed or no origin could be read, and 2 when the "
            "config cannot be used or sets remote to false."
        ),
    )
    pull.add_argument(
        "--exclude",
        metavar="NAME",
        action="append",
        default=[],
        help=(
            "leave out the repo with this name and its worktrees; can be given "
            "more than once"
        ),
    )
    return parser


def cmd_ls(
    board: Board,
    since: float | None,
    *,
    now: float | None = None,
    remote: bool = False,
) -> int:
    """Print a fixed-width table of repos to stdout and return 0.

    ``since`` is a window in seconds before ``now``; None prints every repo.
    ``remote`` adds the remote columns and reads nothing itself.
    """
    moment = time.time() if now is None else now
    rows = _select(board, since, moment)
    sys.stdout.write(format_table(rows, moment, remote=remote) + "\n")
    return 0


def cmd_json(
    board: Board,
    since: float | None,
    *,
    now: float | None = None,
    limit: int | None = None,
) -> int:
    """Print the rows as JSON, one object per repo.

    The ``remote`` object is always present. Without ``--remote`` its
    ``default_answered`` and ``prs_answered`` read false, so a consumer parses
    one shape either way and can tell unknown from current.

    ``since`` is a window in seconds before ``now``; None prints every repo.
    ``limit`` keeps the first N rows, in :meth:`cboard2.board.Board.refresh` order.

    A family emits its PR arrays once: ``remote.prs_row`` names the path of the
    row that contains them, and ``remote.prs`` and ``remote.review_prs`` read
    null on every other row of that family. A repo with no worktrees names itself
    there and contains its own arrays.
    """
    moment = time.time() if now is None else now
    rows = _select(board, since, moment)
    if limit is not None:
        rows = rows[:limit]
    sys.stdout.write(json.dumps(_payload(rows), indent=2) + "\n")
    return 0


def _payload(rows: Sequence[Row]) -> list[dict[str, object]]:
    """Return the rows JSON-ready, with each family's PR arrays on one row.

    The ``prs_row`` is the first row of the family that is kept by the window
    and the limit, so a cut never leaves a row pointing at an absent one: the
    rows arrive grouped by family and a cut keeps a prefix.
    """
    prs_rows: dict[Path, str] = {}
    payload: list[dict[str, object]] = []
    for row in rows:
        prs_row = prs_rows.setdefault(row.state.family, str(row.state.path))
        payload.append(as_dict(row, prs_row=prs_row))
    return payload


def cmd_busy(
    board: Board,
    since: float,
    *,
    now: float | None = None,
    remote: bool = False,
) -> int:
    """Exit 0 when any repo is busy, 1 otherwise.

    Local activity in the ``since`` seconds before ``now`` always counts.
    ``remote`` adds the repos the last remote read found behind their origin or
    with a pull request open or review-requested, which a shell prompt checks
    precisely because they show no local activity.
    """
    moment = time.time() if now is None else now
    rows = board.refresh(now=moment)
    if any(row.active_at >= moment - since for row in rows):
        return 0
    if remote and any(waiting(row) for row in rows):
        return 0
    return 1


class JobRunner(Protocol):
    """Runs one pull job, as :func:`cboard2.pull.run_job` does."""

    def __call__(self, job: PullJob, /) -> Outcome:
        """Update the branches ``job`` names and return the outcome."""
        ...


def cmd_pull(
    board: Board,
    *,
    exclude: Sequence[str] = (),
    run: JobRunner = run_job,
) -> int:
    """Read the origins, pull every repo that is behind and print each result.

    Results are printed as they finish: a success to stdout, a failure to stderr.
    Returns 0 when no pull failed, 1 when one failed or when no origin could be read,
    2 when the config sets ``remote`` to false, and 130 after Ctrl-C.

    A repo named in ``exclude`` is left out with its worktrees: it is not pulled, not
    named in the output and does not affect the exit code. Its origin is still read,
    which fetches nothing. A name that matches no repo is noted on stderr.

    Nothing is read again afterwards. The cache stores the origins' tips and not the
    behind markers, so the next ``ls`` compares them with the branches pulled here.
    """
    if not board.config.remote:
        sys.stderr.write("cboard: pull reads the origins, and remote is false\n")
        return 2
    if sys.stderr.isatty():
        sys.stderr.write("Reading the origins…\n")
    try:
        # Longer than the dashboard waits: this read is not repeated.
        board.read_remote(force=True, probe_timeout=LS_REMOTE_TIMEOUT)
        rows = board.refresh()
    except KeyboardInterrupt:
        sys.stderr.write("cboard: interrupted, nothing was pulled\n")
        return _INTERRUPTED

    rows, unmatched = _leave_out(rows, exclude)
    for name in unmatched:
        sys.stderr.write(f"cboard: --exclude {name}: no repo has this name\n")
    jobs = plan_pulls(rows)
    labels = {row.state.path: row.state.label for row in rows}
    width = max((len(labels[job.path]) for job in jobs), default=0)
    failed = 0

    def report(job: PullJob, outcome: Outcome) -> None:
        nonlocal failed
        label = labels[job.path].ljust(width)
        if outcome.ok:
            _say(f"{label}  {outcome.message}")
            return
        failed += 1
        sys.stderr.write(f"{label}  failed: {outcome.message}\n")
        sys.stderr.flush()

    finished = _run_jobs(jobs, run, report)
    unread = _unread(rows)
    diverged = _diverged(rows)
    if finished:
        pulled = f"{finished - failed} pulled"
        _say(f"{pulled}, {failed} failed" if failed else pulled)
    elif unread:
        _say("Nothing to pull from the origins that were read")
    elif not jobs:
        _say("Nothing to pull" if diverged else "Nothing is behind its origin")
    if diverged:
        _say(f"{len(diverged)} diverged, not pulled: {', '.join(diverged)}")
    if unread:
        sys.stderr.write(f"{_unread_note(unread)}\n")
    if finished < len(jobs):
        sys.stderr.write(f"cboard: interrupted, {len(jobs) - finished} not started\n")
        return _INTERRUPTED
    none_read = bool(unread) and not any(row.remote.default_answered for row in rows)
    return 1 if failed or none_read else 0


def _leave_out(
    rows: Sequence[Row],
    names: Sequence[str],
) -> tuple[list[Row], list[str]]:
    """Return the rows outside the named families, and the names that matched none.

    A worktree matches by its repo's name too, because the repo itself can be
    outside the roots. Any match leaves out the whole family, which shares its refs.
    """
    families: set[Path] = set()
    unmatched = dict.fromkeys(names)
    for row in rows:
        state = row.state
        known = {state.name}
        if state.main_git_dir is not None:
            known.add(main_name(state.main_git_dir))
        matched = known.intersection(names)
        if matched:
            families.add(state.family)
        for name in matched:
            unmatched.pop(name, None)
    return [row for row in rows if row.state.family not in families], list(unmatched)


def _say(line: str) -> None:
    """Print ``line`` to stdout now, so a pipe gets each result as it finishes."""
    sys.stdout.write(f"{line}\n")
    sys.stdout.flush()


def _diverged(rows: Sequence[Row]) -> list[str]:
    """Return the label of each repo with a branch that was left out as diverged."""
    names: dict[Path, str] = {}
    for row in rows:
        if row.branch_diverged:
            names[row.state.path] = row.state.label
        elif row.default_diverged:
            names.setdefault(row.state.family, row.state.name)
    return list(names.values())


def _unread(rows: Sequence[Row]) -> list[str]:
    """Return each repo whose origin did not answer, with the reason where known.

    A repo with no origin is left out, and a repo and its worktrees, which share an
    origin, are named once.
    """
    names: dict[Path, str] = {}
    for row in rows:
        if row.remote.origin is not None and not row.remote.default_answered:
            reason = row.remote.unread_reason
            detail = f" ({reason})" if reason else ""
            names.setdefault(row.state.family, f"{row.state.name}{detail}")
    return list(names.values())


def _unread_note(names: Sequence[str]) -> str:
    """Name the repos whose origins could not be read, counting those past the limit."""
    count = f"{len(names)} origin{'' if len(names) == 1 else 's'} could not be read"
    more = len(names) - _UNREAD_NAMES
    listed = ", ".join(names[:_UNREAD_NAMES])
    return f"{count}: {listed}" + (f" and {more} more" if more > 0 else "")


def _run_jobs(
    jobs: Sequence[PullJob],
    run: JobRunner,
    report: Callable[[PullJob, Outcome], None],
) -> int:
    """Run the jobs, calling ``report`` as each finishes, and return how many ran.

    At most :data:`PULL_MAX_WORKERS` run at once and never two of one family. A job is
    given to the pool only when it can start, so one waiting for its family leaves
    the worker to another repo.

    Ctrl-C starts no further job and waits for the running ones. Its handler sets a
    flag instead of raising, so no started job is lost track of.
    """
    queue = list(jobs)
    running: dict[Future[Outcome], PullJob] = {}
    finished = 0
    stopped = threading.Event()
    previous = signal.signal(signal.SIGINT, lambda _signum, _frame: stopped.set())
    try:
        with ThreadPoolExecutor(max_workers=PULL_MAX_WORKERS) as pool:
            while running or (queue and not stopped.is_set()):
                if not stopped.is_set():
                    _start_jobs(queue, running, pool, run)
                done, _ = wait(running, return_when=FIRST_COMPLETED)
                for future in done:
                    report(running.pop(future), future.result())
                    finished += 1
    finally:
        signal.signal(signal.SIGINT, previous)
    return finished


def _start_jobs(
    queue: list[PullJob],
    running: dict[Future[Outcome], PullJob],
    pool: ThreadPoolExecutor,
    run: JobRunner,
) -> None:
    """Move jobs from ``queue`` to ``running`` while a worker and a family are free."""
    busy = {job.family for job in running.values()}
    for job in list(queue):
        if len(running) >= PULL_MAX_WORKERS:
            return
        if job.family in busy:
            continue
        busy.add(job.family)
        queue.remove(job)
        running[pool.submit(_attempt, run, job)] = job


def _attempt(run: JobRunner, job: PullJob) -> Outcome:
    """Run one job, returning an exception as a failed outcome."""
    try:
        return run(job)
    except Exception as exc:  # noqa: BLE001
        return Outcome(ok=False, message=f"pull could not run: {exc}")


def waiting(row: Row) -> bool:
    """Return True when the repo is behind its origin or has pull requests.

    Either branch behind its origin counts, and so does an open or a
    review-requested pull request.
    """
    remote = row.remote
    return bool(
        remote.behind_default
        or remote.behind_branch
        or remote.prs
        or remote.review_prs,
    )


def as_dict(row: Row, *, prs_row: str | None = None) -> dict[str, object]:
    """Return one row as JSON-ready fields.

    ``prs_row`` is the path of the row that contains this family's PR arrays, and
    defaults to this row's own path.
    """
    state = row.state
    return {
        "path": str(state.path),
        "name": state.name,
        "worktree_of": None if state.main_git_dir is None else str(state.main_git_dir),
        "dormant": state.dormant,
        "readable": state.readable,
        "branch": state.branch,
        "detached": state.detached,
        "head_sha": state.head_sha,
        "head_subject": state.head_subject,
        "head_time": state.head_time,
        "staged": state.staged,
        "unstaged": state.unstaged,
        "untracked": state.untracked,
        "unmerged": state.unmerged,
        "operation": state.operation,
        "stashed": state.stashed,
        "ahead": state.ahead,
        "behind": state.behind,
        "upstream": state.upstream,
        "last_edit": state.last_edit,
        "moved_at": row.moved_at,
        "active_at": row.active_at,
        "polled_at": state.polled_at,
        "remote": _remote_dict(row, prs_row or str(state.path)),
    }


def _remote_dict(row: Row, prs_row: str) -> dict[str, object]:
    """Return the remote fields for one row, JSON-ready.

    The PR arrays read null unless ``prs_row`` is this row's path: the worktrees
    of a repo share one remote state, and repeating it per row multiplied the payload
    by the size of the family.
    """
    remote = row.remote
    is_prs_row = prs_row == str(row.state.path)
    return {
        "origin": remote.origin,
        "slug": remote.slug,
        "default_branch": remote.default_branch,
        "default_sha": remote.default_sha,
        "default_answered": remote.default_answered,
        "behind_default": remote.behind_default,
        "origin_branch": remote.branch_remote,
        "branch_sha": remote.branch_sha,
        "branch_answered": remote.branch_answered,
        "behind_branch": remote.behind_branch,
        "branch_merged_pr": _merged_dict(remote.branch_merged_pr),
        "prs_row": prs_row,
        "prs_answered": remote.prs_answered,
        "prs": [_pr_dict(pr) for pr in remote.prs] if is_prs_row else None,
        "prs_truncated": _flag(remote, "prs_truncated"),
        "review_prs_answered": remote.review_prs_answered,
        "review_prs": [_pr_dict(pr) for pr in remote.review_prs]
        if is_prs_row
        else None,
        "review_prs_truncated": _flag(remote, "review_prs_truncated"),
    }


def truncated(row: Row) -> bool:
    """Return True when either pull request search dropped results at its limit."""
    return _flag(row.remote, "prs_truncated") or _flag(
        row.remote,
        "review_prs_truncated",
    )


def _flag(remote: RemoteState, name: str) -> bool:
    """Return the truncation flag called ``name`` as a bool."""
    return bool(getattr(remote, name, False))


def _merged_dict(pr: MergedPR | None) -> dict[str, object] | None:
    if pr is None:
        return None
    return {
        "number": pr.number,
        "title": pr.title,
        "url": pr.url,
        "merged_at": pr.merged_at,
    }


def _pr_dict(pr: PullRequest) -> dict[str, object]:
    return {
        "number": pr.number,
        "title": pr.title,
        "url": pr.url,
        "draft": pr.draft,
        "updated_at": pr.updated_at,
        "checks": pr.checks,
    }


def format_table(rows: Sequence[Row], now: float, *, remote: bool = False) -> str:
    """Render the rows as columns padded to their widest cell.

    ``remote`` adds the remote columns. They are left out otherwise
    because a bare ``ls`` makes no network call and would print a column of
    question marks.

    A pull request search that hit its limit adds a note under the table: the
    limit is on the search, not on one repo, so no column can show it.
    """
    headers = _HEADERS[:-1] + _REMOTE_HEADERS + _HEADERS[-1:] if remote else _HEADERS
    table = [headers, *(_cells(row, now, remote=remote) for row in rows)]
    widths = [max(len(cell[index]) for cell in table) for index in range(len(headers))]
    text = "\n".join(
        "  ".join(cell.ljust(widths[index]) for index, cell in enumerate(line)).rstrip()
        for line in table
    )
    if any(truncated(row) for row in rows):
        return f"{text}\n{_TRUNCATED_NOTE}"
    return text


def _cells(row: Row, now: float, *, remote: bool) -> tuple[str, ...]:
    """Return one row's cells, in the same order as the headers."""
    leading = (
        row.state.row_label,
        branch_text(row),
        head_text(row),
        state_text(row),
        ahead_behind_text(row),
    )
    middle = ()
    if remote:
        middle = (remote_text(row), pr_text(row, worst_checks(row.remote.prs)))
    return (*leading, *middle, relative(now - row.active_at))


def _select(board: Board, since: float | None, now: float) -> list[Row]:
    """Poll and return the rows inside the window, in the order the board has them."""
    rows = board.refresh(now=now)
    if since is None:
        return rows
    cutoff = now - since
    return [row for row in rows if row.active_at >= cutoff]
