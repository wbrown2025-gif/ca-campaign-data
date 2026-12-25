import duckdb

from influence.build_graph import Graph
from influence.load_next import link_owners, load_next

COLS = ("src, src_kind, src_first, src_city, src_state, src_id, dst, dst_kind, dst_first, dst_city, dst_state, dst_id, "
        "type, amount, date, category, note, filing, url, n").split(", ")


def stage(path, rows):
    with duckdb.connect(str(path)) as c:
        c.execute("CREATE TABLE ties (" + ", ".join(f"{x} " + {"amount": "DOUBLE", "date": "DATE", "n": "INTEGER"}.get(x, "VARCHAR") for x in COLS) + ")")
        for r in rows:
            r = {"src_kind": "org", "dst_kind": "org", "n": 1, **r}
            c.execute(f"INSERT INTO ties VALUES ({', '.join('?' * len(COLS))})", [r.get(x) for x in COLS])


def edges(g):
    g.flush()
    return g.db.execute("SELECT src, dst, type, amount, category, note FROM edges").fetchall()


def test_health_owner_is_kept_apart_and_linked_only_when_rare(tmp_path):
    g = Graph(str(tmp_path / "g.db"))
    for i in range(900):
        g.person(f"Common{i}", "Pat", "FRESNO", "CA", "t")
    donor = g.person("Quillfeather", "Zoe", "FRESNO", "CA", "t")
    g.edge(donor, g.org("Friends of Nobody", None, None, "t"), "gave", 500, "2024-01-01", source="t")
    own = dict(dst="Elm Care LLC", type="owns", category="Direct owner, 5% or more", note="Nursing home ELM GARDENS; 60% as filed", filing="O1")
    stage(tmp_path / "health.duckdb", [
        dict(src="Quillfeather", src_kind="person", src_first="Zoe", src_id="pac:1", **own),
        dict(src="Quillfeather", src_kind="person", src_first="Zoe", src_id="pac:2", **{**own, "dst": "Oak Care LLC"}),
        dict(src="Doe", src_kind="person", src_first="Jan", src_id="pac:3", **{**own, "type": "officer", "category": "CEO"})])
    load_next(g, str(tmp_path), log=lambda *x: None)
    es = edges(g)
    owners = {a for a, _, t, *_ in es if t == "owns"}
    assert len(owners) == 2 and donor not in owners                              # two numbers, two people
    assert [n for _, b, t, _, _, n in es if t == "employs" and g.kind_of(b) == "person"][0].startswith("CEO")
    link_owners(g, log=lambda *x: None)
    assert {(a, b) for a, b, t, *_ in edges(g) if t == "same_person"} == {(o, donor) for o in owners}


def test_small_vendors_and_repeated_utility_lines(tmp_path):
    g = Graph(str(tmp_path / "g.db"))
    known = g.org("Bayview Community Services Foundation Inc", None, None, "t")
    pay = dict(src="Health", type="city_paid", category="San Mateo County", date="2024-07-01")
    stage(tmp_path / "counties.duckdb", [
        dict(dst="BAYVIEW COMMUNITY SERVICES FOU", amount=20_000, **pay),        # cut at 30 characters
        dict(dst="Tiny Vendor", amount=20_000, **pay), dict(dst="New Big Vendor", amount=60_000, **pay)])
    stage(tmp_path / "utilities.duckdb", [
        dict(src="Edison", dst="Law Firm", type="paid", amount=9, category="Utility: AB 1167 vendor", url="https://www.cpuc.ca.gov/x.pdf")])
    load_next(g, str(tmp_path), log=lambda *x: None)
    es = edges(g)
    paid = {b: a for _, b, t, a, *_ in es if t == "city_paid"}
    assert paid[known] == 20_000 and len(paid) == 2
    assert [(a, n) for *_, t, a, _, n in es if t == "utility_paid"] == [(None, "$9, may repeat other lines")]
