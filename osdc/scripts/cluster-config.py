#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = ["pyyaml>=6.0"]
# ///
"""Read clusters.yaml and output values for shell consumption.

Usage:
    # Get a single field
    cluster-config.py meta-staging-aws-ue1 region              -> us-east-1
    cluster-config.py meta-staging-aws-ue1 cluster_name        -> meta-staging-aws-ue1
    cluster-config.py meta-staging-aws-ue1 base.vpc_cidr       -> 10.20.0.0/16

    # Get all base terraform vars as -var flags
    cluster-config.py meta-staging-aws-ue1 tfvars
        -> -var="cluster_name=meta-staging-aws-ue1" -var="aws_region=us-east-1" ...

    # Check if a module is enabled
    cluster-config.py meta-staging-aws-ue1 has-module arc      -> exits 0 (true) or 1 (false)

    # List all cluster IDs
    cluster-config.py --list
"""

import os
import re
import sys
from pathlib import Path

import yaml

CONFIG_PATH = Path(os.environ.get("CLUSTERS_YAML", Path(__file__).resolve().parent.parent / "clusters.yaml"))

# Karpenter EC2NodeClass amiFamily values that name a Windows OS family. A
# cluster's windows.ami_family must be one of these: it is passed verbatim to
# the EC2NodeClass. Only Windows2022 is currently supported — the baked AMI,
# the directx device plugin build selector, and the servercore image digest
# are all pinned to Server 2022 (build 10.0.20348). Add another family only
# when all three have been tested against it.
WINDOWS_AMI_FAMILIES = ("Windows2022",)

# IAM role name charset. It also keeps a role name from splitting into two at
# the comma join below, or from breaking out of the -var="..." flag the
# deploy scripts eval.
IAM_ROLE_NAME_RE = re.compile(r"[A-Za-z0-9_+=.@-]{1,64}")

NAT_GATEWAY_MODES = ("zonal", "regional")
# AWS caps a regional NAT gateway at 32 Elastic IPs per availability zone.
NAT_EIPS_PER_AZ_MAX = 32


def load_config():
    with open(CONFIG_PATH) as f:
        return yaml.safe_load(f)


def validate_windows(cluster_id, cluster_cfg, defaults=None):
    """Fail fast if an enabled Windows config is misconfigured."""
    windows = cluster_cfg.get("windows") or {}
    if not windows.get("enabled"):
        return
    # Windows nodes need IPv4 EKS networking. Resolve ip_family the same way
    # cluster-config.py does: nested under base: per cluster with a flat
    # fallback under the top-level defaults:.
    defaults = defaults or {}
    base = cluster_cfg.get("base") or {}
    ip_family = base.get("ip_family", defaults.get("ip_family", "ipv6"))
    if ip_family != "ipv4":
        print(
            f"Error: {cluster_id}: windows.enabled is true but base.ip_family is not 'ipv4' (got {ip_family!r})",
            file=sys.stderr,
        )
        sys.exit(1)
    family = windows.get("ami_family")
    if family not in WINDOWS_AMI_FAMILIES:
        print(
            f"Error: {cluster_id}: windows.ami_family must be one of {', '.join(WINDOWS_AMI_FAMILIES)}, got {family!r}",
            file=sys.stderr,
        )
        sys.exit(1)


def fail(cluster_id, message):
    print(f"Error: {cluster_id}: {message}", file=sys.stderr)
    sys.exit(1)


def base_config(cluster_cfg, defaults):
    """The cluster's base: settings over the flat top-level defaults:, as tofu receives them."""
    return {**defaults, **(cluster_cfg.get("base") or {})}


def validate_nat_config(cluster_id, base):
    """Fail fast on an invalid NAT gateway setup; return the resolved NAT settings.

    nat_gateway_retain_previous keeps the other mode's NAT gateways during a
    cutover, so only then may both modes' EIP knobs be set. single_nat_gateway
    shapes zonal NATs alone and cannot be combined with any regional NAT.
    """
    mode = base.get("nat_gateway_mode", "zonal")
    if mode not in NAT_GATEWAY_MODES:
        fail(cluster_id, f"base.nat_gateway_mode must be one of {', '.join(NAT_GATEWAY_MODES)}, got {mode!r}")
    retain_previous = base.get("nat_gateway_retain_previous", False)
    if not isinstance(retain_previous, bool):
        fail(cluster_id, f"base.nat_gateway_retain_previous must be true or false, got {retain_previous!r}")
    eips_per_az = base.get("nat_eips_per_az")
    if eips_per_az is not None and (
        isinstance(eips_per_az, bool) or not isinstance(eips_per_az, int) or not 1 <= eips_per_az <= NAT_EIPS_PER_AZ_MAX
    ):
        fail(
            cluster_id, f"base.nat_eips_per_az must be an integer from 1 to {NAT_EIPS_PER_AZ_MAX}, got {eips_per_az!r}"
        )
    if base.get("single_nat_gateway", False) is True and (mode == "regional" or retain_previous):
        fail(
            cluster_id,
            "base.single_nat_gateway cannot be true with nat_gateway_mode: regional or nat_gateway_retain_previous",
        )
    if not retain_previous:
        if mode == "regional" and base.get("nat_secondary_eip_count") is not None:
            fail(cluster_id, "base.nat_secondary_eip_count only applies to zonal NAT gateways")
        if mode == "zonal" and eips_per_az is not None:
            fail(cluster_id, "base.nat_eips_per_az only applies to a regional NAT gateway")
    return {"mode": mode, "retain_previous": retain_previous, "eips_per_az": eips_per_az}


def validate_viewer_roles(cluster_id, viewer_roles, admin_roles):
    """Exit 1 unless access_config.cluster_viewer_role_names is a list of IAM role
    names that none of the cluster's admin roles repeat: EKS allows one access
    entry per principal, so a role in both lists would fail the apply."""
    if not isinstance(viewer_roles, list):
        fail(cluster_id, f"access_config.cluster_viewer_role_names must be a list, got {viewer_roles!r}")
    for role in viewer_roles:
        if not isinstance(role, str) or not IAM_ROLE_NAME_RE.fullmatch(role):
            fail(cluster_id, f"access_config.cluster_viewer_role_names has an invalid IAM role name {role!r}")
    overlap = sorted(set(viewer_roles) & set(admin_roles))
    if overlap:
        fail(cluster_id, f"{', '.join(overlap)} in both cluster_admin_role_names and cluster_viewer_role_names")


def resolve(cluster_cfg, defaults, dotpath):
    """Resolve a dot-separated path like 'base.vpc_cidr' against cluster config with defaults."""
    parts = dotpath.split(".")
    val = cluster_cfg
    dval = defaults
    for part in parts:
        val = val.get(part) if isinstance(val, dict) else None
        dval = dval.get(part) if isinstance(dval, dict) else None
    if val is not None:
        return val
    return dval


def tfvars(cluster_id, cluster_cfg, defaults):
    """Produce -var flags for tofu from cluster config."""
    base = base_config(cluster_cfg, defaults)
    nat = validate_nat_config(cluster_id, base)
    # Resolve nested config (e.g. coredns.replicas) using the same lookup
    # rules as resolve(): cluster value wins; otherwise defaults.
    coredns_replicas = resolve(cluster_cfg, defaults, "coredns.replicas")
    if coredns_replicas is None:
        coredns_replicas = 6
    # A quoted "false" is a non-empty string, which a truthiness check anywhere
    # downstream would read as true: only a YAML boolean is accepted.
    network_policy = resolve(cluster_cfg, defaults, "vpc_cni.enable_network_policy")
    if network_policy is None:
        network_policy = False
    if not isinstance(network_policy, bool):
        print(
            f"Error: {cluster_id}: vpc_cni.enable_network_policy must be true or false, got {network_policy!r}",
            file=sys.stderr,
        )
        sys.exit(1)
    pairs = {
        "cluster_name": cluster_cfg["cluster_name"],
        "aws_region": cluster_cfg["region"],
        "vpc_cidr": base.get("vpc_cidr", "10.0.0.0/16"),
        "single_nat_gateway": str(base.get("single_nat_gateway", False)).lower(),
        "base_node_count": base.get("base_node_count", 3),
        "base_node_instance_type": base.get("base_node_instance_type", "m5.xlarge"),
        "base_node_max_unavailable_percentage": base.get("base_node_max_unavailable_percentage", 33),
        "base_node_ami_version": base.get("base_node_ami_version", defaults.get("base_node_ami_version", "v*")),
        "eks_version": base.get("eks_version", defaults.get("eks_version", "1.35")),
        "ip_family": base.get("ip_family", defaults.get("ip_family", "ipv6")),
        "coredns_replicas": coredns_replicas,
        "vpc_cni_enable_network_policy": str(network_policy).lower(),
        "nat_gateway_mode": nat["mode"],
    }
    if nat["eips_per_az"] is not None:
        pairs["nat_eips_per_az"] = nat["eips_per_az"]
    if nat["retain_previous"]:
        pairs["nat_gateway_retain_previous"] = "true"
    # Optional fields — only emit if explicitly set
    access_config = cluster_cfg.get("access_config") or base.get("access_config") or {}
    if "authentication_mode" in access_config:
        pairs["authentication_mode"] = access_config["authentication_mode"]
    cluster_admin_roles = access_config.get("cluster_admin_role_names", [])
    if cluster_admin_roles:
        pairs["cluster_admin_role_names"] = ",".join(cluster_admin_roles)
    cluster_viewer_roles = access_config.get("cluster_viewer_role_names")
    if cluster_viewer_roles is not None:
        validate_viewer_roles(cluster_id, cluster_viewer_roles, cluster_admin_roles or [])
        if cluster_viewer_roles:
            pairs["cluster_viewer_role_names"] = ",".join(cluster_viewer_roles)
    # Cost knobs for small clusters. Emitted only when the cluster (or defaults)
    # sets them, so existing clusters keep the terraform defaults (prod shape).
    for key in ("nat_secondary_eip_count", "base_node_subnet_count"):
        if base.get(key) is not None:
            pairs[key] = base[key]
    if "cluster_log_types" in base:
        # An empty list is meaningful: it disables control-plane logging.
        pairs["cluster_log_types"] = ",".join(base.get("cluster_log_types") or [])
    # Ordered zone IDs; tofu validates them and derives subnet CIDRs from position.
    # Without the key, tofu uses the first three AZs the region lists. An empty or
    # null value is an error, not a silent fallback to that default.
    if "availability_zones" in base:
        if not base["availability_zones"]:
            print(f"Error: {cluster_id}: base.availability_zones is empty; remove the key instead", file=sys.stderr)
            sys.exit(1)
        pairs["availability_zone_ids"] = ",".join(base["availability_zones"])
    # Windows support — only the node-role gate goes to tofu. The AMI id/family
    # are read directly from clusters.yaml by nodepools-windows/deploy.sh
    # (Karpenter NodeClass amiSelector + amiFamily), not emitted as -var.
    windows = cluster_cfg.get("windows") or {}
    if windows.get("enabled"):
        validate_windows(cluster_id, cluster_cfg, defaults)
        pairs["enable_windows_support"] = "true"
    flags = [f'-var="{k}={v}"' for k, v in pairs.items()]
    print(" ".join(flags))


def main():
    cfg = load_config()
    defaults = cfg.get("defaults", {})
    clusters = cfg.get("clusters", {})

    if len(sys.argv) < 2:
        print(f"Usage: {sys.argv[0]} <cluster-id> <field|tfvars|has-module> [value]", file=sys.stderr)
        sys.exit(1)

    if sys.argv[1] == "--list":
        for cid in clusters:
            print(cid)
        return

    cluster_id = sys.argv[1]
    if cluster_id not in clusters:
        print(f"Error: unknown cluster '{cluster_id}'. Known: {', '.join(clusters.keys())}", file=sys.stderr)
        sys.exit(1)

    cluster_cfg = clusters[cluster_id]
    cmd = sys.argv[2] if len(sys.argv) > 2 else "cluster_name"

    if cmd == "tfvars":
        tfvars(cluster_id, cluster_cfg, defaults)
    elif cmd == "has-module":
        module = sys.argv[3] if len(sys.argv) > 3 else ""
        modules = cluster_cfg.get("modules", [])
        sys.exit(0 if module in modules else 1)
    elif cmd == "enabled-modules":
        print(" ".join(cluster_cfg.get("modules", []) or []))
    elif cmd == "modules":
        for m in cluster_cfg.get("modules", []):
            print(m)
    elif cmd == "state_bucket":
        print(cluster_cfg.get("state_bucket", f"ciforge-tfstate-{cluster_id}"))
    elif cmd == "region":
        print(cluster_cfg["region"])
    elif cmd == "cluster_name":
        print(cluster_cfg["cluster_name"])
    else:
        # deploy.sh reads windows.ami_family directly; validate here so an
        # unknown value fails at config-read time, not at kubectl apply.
        if cmd == "windows.ami_family":
            validate_windows(cluster_id, cluster_cfg, defaults)
        default_val = sys.argv[3] if len(sys.argv) > 3 else None
        val = resolve(cluster_cfg, defaults, cmd)
        if val is None:
            if default_val is not None:
                print(default_val)
            else:
                print(f"Error: field '{cmd}' not found", file=sys.stderr)
                sys.exit(1)
        elif isinstance(val, bool):
            print(str(val).lower())
        elif isinstance(val, list):
            print(",".join(str(v) for v in val))
        elif isinstance(val, dict):
            # Ordered "key:value,key:value" — e.g. buildkit instance_types
            # maps an instance type to its pods-per-node.
            print(",".join(f"{k}:{v}" for k, v in val.items()))
        else:
            print(val)


if __name__ == "__main__":
    main()
