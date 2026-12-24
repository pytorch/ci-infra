"""Agent Sandbox half of drain-runners/resume-runners. The recipe sets kubeconfig first."""

import argparse
import json
import subprocess
import time
import uuid

# Dispatcher ingress is restricted to ARC. Read localhost in each trusted replica,
# not the Service, which could answer every probe from the same idle replica.
PROBE = """import http.client
c = http.client.HTTPConnection('::1', 8080, timeout=5)
c.request('GET', '/healthz')
r = c.getresponse()
if r.status != 200:
    raise SystemExit(r.status)
print(r.read().decode())
"""


def kubectl(*args):
    output = [] if args[0] == "exec" else ["-o", "json"]
    return json.loads(subprocess.check_output(["kubectl", "-n", "ai-sandbox", *args, *output], timeout=15))


def patch_state(cm: dict, state: str) -> None:
    # Reject a concurrent operator's update instead of silently undoing it.
    patch = {"metadata": {"resourceVersion": cm["metadata"]["resourceVersion"]}, "data": {"state": state}}
    kubectl("patch", "configmap", "sandbox-drain", "--type=merge", "-p", json.dumps(patch))


def set_mode(mode: str) -> str:
    cm = kubectl("get", "configmap", "sandbox-drain")
    current = (cm.get("data") or {}).get("state", "")
    previous, _, generation = current.partition(":")
    # Don't cycle healthy staging deployments through a new generation on every deploy.
    if generation.isalnum() and (previous == mode or (mode == "resuming" and previous == "normal")):
        return current
    state = f"{mode}:{uuid.uuid4().hex}"
    patch_state(cm, state)
    return state


def resume(timeout: int) -> None:
    state = set_mode("resuming")
    wait(state, timeout)
    if state.startswith("resuming:"):
        # Only release the Helm override for the exact generation we verified.
        cm = kubectl("get", "configmap", "sandbox-drain")
        if (cm.get("data") or {}).get("state") != state:
            raise RuntimeError("sandbox drain state changed before restoring ARC")
        patch_state(cm, state.replace("resuming:", "normal:", 1))


def replicas() -> tuple[dict[str, str], list[str]]:
    pods = kubectl("get", "pods", "-l", "app=sandbox-dispatcher")["items"]
    ready = {}
    waiting = []
    for pod in pods:
        meta = pod["metadata"]
        status = pod.get("status", {})
        if not meta.get("deletionTimestamp") and status.get("phase") in ("Failed", "Succeeded"):
            continue  # Kubernetes can retain terminal pods after replacement.
        if meta.get("deletionTimestamp") or not any(
            c["type"] == "Ready" and c["status"] == "True" for c in status.get("conditions", [])
        ):
            waiting.append(meta["name"])
        else:
            ready[meta["name"]] = meta["uid"]
    return ready, waiting


def pending(state: str) -> list[str]:
    mode, generation = state.split(":")
    paused = mode == "paused"
    expected = kubectl("get", "deployment", "sandbox-dispatcher")["spec"]["replicas"]
    pods, waiting = replicas()
    if waiting or not pods or len(pods) != expected:
        detail = f"; not ready: {', '.join(waiting)}" if waiting else ""
        return [f"waiting for {expected} ready dispatchers, found {len(pods)}{detail}"]
    blockers = []
    for name in pods:
        health = kubectl("exec", name, "-c", "dispatcher", "--", "python3", "-c", PROBE)
        if (
            not isinstance(health, dict)
            or health.get("status") != "ok"
            or type(health.get("capacity")) is not int
            or type(health.get("in_flight")) is not int
            or health.get("generation") != generation
            or health.get("draining") is not paused
            or (health["capacity"] != 0 if paused else health["capacity"] <= 0)
        ):
            blockers.append(f"{name} hasn't acknowledged {state}")
        elif paused and health["in_flight"] != 0:
            blockers.append(f"{name}: {health['in_flight']} in flight")
    if paused:
        claims = kubectl("get", "sandboxclaims.extensions.agents.x-k8s.io", "-l", "osdc.io/module=agent-sandbox")
        blockers.extend(c["metadata"]["name"] for c in claims["items"])
        for pod in kubectl("get", "pods", "-l", "app=sandbox-task")["items"]:
            if pod["metadata"].get("deletionTimestamp") or pod.get("status", {}).get("phase") not in (
                "Failed",
                "Succeeded",
            ):
                blockers.append(pod["metadata"]["name"])
    if (kubectl("get", "configmap", "sandbox-drain").get("data") or {}).get("state") != state:
        raise RuntimeError("sandbox drain state changed during verification")
    if not blockers and replicas() != (pods, waiting):
        blockers.append("dispatcher replicas changed")
    return blockers


def wait(state: str, timeout: int) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            blockers = pending(state)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
            blockers = [f"could not verify sandbox: {exc}"]
        if not blockers:
            if time.monotonic() > deadline:
                raise SystemExit(f"Verification of {state} finished after the deadline; retry before proceeding")
            print(f"All sandbox dispatchers confirmed {state}")
            return
        print("Waiting for sandbox:", ", ".join(blockers), flush=True)
        time.sleep(max(0, min(5, deadline - time.monotonic())))
    raise SystemExit(f"Timed out verifying {state}; check ai-sandbox before retrying")


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["pause", "wait", "resume"])
    parser.add_argument("--state")
    parser.add_argument("--timeout", type=int, default=180)
    args = parser.parse_args(argv)
    if args.action == "pause":
        print(set_mode("paused"))  # recipe passes this generation back after the ARC wait
    elif args.action == "resume":
        resume(args.timeout)
    elif args.state and args.state.startswith("paused:"):
        wait(args.state, args.timeout)
    else:
        parser.error("wait requires --state paused:<generation>")


if __name__ == "__main__":
    main()
