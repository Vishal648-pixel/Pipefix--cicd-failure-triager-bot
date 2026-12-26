import json

from app.github_client import sign
from app.samples import load_sample

SECRET = "test-webhook-secret"


def _webhook_payload(log_text):
    return {
        "action": "completed",
        "workflow_run": {
            "id": 12345, "name": "CI", "conclusion": "failure",
            "head_branch": "main", "head_sha": "abc1234",
        },
        "repository": {"full_name": "demo/sample-repo"},
        "log_text": log_text,
    }


def _post_webhook(client, payload, delivery="delivery-1", secret=SECRET, event="workflow_run"):
    body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json", "X-GitHub-Event": event,
               "X-GitHub-Delivery": delivery}
    if secret is not None:
        headers["X-Hub-Signature-256"] = sign(secret, body)
    return client.post("/webhooks/github", content=body, headers=headers)


def test_health_and_dashboard(client):
    health = client.get("/health")
    assert health.status_code == 200 and health.json()["status"] == "ok"
    page = client.get("/")
    assert page.status_code == 200
    assert "Failure Triager" in page.text
    assert 'id="samples"' in page.text and 'id="triageBtn"' in page.text


def test_sample_triage_flow_and_metrics(client):
    samples = client.get("/api/samples").json()
    assert len(samples) == 7
    run = client.post("/api/samples/lint_format/triage")
    assert run.status_code == 200
    data = run.json()
    assert data["category"] == "lint_format"
    # Diagnosis-only by default: no self-fix patch, no PR.
    assert data["patch"] is None
    assert data["patch_status"] == "none"
    assert data["pr_status"] == "none"

    detail = client.get(f"/api/runs/{data['id']}")
    assert detail.status_code == 200 and detail.json()["id"] == data["id"]
    assert client.get("/api/runs/99999").status_code == 404

    metrics = client.get("/api/metrics").json()
    assert metrics["total_runs"] == 1
    assert metrics["by_category"]["lint_format"] == 1
    assert metrics["diagnosis_rate"] == 1.0
    assert metrics["fix_proposed_rate"] == 0.0


def test_paste_log_triage(client):
    log_text, _ = load_sample("test_failure")
    resp = client.post("/api/triage", json={"log_text": log_text, "repo": "demo/x"})
    assert resp.status_code == 200
    assert resp.json()["category"] == "test_failure"
    assert resp.json()["patch"] is None  # diagnose only
    assert client.post("/api/triage", json={"log_text": ""}).status_code == 422


def test_webhook_accepts_valid_signature(client):
    log_text, _ = load_sample("dependency")
    resp = _post_webhook(client, _webhook_payload(log_text))
    assert resp.status_code == 201
    run = resp.json()["run"]
    assert run["category"] == "dependency"
    assert run["repo"] == "demo/sample-repo"
    assert run["source"] == "webhook"


def test_webhook_rejects_bad_signature(client):
    log_text, _ = load_sample("dependency")
    resp = _post_webhook(client, _webhook_payload(log_text), secret="wrong-secret")
    assert resp.status_code == 401
    resp = _post_webhook(client, _webhook_payload(log_text), secret=None)
    assert resp.status_code == 401


def test_webhook_idempotent_redelivery(client):
    log_text, _ = load_sample("flaky_network")
    first = _post_webhook(client, _webhook_payload(log_text), delivery="dup-1")
    second = _post_webhook(client, _webhook_payload(log_text), delivery="dup-1")
    assert first.status_code == 201
    assert second.status_code == 200
    assert second.json()["status"] == "duplicate"
    assert second.json()["run"]["id"] == first.json()["run"]["id"]
    assert client.get("/api/metrics").json()["total_runs"] == 1


def test_webhook_success_notifies_and_ping(client):
    payload = _webhook_payload("whatever")
    payload["workflow_run"]["conclusion"] = "success"
    resp = _post_webhook(client, payload, delivery="ok-1")
    assert resp.status_code == 200
    assert resp.json()["status"] == "success_notified"
    assert "Pipeline passed" in resp.json()["notifications"][0]["message"]
    resp = _post_webhook(client, {"zen": "hi"}, delivery="ping-1", event="ping")
    assert resp.status_code == 200 and resp.json()["status"] == "pong"
