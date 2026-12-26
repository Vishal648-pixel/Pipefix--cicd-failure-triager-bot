"""Auto-fix generation for the YAML /api/report path.

Scope (agreed with Vishal, 2026-12-24):
- Auto-fix + PR: lint/unused import/formatting, compile errors (missing
  import, typo, small syntax), dependency issues (missing package,
  version, lockfile), small config typo.
- Coding errors (test failure / logic): NO code change, diagnosis only,
  with an English Telegram message saying it is a coding-related error.
- Low confidence: diagnosis only. One attempt, single file only
  (multi-file fixes are diagnosis-only in this version), a human always
  reviews and merges the PR — the bot never touches main.

The bot never gets a personal GitHub token: it only returns the corrected
file content (base64) to the workflow, and the workflow itself creates
the autofix/... branch and PR with the temporary GITHUB_TOKEN.

Fix generation order: deterministic mechanical fixes first (existing
app/fixer.py, zero AI tokens), then one capped LLM call for the rest.
Every candidate fix is validated before it is returned: path safety,
size caps, diff-size caps, no secret-looking content, and syntax checks
for Python/JSON.
"""
from __future__ import annotations

import base64
import difflib
import json
from typing import Any

from .config import Settings
from .fixer import plan_fix
from .llm import LLMProvider, NoneProvider, build_provider, estimate_tokens
from .models import Category, Diagnosis
from .redaction import redact

FIXABLE_CATEGORIES = {
    Category.LINT_FORMAT,
    Category.COMPILE_TYPE,
    Category.DEPENDENCY,
    Category.CONFIG,
}
CODING_CATEGORIES = {Category.TEST_FAILURE}

# Never auto-fix these, even if a workflow sends them as the source file.
_FORBIDDEN_BASENAMES = {".env", "credentials", "id_rsa", "id_ed25519"}
_FORBIDDEN_SUFFIXES = (".pem", ".key", ".p12", ".pfx")

_FIX_PROMPT = """You are fixing one small CI failure in a single file.
Reply with ONLY a JSON object, in English:
{{"fixable": true or false, "confidence": number 0-1,
 "description": "one short English sentence describing the fix",
 "corrected_content": "the full corrected file content"}}

Rules:
- Make the smallest possible change that fixes the error below.
- Only fix mechanical problems: lint/format, unused or missing import,
  typo, small syntax error, missing/wrong dependency entry in a manifest
  (e.g. package.json), or a small config typo.
- Do NOT change program logic, tests, or behaviour. If the error needs a
  logic change, or you are not sure, reply fixable=false.
- Keep every other line exactly as it is. Never add secrets or keys.

Failure category: {category}
Problem: {root_cause}
Error extract:
{extract}

File: {path}
Current content:
{content}
"""


def _result(diagnosis: Diagnosis, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "fixable": False,
        "category": diagnosis.category.value,
        "confidence": diagnosis.confidence,
        "file": None,
        "content_b64": None,
        "description": "",
        "patch": None,
        "reason": "",
        "message": "",
        "llm_input_tokens": 0,
        "llm_output_tokens": 0,
        "llm_estimated_tokens": 0,
    }
    base.update(overrides)
    return base


def _changed_lines(before: str, after: str) -> int:
    diff = difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="")
    return sum(1 for line in diff
               if (line.startswith(("+", "-"))
                   and not line.startswith(("+++", "---"))))


def _validate_fix(path: str, before: str, after: str, settings: Settings,
                  *, deterministic: bool = False) -> str:
    """Return "" if the fix is safe to return, else the rejection reason."""
    if not after.strip():
        return "corrected content is empty"
    if after == before:
        return "corrected content is identical to the original"
    if len(after) > max(len(before) * 1.5, len(before) + 2000):
        return "corrected content grew too much"
    if len(before) > 200 and len(after) < len(before) * 0.5:
        return "corrected content deletes most of the file"
    if redact(after) != after:
        return "corrected content contains secret-looking text"
    changed = _changed_lines(before, after)
    if deterministic:
        # Mechanical edits (e.g. trailing-whitespace cleanup) may touch
        # many lines but change nothing semantically; still cap them.
        if changed > 200:
            return f"diff too large ({changed} changed lines)"
    else:
        total_lines = max(1, len(before.splitlines()))
        if changed > settings.autofix_max_changed_lines:
            return f"diff too large ({changed} changed lines)"
        if changed > max(12, int(total_lines * 0.3)):
            return f"diff touches too much of the file ({changed} lines)"
    if path.endswith(".py"):
        try:
            compile(after, path, "exec")
        except SyntaxError:
            return "corrected Python does not compile"
    if path.endswith(".json"):
        try:
            json.loads(after)
        except ValueError:
            return "corrected JSON does not parse"
    return ""


def _path_problem(path: str) -> str:
    clean = (path or "").strip().replace("\\", "/")
    if not clean:
        return "source path is empty"
    if clean.startswith("/") or ".." in clean.split("/"):
        return "source path must be a relative path inside the repo"
    basename = clean.rsplit("/", 1)[-1].lower()
    if basename in _FORBIDDEN_BASENAMES or basename.startswith(".env"):
        return "refusing to auto-fix a secrets/env file"
    if basename.endswith(_FORBIDDEN_SUFFIXES):
        return "refusing to auto-fix a key/certificate file"
    return ""


def _llm_fix(diagnosis: Diagnosis, extract: str, path: str, content: str,
             settings: Settings, provider: LLMProvider | None) -> dict[str, Any]:
    if diagnosis.confidence < settings.autofix_confidence_threshold:
        return _result(
            diagnosis, reason="low_confidence",
            message=(f"Auto-fix not attempted: diagnosis confidence "
                     f"{diagnosis.confidence:.0%} is below the "
                     f"{settings.autofix_confidence_threshold:.0%} threshold."))
    provider = provider or build_provider(settings)
    if isinstance(provider, NoneProvider):
        return _result(
            diagnosis, reason="no_model_configured",
            message="Auto-fix not attempted: no AI model is configured on the bot.")
    if redact(content) != content:
        return _result(
            diagnosis, reason="source_contains_secret",
            message="Auto-fix not attempted: the source file contains secret-looking text.")
    prompt = _FIX_PROMPT.format(
        category=diagnosis.category.value,
        root_cause=diagnosis.root_cause[:300],
        extract=extract[:3000],
        path=path,
        content=content,
    )
    try:
        raw = provider.complete(
            prompt, max_output_tokens=settings.autofix_max_output_tokens)
    except Exception:
        return _result(diagnosis, reason="model_error",
                       message="Auto-fix not attempted: the AI model call failed.")
    text = raw.text if hasattr(raw, "text") else str(raw)
    tokens = {
        "llm_input_tokens": int(getattr(raw, "input_tokens", 0) or 0),
        "llm_output_tokens": int(getattr(raw, "output_tokens", 0) or 0),
        "llm_estimated_tokens": estimate_tokens(prompt) + estimate_tokens(text),
    }
    try:
        data = json.loads(text)
        confidence = max(0.0, min(0.99, float(data.get("confidence", 0))))
        corrected = data.get("corrected_content")
    except Exception:
        return _result(diagnosis, reason="model_bad_reply",
                       message="Auto-fix not attempted: the AI model reply was not usable.",
                       **tokens)
    if not data.get("fixable") or not isinstance(corrected, str):
        return _result(
            diagnosis, reason="model_not_fixable", confidence=confidence,
            message="Auto-fix not attempted: the AI model could not fix this safely.",
            **tokens)
    if confidence < settings.autofix_confidence_threshold:
        return _result(
            diagnosis, reason="low_confidence", confidence=confidence,
            message=(f"Auto-fix not attempted: fix confidence {confidence:.0%} "
                     f"is below the {settings.autofix_confidence_threshold:.0%} threshold."),
            **tokens)
    problem = _validate_fix(path, content, corrected, settings)
    if problem:
        return _result(diagnosis, reason="fix_rejected", confidence=confidence,
                       message=f"Auto-fix not attempted: {problem}.", **tokens)
    description = str(data.get("description") or "Automated small fix.")[:200]
    patch = "".join(difflib.unified_diff(
        content.splitlines(keepends=True), corrected.splitlines(keepends=True),
        fromfile=f"a/{path}", tofile=f"b/{path}"))
    return _result(
        diagnosis, fixable=True, confidence=confidence, file=path,
        content_b64=base64.b64encode(corrected.encode()).decode(),
        description=description, patch=patch, reason="llm_fix",
        message="Fix ready. The workflow will open an auto-fix PR for your review.",
        **tokens)


def build_autofix(
    diagnosis: Diagnosis,
    extract: str,
    source_path: str,
    source_content: str,
    settings: Settings,
    provider: LLMProvider | None = None,
) -> dict[str, Any]:
    """Decide + generate a single-file auto-fix, or explain why not.

    The returned dict is safe to send back to the workflow: it contains
    the corrected file (base64) only when fixable is true."""
    if diagnosis.category in CODING_CATEGORIES:
        return _result(
            diagnosis, reason="coding_related",
            message=("This is a coding-related error, so no auto-fix was "
                     "attempted. Please fix the code manually."))
    if diagnosis.category not in FIXABLE_CATEGORIES:
        return _result(
            diagnosis, reason="category_not_fixable",
            message=(f"Auto-fix not attempted: {diagnosis.category.value.replace('_', ' ')} "
                     "failures are diagnosis-only."))
    if not source_path or not source_content:
        return _result(
            diagnosis, reason="source_not_provided",
            message=("Auto-fix not attempted: the source file was not "
                     "provided by the workflow."))
    problem = _path_problem(source_path)
    if problem:
        return _result(diagnosis, reason="unsafe_path",
                       message=f"Auto-fix not attempted: {problem}.")
    path = source_path.strip().replace("\\", "/").lstrip("./")
    if len(source_content) > settings.autofix_max_source_chars:
        return _result(
            diagnosis, reason="source_too_large",
            message=(f"Auto-fix not attempted: {path} is larger than the "
                     f"{settings.autofix_max_source_chars}-character limit."))

    # 1) Deterministic mechanical fixes first — zero AI tokens.
    plan = plan_fix(diagnosis, extract, {path: source_content},
                    confidence_threshold=0.0)
    if plan is not None and plan.patch and len(plan.changed_files) == 1:
        changed_path, corrected = next(iter(plan.changed_files.items()))
        if changed_path == path:
            problem = _validate_fix(path, source_content, corrected, settings,
                                    deterministic=True)
            if not problem:
                return _result(
                    diagnosis, fixable=True, confidence=0.95, file=path,
                    content_b64=base64.b64encode(corrected.encode()).decode(),
                    description=plan.description, patch=plan.patch,
                    reason="deterministic_fix",
                    message=("Fix ready. The workflow will open an auto-fix "
                             "PR for your review."))

    # 2) One capped LLM call for compile/dependency/config/lint cases the
    #    deterministic fixer does not cover.
    return _llm_fix(diagnosis, extract, path, source_content, settings, provider)

