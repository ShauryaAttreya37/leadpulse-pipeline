import pytest

from app.prospects.classify import (
    domain_candidates,
    first_name,
    metro_for_county,
    name_fit,
)


class TestMetro:
    @pytest.mark.parametrize("county,metro", [
        ("Dallas", "Dallas"), ("COLLIN", "Dallas"), ("Tarrant", "Fort Worth"), ("Fort Bend", "Houston"),
        ("Williamson", "Austin"), ("Bexar", "San Antonio"),
    ])
    def test_counties_map_to_metros(self, county, metro):
        assert metro_for_county(county) == metro

    def test_unknown_county(self):
        assert metro_for_county("Loving") is None

    @pytest.mark.parametrize("county,metro", [("Hidalgo", "Rio Grande Valley"), ("Ector", "Midland-Odessa"),
                                              ("Lubbock", "Lubbock"), ("Comal", "San Antonio"), ("Ellis", "Dallas")])
    def test_smaller_metros_and_suburban_counties(self, county, metro):
        assert metro_for_county(county) == metro


class TestNameFit:
    @pytest.mark.parametrize("name", [
        "WINGSPAN COMMERCIAL, LLC", "ACCENT CRE LLC", "LONE STAR RETAIL ADVISORS", "NORTH TEXAS TENANT REP",
        "REDTAIL INDUSTRIAL PARTNERS",
    ])
    def test_commercial_names_score_high(self, name):
        score, reasons = name_fit(name)
        assert score >= 40 and reasons

    @pytest.mark.parametrize("name", [
        "HOUSE TO HOME REALTY GROUP, LLC", "LUXURY RESIDENTIAL TEAM", "KELLER WILLIAMS COMMERCIAL DALLAS",
        "CBRE, INC.", "JONES LANG LASALLE BROKERAGE, INC.", "CUSHMAN & WAKEFIELD OF TEXAS, INC.",
        "MARCUS & MILLICHAP REAL ESTATE INVESTMENT SERVICES OF TEXAS",
    ])
    def test_residential_franchise_and_national_firms_are_excluded(self, name):
        assert name_fit(name)[0] == 0

    def test_crest_and_creek_are_not_cre(self):
        assert name_fit("SILVER CREST REALTY")[0] < 40
        assert name_fit("CYPRESS CREEK PROPERTIES")[0] < 40

    def test_weak_words_score_low(self):
        assert 0 < name_fit("BLUEBONNET PROPERTIES LLC")[0] < 40


class TestFirstName:
    @pytest.mark.parametrize("full,expected", [
        ("KALISHA MONIQUE REED", "Kalisha"),
        ("JOHN MASON BEGZOS", "John"),
        ("J. ROBERT SMITH", "Robert"),
        ("", None),
    ])
    def test_first_name(self, full, expected):
        assert first_name(full) == expected


class TestDomainCandidates:
    def test_full_name_and_acronym_variants(self):
        candidates = domain_candidates("ACCENT COMMERCIAL REAL ESTATE, LLC")
        assert "accentcommercialrealestate.com" in candidates
        assert "accentcre.com" in candidates
        assert "accentcommercial.com" in candidates

    def test_city_commercial_realty(self):
        assert "citycommercialrealty.com" in domain_candidates("CITY COMMERCIAL REALTY LLC")

    def test_ampersand_and_punctuation_are_dropped(self):
        candidates = domain_candidates("B&G COMMERCIAL, L.L.C.")
        assert all(c.replace(".com", "").isalnum() for c in candidates)

    def test_no_duplicates_and_bounded(self):
        candidates = domain_candidates("REDTAIL COMMERCIAL PARTNERS, LLC")
        assert len(candidates) == len(set(candidates)) <= 8


class TestReviewFixes:
    def test_l_and_n_keeps_its_letters(self):
        assert "lncommercial.com" in domain_candidates("L & N COMMERCIAL, L.L.C.")

    @pytest.mark.parametrize("name", ["TEXAS HUNTING LAND", "MARTIN COLLUM REFERRAL OFFICE",
                                      "LINCOLN PROPERTY COMPANY COMMERCIAL", "FRANKLIN STREET COMMERCIAL REAL ESTATE",
                                      "GRANITE PROPERTIES INC", "HILL COUNTRY RANCH SALES"])
    def test_land_referral_and_large_firms_excluded(self, name):
        assert name_fit(name)[0] == 0

    def test_exact_domains_are_the_full_name_and_its_abbreviation(self):
        from app.prospects.classify import exact_domains
        assert exact_domains("GOLD PROPERTIES") == {"goldproperties.com"}
        assert {"accentcommercialrealestate.com", "accentcre.com"} <= exact_domains("ACCENT COMMERCIAL REAL ESTATE, LLC")
