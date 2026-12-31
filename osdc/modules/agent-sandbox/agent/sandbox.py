#!/usr/bin/env python3
"""Sandbox task library: check out a repository, then ask Bedrock about it — given a base
commit, about the diff from it.

Imported by task.py, which runs it once per pod. It holds NO credentials — and that
stays true for a PRIVATE repository: public ones it fetches from github.com anonymously,
private ones it fetches through GIT_PROXY, which holds the GitHub credential and adds it
on the way out. Bedrock is the same shape, through the sigv4 proxy signing with its own
IRSA identity. This process never sees a token of either kind.

The HTTP surface lives in the dispatcher (../dispatcher/http_api.py): it turns each
request into one task pod, so nothing here has to serialize or refuse concurrent work.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import math
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import agent_loop
import claude_harness
import harness_common
import pi_harness

REGION = os.environ.get("AWS_REGION", "us-east-1")
SIGV4_PROXY = os.environ.get("SIGV4_PROXY", "sigv4-proxy.ai-sandbox.svc.cluster.local:8080")
# Set to reach PRIVATE repositories: the proxy holds the GitHub credential this process
# deliberately does not. Empty means fetch github.com directly and anonymously, which is
# the pre-proxy behaviour and reaches public repositories only.
GIT_PROXY = os.environ.get("GIT_PROXY", "")
DEFAULT_MODEL = os.environ.get("BEDROCK_DEFAULT_MODEL_ID", "")
CLONE_TIMEOUT_S = 120
BEDROCK_TIMEOUT_S = 120
# One agent-loop turn: the loop's own per-call limit (agent_loop.MAX_CALL_S), used here
# as the socket timeout. Longer than BEDROCK_TIMEOUT_S because a non-streaming response
# arrives only when the turn is done.
MODEL_CALL_TIMEOUT_S = agent_loop.MAX_CALL_S
# The fetch carries the whole tree and the checkout writes it, so both get
# CLONE_TIMEOUT_S; init and ls-files touch almost nothing, and a separate short budget
# keeps a wedged one from spending the fetch's.
GIT_STEP_TIMEOUT_S = 30
# Sleeps between the attempts of a fetch. GitHub's errors come in bursts with good
# fetches in between (refused connections, curl 92, stalls and HTTP 429), and a task
# that fetched once lost its whole run to one of them.
FETCH_RETRY_DELAYS_S = (10, 20, 40, 60)
# No attempt starts later than this after the first. The checkout and base fetches have no
# budget of their own, and a fetch that stalls takes CLONE_TIMEOUT_S, so a fetch gives up
# after 260s at most. That leaves a 900s task room to report the git error before sandboxd
# stops it; 385s did not always.
FETCH_RETRY_WINDOW_S = 140
# The proxy's response is caller-influenced (the prompt is), so bound it.
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_ERROR_BODY_BYTES = 8 * 1024
READ_CHUNK_BYTES = 64 * 1024
# How much of a diff reaches the prompt. Beyond it the model is told the diff was cut.
# run_task cuts it further if the whole first prompt would not fit the context window.
MAX_DIFF_BYTES = 200 * 1024
# Bytes the changed-file list may take in the prompt.
MAX_PROMPT_FILE_BYTES = 32 * 1024

SHA_RE = re.compile(r"[0-9a-f]{40}")
# Where the repository is checked out. The task's working directory is a separate, empty
# one (/workspace/run, set by the dispatcher), so settings the checkout carries for an
# agent harness are not picked up as its own.
REPO_DIR = os.environ.get("SANDBOX_REPO_DIR", "/workspace/repo")
# Where the dispatcher writes the request's input files; a `task_file` names one of them.
INPUTS_DIR = os.environ.get("SANDBOX_INPUTS_DIR", "/workspace/inputs")
# A trusted file's path in the repository, and where it goes under the home directory:
# plain components, none of them `.` or `..`. dispatcher/manifest.py holds manifests to
# the same rule; this is the copy the pod enforces.
TRUSTED_PATH_RE = re.compile(r"(?!\.{1,2}(?:/|$))[A-Za-z0-9._-]+(?:/(?!\.{1,2}(?:/|$))[A-Za-z0-9._-]+)*")
# All trusted files together, in bytes, in files and in time. Skills are small; these
# catch a manifest naming a tree, before any file is read.
MAX_TRUSTED_BYTES = 8 * 1024 * 1024
MAX_TRUSTED_FILES = 512
TRUSTED_TIMEOUT_S = 120
TRUSTED_HISTORY_DEPTH = 128
# Where a manifest's trusted_checkout puts the whole trusted revision, under the home
# directory. dispatcher/harness.py CHECKOUT_DIR holds the same name.
TRUSTED_CHECKOUT_DIR = "trusted"
# Regular files only: a symlink or a submodule in a trusted path is refused, not followed.
_FILE_MODES = {b"100644": 0o644, b"100755": 0o755}
# The result travels on stdout, of which the dispatcher takes 1 MiB. Every
# unbounded field gets a share: each name list 256 KiB of JSON (see bounded_names), each
# error message 8 KiB. The report is bounded by max_tokens.
MAX_RESULT_FILE_BYTES = 256 * 1024
MAX_ERROR_CHARS = 8 * 1024


# What `ref` is allowed to look like. A fetch argument is a REFSPEC, not a ref: git reads
# `<src>:<dst>`, a leading `+` as force, and `*` as a glob, so `refs/heads/*:refs/heads/*`
# fetches every branch and leaves FETCH_HEAD on whichever one sorted first — the wrong
# tree, with a plausible file count and an empty `errors`. `--` stops git parsing the
# value as an OPTION; it does not stop git parsing it as a refspec, which is a separate
# bug and this is its fix.
#
# The permitted shape is the one the callers actually use: a sha, `refs/pull/<n>/head`, or
# a branch/tag name. Slashes and dots are in because tags carry them (`v2.1.0`,
# `release/2.9`); `:`, `*`, `+`, `^`, `?`, `~`, whitespace and everything else are out.
# `..` is excluded separately so a ref cannot spell a range, and a leading `-` so it
# cannot look like an option even where `--` is missing.
#
# The dispatcher applies the same rule at its boundary (dispatcher/http_api.py), so a bad
# ref is a 400 there; test_ref_rules_match_the_task_pod keeps the two copies identical.
# A commit sha must be the full 40 hex characters: an abbreviated one passes this check
# but is fetched as a ref NAME, and fails with "couldn't find remote ref".
REF_ALLOWED = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._/-]*\Z")


def plain_ref(ref: str) -> bool:
    """A sha, `refs/pull/<n>/head`, or a branch or tag name — never a refspec or an option."""
    return bool(REF_ALLOWED.match(ref)) and ".." not in ref and "//" not in ref and not ref.endswith(("/", ".lock"))


def _check_ref(ref: str) -> str:
    """The ref, if it is a ref. Raises ValueError if it is a refspec or an option."""
    if not plain_ref(ref):
        raise ValueError(f"refusing to fetch {ref!r}: not a plain ref name")
    return ref


def _repo_url(repo: str) -> str:
    """Where to fetch `repo` from: through GIT_PROXY when set, else github.com.

    Plain HTTP to the proxy is deliberate and matches the Bedrock path: it is a ClusterIP
    inside the namespace, the NetworkPolicy admits only task pods, and the request carries
    no credential to protect — the proxy adds one on its way out.
    """
    return f"http://{GIT_PROXY}/{repo}.git" if GIT_PROXY else f"https://github.com/{repo}.git"


def _git_env() -> dict:
    # GIT_TERMINAL_PROMPT=0 still matters with a proxy in front: a repo the proxy's
    # allowlist refuses answers 403, and git would otherwise prompt for a username and
    # block until the timeout instead of failing with the reason.
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0"}


def _fetch(repo: str, dest: str, ref: str, deadline: float = math.inf, *, depth: int = 1) -> None:
    """Shallow fetch of `ref` from `repo` into `dest`, retried after FETCH_RETRY_DELAYS_S
    while the next attempt would start within FETCH_RETRY_WINDOW_S.
    Each attempt gets CLONE_TIMEOUT_S, cut to what is left before `deadline`; the last
    attempt's error is raised. Every failure is retried, a missing ref too: telling a
    network error from a permanent one by git's stderr is guesswork."""
    _remote_git(
        dest,
        "fetch",
        "-q",
        "--depth",
        str(depth),
        "--",
        _repo_url(repo),
        ref,
        deadline=deadline,
        timeout=CLONE_TIMEOUT_S,
    )


def _remote_git(dest: str, *args: str, deadline: float, timeout: int = GIT_STEP_TIMEOUT_S) -> str:
    """Retry failed remote operations, not successful lookups with no matching branch."""
    cmd = ["git", "-C", dest, *args]
    start_by = min(deadline, time.monotonic() + FETCH_RETRY_WINDOW_S)
    delays = iter(FETCH_RETRY_DELAYS_S)
    while True:
        try:
            remaining = min(timeout, deadline - time.monotonic())
            return subprocess.run(
                cmd, check=True, capture_output=True, text=True, timeout=remaining, env=_git_env()
            ).stdout
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            delay = next(delays, None)
            if delay is None or time.monotonic() + delay >= start_by:
                raise
        # A fetch killed at its timeout leaves shallow.lock behind.
        if args[0] == "fetch":
            with contextlib.suppress(FileNotFoundError):
                os.remove(os.path.join(dest, ".git", "shallow.lock"))
        time.sleep(delay)


def clone_repo(repo: str, ref: str, dest: str) -> int:
    """Shallow, anonymous checkout of one ref of a public repo. Returns the tracked-file
    count.

    fetch-then-checkout rather than `git clone --branch`, because `--branch` resolves a
    BRANCH OR TAG and nothing else — which left the two refs a review needs unreachable:
    `refs/pull/<n>/head` and a commit sha. A fetch takes any of the four, and a pull
    request's head ref lives in the BASE repository, so this reaches a fork's PR without
    ever naming the fork.

    A PRIVATE repository needs a credential, which this process never holds, so those
    fetches go through GIT_PROXY — see kubernetes/base/git-proxy.yaml. Unset, this talks
    to github.com anonymously and reaches public repositories only.

    Fetching a bare sha needs the server to allow it (`uploadpack.allowReachableSHA1InWant`).
    github.com does: verified 2026-09-23 by fetching a full commit sha of pytorch/ci-infra
    into an empty repo. It is a server-side setting, so a future GitHub Enterprise or
    mirror host may refuse — the failure is git's own "want ... not valid", captured as a
    clone error like any other.
    """
    env = _git_env()

    def git(*args: str, timeout: int) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], check=True, capture_output=True, text=True, timeout=timeout, env=env)

    git("init", "-q", dest, timeout=GIT_STEP_TIMEOUT_S)
    # The checked-out tree is the pull request's, so its .gitattributes is the author's,
    # and `* -diff` there turns every change into "Binary files ... differ": the diff the
    # model is given would be blind with nothing to say so. .git/info/attributes outranks
    # the tree, and unsetting `diff` there leaves git's own binary detection in charge.
    info = os.path.join(dest, ".git", "info")
    os.makedirs(info, exist_ok=True)
    with open(os.path.join(info, "attributes"), "w", encoding="utf-8") as handle:
        handle.write("* !diff\n")
    # The URL is passed to fetch rather than configured as a remote: nothing here pushes
    # or re-fetches, and an unconfigured remote is one less thing a later step can follow.
    # `--` is load-bearing. git permutes arguments, so without it a `ref` of
    # `--upload-pack=...` is parsed as an OPTION rather than a refspec: over https that
    # silently fetches the default branch (wrong tree, empty `errors`), and over a
    # local/ssh transport git executes it. The old `--branch <ref>` form was immune
    # because it consumed ref as an option VALUE; this restores that property. It does
    # NOT make the value a ref rather than a refspec — REF_ALLOWED above does that.
    _fetch(repo, dest, _check_ref(ref))
    # Detached at FETCH_HEAD. There is no local branch and no `origin`, which is correct
    # for a tree that is read once and thrown away with the pod.
    # CLONE_TIMEOUT_S, not the short budget: this is the write half of what `git clone`
    # used to do in one call, and writing a large tree under gVisor is slow enough that
    # 30s would fail a fetch that fully succeeded.
    git("-C", dest, "checkout", "-q", "FETCH_HEAD", timeout=CLONE_TIMEOUT_S)

    listing = git("-C", dest, "ls-files", timeout=GIT_STEP_TIMEOUT_S)
    return len([line for line in listing.stdout.splitlines() if line.strip()])


def head_sha(dest: str) -> str:
    return subprocess.run(
        ["git", "-C", dest, "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
        timeout=GIT_STEP_TIMEOUT_S,
        env=_git_env(),
    ).stdout.strip()


def _git_to_file(args: list[str], cwd: str, path: str, timeout: int = CLONE_TIMEOUT_S) -> None:
    """Run git with stdout going to a file. Memory stays flat however large the output,
    the timeout and exit status are enforced by subprocess.run, and stderr is kept for
    the error message."""
    with open(path, "wb") as out:
        subprocess.run(
            ["git", *args], cwd=cwd, check=True, stdout=out, stderr=subprocess.PIPE, timeout=timeout, env=_git_env()
        )


def diff_against(repo: str, dest: str, base: str) -> tuple[list[str], int, str, bool]:
    """(changed files, total changed, diff text, truncated) from commit `base` to HEAD.

    Two shallow commits are enough: `git diff A B` compares trees and needs no history.
    The caller passes the merge base for a PR-shaped diff. `base` is fetched from the
    same place the checkout came from, so a private repository's goes through GIT_PROXY
    too. Output goes to files outside the checkout and only a bounded prefix is read back,
    because the diff goes into the prompt. The trailing `--` keeps a tracked file named
    like a revision from making the arguments ambiguous. Raises on any git failure: a
    review of an empty diff it could not compute would look like a clean review.
    """
    if not isinstance(base, str) or not SHA_RE.fullmatch(base):
        raise ValueError(f"base must be a full 40-character lowercase commit sha, got {base!r}")
    _fetch(repo, dest, base)
    with tempfile.TemporaryDirectory() as scratch:
        names_path, patch_path = os.path.join(scratch, "names"), os.path.join(scratch, "patch")
        # --ignore-submodules=none: otherwise git honours `submodule.<name>.ignore` from the
        # tree's .gitmodules — the author's file — and a submodule bump could vanish from
        # both the list and the patch.
        names = ["diff", "--ignore-submodules=none", "--name-only", "-z", base, "HEAD", "--"]
        _git_to_file(names, dest, names_path)
        patch_args = ["diff", "--ignore-submodules=none", "--no-color", "--no-ext-diff", base, "HEAD", "--"]
        _git_to_file(patch_args, dest, patch_path)
        with open(names_path, "rb") as handle:
            files = [f.decode(errors="backslashreplace") for f in handle.read().split(b"\0") if f]
        with open(patch_path, "rb") as handle:
            patch = handle.read(MAX_DIFF_BYTES + 1)
    # backslashreplace, not ignore: a non-UTF-8 byte must stay visible, or `café` changed
    # to `cafè` in a Latin-1 file reads as no change at all. Escaping can quadruple a
    # byte, so the cap is applied again to the text that actually reaches the prompt.
    text = patch[:MAX_DIFF_BYTES].decode(errors="backslashreplace")
    capped = text.encode()[:MAX_DIFF_BYTES].decode(errors="ignore")
    truncated = len(patch) > MAX_DIFF_BYTES or len(capped) < len(text)
    return files, len(files), capped, truncated


def install_trusted_files(
    repo: str,
    dest: str,
    entries: list[dict],
    home: str,
    checkout: bool = False,
    trusted_sha: str = "",
    trusted_ref: str = "",
) -> tuple[list[str], str]:
    """Install files and optional ~/trusted from one commit, independently of the
    reviewed checkout. An authorized override replaces HEAD, not the target ref."""
    if not isinstance(trusted_sha, str) or (trusted_sha and not SHA_RE.fullmatch(trusted_sha)):
        raise ValueError("invalid trusted_sha")
    if not isinstance(trusted_ref, str) or bool(trusted_ref) != bool(trusted_sha):
        raise ValueError("supply trusted_ref and trusted_sha together")
    env = _git_env()
    deadline = time.monotonic() + TRUSTED_TIMEOUT_S

    def git(*args: str, timeout: int = GIT_STEP_TIMEOUT_S) -> bytes:
        left = deadline - time.monotonic()
        if left <= 0:
            raise ValueError(f"trusted files took longer than {TRUSTED_TIMEOUT_S}s")
        return subprocess.run(
            ["git", "-C", dest, *args], check=True, capture_output=True, timeout=min(timeout, left), env=env
        ).stdout

    if trusted_sha:
        # Only an exact upstream branch can establish trust. A fork SHA can be
        # fetchable via the reviewed checkout, a pull ref or a CIFlow tag.
        if not trusted_ref.startswith("refs/heads/") or not plain_ref(trusted_ref):
            raise ValueError("invalid trusted_ref")
        git("check-ref-format", trusted_ref)
        refs = _remote_git(dest, "ls-remote", "--heads", "--", _repo_url(repo), trusted_ref, deadline=deadline)
        # ls-remote also matches suffixes. Only the exact branch can authorize a SHA.
        matches = []
        for line in refs.split("\n"):
            oid, _, name = line.partition("\t")
            if name == trusted_ref:
                matches.append(oid)
        if len(matches) != 1 or not SHA_RE.fullmatch(matches[0]):
            raise ValueError("trusted_ref must match an upstream branch")
        # Pin the observed tip even if the remote branch moves during the fetch.
        head = matches[0]
        depth = 1 if head == trusted_sha else TRUSTED_HISTORY_DEPTH
        _fetch(repo, dest, head, deadline, depth=depth)
        if git("rev-parse", "FETCH_HEAD^{commit}").decode().strip() != head:
            raise ValueError("fetched commit does not match trusted_ref")
        if trusted_sha != head:
            try:
                if git("cat-file", "-t", trusted_sha).strip() != b"commit":
                    raise ValueError("trusted_sha must identify a commit")
                git("merge-base", "--is-ancestor", trusted_sha, head)
            except subprocess.CalledProcessError as exc:
                raise ValueError(f"cannot verify trusted_sha on trusted_ref within depth {depth}") from exc
        tip = trusted_sha
    else:
        _fetch(repo, dest, "HEAD", deadline)
        tip = git("rev-parse", "FETCH_HEAD").decode().strip()
    source = trusted_sha or "the default branch"
    # Every file of every entry, with its size (-l), before any is read.
    plan, total = [], 0
    for entry in entries:
        path, to = entry["path"], entry["to"]
        rows = []
        for record in git("ls-tree", "-r", "-l", "-z", "--full-tree", tip, "--", path).split(b"\0"):
            if not record:
                continue
            meta, _, raw_name = record.partition(b"\t")
            mode, kind, sha, size = meta.split()
            name = raw_name.decode()
            if name != path and not name.startswith(path + "/"):
                continue
            if kind != b"blob" or mode not in _FILE_MODES:
                raise ValueError(f"{name} on {source} is not a regular file")
            rel = name[len(path) :].lstrip("/")
            if rel and not TRUSTED_PATH_RE.fullmatch(rel):
                raise ValueError(f"{name} is not a plain path")
            total += int(size)
            rows.append((rel, sha.decode(), _FILE_MODES[mode]))
        if not rows:
            raise ValueError(f"{path} is not on {source} of {repo}")
        plan += [(to, *row) for row in rows]
    if total > MAX_TRUSTED_BYTES:
        raise ValueError(f"trusted files total more than {MAX_TRUSTED_BYTES} bytes")
    if len(plan) > MAX_TRUSTED_FILES:
        raise ValueError(f"trusted files are more than {MAX_TRUSTED_FILES} files")
    if checkout:
        for to in {to for to, *_ in plan}:
            if to == TRUSTED_CHECKOUT_DIR or to.startswith(TRUSTED_CHECKOUT_DIR + "/"):
                raise ValueError(f"{to} would land in the trusted checkout")
        # The whole tree, for an agent that searches what the repository has accepted: a
        # review's REVIEW.md guides, say. A worktree of the same repository, so no second
        # fetch and the checkout under review is untouched; the caps above are for files
        # copied one by one and do not apply (README gives what pytorch's main costs).
        # Symlinks are written as plain files holding their target, so nothing in the
        # tree leads out of it. Before the trusted files, so none of them (a ~/.gitconfig
        # or ~/.config/git/attributes, say) changes how git writes it.
        git(
            "-c",
            "core.symlinks=false",
            "worktree",
            "add",
            "-q",
            "--detach",
            os.path.join(home, TRUSTED_CHECKOUT_DIR),
            tip,
            timeout=CLONE_TIMEOUT_S,
        )
    installed = []
    for to, rel, sha, file_mode in plan:
        data = git("cat-file", "blob", sha)
        target = os.path.join(home, to, rel) if rel else os.path.join(home, to)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as handle:
            handle.write(data)
        os.chmod(target, file_mode)
        if to not in installed:
            installed.append(to)
    return installed, tip


def _trusted_field(spec: dict) -> list[dict]:
    """The trusted files to install, from SANDBOX_TRUSTED_FILES (JSON). Raises ValueError
    when it is malformed: unlike effects, a missing skill would change the answer."""
    raw = spec.get("trusted_files")
    if not raw:
        return []
    try:
        entries = json.loads(raw) if isinstance(raw, str) else raw
    except RecursionError:
        raise ValueError("SANDBOX_TRUSTED_FILES is nested too deeply") from None
    ok = isinstance(entries, list) and all(
        isinstance(e, dict)
        and set(e) == {"path", "to"}
        and all(isinstance(e[k], str) and TRUSTED_PATH_RE.fullmatch(e[k]) for k in ("path", "to"))
        for e in entries
    )
    if not ok:
        raise ValueError("SANDBOX_TRUSTED_FILES is not a list of {path, to} with plain paths")
    return entries


def _trusted_checkout_field(spec: dict) -> bool:
    """Whether to check the trusted revision out, from SANDBOX_TRUSTED_CHECKOUT ("1" or
    absent). Raises ValueError for anything else."""
    raw = spec.get("trusted_checkout") or ""
    if raw not in ("", "1"):
        raise ValueError("SANDBOX_TRUSTED_CHECKOUT is not 1")
    return raw == "1"


@contextlib.contextmanager
def _checkout_dir():
    """REPO_DIR, created if need be. Not removed afterwards: the pod is thrown away."""
    os.makedirs(REPO_DIR, exist_ok=True)
    yield REPO_DIR


def bounded_names(files: list[str], budget: int = MAX_RESULT_FILE_BYTES) -> list[str]:
    """As many leading names as fit in `budget` bytes of result JSON. The dispatcher reads
    at most 1 MiB of stdout, and a result cut short is no result at all."""
    kept, used = [], 2
    for name in files:
        used += len(json.dumps(name)) + 2
        if used > budget:
            break
        kept.append(name)
    return kept


def top_level_entries(dest: str) -> list[str]:
    """Top-level tracked entries (`dir/` for trees). Grounding for the prompt: with
    only a file *count* the model invents a plausible listing, so the report says
    nothing about the repo the agent actually cloned."""
    # Raw bytes, and the entry type from git itself: text mode would turn a CR in a name
    # into LF, and an escaped non-UTF-8 name is not a path isdir() can check.
    raw = subprocess.run(
        ["git", "ls-tree", "-z", "HEAD"],
        cwd=dest,
        check=True,
        capture_output=True,
        timeout=GIT_STEP_TIMEOUT_S,
        env=_git_env(),
    ).stdout
    entries = []
    for record in raw.split(b"\0"):
        if not record:
            continue
        meta, _, name = record.partition(b"\t")
        display = name.decode(errors="backslashreplace")
        entries.append(f"{display}/" if meta.split(b" ")[1:2] == [b"tree"] else display)
    return entries


def _read_bounded(resp, limit: int, deadline: float) -> bytes:
    """Read at most `limit` bytes, giving up at `deadline` (a monotonic timestamp).

    BEDROCK_TIMEOUT_S is urllib's per-operation socket timeout, not a wall clock: a
    proxy that trickles one byte at a time resets it on every chunk and would hold
    the single task slot — and grow this pod's memory — for as long as it likes.
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        if time.monotonic() > deadline:
            raise TimeoutError("bedrock response still incomplete at its deadline")
        chunk = resp.read(READ_CHUNK_BYTES)
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > limit:
            raise ValueError(f"bedrock response exceeded {limit} bytes")
        chunks.append(chunk)


def bedrock_error_summary(exc: urllib.error.HTTPError) -> str:
    """Status line plus the AWS error code, which `str(HTTPError)` omits.

    'HTTP Error 403: Forbidden' cannot tell a model that isn't enabled for the
    account from a throttle, and those are the two likeliest failures of the
    credential path this endpoint exists to demonstrate. The code only, never the
    message: an AccessDenied message names the role ARN the proxy signs with, and
    any caller the NetworkPolicy allows can read this response back.
    """
    code = exc.headers.get("x-amzn-errortype", "") if exc.headers else ""
    if not code:
        try:
            payload = json.loads(exc.read(MAX_ERROR_BODY_BYTES) or "{}")
            if isinstance(payload, dict):
                code = payload.get("__type") or payload.get("code") or ""
        except (OSError, http.client.HTTPException, ValueError):
            code = ""
    # Both forms carry a suffix or prefix to drop: a __type reads
    # com.amazon.coral.service<hash>AccessDeniedException, a header reads
    # ThrottlingException followed by a colon and a URL.
    code = str(code).split("#")[-1].split(":")[0].strip()
    return f"{exc} ({code})" if code else str(exc)


class BedrockHTTPError(agent_loop.ModelHTTPError):
    """An HTTP error from Bedrock, already summarised (bedrock_error_summary), with its
    status, which the agent loop reads to decide whether a retry could succeed.

    Summarised inside the call, not by the caller: reading the error body can block, and
    the agent loop bounds a model call's wall-clock time only while it is running."""


def invoke_model(model: str, fields: dict, timeout: float = MODEL_CALL_TIMEOUT_S) -> dict:
    """One Bedrock InvokeModel (Messages API) call through the sigv4 proxy — unsigned in,
    signed out — returning the parsed response."""
    body = json.dumps({"anthropic_version": "bedrock-2023-05-31", "max_tokens": 1024, **fields}).encode()
    # The model id is one path segment and has to be encoded as one: an inference
    # profile or foundation model ARN is a documented identifier and contains "/",
    # which would otherwise split the path so the request no longer names an invoke.
    # It also stops a model id from steering the path the proxy signs — the proxy runs
    # with no --name and forwards whatever path it is handed, leaving only its IRSA
    # policy behind this.
    #
    # ":" is left alone deliberately, though botocore would encode it: it is a legal
    # path character, and every model id in use here ends in "…-v1:0", so encoding it
    # would change the one request shape known to work through this proxy today.
    req = urllib.request.Request(
        f"http://{SIGV4_PROXY}/model/{urllib.parse.quote(model, safe=':')}/invoke",
        data=body,
        method="POST",
        headers={
            "Host": f"bedrock-runtime.{REGION}.amazonaws.com",
            "Content-Type": "application/json",
        },
    )
    timeout = min(timeout, MODEL_CALL_TIMEOUT_S)
    deadline = time.monotonic() + timeout
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            payload = json.loads(_read_bounded(resp, MAX_RESPONSE_BYTES, deadline))
    except urllib.error.HTTPError as exc:
        raise BedrockHTTPError(bedrock_error_summary(exc), exc.code) from None
    if not isinstance(payload, dict):
        raise ValueError("bedrock returned a non-object response")
    return payload


def invoke_bedrock(model: str, prompt: str) -> str:
    """One prompt in, the first text block out."""
    content = (
        invoke_model(model, {"messages": [{"role": "user", "content": [{"type": "text", "text": prompt}]}]}).get(
            "content"
        )
        or []
    )
    return content[0]["text"] if content else ""


def build_prompt(
    repo: str, ref: str, task: str, file_count: int, entries: list[str], change: dict | None = None
) -> str:
    """Prompt the model with what the agent actually observed in the clone, and
    tell it not to fill gaps — an ungrounded answer looks identical to a correct
    one, which would make the canary's 'Bedrock returned a report' assertion
    meaningless.

    `entries` is REPOSITORY CONTENT and reaches the model verbatim, which `pr` widens:
    a pull request head is authored by whoever opened it, including from a fork, so a
    file named to read as an instruction is now attacker-supplied rather than merely
    caller-supplied. Nothing here filters it, and quoting or fencing would not help —
    the model reads the whole prompt either way. What bounds it is that the model's tools
    only read the checked-out commit and it holds no credentials: the worst outcome is a
    misleading report handed back to the caller that asked for it. It stops being bounded
    the moment the agent can act on its own output. The diff in `change`, and every file
    the tools return, is the same kind of content, authored by the same person.
    """
    lines = [
        f"You are inspecting a checkout of {repo} at ref {ref}.",
        f"It has {file_count} tracked files.",
    ]
    if entries:
        shown = bounded_names(entries, MAX_PROMPT_FILE_BYTES)
        complete = "complete list" if len(shown) == len(entries) else f"first {len(shown)} of {len(entries)}"
        lines += ["", f"Top-level entries ({complete}, `/` marks a directory):", *(f"  {e}" for e in shown)]
    if change:
        files = change["files"]
        lines += ["", f"The change under review, against base {change['base']}: {len(files)} file(s) changed."]
        shown = bounded_names(files, MAX_PROMPT_FILE_BYTES)
        lines += [f"  {f}" for f in shown]
        if len(files) > len(shown):
            lines.append(f"  ... and {len(files) - len(shown)} more")
        lines += [
            "",
            "Diff:" + (" (TRUNCATED — only the beginning is shown)" if change["truncated"] else ""),
            change["patch"],
        ]
    lines += [
        "",
        f"Task: {task}",
        "",
        "Use the list_dir, read_file and search tools to read what you need. Answer only "
        "from what is shown above and what the tools return. If that is not enough, say so "
        "instead of guessing — do not invent paths or file contents.",
    ]
    return "\n".join(lines)


def _error_text(exc: Exception) -> str:
    """A stage failure as text for `errors`: git's stderr when there is some (it may be
    bytes), else the exception. Bytes here would make the result unserializable."""
    stderr = getattr(exc, "stderr", None)
    if isinstance(stderr, bytes):
        stderr = stderr.decode(errors="replace")
    return (stderr or str(exc))[:MAX_ERROR_CHARS]


def _effects_field(spec: dict) -> list:
    """The writes the manifest allows, from SANDBOX_EFFECTS (JSON). Malformed means none."""
    try:
        effects = json.loads(spec.get("effects") or "[]")
    except (TypeError, ValueError):
        return []
    return effects if isinstance(effects, list) else []


def _str_field(spec: dict, key: str, default: str) -> str:
    """A non-empty string field, or `default` for anything else.

    `spec.get("ref", "main")` hands back None for an explicit `{"ref": null}`, and
    None goes on to git as a command argument; `spec.get("ref") or "main"` lets 0 or
    [] through the same way. /run rejects wrong types at the boundary — this keeps
    run_task's "never raises" contract for direct callers (canary, tests) as well.
    """
    value = spec.get(key)
    return value if isinstance(value, str) and value else default


def _pr_field(spec: dict) -> int:
    """The pull request number, or 0 for "not a review".

    Arrives as a STRING from task.py, which reads env vars, and as an int from a direct
    caller (tests, canary). Anything else is 0 rather than an exception: run_task never
    raises, and a spec the dispatcher already type-checked cannot get here malformed.
    """
    value = spec.get("pr")
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(value, 0)
    # isdecimal(), not isdigit(): '\u00b2'.isdigit() is True and int() then raises,
    # which would escape run_task entirely and leave task.py printing no JSON at all.
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    return 0


# Left between the agent loop's end and the task's hard deadline, for printing the result
# and for clock skew between the dispatcher's node and this one.
RESULT_MARGIN_S = 30


def loop_time_limit(deadline, now: float) -> float:
    """Seconds the agent loop may run: LOOP_DEADLINE_S, or less when the task's own
    deadline (epoch seconds from the dispatcher, SANDBOX_DEADLINE) is nearer. Scheduling,
    the fetch and the diff have already spent part of it."""
    try:
        at = float(deadline)
    except (TypeError, ValueError):
        return agent_loop.LOOP_DEADLINE_S
    if at != at or at in (float("inf"), float("-inf")):  # NaN or infinite: ignore it
        return agent_loop.LOOP_DEADLINE_S
    return max(0.0, min(agent_loop.LOOP_DEADLINE_S, at - now - RESULT_MARGIN_S))


def harness_time_limit(deadline, now: float) -> float:
    """Seconds an agent harness may run: up to the task's deadline (SANDBOX_DEADLINE, which
    the dispatcher always sends), less RESULT_MARGIN_S. Unlike the built-in loop it has no
    cap of its own. Raises ValueError without a usable deadline."""
    try:
        at = float(deadline)
    except (TypeError, ValueError):
        raise ValueError(f"no usable deadline: {deadline!r}") from None
    if not math.isfinite(at):
        raise ValueError(f"no usable deadline: {deadline!r}")
    return max(0.0, at - now - RESULT_MARGIN_S)


def _harness_args_field(spec: dict) -> list[str]:
    """The caller's harness arguments: JSON, a list of strings (the dispatcher checked them)."""
    args = json.loads(spec.get("harness_args") or "[]")
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise ValueError("harness_args must be a JSON list of strings")
    return args


def _task_text(spec: dict) -> str:
    """The task from its input file (`task_file`, a plain name the dispatcher checked was
    sent with the request). ValueError naming the file when it cannot be read as text."""
    name = spec["task_file"]
    try:
        with open(os.path.join(INPUTS_DIR, name), "rb") as f:
            raw = f.read()
    except OSError as exc:
        raise ValueError(f"task file {name}: {exc.strerror or exc}") from None
    try:
        text = raw.decode()
    except UnicodeDecodeError:
        raise ValueError(f"task file {name}: not UTF-8 text") from None
    if not text:
        raise ValueError(f"task file {name}: empty")
    return text


def run_task(spec: dict) -> dict:
    """Check out a ref (or a pull request head) and ask Bedrock about it. Never raises —
    each stage's failure is captured so callers see exactly what worked."""
    repo = spec["repo"]
    ref = _str_field(spec, "ref", "main")
    task = _str_field(spec, "task", "Summarize this repository.")
    model = _str_field(spec, "model", DEFAULT_MODEL)
    pr = _pr_field(spec)
    base = _str_field(spec, "base", "")
    allowed_effects = _effects_field(spec)
    result: dict = {"cloned": False, "file_count": 0, "top_level": [], "report": "", "errors": {}}
    task_path = None
    if spec.get("task_file"):
        try:
            task = _task_text(spec)
        except ValueError as exc:
            result["errors"]["task"] = str(exc)
            return result
        task_path = os.path.join(INPUTS_DIR, spec["task_file"])

    if pr:
        # A pull request is just another ref to check out, and it wins over `ref`: the two
        # name different commits, and silently reviewing the branch a caller also sent
        # would be the wrong tree with no sign that anything was ignored.
        ref = f"refs/pull/{pr}/head"
        result["pr"] = pr

    with _checkout_dir() as workdir:
        try:
            result["file_count"] = clone_repo(repo, ref, workdir)
            result["cloned"] = True
            # The commit actually reviewed. A branch or a pull request head moves, so a
            # caller acting on the result pins to this, not to what it asked for.
            result["head_sha"] = head_sha(workdir)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError) as exc:
            # ValueError is _check_ref rejecting the ref. Reported like any other clone
            # failure rather than raised: run_task's contract is that it never does, and
            # an exception here would leave task.py printing no result JSON at all.
            result["errors"]["clone"] = _error_text(exc)
            return result

        try:
            trusted = _trusted_field(spec)
            checkout = _trusted_checkout_field(spec)
            if trusted or checkout:
                installed, tip = install_trusted_files(
                    repo,
                    workdir,
                    trusted,
                    os.path.expanduser("~"),
                    checkout,
                    spec.get("trusted_sha", ""),
                    spec.get("trusted_ref", ""),
                )
                # The default branch can move between the caller's run and this fetch.
                result["trusted_sha"] = tip
                if trusted:
                    result["trusted_files"] = installed
                if checkout:
                    result["trusted_checkout"] = TRUSTED_CHECKOUT_DIR
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, OSError) as exc:
            # The task stops: a review without the skills it was meant to load would look
            # like a review.
            result["errors"]["trusted_files"] = _error_text(exc)
            return result

        change = None
        if base:
            try:
                files, total, patch, truncated = diff_against(repo, workdir, base)
                change = {"base": base, "files": files, "patch": patch, "truncated": truncated}
                result["changed_files"] = bounded_names(files)
                result["changed_files_total"] = total
                result["diff_truncated"] = truncated
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError) as exc:
                # A diff we cannot compute is reported, and the task stops: answering a
                # review request without the change would look like a review.
                result["errors"]["diff"] = _error_text(exc)
                return result

        if not model:
            result["errors"]["bedrock"] = "no model configured (set BEDROCK_DEFAULT_MODEL_ID or pass 'model')"
            return result

        # The MCP services the manifest grants: each is checked with the gateway, with the
        # task's signed grant, before any model runs, so a grant the service refuses stops
        # the task here with the reason.
        mcp_services = tuple(s for s in spec.get("mcp_services", "").split(",") if s)
        if mcp_services:
            try:
                harness_common.check_mcp(mcp_services, spec.get("mcp_token", ""))
            except harness_common.McpUnavailable as exc:
                result["errors"]["mcp"] = str(exc)
                return result

        harness_run = {"claude-code": claude_harness.run, "pi": pi_harness.run}.get(spec.get("harness", ""))
        if harness_run is not None:
            try:
                args = _harness_args_field(spec)
                limit = harness_time_limit(spec.get("deadline"), time.time())
            except ValueError as exc:
                result["errors"]["harness"] = _error_text(exc)
                return result
            try:
                # A task from a file stays one: each harness reads it from there rather
                # than from its command line.
                extra: dict = {}
                if task_path is not None:
                    extra["task_path"] = task_path
                # The MCP services the manifest grants, checked above, and the grant the
                # harness sends the gateway for them.
                if mcp_services:
                    extra["mcp_services"] = mcp_services
                    extra["mcp_token"] = spec.get("mcp_token", "")
                outcome = harness_run(task, args, model, limit, **extra)
            except (OSError, ValueError) as exc:
                # The harness could not be started, or its output not written: still an
                # answer, so task.py prints a result rather than nothing.
                result["errors"]["harness"] = _error_text(exc)
                return result
            result["errors"].update(outcome.pop("errors", {}))
            result.update(outcome)
            return result

        try:
            entries = top_level_entries(workdir)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            # Grounding is best-effort — a repo we can't list is still worth asking about.
            result["errors"]["listing"] = _error_text(exc)
            entries = []
        result["top_level"] = bounded_names(entries)
        result["top_level_total"] = len(entries)

        prompt = build_prompt(repo, ref, task, result["file_count"], entries, change)
        # The first request has no token count to go on, so it must fit the window at one
        # token per byte. The diff is the part that can give way; the loop refuses a
        # prompt still too large after that.
        budget = agent_loop.prompt_budget_bytes()
        if change and change["patch"] and len(prompt.encode()) > budget:
            # Marked first: the TRUNCATED note itself takes a few bytes of the budget.
            change["truncated"] = True
            result["diff_truncated"] = True
            prompt = build_prompt(repo, ref, task, result["file_count"], entries, change)
            excess = len(prompt.encode()) - budget
            if excess > 0:
                patch = change["patch"].encode()
                change["patch"] = patch[: max(0, len(patch) - excess)].decode(errors="ignore")
                prompt = build_prompt(repo, ref, task, result["file_count"], entries, change)
        try:
            tools = agent_loop.RepoTools(workdir, allowed_effects)
            limit = loop_time_limit(spec.get("deadline"), time.time())
            outcome = agent_loop.run_agent(invoke_model, model, prompt, tools, time_limit_s=limit)
            if tools.proposals and "error" not in outcome:
                result["effects"] = tools.proposals
            elif tools.proposals:
                # A run that did not finish cleanly writes nothing: its proposals may have
                # been made before it read what would have changed its mind.
                result["errors"]["effects"] = "proposals dropped: the agent did not finish"
            result["report"] = outcome["report"]
            result["turns"] = outcome["turns"]
            result["tool_calls"] = outcome["tool_calls"]
            if "tools_refused" in outcome:
                result["tools_refused"] = outcome["tools_refused"]
            if "model_error" in outcome:
                result["errors"]["bedrock"] = outcome["model_error"]
            elif "error" in outcome:
                result["errors"]["agent"] = outcome["error"]
        except BedrockHTTPError as exc:
            result["errors"]["bedrock"] = str(exc)
        except urllib.error.HTTPError as exc:
            result["errors"]["bedrock"] = bedrock_error_summary(exc)
        except (OSError, http.client.HTTPException, KeyError, TypeError, ValueError, RecursionError) as exc:
            # OSError covers URLError and TimeoutError; HTTPException covers the
            # truncated body (IncompleteRead) and the reset status line
            # (RemoteDisconnected) that a proxy restart produces mid-response.
            # Anything escaping here closes the connection on the caller, which
            # cannot be told apart from the pod being gone — the single answer this
            # endpoint exists to avoid giving. RecursionError: a deeply nested response
            # overflows json.loads.
            result["errors"]["bedrock"] = str(exc)

    return result
