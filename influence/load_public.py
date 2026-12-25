"""Public money and public office records staged by influence.stage_public, linked to the graph.

  city_paid    a City of Los Angeles or City and County of San Francisco department -> a vendor it paid (net, per
               department and vendor; San Francisco's note adds the contracts and how many were sole source)
  bond_work    a public agency -> a firm that worked on its bonds since 2015, one edge per role. The amount is the
               fee the agency reported to the State Treasurer; the note gives the deals and their size, because many
               fees are not reported. The amount is never the size of the bonds.
  appointed    Governor Newsom -> the person appointed (note: the seat, and when)
  serves       the person -> the board, court or department
  raised_for   a paid fundraiser -> the charity (amount: what was raised; note: what the charity got)
  registry     the Attorney General -> a group that may not operate or solicit in California (by EIN only)
  subcontract  a San Francisco contractor -> the subcontractor its Form 126 names
  employs      firm -> officers and directors (Form 126); nonprofit -> principal officer (IRS 990-N); employer ->
               appointee (the Governor's announcement)
  gift         travel paid for San Francisco officials, and gifts to its departments
  paid         California-based federal committees -> the vendors they paid (FEC operating expenditures)
  family       a city -> its departments

Payments between governments are left out, as in load_fiscal. Vendors new to the graph need $250,000 or more.
"""
import re
from collections import defaultdict

import duckdb

from .load_extra import is_org_name, officials_of
from .load_fiscal import GOV
from .load_revoked import graph_eins, live, names_agree, same_city
from .normalize import clean, org_key

PAY, BOND, APPT, AG, EPC, F126, FEC = ("city:payments", "treasurer:debtwatch", "governor:appointments", "ag:charities",
                                       "irs:990n", "sf:form126", "fec:spending")
NEWSOM = ("candidate", "1308192")
SF_CITY, LA_CITY = "City and County of San Francisco", "City of Los Angeles"
SF_DEPT = {"GEN": "General City", "AIR": "Airport (SFO)", "PUC": "Public Utilities Commission", "DPH": "Public Health",
           "RET": "Retirement System", "HSS": "Health Service System", "MTA": "Municipal Transportation Agency",
           "HSA": "Human Services Agency", "MYR": "Mayor's Office", "HOM": "Homelessness and Supportive Housing",
           "DPW": "Public Works", "CCD": "Community College District", "ADM": "City Administrator",
           "USD": "County Education Office", "CII": "Community Investment and Infrastructure",
           "TTX": "Treasurer and Tax Collector", "CHF": "Children, Youth and Their Families", "DEC": "Early Childhood",
           "PUB": "Public Utilities Bureaus", "CTA": "County Transportation Authority", "WTR": "Water Enterprise",
           "REC": "Recreation and Parks", "ECN": "Economic and Workforce Development", "PRT": "Port", "DT": "Technology",
           "CRT": "Superior Court", "DEM": "Emergency Management", "CON": "Controller", "SHF": "Sheriff",
           "LIB": "Public Library", "POL": "Police", "HRD": "Human Resources", "FIR": "Fire", "WWE": "Wastewater Enterprise",
           "HHP": "Hetch Hetchy Water and Power", "ART": "Arts Commission", "CFC": "Children and Families Commission",
           "ADP": "Adult Probation", "CAT": "City Attorney", "WAR": "War Memorial", "REG": "Elections",
           "ASR": "Assessor-Recorder", "DBI": "Building Inspection", "WOM": "Status of Women", "ENV": "Environment",
           "HRC": "Human Rights Commission", "CPC": "City Planning", "JUV": "Juvenile Probation", "DAT": "District Attorney",
           "FAM": "Fine Arts Museums", "BOS": "Board of Supervisors", "AAM": "Asian Art Museum", "SCI": "Academy of Sciences",
           "PDR": "Public Defender", "CSS": "Child Support Services", "ETH": "Ethics Commission", "RNT": "Rent Board",
           "TJP": "Transbay Joint Powers Authority", "AHR": "Agency for Human Rights", "DPA": "Police Accountability"}
SF_SAME = {"GNL": "GEN", "OEWD": "ECN", "SFO": "AIR", "JPD": "JUV", "DCYF": "CHF", "ECD": "DEM", "TIS": "DT"}
LA_NAME = {"PENSION": "FIRE AND POLICE PENSIONS", "COUNCIL": "CITY COUNCIL", "CONTROLLER": "CONTROLLER OFFICE OF",
           "OFFICE OF FINANCE": "FINANCE", "ZOO": "ZOO"}
# payees that stand for a treasury account or a benefits bill, not a contractor
ACCOUNT = re.compile(r"^(SINGLE PAYMENT|VARIOUS|MISC|PAYROLL|CITY TREASURER|ONE TIME|IPA REV|CONFIDENTIAL|DEPOSITORY TRUST)|"
                     r"\b(REV FUND|STATE TAX|SCPPA|CITY COLLEGE OF|PUBL AUTH|TRANSPRTN AUTH|TRANSPORTATION AUTH|POWER AUTH|"
                     r"PUBLIC PWR AUTH|RETIREMENT SYSTEM|WTR DIST|STATE OF CALIF|DEPARTMENT OF|SCHOOL DISTRICT)\b")
# private vendors whose names read like a government's ("FIVE KEYS SCHOOLS AND PROGRAMS")
PRIVATE = re.compile(r"\b(INC|INCORPORATED|CORP|CORPORATION|LLC|LLP|LP|FOUNDATION|FIVE KEYS|CONSERVATION CORPS|SKANSKA|WAXIE|"
                     r"JOINT VENTURE|JV|CONSTRUCTORS|ASSOCIATES|"
                     r"BENEFITS? DIST\w*|BUSINESS IMPROV\w*|YERBA BUENA GARDENS|PIPE AND FOUNDRY|LATINO COMMISSION|MAINTENANCE EQUIPMENT)\b")
BANK = re.compile(r"\b(BANK|TRUST COMPANY|TRUST CO|NATIONAL ASSOCIATION|NTSA|MELLON)\b")
FILLER = {"DEPARTMENT", "DEPT", "OF", "OFFICE", "THE", "AND", "CITY", "LOS", "ANGELES", "FOR"}


def dollars(x):
    return f"${x / 1e9:,.1f} billion" if x >= 1e9 else f"${x / 1e6:,.1f} million" if x >= 1e6 else f"${x:,.0f}"


def split_name(name):
    """'Felicia Escobar Carrillo' -> ('Carrillo', 'Felicia'); suffixes dropped."""
    t = [x for x in re.sub(r"[,.]", " ", name).split() if clean(x) not in ("JR", "SR", "II", "III", "IV", "MD", "PHD", "ESQ", "DR")]
    return (t[-1], t[0]) if len(t) > 1 else ("", "")


class Depts:
    """Department nodes of the two cities, joined to the ones city lobbying reports already made."""
    def __init__(self, g):
        self.g, self.made = g, {}
        self.la = {}
        for r in g.rows:
            if r and r[1] == "agency" and (r[3] or "").startswith("la:") and r[0] not in g.remap:
                self.la[r[0]] = set(clean(r[3][3:]).split()) - FILLER
        self.sf_city, self.la_city = (g.org(n, c, "CA", PAY) for n, c in ((SF_CITY, "SAN FRANCISCO"), (LA_CITY, "LOS ANGELES")))

    def link(self, city, eid):
        self.g.edge(city, eid, "family", note="city department", source=PAY)
        return eid

    def sf(self, raw):
        m = re.match(r"^([A-Z]{2,3}) ", raw or "") or re.search(r"\(([A-Z]+)(?:/[A-Z]+)?\)$", raw or "")
        code = SF_SAME.get(m[1], m[1]) if m else ("MYR" if "Mayor" in (raw or "") else None)
        if code not in SF_DEPT:
            code = "GEN"
        if code not in self.made:
            self.made[code] = self.link(self.sf_city, self.g.entity(
                "agency", f"sf:{code}", f"{SF_DEPT[code]} (San Francisco)", "SAN FRANCISCO", "CA",
                detail="City and County of San Francisco department", source=PAY))
        return self.made[code]

    def los(self, raw):
        name = re.sub(r"^NON[-_ ]DEPARTMENTAL.*|^NOT AVAILABLE$", "NON DEPARTMENTAL", raw or "NON DEPARTMENTAL")
        name = re.sub(r" - SPECIAL ACCOUNTS$", "", LA_NAME.get(name, name))
        if name not in self.made:
            want = set(clean(name).split()) - FILLER
            fits = sorted((len(have - want), e) for e, have in self.la.items() if want and want <= have)
            if fits and (len(fits) == 1 or fits[0][0] < fits[1][0]):
                eid = fits[0][1]
            else:
                eid = self.g.entity("agency", f"la:{clean(name)}", f"{name.title().replace(' And ', ' and ')} (City of Los Angeles)",
                                    "LOS ANGELES", "CA", detail="City of Los Angeles department", source=PAY)
            self.made[name] = self.link(self.la_city, eid)
        return self.made[name]


def load_city_pay(g, con, depts, tables, known_min=10_000, new_min=250_000):
    strip = lambda v: re.sub(r"\s+(C/O|/C\b|DBA).*$", "", v).strip(" ,")
    total, group = defaultdict(float), defaultdict(float)
    for city, v, t in con.execute("SELECT city, vendor, sum(amt) FROM city_pay GROUP BY 1, 2").fetchall():
        total[strip(v)] += max(t, 0)
        group[org_key(strip(v))] += max(t, 0)     # the floor is for the vendor, however its name is spelled
    keep = set()
    for v, t in total.items():
        k = org_key(v)
        up = clean(v)
        if len(k) < 3 or (GOV.search(v.upper()) and not PRIVATE.search(up)) or ACCOUNT.search(up):
            continue
        known = ("org", k) in g.ids or k in g.org_alias
        if t > 0 and group[k] >= (known_min if known else new_min):
            keep.add(v)
    sole = {}
    if "sf_contracts" in tables:
        for dept, who, n, s, agreed, what in con.execute(
                """SELECT dept, prime, count(DISTINCT no), count(DISTINCT no) FILTER (WHERE sole), sum(agreed), arg_max(title, agreed)
                   FROM sf_contracts WHERE prime = supplier OR part ILIKE 'prime%' GROUP BY 1, 2""").fetchall():
            k = (depts.sf(dept), org_key(who or ""))
            o = sole.setdefault(k, [0, 0, 0.0, what])
            o[0] += n; o[1] += s; o[2] += agreed or 0
    net = {}
    for city, v, dept, fy, amt, n, d1, d2 in con.execute(
            "SELECT city, vendor, dept, fy, amt, n, CAST(d1 AS VARCHAR), CAST(d2 AS VARCHAR) FROM city_pay").fetchall():
        v = strip(v)
        if v not in keep:
            continue
        e = depts.los(dept) if city == "la" else depts.sf(dept)
        o = net.setdefault((city, e, v), [0.0, 0, None, None])
        o[0] += amt; o[1] += n
        o[2] = min(x for x in (o[2], d1) if x) if o[2] or d1 else None
        o[3] = max(x for x in (o[3], d2) if x) if o[3] or d2 else None
    cnt = tot = 0
    for (city, e, v), (amt, n, d1, d2) in net.items():
        if amt <= 0:
            continue
        to = g.org(v, None, None, PAY)
        years = f"fiscal years {d1[:4]} to {d2[:4]}" if d1 and d2 else ""
        note = years
        c = sole.get((e, org_key(v))) if city == "sf" else None
        if c:
            note = f"{c[0]} contract{'s' * (c[0] != 1)}" + (f", {c[1]} sole source" if c[1] else "") + f": {(c[3] or '')[:50].strip()}"
        if BANK.search(clean(v)):
            note = "a bank: may be bond payments, payroll or taxes passing through"
        for when, a, k in ((d1, None, 0), (d2, amt, n)):     # two rows, so the link shows its first and last date
            g.edge(e, to, "city_paid", a, when, LA_CITY if city == "la" else SF_CITY, note, PAY, None, k)
        cnt += 1; tot += amt
    return f"{cnt:,} department-vendor pairs, {dollars(tot)}; {len(keep):,} vendors"


ISSUER_TAIL = re.compile(r"\s+(CFD|AD|SFID|IFD|EIFD|CRFD|RDA|IA)\s+(No|NO|#).*$|\s+CFD\b.*$|\s*\((CSCRPA|[A-Z]{3,8})\)\s*$|\s+(Assessment|Improvement) District No.*$")


def issuer_name(name, grp):
    n = ISSUER_TAIL.sub("", name).strip()
    n = re.sub(r"^Successor Agency to (the )?", "", n)
    if n in ("San Francisco City & County", "San Francisco"):
        return SF_CITY
    if grp == "City Governments" and not re.search(r"\b(City|Town|County|Authority|District|Agency|Commission|Department|Board)\b", n):
        return f"City of {n}"
    return n


def load_bonds(g, con, depts):
    firms, deals = defaultdict(lambda: [0.0, set(), 0.0, "", "", ""]), 0
    # a district's own mello-roos areas (CFD No 58) and successor agencies count as the district or city
    base = {}
    for iss, grp in con.execute("SELECT DISTINCT issuer, grp FROM bonds").fetchall():
        base[(iss, grp)] = issuer_name(iss, grp)
    cities = {n[8:] for (i, gr), n in base.items() if gr == "City Governments" and n.startswith("City of ")}
    for k, n in base.items():
        if k[1] != "City Governments" and n in cities:       # "Roseville CFD No 1" is the City of Roseville's
            base[k] = f"City of {n}"
    for cd, iss, grp, role, firm, fee, prin, sold, project in con.execute(
            "SELECT cdiac, issuer, grp, role, firm, fee, principal, CAST(sold AS VARCHAR), project FROM bonds").fetchall():
        o = firms[(base[(iss, grp)], role, firm)]
        o[0] += fee or 0
        if cd not in o[1]:
            o[1].add(cd); o[2] += prin or 0
        o[3] = min(o[3], sold) if o[3] else sold
        if sold >= o[4]:
            o[4], o[5] = sold, cd
    node = {}
    for (iss, role, firm), (fee, cds, prin, d1, d2, cd) in firms.items():
        if iss not in node:
            if "San Francisco City & County" in iss:
                node[iss] = depts.sf("AIR " if "Airport" in iss else "PUC " if "Public Util" in iss else "PRT " if "Port" in iss else "GEN ")
            else:
                node[iss] = g.org(iss, None, "CA", BOND)
        f = g.org(re.sub(r"\s*\((?:fka|formerly|now)[^)]*\)", "", firm), None, None, BOND)
        n = len(cds)
        note = f"{n} bond deal{'s' * (n != 1)}, {dollars(prin)} of bonds"
        if not fee and role != "Buyer or lender":
            note += "; fee not reported"
        if d1 != d2:
            g.edge(node[iss], f, "bond_work", None, d1, role, note, BOND, None, 0)
        g.edge(node[iss], f, "bond_work", fee or None, d2, role, note, BOND, f"cdiac:{cd}", n)
        deals += 1
    return f"{len(node):,} public agencies, {deals:,} agency-firm-role ties"


TITLE = re.compile(r"\b(director|secretary|undersecretary|chair|chairperson|vice chair|member|deputy|chief|advis[eo]r|counsel|superintendent|warden|manager|officer|assistant|"
                   r"administrator|president|commissioner|judge|justice|inspector|marshal|liaison|representative|specialist|"
                   r"coordinator|treasurer|surgeon|physician|writer|scheduler)\b", re.I)


def seat_body(seat):
    """The board, court or department in a seat: 'Deputy Director at the Department of Cannabis Control' -> the
    department; 'California Volunteers Commission' -> itself; None when only a title is given."""
    s = re.sub(r"^(effective [^,]*? to |by [^,]*? to )?((an?|the) )?", "", seat.strip(), flags=re.I)
    if re.search(r"\bVeterans Home of California", s):
        return s[s.index("Veterans Home"):]
    if re.search(r"\bto the Governor\b|\bOffice of (the )?Governor\b|\bGovernor.s Cabinet\b", s):
        return "Governor's Office"
    m = re.search(r"\b((?:[A-Z][\w.'’\-]* ){1,4}County Superior Court|(?:First|Second|Third|Fourth|Fifth|Sixth) District Court of Appeal|"
                  r"California Supreme Court)", s)
    m2 = re.search(r"Superior Court of ((?:[A-Z][\w.'’\-]* ){1,3}County)", s)
    if m2:
        return f"{m2[1]} Superior Court"
    if m:
        return re.sub(r"^(?:Judge|Justice) (?:in|of|on) the ", "", m[1])
    s = re.sub(r"^(alternate )?to the |,? and designated .*$", "", s, flags=re.I)
    head = re.match(r"[^,]*", s)[0]
    if (re.search(r"\b(Commission|Board|Council|Group|Committee|Authority|Task Force|Court)\b", head)
            and not re.match(r"(?:[\w&.-]+ ){0,5}?" + TITLE.pattern + r"[\w ,&-]*? (of|at|for|to|on) ", s, re.I)):
        return s
    if not TITLE.search(s.split(" at the ")[0].split(" of the ")[0].split(",")[0]):
        return s
    for sep in (r" at (?:the )?", r",? (?:of|for|to|in|on|with) the (?=California|State|Department|Office|Governor|Board|Commission|Division)",
                r" of (?=California|Department)", r" (?:of|at|for) (?:the )?(?=[A-Z])"):
        parts = re.split(sep, s)
        if len(parts) > 1 and parts[-1][:1].isupper():
            return re.sub(r"^.*\b(?:chair|secretary|director|member) (?:of|at) the ", "", parts[-1], flags=re.I).strip(" ,.")
    return None


def body_key(name):
    t = [w for w in clean(name).split() if w not in ("CALIFORNIA", "CA", "STATE", "DEPARTMENT", "DEPT", "OF", "THE", "FOR", "AND", "ON", "OFFICE")]
    return " ".join(sorted({"COMMISSION": "COMM", "COMMITTEE": "COMMITTEE"}.get(w, w) for w in t))


def load_appts(g, con):
    who = g.ids.get(NEWSOM) or g.entity("candidate", NEWSOM[1], "Gavin Newsom", ext_id=NEWSOM[1], detail="Governor", source=APPT)
    bodies = {}
    for r in g.rows:
        if r and r[1] == "agency" and (r[3] or "").startswith("ca:") and r[0] not in g.remap:
            bodies.setdefault(body_key(r[2]), r[0])

    def body(name, make=True):
        name = re.sub(r"\s+", " ", name).strip(" ,.")
        k = body_key(name)
        if not k:
            return None
        if k not in bodies:
            if not make:
                return None
            bodies[k] = g.entity("agency", f"ca:seat:{k}", name, None, "CA", detail="California court" if "Court" in name
                                 else "California state board or office", source=APPT)
        return live(g, bodies[k])
    n = people = jobs = 0
    seen = set()
    for post, dt, url, name, city, how, seat, title, emp, pay, party in con.execute(
            "SELECT post, CAST(posted AS VARCHAR), url, name, city, how, seat, title, employer, pay, party FROM appts ORDER BY posted").fetchall():
        t = [x for x in re.sub(r"[,.]", " ", name).split() if clean(x) not in ("JR", "SR", "II", "III", "IV", "MD", "PHD", "ESQ")]
        if len(t) < 2:
            continue
        first, last, c = t[0], t[-1], clean(city)
        if len(t) > 2 and ("person", f"{clean(' '.join(t[-2:]))}|{clean(first)}|{c}") in g.ids:
            last = " ".join(t[-2:])           # two-word last names, when donors already use both
        p = g.person(last, first, c, "CA", APPT)
        if not p:
            continue
        slug = url.rstrip("/").rsplit("/", 1)[-1]
        paid = f"; pays ${pay:,.0f}" + (" a year" if pay > 5000 else " a meeting day") if pay else ""
        g.edge(who, p, "appointed", None, dt, how.capitalize(), f"{seat[:110]}{paid}" + (f"; {party}" if party else ""), APPT, f"gov:{slug}"[:120])
        g.set_detail(p, f"{how} by Governor Newsom: {seat[:80]} ({dt[:4]})")
        b = seat_body(seat)
        if b:
            g.edge(p, body(b), "serves", None, dt, None, seat[:110], APPT, f"gov:{slug}"[:120])
        if emp and len(org_key(emp)) > 3:
            e = body(emp, make=False) or g.org(emp, None, None, APPT)
            g.edge(e, p, "employs", None, dt, None, f"{(title or 'job')[:60]}, per the Governor's {dt[:4]} announcement", APPT)
            jobs += 1
        people += p not in seen
        seen.add(p)
        n += 1
    return f"{n:,} appointments of {people:,} people, {jobs:,} with an employer; {len(bodies):,} state bodies"


def load_ag(g, con, nonprofits, log):
    eins, _, _ = graph_eins(g, nonprofits)
    ag = g.org("California Attorney General", "SACRAMENTO", "CA", AG)
    n = 0
    for st, reg, ein, name, city, dt in con.execute(
            "SELECT status, reg, ein, name, city, CAST(issued AS VARCHAR) FROM ag_status WHERE status IS NOT NULL AND ein IS NOT NULL").fetchall():
        for e in eins.get(ein.zfill(9), ()):
            if names_agree([g.name_of(e)], [name]):
                g.edge(ag, e, "registry", None, dt, st, f"Listed as {st.lower()}: may not operate or solicit in California; matched by EIN",
                       AG, f"ag:{reg}")
                n += 1
    raised = {}
    for yr, kind, ch, city, state, firm, raised_, got in con.execute(
            "SELECT yr, kind, charity, city, st, firm, raised, got FROM ag_fund WHERE raised > 0").fetchall():
        sales = kind == "Commercial Coventurer"
        o = raised.setdefault((org_key(firm), org_key(ch), sales), [firm, ch, city, state, 0.0, 0.0, yr, yr, kind])
        o[4] += raised_; o[5] += got or 0; o[6] = min(o[6], yr); o[7] = max(o[7], yr)
    m = 0
    for (fk, ck, sales), (firm, ch, city, state, amt, got, y1, y2, kind) in raised.items():
        if amt < 10_000 or not fk or not ck:
            continue
        yrs = str(y1) if y1 == y2 else f"{y1} to {y2}"
        if sales:      # a store or brand that says part of a sale goes to charity: its revenue is sales, not donations
            amt, note = got, f"{yrs}: gave this; {dollars(amt)} in sales reported"
        else:
            note = f"{yrs}: " + (f"charity got {dollars(got)} ({got / amt:.0%})" if got > 0 else "the charity got nothing")
        g.edge(g.org(firm, None, None, AG), g.org(ch, clean(city) or None, state, AG), "raised_for", amt, f"{y2}-12-31", kind, note, AG, None)
        m += 1
    return f"{n:,} groups the Attorney General lists; {m:,} fundraiser-charity pairs"


def load_postcards(g, con, nonprofits):
    """The principal officer of small nonprofits that are already in the graph and have no officers from a 990."""
    eins, _, _ = graph_eins(g, nonprofits)
    has = {a for a, _ in g.edges_of("employs") if g.kind_of(a) == "org"}
    by_key, seen = defaultdict(list), defaultdict(int)
    want = {}
    rows = con.execute("SELECT ein, yr, name, officer, off_city, city FROM epostcard WHERE officer IS NOT NULL AND yr >= 2018").fetchall()
    for r in rows:
        seen[org_key(r[2])] += 1
    n = 0
    for ein, yr, name, officer, oc, city in rows:
        nodes = [e for e in eins.get(ein, ()) if names_agree([g.name_of(e)], [name])]
        if not nodes:
            k = org_key(name)
            e = g.ids.get(("org", k)) if seen[k] == 1 and len(k) > 8 and " " in k else None
            e = e and live(g, e)
            if not e or g.kind_of(e) != "org" or not same_city(clean(city or ""), clean(g.rows[e - 1][4] or "")):
                continue
            nodes = [e]
        last, first = split_name(officer)
        if len(clean(last)) < 2 or not first or is_org_name(officer):
            continue
        for e in nodes:
            if e in has:
                continue
            p = g.person(last.title(), first.title(), clean(oc or city or ""), "CA", EPC)
            g.edge(e, p, "employs", None, f"{yr}-12-31", None, f"principal officer, IRS e-Postcard for {yr}", EPC, f"irs:990n:{ein}")
            n += 1
    return f"{n:,} principal officers of small nonprofits"


def load_sf(g, con, depts, tables):
    out = []
    blank = re.compile(r"^\W*(n\W?/?\W?a|none|ownership|no one|not applicable|tbd|see )\b", re.I)
    if "sf_people" in tables:
        n = s = 0
        done = set()
        for fil, dt, firm, fcity, role, first, last, ent, amt, what, office in con.execute(
                """SELECT filing, CAST(filed AS VARCHAR), firm, firm_city, role, first, last, entity, amount, what, office
                   FROM sf_people ORDER BY filed DESC""").fetchall():
            f = g.org(firm, clean(fcity or "") or None, None, F126)
            if blank.match(f"{first or ''}{last or ''}") or blank.match(ent or ""):
                continue
            if role in ("Subcontractor", "Shareholder") and ent and not last and org_key(ent) != org_key(firm):
                if re.match(r"parent compan", ent, re.I):
                    continue
                e = g.org(ent, None, None, F126)
                a, b = (f, e) if role == "Subcontractor" else (e, f)      # an owner heads the family
                g.edge(a, b, "subcontract" if role == "Subcontractor" else "family", None, dt,
                       None, (f"on a contract approved by {office}: {what or ''}"[:120] if role == "Subcontractor" else "shareholder of 10% or more"),
                       F126, f"sf126:{fil}")
                s += 1
            elif last and first and role != "Subcontractor":
                p = g.person(last, re.sub(r"^(Dr|Mr|Ms|Mrs|Rev|Hon)\.? ", "", first), clean(fcity or ""), None, F126)
                if p and (f, p) not in done:
                    done.add((f, p))
                    word = {"Board of Directors": "director", "Other Principal Officer": "principal officer"}.get(role, role)
                    g.edge(f, p, "employs", None, dt, None, f"{word}, San Francisco contractor filing", F126, f"sf126:{fil}")
                    n += 1
        out.append(f"{n:,} contractor officers, {s:,} subcontractors and owners")
    off = officials_of(g)
    if "sf_travel" in tables:
        for i, who, pos, why, dt, payer, city, amt, donors in con.execute(
                "SELECT id, official, position, purpose, CAST(start AS VARCHAR), payer, payer_city, amount, donors FROM sf_travel").fetchall():
            o = off.resolve(g, who, pos, F126)
            g.edge(g.org(payer, clean(city or "") or None, None, F126), o and live(g, o), "gift", amt, dt, "travel",
                   (why or "travel") + (f"; money from {donors}" if donors else ""), "sf:travel", f"sfgift:{i}")
    if "sf_gifts" in tables:
        k = 0
        for i, dept, donor, dt, amt, what, contract in con.execute(
                "SELECT id, dept, donor, CAST(received AS VARCHAR), amount, what, contract FROM sf_gifts").fetchall():
            if re.match(r"\s*(anonymous|various|n/?a\b|unknown|multiple)", donor, re.I) or (amt or 0) < 100:
                continue
            if is_org_name(donor) or len(donor.split()) not in (2, 3) or re.search(r"\b(SF|OPERA|SYMPHONY|BALLET|MUSEUM|HOTEL|SPORTS)\b", donor.upper()):
                d = g.org(donor, None, None, "sf:gifts")
            else:
                last, first = split_name(donor)
                d = g.person(last, first, "", None, "sf:gifts")
            g.edge(d, depts.sf(dept), "gift", amt, dt, "gift to a city department", what or None, "sf:gifts", f"sfgift:{i}")
            k += 1
        out.append(f"{k:,} gifts to departments")
    return "; ".join(out)


def load_fec_spend(g, con):
    n = tot = 0
    for cmte, payee, city, st, ent, total, k, d1, d2, purpose, image in con.execute(
            "SELECT cmte, payee, city, st, ent, total, n, CAST(d1 AS VARCHAR), CAST(d2 AS VARCHAR), purpose, image FROM fec_spend").fetchall():
        c = g.ids.get(("committee", f"fec:{cmte}")) or g.ids.get(("committee", cmte))
        if not c:
            continue
        if ent in ("IND", "CAN") and "," in payee:
            last, first = payee.split(",", 1)
            p = g.person(last, re.sub(r"^\s*(MR|MS|MRS|DR)\.? ", "", first.strip()), clean(city or ""), st, FEC)
        else:
            p = g.org(payee, clean(city or "") or None, st, FEC)
        if d1 and d1 != d2:
            g.edge(c, p, "paid", None, d1, None, None, FEC, None, 0)
        g.edge(c, p, "paid", total, d2, None, (purpose or "").capitalize()[:80] or None, FEC, image or None, k)
        n += 1; tot += total
    return f"{n:,} committee-vendor pairs, {dollars(tot)}"


def load_public(g, path, log=print):
    con = duckdb.connect(path, read_only=True)
    tables = {t for (t,) in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
    depts = Depts(g)
    if "city_pay" in tables:
        log("  city payments:", load_city_pay(g, con, depts, tables))
    if "bonds" in tables:
        log("  public bonds:", load_bonds(g, con, depts))
    if "appts" in tables:
        log("  Governor's appointments:", load_appts(g, con))
    log("  San Francisco filings:", load_sf(g, con, depts, tables))
    if "fec_spend" in tables:
        log("  federal committee spending:", load_fec_spend(g, con))
    con.close()


def load_registry(g, path, nonprofits=None, log=print):
    """The parts matched by federal tax id: after load_nonprofits, which puts the EINs on the nodes."""
    con = duckdb.connect(path, read_only=True)
    tables = {t for (t,) in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
    if "ag_status" in tables:
        log("  charity registry:", load_ag(g, con, nonprofits, log))
    if "epostcard" in tables:
        log("  e-Postcards:", load_postcards(g, con, nonprofits))
    con.close()
