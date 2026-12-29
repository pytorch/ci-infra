# agent-sandbox

A sandbox for running an untrusted AI agent in OSDC CI. The agent can *read* from
GitHub and AWS (incl. **Bedrock**) and return results — without ever holding a
credential, and running under gVisor on a dedicated node fleet.

It is **callable over the network like BuildKit**: a runner does
`curl sandbox-agent.ai-sandbox.svc:8080/run …`, gated by a NetworkPolicy that
allows the `arc-runners` namespace (no K8s RBAC on the caller) — exactly how a
runner reaches `buildkitd` on `:1234`.

What works today: gVisor isolation on a dedicated fleet, "use secrets without holding
them" via the signing proxy, BuildKit-style network invocation, and one ephemeral pod
per request so tasks run in parallel with nothing carried over between them. What does
not exist: an output gate on what the agent returns, and a network boundary that
actually holds (see *Limitations*).

## Architecture

```
[arc-runners] runner job ── curl ──► sandbox-agent.ai-sandbox.svc:8080/run
   (no RBAC; NetworkPolicy allow)              │
                                               ▼
   ai-sandbox namespace
   ┌───────────────────────────────────────────────────────────────────────┐
   │ [TRUSTED] sandbox-dispatcher   Deployment on base nodes                 │
   │   • ONE SandboxClaim per /run ──► agent-sandbox controller (own ns)     │
   │   • then runs task.py in the claimed pod via its sandboxd (:9090)       │
   │   • no AWS identity, never clones, never prompts a model                │
   │                       │ claim + sandboxd call                           │
   │                       ▼                                                 │
   │ [UNTRUSTED] sandbox-task-<id>   pod from its size's sandbox template,   │
   │   runtimeClassName: gvisor, running sandboxd until the dispatcher asks  │
   │   • one task then exits; no credentials, no K8s token                   │
   │   • http ─────────► sigv4-proxy (signs Bedrock with IRSA)               │
   │   • http ─────────► git-proxy   (adds the GitHub token, private repos)  │
   │   • http ─────────► mcp-gateway (adds a GitHub App token per grant)     │
   │        pinned to the ai-sandbox gVisor fleet                            │
   └───────────────────────────────────────────────────────────────────────┘
     the credential never shares a node / gVisor sandbox with agent code, and
     the component that can create pods never runs any.
```

Concurrency comes from Karpenter rather than from replicas: N concurrent requests are
N task pods, one per fleet node, and a pending pod adds one. The ceiling is
`MAX_CONCURRENT_TASKS` per dispatcher replica (3 x 20 = 60 tasks), with the namespace
`ResourceQuota` sized behind it — past that a caller gets `429 at capacity`, which the
action retries.

- **Isolation:** `nodepools-agent-sandbox` nodes boot from a custom AMI with
  gVisor (runsc) baked in; the `gvisor` RuntimeClass pins task pods there. IMDS
  hop-limit 1 keeps the node role out of reach. Each request gets a fresh pod, so
  nothing carries over between tasks.
- **Credential:** held by the proxy, never by a task. `aws-sigv4-proxy` signs AWS
  requests with a read-only IRSA role (terraform), pinned to Bedrock in this region
  with `--host`/`--name`; tasks send unsigned HTTP. Public repos are cloned directly and
  anonymously; GitHub credentials live in `git-proxy` (a token, for private repos only —
  see *Private repositories* below) and the MCP gateway (a GitHub App key, Secret
  `mcp-gateway-github-app`).
- **Privilege:** the dispatcher can create SandboxClaims in this namespace — no
  ClusterRole, no write on pods, no secrets. A claim can only name the pool and an
  expiry at most an hour after its creation (`admissionpolicy.yaml`), so the pod spec is
  the template's, not the dispatcher's. The agent-sandbox controller holds the pod-create RBAC and runs on base
  nodes. Task pods run as `sandbox-agent`, which has no RBAC and no mounted token.
- **Invocation:** `sandbox-agent` Service (`:8080`), reachable from `arc-runners`
  via `sandbox-agent-ingress` NetworkPolicy — BuildKit parity.

## First production upgrade from a dispatcher without drain support

A dispatcher restart interrupts its active tasks. Upgrade one cluster at a time after
validating staging. Freeze other deployments and local maintenance for that cluster.

1. From a **pre-upgrade checkout** in `osdc`, use `OSDC_TAINT_NODES=no just drain-runners <cluster>`.
   The legacy recipe needs no drain ConfigMap. Verify every ARC scale set has `spec.maxRunners: 0`
   and no runner pods remain. Don't rely solely on the old recipe's exit code.
2. Confirm the target kube context. In `ai-sandbox`, list every `app=sandbox-dispatcher`
   pod. Require all expected replicas Ready and check `/healthz` on each one, not the Service:
   `kubectl -n ai-sandbox exec <pod> -c dispatcher -- python3 -c 'import http.client as h; c=h.HTTPConnection("::1",8080,timeout=5); c.request("GET","/healthz"); print(c.getresponse().read())'`.
   Wait for `status: ok`, `in_flight: 0` on all replicas, no `sandboxclaims.extensions.agents.x-k8s.io`
   and no active or terminating `app=sandbox-task` pods. Recheck ARC and the replica list.
   Stop if any check fails or new work appears.
3. From the **updated checkout**, run `just deploy-module <cluster> agent-sandbox` only.
   Don't run a full deploy while legacy ARC limits are held at zero. Verify rollout and
   `normal:initial` in `ai-sandbox/sandbox-drain`, then run `just resume-runners <cluster>`
   with the updated recipes. Verify restored limits and run the cluster integration tests.

## Maintenance

`just drain-runners <cluster>` requests a sandbox pause, sets ARC `maxRunners=0` and
waits for runner pods to finish. Each dispatcher stops accepting tasks when it sees
`paused:<generation>` in `/etc/agent-sandbox/drain/state`. A runner that submits a
new task after that may exhaust its retries. Tasks already admitted can finish.

After the runner pods exit, the recipe uses `kubectl exec` to check `/healthz` on
every dispatcher. It waits for the requested generation, zero capacity, zero active
slots, no task claims and no active or terminating task pods, then rechecks ARC.
**Wait for the recipe to succeed**, not just for the runner count to reach zero.

Deploy the updated module before the first drain. A timeout leaves the pause in
place. Retry or run `just resume-runners <cluster>` to verify sandbox capacity before
restoring ARC. Staging deploys explicitly resume runners. Production redeploys preserve
the pause. See [Graceful runner refresh](../../docs/operations.md#graceful-runner-refresh).

## Endpoints

- `GET /healthz` → `{"status":"ok","in_flight":int,"capacity":int,"draining":bool,"generation":str}`.
  Each replica reads `sandbox-drain` from a projected ConfigMap. During maintenance it
  reports zero capacity and returns 429 for new tasks without cancelling admitted work.
  During `resuming`, dispatchers accept tasks so readiness can be verified while ARC remains paused.
  A missing or malformed projection blocks admission and returns 503 on the probe.
- `POST /run` body `{"manifest"?,"repo"?,"ref"?,"pr"?,"base"?,"task"?,"task_file"?,"wait"?}` → an
  envelope the dispatcher builds,
  `{"task_id":str,"state":"done","errors":{…},"effects"?:[…],"inputs":[…],"outputs":[…],"result":{…}}`.
  Every top-level key is the dispatcher's: `errors` are its own (`dispatch`, `task`,
  `outputs`, `effects`), `effects` the proposals that passed screening, `inputs` and
  `outputs` each file's `name`, `bytes` and `sha256`. What the task printed is under
  `result`, so nothing it prints can stand in for those:
  `{"cloned":bool,"head_sha":str,"file_count":int,"top_level":[str],"report":str,"errors":{…}}`,
  plus `"pr":int` echoed back when the request carried one, and `changed_files`,
  `changed_files_total` and `diff_truncated` when `base` is given. Name lists are cut to
  256 KiB each (`top_level_total` / `changed_files_total` carry the real counts) so the
  result always fits the 1 MiB log it travels in. `head_sha` is the commit actually
  checked out: a branch or a pull request head can move, so pin to it, not to what you
  asked for. Likewise `trusted_sha`, present once the manifest's trusted files or
  trusted checkout are installed, is the default-branch commit they came from.

  The model works in a loop (`agent/agent_loop.py`) with three read-only tools over the
  checked-out commit — `list_dir`, `read_file`, `search` — until it answers, or 24 turns
  or 600 s run out (`errors.agent`). The 600 s shrinks to what is left of the task's own
  deadline (the manifest's `sandbox.deadline_seconds`, 900 s by default and at most
  2100 s, passed to the task as `SANDBOX_DEADLINE`, less 30 s), so
  time lost before the loop no longer lets the loop itself run into the task deadline. It
  does not protect the stages before the loop, and a node clock more than 30 s off can
  defeat the margin. Tools also stop, and the model is told
  to answer, once the conversation nears a 200K-token window by the model's own count;
  asking for tools again after that ends the loop with `errors.agent`. The first prompt,
  which has no count yet, is sized to fit at one token per byte (the diff is cut first),
  and each model call is bounded by the loop's wall clock as a whole. Tools read through git (`HEAD:<path>`), never the
  filesystem. The result also carries `turns` and `tool_calls`.

  When a budget refuses a tool call — 120 calls, 768 KiB of tool output, the context
  window, time (refused while 60 s are still left, which no read may spend) or turns (the
  last is kept for the answer) — and
  the model then answers from what it has read, the answer is returned with
  `tools_refused` naming that budget, so it can be told from one written after complete
  reading. (`tools_refused` is set whenever the model was told its budget is spent, which
  with effects allowed can happen without a refused call.) A turn may use up to 16000 tokens, thinking included, and
  300 s. A throttled (429), failed (5xx) or dropped model call is retried up to three
  times with backoff while at least 30 s of the loop's time is left; a call that still
  fails ends the run with `errors.bedrock`, keeping `turns` and `tool_calls`.

  `ref` is a branch, a tag, `refs/pull/<n>/head` or a commit sha, fetched at depth 1. A
  sha must be the full 40 hex characters — an abbreviated one is fetched as a ref name
  and fails. Anything that is not a plain ref name (a refspec, a range, an option) is a
  `400`. **`"pr": <number>` checks out that pull request's head** (`refs/pull/<n>/head`)
  instead of `ref`, which it overrides. Like `ref`, `pr` is a *selector*: it names a pull
  request **of the repository the Grant clones**, so it cannot reach another repo. PR head
  refs live in the base repository, so this reaches a fork's pull request without naming
  the fork.

  `base` is an optional full, lowercase commit sha: the task fetches it too and puts
  `git diff base <checked-out commit>` (bounded) in front of the model, so for a pull
  request pass the merge base. Without it the model gets only the top-level listing. A
  diff that cannot be computed stops the task with `errors.diff` rather than producing a
  review of nothing.

  `manifest` names the capability manifest the call is made under; it is required with a
  token. `repo` chooses among the repositories that manifest allows (the first is the
  default); the model is the manifest's, and a `model` that disagrees is a `403`.
  Waits for the task by default — budget for a cold fleet, where the pod waits on a
  Karpenter node. `"wait": false` returns `202 {"task_id"}` instead.
  `top_level` is the clone's real top-level listing, which is also fed to the
  model — an empty one means the report was not grounded in the repo.
- **Input files.** `POST /run` also takes `multipart/form-data`: the JSON request above
  as the first part, named `request` (same 64 KiB cap), then one part named `file` per
  input file, each with a plain `filename` (`[A-Za-z0-9][A-Za-z0-9._-]*`, at most 128
  characters, no directories). Before the task starts, the dispatcher writes each one to
  `/workspace/inputs/<filename>` in the task pod through `sandboxd`'s file API (`:8080`),
  so files are not bound by env or argument limits. The manifest's `sandbox.input_files`
  caps them: by default 32 files, 1 MiB each, 4 MiB in all. They are checked as they are
  read, after the caller is authorized and a slot is reserved (so the slot count bounds
  the memory uploads hold); a file past a cap is a `413`, and the rest of the body is read
  and dropped so the client still gets the answer. Each file's sha256 is logged with the
  task.

  `"task_file": "<filename>"` in place of `task` makes one of the input files the task,
  for a prompt larger than the request may carry (a task with no tools cannot open a file
  itself). It must name a non-empty file sent with the request; sending `task` too, or
  naming no such file, is a `400`. The file counts against the manifest's input caps like
  any other. The agent reads it as UTF-8 text (anything else stops the task with
  `errors.task`), and each harness takes it without a command-line argument: Claude Code
  on stdin, pi as an attached file, the built-in agent as its task.

  ```
  curl -fsS -m 900 "$SANDBOX/run" -H "Authorization: Bearer $(token)" \
    -F 'request={"manifest":"ciforge-experiments","task":"Review /workspace/inputs/pr.diff"}' \
    -F 'file=@pr.diff'
  ```
- **Output files.** Anything the task writes under `/workspace/outputs` comes back with a
  waited `/run`. After the run (whatever its outcome, so a failed run's transcript is
  still there), the dispatcher lists that directory and reads each file through
  `sandboxd`'s file API, in name order, under the manifest's `sandbox.output_files` cap
  (16 MiB in all by default, at most 128 files, names of plain path components). The task
  stops 60 s before the deadline to leave time for this. What could not be collected is
  said in `errors.outputs`; it does not block effects. With `Accept: multipart/form-data`
  the response is multipart: the envelope as a part named `envelope`, then one part named
  `file` per output, its `filename` the path under `outputs/`. Without it, the envelope
  lists the files but carries no bytes. Nothing is kept after the response: a
  `"wait": false` caller can see the list on `/status` but not the bytes.
- `GET /status/<task_id>?manifest=<name>` → `{"state":"running"}` or the envelope, without
  file bytes. Results are kept in memory for an hour after the task finishes. A task is owned by its caller *and* manifest; one belonging to anyone else
  answers `404`, not `403`, so the endpoint does not confirm that other tasks exist.

## Who may call, and what a call can do

`/run` authenticates the caller with a **GitHub Actions OIDC token** in an
`Authorization: Bearer` header and authorizes it against a **capability manifest**: one
YAML file per use case in `kubernetes/base/capabilities/`, deployed as a ConfigMap and
parsed by `dispatcher/manifest.py`. The request names the manifest; `authorize.py` checks
the token against that manifest's `clients` region and builds the Grant from the rest.

```yaml
name: ciforge-pr-review
owner: pytorch-dev-infra
clients:
  repos:                     # matched on the ids; the name must still match the workflow refs
    - repository: pytorch/ciforge
      repository_id: "1133856973"
      repository_owner_id: "21003710"
  triggers: [pull_request, workflow_run, workflow_dispatch]   # the token's event_name
  workflows: []              # optional: file names allowed to call, at any ref; empty = any
model:
  id: us.anthropic.claude-opus-5-5   # optional; empty = the dispatcher's default
sandbox:
  repos: [pytorch/ciforge, pytorch/pytorch]   # repos the task may clone; first = default
  input_files:               # optional; these are the defaults
    max_count: 32
    max_bytes: 1048576       # one file
    max_total_bytes: 4194304
  output_files:              # optional; the default
    max_total_bytes: 16777216
  deadline_seconds: 900      # optional, 300..2100: from the request to the result
  harness: builtin           # optional: builtin (the default), claude-code or pi
  # harness_args: [--disallowedTools, Bash]   # optional, not for builtin: go before the caller's
  trusted_files:             # optional: from the DEFAULT branch, to a place under $HOME
    - path: .agents/skills/pr-review
      to: .claude/skills/pr-review
  # trusted_checkout: true    # optional, claude-code or pi: the whole DEFAULT branch at ~/trusted
  # mcp_services:            # optional: MCP services the task may use (claude-code, pi)
  #   github:
  #     repos: [pytorch/pytorch]                # 1..16 repositories of ONE owner
  #     toolsets: [issues, pull_requests, repos] # within the service's ceiling
  #     access: read                            # optional: read (the default, and the only one for now)
  #     exclude_tools: [search_issues]          # optional: tools the service must neither offer nor run
  #   clickhouse:
  #     tables: [default.*, materialized_views.*] # whole databases of clickhouse/grants.sql
  #     access: read                            # optional: read (the default)
```

`sandbox.mcp_services` grants MCP services, which tasks reach through the MCP gateway
with no credential in the pod. The services are `github` and `clickhouse`. `repos`,
`toolsets` and `exclude_tools` are GitHub's: its toolsets must be within
the ceiling its server is deployed with (`issues`, `pull_requests`, `repos`), and its
repositories must share one owner, because a GitHub App token covers one installation.
`access` is what the service's credential may do with the granted toolsets: `read`, the
default and the only value accepted until write access has a design of its own.
`exclude_tools` removes tools of the granted toolsets (tools only: the `repos` toolset also
serves files as `repo://` resources, which it does not cover): the gateway sends them to the
server on every call, which then neither lists nor runs them, so even a task with a shell
cannot call one. A `clickhouse` grant must name `tables`, whole databases of
`clickhouse/grants.sql` as `<database>.*`; ClickHouse refuses every other table to the task
([MCP services](#mcp-services)). A
grant is refused for a harness that does not configure MCP (claude-code and pi do;
`builtin` never will) rather than ignored.

**The manifest is the trust anchor, not the client.** A manifest changes only through a
reviewed commit on this repository's default branch plus a deploy, so a pull request
cannot edit the manifest it is judged against. That is why a PR-triggered client is
allowed where its manifest lists `pull_request`, and why the caller's own branch need not
be protected: the Grant bounds what any admitted caller can do — same repositories, same
model, same limits — whoever wrote the workflow. One opt-in exception, a delegating
manifest, reads its grant from the client's repository instead; see below. The loader is strict (unknown keys, empty
required lists and integer ids are errors) and the dispatcher refuses to start without
manifests.

Both workflow refs in the token must be inside the client repository, and `job_workflow_ref`
is required, so an allowed repository cannot delegate its identity to a reusable workflow
living elsewhere. The token's `runner_environment` must be one the manifest lists in
`clients.runner_environments` (default `[self-hosted]`). That is a **shape** check
(`/run` is a ClusterIP reachable only from `arc-runners`), not a trust boundary; a
manifest opts in to `github-hosted` once there is a public endpoint
([docs/public-endpoint.md](docs/public-endpoint.md)).

Two residuals worth knowing:

- **The prompt is caller-controlled**, so a workflow that reads pull-request content can
  shape what the agent is asked to do. The Grant is what bounds the damage.
- **Tokens are replayable until they expire.** `jti` is neither required nor consumed;
  the concurrency cap and the namespace quota bound the damage meanwhile.

### Manifests pinned in the caller's repository

An escape hatch for testing, opted into per manifest. A **delegating** manifest has
`delegate:` in place of `model:`, `sandbox:` and `capabilities:`:

```yaml
name: ciforge-pinned
owner: pytorch-dev-infra
clients:
  repos:
    - {repository: pytorch/ciforge, repository_id: "1133856973", repository_owner_id: "21003710"}
  triggers: [push, workflow_dispatch, schedule]   # a delegation allows only these three
delegate:
  path: .github/agent-sandbox
```

A request naming `ciforge-pinned/<name>` is admitted by the delegation's `clients` region
as usual. The dispatcher then reads `.github/agent-sandbox/<name>.yaml` from the admitted
client's repository at the token's `job_workflow_sha`, the commit of the workflow file
that defines the calling job, and judges the request against that file
(`dispatcher/pinned.py`). A workflow and its manifest are versioned together, and a branch
can try a manifest change through `workflow_dispatch` without a change or deploy here.

The pinned file is an ordinary manifest, with the same schema and ceilings, named
`<name>`. It must also list exactly one client, the delegating repository with its ids,
and only triggers the delegation lists, and it may not delegate again. Its own `clients`
region then applies as well. Tasks are owned by `<repo>:ciforge-pinned/<name>@<sha>`,
so `/status` keeps pinned manifests, and commits of one, apart; the dispatcher log records
the commit beside each grant. A missing or invalid file is a `403` naming the reason (a
GitHub 404 can also mean an unknown commit or a git-proxy token that cannot read the
repository); a file that cannot be fetched, or arrives truncated, is a `502`, after two
retries when the failure was a dropped connection, a timeout, a truncation or a 5xx. Neither falls back to another manifest. A parsed file is cached by
commit, since content at a commit does not change.

The dispatcher has no internet egress, so the file comes through git-proxy, from a
separate port that serves one file directly under `.github/agent-sandbox/`, at a full
commit sha, of a repository on its contents allowlist (see below).

### Enforcement

`REQUIRE_AUTH` in `kubernetes/base/dispatcher.yaml` ships **`true`**: a request with no
`Authorization` header gets `401`. The **`test-agent-sandbox`** integration job sends a
fresh token per request under the `osdc-integration-test` manifest, and asserts that a
request without one is refused.

The flag governs exactly one case, a request with no `Authorization` header at all. A
token that *is* presented is always verified and always authorized, whatever the flag
says. Setting it to `"false"` is a rollback switch, not a posture: an unauthenticated
caller then gets the v1 Grant (`authorize.V1_CLONE_REPO`, the default model), which is
*more* than a caller whose real token was denied, and `/run` reopens to every pod in
`arc-runners`.

Unrecognised values abort at startup rather than defaulting to off: `REQUIRE_AUTH=tru`
under a `== "true"` comparison is a security control disabled by a typo, with no signal
anywhere.

**A delegation moves the trust anchor, and that is the cost of the escape hatch.** Under
`ciforge-pinned`, what a run may use is decided by anyone, or any token, with write access
to `pytorch/ciforge`, not by review here. Protecting ciforge's `main` would not narrow
that: a `workflow_dispatch` on any branch reads that branch's file. What still bounds such
a run:

- the pinned file passes the same schema and global ceilings as a manifest here: deadline,
  input and output limits, harness flags;
- the model is limited by the sigv4-proxy role to the `us.` and `global.` inference profiles
  of Anthropic and OpenAI models (see [Choosing the Bedrock model](#choosing-the-bedrock-model));
- private repositories are reachable only through `kube.PRIVATE_REPOS` and the git-proxy
  allowlist, which name only `pytorch/ciforge`, and through an MCP grant, read-only and only
  on repositories the GitHub App is installed on;
- effects are applied with the calling job's own token, which writes only where that job
  already could;
- a delegation admits only write-gated triggers, so a pull request cannot write the
  manifest it is judged by. PR-triggered review keeps using `ciforge-pr-review`.

### The signing keys

The dispatcher holds create-claim RBAC, so it is the component that must not be able to
reach the internet — its NetworkPolicy allows DNS, the Kubernetes API, task pods'
sandboxd and git-proxy's contents port, and nothing else. The git-proxy port serves one
file path for pinned manifests, not a general way out. GitHub's signing keys therefore arrive as a mounted ConfigMap, refreshed every six
hours by a CronJob (`kubernetes/base/oidc.yaml`) whose Role can patch that one named
object and nothing more.

The manifest declares that ConfigMap with **no `data`** — the content belongs to the
refresher. That is load-bearing rather than tidy: seeding it in the manifest meant every
`kubectl apply` put the seed back over live keys, so each deploy blanked them. `deploy.sh`
runs a refresh immediately after applying, so the window with no keys is minutes rather
than up to six hours, and the dispatcher fails closed throughout it. It skips that
refresh when the ConfigMap already holds a set PyJWT loads, with an RSA key that has a
`kid`, and at least 12 hours left before the dispatcher's 24h limit
(`scripts/jwks_check.py`); the CronJob keeps a healthy set at 18-24h. It never skips when
the deploy changes the image the refresher runs, so a broken refresher shows at once and not
when the keys expire, and `JWKS_FORCE_REFRESH=1` always refreshes. Minutes, not seconds,
and not a bound anyone has measured: the refresh Job has to be scheduled and pull an image, the
kubelet then notices the ConfigMap changed on its own sync period, and the dispatcher
re-reads the mount only every `JWKS_RELOAD_INTERVAL_S`. If that refresh fails on a
cluster with no keys yet, the deploy fails (after its other steps) rather than report
success while every call is refused — unless the Deployment was applied with
`REQUIRE_AUTH: "false"` (the rollback), which still serves callers without a token, so it
only warns; with a key set the dispatcher will still accept for at least another hour in
place, it warns and keeps that set.

The refresher writes a `fetched_at` timestamp *into* the document. That is not
decoration: a ConfigMap volume only updates when its content changes and GitHub rotates
rarely, so judging freshness by file mtime would age out a perfectly healthy key set
while a refresher dead for a month looked identical. The dispatcher refuses keys older
than 24h, which is what turns a silently dead refresher into a loud failure.

Task pods declare no volumes at all, and `kubernetes/base/admissionpolicy.yaml` enforces
that in the API server. **Adding one is a policy change as well as a manifest change** —
the `GITHUB_TOKEN` init-container work is the case this is waiting for.

## The images

`deploy.sh` builds all four and pushes them to the in-cluster Harbor `osdc` project
(public, so nodes pull anonymously via the `harbor:30002` mirror) — same pattern as
`modules/zombie-cleanup`. Each tag is a content hash of its own directory, so an
unchanged tree skips the build, a code change deploys a new immutable tag, and editing
one image does not re-roll another. In a git checkout only tracked files count, so
untracked local files (caches, coverage data, `node_modules/`) never change a tag, and
files are hashed in byte order, so the tag does not depend on the deploy host's locale.
A Harbor lookup that fails for any reason but a missing image fails the deploy rather
than rebuild. The build gets only the files its tag covers. Requires a local docker daemon.

- `ci-agent-sandbox` (`agent/`) — the untrusted task: `task.py` runs one task and exits,
  `sandbox.py` is the clone + Bedrock library, and the pod runs `sandboxd` (copied in
  from the pinned upstream image) to start it. Holds nothing. It also carries the agent
  harnesses' programs, each pinned: Claude Code by checksum, and pi from the lockfile in
  `agent/pi/` (copied from pytorch, `agent/pi/SOURCE.md`) with no package install
  scripts, plus the Node.js, ripgrep and fd it runs on, by checksum. The tag hashes every
  file in `agent/` but tests, so a lockfile change rebuilds it.
- `ci-agent-sandbox-dispatcher` (`dispatcher/`) — the trusted side: the HTTP surface,
  the claims and the `sandboxd` call. The task image needs nothing beyond the standard library but `python3-jsonschema` (from apt, for pi's result check); this one needs more, and the separate-image
  split is what keeps that from mattering. It installs `python3-jwt` and
  `python3-cryptography` **from apt, not pip**, because GitHub signs its OIDC tokens
  RS256 and the standard library has no public-key crypto at all — and `python3-grpcio`
  for `sandboxd`, whose two messages `dispatcher/sandboxd.py` encodes by hand rather than
  depend on generated stubs. None of that reaches
  the sandbox: `agent/` is built from its own Dockerfile and gains nothing from the line.
- `ci-agent-sandbox-postrun` (`postrun/`) — the post-run service (see *Run records*):
  one stdlib HTTP server and `python3-boto3`, also from apt, so the dispatcher image keeps
  no AWS SDK.
- `ci-agent-sandbox-mcp-gateway` (`mcp-gateway/`) — the MCP gateway (`mcp-gateway.yaml`):
  one stdlib HTTP server and `python3-jwt` and `python3-cryptography` from apt, to sign the
  GitHub App's JWT.

## Deploy

```
just deploy-module meta-staging-aws-ue1 nodepools-agent-sandbox   # gVisor fleet
just deploy-module meta-staging-aws-ue1 agent-sandbox             # controller + IRSA + proxy + dispatcher
```

`deploy.sh` applies the upstream [agent-sandbox](https://github.com/kubernetes-sigs/agent-sandbox)
controller first (`kubernetes/controller/`: a pinned release manifest, labelled so
`just remove-module` removes it, and patched to stay on base nodes with resource requests
and a pod cache limited to its own pods) and waits for its CRDs. To upgrade it, bump the
release in `kubernetes/controller/kustomization.yaml`.

### Which clusters

The sandbox runs on every Meta-fleet cluster: `meta-staging-aws-ue1`, `meta-staging-aws-ue2`,
`meta-prod-aws-ue1`, `meta-prod-aws-ue2` and `meta-prod-aws-uw2` (the LF clusters do not run
it). **On prod it must be on all three clusters, not a subset.** The dispatcher is a
ClusterIP Service, reachable only from runners in its own cluster, and the three prod
clusters register the same `mt-` runner labels, each in its own runner group. A job that
asks only for a label can land on any of them, so a cluster without the sandbox fails that
caller's `/run` outright.

There is no failover between clusters. A caller that wants one cluster pins its runner
group, `runs-on: {group: meta-prod-aws-ue2, labels: [mt-...]}`, and then depends on that
cluster alone; one that does not pin gets whichever cluster picks up the job, which works
only because every prod cluster runs the sandbox.

Each cluster's sandbox is independent: its own dispatcher (and 60-task ceiling, see
[Capacity](#capacity)), its own Bedrock IRSA role pinned to that region's `us.` and `global.`
Anthropic and OpenAI inference profiles (see
[Choosing the Bedrock model](#choosing-the-bedrock-model)), and its own gVisor AMI. The same
model IDs work in all three prod regions: us-east-1, us-east-2 and us-west-2 offer the same
`us.` and `global.` profiles.

### Before a cluster's first deploy

Five things live outside the deploy and must exist first, or the merge-queue deploy fails:

1. **The cluster's own gVisor AMI**: `just build-agent-sandbox-ami <cluster>`. The fleet
   selects it by the `Cluster` tag the build records, so clusters sharing a region (all
   Meta clusters are in one AWS account) never launch each other's image. Without it Karpenter never launches a sandbox
   node, and the module's smoke test `test_ami_exists_in_region` fails.
2. **The git-proxy credential**, `secret/git-proxy-credentials` in `ai-sandbox` (see
   [Private repositories](#private-repositories-the-git-credential-proxy)). Without it
   git-proxy never starts and `deploy.sh` times out waiting for its rollout.
3. **The MCP gateway's GitHub App**, `secret/mcp-gateway-github-app` in `ai-sandbox`
   (`app-id` and `private-key`; see [MCP services](#mcp-services)). Without it the gateway
   still starts, but the MCP integration test fails on the cluster.
4. **The ClickHouse MCP server's user**, `secret/clickhouse-mcp-server` in `ai-sandbox`
   (`host` and `password`; see [clickhouse/README.md](clickhouse/README.md)). Without it the
   server still starts, but the ClickHouse integration test fails on the cluster. The server
   reads it only when it starts, so restart it after creating the Secret.
5. **Each Grafana group's account token**, `secret/grafana-<group>-token` in `ai-sandbox`
   (`token`; see [grafana/README.md](grafana/README.md)). Without it the group's server still
   starts, but the Grafana integration test fails on the cluster. Restart the server after
   creating the Secret.

The Bedrock IRSA role, the images (built and pushed to the cluster's Harbor), the
sandboxd token, the MCP grant-signing key (`mcp-grant-key`) and the ClickHouse and Grafana MCP
servers' caller tokens (`clickhouse-mcp-token`, `grafana-<group>-mcp-token`) are created by
`just deploy-module`.

## How a task runs

1. The dispatcher creates a `SandboxClaim` against its manifest's size's warm pool,
   `sandbox-<size>` (see [Sandbox sizes](#sandbox-sizes)): the pool name, the size label and
   a `shutdownTime` (the deadline plus a minute), nothing about the task.
2. The controller turns it into a pod from that size's template, rendered from
   `scripts/sandbox-template.yaml.tpl`. The
   pod runs `sandboxd`, not the task. The pool is at 0 replicas, so today every claim
   is a cold start; warm pods are a replica change away.
3. When the claim is Ready, the dispatcher calls the pod's `sandboxd`
   (`ExecuteWithLimits` on `:9090`) to run `task.py` with the task's env, under the
   remaining deadline, and gets back its exit code, stdout (the result JSON) and stderr.
4. The dispatcher deletes the claim; the controller deletes the pod.

Nothing per-task is in the pod spec, so a pod the controller replaces has nothing to
re-run. If the dispatcher dies mid-task, the call drops and `sandboxd` kills the task; the
claim expires at its `shutdownTime`.

`sandboxd` runs whatever it is sent, and its file API on `:8080` reads and writes
anywhere under `/workspace`, so who can reach it is the boundary:

- **Network:** `sandbox-task-ingress` admits only the dispatcher, on `:9090` (processes)
  and `:8080` (files). The pod never connects to the dispatcher.
- **Token:** `sandboxd` requires a bearer token on both ports. The pod spec carries only its SHA-256
  digest (in the template); the dispatcher reads the token from the `sandboxd-token`
  Secret, which `deploy.sh` mints on first deploy. One token for all task pods, because a
  warm pod exists before its task. Each call does hand the token to that pod's `sandboxd`,
  which runs the task as the same user, so treat it as readable by task code: the network
  rule above is what keeps task pods apart, and the token covers what that rule does not
  see. Rotate by deleting the Secret and redeploying.
- **No TLS** (`sandboxd` does not terminate it): the prompt and result cross the pod
  network in plaintext, as they already do on the caller's `/run`.
- Code inside a task can reach its own `sandboxd`, which gains it nothing: it already runs
  code in that pod. It could also kill or impersonate it and lie about the result — the
  same as a task that lies, and the result is already untrusted.

## Use it (from a workflow job on an OSDC runner)

Prefer the action below. By hand, from a job with `permissions: id-token: write` whose
repository, trigger and workflow a manifest admits:

```
SANDBOX=http://sandbox-agent.ai-sandbox.svc.cluster.local:8080
token() {   # a fresh one per call: they expire within minutes
  curl -fsS -H "Authorization: bearer $ACTIONS_ID_TOKEN_REQUEST_TOKEN" \
    "$ACTIONS_ID_TOKEN_REQUEST_URL&audience=agent-service" | jq -r .value
}
# -m 900: the call waits for the task, and a cold fleet waits for a Karpenter node. Use
# more under a manifest whose sandbox.deadline_seconds is longer than the 900 s default.
curl -fsS -m 900 -X POST "$SANDBOX/run" -H "Authorization: Bearer $(token)" \
  -H 'Content-Type: application/json' \
  -d '{"manifest":"ciforge-experiments","ref":"main","task":"Summarize the build layout"}'

# Review a pull request of the manifest's repository: `pr` checks out its head, and
# `base` (the merge base) hands the agent the diff; without `base` it sees the tree only.
curl -fsS -m 900 -X POST "$SANDBOX/run" -H "Authorization: Bearer $(token)" \
  -H 'Content-Type: application/json' \
  -d '{"manifest":"ciforge-experiments","pr":1234,"base":"<merge-base sha>","task":"What does this change touch?"}'

# Or don't hold the connection open; /status needs the same identity and manifest:
TASK=$(curl -fsS -X POST "$SANDBOX/run" -H "Authorization: Bearer $(token)" \
  -d '{"manifest":"ciforge-experiments","wait":false}' | jq -r .task_id)
curl -fsS -H "Authorization: Bearer $(token)" "$SANDBOX/status/$TASK?manifest=ciforge-experiments"
```
**The caller does not pick the model**, and picks the repository only among those its
manifest allows. The model is the manifest's `model.id`, or `BEDROCK_DEFAULT_MODEL_ID`
(set at deploy time from `clusters.yaml` → `agent_sandbox.default_model_id`) when the
manifest leaves it empty or the call is unauthenticated.

## Private repositories: the git credential proxy

A task pod holds no GitHub credential, so an anonymous fetch reaches **public
repositories only** — a private one fails with `could not read Username`. `git-proxy`
is the answer, and it is the same shape as `sigv4-proxy`: the credential lives in the
proxy, the agent sends an unauthenticated request, and the proxy authenticates it on
the way out. The agent never learns the token.

Two properties do the security work, and neither is the token's own scope:

- **An allowlist**, a literal in `kubernetes/base/git-proxy.yaml`. A proxy that
  forwarded any path with a token attached would let anything that can reach it read
  every repo that token can. Add a repo there, in review, the way a manifest grants
  one.
- **Read only.** Only the two endpoints `git fetch` uses are routed; `git-receive-pack`
  is not a location and `service=git-receive-pack` is refused, so a token that happens
  to carry write access cannot push through it.

A second server, on `:8081`, serves the dispatcher a pinned manifest: `GET
/contents/<owner>/<repo>/<40-hex sha>/.github/agent-sandbox/<name>.yaml`, for a
repository on a second, separate allowlist (`$contents_allowed`), forwarded to the REST
contents API with the same credential and the same TLS verification. The token must
therefore be accepted by the REST API for Contents read as well as by git. NetworkPolicy
admits task pods to `:8080` only and the dispatcher to `:8081` only.

The credential is **not** created by `deploy.sh` — it is a GitHub token, and the deploy
has no business minting one. Create it out of band:

```
TOKEN=<a token with contents:read on the allowlisted repos>
kubectl create secret generic git-proxy-credentials -n ai-sandbox \
  --from-literal=basic-auth="$(printf 'x-access-token:%s' "$TOKEN" | base64 | tr -d '\n')"
```

Pre-encoded because git over HTTPS authenticates with Basic and nginx cannot base64 at
render time. A GitHub App installation token is the better source than a PAT — an hour
long and scoped per repo — but it needs a refresher, which this does not yet have.
`pytorch/ciforge` is granted by both ciforge manifests and listed in
`kube.PRIVATE_REPOS`, so an authenticated ciforge caller clones it through the proxy.
Only repositories in `PRIVATE_REPOS` are routed that way — a public clone goes straight
to github.com, so the proxy being down or unconfigured cannot break one. Every private
repository a manifest grants must be in `PRIVATE_REPOS` and in the nginx allowlist:
granted but not routed fetches anonymously and 404s, routed but not allowlisted gets a
403 (`test_authorize` and `test_dispatcher` check both pairings).

## Calling it from a workflow

`action/` is a composite action that mints the job's OIDC token, calls `/run` under a
manifest, and exposes `task-id`, `report`, `result-file` (the envelope as JSON) and, on a
waited run, `outputs-dir`, `conclusion`, `execution_file` and `structured_output`. It retries only a
`429` (jittered backoff under `max-wait` seconds), never a failure after the task was
admitted. Pin it by commit sha; it runs with the calling job's identity.

```yaml
permissions:
  id-token: write
steps:
  - uses: pytorch/ci-infra/osdc/modules/agent-sandbox/action@<sha>
    id: sandbox
    with:
      manifest: ciforge-pr-review
      repo: pytorch/pytorch
      ref: main
      task: "Summarize the build system."
  # The report is model output: write it to the step summary, never echo it into the
  # log, where a line starting with `::` would be read as a workflow command. Read it
  # from the result file: Linux caps one environment variable at 128 KiB, and a long
  # report passed through `env:` would stop the step from starting.
  - run: jq -r .result.report "$RESULT_FILE" >> "$GITHUB_STEP_SUMMARY"
    env:
      RESULT_FILE: ${{ steps.sandbox.outputs.result-file }}
```

Input files go up with `input-files` (runner paths, one per line; each lands at
`/workspace/inputs/<basename>`). `task-file`, a runner path, sends a prompt too large for
`task` the same way and names it as the task (`task_file` on `/run`); give one of `task`
and `task-file`. On a waited run the files the task left in
`/workspace/outputs` come back to `outputs-dir` (a fresh directory under `RUNNER_TEMP` by
default; one you name must be empty), each checked against the size and sha256 the
envelope lists. The action also sets claude-code-base-action's outputs from them, so a
workflow can swap that action for this one without changing later steps: `conclusion`,
`execution_file` (the task's `execution.json`) and `structured_output` (the JSON in its
`structured_output.json`).

```yaml
  - uses: pytorch/ci-infra/osdc/modules/agent-sandbox/action@<sha>
    id: review
    with:
      manifest: ciforge-pr-review
      ref: ${{ needs.prepare.outputs.head_sha }}
      input-files: |
        /tmp/pr-diff.txt
        /tmp/pr-comments.json
      task: Review the change described in /workspace/inputs.
  - run: jq . "${{ steps.review.outputs.execution_file }}" > /dev/null
```

To review a pull request, pass its head sha as `ref` (or `refs/pull/<n>/head`, the ref
the dispatcher checks out when given a `pr` number) and the merge base as `base`, so the
agent is given the diff.

## The task's filesystem, and trusted files

`sandboxd`'s root is `/workspace`. The repository is checked out at `/workspace/repo`;
input files arrive in `/workspace/inputs`; whatever the task leaves in
`/workspace/outputs` is returned; and the task process starts in `/workspace/run`, which
is empty. Keeping the working directory apart from the checkout means settings the
reviewed code ships for an agent harness (its own `.claude/`, say) are not picked up as
the harness's own.

A manifest can name **trusted files**: paths taken from the **default branch** of the
repository the task clones, never from the ref under review, and copied under the task's
home directory (`/home/sandbox`). The pod makes one more depth-1 fetch, of the default
branch, into the same repository and copies the named files out of git's object store, so
the checkout stays the commit under review. This is how a review gets its skills: the
pull request can change `.agents/skills/pr-review` in its own tree, but the copy at
`~/.claude/skills/pr-review` is the one the repository has accepted. Only regular files
are copied (a symlink or submodule is refused), at most 512 files and 8 MiB in all, checked
before any is read, within two minutes, and a task whose
trusted files cannot be installed stops with `errors.trusted_files` rather than run
without them.

`sandbox.trusted_checkout: true` checks the **whole** default branch out at
`~/trusted` (`/home/sandbox/trusted`), for an agent that
searches what the repository has accepted: a review's `REVIEW.md` guides wherever they
live, say. It is the default branch's current tip, a git worktree of the same repository
written from the same fetch, so the checkout under review is untouched; the file caps
above do not apply to it (pytorch main, 21,838 files and 253 MB, took 1.37–2.10s over
three runs in one task pod, after the fetch). Symlinks are written as plain files holding
their target, submodules are left empty, and it shares the trusted files' two minutes and
their `errors.trusted_files`. It is written before them, so a trusted file installed at a
git config or attributes path cannot change it. Only `claude-code` and `pi` can read it (the built-in
agent's tools see the checkout under review alone); what the agent may read in it is up
to its harness arguments, as for the checkout under review. A trusted file may not land
there, and the harness flags that load a file as instructions, code or a schema
(`--system-prompt-file`, `-e`, `--skill`, `--result-schema` and the like) take a path
under `/home/sandbox` as before, but not one inside the checkout.

## Agent harnesses

A manifest's `sandbox.harness` picks what runs the task: `builtin`, this module's own
agent loop (the default), `claude-code` or `pi`. With `claude-code` the task image runs Claude
Code 2.1.280 (pinned in `agent/Dockerfile`, with the version pytorch's hardened PR review
pins) from `/workspace/run`:

```
claude -p --setting-sources user --output-format stream-json --verbose \
  --permission-mode manual <manifest harness_args> <caller harness_args> -- <task>
```

The manifest's `sandbox.harness_args` and then the caller's `harness_args` (a list, at
most 64 entries and 16 KiB) are passed through unchanged, except that the dispatcher
refuses, with 403, the flags the harness's deny-list names (`--dangerously-skip-permissions`,
`--settings`, `--model` and others; the list and the reasons are in
[docs/harness-denied-flags.md](docs/harness-denied-flags.md)). That list guards against
mistakes; what a task must not do, such as run shell commands, its manifest denies in its
own `harness_args`. A caller may not set again a flag the manifest already sets and that
takes one value (pi's `--tools`, `--append-system-prompt`, `--result-schema`, `--thinking`;
Claude Code's `--tools`, `--max-turns`, `--effort` and the like): that is refused with 403
rather than letting the caller's value silently replace the manifest's. Flags that only add
a restriction (`--exclude-tools`, `--disallowedTools`) add up instead, so a caller can
always narrow. `harness_args` for a `builtin` manifest is refused with 403 too. From
the action, pass them as `harness-args`: it splits them as a shell would (a
backslash-newline joins lines; `#` is not a comment).

The permission mode is `manual` because on a newer model Claude Code would otherwise
start in `auto`, where a model approves each tool call. A caller may pick `plan`,
`dontAsk` or `acceptEdits` instead; `auto` and `bypassPermissions` are refused.

Claude Code reaches Bedrock through the sigv4 proxy (`CLAUDE_CODE_USE_BEDROCK`,
`ANTHROPIC_BEDROCK_BASE_URL`, `CLAUDE_CODE_SKIP_BEDROCK_AUTH`), on the manifest's model,
with sub-agents forced onto the same model and kept in the foreground, and its
nonessential traffic off. The whole run is returned as `outputs/execution.json` (the
messages as a JSON array, as claude-code-base-action writes it) and, with `--json-schema`,
`outputs/structured_output.json`; the action turns these into `execution_file` and
`structured_output`. The final text is the task's `report`.

There is no `gh` or GitHub token in the sandbox; a task reads GitHub through the MCP
gateway, and [docs/github-from-the-sandbox.md](docs/github-from-the-sandbox.md) maps the
common `gh api` calls to the MCP tools.

A manifest granting `mcp_services` gives Claude Code the gateway's URL for each service
(`--mcp-config <harness file> --strict-mcp-config`, the file outside the checkout, its one
header the task's signed grant), and nothing else: a checkout's `.mcp.json` is not read. The tools
appear as `mcp__<service>__<tool>` (`mcp__github__issue_read`); in `-p` mode they need
pre-approving with `--allowedTools`, like any tool. Claude Code's MCP resource tools
(`ListMcpResourcesTool`, `ReadMcpResourceTool`, `ReadMcpResourceDirTool`), which need no
approval and read by URI around that list, are disallowed whenever MCP is on.

`--allowedTools` only pre-approves tools: Claude Code still offers every built-in tool
and auto-approves shell commands it considers read-only (a sub-agent ran `find` on
staging without Bash in the list), while writes and network calls are refused in `-p`
mode. To limit the tool set, pass `--tools`, or `--disallowedTools` as pytorch's review
does. The task pod can reach any HTTPS endpoint (for the git clone), so allowing Bash also
allows the network, and every repository git-proxy serves.

### pi

With `pi` the task image runs [pi](https://github.com/earendil-works/pi) 1.8.0 (the
lockfile in `agent/pi/`, the version pytorch's pi-agent pins) from `/workspace`, with
every source of configuration off but the ones the harness names:

```
pi --mode json --no-approve --no-extensions --no-skills --no-prompt-templates \
   --no-themes --no-context-files --no-mcp --no-session \
   [-e /opt/pi/submit-result.ts] --provider amazon-bedrock --model <manifest model> \
   --tools <allowlist> [--exclude-tools <exclusions>] \
   <manifest harness_args> <caller harness_args> -- @<task file>
```

pi reaches Bedrock through the sigv4 proxy: a `models.json` in a config directory of the
harness's own (`PI_CODING_AGENT_DIR`, outside `/workspace` and the home directory) points
the `amazon-bedrock` provider at the proxy and defines the Bedrock models pi's catalog
lacks (see [Adding a model](#adding-a-model)), and pi signs with placeholder keys the proxy
replaces (`AWS_BEDROCK_SKIP_AUTH`, `AWS_BEDROCK_FORCE_HTTP1`). It runs offline, with
telemetry and version checks off, and its stdin closed. The harness checks the manifest's
model with `pi --list-models` first and stops the task if pi does not know it: pi would
otherwise warn and run a different model.

Tools: the allowlist is the last `--tools` (or `-t`) among the manifest's and the caller's
args, `read,grep,find,ls` without one, and `--tools ""` means none. Every tool any
`--exclude-tools` (or `-xt`) names stays excluded; both take names or patterns (`*`). The
harness takes every tool flag out of the args and passes pi one `--tools` and one
`--exclude-tools`, which pi applies after `--tools`, so a manifest denies bash with
`harness_args: [--exclude-tools, bash]` and no caller argument, `--tools "*"` included,
brings it back. They go before the manifest's and caller's args, where nothing appended
can hide them. A `+name` or `-name` entry is refused: pi reads it as an edit to its own
defaults, which include bash. A run that offered or used a tool outside the allowlist
fails.

`--result-schema <JSON, or a path under /home/sandbox>` is the harness's own flag, never
passed to pi (the last one wins; a caller may not set it when the manifest does). With it, pi loads `submit-result.ts` (copied from
pytorch), whose `submit_result` tool validates the answer against the schema and returns
errors to the model for a retry. The answer is taken from pi's own record of the last
`submit_result` call it accepted, never from the file the extension writes (a model with a
write tool could write that file itself), and checked against the schema again in Python
(`python3-jsonschema`). It is the task's structured output, dropped if the run fails; a run
that ends without calling it, or whose answer does not match the schema, fails, and an
`outputs/structured_output.json` left by an earlier run is removed first.

The run comes back as for claude-code: `outputs/execution.json` in claude-code-base-action's
shape (`pi_harness.execution_messages`, a Python port of pytorch's `claude-execution.jq`,
checked against that filter's output; `agent/pi/SOURCE.md` says why it is not run with jq),
`outputs/structured_output.json` with a schema, and pi's raw events in `outputs/trace.jsonl`
(named to sort after the others: outputs are collected in name order up to the manifest's cap). The task's `report` is the
last reply, and `harness` has the turns, tokens and cost. pi exits 0 when a model call
fails, and when the final reply hits the model's output token limit, so the harness reads
the last reply's stop reason and reports either in `errors.harness` (a cut-off reply's
partial text stays in `report`, as pi's text mode prints it).

`--append-system-prompt <text>` is passed as text: the harness writes every one, in order
and joined by a blank line as pi joins repeated ones (they come from the manifest or the
caller, never both: see `SINGLE_VALUE_FLAGS`), to a file of its own and gives pi that path, since pi would otherwise read a
file whose name the value happens to be.

A manifest granting `mcp_services` gives pi an `mcp.json` in its agent dir naming the
gateway's URL for each service (its one header the task's signed grant), and the harness
drops `--no-mcp` and loads pi's built-in MCP back with `-e builtin:mcp` (the isolating
`--no-extensions` turns it off along with every other extension). Each server has `direct` exposure and `autoEnableCodemode` is off, so every
MCP call is a declared tool call the allowlist applies to; `codemode` and `tool_search`,
which would reach MCP tools whatever the allowlist says, and the resource tools
(`list_mcp_resources`, `list_mcp_resource_templates`, `read_mcp_resource`), which read by
URI around any `mcp__` exclusion, are always excluded. The final `--tools` adds
`mcp__<service>__*` per granted service, so a manifest's
`--exclude-tools mcp__github__search_issues` removes one tool. Such an exclusion only
shapes what pi offers the model: a task with a shell could call the gateway with its grant
itself. The grant's `exclude_tools` holds either way, since the gateway sends it to the
server on every call (see `sandbox.mcp_services`). A checkout's
`.pi/mcp.json` is not read: project trust is never granted (checked with pi 1.8.0's
`pi mcp list`: "ignored because the project is not trusted").

The dispatcher refuses the pi flags that would undo this (its deny-list in
[docs/harness-denied-flags.md](docs/harness-denied-flags.md)), accepts `-e`/`--extension`
and `--skill` only with a path under `/home/sandbox` (the manifest's trusted files), and
refuses any argument starting with `@`, which pi reads as a file to attach, and a bare
`--`, after which pi reads everything as the prompt.

To add another harness, follow [docs/adding-a-harness.md](docs/adding-a-harness.md).

## Writes: proposed in the sandbox, applied outside it

The agent never writes. When its manifest lists `capabilities.effects`, the agent gets a
`propose_effect` tool and can propose a PR comment or a check run; the task returns the
proposals in `effects`. The dispatcher screens them against the Grant
(`dispatcher/effects.py`): the kind must be listed, bodies fit `max_bytes`, a check run's
conclusion comes from the manifest's set and its name from the manifest. Effects need the
request's `ref` to be a commit sha, and the task must report having checked out exactly
that commit — so a run selected only by `pr` gets no effects; pass the head sha as `ref`.
Every accepted effect is pinned to that commit and to the cloned repository, and opens
with a provenance line. Every `@pytorchbot` or `@pytorchmergebot` mention in a body is
put in a code span, so pytorch-bot cannot read it as a command. Rejections are reported
in `errors.effects` (a warning, not a failed step); a run that did not finish proposes
nothing.

The tool is offered each effect's `max_bytes` less the provenance line, and checks a
check run's title as screening does, so a proposal it accepts is not dropped for size
afterwards. Proposing is how the agent delivers its answer, so it stays open after the
read budget is spent: once the agent has seen that — a refused read, or a note on the
result of the call that spent the budget — it may propose in one more turn, and any tool
call after that ends the run. Two turns, and twice the time reserve (120 s), are kept back
for this (the proposal and the answer), so neither limit cuts it short.

The action applies what survives when called with `apply-effects: "true"`, `wait: "true"`
and a `pr-number` (`action/apply_effects.py`), reading the result its own `/run` step just wrote
in the same job, using the `github-token` input. That defaults to the job's token, which
can write only to the calling repository; a caller that reviews another repository must
pass a token for it (a GitHub App installation token), and the step refuses to start with
the job's token otherwise. A comment is posted as a pull-request review with
`commit_id` set to the reviewed commit, a check run is created on that commit, effects for
another repository are refused, and nothing is written if the pull request has moved on.
For PR-triggered callers, run the whole call — `/run` and the apply step — in a
`workflow_run` job on the default branch, fed only the PR number by the untrusted stage;
never apply an artifact produced by another job.

## Sandbox sizes

Each size is a def in `defs/`, one file per size, written as a runner def
(`modules/arc-runners/defs`) plus `runtime`, with the same field names and meanings:

```yaml
sandbox:
  name: l-x86iavx512-6-11     # also the file name
  instance_type: c7a.2xlarge  # an instance type its fleet runs
  node_fleet: ai-sandbox      # a fleet in nodepools-agent-sandbox/defs
  disk_size: 20               # GiB of ephemeral storage
  vcpu: 6
  memory: 11Gi
  gpu: 0                      # only 0 for now
  runtime: gvisor             # only gvisor
```

`deploy.sh` runs `scripts/generate_sizes.py`, which turns each def into a SandboxTemplate
and a warm pool named `sandbox-<size>` (from `scripts/sandbox-template.yaml.tpl`, with
requests equal to limits from the def) and lists them all in the `sandbox-sizes` ConfigMap.
The output lands in `generated/` and is applied with the rest of the module.

| Size | vCPU / memory | Per c7a.2xlarge | Used by |
|---|---|---|---|
| `l-x86iavx512-6-11` | 6 / 11 GiB | 1, alone on its node | every manifest (the default) |

A manifest picks its size with `sandbox.size` (default `l-x86iavx512-6-11`, today the only
one), so a size added later is opted into per manifest:

```yaml
sandbox:
  repos: [pytorch/pytorch]
  size: l-x86iavx512-6-11
```

The dispatcher refuses to start if a manifest names a size with no pool, and
`dispatcher/test_manifest.py` fails first if it names one with no def.

The generator fails the deploy on a def that is malformed, carries a runner capacity field
(`max_runners`, `proactive_capacity`, ...: nothing here would enforce them), asks for a GPU
or another runtime, names a fleet or instance type the gVisor fleets do not have, or does
not fit once on its instance type. Fit counts the node's kube-reserved, eviction and fleet
daemonsets: 0.74 vCPU / 1338 MiB on a sandbox node
(`FLEET_DAEMONSET_MEASURED`), plus whatever the repo's daemonset scan has grown by since,
so a daemonset gaining requests changes the pinned packing and fails CI.

A GPU size needs more than a def: its own fleet with a GPU gVisor image, a RuntimeClass of
its own (`gvisor-gpu`: GPU mode needs a different handler), the generator accepting
`gpu` above 0, and the pod admission policy allowing `nvidia.com/gpu`.

To add a size: add `defs/<name>.yaml`, check how many fit per node with
`generate_sizes.slots_per_node` and pin that in `scripts/test_generate_sizes.py`
(`test_packing_is_pinned`), and redo the quota (see [Capacity](#capacity)) if it is the
largest slot.

## Run records

Every finished task can be written to its cluster's private S3 bucket,
`pytorch-agent-sandbox-runs-<cluster>` (`terraform/runs.tf`): its record (the `/run` envelope:
result, errors, effects, the file listings) and its output files, which include the
agent's transcript. The writer is `sandbox-postrun`, a small service in this namespace:

- **It holds the credential, not the dispatcher.** Its IRSA role can only `PutObject`
  under its own cluster's prefix: no read, list or delete. The dispatcher keeps no AWS
  identity and no egress outside the cluster. Only the dispatcher can call the service:
  `postrun-ingress`, plus a bearer token from the `postrun-token` Secret, which
  `deploy.sh` mints and only those two pods mount (task pods see the sandboxd token, so it
  is a separate one).
- **One bucket per cluster**, in its region and its own terraform state, like hf-cache's,
  so records never cross regions and removing the module removes the bucket and its
  records. Public access is blocked, objects are SSE-S3 encrypted and versioned (an
  overwrite keeps the earlier version). A record expires after `runs_retention_days` (90),
  and an expired or overwritten version is deleted that many days later.
  The bucket policy denies non-TLS access and lets only the `SSOViewOnly` and `SSOAdmin`
  roles read record contents.
- **Layout:** `<cluster>/<manifest>/<owner>/<repo>/<YYYY-MM-DD>/<task_id>/` holding
  `files/<name>` (or `files-by-hash/<sha256>` for a name too long for an S3 key) and then
  `record.json`, which lists every file's key and is written last, so a run with a
  `record.json` has all of its files. At startup the service writes `<cluster>/_health`
  and exits if it cannot, so a pod that cannot write to the bucket crashloops and
  `deploy.sh`'s rollout wait fails.
- **Best-effort.** The caller already gets its result and files from `/run`; a record that
  cannot be written is retried and then logged, never a failed task.
- **The hand-off** (`dispatcher/handoff.py`): after a task's result is stored, the
  dispatcher POSTs the run (manifest, caller, repo, ref, PR, model, harness, task), the
  envelope and the files to `sandbox-postrun`, queued for one sender thread that sends
  them in order: three attempts, 5 s and 30 s apart, each allowed 120 s. At most one
  hand-off per task slot (`MAX_CONCURRENT_TASKS`) and 32 MiB of file bytes are pending
  per replica; past that a run is skipped and logged, and a dispatcher restart drops
  whatever is pending. `POSTRUN_URL` unset turns the hand-off off.

### Planned: effects applied by this service

Not built yet; today the calling job applies effects (`action/apply_effects.py`, with its
own `github-token`). The plan is to move that step here, so the dispatcher initiates every
effect and no caller needs write access to the repository it targets.

- **Flow.** After a clean run, the dispatcher sends the effects that passed screening in the
  same post-run handoff as the record. The service writes the record first, then applies
  the effects, so every write to GitHub has a stored run behind it.
- **Credential.** The service holds the GitHub write credential, as it holds the S3 role
  now; the dispatcher still holds none. The credential should be easy to rotate, and adding
  an effect kind should not need broad repository write. One option: a GitHub App with only
  `Actions: write` that dispatches a trusted workflow in the client repository, which
  applies the effect with its own `GITHUB_TOKEN`. The choice is open.
- **Delivery.** Records are best-effort; an effect must not be applied twice when a handoff
  is retried, so each carries a key (task id and effect index). The service checks what the
  action checks today: the target is the cloned repository, and the pull request has not
  moved past the reviewed commit.
- **Result.** `/run` returns before the service runs, so whether each effect was applied is
  written to the run record, not the `/run` envelope.

When this lands, the action's `apply-effects` step is removed.

## Capacity

A sandbox slot is **6 vCPU / 11 GiB / 20 GiB disk with requests == limits** (Guaranteed
QoS), so capacity per node is a division rather than a guess. **One slot per
`c7a.2xlarge`** fleet node, and what it leaves is too little for a second, so a sandbox
never shares its node with another:

| | vCPU | MiB |
|---|---|---|
| allocatable (8 vCPU / 16 GiB, maxPods 58) | 7.91 | 14624 |
| less fleet daemonsets (`alloy-logging` 0.51/1074, rest ~0.23/264) | 0.74 | 1338 |
| free for sandboxes | 7.17 | 13286 |
| less one slot (6 vCPU / 11 GiB) | **1.17** | **2022** |

Both numbers are measured on a live node — AWS-advertised specs overstate usable
memory, and `allocatable` already nets out kube-reserved, which scales with
`maxPods`. The daemonset row was measured on a staging sandbox node on 2026-12-09;
`hf-cache-mount` does not run there, since task pods never mount the HF cache. Don't
scale this table linearly when changing instance size. CPU is whole cores because the
static CPU manager pins them, so 6 is the most that fits.

Memory is the tighter dimension: a cluster-wide daemonset gaining ~2 GiB of requests
stops a sandbox fitting at all, which the smoke test's live packing check catches.

Concurrency is bounded by the dispatcher's ceiling, 3 replicas x `MAX_CONCURRENT_TASKS`
20 = 60 tasks, not by the node count. The `ResourceQuota` is sized for 60
tasks at the largest slot plus the standing pods (its comment shows the arithmetic), so a
caller over the ceiling always gets the dispatcher's 429, never a pod the quota refuses;
`scripts/test_generate_sizes.py` fails when a bigger size or more replicas outgrow it.
Karpenter adds a node when a task pod is pending and takes it back when the
node empties. The trade is latency — a request that has to wait for a new node pays
1–2 minutes before the task starts.

## Choosing the Bedrock model

**It must be a cross-region inference profile ID (`us.` / `global.` prefix), not
a bare foundation-model ID.** In `us-east-1` every Anthropic model on Bedrock is
`INFERENCE_PROFILE`-only; the one still advertising `ON_DEMAND`
(`anthropic.claude-3-haiku-20240307-v1:0`) is refused by the provider:

```
ResourceNotFoundException: Access denied. This Model is marked by provider as
Legacy and you have not been actively using the model in the last 30 days.
```

So "just use an old cheap model" is not an option — the current default is
`us.anthropic.claude-haiku-5-5` (cheapest current model). To list
what this account can actually invoke:

```bash
aws bedrock list-foundation-models --region us-east-1 --by-provider anthropic \
  --query 'modelSummaries[].[modelId,inferenceTypesSupported,modelLifecycle.status]' --output table
aws bedrock list-inference-profiles --region us-east-1 \
  --query 'inferenceProfileSummaries[?contains(inferenceProfileId, `anthropic`) || contains(inferenceProfileId, `openai`)].inferenceProfileId' --output table
```

The IRSA policy allows two providers, Anthropic and OpenAI (pytorch's issue triage runs
on `global.openai.gpt-6.1-sol` with the pi harness), through this region's `us.` and
`global.` inference profiles: `us.anthropic.*`, `global.anthropic.*`, `us.openai.*`,
`global.openai.*`. Because a `us.` profile routes the request to any US region, and a
`global.` one to any commercial region, it also grants `bedrock:InvokeModel` on
`arn:aws:bedrock:*::foundation-model/anthropic.*` and `.../openai.*` — with the region
pinned, invokes fail `AccessDenied` whenever routing leaves the cluster's region. (A
global profile's routed model ARN has no region, which `*` matches too.)

The foundation-model half is conditioned on `bedrock:InferenceProfileArn` matching
one of those profiles, so it authorizes only the routed tail of a profile invoke. A
direct on-demand invoke carries no profile ARN in its request context and is denied,
which makes the profile the only path in — and the model comes from the manifest (or
the dispatcher's default), so that boundary is the one bounding what can be invoked.

Changing either half needs **two** checks after `just deploy-module`, because IAM
accepts an unknown condition key silently and a misspelling denies everything:

1. a routed invoke through the profile succeeds (the canary covers this);
2. a direct `anthropic.claude-...` (or `openai....`) foundation-model invoke returns
   `AccessDenied`.

One call on its own can't tell a wrong condition key from a wrong request. AWS also
documents an org-level SCP that denies `bedrock:*` when a profile ARN is present but
doesn't match — worth having if this role ever gains other statements that grant
foundation-model access, but it lives outside this repo.
Background: [Securing Amazon Bedrock cross-Region inference](https://aws.amazon.com/blogs/machine-learning/securing-amazon-bedrock-cross-region-inference-geographic-and-global/).

### Adding a model

1. **Find the exact inference-profile ID** in the cluster's region (`aws bedrock
   list-inference-profiles --region <region>`): a `us.` or `global.` ID, never a bare
   foundation-model ID.
2. **Check the IRSA policy covers it.** `terraform/main.tf` allows the `us.` and `global.`
   profiles of `anthropic` and `openai` models. Another provider needs both lists
   (`bedrock_model_providers`, and so the profiles and routed foundation models) extended,
   then the two checks above after the deploy.
3. **Check the harness knows it.** Claude Code takes any Bedrock ID it is given. pi runs
   offline and knows only its built-in catalog: run `pi --list-models <id>` in the task
   image with the harness's environment, and a model pi 1.8.0 does not list for
   `amazon-bedrock` needs a definition in `EXTRA_MODELS` (`agent/pi_harness.py`), which
   `write_config` writes as the provider's `models` list, in the shape of pytorch's
   `.github/actions/pi-agent/models.json`. A `models` entry adds to pi's built-in models,
   so the rest stay known. pi 1.8.0's catalog lists every model the manifests here use,
   `global.openai.gpt-6.1-sol` and `gpt-6-luna`; `EXTRA_MODELS` adds `gpt-6.3-astra` (`us.`
   and `global.`), which pi lists only for its `openai` providers, from 1.10.0. Check a
   pi release's `amazon-bedrock` catalog, not its changelog, before dropping an entry: the
   model must be in `dist/providers/data/amazon-bedrock.json` of `@earendil-works/pi-ai`.
   Without a definition the pi harness stops the task with `pi does not know the model`
   rather than let pi run another one.
4. **Subscribe once, if Bedrock asks.** Some third-party models need a one-time AWS
   Marketplace subscription in the account before the first invoke; the first call fails
   with an access error naming it until then.
5. **Set it and check it.** Put the ID in the manifest's `model.id` (or the cluster's
   `agent_sandbox.default_model_id`), and run one task under it on staging, as the
   integration test does.

## The task-pod contract, and adding a volume

`scripts/sandbox-template.yaml.tpl` is every task pod (one rendered copy per size), and
`kubernetes/base/admissionpolicy.yaml` restates the same contract in CEL so the API
server rejects a pod that does not match it — plus a policy bounding what the dispatcher
may put in a claim. The copies are deliberately redundant;
`dispatcher/test_admissionpolicy.py` is what keeps them from drifting apart.

**Task pods declare no volumes at all.** That is a rule, not an accident of the current
manifest: a volume is how a Secret, a `hostPath` or a projected service-account token
would get into the untrusted side. An allowlist of safe volume shapes is expressible in
CEL, but it is a rule you can get subtly wrong; "none" is one you cannot. So a change
that needs one — the planned
`GITHUB_TOKEN` init container needs a shared `emptyDir` — is not a one-line edit to
the template. It has to amend the volumes rule and the init-container rule in the
policy, re-pin their expression digests, and say in review which volume types are now
reachable from inside gVisor and why that is acceptable.

## Integration test

Runs as part of the standard canary flow, gated by the `AGENT_SANDBOX` tag
(requires the `agent-sandbox` module). After deploying to staging:
```
just integration-test meta-staging-aws-ue1
```
Four jobs run side by side on normal runners, no `needs:` (a gate job would cost staging a
second cold start). Runners hold only an OIDC token for the dispatcher; task pods hold no
credential. **`test-agent-sandbox`** `curl`s the sandbox Service, asserting it is
reachable from `arc-runners` (BuildKit parity) and that a call with no OIDC token is
refused. Four tasks at once under `osdc-integration-test` must each get their own pod and
overlap (`/healthz` `in_flight`, other jobs' tasks included). A task clones a public repo
(anonymously; public clones skip git-proxy) and reaches Bedrock through the signing proxy,
by `curl` and through this module's GitHub Action (`action/`); another checks out a pull
request head. **`test-agent-sandbox-claude`** (`osdc-integration-test-claude-code`,
`harness: claude-code`): Claude Code reads the checkout and returns `execution_file` and a
`--json-schema` structured output. Another task has it spawn two sub-agents with the
`Agent` tool, as pytorch's PR review does; the check requires both to have run and read
the checkout, and no `Bash` call, and warns if they were not launched together. A last one
must return the token in an input file. **`test-agent-sandbox-pi`**: a request under
`osdc-integration-test-pi` (`harness: pi`, bash excluded) with `--approve` must get a 403
naming the flag, before any pod starts. A task has pi search and read the checkout and
return its answer through `--result-schema`. The check requires a name in
`structured_output`, and in `execution_file`: the tools pi was offered (the allowlist and
`submit_result`, no `bash`), real token usage and cost, a `find` and a `grep` that found
something (fd and ripgrep work), and a successful `read` under `repo/`. A task file past
the 64 KiB body limit, with a token on its last line, goes to `/run` as `task_file` (by
curl, since the canary uses the action at `main`) to Claude Code (on stdin) and to pi (as
an attached file); each must return that token. **`test-agent-sandbox-mcp`**: tasks under
`osdc-integration-test-mcp-github` and `osdc-integration-test-mcp-github-pi`
(`mcp_services.github` for `pytorch/pytorch`, toolset `issues`) have Claude Code and pi
each read issue 1 through the MCP gateway; each needs a successful
`mcp__github__issue_read` in `execution_file` and the issue's title in the report. A task
under `osdc-integration-test-mcp-clickhouse` (`mcp_services.clickhouse`, granted every
database but `infra_metrics`) has Claude Code run seven queries through
`mcp__clickhouse__run_query`; from `execution_file`, the check requires issue 1's title
from `default.issues`; `SHOW GRANTS FINAL` to match `clickhouse/grants.sql` and
`SHOW GRANTS` the set roles of `clickhouse/roles.sql`, with no grant of the user's own;
the call to have run with the role for its four databases (`currentRoles()`) and to see
exactly their tables, all `Shared*MergeTree`; a read of `infra_metrics` to be refused; and
the user's settings to match `clickhouse/user.sql`'s profile, none changeable. A task
under `osdc-integration-test-mcp-grafana` (every Grafana group, `access: read`) has Claude
Code query each group's server; from `execution_file`, the check requires each group to
list only its own datasources in `grafana/groups.yaml`, metrics to return `count(up)`,
OSDC logs to return this cluster's kubelet journal and nothing for `fleet="ai-sandbox"`,
`namespace="ai-sandbox"` or journal without a `fleet`. Each cluster needs the
`mcp-gateway-github-app`, `clickhouse-mcp-server` and `grafana-<group>-token` Secrets.

## Limitations (accepted for now, prod included — read before trusting it)

- **Egress is NOT hard-enforced.** Under IPv6-only AWS VPC-CNI, `NetworkPolicy`
  doesn't cover IPv4 egress (the same gap that made node-level iptables filtering
  unreliable), so the proxies are the *credential* boundary, not a network one: a
  compromised agent still has no token to steal, but can still reach the internet.
  A boundary that would hold — a dedicated sandbox subnet with no NAT/IGW route +
  Security-Groups-for-Pods — does not exist yet.
- **The gVisor AMI must be built per cluster** before the fleet can launch a node
  (`just build-agent-sandbox-ami <cluster>`), and it pins the AL2023 base — unlike
  the stock fleets it does not pick up CVE fixes from an `AL2023_AMI_VERSION` bump.
- **A cold fleet is slow to answer.** Task pods are created per request, so when no
  fleet node has a free slot the caller waits on Karpenter (1–2 minutes) before the
  clone even starts. The warm pool is at 0, so nothing keeps a pod or node warm.
- **A dispatcher restart loses in-flight tasks.** Results live in the dispatcher's
  memory, and a dropped `sandboxd` call kills its task, so a rollout or crash fails every
  task in flight; the caller has to retry.
- **Output is trusted as-is.** Nothing validates or gates what a task returns before a
  caller acts on it.
- **A slot can leak for the life of the pod.** `run_and_record()` releases the slot
  `start_task()` reserved only by reaching `_finish()`, and nothing holds that if the
  runner raises. `_run_to_completion()` catches `(ApiError, OSError)`, but
  `kube._k8s_api()` and `kube._read_token()` raise bare `RuntimeError` from outside
  `api_request()`'s try block, so those escape — including from the `finally:
  kube.delete_claim(...)`, which is why a leaked slot does not imply the claim was never
  created. The entry then stays `"running"` forever: `_prune_locked()` only drops
  `"done"` ones and `_running_locked()` keeps counting it against
  `MAX_CONCURRENT_TASKS`. Symptoms are spread out — a waiting `/run` gets no response
  at all and the handler logs a traceback, `/status` answers `"running"` forever,
  `/healthz` shows `in_flight` that never drains, and enough leaks turn every later
  call into a `429`. Reachability is low (an unset `KUBERNETES_SERVICE_HOST`, or the
  projected token file missing at the moment it is read), but the loss is permanent.
  **The fix is not simply a `try/finally` around `_finish()`** — `result` is unbound on
  that path, so it needs a decision about what a crashed task records (a synthetic
  error result, or dropping the reservation) and whether the exception still
  propagates. `run_in_background()` needs its own cleanup rather than the same one: a
  `Thread.start()` that fails leaves the slot reserved with no thread to release it.
- **Callers are authenticated, but unbounded.** Every call carries a verified OIDC token
  (see *Enforcement*).
  Quotas are a separate gap that authentication does not close: a caller looping `/run`
  holds slots for up to the task deadline (the manifest's, at most 2100 s) and keeps every other consumer on
  `429` — a refusal rather than a hang, but still a denial of service. There is no
  per-caller rate or budget limit; the Grant bounds *what* a call may do, never how many.
- **A pull request head is untrusted content, and it reaches the prompt.** The
  top-level listing, the diff and every file the agent's tools read come out of the
  checked-out tree, so with `pr` set, content authored by whoever opened the pull
  request — a fork contributor, not a caller — is in front of the model verbatim.
  Nothing filters it; fencing it would not help, because the model reads the whole
  prompt either way. What bounds it is that the tools only read the checked-out commit
  and the agent holds no credentials, so the worst outcome is a misleading report
  returned to the caller — or, where the manifest lists effects, a misleading comment or
  neutral check on the pull request under review, which is all screening lets through.
- **git-proxy authorizes on repository, not on caller.** `repo_allowed` matches the URL
  path, and `git-proxy-ingress` admits every pod labelled `app: sandbox-task` — which is
  every task pod, whatever `Grant.clone_repo` its caller was issued. So a task dispatched
  by one allowed caller can reach any repo on the proxy's allowlist, not just its own.
  Not reachable with the built-in agent: the task image clones `SANDBOX_REPO` and nothing
  else, and that model has no tool that runs commands. It IS reachable under
  `harness: claude-code` once Claude Code may run shell commands: with `Bash` allowed,
  and possibly through the read-only commands it auto-approves. Until it is closed, a
  `claude-code` manifest should pass `--disallowedTools Bash` (as pytorch's review does)
  or `--tools` without Bash. Closing it means a
  per-claim marker the dispatcher sets and the task cannot forge, or having the dispatcher
  fetch the pack and hand it over — the same shape as the `GITHUB_TOKEN` init-container
  note above.
- **The clone reaches the internet directly.** `sandbox-task-egress` allows TCP 443
  to any address because `NetworkPolicy` selects on CIDR and GitHub's ranges move.
  Closing it means git behind a proxy the way Bedrock is, landing together with the
  no-NAT subnet — the proxy now exists, the subnet does not, and the subnet alone
  still breaks cloning.
- **Repo context is shallow** — the prompt carries the file count and the
  top-level listing, enough to keep answers grounded, but no file contents. Real
  tasks need reading files (and a tool loop to choose which); today the Bedrock
  call proves the credential path, not agent capability.

## MCP services

Secret-backed data sources (GitHub, ClickHouse and Grafana now; CloudWatch next) are
exposed as **vetted MCP servers** behind one gateway, the only way a task reaches them,
that holds their credentials (or, for a server that keeps its own, the token it requires
of callers) while the servers expose only read-only tools — the same principle as the
proxies, at a finer grain than a whole-host allowlist. To add one, follow
[docs/adding-an-mcp-service.md](docs/adding-an-mcp-service.md).

The gateway for them is `mcp-gateway/` (Deployment `mcp-gateway`), in front of GitHub's
official MCP server (`github-mcp-server.yaml`: v2.3.0 pinned by digest, `--read-only`, and
`--toolsets issues,pull_requests,repos`, the ceiling grants must fit in) and ClickHouse's
(`clickhouse-mcp-server.yaml`: 0.10.0 pinned by digest, writes off). A task reaches a
service at `/<service>/mcp` on it, with the grant the dispatcher signed for it (its task id,
pod IP, granted services and expiry) as `Authorization: Bearer`. It serves a request only if
that grant's signature checks, the request comes from the grant's pod IP, the grant has not
expired and it grants the service (403 otherwise, before the body is read). It replaces
every header the task sent but the protocol's own with the service's credential and, for
GitHub, the grant's toolsets and tool exclusions, for ClickHouse, its tables, and forwards the call. `GET /<service>/check` tells a task, before its
harness runs, whether the service's credential can be had for its grant. Each call is
logged with its task (a ClickHouse or Grafana query with its text, cut to 4096 characters), and a task
stops at 300 calls. A request carries one JSON-RPC
message (400 otherwise), so a batch cannot pass many calls as one.

For `github`, the credential is a GitHub App's installation token (Secret
`mcp-gateway-github-app`: `app-id` and `private-key`, mounted only by the gateway). The
App has read access to metadata, contents, issues and pull requests, and nothing else.
Each grant gets a token limited to its repositories and to what its toolsets need at its
`access` (metadata, plus `issues` → issues, `pull_requests` → pull requests, `repos` →
contents, all read), shared by tasks granted the same, minted at the task's check (a
repository the App is not installed on fails the check with GitHub's reason) and replaced
before it expires, so GitHub itself refuses writes, and reads of private repositories
outside the grant. The gateway holds each call to the grant's repositories, public ones
included (`_outside_repos` in gateway.py), and answers one past them with a JSON-RPC error.

For `clickhouse`, the server queries HUD's ClickHouse as `agent_sandbox_mcp`, a user made by
hand from [clickhouse/](clickhouse/README.md): `SELECT` on 50 reviewed tables, read-only,
resource limits a query cannot change, and an hourly quota. Its host and password are in
Secret `clickhouse-mcp-server`, read only by the server; the gateway
sends the server's caller token (Secret `clickhouse-mcp-token`, minted by deploy.sh and
read only by the two of them). A grant names the databases its task may read
(`tables: [default.*, ci.*]`); the gateway sends them as `X-ClickHouse-Tables`, and the
server runs each call with the user's ClickHouse role for exactly those databases
(`clickhouse/roles.sql`), so ClickHouse refuses every other table, whatever SQL `run_query`
is given. Its
tools are `mcp__clickhouse__run_query`, `mcp__clickhouse__list_databases` and
`mcp__clickhouse__list_tables`.

For Grafana, each datasource group of [grafana/groups.yaml](grafana/README.md) (metrics and
OSDC logs) has its own server, `grafana-<group>-mcp-server`
(`grafana-mcp-servers.yaml`: Grafana's mcp-grafana 2.10.0 pinned by digest, write tools
off, the group's tool categories only, both query guardrails enforced). Each queries
pytorchci.grafana.net as its group's service account, which Grafana lets query only that
group's datasources (Secret `grafana-<group>-token`, minted by an admin and read only by
the server), and takes calls only with its caller token (Secret
`grafana-<group>-mcp-token`, minted by deploy.sh, which the gateway sends). A manifest grants
a group by its service, `grafana_metrics` or `grafana_osdc_logs`, with `access` only; its
tools appear as `mcp__grafana_<group>__<tool>`. There is no Grafana ClickHouse group: the
`clickhouse` service already reads the same tables, with per-task database grants; one can be
added later if a task needs Grafana's own SQL.

The gateway and both servers run two replicas behind a disruption budget. Neither server keeps
an MCP session between calls (GitHub's by design, ClickHouse's with
`FASTMCP_STATELESS_HTTP=true`), so either replica serves any call, also after a restart.
One exception: ClickHouse's `list_tables` page tokens live in the pod that issued them, so
ClientIP affinity keeps a gateway pod on one server pod, and a listing that loses its pod
restarts at page one.
Gateway pods share nothing: each
verifies grants with the `mcp-grant-key` Secret, so any pod serves any task as soon as it
is up, and ClientIP affinity on `mcp-gateway` keeps a task's calls on one pod, so its
300-call cap, counted per pod, holds. Each pod caps its connections (256, 32 per address)
and gives a request 60 s to arrive in full. NetworkPolicy lets task pods reach only the
gateway's MCP port, and the gateway alone the servers. The gateway's Secrets: `mcp-grant-key`
(the grant-signing key, minted by deploy.sh like `postrun-token` and mounted only by the
dispatcher and the gateway; the gateway also accepts a `previous-key` in it, so the key can
rotate without failing running tasks, in the three steps deploy.sh describes) and
`mcp-gateway-github-app` (created by hand per
cluster; deploy.sh prints the command when it is missing, and the gateway still starts
without it), and `clickhouse-mcp-token` and each `grafana-<group>-mcp-token` (minted by
deploy.sh).

For a task whose grant has `mcp_services`, the dispatcher signs its grant once the sandbox
is ready: its task id, pod IP, services (each with the fields its service defines: GitHub's
repos, toolsets, access and tool exclusions, ClickHouse's access and tables, a Grafana
group's access) and an
expiry of the task deadline plus the claim grace (`dispatcher/mcp_grant.py`). The task gets
it as `SANDBOX_MCP_TOKEN`, beside the service names in `SANDBOX_MCP_SERVICES`. The grant is
no service credential: it opens nothing but the gateway, only from the task's own pod IP,
until it expires. Before the harness runs, the task checks each granted service with the
gateway (`GET /<service>/check`); a refusal, or a gateway it cannot reach, stops the task
with `errors.mcp` and the reason, before any model runs. claude-code and pi send the grant
from their MCP config (see Agent harnesses).
