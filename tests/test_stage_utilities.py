"""Literal lines from the GO 77-M reports; no network, no files."""
from influence import stage_utilities as u


def test_split_row_keeps_a_year_in_the_name():
    name, nums = u.split_row("   ZAHRA FOR CITY COUNCIL 2022            2,500        2,500")
    assert name == "ZAHRA FOR CITY COUNCIL 2022" and [x[0] for x in nums] == [2500, 2500]


def test_money():
    assert [u.money(x) for x in ("(1,234)", "-1,234.50", "$2,000", "-", "426*")] == [-1234, -1234.5, 2000, 0, 426]


def test_links_from_2019_on():
    page = ('<a href="/-/media/a/sce-annual-go-77-m-2024.pdf?rev=1&amp;hash=2">x</a> <a href="/-/media/a/2017-pge-annual-go-77m.pdf">y</a>'
            '<a href="https://other.example/sdge-go77m-2021-public.pdf">z</a>')
    assert u.report_links(page) == [("sce", 2024, "sce-annual-go-77-m-2024.pdf", u.HOST + "/-/media/a/sce-annual-go-77-m-2024.pdf?rev=1&hash=2")]


def test_pge_clearing_account_and_amounts_that_end_in_999_99():
    s = u.Sheet("pge", 2019)
    u.read_pge(["""
                DUES
AMERICAN COUNCIL FOR AN ENERGY EFFICIENT ECONOMY   908.0      11,000.00       5,999.99         -        16,999.99
                                                   999.9**     1,000.00            -           -         1,000.00     17,999.99
TOTAL DUES                                                    12,000.00       5,999.99         -        17,999.99
"""], s)
    assert round(s.total("dues"), 2) == s.printed["dues"] == 17999.99 and not s.odd


SDGE = """
                 SAN DIEGO GAS & ELECTRIC COMPANY
        PAYMENTS TO OUTSIDE ATTORNEYS AND LEGAL FIRMS
LEGAL FIRM NAME                              NUMBER       ELECTRIC          GAS         TOTAL
HECHT SOLBERG ROBINSON GOLDBERG &            426*             100            50           150
BAGLEY LLP
                                             923            1,000           500         1,500
HECHT SOLBERG ROBINSON GOLDBERG & BAGLEY LLP Total          1,100           550         1,650
GRAND TOTAL                                                 1,100           550         1,650
                                                                                                   53
"""


def test_sdge_wrapped_name_subtotal_and_page_number():
    s = u.Sheet("sdge", 2022)
    u.read_sempra([""] * 54 + [SDGE], s)
    (key, row), = s.rows.items()
    assert key[1] == "HECHT SOLBERG ROBINSON GOLDBERG & BAGLEY LLP" and row["amount"] == 1650 and row["accounts"] == ["426", "923"]
    assert s.printed["legal services"] == 1650 and not s.odd


def test_a_page_printed_twice_counts_once():
    s = u.Sheet("sdge", 2021)
    page = SDGE.replace("\nGRAND", "\n* " + "a long footnote " * 40 + "\nGRAND")
    u.read_sempra([""] * 53 + [page, page], s)
    assert s.total("legal services") == 1650 and "again" in s.odd[0]


def test_sce_blacked_out_payee_is_counted_and_never_named():
    s = u.Sheet("sce", 2020)
    u.read_sce(["""
                          SOUTHERN CALIFORNIA EDISON COMPANY
               Dues, Donations, Subscriptions and Contributions
               Required by the CPUC General Order No. 77-M
Organization/Payee                      426.1      426.4      Account       Total      Grand Total
ADAM GRAY FOR ASSEMBLY 2020                        2,000                                2,000
                                        5,000                                           5,000
AMERICAN NURSES ASSOCIATION                                       923       1,094       1,094
Grand Total                             5,000      2,000                    1,094       8,094
"""], s)
    k = "dues, donations, subscriptions and contributions"
    assert s.hidden[k] == [1, 5000] and s.total(k) == s.printed[k] == 8094
    assert {(x[1], x[3]) for x in s.rows} == {("ADAM GRAY FOR ASSEMBLY 2020", "civic and political"),
                                              ("AMERICAN NURSES ASSOCIATION", "dues and subscriptions")}


def test_socalgas_2025_picture_pages_add_up():
    rows = [r.split("|") for r in u.SOCALGAS_2025.split("\n")]
    assert len(rows) == 110 and sum(int(a) for _, a in rows) == 1557621 - 720335


def test_dark_box():
    page = bytes([255] * 50 + [0] * 50)                  # 10 x 10 dots, the lower half black
    assert u.dark(page, 0, 10, 10, 1, 5, 8, 9) and not u.dark(page, 0, 10, 10, 1, 0, 8, 4)


def test_people_and_agencies():
    assert u.as_person("ROBERT J. SAMUELS") == ("SAMUELS", "ROBERT J.")
    assert u.as_person("THOMAS R. DEL MONTE") == ("DEL MONTE", "THOMAS R.")
    assert u.as_person("PATRICK J. O'HARA (RET.)") == ("O'HARA", "PATRICK J.")
    assert u.as_person("MARTIN & WALL LLP") is None
    assert u.as_agency("CITY OF BREA") == "City of Brea" and u.as_agency("CITY OF KNOWLEDGE SCHOOL") is None


def test_rows():
    s = u.Sheet("sdge", 2022)
    s.add("dues and subscriptions", "EXAMPLE ASSOCIATION", 10.0, ["930"], 7)
    s.add("dues and subscriptions", "NOTHING OWED", 0.0, ["930"], 7)
    row, boss = u.ties(s, [("Doe", "Jo", "President", "2022 total compensation $1", 9)], "https://www.cpuc.ca.gov/x.pdf")
    assert row[0] == "San Diego Gas & Electric Company" and row[6] == "EXAMPLE ASSOCIATION" and row[12:14] == ("paid", 10.0)
    assert row[15] == "Utility: dues and subscriptions" and len(row) == 20
    assert boss[12:14] == ("officer", None) and boss[15] == "President"
