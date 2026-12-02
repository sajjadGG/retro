"""Contract primitives shared by every taskgen method and helper."""
from __future__ import annotations

import re

_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")


class SchemaError(ValueError):
    """Raised when a pipeline artifact violates its versioned contract."""


def require_hex40(value: str, where: str) -> str:
    if not _HEX40_RE.match(value):
        raise SchemaError(f"{where} must be a 40-character lowercase hex object id, got {value!r}")
    return value
