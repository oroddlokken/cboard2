#!/usr/bin/env python3
"""Take the screenshot in README.md again: the dashboard on the repos of demo.py.

Run it with ``just readme-screenshots``. The repos are invented, so no private repo
name can be in the image.
"""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import demo  # noqa: E402

OUT = ROOT / "assets" / "cboard2.png"

SIZE = (146, 40)
"""Columns and rows of the terminal."""


async def dashboard_svg() -> str:
    """Return the dashboard as an SVG image, after the invented remote read."""
    demo.READ_SECONDS = 0.0
    app = demo.demo_app()
    async with app.run_test(size=SIZE) as pilot:
        # Not wait_for_complete: it raises when a poll is replaced by a newer one.
        while any(not worker.is_finished for worker in app.workers):
            await pilot.pause(0.1)
        await pilot.pause()
        return app.export_screenshot(title="cboard")


def save_png(svg: str) -> None:
    """Draw the SVG in Chromium and save it as :data:`OUT`."""
    # The SVG loads its font from a CDN. Use one of this machine.
    svg = re.sub(r"@font-face\s*\{.*?\}", "", svg, flags=re.DOTALL)
    svg = svg.replace("Fira Code", "Menlo, DejaVu Sans Mono")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(
            viewport={"width": 1600, "height": 1100}, device_scale_factor=2
        )
        page.set_content(f"<style>body{{margin:0}}svg{{display:block}}</style>{svg}")
        page.locator("svg").first.screenshot(path=OUT, omit_background=True)
        browser.close()


def main() -> None:
    """Take the image."""
    save_png(asyncio.run(dashboard_svg()))
    print(f"{OUT.relative_to(ROOT)}  {OUT.stat().st_size // 1024} KB")


if __name__ == "__main__":
    main()
