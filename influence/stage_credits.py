"""State tax credits and school construction grants, fetched and staged as ties (one row per tie).

    python -m influence.stage_credits fetch RAW_DIR [--only film,compete,schools]
    python -m influence.stage_credits stage RAW_DIR credits.duckdb

Sources (official, no key):
  film      film.ca.gov, the approved projects list the law requires: one row per project and season, with the company and
            the credit set aside for it. The page is the current list; projects that withdrew are not on it.
  compete   business.ca.gov, California Competes: the awardee list (every credit since June 2014, with the part taken back so
            far), the grant awardee list, and the committee agendas, used only for the date and reason of a take-back.
  schools   data.ca.gov, School Facility Program (Office of Public School Construction): one row per application.

What the amounts are:
  credited    government -> company. A tax credit approved or set aside. It is a ceiling, not a payment.
  taken_back  government -> company. The part of an approved credit or grant that was later cancelled or recaptured. Most of
              it was never earned or claimed, so it is not money the company paid back. Keep it apart from `credited`: links
              are summed per pair and type.
  awarded     government -> recipient. California Competes grants, and school construction grants apportioned.
In the school file the state's grant is State_Share_of_Funding + Site_Acquisition + Financial_Hardship. The *_Application
columns are what was applied for (a preliminary and a final application of one project both count there), and
CSFA_Lease_Amount and CTEFP_Loan_Amount are repaid by the school, so none of them is added.
"""
import argparse
import csv
import html
import json
import os
import re
import subprocess
import time
from collections import Counter, defaultdict
from datetime import date, datetime

import duckdb

UA = "Mozilla/5.0 (compatible; data-refresh)"
FILM_URL = "https://film.ca.gov/film-and-television-tax-credit-program-approved-projects-list/"
CREDIT_URL = "https://business.ca.gov/awardee-list/"
GRANT_URL = "https://business.ca.gov/grant-awardee-list/"
PUBS_URL = "https://business.ca.gov/about/publication/"
SFP_ID = "8080bb19-a63b-47e3-82d3-7451d119e27f"
SFP_API = f"https://data.ca.gov/api/3/action/datastore_search?resource_id={SFP_ID}&limit=0"
SFP_DUMP = f"https://data.ca.gov/datastore/dump/{SFP_ID}?bom=true"
SFP_URL = "https://data.ca.gov/dataset/opsc-open-data"
HOSTS = ("film.ca.gov", "business.ca.gov", "data.ca.gov")

CFC = "California Film Commission"
GOBIZ = "Governor’s Office of Business and Economic Development (GO-Biz)"      # the curly mark is how the graph spells it
OPSC = "Office of Public School Construction"
FILM_HEAD = ["Fiscal Year", "Production Title", "Company Name", "Production Type", "Independent or Non-Independent",
             "Qualified Expenditures", "Credit Allocation", "Credit Allocation Date"]
COLS = ("src src_kind src_first src_city src_state src_id dst dst_kind dst_first dst_city dst_state dst_id "
        "type amount date category note filing url n").split()


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---- download ---------------------------------------------------------------------------------------------------

def get(url, dest, good):
    """One request, no redirects, only to the hosts above. The old file stays unless good(new file) is true."""
    if url.startswith("//"):
        url = "https:" + url
    if re.sub(r"^https://([^/]+)/.*", r"\1", url) not in HOSTS:
        log("SKIPPED, not an allowed host:", url[:120])
        return False
    part = dest + ".part"
    r = subprocess.run(["curl", "-sSf", "--retry", "3", "--retry-delay", "10", "--max-time", "600", "--max-filesize", "100000000",
                        "-A", UA, "-w", "%{http_code}", "-o", part, url], capture_output=True, text=True)
    time.sleep(1)
    why = None
    if r.returncode or r.stdout != "200":
        why = f"{r.stdout} {r.stderr.strip()[:150]}"
    else:
        try:
            why = None if good(part) else "the content is not what was expected"
        except (ValueError, KeyError, AttributeError, TypeError) as e:
            why = f"unreadable: {e}"
    if why:
        log("FAILED, old file kept:", url[:120], why)
        if os.path.exists(part):
            os.remove(part)
        return False
    os.replace(part, dest)
    log("ok", os.path.basename(dest), os.path.getsize(dest))
    return True


def read(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def is_pdf(path):
    with open(path, "rb") as f:
        return f.read(5) == b"%PDF-"


def data_url(page):
    """The address the page itself loads its table from."""
    m = re.search(r'"data_request_url":("[^"]+")', page)
    return json.loads(m.group(1)) if m else None


def agenda_links(page):
    """[(date, url)] of the California Competes committee agendas. The page lists other committees further down."""
    out, started = [], False
    for href, text in re.findall(r'<a\b[^>]*?href="([^"]+)"[^>]*>(.*?)</a>', page, re.S | re.I):
        text = clean(re.sub(r"<[^>]+>", " ", text))
        m = re.match(r"([A-Z][a-z]+ \d{1,2}, \d{4}) Committee Meeting", text)
        if not m:
            if started and ".pdf" in href.lower():
                break
            continue
        started = True
        if "Agenda" in text and "Minutes" not in text:
            out.append((datetime.strptime(m.group(1), "%B %d, %Y").date(), html.unescape(href)))
    return out


def fetch(raw, only):
    os.makedirs(raw, exist_ok=True)
    p = lambda name: os.path.join(raw, name)
    ok = True
    if "film" in only:
        old = len(film_table(read(p("film.html")))) if os.path.exists(p("film.html")) else 500
        ok &= get(FILM_URL, p("film.html"), lambda f: len(film_table(read(f))) >= old * 0.9)
    if "compete" in only:
        for name, url, least in (("credits", CREDIT_URL, 1000), ("grants", GRANT_URL, 15)):
            if not get(url, p(name + ".html"), lambda f: data_url(read(f))):
                ok = False
                continue
            ok &= get(data_url(read(p(name + ".html"))), p(name + ".json"), lambda f: len(json.loads(read(f))) >= least)
        if get(PUBS_URL, p("publications.html"), lambda f: len(agenda_links(read(f))) > 10):
            os.makedirs(p("agendas"), exist_ok=True)
            for day, url in agenda_links(read(p("publications.html"))):
                dest = p(f"agendas/{day}.pdf")
                if not os.path.exists(dest) or (date.today() - day).days < 120:    # a recent agenda may still be revised
                    ok &= get(url, dest, is_pdf)
        else:
            ok = False
    if "schools" in only:
        ok &= get(SFP_API, p("schools.json"), lambda f: json.loads(read(f))["result"]["total"] > 10000)
        ok &= get(SFP_DUMP, p("schools.csv"), lambda f: sum(1 for _ in school_rows(f)) > 10000)
        if ok and os.path.exists(p("schools.json")):
            want, have = json.loads(read(p("schools.json")))["result"]["total"], sum(1 for _ in school_rows(p("schools.csv")))
            if want != have:
                log("FAILED: the portal says", want, "school rows, the file has", have)
                ok = False
    return ok


# ---- small helpers ----------------------------------------------------------------------------------------------

def clean(s):
    return re.sub(r"\s+", " ", html.unescape(s or "")).strip()


def money(s):
    """'$1,205,000 ' -> 1205000.0. Empty -> None. Anything else that is not a plain amount is an error."""
    s = clean(s)
    if not s:
        return None
    if not re.fullmatch(r"\$? ?[\d,]+(\.\d+)?", s):
        raise ValueError(f"not an amount: {s!r}")
    return float(re.sub(r"[$, ]", "", s))


def cut(s, n):
    return s if len(s) <= n else s[:n - 3].rstrip() + "..."


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:60]


def tie(src, dst, type_, amount, day, category, note, filing, url, n=1, dst_kind="org", dst_city=None, dst_id=None):
    if len(note) >= 90:
        raise ValueError(f"note too long: {note}")
    return (src, "agency", None, None, "CA", None, dst, dst_kind, None, dst_city, "CA" if dst_city or dst_kind == "agency" else None,
            dst_id, type_, amount, day, category, note, filing, url, n)


# ---- film -------------------------------------------------------------------------------------------------------

def film_table(page):
    """The rows of the page's table as dicts, by the column titles."""
    m = re.search(r'<table[^>]*ninja_footable.*?</table>', page, re.S)
    rows = [[clean(re.sub(r"<[^>]+>", " ", c)) for c in re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", r, re.S)]
            for r in re.findall(r"<tr\b.*?</tr>", m.group(0) if m else "", re.S)]
    if not rows or not set(FILM_HEAD) <= set(rows[0]):
        raise ValueError("the film table changed its columns")
    return [dict(zip(rows[0], r)) for r in rows[1:] if len(r) == len(rows[0])]


# A studio is named only when the company's own name says it. Single-film companies with a neutral name stay untied, even
# where the title makes the studio obvious.
STUDIOS = [(name, re.compile(rx, re.I)) for name, rx in (
    ("Disney", r"\bdisney\b|\bpixar\b|\blucasfilm\b|\babc (studios|signature)|\btouchstone television|\bsearchlight television"),
    ("Fox", r"\b(twentieth|20th) century\b|\bfox ?21\b|\bfx (networks|productions)"),
    ("Warner Bros.", r"\bwarner (bros|brothers|specialty)|\bwb studio|\bnew line (cinema|productions)|\bturner north center"),
    ("HBO", r"\bhome box office\b"),
    ("Paramount/CBS/Viacom", r"\bparamount\b|\bviacom\b|\bcbs (studios|films|television)|\bbet productions"),
    ("Universal/NBC", r"\buniversal (television|content|city|cable|network)|\bnbc(universal)?\b"),
    ("DreamWorks", r"\bdreamworks\b|\bdw studios\b"),
    ("Sony", r"\bsony\b|\bcolumbia pictures\b|\bscreen gems\b"),
    ("Netflix", r"\bnetflix\b"), ("Amazon", r"\bamazon\b"), ("Apple", r"\bapple studios\b"), ("Lionsgate", r"\blions ?gate\b"))]


def studio(company):
    return next((name for name, rx in STUDIOS if rx.search(company)), None)


def film_ties(rows):
    seen, out = set(), []
    for r in rows:
        raw_title = r["Production Title"]
        title = re.sub(r"[\s*+]+$", "", raw_title)
        company = r["Company Name"]
        day = datetime.strptime(r["Credit Allocation Date"], "%m/%d/%Y").date()
        key = (title.lower(), company.lower(), day, r["Credit Allocation"])
        if key in seen:
            continue
        seen.add(key)
        fy, kind = r["Fiscal Year"], re.sub(r"\s+", " ", r["Production Type"])
        stage = " soundstage programme" if raw_title.rstrip("+ ").endswith("***") or "(Soundstage)" in kind else ""
        tail = f" ({fy}{stage}); credit set aside, not cash"
        s = studio(company)
        if s:
            tail += f"; name says {s}"
        out.append(tie(CFC, company, "credited", money(r["Credit Allocation"]), day, "Film and TV tax credit",
                       cut(title, 89 - len(tail)) + tail, f"cfc:{fy}:{day}:{slug(title)}", FILM_URL))
    return out


# ---- California Competes ----------------------------------------------------------------------------------------

BUSINESS = re.compile(r"\b(inc|incorporated|concepts|llc|llp|lp|l\.p|corp|co|company|corporation|ltd|limited|p\.?c|pllc|group|associates|foods?|farms?|products?|"
                      r"services?|solutions?|systems?|partners|consult\w*|management|enterprises?|industries|technolog\w*|works|bros|"
                      r"construction|insurance|planning|dba|design|energy|center|cooperative|brands?|studios?|steel|music|pavers?|"
                      r"america|aerospace|manufacturing|packaging|atomics|burgers|pacific|capital|guys|surface|light|structures|"
                      r"biomics|desserts|decor|hollywood|ranch|life|flow|handling|checks|cpa|cpas|body|sealers|peers|it|clutch|labcon)\b", re.I)


def person_only(name):
    """A sole owner listed under a personal name, with no business name. Their small credits are left out."""
    words = re.sub(r",? (d\.c|m\.d|d\.d\.s|cpa|esq)\.?$", "", name, flags=re.I).split()
    return (2 <= len(words) <= 4 and not BUSINESS.search(" ".join(words)) and all(re.fullmatch(r"[A-Z](\.|[a-zA-Z'\-]+)", w) for w in words))


def company_name(name):
    """'Iris Smith dba Smith Accounting' -> 'Smith Accounting'; a company's own name comes before its trade name."""
    name = re.sub(r"[\s*]+$", "", clean(name))
    m = re.match(r"(.+?),? (?:dba|d/b/a) (.+)$", name, re.I)
    return m.group(2) if m and person_only(m.group(1)) else (m.group(1) if m else name)


def one_city(places):
    """The city, when the list names one place and it is a city."""
    return places if places and not re.search(r"[,&/]| and | or |county|unknown|region|valley area|multiple|various|statewide|bay area|central valley|california$", places, re.I) else None


def why_back(text):
    t = re.sub(r"\s+", " ", text).lower()
    if "material breach" in t:
        return "GO-Biz found a breach"
    if "requested the termination" in t or "requested termination" in t or "requested to terminate" in t:
        return "company asked to end the deal"
    if "franchise tax board" in t:
        return "tax board found goals not kept"
    if "not maintained" in t:
        return "goals not met or not kept"
    if "expired" in t or "not earned" in t:
        return "goals not met by the end"
    return None


def norm(name):
    """Matching key without the legal form. Used only together with the exact amount of the award."""
    words = re.sub(r"[^a-z0-9 ]", "", company_name(name).lower().replace(",", " ")).split()
    short = [w for w in words if w not in ("the", "inc", "incorporated", "llc", "corp", "corporation", "co", "company", "ltd", "lp")]
    return "".join(short or words)


def names_of(name):
    """An agenda may give a new and an old name: 'New LLC (Old, Inc.) (2nd Award)' -> both, as matching keys."""
    name = re.sub(r"\((\d(st|nd|rd|th)|first|second|third|fourth) award\)", "", name, flags=re.I).strip()
    m = re.match(r"(.+?) ?\((.+)\)$", name)
    return {norm(name)} | ({norm(m.group(1)), norm(re.sub(r"^(formerly( known as)?|f/?k/?a) ", "", m.group(2), flags=re.I))} if m else set())


def agenda_items(text):
    """[(company, awarded, taken back now, reason)] from the take-back sections of one agenda (pdftotext -layout)."""
    out = []
    parts = re.split(r"(?m)^[ \t]*\d{1,3}\.[ \t]+(?=\S)", text.replace("\f", "\n"))
    for p in parts[1:]:
        awarded = re.search(r"Amount of (?:Tax )?(?:Credit|Grant) Awarded:?\s*(\$[\d,]+)", p, re.I)
        back = (re.search(r"Additional Amount of (?:Tax )?(?:Credit|Grant) (?:to be )?Recaptured:?\s*(\$[\d,]+)", p, re.I)
                or re.search(r"Amount of (?:Tax )?(?:Credit|Grant) (?:to be )?Recaptured:?\s*(\$[\d,]+)", p, re.I))
        if awarded and back:
            name = clean(re.split(r"\n\s*(?:Industry|Primary|Amount|Location)", p)[0])
            out.append((name, money(awarded.group(1)), money(back.group(1)), why_back(p)))
    return out


def read_agendas(folder, held):
    """{(name, awarded): [(meeting date, amount, reason, file)]}. An agenda whose meeting approved no agreement (not in
    `held`) was put off and its items came back on the next one, so it is skipped."""
    found = defaultdict(list)
    for f in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if not f.endswith(".pdf"):
            continue
        if f[:10] not in held:
            log("agenda", f, "skipped: the list shows nothing approved that day")
            continue
        r = subprocess.run(["pdftotext", "-layout", os.path.join(folder, f), "-"], capture_output=True, text=True, timeout=120)
        items = agenda_items(r.stdout)
        log("agenda", f, len(items), "take-backs", f"{sum(i[2] for i in items):,.0f}")
        for name, awarded, back, why in items:
            for key in names_of(name):
                found[key, awarded].append((date.fromisoformat(f[:10]), back, why, f))
    return found


def compete_ties(rows, agendas, urls, grant=False, stats=None):
    """One credit per agreement, plus one take-back row where the list shows an amount recaptured."""
    what = "grant" if grant else "credit"
    page = GRANT_URL if grant else CREDIT_URL
    stats = Counter() if stats is None else stats
    out = []
    for r in rows:
        r = r.get("value", r)
        listed = clean(r["name"])
        amount, back = money(r["amountoftaxcredit"]), money(r["amountrecaptured"])
        if person_only(re.sub(r"[\s*]+$", "", listed)):
            stats["left out, a person's own name"] += 1
            stats["left out, dollars"] += amount or 0
            continue
        name, places = company_name(listed), clean(r["primarylocations"])
        day = date(*map(int, clean(r["dateagreementapprovedyyyymmdd"]).split("/")))
        m = re.search(r'href="([^"]+)"', r["downloadlink"])
        url = html.unescape(m.group(1)) if m else page
        url = "https:" + url if url.startswith("//") else url
        ref, city = f"cctc-{what}:{day}:{slug(name)}", one_city(places)
        tail = "; may be paid before goals are met" if grant else "; a ceiling earned by meeting job goals"
        head = f"{what} approved {day.year}, "
        out.append(tie(GOBIZ, name, "awarded" if grant else "credited", amount, day, f"California Competes {what}",
                       head + cut(places or "place not given", 89 - len(head + tail)) + tail, ref, url, dst_city=city))
        if back:
            acts = [a for a in agendas.get((norm(listed), amount), []) if a[0] >= day]
            last = acts[-1] if acts else None
            whole = "all" if back == amount else "part"
            why = (last and last[2]) or "reason not found"
            stats["take-backs"] += 1
            stats["take-backs with an agenda"] += bool(acts)
            stats["agenda sum equals the list"] += bool(acts) and abs(sum(a[1] for a in acts) - back) < 1
            stats["why: " + why] += 1
            stats["$ why: " + why] += back
            out.append(tie(GOBIZ, name, "taken_back", back, last[0] if last else None,
                           "Grant taken back" if grant else "Credit taken back",
                           f"{whole} of the {day.year} {what} taken back; {why}; maybe never used", ref + ":back",
                           urls.get(last[0], page) if last else page, dst_city=city))
    return out


# ---- schools ----------------------------------------------------------------------------------------------------

def school_rows(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        yield from csv.DictReader(f)


def grant_of(r):
    return sum(float(r[k] or 0) for k in ("State_Share_of_Funding", "Site_Acquisition", "Financial_Hardship"))


def district_name(short):
    s = re.sub(r"\s*\(formerly.*\)$", "", clean(short), flags=re.I)
    s = re.sub(r"^Cal\. ", "California ", s)
    if re.search(r"Office of Education|\bROC|\bROP|School for the|Schools?$|District|JPA", s):
        return s
    return s + " School District"


def school_ties(rows):
    rows = list(rows)
    if len({r["Application_Number"] for r in rows}) != len(rows):
        raise ValueError("an application number is repeated")
    counties = defaultdict(set)
    for r in rows:
        counties[r["District"]].add(r["County"])
    county_no = {}      # state county codes are the 58 counties in alphabetical order; the file has all but one, so use names
    for i, c in enumerate(COUNTIES, 1):
        county_no[c] = i
    groups = defaultdict(lambda: [0.0, 0, None])
    for r in rows:
        day = date.fromisoformat(r["Last_SAB_Date"][:10])
        if r["Applicant"] == "Charter":
            key = (clean(r["School_Name"]), "org", None, day.year, "Charter school construction grants")
        else:
            name = district_name(r["District"])
            if len(counties[r["District"]]) > 1:
                name += f", {r['County']} County"        # not in brackets: normalize.org_key drops those and would merge the two
            code = r["Application_Number"].split("/")[1][:5]
            no = county_no.get(r["County"])
            key = (name, "agency", f"cds:{no:02d}{code}" if no else None, day.year, "School construction grants")
        g = groups[key]
        g[0] += grant_of(r)
        g[1] += 1
        g[2] = max(g[2] or day, day)
    return [tie(OPSC, name, "awarded", round(amount, 2), day, cat,
                f"{n} project{'s' * (n > 1)}, latest board action in {year}; state bond grant, loans left out",
                f"sfp:{ident or slug(name)}:{year}", SFP_URL, n=n, dst_kind=kind, dst_id=ident)
            for (name, kind, ident, year, cat), (amount, n, day) in sorted(groups.items(), key=lambda x: (x[0][0], x[0][3]))]


COUNTIES = ("Alameda,Alpine,Amador,Butte,Calaveras,Colusa,Contra Costa,Del Norte,El Dorado,Fresno,Glenn,Humboldt,Imperial,Inyo,Kern,"
            "Kings,Lake,Lassen,Los Angeles,Madera,Marin,Mariposa,Mendocino,Merced,Modoc,Mono,Monterey,Napa,Nevada,Orange,Placer,Plumas,"
            "Riverside,Sacramento,San Benito,San Bernardino,San Diego,San Francisco,San Joaquin,San Luis Obispo,San Mateo,Santa Barbara,"
            "Santa Clara,Santa Cruz,Shasta,Sierra,Siskiyou,Solano,Sonoma,Stanislaus,Sutter,Tehama,Trinity,Tulare,Tuolumne,Ventura,Yolo,"
            "Yuba").split(",")


# ---- stage ------------------------------------------------------------------------------------------------------

def stage(raw, out):
    p = lambda name: os.path.join(raw, name)
    as_of = lambda name: str(date.fromtimestamp(os.path.getmtime(p(name))))
    parts = []
    if os.path.exists(p("film.html")):
        rows = film_table(read(p("film.html")))
        ties = film_ties(rows)
        tied = Counter(studio(r["Company Name"]) for r in rows)
        log("film: rows naming a studio", sum(n for k, n in tied.items() if k), "of", len(rows), dict(tied))
        parts.append(("film", len(rows), ties, as_of("film.html")))
    held = {clean(r.get("value", r)["dateagreementapprovedyyyymmdd"]).replace("/", "-")
            for name in ("credits", "grants") if os.path.exists(p(name + ".json")) for r in json.loads(read(p(name + ".json")))}
    agendas, stats = read_agendas(p("agendas"), held), Counter()
    urls = {d: "https:" + u if u.startswith("//") else u for d, u in agenda_links(read(p("publications.html")))} if os.path.exists(p("publications.html")) else {}
    for name, grant in (("credits", False), ("grants", True)):
        if os.path.exists(p(name + ".json")):
            rows = json.loads(read(p(name + ".json")))
            parts.append((f"compete {name}", len(rows), compete_ties(rows, agendas, urls, grant, stats), as_of(name + ".json")))
    for k, v in sorted(stats.items()):
        log("compete:", k, f"{v:,.0f}")
    if os.path.exists(p("schools.csv")):
        rows = list(school_rows(p("schools.csv")))
        parts.append(("schools", len(rows), school_ties(rows), as_of("schools.csv")))
    if not parts:
        raise SystemExit("nothing to stage: run fetch first")

    tmp = out + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    con = duckdb.connect(tmp)
    con.execute("SET threads=1; SET memory_limit='1GB'")
    con.execute("""CREATE TABLE ties (src TEXT, src_kind TEXT, src_first TEXT, src_city TEXT, src_state TEXT, src_id TEXT, dst TEXT,
                   dst_kind TEXT, dst_first TEXT, dst_city TEXT, dst_state TEXT, dst_id TEXT, type TEXT, amount DOUBLE, date DATE,
                   category TEXT, note TEXT, filing TEXT, url TEXT, n INTEGER)""")
    con.execute("CREATE TABLE stage_meta (source TEXT, staged_at TIMESTAMP, rows_in BIGINT, rows_out BIGINT, as_of TEXT)")
    for source, rows_in, ties, day in parts:
        con.executemany(f"INSERT INTO ties VALUES ({','.join('?' * len(COLS))})", ties)
        con.execute("INSERT INTO stage_meta VALUES (?, ?, ?, ?, ?)", [source, datetime.now(), rows_in, len(ties), day])
    for row in con.execute("SELECT src, type, category, count(*), sum(n), sum(amount) FROM ties GROUP BY 1,2,3 ORDER BY 1,2,3").fetchall():
        log(*row[:5], f"{row[5]:,.0f}")
    con.close()
    os.replace(tmp, out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("raw")
    f.add_argument("--only", default="film,compete,schools")
    s = sub.add_parser("stage")
    s.add_argument("raw")
    s.add_argument("out")
    a = ap.parse_args()
    if a.cmd == "fetch":
        raise SystemExit(0 if fetch(a.raw, a.only.split(",")) else 1)
    stage(a.raw, a.out)


if __name__ == "__main__":
    main()
