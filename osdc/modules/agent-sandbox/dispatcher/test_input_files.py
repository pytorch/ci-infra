"""Input files on /run: a multipart body read under the manifest's caps, written into the
task pod through sandboxd's file API before the task starts.

Runs against the real HTTP surface and the fake API server and sandboxd from
test_dispatcher; sandboxd_files.write_file is replaced by a recorder (the real client is
tested in test_sandboxd_files.py).
"""

import dataclasses
import gc
import hashlib
import json
import socket
import threading
import urllib.error
import urllib.request
import weakref

import http_api
import manifest
import pytest
import sandboxd
import sandboxd_files
import tasks
import test_authorize
import test_oidc
from test_dispatcher import (  # noqa: F401  (fixtures)
    _opener,
    a_grant,
    checked_in_manifests,
    fake_k8s,
    grant_key,
    server,
    signed,
)

BOUNDARY = "Bnd0123"


def multipart_body(request: dict | bytes, files=(), *, first="request") -> bytes:
    """`files` is a list of (filename, bytes); a filename of None sends a part with no
    filename, and a tuple (name, filename, bytes) sends a part under another name."""
    raw = request if isinstance(request, bytes) else json.dumps(request).encode()
    parts = [(first, None, raw)] + [f if len(f) == 3 else ("file", *f) for f in files]
    out = b""
    for name, filename, data in parts:
        disposition = f'form-data; name="{name}"' + (f'; filename="{filename}"' if filename is not None else "")
        out += f"--{BOUNDARY}\r\nContent-Disposition: {disposition}\r\n\r\n".encode() + data + b"\r\n"
    return out + f"--{BOUNDARY}--\r\n".encode()


def post(url, body: bytes, headers=None):
    req = urllib.request.Request(  # noqa: S310  (loopback http:// built in-test)
        f"{url}/run",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={BOUNDARY}", **(headers or {})},
    )
    return json.loads(_opener.open(req, timeout=30).read())


def refused(url, body: bytes, headers=None) -> tuple[int, str]:
    with pytest.raises(urllib.error.HTTPError) as exc:
        post(url, body, headers)
    return exc.value.code, json.loads(exc.value.read())["error"]


def _eventually(check, seconds=5.0) -> bool:
    """The client has its answer before the handler gives the slot back, so wait for it."""
    for _ in range(int(seconds / 0.02)):
        if check():
            return True
        threading.Event().wait(0.02)
    return check()


@pytest.fixture
def pod_files(fake_k8s, monkeypatch):  # noqa: F811
    """What the dispatcher wrote into the pod, in order, interleaved with the run."""
    written = []
    monkeypatch.setattr(
        sandboxd_files, "write_file", lambda pod_ip, path, data: written.append(("write", pod_ip, path, data))
    )
    real_execute = sandboxd.execute

    def execute(pod_ip, **kwargs):
        written.append(("execute", pod_ip))
        return real_execute(pod_ip, **kwargs)

    monkeypatch.setattr(sandboxd, "execute", execute)
    return written


def test_files_are_written_into_the_pod_before_the_task_starts(server, pod_files, capsys):  # noqa: F811
    result = post(server, multipart_body({"task": "t"}, [("pr-diff.txt", b"\x00diff\xff"), ("b.json", b"{}")]))
    assert result["result"]["report"] == "ok"
    assert pod_files == [
        ("write", "fd00::42", "inputs/pr-diff.txt", b"\x00diff\xff"),
        ("write", "fd00::42", "inputs/b.json", b"{}"),
        ("execute", "fd00::42"),
    ]
    digest = hashlib.sha256(b"\x00diff\xff").hexdigest()
    assert f"input pr-diff.txt 6 bytes sha256:{digest}" in capsys.readouterr().out


def test_a_multipart_request_with_no_files_runs_like_a_json_one(server, pod_files):  # noqa: F811
    assert post(server, multipart_body({"task": "t"}))["result"]["report"] == "ok"
    assert pod_files == [("execute", "fd00::42")]


def test_a_json_request_writes_nothing(server, pod_files):  # noqa: F811
    req = urllib.request.Request(  # noqa: S310
        f"{server}/run", data=b'{"task": "t"}', headers={"Content-Type": "application/json"}
    )
    assert json.loads(_opener.open(req, timeout=30).read())["result"]["report"] == "ok"
    assert pod_files == [("execute", "fd00::42")]


def test_a_failed_write_fails_the_task_before_it_runs(server, fake_k8s, monkeypatch):  # noqa: F811
    def broken(pod_ip, path, data):
        raise sandboxd_files.SandboxdFileError("PUT inputs/a: HTTP 403, expected 204", status=403)

    monkeypatch.setattr(sandboxd_files, "write_file", broken)
    result = post(server, multipart_body({"task": "t"}, [("a", b"x")]))
    assert "HTTP 403" in result["errors"]["dispatch"]
    assert fake_k8s["executions"] == []
    assert fake_k8s["deleted"], "the claim is still deleted"


def test_files_sent_without_waiting_are_written_too(server, pod_files):  # noqa: F811
    accepted = post(server, multipart_body({"task": "t", "wait": False}, [("a", b"x")]))
    for _ in range(200):
        if tasks.status(accepted["task_id"], "unauthenticated")["state"] == "done":
            break
        threading.Event().wait(0.05)
    assert ("write", "fd00::42", "inputs/a", b"x") in pod_files


@pytest.mark.parametrize(
    ("files", "match"),
    [
        ([("a", b"x" * (1024 * 1024 + 1))], "input file a is larger than 1048576 bytes"),
        ([(f"f{i}", b"") for i in range(33)], "more than 32 input files"),
        # Inside the early Content-Length bound, so it is the running total that refuses it.
        (
            [(f"f{i}", b"x" * 1024 * 1024) for i in range(4)] + [("g", b"x")],
            "input files total more than 4194304 bytes",
        ),
    ],
)
def test_files_past_the_default_caps_are_413_and_nothing_runs(server, pod_files, files, match):  # noqa: F811
    code, error = refused(server, multipart_body({"task": "t"}, files))
    assert (code, error) == (413, match)
    assert pod_files == []
    assert _eventually(lambda: tasks.slots_in_use() == 0), "a refused upload gives its slot back"


def test_files_exactly_at_the_caps_are_accepted(server, pod_files):  # noqa: F811
    files = [(f"f{i}", b"x" * 1024 * 1024) for i in range(4)] + [(f"e{i}", b"") for i in range(28)]
    assert post(server, multipart_body({"task": "t"}, files))["result"]["report"] == "ok"
    assert len([p for p in pod_files if p[0] == "write"]) == 32


@pytest.mark.parametrize(
    ("files", "first", "match"),
    [
        ([], "file", "the first part must be the JSON request"),
        ([("../etc", b"x")], "request", "input file names must match"),
        ([(".bashrc", b"x")], "request", "input file names must match"),
        ([("a b", b"x")], "request", "input file names must match"),
        ([("a", b"x"), ("a", b"y")], "request", "input file a is sent twice"),
        ([(None, b"x")], "request", "each part must be a file named 'file'"),
        ([("other", "a", b"x")], "request", "each part must be a file named 'file'"),
    ],
)
def test_a_malformed_upload_is_400_and_nothing_runs(server, pod_files, files, first, match):  # noqa: F811
    code, error = refused(server, multipart_body({"task": "t"}, files, first=first))
    assert code == 400
    assert match in error
    assert pod_files == []
    assert _eventually(lambda: tasks.slots_in_use() == 0)


def test_a_bad_request_part_is_400(server, pod_files):  # noqa: F811
    assert refused(server, multipart_body(b"[1]"))[0] == 400
    code, error = refused(server, multipart_body(b"x" * (http_api.MAX_BODY_BYTES + 1)))
    assert code == 413
    assert "larger than" in error


def test_the_manifests_own_caps_apply_once_it_is_known(grant_key, server, pod_files, signed, monkeypatch):  # noqa: F811
    """Read under the manifest the request part names, not the defaults."""
    tight = dataclasses.replace(
        test_authorize.MANIFESTS["ciforge-experiments"],
        input_limits=manifest.InputLimits(max_count=1, max_bytes=4, max_total_bytes=4),
    )
    monkeypatch.setattr(http_api, "_MANIFESTS", {**test_authorize.MANIFESTS, "ciforge-experiments": tight})
    token = test_oidc.a_token(signed, **test_authorize.GOOD_CLAIMS)
    auth = {"Authorization": f"Bearer {token}"}
    request = test_authorize.GOOD_REQUEST
    assert post(server, multipart_body(request, [("a", b"1234")]), auth)["result"]["report"] == "ok"
    assert refused(server, multipart_body(request, [("a", b"12345")]), auth) == (
        413,
        "input file a is larger than 4 bytes",
    )
    assert refused(server, multipart_body(request, [("a", b"1"), ("b", b"2")]), auth) == (
        413,
        "more than 1 input files",
    )


def test_a_body_far_past_the_manifests_caps_is_refused_before_a_slot_is_taken(server, pod_files, monkeypatch):  # noqa: F811
    taken = []
    monkeypatch.setattr(tasks, "start_task", lambda owner: taken.append(owner))
    code, error = refused(server, multipart_body({"task": "t"}, [("a", b"x" * (5 * 1024 * 1024))]))
    assert (code, error) == (413, "input files total more than 4194304 bytes")
    assert taken == []


def _port(url) -> int:
    return int(url.rsplit(":", 1)[1])


def _head(length: int) -> bytes:
    return (
        f"POST /run HTTP/1.1\r\nHost: x\r\nContent-Type: multipart/form-data; boundary={BOUNDARY}\r\n"
        f"Content-Length: {length}\r\n\r\n"
    ).encode()


def test_a_content_length_past_any_manifests_ceiling_is_refused_before_reading(server):  # noqa: F811
    """The client sends headers only and keeps its side open: the answer must come
    without the dispatcher waiting for, or reading, any of the declared body."""
    with socket.create_connection(("::1", _port(server)), timeout=5) as sock:
        sock.sendall(_head(http_api.MAX_MULTIPART_BYTES + 1))
        assert b" 400 " in sock.recv(4096).split(b"\r\n")[0]


def _watch(monkeypatch):
    """Events for a slot being reserved and given back, to synchronise with the handler."""
    reserved, abandoned = threading.Event(), threading.Event()
    real_start, real_abandon = tasks.start_task, tasks.abandon

    def start(owner):
        task_id = real_start(owner)
        reserved.set()
        return task_id

    def abandon(task_id):
        real_abandon(task_id)
        abandoned.set()

    monkeypatch.setattr(tasks, "start_task", start)
    monkeypatch.setattr(tasks, "abandon", abandon)
    return reserved, abandoned


def test_a_client_that_hangs_up_mid_upload_gives_its_slot_back(server, pod_files, monkeypatch):  # noqa: F811
    reserved, abandoned = _watch(monkeypatch)
    body = multipart_body({"task": "t"}, [("a", b"x" * 100_000)])
    with socket.create_connection(("::1", _port(server)), timeout=5) as sock:
        sock.sendall(_head(len(body)) + body[:50_000])
        assert reserved.wait(5), "the request part was read and a slot reserved"
    assert abandoned.wait(5)
    assert tasks._TASKS == {}, "the reservation must not outlive the upload"
    assert pod_files == []


def test_a_client_gone_while_its_refusal_is_sent_gives_its_slot_back(server, pod_files, monkeypatch):  # noqa: F811
    _, abandoned = _watch(monkeypatch)

    def broken_send(self, code, payload):
        raise BrokenPipeError

    monkeypatch.setattr(http_api.Handler, "_send", broken_send)
    body = multipart_body({"task": "t"}, [("../a", b"x")])
    with socket.create_connection(("::1", _port(server)), timeout=5) as sock:
        sock.sendall(_head(len(body)) + body)
        sock.recv(4096)
    assert abandoned.wait(5)
    assert tasks._TASKS == {}


def test_a_background_task_holds_its_slot_until_it_has_dropped_its_inputs(server, pod_files, monkeypatch):  # noqa: F811
    released = []
    real_release = tasks.release

    def release(task_id):
        released.append(tasks.slots_in_use())
        real_release(task_id)

    monkeypatch.setattr(tasks, "release", release)
    task_id = post(server, multipart_body({"task": "t", "wait": False}, [("a", b"x")]))["task_id"]
    for _ in range(200):
        if released:
            break
        threading.Event().wait(0.05)
    assert released == [1], "still held when the run returned"
    assert _eventually(lambda: tasks.slots_in_use() == 0)
    assert tasks.status(task_id, "unauthenticated")["state"] == "done"


@pytest.mark.parametrize("sent", [20, 50_000], ids=["in-the-request-part", "in-a-file"])
def test_a_client_that_stalls_mid_upload_gives_its_slot_back(server, pod_files, monkeypatch, sent):  # noqa: F811
    """A socket timeout is an OSError, not a malformed body: no answer, but no leak."""
    monkeypatch.setattr(http_api.Handler, "timeout", 0.3)
    abandoned = []
    real_abandon = tasks.abandon
    monkeypatch.setattr(tasks, "abandon", lambda task_id: abandoned.append(task_id) or real_abandon(task_id))
    body = multipart_body({"task": "t"}, [("a", b"x" * 100_000)])
    with socket.create_connection(("::1", _port(server)), timeout=5) as sock:
        sock.sendall(_head(len(body)) + body[:sent])
        assert sock.recv(4096) == b"", "the dispatcher closes the connection without an answer"
    assert tasks._TASKS == {}
    assert len(abandoned) == (1 if sent > 1000 else 0), "a slot is reserved only once the request part is in"
    assert pod_files == []


def test_a_waited_task_holds_its_slot_until_its_response_is_sent(server, fake_k8s, monkeypatch):  # noqa: F811
    """Its inputs and its response are still in memory until then."""
    seen = []
    real_send = http_api.Handler._send

    def send(self, code, payload):
        seen.append(tasks.slots_in_use())
        real_send(self, code, payload)

    monkeypatch.setattr(http_api.Handler, "_send", send)
    post(server, multipart_body({"task": "t"}, [("a", b"x")]))
    assert seen == [1]
    assert _eventually(lambda: tasks.slots_in_use() == 0)


def test_a_background_task_is_the_only_holder_of_its_inputs_when_it_gives_its_slot_back(fake_k8s, monkeypatch):  # noqa: F811
    """The handler drops its reference before the worker starts; the worker drops its own
    before release(). Checked by object lifetime, not by slot counts."""
    f = tasks.InputFile("a", b"x" * 1000, "0" * 64)
    alive = weakref.ref(f)
    seen = []
    real_release = tasks.release

    def release(task_id):
        gc.collect()
        seen.append(alive())
        real_release(task_id)

    monkeypatch.setattr(tasks, "release", release)
    monkeypatch.setattr(sandboxd_files, "write_file", lambda pod_ip, path, data: None)
    task_id = tasks.start_task("o")
    handed_over = [(f,)]
    del f
    tasks.run_in_background(task_id, a_grant(), handed_over)
    for _ in range(200):
        if seen:
            break
        threading.Event().wait(0.05)
    assert seen == [None]


def test_no_input_is_written_past_the_deadline(fake_k8s, monkeypatch):  # noqa: F811
    """The first write uses up the time; the second must not start."""
    clock = [1000.0]
    monkeypatch.setattr(tasks.time, "monotonic", lambda: clock[0])
    written = []

    def slow_write(pod_ip, path, data):
        written.append(path)
        clock[0] += 10_000

    monkeypatch.setattr(sandboxd_files, "write_file", slow_write)
    inputs = (tasks.InputFile("a", b"1", ""), tasks.InputFile("b", b"2", ""))
    task_id = tasks.start_task("o")
    envelope, files = tasks.run_and_record(task_id, a_grant(), inputs, hold=True)
    tasks.release(task_id)
    assert written == ["inputs/a"]
    assert "did not finish" in envelope["errors"]["dispatch"]
    assert (envelope["state"], envelope["result"], files) == ("done", {}, [])
    assert fake_k8s["executions"] == []
    assert tasks.slots_in_use() == 0


def test_release_frees_a_held_slot_and_nothing_else():
    tasks._TASKS.clear()
    held = tasks.start_task("o")
    tasks._finish(held, {}, hold=True)
    assert tasks.slots_in_use() == 1
    tasks.release(held)
    tasks.release("missing")
    assert tasks.slots_in_use() == 0
    assert tasks.status(held, "o")["state"] == "done"


def test_an_early_refusal_still_reaches_a_client_mid_upload(server, monkeypatch):  # noqa: F811
    """At capacity, with 3 MiB still to send: the dispatcher reads the rest and answers
    429, so a client writing its whole body before reading gets the 429 it can retry."""
    monkeypatch.setattr(tasks, "MAX_CONCURRENT_TASKS", 0)
    code, error = refused(server, multipart_body({"task": "t"}, [("a", b"x" * (3 * 1024 * 1024))]))
    assert code == 429
    assert "at capacity" in error


def test_an_unauthenticated_upload_is_401_after_its_body_is_drained(server, monkeypatch):  # noqa: F811
    monkeypatch.setattr(http_api, "REQUIRE_AUTH", True)
    code, _ = refused(server, multipart_body(test_authorize.GOOD_REQUEST, [("a", b"x" * (2 * 1024 * 1024))]))
    assert code == 401


def test_the_multipart_ceiling_covers_the_largest_upload_a_manifest_can_allow():
    """Content-Length is checked against this before the manifest is known, so it must
    admit the biggest body the largest permitted limits produce, framing included."""
    files = [(f"{i:0128d}", b"") for i in range(manifest.MAX_INPUT_FILES_CEILING - 1)]
    files.append(("z" * 128, b"x" * manifest.MAX_INPUT_BYTES_CEILING))
    largest = multipart_body(b"x" * http_api.MAX_BODY_BYTES, files)
    assert len(largest) <= http_api.MAX_MULTIPART_BYTES


def test_abandon_drops_only_a_task_that_has_not_finished():
    tasks._TASKS.clear()
    running = tasks.start_task("o")
    done = tasks.start_task("o")
    tasks._finish(done, {})
    tasks.abandon(running)
    tasks.abandon(done)
    tasks.abandon("missing")
    assert running not in tasks._TASKS
    assert done in tasks._TASKS


# --- task_file: an input file as the task -------------------------------------------------


def test_task_file_names_an_input(server, pod_files, fake_k8s):  # noqa: F811
    prompt = b"# Triage PR 1\n" + b"x" * (100 * 1024)
    result = post(server, multipart_body({"task_file": "prompt.md"}, [("prompt.md", prompt)]))
    assert result["result"]["report"] == "ok"
    assert ("write", "fd00::42", "inputs/prompt.md", prompt) in pod_files
    env = fake_k8s["executions"][-1]["env"]
    assert env["SANDBOX_TASK_FILE"] == "prompt.md"
    assert env["SANDBOX_TASK"] == ""


def test_without_task_file_the_env_names_none(server, pod_files, fake_k8s):  # noqa: F811
    post(server, multipart_body({"task": "t"}, [("a.txt", b"x")]))
    assert fake_k8s["executions"][-1]["env"]["SANDBOX_TASK_FILE"] == ""


def test_task_and_task_file_is_400(server, pod_files):  # noqa: F811
    code, error = refused(server, multipart_body({"task": "t", "task_file": "p.md"}, [("p.md", b"x")]))
    assert (code, error) == (400, "send 'task' or 'task_file', not both")
    assert pod_files == []


def test_task_file_without_that_input_is_400(server, pod_files):  # noqa: F811
    code, error = refused(server, multipart_body({"task_file": "p.md"}, [("other.md", b"x")]))
    assert code == 400
    assert "'task_file' names p.md, which is not an input file of this request" in error
    assert pod_files == []


def test_empty_task_file_is_400(server, pod_files):  # noqa: F811
    code, error = refused(server, multipart_body({"task_file": "p.md"}, [("p.md", b"")]))
    assert (code, error) == (400, "'task_file' p.md is empty")
    assert pod_files == []


@pytest.mark.parametrize("name", ["../p.md", ".hidden", "a/b", 7, ""])
def test_task_file_name_is_checked(server, pod_files, name):  # noqa: F811
    code, _ = refused(server, multipart_body({"task_file": name}, [("p.md", b"x")]))
    assert code == 400
    assert pod_files == []
