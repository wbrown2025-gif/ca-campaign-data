"""Form 700 Statements of Economic Interests (stage with influence.stage_f700).

Each statement's filer goes through the officials index, so a lawmaker's investments, income and gifts
land on the node that holds their campaigns and votes; other filers become 'official' nodes. Companies
and gift or income sources are matched to the graph's organizations by name (a source written as a
plain personal name, and not known as an organization, becomes a person).

Edges (source "fppc:form700"; filing_id is the staged statement key "f700:...", see stage_f700):
  holds     official -> company   A-1 investment, A-2 business entity or trust, or an investment held
                                  through an A-2 business. One edge per official, company and schedule,
                                  from the latest statement listing it: amount = lower bound of that value
                                  range, note = range, kind, description and the years listed.
  income    source -> official    C income and C loans, B real-property loans and tenants paying $10,000+
                                  rent, A-2 sources of $10,000+ income to the official's business, E travel
                                  payments reported as income. One edge per source, official and kind, from
                                  the latest statement: amount = lower bound of its range (or the exact
                                  amount), note = range, kind and years listed.
  position  official -> business  title held (A-2, C; a spouse's job is not the official's) and 700-P
                                  prospective employment; note = title and years listed.
  gift      source -> official    D gifts (category "Form 700 gift") and E gifted travel ("Form 700 travel"),
                                  one edge per gift line; a gift repeated on an amendment or a candidate
                                  statement is counted once. amount = value, date = gift date. A gift the
                                  giver already reported as a lobbying expense (same giver node, official
                                  and amount, within a month) keeps its edge with amount NULL and n = 0, so
                                  link totals and counts are the giver's report alone while the official's
                                  disclosure stays on record; its note ends "Form 700 value $X" (pattern f7
                                  reads it).
C income with no gross income range (the form's "No Income - Business Position Only") is a position, not income.
Statements outside the searched offices (stage_f700's in_scope) are left out.
Aggregated edges are dated at the latest statement's period end; their notes end "Form 700 YEARS".
Real property stays in the stage; its cities are added to the official's description when that is short.
"""
import datetime as dt
import re
from collections import Counter, defaultdict

import duckdb

from .load_calaccess import TITLES
from .load_extra import officials_of
from .normalize import clean, first_name, org_key

S = "fppc:form700"
LEGISLATURE = {"STATE ASSEMBLY", "STATE SENATE"}
JUNK = re.compile(r"^(N ?A|NONE|NO|NOT APPLICABLE|VARIOUS|MULTIPLE|SEE ATTACHED.*|SEE ATTACHMENT.*|SEE SCHEDULE.*|"
                  r"SEE ABOVE|SAME|SELF|SELF EMPLOYED|SPOUSE|MY SPOUSE|CONFIDENTIAL|PRIVATE CLIENTS?|CLIENTS?|"
                  r"VARIOUS CLIENTS|UNKNOWN|TBD|X+|0+|INDIVIDUALS?|TENANTS?|VARIOUS TENANTS|RETIRED|REDACTED)$")
TITLE = re.compile(r"^(THE )?(HON|HONORABLE|DR|MR|MRS|MS|MX|SENATOR|SEN|ASSEMBLYMEMBER|ASSEMBLYMAN|ASSEMBLYWOMAN|"
                   r"SUPERVISOR|MAYOR|COUNCILMEMBER|JUDGE|REV|REVEREND)\b\.?\s*", re.I)
CREDENTIAL = {"JR", "SR", "II", "III", "IV", "MD", "DDS", "DMD", "DO", "DVM", "ESQ", "CPA", "PHD", "JD", "RN", "PE"}
ORGISH = re.compile(
    r"\b(INC|LLC|LLP|LP|CORP|CORPORATION|COMPANY|CO|LTD|PC|PLC|APC|NA|ASSOCIATION|ASSN|ASSOC|ASSOCIATES|SOCIETY|"
    r"FOUNDATION|FUND|TRUST|BANK|CREDIT|UNIVERSITY|COLLEGE|SCHOOL|SCHOOLS|INSTITUTE|CENTER|CENTRE|HOSPITAL|CLINIC|"
    r"MEDICAL|HEALTH|HEALTHCARE|CHURCH|TRIBE|TRIBAL|BAND|NATION|RANCHERIA|INDIANS|COUNCIL|COMMITTEE|PAC|PARTY|"
    r"CAUCUS|CLUB|LEAGUE|UNION|ALLIANCE|COALITION|NETWORK|GROUP|PARTNERS|PARTNERSHIP|HOLDINGS|ENTERPRISES|"
    r"INDUSTRIES|SERVICES|SOLUTIONS|SYSTEMS|TECHNOLOGIES|TECHNOLOGY|PROPERTIES|PROPERTY|INVESTMENTS|CAPITAL|"
    r"MANAGEMENT|REALTY|DEVELOPMENT|CONSULTING|GOVERNMENT|DEPARTMENT|DEPT|AGENCY|AUTHORITY|DISTRICT|COUNTY|CITY|"
    r"STATE|OFFICE|BOARD|COMMISSION|CALIFORNIA|AMERICA|AMERICAN|NATIONAL|INTERNATIONAL|GLOBAL|USA|US|UNITED|"
    r"FEDERATION|CHAMBER|BUREAU|PROJECT|PROGRAM|FORUM|CONFERENCE|SUMMIT|MUSEUM|THEATRE|THEATER|ARTS|SPORTS|TEAM|"
    r"AIRPORT|AIRLINES|HOTEL|RESORT|CASINO|RESTAURANT|WINERY|VINEYARDS|FARMS|FARM|RANCH|MARKET|STORE|MEDIA|NEWS|"
    r"TIMES|PRESS|ENERGY|POWER|ELECTRIC|GAS|WATER|OIL|WIRELESS|PHARMA|LABS|LABORATORIES|LAW|FIRM|BROTHERS|BROS|"
    r"SONS|AND|OF|FOR|THE|INSURANCE|FINANCIAL|SECURITIES|BROKERAGE|ADVISORS|EDUCATION|ACADEMY|COMMUNITY|"
    r"FAMILY|ESTATE|RETIREMENT|PENSION|PLAN|ACCOUNT|IRA|LIVING|REVOCABLE|IRREVOCABLE|ELECT|REELECT|OFFICEHOLDER|"
    r"ASSEMBLY|SENATE|PARLIAMENT|CONGRESS|TEMPLE|MOSQUE|SYNAGOGUE|GURDWARA|PARISH|DIOCESE|VOTERS|FRIENDS|"
    r"PHOTOGRAPHY|STUDIO|STUDIOS|DESIGN|DESIGNS|CATERING|FLOWERS|FLORIST|BAKERY|CAFE|GRILL|KITCHEN|WINE|WINES|"
    r"CELLARS|BREWING|PRODUCTIONS|ENTERTAINMENT|EVENTS|TRAVEL|TOURS|CONSULATE|GENERAL|INTERPRETATION|"
    r"L L C|L L P|L P|P C|N A)\b")
RANGE = re.compile(r"\$?\s*([\d,]+(?:\.\d+)?)\s*(?:-|–|TO)\s*\$?\s*([\d,]+)", re.I)
OVER = re.compile(r"(?:OVER|MORE THAN|GREATER THAN|ABOVE)\s*\$?\s*([\d,]+)", re.I)
SPOUSE = re.compile(r"SPOUSE|DOMESTIC PARTNER|HUSBAND|WIFE", re.I)
TRUSTY = re.compile(r"\bTRUST\b", re.I)


def tidy(name):
    """Source or company name as written, without stray asterisks and footnote marks; None for blanks."""
    s = re.sub(r"\s+", " ", str(name or "")).strip(" *†#;,.-")
    if not s or JUNK.match(clean(s)) or len(clean(s)) < 2:
        return None
    return s


# Brokerage statements list stocks with share class, ticker and listing words, and abbreviate ("CISCO SYS INC",
# "ALPHABET INC CLASS A (GOOGL)", "US BANCORP COM NEW", "UNION PAC CORP").
LISTING = re.compile(r"(?:[\s,.-]+(?:(?:CLASS|CL|SER(?:IES)?)\.?\s*[A-C]|CAP(?:ITAL)?\s+(?:STK|STOCK)|COM(?:MON)?(?:\s+(?:STOCK|STK|SHARES|SHS))?|"
                     r"(?:ORD(?:INARY)?\s+)?(?:SHARES|SHS)|(?:SPONSORED\s+|SPON\s+)?ADRS?|ADS|NEW|STOCK|STK)|"
                     r"\s*\((?:DEL|DE|[A-Z.]{1,6})\))+\s*$", re.I)
ABBR = {"SYS": "SYSTEMS", "FINL": "FINANCIAL", "PAC": "PACIFIC", "COS": "COMPANIES", "MFG": "MANUFACTURING",
        "HLDGS": "HOLDINGS", "HLDG": "HOLDING", "GRP": "GROUP", "SVCS": "SERVICES", "INDS": "INDUSTRIES",
        "INTL": "INTERNATIONAL", "NY": "NEW YORK", "MTRS": "MOTORS", "ENTMT": "ENTERTAINMENT", "PPTYS": "PROPERTIES",
        "TECHNOLOGI": "TECHNOLOGIES", "SEMI-CONDUCTOR": "SEMICONDUCTOR"}
FLIP = re.compile(r"^(DISNEY) (WALT)\b", re.I)


def listed(name):
    """A stock's name without listing noise, abbreviations spelled out: 'CISCO SYS INC' -> 'CISCO SYSTEMS INC',
    'ALPHABET INC CLASS A (GOOGL)' -> 'ALPHABET INC', 'Disney Walt Co' -> 'Walt Disney Co'."""
    s, prev = name, None
    while s != prev:
        prev = s
        s = LISTING.sub("", s).strip(" ,.-")
    s = re.sub(r"\bSEMI CONDUCTOR\b", "SEMICONDUCTOR", s, flags=re.I)
    s = FLIP.sub(r"\2 \1", s)
    def spell(t):
        full = ABBR.get(t.upper().rstrip(".,"))
        return t if full is None else full.title() if t[1:].islower() else full
    s = " ".join(spell(t) for t in s.split())
    return s if len(clean(s)) >= 2 else name


def low(v):
    """Lower bound of a Form 700 value range ('$10,001 - $100,000' -> 10001, 'Over $1,000,000' -> 1000001)."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v)
    m = RANGE.search(s)
    if m:
        return float(m.group(1).replace(",", ""))
    m = OVER.search(s)
    if m:
        return float(m.group(1).replace(",", "")) + 1
    try:
        return float(s.replace("$", "").replace(",", "").strip())
    except ValueError:
        return None


def money(v):
    return f"${v:,.0f}" if v is not None and v == int(v) else (f"${v:,.2f}" if v is not None else "")


def city_state(addr):
    """('LAKESIDE', 'CA') from '1932 Wildcat Canyon Rd., Lakeside CA 92040'; (None, None) when unclear."""
    parts = [p.strip() for p in re.sub(r"\s+", " ", str(addr or "")).split(",") if p.strip()]
    if not parts:
        return None, None
    m = re.match(r"^(?:(?P<city>[A-Za-z][A-Za-z .'-]*?)\s+)?(?P<st>[A-Z]{2}|Ca|Calif\.?|California)\.?"
                 r"(?:\s+\d{5}(?:-\d{4})?)?$", parts[-1])
    if not m:
        return None, None
    st = m.group("st").upper()
    st = "CA" if st.startswith("CA") else st
    city = m.group("city")
    if not city and len(parts) >= 2 and re.fullmatch(r"[A-Za-z][A-Za-z .'-]*", parts[-2]):
        city = parts[-2]
    city = clean(city) if city else None
    if city and (len(city) < 3 or re.search(r"\b(SUITE|STE|FLOOR|FL|UNIT|BOX|BLVD|STREET|ST|AVE|RD|DR|WAY)\b", city)):
        city = None
    return city, st


def place(city):
    """'SACRAMENTO, CA 95814' -> 'Sacramento'."""
    c = re.split(r",|\s+(?:CA|CALIF\.?|CALIFORNIA)\b|\s+\d{5}", str(city or "").strip(), flags=re.I)[0].strip(" .")
    return c.title() if c and not re.search(r"\d|REDACT", c, re.I) else None


def person_name(name):
    """(first, last) when a source is written as a plain personal name ('Jane Q. Doe', 'Doe, Jane'), else None."""
    s = TITLE.sub("", name.strip())
    if "&" in s or "/" in s or re.search(r"\d", s) or ORGISH.search(clean(s)):
        return None

    def words(x):
        return [t for t in re.findall(r"[^\W\d_][\w'.-]*", x) if clean(t) not in CREDENTIAL and clean(t)]

    if s.count(",") == 1:
        last, first = (words(x) for x in s.split(","))
        if first and last and len(first) <= 2 and len(last) <= 2:
            return first[0].strip("."), " ".join(last)
        return None
    toks = words(s)
    if not 2 <= len(toks) <= 4 or len(clean(toks[0])) == 1 or len(clean(toks[-1])) == 1:
        return None
    return toks[0].strip("."), toks[-1]


def year_span(years):
    ys = sorted({y for y in years if y})
    out, i = [], 0
    while i < len(ys):
        j = i
        while j + 1 < len(ys) and ys[j + 1] == ys[j] + 1:
            j += 1
        out.append(str(ys[i]) if i == j else f"{ys[i]}-{ys[j]}")
        i = j + 1
    return ", ".join(out)


def mdy(d):
    s = str(d or "")[:10]
    return f"{int(s[5:7])}/{int(s[8:10])}/{s[:4]}" if len(s) == 10 and s[4] == "-" else s


def lawmaker_finder(g):
    """Match a sitting lawmaker's Form 700 name to the roll-call roster (g.seats, filled by load_bills): any word of
    the last name, plus the same first initial or a shared given name; a last name no other lawmaker has is enough."""
    seats = getattr(g, "seats", None) or {}
    if not seats:
        return None
    by_word = defaultdict(set)
    info = {}
    for e in seats:
        while e in g.remap:
            e = g.remap[e]
        nm = g.name_of(e) or ""
        if "," in nm:
            last, _, first = nm.partition(",")
            toks = clean(TITLES.sub("", first.upper())).split() + clean(last).split()
        else:
            toks = clean(TITLES.sub("", nm.upper())).split()
        toks = [t for t in toks if t not in ("JR", "SR", "II", "III", "IV")]
        if len(toks) < 2:
            continue
        info[e] = (first_name(toks[0]), set(toks))
        for t in toks[1:]:
            if len(t) > 2:
                by_word[t].add(e)

    def find(first, last):
        words = [t for t in clean(last).split() if len(t) > 2 and t not in ("JR", "SR", "III")]
        given = clean(first).split()
        f = first_name(given[0]) if given else ""
        hits = {e for t in words for e in by_word.get(t, ())}
        good = {e for e in hits if (f and info[e][0][:1] == f[:1]) or set(given) & info[e][1]}
        if len(good) == 1:
            return good.pop()
        if not good and len(hits) == 1:
            return hits.pop()
        return None

    find.seats = {g.remap.get(e, e) for e in seats}
    return find


def load_f700(g, path, log=print):
    con = duckdb.connect(path, read_only=True)
    off = officials_of(g)
    first_new = len(g.rows) + 1          # ids from here on were made by this loader
    filings = {}
    # statements the searches were not for (county treasury staff found by a search for "Treasurer") stay in the stage
    scoped = "in_scope" in {r[0] for r in con.execute("DESCRIBE filings").fetchall()}
    for (fid, first, last, agency, pos, stype, year, period, filed) in con.execute(
            f"""SELECT filing_id, first_name, last_name, agency, position, statement_type, filing_year,
                       CAST(period_end AS VARCHAR), CAST(filed_date AS VARCHAR) FROM filings
                {'WHERE in_scope' if scoped else ''}""").fetchall():
        filings[fid] = (first, last, agency, pos, stype, year, period, filed)
    skipped = con.execute("SELECT count(*) FROM filings").fetchone()[0] - len(filings)

    # ---- filers ----
    holders = {clean(f"{r[0] or ''} {r[1] or ''}") for r in con.execute(
        """SELECT DISTINCT first_name, last_name FROM filings WHERE statement_type IN ('Annual', 'Assuming', 'Leaving')
           AND upper(agency) IN ('STATE ASSEMBLY', 'STATE SENATE')""").fetchall()}
    lawmaker = lawmaker_finder(g)
    who, by_name, fixed = {}, {}, 0
    for fid, (first, last, agency, pos, stype, year, period, filed) in sorted(filings.items(), key=lambda kv: kv[1][7] or ""):
        name = " ".join(x for x in (first, last) if x)
        if not name:
            continue
        key = clean(name)
        if key not in by_name:
            role = pos if clean(agency) in LEGISLATURE else ", ".join(x for x in (pos, agency) if x)
            # resolve() makes a new 'official' node when the name is unknown, so look for the lawmaker first
            e = off.resolve(g, name, role or "Form 700 filer", S) if lawmaker is None or off.find(name) else None
            if lawmaker and key in holders and (e is None or e not in lawmaker.seats):
                # A sitting lawmaker's legal name often differs from the campaign and roll-call name (Joshua and
                # Josh, Mialisa and Mia, Weber Pierson and Weber): use the roll-call node when it is clear.
                alt = lawmaker(first, last)
                if alt:
                    e = alt
                    fixed += 1
                    g.alias[(e, name, S)] += 1
            if e is None:
                e = off.resolve(g, name, role or "Form 700 filer", S)
            while e in g.remap:          # wired after merge_people: the surviving node
                e = g.remap[e]
            by_name[key] = e
        who[fid] = by_name[key]
    people = {e for e in by_name.values() if e}
    matched = {e for e in people if e < first_new}
    log(f"  Form 700 statements: {len(filings):,} ({skipped:,} outside the searched offices left out); filers: {len(people):,} "
        f"({sum(1 for e in matched if g.kind_of(e) == 'candidate'):,} matched a candidate, "
        f"{sum(1 for e in matched if g.kind_of(e) == 'official'):,} an existing official, {len(people) - len(matched):,} new; "
        f"{fixed} lawmakers found under their roll-call name)")

    def known_org(nm):
        k = org_key(nm)
        return ("org", k) in g.ids or k in g.org_alias

    def org(name, addr=None, cs=None):
        nm = tidy(name)
        if not nm:
            return None
        city, st = city_state(cs or addr)
        return g.org(nm, city, st, S)

    def company(name):
        """A listed investment (A-1, or held through an A-2 business): the name as written when the graph knows it,
        else the name without share class, ticker and abbreviations, so 'ALPHABET INC CLASS A (GOOGL)' finds
        Alphabet and 'TJX COS INC NEW' and 'TJX Cos Inc' make one node."""
        nm = tidy(name)
        if not nm:
            return None
        return g.org(nm if known_org(nm) else listed(nm), None, None, S)

    # given names seen on the graph's people, so 'Pomona Fairplex' or 'Etude Wines' is not taken for a person
    given = Counter(k[1].split("|")[1] for k in g.ids if k[0] == "person" and k[1].count("|") == 2)
    common = {f for f, n in given.items() if n >= 25 and len(f) > 1}

    def source(name, addr=None, cs=None):
        """Gift, income or loan source: another official or candidate when the name is one ('Assemblymember Corey
        Jackson' sending flowers), a person when it is plainly a person's name, else an organization."""
        nm = tidy(name)
        if not nm:
            return None
        city, st = city_state(cs or addr)
        p = person_name(nm)
        if p and not known_org(nm):
            e = off.find(nm)
            if e:
                g.alias[(e, nm, S)] += 1
                return e
            if first_name(p[0]) in common or clean(p[0]) in common:
                return g.person(p[1], p[0], city, st, S)
        return g.org(nm, city, st, S)

    # ---- aggregated ties: one edge per official, counterpart and kind ----
    ties = {}

    def tie(type_, o, other, cat, fid, amount, text):
        if not o or not other or o == other:
            return
        _, _, _, _, _, year, period, filed = filings[fid]
        t = ties.setdefault((type_, o, other, cat), {"years": set(), "fids": set(), "best": None})
        t["years"].add(year)
        t["fids"].add(fid)
        rank = (period or "", filed or "", amount or 0)
        if t["best"] is None or rank > t["best"][0]:
            t["best"] = (rank, fid, amount, text, period)

    def q(table, cols):
        """Schedule rows of the statements loaded here (in scope, filer resolved), so no node is made without an edge."""
        return [r for r in con.execute(f"SELECT filing_id, {cols} FROM {table}").fetchall() if who.get(r[0])]

    def join(*xs):
        return "; ".join(str(x) for x in xs if x not in (None, ""))

    for fid, name, act, fmv, nature, acq, disp in q(
            "a1", "business_name, business_activity, fair_market_value, nature_of_investment, "
                  "CAST(date_acquired AS VARCHAR), CAST(date_disposed AS VARCHAR)"):
        tie("holds", who.get(fid), company(name), "Form 700 investment (A-1)", fid, low(fmv),
            join(fmv, nature, act, acq and f"acquired {mdy(acq)}", disp and f"disposed {mdy(disp)}"))

    for (fid, ent, addr, act, fmv, nature, pos, gross, srcs, hb, hact, hfmv, hnat) in q(
            "a2", "entity_name, entity_address, business_activity, fair_market_value, nature_of_investment, "
                  "business_position, gross_income, income_sources, held_business_name, held_business_activity, "
                  "held_fair_market_value, held_nature_of_interest"):
        o = who.get(fid)
        nm = tidy(ent)
        e = None
        if nm and not (TRUSTY.search(nm) and not known_org(nm)):   # family and living trusts stay in the stage
            e = org(nm, addr)
            tie("holds", o, e, "Form 700 business entity or trust (A-2)", fid, low(fmv),
                join(fmv, nature, act, gross and f"gross income to it {gross}"))
            if tidy(pos):
                tie("position", o, e, "Form 700 business position (A-2)", fid, None, join(pos, act))
        for s_ in re.split(r"[;\n]", srcs or ""):
            tie("income", source(s_), o, "Form 700 income to the official's business (A-2)", fid, None,
                f"source of $10,000 or more to {nm or 'a business entity or trust'}")
        if tidy(hb):
            tie("holds", o, company(hb), "Form 700 held through a business (A-2)", fid, low(hfmv),
                join(hfmv, hnat, hact, f"held through {nm or 'a business entity or trust'}"))

    for (fid, name, addr, act, pos, gross, consid, sale, comm) in q(
            "c_income", "source_name, source_address, business_activity, business_position, gross_income, "
                        "consideration, sale_of, commission_source"):
        o = who.get(fid)
        s_ = source(name, addr)
        spouse = bool(SPOUSE.search(consid or ""))
        # no gross income range is the form's "No Income - Business Position Only" box (unpaid boards, "no income
        # received"): a position, not income
        if gross:
            tie("income", s_, o, "Form 700 spouse's income (C)" if spouse else "Form 700 income (C)", fid, low(gross),
                join(gross, consid, sale and f"sale of {sale}", comm and f"commission or rent from {comm}", act))
        if tidy(pos) and not spouse and not SPOUSE.search(pos):
            tie("position", o, s_, "Form 700 business position (C)", fid, None, join(pos, act))

    for (fid, name, addr, act, hb, rate, term, sec) in q(
            "c_loan", "lender_name, lender_address, business_activity, highest_balance, CAST(interest_rate AS VARCHAR), "
                      "term, security"):
        tie("income", source(name, addr), who.get(fid), "Form 700 loan (C)", fid, low(hb),
            join(f"loan, highest balance {hb}" if hb else "loan", rate and f"{float(rate):g}% interest",
                 term and f"term {term}", sec and f"secured by {sec}", act))

    detail_cities = defaultdict(lambda: (0, set()))
    for (fid, city, rgross, rsrcs, lender, laddr, hb, rate, term, lact) in q(
            "b", "city, rental_gross_income, rental_income_sources, lender_name, lender_address, highest_balance, "
                 "CAST(interest_rate AS VARCHAR), term, lender_business_activity"):
        o = who.get(fid)
        year = filings[fid][5] or 0
        city = place(city)
        if o and city:
            y, cs = detail_cities[o]
            if year > y:
                detail_cities[o] = (year, {city})
            elif year == y:
                cs.add(city)
        for s_ in re.split(r"[;\n]", rsrcs or ""):
            tie("income", source(s_), o, "Form 700 rental income (B)", fid, None,
                join(f"rent of $10,000 or more from property in {city or 'California'}",
                     rgross and f"gross rental income {rgross}"))
        if tidy(lender):
            tie("income", source(lender, laddr), o, "Form 700 real property loan (B)", fid, low(hb),
                join(f"loan on property in {city}" if city else "loan on real property",
                     hb and f"highest balance {hb}", rate and f"{float(rate):g}% interest", term and f"term {term}", lact))

    for (fid, name, addr, act, pos, acc) in q(
            "p700", "employer_name, employer_address, business_activity, business_position, CAST(acceptance_date AS VARCHAR)"):
        tie("position", who.get(fid), org(name, addr), "Form 700-P prospective employment", fid, None,
            join(pos and f"prospective employment: {pos}", act, acc and f"offer accepted {mdy(acc)}"))

    # ---- gifts and travel: one edge per line; a line repeated on another statement of the same filer counts once ----
    def dedupe(rows, key):
        by = defaultdict(lambda: defaultdict(list))
        for r in rows:
            o = who.get(r[0])
            if o:
                by[(o,) + key(r)][r[0]].append(r)
        out = []
        for per in by.values():
            fid, rs = max(per.items(), key=lambda kv: (len(kv[1]), filings[kv[0]][7] or ""))
            out.extend(rs)
        return out

    # A gift the giver already reported as a lobbying expense (CAL-ACCESS) is the same gift: same giver node, official
    # and amount, dated within a month. The graph keeps the giver's report, so link totals do not count it twice.
    rm = g.remap
    rev = defaultdict(list)             # surviving id -> merged ids, whose edges are renumbered only at finish
    for a_, b_ in rm.items():
        rev[b_].append(a_)
    unflushed = defaultdict(list)
    for e in g.edges:
        if e[2] == "gift" and e[7] != S:
            unflushed[rm.get(e[1], e[1])].append((rm.get(e[0], e[0]), e[3] or 0.0, e[4]))
    reported = {}

    def days(a, b):
        try:
            return abs((dt.date.fromisoformat(str(a)[:10]) - dt.date.fromisoformat(str(b)[:10])).days)
        except ValueError:
            return 9999

    def already(s_, o, amt, date):
        o, s_ = rm.get(o, o), rm.get(s_, s_)
        if o not in reported:
            got = list(unflushed.get(o, ()))
            for x in [o] + rev.get(o, []):
                got += [(rm.get(a, a), v or 0.0, d) for a, v, d in g.db.execute(
                    "SELECT src, amount, date FROM edges WHERE dst = ? AND type = 'gift' AND source <> ?", (x, S))]
            reported[o] = got
        return any(a == s_ and abs(v - (amt or 0.0)) < 1 and days(d, date) <= 31 for a, v, d in reported[o])

    def also(v):
        return f"also reported by the giver as a lobbying expense; Form 700 value ${v or 0:,.2f}"

    n_gift = n_travel = n_dup = 0
    gift_src = set()
    d_rows = q("d", "source_name, source_address, zip_code, business_activity, CAST(gift_date AS VARCHAR), value, description")
    for fid, name, addr, zipc, act, gd, val, desc in dedupe(d_rows, lambda r: (org_key(r[1]), r[5], round(r[6] or 0, 2))):
        s_ = source(name, f"{addr or ''} {zipc or ''}".strip())
        if s_ and already(s_, who[fid], val, gd or filings[fid][6]):
            g.edge(s_, who[fid], "gift", None, gd or filings[fid][6], "Form 700 gift", join(desc, also(val)), S, fid, 0)
            n_dup += 1
        elif s_:
            g.edge(s_, who[fid], "gift", val, gd or filings[fid][6], "Form 700 gift", desc or None, S, fid)
            gift_src.add(s_)
            n_gift += 1
    e_rows = q("e", "source_name, source_address, city_state, business_activity, CAST(date_start AS VARCHAR), "
                    "CAST(date_end AS VARCHAR), amount, payment_type, description, other_description, travel_destination")
    for (fid, name, addr, cs, act, d1, d2, amt, ptype, desc, other, dest) in dedupe(
            e_rows, lambda r: (org_key(r[1]), r[5], round(r[7] or 0, 2), (r[8] or "").lower())):
        s_ = source(name, addr, cs)
        what = join(other if (desc or "").lower() == "other" and other else desc,
                    other if other and (desc or "").lower() != "other" else None,
                    dest and f"travel to {dest}", d2 and d2 != d1 and f"{mdy(d1)} to {mdy(d2)}")
        if (ptype or "").strip().lower() == "income":
            tie("income", s_, who.get(fid), "Form 700 travel payment reported as income (E)", fid, amt, join(money(amt), what))
        elif s_ and who.get(fid) and already(s_, who[fid], amt, d1 or filings[fid][6]):
            g.edge(s_, who[fid], "gift", None, d1 or filings[fid][6], "Form 700 travel", join(what, also(amt)), S, fid, 0)
            n_dup += 1
        elif s_ and who.get(fid):
            g.edge(s_, who[fid], "gift", amt, d1 or filings[fid][6], "Form 700 travel", what or None, S, fid)
            gift_src.add(s_)
            n_travel += 1

    counts = defaultdict(int)
    for (type_, a, b, cat), t in ties.items():
        _, fid, amount, text, period = t["best"]
        note = join(text, f"Form 700 {year_span(t['years'])}")[:400]
        g.edge(a, b, type_, amount, period, cat, note, S, fid, len(t["fids"]))
        counts[type_] += 1

    # real property: the cities on the latest statement, when the official's description has room
    n_rp = 0
    for o, (y, cities) in detail_cities.items():
        add = "Form 700 real property: " + ", ".join(sorted(cities)[:3]) + (" and more" if len(cities) > 3 else "")
        cur = g.rows[o - 1][7] or ""
        if len(cur) + len(add) + 3 <= 140 and "Form 700 real property" not in cur:
            g.rows[o - 1][7] = f"{cur} | {add}" if cur else add
            n_rp += 1

    others = set(gift_src)
    for (type_, a, b, cat) in ties:
        others.add(a if type_ == "income" else b)
    log(f"  Form 700 ties: {counts['holds']:,} holds, {counts['income']:,} income, {counts['position']:,} position; "
        f"gifts {n_gift:,}, travel {n_travel:,} ({n_dup:,} more already reported by the giver as lobbying expenses, "
        f"kept without amount); companies and sources: {len(others):,} "
        f"({sum(1 for x in others if x < first_new):,} already in the graph); real-property notes: {n_rp:,}")
    con.close()
    return {"filers": people, "matched": matched, "first_new": first_new, "others": others, "by_name": by_name}


def shadow_graph(graph_db, tmp_dir=None, log=print):
    """A Graph primed with the entities of an already built graph.db (opened read-only), so load_f700 can be
    tried, and its edges read from g.edges, without a rebuild. Entity ids match graph_db; new nodes get ids
    after its last one. Candidates are indexed by their display names (the full build uses filer names)."""
    import os
    import sqlite3
    import tempfile

    from .build_graph import Graph
    from .load_calaccess import Officials
    tmp = tempfile.mkdtemp(prefix="f700shadow", dir=tmp_dir)
    g = Graph(os.path.join(tmp, "shadow.db"))
    src = sqlite3.connect(f"file:{graph_db}?mode=ro", uri=True)
    top = src.execute("SELECT max(id) FROM entities").fetchone()[0] or 0
    g.rows = [None] * top
    off = Officials()
    for eid, kind, name, norm, city, state, ext, detail in src.execute(
            "SELECT id, kind, name, norm, city, state, ext_id, detail FROM entities"):
        g.rows[eid - 1] = [eid, kind, name, norm, city, state, ext, detail]
        g.ids[(kind, norm)] = eid
        if kind in ("committee", "firm"):
            g.org_alias.setdefault(org_key(name), eid)
        elif kind == "candidate":
            f, l = Officials.split(name)
            if l:
                off.add(eid, f or "", l)
    for i, r in enumerate(g.rows):
        if r is None:
            g.rows[i] = [i + 1, "gap", "", f"gap:{i + 1}", None, None, None, None]
    # lawmakers on the roll calls, as load_bills leaves them in g.seats during a full build
    g.seats = {e: (0, g.rows[e - 1][7]) for (e,) in src.execute(
        "SELECT DISTINCT src FROM links WHERE type IN ('voted_yes', 'voted_no')")}
    # the other sources' gifts, so a gift the giver already reported is recognised as in a full build
    g.db.executemany("INSERT INTO edges(src,dst,type,amount,date,category,note,source,filing_id,n) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     src.execute("""SELECT src, dst, type, amount, date, category, NULL, source, filing_id, n FROM edges
                                    WHERE type = 'gift' AND source <> ?""", (S,)))
    src.close()
    g.officials = off
    g.tmpdir = tmp
    log(f"  shadow graph: {top:,} entities from {graph_db}")
    return g


def main(argv=None):
    """Dry run against a built graph: python -m influence.load_f700 graph.db f700.duckdb [edges.csv]"""
    import csv
    import sys
    a = argv or sys.argv[1:]
    g = shadow_graph(a[0])
    st = load_f700(g, a[1])
    edges = [e for e in g.edges if e[7] == S]
    if len(a) > 2:
        with open(a[2], "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["src", "src_kind", "src_name", "dst", "dst_kind", "dst_name", "type", "amount", "date",
                        "category", "note", "filing_id", "n", "src_new", "dst_new"])
            for s_, d, t, amt, dt_, cat, note, _, fid, n in edges:
                w.writerow([s_, g.kind_of(s_), g.name_of(s_), d, g.kind_of(d), g.name_of(d), t, amt, dt_, cat, note, fid, n,
                            s_ >= st["first_new"], d >= st["first_new"]])
    print(f"{len(edges):,} Form 700 edges")
    import shutil
    g.db.close()
    shutil.rmtree(g.tmpdir, ignore_errors=True)


if __name__ == "__main__":
    main()
