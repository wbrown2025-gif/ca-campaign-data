"""Slate mailer organizations (stage with influence.stage_slate) into the graph.

A slate mailer organization sells places on mailers that look like voter guides; candidates, ballot measure
campaigns and others pay to be listed. Edges added:

  paid  payer -> slate organization, category "Slate mailer placement": what was paid for a listing, as the
        organization reported it (Form 401 Schedule A, Form 498), only where the graph does not have the money yet:
          the payer's own report has the payment to this organization (covered, direct)   nothing is added
          its report has the money as a payment to a consultant or to another slate
            (covered, other), or it files reports but no matching payment was found       an edge without amount;
                                                                                          the note gives the amount
          the payer's reports are not in the data, or none covers the date yet           the amount
          a line the organization reported twice (repeat)                                nothing
        Refunds, loans and transfers the organization received (kind 'other') come in the same way, without the
        category.
        A match found in city filings counts only when that city's filings are in the graph, so this runs after
        load_calaccess, load_local, load_cities and load_irs527. Before an amount is added, the organization's
        incoming edges from other sources are searched for the same payment (same cents, within 45 days, the same
        payer or a shared name word): four organizations also report as IRS political organizations, and payers'
        names in other filings differ. A payment found there gets no amount either.
  paid  slate organization -> payee: the organization's own spending (Schedule B), dated with the statement's end
        date (Schedule B lines carry none); left out for an organization whose spending the graph already has from
        another source (IRS political organization reports).
  slate_support / slate_oppose  slate organization -> candidate or measure: who and what it listed, paid (the note
        names who paid and how much) or not (Schedule D). Candidates for state office found in the graph, local
        candidates whose own committee paid for the listing, and statewide propositions. listings=False leaves them
        out (export_full and the explorer need the two types added to show them).
"""
import re
from collections import Counter, defaultdict
from datetime import date

import duckdb

from .load_calaccess import giver_words
from .normalize import LAST_YEAR

S = "calaccess:slate"
PLACEMENT = "Slate mailer placement"
STATE_OFFICES = {"ASM", "SEN", "GOV", "LTG", "SOS", "CON", "TRE", "ATT", "SUP", "BOE", "INS"}
LISTED = {"S": "slate_support", "O": "slate_oppose"}


def usd(x):
    return f"-${-x:,.0f}" if x < 0 else f"${x:,.0f}"


def mdy(d):
    return f"{d.month}/{d.day}/{d.year}" if d else ""


def ok_date(d):
    return d if d and 2000 <= d.year <= LAST_YEAR else None


def base_name(name, agent):
    """The payer without the agent named after it ('Dahle for Governor 2022, Landslide Communications as agent')."""
    if not agent or "," not in (name or ""):
        return name
    a = re.sub(r"[^A-Z0-9]", "", agent.upper())
    parts = [p for p in name.split(",") if re.sub(r"[^A-Z0-9]", "", p.upper()) != a]
    return ",".join(parts).strip(" ,") or name


def listing_text(r):
    """'yes on Prop 22', 'Jane Doe (State Assembly 20)', 'no on Measure L'."""
    if r["target_kind"] == "candidate":
        office = r["office"] or ""
        if office and r["dist_no"] and r["dist_no"].strip("0 "):
            office = f"{office} {r['dist_no'].lstrip('0')}"
        t = f"{r['target']} ({office})" if office else r["target"]
        return f"against {t}" if r["sup_opp"] == "O" else t
    if r["target_kind"] == "measure":
        t = f"Prop {r['prop']}" if r["prop"] else (r["target"] or "a measure")[:60]
        return {"S": f"yes on {t}", "O": f"no on {t}"}.get(r["sup_opp"], t)
    return None


def load_slate(g, path, log=print, listings=True):
    con = duckdb.connect(path, read_only=True)
    if not hasattr(g, "officials"):
        from .load_calaccess import Officials
        g.officials = Officials()

    # sources already in the graph: a payment matched in a city's filings is there only if that city is loaded
    have = {s for (s,) in g.db.execute("SELECT DISTINCT source FROM edges")} | {e[7] for e in g.edges}

    def loaded(src):
        base = "calaccess" if (src or "").startswith("calaccess") else (src or "")
        return bool(base) and any(h == base or (h or "").startswith(base + ":") for h in have)

    # ---- slate organizations ----
    slate = {}
    for fid, name, city, st in con.execute("SELECT filer_id, name, city, st FROM orgs ORDER BY filer_id").fetchall():
        e = g.ids.get(("committee", fid))
        if e is None:
            e = g.entity("committee", fid, name, city, st, ext_id=fid, source=S)
        g.set_detail(e, "Slate mailer organization")
        slate[fid] = e
    names = dict(con.execute("SELECT filer_id, name FROM names WHERE name IS NOT NULL").fetchall())

    # Money of these organizations the graph has from elsewhere. Some also report to the IRS as political
    # organizations (irs527) and list the same receipts and spending there; Los Angeles lists a committee's
    # payments under a city id, so its payment may sit on another node of the same name. A receipt that would be
    # added with its amount is added without one when such an edge has the same amount, lies within 45 days and
    # comes from the payer or from a node whose name shares a word with the payer's.
    consulted = {x for (x,) in con.execute("SELECT DISTINCT source FROM payer_lines").fetchall()}

    def elsewhere(src):
        src = src or ""
        return src != S and not src.startswith("calaccess") and src.split(":")[0] not in consulted

    snodes = set(slate.values())
    ids_of = defaultdict(set)
    for a, b in g.remap.items():
        if b in snodes:
            ids_of[b].add(a)
    in_edges = defaultdict(list)    # slate node -> [cents, date, source, payer node] already in the graph
    other_out = Counter()           # slate node -> its payments in the graph from elsewhere
    for node in sorted(snodes):
        q = ",".join(str(i) for i in [node] + sorted(ids_of[node]))
        for src, amt, d, so in g.db.execute(f"""SELECT src, amount, date, source FROM edges WHERE dst IN ({q})
                                               AND type IN ('gave', 'paid', 'fed_gave') AND amount > 0""").fetchall():
            if so != S:
                in_edges[node].append([round(amt * 100), d, so, g.remap.get(src, src)])
        for (so,) in g.db.execute(f"SELECT source FROM edges WHERE src IN ({q}) AND type = 'paid'").fetchall():
            if elsewhere(so):
                other_out[node] += 1
    back = {i: n for n in snodes for i in [n] + sorted(ids_of[n])}
    for e in g.edges:
        if e[2] in ("gave", "paid", "fed_gave") and e[7] != S:
            if e[1] in back and (e[3] or 0) > 0:
                in_edges[back[e[1]]].append([round(e[3] * 100), e[4], e[7], g.remap.get(e[0], e[0])])
            if e[0] in back and e[2] == "paid" and elsewhere(e[7]):
                other_out[back[e[0]]] += 1

    def take(node, payer, name, amt, d, same_only=False):
        """Claim an edge already in the graph for this receipt; its source, or None."""
        c = round(amt * 100)
        words = None if same_only else giver_words(name or "")
        for i, (c2, d2, so, p2) in enumerate(in_edges.get(node, ())):
            if c2 != c or not d or not d2 or abs((d - date.fromisoformat(d2[:10])).days) > 45:
                continue
            if p2 == payer or (words and words & giver_words(g.name_of(p2) or "")):
                return in_edges[node].pop(i)[2]
        return None

    def payer_node(r):
        last = base_name(r["payer_last"], r["agent"])
        first, city, st = r["payer_first"], r["payer_city"], r["payer_st"]
        if (r["payer_key"] or "").startswith("agent:"):      # a consultant named as the payer
            return g.org(" ".join(x for x in (first, last) if x), city, st, S)
        cid = r["payer_cmte_id"]
        if cid:
            e = g.ids.get(("committee", cid))
            if e is None:
                nm = names.get(cid) or " ".join(x for x in (first, last) if x)
                e = g.entity("committee", cid, nm, city, st, ext_id=cid, source=S)
            return e
        if r["payer_fec"] and ("committee", f"fec:{r['payer_fec']}") in g.ids:
            return g.ids[("committee", f"fec:{r['payer_fec']}")]
        if not (last or "").strip():
            return None
        is_org = r["entity_cd"] != "IND" or not (first or "").strip()
        return g.party(last, first, city, st, is_org, S)

    cols = [d[0] for d in con.execute("SELECT * FROM received LIMIT 0").description]
    rows = [dict(zip(cols, x)) for x in con.execute("""SELECT * FROM received
            ORDER BY slate_id, date, filing_id, line_item""").fetchall()]

    # ---- payments for listings ----
    for r in rows:      # receipts the graph has from the payer's own report keep their edge from being claimed
        if r["status"] == "covered" and r["route"] == "direct" and (r["amount"] or 0) > 0 and r["payer_cmte_id"]:
            p = g.ids.get(("committee", r["payer_cmte_id"]))
            if p and r["slate_id"] in slate:
                take(slate[r["slate_id"]], g.remap.get(p, p), None, r["via_amount"] or r["amount"],
                     r["via_date"] or r["date"], same_only=True)
    groups = defaultdict(list)     # (payer, slate, date, filing, with amount?, found elsewhere) -> rows
    seen_rows = Counter()
    for r in rows:
        st_ = r["status"]
        if st_ == "repeat" or not r["amount"]:
            continue
        counted = st_ == "covered" and loaded(r["via_source"])
        if counted and r["route"] == "direct":
            seen_rows["already in the graph"] += 1
            continue
        p = payer_node(r)
        s = slate.get(r["slate_id"])
        if not p or not s:
            continue
        with_amount = st_ in ("no_own_reports", "not_yet_reported") or (st_ == "covered" and not counted)
        if with_amount and r["amount"] > 0:
            r["_elsewhere"] = take(s, p, base_name(r["payer_name"], r["agent"]), r["amount"], r["date"])
            if r["_elsewhere"]:
                with_amount = False
        if not with_amount and r["amount"] < 0:
            continue
        r["_payer"] = p
        groups[(p, s, r["date"], r["filing_id"], with_amount, r.get("_elsewhere"))].append(r)
        seen_rows["added with amount" if with_amount else "added without amount"] += 1
    n_amt = n_rel = 0
    tot = 0.0
    for (p, s, d, filing, with_amount, other), rs in groups.items():
        amt = round(sum(r["amount"] for r in rs), 2)
        what = [t for t in dict.fromkeys(listing_text(r) for r in rs) if t]
        note = ("for " + "; ".join(what[:6]) + (f" and {len(what) - 6} more" if len(what) > 6 else "")) if what else \
            "payment to a slate mailer organization"
        if not with_amount:
            r0 = rs[0]
            if other:
                label = {"irs527": "the organization's IRS political organization reports",
                         "la:ethics": "Los Angeles filings", "sf:ethics": "San Francisco filings"}.get(other, other)
                note += f"; {usd(amt)} reported by the slate organization, in the graph already from {label}"
            elif r0["status"] == "covered":
                via = r0["via_payee"] or "another payee"
                note += f"; {usd(amt)} reported by the slate organization, counted in the graph as the payer's " \
                        f"payment to {via}"
            else:
                note += f"; {usd(amt)} reported by the slate organization, not found in the payer's own reports " \
                        f"(perhaps paid through a consultant)"
        if (rs[0]["payer_key"] or "").startswith("agent:"):
            note += "; paid by a consultant for its clients"
        other = all(r["kind"] == "other" for r in rs)
        if other:
            note = "; ".join(dict.fromkeys(r["descr"] for r in rs if r["descr"])) or "receipt listing no candidate"
        g.edge(p, s, "paid", amt if with_amount else None, str(ok_date(d)) if ok_date(d) else None,
               None if other else PLACEMENT, note[:400], S, filing, len(rs))
        if with_amount:
            n_amt += 1
            tot += amt
        else:
            n_rel += 1
    log(f"  slate placements: {n_amt:,} payments ${tot:,.0f} added, {n_rel:,} without amount (money already in the "
        f"graph or not found in the payer's reports); rows: " +
        ", ".join(f"{k} {v:,}" for k, v in seen_rows.most_common()))

    # ---- the organizations' own spending (Schedule B) ----
    n = 0
    tot = 0.0
    skipped = set()
    for fid, last, first, city, st, amt, end, descr, filing in con.execute("""
            SELECT slate_id, payee_last, payee_first, payee_city, payee_st, amount, period_end, descr, filing_id
            FROM paid WHERE form = 'F401B' AND amount IS NOT NULL AND amount <> 0
            ORDER BY slate_id, period_end, filing_id, line_item""").fetchall():
        s = slate.get(fid)
        if not s or not (last or "").strip():
            continue
        if other_out.get(s):     # its spending is in the graph already (IRS political organization reports)
            skipped.add(fid)
            continue
        p = g.party(last, first, city, st, not (first or "").strip(), S)
        note = f"{descr}; " if descr else ""
        g.edge(s, p, "paid", amt, str(ok_date(end)) if ok_date(end) else None, None,
               f"{note}slate mailer organization's payment, reported for the period ending {mdy(end)}"[:400], S, filing)
        n += 1
        tot += amt
    log(f"  slate organizations' own payments: {n:,} ${tot:,.0f}" + (
        f"; left out for {len(skipped)} whose spending the graph has from other reports" if skipped else ""))

    if not listings:
        con.close()
        return

    # ---- what each organization listed ----
    meas = defaultdict(list)
    for r in g.rows:
        if r[1] == "measure":
            m = re.match(r"^(\d{4})\|0*(\d{1,2})\|", r[3] or "")
            if m:
                meas[(int(m.group(1)), int(m.group(2)))].append(r[0])
    ie_in = Counter(d for t in ("ie_support", "ie_oppose") for _, d in g.edges_of(t))
    best_measure = {k: max(v, key=lambda e: (ie_in[e], -e)) for k, v in meas.items()}
    controls = defaultdict(set)
    for c, m in g.edges_of("controls"):
        controls[m].add(c)
    split = g.officials.split

    def target_node(r, payer):
        if r["target_kind"] == "measure":
            return best_measure.get((r["prop_year"], r["prop"])) if r["prop"] and r["prop_year"] else None
        if r["target_kind"] != "candidate" or not r["target"]:
            return None
        # the candidate who controls the paying committee, when the names agree; else a state candidate by name
        f, l = split(r["target"])
        for c in sorted(controls.get(payer, ())) if payer else ():
            if g.kind_of(c) == "candidate" and l and split(g.name_of(c) or "")[1] == l:
                return c
        if r["office_cd"] in STATE_OFFICES:
            return g.officials.find_candidate(g, r["target"])
        return None

    listed = defaultdict(lambda: {"n": 0, "date": None, "paid": defaultdict(float), "free": 0, "filing": None})
    for r in rows:
        if r["status"] == "repeat" or r["sup_opp"] not in LISTED:
            continue
        s = slate.get(r["slate_id"])
        payer = r.get("_payer") or (g.ids.get(("committee", r["payer_cmte_id"])) if r["payer_cmte_id"] else None)
        t = target_node(r, payer)
        if not s or not t:
            continue
        x = listed[(s, t, LISTED[r["sup_opp"]], r["elect"])]
        x["n"] += 1
        if r["date"] and (x["date"] is None or r["date"] < x["date"]):
            x["date"], x["filing"] = r["date"], r["filing_id"]
        x["paid"][base_name(r["payer_name"], r["agent"]) or "unnamed payer"] += r["amount"] or 0
    unpaid = [dict(zip([d[0] for d in con.description], x)) for x in con.execute("""
        SELECT u.*, CASE WHEN regexp_matches(coalesce(u.bal_num, ''), '^\\s*\\d{1,2}\\s*$')
                         THEN try_cast(trim(u.bal_num) AS INT) END AS prop
        FROM unpaid u ORDER BY slate_id, thru_date, filing_id, line_item""").fetchall()]
    for u in unpaid:
        so = (u["sup_opp"] or "").upper()[:1]
        if so not in LISTED:
            continue
        cand = " ".join(x for x in (u["cand_first"], u["cand_last"]) if x).strip()
        r = {"target_kind": "candidate" if cand else ("measure" if u["prop"] else None), "target": cand or None,
             "office_cd": u["office_cd"], "prop": u["prop"], "prop_year": u["elect"].year if u["elect"] else None}
        s = slate.get(u["slate_id"])
        t = target_node(r, None)
        if not s or not t:
            continue
        x = listed[(s, t, LISTED[so], u["elect"])]
        x["n"] += 1
        x["free"] += 1
        if x["date"] is None:
            x["date"], x["filing"] = u["thru_date"], u["filing_id"]
    n = Counter()
    for (s, t, typ, el), x in listed.items():
        parts = [f"{usd(a)} from {who}" for who, a in sorted(x["paid"].items(), key=lambda kv: -kv[1])[:4]]
        if len(x["paid"]) > 4:
            parts.append(f"{len(x['paid']) - 4} more payers")
        note = ("paid listing: " + "; ".join(parts)) if parts else "listed without payment (Form 401 Schedule D)"
        if parts and x["free"]:
            note += "; also listed without payment"
        g.edge(s, t, typ, None, str(ok_date(x["date"])) if ok_date(x["date"]) else None, None, note[:400], S,
               x["filing"], x["n"])
        n[typ] += 1
    log(f"  slate listings: {n['slate_support']:,} yes, {n['slate_oppose']:,} no")
    con.close()
