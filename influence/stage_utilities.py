"""Who the big utilities pay (Public Utilities Commission, General Order 77-M), fetched and staged into one table of ties.

    python -m influence.stage_utilities fetch RAW_DIR [--force]
    python -m influence.stage_utilities stage RAW_DIR utilities.duckdb

Source (official, no key): the yearly GO 77-M reports of SCE, PG&E, SDG&E and SoCalGas, one PDF each, listed on PAGE below.
The host is www.cpuc.ca.gov. Needs pdftotext. A report labelled 2024 covers the calendar year 2024.

What is read, 2019 on:
  payments to outside attorneys and legal firms          every utility; SCE lists attorneys and law firms by account
  dues, subscriptions, donations and contributions       PG&E one schedule each; SDG&E and SoCalGas numbered schedules;
                                                         SCE one schedule for all four, split here by its account columns
  intervenor compensation                                SDG&E 2019-2023, SoCalGas 2021-2023 (the others do not list it)
  AB 1167 vendor lists (Public Utilities Code 748.3)     2025, PG&E and SCE; the other two withhold the names
  executives named in the compensation summary           others are redacted to a title, or are not executives: left out

What is not: dues and subscriptions "purchased by employees" (PG&E, one sum with no payee), pay of employees under $250,000,
in-house lawyers, and any line whose name is blacked out.

Every amount is a payment in the calendar year, in dollars, as the utility reported it; date is December 31 of that year.
The reports give accounts, not who bears the cost, so notes name the account and say more only where the report does.
stage prints, and writes to RAW_DIR/checks.json, each schedule's sum next to its printed total.
"""
import argparse
import html
import json
import os
import re
import subprocess
import sys
import time
from collections import defaultdict
from datetime import date

import duckdb

UA = "Mozilla/5.0 (compatible; data-refresh)"
HOST = "https://www.cpuc.ca.gov"
PAGE = HOST + "/industries-and-topics/electrical-energy/electric-costs/reports-on-utility-costs"
FIRST_YEAR = 2019
UTILITY = {"sce": "Southern California Edison Company", "sdge": "San Diego Gas & Electric Company",
           "socalgas": "Southern California Gas Company", "pge": "Pacific Gas and Electric Company"}
CITY = {"sce": "Rosemead", "sdge": "San Diego", "socalgas": "Los Angeles", "pge": None}
FOUNDATION = "PG&E Corporation Foundation"      # pays part of the donations on PG&E's list


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---- download ---------------------------------------------------------------------------------------------------

def curl(url, dest=None):
    r = subprocess.run(["curl", "-sSf", "--retry", "3", "--retry-delay", "10", "--max-time", "600", "--max-filesize", "100000000",
                        "-A", UA, "-w", "%{http_code}", "-o", dest or "-", url], capture_output=True, text=True)
    time.sleep(1)
    if r.returncode or not r.stdout.endswith("200"):
        log("FAILED", url[:140], r.stdout[-3:], r.stderr.strip()[:200])
        return None
    return r.stdout[:-3] or True


def report_links(page):
    """[(utility, year, file name, url)] for the GO 77-M reports from FIRST_YEAR on."""
    out = {}
    for href in re.findall(r'href="([^"]*77-?m[^"]*\.pdf[^"]*)"', page, re.I):
        href = html.unescape(href)
        name = href.split("?")[0].rsplit("/", 1)[-1]
        u, y = re.search(r"socalgas|sdge|sce|pge", name), re.search(r"20\d\d", name)
        if u and y and int(y[0]) >= FIRST_YEAR and href.startswith("/-/"):
            out[name] = (u[0], int(y[0]), name, HOST + href)
    return sorted(out.values())


def fetch(raw, force=False):
    os.makedirs(raw, exist_ok=True)
    listing = os.path.join(raw, "files.json")
    got = json.load(open(listing)) if os.path.exists(listing) else {}
    page = curl(PAGE)
    links = report_links(page) if page else []
    if not links:
        log("FAILED no reports found on", PAGE)
        return False
    ok = True
    for util, year, name, url in links:
        dest = os.path.join(raw, name)
        if not os.path.exists(dest) or force:
            part = dest + ".part"
            if curl(url, part) and open(part, "rb").read(5) == b"%PDF-":
                os.replace(part, dest)
                log("got", name)
            else:
                ok = False
            if os.path.exists(part):
                os.remove(part)
        if os.path.exists(dest):
            old = got.get(name, {})
            got[name] = {"utility": util, "year": year, "url": url,
                         "fetched": old.get("fetched") if old and not force else time.strftime("%Y-%m-%d")}
    with open(listing, "w") as f:
        json.dump(got, f, indent=1)
    log(len(links), "reports listed,", sum(os.path.exists(os.path.join(raw, n)) for _, _, n, _ in links), "on disk")
    return ok


# ---- reading a page ---------------------------------------------------------------------------------------------

# One page of SoCalGas's 2022 report carries a font whose letters come out as the font's own glyph numbers.
GLYPHS = dict(zip("\x04\x11\x12\x18\x1c&',/:<>DEKWYZ^dhstyz\x7f", "ABCDEFGHIJKLMNOPQRSTUVWXYZ"))
GLYPHS.update({chr(0x3EC + i): str(i) for i in range(10)})
GLYPHS.update({"\x03": " ", "\u0372": "-", "\u0355": ",", "\u0358": ".", "\u0398": "&", "\u0380": "[", "\u0381": "]", "\u037e": "(",
               "\u037f": ")", "\u037b": "$", "\u035b": "'", "\u0357": ";", "\u035e": ";", "\u03a8": "$", "\u0396": "'"})


def ungarble(page):
    if len(re.findall("[\u03ec-\u03f5]", page)) < 100:
        return page
    # words set in the ordinary font (the 'ACCOUNT NUMBER' line, a few numbers) are left alone
    fix = lambda w: w if re.fullmatch(r"[-\d,.]+|ACCOUNT|NUMBER|LLP|LLC", w) else "".join(GLYPHS.get(c, c) for c in w)
    return "".join(fix(w) for w in re.split(r"([ \n]+)", page))


def pdf_pages(path):
    r = subprocess.run(["pdftotext", "-layout", path, "-"], capture_output=True)
    if r.returncode:
        raise SystemExit(f"pdftotext could not read {path}")
    text = r.stdout.decode("utf-8", "replace").replace("\u2010", "-").replace("\u2011", "-").replace("\u2019", "'")
    return [ungarble(p) for p in text.split("\f")]


def blacked_out(path, wanted):
    """{page: words printed under a black box}, for the pages wanted. Some reports hide a name on the page but not in the text
    behind it; what the utility meant to withhold is not used."""
    out, dpi = {}, 72
    todo = sorted(wanted)
    while todo:
        run = [n for n in todo if n < todo[0] + 40]
        todo = todo[len(run):]
        span = ["-f", str(run[0]), "-l", str(run[-1])]
        xml = subprocess.run(["pdftotext", "-bbox", *span, path, "-"], capture_output=True).stdout.decode("utf-8", "replace")
        pics = subprocess.run(["pdftoppm", "-r", str(dpi), "-gray", *span, path], capture_output=True).stdout
        sheets, at = re.findall(r'<page width="[\d.]+" height="[\d.]+">(.*?)</page>', xml, re.S), 0
        if len(sheets) != run[-1] - run[0] + 1:
            raise SystemExit(f"{path}: pages {run[0]}-{run[-1]} could not be read word by word")
        for no, words in enumerate(sheets, run[0]):
            head = re.match(rb"P5\s+(\d+)\s+(\d+)\s+255\s", pics[at:at + 40])
            if not head:
                raise SystemExit(f"{path} page {no}: could not be drawn, so blacked-out names cannot be ruled out")
            w, h, at = int(head[1]), int(head[2]), at + head.end()
            if no in wanted:
                out[no] = {html.unescape(m[5]) for m in re.finditer(
                    r'<word xMin="([\d.-]+)" yMin="([\d.-]+)" xMax="([\d.-]+)" yMax="([\d.-]+)">(.*?)</word>', words)
                    if dark(pics, at, w, h, *(float(x) * dpi / 72 for x in m.groups()[:4]))}
            at += w * h
    return out


def dark(pics, at, w, h, x0, y0, x1, y1):
    """No light dot to speak of inside the box: black on black. White letters on a dark heading do leave light dots."""
    dots = [pics[at + y * w + x] for y in range(max(0, int(y0) + 1), min(h, int(y1))) for x in range(max(0, int(x0)), min(w, int(x1) + 1))]
    return bool(dots) and sum(d > 110 for d in dots) < 0.04 * len(dots)


NUMBER = re.compile(r"\d{3}\*|-?\$?\(?-?\$?(\d{1,3}(,\d{3})+|\d+)(\.\d+)?\)?|\$?-+|\$")


def money(s):
    """'(1,234)' and '-1,234' -> -1234.0; a dash -> 0.0."""
    d = re.sub(r"[$,()*\s-]", "", s)
    return (-1 if re.match(r"\$?\(|-", s) else 1) * float(d) if d else 0.0


def split_row(line):
    """A table line -> (name, [(value, start, end, text)]): the numbers at the right, and what stands before them.

    A number one space after a word belongs to the name ('ZAHRA FOR CITY COUNCIL 2022'); a cell stands two or more off.
    """
    line = line.replace("$ ", "  ").rstrip()
    words = [(m[0], m.start(), m.end()) for m in re.finditer(r"\S+", line)]
    k = len(words)
    while k and NUMBER.fullmatch(words[k - 1][0]):
        k -= 1
    while 0 < k < len(words) and words[k][1] - words[k - 1][2] < 2:
        k += 1
    name = re.sub(r"\s+", " ", line[:words[k - 1][2]]).strip() if k else ""
    return name, [(money(w), a, b, w) for w, a, b in words[k:] if w != "$"]


def headings(page, n=9):
    return [re.sub(r"\s+", " ", x).strip() for x in page.split("\n") if x.strip()][:n]


ACCOUNT = re.compile(r"\d{3}(\.\d)?\*?")
# lines of a schedule that are not payees
NOISE = re.compile(r"^(SECTION \d|PACIFIC GAS AND ELECTRIC COMPANY|SAN DIEGO GAS (AND|&) ELECTRIC( COMPANY)?|SOUTHERN CALIFORNIA (GAS|EDISON) "
                   r"COMPANY|FOR THE YEAR ENDED|\(ORGANIZATIONS PAID|ACCOUNT( NUMBER| CHARGED:?)?$|CHARGED:?$|PAID TO|LEGAL FIRM NAME|NAME ACCOUNT|"
                   r"NAME$|PAYMENTS TO OUTSIDE|CONTRIBUTIONS$|(the )?year\.$|DUES$|DUES,|DUES &|SUBSCRIPTIONS$|DONATIONS$|DONATIONS AND CONTRIBUTIONS|[123]\. |CHARITABLE ORGANIZATION|"
                   r"ELECTRIC( AMOUNT)? GAS|\*|PUBLIC$|INTERNAL$|#$|THIS DOCUMENT CONTAINS|\.$|.*AMOUNT \(\$\)|"
                   r"ACCOUN[TW] NUMBER[SV] REPOR|.*SYSTEM OF ACCOUNTS|SXVWEM OF|FEDERAL REGULATIONS)", re.I)


class Sheet:
    """What one report's schedules add up to."""

    def __init__(self, util, year):
        self.util, self.year = util, year
        self.rows = defaultdict(lambda: {"amount": 0.0, "accounts": [], "n": 0, "page": None})
        self.printed = {}           # schedule -> printed total
        self.blank = defaultdict(lambda: [0, 0.0])      # schedule -> lines with no name, their sum
        self.hidden = defaultdict(lambda: [0, 0.0])     # schedule -> lines whose name is blacked out, their sum
        self.odd = []               # lines that did not add up or could not be placed
        self.loose = {}             # sums the report prints with no payee behind them

    def add(self, schedule, payee, amount, accounts=(), page=None, src=None, cat=None):
        r = self.rows[schedule, payee, src, cat or schedule]
        r["amount"] += amount
        r["n"] += 1
        r["page"] = r["page"] or page
        r["accounts"] += [a for a in accounts if a not in r["accounts"]]

    def total(self, schedule):
        return sum(r["amount"] for k, r in self.rows.items() if k[0] == schedule) + self.blank[schedule][1] + self.hidden[schedule][1]


# ---- PG&E -------------------------------------------------------------------------------------------------------

PGE = {"PAYMENTS TO OUTSIDE ATTORNEYS AND LEGAL FIRMS": "legal services", "DUES": "dues", "SUBSCRIPTIONS": "subscriptions",
       "DONATIONS": "donations", "CONTRIBUTIONS": "contributions"}


def read_pge(pages, s):
    payee, seen = None, 0.0
    for no, page in enumerate(pages, 1):
        kind = next((PGE[h] for h in headings(page) if h in PGE), None)
        if not kind:
            continue
        if kind == "donations":
            pge_donations(page, no, s)
            continue
        for line in page.split("\n"):
            # costs spread over several accounts are booked to a clearing account, printed 'SAP Clearing*' or '999.9**'
            line = re.sub(r"SAP Clearing ?\**\(?|(?<=\s)999\.9\*+(?=\s)", lambda m: "000.0".ljust(len(m[0])), line)
            name, nums = split_row(line)
            if re.match(r"TOTAL ", name):
                s.printed.setdefault(kind, nums[-1][0] if nums else None)
            elif re.match(r"VENDOR (DUES|SUBSCRIPTIONS)$", name):
                s.printed[kind] = nums[-1][0]
            elif name.endswith("PURCHASED BY EMPLOYEES"):
                s.loose[kind + " purchased by employees"] = nums[-1][0]
            elif len(nums) > 2 and ACCOUNT.fullmatch(nums[0][3]):
                if name:
                    if payee and abs(seen) > 0.005:
                        s.odd.append(f"p{no} {payee}: no payee total after its lines ({seen:,.2f})")
                    payee, seen = name, 0.0
                acct = nums[0][3].replace("000.0", "clearing")
                # account, electric, gas, common, account total, and on a payee's last line the payee's total;
                # now and then a cell is empty, so the reading whose parts add up is the one taken
                v = [x[0] for x in nums[1:]]
                off = {k: sum(v[:k]) - v[k] for k in (len(v) - 2, len(v) - 1) if k > 0}
                k = 3 if len(v) in (4, 5) and abs(off.get(3, 9)) < 0.1 else min(off, key=lambda x: abs(off[x]))
                if abs(off[k]) > 0.05:
                    s.odd.append(f"p{no} {payee} {acct}: the parts differ from the line's total by {off[k]:,.2f}")
                s.add(kind, payee, v[k], [acct], no)
                seen += v[k]
                if k == len(v) - 2:
                    if abs(seen - v[-1]) > 0.05:
                        s.odd.append(f"p{no} {payee}: lines add to {seen:,.2f}, printed {v[-1]:,.2f}")
                    seen = 0.0
            elif name and not nums and not NOISE.match(name) or len(nums) > 1:
                s.odd.append(f"p{no} not read: {name[:80]} {[x[3] for x in nums]}")


def pge_donations(page, no, s):
    mid = None
    for line in page.split("\n"):
        if "FOUNDATION*" in line:
            # numbers are set to the right: the first column ends well before the second one's heading does
            mid = (line.index("UTILITY ($)") + 11 + line.index("FOUNDATION*") + 16) / 2
            continue
        name, nums = split_row(line)
        if not nums or not mid:
            if name and mid and not NOISE.match(name):
                s.odd.append(f"p{no} not read: {name[:80]}")
            continue
        if not name and len(nums) == 1:
            continue                                                 # the page number
        *parts, total = nums
        own = sum(x[0] for x in parts if x[2] <= mid)
        fund = sum(x[0] for x in parts if x[2] > mid)
        if abs(own + fund - total[0]) > 0.02:
            s.odd.append(f"p{no} {name}: {own:,.2f} + {fund:,.2f} is not {total[0]:,.2f}")
        if name.startswith("TOTAL CHARITABLE"):
            s.printed["donations"], s.printed["foundation donations"] = own, fund
            continue
        if own:
            s.add("donations", name, own, [], no)
        if fund:
            s.add("foundation donations", name, fund, [], no, src=FOUNDATION, cat="donations")


# ---- SDG&E and SoCalGas ------------------------------------------------------------------------------------------

def sempra_kind(label):
    label = label.upper()
    return "donations and contributions" if "DONATIONS & CONTRIBUTIONS" in label or "DONATIONS AND CONTRIBUTIONS" in label else \
        "donations" if "CHARITABLE DON" in label else "contributions" if "CONTRIBUTIONS" in label else "dues and subscriptions"


def read_sempra(pages, s):
    state, seen = {"payee": None}, {}
    for no, page in enumerate(pages, 1):
        top = headings(page)
        body = re.sub(r"\s+", " ", re.sub(r"\n\s*\d+\s*$", "", page.rstrip()))
        if len(body) > 600 and body in seen:         # SDG&E's 2021 report prints three pages twice, in place of three others
            s.odd.append(f"p{no} is page {seen[body]} again: not read")
            continue
        seen[body] = no
        text = " | ".join(top).upper()
        if s.util == "socalgas" and s.year == 2025 and no == 93 and len(body) < 40 and len(pages[93].strip()) < 40:
            for i, r in enumerate(SOCALGAS_2025.split("\n")):
                name, amount = r.split("|")
                s.add("contributions", name, float(amount), ["426"], no if i < 55 else no + 1)
        elif "INTERVENOR COMPENSATION" in top[1:2]:
            intervenors(page, no, s, state)
        elif "PAYMENTS TO OUTSIDE ATTORNEYS AND LEGAL FIRMS" in top:
            sempra_page(page, no, s, "legal services", state)
        elif re.search(r"DUES|DONATIONS", " | ".join(top[1:2]).upper()) and "ORGANIZATIONS PAID" in text:
            labels = [x for x in top if re.match(r"[123]\. ", x)]
            if len(labels) == 1:
                sempra_page(page, no, s, sempra_kind(labels[0]), state)
            else:                                                    # the summary, whose totals are the check
                for line in page.split("\n"):
                    m = re.match(r"\s*[123]\. (.*)", line)
                    if m:
                        name, nums = split_row(line)
                        s.printed[sempra_kind(name)] = nums[-1][0]


# Two pages of SoCalGas's 2025 report (93 and 94 of the file) are pictures with no text behind them. Taken by eye; with the pages
# that do have text they add up to the schedule's printed total.
SOCALGAS_2025 = """ALHAMBRA CHAMBER OF COMMERCE|1000
ALTADENA CHAMBER OF COMMERCE A CORP|550
AMERCIAN LEGION|1500
AMERICAN GAS ASSOCIATION|41625
AMERICAN INDIAN CHAMBER OF COMMERCE OF CALIFORNIA|11000
ANAHEIM CHAMBER OF COMMERCE|3499
ANTELOPE VALLEY CHAMBERS OF COMMERCE|550
ARCADIA CHAMBER OF COMMERCE|539
ARTESIA CHAMBER OF COMMERCE|500
ASIAN BUSINESS ASSOCIATION OF LOS ANGELES INC|10000
ASIAN BUSINESS ASSOCIATION OF ORANGE COUNTY|6000
ASIAN BUSINESS ASSOCIATION OF THE INLAND EMPIRE INC|500
AV EDGE|5000
AZUSA CHAMBER OF COMMERCE|550
BEAUMONT CHAMBER OF COMMERCE A CORP|875
BELL CHAMBER OF COMMERCE|1000
BELLFLOWER CHAMBER OF COMMERCE INC|500
BEVERLY HILLS CHAMBER OF COMMERCE & CIVIC ASSOCIATION|1075
BIOENERGY ASSOCIATION OF CALIFORNIA|65439
BRAWLEY CHAMBER OF COMMERCE INC|630
BREA CHAMBER OF COMMERCE|4200
BUELLTON CHAMBER OF COMMERCE|2500
BURBANK CHAMBER OF COMMERCE|1000
CALABASAS CHAMBER OF COMMERCE|525
CALIFORNIA AFRICAN AMERICAN CHAMBER OF COMMERCE|1500
CALIFORNIA ASIAN PACIFIC CHAMBER OF COMMERCE|32500
CALIFORNIA BUILDING INDUSTRY ASSOCIATION|10000
CALIFORNIA BUSINESS PROPERTIES ASSOCIATION|5000
CALIFORNIA CHAMBER OF COMMERCE|151667
CALIFORNIA CHAPTER AMERICAN PLANNING ASSOCIATION|7000
CALIFORNIA CHINESE-AMERICAN ASSOC OF CONSTRUCTION PROFESSIONALS|7500
CALIFORNIA CONTRACT CITIES ASSOCIATION|27500
CALIFORNIA HYDROGEN BUSINESS COUNCIL|39000
CALIFORNIA HYDROGEN COALITION|50000
CALIFORNIA ISSUES FORUM|50000
CALIFORNIA MANUFACTURERS AND TECHNOLOGY ASSOCIATION|9075
CALIMESA CHAMBER OF COMMERCE|850
CARSON CHAMBER OF COMMERCE|900
CENTRAL CITY ASSOC OF LOS ANGELES|25500
CENTRAL VALLEY BUSINESS FEDERATION|50000
CENTURY CITY CHAMBER OF COMMERCE|750
CERRITOS CHAMBER OF COMMERCE|800
CHAMBER OF COMMERCE AND CIVIC ASSOCIATION OF PASADENA|4060
CHAMBER OF COMMERCE OF GREATER BAKERSFIELD|2670
CHAMBER OF COMMERCE SAN LUIS OBISPO|999
CHAMBER OF THE CHINO VALLEY|1850
CHATSWORTH PORTER RANCH CHAMBER OF COMMERCE|1500
CHINESE-AMERICAN ELECTED OFFICIALS INC|2088
CITY OF LOS ALAMITOS|1000
CITY OF MONROVIA|500
CLAREMONT CHAMBER OF COMMERCE|2425
COALITION FOR RENEWABLE NATURAL GAS|30000
COALITION OF LABOR AGRICULTURE & BUSINESS OF SAN LUIS OBISPO COUNTY|1100
COALITION OF LABOR AGRICULTURE & BUSINESS OF SANTA BARBARA COUNTY|1100
COMPTON ENTERTAINMENT CHAMBER OF COMMERCE|750
CORONA CHAMBER OF COMMERCE|7019
COSTA MESA CHAMBER OF COMMERCE|850
COUNTY OF RIVERSIDE|5000
COVINA CHAMBER OF COMMERCE|525
CRENSHAW CHAMBER OF COMMERCE|1000
CUDAHY CHAMBER OF COMMERCE|1000
CULVER CITY CHAMBER OF COMMERCE|825
CYPRESS CHAMBER OF COMMERCE|800
DANA POINT CHAMBER OF COMMERCE|1205
DELANO DISTRICT CHAMBER OF COMMERCE|600
DESERT BUSINESS ASSOCIATION|1500
DESERT VALLEYS BUILDERS ASSOCIATION|3500
DOWNEY CHAMBER OF COMMERCE|1210
DUARTE CHAMBER OF COMMERCE|574
EASTVALE CHAMBER OF COMMERCE|1075
ECONOMIC DEVELOPMENT COALITION|4500
FILIPINO AMERICAN CHAMBER OF COMMERCE OF ORANGE COUNTY|1500
FOUNTAIN VALLEY CHAMBER OF COMMERCE|850
FULLERTON CHAMBER OF COMMERCE|2450
GARDEN GROVE CHAMBER OF COMMERCE|2700
GARDENA VALLEY CHAMBER OF COMMERCE|1600
GATEWAY CHAMBERS ALLIANCE INC|2375
GLENDORA CHAMBER OF COMMERCE|975
GREATER BOYLE HEIGHTS CHAMBER OF COMMERCE|650
GREATER CONEJO VALLEY CHAMBER OF COMMERCE|3525
GREATER FRESNO AREA CHAMBER OF COMMERCE|640
GREATER IRVINE CHAMBER OF COMMERCE|5500
GREATER LOS ANGELES AFRICAN AMERICAN CHAMBER OF COMMERCE|15000
GREATER MENNIFEE VALLEY CHAMBER OF COMMERCE|1300
GREATER RIVERSIDE CHAMBER OF COMMERCE|5270
GREATER SAN FERNANDO VALLEY CHAMBER OF COMMERCE|2400
HARBOR ASSOCIATION OF INDUSTRY & COMMERCE|5000
HARBOR TRUCKING ASSOCIATION|2500
HEMET SAN JACINTO ACTION GROUP|500
HEMET SAN JACINTO VALLEY CHAMBER OF COMMERCE|1404
HERMOSA BEACH CHAMBER OF COMMERCE|800
HOLLYWOOD CHAMBER OF COMMERCE|1800
HUNTINGTON BEACH CHAMBER OF COMMERCE|1025
IMPERIAL VALLEY ECONOMIC DEVELOPEMENT CORPORATION|7500
IMPERIAL VALLEY REGIONAL CHAMBER OF COMMERCE|1275
INDUSTRIAL COUNCIL CHAMBER OF COMMERCE|2880
INDUSTRY BUSINESS COUNCIL AND CHAMBER OF COMMERCE|1500
INGLEWOOD AIRPORT AREA CHAMBER OF COMMERCE|500
INLAND ACTION INC|5193
INLAND EMPIRE ECONOMIC PARTNERSHIP|17500
INTERNATIONAL ASSOCIATION OF LIONS CLUBS|2000
IRVINE CHAMBER OF COMMERCE|1500
IRWINDALE CHAMBER OF COMMERCE INC|8250
JURUPA VALLEY CHAMBER OF COMMERCE|1000
KERN COUNTY BLACK CHAMBER OF COMMERCE KCBCC|600
KERN COUNTY HISPANIC CHAMBER OF COMMERCE INCORPORATED|500
KERN COUNTY TAXPAYERS ASSOCIATION|5500
KERN ECONOMIC DEVELOPMENT CORPORATION|7500
KINGS COUNTY ECOMOMIC DEVELOPMENT CORP|2500
KIWANIS INTERNATIONAL INC|500"""


def sempra_page(page, no, s, kind, state):
    if state.get("kind") != kind:
        state.update(kind=kind, payee=None, held=None, tail=None, sum=0.0)
    legal = kind == "legal services"
    head = right = None      # where the account column ends; where the totals end
    fresh = False            # the line before opened a new payee
    for line in page.split("\n"):
        flat = re.sub(r"\s+", " ", line).strip()
        if re.match(r"(LEGAL FIRM NAME|PAID TO)\b", flat):
            m = re.search(r"NUMBER|ACCOUNT CHARGED|CHARGED", line)
            head = m.end() + 6 if m else 0
            continue
        if head is None or not flat or NOISE.match(flat):
            continue
        m = re.match(r"\s*([\d,]+)(?:\s+\| ?|\s{2,})([A-Z].*[A-Z])$", line)
        if m:                                                        # an amount, then the end of a name that filled two lines
            state["held"], state["tail"] = (money(m[1]), []), m[2]
            continue
        name, nums = split_row(line)
        if not nums:
            if state["held"]:
                # SoCalGas 2023 sets each name a hair below its numbers, so it comes out one line later
                if re.fullmatch(r"(GRAND )?TOTAL", name, re.I):
                    s.printed[kind] = state["held"][0]
                else:
                    s.add(kind, " ".join(filter(None, (name, state["tail"] and "| " + state["tail"]))), *state["held"], no)
                state["held"] = state["tail"] = None
            elif fresh:                                              # the second line of a long name
                row = s.rows.pop((kind, state["payee"], None, kind))
                state["payee"] += " " + name
                s.rows[kind, state["payee"], None, kind] = row
            else:
                s.odd.append(f"p{no} not read: {name[:80]}")
            fresh = False
            continue
        fresh, total, end = False, nums[-1][0], nums[-1][2]
        if len(nums) == 1 and not name and (right is None or abs(end - right) > 12 or no - 3 <= total <= no):
            continue                                                 # the page number
        if re.fullmatch(r"(GRAND )?TOTAL", name, re.I):
            s.printed[kind] = total
            continue
        right = end
        acct = nums[0][3].strip("*") if len(nums) > 1 and ACCOUNT.fullmatch(nums[0][3]) and nums[0][1] <= head else None
        parts = nums[1:-1] if acct else nums[:-1]
        if legal and s.util == "sdge" and not acct:                  # a payee's own total: a check, not a payment
            if name and not re.search(r"\bTOTAL$", name, re.I):
                s.odd.append(f"p{no} not read: {name} {[x[3] for x in nums]}")
            elif abs(state["sum"] - total) > 3:
                s.odd.append(f"p{no} {state['payee']}: lines add to {state['sum']:,.0f}, printed {total:,.0f}")
            continue
        if parts and abs(sum(x[0] for x in parts) - total) > 3:
            s.odd.append(f"p{no} {name or state['payee']} {acct}: the parts add to {sum(x[0] for x in parts):,.0f}, printed {total:,.0f}")
        if not name and not acct:
            state["held"] = (total, [])
            continue
        if name:
            state["payee"], state["sum"], fresh = name, 0.0, True
        state["sum"] += total
        s.add(kind, state["payee"], total, [acct] if acct else [], no)


CASE = re.compile(r"\b[AIRC]\.?\s?\d\d-\d\d-\d+|\b\d\d-\d\d-\d{3}\b")


def intervenors(page, no, s, state):
    kind = "intervenor compensation"
    lines = page.split("\n")
    head = next(x for x in lines if "INTERVENOR" in x and "PROCEEDING NAME" in x)
    # the second column starts where most lines without a name start
    starts = sorted(len(x) - len(x.lstrip()) for x in lines[lines.index(head) + 1:] if len(x) - len(x.lstrip()) > 15)
    edge = max(set(starts), key=starts.count) if starts else head.index("PROCEEDING NAME")
    row = None

    def flush():
        if row:
            name = re.sub(r"\s+", " ", " ".join(row[0])).strip()
            name = re.sub(r" Applica[a-z ]*(Company)?$", "", name)       # a name so long that the case's title runs into it
            s.add(kind, PARTY.get(name, name), row[1], row[2], no)

    for line in lines[lines.index(head) + 1:]:
        left, (name, nums) = line[:max(0, edge - 1)].strip(), split_row(line)
        if name == "TOTAL" or re.match(r"\s*TOTAL\s+\$", line):
            s.printed[kind] = nums[-1][0]
            left = ""
        elif left and nums and len(line) - len(line.lstrip()) < 15 and nums[-1][2] > 0.8 * max(map(len, lines)):
            flush()
            row = ([left], nums[-1][0], CASE.findall(line)[:1])
        elif left and row and not re.fullmatch(r"\d+", line.strip()):
            row[0].append(left)
    flush()


# ---- SCE --------------------------------------------------------------------------------------------------------

def sce_category(acct):
    """SCE prints one schedule for dues, donations, subscriptions and contributions, with a column per account."""
    return {"426.1": "donations", "426.4": "civic and political"}.get(acct, "dues and subscriptions")


def read_sce(pages, s):
    columns = defaultdict(float)
    for no, page in enumerate(pages, 1):
        top = " | ".join(headings(page))
        if "Required by the CPUC General Order" not in top:
            continue
        if "Dues, Donations, Subscriptions and Contributions" in top:
            sce_dues(page, no, s, columns)
        elif "Outside Attorneys and Legal Firms" in top:
            sce_legal(page, no, s)
    for a, v in s.printed.pop("columns", {}).items():
        if abs(columns[a] - v) > 40:
            s.odd.append(f"account {a}: lines add to {columns[a]:,.0f}, printed {v:,.0f}")


def sce_dues(page, no, s, columns):
    heads = held = None
    for line in page.split("\n"):
        if "Organization/Payee" in line:
            body = line.index("Organization/Payee") + 18
            heads = [(m[0], (m.start() + m.end()) / 2) for m in re.finditer(r"\d{3}(\.\d)?|Account|Total", line[body:].rjust(len(line)))]
            continue
        name, nums = split_row(re.sub(r"\b(Various|DECOM)\b", lambda m: " " * len(m[0]), line))
        if held and not name and len(nums) > 1:                      # a name too long for its cell stands on the line above
            name = held
        held = name if name and not nums else None
        if name.upper().startswith("MISC. LESS THAN"):
            s.loose[f"payees under $1,000 ({name})"] = nums[-1][0]
        if not heads or not nums or not name and len(nums) < 2 or NOISE.match(name):
            if heads and len(name) > 1 and not NOISE.match(name) and not re.match(r"Section|PUBLIC|Public", name) and held != name:
                s.odd.append(f"p{no} not read: {name[:80]}")
            continue
        if not name:
            s.hidden["dues, donations, subscriptions and contributions"][0] += 1
        *parts, total = nums
        got, misc = defaultdict(float), []
        for v, a, b, _ in parts:
            # a number sits under the heading nearest to it, and no two share one
            col = min((h for h in heads[:-1] if h[0] not in got), key=lambda h: abs(h[1] - (a + b) / 2))[0]
            if col == "Account":
                misc.append(v)
            else:
                got[col] += v
        if misc:                      # 'Miscellaneous' is another account's number (or 'Various', or nothing), then its amount
            got["other"] = misc[-1]
        if abs(sum(got.values()) - total[0]) > 3:
            s.odd.append(f"p{no} {name}: {dict(got)} is not {total[0]:,.0f}")
            got = {"?": total[0]}
        if re.fullmatch(r"(Grand )?Total\*?", name):
            s.printed["dues, donations, subscriptions and contributions"], s.printed["columns"] = total[0], dict(got)
            continue
        cats = defaultdict(lambda: [0.0, []])
        for a, v in got.items():
            columns[a] += v
            if not name:
                s.hidden["dues, donations, subscriptions and contributions"][1] += v
                continue
            c = cats[sce_category(a)]
            c[0] += v
            c[1].append(a)
        for c, (v, accts) in cats.items():
            v = total[0] if len(cats) == 1 else v                    # the printed total, not the sum of rounded parts
            if name.upper().startswith("MISC. LESS THAN"):
                s.blank["dues, donations, subscriptions and contributions"][0] += 1
                s.blank["dues, donations, subscriptions and contributions"][1] += v
                continue
            s.add("dues, donations, subscriptions and contributions", name, v, accts, no, cat=c)


def sce_legal(page, no, s):
    heads = None
    for line in page.split("\n"):
        flat = re.sub(r"\s+", " ", line).strip()
        if re.match(r"(Total )?Payments\b.*Account", flat) or re.match(r"PAYEE Payments", flat):
            heads = [(m[0], (m.start() + m.end()) / 2) for m in re.finditer(r"Payments|\d{3}|Account|Amount", line)]
            continue
        name, nums = split_row(line)
        if not heads or not name or not nums:
            if heads and name and not re.match(r"Section|PUBLIC$", name, re.I) and set(name) - set("$ "):
                s.odd.append(f"p{no} not read: {name[:80]}")
            continue
        if re.fullmatch("SCE TOTAL", name):
            s.printed["legal services"] = nums[0][0]
            continue
        accts, money_ = [], 0.0
        for v, a, b, w in nums[1:]:
            col = min(heads, key=lambda h: abs(h[1] - (a + b) / 2))[0]
            if col == "Account" and re.fullmatch(r"\d{3,4}", w):
                accts.append(w)
            else:
                money_ += v
                accts += [col] if re.fullmatch(r"\d{3}", col) else []
        if abs(money_ - nums[0][0]) > 3:
            s.odd.append(f"p{no} {name}: the parts add to {money_:,.0f}, printed {nums[0][0]:,.0f}")
        s.add("legal services", name, nums[0][0], accts, no)


# ---- AB 1167 vendor lists ----------------------------------------------------------------------------------------

# SCE prints these in tall cells that no line-by-line reading can follow. Taken by eye from Section 10 of the 2025 report;
# each figure must still be on the page, or none is used.
SCE_1167 = {"Nakatomi & Associates Inc.": [107250], "Barrios & Associates LLC": [75000], "Business Wire": [30691],
            "IW Group": [83347, 10414237, 394588, 3001470, 224530], "Showreel (DBA Shotglass)": [1054, 1018234]}


def read_1167(pages, s):
    kind = "AB 1167 vendor"
    for no, page in enumerate(pages, 1):
        if re.search(r"Vendor Name\s+Above-the-line costs", page):
            for line in page.split("\n"):
                m = re.match(r"\s*(\S.*?)\s{2,}\$\s*([\d,]+\.\d\d)\s+(\S.*)", line)
                if m:
                    s.add(kind, m[1], money(m[2]), [], no)
        elif "Annual Statement of Certain Vendor Costs Required by AB 1167" in page and "Ratepayer Account Costs" in page:
            want = [f"${v:,}" for vs in SCE_1167.values() for v in vs]
            if all(w in page for w in want) and len(re.findall(r"\$[\d,]{5,}", page)) == len(want):
                for name, vs in SCE_1167.items():
                    for v in vs:
                        s.add(kind, name, v, [], no)
            else:
                s.odd.append(f"p{no} the AB 1167 vendor list changed: not read")


# ---- executives ---------------------------------------------------------------------------------------------------

DOLLARS = r"-?\$?\s*[\d,]{5,}"


# PG&E's 2020 officer pages are pictures with no text behind them. The proxy-listed officers, taken by eye from page 216 of the file.
PGE_2020 = """Smith|William|Interim CEO and President, PG&E Corporation|755,682
Lewis|Michael|Interim President, Pacific Gas and Electric Company|552,083
Foster|Christopher|VP and Interim Chief Financial Officer|336,989
Thomason|David|VP, Controller, Utility CFO|339,479
Simon|John|EVP, Gen Cnsl & Chf Ethics & Compl Ofr|721,067
Welsch|James|SVP & Chief Nuclear Officer|572,250
Johnson|William|CEO and President, PG&E Corporation|1,250,000
Vesey|Andrew|CEO and President, Pacific Gas and Electric Company|587,302
Wells|Jason|EVP & Chief Financial Officer|490,565
Loduca|Janet|SVP and Gen Counsel|376,602"""


# listed by SDG&E and SoCalGas under the heading 'Sempra Corporate': officers of the parent company, not of the utility
SEMPRA = {"Arriola", "Bilicic", "Bird", "Day", "Householder", "Martin", "Mihalik", "Sagara", "Sedgwick", "Wall", "Winn"}


def read_people(pages, s):
    """[(last, first, title, note)]: only the people the report names in its executive compensation summary."""
    out = {}
    if s.util == "pge" and s.year == 2020 and len(pages) > 215 and len(pages[215].strip()) < 40:
        for r in PGE_2020.split("\n"):
            last, first, title, pay = r.split("|")
            out[last, first] = (title, f"2020 base salary ${pay}; proxy-listed officer", 216)
    for no, page in enumerate(pages, 1):
        head = " ".join(headings(page, 12))
        if s.util == "pge" and "Officers Name" in page and "COMPENSATION OPPORTUNITY" in page:
            body = re.split(r"Officers Named? in Publicly Disclosed Proxy Statement", page)[-1].split("Other Officers of Pacific")[0]
            for line in body.split("\n"):
                m = re.match(r"\s*([A-Z][\w'-]+)\s+([A-Z]\w+(?: [A-Z]\.)?)\s{2,}(\D+?)\s*\$([\d,]+)\s", line)
                if m:
                    # the 2022 report prints the first name of its Chief Risk Officer twice
                    last = "Singh" if m[1] == m[2] == "Sumeet" else m[1]
                    out[last, m[2]] = (m[3], f"{s.year} base salary ${m[4]}; proxy-listed officer", no)
        elif s.util == "sce" and "Summary of" in head and "Compensation" in head and re.search(r"Salary\s+\(\$\)", page):
            for line in page.split("\n"):
                m = re.match(r"\s*([A-Z][\w.'-]+(?: [A-Z][\w.'-]*)+)\s{2,}([A-Z]\D+?)\s{2,}\$?\s*([\d,]{5,})\s.*?([\d,]{7,})\s*$", line)
                if m and not re.search("Confidential", m[1]):
                    first, last = m[1].rsplit(" ", 1)
                    out[last, first] = (m[2], f"{s.year} total compensation ${m[4]}", no)
        elif s.util in ("sdge", "socalgas") and "SUMMARY OF COMPENSATION" in head:
            for line in page.split("\n"):
                line = re.sub(r"\$", " ", line)
                m = re.match(r"\s*([A-Z][A-Za-z'-]+) ?, ?([A-Z][a-z]+(?: [A-Z]\b)?)(?:\(\d\))?(\s+\D*?)\s+((?:[\d,]{5,}|-)\s.*)$", line)
                if not m:
                    continue
                nums = re.findall(r"\d[\d,]{6,}", m[4])
                title = re.split(r"\s{2,}", m[3].strip())[-1]        # SoCalGas gives a short title, then the full one
                share = re.search(r"(\d+(?:\.\d+)?)%\s+(\d+(?:\.\d+)?)%\s+(\d+(?:\.\d+)?)%\s*$", m[4])
                note = f"{s.year} total compensation ${nums[-1]}"
                if share:
                    note += f"; {float(share[1 if s.util == 'sdge' else 2]):g}% allocated to this utility"
                if m[1] in SEMPRA:
                    title = "Sempra (parent): " + (title or "executive")
                out[m[1], m[2]] = (title, note, no)
    return [(last, first, *v) for (last, first), v in out.items()]


# ---- staging ------------------------------------------------------------------------------------------------------

READ = {"pge": read_pge, "sce": read_sce, "sdge": read_sempra, "socalgas": read_sempra}


def read_report(pages, util, year):
    s = Sheet(util, year)
    READ[util](pages, s)
    if year >= 2025:
        read_1167(pages, s)
    return s


ORG_WORD = re.compile(r"\b(LAW|LLP|LLC|INC|PC|PLC|PLLC|LP|LTD|APC|ALC|CORP|CORPORATION|COMPANY|CO|OFFICES?|FIRM|GROUP|ASSOCIATES|ATTORNEYS?|LEGAL|"
                      r"MEDIATIONS?|PARTNERS|SERVICES|CENTER|NETWORK|COALITION|COUNCIL|ALLIANCE|INSTITUTE|FOUNDATION|FUND|FEDERATION|CLUB|MATTERS|DBA|ESQ|"
                      r"ARBITRATION|CONSUMERS?|ADVOCATES|DAY|COURT|UNIVERSITY|CPUC|UCAN|TURN|CSC|JAMS|DISPUTE|RESOLUTIONS?|KLINEDINST|GLOBAL|JENNER)\b|&|\bAND\b|\d",
                      re.I)
FIRST_NAMES = set("""AARON ADAM ALAN ALLEN AMANDA ANDREW ANNE ANTHONY BARBARA BRUCE CARL CHARLES CHRISTOPHER DANIEL DAVID DEBORAH DONALD EDWARD
ELIZABETH ERIC FRANK FRED GARY GEORGE GREGORY HENRY JACK JAMES JAN JANET JEFF JEFFREY JENNIFER JOEL JOHN JON JONATHAN JOSEPH KAREN KATHERINE KENNETH KEVIN LAURA
LINDA LINDSEY LISA MARIA MARK MARTHA MARTIN MARY MATTHEW MICHAEL MICHELLE NANCY NORMAN PATRICIA PATRICK PAUL PETER PHILIP RALPH RICHARD ROBERT ROGER RONALD
SAMUEL SANDRA SARA SARAH SCOTT SEAN STEPHEN STEVEN SUSAN THOMAS TIMOTHY WALTER WILLIAM L. LOUISE ISSAM LORRAINE MARTINA""".split())


def as_person(name):
    """'ROBERT J. SAMUELS' -> ('SAMUELS', 'ROBERT J.'). Only a plain full name that starts with a common first name."""
    name = re.sub(r"[ ,]+(\(RET\.?\)|M\.?D\.?)$", "", name, flags=re.I)
    words = name.replace(",", " ").split()
    if ORG_WORD.search(name) or not 2 <= len(words) <= 4 or words[0].upper() not in FIRST_NAMES:
        return None
    tail = words.pop() if words[-1].upper().strip(".") in ("JR", "SR", "II", "III") else ""
    if len(words) < 2:
        return None
    k = -2 if len(words) > 2 and words[-2].upper() in ("DEL", "DE", "VAN", "VON", "LA") else -1
    return " ".join([*words[k:], tail]).strip(), " ".join(words[:k])


# SDG&E's 2023 list gives five local governments by bare name; its 2022 list has the same parties, in the same case, in full.
PARTY = {"MENDOCINO": "COUNTY OF MENDOCINO", "NAPA": "COUNTY OF NAPA", "NAPA COUNTY": "COUNTY OF NAPA", "NEVADA": "COUNTY OF NEVADA",
         "SANTA ROSA": "CITY OF SANTA ROSA", "SONOMA": "COUNTY OF SONOMA"}


def as_agency(name):
    m = re.fullmatch(r"(CITY|COUNTY|TOWN) OF ([A-Z][A-Z .'-]{2,24})", name.upper())
    if m and not re.search(r"\b(CHAMBER|FOUNDATION|POLICE|FIRE|HOPE|LIBRARY|EDUCATION|OFFICE|DEPARTMENT|ANGELS|SCHOOL|REFUGE|YOUTH)\b", m[2]):
        return f"{m[1].title()} of {m[2].title()}"
    return None


NOTE = {"foundation donations": "paid by PG&E Corporation's foundation, not by the utility",
        "AB 1167 vendor": "cost in ratepayer accounts; overlaps other schedules"}


def ties(s, people, url):
    """Rows of the ties table for one report."""
    name, ca = UTILITY[s.util], "CA"
    out = []
    for (sched, payee, src, cat), r in s.rows.items():
        if round(r["amount"], 2) == 0:
            continue
        accts = r["accounts"]
        case = cat == "intervenor compensation"
        note = f"{s.year} payments, GO 77-M"
        if sched in NOTE:
            note = f"{s.year}: " + NOTE[sched]
        elif accts and not case:
            note += "; account " + ", ".join(accts[:4]) + (" and more" if len(accts) > 4 else "")
        elif case:
            note += "; for work in CPUC cases"
        if r["amount"] < 0:
            note += "; a net refund"
        who = as_person(payee) if cat in ("legal services", "intervenor compensation") else None
        body = None if who else as_agency(payee)
        out.append((src or name, "org", None, None if src else CITY[s.util], ca, None,
                    who[0] if who else body or payee, "person" if who else "agency" if body else "org", who[1] if who else None, None, None, None,
                    "paid", round(r["amount"], 2), date(s.year, 12, 31), "Utility: " + cat, note[:89],
                    f"GO 77-M {s.util} {s.year} p.{r['page']}", url, r["n"]))
    for last, first, title, note, no in people:
        out.append((last, "person", first, None, None, None, name, "org", None, CITY[s.util], ca, None,
                    "officer", None, date(s.year, 12, 31), title, note[:89], f"GO 77-M {s.util} {s.year} p.{no}", url, 1))
    return out


COLUMNS = ("src TEXT, src_kind TEXT, src_first TEXT, src_city TEXT, src_state TEXT, src_id TEXT, dst TEXT, dst_kind TEXT, dst_first TEXT, "
           "dst_city TEXT, dst_state TEXT, dst_id TEXT, type TEXT, amount DOUBLE, date DATE, category TEXT, note TEXT, filing TEXT, url TEXT, n INTEGER")


def stage(raw, out):
    listing = json.load(open(os.path.join(raw, "files.json")))
    rows, checks, lines = [], [], 0
    for name, f in sorted(listing.items(), key=lambda x: (x[1]["utility"], x[1]["year"])):
        util, year = f["utility"], f["year"]
        pages = pdf_pages(os.path.join(raw, name))
        if not re.search(rf"YEAR ENDED DECEMBER 31, {year}", " ".join(pages), re.I):
            raise SystemExit(f"{name}: this is not the report for {year}")
        s = read_report(pages, util, year)
        people = read_people(pages, s)
        for no, words in blacked_out(os.path.join(raw, name), {p[4] for p in people} | {r["page"] for r in s.rows.values()}).items():
            if words:
                kept = [p for p in people if p[4] != no or not any(p[0] in w for w in words)]
                s.odd.append(f"p{no}: {len(words)} words under black boxes; {len(people) - len(kept)} names left out")
                people = kept
        rows += ties(s, people, f["url"].split("?")[0])
        lines += sum(r["n"] for r in s.rows.values()) + len(people)
        scheds = sorted(({k[0] for k in s.rows} | set(s.printed)) - {"columns"})
        for k in scheds:
            got, want = s.total(k), s.printed.get(k)
            checks.append(dict(utility=util, year=year, schedule=k, payees=len({x[1] for x in s.rows if x[0] == k}), lines=sum(
                r["n"] for x, r in s.rows.items() if x[0] == k), sum=round(got, 2), printed=want,
                difference=None if want is None else round(got - want, 2), unnamed_lines=s.blank[k][0], unnamed_sum=s.blank[k][1], redacted_lines=s.hidden[k][0], redacted_sum=s.hidden[k][1]))
            log(f"{util} {year} {k}: {checks[-1]['payees']} payees, {got:,.2f}; printed {'none' if want is None else f'{want:,.2f}'}")
        for k, v in s.loose.items():
            checks.append(dict(utility=util, year=year, schedule=k, sum=None, printed=v))
        for o in s.odd:
            log("   ?", o)
        checks.append(dict(utility=util, year=year, schedule="executives", payees=len(people), odd=s.odd))
        log(f"{util} {year} executives named: {len(people)}")
    with open(os.path.join(raw, "checks.json"), "w") as f:
        json.dump(checks, f, indent=1)
    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)
    con.execute("SET threads=1")
    con.execute("SET memory_limit='1GB'")
    con.execute(f"CREATE TABLE ties ({COLUMNS})")
    con.executemany(f"INSERT INTO ties VALUES ({','.join('?' * 20)})", rows)
    con.execute("CREATE TABLE stage_meta (source TEXT, staged_at TIMESTAMP, rows_in BIGINT, rows_out BIGINT, as_of TEXT)")
    con.execute("INSERT INTO stage_meta VALUES ('cpuc:go77m', now()::TIMESTAMP, ?, ?, ?)",
                [lines, len(rows), f"calendar years {FIRST_YEAR}-{max(f['year'] for f in listing.values())}"])
    con.close()
    log(f"{len(rows):,} ties from {lines:,} lines")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("raw")
    f.add_argument("--force", action="store_true", help="fetch reports already on disk again")
    p = sub.add_parser("stage")
    p.add_argument("raw")
    p.add_argument("out")
    a = ap.parse_args(argv)
    if a.cmd == "fetch":
        sys.exit(0 if fetch(a.raw, a.force) else 1)
    stage(a.raw, a.out)


if __name__ == "__main__":
    main()
