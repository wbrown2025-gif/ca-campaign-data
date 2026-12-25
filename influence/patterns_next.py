"""Leads from the sources influence.load_next reads.

  tc  companies approved for a state tax credit of $1 million or more that gave or hired lobbyists in the two years before
  up  groups a big utility paid $100,000 or more in dues or donations that took its side on state bills
  fa  firms registered as foreign agents that also lobby for California clients
  ho  owners of health facilities with a donor of the same rare name, and nursing home companies that gave

    python -m influence.patterns_next graph.db OUT

OUT must hold ids.txt.gz from influence.export_full. Writes OUT/patterns.{tc,up,fa,ho}.json. Leads to read, not
findings. Chambers of commerce and one lobbying firm are left out by project rule.
"""
import re
import sqlite3
import sys
from collections import Counter, defaultdict

from .patterns import row_ids
from .patterns_awards import nice
from .patterns_nonprofits import LEAVE_OUT, Book, chunks, log, usd

short = lambda s: s.rstrip(". ") if len(s) <= 110 else s[:110].rsplit(" ", 1)[0].rstrip(" :;,.") + ".."      # the sentence adds a dot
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
        gave = money(org, "'gave'", since, dt[:10])
        lob = g.execute("SELECT COALESCE(SUM(amount), 0) FROM edges WHERE src = ? AND type = 'hired' AND amount > 0 AND source LIKE 'calaccess%' "
                        "AND date >= ? AND date <= ?", (org, since, dt[:10])).fetchone()[0]      # not lobbying in Washington
        bits = [f"{usd(v)} {w}" for v, w in ((gave, "to state and local campaigns"), (lob, "to lobbying firms in Sacramento")) if v >= 5000]
        if not bits:
            continue
        kind = {"Film and TV tax credit": "film and TV tax credit", "State housing credit": "state housing tax credit"}.get(cat, "California Competes tax credit")
        t = (f"{nm(org)} was approved for a {kind} of up to {usd(amt)} on {dt[:10]}. In the two years before, it paid {' and '.join(bits)}."
             + (f" Over the years the state has taken back {usd(back[org])} of its California Competes credits." if back[org] and "Competes" in kind else ""))
        b.put(R.get(org), amt, dt, t, fid, R.get(src))
        if R.get(org) is not None and amt > best.get(org, (0,))[0]:
            best[org] = (amt, t)
    b.top = [[R[o], round(a), t] for o, (a, t) in best.items()]      # one line a company: its largest credit
    b.write(out, "tc", "Tax credits and political money",
            "Companies approved for a state tax credit of $1 million or more that gave to state or local campaigns or hired Sacramento lobbying firms in the two years before. "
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
             f"such as {'supporting' if side[u][ex] == 'supported' else 'opposing'} {short(info(ex)[1])}.")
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
        home = g.execute("SELECT src, SUM(amount) FROM edges WHERE dst = ? AND type = 'hired' "
                         "GROUP BY 1 ORDER BY 2 DESC", (firm,)).fetchall()
        home = [(c, a or 0) for c, a in home if c not in {w for w, _, _ in fs} and not LEAVE_OUT.search(info(c)[1])]
        total = sum(a for _, a in home)
        if total < 50_000:
            continue
        lands = sorted({m[1] for _, note, _ in fs if (m := re.match(r"For ([^;]+)", note or ""))})
        abroad = ", ".join(nm(w) for w in list(dict.fromkeys(w for w, _, _ in fs))[:3])
        now = any("active" in (note or "") for _, note, _ in fs)
        t = (f"{nm(firm)} {'is' if now else 'was'} registered as a foreign agent, for {plural(len({w for w, _, _ in fs}), 'client')} over the years ({abroad[:150]}"
             + (f"; {', '.join(lands[:4])}" if lands else "") + f") and was paid {usd(total)} to lobby for {plural(len(home), 'client')} "
             f"in this map, led by {', '.join(nm(c) for c, _ in home[:3]).rstrip('.')}.")
        b.put(R.get(firm), total, None, t, fs[0][2], R.get(home[0][0]))
        if R.get(firm) is not None:
            b.top.append([R[firm], round(total), t])
    b.write(out, "fa", "Lobbying firms with foreign clients",
            "Firms that are or were registered under the federal Foreign Agents Registration Act and were also paid $50,000 or more to lobby in "
            "Sacramento or Washington for clients in this map. This is legal and common at large firms, and registering is what the law asks. "
            "Firms are matched by name only.")

    # ---------------------------------------------------------------- ho
    b = Book()
    owns, trade = defaultdict(set), {}
    for o, f, note in g.execute("SELECT src, dst, note FROM edges WHERE type = 'owns' AND source = 'cms:owners'"):
        owns[o].add(f)
        trade[f] = (note or "").split(" ")[0]
    twin, seen = defaultdict(set), set()
    for x, y in g.execute("SELECT src, dst FROM edges WHERE type = 'same_person'"):
        for p, d in ((x, y), (y, x)):
            if p in owns:
                twin[p].add(d)
    for o, fs in sorted(owns.items(), key=lambda x: -len(x[1])):      # two records of one owner: the larger speaks
        donors = twin[o] if info(o)[0] == "person" else {o}
        kinds = Counter(trade[f] for f in fs)
        if info(o)[0] != "person" and (kinds["Nursing"] < 3 or kinds["Hospital"]):      # hospital systems' giving is no news
            continue
        state = sum(money(d, "'gave'") for d in donors)
        fed = sum(money(d, "'fed_gave'") for d in donors)
        if state + fed < (50_000 if info(o)[0] == "person" and len(fs) < 2 else 10_000):      # a name match alone is thin
            continue
        what = {"Nursing": "nursing home", "Hospital": "hospital", "Hospice": "hospice", "Home": "home health agency"}
        held = " and ".join((plural(n, what[k]) if what.get(k, "x")[-1] != "y" else f"{n} home health agenc{'y' if n == 1 else 'ies'}")
                            for k, n in kinds.most_common(2) if k in what) or plural(len(fs), "facility")
        gave = " and ".join(f"{usd(v)} to {w}" for v, w in ((state, "state and local campaigns"), (fed, "federal campaigns")) if v)
        t = (f"{nm(o)} is on file with Medicare as an owner of {held}. A donor of the same rare name{' in ' + info(min(donors))[2].title() if info(min(donors))[2] else ''} gave {gave}. "
             "The match is by name only." if info(o)[0] == "person" else f"{nm(o)} is on file with Medicare as an owner of {held}, and gave {gave}.")
        for d in donors | {o}:
            b.put(R.get(d), state + fed, None, t, None, R.get(min(fs)))
        top = R.get(min(donors))
        if top is not None and top not in seen:
            seen.add(top)
            b.top.append([top, round(state + fed), t])
    b.write(out, "ho", "Care facility owners who gave",
            "People on file with Medicare as owners of 5% or more of a California hospital, nursing home, hospice or home health agency, and companies that "
            "own three or more nursing homes, that gave $10,000 or more to campaigns since 2015. Medicare lists no home city, so people are matched by name, and only when the name is rare (owners of one facility appear from $50,000): check "
            "before using one. Medi-Cal pays for much of this care, so owners have a stake in state budgets, and giving is legal.")


if __name__ == "__main__":
    main()
