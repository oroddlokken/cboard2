# cboard2

A terminal dashboard over every git repo on your disk. It walks `~/git`, polls
each repo's state from git every two seconds, and puts the repos that are behind their
origin at the top, then the most recently active.

![The cboard2 dashboard](assets/cboard2.png)

## Requirements

Python 3.13 or later and git. A GitHub repo needs [`gh`](https://cli.github.com)
authenticated for its Remote and PR columns; without it those cells read `?` and
the rest still works.

## Install

```bash
brew install oroddlokken/tap/cboard2
cboard
```

The formula keeps the project's name; the command it installs is `cboard`.

From a checkout:

```bash
uv tool install .
cboard
```

## The dashboard

Each row is one repo:

| Column | Content |
|--------|---------|
| Active | When the repo was last active: the newer of its last HEAD movement and its last working-tree edit |
| Repo, Branch | Name and current branch. The bar beside the name is given a color per origin host and owner, so repos under one owner match |
| State | `S2 M1 ?3` is two staged files, one unstaged, three untracked. `U2` is two unmerged paths, `rebase` a rebase in progress, `stash 2` two stash entries. Red means a merge, rebase, cherry-pick, revert or bisect is in progress, or a path is unmerged |
| `↑↓` | Commits ahead of and behind the upstream |
| Remote | Which branch is behind its branch on origin: `behind origin` is the checked-out branch, `behind main` the default one. `diverged` is a branch with new commits both here and on origin: `A` leaves it for you to rebase or merge. `PR #12 merged` is a checked-out branch whose pull request is merged, and it is shown instead of either behind marker. During a pull, the step it has reached and then its result |
| PR, Review | `2 ✗` is two of your open pull requests with one failing its checks. Review is the number of review-requested pull requests. Pull requests come from GitHub; the branches come from any origin |
| Last commit | Age of the last commit, where it differs from Active, and its subject |

An empty cell means there is nothing to report, and `?` that the origin has not been
read. Repos that `A` would pull are first, on a tinted background.

Active counts working-tree edits, not just commits, so an hour of uncommitted
work still sorts you to the top of the repos that are not behind.

| Key | Does |
|-----|------|
| `enter` | On a fold row, expand or collapse that repo's remaining worktrees. Otherwise detail for the selected repo: remote state, your open pull requests, the review-requested pull requests, any operation in progress and the stash entries, changed files, branches, recent HEAD movements |
| `a` | Activity feed across all repos, read from their reflogs |
| `d` `u` `b` `p` | Filter to dirty / ahead / behind / has-open-PR |
| `/` | Filter by repo name as you type; `escape` clears it. Composes with the toggles above |
| `s` | Sort by recent, name, or dirty |
| `t` | Window: all, 1h, 1d, 7d, 30d |
| `D` | Toggle the selected repo dormant, and write that to the config file |
| `P` | Check out the default branch and pull it. With another branch checked out, it asks first, and a second `P` goes ahead |
| `A` | Pull every visible repo that is behind, eight at a time: its default branch, and its checked-out branch by fast-forward only. Every repo keeps the branch it has checked out. A checked-out branch is left alone while a merge, rebase or similar is in progress |
| `escape` | Cancel the question `P` asked, or dismiss the result of a pull |
| `r` `R` | Search the roots again, poll now and sort the rows again; `R` also ignores the dormant interval and runs a remote read when `remote` is on. The 2-second poll updates the cells but keeps the row order until a repo is added to or removed from the visible rows |
| `q` | Quit |

The line above the table says how many repos are behind, then how many pulls have
finished, then the result with the reason for each failure. The result stays, and the
rows keep their order, until `escape`.

`P` and `A` are the only keys that write to a repo. Everything else reads.

## Scripting

```bash
cboard ls                  # the table, as plain columns
cboard ls --remote         # add the remote columns, served from the cache
cboard json --since 2h     # the same rows as JSON
cboard json --limit 10     # at most 10 rows, the most recently active family first
cboard busy --since 5m     # exit 0 if any repo was active in the last 5 minutes
cboard busy --remote       # exit 0 if anything is behind or has a pull request too
cboard pull                # pull every repo that is behind, as A does
cboard pull --exclude api  # the same, without api and its worktrees
```

`busy` is meant for a tmux statusline or a shell guard. `--since` takes `30s`,
`5m`, `2h`, `1d`. `--remote` counts a repo that is behind its origin, has an open pull request or
has a review-requested pull request as busy, alongside local activity, and reads
the cache rather than the network. `--refresh` queries GitHub and the origins now
instead, and implies `--remote`.

`pull` reads the origins now and prints one line per repo as it finishes. It exits 1
when a pull failed or no origin could be read, and 2 when `remote` is `false`.
`--exclude NAME` leaves out a repo and its worktrees, for a script that updates that
repo at the same time. It can be given more than once, and a name that matches no repo
prints a note and does not change the exit code.

## Config

`~/.config/cboard2/config.toml`, or `$XDG_CONFIG_HOME/cboard2/config.toml`.
Every key has a default, so the file is optional.

```toml
roots = ["~/git", "~/work", "~/src/one-repo"]
max_depth = 2
dormant = ["~/git/old-thing"]
```

| Key | Default | Meaning |
|-----|---------|---------|
| `roots` | `["~/git"]` | Directories to search for repos. A root can also be a single repo, such as `~/src/one-repo`; the other repos in `~/src` are then not watched |
| `max_depth` | `1` | Levels below a root to descend. Use `2` for `~/git/<org>/<repo>` |
| `dormant` | `[]` | Repos polled once per dormant interval instead of every 2 seconds |
| `dormant_interval` | `4h` | How often a dormant repo is polled |
| `remote` | `true` | Whether to query GitHub and the origins at all |
| `remote_interval` | `5m` | How often to ask |
| `origin_colors` | `true` | Whether the bar beside a repo's name is colored by its origin's host and owner |
| `worktrees` | `true` | Whether a repo's linked worktrees get rows of their own |
| `worktree_limit` | `5` | Worktree rows rendered per repo before the rest are collapsed into one fold row |

A dormant repo is still found by the walk, listed and readable. It is polled
rarely, so a shelf of archived repos costs nothing per second. `CBOARD2_CONFIG`
overrides the path.

A linked worktree gets a row of its own, indented as `  ⑂ worktree`, including
one kept inside its repo where the walk would never reach it. Every sort order
renders a repo and its worktrees (its family) together, placed where the
family's first-sorted member falls. The origin URL, the open pull requests and
the default branch are read once for a repo and shown on every one of its worktrees, since they
share `refs`. A repo past `worktree_limit` renders its most recently active
worktrees and collapses the rest into a `  ⑂ 10 more worktrees` row; `enter` on
that row expands it, and `enter` again collapses it.

## Where the numbers come from

The local git columns are read with two commands per repo. `status --porcelain=v2 --branch` gives the
branch, dirty counts and ahead/behind; `log -1` gives the HEAD subject and its age.
Both run across a thread pool: 94 repos in 0.28s on the author's machine, which
makes a 2-second poll affordable. A merge or rebase in progress and the number of stash
entries cost no further git command: `MERGE_HEAD`, `rebase-merge` and the stash
reflog are files in the git directory, and are read there.
The `--no-optional-locks` flag keeps the poller from taking `.git/index.lock`
while you are running git yourself.

Recent activity comes from each repo's reflog, which already records every HEAD
movement with a timestamp and a verb. Working-tree edits change nothing under
`.git`, so "last edited" is the newest mtime among the paths git reports dirty.

The remote columns come from two `gh search prs` calls — one for the pull requests
you wrote, one for the review-requested pull requests — and from GraphQL queries,
each for a batch of repos, for default branches, checked-out branches, the merged pull request of each
checked-out branch and each pull request's checks rollup. An origin off GitHub
gets `git ls-remote --symref origin HEAD` instead, with the
same branches named as extra refs, so a self-hosted or GitLab remote still
reports both; those repos show no pull requests and no merged marker. The remote
reads never fetch: rewriting `refs/remotes/origin/*` under you would change what
your next `git log` shows. `P`, `A` and `cboard pull` do fetch.

Those fetches share one SSH connection per host, which is closed when cboard exits.
With `GIT_SSH_COMMAND`, `GIT_SSH`, `core.sshCommand` or a `ControlPath` for the host
in your SSH config, cboard leaves SSH to your own setup.

A checkout is compared against the branch its upstream names, or against the
same name on `origin` when it tracks nothing. A branch that tracks another remote
is not compared, and the `↑↓` column keeps its own meaning: it is read from your
remote-tracking refs, which are updated only when you, `P`, `A` or `cboard pull` fetch.

## Development

```bash
uv sync --group dev
just --list
```

`just lint-all` runs ruff, ty and pyright. `just test` runs the suite; `just
test-changed` runs only what your edits touched.
