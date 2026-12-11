from influence.normalize import org_key, person_key, clean_date, employer_key


def test_org_variants_merge():
    assert org_key("California New Car Dealers Assoc. PAC") == org_key("CA New Car Dealers Association PAC")
    assert org_key("AT&T Services Inc. and its Affiliates") == org_key("AT&T Services, Inc.")
    assert org_key("The KAL Group, Inc.") == "KAL GROUP"


def test_state_committee_name_order():
    assert org_key("RIVAS FOR ASSEMBLY 2024; ROBERT") == org_key("Robert Rivas for Assembly 2024")


def test_issues_pac_stays_separate():
    assert org_key("California New Car Dealers Association PAC") != org_key("California New Car Dealers Association Issues PAC")


def test_people_need_city():
    assert person_key("Bollinger", "Kay M.", "Redlands") == person_key("BOLLINGER", "Kay", "redlands")
    assert person_key("Bollinger", "Kay", "Redlands") != person_key("Bollinger", "Kay", "Fresno")


def test_bad_dates_dropped():
    assert clean_date("1015-11-01") is None and clean_date("5206-05-05") is None
    assert clean_date("2026-04-06") == "2026-04-06"


def test_junk_employers():
    assert employer_key("n/a") is None and employer_key("Retired") is None
    assert employer_key("Kaiser Permanente") == "KAISER PERMANENTE"
