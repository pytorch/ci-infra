"""service_accounts.py against a stand-in for Grafana (conftest.py)."""

import subprocess

import grafana_api
import pytest
import service_accounts

CONFIG = grafana_api.load()


def run(monkeypatch, capsys, *args, token="admin-token"):  # noqa: S107 (the stand-in's token)
    monkeypatch.setenv("GRAFANA_ADMIN_TOKEN", token)
    status = service_accounts.main(list(args))
    return status, capsys.readouterr()


def queryable(grafana, account_id):
    return sorted(d["name"] for d in grafana.datasources if grafana.permissions[d["uid"]].get(account_id) == "Query")


def test_a_first_run_makes_each_groups_account_as_groups_yaml_says(grafana, monkeypatch, capsys):
    status, out = run(monkeypatch, capsys)
    assert status == 0
    by_name = {a["name"]: a for a in grafana.accounts.values()}
    for group in CONFIG.groups:
        account = by_name[group.account]
        assert account["role"] == "None"
        assert queryable(grafana, account["id"]) == sorted(group.datasources)
        assert grafana.account_roles[account["id"]] == {"uid-dash", "uid-fold"}
    assert "created agent-sandbox-metrics" in out.out
    assert not grafana.tokens


def test_a_rerun_with_no_change_changes_nothing(grafana, monkeypatch, capsys):
    run(monkeypatch, capsys)
    grafana.calls.clear()
    status, out = run(monkeypatch, capsys)
    assert status == 0
    assert out.out.strip().endswith("no change")
    assert not [c for c in grafana.calls if c[0] != "GET"]


def test_what_was_added_by_hand_is_removed(grafana, monkeypatch, capsys):
    run(monkeypatch, capsys)
    metrics = next(a["id"] for a in grafana.accounts.values() if a["name"] == "agent-sandbox-metrics")
    grafana.permissions["ch-broad"][metrics] = "Query"
    grafana.permissions["uid-grafanacloud-pytorchci-prom"][metrics] = "Edit"
    grafana.account_roles[metrics].add("uid-dash-w")
    grafana.accounts[metrics]["role"] = "Viewer"
    status, out = run(monkeypatch, capsys)
    assert status == 0
    assert queryable(grafana, metrics) == ["grafanacloud-pytorchci-prom"]
    assert "ch-broad" not in {u for u, p in grafana.permissions.items() if metrics in p}
    assert grafana.account_roles[metrics] == {"uid-dash", "uid-fold"}
    assert grafana.accounts[metrics]["role"] == "None"
    assert "ClickHouse: removed" in out.out


def test_a_missing_datasource_stops_it_before_any_change(grafana, monkeypatch, capsys):
    grafana.datasources = [d for d in grafana.datasources if d["name"] != "osdc-logs-agent-sandbox"]
    status, out = run(monkeypatch, capsys)
    assert status == 1
    assert "osdc-logs-agent-sandbox" in out.err
    assert not grafana.accounts


class Kubectl:
    """Records each kubectl run: its arguments and its stdin; `fail` names contexts that fail."""

    def __init__(self, fail=()):
        self.runs = []
        self.fail = set(fail)

    def __call__(self, args, *, input, capture_output, text, check):
        assert (capture_output, text, check) == (True, True, False)
        self.runs.append((args, input))
        context = args[args.index("--context") + 1]
        if context in self.fail:
            return subprocess.CompletedProcess(args, 1, "", f"error: context {context} unreachable")
        return subprocess.CompletedProcess(args, 0, f"kind: Secret # from {context}", "")


@pytest.fixture
def kubectl(monkeypatch):
    fake = Kubectl()
    monkeypatch.setattr(service_accounts.subprocess, "run", fake)
    return fake


def test_mint_stores_the_token_on_each_context_and_never_prints_it(grafana, kubectl, monkeypatch, capsys):
    """Applied rather than created, so the same run replaces the Secret when rotating."""
    run(monkeypatch, capsys)
    status, out = run(monkeypatch, capsys, "--mint", "osdc-logs", "--context", "c1", "--context", "c2")
    assert status == 0
    ((token, account),) = grafana.tokens.items()
    assert grafana.accounts[account]["name"] == "agent-sandbox-osdc-logs"
    secret = ["create", "secret", "generic", "grafana-osdc-logs-token", "-n", "ai-sandbox"]
    for context, (create, apply) in zip(
        ("c1", "c2"), zip(kubectl.runs[::2], kubectl.runs[1::2], strict=True), strict=True
    ):
        assert create == (
            [
                "kubectl",
                "--context",
                context,
                *secret,
                "--from-file=token=/dev/stdin",
                "--dry-run=client",
                "-o",
                "yaml",
            ],
            token,
        )
        assert apply == (["kubectl", "--context", context, "apply", "-f", "-"], f"kind: Secret # from {context}")
        assert f"agent-sandbox-osdc-logs token stored on {context}" in out.out
        assert f"kubectl --context {context} rollout restart deployment/grafana-osdc-logs-mcp-server" in out.out
    assert not any(token in " ".join(args) for args, _ in kubectl.runs)
    assert token not in out.out + out.err


def test_a_context_that_fails_stops_it_with_kubectls_error(grafana, kubectl, monkeypatch, capsys):
    run(monkeypatch, capsys)
    kubectl.fail = {"c1"}
    status, out = run(monkeypatch, capsys, "--mint", "metrics", "--context", "c1")
    assert status == 1
    assert "c1: error: context c1 unreachable" in out.err
    ((token, _),) = grafana.tokens.items()
    assert token not in out.out + out.err


def test_mint_needs_a_context(grafana, kubectl, monkeypatch, capsys):
    """Without one, the token would be made and stored nowhere."""
    run(monkeypatch, capsys)
    with pytest.raises(SystemExit):
        run(monkeypatch, capsys, "--mint", "metrics")
    assert not grafana.tokens


def test_mint_needs_an_existing_account_and_a_known_group(grafana, kubectl, monkeypatch, capsys):
    assert run(monkeypatch, capsys, "--mint", "metrics", "--context", "c1")[0] == 1
    with pytest.raises(SystemExit):
        run(monkeypatch, capsys, "--mint", "tempo", "--context", "c1")
    assert not grafana.tokens


def test_it_needs_the_admin_token(grafana, monkeypatch, capsys):
    monkeypatch.delenv("GRAFANA_ADMIN_TOKEN", raising=False)
    assert service_accounts.main([]) == 2
    assert "GRAFANA_ADMIN_TOKEN" in capsys.readouterr().err


def test_a_refused_call_stops_it(grafana, monkeypatch, capsys):
    status, out = run(monkeypatch, capsys, token="wrong")
    assert status == 1
    assert "401" in out.err
