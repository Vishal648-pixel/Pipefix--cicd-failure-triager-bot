"""FastAPI app: dashboard, triage API, metrics, GitHub webhook.

Run locally:  uvicorn app.main:app --reload --port 8000
Then open:    http://127.0.0.1:8000
"""
from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from . import __version__
from .autofix_client import CLIENT_SCRIPT
from .config import Settings
from .dashboard import DASHBOARD_HTML
from .github_client import GitHubClient, verify_signature
from .samples import list_samples, load_sample
from .service import TriageService
from .storage import RunRepository


class TriageRequest(BaseModel):
    log_text: str = Field(min_length=1, max_length=500_000)
    repo: str = ""
    workflow: str = ""
    source_files: dict[str, str] | None = None
    propose_pr: bool = False


def create_app(settings: Settings | None = None, service: TriageService | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    if service is None:
        service = TriageService(settings, RunRepository(settings.database_path))
    github = service.github

    app = FastAPI(title="CI/CD Failure Triager", version=__version__)
    app.state.settings = settings
    app.state.service = service

    @app.get("/", response_class=HTMLResponse)
    def dashboard() -> str:
        return DASHBOARD_HTML

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "llm_provider": settings.llm_provider,
            "llm_always": settings.llm_always,
            "enable_auto_fix": settings.enable_auto_fix,
            "report_auto_fix": settings.report_auto_fix,
            "github_configured": github.configured,
            "pr_dry_run": settings.pr_dry_run,
            "notify_channels": service.notifier.channel_status(),
            "notify_dry_run": settings.notify_dry_run,
            "notify_on_success": settings.notify_on_success,
        }

    @app.get("/api/samples")
    def samples() -> list[dict[str, str]]:
        return list_samples()

    @app.post("/api/samples/{name}/triage")
    def triage_sample(name: str) -> dict[str, Any]:
        loaded = load_sample(name)
        if loaded is None:
            raise HTTPException(status_code=404, detail=f"Unknown sample: {name}")
        log_text, sources = loaded
        run, _ = service.triage_log(
            log_text, source="sample", repo="demo/sample-repo",
            workflow="CI", source_files=sources, propose_pr=True,
        )
        return run

    @app.post("/api/triage")
    def triage(body: TriageRequest) -> dict[str, Any]:
        run, _ = service.triage_log(
            body.log_text, source="api", repo=body.repo, workflow=body.workflow,
            source_files=body.source_files, propose_pr=body.propose_pr,
        )
        return run

    @app.get("/api/runs")
    def runs(limit: int = 50) -> list[dict[str, Any]]:
        return service.repo.list(limit=limit)

    @app.get("/api/runs/{run_id}")
    def run_detail(run_id: int) -> dict[str, Any]:
        run = service.repo.get(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        return run

    @app.get("/api/metrics")
    def metrics() -> dict[str, Any]:
        return service.repo.metrics()

    @app.get("/api/notifications")
    def notifications(limit: int = 50) -> dict[str, Any]:
        """Recent notification attempts + channel status (configured or
        not — never credential values)."""
        return {
            "channels": service.notifier.channel_status(),
            "notify_dry_run": settings.notify_dry_run,
            "notifications": service.repo.list_notifications(limit=limit),
        }

    @app.post("/api/notifications/test")
    def test_notification() -> dict[str, Any]:
        """Send a test notification. Always dry-run: it records/previews
        the exact message and never messages Telegram/WhatsApp."""
        records = service.notifier.send_test()
        return {"status": "dry_run", "notifications": records}

    @app.get("/autofix-client.py", response_class=PlainTextResponse)
    def autofix_client() -> str:
        """Workflow-side auto-fix script, so the pasted YAML stays tiny:
        curl -fsSL "$BOT/autofix-client.py" | python3 -"""
        return CLIENT_SCRIPT

    @app.post("/api/report")
    async def report(
        status: str = Form(...),
        chat_id: str = Form(...),
        repo: str = Form(""),
        workflow: str = Form(""),
        branch: str = Form(""),
        run_url: str = Form(""),
        log: UploadFile | None = File(None),
        source_path: str = Form(""),
        source_file: UploadFile | None = File(None),
        autofix: str = Form("1"),
        pr_url: str = Form(""),
        category: str = Form(""),
        confidence: str = Form(""),
        fix_description: str = Form(""),
    ) -> JSONResponse:
        """YAML path anyone can use: a workflow step reports its own
        result + log (+ the source file named in the error), no webhook
        or personal GitHub token needed. Small lint/compile/dependency/
        config failures return a validated single-file fix in the JSON
        response; the workflow opens the PR with its temporary
        GITHUB_TOKEN and reports back with status=fix_pr. Coding errors
        and low-confidence cases get an English diagnosis on Telegram
        and no code change. Dry-run mode records instead of sending."""
        status = status.strip().lower()
        chat_id = chat_id.strip()
        if status not in ("failed", "passed", "fix_pr", "fix_failed"):
            raise HTTPException(
                status_code=422,
                detail="status must be 'failed', 'passed', 'fix_pr' or 'fix_failed'")
        # Telegram chat ids are numeric (groups may be negative).
        if not chat_id.lstrip("-").isdigit():
            raise HTTPException(status_code=422,
                                detail="chat_id must be a numeric Telegram chat id")
        if status in ("fix_pr", "fix_failed"):
            if status == "fix_pr" and not pr_url.startswith("https://"):
                raise HTTPException(status_code=422,
                                    detail="pr_url must be an https URL")
            try:
                confidence_value = float(confidence) if confidence else 0.0
            except ValueError:
                confidence_value = 0.0
            if status == "fix_pr":
                records = service.report_fix_pr(
                    chat_id=chat_id, repo=repo, workflow=workflow,
                    branch=branch, run_url=run_url, pr_url=pr_url,
                    category=category, confidence=confidence_value,
                    fix_description=fix_description)
            else:
                records = service.report_fix_failed(
                    chat_id=chat_id, repo=repo, workflow=workflow,
                    branch=branch, run_url=run_url,
                    fix_description=fix_description)
            return JSONResponse({"status": f"{status}_notified",
                                 "notifications": records}, status_code=200)
        if status == "passed":
            records = service.report_passed(
                chat_id=chat_id, repo=repo, workflow=workflow,
                branch=branch, run_url=run_url)
            return JSONResponse({"status": "passed_notified",
                                 "notifications": records}, status_code=200)
        raw = await log.read(2_000_001) if log is not None else b""
        log_text = raw[:2_000_000].decode("utf-8", errors="replace")
        if not log_text.strip():
            log_text = (f"Workflow '{workflow or 'CI'}' failed on "
                        f"{branch or 'unknown branch'} but no log was "
                        "uploaded. error: log missing")
        source_content = ""
        if source_file is not None:
            raw_source = await source_file.read(200_001)
            source_content = raw_source[:200_000].decode(
                "utf-8", errors="replace")
        run, created = service.triage_log(
            log_text, source="report", repo=repo, workflow=workflow,
            branch=branch, propose_pr=False,
            notify_chat_id=chat_id, run_url=run_url,
            autofix=autofix.strip().lower() not in ("0", "false", "no", ""),
            source_path=source_path.strip(),
            source_content=source_content)
        autofix_result = run.get("autofix") or {}
        return JSONResponse(
            {"status": "triaged" if created else "duplicate", "run": run,
             "autofix": autofix_result,
             "fixable": bool(autofix_result.get("fixable")),
             "category": run.get("category"),
             "confidence": run.get("confidence"),
             "message": autofix_result.get("message", "")},
            status_code=201 if created else 200)

    @app.post("/webhooks/github")
    async def github_webhook(
        request: Request,
        x_github_event: str | None = Header(default=None),
        x_github_delivery: str | None = Header(default=None),
        x_hub_signature_256: str | None = Header(default=None),
    ) -> JSONResponse:
        body = await request.body()
        if not verify_signature(settings.github_webhook_secret, body, x_hub_signature_256):
            raise HTTPException(status_code=401, detail="Invalid webhook signature")
        try:
            payload = json.loads(body or b"{}")
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="Body is not valid JSON") from None

        if x_github_event == "ping":
            return JSONResponse({"status": "pong"}, status_code=200)
        if x_github_event != "workflow_run":
            return JSONResponse({"status": "ignored", "reason": f"event {x_github_event}"}, status_code=202)

        workflow_run = payload.get("workflow_run") or {}
        repo = (payload.get("repository") or {}).get("full_name", "")
        if payload.get("action") == "completed" and workflow_run.get("conclusion") == "success":
            # One message per success run: "green again" after a triaged
            # failure, otherwise plain "Pipeline passed" (NOTIFY_ON_SUCCESS).
            # No AI call either way.
            records = service.notify_workflow_success(
                repo, workflow_run.get("name", ""),
                workflow_run.get("head_branch", ""),
                github_run_id=str(workflow_run.get("id") or x_github_delivery or ""),
                run_url=workflow_run.get("html_url", ""))
            sent = [r for r in records if r["status"] in ("sent", "dry_run")]
            if sent:
                status = ("resolved_notified" if sent[0]["event"] == "resolved"
                          else "success_notified")
                return JSONResponse(
                    {"status": status, "notifications": records},
                    status_code=200)
            return JSONResponse(
                {"status": "ignored",
                 "reason": "success notification off or already notified"},
                status_code=202)
        if payload.get("action") != "completed" or workflow_run.get("conclusion") != "failure":
            return JSONResponse({"status": "ignored", "reason": "not a completed failure"}, status_code=202)

        run_id = workflow_run.get("id", "")
        # Logs come from the GitHub API when a token is configured; a
        # "log_text" field is also accepted so the webhook can be simulated
        # locally in tests/demo without GitHub.
        log_text = payload.get("log_text") or github.fetch_run_logs(repo, run_id)
        if not log_text:
            log_text = (
                f"Workflow '{workflow_run.get('name', '')}' failed on "
                f"{workflow_run.get('head_branch', '')} but logs could not be fetched "
                "(no GITHUB_TOKEN configured). error: logs unavailable"
            )
        run, created = service.triage_log(
            log_text,
            source="webhook",
            repo=repo,
            workflow=workflow_run.get("name", ""),
            github_run_id=str(run_id),
            branch=workflow_run.get("head_branch", ""),
            commit_sha=workflow_run.get("head_sha", ""),
            delivery_id=x_github_delivery,
            propose_pr=True,
        )
        return JSONResponse(
            {"status": "triaged" if created else "duplicate", "run": run},
            status_code=201 if created else 200,
        )

    return app


app = create_app()
