"""Pattern "sl": paid slate mailers.

    python -m influence.patterns_slate graph.db EXPORT_DIR slate.duckdb

A slate mailer organization sells places on mailers that look like voter guides (stage_slate). Leads, none of them
wrongdoing on its own: slate mailers are legal, and each must say that it is not an official party publication and
mark the candidates and measures that paid to appear.

  * Organizations whose name signals a party, an ideology or a group, and the paid listings that sit oddly with
    that name: candidates of the other party, or payments from the other party's candidates and committees, on a
    mailer with a party in its name; Republicans on a 'progressive' mailer and Democrats on a 'conservative' one;
    'yes' on tax or bond measures on a mailer named for taxpayers or tax fighters; and a side of a statewide
    proposition, or a candidate, that committees named for the same group or party spent their own money against.
  * The biggest sellers and buyers of slate places in each election.

Party: the listed candidate's Form 501, else the paying committee's candidate (Form 501, or the party the graph gives
the candidate), a federal committee's party, or a party named in the payer's name. Group positions: independent
spending by committees named for the group (police, firefighters, teachers, ...) or party, and their gifts to
committees formed for or against the measure.

Writes EXPORT_DIR/patterns.sl.json, keyed by the explorer rows in EXPORT_DIR/ids.txt.gz.
"""
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict

import duckdb

from .load_calaccess import Officials, name_key
from .load_f410 import measure_number
from .load_slate import base_name, listing_text
from .normalize import org_key, person_key
from .patterns import row_ids
from .stage_slate import ELECTION_NAME

KEY = "sl"
KEEP = 12
TOP = 40
TOP_ODD = 26            # headline lines for mismatches; the rest go to the biggest sellers and buyers
GROUP_MIN = 10_000      # a group's committees took a side with at least this much ...
GROUP_SHARE = 0.8       # ... and at least this share of their money on the two sides
T0 = time.time()

# what the name signals: (key, pattern over the name on the statement, words for the sentence)
SIGNALS = [
    ("D", r"\bDEMOCRAT", "Democratic"),
    ("R", r"\bREPUBLICAN|\bGOP\b", "Republican"),
    ("left", r"\bPROGRESSIVE|\bLIBERAL\b|\bOUR REVOLUTION\b|\bWELLSTONE\b", "progressive"),
    ("right", r"\bCONSERVATIVE\b|REPUBLICAN REVOLUTION", "conservative"),
    ("taxpayers", r"TAXPAYER|TAX ?FIGHTER|TAXIFORNIA|TAX LIMITATION|\bPROP(?:OSITION)? 13\b|BUDGET WATCHDOG",
     "taxpayers"),
    ("police", r"\bCOPS\b|\bPOLICE|LAW ENFORCEMENT|PUBLIC SAFETY|\bPORAC\b|SHERIFF|PEACE OFFICER", "police"),
    ("firefighters", r"FIRE ?FIGHTER", "firefighters"),
    ("teachers", r"TEACHER|EDUCATOR|EDUCATION VOTER|QUALITY EDUCATION", "teachers"),
    ("seniors", r"\bSENIOR", "seniors"),
    ("latino", r"LATINO|HISPANIC", "Latino voters"),
    ("women", r"\bWOM[AE]N", "women"),
    ("lgbtq", r"\bLGBT|\bGAY\b|LESBIAN|HARVEY MILK|TOKLAS", "LGBTQ voters"),
    ("black", r"AFRICAN AMERICAN|\bNAACP\b|\bBLACK\b", "Black voters"),
    ("asian", r"\bASIAN|PACIFIC ISLANDER|\bAAPI\b", "Asian American voters"),
    ("green", r"\bGREEN\b|SIERRA CLUB|ENVIRONMENT", "the environment"),
    ("renters", r"\bTENANT|\bRENTER", "renters"),
    ("labor", r"\bLABOR\b|WORKING FAMILIES", "labor"),
]
SIGNAL_RX = [(k, re.compile(rx), words) for k, rx, words in SIGNALS]
SAYS = {k: w for k, _, w in SIGNALS}
# committees whose own money shows where the group or party stands
GROUP_CMTE = {
    "D": r"DEMOCRATIC PARTY|DEMOCRATIC (?:COUNTY )?CENTRAL COMMITTEE",
    "R": r"REPUBLICAN PARTY|REPUBLICAN (?:COUNTY )?CENTRAL COMMITTEE",
    "taxpayers": r"HOWARD JARVIS|TAXPAYERS? ASS(?:OCIATIO)?N",
    "police": r"\bPOLICE|PEACE OFFICERS|DEPUTY SHERIFF|SHERIFFS|\bPORAC\b|CORRECTIONAL PEACE",
    "firefighters": r"FIRE ?FIGHTERS",
    "teachers": r"TEACHERS|EDUCATION ASS(?:OCIATIO)?N",
    "seniors": r"\bAARP\b",
    "latino": r"LATINO",
    "women": r"\bWOMEN",
    "lgbtq": r"EQUALITY CALIFORNIA|\bLGBT",
    "black": r"\bNAACP\b|AFRICAN AMERICAN",
    "asian": r"\bASIAN AMERICAN|\bAAPI\b",
    "green": r"SIERRA CLUB|CONSERVATION VOTERS|ENVIRONMENTAL",
    "renters": r"TENANT|RENTER",
    "labor": r"LABOR FEDERATION|FEDERATION OF LABOR|LABOR COUNCIL|\bSEIU\b",
}
GROUP_RX = {k: re.compile(v) for k, v in GROUP_CMTE.items()}
SIGNALED = {"D": "Democrats", "R": "Republicans", "left": "progressives", "right": "conservatives",
            "taxpayers": "taxpayers", "police": "police", "firefighters": "firefighters", "teachers": "teachers",
            "seniors": "seniors", "latino": "Latino voters", "women": "women", "lgbtq": "LGBTQ voters",
            "black": "Black voters", "asian": "Asian American voters", "green": "the environment", "renters": "renters",
            "labor": "labor"}
STATEWIDE = {"2020-03-03", "2020-11-03", "2021-09-14", "2022-06-07", "2022-11-08", "2024-03-05", "2024-11-05",
             "2025-11-04", "2026-06-02", "2026-11-03", "2028-03-07", "2028-11-07"}
OTHER_PARTY = {"D": "R", "R": "D", "left": "R", "right": "D"}
PARTY_WORD = {"D": "Democrat", "R": "Republican"}
PARTY_ADJ = {"D": "Democratic", "R": "Republican"}
# payers this pattern does not write about (their money still counts in the totals)
NOT_NAMED = re.compile(r"\bCHAMBERS? OF COMMERCE\b|\bCHAMBER\b|\bBOLLINGER\b", re.I)
TAX_MEASURE = re.compile(r"\bBONDS?\b|\bTAX(?:ES)?\b|\bLEVY\b|TRANSACTIONS AND USE|GROSS RECEIPTS|\bASSESSMENT\b", re.I)
NOT_A_TAX = re.compile(r"TAX(?:ES)? (?:CUT|RELIEF|SAVINGS|CREDIT|EXEMPT)|REPEAL|LIMIT|PROTECT|NO NEW TAX|REDUC|"
                       r"TAXPAYER|HOWARD JARVIS|EXEMPT|PROHIBIT|RECALL", re.I)


def log(*a):
    print(f"{time.time() - T0:6.1f}s", *a, flush=True)


def money(x):
    return f"-${-x:,.0f}" if x < 0 else f"${x:,.0f}"


def mdy(d):
    return f"{d.month}/{d.day}/{d.year}" if d else "an unknown date"


def chunks(xs, n=900):
    xs = list(xs)
    for i in range(0, len(xs), n):
        yield xs[i:i + n]


def temp_ids(g, name, ids):
    g.execute(f"DROP TABLE IF EXISTS temp.{name}")
    g.execute(f"CREATE TEMP TABLE {name} (id INTEGER PRIMARY KEY)")
    g.executemany(f"INSERT OR IGNORE INTO {name} VALUES (?)", [(int(i),) for i in ids])


def election(el):
    return ELECTION_NAME.get(str(el)[:10], f"election of {mdy(el)}") if el else "an unknown election"


TAX_WORDS = [(re.compile(r"BUDGET WATCHDOG"), "a watch on public spending"), (re.compile(r"TAX ?FIGHTER|TAXIFORNIA"), "tax fighters"),
             (re.compile(r"TAX LIMITATION"), "tax limitation"), (re.compile(r"PROP(?:OSITION)? 13\b"), "Proposition 13"),
             (re.compile(r"TAXPAYER"), "taxpayers")]


def signals(name):
    """[(key, words)] the organization's name signals ('taxpayers' words say which: tax fighters, Proposition 13)."""
    u = (name or "").upper().replace("’", "'")
    out = [(k, next((w2 for rx2, w2 in TAX_WORDS if rx2.search(u)), w) if k == "taxpayers" else w)
           for k, rx, w in SIGNAL_RX if rx.search(u)]
    keys = {k for k, _ in out}
    if "right" in keys:                 # 'Republican Revolution' signals both; keep the party reading
        out = [x for x in out if x[0] != "right" or "R" not in keys]
    return out


def main(argv=None):
    graph, out, slate_db = (argv or sys.argv[1:])[:3]
    g = sqlite3.connect(f"file:{graph}?mode=ro", uri=True)
    R = row_ids(out)
    log(f"{len(R):,} rows in the export")
    sd = duckdb.connect(slate_db, read_only=True)
    cols = [d[0] for d in sd.execute("SELECT * FROM received LIMIT 0").description]
    rows = [dict(zip(cols, x)) for x in sd.execute("""SELECT * FROM received WHERE status <> 'repeat' AND amount > 0
                                                       AND kind = 'listing'
                                                       ORDER BY slate_id, date, filing_id, line_item""").fetchall()]
    stmt_name = dict(sd.execute("SELECT filing_id, filer_name FROM covers").fetchall())
    orgs = {r[0]: r[1:] for r in sd.execute("SELECT filer_id, name, city FROM orgs").fetchall()}
    names = dict(sd.execute("SELECT filer_id, name FROM names WHERE name IS NOT NULL").fetchall())
    log(f"{len(rows):,} paid listings of {len(orgs)} slate mailer organizations")

    # ---- graph nodes ----
    gid = {}                                            # ('committee', norm) / ('org', norm) / ... -> graph id

    def fetch(kind, norms):
        for ch in chunks(sorted({n for n in norms if n and (kind, n) not in gid})):
            q = ",".join("?" * len(ch))
            for i, n in g.execute(f"SELECT id, norm FROM entity_keys WHERE kind = ? AND norm IN ({q})", [kind] + ch):
                gid[(kind, n)] = i
    fetch("committee", set(orgs) | {r["payer_cmte_id"] for r in rows})
    fetch("committee", {f"fec:{r['payer_fec']}" for r in rows if r["payer_fec"]})

    def party_key(r):
        last = base_name(r["payer_last"], r["agent"]) or ""
        first = (r["payer_first"] or "").strip()
        if r["entity_cd"] == "IND" and first:
            return "person", person_key(last, first, r["payer_city"])
        return "org", org_key(" ".join(x for x in (first, last) if x))
    loose = defaultdict(set)
    for r in rows:
        if not r["payer_cmte_id"] and not r["payer_fec"]:
            k, n = party_key(r)
            loose[k].add(n)
    for k, ns in loose.items():
        fetch(k, ns)

    def payer_gid(r):
        if r["payer_cmte_id"] and ("committee", r["payer_cmte_id"]) in gid:
            return gid[("committee", r["payer_cmte_id"])]
        if r["payer_fec"] and ("committee", f"fec:{r['payer_fec']}") in gid:
            return gid[("committee", f"fec:{r['payer_fec']}")]
        if not r["payer_cmte_id"]:
            return gid.get(party_key(r))
        return None

    def unnamed(r):
        return any(NOT_NAMED.search(x or "") for x in (r["payer_name"], names.get(r["payer_cmte_id"]), r["via_client"] and
                                                       names.get(r["via_client"])))

    slate_gid = {f: gid.get(("committee", f)) for f in orgs}
    sg = {v for v in slate_gid.values() if v}

    # candidates: party from the graph's detail ('Democratic | State Assembly 20'), name index, who controls what
    cand_party, off = {}, Officials()
    cand_name = {}
    for i, name, detail in g.execute("SELECT id, name, detail FROM entities WHERE kind = 'candidate'"):
        p = (detail or "").split(" |")[0]
        if p in ("Democratic", "Republican"):
            cand_party[i] = p[0]
        f, l = Officials.split(name or "")
        if l:
            off.add(i, f or "", l)
        cand_name[i] = name
    controls = defaultdict(set)
    for c, m in g.execute("SELECT src, dst FROM links WHERE type = 'controls'"):
        controls[m].add(c)
    fec_party = {}
    for i, detail in g.execute("SELECT id, detail FROM entities WHERE kind = 'committee' AND norm LIKE 'fec:%' "
                               "AND (detail LIKE '%(D)%' OR detail LIKE '%(R)%')"):
        fec_party[i] = "D" if "(D)" in detail else "R"

    def listed_candidate(r, payer):
        """Graph node of the listed candidate: by name for state offices, else the paying committee's candidate."""
        if r["target_kind"] != "candidate" or not r["target"]:
            return None
        f, l = Officials.split(r["target"])
        if not l:
            return None
        for c in sorted(controls.get(payer, ())) if payer else ():
            if l == Officials.split(cand_name.get(c) or "")[1]:
                return c
        if r["office_cd"] in ("ASM", "SEN", "GOV", "LTG", "SOS", "CON", "TRE", "ATT", "SUP", "BOE", "INS"):
            c = off.by_full.get((f, l))
            if c:
                return max(c, key=lambda e: off.weight[e])
        return None

    def payer_party(r, payer):
        """(party, how) for the payer: its candidate (graph detail or Form 501), a federal committee, its name."""
        for c in sorted(controls.get(payer, ())) if payer else ():
            if c in cand_party:
                return cand_party[c], "candidate"
        said = name_party(r["payer_name"])
        if r["payer_party"] and r["payer_party"] != said:      # stage_slate: the committee's Form 501
            return r["payer_party"], "candidate"
        if payer in fec_party:
            return fec_party[payer], "federal"
        return (said, "name") if said else (None, None)

    # ---- where groups and parties put their own money on statewide propositions and candidates ----
    mnum = {}
    for i, norm, name in g.execute("SELECT id, norm, name FROM entities WHERE kind = 'measure'"):
        yn = measure_number(norm, name)
        if yn:
            mnum[i] = yn
    sig_of = defaultdict(set)
    for i, name in g.execute("SELECT id, name FROM entities WHERE kind = 'committee'"):
        if i in sg:
            continue
        u = (name or "").upper()
        for k, rx in GROUP_RX.items():
            if rx.search(u):
                sig_of[i].add(k)
    temp_ids(g, "grp", sig_of)
    side = defaultdict(lambda: {"S": 0.0, "O": 0.0})        # (signal, (year, prop) or candidate id) -> money by side
    how = defaultdict(set)
    for src, dst, typ, total in g.execute("""SELECT l.src, l.dst, l.type, l.total FROM links l JOIN grp ON grp.id = l.src
                                             WHERE l.type IN ('ie_support', 'ie_oppose') AND l.total > 0"""):
        so = "S" if typ == "ie_support" else "O"
        tgt = mnum.get(dst, dst)
        for k in sig_of[src]:
            side[(k, tgt)][so] += total
            how[(k, tgt)].add("spent")
    formed = defaultdict(set)
    for src, dst, typ in g.execute("SELECT src, dst, type FROM links WHERE type IN ('supported', 'opposed')"):
        if dst in mnum:
            formed[src].add((mnum[dst], "S" if typ == "supported" else "O"))
    for src, dst, total in g.execute("""SELECT l.src, l.dst, l.total FROM links l JOIN grp ON grp.id = l.src
                                        WHERE l.type = 'gave' AND l.total > 0"""):
        for yn, so in formed.get(dst, ()):
            for k in sig_of[src]:
                side[(k, yn)][so] += total
                how[(k, yn)].add("gave")

    def group_side(k, tgt):
        s = side.get((k, tgt))
        if not s:
            return None, 0
        for a, b in (("S", "O"), ("O", "S")):
            if s[a] >= GROUP_MIN and s[a] >= GROUP_SHARE * (s[a] + s[b]):
                return a, s[a]
        return None, 0
    log(f"committees named for a group or party: {len(sig_of):,}; sides taken: {len(side):,}")

    # ---- the mismatches ----
    hits = []           # dicts: r, payer gid, candidate gid, kind, reason
    for r in rows:
        sname = stmt_name.get(r["filing_id"]) or orgs[r["slate_id"]][0]
        sigs = signals(sname) or signals(orgs[r["slate_id"]][0])
        if not sigs or unnamed(r):
            continue
        payer = payer_gid(r)
        cand = listed_candidate(r, payer)
        for k, words in sigs:
            reason = None
            if k in OTHER_PARTY:
                other = OTHER_PARTY[k]
                cp = r["cand_party"] or (cand_party.get(cand) if cand else None)
                if r["target_kind"] == "candidate" and cp == other:
                    reason = f"{r['target']} ran as a {PARTY_WORD[other]}"
                elif not (r["target_kind"] == "candidate" and cp):
                    pp, src = payer_party(r, payer)
                    if pp == other:
                        reason = {"candidate": f"the payer is a {PARTY_ADJ[other]} candidate's committee",
                                  "federal": f"the payer is a {PARTY_ADJ[other]} federal committee",
                                  "name": f"the payer's name says {PARTY_ADJ[other]}"}[src]
            if not reason and k == "taxpayers" and r["target_kind"] == "measure" and r["sup_opp"] == "S":
                text = f"{r['target'] or ''} {r['bal_name'] or ''}"
                if TAX_MEASURE.search(text) and not NOT_A_TAX.search(text):
                    reason = "it is a tax or bond measure"
            if not reason and k in GROUP_RX and r["sup_opp"] in ("S", "O"):
                tgt = (r["prop_year"], r["prop"]) if r["target_kind"] == "measure" and r["prop"] else cand
                gs, amt = group_side(k, tgt) if tgt else (None, 0)
                if gs and gs != r["sup_opp"]:
                    what = f"Prop {r['prop']}" if r["target_kind"] == "measure" else r["target"]
                    verb = "spent" if how[(k, tgt)] == {"spent"} else "put"
                    whose = f"{PARTY_ADJ[k]} Party committees" if k in PARTY_ADJ else f"committees named for {SIGNALED[k]}"
                    reason = f"{whose} {verb} {money(amt)} {'for' if gs == 'S' else 'against'} {what}"
            if reason:
                hits.append(dict(r=r, payer=payer, cand=cand, sig=k, words=words, reason=reason, sname=sname))
                break
    log(f"paid listings at odds with the mailer's name: {len(hits):,}")

    # ---- write rows ----
    P = defaultdict(lambda: {"n": 0, "a": 0.0, "rows": []})

    def put(row, weight, sentence, filing, other, amount):
        if row is None:
            return
        e = P[row]
        e["n"] += 1
        e["a"] += amount or 0
        e["rows"].append((weight, [sentence, filing or None, other, round(amount) if amount else None]))

    def calls(sname):
        return f"which calls itself {sname.strip()}"

    # one sentence per payer, mailer, day and reason
    grouped = defaultdict(list)
    for h in hits:
        r = h["r"]
        grouped[(r["slate_id"], h["payer"] or r["payer_name"], r["date"], h["reason"])].append(h)
    per_slate = defaultdict(lambda: {"a": 0.0, "n": 0, "payers": set(), "big": None})
    for (fid, _, d, reason), hs in grouped.items():
        r0 = hs[0]["r"]
        amt = sum(h["r"]["amount"] for h in hs)
        what = [t for t in dict.fromkeys(listing_text(h["r"]) for h in hs) if t]
        listing = "; ".join(what[:3]) + (f" and {len(what) - 3} more" if len(what) > 3 else "")
        payer = base_name(r0["payer_name"], r0["agent"]) or "an unnamed payer"
        sname = hs[0]["sname"]
        s_row, p_row = R.get(slate_gid.get(fid)), R.get(hs[0]["payer"])
        tail = f" ({listing})" if listing else ""
        put(p_row, amt, f"Paid {money(amt)} on {mdy(d)} to be listed{tail} on a slate mailer {calls(sname)}; {reason}.",
            r0["filing_id"], s_row, amt)
        put(s_row, amt, f"Took {money(amt)} on {mdy(d)} from {payer} to list {listing or 'it'}; {reason}.",
            r0["filing_id"], p_row, amt)
        for c in {h["cand"] for h in hs if h["cand"] and h["cand"] != hs[0]["payer"]}:
            put(R.get(c), amt, f"Listed on a slate mailer {calls(sname)}, paid {money(amt)} by {payer} on {mdy(d)}; "
                               f"{reason}.", r0["filing_id"], s_row, amt)
        x = per_slate[(fid, hs[0]["sig"], hs[0]["words"])]
        x["a"] += amt
        x["n"] += 1
        x["payers"].add(hs[0]["payer"] or r0["payer_name"])
        if x["big"] is None or amt > x["big"][0]:
            x["big"] = (amt, payer, d, listing, reason, sname)

    # ---- biggest sellers and buyers per election ----
    sellers = defaultdict(lambda: defaultdict(float))
    buyers = defaultdict(lambda: defaultdict(float))
    s_payers, b_slates, b_name, b_gid = defaultdict(set), defaultdict(set), defaultdict(Counter), {}
    b_via = set()                       # (election, buyer) whose consultant paid for some of the places
    clients = {r["via_client"] for r in rows if r["via_client"] and (r["payer_key"] or "").startswith("agent:")}
    fetch("committee", clients)
    client_name = {}
    for ch in chunks(sorted({gid[("committee", c)] for c in clients if ("committee", c) in gid})):
        client_name.update(g.execute(f"SELECT id, name FROM entities WHERE id IN ({','.join('?' * len(ch))})", ch))
    for r in rows:
        el = r["elect"]
        sellers[el][r["slate_id"]] += r["amount"]
        who = r["payer_cmte_id"] or r["payer_fec"] or name_key(base_name(r["payer_name"], r["agent"]) or "")
        s_payers[(el, r["slate_id"])].add(who)
        c = r["via_client"] if (r["payer_key"] or "").startswith("agent:") else None
        if c and gid.get(("committee", c)):
            # a consultant named as the payer, paid by a client whose own reports show the money: the client bought
            who = c
            b_via.add((el, who))
            b_gid.setdefault(who, gid[("committee", c)])
            b_name[who][names.get(c) or client_name.get(gid[("committee", c)]) or "an unnamed payer"] += 1
        else:
            b_gid.setdefault(who, payer_gid(r))
            b_name[who][base_name(r["payer_name"], r["agent"]) or names.get(r["payer_cmte_id"]) or "an unnamed payer"] += 1
        if unnamed(r):
            b_gid[who] = None
        buyers[el][who] += r["amount"]
        b_slates[(el, who)].add(r["slate_id"])
    ordinal = ["the most", "the second most", "the third most"]
    big_lines = []
    for el in sorted((e for e in sellers if e), reverse=True):
        total = sum(sellers[el].values())
        if total < 100_000:
            continue
        for i, (fid, amt) in enumerate(sorted(sellers[el].items(), key=lambda kv: -kv[1])[:3]):
            row = R.get(slate_gid.get(fid))
            n = len(s_payers[(el, fid)])
            text = (f"Took in {money(amt)} from {n:,} payer{'s' if n != 1 else ''} for listings before the "
                    f"{election(el)}, {ordinal[i]} of any slate mailer organization ({amt / total:.0%} of "
                    f"{money(total)} reported)")
            put(row, amt / 10, text + ".", None, None, None)
            if i == 0 and row is not None:
                big_lines.append((el, 0, [row, round(amt), f"{orgs[fid][0]}: {text[0].lower()}{text[1:]}"], amt))
        for i, (who, amt) in enumerate(sorted(buyers[el].items(), key=lambda kv: -kv[1])[:3]):
            row = R.get(b_gid.get(who))
            n = len(b_slates[(el, who)])
            text = (f"Paid {money(amt)} to {n} slate mailer organization{'s' if n != 1 else ''} "
                    f"{'(some through a consultant) ' if (el, who) in b_via else ''}for listings before "
                    f"the {election(el)}, {ordinal[i]} of any payer ({amt / total:.0%} of {money(total)} reported)")
            put(row, amt / 10, text + ".", None, None, None)
            if i == 0 and row is not None:
                big_lines.append((el, 1, [row, round(amt), f"{b_name[who].most_common(1)[0][0]}: {text[0].lower()}{text[1:]}"],
                                  amt))

    # ---- headline ----
    odd = []
    for (fid, k, words), x in per_slate.items():
        row = R.get(slate_gid.get(fid))
        if row is None:
            continue
        amt, payer, d, listing, reason, sname = x["big"]
        n = len(x["payers"])
        odd.append((x["a"], [row, round(x["a"]),
                    f"{sname.strip()}, a slate mailer whose name signals {SIGNALED[k] if k != 'taxpayers' else words}: "
                    f"{money(x['a'])} from {n} "
                    f"payer{'s' if n != 1 else ''} for listings at odds with that; largest {money(amt)} from {payer} on "
                    f"{mdy(d)}{' (' + listing + ')' if listing else ''}: {reason}"]))
    odd.sort(key=lambda t: -t[0])
    top, seen = [], set()
    for _, t in odd:
        if len(top) >= TOP_ODD:
            break
        if t[0] not in seen:
            top.append(t)
            seen.add(t[0])
    at = {t[0]: t for t in top}
    also = defaultdict(lambda: defaultdict(list))     # one line per name: its other biggest-seller/buyer elections
    for el, role, t, amt in sorted(big_lines, key=lambda x: (str(x[0])[:10] not in STATEWIDE, -int(str(x[0])[:4]),
                                                             -int(str(x[0])[5:7]), x[1])):
        if t[0] in at:
            if str(el)[:10] in STATEWIDE:
                also[t[0]][role].append(f"the {election(el)} ({money(amt)})")
        elif len(top) < TOP:
            top.append(t)
            at[t[0]] = t
    for row, roles in also.items():
        for role, parts in sorted(roles.items()):
            ls = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
            at[row][2] += f"; also the biggest {('seller', 'buyer')[role]} of slate places before {ls}"

    p_out = {}
    for row, e in P.items():
        e["rows"].sort(key=lambda x: -x[0])
        p_out[str(row)] = {"n": e["n"], "a": round(e["a"]), "rows": [r for _, r in e["rows"][:KEEP]]}
    doc = {"key": KEY, "title": "Paid slate mailers",
           "desc": ("Compares what slate mailers, which look like voter guides, say about themselves in their names (a "
                    "party, an ideology, a group such as police, firefighters or taxpayers) with who paid to be listed on "
                    "them and what they listed, and ranks the biggest sellers and buyers of slate places in each "
                    "election. Slate mailers are legal: candidates and campaigns of any side may buy a place, and each "
                    "mailer must say it is not an official party publication and mark the paid listings."),
           "top": top, "p": p_out}
    path = os.path.join(out, f"patterns.{KEY}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, separators=(",", ":"), ensure_ascii=False)
    log(f"wrote {path}: {len(p_out):,} names, {len(top)} headline rows, {os.path.getsize(path) / 1e6:.1f} MB")


def name_party(s):
    k = name_key(s or "")
    if re.search(r"\bREPUBLICAN|\bGOP\b", k):
        return "R"
    if re.search(r"\bDEMOCRAT", k):
        return "D"
    return None


if __name__ == "__main__":
    main()
