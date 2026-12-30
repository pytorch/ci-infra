"""Keeps the published refs of the roots the same as upstream's, and knows how the last try went."""

from __future__ import annotations

import contextlib
import functools
from typing import TYPE_CHECKING

from goc_barerepo import StorageError
from goc_fillguard import COOLDOWN, DONE, PUBLISHED, SUPERSEDED, UNCHANGED
from goc_observer import THROTTLED, TRANSIENT, WITHDRAWN
from goc_refs import MAIN_REF, Refs
from goc_scheduler import REFRESH
from goc_state import MainObservation

if TYPE_CHECKING:  # pragma: no cover (imports for annotations only)
    from collections.abc import Callable, Iterator

    from goc_config import Limits, Root, ServiceConfig
    from goc_fillguard import FillGuard
    from goc_scheduler import FillScheduler
    from goc_state import ReplicaState, RepoState
    from goc_storage import RepoStore
    from goc_upstream import Upstream
    from goc_visibility import RepoRecord, VisibilityStore

FRESH, BACKOFF = "fresh", "backoff"
# RepoState.refresh after a refresh that failed because of upstream. Only these allow a stale main.
UPSTREAM_FAILED = {TRANSIENT: TRANSIENT, THROTTLED: BACKOFF, COOLDOWN: BACKOFF}

HEADS = "refs/heads/"
RELEASE_HEADS = "refs/heads/release/"
TAGS = "refs/tags/"
RELEASE_TAGS = tuple(f"{TAGS}v{digit}" for digit in range(10))
MAIN_PROBES = 3


def refresh_state(repo: RepoState, now: float, limits: Limits) -> str:
    """The `refresh` of a lookup. Empty when nothing says whether the published main is still
    upstream's, nor that upstream cannot be asked."""
    if repo.refresh == FRESH and not (repo.main and now - repo.main.observed_at <= limits.fresh_window_s):
        return ""
    return repo.refresh


class Refresher:
    """`refreshed` is called after every refresh that succeeded, on its thread."""

    def __init__(
        self,
        config: ServiceConfig,
        state: ReplicaState,
        store: RepoStore,
        upstream: Upstream,
        visibility: VisibilityStore,
        scheduler: FillScheduler,
        fill_guard: FillGuard,
        clock: Callable[[], float],
        refreshed: Callable[[Root], None],
    ):
        self._limits = config.limits
        self._state = state
        self._store = store
        self._upstream = upstream
        self._visibility = visibility
        self._scheduler = scheduler
        self._fill_guard = fill_guard
        self._clock = clock
        self._refreshed = refreshed
        self._due: dict[str, float] = {}
        for repo in state.repos.values():
            # A failure before the start does not tell that upstream cannot be asked now.
            if repo.refresh != FRESH:
                repo.refresh = ""

    def submit(self, root: Root, *, urgent: bool) -> str | None:
        """Have a root refreshed when that is due, or now when urgent. None: not now, for it is not
        due, or a failure or upstream asked to wait."""
        now = self._clock()
        due = now >= self._due.get(root.repo_id, 0)
        with self._state.lock:
            repo = self._state.repos.get(root.repo_id)
            if not due and (not urgent or (repo and repo.failures)):
                return None
            if repo and now < repo.cooldown_until:
                if due:
                    repo.refresh = BACKOFF
                return None
        return self._scheduler.submit((root.repo_id, "refs"), REFRESH, functools.partial(self._run, root))

    def _run(self, root: Root) -> None:
        repo_id = root.repo_id
        started = self._clock()
        outcome = self._fill_guard.run(repo_id, root.canonical, functools.partial(self._refresh, root))
        if outcome in DONE:
            self._due[repo_id] = started + self._limits.min_refresh_interval_s
            self._refreshed(root)
            return
        with self._state.lock:
            repo = self._state.repos.get(repo_id)
            if repo:
                repo.refresh = UPSTREAM_FAILED.get(outcome, "")
        wait = 0.0
        if outcome == WITHDRAWN:
            self._fill_guard.backoff(repo_id)
            wait = self._limits.withdrawal_hold_s
        elif outcome == THROTTLED:
            # Counted already. Upstream may have named a deadline that is over.
            wait = self._limits.min_refresh_interval_s
        elif outcome not in (COOLDOWN, SUPERSEDED):
            wait = self._fill_guard.backoff(repo_id)
        self._due[repo_id] = self._clock() + wait
        self._state.save()

    def _refresh(self, root: Root) -> str:
        repo_id, name = root.repo_id, root.canonical
        for _ in range(MAIN_PROBES):
            record, repo = self._fill_guard.begin(repo_id, name)
            now = self._clock()
            if now < repo.cooldown_until:
                return COOLDOWN
            before = record.repos.get(name)
            every_tag = root.complete_tags or now < repo.tags_wanted_until
            tags = [TAGS] if every_tag else RELEASE_TAGS
            listed = self._upstream.ls_refs(repo_id, name, ["HEAD", MAIN_REF, RELEASE_HEADS, *tags])
            if not listed.refs:
                raise StorageError(f"{name} lists no refs")
            main = listed.refs.get(MAIN_REF)
            admitted = self._visibility.admit(name, before)
            seen = before.main_seq if before else 0
            if main is None or self._visibility.observe_main(name, main, int(now), seen):
                break
        else:
            return SUPERSEDED
        named, kept = (listed.head, MAIN_REF), (RELEASE_HEADS, TAGS)
        refs = {ref: oid for ref, oid in listed.refs.items() if ref in named or ref.startswith(kept)}
        with self._alone(repo_id, {refs[ref] for ref in named if ref in refs}):
            return self._publish(repo, Refs(listed.head, refs), admitted, int(now), every_tag)

    @contextlib.contextmanager
    def _alone(self, repo_id: str, oids: set[str]) -> Iterator[None]:
        """Keep the fills of these commits out."""
        with contextlib.ExitStack() as held:
            for oid in sorted(oids):
                held.enter_context(self._fill_guard.alone(repo_id, oid))
            yield

    def _publish(self, repo: RepoState, refs: Refs, admitted: RepoRecord, observed_at: int, every_tag: bool) -> str:
        """Make `refs`, as upstream listed them at `observed_at`, the published ones."""
        current = self._store.refs(repo)
        changed = repo.current is None or (current.head, current.refs) != (refs.head, refs.refs)
        with self._state.lock:
            pins = {oid for ref, oid in refs.refs.items() if ref.startswith(HEADS)} - repo.pins.keys()
            # Those the store holds with all they reach cost no request: git looks there first.
            wants = sorted(set(refs.refs.values()) - {*current.refs.values(), *repo.pins})
            if changed:
                repo.tags_verified_at = 0
                self._state.save()
            if wants and self._clock() < repo.cooldown_until:
                return COOLDOWN
        with (
            self._fill_guard.fetched(repo, wants, admitted) if wants else contextlib.nullcontext() as quarantine,
            self._store.repo_lock(repo.repo_id),
        ):
            if changed or pins:
                self._store.publish(repo, quarantine=quarantine, pins=pins, refs=refs)
            main = refs.refs.get(MAIN_REF)
            with self._state.lock:
                repo.main = MainObservation(main, observed_at) if main else None
                repo.refresh = FRESH
                if every_tag:
                    repo.tags_verified_at = observed_at
                repo.failures = 0
                self._state.save()
        return PUBLISHED if changed or pins else UNCHANGED
