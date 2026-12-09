"""Build graph.db from the nightly campaigns.db.

Usage: python -m influence.build_graph [campaigns.db|campaigns.db.gz] [graph.db]

Each loader below turns one source table into entities and edges. New sources
(lobbying, behested payments, 990s) add a loader here and nothing else changes.
"""
import gzip, os, shutil, sqlite3, sys, tempfile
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

    def edge(self, src, dst, type_, amount=None, date=None, category=None, note=None, source="", filing_id=None):
        if src and dst and src != dst:
            self.edges.append((src, dst, type_, amount, clean_date(date), category, note, source, filing_id))

    def finish(self, meta):
        db = self.db
        for r in self.rows:  # display name = most common spelling
            if self.names[r[0]] and r[1] in ("org", "person"):
                r[2] = self.names[r[0]].most_common(1)[0][0]
        db.executemany("INSERT INTO entities VALUES (?,?,?,?,?,?,?,?)", self.rows)
        db.executemany("INSERT INTO aliases(entity_id,raw_name,source,n) VALUES (?,?,?,?)",
                       [(e, raw, s, n) for (e, raw, s), n in self.alias.items()])
        db.executemany("INSERT INTO edges(src,dst,type,amount,date,category,note,source,filing_id) "
                       "VALUES (?,?,?,?,?,?,?,?,?)", self.edges)
        db.execute("""INSERT INTO links SELECT src,dst,type,SUM(amount),COUNT(*),MIN(date),MAX(date)
                      FROM edges GROUP BY src,dst,type""")
        db.execute("INSERT INTO entity_fts(rowid,name) SELECT id,name FROM entities")
        db.executemany("INSERT INTO meta VALUES (?,?)", list(meta.items()))
        db.commit()
        db.execute("ANALYZE")
        db.commit()


def load_campaigns(g, src):
    """Candidates, their committees, contributions, payments and independent expenditures."""
    S = "campaigns.db"
    races = {r[0]: (r[1], r[2]) for r in src.execute("SELECT race_id, office, district FROM races")}

    def office(rid):
        o, d = races.get(rid, ("", ""))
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


def main(argv=None):
    argv = argv or sys.argv[1:]
    src_path = argv[0] if argv else "campaigns.db.gz"
    out = argv[1] if len(argv) > 1 else "graph.db"
    src = open_source(src_path)
    g = Graph(out)
    load_campaigns(g, src)
    built = src.execute("SELECT value FROM meta WHERE key='last_updated'").fetchone()
    g.finish({"campaigns_last_updated": built[0] if built else ""})
    for k, n in g.db.execute("SELECT kind, COUNT(*) FROM entities GROUP BY kind"):
        print(f"{k:10} {n:>8,}")
    for k, n, t in g.db.execute("SELECT type, COUNT(*), SUM(amount) FROM edges GROUP BY type"):
        print(f"{k:10} {n:>8,} ${t or 0:>15,.0f}")


if __name__ == "__main__":
    main()
