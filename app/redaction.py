"""Secret redaction. Runs on every log before storage or any model call."""
from __future__ import annotations

import re

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "***REDACTED***"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"), "***REDACTED***"),
    (re.compile(r"sk-(?:ant-)?[A-Za-z0-9_\-]{16,}"), "***REDACTED***"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "***REDACTED***"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{8,}"), r"\1***REDACTED***"),
    (
        re.compile(
            r"(?i)\b(password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key)"
            r"(\s*[:=]\s*)(\S+)"
        ),
        r"\1\2***REDACTED***",
    ),
    # credentials embedded in URLs: https://user:pass@host
    (re.compile(r"(https?://)[^/@\s:]+:[^/@\s]+@"), r"\1***REDACTED***@"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
     "***REDACTED PRIVATE KEY***"),
]


def redact(text: str) -> str:
    """Return text with anything that looks like a secret masked."""
    if not text:
        return text
    out = text
    for pattern, replacement in _PATTERNS:
        out = pattern.sub(replacement, out)
    return out
