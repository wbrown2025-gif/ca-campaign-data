"""Write a plain-language briefing for one entity from the graph."""
from . import query as Q

TYPES = [
    ("gave", "in", "Who funds them", "Donors to this entity and the committees it controls."),
    ("gave", "out", "Who they fund", "Contributions and transfers going out."),
    ("paid", "out", "Who they pay", "Vendors, consultants and staff paid by their committees."),
    ("paid", "in", "Who pays them", "Committees that hired or paid this entity."),
    ("ie_support", "in", "Other committees spending for them", "Support reported by other committees: independent expenditures and direct contributions."),
    ("ie_oppose", "in", "Other committees spending against them", "Opposition spending reported by other committees."),
    ("ie_support", "out", "Who they back with outside money", ""),
    ("ie_oppose", "out", "Who they attack with outside money", ""),
    ("employs", "out", "Donors who report working here", "Employer named by individual donors."),
    ("employs", "in", "Reported employer", ""),
]


def table(rows, db=None):
    out = ["| Name | Type | Total | Filings | First | Last |", "| --- | --- | ---: | ---: | --- | --- |"]
    for r in rows:
        out.append(f"| {r['name']} (#{r['other']}) | {r['kind']} | {Q.money(r['total'])} | {r['n']} |"
                   f" {r['first_date'] or ''} | {r['last_date'] or ''} |")
    return "\n".join(out)


def overlaps(db, ids, limit=12):
    """Other recipients who share the most donors with this one: the same money, different doors."""
    marks = ",".join("?" * len(ids))
    return db.execute(
        f"""WITH mine AS (SELECT src, SUM(total) t FROM links WHERE dst IN ({marks}) AND type='gave'
                          GROUP BY src HAVING t >= 1000)
            SELECT l.dst AS other, e.name, e.kind, COUNT(*) AS n, SUM(MIN(l.total, mine.t)) AS total,
                   NULL AS first_date, NULL AS last_date
            FROM mine JOIN links l ON l.src=mine.src AND l.type='gave' AND l.total >= 1000
            JOIN entities e ON e.id=l.dst
            WHERE l.dst NOT IN ({marks}) GROUP BY l.dst ORDER BY n DESC LIMIT ?""",
        ids + ids + [limit]).fetchall()


def both_sides(db, ids, limit=12):
    """Donors of this entity who also funded outside spending against it."""
    marks = ",".join("?" * len(ids))
    return db.execute(
        f"""SELECT d.src AS other, e.name, e.kind, SUM(d.total) AS total, COUNT(*) AS n,
                   MIN(d.first_date) AS first_date, MAX(d.last_date) AS last_date
            FROM links d JOIN entities e ON e.id=d.src
            WHERE d.dst IN ({marks}) AND d.type='gave' AND d.src IN (
               SELECT g.src FROM links g JOIN links o ON o.src=g.dst AND o.type='ie_oppose'
               WHERE g.type='gave' AND o.dst IN ({marks}))
            GROUP BY d.src ORDER BY total DESC LIMIT ?""", ids + ids + [limit]).fetchall()


def brief(db, eid, top=20):
    e = Q.ent(db, eid)
    if not e:
        return f"No entity #{eid}"
    ids = Q.controlled(db, eid)
    L = [f"# Briefing: {e['name']}", ""]
    bits = [e["kind"]] + [x for x in (e["detail"], e["city"] and e["city"].title(), e["ext_id"] and f"state filer id {e['ext_id']}") if x]
    L += [" · ".join(bits), ""]
    built = db.execute("SELECT value FROM meta WHERE key='campaigns_last_updated'").fetchone()
    L += [f"Source data as of {built[0][:10] if built else 'unknown'}. Every row can be traced to filing ids with "
          f"`python -m influence.query receipts {eid} <other id>`.", ""]
    if len(ids) > 1:
        L += ["Committees controlled: " + "; ".join(Q.ent(db, i)["name"] for i in ids[1:]), ""]
    al = db.execute("SELECT raw_name, SUM(n) n FROM aliases WHERE entity_id=? GROUP BY raw_name ORDER BY n DESC LIMIT 8", (eid,)).fetchall()
    if len(al) > 1:
        L += ["Spellings merged into this record: " + "; ".join(f"{a['raw_name']} ({a['n']})" for a in al), ""]
    for type_, direction, title, blurb in TYPES:
        rows = Q.rollup(db, ids, direction, type_, top)
        if not rows:
            continue
        a = "src" if direction == "out" else "dst"
        marks = ",".join("?" * len(ids))
        cnt, tot = db.execute(f"SELECT COUNT(DISTINCT {'dst' if a == 'src' else 'src'}), SUM(total) FROM links "
                              f"WHERE {a} IN ({marks}) AND type=?", ids + [type_]).fetchone()
        L += [f"## {title}", "", f"{cnt:,} counterparties, {Q.money(tot) or 'no dollar amount'} in total. {blurb}".strip(), "", table(rows), ""]
        if type_ == "paid" and direction == "out":
            L += ["By service:", ""] + [f"- {c}: {Q.money(t)} across {n} payments" for c, t, n in Q.spending_by_category(db, ids)[:10]] + [""]
    ov = overlaps(db, ids)
    if ov:
        L += ["## Who shares their donors", "",
              "Recipients funded by the largest number of the same $1,000+ donors. Total is the overlapping money.", "", table(ov), ""]
    bs = both_sides(db, ids)
    if bs:
        L += ["## Donors on both sides", "",
              "Gave to this entity and also funded a committee that spent to oppose it.", "", table(bs), ""]
    return "\n".join(L)
