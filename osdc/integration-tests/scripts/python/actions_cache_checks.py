"""Starts, collects and stops every live actions-cache check of an integration-test run."""

import json
import logging
import subprocess
import uuid
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

from actions_cache_check import (
    RELEASE_REPO,
    REQUIRED_MODULES,
    JobPodsObserver,
    KubectlError,
    collect_result,
    run_kubectl,
    start_observer,
)
from actions_cache_live_checks import start_live_checks
from actions_cache_pod_checks import (
    PodCheck,
    PodCheckError,
    SyncSettings,
    start_pod_checks,
    stop_pod_checks,
    sync_image,
)
from fetcher_specs import BRANCH, RELEASES, default_repos, newest_releases, parse_entries
from generate_runners import actions_cache_settings
from run import normalize_modules, resolve, run_cmd_with_retry

log = logging.getLogger("osdc-integration-test")

LS_REMOTE_TIMEOUT_SECONDS = 60
FETCHER_NAMESPACE = "actions-cache"
# The fetcher answers on its own loopback, whatever its NetworkPolicy admits from outside.
FETCHER_STATE_SCRIPT = (
    "import urllib.request; print(urllib.request.urlopen('http://[::1]:8080/v1/state', timeout=10).read().decode())"
)


def has_actions_cache(cfg: Mapping) -> bool:
    return normalize_modules(cfg["cluster"].get("modules", [])).issuperset(REQUIRED_MODULES)


def _published_branches() -> list[str]:
    """The RELEASE_REPO branches the running fetcher has published an archive of."""
    command = ["exec", "deploy/actions-cache-fetcher", "-c", "fetcher", "--", "python3", "-c", FETCHER_STATE_SCRIPT]
    try:
        entries = json.loads(run_kubectl(command, namespace=FETCHER_NAMESPACE))["entries"].values()
        return [e["branch"] for e in entries if e["repo"] == RELEASE_REPO and e["branch"] and e["published_sha"]]
    except (KubectlError, ValueError, KeyError) as exc:
        raise RuntimeError(f"could not read the actions-cache fetcher's /v1/state: {exc!r}") from exc


def _github_branches() -> list[str]:
    """RELEASE_REPO's release branches on GitHub."""
    url = f"https://github.com/{RELEASE_REPO}.git"
    try:
        proc = run_cmd_with_retry(
            ["git", "ls-remote", "--heads", url, "refs/heads/release/*"], timeout=LS_REMOTE_TIMEOUT_SECONDS
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"git ls-remote {url} timed out after {exc.timeout}s") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"git ls-remote {url} exited {proc.returncode}: {proc.stderr.strip()[:300]}")
    return [line.partition("refs/heads/")[2] for line in proc.stdout.splitlines()]


def resolve_release_branch(repos: str | list[str] | None, dry_run: bool = False) -> str:
    """The RELEASE_REPO release branch the canary job uses. Raises RuntimeError when none can be found.

    The one *repos* (actions_cache.repos) names, else the newest one the fetcher published for its
    release glob. Without a glob, or in a dry run, the newest one on GitHub.
    """
    entries = [e for e in parse_entries(repos or default_repos(), bare_branch="main") if e.repo == RELEASE_REPO]
    named = [e.branch for e in entries if e.kind == BRANCH and e.branch.startswith("release/")]
    if named:
        return named[0]
    from_fetcher = not dry_run and any(e.kind == RELEASES for e in entries)
    newest = newest_releases(_published_branches() if from_fetcher else _github_branches(), 1)
    if not newest:
        source = "the actions-cache fetcher has published" if from_fetcher else "GitHub lists"
        raise RuntimeError(f"{source} no {RELEASE_REPO} release branch")
    return newest[0]


def canary_release_branch(cfg: dict, dry_run: bool) -> str:
    """The pytorch/pytorch release branch the canary job uses, "" on clusters without that job."""
    if not has_actions_cache(cfg):
        return ""
    branch = resolve_release_branch(resolve(cfg, "actions_cache.repos"), dry_run)
    log.info("actions-cache check: the canary's pytorch/pytorch release branch is %s", branch)
    return branch


class ActionsCacheChecks:
    """The checks of one run, keyed by report row; empty on clusters without the actions-cache."""

    def __init__(self) -> None:
        self._run_id = uuid.uuid4().hex[:8]
        self._checks: dict[str, JobPodsObserver | PodCheck] = {}
        self._failed: dict[str, dict] = {}

    def start(
        self,
        cfg: dict,
        cluster_id: str,
        upstream_dir: Path,
        branch: str,
        pr_created_at: datetime,
        canary_repo: str,
        release_branch: str,
    ) -> None:
        if not has_actions_cache(cfg):
            return
        modules = normalize_modules(cfg["cluster"].get("modules", []))
        repos = resolve(cfg, "actions_cache.repos")
        observer = start_observer(modules, branch, pr_created_at, canary_repo, release_branch, repos)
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
