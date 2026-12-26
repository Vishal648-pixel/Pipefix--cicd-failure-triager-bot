import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.service import TriageService
from app.storage import RunRepository


@pytest.fixture()
def settings(tmp_path):
    return Settings(
        database_path=str(tmp_path / "test.db"),
        github_webhook_secret="test-webhook-secret",
    )


@pytest.fixture()
def service(settings):
    return TriageService(settings, RunRepository(settings.database_path))


@pytest.fixture()
def client(settings, service):
    return TestClient(create_app(settings, service))
