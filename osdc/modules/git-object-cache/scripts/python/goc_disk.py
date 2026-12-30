"""The replica's disk: what may be written now, and the collector that gives space back."""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import threading
import time
from collections import Counter
from typing import TYPE_CHECKING

from goc_barerepo import pack_sizes
from goc_config import PACK_STAGING
from goc_metrics import DEPENDENCY_LABEL, repo_label

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from goc_config import Limits, ServiceConfig
    from goc_metrics import Metrics
    from goc_state import ReplicaState, RepoState
    from goc_storage import RepoStore

log = logging.getLogger("git-object-cache")

# What a fill may count on when it starts.
FILL_RESERVE_BYTES = 256 * 1024**2
# How long after its expiry a view stays, for a client that was handed it just before.
EXPIRY_GRACE_S = 60


class DiskPressureError(RuntimeError):
    """The volume has no room for a reservation."""


class DiskBudget:
    def __init__(self, data_dir: Path, limits: Limits, usage: Callable[[], tuple[int, int]] | None = None) -> None:
        self.limits = limits
        self.usage = usage or (lambda: _statvfs(data_dir))
        self._reserved = 0
        self._lock = threading.Lock()
        # How much the collector keeps available.
        self.target = FILL_RESERVE_BYTES

    def want_more(self) -> None:
        """A fill did not fit in what was available: have the collector make more room for its next try."""
        self.target = min(2 * self.target, self.limits.max_fetch_bytes)

    def above_headroom(self) -> int:
        """Bytes free besides the headroom kept for publications. Negative once that is in use."""
        total, free = self.usage()
        headroom = max(self.limits.min_free_bytes, int(self.limits.min_free_ratio * total))
        return free - min(headroom, total // 2)

    def available(self) -> int:
        """Bytes that may still be reserved."""
        return self.above_headroom() - self._reserved

    @contextlib.contextmanager
    def reserve(self, size: int) -> Iterator[None]:
        with self._lock:
            available = self.available()
            if size > available:
                raise DiskPressureError(f"{size} bytes wanted, {available} available")
            self._reserved += size
        try:
            yield
        finally:
            with self._lock:
                self._reserved -= size


def _statvfs(data_dir: Path) -> tuple[int, int]:
    disk = shutil.disk_usage(data_dir)
    return disk.total, disk.free


def area_bytes(data_dir: Path) -> dict[str, int]:
    """Bytes per area. A file with several links counts once, for the first area that has it."""
    areas = {
        "stores": data_dir / "stores",
        "views": data_dir / "views",
        "staging": data_dir / "packs" / PACK_STAGING,
        "packs": data_dir / "packs",
        "quarantine": data_dir / "quarantine",
    }
    seen: set[int] = set()
    sizes = dict.fromkeys(areas, 0)
    for area, root in areas.items():
        for directory, _, files in os.walk(root):
            for name in files:
                try:
                    stat = os.lstat(os.path.join(directory, name))
                except FileNotFoundError:
                    continue
                if stat.st_ino not in seen:
                    seen.add(stat.st_ino)
                    sizes[area] += stat.st_size
    return {**sizes, "total": sum(sizes.values())}


class Collector:
    def __init__(
        self,
        store: RepoStore,
        state: ReplicaState,
        budget: DiskBudget,
        limits: Limits,
        config: ServiceConfig,
        evict_packs: Callable[[int], int],
        reading: Callable[[str], bool],
        metrics: Metrics,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.state = state
        self.budget = budget
        self.limits = limits
        self.config = config
        self.evict_packs = evict_packs
        self.reading = reading
        self.metrics = metrics
        self.clock = clock
        self._repacked_at: dict[str, float] = {}

    def run_once(self) -> None:
        now = self.clock()
        with _logged("evicting derived packs"):
            self._evict_packs()
        repos = self._repos()
        for repo in repos:
            with _logged(f"expiring the views of {repo.name}"):
                self._expire(repo, now)
        shrunk = self._evict_pins(now)
        for repo in repos:
            with _logged(f"compacting {repo.name}"):
                self._compact(repo, now, full=repo.repo_id in shrunk)
        self._report()
        self.state.save()

    def _repos(self) -> list[RepoState]:
        with self.state.lock:
            return list(self.state.repos.values())

    def _evict_packs(self) -> None:
        total, _ = self.budget.usage()
        cached = area_bytes(self.store.data_dir)["packs"]
        excess = max(
            cached - int(self.limits.pack_cache_max_ratio * total), self.budget.target - self.budget.available()
        )
        if excess > 0 and self.evict_packs(excess):
            self.metrics.gc_runs.labels("evict_packs").inc()

    def _expire(self, repo: RepoState, now: float) -> None:
        with self.state.lock:
            repo.negatives = {oid: until for oid, until in repo.negatives.items() if until > now}
            expired = [
                handle
                for handle, generation in repo.generations.items()
                if handle != repo.current and generation.expires_at + EXPIRY_GRACE_S <= now
            ]
        for handle in expired:
            if not self.reading(handle):
                self.store.drop_generation(repo, handle)
                self.metrics.gc_runs.labels("drop_generation").inc()

    def _evict_pins(self, now: float) -> set[str]:
        """Drop the pins past each repository's bound and, under disk pressure, the oldest quarter
        of all. Returns the repositories to repack in full."""
        with self.state.lock:
            repos = self._repos()
            dropped = {repo.repo_id for repo in repos if self._cap_pins(repo)}
            paying = set()
            if self.budget.available() < self.budget.target:
                for repo in repos:
                    with _logged(f"sizing {repo.name}"):
                        if self._repack_pays(repo, now):
                            paying.add(repo.repo_id)
            pins = sorted(
                (pin.last_used, repo.repo_id, oid)
                for repo in repos
                if repo.repo_id in paying
                for oid, pin in repo.pins.items()
            )
            for _, repo_id, oid in pins[: (len(pins) + 3) // 4]:
                del self.state.repos[repo_id].pins[oid]
                dropped.add(repo_id)
        if dropped:
            self.metrics.gc_runs.labels("drop_pins").inc()
        return dropped & paying

    def _cap_pins(self, repo: RepoState) -> bool:
        root = self.config.root_by_id(repo.repo_id)
        bound = self.limits.max_pins_per_root if root else self.limits.max_pins_per_dep
        excess = sorted(repo.pins, key=lambda oid: repo.pins[oid].last_used)[: max(0, len(repo.pins) - bound)]
        for oid in excess:
            del repo.pins[oid]
        return bool(excess)

    def _repack_pays(self, repo: RepoState, now: float) -> bool:
        """Whether a full repack can fit, and the views over the packs of the last one are gone:
        until then, another one takes up space and frees none."""
        last = self._repacked_at.get(repo.repo_id)
        if last is not None and now <= last + self.limits.generation_ttl_s + EXPIRY_GRACE_S:
            return False
        return self._rewrite_fits(repo, full=True)

    def _rewrite_fits(self, repo: RepoState, full: bool) -> bool:
        sizes = pack_sizes(self.store.store_dir(repo.repo_id), repo.packs).values()
        _, free = self.budget.usage()
        return sum(sizes) - (0 if full else max(sizes)) < free

    def _compact(self, repo: RepoState, now: float, full: bool) -> None:
        if not full and len(repo.packs) <= self.limits.max_packs_per_repo:
            return
        if not self._rewrite_fits(repo, full):
            log.warning("collector: no room to %s %s", "repack" if full else "compact", repo.name)
            return
        if full:
            self._repacked_at[repo.repo_id] = now
        self.store.compact(repo, full=full)
        # The current view never expires, and would keep the replaced packs on disk.
        self.store.mint(repo)
        self.metrics.gc_runs.labels("repack" if full else "compact").inc()

    def _report(self) -> None:
        for area, size in area_bytes(self.store.data_dir).items():
            self.metrics.disk_bytes.labels(area).set(size)
        self.metrics.disk_free_bytes.set(self.budget.usage()[1])
        self.metrics.disk_available_bytes.set(self.budget.available())
        generations = Counter({root.repo_id: 0 for root in self.config.roots} | {DEPENDENCY_LABEL: 0})
        pins = Counter(generations)
        with self.state.lock:
            repos = self._repos()
            for repo in repos:
                label = repo_label(self.config, repo.repo_id)
                generations[label] += len(repo.generations)
                pins[label] += len(repo.pins)
            self.metrics.negative_entries.set(sum(len(repo.negatives) for repo in repos))
        for label in generations:
            self.metrics.generations.labels(label).set(generations[label])
            self.metrics.pins.labels(label).set(pins[label])


@contextlib.contextmanager
def _logged(what: str) -> Iterator[None]:
    """Let one step fail without the others."""
    try:
        yield
    except Exception:
        log.exception("collector: %s failed", what)
