"""HTTP API of the actions-cache fetcher: /healthz, /readyz and /v1/state for the runner pods' sync."""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

log = logging.getLogger("fetcher")

REFRESH_JOIN_S = 40
# URLs are signed for 600 s, so a reused one always has at least 540 s left.
PRESIGN_REUSE_S = 60


class StateServer(ThreadingHTTPServer):
    address_family = socket.AF_INET6
    daemon_threads = True
    # Hundreds of runner pods connect at once right after a merge; the stdlib default of 5 drops SYNs.
    request_queue_size = 256

    def __init__(self, address, workers, store, bucket: str, region: str):
        self.workers = workers
        self.store = store
        self.bucket = bucket
        self.region = region
        self.clock = time.monotonic
        self.presign_lock = threading.Lock()
        self.presigned: dict[str, tuple[float, str]] = {}
        super().__init__(address, Handler)

    def server_bind(self) -> None:
        try:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        except (AttributeError, OSError):
            log.debug("IPV6_V6ONLY cannot be turned off here; serving IPv6 only")
        super().server_bind()

    def presign(self, key: str) -> str:
        """A presigned GET for `key`, reusing one signed under PRESIGN_REUSE_S ago."""
        now = self.clock()
        with self.presign_lock:
            cached = self.presigned.get(key)
            if cached is not None and now - cached[0] < PRESIGN_REUSE_S:
                return cached[1]
        url = self.store.presign(key)
        with self.presign_lock:
            self.presigned = {k: v for k, v in self.presigned.items() if now - v[0] < PRESIGN_REUSE_S}
            self.presigned[key] = (now, url)
        return url


def refresh_all(workers) -> None:
    stale = [w for w in workers if w.needs_refresh()]
    if len(stale) == 1:
        stale[0].refresh()
        return
    threads = [threading.Thread(target=w.refresh, name=f"refresh-{w.repo.key}", daemon=True) for w in stale]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + REFRESH_JOIN_S
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))


def state_doc(server: StateServer, refresh: bool) -> dict:
    if refresh:
        refresh_all(server.workers)
    repos = {}
    for worker in server.workers:
        snap = worker.snapshot()
        if snap["s3_key"]:
            try:
                snap["url"] = server.presign(snap["s3_key"])
            except Exception:
                log.exception("%s: presigning %s failed", worker.repo.full, snap["s3_key"])
        repos[worker.repo.full] = snap
    return {"bucket": server.bucket, "region": server.region, "repos": repos}


class Handler(BaseHTTPRequestHandler):
    server: StateServer

    def _answer(self, code: int, doc: dict) -> None:
        body = json.dumps(doc).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        workers = self.server.workers
        if url.path == "/healthz":
            sick = [w.repo.full for w in workers if not w.healthy()]
            self._answer(503 if sick else 200, {"ok": not sick, "unhealthy": sick})
        elif url.path == "/readyz":
            waiting = [w.repo.full for w in workers if w.snapshot()["published_sha"] is None]
            self._answer(503 if waiting else 200, {"ok": not waiting, "unpublished": waiting})
        elif url.path == "/v1/state":
            refresh = parse_qs(url.query).get("refresh") == ["1"]
            self._answer(200, state_doc(self.server, refresh))
        else:
            self._answer(404, {"error": "not found"})

    def log_message(self, fmt: str, *args) -> None:
        log.debug("%s %s", self.address_string(), fmt % args)
