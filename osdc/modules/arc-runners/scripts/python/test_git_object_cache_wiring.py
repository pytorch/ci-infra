"""Tests for the git-object-cache wiring of job pods, rendered from the real template and defs."""

import copy
from pathlib import Path

import pytest
import yaml
from generate_runners import generate_runner
from validate_runner_qos import validate_file

MODULES_DIR = Path(__file__).resolve().parents[3]
OSDC_ROOT = MODULES_DIR.parent
TEMPLATE = (MODULES_DIR / "arc-runners" / "templates" / "runner.yaml.tpl").read_text()
RUNNER_MODULES = ("arc-runners", "arc-runners-h100", "arc-runners-b200", "arc-runners-cache-test", "arc-runners-dev")
DEFS = [(module, path) for module in RUNNER_MODULES for path in sorted((MODULES_DIR / module / "defs").glob("*.yaml"))]

CLASS_LABEL = "osdc.io/workflow-class"
CLIENT_LABEL = "osdc.io/git-object-cache"
VOLUME = "osdc-git-cache"
CONFIG_MAP = "osdc-git-cache-v1"
BASE_MODULES = frozenset({"arc", "actions-cache", "hf-cache", "bin-pack-scheduler"})
ORG = {
    "github_config_url": "https://github.com/other-org",
    "github_secret_name": "other-secret",
    "runner_group": "other-group",
    "resource_slug": "oo",
    "_idx": 0,
    "_count": 1,
}


def _runner_class(def_file):
    return yaml.safe_load(def_file.read_text())["runner"].get("runner_class", "")


def _render(def_file, tmp_path, module="arc-runners", *, cache, org=None):
    """Render one def; return (first document's text, parsed ConfigMap, output path)."""
    output_dir = tmp_path / ("with" if cache else "without")
    output_dir.mkdir()
    cluster_config = {
        "github_config_url": "https://github.com/main-org",
        "github_secret_name": "main-secret",
        "runner_group": "main-group",
        "cluster_id": "c1",
        "region": "us-east-1",
        "scheduler_name": "bin-pack-scheduler",
    }
    assert generate_runner(
        def_file,
        TEMPLATE,
        cluster_config,
        output_dir,
        module,
        hf_cache_enabled=True,
        available_modules=BASE_MODULES | ({"git-object-cache"} if cache else set()),
        org_override=org,
        actions_cache_enabled=True,
    )
    (path,) = output_dir.glob("*.yaml")
    text = path.read_text()
    assert "{{" not in text
    assert "GIT_OBJECT_CACHE" not in text
    runner_doc, config_map_doc = text.split("\n---\n")
    return runner_doc, yaml.safe_load(config_map_doc), path


def _job_pod(config_map):
    return yaml.safe_load(config_map["data"]["job-pod.yaml"])


def _without_wiring(job_pod):
    """The job pod minus the client label, mount and volume, each of which must be there exactly once."""
    pod = copy.deepcopy(job_pod)
    del pod["metadata"]["labels"][CLIENT_LABEL]
    (container,) = pod["spec"]["containers"]
    for holder, key in ((container, "volumeMounts"), (pod["spec"], "volumes")):
        kept = [entry for entry in holder[key] if entry["name"] != VOLUME]
        assert len(kept) == len(holder[key]) - 1
        holder[key] = kept
    return pod


def _assert_not_wired(config_map, workflow_class):
    pod = _job_pod(config_map)
    assert pod["metadata"]["labels"] == {CLASS_LABEL: workflow_class}
    assert VOLUME not in config_map["data"]["job-pod.yaml"]


@pytest.fixture(params=[None, ORG], ids=["primary-org", "additional-org"])
def org(request):
    return request.param


def test_the_defs_cover_every_runner_module_and_both_kinds():
    assert {path.parts[-3] for path in MODULES_DIR.glob("arc-runners*/defs/*.yaml")} == set(RUNNER_MODULES)
    assert {module for module, _ in DEFS} == set(RUNNER_MODULES)
    assert {_runner_class(path) for _, path in DEFS} == {"", "release"}


@pytest.mark.parametrize(("module", "def_file"), DEFS, ids=lambda v: v.stem if isinstance(v, Path) else v)
def test_every_def(tmp_path, module, def_file, org):
    runner_class = _runner_class(def_file)
    runner_with, config_map_with, path_with = _render(def_file, tmp_path, module, cache=True, org=org)
    runner_without, config_map_without, _ = _render(def_file, tmp_path, module, cache=False, org=org)

    assert runner_with == runner_without
    for marker in (CLASS_LABEL, CLIENT_LABEL, VOLUME):
        assert marker not in runner_with

    _assert_not_wired(config_map_without, runner_class or "standard")
    assert validate_file(path_with)[0] == 0

    if runner_class:
        assert config_map_with == config_map_without
        return

    pod = _job_pod(config_map_with)
    assert pod["metadata"]["labels"] == {CLASS_LABEL: "standard", CLIENT_LABEL: "client"}
    (container,) = pod["spec"]["containers"]
    assert container["name"] == "$job"
    assert [m for m in container["volumeMounts"] if m["name"] == VOLUME] == [
        {"name": VOLUME, "mountPath": "/etc/osdc-git-cache/v1", "readOnly": True}
    ]
    assert [v for v in pod["spec"]["volumes"] if v["name"] == VOLUME] == [
        {
            "name": VOLUME,
            "configMap": {
                "name": CONFIG_MAP,
                "optional": True,
                "defaultMode": 0o444,
                "items": [{"key": "config.json", "path": "config.json"}, {"key": "ca.pem", "path": "ca.pem"}],
            },
        }
    ]

    assert container["resources"]["requests"] == container["resources"]["limits"]
    assert _without_wiring(pod) == _job_pod(config_map_without)
    for config_map in (config_map_with, config_map_without):
        del config_map["data"]["job-pod.yaml"]
    assert config_map_with == config_map_without


def test_any_other_runner_class_is_excluded_too(tmp_path, org):
    data = yaml.safe_load((MODULES_DIR / "arc-runners-dev" / "defs" / "l-x86iavx512-2-4.yaml").read_text())
    data["runner"]["runner_class"] = "nightly-signing"
    def_file = tmp_path / "def.yaml"
    def_file.write_text(yaml.safe_dump(data))
    _, config_map, _ = _render(def_file, tmp_path, cache=True, org=org)
    _assert_not_wired(config_map, "nightly-signing")


def test_mode_has_no_leading_zero(tmp_path):
    """The hook's YAML 1.2 parser reads 0444 as decimal 444, which PyYAML would hide."""
    def_file = MODULES_DIR / "arc-runners-dev" / "defs" / "l-x86iavx512-2-4.yaml"
    _, config_map, _ = _render(def_file, tmp_path, cache=True)
    assert "defaultMode: 292\n" in config_map["data"]["job-pod.yaml"]


def test_wiring_matches_the_cache_network_policy_and_config_map(tmp_path):
    kubernetes = OSDC_ROOT / "modules" / "git-object-cache" / "kubernetes"
    policies = yaml.safe_load_all((kubernetes / "networkpolicy.yaml").read_text())
    (ingress,) = [p for p in policies if p["metadata"]["name"] == "git-object-cache-ingress"]
    (client_rule,) = [r for r in ingress["spec"]["ingress"] if r["ports"][0]["port"] == 8443]
    (peer,) = client_rule["from"]
    roles = yaml.safe_load_all((kubernetes / "arc-runners-rbac.yaml").read_text())
    (role,) = [r for r in roles if r["kind"] == "Role"]

    def_file = MODULES_DIR / "arc-runners-dev" / "defs" / "l-x86iavx512-2-4.yaml"
    _, config_map, _ = _render(def_file, tmp_path, cache=True)
    assert _job_pod(config_map)["metadata"]["labels"] == peer["podSelector"]["matchLabels"]
    assert role["metadata"]["namespace"] == config_map["metadata"]["namespace"]
    assert role["rules"][0]["resourceNames"] == [CONFIG_MAP]
