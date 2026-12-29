"""Exercise the sandbox drain protocol with an in-memory Kubernetes API."""

import json
import subprocess

import pytest
import sandbox_drain as drain


@pytest.fixture
def cluster(monkeypatch):
    data = {"state": "normal:initial", "claims": [], "pods": [], "active": 0, "writes": 0}

    def kubectl(*args):
        mode, generation = data["state"].split(":")
        if args[0] == "patch":
            patch = json.loads(args[-1])
            assert patch["metadata"] == {"resourceVersion": "10"}
            data["writes"] += 1
            data["state"] = patch["data"]["state"]
            return {}
        if args[0] == "exec":
            return {
                "status": "ok",
                "in_flight": data["active"] if args[1] == "b" else 0,
                "generation": data.get("seen", generation),
                "draining": mode == "paused",
                "capacity": 0 if mode == "paused" else 20,
            }
        if args[1] == "configmap":
            return {"metadata": {"resourceVersion": "10"}, "data": {"state": data["state"]}}
        if args[1] == "deployment":
            return {"spec": {"replicas": 2}}
        if args[1].startswith("sandboxclaims"):
            return {"items": data["claims"]}
        assert args[1] == "pods"
        if "app=sandbox-task" in args:
            return {"items": data["pods"]}
        return {
            "items": [
                {
                    "metadata": {"name": name, "uid": name},
                    "status": {"conditions": [{"type": "Ready", "status": "True"}]},
                }
                for name in data.get("replicas", ["a", "b"])
            ]
            + data.get("extra", [])
        }

    monkeypatch.setattr(drain, "kubectl", kubectl)
    return data


def test_pause_and_resume(cluster):
    paused = drain.set_mode("paused")
    assert paused.startswith("paused:")
    assert drain.set_mode("paused") == paused
    assert cluster["writes"] == 1
    assert drain.pending(paused) == []
    normal = drain.set_mode("normal")
    assert normal != "normal:initial"
    assert not drain.pending(normal)
    with pytest.raises(RuntimeError, match="changed"):
        drain.pending(paused)


@pytest.mark.parametrize(
    "blocker",
    [
        {"active": 1},
        {"seen": "old"},
        {"replicas": ["a"]},
        {"replicas": []},
        {"claims": [{"metadata": {"name": "orphan"}}]},
        {"pods": [{"metadata": {"name": "task"}, "status": {"phase": "Pending"}}]},
    ],
)
def test_never_reports_idle_with_blocker(cluster, blocker):
    cluster.update(blocker)
    assert drain.pending(drain.set_mode("paused"))


def test_failed_resume_preserves_helm_guard_until_retry(cluster):
    cluster["state"] = "paused:before"
    with pytest.raises(SystemExit, match="Timed out"):
        drain.resume(0)
    state = cluster["state"]
    assert state.startswith("resuming:")
    assert cluster["writes"] == 1
    drain.resume(30)
    assert cluster["state"] == state.replace("resuming:", "normal:")
    drain.resume(30)
    assert cluster["writes"] == 2


def test_new_pause_during_resume_is_not_overwritten(cluster, monkeypatch):
    cluster["state"] = "paused:before"
    monkeypatch.setattr(drain, "wait", lambda *_: cluster.update(state="paused:other"))
    with pytest.raises(RuntimeError, match="changed"):
        drain.resume(30)
    assert cluster["state"] == "paused:other"


@pytest.mark.parametrize("data", [{}, {"data": {"other": "value"}}])
@pytest.mark.parametrize("mode", ["paused", "resuming"])
def test_repair_missing_state(data, mode, monkeypatch):
    calls = []

    def fake(*args):
        calls.append(args)
        return {**data, "metadata": {"resourceVersion": "17"}}

    monkeypatch.setattr(drain, "kubectl", fake)
    state = drain.set_mode(mode)
    assert state.startswith(f"{mode}:")
    assert json.loads(calls[-1][-1]) == {"metadata": {"resourceVersion": "17"}, "data": {"state": state}}


def test_cli(cluster, capsys, monkeypatch):
    drain.main(["pause"])
    state = capsys.readouterr().out.strip()
    assert cluster["state"] == state
    cluster["active"] = 1
    monkeypatch.setattr(drain.time, "sleep", lambda _: cluster.update(active=0))
    drain.main(["wait", "--state", state])
    assert "b: 1 in flight" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="Timed out"):
        drain.main(["wait", "--state", state, "--timeout", "0"])
    assert cluster["state"] == state
    drain.main(["resume"])
    assert cluster["state"].startswith("normal:")
    with pytest.raises(SystemExit):
        drain.main(["wait"])


@pytest.mark.parametrize("bad", ["{", "null", '{"status":"ok","generation":"initial","draining":false}'])
def test_retry_unreadable_probe(cluster, monkeypatch, bad):
    original = drain.kubectl
    attempts = []

    def flaky(*args):
        if args[0] == "exec" and not attempts:
            attempts.append(args[1])
            return json.loads(bad)
        return original(*args)

    sleeps = []
    monkeypatch.setattr(drain, "kubectl", flaky)
    monkeypatch.setattr(drain.time, "sleep", sleeps.append)
    drain.resume(30)
    assert sleeps == [5]
    assert cluster["writes"] == 0


def test_kubectl_output(monkeypatch):
    commands = []

    def fake(cmd, timeout):
        commands.append(cmd)
        return b'{"ok":true}'

    monkeypatch.setattr(subprocess, "check_output", fake)
    assert drain.kubectl("get", "pods") == {"ok": True}
    assert commands[0] == ["kubectl", "-n", "ai-sandbox", "get", "pods", "-o", "json"]
    drain.kubectl("exec", "a")
    assert commands[1][-1] == "a"


@pytest.mark.parametrize("mode", ["normal", "paused"])
def test_dispatcher_lifecycle(cluster, mode):
    state = drain.set_mode(mode)
    pod = {"metadata": {"name": "old"}, "status": {"phase": "Failed", "reason": "Evicted"}}
    cluster["extra"] = [pod]
    assert not drain.pending(state)
    pod["status"] = {"phase": "Succeeded"}
    assert not drain.pending(state)
    pod["metadata"]["deletionTimestamp"] = "now"
    assert drain.pending(state)
    del pod["metadata"]["deletionTimestamp"]
    pod["status"] = {"phase": "Pending"}
    assert drain.pending(state)  # even with two healthy replicas during rollout
    cluster["replicas"] = ["a"]
    assert "found 1; not ready: old" in drain.pending(state)[0]


def test_replaced_replica(cluster, monkeypatch):
    observations = iter([({"a": "1", "b": "2"}, []), ({"a": "1", "b": "3"}, [])])
    monkeypatch.setattr(drain, "replicas", lambda: next(observations))
    assert drain.pending(drain.set_mode("paused")) == ["dispatcher replicas changed"]


def test_unreachable_is_not_idle(monkeypatch):
    def fail(*args):
        raise subprocess.CalledProcessError(1, "kubectl")

    monkeypatch.setattr(drain, "kubectl", fail)
    with pytest.raises(subprocess.CalledProcessError):
        drain.set_mode("normal")
