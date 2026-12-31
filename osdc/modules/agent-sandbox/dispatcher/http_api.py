"""The HTTP surface: parse, bound, dispatch, answer. No task logic lives here.

Endpoints:
  GET  /healthz      -> {"status": "ok"}
  POST /run          -> body {"manifest"?,"repo"?,"ref"?,"pr"?,"base"?,"task"?,"wait"?}
                        as JSON, or as multipart/form-data: that JSON as a part named
                        `request`, then one part named `file` per input file, which the
                        task finds at /workspace/inputs/<filename>. The manifest's
                        sandbox.input_files caps them, checked while they are read.
                        `ref` is a branch, tag or full commit sha; `base` an optional full
                        commit sha whose diff against the checked-out commit the task is
                        given.
                        `manifest` names the capability manifest; required with a token.
                        `<delegation>/<name>` names one pinned in the caller's repository
                        (pinned.py); a 502 means it could not be fetched.
                        wait=true (default): blocks, returns the task result
                        wait=false: returns {"task_id": ...} immediately
                        `repo` picks among the repositories the manifest allows; `pr` is a
                        pull request number of that repository: the task checks out
                        refs/pull/<n>/head, overriding `ref`. `model` is still ACCEPTED but
                        is policy, not request, and a supplied value that disagrees with
                        the Grant is a 403 rather than a substitution.
                        A finished task answers with an envelope the dispatcher builds:
                        {"task_id","state":"done","errors","effects"?,"inputs","outputs",
                        "result"}, the task's own output under `result`. With `Accept:
                        multipart/form-data`, a waited /run answers in multipart: that
                        envelope as a part named `envelope`, then one part named `file`
                        per output file (filename relative to /workspace/outputs).
  GET  /status/<id>[?manifest=<name>]
                     -> {"state": "running"} or the envelope (no file bytes), scoped to the caller and
                        manifest that own the task; anyone else's reads as 404. A token
                        caller names the manifest it ran under.

Everything below the parse is somebody else's file, so the rule for this one is that it
owns request shape, status codes and response bodies — no task state, and no Kubernetes
call of its own.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import authorize
import harness
import manifest
import multipart
import oidc
import pinned
import sizes
import tasks

# Request-surface bounds. The body is read under a size cap and the connection under a
# socket timeout, before and independently of any authentication.
MAX_BODY_BYTES = 64 * 1024
REQUEST_TIMEOUT_S = 30
# A multipart body must arrive within this (plus at most one REQUEST_TIMEOUT_S for a read
# already under way): REQUEST_TIMEOUT_S is per read, so a client trickling bytes would
# otherwise hold the handler thread indefinitely.
UPLOAD_DEADLINE_S = 60
# What a part's delimiter and headers may add to its content.
PART_OVERHEAD_BYTES = multipart.MAX_HEADER_BYTES + 256
# The largest multipart body any manifest could admit, checked against Content-Length
# before a byte is read. The manifest's own, smaller caps apply once it is known.
MAX_MULTIPART_BYTES = (
    MAX_BODY_BYTES + manifest.MAX_INPUT_BYTES_CEILING + (manifest.MAX_INPUT_FILES_CEILING + 1) * PART_OVERHEAD_BYTES
)
# An input lands at /workspace/inputs/<name>: a plain file name, so it cannot name a
# directory, climb out of inputs/, or hide as a dotfile.
INPUT_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def _check_task_file(name: str, inputs) -> None:
    """ValueError (400) unless `name` is a non-empty input file of the request."""
    task = next((f for f in inputs if f.name == name), None)
    if task is None:
        raise ValueError(f"'task_file' names {name}, which is not an input file of this request")
    if not task.data:
        raise ValueError(f"'task_file' {name} is empty")


def _flag(name: str, default: str) -> bool:
    """A boolean env var that refuses to guess.

    `REQUIRE_AUTH=tru` under a `== "true"` comparison is silently False, which is a
    security control switched off by a typo. Unrecognised values abort at import instead:
    the pod crashloops with the reason, which is loud and safe, rather than serving
    traffic with authentication quietly disabled.
    """
    raw = os.environ.get(name, default).strip().lower()
    if raw not in ("true", "false"):
        raise RuntimeError(f"{name} must be 'true' or 'false', got {raw!r}")
    return raw == "true"


# Whether a request carrying NO Authorization header at all is refused.
#
# The flag governs exactly one case: the caller that sends nothing. A token that IS
# presented is always verified and authorized whatever this says, so a forged or denied
# token is rejected either way.
#
# Setting it false is a rollback switch, not a posture: authentication becomes optional,
# an unauthenticated caller can then do MORE than a caller whose real token was denied
# (it simply omits the header), and /run reopens to the whole arc-runners namespace.
#
# The default is true, so a Deployment that loses the variable fails closed. See the
# module README.
REQUIRE_AUTH_DEFAULT = "true"
REQUIRE_AUTH = _flag("REQUIRE_AUTH", REQUIRE_AUTH_DEFAULT)

TASK_ID_RE = re.compile(r"^[0-9a-f]{12}$")
SHA_RE = re.compile(r"[0-9a-f]{40}")


# `ref` becomes a git fetch argument in the task pod, which refuses anything but a plain
# ref name before fetching (agent/sandbox.py). The same rule runs here so a bad ref is a
# 400 before a pod is scheduled rather than a clone error after it; the two copies are
# kept identical by test_ref_rules_match_the_task_pod.
REF_ALLOWED = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._/-]*\Z")


def plain_ref(ref: str) -> bool:
    """A sha, `refs/pull/<n>/head`, or a branch or tag name — never a refspec or an option."""
    return bool(REF_ALLOWED.match(ref)) and ".." not in ref and "//" not in ref and not ref.endswith(("/", ".lock"))


_MANIFESTS: dict | None = None


def manifests() -> dict:
    """The capability manifests, loaded once. __main__ calls this at startup so a bad
    or missing manifest crashloops the pod instead of failing the first request. The
    sandbox sizes are checked here too: every manifest's size, and the default the
    unauthenticated path uses, must have a pool. A delegating manifest has no size of its
    own; the file it delegates to is checked per request (authorize._pinned)."""
    global _MANIFESTS
    if _MANIFESTS is None:
        loaded = manifest.load_dir(manifest.MANIFEST_DIR)
        known = sizes.load()
        named = {m.size for m in loaded.values() if not isinstance(m, manifest.Delegation)}
        unknown = sorted(named - set(known))
        if manifest.DEFAULT_SIZE not in known:
            unknown = sorted({*unknown, manifest.DEFAULT_SIZE})
        if unknown:
            raise manifest.ManifestError(f"sandbox size(s) {unknown} have no pool in {sizes.SIZES_FILE}")
        _MANIFESTS = loaded
    return _MANIFESTS


class Handler(BaseHTTPRequestHandler):
    # Whole-connection socket timeout (socketserver applies it in setup()). Without it
    # a caller that announces a body and sends it slowly, or never, parks a handler
    # thread for as long as it likes, and ThreadingHTTPServer caps nothing. A waiting
    # /run sits between socket operations, so it never trips this.
    timeout = REQUEST_TIMEOUT_S

    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/healthz":
            # in_flight/capacity are here because a 429 is otherwise indistinguishable
            # from a wedged dispatcher: this says which one it is without kubectl.
            self._send(
                200,
                {"status": "ok", "in_flight": tasks.slots_in_use(), "capacity": tasks.MAX_CONCURRENT_TASKS},
            )
            return
        if self.path.startswith("/status/"):
            url = urllib.parse.urlsplit(self.path)
            task_id = url.path[len("/status/") :]
            if not TASK_ID_RE.match(task_id):
                self._send(400, {"error": "malformed task id"})
                return
            # Blank values kept: `?manifest=` names a manifest (the empty one) just as
            # `"manifest": ""` does in a /run body, and is refused the same way.
            names = urllib.parse.parse_qs(url.query, keep_blank_values=True).get("manifest")
            try:
                caller = self._owner(names[0] if names else None)
            except oidc.InvalidToken as exc:
                self._send(401, {"error": str(exc)})
                return
            except authorize.Denied as exc:
                self._send(403, {"error": str(exc)})
                return
            except pinned.Unavailable as exc:
                self._send(502, {"error": str(exc)})
                return
            # A task belonging to someone else is 404, not 403 — see tasks.status().
            payload = tasks.status(task_id, caller)
            if payload is None:
                self._send(404, {"error": "unknown task id"})
                return
            self._send(200, payload)
            return
        self._send(404, {"error": "not found"})

    def _content_length(self, cap: int) -> int:
        raw_length = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_length)
        except ValueError:
            raise ValueError(f"invalid Content-Length: {raw_length!r}") from None
        if not 0 <= length <= cap:
            raise ValueError(f"Content-Length must be between 0 and {cap}, got {length}")
        return length

    def _read_request(self) -> bytes:
        """The JSON request: the whole body, or a multipart body's first part, `request`.

        For a multipart body this leaves self._body positioned at the first input file,
        to be read once the manifest that caps the files is known. Bounded, because the
        declared length is caller-controlled and read(-1) would read until end of file.
        """
        boundary = multipart.boundary_of(self.headers.get("Content-Type", ""))
        if boundary is None:
            return self.rfile.read(self._content_length(MAX_BODY_BYTES))
        length = self._content_length(MAX_MULTIPART_BYTES)
        self._body = multipart.Reader(self.rfile, length, boundary, time.monotonic() + UPLOAD_DEADLINE_S)
        headers = self._body.next_part()
        if headers is None or multipart.form_field(headers) != ("request", None):
            raise multipart.MultipartError("the first part must be the JSON request, named 'request'")
        return self._body.read_body(MAX_BODY_BYTES)

    def _read_spec(self) -> dict:
        """Parse and validate the /run request, raising ValueError with the reason.

        Types are checked rather than truth-tested: a field of the wrong type reaches git
        or the proxy as an argument.
        """
        spec = json.loads(self._read_request() or "{}")
        if not isinstance(spec, dict):
            raise ValueError("body must be a JSON object")
        # 'repo' is not required. With a token it chooses among the repositories the
        # manifest allows (authorize.py refuses any other); without one the repository is
        # fixed, and a `repo` that differs is refused below rather than quietly replaced.
        for key in ("manifest", "repo", "ref", "base", "task", "model", "trusted_ref", "trusted_sha"):
            if key in spec and not isinstance(spec[key], str):
                raise ValueError(f"'{key}' must be a string")
            # JSON's \ud800 escape decodes to a lone surrogate, which has no UTF-8 form —
            # and the task's inputs reach sandboxd as UTF-8. Refused before a slot is taken.
            try:
                spec.get(key, "").encode()
            except UnicodeEncodeError:
                raise ValueError(f"'{key}' must be valid Unicode text") from None
        if spec.get("ref") and not plain_ref(spec["ref"]):
            raise ValueError("'ref' must be a branch, tag or full commit sha, not a refspec")
        if spec.get("trusted_ref") and not plain_ref(spec["trusted_ref"]):
            raise ValueError("invalid trusted_ref")
        if spec.get("base") and not SHA_RE.fullmatch(spec["base"]):
            raise ValueError("'base' must be a full 40-character lowercase commit sha")
        if "wait" in spec and not isinstance(spec["wait"], bool):
            raise ValueError("'wait' must be a boolean")
        # Rejected here as a TYPE and again in authorize() as a VALUE, because the two
        # answer different questions: this one is 400 "your body is malformed", that one
        # is 403 "you may not have that". The bool guard is in both — `isinstance(True,
        # int)` is True, so an unguarded check turns {"pr": true} into pull request 1.
        # Type AND value here, not just type. authorize() checks the value too, but the
        # migration window builds its Grant inline without calling it — so a check only
        # there would let an unauthenticated {"pr": -1} through, coerce to 0 downstream,
        # and silently review the default branch while the caller believed otherwise.
        if "pr" in spec and (isinstance(spec["pr"], bool) or not isinstance(spec["pr"], int) or spec["pr"] < 0):
            raise ValueError("'pr' must be a non-negative integer")
        if "harness_args" in spec:
            spec["harness_args"] = harness.check_args(spec["harness_args"])
        # The task can be one of the request's input files instead, for a prompt larger
        # than the body allows; the agent reads it from /workspace/inputs/<name>. Whether
        # it was sent is checked once the files are read.
        if "task_file" in spec:
            if "task" in spec:
                raise ValueError("send 'task' or 'task_file', not both")
            if not isinstance(spec["task_file"], str) or not INPUT_NAME_RE.fullmatch(spec["task_file"]):
                raise ValueError(f"'task_file' must be an input file name matching {INPUT_NAME_RE.pattern}")
        return spec

    def _owner(self, manifest_name: str | None) -> str:
        """Who is asking, as a task-ownership key. Raises oidc.InvalidToken (401),
        authorize.Denied (403) or pinned.Unavailable (502).

        Literally _grant_for's answer for an empty request under the named manifest, so
        /status applies exactly the rules /run does. The unauthenticated identity is a
        real key rather than None: if REQUIRE_AUTH is rolled back, unauthenticated callers
        can read each other's results, and nobody else's.
        """
        return self._grant_for({} if manifest_name is None else {"manifest": manifest_name}).owner

    def _grant_for(self, spec: dict):
        """Authenticate the caller and turn the request into a Grant.

        Raises oidc.InvalidToken (401), authorize.Denied (403) or pinned.Unavailable
        (502). Splitting them is deliberate: 401 means "I do not know who you are", 403
        means "I do, and no", 502 "I could not read the manifest you named".
        """
        header = self.headers.get("Authorization")
        if header is None and not REQUIRE_AUTH:
            # The rollback path (REQUIRE_AUTH=false). Unauthenticated callers get a fixed
            # Grant — pytorch/pytorch, the dispatcher's default model, and no effects — not
            # what any manifest grants. A request that NAMES a manifest is refused rather
            # than served under it: the manifest would not be applied, and nothing in the
            # result would say so. Keyed on presence, so `"manifest": ""` is refused too.
            if "manifest" in spec:
                raise oidc.InvalidToken("a request that names a manifest must carry a token")
            if spec.get("trusted_sha") or spec.get("trusted_ref"):
                raise authorize.Denied("trusted_sha and trusted_ref need a manifest")
            if spec.get("harness_args"):
                raise authorize.Denied("harness_args needs a manifest that runs a harness")
            return authorize.Grant(
                caller="unauthenticated",
                manifest="",
                workflow_ref="",
                clone_repo=authorize.V1_CLONE_REPO,
                model=authorize.V1_MODEL,
                task=spec.get("task", ""),
                task_file=spec.get("task_file", ""),
                ref=spec.get("ref", ""),
                # A selector, not a capability, so the unauthenticated path hands it over
                # like `ref`: it names a pull request of the v1 repository, the only one
                # this Grant clones.
                pr=spec.get("pr", 0),
                base=spec.get("base", ""),
            )
        claims = oidc.verify(oidc.bearer_token(header))
        return authorize.authorize(claims, spec, manifests())

    def _refuse(self, code: int, error: str) -> None:
        """Answer an error before the task starts. The rest of a multipart body is read
        and dropped first: a client sends its whole body before it reads the response,
        so answering mid-upload would reach it as a broken pipe instead of this answer."""
        if self._body is not None and not self._body.discard():
            self.close_connection = True  # unread bytes would be read as the next request
        self._send(code, {"error": error})

    def _respond(self, envelope: dict, files) -> None:
        """The finished task's response, multipart when the caller asked for it. A client
        that has gone away is the end of the exchange, handled here, so no traceback is
        left holding the files once this returns."""
        try:
            if "multipart/form-data" in self.headers.get("Accept", ""):
                self._send_with_files(envelope, files)
            else:
                self._send(200, envelope)
        except OSError:
            self.close_connection = True

    def _send_with_files(self, envelope: dict, files) -> None:
        """The envelope and the output files as one multipart/form-data response, written
        part by part so the files are not copied into a second buffer. The boundary is
        checked against every part: the task wrote the files and could not know it, but
        a collision would cut a file short without anyone noticing."""
        head = json.dumps(envelope).encode()
        boundary = uuid.uuid4().hex.encode()
        while any(boundary in data for data in (head, *(f.data for f in files))):
            boundary = uuid.uuid4().hex.encode()
        parts = [(b'form-data; name="envelope"', b"application/json", head)] + [
            # outputs.NAME_RE holds names to letters, digits and ._-/ : nothing to escape.
            (f'form-data; name="file"; filename="{f.name}"'.encode(), b"application/octet-stream", f.data)
            for f in files
        ]
        heads = [
            b"--" + boundary + b"\r\nContent-Disposition: " + disposition + b"\r\nContent-Type: " + kind + b"\r\n\r\n"
            for disposition, kind, _ in parts
        ]
        tail = b"--" + boundary + b"--\r\n"
        length = sum(len(h) + len(data) + 2 for h, (_, _, data) in zip(heads, parts, strict=True)) + len(tail)
        self.send_response(200)
        self.send_header("Content-Type", f"multipart/form-data; boundary={boundary.decode()}")
        self.send_header("Content-Length", str(length))
        self.end_headers()
        for h, (_, _, data) in zip(heads, parts, strict=True):
            self.wfile.write(h)
            self.wfile.write(data)
            self.wfile.write(b"\r\n")
        self.wfile.write(tail)

    def _read_inputs(self, limits) -> tuple[tasks.InputFile, ...]:
        """Every input file of a multipart /run, each capped as it is read. Raises
        multipart.TooLarge (413) or multipart.MultipartError (400)."""
        files: list[tasks.InputFile] = []
        total = 0
        while (headers := self._body.next_part()) is not None:
            name, filename = multipart.form_field(headers)
            if name != "file" or filename is None:
                raise multipart.MultipartError("after the request, each part must be a file named 'file'")
            if not INPUT_NAME_RE.fullmatch(filename):
                raise multipart.MultipartError(f"input file names must match {INPUT_NAME_RE.pattern}")
            if any(f.name == filename for f in files):
                raise multipart.MultipartError(f"input file {filename} is sent twice")
            if len(files) == limits.max_count:
                raise multipart.TooLarge(f"more than {limits.max_count} input files")
            room = limits.max_total_bytes - total
            try:
                data = self._body.read_body(min(limits.max_bytes, room))
            except multipart.TooLarge:
                if room < limits.max_bytes:
                    raise multipart.TooLarge(f"input files total more than {limits.max_total_bytes} bytes") from None
                raise multipart.TooLarge(f"input file {filename} is larger than {limits.max_bytes} bytes") from None
            total += len(data)
            files.append(tasks.InputFile(filename, data, hashlib.sha256(data).hexdigest()))
        self._body.finish()
        return tuple(files)

    def do_POST(self) -> None:
        # Per request: a keep-alive connection reuses this handler.
        self._body: multipart.Reader | None = None
        if self.path != "/run":
            self._send(404, {"error": "not found"})
            return
        try:
            spec = self._read_spec()
        except multipart.TooLarge as exc:
            self._refuse(413, str(exc))
            return
        except ValueError as exc:
            # json.JSONDecodeError and multipart.MultipartError are ValueError subclasses,
            # so a malformed body, a non-object body and a bad header all answer 400
            # rather than dropping the connection with no response at all.
            self._refuse(400, str(exc))
            return
        except OSError:  # the client went away mid-body; there is no one to answer
            self.close_connection = True
            return

        try:
            grant = self._grant_for(spec)
        except oidc.InvalidToken as exc:
            self._refuse(401, str(exc))
            return
        except authorize.Denied as exc:
            self._refuse(403, str(exc))
            return
        except pinned.Unavailable as exc:
            self._refuse(502, str(exc))
            return

        # authorize.py already refused an authenticated `repo` the manifest does not
        # allow; this catches the unauthenticated path, which is pinned to one repo. The
        # model is policy on both paths. Refused rather than ignored: a caller that asks
        # for a cheap model, gets the policy's, and is told nothing has been misled.
        #
        # Keyed on PRESENCE, not truthiness. `spec.get("repo")` skipped `"repo": ""`,
        # which disagrees with the policy repository as much as any other wrong value
        # does, and skipped `"model": ""` too — so the one `model` a caller could send
        # without a 403 was the one that silently meant "whatever you have configured".
        if "repo" in spec and spec["repo"] != grant.clone_repo:
            self._refuse(403, f"the repository to clone is set by policy ({grant.clone_repo}), not by the request")
            return

        if "model" in spec and spec["model"] != grant.model:
            self._refuse(403, "the model is set by policy, not by the request")
            return

        limits = grant.input_limits
        if (
            self._body is not None
            and self._body.remaining > limits.max_total_bytes + (limits.max_count + 1) * PART_OVERHEAD_BYTES
        ):
            self._refuse(413, f"input files total more than {limits.max_total_bytes} bytes")
            return

        task_id = tasks.start_task(grant.owner)
        if task_id is None:
            self._refuse(429, f"at capacity: {tasks.MAX_CONCURRENT_TASKS} tasks in flight")
            return

        # Read only now, with a slot held: the files sit in memory until they are written
        # to the pod and the response is sent, so the slot count is what bounds that
        # memory across callers. A refused upload keeps its slot until it has been
        # answered, which is after the files it read are gone.
        inputs: tuple[tasks.InputFile, ...] = ()
        refusal = None
        try:
            if self._body is not None:
                inputs = self._read_inputs(limits)
            if grant.task_file:
                _check_task_file(grant.task_file, inputs)
        except ValueError as exc:
            refusal = (413 if isinstance(exc, multipart.TooLarge) else 400, str(exc))
        except OSError:  # the client went away mid-upload
            refusal = (0, "")
        if refusal is not None:  # outside the handler, where no traceback holds the files
            try:
                if refusal[0]:
                    self._refuse(*refusal)
                else:
                    self.close_connection = True
            finally:  # a client gone while it is being answered must not keep the slot
                tasks.abandon(task_id)
            return

        # One line per admitted task, so who dispatched what is answerable from the pod
        # log rather than only from the claim that has since been deleted. Input files
        # are recorded by digest, which is what a caller can check its own copies against.
        files = "".join(f"; input {f.name} {len(f.data)} bytes sha256:{f.sha256}" for f in inputs)
        args = f"; harness_args {json.dumps(list(grant.harness_args))}" if grant.harness_args else ""
        at = f" at {grant.manifest_sha}" if grant.manifest_sha else ""
        print(
            f"[sandbox-dispatcher] task {task_id} granted to {grant.caller} under "
            f"{grant.manifest or 'no manifest'}{at} ({grant.workflow_ref or 'no workflow'}){files}{args}"
        )

        if spec.get("wait", True):
            try:
                envelope, files = tasks.run_and_record(task_id, grant, inputs, hold=True)
                del inputs
                self._respond(envelope, files)
                del envelope, files  # gone before the slot that bounds them is given back
            finally:
                tasks.release(task_id)
            return

        # Handed over in a box the worker empties, so once it is running nothing here
        # holds the files: the worker gives the slot back only after it has dropped them.
        handed_over = [inputs]
        del inputs
        tasks.run_in_background(task_id, grant, handed_over)
        self._send(202, {"task_id": task_id, "state": "running"})

    def log_message(self, fmt: str, *args) -> None:
        print(f"[sandbox-dispatcher] {fmt % args}")


class HTTPServerV6(ThreadingHTTPServer):
    # OSDC EKS is IPv6-only: the pod IP (and the readiness probe / Service target) are
    # IPv6, so the listener must bind :: — a default AF_INET server binds 0.0.0.0 and
    # is unreachable on this cluster.
    #
    # Threading, because a synchronous /run holds its connection for the length of a
    # task: without it one caller would block /healthz, the readiness probe would time
    # out, and the pod would be dropped from the Service mid-task.
    address_family = socket.AF_INET6
