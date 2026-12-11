"""Hand a finished task to the post-run service (postrun/postrun.py), off the request path.

The post-run service writes the task's record and output files to the cluster's run-record
bucket. This side only delivers: it holds no AWS identity, and the one rule it adds to
the dispatcher's egress is to that service.

Best-effort on purpose. The caller already has its result and files from /run, so a
hand-off never delays or fails a task: it waits in a queue that one sender thread drains
in order, retrying a refused connection or a 5xx a few times before it logs and gives up.
No queue survives a restart. One sender, because the service writes one run at a time
anyway: more would only hold more encoded bodies and connections while they wait.

Each pending hand-off holds its task's envelope and output files, so they share two
bounds, a count and a byte budget for the files: a task that does not fit while others
are still being sent is skipped and logged, rather than letting a slow or absent post-run
service grow this process without bound.

Each call carries the postrun-token Secret as a bearer token: the service writes under
this cluster's prefix of the bucket for whoever presents it.
"""

from __future__ import annotations

import base64
import json
import os
import queue
import threading
import time
import urllib.error
import urllib.request

# Unset means no post-run service (a cluster that has not deployed one): nothing is sent.
POSTRUN_URL = os.environ.get("POSTRUN_URL", "")
# The postrun-token Secret, mounted by dispatcher.yaml. Read per call, like sandboxd's.
TOKEN_FILE = os.environ.get("POSTRUN_TOKEN_FILE", "/var/run/secrets/postrun/token")
ATTEMPTS = 3
# Seconds to wait before the second and third attempts.
RETRY_DELAYS_S = (5, 30)
# Per attempt. The service writes one run at a time, so a call can queue behind others.
TIMEOUT_S = 120
# Raw output bytes held by pending hand-offs, per replica: one task at the manifest
# ceiling (manifest.MAX_OUTPUT_BYTES_CEILING, 32 MiB) fits. Sending base64-encodes one run
# at a time, so the peak is a few times one run's files.
MAX_PENDING_BYTES = 32 * 1024 * 1024
# Hand-offs pending per replica, whatever their size: a run with no files still holds its
# envelope (up to the 1 MiB result) until it is sent. One per task slot, so a full set of
# tasks finishing together with nothing else pending is queued rather than skipped on
# count; read from the same env as tasks.MAX_CONCURRENT_TASKS, since tasks imports this
# module.
MAX_PENDING_RUNS = int(os.environ.get("MAX_CONCURRENT_TASKS", "6"))

_LOCK = threading.Lock()
_pending_bytes = 0
_pending_runs = 0
_queue: queue.SimpleQueue = queue.SimpleQueue()
_sender: threading.Thread | None = None
# Replaced in tests.
_sleep = time.sleep


def _log(message: str) -> None:
    print(f"[sandbox-dispatcher] post-run: {message}", flush=True)


def _reserve(size: int) -> bool:
    global _pending_bytes, _pending_runs
    with _LOCK:
        if _pending_runs >= MAX_PENDING_RUNS:
            return False
        if _pending_bytes + size > MAX_PENDING_BYTES:
            return False
        _pending_bytes += size
        _pending_runs += 1
        return True


def _release(size: int) -> None:
    global _pending_bytes, _pending_runs
    with _LOCK:
        _pending_bytes -= size
        _pending_runs -= 1


def _token() -> str:
    """The bearer token, whitespace dropped. Empty when the Secret cannot be read."""
    try:
        with open(TOKEN_FILE) as f:
            return "".join(f.read().split())
    except OSError:
        return ""


def body(task_id: str, grant, envelope: dict, files, finished_at: int) -> bytes:
    """What postrun.py accepts: the run's metadata, the envelope, and the files."""
    run = {
        "task_id": task_id,
        "finished_at": finished_at,
        "caller": grant.caller,
        "manifest": grant.manifest,
        "manifest_sha": grant.manifest_sha,
        "workflow_ref": grant.workflow_ref,
        "repo": grant.clone_repo,
        "ref": grant.ref,
        "base": grant.base,
        "pr": grant.pr,
        "model": grant.model,
        "harness": grant.harness,
        "task": grant.task,
    }
    encoded = [{"name": f.name, "sha256": f.sha256, "data": base64.b64encode(f.data).decode()} for f in files]
    return json.dumps({"run": run, "record": envelope, "files": encoded}).encode()


def _send(task_id: str, payload: bytes) -> None:
    """Up to ATTEMPTS POSTs. The token is read per attempt and a 401 is retried, so a
    rotation that lands between attempts costs a retry, not the record."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    problem = ""
    for attempt in range(ATTEMPTS):
        if attempt:
            _sleep(RETRY_DELAYS_S[attempt - 1])
        token = _token()
        if not token:
            problem = f"no token in {TOKEN_FILE}"
            continue
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
        # http to an in-cluster Service named by the Deployment's own env, never by a caller.
        request = urllib.request.Request(f"{POSTRUN_URL}/v1/runs", data=payload, headers=headers, method="POST")  # noqa: S310
        try:
            with opener.open(request, timeout=TIMEOUT_S) as resp:
                resp.read()
            return
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read(512).decode(errors="replace")
            except OSError:  # the status decides the retry; the body is only for the log
                detail = ""
            if exc.code < 500 and exc.code != 401:
                _log(f"{task_id} refused, HTTP {exc.code}: {detail}")
                return
            problem = f"HTTP {exc.code}: {detail}"
        except OSError as exc:  # URLError, a refused connection, a timeout
            problem = str(exc)
    _log(f"{task_id} not recorded after {ATTEMPTS} attempts: {problem}")


def _hand_over(task_id: str, grant, envelope: dict, files, finished_at: int, size: int) -> None:
    try:
        _send(task_id, body(task_id, grant, envelope, files, finished_at))
    except Exception as exc:  # a bug here must not kill the sender or keep the budget
        _log(f"{task_id} not recorded: {type(exc).__name__}: {exc}")
    finally:
        _release(size)


def _drain(pending: queue.SimpleQueue) -> None:
    """The sender: hands over each queued run in turn, for the life of the process. Each
    run is a call, so nothing of the last one stays referenced while it waits."""
    while True:
        _hand_over(*pending.get())


def _start_sender() -> None:
    """Start the sender on first use (and again should it ever have died)."""
    global _sender
    with _LOCK:
        if _sender is None or not _sender.is_alive():
            sender = threading.Thread(target=_drain, args=(_queue,), daemon=True, name="postrun-handoff")
            sender.start()
            _sender = sender


def submit(task_id: str, grant, envelope: dict, files) -> bool:
    """Queue a finished task for the sender. Returns whether it was queued."""
    if not POSTRUN_URL:
        return False
    # First, so a sender that died is restarted even when the runs it left queued fill
    # the budget: they would otherwise never drain.
    try:
        _start_sender()
    except RuntimeError as exc:  # thread exhaustion
        _log(f"{task_id} not recorded: {exc}")
        return False
    size = sum(len(f.data) for f in files)
    if not _reserve(size):
        _log(
            f"{task_id} skipped: over the pending bounds ({MAX_PENDING_RUNS} runs, "
            f"{MAX_PENDING_BYTES} bytes of files; this run has {size})"
        )
        return False
    _queue.put((task_id, grant, envelope, files, int(time.time()), size))
    return True
