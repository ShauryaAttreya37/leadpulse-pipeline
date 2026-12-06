from datetime import date

import pytest

from app.signals.classify import (
    classify_naics,
    is_residential_address,
    has_commercial_unit,
    permit_to_signal,
    tabc_rows_to_signals,
    soql_quote,
    drop_virtual_offices,
    flag_acquisitions,
)

TODAY = date(2026, 12, 6)


def permit_row(**overrides):
    row = {
        "taxpayer_number": "32000000001",
        "taxpayer_name": "SYNTHETIC TACOS LLC",
        "taxpayer_address": "100 CONGRESS AVE STE 200",
        "taxpayer_city": "AUSTIN",
        "taxpayer_state": "TX",
        "taxpayer_organization_type": "CL",
        "outlet_number": "1",
        "outlet_name": "SYNTHETIC TACOS",
        "outlet_address": "500 E 6TH ST STE 101",
        "outlet_city": "AUSTIN",
        "outlet_state": "TX",
        "outlet_zip_code": "78701",
        "outlet_naics_code": "722513",
        "outlet_permit_issue_date": "2026-12-02T00:00:00.000",
        "outlet_first_sales_date": "2027-01-05T00:00:00.000",
    }
    row.update(overrides)
    return row


class TestClassifyNaics:
    @pytest.mark.parametrize("code,expected", [
        ("722513", "Restaurant"),
        ("722410", "Bar"),
        ("448190", "Retail store"),
        ("812112", "Salon / personal care"),
        ("713940", "Fitness studio"),
        ("621111", "Medical / health clinic"),
    ])
    def test_storefront_codes_get_a_category(self, code, expected):
        category, tier = classify_naics(code)
        assert category == expected
        assert tier == "storefront"

    @pytest.mark.parametrize("code", ["541511", "511210", "561720"])
    def test_office_codes_are_office_tier(self, code):
        assert classify_naics(code)[1] == "office"

    @pytest.mark.parametrize("code", ["454110", "722330", "711510", "238220", "", None])
    def test_online_mobile_and_trade_codes_are_excluded(self, code):
        assert classify_naics(code)[1] == "excluded"


class TestAddressHeuristics:
    @pytest.mark.parametrize("address", [
        "600 GUADALUPE ST APT 5509",
        "12113 Dessau Rd Apartment 14",
        "507 PRESSLER ST APT. 5105",
    ])
    def test_apartments_are_residential(self, address):
        assert is_residential_address(address)

    @pytest.mark.parametrize("address", ["1050 E 11TH ST STE 100", "8701 W HIGHWAY 71 SUITE 201F", "2055 S LAMAR BLVD"])
    def test_shops_are_not_residential(self, address):
        assert not is_residential_address(address)

    def test_suite_counts_as_commercial_unit(self):
        assert has_commercial_unit("1050 E 11TH ST STE 100")
        assert has_commercial_unit("10815 N Lamar Blvd Suite 300")
        assert not has_commercial_unit("2055 S LAMAR BLVD")


class TestPermitToSignal:
    def test_new_restaurant_opening_soon_scores_high(self):
        signal = permit_to_signal(permit_row(), today=TODAY)
        assert signal is not None
        assert signal.business_name == "Synthetic Tacos"
        assert signal.legal_name == "Synthetic Tacos LLC"
        assert signal.category == "Restaurant"
        assert signal.opens_on == date(2027, 1, 5)
        assert signal.signal_date == date(2026, 12, 2)
        assert signal.score >= 70
        assert any("Opens" in reason for reason in signal.reasons)

    def test_second_location_is_flagged_as_expansion(self):
        signal = permit_to_signal(permit_row(outlet_number="4"), today=TODAY)
        assert signal.is_expansion
        assert signal.location_number == 4
        assert any("location #4" in reason for reason in signal.reasons)

    def test_apartment_address_is_dropped(self):
        assert permit_to_signal(permit_row(outlet_address="600 GUADALUPE ST APT 5509"), today=TODAY) is None

    def test_online_seller_is_dropped(self):
        assert permit_to_signal(permit_row(outlet_naics_code="454110"), today=TODAY) is None

    def test_old_first_sale_date_means_paperwork_not_a_new_location(self):
        row = permit_row(outlet_first_sales_date="2014-07-01T00:00:00.000")
        assert permit_to_signal(row, today=TODAY) is None

    def test_office_business_needs_a_suite_to_count(self):
        at_home = permit_row(outlet_naics_code="541511", outlet_address="3 YUCCA DR")
        in_suite = permit_row(outlet_naics_code="541511", outlet_address="1515 S CAPITAL OF TEXAS HWY STE 306")
        assert permit_to_signal(at_home, today=TODAY) is None
        assert permit_to_signal(in_suite, today=TODAY) is not None

    def test_sole_proprietor_at_home_address_is_dropped(self):
        row = permit_row(
            taxpayer_organization_type="IS",
            outlet_address="1513 LAWRENCE ST",
            taxpayer_address="1513 LAWRENCE ST",
        )
        assert permit_to_signal(row, today=TODAY) is None

    def test_out_of_state_company_entering_texas_gets_a_reason(self):
        signal = permit_to_signal(permit_row(taxpayer_state="NY"), today=TODAY)
        assert any("NY" in reason for reason in signal.reasons)

    def test_key_is_stable_for_the_same_outlet(self):
        a = permit_to_signal(permit_row(), today=TODAY)
        b = permit_to_signal(permit_row(outlet_name="SYNTHETIC TACOS RENAMED"), today=TODAY)
        assert a.key == b.key

    def test_malformed_row_is_skipped_not_raised(self):
        assert permit_to_signal({"outlet_name": "X"}, today=TODAY) is None


def tabc_row(**overrides):
    row = {
        "application_id": "900001",
        "license_type": "MB",
        "applicationstatus": "Pending – In Review",
        "submission_date": "2026-12-03T00:00:00.000",
        "owner": "Synthetic Saloon, LLC",
        "address": "3100 Guadalupe St",
        "city": "Austin",
        "state": "TX",
        "zip": "787052821",
    }
    row.update(overrides)
    return row


class TestTabcRows:
    def test_companion_licences_for_one_premise_merge_into_one_signal(self):
        rows = [tabc_row(), tabc_row(application_id="900002", license_type="FB"), tabc_row(application_id="900003", license_type="LH")]
        signals = tabc_rows_to_signals(rows, today=TODAY)
        assert len(signals) == 1
        assert signals[0].category == "Bar / restaurant (mixed beverage)"
        assert signals[0].zip_code == "78705"
        assert "MB" in signals[0].source_ref

    def test_temporary_and_nonprofit_licences_are_ignored(self):
        assert tabc_rows_to_signals([tabc_row(license_type="NT")], today=TODAY) == []

    def test_package_store_is_kept(self):
        signals = tabc_rows_to_signals([tabc_row(license_type="P", owner="Synthetic Liquor LLC")], today=TODAY)
        assert signals[0].category == "Liquor store"

    def test_different_premises_stay_separate(self):
        rows = [tabc_row(), tabc_row(application_id="900009", address="2001 E Riverside Dr")]
        assert len(tabc_rows_to_signals(rows, today=TODAY)) == 2


class TestSoqlQuote:
    def test_quotes_are_escaped(self):
        assert soql_quote("O'Donnell") == "'O''DONNELL'"

    def test_rejects_characters_outside_place_names(self):
        with pytest.raises(ValueError):
            soql_quote("Austin') OR (1=1")


class TestNoiseRules:
    @pytest.mark.parametrize("address", ["10004 DEER CHASE TRL", "8509 ADIRONDACK CV", "3 YUCCA CT", "3339 CASEYBRIDGE CT UNIT 1409"])
    def test_residential_street_types_and_big_unit_numbers_are_residential(self, address):
        assert is_residential_address(address)

    @pytest.mark.parametrize("address", ["4501 W BRAKER LN STE C", "1023 SPRINGDALE RD UNIT 2A", "2015 E RIVERSIDE DR"])
    def test_commercial_addresses_are_not_residential(self, address):
        assert not is_residential_address(address)

    def test_five_digit_suite_is_a_mailbox(self):
        assert permit_to_signal(permit_row(outlet_address="5900 BALCONES DR STE 34931"), today=TODAY) is None

    def test_food_service_contractors_are_excluded(self):
        assert classify_naics("722310")[1] == "excluded"

    def test_business_already_trading_for_months_is_dropped(self):
        row = permit_row(outlet_first_sales_date="2026-10-01T00:00:00.000", outlet_permit_issue_date="2026-12-03T00:00:00.000")
        assert permit_to_signal(row, today=TODAY) is None


class TestBatchRules:
    def test_shared_address_used_by_three_businesses_is_a_virtual_office(self):
        rows = [permit_row(taxpayer_number=f"3200000000{i}", taxpayer_name=f"CO {i} LLC", outlet_name=f"CO {i}",
                           outlet_address="5900 BALCONES DR STE 100")
                for i in range(3)]
        signals = [permit_to_signal(r, today=TODAY) for r in rows]
        assert drop_virtual_offices(signals) == []

    def test_two_businesses_at_one_address_are_kept(self):
        rows = [permit_row(taxpayer_number=f"3200000000{i}", outlet_name=f"CO {i}") for i in range(2)]
        assert len(drop_virtual_offices([permit_to_signal(r, today=TODAY) for r in rows])) == 2

    def test_one_owner_taking_several_sites_at_once_is_flagged_as_acquisition(self):
        rows = [permit_row(outlet_number=str(n), outlet_address=f"{n}00 MAIN ST STE 1") for n in (14, 15, 17)]
        signals = flag_acquisitions([permit_to_signal(r, today=TODAY) for r in rows])
        assert all(not s.is_expansion for s in signals)
        assert all("ownership change" in s.reasons[0] for s in signals)
        assert all(s.score < 70 for s in signals)


def test_malformed_outlet_number_does_not_crash():
    assert permit_to_signal(permit_row(outlet_number="N/A"), today=TODAY).location_number == 1


def test_trailing_newline_city_is_rejected():
    with pytest.raises(ValueError):
        soql_quote("Austin\n")


class TestDoubleCheckFixes:
    @pytest.mark.parametrize("address", [
        "5473 BLAIR RD STE 100 # 625012",
        "1201 FANNIN ST STE 262 PMB 17833186",
        "3500 OAK LAWN AVE STE 460A PMB 2158",
        "2400 N HENDERSON AVE STE B # 1004",
    ])
    def test_private_mailboxes_are_dropped(self, address):
        assert permit_to_signal(permit_row(outlet_address=address), today=TODAY) is None

    def test_two_unrelated_companies_in_one_suite_is_a_virtual_office(self):
        rows = [permit_row(taxpayer_number=f"3200000000{i}", taxpayer_name=f"CO {i} LLC", outlet_name=f"CO {i}",
                           outlet_address="440 LOUISIANA ST STE 900") for i in range(2)]
        assert drop_virtual_offices([permit_to_signal(r, today=TODAY) for r in rows]) == []

    def test_two_companies_on_one_street_number_different_suites_are_kept(self):
        rows = [permit_row(taxpayer_number=f"3200000000{i}", taxpayer_name=f"CO {i} LLC", outlet_name=f"CO {i}",
                           outlet_address=f"8550 WINKLER DR STE {s}") for i, s in enumerate("BC")]
        assert len(drop_virtual_offices([permit_to_signal(r, today=TODAY) for r in rows])) == 2

    def test_two_sites_same_owner_same_opening_day_is_a_possible_takeover(self):
        rows = [permit_row(outlet_number=str(n), outlet_address=f"{n}00 MAIN ST STE 1") for n in (2, 3)]
        signals = flag_acquisitions([permit_to_signal(r, today=TODAY) for r in rows])
        assert all("ownership change" in s.reasons[0] and s.score < 70 for s in signals)

    def test_two_sites_same_owner_different_opening_days_stay_expansions(self):
        rows = [permit_row(outlet_number="2", outlet_address="200 MAIN ST STE 1"),
                permit_row(outlet_number="3", outlet_address="300 MAIN ST STE 1",
                           outlet_first_sales_date="2027-02-20T00:00:00.000")]
        signals = flag_acquisitions([permit_to_signal(r, today=TODAY) for r in rows])
        assert all(s.is_expansion for s in signals)

    @pytest.mark.parametrize("raw,expected", [
        ("MCDONALD'S #26387", "McDonald's #26387"),
        ("MB MOTORS", "MB Motors"),
        ("KMD ONLINE LLC", "KMD Online"),
        ("PP&P RENTAL LLC", "PP&P Rental"),
    ])
    def test_names_keep_acronyms_and_mc_prefix(self, raw, expected):
        from app.signals.classify import display_name
        assert display_name(raw) == expected

    def test_suite_letter_stays_uppercase(self):
        assert permit_to_signal(permit_row(outlet_address="11810 BELLAIRE BLVD STE A"), today=TODAY).address == "11810 Bellaire Blvd Ste A"

    def test_tabc_all_caps_address_is_tidied(self):
        signals = tabc_rows_to_signals([tabc_row(address="5402 NORDLING RD")], today=TODAY)
        assert signals[0].address == "5402 Nordling Rd"

    @pytest.mark.parametrize("code,expected", [
        ("446120", "Health and beauty store"),
        ("445310", "Liquor store"),
        ("312130", "Brewery / winery / distillery"),
    ])
    def test_category_labels(self, code, expected):
        assert classify_naics(code)[0] == expected

    def test_parking_lots_are_excluded(self):
        assert classify_naics("812930")[1] == "excluded"


class TestSecondPassFixes:
    @pytest.mark.parametrize("raw,expected", [
        ("1050 E 11TH ST STE 100", "1050 E 11th St Ste 100"),
        ("8701 W HIGHWAY 71 STE 201F", "8701 W Highway 71 Ste 201F"),
        ("6223 US HIGHWAY 87 E STE 10", "6223 US Highway 87 E Ste 10"),
    ])
    def test_address_casing(self, raw, expected):
        assert permit_to_signal(permit_row(outlet_address=raw), today=TODAY).address == expected

    @pytest.mark.parametrize("raw,expected", [
        ("J'S DELI", "J's Deli"),
        ("B&A LIQUOR", "B&A Liquor"),
        ("WILD OKRA, L.L.C.", "Wild Okra"),
        ("TEXAS DIGITAL CO.", "Texas Digital"),
    ])
    def test_name_casing(self, raw, expected):
        from app.signals.classify import display_name
        assert display_name(raw) == expected

    def test_stadium_gate_vendor_is_dropped(self):
        assert permit_to_signal(permit_row(outlet_address="8334 FANNIN ST GATE 8"), today=TODAY) is None

    def test_flea_market_booth_is_dropped(self):
        assert permit_to_signal(permit_row(outlet_address="3903 EISENHAUER RD # BOOTHM12"), today=TODAY) is None

    def test_tabc_address_with_city_appended_is_trimmed(self):
        row = tabc_row(address="821 W Vickery Blvd, Fort Worth, TX 76104", city="Fort Worth")
        assert tabc_rows_to_signals([row], today=TODAY)[0].address == "821 W Vickery Blvd"

    def test_same_mailing_and_shop_address_without_suite_is_marked_possibly_home_based(self):
        home = permit_row(outlet_address="5707 ORCHID LN", taxpayer_address="5707 ORCHID LN",
                          outlet_first_sales_date="2026-12-01T00:00:00.000")
        shop = permit_row(outlet_address="4848 LEMMON AVE", taxpayer_address="6149 DEL NORTE LN",
                          outlet_first_sales_date="2026-12-01T00:00:00.000")
        home_signal, shop_signal = permit_to_signal(home, today=TODAY), permit_to_signal(shop, today=TODAY)
        assert home_signal.score < 55 <= shop_signal.score
        assert any("home-based" in r for r in home_signal.reasons)
