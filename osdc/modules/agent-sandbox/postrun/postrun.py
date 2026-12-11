#!/usr/bin/env python3
"""The post-run service: what happens to a task after its sandbox is gone.

When a task finishes, the dispatcher POSTs it here: the run's metadata, the response
envelope it recorded, and the task's output files (the agent's transcript among them).
Today this has one job, writing those to its cluster's run-record bucket
(terraform/runs.tf), so a sandboxed run can leave a record whoever called it.

It is also where post-run writes with credentials belong. The dispatcher holds RBAC and
no AWS identity, and its egress stays inside the cluster; this service holds the one
write credential, a role that can only put objects under its cluster's prefix. Applying
a run's screened effects is the same kind of step, so it is meant to land here too.

Layout, one prefix per run:

    <cluster>/<manifest>/<owner>/<repo>/<YYYY-MM-DD>/<task_id>/files/<name>
    <cluster>/<manifest>/<owner>/<repo>/<YYYY-MM-DD>/<task_id>/record.json

record.json lists every file with its key, and is written last, so a run whose
record.json exists has all of its files. A file whose name would make its key longer
than S3 allows goes under `files-by-hash/<sha256>` instead (the run prefix is at most a
few hundred bytes, so that key always fits). A
pinned manifest's `<delegation>/<name>` is written `<delegation>.<name>` (manifest names
cannot contain a dot), and a run with no manifest as `_`. The date is the dispatcher's
finish time, so a retry lands on the same keys.

Single-threaded on purpose: a body can be ~45 MiB, and one at a time is what bounds this
pod's memory. The dispatcher retries, and the readiness probe is a TCP check, which the
listen backlog answers while a request is being served.

Trust: a request must carry the postrun-token Secret as a bearer token, which only the
dispatcher and this pod mount, and NetworkPolicy postrun-ingress admits only the
dispatcher. The token is the half that holds where that policy is not enforced (see
networkpolicy.yaml's header): without it, anything that reached this port could forge or
overwrite records under this cluster's prefix. Past that, it checks the shape of what it
writes.
"""

from __future__ import annotations

import base64
import binascii
import datetime
import hashlib
import hmac
import json
import os
import re
import socket
from http.server import BaseHTTPRequestHandler, HTTPServer

PORT = int(os.environ.get("PORT", "8080"))
CLUSTER = os.environ.get("CLUSTER", "")
RUNS_BUCKET = os.environ.get("RUNS_BUCKET", "")
RUNS_BUCKET_REGION = os.environ.get("RUNS_BUCKET_REGION", "")
# The postrun-token Secret. Read per request, so a rotation reaches the running pod.
TOKEN_FILE = os.environ.get("POSTRUN_TOKEN_FILE", "/var/run/secrets/postrun/token")

# The largest output set a manifest may allow is 32 MiB (manifest.MAX_OUTPUT_BYTES_CEILING);
# base64 makes that ~43 MiB, plus the envelope.
MAX_BODY_BYTES = 48 * 1024 * 1024
# A client that stops sending mid-body must not hold the only thread.
READ_TIMEOUT_S = 60
# dispatcher/outputs.py: MAX_FILES, and NAME_RE for a file's relative name.
MAX_FILES = 128
_COMPONENT = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
FILE_NAME_RE = re.compile(rf"{_COMPONENT}(?:/{_COMPONENT}){{0,7}}")
TASK_ID_RE = re.compile(r"[0-9a-f]{12}")
# dispatcher/manifest.py NAME_RE, optionally under a delegation.
_MANIFEST_NAME = r"[a-z0-9][a-z0-9-]{0,62}"
MANIFEST_RE = re.compile(rf"{_MANIFEST_NAME}(?:/{_MANIFEST_NAME})?")
REPO_RE = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
# S3's limit on a key, in UTF-8 bytes (every component here is ASCII). Eight 128-character
# components are a legal output name and pass it once the run prefix is added.
MAX_KEY_BYTES = 1024


class BadRun(ValueError):
    """The body is not a run this service will write."""


def _prefix(run: dict) -> str:
    """Where a run's objects go. Every component is checked, so no field can add a level
    or climb out of this cluster's prefix."""
    task_id = run.get("task_id")
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        raise BadRun("run.task_id must be 12 lowercase hex characters")
    manifest = run.get("manifest")
    if manifest == "":
        manifest_key = "_"
    elif isinstance(manifest, str) and MANIFEST_RE.fullmatch(manifest):
        manifest_key = manifest.replace("/", ".")
    else:
        raise BadRun("run.manifest must be a manifest name, <delegation>/<name>, or empty")
    repo = run.get("repo")
    if not isinstance(repo, str) or not REPO_RE.fullmatch(repo) or {".", ".."} & set(repo.split("/")):
        raise BadRun("run.repo must be <owner>/<name>")
    finished_at = run.get("finished_at")
    if isinstance(finished_at, bool) or not isinstance(finished_at, int) or finished_at < 0:
        raise BadRun("run.finished_at must be epoch seconds")
    date = datetime.datetime.fromtimestamp(finished_at, datetime.UTC).strftime("%Y-%m-%d")
    return f"{CLUSTER}/{manifest_key}/{repo}/{date}/{task_id}"


def _decode_files(files) -> list[tuple[str, str, bytes]]:
    if not isinstance(files, list) or len(files) > MAX_FILES:
        raise BadRun(f"files must be a list of at most {MAX_FILES}")
    decoded, seen = [], set()
    for entry in files:
        if not isinstance(entry, dict):
            raise BadRun("each file must be an object")
        name, digest, data = entry.get("name"), entry.get("sha256"), entry.get("data")
        if not isinstance(name, str) or not FILE_NAME_RE.fullmatch(name) or name in seen:
            raise BadRun(f"file name {name!r} is invalid or repeated")
        if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest) or not isinstance(data, str):
            raise BadRun(f"file {name}: sha256 and base64 data are required")
        try:
            raw = base64.b64decode(data, validate=True)
        except binascii.Error:
            raise BadRun(f"file {name}: data is not base64") from None
        if hashlib.sha256(raw).hexdigest() != digest:
            raise BadRun(f"file {name}: content does not match its sha256")
        seen.add(name)
        decoded.append((name, digest, raw))
    return decoded


def objects_for(body: bytes) -> tuple[str, list[tuple[str, bytes]]]:
    """(the run's prefix, the objects to write in order) for a POST body. Raises BadRun."""
    try:
        doc = json.loads(body)
    except ValueError:
        raise BadRun("body is not JSON") from None
    if not isinstance(doc, dict) or not isinstance(doc.get("run"), dict) or not isinstance(doc.get("record"), dict):
        raise BadRun("body must be an object with 'run' and 'record' objects and a 'files' list")
    prefix = _prefix(doc["run"])
    objects, listing = [], []
    for name, digest, raw in _decode_files(doc.get("files")):
        key = f"{prefix}/files/{name}"
        if len(key) > MAX_KEY_BYTES:
            key = f"{prefix}/files-by-hash/{digest}"
        objects.append((key, raw))
        listing.append({"name": name, "sha256": digest, "key": key})
    record = {"cluster": CLUSTER, "run": doc["run"], "record": doc["record"], "files": listing}
    # Compact: the result inside the record is the task's own JSON, and indenting a deeply
    # nested one multiplies its size far past this pod's memory.
    objects.append((f"{prefix}/record.json", json.dumps(record, sort_keys=True, separators=(",", ":")).encode()))
    return prefix, objects


def _token() -> str:
    """The expected bearer token, whitespace dropped as the dispatcher does. Empty when the
    Secret cannot be read, which refuses every request."""
    try:
        with open(TOKEN_FILE) as f:
            return "".join(f.read().split())
    except OSError:
        return ""


def s3_writer():
    """put(key, data) against the run-record bucket. The credentials are the pod's IRSA
    role, which the EKS webhook injects as env that boto3 reads on its own."""
    import boto3
    from botocore.config import Config

    client = boto3.client(
        "s3",
        region_name=RUNS_BUCKET_REGION,
        config=Config(connect_timeout=10, read_timeout=60, retries={"max_attempts": 3, "mode": "standard"}),
    )

    def put(key: str, data: bytes) -> None:
        client.put_object(Bucket=RUNS_BUCKET, Key=key, Body=data)

    return put


class Handler(BaseHTTPRequestHandler):
    timeout = READ_TIMEOUT_S
    # put(key, data); main() sets it, tests replace it.
    put = None

    def _answer(self, code: int, doc: dict) -> None:
        body = json.dumps(doc).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/healthz":
            self._answer(200, {"ok": True})
        else:
            self._answer(404, {"error": "not found"})

    def do_POST(self) -> None:
        if self.path != "/v1/runs":
            self._answer(404, {"error": "not found"})
            return
        # Before the body is read, so an unauthenticated caller cannot make it buffer one.
        expected = _token()
        presented = self.headers.get("Authorization", "")
        if not expected or not hmac.compare_digest(presented.encode(), f"Bearer {expected}".encode()):
            self._answer(401, {"error": "missing or wrong bearer token"})
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._answer(411, {"error": "Content-Length is required"})
            return
        if not 0 < length <= MAX_BODY_BYTES:
            self._answer(413, {"error": f"body must be 1 to {MAX_BODY_BYTES} bytes"})
            return
        try:
            body = self.rfile.read(length)
        except OSError as exc:
            self._answer(400, {"error": f"could not read the body: {exc}"})
            return
        try:
            if len(body) != length:
                raise BadRun("body is shorter than its Content-Length")
            prefix, objects = objects_for(body)
        except BadRun as exc:
            self._answer(400, {"error": str(exc)})
            return
        try:
            for key, data in objects:
                self.put(key, data)
        except Exception as exc:  # any S3 or credential failure: the dispatcher retries
            print(f"[sandbox-postrun] write failed for {prefix}: {type(exc).__name__}: {exc}", flush=True)
            self._answer(502, {"error": f"write failed: {type(exc).__name__}"})
            return
        print(f"[sandbox-postrun] stored {prefix} ({len(objects)} objects, {length} bytes)", flush=True)
        self._answer(200, {"stored": prefix})

    def log_message(self, fmt: str, *args) -> None:
        pass


class HTTPServerV6(HTTPServer):
    # OSDC EKS is IPv6-only, as in dispatcher/http_api.py.
    address_family = socket.AF_INET6
    # The listen backlog holds every connection waiting behind the one being served: 4
    # dispatchers (3 + a rollout's surge) send one hand-off at a time, but a timed-out
    # attempt stays queued while its retry, and later runs' attempts, join it, as do the
    # kubelet's TCP readiness probes. The default of 5 would fill during one slow upload,
    # fail the probe and drop the only pod from the Service; 64 leaves room for a few
    # minutes of that, not for an S3 stall of many minutes.
    request_queue_size = 64


def main() -> None:
    env = {"CLUSTER": CLUSTER, "RUNS_BUCKET": RUNS_BUCKET, "RUNS_BUCKET_REGION": RUNS_BUCKET_REGION}
    missing = [name for name, value in env.items() if not value]
    if not _token():
        missing.append(f"a token in {TOKEN_FILE}")
    if missing:
        raise SystemExit(f"[sandbox-postrun] missing: {', '.join(missing)}")
    put = s3_writer()
    # One write before serving: a pod that cannot write to the bucket (a wrong or missing
    # bucket, a role without access) crashloops, so deploy.sh's rollout wait fails, instead
    # of serving and failing every record once runs arrive.
    try:
        put(f"{CLUSTER}/_health", b"ok\n")
    except Exception as exc:  # any S3 or credential failure
        raise SystemExit(
            f"[sandbox-postrun] cannot write to s3://{RUNS_BUCKET}/{CLUSTER}/: {type(exc).__name__}: {exc}"
        ) from None
    Handler.put = staticmethod(put)
    server = HTTPServerV6(("::", PORT), Handler)
    print(
        f"[sandbox-postrun] listening on [::]:{PORT}, bucket={RUNS_BUCKET} ({RUNS_BUCKET_REGION}), cluster={CLUSTER}",
        flush=True,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
