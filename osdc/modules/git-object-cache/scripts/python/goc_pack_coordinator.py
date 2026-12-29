"""The server's side of goc_pack_hook.py: decides over a Unix socket how each pack request is answered.

One JSON line with the open object list attached comes in; `deny`, `native`, or `pack` with the
open pack attached goes out. Nothing is packed, from the cache or by git, before `admit` agreed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import socket
import socketserver
import threading
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

from goc_pack_cache import PackRequest, cacheable, phase_of

if TYPE_CHECKING:
    from collections.abc import Callable

    from goc_pack_cache import PackCache

log = logging.getLogger("git-object-cache")

HOOK_PATH = Path(__file__).resolve().with_name("goc_pack_hook.py")
MAX_MESSAGE = 64 * 1024
MESSAGE_TIMEOUT_S = 10
# Variables that change which objects git sees or sends. The cache builds without them.
OUTPUT_ENV = {
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_GRAFT_FILE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_OBJECT_DIRECTORY",
    "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE",
}


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    block_on_close = False

    def __init__(self, coordinator: PackCoordinator, socket_path: Path, max_git: int):
        self.request_queue_size = max_git
        # A request whose client left still waits for its build, so there are more than live clients.
        self._slots = threading.BoundedSemaphore(4 * max_git)
        self._coordinator = coordinator
        super().__init__(str(socket_path), None)
        socket_path.chmod(0o600)

    def process_request(self, request: socket.socket, client_address) -> None:
        if not self._slots.acquire(blocking=False):
            raise RuntimeError("too many pack requests")
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def finish_request(self, request: socket.socket, _client_address) -> None:
        self._coordinator.answer(request)

    def process_request_thread(self, request: socket.socket, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, *_) -> None:
        log.warning("pack request not answered", exc_info=True)


class PackCoordinator:
    def __init__(self, socket_path: Path, cache: PackCache, admit: Callable[[str, str], Path]):
        """`admit(repo_id, handle)` returns the git dir of a view that may be served now, or raises."""
        self._socket_path = socket_path
        self._cache = cache
        self._admit = admit
        self._token = secrets.token_hex(32)

    def start(self) -> None:
        self._socket_path.unlink(missing_ok=True)
        self._server = _Server(self, self._socket_path, self._cache.limits.max_concurrent_git)
        self._thread = threading.Thread(target=self._server.serve_forever, args=(0.1,), name="packs", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._thread.join()
        self._server.server_close()
        self._socket_path.unlink(missing_ok=True)

    def hook_env(self, repo_id: str, name: str, handle: str) -> dict[str, str]:
        """What git's environment needs for the hook, beside uploadpack.packObjectsHook=HOOK_PATH."""
        return {
            "OSDC_GOC_SOCK": str(self._socket_path),
            "OSDC_GOC_TOKEN": self._token,
            "OSDC_GOC_REPO_ID": repo_id,
            "OSDC_GOC_NAME": name,
            "OSDC_GOC_HANDLE": handle,
            "OSDC_GOC_MAX_STDIN": str(self._cache.limits.max_upload_pack_request_bytes),
            "OSDC_GOC_TIMEOUT": str(self._cache.limits.git_transfer_timeout_s),
        }

    def answer(self, hook: socket.socket) -> None:
        hook.settimeout(MESSAGE_TIMEOUT_S)
        message, fds = _receive(hook)
        try:
            verdict, pack = self._decide(message, fds)
        finally:
            for fd in fds:
                os.close(fd)
        if pack is None:
            hook.sendall(verdict.encode())
            return
        with pack:
            socket.send_fds(hook, [verdict.encode()], [pack.fileno()])

    def _decide(self, message: dict, fds: list[int]) -> tuple[str, BinaryIO | None]:
        if not hmac.compare_digest(str(message["token"]).encode(), self._token.encode()):
            log.error("pack request with a wrong token denied")
            return "deny", None
        repo_id, handle, argv = message["repo_id"], message["handle"], message["argv"]
        try:
            git_dir = self._admit(repo_id, handle)
        except Exception:
            log.warning("pack request for %s denied", repo_id, exc_info=True)
            self._cache.record(phase_of(argv), "denied")
            return "deny", None
        wants = os.pread(fds[0], os.fstat(fds[0]).st_size, 0)
        if OUTPUT_ENV.isdisjoint(message["git_env"]) and cacheable(argv, wants):
            sha256 = hashlib.sha256(wants).hexdigest()
            request = PackRequest(repo_id, message["name"], handle, tuple(argv), fds[0], sha256)
            del wants
            pack = self._open(request, git_dir)
        else:
            self._cache.record(phase_of(argv), "bypass")
            pack = None
        return ("pack" if pack else "native"), pack

    def _open(self, request: PackRequest, git_dir: Path) -> BinaryIO | None:
        try:
            return self._cache.open(request, git_dir)
        except Exception:
            log.exception("pack cache failed for %s, git packs for itself", request.repo_id)
            return None


def _receive(hook: socket.socket) -> tuple[dict, list[int]]:
    data, fds, _, _ = socket.recv_fds(hook, MAX_MESSAGE, 1)
    try:
        while not data.endswith(b"\n"):
            chunk = hook.recv(MAX_MESSAGE)
            if not chunk or len(data) + len(chunk) > MAX_MESSAGE:
                raise ValueError("incomplete or oversized pack request")
            data += chunk
        if not fds:
            raise ValueError("pack request without its object list")
        return json.loads(data), fds
    except BaseException:
        for fd in fds:
            os.close(fd)
        raise
