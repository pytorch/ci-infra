"""Tests for goc_server.py and goc_peers.py: whole replicas against a stand-in for GitHub."""

from __future__ import annotations

import contextlib
import json
import os
import resource
import signal
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import TYPE_CHECKING
from unittest.mock import Mock

import goc_peers
import goc_server
import pytest
from goc_certs import cert_pem, make_ca, make_leaf, validity
from goc_config import GENERATION_HEADER, Limits, Root, ServiceConfig
from goc_fixtures import FakeGitHub, RepoBuilder, loopback, make_tls
from goc_fixtures_store import FileVisibilityStore
from goc_git import git_env, run_git
from goc_peers import WARM_PATH, PeerNotifier
from goc_server import Service
from test_goc_backend import NAME, children, noise, wait_until
from test_goc_http import OID, RPC, reach_the_pack, want

if TYPE_CHECKING:
    from pathlib import Path

TOKEN = "peer-token"  # noqa: S105
FAST = {"visibility_poll_interval_s": 0.05, "min_free_bytes": 1, "min_free_ratio": 0.001}


class Cluster:
    """GitHub, the shared visibility record, and the replicas a test starts."""

    def __init__(self, root: Path):
        self.root = root
        self.tls = make_tls(root / "tls")
        self.upstream = RepoBuilder(root / "github", NAME)
        self.github = FakeGitHub(root / "github", self.tls)
        self.github.start()
        self.record = root / "visibility.json"
        self.services: list[Service] = []
        self.trust = ssl.create_default_context(cafile=str(self.tls.ca_file))

    def config(self, **limits) -> ServiceConfig:
        origins = ("https://git-a.test", "https://git-b.test")
        return ServiceConfig((Root("pt", NAME),), origins, limits=Limits(**{**FAST, **limits}))

    def service(self, index: int = 0, **limits) -> Service:
        """A replica whose ports are bound, not started."""
        service = Service(
            self.config(**limits),
            index=index,
            data_dir=self.root / f"data-{index}",
            tls_dir=self.tls.cert_file.parent,
            peer_token=TOKEN,
            visibility=FileVisibilityStore(self.record, f"git-{index}"),
            upstream_origin=self.github.origin,
            upstream_ca=self.github.ca_file,
            peer_origins=[],
            host=loopback(),
            ports=(0, 0, 0),
        )
        self.services.append(service)
        return service

    def warm(self, service: Service) -> None:
        """Start a replica, and wait until it has the root's main."""
        service.start()
        wait_until(service.ready)
        service.publisher.refresh_due()
        wait_until(lambda: service.state.repos.get("pt") and service.state.repos["pt"].main)

    def pair(self, **limits) -> tuple[Service, Service]:
        first, second = self.service(0, **limits), self.service(1, **limits)
        first.peer_origins = [f"https://localhost:{second.peer_port}"]
        second.peer_origins = [f"https://localhost:{first.peer_port}"]
        self.warm(first)
        self.warm(second)
        return first, second

    def close(self) -> None:
        for service in self.services:
            if service._threads and not service._stopping.is_set():
                service.stop()
        self.github.close()

    def lookup(self, service: Service, oid: str, profile: str = "pin") -> dict:
        url = f"https://localhost:{service.client_port}/v1/lookup/pt/{oid}?profile={profile}"
        with open_url(url, self.trust) as answer:
            return json.load(answer)

    def hit(self, service: Service, oid: str) -> str:
        """The generation that serves `oid`, once there is one."""
        wait_until(lambda: self.lookup(service, oid)["status"] == "hit")
        return self.lookup(service, oid)["generation"]

    def fetch(self, service: Service, oid: str, handle: str, target: Path) -> subprocess.CompletedProcess:
        run_git(None, "init", "--quiet", "--bare", str(target))
        url = f"https://localhost:{service.client_port}/v1/git/pt.git"
        return subprocess.run(
            ["git", "-c", f"http.extraHeader={GENERATION_HEADER}: {handle}", "fetch", "--quiet", url, oid],
            cwd=target,
            env=git_env(GIT_SSL_CAINFO=str(self.tls.ca_file)),
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )

    @contextlib.contextmanager
    def streaming(self, service: Service, oid: str, handle: str):
        """A client that is in the middle of a pack too large for the sockets to hold."""
        body = want(oid)
        head = ["POST /v1/git/pt.git/git-upload-pack HTTP/1.1", RPC, f"{GENERATION_HEADER}: {handle}"]
        head += ["Git-Protocol: version=2", f"Content-Length: {len(body)}", "", ""]
        raw = socket.create_connection(("localhost", service.client_port), timeout=20)
        with self.trust.wrap_socket(raw, server_hostname="localhost") as conn:
            conn.sendall("\r\n".join(head).encode() + body)
            reach_the_pack(conn)
            yield conn


def open_url(url: str, trust: ssl.SSLContext | None = None, **kwargs):
    handlers = [urllib.request.ProxyHandler({}), *([urllib.request.HTTPSHandler(context=trust)] if trust else [])]
    request = urllib.request.Request(url, **kwargs)  # noqa: S310
    return urllib.request.build_opener(*handlers).open(request, timeout=10)


def status_of(url: str, trust: ssl.SSLContext | None = None, **kwargs) -> int:
    try:
        with open_url(url, trust, **kwargs) as answer:
            return answer.status
    except urllib.error.HTTPError as error:
        with error:
            return error.code


def tail(conn: ssl.SSLSocket) -> bytes:
    end = b""
    with contextlib.suppress(OSError):
        while data := conn.recv(1 << 20):
            end = (end + data)[-16:]
    return end


def metric(service: Service, name: str, **labels: str) -> float:
    return service.metrics.registry.get_sample_value(f"git_object_cache_{name}", labels) or 0


def published(service: Service) -> float:
    return metric(service, "fills_total", repo="pt", outcome="published")


@pytest.fixture
def cluster(tmp_path):
    cluster = Cluster(tmp_path)
    yield cluster
    cluster.close()


class TestOneReplica:
    def test_serves_a_commit_it_had_to_fetch(self, cluster, tmp_path):
        cluster.upstream.commit({"README": b"one\n"})
        service = cluster.service()
        cluster.warm(service)
        change = cluster.upstream.commit(
            {"README": b"two\n"}, ref="refs/pull/1/head", parent=cluster.upstream.oid("refs/heads/main")
        )
        handle = cluster.hit(service, change)
        assert cluster.fetch(service, change, handle, tmp_path / "clone").returncode == 0
        assert run_git(tmp_path / "clone", "show", f"{change}:README") == b"two\n"

    def test_ready_only_with_a_visibility_record(self, cluster):
        cluster.upstream.commit({"README": b"one\n"})
        cluster.record.write_text("{")
        service = cluster.service()
        service.start()
        ops = f"http://localhost:{service.ops_port}"
        assert status_of(f"{ops}/healthz") == 200
        assert status_of(f"{ops}/readyz") == 503
        cluster.record.unlink()
        wait_until(lambda: status_of(f"{ops}/readyz") == 200)

    def test_not_ready_while_the_visibility_record_cannot_be_read(self, cluster):
        cluster.upstream.commit({"README": b"one\n"})
        service = cluster.service()
        cluster.warm(service)
        ops = f"http://localhost:{service.ops_port}"
        record = cluster.record.read_text()
        cluster.record.write_text("{")
        wait_until(lambda: status_of(f"{ops}/readyz") == 503)
        assert status_of(f"{ops}/healthz") == 200
        cluster.record.write_text(record)
        wait_until(lambda: status_of(f"{ops}/readyz") == 200)

    def test_not_ready_after_a_restart_on_a_visibility_record_older_than_the_one_known(self, cluster, caplog):
        cluster.upstream.commit({"README": b"one\n"})
        service = cluster.service()
        cluster.warm(service)
        older = cluster.record.read_text()
        FileVisibilityStore(cluster.record, "git-1").withdraw(NAME, "HTTP 404")
        wait_until(lambda: service.state.epochs == {NAME: 1})
        service.stop()
        cluster.record.write_text(older)
        again = cluster.service()
        again.start()
        wait_until(lambda: f"went back in time for {NAME}" in caplog.text)
        assert status_of(f"http://localhost:{again.ops_port}/readyz") == 503

    def test_clients_cannot_use_up_what_probes_and_peers_need(self, cluster):
        service = cluster.service(max_client_connections=1)
        service.start()
        wait_until(service.ready)
        with socket.create_connection(("localhost", service.client_port), timeout=5):
            with socket.create_connection(("localhost", service.client_port), timeout=5) as refused:
                assert refused.recv(1) == b""
            assert status_of(f"http://localhost:{service.ops_port}/healthz") == 200
            assert status_of(f"https://localhost:{service.peer_port}/", cluster.trust) == 404

    def test_ops_port(self, cluster):
        cluster.upstream.commit({"README": b"one\n"})
        service = cluster.service()
        cluster.warm(service)
        ops = f"http://localhost:{service.ops_port}"
        with open_url(f"{ops}/metrics") as answer:
            assert b"git_object_cache_tls_expiry_timestamp" in answer.read()
        assert status_of(f"{ops}/other") == 404
        assert status_of(f"{ops}/metrics", method="POST", data=b"") == 405

    def test_unhealthy_once_a_thread_died(self, cluster, monkeypatch):
        service = cluster.service()
        monkeypatch.setattr(service.collector, "run_once", lambda: None)
        service.start()
        wait_until(service.ready)
        assert service.healthy()
        service._peer.shutdown()
        wait_until(lambda: not service.healthy())

    def test_a_failing_step_is_logged_and_repeated(self, cluster, caplog, monkeypatch):
        monkeypatch.setattr(goc_server, "REFRESH_INTERVAL_S", 0.01)
        service = cluster.service()
        calls = []

        def refresh_due() -> None:
            calls.append(1)
            raise ValueError("a bug")

        monkeypatch.setattr(service.publisher, "refresh_due", refresh_due)
        service.start()
        wait_until(lambda: len(calls) > 2)
        assert "refresh_due failed" in caplog.text
        assert service.healthy()

    def test_the_default_peers_are_the_other_replicas(self, cluster):
        config = cluster.config()
        service = Service(
            config,
            index=1,
            data_dir=cluster.root / "data",
            tls_dir=cluster.tls.cert_file.parent,
            peer_token=TOKEN,
            visibility=FileVisibilityStore(cluster.record, "git-b"),
            ports=(0, 0, 0),
        )
        assert service.peer_origins == ["https://git-a.test:8444"]


class TestInterruptions:
    @pytest.mark.parametrize("cause", ["withdrawn elsewhere", "unreadable record"])
    def test_a_running_transfer_ends_without_any_other_request(self, cluster, cause):
        main = cluster.upstream.commit({"large": noise(24_000_000)})
        service = cluster.service()
        cluster.warm(service)
        handle = cluster.hit(service, main)
        with cluster.streaming(service, main, handle) as conn:
            if cause == "withdrawn elsewhere":
                FileVisibilityStore(cluster.record, "git-b").withdraw(NAME, "404")
            else:
                cluster.record.write_text("{")
            wait_until(lambda: metric(service, "git_requests_total", repo="pt", op="upload-pack", outcome="cancelled"))
            assert not tail(conn).endswith(b"0\r\n\r\n")
        wait_until(lambda: not children())
        if cause == "withdrawn elsewhere":
            wait_until(lambda: "pt" not in service.state.repos or not service.state.repos["pt"].packs)
            assert not list((service.store.data_dir / "packs").glob("pt/*/*"))
        assert cluster.lookup(service, main)["status"] == "miss"

    def test_stop_lets_a_running_transfer_end(self, cluster):
        main = cluster.upstream.commit({"large": noise(24_000_000)})
        service = cluster.service()
        cluster.warm(service)
        handle = cluster.hit(service, main)
        with cluster.streaming(service, main, handle) as conn:
            stopping = threading.Thread(target=service.stop, args=(20,))
            stopping.start()
            wait_until(lambda: not service.ready())
            assert tail(conn).endswith(b"0\r\n\r\n")
            stopping.join(20)
            assert not stopping.is_alive()

    def test_stop_ends_what_outlives_the_drain(self, cluster, caplog):
        main = cluster.upstream.commit({"large": noise(24_000_000)})
        service = cluster.service()
        cluster.warm(service)
        with cluster.streaming(service, main, cluster.hit(service, main)) as conn:
            service.stop(0.05)
            assert not tail(conn).endswith(b"0\r\n\r\n")
        wait_until(lambda: not children())
        assert "ending requests" in caplog.text


class TestCertificates:
    def test_a_swap_under_load_fails_no_request(self, cluster):
        cluster.upstream.commit({"README": b"one\n"})
        ca = make_ca(time.time())
        cluster.trust.load_verify_locations(cadata=cert_pem(ca.cert).decode())
        service = cluster.service()
        cluster.warm(service)
        expiry = metric(service, "tls_expiry_timestamp")
        statuses, failures, stopping = [], [], threading.Event()

        def load() -> None:
            while not stopping.is_set():
                try:
                    statuses.append(cluster.lookup(service, OID)["status"])
                except OSError as exc:
                    failures.append(exc)

        threads = [threading.Thread(target=load) for _ in range(4)]
        for thread in threads:
            thread.start()
        for step in range(5):
            leaf = make_leaf(ca, ("localhost",), time.time() - 100 * (step + 1))
            cluster.tls.cert_file.write_bytes(cert_pem(leaf.cert))
            cluster.tls.key_file.write_bytes(leaf.key_pem())
            service.certificate.check()
            done = len(statuses)
            wait_until(lambda done=done: len(statuses) > done + 8 or failures)
        stopping.set()
        for thread in threads:
            thread.join(10)
        assert not failures
        assert metric(service, "tls_reloads_total") == 5
        assert metric(service, "tls_expiry_timestamp") != expiry

    def replace(self, cluster: Cluster, now: float) -> float:
        """Mount another pair, and return when it expires."""
        leaf = make_leaf(make_ca(now), ("localhost",), now)
        cluster.tls.cert_file.write_bytes(cert_pem(leaf.cert))
        cluster.tls.key_file.write_bytes(leaf.key_pem())
        return validity(leaf.cert)[1]

    def swap_during_the_next_load(self, cluster: Cluster, monkeypatch) -> list[float]:
        """Mount a pair, and another one once the first is being loaded. Returns when that one expires, then."""
        load = ssl.SSLContext.load_cert_chain
        expiry: list[float] = []

        def swapping(context, *files) -> None:
            if not expiry:
                expiry.append(self.replace(cluster, time.time() - 200))
            load(context, *files)

        self.replace(cluster, time.time() - 100)
        monkeypatch.setattr(ssl.SSLContext, "load_cert_chain", swapping)
        return expiry

    def test_a_pair_that_does_not_load_leaves_the_old_one(self, cluster):
        service = cluster.service()
        old = service.certificate.context()
        cluster.tls.key_file.write_bytes(make_leaf(make_ca(time.time()), ("localhost",), time.time()).key_pem())
        for _ in range(2):
            with pytest.raises(ssl.SSLError):
                service.certificate.check()
        assert service.certificate.context() is old
        assert metric(service, "tls_reloads_total") == 0

    def test_a_pair_that_failed_to_load_once_is_tried_again(self, cluster, monkeypatch):
        service = cluster.service()
        old, old_expiry = service.certificate.context(), metric(service, "tls_expiry_timestamp")
        expiry = self.replace(cluster, time.time() - 100)
        with monkeypatch.context() as broken:
            broken.setattr(ssl.SSLContext, "load_cert_chain", Mock(side_effect=OSError("transient")))
            with pytest.raises(OSError, match="transient"):
                service.certificate.check()
        assert service.certificate.context() is old
        assert metric(service, "tls_expiry_timestamp") == old_expiry
        service.certificate.check()
        assert service.certificate.context() is not old
        assert metric(service, "tls_expiry_timestamp") == expiry
        service.certificate.check()
        assert metric(service, "tls_reloads_total") == 1

    def test_a_swap_during_the_load_is_left_to_the_next_check(self, cluster, monkeypatch):
        service = cluster.service()
        old, old_expiry = service.certificate.context(), metric(service, "tls_expiry_timestamp")
        expiry = self.swap_during_the_next_load(cluster, monkeypatch)
        service.certificate.check()
        assert service.certificate.context() is old
        assert metric(service, "tls_expiry_timestamp") == old_expiry
        assert metric(service, "tls_reloads_total") == 0
        service.certificate.check()
        assert service.certificate.context() is not old
        assert metric(service, "tls_expiry_timestamp") == expiry[0]
        assert metric(service, "tls_reloads_total") == 1

    def test_a_swap_during_the_first_load(self, cluster, monkeypatch):
        expiry = self.swap_during_the_next_load(cluster, monkeypatch)
        service = cluster.service()
        assert metric(service, "tls_expiry_timestamp") == expiry[0]
        assert metric(service, "tls_reloads_total") == 0


class TestPeers:
    def test_a_cold_commit_is_fetched_by_both_and_told_once(self, cluster):
        cluster.upstream.commit({"README": b"one\n"})
        first, second = cluster.pair()
        change = cluster.upstream.commit({"README": b"two\n"}, ref="refs/pull/1/head")
        before = published(first), published(second)
        assert cluster.lookup(first, change)["status"] == "pending"
        wait_until(lambda: all(change in service.state.repos["pt"].pins for service in (first, second)))
        wait_until(lambda: (published(first), published(second)) == (before[0] + 1, before[1] + 1))
        assert metric(first, "peer_notifications_total", outcome="sent") == 1
        assert metric(second, "peer_notifications_total", outcome="sent") == 0

    def test_losing_one_replica_leaves_the_other_serving(self, cluster, tmp_path):
        main = cluster.upstream.commit({"README": b"one\n"})
        first, second = cluster.pair()
        first.stop()
        change = cluster.upstream.commit({"README": b"two\n"}, ref="refs/pull/1/head")
        for oid in (main, change):
            assert cluster.fetch(second, oid, cluster.hit(second, oid), tmp_path / oid).returncode == 0
        wait_until(lambda: metric(second, "peer_notifications_total", outcome="failed") >= 1)

    def test_only_a_well_formed_notification_with_the_token_is_taken(self, cluster, monkeypatch):
        service = cluster.service()
        asked = []
        monkeypatch.setattr(service.publisher, "request_pin", lambda *args, **kwargs: asked.append((args, kwargs)))
        service.start()
        url = f"https://localhost:{service.peer_port}{WARM_PATH}"
        good = json.dumps({"repoId": "pt", "oid": OID}).encode()

        def post(body: bytes, token: str = TOKEN) -> int:
            headers = {"Authorization": f"Bearer {token}"}
            return status_of(url, cluster.trust, data=body, headers=headers, method="POST")

        assert post(good, "wrong") == 401
        assert status_of(url, cluster.trust, data=good, method="POST") == 401
        assert status_of(url, cluster.trust) == 405
        assert status_of(f"{url}/x", cluster.trust, data=good, method="POST") == 404
        for body in (
            b"",
            b"{",
            b"[]",
            b"null",
            json.dumps({"repoId": "pt"}).encode(),
            json.dumps({"repoId": "../pt", "oid": OID}).encode(),
            json.dumps({"repoId": "pt", "oid": 7}).encode(),
            json.dumps({"repoId": "pt", "oid": OID, "x": 1}).encode(),
        ):
            assert post(body) == 400
        assert post(b" " * 2000) == 413
        assert not asked
        assert post(good) == 202
        assert asked == [(("pt", OID), {"from_peer": True})]

    def test_a_peer_that_never_answers_delays_nobody(self, cluster, monkeypatch):
        monkeypatch.setattr(goc_peers, "TIMEOUT_S", 0.2)
        service = cluster.service()
        with socket.create_server(("127.0.0.1", 0)) as silent:
            origin = f"https://127.0.0.1:{silent.getsockname()[1]}"
            notifier = PeerNotifier(origin, TOKEN, cluster.tls.ca_file, service.metrics)
            began = time.monotonic()
            for _ in range(goc_peers.MAX_QUEUED + 5):
                notifier.notify("pt", OID)
            assert time.monotonic() - began < 0.2
            assert metric(service, "peer_notifications_total", outcome="dropped") == 5
            notifier.start()
            wait_until(lambda: metric(service, "peer_notifications_total", outcome="failed") >= 1)
            notifier.close()

    def test_a_refused_notification_counts_as_failed(self, cluster):
        service = cluster.service()
        service.start()
        origin = f"https://localhost:{service.peer_port}"
        notifier = PeerNotifier(origin, "wrong", cluster.tls.ca_file, service.metrics)
        notifier.start()
        notifier.notify("pt", OID)
        wait_until(lambda: metric(service, "peer_notifications_total", outcome="failed") == 1)
        notifier.close()


def test_main_serves_until_sigterm(cluster, tmp_path, monkeypatch):
    cluster.upstream.commit({"README": b"one\n"})
    (tmp_path / "service.json").write_text(cluster.config().to_json())
    (tmp_path / "token").write_text(f"{TOKEN}\n")
    for key, value in {
        "GOC_SERVICE_CONFIG": tmp_path / "service.json",
        "GOC_DATA_DIR": tmp_path / "data",
        "GOC_TLS_DIR": cluster.tls.cert_file.parent,
        "GOC_PEER_TOKEN_FILE": tmp_path / "token",
        "POD_NAME": "git-object-cache-1",
    }.items():
        monkeypatch.setenv(key, str(value))
    made = []

    def visibility(_kube, namespace, name, replica, **kwargs):
        made.append((namespace, name, replica))
        return FileVisibilityStore(cluster.record, replica, **kwargs)

    def service(*args, **kwargs):
        ports = {"host": "127.0.0.1", "ports": (0, 0, 0), "peer_origins": [], "upstream_origin": cluster.github.origin}
        made.append(Service(*args, **{**kwargs, **ports, "upstream_ca": cluster.github.ca_file}))
        return made[-1]

    monkeypatch.setattr(goc_server.KubeClient, "in_cluster", lambda **_kwargs: None)
    monkeypatch.setattr(goc_server, "KubeVisibilityStore", visibility)
    monkeypatch.setattr(goc_server, "Service", service)
    files = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (files[0] // 2, files[1]))
    before = signal.getsignal(signal.SIGTERM)

    def terminate() -> None:
        wait_until(lambda: len(made) == 2 and made[1].ready())
        os.kill(os.getpid(), signal.SIGTERM)

    killer = threading.Thread(target=terminate)
    killer.start()
    try:
        assert goc_server.main() == 0
        assert resource.getrlimit(resource.RLIMIT_NOFILE) == (files[1], files[1])
    finally:
        signal.signal(signal.SIGTERM, before)
        resource.setrlimit(resource.RLIMIT_NOFILE, files)
    killer.join()
    assert made[0] == ("git-object-cache", "git-object-cache-visibility", "git-b")
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.1", made[1].client_port), timeout=5)
