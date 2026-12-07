"""Unit tests for reclaiming nodes that never finish node-init."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import httpx
import pytest
from lightkube import ApiError
from lightkube.generic_resource import Generic
from lightkube.models.meta_v1 import ObjectMeta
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
    }
    defaults.update(overrides)
    return Config(**defaults)


def make_nodeclaim(
    name: str,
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
    return Generic(metadata=meta, status={"conditions": conditions})


def make_client(nodeclaims) -> MagicMock:
    client = MagicMock()
    client.list.return_value = iter(nodeclaims)
    return client


def api_error(code: int) -> ApiError:
    resp = httpx.Response(code, json={"code": code, "message": "x"}, request=httpx.Request("DELETE", "http://k"))
    return ApiError(response=resp)


class TestFindStuckNodeclaims:
    def test_registered_but_not_initialized_past_deadline(self):
        assert find_stuck_nodeclaims([make_nodeclaim("a")], POOLS, 1800, NOW) == [("a", "g6-4xlarge")]

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"age_minutes": 10},  # still warming up
            {"initialized": "True"},  # healthy
            {"registered": "False"},  # never joined: Karpenter's registration TTL handles it
            {"pool": "buildkit-amd64"},  # not a compactor-managed pool
            {"deleting": True},  # already being terminated
        ],
    )
    def test_skipped(self, kwargs):
        assert find_stuck_nodeclaims([make_nodeclaim("a", **kwargs)], POOLS, 1800, NOW) == []


class TestReclaimStuckNodes:
    def test_deletes_only_stuck_nodeclaims(self):
        client = make_client([make_nodeclaim("a"), make_nodeclaim("b", initialized="True")])
        assert reclaim_stuck_nodes(client, make_config(), POOLS, now=NOW) == 1
        client.delete.assert_called_once_with(NodeClaim, "a")

    def test_dry_run_does_not_delete(self):
        client = make_client([make_nodeclaim("a")])
        assert reclaim_stuck_nodes(client, make_config(dry_run=True), POOLS, now=NOW) == 1
        client.delete.assert_not_called()

    def test_disabled(self):
        client = make_client([make_nodeclaim("a")])
        assert reclaim_stuck_nodes(client, make_config(stuck_init_max_age=0), POOLS, now=NOW) == 0
        client.list.assert_not_called()

    @pytest.mark.parametrize("code", [404, 500])
    def test_delete_error_does_not_stop_the_rest(self, code):
        client = make_client([make_nodeclaim("a"), make_nodeclaim("b")])
        client.delete.side_effect = [api_error(code), None]
        assert reclaim_stuck_nodes(client, make_config(), POOLS, now=NOW) == 1
        assert client.delete.call_count == 2
