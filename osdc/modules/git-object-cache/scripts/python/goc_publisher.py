"""Fills the store from upstream: commits on demand, each root's refs, and the dependencies of its main."""

from __future__ import annotations

import contextlib
import functools
import logging
import math
import threading
import time
from typing import TYPE_CHECKING

from goc_barerepo import StorageError
from goc_fillguard import FillGuard
from goc_metrics import repo_label
from goc_observer import THROTTLED, WITHDRAWN
from goc_refs import MAIN_REF, Refs
from goc_registry import Registry
from goc_scheduler import BACKGROUND, BUSY, ON_DEMAND, REFRESH, STARTED
from goc_state import MainObservation, Pin
from goc_upstream import NOT_FOUND

if TYPE_CHECKING:  # pragma: no cover (imports for annotations only)
    from collections.abc import Callable, Iterator

    from goc_config import Limits, Root, ServiceConfig
    from goc_disk import DiskBudget
    from goc_metrics import Metrics
    from goc_scheduler import FillScheduler
    from goc_state import ReplicaState, RepoState
    from goc_storage import RepoStore
    from goc_upstream import Upstream
    from goc_visibility import VisibilityRecord, VisibilityStore

log = logging.getLogger("git-object-cache")

PENDING, MISS = "pending", "miss"
FRESH, BACKOFF, TRANSIENT = "fresh", "backoff", "transient"
# How a fill ends, next to what FillGuard.run returns.
PUBLISHED, UNCHANGED, COOLDOWN, SUPERSEDED = "published", "unchanged", "cooldown", "superseded"
DONE = frozenset({PUBLISHED, UNCHANGED})

RELEASE_HEADS = "refs/heads/release/"
TAGS = "refs/tags/"
RELEASE_TAGS = tuple(f"{TAGS}v{digit}" for digit in range(10))
MAX_NEGATIVES = 4096
MAIN_PROBES = 3


def refresh_state(repo: RepoState, now: float, limits: Limits) -> str:
    """How far the published main can be trusted to be upstream's: the `refresh` of a lookup."""
    if repo.main and now - repo.main.observed_at <= limits.fresh_window_s:
        return FRESH
    return BACKOFF if now < repo.cooldown_until else TRANSIENT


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
        self._refresh_at: dict[str, float] = {}
        # root repo_id -> the main last walked, and when to walk it again
        self._walked: dict[str, tuple[str, float]] = {}
        self._fetching_lock = threading.Lock()
        self._fetching: dict[tuple[str, str], list] = {}
        self._registry = Registry(config, state, store, clock)
        self._fill_guard = FillGuard(config, state, store, upstream, visibility, budget, metrics, cancel_readers, clock)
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
        if name is None:
            return MISS
        with self.state.lock:
            repo = self.state.repos.get(repo_id)
            if repo and repo.negatives.get(oid, 0) > self.clock():
                return MISS
        root = self.config.root_by_id(repo_id)
        if root and not (repo and repo.current):
            return self._submit_refresh(root, urgent=True)
        outcome = self.scheduler.submit(
            (repo_id, oid), ON_DEMAND, functools.partial(self._fill_pin, repo_id, name, oid)
        )
        if outcome == STARTED and not from_peer:
            self.notify(repo_id, oid)
        return BUSY if outcome == BUSY else PENDING

    def request_refresh(self, repo_id: str) -> None:
        """Refresh a root's refs now, unless upstream or a failure asked to wait."""
        root = self.config.root_by_id(repo_id)
        if root:
            self._submit_refresh(root, urgent=True)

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
        """Submit the refreshes whose time has come."""
        record = self._record
        for root in self.config.roots:
            entry = record.repos.get(root.canonical) if record else None
            with self.state.lock:
                repo = self.state.repos.get(root.repo_id)
                main = repo.main if repo else None
            newer = bool(main and entry and entry.latest_main and entry.latest_main.oid != main.oid)
            self._submit_refresh(root, urgent=newer)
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

    def _submit_refresh(self, root: Root, *, urgent: bool) -> str:
        now = self.clock()
        with self.state.lock:
            repo = self.state.repos.get(root.repo_id)
            cooling = bool(repo and now < repo.cooldown_until)
            urgent = urgent and not (repo and repo.failures)
        if cooling or (now < self._refresh_at.get(root.repo_id, 0) and not urgent):
            return MISS
        outcome = self.scheduler.submit((root.repo_id, "refs"), REFRESH, functools.partial(self._refresh_job, root))
        return BUSY if outcome == BUSY else PENDING

    @contextlib.contextmanager
    def _exclusive(self, key: tuple[str, str]) -> Iterator[None]:
        """Hold off other threads that want the same key: a walk fetches outside the scheduler's."""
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

    def _fill_pin(self, repo_id: str, name: str, oid: str) -> bool:
        with self.state.lock:
            repo = self.state.repos.get(repo_id)
            first = not (repo and repo.current)
        # A repository's first fill brings its default branch too, so its other commits wait for it.
        with self._exclusive((repo_id, "" if first else oid)):
            outcome = self._fill_guard.run(repo_id, name, functools.partial(self._pin, repo_id, name, oid))
        now = self.clock()
        with self.state.lock:
            repo = self.state.repos.get(repo_id)
            if repo and outcome in DONE:
                repo.failures = 0
                repo.negatives.pop(oid, None)
            elif repo:
                lasting = outcome in (NOT_FOUND, WITHDRAWN)
                ttl = self.limits.negative_ttl_not_found_s if lasting else self.limits.negative_ttl_transient_s
                valid = {**{key: until for key, until in repo.negatives.items() if until > now}, oid: now + ttl}
                repo.negatives = dict(sorted(valid.items(), key=lambda item: item[1])[-MAX_NEGATIVES:])
                self.state.save()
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

    def _refresh_job(self, root: Root) -> None:
        repo_id = root.repo_id
        started = self.clock()
        outcome = self._fill_guard.run(repo_id, root.canonical, functools.partial(self._refresh, root))
        now = self.clock()
        if outcome in DONE:
            self._refresh_at[repo_id] = started + self.limits.min_refresh_interval_s
            # A record from before this refresh would call the main it published outdated.
            self._record = None
            with self.state.lock:
                repo = self.state.repos.get(repo_id)
                main = repo.main if repo else None
            walked, again_at = self._walked.get(repo_id, (None, 0.0))
            if main and (walked != main.oid or now >= again_at):
                self.scheduler.submit((repo_id, "deps"), BACKGROUND, functools.partial(self._discover, root))
        elif outcome in (COOLDOWN, SUPERSEDED):
            self._refresh_at[repo_id] = now
        else:
            if outcome == WITHDRAWN:
                self._fill_guard.backoff(repo_id)
                wait = self.limits.withdrawal_hold_s
            elif outcome == THROTTLED:
                # Counted already. Upstream may have named a deadline that is over.
                wait = self.limits.min_refresh_interval_s
            else:
                wait = self._fill_guard.backoff(repo_id)
            self._refresh_at[repo_id] = now + wait
            self.state.save()

    def _refresh(self, root: Root) -> str:
        repo_id, name = root.repo_id, root.canonical
        for _ in range(MAIN_PROBES):
            record, repo = self._fill_guard.begin(repo_id, name)
            now = self.clock()
            if now < repo.cooldown_until:
                return COOLDOWN
            before = record.repos.get(name)
            every_tag = root.complete_tags or now < repo.tags_wanted_until
            tags = [TAGS] if every_tag else RELEASE_TAGS
            listed = self.upstream.ls_refs(repo_id, name, ["HEAD", MAIN_REF, RELEASE_HEADS, *tags])
            main = listed.refs.get(MAIN_REF)
            if main is None:
                raise StorageError(f"{name} has no {MAIN_REF}")
            admitted = self.visibility.admit(name, before)
            if self.visibility.observe_main(name, main, int(now), before.main_seq if before else 0):
                break
        else:
            return SUPERSEDED
        kept = (RELEASE_HEADS, TAGS)
        refs = Refs(MAIN_REF, {ref: oid for ref, oid in listed.refs.items() if ref == MAIN_REF or ref.startswith(kept)})
        current = self.store.refs(repo).refs
        changed = repo.current is None or current != refs.refs
        with self.state.lock:
            # Those the store holds with all they reach cost no request: git looks there first.
            wants = sorted(set(refs.refs.values()) - {*current.values(), *repo.pins})
            if changed and not every_tag:
                # Before the view without the other tags can be handed out.
                repo.tags_verified_at = 0
        with (
            self._fill_guard.fetched(repo, wants, admitted) if wants else contextlib.nullcontext() as quarantine,
            self.store.repo_lock(repo_id),
        ):
            if changed:
                self.store.publish(repo, quarantine=quarantine, refs=refs)
            with self.state.lock:
                repo.main = MainObservation(main, int(now))
                if every_tag:
                    repo.tags_verified_at = int(now)
                repo.failures = 0
                self.state.save()
        return PUBLISHED if changed else UNCHANGED

    def _discover(self, root: Root) -> None:
        """Walk the submodules of the root's published main. A walk that missed some is repeated later."""
        with self.state.lock:
            repo = self.state.repos.get(root.repo_id)
            main = repo.main if repo else None
        if main is None:
            return
        again_at = self.clock() + self.limits.max_backoff_s
        try:
            if self._registry.discover(root, main.oid, self._hold):
                again_at = math.inf
        finally:
            self._walked[root.repo_id] = (main.oid, again_at)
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
