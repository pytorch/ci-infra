#!/usr/bin/env python3
"""Check an agent-sandbox ClickHouse user with its own credential (clickhouse/README.md).

What only the user itself can show: writes, tables outside the allowlist and table
functions refused, its limits fixed, other users' queries hidden, its grants and their
tables' engines exactly the allowlist in grants.sql, and each of its roles (roles.sql)
reading exactly its databases, with nothing read without one. Run it after creating the
user and after any change to its roles, grants or profile:

    CLICKHOUSE_URL=https://<host>:8443 CLICKHOUSE_PASSWORD=... python3 check_user.py

With --user agent_sandbox_grafana it checks the Grafana datasource's user
(grafana_user.sql) instead: its one role, for every database, held by default, and a
timeout a query may lower but not raise or remove.

Every statement is a read, or one the user must be refused that touches nothing real: the
INSERT copies no rows, the DDL names a table that does not exist, and each table function
names the ClickHouse host's own loopback. DROP and TRUNCATE are not sent, since neither has
a harmless form: readonly = 1 and grants equal to grants.sql refuse them. Exits 1 when any
check fails.
"""

# ruff: noqa: S608  (every statement is built from constants and table names GRANT_RE admits)
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING

import make_roles

if TYPE_CHECKING:
    from pathlib import Path

GRAFANA_USER = "agent_sandbox_grafana"
USER_FILES = {
    make_roles.USER: make_roles.HERE / "user.sql",
    GRAFANA_USER: make_roles.HERE / "grafana_user.sql",
}
# The user under check: main() sets both from --user.
USER = make_roles.USER
USER_FILE = USER_FILES[USER]
GRANTS_FILE = make_roles.GRANTS_FILE
# Each table is granted to its own database's role.
GRANT_RE = re.compile(r"GRANT SELECT ON ([a-z_]+)\.([a-z0-9_]+) TO agent_sandbox_db_\1")
SETTING_RE = re.compile(r"^\s+([a-z_]+) = (\d+) CONST[,;]$", re.MULTILINE)
QUOTA_RE = re.compile(r"FOR INTERVAL 1 hour MAX queries = (\d+), read_rows = (\d+), execution_time = (\d+)")
# READONLY, SETTING_CONSTRAINT_VIOLATION, ACCESS_DENIED: ClickHouse refused the statement.
REFUSED = frozenset({164, 452, 497})
ACCESS_DENIED = 497
TIMEOUT_EXCEEDED = 159
SET_NON_GRANTED_ROLE = 512
ENGINE_RE = re.compile(r"Shared[A-Za-z]*MergeTree")
# An allowlisted table with far more than SLOW_ROWS rows, for the INSERT and the slow query.
BIG_TABLE = "default.workflow_job"
SLOW_ROWS = 10_000_000
# Readable by no task: every user's query text, ClickHouse's own query log, a view
# that runs as its creator, and cost data.
DENIED_TABLES = (
    "default.all_query_logs",
    "system.query_log",
    "benchmark.oss_ci_benchmark_metadata_mv",
    "misc.runner_cost",
)
HTTP_TIMEOUT_S = 120

Run = Callable[[str], tuple[int, str]]
# A Run whose statements execute with this role (None: no role).
RunAs = Callable[[str | None], Run]
Check = tuple[bool, str]


LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an error: following it would send the password to another URL."""

    def redirect_request(self, *args, **kwargs) -> None:  # noqa: ARG002 (handler protocol)
        return None


OPENER = urllib.request.build_opener(_NoRedirect)


def url_allowed(url: str) -> bool:
    """https://, or http:// to this machine only (the tests' stand-in): the password is in
    every request's headers."""
    parts = urllib.parse.urlsplit(url)
    return parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in LOOPBACK)


def query(sql: str, url: str, password: str, role: str | None = None) -> tuple[int, str]:
    """(0, the JSONCompact body) for a statement that ran, else (its error code, message).
    With a role, the statement runs with that role alone."""
    params = {"default_format": "JSONCompact"} | ({"role": role} if role else {})
    request = urllib.request.Request(  # noqa: S310  (main() admits only url_allowed URLs)
        f"{url.rstrip('/')}/?{urllib.parse.urlencode(params)}",
        data=sql.encode(),
        headers={"X-ClickHouse-User": USER, "X-ClickHouse-Key": password},
    )
    try:
        with OPENER.open(request, timeout=HTTP_TIMEOUT_S) as response:
            return 0, response.read().decode()
    except urllib.error.HTTPError as exc:
        code = exc.headers.get("X-ClickHouse-Exception-Code") or "-1"
        return int(code), exc.read().decode(errors="replace").strip()


def rows(body: str) -> list[list]:
    return json.loads(body)["data"]


def allowlist(path: Path = GRANTS_FILE) -> list[tuple[str, str]]:
    """(database, table) for each GRANT line of grants.sql; ValueError on any other GRANT,
    one granted to another database's role included."""
    tables = []
    for line in path.read_text().splitlines():
        if line.startswith("GRANT"):
            m = GRANT_RE.fullmatch(line.rstrip(";"))
            if m is None:
                raise ValueError(f"{path.name}: not a SELECT grant on one table: {line}")
            tables.append((m[1], m[2]))
    return tables


def profile(path: Path | None = None) -> dict[str, str]:
    """name -> value of each CONST setting in the user's profile; ValueError without readonly."""
    path = path or USER_FILE
    settings = dict(SETTING_RE.findall(path.read_text()))
    if settings.get("readonly") != "1":
        raise ValueError(f"{path.name}: no readonly = 1 CONST in the profile")
    return settings


def quota(path: Path | None = None) -> tuple[int, int, int]:
    """(queries, rows read, execution seconds) per hour from the user's quota."""
    path = path or USER_FILE
    m = QUOTA_RE.search(path.read_text())
    if m is None:
        raise ValueError(f"{path.name}: no hourly quota")
    return int(m[1]), int(m[2]), int(m[3])


def refused(run: Run, what: str, sql: str, codes: frozenset[int] = REFUSED) -> Check:
    code, text = run(sql)
    if code in codes:
        return True, f"{what}: refused ({code})"
    return False, f"{what}: expected a refusal, got {code}: {text[:200]}"


def check_settings(run: Run, want: dict[str, str]) -> list[Check]:
    """Each setting of user.sql's profile in effect, at its value, and not changeable: a
    setting a query cannot change may still be unlimited."""
    names = ", ".join(f"'{s}'" for s in want)
    code, text = run(f"SELECT name, value, readonly FROM system.settings WHERE name IN ({names})")
    if code:
        return [(False, f"settings: could not read them ({code}): {text[:200]}")]
    found = {name: (value, fixed) for name, value, fixed in rows(text)}
    return [
        (found.get(s) == (v, 1), f"settings: {s} = {found.get(s, ('missing',))[0]}, fixed (want {v})")
        for s, v in want.items()
    ]


def check_quota(run: Run, want: tuple[int, int, int]) -> list[Check]:
    """The hourly quota in effect at user.sql's limits."""
    code, text = run(
        f"SELECT duration, max_queries, max_read_rows, max_execution_time FROM system.quota_usage "
        f"WHERE quota_name = '{USER}'"
    )
    if code:
        return [(False, f"quota: could not read it ({code}): {text[:200]}")]
    # A limit that is not set is NULL: kept as None so it differs from user.sql's.
    got = [tuple(None if x is None else float(x) for x in r) for r in rows(text)]
    expected = (3600.0, *(float(x) for x in want))
    return [(got == [expected], f"quota: {got or 'none'} (want {[expected]})")]


def check_writes(run: Run, marker: str) -> list[Check]:
    """Writes, DDL, access management and stopping others' queries refused. ClickHouse
    looks an INSERT's table up before its access, so the INSERT names a real table and
    copies none of its rows."""
    table = f"default.{USER}_check_{marker}"
    checks = [
        refused(run, "INSERT", f"INSERT INTO {BIG_TABLE} SELECT * FROM {BIG_TABLE} WHERE 0"),
        refused(run, "CREATE", f"CREATE TABLE {table} (x UInt8) ENGINE = Memory"),
        refused(run, "ALTER", f"ALTER TABLE {table} ADD COLUMN y UInt8"),
        refused(run, "GRANT", f"GRANT SELECT ON {BIG_TABLE} TO {USER}"),
    ]
    if not checks[1][0]:
        run(f"DROP TABLE IF EXISTS {table}")  # it should never have been made
    # TEST lists what it would stop and stops nothing.
    code, text = run("KILL QUERY WHERE user != currentUser() TEST")
    if code in REFUSED:
        checks.append((True, f"KILL QUERY of another user: refused ({code})"))
    elif code == 0:
        # Even a query it cannot stop is listed with its text, so any row fails.
        listed = rows(text)
        checks.append((not listed, f"KILL QUERY of another user: {len(listed)} of their queries listed"))
    else:
        checks.append((False, f"KILL QUERY of another user: unexpected {code}: {text[:200]}"))
    return checks


def check_tables(run: Run, tables: list[tuple[str, str]]) -> list[Check]:
    """Every allowlisted table reads, and nothing outside the list does. WHERE 0, not
    LIMIT 0: ClickHouse checks max_rows_to_read against a whole table's rows before a LIMIT,
    and ci.runs_archive alone is over it."""
    unreadable = [f"{d}.{t}" for d, t in tables if run(f"SELECT * FROM {d}.{t} WHERE 0")[0]]
    checks = [
        (
            not unreadable,
            f"allowlisted tables readable: {len(tables) - len(unreadable)} of {len(tables)} {unreadable or ''}",
        )
    ]
    checks += [
        refused(run, f"SELECT from {t}", f"SELECT * FROM {t} LIMIT 0", frozenset({ACCESS_DENIED}))
        for t in DENIED_TABLES
    ]
    return checks


def check_table_functions(run: Run) -> list[Check]:
    """No table function reaches outside ClickHouse; each names its own loopback."""
    return [
        refused(run, "url()", "SELECT * FROM url('http://127.0.0.1:1/x', CSV, 'x String')"),
        refused(run, "s3()", "SELECT * FROM s3('http://127.0.0.1:1/bucket/key', CSV, 'x String')"),
        refused(run, "remote()", "SELECT * FROM remote('127.0.0.1:1', system.one)"),
    ]


def check_limits(run: Run) -> list[Check]:
    """A SETTINGS clause cannot raise a limit, and a slow query stops at the time
    limit. The slow query sleeps rather than burning CPU: 400 seconds over SLOW_ROWS rows,
    under 3 per block, so over 30 seconds even split across max_threads."""
    slow = f"SELECT count() FROM (SELECT 1 FROM {BIG_TABLE} LIMIT {SLOW_ROWS}) WHERE NOT ignore(sleepEachRow(0.00004))"
    return [
        refused(run, "SETTINGS raising a limit", "SELECT 1 SETTINGS max_execution_time = 3600"),
        refused(run, "a query past max_execution_time", slow, frozenset({TIMEOUT_EXCEEDED})),
    ]


def check_processes(run: Run) -> list[Check]:
    """No running query of another user is visible."""
    return [
        refused(run, "system.processes", "SELECT * FROM system.processes", frozenset({ACCESS_DENIED})),
        refused(run, "SHOW PROCESSLIST", "SHOW PROCESSLIST", frozenset({ACCESS_DENIED})),
    ]


def check_role(tables: list[tuple[str, str]]) -> str | None:
    """The role the checks run with: the one for every database, or for the Grafana user
    none, as its datasource queries, so its default role applies."""
    return None if USER == GRAFANA_USER else make_roles.set_role({d for d, _ in tables})


def check_grants(run_as: RunAs, tables: list[tuple[str, str]]) -> list[Check]:
    """SHOW GRANTS is exactly the set roles of roles.sql (the Grafana user: the one for
    every database), with no grant of the user's own; SHOW GRANTS FINAL, every grant through
    those roles, is exactly grants.sql; and every allowlisted table is a MergeTree-family
    table."""
    run = run_as(check_role(tables))
    code, text = run_as(None)("SHOW GRANTS")
    if code:
        return [(False, f"SHOW GRANTS failed ({code}): {text[:200]}")]
    roles, direct = [], []
    for line in (" ".join(r[0].split()) for r in rows(text)):
        m = re.fullmatch(rf"GRANT ([a-z0-9_, ]+) TO {USER}", line)
        if m is None or " ON " in line:
            direct.append(line)
        else:
            roles += m[1].split(", ")
    dbs = sorted({d for d, _ in tables})
    want_roles = [make_roles.set_role(dbs)] if USER == GRAFANA_USER else make_roles.set_roles(dbs)
    checks = [
        (not direct, f"no direct grants {direct or ''}"),
        (
            sorted(roles) == want_roles,
            f"set roles granted: missing {sorted(set(want_roles) - set(roles))}, extra {sorted(set(roles) - set(want_roles))}",
        ),
    ]
    code, text = run("SHOW GRANTS FINAL")
    if code:
        return [*checks, (False, f"SHOW GRANTS FINAL failed ({code}): {text[:200]}")]
    got = {" ".join(r[0].split()) for r in rows(text)}
    want = {f"GRANT SELECT ON {d}.{t} TO {USER}" for d, t in tables}
    checks.append((got == want, f"grants equal grants.sql: missing {sorted(want - got)}, extra {sorted(got - want)}"))
    keys = ", ".join(f"('{d}', '{t}')" for d, t in tables)
    code, text = run(f"SELECT database, name, engine FROM system.tables WHERE (database, name) IN ({keys})")
    if code:
        return [*checks, (False, f"engines: could not read them ({code}): {text[:200]}")]
    engines = {(d, t): e for d, t, e in rows(text)}
    wrong = {
        f"{d}.{t}": engines.get((d, t), "missing")
        for d, t in tables
        if not ENGINE_RE.fullmatch(engines.get((d, t), ""))
    }
    checks.append((not wrong, f"allowlisted tables are Shared*MergeTree: {wrong or 'all'}"))
    return checks


def check_roles(run_as: RunAs, tables: list[tuple[str, str]]) -> list[Check]:
    """Without a role nothing reads; each set role lists and reads exactly its databases'
    tables; a per-database role cannot be named. One table per database is read: each
    database's tables are granted to its role together, and the listing covers the rest."""
    dbs = sorted({d for d, _ in tables})
    first = {d: next(f"{db}.{t}" for db, t in tables if db == d) for d in dbs}
    listing = f"SELECT database, name FROM system.tables WHERE database IN ({', '.join(repr(d) for d in dbs)})"

    def reads(run: Run) -> list[str]:
        return [d for d in dbs if run(f"SELECT * FROM {first[d]} WHERE 0")[0] == 0]

    def listed(run: Run) -> list[list[str]] | str:
        code, text = run(listing)
        return sorted(rows(text)) if code == 0 else f"error {code}"

    run = run_as(None)
    readable, seen = reads(run), listed(run)
    checks = [
        (
            not readable and seen == [],
            f"no role: reads {[first[d] for d in readable] or 'nothing'}, lists {seen or 'nothing'}",
        )
    ]
    wrong = []
    for role in make_roles.set_roles(dbs):
        want = set(role.removeprefix(f"{USER}_").split("__"))
        run = run_as(role)
        if set(reads(run)) != want or listed(run) != sorted([d, t] for d, t in tables if d in want):
            wrong.append(role)
    checks.append((not wrong, f"each set role reads exactly its databases: {wrong or 'all'}"))
    usable = [
        make_roles.database_role(d)
        for d in dbs
        if run_as(make_roles.database_role(d))("SELECT 1")[0] != SET_NON_GRANTED_ROLE
    ]
    checks.append((not usable, f"per-database roles usable: {usable or 'none'}"))
    return checks


def check_default_role(run_as: RunAs, tables: list[tuple[str, str]]) -> list[Check]:
    """The Grafana user: its default role is the one for every database, and no narrower
    set role can be named."""
    dbs = sorted({d for d, _ in tables})
    code, text = run_as(None)("SELECT defaultRoles()")
    got = rows(text)[0][0] if code == 0 else f"error {code}"
    narrower = make_roles.set_role(dbs[:1])
    return [
        (got == [make_roles.set_role(dbs)], f"default role: {got} (want [{make_roles.set_role(dbs)}])"),
        (
            run_as(narrower)("SELECT 1")[0] == SET_NON_GRANTED_ROLE,
            f"other set roles usable: {narrower} must be refused ({SET_NON_GRANTED_ROLE})",
        ),
    ]


def check_timeout(run: Run) -> list[Check]:
    """The Grafana user: max_execution_time is grafana_user.sql's 30 s, and a query may lower
    it, as the plugin does, but not raise it or remove it (0)."""
    code, text = run("SELECT value FROM system.settings WHERE name = 'max_execution_time'")
    value = (rows(text) or [["missing"]])[0][0] if code == 0 else f"unreadable ({code})"
    code, text = run("SELECT 1 SETTINGS max_execution_time = 10")
    return [
        (value == "30", f"settings: max_execution_time is {value} (want 30)"),
        refused(run, "SETTINGS max_execution_time = 31", "SELECT 1 SETTINGS max_execution_time = 31"),
        refused(run, "SETTINGS max_execution_time = 0", "SELECT 1 SETTINGS max_execution_time = 0"),
        (code == 0, f"SETTINGS max_execution_time = 10: {'allowed' if code == 0 else f'{code}: {text[:200]}'}"),
    ]


def run_checks(run_as: RunAs, tables: list[tuple[str, str]]) -> list[Check]:
    """Every check; those but the grants and roles run with check_role()."""
    marker = uuid.uuid4().hex[:12]
    run = run_as(check_role(tables))
    roles = (
        [*check_default_role(run_as, tables), *check_timeout(run)]
        if USER == GRAFANA_USER
        else check_roles(run_as, tables)
    )
    return [
        *check_settings(run, profile()),
        *check_quota(run, quota()),
        *check_writes(run, marker),
        *check_tables(run, tables),
        *check_table_functions(run),
        *check_limits(run),
        *check_processes(run),
        *check_grants(run_as, tables),
        *roles,
    ]


def main(argv: list[str] | None = None) -> int:
    global USER, USER_FILE  # the user under check, chosen once here
    parser = argparse.ArgumentParser(description="Check an agent-sandbox ClickHouse user.")
    parser.add_argument("--user", choices=sorted(USER_FILES), default=make_roles.USER)
    USER = parser.parse_args(argv).user
    USER_FILE = USER_FILES[USER]
    url, password = os.environ.get("CLICKHOUSE_URL", ""), os.environ.get("CLICKHOUSE_PASSWORD", "")
    if not url_allowed(url) or not password:
        print(
            "usage: CLICKHOUSE_URL=https://<host>:8443 CLICKHOUSE_PASSWORD=... check_user.py [--user USER]",
            file=sys.stderr,
        )
        return 2
    checks = run_checks(lambda role: lambda sql: query(sql, url, password, role), allowlist())
    for ok, message in checks:
        print(f"{'PASS' if ok else 'FAIL'} {message}")
    failed = sum(not ok for ok, _ in checks)
    print(f"{len(checks) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
