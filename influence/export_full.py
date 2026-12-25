"""Export the whole influence graph as static, sharded files for the browser explorer.

    python -m influence.export_full graph.db bills.duckdb OUTDIR

Writes, gzip-compressed:
  names.txt.gz      one line per entity in rank order: kind code, name, city (tab separated)
  names/            the same names split for the page: h0, h1 and cNN.txt.gz (see influence/name_chunks.py)
  adj/NNN.json.gz   adjacency shards: {"start": first rank, "e": [entity, ...]}; each link group's rows are packed
                    column by column (see pack_rows) and the page unpacks them
  manifest.json     shard start ranks, link vocabulary, build info

Entities are renumbered 0..N by importance (money moved plus number of links), so the
browser's search shows the biggest matches first. Each entity's links are grouped by
type and direction; a group keeps its CAP largest links and reports the count and total
of the whole group, so a committee with 90,000 donors still shows every donor's sum.
"""
import datetime, gzip, json, os, re, sqlite3, sys, time

import duckdb
import pandas as pd

CAP = 250
SHARD_BYTES = 3_000_000
KIND = {"person": "p", "org": "o", "committee": "c", "candidate": "k", "firm": "f",
        "official": "l", "bill": "b", "measure": "m", "agency": "a"}
TYPES = ["gave", "paid", "hired", "employs", "lobbied", "behested", "requested",
         "behest_payer", "gift", "ie_support", "ie_oppose", "controls", "authored",
         "voted_yes", "voted_no", "grant", "related", "supported", "opposed",
         "fed_gave", "sponsors", "state_paid",
         # newer sources; the explorer reads labels by name from manifest.types, so new types go at the end
         "officer", "awarded", "holds", "income", "position", "slate_support", "slate_oppose",
         "earmarked", "fined", "revoked", "honored", "paid_527", "insider_deal",
         "city_paid", "bond_work", "appointed", "serves", "raised_for", "registry", "subcontract", "family",
         "loaned", "passed_on", "contracted", "public_match", "leases", "staff_of", "same_person", "staff_gave",
         "owns", "facility_role", "credited", "housing_credit", "taken_back", "fund_fees", "utility_paid"]
NOTE_TYPES = ("paid", "hired", "employs", "behested", "requested", "behest_payer", "gift", "grant",
              "supported", "opposed", "related", "ie_support", "ie_oppose", "lobbied",
              "fed_gave", "sponsors", "state_paid", "officer", "awarded", "holds", "income", "position",
              "slate_support", "slate_oppose", "earmarked", "fined", "revoked", "honored", "paid_527", "insider_deal",
              "city_paid", "bond_work", "appointed", "serves", "raised_for", "registry", "subcontract", "family",
              "loaned", "passed_on", "contracted", "public_match", "leases", "staff_of", "same_person", "staff_gave",
              "owns", "facility_role", "credited", "housing_credit", "taken_back", "fund_fees", "utility_paid")
CAT_TYPES = ("paid", "state_paid", "fed_gave", "hired", "lobbied", "awarded",
             "holds", "income", "position", "honored", "bond_work", "appointed", "raised_for", "registry",
             "loaned", "passed_on", "contracted", "same_person",
             "owns", "facility_role", "credited", "housing_credit", "taken_back", "fund_fees", "utility_paid")   # rows also carry the category
SPEND = {"paid": ("so", "si"), "state_paid": ("go", "gi")}         # totals by category, out and in
BILL_NAME = re.compile(r"^([A-Z0-9]+?)\s+(\d+)\s+\((\d{4})-")


# Row order of the explorer: money moved plus $500 per tie, summed in whole cents so the order is the same
# on every run (float sums can come out in a different order and swap near-equal rows).
RANK_SQL = """
  create table rank as
  with s as (
    select id, sum(cast(round(coalesce(total,0)*100) as BIGINT)) cents, count(*) deg from (
      select src id, case when type in ('contracted', 'passed_on', 'taken_back') then 0 else total end total from links union all
      select dst id, case when type in ('contracted', 'passed_on', 'taken_back') then 0 else total end from links) group by id)
  select s.id, row_number() over (order by cents + 50000*deg desc, s.id) - 1 r
  from s join ents using (id)"""


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


def ymd(s):
    if not s or len(s) < 10:
        return 0
    try:
        return int(s[:4] + s[5:7] + s[8:10])
    except ValueError:
        return 0


EPOCH = datetime.date(1980, 1, 1)
FEC_COMMITTEE = re.compile(r"^C\d{8}$")


def day(y):
    """A yyyymmdd number as days since 1979-12-31 (1 = Jan 1, 1980); 0 for no date; None for a date the scheme
    can't hold (before 1980 or not a real date), which pack_rows then keeps as it was."""
    if not y:
        return 0
    try:
        d = datetime.date(y // 10000, y // 100 % 100, y % 100)
    except ValueError:
        return None
    return (d - EPOCH).days + 1 if d >= EPOCH else None


def pack_rows(rows):
    """One link group's rows, [other, amount, n, first, last, filing, note, category], packed column by column,
    which compresses about a fifth smaller than row by row:
      o  the other entities' ranks, sorted, each as its gap from the one before
      a  amounts; n  link counts (left out when all 1)
      d  first dates as day numbers (see day); e  last dates as days after the first (absolute when there is
         no first date); a date day() can't hold stays a yyyymmdd string
      f  filing ids (all-digit ones up to 15 digits as numbers); t  notes; c  categories
    A column that is all empty is left out. The page rebuilds the rows and sorts them back into the export's
    order: amount, then last date, newest first, then rank."""
    rows = sorted(rows, key=lambda r: r[0])
    col = lambda i, dflt=None: [r[i] if len(r) > i else dflt for r in rows]
    out, prev, gaps = {}, 0, []
    for r in rows:
        gaps.append(r[0] - prev)
        prev = r[0]
    out["o"] = gaps
    a = col(1)
    if any(x is not None for x in a):
        out["a"] = a
    n = col(2, 1)
    if any(x != 1 for x in n):
        out["n"] = n
    d, e = [], []
    for y0, y1 in zip(col(3, 0), col(4, 0)):
        a0, b0 = day(y0), day(y1)
        x = str(y0) if a0 is None else a0
        d.append(x)
        e.append(str(y1) if b0 is None else (b0 - x if isinstance(x, int) and x > 0 and b0 > 0 else b0))
    if any(d):
        out["d"] = d
    if any(e):
        out["e"] = e
    f = [int(x) if isinstance(x, str) and x.isdigit() and len(x) <= 15 and x[0] != "0" else x for x in col(5)]
    if any(x is not None for x in f):
        out["f"] = f
    t = col(6)
    if any(x is not None for x in t):
        out["t"] = t
    c = col(7)
    if any(x is not None for x in c):
        out["c"] = c
    return out


def main(argv=None):
    graph, bills_db, out = (argv or sys.argv[1:])[:3]
    os.makedirs(os.path.join(out, "adj"), exist_ok=True)
    g = sqlite3.connect(graph)
    unknown = [t for (t,) in g.execute("select distinct type from links").fetchall() if t not in TYPES]
    if unknown:   # an unlisted type would be shown as a donation
        raise SystemExit(f"link types missing from TYPES: {unknown}")
    d = duckdb.connect()
    d.execute(f"SET memory_limit='{os.environ.get('INFLUENCE_MEM', '10GB')}'")

    log("reading links")
    links = pd.read_sql("select src, dst, type, total, n, first_date, last_date from links", g)
    d.register("links_df", links)
    d.execute("create table links as select * from links_df")
    d.unregister("links_df"); del links

    log("reading filing ids")
    types_sql = ",".join(f"'{t}'" for t in NOTE_TYPES)
    d.execute("create table ed (src BIGINT, dst BIGINT, type VARCHAR, amount DOUBLE, note VARCHAR, category VARCHAR, filing_id VARCHAR)")
    for chunk in pd.read_sql(f"""select src, dst, type, amount, note, category, filing_id from edges
                                 where type in ({types_sql}) or (filing_id is not null and filing_id != '')""",
                             g, chunksize=1_000_000):
        d.register("ch", chunk)
        d.execute("insert into ed select * from ch")
        d.unregister("ch")
    d.execute("""create table fid as select src, dst, type,
                   max(case when filing_id != '' then filing_id end) f,
                   arg_max(note, coalesce(amount, 0)) filter (where note is not null) note,
                   arg_max(category, coalesce(amount, 0)) filter (where category is not null) cat
                 from ed group by 1,2,3""")
    d.execute("drop table ed")

    log("reading entities")
    ents = pd.read_sql("select id, kind, name, city, ext_id, detail from entities", g)
    d.register("ents_df", ents)
    d.execute("create table ents as select * from ents_df")
    d.unregister("ents_df"); del ents

    log("ranking")
    d.execute(RANK_SQL)
    n = d.execute("select count(*) from rank").fetchone()[0]
    log("entities with links:", n)

    # bill titles
    titles = {}
    try:
        b = duckdb.connect(bills_db, read_only=True)
        for s, k, num, t, st, au in b.execute(
                "select session, kind, num, title, status, author from bills").fetchall():
            titles[(k, num, s)] = (t or "", st or "", au or "")
    except Exception as e:  # bills are optional
        log("no bill titles:", e)

    tagged = {}
    try:   # industry tags from influence.industries, when that step has run
        for eid, tag, why in g.execute("select id, tag, why from tags order by id, tag"):
            tagged.setdefault(eid, []).append([tag, why])
    except sqlite3.OperationalError:
        log("no industry tags in this graph")

    # what a family gave and spent on politics together: the hub and every relative its 'family' links name. City
    # departments and a person's own trusts are left out of the sum's label, not of the links.
    fam = {r[0]: r[1:] for r in d.execute("""
        with f as (select src hub, dst m from links where type = 'family'
                     and src not in (select src from fid where type = 'family' and note = 'city department')
                   union select distinct src, src from links where type = 'family'
                     and src not in (select src from fid where type = 'family' and note = 'city department')),
             o as (select src, sum(total) filter (where type in ('gave', 'fed_gave')) g,
                          sum(total) filter (where type in ('ie_support', 'ie_oppose')) i,
                          sum(total) filter (where type = 'hired') h from links group by 1)
        select hub, count(*), round(sum(coalesce(g, 0))), round(sum(coalesce(i, 0))), round(sum(coalesce(h, 0)))
        from f left join o on o.src = f.m group by 1""").fetchall()}
    log("names")
    rows = d.execute("""select r.r, e.kind, e.name, coalesce(e.city,''), coalesce(e.detail,''),
                               coalesce(e.ext_id,''), e.id
                        from rank r join ents e using (id) order by r.r""").fetchall()
    info = []
    with gzip.open(os.path.join(out, "ids.txt.gz"), "wt", encoding="utf-8") as f:
        for (gid,) in d.execute("select id from rank order by r").fetchall():
            f.write(f"{gid}\n")
    with gzip.open(os.path.join(out, "names.txt.gz"), "wt", encoding="utf-8", compresslevel=9) as f:
        for r, kind, name, city, detail, ext, gid in rows:
            clean = lambda s: s.replace("\t", " ").replace("\n", " ").strip()
            f.write(f"{KIND.get(kind, 'o')}\t{clean(name)}\t{clean(city).title()}\n")
            extra = {}
            if detail:
                extra["d"] = detail
            if ext:
                extra["x"] = ext
            if gid in fam:
                extra["fm"] = [int(x) for x in fam[gid]]
            if gid in tagged:
                extra["i"] = tagged[gid]
            if kind == "bill":
                m = BILL_NAME.match(name)
                if m:
                    t = titles.get((m.group(1), int(m.group(2)), int(m.group(3))))
                    if t:
                        extra["t"], extra["st"], extra["au"] = t
            info.append(extra)
    from .name_chunks import write_aka
    write_aka(g, [(r[0], r[1], r[2], r[6]) for r in rows], out)
    del rows

    npro = {}
    if len(argv or sys.argv[1:]) > 3:
        np_path = (argv or sys.argv[1:])[3]
        ids = {}
        for eid, norm in g.execute("select id, norm from entity_keys where kind='org'"):
            ids[norm] = eid
        r_of = dict(d.execute("select id, r from rank").fetchall())
        keep = ("ein", "name", "kind", "city", "state", "ntee", "ruling", "form", "year", "revenue", "expenses", "assets",
                "contributions", "program_revenue", "grants_paid", "salaries", "employees", "mission", "website",
                "bmf_revenue", "bmf_assets", "private_foundation", "grants_count", "lobbying_irs", "political_irs",
                # 990 money lines, board and balance-sheet items (influence.nonprofits_bulk PARSER 2)
                "gov_grants", "fed_campaigns", "dues", "related_in", "noncash", "invest_income", "fundraising_exp",
                "prof_fundraising", "net_assets", "volunteers", "board", "board_indep", "over_100k", "contractors_100k",
                "nondeductible", "spent_527", "grants_orgs", "grants_people", "grants_foreign", "officer_pay",
                "lobbying_fees", "officials_travel", "affiliates_paid", "advertising", "fundraising_fees", "program_exp",
                "mgmt_exp", "fundraising_col", "events_net", "events_gross", "events_contrib", "loans_from_insiders",
                "loans_to_insiders", "principal_officer", "subsection", "period_end", "object_id")
        R0 = lambda x: round(x) if isinstance(x, float) else x
        for rec in json.load(open(np_path)):
            eid = ids.get(rec.get("norm"))
            if eid in r_of:
                p = {k: R0(rec[k]) for k in keep if rec.get(k) not in (None, "", [], False)}
                # the ten best paid; the page lists the rest from the officer links (filing id = object_id)
                offs = sorted(rec.get("officers", []), key=lambda o: -((o.get("comp") or 0) + (o.get("rel_comp") or 0)))
                p["officers"] = [[o["name"], o.get("title"), round(o.get("comp") or 0), o.get("roles") or "",
                                  round(o.get("rel_comp") or 0)] for o in offs[:10]]
                if len(offs) > 10:
                    p["officers_n"] = len(offs)
                p["contractors"] = [[c["name"], c.get("services"), round(c.get("amount") or 0)] for c in rec.get("contractors", [])[:8]]
                if rec.get("mission"):
                    p["mission"] = rec["mission"][:400]
                fl = {k: 1 for k, v in (rec.get("flags") or {}).items() if v}
                for k in ("coi_policy", "whistleblower", "audited"):     # these matter when the answer is no
                    if (rec.get("flags") or {}).get(k) is False:
                        fl["no_" + k] = 1
                    fl.pop(k, None)
                if fl:
                    p["flags"] = fl
                if rec.get("notes"):
                    p["notes"] = {k: v[:500] for k, v in rec["notes"].items() if (rec.get("flags") or {}).get(k)}
                    if not p["notes"]:
                        del p["notes"]
                nosee = lambda t: "" if re.match(r"^\s*(SEE|REFER)\b", t or "", re.I) else (t or "")   # 'See Part V'
                ins = [[i["kind"], i.get("name") or "", nosee(i.get("rel"))[:200], nosee(i.get("desc"))[:240],
                        round(i.get("amount") or 0), round(i.get("balance") or 0) if i["kind"] == "loan" else 0,
                        1 if i.get("default") else 0] for i in rec.get("insiders", [])[:15]]
                if ins:
                    p["insiders"] = ins
                pol = [[x["name"], x.get("ein") or "", ", ".join(y for y in (x.get("city"), x.get("state")) if y),
                        round(x.get("paid") or 0), round(x.get("passed") or 0)] for x in rec.get("pol527", [])[:15]]
                if pol:
                    p["pol527"] = pol
                fr = [[x["name"], x.get("activity") or "", round(x.get("gross") or 0), round(x.get("kept") or 0),
                       round(x.get("net") or 0)] for x in rec.get("fundraisers", [])[:8]]
                if fr:
                    p["fundraisers"] = fr
                money = {}
                for t in rec.get("related_tx", []):
                    k = (t["name"] or "").upper()
                    money.setdefault(k, {}).setdefault(t["code"], 0)
                    money[k][t["code"]] += t.get("amount") or 0
                rel = []
                for x in rec.get("related", [])[:400]:
                    mv = money.get((x["name"] or "").upper(), {})
                    rel.append([x["name"], x.get("kind") or "", x.get("code") or x.get("entity") or "",
                                x.get("domicile") or x.get("state") or "", 1 if (x.get("control") or "").lower() in ("true", "1", "x") else 0,
                                (x.get("activity") or "")[:80], {c: round(v) for c, v in mv.items() if v}])
                rel.sort(key=lambda r: (-sum(r[6].values()), r[1] != "exempt", r[0]))
                if rel:
                    p["related"] = rel[:15]
                    p["related_n"] = len(rec.get("related", []))
                ev = [[" / ".join(x.get("names") or []), round(x.get("gross") or 0), round(x.get("net") or 0)]
                      for x in rec.get("events", [])[:2] if x.get("gross")]
                if ev:
                    p["events"] = ev
                hist = [[h.get("year"), R0(h.get("revenue")), R0(h.get("expenses")), R0(h.get("assets")), R0(h.get("top_pay")),
                         R0(h.get("gov_grants")), R0(h.get("political_irs")), R0(h.get("lobbying_irs"))]
                        for h in rec.get("history", []) if h.get("year")]
                if hist:
                    p["history"] = hist
                npro[r_of[eid]] = p
        log("nonprofit profiles:", len(npro))

    log("grouping links")
    tcode = {t: i for i, t in enumerate(TYPES)}
    d.execute("""
      create table dir as
      select ra.r me, rb.r other, l.type, 0 dir, l.total, l.n, l.first_date, l.last_date, f.f, f.note, f.cat
        from links l join rank ra on ra.id = l.src join rank rb on rb.id = l.dst
        left join fid f on f.src = l.src and f.dst = l.dst and f.type = l.type
      union all
      select rb.r me, ra.r other, l.type, 1 dir, l.total, l.n, l.first_date, l.last_date, f.f, f.note, f.cat
        from links l join rank ra on ra.id = l.src join rank rb on rb.id = l.dst
        left join fid f on f.src = l.src and f.dst = l.dst and f.type = l.type""")
    d.execute("drop table links"); d.execute("drop table fid")
    d.execute("""
      create table grp as select me, type, dir, count(*) cnt, sum(coalesce(total,0)) tot
      from dir group by 1,2,3""")
    d.execute(f"""
      create table top as select * from (
        select *, row_number() over (partition by me, type, dir
               order by coalesce(total,0) desc, last_date desc nulls last, other) k
        from dir) where k <= {CAP}""")
    d.execute("create table top_all as select me, type, dir, total, cat from dir where type in ('paid', 'state_paid')")
    d.execute("drop table dir")

    log("writing shards")
    groups = {}
    for me, t, di, cnt, tot in d.execute("select * from grp order by me").fetchall():
        groups.setdefault(me, []).append([tcode.get(t, 0), di, cnt, round(tot or 0)])
    # spending broken out by expense category, both what an entity paid and what it was paid
    spend = {}
    for me, t, di, cat, tot, cnt in d.execute("""select me, type, dir, cat, sum(coalesce(total,0)), count(*) from top_all
                                                 group by 1,2,3,4""").fetchall():
        spend.setdefault(me, {}).setdefault(SPEND[t][di], []).append([cat or "", round(tot), cnt])
    cur = d.execute("""select me, type, dir, other, total, n, first_date, last_date, f, note, cat
                       from top order by me, type, dir, k""")
    build = time.strftime("%Y%m%d%H%M%S")      # in the manifest and every shard: a page left open notices an update
    starts, shard, size, idx = [], [], 0, 0
    pending = {}

    def flush():
        nonlocal shard, size, idx
        if not shard:
            return
        path = os.path.join(out, "adj", f"{idx:03d}.json.gz")
        with gzip.open(path, "wt", encoding="utf-8", compresslevel=9) as f:
            json.dump({"start": starts[-1], "b": build, "e": shard}, f, separators=(",", ":"))
        idx += 1
        shard, size = [], 0

    def emit(me, rowsets):
        nonlocal size
        if not shard:
            starts.append(me)
        rec = dict(info[me])
        gs = []
        for code, di, cnt, tot in groups.get(me, []):
            rows = rowsets.get((code, di), [])
            gs.append([code, di, cnt, tot, pack_rows(rows) if rows else []])
        rec["g"] = gs
        if me in spend:
            rec.update(spend[me])
        if me in npro:
            rec["np"] = npro[me]
        s = json.dumps(rec, separators=(",", ":"))
        shard.append(rec)
        size += len(s)
        if size >= SHARD_BYTES:
            flush()

    nxt = 0
    curme, rowsets = None, {}
    while True:
        batch = cur.fetchmany(200_000)
        for me, t, di, other, total, nn, fd, ld, f, note, cat in batch:
            if me != curme:
                if curme is not None:
                    while nxt < curme:
                        emit(nxt, {}); nxt += 1
                    emit(curme, rowsets); nxt = curme + 1
                curme, rowsets = me, {}
            if t == "fed_gave" and di == 0 and f:
                # a donor's federal gift: the receipt is the FEC's list of this donor's gifts to the committee (the
                # page builds it from the committee's id), which packs far smaller than one image number per gift;
                # the committee's own page keeps each gift's image number
                cx = info[other].get("x", "") if other < len(info) else ""
                if FEC_COMMITTEE.match(cx):
                    f = cx
            row = [other, round(total) if total is not None else None, nn or 1, ymd(fd), ymd(ld), f or None]
            if t in NOTE_TYPES:
                txt = (note or "").strip()
                if t == "paid" and cat and not txt:
                    txt = cat
                row.append(txt[:90] or None)
                if t in CAT_TYPES:
                    row.append((cat or "")[:60] or None)
            while row and row[-1] is None:
                row.pop()
            rowsets.setdefault((tcode.get(t, 0), di), []).append(row)
        if not batch:
            break
    if curme is not None:
        while nxt < curme:
            emit(nxt, {}); nxt += 1
        emit(curme, rowsets); nxt = curme + 1
    while nxt < n:
        emit(nxt, {}); nxt += 1
    flush()

    meta = dict(g.execute("select key, value from meta").fetchall())
    totals = {t: [c, round(v or 0)] for t, c, v in
              g.execute("select type, count(*), sum(total) from links group by type").fetchall()}
    kinds = dict(g.execute("select kind, count(*) from entities group by kind").fetchall())
    ranks = dict(d.execute("select id, r from rank").fetchall())
    from .industries import LABELS
    manifest = {"n": n, "starts": starts, "types": TYPES, "kinds": KIND, "cap": CAP, "totals": totals, "kind_counts": kinds,
                "built": time.strftime("%Y-%m-%d"), "build": build, "meta": meta, "tags": LABELS}
    # handy entry points for the page
    for key, sql in [("bollinger_firm", "select id from entities where kind='firm' and ext_id='1415775'"),
                     ("bollinger_person", "select id from entities where kind='person' and ext_id='1342955'")]:
        r = g.execute(sql).fetchone()
        if r and r[0] in ranks:
            manifest[key] = ranks[r[0]]
    with open(os.path.join(out, "manifest.json"), "w") as f:
        json.dump(manifest, f, separators=(",", ":"))
    # the page loads names a piece at a time: a small head first, then chunks (adds "nm" to the manifest)
    from .name_chunks import write as write_name_chunks
    write_name_chunks(out)
    log("done:", idx, "shards")


if __name__ == "__main__":
    main()
