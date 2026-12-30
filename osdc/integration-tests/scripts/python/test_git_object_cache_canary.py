"""Tests of git_object_cache_canary.py on real git checkouts, against a stand-in for the replicas' lookups."""

import http.server
import json
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import git_object_cache_canary as canary
import git_object_cache_probe as probe
import pytest
from git_object_cache_canary import ELIGIBLE, INVENTORY_MARKER, LEFT, UNSUPPORTED, Submodule
from git_object_cache_probe import CheckError

MODULE = Path(__file__).resolve().parents[3] / "modules" / "git-object-cache"
sys.path.insert(0, str(MODULE / "scripts" / "python"))

from goc_fixtures import LoopbackServer, RepoBuilder, make_tls  # noqa: E402

FIXTURES = MODULE / "fixtures" / "v1"
ROOT = "pytorch/pytorch"
CHECKOUTS = ("canary-direct", "canary-mixed", "canary-cached")


def _fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


def _git(directory, *args):
    subprocess.run(["git", "-C", str(directory), *args], check=True, capture_output=True)


class Upstream:
    """github.com and gitlab.com as directories, by way of git's insteadOf."""

    def __init__(self, directory):
        hosts = {host: directory / host for host in ("github.com", "gitlab.com")}
        leaf = RepoBuilder(hosts["github.com"], "org/leaf")
        self.leaf = leaf.commit({"leaf": b"1"})
        leaf.tag("v1", self.leaf)
        middle = RepoBuilder(hosts["github.com"], "org/middle")
        self.middle = middle.commit({"m": b"1"}, submodules={"sub/leaf": ("../leaf", self.leaf)})
        elsewhere = RepoBuilder(hosts["gitlab.com"], "org/elsewhere")
        self.elsewhere = elsewhere.commit(
            {"e": b"1"}, submodules={"leaf": ("https://github.com/org/leaf.git", self.leaf)}
        )
        self.root = RepoBuilder(hosts["github.com"], ROOT)
        self.commit = self.root.commit(
            {"file": b"1"},
            submodules={
                "third_party/middle": ("https://github.com/Org/middle.git", self.middle),
                "third_party/leaf (copy)": ("https://github.com/org/leaf", self.leaf),
            },
        )
        # Git takes the longest prefix. GitHub's names have no case, but directories do.
        prefixes = {f"https://{host}/": path for host, path in hosts.items()}
        prefixes["https://github.com/Org/"] = hosts["github.com"] / "org"
        config = ['[protocol "file"]\n\tallow = always\n']
        config += [f'[url "file://{path}/"]\n\tinsteadOf = {url}\n' for url, path in prefixes.items()]
        self.clone = directory / "clone"
        self.gitconfig = directory / "gitconfig"
        self.gitconfig.write_text("".join(config))

    def check_out(self, workspace, *names):
        """Copies of one clone with all submodules."""
        if not self.clone.exists():
            command = ["git", "clone", "-q", "--recurse-submodules", f"https://github.com/{ROOT}", str(self.clone)]
            subprocess.run(command, check=True, capture_output=True)
        for name in names:
            shutil.copytree(self.clone, workspace / name, symlinks=True)

    def with_odd_submodules(self):
        """Also one that is not on GitHub, and one that git is told not to update."""
        self.commit = self.root.commit(
            {"third_party/leaf (copy)": None},
            submodules={
                "third_party/middle": ("https://github.com/org/middle.git", self.middle),
                "elsewhere": ("https://gitlab.com/org/elsewhere.git", self.elsewhere),
                "off": ("https://github.com/org/leaf", self.leaf),
            },
        )
        text = subprocess.run(
            ["git", "-C", str(self.root.git_dir), "show", "main:.gitmodules"], check=True, capture_output=True
        ).stdout
        self.commit = self.root.commit({".gitmodules": text + b"\tupdate = none\n"})


class Replica:
    """Answers lookups: `answers` maps (repo id, oid) to a queue of statuses, the last one repeating; else a hit."""

    def __init__(self, tls, dependencies):
        self.dependencies = dependencies
        self.answers = {}
        self.refresh = ["fresh"]
        self.profiles = {}
        self.is_down = False
        replica = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                body = json.dumps(replica.answer(self.path)).encode()
                self.send_response(503 if replica.is_down else 200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = LoopbackServer(Handler, tls)
        self.origin = f"https://localhost:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @staticmethod
    def _next(queue):
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def answer(self, path):
        url = urlsplit(path)
        repo_id, oid = url.path.split("/")[-2:]
        (profile,) = parse_qs(url.query)["profile"]
        self.profiles.setdefault(profile, set()).add((repo_id, oid))
        status = self._next(self.answers.get((repo_id, oid), ["hit"]))
        if profile == "pin-main":
            names = {
                "hit": "lookup_hit_pin_main_fresh",
                "pending": "lookup_pending",
                "miss": "lookup_miss_root_with_deps",
            }
            reply = _fixture(names[status])
            if reply["main"]:
                reply["main"]["refresh"] = self._next(self.refresh)
            reply["dependencies"] = self._next(self.dependencies)
        else:
            names = {"hit": "lookup_hit_pin", "pending": "lookup_pending", "miss": "lookup_miss_unknown"}
            reply = _fixture(names[status])
        return {**reply, "repoId": repo_id, "oid": oid, "profile": profile}


def _dependency(repo_id, name):
    return {"repoId": repo_id, "name": name, "aliases": [], "pins": []}


KNOWN = [_dependency("dep-middle", "org/middle"), _dependency("dep-leaf", "org/Leaf")]


def _use(monkeypatch, upstream):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(upstream.gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return upstream


@pytest.fixture(scope="module")
def built_upstream(tmp_path_factory):
    return Upstream(tmp_path_factory.mktemp("upstream"))


@pytest.fixture
def upstream(built_upstream, monkeypatch):
    return _use(monkeypatch, built_upstream)


@pytest.fixture
def odd_upstream(tmp_path, monkeypatch):
    upstream = Upstream(tmp_path / "upstream")
    upstream.with_odd_submodules()
    return _use(monkeypatch, upstream)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    directory = tmp_path / "workspace"
    directory.mkdir()
    monkeypatch.chdir(directory)
    return directory


@pytest.fixture
def replicas(tmp_path, monkeypatch):
    """Two replicas that know every dependency, and the configuration that names them."""
    tls = make_tls(tmp_path / "tls")
    started = [Replica(tls, [KNOWN]) for _ in range(2)]
    mount = tmp_path / "v1"
    mount.mkdir()
    config = {**_fixture("config"), "replicas": [replica.origin for replica in started]}
    (mount / "config.json").write_text(json.dumps(config))
    (mount / "ca.pem").write_bytes(tls.ca_file.read_bytes())
    monkeypatch.setattr(probe, "MOUNT", mount)
    monkeypatch.setattr(canary, "check_mount", lambda: config)
    monkeypatch.setattr(canary, "POLL_SECONDS", 0.01)
    yield started
    for replica in started:
        replica.server.shutdown()
        replica.server.server_close()


def _inventory(out):
    (line,) = [line for line in out.splitlines() if line.startswith(INVENTORY_MARKER)]
    return json.loads(line.removeprefix(INVENTORY_MARKER))


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("https://github.com/pytorch/pytorch", "pytorch/pytorch"),
        ("https://github.com/Google/XNNPACK.git", "google/xnnpack"),
        ("HTTPS://GitHub.com/a/b.c/", "a/b.c"),
        ("https://gitlab.com/a/b", None),
        ("https://user@github.com/a/b", None),
        ("http://github.com/a/b", None),
        ("git@github.com:a/b.git", None),
        ("https://github.com/a/b/c", None),
        ("https://github.com/a/.git", None),
        ("", None),
    ],
)
def test_only_plain_github_urls_name_a_repository_of_the_cache(url, name):
    assert canary.repository_name(url) == name


def test_submodules_are_found_at_every_depth(upstream, workspace):
    upstream.check_out(workspace, "a")
    assert canary.submodules(workspace / "a") == [
        Submodule("third_party/leaf (copy)", upstream.leaf, ELIGIBLE, "org/leaf"),
        Submodule("third_party/middle", upstream.middle, ELIGIBLE, "org/middle"),
        Submodule("third_party/middle/sub/leaf", upstream.leaf, ELIGIBLE, "org/leaf"),
    ]


def test_submodules_that_cannot_come_from_the_cache_are_told_apart(odd_upstream, workspace):
    odd_upstream.check_out(workspace, "a")
    kinds = {s.path: s.kind for s in canary.submodules(workspace / "a")}
    assert kinds["elsewhere"] == UNSUPPORTED
    assert kinds["elsewhere/leaf"] == ELIGIBLE
    assert kinds["off"] == LEFT


def test_a_submodule_that_is_not_checked_out_is_an_error(upstream, workspace):
    upstream.check_out(workspace, "a")
    _git(workspace / "a", "submodule", "deinit", "-f", "third_party/middle")
    _git(workspace / "a", "submodule", "init")
    with pytest.raises(CheckError, match="third_party/middle is not checked out"):
        canary.submodules(workspace / "a")


def test_a_repository_without_submodules_has_an_empty_inventory(upstream, workspace):
    subprocess.run(["git", "clone", "-q", "https://github.com/org/leaf", "leaf"], check=True, capture_output=True)
    assert canary.submodules(workspace / "leaf") == []


# ── pin ─────────────────────────────────────────────────────────────────


@pytest.fixture
def output(tmp_path, monkeypatch):
    path = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(path))
    return path


def test_pin_resolves_main_once(upstream, workspace, replicas, output):
    canary.pin(ROOT)
    assert output.read_text() == f"sha={upstream.commit}\n"


def test_pin_tries_again_then_gives_up(upstream, workspace, replicas, output, monkeypatch):
    waits = []
    monkeypatch.setattr(canary.time, "sleep", waits.append)
    with pytest.raises(CheckError, match="did not tell the main of pytorch/executorch"):
        canary.pin("pytorch/executorch")
    assert waits == list(canary.LS_REMOTE_RETRY_SECONDS)
    assert not output.exists()


def test_pin_wants_the_repository_among_the_roots(replicas):
    with pytest.raises(CheckError, match="lists no root pytorch/vision"):
        canary.pin("pytorch/vision")


# ── warm ────────────────────────────────────────────────────────────────


def test_warm_asks_every_replica_for_every_commit(upstream, workspace, replicas, capsys):
    upstream.check_out(workspace, "canary-direct")
    canary.warm(ROOT, "canary-direct")
    out = capsys.readouterr().out
    inventory = _inventory(out)
    assert (inventory["repository"], inventory["commit"]) == (ROOT, upstream.commit)
    for replica in replicas:
        assert replica.profiles["pin-main"] == {("pt", upstream.commit)}
        assert replica.profiles["pin"] == {("dep-middle", upstream.middle), ("dep-leaf", upstream.leaf)}
    assert "PASS: 2 replicas" in out


def test_warm_waits_for_fills_for_a_fresh_main_and_for_the_discovery_of_dependencies(
    upstream, workspace, replicas, capsys
):
    upstream.check_out(workspace, "canary-direct")
    first, second = replicas
    first.answers = {
        ("pt", upstream.commit): ["pending", "miss", "hit"],
        ("dep-leaf", upstream.leaf): ["pending", "hit"],
    }
    first.refresh = ["backoff", "transient", "fresh"]
    second.dependencies = [[], KNOWN[:1], KNOWN]
    canary.warm(ROOT, "canary-direct")
    out = capsys.readouterr().out
    assert "its main is backoff" in out
    assert "is of a repository it does not know" in out
    assert "PASS: 2 replicas" in out


@pytest.mark.parametrize(
    ("break_it", "problem"),
    [
        (lambda up, r: r.answers.update({("pt", up.commit): ["pending"]}), "is a pending, its main is None"),
        (lambda up, r: r.answers.update({("dep-leaf", up.leaf): ["pending"]}), "org/leaf .* is a pending"),
        (lambda up, r: r.answers.update({("dep-middle", up.middle): ["miss"]}), "org/middle .* is a miss"),
        (lambda up, r: setattr(r, "dependencies", [KNOWN[:1]]), "org/leaf .* is of a repository it does not know"),
        (lambda up, r: setattr(r, "refresh", ["transient"]), "is a hit, its main is transient"),
        (lambda up, r: setattr(r, "is_down", True), "HTTP 503, with 2 submodule commits not seen there"),
    ],
)
def test_warm_fails_at_the_deadline_and_names_what_is_missing(
    upstream, workspace, replicas, monkeypatch, break_it, problem
):
    monkeypatch.setattr(canary, "WARM_SECONDS", 0.05)
    upstream.check_out(workspace, "canary-direct")
    break_it(upstream, replicas[1])
    with pytest.raises(CheckError, match=problem) as failure:
        canary.warm(ROOT, "canary-direct")
    assert replicas[1].origin in str(failure.value)
    assert replicas[0].origin not in str(failure.value)


# ── compare ─────────────────────────────────────────────────────────────


def test_compare_passes_on_identical_checkouts(odd_upstream, workspace, capsys):
    odd_upstream.check_out(workspace, *CHECKOUTS)
    canary.compare(ROOT, *CHECKOUTS)
    assert "are identical" in capsys.readouterr().out


def test_compare_ignores_how_git_describes_a_submodule(upstream, workspace):
    """A submodule from the cache has no tags, so git describes the same commit in another way."""
    upstream.check_out(workspace, *CHECKOUTS)
    status = "submodule", "status", "--recursive"
    leaf = workspace / "canary-cached/third_party/leaf (copy)"
    before = canary.git(workspace / "canary-cached", *status)
    _git(leaf, "tag", "-d", "v1")
    assert canary.git(workspace / "canary-cached", *status) != before
    canary.compare(ROOT, *CHECKOUTS)


def _commit(directory):
    _git(directory, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "x")


def _other_tree(cached):
    (cached / "file").write_text("other")
    _git(cached, "add", "file")
    _commit(cached)


@pytest.mark.parametrize(
    ("break_it", "problem"),
    [
        (_commit, "differ in 2 commits"),
        (_other_tree, "differ in 2 commits"),
        (lambda c: _commit(c / "third_party/middle"), "third_party/middle is not at its pin"),
        (lambda c: _commit(c / "third_party/middle/sub/leaf"), "sub/leaf is not at its pin"),
        (lambda c: shutil.rmtree(c / "third_party/middle/sub/leaf"), "sub/leaf is not checked out"),
        (
            lambda c: _git(c, "config", "url.https://git-a.git-object-cache.svc/v1/git/pt.git.insteadOf", "https://x"),
            r"\.git/config holds git-object-cache, insteadof",
        ),
        (
            lambda c: _git(c / "third_party/middle", "config", "http.extraHeader", "X-OSDC-Git-Generation: g1"),
            r"modules/third_party/middle/config holds osdc-git",
        ),
        (lambda c: _git(c, "config", "http.sslCAInfo", "/x/ca.pem"), "holds sslcainfo"),
        (lambda c: _git(c, "remote", "set-url", "origin", "https://localhost/pt.git"), "the origin of canary-cached"),
        (
            lambda c: _git(c / "third_party/middle", "remote", "set-url", "origin", "https://localhost/m.git"),
            "differ in 2 origins",
        ),
    ],
)
def test_compare_fails(upstream, workspace, break_it, problem):
    upstream.check_out(workspace, *CHECKOUTS)
    break_it(workspace / "canary-cached")
    with pytest.raises(CheckError, match=problem):
        canary.compare(ROOT, *CHECKOUTS)


def test_compare_names_the_files_that_differ(upstream, workspace, monkeypatch):
    upstream.check_out(workspace, *CHECKOUTS)
    _other_tree(workspace / "canary-cached")
    real = canary._state
    monkeypatch.setattr(canary, "_state", lambda *args: {**real(*args), "commits": []})
    with pytest.raises(CheckError, match=r"differ in 2 files:\n100644 blob [0-9a-f]{40}\tfile"):
        canary.compare(ROOT, *CHECKOUTS)
