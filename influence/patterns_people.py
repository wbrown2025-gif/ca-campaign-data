"""People patterns: the revolving door between government jobs and lobbying.

  rd  Revolving door: people listed as legislative or agency staff in lobbyists' gift reports (CAL-ACCESS
      activity expenses name each beneficiary and the position they held when the gift was made) who later
      appear as registered California lobbyists (Form 604 certifications, a firm's or employer's link to the
      lobbyist, or the lobbyist's own quarterly report, back to 1995), and lawmakers (floor votes 12/2018-2026,
      or gift reports since 2015 that list them as Senator or Assembly Member) who later appear as lobbyists.

Matching, kept deliberately narrow after checking samples by hand:
  - same first name (common nicknames count: Mike = Michael) and last name; a middle initial on both sides
    must agree; O'Donnell and McDonnell stay apart;
  - every staff or lawmaker record used is dated before the first sign of lobbying, and none falls surely
    inside a lobbying period (gifts without their own date carry the report's quarter, and quarterly reports
    and firm links date lobbying only to the quarter, so records in those uncertain weeks are not held
    against a match);
  - a staff name shared by more than RARE people in the graph (donors in different cities count separately)
    needs the same middle initial on both records; lawmakers are exempt, since their own donor records
    inflate the count;
  - a gift report's 'Senator' or 'Assembly Member' title counts only when the roll-call roster or a
    candidate has the name or two different filers used it (staff are sometimes written down under the
    member's title); positions with no sign of a government job ('Director, Govt. Relations') are ignored.
Gift reports lack the beneficiary's city, so cities cannot be compared. Rows go under the lobbyist, the
staff name in the gift reports, the lawmaker's node, the firm or employer they appear with, and the lawmaker
whose office a staff position names.

    python -m influence.patterns_people graph.db EXPORT_DIR bills.duckdb stage.duckdb [positions.duckdb]
           [--dump FILE.tsv]

EXPORT_DIR must hold the export's ids.txt.gz. Writes EXPORT_DIR/patterns.rd.json. --dump writes every
candidate pair with the rule that kept or dropped it, for checking by hand.
"""
import argparse
import csv
import datetime as dt
import json
import os
import re
import sqlite3
import sys
import time
from collections import defaultdict

import duckdb
import pandas as pd

from .load_calaccess import Officials
from .normalize import clean, first_name
from .patterns import row_ids

T0 = time.time()
KEEP = 12
TOP = 40
RARE = 3                       # at most this many people in the graph share the first and last name
NOTABLE = 100                  # gifts from the later firm or employer that move a row up the list
SLACK = 30                     # days: a staff record this soon after a registration date is the overlap of a job change
TODAY = dt.date(2026, 12, 10)
EARLIEST = dt.date(2014, 1, 1)

SUFFIXES = {"JR", "SR", "II", "III", "IV", "V", "ESQ", "PHD", "MD", "JD", "CPA", "RN", "DDS", "MPH", "MBA", "EDD"}
PARTICLES = {"DE", "DEL", "DELA", "LA", "LAS", "LOS", "VAN", "VON", "DER", "DEN", "DI", "DA", "DOS", "DU", "ST", "SAN",
             "LE", "Y"}
HONORIFICS = {"HON", "HONORABLE", "THE", "DR", "MR", "MRS", "MS", "MISS", "MX", "REV", "SEN", "SENATOR", "ASM", "ASSM",
              "ASSEMBLYMEMBER", "ASSEMBLYMAN", "ASSEMBLYWOMAN", "COMMISSIONER", "JUDGE", "JUSTICE", "SUPERVISOR",
              "MAYOR", "COUNCILMEMBER", "COUNCILMAN", "COUNCILWOMAN", "GOVERNOR", "LT", "CHAIR", "CHAIRMAN",
              "CHAIRWOMAN", "SPEAKER", "SENATE", "ASSEMBLY", "MEMBER", "STATE", "CALIFORNIA", "CA"}
NOTNAME = re.compile(r"\b(ATTACH\w*|VARIOUS|ATTENDEES?|GUESTS?|STAFF\w*|MEMBERS|OFFICES?|COMMITTEE|DEPARTMENT|DEPT|AGENCY|"
                     r"BOARD|COMMISSION|COUNTY|CITY|ASSOCIATION|INC|LLC|SEE|LIST|OTHERS?|FAMILY|SPOUSE|UNKNOWN|NONE|NA|"
                     r"TBD|AND|LEGISLATURE|LEGISLATIVE|DISTRICT|UNIVERSITY|COLLEGE|SCHOOL|CAUCUS|GROUP|TEAM|INTERNS?|"
                     r"FELLOWS?|MEMO|REFERENCE|ADDITIONAL|REPORTABLE|TOTAL|PERSONS?|PEOPLE|ALL|OFFICE|CHIEF|DIRECTOR|"
                     r"CONSULTANT|AIDE|ASSISTANT|DEPUTY|SECRETARY|DIVISION|REGION|CENTER|FOUNDATION|COUNCIL|ATTENDING)\b")
POSWORDS = re.compile(r"\b(CHIEF|STAFF|DIRECTOR|CONSULTANT|AIDE|ASSISTANT|SENATOR|ASSEMBLY\w*|OFFICE|COMMITTEE|MEMBER|"
                      r"DEPUTY|SECRETARY|MANAGER|ANALYST|ADVIS[OE]R|COUNSEL|FELLOW|INTERN|REPRESENTATIVE|SPECIALIST|"
                      r"OFFICER|COORDINATOR|LIAISON|SCHEDULER|PRINCIPAL|SENIOR|LEGISLATIVE|POLICY|CAPITOL|DISTRICT|FIELD|"
                      r"PRESIDENT|CHAIR\w*|COMMISSIONER|BOARD|SEN|ASM|DEPT|DEPARTMENT|AGENCY|STATE|CALIFORNIA|GOVERNOR)\b")

# Positions as the gift reports write them (upper case, punctuation as spaces).
NOT_GOV = re.compile(r"\b(FORMER|RETIRED|EX|CANDIDATE|NOMINEE|SPOUSE|GUEST|FAMILY|ATTACH\w*|VARIOUS|LOBBYIST|NONE|"
                     r"SEE|N A|TBD|UNKNOWN|STUDENT)\b")
STAFF_WORD = re.compile(r"\b(STAFF\w*|AIDE|CONSULTANT|DIRECTOR|ASSISTANT|SCHEDULER|FELLOW|INTERN|REPRESENTATIVE|REP|DEPUTY|"
                        r"ADVIS[OE]R|CHIEF|SECRETARY|COUNSEL|ANALYST|COORDINATOR|LIAISON|MANAGER|SPECIALIST|OFFICER|"
                        r"ATTORNEY|ENGINEER|SCIENTIST|ECONOMIST|PLANNER|INVESTIGATOR|CLERK|SERGEANT|PRINCIPAL|ASSOCIATE|"
                        r"AUDITOR|ACTUARY|ADMINISTRATOR|COMMISSIONER|EXECUTIVE|HEAD|LEAD|EMPLOYEE|DEP|DIR|ASST|LEG|"
                        r"CONSULT|COS|LD|LA|SUPERINTENDENT|REGISTRAR|BOARD MEMBER)\b")
LEG_REF = re.compile(r"\b(ASSEMBLY\w*|SENATE|SENATOR|ASM|ASSM|SEN|LEGISLATIVE|LEGISLATURE|CAPITOL|CAUCUS|SPEAKER|PRO TEM|"
                     r"RULES|COMMITTEE|LAO|LEGISLATIVE ANALYST|FLOOR|MAJORITY|MINORITY|SERGEANT)\b")
ELECTED = re.compile(r"^(THE )?(HON(ORABLE)? )?((CA|CALIF|CALIFORNIA|STATE) )*(ASSEMBLY ?MEMBER|ASSEMBLY ?(MAN|WOMAN)|"
                     r"SENATOR|SENATE MEMBER|MEMBER( OF THE)?( CALIFORNIA)?( STATE)? (ASSEMBLY|SENATE)|ASM|SEN|"
                     r"SPEAKER( OF THE ASSEMBLY)?|PRESIDENT PRO TEM\w*( OF THE SENATE)?|(ASSEMBLY |SENATE )?"
                     r"(MAJORITY|MINORITY|REPUBLICAN|DEMOCRATIC) (FLOOR )?LEADER)\b")
STATEWIDE = re.compile(r"^((THE|CA|CALIF|CALIFORNIA|STATE|HON|HONORABLE) )*(GOVERNOR|LIEUTENANT GOVERNOR|LT GOVERNOR|"
                       r"ATTORNEY GENERAL|CONTROLLER|TREASURER|SECRETARY OF STATE|INSURANCE COMMISSIONER|"
                       r"SUPERINTENDENT OF PUBLIC INSTRUCTION|(MEMBER )?(STATE )?BOARD OF EQUALIZATION( MEMBER)?)"
                       r"( OF (THE STATE OF )?CALIFORNIA)?$")
HOUSE_ONLY = re.compile(r"^((THE|CA|CALIF|CALIFORNIA|STATE|OF) )*(ASSEMBLY|SENATE|LEGISLATURE)$")
GENERIC_LEG = re.compile(r"\b(FIELD REP\w*|CONSULTANT|LEGISLATIVE|DISTRICT REP\w*|CAPITOL)\b")
LOCAL = re.compile(r"\b(CITY|COUNTY|MAYOR|COUNCIL ?MEMBER|COUNCIL ?(MAN|WOMAN)|CITY COUNCIL|SUPERVISORS?|SCHOOL DISTRICT|"
                   r"UNIFIED|PORT OF|TRANSIT|MUNICIPAL|LAFCO|WATER DISTRICT|SANITATION|AIRPORT|HARBOR)\b")
AGENCY = re.compile(r"\b(DEPARTMENT|DEPT|AGENCY|BOARD|COMMISSION|CPUC|PUC|CARB|ARB|CALTRANS|GO ?BIZ|GOVERNOR\w*|CALPERS|"
                    r"CALSTRS|STRS|PERS|PUBLIC EMPLOYEES|TEACHERS RETIREMENT|UNIVERSITY|UC|CSU|CONTROLLER\w*|TREASURER\w*|"
                    r"ATTORNEY GENERAL|SECRETARY OF STATE|INSURANCE|DIVISION|AUTHORITY|CAL ?RECYCLE|CAL ?FIRE|BUREAU|"
                    r"CAL ?EPA|HCD|DMV|EDD|FTB|BOE|CDFA|DWR|CEC|ENERGY|WATER|COASTAL|LOTTERY|CAL ?OES|OES|CDPH|DHCS|"
                    r"COVERED CALIFORNIA|HIGH SPEED RAIL|STATE OF CALIFORNIA|CALIFORNIA STATE|OFFICE OF|INVESTMENT|"
                    r"PORTFOLIO|CDCR|CORRECTIONS|CHP|HIGHWAY PATROL|CALHR|DGS|CAL ?VET|CDE|EDUCATION|HEALTH|"
                    r"RESOURCES|TRANSPORTATION|FINANCE|ALCOHOLIC|CANNABIS|GAMBLING|LANDS)\b")
SENIOR = re.compile(r"\b(CHIEF OF STAFF|COS|LEGISLATIVE DIRECTOR|LEG DIR|CHIEF CONSULTANT|PRINCIPAL CONSULTANT|STAFF DIRECTOR|"
                    r"CHIEF COUNSEL|DEPUTY SECRETARY|UNDERSECRETARY|UNDER SECRETARY|AGENCY SECRETARY|CABINET SECRETARY|"
                    r"LEGISLATIVE SECRETARY|CHIEF DEPUTY|DEPUTY DIRECTOR|EXECUTIVE DIRECTOR|EXECUTIVE OFFICER|"
                    r"COMMISSIONER|BOARD MEMBER|SENIOR ADVIS[OE]R|POLICY DIRECTOR|DIRECTOR OF POLICY|CAPITOL DIRECTOR|"
                    r"DISTRICT DIRECTOR|SENIOR CONSULTANT|SENIOR POLICY|CHIEF|DIRECTOR|GENERAL COUNSEL|"
                    r"INVESTMENT OFFICER|PORTFOLIO MANAGER)\b")
JUNIOR = re.compile(r"\b(INTERN|FELLOW|STUDENT|VOLUNTEER|EXTERN|PAGE)\b")
BOSS = re.compile(r"\b(?:SENATOR|SEN|STATE SENATOR|ASSEMBLY ?MEMBER|ASSEMBLY ?(?:MAN|WOMAN)|ASM|ASSM|ASSEMBLY|SPEAKER|"
                  r"PRO TEM|MEMBER)\s+((?:[A-Z]+\s+){0,3}[A-Z]+)")


def log(*a):
    print(f"{time.time() - T0:6.0f}s", *a, flush=True)


def mdy(d):
    return f"{d.month}/{d.day}/{d.year}" if d else "?"


def money(x):
    return f"${x:,.0f}"


def span_words(a, b):
    """'2 years', '7 months' between two dates."""
    days = (b - a).days
    if days >= 730:
        return f"{days / 365.25:.0f} years"
    if days >= 60:
        return f"{round(days / 30.44)} months"
    return f"{days} days"


APOS = re.compile(r"\b([OD])\s*['`?\u2019\u00b4]\s*(?=[A-Z])", re.I)    # O'DONNELL, D'ANGELO -> ODONNELL, DANGELO
MAC = re.compile(r"\bMC\s+(?=[A-Z])", re.I)                                # MC DONNELL -> MCDONNELL


def toks(s):
    return [t for t in clean(MAC.sub("MC", APOS.sub(r"\1", s or ""))).split() if t]


def sane(d, lo=EARLIEST, hi=TODAY):
    if d is None or d is pd.NaT or (isinstance(d, float) and d != d):
        return None
    if isinstance(d, dt.datetime):
        d = d.date()
    if isinstance(d, str):
        try:
            d = dt.date.fromisoformat(d[:10])
        except ValueError:
            return None
    return d if lo <= d <= hi else None


# ------------------------------------------------------------------------------------------------ names
NICK = re.compile(r"\([^)]*\)|\"[^\"]*\"|'[^']*'")


def name_parts(first, last):
    """(first, middle tokens, last tokens) from separate first and last fields. Someone written with an initial
    first ('J. MICHAEL') goes by the middle name; the initial becomes a middle token."""
    ft = [t for t in toks(NICK.sub(" ", first or "")) if t not in SUFFIXES and t not in HONORIFICS]
    lt = [t for t in toks(NICK.sub(" ", last or "")) if t not in SUFFIXES]
    if not ft or not lt:
        return None
    if len(ft[0]) == 1 and len(ft) > 1 and len(ft[1]) > 1:
        ft = [ft[1], ft[0]] + ft[2:]
    if len(ft[0]) < 2 or len(lt[-1]) < 2:
        return None
    return ft[0], tuple(ft[1:]), tuple(lt)


def split_tokens(tk):
    tk = [t for t in tk if t not in SUFFIXES and t not in HONORIFICS]
    if len(tk) < 2 or len(tk) > 4 or NOTNAME.search(" ".join(tk)):
        return None
    i = len(tk) - 1
    while i > 1 and tk[i - 1] in PARTICLES:
        i -= 1
    return name_parts(" ".join(tk[:i]), " ".join(tk[i:]))


def parse_free(raw):
    """Name parts from a gift report's beneficiary: 'Last, First M', 'First M Last' or 'First Last, Position'.
    None for couples, lists, offices and anything else that is not one person."""
    s = NICK.sub(" ", (raw or "").upper())
    s = s.split(";")[0].split(" - ")[0]
    if "/" in s or "&" in s or " AND " in f" {s} ":
        return None
    if "," in s:
        left, _, right = s.partition(",")
        lt = [t for t in toks(left) if t not in HONORIFICS]
        rt = [t for t in toks(right) if t not in SUFFIXES]
        if not rt or POSWORDS.search(" ".join(rt)) or "," in right:
            return split_tokens(lt)            # 'Ana Molena, Chief of Staff', 'John Smith, Jr.'
        if 1 <= len(lt) <= 2 and len(rt) <= 3 and not NOTNAME.search(" ".join(lt + rt)):
            return name_parts(" ".join(rt), " ".join(lt))
        return None
    return split_tokens(toks(s))


def key_of(p):
    return (first_name(p[0]), p[2][-1])


def agree(a, b):
    """None when two name parts cannot be one person; else 'middle' when both show the same middle initial,
    '' when nothing contradicts. Extra last-name tokens on one side may be middle tokens on the other
    ('Lorena Gonzalez Fletcher' and 'GONZALEZ FLETCHER, LORENA')."""
    (fa, ma, la), (fb, mb, lb) = a, b
    if first_name(fa) != first_name(fb) or la[-1] != lb[-1]:
        return None
    ma2 = [t for t in ma if t not in lb]
    mb2 = [t for t in mb if t not in la]
    la2 = [t for t in la[:-1] if t not in PARTICLES and t not in mb]
    lb2 = [t for t in lb[:-1] if t not in PARTICLES and t not in ma]
    if la2 and lb2 and la2 != lb2:
        return None
    if ma2 and mb2:
        return "middle" if ma2[0][0] == mb2[0][0] else None
    return ""


def display(first, last):
    """'Ridley-Thomas, Sebastian' as the registration wrote it, in title case: 'Sebastian Ridley-Thomas'."""
    f = re.sub(r"\s+", " ", NICK.sub(" ", first or "")).strip()
    nm = f"{f} {(last or '').strip()}".strip()
    nm = re.sub(r"\s*,\s*(JR|SR|II|III|IV)\.?$", r" \1", nm, flags=re.I)
    nm = nm.title() if nm.isupper() or nm.islower() else nm
    return re.sub(r"\b(Ii|Iii|Iv)\b", lambda m: m.group(1).upper(), nm)


def show_name(p):
    f, m, l = p
    mid = " ".join(x if len(x) > 1 else x + "." for x in m)
    return " ".join(x.title() for x in [f] + ([mid] if mid else []) + list(l)).replace(" .", ".")


# ------------------------------------------------------------------------------------------------ positions
def norm_pos(p):
    return re.sub(r"\s+", " ", re.sub(r"[^A-Z ]", " ", (p or "").upper())).strip()


def classify(pos, who):
    """'lawmaker', 'legislative staff', 'agency staff' or None for a gift report's position text."""
    P = norm_pos(pos)
    if not P or NOT_GOV.search(P) or STATEWIDE.match(P) or HOUSE_ONLY.match(P):
        return None                    # statewide officeholders; 'California State Assembly' could be a member or staff
    m = ELECTED.match(P)
    if m:
        rest = P[m.end():].strip()
        if not STAFF_WORD.search(rest) and not re.search(r"\b(OFFICE|STAFF)\b", rest):
            # 'Assembly Member Mike Gipson' is the member when the name is the beneficiary's own
            rest_t = set(rest.split()) - {"DISTRICT", "CALIFORNIA", "STATE", "ASSEMBLY", "SENATE", "OF", "THE", "CA", "AD", "SD"}
            rest_t = {t for t in rest_t if not t.isdigit() and len(t) > 1}
            if not rest_t or (who and (rest_t & set(who[2]) or rest_t & {who[0]})):
                return "lawmaker"
    if not STAFF_WORD.search(P) and not AGENCY.search(P) and not LEG_REF.search(P):
        return None
    if LEG_REF.search(P) or re.search(r"\b(LEGISLATIVE (AIDE|ASSISTANT|DIRECTOR)|FIELD REP|DISTRICT DIRECTOR|SCHEDULER|"
                                      r"CAPITOL DIRECTOR|CHIEF OF STAFF)\b", P):
        if re.search(r"\b(GOVERNOR|AGENCY|DEPARTMENT|DEPT|COMMISSION|BOARD|CALPERS|CALSTRS|UNIVERSITY)\b", P) and \
                not re.search(r"\b(ASSEMBLY\w*|SENATE|SENATOR|ASM|SEN|LEGISLATURE|CAUCUS)\b", P):
            return "agency staff"
        return "legislative staff"
    if LOCAL.search(P) and not re.search(r"\b(STATE|CALIFORNIA|GOVERNOR|CALPERS|CALSTRS)\b", P):
        return None                    # city and county officials: not the Legislature or a state agency
    if AGENCY.search(P):
        return "agency staff"
    if GENERIC_LEG.search(P):
        return "legislative staff"     # 'Field Representative', 'Consultant': the Legislature's titles
    return None                        # 'Director, Govt. Relations', 'Manager': no sign of a government job


def tier(pos):
    P = norm_pos(pos)
    if JUNIOR.search(P):
        return 0
    if SENIOR.search(P):
        return 2
    return 1


# ------------------------------------------------------------------------------------------------ data
def load_staff(s, g):
    """Gift-report records: one row per beneficiary, position and date, with the graph node the gift landed on."""
    df = s.execute("""
        select x.filing_id, x.filer_id rep, x.beneficiary, x.position, x.date, c.thru_date, c.from_date,
               coalesce(x.bene_amount, x.amount) amount
        from lexp x left join (select filing_id, any_value(thru_date) thru_date, any_value(from_date) from_date
                               from lcvr group by 1) c using (filing_id)
        where x.beneficiary is not null and x.position is not null""").fetchall()
    al = dict(g.execute("select raw_name, entity_id from aliases where source = 'calaccess:lobbying'").fetchall())
    off = dict(g.execute("select norm, id from entities where kind = 'official'").fetchall())
    recs = []
    for fid, rep, ben, pos, d0, thru, frm, amt in df:
        # a gift without its own date takes the report's quarter end; 'lo' is the earliest day it could have been
        d = sane(d0)
        lo = d
        if d is None:
            d = sane(thru)
            if d is None:
                continue
            lo = sane(frm, d - dt.timedelta(days=200), d) or d - dt.timedelta(days=92)
        p = parse_free(ben)
        if p is None:
            continue
        cat = classify(pos, p)
        if cat is None:
            continue
        node = al.get(ben.strip())
        if node is None:
            f, l = Officials.split(ben)
            node = off.get(f"{f}|{l}") if l else None
        recs.append({"fid": str(fid), "rep": rep, "ben": ben.strip(), "pos": pos.strip(), "date": d, "lo": lo,
                     "cat": cat, "amt": float(amt or 0), "p": p, "node": node})
    log(f"  gift-report records of staff and lawmakers: {len(recs):,} "
        f"({sum(r['cat'] == 'lawmaker' for r in recs):,} as lawmakers)")
    return recs


def load_lobbyists(s, g):
    """Each Form 604 lobbyist: name parts, city, registrations, and every dated sign of lobbying."""
    reg = s.execute("""select filing_id, filer_id, last, first, firm_name, city, beg_yr, end_yr, rpt_date
                       from lreg where form = 'F604' and filer_id is not null""").fetchall()
    term = defaultdict(list)
    for fid, eff, rpt in s.execute("""select filer_id, eff_date, rpt_date from lreg
                                      where form in ('F606', 'F607') and entity_cd = 'LBY'""").fetchall():
        d = sane(eff, dt.date(1990, 1, 1)) or sane(rpt, dt.date(1990, 1, 1))
        if d:
            term[fid].append(d)
    L = {}
    for fil, fid, last, first, firm, city, beg, end, rpt in reg:
        p = name_parts(first, last)
        if p is None or not beg or not 1990 <= int(beg) <= TODAY.year:
            continue
        beg = int(beg)
        end = int(end) if end and beg <= int(end) <= beg + 1 else beg + 1
        lo, hi = dt.date(beg - 1, 7, 1), min(dt.date(end, 12, 31), TODAY)
        start = sane(rpt, lo, hi) or dt.date(beg, 1, 1)
        stop = hi
        for t in term.get(fid, ()):
            if start <= t < stop:
                stop = t
        x = L.setdefault(fid, {"p": p, "city": (city or "").title(), "spans": [], "name": display(first, last)})
        x["spans"].append((start, stop, "registration", (firm or "").strip(), None, str(fil), beg))
    ids = list(L)
    filer_name = {}
    for fid, nm in s.execute("select filer_id, name from filers where types like '%FIRM%' or types like '%EMPLOYER%' "
                             "or types like '%CLIENT%' or types like '%LOBBY%'").fetchall():
        filer_name[fid] = (nm or "").strip()
    links = s.execute(f"""select a, b, link_type, session, effect, ended from filer_links
                          where abs(link_type) in (12008, 12002)
                            and (a in (select unnest(?)) or b in (select unnest(?)))""", [ids, ids]).fetchall()
    firm_of = defaultdict(dict)       # lobbyist -> session -> (firm or employer filer id, kind)
    for a, b, lt, ses, eff, ended in links:
        x, y = (a, b) if lt > 0 else (b, a)
        if y not in L or ses is None:
            continue
        ses = int(ses)
        lo, hi = dt.date(ses - 1, 7, 1), min(dt.date(ses + 1, 12, 31), TODAY)
        start = sane(eff, lo, hi) or dt.date(ses, 1, 1)
        stop = sane(ended, start, hi) or hi
        kind = "lobbying firm" if abs(lt) == 12008 else "employer"
        L[y]["spans"].append((start, stop, kind, filer_name.get(x, ""), x, None, ses))
        firm_of[y].setdefault(ses, x)
    for fid, a, b, firm, firm_id, fil in s.execute(f"""select filer_id, from_date, thru_date, firm_name, firm_id, filing_id
                                                       from lcvr where form = 'F615' and filer_id in (select unnest(?))""",
                                                    [ids]).fetchall():
        a, b = sane(a, dt.date(1990, 1, 1)), sane(b, dt.date(1990, 1, 1))
        if a and b and a <= b:
            L[fid]["spans"].append((a, b, "quarterly report", (firm or "").strip(), firm_id, str(fil), a.year - (a.year + 1) % 2))
    for fid, x in L.items():
        x["first"] = min(sp[0] for sp in x["spans"])
        x["firm_of"] = firm_of.get(fid, {})
        # registrations get the firm or employer filer id from that session's link
        x["spans"] = [sp if sp[4] or sp[6] not in x["firm_of"] else sp[:4] + (x["firm_of"][sp[6]],) + sp[5:]
                      for sp in x["spans"]]
    ext = {}
    for i, k, e in g.execute("select id, kind, ext_id from entities where ext_id is not null and kind in "
                             "('person', 'firm', 'org', 'committee')"):
        ext.setdefault(e, i)
    for fid, x in L.items():
        x["node"] = ext.get(fid)
    log(f"  registered lobbyists: {len(L):,} ({sum(1 for x in L.values() if x['node']):,} on graph nodes)")
    return L, ext


def name_counts(g, keys):
    """People in the graph per first and last name (donors in different cities are separate nodes)."""
    want = {}
    for f, l in keys:
        want.setdefault(l, set()).add(f)
    n = defaultdict(int)
    for (norm,) in g.execute("select norm from entities where kind = 'person'"):
        parts = norm.split("|")
        if len(parts) < 2:
            continue
        last = parts[0].split()
        if not last or last[-1] not in want:
            continue
        f = first_name(parts[1])
        if f in want[last[-1]]:
            n[(f, last[-1])] += 1
    return n


def lawmakers(g, d, bills):
    """Lawmakers on the roll-call roster: graph node, name parts, house, and first and last vote dates."""
    d.execute(f"ATTACH '{bills}' AS b (READ_ONLY)")
    al = pd.read_sql("""select a.entity_id node, a.raw_name, a.n from aliases a join entities e on e.id = a.entity_id
                        where a.source = 'leginfo' and e.kind in ('candidate', 'official')""", g)
    d.register("al", al)
    roster = d.execute("""select coalesce(l.full_name, l.name) full_name, l.house, l.session, arg_max(al.node, al.n) node
                          from b.legislators l join al on al.raw_name = coalesce(l.full_name, l.name)
                          group by all""").fetchall()
    nodes = sorted({r[3] for r in roster})
    span = {}
    for node, lo, hi in g.execute(f"""select src, min(date), max(date) from edges where type in ('voted_yes', 'voted_no')
                                      and src in ({','.join(map(str, nodes))}) group by 1"""):
        span[node] = (sane(lo, dt.date(2000, 1, 1)), sane(hi, dt.date(2000, 1, 1)))
    out = {}
    for full, house, session, node in sorted(roster, key=lambda r: r[2]):
        p = split_tokens(toks(full))
        if p is None or node not in span:
            continue
        x = out.setdefault(node, {"p": p, "name": full, "houses": set(), "first": span[node][0], "last": span[node][1]})
        x["houses"].add(house)
        x["name"], x["p"] = full, p
    log(f"  lawmakers on the roll-call roster: {len(out):,}")
    return out


# ------------------------------------------------------------------------------------------------ pattern
class Out:
    """Rows of the pattern by explorer row."""

    def __init__(self, R):
        self.R = R
        self.p = defaultdict(lambda: {"n": 0, "a": 0.0, "rows": []})

    def put(self, ent, rank, text, fid=None, other=None, amount=None):
        r = self.R.get(ent)
        if r is None:
            return
        x = self.p[r]
        x["n"] += 1
        x["a"] += amount or 0
        x["rows"].append((rank, [text, fid or None, self.R.get(other) if other is not None else None,
                                 round(amount) if amount else None]))

    def write(self, out, key, title, desc, top):
        p = {}
        for r, x in self.p.items():
            x["rows"].sort(key=lambda y: y[0])
            p[str(r)] = {"n": x["n"], "a": round(x["a"]), "rows": [y[1] for y in x["rows"][:KEEP]]}
        doc = {"key": key, "title": title, "desc": desc, "top": top[:TOP], "p": p}
        path = os.path.join(out, f"patterns.{key}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(doc, f, separators=(",", ":"))
        log(f"wrote {path}: {len(p):,} names, {len(doc['top'])} top rows, {os.path.getsize(path) / 1e6:.1f} MB")
        return doc


SOURCE_ORDER = {"registration": 0, "lobbying firm": 1, "employer": 1, "quarterly report": 2}
BOSS_TITLE = {"SENATOR", "SEN", "ASSEMBLYMEMBER", "ASSEMBLYMAN", "ASSEMBLYWOMAN", "ASM", "ASSM", "ASSEMBLY", "MEMBER",
              "SPEAKER", "TEM", "OF", "TO", "FOR", "LEADER", "HON", "HONORABLE"}


class Bosses:
    """Lawmakers a staff position names: 'Legislative Director, Assembly Member Gabriel', 'Chief of Staff, Adrin
    Nazarian', 'STAFF; SEN JIM BEALL'. A name counts when the surname follows a title or the lawmaker's first name,
    fits the house the position names, and only one lawmaker in office that year matches."""

    def __init__(self):
        self.by_last = defaultdict(list)

    def add(self, node, p, houses, years):
        f, _, last = p
        self.by_last[last[-1]].append({"node": node, "last": last, "first": {f, first_name(f)}, "houses": set(houses),
                                       "years": set(years)})

    def find(self, pos, year):
        T = toks(pos)
        house = None
        if re.search(r"\b(SENATE|SENATOR|SEN)\b", " ".join(T)) and not re.search(r"\bASSEMBLY\w*|\bASM\b|\bASSM\b", " ".join(T)):
            house = "S"
        elif re.search(r"\bASSEMBLY\w*|\bASM\b|\bASSM\b", " ".join(T)) and not re.search(r"\b(SENATE|SENATOR|SEN)\b", " ".join(T)):
            house = "A"
        hits = set()
        for i, t in enumerate(T):
            for c in self.by_last.get(t, ()):
                n = len(c["last"])
                if tuple(T[i - n + 1:i + 1]) != c["last"]:
                    continue
                j = i - n          # the token before the surname
                prev = T[j] if j >= 0 else ""
                if not (prev in BOSS_TITLE or prev in c["first"] or first_name(prev) in c["first"] or len(prev) == 1):
                    continue
                if house and c["houses"] and house not in c["houses"]:
                    continue
                if c["years"] and not ({year - 1, year, year + 1} & c["years"]):
                    continue
                hits.add(c["node"])
        return hits.pop() if len(hits) == 1 else None


def revolving_door(a, R):
    g = sqlite3.connect(f"file:{a.graph}?mode=ro", uri=True)
    s = duckdb.connect(a.stage, read_only=True)
    s.execute("SET memory_limit='1500MB'")
    s.execute("SET threads=2")
    d = duckdb.connect()
    d.execute("SET memory_limit='1000MB'")
    log("revolving door")
    recs = load_staff(s, g)
    L, ext = load_lobbyists(s, g)
    LM = lawmakers(g, d, a.bills)
    firm_names = dict(g.execute("select ext_id, name from entities where ext_id is not null and kind in ('firm', 'org', 'committee')"))
    candidates = {i for (i,) in g.execute("select id from entities where kind = 'candidate'")}

    # Lawmakers: the roll-call roster, and people a gift report lists as Senator or Assembly Member when the roster
    # or a candidate has their name or two different filers list them that way (a staffer is sometimes written
    # down under the member's title).
    lm_key = defaultdict(set)
    for node, x in LM.items():
        lm_key[key_of(x["p"])].add(node)
    titled = defaultdict(lambda: {"reps": set(), "cand": False})
    for r in recs:
        if r["cat"] == "lawmaker":
            t = titled[key_of(r["p"])]
            t["reps"].add(r["rep"])
            t["cand"] = t["cand"] or r["node"] in candidates
    confirmed = {k for k, v in titled.items() if k in lm_key or v["cand"] or len(v["reps"]) >= 2}
    n0 = len(recs)
    recs = [r for r in recs if r["cat"] != "lawmaker" or key_of(r["p"]) in confirmed]
    log(f"  lawmakers named in gift reports: {len(confirmed):,} confirmed; {n0 - len(recs):,} records with a lawmaker's "
        "title but no other sign of one left out")

    # Lawmakers whose offices staff positions name
    B = Bosses()
    gl = defaultdict(lambda: {"years": set(), "houses": set(), "node": None, "p": None})
    for r in recs:
        if r["cat"] == "lawmaker":
            x = gl[key_of(r["p"])]
            x["years"].add(r["date"].year)
            P = norm_pos(r["pos"])
            x["houses"] |= {"S"} if re.search(r"\bSENAT", P) else {"A"} if re.search(r"\bASSEMBL|\bASM\b", P) else set()
            x["node"] = x["node"] or r["node"]
            x["p"] = x["p"] or r["p"]
    for node, x in LM.items():
        k = key_of(x["p"])
        yrs = set(range(x["first"].year, x["last"].year + 1)) | gl.get(k, {"years": set()})["years"]
        B.add(node, x["p"], x["houses"], yrs)
    for k, x in gl.items():
        if k not in lm_key and x["node"]:
            B.add(x["node"], x["p"], x["houses"], x["years"])

    # People in government by name key: staff and lawmakers from gift reports, lawmakers from roll calls.
    gov = defaultdict(list)
    for r in recs:
        gov[key_of(r["p"])].append(r)
    for node, x in LM.items():
        for when in (x["first"], x["last"]):
            gov[key_of(x["p"])].append({"fid": None, "rep": None, "ben": x["name"], "pos": "lawmaker (floor votes)",
                                        "date": when, "lo": when, "cat": "lawmaker", "amt": 0.0, "p": x["p"],
                                        "node": node, "vote": True})
    byname = defaultdict(list)
    for fid, x in L.items():
        byname[key_of(x["p"])].append(fid)
    keys = set(gov) & set(byname)
    cnt = name_counts(g, keys)
    log(f"  names in both government records and lobbyist registrations: {len(keys):,}")

    cands, tally = [], defaultdict(int)
    for k in sorted(keys):
        for fid in byname[k]:
            lob = L[fid]
            rs = [r for r in gov[k] if agree(r["p"], lob["p"]) is not None]
            if not rs:
                tally["middle initial disagrees"] += 1
                continue
            mid = any(agree(r["p"], lob["p"]) == "middle" for r in rs)
            before = sorted((r for r in rs if r["date"] < lob["first"]), key=lambda r: r["date"])
            # a conflict needs a record surely inside a lobbying period: its earliest possible day falls after the
            # period's start plus the start date's own uncertainty (registrations are dated to the day; links and
            # quarterly reports often only to the quarter)
            inside = [r for r in rs if any(sp[0] + dt.timedelta(days=SLACK if sp[2] == "registration" else 92) < r["lo"]
                                           <= sp[1] for sp in lob["spans"])]
            lawmaker = any(r["cat"] == "lawmaker" for r in before)
            common = cnt.get(k, 0) > RARE and not lawmaker
            rule = ("lobbied first" if not before else "records while registered" if inside else
                    "common name" if common and not mid else "kept")
            tally[rule] += 1
            cands.append({"key": k, "fid": fid, "lob": lob, "recs": rs, "before": before, "inside": inside, "mid": mid,
                          "n": cnt.get(k, 0), "rule": rule, "lawmaker": lawmaker})
    log("  pairs: " + ", ".join(f"{k} {v:,}" for k, v in sorted(tally.items(), key=lambda kv: -kv[1])))

    O = Out(R)
    top, rows_out = [], []
    for c in cands:
        if c["rule"] != "kept":
            continue
        lob, bf = c["lob"], c["before"]
        # the first sign of lobbying after the government records: a registration, a firm's or employer's link
        # to the lobbyist, or the lobbyist's own quarterly report
        spans = sorted(lob["spans"], key=lambda sp: (sp[0], SOURCE_ORDER[sp[2]]))
        start = spans[0][0]
        soon = [sp for sp in spans if sp[0] <= start + dt.timedelta(days=180)]
        firm_id = next((sp[4] for sp in soon if sp[4]), None)
        # the name as the registration or report wrote it; the filer record's name can be years old
        firm = (next((sp[3] for sp in soon if sp[3] and sp[2] in ("registration", "quarterly report")), "")
                or next((sp[3] for sp in spans if sp[3]), "") or "a firm or employer not named in the data")
        filing = next((sp[5] for sp in spans if sp[5]), None)
        when = mdy(start)
        firm_node = ext.get(firm_id) if firm_id else None
        firm_ids = {sp[4] for sp in spans if sp[4]}
        who, lnode = lob["name"], lob["node"]
        fn = show_name(lob["p"]).split()[0]
        gifts = sum(r["amt"] for r in bf if r["fid"])
        later_gifts = [r for r in bf if r["fid"] and r["rep"] in firm_ids]
        from_later = sum(r["amt"] for r in later_gifts)
        givers = sorted({firm_names.get(r["rep"], "") for r in later_gifts} - {""})
        gift_txt = (f" Lobbyists reported {money(gifts)} in gifts to {fn} while in government"
                    + (f", {money(from_later)} of it from {' and '.join(givers[:2])}, which later employed {fn} as a "
                       "lobbyist" if from_later >= NOTABLE / 2 else "") + "." if gifts else "")
        if c["lawmaker"]:
            lmr = [r for r in bf if r["cat"] == "lawmaker"]
            votes = [r for r in lmr if r.get("vote")]
            lr = votes[-1] if votes else lmr[-1]
            node = lr["node"]
            houses = LM[node]["houses"] if node in LM else gl.get(c["key"], {"houses": set()})["houses"]
            title = "Senator" if houses == {"S"} else "Assembly Member" if houses == {"A"} else "lawmaker"
            how = "last floor vote" if votes else f"last gift report listing {fn} as {lr['pos']}"
            gap = span_words(lr["date"], start)
            rank = (0, -start.toordinal())
            O.put(lnode, rank, f"Former {title} {who}: {how} on {mdy(lr['date'])}; first appears as a registered lobbyist, "
                  f"with {firm}, on {when}, {gap} later." + gift_txt, filing, node, gifts)
            if node and node != lnode:
                O.put(node, rank, f"First appears as a registered lobbyist, with {firm}, on {when}, {gap} after the {how} "
                      f"({mdy(lr['date'])})." + gift_txt, filing, lnode, gifts)
            if firm_node:
                O.put(firm_node, rank, f"Former {title} {who} first appears as a lobbyist here on {when}, {gap} after the "
                      f"{how} ({mdy(lr['date'])}).", filing, lnode or node, None)
            top.append((rank, [R.get(lnode) or R.get(node), round(gifts),
                               f"Former {title} {who} first appears as a registered lobbyist, with {firm}, on {when}, "
                               f"{gap} after the {how} ({mdy(lr['date'])})"]))
            rows_out.append((c, "lawmaker", title, start, firm, node))
            continue
        staff = [r for r in bf if r["cat"] != "lawmaker"]
        best = max(staff, key=lambda r: (tier(r["pos"]), r["date"]))
        t = tier(best["pos"])
        listed = (f"listed as {best['pos']} in lobbyists' gift reports" +
                  (f" ({len(staff)} reports, {mdy(staff[0]['date'])} to {mdy(staff[-1]['date'])})" if len(staff) > 1
                   else f" on {mdy(staff[-1]['date'])}"))
        snode = next((r["node"] for r in reversed(staff) if r["node"]), None)
        # the lawmaker whose office the latest staff record names, with that office's last record
        boss, brec = None, None
        for r in reversed(staff):
            b = B.find(r["pos"], r["date"].year)
            if b and boss is None:
                boss, brec = b, r
            if b and b == boss and r["date"] > brec["date"]:
                brec = r
        gap = span_words(staff[-1]["date"], start)
        rank = (3 - t - (1 if from_later >= NOTABLE else 0), -start.toordinal())
        O.put(lnode, rank, f"{who} was {listed}; first appears as a registered lobbyist, with {firm}, on {when}, {gap} "
              "after the last." + gift_txt, filing, boss or snode, gifts)
        if snode and snode != lnode:
            O.put(snode, rank, f"Later a registered lobbyist: {who} first appears as one, with {firm}, on {when}, {gap} "
                  f"after the last gift report listing {fn} as {staff[-1]['pos']} ({mdy(staff[-1]['date'])}).", filing,
                  lnode, gifts)
        if firm_node:
            O.put(firm_node, rank, f"{who} first appears as a lobbyist here on {when}; {gap} before, {fn} was {listed}."
                  + gift_txt, filing, lnode or snode, None)
        if boss:
            O.put(boss, rank, f"Former staff member {who} ({brec['pos']}, last listed {mdy(brec['date'])}) first "
                  f"appears as a registered lobbyist, with {firm}, on {when}.", filing, lnode or snode, None)
        top.append((rank, [R.get(lnode) or R.get(snode), round(gifts),
                           f"{who}, {listed.replace('listed as ', '', 1)}, first appears as a registered lobbyist, with "
                           f"{firm}, on {when}" + (f"; {money(from_later)} of the gifts reported to {fn} while in "
                                                   "government came from that firm or employer"
                                                   if from_later >= NOTABLE else "")]))
        rows_out.append((c, "staff", best["pos"], start, firm, boss))
    top.sort(key=lambda x: x[0])
    nl = sum(1 for x in rows_out if x[1] == "lawmaker")
    log(f"  kept: {len(rows_out):,} ({nl} former lawmakers, {len(rows_out) - nl} staff; "
        f"{sum(1 for x in rows_out if x[1] == "staff" and x[5]):,} staff tied to a lawmaker's office)")
    if a.dump:
        dump(a.dump, cands, rows_out)
    desc = ("People listed as legislative or agency staff in lobbyists' gift reports, and lawmakers on the roll calls or "
            "in those reports, who later registered as California lobbyists: same first and last name, every government "
            f"record dated before the first sign of lobbying and none while registered, and names shared by more than {RARE} "
            "people in the data only with the same middle initial. Moving into lobbying is legal and common (lawmakers "
            "may not lobby the Legislature for a year), and two people can share a name, so check the registration.")
    return O.write(a.out, "rd", "Revolving door", desc, [x[1] for x in top if x[1][0] is not None])


def dump(path, cands, rows_out):
    kept = {id(c): (kind, pos, start, firm, node) for c, kind, pos, start, firm, node in rows_out}
    with open(path, "w", newline="") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(["rule", "kind", "lobbyist_id", "lobbyist", "lob_city", "lob_first", "reg_date", "firm", "persons_same_name",
                    "middle_agrees", "n_gov_records", "gov_first", "gov_last_before", "kinds", "position", "boss",
                    "beneficiary_spellings", "inside_dates"])
        for c in cands:
            rs = sorted(c["recs"], key=lambda r: r["date"])
            k = kept.get(id(c))
            sp = min(c["lob"]["spans"])
            w.writerow([c["rule"], k[0] if k else "", c["fid"], show_name(c["lob"]["p"]), c["lob"]["city"], c["lob"]["first"],
                        k[2] if k else "", k[3] if k else sp[3], c["n"], c["mid"], len(rs), rs[0]["date"],
                        c["before"][-1]["date"] if c["before"] else "", ",".join(sorted({r["cat"] for r in rs})),
                        k[1] if k else max(rs, key=lambda r: tier(r["pos"]))["pos"], k[4] if k else "",
                        " | ".join(sorted({r["ben"] for r in rs}))[:200], ",".join(str(r["date"]) for r in c["inside"][:5])])
    log(f"  wrote {path}")


def parse(argv):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("graph")
    p.add_argument("out")
    p.add_argument("bills")
    p.add_argument("stage")
    p.add_argument("positions", nargs="?", help="not used; accepted so every pattern module takes the same arguments")
    p.add_argument("--dump", help="write every candidate pair, kept or not, to this TSV")
    return p.parse_args(argv)


def main(argv=None):
    a = parse(argv if argv is not None else sys.argv[1:])
    revolving_door(a, row_ids(a.out))


if __name__ == "__main__":
    main()
