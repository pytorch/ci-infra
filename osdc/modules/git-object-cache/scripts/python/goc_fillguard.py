"""What surrounds every fill: the visibility record before and after it, and what its failure means.

`begin` reads the record before upstream is asked, and `fetched` has the record admit the answer
before anything is published, so a fill that a withdrawal overtook ends without a trace. A reset
replaces the RepoState, and the store publishes only to the one the replica's state holds.

A withdrawal is in `ReplicaState.withdrawing`, which alone ends the serving here, until the record
holds it and the data is gone.
"""

from __future__ import annotations

import contextlib
import logging
import random
import threading
import time
from typing import TYPE_CHECKING

from goc_barerepo import StorageError
from goc_disk import FILL_RESERVE_BYTES, DiskPressureError
from goc_metrics import repo_label
from goc_observer import THROTTLED, TRANSIENT, WITHDRAWN
from goc_state import RepoState
from goc_upstream import UpstreamError
from goc_visibility import VisibilityUnavailableError, WithdrawnError

if TYPE_CHECKING:  # pragma: no cover (imports for annotations only)
    from collections.abc import Callable, Iterable, Iterator
    from pathlib import Path

    from goc_config import ServiceConfig
    from goc_disk import DiskBudget
    from goc_metrics import Metrics
    from goc_state import ReplicaState
    from goc_storage import RepoStore
    from goc_upstream import Upstream
    from goc_visibility import RepoRecord, VisibilityRecord, VisibilityStore

log = logging.getLogger("git-object-cache")

# How a fill ends, next to the kinds of an UpstreamError.
PUBLISHED, UNCHANGED, COOLDOWN, SUPERSEDED, ERROR = "published", "unchanged", "cooldown", "superseded", "error"
DONE = frozenset({PUBLISHED, UNCHANGED})
MAX_FAILURES = 30


class FillGuard:
    def __init__(
        self,
        config: ServiceConfig,
        state: ReplicaState,
        store: RepoStore,
        upstream: Upstream,
        visibility: VisibilityStore,
        budget: DiskBudget,
        metrics: Metrics,
        cancel_readers: Callable[[str], None],
        clock: Callable[[], float],
    ):
        self._config = config
        self._limits = config.limits
        self._state = state
        self._store = store
        self._upstream = upstream
        self._visibility = visibility
        self._budget = budget
        self._metrics = metrics
        self._cancel_readers = cancel_readers
        self._clock = clock
        self._fetching_lock = threading.Lock()
        self._fetching: dict[tuple[str, str], list] = {}

    @contextlib.contextmanager
    def alone(self, repo_id: str, oid: str) -> Iterator[None]:
        """Hold off the other threads that want this commit, for whoever comes second to find it complete."""
        key = (repo_id, oid)
        with self._fetching_lock:
            entry = self._fetching.setdefault(key, [threading.Lock(), 0])
            entry[1] += 1
        try:
            with entry[0]:
                yield
        finally:
            with self._fetching_lock:
                entry[1] -= 1
                if not entry[1]:
                    del self._fetching[key]

    def follow(self, record: VisibilityRecord) -> None:
        """Drop everything `record` revokes, and remember its epochs. Cheap when nothing is new."""
        with self._state.lock:
            recreated = self._state.incarnation != record.incarnation
            repos = list(self._state.repos.values())
        emptied = True
        for repo in repos:
            entry = record.repos.get(repo.name)
            epoch = entry.epoch if entry else 0 if recreated else repo.epoch
            if recreated or epoch != repo.epoch:
                if not self._reset(repo, epoch, recreated):
                    emptied = False
                elif epoch > repo.epoch:
                    self._settled(repo.name)
        with self._state.lock:
            if recreated and emptied:
                self._state.incarnation, self._state.epochs = record.incarnation, {}
            if self._state.incarnation != record.incarnation:
                return
            known = self._state.epochs
            newer = {name: entry.epoch for name, entry in record.repos.items() if entry.epoch > known.get(name, 0)}
            known.update(newer)
            if newer or recreated:
                self._state.save()

    def _reset(self, repo: RepoState, epoch: int, recreated: bool = False) -> bool:
        """End the readers of a repository, then start it anew, empty. False when a publication
        holds it: the poller must not wait, and its next record leads here again. Until then the
        epoch or incarnation already keeps the data from being served."""
        # Under a recreated record even an empty one is replaced: its first publication may be under way.
        if repo.current is None and repo.epoch == epoch and not recreated:
            return True
        self._cancel_readers(repo.name)
        lock = self._store.repo_lock(repo.repo_id)
        if not lock.acquire(blocking=False):
            return False
        try:
            if self._state.repos.get(repo.repo_id) is repo:
                self._store.purge(repo.repo_id)
                # What upstream asked for outlives the data.
                empty = RepoState(
                    repo.repo_id, repo.name, epoch, cooldown_until=repo.cooldown_until, failures=repo.failures
                )
                with self._state.lock:
                    self._state.repos[repo.repo_id] = empty
                    self._state.save()
            return True
        finally:
            lock.release()

    def forget(self, repo: RepoState) -> None:
        """Delete a repository that nothing refers to any more."""
        self._cancel_readers(repo.name)
        self._store.purge(repo.repo_id)

    def begin(self, repo_id: str, name: str) -> tuple[VisibilityRecord, RepoState]:
        """The record before a request to upstream, and the state to publish the answer to."""
        record = self._visibility.read_authoritative()
        self.follow(record)
        entry = record.repos.get(name)
        if entry and not entry.public and self._clock() - entry.updated_at < self._limits.withdrawal_hold_s:
            raise WithdrawnError(f"{name} was withdrawn at epoch {entry.epoch}: too early to ask again")
        epoch = entry.epoch if entry else 0
        with self._state.lock:
            if epoch < self._state.epochs.get(name, 0):
                raise VisibilityUnavailableError(f"the visibility record went back in time for {name}")
            if name in self._state.withdrawing:
                raise WithdrawnError(f"{name}: its withdrawal is still to be recorded")
            repo = self._state.repos.get(repo_id) or RepoState(repo_id, name, epoch)
            if self._state.incarnation != record.incarnation or repo.epoch != epoch:
                raise StorageError(f"{name}: its revoked data is still being removed")
            self._state.repos[repo_id] = repo
        return record, repo

    @contextlib.contextmanager
    def fetched(self, repo: RepoState, wants: Iterable[str], before: RepoRecord | None) -> Iterator[Path]:
        """A quarantine with these commits, for the caller to publish: the record still admits them."""
        full = False

        def has_room() -> bool:
            nonlocal full
            # Reservations are left out: what fills have written so far came out of them.
            full = full or self._budget.above_headroom() < 0
            return not full

        with self._budget.reserve(FILL_RESERVE_BYTES), self._store.quarantine(repo.repo_id) as quarantine:
            try:
                self._upstream.fetch(repo.repo_id, repo.name, quarantine, list(dict.fromkeys(wants)), has_room)
            except UpstreamError as exc:
                if full and exc.kind == TRANSIENT:
                    self._budget.want_more()
                    raise DiskPressureError(f"{repo.name}: the volume got too full for the fetch") from exc
                raise
            self._visibility.admit(repo.name, before)
            yield quarantine

    def run(self, repo_id: str, name: str, work: Callable[[], str]) -> str:
        """Run one fill and return its outcome: what `work` returns, the kind of an UpstreamError, or error."""
        started = time.monotonic()
        try:
            try:
                outcome = work()
            except UpstreamError as exc:
                log.warning("%s: upstream failed", name, exc_info=True)
                outcome = exc.kind
                if outcome == WITHDRAWN:
                    self._withdraw(name, str(exc))
                elif outcome == THROTTLED:
                    self._cool_down(repo_id, exc.retry_at)
            except WithdrawnError as exc:
                log.warning("nothing published: %s", exc)
                outcome = WITHDRAWN
        except Exception:
            log.exception("%s: fill failed", name)
            outcome = ERROR
        label = repo_label(self._config, repo_id)
        self._metrics.fills.labels(label, outcome).inc()
        self._metrics.fill_seconds.labels(label).observe(time.monotonic() - started)
        return outcome

    def _withdraw(self, name: str, reason: str) -> None:
        """Stop serving a repository that upstream does not serve any more, here and then everywhere."""
        with self._state.lock:
            self._state.withdrawing[name] = reason
        try:
            self._state.save()
        finally:
            self._cancel_readers(name)
            self._record_withdrawal(name, reason)

    def _record_withdrawal(self, name: str, reason: str) -> None:
        with self._state.lock:
            repo = next((repo for repo in self._state.repos.values() if repo.name == name), None)
        epoch = repo.epoch if repo else 0
        try:
            epoch = self._visibility.withdraw(name, reason).epoch
            with self._state.lock:
                self._state.epochs[name] = max(epoch, self._state.epochs.get(name, 0))
                self._state.save()
        finally:
            emptied = repo is None or self._reset(repo, epoch)
        if emptied:
            self._settled(name)

    def _settled(self, name: str) -> None:
        with self._state.lock:
            if self._state.withdrawing.pop(name, None) is not None:
                self._state.save()

    def settle(self) -> None:
        """Record the withdrawals that could not be recorded before."""
        with self._state.lock:
            # The record holds a later epoch than these have: `follow` drops their data once it can.
            recorded = {
                repo.name for repo in self._state.repos.values() if repo.epoch < self._state.epochs.get(repo.name, 0)
            }
            pending = {name: why for name, why in self._state.withdrawing.items() if name not in recorded}
        for name, reason in pending.items():
            try:
                self._record_withdrawal(name, reason)
            except Exception:
                log.exception("%s: the withdrawal is still to be recorded", name)

    def _cool_down(self, repo_id: str, retry_at: float | None) -> None:
        backoff = self.backoff(repo_id)
        until = self._clock() + backoff if retry_at is None else retry_at
        with self._state.lock:
            repo = self._state.repos.get(repo_id)
            if repo:
                repo.cooldown_until = max(repo.cooldown_until, until)

    def backoff(self, repo_id: str) -> float:
        """Count a failure. Returns the seconds to wait after it."""
        with self._state.lock:
            repo = self._state.repos.get(repo_id)
            failures = 1
            if repo:
                failures = repo.failures = min(repo.failures + 1, MAX_FAILURES)
        jitter = random.uniform(0.5, 1)  # noqa: S311
        return jitter * min(self._limits.max_backoff_s, 2**failures)
