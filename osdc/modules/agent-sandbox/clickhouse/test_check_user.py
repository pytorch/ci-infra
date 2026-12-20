"""check_user.py against a stand-in for ClickHouse, configured right and then wrong."""

import ast
import hashlib
import itertools
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import check_user
import make_roles
import pytest
import yaml

TABLES = check_user.allowlist()
DBS = sorted({d for d, _ in TABLES})
ALL = make_roles.set_role(DBS)
# set role -> the databases it reads
SETS = {make_roles.set_role(s): set(s) for n in range(1, len(DBS) + 1) for s in itertools.combinations(DBS, n)}


def body(data, names=("c",)):
    return 0, json.dumps({"meta": [{"name": n} for n in names], "data": data})


class FakeClickHouse:
    """Answers as the user in user.sql with the roles in roles.sql and the grants in
    grants.sql would, unless a test changes an answer: `answers` maps a statement's start
    to (code, body) under any role, `reads` maps each role the user holds to the databases
    it reads (None: no role)."""

    def __init__(self):
        self.user = check_user.USER
        self.sent = []
        self.roles = []
        self.answers = {}
        if self.user == check_user.GRAFANA_USER:
            # One role, the one for every database, held by default: the plugin names none.
            self.reads = {None: set(DBS), ALL: set(DBS)}
            self.default_roles = [ALL]
        else:
            self.reads = {None: set(), **SETS}
            self.default_roles = []
        self.settings = {name: (value, 1) for name, value in check_user.profile().items()}
        self.timeout = "30"  # the Grafana user's max_execution_time, which a query may lower

    def run_as(self, role):
        return lambda sql: self(sql, role)

    def __call__(self, sql, role=None):
        self.sent.append(sql)
        self.roles.append(role)
        for start, answer in self.answers.items():
            if sql.startswith(start):
                return answer
        if role not in self.reads:
            return 512, f"Role {role} should be granted to set as a current"
        reads = self.reads[role]
        if sql == "SELECT value FROM system.settings WHERE name = 'max_execution_time'":
            return body([[self.timeout]])
        if sql.startswith("SELECT name, value, readonly FROM system.settings"):
            return body([[n, v, f] for n, (v, f) in self.settings.items()])
        if "FROM system.quota_usage" in sql:
            return body([[3600, *(str(x) for x in check_user.quota())]])
        if sql.startswith(("INSERT", "CREATE", "ALTER", "DROP", "TRUNCATE", "KILL")):
            return 164, "Cannot execute query in readonly mode"
        if sql.startswith("GRANT"):
            return 497, "Not enough privileges"
        if sql.startswith("SELECT * FROM") and any(f"{d}.{t} " in sql for d, t in TABLES):
            return body([]) if any(f"{d}.{t} " in sql for d, t in TABLES if d in reads) else (497, "no")
        if "url(" in sql or "s3(" in sql or "remote(" in sql:
            return 164, "Table functions are forbidden in readonly mode"
        if self.user == check_user.GRAFANA_USER and (m := re.search(r"SETTINGS max_execution_time = (\d+)$", sql)):
            return body([[1]]) if 1 <= int(m[1]) <= 30 else (452, "Setting max_execution_time shouldn't be ...")
        if "SETTINGS" in sql:
            return 164, "Cannot modify setting in readonly mode"
        if "sleepEachRow" in sql:
            return 159, "Timeout exceeded"
        if sql.startswith(("SELECT * FROM", "SHOW PROCESSLIST")):
            return 497, "Not enough privileges"
        if sql == "SELECT 1":
            return body([[1]])
        if sql == "SELECT defaultRoles()":
            return body([[self.default_roles]])
        if sql == "SHOW GRANTS":
            return body([[f"GRANT {', '.join(sorted(r for r in self.reads if r))} TO {self.user}"]])
        if sql == "SHOW GRANTS FINAL":
            return body([[f"GRANT SELECT ON {d}.{t} TO {self.user}"] for d, t in TABLES])
        if sql.startswith("SELECT database, name, engine FROM system.tables"):
            return body([[d, t, "SharedReplacingMergeTree"] for d, t in TABLES if d in reads])
        if sql.startswith("SELECT database, name FROM system.tables"):
            return body([[d, t] for d, t in TABLES if d in reads])
        raise AssertionError(f"unexpected statement: {sql}")


def failures(fake):
    return [m for ok, m in check_user.run_checks(fake.run_as, TABLES) if not ok]


@pytest.fixture
def grafana(monkeypatch):
    """check_user.py run with --user agent_sandbox_grafana."""
    monkeypatch.setattr(check_user, "USER", check_user.GRAFANA_USER)
    monkeypatch.setattr(check_user, "USER_FILE", check_user.USER_FILES[check_user.GRAFANA_USER])


def test_the_allowlist_is_the_reviewed_tables():
    assert len(TABLES) == 50
    assert tuple(check_user.BIG_TABLE.split(".")) in TABLES
    assert not {("default", "all_query_logs"), ("misc", "runner_cost")} & set(TABLES)


def test_the_profile_and_quota_are_read_from_user_sql():
    settings = check_user.profile()
    assert settings["readonly"] == "1"
    assert {"max_execution_time", "max_memory_usage", "max_result_bytes"} <= set(settings)
    assert check_user.quota()[0] > 0


@pytest.mark.parametrize("text", ["CREATE SETTINGS PROFILE p SETTINGS\n    max_threads = 8 CONST;\n", ""])
def test_a_user_sql_without_read_only_or_a_quota_is_refused(tmp_path, text):
    path = tmp_path / "user.sql"
    path.write_text(text)
    with pytest.raises(ValueError, match="readonly"):
        check_user.profile(path)
    with pytest.raises(ValueError, match="quota"):
        check_user.quota(path)


def test_the_integration_test_checks_against_this_allowlist():
    """Its ClickHouse step compares SHOW GRANTS and the tables the user sees to a hash of
    this file's grants; a change here must update it."""
    osdc = Path(__file__).resolve().parents[3]
    template = (osdc / "integration-tests" / "workflows" / "integration-test.yaml.tpl").read_text()
    (recorded,) = re.findall(r'GRANTS_SHA256 = "([0-9a-f]{64})"', template)
    lines = sorted(f"GRANT SELECT ON {d}.{t} TO agent_sandbox_mcp" for d, t in TABLES)
    assert recorded == hashlib.sha256("\n".join(lines).encode()).hexdigest()


def _template():
    osdc = Path(__file__).resolve().parents[3]
    return (osdc / "integration-tests" / "workflows" / "integration-test.yaml.tpl").read_text()


def test_the_integration_test_checks_against_these_roles():
    """Its ClickHouse step compares the user's roles (SHOW GRANTS) to a hash of roles.sql's
    set roles; a database added or removed must update it."""
    (recorded,) = re.findall(r'ROLES_SHA256 = "([0-9a-f]{64})"', _template())
    roles = make_roles.set_roles(make_roles.databases())
    assert recorded == hashlib.sha256("\n".join(sorted(roles)).encode()).hexdigest()


def test_the_integration_test_is_granted_every_database_but_one():
    """So it can show both that its databases read and that the one left out is refused."""
    capability = (
        Path(__file__).resolve().parents[1] / "kubernetes/base/capabilities/osdc-integration-test-mcp-clickhouse.yaml"
    )
    tables = yaml.safe_load(capability.read_text())["sandbox"]["mcp_services"]["clickhouse"]["tables"]
    granted = [t.removesuffix(".*") for t in tables]
    template = _template()
    (recorded,) = re.findall(r"GRANTED = (\[[^]]*\])", template)
    assert sorted(granted) == ast.literal_eval(recorded)
    (denied,) = re.findall(r"SELECT count\(\) FROM ([a-z_]+)\.([a-z_]+)", template)
    assert sorted([*granted, denied[0]]) == make_roles.databases()
    assert denied in TABLES
    assert f'"{make_roles.set_role(granted)}"' in template


def test_the_integration_test_checks_against_this_profile():
    """Its ClickHouse step reads the user's settings and compares them to a hash of
    user.sql's profile; a change to the profile must update both."""
    osdc = Path(__file__).resolve().parents[3]
    template = (osdc / "integration-tests" / "workflows" / "integration-test.yaml.tpl").read_text()
    settings = check_user.profile()
    (names,) = re.findall(r"FROM system\.settings WHERE name IN \(([^)]*)\)", template)
    assert sorted(n.strip(" '") for n in names.split(",")) == sorted(settings)
    (recorded,) = re.findall(r'SETTINGS_SHA256 = "([0-9a-f]{64})"', template)
    lines = sorted(f"{n} = {v}" for n, v in settings.items())
    assert recorded == hashlib.sha256("\n".join(lines).encode()).hexdigest()


@pytest.mark.parametrize(
    "line",
    [
        "GRANT SELECT ON default.* TO agent_sandbox_db_default;",
        "GRANT SELECT ON default.push TO agent_sandbox_mcp;",
        "GRANT SELECT ON default.push TO agent_sandbox_db_ci;",
    ],
)
def test_a_grant_that_is_not_a_select_on_one_table_to_its_databases_role_is_refused(tmp_path, line):
    path = tmp_path / "grants.sql"
    path.write_text(line + "\n")
    with pytest.raises(ValueError, match="one table"):
        check_user.allowlist(path)


def test_a_user_as_designed_passes_every_check():
    fake = FakeClickHouse()
    assert failures(fake) == []
    # Nothing it sent could write, even had the user allowed it: the INSERT copies no rows,
    # the DDL names a scratch table, and nothing drops or truncates.
    (insert,) = [s for s in fake.sent if s.startswith("INSERT")]
    assert insert.endswith(" WHERE 0")
    ddl = [s for s in fake.sent if s.startswith(("CREATE", "ALTER"))]
    assert ddl
    assert all("agent_sandbox_mcp_check_" in s for s in ddl)
    assert not [s for s in fake.sent if s.startswith(("DROP TABLE default.", "TRUNCATE"))]


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"settings": {"max_threads": ("8", 0)}}, "max_threads"),
        ({"settings": {"max_memory_usage": ("0", 1)}}, "max_memory_usage = 0"),
        ({"settings": {"readonly": ("0", 1)}}, "readonly = 0"),
        ({"drop": "max_result_bytes"}, "max_result_bytes = missing"),
        ({"answers": {"SELECT duration": body([])}}, "quota: none"),
        ({"answers": {"SELECT duration": body([[3600, "3000", "1", 1]])}}, "quota:"),
        ({"answers": {"SELECT duration": (497, "no")}}, "could not read it"),
        ({"answers": {"SELECT duration": body([[3600, "30000", "200000000000", None]])}}, "None"),
        ({"answers": {"SELECT name, value": (497, "no")}}, "could not read them"),
        ({"answers": {"INSERT": body([])}}, "INSERT"),
        ({"answers": {"GRANT": body([])}}, "GRANT"),
        ({"answers": {"SELECT * FROM default.workflow_job ": (497, "no")}}, "default.workflow_job"),
        ({"answers": {"SELECT * FROM misc.runner_cost": body([])}}, "misc.runner_cost"),
        ({"answers": {"SELECT * FROM url(": (1000, "Connection refused")}}, "url()"),
        ({"answers": {"SELECT 1 SETTINGS max_execution_time": body([[1]])}}, "raising a limit"),
        ({"answers": {"SELECT count() FROM (SELECT 1": body([[1000000]])}}, "max_execution_time"),
        ({"answers": {"SELECT * FROM system.processes": body([])}}, "system.processes"),
        ({"answers": {"SHOW PROCESSLIST": body([])}}, "SHOW PROCESSLIST"),
        (
            {"answers": {"SHOW GRANTS FINAL": body([["GRANT SELECT ON misc.runner_cost TO agent_sandbox_mcp"]])}},
            "extra",
        ),
        ({"answers": {"SHOW GRANTS FINAL": (81, "x")}}, "SHOW GRANTS FINAL failed"),
        ({"answers": {"SHOW GRANTS": (81, "x")}}, "SHOW GRANTS failed"),
        ({"answers": {"SELECT database, name, engine": body([])}}, "missing"),
        ({"answers": {"SELECT database, name, engine": (497, "no")}}, "engines"),
        (
            {
                "answers": {
                    "KILL": body([["killed", "q", "default", "SELECT 1"]], ("kill_status", "query_id", "user", "query"))
                }
            },
            "1 of their queries listed",
        ),
        ({"answers": {"KILL": (159, "slow")}}, "unexpected 159"),
    ],
)
def test_a_user_that_differs_from_the_design_fails(change, expected):
    fake = FakeClickHouse()
    fake.settings.update(change.get("settings", {}))
    fake.settings.pop(change.get("drop", ""), None)
    fake.answers.update(change.get("answers", {}))
    failed = failures(fake)
    assert any(expected in m for m in failed), failed


def _direct_grant(fake):
    roles = ", ".join(sorted(SETS))
    fake.answers["SHOW GRANTS"] = body(
        [["GRANT SELECT ON default.push TO agent_sandbox_mcp"], [f"GRANT {roles} TO agent_sandbox_mcp"]]
    )


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (_direct_grant, "direct grants ['GRANT SELECT ON default.push TO agent_sandbox_mcp']"),
        (lambda fake: fake.reads.pop(make_roles.set_role(["ci"])), "missing ['agent_sandbox_mcp_ci']"),
        (lambda fake: fake.reads.update({make_roles.set_role(["ci"]): {"ci", "default"}}), "agent_sandbox_mcp_ci"),
        (lambda fake: fake.reads.update({None: {"default"}}), "no role: reads ['default."),
        (
            lambda fake: fake.reads.update({make_roles.database_role("ci"): {"ci"}}),
            "per-database roles usable: ['agent_sandbox_db_ci']",
        ),
    ],
)
def test_roles_that_differ_from_the_design_fail(change, expected):
    fake = FakeClickHouse()
    change(fake)
    failed = failures(fake)
    assert any(expected in m for m in failed), failed


def test_the_checks_run_under_the_role_for_every_database_and_each_set_role():
    fake = FakeClickHouse()
    failures(fake)
    assert set(fake.roles) == {None, *SETS, *(make_roles.database_role(d) for d in DBS)}
    big = check_user.BIG_TABLE
    insert = f"INSERT INTO {big} SELECT * FROM {big} WHERE 0"  # noqa: S608 (constants)
    assert fake.roles[fake.sent.index(insert)] == ALL


def test_a_kill_that_lists_another_users_query_fails_even_if_it_cannot_stop_it():
    fake = FakeClickHouse()
    fake.answers["KILL"] = body(
        [["cant_kill", "q", "default", "SELECT 1"]], ("kill_status", "query_id", "user", "query")
    )
    assert any("1 of their queries listed" in m for m in failures(fake))


def test_a_kill_that_lists_nothing_passes():
    fake = FakeClickHouse()
    fake.answers["KILL"] = body([], ("kill_status", "query_id", "user", "query"))
    assert failures(fake) == []


def test_a_table_the_user_could_create_is_dropped_again():
    fake = FakeClickHouse()
    fake.answers["CREATE"] = body([])
    fake.answers["DROP TABLE IF EXISTS"] = body([])
    assert any("CREATE" in m for m in failures(fake))
    assert any(s.startswith("DROP TABLE IF EXISTS default.agent_sandbox_mcp_check_") for s in fake.sent)


class ClickHouseHttp(BaseHTTPRequestHandler):
    redirected: ClassVar[list] = []

    def do_POST(self):
        sql = self.rfile.read(int(self.headers["Content-Length"])).decode()
        if self.path.startswith("/elsewhere"):
            ClickHouseHttp.redirected.append(self.headers.get("X-ClickHouse-Key"))
        ClickHouseHttp.seen = (self.path, self.headers, sql)
        if sql == "REDIRECT":
            self.send_response(307)
            self.send_header("Location", "/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        ok = sql == "SELECT 1"
        payload = b'{"data": [[1]]}' if ok else b"Code: 497. Not enough privileges"
        self.send_response(200 if ok else 500)
        if not ok:
            self.send_header("X-ClickHouse-Exception-Code", "497")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt, *args):
        pass


@pytest.fixture
def clickhouse(monkeypatch):
    for proxy in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(proxy, raising=False)
    server = ThreadingHTTPServer(("127.0.0.1", 0), ClickHouseHttp)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/"
    server.shutdown()
    server.server_close()


def test_query_sends_the_users_credential_and_reads_the_error_code(clickhouse):
    assert check_user.query("SELECT 1", clickhouse, "pw") == (0, '{"data": [[1]]}')
    path, headers, _ = ClickHouseHttp.seen
    assert path == "/?default_format=JSONCompact"
    assert headers["X-ClickHouse-User"] == "agent_sandbox_mcp"
    assert headers["X-ClickHouse-Key"] == "pw"
    assert check_user.query("SELECT 2", clickhouse, "pw") == (497, "Code: 497. Not enough privileges")


def test_query_names_the_role_to_run_with(clickhouse):
    assert check_user.query("SELECT 1", clickhouse, "pw", role="agent_sandbox_mcp_ci")[0] == 0
    path, _, _ = ClickHouseHttp.seen
    assert path == "/?default_format=JSONCompact&role=agent_sandbox_mcp_ci"


def test_a_redirect_is_not_followed(clickhouse):
    code, _ = check_user.query("REDIRECT", clickhouse, "pw")
    assert code != 0
    assert ClickHouseHttp.redirected == []


def test_main_needs_the_url_and_password(monkeypatch, capsys):
    monkeypatch.delenv("CLICKHOUSE_URL", raising=False)
    monkeypatch.delenv("CLICKHOUSE_PASSWORD", raising=False)
    assert check_user.main([]) == 2
    assert "usage" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("https://clickhouse.invalid:8443", True),
        ("http://127.0.0.1:8123/", True),
        ("http://[::1]:8123/", True),
        ("http://clickhouse.invalid:8443", False),
        ("ftp://clickhouse.invalid", False),
        ("clickhouse.invalid:8443", False),
    ],
)
def test_the_password_goes_only_over_https_or_to_this_machine(monkeypatch, capsys, url, allowed):
    assert check_user.url_allowed(url) is allowed
    if not allowed:
        monkeypatch.setenv("CLICKHOUSE_URL", url)
        monkeypatch.setenv("CLICKHOUSE_PASSWORD", "pw")
        assert check_user.main([]) == 2
        assert "usage" in capsys.readouterr().err


@pytest.mark.parametrize(("answers", "status"), [({}, 0), ({"SHOW GRANTS": (81, "x")}, 1)])
def test_main_prints_each_check_and_fails_on_any(monkeypatch, capsys, answers, status):
    fake = FakeClickHouse()
    fake.answers.update(answers)
    monkeypatch.setenv("CLICKHOUSE_URL", "https://clickhouse.invalid:8443")
    monkeypatch.setenv("CLICKHOUSE_PASSWORD", "pw")
    monkeypatch.setattr(check_user, "query", lambda sql, url, password, role=None: fake(sql, role))
    assert check_user.main([]) == status
    out = capsys.readouterr().out
    assert "PASS settings: readonly = 1, fixed" in out
    assert ("0 failed" in out) == (status == 0)


def test_grafana_user_sql_has_user_sqls_limits_but_a_lowerable_timeout():
    """Every CONST setting and the quota at user.sql's values; max_execution_time is the one
    setting a query may change (the Grafana ClickHouse plugin sets it), within 1..30."""
    grafana_file = check_user.USER_FILES[check_user.GRAFANA_USER]
    want = check_user.profile()
    assert check_user.profile(grafana_file) == {k: v for k, v in want.items() if k != "max_execution_time"}
    assert "    max_execution_time = 30 MIN 1 MAX 30 CHANGEABLE_IN_READONLY,\n" in grafana_file.read_text()
    assert check_user.quota(grafana_file) == check_user.quota()


def test_grafana_user_sql_holds_the_role_for_every_database_by_default():
    """Adding or removing a database in grants.sql renames that role, so the file must follow."""
    text = check_user.USER_FILES[check_user.GRAFANA_USER].read_text()
    role = make_roles.set_role(make_roles.databases())
    assert f"GRANT {role} TO agent_sandbox_grafana WITH REPLACE OPTION;" in text
    assert f"SET DEFAULT ROLE {role} TO agent_sandbox_grafana;" in text
    assert "REVOKE ALL ON *.* FROM agent_sandbox_grafana;" in text


def test_the_grafana_user_as_designed_passes_every_check(grafana):
    fake = FakeClickHouse()
    assert failures(fake) == []
    # It is checked as the plugin queries: naming no role.
    assert set(fake.roles) == {None, make_roles.set_role([DBS[0]])}
    assert "SELECT 1 SETTINGS max_execution_time = 10" in fake.sent


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda fake: setattr(fake, "default_roles", []), "default role: []"),
        (lambda fake: fake.reads.update({make_roles.set_role(DBS[:1]): set(DBS[:1])}), "other set roles usable"),
        (
            lambda fake: fake.answers.update({"SELECT 1 SETTINGS max_execution_time = 31": body([[1]])}),
            "max_execution_time = 31",
        ),
        (lambda fake: setattr(fake, "timeout", "60"), "max_execution_time is 60"),
        (
            lambda fake: fake.answers.update({"SELECT 1 SETTINGS max_execution_time = 0": body([[1]])}),
            "max_execution_time = 0",
        ),
        (
            lambda fake: fake.answers.update({"SELECT 1 SETTINGS max_execution_time = 10": (452, "no")}),
            "max_execution_time = 10",
        ),
        (
            lambda fake: fake.answers.update(
                {
                    "SHOW GRANTS": body(
                        [
                            ["GRANT SELECT ON default.push TO agent_sandbox_grafana"],
                            [f"GRANT {ALL} TO agent_sandbox_grafana"],
                        ]
                    )
                }
            ),
            "direct grants",
        ),
    ],
)
def test_a_grafana_user_that_differs_from_the_design_fails(grafana, change, expected):
    fake = FakeClickHouse()
    change(fake)
    failed = failures(fake)
    assert any(expected in m for m in failed), failed


def test_main_checks_the_user_it_is_given(monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(check_user, "USER", check_user.USER)
    monkeypatch.setattr(check_user, "USER_FILE", check_user.USER_FILE)
    monkeypatch.setenv("CLICKHOUSE_URL", "https://clickhouse.invalid:8443")
    monkeypatch.setenv("CLICKHOUSE_PASSWORD", "pw")

    def query(sql, url, password, role=None):
        if not seen:
            seen.append(check_user.USER)
            fake = FakeClickHouse()
            seen.append(fake)
        return seen[1](sql, role)

    monkeypatch.setattr(check_user, "query", query)
    assert check_user.main(["--user", "agent_sandbox_grafana"]) == 0
    assert seen[0] == "agent_sandbox_grafana"
    assert "0 failed" in capsys.readouterr().out


def test_main_refuses_an_unknown_user(monkeypatch):
    monkeypatch.setenv("CLICKHOUSE_URL", "https://clickhouse.invalid:8443")
    monkeypatch.setenv("CLICKHOUSE_PASSWORD", "pw")
    with pytest.raises(SystemExit):
        check_user.main(["--user", "default"])
