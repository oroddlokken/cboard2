"""Tests for the SSH connections the pulls share, against a fake ``ssh``."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from conftest import git

from cboard2.pull import Step
from cboard2.sshshare import Destination, SharedSshRunner, destination

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence

_FAKE_SSH = f"""#!{sys.executable}
import os, pathlib, socket, sys
args = sys.argv[1:]
here = pathlib.Path(__file__).parent
with (here / "log").open("a") as log:
    log.write(" ".join(args) + "\\n")
path = pathlib.Path(args[args.index("-S") + 1]) if "-S" in args else None
if "-G" in args:
    print("controlpath " + os.environ.get("FAKE_CONTROL_PATH", "none"))
elif "-O" in args:
    if "exit" in args:
        path.unlink()
    sys.exit(0 if "exit" in args or path.exists() else 255)
elif "-M" in args:
    if (here / "refuse").exists():
        sys.exit(255)
    socket.socket(socket.AF_UNIX).bind(str(path))
"""


@pytest.fixture
def ssh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put a fake ``ssh`` first on PATH and return its directory."""
    directory = tmp_path / "bin"
    directory.mkdir()
    program = directory / "ssh"
    program.write_text(_FAKE_SSH, encoding="utf-8")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.delenv("GIT_SSH", raising=False)
    return directory


@pytest.fixture
def passed(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """Replace the git step, and collect the SSH command each one was given."""
    commands: list[str | None] = []

    def step(
        _root: Path, _args: Sequence[str], *, env: Mapping[str, str] | None = None
    ) -> Step:
        commands.append((env or {}).get("GIT_SSH_COMMAND"))
        return Step(ok=True, out="", err="")

    monkeypatch.setattr("cboard2.sshshare.run_step", step)
    return commands


@pytest.fixture
def runner() -> Iterator[SharedSshRunner]:
    """Return a runner, and close its connections after the test."""
    shared = SharedSshRunner()
    yield shared
    shared.close()


@pytest.fixture
def repo(tmp_path: Path) -> Callable[[str, str], Path]:
    """Return a factory for a repo with the origin it is given."""

    def factory(name: str, url: str) -> Path:
        root = tmp_path / name
        root.mkdir()
        git(root, "init", "-q")
        git(root, "remote", "add", "origin", url)
        return root

    return factory


def _opened(ssh: Path) -> list[str]:
    log = ssh / "log"
    if not log.exists():
        return []
    lines = log.read_text(encoding="utf-8").splitlines()
    return [line.split()[-1] for line in lines if line.startswith("-M")]


def _socket(command: str | None) -> Path:
    assert command is not None
    return Path(command.rpartition("ControlPath=")[2])


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("git@github.com:me/app.git", Destination("git@github.com")),
        ("work:me/app", Destination("work")),
        ("ssh://git@host.example/me/app", Destination("git@host.example")),
        ("ssh://git@host.example:2222/app", Destination("git@host.example", 2222)),
        ("https://github.com/me/app", None),
        ("/srv/git/app.git", None),
        ("./odd:name", None),
        ("-oProxyCommand=x:app", None),
        ("ssh://-oProxyCommand=x/app", None),
        ("ssh://git@[::1]:22/app", None),
        ("ssh://git@host:port/app", None),
        ("", None),
    ],
)
def test_destination_is_read_from_ssh_urls_only(
    url: str, expected: Destination | None
) -> None:
    assert destination(url) == expected


def test_parallel_fetches_from_one_host_open_one_connection(
    ssh: Path,
    passed: list[str | None],
    runner: SharedSshRunner,
    repo: Callable[[str, str], Path],
) -> None:
    roots = [repo(f"r{n}", f"git@github.com:me/r{n}.git") for n in range(8)]

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(runner, roots, [("fetch", "origin")] * len(roots)))

    assert _opened(ssh) == ["git@github.com"]
    assert len(passed) == 8
    assert len(set(passed)) == 1
    assert "ControlMaster=no" in (passed[0] or "")
    socket = _socket(passed[0])
    assert socket.parent.stat().st_mode & 0o077 == 0
    assert len(str(socket)) + 17 < 104


def test_two_aliases_of_a_host_do_not_share_a_connection(
    ssh: Path,
    passed: list[str | None],
    runner: SharedSshRunner,
    repo: Callable[[str, str], Path],
) -> None:
    """Each alias may have a key of its own, and so another account."""
    runner(repo("a", "git@github.com:me/a"), ("fetch",))
    runner(repo("b", "git@github-work:me/b"), ("fetch",))

    assert _opened(ssh) == ["git@github.com", "git@github-work"]
    assert passed[0] != passed[1]


def test_a_local_step_opens_nothing(
    ssh: Path,
    passed: list[str | None],
    runner: SharedSshRunner,
    repo: Callable[[str, str], Path],
) -> None:
    runner(repo("a", "git@github.com:me/a"), ("rev-parse", "HEAD"))

    assert passed == [None]
    assert not (ssh / "log").exists()


@pytest.mark.parametrize("setup", ["GIT_SSH_COMMAND", "GIT_SSH", "config", "path"])
def test_the_users_own_ssh_setup_is_left_alone(
    setup: str,
    ssh: Path,
    passed: list[str | None],
    repo: Callable[[str, str], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = SharedSshRunner()
    root = repo("a", "git@github.com:me/a")
    if setup == "config":
        git(root, "config", "core.sshCommand", "ssh -i key")
    elif setup == "path":
        monkeypatch.setenv("FAKE_CONTROL_PATH", "/home/me/.ssh/cm")
    else:
        monkeypatch.setenv(setup, "my-ssh")

    runner(root, ("fetch",))

    assert passed == [None]
    assert _opened(ssh) == []


def test_a_host_that_refuses_is_not_asked_again_at_once(
    ssh: Path,
    passed: list[str | None],
    runner: SharedSshRunner,
    repo: Callable[[str, str], Path],
) -> None:
    (ssh / "refuse").touch()
    root = repo("a", "git@github.com:me/a")

    runner(root, ("fetch",))
    runner(root, ("fetch",))

    assert passed == [None, None]
    assert len(_opened(ssh)) == 1


def test_a_connection_that_was_closed_is_opened_again(
    ssh: Path,
    passed: list[str | None],
    runner: SharedSshRunner,
    repo: Callable[[str, str], Path],
) -> None:
    root = repo("a", "git@github.com:me/a")
    runner(root, ("fetch",))
    _socket(passed[0]).unlink()

    runner(root, ("fetch",))

    assert len(_opened(ssh)) == 2
    assert passed[0] == passed[1]


def test_close_ends_the_connections_and_deletes_the_directory(
    ssh: Path,
    passed: list[str | None],
    runner: SharedSshRunner,
    repo: Callable[[str, str], Path],
) -> None:
    runner(repo("a", "git@github.com:me/a"), ("fetch",))
    directory = _socket(passed[0]).parent
    assert directory.exists()

    runner.close()

    assert "-O exit" in (ssh / "log").read_text(encoding="utf-8")
    assert not directory.exists()


def test_a_killed_process_leaves_no_connection(
    ssh: Path, repo: Callable[[str, str], Path]
) -> None:
    root = repo("a", "git@github.com:me/a")
    code = (
        "import os, signal, sys; from pathlib import Path;"
        "from cboard2 import sshshare;"
        "r = sshshare.SharedSshRunner(); s = r._socket_for(Path(sys.argv[1]));"
        "print(s, flush=True); os.kill(os.getpid(), signal.SIGKILL)"
    )

    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code, str(root)],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )

    assert _opened(ssh) == ["git@github.com"]
    directory = Path(done.stdout.strip()).parent
    assert directory.name.startswith("cboard-")
    deadline = time.monotonic() + 10
    while directory.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not directory.exists()
