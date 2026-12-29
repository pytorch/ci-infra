# Operations

## Prerequisites

- AWS CLI configured with credentials for an IAM principal mapped to one of the roles in the target cluster's `access_config.cluster_admin_role_names` (e.g. `osdc_gha_staging` for `meta-staging-aws-ue1`, `osdc_gha_prod` for `meta-prod-aws-ue2`). How those credentials are acquired (SSO, role assumption, static keys) is left to the operator's organization — the project does not prescribe a profile or login flow.
- For read-only debugging only: credentials for a role in the cluster's `access_config.cluster_viewer_role_names` instead (e.g. `SSOViewOnly` on the Meta clusters). See [Read-only debugging](#read-only-debugging).
- `mise` installed ([mise.jdx.dev](https://mise.jdx.dev))
- `just` installed (not managed by `mise` — install separately)
- Docker with **BuildKit** enabled — local deploys build container images (e.g. `image-cache-janitor`) and require BuildKit; see [Docker / BuildKit (local builds)](#docker--buildkit-local-builds) below
- Working directory: `osdc/`

`mise` auto-installs all other tools (tofu, kubectl, helm, crane, awscli, packer, `uv`, plus linters) on first run. Run `just setup` once to create the Python virtualenv (`uv sync`) used by `cluster-config.py` and other helpers.

`mise` also exports `AWS_REGION=us-west-2` for every shell rooted at the project. This is the state-bucket region (state and the lock table always live in `us-west-2`) and the default for `aws` calls; override `AWS_REGION` explicitly when running ad-hoc `aws` commands against another cluster's region (e.g. `meta-prod-aws-ue2` lives in `us-east-2`).

### Corporate proxy (Meta and similar)

In environments behind an HTTP proxy that does not whitelist `*.eks.amazonaws.com`, `aws eks ...`, `kubectl`, and `helm` calls will hang or time out. Extend the bypass list:

```bash
export NO_PROXY="${NO_PROXY:-},.eks.amazonaws.com"
export no_proxy="${no_proxy:-},.eks.amazonaws.com"
```

Every `just` recipe that touches the EKS API inlines this bypass for you. The export above is only needed when invoking `aws`, `kubectl`, or `helm` directly — for example during the read-only debugging session below.

### Docker / BuildKit (local builds)

`just deploy` / `just deploy-base` build container images locally (e.g. `image-cache-janitor`) for both `amd64` and `arm64`. These builds **require BuildKit**: the Dockerfiles rely on the `TARGETARCH` build arg, which only BuildKit auto-populates. Under the legacy builder `TARGETARCH` is empty, so arch-specific downloads (crictl, etc.) resolve to a malformed URL and fail with HTTP 404.

CI has BuildKit; a fresh local Docker (especially Colima on Apple Silicon) often does not. To wire it up:

```bash
# 1. Install the buildx CLI plugin (Homebrew example)
brew install docker-buildx

# 2. Register it where the Docker CLI looks for plugins
mkdir -p ~/.docker/cli-plugins
ln -sfn "$(brew --prefix)/bin/docker-buildx" ~/.docker/cli-plugins/docker-buildx
docker buildx version   # verify

# 3. Make BuildKit the default for plain `docker build` (deploy.sh uses it directly)
export DOCKER_BUILDKIT=1   # add to your shell profile, or run `docker buildx install` once
```

On Apple Silicon, the `amd64` half of each build runs under emulation. With Colima this is handled by **Rosetta** — no manual binfmt registration is needed — as long as the VM uses `vmType: vz` with `rosetta: true` (e.g. `colima start --vm-type vz --vz-rosetta`) and Rosetta is installed on the host:

```bash
softwareupdate --install-rosetta --agree-to-license
```

Colima then registers the Rosetta handler in the VM automatically; you do **not** need `docker run --privileged tonistiigi/binfmt --install all` (that would install slower QEMU handlers instead).

A BuildKit build shows `#5` / `#6 DONE`-style step output; the legacy builder shows `Step N/M` / `Running in <hash>` plus a `The requested image's platform ... does not match the detected host platform` warning. That platform warning is harmless on its own — the real failure is the empty `TARGETARCH`.

## First-time setup

### 1. Bootstrap state storage

Each cluster needs an S3 bucket for tofu state and a shared DynamoDB lock table.

```bash
# Single cluster
just bootstrap meta-staging-aws-ue1

# All clusters defined in clusters.yaml
just bootstrap-all
```

Idempotent — safe to run multiple times.

### 2. Deploy a cluster

```bash
# Full deploy (base + all modules)
just deploy meta-staging-aws-ue1

# Or step by step
just deploy-base meta-staging-aws-ue1
just deploy-module meta-staging-aws-ue1 karpenter
just deploy-module meta-staging-aws-ue1 arc
just deploy-module meta-staging-aws-ue1 actions-cache   # after arc, before arc-runners
just deploy-module meta-staging-aws-ue1 nodepools
just deploy-module meta-staging-aws-ue1 arc-runners
just deploy-module meta-staging-aws-ue1 buildkit
just deploy-module meta-staging-aws-ue1 zombie-cleanup
just deploy-module meta-staging-aws-ue1 harbor-cache-recovery
just deploy-module meta-staging-aws-ue1 monitoring
just deploy-module meta-staging-aws-ue1 logging
```

The full per-cluster module list lives in `clusters.yaml` under `clusters.<id>.modules`. Production clusters add GPU pools (`nodepools-h100`, `nodepools-b200`) and matching runners (`arc-runners-h100`, `arc-runners-b200`).

## Day-to-day operations

For the module contract (directory layout, deploy phases, adding a new module) see [`modules.md`](modules.md).

### Refresh a stale EKS provider lock

The EKS base requires AWS provider 6.74 or newer within 6.x to read
`network_firewall_connectivity_type` in shared subnet state. If OpenTofu rejects
an older local provider lock, refresh the base providers from `osdc/` and review
the plan before deploying:

```bash
mise exec -- tofu -chdir=modules/eks/terraform init -backend=false -upgrade
just plan meta-staging-aws-ue2  # substitute your target cluster
```

This refreshes the base module's local lock file, not the remote state.

### Deploy a specific module

```bash
just deploy-module meta-staging-aws-ue1 nodepools
just deploy-module meta-staging-aws-ue1 arc-runners

# Force a Helm upgrade even when the release looks unchanged
just deploy-module meta-staging-aws-ue1 arc force
```

### Preview changes without applying

`just plan <cluster>` runs `tofu plan` for the base and every terraform-backed module. Read-only: no apply, no Kubernetes side effects, safe to run from CI on PRs.

```bash
just plan meta-staging-aws-ue1
```

### Inspect cluster state

```bash
just show meta-staging-aws-ue1        # config, modules, tofu vars
just list                    # all clusters and their modules
```

### Inspect what was deployed

The deploy commands write an audit log into ConfigMaps in the `osdc-system` namespace.

```bash
just deploy-history meta-staging-aws-ue1              # list of deploy entries (oldest → newest)
just deploy-status meta-staging-aws-ue1               # current versions + recent history (all)
just deploy-status meta-staging-aws-ue1 arc-runners   # narrow to a single module/command
```

### Post-deploy validation

```bash
just smoke meta-staging-aws-ue1              # pytest-based smoke suite (per-module)
just integration-test meta-staging-aws-ue1   # full integration suite
just load-test meta-staging-aws-ue1          # synthetic load
just workload-test meta-staging-aws-ue1      # production workload replay
```

`just deploy` itself prompts to run smoke at the end (skipped when `OSDC_SMOKE=no`).

### Graceful runner refresh

For maintenance on an existing cluster, use **OSDC: Drain cluster** and **OSDC: Undrain cluster** or the equivalent recipes:

```bash
just drain-runners meta-staging-aws-ue1      # pause admission, wait for work to finish, then taint nodes
just resume-runners meta-staging-aws-ue1     # untaint nodes, resume the sandbox, then restore ARC limits
```

**First production upgrade:** Follow the [one-time legacy migration](../modules/agent-sandbox/README.md#first-production-upgrade-from-a-dispatcher-without-drain-support) before replacing a dispatcher that lacks drain support.

**Before the first drain:** On clusters with `agent-sandbox`, deploy the updated module first. The recipes need the `sandbox-drain` ConfigMap in `ai-sandbox`, dispatchers that report their generation, and permission to patch the ConfigMap and run `pods/exec` on the dispatchers. Clusters without the module skip the sandbox steps.

1. **Drain.** The recipe requests a sandbox pause, sets ARC `maxRunners=0` and waits for runner pods to finish. Each dispatcher rejects new tasks with HTTP 429 once it sees the pause. Already admitted tasks continue. A running job that submits a new task may exhaust its retries.
2. **Verify before maintenance.** After ARC empties, the recipe checks every dispatcher for the requested generation, zero capacity and zero in-flight tasks. It waits for task claims and active or terminating task pods to disappear, then rechecks ARC. An empty runner namespace alone isn't enough. Wait for success before starting maintenance.
3. **Undrain.** `resuming:<generation>` opens sandbox admission but keeps ARC at zero on redeploy. Only after every dispatcher confirms that generation and positive capacity does the recipe mark it `normal` and restore ARC limits. If verification fails, retry resume or drain again to close sandbox admission. The staging deploy workflow explicitly runs `resume-runners`.

If `sandbox-drain` is missing on a dispatcher that mounts it, deployment stops. Verify the cluster context and recreate it paused with `kubectl -n ai-sandbox create configmap sandbox-drain --from-literal=state=paused:$(uuidgen | tr -d '-')`. Re-run drain and verify before proceeding. For an existing ConfigMap missing the state key, re-running drain repairs it with a fresh paused generation.

`OSDC_DRAIN_TIMEOUT_SECS` is the shared wait budget after ARC patches complete (default `3600`). The drain workflow sets it from `drain_timeout_minutes` (default 60, max 100). A timeout doesn't cancel tasks or undo the pause. Inspect the reported blockers and retry, or undrain to cancel maintenance. The workflow handles node taints separately: with both controls selected it waits 180 seconds after a successful drain before tainting. A failed drain skips both steps. A taint-only or untaint-only run never changes admission.

**Production rollout during maintenance:** The integration job checks live ARC limits before creating canaries. With no active scale sets it fails immediately to hold the rollout. After undrain, use **Re-run failed jobs** on the same deployment. Require the integration job to pass before continuing to the next cluster. Don't redeploy just to retry validation.

**Stuck drain:** If a dispatcher keeps reporting an in-flight slot but no claim or task pod remains, check its logs for a crashed task and confirm there is no active caller, pending task or result transfer. A leaked slot survives retries. Only after confirming no work remains, replace just the affected dispatcher pod, wait for its replacement to become Ready, and rerun drain. If uncertain, keep maintenance on hold.

When both undrain steps are selected, a failed untaint stops resume. Check the remaining node taints and retry before restoring admission. Resume-only runs leave taints untouched.

Ignore retained Failed or Succeeded dispatcher pods when checking readiness. Pending or terminating replicas still block maintenance. Don't overlap local drain, resume or deploy commands with each other or with workflows. The Actions concurrency group doesn't cover local commands.

`taint-nodes` / `untaint-nodes` add or remove the `deploy.osdc.io/refresh-pending=true:NoSchedule` taint on every node labelled `workload-type=github-runner` — useful when you want to mark nodes stale without also draining the AutoscalingRunnerSets.

`recycle-nodes` deletes all Karpenter `NodeClaims`, forcing Karpenter to reprovision on demand. Use after AMI/userData changes when you do not need to preserve in-flight jobs. Staging runs this automatically at the end of `just deploy` (driven by `recycle_karpenter_nodes: true` in `clusters.yaml`).

### Read-only debugging

Each role in a cluster's `access_config.cluster_viewer_role_names` (`clusters.yaml`) gets an EKS access entry with `AmazonEKSViewPolicy` (cluster scope) and the Kubernetes group `osdc-readonly`, which `base/kubernetes/osdc-readonly-rbac.yaml` binds to a get/list/watch ClusterRole over nodes, Karpenter, ARC, metrics and the other cluster-scoped resources and CRDs the smoke tests read. Together they cover pods and their logs, workloads, nodes, NodeClaims and NodePools. They exclude Secrets, `pods/exec`, `attach`, `portforward`, every `proxy` subresource, impersonation and every write. A role listed there must not also be in `cluster_admin_role_names`: EKS allows one access entry per principal, and `cluster-config.py` rejects the overlap.

Build a separate kubeconfig for the viewer role, so it never shares a file with admin credentials. The kubeconfig's token command selects the profile through `AWS_PROFILE`, which exported access keys and `AWS_DEFAULT_PROFILE` override, so clear those first:

```bash
unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN AWS_DEFAULT_PROFILE
VIEWER_KUBECONFIG="$(mktemp -d)/kubeconfig"
aws --profile <view-only-profile> --region <region> eks update-kubeconfig \
  --name <cluster_name> --kubeconfig "$VIEWER_KUBECONFIG"
export KUBECONFIG="$VIEWER_KUBECONFIG"
kubectl auth whoami -o jsonpath='{.status.userInfo.username}{"\n"}'
```

Stop unless that prints the viewer role's assumed-role ARN: anything else means other credentials sign the requests. Run every command below in that same shell. A new shell keeps neither the `unset` nor the variables: in it, run the `unset` line again, `export KUBECONFIG=<the viewer kubeconfig's full path>` (never an empty path, which falls back to the default kubeconfig), and the `whoami` check before any read. `just kubeconfig`, `just deploy-status` and `just deploy-history` rewrite the kubeconfig with the active AWS profile: do not run them with a viewer kubeconfig.

```bash
kubectl get nodes
kubectl get pods -A
kubectl get nodepools                                # requires the karpenter module
kubectl get nodeclaims
kubectl get autoscalingrunnersets -n arc-runners
kubectl auth can-i get secrets -A                    # no
```

`helm list -A` reads Helm's release Secrets, so it works only with admin access, not with a viewer role.

### Environment variables for `just deploy`

Set these to suppress the interactive prompts in `just deploy` — required for CI/automation use:

| Variable | Values | Default | Effect |
|----------|--------|---------|--------|
| `OSDC_CONFIRM` | `yes` / `no` / `ask` | `ask` | Confirm before applying the full deploy and each tofu plan. `no` cancels immediately. |
| `OSDC_TAINT_NODES` | `yes` / `no` / `ask` | `ask` | Taint ARC runner nodes after the deploy completes (skipped when nodes are being recycled). |
| `OSDC_SMOKE` | `yes` / `no` / `ask` | `ask` | Run `just smoke <cluster>` after the deploy. |
| `OSDC_DRAIN_TIMEOUT_SECS` | seconds | `3600` | Shared wait budget for ARC runners and Agent Sandbox tasks. |
| `OSDC_UNTAINT_NODES` | `yes` / `no` | `yes` | Remove refresh taints before reopening admission. Set `no` to leave them for a separate untaint step. |

## Adding a new cluster

1. Pick a cluster ID, region, VPC CIDR, and decide which modules. The VPC CIDR sizes only the IPv4 footprint (nodes, NAT, ENI primary IPs) — pod IPs come from an AWS-allocated /56 IPv6 block, so a `/16` is more than enough even for very large fleets. Module names must match a directory under `modules/` — see the existing `meta-staging-aws-ue1` and `meta-prod-aws-ue2` entries in `clusters.yaml` for full, working examples. Minimal skeleton:

   ```yaml
   # clusters.yaml
   clusters:
     my-new-cluster:
       region: us-east-1
       cluster_name: pytorch-my-new-cluster
       state_bucket: ciforge-tfstate-my-new-cluster
       base:
         vpc_cidr: "10.2.0.0/16"
         base_node_count: 3
       modules:
         - karpenter
         - arc
         - nodepools
         - arc-runners
         - buildkit
   ```

2. **Bootstrap state.** Creates the tfstate bucket and lock table.
   ```bash
   just bootstrap my-new-cluster
   ```

3. **Deploy dark.** Set `pause_runners: true` on the cluster — a top-level
   key, not under `arc-runners` — so every scale set renders `maxRunners: 0`.
   The cluster registers with GitHub but takes no jobs.
   ```bash
   just deploy-base my-new-cluster
   ./create-osdc-secrets.sh my-new-cluster
   just deploy my-new-cluster
   ```

4. **Validate.** Scale sets `RUNNING`, listener heartbeats healthy on the
   org's runner-group page, then:
   ```bash
   just smoke my-new-cluster
   ```
   The "dispatch a real job" check can't pass while paused — that's step 6.

5. **Seed the HF cache.** The bucket starts empty and mounts read-only, so
   *every* model download fails with `OSError: [Errno 30] Read-only file
   system` until it's filled. Mirror an established region with
   [`hf_cache_sync.py`](https://github.com/pytorch/test-infra/blob/main/tools/scripts/hf_cache_sync.py):
   ```bash
   python3 hf_cache_sync.py --mirror --source meta-prod-aws-ue1 --to my-new-cluster --apply
   ```

6. **Take traffic.** Drop the local `pause_runners` edit, then dispatch
   **OSDC: Deploy production** for the cluster — not a local deploy. The
   cluster must be wired into
   [`osdc-deploy-prod.yml`](../../.github/workflows/osdc-deploy-prod.yml) to
   appear in the dropdown.

7. **Check Grafana.** The new cluster should appear in **OSDC**, **OSDC
   Services Status**, and **OSDC Cluster Utilization** — see
   [`grafana/`](../../grafana/). The last two default to the `cluster`
   selection saved in their JSON, which never picks up a new cluster on its
   own: add the new cluster's `cluster_name` to that variable's
   `current.text` and `current.value` in
   [`osdc_services_status.json`](../../grafana/osdc_services_status.json)
   and [`osdc_utilization.json`](../../grafana/osdc_utilization.json).
   **OSDC** picks up clusters named `meta-prod-aws-*` or `lf-prod-aws-*` on
   its own, but its ClickHouse queries hardcode the `runner_group_name` →
   `cluster` mapping; update it as described in
   [`grafana/AGENTS.md`](../../grafana/AGENTS.md). The Grafana UI's Save
   dialog refuses these dashboards, and every merge to `main` that touches
   [`grafana/`](../../grafana/) republishes them from the JSON.

## Cluster lifecycle

For destroying and recreating an existing cluster (e.g. for the IPv4 → IPv6 migration, since EKS `ip_family` is immutable post-creation), see [`ipv6-cluster-recreation.md`](ipv6-cluster-recreation.md).

## NetworkPolicy enforcement

`vpc_cni.enable_network_policy` in `clusters.yaml` (default `true`; a cluster can override it with `false`) sets the VPC CNI addon's `enableNetworkPolicy`: the `aws-node` node agent then enforces NetworkPolicies. OSDC ships policies in `harbor-system` (`base/kubernetes/harbor-networkpolicy.yaml`), `buildkit`, `ai-sandbox` and `actions-cache` (their modules' `kubernetes/`). Enforcement always allows traffic from the destination pod's own node, gives a newly started pod a short window before its policy is programmed, and does not cover the IPv4-egress interface.

**Turning it on (or back on) for a cluster:** remove the cluster's `false` override (or set it to `true`). `just deploy <cluster>` (which the deploy workflows also run) updates the addon in its base step, so enforcement starts before the base and module policies are re-applied, and for those minutes the cluster's previous policies are the ones enforced. Where the live BuildKit metrics policy may lack the `keda` peer, run `just deploy-module <cluster> buildkit` first: otherwise KEDA loses BuildKit's metrics and holds BuildKit at its fallback replica count (`amd64_fallback`, 32 pods on the prod clusters) for the stabilization window. If `just deploy` stops after its base step, enforcement is already on: re-run it to completion. Then `just smoke <cluster>` checks every node agent's flag and that each harbor-system policy has PolicyEndpoints covering every running Harbor pod.

**A policy blocks legitimate traffic:** fix or delete that policy and redeploy its module, with enforcement left on. This is the first resort.

**Full disable** (reverting the switch alone is not a rollback), in this order:

1. Delete every NetworkPolicy in the cluster (`kubectl get networkpolicies -A` lists them; OSDC's are in `harbor-system`, `buildkit`, `ai-sandbox` and `actions-cache`), and wait until `kubectl get policyendpoints.networking.k8s.aws -A` is empty.
2. Add `vpc_cni: {enable_network_policy: false}` under that cluster in `clusters.yaml` and run `just deploy <cluster>`. Never set the default to `false` while other clusters enforce: their next deploys would disable without steps 1, 4 and 5.
3. Confirm the disable took, with kubectl: ConfigMap `kube-system/amazon-vpc-cni` has `enable-network-policy-controller: "false"`, `kubectl rollout status ds/aws-node -n kube-system` is complete, and every node agent runs `--enable-network-policy=false` (`kubectl get pods -n kube-system -l k8s-app=aws-node -o jsonpath='{range .items[*]}{.spec.nodeName}{" "}{.spec.containers[?(@.name=="aws-eks-nodeagent")].args}{"\n"}{end}'`). A preserved addon setting or an unfinished rollout is an incomplete disable: fix it before going on.
4. Delete any PolicyEndpoint the deploy re-created: it re-applies the policies while `aws-node` rolls.
5. Restart the Deployments and StatefulSets of `harbor-system`, the Deployments of `buildkit` and `actions-cache`, and the Deployments and running sandbox task pods of `ai-sandbox`, and check they recover. This step is required: an empty PolicyEndpoint list does not prove that every node agent cleared its filters.

After step 5, `just smoke <cluster>` confirms the clean disabled state; run before then, its no-PolicyEndpoint check fails by design.

## Adding a new module

See [modules.md](modules.md) for the full guide. Quick version:

1. `mkdir -p modules/mymodule`
2. Add `deploy.sh` (and optionally `terraform/`, `kubernetes/`)
3. Add module name to target cluster's `modules` list in `clusters.yaml`
4. `just deploy-module <cluster> mymodule`

## Adding a new runner type

Two modules need definitions: `nodepools` (compute) and `arc-runners` (ARC scale set).

1. Ensure a NodePool fleet exists that covers the instance type in `modules/nodepools/defs/`. Files are named after the **fleet** (e.g. `c7i.yaml`, `m7i.yaml`, `g5.yaml`), not per-instance-type. A fleet contains an ordered `instances:` list and Karpenter picks the best fit:

   ```yaml
   # modules/nodepools/defs/c7i.yaml
   fleet:
     name: c7i
     arch: amd64
     gpu: false
     instances:
       - type: c7i.48xlarge
         weight: 100
         node_disk_size: 3750
       - type: c7i.24xlarge
         weight: 85
         node_disk_size: 1900
       - type: c7i.12xlarge
         weight: 40
         node_disk_size: 1350
       - type: c7i.8xlarge
         weight: 20
         node_disk_size: 650
   ```

2. Create runner definition in `modules/arc-runners/defs/<name>.yaml`. Names follow the convention in [`runner_naming_convention.md`](runner_naming_convention.md) (`l-<arch><vendor><features>-<vcpu>-<memory>[-<gpu>[-<count>]]`). Both `proactive_capacity` and `max_burst_capacity` are required:

   ```yaml
   # modules/arc-runners/defs/l-x86iamx-8-16.yaml
   runner:
     name: l-x86iamx-8-16
     instance_type: c7i.12xlarge   # must match an instance type in a NodePool fleet
     disk_size: 150
     vcpu: 8
     memory: 16Gi
     gpu: 0
     proactive_capacity: 30        # minimum warm runners kept hot
     max_burst_capacity: 2000      # ceiling for ARC scale-up
   ```

3. Deploy:
   ```bash
   just deploy-module meta-staging-aws-ue1 nodepools
   just deploy-module meta-staging-aws-ue1 arc-runners
   ```

## Adding a cached git repository

The git cache uses a two-tier architecture: a central StatefulSet clones repos from GitHub and serves them via rsync, while a DaemonSet on each node syncs locally.

1. Edit the appropriate list in the `central.py` script inside `base/kubernetes/git-cache/central-configmap.yaml`. There are **two** lists — pick the right one:
   - `REPOS_FULL` — repos with submodules. Cloned non-bare with `--recurse-submodules` so `.git/modules/<name>/objects/` is available for `actions/checkout` submodule alternates. Currently: `pytorch/pytorch`.
   - `REPOS_BARE` — repos without submodules. Cloned bare (lightweight). Currently: `pytorch/test-infra`.

   Adding a submodule-bearing repo to `REPOS_BARE` will break checkout — when in doubt, use `REPOS_FULL`.

2. Redeploy:
   ```bash
   just deploy-base meta-staging-aws-ue1
   ```

Note: Runner pods use `CHECKOUT_GIT_CACHE_DIR` (not `GIT_ALTERNATE_OBJECT_DIRECTORIES`) to find the cache. The `actions/checkout` action uses `reference-repository` to leverage the cache. No runner template changes are needed when adding a new repository.

## Terraform state management

State is in S3 with DynamoDB locking:

```
s3://ciforge-tfstate-<cluster-id>/<cluster-id>/base/terraform.tfstate
s3://ciforge-tfstate-<cluster-id>/<cluster-id>/<module>/terraform.tfstate
```

State buckets and the lock table always live in `us-west-2` regardless of the cluster's own region — this is a hardcoded constant (`STATE_REGION` in `scripts/bootstrap-state.sh` and the `justfile`). Don't change the `region=us-west-2` argument when initializing the backend, even for clusters in other regions.

To inspect state:
```bash
cd modules/eks/terraform
tofu init -reconfigure \
    -backend-config="bucket=ciforge-tfstate-meta-staging-aws-ue1" \
    -backend-config="key=meta-staging-aws-ue1/base/terraform.tfstate" \
    -backend-config="region=us-west-2" \
    -backend-config="dynamodb_table=ciforge-terraform-locks"
tofu state list
tofu output
```
