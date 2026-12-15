"""FPPC enforcement cases that ended in a fine: stipulations, decisions and default decisions.

    python -m influence.stage_fppc fetch RAW_DIR [--since 2015] [--pages-only] [--letters] [--keep-pdfs] [--refresh]
    python -m influence.stage_fppc status RAW_DIR                 # progress of a running fetch
    python -m influence.stage_fppc stage RAW_DIR fppc.duckdb

Source: the site search on www.fppc.ca.gov behind enforcement/case-resolutions, facet "Administrative Fines
and Penalties" (documents only). Each result is one PDF whose title names the respondents and the case:
"Fiona Ma for State Treasurer 2018, Fiona Ma, and James Santos; FPPC No. 22/195 - Stipulation". The search
shows 10 results a page (a page-size parameter is ignored), so the 5,224 results of December 2026 take 523
requests, about 20 minutes. A case can have several documents (stipulation, exhibit, decision ...).

fetch (resumable: files on disk are kept, delete one to fetch it again; one request every 2 seconds, also
across processes, through RAW_DIR/.last_request; progress in RAW_DIR/fetch.log and RAW_DIR/status.json):
  1. every search page, saved as RAW_DIR/search/fines/page-NNNN.html
  2. for each case, the one document that states the penalty: the stipulation, else the decision, else the
     default decision (RAW_DIR/pdf/), turned into text with pdftotext (RAW_DIR/text/); the PDF is then
     deleted (they average 2 MB, 10 GB in all) unless --keep-pdfs, its size and SHA-1 kept in
     RAW_DIR/pdf_index.tsv. A case whose text is on disk is not fetched again. Cases decided from
     2015 on go first, then older ones; in each part, cases whose search snippet does not already show the
     penalty go first, newest first. --since YEAR fetches only cases from YEAR on (the rest stay pending; run
     again without it). The whole pass is about 5,000 PDFs, about 3 hours at one request every 2 seconds.
  --letters also pages through "Case Resolutions (Without Fine/Penalty)" (warning, advisory and no-action
  letters: 14,711 results on 1,472 pages in December 2026, about an hour), saved as RAW_DIR/search/letters/;
  no letter PDFs are fetched. The fetch stops at the first sign of a block (a proxy refusal or a bot check)
  and says so: never work around one.
  --refresh (for later runs, to pick up new cases): new results can land on any page of the relevance order,
  so every page is fetched again. First the results of the saved pages are kept in
  RAW_DIR/search/<facet>/known.tsv (URL, title, snippet; about 3 MB) and the pages removed; stage reads
  known.tsv after the pages, so a result that falls out of the new pages, or a fetch that stops part way,
  loses nothing. Only cases whose text is not on disk yet are fetched as PDFs.

stage reads the saved pages and texts (no network) and writes:
  cases        case_no (normalized: '22/195', '2026-00078'), case_nos (all numbers on the document), kind
               ('fine'; 'letter' for no-fine case resolutions), title, doc_type, url, year, month, date
               ('YYYY-MM-01' when the month is known), date_from ('url' or 'text'), penalty (the total
               administrative penalty in dollars), penalty_from ('pdf' or 'snippet'), penalty_text (the words
               it came from), counts, summary (one line: the counts and code sections), position (streamline
               forms: the official's position and agency), respondents (as titled), n_respondents, n_docs,
               status ('ok', 'no penalty found', 'garbled text', 'no text', 'pdf pending', 'pdf missing')
  respondents  case_no, seq (1 = first named, the main respondent), name (as written), role (treasurer ...,
               when the title gives one), kind (committee | person | business: a guess from the name and the
               document), committee_id (a CAL-ACCESS id the document gives next to that name)
  documents    every search result: case_no, case_nos, kind, title, doc_type, url, year, month, chosen, snippet

Downloads are untrusted: keep them in their own folder and run this with `python3 -m influence.stage_fppc`
from the repository (or `python3 -I`), never from inside the data folder.
Every case is a lead, not proof: most are settlements, and a respondent can be named for a committee's or a
treasurer's duties. The penalty is read off the document text by pattern; check the PDF before quoting it.
"""
import calendar
import fcntl
import glob
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict

UA = "Mozilla/5.0 (compatible; research data client)"
HOST = "https://www.fppc.ca.gov"
SEARCH = {
    "fines": HOST + "/search/?FacetPublicationType=Administrative+Fines+and+Penalties&FacetPageType=Document"
                    "&page={page}&sortBy=relevance",
    "letters": HOST + "/search/?FacetPublicationType=Case+Resolutions&FacetPageType=Document"
                      "&page={page}&sortBy=relevance",
}
PAUSE = 2.0               # seconds between the starts of two requests to the site
PER_PAGE = 10


class Blocked(Exception):
    """The proxy refused the host or the site answered with a bot check: stop, do not work around it."""


def log_to(path):
    def log(*a):
        line = time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(str(x) for x in a)
        print(line, flush=True)
        if path:
            with open(path, "a") as f:
                f.write(line + "\n")
    return log


# ---------------------------------------------------------------- downloading
def _wait_turn(raw):
    """One request every PAUSE seconds, across every process that shares RAW_DIR."""
    with open(os.path.join(raw, ".last_request"), "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        try:
            last = float(f.read().strip() or 0)
        except ValueError:
            last = 0.0
        wait = last + PAUSE - time.time()
        if wait > 0:
            time.sleep(wait)
        f.seek(0)
        f.truncate()
        f.write(f"{time.time():.3f}")
        f.flush()
        fcntl.flock(f, fcntl.LOCK_UN)


_session = None


def get(raw, url, dest, tries=4, log=print):
    """Download url to dest (atomically). True when saved, False when the site has no such file (404/410).
    Raises Blocked on a proxy refusal or a bot check."""
    global _session
    import requests
    if _session is None:
        _session = requests.Session()
        _session.headers.update({"User-Agent": UA})
    if not url.startswith(HOST + "/"):
        raise ValueError(f"not an FPPC address: {url}")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    for i in range(tries):
        _wait_turn(raw)
        try:
            r = _session.get(url, timeout=120)
        except requests.exceptions.ProxyError as e:
            raise Blocked(f"proxy refused {url}: {e}") from e
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout,
                requests.exceptions.ChunkedEncodingError) as e:
            log(f"  retry {i + 1}: {url}: {type(e).__name__}")
            time.sleep(10 * (i + 1))
            continue
        head = r.content[:4000].decode("latin-1", "replace")
        if (r.status_code in (403, 429, 503) and re.search(r"Just a moment|cf-chl|challenge-platform|Attention Required"
                                                          r"|captcha", head, re.I)) or "Host not in allowlist" in head:
            raise Blocked(f"HTTP {r.status_code} bot check or refusal at {url}: {head[:200]!r}")
        if r.status_code in (403, 407):
            raise Blocked(f"HTTP {r.status_code} at {url}: {head[:200]!r}")
        if r.status_code in (404, 410):
            log(f"  missing ({r.status_code}): {url}")
            return False
        if r.status_code >= 500 or r.status_code == 429:
            log(f"  retry {i + 1}: {url}: HTTP {r.status_code}")
            time.sleep(15 * (i + 1))
            continue
        if r.status_code != 200:
            log(f"  HTTP {r.status_code}: {url}")
            return False
        with open(dest + ".part", "wb") as f:
            f.write(r.content)
        os.replace(dest + ".part", dest)
        return True
    log(f"  gave up after {tries} tries: {url}")
    return False


# ---------------------------------------------------------------- search pages
ITEM = re.compile(r'<div class="iterator__item[^"]*">(.*?)</div>\s*</div>\s*</div>\s*</div>', re.S)
LINK = re.compile(r'<a href="([^"]+)">\s*<h3[^>]*>\s*<span class="heading__main">(.*?)</span>', re.S)
SNIP = re.compile(r'<div class="abstract__main"\s*>\s*<p>(.*?)</p>', re.S)
PAGES = re.compile(r"\b1 of (\d+)\b")
TOTAL = re.compile(r"(\d[\d,]*) RESULTS")


def page_path(raw, facet, page):
    return os.path.join(raw, "search", facet, f"page-{page:04d}.html")


def _ws(s):
    return re.sub(r"\s+", " ", s or "").strip()


def read_page(path):
    """Search results of one saved page: [(url, title, snippet)], plus the page count and result count."""
    with open(path, encoding="utf-8", errors="replace") as f:
        s = f.read()
    out = []
    for m in ITEM.finditer(s):
        block = m.group(1)
        lk = LINK.search(block)
        if not lk:
            continue
        sn = SNIP.search(block)
        snippet = html.unescape(sn.group(1)) if sn else ""
        out.append((html.unescape(lk.group(1)).strip(), _ws(html.unescape(lk.group(2))), snippet))
    pages = PAGES.search(s)
    total = TOTAL.search(s)
    return out, int(pages.group(1)) if pages else None, int(total.group(1).replace(",", "")) if total else None


def fetch_pages(raw, facet, log=print):
    """Every page of one search facet. Page 1 gives the page count; saved pages are kept."""
    first = page_path(raw, facet, 1)
    if not os.path.exists(first):
        get(raw, SEARCH[facet].format(page=1), first, log=log)
    items, npages, total = read_page(first)
    if not npages:
        raise SystemExit(f"{first}: no page count found; the search page layout may have changed")
    todo = [p for p in range(2, npages + 1) if not os.path.exists(page_path(raw, facet, p))]
    log(f"{facet}: {total:,} results on {npages} pages of {PER_PAGE}; {len(todo)} pages to fetch, about "
        f"{len(todo) * (PAUSE + 0.3) / 60:.0f} min at one request every {PAUSE:.0f} s")
    for i, p in enumerate(todo, 1):
        get(raw, SEARCH[facet].format(page=p), page_path(raw, facet, p), log=log)
        if i % 25 == 0:
            log(f"  {facet}: page {p}/{npages}")
    return npages


_ESC = {"\\": "\\\\", "\t": "\\t", "\n": "\\n", "\r": "\\r"}
_UNESC = {v[1]: k for k, v in _ESC.items()}


def _esc(x):
    return "".join(_ESC.get(c, c) for c in x)


def _unesc(x):
    return re.sub(r"\\(.)", lambda m: _UNESC.get(m.group(1), m.group(0)), x)


def known_path(raw, facet):
    return os.path.join(raw, "search", facet, "known.tsv")


def read_known(raw, facet):
    """Results kept from earlier passes (see remember_pages): [(url, title, snippet)]."""
    out = []
    p = known_path(raw, facet)
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            for line in f:
                parts = line.rstrip("\n").split("\t")
                if len(parts) == 3 and parts[0]:
                    out.append(tuple(_unesc(x) for x in parts))
    return out


def remember_pages(raw, facet, log=print):
    """Before a fresh pass over the search: add every result of the saved pages to known.tsv, then remove the
    pages so fetch_pages reads them all again."""
    pages = sorted(glob.glob(os.path.join(raw, "search", facet, "page-*.html")))
    if not pages:
        return
    rows = {r[0]: r for r in read_known(raw, facet)}
    for p in pages:
        for url, title, snippet in read_page(p)[0]:
            rows[url] = (url, title, snippet)
    p = known_path(raw, facet)
    with open(p + ".part", "w", encoding="utf-8") as f:
        for r in rows.values():
            f.write("\t".join(_esc(x) for x in r) + "\n")
    os.replace(p + ".part", p)
    for page in pages:
        os.remove(page)
    log(f"{facet}: {len(rows):,} results kept in {p}; the {len(pages)} saved pages removed for a fresh pass")


# ---------------------------------------------------------------- titles, case numbers, dates
MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_name) if m}
MONTHS.update({m.lower(): i for i, m in enumerate(calendar.month_abbr) if m})
MONTHS["sept"] = 9
OLD_NO = re.compile(r"(?<![\d/])(\d{2})\s*/\s*(\d{1,5})(?![\d/])")
NEW_NO = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*-\s*(\d{3,5})(?!\d)")
CASE_LABEL = re.compile(r"\bFPPC\s+(?:Case\s+|File\s+)?(?:(?:No|Nos|Number|Numbers)\b\.?:?|(?=\d))", re.I)


def norm_case(m, new):
    """'03/0475' -> '03/475'; '2026-78' -> '2026-00078'."""
    if new:
        return f"{m.group(1)}-{int(m.group(2)):05d}"
    return f"{m.group(1)}/{int(m.group(2))}"


def case_numbers(s):
    """Every case number in a piece of text, in order, normalized."""
    found = []
    for m in sorted(list(OLD_NO.finditer(s)) + list(NEW_NO.finditer(s)), key=lambda m: m.start()):
        new = m.re is NEW_NO
        if not new and OLD_NO.match(s, m.start()) and int(m.group(1)) > 40 and int(m.group(1)) < 75:
            continue    # '50/50', not a case number (cases run from the 1970s and 1990s on)
        c = norm_case(m, new)
        if c not in found:
            found.append(c)
    return found


def case_year(case_no):
    """Year a case was opened, from its number ('22/195' -> 2022, '98/12' -> 1998)."""
    if not case_no:
        return None
    if "-" in case_no:
        return int(case_no[:4])
    yy = int(case_no[:2])
    return 2000 + yy if yy < 70 else 1900 + yy


DOC_TYPES = [("brief", r"brief|response|memo|mailer"), ("stipulation", r"stip"), ("default", r"default"),
             ("exhibit", r"exh"), ("decision", r"decision|order"), ("settlement", r"settlement"),
             ("accusation", r"accusation"), ("complaint", r"complaint"), ("judgment", r"judg"),
             ("probable cause", r"probable")]


def doc_type(tail, url):
    """'Stipulation', 'Default.pdf', 'Default and Exhibits', '...stip.pdf' -> stipulation | default | ...;
    'unlabeled' when neither the title nor the file name says (older stipulations were posted that way)."""
    if re.search(r"agenda[- ]items?[- ]\d+[- ]\d+|non-reporting[- ]cases", (tail or "") + " " + url, re.I):
        return "compilation"            # one PDF for a batch of agenda items: not one case
    for t in (tail or "", url.rsplit("/", 1)[-1]):
        low = re.sub(r"\.pdf$", "", t.lower())
        for name, pat in DOC_TYPES:
            if re.search(pat, low):
                return name
    return "other" if re.sub(r"[\W\d_]+|pdf$", "", (tail or "").lower()) else "unlabeled"


def split_title(title, url):
    """(respondents as titled, case numbers, document type) of one search result title."""
    t = re.sub(r"^\s*In the Matter of\s*:?\s*", "", title, flags=re.I)
    m = CASE_LABEL.search(t)
    if m:
        head, rest = t[:m.start()], t[m.end():]
    else:
        nums = list(OLD_NO.finditer(t)) + list(NEW_NO.finditer(t))
        first = min((n.start() for n in nums), default=None)
        if first is not None:
            head, rest = t[:first], t[first:]
        else:   # 'Abraham Ghorbanian - Stip'
            parts = re.split(r"\s+[-–]\s*(?=[A-Za-z]+\W*$)|\s*[-–]\s+(?=[A-Za-z]+\W*$)", t, maxsplit=1)
            head, rest = parts[0], (parts[1] if len(parts) > 1 else "")
    nums = case_numbers(rest)
    if not nums and m:      # 'FPPC No. 13-1114', 'FPPC No. 2012/203', 'FPPC No. 020/0716'
        odd = re.match(r"\s*(?:0?(\d{2})\s*[-/]\s*(\d{3,5})|(?:19|20)(\d{2})\s*/\s*(\d{1,5}))(?![\d/-])", rest)
        if odd:
            yy, num = (odd.group(1), odd.group(2)) if odd.group(1) else (odd.group(3), odd.group(4))
            nums = [f"{yy}/{int(num)}"]
    tail = re.sub(r"^(?:[\s,;:&.\-–]+|and\b|Nos?\b\.?|\d{2}\s*/\s*\d{1,5}|(?:19|20)\d{2}-\d{3,5}|\d[\d,]*)+", "",
                  rest).strip(" -–;.")
    respondents = re.sub(r"[;,]\s*Fine\s*:?\s*$", "", head.strip()).rstrip(";,:-– ").strip()   # 'Robert Smith; Fine: FPPC No.'
    return respondents, nums, doc_type(tail, url)


def url_date(url):
    """(year, month) of the Commission meeting from the document's folder, month None when not given."""
    path = url.split("/siteassets/documents/", 1)[-1].lower()
    m = re.search(r"/((?:19|20)\d\d)/([a-z]+)[-_]?/", path)
    if m and m.group(2).rstrip("-") in MONTHS:
        return int(m.group(1)), MONTHS[m.group(2).rstrip("-")]
    m = re.search(r"/((?:19|20)\d\d)/(\d{1,2})-(\d{1,2})(?:-\d{2,4})?/", path)
    if m and 1 <= int(m.group(2)) <= 12:
        return int(m.group(1)), int(m.group(2))
    m = re.search(r"/((?:19|20)\d\d)/", path)
    if m:
        return int(m.group(1)), None
    return None, None


TEXT_DATE = [re.compile(r"Date Submitted to (?:the )?Commission\s*:?\s*(" + "|".join(calendar.month_name[1:]) +
                        r")\s*(?:\d{1,2},?\s*)?((?:19|20)\d\d)", re.I),
             re.compile(r"Commission Meeting(?: Date)?\s*:?\s*(" + "|".join(calendar.month_name[1:]) +
                        r")\s*(?:\d{1,2},?\s*)?((?:19|20)\d\d)", re.I)]


def text_date(text):
    for pat in TEXT_DATE:
        m = pat.search(text or "")
        if m:
            return int(m.group(2)), MONTHS[m.group(1).lower()]
    return None, None


# ---------------------------------------------------------------- respondents
TITLES = re.compile(r"^(?:(?:Former|Then|Current)\s+)?(?:Assembly\s*member|Assemblyman|Assemblywoman|Senator|"
                    r"Supervisor|Council\s*member|Councilman|Councilwoman|Mayor|Vice Mayor|Commissioner|Judge|Sheriff|"
                    r"Trustee|Director|Dr|Mr|Mrs|Ms|Hon|Honorable|Treasurer|Candidate)\.?\s+", re.I)
ROLE_ONLY = re.compile(r"^(?:(?:Assistant|Deputy|Former|Then|Vice)\s+)?(?:Treasurer|Candidate|Controlling Candidate|"
                       r"Principal Officer|Officeholder|Committee Treasurer|Respondent|Individually|Chairman|Chairwoman|"
                       r"Chair|Chairperson|President|Secretary|Officer|Executive Director|Director|Founder|Owner|"
                       r"in (?:his|her|their) (?:individual|official) capacit(?:y|ies)|et\.? al\.?)\.?$", re.I)
SUFFIX_ONLY = re.compile(r"^(?:Inc|Incorporated|LLC|L\.L\.C|Ltd|Limited|L\.?P|LLP|L\.L\.P|Corp|Corporation|Co|"
                         r"P\.?C|A\.?P\.?C|N\.?A|PLLC|PAC|AFL[- ]CIO|Jr|Sr|II|III|IV|Esq|M\.?D|Ph\.?D|CPA)\.?$", re.I)
DESCRIBES = re.compile(r"^(?:(?:Sponsored|(?:Primarily\s+|Major\s+)?Funded)(?:\s+and\s+Major\s+Funding)?\s+by|a\s+|an\s+)", re.I)     # what follows describes the committee before it
ATTACH = re.compile(r"^(?:Local\s+\d+\b|(?:Sponsored|(?:Primarily\s+|Major\s+)?Funded)(?:\s+and\s+Major\s+Funding)?\s+by|an?\s+[a-z]|a\.?k\.?a\.?|aka|d\.?b\.?a\.?|dba|d/b/a|f\.?k\.?a\.?|formerly|"
                    r"(?:a |an )?(?:California )?(?:non-?profit|corporation|partnership)\b|Yes on|No on|"
                    r"(?:19|20)\d\d\b|\d+$)", re.I)
POSITION = re.compile(r"\b(?:Officer|Director|Manager|Member|Superintendent|Commissioner|Trustee|Council\s?member|"
                      r"Supervisor|Mayor|Employee|Consultant|Clerk|Attorney|Chief|Engineer|Board|District|City of|"
                      r"County of|Department|Agency|Authority|Planning|Administrator|Analyst|Assistant|Secretary|"
                      r"Coordinator|Inspector|Deputy|President|Chair|Chairman|Councilmember|Staff|Specialist|Agent|"
                      r"Executive|Principal|Teacher|Professor|Physician|Nurse|Captain|Lieutenant|Sergeant|Officer)\b")
COMMITTEE_WORDS = re.compile(
    r"\b(?:for|committee|cmte|elect|re-?elect|pac|p\.a\.c|political action|political education|yes on|no on|measure|"
    r"proposition|prop|party|central committee|democratic|republican|democrats|republicans|libertarian|green party|"
    r"club|voter guide|voting guide|slate|ballot|campaign|independent expenditure|issues committee|friends of|"
    r"coalition|caucus|recall|leadership fund|victory fund|majority|alliance for|taxpayers|voters|"
    r"political|IE)\b", re.I)
BUSINESS_WORDS = re.compile(
    r"\b(?:inc|incorporated|llc|l\.l\.c|llp|ltd|limited|corp|corporation|company|co|lp|l\.p|p\.?c|a\.?p\.?c|group|"
    r"associates|partners|partnership|holdings|enterprises|bank|bancorp|services|consulting|consultants|homes|"
    r"industries|properties|development|developers|construction|builders|association|union|local \d+|federation|"
    r"chamber|council|foundation|institute|network|fund|trust|agency|firm|law|attorneys|realty|investments|capital|"
    r"management|communications|media|strategies|solutions|international|tribe|band|rancheria|indians|hospital|"
    r"medical|health|energy|oil|gas|insurance|systems|technologies|technology|motors|studios|productions|"
    r"restaurant|club|center|centre|society|league|organization|alliance|conservancy|district|city|county|"
    r"university|college|school|church|services|partners|ventures|works|sales|farms|ranch|winery|airlines|"
    r"america|usa|california|pacific|western|national|american|united)\b", re.I)
PARTICLES = {"de", "la", "del", "van", "von", "der", "da", "di", "le", "du", "st", "st.", "mc", "mac", "bin", "al",
             "y", "dos", "das"}
ORG_TOKENS = set("""FIREFIGHTERS FIRE FIGHTERS PROFESSIONAL VALLEY ASSOCIATION COUNTY CITY DEMOCRATS REPUBLICANS CLUB
GROUP FUND COMMITTEE UNION PARTY COUNCIL COALITION ALLIANCE SOCIETY CENTER NETWORK CHAMBER FOUNDATION SCHOOL SCHOOLS
DISTRICT BOARD COMPANY SERVICES WORKERS EMPLOYEES TEACHERS OFFICERS NURSES ENGINEERS CONTRACTORS BUILDERS REALTORS
HOMEOWNERS TAXPAYERS CITIZENS RESIDENTS NEIGHBORS FRIENDS AMERICANS CALIFORNIANS PEOPLE VOTERS STUDENTS WOMEN BUSINESS
LEADERS ACTION POLITICAL LEGISLATIVE EDUCATION HEALTH CARE HOUSING DEVELOPMENT LAND WATER ENERGY POLICE SHERIFFS
DEPUTIES PEACE TRIBE TRIBAL BAND NATION INDIANS RANCHERIA HOSPITAL MEDICAL DENTAL INSURANCE BANK TRUST PARTNERS
ASSOCIATES LAW FIRM OFFICE OFFICES ENTERPRISES HOLDINGS PROPERTIES INVESTMENTS MANAGEMENT CONSULTING STRATEGIES
COMMUNICATIONS MEDIA FUTURE PROGRESS REFORM JUSTICE LIBERTY FREEDOM UNITED NATIONAL AMERICAN CALIFORNIA STATE
LOCAL REGIONAL WESTERN PACIFIC NORTHERN SOUTHERN BAY AREA INLAND EMPIRE COAST COASTAL CENTRAL VOICE VOICES
YOUNG ORGANIZATION ORGANIZING PROJECT CAMPAIGN MEASURE COUNTIES CITIES TOWN VILLAGE AFFILIATED ENTITIES""".split())
NOT_NAME = {"and", "the", "of", "for", "on", "to", "in", "at", "by", "with", "a", "an"}


def tidy_name(s):
    s = s.replace("“", '"').replace("”", '"').replace("’", "'").replace("‘", "'")
    s = re.sub(r'\s*"[A-Z][A-Za-z.\'\-]{1,15}(?: [A-Z][A-Za-z.\'\-]{1,15})?"\s*', " ", s)   # John "Jack" Hickey
    s = s.replace('"', "")                                                # Preserve Tracy / "No on Measure M"
    s = re.sub(r"\s*\((?:[A-Z][A-Za-z.&\- ]{1,30}|the [^)]{1,40}|ID[^)]*|I\.D\.[^)]*)\)\s*", " ", s)  # (CFLAG), (ID# ...)
    s = re.sub(r"^\s*(?:and|&)\s+", "", s, flags=re.I)
    s = re.sub(r"^\s*(?:its|their)\s+affiliated\s+entit(?:y|ies)\s+", "", s, flags=re.I)
    return _ws(s).strip(" ,;:.-–") + ("." if re.search(r"\b(?:Inc|Jr|Sr|Ltd|Corp|Co)\.$", _ws(s)) else "")


def person_like(s):
    """'Douglas R. Boyd, Sr.', 'Melody O. Ngaue-Tuuholoaki', 'Carla J Neal' look like one person's name."""
    s = TITLES.sub("", tidy_name(s))
    s = re.sub(r",?\s+(?:Jr|Sr|II|III|IV|Esq|M\.?D|Ph\.?D|CPA)\.?$", "", s, flags=re.I)
    toks = s.split()
    if not 2 <= len(toks) <= 5 or re.search(r"\d|&|/|@", s) or s.count(",") > 1:
        return False
    if COMMITTEE_WORDS.search(s) or BUSINESS_WORDS.search(s):
        return False
    for t in toks:
        tl = t.lower().strip(".,")
        if (tl in NOT_NAME and (len(tl) > 1 or t.islower())) or t.strip(".,").upper() in ORG_TOKENS:
            return False
        if tl in PARTICLES:
            continue
        if not re.fullmatch(r"[A-Z][A-Za-z'\-.]*|[A-Z]\.?", t.strip(",")):
            return False
    return sum(1 for t in toks if len(t.strip(".,")) > 1) >= 2


OFFICE_WORDS = re.compile(r"\b(?:Assembly|Senate|Governor|Mayor|Council|Supervisor|Trustee|School Board|Board of|"
                          r"Director|Sheriff|Judge|District Attorney|Treasurer|Controller|Clerk|Assessor|Auditor|"
                          r"Attorney General|Superintendent|Insurance Commissioner|Secretary of State|Lieutenant)\b", re.I)


def guess_kind(name):
    if person_like(name):
        return "person"
    # judge a committee by its own name, not by the sponsor named after it ('..., funded by Domaine Pacific Grove, LLC')
    name = re.split(r",?\s+(?:Sponsored|sponsored|(?:Primarily\s+|Major\s+)?[Ff]unded)(?:\s+and\s+Major\s+Funding)?\s+by\b",
                    name)[0]
    if re.search(r"\b(?:19[89]\d|20[0-3]\d)\b", name) and not re.search(r"\b(?:inc|llc|llp|corp)\b", name, re.I):
        return "committee"           # 'Gray for Assembly 2014', 'Rhonda Taylor Lakeside Union School Board 2020'
    if re.search(r"\s4\s", name) or (OFFICE_WORDS.search(name) and re.search(r"\b(?:for|elect|re-?elect)\b", name, re.I)):
        return "committee"
    if re.search(r"\b(?:inc|llc|llp|ltd|corp|corporation|company|l\.p|lp)\b\.?", name, re.I) and \
            not re.search(r"\bpac\b|political action|committee", name, re.I):
        return "business"
    if COMMITTEE_WORDS.search(name):
        return "committee"
    return "business"


def _split_and(chunk):
    """'California Republican Party and Douglas R. Boyd, Sr.' -> two; 'Harrison and Garcia for Director' -> one."""
    for sep in (r"\s+and\s+", r"\s+&\s+", r"\s*/\s*"):
        parts = re.split(sep, chunk)
        if len(parts) < 2:
            continue
        for i in range(1, len(parts)):
            left, right = sep_join(parts[:i], sep), sep_join(parts[i:], sep)
            if not left.strip() or not right.strip():
                continue
            lp, rp = person_like(left), person_like(right)
            if sep != r"\s+and\s+" and not (lp and rp):
                continue                # 'Calcagnie & Robinson, Inc.', 'Clerk/Recorder' stay whole
            if (lp or rp) and len(left.split()) > 1 and len(right.split()) > 1:
                return _split_and(left) + _split_and(right)
    return [chunk]


def sep_join(parts, sep):
    j = {r"\s+and\s+": " and ", r"\s+&\s+": " & ", r"\s*/\s*": "/"}[sep]
    return j.join(parts)


SEAT = re.compile(r"(?:Trustee\s+)?(?:Area|District|Dist\.|Seat|Division|Ward|Zone|Office)\s*(?:Number|No\.?|#)?\s*"
                  r"[A-Z0-9]{1,4}(?:,?\s*-?\s*(?:19|20)\d\d)?", re.I)    # ', District 1, 2018' after a committee name


def _suffix_chunks(chunks):
    """'James C. Ledford', 'Jr. and Committee to Re-elect Jim Ledford' -> 'James C. Ledford, Jr.', 'Committee ...';
    'Dave Cogdill', 'Jr. for Modesto City Council' -> one committee name."""
    out = []
    for c in chunks:
        m = re.match(r"(Jr|Sr|II|III|IV|Inc|Incorporated|LLC|Ltd|LLP|Corp|Corporation)\.?\s+(\S.*)$", c)
        if out and m and (m.group(1) in ("Jr", "Sr", "II", "III", "IV") or re.match(r"(?:and|&)\s+", m.group(2))):
            rest = m.group(2)
            if re.match(r"(?:and|&)\s+", rest, re.I):     # 'Mars', 'Incorporated and Peter Rowan'
                out[-1] += f", {m.group(1)}" + ("." if m.group(1) in ("Jr", "Sr", "Inc", "Ltd", "Corp") else "")
                rest = re.sub(r"^(?:and|&)\s+", "", rest, flags=re.I)
                if not re.fullmatch(r"(?:its\s+)?Affiliated\s+Entities", rest, re.I):
                    out.append(rest)
            else:
                out[-1] += ", " + c
            continue
        out.append(c)
    return out


def split_respondents(s):
    """Respondents named in a title, as [(name, role)] in title order."""
    s = (s or "").replace("–", "-").replace("—", "-")
    s = re.sub(r"\s*\bet\.? al\.?\s*$", "", s, flags=re.I)
    out = []
    for part in re.split(r"\s*;\s*", s):
        part = part.strip(" ,")
        if not part:
            continue
        chunks = [c.strip() for c in re.split(r",(?![^()]*\))", part)]
        # 'Robinson, Calcagnie & Robinson, Inc.' is one business: a part that ends in a corporate suffix and has
        # no list 'and' stays whole; 'Smith, John' (two single words) is a person written last name first.
        if len(chunks) > 1 and SUFFIX_ONLY.match(re.sub(r"^and\s+", "", chunks[-1], flags=re.I)) and \
                not re.search(r"\band\b", part, re.I) and not person_like(", ".join(chunks[:-1])):
            chunks = [part]
        if len(chunks) == 2 and all(re.fullmatch(r"[A-Z][A-Za-z'\-]+", c) for c in chunks):
            chunks = [f"{chunks[1]} {chunks[0]}"]
        # 'Casey, Gerry, Reed & Schenk', 'Allen, Curtis, Eisenberger & Affiliated Entities': a firm of surnames
        last = re.sub(r"\s*&\s*(?:its\s+)?Affiliated\s+Entities\s*$", "", chunks[-1], flags=re.I)
        if len(chunks) > 1 and all(re.fullmatch(r"[A-Z][A-Za-z'\-]+", c) for c in chunks[:-1]) and \
                re.fullmatch(r"[A-Z][A-Za-z'\-]+(?:\s*&\s*[A-Z][A-Za-z'\-]+)?", last) and \
                (last != chunks[-1] or "&" in last):
            chunks = [", ".join(chunks[:-1] + [last])]
        items = []          # [name, role]
        absorbing = False   # inside 'Sponsored by A, B and C' or ', a Coalition of Doctors, Dentists, ...'
        chunks = _suffix_chunks(chunks)
        for c in chunks:
            c = re.sub(r"^(?:and|&)\s+", "", c, flags=re.I).strip()
            if not c:
                continue
            if items and absorbing and not person_like(c) and guess_kind(c) != "committee":
                items[-1][0] += ", " + c
                continue
            absorbing = False
            if items and DESCRIBES.match(c) and guess_kind(items[-1][0]) != "person":
                items[-1][0] += ", " + c
                absorbing = True
            elif items and (SUFFIX_ONLY.match(c) or re.match(r"(?:Inc|Incorporated|LLC|L\.L\.C|Ltd|LLP|Corp|Co|P\.?C|"
                                                             r"L\.?P)\.?\s+(?:d\.?b\.?a|a\.?k\.?a|f\.?k\.?a)\b", c, re.I)):
                items[-1][0] += ", " + c
            elif items and ROLE_ONLY.match(c):
                items[-1][1] = (items[-1][1] + "; " if items[-1][1] else "") + c
            elif items and (ATTACH.match(c) or SEAT.fullmatch(c)):
                items[-1][0] += ", " + c
            elif items and person_like(items[-1][0]) and POSITION.search(c) and not COMMITTEE_WORDS.search(c):
                items[-1][1] = (items[-1][1] + ", " if items[-1][1] else "") + c      # position, agency
            elif items and len(c.split()) == 1 and not person_like(c) and c.isupper() and len(c) <= 6:
                items[-1][0] += ", " + c                                           # ', AFL-CIO', ', CTA'
            else:
                items.append([c, None])
        for name, role in items:
            name = re.sub(r"\s*(?:&|\band)\s+(?:its\s+)?Affiliated\s+Entities\s*$", "", name, flags=re.I)
            pieces = _split_and(name)
            for j, n in enumerate(pieces):
                n = tidy_name(n)
                if person_like(n):
                    n = TITLES.sub("", n).strip()
                if n and re.search(r"[A-Za-z]{2}", n):
                    out.append((n, role if j == len(pieces) - 1 else None))
    seen, uniq = set(), []
    for n, r in out:
        k = re.sub(r"[^A-Z0-9]", "", n.upper())
        if k not in seen:
            seen.add(k)
            uniq.append((n, r))
    return uniq


# Words a title split or a streamline form field can leave behind as if they were a respondent's name
NOT_A_NAME = re.compile(r"(?:GOV'?T\.?|GOVERNMENT)\s+CODE\b.*|.*\bSECTIONS?\s+VIOLATED\b.*|TOTAL\s+(?:ADMINISTRATIVE\s+)?"
                        r"PENALTY\b.*|(?:(?:LOCAL|STATE)\s+)?CANDIDATE(?:\s+AND\s+TREASURER)?|(?:ASSISTANT\s+)?TREASURER|"
                        r"(?:ITS\s+)?AFFILIATED\s+ENTITIES|CALIFORNIA|FPPC\.?\s*NOS?\.?|RESPONDENTS?|PENALTY|COUNTS?|"
                        r"PRINCIPAL\s+OFFICER|CONTROLLED\s+COMMITTEE|COMMITTEE|ET\s+AL\.?|DESCRIPTION\s+OF\s+VIOLATIONS?|"
                        r"STIPULATION|POSITIONS?\s*:.*|.*:\s*\d{5}\b.*|(?:ALSO|FORMERLY)\s+KNOWN\s+AS\b.*|"
                        r"(?:A\.K\.A\.|AKA|D/B/A|F/K/A|DOING\s+BUSINESS\s+AS)\s.*", re.I)
# the city and state under a respondent's name ('Mark Gorenberg' then 'San Francisco, California'): a place, not a
# respondent; one to three capitalized words, so 'Kaiser Foundation Health Plan, California' is not one
_STATES = ("Alabama|Alaska|Arizona|Arkansas|California|Calif\\.?|Colorado|Connecticut|Delaware|Florida|Georgia|Hawaii|"
           "Idaho|Illinois|Indiana|Iowa|Kansas|Kentucky|Louisiana|Maine|Maryland|Massachusetts|Michigan|Minnesota|"
           "Mississippi|Missouri|Montana|Nebraska|Nevada|New Hampshire|New Jersey|New Mexico|New York|North Carolina|"
           "North Dakota|Ohio|Oklahoma|Oregon|Pennsylvania|Rhode Island|South Carolina|South Dakota|Tennessee|Texas|"
           "Utah|Vermont|Virginia|Washington|West Virginia|Wisconsin|Wyoming|District of Columbia|"
           "CA|NV|AZ|NY|TX|WA|FL|IL|CO|UT|D\\.?C\\.?")
PLACE = re.compile(r"[A-Z][A-Za-z.'\-]*(?: [A-Z][A-Za-z.'\-]*){0,2},\s*(?:" + _STATES + r")\.?")
# words that open a piece of a name split at a comma ('..., with major funding by X', 'for Wulff Board ...',
# 'to December 2012'), or a line that is no name ('c/o Barbara Schmidt, CPA'): all lower case, not 'the'
FRAGMENT = re.compile(r"(?!the\b)[a-z/]+(?:\s.*)?|OF\s.*", re.S)
ROLE_TAIL = re.compile(r"(.*\S)\s*,\s*((?:(?:Local|State)\s+)?Candidate(?:\s+and\s+Treasurer)?|(?:Assistant\s+)?Treasurer|"
                       r"Principal\s+Officer)", re.I)


def real_names(names):
    """Respondents without the leftovers NOT_A_NAME matches, the city and state under a name (PLACE) and pieces of a
    name split at a comma (FRAGMENT); a role split off as its own item ('Kelli Moors', 'Candidate and Treasurer') or
    left on the name ('Manuel Cosme, Candidate') goes to the name's role. Names that are then the same are kept once,
    first place wins."""
    out, seen = [], set()
    for nm, role in names:
        bare = (nm or "").strip(" ,;:")
        # 'and, Norma Galindo', 'including Global Personals LLC', 'n the Matter of X' (a lost 'I'): the name after it
        bare = re.sub(r"^(?:and\b[\s,]*|including\s+|I?n\s+the\s+Matter\s+of\s+)", "", bare, flags=re.I).strip(" ,;:")
        town = bare.split(",")[0]
        if not bare or FRAGMENT.fullmatch(bare) or (PLACE.fullmatch(bare) and not COMMITTEE_WORDS.search(town)
                                                    and not BUSINESS_WORDS.search(town)):
            continue
        if bare.startswith("the "):
            bare = "The" + bare[3:]
        if NOT_A_NAME.fullmatch(bare.strip(".")):
            if out and not out[-1][1] and person_like(out[-1][0]) and ROLE_TAIL.fullmatch("x, " + bare.strip(".")):
                out[-1] = (out[-1][0], bare.strip("."))
            continue
        m = ROLE_TAIL.fullmatch(bare)
        if m and len(m.group(1).split()) >= 2:
            bare, role = m.group(1), role or m.group(2)
        k = re.sub(r"[^A-Z0-9]", "", bare.upper())
        if k and k not in seen:
            seen.add(k)
            out.append((bare, role))
    return out


def respondent_field(text):
    """Respondents as the streamline form lists them: 'RESPONDENT(S): A; B' -> [(A, role), (B, role)] (address
    lines left out; a role is what the form puts in parentheses after a name)."""
    m = re.search(r"(?im)^\s*RESPONDENT\(?S?\)?\s*:\s*(.+?)\s*(?:\n\s*\n|^\s*(?:POSITION|REPRESENTATION|JURISDICTION|"
                  r"ADDRESS|GOVERNMENT CODE|AGENCY|FILER)\b)", text or "", re.S | re.M)
    if not m:
        return []
    out = []                            # [(name, role)]
    for x in re.split(r"\s*;\s*|\s*\n\s*", m.group(1)):
        x = tidy_name(x)
        if re.match(r"\d|P\.?\s?O\.? Box", x, re.I) or re.search(r"\b(?:CA|California)\s+9\d{4}\b", x):
            break                       # the address under the name
        pm = re.fullmatch(r"\(([^()]{2,60})\)", x)
        if pm:                          # '(principal officer/treasurer)' on the line under a name
            if out and not out[-1][1]:
                out[-1] = (out[-1][0], pm.group(1))
            continue
        role = None
        rm = re.search(r"\s*\(([a-z][^()]{1,60})\)$", x)
        if rm:                          # 'Bryce Skolfield (treasurer/vice treasurer)'
            x, role = x[:rm.start()].strip(), rm.group(1)
        if len(x) > 2:
            out.append((x, role))
    return out[:8]


# ---------------------------------------------------------------- document text
# Some 2018-2021 forms embed a font without a Unicode map whose codes sit 29 below the characters they draw, so
# pdftotext gives '5HVSRQGHQW' for 'Respondent', '3HQDOW\\' for 'Penalty' and control characters for spaces, digits
# and punctuation. Typed-in values (names, amounts) are in an ordinary font on the same page, so a word is shifted
# back only when it holds such a control character or reads more like English shifted.
SHIFTED = re.compile(r"5HVSRQGHQW|&RPPLVVLRQ|3HQDOW\\|SHQDOW\\|9LRODWLRQ|&DPSDLJQ|\)LOHU|5HSRUW|6WDWHPHQW")
_GAP = " \t\n\r\x0c\x03"                # \x03 is the shifted space; \x0c stays a page break
_NUMBER = re.compile(r"[$(]?\d[\d,./:-]*[)%]?[.,;:]?|N/A")
_CAP = re.compile(r"[\x24-\x3d][\x44-\x5d]{2,}")   # a capital then small letters, both shifted: ')LOHU' = 'Filer'
_WORDS = set("""a i am an and any are as at be been both by do for from has have he herein hereby if in is it its me my
no not of on or so than that the their this to up upon was we were which will with all also above below each such other
may shall into under made file filed filer filers filing report reports reported reporting statement statements campaign
committee committees respondent respondents commission enforcement division political practices reform act violation
violations violated penalty penalties order ordered decision stipulation agree agrees agreed described matter hearing
administrative rights procedural contest waive voluntarily acknowledge receipt request resolve imposition monetary
specified paid amount dated print name sign signature chief executive director regulation authority granted effective
execution reviewed taken consideration comments regarding item executing agreement next regularly scheduled meeting soon
thereafter heard presented approved parties party final disposition identified front document notice submitted late
program streamline advertising mailing disclosure missing incorrect authorized disclaimer total proposed due date period
count counts tier one two three government code section sections case number representation required outstanding
connection now complainant fair fppc""".split())
_BIGRAMS = set("""th he in er an re on at en nd ti es or te of ed is it al ar st to nt ng se ha as ou io le ve co me de hi
ri ro ic ne ea ra ce li ch ll be ma si om ur ca el ta la ns di fo ho pe ec pr no ct us ac ot il tr ly nc et ut ss so rs un
lo wa ge ie wh ee wi em ad ol rt po we na ul ni ts mo ow pa im mi ai sh ir su id os iv ia am fi ci vi pl ig tu ev ld ry mp
fe bl ab gh ty op wo sa ay ex ke fr oo av ag if ap gr od bo sp rd do uc bu ei ov by rm ep tt oc fa ef cu rn sc gi da yo
cr cl du ga qu ue ff ba ey ls va um pp ua up lu go ht ru ug ds lt pi rc rr eg au ck ew mu br bi pt ak pu ui rg ib tl ny
ki rk ys ob mm fu ph og ms ye ud mb ip ub oi rl gu""".split())


def _english(w):
    """Share of a word's letter pairs that are common in English."""
    s = re.sub(r"[^a-z]", "", w.lower())
    pairs = [s[i:i + 2] for i in range(len(s) - 1)]
    return sum(p in _BIGRAMS for p in pairs) / len(pairs) if pairs else 0.0


def _unshift_word(w):
    ctrl = any("\x01" <= c <= "\x1f" for c in w)
    if not ctrl and (len(w) < 2 or any(not ("\x21" <= c <= "\x5d" or c == "\u00b6") for c in w) or _NUMBER.fullmatch(w)):
        return w                        # ordinary text: lowercase letters, amounts, dates, case numbers
    if not ctrl and len(w) >= 3 and set(w) == {"B"}:
        return "_" * len(w)             # a form's blank line
    dec = "".join(chr(ord(c) + 29) if "\x01" <= c <= "\x5d" else ("\u2019" if c == "\u00b6" else c) for c in w)
    if ctrl and re.fullmatch(r"\$?\d+(?:[,.]\d+)*", "".join(c for c in w if "\x21" <= c <= "\x5d")):
        return "".join(chr(ord(c) + 29) if c < "\x20" else c for c in w)   # '84\x19\x13\x18': typed digits, shifted digits
    if ctrl or re.search(r"[\[\]\\]", w) or _CAP.match(w):
        return dec                      # control characters, x/y/z or a shifted capital: shifted for sure
    core, orig = dec.strip(".,;:()\u2019").lower(), w.strip(".,;:()").lower()
    if core in _WORDS and orig not in _WORDS:
        return dec
    if re.fullmatch("[\x24-\x3d\u00b6]+", w):           # shifted capitals: 'FAIR' comes out as ')$,5'
        if re.fullmatch(r"[$\d,./()-]+", w):
            return w                    # an amount or a code
        return dec if len(core) >= 3 and _english(dec) >= 0.5 else w
    if "^" in dec or "`" in dec or not re.search("[a-z]", dec) or len(core) <= 2:
        return w                        # 'A' and 'C' would shift to ^ and `: an ordinary capitalized word
    return dec if _english(dec) > _english(w) + 0.2 else w


def unshift(text):
    if not text:
        return text
    if not SHIFTED.search(text):        # a stray shifted digit or space in an ordinary text: '84\x19\x13\x18' = '84605'
        return re.sub("[\x01-\x08\x0b\x0e-\x1f]", lambda m: chr(ord(m.group(0)) + 29), text)
    parts = re.split("([" + _GAP + "]+)", text)
    return "".join(p.replace("\x03", " ") if i % 2 else _unshift_word(p) for i, p in enumerate(parts))


_COMMON = {"the", "of", "and", "to", "in", "that", "this", "for", "by", "or", "is", "on", "be", "as"}


def garbled(body):
    """True for text that came out of the PDF as a cipher (fonts with no Unicode map that the shift above cannot
    undo): almost none of its words are 'the', 'of', 'and' and the like."""
    words = re.findall(r"[A-Za-z]+", body or "")      # English text has about 4 of them per 100 characters
    return sum(w.lower() in _COMMON for w in words) < 0.01 * len(_ws(body or ""))


def strip_pleading(text):
    """Drop the pleading paper's line numbers and page footers so sentences run on (and undo the shifted font)."""
    lines = [ln for ln in unshift(text or "").splitlines() if not re.fullmatch(r"\s*\d{1,2}\s*", ln)]
    return "\n".join(lines)


MONEY = r"\$\s?(\d{1,3}(?:,\s?\d{3})+|\d+)(?:\.(\d\d))?"
# a form's amount: with a dollar sign, or with a comma, or a plain figure that cannot be a cut-off code section
# (the Act's sections are 81000-91014, and the search index cuts '84200' to '8420' or '84')
AMOUNT = (r"(?:\$\s?(\d{1,3}(?:,\s?\d{3})+|\d+)(?:\.(\d\d))?|(\d{1,3}(?:,\s?\d{3})+|[1-7]\d{0,3})(?:\.(\d\d))?)"
          r"(?!\d|\.\d)")
PENALTY_PATTERNS = [
    # streamline and older short forms: 'Total Penalty: $600', 'MONETARY PENALTY: $400', 'TOTAL PENALTY $1,255'
    ("form", re.compile(r"(?:TOTAL\s*(?:ADMINISTRATIVE\s*|MONETARY\s*)?PENALTY|MONETARY\s+PENALTY|"
                        r"ADMINISTRATIVE\s+PENALTY|PENALTY\s+AMOUNT)\s*:?[\s_]*"
                        r"(?:[89]\d{4}(?:\.\d{1,2})?[\s,]+){0,12}"           # code sections printed in between
                        + AMOUNT, re.I)),
    ("form", re.compile(MONEY + r"\s*\n\s*MONETARY\s+PENALTY\s*:", re.I)),            # OCR put the amount first
    # the form field drawn after its label: '$600 Total Penalty: ____' or '1,200 Total Penalty: $____'
    ("form", re.compile(r"(?<![\d,.])" + AMOUNT + r"\s*\n?\s*Total\s*Penalty\s*:?\s*\$?\s*_{3,}", re.I)),
    ("form", re.compile(r"MONETARY\s+PENALTY\s*:[^:]{0,300}?\$?\s?(\d{1,3}(?:,\d{3})+|\d{2,6})\.(\d\d)\b", re.I)),
    # a table's 'TOTAL PROPOSED PENALTY' row: the largest figure in it (a form with two tables totals both above)
    ("form", re.compile(r"TOTAL\s*PROPOSED\s*PENALTY\s*:?[\s_]*(?:Penalty\*?\s*)?\$?\s?(\d{1,3}(?:,\s?\d{3})+|\d+)"
                        r"(?:\.(\d\d))?", re.I)),
    # mainline stipulations: 'agree to the Commission imposing upon them an administrative penalty in the amount
    # of Eighteen Thousand Dollars ($18,000)' / '... a total administrative penalty of $11,500'
    ("agreed", re.compile(r"(?:agrees?|agreed|stipulate[sd]?)\s+to\s+(?:the\s+)?(?:Commission\s+)?(?:imposing|imposition"
                          r"|the\s+imposition|pay(?:ing)?)[^$]{0,220}?(?:total\s+)?(?:administrative|monetary)\s+"
                          r"penalt(?:y|ies)\s+(?:in\s+the\s+(?:total\s+)?amount\s+of|totaling|totalling|of)\s+"
                          r"[^$]{0,120}?" + MONEY, re.I | re.S)),
    # decisions and default decisions: 'imposes an administrative penalty of $7,500 upon Respondents'
    ("ordered", re.compile(r"(?:imposes|imposing|impose|(?:is|are)\s+ordered\s+to\s+pay|shall\s+pay|is\s+assessed)\s+(?:upon\s+[^$]{0,80}?)?"
                           r"(?:an?\s+|the\s+)?(?:total\s+)?(?:administrative|monetary)\s+penalt(?:y|ies)\s+"
                           r"(?:in\s+the\s+(?:total\s+)?amount\s+of\s+|totaling\s+|of\s+)?[^$]{0,120}?" + MONEY,
                           re.I | re.S)),
    ("total", re.compile(r"total\s+(?:administrative\s+|agreed[- ]upon\s+|monetary\s+)?penalty\s+(?:of|in\s+the\s+amount\s+of|"
                         r"is|totaling)\s+[^$]{0,80}?" + MONEY, re.I | re.S)),
    ("agreed", re.compile(r"(?:agreed[- ]upon|stipulated)\s+penalty\s+(?:in\s+the\s+amount\s+)?of\s+[^$]{0,80}?" + MONEY,
                          re.I | re.S)),
    # 2003-era major donor forms: 'PENALTY: $800.00' / 'PENALTY: 400.00' (only when nothing above matched)
    ("bare", re.compile(r"\bPENALTY\s*:\s*(?:\$\s?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d\d))?|(\d{1,3}(?:,\d{3})+|\d+)\.(\d\d)\b)")),
]


def _amount(m):
    """Dollars from a match whose groups are (whole, cents) pairs, of which one pair took part."""
    g = m.groups()
    for i in range(0, len(g), 2):
        if g[i]:
            cents = g[i + 1] if i + 1 < len(g) else None
            return float(g[i].replace(",", "").replace(" ", "")) + (float("0." + cents) if cents else 0.0)
    return 0.0


def _row_max(src, pos):
    """The largest figure in the cells that follow a 'TOTAL PROPOSED PENALTY' label (the row's total)."""
    vals = []
    while True:
        t = re.match(r"\s*(?:\$\s?(\d{1,3}(?:,\s?\d{3})+|\d+)(?:\.\d\d)?|N/A|Penalty\s*\*?|\*(?!\s*=)|_+)", src[pos:pos + 80])
        if not t or not t.group(0).strip():
            break
        if t.group(1):
            vals.append(float(t.group(1).replace(",", "").replace(" ", "")))
        pos += t.end()
    return max(vals) if vals else 0.0


def find_penalty(text):
    """(dollars, the words it was read from) or (None, None). The first pattern family that matches wins; within
    a family the last match counts (the agreement and the order come after the discussion of other cases)."""
    t = re.sub(r"[ \t]+", " ", text or "")
    flat = _ws(t)
    for kind, pat in PENALTY_PATTERNS:
        src = t if kind in ("form", "bare") else flat
        hits = [m for m in pat.finditer(src)]
        if kind not in ("form", "bare"):    # amounts in the discussion of comparable cases come before 'agree to' sentences
            hits = [m for m in hits if not re.search(r"\bIn (?:the Matter of|FPPC Case|Case No)|\(?approved\b|"
                                                     r"\bcomparable\b|\bsimilar case", src[max(0, m.start() - 120):m.start()])
                    or re.match(r"\s*(?:is|are)\s+(?:recommended|justified|appropriate)", src[m.end():m.end() + 40])]
            # 'which carry a maximum total administrative penalty of $60,000': the ceiling, not the penalty
            hits = [m for m in hits if not re.search(r"\bmaximum\b", src[max(0, m.start() - 60):m.end()], re.I)]
        if hits:
            m = hits[0] if kind in ("form", "bare") else hits[-1]
            amt = _amount(m)
            if kind == "form" and re.match(r"TOTAL\s*PROPOSED", m.group(0), re.I):
                amt = _row_max(src, m.start() + re.match(r"TOTAL\s*PROPOSED\s*PENALTY\s*:?", m.group(0), re.I).end())
            if 0 < amt < 50_000_000:
                return amt, _ws(m.group(0))[:240]
    return None, None


WORDNUM = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen "
                                      "fourteen fifteen sixteen seventeen eighteen nineteen twenty".split())}
WORDNUM.update({"thirty": 30, "forty": 40, "fifty": 50, "sixty": 60})


def _num(s):
    s = s.lower().replace("-", " ")
    if s.isdigit():
        return int(s)
    parts = s.split()
    if all(p in WORDNUM for p in parts):
        return sum(WORDNUM[p] for p in parts)
    return None


VERBS = (r"failed|failing|accepted|accepting|made|making|received|receiving|used|using|filed|disclosed|reported|did not|"
         r"caused|causing|solicited|exceeded|sent|distributed|paid|spent|misreported|understated|overstated|omitted|"
         r"engaged|participated|influenced|attempted|maintained|commingled|laundered|reimbursed|returned|transferred|"
         r"neglected|purchased|expended|converted|personally used|misused|impermissibly|improperly|knowingly|"
         r"negligently|intentionally|gave|offered|lobbied|acted|voted|had|took|sought|concealed|aided|earmarked|"
         r"contributed|loaned|borrowed|issued|mailed|published|aired|placed")
VIOLATED = re.compile(r"(?:in violation of|violat(?:ed|ing|ion of))\s+(?:Government Code\s+)?(?:[Ss]ections?|§§?)\s+"
                      r"((?:[89]\d{4}(?:\.\d)?(?:\s*,?\s*(?:subdivisions?|subds?\.?)\s*(?:\([a-z0-9]+\)[,\s]*(?:and|or)?\s*)+)?"
                      r"[\s,;]*(?:and|or)?\s*)+)", re.I)
IN_VIOLATION = re.compile(r",?\s*in violation of\s+(?:Government Code\s+)?(?:[Ss]ections?|§§?)\s+[\d.]+"
                          r"(?:[^.;()]*?\([a-z0-9]+\))*[^.;()]*?(?:of the Government Code|(?=\s*\(\d+ counts?\))|(?=[,;]))",
                          re.I)
FORM_HEADER = re.compile(r"STIPULATION,?\s+DECISION\s+AND\s+ORDER\s*\n\s*((?:[^\n]{6,90}\n){0,2}?[^\n]{0,90}"
                         r"(?:(?:Violations?|VIOLATIONS?)[^\n]{0,40}(?:\n\s*\((?:Streamline|Streamlined)\s+Program\))?|"
                         r"\n\s*\((?:Streamline|Streamlined)\s+Program\)))", re.I)


DESC_LABEL = re.compile(r"DES\S{0,3}RIPT\S{0,3}ON\s+OF\s+VIOLA\s?\S{0,3}ON\S{0,3}\s*:", re.I)
LABEL_LINE = re.compile(r"[A-Z][A-Z ()'\u2019/.]{3,}:")
TABLE_WORD = re.compile(r"\$|[\d.,$ /-]+|-?\s*[A-Za-z]?'?|Tier|Count|Ct\.?|Statement|Penalty\*?|Reporting Period|Due Date|"
                        r"Date Filed|Amount", re.I)
BOILERPLATE = [(re.compile(r"MAJOR\s*D\S{0,2}N|FORM\s*461", re.I), "Major donor statement (Form 461) not filed on time"),
               (re.compile(r"LATE\s+CONTRIBUTION", re.I), "Late contribution(s) received or made and not reported on time"),
               (re.compile(r"GIFT", re.I), "Failure to disclose reportable gift(s) on a statement of economic interests"),
               (re.compile(r"STATEMENTS?\s*\(?S?\)?\s+OF\s+ECONOMIC", re.I), "Failure to timely file statement(s) of economic interests")]


def description(t):
    """The DESCRIPTION OF VIOLATION field of a short form; old scanned forms put it below the label or after
    other labels, and spell it in capitals."""
    m = DESC_LABEL.search(t or "")
    if not m:
        return None
    out, started = [], False
    for ln in t[m.end(): m.end() + 700].split("\n"):
        x = ln.strip()
        if not x:
            if started:
                break
            continue
        if LABEL_LINE.match(x) or TABLE_WORD.fullmatch(x):
            if started:
                break
            continue
        out.append(x)
        started = True
        if len(out) >= 4:
            break
    d = _ws(" ".join(out))
    if len(d) < 10:
        return None
    if sum(c.isupper() for c in d) > 0.6 * sum(c.isalpha() for c in d):
        for pat, canon in BOILERPLATE:      # the scanned capitals are often garbled: say it plainly
            if pat.search(d):
                return canon
        d = d[:1] + d[1:].lower()
    return d[:200]


def _clause(par):
    """Main clause of a count: 'Respondents A and B failed to file ..., in violation of ...' -> 'failed to file ...'."""
    p = _ws(par)
    m = re.search(r"\b(" + VERBS + r")\b", p)
    if m:
        p = p[m.start():]
    p = re.split(r",?\s+in violation of\b|,\s+by\s+(?!the\b)|\.\s", p)[0]
    # 'failed to file a semiannual statement for the July 1 through December 31, 2011, reporting period' -> the
    # same words for every period, so repeated counts collapse into one item with a tally
    p = re.sub(r",?\s+(?:for|covering)\s+the\s+[^;]*?(?:19|20)\d\d,?\s*(?:semi-?annual\s+|quarterly\s+)?"
               r"(?:reporting\s+)?periods?\b", "", p)
    p = re.sub(r",?\s+(?:on or about|on|by|between)\s+(?:[A-Z][a-z]+\s+\d{1,2},?\s+)?(?:19|20)\d\d\b.*$", "", p)
    return p.strip(" ,.;")


def sections_violated(flat, t=""):
    """Government Code sections the document says were violated, in order."""
    secs = []
    m = re.search(r"GOV(?:ERNMENT|\.?['\u2019]?T)\s+CODE\s+SECTION\(?S?\)?\s+VIOLATED\s*:?\s*([\d.,;()\sa-z&]+)", t or flat, re.I)
    if m:
        listed = re.findall(r"\b[89]\d{4}(?:\.\d)?\b", m.group(1))
        if len(listed) <= 3:        # longer lists are the form's check boxes, and the text does not say which are ticked
            secs += listed
    for m in VIOLATED.finditer(flat):
        secs += re.findall(r"\b[89]\d{4}(?:\.\d)?\b", m.group(1))
    out = []
    for x in secs:
        if x not in out:
            out.append(x)
    return out


def counts_and_summary(text, snippet=""):
    """Number of counts and a one-line summary of the violations, from the stipulation or decision text."""
    t = strip_pleading(text or "") or (snippet or "")
    flat = _ws(t)
    n = None
    m = re.search(r"NUMBER OF COUNTS\s*:?\s*-?\s*(\d+)", t, re.I)
    if m:
        n = int(m.group(1))
    m2 = re.search(r"(?:consists?|consisting) of\s+([A-Za-z\- ]{3,20}?|\d+)\s+(?:proposed\s+)?counts?\b", flat, re.I)
    if n is None and m2:
        n = _num(m2.group(1).strip())
    heads = {}
    for m in re.finditer(r"(?im)^\s*COUNTS?\s+(\d+)(?:\s*(?:-|–|&|and|through)\s*\d+)?\s*[:.\-–]?\s*(.*)$", t):
        k = int(m.group(1))
        rest = m.group(2).strip()
        if k not in heads and k < 200:
            heads[k] = (m.start(), m.end(), rest)
    if n is None and heads:
        n = max(heads)
    parts = []
    short_form = bool(DESC_LABEL.search(t)) or bool(re.search(r"\((?:Streamline|Streamlined)\s+Program\)", t[:1500], re.I))
    if short_form:
        m = FORM_HEADER.search(t[:2500])
        hdr = _ws(m.group(1)) if m and not re.search(r"FPPC|Complainant|Respondent", m.group(1)) else None
        d = description(t)
        shouting = hdr and sum(c.isupper() for c in hdr) > 0.6 * sum(c.isalpha() for c in hdr)
        if hdr and re.search(r"Program\)", hdr) and not (shouting and d):
            parts = [hdr]
        else:
            parts = [d] if d else ([hdr] if hdr else [])
    # modern stipulations title each count: 'Count 1: Failure to Timely Disclose Subvendor Payments'
    titled = {k: r for k, (_, _, r) in heads.items()
              if r and len(r) < 140 and r[0].isupper() and not re.match(r"(?:On|In|Between|From|During|"
                                                                          r"Respondents?|Beginning|As|The)\b", r)}
    if not parts and titled and len(titled) >= max(1, len(heads) // 2):
        parts = [titled[k] for k in sorted(titled)]
    if not parts:       # 'Charged Violation: Count 1 (advertising top contributor disclosures)'
        paren = {}
        for m in re.finditer(r"\bCount\s+(\d+)\s*\((?!Gov|Sec|Reg|\d|§)([A-Za-z][^()]{4,90})\)", flat):
            paren.setdefault(int(m.group(1)), m.group(2).strip())
        if paren:
            parts = [paren[k][0].upper() + paren[k][1:] for k in sorted(paren)]
            n = n or max(paren)
    if not parts:
        m = re.search(r"violated the (?:Political Reform )?Act(?: as follows)?(?:,)? by\s+(.+?)(?:\.\s+(?:All counts|These|"
                      r"Each|Respondents?|The)|\.\s*$)", flat, re.S)
        if m:
            parts = [IN_VIOLATION.sub("", _ws(m.group(1)))]
    if not parts and heads:
        ks = sorted(heads)
        for i, k in enumerate(ks):
            start = heads[k][1] - len(heads[k][2])
            end = heads[ks[i + 1]][0] if i + 1 < len(ks) else min(len(t), start + 1200)
            c = _clause(t[start:end][:1200])
            if c:
                parts.append(c[:160])
    if not parts:
        d = description(t)
        if d:
            parts = [d]
    if not parts:
        m = FORM_HEADER.search(t)
        if m and not re.search(r"FPPC|Complainant|Respondent", m.group(1)):
            parts = [_ws(m.group(1))]
    # repeated identical counts read better as one item with a tally
    tally = Counter(re.sub(r"\b(?:an?\s+)?(?:19|20)\d\d(?:\s*-\s*(?:19|20)?\d\d)?\s+(?=[A-Z])", "", p.rstrip("."))
                    for p in parts)
    items = [f"{p} (x{c})" if c > 1 else p for p, c in tally.items()]
    secs = sections_violated(flat, t)
    summary = "; ".join(items)
    if len(summary) > 230:
        summary = summary[:227].rsplit(" ", 1)[0].rstrip(",;") + "..."
    if secs:
        summary = (summary + " " if summary else "") + "(Gov. Code " + ", ".join(secs[:5]) + ")"
    if n and summary:
        summary = f"{n} count{'s' if n != 1 else ''}: {summary}"
    elif n:
        summary = f"{n} count{'s' if n != 1 else ''}"
    return n, summary or None


def position_of(text):
    """'City Manager, City of Anaheim' from a streamline form's POSITION and JURISDICTION lines."""
    t = text or ""
    vals = []
    for label in ("POSITION", "JURISDICTION"):
        m = re.search(r"\b" + label + r"\s*:[ \t]*([^\n]*)", t, re.I)
        if not m:
            continue
        v = re.split(r"\s+[A-Z][A-Z()/ ]{3,}:", m.group(1))[0]          # a snippet runs on into the next label
        v = _ws(v.replace("_", " ")).strip(" ,;")
        if not v or v.lower() in ("n/a", "na", "not applicable", "none") or re.search(r"\bof$", v) or \
                re.match(r"(?:REPRESENTATION|GOVERNMENT CODE|STATEMENT)", v, re.I):
            continue
        vals.append(v)
    return ", ".join(vals)[:160] or None


ID_PAT = re.compile(r"\(?\s*(?:Committee\s+|Filer\s+|FPPC\s+)?(?:I\.?D\.?|Identification)\s*(?:No\.?|Number|Nos?\.|#)?\s*:?"
                    r"\s*#?\s*(\d{6,7})\s*\)?", re.I)


def committee_ids(text, names):
    """{respondent name: CAL-ACCESS committee id} where the document gives an id right after that name."""
    flat = _ws(strip_pleading(text or "")).upper()
    keys = {n: re.sub(r"[^A-Z0-9]+", " ", n.upper()).strip() for n in names}
    out = {}
    for m in ID_PAT.finditer(flat):
        cid = m.group(1)
        before = re.sub(r"[^A-Z0-9#]+", " ", flat[max(0, m.start() - 160):m.start()]).strip()
        best = None
        for n, k in keys.items():
            if not k:
                continue
            i = before.rfind(k)
            if i >= 0 and (best is None or i + len(k) > best[1]):
                best = (n, i + len(k))
        if best and len(before) - best[1] < 60 and best[0] not in out:
            out[best[0]] = cid
    return out


KIND_HINTS = [
    ("committee", re.compile(r"\((?:the\s+)?[\"“](?:Respondent\s+)?(?:Committee|Party|PAC|Club)[\"”]\)|"
                             r"\bis\s+an?\s+(?:[a-z\- ]{0,40})?committee\b", re.I)),
    ("business", re.compile(r"\((?:the\s+)?[\"“](?:Respondent\s+)?(?:law\s+firm|Firm|Company|Corporation|Business|"
                            r"Employer|Union|Association|Bank)[\"”]\)|\b(?:is|was)\s+an?\s+(?:[a-z\- ]{0,30})?"
                            r"(?:law firm|company|corporation|business|limited liability|partnership|firm|union|"
                            r"association|nonprofit|non-profit)\b", re.I)),
]


def kind_hints(text, names):
    """Kind overrides from how the document introduces a respondent: 'Respondent Richardson Patel (the "law firm")'."""
    flat = _ws(strip_pleading(text or ""))
    out = {}
    for n in names:
        i = flat.upper().find(n.upper())
        if i < 0:
            continue
        after = flat[i + len(n): i + len(n) + 90]
        for kind, pat in KIND_HINTS:
            if pat.search(after):
                out[n] = kind
                break
    return out


def pdftotext(pdf, txt):
    """Text of a PDF (cached next to the others). pdftotext runs as its own process with a time limit."""
    if os.path.exists(txt):
        with open(txt, encoding="utf-8", errors="replace") as f:
            return f.read()
    try:
        subprocess.run(["pdftotext", "-q", "-enc", "UTF-8", pdf, txt + ".part"], timeout=120, check=False,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if not os.path.exists(txt + ".part"):
            open(txt + ".part", "w").close()
        os.replace(txt + ".part", txt)
    except subprocess.TimeoutExpired:
        return ""
    with open(txt, encoding="utf-8", errors="replace") as f:
        return f.read()


# ---------------------------------------------------------------- listing -> cases
def listing(raw, facet="fines"):
    """Every saved search result of one facet as a dict, de-duplicated by URL: the saved pages first, then the
    results kept from earlier passes (known.tsv)."""
    docs, seen = [], set()
    found = [r for p in sorted(glob.glob(os.path.join(raw, "search", facet, "page-*.html"))) for r in read_page(p)[0]]
    for url, title, snippet in found + read_known(raw, facet):
        if url in seen:
            continue
        seen.add(url)
        if facet == "letters":
            m = re.match(r"\s*(.*?)\s+(?:re|Re|RE)\b\.?:?\s*(.*)$", title)
            kind_doc = (m.group(1) if m else "Letter").strip()
            rest = m.group(2) if m else title
            nums = case_numbers(rest)
            resp = re.sub(r"^.*?(?:FPPC\s+(?:Case\s+)?Nos?\.?\s*)?[\d/\-, and]+;?\s*", "", rest, count=1) if nums else rest
            dtype = kind_doc.lower()
        else:
            resp, nums, dtype = split_title(title, url)
        if not nums:
            nums = case_numbers(" ".join(re.findall(r"FPPC\s+(?:Case\s+)?(?:No|Number|NUMBER)\.?:?\s*([\d/\-]+)",
                                                    snippet, re.I)))[:1]
        y, mo = url_date(url)
        docs.append(dict(url=url, title=title, snippet=snippet, respondents=resp, case_nos=nums,
                         case_no=nums[0] if nums else None, doc_type=dtype, year=y, month=mo, facet=facet))
    return docs


PREFER = {"stipulation": 0, "decision": 1, "default": 2, "unlabeled": 3, "settlement": 4}


def snippet_penalty(d):
    return find_penalty(d["snippet"])[0] if d.get("snippet") else None


def _resp_keys(d):
    """Respondent names as bare letters, without initials and numbers: 'Preston H. Wisner' -> 'PRESTONWISNER',
    'Lewis for Water Board 2013' -> 'LEWISFORWATERBOARD'."""
    return {re.sub(r"[^A-Z]", "", re.sub(r"\b[A-Za-z]\b\.?", "", n).upper())
            for n, _ in split_respondents(d["respondents"])} - {""}


def _same_respondents(k1, k2):
    """Two documents name the same respondents: a shared name, or one name the start of the other ('EBAY',
    'EBAYINC'; a title without commas runs its names together)."""
    for a in k1:
        for b in k2:
            short, long_ = (a, b) if len(a) <= len(b) else (b, a)
            if short == long_ or (len(short) >= 4 and long_.startswith(short)) or (len(short) >= 10 and short in long_):
                return True
    return False


def choose(docs):
    """case key -> (the document that states the penalty, every document of the case). A document without a
    case number is a case of its own (keyed by its URL). Documents under one number that name none of the same
    respondents are separate cases (a mistyped number, or a batch of annual-fee cases): keys '15/1412 (2)'."""
    by_num = defaultdict(list)
    for d in docs:
        by_num[d["case_no"] or "url:" + d["url"]].append(d)
    by_case = {}
    for c, ds in by_num.items():
        groups = []                     # [(respondent keys, docs)]
        for d in sorted(ds, key=lambda d: (PREFER.get(d["doc_type"], 9), d["url"])):
            k = _resp_keys(d)
            for g in groups:
                if not k or not g[0] or _same_respondents(k, g[0]):
                    g[0].update(k)
                    g[1].append(d)
                    break
            else:
                groups.append((set(k), [d]))
        merged = True
        while merged and len(groups) > 1:   # a later document can join two groups that looked apart
            merged = False
            for i in range(len(groups)):
                for j in range(i + 1, len(groups)):
                    if _same_respondents(groups[i][0], groups[j][0]):
                        groups[i][0].update(groups[j][0])
                        groups[i][1].extend(groups.pop(j)[1])
                        merged = True
                        break
                if merged:
                    break
        for i, (_, gd) in enumerate(groups):
            by_case[c if i == 0 else f"{c} ({i + 1})"] = gd
    out = {}
    for c, ds in by_case.items():
        cand = [d for d in ds if d["doc_type"] in PREFER]
        if not cand:
            continue
        # the stipulation, else the decision, else the default decision; of several, the latest meeting and
        # the one whose search snippet shows a penalty (an 'Updated Stipulation' replaces the first one)
        best = min(cand, key=lambda d: (PREFER[d["doc_type"]], -(d["year"] or 0), -(d["month"] or 0),
                                        snippet_penalty(d) is None, len(d["url"])))
        out[c] = (best, ds)
    return out


def pdf_paths(raw, url):
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", url.rsplit("/", 1)[-1])[:80]
    h = hashlib.sha1(url.encode()).hexdigest()[:10]
    stem = f"{h}_{base[:-4] if base.lower().endswith('.pdf') else base}"
    return os.path.join(raw, "pdf", stem + ".pdf"), os.path.join(raw, "text", stem + ".txt")


def decision_year(best):
    return best["year"] or case_year(best["case_no"]) or 0


def done(raw, url, pdf, keep_pdfs=False):
    """Record a read PDF (size and SHA-1, in RAW_DIR/pdf_index.tsv) and drop it unless asked to keep it: the
    stipulations average about 2 MB, about 10 GB for every case, while their text is about 40 KB."""
    with open(pdf, "rb") as f:
        data = f.read()
    with open(os.path.join(raw, "pdf_index.tsv"), "a") as f:
        f.write(f"{url}\t{len(data)}\t{hashlib.sha1(data).hexdigest()}\t{time.strftime('%Y-%m-%d %H:%M:%S')}\n")
    if not keep_pdfs:
        os.remove(pdf)


def fetch_pdfs(raw, since=None, log=print, keep_pdfs=False):
    docs = listing(raw, "fines")
    cases = choose(docs)
    # cases from `since` on first, then older ones; in each part the cases whose search snippet does not show the
    # penalty come first (newest first), so every request is likely to add a penalty
    first = since or 2015
    order = sorted(cases.values(), key=lambda bd: (decision_year(bd[0]) < first, snippet_penalty(bd[0]) is not None,
                                                    -decision_year(bd[0]), bd[0]["url"]))
    todo = [b for b, _ in order if not since or decision_year(b) >= since]
    have = sum(1 for b in todo if os.path.exists(pdf_paths(raw, b["url"])[1]))
    log(f"documents listed: {len(docs):,}; cases with a stipulation or decision: {len(cases):,}; to fetch"
        f"{' from ' + str(since) if since else ''}: {len(todo):,} ({have:,} on disk already); about "
        f"{(len(todo) - have) * (PAUSE + 0.4) / 3600:.1f} h at one request every {PAUSE:.0f} s")
    os.makedirs(os.path.join(raw, "pdf"), exist_ok=True)
    os.makedirs(os.path.join(raw, "text"), exist_ok=True)
    st = Counter()
    for i, b in enumerate(todo, 1):
        pdf, txt = pdf_paths(raw, b["url"])
        if os.path.exists(txt):
            text = pdftotext(pdf, txt)          # read before: the text is kept, the PDF need not be
        else:
            if os.path.exists(pdf + ".missing"):
                st["missing"] += 1
                continue
            if not os.path.exists(pdf):
                if not get(raw, b["url"], pdf, log=log):
                    open(pdf + ".missing", "w").close()
                    st["missing"] += 1
                    continue
                st["fetched"] += 1
            text = pdftotext(pdf, txt)
            done(raw, b["url"], pdf, keep_pdfs)
        st["pdf"] += 1
        if len(_ws(text)) < 200:
            st["no text"] += 1
        pen = find_penalty(strip_pleading(text))[0] or snippet_penalty(b)
        st["with penalty"] += pen is not None
        if i % 50 == 0 or i == len(todo):
            status = dict(time=time.strftime("%Y-%m-%d %H:%M:%S"), cases=len(cases), to_fetch=len(todo), done=i,
                          year=decision_year(b), **st)
            with open(os.path.join(raw, "status.json"), "w") as f:
                json.dump(status, f)
            log(f"  {i:,}/{len(todo):,} cases (now at {decision_year(b)}): {st['fetched']:,} PDFs fetched, "
                f"{st['with penalty']:,} with a penalty, {st['no text']:,} without text, {st['missing']:,} missing")
    pending = len(cases) - len(todo)
    log(f"PDF pass done: {st['pdf']:,} documents read, {st['with penalty']:,} with a penalty"
        + (f"; {pending:,} cases before {since} pending (run fetch again without --since)" if pending else ""))


def status(raw):
    docs = listing(raw, "fines")
    cases = choose(docs)
    have = sum(1 for b, _ in cases.values() if os.path.exists(pdf_paths(raw, b["url"])[1]))
    by_year = Counter(decision_year(b) for b, _ in cases.values())
    got = Counter(decision_year(b) for b, _ in cases.values() if os.path.exists(pdf_paths(raw, b["url"])[1]))
    print(f"search results saved: {len(docs):,}; cases with a stipulation or decision: {len(cases):,}; "
          f"documents read: {have:,}")
    for y in sorted(by_year, reverse=True):
        print(f"  {y or 'year?'}: {by_year[y]:>5,} cases, {got[y]:>5,} read")
    p = os.path.join(raw, "status.json")
    if os.path.exists(p):
        print("last progress line:", open(p).read())


# ---------------------------------------------------------------- stage
def table(con, name, cols, rows, types=None):
    """Write rows to a new DuckDB table in one step; columns not in types are text."""
    import pandas as pd
    types = types or {}
    df = pd.DataFrame(rows, columns=cols)
    con.register("rows_df", df)
    sel = ", ".join(f"CAST({c} AS {types.get(c, 'VARCHAR')}) AS {c}" for c in cols)
    con.execute(f"CREATE TABLE {name} AS SELECT {sel} FROM rows_df")
    con.unregister("rows_df")


def stage(raw, out, log=print):
    import duckdb
    docs = listing(raw, "fines")
    cases = choose(docs)
    letters = listing(raw, "letters") if (glob.glob(os.path.join(raw, "search", "letters", "page-*.html"))
                                          or os.path.exists(known_path(raw, "letters"))) else []
    case_rows, resp_rows, doc_rows = [], [], []
    chosen = set()
    used = set()
    st = Counter()
    for key, (b, ds) in sorted(cases.items()):
        chosen.add(b["url"])
        pdf, txt = pdf_paths(raw, b["url"])
        text = ""
        if os.path.exists(txt):
            text = open(txt, encoding="utf-8", errors="replace").read()
        elif os.path.exists(pdf):
            text = pdftotext(pdf, txt)
        body = strip_pleading(text)
        has_text = len(_ws(body)) >= 200
        pen, ptxt = find_penalty(body) if has_text else (None, None)
        pfrom = "pdf" if pen is not None else None
        if pen is None:
            pen, ptxt = find_penalty(b["snippet"])
            pfrom = "snippet" if pen is not None else None
        n, summary = counts_and_summary(body if has_text else "", b["snippet"])
        if not summary and has_text is False:
            n, summary = counts_and_summary("", b["snippet"])
        # an exhibit carries the counts for older cases whose stipulation does not list them
        if not summary:
            for d in ds:
                if d["doc_type"] == "exhibit" and d["snippet"]:
                    n2, s2 = counts_and_summary(d["snippet"])
                    if s2:
                        n, summary = n2, s2
                        break
        y, mo, dfrom = b["year"], b["month"], "url"
        if mo is None:
            ty, tm = text_date(body or b["snippet"])
            if ty and (not y or abs(ty - y) <= 1):
                y, mo, dfrom = ty, tm, "text"
        if not y:
            y, dfrom = case_year(b["case_no"]), "case number"
        if os.path.exists(txt) or os.path.exists(pdf):      # the PDF itself is deleted once its text is out
            status_ = "ok" if pen is not None else ("no text" if not has_text else
                                                    "garbled text" if garbled(body) else "no penalty found")
        elif os.path.exists(pdf + ".missing"):
            status_ = "pdf missing" if pen is None else "ok"
        else:
            status_ = "pdf pending" if pen is None else "ok"
        st[status_] += 1
        names = split_respondents(b["respondents"])
        field = respondent_field(body or b["snippet"])
        if field and (not names or (len(field) > len(names) and all(len(f.split()) <= 8 for f, _ in field))):
            names = field
        names = real_names(names)
        hints = kind_hints(body, [nm for nm, _ in names]) if has_text else {}
        ids = committee_ids(body, [nm for nm, _ in names]) if has_text else {}
        case_no, case_nos = key, list(b["case_nos"])
        if key.startswith("url:"):         # no number in the title: the one the document gives, if any
            found = case_numbers(" ".join(re.findall(r"FPPC\s+(?:Case\s+)?(?:No|Nos|Number)\.?:?\s*([\d/\-]+)",
                                                     body or b["snippet"], re.I)[:1]))
            case_no = found[0] if found else "no number: " + b["url"].rsplit("/", 1)[-1][:60]
            if case_no in cases or case_no in used:
                case_no += " (2)"
            case_nos = found
        used.add(case_no)
        for i, (nm, role) in enumerate(names, 1):
            kind = guess_kind(nm)
            if hints.get(nm) and not (kind == "person" and hints[nm] == "committee"):
                kind = hints[nm]
            if ids.get(nm) and kind != "person":
                kind = "committee"
            resp_rows.append((case_no, i, nm, role, kind, ids.get(nm) if kind == "committee" else None))
        case_rows.append((case_no, ", ".join(case_nos) or None, "fine", b["title"], b["doc_type"], b["url"], y, mo,
                          f"{y:04d}-{mo:02d}-01" if y and mo else None, dfrom if y else None, pen, pfrom, ptxt, n,
                          summary, position_of(body or b["snippet"]), b["respondents"], len(names), len(ds), status_))
    for d in docs:
        doc_rows.append((d["case_no"], ", ".join(d["case_nos"]) or None, "fine", d["title"], d["doc_type"], d["url"],
                         d["year"], d["month"], d["url"] in chosen, _ws(d["snippet"])[:4000]))
    # no-fine case resolutions (warning, advisory and no-action letters): one case per letter, no penalty
    seen_letter = set()
    for d in letters:
        c = d["case_no"] or "url:" + d["url"]
        doc_rows.append((d["case_no"], ", ".join(d["case_nos"]) or None, "letter", d["title"], d["doc_type"], d["url"],
                         d["year"], d["month"], True, _ws(d["snippet"])[:4000]))
        if c in seen_letter or c in cases:
            continue
        seen_letter.add(c)
        names = real_names(split_respondents(d["respondents"]))
        for i, (nm, role) in enumerate(names, 1):
            resp_rows.append((c, i, nm, role, guess_kind(nm), None))
        y, mo = d["year"], d["month"]
        case_rows.append((c, ", ".join(d["case_nos"]) or None, "letter", d["title"], d["doc_type"], d["url"], y, mo,
                          f"{y:04d}-{mo:02d}-01" if y and mo else None, "url" if y else None, None, None, None, None,
                          d["doc_type"].capitalize() if d["doc_type"] else None, None, d["respondents"], len(names), 1,
                          "letter"))
    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)
    table(con, "cases", ["case_no", "case_nos", "kind", "title", "doc_type", "url", "year", "month", "date", "date_from",
                         "penalty", "penalty_from", "penalty_text", "counts", "summary", "position", "respondents",
                         "n_respondents", "n_docs", "status"], case_rows,
          {"year": "INTEGER", "month": "INTEGER", "date": "DATE", "penalty": "DOUBLE", "counts": "INTEGER",
           "n_respondents": "INTEGER", "n_docs": "INTEGER"})
    table(con, "respondents", ["case_no", "seq", "name", "role", "kind", "committee_id"], resp_rows, {"seq": "INTEGER"})
    table(con, "documents", ["case_no", "case_nos", "kind", "title", "doc_type", "url", "year", "month", "chosen",
                             "snippet"], doc_rows, {"year": "INTEGER", "month": "INTEGER", "chosen": "BOOLEAN"})
    nc, npen, tot = con.execute("SELECT count(*), count(penalty), sum(penalty) FROM cases WHERE kind = 'fine'").fetchone()
    log(f"search results: {len(docs):,} fine documents, {len(letters):,} no-fine letters")
    log(f"fine cases: {nc:,}; with a penalty: {npen:,} (${tot or 0:,.0f}); by status: {dict(st)}")
    for k, n in con.execute("SELECT kind, count(*) FROM respondents GROUP BY 1 ORDER BY 2 DESC").fetchall():
        log(f"  respondents, {k}: {n:,}")
    for y, c, p, t in con.execute("""SELECT year, count(*), count(penalty), sum(penalty) FROM cases WHERE kind = 'fine'
                                     GROUP BY 1 ORDER BY 1 DESC""").fetchall():
        log(f"  {y}: {c:>5,} cases, {p:>5,} with a penalty, ${t or 0:>12,.0f}")
    con.close()


def main(argv=None):
    a = list(argv or sys.argv[1:])
    if len(a) < 2 or a[0] not in ("fetch", "stage", "status"):
        raise SystemExit(__doc__)
    cmd, raw = a[0], a[1]
    if cmd == "status":
        return status(raw)
    if cmd == "stage":
        if len(a) < 3:
            raise SystemExit(__doc__)
        return stage(raw, a[2])
    os.makedirs(raw, exist_ok=True)
    log = log_to(os.path.join(raw, "fetch.log"))
    since = int(a[a.index("--since") + 1]) if "--since" in a else None
    try:
        if "--refresh" in a:
            remember_pages(raw, "fines", log)
            if "--letters" in a:
                remember_pages(raw, "letters", log)
        fetch_pages(raw, "fines", log)
        if "--letters" in a:
            fetch_pages(raw, "letters", log)
        if "--pages-only" not in a:
            fetch_pdfs(raw, since, log, keep_pdfs="--keep-pdfs" in a)
    except Blocked as e:
        log(f"BLOCKED, stopping: {e}")
        raise SystemExit(3) from None
    log("fetch done")


if __name__ == "__main__":
    main()
