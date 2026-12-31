"""Who may call, and what they get. Every authorization decision about a TOKEN is here.

The policy itself is data: capability manifests (manifest.py), one per use case, checked
in on ci-infra's default branch and deployed as a ConfigMap. The caller names a manifest;
this file checks the verified token against that manifest's `clients` region and builds a
Grant from the rest of it. Nothing about the caller's own branch is trusted — a manifest
edited in a pull request has no effect until it is merged and deployed, which is why the
client can be untrusted (framework RFC, "How a run works").

The exception is opt-in per manifest: a DELEGATING manifest admits its clients as usual,
then judges the request against a manifest pinned in the client's own repository at the
calling workflow's commit (pinned.py). That trusts anyone with write access there, which
is why a delegation admits only write-gated triggers.

One decision is deliberately NOT here, and you have to read http_api.py for it: if
`REQUIRE_AUTH` is set to false (a rollback; it ships true), a request carrying no
Authorization header at all is never shown to this file — `http_api._grant_for` hands it
the unauthenticated Grant directly. It is the only path that skips this file.

TASK CONSTRUCTION consumes only the Grant. `kube.task_env` never sees the request
body; http_api reads `wait` to pick a response shape and compares a supplied `model`
against the Grant so a caller is told it was overruled, and neither reaches the task.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import harness
import manifest as manifest_schema
import pinned
import sizes

# What an unauthenticated caller gets if REQUIRE_AUTH is rolled back to false.
# Authenticated callers get their manifest's values instead.
V1_CLONE_REPO = "pytorch/pytorch"
V1_MODEL = ""  # empty means "the dispatcher's configured default"


class Denied(RuntimeError):
    """The caller is authenticated but not allowed to do this."""


@dataclass(frozen=True)
class Grant:
    """Everything the run is permitted to use, decided before any claim exists.

    Frozen, because the whole point is that nothing downstream may edit it. The task
    env builder takes one of these and never sees the request body.
    """

    # "pytorch/ciforge", for the log. The access-control key is `owner` below.
    caller: str
    # The manifest this run was granted under; empty for the unauthenticated path. For a
    # pinned manifest, `<delegation>/<name>`.
    manifest: str
    workflow_ref: str
    clone_repo: str
    model: str
    task: str
    # Caller-controlled: which branch, tag or commit of an allowed repository to read,
    # which of its pull requests to review, and optionally a base commit to diff against.
    # They select code to look at, not a capability.
    ref: str
    # Pull request number, or 0 for "not a review". It names a PR OF `clone_repo`, so a
    # caller cannot reach another repository's review by number. Zero rather than None so
    # the task env has one thing to stringify and the agent one thing to parse.
    pr: int
    base: str = ""
    # Writes the run may propose (manifest.EffectSpec). Empty for the unauthenticated
    # path and for read-only manifests.
    effects: tuple = ()
    # How many files the caller may send with /run, and how large. The defaults for the
    # unauthenticated path.
    input_limits: manifest_schema.InputLimits = field(default_factory=manifest_schema.InputLimits)
    # How much the task may return as files.
    output_limits: manifest_schema.OutputLimits = field(default_factory=manifest_schema.OutputLimits)
    # One source for both the files and the checkout. Empty selects the default branch.
    trusted_sha: str = ""
    trusted_ref: str = ""
    trusted_files: tuple = ()
    # Whether the task checks that revision out whole at ~/trusted.
    trusted_checkout: bool = False
    # Seconds the run has, from the request to the result.
    deadline_s: int = manifest_schema.DEFAULT_DEADLINE_S
    # The harness the manifest picks, and its arguments: the manifest's, then the
    # caller's (only for a harness that takes them; http_api has already checked their
    # shape).
    harness: str = "builtin"
    harness_args: tuple = ()
    # The client-repository commit a pinned manifest was read at; empty for a deployed one.
    manifest_sha: str = ""
    # The sandbox size: the claim draws from that size's warm pool.
    size: str = manifest_schema.DEFAULT_SIZE
    # The input file the task reads as its prompt instead of `task` (/run `task_file`),
    # or empty. http_api checks it was sent with the request.
    task_file: str = ""
    # MCP services the task may use through the gateway, from the manifest
    # (sandbox.mcp_services); the dispatcher signs the task's grant for them.
    mcp_services: tuple = ()

    @property
    def owner(self) -> str:
        """The task-ownership key /status compares against: caller AND manifest.

        Repository alone is not enough: a token one manifest admits (a pull_request run
        under ciforge-pr-review) must not read results produced under another
        (ciforge-experiments) just because both list the same repository. A pinned
        manifest adds its commit: two branches can carry different files of one name.
        """
        if not self.manifest:
            return self.caller
        at = f"@{self.manifest_sha}" if self.manifest_sha else ""
        return f"{self.caller}:{self.manifest}{at}"


# `.github/workflows/<file>@<git ref or commit sha>`. The file may not contain `@` or
# `/`, and the suffix must be a full ref or a sha, so neither `listed.yml@other.yml@refs/...`
# (read as listed.yml) nor a branch named `feature@v2` (split in the wrong place) confuses
# which file is being named.
_WORKFLOW_REF_RE = re.compile(r"(\.github/workflows/[^@/]+\.ya?ml)@(?:refs/.+|[0-9a-f]{40})")
_SHA_RE = re.compile(r"[0-9a-f]{40}")


def _workflow_path(ref: str, prefix: str) -> str | None:
    """`owner/repo/.github/workflows/x.yml@refs/heads/main` -> `.github/workflows/x.yml`,
    or None when the ref is not a workflow inside `prefix` (the client repository)."""
    if not ref.startswith(prefix):
        return None
    match = _WORKFLOW_REF_RE.fullmatch(ref[len(prefix) :])
    return match.group(1) if match else None


def admit(manifest, claims: dict):
    """The manifest's ClientRepo this verified token matches, or raise Denied.

    `claims` must already be signature-verified — this decides authorization, never
    authenticity.
    """
    client = next(
        (
            c
            for c in manifest.clients
            if claims.get("repository_id") == c.repository_id
            and claims.get("repository_owner_id") == c.repository_owner_id
        ),
        None,
    )
    if client is None:
        # Not echoing the claimed repository: naming which field failed is a probing oracle.
        raise Denied("caller is not a client of this manifest")

    event = claims.get("event_name")
    if not event:
        raise Denied("token carries no event_name")
    if event not in manifest.triggers:
        raise Denied(f"event {event} is not a trigger of manifest {manifest.name}")

    # workflow_ref is the entry workflow; job_workflow_ref is the file the job is defined
    # in, which differs when a reusable workflow is called. BOTH must be inside the client
    # repository, or an allowed repo could delegate its identity to a workflow living
    # anywhere. job_workflow_ref is REQUIRED: measured present on an ordinary push and
    # workflow_dispatch job (2026-09-22), and tolerating its absence would let a token
    # that suppresses the claim skip the control.
    prefix = f"{client.repository}/"
    entry = _workflow_path(claims.get("workflow_ref") or "", prefix)
    if entry is None:
        raise Denied("workflow is not in the client repository")
    job = _workflow_path(claims.get("job_workflow_ref") or "", prefix)
    if job is None:
        raise Denied("job workflow is not in the client repository")
    if manifest.workflows and not {entry, job} <= manifest.workflows:
        raise Denied(f"workflow is not listed in manifest {manifest.name}")

    # A SHAPE check ("the caller runs where the service is reachable from"), not a trust
    # boundary. Trust comes from the signature, the manifest match and the Grant. The
    # manifest says which runners; self-hosted unless it opts in to github-hosted, which
    # is only reachable once there is a public endpoint (docs/public-endpoint.md).
    if claims.get("runner_environment") not in manifest.runner_environments:
        raise Denied("runner environment is not allowed to dispatch agent tasks")
    return client


def _pinned(delegation, name: str, claims: dict):
    """The manifest `name` pinned under `delegation` for this token, and the client and
    commit it was read at. Raises Denied, or pinned.Unavailable when it cannot be read."""
    if not manifest_schema.NAME_RE.fullmatch(name):
        raise Denied(f"pinned manifest name {name!r} does not match {manifest_schema.NAME_RE.pattern}")
    client = admit(delegation, claims)
    # The commit of the file the calling job is defined in. admit() has put that file
    # inside the client repository, so the manifest is read from the same tree.
    sha = claims.get("job_workflow_sha")
    if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
        raise Denied("token carries no job_workflow_sha to read a pinned manifest at")
    path = f"{delegation.path}/{name}.yaml"
    try:
        manifest = pinned.load(client.repository, sha, path, name)
    except manifest_schema.ManifestError as exc:
        raise Denied(f"pinned manifest: {exc}") from None
    # Consistency, not the bound: the two admit() calls already confine this request to
    # the client and triggers both admit. These keep the file saying what it can grant.
    if manifest.clients != (client,):
        raise Denied(f"pinned manifest {path} must list exactly one client, {client.repository}, with its ids")
    if not manifest.triggers <= delegation.triggers:
        raise Denied(
            f"pinned manifest {path} lists triggers {sorted(manifest.triggers - delegation.triggers)} "
            f"that {delegation.name} does not admit"
        )
    # A deployed manifest's size is checked against the pools at startup (http_api.manifests);
    # a pinned one arrives with the request, so a size it names is checked here, before a
    # claim is made for a pool that does not exist. The default size is checked at startup.
    if manifest.size != manifest_schema.DEFAULT_SIZE and manifest.size not in sizes.load():
        raise Denied(f"pinned manifest {path} names sandbox size {manifest.size!r}, which has no pool here")
    admit(manifest, claims)
    return manifest, client, sha


def authorize(claims: dict, request: dict, manifests: dict) -> Grant:
    """Turn verified OIDC claims plus a request into a Grant, or raise Denied (or
    pinned.Unavailable, when a pinned manifest cannot be read)."""
    name = request.get("manifest")
    if not isinstance(name, str) or not name:
        raise Denied("the request must name a capability manifest")
    head, delegated, pinned_name = name.partition("/")
    manifest = manifests.get(head)
    if manifest is None:
        raise Denied(f"unknown capability manifest {head!r}")
    sha = ""
    allow_override = False
    if isinstance(manifest, manifest_schema.Delegation):
        # Read this only from the deployed policy, never the client-authored manifest.
        allow_override = manifest.allow_trusted_checkout_override
        if not delegated:
            raise Denied(f"manifest {head} delegates: name a manifest pinned under it, {head}/<name>")
        manifest, client, sha = _pinned(manifest, pinned_name, claims)
    elif delegated:
        raise Denied(f"manifest {head} does not delegate")
    else:
        client = admit(manifest, claims)

    # The request contributes the prompt, the commit or pull request to read, and a
    # CHOICE among the repositories the manifest allows. It never names a model: http_api
    # refuses a supplied `model` that disagrees with the Grant.
    task = request.get("task", "")
    task_file = request.get("task_file", "")
    ref = request.get("ref", "")
    base = request.get("base", "")
    repo = request.get("repo", manifest.sandbox_repos[0])
    if not all(isinstance(v, str) for v in (task, task_file, ref, base, repo)):
        raise Denied("'task', 'task_file', 'ref', 'base' and 'repo' must be strings")
    if repo not in manifest.sandbox_repos:
        raise Denied(f"manifest {manifest.name} does not allow cloning {repo}")
    # `isinstance(x, int)` is True for booleans, so `{"pr": true}` would otherwise become
    # PR number 1 — a real review of a real pull request, from a request that named none.
    pr = request.get("pr", 0)
    if isinstance(pr, bool) or not isinstance(pr, int) or pr < 0:
        raise Denied("'pr' must be a non-negative integer")
    trusted_sha = request.get("trusted_sha", "")
    if not isinstance(trusted_sha, str) or (trusted_sha and not _SHA_RE.fullmatch(trusted_sha)):
        raise Denied("trusted_sha must be a full lowercase commit SHA")
    trusted_ref = request.get("trusted_ref", "")
    if not isinstance(trusted_ref, str) or bool(trusted_ref) != bool(trusted_sha):
        raise Denied("supply trusted_ref and trusted_sha together")
    if trusted_ref and not re.fullmatch(r"refs/heads/[A-Za-z0-9._/-]+", trusted_ref):
        raise Denied("trusted_ref must name an upstream branch under refs/heads/")
    if trusted_sha and not allow_override:
        raise Denied("trusted_sha requires an opted-in delegation")
    if trusted_sha and not (manifest.trusted_files or manifest.trusted_checkout):
        raise Denied("trusted_sha requires trusted_files or trusted_checkout")
    harness_args = tuple(request.get("harness_args", ()))
    if harness_args and manifest.harness == "builtin":
        raise Denied(f"manifest {manifest.name} runs the built-in agent, which takes no harness_args")
    try:
        # Joined, as the harness reads them: a value-taking flag the manifest leaves last
        # takes the caller's first argument as its value.
        harness.check_denied(manifest.harness, manifest.harness_args + harness_args, manifest.trusted_checkout)
        harness.check_overrides(manifest.harness, manifest.harness_args, harness_args)
    except ValueError as exc:
        raise Denied(str(exc)) from None

    return Grant(
        caller=client.repository,
        manifest=name,
        workflow_ref=claims.get("workflow_ref") or "",
        clone_repo=repo,
        model=manifest.model,
        task=task,
        task_file=task_file,
        ref=ref,
        pr=pr,
        base=base,
        effects=manifest.effects,
        input_limits=manifest.input_limits,
        output_limits=manifest.output_limits,
        trusted_sha=trusted_sha,
        trusted_ref=trusted_ref,
        trusted_files=manifest.trusted_files,
        trusted_checkout=manifest.trusted_checkout,
        deadline_s=manifest.deadline_s,
        harness=manifest.harness,
        # The manifest's first: a caller's last flag cannot take one of them as its value,
        # denies add up (--disallowedTools, --exclude-tools), and check_overrides refused a
        # caller's value for a one-value flag the manifest sets, so a caller cannot undo them.
        harness_args=manifest.harness_args + harness_args,
        mcp_services=manifest.mcp_services,
        manifest_sha=sha,
        size=manifest.size,
    )
