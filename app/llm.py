"""Model adapter — AI diagnosis on every failure by default.

With LLM_ALWAYS=true (default) and a real provider configured, every
triaged failure gets one capped model call. LLM_PROVIDER=none still works
with rules only (zero keys, zero cost) until a provider is plugged in. If Vishal later plugs in a key he already has, it goes in .env only
— never in code, never pasted in chat. Supported providers:

- "ollama":             local/EC2 Ollama, POST {base}/api/generate
- "openai-compatible":  any OpenAI-style API (OpenAI, DeepSeek, Groq,
                        OpenRouter, Gemini's OpenAI-compatible endpoint…)
                        POST {base}/chat/completions with a Bearer key
- "gemini":             Google Gemini native API (AI Studio key),
                        POST {base}/v1beta/models/{model}:generateContent
- "anthropic" (alias "claude"): Anthropic Messages API (Claude),
                        POST {base}/v1/messages with an x-api-key header;
                        LLM_MODEL is the exact model id from your account

Guardrails: at most LLM_MAX_CALLS_PER_RUN calls per triage, input is the
redacted error extract truncated to LLM_MAX_INPUT_CHARS, and any provider
error silently falls back to the rules diagnosis.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Protocol

import httpx

from .config import Settings
from .models import Category, Diagnosis

_PROMPT = """You are a CI/CD failure triager. Given the redacted error extract
from a failed GitHub Actions run, reply with ONLY a JSON object:
{"category": one of ["lint_format","compile_type","test_failure","dependency","config","flaky_network","unknown"],
 "confidence": number 0-1, "root_cause": short string, "suggested_fix": short string}
Write root_cause and suggested_fix in English only.

Error extract:
"""


@dataclass
class LLMResult:
    text: str
    input_tokens: int = 0   # actual usage, when the provider reports it
    output_tokens: int = 0


class LLMProvider(Protocol):
    name: str

    def complete(self, prompt: str, max_output_tokens: int = 500) -> LLMResult:  # pragma: no cover
        ...


class NoneProvider:
    name = "none"

    def complete(self, prompt: str, max_output_tokens: int = 500) -> LLMResult:
        raise RuntimeError("LLM provider is disabled (LLM_PROVIDER=none)")


class OllamaProvider:
    name = "ollama"

    def __init__(self, settings: Settings):
        self.base = (settings.llm_base_url or "http://localhost:11434").rstrip("/")
        self.model = settings.llm_model or "llama3.1"
        self.timeout = settings.llm_timeout_seconds

    def complete(self, prompt: str, max_output_tokens: int = 500) -> LLMResult:
        resp = httpx.post(
            f"{self.base}/api/generate",
            json={"model": self.model, "prompt": prompt, "stream": False, "format": "json",
                  "options": {"num_predict": max_output_tokens}},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        return LLMResult(data.get("response", ""),
                         int(data.get("prompt_eval_count") or 0),
                         int(data.get("eval_count") or 0))


class OpenAICompatibleProvider:
    name = "openai-compatible"

    def __init__(self, settings: Settings):
        self.base = (settings.llm_base_url or "https://api.openai.com/v1").rstrip("/")
        self.model = settings.llm_model
        self.api_key = settings.llm_api_key
        self.timeout = settings.llm_timeout_seconds

    def complete(self, prompt: str, max_output_tokens: int = 500) -> LLMResult:
        resp = httpx.post(
            f"{self.base}/chat/completions",
            headers={"Authorization": f"Bearer {self.api_key}"},
            json={
                "model": self.model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0,
                "max_tokens": max_output_tokens,
                "response_format": {"type": "json_object"},
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        usage = data.get("usage") or {}
        return LLMResult(data["choices"][0]["message"]["content"],
                         int(usage.get("prompt_tokens") or 0),
                         int(usage.get("completion_tokens") or 0))


class GeminiProvider:
    name = "gemini"

    def __init__(self, settings: Settings):
        self.base = (settings.llm_base_url or "https://generativelanguage.googleapis.com").rstrip("/")
        self.model = settings.llm_model or "gemini-2.0-flash-lite"
        self.api_key = settings.llm_api_key
        self.timeout = settings.llm_timeout_seconds

    def complete(self, prompt: str, max_output_tokens: int = 500) -> LLMResult:
        resp = httpx.post(
            f"{self.base}/v1beta/models/{self.model}:generateContent",
            headers={"x-goog-api-key": self.api_key},
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0, "maxOutputTokens": max_output_tokens,
                                     "responseMimeType": "application/json"},
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        parts = data["candidates"][0]["content"]["parts"]
        usage = data.get("usageMetadata") or {}
        return LLMResult("".join(part.get("text", "") for part in parts),
                         int(usage.get("promptTokenCount") or 0),
                         int(usage.get("candidatesTokenCount") or 0))


class AnthropicProvider:
    """Anthropic Messages API (Claude). Key + exact model id come from .env.

    The model id is deliberately not defaulted: set LLM_MODEL to the exact
    Haiku model id on your account. A missing/wrong model just errors and
    triage falls back to the rules diagnosis, like every other provider.
    """

    name = "anthropic"

    def __init__(self, settings: Settings):
        self.base = (settings.llm_base_url or "https://api.anthropic.com").rstrip("/")
        self.model = settings.llm_model
        self.api_key = settings.llm_api_key
        self.timeout = settings.llm_timeout_seconds

    def complete(self, prompt: str, max_output_tokens: int = 500) -> LLMResult:
        resp = httpx.post(
            f"{self.base}/v1/messages",
            headers={
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
            },
            json={
                "model": self.model,
                "max_tokens": max_output_tokens,
                "temperature": 0,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        text = "".join(
            block.get("text", "")
            for block in data.get("content", [])
            if isinstance(block, dict) and block.get("type") == "text"
        )
        usage = data.get("usage") or {}
        return LLMResult(text,
                         int(usage.get("input_tokens") or 0),
                         int(usage.get("output_tokens") or 0))


def build_provider(settings: Settings) -> LLMProvider:
    provider = settings.llm_provider
    if provider == "ollama":
        return OllamaProvider(settings)
    if provider in {"openai-compatible", "openai_compatible", "openai"}:
        return OpenAICompatibleProvider(settings)
    if provider == "gemini":
        return GeminiProvider(settings)
    if provider in {"anthropic", "claude"}:
        return AnthropicProvider(settings)
    return NoneProvider()


def estimate_tokens(text: str) -> int:
    """Rough chars/4 estimate — only for budget caps and records, never billing."""
    return math.ceil(len(text) / 4) if text else 0


def refine_with_llm(
    diagnosis: Diagnosis,
    extract: str,
    settings: Settings,
    provider: LLMProvider | None = None,
) -> Diagnosis:
    """Ask the model on every failure (LLM_ALWAYS) or only when rules are
    unsure (LLM_ALWAYS=false). Any provider failure keeps the rules result.

    Budget protection: the prompt is truncated to fit LLM_MAX_TOKENS_PER_RUN
    (reserving LLM_MAX_OUTPUT_TOKENS for the reply), retries are bounded by
    LLM_MAX_RETRIES, and actual (provider-reported) plus estimated token
    usage is recorded on the returned diagnosis either way.
    """
    if (not settings.llm_always
            and diagnosis.confidence >= settings.llm_confidence_threshold):
        return diagnosis
    provider = provider or build_provider(settings)
    if isinstance(provider, NoneProvider) or settings.llm_max_calls_per_run < 1:
        return diagnosis

    # Fit the extract inside the per-run token cap before spending anything.
    input_token_budget = max(0, settings.llm_max_tokens_per_run - settings.llm_max_output_tokens)
    max_extract_chars = min(settings.llm_max_input_chars,
                            max(0, input_token_budget * 4 - len(_PROMPT)))
    if max_extract_chars <= 0:
        return diagnosis
    prompt = _PROMPT + extract[:max_extract_chars]
    estimated_input = estimate_tokens(prompt)

    attempts = 1 + max(0, settings.llm_max_retries)
    result: LLMResult | None = None
    for _ in range(attempts):
        try:
            raw = provider.complete(prompt, max_output_tokens=settings.llm_max_output_tokens)
            result = raw if isinstance(raw, LLMResult) else LLMResult(str(raw))
            break
        except Exception:
            result = None  # bounded retry; model trouble must never break triage
    if result is None:
        diagnosis.llm_estimated_tokens = estimated_input * attempts
        return diagnosis

    estimated = estimated_input + estimate_tokens(result.text)
    try:
        data = json.loads(result.text)
        category = Category(str(data["category"]))
        confidence = max(0.0, min(0.95, float(data["confidence"])))
    except Exception:
        diagnosis.llm_input_tokens = result.input_tokens
        diagnosis.llm_output_tokens = result.output_tokens
        diagnosis.llm_estimated_tokens = estimated
        return diagnosis
    if confidence <= diagnosis.confidence and not settings.llm_always:
        diagnosis.llm_input_tokens = result.input_tokens
        diagnosis.llm_output_tokens = result.output_tokens
        diagnosis.llm_estimated_tokens = estimated
        return diagnosis
    return Diagnosis(
        category=category,
        # In always mode the AI wording is the diagnosis Vishal receives;
        # never report lower confidence than the rules already established.
        confidence=round(max(confidence, diagnosis.confidence)
                         if settings.llm_always else confidence, 3),
        root_cause=str(data.get("root_cause", diagnosis.root_cause))[:500],
        suggested_fix=str(data.get("suggested_fix", diagnosis.suggested_fix))[:500],
        error_lines=diagnosis.error_lines,
        matched_rules=diagnosis.matched_rules,
        source=provider.name,
        llm_input_tokens=result.input_tokens,
        llm_output_tokens=result.output_tokens,
        llm_estimated_tokens=estimated,
    )
