"""Storage of the actions-cache fetcher: repo config, the bare shallow mirror, archive builds and the S3 bucket."""

from __future__ import annotations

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

if TYPE_CHECKING:
    import datetime

log = logging.getLogger("fetcher")

SHA_RE = re.compile(r"[0-9a-f]{40}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
OWNER_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,100}")
BRANCH_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*(?:/[A-Za-z0-9_][A-Za-z0-9._-]*)*")

LS_REMOTE_TIMEOUT_S = 30
FETCH_TIMEOUT_S = 900
ARCHIVE_TIMEOUT_S = 600
GC_TIMEOUT_S = 900
LOCAL_TIMEOUT_S = 60
COMPRESS_CMD = ("pigz", "-1", "-n")
CHUNK = 1 << 20
PRESIGN_EXPIRY_S = 600
MISSING_CODES = {"404", "NoSuchKey", "NotFound"}


class GitError(RuntimeError):
    """A git or compressor command failed, timed out, or returned something unexpected."""


@dataclass(frozen=True)
class Repo:
    owner: str
    name: str
    branch: str

    @property
    def full(self) -> str:
        return f"{self.owner}/{self.name}"

    @property
    def key(self) -> str:
        return f"{self.owner}_{self.name}"

    @property
    def url(self) -> str:
        return f"https://github.com/{self.owner}/{self.name}.git"

    @property
    def ref(self) -> str:
        return f"refs/heads/{self.branch}"

    def top_dir(self, sha: str) -> str:
        return f"{self.owner}-{self.name}-{sha}"


def parse_repos(value: str) -> list[Repo]:
    """`owner/repo:branch,...` into Repos. Raises ValueError on anything malformed or repeated."""
    repos: list[Repo] = []
    for entry in value.split(","):
        entry = entry.strip()
        full, sep, branch = entry.partition(":")
        owner, slash, name = full.partition("/")
        if (
            not sep
            or not slash
            or not OWNER_RE.fullmatch(owner)
            or not NAME_RE.fullmatch(name)
            or name in {".", ".."}
            or name.endswith(".git")
            or len(branch) > 200
            or not BRANCH_RE.fullmatch(branch)
            or ".." in branch
            or branch.endswith((".", ".lock"))
        ):
            raise ValueError(f"bad repo entry {entry!r}: want owner/repo:branch")
        repo = Repo(owner, name, branch)
        if any(r.key.lower() == repo.key.lower() for r in repos):
            raise ValueError(f"repo {repo.full} is listed twice")
        repos.append(repo)
    return repos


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


def ls_remote(repo: Repo, runner=subprocess.run) -> str:
    out = run_git(["ls-remote", repo.url, repo.ref], LS_REMOTE_TIMEOUT_S, runner)
    for line in out.splitlines():
        sha, _, ref = line.partition("\t")
        if ref == repo.ref:
            return _valid_sha(sha, f"ls-remote {repo.full} {repo.ref}")
    raise GitError(f"ls-remote {repo.full}: {repo.ref} not found")


class Mirror:
    """A bare repo holding the branch tip at depth 1."""

    def __init__(self, repo: Repo, data_dir: Path, runner=subprocess.run, popen=subprocess.Popen):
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
        self._git(["remote", "add", "origin", self.repo.url], LOCAL_TIMEOUT_S)

    def remove(self) -> None:
        if self.path.exists():
            shutil.rmtree(self.path)

    def fetch(self) -> str:
        """Fetch the branch tip and return its SHA."""
        self.ensure()
        refspec = f"+{self.repo.ref}:{self.repo.ref}"
        self._git(["fetch", "--quiet", "--depth", "1", "--no-tags", "--force", "origin", refspec], FETCH_TIMEOUT_S)
        sha = self._git(["rev-parse", "--verify", self.repo.ref], LOCAL_TIMEOUT_S).strip()
        return _valid_sha(sha, f"rev-parse {self.repo.full} {self.repo.ref}")

    def gc(self) -> None:
        if (self.path / "config").is_file():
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
