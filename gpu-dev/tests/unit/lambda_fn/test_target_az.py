"""Unit tests for reservation_processor.get_target_az_for_reservation.

CPU types have no GPU resource, so every node reports 0 free GPUs. The disk
path must get an AZ but no hostname pin; otherwise the pod is pinned to the
alphabetically first node even when it is busy, and neither the scheduler nor
the cluster-autoscaler can place it elsewhere.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


def _node(name, az, *, gpus=None, ready=True):
    allocatable = {"cpu": "32", "memory": "64Gi"}
    if gpus is not None:
        allocatable["nvidia.com/gpu"] = str(gpus)
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name, labels={"topology.kubernetes.io/zone": az}),
        spec=SimpleNamespace(unschedulable=False),
        status=SimpleNamespace(
            conditions=[SimpleNamespace(type="Ready", status="True" if ready else "False")],
            allocatable=allocatable,
        ),
    )


def _run(lambda_index, nodes, gpu_type, gpus):
    v1 = MagicMock()
    v1.list_node.return_value = SimpleNamespace(items=nodes)
    v1.list_pod_for_all_namespaces.return_value = SimpleNamespace(items=[])
    with patch.object(lambda_index, "get_k8s_client", return_value=MagicMock()), \
         patch.object(lambda_index.client, "CoreV1Api", return_value=v1):
        return lambda_index.get_target_az_for_reservation(gpu_type, gpus)


def test_cpu_type_returns_az_without_node_pin(lambda_index):
    nodes = [_node("ip-10-0-10-157", "us-east-2a"), _node("ip-10-0-9-87", "us-east-2a")]
    assert _run(lambda_index, nodes, "cpu-x86", 0) == ("us-east-2a", None)


def test_cpu_type_picks_az_with_most_ready_nodes(lambda_index):
    nodes = [
        _node("a1", "us-east-2a"),
        _node("b1", "us-east-2b"),
        _node("b2", "us-east-2b"),
        _node("b3", "us-east-2b", ready=False),
    ]
    assert _run(lambda_index, nodes, "cpu-arm", 0) == ("us-east-2b", None)


def test_gpu_type_still_binpacks_to_a_node(lambda_index):
    nodes = [_node("n1", "us-east-2c", gpus=8), _node("n2", "us-east-2c", gpus=8)]
    az, node = _run(lambda_index, nodes, "h100", 1)
    assert az == "us-east-2c"
    assert node == "n1"
