"""Worker threads that keep a lock held after the task that started them is gone.

``asyncio.to_thread`` cannot stop a thread: a cancelled task (for example at
``asyncio.run`` shutdown) stops waiting while its thread runs on. A lease owns a
release callback and fires it once, when its scope has exited and every worker
thread started under it has returned; whichever of them finishes last releases.
Nothing is joined, so the event loop never blocks on a worker.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager

_CURRENT: contextvars.ContextVar[WorkerLease | None] = contextvars.ContextVar("worker_lease", default=None)


class LeaseReleased(RuntimeError):
    """A worker that had not started before its lease was released never runs."""


class WorkerLease:
    def __init__(self, release: Callable[[], None]):
        self._release = release
        self._guard = threading.Lock()
        self._running = 0
        self._open = True
        self._released = False

    def _settle(self, closing: bool = False) -> None:
        with self._guard:
            if closing:
                self._open = False
            else:
                self._running -= 1
            last = not (self._open or self._running or self._released)
            self._released = self._released or last
        if last:
            self._release()

    def run(self, fn, *args):
        """Run ``fn`` in the calling worker thread, counted against the lease."""
        with self._guard:
            if self._released:
                raise LeaseReleased()
            self._running += 1
        try:
            return fn(*args)
        finally:
            self._settle()


@contextmanager
def worker_lease(release: Callable[[], None]) -> Iterator[WorkerLease]:
    """Tasks created inside this scope run their ``to_thread`` work under the lease."""
    lease = WorkerLease(release)
    token = _CURRENT.set(lease)
    try:
        yield lease
    finally:
        _CURRENT.reset(token)
        lease._settle(closing=True)


async def to_thread(fn, *args):
    """``asyncio.to_thread`` that counts the thread against the current lease, if any."""
    lease = _CURRENT.get()
    return await asyncio.to_thread(fn if lease is None else functools.partial(lease.run, fn), *args)
