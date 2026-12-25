"""Who owns and runs California's Medicare facilities, and who works for foreign governments: two federal files, one table.

    python -m influence.stage_health fetch RAW_DIR [--only cms,fara] [--force]
    python -m influence.stage_health stage RAW_DIR health.duckdb [--graph graph.db]

Sources (official, no key):
  cms   data.cms.gov: "All Owners" and "Enrollments" for hospitals, nursing homes (monthly), hospices and home health
        agencies (quarterly). The newest release only, found in the site's catalog. The owners file has no state, so the
        matching enrollments file gives each facility's place, trade name and Medicare certification number (CCN).
  fara  efile.fara.gov bulk files, new every day: registrants, their foreign principals, and the people who filed a short form.

Table ties, one row per tie. No dollar amounts exist in either source, so amount is always NULL.
  owns       owner -> facility: direct, indirect or partnership stake. The note has the percentage as filed. Direct and
             indirect stakes of a chain overlap (a parent and its subsidiary both say 100%), so they never add up.
  officer    person -> facility: officer, director, trustee or managing employee; category = title, else the role
  manages    company -> facility: operational or managerial control, or trustee
  lien       lender -> facility: a mortgage or security interest of 5% or more. Not ownership.
  disclosed  party -> facility, nursing homes mostly: an "additional disclosable party" (controls it, leases property to
             it, or sells it management, clinical, accounting or similar services; the file does not say which), or the
             role "other"
  hired      foreign principal -> registrant, category "Foreign agent (FARA)", country in the note
  employs    registrant -> person who filed a short form for it (partners and contractors too, not only employees)

A facility is the legal organization that holds the enrollment, because that is the name that signs contracts and gives
money; the trade name is in the note. One legal organization can hold many facilities: each keeps its own row and CCN.
Kept: facilities located in California; registrants in California, or whose name is a firm or organization in the graph
(read-only; its keys decide which out-of-state firms are kept, so the row count moves a little with the graph).
Owners' street addresses are in the raw file and are never copied. src_id "pac:" is Medicare's own number for one owner:
the safe way to tell two people of one name apart, because the file gives no city for a person.
"""
import argparse
import csv
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import zipfile
from collections import Counter, defaultdict
from datetime import date

import duckdb

from .normalize import clean, org_key

UA = "Mozilla/5.0 (compatible; data-refresh)"
CATALOG = "https://data.cms.gov/data.json"
STATS = "https://data.cms.gov/data-api/v1/dataset/{}/data/stats"
CMS = {"hospital": ("Hospital", "Hospital"), "snf": ("Skilled Nursing Facility", "Nursing home"),
       "hospice": ("Hospice", "Hospice"), "hha": ("Home Health Agency", "Home health agency")}
FARA = "https://efile.fara.gov/bulk/zip/FARA_All_{}.csv.zip"
FARA_PAGE = "https://efile.fara.gov/ords/fara/f?p=1381:200:::NO:RP,200:P200_REG_NUMBER:{}"
FARA_HEAD = {
    "Registrants": ["Registration Number", "Registration Date", "Termination Date", "Name", "Business Name",
                    "Address 1", "Address 2", "City", "State", "Zip"],
    "ForeignPrincipals": ["Foreign Principal Termination Date", "Foreign Principal", "Foreign Principal Registration Date",
                          "Country/Location Represented", "Registration Number", "Registrant Date", "Registrant Name",
                          "Address 1", "Address 2", "City", "State", "Zip"],
    "ShortForms": ["Short Form Termination Date", "Short Form Date", "Short Form Last Name", "Short Form First Name",
                   "Registration Number", "Registration Date", "Registrant Name", "Address 1", "Address 2", "City", "State", "Zip"]}
SINCE = "2010-01-01"
GRAPH = "/home/user/data/graph.db"
COLS = ("src", "src_kind", "src_first", "src_city", "src_state", "src_id", "dst", "dst_kind", "dst_first", "dst_city", "dst_state",
        "dst_id", "type", "amount", "date", "category", "note", "filing", "url", "n")
SQL_TYPE = {"amount": "DOUBLE", "date": "DATE", "n": "INTEGER"}
csv.field_size_limit(10 ** 8)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---- download ---------------------------------------------------------------------------------------------------

def curl(url, dest):
    """One request, no redirects. True when the file came whole."""
    r = subprocess.run(["curl", "-sSf", "--retry", "3", "--retry-delay", "10", "--max-time", "900", "--max-filesize", "300000000",
                        "-A", UA, "-w", "%{http_code}", "-o", dest, url], capture_output=True, text=True)
    time.sleep(2.1)          # the FARA site asks for no more than 5 requests in 10 seconds
    if r.returncode or r.stdout != "200":
        log("FAILED", url[:120], r.stdout, r.stderr.strip()[:200])
        return False
    return True


def newest(catalog):
    """{'hospital_owners': {url, id, release, page}, ...}: the newest CSV of each wanted dataset."""
    out = {}
    for ds in catalog["dataset"]:
        for key, (name, _) in CMS.items():
            for part, title in (("owners", "All Owners"), ("enroll", "Enrollments")):
                m = re.fullmatch(rf"{name} {title}(?: : (\d{{4}}-\d\d-\d\d))?", ds["title"].strip())
                if not m:
                    continue
                for d in ds.get("distribution", []):
                    if d.get("mediaType") != "text/csv" or not d.get("downloadURL"):
                        continue
                    dated = re.search(r"\d{4}-\d\d-\d\d", d.get("title") or "")
                    release = m[1] or (dated[0] if dated else ds.get("modified") or "")
                    old = out.get(f"{key}_{part}")
                    if not old or release > old["release"]:
                        page = "https://data.cms.gov/provider-characteristics/hospitals-and-other-facilities/" \
                               + f"{name} {title}".lower().replace(" ", "-")
                        out[f"{key}_{part}"] = {"url": d["downloadURL"], "id": (d.get("resourcesAPI") or "").rsplit("/", 1)[-1],
                                                "release": release, "page": page}
    return out


def fetch(raw, only, force=False):
    os.makedirs(raw, exist_ok=True)
    listing = os.path.join(raw, "files.json")
    got = json.load(open(listing)) if os.path.exists(listing) else {}
    ok = True

    def drop(path):
        if os.path.exists(path):
            os.remove(path)

    def keep(name, part, info):
        os.replace(part, os.path.join(raw, name))
        got[name] = {**info, "fetched": time.strftime("%Y-%m-%d")}
        with open(listing, "w") as f:
            json.dump(got, f, indent=1)
        log("got", name, f"{info['rows']:,} rows", info.get("release", ""))

    if "cms" in only:
        tmp = os.path.join(raw, "catalog.part")
        want = newest(json.load(open(tmp, encoding="utf-8"))) if curl(CATALOG, tmp) else {}
        if len(want) != 2 * len(CMS):
            log("FAILED", "the catalog lists", sorted(want))
            ok = False
        for name, w in want.items():
            fname, part = name + ".csv", os.path.join(raw, name + ".part")
            if got.get(fname, {}).get("url") == w["url"] and os.path.exists(os.path.join(raw, fname)) and not force:
                log(fname, "kept, still the newest:", w["release"])
                continue
            if not curl(w["url"], part) or not curl(STATS.format(w["id"]), tmp):
                ok = False
            else:
                n, said = sum(1 for _ in rows(part)), json.load(open(tmp)).get("total_rows")
                if n and n == said:
                    keep(fname, part, {**w, "rows": n, "site_rows": said})
                else:
                    log("FAILED", fname, f"{n:,} rows read, the site says {said} (older file kept)")
                    ok = False
            drop(part)
        drop(tmp)
    if "fara" in only:
        for name in FARA_HEAD:
            fname, part = f"fara_{name}.zip", os.path.join(raw, name + ".part")
            n = 0
            if curl(FARA.format(name), part):
                try:
                    n = len(fara_rows(part, name))
                except (zipfile.BadZipFile, ValueError) as e:
                    log("FAILED", fname, e)
            if n and n >= 0.9 * got.get(fname, {}).get("rows", 0):
                keep(fname, part, {"url": FARA.format(name), "rows": n, "release": time.strftime("%Y-%m-%d")})
            else:
                log("FAILED", fname, f"{n:,} usable rows (older file kept)")
                ok = False
            drop(part)
    return ok


# ---- reading ----------------------------------------------------------------------------------------------------

def tidy(s):
    return re.sub(r"\s+", " ", s or "").strip()


def us_date(s, last=None):
    """'07/01/2022' -> '2022-07-01'; a day that does not exist, or one after `last` (12/31/2099), -> None."""
    m = re.fullmatch(r"\s*(\d\d?)/(\d\d?)/(\d{4})\s*", s or "")
    try:
        d = date(int(m[3]), int(m[1]), int(m[2])).isoformat() if m else None
    except ValueError:
        return None
    return None if d and last and d > last else d


def text(raw):
    """The files are UTF-8 in some months and Windows-1252 in others."""
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def rows(path):
    with open(path, "rb") as f:
        body = text(f.read())
    return csv.DictReader(io.StringIO(body, newline=""))


DAY = re.compile(r"\d\d/\d\d/\d{4}")


def mend(cells):
    """A principal's name holding a stray quote mark breaks its row apart: put it back together, or None.

    The row is found again by its dates and number: principal | start | country | number | registrant's date | registrant.
    """
    c = [x.strip() for x in cells]
    if len(c) > 6 and DAY.fullmatch(c[2]) and c[4].isdigit():
        return c
    m = re.fullmatch(r"(.*?)\"?,(\d\d/\d\d/\d{4})\"?", c[1], re.S) if len(c) > 1 else None
    if m:
        c[1:2] = [m[1], m[2]]
    for i in range(2, len(c) - 4):
        if DAY.fullmatch(c[i]) and c[i + 2].isdigit() and DAY.fullmatch(c[i + 3]):
            return [c[0], tidy(", ".join(x.replace('"', "").strip() for x in c[1:i]))] + c[i:i + 5] + [""] * 5
    return None


def fara_rows(path, name):
    with zipfile.ZipFile(path) as z:
        body = text(z.read(z.namelist()[0]))
    r = csv.reader(io.StringIO(body, newline=""))
    head = next(r, None)
    if head != FARA_HEAD[name]:
        raise ValueError(f"{name}: the columns changed: {head}")
    out = []
    for cells in r:
        if name == "ForeignPrincipals":
            fixed = mend(cells)
            if not fixed:
                log("unreadable row left out:", cells[:7])
                continue
            cells = fixed
        out.append(dict(zip(head, (tidy(c) for c in cells))))
    return out


# ---- names ------------------------------------------------------------------------------------------------------

ACRONYMS = set("CEO CFO COO CIO CMO CNO CTO EVP SVP VP AVP LLC LP LLP INC RN MD DO NHA DPCS DON HR IT II III IV SNF CA UC UCLA BOD".split())
ROLE = {"25": "Contracted managing employee", "34": "Direct owner, 5% or more", "35": "Indirect owner, 5% or more",
        "36": "Mortgage interest, 5% or more", "37": "Security interest, 5% or more", "38": "General partner", "39": "Limited partner",
        "40": "Corporate officer", "41": "Corporate director", "42": "Managing employee", "43": "Operational or managerial control",
        "44": "Other role", "63": "Governing body member", "71": "Trustee", "72": "Additional disclosable party",
        "85": "Direct owner", "86": "Indirect owner"}
OWNS, LIEN = {"34", "35", "38", "39", "85", "86"}, {"36", "37"}
RANK = ["40", "41", "63", "71", "25", "42", "43", "44"]          # which role names an untitled person
FLAGS = [("PRIVATE EQUITY COMPANY - OWNER", "private equity"), ("REIT - OWNER", "REIT"), ("CHAIN HOME OFFICE - OWNER", "chain home office"),
         ("INVESTMENT FIRM - OWNER", "investment firm"), ("HOLDING COMPANY - OWNER", "holding company"),
         ("MANAGEMENT SERVICES COMPANY - OWNER", "management company"), ("TRUST OR TRUSTEE - OWNER", "trust"),
         ("FINANCIAL INSTITUTION - OWNER", "bank or lender"), ("PARENT COMPANY - OWNER", "parent company"),
         ("CREATED FOR ACQUISITION - OWNER", "created for the purchase"), ("NON PROFIT - OWNER", "nonprofit")]
CODES = {"AD": "Administrator", "MD": "Medical director", "DPCS": "Director of patient care services"}       # MD alone may mean a degree
NO_TITLE = ("", "N/A", "NA", "NONE")


def readable(s):
    """'VICE PRESIDENT/CEO' -> 'Vice president/CEO'."""
    s = re.sub(r"[A-Za-z]+", lambda m: m[0].upper() if m[0].upper() in ACRONYMS else m[0].lower(), tidy(s))
    return s[:1].upper() + s[1:]


def job(titles, codes):
    """The first title given (the file cuts it at some 32 letters); 'AD;DPCS' is Medicare's shorthand; else the role."""
    for title in titles:
        t = tidy(title).strip(" ;,")
        if t.upper() in NO_TITLE:
            continue
        if ";" in title:
            parts = [CODES.get(p, readable(p)) for p in (tidy(x).upper() for x in t.split(";")) if p]
            return "; ".join(dict.fromkeys(parts))
        return CODES["DPCS"] if t.upper() in ("DPCS", "DOPCS") else readable(t)
    return ROLE[min(codes, key=RANK.index)]


GOV = re.compile(r"^(COUNTY OF|CITY OF|CITY (AND|&) COUNTY|STATE (OF|TREASURER)|REGENTS|DEPARTMENT OF|UNIVERSITY OF CALIFORNIA)\b|^STATE CALI\w+$|"
                 r"\b(HOSPITAL|HOSIPTAL|HEALTH ?CARE|HEALTH) DISTRICT$|^[A-Z]+( [A-Z]+)? COUNTY$")
NOT_GOV = re.compile(r"\b(CITY OF (HOPE|ANGELS)|INC|LLC|CORP|CORPORATION|LP|LTD|FOUNDATION|HOSPICE|ASSOCIATION|SOCIETY|HOME HEALTH)\b")
SMALL = re.compile(r"\b(Of|And|The|For|In)\b")


def public_case(s):
    s = SMALL.sub(lambda m: m[0].lower(), re.sub(r"[A-Za-z']+", lambda m: m[0].upper() if m[0].upper() == "UCSD" else m[0].capitalize(), tidy(s)))
    return s[:1].upper() + s[1:]


def gov_name(name):
    """The plain name of a public body, or None when the name is not one."""
    s = re.sub(r"^THE ", "", tidy(name).upper())
    if not GOV.search(s) or NOT_GOV.search(s):
        return None
    if s.startswith(("REGENTS", "UNIVERSITY OF CALIFORNIA")):
        return "Regents of the University of California"
    if re.fullmatch(r"STATE CALI\w+", s):
        return "State of California"
    s = re.sub(r"^STATE OF CALIFORNIA\s*-\s*(?=DEPARTMENT)", "", s).replace("&", "AND")
    m = re.fullmatch(r"([A-Z ]+) COUNTY", s)
    return public_case(f"County of {m[1]}" if m and not s.startswith("CITY AND") else s)


def note(first, trade, *more, room=89):
    """'Nursing home GOLDEN CREST; 60% as filed; REIT', cutting the trade name when it does not fit."""
    tail = "".join(f"; {m}" for m in more if m)
    while len(first) + len(tail) > room:
        tail = tail[:tail.rindex(";")]
    left = room - len(first) - len(tail) - 1
    if not trade or left < 8:
        return first + tail
    return f"{first} {trade if len(trade) <= left else trade[:left - 3].rstrip() + '...'}{tail}"


# ---- Medicare ---------------------------------------------------------------------------------------------------

def facilities(records):
    """Enrollment id -> facility, for those located in California. Counts what the two state columns disagree on."""
    out, seen = {}, Counter()
    for r in records:
        here, enrolled = r["STATE"] == "CA", r["ENROLLMENT STATE"] == "CA"
        seen["enrolled in CA, located elsewhere"] += enrolled and not here
        seen["located in CA, enrolled elsewhere"] += here and not enrolled
        if here:
            name, trade = tidy(r["ORGANIZATION NAME"]), tidy(r["DOING BUSINESS AS NAME"])
            public = gov_name(name) or (public_case(name) if r["ORGANIZATION TYPE STRUCTURE"] == "GOVERNMENT" else None)
            out[r["ENROLLMENT ID"]] = {"name": public or name, "kind": "agency" if public else "org", "city": tidy(r["CITY"]) or None,
                                       "trade": trade if org_key(trade) != org_key(name) else "", "ccn": tidy(r["CCN"]), "filed": name}
    return out, seen


def tie_type(code, person):
    if code in OWNS:
        return "owns"
    if code in LIEN:
        return "lien"
    if code == "72" or (code == "44" and not person):
        return "disclosed"
    return "officer" if person else "manages"


def owner_ties(records, places, label, url, last, seen):
    """Rows of one owners file -> ties. Rows of one owner, facility and type are one tie, but each kind of stake stays apart."""
    public = {org_key(f["filed"]) for f in places.values() if f["kind"] == "agency"}
    got = {}
    for r in records:
        f = places.get(r["ENROLLMENT ID"])
        if not f:
            continue
        seen["rows"] += 1
        code, person, pac = r["ROLE CODE - OWNER"], r["TYPE - OWNER"] == "I", r["ASSOCIATE ID - OWNER"]
        if code not in ROLE:
            raise SystemExit(f"a new role code: {code} {r['ROLE TEXT - OWNER']}")
        name = tidy(r["LAST NAME - OWNER"] if person else r["ORGANIZATION NAME - OWNER"])
        if not name:
            seen["no owner name in the file"] += 1
            continue
        if not person and org_key(name) == org_key(f["filed"]):
            seen["the facility named as its own party"] += 1
            continue
        kind = tie_type(code, person)
        t = got.setdefault((r["ENROLLMENT ID"], pac, kind, ROLE[code] if kind in ("owns", "lien") else ""),
                           {"f": f, "r": r, "person": person, "name": name, "codes": [], "titles": [], "dates": [], "pct": []})
        t["codes"].append(code)
        t["titles"].append(r["TITLE - OWNER"] or "")
        t["dates"].append(us_date(r["ASSOCIATION DATE - OWNER"], last))
        try:
            t["pct"].append(float(r["PERCENTAGE OWNERSHIP"]))
        except (TypeError, ValueError):
            pass
    clearer = {k[:2] for k, t in got.items() if set(t["codes"]) != {"72"}}
    for (enrollment, pac, kind, _), t in got.items():
        f, r, codes, n = t["f"], t["r"], t["codes"], len(t["codes"])
        if set(codes) == {"72"} and (enrollment, pac) in clearer:
            seen["disclosable party whose real role has its own tie"] += n
            continue
        seen["used"] += n
        share = None
        if kind in ("owns", "lien"):
            share = f"{max(t['pct']):g}% as filed" if t["pct"] else "share not given"
        if kind == "officer":
            what = job(t["titles"], codes)
        else:
            what = ROLE[min(codes, key=lambda c: c in ("72", "44"))]
        if t["person"]:
            first = tidy(f"{r['FIRST NAME - OWNER'] or ''} {r['MIDDLE NAME - OWNER'] or ''}") or None
            src, flags = (t["name"], "person", first, None, None), []
        else:
            plain = gov_name(t["name"]) or (public_case(t["name"]) if org_key(t["name"]) in public else None)
            src = (plain or t["name"], "agency" if plain else "org", None, tidy(r["CITY - OWNER"]) or None, tidy(r["STATE - OWNER"]) or None)
            flags = [words for col, words in FLAGS if r.get(col) == "Y"]
        yield (*src, f"pac:{pac}", f["name"], f["kind"], None, f["city"], "CA", f"ccn:{f['ccn']}", kind, None,
               max((d for d in t["dates"] if d), default=None), what, note(label, f["trade"], share, *flags), enrollment, url, n)


# ---- foreign agents ---------------------------------------------------------------------------------------------

BODY = re.compile(r"\b(INC|LLC|LLP|LP|LTD|CORP|CO|COMPANY|PLLC|PC|PA|SA|GMBH|GROUP|ASSOCIATES|PARTNERS|AND|OF|THE|FOR|OFFICE|MINISTRY|EMBASSY|GOVERNMENT|"
                  r"REPUBLIC|BOARD|COUNCIL|INSTITUTE|FOUNDATION|ASSOCIATION|CENTER|UNION|PARTY|BANK|TOURISM|TOURIST|STATE|KINGDOM|EMIRATES|"
                  r"INTERNATIONAL|GLOBAL|MEDIA|STRATEGIES|CONSULTING|ISRAEL|IRAQ|CANADA|ARABIA|JAPAN|KOREA|CHINA|AGENCY|THROUGH|VIA|DBA|D B A|"
                  r"LAW|LTDA|CANDIDATE|DREAM|PRODUCTIONS|STUDIO|COMMITTEE|COMMISSION|SOLICITORS|AIRLINES|TRUST|FUND|SERVICES|HOLDINGS?)\b")
SIR = re.compile(r"^(?:(?:Mr|Mrs|Ms|Dr|Hon)\.\s*)+", re.I)


def as_person(name, filers=()):
    """(last, first) when a registrant or principal is a person: 'Handy, Jim', 'Dr. Ada B. Lee', or the name of its own filer."""
    s = tidy(name)
    if BODY.search(clean(s)) or re.search(r"\d", s):
        return None
    m = re.fullmatch(r"([^,]+), (?!(?:Jr|Sr|II|III|IV)\b)([^,]+)(, (?:Jr|Sr|II|III|IV)\.?)?", s)
    # not 'TIMOR GAP, E.P.' nor 'JETRO, Los Angeles'
    if m and re.match(r"(Los|San) |([A-Z]\.? ?)+$", m[2]):
        return None
    if m and len(m[1].split()) <= 3 and len(m[2].split()) <= 4:
        return m[1], SIR.sub("", m[2])
    bare = SIR.sub("", s)
    words = bare.split()
    if 2 <= len(words) <= 4 and "," not in bare:
        if bare != s:
            return words[-1], " ".join(words[:-1])
        for last, first in filers:
            if clean(last) and clean(first) and {clean(last).split()[-1], clean(first).split()[0]} <= set(clean(s).split()):
                return last, first
    return None


def fara_ties(reg, principals, people, in_graph, seen):
    """in_graph(key) -> bool: is this a firm or organization the map already holds?"""
    filers = defaultdict(list)
    for p in people:
        filers[p["Registration Number"]].append((p["Short Form Last Name"], p["Short Form First Name"]))
    keep = {}
    for r in reg:
        no, ended = r["Registration Number"], us_date(r["Termination Date"])
        if no in keep or (ended or "9999") < SINCE:
            continue
        who, key = as_person(r["Name"], filers[no]), org_key(r["Name"])
        here = r["State"].upper() == "CA"
        # a key of two or three letters ("PTI", "IGG") names too many companies to say it is this one
        if here or (not who and len(key) > 3 and in_graph(key)):
            seen["registrants in California" if here else "registrants elsewhere, name in the graph"] += 1
            keep[no] = {"name": who[0] if who else r["Name"], "kind": "person" if who else "org", "first": who[1] if who else None,
                        "city": r["City"] or None, "state": r["State"].upper() or None, "ended": ended}
    groups = {}

    def add(key, start, ended, row):
        g = groups.setdefault(key, {"row": row, "start": [], "ended": []})
        g["start"].append(start)
        g["ended"].append(ended)

    def live(p, col):
        """(registrant, end date) of a row of a kept registrant that ran past 2009, else (None, None)."""
        f = keep.get(p["Registration Number"])
        ended = f and (us_date(p[col]) or f["ended"])
        return (f, ended) if f and (ended or "9999") >= SINCE else (None, None)

    for p in principals:
        f, ended = live(p, "Foreign Principal Termination Date")
        name = p["Foreign Principal"].strip(' "“”')
        if not f or not name:
            continue
        seen["principal rows"] += 1
        who = as_person(name)
        if not who and org_key(name) == org_key(f["name"]):
            seen["a foreign body's own office, registered as itself"] += 1
            continue
        row = (who[0], "person", who[1], None, None) if who else (name, "org", None, p["City"] or None, p["State"].upper() or None)
        add(("hired", p["Registration Number"], clean(name)), us_date(p["Foreign Principal Registration Date"]), ended,
            (row, public_case(p["Country/Location Represented"])))
    for p in people:
        f, ended = live(p, "Short Form Termination Date")
        if not f:
            continue
        seen["short-form rows"] += 1
        last, first = p["Short Form Last Name"], p["Short Form First Name"]
        if not clean(last) or not clean(first):
            seen["short form without a name"] += 1
        elif f["kind"] == "person" and clean(last).split()[-1:] == clean(f["name"]).split()[-1:] and clean(first)[:3] == clean(f["first"])[:3]:
            seen["person registrant's own short form"] += 1
        else:
            add(("employs", p["Registration Number"], clean(f"{last} {first}")), us_date(p["Short Form Date"]), ended, (last, first))
    for (kind, no, _), g in groups.items():
        f = keep[no]
        firm = (f["name"], f["kind"], f["first"], f["city"], f["state"], f"fara:{no}")
        over = "active when fetched" if None in g["ended"] else f"ended {max(g['ended'])}"
        start = max((d for d in g["start"] if d), default=None)
        tail = (f"fara:{no}", FARA_PAGE.format(no), len(g["start"]))
        if kind == "hired":
            row, country = g["row"]
            yield (*row, None, *firm, kind, None, start, "Foreign agent (FARA)", f"For {country[:50]}; {over}", *tail)
        else:
            last, first = g["row"]
            yield (*firm, last, "person", first, None, None, None, kind, None, start, "Foreign agent, short form (FARA)",
                   f"Registered individual; {over}", *tail)


# ---- staging ----------------------------------------------------------------------------------------------------

def stage(raw, out, graph=GRAPH):
    files = json.load(open(os.path.join(raw, "files.json")))
    if not os.path.exists(graph):
        raise SystemExit(f"{graph} is not there: it decides which out-of-state registrants are kept")
    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)
    con.execute("SET threads=1")
    con.execute("SET memory_limit='1GB'")
    con.execute("CREATE TABLE ties (" + ", ".join(f"{c} {SQL_TYPE.get(c, 'TEXT')}" for c in COLS) + ")")
    con.execute("CREATE TABLE stage_meta (source TEXT, staged_at TIMESTAMP, rows_in BIGINT, rows_out BIGINT, as_of TEXT)")

    def save(source, ties, rows_in, as_of):
        tmp = out + ".csv"
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(ties)
        con.execute(f"COPY ties FROM '{tmp}' (HEADER false, DELIMITER ',', QUOTE '\"', ESCAPE '\"', NULL '')")
        os.remove(tmp)
        con.execute("INSERT INTO stage_meta VALUES (?, now()::TIMESTAMP, ?, ?, ?)", [source, rows_in, len(ties), as_of])

    for key, (_, label) in CMS.items():
        own, enr = files[f"{key}_owners.csv"], files[f"{key}_enroll.csv"]
        if own["release"] != enr["release"]:
            log(f"WARNING {key}: owners of {own['release']} read with enrollments of {enr['release']}")
        places, seen = facilities(rows(os.path.join(raw, f"{key}_enroll.csv")))
        ties = list(owner_ties(rows(os.path.join(raw, f"{key}_owners.csv")), places, label, own["page"], own["fetched"], seen))
        if seen["rows"] != sum(seen[k] for k in ("no owner name in the file", "the facility named as its own party",
                                                 "disclosable party whose real role has its own tie", "used")):
            raise SystemExit(f"{key}: rows do not add up: {dict(seen)}")
        save(f"cms:{key}", ties, own["rows"], own["release"])
        log(f"{key}: {len(places):,} facilities, {len(ties):,} ties", dict(seen))
    g = sqlite3.connect(f"file:{graph}?mode=ro", uri=True)

    def in_graph(key):
        return g.execute("SELECT 1 FROM entity_keys WHERE kind IN ('org', 'firm') AND norm = ? LIMIT 1", (key,)).fetchone() is not None

    data = [fara_rows(os.path.join(raw, f"fara_{n}.zip"), n) for n in FARA_HEAD]
    seen = Counter()
    ties = list(fara_ties(*data, in_graph, seen))
    g.close()
    save("fara", ties, sum(map(len, data)), files["fara_Registrants.zip"]["release"])
    log(f"fara: {len(ties):,} ties", dict(seen))
    for r in con.execute("SELECT type, src_kind, dst_kind, count(*), sum(n) FROM ties GROUP BY ALL ORDER BY ALL").fetchall():
        log(*r)
    con.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("raw")
    f.add_argument("--only", default="cms,fara")
    f.add_argument("--force", action="store_true", help="fetch the Medicare files again even when the release has not changed")
    s = sub.add_parser("stage")
    s.add_argument("raw")
    s.add_argument("out")
    s.add_argument("--graph", default=GRAPH)
    a = ap.parse_args(argv)
    if a.cmd == "fetch":
        sys.exit(0 if fetch(a.raw, a.only.split(","), a.force) else 1)
    stage(a.raw, a.out, a.graph)


if __name__ == "__main__":
    main()
