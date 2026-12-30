# Architecture

## Overview

OSDC (Open Source Dev Cloud) is a modular platform for deploying Kubernetes-based infrastructure on AWS EKS. It separates shared cluster infrastructure ("base") from optional services ("modules"), allowing multiple independent projects to share the same deployment tooling and base cluster without coupling to each other.

## Core Concepts

### Base

Every cluster gets the same base infrastructure:

- **VPC** — dual-stack (IPv4 + IPv6) public/private subnets, NAT gateways for IPv4, Egress-Only Internet Gateway for IPv6 outbound from private subnets, route tables. AZ-aware `private_subnets_by_az` output feeds the ENIConfig deploy step. By default the VPC uses the first three AZs the region lists. A cluster can set `base.availability_zones` in `clusters.yaml` instead: an ordered list of zone IDs. Each AZ's subnet CIDRs follow from its position. The list is append-only, because positions index count-based VPC resources; tofu fails the plan if an existing private subnet is no longer at its position. The EKS cluster and base node group stay on the first three AZs, since EKS can't move either to new subnets. Further AZs carry Karpenter nodes only, which find every private subnet by its `karpenter.sh/discovery` tag. The karpenter module sets that tag, so new subnets need it applied after base.
- **EKS** — managed Kubernetes cluster with **IPv6-only pod networking** (`kubernetes_network_config.ip_family = "ipv6"`, immutable after cluster creation — see `docs/ipv6-cluster-recreation.md`). The Service CIDR is auto-assigned by EKS to a ULA in `fd00:ec2::/108`; pods receive IPv6 IPs from a `/80` prefix per node via VPC CNI prefix delegation (`ENABLE_PREFIX_DELEGATION=true`); IPv4 egress is enabled via SNAT (`ENABLE_V4_EGRESS=true`) so pods can reach IPv4-only external services (github.com, ghcr.io, nvcr.io). Includes OIDC for IRSA, addons (vpc-cni, coredns, kube-proxy, ebs-csi), KMS envelope encryption for secrets at rest (auto-rotated), CloudWatch control-plane logging (`api`, `audit`, `authenticator`, `controllerManager`, `scheduler`), EKS access entries for cluster admin roles, pinned CoreDNS topology (replica count set per-cluster, autoscaling disabled, base-node selector, zone/hostname spread, PDB), and a fixed-size base node group tainted `CriticalAddonsOnly=true:NoSchedule`.
- **Harbor** — S3 bucket, IAM roles/user for pull-through container image cache
- **Base k8s resources** — `osdc-system` namespace (used by deploy audit ConfigMaps), gp3 StorageClass, NVIDIA device plugin, node performance tuning DaemonSet, registry mirror config, Harbor namespace, image-cache-janitor (prunes stale image content from node disks), NodeLocal DNSCache (per-node CoreDNS DaemonSet binding `fd00::10`, intercepts pod DNS via iptables-mode NOTRACK), ENIConfigs (one per AZ; currently inert pending VPC CNI Custom Networking enablement), and four transient CVE-mitigation DaemonSets (`algif-mitigation` for CVE-2026-31431, `dirtyfrag-mitigation` for CVE-2026-43284, `nfsd-mitigation` for CVE-2026-99362, `tls-mitigation` for CVE-2026-145930) that will be removed once a kernel-patched AMI is in use.
- **Node compactor** — taints underutilized Karpenter nodes for workload consolidation; enabled by default and can be disabled per-cluster via `clusters.yaml`.
- **Karpenter** — packaged as a module under `modules/karpenter/` but is a prerequisite for any compute-provisioning module; clusters list it first in their `modules:` block.

The base terraform is a single parameterized root that lives at `modules/eks/terraform/` (the `base/terraform/` directory contains no `.tf` files — it is leftover state cruft and should be ignored). Variables flow from `clusters.yaml` through the justfile as `-var` flags.

### Modules

Optional services layered on top of a base cluster. Each module is self-contained under `modules/<name>/` and may include:

- **terraform/** — independent tofu root for AWS resources (gets its own state key)
- **kubernetes/** — kustomize manifests
- **helm/** — values files for external Helm charts
- **deploy.sh** — custom deploy script called with `(cluster-id, cluster-name, region)`

Note: `eks` is not a regular module — it is the base, deployed by `deploy-base` and never appears in any cluster's `modules:` list. Its source lives under `modules/eks/` for code organization but it follows the base contract (state key `<cluster>/base/terraform.tfstate`).

Current modules:

| Module | Purpose |
|--------|---------|
| `karpenter` | Karpenter controller — IAM roles, SQS interruption queue, EventBridge rules, Helm install. Required by all compute modules; clusters list it first in their `modules:` block. |
| `arc` | GitHub Actions Runner Controller — installs the ARC Helm chart |
| `nodepools` | Karpenter NodePools generated from `defs/` — multi-flavor compute provisioning (CPU/GPU, runner vs build, metal variants) |
| `nodepools-b200` | B200 GPU NodePools — delegates to upstream nodepools deploy with B200-specific definitions |
| `nodepools-h100` | H100 GPU NodePools — delegates to upstream nodepools deploy with H100-specific definitions |
| `actions-cache` | Per-cluster cache of GitHub Actions archives (S3 bucket + fetcher Deployment); ARC runner pods take busy repos' action archives from it instead of codeload. Deploy after `arc`, before `arc-runners` |
| `git-object-cache` | Per-cluster read-only cache of public Git objects (PyTorch, ExecuTorch and their submodules) for the job pods' checkouts; separate from `actions-cache`, which serves the runner. Deploy after `arc`. See its [README](../modules/git-object-cache/README.md) |
| `arc-runners` | ARC runner scale sets generated from `defs/` + templates — GitHub Actions self-hosted runners (requires `arc` + `nodepools`) |
| `arc-runners-b200` | B200 ARC runner scale sets — delegates to upstream arc-runners deploy with B200-specific definitions |
| `arc-runners-cache-test` | Test-only runner types for the live `actions-cache` integration tests (staging) — delegates to upstream arc-runners deploy |
| `arc-runners-h100` | H100 ARC runner scale sets — delegates to upstream arc-runners deploy with H100-specific definitions |
| `nodepools-dev` | Minimal NodePools for the cost-minimal dev cluster (small `c7i-runner` pool + the workflow fleets of the dev runners) — replaces `nodepools`; see `docs/dev-cluster.md` |
| `arc-runners-dev` | Small ARC runner set for the dev cluster — delegates to upstream arc-runners deploy with dev definitions |
| `buildkit` | Container build service — dual-arch BuildKit Deployments with HAProxy LB on dedicated nodes |
| `zombie-cleanup` | CronJob that reaps stuck/zombie ARC runner pods (configurable max age for pending/running; runners actively running a job are protected until a longer busy hard-cap) |
| `harbor-cache-recovery` | CronJob that detects ImagePullBackOff from Harbor proxy cache corruption and purges stale cache entries |
| `logging` | Log collection pipeline — Grafana Alloy DaemonSet (pod logs + journal) + Events Deployment → Grafana Cloud Loki |
| `monitoring` | Metrics pipeline — kube-prometheus-stack CRDs/exporters + Grafana Alloy → Grafana Cloud Mimir (see `docs/observability.md` for the three-Alloy architecture) |

### clusters.yaml

The single source of truth for what gets deployed where:

```yaml
clusters:
  meta-staging-aws-ue1:
    region: us-east-1
    cluster_name: meta-staging-aws-ue1
    state_bucket: ciforge-tfstate-meta-staging-aws-ue1
    base:
      vpc_cidr: "10.20.0.0/16"
      single_nat_gateway: true
      base_node_count: 3
    modules:
      - karpenter
      - arc
      - nodepools
      - arc-runners
      - buildkit
      - zombie-cleanup
      - harbor-cache-recovery
      - monitoring
      - logging
```

The above is abbreviated for illustration; see `clusters.yaml` for the full per-cluster blocks (CoreDNS sizing, Harbor replicas, ARC tuning, runner config, etc.).

Adding a cluster = adding an entry. Adding a module to a cluster = appending to the `modules` list.

## Deployment Flow

```
just deploy <cluster-id>
│
├── deploy-base
│   ├── tofu apply (modules/eks/terraform/)         ← VPC, EKS, Harbor S3
│   ├── mirror-images                               ← Harbor images to ECR
│   ├── kubectl apply -k base/kubernetes/           ← StorageClass, NVIDIA, CVE-mitigation DaemonSets, etc.
│   ├── eniconfigs/deploy.sh                        ← AZ-named ENIConfig CRs (one per AZ from terraform output; currently inert)
│   ├── deploy-harbor                               ← Helm install Harbor (pull-through cache)
│   ├── node-compactor/deploy.sh                    ← if enabled in clusters.yaml
│   ├── image-cache-janitor/deploy.sh               ← prunes stale image content from node disks
│   └── nodelocaldns/deploy.sh                      ← per-node CoreDNS cache (resolves kube-dns ClusterIP at apply time)
│
├── deploy-module (for each module in order)
│   ├── tofu apply (modules/<mod>/terraform/)        ← if exists
│   ├── kubectl apply -k (modules/<mod>/kubernetes/) ← if exists
│   └── modules/<mod>/deploy.sh                      ← if exists
│
└── post-deploy (driven by clusters.yaml + env vars)
    ├── recycle-nodes      ← if recycle_karpenter_nodes=true (staging default; replaces all Karpenter nodes for fresh userData/AMI)
    ├── taint-nodes        ← unless recycling; OSDC_TAINT_NODES=yes|no|ask (default: ask; production default)
    └── smoke              ← OSDC_SMOKE=yes|no|ask (default: ask)
```

Every `deploy`, `deploy-base`, and `deploy-module` invocation also writes start/finish ConfigMaps to the `osdc-system` namespace; surface them via `just deploy-history <cluster>` and `just deploy-status <cluster>`.

## Terraform State Architecture

```
S3 bucket: ciforge-tfstate-<cluster-id>
├── <cluster-id>/base/terraform.tfstate          ← base infra
├── <cluster-id>/arc/terraform.tfstate            ← arc module (if it has tf)
├── <cluster-id>/nodepools/terraform.tfstate       ← nodepools module (if it has tf)
├── <cluster-id>/arc-runners/terraform.tfstate    ← arc-runners module (if it has tf)
└── ...
```

- One S3 bucket per cluster, one state file per module
- DynamoDB lock table `ciforge-terraform-locks` is shared across all clusters
- State buckets live in us-west-2 regardless of cluster region
- Created via `scripts/bootstrap-state.sh`

## Why These Design Decisions

### Harbor always-on (not a module)

Every cluster needs a pull-through image cache. Without it, nodes pull directly from Docker Hub / ghcr.io / etc., hitting rate limits and adding latency. Harbor is foundational infrastructure, not optional.

### NetworkPolicy enforcement as a per-cluster switch

The VPC CNI node agent enforces NetworkPolicies when `vpc_cni.enable_network_policy` is on for the cluster (the default). Enforcement applies to every policy in the cluster at once, so it is switched per cluster, and turning it off safely takes more than the switch (see the runbook in [operations.md](operations.md#networkpolicy-enforcement)). Base ships ingress policies for the whole `harbor-system` namespace: Harbor's nginx is open to all (node pulls through NodePort 30002, in-cluster clients through the `harbor` Service), the metrics port to the monitoring Alloy pods, and everything else only to Harbor's own pods.

### NVIDIA plugin in base

These are universally needed. Any cluster running GPU workloads needs the NVIDIA plugin. Moving it to a module would mean every cluster config has to remember to include it.

### Single terraform root, parameterized

The old approach had `terraform/environments/staging/main.tf` and `terraform/environments/production/main.tf` — same code, different values. This is copy-paste maintenance burden. The new approach has one `modules/eks/terraform/main.tf` with variables. Cluster-specific values come from `clusters.yaml` as `-var` flags. Adding a cluster means adding a YAML entry, not duplicating terraform files.

### Compute split: nodepools + arc-runners

Compute provisioning (`nodepools`) is separate from GitHub Actions runners (`arc-runners`). The `karpenter` module (controller) must be deployed first — it is what provisions nodes for any NodePool. The `nodepools` module then deploys Karpenter NodePools generated from per-instance-type definitions in `defs/`. The `arc-runners` module deploys ARC runner scale sets and requires both `arc` (controller) and `nodepools` (compute). This lets a cluster get NodePools without needing the full GitHub Actions runner stack.

### Independent module terraform

Each module can have its own `terraform/` with a separate state file. This means:
- Modules can be added/removed without touching base state
- Module terraform changes don't require base re-plan
- New projects can bring their own AWS resources without polluting base

### justfile as the single entry point

All state-changing operations go through `just`. This provides:
- Consistent deployment ordering
- Automatic cluster config resolution from `clusters.yaml`
- Protection against manual mistakes (wrong cluster, wrong order)
- Single place to audit what operations are available
