# Agent Instructions

## Issue tracking

This project uses **dcat** for issue tracking. Run `dcat prime --opinionated` at the start of each session to load the workflow, then `dcat list --agent-only` to see open issues. Work bugs before features and high priority before low; deviate only on explicit user instruction.

Make a separate parallel Bash tool call per `dcat` command. Chaining them with `&&` and `echo` separators merges the output into one stream, so a failure in the middle is easy to miss.

Mark an issue `in_progress` at the moment you start it, and `in_review` once its work is done. The status is how the user sees what you are working on right now, so it is only useful while it stays accurate.

Working several related issues at once is fine. Mark only the ones you have actually started — a whole backlog marked `in_progress` conveys nothing. On a priority conflict, ask which to take first.

When the user raises a new bug, feature, or anything else that warrants a code change, ask whether to create an issue before writing code. Set labels with `--labels` drawn from the issue's content: `cli`, `tui`, `api`, `docs`, `testing`, `refactor`, `ux`, `performance`.

When research or discussion produces findings relevant to an existing issue, ask these as two separate questions, in order:

1. "Should I update issue [id] with these findings?"
2. "Should I start working on the implementation?"

Keep them separate — the user may want the findings recorded without starting work, and one combined question forces a single answer to both.

### Closing issues

Wait for explicit user approval before closing any issue. `dcat reopen` exists, but reopening loses the workflow state the issue had, so a premature close costs more than the extra turn.

1. Set status to `in_review`: `dcat update --status in_review $issueId`
2. Tell the user the issue is ready for testing
3. Ask: "Can I close issue [id] '[title]'?"
4. Run `dcat close` after the user confirms

## Releasing

`docs/releasing.md` covers `just release-prep`, the step past which a release cannot be undone, and the Homebrew formula. Read it before running any release command.

## Writing prose

Applies to the README, AGENTS.md, CHANGELOG entries, docstrings, comments,
help text, printed and logged messages, TUI labels, and dcat issues.

Test each verb whose subject is a system, a file, a repo or a number: picture
the subject physically doing it. If it cannot, write the verb that names what
happens.

- Write is / are / has / contains, not "holds", "carries", "sits",
  "serves as", "represents".
- "lands" -> is written / is shown / is fetched; "lives in" -> is in;
  "surfaces" -> appears / is shown; "feeds" -> is passed to; "wins" /
  "beats" -> is preferred over / is sorted first.
- "silently" / "quietly" -> say what is or is not printed, logged or shown.
- "load-bearing", "blast radius", "seam", "gated" -> name the reason or the
  files and settings affected.

Use the accepted term of the field first (git: a repo is fetched, a branch is
ahead of or behind its upstream, the index is locked; GitHub and `gh`: a pull
request is open, merged or closed; the terminal and Textual: a widget is
mounted, a row is rendered, a key is bound), then a vendor's documented term,
and a word of our own only where neither exists. Use one term for each thing
and one verb for each action, repeated exactly.

`tests/test_prose_verbs.py` fails on most of these words, and only in comments,
docstrings and Markdown files; it does not read help text, printed messages or
CHANGELOG.md. Add a literal use to `[[allow]]` in `tests/prose_guard.toml` with
the reason, rather than rewording around the test. `tests/prose_guard.py` is a
copy: do not edit it.
