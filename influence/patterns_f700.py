"""Pattern f7: officials whose Form 700 lists a company that also lobbied on, or took a side on, a bill the
official voted on.

    python -m influence.patterns_f700 graph.db OUT_DIR f700.duckdb

Form 700 ties are the holds, income, position and gift edges from source fppc:form700 in graph.db. When the
graph was built without them (before the next rebuild), the ties come from running influence.load_f700 on an
in-memory copy of the graph's names (load_f700.shadow_graph, graph.db opened read-only), so the leads are the
ones the rebuild will give. Companies' interest in a bill: lobbied, supported and opposed edges. Votes:
voted_yes and voted_no edges, kept when the vote fell within a year of a statement that listed the company
(for gifts and travel, of the gift). Political party and campaign committees are left out. A Form 700 gift
the giver also reported as a lobbying expense is in the graph without an amount (load_f700); its value is read
from the note. A holding or income listed in several years shows the latest statement's range and year.

Reads OUT_DIR/ids.txt.gz (graph id -> explorer row) and writes OUT_DIR/patterns.f7.json:
  {"key": "f7", "title", "desc", "top": [[row, amount, text], ...], "p": {row: {"n", "a", "rows": [[sentence,
   filing_id, other_row, amount], ...]}}}
Officials' rows list their companies; companies' rows list the officials. A company or group that files campaign
reports is a committee node in the graph (Microsoft's major-donor filings, a trade group's PAC) and counts as a
company; candidates' committees and party committees do not.
"""
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from collections import defaultdict

from .normalize import org_key
from .patterns import row_ids

S = "fppc:form700"
KEEP, TOP = 12, 40
TYPES = ("holds", "income", "position", "gift")
SKIP = re.compile(r"\b(DEMOCRATIC|REPUBLICAN|LIBERTARIAN|GREEN|PEACE AND FREEDOM|AMERICAN INDEPENDENT) PARTY\b|"
                  r"\bPARTY OF\b|\bCAUCUS\b|\bFOR (ASSEMBLY|SENATE|GOVERNOR|LIEUTENANT GOVERNOR|STATE|CONTROLLER|"
                  r"TREASURER|ATTORNEY GENERAL|SECRETARY OF STATE|INSURANCE COMMISSIONER|SUPERINTENDENT)\b", re.I)
# Holdings are listed under the parent's name; its lobbying and bill positions may be filed under a subsidiary's.
PARENT = {"ALPHABET": ["GOOGLE"], "PG AND E": ["PACIFIC GAS AND ELECTRIC"],
          "EDISON INTERNATIONAL": ["SOUTHERN CALIFORNIA EDISON"],
          "SEMPRA": ["SAN DIEGO GAS AND ELECTRIC", "SOUTHERN CALIFORNIA GAS"],
          "SEMPRA ENERGY": ["SAN DIEGO GAS AND ELECTRIC", "SOUTHERN CALIFORNIA GAS"],
          "UNION PACIFIC": ["UNION PACIFIC RAILROAD"], "BERKSHIRE HATHAWAY": ["BNSF RAILWAY", "PACIFICORP"],
          "CVS HEALTH": ["CVS PHARMACY", "AETNA"], "ELEVANCE HEALTH": ["ANTHEM BLUE CROSS"],
          "WELLS FARGO AND": ["WELLS FARGO BANK"], "WELLS FARGO": ["WELLS FARGO BANK"]}
GENERIC_TAIL = {"COM", "WHOLESALE", "PLATFORMS", "SERVICES", "HOLDINGS", "GROUP", "AFFILIATED", "AFFILIATES",
                "ENTITIES", "AND", "ITS", "INCORPORATED", "CORPORATION", "CORP", "INC", "COMPANY", "CO", "LLC", "LP",
                "LTD", "PLC", "NV", "SA", "AG", "CLASS", "A", "B", "C", "COMMON", "STOCK", "SHARES"}
YEARS = re.compile(r"Form 700 (\d{4}(?:-\d{4})?(?:, \d{4}(?:-\d{4})?)*)$")
MONEY = re.compile(r"(Over |Under |Less than |More than )?\$\d")
VALUE = re.compile(r"Form 700 value \$([\d,]+(?:\.\d+)?)$")
LABEL = {
    "Form 700 investment (A-1)": "investment",
    "Form 700 business entity or trust (A-2)": "ownership share of 10% or more",
    "Form 700 held through a business (A-2)": "investment held through the official's business",
    "Form 700 income (C)": "income",
    "Form 700 spouse's income (C)": "spouse's or partner's income",
    "Form 700 loan (C)": "loan",
    "Form 700 real property loan (B)": "loan on real property",
    "Form 700 rental income (B)": "rent paid",
    "Form 700 income to the official's business (A-2)": "income to the official's business",
    "Form 700 travel payment reported as income (E)": "travel payment reported as income",
    "Form 700 business position (A-2)": "position",
    "Form 700 business position (C)": "position",
    "Form 700-P prospective employment": "prospective employment",
    "Form 700 gift": "gift",
    "Form 700 travel": "gifted travel",
}
T0 = time.time()


def log(*a):
    print(f"{time.time() - T0:6.0f}s", *a, flush=True)


def usd(x):
    return f"${x:,.0f}"


def mdy(d):
    s = str(d or "")[:10]
    return f"{int(s[5:7])}/{int(s[8:10])}/{s[:4]}" if len(s) == 10 and s[4] == "-" else s


def span(years):
    ys = sorted(set(years))
    if not ys:
        return ""
    return str(ys[0]) if ys[0] == ys[-1] else f"{ys[0]}-{ys[-1]}"


def years_of(note, date):
    m = YEARS.search(note or "")
    ys = []
    if m:
        for part in m.group(1).split(", "):
            a, _, b = part.partition("-")
            ys.extend(range(int(a), int(b or a) + 1))
    if not ys and date and str(date)[:4].isdigit():
        ys = [int(str(date)[:4])]
    return ys


def core(name):
    """Company name without listing noise: 'Amazon.com, Inc.' and 'AMAZON' -> 'AMAZON'; 'AT&T Services, Inc. and its
    affiliates' -> 'AT AND T'; 'Meta Platforms, Inc. (formerly Facebook)' -> 'META'."""
    toks = org_key(name).split()
    while len(toks) > 1 and toks[-1] in GENERIC_TAIL:
        toks = toks[:-1]
    return " ".join(toks)


def chunks(xs, n=900):
    xs = list(xs)
    for i in range(0, len(xs), n):
        yield xs[i:i + n]


def form700_edges(g, graph_path, f700_path):
    """(src, dst, type, amount, date, category, note, filing_id, n) of every Form 700 edge, and whether they came
    from graph.db or from a dry run of the loader."""
    rows = g.execute(f"""SELECT src, dst, type, amount, date, category, note, filing_id, n FROM edges
                         WHERE type IN ({','.join('?' * len(TYPES))}) AND source = ?""", (*TYPES, S)).fetchall()
    if rows:
        return rows, "graph", {}
    if not f700_path or not os.path.exists(f700_path):
        raise SystemExit("graph.db has no Form 700 edges and no f700.duckdb was given")
    from .load_f700 import load_f700, shadow_graph
    log("graph.db has no Form 700 edges yet: running the loader on an in-memory copy of its names")
    sg = shadow_graph(graph_path, log=log)
    st = load_f700(sg, f700_path, log=log)
    sg.flush()
    rows = sg.db.execute("SELECT src, dst, type, amount, date, category, note, filing_id, n FROM edges WHERE source = ?",
                         (S,)).fetchall()
    new = st["first_new"]
    names = {e: (sg.rows[e - 1][1], sg.rows[e - 1][2], sg.rows[e - 1][7]) for r in rows for e in r[:2] if e >= new}
    sg.db.close()
    shutil.rmtree(sg.tmpdir, ignore_errors=True)
    return rows, "dry run", names


def main(argv=None):
    graph, out, f700 = (list(argv or sys.argv[1:]) + [None])[:3]
    R = row_ids(out)
    log(f"{len(R):,} rows in the export")
    g = sqlite3.connect(f"file:{graph}?mode=ro", uri=True)
    edges, origin, ent = form700_edges(g, graph, f700)
    log(f"Form 700 edges: {len(edges):,} ({origin})")

    ties = defaultdict(list)    # (official, company) -> [(type, category, amount, note, filing_id, years, date)]
    marks = []                  # Form 700 gifts the giver also reported as lobbying expenses (n = 0, no amount)
    for s, d, t, amt, date, cat, note, fid, n in edges:
        o, c = (d, s) if t in ("income", "gift") else (s, d)
        if t == "gift" and n == 0:
            marks.append((o, c, date, cat, note, fid))
            continue
        ties[(o, c)].append((t, cat, amt, note, fid, years_of(note, date) if t != "gift" else years_of(None, date), date))
    # such a gift's own value is at the end of its note
    n_found = 0
    for o, c, date, cat, note, fid in marks:
        m = VALUE.search(note or "")
        if m:
            ties[(o, c)].append(("gift", cat, float(m.group(1).replace(",", "")), note, fid, years_of(None, date), date))
            n_found += 1
    if marks:
        log(f"Form 700 gifts also on the giver's lobbying reports: {len(marks):,} ({len(marks) - n_found:,} without a value)")
    ids = {x for k in ties for x in k} - set(ent)
    for ch in chunks(ids):
        for eid, kind, name, detail in g.execute(
                f"SELECT id, kind, name, detail FROM entities WHERE id IN ({','.join('?' * len(ch))})", ch):
            ent[eid] = (kind, name, detail)
    officials = {o for o, c in ties if ent.get(o, ("",))[0] in ("candidate", "official")}
    # Companies and groups that file campaign reports are committee nodes (a company's major-donor filing, a trade
    # group's PAC), and their lobbying and bill positions are often filed under that node; candidates' own
    # committees and party committees are left out.
    cands = {c for o, c in ties if ent.get(c, ("",))[0] == "committee"}
    controlled = set()
    for ch in chunks(cands):
        controlled |= {r[0] for r in g.execute(f"""SELECT DISTINCT dst FROM links WHERE type = 'controls'
                                                   AND dst IN ({','.join('?' * len(ch))})""", ch)}
    companies = {c for o, c in ties if ent.get(c, ("",))[0] in ("org", "firm", "agency", "person", "committee")
                 and c not in controlled and not SKIP.search(ent[c][1] or "")}
    log(f"officials: {len(officials):,}; companies and sources: {len(companies):,}")

    # every group that lobbied or took a side on a bill, by core name, so a holding listed as 'Amazon.com Inc' finds
    # the lobbying filed as 'Amazon', and 'Alphabet' finds Google's
    lob_ids = [r[0] for r in g.execute("SELECT DISTINCT src FROM links WHERE type IN ('lobbied', 'supported', 'opposed')")]
    by_core = defaultdict(set)
    lname = {}
    for ch in chunks(lob_ids):
        for eid, kind, name in g.execute(f"SELECT id, kind, name FROM entities WHERE id IN ({','.join('?' * len(ch))})", ch):
            if kind in ("org", "firm", "agency", "committee"):
                lname[eid] = name
                k = core(name)
                if len(k) >= 3:
                    by_core[k].add(eid)
    family = {}
    for c in companies:
        k = core(ent[c][1]) if ent[c][0] != "person" else ""
        fam = {c} | by_core.get(k, set())
        for t in PARENT.get(k, ()):
            fam |= by_core.get(t, set())
        family[c] = fam
    members = {x for f in family.values() for x in f}
    interest_raw = defaultdict(lambda: defaultdict(set))
    for ch in chunks(members):
        for src, dst, t in g.execute(f"""SELECT src, dst, type FROM links WHERE src IN ({','.join('?' * len(ch))})
                                         AND type IN ('lobbied', 'supported', 'opposed')""", ch):
            interest_raw[src][dst].add(t)
    interest = {}       # company -> bill -> {lobbied, supported, opposed}
    via = {}            # company -> bill -> other names the interest was filed under
    for c, fam in family.items():
        bills, names = defaultdict(set), defaultdict(set)
        for x in fam:
            for b, ts in interest_raw.get(x, {}).items():
                bills[b] |= ts
                if x != c:
                    names[b].add(lname.get(x) or "")
        if bills:
            interest[c] = bills
            via[c] = names
    votes = defaultdict(lambda: defaultdict(list))       # official -> bill -> [(date, type)]
    for ch in chunks(officials):
        for src, dst, t, date in g.execute(f"""SELECT src, dst, type, date FROM edges WHERE src IN ({','.join('?' * len(ch))})
                                               AND type IN ('voted_yes', 'voted_no') AND date IS NOT NULL""", ch):
            votes[src][dst].append((date, t))
    log(f"companies with bill interests: {len(interest):,}; officials with votes: {len(votes):,}")

    pairs = {}
    for (o, c), ts in ties.items():
        if o not in votes or c not in interest:
            continue
        common = set(votes[o]) & set(interest[c])
        if not common:
            continue
        hit_ties, bills = [], {}
        for tie in ts:
            ys = tie[5]
            if not ys:
                continue
            lo, hi = min(ys) - 1, max(ys) + 1
            got = False
            for b in common:
                vs = [v for v in votes[o][b] if lo <= int(v[0][:4]) <= hi]
                if vs:
                    got = True
                    last = max(vs)
                    if b not in bills or last > bills[b]:
                        bills[b] = last
            if got:
                hit_ties.append(tie)
        if hit_ties:
            pairs[(o, c)] = (hit_ties, bills)
    log(f"official-company pairs: {len(pairs):,}")

    bill_ids = {b for _, bills in pairs.values() for b in bills}
    bname = {}
    for ch in chunks(bill_ids):
        for eid, name in g.execute(f"SELECT id, name FROM entities WHERE id IN ({','.join('?' * len(ch))})", ch):
            bname[eid] = (name or "").split(":")[0].strip()

    def tie_text(hit):
        parts, gifts, kinds = [], defaultdict(lambda: [0, 0.0, []]), {}
        for t, cat, amt, note, fid, ys, date in hit:
            lab = LABEL.get(cat, (cat or t).replace("Form 700 ", ""))
            if t == "gift":
                gsum = gifts[lab]
                gsum[0] += 1
                gsum[1] += amt or 0
                gsum[2].extend(ys)
                continue
            first = (note or "").split(";")[0].strip()
            k = kinds.setdefault((t, lab), {"years": set(), "latest": ("", ""), "amt": 0})
            k["years"].update(ys)
            k["amt"] = max(k["amt"], amt or 0)
            if (str(date or ""), first) > k["latest"]:
                k["latest"] = (str(date or ""), "" if YEARS.search(first) else first)
        for (t, lab), k in sorted(kinds.items(), key=lambda kv: -kv[1]["amt"]):
            (latest, first), ys = k["latest"], k["years"]
            when = span(ys)
            if len(set(ys)) > 1:
                # the range is the latest statement's; earlier ones may give another
                when = f"listed {when}"
                if t != "position" and MONEY.match(first) and latest[:4].isdigit():
                    first = f"{first} in {latest[:4]}"
            if t == "position":
                parts.append(f"{lab}: {first} ({when})" if first else f"{lab} ({when})")
            else:
                parts.append(f"{lab}, {first} ({when})" if first else f"{lab} ({when})")
        for lab, (n, total, ys) in gifts.items():
            word = lab if n == 1 else ("gifts" if lab == "gift" else f"{lab} payments")
            parts.append(f"{n} {word} worth {usd(total)} ({span(ys)})" if n > 1 else f"{word} worth {usd(total)} ({span(ys)})")
        return "; ".join(parts[:3]) + (f"; and {len(parts) - 3} more" if len(parts) > 3 else "")

    def filed_as(vc, bills):
        """' (filed as Google, Inc.)' when the lobbying or positions on these bills name another node of the company."""
        own = sum(1 for b in bills if not vc.get(b))
        others = sorted({n for b in bills for n in vc.get(b, ()) if n})
        if not others:
            return ""
        return f" (filed as {', '.join(others[:2])}{' and others' if len(others) > 2 else ''}" + \
               (")" if own == 0 else " and under its own name)")

    def rel_text(ic, bills):
        kinds = set().union(*(ic[b] for b in bills))
        if kinds == {"lobbied"}:
            return "lobbied on"
        if kinds == {"supported"}:
            return "registered support for"
        if kinds == {"opposed"}:
            return "registered opposition to"
        return "lobbied on or took a side on"

    def bill_list(bills, k=3):
        items = sorted(bills.items(), key=lambda kv: kv[1][0], reverse=True)
        txt = "; ".join(f"{bname.get(b, 'bill')}, {'yes' if v[1] == 'voted_yes' else 'no'} {mdy(v[0])}" for b, v in items[:k])
        return txt + (f"; and {len(items) - k} more" if len(items) > k else "")

    def amount(hit):
        """Gifts add up; a holding, income or loan listed under two names or on several statements counts once."""
        best = defaultdict(float)
        total = 0.0
        for t in hit:
            if t[0] == "gift":
                total += t[2] or 0
            else:
                best[t[1]] = max(best[t[1]], t[2] or 0)
        return round(total + sum(best.values()))

    def latest_fid(hit):
        return max(hit, key=lambda t: (str(t[6] or ""), t[4] or ""))[4]

    P = defaultdict(lambda: {"n": 0, "a": 0, "rows": []})
    nb = defaultdict(set)
    groups = defaultdict(list)          # (official, company core name) -> companies
    for (o, c) in pairs:
        groups[(o, core(ent[c][1]) if ent[c][0] != "person" else c)].append(c)
    for (o, _), cs in groups.items():
        ro = R.get(o)
        if ro is None:
            continue
        cs.sort(key=lambda c: (R.get(c) is None, -amount(pairs[(o, c)][0])))
        c = cs[0]
        hit = [t for x in cs for t in pairs[(o, x)][0]]
        bills = {}
        for x in cs:
            for b, v in pairs[(o, x)][1].items():
                if b not in bills or v > bills[b]:
                    bills[b] = v
        ic, vc = defaultdict(set), defaultdict(set)     # bill interests of all the names merged here
        for x in cs:
            for b, ts in interest[x].items():
                ic[b] |= ts
                vc[b] |= {n for n in via[x].get(b, ()) if n != ent[c][1]}
        a, k = amount(hit), len(bills)
        s_ = (f"{ent[c][1]}: {tie_text(hit)}. It {rel_text(ic, bills)} {k} bill{'s' if k > 1 else ''} {ent[o][1]} voted on"
              f"{filed_as(vc, bills)}: {bill_list(bills)}.")
        p = P[ro]
        p["n"] += 1
        p["a"] += a
        p["rows"].append([s_, latest_fid(hit), R.get(c), a or None, k])
        nb[ro] |= set(bills)
    # company view: one row per official
    for (o, c), (hit, bills) in pairs.items():
        rc = R.get(c)
        if rc is None or rc in nb:
            continue
        a, k = amount(hit), len(bills)
        s_ = (f"{ent[o][1]} ({(ent[o][2] or ent[o][0]).split(' | Form 700')[0]}): {tie_text(hit)}. "
              f"Voted on {k} bill{'s' if k > 1 else ''} it {rel_text(interest[c], bills)}{filed_as(via[c], bills)}: "
              f"{bill_list(bills)}.")
        p = P[rc]
        p["n"] += 1
        p["a"] += a
        p["rows"].append([s_, latest_fid(hit), R.get(o), a or None, k])
    for p in P.values():
        p["rows"].sort(key=lambda x: (-(x[3] or 0), -x[4], x[0]))
        p["rows"] = [x[:4] for x in p["rows"][:KEEP]]
    ranked = sorted((r for r in nb), key=lambda r: (-P[r]["a"], -P[r]["n"], r))[:TOP]
    name_of_row = {R.get(o): ent[o][1] for o, _ in pairs if R.get(o) is not None}
    top = [[r, P[r]["a"], f"{name_of_row[r]}: Form 700 lists {P[r]['n']} compan{'ies' if P[r]['n'] > 1 else 'y'} or "
                          f"source{'s' if P[r]['n'] > 1 else ''} that lobbied on or took a side on {len(nb[r])} "
                          f"bill{'s' if len(nb[r]) > 1 else ''} this official voted on"] for r in ranked]
    doc = {
        "key": "f7",
        "title": "Form 700 interests and votes",
        "desc": ("Companies and other sources on an official's Form 700 (investments, income, business positions, "
                 "gifts and travel) that lobbied on or took a side on bills the official voted on within a year of "
                 "the statement or gift. Large companies lobby on many bills and lawmakers cast thousands of votes, so "
                 "overlaps are common, and a disclosed interest does not by itself show a conflict of interest."),
        "top": top,
        "p": {str(r): v for r, v in P.items()},
    }
    path = os.path.join(out, "patterns.f7.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, separators=(",", ":"), ensure_ascii=False)
    log(f"wrote {path}: {len(nb):,} officials, {sum(1 for r in P if r not in nb):,} companies, "
        f"{os.path.getsize(path) / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
