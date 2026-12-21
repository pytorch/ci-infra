# Node Warm-Up and Scheduling Gates

## Overview

When Karpenter provisions a new runner node, several initialization steps must complete before the node can accept GitHub Actions workflow jobs. These steps are orchestrated primarily through Kubernetes-native mechanisms — startup taints, DaemonSets, and init containers. The standard nodepools (g4dn, g5, g6, p4d, c7i, c7a, m8g, etc.) require no per-node EC2 userdata scripts; the H100 (p5.48xlarge) and B200 (p6-b200.48xlarge) pools are the exception — both ship a per-fleet bash script referenced by `user_data_script:` in their def (`modules/nodepools-h100/scripts/h100-node-setup.sh`, `modules/nodepools-b200/scripts/b200-node-setup.sh`) that resolves the node's primary IPv6 from IMDS and writes the `<NODE_IPV6> harbor` /etc/hosts entry from cloud-init, before the registry-mirror-config DaemonSet would otherwise do it.

The cluster is end-to-end IPv6-only for pod networking (EKS `ip_family = "ipv6"`, kube-proxy IPv6, NLD binds the IPv6 ULA `fd00::10`, kube-dns ClusterIP is IPv6) — many of the conventions below (per-node /etc/hosts rewrites for `harbor:30002`, NLD bind addresses, `case "$KUBE_DNS_CLUSTER_IP" in *:*` validation) follow from that.

The system guarantees that every runner node has patched runner-container-hooks, containerd registry mirrors, and optimized CPU/GPU settings before any workflow job is dispatched to it.

> **Scope.** This document describes the Linux IPv6 clusters. The Windows GPU/CPU pools (the `nodepools-windows` module) are separate: Windows nodes are tainted `kubernetes.io/os=windows:NoSchedule`, don't run the Linux DaemonSets below, and get their containerd mirror config from `modules/nodepools-windows/kubernetes/registry-mirror-windows.yaml`.

## Full Startup Timeline

```
Node provisioned by Karpenter
│
├─ DaemonSets schedule immediately (tolerate all taints):
│  ├─ nodelocaldns             → per-node CoreDNS cache (system-node-critical priority)
│  │                            (all Linux nodes; image lazy-pulled via Harbor proxy cache —
│  │                             ~30-60s ImagePullBackOff race on fresh nodes until
│  │                             registry-mirror-config writes containerd hosts.toml)
│  ├─ runner-hooks-warmer      → downloads patched runner-container-hooks
│  │                            (only on node-fleet=c7i-runner — the dedicated runner pool)
│  ├─ registry-mirror-config   → configures containerd to pull through Harbor (all Linux nodes)
│  └─ node-performance-tuning  → CPU governor, kubelet tuning, GPU persistence
│                                (only on workload-type ∈ [github-runner, buildkit])
│
└─ Runner pod starts:
   └─ initContainer: wait-for-hooks
      polls /mnt/host-hooks/dist/index.js every 10s (timeout 300s),
      then snapshots /mnt/host-hooks/dist/ → /opt/runner-hooks/dist/ (emptyDir)
      └─ Runner container starts → registers with GitHub → picks up job
         └─ OSDC wrapper.js → runner-container-hooks create job pod (25 min timeout)
```

## Scheduling Gates

### Gate 2: Patched Hooks (Init Container Poll)

**Mechanism**: `wait-for-hooks` init container in every runner pod

Runner pods include an init container that polls for a file on the host filesystem before the runner container can start. This file is placed by a DaemonSet.

**DaemonSet**: `runner-hooks-warmer` (`modules/arc/kubernetes/hooks-warmer.yaml`)
- Downloads patched `runner-container-hooks` v0.8.13 from GitHub releases
- Extracts to `/mnt/runner-container-hooks/dist/` on host NVMe
- Validates `dist/index.js` exists after extraction
- Writes version marker for idempotency
- Pinned via `nodeSelector: node-fleet: c7i-runner` — runs only on the dedicated c7i-runner pool, where runner pods live. Workflow-pool nodes and GPU runner pools (g4dn/g5/g6/p4d/p5/p6) do NOT get this DaemonSet because runner pods never schedule there.

**Init container**: `wait-for-hooks` (`modules/arc-runners/templates/runner.yaml.tpl`)
- Polls `/mnt/host-hooks/dist/index.js` every 10 seconds
- Timeout: 300 seconds (5 minutes) — pod fails on timeout
- Two-volume snapshot pattern:
  - `patched-hooks` — hostPath `/mnt/runner-container-hooks`, mounted read-only at `/mnt/host-hooks` (init container only)
  - `hooks-snapshot` — emptyDir (50Mi limit), mounted RW at `/opt/runner-hooks` for the init container, then RO at `/opt/runner-hooks` for the runner container
- After polling succeeds, the init container `cp -a /mnt/host-hooks/dist/ /opt/runner-hooks/dist/` (and copies the `.version` marker), then verifies `index.js` exists in the snapshot. The runner container only ever sees the emptyDir snapshot — it does not touch the hostPath directly.

**Wrapper indirection**: The runner's `ACTIONS_RUNNER_CONTAINER_HOOKS` env var points to `/home/runner/hook-extensions/wrapper.js` (the OSDC wrapper, mounted from a ConfigMap), NOT directly at `/opt/runner-hooks/dist/index.js`. The wrapper validates env vars (rate-limit responses, HTML error pages) and surfaces clearer exit codes, then spawns the real hooks at `/opt/runner-hooks/dist/index.js`.

**Why patched hooks**: The upstream `actions/runner-container-hooks` has a performance bug (`find -exec stat {} \;` instead of `find -exec stat {} +`) causing 10-100x slower workspace initialization. The patched version fixes this. This gate is temporary — remove when upstream merges the fix.

## Node-Compactor Interaction

The node-compactor (`base/node-compactor/`) can taint nodes with `node-compactor.osdc.io/consolidating=true:NoSchedule` when they are underutilized. Neither runner nor workflow pods tolerate this taint, so a compactor-tainted node is effectively dead for new scheduling.

**Protection for fresh nodes**: The compactor has a `min_node_age` grace period set per-cluster via `node_compactor.min_node_age_seconds` in `clusters.yaml` (the deploy script in `base/node-compactor/deploy.sh` falls back to `900` seconds / 15 minutes if unset). Nodes younger than this threshold are:
1. Skipped entirely during compaction evaluation
2. Forcibly untainted if somehow already tainted

This ensures freshly provisioned nodes complete their full warm-up sequence (hooks download, registry config) and have time to run at least one job before the compactor can consider them for consolidation.

**Why 15 minutes**: The hooks-warmer DaemonSet typically completes its download within a couple of minutes on a fresh node. The runner pod then starts and creates a workflow pod. A 15-minute grace period provides ample margin for the full startup-to-job-completion cycle, preventing the compactor from tainting nodes that are still serving their first job.

**Failure mode without sufficient grace period**: If `min_node_age` is too short, the compactor can taint nodes while they are still in the warm-up window or running their first job. When combined with the Karpenter startup-taint deadlock (Karpenter ignores startup taints in provisioning decisions), this can leave workflow pods with no schedulable node — causing "backoff timeout" failures.

## Startup Taints

Karpenter NodePools emit a set of `node-init.osdc.io/*` startup taints on every new node. Workload pods do not tolerate these taints, so the scheduler holds them off the node until each owning DaemonSet has finished initialization and called the taint-remover to drop its taint.

The registry of startup taints lives in `modules/nodepools/scripts/python/generate_nodepools.py` (`STARTUP_TAINTS`). Each entry declares a `module` gate: `None` means "emit on every cluster" (base component), a string means "emit only when this module name appears in the cluster's `NODEPOOLS_ENABLED_MODULES`". An entry may also list `exclude_fleets`: NodePools of those fleets never get the taint, and the owning DaemonSet must exclude exactly the same fleets, or nodes of a fleet the DaemonSet skips keep a taint nothing removes.

Current registry:

| Taint Key | Module gate | Removed by |
|-----------|-------------|------------|
| `node-init.osdc.io/registry-mirror` | base (`None`) | `registry-mirror-config` DaemonSet, once `tls-mitigation` has written its marker (TEMPORARY, CVE-2026-145930) |
| `node-init.osdc.io/perf-tuning` | base (`None`) | `node-performance-tuning` DaemonSet |
| `node-init.osdc.io/algif-mitigation` | base (`None`) | `algif-mitigation` DaemonSet |
| `node-init.osdc.io/dirtyfrag-mitigation` | base (`None`) | `dirtyfrag-mitigation` DaemonSet |
| `node-init.osdc.io/hf-cache` | `hf-cache` (not on `ai-sandbox` or `c7i-runner` fleets) | `hf-cache-mount*` DaemonSets |

The taint-remover library (`base/kubernetes/node-taint-remover/lib/taint_remover.py`) is mounted into each consuming DaemonSet's init container as a ConfigMap, runs after the per-DS init script, and uses RFC 6902 JSON Patch (test-then-remove by index) with retry on HTTP 409/422 to be race-safe against concurrent taint mutations by other init DaemonSets and Karpenter.

When removing a CVE-mitigation DaemonSet because its kernel patch has rolled out (see `clusters.yaml` AMI-version gates), the corresponding registry entry MUST be removed in the same change. Leaving the registry entry without the DaemonSet would taint every new node with a taint nothing removes, blocking workload scheduling indefinitely. This applies to a mitigation's own entry: `tls-mitigation` has none, and retiring it removes only the marker wait from `registry-mirror-config`, never the permanent `registry-mirror` entry.

## Non-Gating DaemonSets

These DaemonSets also run on new nodes but do not block runner scheduling:

### NodeLocal DNSCache (NLD)

**File**: `base/kubernetes/nodelocaldns/` (deployed via `base/kubernetes/nodelocaldns/deploy.sh`, invoked from the `deploy-base` just recipe — last step, after `image-cache-janitor`)

Per-node CoreDNS cache running as a DaemonSet on **every Linux** node. Reduces cluster-wide DNS load and lowers per-pod resolution latency. Pod spec uses `priorityClassName: system-node-critical` so it lands early and won't be evicted under kubelet pressure. Resource footprint is `25m` CPU / `100Mi` memory requests, no limits (memory limit risks OOMKill → orphan iptables → cluster-wide DNS degradation).

**Why no startup taint blocks workloads on NLD readiness**: NLD operates in iptables-mode. The kubelet's `--cluster-dns` value is **unchanged** — pods continue resolving via the kube-dns Service ClusterIP. NLD installs NOTRACK iptables rules on a dummy `nodelocaldns` interface that binds both `fd00::10` (IPv6 ULA) and the kube-dns Service ClusterIP. While the NLD pod is not yet ready (or fails), DNS queries fall through gracefully to cluster CoreDNS via the unchanged kube-dns Service Endpoints. There is no scheduling deadlock to protect against, so no startup taint is needed.

**Cold-pull race on fresh Karpenter nodes**: The image (`registry.k8s.io/dns/k8s-dns-node-cache:1.26.8`, ~50MB) is lazy-pulled via the Harbor proxy cache — it is **not** pre-mirrored to ECR. On a brand-new node, NLD typically sees ~30-60s of `ImagePullBackOff` until `registry-mirror-config` writes containerd's `hosts.toml` and the proxy-cache pull succeeds. During that window, pods on the node continue to use cluster CoreDNS via the unchanged kube-dns Service — no pod-visible failure, just no per-node cache yet.

**Tolerations**: explicit list (NOT `operator: Exists`) — `CriticalAddonsOnly`, `nvidia.com/gpu`, `node-fleet`, `instance-type`. Covers all standard runner/buildkit/GPU taints so it schedules at provisioning time.

**Deploy ordering — Service BEFORE DaemonSet** (`base/kubernetes/nodelocaldns/deploy.sh`): kubelet snapshots Service env into pods at pod-create time, so the `kube-dns-upstream` Service must exist before the DaemonSet pods are scheduled or the binary will not see `KUBE_DNS_UPSTREAM_SERVICE_HOST/PORT`. The deploy script enforces this in seven steps: (1) verify any existing `kube-dns-upstream` Service has the correct `k8s-app=kube-dns` selector (refuses to overwrite a foreign one), (2) resolve the live kube-dns ClusterIP and fail-fast if it is IPv4 (NLD is IPv6-only on OSDC), (3) render manifests with `kubectl kustomize` and sed-substitute the `__KUBE_DNS_CLUSTER_IP__` placeholder, (4) split into a Services file and the rest, (5) `kubectl apply` Services first, (6) sleep 3s for ClusterIP allocation, (7) `kubectl apply` ConfigMap + ServiceAccount + DaemonSet. Then if the upstream Service was freshly created in THIS run (first-time deploy or out-of-band deletion + redeploy), the script runs `kubectl rollout restart ds node-local-dns` so pods re-pick the Service env on the next pod-create.

**Two metrics ports**: NLD exposes both `metrics` on port 9253 (CoreDNS plugin metrics — cache hits, forward latency, etc.) and `metrics-binary` on port 9353 (k8s-dns-node-cache binary metrics — setup errors, `coredns_nodecache_*`). The headless `node-local-dns-metrics` Service publishes both ports; both must be scraped to see the full picture.

### NVIDIA Device Plugin (GPU nodes only)

**File**: `base/kubernetes/nvidia-device-plugin.yaml`

Exposes `nvidia.com/gpu` resources to the Kubernetes scheduler. Without this DaemonSet, GPU workloads cannot request GPU resources and will not schedule. Runs only on nodes with label `nvidia.com/gpu: "true"`.

### Registry Mirror Config

**File**: `base/kubernetes/registry-mirror-config.yaml`

Configures containerd's `certs.d/` on every Linux node to route image pulls through Harbor's proxy cache at `harbor:30002`. Covers six registries: docker.io, ghcr.io, public.ecr.aws, nvcr.io, registry.k8s.io, quay.io. Uses a marker file for idempotency. If Harbor is unavailable, containerd falls through to upstream registries automatically.

**Also writes `<NODE_IP> harbor` to /etc/hosts** — this is what makes the `harbor:30002` hostname in `certs.d/` resolvable from each node. Under IPv6-only kube-proxy, NodePort listeners on `[::]:30002` are NOT reachable via `::1` or `localhost`; only the node's own primary IP is routable. `NODE_IP` is supplied via the Downward API (`status.hostIP`). The DaemonSet rewrites /etc/hosts via a tmpfile + `cat > /etc/hosts` (preserves the kubelet bind-mount inode that `sed -i` and rename(2) editors cannot swap). The /etc/hosts write and the `certs.d/` config are equally load-bearing — modifying one without the other will break image pulls.

Runs on all Linux nodes (`nodeSelector: kubernetes.io/os: linux`; tolerates everything). Windows nodes get their own mirror config from `modules/nodepools-windows/kubernetes/registry-mirror-windows.yaml`.

**Also the CVE-2026-145930 gate (TEMPORARY).** After configuring the mirrors, the init container waits, with no timeout, for `/run/osdc-tls-mitigation/verified` (read-only `hostPath` mount), which `tls-mitigation` writes once it has verified the tls block on the node, and only then removes `node-init.osdc.io/registry-mirror`. A pod stuck in Init with "Waiting ...s for tls-mitigation" in its log is waiting on that check: read the `disable-tls` log of the node's `tls-mitigation` pod (see [tls Module Mitigation](#tls-module-mitigation-temporary--cve-2026-145930-dirty-wrap)).

### Node Performance Tuning

**File**: `base/kubernetes/node-performance-tuning.yaml`

Runs a privileged init container (`tune-node`) that configures:
- CPU governor set to `performance`
- Kubelet static CPU manager policy verification
- Topology manager policy verification
- NVIDIA GPU persistence mode (GPU nodes only)

Runs on nodes with `workload-type` in `[github-runner, buildkit]`.

### algif_aead Module Blacklist (TEMPORARY — CVE-2026-31431)

**File**: `base/kubernetes/algif-mitigation.yaml`

Writes `/etc/modprobe.d/disable-algif.conf` (`install algif_aead /bin/false`) and defensively `modprobe -r algif_aead` on every Linux node. Mitigates CVE-2026-31431 ("Copy Fail" — Linux kernel `algif_aead` LPE that crosses container boundaries via the shared page cache). Privileged init container `nsenter`'s into PID 1's namespaces to operate on the host kernel.

Runs on all Linux nodes (`nodeSelector: kubernetes.io/os: linux`; tolerates everything). Idempotent via `/var/lib/algif-mitigation/.configured` marker.

**TODO — REMOVE this DaemonSet** once all nodes are running an AL2023 AMI with kernel 6.12.85+. Watch https://explore.alas.aws.amazon.com/CVE-2026-31431.html and the AMI pinnings tagged with the same TODO marker (`clusters.yaml`, `modules/nodepools/scripts/python/generate_nodepools.py`, `modules/buildkit/scripts/python/generate_buildkit.py`).

### DirtyFrag Mitigation (TEMPORARY — CVE-2026-43284 + CVE-2026-43500)

**File**: `base/kubernetes/dirtyfrag-mitigation.yaml`

Sibling DaemonSet to `algif-mitigation`, same shape (privileged `nsenter` into PID 1's namespaces, modprobe.d blacklist, marker file at `/var/lib/dirtyfrag-mitigation/.configured`, runs on every Linux node). Writes `/etc/modprobe.d/disable-dirtyfrag.conf` blacklisting three modules — `esp4`, `esp6`, `rxrpc` — then defensively `modprobe -r`'s any that have already loaded, then drops the page cache (`echo 3 > /proc/sys/vm/drop_caches`) to evict DirtyFrag-poisoned pages of read-only files. Mitigates two related Linux kernel write-LPEs in the IPv4/IPv6 datagram zero-copy path (xfrm-ESP and RxRPC variants) — both cross container boundaries via the shared page cache.

**TODO — REMOVE this DaemonSet** once all nodes are running an AL2023 AMI with kernel 6.1.170+ or 6.12.83+ (separate kernel-version gate from algif-mitigation's 6.12.85+). Watch AWS Security Bulletin 2026-027-AWS, ALAS2023-2026-1694, and ALAS2023-2026-1695.

### nfsd Module Mitigation (TEMPORARY — CVE-2026-99362)

**File**: `base/kubernetes/nfsd-mitigation.yaml`

Writes `/etc/modprobe.d/disable-nfsd.conf` (`install nfsd /bin/false`) on every node, unloads `nfsd` if it is loaded and unused (`modprobe -r nfsd`, never forced), then verifies on the host that `modprobe --showconfig` holds the override (and no other `install nfsd` rule shadows it), that `/sys/module/nfsd` is absent and that `nfsd` is not built into the running kernel (`/lib/modules/$(uname -r)/modules.builtin`). Mitigates CVE-2026-99362, a heap overflow in the Linux kernel NFS server reachable over the network on any host running one. OSDC uses no NFS; the NFS client modules (`sunrpc`, `lockd`, `grace`, `nfs`, `nfsv4`) stay loadable. The privileged init container runs the script in PID 1's mount namespace (`nsenter -t 1 -m`).

Unlike algif and DirtyFrag:

- **No startup taint.** No `node-init.osdc.io/*` taint, no taint-remover, no ServiceAccount or RBAC (`automountServiceAccountToken: false`). A failing pod never keeps a new node unschedulable, so `generate_nodepools.py`, `generate_buildkit.py` and the node-compactor's taint list do not know about it.
- **Fail closed.** The script runs on every pod start, rewrites the file atomically whenever its content differs (no marker file), and exits non-zero when any check fails — for example `nfsd` in use by a running NFS server. The pod then never becomes Ready: a Ready pod means the block was verified on that node when the pod started.
- **Per-node smoke check.** `test_nfsd_mitigation` (`base/kubernetes/tests/smoke/test_base_kubernetes.py`, helper `tests/smoke/helpers/daemonset_per_node.py`) requires a Ready pod at the DaemonSet's current revision on every Linux node that is not being deleted, waits (bounded) for nodes that just joined, and fails at once on a failing init container, printing its log.

**A failing node** blocks the rollout until someone acts. Replace it; never force-unload `nfsd`:

1. The smoke check names the node and prints the `disable-nfsd` init container log.
2. Karpenter node: `kubectl cordon <node>`, `kubectl drain <node> --ignore-daemonsets --delete-emptydir-data`, `kubectl delete node <node>` (Karpenter deletes its NodeClaim and provisions a replacement).
3. Base (ASG-managed) node: `kubectl cordon <node>`, `kubectl drain <node> --ignore-daemonsets --delete-emptydir-data`, then `aws autoscaling terminate-instance-in-auto-scaling-group --instance-id <id> --no-should-decrement-desired-capacity --region <region>`; wait until the replacement joins with a Ready `nfsd-mitigation` pod.
4. Re-run the deploy workflow.

**TODO — REMOVE this DaemonSet** once every node of every OSDC cluster runs kernel6.12 6.12.115-140.213+ (or kernel 6.1.190-237.446+): base nodes, the Karpenter and BuildKit fleets, and custom-AMI fleets such as the gVisor agent-sandbox AMI after a rebake from a fixed EKS image. An AMI pin bump alone is not enough. Watch ALAS2023-2026-3539, ALAS2023-2026-3540 and https://explore.alas.aws.amazon.com/CVE-2026-99362.html.

### tls Module Mitigation (TEMPORARY — CVE-2026-145930 "Dirty Wrap")

**File**: `base/kubernetes/tls-mitigation.yaml`

Writes `/etc/modprobe.d/disable-tls.conf` (`install tls /bin/false`) on every Linux node (`nodeSelector: kubernetes.io/os: linux`; tolerates everything), then verifies on the host that `tls` is not loaded (`lsmod`, `/sys/module/tls`), that it is not built into the running kernel, that `modprobe --showconfig` holds the override with no other `install` rule and no `softdep` rule matching `tls` or its `tcp-ulp-tls` alias, and that `modprobe --show-depends tls` and `modprobe --show-depends tcp-ulp-tls` both resolve to `install /bin/false` with no `insmod` of `tls.ko` (with `blacklist tls`, kmod drops `tls` from alias lookups, so the alias may resolve to nothing at all). kmod gives a matching `softdep` precedence over `install`, which is why the `--showconfig` check alone is not enough. It checks that `tls` is not loaded once more right before it reports success, and the init container runs the script only when its bytes match the pod template's `tls-mitigation.osdc.io/script-sha256` annotation, so a stale ConfigMap fails the pod instead of passing an older check. Mitigates CVE-2026-145930, a page-cache write in the kernel TLS module (kTLS) that gives an unprivileged user in a container root on the host. OSDC uses no kTLS; on kernel6.12 only `bonding` and the `mlx5` drivers depend on `tls`, and OSDC nodes use ENA/EFA, never Mellanox NICs, so blocking `tls` also blocks a `bonding` autoload from an unprivileged user namespace.

Same shape as nfsd (no taint of its own, no RBAC, fail closed, per-node smoke check `test_tls_mitigation`), with these points:

- **Gated through `registry-mirror`, not a new taint.** Karpenter hashes a NodePool's `startupTaints`, so adding one (and removing it at retirement) would drift and replace every Karpenter node in every cluster. Instead the script writes the per-boot marker `/run/osdc-tls-mitigation/verified` (tmpfs; deleted at the start of every run) only after a fully verified run, and `registry-mirror-config` removes the existing `node-init.osdc.io/registry-mirror` startup taint only once it exists. New nodes of the NodePools `generate_nodepools.py` generates (runner, GPU, H100, B200, dev, agent-sandbox) therefore run no workloads before the block is verified. BuildKit NodePools emit no startup taints and base nodes have none: there the block arrives asynchronously. `test_registry_mirror_waits_for_tls_mitigation` checks that the live `registry-mirror-config` template holds the wait, and a unit test keeps the two manifests in lockstep.
- **A new node that never verifies stays tainted.** Its `registry-mirror-config` pod stays in Init, logging what it waits for, and `NodeInitTaintStuck` fires after 15 minutes on clusters with the monitoring module. `lf-dev-aws-ue1` has none: there, check by hand for nodes keeping `node-init.osdc.io/registry-mirror` (`kubectl get nodes -o custom-columns=NAME:.metadata.name,TAINTS:.spec.taints[*].key`). Karpenter never disrupts a node that has not initialized: fix the cause, then `kubectl delete nodeclaim <name>` so Karpenter provisions a replacement.
- **A node already running does not get quarantined.** It has no startup taint left, so a failing pod leaves it schedulable; the smoke check at the next deploy names it (by hand: `kubectl -n kube-system get pods -l app=tls-mitigation -o wide` lists each pod with its node and status), its new `registry-mirror-config` pod stays in Init there, and an operator replaces it.
- **A checksum mismatch is not a node problem.** When the `disable-tls` log says the mounted script does not match the `script-sha256` annotation, the script never ran: the ConfigMap and DaemonSet are at different revisions (a partial apply, or `kubectl rollout undo`, which restores only the DaemonSet template). Apply `tls-mitigation.yaml` whole, both objects; replacing the node does not help.
- **Roll back both manifests from one commit.** Apply `tls-mitigation.yaml` and `registry-mirror-config.yaml` from the same older commit (or run `deploy-base` from it). Never roll back `tls-mitigation.yaml` alone while `registry-mirror-config` waits for the marker: a revision that never writes it keeps every new node tainted. To drop the gate quickly, apply a `registry-mirror-config.yaml` without the wait first and let it roll out.
- **Clusters no workflow deploys** (`meta-staging-aws-ue2`, `lf-dev-aws-ue1`, `meta-windows-dev-aws-ue1`, `lf-windows-dev-aws-ue1`): apply both manifests before waiting on either, so the gate is in place even while a bad node holds up a rollout: `kubectl apply -f base/kubernetes/tls-mitigation.yaml -f base/kubernetes/registry-mirror-config.yaml`, then `kubectl -n kube-system rollout status daemonset/tls-mitigation --timeout=600s` and the same for `registry-mirror-config`. On a timeout, read the `disable-tls` log of each failing pod first: a checksum mismatch means re-applying `tls-mitigation.yaml` whole, and only a node-specific failure (such as `tls` already loaded) means replacing that node. Then check that the live `registry-mirror-config` template holds the wait.
- **A loaded `tls` is never unloaded.** Nothing on OSDC loads it, so a loaded `tls` means unexpected hardware or code that may already have used the bug; unloading it or dropping caches cannot undo a changed page of a mapped file. The script writes the override first, so new loads are refused, then fails, printing the `lsmod` row, and the node is replaced as for nfsd: cordon and drain it, then `kubectl delete node` for a Karpenter node, or terminate the EC2 instance in its ASG (`--no-should-decrement-desired-capacity`) for a base node; deleting a base node's Node object alone leaves the instance running.

**TODO — REMOVE this DaemonSet** once every Linux node of every OSDC cluster runs kernel6.12 6.12.120-145.220+ (or kernel 6.1.193-244.422+, kernel6.18 6.18.65-135.195+): base nodes, the Karpenter and BuildKit fleets, and custom-AMI fleets such as the gVisor agent-sandbox AMI after a rebake. In order: in one PR, remove the marker wait and its mount from `registry-mirror-config.yaml` and delete the manifest, its `kustomization.yaml` entry, its tests and these docs (the lockstep unit test keeps the two together), merge and deploy; then, because `deploy-base` runs `kubectl apply -k` without pruning, run `kubectl -n kube-system delete daemonset/tls-mitigation configmap/tls-mitigation-script --ignore-not-found` on every cluster. The override file stays on each node until the node is replaced, and the marker until it reboots. Watch ALAS2023-2026-3660, ALAS2023-2026-3658, ALAS2023-2026-3661 and https://explore.alas.aws.amazon.com/CVE-2026-145930.html.

## Taint Summary

| Taint Key | Type | Effect | Scope | Removed By |
|-----------|------|--------|-------|------------|
| `instance-type={type}` | Permanent | `NoSchedule` | ARC runner NodePools | Never (scheduling constraint) |
| `node-fleet={fleet}` | Permanent | `NoSchedule` | ARC runner NodePools | Never (fleet-based scheduling) |
| `workload/buildkit-{arch}=true` | Permanent | `NoSchedule` | BuildKit NodePools | Never (scheduling constraint) |
| `nvidia.com/gpu=true` | Permanent | `NoSchedule` | GPU NodePools only — applied by both the standard `generate_nodepools.py` (g4dn, g5, g6, p4d) and the specialized H100 (`modules/nodepools-h100`) and B200 (`modules/nodepools-b200`) generators. The `topology_manager_policy: single-numa-node` (scope `pod`) override is a per-def opt-in (set in the fleet YAML) and is used by p4d in the standard generator AND by H100/B200 in the specialized generators; other GPU pools inherit the runner default (`best-effort`/`container`). | Never (scheduling constraint) |
| `node-compactor.osdc.io/consolidating=true` | Runtime (dynamic) | `NoSchedule` | Applied by node-compactor | node-compactor controller (protected by `min_node_age`: 900s) |
| `CriticalAddonsOnly=true` | Permanent | `NoSchedule` | Base infrastructure nodes (EKS-managed) | Never |
| `node-init.osdc.io/registry-mirror=true` | Startup | `NoSchedule` | NodePools generated by `generate_nodepools.py` (not BuildKit) | `registry-mirror-config` DaemonSet via taint-remover at end-of-init, after `tls-mitigation` wrote `/run/osdc-tls-mitigation/verified` (TEMPORARY, CVE-2026-145930) |
| `node-init.osdc.io/perf-tuning=true` | Startup | `NoSchedule` | All Karpenter NodePools | `node-performance-tuning` DaemonSet via taint-remover at end-of-init |
| `node-init.osdc.io/algif-mitigation=true` | Startup | `NoSchedule` | All Karpenter NodePools (until AL2023 kernel 6.12.85+ is rolled out, then this entry and the DaemonSet are deleted in lockstep) | `algif-mitigation` DaemonSet via taint-remover at end-of-init |
| `node-init.osdc.io/dirtyfrag-mitigation=true` | Startup | `NoSchedule` | All Karpenter NodePools (until AL2023 kernel 6.1.170+ or 6.12.83+ is rolled out, then this entry and the DaemonSet are deleted in lockstep) | `dirtyfrag-mitigation` DaemonSet via taint-remover at end-of-init |
| `node-init.osdc.io/hf-cache=true` | Startup | `NoSchedule` | Karpenter NodePools when the `hf-cache` module is enabled, except the `ai-sandbox` and `c7i-runner` fleets | `hf-cache-mount*` DaemonSets once the rclone mount is up |

## Toleration Pattern

All DaemonSets targeting runner and buildkit nodes use a consistent toleration set covering `instance-type`, `node-fleet` (runner NodePools) and `workload/buildkit-*` (BuildKit NodePools) taints:

```yaml
tolerations:
  - key: instance-type
    operator: Exists
    effect: NoSchedule
  - key: node-fleet
    operator: Exists
    effect: NoSchedule
  - key: workload/buildkit-arm64
    operator: Exists
    effect: NoSchedule
  - key: workload/buildkit-amd64
    operator: Exists
    effect: NoSchedule
  - key: nvidia.com/gpu
    operator: Exists
    effect: NoSchedule
  - key: karpenter.sh/unschedulable
    operator: Exists
    effect: NoSchedule
  - key: CriticalAddonsOnly
    operator: Exists
    effect: NoSchedule
  # Plus standard node condition taints
```

This ensures DaemonSet pods schedule on nodes immediately at provisioning time, before any startup taints are removed.

**Exception**: The `nodelocaldns` DaemonSet uses an **explicit** toleration list (NOT `operator: Exists` blanket-tolerating each key) — it explicitly tolerates `CriticalAddonsOnly`, `nvidia.com/gpu`, `node-fleet`, and `instance-type`. This is sufficient to cover all standard runner/buildkit/GPU NodePool taints. If a new permanent taint is added to any NodePool, NLD's toleration list must be updated explicitly.

## Key Files

| File | Role |
|------|------|
| `modules/arc/kubernetes/hooks-warmer.yaml` | Hooks-warmer DaemonSet (downloads patched hooks) |
| `modules/arc-runners/templates/runner.yaml.tpl` | Runner pod template with `wait-for-hooks` init container |
| `base/kubernetes/registry-mirror-config.yaml` | Containerd registry mirror DaemonSet |
| `base/kubernetes/node-performance-tuning.yaml` | CPU/GPU tuning DaemonSet |
| `base/kubernetes/algif-mitigation.yaml` | TEMPORARY: blacklists algif_aead module to mitigate CVE-2026-31431 (remove when AL2023 AMI has kernel 6.12.85+) |
| `base/kubernetes/dirtyfrag-mitigation.yaml` | TEMPORARY: blacklists esp4/esp6/rxrpc + drops page cache to mitigate CVE-2026-43284 + CVE-2026-43500 (remove when AL2023 AMI has kernel 6.1.170+ or 6.12.83+) |
| `base/kubernetes/nfsd-mitigation.yaml` | TEMPORARY: blocks the nfsd module, fail-closed, no startup taint, to mitigate CVE-2026-99362 (remove when every node runs kernel6.12 6.12.115-140.213+ or kernel 6.1.190-237.446+) |
| `base/kubernetes/tls-mitigation.yaml` | TEMPORARY: blocks the tls (kTLS) module, fail-closed, no taint of its own (gates generated NodePools through `registry-mirror`), never unloads, to mitigate CVE-2026-145930 (remove when every Linux node runs kernel6.12 6.12.120-145.220+ or kernel 6.1.193-244.422+) |
| `modules/arc-runners/scripts/python/validate_runner_qos.py` | Deploy-time validation (checks hooks init container exists) |
