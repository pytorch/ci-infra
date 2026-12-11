"""The post-run service: what it writes for a run, what it refuses, and its HTTP surface.

S3 is a fake `put`; s3_writer() is checked against a fake boto3, since the test env has
none and the image gets it from apt.
"""

import base64
import hashlib
import http.client
import json
import socket
import sys
import types
from threading import Thread

import postrun
import pytest

FINISHED_AT = 1_765_324_800  # 2025-12-10T00:00:00Z


def a_file(name: str, data: bytes) -> dict:
    return {"name": name, "sha256": hashlib.sha256(data).hexdigest(), "data": base64.b64encode(data).decode()}


RUN = {
    "task_id": "0123456789ab",
    "manifest": "ciforge-pr-review",
    "repo": "pytorch/pytorch",
    "finished_at": FINISHED_AT,
}


def a_body(run=None, files=None, record=None) -> dict:
    return {
        "run": RUN if run is None else run,
        "record": {"task_id": "0123456789ab", "state": "done", "errors": {}} if record is None else record,
        "files": [a_file("execution.json", b"[]"), a_file("stage-b/execution.json", b"{}")] if files is None else files,
    }


def encode(doc) -> bytes:
    return json.dumps(doc).encode()


TOKEN = "s3cr3t-token"  # noqa: S105  (a test fixture)
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture(autouse=True)
def cluster(monkeypatch, tmp_path):
    monkeypatch.setattr(postrun, "CLUSTER", "meta-staging-aws-ue1")
    token = tmp_path / "token"
    token.write_text(f"{TOKEN}\n")
    monkeypatch.setattr(postrun, "TOKEN_FILE", str(token))


PREFIX = "meta-staging-aws-ue1/ciforge-pr-review/pytorch/pytorch/2025-12-10/0123456789ab"


def test_a_run_becomes_its_files_then_its_record():
    prefix, objects = postrun.objects_for(encode(a_body()))
    assert prefix == PREFIX
    assert [k for k, _ in objects] == [
        f"{PREFIX}/files/execution.json",
        f"{PREFIX}/files/stage-b/execution.json",
        f"{PREFIX}/record.json",
    ]
    assert objects[0][1] == b"[]"
    record = json.loads(objects[-1][1])
    assert record == {
        "cluster": "meta-staging-aws-ue1",
        "run": a_body()["run"],
        "record": a_body()["record"],
        "files": [
            {"name": f["name"], "sha256": f["sha256"], "key": k}
            for f, (k, _) in zip(a_body()["files"], objects, strict=False)
        ],
    }


def test_a_run_with_no_files_still_gets_its_record():
    _, objects = postrun.objects_for(encode(a_body(files=[])))
    assert [k for k, _ in objects] == [f"{PREFIX}/record.json"]


@pytest.mark.parametrize(
    ("manifest", "key"),
    [
        ("", "_"),
        ("ciforge-experiments", "ciforge-experiments"),
        ("ciforge-pinned/pr-review", "ciforge-pinned.pr-review"),
    ],
)
def test_manifest_key(manifest, key):
    run = {**a_body()["run"], "manifest": manifest}
    prefix, _ = postrun.objects_for(encode(a_body(run=run)))
    assert prefix.split("/")[1] == key
    assert prefix.count("/") == PREFIX.count("/")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("task_id", "0123456789AB"),
        ("task_id", "../../x"),
        ("task_id", None),
        ("manifest", "a/b/c"),
        ("manifest", "Has.Dot"),
        ("manifest", None),
        ("repo", "pytorch"),
        ("repo", "pytorch/.."),
        ("repo", "../pytorch"),
        ("repo", "a/b/c"),
        ("finished_at", True),
        ("finished_at", -1),
        ("finished_at", "2025-12-10"),
    ],
)
def test_a_run_field_that_would_move_the_prefix_is_refused(field, value):
    run = {**a_body()["run"], field: value}
    with pytest.raises(postrun.BadRun):
        postrun.objects_for(encode(a_body(run=run)))


@pytest.mark.parametrize(
    "files",
    [
        "not a list",
        [a_file(f"f{i}", b"") for i in range(postrun.MAX_FILES + 1)],
        ["not an object"],
        [a_file("../escape", b"x")],
        [a_file("/abs", b"x")],
        [a_file("a", b"x"), a_file("a", b"y")],
        [{"name": "a", "data": base64.b64encode(b"x").decode()}],
        [{**a_file("a", b"x"), "data": "%%%"}],
        [{**a_file("a", b"x"), "data": 5}],
        [{**a_file("a", b"x"), "sha256": hashlib.sha256(b"y").hexdigest()}],
    ],
)
def test_a_bad_file_is_refused(files):
    with pytest.raises(postrun.BadRun):
        postrun.objects_for(encode(a_body(files=files)))


def test_a_name_too_long_for_an_s3_key_is_stored_by_hash_and_listed():
    """Eight 128-character components are a legal output name, and longer than S3 allows
    once the prefix is added: the file is still stored, under its digest."""
    name = "/".join(c * 128 for c in "abcdefgh")
    long_file = a_file(name, b"x")
    _, objects = postrun.objects_for(encode(a_body(files=[long_file, a_file("short", b"y")])))
    keys = [k for k, _ in objects]
    assert keys == [f"{PREFIX}/files-by-hash/{long_file['sha256']}", f"{PREFIX}/files/short", f"{PREFIX}/record.json"]
    assert all(len(k) <= postrun.MAX_KEY_BYTES for k in keys)
    assert objects[0][1] == b"x"
    assert json.loads(objects[-1][1])["files"][0] == {"name": name, "sha256": long_file["sha256"], "key": keys[0]}


def test_the_longest_prefix_still_leaves_room_for_a_hashed_key(monkeypatch):
    monkeypatch.setattr(postrun, "CLUSTER", "c" * 64)
    run = {**RUN, "manifest": f"{'m' * 63}/{'n' * 63}", "repo": f"{'o' * 100}/{'r' * 100}"}
    long_file = a_file("/".join("x" * 128 for _ in range(8)), b"x")
    _, objects = postrun.objects_for(encode(a_body(run=run, files=[long_file])))
    assert all(len(k) <= postrun.MAX_KEY_BYTES for k, _ in objects)


def test_a_deeply_nested_result_is_not_inflated_in_the_record():
    """Indentation would multiply a nested result's size; the record stays compact."""
    nested = "[" * 900 + ",".join(["0"] * 50_000) + "]" * 900
    record = {"task_id": "0123456789ab", "result": json.loads(nested)}
    body = encode(a_body(record=record, files=[]))
    _, objects = postrun.objects_for(body)
    assert len(objects[-1][1]) < 2 * len(body)


def test_the_listen_backlog_holds_every_pending_hand_off():
    """A slow upload must not fill the backlog with what queues behind it: at least every
    attempt of one hand-off from each of 4 dispatchers (3 + a rollout's surge), plus
    readiness probes. This is a floor, not a bound: timed-out attempts pile up over a
    long stall."""
    assert postrun.HTTPServerV6.request_queue_size >= 4 * 3 + 8


@pytest.mark.parametrize(
    "body",
    [b"not json", encode([]), encode({"run": {}, "files": []}), encode({"run": [], "record": {}, "files": []})],
)
def test_a_body_that_is_not_a_run_is_refused(body):
    with pytest.raises(postrun.BadRun):
        postrun.objects_for(body)


@pytest.fixture
def served(monkeypatch):
    """The real handler on an ephemeral IPv6 port; `writes` is what reached S3."""
    writes = []
    fail = {}

    def put(key, data):
        if "error" in fail:
            raise fail["error"]
        writes.append((key, data))

    monkeypatch.setattr(postrun.Handler, "put", staticmethod(put))
    httpd = postrun.HTTPServerV6(("::1", 0), postrun.Handler)
    Thread(target=httpd.serve_forever, daemon=True).start()
    yield types.SimpleNamespace(port=httpd.server_address[1], writes=writes, fail=fail)
    httpd.shutdown()
    httpd.server_close()


def call(port, method, path, body=None, headers=AUTH):
    conn = http.client.HTTPConnection("::1", port, timeout=10)
    conn.request(method, path, body=body, headers=headers)
    resp = conn.getresponse()
    out = resp.status, json.loads(resp.read())
    conn.close()
    return out


def test_post_stores_the_run(served):
    status, doc = call(served.port, "POST", "/v1/runs", encode(a_body()))
    assert (status, doc) == (200, {"stored": PREFIX})
    assert [k for k, _ in served.writes][-1] == f"{PREFIX}/record.json"
    assert len(served.writes) == 3


def test_a_bad_run_is_a_400_and_writes_nothing(served):
    status, doc = call(served.port, "POST", "/v1/runs", encode(a_body(run={})))
    assert status == 400
    assert "task_id" in doc["error"]
    assert served.writes == []


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN}, {"Authorization": f"Bearer {TOKEN}x"}],
)
def test_a_request_without_the_token_is_refused_and_writes_nothing(served, headers):
    assert call(served.port, "POST", "/v1/runs", encode(a_body()), headers)[0] == 401
    assert served.writes == []


def test_an_unreadable_token_file_refuses_every_request(served, monkeypatch, tmp_path):
    monkeypatch.setattr(postrun, "TOKEN_FILE", str(tmp_path / "absent"))
    assert call(served.port, "POST", "/v1/runs", encode(a_body()))[0] == 401
    (tmp_path / "blank").write_text("  \n")
    monkeypatch.setattr(postrun, "TOKEN_FILE", str(tmp_path / "blank"))
    assert call(served.port, "POST", "/v1/runs", encode(a_body()), {"Authorization": "Bearer "})[0] == 401
    assert served.writes == []


def test_a_failed_write_is_a_502_the_dispatcher_can_retry(served):
    served.fail["error"] = RuntimeError("AccessDenied")
    status, doc = call(served.port, "POST", "/v1/runs", encode(a_body()))
    assert (status, doc) == (502, {"error": "write failed: RuntimeError"})


def test_healthz_and_unknown_paths(served):
    assert call(served.port, "GET", "/healthz") == (200, {"ok": True})
    assert call(served.port, "GET", "/other")[0] == 404
    assert call(served.port, "POST", "/other", b"{}")[0] == 404


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Content-Length": "nope"}, 411),
        ({"Content-Length": "0"}, 413),
        ({"Content-Length": str(postrun.MAX_BODY_BYTES + 1)}, 413),
    ],
)
def test_content_length_is_checked_before_reading(served, headers, status):
    conn = http.client.HTTPConnection("::1", served.port, timeout=10)
    conn.putrequest("POST", "/v1/runs")
    for k, v in {**AUTH, **headers}.items():
        conn.putheader(k, v)
    conn.endheaders()
    assert conn.getresponse().status == status
    conn.close()


def test_a_body_shorter_than_its_length_is_refused(served):
    with socket.create_connection(("::1", served.port), timeout=10) as sock:
        sock.sendall(
            f"POST /v1/runs HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {TOKEN}\r\nContent-Length: 100\r\n\r\n{{}}".encode()
        )
        sock.shutdown(socket.SHUT_WR)
        reply = sock.recv(4096)
    assert reply.startswith(b"HTTP/1.0 400")
    assert served.writes == []


def test_a_read_error_is_a_400(monkeypatch, served):
    """Only the body read fails: the request line and headers come off the real stream."""
    original = postrun.Handler.setup

    def setup(self):
        original(self)

        def read(_n):
            raise OSError("reset")

        stream = self.rfile
        self.rfile = types.SimpleNamespace(read=read, readline=stream.readline, close=stream.close)

    monkeypatch.setattr(postrun.Handler, "setup", setup)
    status, doc = call(served.port, "POST", "/v1/runs", encode(a_body()))
    assert status == 400
    assert "could not read" in doc["error"]


def test_s3_writer_puts_into_the_bucket(monkeypatch):
    calls = {}

    class Client:
        def put_object(self, **kwargs):
            calls["put"] = kwargs

    def client(service, region_name, config):
        calls["client"] = (service, region_name, config)
        return Client()

    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=client))
    config_mod = types.SimpleNamespace(Config=lambda **kw: kw)
    monkeypatch.setitem(sys.modules, "botocore", types.SimpleNamespace(config=config_mod))
    monkeypatch.setitem(sys.modules, "botocore.config", config_mod)
    monkeypatch.setattr(postrun, "RUNS_BUCKET", "pytorch-agent-sandbox-runs-meta-staging-aws-ue1")
    monkeypatch.setattr(postrun, "RUNS_BUCKET_REGION", "us-east-1")

    postrun.s3_writer()("k/record.json", b"{}")
    service, region, config = calls["client"]
    assert (service, region) == ("s3", "us-east-1")
    assert config["retries"]["mode"] == "standard"
    assert calls["put"] == {
        "Bucket": "pytorch-agent-sandbox-runs-meta-staging-aws-ue1",
        "Key": "k/record.json",
        "Body": b"{}",
    }


def test_main_refuses_to_start_without_its_env(monkeypatch):
    monkeypatch.setattr(postrun, "RUNS_BUCKET", "")
    monkeypatch.setattr(postrun, "RUNS_BUCKET_REGION", "us-east-1")
    with pytest.raises(SystemExit, match="RUNS_BUCKET"):
        postrun.main()


def test_main_refuses_to_start_without_a_token(monkeypatch, tmp_path):
    monkeypatch.setattr(postrun, "RUNS_BUCKET", "b")
    monkeypatch.setattr(postrun, "RUNS_BUCKET_REGION", "us-east-1")
    monkeypatch.setattr(postrun, "TOKEN_FILE", str(tmp_path / "absent"))
    with pytest.raises(SystemExit, match="a token in"):
        postrun.main()


def test_main_serves_with_the_s3_writer(monkeypatch):
    monkeypatch.setattr(postrun, "RUNS_BUCKET", "b")
    monkeypatch.setattr(postrun, "RUNS_BUCKET_REGION", "us-east-1")
    monkeypatch.setattr(postrun.Handler, "put", None)
    written = []

    def marker(key, data):
        written.append((key, data))

    monkeypatch.setattr(postrun, "s3_writer", lambda: marker)
    served = {}

    class FakeServer:
        def __init__(self, address, handler):
            served["address"], served["handler"] = address, handler

        def serve_forever(self):
            served["served"] = True

    monkeypatch.setattr(postrun, "HTTPServerV6", FakeServer)
    postrun.main()
    assert served == {"address": ("::", postrun.PORT), "handler": postrun.Handler, "served": True}
    assert postrun.Handler.put is marker
    assert written == [("meta-staging-aws-ue1/_health", b"ok\n")]


def test_main_exits_before_serving_when_the_bucket_cannot_be_written(monkeypatch):
    """A pod that cannot write to the bucket must crashloop, which deploy.sh's rollout
    wait sees, rather than serve and fail every record."""
    monkeypatch.setattr(postrun, "RUNS_BUCKET", "b")
    monkeypatch.setattr(postrun, "RUNS_BUCKET_REGION", "us-east-1")

    def put(key, data):
        raise RuntimeError("AccessDenied")

    monkeypatch.setattr(postrun, "s3_writer", lambda: put)

    class FakeServer:
        def __init__(self, address, handler):
            raise AssertionError("must not serve")

    monkeypatch.setattr(postrun, "HTTPServerV6", FakeServer)
    with pytest.raises(SystemExit, match=r"cannot write to s3://b/meta-staging-aws-ue1/: RuntimeError: AccessDenied"):
        postrun.main()
