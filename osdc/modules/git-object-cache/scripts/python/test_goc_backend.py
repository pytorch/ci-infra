"""Tests for goc_backend.py, and the replica without fills that test_goc_http.py serves from."""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import goc_backend
import pytest
from goc_backend import Admission, AdmissionError, CutError, GitBackend, GitRequest, ReaderRegistry
from goc_config import GENERATION_HEADER, Limits, Root, ServiceConfig
from goc_disk import DiskBudget
from goc_fixtures import RepoBuilder, make_tls
from goc_fixtures_store import FileVisibilityStore
from goc_git import git_env, run_git
from goc_metrics import Metrics
from goc_pack_cache import PACK_CONFIG, PackCache
from goc_pack_coordinator import PackCoordinator
from goc_refs import Refs
from goc_state import ReplicaState, RepoState
from goc_storage import RepoStore
from goc_wire import Rejection

GIB = 1024**3
NAME = "pytorch/pytorch"


def noise(size: int) -> bytes:
    """Bytes git cannot compress, so that a pack is as large as its files."""
    return hashlib.shake_256(b"noise").digest(size)


def wait_until(condition, timeout_s: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < deadline, "the condition stayed false"
        time.sleep(0.005)


def children() -> set[str]:
    """The live processes below this one, but for the tracker that multiprocessing keeps once a test used it."""
    parents: dict[str, str] = {}
    for stat in Path("/proc").glob("[0-9]*/stat"):
        with contextlib.suppress(OSError):
            state, parent = stat.read_text().rpartition(")")[2].split()[:2]
            if state != "Z" and b"multiprocessing.resource_tracker" not in (stat.parent / "cmdline").read_bytes():
                parents[stat.parent.name] = parent
    below: set[str] = set()
    level = {str(os.getpid())}
    while level:
        level = {pid for pid, parent in parents.items() if parent in level}
        below |= level
    return below


class Replica:
    """One published repository `pt` behind a real GitBackend."""

    def __init__(self, root: Path, files: dict[str, bytes], **limits):
        self.now = time.time()
        self.limits = Limits(**{"min_free_bytes": 1, **limits})
        self.config = ServiceConfig((Root("pt", NAME),), ("https://localhost",), limits=self.limits)
        self.metrics = Metrics()
        self.state = ReplicaState(root / "data" / "state" / "replica-state.json")
        self.store = RepoStore(root / "data", self.state, self.limits, self.clock)
        self.visibility_file = root / "visibility.json"
        self.visibility = FileVisibilityStore(self.visibility_file, "git-a")
        self.state.incarnation = self.visibility.read_authoritative().incarnation
        self.visibility.admit(NAME, None)
        self.upstream = RepoBuilder(root / "upstream", NAME)
        self.first = self.upstream.commit({"README": b"first\n", "src/old.c": b"int old;\n"})
        self.main = self.upstream.commit(files)
        self.repo = self.state.repos["pt"] = RepoState("pt", NAME, 0)
        self.handle = self.publish(self.main).handle
        self.readers = ReaderRegistry(self.metrics)
        self.admission = Admission(self.state, self.store, self.visibility, self.clock)
        budget = DiskBudget(root / "data", self.limits, lambda: (100 * GIB, 90 * GIB))
        self.packs = PackCache(root / "data" / "packs", budget, self.limits, self.metrics)
        self.sockets = Path(tempfile.mkdtemp(prefix="goc-", dir="/tmp"))
        self.coordinator = PackCoordinator(
            self.sockets / "s", self.packs, lambda *view: self.admission.check(*view).git_dir
        )
        self.coordinator.start()
        self.backend = GitBackend(self.limits, self.state, self.admission, self.readers, self.coordinator.hook_env)
        self.tls = make_tls(root / "tls")

    def clock(self) -> float:
        return self.now

    def publish(self, oid: str):
        with self.store.quarantine("pt") as quarantine:
            source = str(self.upstream.git_dir)
            run_git(quarantine, "fetch", "--no-tags", source, f"{oid}:refs/new/0", config={"fetch.unpackLimit": "1"})
            return self.store.publish(
                self.repo, quarantine=quarantine, pins=[oid], refs=Refs("refs/heads/main", {"refs/heads/main": oid})
            )

    def close(self) -> None:
        self.coordinator.close()
        shutil.rmtree(self.sockets)

    def requests(self, op: str, outcome: str) -> float:
        labels = {"repo": "pt", "op": op, "outcome": outcome}
        return self.metrics.registry.get_sample_value("git_object_cache_git_requests_total", labels) or 0

    def git(self, port: int, cwd: Path, *args: str, handle: str | None = None, check: bool = True):
        header = f"{GENERATION_HEADER}: {handle or self.handle}"
        return subprocess.run(
            ["git", "-c", f"http.extraHeader={header}", *args],
            cwd=cwd,
            env=git_env(GIT_SSL_CAINFO=str(self.tls.ca_file), URL=f"https://localhost:{port}/v1/git/pt.git"),
            capture_output=True,
            text=True,
            check=check,
            timeout=60,
        )


@pytest.fixture
def replica(tmp_path):
    replica = Replica(tmp_path, {"README": b"second\n", "src/new.c": b"int new;\n"})
    yield replica
    replica.close()


@pytest.fixture
def connection():
    ours, theirs = socket.socketpair()
    with ours, theirs:
        yield ours, theirs


def refused(replica: Replica, repo_id: str, handle: str) -> tuple[int, str]:
    with pytest.raises(AdmissionError) as error:
        replica.admission.check(repo_id, handle)
    return error.value.status, error.value.outcome


class TestAdmission:
    def test_a_current_view_is_served(self, replica):
        served = replica.admission.check("pt", replica.handle)
        assert (served.repo_id, served.name, served.handle) == ("pt", NAME, replica.handle)
        assert (served.git_dir / "git-daemon-export-ok").exists()

    def test_unknown_foreign_and_expired_handles_are_gone(self, replica):
        replica.state.repos["et"] = RepoState("et", "pytorch/executorch", 0)
        assert refused(replica, "pt", "gunknown") == (410, "gone")
        assert refused(replica, "et", replica.handle) == (410, "gone")
        assert refused(replica, "nope", replica.handle) == (410, "gone")
        replica.now += replica.limits.generation_ttl_s
        assert refused(replica, "pt", replica.handle) == (410, "gone")

    def test_a_withdrawal_and_a_re_admission_keep_the_old_view_out(self, replica):
        FileVisibilityStore(replica.visibility_file, "git-b").withdraw(NAME, "404")
        assert refused(replica, "pt", replica.handle) == (403, "withdrawn")
        later = FileVisibilityStore(replica.visibility_file, "git-b", lambda: time.time() + 1000)
        later.admit(NAME, later.read_authoritative().repos[NAME])
        assert refused(replica, "pt", replica.handle) == (403, "withdrawn")
        replica.repo.epoch = 1
        assert refused(replica, "pt", replica.handle) == (403, "withdrawn")

    def test_a_recreated_record_keeps_the_view_out(self, replica):
        replica.state.incarnation = "another"
        assert refused(replica, "pt", replica.handle) == (403, "withdrawn")

    def test_an_unreadable_record_is_not_a_withdrawal(self, replica):
        replica.visibility_file.write_text("{")
        assert refused(replica, "pt", replica.handle) == (503, "unverifiable")


class TestReaderRegistry:
    def test_cancel_repo_ends_only_its_readers(self, connection):
        ours, theirs = connection
        other, _other_peer = socket.socketpair()
        metrics = Metrics()
        readers = ReaderRegistry(metrics)
        with (
            other,
            _other_peer,
            readers.reading("a/a", "g1", ours) as first,
            readers.reading("b/b", "g2", other) as second,
        ):
            assert metrics.registry.get_sample_value("git_object_cache_active_readers") == 2
            assert readers.active("g1")
            assert not readers.active("g3")
            readers.cancel_repo("a/a")
            assert (first.cancelled, second.cancelled) == (True, False)
            assert theirs.recv(1) == b""
            readers.cancel_all()
            assert second.cancelled
        assert not readers.active("g1")
        assert metrics.registry.get_sample_value("git_object_cache_active_readers") == 0

    def test_a_reader_whose_client_left_can_be_cancelled(self):
        ours, _theirs = socket.socketpair()
        _theirs.close()
        ours.close()
        with ReaderRegistry(Metrics()).reading("a/a", "g1", ours) as reader:
            reader.cancel()
        assert reader.cancelled


def fake_git(monkeypatch, tmp_path: Path, script: str) -> None:
    program = tmp_path / "bin" / "git-http-backend"
    program.parent.mkdir()
    program.write_text(f"#!/bin/sh\n{script}\n")
    program.chmod(0o755)
    monkeypatch.setattr(goc_backend, "exec_path", lambda: program.parent)


class TestTransfer:
    def discover(self, replica: Replica, connection: socket.socket):
        return replica.backend.transfer(GitRequest("pt", replica.handle, "version=2"), connection)

    def test_the_answer_of_git(self, replica, connection):
        with self.discover(replica, connection[0]) as transfer:
            body = b"".join(transfer.chunks())
            assert transfer.succeeded()
        assert transfer.status == 200
        assert transfer.headers["Content-Type"] == "application/x-git-upload-pack-advertisement"
        assert b"version 2" in body
        assert not children()

    def test_the_environment_holds_nothing_of_the_client_but_its_protocol(
        self, replica, connection, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("HTTP_AUTHORIZATION", "secret")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
        fake_git(monkeypatch, tmp_path, "printf 'Content-Type: x\\r\\n\\r\\n'; exec env")
        with self.discover(replica, connection[0]) as transfer:
            env = dict(line.split("=", 1) for line in b"".join(transfer.chunks()).decode().splitlines())
        view = replica.store.view_dir("pt", replica.handle)
        assert env["GIT_PROJECT_ROOT"] + env["PATH_INFO"] == f"{view}/info/refs"
        assert (env["REQUEST_METHOD"], env["QUERY_STRING"]) == ("GET", "service=git-upload-pack")
        assert env["GIT_PROTOCOL"] == "version=2"
        assert env["GIT_CONFIG_NOSYSTEM"] == "1"
        settings = {
            env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))
        }
        assert settings["transfer.hideRefs"] == "refs/osdc/"
        assert settings["http.receivepack"] == "false"
        assert settings.items() >= PACK_CONFIG.items()
        assert "GIT_HTTP_EXPORT_ALL" not in env
        assert "secret" not in env.values()

    @pytest.mark.parametrize("script", ["exit 3", "head -c 40000 /dev/zero"])
    def test_a_git_that_does_not_answer(self, replica, connection, monkeypatch, tmp_path, script):
        fake_git(monkeypatch, tmp_path, script)
        with pytest.raises(Rejection) as error, self.discover(replica, connection[0]):
            pass
        assert (error.value.status, error.value.outcome) == (500, "git_error")

    def test_a_silent_git_is_ended_with_its_children(self, replica, connection, monkeypatch, tmp_path):
        monkeypatch.setattr(replica.backend, "_limits", Limits(git_transfer_timeout_s=2))
        fake_git(monkeypatch, tmp_path, f"sleep 60 & echo $! > {tmp_path}/pid; wait")
        with pytest.raises(CutError) as error, self.discover(replica, connection[0]):
            pass
        assert error.value.outcome == "timeout"
        wait_until(lambda: gone(tmp_path))

    def test_output_that_goes_on_past_the_deadline_is_neither_read_nor_sent(
        self, replica, connection, monkeypatch, tmp_path
    ):
        fake_git(monkeypatch, tmp_path, "printf 'Content-Type: x\\r\\n\\r\\n'; exec cat /dev/zero")
        with self.discover(replica, connection[0]) as transfer:
            chunks = transfer.chunks()
            assert next(chunks)
            assert next(chunks)
            transfer._deadline = time.monotonic()
            with pytest.raises(CutError) as sending:
                transfer.time_left()
            with pytest.raises(CutError) as reading:
                next(chunks)
        assert (sending.value.outcome, reading.value.outcome) == ("timeout", "timeout")

    @pytest.mark.parametrize("outcome", ["client_gone", "cancelled"])
    def test_a_silent_git_ends_when_nobody_may_read_on(self, replica, connection, monkeypatch, tmp_path, outcome):
        ours, theirs = connection
        fake_git(monkeypatch, tmp_path, f"touch {tmp_path}/running; exec sleep 60")
        outcomes = []

        def run() -> None:
            try:
                with self.discover(replica, ours):
                    pass
            except CutError as exc:
                outcomes.append(exc.outcome)

        thread = threading.Thread(target=run)
        thread.start()
        wait_until((tmp_path / "running").exists)
        if outcome == "cancelled":
            replica.readers.cancel_repo(NAME)
        else:
            theirs.close()
        thread.join(10)
        assert outcomes == [outcome]

    def test_a_withdrawal_after_the_check_finds_the_reader(self, replica, connection, monkeypatch):
        check = replica.admission.check

        def withdrawn_right_after(*view):
            served = check(*view)
            replica.readers.cancel_repo(NAME)
            return served

        monkeypatch.setattr(replica.admission, "check", withdrawn_right_after)
        with pytest.raises(CutError) as error, self.discover(replica, connection[0]):
            pass
        assert error.value.outcome == "cancelled"

    def test_an_unknown_repository_is_refused_before_anything_runs(self, replica, connection):
        request = GitRequest("nope", replica.handle, None)
        with pytest.raises(AdmissionError) as error, replica.backend.transfer(request, connection[0]):
            pass
        assert error.value.status == 410


def gone(tmp_path: Path) -> bool:
    """Whether the process in `pid` ended, even if nothing reaped it."""
    pid = (tmp_path / "pid").read_text().strip()
    with contextlib.suppress(FileNotFoundError):
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] == "Z"
    return True


def test_a_full_replica_refuses_after_a_wait(replica, monkeypatch):
    monkeypatch.setattr(goc_backend, "SLOT_WAIT_S", 0.05)
    backend = GitBackend(Limits(max_concurrent_git=1), replica.state, replica.admission, replica.readers, dict)
    with backend.slot(), pytest.raises(Rejection) as error, backend.slot():
        pass
    assert (error.value.status, error.value.outcome) == (503, "busy")
    with backend.slot():
        pass
