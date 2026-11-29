"""The run record: one JSON Lines file per run.

Line 1 is the `run` record (backend, budget, scenario). Every later line is a `call`
record, written when the call ends, in the order calls end. Wall time (`wall_ms`) is for
metrics only (0009). See README.md for every field.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import IO, Any

SCHEMA = 1


class RunRecord:
    """An append-only JSON Lines file. Refuses a file that already exists, so a restarted
    proxy cannot start its spend at zero without anyone noticing."""

    def __init__(self, path: Path, header: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._file: IO[str] = path.open("x", encoding="utf-8")
        self.seq = 0
        self._write({"type": "run", "schema": SCHEMA, **header})

    def _write(self, line: dict[str, Any]) -> None:
        self._file.write(json.dumps(line, sort_keys=True, ensure_ascii=False) + "\n")
        self._file.flush()

    def call(self, fields: dict[str, Any]) -> int:
        """Append a `call` record; return its sequence number (from 1)."""
        self.seq += 1
        self._write({"type": "call", "seq": self.seq, **fields})
        return self.seq

    def close(self) -> None:
        self._file.close()
