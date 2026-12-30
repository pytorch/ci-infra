# git-object-cache

Per-cluster, read-only cache of public Git repositories. Job pods ask it for a commit and, when it has it, fetch the commit, its history, trees, blobs and submodules from the cluster instead of from GitHub. Once a cluster has seen a commit, GitHub throttling or a GitHub outage no longer fails its checkout.

It is an explicit service, not a redirect: a client has to look a commit up and point git at the cache. A client that gets anything but a `hit`, or any error later, fetches from GitHub as if the cache did not exist. It shares nothing with `actions-cache`, which serves action archives to the runner before a job starts.

No cluster enables this module by itself: add it to the cluster's `modules:` (see [Enabling a cluster](#enabling-a-cluster)).

## Contents

- [The client contract](#the-client-contract)
- [How it works](#how-it-works)
- [What it does when something fails](#what-it-does-when-something-fails)
- [Configuration](#configuration)
- [Enabling a cluster](#enabling-a-cluster)
- [Operations](#operations)
- [Metrics](#metrics)
- [Capacity](#capacity)
- [Tests](#tests)

## The client contract

`fixtures/v1/` is the contract: `schema_v1.json` and one example of every answer. The schema is closed, so a new field is a schema change that clients must know first.

**Configuration.** ConfigMap `arc-runners/osdc-git-cache-v1`, mounted read-only and optional at `/etc/osdc-git-cache/v1/`: `config.json` (replica origins in order, roots with their names and aliases, `maxStaleMainSeconds`) and `ca.pem` (the service's CA certificates, the only trust anchor for these origins). An absent or empty mount, or a `version` other than 1, means there is no cache.

**Lookup.** `GET /v1/lookup/<repo-id>/<commit>?profile=<profile>` on a replica, always HTTP 200:

| Profile | A `hit` also promises |
|---|---|
| `pin` | nothing more: the commit and all it reaches |
| `pin-main` | `main`: a published `refs/heads/main`, with `observedAt` and `refresh` (`fresh`, or `transient`/`backoff` while GitHub cannot be asked) |
| `pin-main-tags` | a fresh `main` and every upstream tag (`tagsComplete`) |

| Status | Meaning for the client |
|---|---|
| `hit` | use `generation` |
| `pending` | being fetched: ask again after about `retryAfterMs`, within one 15 s budget for the whole checkout |
| `busy`, `miss` | go to GitHub (or try the next replica within the budget) |

`dependencies` lists the submodule repositories known for a root, on a miss too. They are hints: look each submodule commit up by itself.

**Git.** `<origin>/v1/git/<repo-id>.git` is a smart HTTP remote for protocol v2: full, shallow and partial clones, lazy fetches, any commit by its id. Every request must carry the header `X-OSDC-Git-Generation: <generation>`, set for that URL only. A generation is an immutable snapshot: its refs and objects never change, and it lives for at least half an hour after a lookup, so a long checkout looks the commit up again when it gets HTTP 410.

**Stale main.** While GitHub cannot be asked, `pin-main` keeps answering with the last main it saw, up to `maxStaleMainSeconds` (12 hours by default, 0 forbids it), and `refresh` says so. That is only for ordinary jobs that need `origin/main` for a merge base. A main known to be outdated or deleted, on either replica, is a `miss`, and so is one that is merely late to be confirmed while GitHub answers. A root without a branch named `main` serves `pin` only.

## How it works

Each replica is one process with a volume of its own; they share only a small record. Clients choose the replica, so losing one leaves the other serving.

- **Fill.** An unknown commit of a known repository is fetched from GitHub anonymously, by its exact id, into a quarantine; checked (object hashes, `fsck` rules, everything it reaches is there); then published as a new generation. One fetch per commit and replica, however many clients wait. It goes on when they stop waiting. The first replica asked tells the other one.
- **Refresh.** Every 30 s each root's default branch, `main`, `release/*` and `v*` tags are listed, and fetched when they moved. Slow fetches of other commits cannot hold a refresh up: it has a thread of its own. All other tags are listed only while clients ask for `pin-main-tags`.
- **Dependencies.** Submodules are discovered from the `.gitmodules` and gitlinks of each root's default branch, recursively, as data: nothing is checked out. At least every 15 minutes GitHub is asked about each one again, so that one that is no longer public is noticed even when nobody needs a new commit of it. Only `https://github.com/<owner>/<repo>` counts. A pull request can bring new commits of known repositories, never a new repository.
- **Generations.** A generation is a bare repository that hardlinks the packs committed when it was made. Repacking, eviction and later fetches cannot change it. The jobs of one commit get the same one.
- **Pack reuse.** git asks a hook before it packs. Requests for the same objects of the same generation share one build, kept on disk and checked against its SHA-256 before every use. Shallow fetches and fetches that name objects the client has are packed by git as usual.
- **Visibility.** ConfigMap `git-object-cache-visibility` records which repositories are public, each with an epoch, and the newest `main` any replica saw. It is read before every lookup, Git request and pack. Once a replica sees that GitHub stopped serving a repository anonymously (401, 404, 410 or 451 that is not a rate limit), both replicas withdraw it within about a second, running transfers included, and delete its data. A withdrawal that cannot be recorded is retried every second, and that replica stops serving the repository meanwhile. The other one cannot be told: it stops when the write succeeds, or when GitHub refuses it too, which it asks every 30 s about a root and at least every 15 minutes about a submodule. So if the record can be read but not written, and GitHub does not answer the other replica either, that one keeps serving the withdrawn repository until one of the two ends. Data of an older epoch never comes back.

Release jobs must not read from a cache that ordinary jobs fill. The NetworkPolicies are what keeps them out, so `deploy.sh` refuses to run the cache where they are not enforced. A new pod accepts all traffic for the short time until its policy is programmed.

## What it does when something fails

| Failure | Effect |
|---|---|
| GitHub down, slow or throttling | Published commits keep being served. New ones `miss`. `Retry-After` is honoured in full, across restarts |
| One replica down | Clients use the next one in `config.json` |
| Both down, or no visibility record readable for more than 2 s (twice `visibility_poll_interval_s`) | Replicas turn unready, lookups fail or `miss`, running transfers end, clients use GitHub |
| Volume nearly full | Cached packs go first, then expired generations, then the oldest commits. New fills are refused while no space is left. One that ran out of space midway has more made for its next try |
| Damaged cached pack | Found before it is sent, and rebuilt |
| Damaged or missing data after a restart | That repository is dropped and fetched again |
| GitHub answers 404 by mistake | The repository is withdrawn, tried again after 5 minutes and warmed again |

## Configuration

`git_object_cache` in `clusters.yaml`, under `defaults` or a cluster:

| Key | Default | |
|---|---|---|
| `roots` | [`roots.yaml`](roots.yaml) | replaces the whole list |
| `replicas` | 2 | 1 to 5 |
| `pvc_size` | `50Gi` | per replica, at the first deploy only ([resizing](#resizing-the-volumes)) |
| `max_stale_main_seconds` | 43200 | 0 to 43200 |
| `limits` | see `Limits` in `scripts/python/goc_config.py` | any of its fields |

A configuration change restarts the replicas one at a time. Repositories are kept by name: giving a `repo_id` to another repository drops the data of the old one.

## Enabling a cluster

1. Add `git-object-cache` to the cluster's `modules:`, after `arc`, and deploy. It needs NetworkPolicy enforcement and two base nodes with room for its requests.
2. The first refresh of a root fetches its whole history. Until then lookups answer `pending`, and clients use GitHub.
3. Job pods that may use the cache carry both labels `osdc.io/git-object-cache: client` and `osdc.io/workflow-class: standard`, and mount the ConfigMap (`optional: true`). Release job pods carry `osdc.io/workflow-class: release` and neither the client label nor the mount: their runner class is only a node affinity, which a NetworkPolicy cannot see.
4. `just smoke <cluster>` checks the deployed module.

## Operations

### Turning it off

Take the client label and the mount away from the job pods, or, at once: `kubectl scale statefulset/git-object-cache -n git-object-cache --replicas=0`. Clients then use GitHub. To keep it off, take the module out of the cluster's `modules:`, or the next deploy starts it again. Do this too before turning NetworkPolicy enforcement off. To bring it back, put the module back and run `just deploy-module <cluster> git-object-cache`: the volumes still hold their data.

`just remove-module <cluster> git-object-cache` deletes everything, volumes included.

### Recovery

- **A replica's data is suspect**: scale to 0, delete its claim (`data-git-object-cache-<n>`), scale back. It fetches everything again.
- **The visibility record is lost**: deploy again to create an empty one. Every replica then discards its data and fetches it again, since nothing tells what had been withdrawn.
- **The visibility record went back in time** (an etcd restore): replicas refuse it, for it may have forgotten a withdrawal. Delete ConfigMap `git-object-cache-visibility` and deploy again: every replica discards its data and fetches it again.
- **A repository was withdrawn by mistake**: nothing to do. It is tried again after 5 minutes; a submodule that no job asks for by then comes back within about 20.

### Certificates

CronJob `git-object-cache-cert-rotator` runs every 6 hours. It renews the servers' certificate after 15 of its 30 days, and the CA after 90 of its 180: a new CA is published to clients for 24 hours before it signs anything, and the old one stays trusted for 24 hours after. Servers reload a new certificate without a restart.

- Job log says the CA Secret **is damaged**: restore Secret `git-object-cache-ca`.
- It **has expired** (about 90 days without a successful run), or it is lost: delete the Secret and deploy again. Clients fail to verify the servers, and use GitHub, until their mounted `ca.pem` is updated.
- One of the three objects it writes was deleted: deploy again. The job may only update them.

### Resizing the volumes

A StatefulSet cannot change the size of its claims, so `deploy.sh` stops when `pvc_size` differs from the live one. To grow:

1. `kubectl patch pvc data-git-object-cache-<n> -n git-object-cache -p '{"spec":{"resources":{"requests":{"storage":"<size>"}}}}'` for each replica, and wait until each claim shows the new capacity (gp3 grows online).
2. `kubectl delete statefulset git-object-cache -n git-object-cache --cascade=orphan`. The pods keep running.
3. Set `pvc_size` and deploy: the new StatefulSet adopts them.

To shrink, scale to 0, delete the StatefulSet and the claims, set `pvc_size` and deploy. The data is fetched again.

## Metrics

Service `git-object-cache-metrics`, port 9090, `/metrics`; all names start with `git_object_cache_`. `repo` is a root's id, or `dependency` for all others together. No scrape or alert is configured by this module.

| Question | Metrics |
|---|---|
| Is it useful? | `lookups_total` by `status`, `git_response_bytes_total`, against `upstream_bytes_total` |
| Are fills fast enough for the 15 s budget? | `fill_seconds`, `fills_total` by `outcome`, `fills_queued`, `fills_running` |
| Is GitHub throttling or failing? | `upstream_requests_total` by `outcome`, `cooldown_seconds`, `main_age_seconds`, `main_refresh_state` |
| Do packs get reused? | `pack_requests_total` by `phase` (`history`, `tree`, `blob`) and `outcome`, `pack_build_seconds`, `pack_evictions_total` |
| Is it short of anything? | `active_readers`, `disk_free_bytes`, `disk_bytes` by `area`, `git_requests_total{outcome="busy"}`, `gc_runs_total` |
| Are withdrawals and the record healthy? | `withdrawals_total`, `visibility_checks_total{outcome="unverifiable"}`, `visibility_read_seconds` |
| Is the certificate renewed? | `tls_expiry_timestamp`, `tls_reloads_total` |

## Capacity

Measured offline with `goc_bench.py`: each replica on 8 CPUs of an AMD EPYC Genoa server with Debian 12's git, PyTorch's real history, and 42 made-up submodules of the real ones' sizes. Job waits are for the git transfers alone. The load is the peak of a production cluster: 110 job starts in a minute, up to 59 of them on one commit. That one start in four takes submodules is an assumption. Each row starts with no cached pack, and with none of the load's commits fetched yet.

| Load | Wait without submodules, p50 / p95 | Wait with submodules, p50 / p95 | Cold fetch, p95 | CPUs used by the busiest replica, mean / peak | Errors |
|---|---|---|---|---|---|
| 110 starts/min on two replicas | 6.8 / 9.2 s | 12 / 20 s | 2.2 s | 4.3 / 7.2 | 0 |
| 59 starts of one commit on one replica | 0.6 / 6.7 s | 8.9 / 20 s | 1.9 s | 1.6 / 3.1 | 0 |
| One replica left, all 110 starts/min | 7.1 / 25 s | 23 / 32 s | 17 s | 5.7 / 7.9 | 0 |
| The same, every start with submodules | | 109 / 136 s | 94 s | 5.8 / 7.7 | 0 |
| One replica left, 20 starts/min at depth 1, with submodules | | 6.5 / 7.6 s | 2.6 s | 1.5 / 3.3 | 0 |

With one replica left, 7 of the 52 cold fetches took longer than the clients' 15 s, and 32 when every start took submodules: those jobs would have gone to GitHub.

- **CPU** is the limit. A commit seen for the first time costs about 5 CPU seconds to pack, a repeated one about 2 with its submodules. Shallow fetches are never cached.
- **Memory**: up to 2 GiB, and page cache on top.
- **Disk**: 1.7 GB for PyTorch's `main`; release branches, tags and the real submodules come on top. Cached packs grew by 4 GB in the busiest minute and are evicted at 35% of the volume. The throughput of a gp3 volume was not measured.
- **Kubernetes API**: up to 146 reads a second, 1 MB/s.
- **Share of a node** (computed): 9% of an m7i.12xlarge, with peaks of 15%; 27% of a 16-vCPU base node, with peaks of 45%. What else runs on those nodes was not measured.
- **Traffic between zones** (computed, at $0.02/GB): about $3 per 1,000 job starts with 3 zones, $3.65 with 5, for 228 GB. From GitHub the same bytes would come through the NAT gateway.
- `max_concurrent_pack_builds` is best left at 4: with 16, waits got longer, and in the fourth row waiting clients used up the Git requests allowed at once and others got HTTP 503.

Whether a checkout gets faster than from GitHub was not measured.

## Tests

`just test` runs everything offline: units with real git, and `test_goc_e2e_git.py`, which runs two replicas, a stand-in for GitHub and real git clients over HTTPS. `scripts/python/goc_bench.py` is the benchmark behind [Capacity](#capacity). `tests/smoke/` needs a cluster (`just smoke <cluster>`).
