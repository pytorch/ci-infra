#!/usr/bin/env python3
"""GitHub Actions client for the agent-sandbox dispatcher. Stdlib only.

Mints a GitHub OIDC token for the dispatcher's audience, POSTs /run under a named
capability manifest, and writes the result to the step outputs. That is the whole job.

Not a trust boundary: it holds no allowlist and makes no authorization decision. Any code
in an authorized job can mint the same token and call /run with curl, so the dispatcher
has to be correct against a hand-rolled request, and is.

Retry policy: only a 429 is retried, with jittered exponential backoff under one total
time budget. A 429 is refused before a task is admitted, so repeating it cannot run a
task twice. Anything after admission (a timeout, a dropped connection) is NOT retried:
the task may still be running and there is no idempotency key.
"""

from __future__ import annotations

import http.client
import json
import math
import os
import random
import re
import secrets
import shlex
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import sandbox_files

DEFAULT_ENDPOINT = "http://sandbox-agent.ai-sandbox.svc.cluster.local:8080"
AUDIENCE = "agent-service"
# A waiting /run holds the connection for the whole task, including a cold node. Longer
# than the longest task deadline a manifest may set (2100 s) plus the dispatcher's grace
# and the time to send the output files, so the structured "did not finish" answer
# arrives rather than a client-side timeout.
RUN_TIMEOUT_S = 2400
TOKEN_TIMEOUT_S = 30
HEALTHZ_TIMEOUT_S = 10
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
# A waited /run returns the task's output files with the envelope: up to 32 MiB of files
# (the manifest ceiling) and the envelope's own 1 MiB of task output.
MAX_RUN_RESPONSE_BYTES = 40 * 1024 * 1024


TASK_ID_RE = re.compile(r"[0-9a-f]{12}")  # always fullmatch: `$` also accepts a trailing newline


class ClientError(RuntimeError):
    """A failure the step should report and exit non-zero on."""


def _command_data(value) -> str:
    """Escape text for a workflow-command line (GitHub's own escaping for `%`, CR, LF).

    Everything the dispatcher returns is partly task-controlled, and an unescaped newline
    would let it start its own `::add-mask::` or `::stop-commands::` line.
    """
    return str(value).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def mint_token(opener, env: dict, audience: str = AUDIENCE) -> str:
    """A GitHub Actions OIDC token for `audience`. Needs `permissions: id-token: write`."""
    url = env.get("ACTIONS_ID_TOKEN_REQUEST_URL", "").strip()
    bearer = env.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "").strip()
    if not url or not bearer:
        raise ClientError("no OIDC token available: the calling job needs `permissions: id-token: write`")
    sep = "&" if "?" in url else "?"
    request = urllib.request.Request(  # noqa: S310  (URL comes from the Actions runtime)
        f"{url}{sep}audience={urllib.parse.quote(audience)}", headers={"Authorization": f"bearer {bearer}"}
    )
    try:
        with opener.open(request, timeout=TOKEN_TIMEOUT_S) as response:
            document = json.loads(response.read(MAX_RESPONSE_BYTES))
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise ClientError(f"could not mint an OIDC token: {exc}") from None
    token = document.get("value") if isinstance(document, dict) else None
    if not isinstance(token, str) or not token:
        raise ClientError("the OIDC token request returned no token")
    # Masked before anything else can print it.
    print(f"::add-mask::{token}", flush=True)
    return token


def build_body(env: dict) -> dict:
    """The /run request from the action inputs."""
    manifest = env.get("INPUT_MANIFEST", "").strip()
    task = env.get("INPUT_TASK", "")
    task_file = env.get("INPUT_TASK_FILE", "").strip()
    if not manifest:
        raise ClientError("input `manifest` is required")
    if task.strip() and task_file:
        raise ClientError("set `task` or `task-file`, not both")
    if not task.strip() and not task_file:
        raise ClientError("input `task` or `task-file` is required")
    wait = env.get("INPUT_WAIT", "true").strip().lower()
    if wait not in ("true", "false"):
        raise ClientError(f"input `wait` must be true or false, got {wait!r}")
    if env.get("INPUT_APPLY_EFFECTS", "").strip().lower() == "true" and wait != "true":
        # Checked before the task starts: with wait false the result — and its effects —
        # never reaches the apply step, which would then pass having written nothing.
        raise ClientError("input `apply-effects` needs `wait: true`")
    body = {"manifest": manifest, "wait": wait == "true"}
    # A task file goes up with the input files (main), and the request names it.
    if task_file:
        body["task_file"] = os.path.basename(task_file)
    else:
        body["task"] = task
    for key in ("repo", "ref", "base", "trusted_files_sha"):
        value = env.get(f"INPUT_{key.upper()}", "").strip()
        if value:
            body[key] = value
    # Split as a shell would (quotes, and a backslash-newline joining lines, which shlex alone
    # keeps), and sent as a list so the dispatcher checks and records the exact arguments.
    harness_args = env.get("INPUT_HARNESS_ARGS", "")
    if harness_args.strip():
        try:
            body["harness_args"] = shlex.split(re.sub(r"\\\r?\n", "", harness_args))
        except ValueError as exc:
            raise ClientError(f"input `harness-args` cannot be split into arguments: {exc}") from None
    return body


def healthz(opener, endpoint: str) -> str:
    """One /healthz reading, for the failure message. Context, not a diagnosis: with two
    replicas it may describe the other pod."""
    try:
        with opener.open(f"{endpoint}/healthz", timeout=HEALTHZ_TIMEOUT_S) as response:
            return response.read(4096).decode(errors="replace")
    except (OSError, http.client.HTTPException) as exc:
        return f"unavailable ({exc})"


def call_run(
    opener,
    token_opener,
    env: dict,
    endpoint: str,
    body: dict,
    max_wait_s: float,
    sleep=None,
    clock=None,
    encoded: tuple[str, bytes] | None = None,
) -> tuple[int, dict, list[tuple[str, bytes]]]:
    """POST /run, retrying only 429 until `max_wait_s` has passed. Returns (status, json,
    output files). `encoded` is a multipart request (Content-Type, bytes) carrying input
    files; a waited run asks for its output files, which come back as multipart."""
    # Resolved per call, not as default arguments: a default binds the function object at
    # import, so patching `time.sleep` afterwards would not reach it.
    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    deadline = clock() + max_wait_s
    content_type, data = encoded or ("application/json", json.dumps(body).encode())
    headers = {"Content-Type": content_type}
    if body.get("wait"):
        headers["Accept"] = "multipart/form-data, application/json"
    delay = 5.0
    payload: dict = {}
    retrying = False
    while True:
        # A retry must never be SENT past the budget. Checked before minting as well as
        # after: a mint once the budget is spent is an OIDC request that can take its whole
        # timeout, and its failure would be reported instead of the 429 that stopped us.
        if retrying and clock() >= deadline:
            return 429, payload, []
        token = mint_token(token_opener, env)  # re-minted per attempt: tokens are short-lived
        if retrying and clock() >= deadline:  # minting can itself take time
            return 429, payload, []
        request = urllib.request.Request(  # noqa: S310  (endpoint is an action input)
            f"{endpoint}/run",
            data=data,
            method="POST",
            headers={**headers, "Authorization": f"Bearer {token}"},
        )
        try:
            with opener.open(request, timeout=RUN_TIMEOUT_S) as response:
                status, raw = response.status, response.read(MAX_RUN_RESPONSE_BYTES + 1)
                kind = response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            payload = _error_payload(exc)
            if exc.code != 429:
                return exc.code, payload, []
            remaining = deadline - clock()
            if remaining <= 0:
                return 429, payload, []
            wait = min(delay * (0.5 + random.random()), remaining)  # noqa: S311  (jitter, not crypto)
            print(f"dispatcher at capacity (429); retrying in {wait:.0f}s", flush=True)
            sleep(wait)
            retrying = True
            delay = min(delay * 2, 120.0)
            continue
        # A success with no readable result is a failure, not an empty success: a
        # connection that closes after the headers reads as b"" here, and the task has
        # probably run. Not retried, for the same reason as any post-admission failure.
        if len(raw) > MAX_RUN_RESPONSE_BYTES:
            raise ClientError(
                f"/run returned more than {MAX_RUN_RESPONSE_BYTES} bytes; the task ran, but its result was lost"
            )
        try:
            payload, files = sandbox_files.parse_response(kind, raw)
        except ValueError:  # json.JSONDecodeError and sandbox_files.FileError included
            payload, files = None, []
        if not isinstance(payload, dict):
            raise ClientError(
                f"/run returned HTTP {status} without a JSON object body; the task may have run, but its result was lost"
            )
        return status, payload, files


def _error_payload(exc: urllib.error.HTTPError) -> dict:
    try:
        payload = json.loads(exc.read(MAX_RESPONSE_BYTES) or b"{}")
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


# Error keys that do not fail the step, by where they came from.
WARNING_ERRORS = frozenset({"dispatcher.effects", "dispatcher.outputs", "task.effects"})


def _errors(errors, source: str) -> dict:
    """`errors` keyed `<source>.<key>`; anything but a dict is an error of its own."""
    if not errors:
        return {}
    if not isinstance(errors, dict):
        return {source: errors}
    return {f"{source}.{key}": value for key, value in errors.items()}


def write_outputs(path: str, outputs: dict[str, str]) -> None:
    """Append to $GITHUB_OUTPUT, using a random heredoc delimiter so a report cannot end
    the value early and inject further outputs."""
    with open(path, "a", encoding="utf-8") as handle:
        for name, value in outputs.items():
            delimiter = f"EOF_{secrets.token_hex(16)}"
            handle.write(f"{name}<<{delimiter}\n{value}\n{delimiter}\n")


def main(env: dict | None = None, opener=None, token_opener=None) -> int:
    env = dict(os.environ) if env is None else env
    # The dispatcher is an in-cluster address and must never go through a proxy; the
    # token endpoint is GitHub's and may need whatever proxy the runner is configured with.
    opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))
    token_opener = token_opener or urllib.request.build_opener()
    endpoint = (env.get("INPUT_ENDPOINT", "").strip() or DEFAULT_ENDPOINT).rstrip("/")
    try:
        body = build_body(env)
        input_files = sandbox_files.input_paths(
            env.get("INPUT_INPUT_FILES", "") + "\n" + env.get("INPUT_TASK_FILE", "")
        )
        try:
            encoded = sandbox_files.encode_request(body, input_files) if input_files else None
        except OSError as exc:
            raise ClientError(f"cannot read an input file: {exc}") from None
        max_wait = float(env.get("INPUT_MAX_WAIT", "900") or "900")
        if not math.isfinite(max_wait) or max_wait < 0:
            raise ClientError(f"input `max-wait` must be a finite number of seconds, got {max_wait}")
        status, payload, files = call_run(opener, token_opener, env, endpoint, body, max_wait, encoded=encoded)
    except (ClientError, ValueError) as exc:
        print(f"::error::{_command_data(exc)}", flush=True)
        return 1
    except (OSError, http.client.HTTPException) as exc:
        # Transport failure: not retried, because the task may have been admitted.
        # HTTPException covers a malformed endpoint (InvalidURL) and a response cut
        # short (BadStatusLine, IncompleteRead), none of which is an OSError.
        detail = f"could not complete /run ({exc}); dispatcher health: {healthz(opener, endpoint)}"
        print(f"::error::{_command_data(detail)}", flush=True)
        return 1

    if status not in (200, 202):
        reason = payload.get("error", "no reason given")
        detail = f"/run returned HTTP {status}: {reason}; dispatcher health: {healthz(opener, endpoint)}"
        print(f"::error::{_command_data(detail)}", flush=True)
        return 1

    # One file per invocation: a job that calls the action twice keeps both results.
    fd, result_file = tempfile.mkstemp(prefix="agent-sandbox-", suffix=".json", dir=env.get("RUNNER_TEMP") or None)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    # The dispatcher builds the envelope and nests what the task printed under `result`,
    # but the id is still checked before it reaches an output or the log: a caller may
    # interpolate the output into a script.
    task_id = payload.get("task_id")
    well_formed = isinstance(task_id, str) and TASK_ID_RE.fullmatch(task_id) is not None
    outputs = {"task-id": task_id if well_formed else "", "result-file": result_file}
    result = payload.get("result")
    result = result if isinstance(result, dict) else {}
    if status == 200:
        outputs["report"] = str(result.get("report", ""))

    # The dispatcher's errors, and the task's own under `result`, keyed by where they came
    # from so a reader can tell "the dispatcher could not run it" from "the clone failed".
    errors = {**_errors(payload.get("errors"), "dispatcher"), **_errors(result.get("errors"), "task")}
    # An older dispatcher can ignore an unknown field. Never report that as a successful evaluation.
    if status == 200 and body.get("trusted_files_sha") and result.get("trusted_files_sha") != body["trusted_files_sha"]:
        errors["trusted_files_sha"] = "task did not confirm the requested trusted_files_sha"
    # Diagnostics, not a failed run, matching what screening lets through: rejected or
    # dropped proposals (the accepted effects are still valid) and output files that
    # could not all be collected (that happens after the agent proposed). Failing here
    # would stop the apply step.
    warnings = {k: v for k, v in errors.items() if k in WARNING_ERRORS}
    if status == 200 and warnings:
        print(f"::warning::{_command_data('the task finished with warnings: ' + json.dumps(warnings))}", flush=True)
    fatal = {k: v for k, v in errors.items() if k not in warnings}
    failure = ""
    if status == 200:
        # The task's files, written whatever the outcome: a failed run's transcript is
        # how it gets debugged.
        written_into = False  # set once the directory is known to hold only this task's files
        try:
            directory = env.get("INPUT_OUTPUTS_DIR", "").strip() or tempfile.mkdtemp(
                prefix="agent-sandbox-outputs-", dir=env.get("RUNNER_TEMP") or None
            )
            os.makedirs(directory, exist_ok=True)
            if os.listdir(directory):
                # A file left by an earlier run would pass for this task's execution.json.
                raise sandbox_files.FileError(f"outputs-dir {directory} is not empty")
            written_into = True
            sandbox_files.write_outputs(directory, files, payload.get("outputs"))
            outputs["outputs-dir"] = directory
            ok = not fatal and well_formed
            produced, failure = sandbox_files.base_action_outputs(directory, ok)
            outputs.update(produced)
        except (OSError, ValueError) as exc:
            failure = f"the task's output files could not be written: {exc}"
            outputs["conclusion"] = "failure"
            # The directory was empty and every file is checked against the envelope before
            # it is written, so whatever is there is this task's: point at it, and at the
            # transcript if it got that far, since a failed run is when they are needed.
            if written_into:
                outputs["outputs-dir"] = directory
                transcript = os.path.join(directory, sandbox_files.EXECUTION_FILE)
                if os.path.isfile(transcript):
                    outputs["execution_file"] = transcript
    output_path = env.get("GITHUB_OUTPUT")
    if output_path:
        write_outputs(output_path, outputs)

    if failure:
        print(f"::error::{_command_data(failure)}", flush=True)
        return 1
    if status == 200 and fatal:
        print(f"::error::{_command_data('the task reported errors: ' + json.dumps(fatal))}", flush=True)
        return 1
    if not well_formed:
        print("::error::/run returned no well-formed task id; the result was not trusted", flush=True)
        return 1
    print(f"task {task_id} {'finished' if status == 200 else 'accepted'}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
