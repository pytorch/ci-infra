"""check_accounts.py against a stand-in for Grafana (conftest.py), set up right and then wrong."""

import check_accounts
import grafana_api
import pytest

CONFIG = grafana_api.load()


def run(monkeypatch, capsys, grafana, tokens=None):
    tokens = grafana.setup() if tokens is None else tokens
    monkeypatch.setenv("GRAFANA_ADMIN_TOKEN", grafana.ADMIN)
    for group in CONFIG.groups:
        if group.name in tokens:
            monkeypatch.setenv(group.token_env, tokens[group.name])
        else:
            monkeypatch.delenv(group.token_env, raising=False)
    status = check_accounts.main([])
    out = capsys.readouterr().out
    return status, [ln for ln in out.splitlines() if ln.startswith("FAIL")], out


def account(grafana, name):
    return next(a["id"] for a in grafana.accounts.values() if a["name"] == f"agent-sandbox-{name}")


def test_accounts_as_designed_pass_every_check(grafana, monkeypatch, capsys):
    status, failed, out = run(monkeypatch, capsys, grafana)
    assert (status, failed) == (0, [])
    assert 'PASS osdc-logs: {fleet="ai-sandbox"} returns no line' in out
    # Every datasource on the instance is tried with every group's token.
    queried = [p for m, p in grafana.calls if p == "/api/ds/query"]
    assert len(queried) >= len(grafana.datasources) * len(CONFIG.groups)


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda g: g.permissions["ch-broad"].update({account(g, "metrics"): "Query"}), "metrics: ClickHouse refused"),
        (
            lambda g: g.permissions["uid-grafanacloud-pytorchci-prom"].pop(account(g, "metrics")),
            "metrics: grafanacloud-pytorchci-prom",
        ),
        (lambda g: g.loki_lines.update({'{fleet="ai-sandbox"}': 2}), '{fleet="ai-sandbox"} returns no line'),
        (lambda g: g.loki_lines.update({'{fleet="unknown"}': 1}), '{fleet="unknown"} returns no line'),
        (lambda g: g.loki_lines.update({'{namespace="ai-sandbox"}': 1}), '{namespace="ai-sandbox"} returns no line'),
        (
            lambda g: g.loki_lines.update({'{unit="kubelet.service", fleet=""}': 1}),
            '{unit="kubelet.service", fleet=""} returns no line',
        ),
        (
            lambda g: g.control_lines.clear(),
            '{fleet="ai-sandbox"} has lines in grafanacloud-pytorchci-logs',
        ),
        (
            lambda g: g.datasources.remove(next(d for d in g.datasources if d["uid"] == "grafanacloud-logs")),
            '{fleet="ai-sandbox"} has lines in grafanacloud-pytorchci-logs',
        ),
        (lambda g: g.loki_lines.pop('{unit="kubelet.service"}'), '{unit="kubelet.service"} returns lines'),
        (lambda g: g.account_roles[account(g, "osdc-logs")].clear(), "osdc-logs: dashboard search"),
    ],
)
def test_accounts_that_differ_from_the_design_fail(grafana, monkeypatch, capsys, change, expected):
    tokens = grafana.setup()
    change(grafana)
    status, failed, _ = run(monkeypatch, capsys, grafana, tokens)
    assert status == 1
    assert any(expected in ln for ln in failed), failed


def test_a_write_that_goes_through_fails_and_is_undone(grafana, monkeypatch, capsys):
    tokens = grafana.setup()
    original = grafana.as_account

    def writable(account, route, body):
        if route == "POST /api/folders":
            return 200, {"uid": "f1", "title": body["title"]}
        if route == "POST /api/annotations":
            return 200, {"id": 7}
        return original(account, route, body)

    grafana.as_account = writable
    status, failed, _ = run(monkeypatch, capsys, grafana, tokens)
    assert status == 1
    assert any("create a folder: expected a refusal" in ln for ln in failed), failed
    assert {"/api/folders/f1", "/api/annotations/7"} <= set(grafana.deleted)


def test_every_groups_token_and_the_admin_token_are_needed(grafana, monkeypatch, capsys):
    monkeypatch.setenv("GRAFANA_ADMIN_TOKEN", grafana.ADMIN)
    for group in CONFIG.groups:
        monkeypatch.delenv(group.token_env, raising=False)
    monkeypatch.setenv("GRAFANA_TOKEN_METRICS", "x")
    assert check_accounts.main([]) == 2
    assert "GRAFANA_TOKEN_OSDC_LOGS" in capsys.readouterr().err
    monkeypatch.delenv("GRAFANA_ADMIN_TOKEN")
    assert check_accounts.main([]) == 2


def test_a_datasource_list_it_cannot_read_stops_it(grafana, monkeypatch, capsys):
    tokens = grafana.setup()
    monkeypatch.setattr(grafana, "ADMIN", "rotated")
    monkeypatch.setenv("GRAFANA_ADMIN_TOKEN", "admin-token")
    for group in CONFIG.groups:
        monkeypatch.setenv(group.token_env, tokens[group.name])
    assert check_accounts.main([]) == 1
    assert "401" in capsys.readouterr().err
