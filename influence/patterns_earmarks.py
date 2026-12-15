"""Budget earmarks near lobbying and political money.

  em   an organization named in the Budget Act's "legislative priorities" (load_earmarks: 'earmarked' edges from
       the department that pays it) that, within two years before the bill setting the earmark was chaptered,
       (a) paid a lobbying firm or lobbied a Budget Act bill itself ('hired' and 'lobbied' edges),
       (b) gave to the campaign committees of sitting legislators ('gave' edges into committees that legislators
           control; legislators are the candidates with roll-call votes), or
       (c) received behested payments a state official asked donors to make ('requested' edges into it).

    python -m influence.patterns_earmarks graph.db OUT earmarks.duckdb [bills.duckdb]

OUT must hold ids.txt.gz from influence.export_full. Writes OUT/patterns.em.json in the format of the other
finders ({"key", "title", "desc", "top": [[row, amount, text]], "p": {row: {"n", "a", "rows": [[text, filing_id,
other_row, amount]]}}}). Rows sit under the recipient, the lobbying firms it paid, the legislators it gave to and
the officials who asked donors to pay it; amounts are the earmarked dollars.

The Budget Act does not say which lawmaker asked for an earmark, so a gift to a legislator is only a lead, and
organizations that seek state money hire lobbyists and give as a matter of course. Public bodies (cities,
counties, districts, universities ...) lobby for budget money as part of their work: their rows are kept, but
they are left out of the top list. earmarks.duckdb and bills.duckdb are only read for labels; every fact comes
from the graph.
"""
import json
import os
import re
import sqlite3
import sys
import time
from collections import defaultdict
from datetime import date, timedelta

from .patterns import row_ids
from .patterns_awards import LEAVE_OUT, LEAVE_OUT_IDS, nice

WINDOW = timedelta(days=730)
MIN_EARMARK = 50_000
KEEP = 12
TOP = 40
PUBLIC = re.compile(r"\b(CITY|COUNTY|COUNTIES|DISTRICT|AUTHORITY|UNIVERSITY|COLLEGE|SCHOOL|SCHOOLS|STATE OF|AGENCY|"
                    r"COMMISSION|DEPARTMENT|BOARD|TRIBE|TRIBAL|RANCHERIA|BAND OF|JOINT POWERS|PORT OF|REGENTS|"
                    r"TRANSIT|TRANSPORTATION|CONSERVANCY|UNIFIED|USD|OFFICE OF EDUCATION|COUNCIL OF GOVERNMENTS|ASSOCIATION OF GOVERNMENTS|"
                    r"SANITATION|WATER AGENCY|HARBOR|AIRPORT|TOWN OF|VILLAGE OF|PUBLIC UTILITIES|FIRE PROTECTION)\b")
BUDGET_BILL = re.compile(r":\s*Budget Acts? of \d{4}", re.I)
SECTION = re.compile(r"\s*\((Budget Acts? of \d{4}.*)\)\s*$")     # "(Budget Act of 2022, Sec. 19.56(k)(9))"

T0 = time.time()


def log(*a):
    print(f"{time.time() - T0:6.0f}s", *a, flush=True)


def d(s):
    s = str(s or "")[:10]
    try:
        return date(int(s[:4]), int(s[5:7]), int(s[8:10]))
    except ValueError:
        return None


def mdy(x):
    return f"{x.month}/{x.day}/{x.year}"


def usd(x):
    return f"${round(x):,}"


def short(s, n=110):
    s = re.sub(r"\s+", " ", s or "").strip().rstrip(".")
    return s if len(s) <= n else s[:n - 1].rsplit(" ", 1)[0] + "…"


def bill_label(fid):
    """'budget:202320240AB102' -> 'AB 102 (2023-24)'."""
    m = re.match(r"budget:(\d{4})\d{4}\d([A-Z]+)(\d+)", fid or "")
    if not m:
        return ""
    y = int(m.group(1))
    return f"{m.group(2)} {int(m.group(3))} ({y}-{str(y + 1)[2:]})"


def span(dates):
    a, b = min(dates), max(dates)
    return mdy(a) if a == b else f"{mdy(a)} to {mdy(b)}"


def main(argv=None):
    a = argv or sys.argv[1:]
    graph, out = a[:2]
    g = sqlite3.connect(f"file:{graph}?mode=ro", uri=True)
    R = row_ids(out)
    log(f"{len(R):,} rows in the export")

    # ---- earmarks: recipient -> [(amount, date, purpose, act, filing id)]
    marks = defaultdict(list)
    for dst, amt, dt, note, fid in g.execute(
            "SELECT dst, amount, date, note, filing_id FROM edges WHERE type = 'earmarked' AND amount > 0"):
        when = d(dt)
        if not when:
            continue
        m = SECTION.search(note or "")
        act = m.group(1).split(",")[0] if m else "the Budget Act"
        purpose = SECTION.sub("", note or "")
        marks[dst].append((amt, when, purpose, act, fid))
    log(f"{sum(len(v) for v in marks.values()):,} earmarks to {len(marks):,} recipients")

    info = {}

    def load_info(ids):
        ids = [i for i in set(ids) if i not in info]
        for k in range(0, len(ids), 900):
            chunk = ids[k:k + 900]
            for eid, kind, name, ext in g.execute(
                    f"SELECT id, kind, name, ext_id FROM entities WHERE id IN ({','.join('?' * len(chunk))})", chunk):
                info[eid] = (kind, name or "", ext or "")

    load_info(marks)
    recipients = [e for e in marks if info.get(e, ("",))[0] != "agency"
                  and not LEAVE_OUT.search(info[e][1].upper()) and info[e][2] not in LEAVE_OUT_IDS]
    q = ",".join(map(str, recipients)) or "0"

    # ---- legislators: candidates with roll-call votes, and the committees they control
    legis = {c for (c,) in g.execute("""SELECT DISTINCT l.src FROM links l JOIN entities e ON e.id = l.src
                                        WHERE l.type IN ('voted_yes', 'voted_no') AND e.kind = 'candidate'""")}
    owner = {}
    for c, cm in g.execute("SELECT src, dst FROM links WHERE type = 'controls'"):
        if c in legis:
            owner[cm] = c
    log(f"{len(legis):,} legislators controlling {len(owner):,} committees")

    def near(rcp, when):
        """The earliest earmark of rcp dated on or after `when` and within WINDOW of it."""
        hits = [x for x in marks[rcp] if x[1] >= when and x[1] - when <= WINDOW]
        return min(hits, key=lambda x: x[1]) if hits else None

    ev = defaultdict(lambda: {"fees": [], "bills": [], "gifts": [], "behest": []})
    # (a) lobbying firms paid, and their reports' words; budget bills the organization (or its firm for it) lobbied
    for src, dst, amt, dt, note, fid in g.execute(
            f"""SELECT src, dst, amount, date, note, filing_id FROM edges
                WHERE type = 'hired' AND src IN ({q}) AND date IS NOT NULL"""):
        when = d(dt)
        mk = near(src, when) if when else None
        if mk:
            ev[src]["fees"].append((amt or 0.0, when, dst, note or "", fid, mk))
    budget = {eid: nm for eid, nm in g.execute("SELECT id, name FROM entities WHERE kind = 'bill'")
              if BUDGET_BILL.search(nm or "")}
    for src, dst, dt, note, fid in g.execute(
            f"""SELECT src, dst, date, note, filing_id FROM edges
                WHERE type = 'lobbied' AND src IN ({q}) AND date IS NOT NULL"""):
        when = d(dt)
        mk = near(src, when) if dst in budget and when else None
        if mk:
            ev[src]["bills"].append((dst, when, note or "", fid, mk))
    # (b) gifts to legislators' committees
    for src, dst, amt, dt, fid in g.execute(
            f"""SELECT src, dst, amount, date, filing_id FROM edges
                WHERE type = 'gave' AND src IN ({q}) AND amount > 0 AND date IS NOT NULL"""):
        if dst not in owner:
            continue
        when = d(dt)
        mk = near(src, when) if when else None
        if mk:
            ev[src]["gifts"].append((amt, when, owner[dst], dst, fid, mk))
    # (c) behested payments an official asked for
    for src, dst, amt, dt, fid in g.execute(
            f"""SELECT src, dst, amount, date, filing_id FROM edges
                WHERE type = 'requested' AND dst IN ({q}) AND amount > 0 AND date IS NOT NULL"""):
        when = d(dt)
        mk = near(dst, when) if when else None
        if mk:
            ev[dst]["behest"].append((amt, when, src, fid, mk))
    load_info({x[2] for v in ev.values() for x in v["fees"]} | {x[2] for v in ev.values() for x in v["gifts"]}
              | {x[2] for v in ev.values() for x in v["behest"]} | {x[3] for v in ev.values() for x in v["gifts"]})
    for k in budget:
        info.setdefault(k, ("bill", budget[k], ""))

    def nm(e):
        return nice(info.get(e, ("", "", ""))[1]) or "?"

    def left_out(e):
        _, n, ext = info.get(e, ("", "", ""))
        return bool(LEAVE_OUT.search(n.upper())) or ext in LEAVE_OUT_IDS

    P = defaultdict(lambda: [0, 0.0, []])

    def put(row, amt, when, text, fid, other):
        if row is None:
            return
        s = P[row]
        s[0] += 1
        s[1] += amt
        s[2].append((amt, when, [text, fid, other, round(amt)]))

    top = []
    n_cases = 0
    for rcp in recipients:
        v = ev.get(rcp)
        if not v:
            continue
        v["fees"] = [x for x in v["fees"] if not left_out(x[2])]
        v["gifts"] = [x for x in v["gifts"] if not left_out(x[2])]
        v["behest"] = [x for x in v["behest"] if not left_out(x[2])]
        if not (v["fees"] or v["bills"] or v["gifts"] or v["behest"]):
            continue
        used = {x[-1] for k in v for x in v[k]}      # earmarks that some lead falls before
        total = sum(x[0] for x in used)
        if total < MIN_EARMARK:
            continue
        n_cases += 1
        name = nm(rcp)
        big = max(used, key=lambda x: (x[0], x[1]))
        if len(used) == 1:
            got = (f"got a {usd(big[0])} budget earmark ({short(big[2])}; {big[3]}, {bill_label(big[4])}, "
                   f"chaptered {mdy(big[1])})")
        else:
            acts = sorted({x[3] for x in used})
            got = (f"got {len(used)} budget earmarks totaling {usd(total)} ({', '.join(acts)}), the largest "
                   f"{usd(big[0])} ({short(big[2], 80)}; {bill_label(big[4])}, chaptered {mdy(big[1])})")
        parts = []
        if v["fees"]:
            by = defaultdict(float)
            for x in v["fees"]:
                by[x[2]] += x[0]
            firms = sorted(by, key=lambda f: -by[f])
            fees = sum(by.values())
            who = ", ".join(nm(f) for f in firms[:2]) + (f" and {len(firms) - 2} more" if len(firms) > 2 else "")
            said = any(re.search(r"\bBUDGET\b", x[3], re.I) for x in v["fees"])
            parts.append((f"paid lobbying firms {usd(fees)} ({who})" if fees > 0 else f"retained {who} to lobby")
                         + ("; their reports mention the budget" if said else ""))
        if v["bills"]:
            bills = sorted({info[x[0]][1].split(":")[0] for x in v["bills"]})
            parts.append(f"lobbied {', '.join(bills[:4])}{' and more' if len(bills) > 4 else ''}"
                         f" ({'Budget Act bills' if len(bills) > 1 else 'a Budget Act bill'})")
        if v["gifts"]:
            by = defaultdict(float)
            for x in v["gifts"]:
                by[x[2]] += x[0]
            ls = sorted(by, key=lambda c: -by[c])
            parts.append(f"gave {usd(sum(by.values()))} to {len(ls)} legislator{'s' if len(ls) > 1 else ''}' "
                         f"campaigns (" + ", ".join(f"{nm(c)} {usd(by[c])}" for c in ls[:3])
                         + (f" and {len(ls) - 3} more" if len(ls) > 3 else "") + ")")
        if v["behest"]:
            by = defaultdict(float)
            for x in v["behest"]:
                by[x[2]] += x[0]
            os_ = sorted(by, key=lambda c: -by[c])
            parts.append("was paid " + "; ".join(f"{usd(by[o])} in behested payments {nm(o)} asked donors to make"
                                                 for o in os_[:2]))
        kind = "public body" if PUBLIC.search(info[rcp][1].upper()) else ""
        text = f"{name} {got}. Within two years before, it " + "; ".join(parts) + "."
        mine = text[len(name) + 1:]
        mine = mine[0].upper() + mine[1:]
        weight = defaultdict(float)     # the other side most of the money went to or came from
        for k in ("gifts", "fees", "behest"):
            for y in v[k]:
                weight[y[2]] += y[0] or 0.0
        other = max(weight, key=lambda o: (weight[o], -o)) if weight else None
        put(R.get(rcp), total, big[1], mine, big[4], R.get(other))
        if not kind and R.get(rcp) is not None:
            top.append([R[rcp], round(total), text])
        tail = f"; it {got} within two years after"
        for f in {x[2] for x in v["fees"]}:
            xs = [x for x in v["fees"] if x[2] == f]
            fee = sum(x[0] for x in xs)
            put(R.get(f), total, big[1],
                f"{name} {'paid this firm ' + usd(fee) if fee > 0 else 'retained this firm'} to lobby "
                f"({span([x[1] for x in xs])}){tail}.", xs[-1][4] or big[4], R.get(rcp))
        for c in {x[2] for x in v["gifts"]}:
            xs = [x for x in v["gifts"] if x[2] == c]
            put(R.get(c), total, big[1],
                f"{name} gave {usd(sum(x[0] for x in xs))} to this legislator's committees "
                f"({span([x[1] for x in xs])}){tail}. The Budget Act does not say which lawmaker asked for it.",
                max(xs, key=lambda x: x[0])[4], R.get(rcp))
        for o in {x[2] for x in v["behest"]}:
            xs = [x for x in v["behest"] if x[2] == o]
            put(R.get(o), total, big[1],
                f"Asked donors to pay {name} {usd(sum(x[0] for x in xs))} in behested payments "
                f"({span([x[1] for x in xs])}); it {got} within two years after.",
                max(xs, key=lambda x: x[0])[3], R.get(rcp))
    top.sort(key=lambda r: -r[1])
    doc = {"key": "em", "title": "Budget earmarks after lobbying or gifts",
           "desc": ("Organizations named for money in the Budget Acts' \"legislative priorities\" sections (2021 on) "
                    "that, within two years before the bill setting the earmark was signed, paid lobbyists or "
                    "lobbied a Budget Act bill, gave to sitting legislators' campaigns, or got behested payments an "
                    "official asked donors to make. The Budget Act does not say which lawmaker asked for an "
                    "earmark, and groups that seek state money hire lobbyists and give as a matter of course; "
                    "public bodies (cities, counties, districts, universities) are left out of this list but kept "
                    "on their own pages."),
           "top": top[:TOP],
           "p": {str(r): {"n": n, "a": round(amt), "rows": [x[2] for x in sorted(rows, key=lambda y: (-y[0], y[1]))[:KEEP]]}
                 for r, (n, amt, rows) in P.items()}}
    os.makedirs(out, exist_ok=True)
    path = os.path.join(out, "patterns.em.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, separators=(",", ":"))
    log(f"wrote {path}: {n_cases:,} recipients with a lead ({len(top):,} not public bodies), {len(P):,} names, "
        f"{os.path.getsize(path) / 1e3:,.0f} KB")
    for r in top[:8]:
        log(f"  {usd(r[1])}  {r[2][:300]}")


if __name__ == "__main__":
    main()
