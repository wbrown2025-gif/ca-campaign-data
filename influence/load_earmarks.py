"""State budget earmarks: the "legislative priorities" sections of the Budget Acts (stage with
influence.stage_earmarks).

Each earmark becomes an 'earmarked' edge from the state entity the Budget Act names to allocate it ("To be
allocated by the Department of Parks and Recreation") to the recipient it names: amount = the earmark,
date = the day the bill that set it in its final wording was chaptered, category = "Budget earmark",
note = the purpose and where the earmark is ("Fresno Pickleball Complex (Budget Act of 2023, Sec. 19.563(b)(12))"),
filing_id = "budget:<leginfo bill_id>" (budget:202320240AB102; the bill's page on leginfo is
billNavClient.xhtml?bill_id=<bill_id>).

Departments join the Open FI$Cal agency nodes ("ca:<business unit>", loaded by load_fiscal) by name, with the
helpers of load_grants, and the departments FI$Cal does not cover join the nodes load_grants made for them
("ca:grants:Department of Transportation"). The rest (University of California, California State University,
Employment Training Panel) get a node "ca:budget:<name>". Some items name no state entity at all (most of
Sec. 19.56(b)-(l) of the Budget Act of 2022: the Department of Finance picks one); they come from one node,
"ca:budget:unassigned".

Recipients go through Graph.org, so they join the cities, counties, districts and nonprofits already in the
graph by name. A city's police or fire department joins the city when the city is in the graph. An item that
names no recipient, only a project in one city or county, is linked to that city or county and its note says
so. Items whose recipient is another state entity, that split one amount among several named recipients, or
that name neither a recipient nor a single place are left out and counted.

    python -m influence.load_earmarks earmarks.duckdb --check graph.db   # match rates against an existing graph
"""
import re
import sys
from collections import Counter, defaultdict
from types import SimpleNamespace

import duckdb

from .load_grants import dept_words, fiscal_units, match_unit
from .normalize import org_key

S = "earmarks"
TYPE = "earmarked"
CATEGORY = "Budget earmark"
UNASSIGNED = ("ca:budget:unassigned", "State budget earmark, no department named")

# Budget Act department name -> FI$Cal business unit where match_unit misses it (checked Dec 2026)
EXTRA = {
    "Business, Consumer Services, and Housing Agency": "0515",       # Bus Consmer Svcs & Hsng Secty
    "California Children and Families Commission": "4250",           # First 5 California
    "California Community Colleges": "6870",                         # Community Colleges-Bd of Gov
    "Board of Governors of the California Community Colleges": "6870",
    "Chancellor of the California Community Colleges": "6870",
    "Commission on Asian and Pacific Islander American Affairs": "8825",
    "Government Operations Agency": "0511",                          # Sec Gov't Operations Agency
    "Labor and Workforce Development Agency": "0559",                # Sec LaborWorkforce Develop
    "Health and Human Services Agency": "0530",                      # Sec Health & Human Services
    "Judicial Council": "0250",                                      # Judicial Branch
    "State Council on Developmental Disabilities": "4100",           # Developmental Disabilities
    "California African American Museum": "3105",
}
# cities misspelled in the Budget Acts, and a "city" that is a community services district
TYPOS = {
    "City of Farmerville": "City of Farmersville",           # Budget Act of 2021 Sec. 19.56
    "City of Kingburg": "City of Kingsburg",
    "City of Gonzalez": "City of Gonzales",
    "City of Rancho Murieta": "Rancho Murieta Community Services District",   # "... for Rancho Murieta CSD"
}
GOVERNMENT = re.compile(r"(?:City|County|Town) of |City and County of ")
# words that make a recipient a nonprofit or company even when its name reads like a state body's
NOT_STATE = re.compile(r"\b(?:Foundation|Inc|Association|Friends|Corporation|Society|Club|Alliance|Coalition|LLC)\b", re.I)
SUB = re.compile(r"([a-z]+)(.*)")


def citation(year, section, item):
    """'Budget Act of 2023, Sec. 19.563(b)(12)' for item 'b(12)'."""
    m = SUB.fullmatch(item or "")
    return f"Budget Act of {year}, Sec. {section}" + (f"({m.group(1)}){m.group(2)}" if m else "")


def note_of(purpose, heading, year, section, item, place=None):
    cite = f" ({citation(year, section, item)})"
    text = (purpose or (f"Earmark: {heading.strip().capitalize()}" if heading else "Earmark")).strip()
    if place:
        text = f"Project in {place}, no recipient named: {text}"
    room = 300 - len(cite)
    if len(text) > room:
        text = text[:room - 3].rstrip(" ,;:") + "..."
    return text + cite


def target(kind, recipient, place, has_org, state_unit):
    """(name to link, why not) for one staged earmark. has_org(name): whether that name is in the graph already;
    state_unit(name): a FI$Cal unit when the name is a state department's."""
    if kind == "organization":
        name = recipient
    elif kind == "place":
        name = place
    else:
        return None, {"state": "recipient is a state entity", "several": "several recipients share the amount",
                      "none": "no recipient and no single city or county named"}.get(kind, kind or "no recipient")
    if not name:
        return None, "no recipient"
    name = TYPOS.get(name, name)
    m = re.fullmatch(r"(?:the )?(.+?) (?:Volunteer )?(?:Police|Fire) Department", name)
    if m and not has_org(name) and not GOVERNMENT.match(m.group(1)) and has_org(f"City of {m.group(1)}"):
        name = f"City of {m.group(1)}"          # "San Marcos Fire Department" -> City of San Marcos
    if kind == "organization" and not NOT_STATE.search(name) and state_unit(name):
        return None, "recipient is a state entity"
    if len(org_key(name).split()) == 1 and len(name.split()) > 1:
        return None, "name too generic once normalized"     # "Public Corporation" -> PUBLIC
    return name, None


def load_earmarks(g, path, log=print):
    con = duckdb.connect(path, read_only=True)
    # fiscal_units reads g.rows; a graph loaded by influence.harness has gaps (None) where ids were dropped
    units = fiscal_units(SimpleNamespace(rows=[r for r in g.rows if r], remap=g.remap))
    unit_names = {bu: nm for bu, (_, nm) in units.items()}
    extra = {" ".join(sorted(dept_words(k))): bu for k, bu in EXTRA.items()}
    grants_nodes = {" ".join(sorted(dept_words(r[2]))): r[0] for r in g.rows
                    if r and r[1] == "agency" and (r[3] or "").startswith("ca:grants:") and r[0] not in g.remap}
    dept_node, how = {}, {}

    def unit_of(name):
        bu = extra.get(" ".join(sorted(dept_words(name)))) or match_unit(name, unit_names)
        return bu if bu in units else None

    def dept(name):
        if name in dept_node:
            return dept_node[name]
        if not name:
            eid = g.entity("agency", UNASSIGNED[0], UNASSIGNED[1], None, "CA",
                           detail="Budget Act earmarks whose text names no state entity to allocate them", source=S)
            dept_node[name], how[name] = eid, "no department named"
            return eid
        clean = re.sub(r"^the ", "", name.replace("’", "'")).strip()
        for cand in [clean] + [p.strip() for p in clean.split(",")[:2] if "," in clean]:
            bu = unit_of(cand)
            if bu:
                dept_node[name], how[name] = units[bu][0], f"FI$Cal {bu} {unit_names[bu]}"
                return dept_node[name]
            eid = grants_nodes.get(" ".join(sorted(dept_words(cand))))
            if eid:
                dept_node[name], how[name] = eid, f"grants node {g.rows[eid - 1][3]}"
                return eid
        dept_node[name] = g.entity("agency", f"ca:budget:{clean}", clean, None, "CA",
                                   detail="California state entity (budget earmarks)", source=S)
        how[name] = None
        return dept_node[name]

    first_new = len(g.rows) + 1    # entities made from here on are new to the graph

    def has_org(name):
        k = org_key(name)
        return bool(k) and (k in g.org_alias or ("org", k) in g.ids)

    rows = con.execute(
        """SELECT budget_year, section, item, department, recipient, recipient_kind, place, purpose, heading, amount,
                  bill_id, CAST(chaptered AS VARCHAR)
           FROM earmarks ORDER BY budget_year, section, item""").fetchall()
    per_year = defaultdict(Counter)
    left_out = Counter()
    seen = {}                      # name -> (entity, already in the graph)
    for (year, sec, item, dname, rec, kind, place, purpose, heading, amt, bill, chaptered) in rows:
        y = per_year[year]
        y["items"] += 1
        y["dollars"] += amt or 0
        name, why = target(kind, rec, place, has_org, unit_of)
        if not name:
            left_out[why] += 1
            y["left out"] += 1
            continue
        if name not in seen:
            k = org_key(name)
            if GOVERNMENT.match(name) and ("org", k) in g.ids:
                # a city or county joins its own org node, not a committee that happens to share its name
                e = g.entity("org", k, name, source=S)
            else:
                e = g.org(name, None, None, S)
            seen[name] = (e, bool(e) and e < first_new)
        r, known = seen[name]
        if not r:
            left_out["recipient name normalizes to nothing"] += 1
            y["left out"] += 1
            continue
        g.edge(dept(dname), r, TYPE, amt, chaptered, CATEGORY,
               note_of(purpose, heading, year, sec, item, place if kind == "place" else None), S, f"budget:{bill}")
        y["edges"] += 1
        y["edge dollars"] += amt or 0
        y["known"] += known
        y["place"] += kind == "place"
        y["no department"] += not dname
    tot = Counter()
    for year in sorted(per_year):
        y = per_year[year]
        tot.update(y)
        log(f"  Budget Act of {year}: {y['items']:,} earmarks (${y['dollars'] / 1e6:,.1f}M); {y['edges']:,} edges "
            f"(${y['edge dollars'] / 1e6:,.1f}M), {y['known']:,} to recipients already in the graph, {y['place']:,} to "
            f"the city or county of a project, {y['no department']:,} with no department named; "
            f"{y['left out']:,} left out")
    names_known = sum(1 for _, k in seen.values() if k)
    log(f"  earmarks: {tot['edges']:,} edges, ${tot['edge dollars']:,.0f}; recipients: {len(seen):,} names, "
        f"{names_known:,} already in the graph ({names_known / max(len(seen), 1):.0%}); edges to known recipients "
        f"{tot['known'] / max(tot['edges'], 1):.0%}")
    log(f"  left out: {', '.join(f'{k} {v:,}' for k, v in left_out.most_common()) or 'none'}")
    log(f"  departments: {len(how)}, {sum(1 for h in how.values() if h)} joined to existing nodes; "
        f"own nodes for: {', '.join(sorted(d for d, h in how.items() if not h)) or 'none'}")
    con.close()
    return how


def match_report(earmarks_path, graph_path, log=print):
    """Match rates of earmark recipients and departments against an existing graph.db, without building."""
    import sqlite3
    gdb = sqlite3.connect(f"file:{graph_path}?mode=ro", uri=True)
    orgs = {r[0] for r in gdb.execute("SELECT norm FROM entities WHERE kind = 'org'")}
    alias = {}
    for kind, nm in gdb.execute("SELECT kind, name FROM entities WHERE kind IN ('committee', 'firm')"):
        alias.setdefault(org_key(nm), kind)
    units = {n[3:]: nm for n, nm in gdb.execute("SELECT norm, name FROM entities WHERE kind = 'agency' AND norm LIKE 'ca:%'")
             if re.fullmatch(r"ca:\d{4}", n)}
    grants_nodes = {" ".join(sorted(dept_words(nm))): n for n, nm in gdb.execute(
        "SELECT norm, name FROM entities WHERE kind = 'agency' AND norm LIKE 'ca:grants:%'")}
    gdb.close()
    extra = {" ".join(sorted(dept_words(k))): bu for k, bu in EXTRA.items()}

    def unit_of(name):
        bu = extra.get(" ".join(sorted(dept_words(name)))) or match_unit(name, units)
        return bu if bu in units else None

    def where(name):
        k = org_key(name)
        return alias.get(k) or ("org" if k in orgs else None)

    con = duckdb.connect(earmarks_path, read_only=True)
    rows = con.execute("""SELECT budget_year, department, recipient, recipient_kind, place, amount FROM earmarks
                          ORDER BY 1""").fetchall()
    stat = defaultdict(Counter)
    names = {}
    for year, dname, rec, kind, place, amt in rows:
        s = stat[year]
        s["items"] += 1
        s["dollars"] += amt or 0
        name, why = target(kind, rec, place, lambda n: bool(where(n)), unit_of)
        if not name:
            s[f"left out: {why}"] += 1
            continue
        w = where(name)
        names[name] = w
        s["linked"] += 1
        s["linked dollars"] += amt or 0
        if w:
            s["known"] += 1
            s["known dollars"] += amt or 0
            s[f"as {w}"] += 1
    tot = Counter()
    for year, s in sorted(stat.items()):
        tot.update(s)
    for label, s in [(str(y), stat[y]) for y in sorted(stat)] + [("all", tot)]:
        log(f"{label:<5} {s['items']:>5,} earmarks, {s['linked']:>5,} linkable; recipients in the graph: "
            f"{s['known']:>5,} ({s['known'] / max(s['linked'], 1):.0%}), dollars {s['known dollars'] / max(s['linked dollars'], 1):.0%}  "
            + ", ".join(f"{k} {v:,}" for k, v in sorted(s.items()) if k.startswith(("as ", "left out"))))
    log(f"distinct recipient names: {len(names):,}, {sum(1 for w in names.values() if w):,} in the graph")
    depts = con.execute("""SELECT department, count(*), sum(amount) FROM earmarks GROUP BY 1 ORDER BY 3 DESC""").fetchall()
    for d, c, a in depts:
        hit = None
        if not d:
            hit = f"own node {UNASSIGNED[0]}"
        else:
            clean = re.sub(r"^the ", "", d.replace("’", "'")).strip()
            for cand in [clean] + [p.strip() for p in clean.split(",")[:2] if "," in clean]:
                bu = unit_of(cand)
                if bu:
                    hit = f"FI$Cal {bu} {units[bu]}"
                    break
                gn = grants_nodes.get(" ".join(sorted(dept_words(cand))))
                if gn:
                    hit = gn
                    break
        log(f"  {hit or 'own node ca:budget:' + d:<55} <- {d} ({c:,} earmarks, ${(a or 0) / 1e6:,.1f}M)")
    con.close()


if __name__ == "__main__":
    a = sys.argv[1:]
    if "--check" in a:
        match_report(a[0], a[a.index("--check") + 1])
    else:
        raise SystemExit(__doc__)
