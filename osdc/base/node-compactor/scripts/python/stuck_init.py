"""Reclaim nodes that never finish node-init.

Karpenter marks a NodeClaim Initialized only once every startup taint is gone,
never disrupts one that is not Initialized, and its registration TTL only covers
nodes that never join. So a node whose node-init DaemonSet fails for good (e.g.
an image that never pulls) runs no jobs and bills until someone deletes it.
Delete the NodeClaim of such nodes; Karpenter then terminates the instance.
"""

import logging
from datetime import UTC, datetime

import metrics as m
from lightkube import ApiError, Client
from lightkube.generic_resource import create_global_resource
from models import Config

log = logging.getLogger("compactor")

NodeClaim = create_global_resource(group="karpenter.sh", version="v1", kind="NodeClaim", plural="nodeclaims")


def _condition_status(nodeclaim, cond_type: str) -> str | None:
    for cond in (nodeclaim.status or {}).get("conditions") or []:
        if cond.get("type") == cond_type:
            return cond.get("status")
    return None


def find_stuck_nodeclaims(nodeclaims, managed_pools: set[str], max_age: int, now: datetime) -> list[tuple[str, str]]:
    """(nodeclaim, nodepool) for each registered node still not initialized after max_age seconds."""
    stuck = []
    for nc in nodeclaims:
        meta = nc.metadata
        pool = (meta.labels or {}).get("karpenter.sh/nodepool", "")
        if (
            pool in managed_pools
            and meta.deletionTimestamp is None
            and _condition_status(nc, "Registered") == "True"
            and _condition_status(nc, "Initialized") != "True"
            and (now - meta.creationTimestamp).total_seconds() >= max_age
        ):
            stuck.append((meta.name, pool))
    return stuck


def reclaim_stuck_nodes(client: Client, cfg: Config, managed_pools: set[str], now: datetime | None = None) -> int:
    """Delete the NodeClaims of stuck nodes. Returns how many were (or, in dry run, would be) deleted."""
    if cfg.stuck_init_max_age <= 0 or not managed_pools:
        return 0

    stuck = find_stuck_nodeclaims(
        client.list(NodeClaim), managed_pools, cfg.stuck_init_max_age, now or datetime.now(UTC)
    )
    reclaimed = 0
    for name, pool in stuck:
        try:
            if cfg.dry_run:
                log.info("[DRY RUN] Would delete NodeClaim %s: node never finished node-init", name)
            else:
                client.delete(NodeClaim, name)
                log.info("Deleted NodeClaim %s: node never finished node-init", name)
            reclaimed += 1
            m.stuck_init_reclaims_total.labels(nodepool=pool, status="success").inc()
        except ApiError as e:
            if e.status.code != 404:
                log.exception("Failed to delete NodeClaim %s", name)
                m.stuck_init_reclaims_total.labels(nodepool=pool, status="error").inc()
    return reclaimed
