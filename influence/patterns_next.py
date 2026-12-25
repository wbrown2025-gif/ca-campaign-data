"""Leads from the sources influence.load_next reads.

  tc  companies approved for a state tax credit of $1 million or more that gave or hired lobbyists in the two years before
  up  groups a big utility paid $100,000 or more in dues or donations that took its side on state bills
  fa  firms registered as foreign agents that also lobby for California clients
  ho  owners of health facilities with a donor of the same rare name, or who gave as a company
  pf  firms CalPERS paid investment fees whose firm or people gave to the Treasurer or Controller

    python -m influence.patterns_next graph.db OUT

OUT must hold ids.txt.gz from influence.export_full. Writes OUT/patterns.{tc,up,fa,ho,pf}.json. Leads to read, not
findings. Chambers of commerce and one lobbying firm are left out by project rule.
"""
import re
import sqlite3
import sys
from collections import Counter, defaultdict

from .patterns import row_ids
from .patterns_awards import nice
from .patterns_nonprofits import LEAVE_OUT, Book, chunks, log, usd

BOARD = ("Fiona Ma", "Malia Cohen", "Betty T. Yee", "Betty Yee")      # Treasurer and Controllers since 2015
BROAD = 4        # a bill counts more when few groups took a side
plural = lambda n, w: f"{n:,} {w}" + ("" if n == 1 else "s")


def main(argv=None):
    graph, out = (argv or sys.argv[1:])[:2]
    R = row_ids(out)
    g = sqlite3.connect(f"file:{graph}?mode=ro", uri=True)
    ent = {}

    def info(e):
        if e not in ent:
            ent[e] = g.execute("SELECT kind, name, city FROM entities WHERE id = ?", (e,)).fetchone() or (None, "?", None)
        return ent[e]
    nm = lambda e: nice(info(e)[1])

    def money(e, types, since="2015-01-01", until="2100"):
        return g.execute(f"SELECT COALESCE(SUM(amount), 0) FROM edges WHERE src = ? AND type IN ({types}) AND amount > 0 "
                         "AND source NOT IN ('fara', 'calpers') AND date >= ? AND date <= ?", (e, since, until)).fetchone()[0]

    # ---------------------------------------------------------------- tc
    b, best = Book(), {}
    back = defaultdict(float)
    for org, amt in g.execute("SELECT dst, SUM(amount) FROM edges WHERE type = 'taken_back' GROUP BY 1"):
        back[org] = amt or 0
    for org, amt, dt, cat, note, fid, src in g.execute("SELECT dst, amount, date, category, note, filing_id, src FROM edges WHERE type = 'credited' "
                                                       "AND amount >= 1e6 AND date IS NOT NULL").fetchall():
        since = f"{int(dt[:4]) - 2}{dt[4:10]}"
        gave, lob = money(org, "'gave'", since, dt[:10]), money(org, "'hired'", since, dt[:10])
        bits = [f"{usd(v)} {w}" for v, w in ((gave, "to state and local campaigns"), (lob, "to lobbying firms")) if v >= 5000]
        if not bits:
            continue
        kind = {"Film and TV tax credit": "film and TV tax credit", "State housing credit": "state housing tax credit"}.get(cat, "California Competes tax credit")
        t = (f"{nm(org)} was approved for a {kind} of up to {usd(amt)} on {dt[:10]}. In the two years before, it paid {' and '.join(bits)}."
             + (f" The state later took back {usd(back[org])} of its California Competes credits." if back[org] and "Competes" in kind else ""))
        b.put(R.get(org), amt, dt, t, fid, R.get(src))
        if R.get(org) is not None and amt > best.get(org, (0,))[0]:
            best[org] = (amt, t)
    b.top = [[R[o], round(a), t] for o, (a, t) in best.items()]      # one line a company: its largest credit
    b.write(out, "tc", "Tax credits and political money",
            "Companies approved for a state tax credit of $1 million or more that gave to campaigns or hired lobbying firms in the two years before. "
            "Film credits go by a jobs score and California Competes by a published formula and a public vote, and most large companies have "
            "lobbyists for many reasons. A credit is the most a company may use, not cash.")

    # ---------------------------------------------------------------- up
    b = Book()
    given = defaultdict(lambda: [0.0, Counter(), "9999", "", None])
    for u, p, amt, dt, cat, fid in g.execute("SELECT src, dst, amount, date, category, filing_id FROM edges WHERE type = 'utility_paid' AND amount > 0 "
                                             "AND category NOT LIKE '%legal%' AND category NOT LIKE '%intervenor%'"):
        s = given[(u, p)]
        s[0] += amt
        s[1][cat.split(": ")[-1]] += amt
        s[2], s[3], s[4] = min(s[2], dt or "9999"), max(s[3], dt or ""), s[4] or fid
    side = defaultdict(dict)
    want = {u for u, _ in given} | {p for (_, p), s in given.items() if s[0] >= 1e5}
    for ch in chunks(sorted(want)):
        for a, bill, ty in g.execute(f"SELECT src, dst, type FROM edges WHERE type IN ('supported', 'opposed') AND src IN ({','.join('?' * len(ch))})", ch):
            side[a][bill] = ty
    for (u, p), (amt, cats, y0, y1, fid) in given.items():
        if amt < 1e5 or not side[u] or not side[p]:
            continue
        both = side[u].keys() & side[p].keys()
        same = [x for x in both if side[u][x] == side[p][x]]
        if len(same) < 3 or len(same) < 0.7 * len(both):
            continue
        crowd = {x: g.execute("SELECT COUNT(*) FROM edges WHERE dst = ? AND type = ?", (x, side[u][x])).fetchone()[0] for x in same}
        ex = min(same, key=crowd.get)
        what = " and ".join(k for k, _ in cats.most_common(2))
        years = y0[:4] if y0[:4] == y1[:4] else f"{y0[:4]} to {y1[:4]}"
        t = (f"{nm(u)} paid {nm(p)} {usd(amt)} in {years} ({what}). Both took a side on {plural(len(both), 'state bill')} and agreed on {len(same)}, "
             f"such as {'supporting' if side[u][ex] == 'supported' else 'opposing'} {info(ex)[1][:110].rstrip('.')}.")
        b.put(R.get(p), amt, y1, t, fid, R.get(u))
        b.put(R.get(u), amt, y1, t, fid, R.get(p))
        if R.get(p) is not None:
            b.top.append([R[p], round(amt), t])
    b.write(out, "up", "Utility money and the same side",
            "Groups that a big gas, electric or phone utility paid $100,000 or more in dues or donations, 2019 to 2025 (reports to the Public "
            "Utilities Commission), and that took the same side as the utility on at least three state bills. Trade groups exist to speak for "
            "their members, so agreement is normal there; it is more telling for a charity or community group. The money may have "
            "nothing to do with the bills.")

    # ---------------------------------------------------------------- fa
    b = Book()
    foreign = defaultdict(list)
    for who, firm, note, fid in g.execute("SELECT src, dst, note, filing_id FROM edges WHERE type = 'hired' AND source = 'fara'"):
        foreign[firm].append((who, note, fid))
    for firm, fs in foreign.items():
        home = g.execute("SELECT src, SUM(amount) FROM edges WHERE dst = ? AND type = 'hired' AND source NOT IN ('fara', 'calpers') "
                         "GROUP BY 1 ORDER BY 2 DESC", (firm,)).fetchall()
        home = [(c, a or 0) for c, a in home if c not in {w for w, _, _ in fs} and not LEAVE_OUT.search(info(c)[1])]
        total = sum(a for _, a in home)
        if total < 50_000:
            continue
        lands = sorted({m[1] for _, note, _ in fs if (m := re.match(r"For ([^;]+)", note or ""))})
        abroad = ", ".join(nm(w) for w in list(dict.fromkeys(w for w, _, _ in fs))[:3])
        t = (f"{nm(firm)} is a registered foreign agent for {plural(len({w for w, _, _ in fs}), 'client')} ({abroad[:150]}"
             + (f"; {', '.join(lands[:4])}" if lands else "") + f") and was paid {usd(total)} to lobby for {plural(len(home), 'client')} "
             f"in this map, led by {', '.join(nm(c) for c, _ in home[:3])}.")
        b.put(R.get(firm), total, None, t, fs[0][2], R.get(home[0][0]))
        if R.get(firm) is not None:
            b.top.append([R[firm], round(total), t])
    b.write(out, "fa", "Lobbying firms with foreign clients",
            "Firms with an active registration under the federal Foreign Agents Registration Act that were also paid $50,000 or more to lobby in "
            "Sacramento or Washington for clients in this map. This is legal and common at large firms, and registering is what the law asks. "
            "Firms are matched by name only.")

    # ---------------------------------------------------------------- ho
    b = Book()
    owns, trade = defaultdict(set), {}
    for o, f, note in g.execute("SELECT src, dst, note FROM edges WHERE type = 'owns' AND source = 'cms:owners'"):
        owns[o].add(f)
        trade[f] = (note or "").split(" ")[0]
    twin = defaultdict(set)
    for x, y in g.execute("SELECT src, dst FROM edges WHERE type = 'same_person'"):
        for p, d in ((x, y), (y, x)):
            if p in owns:
                twin[p].add(d)
    for o, fs in owns.items():
        donors = twin[o] if info(o)[0] == "person" else {o}
        state = sum(money(d, "'gave'") for d in donors)
        fed = sum(money(d, "'fed_gave'") for d in donors)
        if state + fed < 10_000:
            continue
        kinds = Counter(trade[f] for f in fs)
        what = {"Nursing": "nursing home", "Hospital": "hospital", "Hospice": "hospice", "Home": "home health agency"}
        held = " and ".join((plural(n, what[k]) if what.get(k, "x")[-1] != "y" else f"{n} home health agenc{'y' if n == 1 else 'ies'}")
                            for k, n in kinds.most_common(2) if k in what) or plural(len(fs), "facility")
        gave = " and ".join(f"{usd(v)} to {w}" for v, w in ((state, "state and local campaigns"), (fed, "federal campaigns")) if v)
        t = (f"{nm(o)} is on file with Medicare as an owner of {held}. A donor of the same rare name{' in ' + info(min(donors))[2].title() if info(min(donors))[2] else ''} gave {gave}. "
             "The match is by name only." if info(o)[0] == "person" else f"{nm(o)} is on file with Medicare as an owner of {held}, and gave {gave}.")
        for d in donors | {o}:
            b.put(R.get(d), state + fed, None, t, None, R.get(min(fs)))
        top = R.get(min(donors))
        if top is not None:
            b.top.append([top, round(state + fed), t])
    b.write(out, "ho", "Care facility owners who gave",
            "Owners of 5% or more of a California hospital, nursing home, hospice or home health agency (Medicare's ownership files) who gave $10,000 or "
            "more to campaigns since 2015. Medicare lists no home city, so people are matched by name, and only when the name is rare: check "
            "before using one. Medi-Cal pays for much of this care, so owners have a stake in state budgets, and giving is legal.")

    # ---------------------------------------------------------------- pf
    b = Book()
    seats = {e for e, n in g.execute("SELECT id, name FROM entities WHERE kind = 'candidate'") if n in BOARD}
    cmtes = {}
    for s in seats:
        for (c,) in g.execute("SELECT dst FROM edges WHERE src = ? AND type = 'controls'", (s,)):
            cmtes[c] = s
    log(f"board members {[info(s)[1] for s in seats]}: {len(cmtes)} committees")
    fees = {}
    for m, amt, y0, y1 in g.execute("SELECT dst, SUM(amount), MIN(date), MAX(date) FROM edges WHERE type = 'fund_fees' GROUP BY 1"):
        fees[m] = (amt or 0, (y0 or "")[:4], (y1 or "")[:4])
    gifts = defaultdict(list)
    marks = ",".join("?" * len(cmtes))
    for d, c, a, dt, fid in g.execute(f"SELECT src, dst, amount, date, filing_id FROM edges WHERE type = 'gave' AND amount > 0 AND dst IN ({marks})", list(cmtes)):
        gifts[d].append((a, dt or "", fid, c))
    for m, (paid, y0, y1) in fees.items():
        kin = {m} | {x for r in g.execute("SELECT src, dst FROM edges WHERE type = 'family' AND (src = ? OR dst = ?)", (m, m)) for x in r}
        staff = {p for k in kin for (p,) in g.execute("SELECT dst FROM edges WHERE type = 'employs' AND src = ?", (k,))}
        rows = [(x, k) for k in kin | staff for x in gifts.get(k, ())]
        total = sum(x[0] for x, _ in rows)
        if total < 1000 or paid <= 0:
            continue
        to = Counter()
        for x, _ in rows:
            to[nm(cmtes[x[3]])] += x[0]
        people = {k for _, k in rows if k in staff}
        days = sorted(x[1] for x, _ in rows if x[1])
        span = f", {days[0][:4]}" + (f" to {days[-1][:4]}" if days[-1][:4] != days[0][:4] else "") if days else ""
        t = (f"CalPERS reported {usd(paid)} in fees and profit shares to {nm(m)} ({y0} to {y1} reports). "
             f"{'It and ' + plural(len(people), 'person') .replace('persons', 'people') + ' who listed it as employer' if people and len(people) < len({k for _, k in rows}) else plural(len(people), 'person').replace('persons', 'people') + ' who listed it as employer' if people else 'The firm or its family'} "
             f"gave {' and '.join(f'{usd(v)} to {k}' for k, v in to.most_common(2))}{span}.")
        big = max(rows)[0]
        b.put(R.get(m), total, days[-1] if days else None, t, big[2], R.get(big[3]))
        if R.get(m) is not None:
            b.top.append([R[m], round(total), t])
    b.write(out, "pf", "Pension fund managers and political money",
            "Investment firms CalPERS reported paying fees to that gave, or whose people gave, $1,000 or more to committees of the state Treasurer or "
            "Controller, who each hold one of the 13 seats on the CalPERS board. The staff usually choose fund managers, not the board members. A federal "
            "rule limits gifts by certain fund executives to officials with a say in hiring them; most employees are not covered, and the gifts may "
            "predate the investment or the donor's job.")


if __name__ == "__main__":
    main()
