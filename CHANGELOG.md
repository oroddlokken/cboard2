# CHANGELOG

## [Unreleased]

### Added

- **`cboard pull` pulls every repo that is behind its origin, without opening the dashboard.** It reads the origins now, does what `A` does and prints one line per repo as it finishes. It exits 1 when a pull failed or no origin could be read (closes cboard2-546c).
- **`cboard pull --exclude NAME` leaves out a repo and its worktrees.** Use it when another script updates that repo at the same time. It can be given more than once, and a name that matches no repo prints a note without changing the exit code (closes cboard2-tgic).
- **`cboard pull` says why an origin could not be read.** The reason is in parentheses after the repo's name, such as `widgets (timed out after 15s)` or git's own error, without the credentials in a URL. An origin on GitHub is still only named (closes cboard2-snc7).

### Changed

- **`cboard pull` waits up to 15 seconds for origins that are not on GitHub.** It reported an origin as unread after 5, which a slow GitLab server can need. The dashboard still waits 5 (closes cboard2-2ix1).
- **A pull of a checked-out default branch fetches once instead of twice.** It now rebases or fast-forwards onto the `origin/<branch>` it has fetched, where `git pull` fetched again. A repo with a merge in progress is left alone, and the message says so (closes cboard2-l4xk).
- **`P`, `A` and `cboard pull` update eight repos at once instead of four** (closes cboard2-wb4l).
- **Pulls share one SSH connection per host.** Connecting to github.com took over a second for each fetch. The connection is closed when cboard exits, and your own `GIT_SSH_COMMAND`, `core.sshCommand` or `ControlPath` is used instead where there is one (closes cboard2-37oq).
- **The table fits 100 columns and puts the repos that are behind first.** Active is now the first column and the commit subject the last, an empty cell means nothing to report, and review-requested pull requests have a column of their own. `A` shows each repo's progress in the Remote column. The result, with the reason for each failure, stays above the table until `escape`, instead of one notification per repo (closes cboard2-qwln).
- **`A` also updates a checked-out branch that is behind its origin.** It is only ever fast-forwarded: uncommitted changes stay, and a repo with an operation in progress keeps its checkout (closes cboard2-62cl).
- **A branch that has diverged from origin says `diverged` instead of `behind`.** `A` and `cboard pull` leave it alone, so it no longer fails on every run. A checked-out default branch without uncommitted changes is still rebased (closes cboard2-21jc).
- **`P` asks before it switches branches.** With another branch checked out, the first `P` names both branches and any uncommitted changes, and a second `P` goes ahead (closes cboard2-1oy0).

### Fixed

- **The dashboard keeps refreshing while eight pulls run.** On a machine with four cores or fewer, the pulls used every thread the refreshes needed, and with two cores only six ran at once (closes cboard2-3nv9).
- **`D` shows an error when the `dormant` key in the config file cannot be edited.** The dashboard exited with an exception when the key was not a list, or the list was not closed (closes cboard2-2ivk).
- **A failed pull shows git's reason.** The message was the first line git printed, often `From <origin url>`. It is now the line that says what went wrong, such as `could not apply 6a2ba5d... Fix login` (closes cboard2-38nu).
- **A pull that stops during its rebase aborts it.** After a conflict, for example, the repo was left with a rebase in progress and a detached HEAD. The branch now returns to the commit it was on, and the message says so. A rebase you started yourself is kept (closes cboard2-1vva).

### Development

- **`just release-prep` requires green CI on `main` before it pushes a tag.** It waits for CI while the local checks run, and releases the commit `main` was on when it started. `main` must be pushed, and `--skip-checks` skips only the local checks (closes cboard2-jga1).
- **`just readme-screenshots` takes the image in the README again.** It opens `demo.py` without a terminal and saves `assets/cboard2.png`, which showed the old table (closes cboard2-3e06).
- **CI skips lint and the tests for code that already passed.** A release pull request changes only `CHANGELOG.md`, so a release runs them 3 times on GitHub, once per Python version, instead of 10. "Re-run all jobs" still runs everything, and a push that changes only issues starts no run.
- **`just lint-all` and CI also run ty, pinned to 1.5.0.** Pyright still runs, and `just lint-ty` runs ty alone (closes cboard2-3618).

## 0.3.0 (2026-12-24)

### Fixed

- **`A` no longer checks out the default branch in repos that have another branch checked out.** The behind marker is about the default branch, not about the checked-out branch, so `A` also pulled repos that had a feature branch with an open pull request checked out, and checked out `main` in them. Where the default branch is not the one checked out, `A` now runs `git fetch origin main:main`: the local `main` moves, HEAD and the working tree stay. Git rejects that refspec update when it is not a fast-forward, so when `main` has diverged, `A` shows git's rejection and `main` is not rewritten. `P` is unchanged — it names one repo the user picked, and checking it out is what they asked for.
- **A pull always uses `origin`.** `P`, and `A` in a repo with its default branch checked out, ran `git fetch` and `git pull` without a remote, so a branch that tracks another remote was updated from that one. Both now name `origin`, which is the only remote cboard2 reads. A repo with no `origin` now fails at the fetch.
- **A config file that cannot be read is an error.** Wrong permissions, for example, gave the default settings with no message. Only an absent file means defaults now.
- **A changed upstream is shown at the next poll.** After `git branch -u`, the branch was still compared with its old upstream until a ref or a HEAD changed.
- **One busy repo no longer fills the activity feed.** Every repo gets an even share of the feed's limit first, and room that is left over goes to the newest entries of the others.
- **A failed download during `brew upgrade` no longer replaces a working `cboard` with a broken one.** The formula installed Textual after Homebrew had linked the new version. It now installs every dependency before that (closes cboard2-579y).

### Changed

- **`cboard json` renames five keys in each row's `remote` object.** `default_known`, `branch_known`, `prs_known` and `review_prs_known` are now `default_answered`, `branch_answered`, `prs_answered` and `review_prs_answered`, and `branch_remote` is now `origin_branch`: it contains the name of the checked-out branch on origin, not the name of a remote. The values are unchanged. The remote cache file is now version 6 and uses the new key names, so a cache written by an earlier version is discarded on load and the next remote read rewrites it.
- **The Homebrew formula runs on `python@3.14`, the interpreter `dogcat` already uses.** With `python@3.13` and `python@3.14` both installed, each patch release of either left its unbottled dependents outdated, and `brew upgrade` skipped them with a warning. One interpreter means one `brew reinstall` after a bump covers all three tools. `requires-python` stays `>=3.13`.
- **Homebrew installs the dependency versions cboard2 was tested with.** The formula installs the versions and hashes from `uv.lock`, not the newest ones on PyPI, and no longer uses packages from Homebrew's shared Python (closes cboard2-579y).

### Development

- **`just release-prep` creates a new release branch from `main`.** It started from whatever was checked out, so a run from a feature branch included that branch's commits.
- **Dependencies move to latest: ruff 0.17.1 and pyright 1.1.414.**
- **CI runs on Python 3.13, 3.14 and 3.15.** The 3.14 and 3.15 classifiers are added, and the publish workflow tests on 3.14, the version Homebrew users get; `requires-python` stays `>=3.13`.
- **A failed publish can be rerun, and the release writes the whole Homebrew formula.** A rerun stopped at the existing tag. `scripts/homebrew-formula.rb.in` is now the source of the formula, and the tap is left unchanged when the bundle cannot be downloaded or is incomplete (closes cboard2-579y).

## 0.2.2 (2026-09-07)

### Added

- **`A` pulls every visible repo the last remote read found behind, so one keypress brings the board up to date.** `P` pulls the row under the cursor, which meant one keypress per repo and a cursor move between each. `A` puts every visible row whose default branch is behind through the same queue, which already runs four pulls at a time and reports each one as it lands. A repo the remote read says nothing about is skipped, so a board with remote reads off pulls nothing rather than fetching every repo it can see.

## 0.2.1 (2026-09-07)

### Fixed

- **A column stays as wide as its widest cell, so the PR column no longer reads `2` where it means `2 to review`.** The table is painted before the first remote read answers, when the PR cell is `?` and the column is as wide as its header. Textual grows an auto-width column when a row is added and leaves it alone when a cell is overwritten, so every reading after that first paint was cut to two characters until `r` rebuilt the table. Each repaint now asks for the width back, and only for a cell that grew: a narrower one sends Textual over every cell in the column, and the two age columns shorten on the poll.

## 0.2.0 (2026-09-06)

## 0.1.3 (2026-09-06)

## 0.1.2 (2026-09-05)

### Development

- **A release stops before its tag when `HOMEBREW_TAP_TOKEN` cannot push to the tap.** v0.1.1's `update-homebrew` job made its formula commit and then took a 403 on the push, after the tag and the release were already public. The publish job now probes `info/refs?service=git-receive-pack` with the token, the endpoint git itself hits, and fails there naming the token and the fix. Reading `permissions.push` from the repository API would have passed: it reports the authenticated user's role, which is push for the owner however narrow the token.

## 0.1.1 (2026-09-05)

### Development

- **The published sdist is 59 KiB instead of 1.29 MiB.** `pyproject.toml` declared only `[tool.hatch.build.targets.wheel]`, so hatchling swept the working tree into the tarball. v0.1.0 shipped `assets/cboard2.png` at 1.2 MiB and the `.dogcats` issue store at 839 KiB, plus `CLAUDE.md`, `.github/`, `tests/` and `demo.py`. The new `[tool.hatch.build.targets.sdist]` section is an include-list, so the next unignored directory at the repo root stays out by default. `just check-sdist` fails a tarball over 1 MiB or carrying a top-level entry outside its allowlist. It runs on every pull request and in `publish.yml` ahead of the tag push, the first irreversible step.

## 0.1.0 (2026-09-05)

### Added

- **A repo's linked worktrees get rows of their own**, indented as `  ⑂ worktree`, including one kept inside its repo where the directory walk never reaches it. Every sort order paints a repo and its worktrees as one block, placed where the group's most interesting member falls. The origin URL, the open PRs and the default branch are read once per repo and shown on each of its worktrees, since they share `refs`.
- **A repo past `worktree_limit` (default 5) folds its remaining worktrees behind one `  ⑂ 10 more worktrees` row.** `enter` on that row shows them all and `enter` again folds them back, so a repo with thirty worktrees no longer owns the screen.
- **The Remote column names the checked-out branch when it is behind its own remote branch**, ahead of the default branch, because that is the branch the user is standing on. A branch tracking a remote other than its own name is left unanswered rather than compared against the wrong ref.
- **The PR column counts the pull requests waiting on the user's review** beside their own open ones: `2 ✗  3 to review`. The two are separate counts because one is theirs to land and the other is somebody else's to unblock.
- **The State column reports a halted merge or rebase, conflicted paths and the stash depth.** `U2` is two conflicted paths, `rebase` a rebase stopped in the middle, `stash 2` two entries. None of it costs a third git call: `MERGE_HEAD`, `rebase-merge` and the stash reflog are files in the git directory, read where they sit.
- **`/` filters repos by name as you type, and `escape` clears it.** It composes with the `d` `u` `b` `p` toggles rather than replacing them.

### Changed

- **A repo's name takes a color derived from its origin's host and owner**, so every clone under one owner matches at a glance. `origin_colors = false` turns it off.
- **A non-GitHub origin's default branch comes from `git ls-remote --symref origin HEAD`**, with the checked-out branch named as an extra ref, so a GitLab or self-hosted remote reports both branches' behind-ness. Those repos show no PRs, which needs `gh`.

### Development

- **`just release-prep` waits for the first PR check to register instead of dying on an empty rollup.** `gh pr checks --watch` ran seconds after `gh pr create`, and gh exits non-zero for an empty rollup exactly as for a failed check. The first real release run stopped there, after the branch, the RC tag and the PR had already landed. The poll counts the rollup with `gh pr view --json statusCheckRollup`, which the status summary already calls, and gives up after 150 seconds.
