"""Unit tests for actions_cache_pod_checks.py; the probe script runs for real against a stand-in sync.py."""

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml
from actions_cache_pod_checks import (
    COLD_SYNCS,
    DEFAULT_FETCHER_URL,
    POD_DEADLINE_SECONDS,
    PROBE_MARKER,
    PROBE_SCRIPT,
    UNREACHABLE_FETCHER_URL,
    PodCheck,
    PodCheckError,
    SyncSettings,
    build_pod,
    container_seconds,
    delete_pods,
    evaluate_cold_probe,
    evaluate_unreachable_probe,
    parse_probe,
    stale_pods,
    start_pod_checks,
    stop_pod_checks,
    sweep_stale_pods,
    sync_image,
)
from actions_cache_sync_log import configured_entries

UPSTREAM = Path(__file__).resolve().parents[3]
TEMPLATE = UPSTREAM / "modules" / "arc-runners" / "templates" / "runner.yaml.tpl"
SHA = "a" * 40
ENTRY = "pytorch/pytorch:main"
ENTRIES = configured_entries(ENTRY)
LINK = f"pytorch_pytorch/{SHA}.tar.gz"
SETTINGS = SyncSettings("img@sha256:1", ENTRY, 110, "bucket", "us-east-1")
TERMINATED = {"exitCode": 0, "startedAt": "2026-12-23T10:00:00Z", "finishedAt": "2026-12-23T10:00:05Z"}


def _log(outcome, entry=ENTRY, sha=SHA):
    return f"actions-cache-sync: INFO repo={entry} sha={sha} outcome={outcome} seconds=1.0\n"


def _sync(outcome="downloaded", links=None, code=0):
    return {"exit": code, "log": _log(outcome), "links": {LINK: 10} if links is None else links}


def _proc(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def _pod(state=None, phase="Running", **status):
    statuses = [{"name": "sync", "state": state}] if state else []
    return _proc(stdout=json.dumps({"status": {"phase": phase, "containerStatuses": statuses, **status}}))


class Kubectl:
    """Answers kubectl by verb; a list is consumed one answer per call, its last one repeating."""

    def __init__(self, **answers):
        self.answers = {"apply": [_proc()], "delete": [_proc()], **answers}
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append((cmd[3:], kwargs))
        queue = self.answers[cmd[3]]
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def verbs(self):
        return [args[0] for args, _ in self.calls]


def _check(kubectl, evaluate=None, **kwargs):
    clock = MagicMock(side_effect=range(0, 100_000, 60))
    return PodCheck(
        SETTINGS,
        "check",
        "run1",
        fetcher_url=DEFAULT_FETCHER_URL,
        syncs=1,
        evaluate=evaluate or (lambda runs, entries, seconds: (True, f"{len(runs)} {entries} {seconds}")),
        run=kubectl,
        wait=kwargs.pop("wait", lambda _s: False),
        clock=clock,
    )


# ── Manifest ────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def runner_spec():
    content = TEMPLATE.read_text().split("\n---\n")[0]
    keep = [ln for ln in content.split("\n") if not ln.strip().startswith("{{")]
    text = "\n".join(keep).replace("{{RUNNER_IMAGE}}", "x").replace("{{ACTIONS_CACHE_HOST_DIR}}", "/x")
    text = text.replace("{{ACTIONS_CACHE_FETCHER_URL}}", DEFAULT_FETCHER_URL)
    return yaml.safe_load(text)["template"]["spec"]


def test_pod_runs_where_and_how_the_init_container_does(runner_spec):
    init = next(c for c in runner_spec["initContainers"] if c["name"] == "actions-cache-sync")
    settings = SyncSettings(sync_image(UPSTREAM), "a/b:main", 110, "bucket", "us-east-1")
    spec = build_pod(settings, "p", "run1", DEFAULT_FETCHER_URL, 1)["spec"]
    container = spec["containers"][0]
    assert container["image"] == init["image"]
    assert container["resources"] == init["resources"]
    assert spec["nodeSelector"] == runner_spec["nodeSelector"]
    assert spec["tolerations"] == runner_spec["tolerations"]
    assert spec["priorityClassName"] == runner_spec["priorityClassName"]
    assert {**init["securityContext"], "runAsNonRoot": None} == {**container["securityContext"], "runAsNonRoot": None}
    env = {e["name"]: e["value"] for e in container["env"]}
    init_env = {e["name"]: e["value"] for e in init["env"]}
    assert env["ACTIONS_CACHE_FETCHER_URL"] == init_env["ACTIONS_CACHE_FETCHER_URL"]
    assert init_env.keys() - env.keys() == {"ACTIONS_CACHE_VIEW_DIR"}
    script = next(v for v in runner_spec["volumes"] if v["name"] == "actions-cache-sync-script")
    assert spec["volumes"][1]["configMap"]["name"] == script["configMap"]["name"]


def test_pod_never_touches_the_node_cache_or_the_api():
    pod = build_pod(SETTINGS, "p", "run1", DEFAULT_FETCHER_URL, COLD_SYNCS)
    assert [set(v) - {"name"} for v in pod["spec"]["volumes"]] == [{"emptyDir"}, {"configMap"}]
    assert pod["spec"]["automountServiceAccountToken"] is False
    assert pod["spec"]["activeDeadlineSeconds"] == POD_DEADLINE_SECONDS
    assert pod["metadata"]["labels"] == {
        "osdc.io/integration-test": "actions-cache",
        "osdc.io/integration-test-run": "run1",
        "actions-ephemeral-runner": "True",
    }
    resources = pod["spec"]["containers"][0]["resources"]
    assert resources["limits"] == resources["requests"] == {"cpu": "1", "memory": "512Mi"}


def test_missing_image_is_an_error(tmp_path):
    template = tmp_path / "modules" / "arc-runners" / "templates" / "runner.yaml.tpl"
    template.parent.mkdir(parents=True)
    template.write_text("initContainers: []\n")
    with pytest.raises(PodCheckError, match="no image"):
        sync_image(tmp_path)


# ── Probe script ────────────────────────────────────────────────────────


def _probe(tmp_path, sync_source, syncs):
    script = tmp_path / "sync.py"
    script.write_text(sync_source)
    env = {
        **os.environ,
        "PROBE_VIEWS_DIR": str(tmp_path / "views"),
        "PROBE_SYNC_SCRIPT": str(script),
        "PROBE_SYNCS": str(syncs),
        "ACTIONS_CACHE_DIR": str(tmp_path / "cache"),
    }
    proc = subprocess.run([sys.executable, "-c", PROBE_SCRIPT], env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return parse_probe("noise\n" + proc.stdout)


def test_probe_reports_each_sync(tmp_path):
    source = """
import os, sys
from pathlib import Path
view = Path(os.environ["ACTIONS_CACHE_VIEW_DIR"])
target = Path(os.environ["ACTIONS_CACHE_DIR"]) / f"{view.name}.tar.gz"
target.parent.mkdir(exist_ok=True)
target.write_text("abc")
(view / "o_r").mkdir()
(view / "o_r" / "ok.tar.gz").symlink_to(target)
(view / "o_r" / "broken.tar.gz").symlink_to("/nowhere")
print("out"); print("err", file=sys.stderr)
sys.exit(int(view.name))
"""
    runs = _probe(tmp_path, source, 2)
    assert [run["exit"] for run in runs] == [0, 1]
    assert runs[0]["links"] == {"o_r/ok.tar.gz": 3, "o_r/broken.tar.gz": -1}
    assert {"out", "err"} == set(runs[0]["log"].split())


@pytest.mark.parametrize("repos", [ENTRY, f"{ENTRY},pytorch/pytorch:release/*:2,a/b@{SHA}"])
def test_probe_runs_the_real_sync_against_an_unreachable_fetcher(tmp_path, monkeypatch, repos):
    monkeypatch.setenv("ACTIONS_CACHE_FETCHER_URL", "http://127.0.0.1:9/v1/state")
    monkeypatch.setenv("ACTIONS_CACHE_BUCKET", "some-bucket")
    monkeypatch.setenv("ACTIONS_CACHE_REGION", "us-east-1")
    monkeypatch.setenv("ACTIONS_CACHE_REPOS", repos)
    scripts = UPSTREAM / "modules" / "actions-cache" / "scripts" / "python"
    (tmp_path / "fetcher_specs.py").write_text((scripts / "fetcher_specs.py").read_text())
    runs = _probe(tmp_path, (scripts / "sync.py").read_text(), 1)
    passed, reason = evaluate_unreachable_probe(runs, configured_entries(repos), 5.0)
    assert passed is True, reason


@pytest.mark.parametrize("logs", ["", "Traceback\nboom"])
def test_parse_probe_without_a_result(logs):
    with pytest.raises(PodCheckError, match="no probe result"):
        parse_probe(logs)


# ── Verdicts ────────────────────────────────────────────────────────────


def test_container_seconds():
    assert container_seconds(TERMINATED) == 5


class TestUnreachableProbe:
    def test_pass(self):
        passed, reason = evaluate_unreachable_probe([_sync("error: fetcher unreachable", {})], ENTRIES, 5)
        assert (passed, reason) == (True, "sync.py gave up on an unreachable fetcher in 5s and linked nothing")

    @pytest.mark.parametrize(
        ("run", "seconds", "problem"),
        [
            (_sync("error: fetcher unreachable", {}), 21, "took 21s, more than 20s"),
            (_sync("error: fetcher unreachable"), 5, f"linked {LINK}"),
            (_sync("warm", {}), 5, f"{ENTRY}: warm"),
            (_sync("error: fetcher unreachable", {}, code=137), 5, "sync 0 exited 137"),
        ],
    )
    def test_failures(self, run, seconds, problem):
        passed, reason = evaluate_unreachable_probe([run], ENTRIES, seconds)
        assert passed is False
        assert problem in reason


class TestColdProbe:
    def test_pass(self):
        assert evaluate_cold_probe([_sync(), _sync("warm")], ENTRIES)[0] is True

    @pytest.mark.parametrize(
        ("second", "problem"),
        [
            (_sync("downloaded"), "2 syncs downloaded"),
            (_sync("warm", {}), f"sync 1 has no readable archive linked for {ENTRY}"),
            (_sync("warm", {LINK: -1}), "sync 1 has no readable archive"),
            (_sync("warm", {f"pytorch_pytorch/{'b' * 40}.tar.gz": 10}), "sync 1 has no readable archive"),
            (_sync("warm", code=1), "sync 1 exited 1"),
        ],
    )
    def test_failures(self, second, problem):
        passed, reason = evaluate_cold_probe([_sync(), second], ENTRIES)
        assert passed is False
        assert problem in reason

    def test_every_logged_entry_needs_its_own_link(self):
        release, pin = f"{'b' * 40}", f"{'c' * 40}"
        entries = configured_entries(f"{ENTRY},pytorch/pytorch:release/*,a/b@{pin}")
        links = {LINK: 10, f"pytorch_pytorch/{release}.tar.gz": 10, f"a_b/{pin}.tar.gz": 10}

        def run(outcome, links):
            log = _log(outcome) + _log(outcome, "pytorch/pytorch:release/2.16", release)
            return {"exit": 0, "log": log + _log(outcome, f"a/b@{pin}", pin), "links": links}

        assert evaluate_cold_probe([run("downloaded", links), run("warm", links)], entries)[0] is True
        del (broken := dict(links))[f"pytorch_pytorch/{release}.tar.gz"]
        passed, reason = evaluate_cold_probe([run("downloaded", links), run("warm", broken)], entries)
        assert (passed, reason) == (
            False,
            "sync 1 has no readable archive linked for pytorch/pytorch:release/2.16",
        )

    def test_an_entry_without_a_commit_fails_once(self):
        first = {**_sync(), "log": _log("not ready", sha="-")}
        passed, reason = evaluate_cold_probe([first, _sync("warm")], ENTRIES)
        assert (passed, reason) == (False, f"sync 0: {ENTRY} not ready")


# ── Pod lifecycle ───────────────────────────────────────────────────────


PROBE_LOG = _proc(stdout=PROBE_MARKER + json.dumps([_sync()]))


class TestPodCheck:
    def test_runs_to_a_verdict_and_deletes_the_pod(self):
        kubectl = Kubectl(
            get=[_pod(phase="Pending"), _pod({"running": {}}), _pod({"terminated": TERMINATED})], logs=[PROBE_LOG]
        )
        check = _check(kubectl)
        check.run()
        assert check.result["status"] == "passed"
        assert check.result["reason"] == f"1 {ENTRIES} 5.0"
        assert check.result["duration_s"] > 0
        assert kubectl.verbs() == ["apply", "get", "get", "get", "logs", "delete"]
        assert json.loads(kubectl.calls[0][1]["input"])["metadata"]["name"] == "check-run1"
        assert kubectl.calls[-1][0] == ["delete", "pod", "check-run1", "--ignore-not-found", "--wait=false"]

    def test_failed_verdict(self):
        kubectl = Kubectl(get=[_pod({"terminated": TERMINATED})], logs=[PROBE_LOG])
        check = _check(kubectl, evaluate=lambda *_: (False, "bad"))
        check.run()
        assert (check.result["status"], check.result["reason"]) == ("failed", "bad")

    @pytest.mark.parametrize(
        ("answers", "reason"),
        [
            ({"apply": [_proc(1, stderr="forbidden")]}, "kubectl apply exited 1: forbidden"),
            ({"apply": [subprocess.TimeoutExpired("kubectl", 60)]}, "kubectl apply timed out after 60s"),
            ({"get": [_proc(1, stderr='Error (NotFound): pods "x"')]}, "NotFound"),
            ({"get": [_proc(1, stderr="connection refused")]}, "did not finish within 10m00s (kubectl get exited 1"),
            ({"get": [_pod(phase="Failed", reason="DeadlineExceeded")]}, "pod failed: DeadlineExceeded"),
            (
                {"get": [_pod({"waiting": {"reason": "ImagePullBackOff", "message": "nope"}})]},
                "(container waiting: ImagePullBackOff nope)",
            ),
            (
                {
                    "get": [
                        _pod(
                            phase="Pending",
                            conditions=[{"type": "PodScheduled", "status": "False", "message": "0/9 nodes"}],
                        )
                    ]
                },
                "(not scheduled: 0/9 nodes)",
            ),
            (
                {
                    "get": [_pod({"terminated": {**TERMINATED, "exitCode": 137, "reason": "OOMKilled"}})],
                    "logs": [_proc(stdout="last words")],
                },
                "probe exited 137 (OOMKilled): last words",
            ),
            ({"get": [ValueError("odd")]}, "check error: ValueError: odd"),
        ],
    )
    def test_every_failure_is_a_failed_result_and_deletes_the_pod(self, answers, reason):
        kubectl = Kubectl(**answers)
        check = _check(kubectl)
        check.run()
        assert check.result["status"] == "failed"
        assert reason in check.result["reason"]
        assert kubectl.verbs()[-1] == "delete"

    def test_transient_get_failure_is_retried(self):
        kubectl = Kubectl(get=[_proc(1, stderr="timeout"), _pod({"terminated": TERMINATED})], logs=[PROBE_LOG])
        check = _check(kubectl)
        check.run()
        assert check.result["status"] == "passed"

    def test_cancel_ends_the_wait(self):
        kubectl = Kubectl(get=[_pod(phase="Pending")])
        check = _check(kubectl, wait=None)
        check.cancel()
        check.run()
        assert "cancelled" in check.result["reason"]
        assert kubectl.verbs()[-1] == "delete"


# ── Cleanup and wiring ──────────────────────────────────────────────────


NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)


def test_only_old_pods_are_stale():
    pods = [
        {"metadata": {"name": "old", "creationTimestamp": "2026-12-23T11:29:00Z"}},
        {"metadata": {"name": "concurrent", "creationTimestamp": "2026-12-23T11:31:00Z"}},
    ]
    assert stale_pods(pods, NOW) == ["old"]


def test_sweep_deletes_stale_pods():
    items = [{"metadata": {"name": "old", "creationTimestamp": "2020-01-01T00:00:00Z"}}]
    kubectl = Kubectl(get=[_proc(stdout=json.dumps({"items": items}))])
    sweep_stale_pods(kubectl)
    assert "osdc.io/integration-test=actions-cache" in kubectl.calls[0][0]
    assert kubectl.calls[1][0][:3] == ["delete", "pod", "old"]


@pytest.mark.parametrize(
    "answer", [_proc(1, stderr="down"), subprocess.TimeoutExpired("kubectl", 60), _proc(stdout='{"items": []}')]
)
def test_sweep_without_pods_or_answer_deletes_nothing(answer):
    kubectl = Kubectl(get=[answer])
    sweep_stale_pods(kubectl)
    assert kubectl.verbs() == ["get"]


@pytest.mark.parametrize("answer", [_proc(1, stderr="down"), subprocess.TimeoutExpired("kubectl", 60)])
def test_delete_failure_is_logged(answer, caplog):
    delete_pods(Kubectl(delete=[answer]), "p")
    assert "deleting pods timed out" in caplog.text or "could not delete pods: down" in caplog.text


def test_start_and_stop_pod_checks(monkeypatch):
    started = []
    monkeypatch.setattr(PodCheck, "start", lambda self: started.append(self))
    kubectl = Kubectl(get=[_proc(stdout='{"items": []}')])
    checks = start_pod_checks(SETTINGS, "run1", kubectl)
    assert list(checks) == ["actions_cache_unreachable", "actions_cache_cold"]
    assert started == list(checks.values())
    env = [
        {e["name"]: e["value"] for e in check._manifest["spec"]["containers"][0]["env"]} for check in checks.values()
    ]
    assert [e["ACTIONS_CACHE_FETCHER_URL"] for e in env] == [UNREACHABLE_FETCHER_URL, DEFAULT_FETCHER_URL]
    assert [e["PROBE_SYNCS"] for e in env] == ["1", "4"]
    assert checks["actions_cache_cold"]._evaluate([_sync(), _sync("warm")], ENTRIES, 5)[0] is True

    stop_pod_checks(list(checks.values()), "run1", kubectl)
    assert kubectl.calls[-1][0][:4] == ["delete", "pod", "-l", "osdc.io/integration-test-run=run1"]


def test_stop_cancels_a_running_check():
    running = MagicMock(spec=PodCheck)
    running.is_alive.return_value = True
    kubectl = Kubectl()
    stop_pod_checks([running], "run1", kubectl)
    running.cancel.assert_called_once_with()
    running.join.assert_called_once()
    assert kubectl.verbs() == ["delete"]


def test_unreachable_url_is_the_one_of_the_cache_down_runner():
    def_file = UPSTREAM / "modules" / "arc-runners-cache-test" / "defs" / "l-x86iamx-2-4-cache-down.yaml"
    override = yaml.safe_load(def_file.read_text())["runner"]["actions_cache"]["fetcher_url"]
    assert override == UNREACHABLE_FETCHER_URL
    assert UNREACHABLE_FETCHER_URL != DEFAULT_FETCHER_URL
