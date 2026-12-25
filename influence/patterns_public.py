"""Leads from city payments, public bonds, appointments and the charity registry (influence.load_public).

  sb  San Francisco contractors and their officers who gave to a city candidate from 180 days before to a year after
      the contract filing (Form 126) that names them
  cp  companies and groups Los Angeles or San Francisco paid $1 million or more that also gave to that city's candidates
  bw  firms that gave to the campaign for a local bond measure and then worked on that same agency's bonds
  ap  people who gave to a committee Governor Newsom controls before he appointed them
  rg  groups the Attorney General lists as delinquent, suspended or revoked that got or gave money after that date
  fr  paid fundraisers that raised $100,000 or more in a charity's name and passed on less than a quarter
  nb  companies given a state contract of $1 million or more without bidding that gave, lobbied or paid behests in the two
      years before

    python -m influence.patterns_public graph.db OUT public.duckdb

OUT must hold ids.txt.gz from influence.export_full. Writes OUT/patterns.{sb,cp,bw,ap,rg,fr,nb}.json. These are leads to
read, not findings: people are matched by name and city or employer, and each list's description gives the ordinary
explanation. Chambers of commerce and one lobbying firm are left out by project rule.
"""
import re
import sqlite3
import sys
from collections import defaultdict
from datetime import date, timedelta

import duckdb

from .normalize import clean
from .patterns import row_ids
from .patterns_awards import nice
from .patterns_nonprofits import LEAVE_OUT, Book, chunks, log, usd

NEWSOM = "1308192"
CITY = {"sf": ("San Francisco", "City and County of San Francisco"), "la": ("Los Angeles", "City of Los Angeles")}
# words that do not tell one public agency from another
GENERIC = {"CITY", "COUNTY", "TOWN", "OF", "THE", "AND", "UNIFIED", "SCHOOL", "DISTRICT", "UNION", "HIGH", "ELEMENTARY", "JOINT",
           "COMMUNITY", "COLLEGE", "AUTHORITY", "FINANCING", "FINANCE", "PUBLIC", "AGENCY", "HOSPITAL", "HEALTHCARE", "HEALTH",
           "CARE", "WATER", "FIRE", "PROTECTION", "CALIFORNIA", "BOARD", "EDUCATION", "OFFICE", "SCHOOLS", "SECONDARY", "SPECIAL",
           "SERVICES", "HOUSING", "RECREATION", "PARK", "MUNICIPAL", "IMPROVEMENT", "CORPORATION", "SUCCESSOR", "REDEVELOPMENT", "STATE"}
CANDIDATE = re.compile(r"\bFOR (\w+ ){0,4}(ASSEMBLY|SENATE|MAYOR|COUNCIL|BOARD|SUPERVISOR|SHERIFF|GOVERNOR|CONGRESS|JUDGE|TRUSTEE|TREASURER|"
                       r"CONTROLLER|ATTORNEY|ASSESSOR|CLERK|SUPERINTENDENT|INSURANCE|SECRETARY|BOE|DA)\b|\bOFFICEHOLDER\b|\bLEGAL DEFENSE\b", re.I)
PARTY_SEAT = re.compile(r"\bCENTRAL COMMITTEE\b|\bD?CCC\b", re.I)      # a party office, not a city one
MEASURE = re.compile(r"\b(YES|MEASURE|BONDS?|SCHOOLS?|COLLEGES?|STUDENTS|KIDS|CHILDREN|CLASSROOMS?|CITIZENS|FRIENDS|COMMITTEE|SAFE|SUPPORT\w*|"
                     r"COMMUNITY|EDUCATION)\b", re.I)


def day(s):
    return date.fromisoformat(s[:10])


def main(argv=None):
    graph, out, public = (argv or sys.argv[1:])[:3]
    R = row_ids(out)
    g = sqlite3.connect(f"file:{graph}?mode=ro", uri=True)
    ent = {}

    def nm(e):
        if e not in ent:
            ent[e] = g.execute("SELECT kind, name FROM entities WHERE id = ?", (e,)).fetchone() or (None, "?")
        return nice(ent[e][1])

    def gifts(cmtes, donors=None, since="2010-01-01"):
        """(donor, committee, amount, date, filing) of every gift to these committees."""
        for ch in chunks(sorted(cmtes)):
            for r in g.execute(f"SELECT src, dst, amount, date, filing_id FROM edges WHERE dst IN ({','.join('?' * len(ch))}) "
                               "AND type = 'gave' AND amount > 0 AND date >= ?", ch + [since]):
                if donors is None or r[0] in donors:
                    yield r

    def committees_of(city):
        """Committees that file with the city as a candidate's own -> the candidate. A city candidate's state or
        federal committees are not counted."""
        return dict(g.execute("SELECT dst, src FROM edges WHERE type = 'controls' AND source = ?", (city + ":ethics",)).fetchall())

    city_cmtes = {c: committees_of(c) for c in CITY}
    log({c: len(v) for c, v in city_cmtes.items()}, "city candidates' committees")

    # ---------------------------------------------------------------- sb
    b = Book()
    con = duckdb.connect(public, read_only=True)
    filing = {f"sf126:{r[0]}": r[1:] for r in con.execute(
        "SELECT filing, any_value(firm), max(amount), any_value(what), any_value(office), CAST(max(filed) AS VARCHAR) FROM sf_people GROUP BY 1").fetchall()} \
        if con.execute("SELECT 1 FROM duckdb_tables() WHERE table_name = 'sf_people'").fetchone() else {}
    roles = defaultdict(list)          # donor -> (firm, filing date, filing id, role)
    for firm, person, dt, note, fid in g.execute("SELECT src, dst, date, note, filing_id FROM edges WHERE type = 'employs' AND source = 'sf:form126'"):
        roles[person].append((firm, dt, fid, (note or "").split(",")[0]))
        roles[firm].append((firm, dt, fid, "the contractor"))
    seen = set()
    for donor, cm, amt, dt, fid in gifts(city_cmtes["sf"], roles, "2018-06-01"):
        for firm, fd, f126, role in roles[donor]:
            if not fd or PARTY_SEAT.search(nm(cm)) or not -180 <= (day(dt) - day(fd)).days <= 365 or (donor, cm, amt, dt) in seen:
                continue
            seen.add((donor, cm, amt, dt))
            info = filing.get(f126) or (None, None, None, None, None)
            size = f" ({usd(info[1])})" if info[1] else ""
            days = (day(dt) - day(fd)).days
            when = f"{abs(days)} days {'after' if days >= 0 else 'before'}"
            cand = city_cmtes["sf"][cm]
            if {*clean(nm(donor)).split()} >= {*clean(nm(cand)).split()[-1:]} and clean(nm(donor)).split()[:1] == clean(nm(cand)).split()[:1]:
                continue                   # a candidate's own money
            as_ = "" if donor == firm else f", {role} of {nm(firm)},"
            t = (f"{nm(donor)}{as_} gave {usd(amt)} to {nm(cand)} on {dt}, {when} the {fd} filing on its city contract{size}, "
                 f"approved by {info[3] or 'a city officer'}.")
            for a, o in ((donor, cand), (cand, donor), (firm, cand)):
                b.put(R.get(a), amt, dt, t, fid, R.get(o))
            if R.get(donor) is not None:
                b.top.append([R[donor], round(amt), t])
    b.write(out, "sb", "San Francisco contractors who gave to city candidates",
            "People and companies named on a San Francisco contract filing (Form 126) who gave to a candidate for city office "
            "from 180 days before to a year after it. City law bars a contractor, its officers, directors and big shareholders "
            "from giving to the officials who must approve the contract, from the start of talks to a year after approval. "
            "The law covers only the official or board that approved the contract, so a gift to anyone else is legal. "
            "People are matched by name and city or employer, so a namesake is possible: check the filing first.")

    # ---------------------------------------------------------------- cp
    b = Book()
    for c, (short, full) in CITY.items():
        paid = {e: (t, d) for e, t, d in g.execute(
            "SELECT dst, SUM(amount), MAX(date) FROM edges WHERE type = 'city_paid' AND category = ? AND note NOT LIKE 'a bank:%' "
            "GROUP BY dst HAVING SUM(amount) >= 1000000", (full,))}
        tot = defaultdict(lambda: defaultdict(float))
        for donor, cm, amt, dt, fid in gifts(city_cmtes[c], paid):
            tot[donor][city_cmtes[c][cm]] += amt
        for donor, by in tot.items():
            s = sum(by.values())
            if s < 1000:
                continue
            names = sorted(by.items(), key=lambda x: -x[1])
            t = (f"{nm(donor)} gave {usd(s)} to {len(by)} {short} candidate{'s' * (len(by) != 1)} "
                 f"({', '.join(f'{nm(k)} {usd(v)}' for k, v in names[:3])}) and the city paid it {usd(paid[donor][0])}.")
            b.put(R.get(donor), s, None, t, None, R.get(names[0][0]))
            for k, v in names:
                b.put(R.get(k), v, None, f"Got {usd(v)} from {nm(donor)}, which the city paid {usd(paid[donor][0])}.", None, R.get(donor))
            if R.get(donor) is not None:
                b.top.append([R[donor], round(s), t])
    b.write(out, "cp", "City vendors that gave to city campaigns",
            "Companies and groups that Los Angeles (since July 2014) or San Francisco (since fiscal 2014-15) paid $1 million or more "
            "in all, and that also gave to candidates for that city's offices since 2010. Large local employers, utilities, health plans "
            "and nonprofits often do both. Both cities limit gifts from companies while a contract is pending; this list does not check the dates.")

    # ---------------------------------------------------------------- bw
    b = Book()
    work = defaultdict(list)           # firm -> (agency, roles, fee, last sale)
    for a, f, role, fee, last in g.execute("SELECT src, dst, GROUP_CONCAT(DISTINCT category), SUM(amount), MAX(date) FROM edges "
                                           "WHERE type = 'bond_work' GROUP BY src, dst"):
        work[f].append((a, role, fee or 0, last))
    phrase = {}
    for xs in work.values():
        for a, *_ in xs:
            if a not in phrase:
                toks = [t for t in clean(re.sub(r"\(.*?\)", " ", nm(a) and ent[a][1])).split()]
                keep = [t for t in toks if t not in GENERIC and not t.isdigit()]
                p = " ".join(keep)
                phrase[a] = p if len(p) >= 5 and keep else None
    given = defaultdict(list)
    for ch in chunks(work):
        for f, cm, amt, dt, fid in g.execute(f"SELECT e.src, e.dst, e.amount, e.date, e.filing_id FROM edges e JOIN entities c ON c.id = e.dst "
                                             f"WHERE e.src IN ({','.join('?' * len(ch))}) AND e.type = 'gave' AND e.amount >= 250 "
                                             "AND c.kind = 'committee' AND e.date IS NOT NULL", ch):
            given[(f, cm)].append((amt, dt, fid))
    led = {c for c, in g.execute("SELECT dst FROM links WHERE type = 'controls'")}
    for (f, cm), xs in given.items():
        cname = clean(nm(cm) and ent[cm][1])
        if cm in led or CANDIDATE.search(cname) or not MEASURE.search(cname):
            continue
        for a, role, fee, last in work[f]:
            p = phrase.get(a)
            if not p or not re.search(rf"\b{re.escape(p)}\b", cname) or not last:
                continue
            before = [x for x in xs if x[1] <= last]
            if not before:
                continue
            s = sum(x[0] for x in before)
            d1 = min(x[1] for x in before)
            fees = f"; fees reported: {usd(fee)}" if fee else "; its fees were not reported"
            t = (f"{nm(f)} gave {usd(s)} to {nm(cm)} (from {d1}) and worked on {nm(a)}'s bonds as {role.lower().replace(',', ', ')}, "
                 f"last on {last}{fees}.")
            for x, o in ((f, a), (a, f), (cm, f)):
                b.put(R.get(x), s, d1, t, before[0][2], R.get(o))
            if R.get(f) is not None:
                b.top.append([R[f], round(s), t])
    b.write(out, "bw", "Bond campaigns and bond work",
            "Firms that gave to a local ballot measure campaign named after a school district, college district, city or county, and "
            "also worked on that agency's bonds, with a sale after the gift. State law bars an underwriter, advisor or lawyer from trading "
            "campaign help for bond work, but giving is legal when no deal ties the two, and firms in this business say they give to help "
            "measures pass everywhere they work. The agency and the campaign are matched by place name, so check that they belong together. "
            "Only campaigns that report to the state, San Francisco, Los Angeles, Oakland or San Diego are in the map.")

    # ---------------------------------------------------------------- ap
    b = Book()
    gov = {r[0] for r in g.execute("SELECT id FROM entity_keys WHERE kind = 'candidate' AND norm = ?", (NEWSOM,))}
    own = {c for e in gov for c, in g.execute("SELECT dst FROM links WHERE src = ? AND type = 'controls'", (e,))}
    named = defaultdict(list)
    for p, dt, note, fid, how in g.execute("SELECT dst, date, note, filing_id, category FROM edges WHERE type = 'appointed'"):
        named[p].append((dt, note, fid, (how or "Appointed").lower()))
    tot = defaultdict(list)
    for p, cm, amt, dt, fid in gifts(own, named):
        if dt <= max(x[0] for x in named[p]):
            tot[p].append((amt, dt, cm, fid))
    gv = next(iter(gov), None)
    for p, xs in tot.items():
        first = min(x[1] for x in xs)
        dt, note, fid, how = min((x for x in named[p] if x[0] >= first), key=lambda x: x[0])
        earlier = min((x[0] for x in named[p] if x[0] < first), default=None)
        s = sum(x[0] for x in xs if x[1] <= dt)
        if s < 250:
            continue
        seat = (note or "").split(";")[0]
        t = f"{nm(p)} gave {usd(s)} to Governor Newsom's committees from {first} on, and was {how} on {dt}: {seat}."
        if earlier:
            t += f" The first appointment, on {earlier}, came before any gift."
        b.put(R.get(p), s, dt, t, fid, R.get(gv))
        b.put(R.get(gv), s, dt, t, fid, R.get(p))
        if R.get(p) is not None:
            b.top.append([R[p], round(s), t])
    b.write(out, "ap", "Appointees who gave to the Governor",
            "People who gave to a committee Governor Newsom controls before he named them to a state board, court or job, from his "
            "office's announcements since 2019. Most appointees gave nothing, governors often appoint supporters, and many of these seats "
            "are unpaid. The donor and the appointee are matched by name and city or employer, so a namesake is possible.")

    # ---------------------------------------------------------------- rg
    b = Book()
    cut = "2024-01-01"
    for org, st, dt in g.execute("SELECT dst, category, date FROM edges WHERE type = 'registry' GROUP BY dst").fetchall():
        if not dt:                         # no status date, so nothing shows the money came after it
            continue
        start = max(dt, cut)
        got, gave = defaultdict(float), 0.0
        for t_, a in g.execute("SELECT type, SUM(amount) FROM edges WHERE dst = ? AND type IN ('awarded', 'earmarked', 'behested') "
                               "AND date > ? GROUP BY type", (org, start)):
            got[t_] = a or 0
        for t_, d in g.execute("SELECT type, MAX(date) FROM edges WHERE dst = ? AND type IN ('state_paid', 'city_paid') AND date > ? GROUP BY type", (org, start)):
            got[t_ + " last"] = d
        gave = g.execute("SELECT SUM(amount) FROM edges WHERE src = ? AND type IN ('gave', 'ie_support', 'ie_oppose') AND date > ?", (org, start)).fetchone()[0] or 0
        s = got["awarded"] + got["earmarked"] + got["behested"] + gave
        if s < 5000:
            continue
        bits = [f"{usd(got[k])} in {w}" for k, w in (("awarded", "government grants and awards"), ("earmarked", "budget earmarks"),
                                                      ("behested", "behested payments")) if got[k]]
        if gave:
            bits.append(f"{usd(gave)} it gave or spent on campaigns")
        for k, w in (("state_paid last", "the state"), ("city_paid last", "a city")):
            if got[k]:
                bits.append(f"payments from {w} as late as {got[k]}")
        t = f"{nm(org)}: registration listed as {(st or '').lower()} (status dated {dt}). Since {start}: {', '.join(bits)}."
        b.put(R.get(org), s, dt, t, None, None)
        if R.get(org) is not None:
            b.top.append([R[org], round(s), t])
    b.write(out, "rg", "Barred charities that still got money",
            "Groups on the California Attorney General's list of charities that may not operate or raise money (delinquent, suspended or "
            "revoked registration, matched by federal tax id) with public grants, earmarks, behested payments or campaign money after the "
            "status date and since 2024. The usual cause is a late yearly report or fee, and many groups fix it within months, so check "
            "the registry for the status today.")

    # ---------------------------------------------------------------- fr
    b = Book()
    pair = defaultdict(lambda: [0.0, ""])
    for f, ch_, amt, cat, note in g.execute("SELECT src, dst, amount, category, note FROM edges WHERE type = 'raised_for'"):
        m = re.search(r"\((\d+)%\)", note or "")
        share = int(m[1]) if m else 0 if "got nothing" in (note or "") else None
        if cat != "Commercial Fundraiser" or (amt or 0) < 100_000 or share is None or share >= 25:
            continue
        told = (note or "").replace("the charity got nothing", "the charity's share was zero or less, after fees")
        t = f"{nm(f)} raised {usd(amt)} for {nm(ch_)}, {told}."
        b.put(R.get(f), amt, None, t, None, R.get(ch_))
        b.put(R.get(ch_), amt, None, t, None, R.get(f))
        if R.get(ch_) is not None:
            b.top.append([R[ch_], round(amt), t])
    b.write(out, "fr", "Fundraisers that kept most of the money",
            "Paid fundraisers registered in California that reported raising $100,000 or more in a charity's name, 2019 to 2024, where the charity "
            "got less than a quarter of it (Attorney General's commercial fundraiser reports; some count money raised in other states). Finding new donors by phone or mail often costs a lot in the "
            "first years, and some reports count event tickets or sales as money raised.")

    # ---------------------------------------------------------------- nb
    b = Book()
    for dept, org, amt, dt, note, fid in g.execute("SELECT src, dst, amount, date, note, filing_id FROM edges "
                                                   "WHERE type = 'contracted' AND source = 'dgs:nobid' AND date IS NOT NULL").fetchall():
        since = f"{int(dt[:4]) - 2}{dt[4:10]}"
        q = lambda types: g.execute(f"SELECT COALESCE(SUM(amount), 0), COUNT(*) FROM edges WHERE src = ? AND type IN ({types}) "
                                    "AND date >= ? AND date <= ?", (org, since, dt[:10])).fetchone()
        gave, lob, beh = q("'gave'")[0], q("'hired'")[0], q("'behested'")[0]
        bits = [f"{usd(v)} {w}" for v, w in ((gave, "to state and local campaigns"), (lob, "to lobbying firms"),
                                             (beh, "in payments officials asked for")) if v >= 1000]
        if not bits:
            continue
        what = (note or "").rsplit("; ", 1)[-1]
        t = (f"{nm(org)} got a no-bid contract worth up to {usd(amt or 0)} from {nm(dept)}, approved {dt} ({what}). "
             f"In the two years before, it paid {', '.join(bits)}.")
        b.put(R.get(org), amt or 0, dt, t, fid, R.get(dept))
        b.put(R.get(dept), amt or 0, dt, t, fid, R.get(org))
        if R.get(org) is not None:
            b.top.append([R[org], round(amt or 0), t])
    b.write(out, "nb", "No-bid contracts and political money",
            "Companies and groups the state gave a contract of $1 million or more without competitive bids since 2018, and that gave to "
            "campaigns, hired lobbyists or made behested payments in the two years before. The contract figure is a ceiling, not what was paid. "
            "No-bid contracts are legal when only one supplier fits, in emergencies and to extend work under way, and most large state "
            "vendors have lobbyists. The amounts cover all of a company's political work, not this contract.")


if __name__ == "__main__":
    main()
