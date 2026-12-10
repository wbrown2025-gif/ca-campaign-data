"""Federal lobbying (Lobbying Disclosure Act reports) for California clients (stage with influence.stage_lda).

  client -> outside lobbying firm   hired, with the fee for each quarter and the issues
  client -> federal body            lobbied (Senate, House, agencies named on the report)
  firm or company -> lobbyist       employs, with any former government job the lobbyist listed
Companies that lobby with their own staff report expenses instead of fees; that total is added
to the company's description.
"""
import re
from collections import defaultdict

import duckdb

from .normalize import clean, first_name, org_key

L = "lda"
CORP_WORDS = re.compile(r"\b(INC|LLC|LLP|CORP|CORPORATION|COMPANY|ASSOCIATION|GROUP|PARTNERS|STRATEGIES|CONSULTING|"
                        r"ADVOCACY|GOVERNMENT|AFFAIRS|LAW|FIRM|PLLC|PC|LTD)\b")


def load_lda(g, path, log=print):
    con = duckdb.connect(path, read_only=True)
    # State registered lobbyists by name, so a Sacramento lobbyist who also lobbies Congress is one node.
    state_lob = defaultdict(set)
    for r in g.rows:
        if r[1] == "person" and r[7] == "registered lobbyist":
            last, first = (r[3].split("|") + ["", ""])[:2]
            if last:
                state_lob[(last.split()[-1], first)].add(r[0])

    firms, fed = {}, {}

    def firm(rid, name, city, state):
        if rid in firms:
            return firms[rid]
        k = org_key(name)
        e = g.org_alias.get(k)
        if e is None or g.kind_of(e) not in ("firm", "org"):
            e = g.entity("firm", f"lda:{rid}", name, (city or "").upper() or None, state, ext_id=f"LDA {rid}",
                         detail="federal lobbying firm", source=L)
            same = g.ids.get(("org", k))
            if same and same != e:
                g.merge(same, e)
            g.org_alias.setdefault(k, e)
        firms[rid] = e
        return e

    def body(name):
        nm = re.sub(r"\s+", " ", name).strip()
        k = clean(nm)
        if k not in fed:
            fed[k] = g.entity("agency", f"us:{k}", nm, None, None,
                              detail="federal government body", source=L)
        return fed[k]

    inhouse = defaultdict(float)
    n = fees = 0
    reg_of = {}
    for (uuid, year, period_end, income, expenses, rid, rname, rcity, rstate, cid, cname, cstate, issues, detail,
         entities, url) in con.execute(
            """SELECT uuid, year, period_end, income, expenses, registrant_id, registrant, registrant_city,
                      registrant_state, client_id, client, client_state, issues, detail, entities, url FROM filings""").fetchall():
        if not cname:
            continue
        client = g.org(cname, None, cstate, L)
        self_filer = org_key(cname) == org_key(rname)
        if self_filer:
            reg_of[rid] = client
            if expenses:
                inhouse[client] += expenses
        else:
            f = firm(rid, rname, rcity, rstate)
            reg_of[rid] = f
            g.edge(client, f, "hired", income, period_end, "federal lobbying", issues or None, L, f"lda:{uuid}")
            fees += income or 0
        for b in (entities or "").split("; "):
            if b:
                g.edge(client, body(b), "lobbied", None, period_end, "federal lobbying", issues or None, L, f"lda:{uuid}")
        n += 1
    for e, amt in inhouse.items():
        r = g.rows[e - 1]
        note = f"spent ${amt:,.0f} lobbying the federal government with its own staff (2020-26)"
        r[7] = f"{r[7]}; {note}" if r[7] else note[0].upper() + note[1:]

    m = merged = 0
    for rid, cid, lid, first, last, covered, y0, y1 in con.execute(
            "SELECT registrant_id, client_id, lobbyist_id, first, last, covered, first_year, last_year FROM lobbyists").fetchall():
        emp = reg_of.get(rid)
        if not emp or not last:
            continue
        lk = clean(last).split()
        if not lk or CORP_WORDS.search(clean(f"{first} {last}")):
            continue
        cands = state_lob.get((lk[-1], first_name(first)), set())
        if len(cands) == 1:
            p = next(iter(cands))
            merged += 1
        else:
            p = g.person(last, first, None, None, L)
            g.set_detail(p, "federal lobbyist")
        note = f"former {covered}" if covered and clean(covered) not in ("N A", "NA", "NONE") else None
        g.edge(emp, p, "employs", None, f"{y1}-12-31", "federal lobbyist", note, L)
        m += 1
    log(f"  federal lobbying reports: {n:,}; fees to outside firms ${fees:,.0f}; companies lobbying in-house: "
        f"{len(inhouse):,}; lobbyist links: {m:,} ({merged:,} matched to state lobbyists); federal bodies: {len(fed):,}")
    con.close()
