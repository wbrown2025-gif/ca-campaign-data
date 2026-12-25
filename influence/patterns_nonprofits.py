"""Leads from nonprofits' own IRS 990 returns (influence.nonprofits_bulk, PARSER 2).

  n5  money a nonprofit paid to section 527 political organizations, from its 990 Schedule C Part I-C
      ('paid_527' links), California groups and California committees first
  nl  deals with its own insiders (990 Schedule L, 'insider_deal' links) at a group that also took public money
      (state payments, grants and awards, budget earmarks) or behested payments, or paid for lobbying or campaigns
  nw  warning signs a group reported about itself: a significant diversion of assets, an excess benefit
      transaction, private foundation self-dealing outside the exceptions, an agreement to pay a government official,
      or political campaign activity by a charity or private foundation (which the law bars)
  nt  travel or entertainment for public officials reported on the 990 (Part IX line 15), beside the gifts to
      officials on record from the same group

    python -m influence.patterns_nonprofits graph.db OUT nonprofits_full.json

OUT must hold ids.txt.gz from influence.export_full. Writes OUT/patterns.{n5,nl,nw,nt}.json in the format of the
other finders. Chambers of commerce and one lobbying firm are left out by project rule; lines naming Anthropic
(which makes Claude) are labeled.
"""
import json
import os
import re
import sqlite3
import sys
import time
from collections import defaultdict

from .patterns import row_ids
from .patterns_awards import nice

LEAVE_OUT = re.compile(r"\bCHAMBERS?\b|CHAMBER ?PAC|CALCHAMBER|CALASIAN|SACASIAN|\bBOLLINGER\b", re.I)
DISCLOSE = re.compile(r"\bANTHROPIC\b", re.I)     # Anthropic makes Claude: such lines are labeled
PUBLIC = (("state_paid", "state payments"), ("awarded", "government grants and awards"),
          ("earmarked", "state budget earmarks"), ("behested", "behested payments"))
POLITICS = (("gave", "campaign gifts"), ("hired", "lobbying fees"), ("ie_support", "outside campaign spending"),
            ("ie_oppose", "outside campaign spending"), ("paid_527", "payments to political organizations"))
TOP = 40
KEEP = 12
T0 = time.time()


def log(*a):
    print(f"{time.time() - T0:6.0f}s", *a, flush=True)


def usd(x):
    return f"${round(x):,}"


def chunks(xs, n=900):
    xs = list(xs)
    for i in range(0, len(xs), n):
        yield xs[i:i + n]


def year_of(rec, date=None):
    return rec.get("year") or (date or "")[:4] or "latest"


def short_kind(rec):
    k = (rec.get("kind") or "nonprofit").replace("trade association or chamber", "trade association")
    return re.sub(r"^501\(c\)\(\d+\) ", "", k) if rec.get("subsection") else k


def pp_url(rec, fid=None):
    ein, oid = rec.get("ein"), fid or rec.get("object_id")
    if ein and oid and re.fullmatch(r"\d{13,20}", str(oid)):
        return f"https://projects.propublica.org/nonprofits/organizations/{ein}/{oid}/full"
    return f"https://projects.propublica.org/nonprofits/organizations/{ein}" if ein else None


class Book:
    def __init__(self):
        self.P = defaultdict(lambda: [0, 0.0, []])
        self.top = []

    def put(self, row, amt, when, text, fid, other):
        if row is None or LEAVE_OUT.search(text):      # also an insider or payee left out by project rule
            return
        s = self.P[row]
        s[0] += 1
        s[1] += amt
        s[2].append((amt, when or "", [text, fid, other, round(amt)]))

    def write(self, out, key, title, desc):
        lab = lambda t: ("[Anthropic] " + t) if DISCLOSE.search(t) and not t.startswith("[Anthropic]") else t
        self.top = [[r, a, lab(t)] for r, a, t in self.top if not LEAVE_OUT.search(t)]
        for s in self.P.values():
            s[2] = [(a, w, [lab(x[0])] + x[1:]) for a, w, x in s[2]]
        self.top.sort(key=lambda x: -x[1])
        doc = {"key": key, "title": title, "desc": desc, "top": self.top[:TOP],
               "p": {str(r): {"n": n, "a": round(a), "rows": [x[2] for x in sorted(rows, key=lambda y: (-y[0], str(y[1])))[:KEEP]]}
                     for r, (n, a, rows) in self.P.items()}}
        path = os.path.join(out, f"patterns.{key}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, ensure_ascii=False, separators=(",", ":"))
        log(f"wrote {path}: {len(self.P):,} names, {len(self.top):,} leads, {os.path.getsize(path) / 1e3:,.0f} KB")


def main(argv=None):
    graph, out, np_path = (argv or sys.argv[1:])[:3]
    R = row_ids(out)
    g = sqlite3.connect(f"file:{graph}?mode=ro", uri=True)
    recs = [r for r in json.load(open(np_path)) if r.get("parsed")]
    norm_id = dict((n, e) for e, n in g.execute("SELECT id, norm FROM entity_keys WHERE kind='org'"))
    node = {}
    for rec in recs:
        e = norm_id.get(rec.get("norm"))
        if e and e in R and not LEAVE_OUT.search(rec.get("name") or ""):
            node[e] = rec
    del norm_id
    by_oid = {str(rec["object_id"]): rec for rec in recs if rec.get("object_id") and not LEAVE_OUT.search(rec.get("name") or "")}

    def rec_of(e, fid):
        """The 990 record behind a link: by node, else by the return's id (a node matched by an alias)."""
        return node.get(e) or by_oid.get(str(fid or ""))
    log(f"{len(node):,} nonprofits in the map with a parsed 990")
    ent = {}

    def load_names(ids):
        want = [i for i in set(ids) if i not in ent]
        for ch in chunks(want):
            for e, k, nm, st in g.execute(f"SELECT id, kind, name, state FROM entities WHERE id IN ({','.join('?' * len(ch))})", ch):
                ent[e] = (k, nm, st)

    def nm(e):
        return nice(ent.get(e, (None, "?", None))[1])

    ins, outs = defaultdict(lambda: defaultdict(float)), defaultdict(lambda: defaultdict(float))
    tied = set()

    def load_ties(ids):
        ids = [i for i in set(ids) if i not in tied]
        tied.update(ids)
        for ch in chunks(ids):
            q = ",".join("?" * len(ch))
            for s, t, tot in g.execute(f"SELECT src, type, SUM(total) FROM links WHERE src IN ({q}) GROUP BY src, type", ch):
                outs[s][t] += tot or 0
            for d, t, tot in g.execute(f"SELECT dst, type, SUM(total) FROM links WHERE dst IN ({q}) GROUP BY dst, type", ch):
                ins[d][t] += tot or 0

    load_ties(node)
    load_names(node)

    def public(e):
        return sum(ins[e][t] for t, _ in PUBLIC)

    def politics(e):
        return sum(outs[e][t] for t, _ in POLITICS)

    def ties_text(e):
        bits = [f"{usd(ins[e][t])} in {w}" for t, w in PUBLIC if ins[e][t] >= 1000]
        pol = defaultdict(float)
        for t, w in POLITICS:
            pol[w] += outs[e][t]
        bits += [f"{usd(v)} in {w}" for w, v in pol.items() if v >= 1000]
        return "; ".join(bits)

    # ---------------------------------------------------------------- n5
    b = Book()
    rows = g.execute("SELECT src, dst, amount, date, note, filing_id FROM edges WHERE type = 'paid_527'").fetchall()
    load_names([x[1] for x in rows] + [x[0] for x in rows])
    load_ties({x[1] for x in rows} | {x[0] for x in rows if x[0] not in node})
    for src, dst, amt, dt, note, fid in rows:
        rec = rec_of(src, fid)
        if not rec or not amt or LEAVE_OUT.search(ent.get(dst, ("", "", ""))[1] or ""):
            continue
        dk, dname, dst_state = ent.get(dst, (None, "?", None))
        ca_cmte = dk == "committee" or outs[dst]["gave"] > 0 or outs[dst]["ie_support"] + outs[dst]["ie_oppose"] > 0
        ca = ca_cmte or (rec.get("state") == "CA") or dst_state == "CA"
        yr = year_of(rec, dt)
        url = pp_url(rec, fid)
        where = ""
        m = re.search(r"([A-Z][A-Z .'-]+, [A-Z]{2})$", note or "")
        if m:
            where = f" in {m.group(1).title()}"
        tag = " a committee active in California politics" if ca_cmte else ""
        b.put(R.get(src), amt, dt, f"Paid {usd(amt)} to political organization {nice(dname)}{where}{',' + tag if tag else ''} "
              f"(its {yr} IRS 990, Schedule C).", url, R.get(dst))
        b.put(R.get(dst), amt, dt, f"Got {usd(amt)} from {nm(src)}, a {short_kind(rec)}, as listed on that group's "
              f"{yr} IRS 990 Schedule C.", url, R.get(src))
        if ca and R.get(src) is not None:
            b.top.append([R[src], round(amt), f"{nm(src)} paid {usd(amt)} to {nice(dname)} ({yr})"])
    b.write(out, "n5", "Nonprofits paying political organizations",
            "Money nonprofits reported paying to section 527 political organizations (PACs, party and campaign "
            "committees, issue groups) on their IRS 990 Schedule C, from their own funds or by passing along "
            "contributions they collected. The giver's donors stay private, so this is one way money reaches "
            "campaigns without a donor's name on it. Social welfare groups, unions and trade groups may do this "
            "legally and pay tax on it; many of these payments also show up on the committee's own reports under "
            "the nonprofit's name. Charities may not do it at all.")

    # ---------------------------------------------------------------- nl
    b = Book()
    rows = g.execute("SELECT src, dst, amount, date, category, note, filing_id FROM edges WHERE type = 'insider_deal'").fetchall()
    by_org = defaultdict(list)
    for x in rows:
        if rec_of(x[0], x[6]):
            by_org[x[0]].append(x)
    load_names([x[1] for x in rows])
    load_names(by_org)
    load_ties([e for e in by_org if e not in node])
    for src, items in by_org.items():
        rec = rec_of(src, items[0][6])
        tot = sum(x[2] or 0 for x in items)
        pub, pol = public(src), politics(src)
        if tot < 25_000 or (pub < 50_000 and pol < 25_000):
            continue
        big = max(items, key=lambda x: x[2] or 0)
        kind = (big[4] or "").replace("990 Schedule L ", "")
        share = tot / rec["expenses"] if rec.get("expenses") else None
        yr = year_of(rec, big[3])
        url = pp_url(rec, big[6])
        ties = ties_text(src)
        txt = (f"Reported {usd(tot)} in {len(items)} deal{'s' if len(items) > 1 else ''} with its own insiders on its {yr} "
               f"IRS 990 Schedule L{f', equal to {share:.0%} of its spending' if share and share >= 0.01 else ''}. Largest: "
               f"{nm(big[1])}, {kind} worth {usd(big[2] or 0)}{f' ({big[5][:160]})' if big[5] else ''}. "
               f"It also had {ties}.")
        b.put(R.get(src), tot, big[3], txt, url, R.get(big[1]))
        for x in items:
            b.put(R.get(x[1]), x[2] or 0, x[3], f"{(x[4] or '').replace('990 Schedule L ', '').capitalize()} with {nm(src)} worth "
                  f"{usd(x[2] or 0)}{f' ({x[5][:160]})' if x[5] else ''}, on that group's {yr} IRS 990 Schedule L. "
                  f"{nm(src)} had {ties}.", url, R.get(src))
        if R.get(src) is not None:
            score = min(tot, max(pub, pol)) * (1 + min(share or 0, 1) * 4)
            b.top.append([R[src], round(score), f"{nm(src)}: {usd(tot)} in insider deals; {ties}"])
    b.write(out, "nl", "Nonprofit insider deals beside public or political money",
            "Nonprofits that reported business deals, loans or grants with their own officers, directors, key "
            "employees, big donors, their relatives or their companies (IRS 990 Schedule L), and that also took "
            "state payments, government grants, budget earmarks or behested payments, or paid for lobbying or "
            "campaigns. These deals are legal and often ordinary, such as a board member's firm paid market rates or "
            "a relative hired as staff; the IRS asks so that the public can judge conflicts of interest. Ranked by "
            "the smaller of the insider deals and the public or political money, weighted by how large the deals are "
            "next to the group's spending.")

    # ---------------------------------------------------------------- nw
    b = Book()
    FLAGS = {"diversion": "a significant diversion of its assets (theft, embezzlement or misuse)",
             "excess_benefit": "an excess benefit transaction, an insider getting more than fair value from it",
             "excess_benefit_py": "an excess benefit transaction from an earlier year that came to light",
             "pf_self_dealing": "self-dealing between the private foundation and an insider that met no exception",
             "pay_official": "an agreement to pay money or property to a government official",
             "campaign": "political campaign activity for or against candidates, which charities may not do",
             "political_100": "more than $100 spent for political purposes by a private foundation"}
    for e, rec in node.items():
        fl = rec.get("flags") or {}
        charity = rec.get("subsection") == 3 or rec.get("private_foundation")
        hits = [k for k in FLAGS if fl.get(k) and (k not in ("campaign", "political_100") or charity)]
        if not hits:
            continue
        pub, pol = public(e), politics(e)
        if rec.get("state") != "CA" and pub + pol < 10_000:
            continue
        yr = year_of(rec)
        url = pp_url(rec)
        ties = ties_text(e)
        words = (rec.get("notes") or {}).get("diversion") if "diversion" in hits else None
        txt = (f"Answered yes on its {yr} IRS 990 to {'; and to '.join(FLAGS[k] for k in hits)}."
               + (f" In its own words: \u201c{words[:320]}{'...' if len(words) > 320 else ''}\u201d" if words else "")
               + (f" It also had {ties}." if ties else ""))
        amt = max(pub + pol, rec.get("revenue") or 0)
        b.put(R.get(e), amt, rec.get("period_end"), txt, url, None)
        if R.get(e) is not None:
            serious = 2 if {"diversion", "excess_benefit", "pf_self_dealing", "pay_official"} & set(hits) else 1
            b.top.append([R[e], round((pub + pol + 1) * serious), f"{nm(e)}: {', '.join(k.replace('_', ' ') for k in hits)}"])
    b.write(out, "nw", "Warning signs nonprofits reported about themselves",
            "Yes answers on a group's own IRS 990: a significant diversion of assets, an excess benefit transaction, "
            "private foundation self-dealing outside the exceptions, an agreement to pay a government official, or "
            "political campaign activity by a charity or private foundation. California groups, and others with "
            "public money or political spending here. A diversion is usually a theft by an employee or vendor that "
            "the group found and reported itself, often with an insurance claim or a police report; a yes to "
            "campaign activity is sometimes a checkbox error fixed on an amended return. Read the return's Schedule "
            "O and Schedule L before relying on any of these.")

    # ---------------------------------------------------------------- nt
    b = Book()
    cands = {e: rec for e, rec in node.items() if (rec.get("officials_travel") or 0) >= 1000}
    gifts = defaultdict(list)
    for ch in chunks(cands):
        for s, d, amt in g.execute(f"SELECT src, dst, SUM(amount) FROM edges WHERE type = 'gift' AND src IN ({','.join('?' * len(ch))}) "
                                   f"GROUP BY src, dst", ch):
            gifts[s].append((d, amt or 0))
    load_names([d for v in gifts.values() for d, _ in v])
    for e, rec in cands.items():
        tr = rec["officials_travel"]
        yr = year_of(rec)
        url = pp_url(rec)
        gl = sorted(gifts.get(e, []), key=lambda x: -x[1])
        pol = politics(e)
        if rec.get("state") != "CA" and not gl and pol < 10_000:
            continue
        named = ", ".join(f"{nm(d)} ({usd(a)})" for d, a in gl[:6])
        txt = (f"Reported {usd(tr)} for travel or entertainment of federal, state or local public officials on its {yr} "
               f"IRS 990 (Part IX, line 15)."
               + (f" Gift reports on record list gifts from it to {len(gl)} official{'s' if len(gl) > 1 else ''}: {named}." if gl else
                  " No gifts from it to California officials are on record here.")
               + (f" It also had {ties_text(e)}." if pol >= 1000 else ""))
        b.put(R.get(e), tr, rec.get("period_end"), txt, url, R.get(gl[0][0]) if gl else None)
        for d, a in gl[:20]:
            b.put(R.get(d), a, rec.get("period_end"), f"{nm(e)} reported {usd(tr)} for public officials' travel or entertainment "
                  f"on its {yr} IRS 990; gift reports list {usd(a)} in gifts from it to this official.", url, R.get(e))
        if R.get(e) is not None:
            b.top.append([R[e], round(tr), f"{nm(e)}: {usd(tr)} for officials' travel or entertainment ({yr})"])
    b.write(out, "nt", "Nonprofits paying officials' travel or entertainment",
            "Groups that reported paying travel or entertainment for federal, state or local public officials on "
            "their IRS 990 (Part IX, line 15), set beside gifts to California officials on record from the same "
            "group (Form 700 and lobbying reports). Common for trade groups and associations that hold conferences, "
            "tours and award dinners; officials must report gifts and paid travel above the limits, so a large "
            "amount here with nothing on record is the gap worth checking.")
    g.close()


if __name__ == "__main__":
    main()
