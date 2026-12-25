"""CalPERS Investment Committee papers: placement agents, and what the private funds cost. Fetched and staged into one database.

    python -m influence.stage_pensions fetch RAW_DIR
    python -m influence.stage_pensions stage RAW_DIR pensions.duckdb

Source (official, no key): the PDFs of two items in the committee's agendas on www.calpers.ca.gov
  agents  "Disclosure of Placement Agent Fees and Material Violations": one form per firm and fund that was offered to CalPERS.
          Nearly every "placement agent" is an employee of the firm itself (California makes them register as lobbyists), and the
          dollar figure is the part of a salary the firm puts down to CalPERS. That is no fee, so it is never loaded as one.
  fees    "Report on Alternative Investments (AB 2833) Fee Disclosure", every November: one line per private fund.
The site keeps the agendas since March 2023 and answers 403 for older ones; the older archive is on another host.

What the amounts are (table ties):
  Fund fees and costs   columns 13 + 14: CalPERS's share of management fees (net of offsets) and costs of the fund in the year.
                        The fund pays them out of money CalPERS put in; CalPERS seldom pays a manager directly. Column 10 is the
                        same money under an older law, so it must not be added.
  Carried interest      column 16: CalPERS's share of the profit paid to the manager. Below zero when the manager gave some back.
  Column 15 (fees that portfolio companies pay the manager) is not money from CalPERS and is only printed in the log.
Private equity, private debt and real assets are for the year to March 31, the rest for the year to June 30.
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
from datetime import datetime

import duckdb

UA = "Mozilla/5.0 (compatible; data-refresh)"
HOST = "https://www.calpers.ca.gov"
LISTING = HOST + "/about/board/board-meetings"
# Two agendas that still open but have dropped off the listing page.
UNLISTED = ["invest-202303", "invest-202306"]
WANT = [("agents", r"placement agent"), ("fees", r"AB 2833|7514\.7|alternative investment")]


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---- download ---------------------------------------------------------------------------------------------------

def curl(url, dest):
    """One polite request; the old file stays if this one fails."""
    part = dest + ".part"
    r = subprocess.run(["curl", "-sSf", "--retry", "3", "--retry-delay", "10", "--max-time", "300", "--max-filesize", str(60 * 10 ** 6),
                        "-A", UA, "-w", "%{http_code}", "-o", part, url], capture_output=True, text=True)
    time.sleep(1.5)
    if r.returncode or not r.stdout.endswith("200"):
        log("FAILED", url, r.stdout[-3:], r.stderr.strip()[:200])
        if os.path.exists(part):
            os.remove(part)
        return False
    os.replace(part, dest)
    return True


def links(page):
    """[(address, words)] of every link on a page, in order."""
    return [(html.unescape(m[1]), re.sub(r"(<[^>]+>|\s)+", " ", html.unescape(m[2])).strip())
            for m in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', page, re.S)]


def wanted(page, meeting):
    """The papers of the two agenda items we read: [{kind, meeting, item, att, url, title}]."""
    papers = {}
    for url, words in links(page):
        # item04e-00-a, item04e-00-a-0, item05e-00-a-mar16, and in June 2025 item04e and item04e-01
        m = re.search(r"/documents/[\w-]+?-item(\w+?)(?:-(\d\d))?(?:-a(?:-\w+)?)?/download", url)
        if m:
            p = papers.setdefault((m[1], m[2] or "00"), [url, words])
            if len(words) > len(p[1]):          # a title is sometimes split over two links
                p[1] = words
    out = []
    for (item, att), (url, words) in papers.items():
        title = papers.get((item, "00"), ["", ""])[1]
        for kind, pat in WANT:
            if re.search(pat, title, re.I):
                out.append(dict(kind=kind, meeting=meeting, item=item, att=att, url=url, title=words))
                break
    return out


def fetch(raw):
    os.makedirs(raw, exist_ok=True)
    path = os.path.join(raw, "files.json")
    got = json.load(open(path)) if os.path.exists(path) else {}
    listing = os.path.join(raw, "listing.html")
    ok = curl(LISTING, listing)
    if not os.path.exists(listing):
        return False
    names = {m[1] for u, _ in links(open(listing).read()) if (m := re.search(r"board-meetings/(invest-\d{6}(?:-\d+)?)$", u))}
    for name in sorted(names | set(UNLISTED)):
        page = os.path.join(raw, name + ".html")
        ok &= curl(f"{LISTING}/{name}", page)
        if not os.path.exists(page):
            continue
        for p in wanted(open(page).read(), name[7:13]):
            f = f"{name[7:]}-{p['item']}-{p['att']}.pdf"
            dest = os.path.join(raw, f)
            if not os.path.exists(dest) and not curl(p["url"], dest):
                ok = False
                continue
            got[f] = {**got.get(f, {"fetched": time.strftime("%Y-%m-%d")}), **p}
        log(name, sum(g["meeting"] == name[7:13] for g in got.values()), "papers")
    with open(path, "w") as f:
        json.dump(got, f, indent=1)
    return ok


# ---- the yearly fee table ---------------------------------------------------------------------------------------

def money(s):
    """'1,234' -> 1234.0, '(1,234)' -> -1234.0, '-' or nothing -> None."""
    m = re.fullmatch(r"(\()?\$?(-?[\d,]*\d(?:\.\d+)?)\)?", (s or "").replace(" ", ""))
    return (-1 if m[1] else 1) * float(m[2].replace(",", "")) if m else None


def words(pdf):
    """{page: [(left, top, right, middle height, word)]} as pdftotext places them."""
    r = subprocess.run(["pdftotext", "-tsv", pdf, "-"], capture_output=True, text=True, check=True)
    pages = defaultdict(list)
    for line in r.stdout.splitlines()[1:]:
        f = line.split("\t")
        if f[0] == "5":
            x, y, w, h = map(float, f[6:10])
            pages[int(f[1])].append((x, y, x + w, y + h / 2, f[11]))
    return pages


FIRST_LINE = ["AIV name", "Address", "Vintage year", "Capital", "Cash", "Cash", "Cash distributions", "Cash profit", "Investment",
              "Management", "Net IRR", "Gross IRR", "Fees and", "Fees and", "Fees and", "Carried interest"]


def edges(ws):
    """The 17 column edges of one page, and where its header ends. Each of the 16 headings stands in the middle of its column,
    so the left edge of the table gives all the others; the left edge is moved until no word crosses an edge."""
    ordered = sorted(ws, key=lambda w: (round(w[3]), w[0]))
    mid = {int(b[4]): (a[0] + b[2]) / 2 for a, b in zip(ordered, ordered[1:]) if a[4] == "Column" and b[4].isdigit()}
    top = next((w for w in ws if w[4] == "AIV" and any(v[4] == "name" and abs(v[3] - w[3]) < 1 and 0 < v[0] - w[2] < 8 for v in ws)),
               None) or next(w for w in ws if w[4] == "Requirements")
    if len(mid) != 16:                   # one page of 2025 has no 'Column 1 ... Column 16' line
        line, mid = sorted((w for w in ws if abs(w[3] - top[3]) < 4), key=lambda w: w[0]), {}
        i = 0
        for n, label in enumerate(FIRST_LINE, 1):
            k = len(label.split())
            while i < len(line) and " ".join(w[4] for w in line[i:i + k]) != label:
                i += 1
            if i < len(line):
                mid[n] = (line[i][0] + line[i + k - 1][2]) / 2
                i += k
        if len(mid) != 16:
            raise ValueError("no column headings")
    body = [w for w in ws if w[3] > top[3] + 1]
    names = min(w[0] for w in body)
    best = []
    for step in range(-60, 61):
        e = [names - 1 + step / 4]
        for n in range(1, 17):
            e.append(2 * mid[n] - e[-1])
        cross = sum(w[0] + 0.7 < x < w[2] - 0.7 for w in body for x in e[2:])
        if e == sorted(e):
            best.append((cross, e))
    low = min(c for c, _ in best)
    good = [e for c, e in best if c == low]
    return good[len(good) // 2], low


def fee_rows(ws):
    """The rows of one page: [{1: name, 2: site, 3: vintage, ... 16: carried interest}], texts as printed.
    Long names run over two or three lines, and the figures beside them stand at the top, the middle or the bottom. Each cell
    goes to the nearest line of a name; then the lines are joined into rows so that every row has one commitment (column 4), no
    column holds two figures, and few figures hang between two rows. A row without a name is a printed total."""
    e, _ = edges(ws)
    head = max(w[3] for w in ws if w[4] in ("($)", "Requirements", "§"))
    cells = [(max(1, sum((w[0] + w[2]) / 2 > v for v in e[:16])), w) for w in ws if w[3] > head + 1]
    ys = []
    for y in sorted(w[3] for c, w in cells if c == 1):
        if not ys or y - ys[-1] > 2:
            ys.append(y)
    lines, total = [[] for _ in ys], []
    for c, w in cells:
        if w[3] > ys[-1] + 4.6:
            total.append((c, w))
        else:
            lines[min(range(len(ys)), key=lambda i: abs(ys[i] - w[3]))].append((c, w))

    def cost(i, j):
        """How badly lines i to j-1 make one row."""
        some = [cw for ln in lines[i:j] for cw in ln]
        spots = defaultdict(set)
        for c, w in some:
            if c > 2 or c == 2 and re.match("http|www", w[4]):
                spots[c].add(round(w[3]))
        out = sum(10 * (max(v) - min(v) > 2) for v in spots.values()) + 10 * (4 not in spots) + (j - i - 1)
        return out + sum(max(0, ys[i] - w[3] - 1.8) + max(0, w[3] - ys[j - 1] - 1.8) for _, w in some)

    best = [(0, 0)]
    for j in range(1, len(ys) + 1):
        best.append(min((best[i][0] + cost(i, j), i) for i in range(max(0, j - 3), j)))
    rows, j = [], len(ys)
    while j:
        i = best[j][1]
        rows.append([cw for ln in lines[i:j] for cw in ln])
        j = i
    rows = rows[::-1] + ([total] if total else [])
    out = []
    for r in rows:
        cols = defaultdict(list)
        for c, w in r:
            cols[c].append(w)
        out.append({c: " ".join(w[4] for w in sorted(v, key=lambda w: (round(w[3] / 3), w[0]))) for c, v in cols.items()})
    return out


def fee_table(pdf):
    out, kind = [], None
    for page, ws in sorted(words(pdf).items()):
        text = " ".join(w[4] for w in sorted(ws, key=lambda w: (round(w[3]), w[0])))
        kind = re.search(r"Disclosure - ([A-Z][A-Za-z ]+?) (?=For the|Agenda)", text)
        for r in fee_rows(ws):
            out.append(dict(page=page, kind=kind and kind[1], cells=r))
    return out


# ---- the placement agent reports --------------------------------------------------------------------------------

LABELS = [("firm", "Firm Name"), ("asset", "Asset Class"), ("fund", "Fund*"), ("agent", "Placement Agent / Firm**"),
          ("employment", "Placement Agent Employment"), ("registered", "Registered with U.S. or non-U.S. financial regulatory authority**"),
          ("lobbyist", "Registered Lobbyist(s)**"), ("pay", "Estimated Placement Agent Compensation**"),
          ("gifts", "Disclosed Campaign Gifts and Contributions**"), ("notes", "Notes"), ("kind", "Transaction Type")]


def lines_of(ws):
    """Words -> [(middle height, text)], one per printed line."""
    out = []
    for w in sorted(ws, key=lambda w: w[3]):
        if out and w[3] - out[-1][0] < 3:
            out[-1][1].append(w)
        else:
            out.append((w[3], [w]))
    return [(y, " ".join(w[4] for w in sorted(v))) for y, v in out]


def form(ws):
    """One page of a report -> {field: text}. Each label stands at the middle height of its own answer, so the answer's lines are
    cut into as many blocks as there are labels, with the middles as close as they can be."""
    top = max((w[3] for w in ws if w[4] == "ENDING:"), default=0) + 3
    end = min((w[3] for w in ws if w[4].startswith(("*Fund", "**This")) and w[3] > top), default=10 ** 6) - 3
    ws = [w for w in ws if top < w[3] < end]
    split = min((w[0] for w in ws if w[0] > 170), default=180) - 1
    left, right = lines_of([w for w in ws if w[0] < split]), lines_of([w for w in ws if w[0] >= split])
    labels, i = [], 0
    for key, words_ in LABELS:
        want = words_.split()
        for j in range(i, len(left)):
            k, got = j, []
            while k < len(left) and len(got) < len(want):
                got += left[k][1].replace("Gifts &", "Gifts and").replace("RegFirm", "Firm").split()
                k += 1
            if got == want:
                labels.append((key, (left[j][0] + left[k - 1][0]) / 2))
                i = k
                break
    if labels and labels[0][0] != "firm":         # a page that goes on with a long answer: its first lines have no label
        labels.insert(0, ("more", None))
    n, m = len(right), len(labels)
    if not m:
        return {}

    def miss(i, j, middle):
        return 0 if middle is None else abs((right[i][0] + right[j - 1][0]) / 2 - middle) if j > i else 15

    best = [[(0 if not i else 10 ** 9, 0) for i in range(n + 1)]] + [[(10 ** 9, 0)] * (n + 1) for _ in range(m)]
    for k in range(1, m + 1):
        for j in range(n + 1):
            best[k][j] = min((best[k - 1][i][0] + miss(i, j, labels[k - 1][1]), i)
                             for i in range(j + 1))
    out, j = {}, n
    for k in range(m, 0, -1):
        i = best[k][j][1]
        out[labels[k - 1][0]] = ("\n" if labels[k - 1][0] == "agent" else " ").join(t for _, t in right[i:j])
        j = i
    out["fit"] = best[m][n][0] / m
    return out


def agent_forms(pdf):
    """Every disclosure in one report; a page without a firm name goes on with the one before it."""
    out = []
    for page, ws in sorted(words(pdf).items()):
        text = " ".join(w[4] for w in sorted(ws, key=lambda w: (round(w[3]), w[0])))
        f = form(ws)
        f["period"] = (m := re.search(r"PERIOD ENDING: (\w+ \d+, \d{4})", text)) and m[1]
        if "firm" in f:
            out.append({**f, "page": page})
            last = [k for k, _ in LABELS if k in f][-1]
        elif out and "fund" not in f:
            for k, v in f.items():
                if k in dict(LABELS) or k == "more":
                    k = last if k == "more" else k
                    out[-1][k] = (out[-1].get(k, "") + " " + v).strip()
            last = ([k for k, _ in LABELS if k in f] or [last])[-1]
        elif f.get("fit"):
            raise ValueError(f"{pdf} page {page}: no firm name")
    return out


# ---- who is who -------------------------------------------------------------------------------------------------

# The operating name behind the several legal entities one manager files under. What is not here keeps its filed name.
FILED = [(r"^Accel-", "Accel-KKR"), (r"Andreessen Horowitz", "Andreessen Horowitz"), (r"^Apollo ", "Apollo Management Holdings, L.P."),
         (r"^B Capital", "B Capital Group Management, LP"), (r"^Bain Capital", "Bain Capital, LP"), (r"^BPEA ", "EQT"),
         (r"^Black[Rr]ock", "BlackRock Financial Management, Inc."), (r"^Bridgepoint", "Bridgepoint"),
         (r"^Brookfield|^Golden Maple Infrastructure", "Brookfield"), (r"^Carlyle", "Carlyle Investment Management, L.L.C."),
         (r"^Cerberus", "Cerberus Capital Management, L.P."), (r"^CVC", "CVC Capital Partners"), (r"^Fortress", "Fortress Investment Group LLC"),
         (r"^General Atlantic", "General Atlantic Service Company, L.P."), (r"^Goldman", "Goldman Sachs & Co. LLC"),
         (r"^Hellman", "Hellman & Friedman LLC"), (r"^J\.?P\.? ?Morgan", "J.P. Morgan Investment Management Inc."),
         (r"^Kohlberg Kravis", "Kohlberg Kravis Roberts & Co. L.P."), (r"^Lone Star", "Lone Star Real Estate Partners VII, L.P."),
         (r"^Niobrara", "Niobrara Capital Partners LP"), (r"^Oak Hill Adv", "Oak Hill Advisors, L.P."), (r"^Permira", "Permira"),
         (r"^Real Estate Technology", "Real Estate Technology Ventures"), (r"^Roark", "Roark Capital Management, LLC"),
         (r"^Thrive", "Thrive Capital Management, LLC"), (r"^Transformation", "Transformation Capital Partners, L.P."),
         (r"^Veritas", "Veritas Capital Fund Management, L.L.C."), (r"^Wellington", "Wellington Management Company LLP")]


def filed_firm(name):
    for pat, firm in FILED:
        if re.search(pat, name):
            return firm
    return re.sub(r"\s*\([^)]*\)\s*$", "", name).strip()


# Column 2 of the fee table is "the website of the General Partner or external manager": site -> manager. A name that also files
# a placement form is written as there. A site whose owner is not plain from its address or its funds is left out on purpose.
SITES = {k: v for v, ks in {
    "57 Stars": "57stars.net", "Andreessen Horowitz": "a16z.com", "Accel-KKR": "accel-kkr.com", "Acrew Capital": "acrewcapital.com",
    "Advent International": "adventinternational.com", "Apollo Management Holdings, L.P.": "agm.com", "Alinda": "alinda.com",
    "AlpInvest": "alpinvest.com", "Altaris": "altariscap.com", "American Industrial Partners": "americanindustrial.com",
    "Antares": "antares.com", "ARA": "ara-group.com", "Ardian": "ardian.com", "Ares Management": "aresmgmt.com",
    "Arlington Capital Partners": "arlingtoncap.com", "Arrowstreet Capital": "arrowstreetcapital.com",
    "Arsenal Capital Partners": "arsenalcapital.com", "Asia Alternatives": "asiaalt.com", "B Capital Group Management, LP": "b.capital",
    "Bain Capital, LP": "baincapital.com baincapitalcredit.com baincapitalspecialsituations.com",
    "Balderton Capital": "balderton.com", "Base10 Partners": "base10.vc", "Basis Set": "basisset.com",
    "BentallGreenOak": "bentallgreenoak.com", "Berkshire Partners": "berkshirepartners.com", "Birch Hill Equity Partners": "birchhillequity.com",
    "Blackstone": "blackstone.com", "Blue Owl": "blueowl.com", "BOND": "bondcap.com", "Bridgepoint": "bridgepoint.eu",
    "Brookfield": "brookfield.com", "BRV": "brv.com brvcap.com", "Butterfly Equity": "butterflyequity.com",
    "Bessemer Venture Partners": "bvp.com", "Campbell Global": "campbellglobal.com", "Canaan": "canaan.com",
    "Canyon Partners": "canyonpartners.com", "CapVest": "capvest.co capvest.com", "Carlyle Investment Management, L.L.C.": "carlyle.com",
    "CDH": "cdhfund.com", "Clayton, Dubilier & Rice": "cdr-inc.com", "Cedar Street Partners": "cedarst.com",
    "CenterPoint Properties": "centerpoint.com", "Central Valley Fund": "centralvalleyfund.com",
    "Cerberus Capital Management, L.P.": "cerberus.com cerberuscapital.com", "ChrysCapital": "chryscapital.com", "CIM Group": "cimgroup.com",
    "Copenhagen Infrastructure Partners": "cip.com", "Citation Capital Management, LLC": "citation.capital",
    "Clearlake Capital": "clearlakecapital.com", "Coalesce Capital": "coalescecap.com", "Coefficient Capital": "coefficientcap.com",
    "Coller Capital": "collercapital.com", "CommonWealth Partners": "commonwealth-partners.com", "Crestline Investors": "crestlineinvestors.com",
    "Crosspoint Capital": "crosspointcapital.com", "CVC Capital Partners": "cvc.com", "DigitalBridge": "digitalbridge.com",
    "DivcoWest": "divcowest.com", "Dragoneer": "dragoneer.com dragoneergrowth.com", "EMAlternatives": "emalternatives.com",
    "Ember Infrastructure": "ember-infra.com", "Entrepreneurs First": "joinef.com entrepreneursfirstinceptionlp", "EQT": "eqtgroup.com",
    "Federated Hermes": "federatedhermes.com", "First Reserve": "firstreserve.com", "First Washington Realty": "firstwash.com",
    "Forbion": "forbion.com", "Francisco Partners": "franciscopartners.com", "GCM Grosvenor": "gcmgrosvenor.com gcmlp.com",
    "Genstar Capital": "gencap.com", "General Atlantic Service Company, L.P.": "generalatlantic.com", "General Catalyst": "generalcatalyst.com",
    "Generation Investment Management": "generationim.com", "GID Investment Advisers LLC": "gid.com", "GI Partners": "gipartners.com",
    "Global Infrastructure Partners": "global-infra.com", "Goodwater Capital": "goodwatercap.com", "GreatPoint Ventures": "gpv.com",
    "Grafine": "grafine.com", "Grain": "graingp.com", "Greenbriar Equity": "greenbriarequity.com", "Griffin Gaming Partners": "griffingp.com",
    "Grove Street": "grovestreet.com", "Goldman Sachs & Co. LLC": "gs.com", "Hamilton Lane": "hamiltonlane.com", "Harbert": "harbert.net",
    "Haun Ventures Management LP": "haun.co", "Hearthstone": "hearthstone.com", "Hedosophia": "hedosophia.com",
    "Hellman & Friedman LLC": "hf.com", "Hg": "hgcapital.com", "H.I.G. Capital": "higcapital.com", "Highland Capital": "highlandcapital.com",
    "Hines": "hines.com", "HongShan": "hongshan.com", "IDR Investments": "idrinvestments.com", "IFM Investors": "ifminvestors.com",
    "Insight Venture Management, LLC": "insightcapitalpartners.com", "Jasper Ridge": "jasperridge.com",
    "J.P. Morgan Investment Management Inc.": "jpmorgan.com", "K1 Investment Management": "k1im.com", "Khosla Ventures": "khoslaventures.com",
    "Kohlberg Kravis Roberts & Co. L.P.": "kkr.com", "KPS": "kpsfund.com", "KSL Capital": "kslcapital.com",
    "Lead Edge Capital Management, LLC": "leadedge.com", "Leonard Green & Partners, L.P.": "leonardgreen.com",
    "Lindsay Goldberg": "lindsaygoldbergllc.com", "LongRange Capital": "longrangepartners.com", "Lime Rock Partners": "lrpartners.com",
    "Lightspeed Venture Partners": "lsvp.com", "Lux Capital": "lux.vc luxcapital.com", "Macquarie": "macquarie.com", "Mayfield": "mayfield.com",
    "MBK Partners": "mbkpartnerslp.com", "Madison Dearborn": "mdcp.com", "Meadow Partners": "meadowpartners.com", "Medicxi": "medicxi.com",
    "Mesa West Capital": "mesawestcapital.com", "Miller Capital Advisory": "miller-capital.com", "Morgan Stanley": "morganstanley.com",
    "New Mountain Capital": "newmountaincapital.com", "Niobrara Capital Partners LP": "niobraracap.com", "Nuveen": "nuveen.com",
    "Oak HC/FT": "oakhcft.com", "Oak Hill Advisors, L.P.": "oakhilladvisors.com", "Oak Hill Capital": "oakhillcapital.com",
    "Oaktree Capital": "oaktreecapital.com", "One Rock Capital Partners, LLC": "onerock.com", "Onex": "onex.com",
    "Otro Capital": "otrocapital.com", "PAG": "pagasia.com", "Palladium Equity Partners": "palladiumequity.com",
    "Pantheon Ventures (US) LP": "pantheon.com", "Patient Square Capital": "patientsquarecapital.com", "Patria": "patria.com",
    "Permira": "permira.com", "PIMCO": "pimco.com", "Pophouse": "pophouse.se", "Prelude Growth Partners": "preludegrowth.com",
    "Providence Equity Partners": "provequity.com", "Prysm Capital": "prysmcapital.com", "PSG": "psgequity.com",
    "Pacific Urban Investors": "purapts.com", "QIC": "qic.com.au", "RedBird Capital Partners Management LLC": "redbirdcap.com",
    "Resmark": "resmark.com", "Reverence Capital Partners": "reverencecapital.com", "Riverstone": "riverstonellc.com",
    "Riverwood Capital": "riverwoodcapital.com", "Roark Capital Management, LLC": "roarkcapital.com", "SAIF Partners": "sbaif.com",
    "Sculptor": "sculptor.com", "Sequoia Capital China": "sequoiacap.cn", "SignalFire": "signalfire.com", "Silver Lake": "silverlake.com",
    "Siris": "siris.com", "Sixth Street Partners, LLC": "sixthstreet.com", "SR One Capital": "srone.com", "Stonepeak": "stonepeak.com",
    "Stone Point Capital": "stonepoint.com", "Summit Partners, LP": "summitpartners.com", "Sycamore Partners": "sycamorepartners.com",
    "TA Associates": "ta.com", "Tailwind Capital": "tailwind.com", "TCV": "tcv.com", "Thoma Bravo": "thomabravo.com",
    "Thrive Capital Management, LLC": "thrivecap.com thrivecapitalpartnersviiigrowth,l.p.", "Tiger Global": "tigerglobal.com",
    "TowerBrook": "towerbrook.com", "TPG": "tpg.com", "Transformation Capital Partners, L.P.": "transformcap.com",
    "Triton": "triton-partners.com", "UBS": "ubs.com", "Valor Equity Partners": "valorep.com", "Verdane": "verdane.com",
    "Veritas Capital Fund Management, L.L.C.": "veritascapital.com", "Vista Equity Partners": "vistaequitypartners.com",
    "Vitruvian Partners": "vitruvianpartners.com", "Wellspring Capital": "wellspringcapital.com",
    "Welsh, Carson, Anderson & Stowe": "welshcarson.com", "Willowridge": "willowridge.com", "Yucaipa": "yucaipaco.com",
}.items() for k in ks.split()}
# Funds whose site in some year is another manager's (Oak HC/FT is printed with 57 Stars' and with Crosspoint's), or changes.
FUNDS = [(r"^Oak HC/FT", "Oak HC/FT"), (r"^PSG ", "PSG"), (r"^AlpInvest|^Top Castle Sidecar", "AlpInvest"),
         (r"^CalEast Solstice, LLC", "CenterPoint Properties"), (r"^Centerbridge", "Centerbridge")]


def manager(fund, site):
    """(management firm, known). An unclear fund stands under its own name."""
    for pat, firm in FUNDS:
        if re.search(pat, fund):
            return firm, True
    host = re.sub(r"^(https?://)?(www\.)?", "", (site or "").replace(" ", "").lower()).split("/")[0]
    return (SITES[host], True) if host in SITES else (fund, False)


def short(names, room):
    """As many of the names as fit, then '+3 more'."""
    out = ""
    for i, n in enumerate(names):
        more = f" +{len(names) - i - 1} more" if i < len(names) - 1 else ""
        if len(out) + len(n) + 2 + len(more) > room:
            return f"{out} +{len(names) - i} more" if out else n[:room - 3 - len(more)].rstrip() + f"...{more}"
        out += (", " if out else "") + n
    return out


# ---- the people and firms in a placement form -------------------------------------------------------------------

NOT_NAME = set("""Employee Employees Partner Partners Head Managing Director Vice President Manager Professional Principal Associate Senior
Executive Internal Investor Relations Relationship Client Clients Institutional Representative Firm Capital Formation Operating Management
Sales Account Business Development Placement Agent Agents Registered Rep Broker Dealer Chief Officer Member Global Solutions Street Sixth LLC
LP Inc Ltd Holdings Roark Bain Goldman Sachs Apollo Carlyle Personnel Pantheon CalPERS Citation Amundi Fidelity Insight Permira Regional
General Atlantic Growth Fund Group Americas America North U.S CEO COO CFO CCO IR Co-Head USA NAM-USA CC&L Connor, Clark Lunn Brookfield
Private Advisors Advisers BPAL BPAL's KKR KCS AKKR SSGA State Advisors. Contractor Mackenzie Investments Corporation Man MII Limited Affiliated
Raising Accel-KKR Transformation Niobrara Thrive Lead Edge Federated Securities Corp Bridgepoint CVC Haun Ventures Trian Cerberus West Coast
US CFA Affiliate NA Co Arsenal's One Rock Ms Mr Mrs RedBird Partnerships-RedBird Chief Series Los Angeles Thornburg In-house California The
All Vice-President VP GRG OHA's VCS B LGP NA Coast License Partnerships AH FCF a16z L.L.C L.P""".split())
SAME = {("Haggard", "Ahsha"): ("Haggart", "Ahsha"), ("Merson-Haggart", "Ahsha"): ("Haggart", "Ahsha"), ("Savv", "Michael"): ("Savva", "Michael"),
        ("Perez", "Cristina Ugarriza"): ("Ugarriza Perez", "Cristina"), ("Schiller", "David H"): ("Schiller", "David"),
        ("Murphy", "Ross A"): ("Murphy", "Ross"), ("Lee", "Yoon K"): ("Lee", "Yoon"), ("Holloran", "Anne F"): ("Holloran", "Anne"),
        ("Holloran", "Anne F."): ("Holloran", "Anne")}
OFFICER = re.compile(r"\b(partner|chief|c[efco]o|head of|co-?head|managing director|executive director|(?:senior )?vice[- ]president|vp)\b", re.I)
EMPLOYERS = [(r"BPAL|Brookfield Private Adv", "Brookfield Private Advisors LLC"), (r"NAM-USA", "Nomura Asset Management U.S.A. Inc."),
             (r"Lunn \(USA\)", "Connor, Clark & Lunn (USA) Ltd."), (r"of FCF", "Fortress Capital Formation LLC"),
             (r"Mackenzie Investments Corp", "Mackenzie Investments Corporation"), (r"Man Investments", "Man Investments Inc.")]


def people(text):
    """'Tony Hass: Partner in KKR ...' -> [(last, first, title)] for every person named in the agent box."""
    text = re.sub(r"\((?:Mr|Mrs|Ms)\.? [^)]*\)|\([\"“]M[^)]*\)", "", text)
    toks = [(m[0], m.start(), m.end()) for m in re.finditer(r"\n|\([^)\n]*\)|[^\s,;:()]+|[,;:]", text)]
    runs, run = [], []

    def close():
        if len([t for t in run if not t[0].startswith("(")]) >= 2:
            runs.append(list(run))
        run.clear()

    for t in toks:
        w = t[0].rstrip(".")
        nick = re.fullmatch(r"\([A-Z][a-z]+\)", t[0]) and run and w[1:-1] not in NOT_NAME
        cap = re.fullmatch(r"[A-Z][A-Za-z]*(?:['’\-][A-Z]?[a-z]+)*", w) and w not in NOT_NAME and not (len(w) > 1 and w.isupper())
        if t[0] == "\n":
            if len(run) >= 2:
                close()
        elif nick or cap and (run or len(w) > 1):
            run.append(t)
            if t[0].endswith(".") and len(w) > 1:
                close()
        else:
            close()
    close()
    out = []
    for i, r in enumerate(runs):
        words_ = [t[0] for t in r if not t[0].startswith("(")]
        last, first = words_[-1].rstrip("."), " ".join(words_[:-1])
        last, first = SAME.get((last, first), (last, first))
        title = text[r[-1][2]:runs[i + 1][0][1] if i + 1 < len(runs) else len(text)]
        out.append((last, first, re.sub(r"\s+", " ", title).strip(" ,;:-–.&")))
    # "A, B and C (all employees of X)": the words after the last name are about everyone
    if len(out) > 1 and re.match(r"\(?all |employees", out[-1][2], re.I):
        out = [(a, b, c or out[-1][2]) for a, b, c in out]
    return out


# Payments from an investment firm to the firm that sells for it, as the forms word them:
# words in the form (the amount in brackets), who is paid, note
AGENT_FIRMS = [
    (r"NCRAM paid approximately \$([\d,]+) to NAM- ?USA", "Nomura Asset Management U.S.A. Inc.", "paid for 2022: a share of CalPERS advisory fees, to an affiliate"),
    (r"estimate of the fee allocable to the CalPERS investment in respect of the current calendar year is \$([\d,]+)",
     "Mackenzie Investments Corporation", "firm's estimate for the year; fee = the affiliate's costs plus 10%"),
    (r"Brookfield compensates BPAL", "Brookfield Private Advisors LLC", "no fee stated; affiliated broker-dealer, paid its staff and costs"),
    (r"FCF is paid for its broker-dealer services", "Fortress Capital Formation LLC", "no fee stated; affiliate, paid its monthly costs plus 1%"),
    (r"Pantheon compensates Pantheon Securities, LLC", "Pantheon Securities, LLC", "no fee stated; affiliated broker-dealer, paid its staff and costs"),
    (r"CIM has retained TCG Capital Markets", "TCG Capital Markets L.L.C.", "no fee stated; affiliated broker-dealer retained to sell fund CRP X"),
    (r"Veritas Capital Securities, L\.L\.C\. is a registered broker-dealer affiliated with .*?engaged to provide placement",
     "Veritas Capital Securities, L.L.C.", "affiliated broker-dealer; no pay for the one deal it was named on"),
]


# ---- staging ----------------------------------------------------------------------------------------------------

COLS = ("src src_kind src_first src_city src_state src_id dst dst_kind dst_first dst_city dst_state dst_id type amount date category "
        "note filing url n").split()


def tie(src, dst, type, **k):
    """src and dst: (kind, name) or ('person', last, first)."""
    r = dict.fromkeys(COLS)
    for side, who in (("src", src), ("dst", dst)):
        r[side + "_kind"], r[side] = who[0], who[1]
        if who[0] == "person":
            r[side + "_first"] = who[2]
        if who[0] == "agency":
            r[side + "_city"], r[side + "_state"] = "Sacramento", "CA"
    return {**r, "type": type, "n": 1, **k}


def day(period):
    return datetime.strptime(period, "%B %d, %Y").date().isoformat()


def agent_ties(forms):
    """forms -> ties. The same form comes back in later reports (after closed session, then amended): one firm, fund and person
    count once, and n is the number of funds."""
    got = {}
    for f in sorted(forms, key=lambda f: day(f["period"])):
        firm, fund = filed_firm(f["firm"]), f["fund"].replace(" ,", ",")
        about = dict(date=day(f["period"]), url=f["url"], filing=f"placement agent report {f['meeting']}, item {f['item']}, page {f['page']}")

        def add(key, funds, **row):
            t = got.setdefault(key, {"funds": {}})
            t["funds"].setdefault(re.sub(r"\W", "", funds).lower(), funds)
            t.update(row=row, **about)

        text = " ".join(f.get(k, "") for k in ("registered", "pay"))
        for pat, agent, note in AGENT_FIRMS:
            m = re.search(pat, text)
            if m:
                add(("paid", firm, agent), fund, src=("org", firm), dst=("org", agent), type="paid", category="Placement agent",
                    amount=money(m[1]) if m.groups() else None, note=note)
        outside = f["employment"].startswith("Employee of external")
        for last, first, title in people(f["agent"]):
            boss = next((n for p, n in EMPLOYERS if re.search(p, title) or re.match(p, f["agent"])
                         or re.search(rf"({p}), the employer of each Placement Agent", f.get("registered", ""))), firm)
            who, key = ("person", last, first), (last, first.split()[0], boss)
            if outside:
                m = re.search(r"approximately \$([\d,]+)", f["pay"])
                add(("paid", *key), fund, src=("org", firm), dst=who, type="paid", category="Placement agent", amount=m and money(m[1]),
                    note="outside agent; firm's estimate of the pay for selling to CalPERS")
            elif OFFICER.search(title):
                add(("person", *key), fund, src=who, dst=("org", boss), type="officer", category=rank(title))
            else:
                add(("person", *key), fund, src=("org", boss), dst=who, type="employs", category="Placement agent")
    out = []
    for t in got.values():
        row, funds = t["row"], list(t["funds"].values())[::-1]
        n = len(funds)
        if "note" not in row:
            row["note"] = f"in-house placement agent to CalPERS, {n} mandate{'s' * (n > 1)}, latest "
            row["note"] += short([funds[0]], 89 - len(row["note"]))
        out.append(tie(row.pop("src"), row.pop("dst"), row.pop("type"), date=t["date"], url=t["url"], filing=t["filing"], n=n, **row))
    return out


def rank(title):
    """'Partner in KKR Global Client Solutions ("KCS")' -> 'Partner': the words of the title up to the firm's name."""
    kept = r"Investor|Capital|IR|Business|International|Institutional"
    t = re.split(rf"[,;()]| (?:in|of|at|for|with) (?!(?:{kept})\b)|-RedBird| - ", title.lstrip("( "))[0]
    if not OFFICER.search(t):
        t = OFFICER.search(title)[0]
    t = re.sub(r"^(is (the )?|TPG |Arsenal's )", "", re.sub(r"\bIR\b", "Investor Relations", re.sub(r"\bVP\b", "Vice President", t)))
    return t.split("/")[0].strip()[:60]


def fee_ties(table, year, url, filing):
    """One row per manager for fees and one for carried interest; the fund names stand in the note, dearest first."""
    sums = defaultdict(list)
    for r in table:
        c = r["cells"]
        if 1 not in c:
            continue
        firm, _ = manager(c[1], c.get(2))
        fees = (money(c.get(13)) or 0) + (money(c.get(14)) or 0)
        for what, v in (("Fund fees and costs", fees), ("Carried interest", money(c.get(16)) or 0)):
            if v:
                sums[firm, what].append((v, c[1]))
    out = []
    for (firm, what), v in sums.items():
        v.sort(key=lambda x: -abs(x[0]))
        total = sum(a for a, _ in v)
        head = f"CalPERS share, {year}" + ("" if total >= 0 else ", net credit" if what[0] == "F" else ", net give-back") + ": "
        out.append(tie(("agency", "CalPERS"), ("org", firm), "paid", amount=total, date=f"{year}-06-30", category=what, n=len(v),
                       note=head + short([re.sub(r"^\(\d\) |,? (L\.?P\.?|LLC|SCSp)( \(\d\))?$", "", n) for _, n in v], 89 - len(head)), filing=filing, url=url))
    return out


def check_table(table, name):
    """Adds each asset class up and compares it with the printed total, where there is one (2023 and 2024)."""
    sums, off = defaultdict(float), 0
    for r in table:
        c = r["cells"]
        if 1 in c:
            for k in (4, 5, 6, 10, 13, 14, 15, 16):
                sums[k] += money(c.get(k)) or 0
            continue
        for k in (4, 5, 6, 10, 13, 14, 15, 16):
            d = sums[k] - (money(c.get(k)) or 0)
            if abs(d) > 10:
                off += 1
                log(f"{name}: {r['kind']} column {k} adds up to {sums[k]:,.0f}, printed {c.get(k)}")
        log(f"{name}: {r['kind']} compared with its printed total")
        sums.clear()
    return off


def stage(raw, out):
    files = json.load(open(os.path.join(raw, "files.json")))
    forms, ties, rows_in, last = [], [], 0, ""
    for name, f in sorted(files.items()):
        pdf = os.path.join(raw, name)
        if f["att"] == "00" or not os.path.exists(pdf):
            continue
        if f["kind"] == "agents":
            forms += [{**a, "url": f["url"], "meeting": f["meeting"], "item": f["item"]} for a in agent_forms(pdf)]
        elif f["att"] == "01":
            table = fee_table(pdf)
            check_table(table, name)
            funds = [r["cells"] for r in table if 1 in r["cells"]]
            year = int(f["meeting"][:4])
            for k, what in ((10, "column 10"), (13, "column 13"), (14, "column 14"), (15, "column 15, not loaded"), (16, "carried interest")):
                log(f"{year} {what}: ${sum(money(c.get(k)) or 0 for c in funds):,.0f}")
            unknown = sorted({c[1] for c in funds if not manager(c[1], c.get(2))[1] and any(money(c.get(k)) for k in (13, 14, 16))})
            log(f"{year}: {len(funds)} funds; under their own name: {unknown}")
            ties += fee_ties(table, year, f["url"], f"AB 2833 report {f['meeting']}, item {f['item']}")
            rows_in += len(funds)
        last = max(last, f["meeting"])
    gifts = [f for f in forms if not re.match(r"(None[ .]*)*$", f.get("gifts", ""))]
    log(f"{len(forms)} placement forms, {len(gifts)} with a gift or contribution", [(g["firm"], g["gifts"]) for g in gifts])
    ties += agent_ties(forms)
    rows_in += len(forms)
    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)
    con.execute("SET threads=1")
    con.execute("SET memory_limit='1GB'")
    kinds = {"amount": "DOUBLE", "date": "DATE", "n": "INTEGER"}
    con.execute("CREATE TABLE ties (" + ", ".join(f'"{c}" {kinds.get(c, "TEXT")}' for c in COLS) + ")")
    con.executemany(f"INSERT INTO ties VALUES ({','.join('?' * len(COLS))})", [[t[c] for c in COLS] for t in ties])
    con.execute("CREATE TABLE stage_meta (source TEXT, staged_at TIMESTAMP, rows_in BIGINT, rows_out BIGINT, as_of TEXT)")
    con.execute("INSERT INTO stage_meta VALUES ('calpers', now()::TIMESTAMP, ?, ?, ?)", [rows_in, len(ties), f"{last[:4]}-{last[4:]}"])
    for r in con.execute("SELECT type, category LIKE 'Fund%' OR category='Carried interest' f, count(*), sum(amount) FROM ties GROUP BY ALL ORDER BY 1, 2").fetchall():
        log(*r)
    con.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("fetch").add_argument("raw")
    s = sub.add_parser("stage")
    s.add_argument("raw")
    s.add_argument("out")
    a = ap.parse_args(argv)
    if a.cmd == "fetch":
        sys.exit(0 if fetch(a.raw) else 1)
    stage(a.raw, a.out)


if __name__ == "__main__":
    main()
