"""Join the split names of one person or organization, and link the relatives of one family.

Runs in build_graph after every loader, on the finished set of nodes. Two steps, and the difference matters:

  join_people, join_orgs   the same person or organization under several spellings becomes ONE node (Graph.merge)
  link_families            legally separate relatives (a company, its PAC, its subsidiary, its foundation) stay
                           separate nodes and get a 'family' link, hub -> relative, that says why

What counts as the same person: last name and first name as person_key makes them, plus one of
  - the same employer on filings from different cities (home and office addresses, or a move), unless the name is a
    common one (over 12 people of that name in the graph) and the employer has 40 or more people
  - the same city, misspelled ("SACRAMETNO") or written another way ("S SAN FRANCISCO")
Never when their middle initials differ, or one is Jr and the other Sr.

What counts as the same organization: the same strong_key(): org_key() without small words, with union names and
health care spelled one way, "Local Union No. 11" as "LOCAL 11", and tails such as "and its subsidiaries" dropped; or
the same key after repairing one rare misspelled word ("AFFILAITES", "SUTTCLIFFE") into a common one. An organization
joins a committee of the same strong key only when there is exactly one. Never two nodes that carry different EINs,
two committees, or two lobbying firms.
"""
import re
from collections import Counter, defaultdict

from .load_revoked import graph_eins, live
from .normalize import ORG_SUFFIXES, clean, org_key

S = "identity"
# employers that say nothing about who someone is
NOT_EMPLOYER = re.compile(r"\b(SELF|RETIRED|HOMEMAKER|NONE|UNEMPLOYED|NOT EMPLOYED|NO EMPLOYER|REQUESTED|STUDENT|NOT APPLICABLE|"
                          r"INFORMATION|DISABLED|VARIOUS|UNKNOWN|NO BUSINESS|SAME|OWNER|INVESTOR|ATTORNEY|CONSULTANT|PHYSICIAN|"
                          r"ENTREPRENEUR|PRIVATE|INDEPENDENT CONTRACTOR|REAL ESTATE|REFUSED|HOME|MOTHER|HOUSEWIFE|ARTIST|WRITER|"
                          r"EMPLOYED)$|^(SELF|RETIRED|NONE|NOT|N A|UNEMPLOYED|INFO|NO)\b")

PHRASES = [(re.compile(rf"\b(?:{a})\b"), b) for a, b in (
    ("SERVICE EMPLOYEES INTERNATIONAL UNION", "SEIU"), ("SERVICE EMPLOYEES INTL UNION", "SEIU"),
    ("INTERNATIONAL BROTHERHOOD OF ELECTRICAL WORKERS", "IBEW"),
    ("UNITED FOOD AND COMMERCIAL WORKERS( INTERNATIONAL)?( UNION)?", "UFCW"),
    ("AMERICAN FEDERATION OF STATE COUNTY AND MUNICIPAL EMPLOYEES", "AFSCME"),
    ("INTERNATIONAL UNION OF OPERATING ENGINEERS", "IUOE"),
    ("LABORERS INTERNATIONAL UNION OF NORTH AMERICA", "LIUNA"),
    ("INTERNATIONAL BROTHERHOOD OF TEAMSTERS", "TEAMSTERS"),
    ("UNITED HEALTH ?CARE WORKERS( WEST)?|UHW WEST", "UHW"), ("HEALTH CARE", "HEALTHCARE"),
    ("AFL CIO( CLC)?|AFLCIO|CTW CLC|CLC", ""), ("LOCAL (UNION )?(NO|NUMBER|NUM|UNION) (?=\\d)", "LOCAL "),
    ("LOCAL UNION(?= \\d)", "LOCAL"), ("CALIF|CALIFORNIA S", "CALIFORNIA"), ("ASSN|ASSOC|ASSOCIATIONS", "ASSOCIATION"),
    ("GOVT", "GOVERNMENT"), ("MGMT", "MANAGEMENT"), ("SVCS", "SERVICES"), ("CTR", "CENTER"), ("CNTY", "COUNTY"),
    ("SCH DIST", "SCHOOL DISTRICT"), ("UNIF", "UNIFIED"), ("U S A", "USA"), ("U S", "US"))]
TAIL = re.compile(r"\s+(AND |ITS |THEIR |ALL |OTHER |ANY |HIS |HER |VARIOUS |WHOLLY |OWNED )+"
                  r"(SUBSIDIAR\w*|AFFIL\w*|AFILIATE\w*|RELATED ENTIT\w*|CONTROLLED ENTIT\w*)\b.*$|"
                  r"\s+(AFFIL\w*|RELATED|CONTROLLED) (ENTIT\w*|COMPAN\w*).*$|\s+AFFILIATES$|"
                  r"\s+(AN|A) (AFFILIATE|SUBSIDIARY) OF .*$|\s+INCLUDING (AFFIL|SUBSID|AGGREG|ITS|THEIR|WHOLLY).*$|"
                  r"\s+(D ?B ?A|F ?K ?A|F ?N ?A|A ?K ?A|C O|FORMERLY( KNOWN AS)?)\s.*$")
SMALL = {"AND", "OF", "THE"}
SEPARATE = {"PAC", "COMMITTEE", "FOUNDATION", "FUND", "TRUST", "LOCAL", "CHAPTER", "AUXILIARY"}


SURNAMES = set()        # last names five or more people carry, filled by join_orgs: "MORROW & CO" is not "MORROW"


def strong_key(name):
    k = org_key(name)
    for pat, to in PHRASES:
        k = pat.sub(to, k)
    k = " ".join(k.split())
    short = TAIL.sub("", k)
    if len(short) >= 5 and short not in ("AMERICAN", "NATIONAL", "CALIFORNIA", "UNITED", "FIRST") and short not in SURNAMES:
        k = short
    toks, prev = [], None
    for t in k.split():       # "ACME ACME INC" is a slip, "COX AND COX" is a name
        if t not in SMALL and (not toks or toks[-1] != t or prev == "AND"):
            toks.append(t)
        prev = t
    if len(toks) == 1 and toks[0] in SURNAMES:
        return k
    while len(toks) > 1 and toks[-1] in ORG_SUFFIXES:
        toks.pop()
    return " ".join(toks)


def degrees(g):
    """Edges per live node, both ends."""
    d = Counter()
    for col in ("src", "dst"):
        for e, n in g.db.execute(f"SELECT {col}, count(*) FROM edges GROUP BY 1"):
            d[live(g, e)] += n
    for e in g.edges:
        d[live(g, e[0])] += 1
        d[live(g, e[1])] += 1
    return d


# ---- people ------------------------------------------------------------------------------------------------------

CITY_WORDS = {"ST": "SAINT", "MT": "MOUNT", "N": "NORTH", "S": "SOUTH", "SO": "SOUTH", "NO": "NORTH", "E": "EAST", "W": "WEST",
              "FT": "FORT", "HTS": "HEIGHTS", "BCH": "BEACH", "SPGS": "SPRINGS", "CYN": "CANYON", "VLY": "VALLEY"}
CITY_FULL = {"SF": "SAN FRANCISCO", "LA": "LOS ANGELES", "LOS ANGELAS": "LOS ANGELES", "SAC": "SACRAMENTO", "SD": "SAN DIEGO",
             "VENTURA": "SAN BUENAVENTURA", "PALOS VERDES": "PALOS VERDES ESTATES", "LA CANADA": "LA CANADA FLINTRIDGE"}


def edits1(w):
    """Every string one letter away: dropped, swapped, changed or added (letters and space)."""
    ab = "ABCDEFGHIJKLMNOPQRSTUVWXYZ "
    sp = [(w[:i], w[i:]) for i in range(len(w) + 1)]
    out = {a + b[1:] for a, b in sp if b}
    out |= {a + b[1] + b[0] + b[2:] for a, b in sp if len(b) > 1}
    out |= {a + c + b[1:] for a, b in sp if b for c in ab}
    out |= {a + c + b for a, b in sp for c in ab}
    out.discard(w)
    return out


def city_fixer(counts):
    """City as filed -> the city meant: abbreviations spelled out, and a rare spelling one letter from a common city."""
    common = {c for c, n in counts.items() if n >= 300 and len(c) >= 6}
    memo = {}

    def fix(c):
        if c not in memo:
            f = CITY_FULL.get(c, c)
            f = " ".join(CITY_WORDS.get(t, t) for t in f.split())
            f = CITY_FULL.get(f, f)
            if counts.get(c, 0) <= 30 and len(f) >= 6 and f not in common:
                near = edits1(f) & common
                if len(near) == 1:
                    f = near.pop()
            memo[c] = f
        return memo[c]
    return fix


def middles(g, e, last):
    """Middle initials and generation marks in the spellings of one person."""
    init, gen = set(), set()
    drop = set(last.split())
    for nm in g.names.get(e) or [g.rows[e - 1][2]]:
        t = clean(nm).split()
        gen |= {x for x in t if x in ("JR", "SR", "II", "III", "IV")}
        init |= {x[0] for x in t[1:] if x not in drop and x not in ("JR", "SR", "II", "III", "IV", "MR", "MRS", "MS", "DR", "MD", "PHD", "ESQ")}
    return init, gen


def join_people(g, deg, log):
    people = defaultdict(list)            # LAST|FIRST -> [(id, city)]
    cities = Counter()
    for r in g.rows:
        if r and r[1] == "person" and r[0] not in g.remap and r[3].count("|") == 2:
            last, first, city = r[3].split("|")
            if len(first) > 1 and len(last) > 1:
                people[(last, first)].append((r[0], city))
                cities[city] += 1
    fix = city_fixer(cities)
    employers, size = defaultdict(set), Counter()
    for a, b in set(g.edges_of("employs")):
        if g.kind_of(b) == "person" and not NOT_EMPLOYER.search(strong_key(g.name_of(a))):
            employers[b].add(a)
            size[a] += 1
    how = Counter()
    for (last, first), nodes in people.items():
        if len(nodes) < 2:
            continue
        parent = {e: e for e, _ in nodes}
        seen = {}

        def root(x):
            while parent[x] != x:
                x = parent[x]
            return x

        def join(a, b, why):
            a, b = root(a), root(b)
            if a == b:
                return
            for x in (a, b):
                if x not in seen:
                    seen[x] = middles(g, x, last)
            (i1, g1), (i2, g2) = seen[a], seen[b]
            if (i1 and i2 and not i1 & i2) or (g1 and g2 and not g1 & g2):
                how["kept apart: middle initial or Jr/Sr"] += 1
                return
            parent[b] = a
            seen[a] = (i1 | i2, g1 | g2)
            how[why] += 1
        by_city, by_emp = {}, defaultdict(list)
        for e, c in nodes:
            f = fix(c)
            if f:
                if f in by_city:
                    join(by_city[f], e, "same city, spelled differently")
                else:
                    by_city[f] = e
            for w in employers.get(e, ()):
                by_emp[w].append(e)
        for w, es in by_emp.items():
            if len(es) > 1 and (len(nodes) <= 12 or size[w] < 40):
                for e in es[1:]:
                    join(es[0], e, "same employer")
        groups = defaultdict(list)
        for e, _ in nodes:
            groups[root(e)].append(e)
        for es in groups.values():
            if len(es) > 1:
                keep = max(es, key=lambda e: (bool(g.rows[e - 1][6]), deg[e], -e))
                for e in es:
                    if e != keep:
                        g.merge(e, keep)
    log(f"  people joined: {sum(n for k, n in how.items() if not k.startswith('kept')):,} ({dict(how)})")


# ---- organizations -----------------------------------------------------------------------------------------------

# A tie of one of these types between two names says they are two parties (a PAC that gave to its namesake), and
# joining them would drop the money as a payment to itself.
APART = ("gave", "fed_gave", "paid", "hired", "grant", "behested", "ie_support", "ie_oppose", "insider_deal", "sponsors",
         "related", "loaned", "passed_on", "contracted", "paid_527", "city_paid", "subcontract", "raised_for",
         "owns", "facility_role", "utility_paid", "fund_fees")


def tied_apart(g, ids):
    """entity id -> the ids among ids it has a direct tie of an APART type with."""
    g.flush()
    db = g.db
    db.execute("CREATE TEMP TABLE IF NOT EXISTS cand (id INTEGER PRIMARY KEY, live INTEGER)")
    db.execute("DELETE FROM cand")
    db.executemany("INSERT OR IGNORE INTO cand VALUES (?,?)", [(k, e) for e in ids for k in [e] + g.folded.get(e, [])])
    out = defaultdict(set)
    for a, b in db.execute(f"""SELECT DISTINCT a.live, b.live FROM cand a CROSS JOIN edges e ON e.src = a.id
                               JOIN cand b ON b.id = e.dst
                               WHERE a.live <> b.live AND e.type IN ({",".join("?" * len(APART))})""", APART):
        out[a].add(b)
        out[b].add(a)
    return out


ROMAN = re.compile(r"[IVXLC]+")          # "WCH AFFORDABLE LXVIII" is not a misspelled "XXVIII"


def join_orgs(g, deg, nonprofits, log):
    last = Counter(r[3].split("|")[0] for r in g.rows if r and r[1] == "person")
    SURNAMES.clear()
    SURNAMES.update(k for k, c in last.items() if c >= 5 and " " not in k)
    ein = defaultdict(set)
    if nonprofits:
        for x, es in graph_eins(g, nonprofits)[0].items():
            for e in es:
                ein[e].add(x)
    keys = defaultdict(list)
    for r in g.rows:
        if r and r[1] in ("org", "committee", "firm") and r[0] not in g.remap:
            k = strong_key(r[2] if r[1] != "org" else (r[2] or r[3]))
            if len(k) >= 4:
                keys[k].append(r[0])
    # one rare misspelled word, repaired into a common one that makes a name already in the graph
    df = Counter(t for k in keys for t in set(k.split()))
    fixes = {}
    for k in list(keys):
        toks = k.split()
        if len(toks) < 2 or len(k) < 12:
            continue
        rare = [i for i, t in enumerate(toks) if len(t) >= 6 and t.isalpha() and df[t] <= 2 and not ROMAN.fullmatch(t)]
        if len(rare) != 1 or (len(toks) == 2 and toks[rare[0]] in last):   # "ADAM ROSSMAN" is not "ADAM GROSSMAN"
            continue
        i = rare[0]
        # "CAPITALG MANAGEMENT" is not "CAPITAL MANAGEMENT": a repaired first word needs a telling word beside it
        if i == 0 and not any(len(t) >= 4 and df[t] < 50 for t in toks[1:]):
            continue
        for w in edits1(toks[i]):
            if df.get(w, 0) >= 8:
                other = " ".join(toks[:i] + [w] + toks[i + 1:])
                if other in keys:
                    fixes[k] = other
                    break
    for k, other in fixes.items():
        if other not in fixes:
            keys[other] += keys.pop(k)
    n = Counter(typo=len(fixes))
    apart = tied_apart(g, [e for es in keys.values() if len(es) > 1 for e in es])
    for k, es in keys.items():
        if len(es) < 2:
            continue
        kinds = defaultdict(list)
        for e in es:
            kinds[g.kind_of(e)].append(e)
        orgs = sorted(kinds["org"], key=lambda e: -deg[e])
        head = None
        if len(kinds["committee"]) == 1:
            head = kinds["committee"][0]
        elif not kinds["committee"] and len(kinds["firm"]) == 1:
            head = kinds["firm"][0]
        elif kinds["committee"] or kinds["firm"]:
            n["several committees or firms of the name"] += 1
        if head is None:
            if len(orgs) < 2:
                continue
            head = orgs.pop(0)
        have, group = set(ein[head]), {head}
        for e in orgs:
            if apart[e] & group:
                n["paid each other"] += 1
                continue
            if have and ein[e] and not have & ein[e]:
                n["different EINs"] += 1
                continue
            have |= ein[e]
            g.merge(e, head)
            group.add(e)
            n["joined"] += 1
    log(f"  organizations joined: {n['joined']:,} ({dict(n)})")


# ---- families ----------------------------------------------------------------------------------------------------

# hub name (as strong_key writes it, or the name to give it), pattern on strong keys. Only names that can hardly be
# anyone else's: "APPLE VALLEY" and "TARGET SMART" are not Apple and Target.
FAMILIES = {
    "Chevron": r"^CHEVRON( |$)(?!STATION|GAS)", "Pacific Gas and Electric (PG&E)": r"^(PACIFIC GAS( ELECTRIC)?|PG E|PGANDE|PG AND E)( |$)",
    "Southern California Edison": r"^(SOUTHERN CALIFORNIA EDISON|EDISON INTERNATIONAL)( |$)", "Sempra": r"^(SEMPRA|SOUTHERN CALIFORNIA GAS|SAN DIEGO GAS ELECTRIC|SOCALGAS)( |$)",
    "Walmart": r"^(WALMART|WAL MART)( |$)", "Amazon": r"^AMAZON($| COM| SERVICES| WEB SERVICES| CORPORATE| LOGISTICS| DATA)",
    "Google": r"^(GOOGLE|ALPHABET INC|YOUTUBE)( |$)", "Meta (Facebook)": r"^(META PLATFORMS|FACEBOOK)( |$)", "Apple": r"^APPLE($| INC| COMPUTER)",
    "Microsoft": r"^(MICROSOFT|LINKEDIN|GITHUB)( |$)", "Uber": r"^UBER($| TECHNOLOGIES| INNOVATION| USA| INC)", "Lyft": r"^LYFT( |$)",
    "DoorDash": r"^DOORDASH( |$)", "Airbnb": r"^(AIRBNB)( |$)", "Coinbase": r"^COINBASE( |$)", "Ripple": r"^RIPPLE( LABS| WORKS|$)",
    "Andreessen Horowitz (a16z)": r"^(A16Z|AH CAPITAL MANAGEMENT|ANDREESSEN HOROWITZ)( |$)", "AT&T": r"^(AT T|ATANDT|PACIFIC BELL|DIRECTV)( |$)",
    "Comcast": r"^(COMCAST|NBCUNIVERSAL)( |$)", "Charter Communications": r"^(CHARTER COMMUNICATIONS|TIME WARNER CABLE)( |$)", "Verizon": r"^VERIZON( |$)",
    "Walt Disney": r"^(WALT DISNEY|DISNEY|DISNEYLAND)($| COMPANY| WORLDWIDE| RESORT| ENTERPRISES| PARKS| STUDIO| DESTINATIONS)", "Netflix": r"^NETFLIX( |$)",
    "Kaiser Permanente": r"^(KAISER (PERMANENTE|FOUNDATION HEALTH|FOUNDATION HOSPITAL|FOUNDATION HLT))\b|^(SOUTHERN CALIFORNIA )?PERMANENTE( MEDICAL|$)",
    "Sutter Health": r"^SUTTER (HEALTH|BAY|VALLEY|EAST BAY|WEST BAY|CENTRAL VALLEY|MEDICAL)", "Dignity Health and CommonSpirit": r"^(DIGNITY HEALTH|COMMONSPIRIT)( |$)",
    "DaVita": r"^DAVITA( |$)", "Fresenius": r"^FRESENIUS( |$)", "Blue Shield of California": r"^(BLUE SHIELD|CALIFORNIA PHYSICIANS? SERVICES?)( |$)",
    "Anthem Blue Cross (Elevance)": r"^(ANTHEM( BLUE CROSS| INC|$)|ELEVANCE HEALTH|WELLPOINT|BLUE CROSS CALIFORNIA)", "Centene and Health Net": r"^(CENTENE|HEALTH NET)( |$)",
    "UnitedHealth": r"^(UNITEDHEALTH|UNITEDHEALTHCARE|UNITED HEALTHCARE|UNITED HEALTHCARE|OPTUM)( |$)(?!WORKERS)", "Molina Healthcare": r"^MOLINA HEALTHCARE( |$)",
    "CVS Health and Aetna": r"^(CVS|AETNA)($| HEALTH| PHARMACY| CAREMARK| LIFE| INC)", "Pfizer": r"^PFIZER( |$)", "Johnson & Johnson": r"^(JOHNSON JOHNSON|JANSSEN (PHARMA\w*|SCIENTIFIC|BIOTECH|RESEARCH|ORTHO))( |$)",
    "AbbVie": r"^(ABBVIE|ALLERGAN)( |$)", "Eli Lilly": r"^(ELI LILLY|LILLY USA)( |$)", "Altria and Philip Morris": r"^(ALTRIA|PHILIP MORRIS|JUUL)( |$)",
    "R.J. Reynolds": r"^(R J REYNOLDS|RJ REYNOLDS|REYNOLDS AMERICAN|RAI SERVICES)( |$)", "Marathon Petroleum": r"^(MARATHON PETROLEUM|TESORO (CORP\w*|REFINING|COMPANIES|LOGISTICS|PETROLEUM)|ANDEAVOR)( |$)|^TESORO$",
    "Valero": r"^VALERO( |$)", "Phillips 66": r"^PHILLIPS 66( |$)", "California Resources Corporation": r"^(CALIFORNIA RESOURCES (CORPORATION|CORP|PRODUCTION|PETROLEUM)|AERA ENERGY)\b|^CALIFORNIA RESOURCES$",
    "ExxonMobil": r"^(EXXONMOBIL|EXXON MOBIL|EXXON)( |$)", "Shell": r"^SHELL (OIL|ENERGY|USA|MARTINEZ)", "Lockheed Martin": r"^LOCKHEED MARTIN( |$)", "Northrop Grumman": r"^NORTHROP GRUMMAN( |$)",
    "Boeing": r"^BOEING( |$)", "RTX (Raytheon)": r"^(RAYTHEON|RTX)( |$)", "SpaceX": r"^(SPACEX|SPACE EXPLORATION TECHNOLOGIES)( |$)", "Tesla": r"^(TESLA|SOLARCITY)($| MOTORS| INC| ENERGY)",
    "Waste Management": r"^WASTE MANAGEMENT( |$)", "Republic Services": r"^REPUBLIC SERVICES( |$)", "Recology": r"^RECOLOGY( |$)", "AECOM": r"^AECOM( |$)",
    "HNTB": r"^HNTB( |$)", "Union Pacific": r"^UNION PACIFIC( |$)", "BNSF": r"^BNSF( |$)", "Bank of America": r"^(BANK AMERICA|BOFA|MERRILL LYNCH)( |$)", "Wells Fargo": r"^WELLS FARGO( |$)",
    "JPMorgan Chase": r"^(JPMORGAN|JP MORGAN|J P MORGAN|CHASE BANK)( |$)", "Citigroup": r"^(CITIGROUP|CITIBANK)( |$)", "Goldman Sachs": r"^GOLDMAN SACHS( |$)", "Stifel": r"^STIFEL( NICOLAUS| FINANCIAL| INVESTMENT| BANK|$)",
    "Orrick, Herrington & Sutcliffe": r"^ORRICK( HERRINGTON|$)", "Farmers Insurance": r"^FARMERS (INSURANCE|GROUP|EMPLOYEE)", "State Farm": r"^STATE FARM( |$)", "Allstate": r"^ALLSTATE( INSURANCE| CORP| FINANCIAL| LIFE| NORTHBROOK|$)", "Mercury Insurance": r"^MERCURY (GENERAL|INSURANCE|CASUALTY)",
    "DraftKings": r"^(DRAFTKINGS|DK CROWN|CROWN GAMING)( |$)", "FanDuel": r"^(FANDUEL|BETFAIR INTERACTIVE)( |$)", "Pechanga Band": r"^PECHANGA( |$)", "San Manuel (Yuhaaviatam)": r"^(YUHAAVIATAM|SAN MANUEL (BAND|NATION|ENTERTAINMENT))\b",
    "Graton Rancheria": r"^(FEDERATED INDIANS GRATON|GRATON (RANCHERIA|RESORT))\b", "Morongo Band": r"^MORONGO( BAND| CASINO| TRIB|$)", "Agua Caliente Band": r"^AGUA CALIENTE BAND\b", "Barona Band": r"^BARONA( |$)", "Sycuan Band": r"^SYCUAN( |$)",
    "Rincon Band": r"^RINCON BAND\b", "Viejas Band": r"^VIEJAS( |$)", "Santa Ynez Band of Chumash": r"^(SANTA YNEZ BAND|CHUMASH CASINO)\b",
    "SEIU-UHW": r"^SEIU (UHW|UNITED HEALTHCARE WORKERS)\b|^(UHW|UNITED HEALTHCARE WORKERS)( |$)", "SEIU Local 1000": r"^SEIU LOCAL 1000\b", "SEIU Local 2015": r"^SEIU LOCAL 2015\b", "SEIU Local 721": r"^SEIU LOCAL 721\b", "SEIU Local 1021": r"^SEIU LOCAL 1021\b", "SEIU California State Council": r"^SEIU CALIFORNIA( |$)|^CALIFORNIA (STATE COUNCIL SERVICE EMPLOYEES|SEIU)",
    "California Teachers Association": r"^(CALIFORNIA TEACHERS ASSOCIATION|CTA ISSUES|CTA ASSOCIATION|CTA PAC|CTA ABC)( |$)|^CTA$", "California Federation of Teachers": r"^CALIFORNIA FEDERATION TEACHERS( |$)",
    "California Nurses Association": r"^(CALIFORNIA NURSES ASSOCIATION|NATIONAL NURSES UNITED)( |$)", "California Correctional Peace Officers": r"^(CALIFORNIA CORRECTIONAL PEACE OFFICERS|CCPOA)( |$)",
    "California Professional Firefighters": r"^CALIFORNIA PROFESSIONAL FIREFIGHTERS( |$)", "State Building Trades": r"^STATE BUILDING CONSTRUCTION TRADES( |$)", "California Association of Realtors": r"^CALIFORNIA (ASSOCIATION REALTORS|REAL ESTATE PAC)( |$)",
    "California Medical Association": r"^(CALIFORNIA MEDICAL ASSOCIATION|CALPAC CALIFORNIA MEDICAL)( |$)", "California Hospital Association": r"^CALIFORNIA (HOSPITAL ASSOCIATION|ASSOCIATION HOSPITALS|HOSPITALS COMMITTEE)", "California Dental Association": r"^CALIFORNIA DENTAL (ASSOCIATION|PAC)( |$)",
    "California Apartment Association": r"^CALIFORNIA APARTMENT ASSOCIATION( |$)", "Consumer Attorneys of California": r"^CONSUMER ATTORNEYS CALIFORNIA( |$)", "Western States Petroleum Association": r"^WESTERN STATES PETROLEUM( |$)",
    "GEO Group": r"^GEO (GROUP|CARE|REENTRY)\b", "CoreCivic": r"^CORECIVIC( |$)", "Anthropic": r"^ANTHROPIC( |$)", "OpenAI": r"^OPENAI( |$)", "NVIDIA": r"^NVIDIA( |$)", "Salesforce": r"^SALESFORCE( |$)", "Oracle": r"^ORACLE( AMERICA| CORPORATION| USA|$)", "Intuit": r"^INTUIT( |$)(?!DOME)",
}
FAMILY_PATS = {k: re.compile(v) for k, v in FAMILIES.items()}
# words that turn a name into its PAC, foundation or branch
EXTRA = {"PAC", "COMMITTEE", "FUND", "FOUNDATION", "ISSUES", "SMALL", "CONTRIBUTOR", "POLITICAL", "ACTION", "EDUCATION", "FEDERAL", "STATE",
         "CALIFORNIA", "EMPLOYEES", "EMPLOYEE", "GROUP", "SERVICES", "HOLDINGS", "SUPER", "INDEPENDENT", "EXPENDITURE", "BALLOT", "MEASURE",
         "CANDIDATE", "LEGISLATIVE", "GOVERNMENT", "FEDPAC", "SPONSORED", "CHARITABLE", "MANAGEMENT", "PROPERTIES", "ISSUE", "ADVOCACY",
         "SCC", "IE", "USA", "NORTH", "AMERICA", "INTERNATIONAL", "GLOBAL", "ENTERPRISES", "VOLUNTARY", "FOR", "GOOD", "RESPONSIBLE",
         "LOCAL", "CORPORATION", "INC", "LLC", "COMPANY", "CO", "US", "MEMBERS", "VOTER", "DEFENSE", "RESEARCH", "INSTITUTE"}
GENERIC_NAME = re.compile(r"^(CALIFORNIA|LOS ANGELES|SAN \w+|SANTA \w+|NORTHERN CALIFORNIA|SOUTHERN CALIFORNIA|UNITED STATES|AMERICAN|NATIONAL|"
                          r"STATE CALIFORNIA|SMALL BUSINESS|PUBLIC POLICY|CITIZENS|COMMUNITY|(\w+ ){1,2}COUNTY|COUNTY \w+( \w+)?|CITY \w+( \w+)?|EDUCATION|GOOD GOVERNMENT)$")
SPONSOR = re.compile(r"SPONSORED BY (.+)$")


def link_families(g, deg, log):
    keys, by = {}, defaultdict(list)
    for r in g.rows:
        if r and r[1] in ("org", "committee", "firm") and r[0] not in g.remap:
            k = strong_key(r[2])
            keys[r[0]] = k
            by[k].append(r[0])
    linked = set()
    for t in ("family", "sponsors", "related", "controls"):
        linked |= {frozenset(x) for x in g.edges_of(t)}
    n = Counter()

    def link(a, b, why, cat):
        if a and b and a != b and frozenset((a, b)) not in linked:
            linked.add(frozenset((a, b)))
            g.edge(a, b, "family", None, None, cat, why, S)
            n[cat] += 1
            return True
    # 1. the families named above
    first = defaultdict(list)
    for name, pat in FAMILY_PATS.items():
        first[name] = []
    for e, k in keys.items():
        if "SELF EMPLOYED" in k:
            continue
        for name, pat in FAMILY_PATS.items():
            if pat.search(k):
                first[name].append(e)
                break
    in_family = set()
    for name, es in first.items():
        if len(es) < 2:
            continue
        hub = max(es, key=lambda e: (g.kind_of(e) == "org" and "PAC" not in keys[e].split() and "COMMITTEE" not in keys[e], deg[e]))
        for e in es:
            in_family.add(e)
            if e != hub:
                link(hub, e, f"{name} family, matched by name", "name family")
    # 2. X -> X PAC, X Foundation, X Employees Federal PAC: the longest known name that starts this one
    for e, k in keys.items():
        toks = k.split()
        for i in range(len(toks) - 1, 1, -1):
            if "EMPLOYEES" in toks[i:] and "PAC" not in toks and "FUND" not in toks:   # an employees' association is not the employer
                break
            if not all(t in EXTRA or t.isdigit() for t in toks[i:]):
                break
            stem = " ".join(toks[:i])
            es = by.get(stem)
            if es and len(stem) >= 9 and not GENERIC_NAME.match(stem) and (e not in in_family or es[0] not in in_family):
                hub = max(es, key=lambda x: deg[x])
                if deg[hub] >= 3:
                    link(hub, e, "same name; its PAC, fund, foundation or branch by the look of it", "same name")
                break
    # 3. committees that name their sponsors ("..., SPONSORED BY SEIU AND THE CALIFORNIA TEACHERS ASSOCIATION")
    for e in keys:
        m = SPONSOR.search(clean(g.name_of(e)))
        if not m or g.kind_of(e) != "committee":
            continue
        text = re.sub(r"\b(WITH )?(COMMITTEE )?(MAJOR|TOP) FUNDING.*$", "", m[1])
        for part in [text] + re.split(r" AND | A COALITION OF ", text):
            k = strong_key(part)
            es = by.get(k) if len(part) > 6 and " " in k and not GENERIC_NAME.match(k) else None
            if es:
                link(max(es, key=lambda x: deg[x]), e, "named as sponsor in the committee's own name", "sponsor in the name")
                if part == text:
                    break
    # 4. a person and the trust, foundation or "and affiliated entities" in that person's name, in the same city
    own = re.compile(r"\b(TRUST|FAMILY|REVOCABLE|LIVING|REV|FOUNDATION|FUND|ENTERPRISES|DATED|TTEE|TRUSTEE|PERSONAL FUNDS|CHARITABLE|LLC|INC)\b")
    for r in g.rows:
        if not r or r[1] != "org" or r[0] in g.remap or not r[4]:
            continue
        up = clean(r[2])
        if not own.search(up) and not TAIL.search(up):
            continue
        toks = [t for t in own.sub(" ", TAIL.sub("", up)).split() if t not in ("THE", "AND", "OF", "U", "A", "D") and not t.isdigit()]
        toks = [t for i, t in enumerate(toks) if len(t) > 1 or i == 0]
        if len(toks) != 2:
            continue
        for last, first_ in ((toks[1], toks[0]), (toks[0], toks[1])):
            p = g.ids.get(("person", f"{last}|{first_}|{clean(r[4])}"))
            p = p and live(g, p)
            if p and g.kind_of(p) == "person":
                link(p, r[0], "a trust or entity in this person's name, same city", "person's entity")
                break
    log(f"  family links: {dict(n)}")


def join_all(g, nonprofits=None, log=print):
    deg = degrees(g)
    join_orgs(g, deg, nonprofits, log)      # first, so people who gave two spellings of one employer match
    join_people(g, deg, log)
    link_families(g, degrees(g), log)
