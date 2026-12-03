"""Output files: collected from the pod after the run, returned in the /run response, and
the response envelope the dispatcher builds around what the task printed.

The collector runs against a fake of sandboxd_files; the HTTP tests use the real surface
and the fakes from test_dispatcher, whose `fake_k8s["outputs"]` is what the task left.
"""

import email.parser
import email.policy
import gc
import hashlib
import http.client
import json
import threading
import time
import urllib.request
import uuid
import weakref
from types import SimpleNamespace

import http_api
import manifest
import outputs
import pytest
import sandboxd
import sandboxd_files
import tasks
from test_dispatcher import _get, _opener, a_grant, checked_in_manifests, fake_k8s, server  # noqa: F401  (fixtures)

LATER = time.monotonic() + 3600


@pytest.fixture
def pod(monkeypatch):
    """The pod's outputs directory: `files` maps a relative name to bytes (None for no
    directory); `fail` makes a call raise."""
    state = {"files": {}, "dirs": [], "fail": {}, "reads": []}

    def list_files(pod_ip, path):
        assert path == "outputs"
        if "list" in state["fail"]:
            raise state["fail"]["list"]
        if state["files"] is None:
            return None
        entries = [sandboxd_files.Entry(d, 4096, True) for d in state["dirs"]]
        return entries + [sandboxd_files.Entry(n, len(d), False) for n, d in state["files"].items()]

    def read_file(pod_ip, path, max_bytes):
        name = path.removeprefix("outputs/")
        state["reads"].append((name, max_bytes))
        if name in state["fail"]:
            raise state["fail"][name]
        data = state["files"][name]
        if len(data) > max_bytes:
            raise sandboxd_files.TooLarge(f"reading {path}: larger than {max_bytes} bytes")
        return data

    monkeypatch.setattr(sandboxd_files, "list_files", list_files)
    monkeypatch.setattr(sandboxd_files, "read_file", read_file)
    return state


def collect(max_total=1000, deadline=LATER):
    files, problem = outputs.collect("fd00::42", max_total, deadline)
    return [(f.name, f.data) for f in files], problem


def test_no_outputs_directory_is_no_outputs_and_no_error(pod):
    pod["files"] = None
    assert collect() == ([], "")


def test_files_come_back_in_name_order_with_their_digests(pod):
    pod["files"] = {"b.json": b"{}", "a/transcript.jsonl": b"\x00\r\n", "a/z": b""}
    pod["dirs"] = ["a"]
    files, problem = outputs.collect("fd00::42", 1000, LATER)
    assert problem == ""
    assert [(f.name, f.data) for f in files] == [("a/transcript.jsonl", b"\x00\r\n"), ("a/z", b""), ("b.json", b"{}")]
    assert files[0].sha256 == hashlib.sha256(b"\x00\r\n").hexdigest()
    assert outputs.describe(files)[2] == {"name": "b.json", "bytes": 2, "sha256": hashlib.sha256(b"{}").hexdigest()}


def test_each_read_is_capped_by_what_is_left_of_the_total(pod):
    pod["files"] = {"a": b"x" * 600, "b": b"y" * 300}
    assert collect() == ([("a", b"x" * 600), ("b", b"y" * 300)], "")
    assert pod["reads"] == [("a", 1000), ("b", 400)]


@pytest.mark.parametrize("grows", [False, True], ids=["by-listing", "grew-after-listing"])
def test_outputs_past_the_total_keep_the_leading_files_and_say_so(pod, monkeypatch, grows):
    pod["files"] = {"a": b"x" * 600, "b": b"y" * 500, "c": b"z"}
    if grows:  # listed small, read large: the pod changed it in between
        real_list = sandboxd_files.list_files
        monkeypatch.setattr(
            sandboxd_files,
            "list_files",
            lambda pod_ip, path: [sandboxd_files.Entry(e.name, 1, e.is_dir) for e in real_list(pod_ip, path)],
        )
    files, problem = collect()
    assert files == [("a", b"x" * 600)]
    assert problem == "outputs total more than 1000 bytes; b and later files were not collected"
    # A file the listing already shows to be too big is not even requested.
    assert [name for name, _ in pod["reads"]] == (["a", "b"] if grows else ["a"])


@pytest.mark.parametrize("name", [".hidden", "a b", "a/../b", "-x", "a/" * 8 + "b", "é", "a\nb", 'a"b'])
def test_files_whose_names_are_not_plain_paths_are_skipped(pod, name):
    """Names reach a response header and a caller's disk."""
    pod["files"] = {name: b"bad", "ok.txt": b"good"}
    assert collect() == ([("ok.txt", b"good")], "1 file(s) with names that are not plain paths were skipped")


def test_a_backslash_name_is_skipped_and_reported_not_fatal_to_the_listing(monkeypatch):
    """sandboxd lists a name with a backslash as it is. Through the real listing, collect
    skips and reports that one file rather than losing every output."""
    rows = [{"name": "a\\b.txt", "size": 3, "type": "file"}, {"name": "ok.txt", "size": 4, "type": "file"}]

    def call(method, pod_ip, path, query=None, data=None, limit=0):
        if path == "outputs":
            return 200, json.dumps({"entries": rows}).encode()
        assert path == "outputs/ok.txt"
        return 200, b"good"

    monkeypatch.setattr(sandboxd_files, "_call", call)
    assert collect() == ([("ok.txt", b"good")], "1 file(s) with names that are not plain paths were skipped")


def test_a_name_eight_components_deep_is_fine(pod):
    name = "/".join("abcdefgh")
    pod["files"] = {name: b"x"}
    assert collect() == ([(name, b"x")], "")


def test_the_number_of_files_is_capped(pod, monkeypatch):
    monkeypatch.setattr(outputs, "MAX_FILES", 2)
    pod["files"] = {"a": b"", "b": b"", "c": b""}
    assert collect() == ([("a", b""), ("b", b"")], "only the first 2 of 3 files were collected")


def test_a_failed_read_keeps_what_came_before_it(pod):
    pod["files"] = {"a": b"1", "b": b"2", "c": b"3"}
    pod["fail"]["b"] = sandboxd_files.SandboxdFileError("GET outputs/b: HTTP 500, expected 200", status=500)
    files, problem = collect()
    assert files == [("a", b"1")]
    assert problem.startswith("b and later files were not collected: sandboxd files: GET outputs/b: HTTP 500")


def test_a_failed_listing_is_reported(pod):
    pod["fail"]["list"] = sandboxd.SandboxdError("unreachable")
    assert collect() == ([], "could not list outputs: unreachable")


def test_nothing_is_requested_once_the_deadline_has_passed(pod, monkeypatch):
    listed = []
    real_list = sandboxd_files.list_files
    monkeypatch.setattr(sandboxd_files, "list_files", lambda *a: listed.append(a) or real_list(*a))
    pod["files"] = {"a": b"1"}
    assert collect(deadline=time.monotonic() - 1) == ([], "ran out of time before collecting outputs")
    assert listed == []
    assert pod["reads"] == []


def test_collection_stops_at_the_deadline_between_files(pod, monkeypatch):
    pod["files"] = {"a": b"1", "b": b"2"}
    clock = [0.0]
    monkeypatch.setattr(outputs.time, "monotonic", lambda: clock[0])
    real_read = sandboxd_files.read_file

    def slow_read(*a):
        clock[0] += 100
        return real_read(*a)

    monkeypatch.setattr(sandboxd_files, "read_file", slow_read)
    assert collect(deadline=50) == ([("a", b"1")], "ran out of time after 1 file(s)")


# --- the run, the envelope and the response ----------------------------------------


def test_outputs_are_collected_after_a_failed_run_too(fake_k8s):  # noqa: F811
    """A failed run's transcript is how it gets debugged."""
    fake_k8s["outputs"] = {"transcript.jsonl": b"t"}
    fake_k8s["exit_code"] = 1
    _, errors, files = tasks._run_to_completion("abc123abc123", a_grant())
    assert errors == {"dispatch": "task exited 1"}
    assert [f.name for f in files] == ["transcript.jsonl"]


def test_outputs_are_not_collected_when_the_run_never_returned(fake_k8s, monkeypatch):  # noqa: F811
    def boom(pod_ip, **kwargs):
        raise sandboxd.SandboxdError("UNAVAILABLE")

    monkeypatch.setattr(sandboxd, "execute", boom)
    collected = []
    monkeypatch.setattr(outputs, "collect", lambda *a: collected.append(a) or ([], ""))
    fake_k8s["outputs"] = {"transcript.jsonl": b"t"}
    _, errors, files = tasks._run_to_completion("abc123abc123", a_grant())
    assert files == []
    assert collected == []
    assert "UNAVAILABLE" in errors["dispatch"]


def test_a_problem_collecting_outputs_is_the_dispatchers_error(fake_k8s, monkeypatch):  # noqa: F811
    grant = a_grant()
    small = type(grant)(**{**grant.__dict__, "output_limits": manifest.OutputLimits(max_total_bytes=2)})
    fake_k8s["outputs"] = {"a": b"abc"}
    result, errors, files = tasks._run_to_completion("abc123abc123", small)
    assert result == {"cloned": True, "report": "ok"}
    assert errors == {"outputs": "outputs total more than 2 bytes; a and later files were not collected"}
    assert files == []


def _run(url, accept=None):
    headers = {"Content-Type": "application/json"}
    if accept:
        headers["Accept"] = accept
    req = urllib.request.Request(f"{url}/run", data=b'{"task": "t"}', headers=headers)  # noqa: S310
    with _opener.open(req, timeout=30) as resp:
        return resp.headers.get("Content-Type"), resp.read()


def test_a_json_caller_is_told_about_outputs_but_gets_no_bytes(server, fake_k8s):  # noqa: F811
    fake_k8s["outputs"] = {"verdict.json": b'{"ok": 1}'}
    kind, raw = _run(server)
    assert kind == "application/json"
    body = json.loads(raw)
    digest = hashlib.sha256(b'{"ok": 1}').hexdigest()
    assert body["outputs"] == [{"name": "verdict.json", "bytes": 9, "sha256": digest}]
    assert _get(f"{server}/status/{body['task_id']}")["outputs"] == body["outputs"]


def _parts(kind: str, raw: bytes):
    message = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
        b"Content-Type: " + kind.encode() + b"\r\n\r\n" + raw
    )
    return [
        (p.get_param("name", header="content-disposition"), p.get_filename(), p.get_content())
        for p in message.iter_parts()
    ]


def test_a_multipart_caller_gets_the_envelope_then_every_file_byte_for_byte(server, fake_k8s):  # noqa: F811
    fake_k8s["outputs"] = {"a/transcript.jsonl": b"\x00\xff\r\n--not-a-boundary\r\n", "verdict.json": b"{}"}
    kind, raw = _run(server, accept="multipart/form-data")
    assert kind.startswith("multipart/form-data; boundary=")
    parts = _parts(kind, raw)
    assert [(name, filename) for name, filename, _ in parts] == [
        ("envelope", None),
        ("file", "a/transcript.jsonl"),
        ("file", "verdict.json"),
    ]
    envelope = json.loads(parts[0][2])
    assert envelope["result"] == {"cloned": True, "report": "ok"}
    assert [o["name"] for o in envelope["outputs"]] == ["a/transcript.jsonl", "verdict.json"]
    assert parts[1][2] == b"\x00\xff\r\n--not-a-boundary\r\n"
    assert parts[2][2] == b"{}"


def test_the_boundary_never_appears_in_a_file(server, fake_k8s, monkeypatch):  # noqa: F811
    """The task wrote the files; a boundary inside one would cut it short silently."""
    taken, fresh = uuid.UUID(int=1), uuid.UUID(int=2)
    draws = [taken, fresh]
    monkeypatch.setattr(http_api, "uuid", SimpleNamespace(uuid4=lambda: draws.pop(0)))
    fake_k8s["outputs"] = {"evil.txt": b"before " + taken.hex.encode() + b" after"}
    kind, raw = _run(server, accept="multipart/form-data")
    assert draws == [], "the first boundary was found in the file and replaced"
    assert kind.endswith(f"boundary={fresh.hex}")
    assert _parts(kind, raw)[1][2] == b"before " + taken.hex.encode() + b" after"


@pytest.mark.parametrize("accept", [None, "multipart/form-data"])
def test_output_bytes_are_gone_before_the_slot_is_given_back_even_if_the_client_left(
    server,  # noqa: F811
    fake_k8s,  # noqa: F811
    monkeypatch,
    accept,
):
    """The slot is what bounds this memory across callers: a client that hung up must not
    leave the files referenced, by a local or a traceback, after release()."""
    box = [outputs.OutputFile("a", b"x" * 1000, "0" * 64)]
    alive = weakref.ref(box[0])
    monkeypatch.setattr(outputs, "collect", lambda *a: ([box.pop()], "") if box else ([], ""))

    def gone(self, *args):
        raise BrokenPipeError

    monkeypatch.setattr(http_api.Handler, "_send", gone)
    monkeypatch.setattr(http_api.Handler, "_send_with_files", gone)
    seen, released = [], threading.Event()
    real_release = tasks.release

    def release(task_id):
        gc.collect()
        seen.append(alive())
        real_release(task_id)
        released.set()

    monkeypatch.setattr(tasks, "release", release)
    with pytest.raises(http.client.RemoteDisconnected):  # closed without an answer
        _run(server, accept=accept)
    assert released.wait(5)
    assert seen == [None]
    assert tasks.slots_in_use() == 0


def test_a_background_tasks_output_bytes_are_gone_before_its_slot_is_given_back(server, fake_k8s, monkeypatch):  # noqa: F811
    box = [outputs.OutputFile("a", b"x" * 1000, "0" * 64)]
    alive = weakref.ref(box[0])
    monkeypatch.setattr(outputs, "collect", lambda *a: ([box.pop()], "") if box else ([], ""))
    seen, released = [], threading.Event()
    real_release = tasks.release

    def release(task_id):
        gc.collect()
        seen.append(alive())
        real_release(task_id)
        released.set()

    monkeypatch.setattr(tasks, "release", release)
    req = urllib.request.Request(  # noqa: S310
        f"{server}/run", data=b'{"task": "t", "wait": false}', headers={"Content-Type": "application/json"}
    )
    _opener.open(req, timeout=30).read()
    assert released.wait(5)
    assert seen == [None]


def test_a_waited_multipart_response_holds_the_slot_until_sent(server, fake_k8s, monkeypatch):  # noqa: F811
    seen = []
    real = http_api.Handler._send_with_files

    def send(self, envelope, files):
        seen.append(tasks.slots_in_use())
        real(self, envelope, files)

    monkeypatch.setattr(http_api.Handler, "_send_with_files", send)
    released = threading.Event()
    real_release = tasks.release
    monkeypatch.setattr(tasks, "release", lambda task_id: (real_release(task_id), released.set()))
    fake_k8s["outputs"] = {"a": b"x"}
    _run(server, accept="multipart/form-data")
    assert seen == [1]
    assert released.wait(5)  # the client can finish reading before the handler releases
    assert tasks.slots_in_use() == 0
