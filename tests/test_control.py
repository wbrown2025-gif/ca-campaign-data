"""Which committees are a candidate's own, and which lead lines are shown."""
from influence.load_calaccess import outside_group, own_by_name
from influence.load_local import own_committee
from influence.normalize import org_key
from influence.patterns import lead_text, screen


def test_san_francisco_outside_groups_are_not_controlled():
    assert own_committee("sf", "Candidate or Officeholder")
    assert not own_committee("sf", "Primarily Formed Candidate")
    assert not own_committee("sf", "General Purpose")
    assert own_committee("la", "G")          # Los Angeles names a candidate only on committees they control


def test_state_committees_go_by_the_type_they_filed():
    assert not own_by_name("HOCHMAN FOR ATTORNEY GENERAL 2022; FRIENDS OF NATHAN", "HOCHMAN", {"P": 8})
    assert not own_by_name("BROWNRIGG FOR SENATE 2020; CALIFORNIANS SUPPORTING", "BROWNRIGG", {"B": 4})
    assert own_by_name("DE JUTE FOR JUDGE 2026; DAVID A.", "DE JUTE", {"C": 4})
    assert own_by_name("CARUSO RIGHT TO CHOOSE CONSTITUTIONAL AMENDMENT COMMITTEE", "CARUSO", {"B": 3, "C": 1})
    assert not own_by_name("RUBIO FOR SENATE 2026; SUPPORTING SUSAN", "RUBIO", None)
    assert own_by_name("RUBIO FOR SENATE 2026; SUSAN", "RUBIO", None)


def test_filed_link_dropped_only_for_a_primarily_formed_spender():
    assert outside_group({"P": 2}, True)
    assert not outside_group({"P": 2}, False)
    assert not outside_group({"P": 1, "C": 1}, True)
    assert not outside_group(None, True)


def test_lead_lines():
    assert lead_text("CalChamber: gift worth $350") is None
    assert lead_text("Gave $5") == "Gave $5"
    x = {"top": [[1, 5, "A gave"], [2, 9, "Hollywood Chamber of Commerce gave"]],
         "p": {"1": {"n": 2, "a": 14, "rows": [["A gave", None, None, 5], ["Cal Asian Chamber gave", None, None, 9]]},
               "2": {"n": 1, "a": 9, "rows": [["CALCHAMBER gave", None, None, 9]]}}}
    assert screen(x) == 3
    assert x["top"] == [[1, 5, "A gave"]]
    assert x["p"] == {"1": {"n": 1, "a": 5, "rows": [["A gave", None, None, 5]]}}


def test_company_names_written_backwards():
    assert org_key("Inc. Lyft") == org_key("Lyft, Inc.")
    assert org_key("LLC Factoring BSEC Holdings") == "FACTORING BSEC HOLDINGS"
    assert org_key("INC GROUP") == "INC GROUP"
