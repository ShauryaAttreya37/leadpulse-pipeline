import httpx
import pytest

from app.prospects.enrich import (
    choose_email,
    extract_emails,
    find_site,
    looks_like_firm_site,
    site_evidence,
)

HOME = """<html><head><title>Wingspan Commercial | Dallas Tenant Representation</title></head>
<body><h1>Wingspan Commercial</h1><p>We represent tenants in office and retail leasing across DFW.</p>
<a href="/contact">Contact</a><a href="https://facebook.com/x">fb</a>
<a href="mailto:connor@wingspancommercial.com?subject=hi">Email Connor</a>
<span class="__cf_email__" data-cfemail="1e777078715e69777079">[email&#160;protected]</span>
<img src="logo@2x.png"></body></html>"""


class TestExtractEmails:
    def test_mailto_text_and_cloudflare_obfuscated(self):
        emails = extract_emails(HOME + " write to info@wingspancommercial.com")
        assert "connor@wingspancommercial.com" in emails
        assert "info@wingspancommercial.com" in emails
        assert "logo@2x.png" not in emails

    def test_decodes_cfemail(self):
        key = 0x1E
        encoded = f"{key:02x}" + "".join(f"{ord(ch) ^ key:02x}" for ch in "hello@wingspancommercial.com")
        assert extract_emails(f'<span data-cfemail="{encoded}"></span>') == ["hello@wingspancommercial.com"]

    def test_ignores_platform_addresses(self):
        assert extract_emails("x@sentry.io a@example.com b@wixpress.com") == []


class TestChooseEmail:
    def test_prefers_the_designated_brokers_address(self):
        email, kind = choose_email(["info@firm.com", "connor@firm.com", "jane@firm.com"], "firm.com", "Connor")
        assert (email, kind) == ("connor@firm.com", "broker")

    def test_then_a_generic_inbox_over_a_stranger(self):
        email, kind = choose_email(["info@firm.com", "jane@firm.com"], "firm.com", "Connor")
        assert (email, kind) == ("info@firm.com", "generic")

    def test_offsite_addresses_are_not_used(self):
        assert choose_email(["broker@gmail.com", "x@other-company.com"], "firm.com", "Connor") == (None, None)


class TestSiteChecks:
    def test_firm_site_must_mention_distinctive_name(self):
        assert looks_like_firm_site(HOME, "WINGSPAN COMMERCIAL, LLC")
        assert not looks_like_firm_site("<title>Acme Plumbing</title>", "WINGSPAN COMMERCIAL, LLC")

    def test_parked_domains_are_rejected(self):
        assert not looks_like_firm_site("<title>wingspancommercial.com is for sale</title> Wingspan Commercial", "WINGSPAN COMMERCIAL, LLC")

    def test_generic_only_names_need_two_words(self):
        assert looks_like_firm_site("<h1>Commercial Realty Austin</h1>", "COMMERCIAL REALTY AUSTIN LLC")
        assert not looks_like_firm_site("<h1>Austin homes</h1>", "COMMERCIAL REALTY AUSTIN LLC")

    def test_evidence_finds_commercial_terms_and_tenant_rep(self):
        evidence, tenant_rep, residential = site_evidence(HOME)
        assert {"tenant", "office", "retail", "leasing"} <= set(evidence)
        assert tenant_rep and not residential

    def test_residential_sites_are_flagged(self):
        _, _, residential = site_evidence("Find your dream home. Buyers and sellers. Search homes for sale.")
        assert residential


class TestFindSite:
    async def test_returns_first_candidate_that_is_the_firm(self):
        def handler(request):
            if request.url.host == "wingspancommercial.com":
                return httpx.Response(200, text=HOME)
            return httpx.Response(404)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            site = await find_site(http, "WINGSPAN COMMERCIAL, LLC", resolve=lambda host: True)
        assert site["domain"] == "wingspancommercial.com"
        assert "connor@wingspancommercial.com" in site["emails"]

    async def test_follows_contact_page_for_more_emails(self):
        def handler(request):
            if request.url.path == "/contact":
                return httpx.Response(200, text="Reach us: leasing@wingspancommercial.com")
            if request.url.host == "wingspancommercial.com":
                return httpx.Response(200, text=HOME)
            return httpx.Response(404)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            site = await find_site(http, "WINGSPAN COMMERCIAL, LLC", resolve=lambda host: True)
        assert "leasing@wingspancommercial.com" in site["emails"]

    async def test_none_when_no_candidate_resolves(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=HOME))) as http:
            assert await find_site(http, "WINGSPAN COMMERCIAL, LLC", resolve=lambda host: False) is None

    async def test_network_errors_are_treated_as_no_site(self):
        def boom(request):
            raise httpx.ConnectError("refused")
        async with httpx.AsyncClient(transport=httpx.MockTransport(boom)) as http:
            assert await find_site(http, "WINGSPAN COMMERCIAL, LLC", resolve=lambda host: True) is None


class TestFalseMatchFixes:
    def test_generic_name_needs_the_full_phrase(self):
        assert not looks_like_firm_site("<title>OfficeSpace.com</title> Find office space for lease", "OFFICE SPACE ADVISORS LLC")
        assert looks_like_firm_site("<h1>Office Space Advisors</h1> commercial real estate", "OFFICE SPACE ADVISORS LLC")
        assert not looks_like_firm_site("<h1>Texas Land</h1> ranches for sale", "TEXAS LAND AND COMMERCIAL LLC")

    async def test_redirect_to_an_unrelated_brand_is_rejected(self):
        def handler(request):
            if request.url.host == "apexindustrial.com":
                return httpx.Response(301, headers={"location": "https://apexsupplychain.com/"})
            if request.url.host == "apexsupplychain.com":
                return httpx.Response(200, text="<h1>Apex Supply Chain</h1> industrial lease")
            return httpx.Response(404)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            assert await find_site(http, "APEX INDUSTRIAL REAL ESTATE ADVISORS", resolve=lambda h: True) is None

    async def test_redirect_to_www_or_same_name_is_fine(self):
        def handler(request):
            if request.url.host == "wingspancommercial.com":
                return httpx.Response(301, headers={"location": "https://www.wingspancommercial.com/"})
            if request.url.host == "www.wingspancommercial.com":
                return httpx.Response(200, text=HOME)
            return httpx.Response(404)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            site = await find_site(http, "WINGSPAN COMMERCIAL, LLC", resolve=lambda h: True)
        assert site["domain"] == "wingspancommercial.com"

    async def test_non_us_country_domains_are_rejected(self):
        def handler(request):
            if request.url.host == "marchcommercialproperties.com":
                return httpx.Response(301, headers={"location": "https://www.marchcommercial.be/"})
            if request.url.host == "www.marchcommercial.be":
                return httpx.Response(200, text="<h1>March Commercial</h1> lease")
            return httpx.Response(404)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            assert await find_site(http, "MARCH COMMERCIAL PROPERTIES", resolve=lambda h: True) is None


class TestReviewFixesEnrich:
    async def test_shortened_domain_needs_the_firm_name_on_the_page(self):
        other_firm = "<h1>Gold Commercial Real Estate</h1> real estate tenant lease"
        own_site = "<h1>Gold Properties</h1> commercial real estate brokerage"
        for page, expected in [(other_firm, None), (own_site, "goldcre.com")]:
            def handler(request, page=page):
                return httpx.Response(200, text=page) if request.url.host == "goldcre.com" else httpx.Response(404)
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
                site = await find_site(http, "GOLD PROPERTIES", resolve=lambda h: True)
            assert (site or {}).get("domain") == expected

    def test_page_must_be_about_real_estate(self):
        winery = "<h1>Silver Oak Cellars</h1> Napa Valley cabernet. Visit our tasting room."
        assert not looks_like_firm_site(winery, "SILVER OAK COMMERCIAL REALTY")

    async def test_redirect_containment_ignores_short_words(self):
        def handler(request):
            if request.url.host == "redcommercialrealestate.com":
                return httpx.Response(301, headers={"location": "https://bigredteam.com/"})
            if request.url.host == "bigredteam.com":
                return httpx.Response(200, text="<h1>Big Red Team</h1> red real estate")
            return httpx.Response(404)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            assert await find_site(http, "RED COMMERCIAL REAL ESTATE", resolve=lambda h: True) is None


class TestEmailRules:
    def test_back_office_inboxes_are_skipped(self):
        assert choose_email(["accounting@firm.com", "reservations@firm.com", "info@firm.com"], "firm.com", None) == ("info@firm.com", "generic")
        assert choose_email(["careers@firm.com", "noreply@firm.com"], "firm.com", None) == (None, None)

    def test_gmail_only_when_it_carries_the_brokers_name(self):
        assert choose_email(["impallari@gmail.com"], "firm.com", "Connor", "Stanton") == (None, None)
        assert choose_email(["connorstanton.cre@gmail.com"], "firm.com", "Connor", "Stanton") == ("connorstanton.cre@gmail.com", "broker")
        assert choose_email(["stantonrealty@yahoo.com"], "firm.com", "Connor", "Stanton") == ("stantonrealty@yahoo.com", "broker")


class TestSecondReviewFixes:
    async def _site(self, pages, firm):
        def handler(request):
            target = pages.get(request.url.host)
            if isinstance(target, str) and target.startswith("REDIRECT:"):
                return httpx.Response(301, headers={"location": target[len("REDIRECT:"):]})
            return httpx.Response(200, text=target) if target else httpx.Response(404)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await find_site(http, firm, resolve=lambda h: True)

    async def test_redirect_to_a_longer_brand_is_rejected(self):
        pages = {"clarkbrothersinvestments.com": "REDIRECT:https://clarkbrothersroofing.com/",
                 "clarkbrothersroofing.com": "<h1>Clark Brothers Roofing</h1> commercial property roofing in Fort Worth, Texas"}
        assert await self._site(pages, "CLARK BROTHERS INVESTMENTS") is None

    async def test_redirect_into_a_national_franchise_is_rejected(self):
        pages = {"dfwtrinityadvisors.com": "REDIRECT:https://svntrinity.com/",
                 "svntrinity.com": "<h1>SVN Trinity</h1> commercial real estate Fort Worth, Texas"}
        assert await self._site(pages, "DFW TRINITY ADVISORS") is None

    async def test_site_records_whether_it_mentions_texas(self):
        nyc = await self._site({"inspiredcapital.com": "<h1>Inspired Capital</h1> real estate fund in New York"}, "INSPIRED CAPITAL")
        tx = await self._site({"wingspancommercial.com": HOME}, "WINGSPAN COMMERCIAL, LLC")
        assert nyc["texas"] is False and tx["texas"] is True


class TestOneBadSiteNeverStopsTheRun:
    @pytest.mark.parametrize("error", [__import__("ssl").SSLError("record layer failure"), UnicodeDecodeError("utf-8", b"", 0, 1, "x"),
                                       ValueError("bad url"), OSError("reset")])
    async def test_unexpected_errors_mean_no_site(self, error):
        def boom(request):
            raise error
        async with httpx.AsyncClient(transport=httpx.MockTransport(boom)) as http:
            assert await find_site(http, "WINGSPAN COMMERCIAL, LLC", resolve=lambda h: True) is None


class TestPhones:
    def test_tel_links_and_formatted_numbers(self):
        from app.prospects.enrich import extract_phones
        page = '<a href="tel:+12145551234">Call</a> Office: (512) 555-0199 · Fax: 512-555-0100 · Lic 123456789'
        assert extract_phones(page) == ["(214) 555-1234", "(512) 555-0199"]

    def test_fax_numbers_are_skipped(self):
        from app.prospects.enrich import extract_phones
        assert extract_phones("Fax: (214) 555-0000") == []

    async def test_find_site_returns_phone(self):
        page = HOME.replace("</body>", '<a href="tel:2145559876">call</a></body>')
        def handler(request):
            return httpx.Response(200, text=page) if request.url.host == "wingspancommercial.com" else httpx.Response(404)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            site = await find_site(http, "WINGSPAN COMMERCIAL, LLC", resolve=lambda h: True)
        assert site["phone"] == "(214) 555-9876"

    def test_placeholder_numbers_are_skipped(self):
        from app.prospects.enrich import extract_phones
        assert extract_phones("Call (333) 333-3333 or (214) 555-0101") == ["(214) 555-0101"]

    async def test_texas_number_preferred_over_out_of_state_one(self):
        page = HOME.replace("</body>", "HQ (303) 555-1111 · Dallas (214) 555-2222</body>")
        def handler(request):
            return httpx.Response(200, text=page) if request.url.host == "wingspancommercial.com" else httpx.Response(404)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            site = await find_site(http, "WINGSPAN COMMERCIAL, LLC", resolve=lambda h: True)
        assert site["phone"] == "(214) 555-2222"
        assert site["out_of_state_phone"] is False

    async def test_site_with_only_out_of_state_numbers_is_flagged(self):
        page = HOME.replace("</body>", '<a href="tel:7205551949">call</a></body>')
        def handler(request):
            return httpx.Response(200, text=page) if request.url.host == "wingspancommercial.com" else httpx.Response(404)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            site = await find_site(http, "WINGSPAN COMMERCIAL, LLC", resolve=lambda h: True)
        assert site["out_of_state_phone"] is True

    @pytest.mark.parametrize("phones, expected", [(["(425) 555-0101", "(833) 555-0101"], True),
                                                  (["(800) 555-0101"], False), ([], False),
                                                  (["(703) 555-0101", "(972) 555-0101"], False)])
    def test_toll_free_numbers_do_not_hide_an_out_of_state_office(self, phones, expected):
        from app.prospects.enrich import no_texas_phone
        assert no_texas_phone(phones) is expected

    @pytest.mark.parametrize("phone, expected", [("(214) 555-0101", False), ("(800) 555-0101", False),
                                                 ("(720) 555-0101", True), (None, False)])
    def test_out_of_state_phone(self, phone, expected):
        from app.prospects.enrich import is_out_of_state_phone
        assert is_out_of_state_phone(phone) is expected
