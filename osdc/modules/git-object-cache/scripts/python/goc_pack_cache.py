"""Packs git upload-pack asked for, kept so that an identical request costs no pack-objects run.

A pack is reused only for the same git command and the same wanted objects of the same immutable
view. Every pack is checked against its recorded SHA-256 before it is handed out.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, BinaryIO

from goc_config import PACK_STAGING
from goc_disk import DiskPressureError
from goc_git import GitError, config_env, git_env, git_version, kill_group, run_git

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from goc_config import Limits
    from goc_disk import DiskBudget
    from goc_metrics import Metrics

log = logging.getLogger("git-object-cache")

# Part of every key. Raise it whenever a build would give another pack for the same request.
PACK_CONFIG_VERSION = 1
# Upstream's own deltas are reused either way. Searching for new ones and compressing harder takes
# several times the CPU on a checkout's blobs, for packs a few percent smaller.
PACK_CONFIG = {"pack.window": "0", "pack.compression": "1"}
BUILD_RESERVE = 256 * 1024**2
HISTORY_FILTER = "--filter=tree:0"
SMALL_FILTERS = {HISTORY_FILTER, "--filter=blob:none"}
QUIET_FLAGS = {"--progress", "--quiet", "-q"}
OUTPUT_FLAGS = {"--revs", "--thin", "--stdout", "--delta-base-offset", "--include-tag", "--missing=allow-promisor"}
FILTER_RE = re.compile(r"--filter=(?:blob:none|tree:[0-9]+|blob:limit=[0-9]+[kmg]?)")
WANTS_ONLY_RE = re.compile(rb"(?>(?:[0-9a-f]{40}\n)+)--not\n\n*")


def cacheable(argv: Sequence[str], stdin: bytes) -> bool:
    """Whether the pack depends on nothing but these arguments, the wants and the view."""
    return (
        list(argv[:2]) == ["git", "pack-objects"]
        and {"--revs", "--stdout"} <= set(argv)
        and all(flag in OUTPUT_FLAGS | QUIET_FLAGS or FILTER_RE.fullmatch(flag) for flag in argv[2:])
        and WANTS_ONLY_RE.fullmatch(stdin) is not None
    )


def phase_of(argv: Sequence[str]) -> str:
    """What the arguments alone tell of the pack: commits only, or anything else."""
    return "history" if HISTORY_FILTER in argv else "other"


@dataclass(frozen=True)
class PackRequest:
    """`stdin` is an open file with the wants, `sha256` its hash. Its offset is the builder's to move."""

    repo_id: str
    name: str
    handle: str
    argv: tuple[str, ...]
    stdin: int
    sha256: str

    @property
    def output_argv(self) -> list[str]:
        return [arg for arg in self.argv if arg not in QUIET_FLAGS]

    def key(self) -> str:
        parts = [self.name, self.repo_id, self.handle, git_version(), str(PACK_CONFIG_VERSION)]
        digest = hashlib.sha256()
        for part in [*parts, self.sha256, *self.output_argv]:
            digest.update(b"%d:%b" % (len(part.encode()), part.encode()))
        return digest.hexdigest()


@dataclass(frozen=True, eq=False)
class _Entry:
    path: Path
    size: int
    sha256: str
    phase: str

    @classmethod
    def load(cls, path: Path) -> _Entry:
        doc = json.loads(path.with_suffix(".json").read_text())
        if path.stat().st_size != doc["size"]:
            raise ValueError("size differs from its record")
        return cls(path, doc["size"], doc["sha256"], doc["phase"])

    @property
    def repo_id(self) -> str:
        return self.path.parent.parent.name

    def unlink(self) -> None:
        self.path.unlink(missing_ok=True)
        self.path.with_suffix(".json").unlink(missing_ok=True)
        with contextlib.suppress(OSError):  # other packs of the view are still there
            self.path.parent.rmdir()


class _Build:
    def __init__(self, repo_id: str):
        self.repo_id = repo_id
        self.done = threading.Event()
        self.phase = "other"
        self.entry: _Entry | None = None
        self.dropped = False


class PackCache:
    def __init__(
        self,
        packs_dir: Path,
        budget: DiskBudget,
        limits: Limits,
        metrics: Metrics,
        clock: Callable[[], float] = time.time,
    ):
        self.limits = limits
        self.metrics = metrics
        self._packs_dir = packs_dir
        self._staging = packs_dir / PACK_STAGING
        self._budget = budget
        self._clock = clock
        self._lock = threading.Lock()
        self._builds: dict[str, _Build] = {}
        self._entries = self._load()  # least recently used first

    def _load(self) -> OrderedDict[str, _Entry]:
        shutil.rmtree(self._staging, ignore_errors=True)
        self._staging.mkdir(parents=True)
        found = []
        for path in {file.with_suffix(".pack") for file in self._packs_dir.glob("*/*/*")}:
            try:
                found.append((path.stat().st_mtime, path, _Entry.load(path)))
            except (OSError, ValueError, KeyError, TypeError):
                log.warning("removing incomplete pack %s", path.name, exc_info=True)
                _Entry(path, 0, "", "").unlink()
        return OrderedDict((path.stem, entry) for _, path, entry in sorted(found, key=lambda item: item[:2]))

    def open(self, request: PackRequest, git_dir: Path) -> BinaryIO | None:
        """The pack, open and verified, or None when git has to pack for itself."""
        key = request.key()
        while True:
            with self._lock:
                entry = self._entries.get(key)
                if entry is None:
                    build = self._builds.get(key)
                    leads = build is None and len(self._builds) < self.limits.max_concurrent_pack_builds
                    if leads:
                        build = self._builds[key] = _Build(request.repo_id)
                    break
            if pack := self._verified(entry):
                self.record(entry.phase, "hit")
                return pack
        if build is None:
            self.record(phase_of(request.argv), "bypass")
            return None
        if leads:
            return self._lead(request, git_dir, key, build)
        build.done.wait()
        pack = self._verified(build.entry) if build.entry else None
        self.record(build.phase, "coalesced" if pack else "bypass")
        return pack

    def record(self, phase: str, outcome: str) -> None:
        self.metrics.pack_requests.labels(phase=phase, outcome=outcome).inc()

    def _verified(self, entry: _Entry) -> BinaryIO | None:
        """The entry's pack, or None after removing an entry that is damaged or gone."""
        try:
            pack = entry.path.open("rb", buffering=0)
        except FileNotFoundError:
            self._forget(entry)
            return None
        try:
            intact = os.fstat(pack.fileno()).st_size == entry.size and _sha256(pack) == entry.sha256
        except OSError:
            log.exception("cannot read pack %s", entry.path.name)
            intact = False
        if intact:
            self._touch(entry, pack)
            return pack
        pack.close()
        if self._forget(entry):
            log.error("pack %s of %s is damaged, removed", entry.path.name, entry.repo_id)
            self.record(entry.phase, "corrupt")
        return None

    def _touch(self, entry: _Entry, pack: BinaryIO) -> None:
        now = self._clock()
        os.utime(pack.fileno(), (now, now))
        with self._lock:
            if self._entries.get(entry.path.stem) is entry:
                self._entries.move_to_end(entry.path.stem)

    def _forget(self, entry: _Entry) -> bool:
        with self._lock:
            if self._entries.get(entry.path.stem) is not entry:
                return False
            del self._entries[entry.path.stem]
            entry.unlink()
            return True

    def _lead(self, request: PackRequest, git_dir: Path, key: str, build: _Build) -> BinaryIO | None:
        work = self._staging / uuid.uuid4().hex
        pack = None
        try:
            build.phase = _phase(request, git_dir)
            with self._budget.reserve(_reserve(request, git_dir)):
                work.mkdir()
                pack = self._build(request, git_dir, key, build, work / f"{key}.pack")
        except DiskPressureError as exc:
            log.info("not keeping a pack of %s: %s", request.repo_id, exc)
        except Exception:
            log.exception("cannot build a pack of %s, git packs for itself", request.repo_id)
        finally:
            shutil.rmtree(work, ignore_errors=True)
            with self._lock:
                del self._builds[key]
            build.done.set()
            self.record(build.phase, "miss" if pack else "bypass")
        return pack

    def _build(self, request: PackRequest, git_dir: Path, key: str, build: _Build, staged: Path) -> BinaryIO | None:
        # git upload-pack ends at git_transfer_timeout_s: a late build leaves it time to pack for itself.
        started = time.monotonic()
        deadline = started + self.limits.git_transfer_timeout_s / 2
        _pack_objects(request, git_dir, staged, deadline - time.monotonic())
        # The ceiling keeps index-pack out of any repository, where a missing delta base could be found.
        run_git(
            None,
            *("-C", str(staged.parent), "index-pack", staged.name),
            timeout=max(deadline - time.monotonic(), 0),
            env={"GIT_CEILING_DIRECTORIES": str(self._staging)},
        )
        pack = staged.open("rb", buffering=0)
        size = os.fstat(pack.fileno()).st_size
        entry = _Entry(
            self._packs_dir / request.repo_id / request.handle / f"{key}.pack", size, _sha256(pack), build.phase
        )
        if not self._install(entry, staged, build):
            pack.close()
            return None
        self._touch(entry, pack)
        self.metrics.pack_build_seconds.labels(phase=build.phase).observe(time.monotonic() - started)
        return pack

    def _install(self, entry: _Entry, staged: Path, build: _Build) -> bool:
        # No fsync: a pack or record cut short by a crash fails the check at load or at its next hit.
        record = staged.with_suffix(".json")
        record.write_text(json.dumps({"size": entry.size, "sha256": entry.sha256, "phase": entry.phase}))
        with self._lock:
            if build.dropped:
                return False
            entry.path.parent.mkdir(parents=True, exist_ok=True)
            record.replace(entry.path.with_suffix(".json"))
            staged.replace(entry.path)
            self._entries[entry.path.stem] = build.entry = entry
        return True

    def evict(self, bytes_to_free: int) -> int:
        """Remove the least recently used packs until that much is freed. Open readers keep theirs."""
        freed = 0
        while freed < bytes_to_free:
            with self._lock:
                if not self._entries:
                    break
                _, entry = self._entries.popitem(last=False)
                entry.unlink()
            freed += entry.size
            self.metrics.pack_evictions.inc()
        return freed

    def drop_repo(self, repo_id: str) -> None:
        """Remove every pack of a repository, and keep none that is being built."""
        with self._lock:
            for build in self._builds.values():
                build.dropped |= build.repo_id == repo_id
            for key in [key for key, entry in self._entries.items() if entry.repo_id == repo_id]:
                self._entries.pop(key).unlink()

    def total_bytes(self) -> int:
        with self._lock:
            return sum(entry.size for entry in self._entries.values())


def _sha256(pack: BinaryIO) -> str:
    """The SHA-256 of a whole unbuffered file, whose descriptor is left at its start."""
    pack.seek(0)
    digest = hashlib.file_digest(pack, "sha256").hexdigest()
    pack.seek(0)
    return digest


def _phase(request: PackRequest, git_dir: Path) -> str:
    if (phase := phase_of(request.argv)) == "history":
        return phase
    kind = run_git(git_dir, "cat-file", "-t", os.pread(request.stdin, 40, 0).decode()).decode().strip()
    return kind if kind in ("tree", "blob") else "other"


def _reserve(request: PackRequest, git_dir: Path) -> int:
    """The disk a build may take: without a filter that leaves out blobs, as much as the whole view."""
    if SMALL_FILTERS & set(request.argv):
        return BUILD_RESERVE
    return max(BUILD_RESERVE, sum(pack.stat().st_size for pack in git_dir.glob("objects/pack/*.pack")))


def _pack_objects(request: PackRequest, git_dir: Path, output: Path, timeout: float) -> None:
    command = ["git", "--git-dir", str(git_dir), *request.output_argv[1:], "-q"]
    env = git_env(**config_env(PACK_CONFIG))
    os.lseek(request.stdin, 0, os.SEEK_SET)
    with output.open("wb") as out:
        proc = subprocess.Popen(
            command, stdin=request.stdin, stdout=out, stderr=subprocess.PIPE, env=env, start_new_session=True
        )
        try:
            _, err = proc.communicate(timeout=timeout)
        except BaseException as exc:
            kill_group(proc)
            _, err = proc.communicate()
            if isinstance(exc, subprocess.TimeoutExpired):
                raise GitError(("pack-objects",), None, err.decode(errors="replace")) from None
            raise
    if proc.returncode:
        raise GitError(("pack-objects",), proc.returncode, err.decode(errors="replace"))
