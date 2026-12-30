"""Storage of the actions-cache fetcher: what each target holds, the mirror, archive builds and the S3 bucket."""

from __future__ import annotations

import datetime
import gzip
import hashlib
import logging
import os
import re
import shutil
import subprocess
import tarfile
import time
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from fetcher_specs import BRANCH, PIN, RELEASE_GLOB, RELEASE_RE, SHA_RE, RepoSpec, branch_id, pin_id

if TYPE_CHECKING:
    from collections.abc import Collection

log = logging.getLogger("fetcher")

SHA256_RE = re.compile(r"[0-9a-f]{64}")
HEADS = "refs/heads/"
PIN_REFS = "refs/actions-cache/pins/"

LS_REMOTE_TIMEOUT_S = 30
FETCH_TIMEOUT_S = 900
PIN_FETCH_TIMEOUT_S = 120
ARCHIVE_TIMEOUT_S = 600
GC_TIMEOUT_S = 900
LOCAL_TIMEOUT_S = 60
COMPRESS_CMD = ("pigz", "-1", "-n")
CHUNK = 1 << 20
PRESIGN_EXPIRY_S = 600
MISSING_CODES = {"404", "NoSuchKey", "NotFound"}
KEEP_NEWEST = 3
# Under half of the bucket's 30-day expiry (terraform/main.tf), which counts from the last write.
RENEW_AFTER_S = 14 * 24 * 3600


class GitError(RuntimeError):
    """A git or compressor command failed, timed out, or returned something unexpected."""


def _utcnow() -> str:
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(eq=False)
class TargetState:
    """One commit to keep in S3: the tip of `branch`, or a pin when that is None. Its worker's lock guards it."""

    repo: RepoSpec
    branch: str | None = None
    sha: str | None = None
    published_sha: str | None = None
    sha256: str | None = None
    size_bytes: int | None = None
    updated_at: str | None = None
    applied_seq: int = 0
    next_retry_at: float = 0.0

    def observe(self, sha: str, seq: int) -> bool:
        """Apply a tip seen by a command that started at `seq`, unless a later-started one is already applied."""
        if seq <= self.applied_seq:
            return False
        self.applied_seq = seq
        if sha == self.sha:
            return False
        self.sha = sha
        self.updated_at = _utcnow()
        log.info("%s: %s is now %s", self.repo.full, self.branch, sha)
        return True

    def record(self, published_sha: str | None, sha256: str | None, size_bytes: int | None) -> None:
        """What S3 holds for this target; all None when nothing."""
        self.published_sha, self.sha256, self.size_bytes = published_sha, sha256, size_bytes
        self.updated_at = _utcnow()

    def snapshot(self) -> dict:
        published = self.published_sha
        return {
            "id": branch_id(self.repo.full, self.branch) if self.branch else pin_id(self.repo.full, self.sha),
            "kind": BRANCH if self.branch else PIN,
            "repo": self.repo.full,
            "repo_key": self.repo.key,
            "branch": self.branch,
            "sha": self.sha,
            "published_sha": published,
            "ready": self.sha is not None and published == self.sha,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "s3_key": archive_key(self.repo, published) if published else None,
            "url": None,
            "updated_at": self.updated_at,
        }


def archive_key(repo: RepoSpec, sha: str) -> str:
    return f"{repo.key}/{sha}.tar.gz"


def _env() -> dict[str, str]:
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0"}


def run_git(args: list[str], timeout: float, runner=subprocess.run) -> str:
    try:
        proc = runner(["git", *args], capture_output=True, text=True, timeout=timeout, env=_env(), check=False)
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git {args[0]} timed out after {timeout:.0f}s") from exc
    if proc.returncode != 0:
        raise GitError(f"git {args[0]} exited {proc.returncode}: {proc.stderr.strip()[-2000:]}")
    return proc.stdout


def _valid_sha(value: str, what: str) -> str:
    if not SHA_RE.fullmatch(value):
        raise GitError(f"{what}: not a 40-hex SHA: {value[:100]!r}")
    return value


def ls_remote(repo: RepoSpec, runner=subprocess.run) -> dict[str, str]:
    """The tip of each configured branch that exists and, with a release glob, of each release branch."""
    refs = [HEADS + branch for branch in repo.branches]
    if repo.release_limit:
        refs.append(HEADS + RELEASE_GLOB)
    tips = {}
    for line in run_git(["ls-remote", repo.url, *refs], LS_REMOTE_TIMEOUT_S, runner).splitlines():
        sha, _, ref = line.partition("\t")
        branch = ref.removeprefix(HEADS)
        # A pattern also matches refs that only end in it, such as refs/x/refs/heads/main.
        if HEADS + branch == ref and (branch in repo.branches or RELEASE_RE.fullmatch(branch)):
            tips[branch] = _valid_sha(sha, f"ls-remote {repo.full} {ref}")
    for branch in repo.branches:
        if branch not in tips:
            log.error("%s: ls-remote found no branch %s", repo.full, branch)
    return tips


class Mirror:
    """A bare repo holding each fetched commit of one repo at depth 1, under a ref of its own."""

    def __init__(self, repo: RepoSpec, data_dir: Path, runner=subprocess.run, popen=subprocess.Popen):
        self.repo = repo
        self.path = data_dir / "mirrors" / f"{repo.key}.git"
        self.tmp_dir = data_dir / "tmp"
        self.runner = runner
        self.popen = popen

    def _git(self, args: list[str], timeout: float) -> str:
        return run_git(["-C", str(self.path), *args], timeout, self.runner)

    def ensure(self) -> None:
        if (self.path / "config").is_file():
            return
        self.remove()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        run_git(["init", "--quiet", "--bare", str(self.path)], LOCAL_TIMEOUT_S, self.runner)
        # `git remote add` would also map every fetched branch to a refs/remotes ref.
        self._git(["config", "remote.origin.url", self.repo.url], LOCAL_TIMEOUT_S)

    def remove(self) -> None:
        if self.path.exists():
            shutil.rmtree(self.path)

    def _fetch(self, source: str, ref: str, timeout: float) -> None:
        args = ["fetch", "--quiet", "--depth", "1", "--no-tags", "--force", "--refmap=", "origin", f"+{source}:{ref}"]
        self._git(args, timeout)

    def fetch_branch(self, branch: str) -> str:
        """Fetch the branch's tip and return its SHA."""
        self.ensure()
        ref = HEADS + branch
        self._fetch(ref, ref, FETCH_TIMEOUT_S)
        sha = self._git(["rev-parse", "--verify", ref], LOCAL_TIMEOUT_S).strip()
        return _valid_sha(sha, f"rev-parse {self.repo.full} {ref}")

    def fetch_pin(self, sha: str) -> str:
        """Fetch the commit `sha`, unless the mirror has it, and return `sha`."""
        self.ensure()
        ref = PIN_REFS + sha
        if not self._keep_pin(sha):
            self._fetch(sha, ref, PIN_FETCH_TIMEOUT_S)
            commit = self._git(["rev-parse", "--verify", f"{ref}^{{commit}}"], LOCAL_TIMEOUT_S).strip()
            if commit != sha:
                raise GitError(f"{self.repo.full}@{sha} is not a commit but points to {commit[:100]!r}")
        return sha

    def _keep_pin(self, sha: str) -> bool:
        """Put the commit under its pin ref. False when the mirror does not have it."""
        found = self._git(["rev-list", "--no-walk", "--ignore-missing", sha], LOCAL_TIMEOUT_S).strip()
        if found != sha:
            return False
        self._git(["update-ref", PIN_REFS + sha, sha], LOCAL_TIMEOUT_S)
        return True

    def gc(self, keep_refs: Collection[str]) -> None:
        """Drop every ref that is not in `keep_refs`, then every object no ref reaches."""
        if not (self.path / "config").is_file():
            return
        # A pin published straight from S3 has no ref yet, though a branch may have brought its commit.
        for ref in keep_refs:
            if ref.startswith(PIN_REFS):
                self._keep_pin(ref.removeprefix(PIN_REFS))
        for ref in self._git(["for-each-ref", "--format=%(refname)"], LOCAL_TIMEOUT_S).splitlines():
            if ref not in keep_refs:
                self._git(["update-ref", "-d", ref], LOCAL_TIMEOUT_S)
        self._git(["gc", "--quiet", "--prune=now"], GC_TIMEOUT_S)

    def build_archive(self, sha: str) -> Path:
        """Write the validated .tar.gz of `sha` to a temp file and return its path. The caller deletes it."""
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.tmp_dir / f"{self.repo.key}-{sha}.tar.gz.tmp"
        top = self.repo.top_dir(sha)
        cmd = ["git", "-C", str(self.path), "archive", "--format=tar", f"--prefix={top}/", sha]
        try:
            with open(tmp, "wb") as out:
                git = self.popen(cmd, stdout=subprocess.PIPE, env=_env())
                try:
                    comp = self.popen(list(COMPRESS_CMD), stdin=git.stdout, stdout=out)
                finally:
                    git.stdout.close()
                deadline = time.monotonic() + ARCHIVE_TIMEOUT_S
                try:
                    comp_rc = comp.wait(timeout=ARCHIVE_TIMEOUT_S)
                    git_rc = git.wait(timeout=max(1.0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired as exc:
                    for proc in (git, comp):
                        proc.kill()
                        proc.wait()
                    raise GitError(f"archive of {self.repo.full}@{sha} timed out") from exc
            if git_rc != 0 or comp_rc != 0:
                raise GitError(f"archive of {self.repo.full}@{sha}: git exited {git_rc}, {COMPRESS_CMD[0]} {comp_rc}")
            validate_archive(tmp, top)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return tmp


def validate_archive(path: Path, top: str) -> None:
    """Raise GitError unless `path` is an intact .tar.gz whose every member is under `top`."""
    try:
        with gzip.open(path, "rb") as f:
            while f.read(CHUNK):
                pass
        members = 0
        with tarfile.open(path, "r:gz") as tar:
            for member in tar:
                parts = PurePosixPath(member.name).parts
                if member.name.startswith("/") or ".." in parts or not parts or parts[0] != top:
                    raise GitError(f"archive member {member.name!r} is outside {top}/")
                members += 1
    except (OSError, EOFError, zlib.error, tarfile.TarError) as exc:
        raise GitError(f"archive {path.name} is corrupt: {type(exc).__name__}: {exc}") from exc
    if not members:
        raise GitError(f"archive {path.name} is empty")


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def make_s3_client(region: str):
    import boto3
    from botocore.config import Config as BotoConfig

    # The explicit regional endpoint and virtual addressing make every presigned URL
    # https://<bucket>.s3.<region>.amazonaws.com/<key>, us-east-1 included, which is the
    # exact host sync.py accepts.
    return boto3.client(
        "s3",
        region_name=region,
        endpoint_url=f"https://s3.{region}.amazonaws.com",
        config=BotoConfig(signature_version="s3v4", s3={"addressing_style": "virtual"}),
    )


def _is_missing(exc: Exception) -> bool:
    response = getattr(exc, "response", None)
    return isinstance(response, dict) and str(response.get("Error", {}).get("Code")) in MISSING_CODES


class Store:
    def __init__(self, client, bucket: str):
        self.client = client
        self.bucket = bucket

    def head(self, key: str) -> tuple[str, int] | None:
        """(archive-sha256, size) of the object, or None when it is missing or lacks valid metadata."""
        try:
            resp = self.client.head_object(Bucket=self.bucket, Key=key)
        except Exception as exc:
            if _is_missing(exc):
                return None
            raise
        digest = resp.get("Metadata", {}).get("archive-sha256", "")
        if not SHA256_RE.fullmatch(digest):
            return None
        return digest, int(resp["ContentLength"])

    def upload(self, path: Path, key: str, digest: str, sha: str) -> None:
        extra = {"ContentType": "application/gzip", "Metadata": {"archive-sha256": digest, "commit-sha": sha}}
        self.client.upload_file(str(path), self.bucket, key, ExtraArgs=extra)

    def renew(self, key: str) -> None:
        """Copy the object onto itself, which restarts its expiry."""
        head = self.client.head_object(Bucket=self.bucket, Key=key)
        self.client.copy_object(
            Bucket=self.bucket,
            Key=key,
            CopySource={"Bucket": self.bucket, "Key": key},
            CopySourceIfMatch=head["ETag"],
            MetadataDirective="REPLACE",
            Metadata=head["Metadata"],
            ContentType=head["ContentType"],
        )

    def presign(self, key: str) -> str:
        params = {"Bucket": self.bucket, "Key": key}
        return self.client.generate_presigned_url("get_object", Params=params, ExpiresIn=PRESIGN_EXPIRY_S)

    def list(self, prefix: str) -> list[tuple[str, datetime.datetime]]:
        paginator = self.client.get_paginator("list_objects_v2")
        return [
            (obj["Key"], obj["LastModified"])
            for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix)
            for obj in page.get("Contents", [])
        ]

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=key)


def prune(store: Store, workers: list, retention_hours: int, now=time.time) -> None:
    """Per repo, renew the published archives before S3 expires them and delete the unused ones.

    Those older than the retention go, but for the repo's newest few and its active ones.
    """
    for worker in workers:
        try:
            objects = sorted(store.list(f"{worker.repo.key}/"), key=lambda obj: obj[1], reverse=True)
        except Exception:
            log.exception("%s: prune failed", worker.repo.full)
            continue
        # Read before active_keys(): until the first ls-remote answer those lack the release branches.
        reconciled = worker.reconciled
        published = worker.published_keys()
        keep = {key for key, _ in objects[:KEEP_NEWEST]} | worker.active_keys() | published
        for key, modified in objects:
            age = now() - modified.timestamp()
            try:
                if key in published and age >= RENEW_AFTER_S:
                    store.renew(key)
                    log.info("renewed s3://%s/%s", store.bucket, key)
                elif reconciled and key not in keep and age > retention_hours * 3600:
                    store.delete(key)
                    log.info("pruned s3://%s/%s", store.bucket, key)
            except Exception:
                log.exception("%s: renewing or pruning %s failed", worker.repo.full, key)
