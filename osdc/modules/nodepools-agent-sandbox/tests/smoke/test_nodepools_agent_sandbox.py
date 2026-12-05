"""Smoke tests for the nodepools-agent-sandbox module.

Validates the dedicated gVisor fleet: both NodePools exist with the isolating
node-fleet=ai-sandbox taint, and their EC2NodeClasses launch nodes from the custom
AMI with runsc baked in (without which runtimeClassName=gvisor pods can never
start) rather than installing it from userData at boot.
"""

from __future__ import annotations

import json
import subprocess

import pytest
from helpers import run_kubectl

pytestmark = [pytest.mark.live]

# The generator names each NodePool "<fleet>-<instance size>". The fleet prefers
# c7a.4xlarge and falls back to c7a.8xlarge (defs/ai-sandbox.yaml), so exactly these two.
NODEPOOL_PREFIX = "ai-sandbox-"
EXPECTED_NODEPOOLS = {"ai-sandbox-4xlarge": "c7a.4xlarge", "ai-sandbox-8xlarge": "c7a.8xlarge"}
MODULE_LABEL = "nodepools-agent-sandbox"


def _sandbox_nodepools(all_nodepools: dict) -> dict[str, dict]:
    return {
        np["metadata"]["name"]: np
        for np in all_nodepools.get("items", [])
        if np["metadata"]["name"].startswith(NODEPOOL_PREFIX)
    }


@pytest.fixture(params=sorted(EXPECTED_NODEPOOLS))
def nodepool_name(request, all_nodepools: dict) -> str:
    names = sorted(_sandbox_nodepools(all_nodepools))
    assert request.param in names, (
        f"No NodePool {request.param} found — nodepools-agent-sandbox not deployed. Existing: {names}"
    )
    return request.param


@pytest.fixture
def nodepool(all_nodepools: dict, nodepool_name: str) -> dict:
    return _sandbox_nodepools(all_nodepools)[nodepool_name]


class TestAgentSandboxNodePool:
    def test_fleet_has_the_4xlarge_and_8xlarge_pools(self, all_nodepools: dict) -> None:
        """Exactly the two pools, on their instance types, the 4xlarge preferred. A
        stale pool left by a fleet resize would keep launching the old size."""
        pools = _sandbox_nodepools(all_nodepools)
        assert set(pools) == set(EXPECTED_NODEPOOLS), (
            f"Expected NodePools {sorted(EXPECTED_NODEPOOLS)}, got {sorted(pools)}."
        )
        for name, instance_type in EXPECTED_NODEPOOLS.items():
            requirements = pools[name]["spec"]["template"]["spec"]["requirements"]
            types = next(r["values"] for r in requirements if r["key"] == "node.kubernetes.io/instance-type")
            assert types == [instance_type], f"NodePool {name} must launch only {instance_type}, got {types}."
        assert pools["ai-sandbox-4xlarge"]["spec"]["weight"] > pools["ai-sandbox-8xlarge"]["spec"]["weight"], (
            "The c7a.4xlarge pool must outweigh the c7a.8xlarge fallback."
        )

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


# How many 7 vCPU / 12 GiB review tasks each instance type must hold
# (defs/ai-sandbox.yaml's sizing table; modules/agent-sandbox defs/l-x86iavx512-7-12.yaml).
REVIEW_SLOT = (7000, 12 * 1024)  # millicores, MiB
REVIEW_SLOTS_PER_NODE = {"c7a.4xlarge": 2, "c7a.8xlarge": 4}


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
        """The sizing table is an estimate; a live node is the truth. Allocatable less the
        requests of the daemonset pods actually on the node must still hold the review
        tasks the fleet was sized for — a daemonset gaining memory costs a slot here
        before it shows up as halved capacity."""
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
            slots = min(cpu // REVIEW_SLOT[0], mem // REVIEW_SLOT[1])
            assert slots >= REVIEW_SLOTS_PER_NODE[instance_type], (
                f"{name} ({instance_type}) leaves {cpu}m / {mem} MiB after daemonsets: {slots} review "
                f"tasks, not {REVIEW_SLOTS_PER_NODE[instance_type]}. Redo the sizing in defs/ai-sandbox.yaml."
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
        mise pins AWS_REGION to the state-bucket region for the whole project.
        """
        region = resolve_config("region")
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
            f"No AMI tagged osdc.io/ami=ai-sandbox-gvisor in {region} — the ai-sandbox fleet "
            f"cannot launch a node there. Build it with: just build-agent-sandbox-ami <cluster>"
        )

        newest = images[0]
        built_for = {t["Key"]: t["Value"] for t in newest.get("tags") or []}.get("K8sVersion")
        expected = str(resolve_config("eks_version"))
        assert built_for == expected, (
            f"Newest ai-sandbox AMI {newest['id']} in {region} was built for k8s {built_for!r}, "
            f"but the cluster runs {expected!r} — the fleet selects by tag only and would launch "
            f"nodes on the stale version. Rebuild it with: just build-agent-sandbox-ami <cluster>"
        )
