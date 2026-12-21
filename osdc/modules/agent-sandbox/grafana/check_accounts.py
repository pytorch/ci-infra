#!/usr/bin/env python3
"""Check each Grafana group's account with its own token (README.md).

What only a group's token can show: a query on each of its datasources succeeds and one on
every other datasource on the instance is refused, creating a folder, a dashboard or an
annotation is refused, and dashboard search works. For the OSDC logs group, the sandbox's
own logs come back empty while other journal and event lines do not, and the admin token
finds the sandbox's journal in groups.yaml's logs_control datasource. Run it after
service_accounts.py, after any change to groups.yaml, and after rotating a token:

    GRAFANA_ADMIN_TOKEN=... GRAFANA_TOKEN_METRICS=... GRAFANA_TOKEN_OSDC_LOGS=... python3 check_accounts.py

The admin token only lists the instance's datasources, and deletes anything a group's
token was wrongly allowed to create. Exits 1 when any check fails.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
import uuid

import grafana_api

Check = tuple[bool, str]
# Grafana's answers when a token may not query a datasource.
REFUSED = frozenset({403, 404})
# Lines no logs group token may read: the sandbox fleet's journal, a node's journal before
# its fleet is known, journal shipped without a fleet, and the sandbox's namespaces' events.
HIDDEN = (
    '{fleet="ai-sandbox"}',
    '{fleet="unknown"}',
    '{unit="kubelet.service", fleet=""}',
    '{namespace="ai-sandbox"}',
    '{namespace="agent-sandbox-system"}',
)
# Lines it must read: another fleet's journal and another namespace's events.
SHOWN = ('{unit="kubelet.service"}', '{namespace="kube-system"}')
# How far back the logs checks look: a sandbox node may not have run in the last hour.
LOGS_SINCE = "now-24h"


def query(base: str, token: str, datasource: dict, since: str = "now-1h", **fields: object) -> tuple[int, dict]:
    """(status, the query's result) for one query on the datasource, from `since` to now."""
    body = {
        "from": since,
        "to": "now",
        "queries": [{"refId": "A", "datasource": {"uid": datasource["uid"], "type": datasource["type"]}, **fields}],
    }
    status, answer = grafana_api.call(base, token, "POST", "/api/ds/query", body)
    result = answer.get("results", {}).get("A", {}) if isinstance(answer, dict) else {}
    return status, result


def ok(status: int, result: dict) -> bool:
    return status == 200 and not result.get("error")


def rows(result: dict) -> list[list]:
    """Each frame's rows, first column first."""
    return [list(r) for f in result.get("frames", []) for r in zip(*f["data"]["values"], strict=True)]


def probe(datasource: dict) -> dict:
    """A query its plugin runs, so only a permission can refuse it."""
    if datasource["type"] == "prometheus":
        return {"expr": "vector(1)", "instant": True}
    if datasource["type"] == "loki":
        return {"expr": SHOWN[0], "queryType": "range", "maxLines": 1}
    return {"rawSql": "SELECT 1", "format": 1, "queryType": "table", "editorType": "sql"}


def check_datasources(base: str, token: str, group: grafana_api.Group, datasources: list[dict]) -> list[Check]:
    checks = []
    for datasource in datasources:
        status, result = query(base, token, datasource, **probe(datasource))
        name = datasource["name"]
        if name in group.datasources:
            checks.append((ok(status, result), f"{group.name}: {name} queries ({status} {result.get('error', '')})"))
        else:
            checks.append((status in REFUSED, f"{group.name}: {name} refused ({status})"))
    return checks


def check_writes(base: str, token: str, admin: str, group: grafana_api.Group, marker: str) -> list[Check]:
    """No write, whatever the server's flags; anything made is deleted with the admin token."""
    title = f"agent-sandbox-check-{marker}"
    attempts = [
        ("create a folder", "/api/folders", {"title": title}, lambda a: f"/api/folders/{a.get('uid')}"),
        (
            "create a dashboard",
            "/api/dashboards/db",
            {"dashboard": {"title": title}, "overwrite": False},
            lambda a: f"/api/dashboards/uid/{a.get('uid')}",
        ),
        (
            "create an annotation",
            "/api/annotations",
            {"text": title, "time": int(time.time() * 1000)},
            lambda a: f"/api/annotations/{a.get('id')}",
        ),
    ]
    checks = []
    for what, path, body, undo in attempts:
        status, answer = grafana_api.call(base, token, "POST", path, body)
        if 200 <= status < 300:
            grafana_api.call(base, admin, "DELETE", undo(answer if isinstance(answer, dict) else {}))
            checks.append((False, f"{group.name}: {what}: expected a refusal, got {status}"))
        else:
            checks.append((True, f"{group.name}: {what}: refused ({status})"))
    status, _ = grafana_api.call(base, token, "GET", "/api/search?type=dash-db&limit=1")
    checks.append((status == 200, f"{group.name}: dashboard search ({status})"))
    return checks


def check_logs(base: str, token: str, group: grafana_api.Group, datasource: dict) -> list[Check]:
    checks = []
    for selector in (*HIDDEN, *SHOWN):
        status, result = query(base, token, datasource, LOGS_SINCE, expr=selector, queryType="range", maxLines=5)
        lines = len(rows(result)) if ok(status, result) else None
        if selector in HIDDEN:
            checks.append((lines == 0, f"{group.name}: {selector} returns no line ({lines} {status})"))
        else:
            checks.append((bool(lines), f"{group.name}: {selector} returns lines ({lines} {status})"))
    return checks


def check_control(base: str, admin: str, group: grafana_api.Group, datasources: list[dict], name: str) -> Check:
    """The sandbox's journal is in the unrestricted datasource, so the logs group's empty
    answer for it shows its policy hides it, not that nothing was shipped or labelled."""
    selector = HIDDEN[0]
    control = next((d for d in datasources if d["name"] == name), None)
    status, result = (
        query(base, admin, control, LOGS_SINCE, expr=selector, queryType="range", maxLines=5) if control else (0, {})
    )
    lines = len(rows(result)) if ok(status, result) else None
    return bool(lines), f"{group.name}: {selector} has lines in {name} ({lines} {status})"


def run_checks(base: str, admin: str, tokens: dict[str, str], config: grafana_api.Config) -> list[Check]:
    status, datasources = grafana_api.call(base, admin, "GET", "/api/datasources")
    if status != 200:
        raise RuntimeError(f"listing datasources with the admin token: {status} {str(datasources)[:200]}")
    marker = uuid.uuid4().hex[:12]
    checks = []
    for group in config.groups:
        token = tokens[group.name]
        checks += check_datasources(base, token, group, datasources)
        checks += check_writes(base, token, admin, group, marker)
        for datasource in (d for d in datasources if d["name"] in group.datasources):
            if datasource["type"] == "loki":
                checks += check_logs(base, token, group, datasource)
                checks.append(check_control(base, admin, group, datasources, config.logs_control))
    return checks


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(description="Check each Grafana group's account with its token.").parse_args(argv)
    config = grafana_api.load()
    admin = os.environ.get("GRAFANA_ADMIN_TOKEN", "")
    tokens = {g.name: os.environ.get(g.token_env, "") for g in config.groups}
    missing = [g.token_env for g in config.groups if not tokens[g.name]]
    if not admin or missing:
        print(f"usage: GRAFANA_ADMIN_TOKEN=... and {', '.join(missing) or 'each group token'} set", file=sys.stderr)
        return 2
    try:
        checks = run_checks(config.url, admin, tokens, config)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for passed, message in checks:
        print(f"{'PASS' if passed else 'FAIL'} {message}")
    failed = sum(not passed for passed, _ in checks)
    print(f"{len(checks) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
