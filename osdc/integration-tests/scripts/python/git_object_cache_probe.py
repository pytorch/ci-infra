"""What one pod can see of the git-object-cache: its mounted configuration, its lookups, and the ports closed to it.

It needs only Python's standard library, because it runs by itself: in the probe pods of
git_object_cache_pod_checks.py, and in the integration-test workflow, which carries a copy of it.
"""

import errno
import http.client
import json
import os
import socket
import ssl
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

MOUNT = Path("/etc/osdc-git-cache/v1")
REPLICA_HOST = "git-a.git-object-cache.svc"
METRICS_HOST = "git-object-cache-metrics.git-object-cache.svc"
HTTPS_PORT = 443
SERVER_PORT = 8443
PEER_PORT = 8444
METRICS_PORT = 9090

CONNECT_TIMEOUT_SECONDS = 5
LOOKUP_TIMEOUT_SECONDS = 10
# How long the NetworkPolicy of a new pod may take to be enforced on the nodes of the cache.
SETTLE_SECONDS = 60
RETRY_SECONDS = 2
TIMEOUTS_IN_A_ROW = 3
CONNECTED = "connected"
TIMED_OUT = "timed out"


class CheckError(Exception):
    """Something is not as it has to be."""


def connect(host: str, port: int) -> str:
    """CONNECTED, TIMED_OUT when every address of the host only stays silent, or else what happened."""
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        return f"no address: {exc}"
    outcomes = set()
    for family, kind, protocol, _, address in found:
        with socket.socket(family, kind, protocol) as connection:
            connection.settimeout(CONNECT_TIMEOUT_SECONDS)
            try:
                connection.connect(address)
            except TimeoutError:
                outcomes.add(TIMED_OUT)
            except OSError as exc:
                outcomes.add(f"{type(exc).__name__}: {exc}")
            else:
                return CONNECTED
    return TIMED_OUT if outcomes == {TIMED_OUT} else ", ".join(sorted(outcomes))


def expect_open(host: str, port: int) -> None:
    deadline = time.monotonic() + SETTLE_SECONDS
    while (outcome := connect(host, port)) != CONNECTED:
        if time.monotonic() >= deadline:
            raise CheckError(f"{host} port {port} cannot be reached: {outcome}")
        time.sleep(RETRY_SECONDS)


def expect_blocked(host: str, port: int) -> None:
    """Return once connections time out several times in a row, as they do when a NetworkPolicy drops them."""
    deadline = time.monotonic() + SETTLE_SECONDS
    in_a_row = 0
    while in_a_row < TIMEOUTS_IN_A_ROW:
        outcome = connect(host, port)
        if outcome == TIMED_OUT:
            in_a_row += 1
            continue
        in_a_row = 0
        if time.monotonic() >= deadline:
            raise CheckError(f"{host} port {port} is not blocked by a NetworkPolicy: {outcome}")
        time.sleep(RETRY_SECONDS)


def check_mount() -> dict:
    """The content of config.json, from a mount that is read-only and holds a valid configuration."""
    try:
        config = json.loads((MOUNT / "config.json").read_text())
        trust_only_the_mounted_ca()
    except (OSError, ValueError) as exc:
        raise CheckError(f"{MOUNT} holds no valid configuration: {exc}") from exc
    if config.get("version") != 1 or not config.get("replicas") or not config.get("roots"):
        raise CheckError(f"{MOUNT}/config.json is no version 1 configuration: {config}")
    try:
        (MOUNT / ".write-probe").touch()
    except OSError as exc:
        if exc.errno == errno.EROFS:
            return config
        raise CheckError(f"writing to {MOUNT} failed, but not because it is read-only: {exc}") from exc
    raise CheckError(f"{MOUNT} is writable")


def trust_only_the_mounted_ca() -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=MOUNT / "ca.pem")
    return context


def open_replica(origin: str) -> http.client.HTTPSConnection:
    url = urlsplit(origin)
    return http.client.HTTPSConnection(
        url.hostname, url.port or HTTPS_PORT, context=trust_only_the_mounted_ca(), timeout=LOOKUP_TIMEOUT_SECONDS
    )


def lookup(replica: http.client.HTTPSConnection, repo_id: str, oid: str, profile: str) -> dict:
    """The replica's answer. Raises CheckError for anything that a client would not take for one."""
    try:
        replica.request("GET", f"/v1/lookup/{repo_id}/{oid}?profile={profile}")
        response = replica.getresponse()
        body = response.read()
        if response.status != 200:
            raise CheckError(f"the lookup of {repo_id} got HTTP {response.status}")
        reply = json.loads(body)
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise CheckError(f"the lookup of {repo_id} failed: {type(exc).__name__}: {exc}") from exc
    if [reply.get(key) for key in ("version", "repoId", "oid", "profile")] != [1, repo_id, oid, profile]:
        raise CheckError(f"the lookup of {repo_id} got the answer to another one: {reply}")
    return reply


def allowed(pod_ip: str) -> str:
    """For a standard job pod. `pod_ip` is the address of a cache pod."""
    replicas = check_mount()["replicas"]
    for origin in replicas:
        expect_open(urlsplit(origin).hostname, HTTPS_PORT)
        # A repository the cache does not know: the answer is a miss, and nothing gets fetched.
        lookup(open_replica(origin), "not-registered", "0" * 40, "pin")
    expect_open(pod_ip, SERVER_PORT)
    for host, port in ((REPLICA_HOST, PEER_PORT), (METRICS_HOST, METRICS_PORT), (pod_ip, METRICS_PORT)):
        expect_blocked(host, port)
    return f"{len(replicas)} replicas answer over verified TLS, and their peer and metrics ports are blocked"


def denied() -> str:
    """For a release job pod."""
    if os.path.lexists(MOUNT):
        raise CheckError(f"{MOUNT} exists")
    # Without this, a pod that has no working network would pass too.
    expect_open("github.com", HTTPS_PORT)
    expect_blocked(REPLICA_HOST, HTTPS_PORT)
    return f"no configuration is mounted, and {REPLICA_HOST} is blocked"


def unconfigured() -> str:
    """For a standard job pod on a cluster whose ConfigMap does not exist."""
    if not MOUNT.is_dir():
        raise CheckError(f"{MOUNT} is not mounted")
    files = [name for name in ("config.json", "ca.pem") if (MOUNT / name).exists()]
    if files:
        raise CheckError(f"{MOUNT} holds {', '.join(files)}")
    return "a pod starts without the ConfigMap, and finds no configuration"


if __name__ == "__main__":
    summary = {"allowed": allowed, "denied": denied, "unconfigured": unconfigured}[sys.argv[1]](*sys.argv[2:])
    print(f"PASS: {summary}")
    if "PROBE_MARKER" in os.environ:
        print(os.environ["PROBE_MARKER"] + json.dumps({"summary": summary, "node": os.environ["NODE_NAME"]}))
