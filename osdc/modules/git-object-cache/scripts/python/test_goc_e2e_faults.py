"""The service assembled as in production, while GitHub, a replica or its disk fails: real git either gets
the right content or fails, never a wrong answer."""

from __future__ import annotations

import socket
import socketserver
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

import goc_backend
import pytest
from goc_config import GENERATION_HEADER
from goc_git import GitError, run_git
from goc_refs import MAIN_REF
from test_goc_backend import NAME, noise
from test_goc_e2e_git import (
    BUDGET_S,
    CLIENT_PORT,
    DIRECT,
    Client,
    Cluster,
    commit_graph,
    files,
    idle,
    wait_until,
)
from test_goc_http import RPC, UPLOAD_PACK
from test_goc_server import metric

if TYPE_CHECKING:
    from pathlib import Path

VALVE = 2
PULL = "refs/pull/1/head"
# More than the sockets between a replica and a stalled client hold.
LARGE = 32_000_000


class Valve(socketserver.ThreadingTCPServer):
    """Stands before a replica, and passes only `limit` bytes of each connection's answers until opened."""

    allow_reuse_address = daemon_threads = True

    def __init__(self, cluster: Cluster, index: int, limit: int):
        self.target = (cluster.addresses[index], CLIENT_PORT)
        self.index = index
        self.limit = limit
        self.opened = threading.Event()
        self.full = threading.Semaphore(0)
        super().__init__((cluster.addresses[VALVE], CLIENT_PORT), _Relay)
        cluster.names[cluster.hosts[index]] = cluster.addresses[VALVE]
        threading.Thread(target=self.serve_forever, args=(0.05,), daemon=True).start()

    def __exit__(self, *_) -> None:
        self.opened.set()
        self.shutdown()
        self.server_close()


class _Relay(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        with socket.socket() as replica:
            # A small window, for the replica to feel the stall instead of the kernel hiding it.
            replica.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
            replica.connect(self.server.target)
            threading.Thread(target=self._send, args=(replica,), daemon=True).start()
            passed = 0
            while data := _received(replica):
                passed += len(data)
                if passed > self.server.limit and not self.server.opened.is_set():
                    self.server.full.release()
                    self.server.opened.wait()
                try:
                    self.request.sendall(data)
                except OSError:
                    return

    def _send(self, replica: socket.socket) -> None:
        try:
            while data := _received(self.request):
                replica.sendall(data)
            replica.shutdown(socket.SHUT_WR)
        except OSError:
            return


def _received(connection: socket.socket) -> bytes:
    try:
        return connection.recv(65536)
    except OSError:
        return b""


@pytest.fixture
def cluster(tmp_path):
    with Cluster(tmp_path) as cluster:
        yield cluster


def pinned(cluster: Cluster, oid: str) -> bool:
    return all(oid in service.state.repos["pt"].pins for service in cluster.services.values())


def quiet(cluster: Cluster) -> None:
    for service in cluster.services.values():
        wait_until(lambda service=service: idle(service))


def requests(cluster: Cluster) -> list[int]:
    return [cluster.upstream_requests(index) for index in range(2)]


def packed(oid_dir: Path) -> bool:
    return any(oid_dir.rglob("*.pack"))


def test_the_pending_budget_is_spent_once(cluster, tmp_path):
    main = cluster.repo().commit({"README": b"one\n"})
    cluster.warm()
    changes = [
        cluster.repo().commit({"README": b"change %d\n" % n}, ref=f"refs/pull/{n}/head", parent=main) for n in range(2)
    ]
    gates = [github.gate(NAME) for github in cluster.github[:2]]
    client = Client(cluster, speed=30)
    for n, change in enumerate(changes):
        client.checkout(tmp_path / f"direct{n}", change)
        assert files(tmp_path / f"direct{n}") == {"README": b"change %d\n" % n}
    assert client.served == [(NAME, DIRECT)] * 2
    assert client.waited == pytest.approx(BUDGET_S)
    assert not pinned(cluster, changes[0])

    for gate in gates:
        gate.set()
    wait_until(lambda: all(pinned(cluster, change) for change in changes))
    late = Client(cluster)
    late.checkout(tmp_path / "late", changes[0])
    assert (late.served, late.waited) == ([(NAME, late.replicas[0])], 0)


class TestThrottled:
    ANSWER = {"status": 429, "headers": {"Retry-After": "120"}}  # noqa: RUF012

    def test_a_refresh(self, cluster):
        main = cluster.repo().commit({"README": b"one\n"})
        cluster.repo().tag("v1.0", main)
        pair = cluster.warm()
        client = Client(cluster, speed=20)
        before = {origin: client.ask(origin, "pt", main, "pin-main")["main"] for origin in client.replicas}
        cluster.fail(**self.ANSWER)
        cluster.refresh(wait=False)
        wait_until(lambda: all(service.state.repos["pt"].cooldown_until > cluster.clock() for service in pair))
        quiet(cluster)
        cluster.recover()
        asked = requests(cluster)
        unseen = cluster.repo().commit({"README": b"two\n"}, ref=PULL, parent=main)
        for origin in client.replicas:
            stale = client.ask(origin, "pt", main, "pin-main")
            assert (stale["status"], stale["main"]) == ("hit", before[origin] | {"refresh": "backoff"})
            assert client.ask(origin, "pt", main)["status"] == "hit"
            assert client.ask(origin, "pt", main, "pin-main-tags")["status"] == "miss"
        assert client.find("pt", unseen) is None
        assert client.waited < BUDGET_S
        cluster.clock.ahead += 40
        for service in pair:
            service.publisher.refresh_due()
        quiet(cluster)
        assert requests(cluster) == asked

        cluster.clock.ahead += 81
        for origin in client.replicas:
            wait_until(lambda origin=origin: client.ask(origin, "pt", main, "pin-main")["main"]["refresh"] == "fresh")
            assert client.answers[-1]["main"]["observedAt"] > before[origin]["observedAt"]

    def test_a_fill(self, cluster, tmp_path):
        main = cluster.repo().commit({"README": b"one\n"})
        cluster.warm()
        changes = [
            cluster.repo().commit({"README": b"%d\n" % n}, ref=f"refs/pull/{n}/head", parent=main) for n in range(2)
        ]
        cluster.fail(op="upload-pack", **self.ANSWER)
        client = Client(cluster)
        client.checkout(tmp_path / "first", changes[0])
        quiet(cluster)
        cluster.recover()
        asked = requests(cluster)
        client.checkout(tmp_path / "second", changes[1])
        client.checkout(tmp_path / "main", main)
        quiet(cluster)
        assert [by for _, by in client.served] == [DIRECT, DIRECT, client.replicas[0]]
        assert client.waited < BUDGET_S
        assert requests(cluster) == asked
        cluster.clock.ahead += 121
        assert client.find("pt", changes[1])


class TestOverload:
    def test_no_room_for_another_fill(self, tmp_path):
        with Cluster(tmp_path, max_concurrent_fills=1, max_pending_fills=1) as cluster:
            main = cluster.repo().commit({"README": b"one\n"})
            pair = cluster.warm()
            changes = [
                cluster.repo().commit({"README": b"%d\n" % n}, ref=f"refs/pull/{n}/head", parent=main) for n in range(3)
            ]
            gates = [github.gate(NAME) for github in cluster.github[:2]]
            client = Client(cluster)
            for change, full in zip(changes, ("fills_running", "fills_queued"), strict=False):
                for origin in client.replicas:
                    assert client.ask(origin, "pt", change)["status"] == "pending"
                for service, gate in zip(pair, gates, strict=True):
                    wait_until(lambda service=service, full=full: metric(service, full) == 1)
                    assert gate.arrived.wait(60)
            client.checkout(tmp_path / "work", changes[2])
            assert [answer["status"] for answer in client.answers[-2:]] == ["busy", "busy"]
            assert (client.served, client.waited) == ([(NAME, DIRECT)], 0)

    def test_no_room_for_another_git_request(self, tmp_path, monkeypatch):
        monkeypatch.setattr(goc_backend, "SLOT_WAIT_S", 0.05)
        with Cluster(tmp_path, max_concurrent_git=1) as cluster:
            main = cluster.repo().commit({"README": b"one\n"})
            cluster.warm()
            client = Client(cluster)
            unsent = [f"POST {UPLOAD_PACK} HTTP/1.1", RPC, f"{GENERATION_HEADER}: g", "Content-Length: 9", "", ""]
            taken = []
            for host, address in zip(cluster.hosts, cluster.addresses, strict=False):
                raw = socket.create_connection((address, CLIENT_PORT), timeout=10)
                taken.append(client.trust.wrap_socket(raw, server_hostname=host))
                taken[-1].sendall("\r\n".join(unsent).encode())
            for service in cluster.services.values():
                wait_until(lambda service=service: not service._client.app.backend._slots._value)
            client.checkout(tmp_path / "work", main)
            assert client.served == [(NAME, DIRECT)]
            assert len(client.errors) == 2
            assert all("503" in error for error in client.errors)
            for connection in taken:
                connection.close()


def stalled_fetches(cluster: Cluster, client: Client, pool, valve: Valve, oid: str, where: Path) -> list:
    """Two git fetches held up halfway: one of a pack the cache keeps, one that git packs for itself."""
    origin, hit = client.find("pt", oid)
    settings = client.settings(origin, "pt", hit["generation"])
    fetches = []
    for name, options in (("cached", ()), ("native", ("--depth=1",))):
        run_git(None, "init", "--quiet", str(where / name))
        command = ("fetch", "--quiet", *options, f"{origin}/v1/git/pt.git", f"{oid}:{MAIN_REF}")
        fetches.append(pool.submit(client.git, where / name, settings, *command))
    for _ in fetches:
        assert valve.full.acquire(timeout=60)
    service = cluster.services[valve.index]
    assert metric(service, "pack_requests_total", phase="other", outcome="miss") == 1
    assert metric(service, "pack_requests_total", phase="other", outcome="bypass") == 1
    assert metric(service, "active_readers") == 2
    return fetches


def test_readers_outlive_everything_the_collector_removes(tmp_path):
    with Cluster(tmp_path, max_packs_per_repo=2, pack_cache_max_ratio=1e-12) as cluster:
        content = noise(LARGE)
        main = cluster.repo().commit({"large": content})
        service = cluster.start(0)
        cluster.settle()
        with ThreadPoolExecutor(2) as pool, Valve(cluster, 0, limit=1_000_000) as valve:
            client = Client(cluster)
            fetches = stalled_fetches(cluster, client, pool, valve, main, tmp_path)
            view = tmp_path / "data-0" / "views" / "pt" / client.answers[-1]["generation"]
            for n in range(3):
                cluster.repo().commit({"README": b"%d\n" % n})
                cluster.refresh()
            cluster.clock.ahead += 3700
            service.collector.run_once()
            assert not packed(tmp_path / "data-0" / "packs")
            assert metric(service, "gc_runs_total", action="compact") == 1
            assert metric(service, "gc_runs_total", action="drop_generation") > 0
            assert view.is_dir()
            valve.opened.set()
            assert [fetch.result().returncode for fetch in fetches] == [0, 0]
        for name in ("cached", "native"):
            assert run_git(tmp_path / name / ".git", "cat-file", "blob", f"{main}:large") == content
        wait_until(lambda: metric(service, "active_readers") == 0)
        service.collector.run_once()
        assert not view.exists()


class TestRestart:
    def test_everything_warm_is_served_without_github(self, cluster, tmp_path):
        main, expected = commit_graph(cluster, {"README": b"one\n"})
        cluster.warm()
        client = Client(cluster)
        origin, before = client.find("pt", main, "pin-main")
        cluster.stop(0)
        cluster.stop(1)
        cluster.cut_off_replicas()
        service = cluster.start(0)
        wait_until(lambda: service.state.repos["pt"].refresh == "transient")
        again = client.ask(origin, "pt", main, "pin-main")
        assert again == before | {"main": before["main"] | {"refresh": "transient"}}
        client.checkout(tmp_path / "work", main)
        assert files(tmp_path / "work") == expected
        assert {by for _, by in client.served} == {origin}

        cluster.clock.ahead += 3700
        after = client.ask(origin, "pt", main, "pin-main")
        assert after["generation"] != before["generation"]
        assert after["main"] == again["main"]
        assert client.read(origin, "pt", after["generation"], MAIN_REF) == {MAIN_REF: main}
        assert client.read(origin, "pt", before["generation"]) is None
        assert "410" in client.errors[-1]


class TestCorruption:
    def test_a_cached_pack(self, cluster, tmp_path):
        main = cluster.repo().commit({f"file{n}": b"%d\n" % n for n in range(50)})
        service = cluster.start(0)
        cluster.settle()
        Client(cluster).checkout(tmp_path / "before", main)
        cached = list((tmp_path / "data-0" / "packs" / "pt").rglob("*.pack"))
        assert len(cached) == 3
        for path in cached:
            data = bytearray(path.read_bytes())
            data[len(data) // 2] ^= 0xFF
            path.write_bytes(data)
        client = Client(cluster)
        client.checkout(tmp_path / "after", main)
        assert files(tmp_path / "after") == files(tmp_path / "before")
        assert client.served == [(NAME, client.replicas[0])]
        for phase in ("history", "tree", "blob"):
            outcomes = [
                metric(service, "pack_requests_total", phase=phase, outcome=outcome) for outcome in ("corrupt", "miss")
            ]
            assert outcomes == [1, 2]

    def test_a_committed_pack(self, cluster, tmp_path):
        main = cluster.repo().commit({f"file{n}": noise(1000 + n) for n in range(50)})
        cluster.start(0)
        cluster.settle()
        Client(cluster).checkout(tmp_path / "before", main)
        cluster.stop(0)
        (committed,) = (tmp_path / "data-0" / "stores" / "pt.git").rglob("*.pack")
        committed.chmod(0o644)
        with committed.open("r+b") as pack:
            pack.truncate(committed.stat().st_size // 2)
        fetched = cluster.github[0].count(NAME, "upload-pack")
        cluster.start(0)
        cluster.settle()
        client = Client(cluster)
        client.checkout(tmp_path / "after", main)
        assert files(tmp_path / "after") == files(tmp_path / "before")
        assert client.served == [(NAME, client.replicas[0])]
        assert cluster.github[0].count(NAME, "upload-pack") == fetched + 1


class TestWithdrawal:
    def test_a_replica_that_sees_only_timeouts(self, cluster, tmp_path):
        main = cluster.repo().commit({"large": noise(LARGE)})
        cluster.warm()
        client = Client(cluster, first=1)
        with ThreadPoolExecutor(2) as pool, Valve(cluster, 1, limit=1_000_000) as valve:
            fetches = stalled_fetches(cluster, client, pool, valve, main, tmp_path)
            old = client.answers[-1]["generation"]
            cluster.github[0].fail(NAME, status=404)
            cluster.github[1].fail(NAME, hang_s=60)
            cluster.refresh(wait=False)
            cancelled = {"repo": "pt", "op": "upload-pack", "outcome": "cancelled"}
            wait_until(lambda: metric(cluster.services[1], "git_requests_total", **cancelled) == 2)
            valve.opened.set()
            assert all(fetch.result().returncode for fetch in fetches)
        cluster.names[cluster.hosts[1]] = cluster.addresses[1]
        for name in ("cached", "native"):
            assert not run_git(tmp_path / name / ".git", "for-each-ref")
            with pytest.raises(GitError):
                run_git(tmp_path / name / ".git", "cat-file", "-e", f"{main}:large")

        def refused() -> None:
            for origin in client.replicas:
                assert client.ask(origin, "pt", main)["status"] == "miss"
                assert client.read(origin, "pt", old) is None
            assert client.ask(client.replicas[0], "pt", main, "pin-main")["dependencies"] == []

        refused()
        cluster.github[1].closing.set()
        cluster.stop(1)
        cluster.start(1)
        refused()
        assert not packed(tmp_path / "data-1")

        for github in cluster.github[:2]:
            github.recover(NAME)
        cluster.clock.ahead += 301
        for origin in client.replicas:
            wait_until(lambda origin=origin: client.ask(origin, "pt", main)["status"] == "hit")
            assert client.read(origin, "pt", client.answers[-1]["generation"], MAIN_REF) == {MAIN_REF: main}
            assert client.read(origin, "pt", old) is None

    def test_a_dependency(self, cluster):
        main, _ = commit_graph(cluster, {"README": b"one\n"})
        cluster.warm()
        client = Client(cluster, speed=20)
        held = {dep["name"].lower(): dep for dep in client.ask(client.replicas[1], "pt", main)["dependencies"]}
        gone = held.pop("alpha-org/alpha")
        assert set(held) == {"alpha-org/gamma", "delta/delta", "pytorch/sibling"}
        cluster.github[0].fail("alpha-org/alpha", status=404)
        cluster.github[1].fail("alpha-org/alpha", status=504)
        unseen = cluster.repo("alpha-org/alpha").commit({"a.txt": b"unseen\n"})
        assert client.find(gone["repoId"], unseen) is None
        for origin in client.replicas:
            answer = client.ask(origin, "pt", main)
            assert answer["status"] == "hit"
            assert {dep["name"].lower() for dep in answer["dependencies"]} == set(held)
            assert client.ask(origin, gone["repoId"], gone["pins"][0])["status"] == "miss"

    def test_a_dependency_that_nobody_asks_for(self, cluster):
        main, _ = commit_graph(cluster, {"README": b"one\n"})
        cluster.warm()
        client = Client(cluster)

        def listed(origin: str) -> bool:
            return "alpha-org/alpha" in {dep["name"] for dep in client.ask(origin, "pt", main)["dependencies"]}

        assert all(listed(origin) for origin in client.replicas)
        cluster.fail("alpha-org/alpha", status=404)
        cluster.clock.ahead += cluster.config.limits.dependency_check_interval_s
        wait_until(lambda: not any(listed(origin) for origin in client.replicas))
        # A walk still running would date its failure after the next jump of the clock.
        quiet(cluster)
        cluster.recover("alpha-org/alpha")
        cluster.clock.ahead += cluster.config.limits.dependency_check_interval_s
        wait_until(lambda: all(listed(origin) for origin in client.replicas))


def test_a_recreated_record_takes_all_data_with_it(cluster):
    main = cluster.repo().commit({"README": b"one\n"})
    cluster.warm()
    client = Client(cluster)
    old = {origin: client.ask(origin, "pt", main)["generation"] for origin in client.replicas}
    path = cluster.record_path
    del cluster.kube.objects[path]
    for origin in client.replicas:
        assert client.ask(origin, "pt", main)["status"] == "miss"
        assert client.read(origin, "pt", old[origin]) is None
    cluster.create_record()
    for origin, generation in old.items():
        assert client.read(origin, "pt", generation) is None
    cluster.refresh()
    for origin, generation in old.items():
        assert client.ask(origin, "pt", main)["generation"] != generation
        assert client.read(origin, "pt", generation) is None


def test_losing_a_replica(cluster, tmp_path):
    main = cluster.repo().commit({"README": b"one\n"})
    cluster.warm()
    change = cluster.repo().commit({"README": b"two\n"}, ref=PULL, parent=main)
    client = Client(cluster)
    find = client.find

    def lose_it_after_its_hit(*asked):
        found = find(*asked)
        if 0 in cluster.services:
            cluster.stop(0)
        return found

    client.find = lose_it_after_its_hit
    client.checkout(tmp_path / "main", main)
    client.checkout(tmp_path / "change", change)
    assert client.answers[0]["status"] == "hit"
    assert client.served == [(NAME, client.replicas[1])] * 2
    assert files(tmp_path / "change") == {"README": b"two\n"}
    assert not cluster.github[-1].requests
