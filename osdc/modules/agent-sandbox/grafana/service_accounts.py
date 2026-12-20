#!/usr/bin/env python3
"""Make each Grafana group's service account match groups.yaml (README.md).

Run by an admin from their own shell, with an admin service-account token the module never
stores:

    GRAFANA_ADMIN_TOKEN=... python3 service_accounts.py
    GRAFANA_ADMIN_TOKEN=... python3 service_accounts.py --mint <group> --context <ctx> [--context <ctx>...]

For each group it creates agent-sandbox-<group> if missing, with no basic role (Viewer
would query every datasource), and makes its fixed roles and its permission on every
datasource on the instance match the file: Query on its group's, nothing on any other,
removing whatever was added by hand. Safe to re-run; it prints what it changed. It never
creates a token unless asked: --mint <group> creates one for that group's account and stores
it in the group's Secret on each --context with kubectl, which reads it from stdin. The
token is never printed. Old tokens are left for the admin to delete after the servers'
rollout restart.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
import urllib.parse

import grafana_api

NAMESPACE = "ai-sandbox"


class ApiError(Exception):
    pass


def api(base: str, token: str, method: str, path: str, body: object = None) -> object:
    status, answer = grafana_api.call(base, token, method, path, body)
    if not 200 <= status < 300:
        raise ApiError(f"{method} {path}: {status} {str(answer)[:200]}")
    return answer


def find_account(base: str, token: str, name: str) -> dict | None:
    found = api(base, token, "GET", f"/api/serviceaccounts/search?query={urllib.parse.quote(name)}")
    return next((a for a in found["serviceAccounts"] if a["name"] == name), None)


def sync(base: str, token: str, config: grafana_api.Config) -> list[str]:
    """Make Grafana match groups.yaml; what it changed."""
    datasources = {d["name"]: d for d in api(base, token, "GET", "/api/datasources")}
    missing = sorted({n for g in config.groups for n in g.datasources} - set(datasources))
    if missing:
        raise ApiError(f"datasources missing on the instance (create them first, README.md): {missing}")
    role_uids = {r["name"]: r["uid"] for r in api(base, token, "GET", "/api/access-control/roles")}
    want_roles = sorted(role_uids[n] for n in config.dashboard_roles)
    changes = []
    for group in config.groups:
        account = find_account(base, token, group.account)
        if account is None:
            account = api(base, token, "POST", "/api/serviceaccounts", {"name": group.account, "role": "None"})
            changes.append(f"created {group.account}")
        elif account["role"] != "None":
            api(base, token, "PATCH", f"/api/serviceaccounts/{account['id']}", {"role": "None"})
            changes.append(f"{group.account}: basic role {account['role']} removed")
        account_id = account["id"]
        have = sorted(r["uid"] for r in api(base, token, "GET", f"/api/access-control/users/{account_id}/roles"))
        if have != want_roles:
            api(
                base,
                token,
                "PUT",
                f"/api/access-control/users/{account_id}/roles",
                {"global": False, "roleUids": want_roles},
            )
            changes.append(f"{group.account}: roles set to {list(config.dashboard_roles)}")
        for name, datasource in sorted(datasources.items()):
            uid = datasource["uid"]
            entries = api(base, token, "GET", f"/api/access-control/datasources/{uid}")
            have_perm = {e["permission"] for e in entries if e.get("isManaged") and e.get("userId") == account_id}
            want = "Query" if name in group.datasources else ""
            if have_perm != ({want} if want else set()):
                api(
                    base,
                    token,
                    "POST",
                    f"/api/access-control/datasources/{uid}/users/{account_id}",
                    {"permission": want},
                )
                changes.append(f"{group.account} on {name}: {'Query' if want else 'removed'}")
    return changes


def mint(base: str, token: str, group: grafana_api.Group) -> str:
    """A new token for the group's account."""
    account = find_account(base, token, group.account)
    if account is None:
        raise ApiError(f"{group.account} does not exist; run without --mint first")
    name = f"{group.account}-{time.strftime('%Y%m%d%H%M%S', time.gmtime())}"
    return api(base, token, "POST", f"/api/serviceaccounts/{account['id']}/tokens", {"name": name})["key"]


def store(key: str, group: grafana_api.Group, contexts: list[str]) -> str | None:
    """Put the token in the group's Secret on each kube context; the error, if one failed.
    kubectl reads the token from stdin, so it is no process's argument and never printed;
    the Secret is applied rather than created, so the same run replaces it when rotating."""
    for context in contexts:
        kubectl = ["kubectl", "--context", context]
        create = [*kubectl, "create", "secret", "generic", group.token_secret, "-n", NAMESPACE]
        done = subprocess.run(
            [*create, "--from-file=token=/dev/stdin", "--dry-run=client", "-o", "yaml"],
            input=key,
            capture_output=True,
            text=True,
            check=False,
        )
        if done.returncode == 0:
            done = subprocess.run(
                [*kubectl, "apply", "-f", "-"], input=done.stdout, capture_output=True, text=True, check=False
            )
        if done.returncode:
            return f"{context}: {done.stderr.strip()[:300]}"
        print(f"{group.account} token stored on {context}; restart its server:")
        print(
            f"  kubectl --context {context} rollout restart deployment/grafana-{group.name}-mcp-server -n {NAMESPACE}"
        )
    return None


def main(argv: list[str] | None = None) -> int:
    config = grafana_api.load()
    parser = argparse.ArgumentParser(description="Make the Grafana groups' service accounts match groups.yaml.")
    parser.add_argument("--mint", choices=[g.name for g in config.groups], help="create a token for this group")
    parser.add_argument(
        "--context", action="append", default=[], help="a kube context to store the token on (repeat for each cluster)"
    )
    args = parser.parse_args(argv)
    if bool(args.mint) != bool(args.context):
        parser.error("--mint and --context go together")
    token = os.environ.get("GRAFANA_ADMIN_TOKEN", "")
    if not token:
        print("usage: GRAFANA_ADMIN_TOKEN=... service_accounts.py [--mint GROUP --context CTX...]", file=sys.stderr)
        return 2
    try:
        if args.mint:
            group = next(g for g in config.groups if g.name == args.mint)
            error = store(mint(config.url, token, group), group, args.context)
            if error:
                print(f"error: {error}", file=sys.stderr)
            return 1 if error else 0
        changes = sync(config.url, token, config)
    except ApiError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for change in changes:
        print(change)
    print(f"{len(changes)} changes" if changes else "no change")
    return 0


if __name__ == "__main__":
    sys.exit(main())
