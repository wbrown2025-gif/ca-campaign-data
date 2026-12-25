"""CalPERS papers: agenda links, the fee table's columns and wrapped rows, the placement form, names. No network."""
import sys

from influence import stage_pensions as S


def link(path, words):
    return f'<a href="https://www.calpers.ca.gov/documents/{path}/download?inline">{words}</a>'


def put(row, y, right=()):
    """Words of one printed line: {left edge: text}; 6 points a letter."""
    return [(float(x), y, x + 6.0 * len(t), y, t) for x, t in row.items()]


def test_wanted_reads_every_address_shape():
    page = (link("202603-invest-agenda-item05e-00-a-mar16", "Disclosure of <b>Placement Agent</b> Fees")
            + link("202603-invest-agenda-item05e-07-a-mar16", "Attachment 7 (PDF)")
            + link("202506-invest-agenda-item04e", "Disclosure of Placement Agent Fees") + link("202506-invest-agenda-item04e-05", "Attachment 5")
            + link("202511-invest-agenda-item04f-00-a-0", "t") + link("202511-invest-agenda-item04f-00-a-0", "Report on (AB 2833) Fee Disclosure")
            + link("202511-invest-agenda-item04f-01-a-0", "Attachment 1") + link("202511-invest-agenda-item06a-00-a", "Quarterly Report"))
    assert [(p["kind"], p["item"], p["att"]) for p in S.wanted(page, "x")] == [
        ("agents", "05e", "00"), ("agents", "05e", "07"), ("agents", "04e", "00"), ("agents", "04e", "05"), ("fees", "04f", "00"), ("fees", "04f", "01")]


def test_money():
    assert S.money("(2,766,277)") == -2766277 and S.money("-14,525") == -14525 and S.money("0") == 0
    assert S.money("-") is None and S.money("NM") is None and S.money(None) is None and S.money("16.3%") is None


def table():
    """A page of 16 columns, 100 points each; the first starts at 0."""
    ws = []
    for n in range(1, 17):
        mid = 100 * n - 50
        ws += [(mid - 22.0, 10.0, mid + 14.0, 10.0, "Column"), (mid + 16.0, 10.0, mid + 22.0, 10.0, str(n))]
    ws += put({1: "Requirements"}, 20.0) + put({20: "AIV", 41: "name", 330: "($)"}, 30.0)
    return ws


def test_fee_rows_join_wrapped_names_and_find_the_total():
    ws = table()
    ws += put({1: "Alpha", 40: "Fund"}, 50.0) + put({101: "www.a.com", 330: "500,000", 1320: "1,234", 1540: "(77)"}, 50.4)
    # a name on two lines: the site stands at the bottom, the figures in the middle
    ws += put({1: "Beta", 40: "Partners"}, 60.0) + put({330: "800,000", 1320: "20,701"}, 63.0) + put({1: "II,", 40: "L.P."}, 66.0) + put({101: "www.b.com"}, 66.3)
    ws += put({1: "Gamma"}, 72.6) + put({330: "100,000"}, 72.8)
    ws += put({325: "1,400,000", 1320: "21,935"}, 90.0)
    rows = S.fee_rows(ws)
    assert [r.get(1) for r in rows] == ["Alpha Fund", "Beta Partners II, L.P.", "Gamma", None]
    assert rows[0][14] == "1,234" and rows[0][16] == "(77)" and 13 not in rows[0]
    assert rows[1][2] == "www.b.com" and rows[1][4] == "800,000" and rows[1][14] == "20,701"
    assert S.check_table([{"kind": "x", "cells": r} for r in rows], "test") == 1         # 16 has no printed total here


def test_fee_ties_keep_fees_and_carry_apart():
    t = [{"cells": {1: "Blackstone Capital Partners VII L.P.", 2: "http://www.blackstone.com", 10: "15", 13: "5", 14: "10", 15: "99", 16: "7"}},
         {"cells": {1: "BPP Life Sciences Co-Invest", 2: "https://www.blackstone.com/", 14: "100"}}, {"cells": {14: "110"}}]
    got = {r["category"]: r for r in S.fee_ties(t, 2026, "u", "f")}
    assert got["Fund fees and costs"]["amount"] == 115 and got["Fund fees and costs"]["n"] == 2 and got["Carried interest"]["amount"] == 7
    assert got["Carried interest"]["dst"] == "Blackstone" and got["Carried interest"]["note"] == "CalPERS share, 2026: Blackstone Capital Partners VII"


def test_manager():
    assert S.manager("Oak HC/FT Partners V, L.P.", "http://www.57stars.net") == ("Oak HC/FT", True)
    assert S.manager("Sylvanus LLC", "https://www.gfplp.com/") == ("Sylvanus LLC", False)


def test_people():
    assert S.people("Tony Hass: Partner in KKR Global Client Solutions (\"KCS\")\nDaniel Remondi: Associate in KKR") == [
        ("Hass", "Tony", 'Partner in KKR Global Client Solutions ("KCS")'), ("Remondi", "Daniel", "Associate in KKR")]
    assert [p[:2] for p in S.people("Seth Plattus, Greg Gordon, Dan\nMcLaughlin & Sara Ho (Morgan) (all employees of Cerberus Capital Management, LP)")] == [
        ("Plattus", "Seth"), ("Gordon", "Greg"), ("McLaughlin", "Dan"), ("Ho", "Sara")]
    assert [p[:2] for p in S.people("Wendy Pryce\nKenneth McRay")] == [("Pryce", "Wendy"), ("McRay", "Kenneth")]
    assert [p[:2] for p in S.people("Brookfield Private Advisors LLC, Affiliated broker dealer; Chris Harris, Client relationship manager employed by\nBPAL")] == [("Harris", "Chris")]
    assert S.rank("TPG Partner, registered lobbyist") == "Partner" and S.rank("Head of IR of B Capital") == "Head of Investor Relations"
    assert S.rank("(Managing Director, Investor Relations/Employee)") == "Managing Director"


def test_form_gives_each_label_its_own_lines():
    ws = put({300: "FOR", 330: "PERIOD", 380: "ENDING:"}, 10.0)
    ws += put({20: "Firm", 50: "Name", 200: "Acme"}, 30.0) + put({20: "Fund*", 200: "Acme", 240: "II"}, 44.0)
    ws += put({200: "Ann", 230: "Lee"}, 60.0) + put({20: "Placement", 80: "Agent", 115: "/", 122: "Firm**"}, 67.0) + put({200: "Bo", 230: "Ray"}, 74.0)
    ws += put({20: "Notes", 200: "None"}, 90.0) + put({20: "*Fund", 60: "names"}, 120.0)
    f = S.form(ws)
    assert (f["firm"], f["fund"], f["agent"], f["notes"]) == ("Acme", "Acme II", "Ann Lee\nBo Ray", "None")


def test_the_same_disclosure_counts_once():
    form = dict(firm="Bain Capital Credit, LP", fund="Fund V, L.P.", agent="Steve Radakovich: Firm Employee", employment="Internal employee(s)",
                registered="", pay="approximately $5000", url="u", meeting="202403", item="05e", page=1, period="January 31, 2024")
    rows = S.agent_ties([form, {**form, "period": "April 30, 2024", "fund": "Fund V, LP."}, {**form, "fund": "Fund VI"}])
    assert len(rows) == 1 and rows[0]["type"] == "employs" and rows[0]["src"] == "Bain Capital, LP" and rows[0]["n"] == 2
    assert rows[0]["amount"] is None and rows[0]["date"] == "2024-04-30"         # part of a salary is not a fee


def test_agent_firm_fee():
    form = dict(firm="Nomura Corporate Research and Asset Management", fund="Contract 1", employment="Internal employee(s)", url="u", meeting="202303", item="05e",
                page=7, period="January 31, 2023", agent="Roy Freeman: NAM-USA, Executive Director", registered="",
                pay="For calendar year 2022, NCRAM paid approximately $287,072 to NAM- USA with respect to the CalPERS assets.")
    paid, person = S.agent_ties([form])
    assert paid["type"] == "paid" and paid["amount"] == 287072 and paid["dst"] == person["dst"] == "Nomura Asset Management U.S.A. Inc."
    assert person["type"] == "officer" and person["src"] == "Freeman" and person["category"] == "Executive Director"


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-q"]))
