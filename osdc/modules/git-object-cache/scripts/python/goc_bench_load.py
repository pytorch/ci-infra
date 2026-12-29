"""The parts of goc_bench.py: a replica, the Kubernetes API it uses, the jobs' requests, and usage samples."""

from __future__ import annotations

import concurrent.futures
import contextlib
import functools
import gzip
import http.client
import http.server
import json
import logging
import os
import re
import ssl
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import goc_disk
from goc_config import GENERATION_HEADER, NAMESPACE, PROFILE_MAIN, PROFILE_PIN, Root, ServiceConfig, replica_name
from goc_kube import KubeClient
from goc_metrics import PREFIX, Metrics
from goc_server import KUBE_TIMEOUT_S, VISIBILITY_CONFIGMAP, Service
from goc_visibility import KubeVisibilityStore

if TYPE_CHECKING:
    from collections.abc import Iterator

    from goc_fixtures import ServerTls

log = logging.getLogger("git-object-cache")

ROOT = Root("pt", "pytorch/pytorch")
READ_SIZE = 256 * 1024
SAMPLE_RE = re.compile(rf"^{PREFIX}(\w+)(?:\{{(.*)\}})? (\S+)$", re.MULTILINE)
REPLAYED_HEADERS = ("Git-Protocol", "Content-Type", "Content-Encoding")


class KubeStandIn(http.server.ThreadingHTTPServer):
    """The one ConfigMap of the visibility record, with the API's optimistic locking."""

    daemon_threads = True
    request_queue_size = 128

    def __init__(self, tls: ServerTls, latency_s: float):
        super().__init__(("127.0.0.1", 0), _KubeHandler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(tls.cert_file, tls.key_file)
        self.socket = context.wrap_socket(self.socket, server_side=True, do_handshake_on_connect=False)
        self.latency_s = latency_s
        self.lock = threading.Lock()
        self.configmap = {"metadata": {"name": VISIBILITY_CONFIGMAP, "uid": "bench", "resourceVersion": "1"}}
        self.requests = self.bytes = 0


class _KubeHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    wbufsize = -1
    disable_nagle_algorithm = True
    server: KubeStandIn

    def log_message(self, format: str, *args) -> None:
        log.debug("Kubernetes stand-in: " + format, *args)

    def do_GET(self) -> None:
        self._answer(200, self.server.configmap)

    def do_PUT(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        wanted = json.loads(body)
        with self.server.lock:
            version = self.server.configmap["metadata"]["resourceVersion"]
            current = wanted["metadata"]["resourceVersion"] == version
            if current:
                wanted["metadata"]["resourceVersion"] = str(int(version) + 1)
                self.server.configmap = wanted
        self._answer(*((200, wanted) if current else (409, {"reason": "Conflict"})), received=len(body))

    def _answer(self, status: int, answer: dict, received: int = 0) -> None:
        time.sleep(self.server.latency_s)
        body = json.dumps(answer).encode()
        with self.server.lock:
            self.server.requests += 1
            self.server.bytes += received + len(body)
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@dataclass(frozen=True)
class ReplicaSpec:
    index: int
    directory: Path
    tls_dir: Path
    kube: str
    github: str
    volume_bytes: int
    cpus: frozenset[int]


def replica(spec: ReplicaSpec, pipe) -> None:
    """One replica in this process: sends its ports, takes its peers' origins, and serves until told to stop."""
    if spec.cpus:
        os.sched_setaffinity(0, spec.cpus)
    spec.directory.mkdir(exist_ok=True)
    logging.basicConfig(filename=spec.directory / "log", level=logging.INFO)
    # The volume is the replica's own, of the size it has in the cluster.
    goc_disk._statvfs = lambda data: (spec.volume_bytes, spec.volume_bytes - goc_disk.area_bytes(data)["total"])
    (spec.directory / "token").write_text("bench")
    metrics = Metrics()
    kube = KubeClient(spec.kube, spec.directory / "token", spec.tls_dir / "ca.crt", KUBE_TIMEOUT_S)
    name = replica_name(spec.index)
    service = Service(
        ServiceConfig((ROOT,), ("https://git-a.bench", "https://git-b.bench")),
        index=spec.index,
        data_dir=spec.directory / "data",
        tls_dir=spec.tls_dir,
        peer_token="bench",  # noqa: S106
        visibility=KubeVisibilityStore(kube, NAMESPACE, VISIBILITY_CONFIGMAP, name, metrics=metrics),
        metrics=metrics,
        upstream_origin=spec.github,
        upstream_ca=spec.tls_dir / "ca.crt",
        host="127.0.0.1",
        ports=(0, 0, 0),
    )
    pipe.send((service.client_port, service.peer_port, service.ops_port))
    service.peer_origins = pipe.recv()
    service.start()
    pipe.recv()
    service.stop()


def scrape(port: int) -> Counter:
    """A replica's metrics: (name, labels) -> value."""
    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port)) as ops:
        ops.request("GET", "/metrics")
        text = ops.getresponse().read().decode()
    return Counter({(found[1], found[2] or ""): float(found[3]) for found in SAMPLE_RE.finditer(text)})


@dataclass(frozen=True)
class Head:
    """A commit that differs from the others of the benchmark by one file."""

    oid: str
    tree: str
    blob: str


@dataclass(frozen=True)
class Exchange:
    method: str
    operation: str
    headers: dict[str, str]
    body: bytes

    def plain(self) -> bytes:
        return gzip.decompress(self.body) if self.headers.get("Content-Encoding") == "gzip" else self.body

    def for_head(self, recorded: Head, head: Head) -> bytes:
        """The body as git would send it to check out `head` instead of `recorded`."""
        body = self.plain()
        for old, new in ((recorded.oid, head.oid), (recorded.tree, head.tree), (recorded.blob, head.blob)):
            body = body.replace(old.encode(), new.encode())
        return gzip.compress(body, 1) if "Content-Encoding" in self.headers else body


class Recorder(http.server.ThreadingHTTPServer):
    """Passes a git client's requests on to a replica. `sessions` holds those of each connection."""

    daemon_threads = True

    def __init__(self, port: int, trust: ssl.SSLContext):
        super().__init__(("127.0.0.1", 0), _RecorderHandler)
        self.sessions: list[list[Exchange]] = []
        self.connect = functools.partial(http.client.HTTPSConnection, "localhost", port, context=trust)


class _RecorderHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: Recorder

    def setup(self) -> None:
        super().setup()
        self.exchanges: list[Exchange] = []
        self.server.sessions.append(self.exchanges)

    def log_message(self, format: str, *args) -> None:
        log.debug("recorder: " + format, *args)

    def do_GET(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        headers = {name: self.headers[name] for name in REPLAYED_HEADERS if name in self.headers}
        self.exchanges.append(Exchange(self.command, self.path.partition(".git/")[2], headers, body))
        with contextlib.closing(self.server.connect()) as replica:
            generation = {GENERATION_HEADER: self.headers[GENERATION_HEADER]}
            replica.request(self.command, self.path, body or None, {**headers, **generation})
            answer = replica.getresponse()
            data = answer.read()
        self.send_response(answer.status)
        self.send_header("Content-Type", answer.headers["Content-Type"])
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_POST = do_GET


@dataclass(frozen=True)
class Checkout:
    """What a checkout of one commit asks for: (phase, requests) of each connection git made."""

    repo_id: str
    oid: str
    sessions: tuple[tuple[str, tuple[Exchange, ...]], ...]


@dataclass(frozen=True)
class Plan:
    ca_file: Path
    recorded: Head
    root: Checkout
    dependencies: tuple[Checkout, ...]


@dataclass(frozen=True)
class Job:
    start: float  # monotonic
    port: int
    head: Head
    submodules: bool


@dataclass
class JobResult:
    submodules: bool = False
    phases: Counter = field(default_factory=Counter)
    lookups: list[float] = field(default_factory=list)
    fills: list[float] = field(default_factory=list)
    received: Counter = field(default_factory=Counter)  # monotonic second -> bytes
    git_requests: int = 0
    errors: list[str] = field(default_factory=list)

    @contextlib.contextmanager
    def timed(self, phase: str) -> Iterator[None]:
        began = time.monotonic()
        try:
            yield
        finally:
            self.phases[phase] += time.monotonic() - began


class Client:
    """One job's requests to one replica."""

    def __init__(self, port: int, trust: ssl.SSLContext, result: JobResult):
        self._connect = functools.partial(http.client.HTTPSConnection, "localhost", port, context=trust, timeout=600)
        self._result = result

    def lookup(self, repo_id: str, oid: str, profile: str) -> dict:
        """The hit, once there is one."""
        began = time.monotonic()
        waited = False
        with contextlib.closing(self._connect()) as connection:
            while True:
                asked = time.monotonic()
                connection.request("GET", f"/v1/lookup/{repo_id}/{oid}?profile={profile}")
                answer = json.loads(connection.getresponse().read())
                self._result.lookups.append(time.monotonic() - asked)
                if answer["status"] == "hit":
                    if waited:
                        self._result.fills.append(time.monotonic() - began)
                    return answer
                if answer["status"] != "pending":
                    raise http.client.HTTPException(f"lookup of {repo_id} {oid}: {answer['status']}")
                waited = True
                time.sleep(answer["retryAfterMs"] / 1000)

    def replay(self, repo_id: str, handle: str, exchanges: tuple[Exchange, ...], bodies: list[bytes]) -> None:
        """Send one git process's requests, and throw the answers away."""
        buffer = memoryview(bytearray(READ_SIZE))
        with contextlib.closing(self._connect()) as connection:
            for exchange, body in zip(exchanges, bodies, strict=True):
                headers = {**exchange.headers, GENERATION_HEADER: handle}
                url = f"/v1/git/{repo_id}.git/{exchange.operation}"
                connection.request(exchange.method, url, body or None, headers)
                answer = connection.getresponse()
                while size := answer.readinto(buffer):
                    self._result.received[int(time.monotonic())] += size
                self._result.git_requests += 1
                if answer.status != 200:
                    raise http.client.HTTPException(f"{exchange.operation} of {repo_id}: HTTP {answer.status}")


def run_job(plan: Plan, job: Job) -> JobResult:
    """The root's checkout, then that of each submodule in turn."""
    result = JobResult(job.submodules)
    client = Client(job.port, ssl.create_default_context(cafile=str(plan.ca_file)), result)
    time.sleep(max(0.0, job.start - time.monotonic()))
    root = plan.root
    try:
        with result.timed("lookup and fill"):
            handle = client.lookup(root.repo_id, job.head.oid, PROFILE_MAIN)["generation"]
        for phase, exchanges in root.sessions:
            bodies = [exchange.for_head(plan.recorded, job.head) for exchange in exchanges]
            with result.timed(phase):
                client.replay(root.repo_id, handle, exchanges, bodies)
        for dep in plan.dependencies if job.submodules else ():
            with result.timed("submodules"):
                handle = client.lookup(dep.repo_id, dep.oid, PROFILE_PIN)["generation"]
                for _, exchanges in dep.sessions:
                    client.replay(dep.repo_id, handle, exchanges, [exchange.body for exchange in exchanges])
    except (OSError, http.client.HTTPException) as exc:
        log.exception("a job failed")
        result.errors.append(f"{type(exc).__name__}: {exc}")
    return result


def run_jobs(plan: Plan, jobs: list[Job]) -> list[JobResult]:
    with concurrent.futures.ThreadPoolExecutor(max(1, len(jobs))) as threads:
        return list(threads.map(functools.partial(run_job, plan), jobs))


@dataclass(frozen=True)
class Usage:
    """Of a process and its descendants. `cpu` includes those that ended, `own` is the process alone."""

    cpu: float
    own: float
    rss: int
    anonymous: int


def usage(pid: int) -> Usage:
    tick, page = os.sysconf("SC_CLK_TCK"), os.sysconf("SC_PAGE_SIZE")
    ticks, children = {}, defaultdict(list)
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            with contextlib.suppress(OSError):  # it ended meanwhile
                fields = (entry / "stat").read_text().rpartition(")")[2].split()
                ticks[int(entry.name)] = [int(field) for field in fields[11:15]]
                children[int(fields[1])].append(int(entry.name))
    tree, rss, anonymous = [pid], 0, 0
    for member in tree:
        tree += children[member]
        with contextlib.suppress(OSError):
            _, resident, shared = (int(n) * page for n in Path(f"/proc/{member}/statm").read_text().split()[:3])
            rss, anonymous = rss + resident, anonymous + resident - shared
    return Usage(sum(sum(ticks[member]) for member in tree) / tick, sum(ticks[pid][:2]) / tick, rss, anonymous)


class Sampler(threading.Thread):
    """Samples the usage of processes at an interval until stopped."""

    def __init__(self, pids: list[int], interval_s: float):
        super().__init__(daemon=True)
        self._pids, self._interval_s = pids, interval_s
        self._stopping = threading.Event()
        self.samples: list[tuple[float, list[Usage]]] = []

    def run(self) -> None:
        last = False
        while not last:
            last = self._stopping.wait(self._interval_s if self.samples else 0)
            self.samples.append((time.monotonic(), [usage(pid) for pid in self._pids]))

    def stop(self) -> None:
        self._stopping.set()
        self.join()

    def summary(self, which: int) -> dict[str, float]:
        times = [at for at, _ in self.samples]
        seen = [usages[which] for _, usages in self.samples]
        rates = [
            (seen[i].cpu - seen[i - 1].cpu) / (times[i] - times[i - 1])
            for i in range(1, len(seen))
            if times[i] - times[i - 1] >= self._interval_s / 2
        ]
        elapsed = times[-1] - times[0]
        return {
            "CPU cores, average": (seen[-1].cpu - seen[0].cpu) / elapsed,
            "CPU cores, peak second": max(rates, default=0.0),
            "CPU s": seen[-1].cpu - seen[0].cpu,
            "CPU cores, server process alone": (seen[-1].own - seen[0].own) / elapsed,
            "memory peak GiB, resident": max(use.rss for use in seen) / 1024**3,
            "memory peak GiB, anonymous": max(use.anonymous for use in seen) / 1024**3,
        }
