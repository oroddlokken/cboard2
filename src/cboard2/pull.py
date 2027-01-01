"""Pull repos: one repo's default branch for ``P``, every behind branch for ``A``.

:func:`pull_default` checks out the default branch and pulls it, as the dashboard's
``P`` key does. :func:`plan_pulls` and :func:`run_job` are what ``A`` and
``cboard pull`` use, and change no checkout.

This is the only module in cboard2 that writes to a repo.

The default branch is the first of these that names one:

1. The origin's answer from the last remote read.
2. ``refs/remotes/origin/HEAD``. It is written once at clone time and never
   refreshed, so a renamed default branch leaves it pointing at a ref that is gone;
   it is then repaired once.
3. ``main``, then ``master``.

A caller passing ``move=False`` keeps the checkout: where another branch is checked
out, ``git fetch origin main:main`` fast-forwards the default branch and HEAD stays
where the user left it. :func:`run_job` uses it, because one keypress there covers
every visible repo. A checked-out branch other than the default is updated with
``git merge --ff-only``, never a rebase, and not at all while an operation is in
progress.

A fetch waits at most :data:`FETCH_TIMEOUT`. The checkout, the rebase, the merge and
the repair of ``origin/HEAD``, which asks the origin, wait at most
:data:`PULL_TIMEOUT` each. The other calls read the local repo and answer in
milliseconds. Callers pass ``on_step`` to be told which step is running.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from itertools import takewhile
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

from cboard2.gitstate import NO_OPERATION, read_operation

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from cboard2.board import Row

    type StepRunner = Callable[[Path, Sequence[str]], Step]
    type StepReport = Callable[[str], None]
    """Called with the name of the step about to run, on the calling thread."""

PULL_TIMEOUT = 180.0
"""Seconds a git call gets when :data:`_STEP_TIMEOUTS` names no other timeout."""

FETCH_TIMEOUT = 60.0
"""Seconds a fetch gets.

Shorter than :data:`PULL_TIMEOUT` because the fetch runs first and waits on a host: a
near-hanging origin fails here instead of after the full :data:`PULL_TIMEOUT`.
"""

_STEP_TIMEOUTS = MappingProxyType({"fetch": FETCH_TIMEOUT})
"""Git subcommands that get something other than :data:`PULL_TIMEOUT`."""

CANDIDATE_BRANCHES = ("main", "master")
"""Tried in order when neither the origin nor ``origin/HEAD`` names the branch."""

ORIGIN = "origin"
"""The remote every fetch and pull here names. cboard2 reads no other."""

_PULL_ENV = {"GIT_TERMINAL_PROMPT": "0"}
"""Makes a fetch that needs credentials fail instead of prompting.

Otherwise the prompt would block the worker until the call's timeout.
"""


@dataclass(frozen=True, slots=True)
class Step:
    """One git call's result, with both streams kept.

    :func:`cboard2.gitstate.run_git` cannot stand in for this: it throws away
    the exit code and stderr, and the user needs to be told what failed.
    """

    ok: bool
    out: str
    err: str

    @property
    def text(self) -> str:
        """The call's output, stdout first, with blank lines dropped."""
        return "\n".join(part.strip() for part in (self.out, self.err) if part.strip())


@dataclass(frozen=True, slots=True)
class Outcome:
    """What the pull did, in a form the dashboard can put in a notification.

    ``branch`` is the default branch, or None when the pull failed before finding
    it.
    """

    ok: bool
    message: str
    branch: str | None = None


@dataclass(frozen=True, slots=True)
class PullJob:
    """What ``A`` and ``cboard pull`` update in one repo.

    ``family`` is the git directory the repo shares with its worktrees. Two jobs of
    one family must not run at the same time, because both write the same refs.
    """

    path: Path
    family: Path
    default_branch: str | None
    update_default: bool
    """Whether to fast-forward the default branch."""

    checkout: str | None = None
    """The checked-out branch to fast-forward, or None to leave it alone."""

    checkout_remote: str | None = None
    """The branch on origin that ``checkout`` is updated from."""


def plan_pulls(rows: Iterable[Row]) -> list[PullJob]:
    """Return one job for each row with something to update, in row order.

    A family shares its default branch, so one job updates it: the row that has it
    checked out, else the first row that is behind. The family's other rows get a job
    only for their own checked-out branch.

    A checked-out branch is left out while its repo is detached, has an operation in
    progress or has unmerged paths. A branch that has diverged is left out too: only
    the user can say how the two sides are combined.
    """
    listed = list(rows)
    updates_default: dict[Path, Path] = {}
    for row in listed:
        state, remote = row.state, row.remote
        if not remote.behind_default:
            continue
        if state.branch is not None and state.branch == remote.default_branch:
            updates_default[state.family] = state.path
        else:
            updates_default.setdefault(state.family, state.path)

    jobs: list[PullJob] = []
    for row in listed:
        state, remote = row.state, row.remote
        update_default = (
            updates_default.get(state.family) == state.path and not row.default_diverged
        )
        update_checkout = (
            remote.behind_branch
            and not row.branch_diverged
            and not state.halted
            and not state.detached
        )
        if not (update_default or update_checkout):
            continue
        jobs.append(
            PullJob(
                path=state.path,
                family=state.family,
                default_branch=remote.default_branch,
                update_default=update_default,
                checkout=remote.branch if update_checkout else None,
                checkout_remote=remote.branch_remote if update_checkout else None,
            ),
        )
    return jobs


def run_step(
    root: Path,
    args: Sequence[str],
    *,
    env: Mapping[str, str] = MappingProxyType({}),
) -> Step:
    """Run one git command in ``root``, keeping its exit code and both streams.

    ``env`` is added to the environment of this process.

    A timeout or a git that cannot run returns a failed step instead of raising.
    """
    try:
        result = subprocess.run(  # noqa: S603
            ["git", "-C", str(root), *args],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=_STEP_TIMEOUTS.get(args[0], PULL_TIMEOUT),
            check=False,
            env={**os.environ, **_PULL_ENV, **env},
        )
    except subprocess.TimeoutExpired:
        return Step(ok=False, out="", err=f"git {args[0]} timed out")
    except (OSError, subprocess.SubprocessError) as exc:
        return Step(ok=False, out="", err=f"git {args[0]} could not run: {exc}")
    return Step(
        ok=result.returncode == 0,
        out=result.stdout,
        err=result.stderr,
    )


def pull_default(
    root: Path,
    *,
    default_branch: str | None = None,
    move: bool = True,
    runner: StepRunner = run_step,
    on_step: StepReport = lambda _step: None,
) -> Outcome:
    """Fetch, move to the default branch and pull, stopping at the first failure.

    ``default_branch`` is the origin's answer where cboard2 has one; None looks the
    branch up locally.

    ``move`` False keeps the checkout: in a repo with another branch checked out,
    the default branch is fast-forwarded through a refspec instead.

    ``on_step`` is called with each step's name as it starts, so a caller waiting
    minutes on a slow origin can say which one is still running.

    Returns an :class:`Outcome` whose ``ok`` is False when a git call fails, rather
    than raising. A working tree with uncommitted changes gets a fast-forward pull,
    and a clean one a rebase.
    """
    if not runner(root, ("rev-parse", "--git-dir")).ok:
        return Outcome(ok=False, message="not a git repository")

    if not move:
        aside = _fast_forward(root, default_branch, runner, on_step)
        if aside is not None:
            return aside

    on_step("fetching")
    fetched = runner(root, ("fetch", "--prune", ORIGIN))
    if not fetched.ok:
        return Outcome(ok=False, message=_reason("fetch failed", fetched))

    branch = default_branch or find_default_branch(root, runner)
    if branch is None:
        return Outcome(
            ok=False,
            message="no default branch found: no origin/HEAD, main or master",
        )

    moved = _checkout(root, branch, runner, on_step)
    if moved is not None:
        return moved

    return _pull(root, branch, runner, on_step)


@dataclass(frozen=True, slots=True)
class _Update:
    """What happened to one branch of a job.

    ``count`` is the number of commits that arrived, or None when ``message`` says
    what happened instead.
    """

    branch: str
    ok: bool = True
    count: int | None = None
    message: str = ""


def run_job(
    job: PullJob,
    *,
    runner: StepRunner = run_step,
    on_step: StepReport = lambda _step: None,
) -> Outcome:
    """Update the branches ``job`` names, without changing which one is checked out.

    Both branches are tried, whatever happens to the first. ``ok`` is True only when
    every one of them is up to date, and the message names each, failures first.
    """
    if not runner(job.path, ("rev-parse", "--git-dir")).ok:
        return Outcome(ok=False, message="not a git repository")

    updates: list[_Update] = []
    if job.update_default:
        updates.append(_update_default(job, runner, on_step))
    if job.checkout is not None and job.checkout_remote is not None:
        updates.append(
            _update_checkout(
                job.path, job.checkout, job.checkout_remote, runner, on_step
            ),
        )
    return Outcome(
        ok=all(update.ok for update in updates),
        message=_combined(updates),
        branch=job.default_branch,
    )


def _update_default(job: PullJob, runner: StepRunner, on_step: StepReport) -> _Update:
    """Bring the default branch up to date through :func:`pull_default`.

    Another worktree that has the branch checked out is a failure here: ``ok`` would
    report a branch as up to date that is still behind.
    """
    root = job.path
    branch = job.default_branch or find_default_branch(root, runner)
    if branch is None:
        return _Update("", ok=False, message="no default branch found")
    if _current_branch(root, runner) != branch:
        worktree = _checked_out_in(root, branch, runner)
        if worktree is not None:
            message = f"{branch} is checked out in {worktree.name}, not updated"
            return _Update(branch, ok=False, message=message)

    before = _ref_sha(root, branch, runner)
    outcome = pull_default(
        root, default_branch=branch, move=False, runner=runner, on_step=on_step
    )
    if not outcome.ok:
        return _Update(branch, ok=False, message=outcome.message)
    return _updated(root, branch, branch, before, runner)


def _update_checkout(
    root: Path,
    branch: str,
    remote_branch: str,
    runner: StepRunner,
    on_step: StepReport,
) -> _Update:
    """Fast-forward the checked-out ``branch`` to ``remote_branch`` on origin.

    The checkout is read after the fetch, which can take a minute, and right before
    the merge: a rebase started in between leaves HEAD detached, and the merge would
    move it. ``--no-autostash`` overrides ``merge.autoStash``, which would stash the
    user's changes and could stop on a conflict when they are applied again.
    """
    on_step(f"fetching {remote_branch}")
    fetched = runner(root, ("fetch", ORIGIN, f"refs/heads/{remote_branch}"))
    if not fetched.ok:
        message = _reason(f"could not fetch {remote_branch}", fetched)
        return _Update(branch, ok=False, message=message)

    if _current_branch(root, runner) != branch:
        message = f"{branch} is no longer checked out, not updated"
        return _Update(branch, ok=False, message=message)
    located = runner(root, ("rev-parse", "--absolute-git-dir"))
    if not located.ok:
        message = _reason(f"could not update {branch}", located)
        return _Update(branch, ok=False, message=message)
    operation = read_operation(Path(located.out.strip()))
    if operation != NO_OPERATION:
        message = f"{operation} in progress, {branch} not updated"
        return _Update(branch, ok=False, message=message)

    before = _ref_sha(root, branch, runner)
    on_step(f"updating {branch}")
    merged = runner(root, ("merge", "--ff-only", "--no-autostash", "FETCH_HEAD"))
    if not merged.ok:
        message = f"could not fast-forward {branch}: {_complaint(merged)}"
        return _Update(branch, ok=False, message=message)
    return _updated(root, branch, remote_branch, before, runner)


def _updated(
    root: Path,
    branch: str,
    remote_branch: str,
    before: str | None,
    runner: StepRunner,
) -> _Update:
    """Count what arrived on ``branch`` since it pointed to ``before``.

    Counted up to the origin's tip, not the local one: a rebase gives the user's own
    commits new shas, and they would be counted as new.
    """
    if before is None:
        return _Update(branch, message=f"fetched {branch}")
    tip = f"refs/remotes/{ORIGIN}/{remote_branch}"
    counted = runner(root, ("rev-list", "--count", f"{before}..{tip}")).out.strip()
    if not counted.isdigit():
        return _Update(branch, message=f"updated {branch}")
    return _Update(branch, count=int(counted))


def _combined(updates: Sequence[_Update]) -> str:
    """Return one message for every branch of a job, failures first.

    The count comes first in each part, because the dashboard's table shows only the
    start of the message.
    """
    alone = len(updates) == 1
    parts: list[str] = []
    for update in sorted(updates, key=lambda update: update.ok):
        if update.count is None:
            parts.append(update.message)
        elif update.count == 0:
            parts.append(f"{update.branch} already up to date")
        else:
            plural = "" if update.count == 1 else "s"
            noun = f" commit{plural}" if alone else ""
            parts.append(f"{update.count} new{noun} on {update.branch}")
    return "; ".join(parts) or "nothing to update"


def _current_branch(root: Path, runner: StepRunner) -> str | None:
    """Return the checked-out branch, or None on a detached HEAD."""
    step = runner(root, ("symbolic-ref", "--short", "HEAD"))
    return step.out.strip() or None if step.ok else None


def _fast_forward(
    root: Path,
    default_branch: str | None,
    runner: StepRunner,
    on_step: StepReport,
) -> Outcome | None:
    """Move the default branch to the origin's tip, leaving the checkout where it is.

    None means this repo needs the checkout-and-pull path after all: the
    default branch is the one checked out, or nothing here names it.

    ``git fetch origin main:main`` writes the local branch and touches neither HEAD
    nor the working tree. Git refuses the refspec when the update is not a
    fast-forward, so a repo that cannot take the update reports git's own
    complaint rather than having its branch rewritten.

    Git also refuses it when any other worktree of the repo has the branch
    checked out. That worktree is a row of its own on the dashboard and pulls the
    branch itself, so this one says so and skips the fetch.
    """
    branch = default_branch or find_default_branch(root, runner)
    if branch is None:
        return None
    current = runner(root, ("symbolic-ref", "--short", "HEAD"))
    if current.ok and current.out.strip() == branch:
        return None

    worktree = _checked_out_in(root, branch, runner)
    if worktree is not None:
        return Outcome(
            ok=True,
            message=f"{branch} is checked out in {worktree.name}, skipped here",
            branch=branch,
        )

    before = _ref_sha(root, branch, runner)
    on_step(f"fetching {branch}")
    step = runner(root, ("fetch", "--prune", ORIGIN, f"{branch}:{branch}"))
    if not step.ok:
        return Outcome(
            ok=False,
            message=_reason(f"could not fast-forward {branch}", step),
            branch=branch,
        )

    where = current.out.strip() if current.ok else "a detached HEAD"
    return Outcome(
        ok=True,
        message=f"{_arrived(root, branch, before, runner)}, still on {where}",
        branch=branch,
    )


def _checked_out_in(root: Path, branch: str, runner: StepRunner) -> Path | None:
    """Return the worktree that has ``branch`` checked out, or None.

    Called after the checkout here is known not to be ``branch``, so any
    worktree the listing names is another one. The porcelain listing is one
    ``worktree <path>`` line per entry, followed by its ``branch`` line.
    """
    listed = runner(root, ("worktree", "list", "--porcelain"))
    if not listed.ok:
        return None
    where: str | None = None
    for line in listed.out.splitlines():
        if line.startswith("worktree "):
            where = line.removeprefix("worktree ")
        elif line == f"branch refs/heads/{branch}" and where is not None:
            return Path(where)
    return None


def _arrived(root: Path, branch: str, before: str | None, runner: StepRunner) -> str:
    """Say how far ``branch`` moved, counted from the sha it pointed to."""
    after = _ref_sha(root, branch, runner)
    if after is None or after == before:
        return f"{branch} already up to date"
    if before is None:
        return f"fetched {branch}"
    counted = runner(root, ("rev-list", "--count", f"{before}..{after}")).out.strip()
    if not counted.isdigit() or counted == "0":
        return f"fast-forwarded {branch}"
    plural = "" if counted == "1" else "s"
    return f"fast-forwarded {branch} by {counted} commit{plural}"


def _ref_sha(root: Path, branch: str, runner: StepRunner) -> str | None:
    """Return the sha of the local ``branch``, or None when it has none here."""
    step = runner(root, ("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"))
    return step.out.strip() or None if step.ok else None


def find_default_branch(root: Path, runner: StepRunner) -> str | None:
    """Name the default branch from ``origin/HEAD``, then from the candidates.

    Returns None when none of them exists. Where ``origin/HEAD`` points to a missing
    ref, this runs ``git remote set-head origin --auto``, which asks the origin and
    rewrites ``origin/HEAD``.
    """
    named = _origin_head(root, runner)
    if named is not None:
        return named
    for candidate in CANDIDATE_BRANCHES:
        if _has_ref(root, f"refs/heads/{candidate}", runner) or _has_ref(
            root,
            f"refs/remotes/origin/{candidate}",
            runner,
        ):
            return candidate
    return None


def _origin_head(root: Path, runner: StepRunner) -> str | None:
    """Read ``origin/HEAD``, repairing it once when it points at a gone ref."""
    named = _symbolic_origin_head(root, runner)
    if named is None:
        return None
    if _has_ref(root, f"refs/remotes/origin/{named}", runner):
        return named

    runner(root, ("remote", "set-head", "origin", "--auto"))
    repaired = _symbolic_origin_head(root, runner)
    if repaired is None:
        return None
    if _has_ref(root, f"refs/remotes/origin/{repaired}", runner):
        return repaired
    return None


def _symbolic_origin_head(root: Path, runner: StepRunner) -> str | None:
    """Return ``origin/HEAD``'s target with the ``origin/`` prefix removed."""
    step = runner(root, ("symbolic-ref", "--short", "refs/remotes/origin/HEAD"))
    if not step.ok:
        return None
    named = step.out.strip().removeprefix("origin/")
    return named or None


def _has_ref(root: Path, ref: str, runner: StepRunner) -> bool:
    return runner(root, ("show-ref", "--verify", "--quiet", ref)).ok


def _checkout(
    root: Path,
    branch: str,
    runner: StepRunner,
    on_step: StepReport,
) -> Outcome | None:
    """Move to ``branch``, or return the failure. None means nothing went wrong."""
    current = runner(root, ("symbolic-ref", "--short", "HEAD"))
    if current.ok and current.out.strip() == branch:
        return None

    on_step(f"checking out {branch}")
    step = runner(root, ("checkout", branch))
    if not step.ok:
        return Outcome(
            ok=False,
            message=_reason(f"could not check out {branch}", step),
            branch=branch,
        )
    return None


def _pull(
    root: Path,
    branch: str,
    runner: StepRunner,
    on_step: StepReport,
) -> Outcome:
    """Bring ``branch`` up to what was fetched, rebasing only a clean working tree.

    A rebase needs a clean working tree; a fast-forward does not, and fails only
    when the branch has commits of its own or the incoming commits touch a file that
    has uncommitted changes. So a dirty working tree gets the weaker update and keeps
    its changes, rather than the pull refusing to run at all.

    ``git pull`` would fetch a second time, so it only runs where the fetch does not
    update ``origin/<branch>``, as in a clone of another single branch.
    ``--fork-point`` is what ``git pull --rebase`` uses: commits that were removed
    from the origin by a force-push are not added again.

    A rebase that stops partway is aborted, so the branch is back at the commit it
    was on. One that was in progress before the pull is the user's, and is kept.
    """
    before = _head_sha(root, runner)
    # Not `git status`: it also lists untracked files, which do not stop a rebase.
    clean = runner(root, ("diff", "--quiet", "HEAD")).ok
    operation = _operation(root, runner)
    if operation == "merge":
        # `git pull` refuses this too, but `git rebase` would drop the merge.
        message = f"merge in progress, {branch} not updated"
        return Outcome(ok=False, message=message, branch=branch)
    on_step(f"pulling {branch}")
    step = runner(root, _pull_args(root, branch, runner, clean=clean))

    if not step.ok:
        message = f"pull failed: {_complaint(step)}"
        if operation != "rebase" and _operation(root, runner) == "rebase":
            message = f"{message}, {_abort_rebase(root, runner)}"
        return Outcome(ok=False, message=message, branch=branch)

    after = _head_sha(root, runner)
    return Outcome(
        ok=True,
        message=_summary(root, before, after, runner, clean=clean),
        branch=branch,
    )


def _pull_args(
    root: Path, branch: str, runner: StepRunner, *, clean: bool
) -> tuple[str, ...]:
    """Return the git arguments that bring the checked-out ``branch`` up to date."""
    tracking = f"refs/remotes/{ORIGIN}/{branch}"
    refspecs = runner(root, ("config", "--get-all", f"remote.{ORIGIN}.fetch"))
    fetched = {
        f"refs/heads/*:refs/remotes/{ORIGIN}/*",
        f"refs/heads/{branch}:{tracking}",
    }
    if fetched.isdisjoint(
        line.removeprefix("+") for line in refspecs.out.splitlines()
    ) or not _has_ref(root, tracking, runner):
        return ("pull", "--rebase" if clean else "--ff-only", ORIGIN, branch)
    if clean:
        return ("rebase", "--fork-point", tracking)
    return ("merge", "--ff-only", tracking)


def _operation(root: Path, runner: StepRunner) -> str:
    """Return the operation in progress in this working tree."""
    located = runner(root, ("rev-parse", "--absolute-git-dir"))
    return read_operation(Path(located.out.strip())) if located.ok else NO_OPERATION


def _abort_rebase(root: Path, runner: StepRunner) -> str:
    """Abort the rebase in progress, and return what to tell the user about it."""
    aborted = runner(root, ("rebase", "--abort"))
    if aborted.ok:
        return "rebase aborted"
    return f"and the rebase could not be aborted: {_complaint(aborted)}"


def _summary(
    root: Path,
    before: str | None,
    after: str | None,
    runner: StepRunner,
    *,
    clean: bool,
) -> str:
    """Say how much arrived, counted rather than read off git's output.

    The last line git prints after a real rebase is a diffstat entry, which
    tells the user nothing about what they just pulled.
    """
    note = (
        ""
        if clean
        else ", fast-forward only because the working tree has uncommitted changes"
    )
    if before is None or after is None or before == after:
        return f"already up to date{note}"

    counted = runner(root, ("rev-list", "--count", f"{before}..{after}")).out.strip()
    if not counted.isdigit() or counted == "0":
        return f"updated{note}"
    plural = "" if counted == "1" else "s"
    return f"pulled {counted} commit{plural}{note}"


def _head_sha(root: Path, runner: StepRunner) -> str | None:
    """Return HEAD's sha, or None when there is no commit to name."""
    step = runner(root, ("rev-parse", "HEAD"))
    return step.out.strip() or None if step.ok else None


def _reason(prefix: str, step: Step) -> str:
    """Return ``prefix`` with git's own first line of complaint, when it gave one.

    A fetch that reached the origin prints ``From <url>`` first, and its complaint
    after that.
    """
    detail = _first_line(step)
    if detail.startswith("From "):
        detail = _complaint(step)
    return f"{prefix}: {detail}" if detail else prefix


def _complaint(step: Step) -> str:
    """Return the line on which git says why a fetch, merge or pull stopped.

    The first line is not it: git prints ``Updating a1b2..c3d4`` on stdout before it
    refuses to overwrite a changed file, and hints before it refuses a branch that
    has diverged. A fetch prints ``From <url>`` first, and marks a branch it did not
    update with ``! [rejected]``.
    """
    lines = step.err.splitlines()
    for index, line in enumerate(lines):
        if line.startswith(" ! ["):
            return " ".join(line.split()[1:])
        if not line.startswith(("error: ", "fatal: ")):
            continue
        # Git lists the files it would overwrite on the lines after, each after a tab.
        files = [
            name.strip()
            for name in takewhile(
                lambda text: text.startswith("\t"), lines[index + 1 :]
            )
        ]
        if files:
            more = f" and {len(files) - 1} more" if len(files) > 1 else ""
            return f"incoming commits change {files[0]}{more} (uncommitted changes)"
        return line.split(": ", 1)[1]
    return _first_line(step) or "git gave no reason"


def _first_line(step: Step) -> str:
    lines = step.text.splitlines()
    return lines[0] if lines else ""
