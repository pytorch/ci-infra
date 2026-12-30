"""A small client for the Kubernetes API, on the standard library alone."""

from __future__ import annotations

import http.client
import json
import logging
import os
import re
import ssl
import threading
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger("git-object-cache")

SERVICE_ACCOUNT_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
MAX_RESPONSE_BYTES = 8 * 1024**2
MAX_IDLE_CONNECTIONS = 4
MESSAGE_LIMIT = 300
TOKEN_RE = re.compile(r"[\x21-\x7e]+")
REASON_RE = re.compile(r"[A-Za-z]{1,64}")
# How a kept-alive connection the server closed while it was idle fails. A timeout is not one:
# the server may still be working on the request.
DEAD_CONNECTION = (ConnectionError, ssl.SSLEOFError, ssl.SSLZeroReturnError)


class KubeError(RuntimeError):
    """The API refused the request (`status`), or gave no usable answer (`status` None)."""

    def __init__(self, message: str, status: int | None = None):
        self.status = status
        super().__init__(message)


class KubeConflict(KubeError):
    """409: the object changed since it was read, or already exists."""


class KubeNotFound(KubeError):
    """404."""


class KubeClient:
    def __init__(self, base_url: str, token_path: Path, ca_path: Path, timeout_s: float = 5.0):
        url = urlsplit(base_url)
        self._host = url.hostname
        self._port = url.port or 443
        self._token_path = token_path
        self._ca_path = ca_path
        self._timeout_s = timeout_s
        self._idle: list[http.client.HTTPSConnection] = []
        self._lock = threading.Lock()

    @classmethod
    def in_cluster(cls, timeout_s: float = 5.0) -> KubeClient:
        """The client of a pod, with its service account."""
        host = os.environ["KUBERNETES_SERVICE_HOST"]
        port = os.environ["KUBERNETES_SERVICE_PORT"]
        host = f"[{host}]" if ":" in host else host
        return cls(f"https://{host}:{port}", SERVICE_ACCOUNT_DIR / "token", SERVICE_ACCOUNT_DIR / "ca.crt", timeout_s)

    def request(self, method: str, path: str, body: dict | None = None) -> dict:
        """The API's JSON answer. Raises KubeError, whose text never holds anything of `body`."""
        what = f"{method} {path}"
        payload = None if body is None else json.dumps(body).encode()
        try:
            conn, response = self._send(method, path, payload)
            try:
                data = response.read(MAX_RESPONSE_BYTES + 1)
            finally:
                self._release(conn, response)
        except (OSError, http.client.HTTPException) as exc:
            raise KubeError(f"{what}: {type(exc).__name__}: {exc}") from exc
        if len(data) > MAX_RESPONSE_BYTES:
            raise KubeError(f"{what}: the answer is over {MAX_RESPONSE_BYTES} bytes")
        try:
            answer = json.loads(data)
        except ValueError:
            answer = None
        status = response.status
        if not 200 <= status < 300:
            kind = {404: KubeNotFound, 409: KubeConflict}.get(status, KubeError)
            raise kind(f"{what}: HTTP {status}{_detail(answer, sent_body=body is not None)}", status)
        if not isinstance(answer, dict):
            raise KubeError(f"{what}: HTTP {status} without a JSON object")
        return answer

    def _send(
        self, method: str, path: str, payload: bytes | None
    ) -> tuple[http.client.HTTPSConnection, http.client.HTTPResponse]:
        headers = {"Accept": "application/json", "Authorization": f"Bearer {self._token()}"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        with self._lock:
            pooled = self._idle.pop() if self._idle else None
        if pooled is not None:
            try:
                return pooled, _exchange(pooled, method, path, payload, headers)
            except DEAD_CONNECTION as exc:
                log.debug("Kubernetes API connection was closed while idle (%r): reconnecting", exc)
        # The CA file is read per connection, so a rotated one is picked up.
        tls = ssl.create_default_context(cafile=str(self._ca_path))
        conn = http.client.HTTPSConnection(self._host, self._port, timeout=self._timeout_s, context=tls)
        return conn, _exchange(conn, method, path, payload, headers)

    def _token(self) -> str:
        token = self._token_path.read_text(encoding="ascii", errors="replace").strip()
        # http.client quotes a header value it refuses in its error, so a bad token must not reach it.
        if not TOKEN_RE.fullmatch(token):
            raise KubeError(f"{self._token_path} holds no usable token")
        return token

    def _release(self, conn: http.client.HTTPSConnection, response: http.client.HTTPResponse) -> None:
        reusable = response.isclosed() and not response.will_close
        with self._lock:
            if reusable and len(self._idle) < MAX_IDLE_CONNECTIONS:
                self._idle.append(conn)
                return
        response.close()
        conn.close()


def _exchange(
    conn: http.client.HTTPSConnection, method: str, path: str, payload: bytes | None, headers: dict[str, str]
) -> http.client.HTTPResponse:
    try:
        conn.request(method, path, payload, headers)
        return conn.getresponse()
    except BaseException:
        conn.close()
        raise


def _detail(answer: object, sent_body: bool) -> str:
    """What a Status answer says. Its message can quote the object that was sent, so it is left
    out when there was one."""
    if not isinstance(answer, dict):
        return ""
    reason, message = answer.get("reason"), answer.get("message")
    if not sent_body and isinstance(message, str):
        return f": {message[:MESSAGE_LIMIT]}"
    return f" {reason}" if isinstance(reason, str) and REASON_RE.fullmatch(reason) else ""
