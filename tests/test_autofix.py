"""Auto-fix PR feature tests: /api/report fix generation, coding-error
diagnosis-only rule, English Telegram messages, client script serving.
Telegram HTTP and the LLM are mocked; no real sends or AI calls."""
import base64
import json

from fastapi.testclient import TestClient

from app import notifications as notifications_module
from app.autofix import build_autofix
from app.autofix_client import CLIENT_SCRIPT
from app.config import Settings
from app.llm import LLMResult
from app.main import create_app
from app.models import Category, Diagnosis
from app.parser import parse_log
from app.service import TriageService
from app.storage import RunRepository

LINT_LOG = "app/main.py:1:8: F401 `os` imported but unused\nerror: lint failed\n"
LINT_SOURCE = "import os\nimport sys\n\nprint(sys.argv)\n"
TEST_LOG = (
    "FAIL  src/billing.test.ts > discount applies\n"
    "AssertionError: expected 90 to be 80\n"
    "- Expected\n+ Received\n"
    "error: script \"test\" exited with code 1\n"
)


class FakeResponse:
    status_code = 200

    def json(self):
        return {"ok": True, "result": {"message_id": 1}}


class FakeLLM:
    """Prompt-aware fake: diagnosis reply vs fix reply."""

    name = "fake-llm"

    def __init__(self, diagnosis, fix):
        self.diagnosis = diagnosis
        self.fix = fix
        self.prompts = []

    def complete(self, prompt, max_output_tokens=500):
        self.prompts.append(prompt)
        if "corrected_content" in prompt:
            return LLMResult(json.dumps(self.fix), 100, 50)
        return LLMResult(json.dumps(self.diagnosis), 80, 40)


def make_client(tmp_path, monkeypatch, llm=None, **overrides):
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append({"url": url, "json": json})
        return FakeResponse()

    monkeypatch.setattr(notifications_module.httpx, "post", fake_post)
    kwargs = dict(
        database_path=str(tmp_path / "test.db"),
        notify_channels="telegram",
        notify_dry_run=False,
        telegram_bot_token="fake-bot-token",
        telegram_chat_id="111111",
    )
    kwargs.update(overrides)
    settings = Settings(**kwargs)
    service = TriageService(settings, RunRepository(settings.database_path),
                            llm_provider=llm)
    return TestClient(create_app(settings, service)), service, calls


def report(client, log, source_path="", source="", **extra):
    data = {"status": "failed", "chat_id": "5037294014",
            "repo": "someone/their-repo", "workflow": "CI",
            "branch": "main", "run_url": "https://example.test/runs/9"}
    data.update(extra)
    files = {"log": ("ci.log", log, "text/plain")}
    if source_path:
        data["source_path"] = source_path
        files["source_file"] = (source_path.rsplit("/", 1)[-1], source,
                                "text/plain")
    return client.post("/api/report", data=data, files=files)


def test_deterministic_unused_import_fix_then_fix_pr_message(tmp_path, monkeypatch):
    client, _, calls = make_client(tmp_path, monkeypatch)
    resp = report(client, LINT_LOG, "app/main.py", LINT_SOURCE)
    assert resp.status_code == 201
    body = resp.json()
    assert body["fixable"] is True
    fix = body["autofix"]
    assert fix["file"] == "app/main.py" and fix["confidence"] >= 0.8
    corrected = base64.b64decode(fix["content_b64"]).decode()
    assert "import os" not in corrected and "import sys" in corrected
    assert body["run"]["patch"] and body["run"]["pr_status"] == "pending_workflow"
    # No diagnosis message yet: the workflow opens the PR first.
    assert calls == []

    pr = client.post("/api/report", data={
        "status": "fix_pr", "chat_id": "5037294014",
        "repo": "someone/their-repo", "workflow": "CI", "branch": "main",
        "run_url": "https://example.test/runs/9",
        "pr_url": "https://github.com/someone/their-repo/pull/7",
        "category": "lint_format", "confidence": "0.95",
        "fix_description": fix["description"]})
    assert pr.status_code == 200
    assert len(calls) == 1
    text = calls[0]["json"]["text"]
    assert "Fix ready" in text
    assert "https://github.com/someone/their-repo/pull/7" in text
    assert "review and merge" in text.lower()


def test_coding_error_is_diagnosis_only_in_english(tmp_path, monkeypatch):
    client, _, calls = make_client(tmp_path, monkeypatch)
    resp = report(client, TEST_LOG, "src/billing.ts",
                  "export const total = 90;\n")
    body = resp.json()
    assert body["fixable"] is False
    assert body["autofix"]["reason"] == "coding_related"
    assert body["run"]["patch"] is None
    assert len(calls) == 1
    text = calls[0]["json"]["text"]
    assert "coding-related error" in text
    assert "no auto-fix was attempted" in text


def test_llm_compile_fix_missing_import(tmp_path, monkeypatch):
    llm = FakeLLM(
        diagnosis={"category": "compile_type", "confidence": 0.92,
                   "root_cause": "NameError: json is not defined.",
                   "suggested_fix": "Add the missing import."},
        fix={"fixable": True, "confidence": 0.9,
             "description": "Add missing json import.",
             "corrected_content": "import json\n\nprint(json.dumps({}))\n"})
    client, _, calls = make_client(tmp_path, monkeypatch, llm=llm)
    log = ("Traceback (most recent call last):\n"
           "  File \"app/tool.py\", line 3, in <module>\n"
           "NameError: name 'json' is not defined\n")
    # Deterministic fixer also handles stdlib imports; use a name it does
    # not auto-import so the LLM path is exercised.
    log = log.replace("json", "httpx")
    llm.fix["corrected_content"] = "import httpx\n\nprint(httpx.get)\n"
    resp = report(client, log, "app/tool.py", "print(httpx.get)\n")
    body = resp.json()
    assert body["fixable"] is True
    corrected = base64.b64decode(body["autofix"]["content_b64"]).decode()
    assert corrected.startswith("import httpx")
    assert calls == []  # fix-ready message waits for the PR


def test_llm_dependency_fix_edits_package_json(tmp_path, monkeypatch):
    source = json.dumps({"name": "demo", "dependencies": {}}, indent=2) + "\n"
    corrected = json.dumps(
        {"name": "demo", "dependencies": {"left-pad": "^1.3.0"}}, indent=2) + "\n"
    llm = FakeLLM(
        diagnosis={"category": "dependency", "confidence": 0.9,
                   "root_cause": "Cannot find module 'left-pad'.",
                   "suggested_fix": "Add left-pad to dependencies."},
        fix={"fixable": True, "confidence": 0.88,
             "description": "Add missing left-pad dependency.",
             "corrected_content": corrected})
    client, _, _ = make_client(tmp_path, monkeypatch, llm=llm)
    log = "error: Cannot find module 'left-pad'\nBuild failed with 1 error\n"
    resp = report(client, log, "package.json", source)
    body = resp.json()
    assert body["fixable"] is True
    assert body["autofix"]["file"] == "package.json"
    assert json.loads(base64.b64decode(body["autofix"]["content_b64"]))


def test_low_confidence_fix_is_diagnosis_only(tmp_path, monkeypatch):
    llm = FakeLLM(
        diagnosis={"category": "compile_type", "confidence": 0.9,
                   "root_cause": "Possible typo.",
                   "suggested_fix": "Check the name."},
        fix={"fixable": True, "confidence": 0.5,
             "description": "Maybe rename.",
             "corrected_content": "print(1)\nprint(2)\n"})
    client, _, calls = make_client(tmp_path, monkeypatch, llm=llm)
    log = "error TS2304: Cannot find name 'totla'\n"
    resp = report(client, log, "src/app.ts", "const total = 1;\nprint(totla);\n")
    body = resp.json()
    assert body["fixable"] is False
    assert body["autofix"]["reason"] == "low_confidence"
    assert len(calls) == 1
    assert "Auto-fix not attempted" in calls[0]["json"]["text"]


def test_no_source_file_means_diagnosis_with_note(tmp_path, monkeypatch):
    client, _, calls = make_client(tmp_path, monkeypatch)
    resp = report(client, LINT_LOG)
    body = resp.json()
    assert body["fixable"] is False
    assert body["autofix"]["reason"] == "source_not_provided"
    assert "source file was not provided" in calls[0]["json"]["text"]


def test_autofix_disabled_by_workflow_flag(tmp_path, monkeypatch):
    # autofix branch loop guard: workflow sends autofix=0.
    client, _, calls = make_client(tmp_path, monkeypatch)
    resp = report(client, LINT_LOG, "app/main.py", LINT_SOURCE, autofix="0")
    body = resp.json()
    assert body["fixable"] is False
    assert len(calls) == 1  # plain diagnosis still sent


def test_fix_validation_rejects_huge_diff_and_env_file(tmp_path):
    settings = Settings(database_path=str(tmp_path / "t.db"))
    diagnosis = Diagnosis(category=Category.COMPILE_TYPE, confidence=0.95,
                          root_cause="x", suggested_fix="y")
    llm = FakeLLM(diagnosis={}, fix={
        "fixable": True, "confidence": 0.95, "description": "rewrite",
        "corrected_content": "\n".join(f"line{i} = {i + 1000}" for i in range(200))})
    source = "\n".join(f"line{i} = {i}" for i in range(200)) + "\n"
    result = build_autofix(diagnosis, "error", "app/big.py", source,
                           settings, llm)
    assert result["fixable"] is False
    assert result["reason"] in ("fix_rejected", "source_too_large")

    env_result = build_autofix(diagnosis, "error", ".env", "A=1\n",
                               settings, llm)
    assert env_result["fixable"] is False
    assert env_result["reason"] == "unsafe_path"

    traversal = build_autofix(diagnosis, "error", "../secret.py", "x=1\n",
                              settings, llm)
    assert traversal["fixable"] is False


def test_client_script_served_and_finds_source(tmp_path, monkeypatch):
    client, _, _ = make_client(tmp_path, monkeypatch)
    resp = client.get("/autofix-client.py")
    assert resp.status_code == 200
    assert "gh" in resp.text and "autofix/" in resp.text
    assert "fix_pr" in resp.text

    namespace = {}
    exec(compile(CLIENT_SCRIPT, "autofix-client.py", "exec"), namespace)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "package.json").write_text('{"name":"x"}\n')
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.ts").write_text("const x = 1;\n")
    find_source = namespace["find_source"]
    assert find_source("error: Cannot find module 'left-pad'") == "package.json"
    assert find_source("src/app.ts(3,5): error TS2304") == "src/app.ts"
    assert find_source(
        "/home/runner/work/repo/repo/src/app.ts:3 error") == "src/app.ts"
    assert find_source("FAIL src/app.test.ts") == ""


def test_parser_keeps_vitest_failure_block():
    parsed = parse_log(TEST_LOG)
    assert "FAIL" in parsed.extract
    assert "expected 90 to be 80" in parsed.extract
    assert "Expected" in parsed.extract and "Received" in parsed.extract
