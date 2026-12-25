"""Patterns worth a look: ties that only show up when filings are put side by side.

  vm   money around votes: gifts to a legislator's committees within 30 days, before or after, of that
       legislator's recorded vote on a bill the donor lobbied on or took a public side on
  sv   shared vendors: a vendor paid by a candidate's own committees and also by an outside group that
       spent money to support that candidate
  bu   coworker bundles: five or more people naming the same employer who each gave $500 or more to one
       candidate's committee on the same day (state filings)
  llc  LLC clusters: three or more differently named LLCs giving to one committee on the same day
       (state filings)
  dm   hidden-donor money: how much of a committee's money came from 501(c)(4) and 501(c)(6) groups, which
       do not have to make their donors public, either directly or one step back through another committee
  dmi  the same for the outside groups that spent money to support a candidate

None of these shows wrongdoing on its own; each is a place to start reading the filings.

The output is keyed by the explorer's row numbers, so build it from the graph.db the export used:
  python -m influence.patterns graph.db stage.duckdb EXPORT_DIR
It reads the row of every name from EXPORT_DIR/ids.txt.gz, then writes EXPORT_DIR/patterns.json.gz.
The newer finders (patterns_f410, patterns_awards, patterns_votes, patterns_people, patterns_f700, patterns_bills,
patterns_slate) each write EXPORT_DIR/patterns.KEY.json; run them first, and this step folds them in.
"""
import gzip
import json
import os
import re
import sqlite3
import sys
import time
from collections import defaultdict

import duckdb
import pandas as pd

from .normalize import org_key, person_key

WINDOW = 30            # days between a gift and a vote
SINCE = "2019-01-01"   # votes are loaded from the 2019-20 session on
MAX_PAYERS = 150       # vendors paid by more committees than this are platforms (banks, ad sites, post office)
MIN_SIDE = 5000        # each side of a shared vendor was paid at least this much
BUNDLE_PEOPLE, BUNDLE_EACH = 5, 500
LLC_MIN = 3
KEEP = 12              # rows kept per pattern per name
NOT_EMPLOYER = ("SELF", "RETIRED", "NONE", "N/A", "NOT EMPLOYED", "HOMEMAKER", "UNEMPLOYED", "STUDENT",
                "REQUESTED", "OWNER", "INFORMATION", "DISABLED")
EMP_SQL = r"""trim(regexp_replace(regexp_replace(regexp_replace(upper(employer), '[^A-Z0-9 ]', ' ', 'g'),
              '\b(INC|LLC|LLP|LP|CORP|CORPORATION|CO|COMPANY|LTD|PC|PLLC|THE)\b', ' ', 'g'), '\s+', ' ', 'g'))"""

T0 = time.time()


def log(*a):
    print(f"{time.time() - T0:6.0f}s", *a, flush=True)


def ymd(s):
    s = str(s or "")[:10].replace("-", "")
    return int(s) if s.isdigit() and len(s) == 8 else None


def row_ids(out):
    """Graph id -> explorer row, from the ids file the export wrote next to names.txt.gz."""
    path = os.path.join(out, "ids.txt.gz")
    if not os.path.exists(path):
        raise SystemExit(f"{path} is missing; run influence.export_full first")
    with gzip.open(path, "rt") as f:
        return {int(line): r for r, line in enumerate(f)}


def put(P, r, key, row, amount=0.0):
    """Append a pattern row to name r; the row list is trimmed later."""
    if r is None:
        return
    slot = P[r].setdefault(key, [0, 0.0, []])
    slot[0] += 1
    slot[1] += amount or 0
    slot[2].append(row)


# Chambers of commerce and one lobbying firm are left out of every lead by project rule (their profiles stay).
LEAVE_OUT = re.compile(r"\bCHAMBERS?\b|CHAMBER ?PAC|CAL ?CHAMBER|CAL ?ASIAN|SAC ?ASIAN|\bBOLLINGER\b", re.I)


def lead_text(t):
    """A lead line as shown, or None when project rules leave it out. (The pages label lines naming Anthropic.)"""
    return None if isinstance(t, str) and LEAVE_OUT.search(t) else t


def screen(x):
    """Apply lead_text to one finder's lists; returns how many lines were left out."""
    n, top = 0, []
    for t in x.get("top") or []:
        text = lead_text(t[2])
        if text is None:
            n += 1
        else:
            top.append([*t[:2], text, *t[3:]])
    x["top"] = top
    for r, v in list((x.get("p") or {}).items()):
        rows = []
        for row in v.get("rows") or []:
            text = lead_text(row[0])
            if text is None:
                n += 1
                v["n"] = max((v.get("n") or 0) - 1, 0)
                v["a"] = max((v.get("a") or 0) - ((row[3] if len(row) > 3 else 0) or 0), 0)
            else:
                rows.append([text, *row[1:]])
        v["rows"] = rows
        if not rows:
            del x["p"][r]
    return n


def merge_more(doc, out):
    """Fold in the newer pattern finders (patterns_*.py), which each write EXPORT_DIR/patterns.KEY.json:
    {"key", "title", "desc", "top": [[row, amount, text]], "p": {row: {"n", "a", "rows"}}}. The explorer reads them
    as doc["x"][KEY] = {"t", "d", "top"} and doc["p"][row]["x." + KEY] = [n, amount, rows]."""
    doc["x"] = {}
    for fn in sorted(os.listdir(out)):
        m = re.match(r"^patterns\.([A-Za-z0-9_]+)\.json$", fn)
        if not m:
            continue
        with open(os.path.join(out, fn), encoding="utf-8") as f:
            x = json.load(f)
        left = screen(x)
        key = x.get("key") or m.group(1)
        doc["x"][key] = {"t": x.get("title") or key, "d": x.get("desc") or "", "top": x.get("top") or []}
        for r, v in (x.get("p") or {}).items():
            doc["p"].setdefault(str(r), {})["x." + key] = [v.get("n", 0), v.get("a", 0), v.get("rows", [])]
        log(f"  merged {fn}: {len(x.get('p') or {}):,} names" + (f", {left} lines left out by project rule" if left else ""))


def main(argv=None):
    graph, stage, out = (argv or sys.argv[1:])[:3]
    g = sqlite3.connect(f"file:{graph}?mode=ro", uri=True)
    d = duckdb.connect()
    d.execute("SET memory_limit='10GB'")
    log("reading links and names")
    df = pd.read_sql("select src, dst, type, total from links", g)
    d.register("l_df", df)
    d.execute("create table links as select * from l_df")
    d.unregister("l_df")
    del df
    df = pd.read_sql("select id, kind, name, norm from entities", g)
    d.register("e_df", df)
    d.execute("create table ents as select * from e_df")
    d.unregister("e_df")
    del df
    R = row_ids(out)
    log(f"{len(R):,} rows in the export")
    P = defaultdict(dict)
    top, summary = {}, {}
    d.execute("create table ctl as select src cand, dst cmte from links where type = 'controls'")

    # ---- money around votes ----
    log("money around votes")
    df = pd.read_sql(f"""select src cand, dst bill, type, date from edges
                         where type in ('voted_yes', 'voted_no') and date >= '{SINCE}'""", g)
    d.register("v_df", df)
    d.execute("create table votes as select distinct cand, bill, type, CAST(date AS DATE) vd from v_df")
    d.unregister("v_df")
    del df
    d.execute("""create table interest as
                 select src donor, dst bill,
                        case when bool_or(type = 'supported') and not bool_or(type = 'opposed') then 's'
                             when bool_or(type = 'opposed') and not bool_or(type = 'supported') then 'o' else 'l' end rel
                 from links where type in ('lobbied', 'supported', 'opposed')
                   and dst in (select id from ents where kind = 'bill') group by 1, 2""")
    cmtes = [r[0] for r in d.execute("select distinct cmte from ctl").fetchall()]
    df = pd.read_sql(f"""select id gid, src donor, dst cmte, amount, date, filing_id from edges
                         where type = 'gave' and date >= '{SINCE}' and dst in ({','.join(map(str, cmtes))})""", g)
    d.register("g_df", df)
    d.execute("create table gifts as select gid, donor, cmte, amount, CAST(date AS DATE) gd, filing_id fid from g_df")
    d.unregister("g_df")
    del df
    d.execute(f"""create table vm as
        with gv as (select g.*, c.cand from gifts g join ctl c using (cmte)
                    where g.donor not in (select cmte from ctl c2 where c2.cand = c.cand))
        select gv.gid, gv.donor, gv.cand, gv.amount, gv.gd, gv.fid, i.bill, i.rel, v.type vtype, v.vd,
               date_diff('day', gv.gd, v.vd) gap,
               (i.rel = 's' and v.type = 'voted_yes') or (i.rel = 'o' and v.type = 'voted_no') aligned
        from gv join interest i on i.donor = gv.donor
        join votes v on v.cand = gv.cand and v.bill = i.bill and abs(date_diff('day', gv.gd, v.vd)) <= {WINDOW}""")
    pairs = d.execute("""
        with gsum as (select donor, cand, sum(amount) total, count(*) n
                      from (select distinct gid, donor, cand, amount from vm) group by 1, 2),
             best as (select donor, cand, bill, arg_min(vtype, abs(gap)) vtype, arg_min(vd, abs(gap)) vd,
                             arg_min(gd, abs(gap)) gd, arg_min(amount, abs(gap)) amount, arg_min(gap, abs(gap)) gap,
                             any_value(rel) rel, arg_min(fid, abs(gap)) fid, bool_or(aligned) aligned
                      from vm group by 1, 2, 3)
        select s.donor, s.cand, s.total, s.n, count(*) nbills, sum(b.aligned::INT) naligned,
               list([b.bill::VARCHAR, b.vtype, b.vd::VARCHAR, b.gd::VARCHAR, b.amount::VARCHAR, b.gap::VARCHAR, b.rel,
                     coalesce(b.fid, ''), b.aligned::VARCHAR] order by b.aligned desc, abs(b.gap), b.amount desc)
        from gsum s join best b using (donor, cand) group by 1, 2, 3, 4 order by s.total desc""").fetchall()
    for donor, cand, total, n, nbills, naligned, bills in pairs:
        rows = [[R.get(int(b[0])), "y" if b[1] == "voted_yes" else "n", ymd(b[2]), ymd(b[3]), round(float(b[4])),
                 int(b[5]), b[6], b[7] or None, b[8] == "true"] for b in bills[:4]]
        put(P, R.get(cand), "vm", [R.get(donor), round(total), n, nbills, int(naligned), rows], total)
        put(P, R.get(donor), "vmd", [R.get(cand), round(total), n, nbills, int(naligned), rows], total)
    top["vm"] = [[R.get(c), R.get(dn), round(t), n, nb, int(na)] for dn, c, t, n, nb, na, _ in
                 sorted((p for p in pairs if p[5]), key=lambda p: -p[2])[:12]]
    summary["vm"] = d.execute("""select count(distinct (donor, cand)), count(distinct donor), count(distinct cand),
                                        count(distinct gid), (select sum(amount) from (select distinct gid, amount from vm))
                                 from vm""").fetchone()
    log("  pairs:", len(pairs), summary["vm"])

    # ---- shared vendors ----
    log("shared vendors")
    sv = d.execute(f"""
        with vpop as (select dst vendor, count(distinct src) np from links where type = 'paid' group by 1),
             camp as (select c.cand, l.dst vendor, sum(l.total) amt from ctl c join links l on l.src = c.cmte and l.type = 'paid'
                      group by 1, 2),
             ies as (select src ie, dst cand from links where type = 'ie_support'),
             outp as (select i.cand, l.dst vendor, l.src ie, sum(l.total) amt
                      from ies i join links l on l.src = i.ie and l.type = 'paid'
                      where not exists (select 1 from ctl c where c.cand = i.cand and c.cmte = i.ie)
                      group by 1, 2, 3)
        select c.cand, c.vendor, c.amt, sum(o.amt) ie_amt, list(o.ie order by o.amt desc), list(o.amt order by o.amt desc)
        from camp c join outp o using (cand, vendor) join vpop using (vendor) join ents e on e.id = c.vendor
        where vpop.np <= {MAX_PAYERS} and e.kind in ('org', 'firm', 'person') and c.amt >= {MIN_SIDE}
        group by 1, 2, 3 having sum(o.amt) >= {MIN_SIDE} order by least(c.amt, sum(o.amt)) desc""").fetchall()
    for cand, vendor, camp, ie_amt, ies, ie_amts in sv:
        ie_refs = [R.get(x) for x in ies[:3]]
        put(P, R.get(cand), "sv", [R.get(vendor), round(camp), round(ie_amt), ie_refs], min(camp, ie_amt))
        put(P, R.get(vendor), "svv", [R.get(cand), round(camp), round(ie_amt), ie_refs], min(camp, ie_amt))
        for ie, a in zip(ies, ie_amts):
            put(P, R.get(ie), "svi", [R.get(cand), R.get(vendor), round(camp), round(a)], min(camp, a))
    top["sv"] = [[R.get(c), R.get(v), round(a), round(b)] for c, v, a, b, _, _ in sv[:12]]
    summary["sv"] = [len({x[0] for x in sv}), len(sv), round(sum(min(x[2], x[3]) for x in sv))]
    log("  candidate-vendor pairs:", len(sv))

    # ---- coworker bundles and LLC clusters (state filings) ----
    s = duckdb.connect(stage, read_only=True)
    cm_rows = d.execute("""select e.norm, e.id from ents e where e.kind = 'committee'""").fetchall()
    cmte_of = {norm: eid for norm, eid in cm_rows if norm and norm.isdigit()}
    cand_of = {}
    for cand, cmte in d.execute("select cand, cmte from ctl").fetchall():
        cand_of.setdefault(cmte, cand)
    cand_norms = [n for n, e in cmte_of.items() if e in cand_of]
    persons = dict(g.execute("select norm, id from entity_keys where kind = 'person'").fetchall())
    orgs = dict(g.execute("select norm, id from entity_keys where kind in ('org', 'firm')").fetchall())

    log("coworker bundles")
    s.execute("create temp table cc as select unnest(?::VARCHAR[]) filer_id", [cand_norms])
    not_emp = " and ".join(f"upper(employer) not like '%{w}%'" for w in NOT_EMPLOYER)
    rows = s.execute(f"""
        with p as (
          select filer_id, date, {EMP_SQL} emp, any_value(employer) emp_label, upper(trim(last)) last,
                 upper(trim(first)) first, any_value(city) city, sum(amount) amt, max(filing_id) fid
          from rcpt join cc using (filer_id)
          where entity_cd = 'IND' and date >= DATE '{SINCE}' and amount > 0 and employer is not null and {not_emp}
          group by filer_id, date, emp, upper(trim(last)), upper(trim(first)))
        select filer_id, CAST(date AS VARCHAR), emp, any_value(emp_label), count(*) n, sum(amt) total, mode(fid),
               list([last, first, city, amt::VARCHAR] order by amt desc)
        from p where amt >= {BUNDLE_EACH} and length(emp) > 2
        group by 1, 2, 3 having count(*) >= {BUNDLE_PEOPLE} order by total desc""").fetchall()
    for filer, dt, emp, label, n, total, fid, people in rows:
        cmte = cmte_of.get(filer)
        cand = cand_of.get(cmte)
        emp_ref = R.get(orgs.get(org_key(label or emp)))
        ppl = []
        for last, first, city, amt in people[:10]:
            pid = R.get(persons.get(person_key(last, first, city)))
            ppl.append([pid if pid is not None else f"{first} {last}".title(), round(float(amt))])
            if pid is not None:
                put(P, pid, "bup", [R.get(cand) or R.get(cmte), label or emp, ymd(dt), n, fid], 0)
        put(P, R.get(cand) or R.get(cmte), "bu", [R.get(cmte), (label or emp).strip(), emp_ref, ymd(dt), n, round(total), fid, ppl],
            total)
        if emp_ref is not None:
            put(P, emp_ref, "bue", [R.get(cand) or R.get(cmte), ymd(dt), n, round(total), fid], total)
    top["bu"] = [[R.get(cand_of.get(cmte_of.get(f))) or R.get(cmte_of.get(f)), (lab or e).strip(), ymd(dt), n, round(t)]
                 for f, dt, e, lab, n, t, _, _ in rows[:12]]
    summary["bu"] = [len(rows), len({r[0] for r in rows}), round(sum(r[5] for r in rows))]
    log("  bundles:", len(rows))

    log("LLC clusters")
    rows = s.execute(rf"""
        with l as (
          select filer_id, date, upper(trim(last)) name, any_value(city) city, sum(amount) amt, max(filing_id) fid
          from rcpt where entity_cd in ('OTH', 'COM') and date >= DATE '{SINCE}' and amount > 0
            and regexp_matches(upper(last), '\bL\.?\s?L\.?\s?C\b')
          group by filer_id, date, upper(trim(last)))
        select filer_id, CAST(date AS VARCHAR), count(*) n, sum(amt) total, mode(fid),
               list([name, city, amt::VARCHAR] order by amt desc)
        from l group by 1, 2 having count(*) >= {LLC_MIN} order by total desc""").fetchall()
    kept = 0
    for filer, dt, n, total, fid, llcs in rows:
        cmte = cmte_of.get(filer)
        if cmte is None:
            continue
        names = {org_key(x[0]) for x in llcs}
        if len(names) < LLC_MIN:      # the same LLC listed twice
            continue
        kept += 1
        refs = []
        for nm, city, amt in llcs[:8]:
            ref = R.get(orgs.get(org_key(nm)))
            refs.append([ref if ref is not None else nm.title(), round(float(amt)), (city or "").title()])
        row = [R.get(cmte), ymd(dt), n, round(total), fid, refs]
        put(P, R.get(cmte), "llc", row, total)
        cand = cand_of.get(cmte)
        if cand:
            put(P, R.get(cand), "llc", row, total)
        for nm, city, amt in llcs:
            ref = R.get(orgs.get(org_key(nm)))
            if ref is not None:
                put(P, ref, "llcm", [R.get(cmte), ymd(dt), n, round(total), fid], float(amt))
    top["llc"] = [[R.get(cmte_of.get(f)), ymd(dt), n, round(t)] for f, dt, n, t, _, _ in rows if cmte_of.get(f)][:12]
    summary["llc"] = [kept, round(sum(r[3] for r in rows if cmte_of.get(r[0])))]
    log("  clusters:", kept)

    # ---- hidden-donor money ----
    log("hidden-donor money")
    df = pd.read_sql("select id, tag from tags where tag in ('c4', 'c6')", g)
    d.register("t_df", df)
    d.execute("""create table dk as select id, any_value(tag) tag from (
                   select * from t_df
                   union all select id, case when regexp_matches(upper(name), '501 ?\\(C\\) ?\\(6\\)') then 'c6' else 'c4' end
                   from ents where kind in ('committee', 'org')
                     and regexp_matches(upper(name), '501 ?\\(C\\) ?\\((4|6)\\)')) group by id""")
    d.unregister("t_df")
    d.execute("""create table recv as select dst c, sum(total) tot from links where type = 'gave' and total > 0 group by 1""")
    d.execute("""create table ddir as select l.dst c, sum(l.total) amt from links l join dk on dk.id = l.src
                 where l.type = 'gave' and l.total > 0 group by 1""")
    d.execute("""create table dshare as select r.c, r.tot, coalesce(x.amt, 0) direct, coalesce(x.amt, 0) / r.tot sh
                 from recv r left join ddir x using (c)""")
    d.execute("""create table dvia as select l.dst c, l.src via, l.total * s.sh amt from links l
                 join dshare s on s.c = l.src join ents e on e.id = l.src
                 where l.type = 'gave' and l.total > 0 and e.kind = 'committee' and s.sh > 0 and l.src != l.dst""")
    # Money passed through other committees is an estimate (amount times the giver's own hidden share), so the
    # two parts together can exceed what the committee raised; cap the estimate at what is left.
    d.execute("""create table dm as
                 select s.c, s.tot, s.direct, least(coalesce(v.amt, 0), greatest(s.tot - s.direct, 0)) via from dshare s
                 left join (select c, sum(amt) amt from dvia group by 1) v using (c)
                 join ents e on e.id = s.c where e.kind = 'committee' and s.direct + coalesce(v.amt, 0) >= 1000""")
    direct_rows = defaultdict(list)
    for c, src, amt, tag in d.execute("""select l.dst, l.src, l.total, dk.tag from links l join dk on dk.id = l.src
                                         where l.type = 'gave' and l.total > 0
                                           and l.dst in (select c from dm) order by l.total desc""").fetchall():
        direct_rows[c].append([R.get(src), round(amt), tag])
    via_rows = defaultdict(list)
    for c, via, amt in d.execute("select c, via, amt from dvia where c in (select c from dm) order by amt desc").fetchall():
        via_rows[c].append([R.get(via), round(amt), "v"])
    dm = d.execute("select c, tot, direct, via from dm").fetchall()
    dark_share = {}
    for c, tot, direct, via in dm:
        rows = sorted(direct_rows[c][:KEEP] + via_rows[c][:KEEP], key=lambda x: -x[1])[:KEEP]
        P[R.get(c)]["dm"] = [len(direct_rows[c]) + len(via_rows[c]), round(direct + via), rows,
                             round(tot), round(direct), round(via)]
        dark_share[c] = min(1.0, (direct + via) / tot) if tot else 0
    top["dm"] = [[R.get(c), round(direct + via), round(tot)] for c, tot, direct, via in
                 sorted(dm, key=lambda x: -(x[2] + x[3]))[:KEEP]]
    # outside spending for a candidate, weighted by each spender's hidden-donor share
    ie = d.execute("select src, dst, total from links where type = 'ie_support' and total > 0").fetchall()
    per = defaultdict(lambda: [0.0, 0.0, []])
    for src, cand, amt in ie:
        p = per[cand]
        p[0] += amt
        sh = dark_share.get(src, 0)
        if sh > 0:
            p[1] += amt * sh
            p[2].append([R.get(src), round(amt), round(amt * sh)])
    for cand, (tot, dark, rows) in per.items():
        if dark >= 1000:
            rows.sort(key=lambda x: -x[2])
            P[R.get(cand)]["dmi"] = [len(rows), round(dark), rows[:KEEP], round(tot)]
    top["dmi"] = [[R.get(c), round(v[1]), round(v[0])] for c, v in sorted(per.items(), key=lambda kv: -kv[1][1])[:KEEP]
                  if v[1] >= 1000]
    summary["dm"] = [len(dm), round(sum(x[2] + x[3] for x in dm)),
                     sum(1 for v in per.values() if v[1] >= 1000), round(sum(v[1] for v in per.values()))]
    log("  committees with hidden-donor money:", summary["dm"])

    # trim: keep the largest rows of each pattern per name
    for r, pats in P.items():
        for k, slot in pats.items():
            if k in ("dm", "dmi"):
                continue
            if k in ("vm", "vmd"):
                slot[2].sort(key=lambda x: -x[1])
            elif k in ("sv", "svv"):
                slot[2].sort(key=lambda x: -min(x[1], x[2]))
            elif k == "svi":
                slot[2].sort(key=lambda x: -min(x[2], x[3]))
            elif k == "bu":
                slot[2].sort(key=lambda x: -x[5])
            elif k in ("bue", "llcm"):
                slot[2].sort(key=lambda x: -x[3])
            elif k == "llc":
                slot[2].sort(key=lambda x: -x[3])
            slot[1] = round(slot[1])
            del slot[2][KEEP:]
    doc = {"built": time.strftime("%Y-%m-%d"), "window": WINDOW, "since": SINCE, "s": summary, "top": top,
           "p": {str(r): v for r, v in P.items() if r is not None}}
    merge_more(doc, out)
    path = os.path.join(out, "patterns.json.gz")
    with gzip.open(path, "wt", encoding="utf-8", compresslevel=9) as f:
        json.dump(doc, f, separators=(",", ":"), default=str)
    log(f"wrote {path}: {len(doc['p']):,} names with patterns, {os.path.getsize(path) / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
