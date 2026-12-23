"""Capability manifests: who may call, and what the run they get may use.

One YAML file per manifest under kubernetes/base/capabilities/, rendered into a
ConfigMap at deploy time and mounted read-only here. A manifest therefore changes only
through a reviewed commit on ci-infra's default branch followed by a deploy, which is
what the framework RFC means by "pinned on the default branch": a caller cannot edit the
manifest it is judged against, so the client itself can be untrusted.

This module only PARSES. Matching a token against a manifest is an authorization
decision and lives in authorize.py with the others.

Strict on purpose: an unknown key anywhere is an error, and so is a key repeated within
one mapping (plain YAML keeps the last value, so a later `workflows: []` would silently
erase an earlier restriction). A mistyped constraint fails the deploy instead of silently
granting more than its author meant. Regions follow the RFC's names (name, owner,
clients, model, sandbox, capabilities); the rest of the RFC schema arrives with the
features that need it.

One exception to "pinned on the default branch", by opt-in: a DELEGATING manifest
(`delegate:` instead of `sandbox:`) names a directory in its client's repository, and a
request for `<delegation>/<name>` is judged against `<path>/<name>.yaml` read from that
repository at the commit of the calling workflow (pinned.py). Its trust anchor is whoever
can push to the client repository; see the README's Enforcement section.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

import harness
import yaml

MANIFEST_DIR = Path(os.environ.get("MANIFEST_DIR", "/etc/agent-sandbox/capabilities"))

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ID_RE = re.compile(r"^[0-9]+$")
WORKFLOW_RE = re.compile(r"^\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml$")
CHECK_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _./-]{0,99}$")
CHECK_CONCLUSIONS = frozenset({"success", "failure", "neutral"})
# The token's runner_environment. A SHAPE check, not a trust boundary: any job with
# `id-token: write` can mint a token on either kind of runner.
RUNNER_ENVIRONMENTS = frozenset({"self-hosted", "github-hosted"})
# GitHub's own limits: a comment body and a check-run summary are both capped near 64 KiB.
MAX_EFFECT_BYTES = 65536
# What a manifest may raise its input-file limits to. The dispatcher holds a task's inputs
# in memory from the upload until they are written to the pod, one task per slot, so the
# ceiling times MAX_CONCURRENT_TASKS (20) must stay inside its 1Gi limit.
MAX_INPUT_FILES_CEILING = 256
MAX_INPUT_BYTES_CEILING = 8 * 1024 * 1024
# The same for a task's output files, which the dispatcher holds from the end of the run
# until the /run response is sent: 20 x (8 + 32) MiB = 800 MiB stays inside 1Gi.
MAX_OUTPUT_BYTES_CEILING = 32 * 1024 * 1024
# Trusted files: a path in the cloned repository, and where under the task's home it goes.
# Plain components only, so neither side can climb out of where it belongs.
# A task's deadline, its whole budget from the request to the result: the default, and the
# most a manifest may set (about 35 minutes, the time PR review allows a review). kube.TASK_DEADLINE_S, the sandboxd and claim ceiling, must
# be at least the maximum.
DEFAULT_DEADLINE_S = 900
# The sandbox size (defs/<size>.yaml) a manifest's tasks run on unless it names another.
DEFAULT_SIZE = "l-x86iavx512-6-11"
MAX_DEADLINE_S = 2100
# The agent harness a task runs (sandbox.harness): the built-in loop, Claude Code or pi.
HARNESSES = frozenset({"builtin", "claude-code", "pi"})
# MCP services a manifest may grant (sandbox.mcp_services), each with the toolsets its
# server is deployed with: a grant may name only those (github: github-mcp-server.yaml's
# --toolsets). clickhouse has none: run_query takes any SQL, so what limits it is the
# ClickHouse role each call runs with, for the databases its grant's tables name (below).
# Each Grafana group of grafana/groups.yaml has none either: its server's own flags fix its
# tools, and its Grafana account the datasources it reaches.
# They reach a task only through the MCP gateway (mcp-gateway/).
MCP_SERVICES = {
    "github": frozenset({"issues", "pull_requests", "repos"}),
    "clickhouse": frozenset(),
    "grafana_metrics": frozenset(),
    "grafana_osdc_logs": frozenset(),
}
# Each service's grant fields: (the keys its grant may carry, the keys it must). A field is
# there only if something enforces it (docs/adding-an-mcp-service.md, step 4).
MCP_GRANT_FIELDS = {
    "github": (frozenset({"repos", "toolsets", "access", "exclude_tools"}), frozenset({"repos", "toolsets"})),
    "clickhouse": (frozenset({"access", "tables"}), frozenset({"tables"})),
    "grafana_metrics": (frozenset({"access"}), frozenset()),
    "grafana_osdc_logs": (frozenset({"access"}), frozenset()),
}
# The databases a clickhouse grant may name, each as `<database>.*`: those of
# clickhouse/grants.sql, which has one ClickHouse role per set of them (roles.sql). The
# gateway sends a grant's tables to the server, which runs each call with that set's role,
# so ClickHouse refuses every other table. Required: a grant reads nothing until it names
# them. Single tables are not accepted.
CLICKHOUSE_DATABASES = frozenset({"benchmark", "ci", "default", "infra_metrics", "materialized_views"})
# The access a grant may ask for (sandbox.mcp_services.<name>.access), the default first.
# Each service maps it to its own credential (github: the token's permissions for the
# granted toolsets). Read only for now: write needs its own design (a server without
# --read-only, a ceiling on who may grant it).
MCP_ACCESS = frozenset({"read"})
# Harnesses that configure MCP from a grant. A grant for any other is refused rather than
# ignored; builtin never gets MCP.
MCP_HARNESSES: frozenset[str] = frozenset({"claude-code", "pi"})
# Repositories one grant may list (its token is minted for them): a short, reviewable list
# that keeps each grant's token request and cache entry small. Policy, not GitHub's limit
# (500); the same bound as MAX_TRUSTED_FILES.
MAX_MCP_REPOS = 16
# A grant's exclude_tools: MCP tool names, joined with commas into one header.
MCP_TOOL_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
MAX_MCP_EXCLUDED_TOOLS = 64
TRUSTED_PATH_RE = re.compile(r"(?!\.{1,2}(?:/|$))[A-Za-z0-9._-]+(?:/(?!\.{1,2}(?:/|$))[A-Za-z0-9._-]+)*")
MAX_TRUSTED_FILES = 16
# The triggers a delegating manifest may admit: events whose run reads a commit a writer
# of the client repository chose. push, workflow_dispatch and schedule only a writer can
# cause; issue_comment anyone can cause, but GitHub always runs it from the default
# branch's latest commit, so the pinned manifest is read at a commit someone merged. A
# deliberate scope limit: a pull_request run of a workflow defined in the PR reads the
# PR's own commit, letting its author write the manifest that judges it. Telling that
# apart from a PR run of a reusable workflow pinned to a trusted ref is not attempted;
# PR-triggered clients use a deployed manifest.
DELEGATION_TRIGGERS = frozenset({"push", "workflow_dispatch", "schedule", "issue_comment"})
# A delegating manifest has no sandbox, model or capabilities of its own: the pinned file
# supplies them, so a region here would be one nobody applies.
DELEGATION_KEYS = {"name", "owner", "clients", "delegate"}


class ManifestError(ValueError):
    """A manifest is malformed or carries a key the schema does not define."""


@dataclass(frozen=True)
class InputLimits:
    """How many files a caller may send with /run, and how large. The defaults fit
    PR review's inputs (diff, changed-file list, comments, interdiff) with room to spare."""

    max_count: int = 32
    max_bytes: int = 1024 * 1024  # one file
    max_total_bytes: int = 4 * 1024 * 1024


@dataclass(frozen=True)
class McpService:
    """An MCP service a manifest grants (sandbox.mcp_services): its name, the repositories
    its credential is minted for, the toolsets the gateway allows, and the access its
    credential carries for them. A field the service does not define (MCP_GRANT_FIELDS)
    stays empty."""

    name: str
    repos: tuple[str, ...] = ()
    toolsets: tuple[str, ...] = ()
    access: str = "read"
    # Tools of the granted toolsets the service must not offer or run, sent to it by the
    # gateway on every call (github-mcp-server's X-MCP-Exclude-Tools), so a task with a
    # shell cannot call one directly either.
    exclude_tools: tuple[str, ...] = ()
    # The databases a clickhouse grant reads, as `<database>.*` (CLICKHOUSE_DATABASES).
    tables: tuple[str, ...] = ()


@dataclass(frozen=True)
class TrustedFile:
    """A file or directory taken from the DEFAULT branch of the cloned repository, never
    from the ref under review, and put at `to` under the task's home directory: the
    pr-review skills, say, at .claude/skills/pr-review. Reviewed code on the default
    branch is what the manifest trusts; a pull request cannot change it."""

    path: str
    to: str


@dataclass(frozen=True)
class OutputLimits:
    """How much a task may return as files from /workspace/outputs. The default leaves
    room for PR review's transcript, the largest file it returns."""

    max_total_bytes: int = 16 * 1024 * 1024


@dataclass(frozen=True)
class ClientRepo:
    repository: str
    # Strings, because that is how GitHub spells them in a token. A YAML integer here
    # would compare unequal to every real claim and deny every call.
    repository_id: str
    repository_owner_id: str


@dataclass(frozen=True)
class EffectSpec:
    """One write the run may PROPOSE. The agent never writes: it proposes, the dispatcher
    checks the proposal against this, and a separate applier performs it."""

    kind: str  # "pr_comment" or "check_run"
    max_bytes: int = MAX_EFFECT_BYTES
    # check_run only: the name is fixed by the manifest, the conclusion chosen from a set.
    name: str = ""
    conclusions: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Manifest:
    name: str
    owner: str
    clients: tuple[ClientRepo, ...]
    triggers: frozenset[str]
    # Workflow files, relative to the client repo, allowed to call. Empty means any
    # workflow in a listed repo. A file NAME matched at whatever ref the run used — a
    # pull request's merge ref or any pushed branch included — so it narrows which file
    # may call, not what code that file runs. The Grant is what bounds the run.
    workflows: frozenset[str]
    # Bedrock model id; empty means the dispatcher's configured default.
    model: str
    # Repositories the task may clone. The first is the default. A private one must also
    # be in kube.PRIVATE_REPOS, which routes its fetch through git-proxy.
    sandbox_repos: tuple[str, ...]
    # Writes the run may propose. Empty: a read-only manifest, the default.
    effects: tuple[EffectSpec, ...] = ()
    # Runners a caller may run on. Self-hosted by default, because /run is reachable only
    # from the OSDC arc-runners until there is a public endpoint.
    runner_environments: frozenset[str] = frozenset({"self-hosted"})
    # Files a caller may send with /run (sandbox.input_files).
    input_limits: InputLimits = InputLimits()
    # Files a task may return (sandbox.output_files).
    output_limits: OutputLimits = OutputLimits()
    # Files the task gets from the default branch (sandbox.trusted_files).
    trusted_files: tuple[TrustedFile, ...] = ()
    # Whether the whole default branch is checked out at ~/trusted
    # (sandbox.trusted_checkout; harness.TRUSTED_CHECKOUT).
    trusted_checkout: bool = False
    # Seconds from the request to the result, waiting for a pod included
    # (sandbox.deadline_seconds).
    deadline_s: int = DEFAULT_DEADLINE_S
    # Which harness runs the task (sandbox.harness), and arguments for it that go before
    # the caller's (sandbox.harness_args).
    harness: str = "builtin"
    harness_args: tuple[str, ...] = ()
    # MCP services its tasks may use through the gateway (sandbox.mcp_services).
    mcp_services: tuple[McpService, ...] = ()
    # The sandbox size its tasks run on; the dispatcher refuses to start if it has no pool.
    size: str = DEFAULT_SIZE


@dataclass(frozen=True)
class Delegation:
    """A manifest that hands the decision to its client: a request for `<name>/<pinned>`
    is judged against `<path>/<pinned>.yaml` in the admitted client's repository, read at
    the token's job_workflow_sha. The `clients` region applies first, as for any manifest;
    the pinned file must then admit exactly that client and only triggers listed here."""

    name: str
    owner: str
    clients: tuple[ClientRepo, ...]
    triggers: frozenset[str]
    workflows: frozenset[str]
    runner_environments: frozenset[str]
    # A directory of the client repository (delegate.path).
    path: str
    # The MCP services a pinned file may grant (delegate.mcp_services); none by default.
    mcp_services: frozenset[str] = frozenset()


def _mapping(value, where: str, allowed: set[str], required: set[str]) -> dict:
    if not isinstance(value, dict):
        raise ManifestError(f"{where}: expected a mapping, got {type(value).__name__}")
    # A caller-written (pinned) manifest may use non-string keys, which sorting below
    # cannot compare with strings.
    odd = sorted({type(k).__name__ for k in value if not isinstance(k, str)})
    if odd:
        raise ManifestError(f"{where}: keys must be strings, found {odd}")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ManifestError(f"{where}: unknown key(s) {unknown}")
    missing = sorted(required - set(value))
    if missing:
        raise ManifestError(f"{where}: missing key(s) {missing}")
    return value


def _string(value, where: str, pattern: re.Pattern | None = None, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ManifestError(f"{where}: expected a string, got {type(value).__name__}")
    if not value and not allow_empty:
        raise ManifestError(f"{where}: must not be empty")
    if value and pattern is not None and not pattern.fullmatch(value):
        raise ManifestError(f"{where}: {value!r} does not match {pattern.pattern}")
    return value


def _string_list(value, where: str, pattern: re.Pattern | None = None, allow_empty: bool = False) -> list[str]:
    if not isinstance(value, list):
        raise ManifestError(f"{where}: expected a list, got {type(value).__name__}")
    if not value and not allow_empty:
        raise ManifestError(f"{where}: must not be empty (default-deny)")
    items = [_string(v, f"{where}[{i}]", pattern) for i, v in enumerate(value)]
    if len(set(items)) != len(items):
        raise ManifestError(f"{where}: duplicate entries")
    return items


def _mcp_services(value, where: str, harness: str) -> tuple[McpService, ...]:
    """sandbox.mcp_services: a mapping of service name to its grant, with the fields that
    service defines (MCP_GRANT_FIELDS). Every service known, its toolsets within its
    ceiling, its access one of MCP_ACCESS (read when omitted), its repos one owner's (a
    GitHub App token covers one installation, that is one owner), its exclude_tools,
    when given, tool names, and its tables whole databases of CLICKHOUSE_DATABASES."""
    if not isinstance(value, dict) or not value:
        raise ManifestError(f"{where}: expected a mapping of service name to its grant")
    if harness not in MCP_HARNESSES:
        raise ManifestError(f"{where}: the {harness} harness has no MCP support")
    services = []
    for name, grant in value.items():
        if name not in MCP_SERVICES:
            raise ManifestError(f"{where}: unknown MCP service {name!r}; known are {sorted(MCP_SERVICES)}")
        keys, required = MCP_GRANT_FIELDS[name]
        region = _mapping(grant, f"{where}.{name}", set(keys), set(required))
        repos: list[str] = []
        if "repos" in region:
            repos = _string_list(region["repos"], f"{where}.{name}.repos", REPO_RE)
            if len(repos) > MAX_MCP_REPOS:
                raise ManifestError(f"{where}.{name}.repos: at most {MAX_MCP_REPOS} repositories")
            if len({r.split("/")[0].lower() for r in repos}) > 1:
                raise ManifestError(f"{where}.{name}.repos: must share one owner (one GitHub App installation)")
        toolsets: list[str] = []
        if "toolsets" in region:
            toolsets = _string_list(region["toolsets"], f"{where}.{name}.toolsets")
            outside = sorted(set(toolsets) - MCP_SERVICES[name])
            if outside:
                raise ManifestError(
                    f"{where}.{name}.toolsets: {outside} outside the {name} ceiling {sorted(MCP_SERVICES[name])}"
                )
        access = region.get("access", "read")
        if not isinstance(access, str) or access not in MCP_ACCESS:
            raise ManifestError(f"{where}.{name}.access: {access!r}; only {sorted(MCP_ACCESS)} for now")
        excluded = ()
        if "exclude_tools" in region:
            excluded = tuple(_string_list(region["exclude_tools"], f"{where}.{name}.exclude_tools", MCP_TOOL_RE))
            if len(excluded) > MAX_MCP_EXCLUDED_TOOLS:
                raise ManifestError(f"{where}.{name}.exclude_tools: at most {MAX_MCP_EXCLUDED_TOOLS} tools")
        tables: list[str] = []
        if "tables" in region:
            tables = _string_list(region["tables"], f"{where}.{name}.tables")
            unknown = sorted(t for t in tables if not (t.endswith(".*") and t[:-2] in CLICKHOUSE_DATABASES))
            if unknown:
                raise ManifestError(
                    f"{where}.{name}.tables: {unknown} not among the granted databases {sorted(CLICKHOUSE_DATABASES)}"
                )
        services.append(McpService(name, tuple(repos), tuple(toolsets), access, excluded, tuple(tables)))
    return tuple(services)


def _client_repo(entry, where: str) -> ClientRepo:
    keys = {"repository", "repository_id", "repository_owner_id"}
    entry = _mapping(entry, where, keys, keys)
    return ClientRepo(
        repository=_string(entry["repository"], f"{where}.repository", REPO_RE),
        repository_id=_string(entry["repository_id"], f"{where}.repository_id", ID_RE),
        repository_owner_id=_string(entry["repository_owner_id"], f"{where}.repository_owner_id", ID_RE),
    )


def _limit(value, where: str, ceiling: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= ceiling:
        raise ManifestError(f"{where}: must be an integer in 1..{ceiling}")
    return value


def _input_limits(value, where: str) -> InputLimits:
    keys = {"max_count", "max_bytes", "max_total_bytes"}
    region = _mapping(value, where, keys, set())
    default = InputLimits()
    limits = InputLimits(
        max_count=_limit(region.get("max_count", default.max_count), f"{where}.max_count", MAX_INPUT_FILES_CEILING),
        max_bytes=_limit(region.get("max_bytes", default.max_bytes), f"{where}.max_bytes", MAX_INPUT_BYTES_CEILING),
        max_total_bytes=_limit(
            region.get("max_total_bytes", default.max_total_bytes), f"{where}.max_total_bytes", MAX_INPUT_BYTES_CEILING
        ),
    )
    if limits.max_bytes > limits.max_total_bytes:
        raise ManifestError(f"{where}: max_bytes is larger than max_total_bytes")
    return limits


def _output_limits(value, where: str) -> OutputLimits:
    region = _mapping(value, where, {"max_total_bytes"}, set())
    total = region.get("max_total_bytes", OutputLimits().max_total_bytes)
    return OutputLimits(max_total_bytes=_limit(total, f"{where}.max_total_bytes", MAX_OUTPUT_BYTES_CEILING))


def _trusted_files(value, where: str) -> tuple[TrustedFile, ...]:
    if not isinstance(value, list):
        raise ManifestError(f"{where}: expected a list")
    if len(value) > MAX_TRUSTED_FILES:
        raise ManifestError(f"{where}: at most {MAX_TRUSTED_FILES} entries")
    entries = []
    for i, entry in enumerate(value):
        region = _mapping(entry, f"{where}[{i}]", {"path", "to"}, {"path", "to"})
        entries.append(
            TrustedFile(
                path=_string(region["path"], f"{where}[{i}].path", TRUSTED_PATH_RE),
                to=_string(region["to"], f"{where}[{i}].to", TRUSTED_PATH_RE),
            )
        )
    if len({e.to for e in entries}) != len(entries):
        raise ManifestError(f"{where}: two entries go to the same place")
    return tuple(entries)


def _trusted_checkout(value, trusted_files: tuple[TrustedFile, ...], where: str) -> bool:
    """Whether to check the default branch out at ~/trusted. A trusted file may not land
    there too: one would write over the other."""
    if not isinstance(value, bool):
        raise ManifestError(f"{where}: expected true or false, got {type(value).__name__}")
    for f in trusted_files if value else ():
        if f.to == harness.CHECKOUT_DIR or f.to.startswith(harness.CHECKOUT_DIR + "/"):
            raise ManifestError(f"{where}: trusted file {f.to!r} would land in ~/{harness.CHECKOUT_DIR}")
    return value


def _effect(entry, where: str) -> EffectSpec:
    entry = _mapping(entry, where, {"effect", "max_bytes", "name", "conclusions"}, {"effect"})
    kind = _string(entry["effect"], f"{where}.effect")
    max_bytes = entry.get("max_bytes", MAX_EFFECT_BYTES)
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or not 0 < max_bytes <= MAX_EFFECT_BYTES:
        raise ManifestError(f"{where}.max_bytes: must be an integer in 1..{MAX_EFFECT_BYTES}")
    if kind == "pr_comment":
        if set(entry) - {"effect", "max_bytes"}:
            raise ManifestError(f"{where}: pr_comment takes only effect and max_bytes")
        return EffectSpec(kind=kind, max_bytes=max_bytes)
    if kind == "check_run":
        _mapping(entry, where, {"effect", "max_bytes", "name", "conclusions"}, {"effect", "name", "conclusions"})
        conclusions = _string_list(entry["conclusions"], f"{where}.conclusions")
        if not set(conclusions) <= CHECK_CONCLUSIONS:
            raise ManifestError(f"{where}.conclusions: allowed values are {sorted(CHECK_CONCLUSIONS)}")
        return EffectSpec(
            kind=kind,
            max_bytes=max_bytes,
            name=_string(entry["name"], f"{where}.name", CHECK_NAME_RE),
            conclusions=frozenset(conclusions),
        )
    raise ManifestError(f"{where}.effect: unknown effect {kind!r}; known are pr_comment, check_run")


def _clients(value, name: str) -> tuple[tuple[ClientRepo, ...], frozenset[str], frozenset[str], frozenset[str]]:
    """The `clients` region: repos, triggers, workflows and runner environments."""
    clients = _mapping(
        value,
        f"{name}.clients",
        {"repos", "triggers", "workflows", "runner_environments"},
        {"repos", "triggers"},
    )
    if not isinstance(clients["repos"], list) or not clients["repos"]:
        raise ManifestError(f"{name}.clients.repos: must be a non-empty list (default-deny)")
    repos = tuple(_client_repo(e, f"{name}.clients.repos[{i}]") for i, e in enumerate(clients["repos"]))
    if len({r.repository_id for r in repos}) != len(repos):
        raise ManifestError(f"{name}.clients.repos: a repository is listed twice")

    runners = frozenset({"self-hosted"})
    if "runner_environments" in clients:
        runners = frozenset(_string_list(clients["runner_environments"], f"{name}.clients.runner_environments"))
        if not runners <= RUNNER_ENVIRONMENTS:
            raise ManifestError(
                f"{name}.clients.runner_environments: {sorted(runners - RUNNER_ENVIRONMENTS)} not in "
                f"{sorted(RUNNER_ENVIRONMENTS)}"
            )
    triggers = frozenset(_string_list(clients["triggers"], f"{name}.clients.triggers"))
    workflows = frozenset(
        _string_list(clients.get("workflows", []), f"{name}.clients.workflows", WORKFLOW_RE, allow_empty=True)
    )
    return repos, triggers, workflows, runners


def parse(document, expected_name: str) -> Manifest | Delegation:
    """Validate one parsed YAML document. `expected_name` is the file's stem."""
    delegating = isinstance(document, dict) and "delegate" in document
    top = _mapping(
        document,
        expected_name,
        DELEGATION_KEYS if delegating else {"name", "owner", "clients", "model", "sandbox", "capabilities"},
        DELEGATION_KEYS if delegating else {"name", "owner", "clients", "sandbox"},
    )
    name = _string(top["name"], "name", NAME_RE)
    if name != expected_name:
        raise ManifestError(f"name {name!r} must match its file name {expected_name!r}")
    repos, triggers, workflows, runners = _clients(top["clients"], name)

    if delegating:
        if not triggers <= DELEGATION_TRIGGERS:
            raise ManifestError(
                f"{name}.clients.triggers: a delegating manifest admits only {sorted(DELEGATION_TRIGGERS)}"
            )
        delegate = _mapping(top["delegate"], f"{name}.delegate", {"path", "mcp_services"}, {"path"})
        mcp_services = _string_list(delegate.get("mcp_services", []), f"{name}.delegate.mcp_services", allow_empty=True)
        if unknown := sorted(set(mcp_services) - MCP_SERVICES.keys()):
            raise ManifestError(f"{name}.delegate.mcp_services: unknown services {unknown}")
        return Delegation(
            name=name,
            owner=_string(top["owner"], f"{name}.owner"),
            clients=repos,
            triggers=triggers,
            workflows=workflows,
            runner_environments=runners,
            path=_string(delegate["path"], f"{name}.delegate.path", TRUSTED_PATH_RE),
            mcp_services=frozenset(mcp_services),
        )

    model = ""
    if "model" in top:
        model_region = _mapping(top["model"], f"{name}.model", {"id"}, {"id"})
        model = _string(model_region["id"], f"{name}.model.id", allow_empty=True)

    sandbox = _mapping(
        top["sandbox"],
        f"{name}.sandbox",
        {
            "repos",
            "input_files",
            "output_files",
            "trusted_files",
            "trusted_checkout",
            "deadline_seconds",
            "harness",
            "harness_args",
            "mcp_services",
            "size",
        },
        {"repos"},
    )
    input_limits = _input_limits(sandbox.get("input_files", {}), f"{name}.sandbox.input_files")
    output_limits = _output_limits(sandbox.get("output_files", {}), f"{name}.sandbox.output_files")
    trusted_files = _trusted_files(sandbox.get("trusted_files", []), f"{name}.sandbox.trusted_files")
    trusted_checkout = _trusted_checkout(
        sandbox.get("trusted_checkout", False), trusted_files, f"{name}.sandbox.trusted_checkout"
    )
    deadline = sandbox.get("deadline_seconds", DEFAULT_DEADLINE_S)
    if isinstance(deadline, bool) or not isinstance(deadline, int) or not 300 <= deadline <= MAX_DEADLINE_S:
        raise ManifestError(f"{name}.sandbox.deadline_seconds: must be an integer in 300..{MAX_DEADLINE_S}")
    # The size's def name (defs/<size>.yaml); whether it has a pool is checked at startup.
    size = _string(sandbox.get("size", DEFAULT_SIZE), f"{name}.sandbox.size", NAME_RE)
    harness_name = _string(sandbox.get("harness", "builtin"), f"{name}.sandbox.harness")
    if harness_name not in HARNESSES:
        raise ManifestError(f"{name}.sandbox.harness: must be one of {sorted(HARNESSES)}")
    where = f"{name}.sandbox.harness_args"
    try:
        harness_args = harness.check_args(sandbox.get("harness_args", []), where)
    except ValueError as exc:
        raise ManifestError(str(exc)) from None
    if harness_args and harness_name == "builtin":
        raise ManifestError(f"{where}: the built-in agent takes no arguments")
    if trusted_checkout and harness_name == "builtin":
        # Its tools read the checkout under review only, so the model could never see it.
        raise ManifestError(f"{name}.sandbox.trusted_checkout: the built-in agent cannot read it")
    try:
        harness.check_denied(harness_name, harness_args, trusted_checkout)
    except ValueError as exc:
        raise ManifestError(f"{where}: {exc}") from None

    mcp_services: tuple[McpService, ...] = ()
    if "mcp_services" in sandbox:
        mcp_services = _mcp_services(sandbox["mcp_services"], f"{name}.sandbox.mcp_services", harness_name)

    effects: tuple[EffectSpec, ...] = ()
    if "capabilities" in top:
        caps = _mapping(top["capabilities"], f"{name}.capabilities", {"effects"}, {"effects"})
        if not isinstance(caps["effects"], list):
            raise ManifestError(f"{name}.capabilities.effects: expected a list")
        effects = tuple(_effect(e, f"{name}.capabilities.effects[{i}]") for i, e in enumerate(caps["effects"]))
        if len({e.kind for e in effects}) != len(effects):
            raise ManifestError(f"{name}.capabilities.effects: an effect is listed twice")

    return Manifest(
        name=name,
        owner=_string(top["owner"], f"{name}.owner"),
        clients=repos,
        triggers=triggers,
        workflows=workflows,
        model=model,
        sandbox_repos=tuple(_string_list(sandbox["repos"], f"{name}.sandbox.repos", REPO_RE)),
        effects=effects,
        runner_environments=runners,
        input_limits=input_limits,
        output_limits=output_limits,
        trusted_files=trusted_files,
        trusted_checkout=trusted_checkout,
        deadline_s=deadline,
        harness=harness_name,
        harness_args=harness_args,
        mcp_services=mcp_services,
        size=size,
    )


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that refuses a repeated key, YAML merge keys (`<<`) and aliases (`*a`).

    Merge keys are refused rather than supported because a merge is exactly an override
    that the reader of the file does not see; a manifest is short enough to spell out.
    So is a mapping read as a scalar (`!!str {=: "1", =: "2"}`): SafeLoader takes its `=`
    value without ever calling construct_mapping, which would skip both checks. Aliases
    for the same reason, and because a pinned manifest is caller-written: a few KiB of
    nested aliases is a structure exponential in size to walk or print.
    """

    def compose_node(self, parent, index):
        if self.check_event(yaml.events.AliasEvent):
            raise yaml.composer.ComposerError(
                None, None, "aliases (*name) are not allowed", self.peek_event().start_mark
            )
        return super().compose_node(parent, index)

    def construct_scalar(self, node):
        if isinstance(node, yaml.MappingNode):
            raise yaml.constructor.ConstructorError(
                None, None, "a mapping cannot stand in for a scalar", node.start_mark
            )
        return super().construct_scalar(node)

    def construct_mapping(self, node, deep=False):
        if isinstance(node, yaml.MappingNode):
            seen = set()
            for key_node, _ in node.value:
                if key_node.tag == "tag:yaml.org,2002:merge":
                    raise yaml.constructor.ConstructorError(
                        None, None, "merge keys (<<) are not allowed", key_node.start_mark
                    )
                key = self.construct_object(key_node, deep=True)
                try:
                    duplicate = key in seen
                except TypeError:  # unhashable: SafeLoader itself reports it below
                    continue
                if duplicate:
                    raise yaml.constructor.ConstructorError(None, None, f"duplicate key {key!r}", key_node.start_mark)
                seen.add(key)
        return super().construct_mapping(node, deep=deep)


def load_document(text: str, where: str):
    """One YAML document under the strict loader. Raises ManifestError for what PyYAML
    reports as malformed; pinned.load turns anything else a caller-written file causes
    into ManifestError too."""
    try:
        return yaml.load(text, Loader=_StrictLoader)  # noqa: S506 - SafeLoader subclass
    except yaml.YAMLError as exc:
        raise ManifestError(f"{where}: not valid YAML: {exc}") from None


def load_dir(directory: Path) -> dict[str, Manifest | Delegation]:
    """Every *.yaml in `directory`, keyed by name. Raises ManifestError on any problem.

    An empty or missing directory is an error rather than an empty policy: the dispatcher
    would otherwise start, deny every authenticated call, and look healthy doing it.
    """
    files = sorted(directory.glob("*.yaml")) if directory.is_dir() else []
    if not files:
        raise ManifestError(f"no capability manifests found in {directory}")
    manifests = {}
    for path in files:
        manifests[path.stem] = parse(load_document(path.read_text(), path.name), path.stem)
    return manifests
