# hf-cache — shared HuggingFace model cache

Read-only HuggingFace model cache at `/mnt/hf_cache` for OSDC runners — the OSDC
equivalent of the old EC2 `/mnt/hf_cache` mount.

## Design

Each cluster has its own private S3 bucket (`pytorch-hf-model-cache-<cluster_id>`,
in the cluster's region), provisioned by the module's terraform. A privileged
per-node **rclone FUSE mount** (`mount-daemonset`) exposes it **read-only** at
host `/mnt/hf_cache`; reads are lazy and cached on node-local NVMe (LRU), so a
cold node only pulls the models its jobs touch. Job pods (ARC kubernetes mode)
get the path bind-mounted read-only via the gated `# BEGIN_HF_CACHE` block in
`modules/arc-runners/templates/runner.yaml.tpl`.

The mount, and the `node-init.osdc.io/hf-cache` startup taint that gates job pods until
it is up, skip the fleets whose pods never read the cache: `ai-sandbox` and the
`c7i-runner` fleet that hosts ARC runner pods. The two exclusion lists must match —
`STARTUP_TAINTS` in `modules/nodepools/scripts/python/generate_nodepools.py` and the
`node-fleet NotIn` terms in the mount template — or a node keeps a taint nothing removes;
a unit test in `test_generate_nodepools.py` enforces it. `clusters.yaml` deploys this
module before `nodepools`, so on a cluster whose `c7i-runner` NodePools still carry the
taint, roll the exclusion out with the cluster drained and `nodepools` deployed first;
otherwise a runner node created in between keeps the taint and no runner pod can start.

rclone's memory is **reserved** (`request == limit`) and **tiered by GPU count**
(`karpenter.k8s.aws/instance-gpu-count`), since RSS scales with job concurrency:
`deploy.sh` renders one DaemonSet per tier — 8-GPU → 4Gi, 4-GPU → 2Gi, 2-GPU → 1Gi,
1-GPU → 640Mi, and the CPU catch-all → 640Mi. See `MOUNT_TIERS` in `deploy.sh`.

To keep RSS inside those reserves, `--buffer-size` (rclone's per-open-file read-ahead
— the dominant RSS driver when a model opens many shards) is set **per tier** in
`deploy.sh`, because peak concurrent opens scale with a node's pod density, not its GPU
count: the packed CPU catch-all (big 48xl/metal nodes, many runner pods sharing one
mount) runs `--buffer-size 0` (read-ahead off; reads served from the `--vfs-cache-mode
full` on-disk cache), the tight 640Mi 1-GPU tier also uses `0`, and the roomier multi-GPU
tiers keep `4M`.
Together with the per-tier `GOMEMLIMIT`, this keeps concurrent large-model (safetensors)
reads from OOM-killing rclone; a dead FUSE mount otherwise surfaces as a spurious
`LocalEntryNotFoundError` in the job.

**Writes are gated by GitHub OIDC, not by the mount.** Job pods can't write the
cache (read-only mount, read-only IRSA). On `ci-refresh-hf-cache` runs, the
pytorch/pytorch workflow assumes a GitHub-OIDC role
(`gha_workflow_hf-cache-write` in pytorch-gha-infra, env-gated to
`repo:pytorch/pytorch:environment:hf-cache-write`) and `aws s3 sync`s the
downloaded models to the bucket. AWS enforces the gate, so only approved refresh
runs — not arbitrary/fork PRs — can write.

No metadata engine, no EFS — just S3 + rclone, cloud-portable. `aws s3 sync`
follows symlinks, so the S3 layout is symlink-free and portable.

## Components

| Component | What it does |
|-----------|--------------|
| `terraform/` | Per-cluster private bucket + read-only IRSA role (`hf-cache-mount` SA) |
| `kubernetes/mount-daemonset.yaml.tpl` | rclone read-only FUSE mount → `/mnt/hf_cache` on every workflow node — not the agent sandbox fleet (task pods never mount it) nor the `c7i-runner` fleet (ARC runner pods never mount it; only job pods do) |
| `deploy.sh` | Annotates the SA with the role and rolls out the per-GPU-count mount DaemonSets (`MOUNT_TIERS`) |
| (pytorch-gha-infra) | `gha_workflow_hf-cache-write` OIDC role — the only writer |

## Runner consumption

When `hf-cache` is in a cluster's `modules:`, `generate_runners.py` keeps the
`# BEGIN_HF_CACHE` block, adding to every job pod a read-only `/mnt/hf_cache`
mount, `HF_HOME` (the hub cache derives as `$HF_HOME/hub`), and
`HF_CACHE_S3_BUCKET`/`HF_CACHE_S3_REGION`
(the refresh workflow's write target). When the module is absent the block is
stripped (no-op).

## Workflow contract (pytorch/pytorch ci-refresh-hf-cache)

A refresh run should:
1. Declare `permissions: id-token: write` and `environment: hf-cache-write`.
2. Download models to a writable dir (not the read-only `/mnt/hf_cache`).
3. `aws-actions/configure-aws-credentials` with the
   `gha_workflow_hf-cache-write` role, then
   `aws s3 sync <dir> s3://$HF_CACHE_S3_BUCKET/hub --region $HF_CACHE_S3_REGION`.

## Enable on a cluster

```
# add "hf-cache" to the cluster's modules: list, then:
just deploy-module <cluster> hf-cache
just deploy-module <cluster> arc-runners   # re-render job pods with the mount
```
