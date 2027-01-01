"""The pool sizes, kept together so a change to one is read against the others.

They are set separately. The reflog and git-state pools run local git processes.
The remote reader's pool runs its network calls and its own local git calls, so
raising it costs API calls in flight as well as subprocesses.
"""

from __future__ import annotations

ACTIVITY_MAX_WORKERS = 16
"""Reflog reads in flight in :class:`cboard2.activity.ActivityReader`."""

GITSTATE_MAX_WORKERS = 16
"""Repos polled at once by :class:`cboard2.gitstate.Poller`."""

PULL_MAX_WORKERS = 8
"""Repos pulled at once, by ``cboard pull`` and by the dashboard.

Each runs a git process for up to :data:`cboard2.pull.PULL_TIMEOUT`. Eight connections
to github.com at once took 1.9 s, the same as one.
"""

REMOTE_MAX_WORKERS = 16
"""Git and gh calls in flight per pool in :class:`cboard2.remote.RemoteReader`.

Measured at this count; the class docstring cites the run.
"""
