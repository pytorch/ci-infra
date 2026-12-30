"""The whole service as production runs it, used by real git through a client that knows only the v1 contract.

Two replicas share a visibility record and certificates in an in-memory Kubernetes API. Each has a
GitHub of its own, and so have the clients that go direct, so every upstream request has one origin.
"""

from __future__ import annotations

import base64
import copy
import functools
import itertools
import json
import logging
import os
import posixpath
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

import goc_server
import pytest
import test_goc_backend
from cryptography import x509
from goc_certs import DAY_S
from goc_config import (
    GENERATION_HEADER,
    NAMESPACE,
    Limits,
    Root,
    ServiceConfig,
    dependency_repo_id,
    normalize_name,
    replica_name,
)
from goc_fixtures import FakeGitHub, RepoBuilder, make_tls
from goc_git import config_env, git_env, run_git
from goc_kube import KubeConflict, KubeNotFound
from goc_metrics import Metrics
from goc_pki import CA_SECRET, PUBLIC_CONFIG, TLS_SECRET, Issuer
from goc_refs import MAIN_REF
from goc_server import VISIBILITY_CONFIGMAP, Service
from goc_visibility import KubeVisibilityStore
from jsonschema import Draft202012Validator
from test_goc_backend import NAME
from test_goc_http import pkt, want
from test_goc_server import metric, open_url

SCHEMA = Draft202012Validator(
    json.loads((Path(__file__).parents[2] / "fixtures" / "v1" / "schema_v1.json").read_text())
)
TOKEN = "the-peer-token"  # noqa: S105
BUDGET_S = 15.0
DIRECT = "direct"
GITHUB = "https://github.com/"
TREELESS = ("--filter=tree:0",)
# Below the range that connections get theirs from.
CLIENT_PORT, PEER_PORT = 28443, 28444

wait_until = functools.partial(test_goc_backend.wait_until, timeout_s=60)


class Clock:
    """The real time, ahead by what the test added."""

    def __init__(self):
        self.ahead = 0.0

    def __call__(self) -> float:
        return time.time() + self.ahead


class Kube:
    """The API server's objects. Every update must name the version it replaces."""

    def __init__(self):
        self.objects: dict[str, dict] = {}
        self._versions = itertools.count(1)
        self._lock = threading.Lock()

    def request(self, method: str, path: str, body: dict | None = None) -> dict:
        with self._lock:
            if method == "POST":
                path = f"{path}/{body['metadata']['name']}"
                if path in self.objects:
                    raise KubeConflict(path, 409)
                body["metadata"]["uid"] = str(uuid.uuid4())
            elif path not in self.objects:
                raise KubeNotFound(path, 404)
            if method == "PUT":
                version = self.objects[path]["metadata"]["resourceVersion"]
                if version != body["metadata"]["resourceVersion"]:
                    raise KubeConflict(path, 409)
            if body:
                self.objects[path] = json.loads(json.dumps(body))
                self.objects[path]["metadata"]["resourceVersion"] = str(next(self._versions))
            return copy.deepcopy(self.objects[path])


def mount(target: Path, files: dict[str, bytes]) -> None:
    """Swap all files at once, as the kubelet does for a mounted ConfigMap or Secret."""
    target.mkdir(exist_ok=True)
    version = target / f"..{uuid.uuid4().hex}"
    version.mkdir()
    for name, content in files.items():
        (version / name).write_bytes(content)
        if not (target / name).is_symlink():
            (target / name).symlink_to(f"..data/{name}")
    (target / "..new").symlink_to(version.name)
    os.replace(target / "..new", target / "..data")


class Cluster:
    """Everything around the replicas, and the replicas a test starts."""

    def __init__(self, root: Path, issued_at=time.time, **limits):
        self.root = root
        self.clock = Clock()
        self.repos: dict[str, RepoBuilder] = {}
        tls = make_tls(root / "github-tls")
        self.github = [FakeGitHub(root / "github", tls) for _ in range(3)]
        for github in self.github:
            github.start()
        self.github_ca = tls.ca_file
        # An address per live process and replica, so that a replica keeps its origin when it restarts.
        pid = os.getpid()
        self.addresses = [f"127.{pid >> 14}.{pid >> 6 & 255}.{(pid & 63) << 2 | index}" for index in range(3)]
        self.hosts = [f"{replica_name(index)}.{NAMESPACE}.svc" for index in range(2)]
        self.names = dict(zip(self.hosts, self.addresses, strict=False))
        self.patch = pytest.MonkeyPatch()
        self.patch.setattr(goc_server, "REFRESH_INTERVAL_S", 0.05)
        self.patch.setattr(goc_server, "TLS_INTERVAL_S", 0.05)
        resolve = socket.getaddrinfo
        self.patch.setattr(
            socket, "getaddrinfo", lambda host, *args, **kwargs: resolve(self.names.get(host, host), *args, **kwargs)
        )
        fast = {"visibility_poll_interval_s": 0.05, "min_free_bytes": 1, "min_free_ratio": 0.001}
        origins = tuple(f"https://{host}:{CLIENT_PORT}" for host in self.hosts)
        self.config = ServiceConfig((Root("pt", NAME),), origins, limits=Limits(**{**fast, **limits}))
        self.kube = Kube()
        self.create_record()
        for ref in (CA_SECRET, TLS_SECRET, PUBLIC_CONFIG):  # deploy.sh creates them, empty
            metadata = {"name": ref.name, "namespace": ref.namespace}
            body = {"apiVersion": "v1", "kind": ref.kind, "metadata": metadata}
            self.kube.request("POST", ref.path.rpartition("/")[0], body)
        self.issuer = Issuer(self.kube, self.config, issued_at)
        self.issue()
        self.services: dict[int, Service] = {}

    def create_record(self) -> None:
        metadata = {"name": VISIBILITY_CONFIGMAP, "namespace": NAMESPACE}
        collection = f"/api/v1/namespaces/{NAMESPACE}/configmaps"
        self.kube.request("POST", collection, {"kind": "ConfigMap", "metadata": metadata})
        self.record_path = f"{collection}/{VISIBILITY_CONFIGMAP}"

    def mount_client(self) -> None:
        public = self.kube.request("GET", PUBLIC_CONFIG.path)["data"]
        mount(self.root / "client", {name: text.encode() for name, text in public.items()})

    def mount_server(self, index: int) -> None:
        secret = self.kube.request("GET", TLS_SECRET.path)["data"]
        mount(self.root / f"tls-{index}", {name: base64.b64decode(text) for name, text in secret.items()})

    def repo(self, name: str = NAME) -> RepoBuilder:
        if name not in self.repos:
            self.repos[name] = RepoBuilder(self.root / "github", name)
        return self.repos[name]

    def start(self, index: int) -> Service:
        """A replica on its volume, once it is ready."""
        metrics = Metrics()
        limits = self.config.limits
        service = Service(
            self.config,
            index=index,
            data_dir=self.root / f"data-{index}",
            tls_dir=self.root / f"tls-{index}",
            peer_token=TOKEN,
            visibility=KubeVisibilityStore(
                *(self.kube, NAMESPACE, VISIBILITY_CONFIGMAP, replica_name(index), self.clock),
                hold_s=limits.withdrawal_hold_s,
                metrics=metrics,
            ),
            metrics=metrics,
            upstream_origin=self.github[index].origin,
            upstream_ca=self.github_ca,
            peer_origins=[f"https://{self.hosts[1 - index]}:{PEER_PORT}"],
            host=self.addresses[index],
            ports=(CLIENT_PORT, PEER_PORT, 0),
            clock=self.clock,
        )
        self.services[index] = service
        service.start()
        wait_until(service.ready)
        return service

    def warm(self) -> tuple[Service, Service]:
        """Both replicas, holding the root's main and its dependencies."""
        pair = self.start(0), self.start(1)
        self.settle()
        return pair

    def settle(self) -> None:
        """Wait until every replica holds upstream's main, and has nothing left to fetch."""
        main = self.repo().oid(MAIN_REF)
        for service in self.services.values():
            wait_until(lambda service=service: published_main(service) == main and idle(service))

    def refresh(self, wait: bool = True) -> None:
        """Make the root's refs due for a refresh."""
        self.clock.ahead += self.config.limits.min_refresh_interval_s + 1
        if wait:
            self.settle()

    def issue(self) -> None:
        """Issue the certificates that are due, and mount them everywhere."""
        self.issuer.reconcile()
        self.mount_client()
        for index in range(2):
            self.mount_server(index)

    def stop(self, index: int) -> None:
        self.services.pop(index).stop()

    def cut_off(self) -> None:
        """GitHub is gone, for the replicas and for the clients."""
        while self.github:
            self.github.pop().close()

    def cut_off_replicas(self) -> None:
        for github in self.github[:2]:
            github.close()

    def fail(self, name: str = NAME, **fault) -> None:
        for github in self.github[:2]:
            github.fail(name, **fault)

    def recover(self, name: str = NAME) -> None:
        for github in self.github[:2]:
            github.recover(name)

    def upstream_requests(self, index: int) -> int:
        """All that the replica ever sent to GitHub, answered or not."""
        family = self.services[index].metrics.upstream_requests.collect()[0]
        return sum(sample.value for sample in family.samples if sample.name.endswith("_total"))

    def __enter__(self) -> Cluster:
        return self

    def __exit__(self, *_) -> None:
        # GitHub first: a fill it holds up would hold up its replica's end.
        self.cut_off()
        for index in list(self.services):
            self.stop(index)
        self.patch.undo()


def published_main(service: Service) -> str | None:
    with service.state.lock:
        repo = service.state.repos.get("pt")
        return repo.main.oid if repo and repo.main else None


def idle(service: Service) -> bool:
    scheduler = service.scheduler
    with scheduler._changed:
        return not scheduler._queued and not scheduler._running


class Client:
    """A job's checkout: from the replicas in order while one has the commit, else straight from GitHub.

    `speed` is how much faster than real time it lives. `served` says who served each checkout.
    """

    def __init__(self, cluster: Cluster, *, first: int = 0, speed: float = 1.0):
        self.cluster = cluster
        self.speed = speed
        self.waited = 0.0
        self.served: list[tuple[str, str]] = []
        self.answers: list[dict] = []
        self.errors: list[str] = []
        self.ids: dict[str, str] = {}
        self.replicas: list[str] = []
        self.version = "v1"
        self.ca = cluster.root / f"ca-{uuid.uuid4().hex}.pem"
        self.ca.write_bytes((cluster.root / "client" / "ca.pem").read_bytes())
        self.trust = ssl.create_default_context(cafile=str(self.ca))
        config = json.loads((cluster.root / "client" / "config.json").read_text())
        if config["version"] == 1:
            SCHEMA.validate(config)
            self.replicas = config["replicas"][first:] + config["replicas"][:first]
            self._learn(config["roots"])

    def _learn(self, repos: list[dict]) -> None:
        for repo in repos:
            for name in (repo["name"], *repo["aliases"]):
                self.ids[normalize_name(name)] = repo["repoId"]

    def ask(self, origin: str, repo_id: str, oid: str, profile: str = "pin") -> dict | None:
        """One replica's answer. None: it gave none that the contract allows."""
        try:
            with open_url(f"{origin}/{self.version}/lookup/{repo_id}/{oid}?profile={profile}", self.trust) as response:
                answer = json.load(response)
        except OSError as exc:
            self.errors.append(str(exc))
            return None
        SCHEMA.validate(answer)
        assert (answer["repoId"], answer["oid"], answer["profile"]) == (repo_id, oid, profile)
        self.answers.append(answer)
        self._learn(answer["dependencies"])
        return answer

    def find(self, repo_id: str, oid: str, profile: str = "pin", failed: tuple[str, ...] = ()):
        """The first replica with a hit, and the hit. All waits for pending fills share one budget."""
        asked = [origin for origin in self.replicas if origin not in failed]
        while asked:
            pending = {}
            for origin in asked:
                answer = self.ask(origin, repo_id, oid, profile)
                if answer and answer["status"] == "hit":
                    return origin, answer
                if answer and answer["status"] == "pending":
                    pending[origin] = answer["retryAfterMs"] / 1000
            if not pending or self.waited >= BUDGET_S:
                return None
            pause = min(BUDGET_S - self.waited, *pending.values())
            time.sleep(pause / self.speed)
            self.waited += pause
            asked = list(pending)
        return None

    def settings(self, origin: str, repo_id: str, handle: str, name: str = "") -> dict[str, str]:
        """The git configuration that sends requests for `name` to one generation at one replica."""
        mirror = f"{origin}/v1/git/{repo_id}.git"
        url = urlsplit(origin)
        return {
            f"url.{mirror}.insteadOf": self.upstream(name),
            f"http.{mirror}.extraHeader": f"{GENERATION_HEADER}: {handle}",
            f"http.{origin}.sslCAInfo": str(self.ca),
            "http.curloptResolve": f"{url.hostname}:{url.port}:{self.cluster.names[url.hostname]}",
        }

    def upstream(self, name: str) -> str:
        return f"{self.cluster.github[-1].origin}/{name}.git" if self.cluster.github else f"{GITHUB}{name}.git"

    def command(self, settings: dict[str, str], *args: str) -> tuple[list[str], dict[str, str]]:
        trusted = {"http.sslCAInfo": str(self.cluster.github_ca), "advice.detachedHead": "false"}
        return ["git", *args], git_env(**config_env(trusted | settings))

    def git(self, cwd: Path, settings: dict[str, str], *args: str) -> subprocess.CompletedProcess:
        command, env = self.command(settings, *args)
        done = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, check=False, timeout=120)
        if done.returncode:
            self.errors.append(done.stderr)
        return done

    def read(self, origin: str, repo_id: str, handle: str, *refs: str) -> dict[str, str] | None:
        """The refs of one generation. None when git fails."""
        url = f"{origin}/v1/git/{repo_id}.git"
        listed = self.git(self.cluster.root, self.settings(origin, repo_id, handle), "ls-remote", url, *refs)
        return None if listed.returncode else {ref: oid for oid, ref in map(str.split, listed.stdout.splitlines())}

    def checkout(self, work: Path, oid: str, name: str = NAME) -> None:
        """Check a commit out, and every submodule below it at its pin."""
        self.materialise(work, oid, name)
        for path, url in submodule_urls(work):
            link = run_git(work / ".git", "ls-files", "--stage", "--", path)
            self.checkout(work / path, link.split()[1].decode(), resolved(url, name))

    def materialise(self, work: Path, oid: str, name: str = NAME, profile: str = "pin", options=TREELESS) -> None:
        """Check out one repository. Whatever a replica does wrong, the next one or GitHub makes good."""
        work.mkdir(parents=True, exist_ok=True)
        run_git(None, "init", "--quiet", str(work))
        run_git(work / ".git", "remote", "add", "origin", self.upstream(name))
        failed = ()
        repo_id = self.ids.get(name.lower())
        while repo_id and (found := self.find(repo_id, oid, profile, failed)):
            origin, hit = found
            refs = [oid]
            if hit["main"]:
                refs.append("+refs/heads/main:refs/remotes/origin/main")
            if hit["tagsComplete"]:
                refs.append("+refs/tags/*:refs/tags/*")
            if self._git_checkout(work, self.settings(origin, repo_id, hit["generation"], name), refs, options):
                self.served.append((name, origin))
                return
            failed += (origin,)
        assert self._git_checkout(work, {}, [oid], options), self.errors
        self.served.append((name, DIRECT))

    def _git_checkout(self, work: Path, settings: dict[str, str], refs: list[str], options: tuple[str, ...]) -> bool:
        steps = ("fetch", "--quiet", *options, "origin", *refs), ("checkout", "--quiet", "--detach", refs[0])
        return all(self.git(work, settings, *step).returncode == 0 for step in steps)


def submodule_urls(work: Path) -> list[tuple[str, str]]:
    if not (work / ".gitmodules").is_file():
        return []
    listed = run_git(None, "config", "--file", str(work / ".gitmodules"), "--list").decode().splitlines()
    values = dict(line.split("=", 1) for line in listed)
    return [(values[key], values[key[:-4] + "url"]) for key in values if key.endswith(".path")]


def resolved(url: str, parent: str) -> str:
    if url.startswith("."):
        url = GITHUB + posixpath.normpath(posixpath.join(parent, url))
    return url.removeprefix(GITHUB).removesuffix(".git")


def files(work: Path) -> dict[str, bytes]:
    """What is checked out below `work`."""
    found = {path.relative_to(work).as_posix(): path for path in work.rglob("*") if path.is_file()}
    return {name: path.read_bytes() for name, path in found.items() if ".git" not in name}


def own_files(everything: dict[str, bytes]) -> dict[str, bytes]:
    """The files of the root itself."""
    return {name: data for name, data in everything.items() if not name.startswith("third_party/")}


def commit_graph(cluster: Cluster, root_files: dict[str, bytes]) -> tuple[str, dict[str, bytes]]:
    """A main with submodules three levels deep, and all the files of its recursive checkout."""
    delta = cluster.repo("delta/delta").commit({"d.txt": b"delta\n"})
    vendored = {"vendor/delta": ("https://github.com/Delta/DELTA", delta)}
    gamma = cluster.repo("alpha-org/gamma").commit({"g.txt": b"gamma\n"}, submodules=vendored)
    alpha = cluster.repo("alpha-org/alpha")
    old = alpha.commit({"a.txt": b"old\n"})
    new = alpha.commit({"a.txt": b"new\n"}, submodules={"deps/gamma": ("../Gamma.git", gamma)})
    sibling = cluster.repo("pytorch/sibling").commit({"s.txt": b"sibling\n"})
    links = {
        "third_party/alpha": ("https://github.com/Alpha-Org/Alpha.git", new),
        "third_party/alpha-old": ("https://github.com/alpha-org/alpha", old),
        "third_party/sibling": ("../sibling.git", sibling),
    }
    main = cluster.repo().commit(root_files, submodules=links)
    below = {
        "third_party/alpha/a.txt": b"new\n",
        "third_party/alpha/deps/gamma/g.txt": b"gamma\n",
        "third_party/alpha/deps/gamma/vendor/delta/d.txt": b"delta\n",
        "third_party/alpha-old/a.txt": b"old\n",
        "third_party/sibling/s.txt": b"sibling\n",
    }
    return main, root_files | below


@pytest.fixture
def cluster(tmp_path):
    with Cluster(tmp_path) as cluster:
        yield cluster


class TestUpstreamCutOff:
    """Both replicas are warm, and GitHub is gone."""

    @pytest.fixture(scope="class")
    def warm(self, tmp_path_factory):
        with Cluster(tmp_path_factory.mktemp("warm"), min_refresh_interval_s=3600) as cluster:
            sources = {f"src/{n % 40}/file{n}.c": b"int f%d;\n" % n for n in range(1700)}
            first = cluster.repo().commit({"README": b"first\n"})
            cluster.main, cluster.files = commit_graph(cluster, sources | {"README": b"second\n"})
            cluster.repo().tag("v1.0", first)
            cluster.warm()
            cluster.cut_off()
            yield cluster

    @pytest.fixture
    def offline(self, warm):
        """The warm cluster. Fails when the test made a replica ask GitHub for anything."""
        before = [warm.upstream_requests(index) for index in range(2)]
        yield warm
        assert [warm.upstream_requests(index) for index in range(2)] == before

    def test_treeless_with_submodules(self, offline, tmp_path):
        client = Client(offline)
        service = offline.services[0]
        packed = {phase: packs(service, phase) for phase in ("history", "tree", "blob")}
        client.checkout(tmp_path / "work", offline.main)
        assert files(tmp_path / "work") == offline.files
        assert Counter(by for _, by in client.served) == {client.replicas[0]: 6}
        # One request each for the root and its five submodules: all 1,701 files of the root came in one.
        assert {phase: packs(service, phase) - count for phase, count in packed.items()} == {
            "history": 6,
            "tree": 6,
            "blob": 6,
        }

    @pytest.mark.parametrize(
        "options", [("--filter=blob:none",), ("--depth=1",), ()], ids=["blobless", "shallow", "full"]
    )
    def test_other_fetches(self, offline, tmp_path, options):
        client = Client(offline, first=1)
        client.materialise(tmp_path, offline.main, options=options)
        assert files(tmp_path) == own_files(offline.files)
        assert client.served == [(NAME, client.replicas[0])]
        depth = run_git(tmp_path / ".git", "rev-list", "--count", "HEAD")
        assert int(depth) == (1 if "--depth=1" in options else 2)

    def test_native_clone(self, offline, tmp_path):
        client = Client(offline)
        origin, hit = client.find("pt", offline.main)
        settings = client.settings(origin, "pt", hit["generation"])
        command, env = client.command(settings, "clone", f"{origin}/v1/git/pt.git", "work")
        done = subprocess.run(
            command, cwd=tmp_path, env={**env, "GIT_TRACE_PACKET": "1"}, capture_output=True, text=True, check=False
        )
        assert done.returncode == 0, done.stderr
        assert "< version 2" in done.stderr
        assert run_git(tmp_path / "work" / ".git", "rev-parse", "HEAD", "v1.0^{}").split()[0].decode() == offline.main
        assert files(tmp_path / "work") == own_files(offline.files)


def packs(service: Service, phase: str) -> float:
    outcomes = ("hit", "miss", "coalesced", "bypass")
    return sum(metric(service, "pack_requests_total", phase=phase, outcome=outcome) for outcome in outcomes)


class TestMovingRefs:
    def test_a_generation_keeps_its_refs_and_objects(self, cluster, tmp_path):
        repo = cluster.repo()
        first = repo.commit({"README": b"one\n"})
        repo.tag("v1.0", first, annotated=False)
        cluster.warm()
        client = Client(cluster)
        origin, old = client.find("pt", first, "pin-main")
        second = repo.commit({"README": b"two\n"})
        repo.tag("v1.0", second, annotated=False)
        cluster.refresh()

        def refs(hit: dict) -> set[str]:
            return set(client.read(origin, "pt", hit["generation"], "HEAD", MAIN_REF, "refs/tags/v1.0").values())

        assert refs(old) == {first}
        run_git(None, "init", "--quiet", str(tmp_path))
        settings = client.settings(origin, "pt", old["generation"])
        assert client.git(tmp_path, settings, "fetch", f"{origin}/v1/git/pt.git", second).returncode
        assert "not our ref" in client.errors.pop()

        _, new = client.find("pt", first, "pin-main")
        assert (old["main"]["oid"], new["main"]["oid"]) == (first, second)
        assert refs(new) == {second}

    def test_every_tag_when_asked_for(self, cluster, tmp_path):
        main = cluster.repo().commit({"README": b"one\n"})
        cluster.repo().tag("trunk/1", main)
        cluster.warm()
        client = Client(cluster)
        wait_until(lambda: client.ask(client.replicas[0], "pt", main, "pin-main-tags")["status"] == "hit")
        client.materialise(tmp_path, main, profile="pin-main-tags")
        assert client.served == [(NAME, client.replicas[0])]
        resolved = run_git(tmp_path / ".git", "rev-parse", "origin/main", "trunk/1^{}").decode().split()
        assert resolved == [main, main]


def test_a_burst_on_an_unseen_commit(cluster, tmp_path):
    main = cluster.repo().commit({f"file{n}": b"%d\n" % n for n in range(50)})
    pair = cluster.warm()
    change = cluster.repo().commit({"file0": b"changed\n"}, ref="refs/pull/1/head", parent=main)
    before = [github.count(NAME, "upload-pack") for github in cluster.github]
    clients = [Client(cluster, first=n % 2) for n in range(20)]
    with ThreadPoolExecutor(len(clients)) as pool:
        list(pool.map(lambda n: clients[n].checkout(tmp_path / f"work{n}", change), range(len(clients))))
    late = [Client(cluster, first=first) for first in range(2)]
    for client in late:
        client.checkout(tmp_path / f"late{len(clients)}", change)
        clients.append(client)
    after = [github.count(NAME, "upload-pack") for github in cluster.github]
    assert [now - then for now, then in zip(after, before, strict=True)] == [1, 1, 0]
    assert {path.read_bytes() for path in tmp_path.glob("*/file0")} == {b"changed\n"}
    served = Counter(by for client in clients for _, by in client.served)
    assert served.total() == len(clients)
    assert [client.served for client in late] == [[(NAME, origin)] for origin in cluster.config.replicas]
    for service, origin in zip(pair, cluster.config.replicas, strict=True):
        for phase in ("history", "tree", "blob"):
            built, bypassed = (
                metric(service, "pack_requests_total", phase=phase, outcome=outcome) for outcome in ("miss", "bypass")
            )
            assert (built, bypassed, packs(service, phase)) == (1, 0, served[origin])


def test_certificate_rotation_under_load(tmp_path):
    """Pods mount the new bundle up to one overlap late, and one replica the new certificate later than the other."""
    issuing = Clock()
    issuing.ahead = -92.5 * DAY_S
    done = threading.Event()
    rounds = [0, 0]
    with Cluster(tmp_path, issued_at=issuing) as cluster:
        # The first certificate has expired by now: this is the one it was renewed with.
        issuing.ahead += 89 * DAY_S
        cluster.issue()
        main = cluster.repo().commit({"README": b"one\n"})
        pair = cluster.warm()
        clients = [Client(cluster), Client(cluster)]
        everyone = list(clients)

        def load(which: int) -> None:
            while not done.is_set():
                client = clients[which]
                for origin in client.replicas:
                    hit = client.ask(origin, "pt", main)
                    client.read(origin, "pt", hit["generation"] if hit else "none")
                rounds[which] += 1

        def meet_the_load() -> None:
            seen = list(rounds)
            wait_until(lambda: all(now >= then + 2 for now, then in zip(rounds, seen, strict=True)))

        with ThreadPoolExecutor(2) as pool:
            running = [pool.submit(load, which) for which in range(2)]
            try:
                issuers = [served_issuer(cluster, 0)]
                for days in (1.1, 1.1, 1.1):
                    issuing.ahead += days * DAY_S
                    cluster.issuer.reconcile()
                    cluster.mount_client()
                    clients[:] = clients[1], Client(cluster)
                    everyone.append(clients[1])
                    # The client that left still ends the round it is in.
                    meet_the_load()
                    for index, service in enumerate(pair):
                        cluster.mount_server(index)
                        mounted = (cluster.root / f"tls-{index}" / "tls.crt").read_text()
                        wait_until(lambda index=index, mounted=mounted: served_certificate(cluster, index) == mounted)
                        meet_the_load()
                        change = cluster.repo().commit({"README": b"%f" % issuing.ahead}, ref="refs/pull/1/head")
                        told = metric(service, "peer_notifications_total", outcome="sent")
                        clients[1].ask(cluster.config.replicas[index], "pt", change)
                        wait_until(
                            lambda service=service, told=told: (
                                metric(service, "peer_notifications_total", outcome="sent") == told + 1
                            )
                        )
                    issuers.append(served_issuer(cluster, 0))
            finally:
                done.set()
            for thread in running:
                thread.result()
        assert [len(set(issuers[:2])), len(set(issuers[1:3])), len(set(issuers[2:]))] == [1, 2, 1]
        assert [client.ca.read_bytes().count(b"BEGIN CERTIFICATE") for client in everyone] == [1, 1, 2, 2, 1]
        assert [client.errors for client in everyone] == [[]] * 5


def served_certificate(cluster: Cluster, index: int) -> str:
    return ssl.get_server_certificate((cluster.addresses[index], CLIENT_PORT))


def served_issuer(cluster: Cluster, index: int) -> x509.Name:
    return x509.load_pem_x509_certificate(served_certificate(cluster, index).encode()).issuer


def test_a_pull_request_registers_nothing(cluster, tmp_path):
    main, _ = commit_graph(cluster, {"README": b"one\n"})
    evil = cluster.repo("evil/new").commit({"e.txt": b"evil\n"})
    cluster.warm()
    newer = cluster.repo("alpha-org/alpha").commit({"a.txt": b"newer\n"}, submodules={})
    client = Client(cluster)
    known = client.ask(client.replicas[0], "pt", main)["dependencies"]
    links = {
        "third_party/alpha": ("https://github.com/alpha-org/alpha", newer),
        "third_party/new": ("https://github.com/evil/new", evil),
    }
    change = cluster.repo().commit({}, ref="refs/pull/1/head", parent=main, submodules=links)
    client.checkout(tmp_path / "work", change)
    assert files(tmp_path / "work")["third_party/new/e.txt"] == b"evil\n"
    direct = [(name, by == DIRECT) for name, by in client.served]
    assert direct == [(NAME, False), ("alpha-org/alpha", False), ("evil/new", True)]

    urls = (
        "https://user:secret@github.com/evil/new",
        "https://github.com.evil.example/evil/new",
        "git@github.com:evil/new.git",
        "../../../evil/new",
        "file:///etc",
        "ext::sh -c id",
    )
    hostile = {f"third_party/{n}": (url, evil) for n, url in enumerate(urls)}
    attack = cluster.repo().commit({}, ref="refs/pull/2/head", parent=main, submodules=hostile)
    assert client.find("pt", attack)
    cluster.settle()
    for index, origin in enumerate(client.replicas):
        assert client.ask(origin, dependency_repo_id("evil/new"), evil)["status"] == "miss"
        listed = client.ask(origin, "pt", attack)["dependencies"]
        assert {dep["name"] for dep in listed} == {dep["name"] for dep in known}
        assert "evil/new" not in {request.name for request in cluster.github[index].requests}


class TestDirectFallback:
    @pytest.fixture
    def main(self, cluster):
        main = cluster.repo().commit({"README": b"one\n"})
        cluster.warm()
        return main

    def test_a_config_of_another_version(self, cluster, main, tmp_path):
        mounted = cluster.root / "client"
        config = json.loads((mounted / "config.json").read_text()) | {"version": 2}
        mount(mounted, {"config.json": json.dumps(config).encode(), "ca.pem": (mounted / "ca.pem").read_bytes()})
        client = Client(cluster)
        client.checkout(tmp_path / "work", main)
        assert (client.served, client.answers, client.errors) == ([(NAME, DIRECT)], [], [])

    def test_a_service_without_the_clients_version(self, cluster, main, tmp_path):
        client = Client(cluster)
        client.version = "v2"
        client.checkout(tmp_path / "work", main)
        assert client.served == [(NAME, DIRECT)]
        assert len(client.errors) == 2
        assert all("404" in error for error in client.errors)

    def test_a_git_error_inside_http_200(self, cluster, main, tmp_path):
        client = Client(cluster)
        without_the_change = client.find("pt", main)
        change = cluster.repo().commit({"README": b"two\n"}, ref="refs/pull/1/head", parent=main)
        client.find = lambda *asked: None if asked[-1] else without_the_change
        client.checkout(tmp_path / "work", change)
        assert client.served == [(NAME, DIRECT)]
        assert files(tmp_path / "work") == {"README": b"two\n"}
        assert "not our ref" in client.errors[0]
        assert metric(cluster.services[0], "git_requests_total", repo="pt", op="upload-pack", outcome="git_error") == 1


def test_nothing_secret_leaves_the_service(cluster, tmp_path, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    main = cluster.repo().commit({"README": b"one\n"})
    pair = cluster.warm()
    change = cluster.repo().commit({"README": b"two\n"}, ref="refs/pull/1/head", parent=main)
    client = Client(cluster)
    client.checkout(tmp_path / "work", change)
    _, hit = client.find("pt", change)
    mark = "do-not-repeat-this"
    secrets = {"Authorization": f"Bearer {mark}", "Cookie": mark}
    headers = secrets | {"Git-Protocol": "version=2", GENERATION_HEADER: hit["generation"]}
    bodies = [want(change), pkt(b"command=fetch") + b"0001" + pkt(f"{mark}\n".encode()) + b"0000", mark.encode()]
    said = []
    for port, path, kind in (
        (CLIENT_PORT, "/v1/git/pt.git/git-upload-pack", "application/x-git-upload-pack-request"),
        (PEER_PORT, "/v1/internal/warm", "application/json"),
    ):
        for body in bodies:
            url = f"https://{cluster.hosts[0]}:{port}{path}"
            said.append(answer_to(url, client.trust, data=body, headers={**headers, "Content-Type": kind}))
    cluster.fail(status=500)
    cluster.refresh(wait=False)
    wait_until(lambda: "upstream failed" in caplog.text)
    said += [json.dumps(client.answers), json.dumps(cluster.kube.objects[PUBLIC_CONFIG.path])]
    said += [service.metrics.render().decode() for service in pair]
    output = capfd.readouterr()
    logged = caplog.text + output.out + output.err
    assert metric(pair[0], "peer_notifications_total", outcome="sent") == 1
    keys = [(cluster.root / f"tls-{index}" / "tls.key").read_text().splitlines()[1] for index in range(2)]
    for secret in ("PRIVATE KEY", TOKEN, *keys):
        assert secret not in logged
        assert all(secret not in text for text in said)
    assert mark not in logged


def answer_to(url: str, trust: ssl.SSLContext, **request) -> str:
    try:
        with open_url(url, trust, **request) as response:
            return f"{response.headers}{response.read()}"
    except urllib.error.HTTPError as error:
        with error:
            return f"{error.headers}{error.read()}"
