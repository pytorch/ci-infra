"""Smoke tests for Windows GPU support (process-isolated CUDA)."""

import time

import pytest
from helpers import run_kubectl

# All tests here share one CUDA job via the module-scoped windows_gpu_node
# fixture. Under xdist each worker runs its own copy of that fixture, and each
# copy deletes and re-applies the same job, so spreading the tests across
# workers makes them delete each other's job. Keep them on one worker; `just
# smoke` runs with --dist loadgroup so this group is honoured.
pytestmark = [pytest.mark.live, pytest.mark.xdist_group("windows-gpu")]

GPU_RESOURCE = "directx.microsoft.com/display"
DEVICE_PLUGIN_DS = "device-plugin-wddm"
SMOKE_JOB = "windows-cuda-smoke-test"
KUBE_SYSTEM = "kube-system"

# The windows-gpu NodePool scales to zero when idle, so a normal cluster has no
# GPU node to inspect and these tests must *provision* one rather than skip.
# Cold start is ~8-10 min (Windows boot) plus multi-GB image pulls before the
# device plugin registers the directx resource, so the waits are generous.
PROVISION_TIMEOUT = 1200  # 20 min for Karpenter + Windows cold start
JOB_TIMEOUT = 900  # 15 min for the CUDA job after the node is ready
POLL_INTERVAL = 15


def _windows_nodes(all_nodes):
    return [n for n in all_nodes["items"] if n["metadata"]["labels"].get("kubernetes.io/os") == "windows"]


def _windows_gpu_nodes(all_nodes):
    return [n for n in _windows_nodes(all_nodes) if n["status"].get("capacity", {}).get(GPU_RESOURCE, "0") != "0"]


@pytest.fixture(scope="module")
def windows_gpu_node(upstream_dir):
    """Provision a Windows GPU node and hand back its name(s).

    Applying the CUDA smoke job (it requests one directx device and tolerates
    the windows taint) is what triggers Karpenter to bring up the node — there
    is nothing to inspect until something asks for the GPU. We wait for the real
    Node object to advertise the directx resource: that capacity only appears
    once the device plugin has run on the node, so it doubles as proof the
    plugin works. The job is left running for the CUDA assertion below and
    cleaned up afterwards.
    """
    manifest = upstream_dir / "modules/nodepools-windows/tests/smoke/windows-cuda-smoke-test.yaml"
    run_kubectl(["delete", "job", SMOKE_JOB, "--ignore-not-found"], json_output=False)
    run_kubectl(["apply", "-f", str(manifest)], json_output=False)

    try:
        deadline = time.time() + PROVISION_TIMEOUT
        while time.time() < deadline:
            nodes = _windows_gpu_nodes(run_kubectl(["get", "nodes", "-l", "kubernetes.io/os=windows"]))
            if nodes:
                yield nodes
                return
            time.sleep(POLL_INTERVAL)
        pytest.fail(
            f"no Windows node registered {GPU_RESOURCE} within {PROVISION_TIMEOUT}s "
            "(did Karpenter provision the windows-gpu node, and did the device plugin run?)"
        )
    finally:
        run_kubectl(["delete", "job", SMOKE_JOB, "--ignore-not-found"], json_output=False)


class TestWindowsGPU:
    def test_device_plugin_daemonset_exists(self, all_daemonsets):
        names = {d["metadata"]["name"] for d in all_daemonsets["items"]}
        assert DEVICE_PLUGIN_DS in names, f"{DEVICE_PLUGIN_DS} DaemonSet not deployed"

    def test_device_plugin_running_on_windows_node(self, windows_gpu_node):
        node_names = {n["metadata"]["name"] for n in windows_gpu_node}
        pods = run_kubectl(["get", "pods", "-n", KUBE_SYSTEM, "-l", f"app={DEVICE_PLUGIN_DS}"])
        running = any(
            p["spec"].get("nodeName") in node_names and p["status"].get("phase") == "Running" for p in pods["items"]
        )
        assert running, f"{DEVICE_PLUGIN_DS} pod not Running on a provisioned Windows GPU node"

    def test_gpu_resource_registered(self, windows_gpu_node):
        for node in windows_gpu_node:
            assert node["status"]["capacity"].get(GPU_RESOURCE, "0") != "0", (
                f"{GPU_RESOURCE} not registered on node {node['metadata']['name']}"
            )

    def test_cuda_smoke_passes(self, windows_gpu_node):
        # The fixture already applied the job that provisioned the node; wait for
        # it to finish and confirm CUDA reached the host GPU.
        run_kubectl(
            ["wait", "--for=condition=complete", f"job/{SMOKE_JOB}", f"--timeout={JOB_TIMEOUT}s"],
            json_output=False,
            timeout=JOB_TIMEOUT + 10,
        )
        logs = run_kubectl(["logs", f"job/{SMOKE_JOB}"], json_output=False)
        assert "Result = PASS" in logs, f"CUDA smoke test did not pass:\n{logs}"
