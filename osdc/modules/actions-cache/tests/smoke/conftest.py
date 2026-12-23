from __future__ import annotations

import pytest
from smoke_conftest import *  # noqa: F403

DEFAULT_REPOS = "pytorch/pytorch:main,pytorch/test-infra:main"


@pytest.fixture(scope="session")
def actions_cache_bucket(cluster_id) -> str:
    """Per-cluster archive bucket name (matches terraform/main.tf)."""
    return f"pytorch-actions-cache-{cluster_id}"


@pytest.fixture(scope="session")
def actions_cache_region(cluster_config) -> str:
    """The bucket lives in the cluster's region."""
    return cluster_config["cluster"]["region"]


@pytest.fixture(scope="session")
def actions_cache_repos(resolve_config) -> list[str]:
    """Configured owner/repo names (the :branch part dropped), as deploy.sh reads them."""
    raw = resolve_config("actions_cache.repos", DEFAULT_REPOS)
    return [entry.split(":", 1)[0].strip() for entry in raw.split(",") if entry.strip()]
