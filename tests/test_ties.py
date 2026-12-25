import duckdb
import pytest

from influence.build_graph import Graph
from influence.load_calaccess import Officials
from influence.ties import load_ties

quiet = lambda *x: None


def stage(path, lexp=(), rcpt=()):
    """A stage.duckdb with only the tables and columns load_ties reads."""
    con = duckdb.connect(path)
    con.execute("CREATE TABLE lcvr (filing_id VARCHAR, thru_date DATE)")
    con.execute("CREATE TABLE lexp (filing_id VARCHAR, filer_id VARCHAR, beneficiary VARCHAR, position VARCHAR, date DATE)")
    con.execute("CREATE TABLE canon (id VARCHAR, cid VARCHAR)")
    for t in ("rcpt", "late"):
        con.execute(f"CREATE TABLE {t} (filer_id VARCHAR, sched VARCHAR, entity_cd VARCHAR, last VARCHAR, first VARCHAR, "
                    "employer VARCHAR, amount DOUBLE, date DATE)")
    for r in lexp:
        con.execute("INSERT INTO lexp VALUES (?,?,?,?,?)", r)
    for r in rcpt:
        con.execute("INSERT INTO rcpt VALUES (?,'A','IND',?,?,?,?,?)", r)
    con.close()
    return path


@pytest.fixture
def g(tmp_path):
    g = Graph(str(tmp_path / "g.db"))
    g.officials = Officials()
    return g


def candidate(g, fid, first, last, votes=()):
    c = g.entity("candidate", fid, f"{first} {last}", source="t")
    g.officials.add(c, first, last)
    m = g.entity("committee", f"c{fid}", f"{last} for Senate", source="t")
    g.edge(c, m, "controls", source="t")
    bill = g.entity("bill", "b", "AB 1", source="t")
    for d in votes:
        g.edge(c, bill, "voted_yes", date=d, source="t")
    return c, m


def crowd(g, n=400):
    """Unrelated donors, so that name counts mean something."""
    for i in range(n):
        a = "".join(chr(65 + (i // 26 ** k) % 26) for k in range(3))
        g.person("Zz" + a, "Qq" + a, "FRESNO", "CA", "t")


def got(g, type_):
    return {(e[0], e[1]): e for e in g.edges if e[2] == type_}


def test_staff_need_a_title_a_house_and_a_year(g, tmp_path):
    boss, _ = candidate(g, "1", "Ana", "Quillfeather", ("2021-02-01", "2023-02-01"))
    staff = {n: g.officials.resolve(g, n) for n in ("Lee Aide", "Kim Late", "Pat Wrong", "Sam Agency", "Ana Quillfeather")}
    path = stage(str(tmp_path / "s.duckdb"), lexp=[
        ("1", "F1", "Ana Quillfeather", "Senator", "2022-01-05"),
        ("2", "F1", "Lee Aide", "Legislative Director, Senator Quillfeather", "2022-01-05"),
        ("3", "F2", "Lee Aide", "Office of Sen. Ana Quillfeather", "2023-03-05"),
        ("4", "F1", "Kim Late", "Aide, Senator Quillfeather", "2009-01-05"),                  # years before
        ("5", "F1", "Pat Wrong", "Field Representative, Assembly Member Quillfeather", "2022-01-05"),   # the other house
        ("6", "F1", "Sam Agency", "Director, Quillfeather Institute", "2022-01-05")])         # no title before the name
    load_ties(g, path, quiet)
    s = got(g, "staff_of")
    assert set(s) == {(staff["Lee Aide"], boss)}
    e = s[(staff["Lee Aide"], boss)]
    assert e[9] == 2 and "2022 to 2023" in e[6] and e[4] == "2023-03-05"


def test_candidate_and_own_donor_record(g, tmp_path):
    crowd(g)
    c, m = candidate(g, "1", "Zoe", "Quillfeather")
    other, _ = candidate(g, "2", "Ivan", "Marlowe")
    me = g.person("Quillfeather", "Zoe", "EUREKA", "CA", "t")
    him = g.person("Marlowe", "Ivan", "EUREKA", "CA", "t")
    g.edge(me, m, "gave", 5000, "2022-01-01", source="t")
    g.edge(him, m, "gave", 5000, "2022-01-01", source="t")         # gave to somebody else's committee
    load_ties(g, stage(str(tmp_path / "s.duckdb")), quiet)
    assert set(got(g, "same_person")) == {(c, me)}


def test_common_name_small_gift_is_not_the_candidate(g, tmp_path):
    crowd(g, 100)
    c, m = candidate(g, "1", "Jose", "Garcia")
    for i in range(60):                      # 60 Joses and 60 Garcias besides the donor
        g.person("Yy" + chr(65 + i % 26) + chr(65 + i // 26), "Jose", "FRESNO", "CA", "t")
        g.person("Garcia", "Xx" + chr(65 + i % 26) + chr(65 + i // 26), "FRESNO", "CA", "t")
    a = g.person("Garcia", "Jose", "EUREKA", "CA", "t")
    g.edge(a, m, "gave", 100, "2022-01-01", source="t")
    load_ties(g, stage(str(tmp_path / "s.duckdb")), quiet)
    assert not got(g, "same_person")


def test_rare_name_needs_a_nearby_city_and_no_conflict(g, tmp_path):
    crowd(g)
    acme = g.org("Acme Widget Makers", None, None, "t")
    for last, first in (("Brindlecomb", "Ada"), ("Fennimore", "Bo"), ("Tattersall", "Cy")):    # they teach that the two are near
        for city in ("OAKDALE", "PINEVILLE"):
            g.edge(acme, g.person(last, first, city, "CA", "t"), "employs", source="t")
    board, m = g.org("Friends of the Marsh", None, None, "t"), g.entity("committee", "9", "Some Committee", source="t")

    def pair(last, first, b_first, b_city):
        a, b = g.person(last, first, "OAKDALE", "CA", "irs990"), g.person(last, b_first, b_city, "CA", "t")
        g.edge(board, a, "employs", source="irs990")
        g.edge(b, m, "gave", 500, "2022-01-01", source="t")
        return a, b
    near = pair("Quillfeather", "Zoe", "Zoe", "PINEVILLE")
    pair("Marlowe", "Ivan", "Ivan", "EUREKA")                    # too far
    pair("Umberleigh", "Dot A", "Dot B", "PINEVILLE")            # different middle initials
    load_ties(g, stage(str(tmp_path / "s.duckdb")), quiet)
    assert set(got(g, "same_person")) == {near}


def test_staffer_and_the_only_lobbyist_of_the_name(g, tmp_path):
    crowd(g)
    o = g.officials.resolve(g, "Zoe Quillfeather")
    p = g.person("Quillfeather", "Zoe", "SACRAMENTO", "CA", "t")
    g.set_detail(p, "registered lobbyist")
    path = stage(str(tmp_path / "s.duckdb"), lexp=[("1", "F1", "Zoe Quillfeather", "Consultant, Senate Budget Committee", "2019-01-05")])
    load_ties(g, path, quiet)
    e = got(g, "same_person")[(o, p)]
    assert e[5] == "staff and lobbyist" and "(2019)" in e[6]


def test_employees_giving_carries_no_amount_and_skips_public_bodies(g, tmp_path):
    _, m = candidate(g, "1", "Zoe", "Quillfeather")
    pac = g.entity("committee", "c5", "Widget Workers PAC", source="t")           # not a candidate's committee
    acme = g.org("Acme Widget Makers Inc", None, None, "t")
    for n in ("County of Fresno", "Self Employed", "Tiny Shop", "One Big Donor Co", "Partners in Law"):
        g.org(n, None, None, "t")
    gifts = []
    for who in ("Ada", "Bo", "Cy"):
        for emp in ("Acme Widget Makers, Inc.", "County of Fresno", "Self Employed"):
            gifts.append(("c1", "Donor", who, emp, 2000, "2022-01-01"))
        gifts.append(("c5", "Donor", who, "Acme Widget Makers", 2000, "2022-01-01"))
        gifts.append(("c1", "Donor", who, "Tiny Shop", 499, "2022-01-01"))
        gifts.append(("c1", "Donor", who, "One Big Donor Co", 3_000_000 if who == "Ada" else 500, "2022-01-01"))
    for first, last in (("Zoe", "Quillfeather"), ("Ada", "Donor"), ("Bo", "Donor")):       # one of the three is the candidate
        gifts.append(("c1", last, first, "Partners in Law", 4000, "2022-01-01"))
    load_ties(g, stage(str(tmp_path / "s.duckdb"), rcpt=gifts), quiet)
    s = got(g, "staff_gave")
    assert set(s) == {(acme, m)} and pac
    e = s[(acme, m)]
    assert e[3] is None and e[9] == 3 and "$6,000" in e[6]
