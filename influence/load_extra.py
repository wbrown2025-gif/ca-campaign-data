"""Loaders for sources outside CAL-ACCESS: FPPC behested payments, bills and votes, nonprofits."""
import json
import re

from .load_calaccess import Officials, bill_entity, rows
from .normalize import clean

B = "fppc:behested"


def officials_of(g):
    if not hasattr(g, "officials"):
        g.officials = Officials()
    return g.officials


def load_behested(g, path, log=print):
    """Form 803: a company or person pays a charity, government program or event at an official's request.

    Three edges per payment so every pair is linked: payer -> payee (behested), official -> payee
    (requested), payer -> official (behest_payer).
    """
    import pandas as pd
    df = pd.read_excel(path)
    off = officials_of(g)
    n = 0
    for r in df.itertuples(index=False):
        amt = float(r.amount) if pd.notna(r.amount) else None
        dt = str(r.DateOFPayment)[:10] if pd.notna(r.DateOFPayment) else None
        o = off.resolve(g, str(r.Official), f"{r.OfficialType}" if pd.notna(r.OfficialType) else None, B)
        payer = g.org(str(r.payor), str(r.payorcity).upper() if pd.notna(r.payorcity) else None, None, B) if pd.notna(r.payor) else None
        payee = g.org(str(r.payee), str(r.payeecity).upper() if pd.notna(r.payeecity) else None,
                      r.payeestate if pd.notna(r.payeestate) else None, B) if pd.notna(r.payee) else None
        purpose = r.LgcPurpose if pd.notna(r.LgcPurpose) else None
        desc = str(r.description)[:300] if pd.notna(r.description) else None
        g.edge(payer, payee, "behested", amt, dt, purpose, f"at the request of {r.Official}; {desc or ''}".strip("; "), B)
        g.edge(o, payee, "requested", amt, dt, purpose, f"paid by {r.payor}", B)
        g.edge(payer, o, "behest_payer", amt, dt, purpose, f"paid to {r.payee}", B)
        n += 1
    log(f"  behested payments: {n:,}")


GENERIC_ROLE = ("Senator", "Assembly Member", "candidate (IE target)")


def load_bills(g, path, log=print):
    """Bills (title, author, status) and roll-call votes from the stage built by stage_bills.py."""
    import duckdb
    con = duckdb.connect(path, read_only=True)
    off = officials_of(g)
    L = "leginfo"
    ents = {}
    for session, kind, num, title, status, author, house in rows(con, 
            "SELECT session, kind, num, title, status, author, house FROM bills"):
        e = bill_entity(g, session, kind, num)
        g.rows[e - 1][2] = f"{kind} {num} ({session}-{str(session + 1)[2:]}): {title or ''}".strip(": ")[:200]
        g.rows[e - 1][7] = status or g.rows[e - 1][7]
        ents[(session, kind, num)] = e
    log(f"  bills: {len(ents):,}")
    legis = {}
    seat = {}
    seats = g.__dict__.setdefault("seats", {})  # entity -> (session, label) from the roll-call roster
    for name, house, session, full, party, dist in rows(con, """SELECT DISTINCT name, house, session, full_name, party, district
                                                           FROM legislators ORDER BY session"""):
        e = legis[(name, house, session)] = off.resolve(g, full or name, "Senator" if house == "S" else "Assembly Member", L)
        num = "".join(ch for ch in (dist or "") if ch.isdigit()).lstrip("0")
        if e and num:
            pty = {"DEM": "Democratic", "REP": "Republican"}.get((party or "").upper(), (party or "").title())
            seat[e] = f"{pty} | State {'Senate' if house == 'S' else 'Assembly'} {num}".strip(" |")
            seats[e] = (session, seat[e])
    # The roll-call roster is the authority on a sitting lawmaker's seat: the race list in the nightly file
    # numbers some Assembly contests rather than districts. Statewide offices someone ran for are kept.
    for e, label in seat.items():
        cur = g.rows[e - 1][7]
        if not cur or cur.startswith(GENERIC_ROLE) or "State Assembly" in cur or "State Senate" in cur:
            g.rows[e - 1][7] = label
    for session, kind, num, author, house in rows(con, 
            "SELECT session, kind, num, author_name, house FROM authors WHERE author_name IS NOT NULL"):
        o = legis.get((author, house, session)) or off.resolve(g, author, None, L)
        g.edge(o, ents.get((session, kind, num)), "authored", None, None, None, None, L)
    n = 0
    for session, kind, num, name, house, code, dt, motion in rows(con, 
            "SELECT session, kind, num, name, house, vote_code, CAST(vote_date AS VARCHAR), motion FROM votes"):
        o = legis.get((name, house, session))
        b = ents.get((session, kind, num))
        if o and b:
            t = {"AYE": "voted_yes", "NOE": "voted_no"}.get(code)
            if t:
                g.edge(o, b, t, None, dt, None, (motion or "")[:200] or None, L)
                n += 1
    log(f"  votes: {n:,}")
    con.close()


def load_nonprofits(g, path, log=print):
    """IRS 990 facts for nonprofits already in the graph: EIN, revenue, officers, grants made, related orgs."""
    from .normalize import org_key
    data = [r for r in json.load(open(path)) if r.get("norm") != "__misses__"]
    N = "irs990"
    n = 0
    for rec in data:
        e = g.ids.get(("org", rec["norm"])) or g.org_alias.get(rec["norm"])
        if not e:
            continue
        while e in g.remap:
            e = g.remap[e]
        r = g.rows[e - 1]
        sub = rec.get("kind") or {3: "501(c)(3) charity", 4: "501(c)(4) social welfare", 5: "501(c)(5) labor", 6: "501(c)(6) trade group"}.get(rec.get("subsection"), "nonprofit")
        rev = f", revenue ${rec['revenue']:,.0f} ({rec.get('year') or ''})" if rec.get("revenue") else ""
        r[7] = f"{sub}, EIN {rec['ein']}{rev}"
        r[6] = r[6] or rec["ein"]
        city = (rec.get("city") or "").upper()
        yr = f"{rec.get('year')}-12-31" if rec.get("year") else None
        for p in rec.get("officers", []):
            nm = re.sub(r"\s+", " ", p["name"]).strip()
            parts = nm.replace(",", " ").split()
            if len(parts) < 2:
                continue
            first, last = parts[0], parts[-1]
            if last.upper() in ("JR", "SR", "II", "III", "MD", "PHD", "ESQ") and len(parts) > 2:
                last = parts[-2]
            pe = g.person(last, first, city, None, N)
            g.edge(e, pe, "employs", p.get("comp") or None, yr, "990 officer or key employee", p.get("title"), N, rec.get("object_id"))
            n += 1
        for gr in rec.get("grants", []):
            dst = g.org(gr["name"], (gr.get("city") or "").upper() or None, None, N)
            g.edge(e, dst, "grant", gr["amount"], yr, "990 Schedule I grant", gr.get("purpose"), N, rec.get("object_id"))
        for c in rec.get("contractors", []):
            nm = (c.get("name") or "").strip()
            if nm and c.get("amount"):
                dst = g.org(nm, (c.get("city") or "").upper() or None, None, N)
                g.edge(e, dst, "paid", c["amount"], yr, "990 contractor", (c.get("services") or "")[:200] or None, N, rec.get("object_id"))
        for rel in rec.get("related", []):
            dst = g.org(rel["name"], None, None, N)
            g.edge(e, dst, "related", None, yr, "990 Schedule R related organization", rel.get("relation"), N, rec.get("object_id"))
    log(f"  nonprofits enriched: {len(data):,}; officers linked: {n:,}")


def load_positions(g, path, log=print):
    """Support and opposition registered in the Legislature's bill analyses: org -> bill edges."""
    import duckdb
    from .load_calaccess import bill_entity
    con = duckdb.connect(path, read_only=True)
    L = "leginfo:analyses"
    n = 0
    # latest analysis wins for each group and bill; a sponsor flag anywhere sticks
    for session, kind, num, org, pos, sponsor, dt, cmte in con.execute("""
            SELECT session, kind, num, org, arg_max(position, coalesce(analysis_date, DATE '1900-01-01')), bool_or(sponsor),
                   CAST(max(analysis_date) AS VARCHAR), arg_max(committee, coalesce(analysis_date, DATE '1900-01-01'))
            FROM positions GROUP BY 1,2,3,4""").fetchall():
        t = "supported" if (pos or "").startswith("support") else "opposed" if (pos or "").startswith("oppose") else None
        if not t:
            continue
        b = bill_entity(g, session, kind, num)
        o = g.org(org, None, None, L)
        note = "; ".join(x for x in ("sponsor" if sponsor else None,
                                      {"support_if_amended": "support if amended", "oppose_unless_amended": "oppose unless amended"}.get(pos),
                                      cmte) if x)
        g.edge(o, b, t, None, dt, "bill analysis", note or None, L)
        n += 1
    log(f"  bill positions: {n:,}")
