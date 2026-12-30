"""Git objects on disk: one store per repository, and the immutable views clients read.

A store holds every committed pack of a repository. A view is a bare repository of its own that
hardlinks the packs committed when it was made and borrows from nowhere, so nothing published,
repacked or evicted later changes what it serves. replica-state.json is the commit point: what it
does not name is a leftover, never served, and removed by the next writer or by `reconcile`.

Lock order: the repository's lock, then `state.lock`. Never call in here holding `state.lock`.
"""

from __future__ import annotations

import contextlib
import copy
import logging
import os
import shutil
import threading
import time
import uuid
from typing import TYPE_CHECKING

from goc_barerepo import (
    StorageError,
    alternates_file,
    init_bare,
    inspect,
    is_whole,
    keep_packs,
    link_packs,
    pack_dir,
    pack_names,
    pack_sizes,
    sync_tree,
    verify,
)
from goc_config import OID_RE, PACK_STAGING
from goc_git import run_git
from goc_refs import MAIN_REF, SERVED_REF_RE, Refs, packed_refs, parse_packed_refs
from goc_state import Generation, Pin, atomic_write, fsync_dir

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from pathlib import Path

    from goc_config import Limits
    from goc_state import ReplicaState, RepoState

log = logging.getLogger("git-object-cache")

PIN_REFS = "refs/osdc/pins/"


class RepoStore:
    def __init__(
        self, data_dir: Path, state: ReplicaState, limits: Limits, clock: Callable[[], float] = time.time
    ) -> None:
        self.data_dir = data_dir
        self.state = state
        self.limits = limits
        self.clock = clock
        self._locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.Lock()
        for area in ("state", "quarantine", "stores", "views", "packs", "trash"):
            (data_dir / area).mkdir(parents=True, exist_ok=True)
        fsync_dir(data_dir)

    def repo_lock(self, repo_id: str) -> threading.RLock:
        """Serialises changes to one repository. Never hold it for a fetch or a repack."""
        with self._locks_guard:
            return self._locks.setdefault(repo_id, threading.RLock())

    def store_dir(self, repo_id: str) -> Path:
        return self.data_dir / "stores" / f"{repo_id}.git"

    def view_dir(self, repo_id: str, handle: str) -> Path:
        return self.data_dir / "views" / repo_id / handle / f"{repo_id}.git"

    @contextlib.contextmanager
    def quarantine(self, repo_id: str) -> Iterator[Path]:
        """A throwaway bare repository that borrows the store's objects."""
        git_dir = self.data_dir / "quarantine" / repo_id / f"{uuid.uuid4().hex}.git"
        try:
            init_bare(git_dir)
            objects = self.store_dir(repo_id) / "objects"
            if objects.is_dir():
                alternates_file(git_dir).write_text(f"{objects.resolve()}\n")
            yield git_dir
        finally:
            self._remove(git_dir)

    def complete(self, repo: RepoState, oid: str) -> bool:
        """Whether `oid` is a commit of which everything it reaches is in the store."""
        if oid in repo.pins:
            return True
        if not repo.packs:
            return False
        store = self.store_dir(repo.repo_id)
        try:
            if inspect(store, {oid})[oid][0] != "commit":
                return False
            verify(store, {oid}, self._tips(repo), self.limits.fill_timeout_s)
        except StorageError as exc:
            log.info("%s: %s is not complete: %s", repo.name, oid, exc)
            return False
        return True

    def refs(self, repo: RepoState) -> Refs:
        """The heads and tags of the current view."""
        with self.state.lock:
            current, head = repo.current, repo.head
        if current is None:
            return Refs()
        return parse_packed_refs((self.view_dir(repo.repo_id, current) / "packed-refs").read_bytes(), head)

    def publish(
        self,
        repo: RepoState,
        *,
        quarantine: Path | None = None,
        pins: Iterable[str] = (),
        refs: Refs | None = None,
    ) -> Generation:
        """Commit the quarantine's packs, these pins and, when given, these heads and tags in place
        of all current ones, as a new current view. On any failure nothing served changes.

        Peeled oids come from the tag objects, never from `refs.peeled`: git trusts packed-refs on
        them, so a wrong or absent one would be served as fact.
        """
        with self._writing(repo):
            current = self.refs(repo)
            pins = set(pins)
            wanted = current if refs is None else refs
            _check_names(pins, wanted)
            added = sorted(pack_names(quarantine) - set(repo.packs)) if quarantine else []
            packs = repo.packs + added
            handle = f"g{uuid.uuid4().hex}"
            view = self.view_dir(repo.repo_id, handle).parent
            building = view.with_name(f"{handle}.tmp")
            git_dir = building / f"{repo.repo_id}.git"
            store = self.store_dir(repo.repo_id)
            try:
                if not store.is_dir():
                    self._create_store(store)
                init_bare(git_dir, wanted.head)
                link_packs(repo.packs, store, git_dir)
                if quarantine:
                    link_packs(added, quarantine, git_dir)
                served = Refs(wanted.head, dict(wanted.refs), self._admit(git_dir, pins, wanted, repo, current))
                (git_dir / "packed-refs").write_bytes(packed_refs(served))
                (git_dir / "git-daemon-export-ok").touch()
                sync_tree(building)
                link_packs(added, git_dir, store)
                fsync_dir(pack_dir(store))
                os.replace(building, view)
                fsync_dir(view.parent)
                fsync_dir(view.parent.parent)
                now = self.clock()
                generation = Generation(
                    *(handle, now, now + self.limits.generation_ttl_s, repo.epoch),
                    *(served.refs.get(MAIN_REF), packs, served.head),
                )
                with self._transaction(repo):
                    repo.packs = packs
                    repo.head = served.head
                    repo.generations[handle] = generation
                    repo.current = handle
                    repo.pins.update({oid: Pin(now, handle) for oid in pins})
            except BaseException:
                self._remove(building)
                self._remove(view)
                raise
            if pins or refs is not None:
                try:
                    self._write_store_refs(repo)
                except OSError:
                    log.exception("%s: published %s, but the store's refs are out of date", repo.name, handle)
            return generation

    def mint(self, repo: RepoState) -> Generation:
        """A fresh handle over the packs and refs already published."""
        if repo.current is None:
            raise StorageError(f"{repo.name} has nothing published")
        return self.publish(repo)

    def compact(self, repo: RepoState, *, full: bool = False) -> None:
        """Roll every pack but the largest into one or, when full, rewrite only what the current
        refs and pins reach. Existing views keep the packs they have.

        The packing runs without the lock. What was published meanwhile is kept; a repository that
        changed in another way raises StorageError, and stays as it is.
        """
        store = self.store_dir(repo.repo_id)
        with self._writing(repo):
            replaced, epoch = repo.packs, repo.epoch
            if len(replaced) < (1 if full else 3):
                return
            # A fetch must never negotiate with an evicted pin whose objects this drops.
            self._write_store_refs(repo)
            tips = self._tips(repo)
            sizes = pack_sizes(store, replaced)
            largest = max(sizes, key=sizes.__getitem__)
        if full:
            kept, mode, wanted = [], "--revs", sorted(tips)
        else:
            kept, mode = [largest], "--stdin-packs"
            wanted = [f"{'^' if name == largest else ''}{name}.pack" for name in replaced]
        with self.quarantine(repo.repo_id) as scratch:
            options = ("-q", mode, "--non-empty", "--delta-base-offset")
            run_git(
                scratch,
                *("pack-objects", *options, str(pack_dir(scratch) / "pack")),
                stdin="".join(f"{line}\n" for line in wanted).encode(),
                timeout=self.limits.fill_timeout_s,
            )
            made = sorted(pack_names(scratch))
            sync_tree(pack_dir(scratch))
            with self._writing(repo):
                if repo.epoch != epoch or not set(replaced) <= set(repo.packs):
                    raise StorageError(f"{repo.name} changed while it was compacted")
                later = [name for name in repo.packs if name not in replaced]
                if full:
                    # A pin published meanwhile may rest on objects that nothing reached before.
                    alternates_file(scratch).unlink()
                    link_packs(later, store, scratch)
                    verify(scratch, self._tips(repo) - tips, tips, self.limits.fill_timeout_s)
                link_packs(made, scratch, store)
                fsync_dir(pack_dir(store))
                with self._transaction(repo):
                    repo.packs = list(dict.fromkeys([*kept, *made, *later]))

    def purge(self, repo_id: str) -> None:
        """Forget a repository and delete its data. A fill still running for it can no longer publish."""
        with self.repo_lock(repo_id):
            with self.state.lock:
                self.state.repos.pop(repo_id, None)
            try:
                self.state.save()
            finally:
                for path in self._areas(repo_id):
                    self._remove(path)

    def drop_generation(self, repo: RepoState, handle: str) -> None:
        with self._transaction(repo):
            if handle == repo.current:
                raise StorageError(f"{repo.name}: {handle} is the current view")
            _forget_generation(repo, handle)
        self._remove(self.view_dir(repo.repo_id, handle).parent)

    def reconcile(self) -> None:
        """Make the disk and the state agree after a restart, before anything is served."""
        for area in ("trash", "quarantine"):
            for path in (self.data_dir / area).iterdir():
                self._remove(path)
        with self.state.lock:
            for repo_id, repo in list(self.state.repos.items()):
                try:
                    self._restore(repo)
                except (OSError, StorageError, ValueError):
                    log.exception("%s: dropping its unusable data", repo.name)
                    del self.state.repos[repo_id]
            known = {path for repo_id in self.state.repos for path in self._areas(repo_id)}
            known.add(self.data_dir / "packs" / PACK_STAGING)
            for area in ("stores", "views", "packs"):
                for path in (self.data_dir / area).iterdir():
                    if path not in known:
                        self._remove(path)
            self.state.save()

    def _restore(self, repo: RepoState) -> None:
        """Drop what an interrupted change left of `repo`. Raises when something committed is gone."""
        for handle, generation in list(repo.generations.items()):
            view = self.view_dir(repo.repo_id, handle)
            if not view.is_dir() or not all(is_whole(view, name) for name in generation.packs):
                _forget_generation(repo, handle)
        store = self.store_dir(repo.repo_id)
        lost = [name for name in repo.packs if not is_whole(store, name)]
        if lost or (repo.current and repo.current not in repo.generations):
            raise StorageError(f"lost packs {lost}, or the current view {repo.current}")
        if repo.current:
            self._write_store_refs(repo)
        views = self.data_dir / "views" / repo.repo_id
        for path in views.iterdir() if views.is_dir() else ():
            if path.name not in repo.generations:
                self._remove(path)
        self._sweep_store(repo)

    def _areas(self, repo_id: str) -> tuple[Path, Path, Path]:
        return self.store_dir(repo_id), self.data_dir / "views" / repo_id, self.data_dir / "packs" / repo_id

    @contextlib.contextmanager
    def _writing(self, repo: RepoState) -> Iterator[None]:
        """Hold the repository's lock, and leave its store with the committed packs only."""
        with self.repo_lock(repo.repo_id):
            if self.state.repos.get(repo.repo_id) is not repo:
                raise StorageError(f"{repo.name} is no longer in the replica's state")
            try:
                yield
            finally:
                self._sweep_store(repo)

    @contextlib.contextmanager
    def _transaction(self, repo: RepoState) -> Iterator[None]:
        """Change `repo` and save, or leave it as it was. Replace its Pins, never change them."""
        with self.state.lock:
            before = {name: copy.copy(value) for name, value in vars(repo).items()}
            try:
                yield
                self.state.save()
            except BaseException:
                vars(repo).update(before)
                raise

    def _tips(self, repo: RepoState) -> set[str]:
        """The oids known to be complete in the committed packs."""
        served = self.refs(repo).refs.values()
        with self.state.lock:
            return {*repo.pins, *served}

    def _admit(self, git_dir: Path, pins: set[str], wanted: Refs, repo: RepoState, current: Refs) -> dict[str, str]:
        """Refuse targets of the wrong type or not complete in `git_dir`, the view being built: it
        holds exactly what will be served, while a quarantine also sees the whole store and its own
        loose objects. Returns the peeled oids of `wanted`."""
        known = self._tips(repo)
        new = {*pins, *wanted.refs.values()} - known
        # A known oid may be a tag's, so a pin's type is always looked at.
        found = inspect(git_dir, new | pins)
        heads = {oid for name, oid in wanted.refs.items() if name.startswith("refs/heads/")}
        for oid in sorted((pins | heads) & found.keys()):
            if found[oid][0] != "commit":
                raise StorageError(f"{oid} is a {found[oid][0]}, not a commit")
        verify(git_dir, new, known, self.limits.fill_timeout_s)
        peels = {current.refs[name]: oid for name, oid in current.peeled.items()}
        peels.update({oid: target for oid, (kind, target) in found.items() if kind == "tag"})
        return {name: peels[oid] for name, oid in wanted.refs.items() if oid in peels}

    @staticmethod
    def _create_store(store: Path) -> None:
        building = store.with_name(f"{store.name}.tmp")
        if building.is_dir():
            shutil.rmtree(building)
        init_bare(building)
        sync_tree(building)
        os.replace(building, store)
        fsync_dir(store.parent)

    def _write_store_refs(self, repo: RepoState) -> None:
        refs = self.refs(repo)
        with self.state.lock:
            refs.refs.update({PIN_REFS + oid: oid for oid in repo.pins})
        atomic_write(self.store_dir(repo.repo_id) / "packed-refs", packed_refs(refs))

    def _sweep_store(self, repo: RepoState) -> None:
        store = self.store_dir(repo.repo_id)
        try:
            if store.is_dir():
                keep_packs(repo.packs, store)
        except OSError:
            log.exception("%s: leftover packs stay in the store", repo.name)

    def _remove(self, path: Path) -> None:
        """Delete a directory, if it is there: out of its place first, so it is never seen half deleted."""
        trash = self.data_dir / "trash" / uuid.uuid4().hex
        try:
            path.rename(trash)
            shutil.rmtree(trash)
        except FileNotFoundError:
            return
        except OSError:
            log.exception("cannot delete %s", path)


def _check_names(pins: set[str], refs: Refs) -> None:
    for oid in (*pins, *refs.refs.values()):
        if not OID_RE.fullmatch(oid):
            raise StorageError(f"{oid!r} is not an object id")
    for name in (*refs.refs, *([refs.head] if refs.head else [])):
        if not SERVED_REF_RE.fullmatch(name):
            raise StorageError(f"{name!r} is not a branch or tag")


def _forget_generation(repo: RepoState, handle: str) -> None:
    repo.generations.pop(handle, None)
    for oid, pin in repo.pins.items():
        if pin.generation == handle:
            repo.pins[oid] = Pin(pin.last_used)
