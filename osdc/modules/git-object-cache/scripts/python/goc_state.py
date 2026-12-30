"""What one replica remembers across restarts: replica-state.json and its types.

The file is the commit point of every publication: packs and views on disk that it does not
name are leftovers of an interrupted one. Take `ReplicaState.lock` around every read or change.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

    from goc_visibility import VisibilityRecord

log = logging.getLogger("git-object-cache")

STATE_VERSION = 1


def atomic_write(path: Path, data: bytes, mode: int = 0o644) -> None:
    """Replace `path` with `data`, durably: after a crash it holds the old or the new content."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    fsync_dir(path.parent)


def fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@dataclass
class Generation:
    """An immutable view of one repository, under views/<repo_id>/<handle>/."""

    handle: str
    created_at: float
    expires_at: float
    epoch: int
    main_oid: str | None
    # Every pack the view was made with: one that lost some of them cannot serve what it promised.
    packs: list[str] = field(default_factory=list)
    head: str | None = None


@dataclass
class Pin:
    """A commit kept complete. `generation` is the view last handed out for it, so that the jobs
    of one commit share a view and its packs."""

    last_used: float
    generation: str | None = None


@dataclass
class MainObservation:
    """The published refs/heads/main and when upstream last confirmed it."""

    oid: str
    observed_at: int


@dataclass
class RepoState:
    repo_id: str
    name: str
    epoch: int
    head: str | None = None
    packs: list[str] = field(default_factory=list)
    current: str | None = None
    generations: dict[str, Generation] = field(default_factory=dict)
    pins: dict[str, Pin] = field(default_factory=dict)
    main: MainObservation | None = None
    # How the last attempt to confirm main ended: fresh, transient or backoff. Empty before any.
    refresh: str = ""
    tags_verified_at: int = 0
    tags_wanted_until: float = 0.0
    cooldown_until: float = 0.0
    failures: int = 0
    negatives: dict[str, float] = field(default_factory=dict)


@dataclass
class Dependency:
    """A repository some root's verified default branch refers to, directly or through another one."""

    repo_id: str
    name: str
    last_seen: float


@dataclass
class ReplicaState:
    path: Path
    incarnation: str = ""
    repos: dict[str, RepoState] = field(default_factory=dict)
    # root repo_id -> canonical dependency name -> Dependency (`name` keeps upstream's spelling)
    registry: dict[str, dict[str, Dependency]] = field(default_factory=dict)
    # canonical name -> the highest epoch seen in this incarnation: a record behind it was rolled back
    epochs: dict[str, int] = field(default_factory=dict)
    # canonical name -> why: withdrawals upstream confirmed that the visibility record does not hold yet
    withdrawing: dict[str, str] = field(default_factory=dict)
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)

    def revoked(self, record: VisibilityRecord, name: str) -> bool:
        """Whether nothing of a repository may be served or named, by the record or by what this replica knows
        that the record does not hold yet or any more."""
        with self.lock:
            seen = record.repos.get(name)
            behind = (seen.epoch if seen else 0) < self.epochs.get(name, 0) and self.incarnation == record.incarnation
            return bool(seen and not seen.public) or name in self.withdrawing or behind

    def eligible(self, record: VisibilityRecord, repo_id: str) -> RepoState | None:
        """The repo's state when `record` lets its data be served: public, with no revocation since it was filled."""
        with self.lock:
            repo = self.repos.get(repo_id)
            seen = record.repos.get(repo.name) if repo else None
            if not repo or not repo.current or not seen or self.incarnation != record.incarnation:
                return None
            return repo if seen.epoch == repo.epoch and not self.revoked(record, repo.name) else None

    def save(self) -> None:
        with self.lock:
            doc = {
                "version": STATE_VERSION,
                "incarnation": self.incarnation,
                "repos": {repo_id: dataclasses.asdict(repo) for repo_id, repo in self.repos.items()},
                "registry": {
                    root: {name: dataclasses.asdict(dep) for name, dep in deps.items()}
                    for root, deps in self.registry.items()
                },
                "epochs": self.epochs,
                "withdrawing": self.withdrawing,
            }
            atomic_write(self.path, json.dumps(doc, separators=(",", ":")).encode())

    @classmethod
    def load(cls, path: Path) -> ReplicaState:
        """The saved state, or an empty one when there is none or it cannot be read."""
        try:
            doc = json.loads(path.read_bytes())
            if doc["version"] != STATE_VERSION:
                raise ValueError(f"version {doc['version']!r}, want {STATE_VERSION}")
            return cls(
                path=path,
                incarnation=doc["incarnation"],
                repos={repo_id: _repo_from(raw) for repo_id, raw in doc["repos"].items()},
                registry={
                    root: {name: Dependency(**dep) for name, dep in deps.items()}
                    for root, deps in doc["registry"].items()
                },
                epochs=doc["epochs"],
                withdrawing=doc["withdrawing"],
            )
        except FileNotFoundError:
            return cls(path=path)
        except (AttributeError, KeyError, TypeError, ValueError):
            log.exception("%s is unusable: starting empty", path)
            return cls(path=path)


def _repo_from(raw: dict) -> RepoState:
    raw = dict(raw)
    raw["generations"] = {handle: Generation(**gen) for handle, gen in raw["generations"].items()}
    raw["pins"] = {oid: Pin(**pin) for oid, pin in raw["pins"].items()}
    raw["main"] = MainObservation(**raw["main"]) if raw["main"] else None
    return RepoState(**raw)
