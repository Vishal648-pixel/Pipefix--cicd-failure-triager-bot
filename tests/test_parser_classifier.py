import pytest

from app.classifier import classify
from app.models import Category
from app.parser import parse_log
from app.redaction import redact
from app.samples import LABELS, load_sample


@pytest.mark.parametrize("name", sorted(LABELS))
def test_each_sample_classifies_as_its_category(name):
    loaded = load_sample(name)
    assert loaded is not None
    log_text, _ = loaded
    diagnosis = classify(parse_log(log_text))
    assert diagnosis.category is Category(name), (
        f"{name}: got {diagnosis.category} via {diagnosis.matched_rules}"
    )
    assert 0.0 < diagnosis.confidence <= 0.97
    assert diagnosis.root_cause and diagnosis.suggested_fix


def test_parser_extracts_error_blocks_not_whole_log():
    noise = "\n".join(f"step output line {i} all good" for i in range(500))
    log = noise + "\nFAILED tests/test_x.py::test_y - AssertionError: assert 1 == 2\n" + noise
    parsed = parse_log(log)
    assert parsed.total_lines > 1000
    assert len(parsed.extract.splitlines()) <= 80
    assert any("AssertionError" in line for line in parsed.error_lines)
    assert "step output line 250" not in parsed.extract


def test_parser_strips_timestamps_and_ansi():
    log = "2026-12-24T10:00:00.0000000Z \x1b[31mError: boom failed\x1b[0m"
    parsed = parse_log(log)
    assert "2026-12-24" not in parsed.extract
    assert "\x1b" not in parsed.extract
    assert "boom" in parsed.extract


def test_parser_without_errors_keeps_tail():
    parsed = parse_log("\n".join(f"line {i}" for i in range(100)))
    assert parsed.error_lines == []
    assert "line 99" in parsed.extract


@pytest.mark.parametrize("secret", [
    "ghp_1234567890abcdefghijklmnopqrstuv",
    "github_pat_11ABCDEFG0aBcDeFgHiJkLmNoPqRsTuVwXyZ",
    "sk-1234567890abcdefghijklmnop",
    "AKIAIOSFODNN7EXAMPLE",
])
def test_redaction_masks_known_token_shapes(secret):
    assert secret not in redact(f"using token {secret} now")


def test_redaction_masks_assignments_bearer_and_url_credentials():
    text = ("password=hunter2 api_key: abc123 Authorization: Bearer xyz98765 "
            "clone https://user:p4ss@github.com/o/r.git")
    out = redact(text)
    for leaked in ["hunter2", "abc123", "xyz98765", "p4ss"]:
        assert leaked not in out
    assert "***REDACTED***" in out


def test_parser_redacts_before_extract():
    log = "Error: request failed with token=ghp_1234567890abcdefghijklmnopqrstuv"
    parsed = parse_log(log)
    assert "ghp_" not in parsed.extract
