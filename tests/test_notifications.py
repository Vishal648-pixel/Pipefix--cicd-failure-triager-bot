"""Notification tests. All HTTP is mocked — no real Telegram/WhatsApp
message is ever sent, and no real credential is used."""
import json
import sys
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

from app import notifications as notifications_module
from app.config import Settings
from app.github_client import sign
from app.main import create_app
from app.notifications import (
    EVENT_BIG_ISSUE,
    EVENT_DIAGNOSIS,
    EVENT_FIX_FAILED,
    EVENT_FIX_SOLVED,
    EVENT_PIPELINE_PASSED,
    EVENT_RESOLVED,
    assess_big_issue,
    format_message,
)
from app.samples import load_sample
from app.service import TriageService
from app.storage import RunRepository


def make_service(tmp_path, **overrides):
    settings = Settings(
        database_path=str(tmp_path / "notify.db"),
        github_webhook_secret="test-webhook-secret",
    )
    if overrides:
        settings = replace(settings, **overrides)
    service = TriageService(settings, RunRepository(settings.database_path))
    return settings, service


def triage_sample(service, name, repo="demo/sample-repo"):
    log_text, sources = load_sample(name)
    run, created = service.triage_log(
        log_text, source="sample", repo=repo, workflow="CI",
        source_files=sources, propose_pr=True)
    assert created
    return run


def events(run):
    return [n["event"] for n in run.get("notifications", [])]


# --- big-issue rule matrix ------------------------------------------------

def _run(category, confidence=0.9, patch=None):
    return {"category": category, "confidence": confidence, "patch": patch,
            "repo": "demo/x", "workflow": "CI", "root_cause": "r",
            "suggested_fix": "f", "error_lines": ["error: boom"], "id": 1}


@pytest.mark.parametrize("run,repeat,expected", [
    (_run("lint_format", patch="diff"), 1, False),        # small lint fix
    (_run("lint_format"), 1, False),                      # single lint, no patch
    (_run("flaky_network"), 1, False),                    # single flake
    (_run("config", patch="diff"), 1, False),             # typo'd key, fixed
    (_run("compile_type", patch="diff"), 1, False),       # missing import, fixed
    (_run("unknown", confidence=0.2), 1, True),           # unknown
    (_run("lint_format", confidence=0.5, patch="diff"), 1, True),  # low confidence
    (_run("test_failure"), 1, True),                      # tests need a human
    (_run("dependency"), 1, True),                        # dependency needs a human
    (_run("config"), 1, True),                            # config, no safe fix
    (_run("compile_type"), 1, True),                      # compile, no safe fix
    (_run("lint_format", patch="diff"), 3, True),         # repeated = big
    (_run("flaky_network"), 5, True),                     # repeated flake = big
])
def test_big_issue_matrix(run, repeat, expected):
    is_big, reasons = assess_big_issue(run, Settings(), repeat_count=repeat)
    assert is_big is expected
    assert bool(reasons) is expected


def test_message_format_is_short_redacted_and_secret_free():
    run = _run("dependency", confidence=0.8)
    run["error_lines"] = ["error: token=supersecretvalue123 " + "x" * 400]
    run["root_cause"] = "pip could not find the package. " * 20
    message = format_message(EVENT_BIG_ISSUE, run, Settings(),
                             reasons=["dependency needs human judgement"])
    assert "supersecretvalue123" not in message
    assert "demo/x" in message and "Run #1" in message
    assert all(len(line) <= 200 for line in message.splitlines())


# --- events through the real triage flow (dry-run by default) -------------

def test_small_lint_fix_notifies_fix_solved_only(tmp_path):
    _, service = make_service(tmp_path, enable_auto_fix=True)
    run = triage_sample(service, "lint_format")
    assert events(run) == [EVENT_DIAGNOSIS, EVENT_FIX_SOLVED]
    note = run["notifications"][1]
    assert note["channel"] == "dry-run" and note["status"] == "dry_run"
    assert "dry-run only" in note["message"]  # PR is dry-run, labelled as such


def test_config_typo_fix_is_not_a_big_issue(tmp_path):
    _, service = make_service(tmp_path, enable_auto_fix=True)
    run = triage_sample(service, "config")
    assert run["patch"]
    assert events(run) == [EVENT_DIAGNOSIS, EVENT_FIX_SOLVED]


@pytest.mark.parametrize("sample", ["dependency", "test_failure", "unknown"])
def test_big_samples_notify_big_issue(tmp_path, sample):
    _, service = make_service(tmp_path)
    run = triage_sample(service, sample)
    assert EVENT_BIG_ISSUE in events(run)
    assert EVENT_FIX_SOLVED not in events(run)


def test_repeated_small_failure_becomes_big(tmp_path):
    _, service = make_service(tmp_path, notify_cooldown_minutes=0, enable_auto_fix=True)
    runs = [triage_sample(service, "lint_format") for _ in range(3)]
    assert EVENT_BIG_ISSUE not in events(runs[0])
    assert EVENT_BIG_ISSUE not in events(runs[1])
    assert EVENT_BIG_ISSUE in events(runs[2])
    # ...and every fix still got its own fix-solved message.
    assert all(EVENT_FIX_SOLVED in events(r) for r in runs)


def test_fix_failed_notification_and_no_pr(tmp_path):
    _, service = make_service(
        tmp_path, enable_auto_fix=True, enable_sandbox_fix=True,
        sandbox_test_command=f'{sys.executable} -c "raise SystemExit(1)"')
    run = triage_sample(service, "lint_format")
    assert run["patch_status"] == "sandbox_failed"
    assert run["pr_status"] == "none"  # failed patch never becomes a PR
    assert events(run) == [EVENT_DIAGNOSIS, EVENT_FIX_FAILED]


# --- anti-spam --------------------------------------------------------------

def test_big_issue_cooldown_suppresses_repeats(tmp_path):
    _, service = make_service(tmp_path)  # default cooldown 30 min
    first = triage_sample(service, "dependency")
    second = triage_sample(service, "dependency")
    assert first["notifications"][0]["status"] == "dry_run"
    assert second["notifications"][0]["status"] == "skipped_cooldown"


def test_fix_solved_is_never_cooled_down(tmp_path):
    _, service = make_service(tmp_path, enable_auto_fix=True)
    for _ in range(2):
        run = triage_sample(service, "lint_format")
        fix_notes = [n for n in run["notifications"]
                     if n["event"] == EVENT_FIX_SOLVED]
        assert fix_notes[0]["status"] == "dry_run"


def test_never_notify_twice_for_same_run_event(tmp_path):
    _, service = make_service(tmp_path)
    run = triage_sample(service, "dependency")
    again = service.notifier.notify(EVENT_BIG_ISSUE, run)
    assert again[0]["status"] == "skipped_duplicate"


def test_channels_off_means_no_notifications_no_calls(tmp_path, monkeypatch):
    def explode(*args, **kwargs):
        raise AssertionError("HTTP must not be called when channels are off")
    monkeypatch.setattr(notifications_module.httpx, "post", explode)
    _, service = make_service(tmp_path, notify_channels="")
    run = triage_sample(service, "dependency")
    assert run["notifications"] == []
    assert service.repo.list_notifications() == []


# --- Telegram / WhatsApp adapters (mocked HTTP) -----------------------------

class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {"ok": True}

    def json(self):
        return self._payload


def test_telegram_request_shape_and_sent_status(tmp_path, monkeypatch):
    calls = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.update(url=url, json=json, headers=headers)
        return FakeResponse(200, {"ok": True, "result": {"message_id": 1}})

    monkeypatch.setattr(notifications_module.httpx, "post", fake_post)
    _, service = make_service(
        tmp_path, notify_channels="telegram", notify_dry_run=False,
        telegram_bot_token="fake-bot-token", telegram_chat_id="424242")
    run = triage_sample(service, "dependency")
    note = run["notifications"][0]
    assert note["channel"] == "telegram" and note["status"] == "sent"
    assert calls["url"] == "https://api.telegram.org/botfake-bot-token/sendMessage"
    assert calls["json"]["chat_id"] == "424242"
    assert "Big CI issue" in calls["json"]["text"]
    # The token appears in the request URL only — never in stored records.
    assert "fake-bot-token" not in json.dumps(note)


def test_telegram_failure_never_breaks_triage(tmp_path, monkeypatch):
    def failing_post(url, json=None, headers=None, timeout=None):
        raise httpx.ConnectError("boom", request=httpx.Request("POST", url))

    monkeypatch.setattr(notifications_module.httpx, "post", failing_post)
    _, service = make_service(
        tmp_path, notify_channels="telegram", notify_dry_run=False,
        telegram_bot_token="fake-bot-token", telegram_chat_id="424242")
    run = triage_sample(service, "dependency")  # must not raise
    assert run["category"] == "dependency"
    note = run["notifications"][0]
    assert note["status"] == "failed"
    assert "fake-bot-token" not in note["detail"]


def test_dry_run_default_blocks_real_sends(tmp_path, monkeypatch):
    def explode(*args, **kwargs):
        raise AssertionError("dry-run must not call the Telegram API")
    monkeypatch.setattr(notifications_module.httpx, "post", explode)
    _, service = make_service(
        tmp_path, notify_channels="telegram", notify_dry_run=True,
        telegram_bot_token="fake-bot-token", telegram_chat_id="424242")
    run = triage_sample(service, "dependency")
    assert run["notifications"][0]["status"] == "dry_run"


def test_unconfigured_channel_is_skipped_not_failed(tmp_path):
    _, service = make_service(
        tmp_path, notify_channels="telegram", notify_dry_run=False)
    run = triage_sample(service, "dependency")
    assert run["notifications"][0]["status"] == "skipped_unconfigured"


def test_whatsapp_text_request_shape(tmp_path, monkeypatch):
    calls = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.update(url=url, json=json, headers=headers)
        return FakeResponse(200, {"messages": [{"id": "wamid.1"}]})

    monkeypatch.setattr(notifications_module.httpx, "post", fake_post)
    _, service = make_service(
        tmp_path, notify_channels="whatsapp", notify_dry_run=False,
        whatsapp_access_token="fake-wa-token",
        whatsapp_phone_number_id="123456789", whatsapp_to="919876543210")
    run = triage_sample(service, "test_failure")
    note = run["notifications"][0]
    assert note["channel"] == "whatsapp" and note["status"] == "sent"
    assert calls["url"] == "https://graph.facebook.com/v21.0/123456789/messages"
    assert calls["headers"]["Authorization"] == "Bearer fake-wa-token"
    assert calls["json"]["messaging_product"] == "whatsapp"
    assert calls["json"]["to"] == "919876543210"
    assert calls["json"]["type"] == "text"
    assert "Big CI issue" in calls["json"]["text"]["body"]
    assert "fake-wa-token" not in json.dumps(note)


def test_whatsapp_template_request_shape(tmp_path, monkeypatch):
    calls = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.update(url=url, json=json, headers=headers)
        return FakeResponse(200, {"messages": [{"id": "wamid.2"}]})

    monkeypatch.setattr(notifications_module.httpx, "post", fake_post)
    _, service = make_service(
        tmp_path, notify_channels="whatsapp", notify_dry_run=False,
        whatsapp_access_token="fake-wa-token",
        whatsapp_phone_number_id="123456789", whatsapp_to="919876543210",
        whatsapp_template_name="ci_alert", whatsapp_template_language="en")
    triage_sample(service, "dependency")
    payload = calls["json"]
    assert payload["type"] == "template"
    assert payload["template"]["name"] == "ci_alert"
    param = payload["template"]["components"][0]["parameters"][0]["text"]
    assert "Big CI issue" in param and "\n" not in param


# --- API / dashboard surface ------------------------------------------------

def test_notifications_api_and_test_button(tmp_path):
    settings, service = make_service(tmp_path)
    client = TestClient(create_app(settings, service))

    resp = client.post("/api/samples/dependency/triage")
    assert resp.status_code == 200
    assert resp.json()["notifications"][0]["event"] == EVENT_BIG_ISSUE

    data = client.get("/api/notifications").json()
    channels = {c["channel"]: c for c in data["channels"]}
    assert channels["dry-run"]["selected"] is True
    assert channels["telegram"]["configured"] is False
    assert channels["whatsapp"]["configured"] is False
    assert data["notifications"][0]["status"] == "dry_run"
    # Channel status must never leak credential values.
    assert "token" not in json.dumps(data["channels"]).lower()

    test = client.post("/api/notifications/test")
    assert test.status_code == 200
    record = test.json()["notifications"][0]
    assert record["event"] == "test" and record["status"] == "dry_run"
    assert "test notification" in record["message"]

    health = client.get("/health").json()
    assert health["notify_dry_run"] is True
    assert {c["channel"] for c in health["notify_channels"]} == {
        "dry-run", "telegram", "whatsapp"}
    page = client.get("/").text
    assert 'id="testNotifyBtn"' in page and 'id="notifications"' in page

    metrics = client.get("/api/metrics").json()
    assert metrics["notifications_by_status"]["dry_run"] >= 2


def _webhook(client, payload, delivery):
    body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json",
               "X-GitHub-Event": "workflow_run",
               "X-GitHub-Delivery": delivery,
               "X-Hub-Signature-256": sign("test-webhook-secret", body)}
    return client.post("/webhooks/github", content=body, headers=headers)


def test_webhook_success_sends_resolved_once(tmp_path):
    settings, service = make_service(tmp_path)
    client = TestClient(create_app(settings, service))
    log_text, _ = load_sample("dependency")
    payload = {
        "action": "completed",
        "workflow_run": {"id": 1, "name": "CI", "conclusion": "failure",
                         "head_branch": "main", "head_sha": "abc"},
        "repository": {"full_name": "demo/sample-repo"},
        "log_text": log_text,
    }
    assert _webhook(client, payload, "fail-1").status_code == 201

    payload["workflow_run"] = {**payload["workflow_run"], "id": 2,
                               "conclusion": "success"}
    resp = _webhook(client, payload, "ok-1")
    assert resp.status_code == 200
    assert resp.json()["status"] == "resolved_notified"
    records = [n for n in service.repo.list_notifications()
               if n["event"] == EVENT_RESOLVED]
    assert len(records) == 1 and records[0]["status"] == "dry_run"
    assert "green again" in records[0]["message"]

    # Redelivery of the same GitHub success run does not re-notify:
    # exactly one sent message total, the repeat is skipped_duplicate.
    resp = _webhook(client, payload, "ok-2")
    assert resp.status_code == 202 and resp.json()["status"] == "ignored"
    success_notes = [n for n in service.repo.list_notifications()
                     if n["event"] in (EVENT_RESOLVED, EVENT_PIPELINE_PASSED)]
    assert [n["status"] for n in success_notes] == ["skipped_duplicate", "dry_run"]
    assert success_notes[1]["event"] == EVENT_RESOLVED


def _success_payload(run_id=7):
    return {
        "action": "completed",
        "workflow_run": {"id": run_id, "name": "CI", "conclusion": "success",
                         "head_branch": "main", "head_sha": "abc",
                         "html_url": f"https://github.com/demo/sample-repo/actions/runs/{run_id}"},
        "repository": {"full_name": "demo/sample-repo"},
    }


def test_webhook_success_without_failure_sends_pipeline_passed(tmp_path):
    settings, service = make_service(tmp_path)
    assert settings.notify_on_success is True
    client = TestClient(create_app(settings, service))
    resp = _webhook(client, _success_payload(), "ok-plain-1")
    assert resp.status_code == 200
    assert resp.json()["status"] == "success_notified"
    records = [n for n in service.repo.list_notifications()
               if n["event"] == EVENT_PIPELINE_PASSED]
    assert len(records) == 1 and records[0]["status"] == "dry_run"
    message = records[0]["message"]
    assert message.startswith("✅ Pipeline passed")
    assert "demo/sample-repo · CI" in message
    assert "Branch: main" in message
    assert "actions/runs/7" in message
    # Same GitHub run redelivered: no second message.
    resp = _webhook(client, _success_payload(), "ok-plain-2")
    assert resp.status_code == 202 and resp.json()["status"] == "ignored"
    sent = [n for n in service.repo.list_notifications()
            if n["event"] == EVENT_PIPELINE_PASSED
            and n["status"] in ("sent", "dry_run")]
    assert len(sent) == 1


def test_success_after_failure_sends_exactly_one_message(tmp_path):
    settings, service = make_service(tmp_path)
    client = TestClient(create_app(settings, service))
    log_text, _ = load_sample("dependency")
    failure = {
        "action": "completed",
        "workflow_run": {"id": 1, "name": "CI", "conclusion": "failure",
                         "head_branch": "main", "head_sha": "abc"},
        "repository": {"full_name": "demo/sample-repo"},
        "log_text": log_text,
    }
    assert _webhook(client, failure, "fail-x").status_code == 201
    resp = _webhook(client, _success_payload(run_id=2), "ok-x")
    assert resp.status_code == 200
    assert resp.json()["status"] == "resolved_notified"
    success_notes = [n for n in service.repo.list_notifications()
                     if n["event"] in (EVENT_RESOLVED, EVENT_PIPELINE_PASSED)
                     and n["status"] in ("sent", "dry_run")]
    assert len(success_notes) == 1
    assert success_notes[0]["event"] == EVENT_RESOLVED
    assert "green again" in success_notes[0]["message"]


def test_notify_on_success_false_sends_no_plain_passed(tmp_path):
    settings, service = make_service(tmp_path, notify_on_success=False)
    client = TestClient(create_app(settings, service))
    resp = _webhook(client, _success_payload(), "ok-off-1")
    assert resp.status_code == 202 and resp.json()["status"] == "ignored"
    assert service.repo.list_notifications() == []
    # Resolved-after-failure still works with the setting off.
    log_text, _ = load_sample("dependency")
    failure = {
        "action": "completed",
        "workflow_run": {"id": 1, "name": "CI", "conclusion": "failure",
                         "head_branch": "main", "head_sha": "abc"},
        "repository": {"full_name": "demo/sample-repo"},
        "log_text": log_text,
    }
    assert _webhook(client, failure, "fail-off").status_code == 201
    resp = _webhook(client, _success_payload(run_id=2), "ok-off-2")
    assert resp.status_code == 200
    assert resp.json()["status"] == "resolved_notified"
    assert not [n for n in service.repo.list_notifications()
                if n["event"] == EVENT_PIPELINE_PASSED]


def test_ordinary_failure_notifies_diagnosis_by_default(tmp_path):
    # Final design: no self-fix, but Vishal always hears the problem.
    settings, service = make_service(tmp_path)
    assert settings.enable_auto_fix is False
    run = triage_sample(service, "lint_format")  # propose_pr=True in helper
    assert run["patch"] is None
    assert run["patch_status"] == "none"
    assert run["pr_status"] == "none" and run["pr_url"] is None
    assert events(run) == [EVENT_DIAGNOSIS]
    message = run["notifications"][0]["message"]
    assert "Pipeline failed" in message
    assert "Problem:" in message and "Suggested:" in message
    assert "Error:" in message
