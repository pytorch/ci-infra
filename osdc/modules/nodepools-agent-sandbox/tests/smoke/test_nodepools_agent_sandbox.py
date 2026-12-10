"""Smoke tests for the nodepools-agent-sandbox module.

Validates the dedicated gVisor fleet: the NodePool exists with the isolating
node-fleet=ai-sandbox taint, and its EC2NodeClass launches nodes from the custom
AMI with runsc baked in (without which runtimeClassName=gvisor pods can never
start) rather than installing it from userData at boot.
"""

from __future__ import annotations

import json
import subprocess

import pytest
from helpers import run_kubectl

pytestmark = [pytest.mark.live]

# The generator names each NodePool "<fleet>-<instance size>", so resolve it from
# the fleet prefix rather than pinning a size — otherwise resizing the fleet in
# defs/ai-sandbox.yaml silently breaks every test in this file.
NODEPOOL_PREFIX = "ai-sandbox-"
MODULE_LABEL = "nodepools-agent-sandbox"


@pytest.fixture
def nodepool_name(all_nodepools: dict) -> str:
    all_names = sorted(np["metadata"]["name"] for np in all_nodepools.get("items", []))
    names = [n for n in all_names if n.startswith(NODEPOOL_PREFIX)]
    assert names, (
        f"No NodePool named {NODEPOOL_PREFIX}* found — nodepools-agent-sandbox not deployed. Existing: {all_names}"
    )
    assert len(names) == 1, (
        f"Expected exactly one {NODEPOOL_PREFIX}* NodePool (a stale one left behind by a fleet resize?), got {names}."
    )
    return names[0]


@pytest.fixture
def nodepool(all_nodepools: dict, nodepool_name: str) -> dict:
    return next(n for n in all_nodepools["items"] if n["metadata"]["name"] == nodepool_name)


class TestAgentSandboxNodePool:
    def test_nodepool_exists(self, nodepool_name: str) -> None:
        assert nodepool_name.startswith(NODEPOOL_PREFIX)

    def test_nodepool_has_fleet_taint(self, nodepool: dict) -> None:
        taints = nodepool["spec"]["template"]["spec"].get("taints", [])
        fleet_taints = [(t["key"], t.get("value")) for t in taints if t["key"] == "node-fleet"]
        assert ("node-fleet", "ai-sandbox") in fleet_taints, (
            f"NodePool '{nodepool['metadata']['name']}' must carry the node-fleet=ai-sandbox "
            f"NoSchedule taint; got {taints}."
        )

    def test_nodes_carry_the_gvisor_label(self, nodepool: dict) -> None:
        """The gvisor RuntimeClass pins task pods to this label, so a node without it can
        never run a task, and a node with it must have runsc."""
        labels = nodepool["spec"]["template"]["metadata"].get("labels", {})
        assert labels.get("osdc.io/runtime") == "gvisor", (
            f"NodePool '{nodepool['metadata']['name']}' must label its nodes osdc.io/runtime=gvisor; got {labels}."
        )

    def test_only_empty_nodes_are_removed(self, nodepool: dict) -> None:
        """Consolidating an underutilized node would evict the tasks on it."""
        policy = nodepool["spec"]["disruption"]["consolidationPolicy"]
        assert policy == "WhenEmpty", (
            f"NodePool '{nodepool['metadata']['name']}' must consolidate only empty nodes, got {policy!r}."
        )

    def test_module_label(self, nodepool: dict) -> None:
        labels = nodepool["metadata"].get("labels", {})
        assert labels.get("osdc.io/module") == MODULE_LABEL, (
            f"NodePool '{nodepool['metadata']['name']}' must be labeled osdc.io/module={MODULE_LABEL}; got {labels}."
        )


# How many 6 vCPU / 11 GiB sandboxes each instance type must hold (defs/ai-sandbox.yaml's
# sizing notes; the task pod in modules/agent-sandbox kubernetes/base/sandbox-template.yaml).
TASK_SLOT = (6000, 11 * 1024)  # millicores, MiB
TASKS_PER_NODE = {"c7a.2xlarge": 1}


def _millicores(value: str) -> int:
    return int(value[:-1]) if value.endswith("m") else int(float(value) * 1000)


def _mib(value: str) -> int:
    units = {"Ki": 1 / 1024, "Mi": 1, "Gi": 1024}
    for suffix, factor in units.items():
        if value.endswith(suffix):
            return int(float(value[: -len(suffix)]) * factor)
    return int(value) // (1024 * 1024)


class TestLivePacking:
    def test_live_node_fits_its_slots(self) -> None:
        """A live node is the truth. Allocatable less the requests of the daemonset pods
        actually on the node must still hold the sandbox the fleet was sized for — a
        daemonset gaining memory fails here before task pods stop scheduling."""
        nodes = run_kubectl(["get", "nodes", "-l", "node-fleet=ai-sandbox"])["items"]
        if not nodes:
            pytest.skip("no ai-sandbox node is running to measure")
        for node in nodes:
            name = node["metadata"]["name"]
            instance_type = node["metadata"]["labels"]["node.kubernetes.io/instance-type"]
            pods = run_kubectl(["get", "pods", "-A", "--field-selector", f"spec.nodeName={name}"])["items"]
            cpu = _millicores(node["status"]["allocatable"]["cpu"])
            mem = _mib(node["status"]["allocatable"]["memory"])
            for pod in pods:
                if not any(o.get("kind") == "DaemonSet" for o in pod["metadata"].get("ownerReferences", [])):
                    continue
                for container in pod["spec"]["containers"]:
                    requests = container.get("resources", {}).get("requests", {})
                    cpu -= _millicores(requests.get("cpu", "0"))
                    mem -= _mib(requests.get("memory", "0"))
            slots = min(cpu // TASK_SLOT[0], mem // TASK_SLOT[1])
            assert slots >= TASKS_PER_NODE[instance_type], (
                f"{name} ({instance_type}) leaves {cpu}m / {mem} MiB after daemonsets: {slots} "
                f"tasks, not {TASKS_PER_NODE[instance_type]}. Redo the sizing in defs/ai-sandbox.yaml."
            )


class TestAgentSandboxNodeClass:
    def test_selects_the_gvisor_ami(self, nodepool_name: str) -> None:
        """Nodes must come up from the custom AMI with runsc baked in — a stock
        AL2023 node has no runsc, so every runtimeClassName=gvisor pod would fail
        to start on it."""
        ec2nc = run_kubectl(["get", "ec2nodeclasses.karpenter.k8s.aws", nodepool_name])
        terms = ec2nc["spec"].get("amiSelectorTerms", [])
        tags = [t.get("tags", {}) for t in terms]
        assert any(t.get("osdc.io/ami") == "ai-sandbox-gvisor" for t in tags), (
            f"EC2NodeClass '{nodepool_name}' must select the gVisor AMI by tag "
            f"osdc.io/ami=ai-sandbox-gvisor; got amiSelectorTerms={terms}."
        )
        assert not any(t.get("alias", "").startswith("al2023") for t in terms), (
            f"EC2NodeClass '{nodepool_name}' must not fall back to the stock AL2023 alias; got {terms}."
        )

    def test_selects_this_clusters_ami(self, nodepool_name: str, resolve_config) -> None:
        """All Meta clusters share one AWS account, so without the Cluster tag a cluster
        would launch whichever gVisor AMI was built last in its region, another
        cluster's included."""
        ec2nc = run_kubectl(["get", "ec2nodeclasses.karpenter.k8s.aws", nodepool_name])
        tags = [t.get("tags", {}) for t in ec2nc["spec"].get("amiSelectorTerms", [])]
        cluster = resolve_config("cluster_name")
        assert all(t.get("Cluster") == cluster for t in tags if "osdc.io/ami" in t), (
            f"EC2NodeClass '{nodepool_name}' must select only AMIs tagged Cluster={cluster}; got {tags}."
        )

    def test_no_userdata_script(self, nodepool_name: str) -> None:
        """gVisor is baked into the AMI. A userData install would mean fetching
        binaries on every scale-up and restarting containerd underneath a running
        kubelet — see packer/scripts/install-gvisor.sh."""
        ec2nc = run_kubectl(["get", "ec2nodeclasses.karpenter.k8s.aws", nodepool_name])
        user_data = ec2nc["spec"].get("userData", "")
        assert "runsc" not in user_data, (
            f"EC2NodeClass '{nodepool_name}' userData must not install runsc — it belongs in the AMI."
        )
        assert "systemctl restart containerd" not in user_data, (
            f"EC2NodeClass '{nodepool_name}' userData must never restart containerd."
        )

    def test_ami_exists_in_region(self, nodepool_name: str, resolve_config) -> None:
        """The tag selector matches nothing until the AMI is built, and Karpenter
        then silently never provisions. Fail here with the fix instead.

        Also guards the Kubernetes version: the def selects on osdc.io/ami alone,
        so the K8sVersion the build records is never read back at launch and an EKS
        bump would keep launching pre-upgrade nodes until the AMI is rebuilt (see
        the TODO in defs/ai-sandbox.yaml).

        AMIs are regional, so this must query the cluster's region explicitly —
        mise pins AWS_REGION to the state-bucket region for the whole project — and
        the fleet selects this cluster's own image, by its Cluster tag.
        """
        region = resolve_config("region")
        cluster = resolve_config("cluster_name")
        proc = subprocess.run(
            [
                "aws",
                "ec2",
                "describe-images",
                "--region",
                region,
                "--owners",
                "self",
                "--filters",
                "Name=tag:osdc.io/ami,Values=ai-sandbox-gvisor",
                f"Name=tag:Cluster,Values={cluster}",
                "Name=state,Values=available",
                # Newest first: that is the one Karpenter launches, so it is the one
                # whose K8sVersion has to match.
                "--query",
                "reverse(sort_by(Images, &CreationDate))[].{id: ImageId, tags: Tags}",
                "--output",
                "json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"aws ec2 describe-images failed: {proc.stderr.strip()}"
        images = json.loads(proc.stdout or "[]")
        assert images, (
            f"No AMI tagged osdc.io/ami=ai-sandbox-gvisor and Cluster={cluster} in {region} — the "
            f"ai-sandbox fleet cannot launch a node. Build it with: just build-agent-sandbox-ami {cluster}"
        )

        newest = images[0]
        built_for = {t["Key"]: t["Value"] for t in newest.get("tags") or []}.get("K8sVersion")
        expected = str(resolve_config("eks_version"))
        assert built_for == expected, (
            f"Newest ai-sandbox AMI {newest['id']} in {region} was built for k8s {built_for!r}, "
            f"but the cluster runs {expected!r} — the fleet selects by tag only and would launch "
            f"nodes on the stale version. Rebuild it with: just build-agent-sandbox-ami {cluster}"
        )
