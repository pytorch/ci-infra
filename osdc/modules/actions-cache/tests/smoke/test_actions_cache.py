"""Smoke tests for the actions-cache module.

Validates the deployed state: namespace, IRSA-annotated fetcher ServiceAccount, the sync
scripts ConfigMap in arc-runners, the digest-pinned fetcher Deployment, its Service and
NetworkPolicy, that the fetcher has published a verified archive of every configured
entry, and that the runner pods of every AutoscalingRunnerSet carry the cache wiring.
"""

from __future__ import annotations

import json
import re
import time
from urllib.parse import urlsplit

import pytest
from fetcher_specs import BRANCH, PIN, RELEASES, SHA_RE, EntrySpec, newest_releases
from helpers import assert_deployment_ready, filter_deployments, filter_services, run_kubectl

pytestmark = [pytest.mark.live]

NAMESPACE = "actions-cache"
RUNNER_NAMESPACE = "arc-runners"
FETCHER = "actions-cache-fetcher"
FETCHER_LABELS = {"app.kubernetes.io/name": FETCHER}
IRSA_KEY = "eks.amazonaws.com/role-arn"
SYNC_CONFIGMAP = "actions-cache-sync-script"
MODULE_LABEL = ("osdc.io/module", "actions-cache")
PORT = 8080
IMAGE_RE = re.compile(r"^harbor:30002/osdc/actions-cache-fetcher:[0-9a-f]{12}@sha256:[0-9a-f]{64}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

INIT_CONTAINER = "actions-cache-sync"
INIT_IMAGE = "public.ecr.aws/docker/library/python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14"
CACHE_DIR = "/mnt/actions-cache"
VIEW_DIR = "/opt/actions-cache-view"
ARCHIVE_CACHE_ENV = "ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE"
SYMLINK_ENV = "ACTIONS_RUNNER_SYMLINK_CACHED_ACTIONS"
RUNNER_CONTAINER = "runner"

STATE_TIMEOUT_SECONDS = 120
STATE_POLL_SECONDS = 5

# Runs inside the fetcher container (python3 is in its image): the endpoints answer on
# the pod's own loopback, whatever the NetworkPolicy admits from outside.
PROBE_SCRIPT = """
import json, urllib.error, urllib.request
out = {}
for path in ("/healthz", "/readyz", "/v1/state"):
    try:
        with urllib.request.urlopen("http://[::1]:8080" + path, timeout=10) as r:
            out[path] = [r.status, r.read().decode()]
    except urllib.error.HTTPError as e:
        out[path] = [e.code, e.read().decode()]
print(json.dumps(out))
"""


class TestActionsCacheNamespace:
    def test_namespace_exists(self, all_namespaces: dict) -> None:
        names = [ns["metadata"]["name"] for ns in all_namespaces.get("items", [])]
        assert NAMESPACE in names, f"Namespace '{NAMESPACE}' not found — actions-cache not deployed."


class TestActionsCacheServiceAccount:
    def test_fetcher_sa_has_irsa_annotation(self) -> None:
        sa = run_kubectl(["get", "serviceaccount", FETCHER], namespace=NAMESPACE)
        ann = sa.get("metadata", {}).get("annotations", {})
        assert IRSA_KEY in ann, f"SA '{FETCHER}' missing IRSA annotation '{IRSA_KEY}' — the fetcher can't write S3."
        assert re.fullmatch(r"arn:aws:iam::\d{12}:role/.+-actions-cache-fetcher", ann[IRSA_KEY]), (
            f"IRSA annotation is not the fetcher role ARN: {ann[IRSA_KEY]}"
        )


class TestActionsCacheSyncConfigMap:
    def test_sync_scripts_configmap(self) -> None:
        cm = run_kubectl(["get", "configmap", SYNC_CONFIGMAP], namespace=RUNNER_NAMESPACE)
        for script in ("sync.py", "fetcher_specs.py"):
            assert cm.get("data", {}).get(script, "").strip(), (
                f"ConfigMap {RUNNER_NAMESPACE}/{SYNC_CONFIGMAP} has no {script} — re-run deploy-module actions-cache."
            )
        labels = cm["metadata"].get("labels", {})
        assert labels.get(MODULE_LABEL[0]) == MODULE_LABEL[1], (
            f"{SYNC_CONFIGMAP} must carry {MODULE_LABEL[0]}={MODULE_LABEL[1]} so remove-module deletes it."
        )


class TestActionsCacheFetcherDeployment:
    @pytest.fixture
    def pod_spec(self, all_deployments: dict) -> dict:
        deploys = filter_deployments(all_deployments, namespace=NAMESPACE, name=FETCHER)
        assert deploys, f"Deployment '{FETCHER}' not found in {NAMESPACE}."
        return deploys[0]["spec"]["template"]["spec"]

    def test_deployment_ready(self, all_deployments: dict) -> None:
        assert_deployment_ready(all_deployments, NAMESPACE, FETCHER)

    def test_image_is_digest_pinned(self, pod_spec: dict) -> None:
        image = pod_spec["containers"][0]["image"]
        assert IMAGE_RE.match(image), f"fetcher image must be harbor:30002/...:<tag>@sha256:<digest>, got {image!r}"

    def test_runs_on_base_nodes(self, pod_spec: dict) -> None:
        assert pod_spec.get("nodeSelector", {}).get("role") == "base-infrastructure", (
            "the fetcher holds the bucket's only write role: it must run on the base nodes."
        )

    def test_container_is_locked_down(self, pod_spec: dict) -> None:
        sc = pod_spec["containers"][0].get("securityContext", {})
        assert sc.get("readOnlyRootFilesystem") is True
        assert sc.get("allowPrivilegeEscalation") is False
        assert sc.get("runAsNonRoot") is True
        assert "ALL" in (sc.get("capabilities", {}).get("drop") or [])

    def test_service(self, all_services: dict) -> None:
        svcs = filter_services(all_services, namespace=NAMESPACE, name=FETCHER)
        assert svcs, f"Service '{FETCHER}' not found in {NAMESPACE}."
        spec = svcs[0]["spec"]
        assert spec.get("type") == "ClusterIP"
        assert spec.get("selector") == FETCHER_LABELS
        assert [p.get("port") for p in spec.get("ports", [])] == [PORT]


class TestActionsCacheNetworkPolicy:
    def test_ingress_only_from_runner_pods_on_8080(self) -> None:
        np = run_kubectl(["get", "networkpolicy", "actions-cache-fetcher-ingress"], namespace=NAMESPACE)
        spec = np["spec"]
        assert spec["podSelector"].get("matchLabels") == FETCHER_LABELS
        assert spec.get("policyTypes") == ["Ingress"]
        rules = spec.get("ingress", [])
        assert len(rules) == 1, f"expected one ingress rule, got {rules}"
        assert rules[0].get("ports") == [{"protocol": "TCP", "port": PORT}]
        peers = rules[0].get("from", [])
        assert len(peers) == 1, f"expected one peer (namespace AND pod labels), got {peers}"
        ns_labels = peers[0].get("namespaceSelector", {}).get("matchLabels", {})
        assert ns_labels == {"kubernetes.io/metadata.name": RUNNER_NAMESPACE}
        assert peers[0].get("podSelector", {}).get("matchLabels") == {"actions-ephemeral-runner": "True"}


def _fetcher_pod() -> str:
    pods = run_kubectl(["get", "pods", "-l", f"app.kubernetes.io/name={FETCHER}"], namespace=NAMESPACE)
    running = [
        p["metadata"]["name"]
        for p in pods.get("items", [])
        if p.get("status", {}).get("phase") == "Running" and not p["metadata"].get("deletionTimestamp")
    ]
    assert running, f"no Running {FETCHER} pod in {NAMESPACE}."
    return running[0]


def _probe(pod: str) -> dict:
    out = run_kubectl(
        ["exec", pod, "-c", "fetcher", "--", "python3", "-c", PROBE_SCRIPT],
        namespace=NAMESPACE,
        json_output=False,
    )
    return json.loads(out)


def _published_specs(entry: EntrySpec, state: dict) -> list[EntrySpec]:
    """What `/v1/state` must hold for *entry*: itself, or the release branches its glob selects."""
    if entry.kind != RELEASES:
        return [entry]
    branches = [e.get("branch") or "" for e in state.values() if e.get("repo") == entry.repo]
    releases = newest_releases(branches, entry.limit)
    assert releases, f"{entry.id}: no release branch in /v1/state (has {sorted(state)})"
    return [EntrySpec(entry.repo, BRANCH, branch=branch) for branch in releases]


def _check_entry(spec: EntrySpec, state: dict, bucket: str, region: str) -> None:
    name, key = spec.id, spec.repo_key
    assert name in state, f"{name} missing from /v1/state (has {sorted(state)})"
    entry = state[name]
    assert entry.get("id") == name
    assert entry.get("kind") == spec.kind
    assert entry.get("repo") == spec.repo
    assert entry.get("repo_key") == key
    assert entry.get("branch") == (spec.branch or None)
    assert SHA_RE.fullmatch(entry.get("sha") or ""), f"{name}: sha {entry.get('sha')!r} is not 40 hex"
    assert SHA_RE.fullmatch(entry.get("published_sha") or ""), f"{name}: published_sha is not 40 hex"
    if spec.kind == PIN:
        assert entry["sha"] == spec.sha, f"{name}: sha {entry['sha']} is not the pinned one"
    assert SHA256_RE.match(entry.get("sha256") or ""), f"{name}: sha256 is not 64 hex"
    assert entry.get("ready") is True, (
        f"{name}: not ready (sha {entry.get('sha')}, published {entry.get('published_sha')})"
    )
    assert entry["published_sha"] == entry["sha"], f"{name}: ready but published_sha != sha"
    assert isinstance(entry.get("size_bytes"), int)
    assert entry["size_bytes"] > 0
    assert entry.get("s3_key") == f"{key}/{entry['published_sha']}.tar.gz"
    url = urlsplit(entry.get("url") or "")
    assert url.scheme == "https", f"{name}: url scheme {url.scheme!r}"
    assert url.hostname == f"{bucket}.s3.{region}.amazonaws.com", f"{name}: url host {url.hostname!r}"
    assert url.path == f"/{entry['s3_key']}", f"{name}: url path {url.path!r}"


class TestActionsCacheFetcherState:
    def test_every_entry_has_a_verified_archive(
        self, actions_cache_bucket: str, actions_cache_region: str, actions_cache_entries: tuple[EntrySpec, ...]
    ) -> None:
        """Poll the fetcher's own endpoints until each configured entry is published, and nothing else."""
        pod = _fetcher_pod()
        deadline = time.monotonic() + STATE_TIMEOUT_SECONDS
        while True:
            try:
                result = _probe(pod)
                assert result["/healthz"][0] == 200, f"/healthz: {result['/healthz']}"
                assert result["/readyz"][0] == 200, f"/readyz: {result['/readyz']}"
                assert result["/v1/state"][0] == 200, f"/v1/state: {result['/v1/state']}"
                state = json.loads(result["/v1/state"][1])
                assert state.get("bucket") == actions_cache_bucket
                assert state.get("region") == actions_cache_region
                entries = state.get("entries", {})
                specs = {spec for entry in actions_cache_entries for spec in _published_specs(entry, entries)}
                for spec in specs:
                    _check_entry(spec, entries, actions_cache_bucket, actions_cache_region)
                assert entries.keys() == {spec.id for spec in specs}, "/v1/state holds entries nothing selects"
                return
            except AssertionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(STATE_POLL_SECONDS)


def _env(container: dict) -> dict:
    return {e["name"]: e.get("value") for e in container.get("env", []) or []}


class TestActionsCacheRunnerWiring:
    """Every runner pod template must sync the cache and point the runner at the view."""

    @pytest.fixture
    def runner_sets(self, all_namespaces: dict) -> list[dict]:
        names = [ns["metadata"]["name"] for ns in all_namespaces.get("items", [])]
        if RUNNER_NAMESPACE not in names:
            pytest.skip(f"no {RUNNER_NAMESPACE} namespace — no runners to check")
        sets = run_kubectl(["get", "autoscalingrunnersets.actions.github.com"], namespace=RUNNER_NAMESPACE)
        items = sets.get("items", [])
        if not items:
            pytest.skip(f"no AutoscalingRunnerSets in {RUNNER_NAMESPACE}")
        return items

    def test_runner_pods_carry_the_cache(self, runner_sets: list[dict]) -> None:
        problems: list[str] = []
        for ars in runner_sets:
            name = ars["metadata"]["name"]
            spec = ars["spec"]["template"]["spec"]
            inits = {c["name"]: c for c in spec.get("initContainers", []) or []}
            init = inits.get(INIT_CONTAINER)
            if init is None:
                problems.append(f"{name}: no {INIT_CONTAINER} init container")
            elif init.get("image") != INIT_IMAGE:
                problems.append(f"{name}: {INIT_CONTAINER} image {init.get('image')!r}")
            runner = next((c for c in spec.get("containers", []) if c["name"] == RUNNER_CONTAINER), None)
            if runner is None:
                problems.append(f"{name}: no {RUNNER_CONTAINER} container")
                continue
            env = _env(runner)
            if env.get(ARCHIVE_CACHE_ENV) != VIEW_DIR:
                problems.append(f"{name}: {ARCHIVE_CACHE_ENV}={env.get(ARCHIVE_CACHE_ENV)!r}")
            if SYMLINK_ENV in env:
                problems.append(f"{name}: sets {SYMLINK_ENV}")
            mounts = {m["mountPath"]: m for m in runner.get("volumeMounts", []) or []}
            for path in (CACHE_DIR, VIEW_DIR):
                if path not in mounts:
                    problems.append(f"{name}: runner does not mount {path}")
                elif mounts[path].get("readOnly") is not True:
                    problems.append(f"{name}: runner mounts {path} read-write")
        assert not problems, (
            "Runner sets without the actions-cache wiring (redeploy every arc-runners* module):\n  "
            + "\n  ".join(problems)
        )
