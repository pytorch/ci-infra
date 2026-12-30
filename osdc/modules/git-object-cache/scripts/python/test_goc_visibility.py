"""Tests of goc_visibility."""

import copy
import json
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor

import goc_visibility
import pytest
from goc_fixtures_store import FileVisibilityStore
from goc_kube import KubeConflict, KubeError, KubeNotFound
from goc_metrics import Metrics
from goc_visibility import (
    KubeVisibilityStore,
    LatestMain,
    VisibilityPoller,
    VisibilityRecord,
    VisibilityUnavailableError,
    WithdrawnError,
)

NAME = "pytorch/pytorch"
M1, M2, M3 = "1" * 40, "2" * 40, "3" * 40
URL = "/api/v1/namespaces/git-object-cache/configmaps/visibility"
HOLD_S = 300


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class FakeKube:
    """One ConfigMap behind the API's resourceVersion and uid rules."""

    def __init__(self):
        self.lock = threading.Lock()
        self.versions = 0
        self.creations = 0
        self.failure = None
        self.create()

    def create(self, data=None):
        self.versions += 1
        self.creations += 1
        metadata = {"uid": f"uid-{self.creations}", "resourceVersion": str(self.versions), "labels": {"a": "b"}}
        self.object = {"kind": "ConfigMap", "metadata": metadata, **({"data": data} if data else {})}

    def request(self, method, path, body=None):
        assert path == URL
        with self.lock:
            if self.failure:
                raise self.failure
            if self.object is None:
                raise KubeNotFound("gone", 404)
            if method == "PUT":
                for key in ("uid", "resourceVersion"):
                    if body["metadata"][key] != self.object["metadata"][key]:
                        raise KubeConflict("changed", 409)
                self.versions += 1
                self.object = copy.deepcopy(body)
                self.object["metadata"]["resourceVersion"] = str(self.versions)
            return copy.deepcopy(self.object)

    @property
    def text(self):
        return self.object["data"]["visibility.json"]

    @text.setter
    def text(self, text):
        self.versions += 1
        self.object["metadata"]["resourceVersion"] = str(self.versions)
        self.object["data"] = {**self.object.get("data", {}), "visibility.json": text}


class FileBackend:
    def __init__(self, tmp_path):
        self.path = tmp_path / "visibility.json"

    def store(self, replica="git-a", clock=None, **kwargs):
        return FileVisibilityStore(self.path, replica, clock or Clock(), HOLD_S, **kwargs)

    text = property(lambda self: self.path.read_text(), lambda self, text: self.path.write_text(text))


class KubeBackend:
    def __init__(self, tmp_path):
        self.kube = FakeKube()

    def store(self, replica="git-a", clock=None, **kwargs):
        return KubeVisibilityStore(
            self.kube, "git-object-cache", "visibility", replica, clock or Clock(), HOLD_S, **kwargs
        )

    text = property(lambda self: self.kube.text, lambda self, text: setattr(self.kube, "text", text))


@pytest.fixture(params=[FileBackend, KubeBackend], ids=["file", "kube"])
def backend(request, tmp_path):
    return request.param(tmp_path)


@pytest.fixture
def kube(tmp_path):
    return KubeBackend(tmp_path)


def entry(store, name=NAME):
    return store.read_authoritative().repos.get(name)


# initialisation, reading and what makes the record unusable


def test_an_empty_record_is_initialised_once(backend):
    first = backend.store("git-a").read_authoritative()
    assert first.incarnation
    assert dict(first.repos) == {}
    assert backend.store("git-b").read_authoritative() == first
    assert json.loads(backend.text)["version"] == 1


def test_replicas_that_initialise_together_agree(backend):
    stores = [backend.store(f"git-{i}") for i in range(8)]
    with ThreadPoolExecutor(8) as pool:
        records = list(pool.map(lambda store: store.read_authoritative(), stores))
    assert len({record.incarnation for record in records}) == 1


def test_everything_written_is_read_back(backend):
    store = backend.store()
    store.admit(NAME, None)
    store.admit("a/b", None)
    store.observe_main(NAME, M1, 77, 0)
    store.withdraw("a/b", "HTTP 404")
    record = backend.store("git-b").read_authoritative()
    assert record == store.read_authoritative()
    assert record.repos[NAME].latest_main == LatestMain(M1, 77, 1, "git-a")
    assert (record.repos["a/b"].public, record.repos["a/b"].epoch) == (False, 1)


def edit(backend, change):
    doc = json.loads(backend.text)
    change(doc)
    backend.text = json.dumps(doc)


@pytest.mark.parametrize("text", ["", "{", "[]", "null", "{}", '{"version":1}'])
def test_garbage_is_unavailable_and_left_alone(backend, text):
    store = backend.store()
    store.admit(NAME, None)
    backend.text = text
    for call in (
        store.read_authoritative,
        backend.store("git-b").read_authoritative,
        lambda: store.admit("a/b", None),
        lambda: store.withdraw(NAME, "x"),
        lambda: store.observe_main(NAME, M1, 1, 0),
    ):
        with pytest.raises(VisibilityUnavailableError):
            call()
    assert backend.text == text


@pytest.mark.parametrize(
    "change",
    [
        lambda doc: doc.update(version=2),
        lambda doc: doc.update(incarnationId="nope"),
        lambda doc: doc.update(repos=[]),
        lambda doc: doc["repos"][NAME].update(public="yes"),
        lambda doc: doc["repos"][NAME].update(epoch="0"),
        lambda doc: doc["repos"][NAME].update(epoch=-1),
        lambda doc: doc["repos"][NAME].update(epoch=True),
        lambda doc: doc["repos"][NAME].update(updated_at=None),
        lambda doc: doc["repos"][NAME].pop("reason"),
        lambda doc: doc["repos"][NAME].update(extra=1),
        lambda doc: doc["repos"][NAME]["latest_main"].update(oid="main"),
        lambda doc: doc["repos"][NAME]["latest_main"].update(seq=1.5),
        lambda doc: doc["repos"][NAME]["latest_main"].update(observed_at="1"),
    ],
)
def test_a_malformed_entry_is_unavailable(backend, change):
    store = backend.store()
    store.admit(NAME, None)
    store.observe_main(NAME, M1, 1, 0)
    edit(backend, change)
    with pytest.raises(VisibilityUnavailableError, match="cannot read the visibility record"):
        backend.store("git-b").read_authoritative()


def withdrawn_and_back(store, clock):
    store.withdraw(NAME, "HTTP 404")
    before = entry(store)
    clock.now += HOLD_S
    store.admit(NAME, before)


@pytest.mark.parametrize("back_to", ["first epoch", "still withdrawn", "older main", "nothing"])
def test_a_record_that_went_back_in_time_is_unavailable(backend, back_to):
    clock = Clock()
    store = backend.store(clock=clock)
    store.read_authoritative()
    old = {"nothing": backend.text}
    store.admit(NAME, None)
    old["first epoch"] = backend.text
    store.withdraw(NAME, "HTTP 404")
    old["still withdrawn"] = backend.text
    before = entry(store)
    clock.now += HOLD_S
    store.admit(NAME, before)
    store.observe_main(NAME, M1, 1, 0)
    old["older main"] = backend.text
    store.observe_main(NAME, M2, 1, 1)
    newest = backend.text
    known = store.read_authoritative()

    backend.text = old[back_to]
    with pytest.raises(VisibilityUnavailableError, match=f"went back in time for {NAME}"):
        store.read_authoritative()
    with pytest.raises(VisibilityUnavailableError):
        store.admit("a/b", None)
    backend.text = newest
    assert store.read_authoritative() == known


def test_a_slow_older_read_is_not_taken_for_a_regression(backend):
    store = backend.store()
    store.admit(NAME, None)
    slow = Gate(store)
    with ThreadPoolExecutor(1) as pool:
        reading = pool.submit(store.read_authoritative)
        slow.wait_held(1)
        # Reads of its own, which end before the slow one.
        store.withdraw(NAME, "HTTP 404")
        store.withdraw(NAME, "again")
        slow.release()
        assert reading.result(20).repos[NAME].epoch == 0
    # What the later read knew is not forgotten for it.
    assert store._newest.repos[NAME].epoch == 1
    assert entry(store).epoch == 1


# the ConfigMap itself


def test_a_missing_configmap_is_unavailable_and_not_created(kube):
    store = kube.store()
    store.admit(NAME, None)
    kube.kube.object = None
    with pytest.raises(VisibilityUnavailableError, match="KubeNotFound"):
        store.read_authoritative()
    with pytest.raises(VisibilityUnavailableError):
        store.admit(NAME, None)
    assert kube.kube.object is None


@pytest.mark.parametrize("failure", [KubeError("timed out"), KubeError("forbidden", 403)])
def test_an_api_failure_is_unavailable(kube, failure):
    store = kube.store()
    store.admit(NAME, None)
    kube.kube.failure = failure
    with pytest.raises(VisibilityUnavailableError):
        store.read_authoritative()
    with pytest.raises(VisibilityUnavailableError):
        store.withdraw(NAME, "x")
    kube.kube.failure = None
    assert entry(store).public


def test_a_write_the_api_fails_is_unavailable(kube, monkeypatch):
    store = kube.store()
    store.admit(NAME, None)
    request = kube.kube.request

    def refuse_writes(method, path, body=None):
        if method == "PUT":
            raise KubeError("forbidden", 403)
        return request(method, path, body)

    monkeypatch.setattr(kube.kube, "request", refuse_writes)
    with pytest.raises(VisibilityUnavailableError, match="cannot change the visibility record"):
        store.withdraw(NAME, "x")


def test_a_recreated_configmap_is_another_incarnation(kube):
    store = kube.store()
    before = store.admit(NAME, None)
    old = store.read_authoritative()
    text = kube.text
    kube.kube.create()
    fresh = store.read_authoritative()
    assert fresh.incarnation != old.incarnation
    assert dict(fresh.repos) == {}
    # Even with the old content restored into it, the uid tells it apart.
    kube.kube.create({"visibility.json": text})
    restored = store.read_authoritative()
    assert restored.repos == old.repos
    assert restored.incarnation not in {old.incarnation, fresh.incarnation}
    kube.kube.create()
    with pytest.raises(WithdrawnError, match="recreated"):
        store.admit(NAME, before)
    assert store.admit(NAME, None).epoch == 0


def test_a_configmap_recreated_between_read_and_write_is_a_lost_race(kube):
    store = kube.store()
    store.admit(NAME, None)
    record, version = store._load()
    kube.kube.create()
    assert store._write(record, version) is False
    assert "data" not in kube.kube.object


def test_a_write_keeps_the_rest_of_the_configmap(kube):
    kube.kube.object["data"] = {"other": "kept"}
    kube.store().admit(NAME, None)
    assert kube.kube.object["data"]["other"] == "kept"
    assert kube.kube.object["metadata"]["labels"] == {"a": "b"}
    assert "uid-1" not in kube.text


# admission and withdrawal


def test_admit_creates_a_public_entry_and_then_writes_nothing(backend):
    clock = Clock()
    store = backend.store(clock=clock)
    created = store.admit(NAME, None)
    assert (created.public, created.epoch, created.updated_at, created.updated_by) == (True, 0, 1_000_000, "git-a")
    text = backend.text
    clock.now += 1000
    # A peer whose request started before the entry existed, and one that saw it.
    assert backend.store("git-b", clock).admit(NAME, None) == created
    assert store.admit(NAME, created) == created
    assert backend.text == text


def test_withdraw_raises_the_epoch_once(backend):
    store = backend.store()
    store.admit(NAME, None)
    store.observe_main(NAME, M1, 1, 0)
    gone = store.withdraw(NAME, "HTTP 404 " + "x" * 1000)
    assert (gone.public, gone.epoch, gone.latest_main, len(gone.reason)) == (False, 1, None, 200)
    again = backend.store("git-b").withdraw(NAME, "HTTP 451")
    assert (again.public, again.epoch, again.reason) == (False, 1, "HTTP 451")
    assert entry(store) == again


def test_a_withdrawal_beats_the_late_first_fill_of_a_peer(backend):
    a, b = backend.store("git-a"), backend.store("git-b")
    before = entry(a)
    gone = b.withdraw(NAME, "HTTP 404")
    assert (before, gone.public, gone.epoch) == (None, False, 1)
    with pytest.raises(WithdrawnError, match="withdrawn at epoch 1"):
        a.admit(NAME, before)
    assert entry(a) == gone


@pytest.mark.parametrize("ahead", [-20, 0, 20])
def test_a_repeated_withdrawal_beats_an_older_success_and_starts_the_hold_again(backend, ahead):
    clock = Clock()
    a, b = backend.store("git-a", clock), backend.store("git-b", Clock(clock.now + HOLD_S + ahead))
    a.admit(NAME, None)
    a.withdraw(NAME, "HTTP 404")
    clock.now += HOLD_S
    before = entry(a)
    again = b.withdraw(NAME, "HTTP 404")
    assert (again.epoch, again.updated_at) == (1, clock.now + ahead)
    with pytest.raises(WithdrawnError):
        a.admit(NAME, before)
    clock.now += ahead + HOLD_S - 1
    with pytest.raises(WithdrawnError):
        a.admit(NAME, again)
    clock.now += 1
    assert a.admit(NAME, again).public


def test_withdrawals_in_the_same_second_differ(backend):
    store = backend.store()
    first, second = store.withdraw(NAME, "HTTP 404"), store.withdraw(NAME, "HTTP 404")
    assert (second.epoch, second.updated_at) == (first.epoch, first.updated_at + 1)


def test_a_late_fill_never_undoes_a_withdrawal(backend):
    clock = Clock()
    a, b = backend.store("git-a", clock), backend.store("git-b", clock)
    before = a.admit(NAME, None)
    b.withdraw(NAME, "HTTP 404")
    text = backend.text
    for elapsed in (0, HOLD_S, 100 * HOLD_S):
        clock.now += elapsed
        for seen in (before, None):
            with pytest.raises(WithdrawnError, match="withdrawn at epoch 1: HTTP 404"):
                a.admit(NAME, seen)
    assert backend.text == text


def test_a_repo_that_is_public_again_is_readmitted_after_the_hold(backend):
    clock = Clock()
    a, b = backend.store("git-a", clock), backend.store("git-b", clock)
    original = a.admit(NAME, None)
    gone = b.withdraw(NAME, "HTTP 404")
    clock.now += HOLD_S - 1
    with pytest.raises(WithdrawnError):
        a.admit(NAME, gone)
    clock.now += 1
    back = a.admit(NAME, gone)
    assert (back.public, back.epoch, back.latest_main, back.updated_at) == (True, 1, None, clock.now)
    # The peer probed the same withdrawn entry; a request older than the withdrawal still proves nothing.
    assert b.admit(NAME, gone) == back
    for seen in (original, None):
        with pytest.raises(WithdrawnError):
            b.admit(NAME, seen)


def test_a_withdrawal_seen_before_another_one_does_not_readmit(backend):
    clock = Clock()
    store = backend.store(clock=clock)
    store.admit(NAME, None)
    first = store.withdraw(NAME, "HTTP 404")
    clock.now += HOLD_S
    store.admit(NAME, first)
    second = store.withdraw(NAME, "HTTP 404")
    assert second.epoch == 2
    clock.now += HOLD_S
    with pytest.raises(WithdrawnError, match="epoch 2"):
        store.admit(NAME, first)
    assert store.admit(NAME, second).epoch == 2


def test_no_entry_is_ever_removed_and_epochs_only_grow(backend):
    clock = Clock()
    store = backend.store(clock=clock)
    store.admit("a/b", None)
    store.admit(NAME, None)
    epochs = []
    for _ in range(4):
        withdrawn_and_back(store, clock)
        epochs.append(entry(store).epoch)
        assert set(store.read_authoritative().repos) == {NAME, "a/b"}
    assert epochs == [1, 2, 3, 4]


def test_the_record_stays_small(backend):
    store = backend.store()
    store.admit("a/b", None)
    store.observe_main("a/b", M1, 1_798_575_660, 0)
    empty = len(backend.store().read_authoritative().incarnation)
    assert len(backend.text) < 350 + empty


# observations of main


def test_observe_main_needs_a_public_entry(backend):
    store = backend.store()
    assert store.observe_main(NAME, M1, 1, 0) is False
    store.admit(NAME, None)
    store.withdraw(NAME, "HTTP 404")
    assert store.observe_main(NAME, M1, 1, 0) is False
    assert entry(store).latest_main is None


def test_observing_the_same_main_writes_nothing(backend):
    store = backend.store()
    store.admit(NAME, None)
    assert store.observe_main(NAME, M1, 1, 0)
    text = backend.text
    assert store.observe_main(NAME, M1, 50, 1)
    assert backend.store("git-b").observe_main(NAME, M1, 50, 0)
    assert backend.text == text


@pytest.mark.parametrize("offsets", [(20, -20), (-20, 20), (0, 0)])
@pytest.mark.parametrize("stale_first", [True, False])
def test_overlapping_probes_are_ordered_by_sequence_not_by_clocks(backend, offsets, stale_first):
    now = 1_000_000
    clocks = [Clock(now + offset) for offset in offsets]
    old, new = (backend.store(f"git-{i}", clock) for i, clock in enumerate(clocks))
    old.admit(NAME, None)
    # Both probes start from sequence 0. `old` was answered before main moved, `new` after.
    results = {}
    for store, clock, oid in [(old, clocks[0], M1), (new, clocks[1], M2)][:: 1 if stale_first else -1]:
        results[store] = store.observe_main(NAME, oid, int(clock()), 0)
    first, second = (old, new) if stale_first else (new, old)
    assert results == {first: True, second: False}
    # The loser probes again from what is recorded, and upstream now says M2 to everyone.
    seq = entry(second).main_seq
    assert second.observe_main(NAME, M2, int(clocks[0]()), seq)
    latest = entry(first).latest_main
    assert (latest.oid, latest.seq) == (M2, 2 if stale_first else 1)


def test_a_delayed_probe_cannot_bring_an_old_main_back(backend):
    a, b = backend.store("git-a"), backend.store("git-b")
    a.admit(NAME, None)
    a.observe_main(NAME, M1, 1, 0)
    b.observe_main(NAME, M2, 2, 1)
    assert a.observe_main(NAME, M1, 9_999_999, 1) is False
    assert b.observe_main(NAME, M3, 1, 2)
    assert entry(a).latest_main == LatestMain(M3, 1, 3, "git-b")


def test_a_main_that_is_gone_is_an_observation_like_any_other(backend):
    a, b = backend.store("git-a"), backend.store("git-b")
    a.admit(NAME, None)
    text = backend.text
    assert a.observe_main(NAME, None, 1, 0)
    assert backend.text == text
    assert a.observe_main(NAME, M1, 1, 0)
    assert b.observe_main(NAME, None, 2, 1)
    assert a.observe_main(NAME, M1, 3, 1) is False
    assert entry(a).latest_main == LatestMain(None, 2, 2, "git-b")
    assert (entry(a).main_oid, entry(a).main_seq) == (None, 2)
    assert a.observe_main(NAME, M1, 3, 2)
    assert entry(b).latest_main == LatestMain(M1, 3, 3, "git-a")


# contention


def everywhere(stores, threads, work):
    """Run work(store, i) on several threads of every store, all starting together."""
    barrier = threading.Barrier(len(stores) * threads, timeout=20)

    def run(job):
        barrier.wait()
        return work(*job)

    jobs = [(store, i * threads + j) for i, store in enumerate(stores) for j in range(threads)]
    with ThreadPoolExecutor(len(jobs)) as pool:
        return list(pool.map(run, jobs))


def make_first_reads_collide(store, barrier, lost):
    """Let every store read the same version before any writes, and note the writes that lost."""
    read, write = store._read, store._write
    first = [True]

    def colliding_read():
        seen = read()
        if first:
            first.clear()
            barrier.wait()
        return seen

    def noting_write(record, version):
        won = write(record, version)
        lost.append(not won)
        return won

    store._read, store._write = colliding_read, noting_write


def test_no_write_is_lost_under_contention(backend):
    stores = [backend.store(f"git-{i}") for i in range(4)]
    stores[0].read_authoritative()
    collide = threading.Barrier(4, timeout=20)
    lost = []
    for store in stores:
        make_first_reads_collide(store, collide, lost)

    def admit_some(store, i):
        for j in range(4):
            store.admit(f"owner{i}/repo{j}", None)
            assert store.observe_main(f"owner{i}/repo{j}", M1, 1, 0)

    everywhere(stores, 3, admit_some)
    repos = stores[0].read_authoritative().repos
    assert set(repos) == {f"owner{i}/repo{j}" for i in range(12) for j in range(4)}
    assert all(repo.latest_main.oid == M1 for repo in repos.values())
    assert sum(lost) >= 3


def test_one_withdrawal_and_one_main_win_under_contention(backend):
    metrics = Metrics()
    stores = [backend.store(f"git-{i}", metrics=metrics) for i in range(4)]
    stores[0].admit(NAME, None)
    won = everywhere(stores, 3, lambda store, i: store.observe_main(NAME, f"{i:040x}", 1, 0))
    assert won.count(True) == 1
    assert entry(stores[0]).latest_main.oid == f"{won.index(True):040x}"
    gone = everywhere(stores, 3, lambda store, i: store.withdraw(NAME, "HTTP 404"))
    assert {repo.epoch for repo in gone} == {1}
    assert "git_object_cache_withdrawals_total 1.0" in metrics.render().decode()


def test_a_race_that_is_never_won_is_unavailable(backend, monkeypatch):
    monkeypatch.setattr(goc_visibility, "CAS_BACKOFF_S", 0)
    store = backend.store()
    monkeypatch.setattr(store, "_write", lambda record, version: False)
    with pytest.raises(VisibilityUnavailableError, match="stays empty"):
        store.read_authoritative()
    backend.store("git-b").read_authoritative()
    with pytest.raises(VisibilityUnavailableError, match="kept changing"):
        store.admit(NAME, None)


# shared reads


class Gate:
    """Holds the first read of a store after it saw the backend, and counts all its reads."""

    def __init__(self, store):
        self._read = store._read
        self._held = threading.Semaphore(0)
        self._open = threading.Event()
        self._lock = threading.Lock()
        self.reads = 0
        store._read = self

    def __call__(self):
        with self._lock:
            self.reads += 1
            first = self.reads == 1
        seen = self._read()
        if first:
            self._held.release()
            assert self._open.wait(20)
        return seen

    def wait_held(self, count):
        for _ in range(count):
            assert self._held.acquire(timeout=20)

    def release(self):
        self._open.set()


@pytest.fixture
def waiting(monkeypatch):
    """Released once per caller that waits for a read another caller leads."""
    waiting = threading.Semaphore(0)

    class Flight(Future):
        def result(self, timeout=None):
            if not self.done():
                waiting.release()
            return super().result(timeout)

    monkeypatch.setattr(goc_visibility, "Future", Flight)
    return waiting


def test_a_caller_never_gets_a_read_that_started_before_it_called(backend, waiting):
    store = backend.store("git-a")
    store.admit(NAME, None)
    gate = Gate(store)
    with ThreadPoolExecutor(9) as pool:
        early = pool.submit(store.read_authoritative)
        gate.wait_held(1)
        backend.store("git-b").withdraw(NAME, "HTTP 404")
        late = [pool.submit(store.read_authoritative) for _ in range(8)]
        for _ in range(7):
            assert waiting.acquire(timeout=20)
        gate.release()
        assert early.result(20).repos[NAME].public is True
        assert {future.result(20).repos[NAME].epoch for future in late} == {1}
    # The eight late callers shared one read.
    assert gate.reads == 2


def test_reads_are_linearizable_under_load(backend):
    writer, store = backend.store("git-b"), backend.store("git-a")
    writer.admit(NAME, None)
    written = [0]
    done = threading.Event()

    def write():
        for seq in range(40):
            assert writer.observe_main(NAME, f"{seq:040x}", 1, seq)
            written[0] = seq + 1
        done.set()

    def read():
        reads = 0
        while not done.is_set():
            floor = written[0]
            assert entry(store).main_seq >= floor
            reads += 1
        return reads

    with ThreadPoolExecutor(9) as pool:
        readers = [pool.submit(read) for _ in range(8)]
        pool.submit(write).result(60)
        assert all(reader.result(20) for reader in readers)


def test_a_failed_read_fails_every_caller_that_shares_it(kube, waiting):
    metrics = Metrics()
    store = kube.store(metrics=metrics)
    store.admit(NAME, None)
    gate = Gate(store)
    with ThreadPoolExecutor(4) as pool:
        early = pool.submit(store.read_authoritative)
        gate.wait_held(1)
        kube.kube.failure = KubeError("down")
        late = [pool.submit(store.read_authoritative) for _ in range(3)]
        for _ in range(2):
            assert waiting.acquire(timeout=20)
        gate.release()
        assert early.result(20)
        for future in late:
            with pytest.raises(VisibilityUnavailableError, match="down"):
                future.result(20)
    kube.kube.failure = None
    assert entry(store).public
    text = metrics.render().decode()
    assert 'git_object_cache_visibility_checks_total{outcome="ok"} 2.0' in text
    assert 'git_object_cache_visibility_checks_total{outcome="unverifiable"} 3.0' in text
    assert "git_object_cache_visibility_read_seconds_count 3.0" in text


# the poller


class Polled:
    """A poller over a scripted store, on a clock the test moves."""

    def __init__(self, interval=1.0):
        self.clock = Clock(0.0)
        self.answer = VisibilityRecord("i")
        self.records = []
        self.unavailable = 0
        self.poller = VisibilityPoller(self, interval, self.records.append, self.lost, self.clock)

    def read_authoritative(self):
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def lost(self):
        self.unavailable += 1


def test_the_poller_reports_records_and_a_lasting_failure():
    polled = Polled()
    poller = polled.poller
    assert not poller.healthy()
    poller.poll_once()
    assert polled.records == [polled.answer]
    assert poller.healthy()

    polled.answer = VisibilityUnavailableError("down")
    for now, unavailable in [(1.0, 0), (2.0, 0), (2.5, 1), (3.5, 2)]:
        polled.clock.now = now
        poller.poll_once()
        assert polled.unavailable == unavailable
        assert poller.healthy() == (unavailable == 0)

    polled.answer = VisibilityRecord("i")
    poller.poll_once()
    assert poller.healthy()
    assert polled.unavailable == 2


def test_the_poller_is_unhealthy_before_its_first_success():
    polled = Polled()
    polled.answer = VisibilityUnavailableError("down")
    polled.poller.poll_once()
    assert (polled.poller.healthy(), polled.unavailable) == (False, 0)
    polled.clock.now = 2.5
    polled.poller.poll_once()
    assert (polled.poller.healthy(), polled.unavailable) == (False, 1)


def test_the_poller_is_unhealthy_while_a_read_hangs():
    polled = Polled()
    polled.poller.poll_once()
    polled.clock.now = 2.5
    assert not polled.poller.healthy()


def test_a_record_that_could_not_be_applied_is_a_failed_poll(caplog):
    polled = Polled()

    def broken(record):
        raise RuntimeError("cannot apply")

    poller = VisibilityPoller(polled, 1.0, broken, polled.lost, polled.clock)
    polled.clock.now = 2.5
    poller.poll_once()
    assert not poller.healthy()
    assert polled.unavailable == 1
    assert "cannot apply" in caplog.text


def test_the_poller_thread_survives_a_failing_callback(backend, caplog):
    store = backend.store()
    store.read_authoritative()
    good = backend.text
    backend.text = "{"
    again = threading.Event()
    calls = []

    def lost():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("cannot end them")
        again.set()

    seen = threading.Event()
    poller = VisibilityPoller(store, 0.02, lambda record: seen.set(), lost)
    poller.start()
    assert again.wait(20)
    backend.text = good
    assert seen.wait(20)
    poller.stop()
    assert "cannot end them" in caplog.text
    # Nothing is read any more.
    seen.clear()
    time.sleep(0.1)
    assert not seen.is_set()
