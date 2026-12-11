"""State grant and loan awards from the California Grants Portal (stage with influence.stage_grants).

Each award becomes an 'awarded' edge from the state department that reported it to the recipient:
amount = the total award, date = the project start (else the day the award was published), note = the
project title and grant program, category = the program's categories, filing_id = "grants:<portal id>".

Departments join the Open FI$Cal agency nodes ("ca:<business unit>", loaded by load_fiscal) by name.
FI$Cal shortens names to 30 characters ("Health Care Access and Informa", "Dept Alcoholic Beverage Cntrl"),
so names are compared after abbreviations are spelled out; departments renamed since, or listed under their
agency secretary, are in RENAMED. Departments that FI$Cal does not cover (Caltrans, Water Resources, Justice,
Corrections and a few councils) get their own node "ca:grants:<name>".

Recipients go through Graph.org, so they join the organizations, nonprofits, cities and same-name committees
already in the graph. Individuals (RecipientType "Individual", mostly health-worker scholarships and loan
repayments) become person nodes of their own: the portal gives no hometown, and a name alone would merge a
scholarship winner into a same-name lobbyist or donor elsewhere in the graph.

Not every award is cash: the Treasurer's authorities list conduit bond financings (CHFFA, CEFA, CPCFA) that
the borrower repays, and CAEATFA lists sales tax exclusions; the note names the program and says so. Cancelled awards are left out. Departments may report an award up to a year late, so the
latest fiscal years are incomplete.

    python -m influence.load_grants grants.duckdb --check graph.db   # match rates against an existing graph
"""
import re
import sys
from collections import Counter, defaultdict

import duckdb

from .normalize import LAST_YEAR, clean, org_key, person_key

S = "grants"

# Award department -> FI$Cal business unit, where the names differ by more than abbreviations (checked Dec 2026).
RENAMED = {
    "Department of Forestry and Fire Protection": "3540",            # FI$Cal: CAL FIRE
    "CA Energy Commission": "3360",                                  # Energy Resources Conservation (and Development Commission)
    "Board of State and Community Corrections": "5227",              # State & Community Corrections
    "Governor's Office of Land Use and Climate Innovation": "0650",  # Office of Planning & Research, renamed in 2024
    "CA Natural Resources Agency": "0540",                           # Sec Natural Resources
    "CA Environmental Protection Agency": "0555",                    # Sec Environment Protection
    "CA State Transportation Agency": "0521",                        # Sec Transportation Agency
    "CA Health and Human Services Agency": "0530",                   # Sec Health & Human Services
    "Workforce Development Board": "7120",                           # CA Workforce Investment Board
    "Behavioral Health Services Oversight and Accountability Commission": "4560",  # Mental Health Srvcs Oversight, renamed 2025
    "CA State Council on Development Disabilities": "4100",          # Developmental Disabilities
    "San Gabriel and Lower Los Angeles Rivers and Mountains Conservancy": "3825",   # San Gabriel & Lower LA Rivers
    "Baldwin Hills & Urban Watersheds Conservancy": "3835",          # Baldwin Hills Conservancy
}
WORDS = {"DEPT": "DEPARTMENT", "SVCS": "SERVICES", "SRVCS": "SERVICES", "HLTH": "HEALTH", "DEVELOPMNT": "DEVELOPMENT",
         "COMM": "COMMISSION", "CNTRL": "CONTROL", "CNTL": "CONTROL", "MTNS": "MOUNTAINS", "CONSER": "CONSERVANCY",
         "FIN": "FINANCING", "AUTH": "AUTHORITY", "BD": "BOARD", "TRNG": "TRAINING", "ENVL": "ENVIRONMENTAL",
         "ADMIN": "ADMINISTRATION", "OFC": "OFFICE", "HSNG": "HOUSING", "CONSMER": "CONSUMER", "FINAN": "FINANCIAL",
         "PROTEC": "PROTECTION", "INNOV": "INNOVATION", "PACF": "PACIFIC", "ISLNDR": "ISLANDER", "GOVT": "GOVERNMENT",
         "SVC": "SERVICE", "SRVS": "SERVICES"}
FILLER = {"CALIFORNIA", "CA", "STATE", "DEPARTMENT", "OF", "THE", "AND", "FOR", "ON", "OFFICE", "GOVERNOR"}
BONDS = re.compile(r"BOND FINANCING|COMMERCIAL PAPER|TAX-EXEMPT|EXEMPT FACILIT", re.I)   # conduit bonds
TAX_BREAK = re.compile(r"SALES TAX EXCLUSION", re.I)
SUFFIX = {"JR", "SR", "II", "III", "IV", "MD", "PHD", "RN", "NP", "DO", "LCSW", "LMFT", "PA", "DDS"}


def dept_words(name):
    """'Dept of Finan Protec and Innov' and 'Department of Financial Protection and Innovation' -> same words."""
    s = re.sub(r"\(.*?\)", " ", (name or "").upper().replace("’", "'"))
    s = s.replace("'S ", " ").replace("&", " AND ").replace("'", "")
    toks = [WORDS.get(t, t) for t in re.sub(r"[^A-Z0-9 ]+", " ", s).split()]
    return [t for t in toks if t not in FILLER]


def fiscal_units(g):
    """FI$Cal departments already in the graph: business unit -> (entity id, name)."""
    return {r[3][3:]: (r[0], r[2]) for r in g.rows
            if r[1] == "agency" and re.fullmatch(r"ca:\d{4}", r[3] or "") and r[0] not in g.remap}


def match_unit(dept, units):
    """Business unit for an award department, or None. units: business unit -> FI$Cal name."""
    want = " ".join(dept_words(dept))
    for k, bu in RENAMED.items():
        if " ".join(dept_words(k)) == want:
            return bu if bu in units else None
    exact, prefix = [], []
    for bu, nm in units.items():
        have = dept_words(nm)
        if sorted(have) == sorted(want.split()):
            exact.append(bu)
        elif len(nm) >= 26 and want.startswith(" ".join(have)):   # FI$Cal cut the name at 30 characters
            prefix.append(bu)
    hits = exact or prefix
    return hits[0] if len(hits) == 1 else None


def split_person(nm):
    toks = [t for t in re.sub(r"[,/]", " ", nm).replace(".", " ").split()]
    while len(toks) > 2 and clean(toks[-1]) in SUFFIX:
        toks = toks[:-1]
    if len(toks) < 2:
        return None, None
    return toks[0], toks[-1]


def note_of(project, program, ptype=None):
    project, program = (project or "").strip(), (program or "").strip()
    if program and project and clean(program) != clean(project) and clean(project) not in clean(program):
        out = f"{project}; program: {program}"
    else:
        out = program or project
    # The portal's grant/loan type is not reliable (loan repayment awards and pre-K grants are typed "Loan"),
    # so only the two kinds of award that move no state money are flagged.
    if BONDS.search(program or ""):
        out += " (conduit bond financing the borrower repays, not a state grant)"
    elif TAX_BREAK.search(program or ""):
        out += " (sales tax exclusion, not a cash grant)"
    return out[:300] or None


def award_date(start, published):
    """Project start when it is a real date in range, else the day the award was published."""
    for d in (start, published):
        s = str(d or "")[:10]
        if len(s) == 10 and "2000" <= s[:4] <= str(LAST_YEAR):
            return s
    return None


def load_grants(g, path, log=print):
    con = duckdb.connect(path, read_only=True)
    units = fiscal_units(g)
    unit_names = {bu: nm for bu, (_, nm) in units.items()}
    dept_node, how = {}, {}

    def dept(name):
        if name not in dept_node:
            bu = match_unit(name, unit_names)
            if bu:
                dept_node[name] = units[bu][0]
                how[name] = f"FI$Cal {bu} {unit_names[bu]}"
            else:
                dept_node[name] = g.entity("agency", f"ca:grants:{name}", name, None, "CA",
                                           detail="California state department (grant awards)", source=S)
                how[name] = None
        return dept_node[name]

    first_new = len(g.rows) + 1    # entities made from here on are new to the graph

    def recipient(nm, rtype):
        if rtype == "Individual":
            first, last = split_person(nm)
            if last:
                # own node: no hometown in the record, so never merged into a same-name person elsewhere
                return g.entity("person", person_key(last, first, "") + "grants", nm, None, None,
                                detail="individual recipient of a state grant or loan", source=S), False
        e = g.org(nm, None, None, S)
        return e, bool(e) and e < first_new

    n = total = skipped = 0
    seen = {}                      # recipient -> (entity, already in the graph before this loader)
    by_type = defaultdict(lambda: [0, 0, 0.0, 0.0])   # type -> [recipients, known, dollars, dollars known]
    for (aid, dname, project, rtype, nm, amt, start, pub, program, ptype, cats, status) in con.execute(
            """SELECT award_id, department, project, recipient_type, recipient, amount, CAST(start_date AS VARCHAR),
                      CAST(published AS VARCHAR), program, program_type, categories, status
               FROM awards ORDER BY award_id""").fetchall():
        if status != "publish" or not nm:
            skipped += 1
            continue
        key = (nm, rtype == "Individual")
        if key not in seen:
            seen[key] = recipient(nm, rtype)
            by_type[rtype][0] += 1
            by_type[rtype][1] += seen[key][1]
        r, known = seen[key]
        by_type[rtype][2] += amt or 0
        by_type[rtype][3] += (amt or 0) if known else 0
        if not r:
            skipped += 1
            continue
        g.edge(dept(dname), r, "awarded", amt, award_date(start, pub), (cats or None) and cats[:120],
               note_of(project, program, ptype), S, f"grants:{aid}")
        n += 1
        total += amt or 0
    matched = sorted(d for d, h in how.items() if h)
    log(f"  state awards: {n:,} awards, ${total:,.0f}; {skipped:,} cancelled or unnamed left out")
    log(f"  award departments: {len(how)}, {len(matched)} joined to FI$Cal departments; "
        f"own nodes for: {', '.join(sorted(d for d, h in how.items() if not h)) or 'none'}")
    for t, (c, k, a, ak) in sorted(by_type.items(), key=lambda kv: -kv[1][0]):
        log(f"    {t:<20} {c:>6,} recipients, {k:>6,} already in the graph ({k / max(c, 1):.0%}); "
            f"${ak / 1e6:,.0f}M of ${a / 1e6:,.0f}M")
    con.close()
    return how


def match_report(grants_path, graph_path, log=print):
    """Match rates of award recipients and departments against an existing graph.db, without building."""
    import sqlite3
    gdb = sqlite3.connect(f"file:{graph_path}?mode=ro", uri=True)
    orgs = {r[0] for r in gdb.execute("SELECT norm FROM entities WHERE kind = 'org'")}
    alias = {}
    for kind, nm in gdb.execute("SELECT kind, name FROM entities WHERE kind IN ('committee', 'firm')"):
        alias.setdefault(org_key(nm), kind)
    units = {n[3:]: nm for n, nm in gdb.execute("SELECT norm, name FROM entities WHERE kind = 'agency' AND norm LIKE 'ca:%'")
             if re.fullmatch(r"ca:\d{4}", n)}
    con = duckdb.connect(grants_path, read_only=True)
    rows = con.execute("""SELECT recipient_type, recipient, count(*), sum(amount) FROM awards
                          WHERE status = 'publish' GROUP BY 1, 2""").fetchall()
    stat = defaultdict(Counter)
    for rtype, nm, c, amt in rows:
        k = org_key(nm)
        where = "individual (own node)" if rtype == "Individual" else (
            alias.get(k) or ("org" if k in orgs else None))
        s = stat[rtype]
        s["names"] += 1
        s["awards"] += c
        s["dollars"] += amt or 0
        if where and rtype != "Individual":
            s["names_hit"] += 1
            s["awards_hit"] += c
            s["dollars_hit"] += amt or 0
            s[f"as {where}"] += 1
    tot = Counter()
    for rtype, s in sorted(stat.items(), key=lambda kv: -kv[1]["names"]):
        tot.update(s)
        log(f"{rtype:<20} {s['names']:>6,} names, {s['names_hit']:>6,} in the graph ({s['names_hit'] / s['names']:.0%}); "
            f"awards {s['awards_hit'] / s['awards']:.0%}; dollars {s['dollars_hit'] / max(s['dollars'], 1):.0%}  "
            + ", ".join(f"{k} {v:,}" for k, v in s.items() if k.startswith("as ")))
    log(f"{'all':<20} {tot['names']:>6,} names, {tot['names_hit']:>6,} in the graph ({tot['names_hit'] / tot['names']:.0%}); "
        f"awards {tot['awards_hit'] / tot['awards']:.0%}; dollars {tot['dollars_hit'] / tot['dollars']:.0%}")
    depts = con.execute("""SELECT department, count(*), sum(amount) FROM awards WHERE status = 'publish'
                           GROUP BY 1 ORDER BY 3 DESC""").fetchall()
    hit = [(d, c, a, match_unit(d, units)) for d, c, a in depts]
    log(f"departments: {sum(1 for h in hit if h[3])} of {len(hit)} match a FI$Cal department "
        f"({sum(h[2] or 0 for h in hit if h[3]) / sum(h[2] or 0 for h in hit):.0%} of dollars)")
    for d, c, a, bu in hit:
        log(f"  {'FI$Cal ' + bu + ' ' + units[bu] if bu else 'own node':<45} <- {d} ({c:,} awards, ${(a or 0) / 1e6:,.1f}M)")
    con.close()


if __name__ == "__main__":
    a = sys.argv[1:]
    if "--check" in a:
        match_report(a[0], a[a.index("--check") + 1])
    else:
        raise SystemExit(__doc__)
