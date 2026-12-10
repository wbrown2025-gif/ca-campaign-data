"""Export the whole influence graph as static, sharded files for the browser explorer.

    python -m influence.export_full graph.db bills.duckdb OUTDIR

Writes, gzip-compressed:
  names.txt.gz      one line per entity in rank order: kind code, name, city (tab separated)
  adj/NNN.json.gz   adjacency shards: {"start": first rank, "e": [entity, ...]}
  manifest.json     shard start ranks, link vocabulary, build info

Entities are renumbered 0..N by importance (money moved plus number of links), so the
browser's search shows the biggest matches first. Each entity's links are grouped by
type and direction; a group keeps its CAP largest links and reports the count and total
of the whole group, so a committee with 90,000 donors still shows every donor's sum.
"""
import gzip, json, os, re, sqlite3, sys, time

import duckdb
import pandas as pd

CAP = 250
SHARD_BYTES = 3_000_000
KIND = {"person": "p", "org": "o", "committee": "c", "candidate": "k", "firm": "f",
        "official": "l", "bill": "b", "measure": "m"}
TYPES = ["gave", "paid", "hired", "employs", "lobbied", "behested", "requested",
         "behest_payer", "gift", "ie_support", "ie_oppose", "controls", "authored",
         "voted_yes", "voted_no", "grant", "related"]
BILL_NAME = re.compile(r"^([A-Z0-9]+?)\s+(\d+)\s+\((\d{4})-")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


def ymd(s):
    if not s or len(s) < 10:
        return 0
    try:
        return int(s[:4] + s[5:7] + s[8:10])
    except ValueError:
        return 0


def main(argv=None):
    graph, bills_db, out = (argv or sys.argv[1:])[:3]
    os.makedirs(os.path.join(out, "adj"), exist_ok=True)
    g = sqlite3.connect(graph)
    d = duckdb.connect()
    d.execute("SET memory_limit='10GB'")

    log("reading links")
    links = pd.read_sql("select src, dst, type, total, n, first_date, last_date from links", g)
    d.register("links_df", links)
    d.execute("create table links as select * from links_df")
    d.unregister("links_df"); del links

    log("reading filing ids")
    fid = pd.read_sql("select src, dst, type, max(filing_id) f from edges "
                      "where filing_id is not null and filing_id != '' group by 1,2,3", g)
    d.register("fid_df", fid)
    d.execute("create table fid as select * from fid_df")
    d.unregister("fid_df"); del fid

    log("reading entities")
    ents = pd.read_sql("select id, kind, name, city, ext_id, detail from entities", g)
    d.register("ents_df", ents)
    d.execute("create table ents as select * from ents_df")
    d.unregister("ents_df"); del ents

    log("ranking")
    d.execute("""
      create table rank as
      with s as (
        select id, sum(coalesce(total,0)) money, count(*) deg from (
          select src id, total from links union all select dst id, total from links) group by id)
      select s.id, row_number() over (order by money + 500*deg desc, s.id) - 1 r
      from s join ents using (id)""")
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

    log("names")
    rows = d.execute("""select r.r, e.kind, e.name, coalesce(e.city,''), coalesce(e.detail,''),
                               coalesce(e.ext_id,'')
                        from rank r join ents e using (id) order by r.r""").fetchall()
    info = []
    with gzip.open(os.path.join(out, "names.txt.gz"), "wt", encoding="utf-8", compresslevel=9) as f:
        for r, kind, name, city, detail, ext in rows:
            clean = lambda s: s.replace("\t", " ").replace("\n", " ").strip()
            f.write(f"{KIND.get(kind, 'o')}\t{clean(name)}\t{clean(city).title()}\n")
            extra = {}
            if detail:
                extra["d"] = detail
            if ext:
                extra["x"] = ext
            if kind == "bill":
                m = BILL_NAME.match(name)
                if m:
                    t = titles.get((m.group(1), int(m.group(2)), int(m.group(3))))
                    if t:
                        extra["t"], extra["st"], extra["au"] = t
            info.append(extra)
    del rows

    log("grouping links")
    tcode = {t: i for i, t in enumerate(TYPES)}
    d.execute("""
      create table dir as
      select ra.r me, rb.r other, l.type, 0 dir, l.total, l.n, l.first_date, l.last_date, f.f
        from links l join rank ra on ra.id = l.src join rank rb on rb.id = l.dst
        left join fid f on f.src = l.src and f.dst = l.dst and f.type = l.type
      union all
      select rb.r me, ra.r other, l.type, 1 dir, l.total, l.n, l.first_date, l.last_date, f.f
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
    d.execute("drop table dir")

    log("writing shards")
    groups = {}
    for me, t, di, cnt, tot in d.execute("select * from grp order by me").fetchall():
        groups.setdefault(me, []).append([tcode.get(t, 0), di, cnt, round(tot or 0)])
    cur = d.execute("""select me, type, dir, other, total, n, first_date, last_date, f
                       from top order by me, type, dir, k""")
    starts, shard, size, idx = [], [], 0, 0
    pending = {}

    def flush():
        nonlocal shard, size, idx
        if not shard:
            return
        path = os.path.join(out, "adj", f"{idx:03d}.json.gz")
        with gzip.open(path, "wt", encoding="utf-8", compresslevel=9) as f:
            json.dump({"start": starts[-1], "e": shard}, f, separators=(",", ":"))
        idx += 1
        shard, size = [], 0

    def emit(me, rowsets):
        nonlocal size
        if not shard:
            starts.append(me)
        rec = dict(info[me])
        gs = []
        for code, di, cnt, tot in groups.get(me, []):
            gs.append([code, di, cnt, tot, rowsets.get((code, di), [])])
        rec["g"] = gs
        s = json.dumps(rec, separators=(",", ":"))
        shard.append(rec)
        size += len(s)
        if size >= SHARD_BYTES:
            flush()

    nxt = 0
    curme, rowsets = None, {}
    while True:
        batch = cur.fetchmany(200_000)
        for me, t, di, other, total, nn, fd, ld, f in batch:
            if me != curme:
                if curme is not None:
                    while nxt < curme:
                        emit(nxt, {}); nxt += 1
                    emit(curme, rowsets); nxt = curme + 1
                curme, rowsets = me, {}
            row = [other, round(total) if total is not None else None, nn or 1, ymd(fd), ymd(ld)]
            if f:
                row.append(f)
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
    manifest = {"n": n, "starts": starts, "types": TYPES, "kinds": KIND, "cap": CAP, "totals": totals, "kind_counts": kinds,
                "built": time.strftime("%Y-%m-%d"), "meta": meta}
    # handy entry points for the page
    for key, sql in [("bollinger_firm", "select id from entities where kind='firm' and ext_id='1415775'"),
                     ("bollinger_person", "select id from entities where kind='person' and ext_id='1342955'")]:
        r = g.execute(sql).fetchone()
        if r and r[0] in ranks:
            manifest[key] = ranks[r[0]]
    with open(os.path.join(out, "manifest.json"), "w") as f:
        json.dump(manifest, f, separators=(",", ":"))
    log("done:", idx, "shards")


if __name__ == "__main__":
    main()
