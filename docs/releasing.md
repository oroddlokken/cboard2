# Releasing

Releasing is the user's call. Read this before running anything in it.

## `just release-prep` is irreversible past the PR merge

`just release-prep <version>` runs `just lint-all` and `just test-all`, stamps `CHANGELOG.md`,
resets an existing `release/v<version>` branch to `main`, force-pushes it with lease, pushes a
`vX.Y.Z-rc.N` tag, and opens a pull request.

The branch work happens in this clone rather than in a worktree. The tree has to be clean, and
the script checks out `release/v<version>` and returns you to the branch you started on.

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

## Homebrew formula

`publish.yml` rewrites the `url` and `sha256` fields in `Formula/cboard2.rb` in the tap repo and
pushes the commit, so a version bump needs no hand edit and a hand edit is overwritten by the next
release.

Hand edits cover structural changes only: a new runtime dependency, a changed entry point. Wait for
user confirmation before making one, and say so when a CLI change requires it.

The formula file keeps the distribution's name while the command is `cboard`, so
`brew install oroddlokken/tap/cboard2` installs the `cboard` command and links it into Homebrew's
`bin` directory, which is on PATH.

The tap is a separate repo with no checkout under `~/git`. Clone it before editing rather than
assuming a nearby directory is it.

The `update-homebrew` job reads `HOMEBREW_TAP_TOKEN` from this repo's secrets — a PAT with
`contents:write` on the tap. The publish job probes that write access ahead of the tag push, so a
token that can only read the tap fails the release before anything is published.

## `just check-sdist` guards the sdist

`scripts/check-sdist` fails a source distribution (sdist) over 1 MiB or one that contains a
top-level entry outside its allowlist. The include-list in `pyproject.toml` is what keeps the sdist
to `src/`, `docs/`
and three files; nothing else notices that section being loosened.

It runs on every pull request in `ci.yml`, and in `publish.yml` ahead of the tag push, because that
push is the first irreversible step. A directory that belongs in the sdist goes into the
include-list and into `ALLOWED` in the script. A cache belongs in the root `.gitignore`, which is
the copy hatchling reads.
