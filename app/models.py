"""Shared data shapes for the triager pipeline."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class Category(str, Enum):
    LINT_FORMAT = "lint_format"
    COMPILE_TYPE = "compile_type"
    TEST_FAILURE = "test_failure"
    DEPENDENCY = "dependency"
    CONFIG = "config"
    FLAKY_NETWORK = "flaky_network"
    UNKNOWN = "unknown"


@dataclass
class Diagnosis:
    category: Category
    confidence: float  # 0.0 - 1.0
    root_cause: str
    suggested_fix: str
    error_lines: list[str] = field(default_factory=list)
    matched_rules: list[str] = field(default_factory=list)
    source: str = "rules"  # "rules" or the model provider that refined it
    # Token accounting for the optional model call (0 when rules handled it).
    llm_input_tokens: int = 0      # actual, if the provider reports usage
    llm_output_tokens: int = 0     # actual, if the provider reports usage
    llm_estimated_tokens: int = 0  # chars/4 estimate, always recorded on a call

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["category"] = self.category.value
        return data


@dataclass
class FixPlan:
    """A proposed safe fix. `patch` is a unified diff, or None if the fix
    could only be described (e.g. source file content was not available)."""

    category: Category
    description: str
    patch: str | None = None
    changed_files: dict[str, str] = field(default_factory=dict)
    safe: bool = True

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["category"] = self.category.value
        return data
