"""Telling the other replicas about a cold commit, so that they fetch it before their clients ask."""

from __future__ import annotations

import hmac
import http.client
import io
import json
import logging
import queue
import ssl
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from goc_config import API_VERSION, HANDLE_RE, OID_RE
from goc_wire import Handler, Rejection

if TYPE_CHECKING:
    from pathlib import Path

    from goc_metrics import Metrics
    from goc_publisher import Publisher

log = logging.getLogger("git-object-cache")

WARM_PATH = f"/v{API_VERSION}/internal/warm"
MAX_WARM_BYTES = 1024
MAX_QUEUED = 256
TIMEOUT_S = 2.0


class PeerNotifier:
    """Notifies one replica from a thread of its own. What a slow or dead one cannot take is dropped."""

    def __init__(self, origin: str, token: str, ca_file: Path, metrics: Metrics):
        url = urlsplit(origin)
        self._host = url.hostname
        self._port = url.port
        self._token = token
        self._ca_file = ca_file
        self._metrics = metrics
        self._queue: queue.Queue[tuple[str, str]] = queue.Queue(MAX_QUEUED)
        self._closing = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"notify-{self._host}", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._closing.set()
        self._thread.join(2 * TIMEOUT_S)

    def notify(self, repo_id: str, oid: str) -> None:
        try:
            self._queue.put_nowait((repo_id, oid))
        except queue.Full:
            self._count("dropped")

    def _count(self, outcome: str) -> None:
        self._metrics.peer_notifications.labels(outcome).inc()

    def _run(self) -> None:
        while not self._closing.is_set():
            try:
                repo_id, oid = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self._send(repo_id, oid)
            except Exception:
                log.warning("%s was not told about %s of %s", self._host, oid, repo_id, exc_info=True)
                self._count("failed")
            else:
                self._count("sent")

    def _send(self, repo_id: str, oid: str) -> None:
        # The CA file is read each time, for it changes when the certificates rotate.
        context = ssl.create_default_context(cafile=str(self._ca_file))
        connection = http.client.HTTPSConnection(self._host, self._port, timeout=TIMEOUT_S, context=context)
        try:
            headers = {"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"}
            connection.request("POST", WARM_PATH, json.dumps({"repoId": repo_id, "oid": oid}), headers)
            status = connection.getresponse().status
        finally:
            connection.close()
        if status != 202:
            raise RuntimeError(f"answered {status}")


@dataclass(frozen=True)
class PeerApp:
    publisher: Publisher
    token: str


class PeerHandler(Handler):
    def respond(self) -> None:
        if self.target != WARM_PATH:
            raise Rejection(404, "not found")
        self.route = "warm"
        if self.method != "POST":
            raise Rejection(405, "want POST")
        app: PeerApp = self.server.app
        given = (self.header("Authorization") or "").encode("latin-1")
        if not hmac.compare_digest(given, f"Bearer {app.token}".encode("latin-1")):
            raise Rejection(401, "wrong token")
        self.repo_id, oid = self._warm_request()
        app.publisher.request_pin(self.repo_id, oid, from_peer=True)
        self.answer(202, b"", "text/plain")

    def _warm_request(self) -> tuple[str, str]:
        body = io.BytesIO()
        self.read_body(body, MAX_WARM_BYTES)
        try:
            doc = json.loads(body.getvalue())
            repo_id, oid = doc["repoId"], doc["oid"]
            if len(doc) == 2 and HANDLE_RE.fullmatch(repo_id) and OID_RE.fullmatch(oid):
                return repo_id, oid
        except (KeyError, RecursionError, TypeError, ValueError) as exc:
            raise Rejection(400, "malformed notification") from exc
        raise Rejection(400, "malformed notification")
