"""The task lifecycle: reserve a slot, run one task to completion, keep the result.

Sits between the HTTP surface and kube.py / sandboxd.py. It owns the only mutable state
in the process — the in-memory task table — and it is the one place that knows a task is
"claim a sandbox, wait for it, run task.py in it through sandboxd, delete the claim".

It calls kube and sandboxd through their modules (`kube.claim_state(...)`, not `from kube
import claim_state`) on purpose: a name imported at module load is a second binding that
a test patching `kube.claim_state` would not reach, and this file's tests exist to
substitute those calls.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import dataclass

import effects
import handoff
import kube
import mcp_grant
import outputs
import sandboxd
import sandboxd_files

# Per replica. The namespace ResourceQuota is the cluster-wide bound — this exists so a
# caller gets a clean 429 instead of a wall of claims the quota then rejects one by one.
MAX_CONCURRENT_TASKS = int(os.environ.get("MAX_CONCURRENT_TASKS", "6"))
# How long /status can still answer for a finished task before its result is dropped.
RESULT_RETENTION_S = int(os.environ.get("RESULT_RETENTION_S", "3600"))
POLL_INTERVAL_S = 2
# What sandboxd starts in the pod, and where. The task's inputs travel as env on the call.
# The working directory is empty (the agent image makes it): the checkout is at
# /workspace/repo, so nothing the reviewed code ships, such as its own agent settings,
# is in the directory an agent harness starts in.
TASK_COMMAND = ["python3", "/usr/local/bin/task.py"]
TASK_CWD = "/workspace/run"
STDERR_LIMIT = 64 * 1024
# How much of stderr a failure reports.
STDERR_QUOTE_CHARS = 500
# Beyond the task's own time limit: sandboxd waits up to 10s to clean up a timed-out task.
RPC_GRACE_S = 15
# Where input files land, relative to sandboxd's root (/workspace): /workspace/inputs/<name>.
INPUT_DIR = "inputs"
# Taken off the task's time limit and left for collecting its output files before the
# deadline, after which the claim soon expires.
OUTPUT_RESERVE_S = 60


@dataclass(frozen=True)
class InputFile:
    """A file the caller sent with /run. `name` is a plain file name (http_api checks it)."""

    name: str
    data: bytes
    sha256: str


_TASKS: dict[str, dict] = {}
_TASKS_LOCK = threading.Lock()


def _run_to_completion(
    task_id: str, grant, inputs: tuple[InputFile, ...] = ()
) -> tuple[dict, dict, list[outputs.OutputFile]]:
    """Claim a sandbox, write the input files into it, run the task, collect its output
    files. Returns (what the task printed, the dispatcher's own errors, output files).
    Never raises.

    Underscored because it does not release the slot start_task() reserved; going through
    run_and_record() is what does. A caller that paired start_task() with this one would
    leave an entry "running" forever, which _prune_locked() never drops and
    _running_locked() counts against MAX_CONCURRENT_TASKS for the life of the pod.

    One deadline covers waiting for a pod (a cold one waits on Karpenter), the run and
    collecting the outputs; the run stops OUTPUT_RESERVE_S early to leave time for that.
    """
    limit_s = min(grant.deadline_s, kube.TASK_DEADLINE_S)
    deadline = time.monotonic() + limit_s
    try:
        kube.create_claim(task_id, grant.size, limit_s)
    except (kube.ApiError, OSError) as exc:
        return {}, {"dispatch": str(exc)}, []

    try:
        pod_ip = None
        while pod_ip is None:
            if time.monotonic() > deadline:
                return {}, {"dispatch": f"no sandbox became ready within {limit_s}s"}, []
            state, detail = kube.claim_state(task_id)
            if state == "failed":
                return {}, {"dispatch": f"sandbox failed: {detail}"}, []
            if state == "ready":
                pod_ip = detail
            else:
                time.sleep(POLL_INTERVAL_S)

        # The grant the task presents to the MCP gateway, bound to this pod's IP now that
        # it is known, and good until the claim's own end (mcp_grant.py).
        mcp_token = ""
        if grant.mcp_services:
            expires_at = int(time.time() + (deadline - time.monotonic())) + kube.CLAIM_GRACE_S
            try:
                mcp_token = mcp_grant.sign(task_id, pod_ip, grant.mcp_services, expires_at)
            except mcp_grant.GrantError as exc:
                return {}, {"dispatch": f"MCP grant: {exc}"}, []

        # Before the task starts, through sandboxd's file API: the task reads them as files,
        # never as env, so they are not bound by env limits or visible in the process list.
        for f in inputs:
            if time.monotonic() > deadline:
                return {}, {"dispatch": f"task did not finish within {limit_s}s"}, []
            sandboxd_files.write_file(pod_ip, f"{INPUT_DIR}/{f.name}", f.data)

        remaining = int(deadline - time.monotonic()) - OUTPUT_RESERVE_S
        if remaining < 1:
            return {}, {"dispatch": f"task did not finish within {limit_s}s"}, []
        execution = sandboxd.execute(
            pod_ip,
            command=TASK_COMMAND,
            # Epoch seconds when sandboxd stops the task.
            env=kube.task_env(grant, int(time.time()) + remaining, mcp_token),
            cwd=TASK_CWD,
            time_limit_s=remaining,
            stdout_limit=kube.MAX_RESULT_BYTES,
            stderr_limit=STDERR_LIMIT,
            rpc_timeout_s=remaining + RPC_GRACE_S,
        )
        result, errors = _result_of(execution, limit_s)
        # Whatever the run's outcome: a failed run's transcript is how it gets debugged.
        files, problem = outputs.collect(pod_ip, grant.output_limits.max_total_bytes, deadline)
        if problem:
            errors["outputs"] = problem
        return result, errors, files
    except (kube.ApiError, sandboxd.SandboxdError, OSError) as exc:
        return {}, {"dispatch": str(exc)}, []
    finally:
        kube.delete_claim(task_id)


def _result_of(execution: sandboxd.Execution, limit_s: int) -> tuple[dict, dict]:
    """(what the task printed, the dispatcher's errors) for a finished run. task.py exits
    0 whenever it printed a result — including one whose `errors` describe a failed
    clone. A run that timed out or exited non-zero keeps whatever it printed, but the
    failure is recorded as the dispatcher's fact and the run proposes nothing: screening
    checks effects against the Grant, not against whether the run finished."""
    if execution.timed_out:
        failure = f"task did not finish within {limit_s}s"
    elif execution.exit_code:
        failure = f"task exited {execution.exit_code}"
    else:
        failure = ""
    result = _last_json_object(execution.stdout.decode(errors="replace"))
    if result is None:
        if execution.timed_out:
            return {}, {"dispatch": failure}
        stderr = execution.stderr.decode(errors="replace").strip()[-STDERR_QUOTE_CHARS:]
        return {}, {"task": f"task exited {execution.exit_code} without a result: {stderr}"}
    if not failure:
        return result, {}
    result.pop("effects", None)
    return result, {"dispatch": failure}


def _last_json_object(text: str) -> dict | None:
    """The result a task printed: the last line of stdout that parses as a JSON object,
    so a stray log line before it is harmless. None when there is none."""
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                result = json.loads(line)
            except ValueError:
                continue
            if isinstance(result, dict):
                return result
    return None


def _running_locked() -> int:
    """Slots taken: tasks in flight, and finished ones whose response is still being sent
    (`held`). Callers hold _TASKS_LOCK, which is not reentrant, so this cannot go through
    slots_in_use()."""
    return sum(1 for t in _TASKS.values() if t["state"] == "running" or t.get("held"))


def _prune_locked(now: float) -> None:
    """Drop finished tasks past their retention. Callers hold _TASKS_LOCK.

    Results live in memory so /status can answer after the claim is gone, which means
    this dict is the one thing in a long-running dispatcher that grows without a bound
    of its own.
    """
    stale = [tid for tid, t in _TASKS.items() if t["state"] == "done" and now - t["finished_at"] > RESULT_RETENTION_S]
    for tid in stale:
        del _TASKS[tid]


def _finish(task_id: str, record: dict, hold: bool = False) -> None:
    with _TASKS_LOCK:
        # The owner is carried across rather than dropped: this entry replaces the
        # running one, and losing the field here would make every finished task
        # readable by any caller.
        owner = _TASKS.get(task_id, {}).get("owner", "")
        _TASKS[task_id] = {
            "state": "done",
            "record": record,
            "finished_at": time.monotonic(),
            "owner": owner,
            "held": hold,
        }


def _drain_state() -> tuple[str, str]:
    """One projected file so mode and generation always come from the same update."""
    path = os.environ.get("SANDBOX_DRAIN_FILE")
    if path is None:  # standalone dispatcher without the Kubernetes volume
        return "normal", "standalone"
    try:
        with open(path, encoding="utf-8") as f:
            mode, _, generation = f.read().partition(":")
        if mode in ("paused", "resuming", "normal") and generation.isalnum():
            return mode, generation
    except (OSError, UnicodeError):
        pass
    return "invalid", ""


def check_drain_mount() -> None:
    """Don't start a replacement replica on a stale projection during maintenance."""
    if "SANDBOX_DRAIN_FILE" in os.environ:
        current = kube.api_request("GET", f"/api/v1/namespaces/{kube.NAMESPACE}/configmaps/sandbox-drain")
        mode, generation = _drain_state()
        if not generation or current["data"]["state"] != f"{mode}:{generation}":
            raise RuntimeError("sandbox drain volume is invalid or out of date")


def health() -> dict:
    # A pause acknowledgment must include every slot reserved before the pause.
    with _TASKS_LOCK:
        mode, generation = _drain_state()
        return {
            "status": "error" if mode == "invalid" else "ok",
            "capacity": MAX_CONCURRENT_TASKS if mode in ("normal", "resuming") else 0,
            "in_flight": _running_locked(),
            "draining": mode == "paused",
            "generation": generation,
        }


def slots_in_use() -> int:
    with _TASKS_LOCK:
        return _running_locked()


def abandon(task_id: str) -> None:
    """Give back the slot start_task() reserved, for a task that will not run (its upload
    was refused). Call it only before the task is started: a started task is "running"
    too, and would be dropped."""
    with _TASKS_LOCK:
        if _TASKS.get(task_id, {}).get("state") == "running":
            del _TASKS[task_id]


def release(task_id: str) -> None:
    """Give back the slot a finished task held while its response was sent (hold=True)."""
    with _TASKS_LOCK:
        if task_id in _TASKS:
            _TASKS[task_id]["held"] = False


def start_task(owner: str) -> str | None:
    """Reserve a slot and return its task id. None when at capacity or unable to mint one.

    `owner` is the Grant's caller. It is recorded now rather than derived later because
    /status must be able to refuse a caller asking about somebody else's task, and after
    the claim is deleted this table is the only place that answer exists.
    """
    now = time.monotonic()
    with _TASKS_LOCK:
        _prune_locked(now)
        if _drain_state()[0] not in ("normal", "resuming") or _running_locked() >= MAX_CONCURRENT_TASKS:
            return None
        # Retried rather than assumed unique. 12 hex characters is 48 bits, which makes a
        # collision vanishingly unlikely — but now that entries carry an owner, a reused
        # id would attribute one caller's result to another, and "vanishingly unlikely"
        # is a bad reason to leave that reachable at all.
        for _ in range(8):
            task_id = uuid.uuid4().hex[:12]
            if task_id not in _TASKS:
                _TASKS[task_id] = {"state": "running", "result": {}, "finished_at": 0.0, "owner": owner}
                return task_id
    return None


def status(task_id: str, owner: str) -> dict | None:
    """The /status payload for a task, or None if this caller may not see it.

    A task belonging to someone else is reported as absent, not as forbidden: telling a
    caller that an id exists but is not theirs turns this endpoint into a way to confirm
    that other callers are running tasks.

    The task table is private to this module so that the HTTP layer cannot read it
    without the lock — the reason this returns a finished snapshot rather than the
    live entry.
    """
    with _TASKS_LOCK:
        task = _TASKS.get(task_id)
        if task is None or task.get("owner") != owner:
            return None
        if task["state"] == "running":
            return {"state": "running", "task_id": task_id}
        return _envelope(task_id, task["record"])


def _envelope(task_id: str, record: dict) -> dict:
    """The response for a finished task. Every top-level key is the dispatcher's; what the
    task printed is under `result`, so nothing it prints can stand in for `task_id`,
    `state` or `errors`."""
    return {"task_id": task_id, "state": "done", **record}


def run_and_record(
    task_id: str, grant, inputs: tuple[InputFile, ...] = (), hold: bool = False
) -> tuple[dict, list[outputs.OutputFile]]:
    """Run the task and store its envelope so /status can answer for it afterwards.
    Returns the envelope and the task's output files, whose bytes are not kept: /status
    and later calls see their names, sizes and digests only. With `hold`, the task keeps
    its slot until release(): the caller still holds memory for it (its inputs, the
    response it is sending).

    The envelope and the files also go to the post-run service (handoff.py), which
    writes them to the run-record bucket; that is best-effort and off this thread.

    The envelope: `errors` are the dispatcher's own (dispatch, task, outputs, effects);
    `effects` the proposals that passed screening, when the task made any; `inputs` and
    `outputs` describe the files that went in and came out; `result` is what the task
    printed, its own `errors` included.

    KNOWN GAP (deferred, see README § Limitations "A slot can leak for the life of the
    pod"): the slot start_task() reserved is released only by reaching _finish() below,
    and nothing holds that if the runner raises. _run_to_completion() says it never
    raises and catches (ApiError, OSError), but kube._k8s_api() and kube._read_token()
    raise bare RuntimeError from OUTSIDE api_request()'s try block, so those escape —
    from its `finally: kube.delete_claim(...)` too, meaning a leaked slot does not imply
    the claim was never created. The entry then stays "running" forever: _prune_locked()
    only drops "done" ones and _running_locked() keeps counting it against
    MAX_CONCURRENT_TASKS.

    NOT simply a try/finally around _finish(): `result` is unbound on that path, so the
    fix has to decide what a crashed task records and whether the exception still
    propagates to the caller. Reachability is low, the loss is permanent.
    """
    result, errors, files = _run_to_completion(task_id, grant, inputs)
    # Proposed writes are screened against the Grant before anyone can read them back.
    accepted, rejected = effects.screen(result, grant, errors)
    if rejected:
        errors["effects"] = rejected
    record = {"errors": errors}
    if accepted is not None:
        record["effects"] = accepted
    record.update(inputs=outputs.describe(inputs), outputs=outputs.describe(files), result=result)
    _finish(task_id, record, hold)
    envelope = _envelope(task_id, record)
    # After _finish, so /status answers whatever happens to the hand-off; it never raises
    # and never waits on the post-run service.
    handoff.submit(task_id, grant, envelope, files)
    return envelope, files


def run_in_background(task_id: str, grant, handed_over: list) -> None:
    """Run the task on its own thread. `handed_over` is a one-item list holding the input
    files, which the thread takes out, so nothing else keeps them; the slot is held until
    the run has returned and dropped them, so the slot count bounds their memory here too."""
    # KNOWN GAP, and a SEPARATE fix site from run_and_record()'s: if start() itself
    # fails (thread exhaustion, interpreter shutdown) the slot start_task() reserved is
    # already taken and no thread exists to release it. Cleanup has to live here or in
    # the caller, not in the runner.

    def work() -> None:
        try:
            run_and_record(task_id, grant, handed_over.pop(), hold=True)
        finally:
            release(task_id)

    threading.Thread(target=work, daemon=True).start()
