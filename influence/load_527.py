"""IRS Section 527 political organizations (stage with influence.stage_527).

National groups such as governors' and attorneys general associations, and many labor and
business political funds, report their donors to the IRS rather than the state. When one of
them gives to California committees, its own donors are the next link back.

Kept: 527s based in California, and 527s whose name matches an organization that gave
$10,000 or more to California committees. For those, their donors (fed_gave, $1,000+ per donor
in total since 2019), their payments to vendors and other groups ($1,000+), and their officers.
"""
import re
from collections import defaultdict

import duckdb

from .normalize import clean, org_key

I = "irs527"
ORGISH = re.compile(r"\b(INC|LLC|LLP|LP|CORP|CORPORATION|CO|COMPANY|ASSOCIATION|ASSN|COMMITTEE|PAC|UNION|LOCAL|FUND|"
                    r"FOUNDATION|GROUP|PARTNERS|PARTNERSHIP|COUNCIL|TRUST|BANK|HOLDINGS|INDUSTRIES|ENTERPRISES|"
                    r"SERVICES|INTERNATIONAL|AMERICA|AMERICAN|CALIFORNIA|NATIONAL|STATE|FEDERATION|COALITION|"
                    r"SOCIETY|INSTITUTE|CENTER|NETWORK|ALLIANCE|PARTY|VICTORY|FRIENDS|CAMPAIGN|USA|LTD|PLC|"
                    r"TECHNOLOGIES|ENERGY|HEALTH|PHARMA|SYSTEMS|SOLUTIONS|CAPITAL|VENTURES|MANAGEMENT|TRIBE|NATION|"
                    r"UNITED|WORKERS|BROTHERHOOD|CARPENTERS|JOINERS|LABORERS|TEAMSTERS|ELECTRICAL|REALTORS|PROJECT|"
                    r"EMPLOYEES|BUILDING|TRADES|CONFERENCE|ASSOCIATES|CLUB|LEAGUE|GUILD|ORGANIZATION|CHAPTER)\b")
# Lines on Schedule A that are not donors: rolled-up totals, member dues and notes to the IRS.
JUNK = re.compile(r"\b(AGGREGATE|THRESHOLD|UNITEMIZED|TOTAL|TOTALS|MEMBERS|MEMEBERS|CONTRIB|CONTRIBS|CONTRIBUTIONS|"
                  r"VARIOUS|ANONYMOUS|DONORS|INDIVIDUALS|NOT A|REFUND|INTEREST INCOME|SEE ATTACHED)\b")


def person_parts(name):
    """'Smith, John A' or 'John A Smith' -> ('SMITH', 'JOHN')."""
    n = clean(name.replace(",", " , "))
    if " , " in f" {n} " or "," in name:
        last, _, rest = name.partition(",")
        toks = clean(rest).split()
        return clean(last), (toks[0] if toks else "")
    toks = [t for t in n.split() if t not in ("MR", "MRS", "MS", "DR", "JR", "SR", "II", "III", "IV", "MD", "ESQ")]
    if len(toks) < 2:
        return None, None
    return toks[-1], toks[0]


def load_527(g, path, min_give=10_000, min_row=1_000, log=print):
    con = duckdb.connect(path, read_only=True)
    g.flush()
    gave = defaultdict(float)
    for src, t in g.db.execute("SELECT src, SUM(amount) FROM edges WHERE type='gave' GROUP BY src HAVING SUM(amount) >= ?",
                               (min_give,)):
        r = g.rows[src - 1]
        if r[1] in ("org", "committee"):
            gave[org_key(r[2])] = max(gave[org_key(r[2])], t)
            if r[1] == "org":
                gave[r[3]] = max(gave[r[3]], t)
    keep = {}
    for ein, name, city, state, purpose in con.execute("SELECT ein, name, city, state, purpose FROM orgs").fetchall():
        k = org_key(name)
        if state == "CA" or (k and k in gave):
            keep[ein] = (name, city, state, purpose)
    ents = {}

    def org527(ein):
        if ein not in ents:
            name, city, state, purpose = keep[ein]
            e = g.org(name, city, state, I)
            g.set_ext(e, f"EIN {ein}")
            g.set_detail(e, "IRS 527 political organization")
            ents[ein] = e
        return ents[ein]

    eins = ",".join(f"'{e}'" for e in keep)
    n = total = 0
    for ein, name, city, state, emp, occ, amt, cnt, last in con.execute(f"""
            SELECT ein, name, city, state, mode(employer), mode(occupation), sum(amount), count(*), max(date)
            FROM contribs WHERE ein IN ({eins}) AND amount > 0 GROUP BY ein, name, city, state
            HAVING sum(amount) >= {min_row}""").fetchall():
        nm = (name or "").strip()
        if not nm or JUNK.search(clean(nm)):
            continue
        is_person = bool((emp or occ) and not ORGISH.search(clean(nm)))
        if is_person:
            last_n, first = person_parts(nm)
            d = g.person(last_n, first, city, state, I) if last_n and first else None
        else:
            d = g.org(nm, city, state, I)
        if not d:
            continue
        g.edge(d, org527(ein), "fed_gave", amt, last, "IRS 527 contribution", None, I, None, cnt)
        n += 1
        total += amt
    m = 0
    for ein, name, city, state, amt, cnt, last, purpose in con.execute(f"""
            SELECT ein, name, city, state, sum(amount), count(*), max(date), arg_max(purpose, amount)
            FROM expends WHERE ein IN ({eins}) AND amount > 0 GROUP BY ein, name, city, state
            HAVING sum(amount) >= {min_row}""").fetchall():
        nm = (name or "").strip()
        if not nm:
            continue
        dst = g.org(nm, city, state, I)
        if not dst or g.kind_of(dst) == "committee":   # gifts to state committees are already in CAL-ACCESS
            continue
        g.edge(org527(ein), dst, "paid", amt, last, "527 expenditure", (purpose or "")[:200] or None, I, None, cnt)
        m += 1
    o = 0
    for ein, name, title, city, state in con.execute(
            f"SELECT ein, name, title, city, state FROM officers WHERE ein IN ({eins})").fetchall():
        last_n, first = person_parts(name or "")
        if ein not in ents or not last_n or not first or ORGISH.search(clean(name)):
            continue
        p = g.person(last_n, first, city, state, I)
        g.edge(org527(ein), p, "employs", None, None, "527 officer", (title or "")[:100] or None, I)
        o += 1
    log(f"  527 groups kept: {len(keep):,} (with activity: {len(ents):,}); donors: {n:,} (${total:,.0f}); "
        f"payments: {m:,}; officers: {o:,}")
    con.close()
