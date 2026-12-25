"""Loaders that turn the staged CAL-ACCESS tables (see stage_calaccess.py) into graph entities and edges.

Entity keys line up with load_campaigns in build_graph.py: committees and candidates are keyed by
state filer id, so the nightly database's race and party details attach to the same nodes.
"""
import bisect
import re
from collections import Counter, defaultdict

import duckdb

from .normalize import clean, clean_date, employer_key, first_name, org_key, person_key

S = "calaccess"
ORG_CODES = {"COM", "OTH", "PTY", "SCC", "RCP"}
LOBBY_WORK = re.compile(r"LOBBY|GOVERNMENT AFFAIRS|GOVT AFFAIRS|GOV'T AFFAIRS|GOVERNMENTAL AFFAIRS|PUBLIC AFFAIRS|"
                        r"LEGISLATIVE ADVOCATE|ADVOCATE|PUBLIC POLICY|POLICY CONSULT|LEGISLATIVE", re.I)
TITLES = re.compile(r"^(THE )?(HON|HONORABLE|SENATOR|SEN|ASSEMBLYMEMBER|ASSEMBLY MEMBER|ASSEMBLYMAN|ASSEMBLYWOMAN|"
                    r"ASM|MR|MRS|MS|DR|SUPERVISOR|MAYOR|COUNCILMEMBER|GOVERNOR|GOV|LT GOVERNOR|SECRETARY|"
                    r"TREASURER|CONTROLLER|ATTORNEY GENERAL|COMMISSIONER|MEMBER|BOARD MEMBER)\b\.?\s*")
CAND_NAME = re.compile(r"^(?:RE ?ELECT |ELECT |COMMITTEE TO (?:RE ?)?ELECT |FRIENDS OF )?(.+?) (?:FOR|4) (?:STATE |CALIFORNIA )?"
                       r"(?:ASSEMBLY|SENATE|GOVERNOR|LIEUTENANT GOVERNOR|LT GOVERNOR|ATTORNEY GENERAL|SECRETARY OF STATE|"
                       r"CONTROLLER|TREASURER|INSURANCE COMMISSIONER|SUPERINTENDENT|SUPERINTEDENT|BOARD OF EQUALIZATION|"
                       r"ASSEMBLYMEMBER|SENATOR|OFFICEHOLDER|MAYOR|SUPERVISOR|CITY COUNCIL|DISTRICT ATTORNEY|SHERIFF|CONGRESS)\b")
OUTSIDE = re.compile(r"\bSUPPORT(ING|ERS)?\b|\bOPPOS(E|ING|ED)\b|\bAGAINST\b|\bSPONSORED BY\b", re.I)
MC = re.compile(r"\bMC (?=[A-Z]{2})")   # "MC NERNEY" on registrations, "McNerney" on roll calls
CMTE_TYPES = re.compile(r"COMMITTEE|SLATE|PROPONENT|INITIATIVE|PROPOSITION|PREPAID")
NOT_CMTE = re.compile(r"TREASURER|LOBBYIST|CANDIDATE/OFFICEHOLDER|INDIVIDUAL|FIRM|EMPLOYER|CLIENT|PAYMENT TO INFLUENCE")
PLAIN_WORDS = {"INC", "LLC", "LP", "LLP", "CORP", "CORPORATION", "COMPANY", "THE", "AND", "FOR", "CALIFORNIA",
               "CALIFORNIANS", "AFFILIATED", "AFFILIATES", "ENTITIES", "PAC", "COMMITTEE", "POLITICAL", "ACTION",
               "FUND", "ASSOCIATION", "AMERICAN", "NATIONAL", "STATE", "UNITED", "COUNTY", "CITY", "LOCAL", "COUNCIL",
               "ASSEMBLY", "SENATE", "ELECT", "REELECT", "OFFICEHOLDER", "ACCOUNT", "FRIENDS", "CENTRAL",
               "SPONSORED", "BALLOT", "MEASURE", "SUPPORTING", "OPPOSING", "CANDIDATE", "ISSUES"}


def name_key(s):
    return re.sub(r"[^A-Z0-9]+", " ", (s or "").upper()).strip()


def giver_words(s):
    return {w for w in name_key(s).split() if len(w) >= 3 and not w.isdigit() and w not in PLAIN_WORDS}


def party_of(s):
    s = name_key(s)
    return "R" if re.search(r"\bREPUBLICAN|\bGOP\b", s) else ("D" if re.search(r"\bDEMOCRAT", s) else "")


NONAMES = {"", "SEE ATTACHMENT A", "SEE ATTACHMENT B", "SEE ATTACHED", "SEE ATTACHED LIST", "VARIOUS", "NONE", "NA", "N A"}


def rows(con, sql, size=200_000):
    cur = con.execute(sql)
    while True:
        batch = cur.fetchmany(size)
        if not batch:
            return
        yield from batch


class Officials:
    """Name index of candidates and officeholders, so gifts, behests and votes land on the right person."""

    def __init__(self):
        self.by_full = defaultdict(set)   # (FIRST, LAST) -> entity ids
        self.by_last = defaultdict(set)
        self.weight = Counter()
        self.made = {}

    @staticmethod
    def split(name):
        n = clean(TITLES.sub("", (name or "").upper().strip()))
        n = TITLES.sub("", n)
        if "," in (name or ""):
            last, _, first = (name or "").partition(",")
            n = f"{clean(first)} {clean(last)}"
            n = TITLES.sub("", n)
        n = MC.sub("MC", n)
        toks = [t for t in n.split() if t not in ("JR", "SR", "II", "III", "IV")]
        while len(toks) > 2 and len(toks[-1]) == 1:   # trailing initial
            toks = toks[:-1]
        if not toks:
            return None, None
        return first_name(toks[0]), toks[-1]

    def add(self, eid, first, last, weight=1):
        f, l = first_name(first), MC.sub("MC", clean(last)).split()[-1:]
        if not l:
            return
        self.by_full[(f, l[0])].add(eid)
        self.by_last[l[0]].add(eid)
        self.weight[eid] += weight

    def find(self, name):
        f, l = self.split(name)
        if not l:
            return None
        c = self.by_full.get((f, l))
        if c:
            return max(c, key=lambda e: self.weight[e])
        return None

    def find_candidate(self, g, name):
        """Like find, but only people who ran for state office (not officials named in gift or behest reports)."""
        f, l = self.split(name)
        c = [e for e in self.by_full.get((f, l), ()) if g.kind_of(e) == "candidate"] if l else []
        return max(c, key=lambda e: self.weight[e]) if c else None

    def resolve(self, g, name, position=None, source=S):
        """Known candidate if the name matches one, else an 'official' node keyed by the clean name."""
        raw = (name or "").strip()
        if clean(raw) in NONAMES or len(clean(raw)) < 4:
            return None
        e = self.find(raw)
        if e:
            g.alias[(e, raw, source)] += 1
            return e
        f, l = self.split(raw)
        key = f"{f}|{l}"
        return g.entity("official", key, raw.title() if raw.isupper() else raw, detail=position or None, source=source)


def outside_group(kinds, spent_alone):
    """A registration ties some outside groups to the candidate they back. One that never filed as controlled, filed
    as primarily formed and reported independent spending is not the candidate's own committee."""
    kinds = kinds or {}
    return bool(kinds.get("P")) and not kinds.get("C") and spent_alone


def own_by_name(name, last, kinds):
    """May a committee with no filed candidate link be tied to the candidate its name or cover page gives? Only when it
    mostly files as controlled, or never said and does not sound like an outside group. A ballot measure committee
    needs one filing as controlled and the candidate's name in its own."""
    kinds = kinds or {}
    if not kinds:
        return not OUTSIDE.search(name or "")
    top = max(kinds, key=lambda k: (kinds[k], k == "C"))
    return top == "C" or (top == "B" and bool(kinds.get("C")) and clean(last) in clean(name or ""))


def load_calaccess(g, stage_path, log=print, gaps=None):
    con = duckdb.connect(stage_path, read_only=True)
    if gaps:    # loans on late and major-donor reports: influence.load_more loads them as loans, not as gifts or payments
        con.execute(f"ATTACH '{gaps}' AS gaps (READ_ONLY)")
        main = con.execute("SELECT current_database()").fetchone()[0]
        for t in ("late", "expn", "rcpt"):
            before = con.execute(f"SELECT count(*) FROM {main}.main.{t}").fetchone()[0]
            con.execute(f"""CREATE TEMP VIEW {t} AS SELECT x.* FROM {main}.main.{t} x WHERE NOT EXISTS (
                SELECT 1 FROM gaps.loan_dupes d WHERE d.tbl = '{t}' AND d.filing_id = x.filing_id AND d.filer_id = x.filer_id
                  AND d.amount = x.amount AND d.last IS NOT DISTINCT FROM x.last AND d.date IS NOT DISTINCT FROM x.date)""")
            log(f"  {t}: {before - con.execute(f'SELECT count(*) FROM {t}').fetchone()[0]:,} loan lines left for the loans loader")
    xref = dict(con.execute("SELECT xref_id, filer_id FROM xref").fetchall())
    filers = {r[0]: r[1:] for r in con.execute("SELECT filer_id, name, naml, namf, city, st, types FROM filers").fetchall()}
    officials = Officials()
    g.officials = officials

    try:
        canon = dict(con.execute("SELECT id, cid FROM canon").fetchall())
    except duckdb.CatalogException:
        canon = {}
    files = {r[0] for r in con.execute("SELECT DISTINCT filer_id FROM cvr").fetchall()}
    internal = {}       # filing id -> the internal id that carries its registered name
    for a, b in canon.items():
        if a in filers:
            internal.setdefault(b, a)

    def fid_of(x):
        if not x:
            return None
        x = x.strip()
        if x in canon:
            return canon[x]
        return x if x in files or x in filers else xref.get(x)

    # Committee ids on gift lines are typed by hand. Some are a treasurer's or lobbyist's id, or another
    # committee's id one digit off ("Greg Wallis for Assembly 2026" filed under a treasurer's id; a county
    # Republican party's $640K under a sheriff's union PAC). The name on the line decides in those cases.
    cover = defaultdict(set)
    for fid, nm in con.execute("SELECT DISTINCT filer_id, filer_name FROM cvr WHERE filer_name IS NOT NULL").fetchall():
        cover[name_key(nm)].add(fid)
    cover_keys = sorted(cover)

    def by_name(last):
        k = name_key(last)
        if not k:
            return None
        if len(cover.get(k, ())) == 1:
            return next(iter(cover[k]))
        if len(k.split()) < 4:
            return None
        found = set()   # "... Republican Central Committee" = "... Republican Central Committee-State"
        i = bisect.bisect_left(cover_keys, k)
        while i < len(cover_keys) and cover_keys[i].startswith(k + " ") and len(found) < 2:
            found |= cover[cover_keys[i]]
            i += 1
        return next(iter(found)) if len(found) == 1 else None

    def is_committee(c):
        t = (filers.get(c) or [None] * 6)[5] or ""
        return c in files or bool(CMTE_TYPES.search(t)) or not NOT_CMTE.search(t)

    def cmte_of(cmte_id, last):
        """The committee a gift line names, or None when it names no committee."""
        c = fid_of(cmte_id)
        if not c:
            return None
        if not is_committee(c):
            return by_name(last)
        alt = by_name(last) if last else None
        if alt and alt != c:
            names = " ".join(n for n in ((filers.get(c) or [None])[0], alt_name.get(c)) if n)
            if not (giver_words(last) & giver_words(names)) or party_of(last) not in ("", party_of(names)):
                return alt
        return c

    # ---- candidates and the committees they control ----
    cand_of = {}
    for a, b, lt, session in rows(con, 
            "SELECT a, b, link_type, session FROM filer_links WHERE abs(link_type) IN (12011, 12019) AND session >= 2013"):
        c, m = (a, b) if lt > 0 else (b, a)
        if c in filers and m in filers:
            cand_of.setdefault(canon.get(m, m), set()).add(c)

    office = {}
    for fid, od, dist in rows(con, """SELECT filer_id, arg_max(office_dscr, rpt_date), arg_max(dist_no, rpt_date)
                                        FROM cvr WHERE office_dscr IS NOT NULL GROUP BY filer_id"""):
        office[fid] = f"{od.strip().title()} {('District ' + dist.strip()) if dist and dist.strip() not in ('', '0') else ''}".strip()

    def candidate(fid):
        name, naml, namf, city, st, types = filers[fid]
        e = g.entity("candidate", fid, name.title() if name and name.isupper() else name, ext_id=fid, source=S)
        if e not in officials.made:
            officials.made[e] = True
            officials.add(e, namf or "", naml or "")
        return e

    cmte_ent = {}
    # What each committee calls itself on its own cover pages: C controlled by a candidate, P primarily formed (an
    # outside group for or against one), B ballot measure, G general purpose; and who reported independent spending.
    kinds = defaultdict(Counter)
    for fid, t, n in con.execute("""SELECT filer_id, cmtte_type, COUNT(*) FROM cvr WHERE form IN ('F460', 'F450')
                                    AND cmtte_type IS NOT NULL GROUP BY ALL""").fetchall():
        kinds[fid][t] = n
    spent_alone = {r[0] for r in con.execute("SELECT DISTINCT filer_id FROM cvr WHERE form = 'F496'").fetchall()}
    # only ever filed as primarily formed: load_f410 must not read the candidate they back as in control
    g.primarily_formed = {fid for fid, k in kinds.items() if set(k) == {"P"}}
    # Names for committee ids missing from the filer table: the cover page, else how donors wrote it.
    alt_name = dict(con.execute("SELECT filer_id, arg_max(filer_name, rpt_date) FROM cvr WHERE filer_name IS NOT NULL GROUP BY filer_id").fetchall())
    for cid, nm in con.execute("""SELECT donor_cmte_id, mode(trim(concat_ws(' ', first, last))) FROM rcpt
                                  WHERE donor_cmte_id IS NOT NULL GROUP BY donor_cmte_id""").fetchall():
        alt_name.setdefault(cid, nm)
    for cid, nm in con.execute("""SELECT payee_cmte_id, mode(trim(concat_ws(' ', first, last))) FROM expn
                                  WHERE payee_cmte_id IS NOT NULL GROUP BY payee_cmte_id""").fetchall():
        alt_name.setdefault(cid, nm)

    def committee(fid):
        fid = canon.get(fid, fid)
        if fid in cmte_ent:
            return cmte_ent[fid]
        f = filers.get(fid) or filers.get(internal.get(fid))
        name = (f[0] if f and f[0] else None) or alt_name.get(fid) or f"Committee {fid}"
        detail = None
        if fid in office:
            detail = office[fid]
        e = g.entity("committee", fid, name, ext_id=fid, detail=detail, source=S)
        cmte_ent[fid] = e
        if f:
            g.org_alias.setdefault(org_key(name), e)
        for c in cand_of.get(fid, ()):
            if outside_group(kinds.get(fid), fid in spent_alone):
                continue
            ce = candidate(c)
            g.edge(ce, e, "controls", source=S)
            if fid in office:
                g.set_detail(ce, office[fid])
        return e

    for (fid,) in rows(con, "SELECT DISTINCT filer_id FROM cvr"):
        if fid:
            committee(fid)
    log(f"  committees: {len(cmte_ent):,}")

    # Committees with no filed candidate link: take the candidate from the cover page, else from the
    # committee's name ("Kevin McCarty for Assembly 2020", "RIVAS FOR ASSEMBLY 2024; ROBERT").
    linked = {m for m in cand_of}
    named = {fid: (f, l) for fid, f, l in con.execute(
        """SELECT filer_id, arg_max(cand_first, rpt_date), arg_max(cand_last, rpt_date) FROM cvr
           WHERE form IN ('F460', 'F450') AND cmtte_type = 'C'
             AND cand_last IS NOT NULL AND cand_first IS NOT NULL AND length(cand_last) < 30 GROUP BY filer_id""").fetchall()}
    made = 0
    for fid, e in list(cmte_ent.items()):
        if fid in linked:
            continue
        first = last = None
        if fid in named:
            first, last = named[fid]
        else:
            m = CAND_NAME.match(org_key((filers.get(fid) or [""])[0]))
            if m and 2 <= len(m.group(1).split()) <= 3:
                toks = m.group(1).split()
                first, last = toks[0], toks[-1]
        if not last or not own_by_name((filers.get(fid) or [""])[0], last, kinds.get(fid)):
            continue
        ce = officials.find(f"{first} {last}")
        if ce is None:
            ce = g.entity("candidate", f"name:{first_name(first)}|{clean(last)}", f"{first.title()} {last.title()}", source=S)
            officials.add(ce, first, last)
            made += 1
        g.edge(ce, e, "controls", note="from committee name or cover page", source=S)
        if fid in office:
            g.set_detail(ce, office[fid])
    log(f"  candidates found from committee names: {made:,}")

    def donor(entity_cd, last, first, city, st, cmte_id):
        c = cmte_of(cmte_id, last)
        if c:
            return committee(c)
        if cmte_id and cmte_id in alt_name and cmte_id.isdigit() and not fid_of(cmte_id):
            return committee(cmte_id)
        return g.party(last, first, city, st, entity_cd in ORG_CODES, S)

    # Lobbying firms first, so donations from "Bollinger Government Affairs" land on the firm's node.
    firm_keys = set()
    for fid, last in con.execute("SELECT DISTINCT filer_id, last FROM lreg WHERE form = 'F601' AND last IS NOT NULL").fetchall():
        nm = (filers.get(fid) or [last])[0] or last
        e = g.entity("firm", fid, nm, ext_id=fid, detail="lobbying firm", source=S)
        g.org_alias.setdefault(org_key(nm), e)
        g.org_alias.setdefault(org_key(last), e)
        firm_keys.add(org_key(nm)); firm_keys.add(org_key(last))
    g.lobby_like = defaultdict(set)   # (LAST, FIRST) -> donor person ids whose job looks like lobbying

    # ---- contributions received ----
    employers = defaultdict(Counter)
    n = 0
    for (filing, fid, sched, ecd, last, first, city, st, emp, occ, amt, dt, dcm) in rows(con, """
            SELECT filing_id, filer_id, sched, entity_cd, last, first, city, st, employer, occupation, amount,
                   CAST(date AS VARCHAR), donor_cmte_id FROM rcpt"""):
        d = donor(ecd, last, first, city, st, dcm)
        g.edge(d, committee(fid), "gave", amt, dt, "in-kind" if sched == "C" else ("to IE committee" if sched == "F496P3" else "monetary"),
               occ or None, S, filing)
        if d and ecd == "IND":
            k = employer_key(emp)
            if k:
                employers[d][(k, emp)] += 1
            if (k and k in firm_keys) or LOBBY_WORK.search(occ or "") or LOBBY_WORK.search(emp or ""):
                g.lobby_like[(clean(last).split()[-1] if clean(last) else "", first_name(first))].add(d)
        n += 1
    log(f"  contributions: {n:,}")

    for (filing, fid, sched, ecd, last, first, city, st, emp, occ, amt, dt, other, cl, cf) in rows(con, """
            SELECT filing_id, filer_id, sched, entity_cd, last, first, city, st, employer, occupation, amount,
                   CAST(date AS VARCHAR), other_cmte_id, cand_last, cand_first FROM late"""):
        if sched == "F497P1":
            d = donor(ecd, last, first, city, st, other)
            g.edge(d, committee(fid), "gave", amt, dt, "late contribution", occ or None, S, filing)
            if d and ecd == "IND":
                k = employer_key(emp)
                if k:
                    employers[d][(k, emp)] += 1
        else:
            r = donor(ecd or "COM", last, first, city, st, other)
            g.edge(committee(fid), r, "gave", amt, dt, "late contribution", None, S, filing)

    for person, c in employers.items():
        (k, raw), cnt = c.most_common(1)[0]
        g.edge(g.org(raw, None, None, S + ":employer"), person, "employs", note=f"named as employer on {cnt} filings", source=S)
    employers.clear()

    # ---- payments ----
    n = 0
    for (filing, fid, sched, ecd, last, first, city, st, amt, dt, code, descr, pcm, al, af) in rows(con, """
            SELECT filing_id, filer_id, sched, entity_cd, last, first, city, st, amount, CAST(date AS VARCHAR),
                   code, descr, payee_cmte_id, agent_last, agent_first FROM expn"""):
        c = cmte_of(pcm, last)
        p = committee(c) if c else g.party(last, first, city, st, ecd in ORG_CODES or not first, S)
        kind = "gave" if code in ("CTB", "MON", "TSF", "IKD") else "paid"
        g.edge(committee(fid), p, kind, amt, dt, code, descr or None, S, filing)
        if al and p:  # payments made through an agent (often a consultant passing money on to sub-vendors)
            a = g.party(al, af, None, None, not af, S)
            g.edge(p, a, "paid", None, dt, "agent", f"agent on payment by {fid}", S, filing)
        n += 1
    log(f"  payments: {n:,}")

    # ---- independent expenditures ----
    measure = {}
    for (filing, fid, fname, cl, cf, od, dist, so, bal, baln, edate, amt, dt, descr) in rows(con, """
            SELECT filing_id, filer_id, filer_name, cand_last, cand_first, office_dscr, dist_no, sup_opp, bal_name,
                   bal_num, CAST(elect_date AS VARCHAR), amount, CAST(date AS VARCHAR), descr FROM ie"""):
        t = None
        if cl:
            t = officials.find(f"{cf or ''} {cl}".strip())
            if t is None:
                t = officials.resolve(g, f"{cf or ''} {cl}".strip(), "candidate (IE target)")
        elif bal or baln:
            yr = (edate or "")[:4]
            if not yr or yr < "2000":       # placeholder election dates (1900, 1950): use the spending year
                yr = (dt or "")[:4]
            key = f"{yr}|{clean(baln or '')}|{clean(bal or '')[:40]}"
            t = measure.get(key)
            if t is None:
                num = (baln or "").strip(" -(.#")
                num = "" if num.upper() in ("TBD", "NA", "N/A", "") else num
                label = f"Prop {num} ({yr}): {bal.strip()}" if num and bal else \
                    (f"{bal.strip()} ({yr})" if bal else f"Measure {num} ({yr})")
                t = measure[key] = g.entity("measure", key, label.strip(), detail=f"ballot measure {yr}", source=S)
        if t:
            g.edge(committee(fid), t, "ie_oppose" if (so or "").upper().startswith("O") else "ie_support", amt, dt, None,
                   descr or None, S, filing)

    load_lobbying(g, con, filers, fid_of, committee, officials, log)
    con.close()


OBO = re.compile(r"\s+(?:OBO|O\.B\.O\.|ON BEHALF OF|FOR THE BENEFIT OF|FBO)\s+", re.I)
BILL_RE = re.compile(r"\b(AB|SB|ACA|SCA|AJR|SJR|ACR|SCR|HR|SR|ABX\d|SBX\d)\s*[-#.]?\s*(\d{1,4})((?:\s*(?:,|AND|&)\s*\d{1,4}\b)*)", re.I)


def bills_in(text):
    """'AB 5, 25, 161; SB 561' -> [('AB', 5), ('AB', 25), ('AB', 161), ('SB', 561)]."""
    out = []
    for m in BILL_RE.finditer(text or ""):
        kind = m.group(1).upper()
        out.append((kind, int(m.group(2))))
        for x in re.findall(r"\d{1,4}", m.group(3) or ""):
            out.append((kind, int(x)))
    return out


def session_of(date):
    """Two-year legislative session that contains an ISO date: '2025-04-01' -> 2025. None for a typo'd year
    (reports dated 3107 or 2103 had made bills in sessions that do not exist)."""
    d = clean_date(date)
    if not d:
        return None
    y = int(d[:4])
    return y if y % 2 else y - 1


def bill_entity(g, session, kind, num):
    key = f"{session}|{kind}|{num}"
    return g.entity("bill", key, f"{kind} {num} ({session}-{str(session + 1)[2:]})", detail=f"session {session}", source=S)


def load_lobbying(g, con, filers, fid_of, committee, officials, log):
    L = "calaccess:lobbying"
    lob = {}       # lobbying filer id -> entity id
    firm_names = {}

    def firm(fid, name=None):
        if fid in lob:
            return lob[fid]
        nm = name or (filers.get(fid) or [f"Firm {fid}"])[0]
        e = g.entity("firm", fid, nm, ext_id=fid, detail="lobbying firm", source=L)
        g.org_alias.setdefault(org_key(nm), e)
        lob[fid] = e
        return e

    def employer(fid, name=None, city=None, via=None):
        if fid and fid in lob:
            return lob[fid]
        nm = name or (filers.get(fid) or [None])[0]
        if not nm:
            return None
        m = OBO.search(nm)
        if m:  # "CAPITOL ADVOCACY, LLC OBO NORTHROP GRUMMAN": a subcontract; the real client is after OBO
            agent = g.org(nm[:m.start()], None, None, L)
            principal = g.org(nm[m.end():], None, None, L)
            if via and agent and principal:
                g.edge(principal, agent, "hired", None, None, "retained lobbying firm", f"named on {g.name_of(via)} filing", L)
                g.edge(agent, via, "hired", None, None, "subcontracted lobbying", f"on behalf of {g.name_of(principal)}", L)
            return principal
        e = g.org(nm, city, None, L)
        if e and fid:
            g.set_ext(e, fid)
            lob[fid] = e
        return e

    def lobbyist(fid, last=None, first=None, city=None):
        if fid in lob:
            return lob[fid]
        f = filers.get(fid)
        if f and not last:
            last, first, city = f[1], f[2], f[3]
        if not last:
            return None
        e = g.person(last, first, (city or "").upper(), None, L)
        if e:
            g.set_ext(e, fid)
            g.set_detail(e, "registered lobbyist")
            lob[fid] = e
            # Same name, and the donor listed a lobbying job or this lobbyist's firm: same person.
            for other in getattr(g, "lobby_like", {}).get((clean(last).split()[-1] if clean(last) else "", first_name(first)), ()):
                g.merge(other, e)
        return e

    # Registrations: who is a firm, employer, lobbyist. A firm files each client's authorization (Form 602) under
    # its own filer id, sometimes before its own Form 601 and sometimes with the client's name on it, so a firm's
    # id only ever takes a firm row's name (Capitol Strategic Advisors had shown up as "TRUECAR, INC.").
    regs = list(rows(con, "SELECT filer_id, form, entity_cd, last, first, firm_name, city FROM lreg ORDER BY rpt_date"))
    firm_ids = {r[0] for r in regs if r[0] and (r[1] == "F601" or r[2] == "FRM")}
    firm_ids |= {fid for fid, f in filers.items() if "FIRM" in (f[5] or "")}
    for fid, form, ecd, last, first, firm_name, city in regs:
        if not fid:
            continue
        if fid in firm_ids:
            if form == "F601" or ecd == "FRM":
                firm(fid, last)
            continue
        if form == "F601" or ecd == "FRM":
            firm(fid, last)
        elif form == "F604" or ecd == "LBY":
            lobbyist(fid, last, first, city)
        elif form in ("F602", "F603") or ecd in ("LEM", "LCO", "IND"):
            employer(fid, last, city)

    def by_filer(fid):
        if fid in lob:
            return lob[fid]
        f = filers.get(fid)
        if not f:
            return None
        types = f[5] or ""
        if "FIRM" in types:
            return firm(fid)
        if "LOBBYIST" in types and f[2]:
            return lobbyist(fid)
        return employer(fid)

    # Structure from filer links: lobbyist of firm, in-house lobbyist, client of firm, subcontracts
    n = 0
    for a, b, lt, session, active, eff, ended in rows(con, 
            """SELECT a, b, link_type, session, active, CAST(effect AS VARCHAR), CAST(ended AS VARCHAR) FROM filer_links
               WHERE abs(link_type) IN (12001, 12002, 12004, 12005, 12008) AND session >= 2015"""):
        x, y = (a, b) if lt > 0 else (b, a)
        t = abs(lt)
        note = f"session {session}-{str(session + 1)[2:]}" + (f", ended {ended}" if ended else "")
        if t == 12008:   # x firm, y lobbyist
            g.edge(by_filer(x), by_filer(y), "employs", None, eff, "lobbyist of firm", note, L)
        elif t == 12002:  # x employer, y in-house lobbyist
            g.edge(by_filer(x), by_filer(y), "employs", None, eff, "in-house lobbyist", note, L)
        elif t in (12001, 12004):  # firm and client, either order
            fx, fy = by_filer(x), by_filer(y)
            fr, cl = (fx, fy) if g.kind_of(fx) == "firm" else (fy, fx)
            g.edge(cl, fr, "hired", None, eff, "retained lobbying firm", note, L)
        elif t == 12005:  # firm hired by another firm (subcontract)
            g.edge(by_filer(x), by_filer(y), "hired", None, eff, "subcontracted lobbying", note, L)
        n += 1
    log(f"  lobbying relationships: {n:,}")

    # Payments from clients to firms, with the bills each client was lobbied on
    n = 0
    for (filing, fid, cover, sched, frm, thru, emp, city, emp_id, act, fees, reimb, adv, tot) in rows(con, """
            SELECT filing_id, filer_id, cover_form, sched, CAST(from_date AS VARCHAR), CAST(thru_date AS VARCHAR),
                   employer, city, employer_id, activity, fees, reimb, advance, period_total FROM lpay"""):
        if cover == "F625":   # firm's report: payments received from each client
            fr = by_filer(fid)
            cl = employer(None if OBO.search(emp or "") else fid_of(emp_id), emp, city, via=fr)
            amt = tot if tot is not None else (fees or 0) + (reimb or 0) + (adv or 0)
            g.edge(cl, fr, "hired", amt, thru, "lobbying fees", (act or "")[:300] or None, L, filing)
        else:                 # employer's report: payments to each firm; amounts duplicate F625, keep only bills
            cl = by_filer(fid)
            fr = None
        s = session_of(thru) if act else None
        if s:
            for kind, num in set(bills_in(act)):
                b = bill_entity(g, s, kind, num)
                g.edge(cl, b, "lobbied", None, thru, cover, f"via {g.name_of(fr)}" if fr else None, L, filing)
                if fr:
                    g.edge(fr, b, "lobbied", None, thru, "firm report", f"for {g.name_of(cl)}", L, filing)
        n += 1
    for filing, fid, form, thru, act in rows(con, 
            "SELECT filing_id, filer_id, form, CAST(thru_date AS VARCHAR), activity FROM lcvr WHERE activity IS NOT NULL AND form='F635'"):
        s = session_of(thru)
        if s:
            for kind, num in set(bills_in(act)):
                g.edge(by_filer(fid), bill_entity(g, s, kind, num), "lobbied", None, thru, form, "in-house report", L, filing)
    log(f"  lobbying payments: {n:,}")

    # Gifts and activity expenses that benefit officials
    n = 0
    for (filing, fid, cover, payee, city, bene, pos, bamt, descr, dt, amt) in rows(con, """
            SELECT filing_id, filer_id, cover_form, payee, city, beneficiary, position, bene_amount, descr,
                   CAST(date AS VARCHAR), amount FROM lexp"""):
        o = officials.resolve(g, bene, pos, L)
        if o:
            g.edge(by_filer(fid), o, "gift", bamt if bamt else amt, dt, "lobbying activity expense",
                   f"{descr or ''} at {payee or '?'}".strip(), L, filing)
            n += 1
    log(f"  gifts to officials: {n:,}")

    for filing, fid, recip, rid, contributor, dt, amt in rows(con, 
            "SELECT filing_id, filer_id, recipient, recip_id, contributor, CAST(date AS VARCHAR), amount FROM lccm"):
        r = fid_of(rid)
        dst = committee(r) if r else g.org(recip, None, None, L)
        g.edge(by_filer(fid), dst, "gave", amt, dt, "reported on lobbying filing", contributor or None, L, filing)

    for filing, fid, frm, city, subj, dt, amt in rows(con, 
            "SELECT filing_id, filer_id, firm, city, subject, CAST(date AS VARCHAR), amount FROM loth"):
        g.edge(by_filer(fid), g.org(frm, city, None, L), "paid", amt, dt, "payment to influence", subj or None, L, filing)

    # Registration descriptions: what each client says it lobbies on
    for fid, client_id, client, city, agencies, descr, eff in rows(con, 
            "SELECT firm_id, client_id, client, city, agencies, descr, CAST(eff_date AS VARCHAR) FROM lemp WHERE form='F601P2A'"):
        fr = by_filer(fid)
        cl = employer(None if OBO.search(client or "") else fid_of(client_id), client, city, via=fr)
        g.edge(cl, fr, "hired", None, eff, "registration",
               "; ".join(x for x in (descr, agencies and f"agencies: {agencies}") if x)[:400] or None, L)
