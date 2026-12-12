"""The gateway's registrations: which task holds a pod IP, and what it may use.

The dispatcher registers a task (its pod IP, granted services and expiry) with every
gateway pod when its sandbox is ready, re-sends it while the task runs, and removes it when
the task returns. The gateway recognises a caller by its source address alone, so an
address with no live registration gets nothing. Kept in memory: a pod that starts empty
learns every running task from the dispatcher's next re-send.
"""

from __future__ import annotations

import ipaddress
import threading
import time
from dataclasses import dataclass

# How long a removed task's id stays refused when it was removed before any registration
# arrived (otherwise until the removed registration's own expiry): longer than a task.
REMOVED_FOR_S = 3600


@dataclass(frozen=True)
class ServiceGrant:
    """What one granted service may reach: the repositories its credential is minted for
    and the toolsets the gateway allows."""

    repos: tuple[str, ...]
    toolsets: tuple[str, ...]


@dataclass
class Registration:
    task_id: str
    pod_ip: str
    services: dict[str, ServiceGrant]
    # Epoch seconds; past it the registration is gone, whether or not it was removed.
    expires_at: int
    calls: int = 0


def normalise(address: str) -> str:
    """One written form per address: IPv6 compressed and lowercase, an IPv4-mapped IPv6
    address as IPv4, any zone dropped. ValueError for anything that is not an address."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return str(ip)


class Registry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tasks: dict[str, Registration] = {}
        self._by_address: dict[str, str] = {}
        # task id -> epoch seconds until which a registration for it is refused.
        self._removed: dict[str, float] = {}

    def put(self, registration: Registration, now: float | None = None) -> bool:
        """Register a task, or refresh it: a re-sent registration keeps the task's call
        count, so re-sending cannot reset its cap. The latest task on an address wins.
        False, and nothing registered, for a task already removed: a re-send that was in
        flight when the task ended must not bring it back."""
        registration.pod_ip = normalise(registration.pod_ip)
        with self._lock:
            if self._removed.get(registration.task_id, 0) > (time.time() if now is None else now):
                return False
            held = self._tasks.get(registration.task_id)
            if held is not None:
                registration.calls = held.calls
                if self._by_address.get(held.pod_ip) == held.task_id:
                    del self._by_address[held.pod_ip]
            self._tasks[registration.task_id] = registration
            self._by_address[registration.pod_ip] = registration.task_id
            return True

    def remove(self, task_id: str, now: float | None = None) -> None:
        with self._lock:
            held = self._tasks.get(task_id)
            now = time.time() if now is None else now
            self._removed[task_id] = held.expires_at if held else now + REMOVED_FOR_S
            self._drop(task_id)

    def lookup(self, address: str, now: float | None = None) -> Registration | None:
        """The live registration for a source address, or None."""
        try:
            address = normalise(address)
        except ValueError:
            return None
        now = time.time() if now is None else now
        with self._lock:
            for task_id in [t for t, r in self._tasks.items() if r.expires_at <= now]:
                self._drop(task_id)
            for task_id in [t for t, until in self._removed.items() if until <= now]:
                del self._removed[task_id]
            task_id = self._by_address.get(address)
            return self._tasks.get(task_id) if task_id else None

    def count_call(self, registration: Registration, cap: int) -> bool:
        """Count one call; False, uncounted, once the task has made `cap` calls."""
        with self._lock:
            if registration.calls >= cap:
                return False
            registration.calls += 1
            return True

    def _drop(self, task_id: str) -> None:
        held = self._tasks.pop(task_id, None)
        if held is not None and self._by_address.get(held.pod_ip) == task_id:
            del self._by_address[held.pod_ip]
