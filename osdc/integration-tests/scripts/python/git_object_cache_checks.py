"""Starts, collects and stops every git-object-cache check of an integration-test run."""

import logging
import re
import textwrap
import uuid
from collections.abc import Mapping
from pathlib import Path

from actions_cache_check import KubectlError, collect_result
from actions_cache_pod_checks import PodCheck, PodCheckError, stop_pod_checks, sync_image
from git_object_cache_check import CANARY_JOBS, check_job
from git_object_cache_pod_checks import start_probe_checks
from run import normalize_modules

log = logging.getLogger("osdc-integration-test")

REQUIRED_MODULES = ("arc-runners", "git-object-cache")
EMBEDDED_SCRIPTS = {
    "GIT_OBJECT_CACHE_PROBE": "git_object_cache_probe.py",
    "GIT_OBJECT_CACHE_CANARY": "git_object_cache_canary.py",
}


def embed_scripts(workflow: str) -> str:
    """The workflow with each {{NAME}} line of EMBEDDED_SCRIPTS replaced by that script, indented alike."""
    for name, file in EMBEDDED_SCRIPTS.items():
        script = Path(__file__).with_name(file).read_text().rstrip("\n")
        workflow = re.sub(
            rf"^( *)\{{\{{{name}\}}\}}$",
            lambda line, script=script: textwrap.indent(script, line[1]),
            workflow,
            flags=re.MULTILINE,
        )
    return workflow


class GitObjectCacheChecks:
    """The checks of one run, keyed by report row; none on clusters without the git-object-cache."""

    def __init__(self) -> None:
        self._run_id = uuid.uuid4().hex[:8]
        self._is_enabled = False
        self._pods: dict[str, PodCheck] = {}
        self._failed: dict[str, dict] = {}

    def start(self, cfg: Mapping, upstream_dir: Path) -> None:
        self._is_enabled = normalize_modules(cfg["cluster"].get("modules", [])).issuperset(REQUIRED_MODULES)
        if not self._is_enabled:
            return
        try:
            self._pods = start_probe_checks(sync_image(upstream_dir), self._run_id)
        except (PodCheckError, KubectlError, ValueError, KeyError, OSError) as exc:
            log.exception("git-object-cache checks: could not start")
            self._failed["git_object_cache_start"] = {"status": "failed", "reason": f"could not start: {exc!r}"}

    def results(self, workflow_results: list[dict], canary_repo: str) -> dict[str, dict]:
        """Every row, once the workflow runs of phase 4 have ended."""
        if not self._is_enabled:
            return {}
        jobs = {row: check_job(workflow_results, canary_repo, *job) for row, job in CANARY_JOBS.items()}
        return {**jobs, **{row: collect_result(check) for row, check in self._pods.items()}, **self._failed}

    def stop(self) -> None:
        if self._pods:
            stop_pod_checks(list(self._pods.values()), self._run_id)
