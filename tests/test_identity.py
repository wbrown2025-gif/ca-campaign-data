from influence.build_graph import Graph
from influence.identity import FAMILY_PATS, city_fixer, join_all, strong_key
from influence.load_public import issuer_name, seat_body


def test_strong_key_joins_spellings():
    a = strong_key("SEIU United Healthcare Workers West")
    assert a == strong_key("Service Employees International Union - United Health Care Workers West")
    assert strong_key("Chevron Corporation and its Subsidiaries/Affiliates") == strong_key("Chevron")
    assert strong_key("IBEW Local Union No. 11") == strong_key("International Brotherhood of Electrical Workers Local 11")


def test_strong_key_keeps_apart():
    assert strong_key("Chevron PAC") != strong_key("Chevron")
    assert strong_key("SEIU Local 1000") != strong_key("SEIU Local 1021")
    assert strong_key("Planned Parenthood Affiliates of California") != strong_key("Planned Parenthood")


def test_families_do_not_catch_namesakes():
    assert not FAMILY_PATS["Apple"].search(strong_key("Apple Valley Unified School District"))
    assert not FAMILY_PATS["UnitedHealth"].search(strong_key("United Healthcare Workers West"))
    assert not FAMILY_PATS["Intuit"].search(strong_key("Intuit Dome"))


def test_city_spellings():
    fix = city_fixer({"SACRAMENTO": 5000, "SACRAMETNO": 2, "SAN MARINO": 400, "SAN MARCOS": 400})
    assert fix("SACRAMETNO") == "SACRAMENTO" and fix("SAN MARINO") == "SAN MARINO"
    assert fix("S SAN FRANCISCO") == "SOUTH SAN FRANCISCO"


def test_people_join_on_employer_not_on_name_alone(tmp_path):
    g = Graph(str(tmp_path / "g.db"))
    acme = g.org("Acme Widget Makers", None, None, "t")
    a, b, c = (g.person("Quillfeather", f, city, "CA", "t") for f, city in (("Zoe A", "FRESNO"), ("Zoe", "CLOVIS"), ("Zoe", "EUREKA")))
    d, e = (g.person("Marlowe", f, city, "CA", "t") for f, city in (("Ivan B", "FRESNO"), ("Ivan C", "CLOVIS")))
    for p in (a, b, d, e):
        g.edge(acme, p, "employs", source="t")
    join_all(g, log=lambda *x: None)
    live = lambda x: g.remap.get(x, x)
    assert live(a) == live(b) != live(c)            # same employer joins; the same name alone does not
    assert live(d) != live(e)                       # different middle initials


def test_seats_and_issuers():
    assert seat_body("a Judge in the Yolo County Superior Court") == "Yolo County Superior Court"
    assert seat_body("Deputy Director of Legislation at the California Department of Toxic Substances Control") == \
        "California Department of Toxic Substances Control"
    assert seat_body("California Volunteers Commission") == "California Volunteers Commission"
    assert issuer_name("Jurupa Community Services District CFD No 58", "x") == "Jurupa Community Services District"
    assert issuer_name("Roseville", "City Governments") == "City of Roseville"
