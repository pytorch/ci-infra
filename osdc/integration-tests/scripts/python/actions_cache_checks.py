"""Starts, collects and stops every live actions-cache check of an integration-test run."""

import logging
import uuid
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

from actions_cache_check import REQUIRED_MODULES, JobPodsObserver, collect_result, start_observer
from actions_cache_live_checks import start_live_checks
from actions_cache_pod_checks import (
    PodCheck,
    PodCheckError,
    SyncSettings,
    start_pod_checks,
    stop_pod_checks,
    sync_image,
)
from generate_runners import actions_cache_settings
from run import normalize_modules, resolve

log = logging.getLogger("osdc-integration-test")


class ActionsCacheChecks:
    """The checks of one run, keyed by report row; empty on clusters without the actions-cache."""

    def __init__(self) -> None:
        self._run_id = uuid.uuid4().hex[:8]
        self._checks: dict[str, JobPodsObserver | PodCheck] = {}
        self._failed: dict[str, dict] = {}

    def start(
        self, cfg: dict, cluster_id: str, upstream_dir: Path, branch: str, pr_created_at: datetime, canary_repo: str
    ) -> None:
        modules = normalize_modules(cfg["cluster"].get("modules", []))
        if not all(m in modules for m in REQUIRED_MODULES):
            return
        observer = start_observer(modules, branch, pr_created_at, canary_repo, resolve(cfg, "actions_cache.repos"))
        if observer is not None:
            self._checks["actions_cache"] = observer
        try:
            settings = sync_settings(cfg, cluster_id, upstream_dir)
            self._checks.update(start_live_checks(modules, branch, pr_created_at, canary_repo, settings.repos))
            self._checks.update(start_pod_checks(settings, self._run_id))
        except (PodCheckError, ValueError, OSError) as exc:
            log.exception("actions-cache checks: could not start")
            self._failed["actions_cache_start"] = {"status": "failed", "reason": f"could not start: {exc}"}

    def results(self) -> dict[str, dict]:
        return {**{name: collect_result(check) for name, check in self._checks.items()}, **self._failed}

    def stop(self) -> None:
        pod_checks = [check for check in self._checks.values() if isinstance(check, PodCheck)]
        if pod_checks:
            stop_pod_checks(pod_checks, self._run_id)


def sync_settings(cfg: Mapping, cluster_id: str, upstream_dir: Path) -> SyncSettings:
    """The init container's settings, as generate_runners.py renders them for this cluster."""
    repos, wait_timeout = actions_cache_settings(cfg["cluster"], cfg["defaults"])
    return SyncSettings(
        image=sync_image(upstream_dir),
        repos=repos,
        wait_timeout=wait_timeout,
        bucket=f"pytorch-actions-cache-{cluster_id}",
        region=resolve(cfg, "region", ""),
    )
