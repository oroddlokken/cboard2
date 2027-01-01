"""Names vulture cannot see a use for, with the reason each one stays.

Vulture sees a use only in the Python files it scans, so it has no view of an entry
point declared in packaging metadata, of a fixture pytest calls, or of a name inside
a string annotation. Textual's name-based dispatch is handled by ``--ignore-names``
in the justfile instead.
"""

import sys
from pathlib import Path

from textual.worker import Worker

sys.path.insert(0, str(Path(__file__).parent / "tests"))

from cboard2.activity import Entry
from cboard2.board import Board
from cboard2.cli import main
from cboard2.tui import CboardApp
from conftest import _isolated_cache, _isolated_git

Entry.repo_path  # set by the activity reader; no code in src reads it
Board.activity  # the dashboard's activity view calls this; the CLI does not
main  # the cboard console script declared in pyproject.toml
Worker  # named only inside a cast() string annotation, which vulture cannot read
CboardApp.theme  # Textual reads it; only a test sets it here
_isolated_cache  # autouse fixture; pytest calls it, no caller names it
_isolated_git  # autouse fixture; pytest calls it, no caller names it
