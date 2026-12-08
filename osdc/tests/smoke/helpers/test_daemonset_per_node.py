"""Unit tests for assert_daemonset_every_node_ready.

A fake cluster answers the helper's kubectl calls; each test changes its state
between reads to model nodes joining, rollouts and failing init containers.
"""

from __future__ import annotations

import subprocess
from unittest.mock import MagicMock, patch

import pytest
from helpers.daemonset_per_node import assert_daemonset_every_node_ready

NS = "kube-system"
NAME = "nfsd-mitigation"
UID = "ds-uid"
CURRENT = "hash-new"
DELAYS = [1.0, 2.0, 3.0]


def _node(name: str, *, deleting: bool = False, os_label: str | None = "linux") -> dict:
    meta: dict = {"name": name, "labels": {}}
    if os_label is not None:
        meta["labels"]["kubernetes.io/os"] = os_label
    if deleting:
        meta["deletionTimestamp"] = "2026-12-08T00:00:00Z"
    return {"metadata": meta}


def _pod(
    node: str,
    *,
    revision: str = CURRENT,
    ready: bool = True,
    owner: str = UID,
    init_state: dict | None = None,
    init_last_state: dict | None = None,
    name: str | None = None,
) -> dict:
    init_status = {"name": "disable-nfsd", "state": init_state or {"terminated": {"exitCode": 0}}}
    if init_last_state is not None:
        init_status["lastState"] = init_last_state
    return {
        "metadata": {
            "name": name or f"{NAME}-{node}",
            "labels": {"app": NAME, "controller-revision-hash": revision},
            "ownerReferences": [{"uid": owner}],
        },
        "spec": {"nodeName": node},
        "status": {
            "phase": "Running" if ready else "Pending",
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
            "initContainerStatuses": [init_status],
        },
    }


def _revision(revision_hash: str, number: int, owner: str = UID) -> dict:
    return {
        "metadata": {
            "name": f"{NAME}-{revision_hash}",
            "labels": {"controller-revision-hash": revision_hash},
            "ownerReferences": [{"uid": owner}],
        },
        "revision": number,
    }


class FakeCluster:
    """Answers run_kubectl from mutable state; ``on_read`` mutates it after each DaemonSet read."""

    def __init__(self, nodes: list[dict], pods: list[dict]) -> None:
        self.nodes = nodes
        self.pods = pods
        self.revisions = [_revision("hash-old", 1), _revision(CURRENT, 2)]
        self.generation = 2
        self.observed = 2
        self.logs: dict[tuple[str, bool], str] = {}
        self.ds_reads = 0
        self.on_read: list = []
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], namespace: str | None = None, timeout: int = 90, *, json_output: bool = True):
        self.calls.append(args)
        if args[0] == "logs":
            return self.logs.get((args[1], "--previous" in args), "")
        resource = args[1]
        if resource == f"daemonset/{NAME}":
            if self.ds_reads < len(self.on_read):
                self.on_read[self.ds_reads](self)
            self.ds_reads += 1
            return {
                "metadata": {"name": NAME, "uid": UID, "generation": self.generation},
                "spec": {"selector": {"matchLabels": {"app": NAME}}},
                "status": {"observedGeneration": self.observed},
            }
        if resource == "controllerrevisions":
            return {"items": self.revisions}
        if resource == "nodes":
            return {"items": self.nodes}
        if resource == "pods":
            return {"items": self.pods}
        raise AssertionError(f"unexpected kubectl call {args}")


def _run(cluster: FakeCluster, delays: list[float] | None = None) -> MagicMock:
    with (
        patch("helpers.daemonset_per_node.run_kubectl", cluster),
        patch("helpers.retry.time.sleep") as sleep,
    ):
        assert_daemonset_every_node_ready(
            NS, NAME, init_container_name="disable-nfsd", delays=DELAYS if delays is None else delays
        )
    return sleep


def _fails(cluster: FakeCluster, delays: list[float] | None = None) -> tuple[str, MagicMock]:
    with (
        patch("helpers.daemonset_per_node.run_kubectl", cluster),
        patch("helpers.retry.time.sleep") as sleep,
        pytest.raises(AssertionError) as exc,
    ):
        assert_daemonset_every_node_ready(
            NS, NAME, init_container_name="disable-nfsd", delays=DELAYS if delays is None else delays
        )
    return str(exc.value), sleep


class TestPasses:
    def test_every_node_ready_at_current_revision(self) -> None:
        cluster = FakeCluster([_node("a"), _node("b")], [_pod("a"), _pod("b")])
        sleep = _run(cluster)
        sleep.assert_not_called()
        assert ["get", "nodes"] in cluster.calls
        assert ["get", "pods", "-l", f"app={NAME}"] in cluster.calls

    def test_deleting_node_without_pod_skipped(self) -> None:
        cluster = FakeCluster([_node("a"), _node("gone", deleting=True)], [_pod("a")])
        _run(cluster)

    def test_non_linux_node_skipped(self) -> None:
        cluster = FakeCluster([_node("a"), _node("win", os_label="windows")], [_pod("a")])
        _run(cluster)

    def test_new_node_converges_on_retry(self) -> None:
        cluster = FakeCluster([_node("a"), _node("new")], [_pod("a")])
        cluster.on_read = [lambda c: None, lambda c: c.pods.append(_pod("new"))]
        sleep = _run(cluster)
        assert sleep.call_count == 1

    def test_recovered_init_container(self) -> None:
        pod = _pod("a", init_last_state={"terminated": {"exitCode": 1}})
        _run(FakeCluster([_node("a")], [pod]))

    def test_waits_for_controller_to_observe_generation(self) -> None:
        cluster = FakeCluster([_node("a")], [_pod("a")])
        cluster.observed = 1

        def catch_up(c: FakeCluster) -> None:
            c.observed = 2

        cluster.on_read = [lambda c: None, catch_up]
        sleep = _run(cluster)
        assert sleep.call_count == 1

    def test_transient_kubectl_failure_retried(self) -> None:
        cluster = FakeCluster([_node("a")], [_pod("a")])
        real = cluster.__call__
        failed = {"done": False}

        def flaky(args, namespace=None, timeout=90, *, json_output=True):
            if args == ["get", "nodes"] and not failed["done"]:
                failed["done"] = True
                raise subprocess.CalledProcessError(1, "kubectl", stderr="i/o timeout")
            return real(args, namespace, timeout, json_output=json_output)

        with patch("helpers.daemonset_per_node.run_kubectl", flaky), patch("helpers.retry.time.sleep") as sleep:
            assert_daemonset_every_node_ready(NS, NAME, init_container_name="disable-nfsd", delays=DELAYS)
        assert sleep.call_count == 1


class TestFails:
    def test_live_read_catches_node_added_later(self) -> None:
        cluster = FakeCluster([_node("a")], [_pod("a")])
        cluster.nodes.append(_node("late"))
        message, _ = _fails(cluster)
        assert "late: no pod" in message
        assert "1 of 2 node(s)" in message

    def test_node_missing_pod_after_bounded_wait(self) -> None:
        message, sleep = _fails(FakeCluster([_node("a"), _node("b")], [_pod("a")]))
        assert sleep.call_count == len(DELAYS)
        assert "b: no pod" in message

    def test_unlabeled_node_still_checked(self) -> None:
        message, _ = _fails(FakeCluster([_node("a"), _node("bare", os_label=None)], [_pod("a")]))
        assert "bare: no pod" in message

    def test_cordoned_or_young_node_not_skipped(self) -> None:
        message, _ = _fails(FakeCluster([_node("a")], [_pod("a", ready=False)]))
        assert "not Ready" in message

    def test_stale_revision(self) -> None:
        cluster = FakeCluster([_node("a")], [_pod("a", revision="hash-old")])
        cluster.revisions.append(_revision("foreign", 9, owner="other-ds"))
        message, _ = _fails(cluster)
        assert f"revision hash-old, want {CURRENT}" in message

    def test_pod_of_other_owner_ignored(self) -> None:
        message, _ = _fails(FakeCluster([_node("a")], [_pod("a", owner="other-ds")]))
        assert "a: no pod" in message

    def test_no_owned_revision(self) -> None:
        cluster = FakeCluster([_node("a")], [_pod("a")])
        cluster.revisions = [_revision(CURRENT, 1, owner="other-ds")]
        message, _ = _fails(cluster)
        assert "no ControllerRevision owned by it" in message

    def test_no_target_nodes(self) -> None:
        message, _ = _fails(FakeCluster([_node("gone", deleting=True)], []))
        assert "no target nodes" in message

    @pytest.mark.parametrize(
        ("state", "why"),
        [
            ({"terminated": {"exitCode": 1, "reason": "Error"}}, "exit code 1"),
            ({"waiting": {"reason": "CrashLoopBackOff"}}, "CrashLoopBackOff"),
        ],
    )
    def test_failing_init_fails_fast_with_log(self, state: dict, why: str) -> None:
        pod = _pod("a", ready=False, init_state=state)
        cluster = FakeCluster([_node("a"), _node("b")], [pod, _pod("b")])
        cluster.logs[(pod["metadata"]["name"], False)] = "FAILED: nfsd is loaded and could not be unloaded"
        message, sleep = _fails(cluster)
        assert sleep.call_count == 1
        assert why in message
        assert "node a" in message
        assert "could not be unloaded" in message

    def test_failing_init_on_ready_looking_pod_never_accepted(self) -> None:
        pod = _pod("a", init_state={"terminated": {"exitCode": 1}})
        message, _ = _fails(FakeCluster([_node("a")], [pod]), delays=[])
        assert "init container failing on 1 node(s)" in message

    def test_failing_init_log_falls_back_to_previous(self) -> None:
        pod = _pod("a", ready=False, init_state={"waiting": {"reason": "CrashLoopBackOff"}})
        cluster = FakeCluster([_node("a")], [pod])
        cluster.logs[(pod["metadata"]["name"], True)] = "previous run: nfsd is built into kernel"
        message, _ = _fails(cluster)
        assert "previous run: nfsd is built into kernel" in message

    def test_failing_init_log_unavailable(self) -> None:
        pod = _pod("a", ready=False, init_state={"waiting": {"reason": "CrashLoopBackOff"}})
        cluster = FakeCluster([_node("a")], [pod])
        real = cluster.__call__

        def no_logs(args, namespace=None, timeout=90, *, json_output=True):
            if args[0] == "logs":
                raise subprocess.CalledProcessError(1, "kubectl", stderr="container not found")
            return real(args, namespace, timeout, json_output=json_output)

        with (
            patch("helpers.daemonset_per_node.run_kubectl", no_logs),
            patch("helpers.retry.time.sleep"),
            pytest.raises(AssertionError) as exc,
        ):
            assert_daemonset_every_node_ready(NS, NAME, init_container_name="disable-nfsd", delays=DELAYS)
        assert "no init container log" in str(exc.value)
        assert "container not found" in str(exc.value)

    def test_failing_init_on_node_that_starts_deleting_is_dropped(self) -> None:
        pod = _pod("a", ready=False, init_state={"terminated": {"exitCode": 1}})
        cluster = FakeCluster([_node("a"), _node("b")], [pod, _pod("b")])

        def start_deleting(c: FakeCluster) -> None:
            c.nodes[0] = _node("a", deleting=True)

        cluster.on_read = [lambda c: None, start_deleting]
        sleep = _run(cluster)
        assert sleep.call_count == 1
