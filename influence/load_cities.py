"""More California cities and counties (stage with influence.stage_cities), loaded the way load_local loads
San Francisco and Los Angeles.

  City and county campaign committees, their candidates, donors and payments (gave, paid), independent
  spending for and against local candidates and measures (ie_support, ie_oppose), and, where a jurisdiction
  publishes them, lobbying fees (hired), the lobbyists of each firm (employs), lobbyist contacts with officials
  and agencies lobbied (lobbied), and behested payments (behested, requested, behest_payer).

Keys carry the jurisdiction code (stage_cities.JURISDICTIONS): candidates "oak:BARBARA|LEE", measures
"oak:m:W:2024", agencies "oak:PLANNING", committees without a state id "oak:<local id>". Committees with an
FPPC id use the bare id, so they join the same committee from CAL-ACCESS or another city's filings.
Lines of committees that also file with the state are dropped at staging where CAL-ACCESS covers them.
People new to the graph come in as donors only when they gave $500 or more in total. Oakland lists lobbyists
without firms: the lobbyist is then the hired party (a person, detail "Oakland city lobbyist").
"""
import re
from collections import defaultdict

import duckdb

from .load_local import (COMMITTEEISH, GENERIC_TITLE, GIFT_CODES, NO_NUMBER, ORG_CODES, STATE_ELECTIONS,
                         split_person, tidy_office)
from .normalize import clean, employer_key, org_key, person_key
from .stage_cities import JURISDICTIONS, elections_for

TYPE_CODES = {"C": "candidate committee", "CTL": "candidate committee", "O": "officeholder committee",
              "P": "primarily formed committee", "PFC": "primarily formed committee",
              "B": "ballot measure committee", "BMC": "ballot measure committee",
              "G": "general purpose committee", "GPC": "general purpose committee", "RCP": "recipient committee",
              "MDO": "major donor", "IND": "independent expenditure committee", "SMO": "slate mailer organization"}


def load_cities(g, path, new_min=500, log=print):
    con = duckdb.connect(path, read_only=True)
    if not hasattr(g, "officials"):
        from .load_calaccess import Officials
        g.officials = Officials()
    off = g.officials
    NAME = {c: v[1] for c, v in JURISDICTIONS.items()}                  # "Oakland", "Orange County"
    SRC = {c: v[3] for c, v in JURISDICTIONS.items()}                   # edge source: "oak:pec"
    county = {c for c, v in JURISDICTIONS.items() if v[2] == "county"}
    PLACE = {c: n if c in county else f"{n} city" for c, n in NAME.items()}
    GOV = {c: f"County of {n[:-len(' County')]}" if c in county else f"City of {n}" for c, n in NAME.items()}
    TOWN = {c: None if c in county else n.upper() for c, n in NAME.items()}
    info = {(s, i): (n, t, c, o, sf, cf) for s, i, n, t, c, o, sf, cf in con.execute(
        "SELECT src, id, name, type, cand, office, state_filer, cand_from FROM committees").fetchall()}
    cmte, cands, measures = {}, {}, {}

    def candidate(src, name, office=None):
        nm = (name or "").strip()
        if not nm or len(clean(nm)) < 4:
            return None
        key = (src, clean(nm))
        if key in cands:
            return cands[key]
        e = off.find_candidate(g, nm)
        if e is None:
            last, first = split_person(nm, None) if "," in nm else (nm.split()[-1], nm.split()[0])
            e = g.entity("candidate", f"{src}:{clean(first)}|{clean(last)}", f"{first.title()} {last.title()}".strip(),
                         TOWN[src], "CA", detail=f"{NAME[src]} candidate" + (f", {tidy_office(office)}" if office else ""),
                         source=SRC[src])
            off.add(e, first, last)
        cands[key] = e
        return e

    # Numbered (FPPC) committees turn up in other jurisdictions' filings, as a donor or payee.
    info_any = {}
    for (s_, i_), v in info.items():
        if i_ and i_.isdigit() and v[0]:
            info_any.setdefault(i_, (s_, v))
    generic = tuple(f"{n} committee " for n in NAME.values())

    def committee(src, cid, fallback=None):
        if (src, cid) in cmte:
            return cmte[(src, cid)]
        home, rec = src, info.get((src, cid))
        if (not rec or not rec[0]) and cid and cid.isdigit() and cid in info_any:
            home, rec = info_any[cid]
        name, typ, cand, office, state_filer, cand_from = rec or (None, None, None, None, False, None)
        name = name or (fallback or "").strip() or None
        kind = TYPE_CODES.get((typ or "").strip().upper(), typ) or "committee"
        norm = cid if cid and cid.isdigit() else f"{src}:{cid}"
        detail = f"{PLACE[home]} {kind.lower()}" + (f", {tidy_office(office)}" if office and office.strip() else "")
        e = g.entity("committee", norm, name or f"{NAME[home]} committee {cid}", TOWN[home], "CA",
                     ext_id=cid if cid and cid.isdigit() else None, detail=detail, source=SRC[home])
        row = g.rows[e - 1]
        if name and row[2].startswith(generic):      # first met unnamed, as a payee in another place's filings
            row[2], row[7] = name, detail
        if name:
            g.org_alias.setdefault(org_key(name), e)
        cand = re.sub(r"^SUPPORT\s+", "", cand or "", flags=re.I)      # "Support Paulina Gonzalez for ..."
        if cand:
            c = candidate(home, cand, office)
            if c:
                g.edge(c, e, "controls", None, None, f"{NAME[home]} campaign committee",
                       "candidate named in the committee name" if cand_from == "committee name" else None, SRC[home])
        cmte[(src, cid)] = e
        return e

    def measure(src, no, name, election, dt=None):
        nm = re.sub(r"\s+", " ", name or "").strip()
        num = re.sub(r"^(MEASURE|PROPOSITION|PROP)\b\.?", "", (no or "").strip().upper()).strip(" -.:#")
        if num in NO_NUMBER:
            m = re.match(r"^(?:MEASURE|PROPOSITION|PROP)\.?\s+([A-Z]{1,2}|\d{1,3})$", nm.upper())
            num = m.group(1) if m else ""
        if not num:
            m = re.search(r"\bPropositi?on\s+(\d{1,3})\b", nm, re.I)
            num = m.group(1) if m else ""
        title = re.sub(r"^(Measure|Proposition|Prop)\.?\s+[A-Z0-9]{1,3}\s*[-:.]\s*", "", nm, flags=re.I)
        title = re.sub(r"[.:]?\s*(Measure|Propositi?on(\s+\d{1,3})?)\.?$", "", title, flags=re.I).strip(" .:-")
        title = re.sub(r"^Propositi?on\s+\d{1,3}\s*[-:.]\s*", "", title, flags=re.I).strip(" .:-")
        if GENERIC_TITLE.match(title):
            title = ""
        if not num and (not title or COMMITTEEISH.search(title)):
            return None                     # no measure named: the line names a committee, not a measure
        state_prop = num.isdigit()          # numbered measures in local filings are statewide propositions
        if election:
            yr = str(election)[:4]
        elif dt:                            # the first election on or after the spending
            yr = next((e[:4] for e in (STATE_ELECTIONS if state_prop else elections_for(src)) if e >= dt[:10]), "")
        else:
            yr = ""
        key = (src, num, yr) if num else (src, clean(title or nm), yr)
        if key not in measures:
            label = (f"California Proposition {num}" if state_prop else f"{NAME[src]} Measure {num}") if num \
                else f"{NAME[src]} measure"
            when = f" ({yr})" if yr else ""
            measures[key] = g.entity(
                "measure", f"{src}:{'prop' if state_prop else 'm'}:{key[1]}:{yr}", f"{label}{when}{': ' + title if title else ''}"[:200],
                detail=(f"Statewide ballot measure {yr}, as reported in {PLACE[src]} filings" if state_prop
                        else f"{NAME[src]} ballot measure {yr}").replace("  ", " ").strip(),
                source=SRC[src])
        return measures[key]

    def party(src, ecd, last, first, city, st, other_cmte):
        if other_cmte:
            return committee(src, other_cmte, " ".join(x for x in (first, last) if x))
        if ecd in ORG_CODES or not (first or "").strip() and ecd != "IND":
            return g.org(" ".join(x for x in (first, last) if x) if first and ecd in ORG_CODES else last, city, st, SRC[src])
        l, f = split_person(last, first)
        return g.person(l, f, city, st, SRC[src]) if f else g.org(l, city, st, SRC[src])

    # People new to the graph need $new_min or more in local gifts.
    tot = defaultdict(float)
    for src, ecd, last, first, city, amt in con.execute(
            "SELECT src, ecd, last, first, city, sum(amount) FROM money WHERE flow = 'in' GROUP BY ALL").fetchall():
        if ecd == "IND" or (first or "").strip():
            l, f = split_person(last, first)
            tot[person_key(l, f, city)] += amt or 0

    n = skipped = ies = 0
    employers = defaultdict(lambda: defaultdict(int))
    for (src, cid, last, first, city, st, other, ecd, emp, occ, amt, dt, code, descr, so, cl, cf, office, mname, mno,
         election, filing, ref, cat, flow) in con.execute(
            """SELECT src, cmte, last, first, city, st, other_cmte, ecd, employer, occupation, amount, CAST(date AS VARCHAR),
                      code, descr, so, cand_last, cand_first, office, measure, measure_no, CAST(election AS VARCHAR),
                      filing, filing_ref, cat, flow
               FROM money WHERE cat != 'F460G'""").fetchall():
        if src not in NAME:
            continue
        c = committee(src, cid)
        fid = f"{src}:{ref or filing}" if (ref or filing) else None
        if flow == "in":
            if ecd == "IND" or ((first or "").strip() and ecd not in ORG_CODES):
                l, f = split_person(last, first)
                k = person_key(l, f, city)
                if ("person", k) not in g.ids and tot.get(k, 0) < new_min:
                    skipped += 1
                    continue
            d = party(src, ecd, last, first, city, st, other)
            g.edge(d, c, "gave", amt, dt, f"{PLACE[src]}: {cat}", occ or None, SRC[src], fid)
            if d and ecd == "IND":
                if employer_key(emp):
                    employers[d][emp] += 1
        else:
            if cat in ("S496", "F465P3") or (cat in ("F460D", "F461P5") and so in ("S", "O") and (cl or mname or mno)):
                target = candidate(src, f"{cf or ''} {cl}".strip(), office) if cl else \
                    measure(src, mno, mname, election, dt) if (mname or mno) else None
                if target:
                    g.edge(c, target, "ie_oppose" if so == "O" else "ie_support", amt, dt,
                           f"{PLACE[src]} independent spending", descr or None, SRC[src], fid)
                    n += 1
                    ies += 1
                    continue
            p = party(src, ecd, last, first, city, st, other)
            t = "gave" if cat in ("F460D", "F461P5") or code in GIFT_CODES else "paid"
            g.edge(c, p, t, amt, dt, code or PLACE[src], (descr or "")[:200] or None, SRC[src], fid)
        n += 1
    for person, cnt in employers.items():
        raw = max(cnt, key=cnt.get)
        g.edge(g.org(raw, None, None, "cities:employer"), person, "employs", None, None, None,
               f"named as employer on {cnt[raw]} local filings", "cities")
    log(f"  city and county campaign rows: {n:,} (independent spending {ies:,}; small new donors left out: {skipped:,}); "
        f"committees: {len(cmte):,}; candidates: {len(cands):,}; measures: {len(measures):,}")

    # ---- lobbying ----
    firms, firm_places = {}, defaultdict(set)
    # A company that lobbies with its own staff can sit in the firm column. Such a company keeps its own
    # node; only names with outside clients become firms.
    clients_of = defaultdict(set)
    for src, fname, client in con.execute("SELECT DISTINCT src, firm, client FROM lobby_pay").fetchall():
        clients_of[(src, org_key(fname))].add(org_key(client))

    def in_house(src, k):
        cl = clients_of.get((src, k), set()) - {None, "", k}
        first = k.split()[0]
        return len(cl) <= 1 or all(c.split()[0] == first for c in cl)

    def live(eid):
        while eid in g.remap:
            eid = g.remap[eid]
        return eid

    def firm(src, name):
        """One node per name across all places: a known company or group keeps its own node."""
        k = org_key(name)
        if not k:
            return None
        if k in firms:
            e = firms[k]
            firm_places[e].add(NAME[src])
            if g.kind_of(e) == "firm" and len(firm_places[e]) > 1 and (g.rows[e - 1][7] or "").endswith("lobbying firm"):
                g.rows[e - 1][7] = f"{', '.join(sorted(firm_places[e]))} lobbying firm"
            return e
        e = live(g.org_alias.get(k)) if g.org_alias.get(k) else None
        same = g.ids.get(("org", k))
        base = e if e and g.kind_of(e) in ("org", "committee") else same
        if e and g.kind_of(e) == "firm":
            pass
        elif base and (in_house(src, k) or g.kind_of(base) == "committee"):
            e = base                        # a company lobbying with its own staff, or a firm that files as a donor
        else:
            e = g.entity("firm", f"{src}:{k}", name.strip(), None, "CA", detail=f"{PLACE[src]} lobbying firm", source=SRC[src])
            if base and base != e:
                g.merge(base, e)
            g.org_alias[k] = e
        firms[k] = e
        firm_places[e].add(NAME[src])
        return e

    def lobbyist_person(src, name):
        """A lobbyist registered in their own name ("Jewel, Elisabeth"): Oakland lists no firms."""
        last, first = split_person(name, None)
        p = g.person(last, first, None, "CA", SRC[src]) if first else None
        if p:
            g.set_detail(p, f"{PLACE[src]} lobbyist")
        return p

    m = 0
    for src, fname, client, ccity, lobbyist, amt, dt, link in con.execute(
            "SELECT src, firm, client, client_city, lobbyist, amount, CAST(date AS VARCHAR), link FROM lobby_pay").fetchall():
        f = firm(src, fname) if fname else lobbyist_person(src, lobbyist)
        cl = g.org(client, ccity, None, SRC[src])
        g.edge(cl, f, "hired", amt, dt, f"{PLACE[src]} lobbying", f"lobbyist {lobbyist}" if lobbyist and fname else None,
               SRC[src], link)
        m += 1
    lb = 0
    for src, fname, first, last, city, yr in con.execute("SELECT src, firm, first, last, city, yr FROM lobbyists").fetchall():
        f = firm(src, fname or "")
        if not f or not last or not first:
            continue
        p = g.person(last, first, city, "CA", SRC[src])
        g.set_detail(p, f"{PLACE[src]} lobbyist")
        g.edge(f, p, "employs", None, f"{yr}-12-31" if yr else None, f"{PLACE[src]} lobbyist", None, SRC[src])
        lb += 1
    ct = 0
    for src, client, official, dept, subject, issue, outcome, last_dt, cnt, lobbyist in con.execute(
            """SELECT src, client, official, any_value(department), arg_max(subject, date), arg_max(issue, date),
                      arg_max(outcome, date), CAST(max(date) AS VARCHAR), count(*), arg_max(lobbyist, date)
               FROM lobby_contact WHERE client IS NOT NULL GROUP BY src, client, official""").fetchall():
        o = off.resolve(g, official, dept, SRC[src])
        cl = g.org(client, None, None, SRC[src])
        note = "; ".join(x for x in (subject, issue, f"wanted: {outcome}" if outcome else None,
                                     f"lobbyist {lobbyist}" if lobbyist else None) if x)[:300]
        g.edge(cl, o, "lobbied", None, last_dt, f"{PLACE[src]} lobbyist contact: {dept or ''}".strip(": "), note or None,
               SRC[src], None, cnt)
        ct += 1
    agencies = {}
    pj = 0
    for src, client, agency, yr, project, cnt in con.execute(
            """SELECT src, client, trim(a.agency), max(yr), arg_max(project, yr), count(*) FROM lobby_proj,
                      unnest(string_split(agencies, '|')) AS a(agency)
               WHERE client IS NOT NULL AND trim(a.agency) NOT IN ('', 'ANY CITY AGENCY', 'ANY COUNTY AGENCY')
               GROUP BY 1, 2, 3""").fetchall():
        k = clean(agency)
        if (src, k) not in agencies:
            agencies[(src, k)] = g.entity("agency", f"{src}:{k}", f"{agency} ({GOV[src]})", TOWN[src], "CA",
                                          detail=f"{GOV[src]} department", source=SRC[src])
        cl = g.org(client, None, None, SRC[src])
        g.edge(cl, agencies[(src, k)], "lobbied", None, f"{yr}-12-31" if yr else None, f"{PLACE[src]} lobbying",
               (project or "")[:200] or None, SRC[src], None, cnt)
        pj += 1
    bh = 0
    for src, payor, payee, official, position, amt, dt, purpose, descr, link in con.execute(
            "SELECT src, payor, payee, official, position, amount, CAST(date AS VARCHAR), purpose, descr, link FROM behests").fetchall():
        o = off.resolve(g, official, position, SRC[src])
        pr = g.org(payor, None, None, SRC[src]) if payor else None
        pe = g.org(payee, None, None, SRC[src]) if payee else None
        d = "; ".join(x for x in (purpose, descr) if x)[:250]
        g.edge(pr, pe, "behested", amt, dt, PLACE[src], f"at the request of {official}; {d}".strip("; "), SRC[src], link)
        g.edge(o, pe, "requested", amt, dt, PLACE[src], f"paid by {payor}", SRC[src], link)
        g.edge(pr, o, "behest_payer", amt, dt, PLACE[src], f"paid to {payee}", SRC[src], link)
        bh += 1
    log(f"  city and county lobbying: fee rows {m:,}, lobbyists {lb:,}, contacts with officials {ct:,}, "
        f"agency links {pj:,}; behested payments {bh:,}")
    con.close()
    return {"rows": n, "ies": ies, "skipped": skipped, "committees": len(cmte), "candidates": len(cands),
            "measures": len(measures), "lobby_fees": m, "lobbyists": lb, "contacts": ct, "agency_links": pj,
            "behests": bh}
