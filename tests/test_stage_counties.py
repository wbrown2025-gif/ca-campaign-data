"""Rules of the Sacramento, San Mateo and Gambling Control Commission staging, on literal samples (no network)."""
import csv
import gzip

import pytest

from influence.stage_counties import (base_no, cards_ties, fiscal_year, government, person, private_couple, read_cards, read_rstf, read_sac,
                                      read_smc, report_links, sac_amount, sac_ties, smc_keep, smc_ties)


@pytest.mark.parametrize("name, want", [
    ("Falaschi, Robert E", ("Falaschi", "Robert E")), ("Goodman Jr, Rodney, CPA", ("Goodman Jr", "Rodney")),
    ("Dr. Jennifer Hatch DVM", ("Hatch", "Jennifer")), ("Michael Di Roma", ("Di Roma", "Michael")),
    ("Jerome D. Hall, PE", ("Hall", "Jerome D.")), ("Melinda Guzman, APC", None), ("J.P. Morgan Chase, N.A", None),
    ("Ray Gaskin Service", None), ("John Wootton Integration", None), ("Exploratorium, the", None), ("Kitchell CEM, Inc.", None),
])
def test_person(name, want):
    assert person(name) == want


def test_couple():
    assert private_couple("Doe, John and Mary")
    assert not private_couple("Ellis, Bueler and Makus")


@pytest.mark.parametrize("name, want", [
    ("Redwood City, City of", True), ("SHRA", True), ("State Cal Trans", True), ("California Volunteers", True),
    ("CSAC Excess Insurance Authority", True), ("Samtrans", True), ("Health Plan of San Mateo", True),
    ("San Mateo County Bar Associati", False), ("City of Refuge Sacramento", False), ("Salvation Army", False),
    ("Recology San Mateo County", False), ("Friends of the Sacramento Public Library", False), ("Golden State Fire Apparatus, Inc.", False),
])
def test_government(name, want):
    assert government(name) is want


def test_contract_numbers_and_amounts():
    assert [base_no(x) for x in ("2017-0781-35", "2017-0781-A", "PRC000953-2", "98-028-14")] == ["2017-0781", "2017-0781", "PRC000953", "98-028"]
    rows = lambda *v: [{"a": x} for x in v]
    assert sac_amount(rows(100.0, 140.0, -20.0, 0.0), "2020-0001") == (140.0, False)      # never added up
    assert sac_amount(rows(6_498_246.1, 351_675.0), "2006-0317") == (6_498_246.1, False)  # change orders are no sign of a typo
    assert sac_amount(rows(645_553_934.0, 65_111_130.0), "2000-0127") == (65_111_130.0, True)
    assert sac_amount(rows(5_688_077_260.0, 15_018_000.0), "2013-0023") == (None, True)


def test_sacramento(tmp_path):
    p = tmp_path / "sac.csv"
    head = "OBJECTID CONTRACT_DATE CONTRACT_NUMBER OTHER_PARTY PROJECT_NAME PROJECT_AMOUNT DEPARTMENT".split()
    data = [("2019/01/02", "2019-0001", "Acme Paving Inc", "Elm Street Overlay", "500000"),
            ("2019/06/02", "2019-0001-1", "Acme Paving, Inc.", "Elm Street Overlay", "650000"),
            ("2019/07/02", "2019-0001-2", "", "Elm Street Overlay", "0"),
            ("2019/08/02", "2019-0001-3", "Akme Paveing Inc", "Elm Street Overlay", "640000"),      # misspelled: same contract
            ("2019/03/02", "2019-0002", "County of Sacramento", "Radio", "90000"),
            ("2019/03/02", "2019-0003", "Doe Family LLC", "Clean Energy CFD 2012-01", "20000"),
            ("2020/08/27", "2020-0004", "Jane Roe", "CARES Creative Economy Grant", "1500"),
            ("2020/03/02", "2020-0005", "Anthem Blue Cross", "Health Plan Provider Agreement", "3384417"),
            ("2020/03/02", "2020-0006", "Sump Works LLC", "Sewer repair 973 to 977 Oak Way", "12000"),
            ("1998/03/02", "98-028", "Old Co Inc", "Sump 2", "12000")]
    with open(p, "w", newline="", encoding="utf-8-sig") as f:
        csv.writer(f).writerows([head] + [(i, *r, "City Clerk") for i, r in enumerate(data, 1)])
    contracts, why = read_sac(str(p))
    ties = {t[6]: t for t in sac_ties(contracts)}
    assert set(ties) == {"Acme Paving Inc", "Akme Paveing Inc", "Sump Works LLC"}
    assert (ties["Acme Paving Inc"][13], ties["Acme Paving Inc"][-1]) == (650000, 2)
    assert ties["Akme Paveing Inc"][13] is None                       # the sum counts once
    assert "973" not in ties["Sump Works LLC"][16]
    assert why["another government"] == why["a person given aid"] == why["before 2000 or no date"] == 1
    assert why["not a contractor's job"] == 2 and why["no party named"] == 1   # a blank party that fits two is not guessed


def test_san_mateo(tmp_path):
    assert (fiscal_year("2025-07-01"), fiscal_year("2025-06-30"), fiscal_year("1999-08-01")) == ("2025-26", "2024-25", "1999-00")
    assert smc_keep("Telecare Corporation", "A1", "5856") is None
    assert smc_keep("Payroll Costs", "PAYROLL", "4111")
    assert smc_keep("Jefferson Union High School Di", "A1", "5856") == "another government"
    assert smc_keep("Doe, Jane", "A1", "6125") and smc_keep("Doe, Jane", "T1", "5184")
    p = tmp_path / "smc-2025.csv.gz"
    head = ["Vendor Name", "Vendor ID", "Acct Code", "Total Dollar Amount", "Department Code", "Department", "Check Date", "Account Description"]
    with gzip.open(p, "wt", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows([head, ["Acme Labs Inc", "A1", "5856", "100.50", "66000", "Medical Center", "2025-06-30", "Lab"],
                                 ["Acme Labs Inc", "A1", "5856", "-0.50", "66000", "Medical Center", "2025-06-01", "Lab"],
                                 ["Acme Labs Inc", "A1", "5856", "7", "66000", "Medical Center", "2025-07-01", "Lab"],
                                 ["Doe, Jane", "A2", "5856", "900", "66000", "Medical Center", "2025-07-01", "Training"]])
    net, why = read_smc([str(p)])
    ties = list(smc_ties(net))
    assert [(t[0], t[6], t[13], t[19]) for t in ties] == [("Medical Center (San Mateo County)", "Acme Labs Inc", 100.0, 2),
                                                         ("Medical Center (San Mateo County)", "Acme Labs Inc", 7.0, 1)]
    assert why["rows", "all"] == 4 and why["rows", "a person with under $10,000"] == 1


def test_cardrooms():
    tr = "<tr><td>{}</td><td> {} </td><td>{}</td><td>Active</td><td><a></a></td></tr>"
    page = 'Total Active Owners: <b>3</b><table class="licenseList">' + tr.format("GEOW-000001", "Jane van Doe", "Elm Card Room") \
        + tr.format("GEOW-000002", "Doe Family Trust", "Elm Card Room") + tr.format("GEEN-000003", "Elm Inc.", "Elm Card Room") + "</table>"
    rows, said = read_cards(page)
    assert len(rows) == said == 3
    ties = list(cards_ties(rows, "2026-12-25"))
    assert [(t[0], t[1], t[2], t[6], t[12]) for t in ties] == [("van Doe", "person", "Jane", "Elm Card Room", "owns"),
                                                              ("Doe Family Trust", "org", None, "Elm Card Room", "owns"),
                                                              ("Elm Inc.", "org", None, "Elm Card Room", "owns")]
    assert ties[2][15] == "Cardroom licence holder" and all(t[13] is None for t in ties)


def test_tribal_fund():
    text = """Exhibit 1
1 Elm Indian Rancheria $275,000.00 $47,703.60 $0.00 $322,703.60 $26,586,089.02
2 Oak Band of Indians of
the Owens Valley 275,000.00 .00 .00 275,000.00 26,586,089.02
3 Ash Tribe 1 .00 .00 .00 .00 1,000,000.00
Total $550,000.00 $47,703.60 $0.00 $597,703.60 $54,172,178.04
Exhibit 2
"""
    paid, total = read_rstf(text)
    assert paid == {"Elm Indian Rancheria": 322703.60, "Oak Band of Indians of the Owens Valley": 275000.0}
    assert total == pytest.approx(sum(paid.values()))
    page = ('<a href="documents/rstfi/a.pdf">Quarter Ended: 03/31/2026</a> <a href="documents/rstfi/b.pdf">REVISED Quarter Ended: 03/31/2026</a>'
            '<a href="documents/rstfi/c.pdf">Quarter Ended: 06/30/2026</a>')
    assert report_links(page) == [("2026-06-30", "documents/rstfi/c.pdf"), ("2026-03-31", "documents/rstfi/b.pdf")]


def test_aid_account_keeps_nonprofits():
    assert smc_keep("Samaritan House", "Z1", "6124") is None
    assert smc_keep("Doe, Jane", "A1", "6124")


def test_sacramento_live_table(tmp_path, monkeypatch):
    from influence import stage_counties as sc
    table = [dict(OBJECTID=i, CONTRACT_DATE=ms, CONTRACT_NUMBER=f"2025-000{i}", OTHER_PARTY="Acme Paving, Inc.", PROJECT_NAME="Road",
                  PROJECT_AMOUNT=a, DEPARTMENT="City Clerk") for i, ms, a in ((1, 1735689600000, 5.0), (2, 32309769600000, None), (9, None, 7.0))]

    def answer(short=0):
        def f(**q):
            if "returnCountOnly" in q:
                return {"count": len(table) + short}
            after = int(q["where"].split(">")[1])
            return {"features": [{"attributes": r} for r in table if r["OBJECTID"] > after][:2]}
        return f
    got = {}
    monkeypatch.setattr(sc, "sac_query", answer())
    assert sc.fetch_sac(str(tmp_path), got, False) and got["sac.csv"]["rows"] == 3
    lines = (tmp_path / "sac.csv").read_text().splitlines()
    assert lines[1].startswith("1,2025/01/01 00:00:00+00,2025-0001") and lines[2].split(",")[-2] == "" and len(lines) == 4
    monkeypatch.setattr(sc, "sac_query", answer(short=1))      # a page went missing: the older file stays
    assert not sc.fetch_sac(str(tmp_path), got, False) and len((tmp_path / "sac.csv").read_text().splitlines()) == 4
