"""Build graph.db from the nightly campaigns.db.

Usage: python -m influence.build_graph [campaigns.db|campaigns.db.gz] [graph.db]

Each loader below turns one source table into entities and edges. New sources
(lobbying, behested payments, 990s) add a loader here and nothing else changes.
"""
import gzip, os, re, shutil, sqlite3, sys, tempfile
from collections import Counter, defaultdict

from .normalize import (clean, clean_date, employer_key, org_key, person_key)

HERE = os.path.dirname(__file__)
ORG_CODES = {"COM", "OTH", "PTY", "SCC", "RCP"}


class Graph:
    def __init__(self, path):
        if os.path.exists(path):
            os.remove(path)
        self.db = sqlite3.connect(path)
        self.db.executescript(open(os.path.join(HERE, "schema.sql")).read())
        self.ids = {}                       # (kind, norm) -> id
        self.rows = []                      # entity rows
        self.names = defaultdict(Counter)   # id -> raw spellings
        self.alias = Counter()              # (id, raw, source) -> n
        self.edges = []
        self.org_alias = {}                 # org norm -> existing entity id (committee etc.)
        self.remap = {}                     # merged entity id -> surviving id
        self.folded = defaultdict(list)     # surviving id -> the ids merged into it

    def entity(self, kind, norm, name, city=None, state=None, ext_id=None, detail=None, source=""):
        key = (kind, norm)
        eid = self.ids.get(key)
        if eid is None:
            eid = len(self.rows) + 1
            self.ids[key] = eid
            self.rows.append([eid, kind, name, norm, city, state, ext_id, detail])
        if name:
            self.names[eid][name.strip()] += 1
            self.alias[(eid, name.strip(), source)] += 1
        return eid

    def org(self, name, city, state, source):
        """Resolve an organization name, preferring a known committee of the same name."""
        norm = org_key(name)
        if not norm:
            return None
        eid = self.org_alias.get(norm)
        if eid:
            self.alias[(eid, name.strip(), source)] += 1
            return eid
        return self.entity("org", norm, name, city, state, source=source)

    def person(self, last, first, city, state, source):
        norm = person_key(last, first, city)
        if norm.startswith("|"):
            return None
        return self.entity("person", norm, f"{first} {last}".strip(), city, state, source=source)

    def party(self, last, first, city, state, is_org, source):
        if is_org or not (first or "").strip():
            return self.org(last, city, state, source)
        return self.person(last, first, city, state, source)

    def edge(self, src, dst, type_, amount=None, date=None, category=None, note=None, source="", filing_id=None, n=1):
        if src and dst and src != dst:
            self.edges.append((src, dst, type_, amount, clean_date(date), category, note, source, filing_id, n))
            if len(self.edges) >= 500_000:
                self.flush()

    def flush(self):
        self.db.executemany("INSERT INTO edges(src,dst,type,amount,date,category,note,source,filing_id,n) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?)", self.edges)
        self.edges = []

    def merge(self, src, dst):
        """Fold entity src into dst (same real-world person or org found by a later rule)."""
        while dst in self.remap:
            dst = self.remap[dst]
        if src == dst or src in self.remap:
            return
        for k in self.folded.pop(src, []) + [src]:
            self.remap[k] = dst
            self.folded[dst].append(k)
        r = self.rows[src - 1]
        self.ids[(r[1], r[3])] = dst
        self.names[dst].update(self.names.pop(src, {}))
        for i in (4, 6, 7):
            if not self.rows[dst - 1][i] and r[i]:
                self.rows[dst - 1][i] = r[i]

    def edges_of(self, type_):
        """(src, dst) of every edge of one type so far, merged ids applied."""
        out = [(e[0], e[1]) for e in self.edges if e[2] == type_]
        out += self.db.execute("SELECT src, dst FROM edges WHERE type = ?", (type_,)).fetchall()
        r = self.remap
        return [(r.get(a, a), r.get(b, b)) for a, b in out]

    def set_detail(self, eid, detail):
        if eid and detail and not self.rows[eid - 1][7]:
            self.rows[eid - 1][7] = detail

    def set_ext(self, eid, ext_id):
        if eid and ext_id and not self.rows[eid - 1][6]:
            self.rows[eid - 1][6] = ext_id

    def kind_of(self, eid):
        return self.rows[eid - 1][1] if eid else None

    def name_of(self, eid):
        return self.rows[eid - 1][2] if eid else None

    def finish(self, meta):
        db = self.db
        for r in self.rows:  # display name = most common spelling
            if self.names[r[0]] and r[1] in ("org", "person"):
                r[2] = self.names[r[0]].most_common(1)[0][0]
        db.executemany("INSERT INTO entities VALUES (?,?,?,?,?,?,?,?)", self.rows)
        if self.remap:
            merged = Counter()
            for (e, raw, s), n in self.alias.items():
                merged[(self.remap.get(e, e), raw, s)] += n
            self.alias = merged
        db.executemany("INSERT INTO aliases(entity_id,raw_name,source,n) VALUES (?,?,?,?)",
                       [(e, raw, s, n) for (e, raw, s), n in self.alias.items()])
        self.flush()
        if self.remap:
            db.execute("CREATE TEMP TABLE remap (a INTEGER PRIMARY KEY, b INTEGER)")
            db.executemany("INSERT INTO remap VALUES (?,?)", list(self.remap.items()))
            db.execute("UPDATE edges SET src = (SELECT b FROM remap WHERE a = src) WHERE src IN (SELECT a FROM remap)")
            db.execute("UPDATE edges SET dst = (SELECT b FROM remap WHERE a = dst) WHERE dst IN (SELECT a FROM remap)")
            db.execute("DELETE FROM edges WHERE src = dst")
            db.executemany("INSERT OR IGNORE INTO merged VALUES (?,?,?)",
                           [(self.rows[a - 1][1], self.rows[a - 1][3], b) for a, b in self.remap.items()])
            db.execute("DELETE FROM entities WHERE id IN (SELECT a FROM remap)")
        db.execute("""INSERT INTO links SELECT src,dst,type,SUM(amount),SUM(n),MIN(date),MAX(date)
                      FROM edges GROUP BY src,dst,type""")
        db.execute("INSERT INTO entity_fts(rowid,name) SELECT id,name FROM entities")
        db.executemany("INSERT INTO meta VALUES (?,?)", list(meta.items()))
        db.commit()
        db.execute("ANALYZE")
        db.commit()


def load_campaigns(g, src, money=True):
    """Candidates, their committees, contributions, payments and independent expenditures.

    With money=False only candidates, committees and races are loaded (used when the full
    CAL-ACCESS export supplies the transactions, so nothing is counted twice).
    """
    S = "campaigns.db"
    races = {r[0]: (r[1], r[2]) for r in src.execute("SELECT race_id, office, district FROM races")}

    def office(rid):
        o, d = races.get(rid, ("", ""))
        if o == "Board of Equalization":
            d = ""  # the race list numbers these contests (1, 9, 11, 60), not the board's four districts
        return f"{o} {d}".strip()

    cand = {}        # cand_filer_id -> entity
    by_race = defaultdict(list)
    for fid, name, party, rid, _ in src.execute("SELECT * FROM candidates"):
        e = g.entity("candidate", fid, name, ext_id=fid, source=S,
                     detail=f"{(party or '').title()} | {office(rid)}".strip(" |"))
        cand[fid] = e
        by_race[rid].append((clean(name), e))
    cmte = {}
    for fid, name, cfid, rid, role in src.execute("SELECT * FROM committees"):
        e = g.entity("committee", fid, name, ext_id=fid, detail=f"{role} | {office(rid)}", source=S)
        cmte[fid] = e
        g.org_alias.setdefault(org_key(name), e)
        if cfid in cand:
            g.edge(cand[cfid], e, "controls", source=S)
    if not money:
        return

    employers = defaultdict(Counter)
    for (fid, flg, last, first, city, st, emp, occ, cd, amt, dt, sched) in src.execute(
            "SELECT filer_id, filing_id, donor_last, donor_first, city, state, employer, occupation,"
            " entity_cd, amount, date_received, form_type FROM contributions"):
        if fid not in cmte:
            continue
        d = g.party(last, first, city, st, cd in ORG_CODES, S)
        g.edge(d, cmte[fid], "gave", amt, dt, "in-kind" if sched == "C" else "monetary", occ or None, S, flg)
        if d and cd == "IND":
            k = employer_key(emp)
            if k:
                employers[d][(k, emp)] += 1
    for person, c in employers.items():
        (k, raw), n = c.most_common(1)[0]
        g.edge(g.org(raw, None, None, S + ":employer"), person, "employs", note=f"reported on {n} filings", source=S)

    for (fid, flg, last, first, city, st, amt, dt, code, desc, so, tc) in src.execute(
            "SELECT filer_id, filing_id, payee_last, payee_first, city, state, amount, date_paid,"
            " expense_code, description, sup_opp, target_cand FROM expenditures"):
        if fid not in cmte:
            continue
        p = g.party(last, first, city, st, False, S)
        kind = "gave" if code in ("CTB", "MON", "TSF", "IKD") else "paid"
        g.edge(cmte[fid], p, kind, amt, dt, code or None, desc or None, S, flg)

    def target(rid, name):
        want = clean(name).split()
        best = None
        for norm, e in by_race.get(rid, []):
            have = norm.split()
            if want and want[0] == have[0] and want[-1] == have[-1]:
                return e
            if want and want[-1] == have[-1]:
                best = e
        return best

    for (flg, sfid, sname, amt, dt, desc, so, tc, rid) in src.execute(
            "SELECT filing_id, spender_filer_id, spender_name, amount, date_paid, description,"
            " sup_opp, target_cand, target_race_id FROM ies"):
        t = target(rid, tc)
        if not t or not sfid:
            continue
        s = cmte.get(sfid) or g.entity("committee", sfid, sname or f"Committee {sfid} (name pending)",
                                         ext_id=sfid, detail="independent expenditure spender", source=S)
        g.edge(s, t, "ie_oppose" if so == "O" else "ie_support", amt, dt, None, desc or None, S, flg)


def open_source(path):
    if path.endswith(".gz"):
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        with gzip.open(path, "rb") as f:
            shutil.copyfileobj(f, tmp)
        tmp.close()
        path = tmp.name
    return sqlite3.connect(path)


STATE_OFFICE = re.compile(r"ASSEMBLY|SENATE|GOVERNOR|ATTORNEY GENERAL|SECRETARY OF STATE|CONTROLLER|TREASURER|"
                          r"INSURANCE COMM|SUPERINTENDENT|EQUALIZATION|OFFICEHOLDER|LT\.? GOV|LIEUTENANT")
LEGISLATURE = re.compile(r"ASSEMBLY|SENATE")


def merge_people(g, log=print):
    """One node per politician. A candidate who registered again (a new run, a new office) gets a second filer
    id, and roll calls spell names their own way ("Stephen" for "Steve", "McNerney" for "MC NERNEY"), so votes
    and money can land on different nodes. Merge them when the names agree and both ran for state office."""
    off = getattr(g, "officials", None)
    if off is None:
        return
    rows = g.rows
    controls = defaultdict(list)
    for s_, d in g.edges_of("controls"):
        controls[s_].append(d)
    def state_run(e, pat=STATE_OFFICE):
        return any(rows[c - 1][1] == "committee" and pat.search((rows[c - 1][2] or "").upper()) for c in controls.get(e, ()))
    from .load_extra import GENERIC_ROLE
    seats = getattr(g, "seats", {})
    def seat_label(d):
        return not d or d.startswith(GENERIC_ROLE) or "State Assembly" in d or "State Senate" in d
    def fold(src, dst):
        # the later roll-call seat wins, so a member who moved houses under a new name shows the current one
        s, d = seats.get(src), seats.get(dst)
        if s and (not d or s[0] > d[0]) and seat_label(rows[dst - 1][7]):
            rows[dst - 1][7] = s[1]
            seats[dst] = s
        g.merge(src, dst)
    groups = defaultdict(list)
    for r in rows:
        if r[1] == "candidate" and r[0] not in g.remap:
            f, l = off.split(r[2])
            if l:
                groups[(f, l)].append(r[0])
    n = 0
    for ids in groups.values():
        keep = [e for e in ids if state_run(e)]
        if len(keep) > 1:
            keep.sort(key=lambda e: (rows[e - 1][7] is None, -len(controls.get(e, ())), e))
            for e in keep[1:]:
                fold(e, keep[0])
                n += 1
    # Lawmakers on roll calls whose name did not match a candidate exactly: same last name (or a part of a
    # two-word last name), same first initial, and a candidate who ran for the Legislature.
    voters = {s_ for s_, _ in g.edges_of("voted_yes")} | {s_ for s_, _ in g.edges_of("authored")}
    by_last = defaultdict(set)
    for r in rows:
        if r[1] == "candidate" and r[0] not in g.remap and state_run(r[0], LEGISLATURE):
            for t in clean(r[2]).split()[1:]:
                by_last[t].add(r[0])
    m = 0
    for e in voters:
        if e in g.remap or rows[e - 1][1] != "official":
            continue
        f, l = off.split(rows[e - 1][2])
        if not l or not f:
            continue
        # any word after the first name, so "Akilah Weber Pierson" finds the candidate "Akilah Weber"
        words = [t for t in clean(rows[e - 1][2]).split()[1:] if len(t) > 2] or [l]
        hits = {c for t in words for c in by_last.get(t, ()) if (off.split(rows[c - 1][2])[0] or " ")[0] == f[0]}
        if len(hits) == 1:
            fold(e, hits.pop())
            m += 1
    left = sum(1 for e in voters if e not in g.remap and rows[e - 1][1] == "official")
    log(f"  people merged: {n} candidates with a second filer id, {m} lawmakers from roll calls; "
        f"{left} roll-call names still without a campaign")


def main(argv=None):
    import argparse
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("nightly", nargs="?", default="campaigns.db.gz", help="nightly campaigns.db(.gz)")
    p.add_argument("out", nargs="?", default="graph.db")
    p.add_argument("--stage", help="stage.duckdb from influence.stage_calaccess (full CAL-ACCESS export)")
    p.add_argument("--behested", help="FPPC BehestedPayments.xls")
    p.add_argument("--bills", help="bills.duckdb from influence.stage_bills (leginfo bills and votes)")
    p.add_argument("--nonprofits", help="nonprofits.json from influence.nonprofits or influence.nonprofits_bulk")
    p.add_argument("--positions", help="positions.duckdb from influence.stage_analyses (support/opposition)")
    p.add_argument("--fec", help="fec.duckdb from influence.stage_fec (federal contributions, PACs, candidates)")
    p.add_argument("--lda", help="lda.duckdb from influence.stage_lda (federal lobbying for California clients)")
    p.add_argument("--irs527", help="irs527.duckdb from influence.stage_527 (IRS political organizations)")
    p.add_argument("--fiscal", help="fiscal.duckdb from influence.stage_fiscal (state payments to vendors)")
    p.add_argument("--local", help="local.duckdb from influence.stage_local (San Francisco and Los Angeles filings)")
    p.add_argument("--grants", help="grants.duckdb from influence.stage_grants (California Grants Portal awards)")
    p.add_argument("--cities", help="cities.duckdb from influence.stage_cities (Oakland and San Diego city filings)")
    p.add_argument("--usaspending", help="usaspending.duckdb from influence.stage_usaspending (federal awards in California)")
    p.add_argument("--f700", help="f700.duckdb from influence.stage_f700 (officials' Form 700 statements)")
    p.add_argument("--f410", help="f410.duckdb from influence.stage_f410 (committee officers, sponsors and measures)")
    p.add_argument("--slate", help="slate.duckdb from influence.stage_slate (slate mailer organizations)")
    p.add_argument("--earmarks", help="earmarks.duckdb from influence.stage_earmarks (Budget Act legislative priorities)")
    p.add_argument("--revoked", help="revoked.duckdb from influence.stage_revoked (IRS automatic revocations)")
    p.add_argument("--ld203", help="ld203.duckdb from influence.stage_ld203 (lobbyists' payments honoring members of Congress)")
    p.add_argument("--fppc", help="fppc.duckdb from influence.stage_fppc (FPPC enforcement fines)")
    p.add_argument("--gaps", help="gaps.duckdb from influence.stage_gaps (loans, payments to influence, sub-vendors)")
    p.add_argument("--cities2", help="cities2.duckdb from influence.stage_cities2 (San Diego orders, SF Form 700s and approvals, LA awards)")
    p.add_argument("--state2", help="state.duckdb from influence.stage_state (state contracts approved without bidding)")
    p.add_argument("--federal2", help="federal2.duckdb from influence.stage_federal2 (out-of-state donors, money between federal committees)")
    p.add_argument("--public", help="public.duckdb from influence.stage_public (city payments, bonds, appointments, charity "
                                    "registry, San Francisco contractor filings, federal committee spending)")
    p.add_argument("--next", help="folder of the stages influence.load_next reads (health, contractors, counties, credits, pensions, utilities)")
    p.add_argument("--as-of", help="date of the CAL-ACCESS export, recorded in meta")
    a = p.parse_args(argv)
    src = open_source(a.nightly)
    g = Graph(a.out)
    meta = {}
    built = src.execute("SELECT value FROM meta WHERE key='last_updated'").fetchone()
    meta["campaigns_last_updated"] = built[0] if built else ""
    load_campaigns(g, src, money=not a.stage)
    if a.stage:
        from .load_calaccess import load_calaccess
        load_calaccess(g, a.stage, gaps=a.gaps)
        meta["calaccess_staged"] = "yes"
    if a.behested:
        from .load_extra import load_behested
        load_behested(g, a.behested)
        meta["behested_source"] = os.path.basename(a.behested)
    if a.bills:
        from .load_extra import load_bills
        load_bills(g, a.bills)
    if a.positions:
        from .load_extra import load_positions
        load_positions(g, a.positions)
    if a.fec:
        from .load_fec import load_fec
        load_fec(g, a.fec, more=a.federal2)
        meta["fec"] = "yes"
    if a.lda:
        from .load_lda import load_lda
        load_lda(g, a.lda)
        meta["lda"] = "yes"
    if a.ld203:    # after the FEC candidates and the LDA registrants and lobbyists it joins
        from .load_ld203 import load_ld203
        load_ld203(g, a.ld203)
        meta["ld203"] = "yes"
    if a.irs527:
        from .load_527 import load_527
        load_527(g, a.irs527)
        meta["irs527"] = "yes"
    if a.fiscal:
        from .load_fiscal import load_fiscal
        load_fiscal(g, a.fiscal)
        meta["fiscal"] = "yes"
    if a.grants:   # after fiscal: departments are matched to the fiscal department nodes
        from .load_grants import load_grants
        load_grants(g, a.grants)
        meta["grants"] = "yes"
    if a.local:
        from .load_local import load_local
        load_local(g, a.local)
        meta["local"] = "yes"
    if a.cities:
        from .load_cities import load_cities
        load_cities(g, a.cities)
        meta["cities"] = "yes"
    if a.usaspending:
        from .load_usaspending import load_usaspending
        load_usaspending(g, a.usaspending)
        meta["usaspending"] = "yes"
    if a.f700:
        from .load_f700 import load_f700
        load_f700(g, a.f700)
        meta["f700"] = "yes"
    if a.f410:
        from .load_f410 import load_f410, fix_seat_labels
        load_f410(g, a.f410)
        fix_seat_labels(g, a.f410)
        meta["f410"] = "yes"
    if a.slate:    # after the 527, city and Form 410 loads: payments are checked against those reports
        from .load_slate import load_slate
        load_slate(g, a.slate)
        meta["slate"] = "yes"
    if a.earmarks:  # after fiscal and grants: departments join their agency nodes
        from .load_earmarks import load_earmarks
        load_earmarks(g, a.earmarks)
        meta["earmarks"] = "yes"
    if a.public:    # before the 990 workups, so groups it adds get theirs; it reads the EINs of the JSON itself
        from .load_public import load_public
        load_public(g, a.public)
        meta["public"] = "yes"
    if a.state2:    # after fiscal: departments join their agency nodes
        from .load_more import load_state
        load_state(g, a.state2)
        meta["state2"] = "yes"
    if a.cities2:   # after the city checkbooks and Form 126 filings it fills in
        from .load_more import load_cities2
        load_cities2(g, a.cities2)
        meta["cities2"] = "yes"
    if a.next:      # after fiscal and the city files: public bodies join the nodes they already have
        from .load_next import load_next
        meta["next"] = ",".join(load_next(g, a.next))
    if a.gaps:
        from .load_more import load_gaps
        load_gaps(g, a.gaps)
        meta["gaps"] = "yes"
    if a.nonprofits:
        # after every source that adds organizations (state vendors, grantees, federal recipients, 527 groups...), so
        # each group matched to an IRS return gets its officers, grants and schedules; before the revocations, which
        # read these ties too. A Schedule C payment finds its political organization by the EIN the filer gave.
        from .load_extra import load_nonprofits
        load_nonprofits(g, a.nonprofits)
    if a.public:
        from .load_public import load_registry
        load_registry(g, a.public, a.nonprofits)
    if a.revoked:   # after every money source: it reads their ties to find money moved after a revocation
        from .load_revoked import load_revoked
        load_revoked(g, a.revoked, nonprofits=a.nonprofits)
        meta["revoked"] = "yes"
    if a.as_of:
        meta["calaccess_export"] = a.as_of
    if a.stage:
        merge_people(g)
    if a.stage:     # after every loader that adds names, before the fines, which are matched by full name
        from .identity import join_all
        join_all(g, a.nonprofits)
        from .ties import load_ties
        load_ties(g, a.stage)
        if a.next:
            from .load_next import link_owners
            link_owners(g)
        meta["ties"] = "yes"
    if a.fppc:      # after merge_people: respondents are matched to candidates and officials by full name
        from .load_fppc import load_fppc
        load_fppc(g, a.fppc)
        meta["fppc"] = "yes"
    print("writing graph ...")
    g.finish(meta)
    for k, n in g.db.execute("SELECT kind, COUNT(*) FROM entities GROUP BY kind"):
        print(f"{k:10} {n:>10,}")
    for k, n, t in g.db.execute("SELECT type, COUNT(*), SUM(amount) FROM edges GROUP BY type"):
        print(f"{k:10} {n:>10,} ${t or 0:>17,.0f}")


if __name__ == "__main__":
    main()
