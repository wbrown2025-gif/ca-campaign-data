"""Topic pages: one industry's bills, the sides groups took, how lawmakers voted, and the money around them.

    python -m influence.topics graph.db stage.duckdb EXPORT_DIR

Needs the industry tags (influence.industries) and the export's ids.txt.gz. Writes EXPORT_DIR/topics.json.gz.

For each topic:
  bills        bills whose title matches the topic, with the groups that supported, opposed or lobbied each
  industry     which way the topic's own industry leaned on each bill (support, oppose or split)
  lawmakers    how each lawmaker voted relative to the industry, and the money they took from it:
               companies and groups in the industry, their PACs, and people who named an industry
               company as their employer (state filings)
  leads        sentences worth checking, each pointing at the names and filings involved:
    split      the industry is on both sides of a bill
    rival      a lawmaker voted with one side of a split industry and took money from that side
    author     a bill's author took money from groups that took a side on that bill
    sponsor    a group that sponsored a bill gave money to its author
    against    a lawmaker voted against groups that gave them $10,000 or more
    late       a group that took a side gave to a lawmaker within 30 days of that lawmaker's vote
    employees  people working for the industry's companies gave a lawmaker $10,000 or more
A vote is each lawmaker's last recorded vote on the bill. None of this shows wrongdoing; it shows where
to read the filings.
"""
import gzip
import json
import os
import re
import sqlite3
import sys
import time
from collections import defaultdict

import duckdb
import pandas as pd

from .industries import LABELS
from .patterns import row_ids

T0 = time.time()
LATE_DAYS = 30
AGAINST_MIN = 10_000
EMPLOYEE_MIN = 10_000
RIVAL_MIN = 2_000
CONTESTED = 3          # an "against" lead needs at least this many yes and no votes on the bill
# Advocacy groups, charities and think tanks can carry an industry word ("Center for AI ...", "TechEquity")
# without being part of the industry; they count as interested groups, never as the industry itself.
ADVOCACY = re.compile(r"\b(CENTER|CENTRE) FOR\b|\bINSTITUTE\b|\bFOUNDATION\b|\bJUSTICE\b|\bRIGHTS\b|\bACTION FUND\b|"
                      r"\bCOMMON SENSE\b|\bCONSUMER|\bADVOCA|\bOVERSIGHT\b|\bEQUITY ACTION\b|\bPOLICY\b|\bWATCHDOG\b|"
                      r"\bSTUDENT|\bSAFETY\b|\bPROJECT LIBERTY\b|\bOMIDYAR\b|\bSIERRA CLUB\b|\bPUBLIC INTEREST\b|"
                      r"\bPARENTS\b|\bKIDS\b|\bCHILDREN|\bACLU\b|\bCIVIL LIBERTIES\b|\bPRIVACY\b|\bLEAGUE OF\b")
JUNK = re.compile(r"^(EXISTING LAW|THIS BILL|THE BILL|UNDER EXISTING|EXISTING STATE)", re.I)
SENTENCE = re.compile(r"^(IF|WHEN|WHERE|WHETHER|ALTHOUGH|BECAUSE|HOWEVER|THIS|THESE|THAT|IT|IN ADDITION|ACCORDING)\b|"
                      r"\b(WOULD|SHALL|REQUIRES?|PROHIBITS?|AUTHORIZES?|PROVIDES?|ESTABLISHES|SEIZED|DEFINED)\b", re.I)


def is_junk(name):
    """Sentences from bill analyses that were read as organization names."""
    name = name or ""
    return bool(JUNK.search(name)) or (len(name.split()) >= 7 and bool(SENTENCE.search(name)))

TOPICS = [
    {"id": "datacenters", "title": "Data centers",
     "blurb": "Bills on data centers' power and water use, who pays for the grid they need, and where they go.",
     "bills": r"DATA ?CENT(ER|RE)", "industry": ["datacenter", "tech", "ai"],
     "employers": r"\bGOOGLE\b|ALPHABET|META PLATFORMS|FACEBOOK|MICROSOFT|AMAZON|EQUINIX|DIGITAL REALTY|\bORACLE\b|NVIDIA|"
                  r"CORESITE|VANTAGE DATA|STACK INFRASTRUCTURE|ALIGNED DATA"},
    {"id": "ai", "title": "Artificial intelligence",
     "blurb": "Bills on AI safety, automated decisions, deepfakes, chatbots and digital replicas.",
     "bills": r"ARTIFICIAL INTELLIGENCE|AUTOMATED DECISION|GENERATIVE|MACHINE LEARNING|DEEPFAKE|DEEP FAKE|CHATBOT|"
              r"FRONTIER (AI|MODEL)|DIGITAL REPLICA|ALGORITHM|SYNTHETIC (MEDIA|CONTENT)|\bAI\b",
     "industry": ["ai", "tech"],
     "employers": r"OPEN ?AI|ANTHROPIC|\bGOOGLE\b|ALPHABET|META PLATFORMS|FACEBOOK|MICROSOFT|NVIDIA|SCALE AI|DATABRICKS|"
                  r"PALANTIR|HUGGING ?FACE|\bXAI\b|PERPLEXITY|SALESFORCE"},
    {"id": "crypto", "title": "Crypto",
     "blurb": "Bills licensing crypto businesses, crypto ATMs (kiosks) and digital assets.",
     "bills": r"CRYPTO|DIGITAL (FINANCIAL )?ASSET|BLOCKCHAIN|VIRTUAL CURRENC|BITCOIN|STABLECOIN|KIOSK",
     "industry": ["crypto"],
     "employers": r"COINBASE|RIPPLE|KRAKEN|PAYWARD|BINANCE|CIRCLE INTERNET|ANDREESSEN|\bA16Z\b|GEMINI|BITCOIN|CRYPTO"},
    {"id": "oil", "title": "Oil and gas",
     "blurb": "Bills on drilling, refineries, gasoline prices and oil well setbacks.",
     "bills": r"\bOIL\b|PETROLEUM|REFIN|GASOLINE|DRILLING|FOSSIL FUEL|SETBACK|IDLE WELL",
     "industry": ["oil"],
     "employers": r"CHEVRON|EXXON|VALERO|PHILLIPS 66|MARATHON PETROLEUM|CALIFORNIA RESOURCES|AERA ENERGY|\bPBF\b|"
                  r"WESTERN STATES PETROLEUM|SENTINEL PEAK|BERRY PETROLEUM|HILCORP"},
    {"id": "utilities", "title": "Utilities and electric bills",
     "blurb": "Bills on what power companies charge, wildfire costs and who covers them.",
     "bills": r"ELECTRICAL CORPORATION|WILDFIRE (FUND|MITIGATION)|ELECTRIC(AL|ITY)? RATE|RATEPAYER|UTILITY|"
              r"PUBLIC UTILITIES",
     "industry": ["utility"],
     "employers": r"PACIFIC GAS|\bPG ?& ?E\b|SOUTHERN CALIFORNIA EDISON|EDISON INTERNATIONAL|SEMPRA|SAN DIEGO GAS|"
                  r"SOUTHERN CALIFORNIA GAS"},
    {"id": "gig", "title": "Gig work and app companies",
     "blurb": "Bills on app-based drivers and delivery workers and how they are classified and paid.",
     "bills": r"APP-BASED|NETWORK COMPAN|TRANSPORTATION NETWORK|INDEPENDENT CONTRACTOR|WORKER STATUS|"
              r"DELIVERY NETWORK|RIDESHAR",
     "industry": ["gig"],
     "employers": r"\bUBER\b|\bLYFT\b|DOORDASH|INSTACART|MAPLEBEAR|POSTMATES"},
    {"id": "gambling", "title": "Gambling, tribes and card rooms",
     "blurb": "Bills on card rooms, sports betting, sweepstakes games and tribal gaming.",
     "bills": r"GAMBLING|GAMING|WAGER|CARDROOM|CARD ROOM|SWEEPSTAKES|HORSE RAC|BETTING",
     "industry": ["gambling"], "employers": r"CASINO|RANCHERIA|DRAFTKINGS|FANDUEL|CARD ?ROOM|CARD CLUB"},
    {"id": "pbm", "title": "Drug prices and pharmacy middlemen",
     "blurb": "Bills on pharmacy benefit managers, insulin and prescription drug prices.",
     "bills": r"PHARMACY BENEFIT|PRESCRIPTION DRUG|INSULIN|DRUG PRIC|PHARMACEUTICAL",
     "industry": ["pharma"],
     "employers": r"PFIZER|AMGEN|GILEAD|GENENTECH|ABBVIE|MERCK|ELI LILLY|CVS|EXPRESS SCRIPTS|OPTUM|NOVARTIS"},
    {"id": "socialmedia", "title": "Social media and kids online",
     "blurb": "Bills on social media feeds, kids' online safety and online platforms.",
     "bills": r"SOCIAL MEDIA|ONLINE PLATFORM|AGE-APPROPRIATE|ADDICTIVE|MINORS.*ONLINE|INTERNET WEBSITE",
     "industry": ["tech"],
     "employers": r"\bGOOGLE\b|ALPHABET|META PLATFORMS|FACEBOOK|SNAP INC|TIKTOK|BYTEDANCE|PINTEREST|REDDIT|DISCORD"},
    {"id": "tobacco", "title": "Tobacco and vaping",
     "blurb": "Bills on flavored tobacco, vapes and nicotine products.",
     "bills": r"TOBACCO|NICOTINE|VAPING|CIGARETTE|CIGAR",
     "industry": ["tobacco"], "employers": r"ALTRIA|PHILIP MORRIS|REYNOLDS|JUUL"},
    {"id": "insurance", "title": "Home insurance and the FAIR Plan",
     "blurb": "Bills on fire insurance, the FAIR Plan and insurers leaving California.",
     "bills": r"FAIR PLAN|HOMEOWNERS|RESIDENTIAL PROPERTY INSURANCE|PROPERTY INSURANCE|INSURANCE.*WILDFIRE|WILDFIRE.*INSURANCE",
     "industry": ["insurance"], "employers": r"STATE FARM|ALLSTATE|FARMERS GROUP|MERCURY|USAA"},
]


def log(*a):
    print(f"{time.time() - T0:6.0f}s", *a, flush=True)


def frame(d, name, df):
    d.register("tmp_df", df)
    d.execute(f"create or replace table {name} as select * from tmp_df")
    d.unregister("tmp_df")


def ymd(s):
    s = str(s or "")[:10].replace("-", "")
    return int(s) if s.isdigit() and len(s) == 8 else None


def main(argv=None):
    graph, stage, out = (argv or sys.argv[1:])[:3]
    R = row_ids(out)
    g = sqlite3.connect(f"file:{graph}?mode=ro", uri=True)
    d = duckdb.connect()
    d.execute("SET memory_limit='8GB'")
    log("reading")
    frame(d, "ents", pd.read_sql("""select id, kind, name, coalesce(detail, '') detail from entities
                                    where kind in ('bill', 'candidate', 'org', 'committee', 'firm', 'official')""", g))
    frame(d, "tags", pd.read_sql("select id, tag from tags", g))
    frame(d, "ctl", pd.read_sql("select src cand, dst cmte from links where type = 'controls'", g))
    bills_all = pd.read_sql("select id, name from entities where kind = 'bill'", g)
    pos = pd.read_sql("""select src, dst bill, type, total, n from links
                         where type in ('lobbied', 'authored')""", g)
    frame(d, "pos0", pos)
    # A group can oppose a bill early and support it after amendments: keep its position in the latest analysis.
    frame(d, "sides_raw", pd.read_sql("""select src, dst bill, type, date from edges where type in ('supported', 'opposed')""", g))
    d.execute("""create table pos as
                 select src, bill, type from pos0
                 union all select src, bill, arg_max(type, coalesce(date, '')) from sides_raw group by 1, 2""")
    sponsor = pd.read_sql("""select distinct src, dst bill from edges where type = 'supported' and note like 'sponsor%'""", g)
    frame(d, "sponsor", sponsor)

    # every topic's bills at once, so votes and gifts are read a single time
    topic_bills = {}
    for t in TOPICS:
        pat = re.compile(t["bills"], re.I)
        topic_bills[t["id"]] = {int(i) for i, nm in zip(bills_all.id, bills_all.name) if pat.search(nm.split(":", 1)[-1])}
        log(f"  {t['id']}: {len(topic_bills[t['id']])} bills")
    all_bills = sorted(set().union(*topic_bills.values()))
    log("votes on", len(all_bills), "bills")
    votes = pd.read_sql(f"""select src cand, dst bill, type, date from edges
                            where type in ('voted_yes', 'voted_no') and dst in ({','.join(map(str, all_bills))})""", g)
    frame(d, "votes_raw", votes)
    d.execute("""create table votes as
                 select cand, bill, arg_max(type, date) last, max(date) vd,
                        bool_or(type = 'voted_yes') and bool_or(type = 'voted_no') flip
                 from votes_raw group by 1, 2""")
    # the money: every gift to a lawmaker's committees, from anyone with a side on these bills or a topic tag
    log("gifts to lawmakers")
    side_ids = set(d.execute(f"""select distinct src from pos where bill in ({','.join(map(str, all_bills))})
                                 and type != 'authored'""").fetchnumpy()["src"].tolist())
    tagged_ids = set()
    tagsets = {tg for t in TOPICS for tg in t["industry"]}
    for (i,) in d.execute(f"select distinct id from tags where tag in ({','.join(repr(x) for x in tagsets)})").fetchall():
        tagged_ids.add(i)
    donors = sorted(side_ids | tagged_ids)
    cm = d.execute("select distinct cmte from ctl").fetchnumpy()["cmte"].tolist()
    gifts = []
    for i in range(0, len(donors), 5000):
        chunk = donors[i:i + 5000]
        gifts.append(pd.read_sql(f"""select src donor, dst cmte, amount, date from edges where type = 'gave'
                                     and src in ({','.join(map(str, chunk))}) and dst in ({','.join(map(str, cm))})""", g))
    frame(d, "gifts", pd.concat(gifts))
    d.execute("""create table lgifts as select c.cand, g.donor, g.amount, CAST(g.date AS DATE) gd
                 from gifts g join ctl c using (cmte)""")
    d.execute("create table lmoney as select cand, donor, sum(amount) amt, count(*) n from lgifts group by 1, 2")
    log("  gifts:", d.execute("select count(*), sum(amount) from lgifts").fetchone())

    # people who named a topic company as employer (state filings), by lawmaker
    log("employees")
    s = duckdb.connect(stage, read_only=True)
    cmte_filer = dict(g.execute("select norm, id from entities where kind = 'committee'").fetchall())
    cand_of = {}
    for cand, cmte in d.execute("select cand, cmte from ctl").fetchall():
        cand_of.setdefault(cmte, cand)
    filers = [f for f, e in cmte_filer.items() if e in cand_of and f and f.isdigit()]
    s.execute("create temp table cf as select unnest(?::VARCHAR[]) filer_id", [filers])
    emp = {}
    for t in TOPICS:
        if not t.get("employers"):
            continue
        rows = s.execute(f"""
            select filer_id, upper(trim(regexp_replace(employer, '[^A-Za-z0-9&. ]', ' ', 'g'))) emp, count(*) n,
                   count(distinct upper(last) || upper(first)) people, sum(amount) amt
            from rcpt join cf using (filer_id)
            where entity_cd = 'IND' and amount > 0 and regexp_matches(upper(employer), ?)
            group by 1, 2""", [t["employers"]]).fetchall()
        per = defaultdict(lambda: [0.0, 0, defaultdict(float)])
        for filer, e, n, people, amt in rows:
            cand = cand_of.get(cmte_filer.get(filer))
            if cand is None:
                continue
            p = per[cand]
            p[0] += amt
            p[1] += people
            p[2][e] += amt
        emp[t["id"]] = per
        log(f"  {t['id']}: {len(per)} lawmakers")

    names = dict(d.execute("select id, name from ents").fetchall())
    advocacy = {i for i, nm, det in d.execute("select id, name, detail from ents where kind in ('org', 'committee')").fetchall()
                if ADVOCACY.search((nm or "").upper()) or det.startswith(("501(c)(3)", "501(c)(4)"))}
    junk = {i for i, nm in names.items() if is_junk(nm)}
    detail = dict(d.execute("select id, detail from ents where kind in ('candidate', 'official')").fetchall())
    tag_of = defaultdict(set)
    for i, tg in d.execute("select id, tag from tags").fetchall():
        tag_of[i].add(tg)
    sponsors = defaultdict(set)
    for src, bill in d.execute("select src, bill from sponsor").fetchall():
        sponsors[bill].add(src)
    money = defaultdict(dict)   # cand -> donor -> amount
    for cand, donor, amt, n in d.execute("select cand, donor, amt, n from lmoney").fetchall():
        money[cand][donor] = amt
    gift_dates = defaultdict(list)  # (cand, donor) -> [(date, amount)]
    for cand, donor, amt, gd in d.execute("select cand, donor, amount, gd from lgifts").fetchall():
        gift_dates[(cand, donor)].append((gd, amt))

    out_topics = []
    for t in TOPICS:
        B = topic_bills[t["id"]]
        if not B:
            continue
        ind = set(t["industry"])
        is_ind = lambda e: bool(tag_of.get(e, set()) & ind) and e not in advocacy and e not in junk
        blist = ",".join(map(str, B))
        side = defaultdict(lambda: {"s": set(), "o": set(), "l": set(), "a": set()})
        for src, bill, typ in d.execute(f"select src, bill, type from pos where bill in ({blist})").fetchall():
            if src in junk:
                continue
            side[bill]["s" if typ == "supported" else "o" if typ == "opposed" else "a" if typ == "authored" else "l"].add(src)
        vt = defaultdict(dict)
        vdate = {}
        for cand, bill, last, vd, flip in d.execute(f"select cand, bill, last, vd, flip from votes where bill in ({blist})").fetchall():
            vt[bill][cand] = "y" if last == "voted_yes" else "n"
            vdate[(cand, bill)] = vd
        # industry lean per bill
        lean = {}
        bills_out = []
        for b in B:
            sd = side[b]
            si = [e for e in sd["s"] if is_ind(e)]
            oi = [e for e in sd["o"] if is_ind(e)]
            li = [e for e in sd["l"] if is_ind(e) and e not in sd["s"] and e not in sd["o"]]
            if si and oi:
                lean[b] = "split"
            elif si:
                lean[b] = "s"
            elif oi:
                lean[b] = "o"
            yes = sum(1 for v in vt[b].values() if v == "y")
            no = sum(1 for v in vt[b].values() if v == "n")
            bills_out.append({"b": R.get(b), "s": len(sd["s"]), "o": len(sd["o"]), "l": len(sd["l"]),
                              "si": [R.get(e) for e in si][:12], "oi": [R.get(e) for e in oi][:12],
                              "li": [R.get(e) for e in li][:12], "lean": lean.get(b), "y": yes, "n": no,
                              "au": [R.get(e) for e in sd["a"]][:4], "sp": [R.get(e) for e in sponsors.get(b, ())][:6]})
        bills_out.sort(key=lambda x: -(x["s"] + x["o"] + x["l"]))

        # lawmakers
        lm = defaultdict(lambda: {"with": 0, "against": 0, "votes": 0})
        for b in B:
            for cand, v in vt[b].items():
                rec = lm[cand]
                rec["votes"] += 1
                if lean.get(b) in ("s", "o"):
                    agree = (v == "y") == (lean[b] == "s")
                    rec["with" if agree else "against"] += 1
        topic_emp = emp.get(t["id"], {})
        rows = []
        for cand in set(lm) | set(topic_emp):
            m = money.get(cand, {})
            ind_money = sum(a for dn, a in m.items() if is_ind(dn))
            top_ind = sorted(((a, dn) for dn, a in m.items() if is_ind(dn)), reverse=True)[:5]
            e = topic_emp.get(cand)
            rec = lm.get(cand, {"with": 0, "against": 0, "votes": 0})
            rows.append([R.get(cand), detail.get(cand, ""), rec["votes"], rec["with"], rec["against"], round(ind_money),
                         [[R.get(dn), round(a)] for a, dn in top_ind], round(e[0]) if e else 0, e[1] if e else 0,
                         [[k, round(v)] for k, v in sorted(e[2].items(), key=lambda x: -x[1])[:3]] if e else []])
        rows.sort(key=lambda r: -(r[5] + r[7]))

        # leads
        leads = []
        for b in B:
            sd = side[b]
            si = [e for e in sd["s"] if is_ind(e)]
            oi = [e for e in sd["o"] if is_ind(e)]
            if si and oi:
                leads.append({"k": "split", "b": R.get(b), "s": [R.get(e) for e in si][:8], "o": [R.get(e) for e in oi][:8],
                              "amt": 0})
                # rival: voted with a side of the split, paid by industry members of that side
                for cand, v in vt[b].items():
                    mine = si if v == "y" else oi
                    paid = sorted(((money.get(cand, {}).get(e, 0), e) for e in mine), reverse=True)
                    tot = sum(a for a, _ in paid)
                    if tot >= RIVAL_MIN:
                        theirs = oi if v == "y" else si
                        other = sum(money.get(cand, {}).get(e, 0) for e in theirs)
                        leads.append({"k": "rival", "c": R.get(cand), "b": R.get(b), "v": v, "amt": round(tot),
                                      "other": round(other), "from": [[R.get(e), round(a)] for a, e in paid if a > 0][:4]})
            # authors paid by the sides
            for au in sd["a"]:
                m = money.get(au, {})
                sup = sorted(((m.get(e, 0), e) for e in sd["s"]), reverse=True)
                opp = sorted(((m.get(e, 0), e) for e in sd["o"]), reverse=True)
                st, ot = sum(a for a, _ in sup), sum(a for a, _ in opp)
                spn = [(m.get(e, 0), e) for e in sponsors.get(b, ()) if m.get(e, 0) > 0]
                if spn:
                    leads.append({"k": "sponsor", "c": R.get(au), "b": R.get(b), "amt": round(sum(a for a, _ in spn)),
                                  "from": [[R.get(e), round(a)] for a, e in sorted(spn, reverse=True)][:4]})
                if st + ot >= 5000:
                    leads.append({"k": "author", "c": R.get(au), "b": R.get(b), "amt": round(st + ot), "sup": round(st),
                                  "opp": round(ot), "from_s": [[R.get(e), round(a)] for a, e in sup if a > 0][:4],
                                  "from_o": [[R.get(e), round(a)] for a, e in opp if a > 0][:4]})
            # against donors, and late money
            yes_n = sum(1 for v in vt[b].values() if v == "y")
            no_n = len(vt[b]) - yes_n
            for cand, v in vt[b].items():
                m = money.get(cand, {})
                against = sd["o"] if v == "y" else sd["s"]
                paid = sorted(((m.get(e, 0), e) for e in against if m.get(e, 0) > 0), reverse=True)
                if paid and paid[0][0] >= AGAINST_MIN and min(yes_n, no_n) >= CONTESTED:
                    leads.append({"k": "against", "c": R.get(cand), "b": R.get(b), "v": v, "amt": round(sum(a for a, _ in paid)),
                                  "from": [[R.get(e), round(a)] for a, e in paid][:4], "y": yes_n, "n": no_n})
                vd = vdate.get((cand, b))
                if vd:
                    vdd = pd.Timestamp(vd).date()
                    late = []
                    for e in sd["s"] | sd["o"]:
                        for gd, amt in gift_dates.get((cand, e), ()):
                            if gd is not None and abs((vdd - gd).days) <= LATE_DAYS:
                                late.append((amt, e, (vdd - gd).days, "s" if e in sd["s"] else "o"))
                    if late:
                        tot = sum(a for a, *_ in late)
                        if tot >= 1000:
                            late.sort(reverse=True)
                            leads.append({"k": "late", "c": R.get(cand), "b": R.get(b), "v": v, "vd": ymd(vd), "amt": round(tot),
                                          "from": [[R.get(e), round(a), gap, sd_] for a, e, gap, sd_ in late][:4]})
        for cand, e in topic_emp.items():
            if e[0] >= EMPLOYEE_MIN:
                leads.append({"k": "employees", "c": R.get(cand), "amt": round(e[0]), "people": e[1],
                              "emp": [[k, round(v)] for k, v in sorted(e[2].items(), key=lambda x: -x[1])[:4]]})
        order = {"split": 0, "rival": 1, "sponsor": 2, "late": 3, "author": 4, "against": 5, "employees": 6}
        leads.sort(key=lambda x: (order[x["k"]], -x["amt"]))
        kept, per_kind = [], defaultdict(int)
        for x in leads:
            if per_kind[x["k"]] < 40:
                kept.append(x)
                per_kind[x["k"]] += 1
        # the most active groups on these bills
        act = defaultdict(lambda: [0, 0, 0])
        for b in B:
            for k, i in (("s", 0), ("o", 1), ("l", 2)):
                for e in side[b][k]:
                    act[e][i] += 1
        groups = sorted(act.items(), key=lambda kv: -sum(kv[1]))[:60]
        out_topics.append({
            "id": t["id"], "title": t["title"], "blurb": t["blurb"], "industry": t["industry"],
            "industry_labels": [LABELS[x] for x in t["industry"]], "nbills": len(B),
            "bills": bills_out[:150], "lawmakers": rows[:120],
            "groups": [[R.get(e), a[0], a[1], a[2], sorted(tag_of.get(e, set()))[:4]] for e, a in groups],
            "leads": kept, "counts": dict(per_kind)})
        log(f"{t['id']}: {len(B)} bills, {len(rows)} lawmakers, leads {dict(per_kind)}")

    doc = {"built": time.strftime("%Y-%m-%d"), "late_days": LATE_DAYS, "topics": out_topics}
    path = os.path.join(out, "topics.json.gz")
    with gzip.open(path, "wt", encoding="utf-8", compresslevel=9) as f:
        json.dump(doc, f, separators=(",", ":"), default=str)
    log(f"wrote {path} ({os.path.getsize(path) / 1e3:.0f} KB)")


if __name__ == "__main__":
    main()
