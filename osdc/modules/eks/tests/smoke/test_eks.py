"""Smoke tests for EKS cluster and AWS infrastructure."""

import ipaddress
import subprocess

import pytest
import yaml
from helpers import (
    filter_daemonsets,
    get_unstable_node_names,
    pod_is_on_unstable_node,
    retry_with_backoff,
    run_aws,
    run_kubectl,
)

# AWS allocates EKS IPv6 service CIDRs from the RFC 4193 locally-assigned ULA
# range fd00::/8. The exact /48 ID is randomly assigned per cluster, so the
# only stable invariant we can assert is that the prefix falls inside fd00::/8.
_AWS_IPV6_ULA_RANGE = ipaddress.IPv6Network("fd00::/8")

pytestmark = [pytest.mark.live, pytest.mark.aws]


# ============================================================================
# Fixtures
# ============================================================================


@pytest.fixture(scope="session")
def eks_cluster_info(cluster_config):
    """Fetch EKS cluster description once for all tests."""
    cluster_name = cluster_config["cluster"]["cluster_name"]
    region = cluster_config["cluster"].get("region", "us-west-2")
    return run_aws(["eks", "describe-cluster", "--name", cluster_name, "--region", region])


# ============================================================================
# EKS Cluster
# ============================================================================


class TestEKSCluster:
    """Verify the EKS cluster is healthy and configured correctly."""

    def test_cluster_is_active(self, eks_cluster_info, cluster_config):
        status = eks_cluster_info["cluster"]["status"]
        cluster_name = cluster_config["cluster"]["cluster_name"]
        assert status == "ACTIVE", f"EKS cluster {cluster_name} status is {status}, expected ACTIVE"

    def test_cluster_version(self, eks_cluster_info, resolve_config):
        expected_version = resolve_config("eks_version", "1.35")
        actual_version = eks_cluster_info["cluster"]["version"]
        assert actual_version == expected_version, (
            f"EKS version {actual_version} does not match expected {expected_version}"
        )

    def test_oidc_provider_configured(self, eks_cluster_info, cluster_config):
        cluster_name = cluster_config["cluster"]["cluster_name"]
        oidc_issuer = eks_cluster_info["cluster"].get("identity", {}).get("oidc", {}).get("issuer", "")
        assert oidc_issuer, f"OIDC provider not configured for cluster {cluster_name}"


# ============================================================================
# EKS Addons
# ============================================================================


_REQUIRED_ADDONS = ["vpc-cni", "coredns", "kube-proxy", "aws-ebs-csi-driver"]

# Terminal addon statuses that indicate a real failure (not transient churn).
_ADDON_FAILURE_STATUSES = {"CREATE_FAILED", "DELETE_FAILED"}

# Addons backed by DaemonSets — their pod-level health is the real signal.
# Maps addon name to (namespace, pod label selector key, pod label selector value).
_DAEMONSET_ADDONS: dict[str, tuple[str, str, str]] = {
    "kube-proxy": ("kube-system", "k8s-app", "kube-proxy"),
    "vpc-cni": ("kube-system", "k8s-app", "aws-node"),
    "aws-ebs-csi-driver": ("kube-system", "app", "ebs-csi-node"),
}


class TestEKSAddons:
    """Verify required EKS addons are installed and healthy.

    Uses a two-layer check:
    1. Addon must not be in a terminal failure state (CREATE_FAILED, DELETE_FAILED).
    2. For DaemonSet-backed addons (kube-proxy, vpc-cni, ebs-csi), verify actual
       pod health — all pods on stable nodes must be Running. This is resilient to
       transient DEGRADED status caused by Karpenter node churn.
    """

    @pytest.mark.parametrize("addon_name", _REQUIRED_ADDONS)
    def test_addon_healthy(self, cluster_config, addon_name):
        cluster_name = cluster_config["cluster"]["cluster_name"]
        region = cluster_config["cluster"].get("region", "us-west-2")
        result = run_aws(
            [
                "eks",
                "describe-addon",
                "--cluster-name",
                cluster_name,
                "--addon-name",
                addon_name,
                "--region",
                region,
            ],
            timeout=120,
        )
        status = result["addon"]["status"]
        assert status not in _ADDON_FAILURE_STATUSES, f"Addon {addon_name} is in terminal failure state: {status}"

        if status == "ACTIVE":
            return

        # Status is DEGRADED or UPDATING — verify actual pod health for
        # DaemonSet-backed addons (the most common case for transient DEGRADED).
        ds_info = _DAEMONSET_ADDONS.get(addon_name)
        if ds_info is None:
            # Non-DaemonSet addon (e.g. coredns) — can't do pod-level check,
            # so accept non-failure status.
            return

        ns, label_key, label_value = ds_info
        pods_result = run_kubectl(["get", "pods", "-l", f"{label_key}={label_value}"], namespace=ns)
        pods = pods_result.get("items", [])
        assert len(pods) > 0, f"Addon {addon_name}: no pods found with label {label_key}={label_value} in {ns}"

        nodes_result = run_kubectl(["get", "nodes"])
        unstable_nodes = get_unstable_node_names(nodes_result)

        # Bucket non-Running pods into "on stable host" (real failure) vs "on
        # unstable/missing host" (Karpenter-roll race). Counting both for the
        # diagnostic message even though only the first triggers the assertion.
        not_running: list[str] = []
        excluded: list[str] = []
        for p in pods:
            if p["status"].get("phase") == "Running":
                continue
            if pod_is_on_unstable_node(p, nodes_result):
                excluded.append(p["metadata"]["name"])
            else:
                not_running.append(p["metadata"]["name"])

        assert not not_running, (
            f"Addon {addon_name} status is {status} and pods are unhealthy on stable nodes: "
            f"{not_running} ({len(unstable_nodes)} unstable nodes, "
            f"{len(excluded)} pods on unstable/missing hosts excluded)"
        )


# ============================================================================
# IPv6 Cluster Networking
# ============================================================================


def _ip_family(cluster_config) -> str:
    """Resolve ip_family the way cluster-config.py does.

    ip_family lives under base: per cluster, with a flat fallback under
    defaults: — reading only base.ip_family can never see the flat default and
    silently falls back to "ipv6".
    """
    cluster = cluster_config["cluster"]
    defaults = cluster_config["defaults"]
    return (cluster.get("base") or {}).get("ip_family", defaults.get("ip_family", "ipv6"))


class TestEKSIPv6Config:
    """Verify the cluster is provisioned in IPv6-only mode.

    EKS ipFamily is immutable post-creation, so this is the safety net that
    catches a regression from a destroy/recreate that lands the cluster back
    in dual-stack/IPv4 mode. Service CIDR is auto-assigned by EKS from the
    RFC 4193 locally-assigned ULA range (fd00::/8); the /48 ID is random per
    cluster, so only the ULA-range invariant is asserted.

    These invariants only hold for ipv6 clusters; ipv4 clusters skip them.
    """

    @pytest.fixture(autouse=True)
    def _skip_if_not_ipv6(self, cluster_config):
        if _ip_family(cluster_config) != "ipv6":
            pytest.skip("cluster is not IPv6-only")

    def test_ip_family_is_ipv6(self, eks_cluster_info, cluster_config):
        cluster_name = cluster_config["cluster"]["cluster_name"]
        net_cfg = eks_cluster_info["cluster"].get("kubernetesNetworkConfig", {})
        ip_family = net_cfg.get("ipFamily")
        assert ip_family == "ipv6", f"EKS cluster {cluster_name} ipFamily is {ip_family!r}, expected 'ipv6'"

    def test_service_cidr_is_ula_ipv6(self, eks_cluster_info, cluster_config):
        cluster_name = cluster_config["cluster"]["cluster_name"]
        net_cfg = eks_cluster_info["cluster"].get("kubernetesNetworkConfig", {})
        service_cidr = net_cfg.get("serviceIpv6Cidr", "")
        try:
            network = ipaddress.IPv6Network(service_cidr)
        except ValueError as exc:
            pytest.fail(
                f"EKS cluster {cluster_name} serviceIpv6Cidr={service_cidr!r} is not a valid IPv6 network: {exc}"
            )
        assert network.subnet_of(_AWS_IPV6_ULA_RANGE), (
            f"EKS cluster {cluster_name} serviceIpv6Cidr is {service_cidr!r}, "
            f"expected a subnet of {_AWS_IPV6_ULA_RANGE} (RFC 4193 locally-assigned ULA)."
        )

    def test_kube_dns_clusterip_is_ipv6(self):
        svc = run_kubectl(["get", "service", "kube-dns"], namespace="kube-system")
        cluster_ip = svc.get("spec", {}).get("clusterIP", "")
        try:
            address = ipaddress.IPv6Address(cluster_ip)
        except ValueError as exc:
            pytest.fail(f"kube-dns ClusterIP {cluster_ip!r} is not a valid IPv6 address: {exc}")
        assert address in _AWS_IPV6_ULA_RANGE, (
            f"kube-dns ClusterIP is {cluster_ip!r}, expected an address inside {_AWS_IPV6_ULA_RANGE}. "
            f"This is the canonical signal that the cluster's Service CIDR is IPv6."
        )

    def test_aws_node_init_container_has_enable_ipv6(self):
        # Per AWS docs, ENABLE_IPv6 must be set on BOTH the main aws-node
        # container and the aws-vpc-cni-init init container — the init
        # container sets kernel sysctls and needs the same flag. This test
        # reads the live aws-node DaemonSet pod spec (vs the addon
        # configuration_values) so a regression at the addon-rollout layer
        # is caught.
        ds = run_kubectl(["get", "daemonset", "aws-node"], namespace="kube-system")
        init_containers = ds.get("spec", {}).get("template", {}).get("spec", {}).get("initContainers", [])
        init_names = [c.get("name") for c in init_containers]
        cni_init = next((c for c in init_containers if c.get("name") == "aws-vpc-cni-init"), None)
        assert cni_init is not None, (
            f"aws-node DaemonSet is missing the aws-vpc-cni-init init container. Init containers found: {init_names}"
        )
        env_pairs = {e.get("name"): e.get("value") for e in cni_init.get("env", [])}
        assert env_pairs.get("ENABLE_IPv6") == "true", (
            f"aws-vpc-cni-init init container env ENABLE_IPv6={env_pairs.get('ENABLE_IPv6')!r}, expected 'true'. "
            f"Full env: {env_pairs}"
        )

    def test_aws_node_main_container_has_v4_egress(self):
        # ENABLE_V4_EGRESS default is true since aws-vpc-cni v1.15.1, but
        # the addon configuration_values pins it explicitly. Verify the live
        # DaemonSet reflects that — IPv4 egress is what lets pods reach
        # IPv4-only services (github.com, ghcr.io, nvcr.io, public.ecr.aws).
        ds = run_kubectl(["get", "daemonset", "aws-node"], namespace="kube-system")
        containers = ds.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
        aws_node = next((c for c in containers if c.get("name") == "aws-node"), None)
        assert aws_node is not None, (
            f"aws-node DaemonSet missing main aws-node container. Containers: {[c.get('name') for c in containers]}"
        )
        env_pairs = {e.get("name"): e.get("value") for e in aws_node.get("env", [])}
        assert env_pairs.get("ENABLE_V4_EGRESS") == "true", (
            f"aws-node main container env ENABLE_V4_EGRESS={env_pairs.get('ENABLE_V4_EGRESS')!r}, expected 'true'."
        )


# ============================================================================
# VPC CNI NetworkPolicy enforcement
# ============================================================================


_NODE_AGENT_CONTAINER = "aws-eks-nodeagent"
_BASE_NODE_ROLE = "base-infrastructure"


def _node_agent(pod_spec: dict) -> dict | None:
    return next((c for c in pod_spec.get("containers", []) if c.get("name") == _NODE_AGENT_CONTAINER), None)


def _node_agent_ready(pod: dict) -> bool:
    statuses = pod.get("status", {}).get("containerStatuses", [])
    return any(c.get("name") == _NODE_AGENT_CONTAINER and c.get("ready") for c in statuses)


class TestVPCCNINetworkPolicy:
    """The VPC CNI node agent enforces NetworkPolicies exactly when vpc_cni.enable_network_policy says so.

    Checked both ways: with the switch on the cluster enforces, with it off it
    does not and no PolicyEndpoint is left behind. The addon is updated with
    resolve_conflicts_on_update = "PRESERVE", so a value set on the cluster can
    survive an addon update; these checks catch that drift. Each node agent is
    checked, not only the template, and Harbor's base nodes must be among them.
    """

    @pytest.fixture(scope="class")
    def expected(self, resolve_config) -> str:
        value = resolve_config("vpc_cni.enable_network_policy", False)
        assert isinstance(value, bool), f"vpc_cni.enable_network_policy must be a YAML boolean, got {value!r}"
        return str(value).lower()

    @pytest.fixture(scope="class")
    def expected_args(self, expected, cluster_config) -> set[str]:
        # IPv6 clusters run aws-node with --enable-ipv6=true; IPv4 clusters with
        # --enable-ipv6=false. Hardcoding "true" fails the IPv4 Windows cluster.
        enable_ipv6 = "true" if _ip_family(cluster_config) == "ipv6" else "false"
        return {f"--enable-network-policy={expected}", f"--enable-ipv6={enable_ipv6}"}

    def test_daemonset_node_agent_args(self, all_daemonsets, expected_args):
        ds_list = filter_daemonsets(all_daemonsets, namespace="kube-system", name="aws-node")
        assert ds_list, "aws-node DaemonSet not found in kube-system"
        agent = _node_agent(ds_list[0]["spec"]["template"]["spec"])
        assert agent is not None, f"aws-node DaemonSet has no {_NODE_AGENT_CONTAINER} container"
        missing = expected_args - set(agent.get("args", []))
        assert not missing, f"{_NODE_AGENT_CONTAINER} args {agent.get('args')} lack {sorted(missing)}"

    def test_configmap_matches_switch(self, expected):
        cm = run_kubectl(["get", "configmap", "amazon-vpc-cni"], namespace="kube-system")
        actual = cm.get("data", {}).get("enable-network-policy-controller")
        assert actual == expected, (
            f"ConfigMap kube-system/amazon-vpc-cni enable-network-policy-controller={actual!r}, "
            f"expected {expected!r} from clusters.yaml vpc_cni.enable_network_policy"
        )

    def test_every_node_agent_matches_switch(self, expected_args):
        """Every Linux node in service, base nodes included, runs a ready node agent with the expected args.

        Only nodes being deleted, cordoned, NotReady or disrupted are skipped: a
        young Ready node already carries traffic, so its agent is checked too.
        Windows nodes are excluded — aws-node runs on Linux nodes only.
        """

        def check() -> None:
            nodes = run_kubectl(["get", "nodes"])
            pods = run_kubectl(["get", "pods", "-l", "k8s-app=aws-node"], namespace="kube-system")
            skipped = get_unstable_node_names(nodes, min_node_age=0)
            in_service = [
                n
                for n in nodes.get("items", [])
                if n["metadata"]["name"] not in skipped
                and n["metadata"].get("labels", {}).get("kubernetes.io/os") != "windows"
            ]
            base = [n for n in in_service if n["metadata"].get("labels", {}).get("role") == _BASE_NODE_ROLE]
            assert base, f"No in-service role={_BASE_NODE_ROLE} node found ({len(skipped)} nodes skipped)"
            pods_by_node: dict[str, list[dict]] = {}
            for pod in pods.get("items", []):
                if not pod["metadata"].get("deletionTimestamp"):
                    pods_by_node.setdefault(pod.get("spec", {}).get("nodeName", ""), []).append(pod)
            problems = []
            for node_name in sorted(n["metadata"]["name"] for n in in_service):
                node_pods = pods_by_node.get(node_name, [])
                if not node_pods:
                    problems.append(f"{node_name}: no aws-node pod")
                for pod in node_pods:
                    agent = _node_agent(pod.get("spec", {}))
                    missing = expected_args - set(agent.get("args", []) if agent else [])
                    if missing:
                        problems.append(
                            f"{pod['metadata']['name']}: {_NODE_AGENT_CONTAINER} args lack {sorted(missing)}"
                        )
                    elif not _node_agent_ready(pod):
                        problems.append(f"{pod['metadata']['name']}: {_NODE_AGENT_CONTAINER} not ready")
            assert not problems, f"aws-node pods out of line with the switch ({len(problems)}): {problems[:20]}"

        retry_with_backoff(check)

    def test_no_policy_endpoints_when_off(self, expected):
        """With enforcement off, a PolicyEndpoint left in any namespace means an incomplete disable."""
        if expected == "true":
            pytest.skip("vpc_cni.enable_network_policy is on; the Harbor smoke tests check its PolicyEndpoints")
        result = run_kubectl(["get", "policyendpoints.networking.k8s.aws", "-A"])
        left = [f"{i['metadata']['namespace']}/{i['metadata']['name']}" for i in result.get("items", [])]
        assert not left, f"PolicyEndpoints remain with NetworkPolicy enforcement off: {left}"


# ============================================================================
# VPC Subnets
# ============================================================================


class TestVPCSubnets:
    """Verify the private subnets match clusters.yaml and EKS stays on the first three AZs.

    base.availability_zones (optional) pins zone IDs, and each one's CIDRs follow
    from its position; without it the VPC uses the first three AZs the region lists. The EKS cluster and base
    node group use at most the first three private subnets, because EKS can't
    move either to new AZs. Later subnets carry Karpenter nodes only.
    """

    @pytest.fixture(scope="class")
    def private_subnets(self, eks_cluster_info, cluster_config):
        region = cluster_config["cluster"].get("region", "us-west-2")
        vpc_id = eks_cluster_info["cluster"]["resourcesVpcConfig"]["vpcId"]
        result = run_aws(
            [
                "ec2",
                "describe-subnets",
                "--region",
                region,
                "--filters",
                f"Name=vpc-id,Values={vpc_id}",
                "Name=tag:Name,Values=*-private-*",
            ]
        )
        subnets = result.get("Subnets", [])
        assert subnets, f"No private subnets found in {vpc_id}"
        return subnets

    def test_private_subnets_match_clusters_yaml(
        self, private_subnets, eks_cluster_info, cluster_config, resolve_config
    ):
        configured = resolve_config("base.availability_zones")
        actual = sorted((s["AvailabilityZoneId"], s["CidrBlock"]) for s in private_subnets)
        if configured:
            region = cluster_config["cluster"].get("region", "us-west-2")
            vpc_id = eks_cluster_info["cluster"]["resourcesVpcConfig"]["vpcId"]
            vpcs = run_aws(["ec2", "describe-vpcs", "--region", region, "--vpc-ids", vpc_id])
            vpc = ipaddress.ip_network(vpcs["Vpcs"][0]["CidrBlock"])
            # Same layout as modules/eks/terraform/main.tf: /18s at positions 0-2, then /20s.
            quarters, sixteenths = list(vpc.subnets(prefixlen_diff=2)), list(vpc.subnets(prefixlen_diff=4))
            expected = sorted(
                (zone_id, str(quarters[i] if i < 3 else sixteenths[10 + i])) for i, zone_id in enumerate(configured)
            )
            assert actual == expected, (
                f"Private subnets (zone ID, CIDR) {actual} do not match base.availability_zones {expected}. "
                f"Has the clusters.yaml change been applied?"
            )
        else:
            zone_ids = [zone_id for zone_id, _ in actual]
            assert 2 <= len(zone_ids) <= 3, f"Expected 2-3 private subnets by default, found {actual}"
            assert len(set(zone_ids)) == len(zone_ids), f"Two private subnets share an AZ: {actual}"

    def test_cluster_uses_first_three_azs(self, eks_cluster_info, private_subnets, resolve_config):
        zone_by_subnet = {s["SubnetId"]: s["AvailabilityZoneId"] for s in private_subnets}
        cluster_subnets = eks_cluster_info["cluster"]["resourcesVpcConfig"]["subnetIds"]
        unknown = [s for s in cluster_subnets if s not in zone_by_subnet]
        assert not unknown, f"EKS cluster subnets {unknown} are not private subnets of the cluster VPC"

        configured = resolve_config("base.availability_zones")
        # Without base.availability_zones every private subnet is a cluster subnet.
        expected_ids = configured[:3] if configured else zone_by_subnet.values()
        expected = sorted(expected_ids)
        actual = sorted(zone_by_subnet[s] for s in cluster_subnets)
        assert actual == expected, (
            f"EKS cluster subnets are in AZs {actual}, expected {expected}. The cluster must stay on "
            f"the first three AZs; base.availability_zones entries past the third are for Karpenter only."
        )

    def test_base_node_group_within_cluster_subnets(self, eks_cluster_info, cluster_config):
        cluster_name = cluster_config["cluster"]["cluster_name"]
        region = cluster_config["cluster"].get("region", "us-west-2")
        result = run_aws(
            [
                "eks",
                "describe-nodegroup",
                "--cluster-name",
                cluster_name,
                "--nodegroup-name",
                f"{cluster_name}-base-nodes",
                "--region",
                region,
            ]
        )
        node_group_subnets = set(result["nodegroup"]["subnets"])
        cluster_subnets = set(eks_cluster_info["cluster"]["resourcesVpcConfig"]["subnetIds"])
        extra = sorted(node_group_subnets - cluster_subnets)
        assert not extra, f"Base node group uses subnets {extra} that are not EKS cluster subnets"


# ============================================================================
# VPC Endpoints
# ============================================================================


class TestS3GatewayEndpoint:
    """Verify the S3 gateway endpoint keeps in-region S3 off the NAT gateways.

    See docs/s3-gateway-endpoint.md.
    """

    @pytest.fixture(scope="class")
    def s3_endpoint(self, eks_cluster_info, cluster_config):
        region = cluster_config["cluster"].get("region", "us-west-2")
        vpc_id = eks_cluster_info["cluster"]["resourcesVpcConfig"]["vpcId"]
        result = run_aws(
            [
                "ec2",
                "describe-vpc-endpoints",
                "--region",
                region,
                "--filters",
                f"Name=vpc-id,Values={vpc_id}",
                f"Name=service-name,Values=com.amazonaws.{region}.s3",
            ]
        )
        endpoints = result.get("VpcEndpoints", [])
        assert endpoints, (
            f"No S3 VPC endpoint in {vpc_id} ({region}). Every in-region S3 byte — Harbor layer "
            f"pulls, hf-cache reads — is billed as NAT gateway data processing at $0.045/GB."
        )
        return endpoints[0]

    def test_endpoint_is_gateway_type(self, s3_endpoint):
        # An Interface endpoint resolves the same way but bills per hour and
        # per GB, so it would leave most of the saving on the table.
        endpoint_type = s3_endpoint.get("VpcEndpointType")
        assert endpoint_type == "Gateway", f"S3 VPC endpoint type is {endpoint_type!r}, expected 'Gateway'"

    def test_endpoint_is_available(self, s3_endpoint):
        state = s3_endpoint.get("State")
        assert state == "available", f"S3 VPC endpoint {s3_endpoint.get('VpcEndpointId')} state is {state!r}"

    def test_endpoint_covers_every_private_route_table(self, s3_endpoint, eks_cluster_info, cluster_config):
        # A route table the endpoint misses has no symptom other than the bill.
        region = cluster_config["cluster"].get("region", "us-west-2")
        vpc_id = eks_cluster_info["cluster"]["resourcesVpcConfig"]["vpcId"]
        result = run_aws(
            [
                "ec2",
                "describe-route-tables",
                "--region",
                region,
                "--filters",
                f"Name=vpc-id,Values={vpc_id}",
                "Name=tag:Name,Values=*-private-*",
            ]
        )
        private_rtb_ids = {rtb["RouteTableId"] for rtb in result.get("RouteTables", [])}
        assert private_rtb_ids, f"No private route tables found in {vpc_id}"

        associated = set(s3_endpoint.get("RouteTableIds", []))
        missing = private_rtb_ids - associated
        assert not missing, (
            f"S3 gateway endpoint {s3_endpoint.get('VpcEndpointId')} is not associated with private "
            f"route table(s) {sorted(missing)}; nodes in those subnets still reach S3 over the NAT gateway."
        )

        # The association above is the endpoint's view. Assert the route itself
        # exists, because that is what actually diverts the traffic and it can
        # be removed out from under the association — a Terraform provider that
        # stops skipping vpce- routes when diffing aws_route_table.private would
        # prune it, leaving the association intact and the bill unchanged.
        endpoint_id = s3_endpoint.get("VpcEndpointId")
        for rtb in result.get("RouteTables", []):
            vpce_routes = [
                r
                for r in rtb.get("Routes", [])
                if r.get("DestinationPrefixListId") and r.get("GatewayId") == endpoint_id
            ]
            assert vpce_routes, (
                f"Route table {rtb['RouteTableId']} has no prefix-list route to {endpoint_id}. "
                f"Routes present: {rtb.get('Routes')}"
            )
            assert vpce_routes[0].get("State") == "active", (
                f"S3 prefix-list route in {rtb['RouteTableId']} is {vpce_routes[0].get('State')!r}, not active"
            )


# ============================================================================
# ECR Images
# ============================================================================


class TestECRImages:
    """Verify ECR repositories exist for all bootstrap images."""

    def test_ecr_repos_exist(self, cluster_config, upstream_dir):
        region = cluster_config["cluster"].get("region", "us-west-2")
        images_path = upstream_dir / "modules" / "eks" / "images.yaml"
        assert images_path.exists(), f"images.yaml not found at {images_path}"

        with open(images_path) as f:
            images_data = yaml.safe_load(f)

        expected_repos = [img["repository"] for img in images_data.get("images", [])]
        assert len(expected_repos) > 0, "No images defined in images.yaml"

        result = run_aws(["ecr", "describe-repositories", "--region", region])
        ecr_repo_names = [r["repositoryName"] for r in result.get("repositories", [])]

        missing = [repo for repo in expected_repos if repo not in ecr_repo_names]
        assert not missing, f"ECR repositories missing for bootstrap images: {missing}"


# ============================================================================
# CoreDNS Topology Pinning
# ============================================================================


class TestCoreDNSTopology:
    """Verify CoreDNS replicaCount, base-node pinning, topology spread, autoscaling, and PDB.

    Pinned via aws_eks_addon.coredns configuration_values in
    modules/eks/terraform/modules/eks/main.tf. Replica count is per-cluster
    via clusters.yaml (coredns.replicas — default 6, staging 2).
    """

    def test_replica_count_matches_clusters_yaml(self, resolve_config):
        expected = resolve_config("coredns.replicas", 6)
        deploy = run_kubectl(["get", "deployment", "coredns"], namespace="kube-system")
        actual = deploy.get("spec", {}).get("replicas")
        assert actual == expected, (
            f"CoreDNS Deployment.spec.replicas={actual} does not match clusters.yaml expected={expected}"
        )

    def test_zone_topology_spread_is_hard(self, resolve_config):
        deploy = run_kubectl(["get", "deployment", "coredns"], namespace="kube-system")
        constraints = deploy.get("spec", {}).get("template", {}).get("spec", {}).get("topologySpreadConstraints", [])
        zone_rules = [
            c
            for c in constraints
            if c.get("topologyKey") == "topology.kubernetes.io/zone" and c.get("whenUnsatisfiable") == "DoNotSchedule"
        ]
        assert zone_rules, (
            f"CoreDNS Deployment missing hard zone spread (topology.kubernetes.io/zone, DoNotSchedule). "
            f"Found constraints: {constraints}"
        )
        # maxSkew=2 tolerates AWS subnet placement drift (e.g. 4-2-0 across AZs after
        # AMI rolls) while still preventing catastrophic 6-0-0 single-AZ pinning.
        for rule in zone_rules:
            assert rule.get("maxSkew") == 2, (
                f"CoreDNS zone spread maxSkew={rule.get('maxSkew')}, expected 2. Constraint: {rule}"
            )
            assert rule.get("labelSelector", {}).get("matchLabels", {}).get("k8s-app") == "kube-dns", (
                f"CoreDNS zone spread labelSelector mismatch. Constraint: {rule}"
            )

    def test_pinned_to_base_nodes(self):
        """A hard nodeSelector keeps zones with only Karpenter nodes out of the zone spread."""
        deploy = run_kubectl(["get", "deployment", "coredns"], namespace="kube-system")
        selector = deploy.get("spec", {}).get("template", {}).get("spec", {}).get("nodeSelector", {})
        assert selector.get("role") == "base-infrastructure", (
            f"CoreDNS Deployment nodeSelector is {selector}, expected role=base-infrastructure"
        )

    def test_hostname_topology_spread_is_soft(self, resolve_config):
        """Soft hostname spread (ScheduleAnyway) keeps replicas off the same node when possible."""
        deploy = run_kubectl(["get", "deployment", "coredns"], namespace="kube-system")
        constraints = deploy.get("spec", {}).get("template", {}).get("spec", {}).get("topologySpreadConstraints", [])
        host_rules = [
            c
            for c in constraints
            if c.get("topologyKey") == "kubernetes.io/hostname" and c.get("whenUnsatisfiable") == "ScheduleAnyway"
        ]
        assert host_rules, (
            f"CoreDNS Deployment missing soft hostname spread (kubernetes.io/hostname, ScheduleAnyway). "
            f"Found constraints: {constraints}"
        )
        for rule in host_rules:
            assert rule.get("maxSkew") == 1, (
                f"CoreDNS hostname spread maxSkew={rule.get('maxSkew')}, expected 1. Constraint: {rule}"
            )
            assert rule.get("labelSelector", {}).get("matchLabels", {}).get("k8s-app") == "kube-dns", (
                f"CoreDNS hostname spread labelSelector mismatch. Constraint: {rule}"
            )

    def test_no_cluster_proportional_autoscaler(self, cluster_config):
        """Addon-managed autoscaling must be off — no CPA Deployment should exist for coredns.

        EKS CoreDNS uses the cluster-proportional-autoscaler (CPA), which runs as a
        Deployment named 'coredns-autoscaler' (newer addon versions) or 'eks-coredns-autoscaler'
        (older spelling). It is NOT a HorizontalPodAutoscaler. With autoScaling.enabled=false
        in the addon configuration_values, neither Deployment should be present.
        """
        cluster_name = cluster_config["cluster"]["cluster_name"]
        for cpa_name in ("coredns-autoscaler", "eks-coredns-autoscaler"):
            try:
                deploy = run_kubectl(["get", "deployment", cpa_name], namespace="kube-system")
            except subprocess.CalledProcessError:
                # 'NotFound' surfaces as kubectl exit 1 — that's the desired state.
                continue
            # If we got JSON back, the CPA Deployment exists — that's a regression.
            pytest.fail(
                f"Unexpected cluster-proportional-autoscaler Deployment '{cpa_name}' in kube-system "
                f"on {cluster_name} (autoScaling.enabled=false should prevent this): {deploy}"
            )

    def test_pdb_max_unavailable_is_one(self):
        pdbs = run_kubectl(["get", "poddisruptionbudgets"], namespace="kube-system")
        items = pdbs.get("items", [])
        coredns_pdbs = [
            p
            for p in items
            if p.get("spec", {}).get("selector", {}).get("matchLabels", {}).get("k8s-app") == "kube-dns"
        ]
        assert coredns_pdbs, f"No PodDisruptionBudget found targeting CoreDNS (k8s-app=kube-dns). Items: {items}"
        # EKS addon picks one PDB resource name (typically 'coredns'); assert all
        # found PDBs have maxUnavailable=1 (defensive against multiple stale PDBs).
        for pdb in coredns_pdbs:
            spec = pdb.get("spec", {})
            max_unavail = spec.get("maxUnavailable")
            assert max_unavail == 1, (
                f"CoreDNS PDB {pdb['metadata']['name']} has maxUnavailable={max_unavail}, expected 1"
            )
