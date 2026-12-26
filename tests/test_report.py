"""POST /api/report (YAML path) tests. Telegram HTTP mocked; no AI calls
(provider none), no real messages."""
from fastapi.testclient import TestClient

from app import notifications as notifications_module
from app.config import Settings
from app.main import create_app
from app.service import TriageService
from app.storage import RunRepository

LOG = (
    "Run pytest -q\n"
    "FAILED tests/test_billing.py::test_discount_applies - "
    "AssertionError: assert 90 == 80\n"
    "Process completed with exit code 1.\n"
)


class FakeResponse:
    status_code = 200

    def json(self):
        return {"ok": True, "result": {"message_id": 1}}


def make_client(tmp_path, monkeypatch, **overrides):
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append({"url": url, "json": json})
        return FakeResponse()

    monkeypatch.setattr(notifications_module.httpx, "post", fake_post)
    kwargs = dict(
        database_path=str(tmp_path / "test.db"),
        github_webhook_secret="test-secret",
        notify_channels="telegram",
        notify_dry_run=False,
        telegram_bot_token="fake-bot-token",
        telegram_chat_id="111111",  # env owner; report must override
    )
    kwargs.update(overrides)
    settings = Settings(**kwargs)
    service = TriageService(settings, RunRepository(settings.database_path))
    return TestClient(create_app(settings, service)), service, calls


def test_failed_report_sends_diagnosis_to_given_chat_id(tmp_path, monkeypatch):
    client, service, calls = make_client(tmp_path, monkeypatch)
    resp = client.post(
        "/api/report",
        data={"status": "failed", "chat_id": "5037294014",
              "repo": "someone/their-repo", "workflow": "CI",
              "branch": "main", "run_url": "https://example.test/runs/9"},
        files={"log": ("ci.log", LOG, "text/plain")},
    )
    assert resp.status_code == 201
    run = resp.json()["run"]
    assert run["source"] == "report" and run["category"] == "test_failure"
    assert run["patch"] is None and run["pr_status"] == "none"
    assert len(calls) == 1
    assert calls[0]["json"]["chat_id"] == "5037294014"  # not env 111111
    assert "Problem:" in calls[0]["json"]["text"]
    assert run["notifications"][0]["status"] == "sent"


def test_passed_report_sends_passed_message_no_ai(tmp_path, monkeypatch):
    client, service, calls = make_client(tmp_path, monkeypatch)
    resp = client.post(
        "/api/report",
        data={"status": "passed", "chat_id": "5037294014",
              "repo": "someone/their-repo", "workflow": "CI",
              "branch": "main", "run_url": "https://example.test/runs/10"},
    )
    assert resp.status_code == 200
    assert len(calls) == 1
    assert calls[0]["json"]["chat_id"] == "5037294014"
    assert "Pipeline passed" in calls[0]["json"]["text"]
    assert service.repo.list(limit=10) == []  # no triage run, no AI


def test_report_rejects_bad_chat_id_and_status(tmp_path, monkeypatch):
    client, _, calls = make_client(tmp_path, monkeypatch)
    bad_chat = client.post("/api/report",
                           data={"status": "passed", "chat_id": "@vishal"})
    assert bad_chat.status_code == 422
    bad_status = client.post("/api/report",
                             data={"status": "exploded", "chat_id": "123"})
    assert bad_status.status_code == 422
    assert calls == []


def test_report_dry_run_records_without_sending(tmp_path, monkeypatch):
    client, _, calls = make_client(tmp_path, monkeypatch, notify_dry_run=True)
    resp = client.post(
        "/api/report",
        data={"status": "passed", "chat_id": "5037294014",
              "repo": "someone/their-repo", "workflow": "CI"},
    )
    assert resp.status_code == 200
    assert calls == []
    assert resp.json()["notifications"][0]["status"] == "dry_run"
