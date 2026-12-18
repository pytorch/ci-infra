"""make_roles.py: the ClickHouse roles a task's grant picks from, generated from grants.sql."""

from pathlib import Path

import make_roles

HERE = Path(__file__).resolve().parent
DBS = ["benchmark", "ci", "default", "infra_metrics", "materialized_views"]


def test_databases_are_read_from_grants_sql():
    assert make_roles.databases() == DBS


def test_role_names():
    assert make_roles.set_role(["materialized_views", "default"]) == "agent_sandbox_mcp_default__materialized_views"
    assert make_roles.database_role("ci") == "agent_sandbox_db_ci"


def test_every_non_empty_set_of_databases_has_one_role():
    roles = make_roles.set_roles(DBS)
    assert len(roles) == 31
    assert len(set(roles)) == 31
    assert make_roles.set_role(DBS) in roles
    assert all(r.startswith("agent_sandbox_mcp_") for r in roles)


def test_roles_sql_is_generated_from_grants_sql():
    """Rerun make_roles.py after adding or removing a database in grants.sql."""
    assert (HERE / "roles.sql").read_text() == make_roles.render(make_roles.databases())


def test_main_writes_roles_sql(monkeypatch, tmp_path):
    out = tmp_path / "roles.sql"
    monkeypatch.setattr(make_roles, "ROLES_FILE", out)
    make_roles.main()
    assert out.read_text() == (HERE / "roles.sql").read_text()


def test_roles_sql_gives_the_user_only_set_roles_and_no_default():
    text = make_roles.render(DBS)
    lines = text.splitlines()
    # The user keeps no grant of its own, from before roles or added by hand.
    assert "REVOKE ALL ON *.* FROM agent_sandbox_mcp;" in lines
    assert "SET DEFAULT ROLE NONE TO agent_sandbox_mcp;" in lines
    suffix = " TO agent_sandbox_mcp WITH REPLACE OPTION;"
    (to_user,) = [line for line in lines if line.startswith("GRANT ") and line.endswith(suffix)]
    granted = to_user.removeprefix("GRANT ").removesuffix(suffix).split(", ")
    assert sorted(granted) == sorted(make_roles.set_roles(DBS))
    assert lines.index("REVOKE ALL ON *.* FROM agent_sandbox_mcp;") < lines.index(to_user)


def test_each_set_role_holds_its_databases_roles():
    lines = make_roles.render(DBS).splitlines()
    assert (
        "GRANT agent_sandbox_db_default, agent_sandbox_db_materialized_views TO agent_sandbox_mcp_default__materialized_views WITH REPLACE OPTION;"
        in lines
    )
    assert "GRANT agent_sandbox_db_ci TO agent_sandbox_mcp_ci WITH REPLACE OPTION;" in lines
    creates = [line for line in lines if line.startswith("CREATE ROLE IF NOT EXISTS ")]
    assert len(creates) == 5 + 31


def test_a_rerun_replaces_every_role_membership():
    """Roles granted earlier (a database since removed, one granted by hand) do not survive:
    each role grant replaces the grantee's roles, and set roles hold no privilege of their own."""
    lines = make_roles.render(DBS).splitlines()
    role_grants = [line for line in lines if line.startswith("GRANT ")]
    assert role_grants
    assert all(line.endswith(" WITH REPLACE OPTION;") for line in role_grants)
    for role in make_roles.set_roles(DBS):
        assert f"REVOKE ALL ON *.* FROM {role};" in lines
