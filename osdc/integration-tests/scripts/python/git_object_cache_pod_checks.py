"""Pod-level checks of who can reach the git-object-cache, and that a job pod starts without its ConfigMap.

Each check runs git_object_cache_probe.py in a short-lived pod on the runner fleet, with the labels and
the mount of a job pod. The VPC CNI enforces a NetworkPolicy on the node of the pod that receives the
traffic, so a check counts only from a node that hosts no cache pod.
"""

import json
from collections.abc import Callable, Collection
from datetime import UTC, datetime
from pathlib import Path

from actions_cache_check import run_kubectl
from actions_cache_pod_checks import (
    CHECK_LABEL,
    PROBE_MARKER,
    RUN_LABEL,
    PodCheck,
    PodCheckError,
    SyncSettings,
    build_pod,
    delete_pods,
    stale_pods,
)
from git_object_cache_probe import MOUNT
from run import run_cmd

CACHE_NAMESPACE = "git-object-cache"
CACHE_SELECTOR = "app.kubernetes.io/name=git-object-cache"
CHECK_LABEL_VALUE = "git-object-cache"
CONFIGMAP = "osdc-git-cache-v1"
ABSENT_CONFIGMAP = "osdc-git-cache-v1-absent"
VOLUME = "osdc-git-cache"
PROBE = Path(__file__).with_name("git_object_cache_probe.py")


def _settings(image: str) -> SyncSettings:
    """What PodCheck and build_pod want for the actions-cache. Of these, only the image reaches the probe's pod."""
    return SyncSettings(image=image, repos="pytorch/pytorch:main", wait_timeout=0, bucket="", region="")


def build_probe_pod(
    image: str, name: str, run_id: str, workflow_class: str, configmap: str | None, probe_args: list[str]
) -> dict:
    """The pod of build_pod, as a job pod of *workflow_class* that runs the probe.

    A release pod gets the client label too: its workflow class alone has to keep it out.
    """
    pod = build_pod(_settings(image), name, run_id, fetcher_url="", syncs=1)
    pod["metadata"]["labels"] = {
        CHECK_LABEL: CHECK_LABEL_VALUE,
        RUN_LABEL: run_id,
        "osdc.io/workflow-class": workflow_class,
        "osdc.io/git-object-cache": "client",
    }
    (container,) = pod["spec"]["containers"]
    container["command"] = ["python3", "-c", PROBE.read_text(), *probe_args]
    container["env"] = [
        {"name": "PROBE_MARKER", "value": PROBE_MARKER},
        {"name": "NODE_NAME", "valueFrom": {"fieldRef": {"fieldPath": "spec.nodeName"}}},
    ]
    container["volumeMounts"] = []
    pod["spec"]["volumes"] = []
    if configmap:
        container["volumeMounts"].append({"name": VOLUME, "mountPath": str(MOUNT), "readOnly": True})
        source = {
            "name": configmap,
            "optional": True,
            "defaultMode": 0o444,
            "items": [{"key": key, "path": key} for key in ("config.json", "ca.pem")],
        }
        pod["spec"]["volumes"].append({"name": VOLUME, "configMap": source})
    return pod


def judge(result: dict, cache_nodes: Collection[str]) -> tuple[bool, str]:
    if result["node"] in cache_nodes:
        return False, f"the probe ran on {result['node']}, next to a cache pod, so it proves nothing"
    return True, result["summary"]


class ProbeCheck(PodCheck):
    """Runs one probe to its end. A probe that finds something wrong exits with an error, which fails the check."""

    def __init__(self, name: str, run_id: str, manifest: dict, cache_nodes: Collection[str], run: Callable = run_cmd):
        super().__init__(
            _settings(manifest["spec"]["containers"][0]["image"]),
            name,
            run_id,
            fetcher_url="",
            syncs=1,
            evaluate=lambda result, _entries, _seconds: judge(result, cache_nodes),
            run=run,
        )
        self._manifest = manifest


def cache_pods(run: Callable = run_cmd) -> tuple[str, set[str]]:
    """The address of a running cache pod, and the nodes of all of them."""
    listed = run_kubectl(["get", "pods", "-l", CACHE_SELECTOR, "-o", "json"], run, namespace=CACHE_NAMESPACE)
    pods = json.loads(listed)["items"]
    addresses = [pod["status"]["podIP"] for pod in pods if _is_ready(pod)]
    if not addresses:
        raise PodCheckError(f"none of the {len(pods)} git-object-cache pods is ready")
    return addresses[0], {pod["spec"]["nodeName"] for pod in pods if pod["spec"].get("nodeName")}


def _is_ready(pod: dict) -> bool:
    conditions = pod["status"].get("conditions") or []
    return any(c["type"] == "Ready" and c["status"] == "True" for c in conditions)


def sweep_stale_pods(run: Callable = run_cmd) -> None:
    listed = run_kubectl(["get", "pods", "-l", f"{CHECK_LABEL}={CHECK_LABEL_VALUE}", "-o", "json"], run)
    names = stale_pods(json.loads(listed)["items"], datetime.now(tz=UTC))
    if names:
        delete_pods(run, *names)


def start_probe_checks(image: str, run_id: str, run: Callable = run_cmd) -> dict[str, PodCheck]:
    """Start every check; the keys are their report rows."""
    sweep_stale_pods(run)
    pod_ip, nodes = cache_pods(run)
    probes = {
        "allowed": ("standard", CONFIGMAP, ["allowed", pod_ip]),
        "denied": ("release", None, ["denied"]),
        "unconfigured": ("standard", ABSENT_CONFIGMAP, ["unconfigured"]),
    }
    checks: dict[str, PodCheck] = {}
    for probe, (workflow_class, configmap, probe_args) in probes.items():
        name = f"git-object-cache-check-{probe}"
        manifest = build_probe_pod(image, f"{name}-{run_id}", run_id, workflow_class, configmap, probe_args)
        checks[f"git_object_cache_{probe}"] = ProbeCheck(name, run_id, manifest, nodes, run)
    for check in checks.values():
        check.start()
    return checks
