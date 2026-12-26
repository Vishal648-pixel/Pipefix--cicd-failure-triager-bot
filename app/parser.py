"""Log parser: extract the exact error blocks, never ship whole logs onward.

GitHub Actions logs are long and noisy. The parser strips timestamps/ANSI
codes, finds lines that look like errors, and keeps a small context window
around each one. Only that extract is stored, classified, or (optionally)
sent to a model — after secret redaction.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .redaction import redact

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s*")
_ERROR_HINT = re.compile(
    r"(?i)(##\[error\]|\berror\b|\bfailed\b|\bfailure\b|traceback|exception|"
    r"assertionerror|syntaxerror|nameerror|typeerror|importerror|"
    r"modulenotfounderror|npm err!|exit code [1-9]|cannot find|not found|"
    r"timed out|timeout|connection (?:reset|refused)|would reformat|"
    r"check failed|did you mean|unknown (?:key|option)|missing|invalid|"
    r"\b[efw]\d{3,4}\b|ts\d{4}|✗|×|FAILED|\bFAIL\b|"
    r"[-+] (?:expected|received)\b|\bexpected\b.+\bto (?:be|equal|contain)\b|❯)"
)


@dataclass
class ParsedLog:
    error_lines: list[str] = field(default_factory=list)
    extract: str = ""
    total_lines: int = 0

    @property
    def has_errors(self) -> bool:
        return bool(self.error_lines)


def clean_line(line: str) -> str:
    line = _ANSI.sub("", line)
    line = _TIMESTAMP.sub("", line)
    return line.replace("##[error]", "").strip()


def parse_log(raw: str, context: int = 2, max_lines: int = 80, max_chars: int = 8000) -> ParsedLog:
    """Extract error blocks (error line +/- context) from a raw CI log."""
    text = redact(raw or "")
    lines = [clean_line(line) for line in text.splitlines()]
    total = len(lines)

    keep: set[int] = set()
    error_idx: list[int] = []
    for i, line in enumerate(lines):
        if line and _ERROR_HINT.search(line):
            error_idx.append(i)
            for j in range(max(0, i - context), min(total, i + context + 1)):
                keep.add(j)

    if not error_idx:
        # No recognisable error: keep the tail, that is where CI usually dies.
        tail = [line for line in lines if line][-20:]
        extract = "\n".join(tail)[:max_chars]
        return ParsedLog(error_lines=[], extract=extract, total_lines=total)

    ordered = sorted(keep)
    blocks: list[str] = []
    previous: int | None = None
    for i in ordered:
        if previous is not None and i > previous + 1:
            blocks.append("  ...")
        if lines[i]:
            blocks.append(lines[i])
        previous = i

    if len(blocks) > max_lines:
        # Keep the head and the tail: the first error and the final
        # summary (e.g. Vitest FAIL + expected/received) both matter.
        half = max_lines // 2
        blocks = blocks[:half] + ["  ..."] + blocks[-half:]
    extract = "\n".join(blocks)[:max_chars]
    error_lines = [lines[i] for i in error_idx if lines[i]][:40]
    return ParsedLog(error_lines=error_lines, extract=extract, total_lines=total)
