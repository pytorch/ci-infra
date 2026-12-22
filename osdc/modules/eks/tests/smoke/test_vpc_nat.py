"""Smoke tests for the VPC NAT gateways: the mode clusters.yaml asks for, and IPv4 egress through it.

Private subnets reach the IPv4 internet through either one regional NAT gateway
(base.nat_gateway_mode: regional) or the zonal NAT gateway of their own AZ.
These tests select the OpenTofu-managed gateway of the configured mode and check
where every private subnet's route table actually sends 0.0.0.0/0, so gateways
of the other mode kept by base.nat_gateway_retain_previous, or NAT gateways
created outside OpenTofu in the same VPC, never fail them.
"""

from __future__ import annotations

import json
import subprocess
import time
import uuid
from collections import defaultdict

import pytest
from helpers import DEFAULT_TIMEOUT, _proxy_bypass_env, retry_with_backoff, run_aws, run_kubectl

pytestmark = [pytest.mark.live, pytest.mark.aws]

# Defaults of the same-named variables in modules/eks/terraform/variables.tf,
# applied when clusters.yaml leaves the key unset.
TERRAFORM_NAT_EIPS_PER_AZ_DEFAULT = 32
TERRAFORM_NAT_SECONDARY_EIP_COUNT_DEFAULT = 7

PROBE_NAMESPACE = "default"
# Same pinned image as base/kubernetes/tls-mitigation.yaml, already on every base node.
PROBE_IMAGE = (
    "public.ecr.aws/docker/library/alpine:3.21@sha256:bc21487101ae47172509130ee1092cc273a831968d64b617776d1f69c81e42ab"
)
PROBE_URL = "https://github.com/pytorch/ci-infra.git/info/refs?service=git-upload-pack"
PROBE_TIMEOUT_S = 90


def assert_private_subnet_nat_routes(
    private_subnets: list[dict], route_tables: list[dict], expected_nat_by_az: dict[str, str]
) -> None:
    """Assert every private subnet's own route table sends 0.0.0.0/0 to the NAT gateway expected for its AZ.

    A subnet without an explicit association falls back to the VPC main route
    table, which OpenTofu does not manage, so that is a failure rather than
    something to follow.
    """
    table_by_subnet = {}
    for table in route_tables:
        for assoc in table.get("Associations", []):
            state = assoc.get("AssociationState", {}).get("State", "associated")
            if assoc.get("SubnetId") and state == "associated":
                table_by_subnet[assoc["SubnetId"]] = table

    problems = []
    for subnet in private_subnets:
        subnet_id, az = subnet["SubnetId"], subnet["AvailabilityZone"]
        table = table_by_subnet.get(subnet_id)
        if table is None:
            problems.append(f"{subnet_id} ({az}) has no explicit route table association (main table fallback)")
            continue
        expected = expected_nat_by_az.get(az)
        routes = [r for r in table.get("Routes", []) if r.get("DestinationCidrBlock") == "0.0.0.0/0"]
        if not routes:
            problems.append(f"{subnet_id} ({az}): route table {table['RouteTableId']} has no 0.0.0.0/0 route")
        elif expected is None or routes[0].get("NatGatewayId") != expected:
            target = routes[0].get("NatGatewayId") or routes[0].get("GatewayId")
            problems.append(f"{subnet_id} ({az}): 0.0.0.0/0 goes to {target}, expected {expected}")
        elif routes[0].get("State") != "active":
            problems.append(f"{subnet_id} ({az}): 0.0.0.0/0 to {expected} is {routes[0].get('State')!r}")
    assert not problems, "Private subnet IPv4 egress is misrouted:\n  " + "\n  ".join(problems)


def _tag(resource: dict, key: str) -> str | None:
    return next((t["Value"] for t in resource.get("Tags", []) if t["Key"] == key), None)


def _succeeded_ips_by_az(nat: dict) -> dict[str, list[str]]:
    ips = defaultdict(list)
    for address in nat.get("NatGatewayAddresses", []):
        if address.get("Status") == "succeeded":
            ips[address.get("AvailabilityZone")].append(address.get("PublicIp"))
    return dict(ips)


@pytest.mark.xdist_group("vpc-nat-egress")
class TestVPCNatGateway:
    """Verify private subnets egress IPv4 through the NAT gateways clusters.yaml configures."""

    @pytest.fixture(scope="class")
    def nat(self, cluster_config):
        mod = cluster_config["_module"]
        base = mod.base_config(cluster_config["cluster"], cluster_config["defaults"])
        settings = mod.validate_nat_config(cluster_config["cluster_id"], base)
        return {
            **settings,
            "single": base.get("single_nat_gateway", False) is True,
            "secondary_eips": base.get("nat_secondary_eip_count", TERRAFORM_NAT_SECONDARY_EIP_COUNT_DEFAULT),
        }

    @pytest.fixture(scope="class")
    def aws_ctx(self, eks_cluster_info, cluster_config):
        return {
            "region": cluster_config["cluster"].get("region", "us-west-2"),
            "vpc_id": eks_cluster_info["cluster"]["resourcesVpcConfig"]["vpcId"],
            "cluster_name": cluster_config["cluster"]["cluster_name"],
        }

    @staticmethod
    def _available_nat_gateways(aws_ctx) -> list[dict]:
        result = run_aws(
            [
                "ec2",
                "describe-nat-gateways",
                "--region",
                aws_ctx["region"],
                "--filter",
                f"Name=vpc-id,Values={aws_ctx['vpc_id']}",
                "Name=state,Values=available",
            ]
        )
        return result.get("NatGateways", [])

    @staticmethod
    def _route_tables(aws_ctx) -> list[dict]:
        result = run_aws(
            [
                "ec2",
                "describe-route-tables",
                "--region",
                aws_ctx["region"],
                "--filters",
                f"Name=vpc-id,Values={aws_ctx['vpc_id']}",
            ]
        )
        return result.get("RouteTables", [])

    def test_regional_nat_gateway(self, nat, aws_ctx, private_subnets):
        if nat["mode"] != "regional":
            pytest.skip("base.nat_gateway_mode is not regional")
        name = f"{aws_ctx['cluster_name']}-vpc-nat-regional"
        per_az = nat["eips_per_az"] or TERRAFORM_NAT_EIPS_PER_AZ_DEFAULT
        private_azs = {s["AvailabilityZone"] for s in private_subnets}

        def check() -> str:
            nats = [
                n
                for n in self._available_nat_gateways(aws_ctx)
                if n.get("AvailabilityMode") == "regional" and _tag(n, "Name") == name
            ]
            assert len(nats) == 1, f"Expected one available regional NAT gateway named {name}, found {nats}"
            regional = nats[0]
            assert regional.get("AutoProvisionZones") == "disabled", (
                f"{regional['NatGatewayId']} AutoProvisionZones is {regional.get('AutoProvisionZones')!r}, "
                "expected 'disabled' (manual mode: OpenTofu owns each AZ's EIPs)"
            )
            ips = _succeeded_ips_by_az(regional)
            assert set(ips) == private_azs, (
                f"Regional NAT AZs {sorted(ips)} != private subnet AZs {sorted(private_azs)}"
            )
            wrong = {az: len(set(v)) for az, v in ips.items() if len(v) != per_az or len(set(v)) != per_az}
            assert not wrong, f"Expected {per_az} distinct succeeded EIPs per AZ, got {wrong}"
            return regional["NatGatewayId"]

        nat_id = retry_with_backoff(check)
        expected = dict.fromkeys(private_azs, nat_id)
        assert_private_subnet_nat_routes(private_subnets, self._route_tables(aws_ctx), expected)

    def test_zonal_nat_gateways(self, nat, aws_ctx, private_subnets):
        if nat["mode"] != "zonal":
            pytest.skip("base.nat_gateway_mode is not zonal")
        prefix = f"{aws_ctx['cluster_name']}-vpc-nat-"
        expected_count = 1 if nat["single"] else len(private_subnets)
        private_azs = {s["AvailabilityZone"] for s in private_subnets}

        def check() -> list[dict]:
            nats = [
                n
                for n in self._available_nat_gateways(aws_ctx)
                if n.get("AvailabilityMode", "zonal") == "zonal"
                and _tag(n, "ManagedBy") == "opentofu"
                and (_tag(n, "Name") or "").startswith(prefix)
            ]
            assert len(nats) == expected_count, (
                f"Expected {expected_count} available OpenTofu zonal NAT gateways named {prefix}*, "
                f"found {[n['NatGatewayId'] for n in nats]}"
            )
            for n in nats:
                count = sum(len(v) for v in _succeeded_ips_by_az(n).values())
                assert count == 1 + nat["secondary_eips"], (
                    f"{n['NatGatewayId']} has {count} succeeded addresses, expected {1 + nat['secondary_eips']}"
                )
            return nats

        nats = retry_with_backoff(check)
        if nat["single"]:
            expected = dict.fromkeys(private_azs, nats[0]["NatGatewayId"])
        else:
            subnet_ids = [n["SubnetId"] for n in nats]
            subnets = run_aws(["ec2", "describe-subnets", "--region", aws_ctx["region"], "--subnet-ids", *subnet_ids])[
                "Subnets"
            ]
            az_by_subnet = {s["SubnetId"]: s["AvailabilityZone"] for s in subnets}
            expected = {az_by_subnet[n["SubnetId"]]: n["NatGatewayId"] for n in nats}
            assert len(expected) == len(nats), f"Two zonal NAT gateways share an AZ: {sorted(az_by_subnet.items())}"
            assert set(expected) == private_azs, (
                f"Zonal NAT gateways cover AZs {sorted(expected)}, expected one in each of {sorted(private_azs)}"
            )
        assert_private_subnet_nat_routes(private_subnets, self._route_tables(aws_ctx), expected)

    def test_github_egress_from_private_subnet(self):
        """A pod on a base node, in a private subnet, fetches GitHub's smart-HTTP git ref advertisement.

        Base nodes keep running while a cluster is drained, so this proves IPv4
        egress through the NAT before runners are resumed.
        """
        name = f"osdc-nat-egress-probe-{uuid.uuid4().hex[:8]}"
        manifest = {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": name, "labels": {"osdc.io/smoke": "vpc-nat-egress"}},
            "spec": {
                "restartPolicy": "Never",
                "nodeSelector": {"role": "base-infrastructure", "kubernetes.io/os": "linux"},
                "tolerations": [{"key": "CriticalAddonsOnly", "operator": "Exists", "effect": "NoSchedule"}],
                "containers": [
                    {
                        "name": "probe",
                        "image": PROBE_IMAGE,
                        "command": [
                            "/bin/sh",
                            "-c",
                            f"wget -q -T 15 -O /tmp/refs '{PROBE_URL}' && head -c 256 /tmp/refs",
                        ],
                        "resources": {
                            "requests": {"cpu": "50m", "memory": "32Mi"},
                            "limits": {"cpu": "200m", "memory": "64Mi"},
                        },
                    }
                ],
            },
        }
        try:
            subprocess.run(
                ["kubectl", "-n", PROBE_NAMESPACE, "apply", "--request-timeout=60s", "-f", "-"],
                input=json.dumps(manifest),
                capture_output=True,
                text=True,
                timeout=DEFAULT_TIMEOUT,
                check=True,
                env=_proxy_bypass_env(),
            )
            phase, logs = self._await_probe(name)
        finally:
            subprocess.run(
                ["kubectl", "-n", PROBE_NAMESPACE, "delete", "pod", name, "--wait=false", "--ignore-not-found"],
                capture_output=True,
                timeout=DEFAULT_TIMEOUT,
                check=False,
                env=_proxy_bypass_env(),
            )
        assert phase == "Succeeded", f"GitHub egress probe {name} ended in phase {phase!r}. logs: {logs!r}"
        assert "# service=git-upload-pack" in logs, (
            f"No git-upload-pack ref advertisement from {PROBE_URL}. logs: {logs!r}"
        )

    @staticmethod
    def _await_probe(name: str) -> tuple[str, str]:
        deadline = time.monotonic() + PROBE_TIMEOUT_S
        phase = ""
        while time.monotonic() < deadline:
            pod = run_kubectl(["get", "pod", name], namespace=PROBE_NAMESPACE)
            phase = pod.get("status", {}).get("phase", "")
            if phase in ("Succeeded", "Failed"):
                break
            time.sleep(3)
        try:
            logs = run_kubectl(["logs", name], namespace=PROBE_NAMESPACE, json_output=False)
        except subprocess.CalledProcessError as exc:
            logs = f"<kubectl logs failed: {exc.stderr}>"
        return phase, logs
