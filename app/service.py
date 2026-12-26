"""Triage orchestration: parse -> classify -> AI diagnosis (every failure
when a provider is configured) -> store -> phone notification. The YAML
/api/report path also generates a validated single-file auto-fix for
small lint/compile/dependency/config failures (the workflow opens the
PR with its temporary GITHUB_TOKEN; coding errors are diagnosis-only).
The older webhook safe-fix planner stays opt-in via ENABLE_AUTO_FIX.
One function,
used by the webhook, the API and the dashboard samples, so every path
notifies the same way (samples land as dry-run messages by default)."""
from __future__ import annotations

import logging
import shlex
from datetime import datetime, timedelta, timezone
from typing import Any

from .autofix import build_autofix
from .classifier import classify
from .config import Settings
from .fixer import plan_fix
from .github_client import GitHubClient
from .llm import LLMProvider, refine_with_llm
from .notifications import EVENT_RESOLVED, NotificationService
from .parser import parse_log
from .sandbox import run_in_sandbox
from .storage import RunRepository

logger = logging.getLogger(__name__)


class TriageService:
    def __init__(
        self,
        settings: Settings,
        repository: RunRepository,
        github: GitHubClient | None = None,
        llm_provider: LLMProvider | None = None,
        notifier: NotificationService | None = None,
    ):
        self.settings = settings
        self.repo = repository
        self.github = github or GitHubClient(settings)
        self.llm_provider = llm_provider
        self.notifier = notifier or NotificationService(settings, repository)

    def triage_log(
        self,
        log_text: str,
        *,
        source: str = "api",
        repo: str = "",
        workflow: str = "",
        github_run_id: str = "",
        branch: str = "",
        commit_sha: str = "",
        delivery_id: str | None = None,
        source_files: dict[str, str] | None = None,
        propose_pr: bool = False,
        notify_chat_id: str | None = None,
        run_url: str = "",
        autofix: bool = False,
        source_path: str = "",
        source_content: str = "",
    ) -> tuple[dict[str, Any], bool]:
        parsed = parse_log(log_text)
        diagnosis = classify(parsed)
        diagnosis = refine_with_llm(diagnosis, parsed.extract, self.settings, self.llm_provider)
        # YAML auto-fix: only when the workflow opted in (sent a source
        # file / autofix=1) and the server switch is on.
        autofix_result = None
        if autofix and self.settings.report_auto_fix:
            autofix_result = build_autofix(
                diagnosis, parsed.extract, source_path, source_content,
                self.settings, self.llm_provider)
            diagnosis.llm_input_tokens += autofix_result["llm_input_tokens"]
            diagnosis.llm_output_tokens += autofix_result["llm_output_tokens"]
            diagnosis.llm_estimated_tokens += autofix_result["llm_estimated_tokens"]
        fix = None
        if self.settings.enable_auto_fix and not (
                autofix_result and autofix_result["fixable"]):
            fix = plan_fix(
                diagnosis, parsed.extract, source_files,
                confidence_threshold=self.settings.patch_confidence_threshold,
            )

        patch_status = "none"
        if fix is not None:
            patch_status = "proposed" if fix.patch else "described_only"
            if fix.patch and fix.changed_files:
                test_command = (
                    shlex.split(self.settings.sandbox_test_command)
                    if self.settings.sandbox_test_command else None
                )
                sandbox = run_in_sandbox(
                    fix.changed_files, test_command=test_command,
                    enabled=self.settings.enable_sandbox_fix,
                )
                if sandbox.ran:
                    patch_status = "sandbox_passed" if sandbox.passed else "sandbox_failed"

        if autofix_result and autofix_result["fixable"]:
            patch_status = "proposed"
        pr_status, pr_url = "none", None
        if autofix_result and autofix_result["fixable"]:
            # The workflow creates the branch + PR; the bot only returns
            # the corrected file. It reports back via status=fix_pr.
            pr_status = "pending_workflow"
        # A patch that failed its sandbox tests never becomes a PR; it
        # becomes a fix_failed phone notification instead.
        if (self.settings.enable_auto_fix and propose_pr and fix is not None and fix.patch
                and patch_status != "sandbox_failed"):
            result = self.github.create_fix_pr(
                repo=repo or "demo/demo-repo",
                branch=f"triager/fix-{diagnosis.category.value}",
                base_branch=branch or "main",
                title=f"fix(ci): {fix.description}",
                body=(
                    f"Automated diagnosis by CI/CD Failure Triager.\n\n"
                    f"**Category:** {diagnosis.category.value} "
                    f"(confidence {diagnosis.confidence})\n"
                    f"**Root cause:** {diagnosis.root_cause}\n\n"
                    f"```diff\n{fix.patch}```\n\n"
                    "Human review required — this bot never merges."
                ),
            )
            pr_status, pr_url = result["status"], result.get("url")

        record = {
            "delivery_id": delivery_id,
            "source": source,
            "repo": repo,
            "workflow": workflow,
            "github_run_id": str(github_run_id),
            "branch": branch,
            "commit_sha": commit_sha,
            "category": diagnosis.category.value,
            "confidence": diagnosis.confidence,
            "root_cause": diagnosis.root_cause,
            "suggested_fix": diagnosis.suggested_fix,
            "error_lines": diagnosis.error_lines,
            "extract": parsed.extract,
            "diagnosis_source": diagnosis.source,
            "llm_input_tokens": diagnosis.llm_input_tokens,
            "llm_output_tokens": diagnosis.llm_output_tokens,
            "llm_estimated_tokens": diagnosis.llm_estimated_tokens,
            "patch": (autofix_result["patch"]
                      if autofix_result and autofix_result["fixable"]
                      else fix.patch if fix else None),
            "patch_description": (autofix_result["description"]
                                  if autofix_result and autofix_result["fixable"]
                                  else fix.description if fix else None),
            "patch_status": patch_status,
            "pr_status": pr_status,
            "pr_url": pr_url,
        }
        run, created = self.repo.create(record)
        if autofix_result is not None:
            run["autofix"] = {k: v for k, v in autofix_result.items()
                              if k != "patch"}
            if not autofix_result["fixable"]:
                run["autofix_note"] = autofix_result["message"]
        if created:
            # Duplicate webhook deliveries return created=False and never
            # re-notify. Notification problems must not break triage.
            try:
                since = datetime.now(timezone.utc) - timedelta(
                    hours=self.settings.notify_repeat_window_hours)
                repeat_count = self.repo.count_recent_failures(
                    run["repo"], run["workflow"], run["category"], since=since)
                if run_url:
                    run["run_url"] = run_url
                if autofix_result and autofix_result["fixable"]:
                    # No diagnosis message now: the workflow opens the PR
                    # and reports back (status=fix_pr) for the single
                    # English "fix ready" message with the PR link.
                    run["notifications"] = []
                    return run, created
                run["notifications"] = self.notifier.notify_for_run(
                    run, repeat_count=repeat_count,
                    chat_id_override=notify_chat_id)
            except Exception:
                logger.exception("notification step failed; triage unaffected")
                run["notifications"] = []
        return run, created

    def report_passed(
        self, *, chat_id: str, repo: str = "", workflow: str = "",
        branch: str = "", run_url: str = "",
    ) -> list[dict[str, Any]]:
        """YAML /api/report success: 'Pipeline passed' to the requesting
        user's Telegram. No AI call. Deduped per run_url+chat so a
        repeated report for the same run cannot double-send."""
        try:
            return self.notifier.notify_passed(
                repo=repo, workflow=workflow, branch=branch,
                github_run_id=run_url, run_url=run_url,
                chat_id_override=chat_id)
        except Exception:
            logger.exception("report-passed notification failed")
            return []

    def report_fix_pr(
        self, *, chat_id: str, repo: str = "", workflow: str = "",
        branch: str = "", run_url: str = "", pr_url: str = "",
        category: str = "", confidence: float = 0.0,
        fix_description: str = "",
    ) -> list[dict[str, Any]]:
        """Workflow opened the auto-fix PR: send the English fix-ready
        Telegram message with the PR link. No AI call."""
        try:
            return self.notifier.notify_fix_pr(
                repo=repo, workflow=workflow, branch=branch, pr_url=pr_url,
                category=category, confidence=confidence,
                fix_description=fix_description, run_url=run_url,
                chat_id_override=chat_id)
        except Exception:
            logger.exception("report-fix-pr notification failed")
            return []

    def report_fix_failed(
        self, *, chat_id: str, repo: str = "", workflow: str = "",
        branch: str = "", run_url: str = "", fix_description: str = "",
    ) -> list[dict[str, Any]]:
        try:
            return self.notifier.notify_fix_failed(
                repo=repo, workflow=workflow, branch=branch,
                fix_description=fix_description, run_url=run_url,
                chat_id_override=chat_id)
        except Exception:
            logger.exception("report-fix-failed notification failed")
            return []

    def notify_workflow_success(
        self,
        repo: str,
        workflow: str,
        branch: str = "",
        *,
        github_run_id: str = "",
        run_url: str = "",
    ) -> list[dict[str, Any]]:
        """A workflow went green. Exactly one message per success run:
        the 'green again' resolved wording when it follows a triaged
        failure that has not been resolved yet, otherwise (when
        NOTIFY_ON_SUCCESS is on) a plain 'Pipeline passed'. No AI call.
        Dedupe is per GitHub run id + event + channel, so webhook
        redeliveries never double-send."""
        try:
            prior = self.repo.latest_failure(repo, workflow, branch)
            if prior is not None and not self.repo.notification_event_exists(
                    prior["id"], EVENT_RESOLVED):
                return self.notifier.notify_resolved(
                    prior, github_run_id=github_run_id,
                    run_url=run_url, branch=branch)
            if self.settings.notify_on_success:
                return self.notifier.notify_passed(
                    repo=repo, workflow=workflow, branch=branch,
                    github_run_id=github_run_id, run_url=run_url)
            if prior is not None:
                # Success messages off: keep the old resolved-only path
                # (records skipped_duplicate if already resolved).
                return self.notifier.notify_resolved(
                    prior, github_run_id=github_run_id,
                    run_url=run_url, branch=branch)
            return []
        except Exception:
            logger.exception("success-notification step failed")
            return []
