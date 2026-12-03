"""Files to and from the dispatcher, for the action. Stdlib only.

Input files go out as a multipart/form-data /run request: the JSON request as a part
named `request`, then one part named `file` per input (the task finds it at
/workspace/inputs/<basename>). Output files come back, on a waited run that asks for them,
as a multipart/form-data response: the envelope as a part named `envelope`, then one part
named `file` per file the task left in /workspace/outputs.

The response is the dispatcher's, but each file's name and bytes were chosen by the task,
so names are held to plain relative paths before they touch the runner's disk, and every
file is checked against the size and sha256 the envelope lists for it.
"""

from __future__ import annotations

import email.message
import hashlib
import json
import os
import re
import secrets

# The dispatcher's rule for an input name (dispatcher/http_api.py INPUT_NAME_RE): checked
# here too so a bad path fails before the request is sent.
INPUT_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
# The dispatcher's rule for an output name (dispatcher/outputs.py NAME_RE).
_COMPONENT = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
OUTPUT_NAME_RE = re.compile(rf"{_COMPONENT}(?:/{_COMPONENT}){{0,7}}")
# Output files the action exposes under claude-code-base-action's output names, so a
# workflow step that read them from that action reads them from this one unchanged.
EXECUTION_FILE = "execution.json"
STRUCTURED_OUTPUT_FILE = "structured_output.json"
# The most input any manifest may allow (dispatcher/manifest.py MAX_INPUT_BYTES_CEILING):
# more cannot be sent, so it is refused before it is read into memory.
MAX_INPUT_BYTES = 8 * 1024 * 1024


class FileError(ValueError):
    """An input file that cannot be sent, or an output that cannot be trusted."""


def input_paths(raw: str) -> list[str]:
    """The `input-files` input: one runner path per line, blank lines ignored. Each
    basename must be a name the dispatcher accepts, and no two may share one."""
    paths = [line.strip() for line in raw.splitlines() if line.strip()]
    names = [os.path.basename(p) for p in paths]
    for path, name in zip(paths, names, strict=True):
        if not INPUT_NAME_RE.fullmatch(name):
            raise FileError(f"input file {path!r}: its name must match {INPUT_NAME_RE.pattern}")
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise FileError(f"input files share a name: {', '.join(duplicates)}")
    return paths


def encode_request(body: dict, paths: list[str]) -> tuple[str, bytes]:
    """(Content-Type, body) for a multipart /run carrying `body` and the files at `paths`."""
    parts = [(b'form-data; name="request"', b"application/json", json.dumps(body).encode())]
    sizes = [os.path.getsize(path) for path in paths]
    if sum(sizes) > MAX_INPUT_BYTES:
        raise FileError(f"input files total {sum(sizes)} bytes, more than any manifest allows ({MAX_INPUT_BYTES})")
    for path, size in zip(paths, sizes, strict=True):
        with open(path, "rb") as handle:
            data = handle.read(size + 1)
        if len(data) > size:
            raise FileError(f"input file {path} grew while it was read")
        name = os.path.basename(path).encode()
        parts.append((b'form-data; name="file"; filename="' + name + b'"', b"application/octet-stream", data))
    boundary = secrets.token_hex(16).encode()
    while any(boundary in data for _, _, data in parts):
        boundary = secrets.token_hex(16).encode()
    out = bytearray()
    for disposition, kind, data in parts:
        out += b"--" + boundary + b"\r\nContent-Disposition: " + disposition + b"\r\nContent-Type: " + kind
        out += b"\r\n\r\n" + data + b"\r\n"
    out += b"--" + boundary + b"--\r\n"
    return f"multipart/form-data; boundary={boundary.decode()}", bytes(out)


def _boundary(content_type: str) -> bytes | None:
    message = email.message.Message()
    message["content-type"] = content_type
    if message.get_content_type() != "multipart/form-data":
        return None
    boundary = message.get_param("boundary")
    if not isinstance(boundary, str) or not boundary:
        raise FileError("a multipart response without a boundary")
    return boundary.encode()


def parse_response(content_type: str, raw: bytes) -> tuple[object, list[tuple[str, bytes]]]:
    """(the JSON body or envelope, [(file name, bytes)]). The dispatcher picks a boundary
    found in none of the parts, so splitting on it is exact."""
    boundary = _boundary(content_type)
    if boundary is None:
        return json.loads(raw), []
    delimiter = b"\r\n--" + boundary
    if not raw.startswith(b"--" + boundary + b"\r\n"):
        raise FileError("a multipart response that does not start with its boundary")
    body = b"\r\n" + raw
    end = body.rfind(delimiter + b"--")
    if end < 0:
        raise FileError("a multipart response without its closing boundary")
    # At least one: the body starts with a delimiter, and the first part must be the envelope.
    chunks = body[:end].split(delimiter)[1:]
    envelope, files = None, []
    for i, chunk in enumerate(chunks):
        head, sep, data = chunk.partition(b"\r\n\r\n")
        if not sep or not head.startswith(b"\r\n"):
            raise FileError("a malformed part in the multipart response")
        headers = email.message.Message()
        for line in head[2:].decode("utf-8", errors="replace").split("\r\n"):
            key, _, value = line.partition(":")
            headers[key.strip()] = value.strip()
        name = headers.get_param("name", header="content-disposition")
        if i == 0:
            if name != "envelope":
                raise FileError("the multipart response does not start with the envelope")
            envelope = json.loads(data)
            continue
        filename = headers.get_filename()
        if name != "file" or not isinstance(filename, str):
            raise FileError("a part of the multipart response is not a file")
        files.append((filename, data))
    return envelope, files


def write_outputs(directory: str, files: list[tuple[str, bytes]], listed) -> list[str]:
    """Write `files` under `directory` and return their paths. Each must be one the
    envelope lists (`listed`: its `outputs`), with the size and sha256 it gives."""
    expected = {}
    for entry in listed if isinstance(listed, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            expected[entry["name"]] = (entry.get("bytes"), entry.get("sha256"))
    written = []
    for name, data in files:
        if not OUTPUT_NAME_RE.fullmatch(name):
            raise FileError(f"output file {name!r} is not a plain relative path")
        if expected.get(name) != (len(data), hashlib.sha256(data).hexdigest()):
            raise FileError(f"output file {name} does not match the size and digest the envelope lists")
        path = os.path.join(directory, *name.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(data)
        written.append(path)
    missing = sorted(set(expected) - {name for name, _ in files})
    if missing:
        raise FileError(f"output files listed but not sent: {', '.join(missing)}")
    return written


def _not_json(name: str):
    raise ValueError(f"{name} is not JSON")


def base_action_outputs(directory: str, ok: bool) -> tuple[dict[str, str], str]:
    """claude-code-base-action's outputs, from the files the task returned, and what is
    wrong with them (empty when nothing): `conclusion`, `execution_file`
    (outputs/execution.json, when the task wrote one) and `structured_output` (the JSON in
    outputs/structured_output.json, when written and valid). A bad structured output is a
    failure, but the transcript is still given: that is when it is needed."""
    outputs, problem = {}, ""
    execution = os.path.join(directory, EXECUTION_FILE)
    if os.path.isfile(execution):
        outputs["execution_file"] = execution
    structured = os.path.join(directory, STRUCTURED_OUTPUT_FILE)
    if os.path.isfile(structured):
        with open(structured, "rb") as handle:
            raw = handle.read()
        try:
            text = raw.decode("utf-8")
            json.loads(text, parse_constant=_not_json)
            outputs["structured_output"] = text
        except (ValueError, RecursionError):  # UnicodeDecodeError is a ValueError
            problem = f"{STRUCTURED_OUTPUT_FILE} is not JSON"
    outputs["conclusion"] = "success" if ok and not problem else "failure"
    return outputs, problem
