"""Small, UI-independent helpers for reliable VPS control requests."""

from __future__ import annotations

import threading
import time


class RemoteRevisions:
    """Track requested and applied revisions independently per control scope."""

    def __init__(self):
        self._lock = threading.Lock()
        self._counter = 0
        self._requested = {'state': 0, 'repair': 0}
        self._applied = {'state': 0, 'repair': 0}

    def next(self, scope):
        with self._lock:
            self._counter = max(self._counter + 1, time.time_ns())
            self._requested[scope] = self._counter
            return self._counter

    def accept(self, scope, revision):
        revision = max(0, int(revision or 0))
        with self._lock:
            self._counter = max(self._counter, revision)
            if (revision < self._requested[scope] or
                    revision < self._applied[scope]):
                return False
            self._applied[scope] = revision
            return True

    def fail(self, scope, revision):
        """Release only the failed latest request, never a newer request."""
        revision = max(0, int(revision or 0))
        with self._lock:
            if self._requested[scope] == revision:
                self._requested[scope] = self._applied[scope]

    def requested(self, scope):
        with self._lock:
            return self._requested[scope]


def retry_control(call, attempts=3, delays=(0.05, 0.15)):
    """Retry an idempotent control request with the same revision."""
    error = None
    for attempt in range(max(1, int(attempts))):
        try:
            return call()
        except Exception as exc:  # The UI reports the final concrete failure.
            error = exc
            if attempt + 1 < attempts:
                delay = delays[min(attempt, len(delays) - 1)] if delays else 0
                if delay > 0:
                    time.sleep(delay)
    raise error
