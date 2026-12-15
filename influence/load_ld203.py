"""Federal lobbyists' LD-203 payments that honor California's members of Congress (stage with influence.stage_ld203).

Each honorary expense, meeting expense, presidential library payment or inaugural donation whose honoree names
a California member of Congress becomes an 'honored' edge from the payer to the member's candidate node:
  src        the payer. On an organization's own report, the registrant: load_lda's federal lobbying firm with
             the same LDA registrant id, else Graph.org (a same-name committee, firm or organization, or a new
             organization). On a lobbyist's report, the lobbyist: the node load_lda uses for a lobbyist with the
             same name key (its 'federal lobbyist' person, or the state lobbyist it folded that name into);
             anyone else gets a person node of their own, 'lda|LAST|FIRST', never merged by name alone into a
             same-name donor or official.
  dst        the member: 'fec:<FEC id>', or the state candidate load_fec joined that FEC id to. Members are the
             FEC ids staged in the members table (incumbents in an FEC cycle 2020-2026, plus the senators).
  amount     the item's amount, on the edge of the member the honoree text names first; when one item honors
             several California members, the others' edges carry None and their note says whose edge holds the
             amount, so adding up edges counts each item once (as load_fppc does with a case's penalty)
  date       the item's date (else the end of the half-year the report covers)
  category   Honorary expense, Meeting expense, Presidential library expense or Presidential inaugural committee
  note       "paid <payee> (<type>) honoring <honoree as written>"
  filing_id  the report on lda.gov (its filing_document_url)
Only honorees named by first and last name are loaded (see stage_ld203.Matcher). Looser matches are staged but
loaded only with loose=True: a first initial ('initial', "Rep. J. Chu") or a bare last name after a title
('last-only', "Speaker Pelosi", "Representatives Aguilar, Carbajal, Cardenas"). Honorees that are a member's
staff ("Chief of Staff to Rep. Judy Chu") are staged as 'staff' and never loaded.

The money goes to the payee (an event, charity, foundation or institution), not to the member. FECA contributions on the same reports are left out; the FEC data has them. Each edge is a lead to read on
the filing, not proof of a relationship.

Run after load_fec (member nodes) and load_lda (firms and federal lobbyists).

    python -m influence.load_ld203 ld203.duckdb --check graph.db    # what the loader would add to an existing graph
"""
import re
import sys
from collections import Counter, defaultdict

import duckdb

from .normalize import clean_date, org_key, person_key

S = "ld203"
TYPE_LABEL = {"he": "Honorary expense", "me": "Meeting expense", "ple": "Presidential library expense",
              "pic": "Presidential inaugural committee"}
# Project rule for anything featured (leads, top lists): chambers of commerce and the Bollinger Government
# Affairs lobbying firm are left out, and lines that name Anthropic (which makes Claude) are labeled.
LEAVE_OUT = re.compile(r"\bCHAMBERS?\b|CHAMBER ?PAC|CALCHAMBER|CALASIAN|SACASIAN|\bBOLLINGER\b", re.I)
DISCLOSE = re.compile(r"\bANTHROPIC\b", re.I)
# a payee that is a campaign committee ('RAUL RUIZ FOR CONGRESS'): likely a campaign contribution filed as an
# honorary expense, which the FEC data may already hold. Loaded like the rest; counted in the log.
CAMPAIGN = re.compile(r"\bFOR (CONGRESS|SENATE|U\.? ?S\.? SENATE)\b|\bVICTORY FUND\b", re.I)


def tidy(s, n=300):
    """One line: line breaks become '; ', spaces collapse, long text is cut."""
    s = re.sub(r"\s*[\r\n]+\s*", "; ", (s or "").strip())
    s = re.sub(r"\s+", " ", s)
    return s if len(s) <= n else s[: n - 3].rstrip() + "..."


def member_nodes(g, con):
    """person id -> member node; FEC id -> how it was found; FEC ids with no node in this graph."""
    rows = con.execute("SELECT cand_id, person, fec_name, node_kind, node_norm FROM members").fetchall()
    node, how, pending = {}, {}, {}
    for cid, person, fname, kind, norm in rows:
        e = g.ids.get(("candidate", f"fec:{cid}"))
        if e:
            node[cid], how[cid] = e, "own FEC node"
            continue
        e = g.ids.get((kind, norm)) if norm else None    # entity keys are stable from build to build
        if e:
            node[cid], how[cid] = e, "joined state candidate"
            continue
        pending[(fname or "").strip()] = cid
    if pending:   # load_fec writes the FEC name as an alias of the state candidate it joins an FEC id to
        for (e, raw, src) in g.alias:
            if src == "fec" and raw in pending and g.kind_of(e) == "candidate":
                node.setdefault(pending[raw], e)
                how.setdefault(pending[raw], "joined state candidate (alias)")
    people = defaultdict(list)
    for cid, person, *_ in rows:
        people[person].append(cid)
    out = {}
    for person, cids in people.items():
        cids.sort(key=lambda c: c != person)             # the person's leading FEC id first
        e = next((node[c] for c in cids if c in node), None)
        if e:
            out[person] = e
    return out, how, sorted(c for c, *_ in rows if c not in node)


def load_ld203(g, path, log=print, loose=False):
    con = duckdb.connect(path, read_only=True)
    first_new = len(g.rows) + 1          # entities made from here on are new to the graph
    members, how, missing = member_nodes(g, con)
    names = dict(con.execute("SELECT person, any_value(fec_name) FROM members GROUP BY 1").fetchall())

    # load_lda's lobbyists: their name keys, and its index of state registered lobbyists (built the same way)
    lda_names = {k: (lw, f) for k, lw, f in con.execute("SELECT key, last_word, first FROM lda_names").fetchall()}
    state_lob = defaultdict(set)
    if lda_names:
        for r in g.rows:
            if r and r[1] == "person" and r[7] == "registered lobbyist":
                last, first = (r[3].split("|") + ["", ""])[:2]
                if last:
                    state_lob[(last.split()[-1], first)].add(r[0])

    payer_of = {}

    def payer(ftype, rid, rname, rcity, rstate, lfirst, llast):
        if ftype == "lobbyist" and (llast or "").strip():
            key = person_key(llast, lfirst, None)            # 'LAST|FIRST|', the key load_lda gives federal lobbyists
            if key in payer_of:
                return payer_of[key]
            e = None
            if key in lda_names:                              # a lobbyist load_lda added: the node it used
                c = state_lob.get(lda_names[key], set())
                e = next(iter(c)) if len(c) == 1 else g.ids.get(("person", key))
            else:
                e0 = g.ids.get(("person", key))
                if e0 and g.rows[e0 - 1][7] == "federal lobbyist":
                    e = e0
            if e is None:
                e = g.entity("person", "lda|" + key.rstrip("|"), f"{lfirst} {llast}".strip(), None, None,
                             detail=f"federal lobbyist, {rname} (LD-203 reports)" if rname else "federal lobbyist",
                             source=S)
            payer_of[key] = e
            return e
        if not (rname or "").strip():
            return None
        key = ("registrant", rid or org_key(rname))
        if key not in payer_of:
            e = g.ids.get(("firm", f"lda:{rid}")) if rid else None   # load_lda's firm for this registrant
            payer_of[key] = e or g.org(rname, (rcity or "").upper() or None, rstate, S)
        return payer_of[key]

    hows = ("name", "initial", "last-only") if loose else ("name",)
    rows = con.execute(f"""
        SELECT h.person, i.item_id, i.type, i.payee, i.honoree, i.amount, i.date, r.filer_type, r.registrant_id,
               r.registrant, r.registrant_city, r.registrant_state, r.lobbyist_first, r.lobbyist_last, r.url,
               r.period_end
        FROM honors h JOIN items i USING (item_id) JOIN reports r USING (uuid)
        WHERE r.current AND h.how IN ({",".join("?" * len(hows))})
        ORDER BY r.posted DESC, i.item_id""", list(hows)).fetchall()   # newest first: a lobbyist's node names their latest firm
    left_out = con.execute("""SELECT count(DISTINCT h.item_id) FROM honors h JOIN items i USING (item_id)
                              JOIN reports r USING (uuid) WHERE r.current AND h.how IN ('initial', 'last-only')
                              AND h.item_id NOT IN (SELECT item_id FROM honors WHERE how = 'name')""").fetchone()[0]

    lasts = dict(con.execute("SELECT person, any_value(last) FROM members GROUP BY 1").fetchall())
    items = {}             # item id -> [payer, members, amount, type]
    no_node = Counter()
    to_campaign = set()
    n = 0
    by_item = defaultdict(list)          # item id -> its rows, in query order
    for r in rows:
        if not members.get(r[0]):
            no_node[r[0]] += 1
            continue
        by_item[r[1]].append(r)

    def named_at(r):
        """Where the honoree text first names this member (by last name), to find the member named first."""
        i = (r[4] or "").upper().find((lasts.get(r[0]) or "").upper().split(" ")[-1] or "\0")
        return i if i >= 0 else 1 << 30

    for iid, rs in by_item.items():
        rs = sorted(rs, key=named_at)
        first = members[rs[0][0]]
        shared = len({members[r[0]] for r in rs}) > 1
        for k, (person, iid, typ, payee, honoree, amt, date, ftype, rid, rname, rcity, rstate, lfirst, llast, url,
                pend) in enumerate(rs):
            dst = members[person]
            src = payer(ftype, rid, rname, rcity, rstate, lfirst, llast)
            if not src:
                continue
            label = TYPE_LABEL.get(typ, typ)
            note = f"paid {tidy(payee, 150) or 'an unnamed payee'} ({label.lower()}) honoring {tidy(honoree)}"
            a = amt
            if shared and dst != first:
                a = None
                note += (f"; the ${amt or 0:,.0f} is counted once, on the link to "
                         f"{g.name_of(first) or names.get(rs[0][0])}")
            g.edge(src, dst, "honored", a, clean_date(date) or pend, label, note, S, url)
            it = items.setdefault(iid, [src, set(), amt or 0.0, typ])
            it[1].add(dst)
            n += 1
            if CAMPAIGN.search(payee or ""):
                to_campaign.add(iid)

    payers = {v for v in payer_of.values() if v}
    used = {it[0] for it in items.values()}
    known = {p for p in used if p < first_new}
    lob = {p for p in used if g.kind_of(p) == "person"}
    by_type = Counter(it[3] for it in items.values())
    dollars = sum(it[2] for it in items.values())
    log(f"  LD-203 honors of California members of Congress: {len(items):,} items, ${dollars:,.0f} "
        f"(each item counted once), {n:,} edges to {len({d for it in items.values() for d in it[1]}):,} members")
    log("    by type: " + ", ".join(f"{TYPE_LABEL[t]} {c:,}" for t, c in by_type.most_common()))
    log(f"    payers: {len(used):,} ({len(known):,} already in the graph, {len(used) - len(known):,} new; "
        f"{len(lob):,} lobbyists, {len(used) - len(lob):,} organizations)")
    if to_campaign:
        log(f"    {len(to_campaign)} items (${sum(items[i][2] for i in to_campaign):,.0f}) were paid to a campaign "
            f"committee ('... FOR CONGRESS'): likely campaign contributions filed as honorary expenses")
    joined = Counter(how.values())
    log(f"    member FEC ids: {len(how)} with a node ({', '.join(f'{k} {v}' for k, v in joined.items())}); "
        f"without one: {', '.join(missing) or 'none'}")
    if no_node:
        log(f"    items left out, member not in this graph: {sum(no_node.values())} "
            f"({', '.join(names.get(p, p) for p in no_node)})")
    if not loose:
        log(f"    {left_out:,} more items name a member only by initial or bare last name "
            f"(honors.how 'initial' or 'last-only'): not loaded; loose=True loads them")
    con.close()
    return {"items": items, "payers": payers, "first_new": first_new, "members": members, "how": how,
            "missing": missing}


# ---------------------------------------------------------------- --check

def graph_entities(graph_path, scratch):
    """A Graph holding every entity of an existing graph.db, keyed as the builder keys them, with the org aliases
    and load_fec candidate aliases the loaders before this one would have registered. Nothing is written to
    graph.db; edges stay in memory."""
    import sqlite3
    from .build_graph import Graph

    class Scratch(Graph):
        def flush(self):
            pass

    g = Scratch(scratch)
    db = sqlite3.connect(f"file:{graph_path}?mode=ro", uri=True)
    top = db.execute("SELECT MAX(id) FROM entities").fetchone()[0] or 0
    g.rows = [None] * top
    for eid, kind, name, norm, city, state, ext, detail in db.execute(
            "SELECT id, kind, name, norm, city, state, ext_id, detail FROM entities"):
        g.ids[(kind, norm)] = eid
        g.rows[eid - 1] = [eid, kind, name, norm, city, state, ext, detail]
    for kind in ("committee", "firm"):
        for r in g.rows:
            if r and r[1] == kind and r[2]:
                g.org_alias.setdefault(org_key(r[2]), r[0])
    for e, raw in db.execute("""SELECT a.entity_id, a.raw_name FROM aliases a JOIN entities e ON e.id = a.entity_id
                                WHERE a.source = 'fec' AND e.kind = 'candidate'"""):
        g.alias[(e, raw, "fec")] += 1
    db.close()
    return g


def check(path, graph_path, log=print, top=15):
    import os
    import tempfile
    scratch = os.path.join(tempfile.gettempdir(), f"ld203_check_{os.getpid()}.db")
    g = graph_entities(graph_path, scratch)
    log(f"graph: {sum(1 for r in g.rows if r):,} entities from {graph_path} (read only)")
    res = load_ld203(g, path, log)
    items, first_new = res["items"], res["first_new"]

    def label(e):
        r = g.rows[e - 1]
        tag = "[Anthropic] " if DISCLOSE.search(r[2] or "") else ""
        return f"{tag}{r[2]} ({r[1]}{', new' if e >= first_new else ''})"

    per_member = defaultdict(lambda: [0, 0.0, set()])
    for src, dsts, amt, typ in items.values():
        for d in dsts:
            per_member[d][0] += 1
            per_member[d][1] += amt
            per_member[d][2].add(src)
    log(f"\nmembers honored most (items; dollars; payers):")
    for d, (c, a, p) in sorted(per_member.items(), key=lambda kv: (-kv[1][0], -kv[1][1]))[:top]:
        log(f"  {c:>5,}  ${a:>12,.0f}  {len(p):>4} payers  {g.rows[d - 1][2]}")
    per_payer = defaultdict(lambda: [0, 0.0, set()])
    for src, dsts, amt, typ in items.values():
        per_payer[src][0] += 1
        per_payer[src][1] += amt
        per_payer[src][2] |= dsts
    shown = [(s, v) for s, v in sorted(per_payer.items(), key=lambda kv: -kv[1][1])
             if not LEAVE_OUT.search(g.rows[s - 1][2] or "")]
    log(f"\nbiggest payers by dollars (each item once; chambers of commerce and Bollinger left out by project rule):")
    for s, (c, a, m) in shown[:top]:
        log(f"  ${a:>12,.0f}  {c:>4} items  {len(m):>3} members  {label(s)}")
    edges = [e for e in g.edges if e[2] == "honored"]
    log(f"\nexample edges ({len(edges):,} in all): the biggest honorary expense, meeting expense and lobbyist's payment,"
        f" preferring items that honor one California member")
    shared = Counter((e[0], e[3], e[4], e[6], e[8]) for e in edges)     # >1: one item that honors several members
    order = sorted(edges, key=lambda e: (shared[(e[0], e[3], e[4], e[6], e[8])] > 1, -(e[3] or 0)))
    seen = set()
    for want in (lambda e: e[5] == "Honorary expense", lambda e: e[5] == "Meeting expense",
                 lambda e: g.kind_of(e[0]) == "person"):
        e = next((e for e in order if want(e) and e[0] not in seen and e[1] not in seen
                  and not LEAVE_OUT.search(f"{g.rows[e[0] - 1][2]} {e[6]}") and not CAMPAIGN.search(e[6])), None)
        if not e:
            continue
        seen |= {e[0], e[1]}
        tag = "[Anthropic] " if DISCLOSE.search(f"{g.rows[e[0] - 1][2]} {e[6]}") else ""
        log(f"  {tag}{g.rows[e[0] - 1][2]} -> {g.rows[e[1] - 1][2]} ({g.rows[e[1] - 1][3]}): ${e[3] or 0:,.0f} on {e[4]}"
            f" [{e[5]}] {e[6]} <{e[8]}>")
    os.remove(scratch)
    return res


if __name__ == "__main__":
    a = sys.argv[1:]
    if a and "--check" in a:
        check(a[0], a[a.index("--check") + 1])
    else:
        raise SystemExit(__doc__)
