"""Rules-first classifier.

Deterministic regex rules run first and handle the common CI failures with
no model, no key and no cost. Each rule that fires adds evidence; confidence
comes from how many independent signals agree. Only low-confidence results
are eligible for the optional model adapter (see llm.py).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .models import Category, Diagnosis
from .parser import ParsedLog


@dataclass(frozen=True)
class Rule:
    name: str
    category: Category
    pattern: re.Pattern[str]
    weight: float
    root_cause: str
    suggested_fix: str


def _r(name, category, pattern, weight, root_cause, suggested_fix) -> Rule:
    return Rule(name, category, re.compile(pattern, re.IGNORECASE), weight, root_cause, suggested_fix)


RULES: list[Rule] = [
    # --- lint / format -------------------------------------------------
    _r("ruff-unused-import", Category.LINT_FORMAT, r"\bF401\b.*imported but unused", 0.55,
       "An imported name is never used (ruff/flake8 F401).",
       "Remove the unused import, or use the name. Safe to auto-fix."),
    _r("lint-code", Category.LINT_FORMAT, r":\d+:\d+:\s*[EWF]\d{3,4}\b", 0.45,
       "The linter reported style/correctness violations with file:line locations.",
       "Run the linter locally with --fix for the auto-fixable codes, then fix the rest by hand."),
    _r("prettier-check", Category.LINT_FORMAT, r"prettier.*(check failed|code style issues)|would reformat", 0.55,
       "Files are not formatted the way the formatter (Prettier/Black) expects.",
       "Run the formatter and commit the result. Safe to auto-fix."),
    _r("eslint", Category.LINT_FORMAT, r"eslint|✖ \d+ problems?", 0.45,
       "ESLint reported problems in the JavaScript/TypeScript code.",
       "Run `npx eslint . --fix` locally; fix any remaining rules by hand."),
    # --- compile / type ------------------------------------------------
    _r("python-syntax", Category.COMPILE_TYPE, r"SyntaxError|IndentationError", 0.6,
       "Python could not parse a file — a syntax or indentation error.",
       "Open the file at the reported line; the caret points at the invalid token."),
    _r("python-name", Category.COMPILE_TYPE, r"NameError: name '(\w+)' is not defined", 0.6,
       "Code uses a name that was never imported or defined (NameError).",
       "Import or define the missing name. A missing stdlib import is safe to auto-fix."),
    _r("python-import", Category.COMPILE_TYPE, r"ImportError: cannot import name|ModuleNotFoundError", 0.5,
       "An import failed: the module is missing or does not export that name.",
       "Check the module name/path and that the dependency is installed in CI."),
    _r("typescript", Category.COMPILE_TYPE, r"error TS\d{4}:|Cannot find name '\w+'", 0.55,
       "TypeScript compilation failed with type/name errors.",
       "Fix the type error at the reported location; check imports and type definitions."),
    _r("compile-generic", Category.COMPILE_TYPE, r"compilation failed|build failed with \d+ errors?|cannot find symbol", 0.45,
       "The build/compile step failed.",
       "Read the first compiler error — later ones are usually fallout from it."),
    # --- test failure --------------------------------------------------
    _r("pytest-failed", Category.TEST_FAILURE, r"FAILED\s+\S+::\S+|={3,}.*\d+ failed", 0.6,
       "One or more pytest tests failed.",
       "Run the named test locally; compare expected vs actual in the assertion diff."),
    _r("assertion", Category.TEST_FAILURE, r"AssertionError|assert .+ == .+", 0.5,
       "A test assertion did not hold — actual output differs from expected.",
       "Check whether the code or the test expectation is wrong before changing either."),
    _r("jest-failed", Category.TEST_FAILURE, r"Test Suites:.*\d+ failed|FAIL\s+\S+\.test\.", 0.55,
       "One or more Jest/Vitest test suites failed.",
       "Run the failing suite locally and read the first failure (expected vs received)."),
    _r("vitest-assertion", Category.TEST_FAILURE,
       r"AssertionError: expected .+ to (?:be|equal|contain)|[-+] Expected|[-+] Received", 0.55,
       "A Vitest/Jest assertion failed — received value differs from expected.",
       "Compare expected vs received in the failure block; check code vs test expectation."),
    # --- dependency ----------------------------------------------------
    _r("pip-no-version", Category.DEPENDENCY,
       r"Could not find a version that satisfies|No matching distribution found", 0.65,
       "pip could not find the requested package/version — it may not exist, "
       "need a different Python version, or the pin is wrong.",
       "Check the package name and version pin; verify it exists for this Python version."),
    _r("npm-not-found", Category.DEPENDENCY, r"npm ERR! 404|is not in this registry|ETARGET|No matching version found", 0.65,
       "npm could not find the requested package/version in the registry.",
       "Check the package name/version in package.json; the version may not exist."),
    _r("bun-not-found", Category.DEPENDENCY,
       r"error: (?:package|.*not found)|Failed to resolve|Cannot find module '[^./]",
       0.55,
       "A package could not be found/resolved during install or build.",
       "Check the package name/version in package.json; add the missing dependency."),
    _r("lockfile", Category.DEPENDENCY, r"lock ?file.*(out of date|not up to date)|frozen-lockfile", 0.5,
       "The lockfile does not match the manifest, and CI installs with a frozen lockfile.",
       "Regenerate the lockfile locally and commit it."),
    # --- config --------------------------------------------------------
    _r("missing-input", Category.CONFIG, r"Input required and not supplied|missing required (?:input|secret|env)", 0.6,
       "The workflow/action is missing a required input, secret or environment variable.",
       "Add the missing value in the workflow YAML or in repo Settings > Secrets."),
    _r("yaml-parse", Category.CONFIG, r"yaml.*(parse|mapping values are not allowed)|invalid workflow file", 0.6,
       "The workflow YAML could not be parsed — usually indentation or a typo'd key.",
       "Validate the YAML and compare keys against the GitHub Actions schema."),
    _r("unknown-key", Category.CONFIG, r"unknown (?:key|option) '([^']+)'(?:.*did you mean '([^']+)')?", 0.65,
       "A configuration key is not recognised — likely a typo.",
       "Rename the key to the suggested correct spelling. Safe to auto-fix."),
    _r("permission", Category.CONFIG, r"permission denied|Resource not accessible by integration|403.*forbidden", 0.45,
       "The job lacks permission for what it tried to do (token scope or file permissions).",
       "Check the workflow `permissions:` block and the token scopes."),
    # --- flaky / network ----------------------------------------------
    _r("network-timeout", Category.FLAKY_NETWORK,
       r"ETIMEDOUT|ECONNRESET|connection (?:reset|refused|timed out)|network is unreachable|temporary failure in name resolution", 0.6,
       "A network call failed transiently (timeout/reset/DNS) — classic flaky infrastructure.",
       "Re-run the job. If it repeats, add retries/timeouts around the network call."),
    _r("http-5xx", Category.FLAKY_NETWORK, r"\b50[234]\b.*(bad gateway|service unavailable|gateway time-?out)|rate limit.*exceeded", 0.5,
       "An upstream service returned a 5xx or rate-limit response.",
       "Re-run later; add backoff/retry for rate limits."),
    _r("flaky-word", Category.FLAKY_NETWORK, r"\bflaky\b|test timed out|operation was canceled", 0.4,
       "The failure looks timing/flakiness related rather than a code defect.",
       "Re-run once to confirm flakiness, then quarantine or stabilise the test."),
]


def classify(parsed: ParsedLog) -> Diagnosis:
    """Classify a parsed log with rules. Deterministic and key-free."""
    text = parsed.extract
    scores: dict[Category, float] = {}
    matched: list[Rule] = []
    for rule in RULES:
        if rule.pattern.search(text):
            matched.append(rule)
            scores[rule.category] = scores.get(rule.category, 0.0) + rule.weight

    if not matched:
        return Diagnosis(
            category=Category.UNKNOWN,
            confidence=0.2,
            root_cause="No known failure pattern matched the error extract.",
            suggested_fix="Read the error extract manually; if this recurs, add a rule for it.",
            error_lines=parsed.error_lines,
            matched_rules=[],
        )

    best_category = max(scores, key=lambda c: scores[c])
    best_rules = [r for r in matched if r.category is best_category]
    # Confidence: strongest signal dominates, extra agreeing signals add a
    # little, capped below 1.0 because rules can still be wrong.
    top = max(r.weight for r in best_rules)
    extra = sum(r.weight for r in best_rules) - top
    confidence = min(0.97, top + 0.35 * extra + 0.15)

    lead = best_rules[0]
    return Diagnosis(
        category=best_category,
        confidence=round(confidence, 3),
        root_cause=lead.root_cause,
        suggested_fix=lead.suggested_fix,
        error_lines=parsed.error_lines,
        matched_rules=[r.name for r in matched],
    )
