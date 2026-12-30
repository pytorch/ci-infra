"""Fills the store from upstream: commits on demand, and the dependencies of each root's default
branch, whose refs goc_refresh.py keeps."""

from __future__ import annotations

import functools
import random
import time
from typing import TYPE_CHECKING

from goc_barerepo import StorageError
from goc_fillguard import COOLDOWN, DONE, PUBLISHED, UNCHANGED, FillGuard
from goc_metrics import repo_label
from goc_observer import THROTTLED, TRANSIENT, WITHDRAWN
from goc_refresh import BACKOFF, FRESH, Refresher, refresh_state
from goc_refs import Refs
from goc_registry import Registry
from goc_scheduler import BACKGROUND, BUSY, ON_DEMAND, STARTED
from goc_state import Pin
from goc_upstream import NOT_FOUND

if TYPE_CHECKING:  # pragma: no cover (imports for annotations only)
    from collections.abc import Callable

    from goc_config import Root, ServiceConfig
    from goc_disk import DiskBudget
    from goc_metrics import Metrics
    from goc_scheduler import FillScheduler
    from goc_state import ReplicaState
    from goc_storage import RepoStore
    from goc_upstream import Upstream
    from goc_visibility import VisibilityRecord, VisibilityStore

PENDING, MISS = "pending", "miss"
MAX_NEGATIVES = 4096


class Publisher:
    """Construct it once the store is reconciled: it purges what the configuration no longer covers."""

    def __init__(
        self,
        config: ServiceConfig,
        state: ReplicaState,
        store: RepoStore,
        upstream: Upstream,
        visibility: VisibilityStore,
        scheduler: FillScheduler,
        budget: DiskBudget,
        metrics: Metrics,
        *,
        notify: Callable[[str, str], None],
        cancel_readers: Callable[[str], None],
        clock: Callable[[], float] = time.time,
    ):
        self.config = config
        self.limits = config.limits
        self.state = state
        self.store = store
        self.upstream = upstream
        self.visibility = visibility
        self.scheduler = scheduler
        self.metrics = metrics
        self.notify = notify
        self.clock = clock
        self._record: VisibilityRecord | None = None
        # root repo_id -> commits asked for before its refs were published, to fill once they are
        self._early: dict[str, list[str]] = {}
        # root repo_id -> the commit whose submodules were last walked, and when to walk them again
        self._walked: dict[str, tuple[str, float]] = {}
        # dependency repo_id -> when to ask upstream again whether it is public
        self._check_at: dict[str, float] = {}
        self._checking: set[str] = set()
        self._registry = Registry(config, state, store, clock)
        self._fill_guard = FillGuard(config, state, store, upstream, visibility, budget, metrics, cancel_readers, clock)
        self._refresher = Refresher(
            *(config, state, store, upstream, visibility, scheduler, self._fill_guard, clock, self._refreshed)
        )
        for repo in self._registry.adopt_config():
            self._fill_guard.forget(repo)

    def repo_name(self, repo_id: str) -> str | None:
        """The canonical name of a configured root or a registered dependency."""
        return self._registry.repo_name(repo_id)

    def dependencies(self, record: VisibilityRecord, root_id: str) -> list[dict]:
        return self._registry.dependencies(record, root_id)

    def request_pin(self, repo_id: str, oid: str, *, from_peer: bool = False) -> str:
        """Have a commit fetched: pending, busy, or miss when it cannot be had now."""
        name = self.repo_name(repo_id)
        with self.state.lock:
            repo = self.state.repos.get(repo_id)
            if name is None or name in self.state.withdrawing or (repo and repo.negatives.get(oid, 0) > self.clock()):
                return MISS
        root = self.config.root_by_id(repo_id)
        early = root and not (repo and repo.current) and self._request_early(root, oid, from_peer)
        if early:
            return early
        outcome = self.scheduler.submit(
            (repo_id, oid), ON_DEMAND, functools.partial(self._fill_pin, repo_id, name, oid)
        )
        if outcome == STARTED and not from_peer:
            self.notify(repo_id, oid)
        return BUSY if outcome == BUSY else PENDING

    def _request_early(self, root: Root, oid: str, from_peer: bool) -> str | None:
        """Have the refs of a root published, which come first, and remember a commit to fill then.
        None when they were published meanwhile."""
        outcome = self._refresher.submit(root, urgent=True)
        if outcome in (None, BUSY):
            return outcome or MISS
        with self.state.lock:
            repo = self.state.repos.get(root.repo_id)
            if repo and repo.current:
                return None
            asked = self._early.setdefault(root.repo_id, [])
            if oid in asked:
                return PENDING
            if len(asked) >= self.limits.max_pending_fills:
                return BUSY
            asked.append(oid)
        if not from_peer:
            self.notify(root.repo_id, oid)
        return PENDING

    def request_refresh(self, repo_id: str) -> None:
        """Refresh a root's refs now, unless upstream or a failure asked to wait."""
        root = self.config.root_by_id(repo_id)
        if root:
            self._refresher.submit(root, urgent=True)

    def want_tags(self, repo_id: str) -> None:
        """Have the next refreshes of a root list every tag."""
        with self.state.lock:
            repo = self.state.repos.get(repo_id)
            if repo:
                repo.tags_wanted_until = self.clock() + self.limits.complete_tags_ttl_s

    def on_record(self, record: VisibilityRecord) -> None:
        """Drop what `record` revokes: readers first, then the data."""
        self._record = record
        self._fill_guard.follow(record)

    def refresh_due(self) -> None:
        """Submit the refreshes and checks whose time has come, and record what withdrawals are left."""
        self._fill_guard.settle()
        record = self._record
        for root in self.config.roots:
            entry = record.repos.get(root.canonical) if record else None
            with self.state.lock:
                repo = self.state.repos.get(root.repo_id)
                main = repo.main if repo else None
            newer = bool(main and entry and entry.latest_main and entry.latest_main.oid != main.oid)
            self._refresher.submit(root, urgent=newer)
        self._submit_checks()
        self._report()

    def _report(self) -> None:
        now = self.clock()
        cooldowns = {}
        with self.state.lock:
            for repo in self.state.repos.values():
                label = repo_label(self.config, repo.repo_id)
                cooldowns[label] = max(cooldowns.get(label, 0), repo.cooldown_until - now)
                if repo.main:
                    self.metrics.main_age_seconds.labels(label).set(now - repo.main.observed_at)
                    for state in (FRESH, BACKOFF, TRANSIENT):
                        current = state == refresh_state(repo, now, self.limits)
                        self.metrics.main_refresh_state.labels(label, state).set(current)
        for label, seconds in cooldowns.items():
            self.metrics.cooldown_seconds.labels(label).set(seconds)

    def _submit_checks(self) -> None:
        """Have the dependencies checked that upstream was not asked about for long, a few at a time:
        the queue is there for clients."""
        now = self.clock()
        due = sorted(
            (self._check_at.get(repo_id, 0.0), repo_id, name)
            for repo_id, name in self._registry.all_dependencies().items()
            if repo_id not in self._checking and self._check_at.get(repo_id, 0.0) <= now
        )
        for _, repo_id, name in due[: self.limits.max_background_fills - len(self._checking)]:
            self._checking.add(repo_id)
            job = functools.partial(self._check_job, repo_id, name)
            if self.scheduler.submit((repo_id, "check"), BACKGROUND, job) == BUSY:
                self._checking.discard(repo_id)

    def _check_job(self, repo_id: str, name: str) -> None:
        try:
            if self._fill_guard.run(repo_id, name, functools.partial(self._check, repo_id, name)) == THROTTLED:
                self.state.save()
        finally:
            self._checked(repo_id)
            self._checking.discard(repo_id)

    def _check(self, repo_id: str, name: str) -> str:
        """Ask upstream whether a dependency is public, for the record and nothing else."""
        record, repo = self._fill_guard.begin(repo_id, name)
        if self.clock() < repo.cooldown_until:
            return COOLDOWN
        self.upstream.ls_refs(repo_id, name, ["HEAD"])
        self.visibility.admit(name, record.repos.get(name))
        return UNCHANGED

    def _checked(self, repo_id: str) -> None:
        jitter = random.uniform(0.5, 1)  # noqa: S311
        self._check_at[repo_id] = self.clock() + jitter * self.limits.dependency_check_interval_s

    def _fill_pin(self, repo_id: str, name: str, oid: str) -> bool:
        with self.state.lock:
            repo = self.state.repos.get(repo_id)
            first = not (repo and repo.current)
        # A repository's first fill brings its default branch too, so its other commits wait for it.
        with self._fill_guard.alone(repo_id, "" if first else oid):
            outcome = self._fill_guard.run(repo_id, name, functools.partial(self._pin, repo_id, name, oid))
        now = self.clock()
        with self.state.lock:
            repo = self.state.repos.get(repo_id)
            if repo and outcome in DONE:
                if outcome == PUBLISHED:
                    # Upstream answered.
                    repo.failures = 0
                repo.negatives.pop(oid, None)
            elif repo:
                lasting = outcome in (NOT_FOUND, WITHDRAWN)
                ttl = self.limits.negative_ttl_not_found_s if lasting else self.limits.negative_ttl_transient_s
                valid = {**{key: until for key, until in repo.negatives.items() if until > now}, oid: now + ttl}
                repo.negatives = dict(sorted(valid.items(), key=lambda item: item[1])[-MAX_NEGATIVES:])
                self.state.save()
        if outcome == PUBLISHED:
            self._checked(repo_id)
        return outcome in DONE

    def _pin(self, repo_id: str, name: str, oid: str) -> str:
        record, repo = self._fill_guard.begin(repo_id, name)
        if self.state.eligible(record, repo_id) and self.store.complete(repo, oid):
            if oid not in repo.pins:
                self.store.publish(repo, pins=[oid])
            return UNCHANGED
        if self.clock() < repo.cooldown_until:
            return COOLDOWN
        wants, refs = [oid], None
        if repo.current is None:
            if self.config.root_by_id(repo_id):
                raise StorageError(f"{name}: its refs are not published yet")
            listed = self.upstream.ls_refs(repo_id, name, ["HEAD"])
            refs = Refs(listed.head, {ref: tip for ref, tip in listed.refs.items() if ref == listed.head})
            wants += refs.refs.values()
        with self._fill_guard.fetched(repo, wants, record.repos.get(name)) as quarantine:
            self.store.publish(repo, quarantine=quarantine, pins=[oid], refs=refs)
        return PUBLISHED

    def _refreshed(self, root: Root) -> None:
        repo_id = root.repo_id
        # A record from before this refresh would call the main it published outdated.
        self._record = None
        with self.state.lock:
            early = self._early.pop(repo_id, [])
        busy = [oid for oid in early if self.request_pin(repo_id, oid, from_peer=True) == BUSY]
        with self.state.lock:
            self._early.setdefault(repo_id, []).extend(busy)
        commit = self._default_commit(repo_id)
        walked, again_at = self._walked.get(repo_id, (None, 0.0))
        if commit and (walked != commit or self.clock() >= again_at):
            self.scheduler.submit((repo_id, "deps"), BACKGROUND, functools.partial(self._discover, root))

    def _default_commit(self, repo_id: str) -> str | None:
        """The published tip of a root's default branch, if upstream said which that is."""
        # Held for the view not to be purged while it is read.
        with self.store.repo_lock(repo_id):
            repo = self.state.repos.get(repo_id)
            published = self.store.refs(repo) if repo else Refs()
        return published.refs.get(published.head)

    def _discover(self, root: Root) -> None:
        """Walk the submodules of the root's default branch. One that missed some is repeated sooner."""
        commit = self._default_commit(root.repo_id)
        if commit is None:
            return
        again_at = self.clock() + self.limits.max_backoff_s
        try:
            if self._registry.discover(root, commit, self._hold):
                again_at = self.clock() + self.limits.dependency_check_interval_s
        finally:
            self._walked[root.repo_id] = (commit, again_at)
        for unused in self._registry.prune(root.repo_id):
            self._fill_guard.forget(unused)

    def _hold(self, repo_id: str, name: str, oid: str) -> bool:
        """Have a commit of a dependency pinned, on this thread, and marked used."""
        now = self.clock()
        record = self.visibility.read_authoritative()
        with self.state.lock:
            repo = self.state.repos.get(repo_id)
            if repo and oid in repo.pins and self.state.eligible(record, repo_id):
                repo.pins[oid] = Pin(now, repo.pins[oid].generation)
                return True
            if repo and repo.negatives.get(oid, 0) > now:
                return False
        return self._fill_pin(repo_id, name, oid)
