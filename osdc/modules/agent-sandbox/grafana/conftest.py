"""A stand-in for the Grafana HTTP API the scripts call, for their tests."""

from __future__ import annotations

import itertools
import re

import grafana_api
import pytest

FIXED_ROLES = {
    "fixed:dashboards:reader": "uid-dash",
    "fixed:folders:reader": "uid-fold",
    "fixed:dashboards:writer": "uid-dash-w",
}
OTHER_DATASOURCES = [
    {"uid": "grafanacloud-logs", "name": "grafanacloud-pytorchci-logs", "type": "loki"},
    {"uid": "ch-broad", "name": "ClickHouse", "type": "grafana-clickhouse-datasource"},
]


class FakeGrafana:
    """Answers `grafana_api.call(base, token, method, path, body)` as Grafana would with
    the instance's datasources, service accounts, roles and permissions in memory."""

    ADMIN = "admin-token"

    def __init__(self, config: grafana_api.Config | None = None):
        config = config or grafana_api.load()
        types = {"metrics": "prometheus", "osdc-logs": "loki"}
        self.datasources = [
            {"uid": f"uid-{n}", "name": n, "type": types[g.name]} for g in config.groups for n in g.datasources
        ] + list(OTHER_DATASOURCES)
        self.accounts: dict[int, dict] = {}
        self.tokens: dict[str, int] = {}  # token -> account id
        self.account_roles: dict[int, set[str]] = {}
        self.permissions: dict[str, dict[int, str]] = {d["uid"]: {} for d in self.datasources}
        self.ids = itertools.count(10)
        self.calls: list[tuple[str, str]] = []
        # What a group account's queries see: Loki lines per selector.
        self.loki_lines = {'{unit="kubelet.service"}': 5, '{namespace="kube-system"}': 3}
        # What the admin token sees in the stack's own, unrestricted Loki datasource.
        self.control_lines = {'{fleet="ai-sandbox"}': 4}
        self.created: list[tuple[str, object]] = []
        self.deleted: list[str] = []

    def add_account(self, name: str, role: str = "None") -> int:
        account_id = next(self.ids)
        self.accounts[account_id] = {"id": account_id, "name": name, "role": role}
        self.account_roles[account_id] = set()
        return account_id

    def setup(self) -> dict[str, str]:
        """Each group's account as service_accounts.py makes it, with a token: name -> token."""
        config = grafana_api.load()
        tokens = {}
        for group in config.groups:
            account = self.add_account(group.account)
            self.account_roles[account] = {FIXED_ROLES[r] for r in config.dashboard_roles}
            for d in self.datasources:
                if d["name"] in group.datasources:
                    self.permissions[d["uid"]][account] = "Query"
            tokens[group.name] = f"glsa_{group.name}"
            self.tokens[tokens[group.name]] = account
        return tokens

    def __call__(self, base: str, token: str, method: str, path: str, body: object = None) -> tuple[int, object]:  # noqa: ARG002 (grafana_api.call's signature)
        self.calls.append((method, path))
        route = f"{method} {path.split('?')[0]}"
        if token in self.tokens:
            return self.as_account(self.tokens[token], route, body)
        if token != self.ADMIN:
            return 401, {"message": "invalid API key"}
        if method == "DELETE":
            self.deleted.append(path)
            return 200, {"message": "deleted"}
        if route == "GET /api/datasources":
            return 200, self.datasources
        if route == "POST /api/ds/query":
            (query,) = body["queries"]
            n = self.control_lines.get(query["expr"], 0) if query["datasource"]["uid"] == "grafanacloud-logs" else 0
            return 200, {"results": {"A": {"status": 200, "frames": [frame(["l"] * n, [1] * n)] if n else []}}}
        if route == "GET /api/access-control/roles":
            return 200, [{"uid": uid, "name": name} for name, uid in FIXED_ROLES.items()]
        if route == "GET /api/serviceaccounts/search":
            query = re.search(r"query=([^&]+)", path)[1]
            found = [a for a in self.accounts.values() if query in a["name"]]
            return 200, {"totalCount": len(found), "serviceAccounts": found}
        if route == "POST /api/serviceaccounts":
            account_id = self.add_account(body["name"], body["role"])
            return 201, self.accounts[account_id]
        if m := re.fullmatch(r"PATCH /api/serviceaccounts/(\d+)", route):
            self.accounts[int(m[1])].update(body)
            return 200, self.accounts[int(m[1])]
        if m := re.fullmatch(r"POST /api/serviceaccounts/(\d+)/tokens", route):
            key = f"glsa_{body['name']}"
            self.tokens[key] = int(m[1])
            return 200, {"id": 1, "name": body["name"], "key": key}
        if m := re.fullmatch(r"GET /api/access-control/users/(\d+)/roles", route):
            names = {uid: name for name, uid in FIXED_ROLES.items()}
            return 200, [{"uid": u, "name": names[u]} for u in sorted(self.account_roles[int(m[1])])]
        if m := re.fullmatch(r"PUT /api/access-control/users/(\d+)/roles", route):
            self.account_roles[int(m[1])] = set(body["roleUids"])
            return 200, {"message": "User roles have been updated."}
        if m := re.fullmatch(r"GET /api/access-control/datasources/([\w-]+)", route):
            return 200, [
                {"userId": a, "isServiceAccount": True, "isManaged": True, "permission": p}
                for a, p in self.permissions[m[1]].items()
            ] + [{"builtInRole": "Admin", "isManaged": False, "permission": "Admin"}]
        if m := re.fullmatch(r"POST /api/access-control/datasources/([\w-]+)/users/(\d+)", route):
            if body["permission"]:
                self.permissions[m[1]][int(m[2])] = body["permission"]
            else:
                self.permissions[m[1]].pop(int(m[2]), None)
            return 200, {"message": "Permission updated"}
        return 404, {"message": f"no route {route}"}


@pytest.fixture
def grafana(monkeypatch):
    """A FakeGrafana every grafana_api.call reaches."""
    fake = FakeGrafana()
    monkeypatch.setattr(grafana_api, "call", fake)
    return fake


def frame(*columns):
    return {"schema": {"fields": [{"name": f"c{i}"} for i in range(len(columns))]}, "data": {"values": list(columns)}}


def _as_account(self, account: int, route: str, body: object) -> tuple[int, object]:
    """A group account: queries only where it holds Query, reads dashboards with its role,
    writes nothing."""
    if route == "GET /api/search":
        return (200, []) if FIXED_ROLES["fixed:dashboards:reader"] in self.account_roles[account] else (403, {})
    if route in ("POST /api/folders", "POST /api/dashboards/db", "POST /api/annotations"):
        return 403, {"message": "You'll need additional permissions to perform this action."}
    if route != "POST /api/ds/query":
        return 404, {"message": f"no route {route}"}
    (query,) = body["queries"]
    uid = query["datasource"]["uid"]
    if self.permissions.get(uid, {}).get(account) != "Query":
        return 403, {"message": "Access denied to data source"}
    kind = next(d["type"] for d in self.datasources if d["uid"] == uid)
    if kind == "prometheus":
        return 200, {"results": {"A": {"status": 200, "frames": [frame([1], [1.0])]}}}
    if kind == "loki":
        n = self.loki_lines.get(query["expr"], 0)
        return 200, {"results": {"A": {"status": 200, "frames": [frame(["l"] * n, [1] * n)] if n else []}}}
    return 200, {"results": {"A": {"status": 200, "frames": [frame([1])]}}}


FakeGrafana.as_account = _as_account
