"""The threads that run fills: by priority, one job per key, and a bound on what may wait."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover (imports for annotations only)
    from collections.abc import Callable

    from goc_config import Limits
    from goc_metrics import Metrics

log = logging.getLogger("git-object-cache")

ON_DEMAND, REFRESH, BACKGROUND = 0, 1, 2
STARTED, JOINED, BUSY = "started", "joined", "busy"
CLOSE_TIMEOUT_S = 5.0

Key = tuple[str, str]


@dataclass
class _Queued:
    priority: int
    job: Callable[[], None]


class FillScheduler:
    def __init__(self, limits: Limits, metrics: Metrics):
        self._limits = limits
        self._metrics = metrics
        self._changed = threading.Condition()
        self._queued: dict[Key, _Queued] = {}
        self._running: dict[Key, int] = {}
        self._closing = False
        # One more takes refreshes alone: slow fills would else make main late, and every lookup that needs it a miss.
        self._threads = [
            threading.Thread(target=self._work, args=(i == limits.max_concurrent_fills,), name=f"fill-{i}", daemon=True)
            for i in range(limits.max_concurrent_fills + 1)
        ]

    def start(self) -> None:
        for thread in self._threads:
            thread.start()

    def close(self) -> None:
        """Forget what is queued, and give what runs a moment to end."""
        with self._changed:
            self._closing = True
            self._queued.clear()
            self._changed.notify_all()
        deadline = time.monotonic() + CLOSE_TIMEOUT_S
        for thread in self._threads:
            thread.join(max(0.0, deadline - time.monotonic()))

    def submit(self, key: Key, priority: int, job: Callable[[], None]) -> str:
        """`started` when the job is new, `joined` when one with this key waits or runs, and `busy`
        when it was not taken."""
        with self._changed:
            queued = self._queued.get(key)
            if queued:
                queued.priority = min(queued.priority, priority)
            elif key in self._running:
                return JOINED
            elif self._closing or len(self._queued) >= self._limits.max_pending_fills:
                return BUSY
            else:
                self._queued[key] = _Queued(priority, job)
            self._changed.notify_all()
            self._gauge()
            return JOINED if queued else STARTED

    def _gauge(self) -> None:
        self._metrics.fills_queued.set(len(self._queued))
        self._metrics.fills_running.set(len(self._running))

    def _next(self, only_refreshes: bool) -> Key | None:
        """The oldest job of the best priority that may start now."""
        if only_refreshes:
            ready = [key for key, queued in self._queued.items() if queued.priority == REFRESH]
        else:
            background = sum(priority == BACKGROUND for priority in self._running.values())
            lowest = BACKGROUND if background < self._limits.max_background_fills else REFRESH
            ready = [key for key, queued in self._queued.items() if queued.priority <= lowest]
        return min(ready, key=lambda key: self._queued[key].priority, default=None)

    def _work(self, only_refreshes: bool) -> None:
        while True:
            with self._changed:
                while (key := self._next(only_refreshes)) is None:
                    if self._closing:
                        return
                    self._changed.wait()
                queued = self._queued.pop(key)
                self._running[key] = queued.priority
                self._gauge()
            try:
                queued.job()
            except Exception:
                log.exception("the fill %s failed", key)
            finally:
                with self._changed:
                    del self._running[key]
                    self._gauge()
