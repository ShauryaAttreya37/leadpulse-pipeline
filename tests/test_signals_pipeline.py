import csv
import json
from datetime import date

import httpx
import pytest

from app.signals import sources
from app.signals.clients import ClientConfig, load_clients
from app.signals.delivery import SIGNAL_HEADERS, build_slack_digest, signal_to_row, write_csv
from app.signals.feed import build_feed, run_client
from app.signals.models import Signal
from app.signals.store import SignalStore

TODAY = date(2026, 12, 6)

PERMITS = [
    {
        "taxpayer_number": "32000000001", "taxpayer_name": "SYNTHETIC TACOS LLC", "taxpayer_state": "TX",
        "taxpayer_address": "1 MAIN ST", "taxpayer_organization_type": "CL", "outlet_number": "2",
        "outlet_name": "SYNTHETIC TACOS", "outlet_address": "500 E 6TH ST STE 101", "outlet_city": "AUSTIN",
        "outlet_zip_code": "78701", "outlet_naics_code": "722513",
        "outlet_permit_issue_date": "2026-12-02T00:00:00.000", "outlet_first_sales_date": "2027-01-05T00:00:00.000",
    },
    {
        "taxpayer_number": "32000000002", "taxpayer_name": "SYNTHETIC SHOP LLC", "taxpayer_state": "TX",
        "taxpayer_address": "1 MAIN ST", "taxpayer_organization_type": "CL", "outlet_number": "1",
        "outlet_name": "SYNTHETIC ONLINE", "outlet_address": "9 ELM ST APT 4", "outlet_city": "AUSTIN",
        "outlet_zip_code": "78702", "outlet_naics_code": "454110",
        "outlet_permit_issue_date": "2026-12-03T00:00:00.000", "outlet_first_sales_date": "2026-12-03T00:00:00.000",
    },
]
TABC = [
    {"application_id": "900001", "license_type": "MB", "submission_date": "2026-12-03T00:00:00.000",
     "owner": "Synthetic Saloon, LLC", "address": "3100 Guadalupe St", "city": "Austin", "zip": "787052821"},
]


def mock_socrata(handler_log):
    def handler(request: httpx.Request) -> httpx.Response:
        handler_log.append(request)
        offset = int(request.url.params.get("$offset", "0"))
        if sources.SALES_TAX_DATASET in request.url.path:
            return httpx.Response(200, json=PERMITS if offset == 0 else [])
        if sources.TABC_DATASET in request.url.path:
            return httpx.Response(200, json=TABC if offset == 0 else [])
        return httpx.Response(404)
    return httpx.MockTransport(handler)


@pytest.fixture
def store(tmp_path):
    return SignalStore(db_path=str(tmp_path / "signals.db"))


class TestSocrataFetch:
    async def test_permit_query_filters_by_city_and_date(self):
        log = []
        async with httpx.AsyncClient(transport=mock_socrata(log)) as http:
            rows = await sources.fetch_sales_tax_permits(http, ["Austin", "Round Rock"], since=date(2026, 11, 29))
        assert len(rows) == 2
        where = log[0].url.params["$where"]
        assert "'AUSTIN'" in where and "'ROUND ROCK'" in where
        assert "2026-11-29" in where

    async def test_pagination_stops_on_short_page(self, monkeypatch):
        monkeypatch.setattr(sources, "PAGE_SIZE", 2)
        log = []
        async with httpx.AsyncClient(transport=mock_socrata(log)) as http:
            await sources.fetch_sales_tax_permits(http, ["Austin"], since=date(2026, 11, 29))
        assert [r.url.params["$offset"] for r in log] == ["0", "2"]

    async def test_http_errors_are_raised_with_the_dataset_named(self):
        transport = httpx.MockTransport(lambda request: httpx.Response(500, text="boom"))
        async with httpx.AsyncClient(transport=transport) as http:
            with pytest.raises(sources.SourceError, match=sources.TABC_DATASET):
                await sources.fetch_tabc_applications(http, ["Austin"], since=date(2026, 11, 29))

    async def test_app_token_is_sent_when_configured(self, monkeypatch):
        monkeypatch.setattr(sources.settings, "SOCRATA_APP_TOKEN", "tok")
        log = []
        async with httpx.AsyncClient(transport=mock_socrata(log)) as http:
            await sources.fetch_tabc_applications(http, ["Austin"], since=date(2026, 11, 29))
        assert log[0].headers["X-App-Token"] == "tok"


class TestBuildFeed:
    async def test_merges_sources_filters_noise_and_sorts_by_score(self, store):
        async with httpx.AsyncClient(transport=mock_socrata([])) as http:
            feed = await build_feed(["Austin"], days=7, min_score=50, store=store, http=http, today=TODAY)
        names = [signal.business_name for signal in feed]
        assert names == sorted(names, key=lambda n: -next(s.score for s in feed if s.business_name == n))
        assert "Synthetic Online" not in names
        assert {"Synthetic Tacos", "Synthetic Saloon"} <= set(names)
        assert all(signal.first_seen_at for signal in feed)

    async def test_min_score_drops_weak_signals(self, store):
        async with httpx.AsyncClient(transport=mock_socrata([])) as http:
            feed = await build_feed(["Austin"], days=7, min_score=90, store=store, http=http, today=TODAY)
        assert [s.business_name for s in feed] == ["Synthetic Tacos"]

    async def test_zip_prefix_filter(self, store):
        async with httpx.AsyncClient(transport=mock_socrata([])) as http:
            feed = await build_feed(["Austin"], days=7, min_score=0, store=store, http=http, today=TODAY,
                                    zip_prefixes=["78705"])
        assert [s.business_name for s in feed] == ["Synthetic Saloon"]


class TestStore:
    def test_first_seen_is_kept_across_runs(self, store):
        signal = _signal("k1")
        first = store.upsert([signal])[0].first_seen_at
        again = store.upsert([signal.model_copy(update={"score": 99})])[0]
        assert again.first_seen_at == first
        assert again.score == 99

    def test_undelivered_filters_per_client(self, store):
        signals = store.upsert([_signal("k1"), _signal("k2")])
        store.mark_delivered("acme", ["k1"])
        assert [s.key for s in store.undelivered("acme", signals)] == ["k2"]
        assert len(store.undelivered("other", signals)) == 2


class TestDelivery:
    def test_csv_has_headers_and_neutralises_formulas(self, tmp_path):
        path = tmp_path / "out.csv"
        write_csv([_signal("k1", business_name="=HYPERLINK(evil)")], path)
        rows = list(csv.reader(path.open()))
        assert rows[0] == SIGNAL_HEADERS
        assert rows[1][SIGNAL_HEADERS.index("Business")] == "'=HYPERLINK(evil)"

    def test_row_matches_headers(self):
        assert len(signal_to_row(_signal("k1"))) == len(SIGNAL_HEADERS)

    def test_slack_digest_lists_top_signals_and_sheet_link(self):
        payload = build_slack_digest("Acme CRE", [_signal(f"k{i}", score=50 + i) for i in range(15)],
                                     sheet_url="https://docs.google.com/spreadsheets/d/x")
        text = json.dumps(payload, ensure_ascii=False)
        assert "15 new" in text
        assert "docs.google.com" in text
        assert text.count("•") == 10


class TestClients:
    def test_loads_and_validates(self, tmp_path):
        path = tmp_path / "clients.json"
        path.write_text(json.dumps([{"id": "acme", "name": "Acme CRE", "cities": ["Austin"]}]))
        clients = load_clients(path)
        assert clients[0].min_score == 55 and clients[0].days == 7

    def test_rejects_bad_city(self, tmp_path):
        path = tmp_path / "clients.json"
        path.write_text(json.dumps([{"id": "acme", "name": "Acme", "cities": ["Austin'; drop"]}]))
        with pytest.raises(ValueError):
            load_clients(path)

    def test_rejects_duplicate_ids(self, tmp_path):
        path = tmp_path / "clients.json"
        path.write_text(json.dumps([{"id": "a", "name": "A", "cities": ["Austin"]}] * 2))
        with pytest.raises(ValueError, match="Duplicate"):
            load_clients(path)


class TestRunClient:
    async def test_writes_csv_and_marks_only_new_signals_delivered(self, store, tmp_path):
        client = ClientConfig(id="acme", name="Acme CRE", cities=["Austin"])
        async with httpx.AsyncClient(transport=mock_socrata([])) as http:
            first = await run_client(client, store=store, http=http, out_dir=tmp_path, today=TODAY)
            second = await run_client(client, store=store, http=http, out_dir=tmp_path, today=TODAY)
        # No Slack configured: nothing was actually sent, so nothing is marked delivered
        assert first["new"] == second["new"] == 2
        assert first["total"] == second["total"] == 2
        assert (tmp_path / first["csv"]).exists()
        assert first["sheets"] == "not_configured" and first["slack"] == "not_configured"


def _signal(key, **overrides):
    data = dict(
        key=key, signal_type="new_sales_tax_permit", business_name="Synthetic Co", category="Restaurant",
        address="1 Main St", city="Austin", signal_date=TODAY, score=60, reasons=["Commercial suite address"],
        source="test", source_ref="ref", lookup_url="https://example.com",
    )
    data.update(overrides)
    return Signal(**data)


class TestReviewRegressions:
    async def test_truncated_dataset_raises_instead_of_returning_partial_feed(self, monkeypatch):
        monkeypatch.setattr(sources, "PAGE_SIZE", 1)
        monkeypatch.setattr(sources, "MAX_PAGES", 1)
        async with httpx.AsyncClient(transport=mock_socrata([])) as http:
            with pytest.raises(sources.SourceError, match="narrow"):
                await sources.fetch_sales_tax_permits(http, ["Austin"], since=date(2026, 11, 29))

    async def test_slack_failure_never_exposes_webhook_url(self):
        from app.signals.delivery import send_slack_digest
        url = "https://hooks.slack.com/services/T000/B000/SECRETSECRET"
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404))) as http:
            result = await send_slack_digest(http, url, {})
        assert "SECRET" not in result["error"] and "404" in result["error"]

        def raise_connect(request):
            raise httpx.ConnectError("cannot reach " + str(request.url))
        async with httpx.AsyncClient(transport=httpx.MockTransport(raise_connect)) as http:
            result = await send_slack_digest(http, url, {})
        assert "SECRET" not in result["error"]

    async def test_delivered_slack_marks_signals_sent(self, store, tmp_path):
        client = ClientConfig(id="acme", name="Acme", cities=["Austin"], slack_webhook_url="https://hooks.slack.com/x")

        def handler(request):
            if request.url.host == "hooks.slack.com":
                return httpx.Response(200)
            return mock_socrata([]).handle_request(request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            first = await run_client(client, store=store, http=http, out_dir=tmp_path, today=TODAY)
            second = await run_client(client, store=store, http=http, out_dir=tmp_path, today=TODAY)
        assert (first["slack"], first["new"], second["new"], second["slack"]) == ("delivered", 2, 0, "skipped")

    def test_digest_footer_counts_signals_not_listed(self):
        payload = build_slack_digest("Acme", [_signal(f"k{i}") for i in range(12)])
        assert "+2 more" in json.dumps(payload)
