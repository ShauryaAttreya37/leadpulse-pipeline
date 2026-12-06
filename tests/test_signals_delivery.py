import httpx
import pytest

from app.signals import delivery
from app.signals.clients import ClientConfig
from app.signals.delivery import SIGNAL_HEADERS, push_to_sheet, send_slack_digest
from app.signals.feed import run_client
from app.signals.store import SignalStore
from tests.test_signals_pipeline import TODAY, _signal, mock_socrata


class FakeWorksheet:
    def __init__(self, rows=None):
        self.rows = rows or []

    def row_values(self, n):
        return self.rows[n - 1] if len(self.rows) >= n else []

    def col_values(self, n):
        return [row[n - 1] if len(row) >= n else "" for row in self.rows]

    def update(self, range_name, values, value_input_option):
        assert value_input_option == "RAW"
        if self.rows:
            self.rows[0] = values[0]
        else:
            self.rows.append(values[0])

    def freeze(self, rows):
        pass

    def batch_update(self, updates, value_input_option):
        for update in updates:
            row_number = int(update["range"].split(":")[0][1:])
            self.rows[row_number - 1] = update["values"][0]

    def append_rows(self, rows, value_input_option, table_range):
        self.rows.extend(rows)


class FakeSpreadsheet:
    def __init__(self, worksheet=None):
        self.ws = worksheet

    def worksheet(self, title):
        import gspread
        if self.ws is None:
            raise gspread.WorksheetNotFound(title)
        return self.ws

    def add_worksheet(self, title, rows, cols):
        self.ws = FakeWorksheet()
        return self.ws


@pytest.fixture
def fake_sheets(monkeypatch, tmp_path):
    import gspread
    creds = tmp_path / "sa.json"
    creds.write_text("{}")
    monkeypatch.setattr(delivery.settings, "GOOGLE_SERVICE_ACCOUNT_FILE", str(creds))
    spreadsheet = FakeSpreadsheet()
    monkeypatch.setattr(gspread, "service_account", lambda filename: type("C", (), {"open_by_key": lambda self, k: spreadsheet})())
    return spreadsheet


class TestPushToSheet:
    async def test_not_configured_without_sheet_or_credentials(self):
        assert (await push_to_sheet(None, [_signal("k1")]))["status"] == "not_configured"
        assert (await push_to_sheet("sheet", [_signal("k1")]))["status"] == "not_configured"

    async def test_creates_tab_then_upserts_on_key(self, fake_sheets):
        first = await push_to_sheet("sheet", [_signal("k1"), _signal("k2")])
        second = await push_to_sheet("sheet", [_signal("k1", score=99), _signal("k3")])
        rows = fake_sheets.ws.rows
        assert rows[0] == SIGNAL_HEADERS
        assert (first["appended"], second["updated"], second["appended"]) == (2, 1, 1)
        assert [r[-1] for r in rows[1:]] == ["k1", "k2", "k3"]
        assert rows[1][0] == 99

    async def test_empty_feed_is_skipped(self, fake_sheets):
        assert (await push_to_sheet("sheet", []))["status"] == "skipped"

    async def test_google_errors_are_reported_not_raised(self, monkeypatch, fake_sheets):
        import gspread
        def boom(filename):
            raise RuntimeError("quota")
        monkeypatch.setattr(gspread, "service_account", boom)
        result = await push_to_sheet("sheet", [_signal("k1")])
        assert result["status"] == "failed" and "quota" in result["error"]


class TestSlack:
    async def test_not_configured(self):
        async with httpx.AsyncClient() as http:
            assert (await send_slack_digest(http, None, {}))["status"] == "not_configured"

    @pytest.mark.parametrize("code,expected", [(200, "delivered"), (500, "failed")])
    async def test_reports_outcome(self, code, expected):
        transport = httpx.MockTransport(lambda request: httpx.Response(code))
        async with httpx.AsyncClient(transport=transport) as http:
            assert (await send_slack_digest(http, "https://hooks.slack.com/x", {}))["status"] == expected


class TestRunClientSlackFailure:
    async def test_failed_slack_keeps_signals_pending_for_next_run(self, tmp_path):
        store = SignalStore(db_path=str(tmp_path / "s.db"))
        client = ClientConfig(id="acme", name="Acme", cities=["Austin"], slack_webhook_url="https://hooks.slack.com/x")

        def handler(request):
            if request.url.host == "hooks.slack.com":
                return httpx.Response(500)
            return mock_socrata([]).handle_request(request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            first = await run_client(client, store, http, tmp_path, today=TODAY)
            second = await run_client(client, store, http, tmp_path, today=TODAY)
        assert first["slack"] == "failed" and first["errors"]
        assert second["new"] == first["new"] > 0
