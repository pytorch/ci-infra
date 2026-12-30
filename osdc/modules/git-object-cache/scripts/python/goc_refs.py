"""The refs a view serves, and git's packed-refs file that holds them."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

MAIN_REF = "refs/heads/main"
SERVED_REF_RE = re.compile(r"refs/(?:heads|tags)/[^\x00-\x20\x7f~^:?*\[\\]+")
PACKED_REFS_HEADER = "# pack-refs with: peeled fully-peeled sorted "


@dataclass
class Refs:
    """HEAD's target, full ref names to oids, and the refs of annotated tags to what they peel to."""

    head: str | None = None
    refs: dict[str, str] = field(default_factory=dict)
    peeled: dict[str, str] = field(default_factory=dict)


def packed_refs(refs: Refs) -> bytes:
    lines = [PACKED_REFS_HEADER]
    for name, oid in sorted(refs.refs.items()):
        lines.append(f"{oid} {name}")
        if name in refs.peeled:
            lines.append(f"^{refs.peeled[name]}")
    # A ref name need not be UTF-8. One that is not came in with surrogate escapes.
    return ("\n".join(lines) + "\n").encode(errors="surrogateescape")


def parse_packed_refs(data: bytes, head: str | None) -> Refs:
    """The refs of a file written by `packed_refs`."""
    parsed = Refs(head)
    name = ""
    for line in data.decode(errors="surrogateescape").split("\n")[1:-1]:
        if line.startswith("^"):
            parsed.peeled[name] = line[1:]
        else:
            oid, name = line.split(" ", 1)
            parsed.refs[name] = oid
    return parsed
