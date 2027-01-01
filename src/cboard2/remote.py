"""Read each repo's default branch, checked-out branch and pull requests at the origin.

``git status --porcelain=v2 --branch`` reports ``behind`` against the local
remote-tracking ref, so it stays at zero until something fetches. This module asks
the origin directly instead, and never fetches: a poll that rewrote
``refs/remotes/origin/*`` under the user would change what their next ``git log``
shows.

One remote read makes these network calls:

1. A ``gh search prs`` call for the open pull requests the user authored, anywhere,
   and one for the review-requested ones. They finish before the query, which needs
   their PR numbers.
2. A GraphQL query per :data:`BATCH_SIZE` repos, for each repo's default branch and
   its tip, the tip and the merged pull request of each checked-out branch, and the
   checks rollup of every PR the searches found on a repo in the repo list.
3. One ``git ls-remote --symref origin HEAD`` per origin that is not on github.com,
   with the same branches named as extra refs. It reads refs and writes none.

Measured on the author's machine: 66 repos in one query took 4.4s, against 1.7s per
repo for ``git ls-remote`` — which is why the query is batched and why the read runs
on ``remote_interval`` rather than on every 2-second poll.

:func:`target_branch` decides which origin branch a checkout is compared against.

:meth:`RemoteReader.read` makes those calls once per ``remote_interval``.
:meth:`RemoteReader.refresh_local` recomputes the behind markers from the local refs
on every poll, so a pull clears them before the next remote read.

A missing ``gh``, an expired token, an unreachable host and a repo that was deleted
upstream all leave the row unknown, rather than reading as current.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from datetime import datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, cast

from cboard2.constants import REMOTE_MAX_WORKERS
from cboard2.gitstate import run_git

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence
    from pathlib import Path

    from cboard2.discovery import Repo
    from cboard2.gitstate import GitRunner

    type GhRunner = Callable[[Sequence[str]], str | None]
    type CacheLoader = Callable[[], Cached | None]
    type CacheSaver = Callable[[Cached], bool]
    type _Patch = Callable[[RemoteState], RemoteState]
    """A pending edit to one repo's state that sets fields rather than replacing
    the whole state.

    Applied to whatever state is current when the patch is applied, so a remote
    read that finished while the patch was being computed keeps its answers.
    """

    type _Chunk = tuple[
        dict[str, tuple[str, str]],
        dict[str, dict[str, str]],
        dict[str, dict[int, str]],
        dict[str, dict[str, MergedPR]],
    ]
    """One chunk's answers: its defaults, its branch tips, its checks states and
    the merged pull request of each branch it asked about."""

GH_TIMEOUT = 30.0
"""Seconds before a gh call is abandoned and its repos left unknown."""

LS_REMOTE_TIMEOUT = 15.0
"""Seconds before an ls-remote is killed.

Longer than the 5s cap on a local git call, because this one waits on a host
and an ssh handshake before git says anything. The dashboard's read stops waiting for
it earlier, at :data:`PROBE_TIMEOUT`.
"""

DEFAULT_REMOTE_INTERVAL = 300.0
"""Seconds between remote reads.

Every repo's default branch moves on someone else's schedule, so reading it
faster than this buys nothing.
"""

PROBE_TIMEOUT = 5.0
"""Default seconds a batch of ls-remote probes gets before stragglers are dropped.

One unreachable origin would otherwise block the batch for the full
:data:`LS_REMOTE_TIMEOUT`, and its repo reads unknown either way.
"""

ANCESTRY_LIMIT = 512
"""Memoized merge-base answers kept, oldest dropped first.

One entry per (family, local sha, remote sha). A repo that stays behind and
keeps advancing adds one per read, so a dashboard left open for days needs a
ceiling here.
"""

_READ_PHASES = 4
"""Phases of a read that run at once: the origin URLs, the local refs, two searches."""

REF_STAT_CAP = 400
"""Ref files a family's ref mark may stat before it gives up.

A family over the cap is read on every poll instead of only when its ref mark
changes. A missed ref change would leave a behind marker up that the user has
already pulled away, which costs more than the subprocess the ref mark saves.
"""

BATCH_SIZE = 30
"""Repos per GraphQL query, run as one batch across the pool."""

PR_SEARCH_LIMIT = 100
"""Open pull requests the search returns.

A user past this has some dropped. The search sets no sort, so GitHub picks which.
"""

ORIGIN = "origin"
"""The one remote this module reads. A branch tracking another is left alone."""

_ORIGIN_ARGS = ("remote", "get-url", "origin")
_LS_REMOTE_ARGS = ("ls-remote", "--symref", "origin", "HEAD")
_WORKTREES_ARGS = ("worktree", "list", "--porcelain")
_HEADS_ARGS = (
    "for-each-ref",
    "refs/heads",
    (
        "--format=%(refname:short)%09%(objectname)"
        "%09%(upstream:remotename)%09%(upstream:remoteref)"
    ),
)

_PR_SEARCH_FIELDS = "number,title,isDraft,repository,url,updatedAt"

_PR_SEARCH_ARGS = (
    "search",
    "prs",
    "--author=@me",
    "--state=open",
    "--json",
    _PR_SEARCH_FIELDS,
    "--limit",
    str(PR_SEARCH_LIMIT),
)

_REVIEW_SEARCH_ARGS = (
    "search",
    "prs",
    "--review-requested=@me",
    "--state=open",
    "--json",
    _PR_SEARCH_FIELDS,
    "--limit",
    str(PR_SEARCH_LIMIT),
)

CHECKS_UNKNOWN = "unknown"
CHECKS_NONE = "none"
CHECKS_PASSING = "passing"
CHECKS_FAILING = "failing"
CHECKS_PENDING = "pending"

_ROLLUP_STATES = MappingProxyType(
    {
        "SUCCESS": CHECKS_PASSING,
        "FAILURE": CHECKS_FAILING,
        "ERROR": CHECKS_FAILING,
        "PENDING": CHECKS_PENDING,
        "EXPECTED": CHECKS_PENDING,
    },
)
"""GitHub's ``statusCheckRollup`` states, mapped to ``CHECKS_*`` values.

A PR whose head commit has no rollup reads :data:`CHECKS_NONE` — no checks are
configured — which is a different answer from :data:`CHECKS_UNKNOWN`, where the
query returned nothing for it.
"""

_CHECKS_ORDER = (CHECKS_FAILING, CHECKS_PENDING, CHECKS_PASSING, CHECKS_NONE)
"""Rollup states from the one worth acting on first to the one worth ignoring."""

_CHECKS_MARKS = MappingProxyType(
    {
        CHECKS_PASSING: "✓",
        CHECKS_FAILING: "✗",
        CHECKS_PENDING: "•",
    },
)
"""The glyph each state shows in a table cell. A state not listed shows nothing."""

_SLUG_PATTERN = re.compile(
    r"github\.com[:/]+(?P<owner>[A-Za-z0-9._-]+)/(?P<name>[A-Za-z0-9._-]+?)"
    r"(?:\.git)?/?$",
)
"""Origin URLs this module can name a GitHub repo from.

The charset is the one GitHub allows in an owner or repo name, which also keeps
a hostile remote URL from reaching the GraphQL query it is interpolated into.
An enterprise host does not match, so its repos are read with ``git ls-remote`` and
report no pull requests.
"""

_URL_PATTERN = re.compile(
    r"^[A-Za-z][A-Za-z0-9+.-]*://(?:[^/@]+@)?(?P<host>[^/:]+)(?::\d+)?/(?P<path>.*)$",
)
"""Origin URLs written with a scheme, whose host and path :func:`origin_key` reads."""

_SCP_PATTERN = re.compile(r"^(?:[^/@]+@)?(?P<host>[^/:]+):(?P<path>.*)$")
"""The scp-like form ``git@host:owner/repo.git``, which git takes without a scheme."""

LOCAL_ORIGIN = "local"
"""The key :func:`origin_key` gives an origin that is a path rather than a host."""


@dataclass(frozen=True, slots=True)
class PullRequest:
    """One open pull request the user authored or was asked to review.

    ``updated_at`` is in unix seconds, or None when gh gave no usable time.
    """

    number: int
    title: str
    url: str
    draft: bool
    updated_at: float | None
    checks: str = CHECKS_UNKNOWN
    """The head commit's checks rollup, as one of the ``CHECKS_*`` values.

    Filled by the GraphQL query, not by the search that found the PR, so a
    failed query leaves it :data:`CHECKS_UNKNOWN` with the PR still listed.
    """


@dataclass(frozen=True, slots=True)
class MergedPR:
    """A merged pull request whose head branch is checked out here.

    Found by head branch name rather than by author, so a branch someone else
    merged for the user reports too. ``merged_at`` is in unix seconds, or None when
    gh gave no usable time.
    """

    number: int
    title: str
    url: str
    merged_at: float | None = None


def worst_checks(prs: Sequence[PullRequest]) -> str:
    """Return the state of the PR most worth looking at among ``prs``.

    A failing PR outranks a pending one and a pending one a passing one, so one
    cell can show the state of a repo with several. No pull requests at all reads
    :data:`CHECKS_UNKNOWN`.
    """
    states = {pr.checks for pr in prs}
    return next((state for state in _CHECKS_ORDER if state in states), CHECKS_UNKNOWN)


def checks_mark(state: str) -> str:
    """Return the glyph for a checks state, or "" where there is nothing to say."""
    return _CHECKS_MARKS.get(state, "")


@dataclass(frozen=True, slots=True)
class RemoteState:
    """What the last remote read established about one repo.

    The ``default_answered`` and ``prs_answered`` flags are separate because
    the calls behind them fail separately: an expired token blanks both, a repo
    deleted upstream blanks only its default branch.
    """

    origin: str | None = None
    """The origin URL. ``slug`` is set only when it names a github.com repo."""

    slug: str | None = None
    default_branch: str | None = None
    default_sha: str | None = None
    default_answered: bool = False
    unread_reason: str | None = None
    """Why an origin outside github.com did not answer, or None when it did.

    None for a github.com origin too, and for a state built from the stored read.
    """

    prs: tuple[PullRequest, ...] = ()
    prs_answered: bool = False
    review_prs: tuple[PullRequest, ...] = ()
    """Review-requested pull requests open on this repo."""

    review_prs_answered: bool = False
    """Whether the review search succeeded. Separate from ``prs_answered``: the two
    searches fail separately, and an empty result is a real answer for either."""

    prs_truncated: bool = False
    """Whether the authored search hit :data:`PR_SEARCH_LIMIT` and dropped some.

    The result count is the only signal gh gives, so a user with exactly that
    many open pull requests reads as truncated too.
    """

    review_prs_truncated: bool = False
    """The same for the search that found the review-requested pull requests."""

    behind_default: bool = False
    """Whether the origin tip is missing from the local default branch.

    :meth:`RemoteReader.refresh_local` recomputes it on every poll.
    """

    branch: str | None = None
    """The branch checked out here when the ``branch_*`` fields were last set.

    Compared with the current checkout on every poll. A poll that finds another
    branch checked out sets this to it and clears those fields and
    ``behind_branch``, because they were about the branch that was here before.
    """

    branch_remote: str | None = None
    """The branch on ``origin`` ``branch`` was compared against, if any.

    None when the checkout is detached, tracks another remote, or is the
    default branch — that last one is ``behind_default``'s question already.
    """

    branch_sha: str | None = None
    """The origin's tip of ``branch_remote``, or None when it has no such branch."""

    branch_answered: bool = False
    """Whether the read reached an origin that could answer about ``branch``."""

    behind_branch: bool = False
    """Whether the origin's tip of ``branch_remote`` is missing from ``branch``.

    Derived from the local refs on the same clock as ``behind_default``.
    """

    diverged_default: bool = False
    """Whether the local default branch is behind and has commits of its own.

    False as well while the origin's tip is not in the local repo, where git cannot
    compare the two. Any fetch brings the tip in.
    """

    diverged_branch: bool = False
    """The same for the checked-out branch and ``branch_remote``."""

    branch_merged_pr: MergedPR | None = None
    """The merged pull request that came off ``branch_remote``, if there is one.

    None where no merged PR names that branch, where the checkout is the
    default branch, and where no read reached the origin.
    """

    @property
    def draft_count(self) -> int:
        """How many of the open pull requests are drafts."""
        return sum(1 for pr in self.prs if pr.draft)


UNKNOWN = RemoteState()
"""The state of a repo no remote read has covered yet."""

_NO_DEFAULTS: Mapping[str, tuple[str, str]] = MappingProxyType({})
_NO_BRANCHES: Mapping[str, Mapping[str, str]] = MappingProxyType({})
_NO_PRS: Mapping[str, tuple[PullRequest, ...]] = MappingProxyType({})
"""Empty defaults for :class:`Cached`, immutable so the dataclass accepts them."""

_NO_MERGED: Mapping[str, Mapping[str, MergedPR]] = MappingProxyType({})
"""No merged pull request for any branch, for a read that reached no origin."""

_NO_CHECKS: Mapping[str, Sequence[int]] = MappingProxyType({})
"""No pull requests to ask about, for a read whose searches both failed."""


@dataclass(frozen=True, slots=True)
class Cached:
    """One remote read, in the shape written to the cache file for the next process.

    Only what the network decided. The two behind markers are absent on
    purpose: they come from the local refs, so a stored copy would keep
    reporting ``behind main`` after a pull.
    """

    read_at: float
    defaults: Mapping[str, tuple[str, str]] = _NO_DEFAULTS
    """Slug, or origin URL off GitHub, to its default branch name and tip sha."""

    branches: Mapping[str, Mapping[str, str]] = _NO_BRANCHES
    """Slug, or origin URL off GitHub, to the tip of each branch asked about.

    Stored so a restart inside the remote interval still has the origin tip of
    the checked-out branch, rather than waiting out the interval with the column
    blank.
    """

    prs: Mapping[str, tuple[PullRequest, ...]] = _NO_PRS
    prs_answered: bool = False
    """Whether the search that produced ``prs`` succeeded, even with no results."""

    review_prs: Mapping[str, tuple[PullRequest, ...]] = _NO_PRS
    review_prs_answered: bool = False
    """The same pair for the review-requested pull requests."""

    prs_truncated: bool = False
    review_prs_truncated: bool = False
    """Whether each search hit :data:`PR_SEARCH_LIMIT`.

    Stored so a restart inside the remote interval still reports the list as short.
    """

    merged: Mapping[str, Mapping[str, MergedPR]] = _NO_MERGED
    """Slug to the merged PR of each branch the read asked about by name.

    A merged PR stays merged, so a stored answer is as good as a fresh one
    until the checkout moves.
    """


def run_gh(args: Sequence[str]) -> str | None:
    """Run one gh command and return stdout, or None when there is none.

    The exit code is deliberately ignored. A batched query naming one repo that
    was deleted upstream exits non-zero with the answers for the other repos still
    on stdout, and discarding that would blank every row in the batch.
    """
    if shutil.which("gh") is None:
        return None
    try:
        result = subprocess.run(  # noqa: S603
            ["gh", *args],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None


class LsRemoteError(Exception):
    """An origin did not answer. The message is the reason, without credentials."""


_USERINFO = re.compile(r"(\w+://)[^/\s']*@")
"""The user and password in a URL that git repeats in an error."""


def ls_remote_complaint(err: str) -> str:
    """Return the line of git's stderr that says why an origin did not answer.

    Over ssh, git's own ``fatal:`` line says only that it could not read from the
    remote. The reason is the last line ssh or the server printed before it.
    """
    before = ""
    for raw in err.splitlines():
        line = _USERINFO.sub(r"\1", raw.removeprefix("remote:").strip())
        if line.startswith("fatal: "):
            reason = line.removeprefix("fatal: ")
            if before and reason.startswith("Could not read from remote repository"):
                return before
            return reason
        # A server can print a ruler of "=" around its message.
        if any(char.isalnum() for char in line):
            before = line
    return before or "git gave no reason"


def _timed_out(seconds: float) -> str:
    """Return the reason for an origin that did not answer within ``seconds``."""
    return f"timed out after {seconds:g}s"


def run_ls_remote(root: Path, args: Sequence[str]) -> str:
    """Run one git call that connects to a remote and return stdout.

    Raises :class:`LsRemoteError` with the reason when the call fails.

    The environment makes every credential prompt fail rather than wait: a
    worker blocked on a passphrase keeps the read running until its timeout.
    """
    ssh = os.environ.get("GIT_SSH_COMMAND", "ssh")
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_SSH_COMMAND": f"{ssh} -o BatchMode=yes",
    }
    try:
        result = subprocess.run(  # noqa: S603
            ["git", "--no-optional-locks", "-C", str(root), *args],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=LS_REMOTE_TIMEOUT,
            check=False,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise LsRemoteError(_timed_out(LS_REMOTE_TIMEOUT)) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        msg = f"git could not run: {exc}"
        raise LsRemoteError(msg) from exc
    if result.returncode != 0:
        raise LsRemoteError(ls_remote_complaint(result.stderr))
    return result.stdout


def leaders(repos: Sequence[Repo]) -> list[Repo]:
    """Return one repo per family, in the order given.

    A repo and its linked worktrees share ``refs``, so one git call answers for the
    whole family's origin URL and branch tips, and its slug is queried once.
    """
    seen: set[Path] = set()
    chosen: list[Repo] = []
    for repo in repos:
        if repo.family in seen:
            continue
        seen.add(repo.family)
        chosen.append(repo)
    return chosen


def ref_mark(family: Path) -> tuple[float, int, float, float, float] | None:
    """Return a fingerprint of everything the two local git batches read.

    ``for-each-ref refs/heads`` answers from the loose refs, ``packed-refs`` and,
    for each upstream, ``config``; ``worktree list`` answers from the worktree
    directory and each HEAD. Two
    marks that compare equal mean neither batch can have a new answer, so the
    poll reuses the last one.

    The values are the newest branch ref's mtime, the ref entry count, the mtime of
    ``packed-refs``, the newest HEAD mtime and the mtime of ``config``.

    None means the caller has to run both batches: the family has more ref
    files than :data:`REF_STAT_CAP`, or its git directory cannot be read and
    nothing here would notice the refs moving.
    """
    if not os.path.isdir(family):  # noqa: PTH112 — Path is a type-check import
        return None
    found = _newest_ref(family / "refs" / "heads")
    if found is None:
        return None
    newest, count = found
    return (
        newest,
        count,
        _mtime(family / "packed-refs"),
        _newest_head(family),
        _mtime(family / "config"),
    )


def _mtime(path: Path | str) -> float:
    """Return ``path``'s modification time, or -1 when it does not exist."""
    try:
        return os.stat(path).st_mtime  # noqa: PTH116 — str and Path, no Path build
    except OSError:
        return -1.0


def _last_fetch(family: Path) -> float:
    """Return when git last fetched into ``family``, or -1 when it never has.

    Each worktree has a ``FETCH_HEAD`` of its own, and a fetch in any of them brings
    the objects into the store they share.
    """
    newest = _mtime(family / "FETCH_HEAD")
    try:
        with os.scandir(family / "worktrees") as entries:
            for entry in entries:
                newest = max(newest, _mtime(os.path.join(entry.path, "FETCH_HEAD")))  # noqa: PTH118
    except OSError:
        return newest
    return newest


def _newest_ref(root: Path) -> tuple[float, int] | None:
    """Return the newest mtime and the file count under ``root``.

    A ref write bumps its file's mtime to now, and a branch created or deleted
    moves the count, so the pair moves whenever a branch tip does.
    Returns None past :data:`REF_STAT_CAP` rather than walking a repo with
    thousands of branches on every 2s poll.
    """
    newest = -1.0
    count = 0
    stack = [str(root)]
    while stack:
        try:
            entries = list(os.scandir(stack.pop()))
        except OSError:
            continue
        for entry in entries:
            count += 1
            if count > REF_STAT_CAP:
                return None
            if entry.is_dir(follow_symlinks=False):
                stack.append(entry.path)
            else:
                newest = max(newest, _mtime(entry.path))
    return newest, count


def _newest_head(family: Path) -> float:
    """Return the newest HEAD mtime across the repo and its linked worktrees.

    A checkout inside a worktree writes ``worktrees/<name>/HEAD`` and leaves
    the directory above it alone, so the directory's own mtime would miss it.
    """
    newest = _mtime(family / "HEAD")
    worktrees = family / "worktrees"
    newest = max(newest, _mtime(worktrees))
    try:
        entries = list(os.scandir(worktrees))
    except OSError:
        return newest
    for entry in entries:
        newest = max(newest, _mtime(os.path.join(entry.path, "HEAD")))  # noqa: PTH118
    return newest


def branches_at(
    repos: Sequence[Repo],
    listings: Mapping[Path, Mapping[str, str]],
) -> dict[Path, str]:
    """Return the branch checked out at each path, from its family's listing.

    Git prints resolved paths, so a row reached through a symlink is looked up
    under both spellings.
    """
    found: dict[Path, str] = {}
    for repo in repos:
        listed = listings.get(repo.family, {})
        branch = listed.get(str(repo.path)) or listed.get(str(repo.path.resolve()))
        if branch is not None:
            found[repo.path] = branch
    return found


def parse_slug(url: str) -> str | None:
    """Return ``owner/name`` for a GitHub origin URL, or None for anything else."""
    match = _SLUG_PATTERN.search(url.strip())
    if match is None:
        return None
    return f"{match['owner']}/{match['name']}"


def github_slugs(origins: Iterable[str]) -> list[str]:
    """Return the sorted GitHub slugs among ``origins``, dropping every other host."""
    return sorted({slug for url in origins if (slug := parse_slug(url)) is not None})


def origin_key(url: str) -> str | None:
    """Return an origin URL's host and owner, as ``github.com/acme``, or None if empty.

    A host with no dot is an ssh alias or a LAN name, whose first path segment
    is a directory rather than an owner, so it keys on the host alone. A
    filesystem path has no host and keys as :data:`LOCAL_ORIGIN`.
    """
    text = url.strip()
    if not text:
        return None
    if text.startswith("file://"):
        return LOCAL_ORIGIN
    match = _URL_PATTERN.match(text) or _SCP_PATTERN.match(text)
    if match is None:
        return LOCAL_ORIGIN
    host = match["host"].lower()
    if "." not in host:
        return host
    owner = match["path"].strip("/").partition("/")[0].removesuffix(".git").lower()
    return f"{host}/{owner}" if owner else host


def parse_symref(text: str) -> tuple[str, str] | None:
    """Read ``ls-remote --symref origin HEAD`` as a default branch name and tip sha.

    Both lines are required. A server that answers with the sha alone leaves the
    branch unnamed, and the local comparison needs that name to find its branch.
    """
    branch: str | None = None
    sha: str | None = None
    for line in text.splitlines():
        left, tab, ref = line.partition("\t")
        if not tab or ref.strip() != "HEAD":
            continue
        if left.startswith("ref: "):
            target = left.removeprefix("ref: ").strip()
            if target.startswith("refs/heads/"):
                branch = target.removeprefix("refs/heads/")
        else:
            sha = left.strip()
    if branch is None or sha is None:
        return None
    return branch, sha


def parse_heads(text: str) -> dict[str, str]:
    """Parse ``for-each-ref refs/heads`` output into branch name to sha."""
    heads: dict[str, str] = {}
    for line in text.splitlines():
        fields = line.split("\t")
        if len(fields) >= 2 and fields[0] and fields[1]:
            heads[fields[0]] = fields[1]
    return heads


def parse_upstreams(text: str) -> dict[str, tuple[str, str]]:
    """Parse the same output into branch name to its remote's name and ref.

    A branch tracking nothing has both fields empty and is left out, which
    reads the same as a branch git never mentioned.
    """
    found: dict[str, tuple[str, str]] = {}
    for line in text.splitlines():
        fields = line.split("\t")
        if len(fields) >= 4 and fields[0] and fields[2] and fields[3]:
            found[fields[0]] = (fields[2], fields[3])
    return found


def parse_worktrees(text: str) -> dict[str, str]:
    """Parse ``worktree list --porcelain`` into worktree path to branch name.

    A detached worktree has no ``branch`` line and is left out. The paths git
    prints here are resolved, so a caller matching them resolves its own.
    """
    found: dict[str, str] = {}
    path: str | None = None
    for line in text.splitlines():
        if line.startswith("worktree "):
            path = line.removeprefix("worktree ").strip() or None
        elif line.startswith("branch ") and path is not None:
            ref = line.removeprefix("branch ").strip()
            if ref.startswith("refs/heads/"):
                found[path] = ref.removeprefix("refs/heads/")
    return found


def parse_ref_shas(text: str) -> dict[str, str]:
    """Read the ``refs/heads`` lines of ls-remote output as branch name to sha."""
    found: dict[str, str] = {}
    for line in text.splitlines():
        sha, tab, ref = line.partition("\t")
        name = ref.strip()
        if tab and sha.strip() and name.startswith("refs/heads/"):
            found[name.removeprefix("refs/heads/")] = sha.strip()
    return found


def target_branch(branch: str | None, upstream: tuple[str, str] | None) -> str | None:
    """Return the branch on ``origin`` ``branch`` should be compared against.

    A branch tracking nothing falls back to its own name, which is the branch
    a push would create. One tracking another remote returns None: an origin
    branch of the same name is a different line of work.
    """
    if branch is None:
        return None
    if upstream is None:
        return branch
    remote, ref = upstream
    if remote != ORIGIN or not ref.startswith("refs/heads/"):
        return None
    return ref.removeprefix("refs/heads/") or None


def build_query(
    slugs: Sequence[str],
    pairs: Sequence[tuple[str, str]] = (),
    checks: Sequence[tuple[str, int]] = (),
) -> str:
    """Return a GraphQL query for each slug's branches and pull request checks.

    ``pairs`` are the ``(slug, branch)`` lookups to add, each nested under its
    slug as a ``b<index>`` alias reading the variable of the same name, beside
    an ``m<index>`` alias for the merged pull request that came off that branch.
    ``checks`` are the ``(slug, number)`` pull requests whose head commit's
    rollup to ask for, as a ``c<index>`` alias. :func:`parse_defaults`,
    :func:`parse_branch_tips`, :func:`parse_merged_prs` and
    :func:`parse_check_states` read the indexes back out, and the slug's own
    index is its alias because a slug is not a legal GraphQL name. Those
    functions have to be given the sequences passed here, in the same order.

    A PR number is written into the query text because it is an ``int`` parsed from
    JSON; a branch name is bound as a variable, as :func:`branch_variables` explains.
    """
    nested: dict[str, list[str]] = {}
    for index, (slug, _) in enumerate(pairs):
        nested.setdefault(slug, []).extend(
            (
                f"b{index}: ref(qualifiedName: $b{index}) {{ target {{ oid }} }}",
                (
                    f"m{index}: pullRequests(headRefName: $h{index}, states: MERGED, "
                    "first: 1, orderBy: {field: UPDATED_AT, direction: DESC}) "
                    "{ nodes { number title url mergedAt } }"
                ),
            ),
        )
    for index, (slug, number) in enumerate(checks):
        nested.setdefault(slug, []).append(
            f"c{index}: pullRequest(number: {int(number)}) "
            "{ commits(last: 1) { nodes { commit "
            "{ statusCheckRollup { state } } } } }",
        )
    lines = [
        f'  r{index}: repository(owner: "{slug.split("/")[0]}", '
        f'name: "{slug.split("/")[1]}") '
        "{ defaultBranchRef { name target { oid } }"
        + "".join(f" {lookup}" for lookup in nested.get(slug, ()))
        + " }"
        for index, slug in enumerate(slugs)
    ]
    header = ""
    if pairs:
        declared = ", ".join(
            f"$b{index}: String!, $h{index}: String!" for index in range(len(pairs))
        )
        header = f"query({declared}) "
    return header + "{\n" + "\n".join(lines) + "\n}"


def branch_variables(pairs: Sequence[tuple[str, str]]) -> tuple[str, ...]:
    """Return the gh arguments binding each pair's branch to its query variables.

    Bound as a variable rather than written into the query text: git allows a
    double quote in a branch name, and the query is a string. Each pair takes
    two, because ``ref`` reads a qualified ref and ``headRefName`` the bare
    name.
    """
    args: list[str] = []
    for index, (_, branch) in enumerate(pairs):
        args += ["-f", f"b{index}=refs/heads/{branch}", "-f", f"h{index}={branch}"]
    return tuple(args)


def parse_defaults(text: str, slugs: Sequence[str]) -> dict[str, tuple[str, str]]:
    """Map each slug to its default branch name and tip sha.

    A slug whose entry is null or incomplete is left out, so the caller reports
    it unknown instead of current.
    """
    payload = as_dict(_load(text))
    data = as_dict(payload.get("data"))
    if not data:
        return {}

    found: dict[str, tuple[str, str]] = {}
    for index, slug in enumerate(slugs):
        ref = as_dict(as_dict(data.get(f"r{index}")).get("defaultBranchRef"))
        name = ref.get("name")
        oid = as_dict(ref.get("target")).get("oid")
        if isinstance(name, str) and isinstance(oid, str):
            found[slug] = (name, oid)
    return found


def parse_branch_tips(
    text: str,
    slugs: Sequence[str],
    pairs: Sequence[tuple[str, str]],
) -> dict[str, dict[str, str]]:
    """Map each pair's slug and branch to the tip the query returned for it.

    A branch the origin does not have resolves to null and is left out, which
    the caller reads as no branch to be behind of rather than as no answer.
    """
    payload = as_dict(_load(text))
    data = as_dict(payload.get("data"))
    if not data:
        return {}

    aliases = {slug: f"r{index}" for index, slug in enumerate(slugs)}
    found: dict[str, dict[str, str]] = {}
    for index, (slug, branch) in enumerate(pairs):
        repo = as_dict(data.get(aliases.get(slug, "")))
        oid = as_dict(as_dict(repo.get(f"b{index}")).get("target")).get("oid")
        if isinstance(oid, str):
            found.setdefault(slug, {})[branch] = oid
    return found


def parse_merged_prs(
    text: str,
    slugs: Sequence[str],
    pairs: Sequence[tuple[str, str]],
) -> dict[str, dict[str, MergedPR]]:
    """Map each pair's slug and branch to the merged PR that came off that branch.

    The query asks for the most recently updated one, so a branch merged more
    than once reports its latest. A branch with none is left out.
    """
    payload = as_dict(_load(text))
    data = as_dict(payload.get("data"))
    if not data:
        return {}

    aliases = {slug: f"r{index}" for index, slug in enumerate(slugs)}
    found: dict[str, dict[str, MergedPR]] = {}
    for index, (slug, branch) in enumerate(pairs):
        repo = as_dict(data.get(aliases.get(slug, "")))
        merged = _merged_pr(as_dict(repo.get(f"m{index}")))
        if merged is not None:
            found.setdefault(slug, {})[branch] = merged
    return found


def _merged_pr(entry: dict[str, object]) -> MergedPR | None:
    """Read one ``pullRequests`` connection's first node, or None when it has none."""
    nodes = entry.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        return None
    node = as_dict(cast("list[object]", nodes)[0])
    number = node.get("number")
    if not isinstance(number, int) or isinstance(number, bool):
        return None
    title = node.get("title")
    url = node.get("url")
    return MergedPR(
        number=number,
        title=title if isinstance(title, str) else "",
        url=url if isinstance(url, str) else "",
        merged_at=_timestamp(node.get("mergedAt")),
    )


def parse_check_states(
    text: str,
    slugs: Sequence[str],
    checks: Sequence[tuple[str, int]],
) -> dict[str, dict[int, str]]:
    """Map each asked-about PR to its head commit's checks state, by slug and number.

    A PR whose repository entry is missing is left out and stays
    :data:`CHECKS_UNKNOWN`; one whose head commit has no rollup reads
    :data:`CHECKS_NONE`, which is the answer that no checks run here.
    """
    payload = as_dict(_load(text))
    data = as_dict(payload.get("data"))
    if not data:
        return {}

    aliases = {slug: f"r{index}" for index, slug in enumerate(slugs)}
    found: dict[str, dict[int, str]] = {}
    for index, (slug, number) in enumerate(checks):
        repo = as_dict(data.get(aliases.get(slug, "")))
        if f"c{index}" not in repo:
            continue
        entry = as_dict(repo.get(f"c{index}"))
        if not entry:
            continue
        found.setdefault(slug, {})[number] = _rollup_state(entry)
    return found


def _rollup_state(pull_request: dict[str, object]) -> str:
    """Read one ``pullRequest`` entry's checks rollup into a ``CHECKS_*`` value."""
    nodes = as_dict(pull_request.get("commits")).get("nodes")
    if not isinstance(nodes, list) or not nodes:
        return CHECKS_NONE
    commit = as_dict(as_dict(cast("list[object]", nodes)[0]).get("commit"))
    rollup = commit.get("statusCheckRollup")
    if not isinstance(rollup, dict):
        return CHECKS_NONE
    state = cast("dict[str, object]", rollup).get("state")
    if not isinstance(state, str):
        return CHECKS_NONE
    return _ROLLUP_STATES.get(state, CHECKS_PENDING)


def with_checks(
    prs: Mapping[str, tuple[PullRequest, ...]],
    states: Mapping[str, Mapping[int, str]],
) -> dict[str, tuple[PullRequest, ...]]:
    """Return ``prs`` with each entry's checks state filled in where one is known."""
    return {
        slug: tuple(
            replace(pr, checks=states[slug][pr.number])
            if pr.number in states.get(slug, {})
            else pr
            for pr in found
        )
        for slug, found in prs.items()
    }


def check_lookups(
    slugs: Sequence[str],
    *searches: Mapping[str, tuple[PullRequest, ...]] | None,
) -> dict[str, list[int]]:
    """Return the PR numbers to ask about, per slug in the repo list.

    Only the repos on the repo list: the searches cover every repo the user
    touches anywhere, and a rollup for a PR that gets no row is a field nobody
    reads. One PR found by both searches is asked about once. A search that failed
    is passed as None and skipped.
    """
    watched = set(slugs)
    found: dict[str, set[int]] = {}
    for search in searches:
        for slug, prs in (search or {}).items():
            if slug in watched:
                found.setdefault(slug, set()).update(pr.number for pr in prs)
    return {slug: sorted(numbers) for slug, numbers in found.items()}


def parse_prs(text: str) -> dict[str, tuple[PullRequest, ...]] | None:
    """Group ``gh search prs`` output by ``owner/name``, or None if unreadable.

    None and an empty mapping mean different things: the first is a failed
    search, the second a user with no open pull requests anywhere.
    """
    payload = _load(text)
    if not isinstance(payload, list):
        return None

    grouped: dict[str, list[PullRequest]] = {}
    for item in cast("list[object]", payload):
        entry = _pull_request(as_dict(item))
        if entry is None:
            continue
        slug, request = entry
        grouped.setdefault(slug, []).append(request)
    return {
        slug: tuple(sorted(requests, key=lambda pr: pr.number, reverse=True))
        for slug, requests in grouped.items()
    }


def search_at_limit(text: str) -> bool:
    """Return True when a search came back with :data:`PR_SEARCH_LIMIT` results.

    That count is the whole signal: gh stops at the limit and says nothing
    about the pull requests that did not fit.
    """
    payload = _load(text)
    if not isinstance(payload, list):
        return False
    return len(cast("list[object]", payload)) >= PR_SEARCH_LIMIT


def _pull_request(item: dict[str, object]) -> tuple[str, PullRequest] | None:
    """Read one search result, or return None when a field it needs is missing."""
    number = item.get("number")
    slug = as_dict(item.get("repository")).get("nameWithOwner")
    if not isinstance(number, int) or not isinstance(slug, str):
        return None
    title = item.get("title")
    url = item.get("url")
    return slug, PullRequest(
        number=number,
        title=title if isinstance(title, str) else "",
        url=url if isinstance(url, str) else "",
        draft=item.get("isDraft") is True,
        updated_at=_timestamp(item.get("updatedAt")),
    )


def _load(text: str) -> object:
    """Parse gh's stdout, returning None rather than raising on malformed JSON."""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def as_dict(value: object) -> dict[str, object]:
    """Return ``value`` as a string-keyed mapping, or an empty one.

    A field read from ``json.loads`` is typed ``object``, and a mapping is the
    only shape worth reading further into.
    """
    if not isinstance(value, dict):
        return {}
    return cast("dict[str, object]", value)


def _timestamp(value: object) -> float | None:
    """Convert an ISO-8601 field from gh into a unix time, or None.

    A string with no UTC offset is rejected. Read as host-local it would
    store an epoch whose zone nothing records, and the cache it is written to
    is read back by a process that cannot tell the two readings apart.
    """
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.timestamp()


def _named(url: str) -> _Patch:
    """Return a patch naming ``url`` as the origin of a state that has none yet."""

    def patch(state: RemoteState) -> RemoteState:
        if state.origin is not None:
            return state
        return replace(state, origin=url)

    return patch


def _markers(
    *,
    behind_default: bool,
    behind_branch: bool,
    diverged_default: bool,
    diverged_branch: bool,
) -> _Patch:
    """Return a patch that sets the recomputed behind and diverged markers."""

    def patch(state: RemoteState) -> RemoteState:
        return replace(
            state,
            behind_default=behind_default,
            behind_branch=behind_branch,
            diverged_default=diverged_default,
            diverged_branch=diverged_branch,
        )

    return patch


def _moved(
    *,
    behind_default: bool,
    diverged_default: bool,
    branch: str | None,
) -> _Patch:
    """Return a patch for a checkout that moved since the read that answered for it.

    Every branch field goes with it: they were about the branch that was here
    then, and the next remote read is what fills the new one in.
    """

    def patch(state: RemoteState) -> RemoteState:
        return replace(
            state,
            behind_default=behind_default,
            diverged_default=diverged_default,
            branch=branch,
            branch_remote=None,
            branch_sha=None,
            branch_answered=False,
            behind_branch=False,
            diverged_branch=False,
            branch_merged_pr=None,
        )

    return patch


def _trim[Answer](memo: dict[tuple[Path, str, str], Answer]) -> None:
    """Drop the oldest entries once ``memo`` is over :data:`ANCESTRY_LIMIT`.

    A dropped repo that is still polled re-runs one merge-base and is added again.
    """
    excess = len(memo) - ANCESTRY_LIMIT
    if excess <= 0:
        return
    for key in list(memo)[:excess]:
        memo.pop(key, None)


class RemoteReader:
    """Stores the last remote state per repo, read again every ``remote_interval``.

    :meth:`read` is the only method that touches the network.
    :meth:`refresh_local` re-derives both behind markers from the local refs
    and is cheap enough for every poll: measured on the author's machine, one
    ``for-each-ref`` across 75 repos takes 0.1s at 16 workers, and the
    ``worktree list`` beside it costs about the same.

    ``interval`` is in seconds. ``runner`` runs the local git calls, ``ls_remote``
    the git calls to an origin and ``gh`` the GitHub ones. ``load`` and ``save``
    read and write the cache; without them nothing is stored between processes.
    """

    def __init__(
        self,
        interval: float = DEFAULT_REMOTE_INTERVAL,
        *,
        max_workers: int = REMOTE_MAX_WORKERS,
        runner: GitRunner = run_git,
        ls_remote: GitRunner = run_ls_remote,
        gh: GhRunner = run_gh,
        load: CacheLoader | None = None,
        save: CacheSaver | None = None,
    ) -> None:
        self._interval = interval
        self._max_workers = max_workers
        self._runner = runner
        self._ls_remote = ls_remote
        self._gh = gh
        self._load = load
        self._save = save
        self._primed = False
        self._states: dict[Path, RemoteState] = {}
        self._read_at: float | None = None
        self._ancestry: dict[tuple[Path, str, str], bool] = {}
        self._divergence: dict[tuple[Path, str, str], bool] = {}
        self._missing_tips: dict[tuple[Path, str, str], float] = {}
        self._origin_urls: dict[Path, str | None] = {}
        self._ref_marks: dict[Path, tuple[float, int, float, float, float]] = {}
        self._ref_reads: dict[Path, tuple[str, dict[str, str]]] = {}

    @property
    def read_at(self) -> float | None:
        """When the last remote read started, or None before the first one."""
        return self._read_at

    def cached(self, path: Path) -> RemoteState:
        """Return the last remote state for ``path``, or :data:`UNKNOWN`."""
        return self._states.get(path, UNKNOWN)

    def due(self, now: float) -> bool:
        """Return True before the first read, then once per interval."""
        if self._read_at is None:
            return True
        return (now - self._read_at) >= self._interval

    def prime(self, repos: Sequence[Repo]) -> bool:
        """Load the stored read, once, and report whether anything came back.

        The timestamp comes from the file, so :meth:`due` treats a cache
        written a minute ago as a read a minute ago and skips the network.
        Without a loader, or with nothing usable on disk, this is a no-op.

        The behind markers are derived from the branch tips and worktree
        listing read here, not by calling :meth:`refresh_local`, which would
        run both subprocess batches a second time.
        """
        if self._primed or self._load is None:
            return False
        self._primed = True
        cached = self._load()
        if cached is None:
            return False

        origins = self._origins(repos)
        lines, listings = self._local_refs(repos)
        checkouts = branches_at(repos, listings)
        self._rebuild(
            repos,
            origins=origins,
            defaults=cached.defaults,
            tips=cached.branches,
            merged=cached.merged,
            prs=cached.prs if cached.prs_answered else None,
            review=cached.review_prs if cached.review_prs_answered else None,
            prs_truncated=cached.prs_truncated,
            review_truncated=cached.review_prs_truncated,
            checkouts=checkouts,
            targets=self._targets(repos, checkouts, lines),
        )
        self._read_at = cached.read_at
        self._fold(self._apply(self._covered(repos), lines, checkouts))
        return True

    def read(
        self,
        repos: Sequence[Repo],
        now: float,
        *,
        force: bool = False,
        probe_timeout: float | None = None,
    ) -> bool:
        """Ask every origin about its branches, and report whether the call ran.

        Each origin is asked for its default branch and for whatever branch is
        checked out in the repo and its worktrees. Returns False without a
        network call when the interval has not elapsed and ``force`` is unset.
        Finishes by deriving the behind markers from the local refs it has read, so
        the states this leaves behind are already current against the tree.

        The PR searches run alongside the local git batches, then the GraphQL query
        alongside the ls-remote probes. The query needs the searches' PR numbers to
        ask about the checks.

        The answers are then passed to the ``save`` callable, whose failure is
        ignored.

        ``probe_timeout`` is the seconds the ls-remote probes get together,
        :data:`PROBE_TIMEOUT` when it is None.
        """
        if not (force or self.due(now)):
            return False

        with ThreadPoolExecutor(max_workers=_READ_PHASES) as pool:
            origins_at = pool.submit(self._origins, repos)
            refs_at = pool.submit(self._local_refs, repos)
            prs_at = pool.submit(self._prs, _PR_SEARCH_ARGS)
            review_at = pool.submit(self._prs, _REVIEW_SEARCH_ARGS)
            origins = origins_at.result()
            lines, listings = refs_at.result()
            prs, prs_truncated = prs_at.result()
            review, review_truncated = review_at.result()
        checkouts = branches_at(repos, listings)

        targets = self._targets(repos, checkouts, lines)
        wanted = self._wanted(repos, origins, targets)
        slugs = github_slugs(origins.values())
        asked = check_lookups(slugs, prs, review)

        with ThreadPoolExecutor(max_workers=2) as pool:
            query_at = pool.submit(self._defaults, slugs, wanted, asked)
            probe_at = pool.submit(
                self._probe,
                repos,
                origins,
                wanted,
                PROBE_TIMEOUT if probe_timeout is None else probe_timeout,
            )
            defaults, tips, states, merged = query_at.result()
            probed, probed_tips, reasons = probe_at.result()
        defaults.update(probed)
        tips.update(probed_tips)
        prs = None if prs is None else with_checks(prs, states)
        review = None if review is None else with_checks(review, states)

        self._rebuild(
            repos,
            origins=origins,
            defaults=defaults,
            tips=tips,
            merged=merged,
            prs=prs,
            review=review,
            prs_truncated=prs_truncated,
            review_truncated=review_truncated,
            checkouts=checkouts,
            targets=targets,
            reasons=reasons,
        )
        self._read_at = now
        self._fold(self._apply(self._covered(repos), lines, checkouts))
        self._store(
            defaults,
            tips,
            merged,
            prs=prs,
            review=review,
            prs_truncated=prs_truncated,
            review_truncated=review_truncated,
            now=now,
        )
        return True

    def _rebuild(
        self,
        repos: Sequence[Repo],
        *,
        origins: Mapping[Path, str],
        defaults: Mapping[str, tuple[str, str]],
        tips: Mapping[str, Mapping[str, str]],
        merged: Mapping[str, Mapping[str, MergedPR]],
        prs: Mapping[str, tuple[PullRequest, ...]] | None,
        review: Mapping[str, tuple[PullRequest, ...]] | None,
        prs_truncated: bool,
        review_truncated: bool,
        checkouts: Mapping[Path, str],
        targets: Mapping[Path, str],
        reasons: Mapping[str, str] = MappingProxyType({}),
    ) -> None:
        """Replace every state from one set of answers, network or cached."""
        self._states = {
            repo.path: self._state(
                origin=origins.get(repo.path),
                defaults=defaults,
                tips=tips,
                merged=merged,
                prs=prs,
                review=review,
                prs_truncated=prs_truncated,
                review_truncated=review_truncated,
                branch=checkouts.get(repo.path),
                target=targets.get(repo.path),
                reasons=reasons,
            )
            for repo in repos
        }

    def _store(
        self,
        defaults: dict[str, tuple[str, str]],
        tips: dict[str, dict[str, str]],
        merged: dict[str, dict[str, MergedPR]],
        *,
        prs: Mapping[str, tuple[PullRequest, ...]] | None,
        review: Mapping[str, tuple[PullRequest, ...]] | None,
        prs_truncated: bool,
        review_truncated: bool,
        now: float,
    ) -> None:
        """Hand this read to the cache, ignoring a failed write.

        The file is replaced with this read's answers, so a repo removed from the
        repo list loses its branch answers. The pull requests are stored for every
        repo the searches found, in the repo list or not.
        """
        if self._save is None:
            return
        self._save(
            Cached(
                read_at=now,
                defaults=defaults,
                branches=tips,
                merged=merged,
                prs={} if prs is None else prs,
                prs_answered=prs is not None,
                review_prs={} if review is None else review,
                review_prs_answered=review is not None,
                prs_truncated=prs_truncated,
                review_prs_truncated=review_truncated,
            ),
        )

    def refresh_local(self, repos: Sequence[Repo]) -> None:
        """Recompute both behind markers against the local refs, making no network call.

        Called on every poll, because a pull moves ``refs/heads/main`` without
        telling GitHub and the marker has to clear before the next remote read. A
        checkout onto another branch is caught here too.
        """
        patches = self._adopt_origins(repos)
        answered = self._covered(repos)
        if answered:
            lines, listings = self._local_refs(answered)
            patches |= self._apply(answered, lines, branches_at(answered, listings))
        self._fold(patches)

    def _adopt_origins(self, repos: Sequence[Repo]) -> dict[Path, _Patch]:
        """Return the origin-URL patch for each repo no remote read has covered.

        ``git remote get-url`` reads a local config file, so the dashboard can
        name every origin on its first poll rather than after the first remote
        read. A repo already asked about is skipped, which leaves the steady
        poll with nothing to run.
        """
        fresh = [repo for repo in repos if repo.path not in self._origin_urls]
        if not fresh:
            return {}
        return {path: _named(url) for path, url in self._origins(fresh).items()}

    def _covered(self, repos: Sequence[Repo]) -> list[Repo]:
        """Return the repos a read has already answered for."""
        return [
            repo
            for repo in repos
            if self._states.get(repo.path, UNKNOWN).default_sha is not None
        ]

    def _apply(
        self,
        answered: Sequence[Repo],
        lines: Mapping[Path, str],
        checkouts: Mapping[Path, str],
    ) -> dict[Path, _Patch]:
        """Return the behind-marker patch of every repo a read has answered for.

        Repos whose markers did not move are left out, so the steady poll folds
        an empty mapping and replaces nothing.
        """
        heads = {family: parse_heads(text) for family, text in lines.items()}
        patches: dict[Path, _Patch] = {}
        for repo in answered:
            state = self._states.get(repo.path)
            if state is None:
                continue
            patch = self._rederive(
                repo,
                state,
                heads.get(repo.family, {}),
                checkouts.get(repo.path),
            )
            if patch is not None:
                patches[repo.path] = patch
        return patches

    def _fold(self, patches: Mapping[Path, _Patch]) -> None:
        """Apply ``patches`` to the live states, one path at a time.

        Each patch reads the current remote state and writes it straight back, so a
        remote read that finished while the patch was being computed keeps its
        sha, pull requests and checks rather than being overwritten by a state
        derived before it. A patch applied while :meth:`_rebuild` swaps the
        dict writes into the one it replaced and is dropped; the next poll
        recomputes it two seconds later.

        A repo no read has covered gets its entry made here, which is how the
        first poll names an origin.
        """
        for path, patch in patches.items():
            states = self._states
            states[path] = patch(states.get(path, UNKNOWN))

    def _rederive(
        self,
        repo: Repo,
        state: RemoteState,
        heads: dict[str, str],
        checkout: str | None,
    ) -> _Patch | None:
        """Return the patch recomputing the behind and diverged markers, or None.

        A checkout that has moved since the read drops the branch answer
        entirely, through the patch :func:`_moved` returns.
        """
        behind_default = self._behind(
            repo,
            heads,
            state.default_branch,
            state.default_sha,
        )
        diverged_default = behind_default and self._diverged(
            repo,
            heads,
            state.default_branch,
            state.default_sha,
        )
        if checkout != state.branch:
            return _moved(
                behind_default=behind_default,
                diverged_default=diverged_default,
                branch=checkout,
            )
        behind_branch = self._behind(repo, heads, state.branch, state.branch_sha)
        diverged_branch = behind_branch and self._diverged(
            repo,
            heads,
            state.branch,
            state.branch_sha,
        )
        if (behind_default, behind_branch, diverged_default, diverged_branch) == (
            state.behind_default,
            state.behind_branch,
            state.diverged_default,
            state.diverged_branch,
        ):
            return None
        return _markers(
            behind_default=behind_default,
            behind_branch=behind_branch,
            diverged_default=diverged_default,
            diverged_branch=diverged_branch,
        )

    def _state(
        self,
        *,
        origin: str | None,
        defaults: Mapping[str, tuple[str, str]],
        tips: Mapping[str, Mapping[str, str]],
        merged: Mapping[str, Mapping[str, MergedPR]],
        prs: Mapping[str, tuple[PullRequest, ...]] | None,
        review: Mapping[str, tuple[PullRequest, ...]] | None,
        prs_truncated: bool,
        review_truncated: bool,
        branch: str | None,
        target: str | None,
        reasons: Mapping[str, str],
    ) -> RemoteState:
        """Assemble one repo's network facts. Both behind markers are left to later.

        A repo off GitHub reports its pull requests answered and empty: no search
        could have found one, so an unread marker would promise an answer that
        never comes. A checkout of the default branch keeps no branch answer
        either, because ``behind_default`` already has that comparison.
        """
        if origin is None:
            return UNKNOWN
        slug = parse_slug(origin)
        key = slug or origin
        default = defaults.get(key)
        default_branch, sha = default or (None, None)
        answered = default is not None
        remote_branch = (
            target
            if answered and target is not None and target != default_branch
            else None
        )
        return RemoteState(
            origin=origin,
            slug=slug,
            default_branch=default_branch,
            default_sha=sha,
            default_answered=answered,
            unread_reason=None if answered else reasons.get(key),
            prs=() if slug is None or prs is None else prs.get(slug, ()),
            prs_answered=slug is None or prs is not None,
            review_prs=() if slug is None or review is None else review.get(slug, ()),
            review_prs_answered=slug is None or review is not None,
            prs_truncated=prs_truncated and slug is not None and prs is not None,
            review_prs_truncated=(
                review_truncated and slug is not None and review is not None
            ),
            branch=branch,
            branch_remote=remote_branch,
            branch_sha=(
                None if remote_branch is None else tips.get(key, {}).get(remote_branch)
            ),
            branch_answered=remote_branch is not None,
            branch_merged_pr=(
                None
                if remote_branch is None
                else merged.get(key, {}).get(remote_branch)
            ),
        )

    def _behind(
        self,
        repo: Repo,
        heads: dict[str, str],
        branch: str | None,
        sha: str | None,
    ) -> bool:
        """Return True when local ``branch`` does not contain the origin tip ``sha``.

        A differing sha alone is not enough — a local ``main`` one commit ahead
        also differs, and still has the remote commit in its history. Asking
        ``merge-base --is-ancestor`` separates the two, and reads False for a
        repo that fetched the commit without merging it, which a plain object
        lookup would not.

        The answer is memoized per family on both shas, so a repo nobody has
        touched costs no process on the next poll, and its worktrees cost none
        either. The memo is capped at :data:`ANCESTRY_LIMIT`; the other thread
        writing the same key writes the same answer, so the write needs no
        lock.
        """
        if branch is None or sha is None:
            return False
        local = heads.get(branch)
        if local is None or local == sha:
            return False

        key = (repo.family, local, sha)
        memo = self._ancestry
        contained = memo.get(key)
        if contained is None:
            contained = (
                self._runner(repo.path, ("merge-base", "--is-ancestor", sha, local))
                is not None
            )
            memo.setdefault(key, contained)
            _trim(memo)
        return not contained

    def _diverged(
        self,
        repo: Repo,
        heads: dict[str, str],
        branch: str | None,
        sha: str | None,
    ) -> bool:
        """Return True when a ``branch`` known to be behind has commits of its own.

        ``rev-list`` fails while the origin tip ``sha`` is not in the local repo. That
        answer is kept only until the next fetch, which writes ``FETCH_HEAD`` and can
        bring the tip in without moving either sha.
        """
        local = None if branch is None else heads.get(branch)
        if local is None or sha is None:
            return False
        key = (repo.family, local, sha)
        known = self._divergence.get(key)
        if known is not None:
            return known
        fetched = _last_fetch(repo.family)
        if self._missing_tips.get(key) == fetched:
            return False
        counted = self._runner(
            repo.path,
            ("rev-list", "--count", "--max-count=1", f"{sha}..{local}"),
        )
        if counted is None:
            self._missing_tips[key] = fetched
            _trim(self._missing_tips)
            return False
        self._missing_tips.pop(key, None)
        diverged = counted.strip() not in {"", "0"}
        self._divergence.setdefault(key, diverged)
        _trim(self._divergence)
        return diverged

    def _origins(self, repos: Sequence[Repo]) -> dict[Path, str]:
        """Read each family's origin URL, and return it per path.

        ``_origin_urls`` records which paths have been asked. The poll and the remote
        read call this from different threads: ``setdefault`` is one atomic operation
        per path, and every caller derives the same URL.
        """

        def origin(repo: Repo) -> tuple[Path, str | None]:
            out = self._runner(repo.path, _ORIGIN_ARGS)
            return repo.family, None if out is None else out.strip() or None

        found = {
            family: url
            for family, url in self._map(origin, leaders(repos))
            if url is not None
        }
        for repo in repos:
            self._origin_urls.setdefault(repo.path, found.get(repo.family))
        return {repo.path: found[repo.family] for repo in repos if repo.family in found}

    def _probe(
        self,
        repos: Sequence[Repo],
        origins: Mapping[Path, str],
        wanted: Mapping[str, Sequence[str]],
        timeout: float,
    ) -> tuple[dict[str, tuple[str, str]], dict[str, dict[str, str]], dict[str, str]]:
        """Ask the origins GitHub cannot answer about HEAD and the named branches.

        Keyed by URL rather than by path. A URL never collides with the
        ``owner/name`` the GraphQL answers are keyed by, so the two are merged. One
        call asks both questions, because a second would be a second ssh handshake.

        The batch is capped at ``timeout`` seconds; an origin that has not answered by
        then reads unknown. The last mapping has the reason for each one that does.
        """
        elsewhere = [
            repo
            for repo in leaders(repos)
            if (url := origins.get(repo.path)) is not None and parse_slug(url) is None
        ]

        reasons = {origins[repo.path]: _timed_out(timeout) for repo in elsewhere}

        def probe(repo: Repo) -> tuple[str, str | None, str | None]:
            url = origins[repo.path]
            args = (
                *_LS_REMOTE_ARGS,
                *(f"refs/heads/{name}" for name in wanted.get(url, ())),
            )
            try:
                return url, self._ls_remote(repo.path, args), None
            except LsRemoteError as exc:
                return url, None, str(exc)

        defaults: dict[str, tuple[str, str]] = {}
        tips: dict[str, dict[str, str]] = {}
        for url, out, reason in self._within(probe, elsewhere, timeout):
            if out is None:
                reasons[url] = reason or "git gave no reason"
                continue
            default = parse_symref(out)
            if default is None:
                reasons[url] = "it names no default branch"
            else:
                defaults[url] = default
            found = parse_ref_shas(out)
            if found:
                tips[url] = found
        return defaults, tips, reasons

    def _local_refs(
        self,
        repos: Sequence[Repo],
    ) -> tuple[dict[Path, str], dict[Path, dict[str, str]]]:
        """Return each family's branch tips and worktree listing.

        Both batches run once per family (see :func:`leaders`), in one pool task. A
        family whose :func:`ref_mark` has not changed since the last call keeps its
        previous answer, so an idle repo list spawns no subprocesses on a poll.
        """
        families = leaders(repos)
        marks = {repo.family: ref_mark(repo.family) for repo in families}
        stale = [repo for repo in families if self._ref_moved(repo.family, marks)]
        for repo, answer in zip(
            stale, self._map(self._read_family, stale), strict=True
        ):
            # Before the mark: once that matches, the other thread reuses this answer.
            self._ref_reads[repo.family] = answer
            mark = marks[repo.family]
            if mark is None:
                self._ref_marks.pop(repo.family, None)
            else:
                self._ref_marks[repo.family] = mark
        lines: dict[Path, str] = {}
        listings: dict[Path, dict[str, str]] = {}
        for repo in families:
            answer = self._ref_reads.get(repo.family)
            if answer is not None:
                lines[repo.family], listings[repo.family] = answer
        return lines, listings

    def _ref_moved(
        self,
        family: Path,
        marks: Mapping[Path, tuple[float, int, float, float, float] | None],
    ) -> bool:
        """Return whether ``family`` has to run both git batches again.

        The mark is taken before the batches run, so a ref written between the
        two costs one extra read on the next poll rather than being missed.
        """
        mark = marks[family]
        if mark is None or family not in self._ref_reads:
            return True
        return mark != self._ref_marks.get(family)

    def _read_family(self, repo: Repo) -> tuple[str, dict[str, str]]:
        """Read one family's branch tips and worktree listing in one pool task.

        The tips are handed on as text because the callers need different
        fields out of them, and a second ``for-each-ref`` would be the same
        answer read twice.
        """
        lines = self._runner(repo.path, _HEADS_ARGS) or ""
        out = self._runner(repo.path, _WORKTREES_ARGS)
        return lines, {} if out is None else parse_worktrees(out)

    def _targets(
        self,
        repos: Sequence[Repo],
        checkouts: Mapping[Path, str],
        lines: Mapping[Path, str],
    ) -> dict[Path, str]:
        """Return the origin branch each checkout should be compared against."""
        upstreams = {family: parse_upstreams(text) for family, text in lines.items()}
        found: dict[Path, str] = {}
        for repo in repos:
            branch = checkouts.get(repo.path)
            if branch is None:
                continue
            target = target_branch(branch, upstreams.get(repo.family, {}).get(branch))
            if target is not None:
                found[repo.path] = target
        return found

    def _wanted(
        self,
        repos: Sequence[Repo],
        origins: Mapping[Path, str],
        targets: Mapping[Path, str],
    ) -> dict[str, list[str]]:
        """Group the branches to ask about by the remote that can answer for them.

        Two worktrees of one repo with the same branch checked out ask once, and
        a branch checked out in two clones of the same repo asks once too.
        """
        wanted: dict[str, set[str]] = {}
        for repo in repos:
            url = origins.get(repo.path)
            target = targets.get(repo.path)
            if url is None or target is None:
                continue
            wanted.setdefault(parse_slug(url) or url, set()).add(target)
        return {key: sorted(names) for key, names in wanted.items()}

    def _defaults(
        self,
        slugs: Sequence[str],
        wanted: Mapping[str, Sequence[str]],
        asked: Mapping[str, Sequence[int]] = _NO_CHECKS,
    ) -> tuple[
        dict[str, tuple[str, str]],
        dict[str, dict[str, str]],
        dict[str, dict[int, str]],
        dict[str, dict[str, MergedPR]],
    ]:
        """Run the batched query and merge every chunk's answers into one set."""
        if not slugs:
            return {}, {}, {}, {}
        chunks = [
            tuple(slugs[start : start + BATCH_SIZE])
            for start in range(0, len(slugs), BATCH_SIZE)
        ]

        def lookup(chunk: tuple[str, ...]) -> _Chunk:
            pairs = [(slug, name) for slug in chunk for name in wanted.get(slug, ())]
            checks = [
                (slug, number) for slug in chunk for number in asked.get(slug, ())
            ]
            query = build_query(chunk, pairs, checks)
            out = self._gh(
                ("api", "graphql", "-f", f"query={query}", *branch_variables(pairs)),
            )
            if out is None:
                return {}, {}, {}, {}
            return (
                parse_defaults(out, chunk),
                parse_branch_tips(out, chunk, pairs),
                parse_check_states(out, chunk, checks),
                parse_merged_prs(out, chunk, pairs),
            )

        defaults: dict[str, tuple[str, str]] = {}
        tips: dict[str, dict[str, str]] = {}
        states: dict[str, dict[int, str]] = {}
        merged: dict[str, dict[str, MergedPR]] = {}
        for found, branches, rollups, merged_prs in self._map(lookup, chunks):
            defaults.update(found)
            tips.update(branches)
            states.update(rollups)
            merged.update(merged_prs)
        return defaults, tips, states, merged

    def _prs(
        self,
        args: Sequence[str],
    ) -> tuple[dict[str, tuple[PullRequest, ...]] | None, bool]:
        """Run one PR search across every repo, and say whether it hit the limit.

        The mapping is None when the search failed, and a failed search reports no
        truncation.
        """
        out = self._gh(args)
        if out is None:
            return None, False
        return parse_prs(out), search_at_limit(out)

    def _map[T, R](self, work: Callable[[T], R], items: Sequence[T]) -> list[R]:
        """Run ``work`` over ``items`` across the pool, preserving order."""
        if not items:
            return []
        workers = min(self._max_workers, len(items))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(work, items))

    def _within[T, R](
        self,
        work: Callable[[T], R],
        items: Sequence[T],
        deadline: float,
    ) -> list[R]:
        """Run ``work`` over ``items``, dropping what misses ``deadline``.

        Order is not preserved, unlike :meth:`_map`. The pool is shut down
        without waiting, so a straggler finishes into a thread nobody reads
        rather than blocking the caller past the deadline.
        """
        if not items:
            return []
        pool = ThreadPoolExecutor(max_workers=min(self._max_workers, len(items)))
        try:
            pending = [pool.submit(work, item) for item in items]
            found: list[R] = []
            try:
                for ready in as_completed(pending, timeout=deadline):
                    found.append(ready.result())  # noqa: PERF401 — partial batch
            except TimeoutError:
                pass
            return found
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    def forget_absent(self, repos: Iterable[Repo]) -> None:
        """Drop remote states, origins and ancestry for repos not in the repo list.

        Each dict is captured once and popped from that reference. A rebuild
        that swaps ``_states`` mid-call leaves these deletes on the dict it
        replaced, rather than raising or dropping a repo the rebuild just
        answered for.
        """
        listed = list(repos)
        listed_paths = {repo.path for repo in listed}
        families = {repo.family for repo in listed}
        states = self._states
        for path in list(states):
            if path not in listed_paths:
                states.pop(path, None)
        origins = self._origin_urls
        for path in list(origins):
            if path not in listed_paths:
                origins.pop(path, None)
        ancestry = self._ancestry
        for key in list(ancestry):
            if key[0] not in families:
                ancestry.pop(key, None)
        for cache in (self._ref_marks, self._ref_reads):
            for family in list(cache):
                if family not in families:
                    cache.pop(family, None)
