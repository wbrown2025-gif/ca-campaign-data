"""Federal money from the FEC (stage with influence.stage_fec).

Adds to the graph:
  * Californians' contributions to federal committees (fed_gave). People already in the graph
    (state donors, lobbyists, officials) keep every federal gift of $200+ in total; people new to
    the graph come in only when they gave $5,000+ federally, so the web gains the big federal
    donors without a million one-off names.
  * Federal committees, with what kind they are, and the company, union or trade group that
    sponsors a PAC (sponsors).
  * California candidates for Congress, joined to the same person's state record when the name
    matches a state candidate or official, and the committees they control.
  * PAC contributions and independent expenditures involving California candidates or
    California-based committees.
"""
from collections import Counter, defaultdict

import duckdb

from .normalize import clean, employer_key, org_key, person_key

S = "fec"
TITLES = {"MR", "MRS", "MS", "MISS", "DR", "HON", "REV", "PROF", "SIR", "HONORABLE", "MX"}
SUFFIX = {"JR", "SR", "II", "III", "IV", "MD", "PHD", "ESQ", "DDS", "CPA", "DO", "RN", "JD"}
CMTE_TP = {"H": "House campaign committee", "S": "Senate campaign committee", "P": "presidential campaign committee",
           "X": "party committee", "Y": "party committee", "Z": "national party non-federal account",
           "N": "PAC", "Q": "PAC", "O": "super PAC (independent spending only)",
           "U": "single-candidate super PAC", "V": "hybrid PAC", "W": "hybrid PAC",
           "I": "independent spender", "D": "delegate committee", "E": "electioneering communicator",
           "C": "communication cost filer"}
ORG_TP = {"C": "corporate", "L": "labor union", "M": "membership group", "T": "trade association",
          "V": "cooperative", "W": "corporation without stock"}
DSGN = {"D": "leadership PAC", "J": "joint fundraising committee", "B": "lobbyist's PAC"}
PARTY = {"DEM": "D", "REP": "R", "LIB": "L", "GRE": "G", "IND": "I", "NPA": "NPP", "NNE": "", "UNK": ""}
PAC_KIND = {"24K": ("fed_gave", "PAC contribution"), "24Z": ("fed_gave", "in-kind contribution"),
            "24C": ("fed_gave", "coordinated party spending"),
            "24E": ("ie_support", "federal independent expenditure"),
            "24F": ("ie_support", "member communication"),
            "24A": ("ie_oppose", "federal independent expenditure"),
            "24N": ("ie_oppose", "member communication")}
NOT_SPONSORS = {"", "NONE", "NA", "N A", "NOT APPLICABLE", "N/A", "SELF", "CANDIDATE", "UNKNOWN"}


def split_name(n):
    """'PADILLA, ALEX MR.' -> ('PADILLA', 'ALEX')."""
    n = (n or "").replace(".", " ").strip()
    if "," in n:
        last, rest = n.split(",", 1)
    else:
        p = n.split()
        last, rest = (p[-1], " ".join(p[:-1])) if p else ("", "")
    first = [t for t in clean(rest).split() if t not in TITLES and t not in SUFFIX]
    last = [t for t in clean(last).split() if t not in TITLES and t not in SUFFIX]
    return " ".join(last), (first[0] if first else "")


def iso(d):
    return str(d)[:10] if d else None


def load_fec(g, path, known_min=200, new_min=5000, log=print, more=None):
    """more: federal2.duckdb (influence.stage_federal2), donors outside California and money between committees."""
    con = duckdb.connect(path, read_only=True)
    gifts = "(SELECT *, 'CA' AS st FROM gifts)"
    if more:
        con.execute(f"ATTACH '{more}' AS m (READ_ONLY)")
        gifts = """(SELECT name, city, entity_tp, cmte_id, total, n, first_dt, last_dt, employer, occupation, via_conduit, image_num, 'CA' AS st FROM gifts
                    UNION ALL SELECT name, city, entity_tp, cmte_id, total, n, first_dt, last_dt, employer, occupation,
                                     via_conduit, image_num, st FROM m.donors_in WHERE NOT in_transfers)"""
    if not hasattr(g, "officials"):
        from .load_calaccess import Officials
        g.officials = Officials()
    off = g.officials

    cm = {r[0]: r for r in con.execute(
        "SELECT cmte_id, cmte_nm, city, st, dsgn, tp, pty, org_tp, connected_org, cand_id FROM cm").fetchall()}
    cn = {r[0]: r for r in con.execute(
        "SELECT cand_id, cand_name, pty, election_yr, office_st, office, district, pcc, city FROM cn").fetchall()}

    cand_ent, linked = {}, 0

    def candidate(cid):
        """California candidates for Congress only; others are reached through their committees."""
        nonlocal linked
        if cid in cand_ent:
            return cand_ent[cid]
        r = cn.get(cid)
        e = None
        if r and r[4] == "CA" and r[5] in ("H", "S"):
            _, name, pty, yr, st, office, dist, pcc, city = r
            last, first = split_name(name)
            seat = f"U.S. House, CA-{int(dist)}" if office == "H" and (dist or "").isdigit() and int(dist) else \
                "U.S. Senate, California" if office == "S" else "U.S. House"
            detail = f"{seat} candidate ({PARTY.get(pty, pty or '')}) {yr or ''}".replace(" ()", "").strip()
            e = off.find_candidate(g, f"{first} {last}") if first and last else None
            if e:
                linked += 1
                g.alias[(e, name, S)] += 1
            else:
                e = g.entity("candidate", f"fec:{cid}", f"{first.title()} {last.title()}".strip(), (city or "").upper() or None,
                             "CA", ext_id=cid, detail=detail, source=S)
                off.add(e, first, last)
        cand_ent[cid] = e
        return e

    cmte_ent = {}

    def committee(cid):
        if not cid:
            return None
        if cid in cmte_ent:
            return cmte_ent[cid]
        r = cm.get(cid)
        if r is None:
            e = g.entity("committee", f"fec:{cid}", f"Federal committee {cid}", ext_id=cid, detail="federal committee", source=S)
            cmte_ent[cid] = e
            return e
        _, name, city, st, dsgn, tp, pty, org_tp, conn, cand = r
        kind = DSGN.get(dsgn) or CMTE_TP.get(tp, "committee")
        if org_tp in ORG_TP and kind in ("PAC", "hybrid PAC"):
            kind = f"{ORG_TP[org_tp]} PAC"
        detail = f"Federal {kind}" + (f" ({PARTY.get(pty, pty)})" if PARTY.get(pty) else "")
        e = g.entity("committee", f"fec:{cid}", name or f"Federal committee {cid}", (city or "").upper() or None, st,
                     ext_id=cid, detail=detail, source=S)
        cmte_ent[cid] = e
        k = org_key(name)
        if tp in ("N", "Q", "O", "U", "V", "W") and len(k.split()) >= 3:
            # the same PAC named as a donor in state filings
            same = g.ids.get(("org", k))
            if same and same != e:
                g.merge(same, e)
            g.org_alias.setdefault(k, e)
        if conn and clean(conn) not in NOT_SPONSORS and (org_tp in ORG_TP or (tp in ("N", "Q", "V", "W") and dsgn in ("B", "U"))):
            sp = g.org(conn, None, None, S)
            if sp and sp != e:
                g.edge(sp, e, "sponsors", None, None, ORG_TP.get(org_tp), "connected organization on the PAC's FEC registration", S)
        if cand:
            c = candidate(cand)
            if c:
                g.edge(c, e, "controls", None, None, "federal campaign committee", None, S)
        return e

    # ---- which donors come in ----
    totals = defaultdict(float)
    keys = {}
    for name, city, et, t in con.execute(
            f"SELECT name, city, coalesce(entity_tp, 'IND'), sum(total) FROM {gifts} GROUP BY ALL").fetchall():
        if et == "IND":
            last, first = split_name(name)
            k = person_key(last, first, city)
            if k.startswith("|") or not first:
                continue
            keys[(name, city)] = ("p", k, last, first)
        else:
            k = org_key(name)
            if not k:
                continue
            keys[(name, city)] = ("o", k, None, None)
        totals[keys[(name, city)][:2]] += t or 0

    def wanted(kind, k):
        t = totals[(kind, k)]
        known = (kind, k) in seen
        return t >= (known_min if known else new_min)

    seen = set()
    for (kind, k) in totals:
        if (("person" if kind == "p" else "org"), k) in g.ids:
            seen.add((kind, k))
    log(f"  federal donors: {len(totals):,}; already in the graph: {len(seen):,}")

    employers = defaultdict(Counter)
    n = total = 0
    cur = con.execute(f"""SELECT name, city, coalesce(entity_tp, 'IND'), cmte_id, total, n, first_dt, last_dt,
                                employer, occupation, via_conduit, image_num, st FROM {gifts}""")
    while True:
        batch = cur.fetchmany(200_000)
        if not batch:
            break
        for name, city, et, cid, amt, cnt, first_dt, last_dt, emp, occ, via, image, st in batch:
            info = keys.get((name, city))
            if not info or not wanted(info[0], info[1]):
                continue
            kind, k, last, first = info
            if kind == "p":
                d = g.person(last, first, city, st, S)
            else:
                d = g.org(name, city, st, S)
            c = committee(cid)
            note = "partly through ActBlue or WinRed" if via else None
            g.edge(d, c, "fed_gave", amt, iso(last_dt), "federal contribution", note, S,
                   f"fec:{image}" if image else None, cnt)
            if kind == "p":
                ek = employer_key(emp)
                if ek and ek != clean(f"{first} {last}"):
                    employers[d][emp] += cnt
            n += 1
            total += amt or 0
    log(f"  federal gifts kept: {n:,} donor-committee pairs, ${total:,.0f}")

    for person, c in employers.items():
        raw, cnt = c.most_common(1)[0]
        g.edge(g.org(raw, None, None, S + ":employer"), person, "employs", None, None, None,
               f"named as employer on {cnt} federal contributions", S)
    employers.clear()

    m = 0
    for cid, tp, cand, other, payee, amt, cnt, first_dt, last_dt, image in con.execute(
            "SELECT cmte_id, tp, cand_id, other_id, payee, total, n, first_dt, last_dt, image_num FROM pac").fetchall():
        t, cat = PAC_KIND[tp]
        src = committee(cid)
        pcc = (cn.get(cand) or [None] * 9)[7]
        if t == "fed_gave":
            dst = committee(other) if other and other.startswith("C") else committee(pcc) if pcc else candidate(cand)
        else:
            dst = candidate(cand) or committee(pcc)
        note = f"paid to {payee}" if t != "fed_gave" and payee else None
        g.edge(src, dst, t, amt, iso(last_dt), cat, note, S, f"fec:{image}" if image else None, cnt)
        m += 1
    if more:    # both sides report these; the stage keeps one side and marks the rows the two tables above already hold
        k = tot = 0
        for a, b, kind, amt, cnt, d2, image in con.execute("""SELECT payer, payee, kind, sum(total), sum(n), max(d2), arg_max(image, total)
                FROM m.transfers WHERE NOT in_pac AND NOT in_gifts GROUP BY 1, 2, 3""").fetchall():
            for cid in (a, b):
                if cid not in cm:
                    r = con.execute("SELECT id, name, city, st, dsgn, tp, NULL, NULL, NULL, cand_id FROM m.cmte WHERE id = ?", [cid]).fetchone()
                    if r:
                        cm[cid] = r
            g.edge(committee(a), committee(b), "fed_gave", amt, iso(d2), "transfer between its committees" if kind == "G" else "PAC contribution",
                   "money a joint or related committee passed on" if kind == "G" else None, S, f"fec:{image}" if image else None, cnt)
            k += 1
            tot += amt or 0
        log(f"  money between federal committees: {k:,} pairs, ${tot:,.0f}")
    log(f"  PAC and outside spending rows: {m:,}; federal committees: {len(cmte_ent):,}; "
        f"CA congressional candidates: {sum(1 for v in cand_ent.values() if v):,} ({linked:,} matched to an existing candidate record)")
    con.close()
