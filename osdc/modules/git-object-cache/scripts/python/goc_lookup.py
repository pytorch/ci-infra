"""Answers lookups: whether a commit can be served now, from which view, and with which main."""

from __future__ import annotations

import functools
import hashlib
import logging
import random
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from goc_barerepo import StorageError
from goc_config import API_VERSION, PROFILE_PIN, PROFILE_TAGS
from goc_metrics import repo_label
from goc_observer import TRANSIENT
from goc_publisher import MISS, PENDING
from goc_refresh import BACKOFF, FRESH, refresh_state
from goc_state import Pin
from goc_visibility import VisibilityUnavailableError

if TYPE_CHECKING:  # pragma: no cover (imports for annotations only)
    from collections.abc import Callable

    from goc_config import ServiceConfig
    from goc_metrics import Metrics
    from goc_publisher import Publisher
    from goc_state import MainObservation, ReplicaState, RepoState
    from goc_storage import RepoStore
    from goc_visibility import LatestMain, VisibilityStore

log = logging.getLogger("git-object-cache")

HIT = "hit"
MAX_CLOCK_SKEW_S = 30
RETRY_AFTER_BOUNDS_MS = (500, 1500)
REFS_DIGESTS = 4096


@dataclass(frozen=True)
class _View:
    handle: str
    main: MainObservation | None = None
    refresh: str = FRESH
    tags_complete: bool = False


class LookupService:
    def __init__(
        self,
        config: ServiceConfig,
        state: ReplicaState,
        store: RepoStore,
        visibility: VisibilityStore,
        publisher: Publisher,
        metrics: Metrics,
        clock: Callable[[], float] = time.time,
    ):
        self._config = config
        self._limits = config.limits
        self._state = state
        self._store = store
        self._visibility = visibility
        self._publisher = publisher
        self._metrics = metrics
        self._clock = clock
        # Views never change, so neither does the digest of one's refs.
        self._refs_digest = functools.lru_cache(maxsize=REFS_DIGESTS)(self._read_refs_digest)

    def lookup(self, repo_id: str, oid: str, profile: str) -> dict:
        """The Shared v1 response, with every required key."""
        with self._metrics.lookup_seconds.time():
            status, view, dependencies = self._answer(repo_id, oid, profile)
        self._metrics.lookups.labels(repo_label(self._config, repo_id), profile, status).inc()
        main = view.main if view else None
        return {
            "version": API_VERSION,
            "repoId": repo_id,
            "oid": oid,
            "profile": profile,
            "status": status,
            "generation": view.handle if view else None,
            "main": main and {"oid": main.oid, "observedAt": main.observed_at, "refresh": view.refresh},
            "tagsComplete": bool(view and view.tags_complete),
            "dependencies": dependencies,
            "retryAfterMs": self._retry_after_ms() if status == PENDING else None,
        }

    def _retry_after_ms(self) -> int:
        low, high = RETRY_AFTER_BOUNDS_MS
        jitter = random.uniform(0.75, 1.25)  # noqa: S311
        return min(high, max(low, int(self._limits.retry_after_ms * jitter)))

    def _answer(self, repo_id: str, oid: str, profile: str) -> tuple[str, _View | None, list[dict]]:
        try:
            record = self._visibility.read_authoritative()
        except VisibilityUnavailableError:
            log.warning("lookup of %s: nothing is known to be public", repo_id, exc_info=True)
            return MISS, None, []
        name = self._publisher.repo_name(repo_id)
        if name is None:
            return MISS, None, []
        root = self._config.root_by_id(repo_id)
        entry = record.repos.get(name)
        if entry and not entry.public:
            # Refreshes probe a withdrawn root again. A dependency wanted now need not wait for its next check.
            if not root and self._clock() - entry.updated_at >= self._limits.withdrawal_hold_s:
                self._publisher.request_pin(repo_id, oid)
            return MISS, None, []
        if self._state.revoked(record, name):
            return MISS, None, []
        dependencies = self._publisher.dependencies(record, repo_id) if root else []
        if profile == PROFILE_TAGS:
            self._publisher.want_tags(repo_id)
        repo = self._state.eligible(record, repo_id)
        if not repo or oid not in repo.pins:
            return self._publisher.request_pin(repo_id, oid), None, dependencies
        try:
            view = self._view(repo, oid, profile, entry.latest_main)
        except (StorageError, OSError):
            log.exception("%s: no view to hand out", name)
            view = None
        return (HIT if view else MISS), view, dependencies

    def _view(self, repo: RepoState, oid: str, profile: str, latest: LatestMain | None) -> _View | None:
        if profile == PROFILE_PIN:
            handle = self._handle(repo, oid, None, same_refs=False)
            return _View(handle) if handle else None
        now = self._clock()
        with self._state.lock:
            main = repo.main
            refresh = refresh_state(repo, now, self._limits)
            tags_verified = self._tags_verified(repo, now)
        if main is None:
            # A dependency, or a root whose upstream has no such branch.
            return None
        every_tag = profile == PROFILE_TAGS
        published = latest is not None and latest.oid == main.oid
        usable = published and 0 < main.observed_at <= now + MAX_CLOCK_SKEW_S
        ready = usable and refresh == FRESH and (tags_verified or not every_tag)
        if not ready:
            self._publisher.request_refresh(repo.repo_id)
            # Zero forbids a stale main, whatever its age.
            allowed = self._config.max_stale_main_s
            tolerable = refresh in (TRANSIENT, BACKOFF) and allowed > 0 and now - main.observed_at <= allowed
            if every_tag or not (usable and tolerable):
                return None
        handle = self._handle(repo, oid, main.oid, same_refs=every_tag)
        if handle is None:
            return None
        with self._state.lock:
            # Read with the current view, which a refresh may have replaced by one without every tag.
            tags_complete = self._same_refs(repo, handle) and self._tags_verified(repo, now)
        if every_tag and not tags_complete:
            return None
        return _View(handle, main, refresh, tags_complete)

    def _tags_verified(self, repo: RepoState, now: float) -> bool:
        return repo.tags_verified_at > 0 and now - repo.tags_verified_at <= self._limits.fresh_window_s

    def _handle(self, repo: RepoState, oid: str, main_oid: str | None, *, same_refs: bool) -> str | None:
        """A view of the repository with time left, and this main when given. A new handle when all are too old."""
        handle = self._pick(repo, oid, main_oid, same_refs)
        if handle:
            return handle
        with self._store.repo_lock(repo.repo_id):
            handle = self._pick(repo, oid, main_oid, same_refs)
            if handle is None:
                self._store.mint(repo)
                handle = self._pick(repo, oid, main_oid, same_refs)
            return handle

    def _pick(self, repo: RepoState, oid: str, main_oid: str | None, same_refs: bool) -> str | None:
        """The view last handed out for the commit, for its cached packs, else the current one."""
        now = self._clock()
        with self._state.lock:
            pin = repo.pins.get(oid)
            if pin is None:
                return None
            for handle in (pin.generation, repo.current):
                view = repo.generations.get(handle)
                if (
                    view
                    and view.expires_at - now >= self._limits.generation_ttl_s / 2
                    and view.head == repo.head
                    and (main_oid is None or view.main_oid == main_oid)
                    and (not same_refs or self._same_refs(repo, handle))
                ):
                    repo.pins[oid] = Pin(now, handle)
                    return handle
        return None

    def _same_refs(self, repo: RepoState, handle: str) -> bool:
        """Whether a view has the refs of the current one."""
        return handle == repo.current or self._refs_digest(repo.repo_id, handle) == self._refs_digest(
            repo.repo_id, repo.current
        )

    def _read_refs_digest(self, repo_id: str, handle: str) -> bytes:
        packed_refs = self._store.view_dir(repo_id, handle) / "packed-refs"
        return hashlib.sha256(packed_refs.read_bytes()).digest()
