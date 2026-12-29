"""The grants the dispatcher signs, checked with the gateway's own verifier."""

import base64
import json
import sys
from pathlib import Path

import manifest
import mcp_grant
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp-gateway"))
import gateway_grants  # the gateway's verifier, from its own directory

KEY = "k" * 44
GITHUB = (manifest.McpService("github", ("pytorch/pytorch",), ("issues",)),)


@pytest.fixture
def key_file(tmp_path, monkeypatch):
    path = tmp_path / "key"
    path.write_text(KEY + "\n")
    monkeypatch.setattr(mcp_grant, "KEY_FILE", str(path))
    return path


def test_the_gateway_verifies_what_the_dispatcher_signs(key_file):
    token = mcp_grant.sign("abc123abc123", "fd00::42", GITHUB, 2_000)
    grant = gateway_grants.verify(token, [KEY.encode()], "fd00::42", now=1_000)
    assert grant == gateway_grants.Grant(
        "abc123abc123",
        "fd00::42",
        {"github": gateway_grants.ServiceGrant(("pytorch/pytorch",), ("issues",), "read")},
        2_000,
    )
    assert gateway_grants.verify(token, [KEY.encode()], "fd00::43", now=1_000) is None


def test_the_grant_carries_only_the_task_pod_services_and_expiry(key_file):
    _, payload, _ = mcp_grant.sign("abc123abc123", "fd00::42", GITHUB, 2_000).split(".")
    doc = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    assert doc == {
        "task_id": "abc123abc123",
        "pod_ip": "fd00::42",
        "services": {"github": {"repos": ["pytorch/pytorch"], "toolsets": ["issues"], "access": "read"}},
        "expires_at": 2_000,
    }


def test_the_grant_carries_its_tool_exclusions(key_file):
    services = (manifest.McpService("github", ("pytorch/pytorch",), ("issues",), "read", ("search_issues",)),)
    token = mcp_grant.sign("abc123abc123", "fd00::42", services, 2_000)
    grant = gateway_grants.verify(token, [KEY.encode()], "fd00::42", now=1_000)
    assert grant.services["github"].exclude_tools == ("search_issues",)


def test_no_key_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_grant, "KEY_FILE", str(tmp_path / "missing"))
    with pytest.raises(mcp_grant.GrantError, match="key"):
        mcp_grant.sign("abc123abc123", "fd00::42", GITHUB, 2_000)
    (tmp_path / "missing").write_text("\n")
    with pytest.raises(mcp_grant.GrantError, match="key"):
        mcp_grant.sign("abc123abc123", "fd00::42", GITHUB, 2_000)
    (tmp_path / "missing").write_bytes(b"\xff\xfe not text")
    with pytest.raises(mcp_grant.GrantError, match="key"):
        mcp_grant.sign("abc123abc123", "fd00::42", GITHUB, 2_000)


def test_every_service_has_its_grant_fields():
    assert set(manifest.MCP_GRANT_FIELDS) == set(manifest.MCP_SERVICES)


def test_the_gateway_reads_another_services_grant_as_its_access(key_file):
    token = mcp_grant.sign("abc123abc123", "fd00::42", (manifest.McpService("demo"),), 2_000)
    grant = gateway_grants.verify(token, [KEY.encode()], "fd00::42", now=1_000)
    assert grant.services == {"demo": gateway_grants.ServiceGrant(access="read")}


def test_the_gateway_verifies_a_clickhouse_grant(key_file):
    service = manifest.McpService("clickhouse", tables=("default.*", "ci.*"))
    token = mcp_grant.sign("abc123abc123", "fd00::42", (service,), 2_000)
    grant = gateway_grants.verify(token, [KEY.encode()], "fd00::42", now=1_000)
    assert grant.services == {"clickhouse": gateway_grants.ServiceGrant(tables=("default.*", "ci.*"))}


def test_a_private_clone_grant_names_its_repository_and_may_name_no_services(key_file):
    token = mcp_grant.sign("abc123abc123", "fd00::42", (), 2_000, "pytorch/ciforge")
    grant = gateway_grants.verify(token, [KEY.encode()], "fd00::42", now=1_000)
    assert (grant.services, grant.git_repo) == ({}, "pytorch/ciforge")
