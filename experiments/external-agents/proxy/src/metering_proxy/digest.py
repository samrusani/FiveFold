"""SHA-256 digests of JSON bodies, so a record can be checked without its text."""

from __future__ import annotations

import hashlib
import json


def canonical_json(value: object) -> bytes:
    """The canonical bytes of `value`: UTF-8 JSON with sorted keys and no spaces."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def digest_json(value: object) -> str:
    """The SHA-256 of `value`'s canonical JSON, as lowercase hex."""
    return hashlib.sha256(canonical_json(value)).hexdigest()


def digest_bytes(data: bytes) -> str:
    """The SHA-256 of `data`, as lowercase hex."""
    return hashlib.sha256(data).hexdigest()
