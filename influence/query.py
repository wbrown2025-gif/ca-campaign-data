"""Query the influence graph.

  python -m influence.query search "new car dealers"
  python -m influence.query profile 1234
  python -m influence.query path 1234 5678        # shortest chain of filings between two entities
  python -m influence.query shared 1234 5678      # everything both are tied to
  python -m influence.query receipts 1234 5678    # the filings behind one link
  python -m influence.query brief 1234 > brief.md

Every result can be traced to filing ids with `receipts`.
"""
import os, sqlite3, sys
from collections import deque

from .normalize import EXPENSE_CODES

VERB = {
    "gave": ("gave to", "received from"), "paid": ("paid", "was paid by"),
    "ie_support": ("spent independently to support", "was supported by spending from"),
    "ie_oppose": ("spent independently to oppose", "was opposed by spending from"),
    "controls": ("controls", "is controlled by"), "employs": ("employs", "works for"),
    "hired": ("hired lobbyists at", "was hired to lobby by"), "lobbied": ("lobbied on", "was lobbied by"),
    "gift": ("paid for gifts or meals for", "received gifts or meals from"),
    "behested": ("paid, at an official's request,", "received a behested payment from"),
    "requested": ("asked for a payment to", "received a payment requested by"),
    "behest_payer": ("made a payment requested by", "requested a payment from"),
    "authored": ("authored", "was authored by"), "voted_yes": ("voted yes on", "got a yes vote from"),
    "voted_no": ("voted no on", "got a no vote from"), "grant": ("made a grant to", "received a grant from"),
    "related": ("is related (IRS Schedule R) to", "is related (IRS Schedule R) to"),
}


def connect(path=None):
    db = sqlite3.connect(path or os.environ.get("INFLUENCE_DB", "graph.db"))
    db.row_factory = sqlite3.Row
    return db


def money(x):
    return "" if x is None else f"${x:,.0f}"


def ent(db, eid):
    return db.execute("SELECT * FROM entities WHERE id=?", (eid,)).fetchone()


def label(db, eid):
    e = ent(db, eid)
    where = f", {e['city'].title()}" if e["city"] else ""
    extra = f" ({e['detail']})" if e["detail"] and e["kind"] == "candidate" else ""
    return f"{e['name']}{where}{extra} [{e['kind']} #{eid}]"


def search(db, text, limit=25):
    """Full-text match on names, biggest money movers first."""
    q = " ".join(f'"{t}"*' for t in text.replace('"', " ").split())
    return db.execute(
        """SELECT e.*, (SELECT COALESCE(SUM(ABS(total)),0) FROM links WHERE src=e.id OR dst=e.id) AS volume
           FROM entity_fts f JOIN entities e ON e.id=f.rowid WHERE entity_fts MATCH ?
           ORDER BY volume DESC LIMIT ?""", (q, limit)).fetchall()


def neighbors(db, eid, direction="out", type_=None, limit=15):
    a, b = ("src", "dst") if direction == "out" else ("dst", "src")
    sql = f"""SELECT l.{b} AS other, e.name, e.kind, e.detail, l.type, l.total, l.n, l.first_date, l.last_date
              FROM links l JOIN entities e ON e.id=l.{b} WHERE l.{a}=?"""
    args = [eid]
    if type_:
        sql += " AND l.type=?"
        args.append(type_)
    sql += " ORDER BY COALESCE(l.total,0) DESC, l.n DESC LIMIT ?"
    return db.execute(sql, args + [limit]).fetchall()


def controlled(db, eid):
    """An entity plus the committees it controls, so a candidate's money is seen whole."""
    ids = [eid] + [r[0] for r in db.execute("SELECT dst FROM links WHERE src=? AND type='controls'", (eid,))]
    return ids


def rollup(db, ids, direction, type_, limit=15):
    """Top counterparties across a set of entity ids."""
    a, b = ("src", "dst") if direction == "out" else ("dst", "src")
    marks = ",".join("?" * len(ids))
    return db.execute(
        f"""SELECT l.{b} AS other, e.name, e.kind, e.detail, SUM(l.total) AS total, SUM(l.n) AS n,
                   MIN(l.first_date) AS first_date, MAX(l.last_date) AS last_date
            FROM links l JOIN entities e ON e.id=l.{b}
            WHERE l.{a} IN ({marks}) AND l.type=? AND l.{b} NOT IN ({marks})
            GROUP BY l.{b} ORDER BY total DESC LIMIT ?""", ids + [type_] + ids + [limit]).fetchall()


def spending_by_category(db, ids):
    marks = ",".join("?" * len(ids))
    rows = db.execute(f"""SELECT COALESCE(category,'') AS c, SUM(amount) AS total, COUNT(*) AS n
                          FROM edges WHERE src IN ({marks}) AND type='paid' GROUP BY c ORDER BY total DESC""", ids)
    return [(EXPENSE_CODES.get(r["c"], r["c"] or "Uncoded"), r["total"], r["n"]) for r in rows]


def receipts(db, a, b, limit=50):
    """The individual filings behind the link between two entities."""
    return db.execute(
        """SELECT * FROM edges WHERE (src=? AND dst=?) OR (src=? AND dst=?)
           ORDER BY date DESC LIMIT ?""", (a, b, b, a, limit)).fetchall()


def path(db, a, b, max_depth=6, fanout=400, skip_types=("employs",)):
    """Shortest undirected chain of links from a to b (bidirectional BFS).

    Each node expands only its `fanout` largest links so that hubs such as a
    payroll vendor do not make everything look two steps apart.
    """
    if a == b:
        return [a]
    marks = ",".join("?" * len(skip_types))

    def nbrs(n):
        return [r[0] for r in db.execute(
            f"""SELECT other FROM (
                  SELECT dst AS other, total FROM links WHERE src=? AND type NOT IN ({marks})
                  UNION ALL SELECT src, total FROM links WHERE dst=? AND type NOT IN ({marks}))
                ORDER BY ABS(COALESCE(total,0)) DESC LIMIT ?""",
            (n, *skip_types, n, *skip_types, fanout))]

    prev = [{a: None}, {b: None}]
    frontier = [deque([a]), deque([b])]
    for depth in range(max_depth):
        side = depth % 2
        nxt = deque()
        for n in frontier[side]:
            for m in nbrs(n):
                if m in prev[side]:
                    continue
                prev[side][m] = n
                if m in prev[1 - side]:
                    left, x = [], m
                    while x is not None:
                        left.append(x); x = prev[0][x]
                    right, x = [], prev[1][m]
                    while x is not None:
                        right.append(x); x = prev[1][x]
                    return left[::-1] + right
                nxt.append(m)
        frontier[side] = nxt
        if not nxt:
            break
    return None


def describe_hop(db, a, b):
    out = []
    for r in db.execute("SELECT * FROM links WHERE (src=? AND dst=?) OR (src=? AND dst=?)", (a, b, b, a)):
        fwd = r["src"] == a
        verb = VERB[r["type"]][0 if fwd else 1]
        amt = f" {money(r['total'])}" if r["total"] else ""
        when = f" ({r['first_date']} to {r['last_date']})" if r["first_date"] else ""
        out.append(f"{verb}{amt} in {r['n']} filing(s){when}")
    return "; ".join(out)


def shared(db, a, b, limit=40):
    """Entities linked to both a and b (and to the committees each controls)."""
    A, B = controlled(db, a), controlled(db, b)
    ma, mb = ",".join("?" * len(A)), ",".join("?" * len(B))
    side = """SELECT other, type, dir, SUM(total) AS total FROM (
                SELECT dst AS other, type, 'out' AS dir, total FROM links WHERE src IN ({m})
                UNION ALL SELECT src, type, 'in', total FROM links WHERE dst IN ({m})) GROUP BY other, type, dir"""
    return db.execute(
        f"""SELECT x.other, e.name, e.kind, x.type, x.dir, x.total AS a_total, y.total AS b_total
            FROM ({side.format(m=ma)}) x JOIN ({side.format(m=mb)}) y
              ON x.other=y.other AND x.type=y.type AND x.dir=y.dir
            JOIN entities e ON e.id=x.other
            WHERE x.type NOT IN ('controls','employs')
            ORDER BY MIN(ABS(COALESCE(x.total,0)), ABS(COALESCE(y.total,0))) DESC LIMIT ?""",
        A + A + B + B + [limit]).fetchall()


def reach(db, eid, type_, direction):
    """How many distinct counterparties and how much money on one kind of link."""
    a = "src" if direction == "out" else "dst"
    ids = controlled(db, eid)
    marks = ",".join("?" * len(ids))
    return db.execute(f"SELECT COUNT(DISTINCT {'dst' if a == 'src' else 'src'}), SUM(total) FROM links "
                      f"WHERE {a} IN ({marks}) AND type=?", ids + [type_]).fetchone()


def main(argv=None):
    argv = argv or sys.argv[1:]
    if not argv:
        print(__doc__); return
    db = connect()
    cmd, args = argv[0], argv[1:]
    if cmd == "search":
        for r in search(db, " ".join(args)):
            print(f"#{r['id']:<7} {r['kind']:9} {money(r['volume']):>14}  {r['name']}"
                  f"{' | ' + r['city'].title() if r['city'] else ''}{' | ' + r['detail'] if r['detail'] else ''}")
    elif cmd == "profile":
        from .briefing import brief
        print(brief(db, int(args[0]), top=10))
    elif cmd == "brief":
        from .briefing import brief
        print(brief(db, int(args[0])))
    elif cmd == "path":
        p = path(db, int(args[0]), int(args[1]))
        if not p:
            print("No chain found within 6 links."); return
        print(label(db, p[0]))
        for x, y in zip(p, p[1:]):
            print(f"   {describe_hop(db, x, y)}\n{label(db, y)}")
    elif cmd == "shared":
        for r in shared(db, int(args[0]), int(args[1])):
            verb = VERB[r["type"]][0 if r["dir"] == "out" else 1]
            print(f"both {verb:28} {r['name']} [#{r['other']}]  {money(r['a_total'])} / {money(r['b_total'])}")
    elif cmd == "receipts":
        for r in receipts(db, int(args[0]), int(args[1])):
            print(f"{r['date'] or '':10} {r['type']:10} {money(r['amount']):>12} {r['category'] or '':4} "
                  f"filing {r['filing_id'] or '-'}  {r['note'] or ''}")
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
