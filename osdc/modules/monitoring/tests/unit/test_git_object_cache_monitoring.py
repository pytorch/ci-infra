"""Unit tests for the monitor and alerts of git-object-cache.

What they name is checked against what exists: the metrics the service registers, the Service and
CronJob of its manifests, and what the kube-state-metrics and Alloy filters let through.
"""

import importlib.util
import re
import sys
from pathlib import Path

import pytest
import yaml

MODULE_DIR = Path(__file__).resolve().parents[2]
CACHE_DIR = MODULE_DIR.parent / "git-object-cache"
CACHE_PYTHON = CACHE_DIR / "scripts" / "python"
MONITORS_DIR = MODULE_DIR / "kubernetes" / "monitors"
ALERTS_DIR = MODULE_DIR / "kubernetes" / "alerts"
NAMESPACE = "git-object-cache"

# PromQL words that are followed by an identifier-like token but are no metric.
PROMQL_WORDS = {"and", "or", "on", "by", "max", "min", "sum", "topk", "rate", "max_over_time", "time"}


def load(path):
    return yaml.safe_load(path.read_text())


def load_template(name):
    """The documents of a manifest whose placeholders deploy.sh fills in."""
    return list(yaml.safe_load_all((CACHE_DIR / "kubernetes" / name).read_text()))


@pytest.fixture(scope="module")
def cache_metrics():
    """The names of the series the service exposes."""
    spec = importlib.util.spec_from_file_location("goc_metrics_for_monitoring", CACHE_PYTHON / "goc_metrics.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    names = set()
    for family in module.Metrics().registry.collect():
        suffixes = {"counter": ("_total",), "histogram": ("_bucket", "_sum", "_count")}.get(family.type, ("",))
        names.update(family.name + suffix for suffix in suffixes)
    return names


@pytest.fixture(scope="module")
def monitor():
    return load(MONITORS_DIR / "servicemonitors" / "git-object-cache.yaml")


@pytest.fixture(scope="module")
def rules():
    groups = load(ALERTS_DIR / "git-object-cache-alerts.yaml")["spec"]["groups"]
    return {rule["alert"]: rule for group in groups for rule in group["rules"]}


@pytest.fixture(scope="module")
def ksm():
    return load(MODULE_DIR / "helm" / "values.yaml")["kube-state-metrics"]


@pytest.fixture(scope="module")
def alloy_rules():
    """The rules of Alloy's cost_control, each as its attributes."""
    content = load(MODULE_DIR / "helm" / "alloy-values.yaml")["alloy"]["configMap"]["content"]
    blocks = re.findall(r"^  rule \{\n(.*?)^  \}", content, re.DOTALL | re.MULTILINE)
    return [dict(re.findall(r"(\w+)\s*=\s*\"(.*)\"", block)) for block in blocks]


def expression(rule):
    return " ".join(rule["expr"].split())


def metrics_of(expr):
    bare = re.sub(r"\{[^}]*\}|\[[^]]*\]|\b(by|on) \([^)]*\)", " ", expr)
    return set(re.findall(r"\b[a-z][a-z0-9_]*\b", bare)) - PROMQL_WORDS


def metrics_service():
    services = [doc for doc in load_template("statefulset.yaml.tpl") if doc["kind"] == "Service"]
    return next(doc for doc in services if doc["metadata"]["name"] == "git-object-cache-metrics")


def test_kustomizations_apply_both():
    assert "servicemonitors/git-object-cache.yaml" in load(MONITORS_DIR / "kustomization.yaml")["resources"]
    assert "git-object-cache-alerts.yaml" in load(ALERTS_DIR / "kustomization.yaml")["resources"]


def test_monitor_selects_only_the_metrics_service(monitor):
    wanted = monitor["spec"]["selector"]["matchLabels"].items()
    services = [doc for doc in load_template("statefulset.yaml.tpl") if doc["kind"] == "Service"]
    services += load_template("replica-service.yaml.tpl")
    selected = [doc for doc in services if wanted <= doc["metadata"]["labels"].items()]

    assert [doc["metadata"]["name"] for doc in selected] == ["git-object-cache-metrics"]
    assert monitor["spec"]["namespaceSelector"]["matchNames"] == [selected[0]["metadata"]["namespace"]]


def test_monitor_scrapes_the_ops_port_once_a_minute(monitor):
    (endpoint,) = monitor["spec"]["endpoints"]

    assert endpoint["port"] in [port["name"] for port in metrics_service()["spec"]["ports"]]
    assert endpoint["path"] == "/metrics"
    assert endpoint["interval"] == "60s"


def test_monitor_keeps_the_service_metrics_only(monitor, cache_metrics):
    (relabeling,) = monitor["spec"]["endpoints"][0]["metricRelabelings"]
    kept = re.compile(relabeling["regex"])

    assert (relabeling["action"], relabeling["sourceLabels"]) == ("keep", ["__name__"])
    assert [name for name in cache_metrics if not kept.fullmatch(name)] == []
    assert any(name.endswith("_bucket") for name in cache_metrics)
    assert not kept.fullmatch("python_info")
    assert not kept.fullmatch("process_cpu_seconds_total")


def test_every_metric_of_the_alerts_reaches_mimir(rules, cache_metrics, ksm, alloy_rules):
    allowlist = next(arg for arg in ksm["extraArgs"] if arg.startswith("--metric-allowlist="))
    generated = re.compile(allowlist.partition("=")[2])
    relabelings = ksm["prometheus"]["monitor"]["metricRelabelings"]
    kept = re.compile(next(rule["regex"] for rule in relabelings if rule["action"] == "keep"))
    # The drops that look at more than the name are of container metrics, which no rule here uses.
    drops = [rule["regex"] for rule in alloy_rules if rule["action"] == "drop"]
    drops += [rule["regex"] for rule in relabelings if rule["action"] == "drop"]

    used = set().union(*(metrics_of(expression(rule)) for rule in rules.values()))
    from_ksm = {name for name in used if name.startswith("kube_")}

    assert from_ksm
    assert used - from_ksm - {"up"} <= cache_metrics
    assert [name for name in from_ksm if not (generated.fullmatch(name) and kept.fullmatch(name))] == []
    assert any(re.fullmatch(drop, "kube_job_created") for drop in drops)
    assert [name for name in used if any(re.fullmatch(drop, name) for drop in drops)] == []


def test_restart_counts_are_kept_and_alerted_on(alloy_rules):
    series = f"kube_pod_container_status_restarts_total;{NAMESPACE}"
    keeps = [rule["regex"] for rule in alloy_rules if rule.get("target_label") == "__keep_cp__"]
    infrastructure = load(ALERTS_DIR / "infrastructure-alerts.yaml")["spec"]["groups"][0]["rules"]
    expr = next(rule["expr"] for rule in infrastructure if rule["alert"] == "ControlPlaneCrashLoop")
    namespaces = re.search(r'namespace=~"([^"]*)"', expr)[1]

    assert any(re.fullmatch(regex, series) for regex in keeps)
    assert re.fullmatch(namespaces, NAMESPACE)
    assert not re.fullmatch(namespaces, "arc-runners")


def test_every_alert_is_labelled_and_tells_the_cluster(rules):
    for name, rule in rules.items():
        assert rule["labels"]["severity"] in {"warning", "critical"}, name
        assert rule["labels"]["team"] == "pytorch-dev-infra", name
        assert rule["labels"]["priority"] == "P3", name
        assert "{{ $labels.cluster }}" in rule["annotations"]["summary"], name
        assert "Triage:" in rule["annotations"]["description"], name


def test_every_aggregation_and_match_stays_within_a_cluster(rules):
    """All clusters share one Mimir tenant, so a rule that drops the label mixes them."""
    for name, rule in rules.items():
        expr = expression(rule)
        groupings = re.findall(r"\b(?:by|on) \(([^)]*)\)", expr)
        assert groupings, name
        assert all("cluster" in labels.split(", ") for labels in groupings), name
        assert not re.search(r"\b(?:max|min|sum|topk) ?\((?!1,)", expr), name
        assert not re.search(r"\b(?:and|or|unless) (?!on |kube_job_complete)", expr), name


def test_labels_in_annotations_survive_the_aggregation(rules):
    for name, rule in rules.items():
        kept = set(re.search(r"\bby \(([^)]*)\)", expression(rule))[1].split(", "))
        used = set(re.findall(r"\$labels\.(\w+)", " ".join(rule["annotations"].values())))
        assert used <= kept, name


def test_down_watches_the_scraped_service(rules):
    job = re.search(r'job="([^"]*)"', rules["GitObjectCacheDown"]["expr"])[1]

    assert job == metrics_service()["metadata"]["name"]


def test_replica_alerts_watch_the_statefulset(rules):
    statefulset = next(doc for doc in load_template("statefulset.yaml.tpl") if doc["kind"] == "StatefulSet")["metadata"]
    selector = f'{{namespace="{statefulset["namespace"]}", statefulset="{statefulset["name"]}"}}'

    for name in ("GitObjectCacheReplicasDegraded", "GitObjectCacheUnavailable"):
        for metric in ("kube_statefulset_status_replicas_ready", "kube_statefulset_replicas"):
            assert metric + selector in rules[name]["expr"], name


def test_rotator_alert_matches_the_jobs_that_issue_certificates(rules):
    pattern = re.search(r'job_name=~"([^"]*)"', rules["GitObjectCacheCertRotatorFailing"]["expr"])[1]
    cronjob = load_template("cert-rotator.yaml.tpl")[0]["metadata"]["name"]
    bootstrap = re.search(r'^BOOTSTRAP_JOB="(.*)"$', (CACHE_DIR / "deploy.sh").read_text(), re.MULTILINE)[1]

    assert re.fullmatch(pattern, f"{cronjob}-29384663")
    assert re.fullmatch(pattern, bootstrap)
    assert not re.fullmatch(pattern, "git-object-cache-other-29384663")


def constant(filename, name):
    """The value of a module-level product of integers."""
    product = re.search(rf"^{name} = ([0-9* ]+)$", (CACHE_PYTHON / filename).read_text(), re.MULTILINE)[1]
    value = 1
    for factor in product.replace("**", "^").split("*"):
        base, _, power = factor.strip().partition("^")
        value *= int(base) ** int(power or 1)
    return value


def threshold(rule):
    return float(re.search(r"(?:<=?|>|==) ([0-9.]+)$", expression(rule))[1])


def test_disk_warning_starts_where_fills_are_refused(rules):
    assert threshold(rules["GitObjectCacheDiskPressureWarning"]) == constant("goc_disk.py", "FILL_RESERVE_BYTES")
    assert threshold(rules["GitObjectCacheDiskHeadroomExhausted"]) == 0


def test_stale_main_alerts_come_before_the_cache_stops_serving_it(rules):
    limit = constant("goc_config.py", "MAX_STALE_MAIN_S")

    assert threshold(rules["GitObjectCacheMainStale"]) == 1800
    assert threshold(rules["GitObjectCacheMainNearExpiry"]) == 28800
    assert limit > 28800 + 3600


def test_certificate_alert_waits_for_the_renewal_to_be_overdue(rules):
    days = int(
        re.search(r"^LEAF_LIFETIME_S = ([0-9]+) \* DAY_S$", (CACHE_PYTHON / "goc_certs.py").read_text(), re.M)[1]
    )

    assert 0 < threshold(rules["GitObjectCacheCertExpiringSoon"]) < days * 86400 / 2


@pytest.mark.parametrize("name", ["GitObjectCacheUpstreamThrottled", "GitObjectCacheVisibilityUnverifiable"])
def test_one_event_leaves_the_window_before_the_alert_fires(rules, name):
    window = max(int(minutes) for minutes in re.findall(r"\[(\d+)m\]", rules[name]["expr"]))

    assert int(rules[name]["for"].removesuffix("m")) > window
