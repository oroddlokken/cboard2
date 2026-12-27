# Comparing TUI designs

Read this when a change to the board can look more than one reasonable way. Build
the alternatives as Textual apps and try them side by side in a browser, instead of
describing them.

## Building the designs

Put them in a new folder below `scratch/compare/`, which git ignores: one script per
design, named in the order the panels should have (`A-current.py`, `B-dense.py`). Each
design changes one thing. The first line of the docstring is the caption, and the script
runs its app when started. Code that the designs share goes in a module whose name starts
with `_`.

**To change an existing screen**, subclass the real app and run it on the invented repos
of `demo.py`:

```python
"""Pull progress in the title only."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import demo
from cboard2.tui import CboardApp


class Design(CboardApp):
    """Override what this design changes."""


demo.CboardApp = Design
demo.main()
```

`A-current.py` is the same without a subclass.

**For a new screen**, a small separate Textual app with invented rows is quicker.

## Running them

```bash
just tui-compare-check scratch/compare/<round>
just tui-compare scratch/compare/<round>
```

The first command saves a screenshot of every design in the folder's `check/` and names
those that did not start or that ended. The second prints the address to open, and Ctrl-C
stops everything it started. `--host` listens on another address of this machine, to open
the page on another device.

Switch panels with the buttons: the 1-9 keys go to the app while a panel has the focus.
Each visit starts the script again, so reload the page to see an edit. Restart the command
after adding or renaming a design.

## Invented repos only

Anyone who can reach the address can press every key in the app, pulls included. A design
never reads real repos, git or GitHub: use `demo.demo_app()` or `demo.main()`, which
replace the functions that do.

## The scripts

`scripts/compare_pages.py` and `scripts/tui_compare.py` are copied in unchanged. Do not
edit them here.
