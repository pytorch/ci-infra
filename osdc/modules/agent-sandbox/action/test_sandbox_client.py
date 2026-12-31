"""The GitHub Action client, against a fake token service and dispatcher on loopback."""

from __future__ import annotations

import email.parser
import email.policy
import hashlib
import json
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import MappingProxyType

import pytest
import sandbox_client
from sandbox_client import ClientError


def envelope(task_id="0123456789ab", report="ok", errors=None, task_errors=None):
    """A finished /run reply as the dispatcher builds it."""
    result = {"report": report}
    if task_errors is not None:
        result["errors"] = task_errors
    return {"task_id": task_id, "state": "done", "errors": errors or {}, "inputs": [], "outputs": [], "result": result}


@pytest.fixture
def fake():
    """One loopback server playing both GitHub's token endpoint and the dispatcher."""
    state = {
        "run": [(200, envelope(report="looks fine"))],
        "requests": [],
        "token": "tok",
    }

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, payload, raw=None):
            body = raw if raw is not None else json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.startswith("/token"):
                state["requests"].append(("token", self.path, self.headers.get("Authorization")))
                self._send(200, {"value": state["token"]})
            elif self.path == "/healthz":
                self._send(200, {"status": "ok", "in_flight": 6, "capacity": 6})
            else:
                self._send(404, {})

        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            kind = self.headers.get("Content-Type", "")
            state["accept"] = self.headers.get("Accept")
            if kind.startswith("multipart/"):
                message = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
                    b"Content-Type: " + kind.encode() + b"\r\n\r\n" + raw
                )
                parts = list(message.iter_parts())
                body = json.loads(parts[0].get_content())
                state["uploads"] = [(p.get_filename(), p.get_content()) for p in parts[1:]]
            else:
                body = json.loads(raw)
            state["requests"].append(("run", body, self.headers.get("Authorization")))
            code, payload = state["run"].pop(0) if len(state["run"]) > 1 else state["run"][0]
            if isinstance(payload, tuple):  # (content type, raw body)
                self.send_response(code)
                self.send_header("Content-Type", payload[0])
                self.send_header("Content-Length", str(len(payload[1])))
                self.end_headers()
                self.wfile.write(payload[1])
            elif payload is None:
                self._send(code, None, raw=b"not json")
            elif isinstance(payload, bytes):
                self._send(code, None, raw=payload)
            else:
                self._send(code, payload)

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    state["base"] = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield state
    httpd.shutdown()
    httpd.server_close()


def env_for(fake, tmp_path, **inputs):
    env = {
        "ACTIONS_ID_TOKEN_REQUEST_URL": f"{fake['base']}/token?api-version=2.0",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "runtime-bearer",
        "INPUT_MANIFEST": "ciforge-pr-review",
        "INPUT_TASK": "Review this change.",
        "INPUT_ENDPOINT": fake["base"],
        "INPUT_MAX_WAIT": "30",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(tmp_path / "out"),
    }
    env.update({f"INPUT_{k.upper()}": v for k, v in inputs.items()})
    return env


OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def run(env):
    return sandbox_client.main(env, opener=OPENER, token_opener=OPENER)


def outputs(tmp_path) -> dict:
    lines = (tmp_path / "out").read_text().splitlines()
    parsed, i = {}, 0
    while i < len(lines):
        name, delimiter = lines[i].split("<<")
        end = lines.index(delimiter, i + 1)
        parsed[name] = "\n".join(lines[i + 1 : end])
        i = end + 1
    return parsed


@pytest.mark.parametrize("reported", [None, "b" * 40, "a" * 40])
def test_trusted_sha_must_be_confirmed(fake, tmp_path, reported):
    sha = "a" * 40
    if reported:
        fake["run"][0][1]["result"]["trusted_sha"] = reported
    assert run(env_for(fake, tmp_path, trusted_sha=sha, trusted_ref="refs/heads/main")) == (0 if reported == sha else 1)
    assert fake["requests"][-1][1]["trusted_sha"] == sha
    assert fake["requests"][-1][1]["trusted_ref"] == "refs/heads/main"


def test_a_finished_task_writes_its_outputs(fake, tmp_path, capsys):
    assert run(env_for(fake, tmp_path, repo="pytorch/test-infra", ref="main", base="a" * 40)) == 0
    out = outputs(tmp_path)
    assert out["task-id"] == "0123456789ab"
    assert out["report"] == "looks fine"
    assert json.loads(Path(out["result-file"]).read_text())["result"]["report"] == "looks fine"
    kind, body, auth = fake["requests"][-1]
    assert kind == "run"
    assert body == {
        "manifest": "ciforge-pr-review",
        "task": "Review this change.",
        "wait": True,
        "repo": "pytorch/test-infra",
        "ref": "main",
        "base": "a" * 40,
    }
    assert auth == "Bearer tok"
    assert "::add-mask::tok" in capsys.readouterr().out


def test_the_token_is_minted_for_the_dispatcher_audience(fake, tmp_path):
    run(env_for(fake, tmp_path))
    kind, path, auth = fake["requests"][0]
    assert kind == "token"
    assert path == "/token?api-version=2.0&audience=agent-service"
    assert auth == "bearer runtime-bearer"


def test_a_token_url_without_a_query_gets_one(fake, tmp_path):
    env = env_for(fake, tmp_path)
    env["ACTIONS_ID_TOKEN_REQUEST_URL"] = f"{fake['base']}/token"
    run(env)
    assert fake["requests"][0][1] == "/token?audience=agent-service"


def test_an_accepted_task_returns_the_id_without_a_report(fake, tmp_path):
    fake["run"] = [(202, {"task_id": "0123456789ab", "state": "running"})]
    assert run(env_for(fake, tmp_path, wait="false")) == 0
    out = outputs(tmp_path)
    assert out["task-id"] == "0123456789ab"
    assert "report" not in out
    assert fake["requests"][-1][1]["wait"] is False


def test_a_report_cannot_inject_outputs(fake, tmp_path):
    fake["run"] = [(200, envelope(report="x\nEOF\ninjected<<EOF\nboom\nEOF"))]
    assert run(env_for(fake, tmp_path)) == 0
    out = outputs(tmp_path)
    assert set(out) == {"task-id", "result-file", "report", "outputs-dir", "conclusion"}
    assert "injected<<EOF" in out["report"]


def test_task_controlled_text_cannot_start_a_workflow_command(fake, tmp_path, capsys):
    fake["run"] = [(200, envelope(task_id="x\n::stop-commands::t", task_errors={"e": "a\n::add-mask::b"}))]
    assert run(env_for(fake, tmp_path)) == 1
    lines = capsys.readouterr().out.splitlines()
    assert not any(line.startswith(("::stop-commands", "::add-mask::b")) for line in lines)


@pytest.mark.parametrize("task_id", ["x\n::stop-commands::t", "0123456789ab\n", "0123456789AB", 12345, None], ids=repr)
def test_a_malformed_task_id_fails_the_step_and_never_reaches_an_output(fake, tmp_path, capsys, task_id):
    fake["run"] = [(200, envelope(task_id=task_id))]
    assert run(env_for(fake, tmp_path)) == 1
    assert outputs(tmp_path)["task-id"] == ""
    assert "no well-formed task id" in capsys.readouterr().out


@pytest.mark.parametrize("code", [200, 202])
@pytest.mark.parametrize("body", [b"", b"[]", b"null", b'"ok"'], ids=repr)
def test_a_success_without_a_json_object_fails_the_step(fake, tmp_path, capsys, code, body):
    fake["run"] = [(code, body)]
    assert run(env_for(fake, tmp_path)) == 1
    assert "without a JSON object body" in capsys.readouterr().out
    assert not (tmp_path / "out").exists()
    assert [r[0] for r in fake["requests"]].count("run") == 1  # not retried


def test_an_error_reason_cannot_start_a_workflow_command(fake, tmp_path, capsys):
    fake["run"] = [(403, {"error": "no\n::add-mask::secret"})]
    assert run(env_for(fake, tmp_path)) == 1
    assert "%0A::add-mask::secret" in capsys.readouterr().out


def test_two_invocations_keep_two_result_files(fake, tmp_path):
    run(env_for(fake, tmp_path))
    first = outputs(tmp_path)["result-file"]
    (tmp_path / "out").unlink()
    run(env_for(fake, tmp_path))
    assert outputs(tmp_path)["result-file"] != first


def test_429_is_retried_then_succeeds(fake, tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox_client.time, "sleep", lambda s: None)
    fake["run"] = [(429, {"error": "at capacity"}), (200, envelope())]
    assert run(env_for(fake, tmp_path)) == 0
    assert [r[0] for r in fake["requests"]].count("run") == 2
    assert [r[0] for r in fake["requests"]].count("token") == 2, "a fresh token per attempt"


def test_429_gives_up_when_the_budget_is_spent(fake, tmp_path, capsys):
    fake["run"] = [(429, {"error": "at capacity"})]
    assert run(env_for(fake, tmp_path, max_wait="0")) == 1
    err = capsys.readouterr().out
    assert "HTTP 429" in err
    assert "in_flight" in err, "the failure carries a /healthz reading"


@pytest.mark.parametrize(
    ("clock_values", "mints"),
    [([0.0, 1.0, 30.0], 1), ([0.0, 1.0, 29.0, 30.0], 2)],
    ids=["expired-while-sleeping", "expired-while-minting"],
)
def test_no_retry_is_sent_after_the_budget_expires(clock_values, mints):
    """Sleeping out the remainder (or waiting on a slow token mint) and then posting
    anyway would admit a task past the budget the caller set. A budget spent by the
    sleep also mints no token: that request can take its whole timeout, and its failure
    would be reported instead of the 429."""
    clock = iter(clock_values).__next__
    posts = []
    tokens = []

    class Opener:
        def open(self, request, timeout):
            posts.append(request.full_url)
            raise sandbox_client.urllib.error.HTTPError(request.full_url, 429, "busy", {}, None)

    class CountingTokenOpener(_TokenOpener):
        def open(self, request, timeout):
            tokens.append(request.full_url)
            return super().open(request, timeout)

    status, *_ = sandbox_client.call_run(
        Opener(), CountingTokenOpener(), _TOKEN_ENV, "http://d", {}, 30, sleep=lambda s: None, clock=clock
    )
    assert status == 429
    assert len(posts) == 1
    assert len(tokens) == mints


def test_the_real_sleep_is_patchable(monkeypatch):
    """`call_run` looks `time.sleep` up per call, so patching the module reaches the
    retry wait — a default argument would have bound the real function at import."""
    slept = []
    monkeypatch.setattr(sandbox_client.time, "sleep", slept.append)
    clock = iter([0.0, 1.0, 2.0, 3.0, 4.0]).__next__
    answers = iter([sandbox_client.urllib.error.HTTPError("http://d/run", 429, "busy", {}, None)])

    class Opener:
        def open(self, request, timeout):
            error = next(answers, None)
            if error:
                raise error

            class R:
                status = 200
                headers = MappingProxyType({})

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self, n):
                    return b'{"task_id": "0123456789ab"}'

            return R()

    status, *_ = sandbox_client.call_run(Opener(), _TokenOpener(), _TOKEN_ENV, "http://d", {}, 30, clock=clock)
    assert status == 200
    assert len(slept) == 1


class _TokenOpener:
    def open(self, request, timeout):
        class R:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n):
                return b'{"value": "t"}'

        return R()


_TOKEN_ENV = {"ACTIONS_ID_TOKEN_REQUEST_URL": "http://t/x", "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "b"}


def test_the_backoff_is_bounded_by_the_budget():
    # start, first 429, before the second mint, after it, second 429, before the third
    # mint (past the budget, so the call ends): two requests, the last wait capped at 0.5 s.
    clock = iter([0.0, 1.0, 2.0, 29.0, 29.5, 31.0]).__next__
    slept = []

    class Opener:
        def open(self, request, timeout):
            raise sandbox_client.urllib.error.HTTPError(request.full_url, 429, "busy", {}, None)

    env = {"ACTIONS_ID_TOKEN_REQUEST_URL": "http://t/x", "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "b"}

    class TokenOpener:
        def open(self, request, timeout):
            class R:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self, n):
                    return b'{"value": "t"}'

            return R()

    status, *_ = sandbox_client.call_run(
        Opener(), TokenOpener(), env, "http://d", {}, 30, sleep=slept.append, clock=clock
    )
    assert status == 429
    assert all(s <= 30 for s in slept)
    assert slept[-1] <= 1.0, "the last wait is capped by what is left of the budget"


@pytest.mark.parametrize("code", [400, 401, 403, 500])
def test_other_errors_are_not_retried(fake, tmp_path, code, capsys):
    fake["run"] = [(code, {"error": "nope"})]
    assert run(env_for(fake, tmp_path)) == 1
    assert [r[0] for r in fake["requests"]].count("run") == 1
    assert f"HTTP {code}: nope" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("errors", "task_errors", "named"),
    [({}, {"clone": "boom"}, "task.clone"), ({"dispatch": "boom"}, {}, "dispatcher.dispatch")],
)
def test_a_task_that_reported_errors_fails_the_step_but_keeps_its_outputs(
    fake, tmp_path, capsys, errors, task_errors, named
):
    fake["run"] = [(200, envelope(errors=errors, task_errors=task_errors))]
    assert run(env_for(fake, tmp_path)) == 1
    assert outputs(tmp_path)["task-id"] == "0123456789ab"
    assert named in capsys.readouterr().out


def test_rejected_effects_warn_but_do_not_fail_the_step(fake, tmp_path, capsys):
    fake["run"] = [
        (
            200,
            {**envelope(errors={"effects": "#1: title too long"}), "effects": [{"effect": "pr_comment"}]},
        )
    ]
    assert run(env_for(fake, tmp_path)) == 0
    assert "::warning::the task finished with warnings" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("errors", "task_errors", "code"),
    [
        ({"outputs": "too big"}, None, 0),  # collected after the agent proposed: a warning
        ({"effects": "#1 rejected"}, None, 0),
        ({}, {"effects": "proposals dropped"}, 0),
        ({}, {"outputs": "x"}, 1),  # a task error of that name is still the task's error
        ({}, {"clone.effects": "x"}, 1),  # a dotted key does not pass for a warning
        ({"dispatch": "x", "outputs": "y"}, None, 1),
    ],
)
def test_only_the_known_diagnostics_are_warnings(fake, tmp_path, errors, task_errors, code):
    fake["run"] = [(200, envelope(errors=errors, task_errors=task_errors))]
    assert run(env_for(fake, tmp_path)) == code


@pytest.mark.parametrize("where", ["errors", "task_errors"])
def test_non_dict_errors_are_still_fatal(fake, tmp_path, where):
    fake["run"] = [(200, envelope(**{where: "boom"}))]
    assert run(env_for(fake, tmp_path)) == 1


def test_a_reply_without_a_result_object_has_an_empty_report(fake, tmp_path):
    fake["run"] = [(200, {"task_id": "0123456789ab", "state": "done", "errors": {}, "result": "x"})]
    assert run(env_for(fake, tmp_path)) == 0
    assert outputs(tmp_path)["report"] == ""


def test_a_transport_failure_is_not_retried(tmp_path, fake, capsys):
    """A failure after a possible admission is never retried: there is no idempotency
    key, so a retry could run the task twice. Counted, not inferred from the exit."""
    posts = []

    class Refusing:
        def open(self, request, timeout):
            url = request if isinstance(request, str) else request.full_url
            if url.endswith("/run"):
                posts.append(url)
            raise sandbox_client.urllib.error.URLError("connection refused")

    env = env_for(fake, tmp_path)
    assert sandbox_client.main(env, opener=Refusing(), token_opener=OPENER) == 1
    assert "could not complete /run" in capsys.readouterr().out
    assert len(posts) == 1


def test_a_malformed_endpoint_is_an_error_line_not_a_traceback(tmp_path, fake, capsys):
    """InvalidURL is an http.client.HTTPException, not an OSError."""
    env = env_for(fake, tmp_path)
    env["INPUT_ENDPOINT"] = "http://127.0.0.1:bad"
    assert run(env) == 1
    out = capsys.readouterr().out
    assert "::error::could not complete /run" in out
    assert "unavailable" in out, "the /healthz reading fails the same way and is reported"


def test_a_non_json_success_body_fails_cleanly(fake, tmp_path, capsys):
    fake["run"] = [(200, None)]
    assert run(env_for(fake, tmp_path)) == 1
    assert "::error::" in capsys.readouterr().out


def test_a_non_json_error_body_still_reports_the_status(fake, tmp_path, capsys):
    fake["run"] = [(502, None)]
    assert run(env_for(fake, tmp_path)) == 1
    assert "HTTP 502: no reason given" in capsys.readouterr().out


def test_without_id_token_permission_the_step_says_why(fake, tmp_path, capsys):
    env = env_for(fake, tmp_path)
    del env["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]
    assert run(env) == 1
    assert "id-token: write" in capsys.readouterr().out


def test_an_unreachable_token_service_is_a_clear_error(fake, tmp_path, capsys):
    env = env_for(fake, tmp_path)
    env["ACTIONS_ID_TOKEN_REQUEST_URL"] = "http://127.0.0.1:1/token"  # noqa: S105  (a URL, not a secret)
    assert run(env) == 1
    assert "could not mint an OIDC token" in capsys.readouterr().out


def test_an_empty_token_is_refused(fake, tmp_path, capsys):
    fake["token"] = ""
    assert run(env_for(fake, tmp_path)) == 1
    assert "returned no token" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("inputs", "message"),
    [
        ({"manifest": ""}, "`manifest` is required"),
        ({"task": "  "}, "input `task` or `task-file` is required"),
        ({"task_file": "/tmp/p.md"}, "set `task` or `task-file`, not both"),
        ({"wait": "yes"}, "`wait`"),
        ({"wait": "false", "apply_effects": "true"}, "`apply-effects` needs `wait: true`"),
    ],
)
def test_bad_inputs_fail_before_any_request(fake, tmp_path, inputs, message, capsys):
    with pytest.raises(ClientError, match=message):
        sandbox_client.build_body(env_for(fake, tmp_path, **inputs))
    assert run(env_for(fake, tmp_path, **inputs)) == 1
    assert fake["requests"] == []


@pytest.mark.parametrize("value", ["soon", "nan", "inf", "1e309", "-5"])
def test_a_bad_max_wait_is_an_error_before_any_request(fake, tmp_path, value):
    assert run(env_for(fake, tmp_path, max_wait=value)) == 1
    assert fake["requests"] == []


def test_healthz_failure_is_reported_not_raised():
    assert sandbox_client.healthz(OPENER, "http://127.0.0.1:1").startswith("unavailable")


def test_without_github_output_the_step_still_succeeds(fake, tmp_path):
    env = env_for(fake, tmp_path)
    del env["GITHUB_OUTPUT"]
    assert run(env) == 0


def test_the_action_passes_inputs_as_env_not_as_script_text():
    """A task string is caller data; interpolating it into `run:` would make it shell."""
    import yaml

    action = yaml.safe_load((Path(__file__).parent / "action.yml").read_text())
    steps = action["runs"]["steps"]
    env_names = set()
    for step in steps:
        assert "${{" not in step["run"]
        env_names |= set(step["env"])
    for name in action["inputs"]:
        if name == "apply-effects":
            continue  # a condition on the apply step, not a script input
        assert f"INPUT_{name.upper().replace('-', '_')}" in env_names


def multipart_reply(envelope_doc, files, boundary="B0undary"):
    """A waited /run answered with files, as the dispatcher writes it."""
    listed = [{"name": n, "bytes": len(d), "sha256": hashlib.sha256(d).hexdigest()} for n, d in files]
    envelope_doc = {**envelope_doc, "outputs": listed}
    parts = [(b'form-data; name="envelope"', json.dumps(envelope_doc).encode())]
    parts += [(f'form-data; name="file"; filename="{n}"'.encode(), d) for n, d in files]
    out = b"".join(
        b"--" + boundary.encode() + b"\r\nContent-Disposition: " + h + b"\r\n\r\n" + d + b"\r\n" for h, d in parts
    )
    return f"multipart/form-data; boundary={boundary}", out + b"--" + boundary.encode() + b"--\r\n"


def test_input_files_go_up_as_parts_and_output_files_come_down_to_disk(fake, tmp_path):
    a = tmp_path / "pr-diff.txt"
    a.write_bytes(b"\x00diff\r\n--B0undary\r\n")
    b = tmp_path / "pr-comments.json"
    b.write_text("{}")
    fake["run"] = [
        (
            200,
            multipart_reply(
                envelope(),
                [("execution.json", b"[1]"), ("sub/x.bin", b"\xff"), ("structured_output.json", b'{"verdict": "ok"}')],
            ),
        )
    ]
    out_dir = tmp_path / "outs"
    assert run(env_for(fake, tmp_path, input_files=f"{a}\n\n  {b}  \n", outputs_dir=str(out_dir))) == 0
    assert fake["uploads"] == [("pr-diff.txt", b"\x00diff\r\n--B0undary\r\n"), ("pr-comments.json", b"{}")]
    assert fake["requests"][-1][1]["manifest"] == "ciforge-pr-review"
    assert fake["accept"].startswith("multipart/form-data")
    assert (out_dir / "sub" / "x.bin").read_bytes() == b"\xff"
    out = outputs(tmp_path)
    assert out["outputs-dir"] == str(out_dir)
    assert out["conclusion"] == "success"
    assert out["execution_file"] == str(out_dir / "execution.json")
    assert json.loads(out["structured_output"]) == {"verdict": "ok"}


def test_a_failed_task_still_writes_its_files_and_concludes_failure(fake, tmp_path):
    fake["run"] = [(200, multipart_reply(envelope(errors={"dispatch": "task exited 1"}), [("execution.json", b"[]")]))]
    assert run(env_for(fake, tmp_path)) == 1
    out = outputs(tmp_path)
    assert out["conclusion"] == "failure"
    assert Path(out["execution_file"]).read_bytes() == b"[]"
    assert Path(out["outputs-dir"]).parent == tmp_path, "a fresh directory under RUNNER_TEMP by default"


def test_an_outputs_dir_that_is_not_empty_is_refused(fake, tmp_path, capsys):
    """A stale execution.json there would pass for this task's."""
    stale = tmp_path / "outs"
    stale.mkdir()
    (stale / "execution.json").write_text("old")
    fake["run"] = [(200, multipart_reply(envelope(), []))]
    assert run(env_for(fake, tmp_path, outputs_dir=str(stale))) == 1
    assert "is not empty" in capsys.readouterr().out
    assert "execution_file" not in outputs(tmp_path)


def test_a_run_without_waiting_does_not_ask_for_files(fake, tmp_path):
    fake["run"] = [(202, {"task_id": "0123456789ab", "state": "running"})]
    assert run(env_for(fake, tmp_path, wait="false")) == 0
    assert fake["accept"] is None
    assert "conclusion" not in outputs(tmp_path)


@pytest.mark.parametrize(
    ("files", "listed_override", "match"),
    [
        ([("../evil", b"x")], None, "not a plain relative path"),
        ([("a", b"x")], [{"name": "a", "bytes": 1, "sha256": "0" * 64}], "size and digest"),
        ([], [{"name": "a", "bytes": 1, "sha256": "0" * 64}], "listed but not sent"),
    ],
)
def test_output_files_that_do_not_match_the_envelope_fail_the_step(
    fake, tmp_path, capsys, files, listed_override, match
):
    kind, raw = multipart_reply(envelope(), files)
    if listed_override is not None:
        doc = {**envelope(), "outputs": listed_override}
        kind, raw = multipart_reply(doc, files)
        raw = raw.replace(
            json.dumps(
                {
                    **doc,
                    "outputs": [
                        {"name": n, "bytes": len(d), "sha256": hashlib.sha256(d).hexdigest()} for n, d in files
                    ],
                }
            ).encode(),
            json.dumps(doc).encode(),
        )
    fake["run"] = [(200, (kind, raw))]
    assert run(env_for(fake, tmp_path)) == 1
    assert match in capsys.readouterr().out
    assert outputs(tmp_path)["conclusion"] == "failure"


@pytest.mark.parametrize(
    ("paths", "match"),
    [
        (["/tmp/.hidden"], "must match"),
        (["/a/x.txt", "/b/x.txt"], "share a name"),
        (["/does/not/exist.txt"], "cannot read an input file"),
    ],
)
def test_bad_input_files_fail_before_anything_is_sent(fake, tmp_path, capsys, paths, match):
    assert run(env_for(fake, tmp_path, input_files="\n".join(paths))) == 1
    assert match in capsys.readouterr().out
    assert [r for r in fake["requests"] if r[0] == "run"] == []


def test_structured_output_that_is_not_json_fails_the_step_but_keeps_the_transcript(fake, tmp_path, capsys):
    fake["run"] = [(200, multipart_reply(envelope(), [("execution.json", b"[]"), ("structured_output.json", b"no")]))]
    assert run(env_for(fake, tmp_path)) == 1
    assert "structured_output.json is not JSON" in capsys.readouterr().out
    out = outputs(tmp_path)
    assert out["conclusion"] == "failure"
    assert Path(out["execution_file"]).read_text() == "[]"
    assert "structured_output" not in out


def test_an_outputs_dir_that_cannot_be_made_concludes_failure(fake, tmp_path, monkeypatch, capsys):
    def boom(**kw):
        raise PermissionError("no")

    monkeypatch.setattr(sandbox_client.tempfile, "mkdtemp", boom)
    fake["run"] = [(200, multipart_reply(envelope(), []))]
    assert run(env_for(fake, tmp_path)) == 1
    assert outputs(tmp_path)["conclusion"] == "failure"
    assert "could not be written" in capsys.readouterr().out


def test_an_oversized_response_is_refused(fake, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sandbox_client, "MAX_RUN_RESPONSE_BYTES", 10)
    assert run(env_for(fake, tmp_path)) == 1
    assert "more than 10 bytes" in capsys.readouterr().out


def test_input_files_past_any_manifests_ceiling_are_refused_before_anything_is_sent(
    fake, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(sandbox_client.sandbox_files, "MAX_INPUT_BYTES", 10)
    big = tmp_path / "big.txt"
    big.write_bytes(b"x" * 11)
    assert run(env_for(fake, tmp_path, input_files=str(big))) == 1
    assert "more than any manifest allows" in capsys.readouterr().out
    assert fake["requests"] == [], "not even a token was minted"


def test_a_transcript_written_before_a_later_failure_is_still_given(fake, tmp_path, capsys):
    """execution.json is written; the next file cannot be (its directory would be that
    file). The step fails, and the transcript is still where the workflow can read it."""
    fake["run"] = [(200, multipart_reply(envelope(), [("execution.json", b"[1]"), ("execution.json/x", b"y")]))]
    assert run(env_for(fake, tmp_path)) == 1
    assert "could not be written" in capsys.readouterr().out
    out = outputs(tmp_path)
    assert out["conclusion"] == "failure"
    assert Path(out["execution_file"]).read_bytes() == b"[1]"
    assert out["outputs-dir"] == str(Path(out["execution_file"]).parent)


def test_files_written_before_a_later_failure_are_still_pointed_at(fake, tmp_path):
    fake["run"] = [(200, multipart_reply(envelope(), [("analysis.txt", b"a"), ("analysis.txt/x", b"y")]))]
    assert run(env_for(fake, tmp_path)) == 1
    out = outputs(tmp_path)
    assert (Path(out["outputs-dir"]) / "analysis.txt").read_bytes() == b"a"
    assert "execution_file" not in out


def test_a_failure_before_anything_is_written_gives_no_transcript(fake, tmp_path):
    stale = tmp_path / "outs"
    stale.mkdir()
    (stale / "execution.json").write_text("old")
    fake["run"] = [(200, multipart_reply(envelope(), [("execution.json", b"[1]")]))]
    assert run(env_for(fake, tmp_path, outputs_dir=str(stale))) == 1
    out = outputs(tmp_path)
    assert "execution_file" not in out
    assert "outputs-dir" not in out


def test_the_client_outwaits_the_longest_task_deadline():
    """A waited /run holds the connection for the whole task; timing out first would
    lose a result the dispatcher is about to send."""
    import re

    manifest_py = (Path(__file__).resolve().parent.parent / "dispatcher" / "manifest.py").read_text()
    longest = int(re.search(r"^MAX_DEADLINE_S = (\d+)$", manifest_py, re.M).group(1))
    assert longest + 120 <= sandbox_client.RUN_TIMEOUT_S


_BODY_ENV = {"INPUT_MANIFEST": "m", "INPUT_TASK": "t"}


def test_harness_args_are_split_like_a_shell():
    body = sandbox_client.build_body(
        {
            **_BODY_ENV,
            "INPUT_HARNESS_ARGS": '--effort high --allowedTools "Skill,Read(/workspace/repo/**),Agent" --max-turns 60',
        }
    )
    assert body["harness_args"] == [
        "--effort",
        "high",
        "--allowedTools",
        "Skill,Read(/workspace/repo/**),Agent",
        "--max-turns",
        "60",
    ]


def test_multiline_harness_args():
    body = sandbox_client.build_body(
        {**_BODY_ENV, "INPUT_HARNESS_ARGS": '--effort high\n--allowedTools "Skill,Agent"\n--max-turns 60\n'}
    )
    assert body["harness_args"] == ["--effort", "high", "--allowedTools", "Skill,Agent", "--max-turns", "60"]


def test_an_unbalanced_quote_is_a_client_error():
    with pytest.raises(sandbox_client.ClientError, match="harness-args"):
        sandbox_client.build_body({**_BODY_ENV, "INPUT_HARNESS_ARGS": '--allowedTools "Skill'})


def test_blank_harness_args_send_nothing():
    assert "harness_args" not in sandbox_client.build_body({**_BODY_ENV, "INPUT_HARNESS_ARGS": "  \n"})


def test_backslash_line_continuations_join_like_a_shell():
    body = sandbox_client.build_body({**_BODY_ENV, "INPUT_HARNESS_ARGS": "--effort high \\\n  --max-turns 60\n"})
    assert body["harness_args"] == ["--effort", "high", "--max-turns", "60"]


def test_a_pinned_manifest_name_is_sent_as_given():
    """`ciforge-pinned/<name>` names a manifest pinned in the caller's repository; the
    action passes it through and the dispatcher resolves it (dispatcher/pinned.py)."""
    body = sandbox_client.build_body({"INPUT_MANIFEST": " ciforge-pinned/pr-review-eval ", "INPUT_TASK": "review"})
    assert body["manifest"] == "ciforge-pinned/pr-review-eval"


def test_task_file_is_uploaded_and_named(fake, tmp_path):
    prompt = tmp_path / "prompt.md"
    prompt.write_bytes(b"# Triage\n" + b"x" * (100 * 1024))
    extra = tmp_path / "pr.diff"
    extra.write_text("diff")
    fake["run"] = [(200, multipart_reply(envelope(), []))]
    env = env_for(fake, tmp_path, task_file=str(prompt), input_files=str(extra))
    del env["INPUT_TASK"]
    assert run(env) == 0
    body = fake["requests"][-1][1]
    assert body["task_file"] == "prompt.md"
    assert "task" not in body
    assert fake["uploads"] == [("pr.diff", b"diff"), ("prompt.md", prompt.read_bytes())]


def test_task_file_and_an_input_file_of_the_same_name(fake, tmp_path, capsys):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "p.md").write_text("x")
    (b / "p.md").write_text("y")
    env = env_for(fake, tmp_path, task_file=str(a / "p.md"), input_files=str(b / "p.md"))
    del env["INPUT_TASK"]
    assert run(env) == 1
    assert "share a name" in capsys.readouterr().out
    assert [r for r in fake["requests"] if r[0] == "run"] == []
