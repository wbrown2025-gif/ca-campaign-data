"""Money near state awards: gifts to the elected official who runs a state department, then money from it.

  aw   an organization gave to the campaign committees of the statewide official who runs a department
       (Insurance Commissioner: Department of Insurance; Controller: State Controller's Office; Treasurer: the
       Treasurer's office and the boards and authorities the Treasurer chairs; Secretary of State; Attorney
       General: Department of Justice; Superintendent of Public Instruction: Department of Education; Board of
       Equalization members: the Board) within 12 months before that department
       (a) awarded it a grant or loan (California Grants Portal; dated by project start), or
       (b) paid it (Open FI$Cal vendor payments, which include grants; timed by month, July 2021 on)
  awg  the same for the Governor and every executive-branch department. The Governor appoints department heads
       but rarely picks grantees or vendors, so this weaker link is kept apart.

    python -m influence.patterns_awards graph.db OUT grants.duckdb [fiscal.duckdb]

OUT must hold ids.txt.gz from influence.export_full. Writes OUT/patterns.aw.json and OUT/patterns.awg.json:
{"key", "title", "desc", "top": [[row, amount, text]], "p": {row: {"n", "a", "rows": [[text, filing_id,
other_row, amount]]}}}; each row sits under both the giver and the official, amounts are the state money.

Gifts are 'gave' edges into any committee the official controls ('controls' edges). Awards are read from
grants.duckdb; recipients are found through the 'awarded' edges' aliases when the graph has them, else by
name the way Graph.org matches (same-name committee or firm, then organization). Vendor payments are the
graph's state_paid edges, timed month by month from fiscal.duckdb (default: ../fiscal/fiscal.duckdb next to
grants.duckdb); without it, part (b) is skipped.
"""
import json
import os
import re
import sqlite3
import sys
import time
from collections import defaultdict
from datetime import date, timedelta

import duckdb

from .load_grants import BONDS, TAX_BREAK, WORDS, award_date, dept_words, match_unit
from .normalize import clean, org_key
from .patterns import row_ids

WINDOW = timedelta(days=365)
MIN_MONEY = 10_000  # an award, or the payments after gifts, must reach this
KEEP = 12          # rows kept per name
TOP = 40
TREASURER_UNITS = {"0950", "0954", "0956", "0959", "0968", "0971", "0974", "0977", "0981", "0984", "0985", "0989"}
UNIT_NAME = {
    "0840": "State Controller's Office", "0845": "Department of Insurance", "0860": "State Board of Equalization",
    "0890": "Secretary of State's office", "6100": "Department of Education", "0950": "State Treasurer's Office",
    "0954": "ScholarShare Investment Board", "0956": "California Debt and Investment Advisory Commission",
    "0959": "California Debt Limit Allocation Committee", "0968": "California Tax Credit Allocation Committee",
    "0971": "California Alternative Energy and Advanced Transportation Financing Authority",
    "0974": "California Pollution Control Financing Authority", "0977": "California Health Facilities Financing Authority",
    "0981": "California ABLE Act Board", "0984": "CalSavers Retirement Savings Board",
    "0985": "California School Finance Authority", "0989": "California Educational Facilities Authority",
    "0500": "Governor's Office", "0690": "Governor's Office of Emergency Services", "3540": "CAL FIRE",
    "3360": "California Energy Commission", "2720": "California Highway Patrol",
    "0509": "Governor's Office of Business and Economic Development", "0511": "Government Operations Agency",
    "0515": "Business, Consumer Services and Housing Agency", "0559": "Labor and Workforce Development Agency",
    "0552": "Office of the Inspector General", "0750": "Lieutenant Governor's office", "0280": "Commission on Judicial Performance",
    "1703": "California Privacy Protection Agency", "2120": "Alcoholic Beverage Control Appeals Board",
    "2665": "High-Speed Rail Authority", "2667": "High-Speed Rail Authority's inspector general",
    "3355": "Office of Energy Infrastructure Safety", "3820": "San Francisco Bay Conservation and Development Commission",
    "3980": "Office of Environmental Health Hazard Assessment", "4120": "Emergency Medical Services Authority",
    "5170": "State Independent Living Council", "6445": "California Institute for Regenerative Medicine",
    "6870": "Community Colleges Board of Governors", "7300": "Agricultural Labor Relations Board",
    "7600": "California Department of Tax and Fee Administration", "8120": "Commission on Peace Officer Standards and Training",
    "8825": "Commission on Asian and Pacific Islander American Affairs", "8885": "Commission on State Mandates",
    "8880": "Department of FI$Cal", "6240": "California School for the Deaf, Fremont", "6250": "California School for the Deaf, Riverside",
    "6255": "California State Summer School for the Arts", "8385": "California Citizens Compensation Commission",
}
NO_THE = ("cal fire", "calsavers", "scholarshare", "first 5", "exposition park", "special resources", "diagnostic centers",
          "judicial branch", "lieutenant governor's")
# Office -> the departments it runs (FI$Cal business units; award department names as words, see dept_words),
# and who held it: name, CAL-ACCESS candidate filer ids, first and last day in office (None = still in office).
# Checked by hand in graph.db, Dec 2026: each filer id is the candidate node controlling that person's
# committees for the office (Lara 1304215 "Lara for Insurance Commissioner 2022"; Ted Gaines is "Edward Moore
# Gaines" 1265444; Tony Vazquez is "Antonio Vazquez" 1005783; Mike Schaefer is "J. Michael Schaefer" 1402442).
OFFICES = [
    dict(key="ins", title="Insurance Commissioner", runs="the Department of Insurance", units={"0845"},
         words={"INSURANCE"}, holders=[("Ricardo Lara", ["1304215"], "2019-01-07", None)]),
    dict(key="sco", title="Controller", runs="the State Controller's Office", units={"0840"}, words={"CONTROLLER"},
         holders=[("Betty Yee", ["1273041"], "2015-01-05", "2023-01-01"),
                  ("Malia Cohen", ["1393661"], "2023-01-02", None)]),
    dict(key="sto", title="Treasurer", runs="the Treasurer's office and the authorities the Treasurer chairs",
         units=TREASURER_UNITS, words={"TREASURER"}, holders=[("Fiona Ma", ["1261661"], "2019-01-07", None)]),
    dict(key="sos", title="Secretary of State", runs="the Secretary of State's office", units={"0890"},
         words={"SECRETARY"}, holders=[("Alex Padilla", ["1278243"], "2015-01-05", "2021-01-18"),
                                        ("Shirley Weber", ["1342820"], "2021-01-29", None)]),
    dict(key="ag", title="Attorney General", runs="the Department of Justice", units=set(), words={"JUSTICE"},
         holders=[("Xavier Becerra", ["1003436"], "2017-01-24", "2021-03-18"),
                  ("Rob Bonta", ["1339733"], "2021-04-23", None)]),
    dict(key="spi", title="Superintendent of Public Instruction", runs="the Department of Education", units={"6100"},
         words={"EDUCATION"}, holders=[("Tony Thurmond", ["1295704"], "2019-01-07", None)]),
    dict(key="boe", title="Board of Equalization member", runs="the State Board of Equalization", units={"0860"},
         words={"BOARD EQUALIZATION"},
         holders=[("Ted Gaines", ["1265444"], "2019-01-07", None), ("Malia Cohen", ["1393661"], "2019-01-07", "2023-01-01"),
                  ("Sally Lieber", ["1231723"], "2023-01-02", None), ("Tony Vazquez", ["1005783"], "2019-01-07", None),
                  ("Mike Schaefer", ["1402442"], "2019-01-07", None)]),
]
GOVERNOR = dict(key="gov", title="Governor", runs="executive-branch departments", units=None, words=None,
                holders=[("Gavin Newsom", ["1308192"], "2019-01-07", None)])
# Not the Governor's: courts, the Lieutenant Governor, offices run by the officials above, and independent or
# legislative bodies (redistricting and pay commissions, FPPC, Little Hoover, Senior Legislature, Law Revision
# Commission, the stem cell institute, State Lands Commission, high-speed rail inspector general).
NOT_GOVERNOR = {"0250", "0280", "0750", "0911", "8385", "8620", "8780", "4185", "8830", "6445", "3560", "2667"}
# Project rule: these givers are left out of the pattern entirely (chambers of commerce and their PACs or
# foundations, and the Bollinger Government Affairs lobbying firm, CAL-ACCESS filer 1415775).
LEAVE_OUT = re.compile(r"\bCHAMBER\b|\bCHAMBERS OF\b|CHAMBERPAC|CALASIAN|SACASIAN|\bBOLLINGER\b")
LEAVE_OUT_IDS = {"1415775", "1342955"}

T0 = time.time()


def log(*a):
    print(f"{time.time() - T0:6.0f}s", *a, flush=True)


def d(s):
    s = str(s or "")[:10]
    try:
        return date(int(s[:4]), int(s[5:7]), int(s[8:10]))
    except ValueError:
        return None


def mdy(x):
    return f"{x.month}/{x.day}/{x.year}"


def my(x):
    return f"{x.month}/{x.year}"


def usd(x):
    return f"${round(x):,}"


KEEP_CAPS = {"LLC", "LLP", "LP", "PAC", "II", "III", "IV", "CA", "USA", "US", "UC", "CSU", "LA", "SF", "JPA", "YMCA",
             "NAACP", "SEIU", "AFSCME", "PG", "AT", "IBEW", "CTA", "CFT", "UFCW", "AFL", "CIO", "IUOE", "MD", "DBA", "NA"}
SMALL = {"OF", "AND", "FOR", "THE", "TO", "IN", "ON", "AT", "BY", "A", "AN", "OR"}


def nice(name):
    """Readable name: CAL-ACCESS 'MA FOR STATE TREASURER 2022; FIONA' -> 'Fiona Ma for State Treasurer 2022'."""
    s = re.sub(r"\s+", " ", (name or "").strip())
    if s.count(";") == 1:
        head, tail = s.split(";")
        # "NEWSOM'S BALLOT MEASURE COMMITTEE; YES ON 50, THE ..., GOVERNOR": the name it has today; keep the
        # lasting part ("Governor Newsom's Ballot Measure Committee") so an older gift does not read as "Yes on 50"
        s = f"{tail.split(',')[-1].strip()} {head.strip()}"
    if re.search(r"[a-z]", s):
        return s

    def word(w, first):
        core = re.sub(r"[^A-Z0-9&]", "", w)
        if core in KEEP_CAPS or ("&" in core and len(core) <= 5) or (
                core.isalpha() and len(core) <= 3 and not re.search(r"[AEIOUY]", core)):
            return w
        if not first and core in SMALL:
            return w.lower()
        return re.sub(r"[A-Za-z][A-Za-z']*", lambda m: m.group(0).capitalize(), w.lower())

    out = []
    for i, w in enumerate(s.split(" ")):
        parts = re.split(r"([-/])", w)   # AFL-CIO, PG&E/Edison
        out.append("".join(p if p in "-/" else word(p, i == 0 and j == 0) for j, p in enumerate(parts)))
    return " ".join(out)


def find_holder(g, name, filer_ids):
    """Candidate node of one officeholder: by CAL-ACCESS filer id, checked against the last name."""
    last = clean(name).split()[-1]
    for fid in filer_ids:
        r = g.execute("SELECT id, name FROM entities WHERE kind = 'candidate' AND norm = ?", (fid,)).fetchone()
        if r and last in clean(r[1]).split():
            return r[0]
    # fallback: the one candidate, with this first and last name, controlling a committee named for the person
    first = clean(name).split()[0]
    ids = set()
    for c, cn in g.execute("""SELECT DISTINCT k.id, k.name FROM entities m
                               JOIN links l ON l.dst = m.id AND l.type = 'controls' JOIN entities k ON k.id = l.src
                               WHERE m.kind = 'committee' AND k.kind = 'candidate' AND upper(m.name) LIKE ?""",
                           (f"%{last}%",)):
        if {first, last} <= set(clean(cn).split()):
            ids.add(c)
    return ids.pop() if len(ids) == 1 else None


def gifts_to(g, cand):
    """(giver, amount, date, filing id, committee name) for every gift into a committee the candidate controls."""
    cmtes = [c for (c,) in g.execute("SELECT dst FROM links WHERE src = ? AND type = 'controls'", (cand,))]
    if not cmtes:
        return [], 0
    own = set(cmtes) | {cand}
    names = {c: n for c, n in g.execute(f"SELECT id, name FROM entities WHERE id IN ({','.join(map(str, cmtes))})")}
    out = []
    for src, dst, amt, dt, fid, kind in g.execute(f"""
            SELECT x.src, x.dst, x.amount, x.date, x.filing_id, e.kind FROM edges x JOIN entities e ON e.id = x.src
            WHERE x.type = 'gave' AND x.dst IN ({','.join(map(str, cmtes))}) AND x.amount > 0 AND x.date IS NOT NULL"""):
        if src in own or kind == "person":   # people are never vendors or (here) grant recipients
            continue
        when = d(dt)
        if when:
            out.append((src, amt, when, fid or None, names.get(dst, "")))
    return out, len(cmtes)


def poss(name):
    return f"{name}'" if name.endswith("s") else f"{name}'s"


def gift_phrase(gs, label):
    """'$5,000 to Treasurer Fiona Ma's committee (Fiona Ma for Lieutenant Governor 2026) on 3/2/2024'."""
    tot = sum(x[1] for x in gs)
    if len(gs) == 1:
        return f"{usd(tot)} to {poss(label)} committee ({nice(gs[0][4])}) on {mdy(gs[0][2])}"
    first, last = min(x[2] for x in gs), max(x[2] for x in gs)
    cm = {x[4] for x in gs}
    which = f"committee ({nice(cm.pop())})" if len(cm) == 1 else "committees"
    when = f"on {mdy(first)}" if first == last else f"between {mdy(first)} and {mdy(last)}"
    return f"{usd(tot)} in {len(gs)} gifts to {poss(label)} {which} {when}"


def spelled(fiscal_name):
    """FI$Cal's 30-character names with the abbreviations spelled out: 'Dept of Tax and Fee Admin'."""
    out = []
    for w in fiscal_name.split():
        full = WORDS.get(re.sub(r"[^A-Z]", "", w.upper()))
        out.append(full.capitalize() if full and w.upper().strip(".") != "CA" else ("California" if w == "CA" else w))
    return " ".join(out)


def what_award(project, program):
    """'for "AirCarbon Manufacturing" under the Sales Tax Exclusion (STE) Program, a sales tax exclusion ...'."""
    project, program = (project or "").strip(), (program or "").strip()
    kind = (", conduit bond financing the borrower repays rather than a state grant," if BONDS.search(program) else
            ", a sales tax exclusion rather than a cash grant," if TAX_BREAK.search(program) else "")
    prog = program if program.lower().startswith("the ") else f"the {program}"
    if project and program and clean(project) != clean(program) and clean(project) not in clean(program):
        p = project if len(project) <= 90 else project[:88] + "…"
        return f'for "{p}" under {prog}{kind or ","}'
    return f"under {prog if program else project}{kind or ','}"


def spending(cat):
    """FI$Cal account category in plain words: 'Consulting & Professional Svcs' -> 'consulting and professional services'."""
    return (cat or "other spending").replace("&", "and").replace("Svcs", "Services").strip().lower()


def main(argv=None):
    a = argv or sys.argv[1:]
    graph, out, grants = a[:3]
    fiscal = a[3] if len(a) > 3 else os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(grants))),
                                                  "fiscal", "fiscal.duckdb")
    g = sqlite3.connect(f"file:{graph}?mode=ro", uri=True)
    R = row_ids(out)
    log(f"{len(R):,} rows in the export")

    # ---- departments: FI$Cal business units in the graph, award departments, and who runs each ----
    unit_node = {}
    for eid, norm, nm in g.execute("SELECT id, norm, name FROM entities WHERE kind = 'agency' AND norm LIKE 'ca:%'"):
        if re.fullmatch(r"ca:\d{4}", norm):
            unit_node[norm[3:]] = (eid, nm)
    unit_names = {bu: nm for bu, (_, nm) in unit_node.items()}
    gr = duckdb.connect(grants, read_only=True)
    awards = gr.execute("""SELECT award_id, department, project, program, recipient, recipient_type, amount,
                                  CAST(start_date AS VARCHAR), CAST(published AS VARCHAR)
                           FROM awards WHERE status = 'publish' AND amount > 0""").fetchall()
    dept_unit = {dn: match_unit(dn, unit_names) for dn in {x[1] for x in awards}}
    unit_label = dict(UNIT_NAME)
    for dn, bu in dept_unit.items():   # the portal spells department names out; FI$Cal cuts them at 30 characters
        if bu and bu not in unit_label:
            unit_label[bu] = dn.replace("CA ", "California ", 1) if dn.startswith("CA ") else dn

    def office_of_unit(bu):
        for o in OFFICES:
            if bu in o["units"]:
                return o
        return None if bu in NOT_GOVERNOR else GOVERNOR

    def office_of_dept(dn):
        bu = dept_unit.get(dn)
        if bu:
            return office_of_unit(bu)
        w = " ".join(dept_words(dn))
        for o in OFFICES:
            if w in o["words"]:
                return o
        return GOVERNOR

    def dept_label(bu=None, dn=None):
        nm = unit_label.get(bu) if bu else None
        nm = nm or dn or spelled(unit_names.get(bu, ""))
        nm = re.sub(r"\s*\(Office of the Attorney General\)", "", nm)
        return nm if nm.lower().startswith(("the ",) + NO_THE) else f"the {nm}"

    # ---- officeholders, their committees and the gifts they took from organizations ----
    holders = []      # (office, name, cand id, start, end, gifts by giver)
    for o in OFFICES + [GOVERNOR]:
        for name, fids, start, end in o["holders"]:
            cand = find_holder(g, name, fids)
            if cand is None:
                log(f"  NOT FOUND: {o['title']} {name}")
                continue
            gs, ncm = gifts_to(g, cand)
            by = defaultdict(list)
            for x in gs:
                by[x[0]].append(x)
            holders.append((o, name, cand, d(start), d(end) if end else date(2100, 1, 1), by))
            log(f"  {o['title']} {name}: candidate {cand} ({g.execute('SELECT name FROM entities WHERE id=?', (cand,)).fetchone()[0]}), "
                f"{ncm} committees, {len(gs):,} gifts from {len(by):,} organizations and committees")
    givers = set().union(*(h[5].keys() for h in holders))
    kinds = {}
    names = {}
    left_out = set()
    for chunk in range(0, len(givers), 5000):
        ids = list(givers)[chunk:chunk + 5000]
        for eid, k, nm, ext in g.execute(f"SELECT id, kind, name, ext_id FROM entities WHERE id IN ({','.join(map(str, ids))})"):
            kinds[eid], names[eid] = k, nm
            if LEAVE_OUT.search((nm or "").upper()) or (ext or "") in LEAVE_OUT_IDS:
                left_out.add(eid)
    givers -= left_out
    log(f"  {len(left_out):,} givers left out by project rule (chambers of commerce, one lobbying firm)")

    # ---- (a) grant awards: recipient -> graph node ----
    has_awarded = g.execute("SELECT 1 FROM edges WHERE type = 'awarded' LIMIT 1").fetchone() is not None
    node_of = {}
    if has_awarded:
        for raw, eid in g.execute("""SELECT a.raw_name, a.entity_id FROM aliases a JOIN entities e ON e.id = a.entity_id
                                     WHERE a.source = 'grants' AND e.kind != 'person'"""):
            node_of[raw] = eid
        how = "the graph's awarded edges"
    else:
        alias = {}
        for kind in ("committee", "firm"):   # Graph.org prefers a same-name committee or firm
            for eid, nm in g.execute("SELECT id, name FROM entities WHERE kind = ?", (kind,)):
                alias.setdefault(org_key(nm), eid)
        want = {org_key(x[4]) for x in awards if x[5] != "Individual"}
        orgs = {}
        for norm, eid in g.execute("SELECT norm, id FROM entity_keys WHERE kind = 'org'"):
            if norm in want:
                orgs[norm] = eid
        for x in awards:
            if x[5] != "Individual" and x[4] not in node_of:
                k = org_key(x[4])
                node_of[x[4]] = alias.get(k) or orgs.get(k)
        how = "name matching (the graph has no awarded edges yet)"
    log(f"(a) {len(awards):,} awards; recipients found through {how}")

    hits = {"aw": [], "awg": []}     # (giver, holder, kind, payload)
    for aid, dn, project, program, rcp, rtype, amt, start, pub in awards:
        if rtype == "Individual":
            continue
        giver = node_of.get(rcp)
        if giver is None or giver not in givers or amt < MIN_MONEY:
            continue
        when = d(award_date(start, pub))
        o = office_of_dept(dn)
        if not when or o is None:
            continue
        for h in holders:
            if h[0] is not o or not (h[3] <= when <= h[4]) or giver not in h[5]:
                continue
            gs = [x for x in h[5][giver] if when - WINDOW <= x[2] <= when]
            if gs:
                hits["awg" if o is GOVERNOR else "aw"].append(
                    (giver, h, "a", dict(award=aid, dept=dn, bu=dept_unit.get(dn), project=project, program=program,
                                         amount=amt, when=when, gifts=gs)))
    log(f"  award hits: {len(hits['aw']):,} direct, {len(hits['awg']):,} Governor")

    # ---- (b) vendor payments ----
    if os.path.exists(fiscal):
        paid = defaultdict(set)    # vendor -> business units that paid it (state_paid edges)
        node_unit = {eid: bu for bu, (eid, _) in unit_node.items()}
        for src, dst in g.execute("SELECT src, dst FROM edges WHERE type = 'state_paid'"):
            if dst in givers and src in node_unit:
                paid[dst].add(node_unit[src])
        raw = defaultdict(list)
        if paid:
            for eid, nm in g.execute(f"""SELECT entity_id, raw_name FROM aliases WHERE source = 'fiscal'
                                         AND entity_id IN ({','.join(map(str, paid))})"""):
                raw[eid].append(nm)
        pairs = [(bu, nm, eid) for eid, bus in paid.items() for bu in bus for nm in raw[eid]]
        f = duckdb.connect(fiscal, read_only=True)
        import pandas as pd
        f.register("want_df", pd.DataFrame(pairs or [("", "", 0)], columns=["bu", "vendor", "eid"]))
        f.execute("CREATE TEMP TABLE want AS SELECT bu, vendor, CAST(eid AS BIGINT) eid FROM want_df")
        months = defaultdict(list)    # (vendor, unit) -> [(month, last payment date, amount, {category: amount})]
        for eid, bu, m, last, amt, cats in f.execute("""
                WITH c AS (SELECT w.eid, w.bu, date_trunc('month', r.first_date) m, r.category, max(r.last_date) last,
                                  sum(r.total) amt
                           FROM raw r JOIN want w ON w.bu = r.business_unit AND w.vendor = r.vendor GROUP BY 1, 2, 3, 4)
                SELECT eid, bu, m, max(last), sum(amt), list([category, CAST(amt AS VARCHAR)])
                FROM c GROUP BY 1, 2, 3 ORDER BY 1, 2, 3""").fetchall():
            months[(eid, bu)].append((m, last, amt, {c: float(v) for c, v in cats}))
        f.close()
        log(f"(b) {len(paid):,} givers were also paid by a department; {len(pairs):,} department-vendor spellings")
        for (eid, bu), ms in months.items():
            o = office_of_unit(bu)
            if o is None:
                continue
            for h in holders:
                if h[0] is not o or eid not in h[5]:
                    continue
                term = [x for x in ms if h[3] <= x[1] <= h[4]]
                gs = h[5][eid]
                hit, used, cat = [], set(), defaultdict(float)
                for m, last, amt, cats in term:
                    near = [x for x in gs if last - WINDOW <= x[2] <= last]
                    if near:
                        hit.append((m, last, amt))
                        used.update(near)
                        for c, v in cats.items():
                            cat[c] += v
                total = sum(x[2] for x in hit)
                if hit and total >= MIN_MONEY:
                    hits["awg" if o is GOVERNOR else "aw"].append(
                        (eid, h, "b", dict(bu=bu, amount=total, months=hit, term_total=sum(x[2] for x in term),
                                           category=max(cat, key=cat.get), gifts=sorted(used, key=lambda x: x[2]))))
        log(f"  payment hits: {sum(1 for x in hits['aw'] if x[2] == 'b'):,} direct, "
            f"{sum(1 for x in hits['awg'] if x[2] == 'b'):,} Governor")
    else:
        log(f"(b) skipped: {fiscal} not found")

    # ---- write ----
    os.makedirs(out, exist_ok=True)
    titles = {
        "aw": ("Money near state awards",
               "Gifts to the campaign committees of the statewide official who runs a department (Insurance "
               "Commissioner, Controller, Treasurer and the authorities the Treasurer chairs, Secretary of State, "
               "Attorney General, Superintendent of Public Instruction, Board of Equalization members) within 12 "
               "months before that department awarded the giver a grant or loan (by project start date, California "
               "Grants Portal) or paid it (by month, Open FI$Cal, July 2021 on). Big grantees and "
               "contractors often give to many officials, and most awards follow competitive or formula rules run by "
               "staff; departments report awards up to a year late, so 2025-26 is incomplete, and some Treasurer "
               "authority awards are bond financings or tax exclusions rather than state money."),
        "awg": ("Money near state awards: the Governor",
                "Gifts to the Governor's campaign and ballot measure committees within 12 months before an "
                "executive-branch department awarded the giver a grant or loan (by project start date, California "
                "Grants Portal) or paid it (by month, Open FI$Cal, July 2021 on). This is a weaker link "
                "than the one-official departments: the Governor appoints department heads but rarely picks grantees "
                "or vendors, and large organizations give to the Governor and do business with the state as a matter "
                "of course; departments report awards up to a year late, so 2025-26 is incomplete."),
    }
    for key, (title, desc) in titles.items():
        P = defaultdict(lambda: [0, 0.0, []])
        pairs = defaultdict(lambda: [0.0, 0, defaultdict(float), set(), None, None])   # (giver, holder) -> money, cases, money by department, gifts, holder, text
        for giver, h, kind, x in hits[key]:
            o, who, cand = h[0], h[1], h[2]
            gname = nice(names.get(giver, ""))
            gs = x["gifts"]
            top_gift = max(gs, key=lambda y: (y[1], y[2]))
            gave = gift_phrase(gs, f"{o['title']} {who}")
            gave_them = gift_phrase(gs, who)
            if kind == "a":
                dl = dept_label(x["bu"], x["dept"])
                gov = ", an executive-branch department under the Governor," if o is GOVERNOR else ""
                tail = f"{dl}{gov} awarded {{}} {usd(x['amount'])} {what_award(x['project'], x['program'])} starting {mdy(x['when'])}."
                when = x["when"]
            else:
                dl = dept_label(x["bu"])
                gov = ", an executive-branch department under the Governor," if o is GOVERNOR else ""
                ms = x["months"]
                span = my(ms[0][0]) if ms[0][0] == ms[-1][0] else f"{my(ms[0][0])} to {my(ms[-1][0])}"
                of = (f", of {usd(x['term_total'])} it paid while {who} was {o['title']}"
                      if x["term_total"] > x["amount"] * 1.05 else "")
                tail = (f"within 12 months after a gift, {dl}{gov} paid {{}} {usd(x['amount'])} ({span}, mostly "
                        f"{spending(x['category'])}){of}.")
                when = ms[-1][1]
            mine = f"Gave {gave}; {tail.format('it')}"
            theirs = f"{gname} gave {gave_them}; {tail.format(gname)}"
            amt = round(x["amount"])
            fid = top_gift[3]
            for r, text, other in ((R.get(giver), mine, R.get(cand)), (R.get(cand), theirs, R.get(giver))):
                if r is None:
                    continue
                slot = P[r]
                slot[0] += 1
                slot[1] += amt
                slot[2].append((amt, when, [text, fid, other, amt]))
            pr = pairs[(giver, who)]
            pr[0] += amt
            pr[1] += 1
            pr[2][dl] += amt
            pr[3].update(gs)
            pr[4] = h
            pr[5] = mine
        top = []
        for (giver, who), (money, n, units, gave_set, h, one) in sorted(pairs.items(), key=lambda kv: -kv[1][0]):
            r = R.get(giver)
            if r is None:
                continue
            if n == 1:
                text = f"{nice(names.get(giver, ''))}: {one[0].lower()}{one[1:]}"
            else:
                gave_amt = sum(y[1] for y in gave_set)
                big = sorted(units, key=lambda u: -units[u])
                where = ", ".join(big) if len(big) <= 3 else f"{', '.join(big[:3])} and {len(big) - 3} more"
                text = (f"{nice(names.get(giver, ''))}: gave {usd(gave_amt)} to {poss(h[0]['title'] + ' ' + who)} "
                        f"committees within 12 months before {n} awards or payment streams totaling {usd(money)} "
                        f"from {where}")
            top.append([r, round(money), text])
            if len(top) >= TOP:
                break
        doc = {"key": key, "title": title, "desc": desc, "top": top,
               "p": {str(r): {"n": n, "a": round(a), "rows": [x[2] for x in sorted(rows, key=lambda y: (-y[0], y[1]))[:KEEP]]}
                     for r, (n, a, rows) in P.items()}}
        path = os.path.join(out, f"patterns.{key}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, ensure_ascii=False, separators=(",", ":"))
        log(f"wrote {path}: {len(hits[key]):,} cases, {len(pairs):,} giver-official pairs, {len(P):,} names, "
            f"{os.path.getsize(path) / 1e3:,.0f} KB")
        for o in OFFICES + [GOVERNOR]:
            cases = [x for x in hits[key] if x[1][0] is o]
            if cases:
                log(f"    {o['title']}: {sum(1 for x in cases if x[2] == 'a'):,} awards "
                    f"${sum(x[3]['amount'] for x in cases if x[2] == 'a'):,.0f}; "
                    f"{sum(1 for x in cases if x[2] == 'b'):,} vendor pairs ${sum(x[3]['amount'] for x in cases if x[2] == 'b'):,.0f}")


if __name__ == "__main__":
    main()
