"""CLI: triage a local log file and print the diagnosis.

Usage:
    python -m app.cli demo/sample_logs/test_failure.log
    python -m app.cli path/to/ci.log --json
    python -m app.cli demo/sample_logs/lint_format.log --source app/main.py=path/to/main.py
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .classifier import classify
from .config import Settings
from .fixer import plan_fix
from .llm import refine_with_llm
from .parser import parse_log


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="triager", description="Triage a CI failure log.")
    parser.add_argument("log_file", help="Path to the CI log file ('-' for stdin)")
    parser.add_argument("--json", action="store_true", help="Print JSON instead of text")
    parser.add_argument(
        "--source", action="append", default=[], metavar="REPO_PATH=LOCAL_PATH",
        help="Source file content for safe-fix patch generation (repeatable)",
    )
    args = parser.parse_args(argv)

    if args.log_file == "-":
        log_text = sys.stdin.read()
    else:
        path = Path(args.log_file)
        if not path.exists():
            print(f"Log file not found: {path}", file=sys.stderr)
            return 2
        log_text = path.read_text(encoding="utf-8", errors="replace")

    sources: dict[str, str] = {}
    for item in args.source:
        if "=" not in item:
            print(f"--source must be REPO_PATH=LOCAL_PATH, got: {item}", file=sys.stderr)
            return 2
        repo_path, local_path = item.split("=", 1)
        sources[repo_path] = Path(local_path).read_text(encoding="utf-8")

    settings = Settings.from_env()
    parsed = parse_log(log_text)
    diagnosis = refine_with_llm(classify(parsed), parsed.extract, settings)
    fix = plan_fix(diagnosis, parsed.extract, sources,
                   confidence_threshold=settings.patch_confidence_threshold)

    if args.json:
        print(json.dumps({
            "diagnosis": diagnosis.to_dict(),
            "fix_plan": fix.to_dict() if fix else None,
            "extract": parsed.extract,
        }, indent=2))
        return 0

    print(f"Category:      {diagnosis.category.value} (confidence {diagnosis.confidence:.0%}, via {diagnosis.source})")
    print(f"Root cause:    {diagnosis.root_cause}")
    print(f"Suggested fix: {diagnosis.suggested_fix}")
    print("\nExact error lines:")
    for line in diagnosis.error_lines or ["(none extracted)"]:
        print(f"  {line}")
    if fix:
        print(f"\nSafe-fix plan: {fix.description}")
        if fix.patch:
            print(fix.patch)
    else:
        print("\nSafe-fix plan: none (diagnose only — category or confidence gate).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
