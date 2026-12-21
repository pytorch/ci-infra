"""Smoke tests for the hf-cache module.

Validates the deployed state: namespace, IRSA-annotated ServiceAccount, the
read-only rclone mount DaemonSet, and that the arc-runners job-pod template was
rendered with the /mnt/hf_cache mount.
"""

from __future__ import annotations

import pytest
from helpers import assert_daemonset_healthy, filter_daemonsets, run_kubectl

pytestmark = [pytest.mark.live]

NAMESPACE = "hf-cache"
MOUNT_DS = "hf-cache-mount"  # the CPU/catch-all tier; also the pod-spec fixture DS
MOUNT_SA = "hf-cache-mount"
IRSA_KEY = "eks.amazonaws.com/role-arn"
MOUNT_PATH = "/mnt/hf_cache"
# rclone Bidirectional-mounts the parent (not MOUNT_PATH) so a dead FUSE can't wedge
# container creation; the FUSE itself still lands at MOUNT_PATH.
MOUNT_PARENT = "/mnt"
GPU_COUNT_LABEL = "karpenter.k8s.aws/instance-gpu-count"
# rclone memory is tiered by GPU count; each tier is its own DaemonSet and reserves
# (request == limit). ds name -> (affinity op, gpu-count values, memory). Must match
# deploy.sh MOUNT_TIERS.
MOUNT_TIERS = {
    "hf-cache-mount": ("NotIn", {"1", "2", "4", "8"}, "640Mi"),
    "hf-cache-mount-gpu1": ("In", {"1"}, "640Mi"),
    "hf-cache-mount-gpu2": ("In", {"2"}, "1Gi"),
    "hf-cache-mount-gpu4": ("In", {"4"}, "2Gi"),
    "hf-cache-mount-gpu8": ("In", {"8"}, "4Gi"),
}
RUNNER_NODE_SELECTOR = {"workload-type": ["github-runner"]}


class TestHfCacheNamespace:
    def test_namespace_exists(self, all_namespaces: dict) -> None:
        names = [ns["metadata"]["name"] for ns in all_namespaces.get("items", [])]
        assert NAMESPACE in names, f"Namespace '{NAMESPACE}' not found — hf-cache not deployed."


class TestHfCacheServiceAccount:
    def test_mount_sa_exists(self) -> None:
        result = run_kubectl(["get", "serviceaccount", MOUNT_SA], namespace=NAMESPACE)
        assert result["metadata"]["name"] == MOUNT_SA

    def test_mount_sa_has_irsa_annotation(self) -> None:
        """IRSA annotation lets the rclone mount read S3."""
        result = run_kubectl(["get", "serviceaccount", MOUNT_SA], namespace=NAMESPACE)
        ann = result.get("metadata", {}).get("annotations", {})
        assert IRSA_KEY in ann, f"SA '{MOUNT_SA}' missing IRSA annotation '{IRSA_KEY}' — mount can't read S3."
        assert ann[IRSA_KEY].startswith("arn:aws:iam::"), f"IRSA annotation is not an IAM role ARN: {ann[IRSA_KEY]}"


class TestHfCacheMountDaemonSet:
    @pytest.fixture
    def mount_pod_spec(self, all_daemonsets: dict) -> dict:
        ds = filter_daemonsets(all_daemonsets, namespace=NAMESPACE, name=MOUNT_DS)
        assert ds, f"DaemonSet '{MOUNT_DS}' not found in {NAMESPACE}."
        return ds[0]["spec"]["template"]["spec"]

    def test_daemonset_ready(self, all_daemonsets: dict, all_nodes: dict) -> None:
        # The mount runs on the autoscaling github-runner pool, so a few pods are
        # always mid-init on freshly-scaled nodes. Tolerate ready/desired gaps that
        # are fully explained by unstable nodes (new/NotReady/cordoned/deleting) — but
        # still fail on pods stuck unready on stable nodes (a real mount break).
        assert_daemonset_healthy(
            all_daemonsets,
            all_nodes,
            NAMESPACE,
            name=MOUNT_DS,
            node_selector=RUNNER_NODE_SELECTOR,
        )

    def test_targets_runner_nodes(self, mount_pod_spec: dict) -> None:
        sel = mount_pod_spec.get("nodeSelector", {})
        assert sel.get("workload-type") == "github-runner", (
            "mount DaemonSet must target workload-type=github-runner nodes (where job pods land)."
        )

    def test_container_privileged(self, mount_pod_spec: dict) -> None:
        sc = mount_pod_spec["containers"][0].get("securityContext", {})
        assert sc.get("privileged") is True, "rclone container must be privileged (FUSE + Bidirectional propagation)."

    def test_mount_is_read_only(self, mount_pod_spec: dict) -> None:
        cmd = " ".join(mount_pod_spec["containers"][0].get("command", []))
        assert "--read-only" in cmd, "rclone mount must be --read-only — job pods must not write the shared cache."

    def test_gomemlimit_below_container_limit(self, mount_pod_spec: dict) -> None:
        """deploy.sh renders GOMEMLIMIT from the tier's memory limit (~90%, in Go's MiB
        format) so the Go GC caps the heap before the kernel OOM-kills the mount. It must be
        set and sit below the container limit (headroom for non-heap memory)."""
        rclone = mount_pod_spec["containers"][0]
        gomemlimit = next((e.get("value") for e in rclone.get("env", []) if e["name"] == "GOMEMLIMIT"), None)
        assert gomemlimit is not None, "rclone must set a literal GOMEMLIMIT env."
        assert gomemlimit.endswith("MiB"), f"GOMEMLIMIT must be Go MiB format (not k8s Mi); got {gomemlimit!r}."
        gml_mib = int(gomemlimit[:-3])

        limit = rclone.get("resources", {}).get("limits", {}).get("memory", "")
        limit_mib = int(limit[:-2]) * (1024 if limit.endswith("Gi") else 1)
        assert 0 < gml_mib < limit_mib, (
            f"GOMEMLIMIT ({gml_mib}MiB) must be >0 and below the container limit ({limit}) — "
            "a soft ceiling with headroom, not the hard cap."
        )

    def test_caps_tcp_receive_buffer(self, mount_pod_spec: dict) -> None:
        """Socket memory is charged to the container cgroup and is what OOM-kills the mount;
        rclone has no VFS read-concurrency cap, so the per-socket ceiling is bounded instead."""
        cmd = " ".join(mount_pod_spec["containers"][0].get("command", []))
        assert "/proc/sys/net/ipv4/tcp_rmem" in cmd, (
            "rclone must cap tcp_rmem in its own netns — socket buffers are what breach the limit."
        )
        assert not mount_pod_spec.get("hostNetwork"), (
            "the mount must not be hostNetwork: the tcp_rmem cap would then apply node-wide."
        )

    def test_hostpath_bidirectional(self, mount_pod_spec: dict) -> None:
        # rclone mounts the parent /mnt (not /mnt/hf_cache) so a dead FUSE can't block
        # container creation — see the self-heal rationale in mount-daemonset.yaml.tpl.
        mounts = mount_pod_spec["containers"][0].get("volumeMounts", [])
        parent = [m for m in mounts if m.get("mountPath") == MOUNT_PARENT]
        assert parent, f"rclone container must mount the parent {MOUNT_PARENT} (self-heal across a dead FUSE)."
        assert parent[0].get("mountPropagation") == "Bidirectional", (
            f"{MOUNT_PARENT} must use Bidirectional propagation so job pods see the FUSE mount."
        )
        assert not [m for m in mounts if m.get("mountPath") == MOUNT_PATH], (
            f"rclone must NOT mount {MOUNT_PATH} directly — a dead FUSE there wedges container creation."
        )
        host_vols = [v for v in mount_pod_spec.get("volumes", []) if v.get("hostPath", {}).get("path") == MOUNT_PARENT]
        assert host_vols, f"mount DaemonSet must hostPath-mount the parent {MOUNT_PARENT}."
        cmd = " ".join(mount_pod_spec["containers"][0].get("command", []))
        assert MOUNT_PATH in cmd, f"rclone command must mount the FUSE at {MOUNT_PATH}."

    def test_liveness_probe(self, mount_pod_spec: dict) -> None:
        probe = mount_pod_spec["containers"][0].get("livenessProbe")
        assert probe is not None, "rclone container needs a livenessProbe so a hung FUSE mount is restarted."

    def test_taint_remover_sidecar(self, mount_pod_spec: dict) -> None:
        """A taint-remover container clears the scheduling gate once the FUSE is up."""
        names = [c.get("name") for c in mount_pod_spec.get("containers", [])]
        assert "taint-remover" in names, (
            "mount DaemonSet must include the taint-remover container — without it the "
            "node-init.osdc.io/hf-cache startup taint is never cleared and runner pods never schedule."
        )

    def test_taint_remover_unprivileged(self, mount_pod_spec: dict) -> None:
        """taint-remover must NOT be privileged — it waits on rclone's sentinel file, not the host."""
        tr = next(c for c in mount_pod_spec["containers"] if c.get("name") == "taint-remover")
        sc = tr.get("securityContext", {})
        assert sc.get("privileged") is not True, (
            "taint-remover must not be privileged (sentinel handshake, no host access)."
        )
        assert sc.get("allowPrivilegeEscalation") is False, "taint-remover must set allowPrivilegeEscalation: false."
        assert "ALL" in (sc.get("capabilities", {}).get("drop") or []), "taint-remover must drop all capabilities."

    def test_hostpid_enabled(self, mount_pod_spec: dict) -> None:
        """hostPID is required by the prepare-host-mount init (nsenter -t 1 into the host)."""
        assert mount_pod_spec.get("hostPID") is True, (
            "mount DaemonSet needs hostPID for the prepare-host-mount init's nsenter into the host."
        )

    def test_prepare_host_mount_init(self, mount_pod_spec: dict) -> None:
        """An init container must make /mnt/hf_cache an rshared host mount point.

        Without it the rclone Bidirectional FUSE has no shared host peer and never
        propagates to job pods (they see an empty dir).
        """
        inits = mount_pod_spec.get("initContainers", [])
        prep = [c for c in inits if c.get("name") == "prepare-host-mount"]
        assert prep, "mount DaemonSet must run the prepare-host-mount initContainer (rshared host mount point)."
        cmd = " ".join(prep[0].get("command", []))
        assert "make-rshared" in cmd, "prepare-host-mount must make /mnt/hf_cache rshared on the host."
        assert prep[0].get("securityContext", {}).get("privileged") is True, (
            "prepare-host-mount must be privileged to nsenter the host and mount."
        )

    def test_taint_remover_lib_volume(self, mount_pod_spec: dict) -> None:
        vols = mount_pod_spec.get("volumes", [])
        lib = [v for v in vols if v.get("configMap", {}).get("name") == "node-taint-remover-lib"]
        assert lib, "mount DaemonSet must mount the node-taint-remover-lib ConfigMap for the taint-remover."


def _gpu_affinity_op(pod_spec: dict) -> tuple[str, set]:
    """Return (operator, values) of the instance-gpu-count node-affinity requirement."""
    terms = (
        pod_spec.get("affinity", {})
        .get("nodeAffinity", {})
        .get("requiredDuringSchedulingIgnoredDuringExecution", {})
        .get("nodeSelectorTerms", [])
    )
    for term in terms:
        for expr in term.get("matchExpressions", []):
            if expr.get("key") == GPU_COUNT_LABEL:
                return expr.get("operator", ""), set(expr.get("values", []))
    return "", set()


class TestHfCacheGpuTiers:
    """The mount is rendered as one DaemonSet per gpu-count tier, memory scaled to
    concurrency and reserved (request == limit). Tiers are mutually exclusive (via the
    instance-gpu-count affinity) so exactly one rclone mount runs per node.
    """

    def _pod_spec(self, all_daemonsets: dict, name: str) -> dict:
        ds = filter_daemonsets(all_daemonsets, namespace=NAMESPACE, name=name)
        assert ds, f"DaemonSet '{name}' not found in {NAMESPACE}."
        return ds[0]["spec"]["template"]["spec"]

    def _rclone_res(self, pod_spec: dict) -> tuple[str, str]:
        rclone = next(c for c in pod_spec["containers"] if c.get("name") == "rclone")
        res = rclone.get("resources", {})
        return res.get("requests", {}).get("memory", ""), res.get("limits", {}).get("memory", "")

    @pytest.mark.parametrize(
        ("ds_name", "op", "values", "mem"),
        [(name, *spec) for name, spec in MOUNT_TIERS.items()],
    )
    def test_tier_affinity_and_reserved_memory(
        self, all_daemonsets: dict, ds_name: str, op: str, values: set, mem: str
    ) -> None:
        pod_spec = self._pod_spec(all_daemonsets, ds_name)
        aff_op, aff_values = _gpu_affinity_op(pod_spec)
        assert aff_op == op, f"{ds_name}: expected affinity op {op!r}, got {aff_op!r}."
        assert aff_values == values, f"{ds_name}: expected gpu-count values {values}, got {aff_values}."
        req, lim = self._rclone_res(pod_spec)
        assert lim == mem, f"{ds_name}: expected rclone memory limit {mem}, got {lim}."
        assert req == lim, f"{ds_name}: request must == limit to reserve memory; got {req} vs {lim}."


SANDBOX_FLEET_EXPR = {"key": "node-fleet", "operator": "NotIn", "values": ["ai-sandbox"]}


class TestHfCacheSandboxFleet:
    """Agent sandbox nodes get no mount: their task pods never use it, and their nodepool
    skips the node-init.osdc.io/hf-cache taint (nodepools generate_nodepools.py,
    STARTUP_TAINTS) that only the mount removes. deploy.sh renders the node-fleet term only
    on clusters with that fleet, so elsewhere the pod template is unchanged."""

    @pytest.mark.parametrize("ds_name", sorted(MOUNT_TIERS))
    def test_mount_skips_the_sandbox_fleet_only_where_it_exists(
        self, all_daemonsets: dict, enabled_modules: list[str], ds_name: str
    ) -> None:
        ds = filter_daemonsets(all_daemonsets, namespace=NAMESPACE, name=ds_name)
        assert ds, f"DaemonSet '{ds_name}' not found in {NAMESPACE}."
        terms = (
            ds[0]["spec"]["template"]["spec"]
            .get("affinity", {})
            .get("nodeAffinity", {})
            .get("requiredDuringSchedulingIgnoredDuringExecution", {})
            .get("nodeSelectorTerms", [])
        )
        excluded = all(SANDBOX_FLEET_EXPR in t.get("matchExpressions", []) for t in terms) and bool(terms)
        has_fleet = "nodepools-agent-sandbox" in enabled_modules
        assert excluded == has_fleet, (
            f"{ds_name}: node-fleet NotIn [ai-sandbox] is {'present' if excluded else 'absent'}, but this cluster "
            f"{'runs' if has_fleet else 'does not run'} nodepools-agent-sandbox."
        )


HF_CACHE_TAINT = "node-init.osdc.io/hf-cache"
RUNNER_FLEET = "c7i-runner"


def _excluded_fleets(ds: dict) -> set[str]:
    """node-fleet values a mount DaemonSet's affinity excludes (NotIn, in every term)."""
    terms = (
        ds["spec"]["template"]["spec"]
        .get("affinity", {})
        .get("nodeAffinity", {})
        .get("requiredDuringSchedulingIgnoredDuringExecution", {})
        .get("nodeSelectorTerms", [])
    )
    per_term = [
        {
            v
            for e in t.get("matchExpressions", [])
            if e.get("key") == "node-fleet" and e.get("operator") == "NotIn"
            for v in e.get("values", [])
        }
        for t in terms
    ]
    return set.intersection(*per_term) if per_term else set()


def _tainted_fleets(all_nodepools: dict) -> set[str]:
    """node-fleet of every live NodePool whose nodes start with the hf-cache taint."""
    fleets = set()
    for np in all_nodepools.get("items", []):
        tmpl = np.get("spec", {}).get("template", {})
        keys = {t.get("key") for t in tmpl.get("spec", {}).get("startupTaints", []) or []}
        if HF_CACHE_TAINT in keys:
            fleets.add(tmpl.get("metadata", {}).get("labels", {}).get("node-fleet", ""))
    return fleets


class TestHfCacheTaintMountLockstep:
    """Every node that starts with the hf-cache taint must get a mount, the only thing that
    removes it; otherwise the node stays tainted and nothing schedules there. The mount
    excludes the runner-pod fleet (c7i-runner) only once its NodePools stopped carrying the
    taint (deploy.sh checks the live NodePools before rendering the exclusion)."""

    @pytest.mark.parametrize("ds_name", sorted(MOUNT_TIERS))
    def test_no_tainted_fleet_is_excluded_from_the_mount(
        self, all_daemonsets: dict, all_nodepools: dict, ds_name: str
    ) -> None:
        ds = filter_daemonsets(all_daemonsets, namespace=NAMESPACE, name=ds_name)
        assert ds, f"DaemonSet '{ds_name}' not found in {NAMESPACE}."
        stranded = _excluded_fleets(ds[0]) & _tainted_fleets(all_nodepools)
        assert not stranded, (
            f"{ds_name} excludes fleet(s) {sorted(stranded)} whose NodePools still carry {HF_CACHE_TAINT}: "
            "new nodes there keep a taint nothing removes. Deploy nodepools, then re-deploy hf-cache."
        )

    def test_runner_pod_fleet_gets_no_taint(self, all_nodepools: dict) -> None:
        """generate_nodepools.py skips the hf-cache taint on c7i-runner (runner pods never mount
        the cache). A tainted c7i-runner NodePool means nodepools wasn't re-deployed yet."""
        assert RUNNER_FLEET not in _tainted_fleets(all_nodepools), (
            f"{RUNNER_FLEET} NodePools still carry {HF_CACHE_TAINT}; re-deploy the nodepools module."
        )


class TestHfCacheTaintGate:
    """The startup-taint gate: lib ConfigMap + RBAC must exist so the taint is removable."""

    def test_taint_remover_lib_configmap_exists(self) -> None:
        result = run_kubectl(["get", "configmap", "node-taint-remover-lib"], namespace=NAMESPACE)
        assert "taint_remover.py" in result.get("data", {}), (
            "node-taint-remover-lib ConfigMap in hf-cache ns missing taint_remover.py — deploy.sh did not render it."
        )

    def test_taint_remover_rbac(self) -> None:
        """The hf-cache-mount SA needs get/patch on nodes to clear its taint."""
        role = run_kubectl(["get", "clusterrole", "hf-cache-taint-remover"])
        verbs = {v for rule in role.get("rules", []) for v in rule.get("verbs", [])}
        assert {"get", "patch"} <= verbs, (
            f"hf-cache-taint-remover ClusterRole must allow get+patch on nodes, got {verbs}"
        )
        binding = run_kubectl(["get", "clusterrolebinding", "hf-cache-taint-remover"])
        subjects = [(s.get("kind"), s.get("name"), s.get("namespace")) for s in binding.get("subjects", [])]
        assert ("ServiceAccount", MOUNT_SA, NAMESPACE) in subjects, (
            f"hf-cache-taint-remover binding must bind SA {MOUNT_SA}/{NAMESPACE}, got {subjects}"
        )


class TestHfCacheRunnerWiring:
    """The arc-runners job-pod template must carry the /mnt/hf_cache mount when hf-cache is enabled."""

    def test_job_pod_template_mounts_cache(self, enabled_modules: list[str]) -> None:
        if "arc-runners" not in enabled_modules:
            pytest.skip("arc-runners not enabled — no job-pod template to check")
        cms = run_kubectl(["get", "configmap"], namespace="arc-runners")
        hooks = [c for c in cms.get("items", []) if c["metadata"]["name"].startswith("arc-runner-hook-")]
        assert hooks, "No arc-runner-hook-* ConfigMaps in arc-runners — runners not generated?"
        wired = [c for c in hooks if MOUNT_PATH in c.get("data", {}).get("job-pod.yaml", "")]
        assert wired, (
            f"No arc-runner-hook job-pod.yaml mounts {MOUNT_PATH} — the BEGIN_HF_CACHE block was not rendered. "
            "Re-deploy arc-runners after enabling hf-cache."
        )
