"""GitHub API adapter. Token comes from env only.

With no token, or with PR_DRY_RUN=true (the default), every write is a
dry-run that returns what *would* happen. Nothing here ever merges a PR.
"""
from __future__ import annotations

import hashlib
import hmac
from typing import Any

import httpx

from .config import Settings


def verify_signature(secret: str, body: bytes, signature_header: str | None) -> bool:
    """Verify GitHub's X-Hub-Signature-256 HMAC. Constant-time compare."""
    if not secret:
        return True  # local dev only; README says always set the secret when deployed
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def sign(secret: str, body: bytes) -> str:
    """Helper used by tests / local webhook simulation."""
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class GitHubClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.base = settings.github_api_base.rstrip("/")
        self.token = settings.github_token

    @property
    def configured(self) -> bool:
        return bool(self.token)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def fetch_run_logs(self, repo: str, run_id: str | int) -> str | None:
        """Fetch concatenated job logs for a workflow run. None in mock mode
        (no token) or on any API failure — triage then uses what it has."""
        if not self.configured or not repo or not run_id:
            return None
        try:
            with httpx.Client(timeout=30.0) as client:
                jobs = client.get(
                    f"{self.base}/repos/{repo}/actions/runs/{run_id}/jobs",
                    headers=self._headers(),
                )
                jobs.raise_for_status()
                chunks: list[str] = []
                for job in jobs.json().get("jobs", []):
                    if job.get("conclusion") not in (None, "failure"):
                        continue
                    log = client.get(
                        f"{self.base}/repos/{repo}/actions/jobs/{job['id']}/logs",
                        headers=self._headers(), follow_redirects=True,
                    )
                    if log.status_code == 200:
                        chunks.append(log.text)
                return "\n".join(chunks) or None
        except Exception:
            return None

    def create_fix_pr(
        self, repo: str, branch: str, base_branch: str, title: str, body: str
    ) -> dict[str, Any]:
        """Open a fix PR (branch must already contain the patch — pushing the
        branch is the V2 step; see PLAN.md). Dry-run by default."""
        if not self.settings.enable_pr_creation or self.settings.pr_dry_run or not self.configured:
            return {
                "status": "dry_run",
                "url": None,
                "detail": (
                    f"Would open PR in {repo}: '{title}' from {branch} into {base_branch}. "
                    "Set ENABLE_PR_CREATION=true, PR_DRY_RUN=false and GITHUB_TOKEN to go live."
                ),
            }
        resp = httpx.post(
            f"{self.base}/repos/{repo}/pulls",
            headers=self._headers(),
            json={"title": title, "head": branch, "base": base_branch, "body": body},
            timeout=30.0,
        )
        resp.raise_for_status()
        data = resp.json()
        return {"status": "created", "url": data.get("html_url"), "detail": "PR opened for human review."}

    def post_diagnosis_comment(self, repo: str, commit_sha: str, body: str) -> dict[str, Any]:
        if not self.settings.enable_pr_creation or self.settings.pr_dry_run or not self.configured:
            return {"status": "dry_run", "url": None,
                    "detail": f"Would comment the diagnosis on commit {commit_sha} in {repo}."}
        resp = httpx.post(
            f"{self.base}/repos/{repo}/commits/{commit_sha}/comments",
            headers=self._headers(), json={"body": body}, timeout=30.0,
        )
        resp.raise_for_status()
        return {"status": "created", "url": resp.json().get("html_url"), "detail": "Comment posted."}
