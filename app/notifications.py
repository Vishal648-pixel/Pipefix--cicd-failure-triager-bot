"""Phone notifications: Telegram (primary) + WhatsApp (optional).

All messages are in English. Small fixable failures (lint, compile,
dependency, config) get a "fix ready" message with the auto-fix PR link
once the workflow opens it; coding errors (test failure / logic) get a
diagnosis saying it is a coding-related error and no auto-fix was
attempted. Big issues get the urgent header. Channels sit behind one small interface,
are selected with
NOTIFY_CHANNELS, and are dry-run by default (NOTIFY_DRY_RUN=true) so the
exact messages show up on the dashboard with no account and no sends.

Events:
- ``diagnosis``   — every triaged failure: problem, cause, suggested fix
- ``big_issue``   — severity-high failure (see ``assess_big_issue``)
- ``fix_solved``  — safe-fix patch generated and its PR created/dry-run
- ``fix_failed``  — a fix attempt failed its sandbox tests; needs a human
- ``resolved``    — the same repo+workflow+branch went green after a
                    triaged failure (wired in the webhook success path)
- ``pipeline_passed`` — a successful build with no prior unresolved
                    failure (NOTIFY_ON_SUCCESS, default on; no AI call)
- ``test``        — dashboard "send test notification (dry-run)" button

Anti-spam: one notification per run+event+channel (DB-enforced), plus a
cooldown for repeated diagnosis/big-issue alerts on the same repo+workflow+category.
Fix-solved messages are never cooled down — he asked for every fix.
Notification failures are recorded and swallowed: they must never break
triage. Messages contain no secrets and no raw logs — one redacted,
truncated error line at most.
"""
from __future__ import annotations

import logging
import time
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

import httpx

from .config import Settings
from .redaction import redact
from .storage import RunRepository

logger = logging.getLogger(__name__)

EVENT_DIAGNOSIS = "diagnosis"
EVENT_BIG_ISSUE = "big_issue"
EVENT_FIX_SOLVED = "fix_solved"
EVENT_FIX_FAILED = "fix_failed"
EVENT_RESOLVED = "resolved"
EVENT_PIPELINE_PASSED = "pipeline_passed"
EVENT_TEST = "test"
# One success run = exactly one of these, never both.
SUCCESS_EVENTS = (EVENT_RESOLVED, EVENT_PIPELINE_PASSED)

# Categories that always count as "a little big": they need human judgement
# and have no deterministic auto-fix in V1.
_ALWAYS_BIG = {"test_failure", "dependency"}
# Categories that are big only when no safe-fix patch could be made
# (a config typo *with* a patch is a small, solved thing).
_BIG_WITHOUT_FIX = {"config", "compile_type"}


def assess_big_issue(
    run: dict[str, Any], settings: Settings, *, repeat_count: int = 1
) -> tuple[bool, list[str]]:
    """Decide whether a triaged failure deserves a phone alert.

    ``repeat_count`` is how many failures of the same repo+workflow+
    category were seen in the repeat window, including this one.
    Returns (is_big, human-readable reasons)."""
    reasons: list[str] = []
    category = run.get("category", "unknown")
    confidence = float(run.get("confidence") or 0.0)
    has_patch = bool(run.get("patch"))

    if category == "unknown":
        reasons.append("unknown failure — no known pattern matched")
    if confidence < settings.notify_big_confidence_threshold:
        reasons.append(
            f"low confidence ({confidence:.0%} < "
            f"{settings.notify_big_confidence_threshold:.0%})")
    if category in _ALWAYS_BIG:
        reasons.append(f"{category.replace('_', ' ')} needs human judgement")
    if category in _BIG_WITHOUT_FIX and not has_patch:
        reasons.append(f"{category.replace('_', ' ')} with no safe auto-fix")
    if repeat_count >= settings.notify_repeat_threshold:
        reasons.append(
            f"repeated {repeat_count} times in "
            f"{settings.notify_repeat_window_hours}h")
    # Deliberately NOT big: a single lint/format (or flaky/network) failure,
    # especially one with a safe-fix patch — the fix_solved message covers it.
    return bool(reasons), reasons


def _one_line(text: str, limit: int = 160) -> str:
    line = re.sub(r"\s+", " ", redact(str(text or ""))).strip()
    return line if len(line) <= limit else line[: limit - 1] + "…"


def format_message(
    event: str,
    run: dict[str, Any] | None,
    settings: Settings,
    *,
    reasons: list[str] | None = None,
) -> str:
    """Short, phone-friendly plain text. No secrets, no raw logs."""
    if event == EVENT_TEST:
        return (
            "🔔 CI/CD Triager test notification\n"
            "Notifications are wired up. Every pipeline failure diagnosis "
            "will land here. (This one was a dry-run — nothing was sent "
            "to Telegram/WhatsApp.)"
        )
    run = run or {}
    repo = run.get("repo") or "unknown repo"
    workflow = run.get("workflow") or "CI"
    if event == EVENT_PIPELINE_PASSED:
        lines = ["✅ Pipeline passed", f"{repo} · {workflow}"]
        if run.get("branch"):
            lines.append(f"Branch: {_one_line(run['branch'])}")
        lines.append("No errors — build succeeded.")
        if run.get("run_url"):
            lines.append(f"Run: {run['run_url']}")
        return "\n".join(lines)
    category = str(run.get("category") or "unknown").replace("_", " ")
    confidence = float(run.get("confidence") or 0.0)

    if event == EVENT_DIAGNOSIS:
        header = "🚨 Pipeline failed"
    elif event == EVENT_BIG_ISSUE:
        header = "🚨 Big CI issue — needs you"
    elif event == EVENT_FIX_SOLVED:
        header = ("✅ Pipeline fixed — committed directly"
                  if "/commit/" in str(run.get("pr_url") or "")
                  else "✅ Fix ready — please review and merge")
    elif event == EVENT_FIX_FAILED:
        header = "⚠️ Fix attempt failed — needs you"
    elif event == EVENT_RESOLVED:
        header = "✅ CI green again"
    else:
        header = "CI/CD Triager"

    lines = [
        header,
        f"{repo} · {workflow}",
        f"{category} · {confidence:.0%} confidence",
        f"Problem: {_one_line(run.get('root_cause', ''))}",
    ]
    error_lines = run.get("error_lines") or []
    if error_lines:
        lines.append(f"Error: {_one_line(error_lines[0])}")
    if reasons:
        lines.append("Why big: " + "; ".join(reasons))

    if event == EVENT_FIX_SOLVED:
        if run.get("patch_description"):
            lines.append(f"Fix: {_one_line(run['patch_description'])}")
        if run.get("pr_url"):
            if "/commit/" in str(run["pr_url"]):
                lines.append(f"Commit: {run['pr_url']}")
                lines.append("Nothing for you to do. The pipeline is "
                             "re-running and should go green.")
            else:
                lines.append(f"PR: {run['pr_url']}")
                lines.append("The bot will not merge it. Please review "
                             "and merge the PR yourself.")
        elif run.get("pr_status") == "dry_run":
            lines.append("PR: dry-run only — would open a fix PR for your review.")
    elif event == EVENT_FIX_FAILED:
        reason = _one_line(run.get("patch_description", ""))
        lines.append("Reason: " + reason if reason else
                     "No PR was opened. This one needs you.")
    elif event == EVENT_RESOLVED:
        lines.append("The workflow that failed before is passing now.")
        if run.get("branch"):
            lines.append(f"Branch: {_one_line(run['branch'])}")
        if run.get("run_url"):
            lines.append(f"Run: {run['run_url']}")
    else:
        lines.append(f"Suggested: {_one_line(run.get('suggested_fix', ''))}")
        if event in (EVENT_DIAGNOSIS, EVENT_BIG_ISSUE):
            if str(run.get("category") or "") == "test_failure":
                lines.append("This is a coding-related error, so no "
                             "auto-fix was attempted. Please fix the "
                             "code manually.")
            elif run.get("autofix_note"):
                lines.append(_one_line(run["autofix_note"], 200))

    if event in (EVENT_DIAGNOSIS, EVENT_BIG_ISSUE):
        if run.get("branch"):
            lines.append(f"Branch: {_one_line(run['branch'])}")
        if run.get("run_url"):
            lines.append(f"Run: {run['run_url']}")
    if run.get("id") is not None:
        if settings.dashboard_base_url:
            lines.append(f"Run #{run['id']}: {settings.dashboard_base_url}/#run-{run['id']}")
        else:
            lines.append(f"Run #{run['id']} on the triager dashboard")
    return "\n".join(lines)


class NotificationError(Exception):
    """Channel send failure with a secret-free message."""


class Channel(Protocol):
    name: str

    @property
    def configured(self) -> bool: ...

    def send(self, text: str) -> str:
        """Send one message; return a short detail. Raise NotificationError."""
        ...


class DryRunChannel:
    """Logs/records the exact message instead of sending. The demo channel."""

    name = "dry-run"

    @property
    def configured(self) -> bool:
        return True

    def send(self, text: str) -> str:  # pragma: no cover - never called live
        logger.info("dry-run notification:\n%s", text)
        return "dry-run channel: message recorded, nothing sent"


class TelegramChannel:
    """Telegram Bot API sendMessage. Free; bot created via @BotFather."""

    name = "telegram"

    def __init__(self, settings: Settings):
        self.token = settings.telegram_bot_token
        self.chat_id = settings.telegram_chat_id
        self.base = settings.telegram_api_base

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat_id)

    def send(self, text: str, chat_id: str | None = None) -> str:
        # NOTE: the bot token is in the URL path, so error details must
        # never include the URL or the raw exception text.
        # chat_id override: /api/report sends to the requesting user,
        # not only the env-configured owner.
        # Retry transient network/5xx failures so a message is not lost
        # to one blip (a real "Pipeline passed" was lost this way).
        resp = None
        for attempt in range(3):
            try:
                resp = httpx.post(
                    f"{self.base}/bot{self.token}/sendMessage",
                    json={
                        "chat_id": chat_id or self.chat_id,
                        "text": text,
                        "disable_web_page_preview": True,
                    },
                    timeout=15.0,
                )
            except httpx.HTTPError:
                resp = None
            if resp is not None and resp.status_code < 500:
                break
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
        if resp is None:
            raise NotificationError(
                "Telegram API unreachable after 3 attempts") from None
        if resp.status_code != 200:
            raise NotificationError(f"Telegram API error: HTTP {resp.status_code}")
        try:
            payload = resp.json()
        except ValueError:
            payload = {}
        if not payload.get("ok", True):
            raise NotificationError("Telegram API rejected the message")
        return "sent via Telegram Bot API"


class WhatsAppChannel:
    """Meta WhatsApp Cloud API.

    Real adapter, but the practical caveats are why Telegram is primary:
    it needs a Meta developer app + a WhatsApp business number, free-form
    text only works inside the 24h customer-service window (after the
    user messages the business number), and outside that window Meta
    requires a pre-approved template message. Set WHATSAPP_TEMPLATE_NAME
    to an approved template with one body parameter ({{1}}) to use the
    template route instead of free-form text.
    """

    name = "whatsapp"

    def __init__(self, settings: Settings):
        self.access_token = settings.whatsapp_access_token
        self.phone_number_id = settings.whatsapp_phone_number_id
        self.to = settings.whatsapp_to
        self.base = settings.whatsapp_api_base
        self.template_name = settings.whatsapp_template_name
        self.template_language = settings.whatsapp_template_language

    @property
    def configured(self) -> bool:
        return bool(self.access_token and self.phone_number_id and self.to)

    def _payload(self, text: str) -> dict[str, Any]:
        if self.template_name:
            # Template body parameters may not contain newlines/tabs.
            param = re.sub(r"\s+", " ", text).strip()[:1024]
            return {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": self.to,
                "type": "template",
                "template": {
                    "name": self.template_name,
                    "language": {"code": self.template_language},
                    "components": [{
                        "type": "body",
                        "parameters": [{"type": "text", "text": param}],
                    }],
                },
            }
        return {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": self.to,
            "type": "text",
            "text": {"preview_url": False, "body": text},
        }

    def send(self, text: str) -> str:
        try:
            resp = httpx.post(
                f"{self.base}/{self.phone_number_id}/messages",
                headers={
                    "Authorization": f"Bearer {self.access_token}",
                    "Content-Type": "application/json",
                },
                json=self._payload(text),
                timeout=15.0,
            )
        except httpx.HTTPError:
            raise NotificationError("WhatsApp Cloud API unreachable (network error)") from None
        if resp.status_code not in (200, 201):
            raise NotificationError(f"WhatsApp Cloud API error: HTTP {resp.status_code}")
        kind = "template" if self.template_name else "text"
        return f"sent via WhatsApp Cloud API ({kind})"


_CHANNEL_ALIASES = {"dry_run": "dry-run", "log": "dry-run", "dryrun": "dry-run"}


def parse_channels(raw: str) -> list[str]:
    names: list[str] = []
    for part in (raw or "").split(","):
        name = part.strip().lower()
        name = _CHANNEL_ALIASES.get(name, name)
        if name and name not in names:
            names.append(name)
    return names


class NotificationService:
    def __init__(
        self,
        settings: Settings,
        repository: RunRepository,
        channels: dict[str, Channel] | None = None,
    ):
        self.settings = settings
        self.repo = repository
        self.channels: dict[str, Channel] = channels or {
            "dry-run": DryRunChannel(),
            "telegram": TelegramChannel(settings),
            "whatsapp": WhatsAppChannel(settings),
        }

    # -- status -----------------------------------------------------------
    def channel_status(self) -> list[dict[str, Any]]:
        """Configured-or-not per channel. Never exposes credential values."""
        selected = parse_channels(self.settings.notify_channels)
        status = []
        for name in ("dry-run", "telegram", "whatsapp"):
            channel = self.channels.get(name)
            status.append({
                "channel": name,
                "selected": name in selected,
                "configured": bool(channel and channel.configured),
                "dry_run": bool(self.settings.notify_dry_run or name == "dry-run"),
            })
        return status

    # -- core send path ---------------------------------------------------
    def _selected(self) -> list[Channel]:
        return [self.channels[name]
                for name in parse_channels(self.settings.notify_channels)
                if name in self.channels]

    @staticmethod
    def _dedup_key(run: dict[str, Any] | None) -> str:
        run = run or {}
        return "|".join([
            str(run.get("repo") or ""),
            str(run.get("workflow") or ""),
            str(run.get("category") or ""),
        ])

    def notify(
        self,
        event: str,
        run: dict[str, Any] | None,
        *,
        reasons: list[str] | None = None,
        force_dry_run: bool = False,
        channels: list[Channel] | None = None,
        dedup_key_override: str | None = None,
        chat_id_override: str | None = None,
    ) -> list[dict[str, Any]]:
        """Send one event to every selected channel; record every attempt.
        Never raises. chat_id_override (YAML /api/report path) sends via
        Telegram to that user instead of the env-configured owner; the
        dedup/cooldown key includes the chat so users never block each
        other and a first message is never cooled down."""
        message = format_message(event, run, self.settings, reasons=reasons)
        run_id = (run or {}).get("id")
        dedup_key = dedup_key_override or self._dedup_key(run)
        if chat_id_override:
            dedup_key = f"{dedup_key}|chat:{chat_id_override}"
            if channels is None:
                channels = [self.channels["telegram"]]
        records: list[dict[str, Any]] = []
        for channel in (channels if channels is not None else self._selected()):
            status, detail = self._attempt(
                channel, event, run_id, dedup_key, message,
                force_dry_run=force_dry_run, chat_id_override=chat_id_override)
            try:
                record = self.repo.create_notification({
                    "run_id": run_id,
                    "channel": channel.name,
                    "event": event,
                    "status": status,
                    "dedup_key": dedup_key,
                    "message": message,
                    "detail": detail,
                })
            except Exception:  # storage hiccup must not break triage
                logger.exception("failed to record notification")
                record = None
            if record:
                records.append(record)
        return records

    def _attempt(
        self,
        channel: Channel,
        event: str,
        run_id: int | None,
        dedup_key: str,
        message: str,
        *,
        force_dry_run: bool,
        chat_id_override: str | None = None,
    ) -> tuple[str, str]:
        # Never notify twice for the same run + event + channel.
        if run_id is not None and self.repo.notification_exists(run_id, event, channel.name):
            return "skipped_duplicate", "already notified for this run and event"
        # One GitHub success run = one message: resolved and plain-passed
        # share a "success|<repo>|<workflow>|<github_run_id>" dedup key,
        # so a redelivery (or the other wording) cannot double-send.
        if dedup_key.startswith("fix|") and self.repo.notification_dedup_exists(
                dedup_key, event, channel.name):
            return ("skipped_duplicate",
                    "already notified for this auto-fix report")
        if event in SUCCESS_EVENTS and dedup_key.startswith("success|"):
            if any(self.repo.notification_dedup_exists(dedup_key, e, channel.name)
                   for e in SUCCESS_EVENTS):
                return ("skipped_duplicate",
                        "already notified for this workflow run")
        # Cooldown applies to diagnosis/big-issue alerts (checked across
        # both events so an ordinary failure then a big one cannot spam);
        # every solved fix is reported, as requested.
        if event in (EVENT_DIAGNOSIS, EVENT_BIG_ISSUE) and self.settings.notify_cooldown_minutes > 0:
            lasts = [self.repo.last_notification_at(dedup_key, e, channel.name)
                     for e in (EVENT_DIAGNOSIS, EVENT_BIG_ISSUE)]
            last = max((t for t in lasts if t is not None), default=None)
            if last is not None:
                age = datetime.now(timezone.utc) - last
                if age < timedelta(minutes=self.settings.notify_cooldown_minutes):
                    return ("skipped_cooldown",
                            f"same repo/workflow/category alerted "
                            f"{int(age.total_seconds() // 60)} min ago "
                            f"(cooldown {self.settings.notify_cooldown_minutes} min)")
        if channel.name == "dry-run" or force_dry_run or self.settings.notify_dry_run:
            note = "dry-run: message recorded, nothing sent"
            if channel.name != "dry-run" and not channel.configured:
                note += f" ({channel.name} not configured yet)"
            logger.info("notification [%s via %s] %s\n%s",
                        event, channel.name, note, message)
            return "dry_run", note
        # With a per-request chat_id, Telegram only needs the bot token.
        configured = channel.configured or bool(
            chat_id_override and channel.name == "telegram"
            and getattr(channel, "token", ""))
        if not configured:
            return ("skipped_unconfigured",
                    f"{channel.name} selected but its .env settings are missing")
        try:
            if chat_id_override and channel.name == "telegram":
                return "sent", channel.send(message, chat_id=chat_id_override)  # type: ignore[attr-defined]
            return "sent", channel.send(message)
        except Exception as exc:  # channel errors are pre-sanitised
            logger.warning("notification via %s failed: %s", channel.name, exc)
            return "failed", _one_line(str(exc), 200)

    # -- event decisions --------------------------------------------------
    def notify_for_run(
        self, run: dict[str, Any], *, repeat_count: int = 1,
        chat_id_override: str | None = None,
    ) -> list[dict[str, Any]]:
        """Decide + send the events for one freshly triaged run."""
        records: list[dict[str, Any]] = []
        is_big, reasons = assess_big_issue(
            run, self.settings, repeat_count=repeat_count)
        if is_big:
            records += self.notify(EVENT_BIG_ISSUE, run, reasons=reasons,
                                   chat_id_override=chat_id_override)
        else:
            # Final design: Vishal hears what the problem was on every
            # failure, not only big ones.
            records += self.notify(EVENT_DIAGNOSIS, run,
                                   chat_id_override=chat_id_override)
        if run.get("patch_status") == "sandbox_failed":
            records += self.notify(EVENT_FIX_FAILED, run,
                                   chat_id_override=chat_id_override)
        elif run.get("patch") and run.get("pr_status") in ("created", "dry_run"):
            records += self.notify(EVENT_FIX_SOLVED, run,
                                   chat_id_override=chat_id_override)
        return records

    @staticmethod
    def _success_dedup_key(repo: str, workflow: str, github_run_id: str) -> str | None:
        if not github_run_id:
            return None
        return f"success|{repo}|{workflow}|{github_run_id}"

    def notify_resolved(
        self,
        prior_run: dict[str, Any],
        *,
        github_run_id: str = "",
        run_url: str = "",
        branch: str = "",
    ) -> list[dict[str, Any]]:
        run = dict(prior_run)
        if branch:
            run["branch"] = branch
        if run_url:
            run["run_url"] = run_url
        return self.notify(
            EVENT_RESOLVED, run,
            dedup_key_override=self._success_dedup_key(
                run.get("repo") or "", run.get("workflow") or "", github_run_id))

    def notify_passed(
        self,
        *,
        repo: str,
        workflow: str,
        branch: str = "",
        github_run_id: str = "",
        run_url: str = "",
        chat_id_override: str | None = None,
    ) -> list[dict[str, Any]]:
        """Plain success message. No AI call, no tokens."""
        run = {"repo": repo, "workflow": workflow, "branch": branch,
               "run_url": run_url}
        return self.notify(
            EVENT_PIPELINE_PASSED, run,
            dedup_key_override=self._success_dedup_key(
                repo, workflow, github_run_id),
            chat_id_override=chat_id_override)

    def notify_fix_pr(
        self, *, repo: str, workflow: str = "", branch: str = "",
        pr_url: str = "", category: str = "", confidence: float = 0.0,
        fix_description: str = "", run_url: str = "",
        chat_id_override: str | None = None,
    ) -> list[dict[str, Any]]:
        """English fix-ready message after the workflow opened the PR."""
        run = {"repo": repo, "workflow": workflow, "branch": branch,
               "category": category, "confidence": confidence,
               "root_cause": "A small CI failure was auto-fixed.",
               "patch_description": fix_description,
               "pr_status": "created", "pr_url": pr_url,
               "run_url": run_url}
        return self.notify(
            EVENT_FIX_SOLVED, run,
            dedup_key_override=f"fix|{repo}|{pr_url}",
            chat_id_override=chat_id_override)

    def notify_fix_failed(
        self, *, repo: str, workflow: str = "", branch: str = "",
        fix_description: str = "", run_url: str = "",
        chat_id_override: str | None = None,
    ) -> list[dict[str, Any]]:
        """The workflow could not open the auto-fix PR; tell the user."""
        run = {"repo": repo, "workflow": workflow, "branch": branch,
               "category": "unknown", "confidence": 0.0,
               "root_cause": "The auto-fix PR could not be opened.",
               "patch_description": fix_description, "run_url": run_url}
        return self.notify(
            EVENT_FIX_FAILED, run,
            dedup_key_override=f"fix|{repo}|{run_url}|failed",
            chat_id_override=chat_id_override)

    def send_test(self) -> list[dict[str, Any]]:
        """Dashboard test button: always dry-run, works even with no
        channel selected/configured so he can preview the exact message."""
        channels = self._selected() or [self.channels["dry-run"]]
        return self.notify(EVENT_TEST, None, force_dry_run=True, channels=channels)
