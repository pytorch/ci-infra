#!/usr/bin/env python3
"""git's uploadpack.packObjectsHook: asks the server for the pack before packing.

git runs `goc_pack_hook.py git pack-objects ...` with the object list on stdin, in the
environment of upload-pack. Every upload-pack pays this script's start-up, so it imports little
and nothing of the service. Without an answer from the server it fails: it never packs a
repository the server has not admitted.
"""

import json
import os
import socket
import sys

CHUNK = 1024 * 1024


def spool_stdin(directory: str, limit: int) -> int:
    path = os.path.join(directory, f"stdin-{os.getpid()}")
    spool = os.open(path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
    os.unlink(path)
    size = 0
    while chunk := os.read(0, CHUNK):
        size += len(chunk)
        if size > limit:
            raise ValueError(f"object list over {limit} bytes")
        write_all(spool, chunk)
    return spool


def write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def ask(argv: list[str], spool: int) -> tuple[str, list[int]]:
    env = os.environ
    message = {
        "token": env["OSDC_GOC_TOKEN"],
        "repo_id": env["OSDC_GOC_REPO_ID"],
        "name": env["OSDC_GOC_NAME"],
        "handle": env["OSDC_GOC_HANDLE"],
        "argv": argv,
        "git_env": [name for name in env if name.startswith("GIT_")],
    }
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.connect(env["OSDC_GOC_SOCK"])
        server.settimeout(float(env["OSDC_GOC_TIMEOUT"]))
        socket.send_fds(server, [json.dumps(message).encode() + b"\n"], [spool])
        answer, fds, _, _ = socket.recv_fds(server, 16, 1)
    return answer.decode(), fds


def main(argv: list[str]) -> int:
    try:
        directory = os.path.dirname(os.environ["OSDC_GOC_SOCK"])
        spool = spool_stdin(directory, int(os.environ["OSDC_GOC_MAX_STDIN"]))
        answer, fds = ask(argv, spool)
        if answer == "pack" and fds:
            while chunk := os.read(fds[0], CHUNK):
                write_all(1, chunk)
            return 0
    except (KeyError, OSError, ValueError) as exc:
        print(f"git-object-cache: no pack: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if answer == "native":
        os.lseek(spool, 0, os.SEEK_SET)
        os.dup2(spool, 0)
        os.execvp(argv[0], argv)  # noqa: S606 - git gives the command as arguments
    print("git-object-cache: no pack: the server refused", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
