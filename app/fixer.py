"""Safe auto-fix planner — deterministic categories only.

A patch is produced only when ALL of these hold:
1. confidence >= PATCH_CONFIDENCE_THRESHOLD (default 0.75),
2. the category is one of the deterministic ones below,
3. the source file content is available and the edit is mechanical.

Everything else is diagnose-only. Even a produced patch only becomes a PR
for a human to review and merge — the bot never merges.
"""
from __future__ import annotations

import difflib
import re

from .models import Category, Diagnosis, FixPlan

# Stdlib modules we are willing to auto-import on a NameError.
_STDLIB_AUTO_IMPORT = {
    "os", "sys", "json", "re", "math", "time", "random", "pathlib",
    "collections", "itertools", "functools", "datetime", "typing",
}

_F401 = re.compile(r"([\w./\-]+\.py):(\d+)(?::\d+)?:?\s*F401\s+`?([\w.]+)`?\s+imported but unused")
_NAME_ERROR = re.compile(r"NameError: name '(\w+)' is not defined")
_FILE_LINE = re.compile(r'File "([^"]+)", line \d+')
_CONFIG_TYPO = re.compile(r"unknown (?:key|option) '([^']+)'.*?did you mean '([^']+)'", re.IGNORECASE | re.DOTALL)
_YAML_PATH = re.compile(r"([\w./\-]+\.ya?ml)")


def _diff(path: str, before: str, after: str) -> str:
    return "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
    )


def _fix_unused_import(extract: str, sources: dict[str, str]) -> FixPlan | None:
    match = _F401.search(extract)
    if not match:
        return None
    path, line_no, name = match.group(1), int(match.group(2)), match.group(3)
    content = sources.get(path) or next(
        (v for k, v in sources.items() if k.endswith(path) or path.endswith(k)), None
    )
    if content is None:
        return FixPlan(Category.LINT_FORMAT,
                       f"Remove the unused import `{name}` from {path}:{line_no} "
                       "(source not available to the bot, so no patch was generated).")
    lines = content.splitlines(keepends=True)
    if not (1 <= line_no <= len(lines)) or "import" not in lines[line_no - 1]:
        return None
    after = "".join(line for i, line in enumerate(lines, 1) if i != line_no)
    key = path if path in sources else next(k for k in sources if sources[k] is content)
    return FixPlan(Category.LINT_FORMAT,
                   f"Remove unused import `{name}` from {key}:{line_no}.",
                   patch=_diff(key, content, after), changed_files={key: after})


def _fix_formatting(sources: dict[str, str]) -> FixPlan | None:
    changed: dict[str, str] = {}
    patches: list[str] = []
    for path, content in sources.items():
        fixed = "\n".join(line.rstrip() for line in content.splitlines())
        if fixed and not fixed.endswith("\n"):
            fixed += "\n"
        if fixed != content:
            changed[path] = fixed
            patches.append(_diff(path, content, fixed))
    if not changed:
        return None
    return FixPlan(Category.LINT_FORMAT,
                   "Strip trailing whitespace and ensure a final newline in: "
                   + ", ".join(sorted(changed)) + ".",
                   patch="".join(patches), changed_files=changed)


def _fix_missing_import(extract: str, sources: dict[str, str]) -> FixPlan | None:
    match = _NAME_ERROR.search(extract)
    if not match or match.group(1) not in _STDLIB_AUTO_IMPORT:
        return None
    name = match.group(1)
    file_match = _FILE_LINE.search(extract)
    candidates = [file_match.group(1)] if file_match else []
    candidates += [p for p in sources if p.endswith(".py")]
    for path in candidates:
        content = sources.get(path) or next(
            (v for k, v in sources.items() if path.endswith(k) or k.endswith(path)), None
        )
        if content is None or re.search(rf"^\s*(import {name}\b|from {name} import)", content, re.M):
            continue
        key = path if path in sources else next(k for k in sources if sources[k] is content)
        after = f"import {name}\n" + content
        return FixPlan(Category.COMPILE_TYPE,
                       f"Add missing `import {name}` to {key}.",
                       patch=_diff(key, content, after), changed_files={key: after})
    return FixPlan(Category.COMPILE_TYPE,
                   f"Add `import {name}` to the failing file "
                   "(source not available to the bot, so no patch was generated).")


def _fix_config_typo(extract: str, sources: dict[str, str]) -> FixPlan | None:
    match = _CONFIG_TYPO.search(extract)
    if not match:
        return None
    wrong, right = match.group(1), match.group(2)
    yaml_match = _YAML_PATH.search(extract)
    candidates = [yaml_match.group(1)] if yaml_match else []
    candidates += [p for p in sources if p.endswith((".yml", ".yaml"))]
    for path in candidates:
        content = sources.get(path) or next(
            (v for k, v in sources.items() if path.endswith(k) or k.endswith(path)), None
        )
        if content is None or wrong not in content:
            continue
        key = path if path in sources else next(k for k in sources if sources[k] is content)
        after = content.replace(wrong, right, 1)
        return FixPlan(Category.CONFIG,
                       f"Rename unknown config key `{wrong}` to `{right}` in {key}.",
                       patch=_diff(key, content, after), changed_files={key: after})
    return FixPlan(Category.CONFIG,
                   f"Rename unknown config key `{wrong}` to `{right}` "
                   "(source not available to the bot, so no patch was generated).")


def plan_fix(
    diagnosis: Diagnosis,
    extract: str,
    sources: dict[str, str] | None,
    confidence_threshold: float = 0.75,
) -> FixPlan | None:
    """Return a FixPlan, or None for diagnose-only. The confidence gate is
    checked first — below it, no patch is ever proposed."""
    if diagnosis.confidence < confidence_threshold:
        return None
    sources = sources or {}
    if diagnosis.category is Category.LINT_FORMAT:
        return _fix_unused_import(extract, sources) or _fix_formatting(sources)
    if diagnosis.category is Category.COMPILE_TYPE:
        return _fix_missing_import(extract, sources)
    if diagnosis.category is Category.CONFIG:
        return _fix_config_typo(extract, sources)
    return None  # test/dependency/flaky/unknown: diagnose only in V1
