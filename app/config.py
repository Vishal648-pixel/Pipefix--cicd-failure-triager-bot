"""Configuration from environment variables only. No secrets in code."""
from __future__ import annotations

import os
from dataclasses import dataclass


def _bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    # Storage
    database_path: str = "data/triager.db"
    # GitHub
    github_webhook_secret: str = ""
    github_token: str = ""
    github_api_base: str = "https://api.github.com"
    # Safety gates: everything that can change the outside world is off/dry
    # by default and must be explicitly enabled.
    enable_auto_fix: bool = False
    enable_sandbox_fix: bool = False
    enable_pr_creation: bool = False
    pr_dry_run: bool = True
    # YAML /api/report auto-fix: the workflow opts in by sending the
    # source file + granting its temporary GITHUB_TOKEN write access.
    # REPORT_AUTO_FIX=false turns the whole feature off server-side.
    report_auto_fix: bool = True
    autofix_confidence_threshold: float = 0.8
    autofix_max_source_chars: int = 12000
    autofix_max_output_tokens: int = 4000
    autofix_max_changed_lines: int = 60
    # Confidence gates
    patch_confidence_threshold: float = 0.75
    llm_confidence_threshold: float = 0.65
    # Model adapter: "none" (no provider configured) | "ollama" |
    # "openai-compatible" | "gemini" | "anthropic" (alias "claude")
    llm_provider: str = "none"
    llm_always: bool = True
    llm_base_url: str = ""
    llm_model: str = ""
    llm_api_key: str = ""
    llm_max_calls_per_run: int = 1
    llm_max_input_chars: int = 6000
    # Token-budget protection (~1.5M tokens on one key, ~204k Claude Haiku
    # tokens as backup): hard per-run cap,
    # small output allowance, and at most this many retries on transient
    # provider errors. LLM_ALWAYS=true calls it on every failure.
    llm_max_tokens_per_run: int = 4000
    llm_max_output_tokens: int = 500
    llm_max_retries: int = 1
    llm_timeout_seconds: float = 30.0
    # Optional sandbox test command (only used when ENABLE_SANDBOX_FIX=true),
    # e.g. "python -m pytest -q". Empty = sandbox never executes the patch.
    sandbox_test_command: str = ""
    # --- Notifications (Telegram primary, WhatsApp optional) -------------
    # NOTIFY_CHANNELS is a comma list: "dry-run" (default, log/dashboard
    # only), "telegram", "whatsapp". Empty string = notifications off.
    # NOTIFY_DRY_RUN=true (default) forces every channel to dry-run even
    # if credentials are present; set it false only when you mean to send.
    notify_channels: str = "dry-run"
    notify_dry_run: bool = True
    # Also message on every successful build (no AI call/tokens). When
    # false, only the resolved-after-a-failure message remains.
    notify_on_success: bool = True
    # Anti-spam: same repo+workflow+category big-issue alerts are
    # suppressed for this many minutes (fix-solved messages are not).
    notify_cooldown_minutes: int = 30
    # "Big issue" definition knobs (see app/notifications.py).
    notify_big_confidence_threshold: float = 0.6
    notify_repeat_threshold: int = 3
    notify_repeat_window_hours: int = 24
    # Public dashboard URL used in message links, e.g. https://ci.example.com
    dashboard_base_url: str = ""
    # Telegram Bot API (free; create the bot with @BotFather).
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_api_base: str = "https://api.telegram.org"
    # Meta WhatsApp Cloud API (needs a Meta app + business number; free-form
    # text only inside the 24h customer-service window, template messages
    # outside it — see README). WHATSAPP_TO is the recipient in
    # international format without "+", e.g. 919876543210.
    whatsapp_access_token: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_to: str = ""
    whatsapp_api_base: str = "https://graph.facebook.com/v21.0"
    whatsapp_template_name: str = ""
    whatsapp_template_language: str = "en"

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_path=os.getenv("DATABASE_PATH", "data/triager.db"),
            github_webhook_secret=os.getenv("GITHUB_WEBHOOK_SECRET", ""),
            github_token=os.getenv("GITHUB_TOKEN", ""),
            github_api_base=os.getenv("GITHUB_API_BASE", "https://api.github.com"),
            enable_auto_fix=_bool("ENABLE_AUTO_FIX", False),
            enable_sandbox_fix=_bool("ENABLE_SANDBOX_FIX", False),
            enable_pr_creation=_bool("ENABLE_PR_CREATION", False),
            pr_dry_run=_bool("PR_DRY_RUN", True),
            report_auto_fix=_bool("REPORT_AUTO_FIX", True),
            autofix_confidence_threshold=float(
                os.getenv("AUTOFIX_CONFIDENCE_THRESHOLD", "0.8")),
            autofix_max_source_chars=int(os.getenv("AUTOFIX_MAX_SOURCE_CHARS", "12000")),
            autofix_max_output_tokens=int(os.getenv("AUTOFIX_MAX_OUTPUT_TOKENS", "4000")),
            autofix_max_changed_lines=int(os.getenv("AUTOFIX_MAX_CHANGED_LINES", "60")),
            patch_confidence_threshold=float(os.getenv("PATCH_CONFIDENCE_THRESHOLD", "0.75")),
            llm_confidence_threshold=float(os.getenv("LLM_CONFIDENCE_THRESHOLD", "0.65")),
            llm_provider=os.getenv("LLM_PROVIDER", "none").strip().lower(),
            llm_always=_bool("LLM_ALWAYS", True),
            llm_base_url=os.getenv("LLM_BASE_URL", ""),
            llm_model=os.getenv("LLM_MODEL", ""),
            llm_api_key=os.getenv("LLM_API_KEY", ""),
            llm_max_calls_per_run=int(os.getenv("LLM_MAX_CALLS_PER_RUN", "1")),
            llm_max_input_chars=int(os.getenv("LLM_MAX_INPUT_CHARS", "6000")),
            llm_max_tokens_per_run=int(os.getenv("LLM_MAX_TOKENS_PER_RUN", "4000")),
            llm_max_output_tokens=int(os.getenv("LLM_MAX_OUTPUT_TOKENS", "500")),
            llm_max_retries=int(os.getenv("LLM_MAX_RETRIES", "1")),
            llm_timeout_seconds=float(os.getenv("LLM_TIMEOUT_SECONDS", "30")),
            sandbox_test_command=os.getenv("SANDBOX_TEST_COMMAND", ""),
            notify_channels=os.getenv("NOTIFY_CHANNELS", "dry-run"),
            notify_dry_run=_bool("NOTIFY_DRY_RUN", True),
            notify_on_success=_bool("NOTIFY_ON_SUCCESS", True),
            notify_cooldown_minutes=int(os.getenv("NOTIFY_COOLDOWN_MINUTES", "30")),
            notify_big_confidence_threshold=float(
                os.getenv("NOTIFY_BIG_CONFIDENCE_THRESHOLD", "0.6")),
            notify_repeat_threshold=int(os.getenv("NOTIFY_REPEAT_THRESHOLD", "3")),
            notify_repeat_window_hours=int(os.getenv("NOTIFY_REPEAT_WINDOW_HOURS", "24")),
            dashboard_base_url=os.getenv("DASHBOARD_BASE_URL", "").rstrip("/"),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", ""),
            telegram_api_base=os.getenv(
                "TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/"),
            whatsapp_access_token=os.getenv("WHATSAPP_ACCESS_TOKEN", ""),
            whatsapp_phone_number_id=os.getenv("WHATSAPP_PHONE_NUMBER_ID", ""),
            whatsapp_to=os.getenv("WHATSAPP_TO", ""),
            whatsapp_api_base=os.getenv(
                "WHATSAPP_API_BASE", "https://graph.facebook.com/v21.0").rstrip("/"),
            whatsapp_template_name=os.getenv("WHATSAPP_TEMPLATE_NAME", ""),
            whatsapp_template_language=os.getenv("WHATSAPP_TEMPLATE_LANGUAGE", "en"),
        )
