"""Fail on figurative verbs in prose; the rule is "Writing prose" in AGENTS.md."""

import ast
import fnmatch
import io
import re
import subprocess
import tokenize
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

# The banned list of the prose-since skill (macsetup's prose_since.py), so this
# test and /prose-since flag the same words.
BANNED = re.compile(
    r"\b(?:holds?|holding|carr(?:y|ies|ied|ying)|lands|landed|sits?|sitting"
    r"|surfaced|surfacing|lives (?:in|on|under)|living (?:in|on)"
    r"|serves? as|stands? as|load-bearing|blast radius|seams?|gated"
    r"|quietly|silently|withh(?:olds?|olding|eld)"
    r"|fan(?:s|ned)?[ -]out|(?:takes?|took|taking) over"
    r"|wins|winning|winners?|losers?|beats?"
    r"|dead|stalled|swallow(?:s|ed)?)\b",
    re.IGNORECASE,
)

EXCLUDED_PREFIXES = (
    # Recorded logs and history: entries already written are records.
    "skill-reviews/",
    ".dogcats/",
    # A copy of macsetup's python-bootstrap skill, taken at the genesis commit.
    ".bootstrap",
)
# Released changelog entries are history; a lock file is generated.
EXCLUDED_NAMES = ("CHANGELOG.md", "*.lock")

COMMENT_MARKERS = {
    ".sh": "#",
    ".toml": "#",
    ".yml": "#",
    ".yaml": "#",
}


class Allowed(NamedTuple):
    """One literal use: where it is, the line it is on, and why it stays."""

    path_glob: str
    line_regex: str
    reason: str


class Hit(NamedTuple):
    """One banned word, with the whole line it is on."""

    path: str
    line_number: int
    word: str
    line: str


ALLOWLIST = [
    Allowed("justfile", r"\bdead code\b", "field term: dead code"),
    Allowed(
        "src/cboard2/remote.py",
        r"so the rule above holds$",
        "logical sense: a rule holds (is true)",
    ),
]


def blank(match: re.Match[str]) -> str:
    """Replace a span with nothing but the newlines inside it."""
    return "\n" * match.group().count("\n")


def markdown_lines(text: str) -> Iterator[tuple[int, str]]:
    """Yield each prose line without its code spans and quoted spans.

    A span may wrap onto the next line, so spans are removed per block: a
    paragraph, a list item, a heading or a table row.
    """
    block: list[str] = []
    start = 1
    fence = ""
    lines = text.split("\n")
    in_frontmatter = lines[0] == "---"

    def flush() -> Iterator[tuple[int, str]]:
        joined = re.sub(
            r"(`+)(?!`).+?(?<!`)\1(?!`)", blank, "\n".join(block), flags=re.DOTALL
        )
        joined = re.sub(r'"[^"]*"|“[^”]*”', blank, joined)
        yield from enumerate(joined.split("\n"), start)

    for number, line in enumerate(lines, 1):
        if in_frontmatter:
            # The quotes around a YAML value are syntax, not a quotation.
            yield number, re.sub(r'^([\w-]+: *)"(.*)"$', r"\1\2", line)
            in_frontmatter = number == 1 or line != "---"
            continue
        marker = re.match(r"\s*(?:[-*>] |\d+\. )?\s*(`{3,}|~{3,})", line)
        if fence:
            if marker and marker.group(1).startswith(fence):
                fence = ""
            continue
        if marker or not line.strip() or re.match(r"\s*([-*+>|#]|\d+\.)", line):
            if block:
                yield from flush()
            block = []
        if marker:
            fence = marker.group(1)
        elif line.strip():
            if not block:
                start = number
            block.append(line)
    if block:
        yield from flush()


def python_lines(text: str) -> Iterator[tuple[int, str]]:
    """Yield the comments and docstring lines of a Python file."""
    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        if token.type == tokenize.COMMENT:
            yield token.start[0], token.string
    lines = text.split("\n")
    documented = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, documented) and ast.get_docstring(node) is not None:
            docstring = node.body[0]
            last = docstring.end_lineno or docstring.lineno
            for number in range(docstring.lineno, last + 1):
                yield number, lines[number - 1]


def comment_lines(text: str, marker: str) -> Iterator[tuple[int, str]]:
    """Yield the lines that are comments from their first character."""
    for number, line in enumerate(text.split("\n"), 1):
        if line.lstrip().startswith(marker) and not line.startswith("#!"):
            yield number, line


def prose_lines(path: str, text: str) -> Iterator[tuple[int, str]]:
    """Yield the (line number, prose) pairs of one file, chosen by its type."""
    suffix = Path(path).suffix
    shebang = text.split("\n", 1)[0] if text.startswith("#!") else ""
    if suffix == ".md":
        yield from markdown_lines(text)
    elif suffix == ".py" or (not suffix and re.search(r"python|uv run", shebang)):
        yield from python_lines(text)
    elif suffix in COMMENT_MARKERS:
        yield from comment_lines(text, COMMENT_MARKERS[suffix])
    elif Path(path).name == "justfile" or (
        not suffix and re.search(r"\b(ba|z)?sh\b", shebang)
    ):
        yield from comment_lines(text, "#")


def is_excluded(path: str) -> bool:
    """Say whether a tracked file is history, copied or generated."""
    name = Path(path).name
    return path.startswith(EXCLUDED_PREFIXES) or any(
        fnmatch.fnmatch(name, pattern) for pattern in EXCLUDED_NAMES
    )


def find_hits(root: Path, paths: list[str]) -> list[Hit]:
    """Return every banned word in the files, sorted by path and line."""
    hits: set[Hit] = set()
    for path in paths:
        file = root / path
        # A tracked file can be deleted and not yet committed; a symlink's
        # target is scanned under its own path.
        if is_excluded(path) or file.is_symlink() or not file.is_file():
            continue
        try:
            text = file.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        lines = text.split("\n")
        for number, prose in prose_lines(path, text):
            for match in BANNED.finditer(prose):
                hits.add(Hit(path, number, match.group(), lines[number - 1].strip()))
    return sorted(hits)


def is_allowed(hit: Hit, entry: Allowed) -> bool:
    """Say whether one allowlist entry covers a hit."""
    return fnmatch.fnmatch(hit.path, entry.path_glob) and bool(
        re.search(entry.line_regex, hit.line)
    )


def rejected(hits: list[Hit], allowlist: list[Allowed]) -> list[Hit]:
    """Return the hits that no allowlist entry covers."""
    return [hit for hit in hits if not any(is_allowed(hit, e) for e in allowlist)]


def stale(hits: list[Hit], allowlist: list[Allowed]) -> list[Allowed]:
    """Return the allowlist entries that cover no hit."""
    return [entry for entry in allowlist if not any(is_allowed(h, entry) for h in hits)]


@pytest.fixture(scope="module")
def repo_hits() -> list[Hit]:
    """Scan every tracked file once for both repository tests."""
    listed = subprocess.run(
        ["git", "ls-files", "-z"],  # noqa: S607
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return find_hits(REPO_ROOT, listed.stdout.rstrip("\0").split("\0"))


def test_prose_has_no_figurative_verbs(repo_hits: list[Hit]) -> None:
    """Report every hit at once, not only the first."""
    if bad := rejected(repo_hits, ALLOWLIST):
        report = [f"{h.path}:{h.line_number}: {h.word}: {h.line}" for h in bad]
        pytest.fail(
            "\n".join([*report, 'See "Writing prose" in AGENTS.md.']), pytrace=False
        )


def test_every_allowlist_entry_matches_a_line(repo_hits: list[Hit]) -> None:
    """Remove an entry once the line it allowed is gone."""
    assert stale(repo_hits, ALLOWLIST) == []


def scan(tmp_path: Path, name: str, text: str) -> list[tuple[int, str]]:
    """Write one file and return its (line number, word) hits."""
    (tmp_path / name).write_text(text)
    return [(hit.line_number, hit.word) for hit in find_hits(tmp_path, [name])]


def test_markdown_hit_has_its_line_number(tmp_path: Path) -> None:
    text = "# Title\n\nFirst line\nthis key holds the token.\n"
    assert scan(tmp_path, "a.md", text) == [(4, "holds")]


def test_markdown_frontmatter_value_is_prose_despite_its_quotes(tmp_path: Path) -> None:
    text = '---\nname: x\ndescription: "a key holds it"\n---\n\nBody.\n'
    assert scan(tmp_path, "a.md", text) == [(3, "holds")]


@pytest.mark.parametrize(
    "text",
    [
        "The tic `load-bearing` is listed.\n",
        'The tic "load-bearing" is listed.\n',
        'The tic "it is\nload-bearing" wraps.\n',
        "Text.\n\n```\nkey holds it\n```\n",
        "- Item\n  ```sh\n  # key holds it\n  ```\n",
    ],
)
def test_markdown_code_and_quotes_are_skipped(tmp_path: Path, text: str) -> None:
    assert scan(tmp_path, "a.md", text) == []


def test_an_unpaired_quote_does_not_hide_the_next_item(tmp_path: Path) -> None:
    text = '- A 5" disk\n- The key holds a "token"\n'
    assert scan(tmp_path, "a.md", text) == [(2, "holds")]


def test_python_comments_and_docstrings_are_scanned(tmp_path: Path) -> None:
    text = '"""A key holds it."""\n\nx = 1  # it lands here\n'
    assert scan(tmp_path, "a.py", text) == [(1, "holds"), (3, "lands")]


def test_python_names_and_strings_are_skipped(tmp_path: Path) -> None:
    assert scan(tmp_path, "a.py", 'holds = "it lands here"\n') == []


def test_shell_comment_lines_are_scanned_by_shebang(tmp_path: Path) -> None:
    text = "#!/usr/bin/env zsh\n# it lands here\necho 'it lands here'\n"
    assert scan(tmp_path, "tool", text) == [(2, "lands")]


def test_an_allowlisted_line_passes_and_a_stale_entry_is_reported() -> None:
    hit = Hit("a.md", 1, "holds", "a person holds the key")
    used = Allowed("*.md", "person holds", "a person is the subject")
    unused = Allowed("*.md", "no such line", "matches nothing")
    assert rejected([hit], [used]) == []
    assert rejected([hit], [unused]) == [hit]
    assert stale([hit], [used, unused]) == [unused]
