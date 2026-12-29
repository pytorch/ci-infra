"""The cluster-wide record of which repositories are public, and of the newest main seen of each.

Every replica reads it before it serves or publishes anything, and changes it only by
compare-and-swap. A withdrawal raises the repository's epoch, so data kept under an older epoch
stays unusable on every replica. Entries are never removed: a forgotten withdrawal would let old
data back in.
"""

from __future__ import annotations

import dataclasses
import fcntl
import json
import logging
import threading
import time
import uuid
from abc import ABC, abstractmethod
from concurrent.futures import Future
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from goc_config import OID_RE
from goc_kube import KubeClient, KubeConflict
from goc_state import atomic_write

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from pathlib import Path

    from goc_metrics import Metrics

    Clock = Callable[[], float]
    Change = Callable[["RepoRecord | None"], "RepoRecord | None"]

log = logging.getLogger("git-object-cache")

RECORD_VERSION = 1
RECORD_KEY = "visibility.json"
# Each lost race means another writer got through, so this is far past what the replicas can cause.
CAS_ATTEMPTS = 30
CAS_BACKOFF_S = 0.01
REASON_LIMIT = 200


class VisibilityUnavailableError(RuntimeError):
    """The record cannot be read, trusted or changed: nothing is known to be public."""


class WithdrawnError(RuntimeError):
    """The repository was withdrawn, or may have been, since the caller looked."""


@dataclass(frozen=True)
class LatestMain:
    """The newest main a replica saw upstream. `seq` orders observations; clocks never do."""

    oid: str
    observed_at: int
    seq: int
    observed_by: str


@dataclass(frozen=True)
class RepoRecord:
    """`updated_at`, `updated_by` and `reason` are of the last change of `public`."""

    name: str
    public: bool
    epoch: int
    latest_main: LatestMain | None
    updated_at: int
    updated_by: str
    reason: str

    @property
    def main_seq(self) -> int:
        return self.latest_main.seq if self.latest_main else 0


@dataclass(frozen=True)
class VisibilityRecord:
    """`incarnation` changes when the record is recreated, which forgets every epoch."""

    incarnation: str
    repos: Mapping[str, RepoRecord] = field(default_factory=dict)


def _encode(record: VisibilityRecord) -> str:
    repos = {}
    for name, repo in record.repos.items():
        repos[name] = dataclasses.asdict(repo)
        del repos[name]["name"]
    # What follows the uuid is the ConfigMap's uid, which only the API server gives.
    doc = {"version": RECORD_VERSION, "incarnationId": record.incarnation.partition("/")[0], "repos": repos}
    return json.dumps(doc, separators=(",", ":"))


def _decode(text: str | bytes, uid: str = "") -> VisibilityRecord:
    doc = json.loads(text)
    if doc["version"] != RECORD_VERSION:
        raise ValueError(f"version {doc['version']!r}, want {RECORD_VERSION}")
    incarnation = str(uuid.UUID(doc["incarnationId"]))
    return VisibilityRecord(
        incarnation=f"{incarnation}/{uid}" if uid else incarnation,
        repos={name: _decode_repo(name, raw) for name, raw in doc["repos"].items()},
    )


def _decode_repo(name: str, raw: dict) -> RepoRecord:
    main = raw["latest_main"]
    repo = RepoRecord(**{**raw, "name": name, "latest_main": None if main is None else LatestMain(**main)})
    numbers = [repo.epoch, repo.updated_at, *([main["seq"], main["observed_at"]] if main else [])]
    if (
        not isinstance(repo.public, bool)
        or not all(type(number) is int and number >= 0 for number in numbers)
        or (main and not OID_RE.fullmatch(main["oid"]))
    ):
        raise ValueError(f"malformed entry of {name}")
    return repo


def _went_back(old: VisibilityRecord | None, new: VisibilityRecord) -> str | None:
    """The repository of which `new` forgot something `old` knew."""
    if old is None or old.incarnation != new.incarnation:
        return None
    for name, before in old.repos.items():
        now = new.repos.get(name)
        if now is None or (now.epoch, now.public, now.main_seq) < (before.epoch, before.public, before.main_seq):
            return name
    return None


@contextmanager
def _or_unavailable(what: str) -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        raise VisibilityUnavailableError(f"cannot {what} the visibility record: {type(exc).__name__}: {exc}") from exc


class VisibilityStore(ABC):
    def __init__(self, replica: str, clock: Clock, hold_s: int, metrics: Metrics | None):
        self._replica = replica
        self._clock = clock
        self._hold_s = hold_s
        self._metrics = metrics
        self._lock = threading.Lock()
        self._newest: VisibilityRecord | None = None
        self._queued: Future[VisibilityRecord] | None = None
        self._reading = threading.Lock()
        self._changing = threading.Lock()

    @abstractmethod
    def _read(self) -> tuple[VisibilityRecord | None, object]:
        """The record as it is now (None: never initialised), and what _write compares with."""

    @abstractmethod
    def _write(self, record: VisibilityRecord, version: object) -> bool:
        """Replace the record read with `version`. False: it changed since."""

    def read_authoritative(self) -> VisibilityRecord:
        """The record, from a read that started after this call. Concurrent callers share reads."""
        with self._lock:
            flight = self._queued
            leading = flight is None
            if leading:
                flight = self._queued = Future()
        try:
            if leading:
                with self._reading:
                    # Whoever arrives from here on queues behind this read.
                    with self._lock:
                        self._queued = None
                    self._fly(flight)
            record = flight.result()
        except VisibilityUnavailableError:
            self._count_check("unverifiable")
            raise
        self._count_check("ok")
        return record

    def _fly(self, flight: Future[VisibilityRecord]) -> None:
        try:
            with self._metrics.visibility_read_seconds.time() if self._metrics else nullcontext():
                record, _ = self._load()
        except BaseException as exc:
            # Handed to every waiter, the caller included.
            flight.set_exception(exc)
        else:
            flight.set_result(record)

    def _count_check(self, outcome: str) -> None:
        if self._metrics:
            self._metrics.visibility_checks.labels(outcome).inc()

    def _load(self) -> tuple[VisibilityRecord, object]:
        # Taken before the read starts: another thread's later read may rightly know more than this one.
        with self._lock:
            known = self._newest
        for _ in range(CAS_ATTEMPTS):
            with _or_unavailable("read"):
                record, version = self._read()
            if record is not None:
                break
            with _or_unavailable("initialise"):
                self._write(VisibilityRecord(str(uuid.uuid4())), version)
        else:
            raise VisibilityUnavailableError("the visibility record stays empty")
        lost = _went_back(known, record)
        if lost is not None:
            raise VisibilityUnavailableError(f"the visibility record went back in time for {lost}")
        with self._lock:
            if _went_back(self._newest, record) is None:
                self._newest = record
        return record, version

    def _change(self, name: str, change: Change) -> tuple[RepoRecord | None, bool]:
        """The repository's entry after `change`, and whether that wrote anything."""
        with self._changing:
            for attempt in range(CAS_ATTEMPTS):
                record, version = self._load()
                old = record.repos.get(name)
                new = change(old)
                if new is old:
                    return old, False
                with _or_unavailable("change"):
                    if self._write(replace(record, repos={**record.repos, name: new}), version):
                        return new, True
                time.sleep(CAS_BACKOFF_S * attempt)
        raise VisibilityUnavailableError(f"the visibility record of {name} kept changing")

    def admit(self, name: str, before: RepoRecord | None) -> RepoRecord:
        """Record that an anonymous request succeeded. `before` is the entry read before that
        request started. Raises WithdrawnError when the request does not prove the repository public."""

        def change(old: RepoRecord | None) -> RepoRecord:
            now = int(self._clock())
            if old is None:
                if before is not None:
                    raise WithdrawnError(f"{name}: the visibility record was recreated since the request started")
                return RepoRecord(name, True, 0, None, now, self._replica, "anonymous access")
            if old.public and old.epoch == (before.epoch if before else 0):
                return old
            if not old.public and before == old and now - old.updated_at >= self._hold_s:
                return RepoRecord(name, True, old.epoch, None, now, self._replica, "anonymous access again")
            raise WithdrawnError(f"{name} was withdrawn at epoch {old.epoch}: {old.reason}")

        return self._change(name, change)[0]

    def withdraw(self, name: str, reason: str) -> RepoRecord | None:
        """Record that upstream no longer serves the repository to anonymous clients."""

        def change(old: RepoRecord | None) -> RepoRecord | None:
            if old is None or not old.public:
                return old
            now = int(self._clock())
            return RepoRecord(name, False, old.epoch + 1, None, now, self._replica, reason[:REASON_LIMIT])

        entry, written = self._change(name, change)
        if written:
            log.warning("%s withdrawn at epoch %d: %s", name, entry.epoch, entry.reason)
            if self._metrics:
                self._metrics.withdrawals.inc()
        return entry

    def observe_main(self, name: str, oid: str, observed_at: int, after_seq: int) -> bool:
        """Record the main an upstream probe returned. `after_seq` is the entry's sequence read
        before the probe started. False: the probe overlapped another one, so its answer may be the
        older of the two; probe again."""

        def change(old: RepoRecord | None) -> RepoRecord | None:
            if old is None or not old.public or old.main_seq != after_seq:
                return old
            if old.latest_main and old.latest_main.oid == oid:
                return old
            return replace(old, latest_main=LatestMain(oid, observed_at, after_seq + 1, self._replica))

        entry, _ = self._change(name, change)
        return entry is not None and entry.latest_main is not None and entry.latest_main.oid == oid


class FileVisibilityStore(VisibilityStore):
    """The record in a file that replicas on one machine share."""

    def __init__(
        self, path: Path, replica: str, clock: Clock = time.time, hold_s: int = 300, *, metrics: Metrics | None = None
    ):
        super().__init__(replica, clock, hold_s, metrics)
        self._path = path

    def _read(self) -> tuple[VisibilityRecord | None, bytes | None]:
        data = self._content()
        return (None if data is None else _decode(data)), data

    def _write(self, record: VisibilityRecord, version: object) -> bool:
        with self._path.with_name(f"{self._path.name}.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if self._content() != version:
                return False
            atomic_write(self._path, _encode(record).encode())
            return True

    def _content(self) -> bytes | None:
        try:
            return self._path.read_bytes()
        except FileNotFoundError:
            return None


class KubeVisibilityStore(VisibilityStore):
    """The record in a ConfigMap, which must exist: creating it here would hide that it was deleted."""

    def __init__(
        self,
        kube: KubeClient,
        namespace: str,
        name: str,
        replica: str,
        clock: Clock = time.time,
        hold_s: int = 300,
        *,
        metrics: Metrics | None = None,
    ):
        super().__init__(replica, clock, hold_s, metrics)
        self._kube = kube
        self._url = f"/api/v1/namespaces/{namespace}/configmaps/{name}"

    def _read(self) -> tuple[VisibilityRecord | None, dict]:
        configmap = self._kube.request("GET", self._url)
        text = (configmap.get("data") or {}).get(RECORD_KEY)
        return (None if text is None else _decode(text, configmap["metadata"]["uid"])), configmap

    def _write(self, record: VisibilityRecord, version: dict) -> bool:
        # `version` is the whole object read, so the API checks its resourceVersion and keeps its labels.
        data = {**(version.get("data") or {}), RECORD_KEY: _encode(record)}
        try:
            self._kube.request("PUT", self._url, {**version, "data": data})
        except KubeConflict:
            log.debug("another writer changed the visibility record first")
            return False
        return True


class VisibilityPoller:
    """Reads the record on a thread, so that a withdrawal ends transfers already running."""

    def __init__(
        self,
        store: VisibilityStore,
        interval_s: float,
        on_record: Callable[[VisibilityRecord], None],
        on_unavailable: Callable[[], None],
        clock: Clock = time.monotonic,
    ):
        self._store = store
        self._interval_s = interval_s
        self._on_record = on_record
        self._on_unavailable = on_unavailable
        self._clock = clock
        self._last_success = clock()
        self._succeeded = False
        self._stopping = threading.Event()
        self._thread = threading.Thread(target=self._run, name="visibility-poller", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stopping.set()
        self._thread.join()

    def healthy(self) -> bool:
        return self._succeeded and not self._stale()

    def poll_once(self) -> None:
        try:
            self._on_record(self._store.read_authoritative())
        except Exception:
            log.exception("visibility poll failed")
            if self._stale():
                self._on_unavailable()
            return
        self._last_success = self._clock()
        self._succeeded = True

    def _stale(self) -> bool:
        return self._clock() - self._last_success > 2 * self._interval_s

    def _run(self) -> None:
        while not self._stopping.is_set():
            try:
                self.poll_once()
            except Exception:
                log.exception("ending transfers without a visibility record failed")
            self._stopping.wait(self._interval_s)
