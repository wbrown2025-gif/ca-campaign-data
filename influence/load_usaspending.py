"""Federal awards to California recipients, from USAspending.gov (stage with influence.stage_usaspending).

  federal agency -> recipient   awarded: one edge per fiscal year and award type group. Amount = obligations
                                in that fiscal year; date = fiscal year end (FY2024 -> 2024-09-30); category
                                "Federal contract", "Federal grant", "Federal loan" or "Federal direct payment";
                                note = the largest awards behind the link (description, award id, program).
Agencies: a sub-agency with a distinctive name is its own node (Navy, NIH, FEMA, FTA ...), keyed like the
federal bodies load_lda makes ("us:" + the LDA spelling, e.g. "Natl Institutes of Health (NIH)") when the
names agree, so a client that lobbied an agency and was paid by it shows both links on one node. Generic
offices ("Departmental Offices", "Assistant Secretary for ...", "Office of the Secretary") roll up to their
department and are named in the note.
Recipients join the graph's organizations by normalized name, also trying USAspending's inverted forms
("LOS ANGELES, COUNTY OF" -> "COUNTY OF LOS ANGELES", "REGENTS OF THE UNIVERSITY OF CALIFORNIA, THE").
Kept: recipients already in the graph ($10,000+ over FY2020-26) and new ones with $1M+. The stage only has
amounts at or above its floors per agency list and year ($10,000; direct payments $25,000; loans $150,000).
Left out: redacted or aggregated records and individuals, State of California departments (formula money
to the state itself) unless the department is a lobbying client in the graph (High-Speed Rail Authority,
Water Resources); UC, CSU and other campuses stay, and so do the counties, cities, transit districts,
tribes and nonprofits USAspending also files as "regional and state government" (state_body tells them
apart by name). Fiscal years whose net is zero or a de-obligation are left out too.
Loan amounts are the subsidy cost USAspending reports (about the face value for 2020-21 PPP loans).
"""
import re
from collections import Counter, defaultdict

import duckdb

from .normalize import JUNK_EMPLOYERS, clean, first_name, org_key

U = "usaspending"
CATEGORY = {"contracts": "Federal contract", "grants": "Federal grant", "loans": "Federal loan",
            "direct_payments": "Federal direct payment"}
# Not organizations: USAspending's stand-ins for individuals and aggregated payments
SKIP = re.compile(r"^(REDACTED DUE TO PII|MULTIPLE RECIPIENTS|MULTIPLE FOREIGN RECIPIENTS|PRIVATE INDIVIDUAL|"
                  r"INDIVIDUAL RECIPIENTS?|MISCELLANEOUS FOREIGN AWARDEES|UNKNOWN|NONE|NOT APPLICABLE|N/?A)\b")
# Two or three words with none of these, matching a person already in the graph: an individual (sole proprietor)
ORG_WORDS = re.compile(r"\b(INC|INCORPORATED|LLC|CORP|CORPORATION|CO|COMPANY|LTD|LP|LLP|PC|APC|PLLC|PA|DBA|GROUP|"
                       r"ASSOCIATES|ASSOCIATION|AND|OF|THE|FOR|BANK|COUNTY|CITY|TOWN|TRUST|FUND|FOUNDATION|CENTER|"
                       r"SERVICES?|INDUSTRIES|ENTERPRISES|HOLDINGS|PARTNERS|FARMS?|RANCH|DAIRY|VINEYARDS?|NURSERY|"
                       r"CONSTRUCTION|CONTRACTING|ELECTRIC|PLUMBING|DENTAL|MEDICAL|CLINIC|LAW|STUDIOS?|DESIGN|CONSULTING|"
                       r"SYSTEMS|TECHNOLOGIES|SOLUTIONS|TRIBE|BAND|NATION|RANCHERIA|DISTRICT|AUTHORITY|SCHOOL|COLLEGE|"
                       r"ENGINEERING|CHURCH|PARISH|MINISTRIES|PIZZA|FITNESS|RESTAURANT|CAFE|MARKET|MOTORS|"
                       r"COMMUNITY)\b|^(ST|SAINT|LOS|LAS|EL|SAN|SANTA) ")
# State-government recipients that are campuses, hospitals or research arms rather than departments
CAMPUS = re.compile(r"\b(UNIVERSITY|UNIV|COLLEGE|REGENTS|INSTITUTE OF TECHNOLOGY|POLYTECHNIC|HOSPITAL|"
                    r"MEDICAL CENTER|HEALTH SYSTEM|FOUNDATION|AUXILIARY|RESEARCH|LABORATORY|CSU|UC)\b")
# USAspending's "regional and state government" list also holds counties, cities, transit and housing
# authorities, tribes and some nonprofits. A State of California body is told apart by its name.
STATE_DEPT = re.compile(r"\bSTATE OF CALIFORNIA\b|\bCALIFORNIA (STATE )?(DEPARTMENT|DEPT)\b|^CA DEPT\b|"
                        r"^DEPARTMENT OF .*\bCALIFORNIA$")
LOCAL = re.compile(r"\b(COUNTY|CITY|TOWN|DISTRICT|TRANSIT|METROPOLITAN|REGIONAL|MUNICIPAL|HOUSING AUTHORITY|"
                   r"HOUSING COMMISSION|DEVELOPMENT AUTHORITY|TRANSPORTATION AUTHORITY|OFFICE OF EDUCATION|"
                   r"ASSOCIATION OF GOVERNMENTS|COUNCIL OF GOVERNMENTS|JOINT POWERS|PORT|AIRPORT|UNIFIED|"
                   r"TRIBE|TRIBAL|RANCHERIA|BAND OF|INDIANS|NATION)\b")
STATE_NAME = re.compile(r"\bCALIFORNIA\b|\bCALIF\b|\bSTATE OF\b|^CA\b|^(DEPARTMENT|OFFICE|BOARD|COMMISSION) OF\b")
NONGOV = re.compile(r"\b(INC|INCORPORATED|CORPORATION|ASSOCIATION|ACADEMY|RIGHTS|LEAGUE|ALLIANCE|COALITION|SOCIETY|NETWORK)\b")


def state_body(name):
    """Name of a State of California department, board or office ("HEALTH CARE SERVICES, CALIFORNIA
    DEPARTMENT OF", "OFFICE OF EMERGENCY SERVICES"), not a county, city, district, tribe or nonprofit."""
    u = re.sub(r"\s+", " ", (name or "").upper()).strip()
    if CAMPUS.search(u) or NONGOV.search(u):
        return False
    if STATE_DEPT.search(u):
        return True
    return not LOCAL.search(u) and bool(STATE_NAME.search(u))


# Sub-agencies that are offices of a department rather than agencies of their own
GENERIC = re.compile(r"^(OFFICE OF (THE )?(SECRETARY|ASSISTANT SECRETARY|UNDER SECRETARY|INSPECTOR GENERAL|CHIEF|"
                     r"PROCUREMENT|ADMINISTRATIVE SERVICES|PARTNERSHIPS)|OFFICE OF INSPECTOR GENERAL|IMMEDIATE OFFICE|"
                     r"DEPARTMENTAL|OFFICES, BOARDS|ASSISTANT SECRETARY|UNDER SECRETARY|DIRECTORY/|"
                     r"TREASURY COMMON SERVICES|PRESIDENT'S COMMITTEE)")

# USAspending agency name (canon form) -> the federal body's name as LDA reports spell it (load_lda nodes)
LDA_NAME = {
    'ADMINISTRATION FOR CHILDREN AND FAMILIES': 'Administration for Children & Families (ACF)',
    'AGENCY FOR HEALTHCARE RESEARCH AND QUALITY': 'Agency for Healthcare Research & Quality (AHRQ)',
    'AGENCY FOR INTERNATIONAL DEVELOPMENT': 'U.S. Agency for International Development (USAID)',
    'BUREAU OF ALCOHOL TOBACCO FIREARMS AND EXPLOSIVES ACQUISITION AND PROPERTY MANAGEMENT DIVISION': 'Bureau of Alcohol Tobacco Firearms & Explosives',
    'BUREAU OF LABOR STATISTICS': 'Bureau of Labor Statistics (BLS)',
    'BUREAU OF LAND MANAGEMENT': 'Bureau of Land Management (BLM)',
    'BUREAU OF RECLAMATION': 'Bureau of Reclamation',
    'CENSUS BUREAU': 'Bureau of the Census',
    'CENTERS FOR DISEASE CONTROL AND PREVENTION': 'Centers For Disease Control & Prevention (CDC)',
    'CENTERS FOR MEDICARE AND MEDICAID SERVICES': 'Centers For Medicare and Medicaid Services (CMS)',
    'CITIZENSHIP AND IMMIGRATION SERVICES': 'Bureau of Citizenship & Immigration Services (BCIS)',
    'COAST GUARD': 'U.S. Coast Guard (USCG)',
    'COMMODITY FUTURES TRADING COMMISSION': 'Commodity Futures Trading Commission (CFTC)',
    'CONSUMER FINANCIAL PROTECTION BUREAU': 'Consumer Financial Protection Bureau (CFPB)',
    'CONSUMER PRODUCT SAFETY COMMISSION': 'Consumer Product Safety Commission (CPSC)',
    'CORPORATION FOR NATIONAL AND COMMUNITY SERVICE': 'Corporation for Natl & Community Service',
    'CUSTOMS AND BORDER PROTECTION': 'U.S. Customs & Border Protection',
    'DEFENSE ADVANCED RESEARCH PROJECTS AGENCY': 'Defense Advanced Research Projects Agency (DARPA)',
    'DEFENSE INFORMATION SYSTEMS AGENCY': 'Defense Information Systems Agency',
    'DEFENSE LOGISTICS AGENCY': 'Defense Logistics Agency',
    'DEFENSE NUCLEAR FACILITIES SAFETY BOARD': 'Defense Nuclear Facilities Safety Board',
    'DEFENSE THREAT REDUCTION AGENCY': 'Defense Threat Reduction Agency (DTRA)',
    'DEPARTMENT OF AGRICULTURE': 'Agriculture, Dept of (USDA)',
    'DEPARTMENT OF AIR FORCE': 'Air Force, Dept of',
    'DEPARTMENT OF ARMY': 'Army, Dept of (Other)',
    'DEPARTMENT OF COMMERCE': 'Commerce, Dept of (DOC)',
    'DEPARTMENT OF DEFENSE': 'Defense, Dept of (DOD)',
    'DEPARTMENT OF EDUCATION': 'Education, Dept of',
    'DEPARTMENT OF ENERGY': 'Energy, Dept of',
    'DEPARTMENT OF HEALTH AND HUMAN SERVICES': 'Health & Human Services, Dept of (HHS)',
    'DEPARTMENT OF HOMELAND SECURITY': 'Homeland Security, Dept of (DHS)',
    'DEPARTMENT OF HOUSING AND URBAN DEVELOPMENT': 'Housing & Urban Development, Dept of (HUD)',
    'DEPARTMENT OF INTERIOR': 'Interior, Dept of (DOI)',
    'DEPARTMENT OF JUSTICE': 'Justice, Dept of (DOJ)',
    'DEPARTMENT OF LABOR': 'Labor, Dept of (DOL)',
    'DEPARTMENT OF NAVY': 'Navy, Dept of',
    'DEPARTMENT OF STATE': 'State, Dept of (DOS)',
    'DEPARTMENT OF TRANSPORTATION': 'Transportation, Dept of (DOT)',
    'DEPARTMENT OF TREASURY': 'Treasury, Dept of',
    'DEPARTMENT OF VETERANS AFFAIRS': 'Veterans Affairs, Dept of (VA)',
    'DRUG ENFORCEMENT ADMINISTRATION': 'Drug Enforcement Administration (DEA)',
    'ECONOMIC DEVELOPMENT ADMINISTRATION': 'Economic Development Administration',
    'ELECTION ASSISTANCE COMMISSION': 'Election Assistance Commission (EAC)',
    'EMPLOYMENT AND TRAINING ADMINISTRATION': 'Employment & Training Administration',
    'ENVIRONMENTAL PROTECTION AGENCY': 'Environmental Protection Agency (EPA)',
    'EQUAL EMPLOYMENT OPPORTUNITY COMMISSION': 'Equal Employment Opportunity Commission (EEOC)',
    'EXECUTIVE OFFICE OF PRESIDENT': 'Executive Office of the President (EOP)',
    'EXPORT IMPORT BANK OF UNITED STATES': 'Export-Import Bank of the United States (EXIM Bank)',
    'FEDERAL AVIATION ADMINISTRATION': 'Federal Aviation Administration (FAA)',
    'FEDERAL BUREAU OF INVESTIGATION': 'Federal Bureau of Investigation (FBI)',
    'FEDERAL COMMUNICATIONS COMMISSION': 'Federal Communications Commission (FCC)',
    'FEDERAL ELECTION COMMISSION': 'Federal Election Commission (FEC)',
    'FEDERAL EMERGENCY MANAGEMENT AGENCY': 'Federal Emergency Management Agency (FEMA)',
    'FEDERAL ENERGY REGULATORY COMMISSION': 'Federal Energy Regulatory Commission (FERC)',
    'FEDERAL HIGHWAY ADMINISTRATION': 'Federal Highway Administration (FHA)',
    'FEDERAL MARITIME COMMISSION': 'Federal Maritime Commission',
    'FEDERAL MOTOR CARRIER SAFETY ADMINISTRATION': 'Federal Motor Carrier Safety Administration',
    'FEDERAL PRISON SYSTEM BUREAU OF PRISONS': 'Bureau of Prisons (BOP)',
    'FEDERAL RAILROAD ADMINISTRATION': 'Federal Railroad Administration',
    'FEDERAL TRADE COMMISSION': 'Federal Trade Commission (FTC)',
    'FEDERAL TRANSIT ADMINISTRATION': 'Federal Transit Administration (FTA)',
    'FISH AND WILDLIFE SERVICE': 'U.S. Fish & Wildlife Service (USFWS)',
    'FOOD AND DRUG ADMINISTRATION': 'Food & Drug Administration (FDA)',
    'FOREST SERVICE': 'U.S. Forest Service',
    'GAO EXCEPT COMPTROLLER GENERAL': 'Government Accountability Office (GAO)',
    'GENERAL SERVICES ADMINISTRATION': 'General Services Administration (GSA)',
    'GEOLOGICAL SURVEY': 'U.S. Geological Survey (USGS)',
    'GOVERNMENT ACCOUNTABILITY OFFICE': 'Government Accountability Office (GAO)',
    'HEALTH RESOURCES AND SERVICES ADMINISTRATION': 'Health Resources & Services Administration (HRSA)',
    'IMMEDIATE OFFICE OF SECRETARY OF DEFENSE': 'Office of the Secretary of Defense',
    'IMMIGRATION AND CUSTOMS ENFORCEMENT': 'U.S. Immigration & Customs Enforcement (ICE)',
    'INDIAN HEALTH SERVICE': 'Indian Health Service',
    'INSTITUTE OF MUSEUM AND LIBRARY SERVICES': 'Institute of Museum and Library Services (IMLS)',
    'INTERNAL REVENUE SERVICE': 'Internal Revenue Service (IRS)',
    'INTERNATIONAL DEVELOPMENT FINANCE CORPORATION': 'U.S. International Development Finance Corporation (DFC)',
    'INTERNATIONAL TRADE ADMINISTRATION': 'Intl Trade Administration (ITA)',
    'INTERNATIONAL TRADE COMMISSION': 'U.S. International Trade Commission (ITC)',
    'MARITIME ADMINISTRATION': 'Maritime Administration (MARAD)',
    'MARSHALS SERVICE': 'U.S. Marshals Service',
    'MINORITY BUSINESS DEVELOPMENT AGENCY': 'Minority Business Development Agency',
    'NATIONAL AERONAUTICS AND SPACE ADMINISTRATION': 'Natl Aeronautics & Space Administration (NASA)',
    'NATIONAL CREDIT UNION ADMINISTRATION': 'Natl Credit Union Administration (NCUA)',
    'NATIONAL ENDOWMENT FOR ARTS': 'Natl Endowment for the Arts',
    'NATIONAL ENDOWMENT FOR HUMANITIES': 'Natl Endowment for the Humanities',
    'NATIONAL GEOSPATIAL INTELLIGENCE AGENCY': 'Natl Geospatial Intelligence Agency',
    'NATIONAL HIGHWAY TRAFFIC SAFETY ADMINISTRATION': 'Natl Highway Traffic Safety Administration (NHTSA)',
    'NATIONAL INSTITUTE OF STANDARDS AND TECHNOLOGY': 'Natl Institute of Standards & Technology (NIST)',
    'NATIONAL INSTITUTES OF HEALTH': 'Natl Institutes of Health (NIH)',
    'NATIONAL OCEANIC AND ATMOSPHERIC ADMINISTRATION': 'Natl Oceanic & Atmospheric Administration (NOAA)',
    'NATIONAL PARK SERVICE': 'Natl Park Service (NPS)',
    'NATIONAL SCIENCE FOUNDATION': 'Natl Science Foundation (NSF)',
    'NATIONAL TELECOMMUNICATIONS AND INFORMATION ADMINISTRATION': 'Natl Telecommunications & Information Administration (NTIA)',
    'NATIONAL TRANSPORTATION SAFETY BOARD': 'Natl Transportation Safety Board (NTSB)',
    'NUCLEAR REGULATORY COMMISSION': 'Nuclear Regulatory Commission (NRC)',
    'OCCUPATIONAL SAFETY AND HEALTH ADMINISTRATION': 'Occupational Safety & Health Administration (OSHA)',
    'OFFICE OF COMPTROLLER OF CURRENCY': 'Office of the Comptroller of the Currency (OCC)',
    'OFFICE OF JUSTICE PROGRAMS': 'Office of Justice Program',
    'OFFICE OF NATIONAL DRUG CONTROL POLICY': 'Office of Natl Drug Control Policy (NDCP)',
    'OFFICE OF PERSONNEL MANAGEMENT': 'Office of Personnel Management (OPM)',
    'OFFICE OF SURFACE MINING RECLAMATION AND ENFORCEMENT': 'Office of Surface Mining Reclamation & Enforcement',
    'PATENT AND TRADEMARK OFFICE': 'Patent & Trademark Office (PTO)',
    'PENSION BENEFIT GUARANTY CORPORATION': 'Pension Benefit Guaranty Corporation (PBGC)',
    'PIPELINE AND HAZARDOUS MATERIALS SAFETY ADMINISTRATION': 'Pipeline & Hazardous Materials Safety Administration',
    'RISK MANAGEMENT AGENCY': 'Risk Management Agency',
    'SECRET SERVICE': 'U.S. Secret Service',
    'SECURITIES AND EXCHANGE COMMISSION': 'Securities & Exchange Commission (SEC)',
    'SMALL BUSINESS ADMINISTRATION': 'Small Business Administration (SBA)',
    'SMITHSONIAN INSTITUTION': 'Smithsonian Institution',
    'SOCIAL SECURITY ADMINISTRATION': 'Social Security Administration (SSA)',
    'SUBSTANCE ABUSE AND MENTAL HEALTH SERVICES ADMINISTRATION': 'Substance Abuse & Mental Health Services Administration (SAMHSA)',
    'TRADE AND DEVELOPMENT AGENCY': 'U.S. Trade & Development Agency (USTDA)',
    'TRANSPORTATION SECURITY ADMINISTRATION': 'Transportation Security Administration (TSA)',
}


def canon(name):
    """Agency name in a form both spellings share: "Defense, Dept of (DOD)" and "Department of Defense" ->
    "DEPARTMENT OF DEFENSE"; "Natl" -> "NATIONAL"; "the" and a leading "U.S." dropped."""
    s = re.sub(r"\s*\([^)]*$", "", name or "")                       # cut-off "(HU"
    m = re.search(r"\s*\(([^()]{1,12})\)\s*$", s)                    # trailing acronym "(DOD)", "(EXIM Bank)"
    if m and sum(c.isupper() for c in m.group(1)) >= 2:
        s = s[:m.start()]
    s = re.sub(r"^([^,]+),\s*Dept\.?(?:\s+o[f]?)?\b", r"Dept of \1", s, flags=re.I)
    toks = [{"NATL": "NATIONAL", "DEPT": "DEPARTMENT", "INTL": "INTERNATIONAL"}.get(t, t) for t in clean(s).split()]
    toks = [t for t in toks if t != "THE"]
    if toks[:2] == ["U", "S"]:
        toks = toks[2:]
    elif toks[:1] == ["US"]:
        toks = toks[1:]
    elif toks[:2] == ["UNITED", "STATES"] and toks[2:3] != ["OF"] and len(toks) > 3:
        toks = toks[2:]
    return " ".join(toks)


def variants(name):
    """Spellings to try for a recipient, best first: USAspending inverts some names."""
    n = re.sub(r"\s+", " ", (name or "").upper()).strip()
    n = re.sub(r"[,\s]+THE$", "", n)                                 # "..., THE"
    out = []
    m = re.match(r"^([^,]+),\s*([A-Z0-9 .&'/-]* OF)$", n)          # "LOS ANGELES, COUNTY OF"
    if m:
        out.append(f"{m.group(2)} {m.group(1)}")
    out.append(n)
    if re.search(r"\bCALIF\b", n):
        out += [re.sub(r"\bCALIF\b", "CALIFORNIA", v) for v in list(out)]
    m = re.match(r"^(.+?),? (?:D/?B/?A|DOING BUSINESS AS) (.+)$", n)  # legal name, then trade name
    if m:
        out += [m.group(1), m.group(2)]
    for v in list(out):
        # "SALK INSTITUTE FOR BIOLOGICAL STUDIES, SAN DIEGO, CALIF"; "AEROJET ROCKETDYNE OF DE, INC";
        # "BANK OF AMERICA, NATIONAL ASSOCIATION"
        w = re.sub(r",\s*(?:[A-Z .'-]+,\s*)?(?:CA|CALIF|CALIFORNIA)$", "", v)
        w = re.sub(r"\s+OF (?:DE|DELAWARE)\b|,?\s+NATIONAL ASSOCIATION$", "", w)
        if w != v and w:
            out.append(w)
    return out


def _score(name):
    return (name.count("(") == name.count(")"), "(" in name, len(name))


def _clip(s, n):
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[:n - 1].rstrip() + "…"


def load_usaspending(g, path, known_min=10_000, new_min=1_000_000, log=print):
    con = duckdb.connect(path, read_only=True)
    rows = con.execute("""SELECT fy, award_group, toptier, subtier, recipient_id, recipient, uei, amount
                          FROM amounts WHERE amount <> 0""").fetchall()
    info = {r[0]: r[1:] for r in con.execute(
        "SELECT recipient_id, city, state_gov, higher_ed FROM recipients").fetchall()}
    awards = defaultdict(list)    # (recipient_id, group) -> largest awards
    for rid, grp, aid, amt, desc, top, sub, prog in con.execute(
            """SELECT recipient_id, award_group, award_id, amount, description, toptier, subtier, program
               FROM awards WHERE recipient_id IS NOT NULL ORDER BY amount DESC""").fetchall():
        if len(awards[(rid, grp)]) < 6:
            awards[(rid, grp)].append((aid, amt, desc, top, sub, prog))
    con.close()

    # ---- agencies: a spec per (department, sub-agency); nodes are made only for links that are written
    existing = {}
    for r in g.rows:
        if r[1] == "agency" and (r[3] or "").startswith("us:") and r[0] not in g.remap:
            c = canon(r[2])
            if c not in existing or _score(r[2]) > _score(g.rows[existing[c] - 1][2]):
                existing[c] = r[0]
    specs, nodes = {}, {}

    def known(name):
        c = canon(name)
        lda = LDA_NAME.get(c)
        for k in (c, canon(lda) if lda else None):
            if k and k in existing:
                return ("node", existing[k])
        return ("lda", lda) if lda else None

    def agency_spec(top, sub):
        """(spec of the agency node, sub-agency to name in the note when it was rolled up to its department)"""
        k = (top, sub)
        if k not in specs:
            sp, via = known(sub) if sub else None, None
            if sp is None:
                if not sub or sub == top or GENERIC.search(sub.upper()):
                    sp = known(top) or ("new", top, None)
                    via = sub if sub and sub != top else None
                else:
                    sp = ("new", sub, top)
            specs[k] = (sp, via)
        return specs[k]

    def agency_node(sp):
        if sp not in nodes:
            if sp[0] == "node":
                nodes[sp] = sp[1]
            elif sp[0] == "lda":
                nodes[sp] = g.entity("agency", f"us:{clean(sp[1])}", sp[1], detail="federal government body", source=U)
            else:
                nodes[sp] = g.entity("agency", f"us:{clean(sp[1])}", sp[1], source=U,
                                     detail=f"federal agency, part of the {sp[2]}" if sp[2] else "federal government body")
        return nodes[sp]

    # ---- recipients: resolve every name before anything new is added, so "already in the graph" is exact
    def resolve(name):
        vs = variants(name)
        for v in vs:
            k = org_key(v)
            if len(k) < 4 or k in JUNK_EMPLOYERS:
                continue
            e = g.org_alias.get(k) or g.ids.get(("org", k))
            if e:
                while e in g.remap:
                    e = g.remap[e]
                return ("graph", e), vs[0]
        k = org_key(vs[0])
        return (("new", k) if len(k) >= 3 and k not in JUNK_EMPLOYERS else None), vs[0]

    def person_like(name):
        toks = clean(name).split()
        if 2 <= len(toks) <= 3 and not ORG_WORDS.search(" ".join(toks)) and all(t.isalpha() for t in toks):
            return (toks[-1], first_name(toks[0]))
        return None

    names = {r[5] for r in rows}
    maybe = {person_like(n) for n in names if n} - {None}
    people = set()
    for r in g.rows:
        if r[1] == "person":
            p = (r[3] or "").split("|")
            if len(p) > 1 and (p[0], p[1]) in maybe:
                people.add((p[0], p[1]))
    res = {}
    for name in names:
        if not name or SKIP.match(name.upper()) or person_like(name) in people:
            res[name] = (None, None)      # an individual, or a stand-in for many
        else:
            res[name] = resolve(name)

    lobbies = []

    def state_department(rid, name, key):
        """A State of California department, left out unless it is a lobbying client in the graph itself
        (High-Speed Rail Authority, Water Resources): formula money to the state is the state's budget."""
        if not info.get(rid, (None, False, False))[1] or not state_body(name):
            return False
        if key[0] == "graph":
            if not lobbies:
                lobbies.append({s for s, _ in g.edges_of("hired")} | {s for s, _ in g.edges_of("lobbied")})
            return key[1] not in lobbies[0]
        return True

    skipped = Counter()
    total = defaultdict(float)     # recipient key -> positive total over all rows
    for fy, grp, top, sub, rid, name, uei, amt in rows:
        key = res[name][0]
        if key is None:
            skipped["individuals, redacted or aggregated records"] += max(amt, 0)
        elif state_department(rid, name, key):
            skipped["State of California departments"] += max(amt, 0)
        elif amt > 0:
            total[key] += amt
    keep = {k for k, t in total.items() if t >= (known_min if k[0] == "graph" else new_min)}

    # ---- links: agency -> recipient per fiscal year and group, netted before anything is written
    acc = defaultdict(float)
    rid_amt = defaultdict(Counter)     # link -> recipient_id -> amount (the receipt id is the largest)
    via_of = defaultdict(set)
    spellings = defaultdict(Counter)
    about = {}                         # new recipient -> (display name, city, UEI)
    for fy, grp, top, sub, rid, name, uei, amt in rows:
        key, display = res[name]
        if key not in keep or state_department(rid, name, key):
            continue
        sp, via = agency_spec(top, sub)
        acc[(sp, key, fy, grp)] += amt
        if rid:
            rid_amt[(sp, key, fy, grp)][rid] += amt
        if via:
            via_of[(sp, key, grp)].add(via)
        spellings[key][name.strip()] += 1
        city = info.get(rid, (None,))[0]
        d0, c0, u0 = about.get(key, (display, None, None))
        about[key] = (d0, c0 or city, u0 or uei)

    ent = {}

    def recipient_node(key):
        if key not in ent:
            if key[0] == "graph":
                e = key[1]
            else:
                display, city, uei = about[key]
                e = g.org(display, city, "CA", U)
                if uei:
                    g.set_ext(e, f"UEI {uei}")
                g.set_detail(e, "federal award recipient (USAspending)")
            for raw, c in spellings[key].items():
                g.alias[(e, raw, U)] += c
            ent[key] = e
        return ent[key]

    def note(sp, key, grp, rids):
        parts = []
        vias = via_of.get((sp, key, grp))
        if vias:
            parts.append("via " + ", ".join(sorted(vias)))
        seen, aw = set(), []
        for rid in rids:
            for aid, amt, desc, top, sub, prog in awards.get((rid, grp), ()):
                if aid in seen or agency_spec(top, sub)[0] != sp:
                    continue
                seen.add(aid)
                d = re.sub(r"^((TAS::[^:]*::TAS|IGF::\w+::IGF)\s*)+", "", desc or "", flags=re.I)
                what = _clip(d, 90) if d else ""
                if prog:
                    what = f"{what} [{_clip(prog, 60)}]" if what else _clip(prog, 60)
                val = "face value" if grp == "loans" else "total"
                aw.append((amt or 0, f"{what} ({aid}, {val} ${amt or 0:,.0f})"))
        if aw:
            aw.sort(key=lambda x: -x[0])
            parts.append("largest awards: " + "; ".join(t for _, t in aw[:3]))
        if grp == "loans":
            parts.append("amount is the loan subsidy cost")
        return _clip(" | ".join(parts), 600) or None

    over_years = defaultdict(Counter)  # (agency, recipient, group) -> recipient_id -> amount, all years
    for (sp, key, fy, grp), c in rid_amt.items():
        over_years[(sp, key, grp)].update(c)
    notes = {}
    n = 0
    dollars = Counter()
    for (sp, key, fy, grp), amt in acc.items():
        if amt <= 0:
            continue
        nk = (sp, key, grp)
        if nk not in notes:
            notes[nk] = note(sp, key, grp, [r for r, _ in over_years[nk].most_common(5)])
        rids = rid_amt[(sp, key, fy, grp)].most_common(1)
        g.edge(agency_node(sp), recipient_node(key), "awarded", round(amt, 2), f"{fy}-09-30", CATEGORY[grp],
               notes[nk], U, f"usaspending:{rids[0][0]}" if rids else None)
        n += 1
        dollars[grp] += amt
    kept_graph = sum(1 for k in keep if k[0] == "graph")
    graph_total = sum(t for k, t in total.items() if k in keep and k[0] == "graph")
    new_total = sum(t for k, t in total.items() if k in keep and k[0] == "new")
    log(f"  federal awards: {n:,} agency-recipient-year links, ${sum(dollars.values()):,.0f} "
        f"({', '.join(f'{CATEGORY[k]} ${v:,.0f}' for k, v in dollars.most_common())}); recipients kept {len(keep):,}: "
        f"{kept_graph:,} already in the graph (${graph_total:,.0f}), {len(keep) - kept_graph:,} new with $1M+ "
        f"(${new_total:,.0f}); federal agencies {len(set(nodes.values())):,} "
        f"({len({e for sp, e in nodes.items() if sp[0] != 'node'}):,} new); "
        f"left out: " + ", ".join(f"{k} ${v:,.0f}" for k, v in skipped.items()))
    return {"links": n, "dollars": dict(dollars), "kept": len(keep), "kept_graph": kept_graph,
            "graph_total": graph_total, "new_total": new_total, "skipped": dict(skipped),
            "entities": {k: e for k, e in ent.items()}, "totals": dict(total)}
