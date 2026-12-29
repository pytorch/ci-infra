from __future__ import annotations

import sys
from pathlib import Path

import pytest
from smoke_conftest import *  # noqa: F403

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "python"))

from fetcher_specs import EntrySpec, default_repos, parse_entries


@pytest.fixture(scope="session")
def actions_cache_bucket(cluster_id) -> str:
    """Per-cluster archive bucket name (matches terraform/main.tf)."""
    return f"pytorch-actions-cache-{cluster_id}"


@pytest.fixture(scope="session")
def actions_cache_region(cluster_config) -> str:
    """The bucket lives in the cluster's region."""
    return cluster_config["cluster"]["region"]


@pytest.fixture(scope="session")
def actions_cache_entries(resolve_config) -> tuple[EntrySpec, ...]:
    """The configured entries, as deploy.sh reads them."""
    return parse_entries(resolve_config("actions_cache.repos") or default_repos())
