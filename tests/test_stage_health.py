"""Parsing of the Medicare ownership files and the foreign agent registrations, on literal samples (no network)."""
from collections import Counter

from influence import stage_health as S

HEAD = {"DOING BUSINESS AS NAME": "", "ORGANIZATION TYPE STRUCTURE": "LLC", "STATE": "CA", "ENROLLMENT STATE": "CA", "CITY": "FRESNO", "CCN": "055001"}
PLACES, _ = S.facilities([
    {**HEAD, "ENROLLMENT ID": "O1", "ORGANIZATION NAME": "ELM CARE LLC", "DOING BUSINESS AS NAME": "ELM POST ACUTE"},
    {**HEAD, "ENROLLMENT ID": "O2", "ORGANIZATION NAME": "OAK CARE LLC", "STATE": "NV"},
    {**HEAD, "ENROLLMENT ID": "O3", "ORGANIZATION NAME": "CONTRA COSTA COUNTY", "ORGANIZATION TYPE STRUCTURE": "GOVERNMENT"}])


def owner(role, kind="I", enrollment="O1", pac="1", pct="", title="", **more):
    r = {"ENROLLMENT ID": enrollment, "ASSOCIATE ID - OWNER": pac, "TYPE - OWNER": kind, "ROLE CODE - OWNER": role, "ROLE TEXT - OWNER": "",
         "ASSOCIATION DATE - OWNER": "01/02/2020", "FIRST NAME - OWNER": "ANN", "MIDDLE NAME - OWNER": "B", "LAST NAME - OWNER": "LEE",
         "TITLE - OWNER": title, "ORGANIZATION NAME - OWNER": "", "CITY - OWNER": "", "STATE - OWNER": "", "PERCENTAGE OWNERSHIP": pct,
         "ADDRESS LINE 1 - OWNER": "1 SECRET ST"}
    if kind == "O":
        r.update({"ORGANIZATION NAME - OWNER": "BIG REIT LP", "LAST NAME - OWNER": "", "FIRST NAME - OWNER": "", "CITY - OWNER": "RENO", "STATE - OWNER": "NV"})
    return {**r, **more}


def ties(*rows):
    seen = Counter()
    return [dict(zip(S.COLS, t)) for t in S.owner_ties(rows, PLACES, "Nursing home", "u", "2026-12-25", seen)], seen


def test_only_facilities_located_in_california():
    assert set(PLACES) == {"O1", "O3"}
    assert (PLACES["O3"]["name"], PLACES["O3"]["kind"]) == ("County of Contra Costa", "agency")


def test_roles_of_one_person_become_one_officer_tie_and_the_stake_its_own():
    got, seen = ties(owner("40"), owner("43", title="CEO"), owner("72"), owner("34", pct="50.00"))
    assert [(t["type"], t["category"], t["n"]) for t in got] == [("officer", "CEO", 2), ("owns", "Direct owner, 5% or more", 1)]
    assert got[1]["note"] == "Nursing home ELM POST ACUTE; 50% as filed"
    assert (got[0]["src"], got[0]["src_first"], got[0]["dst"], got[0]["dst_id"]) == ("LEE", "ANN B", "ELM CARE LLC", "ccn:055001")
    assert seen["rows"] == 4 and seen["disclosable party whose real role has its own tie"] == 1
    assert not any("SECRET" in str(v) for t in got for v in t.values())


def test_company_roles_and_flags():
    got, _ = ties(owner("35", "O", pct="0.50", **{"REIT - OWNER": "Y"}), owner("43", "O"), owner("37", "O", pac="2"), owner("72", "O", pac="3"))
    assert [t["type"] for t in got] == ["owns", "manages", "lien", "disclosed"]
    assert got[0]["note"].endswith("0.5% as filed; REIT") and got[2]["note"].endswith("share not given")
    assert (got[0]["src_city"], got[0]["src_state"], got[0]["amount"]) == ("RENO", "NV", None)


def test_nameless_and_self_rows_are_counted_not_kept():
    got, seen = ties(owner("72", **{"LAST NAME - OWNER": ""}), owner("34", "O", **{"ORGANIZATION NAME - OWNER": "Elm Care, L.L.C."}),
                     owner("34", "O", pac="9", **{"ORGANIZATION NAME - OWNER": "ELM CARE"}))
    assert seen["no owner name in the file"] == 1 and seen["the facility named as its own party"] == 1 and len(got) == 1


def test_titles():
    assert S.job(["", "AD;DPCS"], ["42"]) == "Administrator; Director of patient care services"
    assert S.job(["MD;"], ["25"]) == "Medical director"
    assert S.job(["VICE PRESIDENT/CFO"], ["40"]) == "Vice president/CFO"
    assert S.job(["N/A"], ["43", "41"]) == "Corporate director"


def test_public_bodies():
    assert S.gov_name("CITY & COUNTY OF SAN FRANCISCO") == "City and County of San Francisco"
    assert S.gov_name("THE REGENTS OF THE UNIVERSITY OF CALIFORNIA") == "Regents of the University of California"
    assert S.gov_name("STATE OF CALIFORNIA - DEPARTMENT OF DEVELOPMENTAL SERVICES") == "Department of Developmental Services"
    for private in ("CITY OF HOPE NATIONAL MEDICAL CENTER", "CITY OF ANGELS HOME HEALTH INC", "HOSPICE OF SANTA CRUZ COUNTY", "BAY CITY HEALTH LLC"):
        assert S.gov_name(private) is None


def test_note_fits_and_dates():
    n = S.note("Nursing home", "A VERY LONG TRADE NAME " * 5, "100% as filed", "private equity", "holding company", "management company")
    assert len(n) < 90 and "private equity" in n
    assert S.us_date("12/31/2099", "2026-12-25") is None and S.us_date("02/30/2020") is None and S.us_date("2/3/2020") == "2020-02-03"


def test_newest_release_wins():
    def ds(title, url):
        return {"title": title, "modified": "2026-01-01", "distribution": [
            {"mediaType": "text/csv", "downloadURL": url, "resourcesAPI": "https://x/dataset-resources/abc", "title": title}]}
    got = S.newest({"dataset": [ds("Hospital All Owners : 2026-10-01", "new"), ds("Hospital All Owners : 2025-10-01", "old"),
                                ds("Rural Health Clinic All Owners : 2026-10-01", "no")]})
    assert list(got) == ["hospital_owners"] and (got["hospital_owners"]["url"], got["hospital_owners"]["id"]) == ("new", "abc")


def test_broken_principal_rows_are_mended():
    good = ["", "Embassy of X", "12/17/2026", "IRAQ", "2244", "02/18/1971", "Firm LLP", "1 St", "", "Washington", "DC", "20006"]
    assert S.mend(good) == good
    split = ["12/01/2022", 'Railways (SAR") ', ' through Firm GMBH"', "10/12/2022", "SAUDI ARABIA", "3301", "11/10/1981", "Firm, LLC", "", "", "", "", ""]
    assert S.mend(split)[:7] == ["12/01/2022", "Railways (SAR), through Firm GMBH", "10/12/2022", "SAUDI ARABIA", "3301", "11/10/1981", "Firm, LLC"]
    glued = ["09/01/2024", 'NGO "Free and Faithful",03/25/2024"', "UKRAINE", "7383", "03/20/2024", "SIC Group USA LLC", "x", "", "Kyiv", "", ""]
    assert S.mend(glued)[2:6] == ["03/25/2024", "UKRAINE", "7383", "03/20/2024"]
    assert S.mend(["", "nothing", "to", "find"]) is None


def test_person_or_body():
    assert S.as_person("Handy, Jim ") == ("Handy", "Jim")
    assert S.as_person("Dr. Ada Mae Lee") == ("Lee", "Ada Mae")
    assert S.as_person("Jacob Stone", [("Stone", "Jacob")]) == ("Stone", "Jacob")
    for body in ("Hogan Lovells", "TIMOR GAP, E.P.", "JETRO, Los Angeles", "Hikvision USA, Inc.", "Ministry of Tourism, Saudi Arabia", "Latham & Watkins LLP"):
        assert S.as_person(body) is None


def test_foreign_agents():
    def reg(no, name, state, ended=""):
        return {"Registration Number": no, "Registration Date": "01/01/2009", "Termination Date": ended, "Name": name, "City": "X", "State": state}

    def fp(no, name, ended=""):
        return {"Registration Number": no, "Foreign Principal": name, "Foreign Principal Registration Date": "01/01/2009",
                "Foreign Principal Termination Date": ended, "Country/Location Represented": "KOREA, SOUTH", "City": "", "State": ""}

    def sf(no, last, first):
        return {"Registration Number": no, "Short Form Last Name": last, "Short Form First Name": first, "Short Form Date": "03/01/2011",
                "Short Form Termination Date": "04/01/2012"}
    regs = [reg("1", "Known Firm LLC", "DC"), reg("2", "Unknown Firm LLC", "DC"), reg("3", "Golden Firm", "CA"), reg("4", "Old Firm", "CA", "05/05/2009")]
    seen = Counter()
    got = [dict(zip(S.COLS, t)) for t in S.fara_ties(
        regs, [fp("1", "Embassy of X"), fp("1", "Gone Co", "12/31/2009"), fp("2", "Y"), fp("3", "Golden Firm"), fp("4", "Z")],
        [sf("3", "Roe", "Jo"), sf("3", "Roe", "Jo"), sf("2", "No", "One")], lambda k: k == "KNOWN FIRM", seen)]
    assert [(t["src"], t["type"], t["dst"], t["n"]) for t in got] == [("Embassy of X", "hired", "Known Firm LLC", 1), ("Golden Firm", "employs", "Roe", 2)]
    assert got[0]["note"] == "For Korea, South; active when fetched" and got[1]["note"].endswith("ended 2012-04-01")
