import pytest
import tempfile
import os
import app.main as main_module
from app.config import settings
from app.deduper import LeadDeduper
from app.integrations.google_sheets import GoogleSheetsClient
from app.integrations.slack import SlackNotifier

TEST_API_KEY = "test-suite-api-key"


@pytest.fixture(autouse=True)
def isolate_environment(tmp_path, monkeypatch):
    """
    Points every test at a throwaway data directory with no real Google/Slack
    credentials, and enables API key auth with a known test key.
    """
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "GOOGLE_SERVICE_ACCOUNT_FILE", None)
    monkeypatch.setattr(settings, "GOOGLE_SHEET_ID", None)
    monkeypatch.setattr(settings, "SLACK_WEBHOOK_URL", None)
    monkeypatch.setattr(settings, "API_KEY", TEST_API_KEY)
    monkeypatch.setattr(settings, "WEBHOOK_SECRET_TOKEN", None)
    monkeypatch.setattr(settings, "AUTH_DISABLED", False)
    monkeypatch.setattr(main_module, "_sheets_client", GoogleSheetsClient())
    monkeypatch.setattr(main_module, "_slack_notifier", SlackNotifier())
    yield


@pytest.fixture(autouse=True)
def isolate_test_database(isolate_environment):
    """
    Ensures every test runs against a clean, isolated SQLite database
    so tests remain 100% deterministic and free of state pollution.
    """
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        temp_db_path = f.name

    test_deduper = LeadDeduper(db_path=temp_db_path)
    old_deduper = main_module._deduper
    main_module._deduper = test_deduper

    yield test_deduper

    # Teardown
    main_module._deduper = old_deduper
    for ext in ["", "-wal", "-shm"]:
        p = temp_db_path + ext
        if os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


@pytest.fixture
def auth_headers():
    return {"X-API-Key": TEST_API_KEY}
