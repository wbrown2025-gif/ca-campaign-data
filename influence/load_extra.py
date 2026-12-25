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


HONORIFIC = {"MR", "MRS", "MS", "MISS", "MX", "DR", "REV", "HON", "PROF", "SIR", "THE", "FR", "SR.", "DR."}
SUFFIX = {"JR", "SR", "II", "III", "IV", "MD", "PHD", "ESQ", "CPA", "DDS", "RN", "JD", "MBA", "DO", "CFRE", "EDD"}
NOT_A_NAME = re.compile(r"^(NONE|N/?A|SEE .*|VARIOUS|NOT APPLICABLE|TOTALS?|.*SCHEDULE O.*|.*STATEMENT.*)$", re.I)
SCHED_R = {"A": "interest, annuities, royalties or rent from it", "B": "gifts, grants or capital it gave",
           "C": "gifts, grants or capital it received", "D": "loans or guarantees it made", "E": "loans or guarantees it got",
           "F": "dividends from it", "G": "assets sold to it", "H": "assets bought from it", "I": "assets exchanged",
           "J": "facilities or equipment leased to it", "K": "facilities or equipment leased from it",
           "L": "services or fundraising done for it", "M": "services or fundraising done by it",
           "N": "shared facilities, equipment or mailing lists", "O": "shared paid staff",
           "P": "expenses reimbursed to it", "Q": "expenses reimbursed by it", "R": "other cash or property given to it",
           "S": "other cash or property received from it"}


def person_name(nm):
    """'JOHN A SMITH JR', 'Smith, John' or 'DR JANE DOE' -> (last, first); None when it does not look like a person."""
    nm = re.sub(r"\s+", " ", nm or "").strip()
    if not nm or NOT_A_NAME.match(nm) or re.search(r"\d|&|/", nm):
        return None
    if "," in nm:
        last, _, rest = nm.partition(",")
        toks = [t for t in rest.replace(".", " ").split() if t.upper() not in HONORIFIC | SUFFIX]
        last = " ".join(t for t in last.split() if t.upper() not in SUFFIX)
        return (last, toks[0]) if toks and last else None
    toks = [t for t in nm.replace(".", " ").split() if t.upper() not in HONORIFIC]
    while len(toks) > 2 and toks[-1].upper() in SUFFIX:
        toks.pop()
    if len(toks) < 2 or len(toks) > 5:
        return None
    return toks[-1], toks[0]


# words that mark a business (not LAW or CHURCH alone: both are common surnames, as in Steven Law)
BUSINESS = re.compile(r"\b(CONSULTING|CONSULTANTS?|STRATEGIES|STRATEGY|ADVISORS?|ADVISORY|PLLC|PC|PA|LAW FIRM|LEGAL|FIRM|"
                      r"OFFICES?|MEDIA|COMMUNICATIONS|MARKETING|PUBLIC RELATIONS|DESIGN|STUDIOS?|PROPERTIES|PROPERTY|"
                      r"REALTY|REAL ESTATE|INVESTMENTS?|DEVELOPMENT|CONSTRUCTION|CONTRACTORS?|INSURANCE|AGENCY|"
                      r"ACCOUNTING|ACCOUNTANCY|CPAS|PARTNERS|SOLUTIONS|PRODUCTIONS|PRINTING|STAFFING|TECHNOLOGY|"
                      r"HOSPITAL|MEDICAL|CLINIC|SCHOOL|UNIVERSITY|COLLEGE|CHURCH OF|MINISTRIES|ACADEMY|ESTATE|ESTATES)\b")


def is_org_name(nm):
    from .load_527 import ORGISH
    c = clean(nm or "")
    return bool(ORGISH.search(c) or BUSINESS.search(c)) or len((nm or "").split()) > 5


def nonprofit_nodes(g, data):
    """(record, its node) for each record that matches an organization already in the graph."""
    out = []
    for rec in data:
        e = g.ids.get(("org", rec["norm"])) or g.org_alias.get(rec["norm"])
        if not e:
            continue
        while e in g.remap:
            e = g.remap[e]
        out.append((rec, e))
    return out


def filing_date(rec):
    pe = rec.get("period_end") or ""
    if re.match(r"\d{4}-\d{2}-\d{2}$", pe):
        return pe
    return f"{rec.get('year')}-12-31" if rec.get("year") else None


def telling(key):
    """The words of an organization key that say which one it is."""
    return {t for t in key.split() if len(t) >= 4} - {"FOUNDATION", "CENTER", "HEALTH", "SERVICES", "CALIFORNIA",
                                                      "AMERICAN", "NATIONAL", "ASSOCIATION", "COMMUNITY", "UNITED"}


class EinBook:
    """EIN -> node, for groups that report each other by EIN on their 990 schedules."""
    def __init__(self, g, path, data=()):
        from .load_revoked import graph_eins
        from .normalize import org_key
        self.g = g
        self.map = {e: set(v) for e, v in graph_eins(g, path)[0].items()}
        self.official = {}  # EIN -> the filer's own name, for records kept under that name
        for rec in data:
            ein = self.ok(str(rec.get("ein") or "").zfill(9))
            if ein and rec.get("name") and org_key(rec["name"]) == rec["norm"]:
                self.official.setdefault(ein, rec["name"])

    @staticmethod
    def ok(ein):
        ein = re.sub(r"\D", "", ein or "")
        return ein if len(ein) == 9 and ein not in ("000000000", "999999999") else None

    def find(self, ein, name):
        from .load_revoked import live
        from .normalize import org_key
        ein = self.ok(ein)
        nodes = {live(self.g, n) for n in self.map.get(ein, ())} if ein else set()
        if not nodes:
            return None
        if len(nodes) > 1:
            k = org_key(name or "")
            same = [n for n in nodes if self.g.rows[n - 1][3] == k]
            return min(same or nodes)
        return next(iter(nodes))

    def org(self, name, city, state, ein, source):
        """The node for a group another group reported: by EIN when a node carries it, otherwise by name. A new node
        made here notes the EIN the filer gave."""
        from .normalize import org_key
        n = self.find(ein, name)
        if n:
            return n
        k = org_key(name or "")
        if not k:
            return None
        e = self.ok(ein)
        # "SAINT ALPHONSUS REGIONAL MEDI" with the hospital's EIN is the hospital: its own 990 is found by its full name
        own = self.official.get(e)
        if own and org_key(own) != k and telling(k) & telling(org_key(own)):
            n = self.g.org(own, (city or "").upper() or None, state, source)
            self.g.alias[(n, name.strip(), source)] += 1
            self.map.setdefault(e, set()).add(n)
            return n
        existed = ("org", k) in self.g.ids or k in self.g.org_alias
        n = self.g.org(name, (city or "").upper() or None, state, source)
        if n and e and not existed:
            self.g.set_detail(n, f"EIN {e}, as listed on another group's IRS 990")
            self.map.setdefault(e, set()).add(n)
        return n


def load_nonprofits(g, path, log=print):
    """IRS 990 facts for nonprofits in the graph (EIN, revenue, officers, grants made, contractors) and the schedules
    that tie a group to others (related organizations, political organizations, insiders, fundraisers). Runs after
    every other source, the 527 groups included, so a Schedule C payment finds its political organization by EIN.
    In rounds: a group with its own record that is first named on another group's 990 (a grantee, a related group)
    gets its facts in the next round. influence.nonprofits_bulk reads groups at most one step from the rest of the
    map, so the rounds stop there."""
    data = [r for r in json.load(open(path)) if r.get("norm") != "__misses__"]
    book = EinBook(g, path, data)
    n = ng = 0
    cnt = dict(related=0, transfers=0, pol=0, insiders=0, fundraisers=0)
    done = set()
    for rnd in range(4):
        todo = [(rec, e) for rec, e in nonprofit_nodes(g, data) if rec["norm"] not in done]
        if not todo:
            break
        for rec, e in todo:
            done.add(rec["norm"])
            n, ng = load_one_nonprofit(g, book, rec, e, n, ng)
        for rec, e in todo:
            nonprofit_ties(g, book, rec, e, cnt)
        log(f"  nonprofits, round {rnd + 1}: {len(todo):,} groups")
    log(f"  nonprofits enriched: {len(done):,} of {len(data):,}; officers linked: {n:,}; grants: {ng:,}")
    log("  990 ties: " + ", ".join(f"{k} {v:,}" for k, v in cnt.items()))


def load_one_nonprofit(g, book, rec, e, n, ng):
    """One group's 990 facts, officers, grants and contractors; returns the running officer and grant counts."""
    N = "irs990"
    r = g.rows[e - 1]
    sub = rec.get("kind") or {3: "501(c)(3) charity", 4: "501(c)(4) social welfare", 5: "501(c)(5) labor", 6: "501(c)(6) trade group"}.get(rec.get("subsection"), "nonprofit")
    rev = f", revenue ${rec['revenue']:,.0f} ({rec.get('year') or ''})" if rec.get("revenue") else ""
    r[7] = f"{sub}, EIN {rec['ein']}{rev}"
    r[6] = r[6] or rec["ein"]
    if book.ok(rec.get("ein")):
        book.map.setdefault(book.ok(rec["ein"]), set()).add(e)
    city = (rec.get("city") or "").upper()
    yr = filing_date(rec)
    fid = rec.get("object_id")
    for p in rec.get("officers", [])[:60]:
        pn = person_name(p["name"])
        if not pn or is_org_name(p["name"]):
            continue
        pe = g.person(pn[0], pn[1], city, None, N)
        roles = {"d": "director", "o": "officer", "k": "key employee", "h": "highly paid employee", "f": "former"}
        role = ", ".join(roles[c] for c in (p.get("roles") or "") if c in roles)
        note = "; ".join(x for x in (p.get("title"), role,
                                     f"${p['rel_comp']:,.0f} of the pay came from related organizations" if p.get("rel_comp") else None) if x)
        g.edge(e, pe, "employs", p.get("comp") or None, yr, "990 officer or key employee", note or None, N, fid)
        n += 1
    grants = rec.get("grants", [])
    for i, gr in enumerate(grants):
        dst = book.find(gr.get("ein"), gr["name"])
        if not dst and not (i < 150 or gr.get("state") == "CA" or (gr.get("amount") or 0) >= 100_000):
            continue
        dst = dst or book.org(gr["name"], gr.get("city"), gr.get("state"), gr.get("ein"), N)
        g.edge(e, dst, "grant", gr["amount"], yr, "990 Schedule I grant", gr.get("purpose"), N, fid)
        ng += 1
    for c in rec.get("contractors", []):
        nm = (c.get("name") or "").strip()
        if nm and c.get("amount") and not NOT_A_NAME.match(nm):
            dst = g.org(nm, (c.get("city") or "").upper() or None, None, N)
            g.edge(e, dst, "paid", c["amount"], yr, "990 contractor", (c.get("services") or "")[:200] or None, N, fid)
    return n, ng


def code_label(code):
    c = re.sub(r"[^0-9A-Z]", "", (code or "").upper())
    m = re.match(r"501C(\d+)", c)
    if m:
        return f"501(c)({m.group(1)})"
    return {"527": "527 political organization", "501A": "501(a)", "4947A1": "charitable trust"}.get(c, code or "")


def nonprofit_ties(g, book, rec, e, cnt):
    """One group's 990 schedules that tie it to others, as links: related organizations and the money moving
    between them (Schedule R), political organizations it paid (Schedule C Part I-C), deals with its own insiders
    (Schedule L) and professional fundraisers (Schedule G). cnt counts the links made, by kind."""
    from .normalize import org_key
    N = "irs990"
    yr = filing_date(rec)
    fid = rec.get("object_id")
    city = (rec.get("city") or "").upper()
    me = org_key(rec.get("name") or "")
    # ---- Schedule R
    tx = {}
    for t in rec.get("related_tx", []):
        tx.setdefault(org_key(t["name"]), []).append(t)
    seen = set()
    rels = rec.get("related", [])
    # A big family (housing or hospital groups) has each member list every sibling: past 100, link only the groups
    # it controls, its own parents, political groups and the ones money moved with (the card still lists them).
    parents = {org_key(x["controller"]) for x in rels if x.get("controller")} if len(rels) > 100 else set()
    for rel in rels:
        k = org_key(rel["name"])
        if k == me:
            continue
        if len(rels) > 100 and not ((rel.get("control") or "").lower() in ("true", "1", "x") or k in tx or k in parents
                                    or (rel.get("code") or "").replace(" ", "").upper().startswith("527")):
            continue
        dst = book.org(rel["name"], rel.get("city"), rel.get("state"), rel.get("ein"), N)
        if not dst or dst == e:
            continue
        kind = rel.get("kind")
        if kind == "exempt":
            what = f"related tax-exempt group, {code_label(rel.get('code'))}".rstrip(", ")
        elif kind == "disregarded":
            what = "an entity it wholly owns (disregarded for tax)"
        else:
            what = f"related {(rel.get('entity') or ('partnership' if kind == 'partnership' else 'taxable corporation or trust')).lower()}"
            if rel.get("pct"):
                what += f", {rel['pct']:g}% share"
        ctl = rel.get("controller")
        if (rel.get("control") or "").lower() in ("true", "1", "x"):
            what += "; this group controls it"
        elif ctl and org_key(ctl) != org_key(rel["name"]):
            what += f"; controlled by {ctl}"
        if rel.get("activity"):
            what += f"; {rel['activity'].strip().lower()}"
        moves = tx.pop(org_key(rel["name"]), [])
        money = {}
        for t in moves:
            money[t["code"]] = money.get(t["code"], 0) + (t.get("amount") or 0)
        if money:
            what += "; " + ", ".join(f"{SCHED_R.get(c, c)} ${v:,.0f}" for c, v in sorted(money.items(), key=lambda x: -x[1]))
        if (dst, what) in seen:
            continue
        seen.add((dst, what))
        g.edge(e, dst, "related", None, yr, "990 Schedule R related organization", what[:400], N, fid)
        cnt["related"] += 1
        for c, v in money.items():
            if v and c in ("B", "R"):
                g.edge(e, dst, "grant", v, yr, "990 Schedule R transfer to a related organization", SCHED_R[c], N, fid)
                cnt["transfers"] += 1
            elif v and c in ("C", "S"):
                g.edge(dst, e, "grant", v, yr, "990 Schedule R transfer from a related organization", SCHED_R[c], N, fid)
                cnt["transfers"] += 1
    for k, moves in tx.items():          # money moving to related groups not listed in Part II-IV under that name
        nm = moves[0]["name"]
        dst = book.org(nm, None, None, None, N)
        if not dst or dst == e:
            continue
        for t in moves:
            c, v = t["code"], t.get("amount") or 0
            if v and c in ("B", "R"):
                g.edge(e, dst, "grant", v, yr, "990 Schedule R transfer to a related organization", SCHED_R[c], N, fid)
                cnt["transfers"] += 1
            elif v and c in ("C", "S"):
                g.edge(dst, e, "grant", v, yr, "990 Schedule R transfer from a related organization", SCHED_R[c], N, fid)
                cnt["transfers"] += 1
    # ---- Schedule C Part I-C: payments to political organizations
    for p in rec.get("pol527", []):
        amt = (p.get("paid") or 0) + (p.get("passed") or 0)
        dst = book.org(p["name"], p.get("city"), p.get("state"), p.get("ein"), N)
        if not dst or dst == e:
            continue
        bits = []
        if p.get("paid"):
            bits.append(f"${p['paid']:,.0f} from its own funds")
        if p.get("passed"):
            bits.append(f"${p['passed']:,.0f} in contributions it collected and passed along")
        where = ", ".join(x for x in (p.get("city"), p.get("state")) if x)
        note = "; ".join(x for x in ("; ".join(bits), f"EIN {p['ein']}" if p.get("ein") else None, where or None) if x)
        g.edge(e, dst, "paid_527", amt or None, yr, "990 Schedule C payment to a political organization", note or None, N, fid)
        cnt["pol"] += 1
    # ---- Schedule L: deals with its own insiders
    labels = {"business": "990 Schedule L business deal with an insider", "loan": "990 Schedule L loan with an insider",
              "grant": "990 Schedule L grant or help to an insider", "excess benefit": "990 Schedule L excess benefit transaction"}
    for it in rec.get("insiders", []):
        nm = (it.get("name") or "").strip()
        if not nm or NOT_A_NAME.match(nm):
            continue
        pn = None if is_org_name(nm) else person_name(nm)
        dst = g.person(pn[0], pn[1], city, None, N) if pn else book.org(nm, None, None, None, N)
        if not dst or dst == e:
            continue
        bits = [it.get("rel"), it.get("desc")]
        if it["kind"] == "loan":
            bits.append("loan from the group" if it.get("from_org") else "loan to the group" if it.get("to_org") else None)
            if it.get("balance"):
                bits.append(f"${it['balance']:,.0f} still owed")
            if it.get("default"):
                bits.append("in default")
            if it.get("approved") is False:
                bits.append("not approved by the board")
            if it.get("written") is False:
                bits.append("no written agreement")
        if it["kind"] == "business" and it.get("share"):
            bits.append("shares the group's revenue")
        if it["kind"] == "excess benefit":
            bits.append("corrected" if it.get("corrected") else "not reported as corrected" if it.get("corrected") is False else None)
        if it["kind"] == "grant" and it.get("purpose"):
            bits.append(it["purpose"])
        kept = []
        for b in bits:       # 'See Part V' and repeats say nothing
            b = re.sub(r"\s+", " ", b or "").strip()
            if b and not re.match(r"^(SEE|REFER TO)\b|^N/?A$", b, re.I) and b.lower() not in (k.lower() for k in kept):
                kept.append(b)
        note = "; ".join(kept)[:500]
        g.edge(e, dst, "insider_deal", it.get("amount") or None, yr, labels[it["kind"]], note or None, N, fid)
        cnt["insiders"] += 1
    # ---- Schedule G: professional fundraisers
    for f in rec.get("fundraisers", []):
        nm = (f.get("name") or "").strip()
        if not nm or NOT_A_NAME.match(nm):
            continue
        dst = book.org(nm, f.get("city"), f.get("state"), None, N)
        if not dst or dst == e:
            continue
        note = (f"{(f.get('activity') or 'fundraising').strip().lower()}: raised ${f.get('gross') or 0:,.0f}, the fundraiser "
                f"kept ${f.get('kept') or 0:,.0f}, the group got ${f.get('net') or 0:,.0f}"
                + ("; the fundraiser held the money" if f.get("custody") else ""))
        g.edge(e, dst, "paid", f.get("kept") or None, yr, "990 professional fundraiser", note[:300], N, fid)
        cnt["fundraisers"] += 1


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
