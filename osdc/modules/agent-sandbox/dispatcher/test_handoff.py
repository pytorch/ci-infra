"""The hand-off of a finished task to the post-run service: what is sent, the retries,
the pending-bytes budget, and that a task never waits on or fails because of it."""

import base64
import hashlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import authorize
import handoff
import http_api
import manifest
import outputs
import pytest
import tasks

GRANT = authorize.Grant(
    caller="pytorch/ciforge",
    manifest="ciforge-pr-review",
    workflow_ref="pytorch/ciforge/.github/workflows/review.yml@refs/heads/main",
    clone_repo="pytorch/pytorch",
    model="m",
    task="review it",
    ref="a" * 40,
    pr=7,
)


def a_file(name: str, data: bytes) -> outputs.OutputFile:
    return outputs.OutputFile(name, data, hashlib.sha256(data).hexdigest())


FILES = [a_file("execution.json", b"[1]")]
ENVELOPE = {"task_id": "0123456789ab", "state": "done", "errors": {}}


@pytest.fixture
def postrun(monkeypatch, tmp_path):
    """A stand-in post-run service. `replies` is the status of each successive call."""
    state = {"bodies": [], "auth": [], "replies": [], "logs": [], "sleeps": []}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            state["bodies"].append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            state["auth"].append(self.headers.get("Authorization"))
            code = state["replies"].pop(0) if state["replies"] else 200
            payload = json.dumps({"error": "nope"} if code != 200 else {"stored": "x"}).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    httpd = http_api.HTTPServerV6(("::1", 0), Handler)
    assert isinstance(httpd, ThreadingHTTPServer)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setattr(handoff, "POSTRUN_URL", f"http://[::1]:{httpd.server_address[1]}")
    monkeypatch.setattr(handoff, "_sleep", state["sleeps"].append)
    monkeypatch.setattr(handoff, "_log", state["logs"].append)
    monkeypatch.setattr(handoff, "_pending_bytes", 0)
    monkeypatch.setattr(handoff, "_pending_runs", 0)
    token = tmp_path / "token"
    token.write_text("tok\n")
    monkeypatch.setattr(handoff, "TOKEN_FILE", str(token))
    yield state
    httpd.shutdown()
    httpd.server_close()


def settle():
    """Wait for every started hand-off to finish (each releases its reservation last)."""
    deadline = time.monotonic() + 10
    while handoff._pending_runs and time.monotonic() < deadline:
        time.sleep(0.01)
    assert (handoff._pending_runs, handoff._pending_bytes) == (0, 0)


def test_the_body_is_what_postrun_accepts():
    doc = json.loads(handoff.body("0123456789ab", GRANT, ENVELOPE, FILES, 1_765_324_800))
    assert doc["record"] == ENVELOPE
    assert doc["run"] == {
        "task_id": "0123456789ab",
        "finished_at": 1_765_324_800,
        "caller": "pytorch/ciforge",
        "manifest": "ciforge-pr-review",
        "manifest_sha": "",
        "workflow_ref": GRANT.workflow_ref,
        "repo": "pytorch/pytorch",
        "ref": "a" * 40,
        "base": "",
        "pr": 7,
        "model": "m",
        "harness": "builtin",
        "task": "review it",
    }
    [f] = doc["files"]
    assert (f["name"], f["sha256"], base64.b64decode(f["data"])) == ("execution.json", FILES[0].sha256, b"[1]")


def test_nothing_is_sent_without_a_postrun_url(monkeypatch):
    monkeypatch.setattr(handoff, "POSTRUN_URL", "")
    assert handoff.submit("0123456789ab", GRANT, ENVELOPE, FILES) is False


def test_a_finished_task_is_delivered(postrun):
    assert handoff.submit("0123456789ab", GRANT, ENVELOPE, FILES) is True
    settle()
    [sent] = postrun["bodies"]
    assert sent["record"] == ENVELOPE
    assert postrun["auth"] == ["Bearer tok"]
    assert postrun["logs"] == []


def test_nothing_is_sent_without_a_token(postrun, monkeypatch, tmp_path):
    monkeypatch.setattr(handoff, "TOKEN_FILE", str(tmp_path / "absent"))
    assert handoff.submit("0123456789ab", GRANT, ENVELOPE, FILES) is True
    settle()
    assert postrun["bodies"] == []
    assert "not recorded after 3 attempts: no token" in postrun["logs"][0]


def test_a_token_rotated_between_attempts_is_picked_up(postrun, tmp_path):
    """The first attempt is refused with the old token; the retry reads the new one."""
    token = tmp_path / "token"

    def rotate(_delay):
        token.write_text("new\n")

    postrun["replies"] = [401]
    handoff._sleep = rotate  # the fixture's monkeypatch restores it
    handoff.submit("0123456789ab", GRANT, ENVELOPE, FILES)
    settle()
    assert postrun["auth"] == ["Bearer tok", "Bearer new"]
    assert postrun["logs"] == []


def test_a_5xx_is_retried(postrun):
    postrun["replies"] = [502, 503]
    handoff.submit("0123456789ab", GRANT, ENVELOPE, FILES)
    settle()
    assert len(postrun["bodies"]) == 3
    assert postrun["sleeps"] == list(handoff.RETRY_DELAYS_S)
    assert postrun["logs"] == []


def test_it_gives_up_after_the_last_attempt(postrun):
    postrun["replies"] = [500, 500, 500]
    handoff.submit("0123456789ab", GRANT, ENVELOPE, FILES)
    settle()
    assert len(postrun["bodies"]) == handoff.ATTEMPTS
    [log] = postrun["logs"]
    assert "not recorded after 3 attempts: HTTP 500" in log


def test_a_4xx_is_not_retried(postrun):
    postrun["replies"] = [400]
    handoff.submit("0123456789ab", GRANT, ENVELOPE, FILES)
    settle()
    assert len(postrun["bodies"]) == 1
    assert postrun["sleeps"] == []
    assert "refused, HTTP 400" in postrun["logs"][0]


def test_an_unreachable_service_is_retried_then_logged(postrun, monkeypatch):
    monkeypatch.setattr(handoff, "POSTRUN_URL", "http://[::1]:9")
    handoff.submit("0123456789ab", GRANT, ENVELOPE, FILES)
    settle()
    assert len(postrun["sleeps"]) == handoff.ATTEMPTS - 1
    assert "not recorded after 3 attempts" in postrun["logs"][0]


def test_the_pending_budget_skips_a_task_that_does_not_fit(postrun, monkeypatch):
    monkeypatch.setattr(handoff, "MAX_PENDING_BYTES", 10)
    monkeypatch.setattr(handoff, "_pending_bytes", 8)
    assert handoff.submit("0123456789ab", GRANT, ENVELOPE, FILES) is False
    assert "skipped" in postrun["logs"][0]
    assert handoff._pending_bytes == 8


def test_the_run_cap_skips_even_a_run_with_no_files(postrun, monkeypatch):
    """A run with no files reserves no bytes, so only the count bounds its thread."""
    monkeypatch.setattr(handoff, "_pending_runs", handoff.MAX_PENDING_RUNS)
    assert handoff.submit("0123456789ab", GRANT, ENVELOPE, []) is False
    assert "skipped" in postrun["logs"][0]
    assert handoff._pending_runs == handoff.MAX_PENDING_RUNS


def test_the_byte_budget_applies_even_when_nothing_is_pending(postrun):
    """The budget is the manifest's output ceiling: exactly that much is admitted, a byte
    more is not, with nothing else pending."""
    assert manifest.MAX_OUTPUT_BYTES_CEILING <= handoff.MAX_PENDING_BYTES
    assert handoff._reserve(handoff.MAX_PENDING_BYTES + 1) is False
    assert (handoff._pending_runs, handoff._pending_bytes) == (0, 0)
    assert handoff._reserve(handoff.MAX_PENDING_BYTES) is True
    handoff._release(handoff.MAX_PENDING_BYTES)
    assert (handoff._pending_runs, handoff._pending_bytes) == (0, 0)


def test_an_error_body_that_cannot_be_read_still_retries(postrun, monkeypatch):
    """A 503 whose body read fails is still a 503: retried, not dropped."""

    def stalled_read(self, *args):
        raise TimeoutError("body stalled")

    # HTTPError reaches read() through its wrapped file, so the class has no attribute to
    # replace: this adds one that shadows it.
    monkeypatch.setattr(handoff.urllib.error.HTTPError, "read", stalled_read, raising=False)
    postrun["replies"] = [503]
    handoff.submit("0123456789ab", GRANT, ENVELOPE, FILES)
    settle()
    assert len(postrun["bodies"]) == 2
    assert postrun["logs"] == []


def test_a_bug_while_sending_is_logged_and_gives_the_budget_back(postrun, monkeypatch):
    def broken(*_args):
        raise TypeError("boom")

    monkeypatch.setattr(handoff, "body", broken)
    assert handoff.submit("0123456789ab", GRANT, ENVELOPE, FILES) is True
    settle()
    assert postrun["logs"] == ["0123456789ab not recorded: TypeError: boom"]


def test_a_thread_that_cannot_start_gives_the_budget_back(postrun, monkeypatch):
    class NoThread:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(handoff.threading, "Thread", NoThread)
    assert handoff.submit("0123456789ab", GRANT, ENVELOPE, FILES) is False
    assert (handoff._pending_runs, handoff._pending_bytes) == (0, 0)
    assert "can't start new thread" in postrun["logs"][0]


def test_run_and_record_hands_over_the_envelope_it_returns(monkeypatch):
    """After the result is stored: /status already answers when the hand-off starts."""
    seen = {}

    def submit(task_id, grant, envelope, files):
        seen.update(task_id=task_id, grant=grant, envelope=envelope, files=files, status=tasks.status(task_id, "o"))
        return True

    monkeypatch.setattr(tasks, "_run_to_completion", lambda *_a: ({"answer": 1}, {}, FILES))
    monkeypatch.setattr(handoff, "submit", submit)
    monkeypatch.setitem(tasks._TASKS, "0123456789ab", {"state": "running", "owner": "o"})
    grant = authorize.Grant(
        caller="o", manifest="", workflow_ref="", clone_repo="r/r", model="m", task="t", ref="", pr=0
    )
    envelope, files = tasks.run_and_record("0123456789ab", grant)
    assert seen["envelope"] == envelope
    assert seen["status"] == envelope
    assert seen["files"] is files
    assert seen["grant"] is grant
    tasks._TASKS.pop("0123456789ab", None)
