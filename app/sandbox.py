"""Isolated sandbox for applying a proposed fix and running a test command.

Off by default (ENABLE_SANDBOX_FIX). Even when on: files are written only
inside a fresh temp directory, paths may not escape it, and the test command
runs without a shell with a hard timeout.
"""
from __future__ import annotations

import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path


@dataclass
class SandboxResult:
    ran: bool
    passed: bool | None
    output: str


def run_in_sandbox(
    changed_files: dict[str, str],
    test_command: list[str] | None,
    enabled: bool,
    timeout_seconds: int = 60,
) -> SandboxResult:
    if not enabled:
        return SandboxResult(ran=False, passed=None,
                             output="Sandbox disabled (ENABLE_SANDBOX_FIX=false); patch not executed.")
    if not test_command:
        return SandboxResult(ran=False, passed=None, output="No test command configured.")
    with tempfile.TemporaryDirectory(prefix="triager-sandbox-") as tmp:
        root = Path(tmp).resolve()
        for rel_path, content in changed_files.items():
            target = (root / rel_path).resolve()
            if root not in target.parents and target != root:
                return SandboxResult(ran=False, passed=None,
                                     output=f"Refused path outside sandbox: {rel_path}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        try:
            proc = subprocess.run(
                test_command, cwd=root, capture_output=True, text=True,
                timeout=timeout_seconds, shell=False,
            )
        except subprocess.TimeoutExpired:
            return SandboxResult(ran=True, passed=False,
                                 output=f"Test command timed out after {timeout_seconds}s.")
        output = (proc.stdout + proc.stderr)[-4000:]
        return SandboxResult(ran=True, passed=proc.returncode == 0, output=output)
