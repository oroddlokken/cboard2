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

REMOTE_MAX_WORKERS = 16
"""Git and gh calls in flight per pool in :class:`cboard2.remote.RemoteReader`.

Measured at this count; the class docstring cites the run.
"""
