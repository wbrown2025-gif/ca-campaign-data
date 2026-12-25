"""San Francisco and Los Angeles city filings (stage with influence.stage_local).

  City campaign committees, their candidates, donors and payments (gave, paid), independent
  spending for and against city candidates and measures, city lobbying fees (hired), the
  lobbyists of each firm (employs), lobbyist contacts with SF officials and the LA agencies and
  projects lobbied (lobbied), and LA behested payments (behested, requested, behest_payer).

Committees that also file with the state are skipped (CAL-ACCESS already has their money).
People new to the graph come in as city donors only when they gave $500 or more in total.
"""
import re
from collections import defaultdict

import duckdb

from .normalize import clean, employer_key, org_key, person_key

SRC = {"sf": "sf:ethics", "la": "la:ethics"}
CITY = {"sf": "San Francisco", "la": "Los Angeles"}
ORG_CODES = {"COM", "OTH", "PTY", "SCC", "RCP", "BNM", "CAO"}
GIFT_CODES = {"CTB", "MON", "IKD", "TSF"}
# San Francisco's filings do not say which election a measure was on; the year comes from the
# first city election on or after the spending date.
SF_ELECTIONS = ("2010-06-08", "2010-11-02", "2011-11-08", "2012-06-05", "2012-11-06", "2013-11-05", "2014-06-03",
                "2014-11-04", "2015-11-03", "2016-06-07", "2016-11-08", "2018-06-05", "2018-11-06", "2019-11-05",
                "2020-03-03", "2020-11-03", "2022-02-15", "2022-06-07", "2022-11-08", "2024-03-05", "2024-11-05",
                "2026-06-02", "2026-11-03", "2028-03-07", "2028-11-07")
# Statewide elections, for numbered (state) propositions that city committees report on.
STATE_ELECTIONS = ("2010-06-08", "2010-11-02", "2012-06-05", "2012-11-06", "2014-06-03", "2014-11-04", "2016-06-07",
                   "2016-11-08", "2018-06-05", "2018-11-06", "2020-03-03", "2020-11-03", "2022-06-07", "2022-11-08",
                   "2024-03-05", "2024-11-05", "2025-11-04", "2026-06-02", "2026-11-03", "2028-03-07", "2028-11-07")
COMMITTEEISH = re.compile(r"\b(PAC|COMMITTEE|CLUB|DEMOCRATIC|REPUBLICAN|PARTY|ASSOCIATION|COUNCIL|UNION|LOCAL \d+|"
                          r"FRIENDS OF|FOR SUPERVISOR|FOR MAYOR|SLATE)\b", re.I)
NO_NUMBER = {"", "NA", "N/A", "TBD", "RTM", "NONE", "MEASURE", "PROPOSITION", "PROP"}
GENERIC_TITLE = re.compile(r"^(MEASURE|PROPOSITION|PROP|BALLOT MEASURE|GENERAL PURPOSE COMMITTEE)?\s*[A-Z0-9]{0,3}$", re.I)
LA_TYPES = {"C": "candidate committee", "P": "primarily formed committee", "G": "general purpose committee",
            "B": "ballot measure committee", "O": "officeholder committee"}


def tidy_office(office):
    """'City Council Member - District 5 5' -> 'City Council Member, District 5'."""
    o = re.sub(r"\s+", " ", office or "").strip()
    o = re.sub(r"\b(\d+) \1$", r"\1", o)
    return o.replace(" - ", ", ")


def split_person(last, first):
    if first:
        return last, first
    n = (last or "").strip()
    if "," in n:
        l, _, f = n.partition(",")
        return l.strip(), f.strip()
    toks = n.split()
    if len(toks) >= 2:
        return toks[-1], toks[0]
    return n, ""


def own_committee(src, typ):
    """True when a committee is the named candidate's own. San Francisco names a candidate on every committee tied to
    a race, including the independent ones that support or oppose that person ("Primarily Formed Candidate"), so only
    its candidate committees count as controlled. Los Angeles names a candidate only on committees they control."""
    return src != "sf" or (typ or "").startswith(("Candidate or Officeholder", "470"))


def load_local(g, path, new_min=500, log=print):
    con = duckdb.connect(path, read_only=True)
    if not hasattr(g, "officials"):
        from .load_calaccess import Officials
        g.officials = Officials()
    off = g.officials
    info = {(s, i): (n, t, c, o, sf) for s, i, n, t, c, o, sf in con.execute(
        "SELECT src, id, name, type, cand, office, state_filer FROM committees").fetchall()}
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
                         CITY[src].upper(), "CA", detail=f"{CITY[src]} candidate" + (f", {tidy_office(office)}" if office else ""),
                         source=SRC[src])
            off.add(e, first, last)
        cands[key] = e
        return e

    # Numbered (FPPC) committees can turn up in the other city's filings, as a donor or payee.
    info_any = {}
    for (s_, i_), v in info.items():
        if i_ and i_.isdigit() and v[0]:
            info_any.setdefault(i_, (s_, v))
    generic = tuple(f"{c} committee " for c in CITY.values())

    def committee(src, cid, fallback=None):
        if (src, cid) in cmte:
            return cmte[(src, cid)]
        home, rec = src, info.get((src, cid))
        if (not rec or not rec[0]) and cid and cid.isdigit() and cid in info_any:
            home, rec = info_any[cid]
        name, typ, cand, office, state_filer = rec or (None, None, None, None, False)
        name = name or (fallback or "").strip() or None
        kind = (LA_TYPES.get(typ, typ) if home == "la" else typ) or "committee"
        norm = cid if cid and cid.isdigit() else f"{src}:{cid}"
        detail = f"{CITY[home]} city {kind.lower()}" + (f", {tidy_office(office)}" if office and office.strip() else "")
        e = g.entity("committee", norm, name or f"{CITY[home]} committee {cid}", CITY[home].upper(), "CA",
                     ext_id=cid if cid and cid.isdigit() else None, detail=detail, source=SRC[home])
        row = g.rows[e - 1]
        if name and row[2].startswith(generic):      # first met unnamed, as a payee in the other city's filings
            row[2], row[7] = name, detail
        if name:
            g.org_alias.setdefault(org_key(name), e)
        if cand and own_committee(home, typ):
            c = candidate(home, cand, office)
            if c:
                g.edge(c, e, "controls", None, None, f"{CITY[home]} campaign committee", None, SRC[home])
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
        state_prop = num.isdigit()          # numbered measures in city filings are statewide propositions
        if election:
            yr = str(election)[:4]
        elif src == "sf" and dt:
            yr = next((e[:4] for e in (STATE_ELECTIONS if state_prop else SF_ELECTIONS) if e >= dt[:10]), "")
        else:
            yr = ""
        key = (src, num, yr) if num else (src, clean(title or nm), yr)
        if key not in measures:
            label = (f"California Proposition {num}" if state_prop else f"{CITY[src]} Measure {num}") if num \
                else f"{CITY[src]} measure"
            when = f" ({yr})" if yr else ""
            measures[key] = g.entity(
                "measure", f"{src}:{'prop' if state_prop else 'm'}:{key[1]}:{yr}", f"{label}{when}{': ' + title if title else ''}"[:200],
                detail=(f"Statewide ballot measure {yr}, as reported in {CITY[src]} city filings" if state_prop
                        else f"{CITY[src]} ballot measure {yr}").replace("  ", " ").strip(),
                source=SRC[src])
        return measures[key]

    def party(src, ecd, last, first, city, st, other_cmte):
        if other_cmte:
            return committee(src, other_cmte, " ".join(x for x in (first, last) if x))
        if ecd in ORG_CODES or not (first or "").strip() and ecd != "IND":
            return g.org(" ".join(x for x in (first, last) if x) if first and ecd in ORG_CODES else last, city, st, SRC[src])
        l, f = split_person(last, first)
        return g.person(l, f, city, st, SRC[src]) if f else g.org(l, city, st, SRC[src])

    # People new to the graph need $new_min or more in city gifts.
    tot = defaultdict(float)
    for src, ecd, last, first, city, amt in con.execute(
            "SELECT src, ecd, last, first, city, sum(amount) FROM money WHERE flow = 'in' GROUP BY ALL").fetchall():
        if ecd == "IND" or (first or "").strip():
            l, f = split_person(last, first)
            tot[person_key(l, f, city)] += amt or 0

    n = skipped = 0
    employers = defaultdict(lambda: defaultdict(int))
    for (src, cid, last, first, city, st, other, ecd, emp, occ, amt, dt, code, descr, so, cl, cf, office, mname, mno,
         election, filing, cat, flow) in con.execute(
            """SELECT src, cmte, last, first, city, st, other_cmte, ecd, employer, occupation, amount, CAST(date AS VARCHAR),
                      code, descr, so, cand_last, cand_first, office, measure, measure_no, election, filing, cat, flow
               FROM money WHERE cat != 'F460G'""").fetchall():
        c = committee(src, cid)
        fid = f"{src}:{filing}" if filing else None
        if flow == "in":
            if ecd == "IND" or ((first or "").strip() and ecd not in ORG_CODES):
                l, f = split_person(last, first)
                k = person_key(l, f, city)
                if ("person", k) not in g.ids and tot.get(k, 0) < new_min:
                    skipped += 1
                    continue
            d = party(src, ecd, last, first, city, st, other)
            g.edge(d, c, "gave", amt, dt, f"{CITY[src]} city: {cat}", occ or None, SRC[src], fid)
            if d and ecd == "IND":
                ek = employer_key(emp)
                if ek:
                    employers[d][emp] += 1
        else:
            target = None
            if cat in ("S496", "F465P3") or (cat == "F460D" and so in ("S", "O") and (cl or mname or mno)):
                target = candidate(src, f"{cf or ''} {cl}".strip() if cl else None, office) if cl else \
                    measure(src, mno, mname, election, dt) if (mname or mno) else None
                if target:
                    g.edge(c, target, "ie_oppose" if so == "O" else "ie_support", amt, dt,
                           f"{CITY[src]} city independent spending", descr or None, SRC[src], fid)
                    n += 1
                    continue
            p = party(src, ecd, last, first, city, st, other)
            t = "gave" if cat in ("F460D", "F461P5") or code in GIFT_CODES else "paid"
            g.edge(c, p, t, amt, dt, code or f"{CITY[src]} city", (descr or "")[:200] or None, SRC[src], fid)
        n += 1
    for person, c in employers.items():
        raw = max(c, key=c.get)
        g.edge(g.org(raw, None, None, "local:employer"), person, "employs", None, None, None,
               f"named as employer on {c[raw]} city filings", "local")
    log(f"  city campaign rows: {n:,} (small new donors left out: {skipped:,}); committees: {len(cmte):,}; "
        f"city candidates: {len(cands):,}; measures: {len(measures):,}")

    # ---- lobbying ----
    firms = {}
    # The city lists put a company that lobbies with its own staff (PG&E, Uber, Gilead) in the firm
    # column. Such a company keeps its own node; only names with outside clients become firms.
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
        """One node per name across both cities: a known company or group keeps its own node."""
        k = org_key(name)
        if not k:
            return None
        if k in firms:
            e = firms[k]
            if g.kind_of(e) == "firm" and g.rows[e - 1][7] and CITY[src] not in g.rows[e - 1][7]:
                g.rows[e - 1][7] = "San Francisco and Los Angeles city lobbying firm"
            return e
        e = live(g.org_alias.get(k)) if g.org_alias.get(k) else None
        same = g.ids.get(("org", k))
        base = e if e and g.kind_of(e) in ("org", "committee") else same
        if e and g.kind_of(e) == "firm":
            pass
        elif base and (in_house(src, k) or g.kind_of(base) == "committee"):
            e = base                        # a company lobbying with its own staff, or a firm that files as a donor
        else:
            e = g.entity("firm", f"{src}:{k}", name.strip(), None, "CA", detail=f"{CITY[src]} city lobbying firm", source=SRC[src])
            if base and base != e:
                g.merge(base, e)
            g.org_alias[k] = e
        firms[k] = e
        return e

    m = 0
    for src, fname, client, ccity, lobbyist, amt, dt, link in con.execute(
            "SELECT src, firm, client, client_city, lobbyist, amount, CAST(date AS VARCHAR), link FROM lobby_pay").fetchall():
        f = firm(src, fname)
        cl = g.org(client, ccity, None, SRC[src])
        g.edge(cl, f, "hired", amt, dt, f"{CITY[src]} city lobbying", None, SRC[src], link)
        m += 1
    lb = 0
    for src, fname, first, last, city, yr in con.execute(
            "SELECT src, firm, first, last, city, yr FROM lobbyists").fetchall():
        f = firm(src, fname or "")
        if not f or not last or not first:
            continue
        p = g.person(last, first, city, "CA", SRC[src])
        g.set_detail(p, f"{CITY[src]} city lobbyist")
        g.edge(f, p, "employs", None, f"{yr}-12-31" if yr else None, f"{CITY[src]} city lobbyist", None, SRC[src])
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
        g.edge(cl, o, "lobbied", None, last_dt, f"{CITY[src]} lobbyist contact: {dept or ''}".strip(": "), note or None,
               SRC[src], None, cnt)
        ct += 1
    agencies = {}
    pj = 0
    for src, client, agency, yr, project, cnt in con.execute(
            """SELECT src, client, trim(a.agency), max(yr), arg_max(project, yr), count(*) FROM lobby_proj,
                      unnest(string_split(agencies, '|')) AS a(agency)
               WHERE client IS NOT NULL AND trim(a.agency) NOT IN ('', 'ANY CITY AGENCY') GROUP BY 1, 2, 3""").fetchall():
        k = clean(agency)
        if (src, k) not in agencies:
            agencies[(src, k)] = g.entity("agency", f"{src}:{k}", f"{agency} (City of {CITY[src]})", CITY[src].upper(), "CA",
                                          detail=f"City of {CITY[src]} department", source=SRC[src])
        cl = g.org(client, None, None, SRC[src])
        g.edge(cl, agencies[(src, k)], "lobbied", None, f"{yr}-12-31" if yr else None, f"{CITY[src]} city lobbying",
               (project or "")[:200] or None, SRC[src], None, cnt)
        pj += 1
    bh = 0
    for src, payor, payee, official, position, amt, dt, purpose, descr, link in con.execute(
            "SELECT src, payor, payee, official, position, amount, CAST(date AS VARCHAR), purpose, descr, link FROM behests").fetchall():
        o = off.resolve(g, official, position, SRC[src])
        pr = g.org(payor, None, None, SRC[src]) if payor else None
        pe = g.org(payee, None, None, SRC[src]) if payee else None
        d = (descr or "")[:250]
        g.edge(pr, pe, "behested", amt, dt, f"{CITY[src]} city", f"at the request of {official}; {d}".strip("; "), SRC[src], link)
        g.edge(o, pe, "requested", amt, dt, f"{CITY[src]} city", f"paid by {payor}", SRC[src], link)
        g.edge(pr, o, "behest_payer", amt, dt, f"{CITY[src]} city", f"paid to {payee}", SRC[src], link)
        bh += 1
    log(f"  city lobbying: fee rows {m:,}, lobbyists {lb:,}, contacts with officials {ct:,}, agency links {pj:,}; "
        f"LA behested payments {bh:,}")
    con.close()
