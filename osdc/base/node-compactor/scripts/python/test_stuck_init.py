"""Unit tests for reclaiming nodes that never finish node-init."""

import time
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import httpx
import pytest
from lightkube import ApiError
from lightkube.generic_resource import Generic
from lightkube.models.core_v1 import PodStatus
from lightkube.models.meta_v1 import ObjectMeta, OwnerReference
from lightkube.resources.core_v1 import Pod
from models import Config
from stuck_init import NodeClaim, find_stuck_nodeclaims, reclaim_stuck_nodes

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
POOLS = {"g6-4xlarge"}


def make_config(**overrides) -> Config:
    defaults = {
        "interval": 20,
        "max_uptime_hours": 48,
        "nodepool_label": "osdc.io/node-compactor",
        "taint_key": "node-compactor.osdc.io/consolidating",
        "min_nodes": 1,
        "dry_run": False,
        "taint_cooldown": 300,
        "min_node_age": 900,
        "fleet_cooldown": 900,
        "taint_rate": 1.0,
        "spare_capacity_nodes": 0,
        "spare_capacity_ratio": 0.0,
        "spare_capacity_threshold": 0.4,
        "capacity_reservation_nodes": 0,
        "peak_window_seconds": 2700,
        "pending_pod_max_age_seconds": 14400,
        "pending_pod_min_age_seconds": 0,
        "stuck_init_max_age": 1800,
        "stuck_init_max_per_hour": 10,
    }
    defaults.update(overrides)
    return Config(**defaults)


def make_nodeclaim(
    name: str,
    node: str | None = None,
    pool: str = "g6-4xlarge",
    age_minutes: int = 60,
    registered: str = "True",
    initialized: str = "False",
    deleting: bool = False,
) -> Generic:
    meta = ObjectMeta(
        name=name,
        labels={"karpenter.sh/nodepool": pool},
        creationTimestamp=NOW - timedelta(minutes=age_minutes),
        deletionTimestamp=NOW if deleting else None,
    )
    conditions = [
        {"type": "Registered", "status": registered},
        {"type": "Initialized", "status": initialized, "reason": "StartupTaintsExist"},
    ]
    return Generic(metadata=meta, status={"nodeName": node or f"node-{name}", "conditions": conditions})


def make_pod(name: str, daemonset: bool = False, phase: str = "Running") -> Pod:
    owners = [OwnerReference(apiVersion="apps/v1", kind="DaemonSet", name="ds", uid="u")] if daemonset else None
    return Pod(metadata=ObjectMeta(name=name, ownerReferences=owners), status=PodStatus(phase=phase))


def make_client(nodeclaims, pods_by_node: dict[str, list[Pod]] | None = None) -> MagicMock:
    pods_by_node = pods_by_node or {}
    client = MagicMock()

    def list_side_effect(resource, **kwargs):
        if resource is NodeClaim:
            return iter(nodeclaims)
        if resource is Pod:
            return iter(pods_by_node.get(kwargs["fields"]["spec.nodeName"], []))
        raise AssertionError(f"unexpected list of {resource}")

    client.list.side_effect = list_side_effect
    return client


def api_error(code: int) -> ApiError:
    resp = httpx.Response(code, json={"code": code, "message": "x"}, request=httpx.Request("DELETE", "http://k"))
    return ApiError(response=resp)


class TestFindStuckNodeclaims:
    def test_registered_but_not_initialized_past_deadline(self):
        stuck = find_stuck_nodeclaims([make_nodeclaim("a", node="n1")], POOLS, 1800, NOW)
        assert stuck == [("a", "n1", "g6-4xlarge")]

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"age_minutes": 10},  # still inside the warm-up window
            {"initialized": "True"},  # healthy
            {"registered": "False"},  # never joined: registration TTL handles it
            {"pool": "buildkit-amd64"},  # not a compactor-managed pool
            {"deleting": True},  # already being terminated
        ],
    )
    def test_skipped(self, kwargs):
        assert find_stuck_nodeclaims([make_nodeclaim("a", **kwargs)], POOLS, 1800, NOW) == []


class TestReclaimStuckNodes:
    def test_deletes_stuck_nodeclaim(self):
        client = make_client([make_nodeclaim("a", node="n1"), make_nodeclaim("b", initialized="True")])
        assert reclaim_stuck_nodes(client, make_config(), POOLS, [], now=NOW) == 1
        client.delete.assert_called_once_with(NodeClaim, "a")

    def test_daemonset_and_finished_pods_do_not_block(self):
        pods = {"n1": [make_pod("ds", daemonset=True), make_pod("done", phase="Succeeded")]}
        client = make_client([make_nodeclaim("a", node="n1")], pods)
        assert reclaim_stuck_nodes(client, make_config(), POOLS, [], now=NOW) == 1

    def test_workload_pod_blocks(self):
        client = make_client([make_nodeclaim("a", node="n1")], {"n1": [make_pod("job")]})
        assert reclaim_stuck_nodes(client, make_config(), POOLS, [], now=NOW) == 0
        client.delete.assert_not_called()

    def test_dry_run_does_not_delete(self):
        client = make_client([make_nodeclaim("a")])
        assert reclaim_stuck_nodes(client, make_config(dry_run=True), POOLS, [], now=NOW) == 1
        client.delete.assert_not_called()

    def test_disabled(self):
        client = make_client([make_nodeclaim("a")])
        assert reclaim_stuck_nodes(client, make_config(stuck_init_max_age=0), POOLS, [], now=NOW) == 0
        client.list.assert_not_called()

    def test_hourly_cap(self):
        client = make_client([make_nodeclaim(n) for n in "abc"])
        recent = [time.time() - 600]  # one reclaim ten minutes ago
        cfg = make_config(stuck_init_max_per_hour=2)
        assert reclaim_stuck_nodes(client, cfg, POOLS, recent, now=NOW) == 1
        assert client.delete.call_count == 1
        assert len(recent) == 2

    def test_cap_forgets_reclaims_older_than_an_hour(self):
        client = make_client([make_nodeclaim("a")])
        old = [time.time() - 4000]
        assert reclaim_stuck_nodes(client, make_config(stuck_init_max_per_hour=1), POOLS, old, now=NOW) == 1

    def test_already_deleted_is_not_an_error(self):
        client = make_client([make_nodeclaim("a"), make_nodeclaim("b")])
        client.delete.side_effect = [api_error(404), None]
        assert reclaim_stuck_nodes(client, make_config(), POOLS, [], now=NOW) == 1
        assert client.delete.call_count == 2

    def test_api_error_does_not_stop_the_rest(self):
        client = make_client([make_nodeclaim("a"), make_nodeclaim("b")])
        client.delete.side_effect = [api_error(500), None]
        assert reclaim_stuck_nodes(client, make_config(), POOLS, [], now=NOW) == 1
