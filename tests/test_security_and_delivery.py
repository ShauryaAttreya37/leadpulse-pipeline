"""
Regression tests for:
1. Lead-data endpoints require an API key (and fail closed when none is configured).
2. Delivery status reflects what Google Sheets / Slack actually confirmed.
3. Repeat runs upsert Google Sheets rows instead of appending duplicates.
All lead data here is synthetic (example.com / 555-01xx numbers).
"""
import csv
import re
import httpx
import pytest
from httpx import AsyncClient, ASGITransport

import app.main as main_module
import app.integrations.slack as slack_module
from app.main import app, JOBS, execute_scraping_pipeline
from app.config import settings
from app.models import LeadBase, ScrapeJobRequest
from app.integrations.google_sheets import GoogleSheetsClient, HEADERS, KEY_COLUMN_INDEX
from app.integrations.slack import SlackNotifier

REAL_ASYNC_CLIENT = httpx.AsyncClient

PROTECTED_ROUTES = [
    ("GET", "/leads"),
    ("GET", "/leads/export/csv"),
    ("GET", "/stats"),
    ("GET", "/jobs/any-job-id"),
    ("POST", "/webhook/trigger"),
    ("POST", "/webhook/ingest"),
]


def synthetic_lead(n: int, **overrides) -> LeadBase:
    fields = dict(
        name=f"Synthetic Brokerage {n} LLC",
        category="Commercial Brokerage",
        website=f"https://synthetic-brokerage-{n}.example.com",
        phone=f"(512) 555-01{n:02d}",
        email=f"hello@synthetic-brokerage-{n}.example.com",
        city="Austin",
        state="TX",
    )
    fields.update(overrides)
    return LeadBase(**fields)


class FakeWorksheet:
    """In-memory stand-in for a gspread Worksheet; stores cells as strings like the real API."""

    def __init__(self, fail_on_write: bool = False):
        self.rows = []
        self.fail_on_write = fail_on_write
        self.input_options = set()

    @staticmethod
    def _row_number(a1_range: str) -> int:
        return int(re.match(r"[A-Z]+(\d+)", a1_range).group(1))

    def _set_row(self, row_number: int, values):
        while len(self.rows) < row_number:
            self.rows.append([])
        self.rows[row_number - 1] = [str(v) for v in values]

    def _check_writable(self, value_input_option):
        if self.fail_on_write:
            raise RuntimeError("APIError: [403] The caller does not have permission")
        self.input_options.add(value_input_option)

    def row_values(self, row_number):
        return list(self.rows[row_number - 1]) if len(self.rows) >= row_number else []

    def col_values(self, col):
        return [r[col - 1] if len(r) >= col else "" for r in self.rows]

    def update(self, range_name, values, value_input_option):
        self._check_writable(value_input_option)
        self._set_row(self._row_number(range_name), values[0])

    def freeze(self, rows):
        pass

    def batch_update(self, data, value_input_option):
        self._check_writable(value_input_option)
        for item in data:
            self._set_row(self._row_number(item["range"]), item["values"][0])

    def append_rows(self, rows, value_input_option, table_range):
        self._check_writable(value_input_option)
        self.rows.extend([[str(v) for v in row] for row in rows])

    def data_rows(self):
        return self.rows[1:]


def attach_fake_sheet(tmp_path, worksheet: FakeWorksheet) -> GoogleSheetsClient:
    """Configures the app's Sheets client to talk to the in-memory worksheet."""
    creds = tmp_path / "service_account.json"
    creds.write_text("{}")
    worksheet._set_row(1, HEADERS)
    client = GoogleSheetsClient()
    client.creds_file = str(creds)
    client._worksheet = worksheet
    main_module._sheets_client = client
    return client


def fake_slack(monkeypatch, status_code: int = 200):
    """Routes the Slack notifier through an httpx MockTransport and records posted payloads."""
    posted = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(request)
        return httpx.Response(status_code, text="ok" if status_code == 200 else "invalid_token")

    monkeypatch.setattr(
        slack_module.httpx, "AsyncClient",
        lambda **kwargs: REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kwargs)
    )
    monkeypatch.setattr(settings, "SLACK_WEBHOOK_URL", "https://hooks.slack.com/services/TEST/TEST/TEST")
    main_module._slack_notifier = SlackNotifier()
    return posted


async def run_pipeline_with(monkeypatch, leads) -> dict:
    """Runs the real background pipeline with the browser scrape replaced by a fixed lead list."""
    async def fake_scrape(self, **kwargs):
        return [lead.model_copy() for lead in leads]

    monkeypatch.setattr(main_module.RealEstateScraper, "scrape", fake_scrape)
    job_id = f"test-{len(JOBS)}"
    JOBS[job_id] = {"job_id": job_id, "status": "queued", "query": "q", "location": "Austin, TX", "delivery": {}}
    await execute_scraping_pipeline(job_id, ScrapeJobRequest(enrich_contacts=False))
    return JOBS[job_id]


# ------------------------------------------------------------------ auth

@pytest.mark.asyncio
@pytest.mark.parametrize("method,path", PROTECTED_ROUTES)
async def test_protected_routes_reject_missing_key(method, path):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.request(method, path, json={"name": "x"})
    assert resp.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("method,path", PROTECTED_ROUTES)
async def test_protected_routes_fail_closed_without_configured_key(monkeypatch, method, path):
    monkeypatch.setattr(settings, "API_KEY", None)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.request(method, path, json={"name": "x"}, headers={"X-API-Key": "anything"})
    assert resp.status_code == 503


@pytest.mark.asyncio
async def test_lead_data_readable_with_valid_key(isolate_test_database, auth_headers):
    isolate_test_database.check_and_upsert(synthetic_lead(1))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=auth_headers) as client:
        assert (await client.get("/leads")).status_code == 200
        assert (await client.get("/stats")).status_code == 200
        assert "Synthetic Brokerage 1" in (await client.get("/leads/export/csv")).text


@pytest.mark.asyncio
async def test_auth_disabled_flag_allows_local_development(monkeypatch):
    monkeypatch.setattr(settings, "API_KEY", None)
    monkeypatch.setattr(settings, "AUTH_DISABLED", True)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/leads")).status_code == 200


@pytest.mark.asyncio
async def test_health_is_public_and_reports_auth_state():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        data = (await client.get("/health")).json()
    assert data["api_key_auth_enabled"] is True
    assert data["google_sheets_configured"] is False
    assert data["slack_webhook_configured"] is False


# ------------------------------------------------------------------ delivery status

@pytest.mark.asyncio
async def test_unconfigured_destinations_are_not_reported_as_delivered(monkeypatch, isolate_test_database):
    job = await run_pipeline_with(monkeypatch, [synthetic_lead(1)])
    assert job["delivery"]["slack"]["status"] == "not_configured"
    assert job["delivery"]["sheets"]["status"] == "not_configured"
    assert job["leads"][0]["pushed_to_slack"] is False
    assert job["leads"][0]["pushed_to_sheets"] is False


@pytest.mark.asyncio
async def test_slack_rejection_reports_failure_and_retries_next_run(monkeypatch, isolate_test_database):
    posted_rejected = fake_slack(monkeypatch, status_code=403)
    job = await run_pipeline_with(monkeypatch, [synthetic_lead(1)])
    assert job["status"] == "completed_with_errors"
    assert job["delivery"]["slack"]["status"] == "failed"
    assert "HTTP 403" in job["delivery"]["slack"]["errors"][0]
    assert job["leads"][0]["pushed_to_slack"] is False

    posted_ok = fake_slack(monkeypatch, status_code=200)
    job2 = await run_pipeline_with(monkeypatch, [synthetic_lead(1)])
    assert job2["delivery"]["slack"]["alerts"]["delivered"] == 1  # the earlier failure is retried
    assert job2["status"] == "completed"
    assert len(posted_rejected) == 2 and len(posted_ok) == 2  # alert + summary each run


@pytest.mark.asyncio
async def test_slack_alerts_not_repeated_for_already_notified_leads(monkeypatch, isolate_test_database):
    posted = fake_slack(monkeypatch)
    await run_pipeline_with(monkeypatch, [synthetic_lead(1), synthetic_lead(2)])
    job2 = await run_pipeline_with(monkeypatch, [synthetic_lead(1), synthetic_lead(2)])
    assert job2["delivery"]["slack"]["alerts"]["delivered"] == 0
    assert job2["delivery"]["slack"]["already_notified"] == 2
    assert len(posted) == 2 + 1 + 1  # two alerts + summary on run 1, summary only on run 2


@pytest.mark.asyncio
async def test_sheets_failure_reported_and_leads_left_unsynced(monkeypatch, tmp_path, isolate_test_database):
    attach_fake_sheet(tmp_path, FakeWorksheet(fail_on_write=True))
    job = await run_pipeline_with(monkeypatch, [synthetic_lead(1)])
    assert job["status"] == "completed_with_errors"
    assert job["delivery"]["sheets"]["status"] == "failed"
    assert "403" in job["delivery"]["sheets"]["error"]
    assert job["leads"][0]["pushed_to_sheets"] is False


# ------------------------------------------------------------------ Sheets upsert

@pytest.mark.asyncio
async def test_repeat_runs_update_sheet_rows_without_duplicates(monkeypatch, tmp_path, isolate_test_database):
    sheet = FakeWorksheet()
    attach_fake_sheet(tmp_path, sheet)

    job1 = await run_pipeline_with(monkeypatch, [synthetic_lead(1), synthetic_lead(2), synthetic_lead(3)])
    sheets1 = job1["delivery"]["sheets"]
    assert (sheets1["status"], sheets1["appended"], sheets1["updated"]) == ("synced", 3, 0)
    assert all(lead["pushed_to_sheets"] for lead in job1["leads"])

    # Run 2: same leads (one now with a newly found LinkedIn) plus one brand-new lead
    enriched = synthetic_lead(2, social_linkedin="https://www.linkedin.com/company/synthetic-2")
    job2 = await run_pipeline_with(monkeypatch, [synthetic_lead(1), enriched, synthetic_lead(3), synthetic_lead(4)])
    sheets2 = job2["delivery"]["sheets"]
    assert (sheets2["status"], sheets2["appended"], sheets2["updated"]) == ("synced", 1, 3)

    rows = sheet.data_rows()
    keys = [r[KEY_COLUMN_INDEX] for r in rows]
    assert len(rows) == 4 and len(set(keys)) == 4
    times_seen = {r[1]: r[HEADERS.index("Times Seen")] for r in rows}
    assert times_seen["Synthetic Brokerage 1 LLC"] == "2"
    assert times_seen["Synthetic Brokerage 4 LLC"] == "1"
    linkedin = {r[1]: r[HEADERS.index("LinkedIn Profile")] for r in rows}
    assert linkedin["Synthetic Brokerage 2 LLC"] == "https://www.linkedin.com/company/synthetic-2"


@pytest.mark.asyncio
async def test_duplicates_within_one_batch_produce_one_row(monkeypatch, tmp_path, isolate_test_database):
    sheet = FakeWorksheet()
    attach_fake_sheet(tmp_path, sheet)
    variant = synthetic_lead(
        1, name="Synthetic Brokerage 1 (Downtown Office)",
        website="https://www.synthetic-brokerage-1.example.com/?utm_source=directory"
    )
    job = await run_pipeline_with(monkeypatch, [synthetic_lead(1), variant])
    assert job["new_leads_saved"] == 1 and job["duplicates_filtered"] == 1
    assert len(sheet.data_rows()) == 1
    assert sheet.data_rows()[0][HEADERS.index("Times Seen")] == "2"


@pytest.mark.asyncio
async def test_sheet_writes_use_raw_input_to_block_formula_injection(monkeypatch, tmp_path, isolate_test_database):
    sheet = FakeWorksheet()
    attach_fake_sheet(tmp_path, sheet)
    await run_pipeline_with(monkeypatch, [synthetic_lead(1, name='=IMPORTXML("https://evil.example","//a")')])
    assert sheet.input_options == {"RAW"}


@pytest.mark.asyncio
async def test_repeat_ingest_updates_existing_sheet_row(tmp_path, auth_headers):
    sheet = FakeWorksheet()
    attach_fake_sheet(tmp_path, sheet)
    payload = synthetic_lead(7).model_dump()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=auth_headers) as client:
        first = (await client.post("/webhook/ingest", json=payload)).json()
        second = (await client.post("/webhook/ingest", json=payload)).json()
    assert first["delivery"]["sheets"]["appended"] == 1
    assert second["action"] == "duplicate_updated"
    assert second["delivery"]["sheets"]["updated"] == 1
    assert len(sheet.data_rows()) == 1


@pytest.mark.asyncio
async def test_local_mirror_is_upserted_and_legacy_layout_preserved(monkeypatch, tmp_path, isolate_test_database):
    mirror = tmp_path / "google_sheets_live_mirror.csv"
    mirror.write_text("Lead ID,Business Name\n1,Old Row\n")
    await run_pipeline_with(monkeypatch, [synthetic_lead(1)])
    await run_pipeline_with(monkeypatch, [synthetic_lead(1)])
    with open(mirror, newline="") as f:
        rows = list(csv.reader(f))
    assert rows[0] == HEADERS
    assert len(rows) == 2
    assert (tmp_path / "google_sheets_live_mirror.legacy.csv").exists()


class FakeSpreadsheet:
    def __init__(self, worksheet):
        self.sheet1 = worksheet


@pytest.mark.asyncio
async def test_empty_sheet_gets_header_row_then_rows(monkeypatch, tmp_path, isolate_test_database):
    import gspread
    sheet = FakeWorksheet()
    fake_client = type("C", (), {"open_by_key": lambda self, key: FakeSpreadsheet(sheet)})()
    monkeypatch.setattr(gspread, "service_account", lambda filename: fake_client)
    creds = tmp_path / "service_account.json"
    creds.write_text("{}")
    monkeypatch.setattr(settings, "GOOGLE_SERVICE_ACCOUNT_FILE", str(creds))
    monkeypatch.setattr(settings, "GOOGLE_SHEET_ID", "synthetic-sheet-id")
    main_module._sheets_client = GoogleSheetsClient()

    job = await run_pipeline_with(monkeypatch, [synthetic_lead(1)])
    assert job["delivery"]["sheets"]["status"] == "synced"
    assert sheet.rows[0] == HEADERS
    assert len(sheet.data_rows()) == 1


@pytest.mark.asyncio
async def test_sheet_with_foreign_layout_is_not_overwritten(monkeypatch, tmp_path, isolate_test_database):
    import gspread
    sheet = FakeWorksheet()
    sheet._set_row(1, ["Lead ID", "Business Name"])
    sheet._set_row(2, ["1", "Row from an older layout"])
    fake_client = type("C", (), {"open_by_key": lambda self, key: FakeSpreadsheet(sheet)})()
    monkeypatch.setattr(gspread, "service_account", lambda filename: fake_client)
    creds = tmp_path / "service_account.json"
    creds.write_text("{}")
    monkeypatch.setattr(settings, "GOOGLE_SERVICE_ACCOUNT_FILE", str(creds))
    monkeypatch.setattr(settings, "GOOGLE_SHEET_ID", "synthetic-sheet-id")
    main_module._sheets_client = GoogleSheetsClient()

    job = await run_pipeline_with(monkeypatch, [synthetic_lead(1)])
    assert job["delivery"]["sheets"]["status"] == "failed"
    assert "different column layout" in job["delivery"]["sheets"]["error"]
    assert sheet.rows[0] == ["Lead ID", "Business Name"]


@pytest.mark.asyncio
async def test_csv_export_neutralises_formulas(isolate_test_database, auth_headers):
    isolate_test_database.check_and_upsert(synthetic_lead(1, name="=HYPERLINK(\"https://evil.example\")"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=auth_headers) as client:
        text = (await client.get("/leads/export/csv")).text
    assert "'=HYPERLINK" in text
