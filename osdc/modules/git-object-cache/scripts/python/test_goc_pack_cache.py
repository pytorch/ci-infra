"""Pack reuse: the cache, the coordinator and the hook, behind the real git upload-pack."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import goc_pack_cache
import goc_pack_coordinator
import goc_pack_hook
import pytest
from goc_config import Limits
from goc_disk import DiskBudget
from goc_fixtures import RepoBuilder
from goc_git import config_env, git_env, run_git
from goc_metrics import Metrics
from goc_pack_cache import PackCache, PackRequest, cacheable
from goc_pack_coordinator import HOOK_PATH, PackCoordinator

HISTORY = ("git", "pack-objects", "--revs", "--thin", "--stdout", "--delta-base-offset", "--filter=tree:0")
OBJECTS = (*HISTORY[:-1], "--filter=blob:none")
FULL = HISTORY[:-1]
FILES = {f"dir{n % 40}/file{n}": b"content %d\n" % n for n in range(1700)}
TERABYTE = 10**12


@pytest.fixture(scope="module")
def upstream(tmp_path_factory):
    """Two commits over enough files that one checkout asks for more than 64 KiB of object ids."""
    repo = RepoBuilder(tmp_path_factory.mktemp("upstream"), "o/r")
    repo.commit({"old": b"old\n"})
    repo.commit(FILES)
    return repo


@contextlib.contextmanager
def opened_wants(*oids):
    with tempfile.TemporaryFile() as file:
        file.write("".join(f"{oid}\n" for oid in oids).encode() + b"--not\n\n")
        file.flush()
        yield file


class Service:
    """A pack cache over one repository, and git clients of it."""

    def __init__(self, tmp_path: Path, sockets: Path, repo: RepoBuilder, **limits):
        self.repo, self.tmp_path = repo, tmp_path
        self.free = TERABYTE
        self.limits = Limits(**limits)
        self.packs = tmp_path / "packs"
        self.trace = tmp_path / "trace"
        self.metrics = Metrics()
        self.now = 1000.0
        self.head = repo.oid("refs/heads/main")
        self.admitted = []
        self.sock = sockets / "s"
        self.cache = self.new_cache()
        self.coordinator = PackCoordinator(self.sock, self.cache, self.admit)
        self.env = self.coordinator.hook_env("r", "o/r", "g1")

    def new_cache(self) -> PackCache:
        budget = DiskBudget(self.tmp_path, self.limits, usage=lambda: (TERABYTE, self.free))
        return PackCache(self.packs, budget, self.limits, self.metrics, clock=lambda: self.now)

    def admit(self, repo_id: str, handle: str) -> Path:
        self.admitted.append((repo_id, handle))
        return self.repo.git_dir

    def refuse(self, repo_id: str, handle: str) -> Path:
        raise RuntimeError("withdrawn")

    def upload_pack(self) -> str:
        """A git-upload-pack command that packs through the hook and traces the packs git makes itself."""
        env = config_env({"uploadpack.packObjectsHook": str(HOOK_PATH), "uploadpack.allowFilter": "true"})
        exports = "".join(
            f"export {key}={shlex.quote(value)}\n"
            for key, value in {**env, **self.env, "GIT_TRACE": str(self.trace)}.items()
        )
        script = self.tmp_path / f"upload-pack-{self.env['OSDC_GOC_HANDLE']}"
        if not script.exists():
            script.write_text(f'#!/bin/sh\n{exports}exec git upload-pack "$@"\n')
            script.chmod(0o755)
        return str(script)

    def clone(self, name: str, *args: str) -> Path:
        target = self.tmp_path / name
        upload_pack = self.upload_pack()
        # clone does not keep --upload-pack for the lazy fetches of its checkout.
        command = ["clone", "-q", "--upload-pack", upload_pack, "-c", f"remote.origin.uploadpack={upload_pack}", *args]
        run_git(None, *command, f"file://{self.repo.git_dir}", str(target))
        return target

    def native_packs(self) -> int:
        return self.trace.read_text().count("built-in: git pack-objects") if self.trace.exists() else 0

    def count(self, outcome: str, phase: str | None = None) -> int:
        samples = [s for family in self.metrics.pack_requests.collect() for s in family.samples]
        return sum(
            int(s.value)
            for s in samples
            if s.name.endswith("_total") and s.labels["outcome"] == outcome and phase in (None, s.labels["phase"])
        )

    def request(self, file, argv=HISTORY, handle="g1", repo_id="r") -> PackRequest:
        sha256 = hashlib.sha256(os.pread(file.fileno(), 1 << 20, 0)).hexdigest()
        return PackRequest(repo_id, "o/r", handle, argv, file.fileno(), sha256)

    def fetch(self, *oids, cache=None, **kwargs) -> bytes | None:
        """The pack the cache gives for these wants (default: the head)."""
        with opened_wants(*(oids or [self.head])) as file:
            pack = (cache or self.cache).open(self.request(file, **kwargs), self.repo.git_dir)
            if pack is None:
                return None
            with pack:
                return pack.read()

    def stored(self) -> list[Path]:
        return sorted(self.packs.glob("*/*/*.pack"))

    def ask(self, data: bytes, *, attach: bool = True) -> bytes:
        with socket.socket(socket.AF_UNIX) as hook, opened_wants(self.head) as file:
            hook.connect(str(self.sock))
            if attach:
                socket.send_fds(hook, [data[:5]], [file.fileno()])
                hook.sendall(data[5:])
            else:
                hook.sendall(data)
            hook.shutdown(socket.SHUT_WR)
            try:
                return hook.recv(16)
            except ConnectionResetError:
                return b""

    def message(self, **changes) -> bytes:
        fields = {"token": self.env["OSDC_GOC_TOKEN"], "repo_id": "r", "name": "o/r", "handle": "g1"}
        return json.dumps({**fields, "argv": HISTORY, "git_env": [], **changes}).encode() + b"\n"


@pytest.fixture
def make(tmp_path, upstream):
    sockets = Path(tempfile.mkdtemp(dir="/tmp", prefix="goc-"))
    started = []

    def factory(**limits) -> Service:
        service = Service(tmp_path, sockets, upstream, **limits)
        service.coordinator.start()
        started.append(service.coordinator)
        return service

    yield factory
    for coordinator in started:
        coordinator.close()
    shutil.rmtree(sockets)


@pytest.fixture
def service(make):
    return make()


def test_a_second_treeless_checkout_runs_no_pack_objects(service):
    for name in ("cold", "warm"):
        clone = service.clone(name, "--filter=tree:0")
        assert (clone / "dir1/file1").read_bytes() == FILES["dir1/file1"]
        assert run_git(None, "-C", str(clone), "status", "--porcelain") == b""
        if name == "cold":
            built = {phase: service.count("miss", phase) for phase in ("history", "tree", "blob")}
            assert all(built.values())
    assert {phase: service.count("miss", phase) for phase in built} == built
    assert {phase: service.count("hit", phase) for phase in built} == built
    assert service.count("bypass") == 0
    assert service.native_packs() == 0
    assert set(service.admitted) == {("r", "g1")}


def test_identical_concurrent_clones_share_one_build(service, monkeypatch):
    building = threading.Event()
    release = threading.Event()
    build = goc_pack_cache._pack_objects

    def held(*args):
        building.set()
        assert release.wait(60)
        build(*args)

    monkeypatch.setattr(goc_pack_cache, "_pack_objects", held)
    with ThreadPoolExecutor(8) as pool:
        first = pool.submit(service.clone, "c0", "--bare", "--filter=tree:0")
        assert building.wait(60)
        clones = [pool.submit(service.clone, f"c{n}", "--bare", "--filter=tree:0") for n in range(1, 8)]
        release.set()
        for clone in [first, *clones]:
            assert run_git(clone.result(), "rev-list", "--count", "HEAD") == b"2\n"
    assert service.count("miss") == 1
    assert service.count("coalesced") + service.count("hit") == 7
    assert service.native_packs() == 0


def test_shallow_and_incremental_fetches_pack_natively(service, upstream, tmp_path):
    shallow = service.clone("shallow", "--depth=1")
    assert run_git(None, "-C", str(shallow), "rev-list", "--count", "HEAD") == b"1\n"
    behind = tmp_path / "behind"
    run_git(None, "init", "-q", str(behind))
    old = run_git(upstream.git_dir, "rev-parse", "main~1").decode().strip()
    for want in (old, service.head):
        command = ("fetch", "-q", "--upload-pack", service.upload_pack(), f"file://{upstream.git_dir}", want)
        run_git(None, "-C", str(behind), *command)
        run_git(None, "-C", str(behind), "update-ref", "refs/heads/main", want)
    run_git(None, "-C", str(behind), "fsck", "--full")
    assert service.native_packs() == service.count("bypass") == 2
    assert len(service.admitted) == 3


@pytest.mark.parametrize("damage", ["flip", "truncate"])
def test_a_damaged_pack_is_rebuilt_before_a_byte_is_sent(service, caplog, damage):
    whole = service.fetch()
    (path,) = service.stored()
    broken = bytearray(whole)
    broken[len(broken) // 2] ^= 1
    path.write_bytes(broken if damage == "flip" else whole[:-1])
    assert service.fetch() == whole
    assert (service.count("corrupt"), service.count("miss"), service.count("hit")) == (1, 2, 0)
    assert path.read_bytes() == whole
    assert "is damaged" in caplog.text


def test_an_unreadable_pack_counts_as_damaged(service, monkeypatch, caplog):
    whole = service.fetch()
    real = goc_pack_cache._sha256
    failures = [OSError("I/O error")]

    def flaky(pack):
        if failures:
            raise failures.pop()
        return real(pack)

    monkeypatch.setattr(goc_pack_cache, "_sha256", flaky)
    assert service.fetch() == whole
    assert service.count("corrupt") == 1
    assert "I/O error" in caplog.text


def test_a_pack_removed_behind_the_cache_is_built_again(service):
    whole = service.fetch()
    shutil.rmtree(service.packs / "r")
    assert service.fetch() == whole
    assert (service.count("corrupt"), service.count("miss")) == (0, 2)


def test_eviction_takes_the_least_recently_used_and_spares_readers(service):
    whole = service.fetch()
    service.fetch(argv=OBJECTS)
    with opened_wants(service.head) as file:
        reader = service.cache.open(service.request(file), service.repo.git_dir)
    kept = service.stored()
    assert service.cache.total_bytes() == sum(path.stat().st_size for path in kept)
    with reader:
        start = reader.read(10)
        assert service.cache.evict(1) > 0
        (survivor,) = service.stored()
        assert survivor.read_bytes() == whole
        assert service.cache.evict(TERABYTE) == len(whole)
        assert start + reader.read() == whole
    assert service.cache.total_bytes() == 0
    assert not (service.packs / "r/g1").exists()
    assert service.metrics.registry.get_sample_value("git_object_cache_pack_evictions_total") == 2


def test_a_refused_repository_is_never_packed(service, monkeypatch):
    service.clone("cached", "--bare", "--filter=tree:0")
    monkeypatch.setattr(service.coordinator, "_admit", service.refuse)
    for args in (["--filter=tree:0"], ["--depth=1"]):
        with pytest.raises(goc_pack_cache.GitError):
            service.clone("refused", "--bare", *args)
    assert service.native_packs() == 0
    assert service.count("denied") == 2


@pytest.mark.parametrize("fault", ["token", "stopped"])
def test_without_the_servers_word_the_hook_fails(service, fault):
    if fault == "token":
        service.env["OSDC_GOC_TOKEN"] = "guess"  # noqa: S105
    else:
        service.env["OSDC_GOC_SOCK"] += "-gone"
    with pytest.raises(goc_pack_cache.GitError):
        service.clone("refused", "--bare")
    assert service.admitted == []
    assert service.native_packs() == 0


def test_disk_pressure_packs_natively(service):
    service.free = 0
    clone = service.clone("c", "--bare", "--filter=tree:0")
    assert run_git(clone, "rev-list", "--count", "HEAD") == b"2\n"
    assert service.native_packs() == service.count("bypass", "history") == 1
    assert service.stored() == []


def test_a_failed_build_packs_natively(service, monkeypatch, caplog):
    monkeypatch.setattr(goc_pack_cache, "HISTORY_FILTER", "--no-such-flag")
    monkeypatch.setattr(PackRequest, "output_argv", ["git", "pack-objects", "--no-such-flag"])
    service.clone("c", "--bare", "--filter=tree:0")
    assert service.native_packs() == service.count("bypass") == 1
    assert "exited 129" in caplog.text
    assert list((service.packs / ".staging").iterdir()) == []


def test_a_build_past_its_time_is_ended(make, caplog):
    service = make(git_transfer_timeout_s=0)
    assert service.fetch() is None
    assert "pack-objects timed out" in caplog.text


def test_an_interrupted_build_leaves_no_git_running(service, monkeypatch):
    ended = []
    kill = goc_pack_cache.kill_group
    communicate = subprocess.Popen.communicate
    goc_pack_cache.git_version()
    interruptions = [SystemExit()]

    def interrupted(proc, *args, **kwargs):
        if interruptions:
            raise interruptions.pop()
        return communicate(proc, *args, **kwargs)

    monkeypatch.setattr(goc_pack_cache, "kill_group", lambda proc: (kill(proc), ended.append(proc.returncode)))
    monkeypatch.setattr(subprocess.Popen, "communicate", interrupted)
    with pytest.raises(SystemExit):
        service.fetch()
    assert len(ended) == 1
    assert service.fetch() is not None


def test_a_pack_that_misses_objects_is_not_kept(service, monkeypatch, caplog):
    def cut(request, git_dir, output, timeout):
        output.write_bytes(b"PACK\0\0\0\2\0\0\0\1")

    monkeypatch.setattr(goc_pack_cache, "_pack_objects", cut)
    assert service.fetch() is None
    assert "index-pack" in caplog.text
    assert service.stored() == []


def test_a_build_searches_no_new_deltas(service, tmp_path):
    noise = os.urandom(20_000)
    service.repo = RepoBuilder(tmp_path / "alike", "o/r")
    service.repo.commit({"a": noise, "b": noise + b"b"})
    blobs = [run_git(service.repo.git_dir, "rev-parse", f"main:{path}").decode().strip() for path in ("a", "b")]
    assert len(service.fetch(*blobs, argv=OBJECTS)) > 2 * len(noise)


def test_past_the_build_limit_requests_do_not_queue(make):
    service = make(max_concurrent_pack_builds=1)
    service.cache._builds["other"] = goc_pack_cache._Build("other")
    assert service.fetch() is None
    assert service.count("bypass", "history") == 1
    del service.cache._builds["other"]
    assert service.fetch()


def test_who_waits_for_a_failed_build_packs_natively(service):
    build = goc_pack_cache._Build("r")
    build.done.set()
    with opened_wants(service.head) as file:
        request = service.request(file)
        service.cache._builds[request.key()] = build
        assert service.cache.open(request, service.repo.git_dir) is None


def test_dropping_a_repository_also_discards_its_running_build(service, monkeypatch):
    build = goc_pack_cache._pack_objects
    service.fetch(repo_id="kept")
    service.fetch()

    def dropped_meanwhile(*args):
        build(*args)
        service.cache.drop_repo("r")

    monkeypatch.setattr(goc_pack_cache, "_pack_objects", dropped_meanwhile)
    assert service.fetch(argv=OBJECTS) is None
    assert [path.parent.parent.name for path in service.stored()] == ["kept"]


def test_a_restart_keeps_whole_packs_in_order_of_use(service):
    for argv in (HISTORY, OBJECTS, FULL, HISTORY):
        service.now += 1
        whole = service.fetch(argv=argv)
    newest_first = sorted(service.stored(), key=lambda path: -path.stat().st_mtime)
    (service.packs / ".staging/left").mkdir()
    (service.packs / "r/g1/lone.json").write_text("{}")
    (service.packs / "r/g1/lone.pack").write_bytes(b"x")
    newest_first[1].write_bytes(b"short")
    restarted = service.new_cache()
    assert set(service.stored()) == {newest_first[0], newest_first[2]}
    assert list((service.packs / ".staging").iterdir()) == []
    assert not (service.packs / "r/g1/lone.json").exists()
    built = service.count("miss")
    restarted.evict(1)
    assert service.fetch(cache=restarted) == whole
    assert service.count("miss") == built


def test_every_part_of_a_request_makes_its_own_entry(service):
    service.fetch()
    service.fetch(handle="g2")
    service.fetch(repo_id="r2")
    service.fetch(argv=OBJECTS)
    assert service.count("miss") == len(service.stored()) == 4
    service.fetch(argv=(*HISTORY, "--progress"))
    assert service.count("hit") == 1


def test_a_handle_never_serves_the_pack_of_another(service):
    for handle in ("g1", "g2"):
        service.env["OSDC_GOC_HANDLE"] = handle
        service.clone(handle, "--bare", "--filter=tree:0")
    assert (service.count("miss"), service.count("hit")) == (2, 0)
    assert set(service.admitted) == {("r", "g1"), ("r", "g2")}


def test_an_unfiltered_build_reserves_the_whole_view(service, upstream, monkeypatch):
    monkeypatch.setattr(goc_pack_cache, "BUILD_RESERVE", 1)
    size = sum(path.stat().st_size for path in upstream.git_dir.glob("objects/pack/*.pack"))
    with opened_wants(service.head) as file:
        assert goc_pack_cache._reserve(service.request(file), upstream.git_dir) == 1
        assert goc_pack_cache._reserve(service.request(file, argv=FULL), upstream.git_dir) == size > 1


OID = b"0123456789" * 4 + b"\n"


@pytest.mark.parametrize(
    ("argv", "stdin", "expected"),
    [
        (HISTORY, OID + b"--not\n\n", True),
        ((*OBJECTS, "--progress", "--include-tag"), OID * 400_000 + b"--not\n\n", True),
        ((*FULL, "--filter=blob:limit=1024"), OID + b"--not\n", True),
        ((*FULL, "--filter=sparse:oid=main:x"), OID + b"--not\n\n", False),
        ((*FULL, "--filter=combine:tree:0+sparse:oid=x"), OID + b"--not\n\n", False),
        ((*FULL, "--shallow"), OID + b"--not\n\n", False),
        (("git", "--shallow-file", "", *HISTORY[1:]), OID + b"--not\n\n", False),
        (("git", "pack-objects", "--stdout"), OID + b"--not\n\n", False),
        (HISTORY, OID + b"--not\n" + OID + b"\n", False),
        (HISTORY, b"--shallow " + OID + OID + b"--not\n\n", False),
        (HISTORY, OID, False),
        (HISTORY, b"--not\n\n", False),
        (HISTORY, b"", False),
    ],
)
def test_cacheable(argv, stdin, expected):
    assert cacheable(argv, stdin) is expected


def test_variables_that_change_the_pack_make_it_native(service):
    assert service.ask(service.message(git_env=["GIT_DIR", "GIT_SHALLOW_FILE"])) == b"native"
    assert service.ask(service.message(git_env=["GIT_DIR", "GIT_PROTOCOL"])) == b"pack"


def test_a_broken_cache_packs_natively(service, monkeypatch, caplog):
    monkeypatch.setattr(service.cache, "open", service.refuse)
    assert service.ask(service.message()) == b"native"
    assert "git packs for itself" in caplog.text


def test_malformed_requests_get_no_answer(service, monkeypatch):
    monkeypatch.setattr(goc_pack_coordinator, "MAX_MESSAGE", 2048)
    assert service.ask(b"{") == b""
    assert service.ask(service.message(), attach=False) == b""
    assert service.ask(service.message(argv=["x" * 4096])) == b""
    assert service.ask(service.message(argv=["x" * 1400] * 2)) == b""
    assert service.admitted == []


def test_silent_hooks_are_cut_off_and_too_many_refused(make, monkeypatch, caplog):
    monkeypatch.setattr(goc_pack_coordinator, "MESSAGE_TIMEOUT_S", 0.3)
    service = make(max_concurrent_git=1)
    with contextlib.ExitStack() as stack:
        silent = [stack.enter_context(socket.socket(socket.AF_UNIX)) for _ in range(5)]
        for hook in silent:
            hook.connect(str(service.sock))
        assert [hook.recv(1) for hook in silent] == [b""] * 5
    assert "too many pack requests" in caplog.text
    slots = service.coordinator._server._slots
    assert all(slots.acquire(timeout=5) for _ in range(4))
    for _ in range(4):
        slots.release()
    assert service.ask(service.message()) == b"pack"


def test_a_hook_that_leaves_during_its_build_frees_the_slot(make, monkeypatch, caplog):
    service = make(max_concurrent_pack_builds=1)
    building, release = threading.Event(), threading.Event()
    build = goc_pack_cache._pack_objects

    def held(*args):
        building.set()
        assert release.wait(60)
        build(*args)

    monkeypatch.setattr(goc_pack_cache, "_pack_objects", held)
    with socket.socket(socket.AF_UNIX) as hook, opened_wants(service.head) as file:
        hook.connect(str(service.sock))
        socket.send_fds(hook, [service.message()], [file.fileno()])
        assert building.wait(60)
    release.set()
    slots = service.coordinator._server._slots
    assert all(slots.acquire(timeout=5) for _ in range(4 * service.limits.max_concurrent_git))
    assert "BrokenPipeError" in caplog.text
    assert service.fetch(argv=OBJECTS)
    assert service.fetch()
    assert (service.count("miss"), service.count("hit")) == (2, 1)


def test_a_thread_that_cannot_start_gives_its_slot_back(make, monkeypatch):
    service = make(max_concurrent_git=1)
    server = service.coordinator._server
    monkeypatch.setattr(goc_pack_coordinator.socketserver.ThreadingMixIn, "process_request", service.refuse)
    for _ in range(5):
        with pytest.raises(RuntimeError, match="withdrawn"):
            server.process_request(None, "")


def test_the_socket_is_private(service):
    assert service.sock.stat().st_mode & 0o777 == 0o600
    assert os.access(HOOK_PATH, os.X_OK)


class ExecError(Exception):
    pass


def run_hook(service, monkeypatch, stdin: bytes, argv=HISTORY) -> tuple[int, bytes, bytes]:
    """The hook in this process: its status, its output, and its stdin afterwards."""
    for key, value in service.env.items():
        monkeypatch.setenv(key, value)
    with tempfile.TemporaryFile() as given, tempfile.TemporaryFile() as output:
        given.write(stdin)
        given.seek(0)
        saved = [os.dup(fd) for fd in (0, 1)]
        os.dup2(given.fileno(), 0)
        os.dup2(output.fileno(), 1)
        try:
            status = goc_pack_hook.main(list(argv))
        except ExecError:
            status = -1
        finally:
            left = os.read(0, 1 << 20)
            for fd, copy in enumerate(saved):
                os.dup2(copy, fd)
                os.close(copy)
        output.seek(0)
        return status, output.read(), left


def test_hook_copies_the_cached_pack(service, monkeypatch):
    status, output, _ = run_hook(service, monkeypatch, f"{service.head}\n--not\n\n".encode())
    assert (status, output) == (0, service.fetch())
    assert service.count("hit") == 1


def test_hook_hands_its_input_to_git(service, monkeypatch):
    calls = []

    def execvp(file, args):
        calls.append((file, args))
        raise ExecError

    monkeypatch.setattr(goc_pack_hook.os, "execvp", execvp)
    stdin = f"{service.head}\n--not\n{service.head}\n\n".encode()
    assert run_hook(service, monkeypatch, stdin) == (-1, b"", stdin)
    assert calls == [("git", list(HISTORY))]


def test_hook_refuses(service, monkeypatch, capfd):
    monkeypatch.setattr(service.coordinator, "_admit", service.refuse)
    assert run_hook(service, monkeypatch, b"x")[:2] == (1, b"")
    assert "the server refused" in capfd.readouterr().err
    service.env["OSDC_GOC_MAX_STDIN"] = "3"
    assert run_hook(service, monkeypatch, b"four")[:2] == (1, b"")
    assert "object list over 3 bytes" in capfd.readouterr().err


def test_hook_works_without_its_directory_on_the_path(service):
    command = ["python3", "-I", str(HOOK_PATH), *HISTORY]
    with opened_wants(service.head) as wants:
        wants.seek(0)
        env = git_env(**service.env)
        done = subprocess.run(command, stdin=wants, capture_output=True, env=env)
    assert done.returncode == 0, done.stderr
    assert done.stdout == service.fetch()


def test_the_token_is_not_logged(service, caplog):
    caplog.set_level(logging.DEBUG)
    service.clone("c", "--bare", "--filter=tree:0")
    assert service.env["OSDC_GOC_TOKEN"] not in caplog.text
