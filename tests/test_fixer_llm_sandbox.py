import httpx

from app import llm as llm_module
from app.classifier import classify
from app.config import Settings
from app.fixer import plan_fix
from app.llm import (
    AnthropicProvider,
    LLMResult,
    build_provider,
    estimate_tokens,
    refine_with_llm,
)
from app.models import Category, Diagnosis
from app.parser import parse_log
from app.samples import load_sample
from app.sandbox import run_in_sandbox


def _diagnose(sample):
    log_text, sources = load_sample(sample)
    parsed = parse_log(log_text)
    return classify(parsed), parsed.extract, sources


def test_unused_import_patch_removes_the_line():
    diagnosis, extract, sources = _diagnose("lint_format")
    fix = plan_fix(diagnosis, extract, sources)
    assert fix is not None and fix.patch
    assert "-import os" in fix.patch
    assert "import os" not in fix.changed_files["app/main.py"]


def test_missing_stdlib_import_patch_adds_import():
    diagnosis, extract, sources = _diagnose("compile_type")
    assert diagnosis.confidence >= 0.75
    fix = plan_fix(diagnosis, extract, sources)
    assert fix is not None and fix.patch
    assert "+import os" in fix.patch
    assert fix.changed_files["app/worker.py"].startswith("import os\n")


def test_config_typo_patch_renames_key():
    diagnosis, extract, sources = _diagnose("config")
    fix = plan_fix(diagnosis, extract, sources)
    assert fix is not None and fix.patch
    assert "python-version" in fix.changed_files[".github/workflows/ci.yml"]
    assert "pythn-version" not in fix.changed_files[".github/workflows/ci.yml"]


def test_no_patch_below_confidence_threshold():
    low = Diagnosis(Category.LINT_FORMAT, 0.4, "maybe lint", "fix it")
    _, extract, sources = _diagnose("lint_format")
    assert plan_fix(low, extract, sources, confidence_threshold=0.75) is None


def test_no_patch_for_non_deterministic_categories():
    for sample in ["test_failure", "dependency", "flaky_network", "unknown"]:
        diagnosis, extract, sources = _diagnose(sample)
        assert plan_fix(diagnosis, extract, sources) is None, sample


def test_fix_described_when_source_unavailable():
    diagnosis, extract, _ = _diagnose("lint_format")
    fix = plan_fix(diagnosis, extract, {})
    assert fix is not None and fix.patch is None
    assert "unused import" in fix.description


class FakeProvider:
    name = "fake"

    def __init__(self, reply):
        self.reply = reply
        self.calls = 0

    def complete(self, prompt, max_output_tokens=500):
        self.calls += 1
        self.last_prompt = prompt
        assert "ghp_" not in prompt  # extract is redacted before any model call
        return self.reply


def test_llm_only_called_when_rules_unsure_if_always_off():
    settings = Settings(llm_provider="openai-compatible", llm_always=False)
    sure = Diagnosis(Category.TEST_FAILURE, 0.9, "tests failed", "fix")
    fake = FakeProvider("{}")
    assert refine_with_llm(sure, "extract", settings, fake) is sure
    assert fake.calls == 0


def test_llm_refines_low_confidence_and_caps_input():
    settings = Settings(llm_provider="openai-compatible", llm_max_input_chars=50)
    unsure = Diagnosis(Category.UNKNOWN, 0.2, "?", "?")
    fake = FakeProvider(
        '{"category":"dependency","confidence":0.8,'
        '"root_cause":"bad pin","suggested_fix":"fix the pin"}'
    )
    refined = refine_with_llm(unsure, "x" * 5000, settings, fake)
    assert refined.category is Category.DEPENDENCY
    assert refined.source == "fake"
    assert fake.calls == 1


def test_llm_failure_falls_back_to_rules():
    settings = Settings(llm_provider="gemini")
    unsure = Diagnosis(Category.UNKNOWN, 0.2, "?", "?")

    class Broken:
        name = "broken"

        def complete(self, prompt, max_output_tokens=500):
            raise RuntimeError("provider down")

    assert refine_with_llm(unsure, "extract", settings, Broken()) is unsure


def test_sandbox_disabled_by_default():
    result = run_in_sandbox({"a.py": "x = 1\n"}, ["python3", "-c", "pass"], enabled=False)
    assert result.ran is False and result.passed is None


def test_sandbox_runs_test_command_in_isolation():
    result = run_in_sandbox(
        {"a.py": "value = 41\n"},
        ["python3", "-c", "import a; assert a.value == 41"],
        enabled=True,
    )
    assert result.ran is True and result.passed is True


def test_sandbox_refuses_path_escape():
    result = run_in_sandbox({"../evil.py": "x"}, ["python3", "-c", "pass"], enabled=True)
    assert result.ran is False


def test_llm_records_actual_and_estimated_token_usage():
    settings = Settings(llm_provider="openai-compatible")
    unsure = Diagnosis(Category.UNKNOWN, 0.2, "?", "?")
    fake = FakeProvider(LLMResult(
        '{"category":"config","confidence":0.8,"root_cause":"typo","suggested_fix":"rename"}',
        input_tokens=321, output_tokens=45))
    refined = refine_with_llm(unsure, "unknown key error", settings, fake)
    assert refined.llm_input_tokens == 321
    assert refined.llm_output_tokens == 45
    assert refined.llm_estimated_tokens > 0


def test_llm_prompt_truncated_to_token_cap():
    settings = Settings(llm_provider="gemini", llm_max_tokens_per_run=1000,
                        llm_max_output_tokens=200, llm_max_input_chars=100_000)
    unsure = Diagnosis(Category.UNKNOWN, 0.2, "?", "?")
    fake = FakeProvider('{"category":"unknown","confidence":0.1,'
                        '"root_cause":"?","suggested_fix":"?"}')
    refine_with_llm(unsure, "x" * 100_000, settings, fake)
    assert estimate_tokens(fake.last_prompt) <= 800  # 1000 cap - 200 output reserve


def test_llm_retries_are_bounded():
    settings = Settings(llm_provider="gemini", llm_max_retries=2)
    unsure = Diagnosis(Category.UNKNOWN, 0.2, "?", "?")
    calls = {"n": 0}

    class Flaky:
        name = "flaky"

        def complete(self, prompt, max_output_tokens=500):
            calls["n"] += 1
            raise RuntimeError("transient")

    result = refine_with_llm(unsure, "extract", settings, Flaky())
    assert calls["n"] == 3  # 1 attempt + 2 retries, never more
    assert result.category is Category.UNKNOWN  # rules diagnosis kept


# --- Anthropic / Claude provider (mocked; no real API calls) ---

_ANTHROPIC_SETTINGS = Settings(
    llm_provider="anthropic",
    llm_model="claude-haiku-test-model",
    llm_api_key="test-key-not-real",
)


class _FakeAnthropicResponse:
    def __init__(self, payload=None, status_code=200):
        self._payload = payload or {}
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
            response = httpx.Response(self.status_code, request=request)
            raise httpx.HTTPStatusError(
                f"{self.status_code} error", request=request, response=response)

    def json(self):
        return self._payload


def _anthropic_payload(text):
    return {
        "content": [
            {"type": "text", "text": text},
            {"type": "tool_use", "id": "ignored", "name": "x", "input": {}},
        ],
        "usage": {"input_tokens": 412, "output_tokens": 63},
    }


def test_anthropic_provider_success_and_usage_parsing(monkeypatch):
    seen = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        seen.update(url=url, headers=headers, json=json, timeout=timeout)
        return _FakeAnthropicResponse(_anthropic_payload('{"category":"config"}'))

    monkeypatch.setattr(llm_module.httpx, "post", fake_post)
    provider = AnthropicProvider(_ANTHROPIC_SETTINGS)
    result = provider.complete("redacted extract", max_output_tokens=250)

    assert seen["url"] == "https://api.anthropic.com/v1/messages"
    assert seen["headers"]["x-api-key"] == "test-key-not-real"
    assert seen["headers"]["anthropic-version"] == "2023-06-01"
    assert seen["json"]["model"] == "claude-haiku-test-model"
    assert seen["json"]["max_tokens"] == 250
    assert seen["json"]["messages"] == [{"role": "user", "content": "redacted extract"}]
    assert result.text == '{"category":"config"}'  # non-text blocks ignored
    assert result.input_tokens == 412
    assert result.output_tokens == 63


def test_anthropic_provider_alias_and_base_url_override():
    settings = Settings(llm_provider="claude", llm_base_url="https://proxy.example/",
                        llm_model="some-haiku-id", llm_api_key="k")
    provider = build_provider(settings)
    assert isinstance(provider, AnthropicProvider)
    assert provider.name == "anthropic"
    assert provider.base == "https://proxy.example"
    assert provider.model == "some-haiku-id"


def test_anthropic_error_retries_bounded_and_falls_back(monkeypatch):
    calls = {"n": 0}

    def fake_post(url, headers=None, json=None, timeout=None):
        calls["n"] += 1
        return _FakeAnthropicResponse(status_code=500)

    monkeypatch.setattr(llm_module.httpx, "post", fake_post)
    settings = Settings(llm_provider="anthropic", llm_model="m",
                        llm_api_key="k", llm_max_retries=1)
    unsure = Diagnosis(Category.UNKNOWN, 0.2, "?", "?")
    result = refine_with_llm(unsure, "extract", settings)
    assert calls["n"] == 2  # 1 attempt + 1 retry, same cap as other providers
    assert result.category is Category.UNKNOWN  # rules diagnosis kept
    assert result.llm_estimated_tokens > 0


def test_anthropic_transient_error_then_success_records_usage(monkeypatch):
    calls = {"n": 0}
    reply = ('{"category":"dependency","confidence":0.85,'
             '"root_cause":"bad pin","suggested_fix":"fix the pin"}')

    def fake_post(url, headers=None, json=None, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return _FakeAnthropicResponse(status_code=529)
        return _FakeAnthropicResponse(_anthropic_payload(reply))

    monkeypatch.setattr(llm_module.httpx, "post", fake_post)
    settings = Settings(llm_provider="anthropic", llm_model="m",
                        llm_api_key="k", llm_max_retries=1)
    unsure = Diagnosis(Category.UNKNOWN, 0.2, "?", "?")
    refined = refine_with_llm(unsure, "unknown import error", settings)
    assert calls["n"] == 2
    assert refined.category is Category.DEPENDENCY
    assert refined.source == "anthropic"
    assert refined.llm_input_tokens == 412
    assert refined.llm_output_tokens == 63
    assert refined.llm_estimated_tokens > 0


def test_llm_always_calls_model_for_high_confidence_diagnosis():
    settings = Settings(llm_provider="openai-compatible")  # LLM_ALWAYS default
    assert settings.llm_always is True
    sure = Diagnosis(Category.TEST_FAILURE, 0.9, "tests failed", "fix")
    fake = FakeProvider(
        '{"category":"test_failure","confidence":0.8,'
        '"root_cause":"AI: assertion mismatch in login test",'
        '"suggested_fix":"AI: update the expected status"}')
    refined = refine_with_llm(sure, "extract", settings, fake)
    assert fake.calls == 1
    assert refined.source == "fake"
    assert refined.root_cause.startswith("AI:")
    assert refined.confidence == 0.9  # never below the rules confidence
