"""The repo list and its current readings, shared by the CLI and the dashboard.

Ties the pieces together: :mod:`cboard2.config` says where to look,
:mod:`cboard2.discovery` finds the repos, :mod:`cboard2.gitstate` reads their
current state, :mod:`cboard2.activity` reads what happened in them and
:mod:`cboard2.remote` reads the commits and pull requests their origin has that
they do not.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from cboard2.activity import ActivityReader
from cboard2.discovery import discover, load_repos, repo_cache_path, save_repos
from cboard2.gitstate import Poller
from cboard2.remote import ORIGIN, UNKNOWN, RemoteReader
from cboard2.remotecache import cache_path
from cboard2.remotecache import load as load_cache
from cboard2.remotecache import save as save_cache

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from cboard2.activity import Entry
    from cboard2.config import Config
    from cboard2.discovery import Repo
    from cboard2.gitstate import RepoState
    from cboard2.remote import RemoteState

_READERS = 3
"""Readers a poll runs at once: the poller, the remote read and the reflogs."""

DEFAULT_FEED_LIMIT = 200
"""Activity entries returned by :meth:`Board.activity` unless asked otherwise."""

RESCAN_INTERVAL = 30.0
"""Seconds between walks of the roots, so a newly cloned or deleted repo is noticed.

The walk costs about 0.3s over ``~/git``, too much for every 2s poll and
cheap enough twice a minute. Doubles as the life of the stored repo list, so a
one-shot ``cboard ls`` reuses a walk another process ran within the rescan
interval.
"""


@dataclass(frozen=True, slots=True)
class Row:
    """One repo's current state, with when it was last active.

    ``moved_at`` is when HEAD last moved, in unix seconds, or None when the repo has
    no reflog entries.
    """

    state: RepoState
    moved_at: float | None
    remote: RemoteState = UNKNOWN
    """What the last remote read returned, or :data:`cboard2.remote.UNKNOWN`.

    Defaulted because a caller testing a renderer has no remote state to supply.
    """

    active_at: float = field(init=False)
    """Newest of the last HEAD movement and the last working-tree edit.

    Falls back to HEAD's commit time, which is all a repo has when its reflog
    is disabled and its tree is clean. Computed once here because a sort, a
    filter and the renderers read it within one pass over the same frozen row.
    """

    def __post_init__(self) -> None:
        recorded = [
            at for at in (self.moved_at, self.state.last_edit) if at is not None
        ]
        newest = max(recorded) if recorded else float(self.state.head_time or 0)
        object.__setattr__(self, "active_at", newest)

    @property
    def branch_diverged(self) -> bool:
        """Whether the checked-out branch is behind and has commits of its own.

        No fast-forward can update such a branch. While the origin's tip is not in
        the local repo, commits ahead of the upstream are what says so.
        """
        remote, state = self.remote, self.state
        if not remote.behind_branch:
            return False
        tracked = state.upstream == f"{ORIGIN}/{remote.branch_remote}"
        return remote.diverged_branch or (tracked and state.ahead > 0)

    @property
    def default_diverged(self) -> bool:
        """Whether the default branch is behind and a pull here cannot update it.

        A pull rebases a checked-out default branch when the working tree has no
        changes, so commits of its own do not stop it there.
        """
        remote, state = self.remote, self.state
        if not remote.behind_default:
            return False
        if state.branch is None or state.branch != remote.default_branch:
            return remote.diverged_default
        if not (state.staged or state.unstaged or state.unmerged):
            return False
        tracked = state.upstream == f"{ORIGIN}/{remote.default_branch}"
        return remote.diverged_default or (tracked and state.ahead > 0)


class Board:
    """Stores the repo list and the readers, so callers refresh rather than rebuild."""

    def __init__(
        self,
        config: Config,
        *,
        poller: Poller | None = None,
        reader: ActivityReader | None = None,
        remote: RemoteReader | None = None,
    ) -> None:
        self.config = config
        self._poller = poller or Poller(config.dormant_interval)
        self._reader = reader or ActivityReader()
        self._remote = remote or _default_reader(config)
        self._repos: list[Repo] = []
        self._by_path: dict[Path, Repo] = {}
        self._scanned_at: float | None = None
        self._scan_lock = threading.Lock()
        self._scans = 0

    @property
    def repos(self) -> list[Repo]:
        """The repos found by the last walk."""
        return self._repos

    def rescan(self, *, now: float | None = None) -> list[Repo]:
        """Walk the roots again and drop readings for repos that went away.

        Stores the new repo list on disk and returns it. A call that arrives while
        another walk is running returns that walk's list instead.
        """
        return self._scan(time.time() if now is None else now, stored=False)

    def _scan(self, moment: float, *, stored: bool) -> list[Repo]:
        """Take a fresh repo list, from the stored repo list when ``stored`` allows it.

        A caller that arrives while a walk is running waits for it and takes
        its result. The dashboard starts its poll thread and its remote thread
        moments apart and both walk on the first poll, so without this the
        roots are walked twice at once.
        """
        scans_before = self._scans
        with self._scan_lock:
            if self._scans > scans_before:
                return self._repos
            target = repo_cache_path()
            found = (
                load_repos(target, self.config, moment, RESCAN_INTERVAL)
                if stored
                else None
            )
            if found is None:
                found = discover(self.config)
                save_repos(target, self.config, found, moment)
            self._adopt(found, moment)
            self._scans += 1
            return self._repos

    def _adopt(self, repos: list[Repo], moment: float) -> None:
        """Take ``repos`` as the current list and drop readings for what went away."""
        self._repos = repos
        self._by_path = {repo.path: repo for repo in repos}
        self._scanned_at = moment
        self._reader.forget_absent(repos)
        self._remote.forget_absent(repos)

    def refresh(
        self,
        *,
        force: bool = False,
        rescan: bool = False,
        now: float | None = None,
    ) -> list[Row]:
        """Poll every due repo and return the rows, most recently active family first.

        ``force`` polls dormant repos too. ``rescan`` (the ``r`` key) walks the roots
        now; without it the repo list is taken on the first call and then once per
        :data:`RESCAN_INTERVAL`. Only the first call may take the list another
        process stored; every later one walks.

        The remote state is re-derived against the local refs here, never re-fetched.

        The readers run at once: none of them reads another's answer, and each spends
        its time waiting on git subprocesses.
        """
        moment = time.time() if now is None else now
        if rescan:
            self.rescan(now=moment)
        elif self._due_for_scan(moment):
            self._scan(moment, stored=self._scanned_at is None)
        repos = self._repos
        with ThreadPoolExecutor(max_workers=_READERS) as pool:
            states_at = pool.submit(self._poller.poll, repos, now=now, force=force)
            local_at = pool.submit(self._remote.refresh_local, repos)
            primed_at = pool.submit(self._reader.prime, repos)
            states = states_at.result()
            local_at.result()
            primed_at.result()
        rows = [
            Row(
                state=state,
                moved_at=self._reader.latest(self._by_path[state.path]),
                remote=self._remote.cached(state.path),
            )
            for state in states
        ]
        rows.sort(key=lambda row: row.active_at, reverse=True)
        return group_families(rows)

    def _due_for_scan(self, moment: float) -> bool:
        """Return True on the first call, then once per :data:`RESCAN_INTERVAL`."""
        if self._scanned_at is None:
            return True
        return (moment - self._scanned_at) >= RESCAN_INTERVAL

    def read_remote(
        self,
        *,
        force: bool = False,
        now: float | None = None,
        probe_timeout: float | None = None,
    ) -> bool:
        """Bring the remote state up to date, and report whether a read ran or loaded.

        Kept out of :meth:`refresh` because a remote read takes seconds and a poll a
        fraction of one, so the dashboard runs this in its own worker.

        Loads the stored read first. One younger than ``remote_interval`` skips the
        network, unless ``force`` is set.

        Takes the repo list first when there is none yet. The dashboard starts this
        worker alongside its first poll, and with an empty list the worker would wait
        out its whole remote interval before trying again.

        ``probe_timeout`` is passed to :meth:`RemoteReader.read`.

        Returns False without doing anything when the config sets ``remote`` to
        false, also with ``force``.
        """
        if not self.config.remote:
            return False
        moment = time.time() if now is None else now
        if not self._repos:
            self._scan(moment, stored=self._scanned_at is None)
        primed = self._remote.prime(self._repos)
        read = self._remote.read(
            self._repos, moment, force=force, probe_timeout=probe_timeout
        )
        return read or primed

    @property
    def remote_read_at(self) -> float | None:
        """When the last remote read started, or None before the first one."""
        return self._remote.read_at

    def activity(
        self,
        *,
        since: float | None = None,
        limit: int = DEFAULT_FEED_LIMIT,
    ) -> list[Entry]:
        """Return the merged cross-repo activity feed, newest first.

        ``since`` is a unix time that drops older entries, and ``limit`` caps the
        merged result.
        """
        return self._reader.feed(self._repos, since=since, limit=limit)

    def entries(self, path: Path, *, limit: int) -> list[Entry]:
        """Return one repo's reflog entries, newest first.

        Reads that repo alone, where :meth:`activity` merges every repo's reflog. A
        path not in the repo list has no entries.
        """
        repo = self._by_path.get(path)
        if repo is None:
            return []
        return self._reader.entries(repo)[:limit]


def group_families(rows: Sequence[Row]) -> list[Row]:
    """Reorder ``rows`` so a repo and its worktrees stay together.

    The rows arrive in whatever order a sort left them. A family is placed
    where its best-placed member was, the repo is its first row, and the
    worktrees keep the order they had — a worktree row shows a directory name
    and nothing else, so the repo has to be the row above it.
    """
    grouped: dict[Path, list[Row]] = {}
    for row in rows:
        grouped.setdefault(row.state.family, []).append(row)
    return [row for group in grouped.values() for row in _repo_first(group)]


def _repo_first(group: list[Row]) -> list[Row]:
    """Put the repo above its worktrees, keeping the worktrees' own order."""
    if len(group) == 1:
        return group
    repos = [row for row in group if row.state.main_git_dir is None]
    worktrees = [row for row in group if row.state.main_git_dir is not None]
    return repos + worktrees


def _default_reader(config: Config) -> RemoteReader:
    """Return a reader wired to the cache file on disk."""
    target = cache_path()
    return RemoteReader(
        config.remote_interval,
        load=lambda: load_cache(target),
        save=lambda cached: save_cache(target, cached),
    )
