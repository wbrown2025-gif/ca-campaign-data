from datetime import date

import pytest

from influence import stage_credits as sc
from influence.normalize import org_key

HEAD = ("Fiscal Year", "Production Title", "Company Name", "Production Type", "Independent or Non-Independent", "CA Filming Days",
        "Qualified Expenditures", "Credit Allocation", "Credit Allocation Date")


def film_page(*rows):
    cells = lambda r, t: "<tr>" + "".join(f"<{t} class='x'>{c}</{t}>" for c in r) + "</tr>"
    return "<table id='a' class='ninja_footable'>" + cells(HEAD, "th") + "".join(cells(r, "td") for r in rows) + "</table>"


def test_film_rows_counted_once_and_titles_cleaned():
    a = ("2025-2026", "Example Show 2+", "Sample &amp; Co Productions, LLC", "Recurring TV Series", "Independent", "9", "$9,000", "$1,205,000", "9/21/2025")
    b = ("2025-2026", "Example Show 2+", "Sample &amp; Co Productions, LLC", "Recurring TV Series", "Independent", "9", "$9,000", "$700,000", "3/2/2026")
    ties = sc.film_ties(sc.film_table(film_page(a, a, b)))
    assert [t[13] for t in ties] == [1205000.0, 700000.0]       # the same row twice is one credit; a second allocation is not
    assert ties[0][6] == "Sample & Co Productions, LLC" and ties[0][14] == date(2025, 9, 21)
    assert ties[0][16].startswith("Example Show 2 (2025-2026)") and len(ties[0]) == len(sc.COLS)


def test_film_table_refuses_changed_columns():
    with pytest.raises(ValueError):
        sc.film_table("<table class='ninja_footable'><tr><th>Title</th></tr></table>")


def test_studio_only_from_the_company_name():
    assert sc.studio("Warner Bros. Pictures a division of WB Studio Enterprises Inc.") == "Warner Bros."
    assert sc.studio("TCS US Productions 12, Inc.") is None
    assert sc.studio("Almost Home Productions, LLC") is None


def test_long_title_keeps_the_note_short():
    r = dict(zip(HEAD, ("2025-2026", "T" * 120 + "***", "Netflix Sunset, LLC", "Feature Film", "I", "9", "$1", "$2", "1/2/2026")))
    note = sc.film_ties([r])[0][16]
    assert len(note) < 90 and "soundstage" in note and note.endswith("name says Netflix")


def test_money():
    assert sc.money("$1,205,000 ") == 1205000.0
    assert sc.money(" ") is None
    with pytest.raises(ValueError):
        sc.money("$1,000 $2,000")


AGENDA = """E. Recommendations for California Competes Tax Credit Recapture
   Total Tax Credits Recommended to be Recaptured:               $350,000
    1. Sample Widgets, Inc. (2nd Award)
         Industry: Widgets
         Amount of Tax Credit Awarded:            $500,000
         Amount of Tax Credit to be Recaptured:   $300,000
Sample Widgets's Agreement expired at the end of its 2025 tax year. Any credit not earned must be recaptured.
\f   2. New Name LLC (Old Name, Inc.)
         Industry: Food
         Amount of Tax Credit Awarded:                          $100,000
         Previous Amount of Tax Credit Recaptured:              $20,000
         Additional Amount of Tax Credit to be Recaptured:      $50,000
GO-Biz has determined that New Name LLC is in material breach of the Agreement.
"""


def test_agenda_items_take_the_additional_amount_and_survive_page_breaks():
    items = sc.agenda_items(AGENDA)
    assert [i[1:] for i in items] == [(500000.0, 300000.0, "goals not met by the end"), (100000.0, 50000.0, "GO-Biz found a breach")]
    assert sc.norm("Old Name Inc*") in sc.names_of(items[1][0]) and sc.norm("Sample Widgets, Inc.") in sc.names_of(items[0][0])


def award(name, back="", place="Fresno"):
    return {"name": name, "downloadlink": '<a href="//business.ca.gov/x.pdf">Open PDF</a>', "primarylocations": place,
            "amountoftaxcredit": "$500,000 ", "dateagreementapprovedyyyymmdd": "2020/04/23", "amountrecaptured": back}


def test_credit_and_take_back_are_separate_types():
    acts = {(sc.norm("Sample Widgets, Inc."), 500000.0): [(date(2026, 4, 30), 300000.0, "goals not met by the end", "f")]}
    credit, back = sc.compete_ties([award("Sample Widgets, Inc.*", "$300,000 ")], acts, {date(2026, 4, 30): "https://business.ca.gov/a.pdf"})
    assert credit[6] == "Sample Widgets, Inc." and credit[9] == "Fresno" and credit[12:15] == ("credited", 500000.0, date(2020, 4, 23))
    assert back[12:16] == ("taken_back", 300000.0, date(2026, 4, 30), "Credit taken back") and back[18].endswith("/a.pdf")
    _, back = sc.compete_ties([award("Sample Widgets, Inc.", "$300,000 ")], {}, {})
    assert back[14] is None and "reason not found" in back[16]


def test_people_without_a_business_name_are_left_out():
    assert sc.compete_ties([award("Jane Q. Sample"), award("Jane Sample, D.C.")], {}, {}) == []
    assert sc.company_name("Jane Q. Sample dba Sample Accounting") == "Sample Accounting"
    assert sc.company_name("Sample Autos LLC, dba Midtown") == "Sample Autos LLC"
    assert not any(sc.person_only(n) for n in ("General Atomics", "Sample Incorporated", "Clark Pacific", "Patagonia Works"))


def test_one_city():
    assert sc.one_city("San Diego") == "San Diego"
    assert [sc.one_city(p) for p in ("Orange County", "Napa, Fresno", "Hawthorne and Unknown", "Statewide", "")] == [None] * 5


def test_agenda_links_stop_at_the_next_committee():
    page = ('<a href="//business.ca.gov/a.pdf">June 18, 2026 Committee Meeting Agenda</a><a href="/m.pdf">June 18, 2026 Committee Meeting Minutes</a>'
            '<a href="/other.pdf">A report</a><a href="/b.pdf">May 11, 2026 Committee Meeting Agenda</a>')
    assert sc.agenda_links(page) == [(date(2026, 6, 18), "//business.ca.gov/a.pdf")]


def school(no, district, county, share, prelim="", applicant="", school="A School", day="2020-01-22"):
    return {"Application_Number": no, "District": district, "County": county, "School_Name": school, "Applicant": applicant, "Last_SAB_Date": day,
            "State_Share_of_Funding": share, "Site_Acquisition": "10", "Financial_Hardship": "", "Preliminary_Grant_Application": prelim}


def test_schools_grouped_by_district_and_year():
    ties = sc.school_ties([school("50/62166-00-001", "Fresno Unified", "Fresno", "100", prelim="999"), school("50/62166-00-002", "Fresno Unified", "Fresno", "50", day="2020-06-01"),
                           school("54/62166-00-003", "Fresno Unified", "Fresno", "7", applicant="Charter", school="Sample Charter")])
    assert [(t[6], t[7], t[13], t[19]) for t in ties] == [("Fresno Unified School District", "agency", 170.0, 2), ("Sample Charter", "org", 17.0, 1)]
    assert ties[0][11] == "cds:1062166" and ties[0][14] == date(2020, 6, 1)


def test_two_districts_of_one_name_stay_apart():
    ties = sc.school_ties([school("50/76778-00-001", "Washington Unified", "Fresno", "1"), school("50/72694-00-001", "Washington Unified", "Yolo", "1")])
    assert len({org_key(t[6]) for t in ties}) == 2
    with pytest.raises(ValueError):
        sc.school_ties([school("50/1", "A", "Yolo", "1")] * 2)
