"""Secret redaction for text the dashboard publishes."""
from __future__ import annotations

import re
from typing import Any

_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_SECRET_ASSIGNMENT = re.compile(
    r"""(?ix)
    (["']?[\w.-]*(?:password|passwd|token|secret|api[_-]?key|authorization|credential)
    [\w.-]*["']?\s*[:=]\s*)("[^"]*"|'[^']*'|[^\s,;]+)
    """
)
_SECRET_TOKEN = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{16,}|"
    r"sk-[A-Za-z0-9_-]{12,}|AKIA[A-Z0-9]{16}|AIza[A-Za-z0-9_-]{30,})\b"
)
_PRIVATE_KEY = re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----", re.S)


def redact(
    value: Any, limit: int = 1000, *, multiline: bool = False, preserve_code: bool = False
) -> str | None:
    """Strip ANSI, private keys, bearer/JWT/known tokens and secret assignments, then truncate."""
    if not isinstance(value, str):
        return None
    text = _ANSI.sub("", value)
    text = _PRIVATE_KEY.sub("[private key omitted]", text)
    if not preserve_code:
        text = re.sub(r"```.*?(?:```|$)", "[code omitted]", text, flags=re.S)
    text = re.sub(r"(?i)\b(Bearer|Basic)\s+\S+", r"\1 [redacted]", text)
    text = re.sub(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b", "[redacted]", text)
    text = _SECRET_ASSIGNMENT.sub(r"\1[redacted]", text)
    text = _SECRET_TOKEN.sub("[redacted]", text)
    text = re.sub(r"(https?://)[^/\s@]+:[^/\s@]+@", r"\1[redacted]@", text)
    text = re.sub(
        r"(?i)([?&](?:sig|signature|access_token|api_key|key|token)=)[^&\s]+",
        r"\1[redacted]",
        text,
    )
    if not multiline:
        text = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return text[:limit] + ("…" if len(text) > limit else "")
