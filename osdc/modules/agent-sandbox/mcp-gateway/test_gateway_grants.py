"""Unit tests for signed grants: how the gateway knows which task is calling."""

import base64
import hashlib
import hmac
import json

import pytest
from gateway_grants import Calls, Grant, ServiceGrant, normalise, verify

KEY = b"k" * 32
GITHUB = {"github": {"repos": ["pytorch/pytorch"], "toolsets": ["issues"], "access": "read"}}


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def sign(doc, key=KEY, version="v1") -> str:
    """As dispatcher/mcp_grant.py signs (dispatcher/test_mcp_grant.py checks the two agree)."""
    signed = f"{version}.{_b64(json.dumps(doc).encode())}"
    return f"{signed}.{_b64(hmac.new(key, signed.encode(), hashlib.sha256).digest())}"


def doc(**overrides):
    return {"task_id": "aaaaaaaaaaaa", "pod_ip": "2600:1f18::5", "services": GITHUB, "expires_at": 200} | overrides


def test_a_valid_grant_names_its_task_and_services():
    grant = verify(sign(doc()), [KEY], "2600:1f18::5", now=100)
    assert grant == Grant(
        "aaaaaaaaaaaa", "2600:1f18::5", {"github": ServiceGrant(("pytorch/pytorch",), ("issues",), "read")}, 200
    )


def test_exclude_tools_are_read_and_default_to_none():
    services = {"github": {**GITHUB["github"], "exclude_tools": ["search_issues"]}}
    assert verify(sign(doc(services=services)), [KEY], "2600:1f18::5", now=100).services["github"].exclude_tools == (
        "search_issues",
    )
    assert verify(sign(doc()), [KEY], "2600:1f18::5", now=100).services["github"].exclude_tools == ()


def test_access_defaults_to_read():
    services = {"github": {"repos": ["pytorch/pytorch"], "toolsets": ["issues"]}}
    assert verify(sign(doc(services=services)), [KEY], "2600:1f18::5", now=100).services["github"].access == "read"


def test_the_source_must_be_the_grants_pod_in_any_written_form():
    token = sign(doc(pod_ip="2600:1f18:0:0::5"))
    assert verify(token, [KEY], "2600:1F18:0000::0005", now=100) is not None
    assert verify(token, [KEY], "2600:1f18::6", now=100) is None
    assert verify(token, [KEY], "not an address", now=100) is None
    v4 = sign(doc(pod_ip="10.0.0.5"))
    assert verify(v4, [KEY], "::ffff:10.0.0.5", now=100) is not None


def test_an_expired_grant_is_refused():
    assert verify(sign(doc()), [KEY], "2600:1f18::5", now=199) is not None
    assert verify(sign(doc()), [KEY], "2600:1f18::5", now=200) is None


def test_any_of_the_keys_verifies():
    """The Secret's previous-key keeps grants signed before a rotation working."""
    old = b"o" * 32
    assert verify(sign(doc(), key=old), [KEY, old], "2600:1f18::5", now=100) is not None
    assert verify(sign(doc(), key=old), [KEY], "2600:1f18::5", now=100) is None
    assert verify(sign(doc()), [], "2600:1f18::5", now=100) is None


@pytest.mark.parametrize(
    "token",
    [
        "",
        "v1.abc",
        "v1.a.b.c",
        sign(doc(), version="v2"),
        sign(doc())[:-2] + "AA",  # signature changed
        sign(doc()).replace("v1.", "v1.x", 1),  # payload changed
        "v1." + "A" * 20000 + ".sig",
        sign(["not", "an", "object"]),
        sign(doc(task_id="not-a-task")),
        sign(doc(pod_ip="nope")),
        sign(doc(expires_at="200")),
        sign(doc(expires_at=True)),
        sign(doc(services={})),
        sign(doc(services={"github": {"repos": "x", "toolsets": ["issues"]}})),
        sign(doc(services={"github": {**GITHUB["github"], "access": "write"}})),
        sign(doc(services={"github": {**GITHUB["github"], "access": 1}})),
        sign(doc(services={"github": {**GITHUB["github"], "repos": []}})),
        sign(doc(services={"github": {**GITHUB["github"], "toolsets": []}})),
        sign(doc(services={"github": {**GITHUB["github"], "exclude_tools": []}})),
        sign(doc(services={"github": {**GITHUB["github"], "exclude_tools": "search_issues"}})),
        sign(doc(services={"github": {**GITHUB["github"], "exclude_tools": ["a,b"]}})),
    ],
)
def test_a_malformed_or_tampered_grant_is_refused(token):
    assert verify(token, [KEY], "2600:1f18::5", now=100) is None


def test_normalise():
    assert normalise("2600:1F18:0:0::5") == "2600:1f18::5"
    assert normalise("::ffff:10.0.0.5") == "10.0.0.5"
    assert normalise("fe80::1%eth0") == "fe80::1"
    with pytest.raises(ValueError, match="nope"):
        normalise("nope")


def _grant(task="aaaaaaaaaaaa", expires_at=200):
    return Grant(task, "2600:1f18::5", {}, expires_at)


def test_calls_stop_at_the_cap_per_task():
    calls = Calls()
    assert [calls.count(_grant(), cap=2, now=0) for _ in range(3)] == [True, True, False]
    assert calls.count(_grant(task="bbbbbbbbbbbb"), cap=2, now=0)


def test_a_tasks_count_is_forgotten_once_its_grant_expires():
    calls = Calls()
    assert calls.count(_grant(expires_at=100), cap=1, now=0)
    assert not calls.count(_grant(expires_at=100), cap=1, now=50)
    calls.count(_grant(task="bbbbbbbbbbbb", expires_at=500), cap=1, now=100)
    assert calls.count(_grant(expires_at=300), cap=1, now=100)  # a new grant for the same id


# --- Another service's grant is its access alone -----------------------------------------


def test_another_services_grant_is_its_access_alone():
    """Only GitHub's grant has repositories and toolsets (dispatcher/manifest.py checks each
    service's fields); the gateway reads just the access of any other."""
    grant = verify(sign(doc(services={"demo": {"access": "read"}})), [KEY], "2600:1f18::5", now=100)
    assert grant.services == {"demo": ServiceGrant(access="read")}
    assert verify(sign(doc(services={"demo": {}})), [KEY], "2600:1f18::5", now=100).services["demo"].access == "read"


@pytest.mark.parametrize("value", [{"access": "write"}, ["read"]])
def test_another_services_grant_without_read_access_is_refused(value):
    assert verify(sign(doc(services={"demo": value})), [KEY], "2600:1f18::5", now=100) is None


# --- ClickHouse's grant names the databases a task reads ---------------------------------


def test_a_clickhouse_grant_carries_its_databases():
    services = {"clickhouse": {"access": "read", "tables": ["default.*", "ci.*"]}}
    grant = verify(sign(doc(services=services)), [KEY], "2600:1f18::5", now=100)
    assert grant.services == {"clickhouse": ServiceGrant(tables=("default.*", "ci.*"))}


@pytest.mark.parametrize(
    "value",
    [
        {"access": "read"},
        {"tables": []},
        {"tables": "default.*"},
        {"tables": [1]},
        {"tables": ["ci.*"], "access": "write"},
    ],
)
def test_a_clickhouse_grant_without_valid_tables_is_refused(value):
    """A grant signed before tables existed, or one the dispatcher should never have
    signed, opens nothing rather than reaching the server without its databases."""
    assert verify(sign(doc(services={"clickhouse": value})), [KEY], "2600:1f18::5", now=100) is None


def test_the_tables_format_is_the_dispatchers_to_check():
    """The grant is signed, so its tables are what dispatcher/manifest.py accepted."""
    services = {"clickhouse": {"tables": ["default.workflow_job"]}}
    grant = verify(sign(doc(services=services)), [KEY], "2600:1f18::5", now=100)
    assert grant.services == {"clickhouse": ServiceGrant(tables=("default.workflow_job",))}


def test_a_grant_may_name_a_private_repository_and_no_services():
    grant = verify(sign(doc(services={}, git_repo="pytorch/ciforge")), [KEY], "2600:1f18::5", now=100)
    assert (grant.services, grant.git_repo) == ({}, "pytorch/ciforge")


@pytest.mark.parametrize("overrides", [{"services": {}}, {"git_repo": 5}])
def test_a_grant_needs_services_or_a_repository(overrides):
    assert verify(sign(doc(**overrides)), [KEY], "2600:1f18::5", now=100) is None
