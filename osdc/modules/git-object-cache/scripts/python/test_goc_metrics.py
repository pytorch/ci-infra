"""Tests of goc_metrics."""

import pytest
from goc_config import Root, ServiceConfig
from goc_metrics import Metrics, repo_label

COUNTERS = {
    "upstream_requests": ("repo", "op", "outcome"),
    "upstream_bytes": ("repo", "op", "direction"),
    "lookups": ("repo", "profile", "status"),
    "git_requests": ("repo", "op", "outcome"),
    "git_response_bytes": ("repo",),
    "pack_requests": ("phase", "outcome"),
    "pack_evictions": (),
    "fills": ("repo", "outcome"),
    "visibility_checks": ("outcome",),
    "withdrawals": (),
    "tls_reloads": (),
    "gc_runs": ("action",),
    "peer_notifications": ("outcome",),
}
HISTOGRAMS = {
    "lookup_seconds": (),
    "git_seconds": ("op",),
    "fill_seconds": ("repo",),
    "visibility_read_seconds": (),
    "pack_build_seconds": ("phase",),
}
GAUGES = {
    "active_readers": (),
    "fills_queued": (),
    "fills_running": (),
    "main_age_seconds": ("repo",),
    "main_refresh_state": ("repo", "state"),
    "cooldown_seconds": ("repo",),
    "negative_entries": (),
    "tls_expiry_timestamp": (),
    "disk_bytes": ("area",),
    "disk_free_bytes": (),
    "disk_available_bytes": (),
    "generations": ("repo",),
    "pins": ("repo",),
}


def child(metrics, name, labels):
    metric = getattr(metrics, name)
    return metric.labels(**{label: f"a-{label}" for label in labels}) if labels else metric


def series(name, labels, suffix=""):
    text = ",".join(f'{label}="a-{label}"' for label in sorted(labels))
    return f"git_object_cache_{name}{suffix}" + (f"{{{text}}}" if text else "")


@pytest.mark.parametrize(("name", "labels"), COUNTERS.items())
def test_counters(name, labels):
    metrics = Metrics()
    child(metrics, name, labels).inc(3)
    assert f"\n{series(name, labels, '_total')} 3.0\n" in metrics.render().decode()


@pytest.mark.parametrize(("name", "labels"), GAUGES.items())
def test_gauges(name, labels):
    metrics = Metrics()
    child(metrics, name, labels).set(7)
    assert f"\n{series(name, labels)} 7.0\n" in metrics.render().decode()


@pytest.mark.parametrize(("name", "labels"), HISTOGRAMS.items())
def test_histograms(name, labels):
    metrics = Metrics()
    child(metrics, name, labels).observe(1.5)
    text = metrics.render().decode()
    assert f"\n{series(name, labels, '_count')} 1.0\n" in text
    assert f"\n{series(name, labels, '_sum')} 1.5\n" in text


def test_there_is_no_other_metric_and_no_created_series():
    metrics = Metrics()
    for name, labels in {**COUNTERS, **GAUGES, **HISTOGRAMS}.items():
        child(metrics, name, labels)
    text = metrics.render().decode()
    assert "_created" not in text
    names = {
        line.split()[2].removeprefix("git_object_cache_") for line in text.splitlines() if line.startswith("# TYPE")
    }
    assert names == {*(f"{name}_total" for name in COUNTERS), *GAUGES, *HISTOGRAMS}


def test_instances_share_nothing():
    first, second = Metrics(), Metrics()
    first.withdrawals.inc()
    assert "git_object_cache_withdrawals_total 1.0" in first.render().decode()
    assert "git_object_cache_withdrawals_total 0.0" in second.render().decode()


def test_only_roots_get_their_own_repo_label():
    config = ServiceConfig(roots=(Root("pt", "pytorch/pytorch"),), replicas=("https://git-a",))
    assert repo_label(config, "pt") == "pt"
    assert repo_label(config, "dep-x-123") == "dependency"
    assert repo_label(config, "unknown") == "dependency"
