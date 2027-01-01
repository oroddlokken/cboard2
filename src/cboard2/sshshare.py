"""One SSH connection per host, shared by the fetches of every pull.

A fetch over its own connection to github.com took 1.9 s, and one over an open
connection 0.6 s. :class:`SharedSshRunner` opens an OpenSSH control master for a host
before the first fetch from it, and passes its socket to git.

The masters are closed by a helper process when cboard2 exits. The helper waits for
the end of a pipe that only cboard2 has open, and the kernel closes that pipe however
cboard2 ends, so a crash leaves no SSH process behind.

A user's own SSH setup is left alone: nothing is shared where ``GIT_SSH_COMMAND``,
``GIT_SSH`` or ``core.sshCommand`` is set, or where the SSH config already has a
``ControlPath`` for the host. Where a master cannot be opened, git opens its own
connection as it would without this module.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from cboard2.pull import run_step

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cboard2.pull import Step

_NETWORK_COMMANDS = frozenset({"fetch", "pull", "remote"})
"""Git subcommands that connect to the origin."""

_SOCKET_PARENT = "/tmp"  # noqa: S108
"""Where the socket directory is created, readable by the user only.

Not ``$TMPDIR``: on macOS it is so long that a socket in it exceeds the 104 bytes a
Unix socket path can have, counting the 17 that SSH appends while it binds.
"""

_LOCAL_TIMEOUT = 5.0
"""Seconds a command that reads settings or asks a master on this machine gets."""

_OPEN_TIMEOUT = 20.0
"""Seconds SSH gets to connect and authenticate."""

_RETRY_AFTER = 60.0
"""Seconds before a host is tried again after its master could not be opened."""

_MASTER_OPTIONS = (
    "ControlPersist=yes",
    "BatchMode=yes",
    "ConnectTimeout=10",
    # A connection that died while the computer slept is closed after 20 s, instead
    # of blocking every fetch until its timeout.
    "ServerAliveInterval=10",
    "ServerAliveCountMax=2",
)

_CLOSE_SCRIPT = """
cat >/dev/null
for socket in "$1"/*; do
    [ -S "$socket" ] && ssh -F /dev/null -S "$socket" -O exit cboard
done
rm -f "$1"/*
rmdir "$1"
"""
"""Waits for cboard2 to exit, then closes the masters and deletes their directory.

A master that connects after this finds no directory for its socket, and exits.
"""


@dataclass(frozen=True, slots=True)
class Destination:
    """Where SSH connects to: ``user@host`` as written in the URL, and the port.

    The host can be an alias from the SSH config. Two aliases of one server may log in
    with different keys, so they are two destinations.
    """

    host: str
    port: int | None = None

    @property
    def args(self) -> tuple[str, ...]:
        """The arguments that name this destination to ``ssh``."""
        port = () if self.port is None else ("-p", str(self.port))
        return (*port, self.host)

    @property
    def socket_name(self) -> str:
        """A short file name that is different for each destination."""
        text = f"{self.host}:{self.port}"
        return hashlib.sha256(text.encode()).hexdigest()[:16]


@dataclass(slots=True)
class _Host:
    """What is known about one destination. ``lock`` is held while it is opened."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    user_setup: bool | None = None
    """Whether the SSH config shares connections already. None until it is read."""

    failed_at: float | None = None


def destination(url: str) -> Destination | None:
    """Return where SSH connects to for ``url``, or None when it is not an SSH URL."""
    host: str | None
    port: int | None = None
    if "://" in url:
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            return None
        if parts.scheme not in {"ssh", "git+ssh", "ssh+git"}:
            return None
        host = parts.netloc.rpartition(":")[0] if port is not None else parts.netloc
    else:
        host, colon, _path = url.partition(":")
        if not colon or "/" in host:
            return None
    # Brackets are IPv6 and % is an escape: git reads both in ways not copied here.
    if not host or host.startswith("-") or any(char in host for char in "[]%: \n"):
        return None
    return Destination(host, port)


class SharedSshRunner:
    """Runs git steps like :func:`cboard2.pull.run_step`, over shared connections.

    Nothing is started before the first fetch from an SSH origin. Safe to call from
    several threads: the first one opens the connection and the others wait for it.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hosts: dict[Destination, _Host] = {}
        self._directory: Path | None = None
        self._closer: subprocess.Popen[bytes] | None = None

    def __call__(self, root: Path, args: Sequence[str]) -> Step:
        """Run one git command in ``root``."""
        socket = self._socket_for(root) if args[0] in _NETWORK_COMMANDS else None
        if socket is None:
            return run_step(root, args)
        # ControlMaster=no: if the master is gone, SSH connects on its own.
        ssh = f"ssh -o ControlMaster=no -o ControlPath={socket}"
        return run_step(root, args, env={"GIT_SSH_COMMAND": ssh})

    def close(self) -> None:
        """Close the connections now and wait for it, instead of when cboard2 exits."""
        with self._lock:
            closer, self._closer = self._closer, None
            self._directory = None
        if closer is not None:
            closer.communicate()

    def _socket_for(self, root: Path) -> Path | None:
        """Return the socket of an open master for the origin of ``root``, or None."""
        if "GIT_SSH_COMMAND" in os.environ or "GIT_SSH" in os.environ:
            return None
        url = _output(["git", "-C", str(root), "ls-remote", "--get-url", "origin"])
        where = None if url is None else destination(url.strip())
        if where is None:
            return None
        if _output(["git", "-C", str(root), "config", "--get", "core.sshCommand"]):
            return None

        with self._lock:
            host = self._hosts.setdefault(where, _Host())
        with host.lock:
            return self._opened(where, host)

    def _opened(self, where: Destination, host: _Host) -> Path | None:
        """Return the socket of ``where``, opening its master if none is running."""
        if host.user_setup is None:
            host.user_setup = _has_control_path(where)
        if host.user_setup:
            return None
        if (
            host.failed_at is not None
            and time.monotonic() - host.failed_at < _RETRY_AFTER
        ):
            return None

        directory = self._socket_directory()
        if directory is None:
            return None
        socket = directory / where.socket_name
        if _runs(["ssh", "-F", "/dev/null", "-S", str(socket), "-O", "check", "x"]):
            return socket
        # SSH does not replace a socket that a killed master left behind.
        socket.unlink(missing_ok=True)
        options = [part for option in _MASTER_OPTIONS for part in ("-o", option)]
        command = ["ssh", "-M", "-N", "-f", "-S", str(socket), *options, *where.args]
        if _runs(command, timeout=_OPEN_TIMEOUT):
            host.failed_at = None
            return socket
        host.failed_at = time.monotonic()
        return None

    def _socket_directory(self) -> Path | None:
        """Return the socket directory, creating it and its helper the first time."""
        with self._lock:
            if self._directory is not None:
                return self._directory
            try:
                directory = Path(tempfile.mkdtemp(prefix="cboard-", dir=_SOCKET_PARENT))
            except OSError:
                return None
            try:
                # A session of its own, so Ctrl-C does not stop it before it is done.
                self._closer = subprocess.Popen(  # noqa: S603
                    ["/bin/sh", "-c", _CLOSE_SCRIPT, "cboard-ssh", str(directory)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError:
                directory.rmdir()
                return None
            self._directory = directory
            return directory


def _has_control_path(where: Destination) -> bool:
    """Return True when the SSH config has a ``ControlPath`` or cannot be read."""
    config = _output(["ssh", "-G", *where.args])
    if config is None:
        return True
    paths = [
        line.partition(" ")[2]
        for line in config.splitlines()
        if line.startswith("controlpath ")
    ]
    return any(path != "none" for path in paths)


def _output(command: Sequence[str]) -> str | None:
    """Return what a local command printed, or None when it failed."""
    try:
        result = subprocess.run(  # noqa: S603
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_LOCAL_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def _runs(command: Sequence[str], *, timeout: float = _LOCAL_TIMEOUT) -> bool:
    """Return True when ``command`` exits 0.

    Its output is not captured: a master keeps the streams open after the command
    has returned, and reading them would wait for it to exit.
    """
    try:
        result = subprocess.run(  # noqa: S603
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
            start_new_session=True,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0
