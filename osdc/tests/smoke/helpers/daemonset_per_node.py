"""Per-node DaemonSet assertion: every node runs a Ready pod at the current revision.

``assert_daemonset_healthy`` compares status counts and tolerates a gap that
unstable nodes can explain. A fail-closed security DaemonSet needs a stronger
proof: every node that is not being deleted has a Ready pod of the DaemonSet's
current revision, and no pod has a failing init container.
"""

from __future__ import annotations

import subprocess

from .cli import run_kubectl
from .retry import BACKOFF_DELAYS, retry_with_backoff

__all__ = ["assert_daemonset_every_node_ready"]

# Init container waiting reasons that mean the container ran (or cannot run)
# and will not succeed on its own. Image pulls and PodInitializing are
# transient and left to the bounded wait.
_FAILING_WAIT_REASONS = frozenset(
    {
        "CrashLoopBackOff",
        "Error",
        "CreateContainerConfigError",
        "CreateContainerError",
        "InvalidImageName",
        "RunContainerError",
        "ErrImageNeverPull",
    }
)

_LOG_TAIL_LINES = 100


class _InitContainerFailedError(Exception):
    """A confirmed failing init container.

    Not an AssertionError, so retry_with_backoff propagates it at once instead
    of sleeping through the rest of its schedule.
    """


def _kubectl_json(args: list[str], namespace: str | None = None) -> dict:
    try:
        result = run_kubectl(args, namespace=namespace)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        stderr = getattr(e, "stderr", "") or ""
        raise AssertionError(f"kubectl {' '.join(args)} failed: {stderr.strip() or e}") from e
    assert isinstance(result, dict)
    return result


def _owned_by(obj: dict, uid: str) -> bool:
    return any(ref.get("uid") == uid for ref in obj.get("metadata", {}).get("ownerReferences", []))


def _current_revision_hash(ds: dict, revisions: dict) -> str:
    uid = ds["metadata"]["uid"]
    name = ds["metadata"]["name"]
    owned = [r for r in revisions.get("items", []) if _owned_by(r, uid)]
    assert owned, f"daemonset/{name}: no ControllerRevision owned by it (uid {uid})"
    newest = max(owned, key=lambda r: int(r.get("revision", 0)))
    revision_hash = newest.get("metadata", {}).get("labels", {}).get("controller-revision-hash")
    assert revision_hash, f"daemonset/{name}: ControllerRevision {newest['metadata'].get('name')} has no hash label"
    return revision_hash


def _target_nodes(nodes: dict, node_os: str | None) -> list[str]:
    targets = []
    for node in nodes.get("items", []):
        meta = node.get("metadata", {})
        if meta.get("deletionTimestamp"):
            continue
        os_label = meta.get("labels", {}).get("kubernetes.io/os")
        if node_os is not None and os_label is not None and os_label != node_os:
            continue
        targets.append(meta["name"])
    return sorted(targets)


def _failing_init_container(pod: dict, init_container_name: str | None) -> tuple[str, str] | None:
    """Return (container, why) for an init container failing in its current state, else None.

    Only the current state counts: an init container that failed once and then
    succeeded (``lastState`` non-zero, ``state.terminated.exitCode`` 0) passes.
    """
    for status in pod.get("status", {}).get("initContainerStatuses", []):
        container = status.get("name", "")
        if init_container_name is not None and container != init_container_name:
            continue
        state = status.get("state", {})
        terminated = state.get("terminated")
        if terminated is not None:
            exit_code = terminated.get("exitCode", 0)
            if exit_code != 0:
                return container, f"terminated with exit code {exit_code} ({terminated.get('reason', 'unknown')})"
            continue
        waiting = state.get("waiting") or {}
        reason = waiting.get("reason")
        if reason in _FAILING_WAIT_REASONS:
            return container, f"waiting: {reason}"
    return None


def _is_ready_at(pod: dict, revision_hash: str) -> bool:
    if pod.get("metadata", {}).get("labels", {}).get("controller-revision-hash") != revision_hash:
        return False
    status = pod.get("status", {})
    if status.get("phase") != "Running":
        return False
    return any(c.get("type") == "Ready" and c.get("status") == "True" for c in status.get("conditions", []))


def _describe_pod(pod: dict, revision_hash: str) -> str:
    meta = pod.get("metadata", {})
    pod_hash = meta.get("labels", {}).get("controller-revision-hash")
    revision = "current revision" if pod_hash == revision_hash else f"revision {pod_hash}, want {revision_hash}"
    phase = pod.get("status", {}).get("phase", "Unknown")
    ready = any(
        c.get("type") == "Ready" and c.get("status") == "True" for c in pod.get("status", {}).get("conditions", [])
    )
    return f"pod {meta.get('name')} ({phase}, {'Ready' if ready else 'not Ready'}, {revision})"


def _init_container_log(namespace: str, pod_name: str, container: str) -> str:
    errors = []
    for extra in ([], ["--previous"]):
        args = ["logs", pod_name, "-c", container, f"--tail={_LOG_TAIL_LINES}", *extra]
        try:
            log = run_kubectl(args, namespace=namespace, json_output=False)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            errors.append(f"kubectl {' '.join(args)}: {(getattr(e, 'stderr', '') or str(e)).strip()}")
            continue
        if isinstance(log, str) and log.strip():
            return log
    return "(no init container log: " + ("; ".join(errors) or "empty") + ")"


def assert_daemonset_every_node_ready(
    namespace: str,
    name: str,
    *,
    init_container_name: str | None = None,
    node_os: str | None = "linux",
    delays: list[float] | None = None,
) -> None:
    """Assert every node that is not being deleted has a Ready pod of the DaemonSet's current revision.

    Every attempt reads live state (the DaemonSet, its ControllerRevisions, the
    nodes and its pods), so a node that joined after the session started is
    checked too. Nodes and pods count only when owned by this DaemonSet's UID.
    Nodes with a ``kubernetes.io/os`` label other than ``node_os`` are skipped;
    unlabeled nodes are checked.

    Missing or not-yet-Ready pods (new nodes, rollouts, image pulls) are waited
    for with ``retry_with_backoff``. A failing init container is never accepted:
    once a second live read confirms it, the assertion fails at once with the
    container's log instead of waiting out the backoff.

    Args:
        namespace: Namespace of the DaemonSet.
        name: DaemonSet name.
        init_container_name: Init container to judge; all init containers when None.
        node_os: Value of ``kubernetes.io/os`` the DaemonSet targets; None checks every node.
        delays: Backoff schedule override (tests); defaults to the CI-aware schedule.

    Raises:
        AssertionError: naming every node without a Ready pod at the current
            revision, or every failing init container with its log.
    """
    schedule = BACKOFF_DELAYS if delays is None else delays
    attempt = {"n": 0}

    def check() -> None:
        first_attempt = attempt["n"] == 0
        attempt["n"] += 1

        ds = _kubectl_json(["get", f"daemonset/{name}"], namespace=namespace)
        generation = ds["metadata"].get("generation", 0)
        observed = ds.get("status", {}).get("observedGeneration", 0)
        assert observed >= generation, (
            f"daemonset/{name}: controller has not observed generation {generation} yet (observed {observed})"
        )
        match_labels = ds["spec"]["selector"]["matchLabels"]
        selector = ",".join(f"{k}={v}" for k, v in sorted(match_labels.items()))
        revisions = _kubectl_json(["get", "controllerrevisions", "-l", selector], namespace=namespace)
        nodes = _kubectl_json(["get", "nodes"])
        pods = _kubectl_json(["get", "pods", "-l", selector], namespace=namespace)

        revision_hash = _current_revision_hash(ds, revisions)
        targets = _target_nodes(nodes, node_os)
        assert targets, f"daemonset/{name}: no target nodes (node_os={node_os!r})"

        uid = ds["metadata"]["uid"]
        pods_by_node: dict[str, list[dict]] = {}
        for pod in pods.get("items", []):
            if pod.get("metadata", {}).get("deletionTimestamp") or not _owned_by(pod, uid):
                continue
            pods_by_node.setdefault(pod.get("spec", {}).get("nodeName", ""), []).append(pod)

        failing: list[tuple[str, dict, str, str]] = []
        uncovered: list[str] = []
        for node in targets:
            covered = False
            seen = []
            for pod in pods_by_node.get(node, []):
                failure = _failing_init_container(pod, init_container_name)
                if failure is not None:
                    failing.append((node, pod, *failure))
                    seen.append(f"pod {pod['metadata'].get('name')} init container {failure[0]} {failure[1]}")
                elif _is_ready_at(pod, revision_hash):
                    covered = True
                else:
                    seen.append(_describe_pod(pod, revision_hash))
            if not covered:
                uncovered.append(f"  {node}: {'; '.join(seen) or 'no pod'}")

        if failing:
            if first_attempt and schedule:
                raise AssertionError(
                    f"daemonset/{name}: {len(failing)} failing init container(s); confirming on a fresh read"
                )
            details = []
            for node, pod, container, why in failing:
                pod_name = pod["metadata"]["name"]
                log = _init_container_log(namespace, pod_name, container)
                details.append(f"--- node {node}, pod {pod_name}, init container {container} {why}:\n{log}")
            raise _InitContainerFailedError(
                f"daemonset/{name}: init container failing on {len(failing)} node(s):\n" + "\n".join(details)
            )

        assert not uncovered, (
            f"daemonset/{name}: {len(uncovered)} of {len(targets)} node(s) have no Ready pod "
            f"at revision {revision_hash}:\n" + "\n".join(uncovered)
        )

    try:
        retry_with_backoff(check, delays=schedule)
    except _InitContainerFailedError as e:
        raise AssertionError(str(e)) from None
