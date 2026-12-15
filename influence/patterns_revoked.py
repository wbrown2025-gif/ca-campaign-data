"""Political money moved while an organization's federal tax exemption was revoked.

  rv   an organization with a 'revoked' link (load_revoked: the IRS automatically revoked its exemption for not
       filing a return three years running) that gave, paid, spent independently, made behested payments or
       received contributions after the revocation date and before it was exempt again
       (load_revoked.leads does the counting).

    python -m influence.patterns_revoked graph.db OUT revoked.duckdb

OUT must hold ids.txt.gz from influence.export_full. Writes OUT/patterns.rv.json in the format of the other
finders. Rows sit under the organization and under each committee, candidate or group on the other side of the
money; amounts are the money moved while revoked.

The ordinary explanation is usually paperwork: small groups miss the filing for years, keep operating, and are
reinstated later, sometimes back to the revocation date (a reinstatement the IRS list does not show yet is not
seen here). A match by name and city, rather than by EIN, can be a different group with the same name.
"""
import json
import os
import re
import sqlite3
import sys
import time
from collections import defaultdict

import duckdb

from .load_revoked import PHRASE, leads
from .patterns import row_ids
from .patterns_awards import nice

TOP = 40
KEEP = 12
T0 = time.time()


def log(*a):
    print(f"{time.time() - T0:6.0f}s", *a, flush=True)


def usd(x):
    return f"${round(x):,}"


def end_of(note):
    """When the organization was exempt again, read from the edge note load_revoked writes: a date, "" (exempt
    again at a date not given), or None (no sign of it)."""
    m = re.search(r"; reinstated (\d{4}-\d{2}-\d{2})", note)
    if m:
        return m.group(1)
    m = re.search(r"\(ruling of (\d{4})-(\d{2})\)", note)
    if m:
        return f"{m.group(1)}-{m.group(2)}-01"
    if "no reinstatement date given" in note or "exempt again before a later revocation" in note:
        return ""
    return None


def main(argv=None):
    graph, out, revoked = (argv or sys.argv[1:])[:3]
    R = row_ids(out)
    g = sqlite3.connect(f"file:{graph}?mode=ro", uri=True)
    edges = g.execute("SELECT dst, date, note, filing_id FROM edges WHERE type = 'revoked'").fetchall()
    g.close()
    eins = sorted({f.rsplit(":", 1)[1] for *_, f in edges if f})
    con = duckdb.connect(revoked, read_only=True)
    names = {}
    if eins:
        import pandas as pd
        con.register("want_df", pd.DataFrame({"ein": eins}))
        names = dict(con.execute("SELECT ein, any_value(name) FROM revoked WHERE ein IN (SELECT ein FROM want_df) "
                                 "GROUP BY ein").fetchall())
    con.close()
    links = []
    for node, dt, note, fid in edges:
        note = note or ""
        ein = (fid or "").rsplit(":", 1)[-1]
        posted = (re.search(r"; posted (\d{4}-\d{2}-\d{2})", note) or [None, None])[1]
        back = (re.search(r"; reinstated (\d{4}-\d{2}-\d{2})", note) or [None, None])[1]
        how = (re.search(r"; matched by (EIN|name and city)", note) or [None, "EIN or name"])[1]
        links.append((node, ein, dt, posted, back, how, end_of(note), names.get(ein, "")))
    log(f"{len(links):,} revoked links on {len({x[0] for x in links}):,} nodes")
    rows = leads(graph, links, top=10, log=log)

    g = sqlite3.connect(f"file:{graph}?mode=ro", uri=True)
    others = sorted({x[4] for r in rows for x in r[4]})
    oname = {}
    for i in range(0, len(others), 900):
        chunk = others[i:i + 900]
        oname.update(g.execute(f"SELECT id, name FROM entities WHERE id IN ({','.join('?' * len(chunk))})",
                               chunk).fetchall())
    g.close()

    P = defaultdict(lambda: [0, 0.0, []])

    def put(row, amt, when, text, fid, other):
        if row is None:
            return
        s = P[row]
        s[0] += 1
        s[1] += amt
        s[2].append((amt, when, [text, fid, other, round(amt)]))

    top = []
    for amount, n, text, node, items in rows:
        rv = min((x[6] for x in items), key=lambda x: x[0])
        ein = rv[3]
        nm = text.split(" (", 1)[0]
        mine = text[len(nm):].lstrip()
        by_other = defaultdict(list)
        for x in items:
            by_other[x[4]].append(x)
        big_other = max(by_other, key=lambda o: sum(y[0] for y in by_other[o]))
        put(R.get(node), amount, rv[0], f"{nm} {mine}", f"irs:revoked:{ein}", R.get(big_other))
        if R.get(node) is not None:
            top.append([R[node], round(amount), text])
        state = f"exempt again {rv[1]}" if rv[1] else "no reinstatement on the IRS list"
        for o, xs in by_other.items():
            t, inbound = xs[0][2], xs[0][3]
            verb, one, many, prep = PHRASE[(t, inbound)]
            tot = sum(y[0] for y in xs)
            dates = sorted(y[1] for y in xs)
            when = dates[0] if dates[0] == dates[-1] else f"{dates[0]} to {dates[-1]}"
            # from the other side: "Got $5,000 from X while ...", "Paid X $2,000 while ..."
            if inbound:
                lead = f"{'Gave' if t == 'gave' else 'Paid'} {usd(tot)} to {nice(nm)} ({when})"
            else:
                lead = (f"Got {usd(tot)} in {len(xs)} {many if len(xs) > 1 else one} from {nice(nm)} ({when})"
                        if t in ("gave", "paid", "behested") else
                        f"{nice(nm)} {verb} {usd(tot)} {prep} this candidate or measure ({when})")
            put(R.get(o), tot, dates[0],
                f"{lead} while the IRS listed {nice(nm)}'s tax exemption as revoked (since {rv[0]}; {state}; EIN "
                f"{ein}, matched by {rv[4]}).", max(xs, key=lambda y: y[0])[5] or f"irs:revoked:{ein}", R.get(node))
    doc = {"key": "rv", "title": "Political money while tax-exempt status was revoked",
           "desc": ("Groups that gave, spent or received political money after the IRS automatically revoked their "
                    "federal tax exemption (no annual return for three years in a row) and before any "
                    "reinstatement. Most cases are paperwork: small groups miss the filing, keep operating and are "
                    "reinstated later, sometimes back to the revocation date, and a recent reinstatement may not be "
                    "on the IRS list yet. A match by name and city, rather than by EIN, can be a different group "
                    "with the same name: check the EIN on the IRS search page."),
           "top": top[:TOP],
           "p": {str(r): {"n": n, "a": round(a), "rows": [x[2] for x in sorted(rows_, key=lambda y: (-y[0], str(y[1])))[:KEEP]]}
                 for r, (n, a, rows_) in P.items()}}
    os.makedirs(out, exist_ok=True)
    path = os.path.join(out, "patterns.rv.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, separators=(",", ":"))
    log(f"wrote {path}: {len(rows):,} organizations, {len(P):,} names, {os.path.getsize(path) / 1e3:,.0f} KB")


if __name__ == "__main__":
    main()
