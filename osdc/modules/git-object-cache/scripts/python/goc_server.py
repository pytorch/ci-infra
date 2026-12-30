"""One replica of the Git object cache: its parts, its ports and its life from start to SIGTERM."""

from __future__ import annotations

import logging
import os
import resource
import shutil
import signal
import ssl
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from cryptography import x509
from goc_backend import Admission, GitBackend, ReaderRegistry
from goc_certs import validity
from goc_config import NAMESPACE, ServiceConfig, replica_name
from goc_disk import Collector, DiskBudget
from goc_http import ClientApp, ClientHandler
from goc_kube import KubeClient
from goc_lookup import LookupService
from goc_metrics import Metrics
from goc_pack_cache import PackCache
from goc_pack_coordinator import PackCoordinator
from goc_peers import PeerApp, PeerHandler, PeerNotifier
from goc_publisher import Publisher
from goc_scheduler import FillScheduler
from goc_state import ReplicaState
from goc_storage import RepoStore
from goc_upstream import Upstream
from goc_visibility import KubeVisibilityStore, VisibilityPoller
from goc_wire import Handler, Rejection, Server

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from goc_visibility import VisibilityRecord, VisibilityStore

log = logging.getLogger("git-object-cache")

CLIENT_PORT, PEER_PORT, OPS_PORT = 8443, 8444, 9090
VISIBILITY_CONFIGMAP = "git-object-cache-visibility"
REFRESH_INTERVAL_S = 1.0
TLS_INTERVAL_S = 10.0
DRAIN_S = 25.0
# Bounds how long transfers run on while the API server hangs.
KUBE_TIMEOUT_S = 2.0
# Of the peer port and of the ops port, each its own: clients cannot use up what probes and peers need.
MAX_INTERNAL_CONNECTIONS = 64


class ServingCertificate:
    """The mounted certificate. New connections use what `check` loaded last."""

    def __init__(self, tls_dir: Path, metrics: Metrics):
        self._cert, self._key = tls_dir / "tls.crt", tls_dir / "tls.key"
        self._metrics = metrics
        while not self._load(self._content()):
            log.info("the serving certificate changed while it was loaded")

    def context(self) -> ssl.SSLContext:
        return self._context

    def check(self) -> None:
        """Load the files again if they changed. A pair that does not load leaves the old one in use,
        and the next check tries again."""
        content = self._content()
        if content != self._loaded and self._load(content):
            self._metrics.tls_reloads.inc()
            log.info("reloaded the serving certificate")

    def _content(self) -> tuple[bytes, bytes]:
        return self._cert.read_bytes(), self._key.read_bytes()

    def _load(self, content: tuple[bytes, bytes]) -> bool:
        """Use the files, which held `content` just now. False: they changed meanwhile, and nothing else did."""
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(self._cert, self._key)
        expires = validity(x509.load_pem_x509_certificate(content[0]))[1]
        # load_cert_chain takes only paths, so what it read is known only if the files stayed the same.
        if self._content() != content:
            return False
        self._context, self._loaded = context, content
        self._metrics.tls_expiry_timestamp.set(expires)
        return True


class OpsHandler(Handler):
    """Probes and metrics, over plain HTTP."""

    log_level = logging.DEBUG

    def respond(self) -> None:
        service: Service = self.server.app
        if self.method != "GET":
            raise Rejection(405, "want GET")
        if self.target == "/metrics":
            self.answer(200, service.metrics.render(), "text/plain; version=0.0.4; charset=utf-8")
        elif self.target in ("/healthz", "/readyz"):
            good = service.healthy() if self.target == "/healthz" else service.ready()
            self.answer(200 if good else 503, b"ok\n" if good else b"not ok\n", "text/plain")
        else:
            raise Rejection(404, "not found")


class Service:
    """One replica. Everything is loaded and its ports are bound once built; start() serves."""

    def __init__(
        self,
        config: ServiceConfig,
        *,
        index: int,
        data_dir: Path,
        tls_dir: Path,
        peer_token: str,
        visibility: VisibilityStore,
        metrics: Metrics | None = None,
        upstream_origin: str = "https://github.com",
        upstream_ca: Path | None = None,
        peer_origins: Sequence[str] | None = None,
        host: str = "::",
        ports: tuple[int, int, int] = (CLIENT_PORT, PEER_PORT, OPS_PORT),
        clock: Callable[[], float] = time.time,
    ):
        limits = config.limits
        self.config = config
        self.metrics = metrics or Metrics()
        self.peer_origins = peer_origins
        if peer_origins is None:
            self.peer_origins = [f"{o}:{PEER_PORT}" for i, o in enumerate(config.replicas) if i != index]
        self._peer_token = peer_token
        self._ca_file = tls_dir / "ca.crt"
        self._applied = threading.Event()
        self._stopping = threading.Event()
        self._notifiers: list[PeerNotifier] = []
        self._threads: list[threading.Thread] = []

        self.certificate = ServingCertificate(tls_dir, self.metrics)
        self.state = ReplicaState.load(data_dir / "state" / "replica-state.json")
        visibility.expect(self.state.incarnation, self.state.epochs)
        self.store = RepoStore(data_dir, self.state, limits, clock)
        self.store.reconcile()
        self.readers = ReaderRegistry(self.metrics)
        budget = DiskBudget(data_dir, limits)
        self._packs = PackCache(data_dir / "packs", budget, limits, self.metrics, clock)
        self.upstream = Upstream(config, self.metrics, upstream_origin, upstream_ca, clock)
        self.scheduler = FillScheduler(limits, self.metrics)
        self.publisher = Publisher(
            *(config, self.state, self.store, self.upstream, visibility, self.scheduler, budget, self.metrics),
            notify=self._notify,
            cancel_readers=self._end_repo,
            clock=clock,
        )
        self.collector = Collector(
            *(self.store, self.state, budget, limits, config, self._packs.evict, self.readers.active, self.metrics),
            clock,
        )
        self.poller = VisibilityPoller(
            visibility, limits.visibility_poll_interval_s, self._on_record, self.readers.cancel_all
        )
        admission = Admission(self.state, self.store, visibility, clock)
        # Short, for a socket path has at most 107 bytes.
        self._socket_dir = Path(tempfile.mkdtemp(prefix="goc-", dir="/tmp"))
        self.coordinator = PackCoordinator(
            self._socket_dir / "packs.sock", self._packs, lambda *view: admission.check(*view).git_dir
        )
        backend = GitBackend(limits, self.state, admission, self.readers, self.coordinator.hook_env)
        lookups = LookupService(config, self.state, self.store, visibility, self.publisher, self.metrics, clock)
        client = ClientApp(config, lookups, backend, self.metrics)
        peer = PeerApp(self.publisher, peer_token)
        tls = self.certificate.context
        self._client = Server(host, ports[0], ClientHandler, client, tls, limits.max_client_connections)
        self._peer = Server(host, ports[1], PeerHandler, peer, tls, MAX_INTERNAL_CONNECTIONS)
        self._ops = Server(host, ports[2], OpsHandler, self, None, MAX_INTERNAL_CONNECTIONS)

    @property
    def client_port(self) -> int:
        return self._client.port

    @property
    def peer_port(self) -> int:
        return self._peer.port

    @property
    def ops_port(self) -> int:
        return self._ops.port

    def start(self) -> None:
        self._notifiers = [
            PeerNotifier(origin, self._peer_token, self._ca_file, self.metrics) for origin in self.peer_origins
        ]
        for part in (*self._notifiers, self.upstream, self.coordinator, self.scheduler, self.poller):
            part.start()
        self._every(REFRESH_INTERVAL_S, self.publisher.refresh_due)
        self._every(self.config.limits.gc_interval_s, self.collector.run_once)
        self._every(TLS_INTERVAL_S, self.certificate.check)
        for server in (self._ops, self._peer, self._client):
            server.start()
        log.info("serving on ports %d, %d and %d", self.client_port, self.peer_port, self.ops_port)

    def stop(self, drain_s: float = 0.0) -> None:
        """Accept nothing more, give running requests `drain_s` to end, then end them and everything else."""
        if not self._client.drain(drain_s):
            log.warning("ending requests that run for over %.0f s", drain_s)
        self._client.disconnect()
        self._stopping.set()
        for server in (self._peer, self._ops):
            server.drain(0)
            server.disconnect()
        for thread in self._threads:
            thread.join(1)
        self.poller.stop()
        # Closing upstream first ends the fetches that the scheduler would wait for.
        for part in (self.upstream, self.scheduler, *self._notifiers, self.coordinator):
            part.close()
        shutil.rmtree(self._socket_dir)

    def ready(self) -> bool:
        """Whether the visibility record was applied to what the replica kept, can still be read, and
        the replica is not stopping."""
        return self._applied.is_set() and self.poller.healthy() and not self._client.draining

    def healthy(self) -> bool:
        return all(thread.is_alive() for thread in (self._client.thread, self._peer.thread, *self._threads))

    def _on_record(self, record: VisibilityRecord) -> None:
        self.publisher.on_record(record)
        self._applied.set()

    def _notify(self, repo_id: str, oid: str) -> None:
        for notifier in self._notifiers:
            notifier.notify(repo_id, oid)

    def _end_repo(self, name: str) -> None:
        self.readers.cancel_repo(name)
        with self.state.lock:
            repo_ids = [repo.repo_id for repo in self.state.repos.values() if repo.name == name]
        for repo_id in repo_ids:
            self._packs.drop_repo(repo_id)

    def _every(self, interval_s: float, step: Callable[[], None]) -> None:
        def run() -> None:
            while not self._stopping.wait(interval_s):
                try:
                    step()
                except Exception:
                    log.exception("%s failed", step.__qualname__)

        thread = threading.Thread(target=run, name=step.__name__, daemon=True)
        self._threads.append(thread)
        thread.start()


def main() -> int:
    logging.basicConfig(
        stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(levelname)s %(threadName)s %(message)s"
    )
    # A container may start with a soft limit of 1024 open files, fewer than the connections it serves.
    _, most = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (most, most))
    env = os.environ
    config = ServiceConfig.from_json(
        Path(env.get("GOC_SERVICE_CONFIG", "/etc/git-object-cache/service.json")).read_text()
    )
    index = int(env["POD_NAME"].rpartition("-")[2])
    metrics = Metrics()
    visibility = KubeVisibilityStore(
        *(KubeClient.in_cluster(timeout_s=KUBE_TIMEOUT_S), NAMESPACE, VISIBILITY_CONFIGMAP, replica_name(index)),
        hold_s=config.limits.withdrawal_hold_s,
        metrics=metrics,
    )
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    service = Service(
        config,
        index=index,
        data_dir=Path(env.get("GOC_DATA_DIR", "/data")),
        tls_dir=Path(env.get("GOC_TLS_DIR", "/etc/tls")),
        peer_token=Path(env.get("GOC_PEER_TOKEN_FILE", "/etc/peer/token")).read_text().strip(),
        visibility=visibility,
        metrics=metrics,
    )
    service.start()
    stopping.wait()
    service.stop(DRAIN_S)
    return 0


if __name__ == "__main__":
    sys.exit(main())
