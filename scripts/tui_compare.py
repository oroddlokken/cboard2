#!/usr/bin/env python3
"""Show several Textual designs in numbered browser panels, to choose by eye.

Each NAME.py in FOLDER is one design: a script that runs its app when started.
A name that starts with "_" is a module the designs share, not a design. The
first line of a design's docstring is its caption.

Every design gets its own textual-serve server on a free port, and
compare_pages.py, in the same folder as this script, serves the panels. The
terminal's WebSocket connects straight to the design's server, so anyone who can
reach --host can use the apps: serve invented data only.

--check opens every design in Chromium instead, saves a screenshot of each in
FOLDER/check, reports the designs that did not start or that ended, and exits.
It needs Playwright; everything else needs textual-serve and Python 3.11 or newer.
"""

from __future__ import annotations

import argparse
import ast
import importlib.metadata
import json
import logging
import multiprocessing
import os
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from textual_serve.server import Server

if TYPE_CHECKING:
    from collections.abc import Sequence
    from multiprocessing.process import BaseProcess

    from aiohttp import web

COMPARE_PAGES = Path(__file__).resolve().parent / "compare_pages.py"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 49980
"""The index page's port; the panels take the ports after it."""

START_TIMEOUT = 15.0
"""Seconds the designs' servers have to start answering."""

STOP_TIMEOUT = 5.0
"""Seconds a server has to stop before it is killed."""

CHECK_VIEWPORT = {"width": 1440, "height": 900}
"""The browser window --check uses, in CSS pixels."""

DRAW_TIMEOUT = 15.0
"""Seconds --check waits for a design's first output, and then for it to stop changing."""

SETTLE_INTERVAL = 0.5
"""Seconds between two screenshots that must be equal before --check keeps the last."""

ANY_ADDRESS = frozenset({"", "0.0.0.0", "::"})  # noqa: S104 - refused, not bound
"""Hosts that name no address a browser can connect to."""


class CompareError(Exception):
    """The comparison cannot start; the message says why."""


@dataclass(frozen=True, slots=True)
class Design:
    """One script in the folder, and where its server listens."""

    path: Path
    caption: str
    host: str
    port: int

    @property
    def url(self) -> str:
        """Return the address of the design's own server."""
        return f"http://{self.host}:{self.port}"


class QuietServer(Server):
    """A textual-serve server that prints problems only.

    Its banner names the design's own address and its request log scrolls away
    the address to open, which compare_pages.py prints.
    """

    def initialize_logging(self) -> None:
        """Log warnings and errors, not every request."""
        logging.basicConfig(level=logging.WARNING)

    async def on_startup(self, app: web.Application) -> None:
        """Print no banner."""


def caption_of(path: Path) -> str:
    """Return the first line of a design's docstring, or its name without one.

    Raises ``CompareError`` when the file is not valid Python.
    """
    try:
        docstring = ast.get_docstring(ast.parse(path.read_bytes()))
    except SyntaxError as exc:
        msg = f"{path} is not valid Python: {exc}"
        raise CompareError(msg) from exc

    return docstring.splitlines()[0] if docstring else path.stem


def free_ports(host: str, count: int) -> list[int]:
    """Return ``count`` different ports nothing listens on at ``host``.

    Raises ``CompareError`` when ``host`` is not an address of this machine.
    """
    sockets: list[socket.socket] = []
    try:
        for _ in range(count):
            sock = socket.socket()
            sockets.append(sock)
            sock.bind((host, 0))

        return [sock.getsockname()[1] for sock in sockets]
    except OSError as exc:
        msg = f"cannot listen on {host}: {exc}"
        raise CompareError(msg) from exc
    finally:
        for sock in sockets:
            sock.close()


def find_designs(folder: Path, host: str) -> list[Design]:
    """Return the designs in ``folder``, sorted by name, each with a free port.

    Raises ``CompareError`` when there are none.
    """
    paths = sorted(p for p in folder.glob("*.py") if not p.name.startswith("_"))
    if not paths:
        msg = f"{folder} has no designs: add one NAME.py for each"
        raise CompareError(msg)

    ports = free_ports(host, len(paths))

    return [
        Design(path.resolve(), caption_of(path), host, port)
        for path, port in zip(paths, ports, strict=True)
    ]


def write_panels(designs: Sequence[Design], folder: Path) -> None:
    """Write the TOML file of every panel after the first, which is --upstream."""
    for design in designs[1:]:
        # A JSON string is a valid TOML basic string.
        caption = json.dumps(design.caption, ensure_ascii=False)
        (folder / f"{design.path.stem}.toml").write_text(
            f"caption = {caption}\nupstream = {json.dumps(design.url)}\n",
            encoding="utf-8",
        )


def compare_command(
    designs: Sequence[Design], panels: Path, host: str, port: int
) -> list[str]:
    """Return the command that serves the index page and the panels."""
    return [
        sys.executable,
        "-u",
        str(COMPARE_PAGES),
        str(panels),
        "--upstream",
        designs[0].url,
        "--host",
        host,
        "--port",
        str(port),
        "--read-only",
    ]


def serve_design(path: Path, host: str, port: int) -> None:
    """Serve one design until the process is stopped; each visitor gets a new app.

    The process leads its own group, which the apps it starts belong to, so
    ``stop`` reaches them too.
    """
    os.setsid()
    command = shlex.join([sys.executable, str(path)])
    QuietServer(command, host=host, port=port, title=path.stem).serve()


def wait_until_served(
    designs: Sequence[Design], servers: Sequence[BaseProcess]
) -> None:
    """Wait until every design's server accepts connections.

    Raises ``CompareError`` when one stops or does not answer in time.
    """
    deadline = time.monotonic() + START_TIMEOUT
    for design, server in zip(designs, servers, strict=True):
        while True:
            try:
                socket.create_connection((design.host, design.port), 1).close()
                break
            except OSError as exc:
                if not server.is_alive() or time.monotonic() > deadline:
                    msg = f"the server for {design.path.name} did not start"
                    raise CompareError(msg) from exc
            time.sleep(0.05)


def _signal_group(server: BaseProcess, signum: int) -> None:
    """Signal a server and its apps; only the server if it leads no group yet."""
    if server.pid is None:
        return
    try:
        os.killpg(server.pid, signum)
    except ProcessLookupError:
        if server.is_alive():
            server.kill()


def stop(servers: Sequence[BaseProcess]) -> None:
    """Stop the designs' servers and every app they started."""
    for server in servers:
        _signal_group(server, signal.SIGTERM)
    deadline = time.monotonic() + STOP_TIMEOUT
    for server in servers:
        server.join(max(0.0, deadline - time.monotonic()))
        if server.is_alive():
            _signal_group(server, signal.SIGKILL)
            server.join()


def check(designs: Sequence[Design], folder: Path) -> tuple[list[str], list[Path]]:
    """Open every design in Chromium; return the problems and the screenshots.

    Raises ``ModuleNotFoundError`` without Playwright.
    """
    from playwright.sync_api import Error, TimeoutError, sync_playwright

    problems: list[str] = []
    saved: list[Path] = []
    folder.mkdir(exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        for design in designs:
            page = browser.new_page(viewport=CHECK_VIEWPORT)
            path = folder / f"{design.path.stem}.png"
            try:
                page.goto(design.url, wait_until="domcontentloaded")
                # textual-serve's page sets these classes on the body: the first when
                # the app writes something, the second when the app has ended.
                page.wait_for_selector(
                    "body.-first-byte, body.-closed", timeout=DRAW_TIMEOUT * 1000
                )
                # A blinking cursor or an animation never settles, so this has a limit.
                deadline = time.monotonic() + DRAW_TIMEOUT
                image = b""
                while time.monotonic() < deadline:
                    page.wait_for_timeout(SETTLE_INTERVAL * 1000)
                    previous, image = image, page.screenshot()
                    if image == previous:
                        break
                path.write_bytes(image)
                saved.append(path)
                if page.query_selector("body.-closed") is not None:
                    problems.append(f"{design.path.name}: the app ended")
            except TimeoutError:
                # An app that ends before Textual starts sets neither class.
                problems.append(f"{design.path.name}: the app did not start")
            except Error as error:
                problems.append(f"{design.path.name}: {error.message.splitlines()[0]}")
            page.close()
        browser.close()

    return problems, saved


def run_check(designs: Sequence[Design], folder: Path) -> int:
    """Check the designs and print the result.

    Returns 1 if there are problems, 2 if the check could not run.
    """
    try:
        problems, saved = check(designs, folder)
    except ModuleNotFoundError:
        print(
            "--check needs Playwright in the Python environment, for example: "
            "uv run --with playwright python ...",
            file=sys.stderr,
        )
        return 2
    except Exception as error:
        if "Executable doesn't exist" not in str(error):
            raise
        version = importlib.metadata.version("playwright")
        print(
            f"--check needs Chromium. Run: uvx playwright@{version} install chromium",
            file=sys.stderr,
        )
        return 2
    for path in saved:
        print(f"saved {path}")
    for problem in problems:
        print(f"problem: {problem}")
    if not problems:
        print("no problems found; look at the screenshots too")

    return 1 if problems else 0


def run(folder: Path, host: str, port: int, *, only_check: bool = False) -> int:
    """Serve the comparison until Ctrl-C, or check it; return the exit code."""
    designs = find_designs(folder, host)
    context = multiprocessing.get_context("spawn")
    servers = [
        context.Process(target=serve_design, args=(d.path, d.host, d.port))
        for d in designs
    ]
    started: list[BaseProcess] = []
    with tempfile.TemporaryDirectory(prefix="tui-compare-") as panels:
        write_panels(designs, Path(panels))
        try:
            for server in servers:
                server.start()
                started.append(server)
            wait_until_served(designs, servers)
            if only_check:
                return run_check(designs, folder / "check")
            print(f"Panel 1, current, is {designs[0].path.name}: {designs[0].caption}")
            sys.stdout.flush()

            return subprocess.run(  # noqa: S603
                compare_command(designs, Path(panels), host, port), check=False
            ).returncode
        except KeyboardInterrupt:
            return 0
        finally:
            stop(started)


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("folder", type=Path, metavar="FOLDER")
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help=f"address to listen on, such as this machine's tailnet address "
        f"(default {DEFAULT_HOST})",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"port of the index page; the panels take the ports after it "
        f"(default {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="open every design in Chromium, save screenshots in FOLDER/check, "
        "print problems and exit",
    )

    return parser


def _interrupt(_signum: int, _frame: object) -> None:
    raise KeyboardInterrupt


def main(argv: Sequence[str] | None = None) -> int:
    """Check the arguments and serve the comparison."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.host in ANY_ADDRESS:
        parser.error("--host is in the panels' links: name one address")
    if not args.folder.is_dir():
        parser.error(f"{args.folder} is not a folder")

    # SIGINT too: a shell starts a background job with it ignored, and Python then
    # raises no KeyboardInterrupt.
    signal.signal(signal.SIGINT, _interrupt)
    signal.signal(signal.SIGTERM, _interrupt)
    try:
        return run(args.folder, args.host, args.port, only_check=args.check)
    except CompareError as exc:
        sys.stderr.write(f"tui-compare: {exc}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
