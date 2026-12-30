"""Which repositories a replica may hold: the configured roots, and the dependencies that the
published default branch of a root refers to. Nothing a client asks for ever adds one."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from goc_config import dependency_repo_id, normalize_name
from goc_deps import walk
from goc_state import Dependency

if TYPE_CHECKING:  # pragma: no cover (imports for annotations only)
    from collections.abc import Callable
    from pathlib import Path

    from goc_config import Root, ServiceConfig
    from goc_deps import Submodule
    from goc_state import ReplicaState, RepoState
    from goc_storage import RepoStore
    from goc_visibility import VisibilityRecord


class Registry:
    def __init__(
        self,
        config: ServiceConfig,
        state: ReplicaState,
        store: RepoStore,
        clock: Callable[[], float] = time.time,
    ):
        self._config = config
        self._limits = config.limits
        self._state = state
        self._store = store
        self._clock = clock

    def _identity(self, name: str) -> tuple[str, str]:
        """The repo id and canonical name of the repository `name` means: a root for each of its aliases."""
        root = self._config.root_by_name(name)
        return (root.repo_id, root.canonical) if root else (dependency_repo_id(name), name)

    def repo_name(self, repo_id: str) -> str | None:
        """The canonical name of a root or a registered dependency."""
        root = self._config.root_by_id(repo_id)
        if root:
            return root.canonical
        with self._state.lock:
            return next(
                (
                    name
                    for deps in self._state.registry.values()
                    for name, dep in deps.items()
                    if dep.repo_id == repo_id
                ),
                None,
            )

    def adopt_config(self) -> list[RepoState]:
        """Bring a restored registry in line with the configured roots. Returns the restored
        repositories that no longer mean what their id says, or that nothing refers to any more."""
        with self._state.lock:
            repos = list(self._state.repos.values())
            renamed = {repo.repo_id for repo in repos if (repo.repo_id, repo.name) != self._identity(repo.name)}
            self._state.registry = {
                root_id: self._canonical(deps)
                for root_id, deps in self._state.registry.items()
                if self._config.root_by_id(root_id) and root_id not in renamed
            }
            # One that never published is kept: it may hold a cooldown.
            return [
                repo
                for repo in repos
                if repo.repo_id in renamed or (repo.current and self.repo_name(repo.repo_id) is None)
            ]

    def _canonical(self, deps: dict[str, Dependency]) -> dict[str, Dependency]:
        """These dependencies by today's identities. Names that now mean one repository become one entry."""
        merged = {}
        for dep in sorted(deps.values(), key=lambda dep: dep.last_seen):
            # Not by its key: that is a root's name for what was one of the root's aliases.
            repo_id, canonical = self._identity(normalize_name(dep.name))
            merged[canonical] = Dependency(repo_id, dep.name, dep.last_seen)
        return merged

    def all_dependencies(self) -> dict[str, str]:
        """The repo ids and canonical names of the dependencies of every root, but for roots themselves."""
        with self._state.lock:
            return {
                dep.repo_id: name
                for deps in self._state.registry.values()
                for name, dep in deps.items()
                if not self._config.root_by_id(dep.repo_id)
            }

    def dependencies(self, record: VisibilityRecord, root_id: str) -> list[dict]:
        """The root's dependencies that may be served under `record`, with their latest used pins."""
        listed = []
        with self._state.lock:
            for _, dep in sorted(self._state.registry.get(root_id, {}).items()):
                repo = self._state.eligible(record, dep.repo_id)
                if repo:
                    pins = sorted(repo.pins, key=lambda oid: repo.pins[oid].last_used, reverse=True)
                    kept = sorted(pins[: self._limits.max_pins_per_dep])
                    root = self._config.root_by_id(dep.repo_id)
                    name, aliases = (root.name, list(root.aliases)) if root else (dep.name, [])
                    listed.append({"repoId": dep.repo_id, "name": name, "aliases": aliases, "pins": kept})
        return listed

    def discover(self, root: Root, commit: str, hold: Callable[[str, str, str], bool]) -> bool:
        """Register what `commit`, the tip of the root's published default branch, refers to.
        `hold(repo_id, name, oid)` makes a commit local. False when some of them could not be."""
        whole = True

        def ensure(sub: Submodule) -> Path | None:
            nonlocal whole
            repo_id, name = self._identity(sub.name)
            held = hold(repo_id, name, sub.oid)
            whole = whole and held
            with self._state.lock:
                deps = self._state.registry.setdefault(root.repo_id, {})
                if held or name in deps:
                    deps[name] = Dependency(repo_id, sub.display, self._clock())
            return self._store.store_dir(repo_id) if held else None

        walk(root.canonical, commit, self._store.store_dir(root.repo_id), ensure, self._limits)
        return whole

    def prune(self, root_id: str) -> list[RepoState]:
        """Forget the root's dependencies its default branch stopped referring to long ago, and the oldest
        past the bound. Returns the repositories nothing refers to any more."""
        oldest = self._clock() - self._limits.dependency_retention_s
        with self._state.lock:
            deps = self._state.registry.get(root_id, {})
            kept = sorted(deps, key=lambda name: deps[name].last_seen, reverse=True)[: self._limits.max_deps_per_root]
            gone = [name for name, dep in deps.items() if name not in kept or dep.last_seen < oldest]
            dropped = [deps.pop(name).repo_id for name in gone]
            self._state.save()
            repos = (self._state.repos.get(repo_id) for repo_id in dropped if self.repo_name(repo_id) is None)
            return [repo for repo in repos if repo]
