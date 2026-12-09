"""Export the neighborhood around a lobbyist briefing as JSON for the web explorer.

  python -m influence.export_web brief.json web/data.json [--max-nodes 1600]

Nodes: the firm and lobbyist, their clients (and same-name entities), firms they work with, the bills
they reported, officials at the center, committees and recipients the money flows to, behest payees,
and the strongest neighbors of each. Links: every rolled-up link between two included nodes, with a few
filing ids as receipts.
"""
import argparse, json, sqlite3


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("brief"); p.add_argument("out")
    p.add_argument("--db", default="graph.db")
    p.add_argument("--max-nodes", type=int, default=1600)
    a = p.parse_args(argv)
    B = json.load(open(a.brief))
    db = sqlite3.connect(a.db)
    db.row_factory = sqlite3.Row
    keep, why = [], {}

    def add(i, reason):
        if i is None or i in why or len(keep) >= a.max_nodes:
            return
        keep.append(i); why[i] = reason

    firm = B["firm"]["id"]
    add(firm, "the firm")
    if B.get("person"):
        add(B["person"]["id"], "the lobbyist")
        for r in B.get("person_links", []):
            add(r["id"], "tied to the lobbyist")
    for c in B["clients"]:
        add(c["id"], "client")
    for c in B["clients"]:
        for r in db.execute("SELECT id FROM entities WHERE name IN (%s) AND kind IN ('org','committee')" %
                            ",".join("?" * len(c["family"])), c["family"]).fetchall() if c["family"] else []:
            add(r[0], f"same name as client {c['name'][:40]}")
    for r in B["subcontracts_in"] + B["subcontracts_out"]:
        add(r["id"], "firm-to-firm work")
    for r in B["committees_paying"]:
        add(r["id"], "committee paying the firm")
        for x in r["their_donors"][:10]:
            add(x["other"], "donor to a committee paying the firm")
        for x in r["their_recipients"][:10]:
            add(x["id"], "funded by a committee paying the firm")
    for r in B["officials"]:
        add(r["id"], "official at the center")
    for b in B["bills"][:60]:
        add(b["id"], "bill the firm reported")
    for r in B["other_firms"][:20]:
        add(r["id"], "firm the same clients hire")
    for r in B["crowd"][:30]:
        add(r["id"], "also lobbied the firm's bills")
    for r in B["client_giving"][:30]:
        add(r["id"], "receives clients' political money")
    for r in B["client_behests"] + B["client_gifts"]:
        add(r["id"], "official in a behest or gift")
    for r in db.execute("""SELECT DISTINCT l.dst FROM links l WHERE l.type='behested' AND l.src IN (%s)""" %
                        ",".join("?" * len(keep)), keep).fetchall():
        add(r[0], "received a behested payment from a client")
    # strongest neighbors of the core, so the picture shows who else surrounds them
    core = list(keep)
    for i in core:
        for r in db.execute("""SELECT other FROM (
                 SELECT dst other, total FROM links WHERE src=? AND type IN ('gave','hired','paid','behested','requested','gift','employs','grant')
                 UNION ALL SELECT src, total FROM links WHERE dst=? AND type IN ('gave','hired','paid','behested','requested','gift','employs','grant'))
                 ORDER BY ABS(COALESCE(total,0)) DESC LIMIT 6""", (i, i)).fetchall():
            add(r[0], "strong tie to the above")
    ids = set(keep)
    marks = ",".join("?" * len(keep))
    nodes = []
    for r in db.execute(f"SELECT id, kind, name, city, detail, ext_id FROM entities WHERE id IN ({marks})", keep):
        nodes.append({"id": r["id"], "k": r["kind"], "n": r["name"], "c": r["city"], "d": r["detail"], "x": r["ext_id"], "w": why[r["id"]]})
    links = []
    for r in db.execute(f"""SELECT src, dst, type, total, n, first_date, last_date FROM links
                            WHERE src IN ({marks}) AND dst IN ({marks})""", keep + keep):
        if r["type"] == "voted_yes" or r["type"] == "voted_no":
            continue  # votes are summarized per bill; drawing each one would bury everything else
        f = [x[0] for x in db.execute("SELECT DISTINCT filing_id FROM edges WHERE src=? AND dst=? AND type=? AND filing_id IS NOT NULL "
                                      "ORDER BY COALESCE(amount,0) DESC LIMIT 4", (r["src"], r["dst"], r["type"]))]
        links.append({"s": r["src"], "t": r["dst"], "y": r["type"], "a": r["total"], "n": r["n"], "f0": r["first_date"],
                      "f1": r["last_date"], "r": f})
    votes = {}
    for v in B.get("votes", []):
        votes[v["id"]] = v
    bills = {}
    for b in B["bills"]:
        i = b["id"]
        bills[i] = {
            "lobbied": db.execute("SELECT COUNT(DISTINCT src) FROM links WHERE dst=? AND type='lobbied'", (i,)).fetchone()[0],
            "authors": [r[0] for r in db.execute("SELECT e.name FROM links l JOIN entities e ON e.id=l.src WHERE l.dst=? AND l.type='authored'", (i,))],
            "yes": db.execute("SELECT COUNT(*) FROM links WHERE dst=? AND type='voted_yes'", (i,)).fetchone()[0],
            "no": db.execute("SELECT COUNT(*) FROM links WHERE dst=? AND type='voted_no'", (i,)).fetchone()[0],
        }
    meta = {k: B["meta"].get(k) for k in B["meta"]}
    json.dump({"nodes": nodes, "links": links, "firm": firm, "person": B["person"]["id"] if B.get("person") else None,
               "votes": votes, "bills": bills, "meta": meta}, open(a.out, "w"), separators=(",", ":"), default=str)
    print(f"{len(nodes)} nodes, {len(links)} links")


if __name__ == "__main__":
    main()
