"""Vote patterns: lawmakers who did not vote where their donors had a stake, and bills held in Appropriations.

  ab  Skipped votes: a lawmaker was recorded ABS (absent or not voting) on a floor roll call on a day they cast
      other floor votes, and a group that took a side on the bill or lobbied on it (or that group's own PAC) had
      given to the lawmaker's committees in the 12 months before. Close votes (3 or fewer votes from the number
      needed to pass) and votes that failed rank first.
  sp  Held on suspense: bills held under submission in the Assembly or Senate Appropriations Committee that
      groups had opposed, with what those opponents (or their PACs) gave the committee's chair in the 12 months
      before the hold; supporters' giving is shown alongside.

None of this shows wrongdoing; members miss votes and committees hold bills for ordinary reasons. Each row
is a place to start reading the roll call, the bill history and the filings.

    python -m influence.patterns_votes graph.db EXPORT_DIR bills.duckdb [stage.duckdb positions.duckdb]
           [--leginfo DIR] [--only ab,sp]

EXPORT_DIR must hold the export's ids.txt.gz. Writes EXPORT_DIR/patterns.ab.json and patterns.sp.json.

DIR holds the Legislature's pubinfo downloads that bills.duckdb was staged from (default: the folder
"leginfo" next to bills.duckdb), either unzipped into one folder per session (2025/BILL_DETAIL_VOTE_TBL.dat)
or as pubinfo_YYYY.zip; a table missing from a session folder is read out of that session's zip. They supply
the full roll calls (tallies, results, who voted that day), the vote each bill version required, the bill
histories (where a bill was held) and the committee roll calls. Without DIR, "ab" counts tallies from
bills.duckdb (which keeps each member's last floor vote only) and "sp" is skipped.

Appropriations chairs come from the committee's own roll calls (BILL_DETAIL_VOTE_TBL, location CX25 for the
Assembly and CS61 for the Senate), which list the chair first and the vice chair second. For 2019-2026 that
gives Assembly: Lorena Gonzalez to 9/2021, Chris Holden 1/2022-1/2024, Buffy Wicks from 3/2024; Senate:
Anthony Portantino to 2/2024, Anna Caballero 3/2024-1/2026, Sabrina Cervantes from 4/2026. The chair on a hold
date is the member listed first on that day's committee roll calls, else on the nearest hearing day.
"""
import argparse
import datetime as dt
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import zipfile
from collections import defaultdict

import duckdb
import pandas as pd

from .normalize import ORG_SUFFIXES, org_key
from .patterns import row_ids

T0 = time.time()
KEEP = 12            # rows per name
TOP = 40             # rows in the top list
WINDOW = 365         # days of giving counted before a vote or a hold
CLOSE = 3            # a roll call within this many votes of the number needed is close
GIFTS_FROM = "2018-01-01"
MEMBERS = {"A": 80, "S": 40}
HOUSE = {"A": "Assembly", "S": "Senate"}
APPR = {"CX25": "A", "CS61": "S"}          # Appropriations committee location codes
SHARE = {"Two Thirds": (2, 3), "Fifty-five Percent": (55, 100), "Four Fifths": (4, 5), "Seventy Percent": (70, 100)}
# Parties and caucuses fund their own members and take sides on bills as a matter of course; their money is not
# a group's stake in one bill. Lawmakers' and candidates' own committees are left out for the same reason.
PARTY = re.compile(r"\b(DEMOCRATIC|REPUBLICAN|LIBERTARIAN|GREEN|PEACE AND FREEDOM|AMERICAN INDEPENDENT)\b.*"
                   r"\b(PARTY|CENTRAL COMMITTEE|COUNTY COMMITTEE|CLUB|CAUCUS|LEADERSHIP)\b|\bCAUCUS\b|\bPARTY OF CALIFORNIA\b", re.I)
PAC_TAIL = {"PAC", "STATE", "CALIFORNIA", "CA", "ISSUES", "SMALL", "CONTRIBUTOR", "COMMITTEE", "FUND", "FEDERAL"}
SUFFIX = re.compile(r",?\s+(JR|SR|II|III|IV)\.?$", re.I)

VOTE_COLS = ["bill_id", "location_code", "legislator_name", "vote_date_time", "vote_date_seq", "vote_code", "motion_id",
             "trans_uid", "trans_update", "member_order", "session_date", "speaker"]
SUMMARY_COLS = ["bill_id", "location_code", "vote_date_time", "vote_date_seq", "motion_id", "ayes", "noes", "abstain",
                "vote_result", "trans_uid", "trans_update", "file_item_num", "file_location", "display_lines", "session_date"]
VERSION_COLS = ["bill_version_id", "bill_id", "version_num", "action_date", "action", "request_num", "subject",
                "vote_required", "appropriation", "fiscal_committee", "local_program", "substantive_changes", "urgency",
                "taxlevy", "bill_xml", "active_flg", "trans_uid", "trans_update"]
HISTORY_COLS = ["bill_id", "bill_history_id", "action_date", "action", "trans_uid", "trans_update_dt", "action_sequence",
                "action_code", "action_status", "primary_location", "secondary_location", "ternary_location", "end_status"]


def log(*a):
    print(f"{time.time() - T0:6.0f}s", *a, flush=True)


def money(x):
    return f"${x:,.0f}"


def mdy(d):
    if d is None:
        return "?"
    if isinstance(d, str):
        d = dt.date.fromisoformat(d[:10])
    return f"{d.month}/{d.day}/{d.year}"


def bill_label(session, kind, num):
    return f"{kind} {num} ({session}-{str(session + 1)[2:]})"


def surname(full):
    full = SUFFIX.sub("", (full or "").strip())
    return full.split()[-1] if full else "the lawmaker"


def plural(n, word, many=None):
    return f"{n} {word if n == 1 else (many or word + 's')}"


def frame(d, name, df):
    d.register("tmp_df", df)
    d.execute(f"create or replace table {name} as select * from tmp_df")
    d.unregister("tmp_df")


def ents_named(g, ids):
    ids = sorted({int(i) for i in ids if i is not None})
    out = {}
    for i in range(0, len(ids), 20000):
        chunk = ids[i:i + 20000]
        out.update(dict(g.execute(f"select id, name from entities where id in ({','.join(map(str, chunk))})").fetchall()))
    return out


class Leginfo:
    """Tables from the pubinfo downloads: an unzipped session folder if it has the table, else the session's zip."""

    def __init__(self, root):
        self.root = root
        self.tmp = None

    def path(self, session, table):
        p = os.path.join(self.root, str(session), f"{table}.dat")
        if os.path.exists(p):
            return p
        z = os.path.join(self.root, f"pubinfo_{session}.zip")
        if not os.path.exists(z):
            return None
        with zipfile.ZipFile(z) as zf:
            try:
                info = zf.getinfo(f"{table}.dat")
            except KeyError:
                return None
            if self.tmp is None:
                self.tmp = tempfile.mkdtemp(prefix="pubinfo_")
            out = os.path.join(self.tmp, f"{session}_{table}.dat")
            if not os.path.exists(out):
                with zf.open(info) as src, open(out, "wb") as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
        return out

    def source(self, sessions, table, cols):
        """A read_csv() over every session's copy of the table, or None when no session has it."""
        paths = [p for s in sessions if (p := self.path(s, table))]
        if not paths:
            return None
        spec = ", ".join(f"'{c}': 'VARCHAR'" for c in cols)
        files = ", ".join(f"'{p}'" for p in paths)
        return (f"read_csv([{files}], delim='\t', quote='`', escape='`', header=false, nullstr='NULL', "
                f"columns={{{spec}}}, ignore_errors=true, null_padding=true)")

    def close(self):
        if self.tmp:
            shutil.rmtree(self.tmp, ignore_errors=True)


def needed(house, req, ayes, result):
    """Votes needed to pass: a majority of the house's membership (41 or 21) unless the bill version in effect
    needed more; the recorded result corrects the guess (a failed vote with a majority needed two-thirds).
    None when the motion needed something else (a procedural vote that passed short of a majority)."""
    n = MEMBERS[house]
    base = n // 2 + 1
    two3 = math.ceil(n * 2 / 3)
    need = math.ceil(n * SHARE[req][0] / SHARE[req][1]) if req in SHARE else base
    if result == "PASS" and ayes < need:
        need = base if ayes >= base else None
    elif result == "FAIL" and ayes >= need:
        need = two3 if ayes < two3 else None
    return need


class Out:
    """Rows of one pattern by explorer row. Amounts are summed over distinct gifts, so a gift counted under two
    bills adds once to a name's total."""

    def __init__(self, R):
        self.R = R
        self.p = defaultdict(lambda: {"n": 0, "gifts": {}, "rows": []})

    def put(self, ent, rank, text, fid=None, other=None, amount=None, gifts=None):
        r = self.R.get(ent)
        if r is None:
            return
        s = self.p[r]
        s["n"] += 1
        s["gifts"].update(gifts or {})
        s["rows"].append((rank, [text, fid or None, self.R.get(other) if other is not None else None,
                                 round(amount) if amount is not None else None]))

    def write(self, out, key, title, desc, top):
        p = {}
        for r, s in self.p.items():
            s["rows"].sort(key=lambda x: x[0])
            p[str(r)] = {"n": s["n"], "a": round(sum(s["gifts"].values())), "rows": [x[1] for x in s["rows"][:KEEP]]}
        doc = {"key": key, "title": title, "desc": desc, "top": top[:TOP], "p": p}
        path = os.path.join(out, f"patterns.{key}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(doc, f, separators=(",", ":"), default=str)
        log(f"wrote {path}: {len(p):,} names, {len(doc['top'])} top rows, {os.path.getsize(path) / 1e6:.1f} MB")
        return doc


def pac_base(name):
    """'California Building Industry Association PAC' and 'CALIFORNIA BUILDING INDUSTRY ASSOCIATION' share a base."""
    toks = org_key(name).split()
    while toks and toks[-1] in PAC_TAIL:
        toks = toks[:-1]
    while len(toks) > 1 and toks[-1] in ORG_SUFFIXES:
        toks = toks[:-1]
    return " ".join(toks)


def affiliates(g, d, groups_sql):
    """Table aff(grp, donor): each group itself plus committees named for it as its PAC ("Wine Institute" ->
    "Wine Institute California PAC"). The analyses name the group; the money often comes from its PAC."""
    pacs = defaultdict(list)
    for i, nm in g.execute("select id, name from entities where kind = 'committee'"):
        k = org_key(nm)
        if " PAC" in f" {k}":
            b = pac_base(nm)
            if len(b.split()) >= 2:
                pacs[b].append(i)
    groups = [r[0] for r in d.execute(groups_sql).fetchall()]
    pairs = [(x, x) for x in groups]
    for grp, nm in ents_named(g, groups).items():
        for p in pacs.get(pac_base(nm), ()):
            if p != grp:
                pairs.append((grp, p))
    frame(d, "aff", pd.DataFrame(pairs, columns=["grp", "donor"]).astype("int64"))
    log(f"  {len(groups):,} groups, {len(pairs) - len(groups):,} same-name PACs")


def giver(nm, grp, vias):
    """'Wine Institute (through Wine Institute California PAC)'."""
    others = [nm.get(v, "?") for v in vias if v != grp]
    if not others:
        return nm.get(grp, "?")
    how = "itself and through " if grp in vias else "through "
    return f"{nm.get(grp, '?')} ({how}{' and '.join(others[:2])})"


def load_common(a):
    """Graph pieces both patterns use: lawmakers on the roll-call roster, bills, committees, gifts."""
    g = sqlite3.connect(f"file:{a.graph}?mode=ro", uri=True)
    d = duckdb.connect()
    d.execute("SET memory_limit='2500MB'")
    d.execute("SET threads=2")
    d.execute(f"ATTACH '{a.bills}' AS b (READ_ONLY)")
    # Roll-call names land on graph nodes the way load_bills put them: the roster's full name resolves to a
    # candidate or official, and that resolution is recorded as a 'leginfo' alias of the node.
    frame(d, "al", pd.read_sql("""select a.entity_id, a.raw_name, a.n from aliases a join entities e on e.id = a.entity_id
                                  where a.source = 'leginfo' and e.kind in ('candidate', 'official')""", g))
    d.execute("""create table roster as
                 select l.name, l.house, l.session, any_value(coalesce(l.full_name, l.name)) full_name,
                        arg_max(al.entity_id, al.n) node
                 from b.legislators l join al on al.raw_name = coalesce(l.full_name, l.name) group by 1, 2, 3""")
    frame(d, "bents", pd.read_sql("select id, norm from entities where kind = 'bill'", g))
    # bills.duckdb keys bills by session, kind and number, so a special-session bill shares a key (and a graph
    # node) with the regular-session bill of the same number; the pubinfo bill_id tells them apart.
    d.execute("""create table billkeys as
                 select distinct x.session, x.kind, x.num, x.bill_id, e.id bill
                 from b.bills x join bents e on e.norm = x.session || '|' || x.kind || '|' || x.num""")
    d.execute("create table bills as select distinct session, kind, num, bill from billkeys")
    frame(d, "ctl", pd.read_sql("select src cand, dst cmte from links where type = 'controls'", g))
    cm = [r[0] for r in d.execute("select distinct cmte from ctl").fetchall()]
    log("gifts to lawmakers' committees")
    frame(d, "gifts0", pd.read_sql(f"""select id gid, src donor, dst cmte, amount, date, filing_id fid from edges
                                       where type = 'gave' and amount > 0 and date >= '{GIFTS_FROM}'
                                         and dst in ({','.join(map(str, cm))})""", g))
    donors = [r[0] for r in d.execute("select distinct donor from gifts0").fetchall()]
    party = [i for i, nm in ents_named(g, donors).items() if PARTY.search(nm or "")]
    frame(d, "party", pd.DataFrame({"donor": pd.Series(party, dtype="int64")}))
    d.execute("""create table lgifts as
                 select g.gid, g.donor, c.cand lm, g.amount, try_cast(g.date as DATE) gd, g.fid
                 from gifts0 g join ctl c using (cmte)
                 where g.donor not in (select cmte from ctl) and g.donor not in (select cand from ctl)
                   and g.donor not in (select donor from party)""")
    d.execute("drop table gifts0")
    log(f"  {d.execute('select count(*) from lgifts').fetchone()[0]:,} gifts; left out {len(party):,} party and caucus "
        "committees and all lawmakers' and candidates' own committees")
    names = {}
    for full, node in d.execute("select full_name, node from roster order by session").fetchall():
        names[node] = full            # the latest session's spelling
    return g, d, names


def side_words(types):
    t = set(types)
    s = "supported" if "supported" in t and "opposed" not in t else "opposed" if "opposed" in t and "supported" not in t \
        else "took both sides on" if "opposed" in t else ""
    if "lobbied" in t:
        s = f"{s} and lobbied on" if s else "lobbied on"
    return s


def side_kind(types):
    t = set(types)
    if "supported" in t and "opposed" in t:
        return "on both sides"
    return "supporter" if "supported" in t else "opponent" if "opposed" in t else "lobbied"


def motion_words(m):
    m = (m or "").lower()
    if "concurrence" in m or "concur" in m:
        return "concurrence vote"
    if "reconsider" in m:
        return "vote on reconsideration"
    if "urgency" in m:
        return "vote with urgency clause"
    if "third reading" in m or "3rd reading" in m or "3rd rdg" in m:
        return "third reading"
    if "consent" in m:
        return "consent calendar"
    return "floor vote"


# ------------------------------------------------------------------------------------------------ ab
def roll_calls(d, leg):
    """absp: each ABS vote with its roll call's tally and result, on days the member cast other floor votes."""
    d.execute("""create table absv as
                 select v.session, v.kind, v.num, v.name, v.house, v.vote_date vd, v.motion, r.node lm, x.bill
                 from b.votes v join roster r using (name, house, session) join bills x using (session, kind, num)
                 where v.vote_code = 'ABS'""")
    sessions = [r[0] for r in d.execute("select distinct session from absv order by 1").fetchall()]
    detail = leg.source(sessions, "BILL_DETAIL_VOTE_TBL", VOTE_COLS) if leg else None
    if detail:
        # Full floor roll calls: the member's last floor vote on the bill in that house (how bills.duckdb chose
        # it) identifies the roll call; its tally, its result and who else voted that day come from here.
        d.execute(f"""create table fv as
                      select bill_id, left(location_code, 1) house, legislator_name nm, try_cast(vote_date_time as TIMESTAMP) ts,
                             try_cast(vote_date_seq as INT) seq, motion_id, vote_code
                      from {detail} where location_code in ('AFLOOR', 'SFLOOR')""")
        d.execute("""create table lastv as select * from (
                       select fv.*, row_number() over (partition by bill_id, nm, house order by ts desc, seq desc) rk from fv)
                     where rk = 1 and vote_code = 'ABS'""")
        d.execute("""create table rc as
                     select bill_id, house, ts, seq, motion_id, count(*) filter (where vote_code = 'AYE') ayes,
                            count(*) filter (where vote_code = 'NOE') noes, count(*) filter (where vote_code = 'ABS') nv
                     from fv group by all""")
        d.execute("""create table pres as select nm name, house, CAST(ts AS DATE) vd, count(*) n from fv
                     where vote_code in ('AYE', 'NOE') group by all""")
        summary = leg.source(sessions, "BILL_SUMMARY_VOTE_TBL", SUMMARY_COLS)
        if summary:
            d.execute(f"""create table res as
                          select bill_id, left(location_code, 1) house, try_cast(vote_date_time as TIMESTAMP) ts,
                                 try_cast(vote_date_seq as INT) seq, motion_id,
                                 any_value(case when vote_result ilike '%fail%' then 'FAIL'
                                                when vote_result ilike '%pass%' then 'PASS' end) result
                          from {summary} where location_code in ('AFLOOR', 'SFLOOR') group by all""")
        else:
            d.execute("create table res (bill_id VARCHAR, house VARCHAR, ts TIMESTAMP, seq INT, motion_id VARCHAR, result VARCHAR)")
        versions = leg.source(sessions, "BILL_VERSION_TBL", VERSION_COLS)
        if versions:
            d.execute(f"""create table ver as select bill_id, try_cast(action_date as TIMESTAMP) ad, vote_required req
                          from {versions} where vote_required is not null""")
        else:
            d.execute("create table ver (bill_id VARCHAR, ad TIMESTAMP, req VARCHAR)")
        d.execute("""create table absl as
                     select a.*, l.bill_id, l.ts, l.seq, l.motion_id
                     from absv a join billkeys k using (session, kind, num)
                     join lastv l on l.bill_id = k.bill_id and l.nm = a.name and l.house = a.house and CAST(l.ts AS DATE) = a.vd
                     qualify row_number() over (partition by a.lm, a.bill, a.house, a.vd order by l.bill_id) = 1""")
        d.execute("""create table vreq as
                     select l.bill_id, l.ts, arg_max(v.req, v.ad) req
                     from (select distinct bill_id, ts from absl) l join ver v on v.bill_id = l.bill_id and v.ad <= l.ts
                     group by 1, 2""")
        d.execute("""create table absrc as
                     select a.*, rc.ayes, rc.noes, rc.nv, res.result, q.req
                     from absl a join rc using (bill_id, house, ts, seq, motion_id)
                     left join res using (bill_id, house, ts, seq, motion_id)
                     left join vreq q using (bill_id, ts)""")
    else:
        log("  no pubinfo folder: tallies from bills.duckdb, which keeps each member's last floor vote only")
        d.execute("""create table rc as
                     select session, kind, num, house, vote_date vd, motion, count(*) filter (where vote_code = 'AYE') ayes,
                            count(*) filter (where vote_code = 'NOE') noes, count(*) filter (where vote_code = 'ABS') nv
                     from b.votes group by all""")
        d.execute("""create table pres as select name, house, vote_date vd, count(*) n from b.votes
                     where vote_code in ('AYE', 'NOE') group by all""")
        d.execute("""create table absrc as select a.*, rc.ayes, rc.noes, rc.nv, NULL::VARCHAR result, NULL::VARCHAR req
                     from absv a join rc using (session, kind, num, house, vd, motion)""")
    d.execute("create table absp as select a.*, p.n present from absrc a join pres p using (name, house, vd)")
    total, matched, present = d.execute("""select (select count(*) from absv), (select count(*) from absrc),
                                                  (select count(*) from absp)""").fetchone()
    log(f"  ABS floor votes: {total:,}; roll call found: {matched:,}; on days the member cast other floor votes: {present:,}")
    return detail is not None


def skipped_votes(a, g, d, names, R, leg):
    log("skipped votes")
    exact = roll_calls(d, leg)
    bills = [r[0] for r in d.execute("select distinct bill from absp").fetchall()]
    frame(d, "interest", pd.read_sql(f"""select src grp, dst bill, type, first_date fd from links
                                         where type in ('lobbied', 'supported', 'opposed') and dst in ({','.join(map(str, bills))})""", g))
    # Lobbying counts when the group's first report naming the bill is for the vote's quarter or an earlier one
    # (reports are dated by the quarter's last day). Positions in committee analyses count whatever the analysis date.
    d.execute("""create table it as
                  select a.lm, a.bill, a.house, a.vd, i.grp, list(distinct i.type order by i.type) types
                  from (select distinct lm, bill, house, vd from absp) a join interest i using (bill)
                  where i.type <> 'lobbied' or try_cast(i.fd as DATE) <= last_day(date_trunc('quarter', a.vd) + INTERVAL 2 MONTH)
                  group by all""")
    affiliates(g, d, "select distinct grp from it")
    d.execute(f"""create table hits as
                  select a.lm, a.bill, a.session, a.kind, a.num, a.house, a.vd, a.motion, a.ayes, a.noes, a.nv, a.result,
                         a.req, a.present, it.grp, it.types, gv.donor, gv.gid, gv.amount, gv.gd, gv.fid
                  from absp a join it using (lm, bill, house, vd) join aff on aff.grp = it.grp
                  join lgifts gv on gv.lm = a.lm and gv.donor = aff.donor
                  where gv.gd <= a.vd and gv.gd > a.vd - INTERVAL {WINDOW} DAY""")
    rows = d.execute("""
        select lm, bill, session, kind, num, house, vd, any_value(motion), any_value(ayes), any_value(noes), any_value(nv),
               any_value(result), any_value(req), any_value(present), grp, any_value(types), sum(amount), count(*),
               max(gd), arg_max(fid, gd), list(gid), list(amount), list(distinct donor)
        from hits group by lm, bill, session, kind, num, house, vd, grp""").fetchall()
    log(f"  lawmaker-bill-group rows: {len(rows):,}")
    nm = ents_named(g, {r[14] for r in rows} | {v for r in rows for v in r[22]})
    votes = defaultdict(list)     # (lm, bill, vd, house) -> groups
    for r in rows:
        votes[(r[0], r[1], r[6], r[5])].append(r)
    O = Out(R)
    top = []
    for (lm, bill, vd, house), ds in votes.items():
        r0 = ds[0]
        session, kind, num = r0[2:5]
        motion, ayes, noes, nv, result, req, present = r0[7:14]
        if not exact:
            result = "PASS" if ayes >= MEMBERS[house] // 2 + 1 else "FAIL"
        need = needed(house, req, ayes, result)
        failed = result == "FAIL"
        close = need is not None and abs(ayes - need) <= CLOSE
        score = (2 if failed else 0) + (2 if close else 0)
        b = bill_label(session, kind, num)
        who = names.get(lm) or "?"
        last = surname(who)
        tally = f"{'failed' if failed else 'passed'} {ayes}-{noes}" + (f", {need} needed" if need else "") + f", {nv} not voting"
        rc = f"{HOUSE[house]} {motion_words(motion)}, {mdy(vd)} ({tally})"
        other = f"cast {plural(present, 'other floor vote')} that day"
        gifts = {}
        for x in ds:
            gifts.update(zip(x[20], x[21]))
        tot = sum(gifts.values())
        ds.sort(key=lambda x: -x[16])
        for x in ds:
            grp, types, amt, lastg, fid, vias = x[14], x[15], x[16], x[18], x[19], x[22]
            sw = side_words(types)
            gx = dict(zip(x[20], x[21]))
            O.put(lm, (-score, -amt), f"Not voting on {b}: {rc}; {other}. {giver(nm, grp, vias)} ({sw} the bill) gave "
                  f"{money(amt)} in the prior 12 months, last on {mdy(lastg)}.", fid, grp, amt, gx)
            text = (f"Gave {who} {money(amt)} in the 12 months before {last} did not vote on {b} ({nm.get(grp, 'this group')} "
                    f"{sw} it): {rc}; {last} {other}.")
            O.put(grp, (-score, -amt), text, fid, lm, amt, gx)
            for v in vias:
                if v != grp:
                    O.put(v, (-score, -amt), text, fid, lm, amt, gx)
        listed = "; ".join(f"{nm.get(x[14], '?')} {money(x[16])} ({side_kind(x[15])})" for x in ds[:3])
        more = f" and {len(ds) - 3} more" if len(ds) > 3 else ""
        O.put(bill, (-score, -tot), f"{who} did not vote: {rc}; {other}. Groups on the bill had given {last} "
              f"{money(tot)} in the prior 12 months: {listed}{more}.", ds[0][19], lm, tot, gifts)
        kinds = defaultdict(int)
        for x in ds:
            kinds[side_kind(x[15])] += 1
        mix = ", ".join(f"{n} {k if n == 1 else {'supporter': 'supporters', 'opponent': 'opponents'}.get(k, k)}"
                        for k, n in sorted(kinds.items(), key=lambda kv: -kv[1]))
        top.append((-score, -tot, lm, bill, [R.get(lm), round(tot),
                    f"{who} was recorded not voting on {b} ({HOUSE[house]} {motion_words(motion)}, {mdy(vd)}: {tally}); "
                    f"{plural(len(ds), 'group')} on the bill ({mix}) had given {last} {money(tot)} in the prior 12 months"]))
    top.sort(key=lambda x: (x[0], x[1]))
    per_lm, per_bill, kept = defaultdict(int), defaultdict(int), []
    for s, t, lm, bill, row in top:
        # at most two votes per lawmaker and three lawmakers per bill, so one roll call does not fill the list
        if row[0] is None or per_lm[lm] >= 2 or per_bill[bill] >= 3:
            continue
        per_lm[lm] += 1
        per_bill[bill] += 1
        kept.append(row)
    ranked = sum(1 for x in top if x[0] < 0)
    log(f"  votes with a donor link: {len(votes):,} ({ranked:,} close or failed); lawmakers "
        f"{len({k[0] for k in votes})}, groups {len({r[14] for r in rows})}")
    desc = ("Floor roll calls where a lawmaker was recorded ABS (absent or not voting) on a day they cast other floor votes, "
            "while a group that supported or opposed the bill in committee analyses or lobbied on it, or that group's PAC, had "
            f"given to committees the lawmaker controls (campaign, officeholder or ballot measure) in the {WINDOW} days before; "
            f"votes that failed or came within {CLOSE} of the number needed to pass rank first. Members miss votes for ordinary "
            "reasons (meetings, conflicts of interest, stepping out, declining to take a side), and many of these groups give "
            "to most lawmakers and take positions on hundreds of bills.")
    return O.write(a.out, "ab", "Skipped votes", desc, kept)


# ------------------------------------------------------------------------------------------------ sp
def held_on_suspense(a, g, d, names, R, leg):
    log("held on suspense")
    sessions = [r[0] for r in d.execute("select distinct session from bills order by 1").fetchall()]
    hist = leg.source(sessions, "BILL_HISTORY_TBL", HISTORY_COLS) if leg else None
    detail = leg.source(sessions, "BILL_DETAIL_VOTE_TBL", VOTE_COLS) if leg else None
    if hist is None or detail is None:
        log("  skipped: needs the pubinfo bill histories and committee roll calls (--leginfo)")
        return None
    d.execute(f"""create table hist as
                  select bill_id, try_cast(action_date as TIMESTAMP)::DATE ad, regexp_replace(action, '\\s+', ' ', 'g') action,
                         ternary_location loc
                  from {hist}""")
    # The last hold in an Appropriations committee, unless the bill came out of committee or passed afterwards.
    d.execute("""create table held as
                 select bill_id, max(ad) ad, arg_max(loc, ad) loc from hist
                 where action ilike '%held%under submission%' and loc in ('CX25', 'CS61') group by 1""")
    d.execute("""create table revived as select distinct h.bill_id from held h join hist x using (bill_id)
                 where x.ad > h.ad and (x.action ilike 'From committee:%do pass%' or x.action ilike 'Read third time%passed%'
                                        or x.action ilike 'Chaptered%' or x.action ilike 'Enrolled%')""")
    nheld, nrev = d.execute("select count(*), (select count(*) from revived) from held").fetchone()
    d.execute("delete from held where bill_id in (select bill_id from revived)")
    log(f"  bills held under submission in Appropriations: {nheld:,} ({nrev} moved later anyway, left out)")
    # Chairs from the committee's own roll calls: member 1 is the chair.
    d.execute(f"""create table chair_days as
                  select location_code loc, try_cast(left(bill_id, 4) as INT) session,
                         try_cast(vote_date_time as TIMESTAMP)::DATE hday, mode(legislator_name) chair
                  from {detail} where location_code in ('CX25', 'CS61') and try_cast(member_order as INT) = 1 group by all""")
    d.execute("create table hb as select h.*, x.session, x.kind, x.num, x.bill from held h join billkeys x using (bill_id)")
    d.execute("""create table hchair as
                 select h.bill_id, arg_min(c.chair, abs(date_diff('day', c.hday, h.ad))) chair
                 from hb h join chair_days c on c.loc = h.loc and c.session = h.session group by 1""")
    d.execute("""create table hb2 as
                 select h.*, c.chair, r.node chair_node, r.full_name chair_name
                 from hb h join hchair c using (bill_id)
                 left join roster r on r.name = c.chair and r.house = case h.loc when 'CX25' then 'A' else 'S' end
                                   and r.session = h.session""")
    for loc, chair, n, first, last in d.execute("""select loc, chair_name, count(*), min(ad), max(ad) from hb2
                                                   group by 1, 2 order by 1, 4""").fetchall():
        log(f"    {HOUSE[APPR[loc]]} Appropriations, chair {chair}: {n} holds {mdy(first)} to {mdy(last)}")
    miss = d.execute("select count(*) from hb2 where chair_node is null").fetchone()[0]
    if miss:
        log(f"  {miss} holds whose chair is not on the roster")
    bl = [r[0] for r in d.execute("select distinct bill from hb2").fetchall()]
    frame(d, "sides0", pd.read_sql(f"""select src grp, dst bill, type from links where type in ('supported', 'opposed')
                                       and dst in ({','.join(map(str, bl))})""", g))
    # a group's side on the bill; one listed on both sides (two spellings merged into one name) counts for neither
    d.execute("""create table sides as
                 select bill, grp, any_value(type) type from sides0 group by 1, 2 having count(distinct type) = 1""")
    d.execute("""create table nside as select bill, count(*) filter (where type = 'opposed') nopp,
                                              count(*) filter (where type = 'supported') nsup from sides group by 1""")
    nopp = d.execute("select count(*) from hb2 join nside using (bill) where nopp > 0").fetchone()[0]
    log(f"  held bills with registered opposition: {nopp:,}")
    affiliates(g, d, """select distinct s.grp from sides s join hb2 using (bill)""")
    d.execute(f"""create table sp as
                  select h.bill, h.session, h.kind, h.num, h.loc, h.ad, h.chair_node, h.chair_name, s.type, s.grp,
                         g.donor, g.gid, g.amount, g.gd, g.fid
                  from hb2 h join nside n using (bill) join sides s on s.bill = h.bill join aff on aff.grp = s.grp
                  join lgifts g on g.lm = h.chair_node and g.donor = aff.donor
                  where n.nopp > 0 and g.gd <= h.ad and g.gd > h.ad - INTERVAL {WINDOW} DAY""")
    rows = d.execute("""select bill, session, kind, num, loc, ad, chair_node, chair_name, type, grp, sum(amount), count(*),
                               max(gd), arg_max(fid, gd), list(gid), list(amount), list(distinct donor)
                        from sp group by bill, session, kind, num, loc, ad, chair_node, chair_name, type, grp""").fetchall()
    counts = {b: (no, ns) for b, no, ns in d.execute("select bill, nopp, nsup from nside").fetchall()}
    nm = ents_named(g, {r[9] for r in rows} | {v for r in rows for v in r[16]})
    per = defaultdict(lambda: {"o": [], "s": []})
    for r in rows:
        per[r[0]]["o" if r[8] == "opposed" else "s"].append(r)
    O = Out(R)
    top = []
    for bill, sd in per.items():
        if not sd["o"]:
            continue                     # only bills whose opponents gave to the chair
        r0 = sd["o"][0]
        session, kind, num, loc, ad, chair, chair_name = r0[1:8]
        b = bill_label(session, kind, num)
        cmte = f"{HOUSE[APPR[loc]]} Appropriations Committee"
        chair_name = chair_name or "the chair"
        cl = surname(chair_name)
        og, sg = {}, {}
        for x in sd["o"]:
            og.update(zip(x[14], x[15]))
        for x in sd["s"]:
            sg.update(zip(x[14], x[15]))
        ot, st = sum(og.values()), sum(sg.values())
        sd["o"].sort(key=lambda x: -x[10])
        no, ns = counts.get(bill, (0, 0))
        ks = len(sd["s"])
        sup_txt = ("; no supporters were listed" if not ns
                   else f"; its only listed supporter gave {money(st)}" if ns == 1 and ks
                   else f"; its only listed supporter gave {cl} nothing in that time" if ns == 1
                   else f"; {ks} of its {ns} listed supporters gave {money(st)}" if ks
                   else f"; none of its {ns} listed supporters gave {cl} anything in that time")
        ko = len(sd["o"])
        opp_txt = "its only listed opponent" if no == 1 else f"{ko} of its {no} listed opponents"
        for x in sd["o"]:
            grp, amt, lastg, fid, vias = x[9], x[10], x[12], x[13], x[16]
            gx = dict(zip(x[14], x[15]))
            O.put(bill, (-amt,), f"{giver(nm, grp, vias)} opposed the bill and gave {chair_name}, chair of the {cmte}, "
                  f"{money(amt)} in the 12 months before the committee held it on {mdy(ad)} (last gift {mdy(lastg)}).",
                  fid, grp, amt, gx)
            text = (f"Opposed {b}, which the {cmte} held under submission on {mdy(ad)}; gave the chair, {chair_name}, "
                    f"{money(amt)} in the 12 months before (last gift {mdy(lastg)}).")
            O.put(grp, (-amt,), text, fid, bill, amt, gx)
            for v in vias:
                if v != grp:
                    O.put(v, (-amt,), f"PAC of {nm.get(grp, '?')}, which opposed {b}, held in the {cmte} on {mdy(ad)}; "
                          f"gave the chair, {chair_name}, {money(amt)} in the 12 months before.", fid, bill, amt, gx)
        lst = "; ".join(f"{nm.get(x[9], '?')}{' (through its PAC)' if set(x[16]) - {x[9]} else ''} {money(x[10])}"
                        for x in sd["o"][:4])
        more = f" and {len(sd['o']) - 4} more" if len(sd["o"]) > 4 else ""
        O.put(chair, (-ot,), f"{b} was held under submission in the {cmte} on {mdy(ad)}; {opp_txt} had given {cl} "
              f"{money(ot)} in the 12 months before: {lst}{more}{sup_txt}.", sd["o"][0][13], bill, ot, og)
        top.append((-ot, [R.get(bill), round(ot), f"{b} held in the {cmte} on {mdy(ad)}: {opp_txt} had given the chair, "
                          f"{chair_name}, {money(ot)} in the prior 12 months{sup_txt}"]))
    top.sort(key=lambda x: x[0])
    log(f"  held bills whose opponents gave to the chair: {len(top):,}")
    desc = ("Bills held under submission on the Assembly or Senate Appropriations suspense file, where they die without a "
            "recorded vote, that groups opposed in committee analyses, with what those opponents or their PACs gave committees "
            f"controlled by the committee's chair (read from its roll calls) in the {WINDOW} days before the hold; supporters' "
            "giving is shown alongside. Appropriations holds hundreds of bills a year, mostly over cost, and the suspense file "
            "is settled with leadership, so these are leads to read, not explanations.")
    return O.write(a.out, "sp", "Held on suspense", desc, [x[1] for x in top if x[1][0] is not None])


def parse(argv):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("graph")
    p.add_argument("out")
    p.add_argument("bills")
    p.add_argument("stage", nargs="?", help="not used; accepted so every pattern module takes the same arguments")
    p.add_argument("positions", nargs="?", help="not used: positions are read from graph.db")
    p.add_argument("--leginfo", help="pubinfo folder (default: 'leginfo' next to bills.duckdb)")
    p.add_argument("--only", default="ab,sp", help="comma-separated keys to build")
    return p.parse_args(argv)


def main(argv=None):
    a = parse(argv if argv is not None else sys.argv[1:])
    R = row_ids(a.out)
    root = a.leginfo or os.path.join(os.path.dirname(os.path.abspath(a.bills)), "leginfo")
    leg = Leginfo(root) if os.path.isdir(root) else None
    if leg is None:
        log(f"no pubinfo folder at {root}")
    g, d, names = load_common(a)
    keys = set(a.only.split(","))
    try:
        if "ab" in keys:
            skipped_votes(a, g, d, names, R, leg)
        if "sp" in keys:
            held_on_suspense(a, g, d, names, R, leg)
    finally:
        if leg:
            leg.close()


if __name__ == "__main__":
    main()
