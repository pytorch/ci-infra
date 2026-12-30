from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml
from smoke_conftest import *  # noqa: F403

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "python"))

from goc_config import DeploySettings, cluster_settings

MODULE_DIR = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="session")
def goc_settings(cluster_config) -> DeploySettings:
    """The cluster's git_object_cache settings, as deploy.sh reads them."""
    cluster_id = cluster_config["cluster_id"]
    clusters = {"defaults": cluster_config["defaults"], "clusters": {cluster_id: cluster_config["cluster"]}}
    return cluster_settings(clusters, cluster_id, yaml.safe_load((MODULE_DIR / "roots.yaml").read_text()))


@pytest.fixture(scope="session")
def goc_policies() -> dict[str, dict]:
    """Spec of each NetworkPolicy networkpolicy.yaml ships, by name."""
    docs = yaml.safe_load_all((MODULE_DIR / "kubernetes" / "networkpolicy.yaml").read_text())
    return {doc["metadata"]["name"]: doc["spec"] for doc in docs}
