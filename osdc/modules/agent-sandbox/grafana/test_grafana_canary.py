"""The integration test's Grafana step against groups.yaml and its manifest."""

import ast
import re
from pathlib import Path

import grafana_api
import yaml

MODULE = Path(__file__).resolve().parents[1]
TEMPLATE = MODULE.parents[1] / "integration-tests" / "workflows" / "integration-test.yaml.tpl"
MANIFEST = MODULE / "kubernetes" / "base" / "capabilities" / "osdc-integration-test-mcp-grafana.yaml"
CONFIG = grafana_api.load()


def _step() -> str:
    template = TEMPLATE.read_text()
    start = template.index("id: mcp-grafana")
    return template[start : template.index("\n          EOF\n", start)]


def test_the_step_expects_each_groups_datasources_as_groups_yaml_says():
    """It fails a group that lists a datasource outside its group; a datasource added to or
    removed from groups.yaml must update it."""
    (recorded,) = re.findall(r"GROUPS = (\{.*?\n *\})", _step(), re.DOTALL)
    want = {g.service.removeprefix("grafana_"): set(g.datasources) for g in CONFIG.groups}
    assert ast.literal_eval(recorded) == want


def test_its_manifest_grants_every_group_for_reading():
    services = yaml.safe_load(MANIFEST.read_text())["sandbox"]["mcp_services"]
    assert services == {g.service: {"access": "read"} for g in CONFIG.groups}


def test_it_allows_only_granted_services_and_lists_each_groups_datasources():
    (allowed,) = re.findall(r"--allowedTools\s+(\S+)", _step())
    tools = allowed.split(",")
    granted = {g.service for g in CONFIG.groups}
    assert {t.split("__")[1] for t in tools} == granted
    assert {f"mcp__{s}__list_datasources" for s in granted} <= set(tools)
