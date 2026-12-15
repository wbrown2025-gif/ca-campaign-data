"""FPPC fines: names fined in more than one case, and fined people who keep serving as committee officers.

  fn   (a) a committee, candidate, person or business that is a respondent in two or more FPPC enforcement cases
           that ended in a fine ('fined' edges from load_fppc, counted by case number), or
       (b) a person fined in any case who is also a committee officer on Form 410 ('officer' links: treasurer,
           assistant treasurer, principal officer ...) of three or more committees.

    python -m influence.patterns_fines graph.db OUT [fppc.duckdb]

OUT must hold ids.txt.gz from influence.export_full. Writes OUT/patterns.fn.json in the format of the other
finders. Rows sit under the respondent and, for (b), under the committees the person was listed for after the first fine
(the latest 25); committees named by patterns_awards.LEAVE_OUT are not counted, listed or given rows; amounts
are the penalties (a case's penalty is booked on its first-named respondent only, so a co-respondent's amount
can be 0).

Most fines are settlements for late or missing reports, and a professional treasurer who runs hundreds of
committees will be named in more cases than someone who runs one. Respondents are matched to the graph by
committee id or exact name (load_fppc); a common name can still be the wrong person.
"""
import json
import os
import re
import sqlite3
import sys
import time
from collections import defaultdict

from .patterns import row_ids
from .patterns_awards import LEAVE_OUT, LEAVE_OUT_IDS, nice

TOP = 40
KEEP = 12
MIN_COMMITTEES = 3
MAX_COMMITTEE_ROWS = 25
CASE = re.compile(r"FPPC Nos?\.?\s*([0-9]{2,4}[-/][0-9]+)")
T0 = time.time()


def log(*a):
    print(f"{time.time() - T0:6.0f}s", *a, flush=True)


def usd(x):
    return f"${round(x):,}"


def main(argv=None):
    graph, out = (argv or sys.argv[1:])[:2]
    R = row_ids(out)
    g = sqlite3.connect(f"file:{graph}?mode=ro", uri=True)
    fined = defaultdict(list)      # node -> [(case, amount, date, note, url)]
    for dst, amt, dt, note, url in g.execute(
            "SELECT dst, amount, date, note, filing_id FROM edges WHERE type = 'fined'"):
        m = CASE.search(note or "")
        fined[dst].append((m.group(1) if m else (url or ""), amt or 0.0, dt or "", note or "", url))
    log(f"{sum(len(v) for v in fined.values()):,} fines on {len(fined):,} names")
    info = {}
    ids = list(fined)
    for i in range(0, len(ids), 900):
        chunk = ids[i:i + 900]
        for eid, kind, name, ext in g.execute(
                f"SELECT id, kind, name, ext_id FROM entities WHERE id IN ({','.join('?' * len(chunk))})", chunk):
            info[eid] = (kind, name or "", ext or "")
    people = [e for e in fined if info.get(e, ("",))[0] == "person"]
    officer = defaultdict(dict)    # person -> {committee: (role, first date, last date)}
    for i in range(0, len(people), 900):
        chunk = people[i:i + 900]
        q = ",".join("?" * len(chunk))
        for p, c, cat, d0, d1 in g.execute(
                f"""SELECT x.src, x.dst, max(x.category), min(x.date), max(x.date) FROM edges x
                    JOIN entities e ON e.id = x.dst
                    WHERE x.type = 'officer' AND x.src IN ({q}) AND e.kind = 'committee' GROUP BY 1, 2""", chunk):
            officer[p][c] = (cat or "officer", d0 or "", d1 or "")
    cms = sorted({c for v in officer.values() for c in v})
    cname = {}
    skip = set()                   # committees left out of every lead (chambers, Bollinger's firm)
    for i in range(0, len(cms), 900):
        chunk = cms[i:i + 900]
        for cid, cn, cx in g.execute(
                f"SELECT id, name, ext_id FROM entities WHERE id IN ({','.join('?' * len(chunk))})", chunk):
            cname[cid] = cn or ""
            if LEAVE_OUT.search((cn or "").upper()) or (cx or "") in LEAVE_OUT_IDS:
                skip.add(cid)
    g.close()
    for p in officer:
        for c in skip & officer[p].keys():
            del officer[p][c]
    log(f"{len(skip):,} officer committees left out by name")

    P = defaultdict(lambda: [0, 0.0, []])

    def put(row, amt, when, text, fid, other):
        if row is None:
            return
        s = P[row]
        s[0] += 1
        s[1] += amt
        s[2].append((amt, when, [text, fid, other, round(amt)]))

    top = []
    n_a = n_b = 0
    for e, fs in fined.items():
        kind, name, ext = info.get(e, ("", "", ""))
        if LEAVE_OUT.search(name.upper()) or ext in LEAVE_OUT_IDS:
            continue
        cases = {}
        for c, amt, dt, note, url in fs:
            k = cases.setdefault(c, [0.0, dt, url])
            k[0] += amt
            k[1] = min(k[1], dt) if k[1] and dt else (k[1] or dt)
        offs = officer.get(e, {})
        many = len(cases) >= 2
        serves = kind == "person" and len(offs) >= MIN_COMMITTEES
        if not (many or serves):
            continue
        n_a += many
        n_b += serves
        total = sum(v[0] for v in cases.values())
        order = sorted(cases.items(), key=lambda kv: kv[1][1] or "")
        listed = ", ".join(f"No. {c} ({(v[1] or '')[:4] or 'year unknown'}{', ' + usd(v[0]) if v[0] else ''})"
                           for c, v in order[:4]) + (f" and {len(order) - 4} more" if len(order) > 4 else "")
        text = (f"fined in {len(cases)} FPPC case{'s' if len(cases) > 1 else ''} ({listed})"
                + (f", {usd(total)} in all" if len(cases) > 1 and total else ""))
        if serves:
            first_fine = min((v[1] for v in cases.values() if v[1]), default="")
            later = {c: v for c, v in offs.items() if not first_fine or v[2] >= first_fine}
            roles = sorted({v[0].lower() for v in offs.values()})
            best = sorted(offs, key=lambda c: offs[c][2], reverse=True)
            text += (f"; listed on Form 410 as {' or '.join(roles[:2])} of {len(offs)} committees"
                     + (f", {len(later)} of them on filings since the first fine" if first_fine else "")
                     + f" (latest: {', '.join(nice(cname.get(c, '')) for c in best[:3])})")
            # on the pages of the committees the person was listed for after a fine (latest first, at most
            # MAX_COMMITTEE_ROWS), so a long-serving treasurer's old committees do not fill the leads board
            for c in [c for c in best if c in later][:MAX_COMMITTEE_ROWS]:
                put(R.get(c), 0.0, offs[c][2], f"Its {offs[c][0].lower()} {nice(name)} was {text}.",
                    order[-1][1][2], R.get(e))
        big = max(cases.values(), key=lambda v: v[0])
        put(R.get(e), total, order[-1][1][1], text[0].upper() + text[1:] + ".", big[2], None)
        if R.get(e) is not None:
            top.append([R[e], round(total), f"{nice(name)}: {text}", len(cases)])
    top.sort(key=lambda r: (-r[3], -r[1]))
    doc = {"key": "fn", "title": "Fined by the FPPC more than once, or fined and still a treasurer",
           "desc": ("Committees, candidates, people and businesses named in two or more FPPC enforcement cases "
                    "that ended in a fine, and people fined in any case who are committee officers (treasurer, "
                    "principal officer) of three or more committees on Form 410. Most fines settle late or missing "
                    "reports; professional treasurers who run many committees are named more often; a case's "
                    "penalty is booked on its first-named respondent. Names are matched by committee id or exact "
                    "name, so a common name can be the wrong person: open the FPPC document."),
           "top": [r[:3] for r in top[:TOP]],
           "p": {str(r): {"n": n, "a": round(a), "rows": [x[2] for x in sorted(rows, key=lambda y: (-y[0], str(y[1])))[:KEEP]]}
                 for r, (n, a, rows) in P.items()}}
    os.makedirs(out, exist_ok=True)
    path = os.path.join(out, "patterns.fn.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, separators=(",", ":"))
    log(f"wrote {path}: {n_a:,} names fined in 2+ cases, {n_b:,} fined people serving 3+ committees, "
        f"{len(P):,} names, {os.path.getsize(path) / 1e3:,.0f} KB")
    for r in top[:8]:
        log(f"  {r[3]} cases {usd(r[1])}  {r[2][:240]}")


if __name__ == "__main__":
    main()
