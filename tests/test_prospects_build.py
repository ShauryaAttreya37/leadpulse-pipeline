import csv
from datetime import date

import httpx
import pytest

from app.prospects import build, trec
from app.prospects.build import attach_emails, broker_names, build_prospects, candidates_from_trec, write_prospects_csv
from app.prospects.emails import pick_examples
from tests.test_signals_pipeline import _signal

TODAY = date(2026, 12, 6)


def trec_row(name, county="Dallas", broker="CONNOR JAMES STANTON", number="9000001-BB"):
    return {"full_name": name, "county": county, "related_license_full_name": broker, "license_number": number}


def fake_site(emails, evidence=("tenant", "office", "retail"), tenant_rep=False, residential=False):
    async def finder(http, firm_name):
        slug = "".join(ch for ch in firm_name.lower() if ch.isalpha())[:20]
        return {"domain": f"{slug}.com", "url": f"https://{slug}.com/", "emails": [e.replace("DOMAIN", f"{slug}.com") for e in emails],
                "evidence": list(evidence), "tenant_rep": tenant_rep, "residential": residential}
    return finder


class TestCandidates:
    def test_keeps_commercial_firms_in_metros_and_drops_the_rest(self):
        rows = [trec_row("WINGSPAN COMMERCIAL, LLC"), trec_row("HOUSE TO HOME REALTY"), trec_row("CBRE, INC."),
                trec_row("MENTONE COMMERCIAL LLC", county="Loving"), trec_row("BLUEBONNET PROPERTIES LLC")]
        assert [c["row"]["full_name"] for c in candidates_from_trec(rows, set(), min_name_score=50)] == ["WINGSPAN COMMERCIAL, LLC"]
        # Weak names are candidates by default; their website decides later
        assert [c["row"]["full_name"] for c in candidates_from_trec(rows, set())] == ["WINGSPAN COMMERCIAL, LLC", "BLUEBONNET PROPERTIES LLC"]

    def test_excluded_names_and_duplicates(self):
        rows = [trec_row("ACCENT COMMERCIAL REAL ESTATE, LLC"), trec_row("WINGSPAN COMMERCIAL, LLC"),
                trec_row("WINGSPAN COMMERCIAL LLC", number="9000002-BB")]
        names = [c["row"]["full_name"] for c in candidates_from_trec(rows, {"ACCENT COMMERCIAL REAL ESTATE"})]
        assert names == ["WINGSPAN COMMERCIAL, LLC"]


@pytest.fixture
def trec_stub(monkeypatch):
    async def brokerages(http):
        return [trec_row("WINGSPAN COMMERCIAL, LLC", number="1-BB"), trec_row("REDTAIL COMMERCIAL PARTNERS", "Travis", "STEPHEN PANNES", "2-BB"),
                trec_row("BIGCO COMMERCIAL", number="3-BB")]

    async def agents(http, numbers):
        return {"1-BB": 4, "2-BB": 12, "3-BB": 200}
    monkeypatch.setattr(trec, "fetch_brokerages", brokerages)
    monkeypatch.setattr(trec, "fetch_agent_counts", agents)


class TestBuildProspects:
    async def test_scores_and_greets_the_designated_broker(self, trec_stub):
        async with httpx.AsyncClient() as http:
            prospects = await build_prospects(http, set(), set(), site_finder=fake_site(["connor@DOMAIN", "info@DOMAIN"]))
        wingspan = next(p for p in prospects if p["firm"] == "Wingspan Commercial")
        assert wingspan["email"].startswith("connor@") and wingspan["email_kind"] == "broker"
        assert wingspan["greeting_name"] == "Connor"
        redtail = next(p for p in prospects if p["firm"] == "Redtail Commercial Partners")
        # Its only own inbox is info@, so the designated broker is greeted by name
        assert (redtail["email_kind"], redtail["greeting_name"]) == ("generic", "Stephen")
        assert [p["score"] for p in prospects] == sorted([p["score"] for p in prospects], reverse=True)

    async def test_residential_sites_and_excluded_domains_are_dropped(self, trec_stub):
        async with httpx.AsyncClient() as http:
            residential = await build_prospects(http, set(), set(), site_finder=fake_site([], residential=True))
            excluded = await build_prospects(http, set(), {"wingspancommercialll.com", "redtailcommercialpar.com", "bigcocommercial.com"},
                                             site_finder=fake_site(["info@DOMAIN"]))
        assert residential == [] and excluded == []

    async def test_unknown_email_owner_gets_hi_there(self, trec_stub):
        async with httpx.AsyncClient() as http:
            prospects = await build_prospects(http, set(), set(), site_finder=fake_site(["jane@DOMAIN"]))
        assert all(p["greeting_name"] is None for p in prospects)


class TestEmails:
    def _signals(self):
        return [
            _signal("a", business_name="Thea", category="Restaurant", address="3333 Knox St Ste 140", opens_on=date(2027, 3, 1), score=80),
            _signal("b", business_name="Go Greek", category="Restaurant", address="6401 Hillcrest Ave", opens_on=date(2026, 12, 10), score=80),
            _signal("c", business_name="J's Deli", category="Restaurant", address="8360 LBJ Fwy", is_expansion=True, location_number=4, score=95),
            _signal("d", business_name="Dutch Bros", category="Restaurant", address="2111 Singleton Blvd", is_expansion=True, location_number=245, score=95),
            _signal("e", business_name="Codeswell", category="Office / professional services", address="1 Main St", score=99),
            _signal("f", business_name="Massage Envy", category="Salon / personal care", address="1 Elm St", score=90,
                    reasons=["Possible ownership change: same owner registered 2 sites opening the same day"]),
        ]

    def test_examples_skip_offices_takeovers_and_big_chains(self):
        text = " ".join(pick_examples(self._signals(), TODAY, prefer_expansions=False))
        assert "Codeswell" not in text and "Massage Envy" not in text and "Dutch Bros" not in text
        assert "opening March 1" in text

    def test_examples_skip_legal_names_and_nonprofits(self):
        signals = [
            _signal("g", business_name="JM Meler LLC Dba Headmasters", address="7925 S Broadway Ave", score=99),
            _signal("h", business_name="Vietnam Veterans of America, Chapter #932", category="Bar", address="3801 Cloverdale Dr", score=99),
            _signal("i", business_name="Acme, Inc.", address="2 Main St", score=99),
            _signal("j", business_name="Thea", address="3333 Knox St Ste 140", score=50),
        ]
        assert pick_examples(signals, TODAY, prefer_expansions=False) == ["Thea at 3333 Knox St Ste 140."]

    def test_examples_skip_names_that_are_only_a_place_and_seasonal_stands(self):
        signals = [
            _signal("k", business_name="Plano", address="4001 W 15th St Ste 490", score=99),
            _signal("l", business_name="Pl Carrollton", address="2540 Old Denton Rd Ste 120", score=99),
            _signal("m", business_name="Barnard", address="4525 Barnard Dr", score=99),
            _signal("n", business_name="Big Tex Fireworks", category="Retail store", address="2170 State Highway 195", score=99),
            _signal("o", business_name="Slick City Austin", address="4501 W Braker Ln Ste C", score=50),
        ]
        assert pick_examples(signals, TODAY, prefer_expansions=False) == ["Slick City Austin at 4501 W Braker Ln Ste C."]

    def test_tenant_rep_examples_lead_with_expansions(self):
        assert pick_examples(self._signals(), TODAY, prefer_expansions=True)[0].startswith("J's Deli at 8360 LBJ Fwy, their fourth")

    def test_attach_emails_writes_subject_body_and_skips_no_email(self):
        prospects = [
            {"metro": "Dallas", "email": "connor@w.com", "greeting_name": "Connor", "firm": "Wingspan Commercial", "tenant_rep": False},
            {"metro": "Dallas", "email": None, "greeting_name": None, "firm": "No Mail", "tenant_rep": False},
        ]
        out = attach_emails(prospects, {"Dallas": (self._signals(), 7)}, TODAY)
        assert out[0]["subject"] == "6 businesses opened or filed for new Dallas-area locations last week"
        assert "The Dallas area had 6 last week, including:" in out[0]["body"]
        assert out[0]["body"].startswith("Hi Connor,") and "I can send you the full list" in out[0]["body"]
        assert "Reply \"no\"" in out[0]["body"] and "—" not in out[0]["body"]
        assert out[1]["body"] == ""

    def test_csv_round_trip(self, tmp_path):
        prospect = {"score": 90, "firm": "=evil", "metro": "Dallas", "county": "Dallas", "broker": "Connor Stanton",
                    "greeting_name": "Connor", "agents": 3, "website": "https://w.com/", "email": "connor@w.com",
                    "email_kind": "broker", "template": "A: leasing", "why": "commercial", "licence": "1-BB",
                    "subject": "s", "body": "b"}
        rows = list(csv.reader(write_prospects_csv([prospect], tmp_path / "p.csv").open()))
        assert rows[0] == build.PROSPECT_HEADERS and rows[1][1] == "'=evil"


class TestTrecQueries:
    async def test_agent_counts_batch_and_skip_odd_numbers(self, monkeypatch):
        calls = []

        async def fake_fetch_all(http, dataset, where, extra=None):
            calls.append(where)
            return [{"related_license_number": "1-BB", "agents": "7"}]
        monkeypatch.setattr(trec, "fetch_all", fake_fetch_all)
        monkeypatch.setattr(trec, "AGENT_COUNT_BATCH", 2)
        counts = await trec.fetch_agent_counts(None, ["1-BB", "2-BB", "3-BB", "x'); drop"])
        assert counts == {"1-BB": 7} and len(calls) == 2
        assert "drop" not in " ".join(calls)


class TestWeakNameTier:
    @pytest.fixture
    def weak_trec(self, monkeypatch):
        async def brokerages(http):
            return [trec_row("BLUEBONNET PROPERTIES LLC", number="9-BB")]

        async def agents(http, numbers):
            return {}
        monkeypatch.setattr(trec, "fetch_brokerages", brokerages)
        monkeypatch.setattr(trec, "fetch_agent_counts", agents)

    async def test_weak_name_kept_only_with_strong_commercial_site(self, weak_trec):
        async with httpx.AsyncClient() as http:
            kept = await build_prospects(http, set(), set(), site_finder=fake_site(
                ["info@DOMAIN"], evidence=("commercial", "tenant", "landlord", "retail", "office")))
            dropped = await build_prospects(http, set(), set(), site_finder=fake_site(
                ["info@DOMAIN"], evidence=("lease", "leasing", "office")))
        assert [p["firm"] for p in kept] == ["Bluebonnet Properties"] and dropped == []

    async def test_strict_mode_skips_weak_names(self, weak_trec):
        async with httpx.AsyncClient() as http:
            assert await build_prospects(http, set(), set(), min_name_score=50, site_finder=fake_site(
                ["info@DOMAIN"], evidence=("commercial", "tenant", "landlord", "retail", "office"))) == []


class TestReviewFixesBuild:
    async def test_large_firms_are_dropped(self, trec_stub):
        async with httpx.AsyncClient() as http:
            prospects = await build_prospects(http, set(), set(), site_finder=fake_site(["info@DOMAIN"]))
        assert "Bigco Commercial" not in [p["firm"] for p in prospects]

    def test_email_shared_by_several_firms_is_removed(self):
        from app.prospects.build import drop_shared_emails
        rows = [{"email": "dev@gmail.com"}, {"email": "dev@gmail.com"}, {"email": "a@a.com"}, {"email": None}]
        assert [r["email"] for r in drop_shared_emails(rows)] == [None, None, "a@a.com", None]


class TestTexasCheck:
    async def test_sites_that_never_mention_texas_are_dropped(self, trec_stub):
        finder = fake_site(["info@DOMAIN"])

        async def out_of_state(http, firm_name):
            return {**(await finder(http, firm_name)), "texas": False}
        async with httpx.AsyncClient() as http:
            assert await build_prospects(http, set(), set(), site_finder=out_of_state) == []

    async def test_sites_whose_only_phone_is_out_of_state_are_dropped(self, trec_stub):
        finder = fake_site(["info@DOMAIN"])

        async def colorado_firm(http, firm_name):
            return {**(await finder(http, firm_name)), "phone": "(720) 555-0101", "out_of_state_phone": True}
        async with httpx.AsyncClient() as http:
            assert await build_prospects(http, set(), set(), site_finder=colorado_firm) == []


class TestEmailPolish:
    def test_leasing_email_does_not_repeat_long_firm_names(self):
        prospects = [{"metro": "Dallas", "email": "info@h.com", "greeting_name": "Phillip",
                      "firm": "Hughes Commercial Real Estate & Development", "tenant_rep": False}]
        body = attach_emails(prospects, {"Dallas": (TestEmails()._signals(), 7)}, TODAY)[0]["body"]
        assert "Hughes" not in body and "I can send you the full list each week, filtered to your submarkets." in body

    def test_entity_names_are_not_used_as_examples(self):
        signals = TestEmails()._signals() + [
            _signal("g", business_name="JGGR Ventures", category="Restaurant", address="3720 Walnut Hill Ln",
                    opens_on=date(2026, 12, 21), score=100)]
        assert "JGGR" not in " ".join(pick_examples(signals, TODAY, prefer_expansions=False))

    @pytest.mark.parametrize("email,expected", [
        ("ross.longo@longocommercial.com", "Ross"),
        ("ross_longo@longocommercial.com", "Ross"),
        ("jane.doe@longocommercial.com", None),
        ("info@longocommercial.com", "Connor"),
    ])
    def test_greeting_from_first_dot_last_address(self, email, expected):
        from app.prospects.build import _greeting_name
        kind = "generic" if email.startswith("info") else "person"
        assert _greeting_name("Connor", "Stanton", email, kind, "LONGO COMMERCIAL ADVISORS") == expected

    @pytest.mark.parametrize("broker, email, expected", [
        ("Jeffrey Paul Davis", "jdavis@d.com", "Jeffrey"),
        ("Matthew John Middendorf", "matt@m.com", "Matt"),
        ("Albert Calvin Axtell", "calvin@v.com", "Calvin"),
        ("John Mason Begzos", "jb@m.com", None),
        ("Kristi Waddell", "cstone@c.com", None),
        ("Gale Lewis", "ga@l.com", None),
    ])
    def test_greeting_from_broker_initial_nickname_or_middle_name(self, broker, email, expected):
        from app.prospects.build import _greeting_name
        first, last, middles = broker_names(broker)
        assert _greeting_name(first, last, email, "person", middle_names=middles) == expected


class TestSmallMetroEmails:
    def test_two_week_window_is_said_plainly(self):
        prospects = [{"metro": "El Paso", "email": "a@b.com", "greeting_name": None, "firm": "X", "tenant_rep": False}]
        out = attach_emails(prospects, {"El Paso": (TestEmails()._signals(), 14)}, TODAY)[0]
        assert out["subject"] == "6 businesses opened or filed for new El Paso locations in the last two weeks"
        assert "El Paso had 6 in the last two weeks, including:" in out["body"]

    def test_tenant_rep_subject_uses_area_adjective(self):
        prospects = [{"metro": "Rio Grande Valley", "email": "a@b.com", "greeting_name": None, "firm": "X", "tenant_rep": True}]
        out = attach_emails(prospects, {"Rio Grande Valley": (TestEmails()._signals(), 14)}, TODAY)[0]
        assert out["subject"] == "Rio Grande Valley businesses opening new locations this month"
        assert "The Rio Grande Valley had 6 in the last two weeks" in out["body"]


class TestChooseWindow:
    def test_busy_metro_uses_one_week(self):
        from app.prospects.build import choose_window
        assert choose_window(weekly_count=20, weekly_usable=5) == 7

    def test_quiet_metro_uses_two_weeks(self):
        from app.prospects.build import choose_window
        assert choose_window(weekly_count=3, weekly_usable=1) == 14


class TestFirmIsolation:
    async def test_one_firm_crashing_does_not_lose_the_others(self, trec_stub):
        good = fake_site(["info@DOMAIN"])

        async def flaky(http, firm_name):
            if firm_name.startswith("WINGSPAN"):
                raise RuntimeError("unexpected")
            return await good(http, firm_name)
        async with httpx.AsyncClient() as http:
            prospects = await build_prospects(http, set(), set(), site_finder=flaky)
        assert [p["firm"] for p in prospects] == ["Redtail Commercial Partners"]


class TestRefresh:
    def _prospect(self, **overrides):
        prospect = {"score": 90, "firm": "Davis Commercial", "metro": "Dallas", "county": "Dallas",
                    "broker": "Jeffrey Paul Davis", "greeting_name": None, "agents": 1, "website": "https://d.com/",
                    "email": "jdavis@d.com", "email_kind": "person", "phone": "(214) 555-0101", "template": "B: tenant rep",
                    "why": "commercial", "licence": "1-BB", "subject": "old", "body": "old"}
        return {**prospect, **overrides}

    def test_read_prospects_csv_round_trips_the_fields_refresh_needs(self, tmp_path):
        from app.prospects.build import read_prospects_csv
        path = write_prospects_csv([self._prospect()], tmp_path / "p.csv")
        row = read_prospects_csv(path)[0]
        assert (row["firm"], row["email"], row["tenant_rep"], row["phone"], row["broker"]) == (
            "Davis Commercial", "jdavis@d.com", True, "(214) 555-0101", "Jeffrey Paul Davis")

    def test_refresh_drops_excluded_firms_and_rewrites_greetings_and_bodies(self, tmp_path):
        from app.prospects.build import read_prospects_csv, refresh_prospects
        path = write_prospects_csv([self._prospect(), self._prospect(firm="Acre Commercial", website="https://acre.com/")],
                                   tmp_path / "p.csv")
        rows = refresh_prospects(read_prospects_csv(path), {"ACRE COMMERCIAL"}, set(),
                                 {"Dallas": (TestEmails()._signals(), 7)}, TODAY)
        assert [r["firm"] for r in rows] == ["Davis Commercial"]
        assert rows[0]["body"].startswith("Hi Jeffrey,") and rows[0]["subject"] != "old"

    def test_refresh_drops_excluded_domains(self, tmp_path):
        from app.prospects.build import read_prospects_csv, refresh_prospects
        path = write_prospects_csv([self._prospect(website="https://www.d.com/")], tmp_path / "p.csv")
        assert refresh_prospects(read_prospects_csv(path), set(), {"d.com"}, {}, TODAY) == []
