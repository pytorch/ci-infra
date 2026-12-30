"""The service's Prometheus metrics."""

from __future__ import annotations

from typing import TYPE_CHECKING

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest

if TYPE_CHECKING:
    from collections.abc import Iterator

    from goc_config import ServiceConfig

PREFIX = "git_object_cache_"
DEPENDENCY_LABEL = "dependency"
REQUEST_BUCKETS = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 15)
TRANSFER_BUCKETS = (0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 15, 30, 60, 120, 300, 600, 900)


def repo_label(config: ServiceConfig, repo_id: str) -> str:
    """The `repo` label of a repository: dependencies share one, so that its values stay few."""
    return repo_id if config.root_by_id(repo_id) else DEPENDENCY_LABEL


class _WithoutCreated:
    """A registry without its `_created` samples, which double the series of every counter.
    prometheus_client 0.16 can turn them off only process-wide, by a variable read at import."""

    def __init__(self, registry: CollectorRegistry):
        self._registry = registry

    def collect(self) -> Iterator:
        for family in self._registry.collect():
            family.samples = [sample for sample in family.samples if not sample.name.endswith("_created")]
            yield family


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()

        def counter(name: str, text: str, *labels: str) -> Counter:
            return Counter(PREFIX + name, text, labels, registry=self.registry)

        def gauge(name: str, text: str, *labels: str) -> Gauge:
            return Gauge(PREFIX + name, text, labels, registry=self.registry)

        def histogram(name: str, text: str, buckets: tuple[float, ...], *labels: str) -> Histogram:
            return Histogram(PREFIX + name, text, labels, registry=self.registry, buckets=buckets)

        self.upstream_requests = counter(
            "upstream_requests", "HTTP exchanges with the upstream Git host", "repo", "op", "outcome"
        )
        self.upstream_bytes = counter(
            "upstream_bytes", "HTTP body bytes exchanged with the upstream Git host", "repo", "op", "direction"
        )
        self.lookups = counter("lookups", "Lookups answered", "repo", "profile", "status")
        self.git_requests = counter("git_requests", "Smart HTTP Git requests served", "repo", "op", "outcome")
        self.git_response_bytes = counter("git_response_bytes", "Body bytes sent to Git clients", "repo")
        self.pack_requests = counter("pack_requests", "Pack requests of git upload-pack", "phase", "outcome")
        self.pack_evictions = counter("pack_evictions", "Derived packs evicted")
        self.fills = counter("fills", "Fills finished", "repo", "outcome")
        self.visibility_checks = counter("visibility_checks", "Authoritative visibility checks", "outcome")
        self.withdrawals = counter("withdrawals", "Repositories this replica recorded as withdrawn")
        self.tls_reloads = counter("tls_reloads", "Reloads of the serving certificate")
        self.gc_runs = counter("gc_runs", "Garbage collection steps that changed something", "action")
        self.peer_notifications = counter("peer_notifications", "Fill notifications sent to peers", "outcome")

        self.lookup_seconds = histogram("lookup_seconds", "Time to answer a lookup", REQUEST_BUCKETS)
        self.git_seconds = histogram("git_seconds", "Time to serve a Git request", TRANSFER_BUCKETS, "op")
        self.fill_seconds = histogram("fill_seconds", "Time to fetch and publish a fill", TRANSFER_BUCKETS, "repo")
        self.visibility_read_seconds = histogram(
            "visibility_read_seconds", "Time to read the visibility record", REQUEST_BUCKETS
        )
        self.pack_build_seconds = histogram(
            "pack_build_seconds", "Time to build and check a derived pack", TRANSFER_BUCKETS, "phase"
        )

        self.active_readers = gauge("active_readers", "Git requests being served")
        self.fills_queued = gauge("fills_queued", "Fills waiting for a worker")
        self.fills_running = gauge("fills_running", "Fills in progress")
        self.main_age_seconds = gauge("main_age_seconds", "Time since upstream last confirmed the served main", "repo")
        self.main_refresh_state = gauge(
            "main_refresh_state", "1 for the state of the last main refresh, 0 for the others", "repo", "state"
        )
        self.cooldown_seconds = gauge("cooldown_seconds", "Time left before upstream is asked again", "repo")
        self.negative_entries = gauge("negative_entries", "Commits remembered as unavailable")
        self.tls_expiry_timestamp = gauge("tls_expiry_timestamp", "When the serving certificate expires, in Unix time")
        self.disk_bytes = gauge("disk_bytes", "Disk space used", "area")
        self.disk_free_bytes = gauge("disk_free_bytes", "Free space on the data volume")
        self.disk_available_bytes = gauge(
            "disk_available_bytes", "Space fills may still take, negative once the headroom is in use"
        )
        self.generations = gauge("generations", "Views retained", "repo")
        self.pins = gauge("pins", "Commits retained", "repo")

    def render(self) -> bytes:
        return generate_latest(_WithoutCreated(self.registry))
