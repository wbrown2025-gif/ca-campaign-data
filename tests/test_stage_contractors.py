from influence.stage_contractors import GPS, NEED, cut_names, dollars, find_link, party, place, ties


def row(no="CA-2020-401", **kw):
    r = dict.fromkeys(NEED)
    r.update({"Application Number": no, "Developer": "Acme Housing, Inc.", "Project Name": "Oak Court", "Project City": "Fresno",
              "Application Stage": "Placed in Service", "Total Units": 50, "Owner or Applicant Name": "Oak Court LP, a CA LP",
              "Owner/Applicant City": "Fresno", "Owner/Applicant State": "CA", "Owner/Applicant Zip": 93701,
              GPS[0]: "Acme Housing Inc", "Annual Federal Award": 1000, "Total State Award": 500})
    r.update(kw)
    return r


def got(*rows):
    return [(t["type"], t["dst"], t["amount"], t["category"]) for t in ties(list(rows), "u")[0]]


def test_link_only_on_the_treasurers_host():
    assert find_link('<a href="/sites/default/files/ctcac/List%20of%20Projects_1.xlsx">') == \
        "https://www.treasurer.ca.gov/sites/default/files/ctcac/List%20of%20Projects_1.xlsx"
    assert find_link('<a href="https://example.com/List%20of%20Projects.xlsx">') is None


def test_names():
    assert party("Ione Jose's Place, a CA LP") == [("org", "Ione Jose's Place", None)]
    assert party("Housing Alternatives, Inc., a California Non Profit") == [("org", "Housing Alternatives, Inc.", None)]
    assert party("Hampstead Partners, Inc. (30% owners of Managing G") == [("org", "Hampstead Partners, Inc.", None)]
    assert party("Philip R Hammond, Jr.") == [("person", "Hammond Jr", "Philip R")]
    assert party("Cyrus Youssefi & Daniels C. Logue") == [("person", "Youssefi", "Cyrus"), ("person", "Logue", "Daniels C.")]
    assert party("Thomas Safran & Associates Inc.")[0][0] == "org"
    assert party("CRP Affordable Housing and Community Development L")[0][1] == "CRP Affordable Housing and Community Development"
    assert party("Lincoln Avenue Capital LLC (dba Lincoln Avenue Com")[0][1] == "Lincoln Avenue Capital LLC"
    assert party("Thomas Paine Square, LLC")[0][0] == "org"
    assert party("Housing Authority of the County of Kern")[0][0] == "agency"
    assert party("Housing Authority Development Corp")[0][0] == "org"
    assert party("Monterey County Housing Authority Development Corp")[0][0] == "org"


def test_no_names_that_are_not_names():
    for s in (None, "", "TBD - SPE", "Same as Above", "To Be Formed", "20-3220086", "#REF!", "430 E. State Street, Suite 100"):
        assert party(s) == []


def test_amounts_on_one_row_and_kinds_apart():
    assert got(row()) == [("tax_credit_fed", "Acme Housing, Inc.", 1000, "developer"),
                          ("tax_credit_state", "Acme Housing, Inc.", 500, "developer"),
                          ("tax_credit_project", "Acme Housing, Inc.", None, "developer and general partner"),
                          ("tax_credit_project", "Oak Court LP", None, "owner")]


def test_owner_has_the_amount_when_no_firm_is_named_as_developer():
    t = got(row(Developer="Cyrus Youssefi", **{"Total State Award": 0, GPS[0]: None}))
    assert t == [("tax_credit_fed", "Oak Court LP", 1000, "owner"), ("tax_credit_project", "Youssefi", None, "developer")]


def test_sites_of_one_project_count_once():
    t, ps, _ = ties([row(), row(**{"Project Name": "Oak Court B", "Annual Federal Award": None, "Total State Award": None})], "u")
    assert len(ps) == 1 and sum(x["amount"] or 0 for x in t if x["type"] == "tax_credit_fed") == 1000
    assert "(2 sites)" in t[0]["note"]


def test_reservation_won_again_is_dropped_but_a_second_phase_stays():
    old = row("CA-2018-664", **{"Application Stage": "Preliminary Reservation"})
    assert {t["filing"] for t in ties([old, row("CA-2021-650")], "u")[0]} == {"CA-2021-650"}
    assert len({t["filing"] for t in ties([old, row("CA-2021-650", **{"Total Units": 20})], "u")[0]}) == 2
    assert len({t["filing"] for t in ties([row("CA-2018-664"), row("CA-2021-650")], "u")[0]}) == 2


def test_note_is_short_and_says_what_the_figure_is():
    n = ties([row(**{"Project Name": "x" * 200, "Application Stage": "Preliminary Reservation"})], "u")[0][0]["note"]
    assert len(n) < 90 and n.endswith(", Fresno, 2020: reserved federal credit per year, 10 years")


def test_cut_names_place_and_dollars():
    full = "Metropolitan Area Advisory Committee on Anti-Poverty of San Diego"
    assert cut_names([row(Developer=full[:50]), row(Developer=full)]) == {full[:50]: full}
    assert place(row(**{"Owner/Applicant State": "AZ"})) == (None, None)
    assert place(row(**{"Owner/Applicant State": "ca"})) == ("Fresno", "CA")
    assert dollars("$1,234.50") == 1234.5 and dollars(None) is None and dollars(0) is None
