"""The client port: lookups and read-only smart HTTP Git, and nothing else."""

from __future__ import annotations

import json
import re
import tempfile
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from goc_backend import GitRequest
from goc_config import API_VERSION, GENERATION_HEADER, HANDLE_RE, OID_RE, PROFILES
from goc_metrics import repo_label
from goc_wire import DisconnectedError, Handler, Rejection

if TYPE_CHECKING:
    from goc_backend import GitBackend
    from goc_config import ServiceConfig
    from goc_lookup import LookupService
    from goc_metrics import Metrics

LOOKUP_RE = re.compile(rf"/v{API_VERSION}/lookup/([^/?]*)/([^/?]*)(?:\?(.*))?")
GIT_RE = re.compile(
    rf"/v{API_VERSION}/git/({HANDLE_RE.pattern})\.git/(info/refs\?service=git-upload-pack|git-upload-pack)"
)
UPLOAD_PACK_TYPE = "application/x-git-upload-pack-request"
GIT_PROTOCOLS = ("version=1", "version=2")


@dataclass(frozen=True)
class ClientApp:
    config: ServiceConfig
    lookups: LookupService
    backend: GitBackend
    metrics: Metrics


class ClientHandler(Handler):
    def respond(self) -> None:
        if match := LOOKUP_RE.fullmatch(self.target):
            self.route = "lookup"
            self._want_method("GET")
            self._lookup(*match.groups())
        elif match := GIT_RE.fullmatch(self.target):
            self.route = "upload-pack" if match[2] == "git-upload-pack" else "discovery"
            self._want_method("POST" if self.route == "upload-pack" else "GET")
            self.repo_id = match[1]
            self._git()
        else:
            raise Rejection(404, "not found")

    def _want_method(self, method: str) -> None:
        if self.method != method:
            raise Rejection(405, f"want {method}")

    def _lookup(self, repo_id: str, oid: str, query: str | None) -> None:
        profile = (query or "").removeprefix("profile=")
        if not HANDLE_RE.fullmatch(repo_id) or not OID_RE.fullmatch(oid):
            raise Rejection(400, "malformed repository id or object id")
        if profile not in PROFILES or query != f"profile={profile}":
            raise Rejection(400, f"want ?profile= and one of {', '.join(PROFILES)}")
        self.repo_id = repo_id
        answer = self.server.app.lookups.lookup(repo_id, oid, profile)
        self.answer(200, json.dumps(answer).encode(), "application/json")

    def _git(self) -> None:
        app: ClientApp = self.server.app
        started = time.monotonic()
        outcome = "error"
        try:
            handle = self.header(GENERATION_HEADER)
            if handle is None or not HANDLE_RE.fullmatch(handle):
                raise Rejection(400, f"want one {GENERATION_HEADER} header")
            with app.backend.slot():
                outcome = self._discover(handle) if self.route == "discovery" else self._upload_pack(handle)
        except (DisconnectedError, Rejection) as exc:
            outcome = exc.outcome
            raise
        finally:
            label = repo_label(app.config, self.repo_id)
            app.metrics.git_requests.labels(label, self.route, outcome).inc()
            app.metrics.git_response_bytes.labels(label).inc(self.sent)
            app.metrics.git_seconds.labels(self.route).observe(time.monotonic() - started)

    def _protocol(self) -> str | None:
        protocol = self.header("Git-Protocol")
        return protocol if protocol in GIT_PROTOCOLS else None

    def _discover(self, handle: str) -> str:
        return self._stream(GitRequest(self.repo_id, handle, self._protocol()))

    def _upload_pack(self, handle: str) -> str:
        if self.header("Content-Type") != UPLOAD_PACK_TYPE:
            raise Rejection(415, f"want {UPLOAD_PACK_TYPE}")
        with tempfile.TemporaryFile() as body:
            size = self.read_body(body, self.server.app.config.limits.max_upload_pack_request_bytes)
            body.seek(0)
            return self._stream(GitRequest(self.repo_id, handle, self._protocol(), body, size))

    def _stream(self, request: GitRequest) -> str:
        """Relay git's answer. An interrupted one lacks its final chunk, so git sees that it is not whole."""
        with self.server.app.backend.transfer(request, self.connection) as transfer:
            self.start(transfer.status, {**transfer.headers, "Transfer-Encoding": "chunked"})
            try:
                for data in transfer.chunks():
                    self.send_chunk(data, transfer.time_left())
            except DisconnectedError as exc:
                raise transfer.interrupted() from exc
            succeeded = transfer.succeeded()
            self.end_chunks()
            return "ok" if succeeded and transfer.status == 200 else "git_error"
