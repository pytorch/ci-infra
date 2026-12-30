"""Serving one Git request from an immutable view: who may read it, and git http-backend's run."""

from __future__ import annotations

import logging
import os
import select
import shlex
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, BinaryIO

from goc_config import UPLOAD_PACK_TYPE
from goc_git import config_env, exec_path, git_env, kill_group
from goc_pack_cache import PACK_CONFIG
from goc_pack_coordinator import HOOK_PATH
from goc_visibility import VisibilityUnavailableError
from goc_wire import CHUNK, DisconnectedError, Rejection, cut

if TYPE_CHECKING:
    import socket
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from goc_config import Limits
    from goc_metrics import Metrics
    from goc_state import ReplicaState
    from goc_storage import RepoStore
    from goc_visibility import VisibilityStore

log = logging.getLogger("git-object-cache")

SLOT_WAIT_S = 5.0
EXIT_WAIT_S = 5.0
MAX_CGI_HEAD = 16 * 1024
FORWARDED_HEADERS = ("Content-Type", "Cache-Control")


class AdmissionError(Rejection):
    """A view that may not be read now."""


class CutError(DisconnectedError):
    """A transfer that ended before git was done. `outcome`: cancelled, timeout or client_gone."""

    def __init__(self, outcome: str):
        super().__init__(outcome)
        self.outcome = outcome


@dataclass(frozen=True)
class Served:
    repo_id: str
    name: str
    handle: str
    git_dir: Path


class Admission:
    def __init__(
        self,
        state: ReplicaState,
        store: RepoStore,
        visibility: VisibilityStore,
        clock: Callable[[], float] = time.time,
    ):
        self._state = state
        self._store = store
        self._visibility = visibility
        self._clock = clock

    def check(self, repo_id: str, handle: str) -> Served:
        try:
            record = self._visibility.read_authoritative()
        except VisibilityUnavailableError as exc:
            raise AdmissionError(503, "visibility cannot be checked", "unverifiable") from exc
        with self._state.lock:
            repo = self._state.repos.get(repo_id)
            generation = repo.generations.get(handle) if repo else None
            if not generation or self._clock() >= generation.expires_at:
                raise AdmissionError(410, "unknown or expired generation", "gone")
            if not self._state.eligible(record, repo_id) or generation.epoch != repo.epoch:
                raise AdmissionError(403, "the repository was withdrawn", "withdrawn")
            return Served(repo_id, repo.name, handle, self._store.view_dir(repo_id, handle))


@dataclass(eq=False)
class Reader:
    """One Git request being served over `connection`."""

    name: str
    handle: str
    connection: socket.socket
    cancelled: bool = False

    def cancel(self) -> None:
        self.cancelled = True
        cut(self.connection)


class ReaderRegistry:
    """Who is streaming what: withdrawals end them, and the collector leaves their views alone."""

    def __init__(self, metrics: Metrics):
        self._metrics = metrics
        self._lock = threading.Lock()
        self._readers: set[Reader] = set()

    @contextmanager
    def reading(self, name: str, handle: str, connection: socket.socket) -> Iterator[Reader]:
        """`connection` must stay open until this ends."""
        reader = Reader(name, handle, connection)
        with self._lock:
            self._readers.add(reader)
        self._metrics.active_readers.inc()
        try:
            yield reader
        finally:
            with self._lock:
                self._readers.discard(reader)
            self._metrics.active_readers.dec()

    def cancel_repo(self, name: str) -> None:
        with self._lock:
            for reader in self._readers:
                if reader.name == name:
                    reader.cancel()

    def cancel_all(self) -> None:
        with self._lock:
            for reader in self._readers:
                reader.cancel()

    def active(self, handle: str) -> bool:
        with self._lock:
            return any(reader.handle == handle for reader in self._readers)


@dataclass(frozen=True)
class GitRequest:
    """`body` is the decoded request of an upload-pack; None: the ref discovery."""

    repo_id: str
    handle: str
    protocol: str | None
    body: BinaryIO | None = None
    size: int = 0


class Transfer:
    """git's answer to one request, up to `deadline`. Raises CutError once nobody may have more of it."""

    def __init__(self, proc: subprocess.Popen, reader: Reader, deadline: float):
        self._proc = proc
        self._reader = reader
        self._deadline = deadline
        self._output = proc.stdout.fileno()
        self._client = reader.connection.fileno()
        self._poll = select.poll()
        self._poll.register(self._output, select.POLLIN)
        # Set when the client leaves and when cut() ends the connection, even while git is silent.
        self._poll.register(self._client, select.POLLRDHUP)
        self.status, self.headers, self._rest = self._head()

    def time_left(self) -> float:
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise self.interrupted()
        return left

    def interrupted(self) -> CutError:
        if self._reader.cancelled:
            return CutError("cancelled")
        return CutError("timeout" if time.monotonic() >= self._deadline else "client_gone")

    def chunks(self) -> Iterator[bytes]:
        data = self._rest
        while data:
            yield data
            data = self._read()

    def succeeded(self) -> bool:
        """Whether git ended well, once chunks() did. It has already told the client why when not."""
        code = self._proc.wait(EXIT_WAIT_S)
        if code:
            log.warning("git http-backend for %s exited %d", self._reader.name, code)
        return code == 0

    def _read(self) -> bytes:
        ready = dict(self._poll.poll(self.time_left() * 1000))
        if self._client in ready or not ready:
            raise self.interrupted()
        return os.read(self._output, CHUNK)

    def _head(self) -> tuple[int, dict[str, str], bytes]:
        data = b""
        while b"\r\n\r\n" not in data:
            more = self._read()
            if not more or len(data) > MAX_CGI_HEAD:
                raise Rejection(500, "git did not answer", "git_error")
            data += more
        head, _, rest = data.partition(b"\r\n\r\n")
        fields = dict(line.split(": ", 1) for line in head.decode("latin-1").split("\r\n"))
        status = int(fields.get("Status", "200").split()[0])
        return status, {name: fields[name] for name in FORWARDED_HEADERS if name in fields}, rest or self._read()


class GitBackend:
    def __init__(
        self,
        limits: Limits,
        state: ReplicaState,
        admission: Admission,
        readers: ReaderRegistry,
        hook_env: Callable[[str, str, str], dict[str, str]],
    ):
        self._limits = limits
        self._state = state
        self._admission = admission
        self._readers = readers
        self._hook_env = hook_env
        self._slots = threading.BoundedSemaphore(limits.max_concurrent_git)

    @contextmanager
    def slot(self) -> Iterator[None]:
        """One of the max_concurrent_git requests that may hold a spooled body and a git process."""
        if not self._slots.acquire(timeout=SLOT_WAIT_S):
            raise Rejection(503, "too many Git requests", "busy")
        try:
            yield
        finally:
            self._slots.release()

    @contextmanager
    def transfer(self, request: GitRequest, connection: socket.socket) -> Iterator[Transfer]:
        with self._state.lock:
            repo = self._state.repos.get(request.repo_id)
        if not repo:
            raise AdmissionError(410, "unknown or expired generation", "gone")
        # Registered before the check: a withdrawal the check does not see finds the reader.
        with self._readers.reading(repo.name, request.handle, connection) as reader:
            served = self._admission.check(request.repo_id, request.handle)
            proc = subprocess.Popen(
                [str(exec_path() / "git-http-backend")],
                stdin=request.body or subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                # git quotes the client's request in its errors, and request bodies are never logged.
                stderr=subprocess.DEVNULL,
                env=self._environment(request, served),
                start_new_session=True,
            )
            try:
                yield Transfer(proc, reader, time.monotonic() + self._limits.git_transfer_timeout_s)
            finally:
                proc.stdout.close()
                kill_group(proc)

    def _environment(self, request: GitRequest, served: Served) -> dict[str, str]:
        """All that git sees of the request. Of the client's headers only Git-Protocol is in it."""
        posting = request.body is not None
        settings = {
            "http.uploadpack": "true",
            "http.receivepack": "false",
            "http.maxRequestBuffer": str(self._limits.max_upload_pack_request_bytes),
            "uploadpack.allowFilter": "true",
            "uploadpack.allowAnySHA1InWant": "true",
            "uploadpack.packObjectsHook": shlex.quote(str(HOOK_PATH)),
            "transfer.hideRefs": "refs/osdc/",
            "core.hooksPath": os.devnull,
            **PACK_CONFIG,
        }
        env = git_env(
            REQUEST_METHOD="POST" if posting else "GET",
            GIT_PROJECT_ROOT=str(served.git_dir.parent),
            PATH_INFO=f"/{served.git_dir.name}/{'git-upload-pack' if posting else 'info/refs'}",
            QUERY_STRING="" if posting else "service=git-upload-pack",
            CONTENT_TYPE=UPLOAD_PACK_TYPE if posting else "",
            CONTENT_LENGTH=str(request.size) if posting else "",
            **config_env(settings),
            **self._hook_env(served.repo_id, served.name, served.handle),
        )
        if request.protocol:
            env["GIT_PROTOCOL"] = request.protocol
        return env
