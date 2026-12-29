"""The actions-cache fetcher's config from its environment, and its HTTP API.

The API is /healthz, /readyz and /v1/state, which the runner pods' sync reads.
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fetcher_specs import EntrySpec, parse_entries

log = logging.getLogger("fetcher")

BUCKET_RE = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
REGION_RE = re.compile(r"[a-z]{2}(?:-[a-z]+)+-[0-9]")
REFRESH_JOIN_S = 40
# URLs are signed for 600 s, so a reused one always has at least 540 s left.
PRESIGN_REUSE_S = 60


@dataclass(frozen=True)
class Config:
    entries: tuple[EntrySpec, ...]
    bucket: str
    region: str
    poll_interval: int
    retention_hours: int
    data_dir: Path
    port: int


def _int_env(env, name: str, default: int, low: int, high: int) -> int:
    raw = env.get(name, "") or str(default)
    if not raw.isdigit() or not low <= int(raw) <= high:
        raise ValueError(f"{name}={raw!r}: want an integer from {low} to {high}")
    return int(raw)


def load_config(env=os.environ) -> Config:
    """The fetcher's config from its environment. Raises ValueError on anything missing or malformed."""
    bucket = env.get("ACTIONS_CACHE_BUCKET", "")
    if not BUCKET_RE.fullmatch(bucket) or ".." in bucket:
        raise ValueError(f"ACTIONS_CACHE_BUCKET={bucket!r} is not an S3 bucket name")
    region = env.get("AWS_REGION") or env.get("AWS_DEFAULT_REGION") or ""
    if not REGION_RE.fullmatch(region):
        raise ValueError(f"AWS_REGION={region!r} is not an AWS region")
    data_dir = env.get("DATA_DIR") or "/data"
    if not data_dir.startswith("/"):
        raise ValueError(f"DATA_DIR={data_dir!r} must be an absolute path")
    return Config(
        entries=parse_entries(env.get("ACTIONS_CACHE_REPOS", "")),
        bucket=bucket,
        region=region,
        poll_interval=_int_env(env, "POLL_INTERVAL_SECONDS", 30, 1, 3600),
        retention_hours=_int_env(env, "RETENTION_HOURS", 24, 1, 24 * 365),
        data_dir=Path(data_dir),
        port=_int_env(env, "PORT", 8080, 1, 65535),
    )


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
    """Every entry by id. `repos` holds one per repo, for clients that know a single branch of each."""
    if refresh:
        refresh_all(server.workers)
    entries, repos = {}, {}
    for snap in (snap for worker in server.workers for snap in worker.snapshots()):
        if snap["s3_key"]:
            try:
                snap["url"] = server.presign(snap["s3_key"])
            except Exception:
                log.exception("%s: presigning %s failed", snap["id"], snap["s3_key"])
        entries[snap["id"]] = snap
        if snap["repo"] not in repos or snap["branch"] == "main":
            repos[snap["repo"]] = snap
    return {"bucket": server.bucket, "region": server.region, "entries": entries, "repos": repos}


def unpublished(workers) -> list[str]:
    """What readiness waits for: the explicit branches or, when the config has none, every commit."""
    explicit = any(worker.repo.branches for worker in workers)
    waiting = []
    for worker in workers:
        if not explicit and not worker.reconciled:
            waiting.append(worker.repo.full)
        waiting += [
            snap["id"]
            for snap in worker.snapshots()
            if snap["published_sha"] is None and (not explicit or snap["branch"] in worker.repo.branches)
        ]
    return waiting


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
            waiting = unpublished(workers)
            self._answer(503 if waiting else 200, {"ok": not waiting, "unpublished": waiting})
        elif url.path == "/v1/state":
            refresh = parse_qs(url.query).get("refresh") == ["1"]
            self._answer(200, state_doc(self.server, refresh))
        else:
            self._answer(404, {"error": "not found"})

    def log_message(self, fmt: str, *args) -> None:
        log.debug("%s %s", self.address_string(), fmt % args)
