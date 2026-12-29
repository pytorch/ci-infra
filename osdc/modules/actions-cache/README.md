# actions-cache

A per-cluster cache of the GitHub Actions archives that runner pods download for local
actions of busy repositories. `repos.yaml` lists the commits it holds: `main` and the newest
release branch of `pytorch/pytorch` and `pytorch/test-infra`, and the third-party action
versions that OSDC jobs use most.

## What it solves

Workflows that reference actions in `pytorch/pytorch@main` or `pytorch/test-infra@main`
make every runner download that repo's tarball from `codeload.github.com` in "Set up job".
Right after a merge to main, hundreds of runner pods ask codeload for the same new tarball
at once, and codeload answers HTTP 429: the job fails before its first step. Release branches
reference their own actions the same way, and every job also downloads its third-party actions
from codeload.

The actions/runner (since v2.310.0) can take archives from a local directory instead:
with `ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE=<dir>` set, it looks for
`<dir>/<owner>_<repo>/<resolved sha>.tar.gz`, copies it and extracts it. A missing
file, or a failed copy, falls back to codeload. A file that copies but fails to
extract fails the job, so the runner is only ever shown archives whose full SHA-256 was
checked.

## How it works

1. **Fetcher** (Deployment `actions-cache-fetcher` in namespace `actions-cache`, one
   replica on the base nodes): keeps one shallow bare mirror per configured repo,
   polls its branches every `poll_interval_seconds` with a single `git ls-remote`, and
   for each SHA it does not have yet builds a deterministic archive (`git archive` + `pigz`, one top-level directory
   `<owner>-<repo>-<sha>/` as codeload has), validates it and uploads it to the bucket
   with its SHA-256 as object metadata. It serves the current state at
   `http://actions-cache-fetcher.actions-cache.svc.cluster.local:8080/v1/state`, with a
   presigned GET URL for each archive (signed for 600 s, reused for at most 60 s), and
   prunes archives older than `retention_hours` that no entry needs.
2. **S3**: one private bucket per cluster, `pytorch-actions-cache-<cluster_id>`, in the
   cluster's region (`terraform/`). Objects expire after 30 days as a backstop; the
   fetcher renews the ones still in use after 14, so a pin or a quiet branch never expires.
3. **Init container** `actions-cache-sync` in every ARC runner pod (the
   `BEGIN_ACTIONS_CACHE` block of `modules/arc-runners/templates/runner.yaml.tpl`) runs
   `sync.py` from the ConfigMap `arc-runners/actions-cache-sync-script`. It asks the
   fetcher for the state, makes sure each configured archive is on the node under
   `/mnt/actions-cache` (one download per node, under a lock), verifies its full SHA-256
   and only then links it into the pod's own view directory `/opt/actions-cache-view`.
4. **Runner**: mounts both directories read-only and runs with
   `ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE=/opt/actions-cache-view`. Job pods get nothing.

## Configuration

`actions_cache` in `clusters.yaml` (`defaults`, overridable per cluster); the module is
enabled per cluster by listing `actions-cache` in its `modules:` right after `arc`.

| Key | Default | Meaning |
|-----|---------|---------|
| `repos` | the list in `repos.yaml` | The commits to hold: a YAML list, or one comma-separated string, of the entries below. A cluster's own value replaces the whole default list |
| `poll_interval_seconds` | `30` | How often the fetcher checks each branch. It never asks GitHub more than once every 30 s per repo (`REFRESH_MIN_INTERVAL_S`), because GitHub also rate-limits git requests |
| `retention_hours` | `24` | Age after which the fetcher deletes an archive from the bucket |
| `wait_timeout_seconds` | `110` | How long the init container may take, waiting included, before the pod starts with what it has |

A repo can have any number of entries:

| Entry | Holds | A starting pod |
|-------|-------|----------------|
| `owner/repo:branch` | The branch's current commit | waits for it |
| `owner/repo:release/*` or `owner/repo:release/*:N` | The current commits of the newest `N` (default 1) branches named `release/X.Y` or `release/X.Y.Z` | takes it if it is ready |
| `owner/repo@<40-character SHA>` | That commit; GitHub is asked for it once, never polled | takes it if it is ready |

Only plain branch entries hold a pod up, because their commit changes with every merge and jobs
ask for the new one at once. While one of them is not ready, the pod links the other
entries between polls. The fetcher's readiness, and so `deploy-module`, waits for the same
plain branch entries; `just smoke` and the live tests check every entry.

An archive stays in the bucket and on the nodes for as long as an entry names its commit.

### Keeping the pins current

A workflow that moves to a version not listed here only loses the cache: it downloads that action
from codeload. To refresh the list:

1. Find the jobs that run most on OSDC, in the PyTorch HUD ClickHouse database:

   ```sql
   SELECT
       repository_full_name AS repo,
       workflow_name,
       replaceRegexpOne(name, '[(,].*', '') AS job,
       count() AS jobs,
       any(id) AS example_job_id
   FROM default.workflow_job
   WHERE
       created_at >= now() - INTERVAL 7 DAY
       AND (runner_group_name LIKE 'meta-prod-aws-%' OR runner_group_name LIKE 'lf-prod-aws-%')
   GROUP BY repo, workflow_name, job
   ORDER BY jobs DESC
   LIMIT 50
   ```

2. Read which archives each one downloads, with the commit every reference resolved to:

   ```bash
   gh api --allow-escape-sequences repos/<repo>/actions/jobs/<example_job_id>/logs \
     | grep -a 'Download action repository'
   ```

3. Add up the jobs per commit, and edit `repos.yaml`. Redeploy `actions-cache`, then every
   `arc-runners*` module: a runner pod asks only for the entries it was rendered with.

## Deploy

```bash
just deploy-module <cluster> arc            # creates the arc-runners namespace
just deploy-module <cluster> actions-cache  # bucket, role, fetcher, sync ConfigMap
just deploy-module <cluster> arc-runners    # and every other arc-runners* module
```

`deploy.sh` builds the fetcher image into Harbor (`harbor:30002/osdc/actions-cache-fetcher`)
only when its content tag (`scripts/python/image_tag.py`) is new, pins it by digest, and
waits up to 15 minutes for the fetcher to publish every plain branch entry's first archive.
`just smoke <cluster>` checks the deployed state end to end.

## Security model

- **Only the fetcher writes.** The bucket policy denies object writes and deletes to
  every principal but the fetcher's IRSA role, whatever their IAM policies say, and
  denies any request without TLS. Public access is blocked.
- **Runners hold no AWS identity for the bucket.** They read through the presigned GET
  URLs the fetcher signs: one object, one GET, 600 s. The init container accepts a URL
  only for `https://<bucket>.s3.<region>.amazonaws.com/<owner>_<repo>/<sha>.tar.gz`,
  with the bucket and region taken from its own pod spec, not from the fetcher.
- **Full verification.** Every archive is hashed whole and compared with the SHA-256
  the fetcher published before the runner can see it; a partial or corrupt download is
  never linked.
- **NetworkPolicy.** Only ARC runner pods in `arc-runners` (label
  `actions-ephemeral-runner: "True"`, which ARC's controller sets on every runner pod)
  reach the fetcher, on TCP 8080. Job pods running workflow code do not.

## Failure modes

Every failure falls back to codeload, as without the cache:

- Fetcher down, not ready or unreachable: the init container gives up within
  `wait_timeout_seconds` and the pod starts with an empty view.
- A merge the fetcher has not seen yet (up to 30 s): the init container links the previous
  commit's archive, and a job that resolves `@main` to the new one downloads it from codeload.
- Archive missing, not yet published for a brand-new SHA, or failing verification:
  that commit is left out of the view.
- Init container error of any kind: it logs the error and exits 0; the pod starts.
- ConfigMap missing: the init container's command skips the script.

## Checking a hit

In a runner pod, the runner's `_diag/Worker_*.log` logs a cache hit as:

```
Found action archive '/opt/actions-cache-view/pytorch_pytorch/<sha>.tar.gz' in cache directory '/opt/actions-cache-view'
```

The init container's log (`kubectl logs <runner pod> -c actions-cache-sync -n arc-runners`)
shows what it linked, and the error behind anything it skipped.

## Live tests

`just integration-test <cluster>` checks the cache on every cluster that has the module:

| Report row | What must hold |
|------------|----------------|
| `Actions cache` | In a real job, the runner takes each action whose commit an entry of `actions_cache.repos` holds from the cache, and downloads the others from codeload |
| `Actions cache unreachable` | In a pod on the runner fleet, `sync.py` pointed at a port where nothing listens gives up within 20 s, exits 0 and links nothing |
| `Actions cache cold` | In such a pod, 4 copies of `sync.py` started together on an empty cache download each archive once, and all of them link it |

Clusters that also deploy `arc-runners-cache-test` (staging) run two more, in real GitHub jobs on
test-only runner types:

| Report row | What must hold |
|------------|----------------|
| `Actions cache job down` | On a runner whose init container cannot reach the fetcher, that container ends within 20 s, the runner downloads its action (from `pytorch/test-infra`: codeload can refuse `pytorch/pytorch` with HTTP 429) and the job succeeds |
| `Actions cache job cold` | Four runners placed on one node, on a cache directory only they use, download each archive once between them |

The cold test needs a fresh node. A repeat while the node is still up fails with "the cache was not
cold": wait until Karpenter has removed the idle node.

The canary job references `main` of `pytorch/pytorch`, `pytorch/test-infra` and `pytorch/ci-infra`,
the newest release branch of `pytorch/pytorch` that the fetcher serves, and one pinned
`actions/checkout`. It proves the codeload fallback only while one of them is not cached, so keep
`pytorch/ci-infra` out of `actions_cache.repos`.

The pod checks use emptyDirs, never the node's cache. Their pods carry the label
`osdc.io/integration-test=actions-cache`.

## Measuring

Codeload failures in "Set up job" per 30 minutes per runner group, from the PyTorch HUD
ClickHouse database (`default.workflow_job`). Compare equal windows before and after a
cluster gets the module, or a change to its `repos`.

```sql
SELECT
    toStartOfInterval(started_at, INTERVAL 30 MINUTE) AS bucket,
    runner_group_name,
    uniqExact(id) AS codeload_failures
FROM default.workflow_job
WHERE
    created_at >= now() - INTERVAL 7 DAY
    AND workflow_name != 'Claude CI Advisor'
    AND conclusion = 'failure'
    AND arrayExists(s -> s.name = 'Set up job' AND s.conclusion = 'failure', steps)
    AND (
        torchci_classification.line LIKE '%429 (Too Many Requests)%'
        OR torchci_classification.rule = 'Action archive download failure'
    )
GROUP BY bucket, runner_group_name
ORDER BY bucket, runner_group_name
```

The wait the cache adds to a runner pod's start is the duration of its `actions-cache-sync` init
container: `finishedAt` minus `startedAt` in the pod's `status.initContainerStatuses`, readable
only while the ephemeral pod exists. The `seconds=` in that container's log is the time from its
start to each entry's outcome, so the values overlap: the largest shows which entry held the pod
up, and their sum means nothing.

## Removal

1. Remove `actions-cache` from the cluster's `modules:` in `clusters.yaml`.
2. Redeploy every `arc-runners*` module on that cluster, so no runner pod mounts the
   ConfigMap or carries the init container.
3. `just remove-module <cluster> actions-cache`: deletes the fetcher, the namespace, the
   sync ConfigMap (labelled `osdc.io/module=actions-cache`) and, through `tofu destroy`,
   the role and the bucket (`force_destroy` empties it first).
