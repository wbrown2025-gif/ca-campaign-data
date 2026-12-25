"""Loaders for the sources staged on December 25, 2026: CAL-ACCESS loans, influence spending and sub-vendors
(stage_gaps), more San Francisco, Los Angeles, San Diego and Oakland records (stage_cities2) and no-bid state contracts
(stage_state).

Edges
  loaned        lender -> borrower      a campaign loan. Never part of gift totals. A forgiven loan is on Schedule A as a
                                        gift too, and the note says so. The lines of the main stage that are these same
                                        loans are left out by load_calaccess (its `gaps` argument).
  paid          payer -> payee          "Influence: ..." what lobbying clients reported paying for ads, consultants,
                                        polling and dues beyond their lobbying firms (Form 640 and coalitions)
  passed_on     agent -> sub-vendor     Schedule G: where a consultant or media buyer sent a committee's money. The same
                                        dollars as the committee's own payment to the agent, one step later.
  city_paid     department -> vendor    San Diego purchase orders (orders placed, not payments)
  contracted    department -> payee     state contracts of $1 million or more approved without bidding, and Los Angeles
                                        sole-source awards. A commitment: the payments are state_paid and city_paid.
  public_match  city -> candidate       public campaign money
  leases        city -> tenant          San Diego city property
  awarded, behested, requested, behest_payer, fined, gift, income, holds, position, employs, subcontract as elsewhere
"""
import re
from collections import defaultdict

import duckdb

from .load_extra import is_org_name, officials_of
from .load_f700 import tidy
from .load_fiscal import GOV
from .load_grants import match_unit
from .load_public import ACCOUNT, BANK, PRIVATE, Depts, dollars, live, split_name
from .normalize import clean, org_key

LOAN, INFL, SUBV = "calaccess:loans", "calaccess:lobbying", "calaccess:schedule-g"
SD, F126, F700, ETH = "sd:purchasing", "sf:form126", "sf:form700", "sf:ethics"
iso = lambda d: str(d)[:10] if d else None
ELECTED = re.compile(r"\b(SUPERVISOR|MAYOR|CITY ATTORNEY|DISTRICT ATTORNEY|ASSESSOR|SHERIFF|PUBLIC DEFENDER|TREASURER)\b")


def committee(g, fid, name):
    e = g.ids.get(("committee", str(fid))) if fid else None
    return live(g, e) if e else (g.org(name, None, None, LOAN) if name else None)


def load_gaps(g, path, log=print):
    con = duckdb.connect(path, read_only=True)
    n = tot = 0
    city_side = {live(g, d) for (d,) in g.db.execute(
        "SELECT DISTINCT dst FROM edges WHERE type = 'gave' AND source IN ('sf:ethics', 'la:ethics')").fetchall()}
    for (sched, bid, bname, lid, last, first, lcode, city, st, made, due, amt, repaid, forgiven, owed, own, filing, lastf) in con.execute(
            """SELECT sched, borrower_id, borrower, lender_id, lender_last, lender_first, lender_code, city, st, made, due, amount,
                      repaid, forgiven, owed, own_money, filing_id, last_filing FROM loans""").fetchall():
        b = committee(g, bid, bname)
        if sched == "F461" and b in city_side:      # Los Angeles and San Francisco filings already show it
            continue
        le = committee(g, lid, None) if lid else None
        le = le or g.party(last, first, city, st, not first, LOAN)
        bits = [f"repaid {dollars(repaid)}" if repaid else "", f"forgiven {dollars(forgiven)}, also counted as a gift" if forgiven else "",
                f"still owed {dollars(owed)}" if owed else ""]
        g.edge(le, b, "loaned", amt, iso(made), "Loan, candidate's own money" if own else "Loan", "; ".join(x for x in bits if x) or None,
               LOAN, lastf or filing)
        n += 1
        tot += amt or 0
    log(f"  campaign loans: {n:,}, ${tot:,.0f}")

    n = tot = 0
    for (filing, fid, filer, sched, payee, first, city, st, dt, amt, pub, kind) in con.execute(
            """SELECT filing_id, filer_id, filer, sched, payee, first, city, st, date, amount, public_body, kind
               FROM infl_pay WHERE skip IS NULL""").fetchall():
        me = g.org(filer, None, None, INFL)
        other = g.party(payee, first, city, st, not first, INFL)
        a, b = (other, me) if sched == "S635-C" else (me, other)    # a coalition lists the members that paid it
        g.edge(a, b, "paid", amt, iso(dt), f"Influence: {kind}", "whole dues, not only the lobbying share" if pub and kind.startswith("Other") else None,
               INFL, filing)
        n += 1
        tot += amt or 0
    log(f"  payments to influence the state: {n:,}, ${tot:,.0f}")

    n = tot = 0
    for (filing, cmte, al, af, last, first, city, st, amt, dt, code) in con.execute(
            """SELECT max(filing_id), any_value(committee), agent_last, agent_first, last, first, any_value(city), any_value(st),
                      sum(amount), max(date), code FROM sub_pay WHERE skip IS NULL
               GROUP BY filer_id, agent_last, agent_first, last, first, code""").fetchall():
        a = g.party(al, af, None, None, not af, SUBV)
        b = g.party(last, first, city, st, not first, SUBV)
        g.edge(a, b, "passed_on", amt, iso(dt), code, f"for {cmte}"[:90], SUBV, filing)
        n += 1
        tot += amt or 0
    log(f"  sub-vendor payments: {n:,}, ${tot:,.0f}")
    con.close()


def load_cities2(g, path, log=print, known_min=10_000, new_min=250_000):
    con = duckdb.connect(path, read_only=True)
    q = lambda s: con.execute(s).fetchall()
    out, made = {}, {}
    sd_city = g.org("City of San Diego", "SAN DIEGO", "CA", SD)

    def sd(dept):
        dept = dept or "Not stated"
        if dept not in made:
            label = "Department not stated" if dept == "Not stated" else dept
            made[dept] = g.entity("agency", f"sd:{clean(dept)}", f"{label} (City of San Diego)", "SAN DIEGO", "CA",
                                  detail="City of San Diego department", source=SD)
            g.edge(sd_city, made[dept], "family", note="city department", source=SD)
        return made[dept]

    # San Diego purchase orders, one link per department and vendor
    group = defaultdict(float)
    rows = q("SELECT vendor, dept, sum(amt), sum(n), min(d1), max(d2), arg_max(what, amt), any_value(city), any_value(st) FROM sd_orders GROUP BY 1, 2")
    for v, _, t, *_ in rows:
        group[org_key(v or "")] += max(t or 0, 0)
    n = tot = 0
    for v, dept, t, cnt, d1, d2, what, city, st in rows:
        k, up = org_key(v or ""), clean(v or "")
        if len(k) < 3 or (t or 0) <= 0 or (GOV.search((v or "").upper()) and not PRIVATE.search(up)) or ACCOUNT.search(up):
            continue
        known = ("org", k) in g.ids or k in g.org_alias
        if group[k] < (known_min if known else new_min):
            continue
        note = f"{cnt:,} order{'s' if cnt != 1 else ''} since {iso(d1)[:4] if d1 else '2014'}, placed, not payments; {(what or '').lower()}".strip("; ")
        g.edge(sd(dept), g.org(v, clean(city or "") or None, st, SD), "city_paid", t, iso(d2), "City of San Diego",
               ("bank: may be bond payments; " if BANK.search(up) else "") + note, SD, "sd:orders", cnt)
        n += 1
        tot += t
    out["San Diego vendor links"] = f"{n:,} (${tot / 1e9:,.1f}B)"

    n = 0
    for who, dba, kind, what, place, d1, d2 in q("SELECT lessee, dba, kind, what, place, start, finish FROM sd_leases WHERE lessee IS NOT NULL"):
        if not is_org_name(who) or GOV.search(who.upper()):
            continue
        g.edge(sd_city, g.org(who, None, None, "sd:leases"), "leases", None, iso(d1), None,
               f"{(what or kind or 'lease').lower()}, {(place or '').title()}"[:88], "sd:leases", "sd:leases")
        n += 1
    out["San Diego leases"] = n

    # directors, officers, owners and subcontractors on San Francisco contract approvals (Form 126f4)
    have = {(live(g, a), live(g, b)) for a, b in g.edges_of("employs")}
    subs = {(live(g, a), live(g, b)) for a, b in g.edges_of("subcontract")}
    n = s = 0
    for firm, role, first, last, ent, d2, filing in q("SELECT firm, role, first, last, entity, d2, filing FROM sf_approval_people ORDER BY d2 DESC"):
        f = g.org(firm, None, None, F126)
        if role in ("Subcontractor", "Shareholder"):
            if not ent or not is_org_name(ent) or org_key(ent) == org_key(firm) or re.match(r"parent compan|n/?a\b|none", ent, re.I):
                continue
            e = g.org(ent, None, None, F126)
            a, b, t = (f, e, "subcontract") if role == "Subcontractor" else (e, f, "family")
            if a and b and (live(g, a), live(g, b)) not in subs:
                subs.add((live(g, a), live(g, b)))
                g.edge(a, b, t, None, iso(d2), None, "San Francisco contract approval" if t == "subcontract" else "shareholder of 10% or more", F126, f"sf126:{filing}")
                s += 1
            continue
        first, last = re.sub(r"\(.*?\)", "", first or "").strip(), re.sub(r"\(.*?\)", "", last or "").strip()
        if len(clean(first)) < 2 or len(clean(last)) < 2 or is_org_name(f"{first} {last}") or not role:
            continue
        p = g.person(last, first, None, None, F126)
        if f and p and (live(g, f), live(g, p)) not in have:
            have.add((live(g, f), live(g, p)))
            g.edge(f, p, "employs", None, iso(d2), None, f"{ {'Board of Directors': 'director', 'Other Principal Officer': 'principal officer'}.get(role, role)}, San Francisco contract approval",
                   F126, f"sf126:{filing}")
            n += 1
    out["SF contractor officers"], out["SF subcontractors and owners"] = n, s

    # San Francisco officials' Form 700s: gifts, travel, outside income and businesses; spouses' lines and private clients left out
    off = officials_of(g)
    g.flush()
    held = {(live(g, b), round(a or 0)) for b, a in g.db.execute("SELECT dst, amount FROM edges WHERE type IN ('gift', 'income')").fetchall()}
    n = 0
    seen = set()
    for kind, filing, last, first, dept, pos, src, city, act, amt, rng, dt, what, filed in q(
            """SELECT kind, filing, last, first, dept, position, source, city, activity, amount, amount_range, date, what, filed
               FROM sf_interests WHERE kind <> 'stock' ORDER BY filed DESC"""):
        src = tidy(src)
        if not src or re.search(r"spouse|domestic partner", what or "", re.I) or (kind == "client" and not is_org_name(src)) \
                or re.search(r"\b(SALE OF|RESIDENCE|RENTAL|TENANTS?|PENSION|SOCIAL SECURITY)\b|^(INCOME|CLIENTS|RENT|SALARY)$", clean(src)):
            continue
        job = re.split(r",|--", pos or "")[0].strip()
        if ELECTED.search(clean(job)) and not re.search(r"DEPUTY|ASSISTANT|AIDE", clean(pos or "")):
            o = off.resolve(g, f"{first} {last}", f"{job}, San Francisco", F700)
        else:
            o = g.person(last, first, "SAN FRANCISCO", "CA", F700)
            g.set_detail(o, f"{job or 'filer'}, {dept} (San Francisco)" if dept else None)
        if not o:
            continue
        o = live(g, o)
        s_ = g.org(src, clean(city or "") or None, None, F700) if is_org_name(src) or kind not in ("gift", "travel") else None
        if not s_:
            lst, fst = split_name(src)
            s_ = g.person(lst, fst, clean(city or ""), None, F700) if fst else g.org(src, None, None, F700)
        key = (kind, o, s_, round(amt or 0) if kind in ("gift", "travel", "travel_income") else 0, iso(dt))
        if key in seen or (kind in ("gift", "travel", "travel_income") and (o, round(amt or 0)) in held):
            continue
        seen.add(key)
        note = "; ".join(x for x in (rng, act, what) if x)[:88] or None
        fil, d = f"sf700:{filing}", iso(dt) or iso(filed)
        if kind in ("gift", "travel"):
            g.edge(s_, o, "gift", amt, d, "Form 700 gift" if kind == "gift" else "Form 700 travel", note, F700, fil)
        elif kind == "business":
            g.edge(o, s_, "holds", amt, d, "business interest", note, F700, fil)
        else:
            g.edge(s_, o, "income", amt, d, "client of the filer's business" if kind == "client" else "Form 700 income", note, F700, fil)
        n += 1
    out["SF officials' gifts, travel, income"] = n

    depts = Depts(g)
    n = 0
    for v, dept, title, amt, dt, idn in q("SELECT vendor, dept, title, amount, awarded, id FROM la_awards WHERE sole AND vendor IS NOT NULL"):
        if GOV.search(v.upper()) and not PRIVATE.search(clean(v)):
            continue
        g.edge(depts.los((dept or "").upper()), g.org(v, None, None, "la:ramp"), "contracted", None, iso(dt), "City sole-source award",
               f"{'up to ' + dollars(amt) + '; ' if amt else ''}{title or ''}"[:88], "la:ramp", f"laramp:{idn}")
        n += 1
    out["LA sole-source awards"] = n
    n = 0
    housing = depts.los("LOS ANGELES HOUSING DEPARTMENT")
    paid_la = {live(g, b) for a, b in g.edges_of("city_paid") if live(g, a) == live(g, housing)}
    for proj, name, dev, loan, dt in q("SELECT project, name, developer, city_loan, funded FROM la_housing WHERE developer IS NOT NULL"):
        e = g.org(dev, None, None, "la:housing")
        if not e:
            continue
        g.edge(housing, e, "awarded", None if live(g, e) in paid_la else loan, iso(dt), "City housing loan",
               f"{name.title()}" + (f"; {dollars(loan)} loan" if live(g, e) in paid_la and loan else ""), "la:housing", f"lahd:{proj}")
        n += 1
    out["LA housing loans"] = n

    n = 0
    for who, title, payor, payee, city, amt, dt, purpose in q("SELECT official, agency, payor, payee, payee_city, amount, date, purpose FROM sf_behests"):
        o = off.resolve(g, who, f"{title}, San Francisco", ETH)
        pr = g.org(payor, None, None, ETH)
        pe = g.org(payee, clean(city or "") or None, None, ETH)
        g.edge(pr, pe, "behested", amt, iso(dt), "San Francisco city", f"at the request of {who}; {purpose or ''}".strip("; "), ETH, "sf803")
        g.edge(o, pe, "requested", amt, iso(dt), "San Francisco city", f"paid by {payor}", ETH, "sf803")
        g.edge(pr, o, "behest_payer", amt, iso(dt), "San Francisco city", f"paid to {payee}", ETH, "sf803")
        n += 1
    out["SF behested payments"] = n
    sf_city, oak_city = depts.sf_city, g.org("City of Oakland", "OAKLAND", "CA", "oak:pec")
    n = 0
    for src, cand, office, el, amt, dt in q("SELECT src, candidate, office, election, amount, date FROM public_funds WHERE amount > 0"):
        nm = " ".join(x.strip() for x in reversed(cand.split(","))) if cand.count(",") == 1 else cand
        o = off.resolve(g, nm, f"{office}, {'San Francisco' if src == 'sf' else 'Oakland'}", ETH if src == "sf" else "oak:pec")
        g.edge(sf_city if src == "sf" else oak_city, o, "public_match", amt, iso(dt), None, f"{office}, {iso(el)[:4] if el else ''}".strip(", "),
               ETH if src == "sf" else "oak:pec", f"{src}:public-funds")
        n += 1
    out["public campaign money"] = n
    boards = {"sf": g.entity("agency", "sf:ETH", "Ethics Commission (San Francisco)", "SAN FRANCISCO", "CA", source=ETH),
              "oak": g.entity("agency", "oak:PEC", "Public Ethics Commission (Oakland)", "OAKLAND", "CA", source="oak:pec")}
    n = 0
    for src, case, dt, who, rank, amt, area, viol in q("SELECT src, case_no, date, respondent, rank, amount, area, violation FROM city_fines"):
        k = org_key(who)
        e = off.find(who) or g.ids.get(("org", k)) or g.org_alias.get(k)
        e = live(g, e) if e else None
        if not e:
            if is_org_name(who) or len(who.split()) > 3:
                e = g.org(who, None, None, ETH)
            else:
                lst, fst = split_name(who)
                e = g.person(lst, fst, "SAN FRANCISCO" if src == "sf" else "OAKLAND", "CA", ETH) if fst else None
        g.edge(boards.get(src), e, "fined", amt if rank == 1 else None, iso(dt), area, (viol or "")[:200] or None,
               ETH if src == "sf" else "oak:pec", f"{src}case:{case}")
        n += 1
    out["city ethics fines"] = n
    n = 0
    for filing, dt, who, payee, city, st, what, matter, amt in q("SELECT filing, date, spender, payee, city, st, what, matter, amount FROM sf_lobby_spend"):
        g.edge(g.org(who, None, None, ETH), g.org(payee, clean(city or "") or None, st, ETH), "paid", amt, iso(dt), "Influence: San Francisco",
               f"{what or ''}: {matter or ''}"[:88], ETH, "sf:expenditure-lobbying")
        n += 1
    out["SF expenditure lobbying"] = n
    n = 0
    for ent, city, st, officer, title, dt in q("SELECT entity, city, st, officer, title, reached FROM sf_entities WHERE officer IS NOT NULL"):
        lst, fst = split_name(officer)
        if fst and not is_org_name(officer):
            f, p = g.org(ent, clean(city or "") or None, st, ETH), g.person(lst, fst, clean(city or ""), st, ETH)
            if f and p and (live(g, f), live(g, p)) not in have:
                have.add((live(g, f), live(g, p)))
                g.edge(f, p, "employs", None, iso(dt), None, f"{(title or 'principal officer').lower()}, San Francisco donor disclosure", ETH, "sf124")
                n += 1
    for cons, client, amt, d2, what in q("SELECT consultant, client, amount, d2, what FROM sf_consultants WHERE client IS NOT NULL"):
        g.edge(g.org(client, None, None, ETH), g.org(cons, None, None, ETH), "paid", None, iso(d2), "Campaign consultant registration",
               f"{dollars(amt)} reported; {what or ''}"[:88] if amt else what, ETH, "sf:consultants")
        n += 1
    out["SF donor officers and consultants"] = n
    con.close()
    for k, v in out.items():
        log(f"  {k}: {v:,}" if isinstance(v, int) else f"  {k}: {v}")


# department names the match to FI$Cal's units misses
UNITS = {"Commission on Peace Officer Standards & Training": "8120", "California Highway Patrol": "2720", "California Energy Commission": "3360",
         "Health & Human Services Agency": "0530", "Department of Forestry & Fire Protection": "3540", "Department of Forestry and Fire Protection": "3540",
         "Governor's Office of Business and Economic Development (GO-Biz)": "0509", "Government Operations Agency": "0511",
         "Children & Families Commission": "4250", "Office of Energy Infrastructure Safety": "3355", "California Science Center": "3100",
         "Exposition Park Management": "3100", "Business, Consumer Services, & Housing Agency": "0515",
         "Military Department, Office of the Adjutant General": "8940", "State Controller's Office": "0840", "State Treasurer": "0950",
         "California State Transportation Agency": "0521", "Financial Information System for California": "8880",
         "Department of Health Care Access and Information": "4140", "California Commission on Teacher Credentialing": "6360",
         "State Water Resources Control Board": "3940"}


def load_state(g, path, log=print):
    con = duckdb.connect(path, read_only=True)
    units = {r[3][3:]: r[2] for r in g.rows if r and r[1] == "agency" and (r[3] or "").startswith("ca:") and r[0] not in g.remap}

    def dept(name):
        bu = UNITS.get(name) or match_unit(name, units)
        e = g.ids.get(("agency", f"ca:{bu}")) if bu else None
        return live(g, e) if e else g.entity("agency", f"ca:x:{clean(name)}", name, None, "CA", detail="California state department", source="dgs:nobid")
    n = tot = 0
    for no, dt, dp, payee, value, original, what in con.execute(
            """SELECT no, approved, dept, payee, value, original, what FROM nobid
               WHERE superseded_by IS NULL AND payee IS NOT NULL""").fetchall():
        name = re.sub(r"\s*,?\s*\bd\.?b\.?a\.?:?\s.*$", "", payee, flags=re.I)
        grew = f"; first approved at {dollars(original)}" if original and value and value > original * 1.05 else ""
        g.edge(dept(dp), g.org(name, None, None, "dgs:nobid"), "contracted", value, iso(dt), "State contract without bidding",
               f"up to {dollars(value or 0)}{grew}; {what or ''}"[:88], "dgs:nobid", f"nobid:{no}")
        n += 1
        tot += value or 0
    s = 0
    for yr, prime, sub, paid, camp, no in con.execute(
            "SELECT yr, prime, supplier, paid, campaign, contract FROM outreach WHERE role = 'SUB' AND prime IS NOT NULL").fetchall():
        g.edge(g.org(prime, None, None, "dgs:outreach"), g.org(sub, None, None, "dgs:outreach"), "subcontract", None, f"{yr}-06-30", None,
               f"{dollars(paid) + ' on ' if paid else ''}{camp or 'state outreach work'}"[:88], "dgs:outreach", f"outreach:{yr}:{no}")
        s += 1
    log(f"  no-bid state contracts: {n:,}, ${tot:,.0f}; outreach subcontractors: {s:,}")
    con.close()
