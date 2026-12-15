"""State budget earmarks: the "legislative priorities" sections of the Budget Acts, item by item.

    python3 -I influence/stage_earmarks.py LEGINFO_DIR earmarks.duckdb [--dump items.tsv]

LEGINFO_DIR holds the Legislature's pubinfo archives (pubinfo_2019.zip, pubinfo_2021.zip, ...; every
pubinfo_*.zip there is read, so a new session's archive is picked up when it appears). They are downloaded
data: run this with `python3 -I` (it needs only the standard library and duckdb).

Since 2021 each Budget Act carries sections (19.56, 19.57, 19.561 to 19.569, ...) whose subdivision (a)(1)
says "The amounts appropriated pursuant to this section reflect legislative priorities". They direct money
"to be allocated by" a state department to named recipients: "(12) $500,000 to the City of Fresno for the
Fresno Pickleball Complex." Later budget bills amend and restate these sections ("Section 19.563 of the
Budget Act of 2023 is amended to read:"), so the same earmark appears in several bills.

How the text is read:
  * Every chaptered bill whose text mentions a Budget Act is scanned for sections of a Budget Act it adds,
    amends or repeals (the main Budget Act's own sections count as added). Versions of one section are ordered
    by chaptered date, then chapter number; the latest version wins, so the final text decides an earmark that
    was changed or removed, and a section repealed or rewritten without legislative priorities has no rows.
  * Enumerators are nested the way California statutes are: subdivision (a), paragraph (1), subparagraph (A),
    clause (i), subclause (I); (i)/(v)/(x) and (I)/(V)/(X) are told apart from letters by what follows them.
  * The allocating department comes from the nearest "To be allocated by <department> as follows" (as an
    enumerated line, an unnumbered line, or inline: "To be allocated by X, $Y to Z"), or from an item that
    gives money to a state entity "as follows" / "for the following purposes" with sub-items under it.
  * An item with an amount is one earmark. Sub-items that only split its amount ("Of this amount: (i) ...")
    stay part of it; an item that passes money through a state entity or names no recipient is split into its
    sub-items instead. Items under subdivision (a) are the section's general provisions, never earmarks.
  * Recipient: "$X to <recipient> for <purpose>"; "$X for <recipient> for ..." only when the name is a city,
    county or clearly an organization (ends in District, Authority, Foundation, Inc., Association, ...);
    "for allocation to", "a grant to", "shall be provided to", "These funds shall be for the ..." likewise.
    recipient_kind: organization (a named recipient), state (the money stays with a state entity), several
    (two recipients share one amount), place (no recipient, but the text names exactly one city or county
    where the project is: `place`), none (only a project or program).

Tables written:
  earmarks  the final text of every earmark: budget_year, section, item ('b(12)', 'b(1)(AJ)'), department,
            recipient, recipient_kind, place, beneficiary (an organization named after "for" when a city or
            county is the recipient), purpose, amount, topic, heading, bill_id and chaptered (the bill and date
            of the version that set the earmark as it stands: same amount and recipient ever since),
            text_bill (the latest bill restating it), versions (how many chaptered versions carry it), raw
  dropped   earmarks in an earlier version that the next version removed or revised, with the bill that did it
  sections  one row per Budget Act section that was ever a legislative-priorities section, with its versions
  bills     the chaptered bills read and the sections each one set
"""
import csv
import difflib
import glob
import io
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, defaultdict

import duckdb

csv.field_size_limit(10 ** 9)
VERSION_COLS = ["bill_version_id", "bill_id", "version_num", "action_date", "action", "request_num", "subject",
                "vote_required", "appropriation", "fiscal_committee", "local_program", "substantive_changes",
                "urgency", "taxlevy", "bill_xml", "active_flg", "trans_uid", "trans_update"]
LP = "legislative priorities"
COUNTIES = {"Alameda", "Alpine", "Amador", "Butte", "Calaveras", "Colusa", "Contra Costa", "Del Norte", "El Dorado",
            "Fresno", "Glenn", "Humboldt", "Imperial", "Inyo", "Kern", "Kings", "Lake", "Lassen", "Los Angeles",
            "Madera", "Marin", "Mariposa", "Mendocino", "Merced", "Modoc", "Mono", "Monterey", "Napa", "Nevada",
            "Orange", "Placer", "Plumas", "Riverside", "Sacramento", "San Benito", "San Bernardino", "San Diego",
            "San Francisco", "San Joaquin", "San Luis Obispo", "San Mateo", "Santa Barbara", "Santa Clara",
            "Santa Cruz", "Shasta", "Sierra", "Siskiyou", "Solano", "Sonoma", "Stanislaus", "Sutter", "Tehama",
            "Trinity", "Tulare", "Tuolumne", "Ventura", "Yolo", "Yuba"}
_COUNTY = "|".join(sorted((re.escape(c) for c in COUNTIES), key=len, reverse=True))
# words that end a city's name when a department or program follows it ("City of San Diego Parks & Recreation")
CITY_STOP = {"Department", "Dept", "Office", "Police", "Fire", "Public", "Parks", "Recreation", "Housing", "Library",
             "Community", "Economic", "Redevelopment", "Successor", "Unified", "School", "Water", "Transit", "Airport",
             "Port", "Harbor", "Senior", "Youth", "Arts", "Museum", "Center", "Program", "Project", "Downtown",
             "Neighborhood", "Animal", "Sports", "Homeless", "Workforce", "Development", "Facilities", "Capital",
             "Mayor", "Mayor's", "Council", "Planning", "Engineering", "Utilities", "Sanitation", "Streets", "Street",
             "Navigation", "Bureau", "Nature", "Civic", "Municipal", "Police", "Treasurer", "Treasurer's"}
STATE_ENTITY = re.compile(
    r"^(?:the )?(?:Governor's )?(?:(?:State|California) )*(?:Department|Dept\.?|Office|Agency|Board|Commission|Secretary|"
    r"Library|Conservation Corps|Highway Patrol|Judicial Council|Military Department|Infrastructure and Economic|"
    r"Natural Resources?|Environmental Protection|Health and Human Services|Government Operations|Transportation Agency|"
    r"Business, Consumer|Labor and Workforce|Workforce Development Board|Workforce Investment Board|Arts Council|"
    r"Student Aid|Energy Commission|Energy Resources|Air Resources|Water Resources|Coastal Commission|Wildlife Conservation|"
    r"Strategic Growth Council|Ocean Protection Council|Delta Stewardship Council|Council on Developmental Disabilities|"
    r"Cultural and Histor(?:ic|ical) Endowment|Science Center|Exposition Park|African American Museum|State Fair|Cal Expo|"
    r"Children and Families Commission|Coastal Trust Fund|Transportation Commission|Public Utilities Commission|"
    r"Emergency Medical Services Authority|High-Speed Rail Authority|Housing Finance Agency|School Finance Authority|"
    r"Civil Rights Department)\b"
    r"|^(?:the )?(?:State|California) (?:[A-Z][\w,]* ){1,4}(?:Department|Board|Commission|Agency)$"
    r"|^(?:the )?(?:California State University|University of California|Regents of the University of California|"
    r"California Community Colleges|Chancellor of the California Community Colleges|Board of Governors of the California"
    r"(?: Community Colleges)?|Chancellor's Office of the California Community Colleges|Judicial Council|Cal Expo(?: and the State Fair)?)$"
    r"|^(?:the )?(?:California )?(?:State Coastal|Coastal|Tahoe|Santa Monica Mountains|Sierra Nevada|San Diego River|"
    r"Baldwin Hills|San Joaquin River|Coachella Valley Mountains|Sacramento-San Joaquin Delta|Delta|San Gabriel and Lower "
    r"Los Angeles Rivers and Mountains) Conservancy$", re.I)
AMOUNT = re.compile(r"^(?:Up to |A total of |The sum of |An amount of )?(?:\$\s?(\d[\d,]*(?:\.\d+)?)|(\d{1,3}(?:,\d{3})+))\b")
DESIG = re.compile(r"^To be (?:allocated|administered|distributed) (?:by|to|through) (?:the )?(.+?)"
                   r"(?:,? (?:as follows|for the following(?: purposes| projects| entities)?))?\s*[:.]?$")
DESIG_INLINE = re.compile(r"^To be (?:allocated|administered|distributed) (?:by|to|through) (?:the )?(.+?)(?:,? as follows)?,?\s*"
                          r"(?=(?:Up to |A total of )?\$|\d{1,3},\d{3})")
ENUM = re.compile(r"^\(([0-9]{1,3}(?:\.[0-9]{1,2})?|[a-z]{1,4}|[A-Z]{1,4})\)\s*")
ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8, "ix": 9, "x": 10, "xi": 11,
         "xii": 12, "xiii": 13, "xiv": 14, "xv": 15, "xvi": 16, "xvii": 17, "xviii": 18, "xix": 19, "xx": 20,
         "xxi": 21, "xxii": 22, "xxiii": 23, "xxiv": 24, "xxv": 25}


def local(tag):
    return tag.rsplit("}", 1)[-1]


def ptext(e):
    """Text of one element, the en spaces after enumerators as spaces, whitespace collapsed."""
    out = []

    def walk(x):
        if local(x.tag) == "span" and "EnSpace" in (x.get("class") or ""):
            out.append(" ")
            return
        if local(x.tag) == "br":
            out.append(" ")
        out.append(x.text or "")
        for c in x:
            walk(c)
            out.append(c.tail or "")
    walk(e)
    return re.sub(r"\s+", " ", "".join(out).replace(" ", " ").replace(" ", " ")).strip()


def paragraphs(section):
    """Paragraph texts of a bill section's content, in order; a table row counts as one paragraph."""
    out = []

    def walk(x):
        t = local(x.tag)
        if t == "p":
            out.append(ptext(x))
        elif t == "tr":
            out.append(" ".join(ptext(c) for c in x))
        elif t != "Num":
            for c in x:
                walk(c)
    for c in section:
        if local(c.tag) == "Content":
            walk(c)
    return [p for p in out if p]


# ---------------------------------------------------------------- reading the archives

def chaptered_bills(zpath):
    """(bill_id, chaptered date, subject, xml bytes) for every chaptered bill that mentions a Budget Act."""
    z = zipfile.ZipFile(zpath)
    with z.open("BILL_VERSION_TBL.dat") as f:
        rows = [dict(zip(VERSION_COLS, r)) for r in csv.reader(
            io.TextIOWrapper(f, encoding="utf-8", errors="replace", newline=""), delimiter="\t", quotechar="`")]
    names = set(z.namelist())
    n = 0
    for r in rows:
        if r["action"] != "Chaptered" or r["bill_xml"] not in names:
            continue
        n += 1
        b = z.read(r["bill_xml"])
        if b"Budget Act of" in b:
            yield r["bill_id"], r["action_date"][:10], r["subject"], b
    z.close()


SEC_REF = re.compile(r"Sections? ((?:\d+\.\d+)(?:(?:,| and|, and) \d+\.\d+)*) (?:of the Budget Act of (\d{4})|"
                     r"(?:is|are) added to the Budget Act of (\d{4}))")


def bill_sections(bill_id, date, subject, xml):
    """Budget Act sections a bill sets: [(year, section, 'text' | 'repealed', paragraphs)], and its chapter."""
    root = ET.fromstring(xml)
    chap = None
    for e in root.iter():
        if local(e.tag) == "ChapterNum" and (e.text or "").strip().isdigit():
            chap = int(e.text)
            break
    out = []
    body = [e for e in root.iter() if local(e.tag) == "Bill"]
    tops = [c for c in (body[0] if body else root) if local(c.tag) == "BillSection"]
    own_year = re.fullmatch(r"\s*Budget Act of (\d{4})\.?\s*", subject or "")
    main_act = own_year and any(re.match(r"SEC\. 2\.00\.", ptext(n)) for s in tops for n in s if local(n.tag) == "Num")
    for s in tops:
        action = next((c for c in s if local(c.tag) == "ActionLine"), None)
        if action is None:
            if main_act:
                num = next((ptext(c) for c in s if local(c.tag) == "Num"), "")
                m = re.match(r"SEC\. (\d+\.\d+)\.", num)
                if m:
                    paras = paragraphs(s)
                    if any(LP in p for p in paras[:3]):
                        out.append((int(own_year.group(1)), m.group(1), "text", paras))
            continue
        line = ptext(action)
        m = SEC_REF.search(line)
        if not m or line.startswith("Item"):
            continue
        year = int(m.group(2) or m.group(3))
        nums = re.findall(r"\d+\.\d+", m.group(1))
        frag = [b for c in s if local(c.tag) == "Fragment" for b in c if local(b.tag) == "BillSection"]
        if frag:
            for b in frag:
                num = next((ptext(c) for c in b if local(c.tag) == "Num"), "")
                mm = re.search(r"(\d+\.\d+)", num)
                out.append((year, mm.group(1) if mm else nums[0], "text", paragraphs(b)))
        elif "repeal" in line.lower() or "REPEAL" in (action.get("action") or ""):
            out += [(year, n, "repealed", None) for n in nums]
    return chap, out


# ---------------------------------------------------------------- enumerators and the item tree

def letter_index(tok):
    t = tok.lower()
    if len(t) == 1:
        return ord(t) - 96
    if len(t) == 2:
        return 26 * (ord(t[0]) - 96) + ord(t[1]) - 96
    return 999


def readings(tok):
    """(type, index) readings of an enumerator: 'a' subdivision letter, '1' paragraph number, 'A' subparagraph
    letter, 'i' clause, 'I' subclause. (i), (v), (x) and (I), (V), (X) have two readings."""
    if tok[0].isdigit():
        return [("1", float(tok))]
    if tok.islower():
        return [("a", letter_index(tok))] + ([("i", ROMAN[tok])] if tok in ROMAN else [])
    return [("A", letter_index(tok))] + ([("I", ROMAN[tok.lower()])] if tok.lower() in ROMAN else [])


class Node:
    def __init__(self, labels, text, parent):
        self.labels, self.text, self.parent = labels, text, parent    # labels: [(type, token)] from the top
        self.children = []      # Nodes, and ('desig', name) / ('heading', text) markers between them
        self.extra = []         # unnumbered paragraphs that continue this item's text

    @property
    def path(self):
        lab = [l for _, l in self.labels]
        return (lab[0] + "".join(f"({x})" for x in lab[1:])) if self.labels and self.labels[0][0] == "a" \
            else "".join(f"({x})" for x in lab)

    def full_text(self):
        return " ".join([self.text] + self.extra).strip()

    def nodes(self):
        for c in self.children:
            if isinstance(c, Node):
                yield c
                yield from c.nodes()


def heading_like(t):
    return (len(t) <= 90 and "$" not in t and not t.endswith((".", ";", ":")) and t[:1].isupper()
            and not re.match(r"^(?:To be|The |This |Funds|Of |These |Each |Notwithstanding|If |Unless )", t))


def build_tree(paras):
    """Nest a section's paragraphs by their leading enumerators. Open levels form a stack: a token continues the
    nearest open level of its type (numbers may skip a few that were deleted, or insert (2.1) after (2)), or
    starts a new level under the current item. Drafting slips such as "(68) (a) ... (b) ..." then nest as
    sub-items of (68) instead of restarting the section's subdivisions."""
    root = Node([], "", None)
    tokens, parsed = [], []
    for i, p in enumerate(paras):
        toks, rest = [], p
        while True:
            m = ENUM.match(rest)
            if not m:
                break
            toks.append(m.group(1))
            rest = rest[m.end():]
        parsed.append((toks, rest.strip()))
        tokens += [t for t in toks]
    stack = []                  # open levels: [type, index, token, node]
    last = None
    pos = 0
    for i, (toks, rest) in enumerate(parsed):
        if not toks:
            if not rest:
                continue
            scope = root if last is None else (last if last.full_text().endswith(":") else last.parent)
            d = DESIG.match(rest)
            if d and len(rest) < 200:
                scope.children.append(("desig", d.group(1)))
            elif heading_like(rest):
                scope.children.append(("heading", rest))
            elif last is not None:
                last.extra.append(rest)
            continue
        for j, tok in enumerate(toks):
            options = []        # (depth to pop to, type, index): continue an open level, or -1 to start a new one
            for typ, k in readings(tok):
                held = [d for d in range(len(stack) - 1, -1, -1) if stack[d][0] == typ]
                if held and stack[held[0]][1] < k <= stack[held[0]][1] + 3:
                    options.append((held[0], typ, k))
                elif k == 1:
                    options.append((-1, typ, k))
            if len(options) > 1:        # a letter or a roman numeral: decide by what comes next
                letter = [o for o in options if o[1] in ("a", "A")][0]
                roman = [o for o in options if o[1] in ("i", "I")][0]
                nxt_roman = [r for r, v in ROMAN.items() if v == roman[2] + 1][0]
                nxt_roman = nxt_roman if tok.islower() else nxt_roman.upper()
                nxt_letter = chr(ord(tok[-1]) + 1) if len(tok) == 1 else None
                choice = None
                for t2 in tokens[pos + 1:]:
                    if t2 == nxt_roman:
                        choice = roman
                        break
                    if nxt_letter and t2 == nxt_letter:
                        choice = letter
                        break
                if choice is None:
                    prev = parsed[i - 1][1] if i else ""
                    choice = roman if prev.endswith(":") and not rest.startswith("To be") else letter
            elif options:
                choice = options[0]
            else:                       # a longer gap, or a number out of order: nearest open level of its type
                typ, k = readings(tok)[0]
                held = [d for d in range(len(stack) - 1, -1, -1) if stack[d][0] == typ and stack[d][1] < k]
                choice = (held[0], typ, k) if held else (-1, typ, k)
            pos += 1
            depth, typ, k = choice
            if depth >= 0:
                del stack[depth:]
            parent = stack[-1][3] if stack else root
            node = Node([(e[0], e[2]) for e in stack] + [(typ, tok)], rest if j == len(toks) - 1 else "", parent)
            parent.children.append(node)
            stack.append([typ, k, tok, node])
            last = node
    return root


# ---------------------------------------------------------------- reading one item

NAME_JOIN = {"of", "and", "the", "de", "del", "la", "los", "las", "y", "&", "on", "e", "du", "da", "at"}
# a name goes on across "for" when it ends in one of these and capitalized words follow:
# "Habitat for Humanity", "Coalition for Humane Immigrant Rights", "Center for Health Care Rights"
FOR_HEADS = {"Habitat", "Coalition", "Partnership", "Alliance", "Center", "Institute", "Angels", "Council", "Committee",
             "Fund", "Trust", "Society", "Campaign", "Network", "League", "Advocates", "Collaborative", "Organization",
             "Union", "Directions", "Federation", "Collective", "Voices", "Families", "Parents", "Women", "Friends",
             "Neighbors", "Communities", "Economics", "Corporation"}
ABBREV = re.compile(r"(?:[A-Z]|Inc|Co|Corp|Dr|St|Mt|Jr|Sr|Ft|Ltd|No|Assn|Bros|U\.S|L\.A|S\.F)\.")
# a name ending in one of these is a project, never a recipient
PROJECT_END = re.compile(
    r"\b(?:Projects?|Programs?|Improvements?|Renovations?|Expansion|Construction|Acquisition|Upgrades?|Repairs?|"
    r"Rehabilitation|Restoration|Replacement|Modernization|Retrofit|Plan|Study|Design|Initiative|Pilot|Phase [IVX0-9]+|"
    r"Installation|Development|Planning|Feasibility|Maintenance|Operations|Equipment|Vehicles?|Generators?|Outreach|"
    r"Research|Removal|Abatement|Programming|Exploration)$")
# a name after "to" that ends in one of these is a project ("$200,000 to Brawley Tower Removal for ...")
TO_PROJECT_END = re.compile(
    r"\b(?:Improvements?|Renovations?|Expansion|Construction|Acquisition|Upgrades?|Repairs?|Rehabilitation|Replacement|"
    r"Modernization|Retrofit|Removal|Installation|Maintenance|Equipment|Vehicles?|Outreach|Abatement|Feasibility|Study|"
    r"Design|Plan|Planning|Pilot)$")
PROJECT_WORDS = (r"Capital|Infrastructure|Facility|Facilities|Building|Campus|Site|Improvements?|Renovations?|Expansion|"
                 r"Construction|Acquisition|Upgrades?|Repairs?|Rehabilitation|Restoration|Replacement|Modernization|"
                 r"Retrofit|Equipment|Vehicles?|Projects?|Programs?")
# a name ending in one of these is a place or a facility ("for the Mt. Diablo State Park"), unless it is plainly an
# organization's name
PLACE_END = re.compile(
    r"\b(?:Parks?|Trails?|Pools?|Fields?|Plaza|Bridges?|Road|Roads|Street|Streets|Avenue|Boulevard|Highway|Freeway|Lake|"
    r"River|Creek|Beach|Pier|Campus|Building|Buildings|Facility|Facilities|Mural|Wall|Gardens?|Station|Stations|"
    r"Entrance|Complex|Stadium|Arena|Site|Sites|Area|Corridor|Lagoon|Marsh|Ranch|Estates|Playground|Courts?|Greenway|"
    r"Path|Pathway|Walkway|Sidewalks?|Crosswalks?|Lighting|Streetscape|Interchange|Overcrossing|Undercrossing|Wells?|"
    r"Tank|Pipeline|Hub|Amphitheater|Pavilion|Clubhouse|Gym|Gymnasium|Auditorium|Square|Basin|Watershed|Wetlands?|"
    r"Preserve|Reserve|Open Space|Island|Bay|Harbor|Marina|Port|Airport|Dam|Levee|Canal|Reservoir|Channel|Slough|Valley|"
    r"Mountains?|Forest|Grove|Ridge|Point|Cove|Canyon|Mesa|Hills?|Events?|Festival|Celebration|Shelter|Village|"
    r"Apartments|Locations?|Hall|Kitchen|Lab|Laboratory|Suite|Zone|"
    r"(?:Senior|Community|Youth|Teen|Aquatic|Wellness|Family|Justice|Navigation|Learning|Career|Child Development|"
    r"Child Care|Childcare|Visitor|Nature|Training|Activity|Neighborhood|Recreation|Multi-Service|Veterans|Health) Centers?)$")
ORG_WORD = (r"(?:District|Authority|Foundation|Inc|Incorporated|LLC|Corporation|Corp|Association|Society|Club|Clubs|"
            r"Coalition|Alliance|League|Network|Tribe|Rancheria|Indians|Trust|Institute|Institution|Partnership|"
            r"Collaborative|Cooperative|Organization|Ministries|Council|Agency|Commission|YMCA|YWCA|University|College|"
            r"Clinic|Hospital|Conservancy|Incubator|Fund|Bank|Federation|Scouts|Services|Service|Symphony|Orchestra|"
            r"Museum|Opera|Ballet|Center for [A-Z][\w' ]+)")
ORG_NAME = re.compile(rf"\b{ORG_WORD}\.?(?:$| of (?:the )?[A-Z])")
PARK_CITIES = {"Menlo Park", "Baldwin Park", "Buena Park", "Monterey Park", "Huntington Park", "Rohnert Park"}
CITY_CITIES = {"Culver City", "Cathedral City", "Daly City", "Foster City", "Union City", "Suisun City", "National City",
               "Redwood City", "Yuba City", "King City", "Sand City"}
COUNTY_UNIT = r"(?:Department|Dept\.?|Board of Supervisors|Sheriff|Probation|Public Health|Behavioral Health|Health|" \
              r"Library|Parks|Regional Parks|Fire Department|District Attorney|Public Defender|Public Works|" \
              r"Social Services|Human Services)"
UC_CAMPUS = ("Berkeley|Davis|Irvine|Los Angeles|Merced|Riverside|San Diego|San Francisco|Santa Barbara|Santa Cruz|"
             "Agriculture and Natural Resources")
CSU_CAMPUS = ("Bakersfield|Channel Islands|Chico|Dominguez Hills|East Bay|Fresno|Fullerton|Humboldt|Long Beach|"
              "Los Angeles|Maritime Academy|Monterey Bay|Northridge|Pomona|Sacramento|San Bernardino|San Diego|"
              "San Francisco|San Jose|San Luis Obispo|San Marcos|Sonoma|Stanislaus")
CAMPUS = re.compile(rf"(?:the )?(?:University of California, (?:{UC_CAMPUS})|California State University, (?:{CSU_CAMPUS}))\b")


def clean_name(s):
    s = re.split(r"\s+(?:DBA|dba|d/b/a|D/B/A)\s+", (s or ""))[0]
    s = re.sub(r"\s*\([^)]*\)", "", s.replace("’", "'")).strip(" ,.;:")
    s = re.sub(r"^[Tt]he ", "", s)
    return re.sub(r"\s+", " ", s).strip()


def government(s):
    """The city or county a name starts with: 'City of X', 'County of X', 'X County' (alone or before a county
    department), 'City and County of San Francisco', 'Town of X', 'Culver City'; None when it names no city or
    county. A city's name is cut where a department or program begins ('City of San Diego Parks & Recreation')."""
    s = clean_name(s)
    if re.match(r"City and County of San Francisco\b|San Francisco (?:Department|Public Utilities|Recreation|"
                r"Municipal Transportation|Human Services|Office of)", s, re.I):
        return "City and County of San Francisco"
    m = re.match(rf"County of ({_COUNTY})\b", s)
    if m:
        return f"County of {m.group(1)}"
    m = re.match(rf"({_COUNTY}) County(?:$|,| (?={COUNTY_UNIT}))(?! Office of Education)", s)
    if m:
        return f"County of {m.group(1)}"
    for c in CITY_CITIES:
        if s == c or s.startswith(c + " ") and re.match(rf"{c} (?:{COUNTY_UNIT}|Police|Council)", s):
            return f"City of {c}"
    m = re.match(r"(City|Town) of ((?:[A-Z][\w.'-]*|de|del|la|los|las|el)(?: (?:[A-Z][\w.'-]*|de|del|la|los|las|el))*)", s)
    if m:
        words = []
        for w in m.group(2).split():
            if w in CITY_STOP or re.sub(r"'s$", "", w) in CITY_STOP:
                break
            words.append(w)
        while words and words[-1] in ("de", "del", "la", "los", "las", "el"):
            words.pop()
        if words:
            words[-1] = re.sub(r"'s$", "", words[-1])     # "City of St. Helena's ..."
        if len(words) > 1 and words[-1] == "Park" and " ".join(words) not in PARK_CITIES:
            words.pop()                 # "City of Artesia Park" is a park in Artesia
        if words:
            return f"{m.group(1)} of {' '.join(words[:4])}"
    return None


def places_in(text):
    """Distinct cities and counties a text names (not as part of a longer name: "Girl Scouts of San Diego County")."""
    found = []
    for m in re.finditer(r"\b(?:City and County of San Francisco|[Cc]ity of [A-Z][\w.'-]*(?: (?:[A-Z][\w.'-]*|de|del|la|los|las))*|"
                         rf"[Tt]own of [A-Z][\w'-]*(?: [A-Z][\w'-]*)?|County of (?:{_COUNTY})\b|(?:{_COUNTY}) County\b)", text):
        s = m.group(0)
        if s.endswith(" County"):
            before = text[:m.start()].split()
            after = text[m.end():m.end() + 3].strip()
            if (before and before[-1][:1].isupper() and before[-1] not in ("In", "The")) or after[:1].isupper() or (
                    len(before) > 1 and before[-1] == "of" and before[-2][:1].isupper()):
                continue
        g = government(s[0].upper() + s[1:])
        if g and g not in found:
            found.append(g)
    return found


# after "for the", words that go on an organization's name: "Center for the Arts", "Self Help for the Elderly"
FOR_THE = re.compile(r"(?:Performing )?Arts\b|Blind\b|Deaf\b|Elderly\b|Homeless\b|Humanities\b|Study\b|Advancement\b|"
                     r"Preservation\b|Protection\b|Prevention\b|Future\b|Environment\b|Common Good\b|Poor\b|Disabled\b")


def join_lower(words, i, names, run_on):
    """Where a name goes on across the lowercase word at i, or None: when the words up to a parenthetical acronym
    have its initials ("Meet Each Need with Dignity (MEND)", "Initiating Change in Our Neighborhoods Community
    Development Corporation (ICON CDC)"), or when a one- or two-word name runs on across 'in', 'to', 'with' or a
    dash into more capitalized words that are not a place ("Champions in Service", "Choice in Aging", "Bridge to
    Home SCV", "Los Gatos - Saratoga Recreation")."""
    if not names:
        return None
    caps = [x for x in names if x[:1].isupper() or x[:1].isdigit()]
    k = i
    while k < len(words) and k < i + 9:
        w = words[k].group(0)
        if w.startswith("("):
            acr = re.sub(r"[^A-Z]", "", w + (words[k + 1].group(0) if ")" not in w and k + 1 < len(words) else ""))
            initials = "".join(x[0] for x in caps if x[0].isupper())
            return k if acr and k > i and initials == acr else None
        if w[-1] in ",;:." and not ABBREV.fullmatch(w):
            break
        if w[:1].isupper():
            caps.append(w)
        k += 1
    w = words[i].group(0)
    real = [x for x in names if x not in NAME_JOIN]
    if not run_on or w not in ("in", "to", "with", "-", "\u2013") or not 1 <= len(real) <= 2 or government(" ".join(names)):
        return None
    k, run = i + 1, []
    while k < len(words) and k < i + 5:
        c = words[k].group(0)
        core = c.rstrip(",;:.")
        if not (core[:1].isupper() or core[:1].isdigit() or (run and core in NAME_JOIN)) or core == "the":
            break
        run.append(core)
        k += 1
        if c[-1] in ",;:" or (c.endswith(".") and not ABBREV.fullmatch(c)) or c.startswith("("):
            break
    while run and run[-1] in NAME_JOIN:
        run.pop()
        k -= 1
    if not run or run[0] in COUNTIES or government(" ".join(run)) or re.match(r"(?:City|County|Town|State)\b", run[0]):
        return None
    after = words[k].group(0) if k < len(words) else ""
    if after[:1].islower() and after not in ("for", "to", "and"):
        return None
    if any(x.endswith(".") and not ABBREV.fullmatch(x) for x in run[:-1]):
        return None
    return k


def name_span(s, run_on=False):
    """The proper name at the start of s and where it ends: capitalized words and connectors ("Boys & Girls Clubs
    of the Peninsula"), up to 'for', a verb, a comma, a parenthesis or a lowercase word; carried across 'for' after
    words like Coalition or Center when capitalized words follow ("Center for Health Care Rights"), and across the
    comma of a UC or CSU campus ("University of California, Davis"), and across a lowercase word as join_lower says
    (run_on: for a name after 'to', also a one- or two-word name). Returns (name, end, joined across 'for')."""
    m = CAMPUS.match(s)
    if m:
        return clean_name(m.group(0)), m.end(), False
    words = list(re.finditer(r"[^\s]+", s))
    names, end, i, joined = [], 0, 0, False
    while i < len(words):
        w = words[i].group(0)
        core = w.rstrip(",;:")
        if w.startswith("("):
            # an acronym inside a name: "Los Angeles Regional Open Space and Affordable Housing (LA ROSAH)
            # Collaborative", "Pet Assistance and Support (PAS) Program"; the name goes on after it
            k = i
            while k < len(words) and ")" not in words[k].group(0):
                k += 1
            group = [words[j].group(0).strip("()") for j in range(i, min(k + 1, len(words)))]
            more = [w2.group(0) for w2 in words[k + 1:k + 4]]
            short = [x for x in more[:3] if x[:1].isupper()]
            if (names and k < i + 3 and k + 1 < len(words) and words[k].group(0).endswith(")")
                    and all(re.fullmatch(r"[A-Z][A-Za-z0-9&.\-]*|&", g) for g in group)
                    and 1 <= len(short) <= 2 and (len(short) == len(more) or not more[len(short)][:1].isupper())):
                i = k + 1
                continue
            break
        if core == "for" and names and names[-1] in FOR_HEADS and not w.endswith(",") and not is_state(" ".join(names)) \
                and (i + 1 >= len(words) or words[i + 1].group(0) != "the" or FOR_THE.match(s[words[i + 1].end():].lstrip())):
            k, nxt = i + 1, []
            while k < len(words):
                c2 = words[k].group(0).rstrip(",;:.")
                if c2 == "for" or not (c2[:1].isupper() or c2[:1].isdigit() or c2 in NAME_JOIN):
                    break
                nxt.append(c2)
                if words[k].group(0)[-1] in ",;:(" or words[k].group(0).endswith(")") or (
                        words[k].group(0).endswith(".") and not ABBREV.fullmatch(words[k].group(0))):
                    break
                k += 1
            while nxt and nxt[-1] in NAME_JOIN:
                nxt.pop()
            after = words[i + 1 + len(nxt)].group(0) if i + 1 + len(nxt) < len(words) else ""
            if after[:1].islower() and after not in ("for", "to", "in", "and", "at", "of", "with"):
                break                       # "Center for the LGBT Center expansion": a project, not part of the name
            if any(x[:1].isupper() or x[:1].isdigit() for x in nxt):
                names += ["for"] + nxt
                end = words[i + len(nxt)].end()
                i += 1 + len(nxt)
                joined = True
                last_w = words[i - 1].group(0)
                if last_w[-1] in ",;:" or (last_w.endswith(".") and not ABBREV.fullmatch(last_w)):
                    break
                continue
            break
        if not (core[:1].isupper() or core[:1].isdigit() or core in NAME_JOIN):
            k = join_lower(words, i, names, run_on)
            if k:
                names += [x.group(0) for x in words[i:k]]
                end = words[k - 1].end()
                i = k
                continue
            break
        if core.endswith(".") and not ABBREV.fullmatch(core):      # a sentence ends: "... Women and Girls. Of this"
            names.append(core[:-1])
            end = words[i].start() + len(core) - 1
            break
        names.append(core)
        end = words[i].start() + len(core)
        if w[-1] in ",;:":
            if w.endswith(",") and i + 1 < len(words) and re.match(r"(?:Inc|LLC|Ltd|Corp|L\.L\.C)\b", words[i + 1].group(0)):
                i += 1
                continue
            break
        i += 1
    while names and names[-1] in NAME_JOIN:
        end = s.rfind(names.pop(), 0, end)
    return (clean_name(s[:end]) if names else ""), end, joined


def after_name(s, end):
    """The words after a name: a parenthetical acronym and separators dropped."""
    rest = re.sub(r"^\s*\([^)]*\)", "", s[end:])
    return re.sub(r"^[\s,.]*(?:(?:for|to) (?:the )?)?", "", rest).strip(" ,;:")


def is_state(name, dept=None):
    n = clean_name(name)
    if not n or re.search(r"\b(?:Foundation|Inc|Association|Friends of)\b", n):
        return False
    if dept and words_of(n) == words_of(dept):
        return True
    if re.search(r"\b(?:City|County|Town)\b", n) and not re.match(r"(?:State|California) ", n):
        return False
    return bool(STATE_ENTITY.search(n))


def words_of(s):
    toks = re.sub(r"[^A-Z0-9 ]+", " ", re.sub(r"\(.*?\)", " ", (s or "").upper().replace("&", " AND "))).split()
    return {t for t in toks if t not in {"THE", "OF", "AND", "CALIFORNIA", "STATE", "DEPARTMENT", "CA", "FOR"}}


ENTITY = re.compile(rf"\b(?:(?:City|County|Town|Port) of|{ORG_WORD}|Shelter|School|Schools|Center|Campus)\b")


# words that start the second half of one name rather than a second recipient: "Museum and Cultural Center"
GENERIC = {"Cultural", "Community", "Learning", "Education", "Educational", "Resource", "Resources", "Family",
           "Youth", "Senior", "Arts", "Art", "Recreation", "Visitor", "Performing", "Science", "Research", "Wellness",
           "Health", "Heritage", "Historical", "History", "Library", "Training", "Conference", "Event", "Events",
           "Aquatic", "Nature", "Human", "Social", "Family", "Children", "Child", "Career", "Technology"}
# a city's or county's own department after its name: "County of Yolo, Department of Health and Human Services"
GOV_UNIT = re.compile(r"\s*(?:,|\s[\u2013\u2014-])\s*(?:the )?(?:Department|Dept\.?|Office|Bureau|Division|Agency|Board)"
                      r" of [^,]*")


def several(phrase):
    """Two recipients sharing one amount: "to the City of Stockton and the Stockton Homeless Shelter", "the Port
    of San Diego and City of Carlsbad", "Rancho Los Cerritos and Rancho Los Alamitos"; not one name with 'and' in
    it ("Armenian American Museum and Cultural Center of California", "County of Yolo, Department of Health and
    Human Services")."""
    n = clean_name(phrase).replace("City and County of San Francisco", "San Francisco")
    if government(n):
        n = GOV_UNIT.sub("", n)
    halves = n.split("/")
    if len(halves) == 2 and all(len(h.split()) >= 2 for h in halves):     # "United Way of ... County/Woody Williams
        return True                                                         # Foundation"
    if re.search(r" and the (?:University of California|California State University)", n):
        return True
    for m in re.finditer(r", and (?:the )?", n):
        tail = n[m.end():]
        if government(tail) or (ENTITY.search(tail) and tail.split()[0] not in GENERIC):
            return True
    for m in re.finditer(r",? and (?:the )?", n):
        head, tail = clean_name(n[:m.start()]), n[m.end():]
        if not tail[:1].isupper():
            continue
        if government(head) or government(tail):
            if ENTITY.search(tail) or government(tail) or m.group(0).endswith("the "):
                return True
        elif ORG_NAME.search(head) or head.startswith("Port of"):
            if (ENTITY.search(tail) or tail.startswith("Port of")) and tail.split()[0] not in GENERIC:
                return True
        hw, tw = head.split(), tail.split()
        if len(hw) >= 2 and len(tw) >= 2 and hw[0] == tw[0] and hw[0] not in NAME_JOIN:
            return True
    return False


def for_name(s, strict=False):
    """The recipient in '$X for <name> ...': a city or county, a UC or CSU campus, a name that reads like an
    organization's ("... District", "... Foundation", "... League of ...", "Center for ...", a name with its
    acronym), or, unless strict, a proper name followed by 'for', 'to <verb>', 'in <place>' or nothing more that
    does not end in a project or place word. Returns (name, rest) or (None, None)."""
    m = re.match(r"Phase [\dIVX]+ of (?:the )?", s)      # "for Phase 2 of the Maritime Museum of San Diego ..."
    if m:
        s = s[m.end():]
    name, end, joined = name_span(s)
    if not name or len(name) < 3:
        return None, None
    rest = after_name(s, end)
    gov = government(name)
    if gov:
        return gov, rest
    if re.fullmatch(r"Office of the (?:City Attorney|County Counsel|District Attorney|Public Defender|Sheriff)", name):
        tail = s[end:].lstrip(" ,")
        gov = government(tail)          # "the Office of the County Counsel, Santa Clara County, for ..."
        if gov:
            n2, e2, _ = name_span(tail)
            return gov, after_name(tail, e2)
        return None, None
    if CAMPUS.fullmatch(name) or CAMPUS.fullmatch("the " + name):
        return name, rest
    if is_state(name):              # "for the Department of Community Services and Development for ..."
        return name, rest
    follow = s[end:]
    acronym = bool(re.match(r"\s*\([A-Z][A-Za-z0-9&.\-]{1,14}\)", follow)) and bool(
        re.match(r"\s*(?:,? for |,? to [a-z]|\.?\s*$|:|, located)", re.sub(r"^\s*\([^)]*\)", "", follow)))
    if PROJECT_END.search(name):
        # "the Lakewood Family YMCA Capital Improvements", "Chinese Historical Society Infrastructure Improvements":
        # the organization's name before the project words, when it plainly reads as one
        m = re.match(rf"(.+?\b{ORG_WORD})(?: (?:{PROJECT_WORDS}))+$", name)
        if m and ORG_NAME.search(m.group(1)) and len(m.group(1).split()) > 1 and not is_state(m.group(1)):
            return m.group(1), rest
        return None, None
    one = len(name.split()) == 1
    if (ORG_NAME.search(name) or joined or acronym) and not one:
        return name, rest
    if PLACE_END.search(name):
        return None, None
    if strict:
        return None, None
    follow = re.sub(r"^\s*\([^)]*\)", "", follow)
    if one:
        ok = bool(re.search(r"\d|[A-Z].*[A-Z]", name)) and re.match(r"\s*,? for ", follow)
        return (name, rest) if ok else (None, None)
    if re.match(r"\s*(?:,? for |,? to [a-z]|\.?\s*$|:|,? in [A-Z]|, located)", follow):
        return name, rest
    return None, None


RECIP_PATTERNS = [
    re.compile(r"\bfor (?:a |an )?(?:one-time )?(?:grant|grants|allocation)(?: on a one-time basis)? to (?:the )?(.+)"),
    re.compile(r"\b(?:shall|will|is to) be (?:allocated|provided|distributed|granted|awarded|transferred) (?:directly )?"
               r"to (?:the )?(.+)"),
    re.compile(r"^These funds shall be (?:for|used by|provided to|allocated to|granted to) (?:the )?(.+? for .+)"),
]


def named_in(text):
    """A recipient named in so many words: 'for a one-time grant to X', 'shall be provided to X', 'These funds
    shall be for the X for ...'."""
    for pat in RECIP_PATTERNS:
        m = pat.search(text)
        if m:
            n, _, _ = name_span(m.group(1))
            if not n:
                continue
            if government(n):
                return government(n)
            if len(n.split()) >= 2 and not PLACE_END.search(n) and not PROJECT_END.search(n):
                return n
    return None


def read_item(text):
    """(amount, designation named in the item, text after the amount) of an item; amount None when it has none."""
    t = text.strip()
    inline = DESIG_INLINE.match(t)
    desig = None
    if inline:
        desig = inline.group(1).strip(" ,")
        t = t[inline.end():]
    m = AMOUNT.match(t)
    if not m:
        return None, desig, t
    amount = float((m.group(1) or m.group(2)).replace(",", ""))
    rest = t[m.end():].strip().lstrip(",").strip()
    rest = re.sub(r"^for to ", "to ", rest)          # "$500,000 for to the City of Fullerton for ..." (sic)
    m2 = re.match(r"^to be (?:allocated|administered|distributed) (?:by|through) (?:the )?(.+?)(?:,)? (?=to (?:the )?[A-Z])", rest)
    if m2:                                  # "$500,000 to be allocated by the Department of Aging to the County of ..."
        desig, rest = desig or m2.group(1), rest[m2.end():]
    m2 = re.match(r"^(?:the )?([A-Z][\w ,'’()&-]{5,90}?) (?=to (?:the )?[A-Z])", rest)
    if m2 and is_state(m2.group(1)):         # "$5,000,000 California Children and Families Commission (First 5) to ..."
        desig, rest = desig or clean_name(m2.group(1)), rest[m2.end():]
    rest = re.sub(r"^(?:is|shall be|are) (?:hereby )?(?:appropriated |provided |allocated |made available |used )?(?:directly )?",
                  "", rest)
    rest = re.sub(r"^(?:over|for) (?:two|three|four|five|\d+) (?:fiscal )?years,? ", "", rest)
    rest = re.sub(r"^(?:on a )?one-time,? ", "", rest)
    return amount, desig, rest.rstrip(".").strip()


def to_name(rest):
    """The recipient after '$X to ...', or None when 'to' starts a verb ('to fund', 'to support')."""
    m = re.match(r"^to (?:the )?(?=[A-Z0-9])(.*)", rest)
    if not m:
        return None, None
    name, end, _ = name_span(m.group(1), run_on=True)
    if not name or (len(name.split()) == 1 and name in FOR_HEADS) or TO_PROJECT_END.search(name):
        return None, None
    return name, after_name(m.group(1), end)


def capital(s):
    s = (s or "").strip(" ,;:.")
    return (s[:1].upper() + s[1:]) if s else None


def describe(node, dept):
    """(amount, department, recipient, kind, place, beneficiary, purpose) of one earmark."""
    amount, desig, rest = read_item(node.full_text())
    below = " ".join(n.full_text() for n in node.nodes())
    dept = desig or dept
    name, purpose = to_name(rest)
    if name:
        if several(re.split(r",? for |,? to (?=[a-z])", rest[3:], maxsplit=1)[0]):
            return amount, dept, clean_name(name), "several", None, None, capital(purpose)
        gov = government(name)
        if gov:
            recipient, kind = gov, "organization"
        elif is_state(name, dept):
            recipient, kind = name, "state"
        else:
            recipient, kind = name, "organization"
    else:
        recipient = kind = None
        purpose = re.sub(r"^(?:for|to) (?:the )?", "", rest)
    if kind in (None, "state"):
        # named another way: "$X for the Y District for ...", "for a one-time grant to Y", or in a sub-item
        cand = after = None
        if kind == "state" or rest.startswith("for "):
            cand, after = for_name(purpose or "", strict=kind == "state")
        if not cand:
            cand, after = named_in(rest) or (named_in(below) if below else None), None
        if cand and is_state(cand, dept):          # "$X for the Santa Monica Mountains Conservancy to acquire ..."
            if kind is None:
                recipient, kind = cand, "state"
                purpose = after if after is not None else purpose
            cand = None
        if cand and not several(cand):
            if kind == "state":
                dept = dept or recipient
            recipient, kind = cand, "organization"
            purpose = after if after is not None else purpose
        elif kind is None:
            where = places_in(node.full_text() + " " + below)
            return (amount, dept, None, "place" if len(where) == 1 else "none", where[0] if len(where) == 1 else None,
                    None, capital(purpose))
        if kind == "state":
            dept = dept or recipient
    beneficiary = None
    if kind == "organization" and government(recipient):
        b, _ = for_name(purpose or "")
        if b and not government(b) and not is_state(b):
            beneficiary = b
    return amount, dept, recipient, kind, None, beneficiary, capital(purpose)


def section_items(paras):
    """Earmarks in one version of a section: dicts with path, department, recipient, amount, ..."""
    root = build_tree(paras)
    topic = None
    for p in paras[:3]:
        m = re.search(r"legislative priorities(?: related to| for)? ([^.:]+)[.:]", p)
        if m and not m.group(1).startswith(("to be", "and ")):
            topic = m.group(1).strip()
    items, skipped = [], Counter()

    def has_amount(n):
        return read_item(n.full_text())[0] is not None

    def visit(node, dept, heading):
        cur_dept, cur_head = dept, heading
        for c in node.children:
            if not isinstance(c, Node):
                if c[0] == "desig":
                    cur_dept = c[1]
                else:
                    cur_head = c[1]
                continue
            t = c.full_text()
            d = DESIG.match(t)
            if d and not has_amount(c):
                visit(c, d.group(1), cur_head)
                continue
            if not has_amount(c):
                visit(c, cur_dept, t if heading_like(t) else cur_head)
                continue
            amount, desig, rest = read_item(t)
            here = desig or cur_dept
            if any(has_amount(n) for n in c.nodes()):
                # money passed through a state entity, or split among sub-items with no recipient above them, is
                # read item by item; sub-items that only split one recipient's money stay with it
                name, _ = to_name(rest)
                if not name and rest.startswith("for "):
                    name = for_name(re.sub(r"^for (?:the )?", "", rest), strict=True)[0]
                if not name or is_state(name, here):
                    visit(c, name if name else here, cur_head)
                    continue
            if c.labels and c.labels[0] == ("a", "a"):
                skipped["amounts in the general provisions (a)"] += 1
                continue
            amount, dpt, recipient, kind, place, beneficiary, purpose = describe(c, here)
            items.append(dict(path=c.path, department=dpt, recipient=recipient, kind=kind, place=place,
                              beneficiary=beneficiary, purpose=purpose, amount=amount, heading=cur_head,
                              raw=" ".join([t] + [f"{n.path[len(c.path):]} {n.full_text()}" for n in c.nodes()]).strip()))
    visit(root, None, None)
    return topic, items, skipped


# ---------------------------------------------------------------- versions: which bill set each earmark

def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def same_item(a, b):
    if a["amount"] != b["amount"]:
        return False
    if norm(a["raw"]) == norm(b["raw"]):
        return True
    if a["recipient"] and norm(a["recipient"]) == norm(b["recipient"]):
        return difflib.SequenceMatcher(None, norm(a["purpose"]), norm(b["purpose"])).ratio() >= 0.5
    return difflib.SequenceMatcher(None, norm(a["raw"]), norm(b["raw"])).ratio() >= 0.8


def match_in(item, others, by_amount):
    for o in by_amount.get(item["amount"], ()):
        if same_item(item, o):
            return o
    return None


def main(argv=None):
    a = list(argv or sys.argv[1:])
    dump = None
    if "--dump" in a:
        dump = a[a.index("--dump") + 1]
        del a[a.index("--dump"):a.index("--dump") + 2]
    if len(a) != 2:
        raise SystemExit(__doc__)
    src, out = a
    t0 = time.time()
    zips = sorted(glob.glob(os.path.join(src, "pubinfo_*.zip")))
    if not zips:
        raise SystemExit(f"no pubinfo_*.zip in {src}")
    versions = defaultdict(list)     # (year, section) -> [(sortkey, bill_id, date, chapter, kind, paragraphs)]
    bills = []
    for zp in zips:
        n_read = 0
        for bill_id, date, subject, xml in chaptered_bills(zp):
            n_read += 1
            chap, secs = bill_sections(bill_id, date, subject, xml)
            for year, sec, kind, paras in secs:
                versions[(year, sec)].append(((date, chap or 0, bill_id), bill_id, date, chap, kind, paras))
            lp = [f"{y} {s}" for y, s, k, p in secs if k == "repealed" or any(LP in x for x in (p or [])[:3])]
            if lp:
                bills.append((bill_id, date, chap, subject, os.path.basename(zp), "; ".join(lp)))
        print(f"{os.path.basename(zp)}: {n_read} chaptered bills mention a Budget Act", flush=True)

    rows, dropped, sections = [], [], []
    for key in sorted(versions):
        vs = sorted(versions[key])
        if not any(k == "text" and any(LP in x for x in p[:3]) for _, _, _, _, k, p in vs):
            continue
        year, sec = key
        parsed = []
        for sk, bill_id, date, chap, kind, paras in vs:
            if kind == "repealed" or not any(LP in x for x in paras[:3]):
                parsed.append((bill_id, date, None, [], Counter()))
            else:
                topic, items, skipped = section_items(paras)
                parsed.append((bill_id, date, topic, items, skipped))
        final = parsed[-1]
        status = "legislative priorities" if final[3] else (
            "repealed" if vs[-1][4] == "repealed" else "rewritten without legislative priorities" if not any(
                LP in x for x in (vs[-1][5] or [])[:3]) else "no items")
        sections.append((year, sec, final[2], status, final[0], final[1], len(vs),
                         ", ".join(f"{b} ({d})" for _, b, d, _, _, _ in vs), len(final[3]), sum(final[4].values())))
        index = [defaultdict(list) for _ in parsed]
        for i, p in enumerate(parsed):
            for it in p[3]:
                index[i][it["amount"]].append(it)
        for it in final[3]:
            k = len(parsed) - 1
            while k > 0 and match_in(it, parsed[k - 1][3], index[k - 1]):
                k -= 1
            rows.append((year, sec, it["path"], it["department"], it["recipient"], it["kind"], it["place"],
                         it["beneficiary"], it["purpose"], it["amount"], final[2], it["heading"], parsed[k][0],
                         parsed[k][1], final[0], final[1], len(parsed) - k, it["raw"]))
        for i in range(len(parsed) - 1):
            for it in parsed[i][3]:
                if not match_in(it, parsed[i + 1][3], index[i + 1]):
                    revised = any(o["path"] == it["path"] for o in parsed[i + 1][3])
                    dropped.append((year, sec, it["path"], it["department"], it["recipient"], it["kind"], it["purpose"],
                                    it["amount"], parsed[i][0], parsed[i][1], parsed[i + 1][0], parsed[i + 1][1],
                                    "revised" if revised else "removed", it["raw"]))

    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)
    con.execute("""CREATE TABLE earmarks (budget_year INTEGER, section VARCHAR, item VARCHAR, department VARCHAR,
        recipient VARCHAR, recipient_kind VARCHAR, place VARCHAR, beneficiary VARCHAR, purpose VARCHAR, amount DOUBLE,
        topic VARCHAR, heading VARCHAR, bill_id VARCHAR, chaptered DATE, text_bill VARCHAR, text_chaptered DATE,
        versions INTEGER, raw VARCHAR)""")
    con.executemany("INSERT INTO earmarks VALUES (" + ",".join("?" * 18) + ")", rows)
    con.execute("""CREATE TABLE dropped (budget_year INTEGER, section VARCHAR, item VARCHAR, department VARCHAR,
        recipient VARCHAR, recipient_kind VARCHAR, purpose VARCHAR, amount DOUBLE, last_bill VARCHAR, last_chaptered DATE,
        dropped_by VARCHAR, dropped_chaptered DATE, how VARCHAR, raw VARCHAR)""")
    if dropped:
        con.executemany("INSERT INTO dropped VALUES (" + ",".join("?" * 14) + ")", dropped)
    con.execute("""CREATE TABLE sections (budget_year INTEGER, section VARCHAR, topic VARCHAR, status VARCHAR,
        final_bill VARCHAR, final_chaptered DATE, versions INTEGER, bills VARCHAR, items INTEGER, provisions_skipped INTEGER)""")
    con.executemany("INSERT INTO sections VALUES (" + ",".join("?" * 10) + ")", sections)
    con.execute("""CREATE TABLE bills (bill_id VARCHAR, chaptered DATE, chapter INTEGER, subject VARCHAR, archive VARCHAR,
        sections VARCHAR)""")
    con.executemany("INSERT INTO bills VALUES (?,?,?,?,?,?)", bills)

    print(f"\n{len(bills)} chaptered bills set a legislative-priorities section; {len(sections)} sections:")
    for s in sections:
        print(f"  Budget Act of {s[0]} Sec. {s[1]:<7} {(s[2] or '')[:38]:<38} {s[6]} versions, final {s[4]} ({s[5]}): "
              f"{s[8]} items" + ("" if s[3] == "legislative priorities" else f" [{s[3]}]"))
    print("\nearmarks per budget year (final text):")
    print(f"  {'year':<6}{'items':>7}{'dollars':>17}{'recipient':>11}{'place only':>12}{'state':>7}{'several':>9}{'none':>6}")
    for y, n, d, org, place, state, sev, none in con.execute("""
            SELECT budget_year, count(*), sum(amount), count(*) FILTER (recipient_kind = 'organization'),
                   count(*) FILTER (recipient_kind = 'place'), count(*) FILTER (recipient_kind = 'state'),
                   count(*) FILTER (recipient_kind = 'several'), count(*) FILTER (recipient_kind = 'none')
            FROM earmarks GROUP BY 1 ORDER BY 1""").fetchall():
        print(f"  {y:<6}{n:>7,}{d:>17,.0f}{org:>11,}{place:>12,}{state:>7,}{sev:>9,}{none:>6,}")
    n, d = con.execute("SELECT count(*), sum(amount) FROM earmarks").fetchone()
    ch = con.execute("SELECT count(*) FROM earmarks WHERE bill_id <> text_bill").fetchone()[0]
    print(f"  all   {n:>7,}{d:>17,.0f}; {ch:,} were set by an earlier bill than the one whose text is final")
    nd = con.execute("SELECT how, count(*) FROM dropped GROUP BY 1").fetchall()
    print(f"dropped along the way (removed or revised by a later bill): {dict(nd)}")
    if dump:
        with open(dump, "w", newline="") as f:
            w = csv.writer(f, delimiter="\t")
            w.writerow([d[0] for d in con.execute("SELECT * FROM earmarks LIMIT 0").description])
            w.writerows(con.execute("SELECT * FROM earmarks ORDER BY budget_year, section, rowid").fetchall())
    con.close()
    print(f"done in {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
