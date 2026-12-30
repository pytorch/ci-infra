"""Unit tests for git_object_cache_pod_checks.py."""

import json
import subprocess
from pathlib import Path

import pytest
import yaml
from actions_cache_check import KubectlError
from actions_cache_pod_checks import CHECK_LABEL, PROBE_MARKER, RUN_LABEL, PodCheckError
from git_object_cache_pod_checks import build_probe_pod, cache_pods, judge, start_probe_checks

UPSTREAM = Path(__file__).resolve().parents[3]
POLICY = UPSTREAM / "modules" / "git-object-cache" / "kubernetes" / "networkpolicy.yaml"
IMAGE = "python@sha256:1"
TERMINATED = {"exitCode": 0, "startedAt": "2026-12-23T10:00:00Z", "finishedAt": "2026-12-23T10:00:05Z"}


def _proc(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def _cache_pod(name, ip, node, ready="True"):
    return {
        "metadata": {"name": name},
        "spec": {"nodeName": node},
        "status": {"podIP": ip, "conditions": [{"type": "Ready", "status": ready}]},
    }


CACHE_PODS = [_cache_pod("c-0", "2001:db8::1", "base-1", ready="False"), _cache_pod("c-1", "2001:db8::2", "base-2")]


class Cluster:
    """Answers kubectl for one run of the checks: every probe ends at once, on `node`, with `exit_code`."""

    def __init__(self, node="runner-1", exit_code=0, cache=CACHE_PODS, old=()):
        self.node, self.exit_code, self.cache, self.old = node, exit_code, cache, list(old)
        self.applied, self.deleted = [], []

    def __call__(self, cmd, **kwargs):
        _, _, namespace, verb, *args = cmd
        if verb == "apply":
            self.applied.append(json.loads(kwargs["input"]))
            return _proc()
        if verb == "delete":
            self.deleted.append(args)
            return _proc()
        if verb == "logs":
            result = PROBE_MARKER + json.dumps({"summary": "all is well", "node": self.node})
            return _proc(result if self.exit_code == 0 else "CheckError: port 443 is not blocked")
        if args[0] == "pods":
            return _proc(json.dumps({"items": self.cache if namespace == "git-object-cache" else self.old}))
        state = {"terminated": {**TERMINATED, "exitCode": self.exit_code, "reason": "x"}}
        return _proc(json.dumps({"status": {"containerStatuses": [{"state": state}]}}))

    def run(self):
        checks = start_probe_checks(IMAGE, "run1", self)
        for check in checks.values():
            check.join(10)
        return {row: check.result for row, check in checks.items()}


def _admitted(labels):
    """Whether the cache's NetworkPolicy lets a pod with these labels reach the clients' port."""
    policies = {doc["metadata"]["name"]: doc for doc in yaml.safe_load_all(POLICY.read_text())}
    rules = policies["git-object-cache-ingress"]["spec"]["ingress"]
    (rule,) = [rule for rule in rules if rule["ports"][0]["port"] == 8443]
    wanted = rule["from"][0]["podSelector"]["matchLabels"]
    return wanted.items() <= labels.items()


def test_probes_are_job_pods_of_their_class():
    cluster = Cluster()
    cluster.run()
    pods = {pod["metadata"]["name"]: pod for pod in cluster.applied}
    assert set(pods) == {f"git-object-cache-check-{name}-run1" for name in ("allowed", "denied", "unconfigured")}
    for pod in pods.values():
        spec, labels = pod["spec"], pod["metadata"]["labels"]
        assert pod["metadata"]["namespace"] == "arc-runners"
        assert spec["automountServiceAccountToken"] is False
        assert spec["nodeSelector"]["node-fleet"] == "c7i-runner"
        assert spec["containers"][0]["image"] == IMAGE
        assert (labels[CHECK_LABEL], labels[RUN_LABEL]) == ("git-object-cache", "run1")
        assert "actions-ephemeral-runner" not in labels
    allowed, denied, unconfigured = (
        pods[f"git-object-cache-check-{n}-run1"] for n in ("allowed", "denied", "unconfigured")
    )
    assert _admitted(allowed["metadata"]["labels"])
    assert denied["metadata"]["labels"]["osdc.io/git-object-cache"] == "client"
    assert denied["metadata"]["labels"]["osdc.io/workflow-class"] == "release"
    assert not _admitted(denied["metadata"]["labels"])
    assert _admitted(unconfigured["metadata"]["labels"])
    assert [pod["spec"]["containers"][0]["command"][3:] for pod in (allowed, denied, unconfigured)] == [
        ["allowed", "2001:db8::2"],
        ["denied"],
        ["unconfigured"],
    ]


def test_only_standard_pods_mount_the_configuration_read_only():
    pod = build_probe_pod(IMAGE, "p", "r", "standard", "osdc-git-cache-v1", ["allowed"])
    (mount,) = pod["spec"]["containers"][0]["volumeMounts"]
    (volume,) = pod["spec"]["volumes"]
    assert mount == {"name": volume["name"], "mountPath": "/etc/osdc-git-cache/v1", "readOnly": True}
    assert volume["configMap"]["name"] == "osdc-git-cache-v1"
    assert volume["configMap"]["optional"] is True
    assert [item["key"] for item in volume["configMap"]["items"]] == ["config.json", "ca.pem"]
    release = build_probe_pod(IMAGE, "p", "r", "release", None, ["denied"])
    assert (release["spec"]["containers"][0]["volumeMounts"], release["spec"]["volumes"]) == ([], [])


def test_the_probe_runs_as_the_pod_runs_it():
    """The command of the pod, with a mode that finds no mount on this host."""
    pod = build_probe_pod(IMAGE, "p", "r", "standard", None, ["unconfigured"])
    proc = subprocess.run(pod["spec"]["containers"][0]["command"], capture_output=True, text=True)
    assert proc.returncode == 1
    assert proc.stderr.strip().endswith("CheckError: /etc/osdc-git-cache/v1 is not mounted")


def test_every_probe_passes_and_is_deleted():
    cluster = Cluster()
    rows = cluster.run()
    assert set(rows) == {"git_object_cache_allowed", "git_object_cache_denied", "git_object_cache_unconfigured"}
    assert {(row["status"], row["reason"]) for row in rows.values()} == {("passed", "all is well")}
    assert {args[1] for args in cluster.deleted} == {pod["metadata"]["name"] for pod in cluster.applied}


def test_a_probe_next_to_a_cache_pod_proves_nothing():
    assert judge({"node": "base-2", "summary": "ok"}, {"base-2"})[0] is False
    # base-1 hosts a cache pod that is not ready: its node counts too.
    rows = Cluster(node="base-1").run()
    assert {row["status"] for row in rows.values()} == {"failed"}
    assert "next to a cache pod" in rows["git_object_cache_denied"]["reason"]


def test_a_probe_that_exits_with_an_error_fails_with_its_last_words():
    row = Cluster(exit_code=1).run()["git_object_cache_denied"]
    assert row["status"] == "failed"
    assert "port 443 is not blocked" in row["reason"]


def test_cache_pods_wants_one_that_is_ready():
    assert cache_pods(Cluster()) == ("2001:db8::2", {"base-1", "base-2"})
    with pytest.raises(PodCheckError, match="none of the 1 git-object-cache pods is ready"):
        cache_pods(Cluster(cache=CACHE_PODS[:1]))


def test_cache_pods_reports_an_unreachable_cluster(monkeypatch):
    monkeypatch.setattr("actions_cache_check.KUBECTL_ATTEMPTS", 1)
    with pytest.raises(KubectlError, match="forbidden"):
        cache_pods(lambda cmd, **kwargs: _proc(returncode=1, stderr="forbidden"))


def test_old_probes_are_swept():
    old = [{"metadata": {"name": "old", "creationTimestamp": "2020-01-01T00:00:00Z"}}]
    cluster = Cluster(old=old)
    cluster.run()
    assert cluster.deleted[0][1] == "old"
