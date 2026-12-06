"""
TABC new-openings feed: column mapping, merging duplicate filings, related-location counts,
area/date filters, 'already sent' memory, CSV/Sheets output and the website finder.
All records are synthetic (example names, 555-01xx phones, fictional addresses).
"""
import csv
from datetime import date

import gspread
import httpx
import pytest

from app.sources import tabc
from app.sources import website_finder as wf


def filing(**overrides):
    """One row shaped like the Socrata JSON for the pending-applications dataset."""
    row = {
        "applicationid": "A1001",
        "license_type": "MB",
        "applicationstatus": "In Review",
        "submission_date": "2026-11-20T00:00:00.000",
        "trade_name": "Synthetic Taco House",
        "owner": "Synthetic Taco House LLC",
        "address": "100 Example Street",
        "city": "DALLAS",
        "state": "TX",
        "zip": "75201-1234",
        "county": "DALLAS",
    }
    row.update(overrides)
    return {k: v for k, v in row.items() if v is not None}


def sample_rows():
    return [
        # One location, three filings: primary permit, subordinate certificate with a reworded suite,
        # and a later re-filing. Must collapse into one row.
        filing(applicationid="A1", license_type="MB", address="100 Example Street Suite 200"),
        filing(applicationid="A2", license_type="FB", address="100 EXAMPLE ST STE 200",
               submission_date="2026-11-18T00:00:00.000"),
        filing(applicationid="A3", license_type="MB", address="100 Example St. #200", phone="214-555-0101"),
        # Same owner, two more locations (Fort Worth and Austin), store-numbered trade names.
        filing(applicationid="B1", trade_name="Synthetic Taco House #2", address="9 Sample Ave",
               city="FORT WORTH", zip="76102", county="TARRANT", submission_date="2026-11-25T00:00:00.000"),
        filing(applicationid="C1", trade_name="Synthetic Taco House - Downtown", address="5 Demo Blvd",
               city="AUSTIN", zip="78701", county="TRAVIS"),
        # Same trade name, different owner: counted under "same name" only.
        filing(applicationid="D1", trade_name="Synthetic Taco House", owner="Unrelated Holdings LP",
               address="77 Other Rd", city="PLANO", zip="75024", county="COLLIN"),
        # Off-premise store, old filing, other county.
        filing(applicationid="E1", trade_name="Corner Synthetic Market", owner="Corner Store Inc",
               license_type="BQ", address="1 Corner Ln", city="DALLAS", zip="75202", county="DALLAS",
               submission_date="2026-09-01T00:00:00.000"),
        # Row with no name at all is skipped.
        filing(applicationid="F1", trade_name="", owner="", address="2 Nowhere Rd"),
    ]


# ------------------------------------------------------------------ columns

def test_resolves_socrata_and_csv_column_names():
    fields = tabc.resolve_fields(tabc.all_columns(sample_rows()))
    assert fields["trade_name"] == "trade_name"
    assert fields["submitted"] == "submission_date"
    assert fields["application_id"] == "applicationid"

    csv_fields = tabc.resolve_fields(["Trade Name", "Owner", "Address", "County", "Submission Date", "License Type"])
    assert csv_fields["trade_name"] == "Trade Name"
    assert csv_fields["submitted"] == "Submission Date"


def test_missing_required_columns_fail_loudly_with_the_columns_found():
    with pytest.raises(tabc.TabcFeedError) as err:
        tabc.resolve_fields(["foo", "bar"])
    assert "foo" in str(err.value) and "address" in str(err.value)


def test_columns_are_the_union_of_rows_because_socrata_omits_empty_cells():
    rows = [{"trade_name": "X", "address": "1 A St", "county": "Dallas"}, {"phone": "214-555-0100"}]
    assert "phone" in tabc.all_columns(rows)


# ------------------------------------------------------------------ merging

def test_duplicate_filings_for_one_location_collapse_into_one_row():
    result = tabc.build_feed(sample_rows())
    assert result.total_filings == 7  # the nameless row is dropped
    dallas = [loc for loc in result.selected if loc.address.startswith("100")]
    assert len(dallas) == 1
    loc = dallas[0]
    assert loc.filings == 3
    assert loc.license_types == ["FB", "MB"]
    assert loc.application_ids == ["A1", "A2", "A3"]
    assert loc.first_filed == date(2026, 11, 18)
    assert loc.phone == "(214) 555-0101"
    assert loc.zip == "75201"
    assert loc.venue == tabc.VENUE_RESTAURANT


def test_related_locations_count_same_owner_and_same_name_separately():
    by_city = {loc.city: loc for loc in tabc.build_feed(sample_rows()).selected}
    # Synthetic Taco House LLC has Dallas, Fort Worth and Austin pending.
    assert by_city["Fort Worth"].other_same_owner == 2
    assert by_city["Austin"].other_same_owner == 2
    # Plano is a different owner but the same trade name as the other three.
    assert by_city["Plano"].other_same_owner == 0
    assert by_city["Plano"].other_same_name == 3


def test_name_and_address_normalization():
    assert tabc.brand_key("Synthetic Taco House #12") == tabc.brand_key("SYNTHETIC TACO HOUSE - Frisco")
    assert tabc.brand_key("Chuy's") == "CHUYS"
    assert tabc.owner_key("Example Foods, L.L.C.") == tabc.owner_key("EXAMPLE FOODS LLC")
    assert tabc.address_key("12 North Main Street Suite 4") == tabc.address_key("12 N MAIN ST #4")
    assert tabc.normalize_county("Dallas County") == "DALLAS"
    assert tabc.parse_date("11/20/2026") == date(2026, 11, 20)
    assert tabc.parse_date("not a date") is None


# ------------------------------------------------------------------ selecting

def test_area_window_and_venue_filters_rank_multi_location_operators_first():
    counties = tabc.counties_for(["dfw"])
    result = tabc.build_feed(sample_rows(), counties=counties, since=date(2026, 11, 6), venue="restaurants")
    names = [(loc.trade_name, loc.city) for loc in result.selected]
    assert ("Synthetic Taco House - Downtown", "Austin") not in names  # Travis is not DFW
    assert all(loc.venue == tabc.VENUE_RESTAURANT for loc in result.selected)
    assert "Corner Synthetic Market" not in [n for n, _ in names]  # too old and a store
    # All three rows share a trade name with 3 other pending sites, so the newest filing comes first.
    assert names == [("Synthetic Taco House #2", "Fort Worth"), ("Synthetic Taco House", "Plano"),
                     ("Synthetic Taco House", "Dallas")]


def test_operators_with_more_pending_sites_rank_above_single_sites():
    rows = sample_rows() + [filing(applicationid="S1", trade_name="Solo Synthetic Diner", owner="Solo Diner Inc",
                                   address="8 Single St", submission_date="2026-12-01T00:00:00.000")]
    selected = tabc.build_feed(rows, counties={"DALLAS"}).selected
    assert [loc.trade_name for loc in selected][-2:] == ["Solo Synthetic Diner", "Corner Synthetic Market"]
    assert selected[0].related == 3


def test_store_venue_and_license_type_filters():
    stores = tabc.build_feed(sample_rows(), venue="stores").selected
    assert [loc.trade_name for loc in stores] == ["Corner Synthetic Market"]
    fb_only = tabc.build_feed(sample_rows(), license_types={"FB"}).selected
    assert len(fb_only) == 1 and "FB" in fb_only[0].license_types


def test_unknown_area_is_rejected():
    with pytest.raises(tabc.TabcFeedError):
        tabc.counties_for(["atlantis"])


def test_missing_date_column_skips_the_window_with_a_warning():
    rows = [{k: v for k, v in r.items() if k != "submission_date"} for r in sample_rows()]
    result = tabc.build_feed(rows, since=date(2026, 11, 6))
    assert result.selected  # nothing silently dropped
    assert any("submission date" in w for w in result.warnings)


# ------------------------------------------------------------------ loading

def test_fetch_rows_pages_through_socrata_and_sends_the_app_token():
    calls = []

    def handler(request: httpx.Request):
        calls.append(request)
        offset = int(request.url.params["$offset"])
        page = [filing(applicationid=f"P{offset + i}") for i in range(2)] if offset < 4 else [filing(applicationid="LAST")]
        return httpx.Response(200, json=page)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        rows = tabc.fetch_rows(client, app_token="token-123", page_size=2)
    assert len(rows) == 5
    assert [c.url.params["$offset"] for c in calls] == ["0", "2", "4"]
    assert calls[0].headers["X-App-Token"] == "token-123"
    assert calls[0].url.host == "data.texas.gov" and "mxm5-tdpj" in calls[0].url.path


def test_fetch_rows_turns_http_errors_into_a_feed_error():
    transport = httpx.MockTransport(lambda request: httpx.Response(503, text="down"))
    with httpx.Client(transport=transport) as client, pytest.raises(tabc.TabcFeedError):
        tabc.fetch_rows(client)


def test_load_csv_reads_portal_exports(tmp_path):
    path = tmp_path / "export.csv"
    path.write_text("﻿Trade Name,Owner,Address,City,County,Submission Date,License Type\n"
                    "Synthetic Grill,Synthetic Grill LLC,1 A St,Dallas,Dallas,11/30/2026,MB\n", encoding="utf-8")
    result = tabc.build_feed(tabc.load_csv(path), counties={"DALLAS"})
    assert [loc.trade_name for loc in result.selected] == ["Synthetic Grill"]
    assert result.selected[0].first_filed == date(2026, 11, 30)


def test_inspect_reports_columns_counties_and_license_types():
    report = tabc.inspect_rows(sample_rows())
    assert "trade_name <- trade_name" in report
    assert "Dallas" in report and "MB (Mixed Beverage)" in report
    assert "locations after merging" in report


# ------------------------------------------------------------------ delivery

def test_seen_store_lets_weekly_runs_show_only_new_locations(tmp_path):
    store = tabc.SeenStore(tmp_path / "feeds.db")
    first = tabc.build_feed(sample_rows()).selected
    tabc.mark_new(first, store.seen_keys("tabc", "weekly"))
    assert all(loc.is_new for loc in first)
    store.remember("tabc", "weekly", [loc.key for loc in first])

    second = tabc.build_feed(sample_rows() + [filing(applicationid="N1", trade_name="Brand New Synthetic Bistro",
                                                         owner="Bistro Co", address="3 New St")]).selected
    tabc.mark_new(second, store.seen_keys("tabc", "weekly"))
    assert [loc.trade_name for loc in second if loc.is_new] == ["Brand New Synthetic Bistro"]
    # A different broker's label has its own memory.
    assert store.seen_keys("tabc", "other-broker") == set()


def test_csv_output_has_the_broker_columns_and_neutralises_formulas(tmp_path):
    rows = sample_rows() + [filing(applicationid="X1", trade_name="=HYPERLINK(\"http://evil.example\")",
                                   owner="Evil LLC", address="4 Bad St")]
    path = tabc.write_csv(tmp_path / "out.csv", tabc.build_feed(rows).selected)
    with open(path, newline="", encoding="utf-8") as f:
        written = list(csv.reader(f))
    assert written[0] == tabc.OUTPUT_COLUMNS
    assert any(row[0].startswith("'=HYPERLINK") for row in written[1:])
    map_links = [row[tabc.OUTPUT_COLUMNS.index("Map Link")] for row in written[1:]]
    assert all(link.startswith("https://www.google.com/maps/search/?api=1&query=") for link in map_links)


class FakeWorksheet:
    def __init__(self, header=None, row_count=100):
        self.values = [header] if header else []
        self.row_count, self.col_count = row_count, 26
        self.frozen = None

    def row_values(self, n):
        return self.values[n - 1] if len(self.values) >= n else []

    def clear(self):
        self.values = []

    def resize(self, rows, cols):
        self.row_count, self.col_count = rows, cols

    def update(self, range_name, values, value_input_option):
        assert range_name == "A1" and value_input_option == "RAW"
        assert len(values) <= self.row_count
        self.values = values

    def freeze(self, rows):
        self.frozen = rows


class FakeSpreadsheet:
    def __init__(self, tabs=None):
        self.tabs = tabs or {}

    def worksheet(self, title):
        if title not in self.tabs:
            raise gspread.exceptions.WorksheetNotFound(title)
        return self.tabs[title]

    def add_worksheet(self, title, rows, cols):
        self.tabs[title] = FakeWorksheet(row_count=rows)
        return self.tabs[title]


def test_sheet_tab_is_created_then_replaced_on_the_next_run():
    spreadsheet = FakeSpreadsheet()
    locations = tabc.build_feed(sample_rows()).selected
    assert tabc.write_sheet_tab(spreadsheet, "sample", locations) == len(locations)
    tab = spreadsheet.tabs["sample"]
    assert tab.values[0] == tabc.OUTPUT_COLUMNS and tab.frozen == 1
    assert tabc.write_sheet_tab(spreadsheet, "sample", locations[:1]) == 1
    assert len(tab.values) == 2


def test_sheet_tab_grows_when_the_feed_is_longer_than_the_tab():
    tab = FakeWorksheet(header=tabc.OUTPUT_COLUMNS, row_count=3)
    locations = tabc.build_feed(sample_rows()).selected
    tabc.write_sheet_tab(FakeSpreadsheet({"sample": tab}), "sample", locations)
    assert tab.row_count >= len(locations) + 1


def test_sheet_tab_with_other_data_is_never_overwritten():
    tab = FakeWorksheet(header=["Lead ID", "Business Name"])
    with pytest.raises(tabc.TabcFeedError):
        tabc.write_sheet_tab(FakeSpreadsheet({"Sheet1": tab}), "Sheet1", [])
    assert tab.values == [["Lead ID", "Business Name"]]


# ------------------------------------------------------------------ website finder

def test_candidate_domains_skip_generic_names():
    assert wf.candidate_domains("Synthetic Taco House #4")[0] == "synthetictacohouse.com"
    assert "torchys.com" in wf.candidate_domains("Torchy's Tacos")
    assert wf.candidate_domains("Bar & Grill") == []
    assert wf.candidate_domains("Tacos") == []


def test_page_must_name_the_brand_and_not_be_parked():
    page = "<html><title>Home | Synthetic Taco House</title><body>Synthetic Taco House, Dallas</body></html>"
    assert wf.page_names_brand(page, "Synthetic Taco House #2")
    assert not wf.page_names_brand("<title>Welcome</title><body>Plumbing services</body>", "Synthetic Taco House")
    parked = "<title>synthetictacohouse.com</title><body>Synthetic Taco House - this domain is for sale</body>"
    assert not wf.page_names_brand(parked, "Synthetic Taco House")


def test_one_word_names_also_need_a_texas_mention():
    assert not wf.page_names_brand("<title>Rustic Furniture</title><body>Rustic sofas, Oregon</body>", "The Rustic")
    assert wf.page_names_brand("<title>The Rustic</title><body>The Rustic, Dallas, TX</body>", "The Rustic")


def test_extract_contacts_prefers_links_and_the_sites_own_email():
    page = ('<a href="tel:+1-214-555-0199">Call</a> <a href="mailto:info@synthetictacohouse.com">Mail</a>'
            "<p>Write to someone@gmail.example too</p>")
    match = wf.extract_contacts(page, "synthetictacohouse.com")
    assert match.phone == "(214) 555-0199"
    assert match.email == "info@synthetictacohouse.com"


async def test_enrich_locations_fills_website_phone_and_email_once_per_brand():
    hits = []

    def handler(request: httpx.Request):
        hits.append(request.url.host)
        if request.url.host == "synthetictacohouse.com":
            return httpx.Response(200, headers={"content-type": "text/html"}, text=(
                "<title>Synthetic Taco House</title><a href='tel:(214) 555-0150'>call</a>"
                "<a href='mailto:hello@synthetictacohouse.com'>email</a>"))
        return httpx.Response(404)

    locations = tabc.build_feed(sample_rows()).selected
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        found = await wf.enrich_locations(locations, client=client)

    taco = [loc for loc in locations if loc.brand_key == "SYNTHETIC TACO HOUSE"]
    assert found == len(taco) == 4
    assert all(loc.website == "https://synthetictacohouse.com/" for loc in taco)
    assert all(loc.email == "hello@synthetictacohouse.com" for loc in taco)
    # The Dallas location kept the phone from its TABC filing; the others got the website's.
    by_city = {loc.city: loc for loc in taco if loc.owner_key}
    assert by_city["Dallas"].phone == "(214) 555-0101"
    assert by_city["Fort Worth"].phone == "(214) 555-0150"
    assert hits.count("synthetictacohouse.com") == 1  # one lookup per brand, not per location
    market = next(loc for loc in locations if loc.trade_name == "Corner Synthetic Market")
    assert market.website == ""
