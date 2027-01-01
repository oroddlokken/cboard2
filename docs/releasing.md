# Releasing

Releasing is the user's call. Read this before running anything in it.

## `just release-prep` is irreversible past the PR merge

`just release-prep <version>` runs `just lint-all` and `just test-all`, then checks out
`release/v<version>`. An existing branch that lacks commits from `main` is reset to `main` and later
force-pushed with lease. The script then stamps `CHANGELOG.md`, pushes the branch and a
`vX.Y.Z-rc.N` tag, and opens a pull request if there is none. It keeps running until the pull
request is merged and `publish.yml` has finished; pass `-W` to exit once the pull request is open.

CI on `main` is required too, and the script waits for it while the local checks run. Nothing is
pushed before it has passed. `main` must be pushed, and the release is made from the commit `main` was
on when the script started. `--skip-checks` skips the local run, not CI. `scripts/wait-for-main-ci`
does the waiting. When only `.dogcats/` changed since the last CI run, it uses that run, because
`ci.yml` does not run for such a push.

The branch work happens in this clone rather than in a worktree. The tree has to be clean, and
the script checks out `release/v<version>` and returns you to the branch you started on. The
`just` recipe runs `git pull origin main` after the script.

An existing branch counts whether or not this clone has it. A branch that exists only on origin is
fetched, because a branch created from `main` instead has diverged from the remote branch, and git
rejects its push as a non-fast-forward.

The tag is pushed only after the branch push succeeds, and a rejected push deletes the local tag
and stops. `tests/test_release_prep.py` drives both paths against a bare local remote.

Merging that pull request triggers `.github/workflows/publish.yml`. It tags `vX.Y.Z`, builds the
wheel and sdist, creates the GitHub release, and pushes a formula commit to the
`oroddlokken/homebrew-tap` repo. The merge is the irreversible step, and it is the user's to make.

Run `just release-prep` only when the user names a version and asks for a release, and leave the
merge to them. `just next` reports the candidate patch and minor versions and changes nothing.

The branch name decides whether a release is published. `publish.yml` runs only for a merged pull
request whose head branch starts with `release/v`; merging the same commits any other way
publishes nothing.

`publish.yml` and `ci.yml` both run `just lint-all` and `just test-all`, and each sets up its own
toolchain. A step added to one has to be added to the other, or the failure appears at release
time, when the pull request is already merged into `main`.

## Code that passed CI is not checked again

When its checks have passed, each Python version's job in `ci.yml` saves a marker in the GitHub
Actions cache. The key is the Python version and the output of `scripts/ci-code-hash`: a hash of
every tracked file except `CHANGELOG.md` and `.dogcats/`. `publish.yml` looks for the marker of
3.14, the version it uses.

The release pull request changes only `CHANGELOG.md`, so its CI run, the run after the merge and
`publish.yml` find the marker of the push to `main`, and skip lint and the tests. `just check-sdist`
always runs. Exclude a file from the hash only when no lint or test reads it.

- Without a marker, everything runs. GitHub deletes a marker that no run has read for 7 days.
- "Re-run all jobs" does not look for the marker, so it runs everything. A failed rerun does not
  delete the marker.
- A run on `main` cannot read a marker that a pull request saved.

A push that changes only `.dogcats/` does not start `ci.yml`.

## Homebrew formula

`scripts/homebrew-formula.rb.in` is the source of `Formula/cboard2.rb` in the tap repo. Edit the
template, never the file in the tap: each release writes the whole file again. A template change
reaches Homebrew users with the next release.

`publish.yml` runs two scripts:

1. `scripts/homebrew-bundle <tag>` builds `cboard2-homebrew-<version>.tar.gz` with the wheel and a
   `requirements.txt` that contains the versions and hashes from `uv.lock`. It is published with the
   GitHub release.
2. `scripts/update-homebrew <tag> <tap checkout>` downloads the bundle, checks what it contains and
   writes the formula. It fails before it writes anything when the download is missing or wrong.

Homebrew users get the dependency versions in `uv.lock`, so a security fix in a dependency reaches
them only through a cboard2 release. pip installs wheels only, so each runtime dependency needs a
wheel for the formula's Python version on macOS and Linux. A dependency with a compiled extension
module may also need `preserve_rpath` in the template, because Homebrew rewrites library IDs on
macOS.

No workflow installs the formula. After you change the template, install it from a local tap on
macOS (`brew tap-new --no-git local/cboard2test`) and in a `homebrew/brew` container.
`RELEASE_BASE_URL` makes `update-homebrew` read the bundle from a `file://` directory.

The formula file keeps the distribution's name while the command is `cboard`, so
`brew install oroddlokken/tap/cboard2` installs the `cboard` command and links it into Homebrew's
`bin` directory, which is on PATH.

The `update-homebrew` job reads `HOMEBREW_TAP_TOKEN` from this repo's secrets — a PAT with
`contents:write` on the tap. The publish job probes that write access ahead of the tag push, so a
token that can only read the tap fails the release before anything is published.

## Rerun a failed publish

Use "Re-run failed jobs" on the publish run. The tag step accepts `vX.Y.Z` when it is already on the
merge commit, and fails when it is on another commit.

## `just check-sdist` guards the sdist

`scripts/check-sdist` fails a source distribution (sdist) over 1 MiB or one that contains a
top-level entry outside its allowlist. The include-list in `pyproject.toml` is what keeps the sdist
to `src/`, `docs/` and the top-level files it names; nothing else notices that section being
loosened.

It runs on every pull request in `ci.yml`, and in `publish.yml` ahead of the tag push, because that
push is the first irreversible step. A directory that belongs in the sdist goes into the
include-list and into `ALLOWED` in the script. A cache belongs in the root `.gitignore`, which is
the copy hatchling reads.
