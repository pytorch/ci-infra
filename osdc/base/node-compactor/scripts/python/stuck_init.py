"""Reclaim nodes that never finish node-init.

Each node-init DaemonSet removes its own startup taint when it is done, and
Karpenter marks the NodeClaim Initialized only once every startup taint is gone
(and the node's extended resources, e.g. GPUs, are registered). Karpenter never
disrupts a NodeClaim that is not Initialized, and its registration TTL only
covers nodes that never join the cluster. So a node whose init fails for good
(e.g. an image that never pulls) runs no jobs and bills until someone deletes
it. The NodeInitTaintStuck alert fires for these, but nothing acts on it.

Delete the NodeClaim of such nodes once they are past a deadline; Karpenter then
drains and terminates the instance.
"""

import logging
import time
from datetime import UTC, datetime

import metrics as m
from lightkube import ApiError, Client
from lightkube.generic_resource import create_global_resource
from lightkube.resources.core_v1 import Pod
from models import Config, is_daemonset_pod

log = logging.getLogger("compactor")

LABEL_NODEPOOL = "karpenter.sh/nodepool"

NodeClaim = create_global_resource(group="karpenter.sh", version="v1", kind="NodeClaim", plural="nodeclaims")


def _condition_status(nodeclaim, cond_type: str) -> str | None:
    for cond in (nodeclaim.status or {}).get("conditions") or []:
        if cond.get("type") == cond_type:
            return cond.get("status")
    return None


def find_stuck_nodeclaims(
    nodeclaims, managed_pools: set[str], max_age: int, now: datetime
) -> list[tuple[str, str, str]]:
    """(nodeclaim, node, nodepool) for each registered node not initialized after max_age seconds."""
    stuck = []
    for nc in nodeclaims:
        meta = nc.metadata
        if meta is None or meta.deletionTimestamp is not None or meta.creationTimestamp is None:
            continue
        pool = (meta.labels or {}).get(LABEL_NODEPOOL, "")
        if pool not in managed_pools:
            continue
        # Never-registered nodes are Karpenter's registration TTL's job.
        if _condition_status(nc, "Registered") != "True" or _condition_status(nc, "Initialized") == "True":
            continue
        if (now - meta.creationTimestamp).total_seconds() < max_age:
            continue
        node_name = (nc.status or {}).get("nodeName")
        if node_name:
            stuck.append((meta.name, node_name, pool))
    return stuck


def _has_workload_pods(client: Client, node_name: str) -> bool:
    """Whether anything but DaemonSet pods is still running on the node."""
    for pod in client.list(Pod, namespace="*", fields={"spec.nodeName": node_name}):
        if is_daemonset_pod(pod):
            continue
        if pod.status and pod.status.phase in ("Succeeded", "Failed"):
            continue
        return True
    return False


def reclaim_stuck_nodes(
    client: Client,
    cfg: Config,
    managed_pools: set[str],
    reclaim_times: list[float],
    now: datetime | None = None,
) -> int:
    """Delete the NodeClaims of stuck nodes, at most cfg.stuck_init_max_per_hour.

    The hourly cap keeps a cluster-wide init failure (where every replacement
    gets stuck too) from turning into a node churn loop. reclaim_times holds
    the wall-clock times of recent reclaims and is updated in place.

    Returns the number of NodeClaims deleted (or that would be, in dry run).
    """
    if cfg.stuck_init_max_age <= 0 or not managed_pools:
        return 0

    now = now or datetime.now(UTC)
    stuck = find_stuck_nodeclaims(client.list(NodeClaim), managed_pools, cfg.stuck_init_max_age, now)
    per_pool: dict[tuple[str, ...], float] = {}
    for _, _, pool in stuck:
        per_pool[(pool,)] = per_pool.get((pool,), 0) + 1
    m.refresh_gauge(m.stuck_init_nodes, per_pool)

    reclaimed = 0
    wall = time.time()
    reclaim_times[:] = [t for t in reclaim_times if wall - t < 3600]
    for nc_name, node_name, pool in stuck:
        if len(reclaim_times) >= cfg.stuck_init_max_per_hour:
            log.warning(
                "Stuck-init reclaim cap (%d/h) reached, leaving %s for later",
                cfg.stuck_init_max_per_hour,
                node_name,
            )
            m.stuck_init_reclaims_total.labels(nodepool=pool, status="rate_limited").inc()
            continue
        try:
            if _has_workload_pods(client, node_name):
                log.warning("Node %s is not initialized but runs workload pods, not reclaiming", node_name)
                continue
            if cfg.dry_run:
                log.info("[DRY RUN] Would delete NodeClaim %s (node %s never finished node-init)", nc_name, node_name)
            else:
                client.delete(NodeClaim, nc_name)
                log.info("Deleted NodeClaim %s: node %s never finished node-init", nc_name, node_name)
            reclaim_times.append(wall)
            reclaimed += 1
            m.stuck_init_reclaims_total.labels(nodepool=pool, status="success").inc()
        except ApiError as e:
            if e.status.code == 404:
                log.info("NodeClaim %s already gone", nc_name)
                continue
            log.exception("Failed to delete NodeClaim %s", nc_name)
            m.stuck_init_reclaims_total.labels(nodepool=pool, status="error").inc()
    return reclaimed
