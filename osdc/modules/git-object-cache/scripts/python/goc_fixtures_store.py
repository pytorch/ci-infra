"""Test support, not in the image: the visibility record without a Kubernetes API."""

from __future__ import annotations

import fcntl
import time
from typing import TYPE_CHECKING

from goc_state import atomic_write
from goc_visibility import VisibilityRecord, VisibilityStore, decode_record, encode_record

if TYPE_CHECKING:  # pragma: no cover (imports for annotations only)
    from pathlib import Path

    from goc_metrics import Metrics
    from goc_visibility import Clock


class FileVisibilityStore(VisibilityStore):
    """The record in a file that replicas on one machine share."""

    def __init__(
        self, path: Path, replica: str, clock: Clock = time.time, hold_s: int = 300, *, metrics: Metrics | None = None
    ):
        super().__init__(replica, clock, hold_s, metrics)
        self._path = path

    def _read(self) -> tuple[VisibilityRecord | None, bytes | None]:
        data = self._content()
        return (None if data is None else decode_record(data)), data

    def _write(self, record: VisibilityRecord, version: object) -> bool:
        with self._path.with_name(f"{self._path.name}.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if self._content() != version:
                return False
            atomic_write(self._path, encode_record(record).encode())
            return True

    def _content(self) -> bytes | None:
        try:
            return self._path.read_bytes()
        except FileNotFoundError:
            return None
