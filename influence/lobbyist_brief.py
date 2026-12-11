"""A deep briefing on one lobbyist and their firm: clients, money, bills, rivals, officials.

  python -m influence.lobbyist_brief FIRM_ID [PERSON_ID] > brief.md
  python -m influence.lobbyist_brief FIRM_ID [PERSON_ID] --json brief.json   # data for the explorer

The point is what the lobbyist would not already know: who else is working their bills, what their
clients spend on politics outside the lobbying contract, which officials sit at the center of it,
and how the money and the bills line up. Every number traces to filing ids in the edges table.
"""
import argparse, json, re, sys
from collections import Counter, defaultdict

from . import query as Q
from .normalize import org_key

CUT = re.compile(r"\b(AND ITS|AND IT S|ON BEHALF|INCLUDING|AND SUBSIDIARIES|AND AFFILIATES|D B A|DBA)\b")
GENERIC = {"CALIFORNIA", "NATIONAL", "AMERICAN", "ASSOCIATION", "COALITION", "COUNCIL", "SCHOOL", "CHARTER",
           "COMMUNITY", "FOUNDATION", "CENTER", "GROUP", "SACRAMENTO", "THE", "OF", "FOR", "AND"}


CORPORATE = {"CORPORATION", "CORP", "INC", "LLC", "PAC", "CLIENT", "COMPANY", "COMPANIES", "FINANCIAL", "CALIFORNIA",
             "GROUP", "USA", "AND", "HOLDINGS", "INTERNATIONAL", "SERVICES", "MANAGEMENT", "CABLE", "ENERGY", "US"}


def money(x):
    return Q.money(x) or "$0"


def rows(db, sql, *args):
    return db.execute(sql, args).fetchall()


def core_name(name):
    k = org_key(name)
    m = CUT.search(k)
    if m:
        k = k[:m.start()].strip()
    for suf in (" CORPORATION", " CORP", " COMPANY", " INC", " LLC", " HOLDINGS", " MANAGEMENT", " CLIENT SERVICES",
                " SYSTEMS", " USA"):
        if k.endswith(suf) and len(k) > len(suf) + 3:
            k = k[: -len(suf)]
    return k.strip()


def family(db, eid):
    """The client plus same-name entities (its PAC, subsidiaries, other spellings) found by name."""
    e = Q.ent(db, eid)
    core = core_name(e["name"])
    toks = core.split()
    if not toks or all(t in GENERIC for t in toks) or len(core) < 5:
        return [eid], core
    q = " ".join(f'"{t}"' for t in toks[:4])
    out = [eid]
    for r in rows(db, "SELECT e.id, e.name, e.kind FROM entity_fts f JOIN entities e ON e.id=f.rowid "
                      "WHERE entity_fts MATCH ? LIMIT 400", q):
        if r["id"] == eid or r["kind"] not in ("org", "committee"):
            continue
        k = org_key(r["name"])
        if k == core:
            out.append(r["id"])
        elif k.startswith(core + " "):
            nxt = k[len(core) + 1:].split()[0]
            if len(toks) > 1 or nxt in CORPORATE:
                out.append(r["id"])
    return out, core


def marks(ids):
    return ",".join("?" * len(ids))


def clients_of(db, firm):
    """Clients with fees, dates and what they said they lobby on."""
    out = []
    for r in rows(db, """SELECT l.src, e.name, e.detail, SUM(l.total) total, MIN(l.first_date) first, MAX(l.last_date) last
                         FROM links l JOIN entities e ON e.id=l.src WHERE l.dst=? AND l.type='hired' AND e.kind!='firm'
                         GROUP BY l.src ORDER BY total DESC""", firm):
        issues = [x["note"] for x in rows(db, "SELECT DISTINCT note FROM edges WHERE src=? AND dst=? AND type='hired' "
                                              "AND category='registration' AND note IS NOT NULL LIMIT 3", r["src"], firm)]
        bills = [x["name"] for x in rows(db, """SELECT DISTINCT b.name FROM edges x JOIN entities b ON b.id=x.dst
                         WHERE x.src=? AND x.type='lobbied' AND x.note=? ORDER BY x.date DESC LIMIT 40""",
                                          r["src"], f"via {Q.ent(db, firm)['name']}")]
        out.append(dict(id=r["src"], name=r["name"], detail=r["detail"], fees=r["total"] or 0, first=r["first"],
                        last=r["last"], issues=issues, bills=bills))
    return out


def firm_bills(db, firm):
    return rows(db, """SELECT b.id, b.name, b.detail, COUNT(*) n, MIN(x.date) first, MAX(x.date) last,
                              GROUP_CONCAT(DISTINCT substr(x.note, 5)) clients
                       FROM edges x JOIN entities b ON b.id=x.dst WHERE x.src=? AND x.type='lobbied'
                       GROUP BY b.id ORDER BY n DESC""", firm)


def crowd(db, bill_ids, firm, client_ids, limit=40):
    """Other interests that reported lobbying the same bills, and the firms they used."""
    if not bill_ids:
        return []
    skip = [firm] + client_ids
    return rows(db, f"""SELECT x.src id, e.name, e.kind, COUNT(DISTINCT x.dst) shared,
                               GROUP_CONCAT(DISTINCT b.name) bills
                        FROM links x JOIN entities e ON e.id=x.src JOIN entities b ON b.id=x.dst
                        WHERE x.type='lobbied' AND x.dst IN ({marks(bill_ids)}) AND x.src NOT IN ({marks(skip)})
                        GROUP BY x.src ORDER BY SUM(CASE WHEN b.detail LIKE '%2025%' OR b.name LIKE '%(2025-26)%' THEN 3
                                                      WHEN b.name LIKE '%(2023-24)%' THEN 2 ELSE 1 END) DESC LIMIT ?""", *bill_ids, *skip, limit)


def other_firms(db, client_ids, firm):
    if not client_ids:
        return []
    return rows(db, f"""SELECT l.dst id, f.name firm, GROUP_CONCAT(DISTINCT c.name) clients, SUM(l.total) total,
                               MIN(l.first_date) first, MAX(l.last_date) last
                        FROM links l JOIN entities f ON f.id=l.dst JOIN entities c ON c.id=l.src
                        WHERE l.type='hired' AND l.src IN ({marks(client_ids)}) AND l.dst != ? AND f.kind='firm'
                        GROUP BY l.dst ORDER BY total DESC""", *client_ids, firm)


def political_money(db, ids, limit=25):
    """Contributions out of a set of entities, rolled up to the candidate who controls each committee."""
    return rows(db, f"""SELECT COALESCE(c.src, l.dst) id, COALESCE(ce.name, e.name) name, COALESCE(ce.detail, e.detail) detail,
                               SUM(l.total) total, SUM(l.n) n, MIN(l.first_date) first, MAX(l.last_date) last
                        FROM links l JOIN entities e ON e.id=l.dst
                        LEFT JOIN links c ON c.dst=l.dst AND c.type='controls'
                        LEFT JOIN entities ce ON ce.id=c.src
                        WHERE l.src IN ({marks(ids)}) AND l.type='gave'
                        GROUP BY 1 ORDER BY total DESC LIMIT ?""", *ids, limit)


def edges_of(db, ids, type_, direction="out", limit=25):
    a, b = ("src", "dst") if direction == "out" else ("dst", "src")
    return rows(db, f"""SELECT x.{b} id, e.name, e.kind, e.detail, x.amount, x.date, x.note, x.category, x.filing_id,
                               (SELECT name FROM entities WHERE id=x.{a}) via
                        FROM edges x JOIN entities e ON e.id=x.{b}
                        WHERE x.{a} IN ({marks(ids)}) AND x.type=? ORDER BY COALESCE(x.amount,0) DESC LIMIT ?""",
                *ids, type_, limit)


def official_profile(db, oid, client_ids):
    ids = Q.controlled(db, oid)
    tot = rows(db, f"SELECT SUM(total) t, COUNT(DISTINCT src) n FROM links WHERE dst IN ({marks(ids)}) AND type='gave'", *ids)[0]
    from_clients = rows(db, f"""SELECT SUM(total) t FROM links WHERE dst IN ({marks(ids)}) AND type='gave'
                                AND src IN ({marks(client_ids)})""", *ids, *client_ids)[0]["t"] if client_ids else 0
    gifts = rows(db, "SELECT SUM(total) t, COUNT(DISTINCT src) n FROM links WHERE dst=? AND type='gift'", oid)[0]
    beh = rows(db, "SELECT SUM(total) t, COUNT(DISTINCT dst) n FROM links WHERE src=? AND type='requested'", oid)[0]
    top = Q.rollup(db, ids, "in", "gave", 8)
    return dict(raised=tot["t"] or 0, donors=tot["n"], from_clients=from_clients or 0, gifts=gifts["t"] or 0,
                gift_givers=gifts["n"], behested=beh["t"] or 0, behest_payees=beh["n"], top=[dict(r) for r in top])


def build(db, firm, person=None):
    F = Q.ent(db, firm)
    data = {"firm": dict(F), "person": dict(Q.ent(db, person)) if person else None}
    data["clients"] = clients_of(db, firm)
    client_ids = [c["id"] for c in data["clients"]]
    fam = {}
    for c in data["clients"]:
        ids, core = family(db, c["id"])
        fam[c["id"]] = ids
        c["family"] = [Q.ent(db, i)["name"] for i in ids[1:12]]
        c["core"] = core
    all_client_ids = sorted({i for ids in fam.values() for i in ids})
    data["fees_total"] = sum(c["fees"] for c in data["clients"])
    data["subcontracts_in"] = [dict(r) for r in rows(db, """SELECT l.src id, e.name, l.type, SUM(l.total) total, MIN(l.first_date) first, MAX(l.last_date) last
            FROM links l JOIN entities e ON e.id=l.src WHERE l.dst=? AND e.kind='firm' GROUP BY l.src ORDER BY total DESC""", firm)]
    data["subcontracts_out"] = [dict(r) for r in rows(db, """SELECT l.dst id, e.name, l.type, SUM(l.total) total, MIN(l.first_date) first, MAX(l.last_date) last
            FROM links l JOIN entities e ON e.id=l.dst WHERE l.src=? AND e.kind='firm' GROUP BY l.dst ORDER BY total DESC""", firm)]
    data["committees_paying"] = [dict(r) for r in rows(db, """SELECT l.src id, e.name, SUM(l.total) total, SUM(l.n) n, MIN(l.first_date) first, MAX(l.last_date) last
            FROM links l JOIN entities e ON e.id=l.src WHERE l.dst=? AND l.type='paid' AND e.kind='committee' GROUP BY l.src ORDER BY total DESC""", firm)]
    for c in data["committees_paying"]:
        c["their_recipients"] = [dict(r) for r in political_money(db, [c["id"]], 12)]
        c["their_donors"] = [dict(r) for r in Q.rollup(db, [c["id"]], "in", "gave", 12)]
    bills = firm_bills(db, firm)
    data["bills"] = [dict(r) for r in bills]
    bill_ids = [b["id"] for b in bills]
    data["crowd"] = [dict(r) for r in crowd(db, bill_ids, firm, all_client_ids)]
    data["other_firms"] = [dict(r) for r in other_firms(db, all_client_ids, firm)]
    data["client_giving"] = [dict(r) for r in political_money(db, all_client_ids, 30)]
    data["client_giving_total"] = rows(db, f"SELECT SUM(total) t FROM links WHERE src IN ({marks(all_client_ids)}) AND type='gave'", *all_client_ids)[0]["t"] or 0
    data["client_ie"] = [dict(r) for r in edges_of(db, all_client_ids, "ie_support", limit=10)] + \
                        [dict(r) for r in edges_of(db, all_client_ids, "ie_oppose", limit=10)]
    data["client_behests"] = [dict(r) for r in edges_of(db, all_client_ids, "behest_payer", limit=25)]
    data["client_gifts"] = [dict(r) for r in edges_of(db, all_client_ids + [firm] + ([person] if person else []), "gift", limit=30)]
    # Engagement window per client, merged across spellings that share the first two words of the name
    # ("Highlands Community Charter School" and "Highlands Community Charter and Technical Schools").
    stem = lambda c: " ".join(c["core"].split()[:2])
    span = {}
    for c in data["clients"]:
        lo, hi = span.get(stem(c), ("9999", "0000"))
        span[stem(c)] = (min(lo, c["first"] or "9999"), max(hi, c["last"] or "0000"))
    window = {}
    for c in data["clients"]:
        for i in fam[c["id"]]:
            lo, hi = window.get(i, span[stem(c)])
            window[i] = (min(lo, span[stem(c)][0]), max(hi, span[stem(c)][1]))
    tot = n_beh = 0
    for r in rows(db, f"SELECT src, amount, date FROM edges WHERE type='behest_payer' AND src IN ({marks(all_client_ids)})", *all_client_ids):
        lo, hi = window.get(r["src"], ("9999", "0000"))
        if r["date"] and lo <= r["date"] <= hi:
            tot += r["amount"] or 0; n_beh += 1
    data["behest_during_total"], data["behest_during_n"] = tot, n_beh
    data["behest_all_total"] = rows(db, f"SELECT SUM(amount) t FROM edges WHERE type='behest_payer' AND src IN ({marks(all_client_ids)})", *all_client_ids)[0]["t"] or 0
    name_window = {}
    for i, (lo, hi) in window.items():
        name_window[Q.ent(db, i)["name"]] = (lo, hi)
    for lst in ("client_behests", "client_gifts", "client_ie"):
        for r in data[lst]:
            lo, hi = name_window.get(r["via"], ("9999", "0000"))
            r["during"] = bool(r["date"]) and lo <= r["date"] <= hi
    # Bill authors and how the money lines up with them
    authors = Counter()
    for b in bill_ids:
        for r in rows(db, "SELECT src FROM links WHERE dst=? AND type='authored'", b):
            authors[r["src"]] += 1
    officials = Counter({k: v * 3 for k, v in authors.items()})
    for r in data["client_giving"][:15]:
        if Q.ent(db, r["id"])["kind"] in ("candidate", "official"):
            officials[r["id"]] += 1
    for r in data["client_behests"]:
        officials[r["id"]] += 1
    data["officials"] = []
    for oid, _ in officials.most_common(15):
        o = Q.ent(db, oid)
        prof = official_profile(db, oid, all_client_ids)
        prof.update(id=oid, name=o["name"], kind=o["kind"], detail=o["detail"], authored=authors.get(oid, 0),
                    authored_bills=[Q.ent(db, r["dst"])["name"] for r in rows(db, f"SELECT dst FROM links WHERE src=? AND type='authored' AND dst IN ({marks(bill_ids)})", oid, *bill_ids)] if bill_ids else [])
        data["officials"].append(prof)
    # Votes on the firm's bills
    data["votes"] = []
    for b in bills[:25]:
        y = rows(db, "SELECT COUNT(*) n FROM links WHERE dst=? AND type='voted_yes'", b["id"])[0]["n"]
        n = rows(db, "SELECT COUNT(*) n FROM links WHERE dst=? AND type='voted_no'", b["id"])[0]["n"]
        if y or n:
            data["votes"].append(dict(id=b["id"], name=b["name"], status=b["detail"], yes=y, no=n))
    if person:
        data["person_links"] = [dict(r) for r in rows(db, """SELECT l.type, CASE WHEN l.src=? THEN 'out' ELSE 'in' END dir, e.id, e.name, e.kind,
                l.total, l.n, l.first_date, l.last_date FROM links l JOIN entities e ON e.id = CASE WHEN l.src=? THEN l.dst ELSE l.src END
                WHERE l.src=? OR l.dst=?""", person, person, person, person)]
    data["meta"] = {r["key"]: r["value"] for r in rows(db, "SELECT * FROM meta")}
    return data


def md(data):
    F, P = data["firm"], data["person"]
    L = [f"# Influence briefing: {P['name'].title() if P else F['name']} / {F['name'].title()}", ""]
    L += ["Built only from public filings: CAL-ACCESS campaign and lobbying reports, FPPC behested payment reports, "
          "the Legislature's bill and vote records, and IRS 990s. Each figure can be traced to its filing id.", ""]
    L += ["## At a glance", ""]
    L += [f"- **{len(data['clients'])} clients** on file since 2019, reporting **{money(data['fees_total'])}** in fees and payments to the firm.",
          f"- **{len(data['bills'])} bills** named in the firm's quarterly reports.",
          f"- **{len(data['crowd'])}+ other interests** reported lobbying those same bills.",
          f"- Clients and their affiliated committees gave **{money(data['client_giving_total'])}** to campaigns and committees.",
          f"- **{len(data['client_behests'])} behested payments** by clients at an official's request, and "
          f"**{len(data['client_gifts'])} gifts or activity expenses** reported for officials.", ""]
    if data["committees_paying"]:
        L += ["## Political committees that pay the firm", ""]
        for c in data["committees_paying"]:
            L += [f"### {c['name']}", "", f"Paid the firm {money(c['total'])} over {c['n']} payments ({c['first']} to {c['last']}).", ""]
            if c["their_donors"]:
                L += ["Top donors to this committee: " + "; ".join(f"{r['name']} ({money(r['total'])})" for r in c["their_donors"][:8]), ""]
            if c["their_recipients"]:
                L += ["Where this committee's money goes: " + "; ".join(f"{r['name']} ({money(r['total'])})" for r in c["their_recipients"][:10]), ""]
    L += ["## Client book", "", "| Client | Fees reported | Active | What they lobby on | Same-name entities found |", "| --- | ---: | --- | --- | --- |"]
    for c in data["clients"]:
        issue = (c["issues"][0] if c["issues"] else "")[:120].replace("|", "/")
        fam = "; ".join(c["family"][:4]).replace("|", "/")
        L.append(f"| {c['name']} (#{c['id']}) | {money(c['fees'])} | {c['first'] or ''} to {c['last'] or ''} | {issue} | {fam} |")
    L += [""]
    if data["subcontracts_in"] or data["subcontracts_out"]:
        L += ["## Firm-to-firm work", "", "Other lobbying firms that brought the firm in, or that it brought in.", ""]
        for r in data["subcontracts_in"]:
            L.append(f"- {r['name']} → this firm: {money(r['total'])} ({r['first'] or '?'} to {r['last'] or '?'})")
        for r in data["subcontracts_out"]:
            L.append(f"- this firm → {r['name']}: {money(r['total'])} ({r['first'] or '?'} to {r['last'] or '?'})")
        L += [""]
    if data["other_firms"]:
        L += ["## Other firms the same clients hire", "", "| Firm | Shared clients | Fees from them | Period |", "| --- | --- | ---: | --- |"]
        for r in data["other_firms"][:20]:
            L.append(f"| {r['firm']} (#{r['id']}) | {r['clients'][:150]} | {money(r['total'])} | {r['first'] or ''} to {r['last'] or ''} |")
        L += [""]
    if data["bills"]:
        L += ["## Bills the firm reported working", "", "| Bill | Status | For | Reports |", "| --- | --- | --- | ---: |"]
        for b in data["bills"][:40]:
            L.append(f"| {b['name'][:110]} | {(b['detail'] or '')[:50]} | {(b['clients'] or '')[:90]} | {b['n']} |")
        L += [""]
    if data["crowd"]:
        L += ["## Who else is working the same bills", "", "Interests that reported lobbying at least one of the firm's bills. "
              "Allies and opponents both show up here: the filings say who lobbied, not which side.", "",
              "| Interest | Kind | Bills shared | Which |", "| --- | --- | ---: | --- |"]
        for r in data["crowd"][:30]:
            L.append(f"| {r['name']} (#{r['id']}) | {r['kind']} | {r['shared']} | {(r['bills'] or '')[:120]} |")
        L += [""]
    if data["officials"]:
        L += ["## Officials at the center", "", "Ranked by how many of the firm's bills they authored, plus money from clients.", "",
              "| Official | Authored | Raised (all) | From these clients | Gifts received | Behested at their request |",
              "| --- | ---: | ---: | ---: | ---: | ---: |"]
        for o in data["officials"]:
            L.append(f"| {o['name']} (#{o['id']}) | {o['authored']} | {money(o['raised'])} | {money(o['from_clients'])} | "
                     f"{money(o['gifts'])} | {money(o['behested'])} |")
        L += [""]
        for o in data["officials"][:6]:
            if o["top"]:
                L += [f"**{o['name']}** top funders: " + "; ".join(f"{r['name']} ({money(r['total'])})" for r in o["top"][:6]), ""]
    if data["client_giving"]:
        L += ["## Where the clients' political money goes", "", "| Recipient | Detail | Total | First | Last |", "| --- | --- | ---: | --- | --- |"]
        for r in data["client_giving"][:25]:
            L.append(f"| {r['name']} (#{r['id']}) | {(r['detail'] or '')[:40]} | {money(r['total'])} | {r['first'] or ''} | {r['last'] or ''} |")
        L += [""]
    if data["client_behests"]:
        L += ["## Behested payments by clients", "", "Payments a client made to a charity or program because an official asked.", "",
              "| Client | Official | Amount | Date | Paid to | While a client of the firm |", "| --- | --- | ---: | --- | --- | --- |"]
        for r in data["client_behests"]:
            L.append(f"| {r['via']} | {r['name']} | {money(r['amount'])} | {r['date'] or ''} | {(r['note'] or '')[8:90]} | {'yes' if r['during'] else ''} |")
        L += [""]
    if data["client_gifts"]:
        L += ["## Gifts and activity expenses for officials", "", "| Paid by | Official | Amount | Date | What |", "| --- | --- | ---: | --- | --- |"]
        for r in data["client_gifts"]:
            L.append(f"| {r['via']} | {r['name']} ({r['detail'] or ''}) | {money(r['amount'])} | {r['date'] or ''} | {(r['note'] or '')[:80]} |")
        L += [""]
    if data["votes"]:
        L += ["## How the firm's bills fared on the floor", "", "| Bill | Status | Yes | No |", "| --- | --- | ---: | ---: |"]
        for v in data["votes"]:
            L.append(f"| {v['name'][:100]} | {(v['status'] or '')[:50]} | {v['yes']} | {v['no']} |")
        L += [""]
    L += ["## Notes on method", "",
          "- Only the latest amendment of each filing is counted; contributions are counted once, from the recipient's report.",
          "- People are matched on last name, first name (nicknames folded) and city. Organizations are matched on normalized name. "
          "'Same-name entities' are found by name only and should be checked before they are quoted.",
          "- Lobbying reports list bills by number; a bill appearing here means a filing named it, not which position was taken.",
          f"- Data: CAL-ACCESS export downloaded {data['meta'].get('built_at', 'Dec 2026')}; FPPC behested payments file; leginfo 2023-24 and 2025-26 sessions.", ""]
    return "\n".join(L)


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("firm", type=int); p.add_argument("person", type=int, nargs="?")
    p.add_argument("--json")
    a = p.parse_args(argv)
    db = Q.connect()
    data = build(db, a.firm, a.person)
    if a.json:
        json.dump(data, open(a.json, "w"), default=str, indent=1)
    print(md(data))


if __name__ == "__main__":
    main()
