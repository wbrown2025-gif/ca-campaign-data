"""Affordable housing tax credits (State Treasurer, CTCAC), fetched and staged as ties.

    python -m influence.stage_contractors fetch RAW_DIR
    python -m influence.stage_contractors stage RAW_DIR contractors.duckdb

Source (official, no key): the "List of Projects" workbook on https://www.treasurer.ca.gov/ctcac/projects, one row per
building site of every project that still has a tax credit award, with developer, owner or applicant and general partners.

NOT here: the Contractors State License Board. Its public download form (www.cslb.ca.gov, personnel and licence files)
answered the form post with "Request Rejected" from the site's firewall on 2026-12-25, so nothing was fetched.

What the money is. A tax credit is not cash from the state: the owner (in practice its investors) pays less tax. The
workbook has two figures that must never be added together, so each has its own type:
  tax_credit_fed      agency -> developer. amount = the ANNUAL federal credit, which is taken every year for ten years.
                      It is not multiplied here.
  tax_credit_state    agency -> developer. amount = the TOTAL state credit, usually taken over four years.
  tax_credit_project  agency -> owner or applicant, general partner, or a developer who is a person. Never an amount.
Each project's amounts are on ONE row: the developer; if the list names none, or a person, or several, the owner or
applicant; if there is none, the first general partner. Placed-in-service projects have the final award, the others the
reservation (the note says "final" or "reserved"). A project has one number and one row of amounts, so a reservation and
its final award are not both counted.

The list gives the year of the award, not the day: date is empty and the year is in the note and the number.
Contacts, street addresses, phones and emails in the workbook are never read into the output.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from html import unescape
from urllib.parse import urljoin, urlparse

import duckdb

from .normalize import org_key

UA = "Mozilla/5.0 (compatible; data-refresh)"
PAGE = "https://www.treasurer.ca.gov/ctcac/projects"
HOST = "www.treasurer.ca.gov"
FILE = "ctcac_projects.xlsx"
SHEET = "California Mapped Projects"
AGENCY = "California Tax Credit Allocation Committee"
GPS = [f"General Partner ({i})" for i in range(1, 6)]
NEED = ["Application Number", "Developer", "Project Name", "Project City", "Application Stage", "Total Units",
        "Owner or Applicant Name", "Owner/Applicant City", "Owner/Applicant State", "Owner/Applicant Zip", *GPS,
        "Annual Federal Award", "Total State Award"]
COLS = ("src src_kind src_first src_city src_state src_id dst dst_kind dst_first dst_city dst_state dst_id "
        "type amount date category note filing url n").split()


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---- download ---------------------------------------------------------------------------------------------------

def curl(url, dest):
    r = subprocess.run(["curl", "-sSf", "--retry", "3", "--retry-delay", "10", "--max-time", "600", "--max-filesize", "100000000",
                        "-A", UA, "-w", "%{http_code}", "-o", dest, url], capture_output=True, text=True)
    time.sleep(1)
    if r.returncode or r.stdout != "200":
        log("FAILED", url, r.stdout, r.stderr.strip()[:200])
        return False
    return True


def find_link(html):
    """The workbook's address changes with each upload ('List of Projects_1.xlsx'): read it from the page."""
    for h in re.findall(r'href="([^"]+)"', html):
        u = urljoin(PAGE, unescape(h))
        if re.search(r"List(%20|[ _])of(%20|[ _])Projects[^/]*\.xlsx$", u, re.I) and urlparse(u).hostname == HOST:
            return u.replace(" ", "%20")
    return None


def fetch(raw):
    os.makedirs(raw, exist_ok=True)
    page, part = os.path.join(raw, "page.part"), os.path.join(raw, "part-" + FILE)
    try:
        if not curl(PAGE, page):
            return False
        with open(page, encoding="utf-8", errors="replace") as f:
            url = find_link(f.read())
        if not url:
            log("FAILED: no 'List of Projects' workbook linked on", PAGE)
            return False
        if not curl(url, part):
            return False
        n = len(read_projects(part)[0])
        if n < 5000:
            log(f"FAILED: only {n:,} rows read (older file kept)")
            return False
        os.replace(part, os.path.join(raw, FILE))
        with open(os.path.join(raw, "files.json"), "w") as f:
            json.dump({FILE: {"url": url, "rows": n, "fetched": time.strftime("%Y-%m-%d")}}, f, indent=1)
        log("got", FILE, f"{n:,} rows")
        return True
    finally:
        for p in (page, part):
            if os.path.exists(p):
                os.remove(p)


# ---- reading ----------------------------------------------------------------------------------------------------

def tidy(s):
    return re.sub(r"\s+", " ", str(s if s is not None else "")).strip()


def read_projects(path):
    """(rows as dicts, 'as of' words from the instruction sheet, (sites, federal, state) added up over the county sheets)."""
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    text = " ".join(tidy(r[0]) for r in wb["Instructions"].iter_rows(values_only=True) if r and r[0])
    as_of = re.search(r"shown on the map, (through \w+ \d{4})", text)

    def rows(ws):
        it = ws.iter_rows(values_only=True)
        head = [tidy(c) for c in next(it)]
        lost = [c for c in NEED if c not in head]
        if lost:
            raise SystemExit(f"{ws.title}: columns missing: {lost}")
        at = {c: head.index(c) for c in NEED}
        return [{c: r[i] for c, i in at.items()} for r in it if tidy(r[at["Application Number"]])]

    county = [0, 0.0, 0.0]
    for ws in wb:
        if ws.title not in (SHEET, "Instructions"):
            for r in rows(ws):
                county[0] += 1
                county[1] += dollars(r["Annual Federal Award"]) or 0
                county[2] += dollars(r["Total State Award"]) or 0
    out = rows(wb[SHEET])
    wb.close()
    return out, as_of[1] if as_of else None, tuple(county)


def dollars(v):
    """A positive number of dollars, or None (blank and 0 both mean no such credit)."""
    try:
        v = float(re.sub(r"[$,\s]", "", str(v)))
    except ValueError:
        return None
    return v if v > 0 else None


# ---- names ------------------------------------------------------------------------------------------------------

LEGAL = r"california|calif|cal|ca|calp|delaware|nevada|oregon|or l\.?p|arizona|utah|new jersey|washington|non-? ?profit|limited|to be formed|public benefit"
TAIL = re.compile(rf",?\s+an?\s+(?:{LEGAL})\b.*$|,?\s+an?$|,?\s*\((?:\d+% |formerly|except)[^)]*\)?$|\s*\([^)]*$|,\s+sole member of\b.*$", re.I)
STUB = re.compile(r",?\s+(L|LL|L\.|L\.P|In|C|Cor|Corp?o?r?a?t?i?o?)$")          # what is left of LLC, Inc or Corporation after the cut
NOBODY = re.compile(r"^(tbd\b.*|to be (determined|formed).*|n/?a|none|applicant|tenants-in-common|#ref!|\d\d-\d{7}|court appointed receiver|housing authority of the county|"
                    r"see .*|unknown|-+|\(.*\))$", re.I)
SAME = re.compile(r"^same as\b", re.I)
STREET = re.compile(r"^\d+[\w.' -]* (street|st|avenue|ave|lane|ln|road|rd|drive|dr|boulevard|blvd)\.?(,? *(suite|ste|unit|#).*)?$", re.I)
GIVEN = ("ali anthony carol chandra cyrus dan daniels davana david dean don donna dorian edward frank george hugh jeff john joseph "
         "keith kevin kishor micheal michael m.j. paramjit philip rade richard robert rosemary steve thomas wiliam william").split()
PERSON = re.compile(rf"^({'|'.join(map(re.escape, GIVEN))})((?: [A-Z]\.?)*) ([A-Z][A-Za-z'-]+)(?:,? (Jr|Sr|II|III)\.?)?$", re.I)
# 'John Stewart' alone would be a person, but a last word like these is a company or a place
NOT_LAST = re.compile(r"^(company|companys|companies|associates|partners|homes|housing|development|properties|group|house|manor|villas?|"
                      r"apartments|foundation|construction|investments|enterprises|incorporated|realty|trust|place|center)$", re.I)
GOVT = re.compile(r"\bhousing authority\b|^(city|county|town) (and county )?of\b|\bredevelopment agency\b|^state of ca", re.I)
FIRM = re.compile(r"\b(llc|l\.l\.c|lp|l\.p|inc|corp\w*|partner\w*|associates|non-?profit|foundation|development co\w*|dev|limited liability\w*)\b", re.I)


def person(s):
    """'Philip R Hammond, Jr.' -> ('Hammond Jr', 'Philip R'); None for anything that is not surely a person."""
    m = PERSON.match(s)
    if not m or NOT_LAST.match(m[3]):
        return None
    return f"{m[3]} {m[4]}" if m[4] else m[3], tidy(m[1] + m[2])


def party(s, longer=None):
    """One name cell -> list of (kind, name, first). The words that only describe the company's legal form are cut."""
    s = tidy(s)
    if not s or NOBODY.match(s) or SAME.match(s) or STREET.match(s):
        return []
    filed = s = (longer or {}).get(s, s)
    if len(s) in (49, 50):
        s = STUB.sub("", s)
    s = TAIL.sub("", s).strip(" ,;") or s
    if NOBODY.match(s):
        return []
    halves = re.split(r"\s+(?:&|and)\s+", s, flags=re.I)
    who = [person(h) for h in halves]
    if all(who):
        return [("person", last, first) for last, first in who]
    if len(halves) == 2 and halves[0].lower() in ("dirk", "rico"):      # 'Rico and Carol Brazil', a couple
        return []
    return [("agency" if GOVT.search(s) and not FIRM.search(filed) else "org", s, None)]


def cut_names(rows):
    """The older rows were cut at 50 characters: {cut name: full name} where the file has exactly one longer name for it."""
    names = {tidy(r[c]) for r in rows for c in ("Developer", "Owner or Applicant Name", *GPS)}
    out = {}
    for s in (n for n in names if len(n) in (49, 50)):
        full = {}
        for n in names:
            if len(n) > len(s) and n.startswith(s):
                full.setdefault(org_key(TAIL.sub("", n)), n)
        if len(full) == 1:
            out[s] = next(iter(full.values()))
    return out


def zip5(v):
    m = re.match(r"\d{5}", tidy(v))
    return m[0] if m else None


def place(r):
    """Owner's city and state. The state is blank where it contradicts a California ZIP or the other way round, as it does
    in some rows ('Long Beach, AZ 90802'); the city goes with it."""
    city, st, z = tidy(r["Owner/Applicant City"]).strip(",") or None, tidy(r["Owner/Applicant State"]).upper() or None, zip5(r["Owner/Applicant Zip"])
    if city and (re.search(r"\d", city) or len(city) > 40):
        city = None
    if st and z and (st == "CA") != ("90000" <= z <= "96199"):
        return None, None
    return city, st if st and re.fullmatch(r"[A-Z]{2}", st) else None


# ---- ties -------------------------------------------------------------------------------------------------------

def projects(rows):
    """One dict per application number. A project on several sites has a row per site; its award is on one of them."""
    out = {}
    for r in rows:
        no = tidy(r["Application Number"])
        f, s = dollars(r["Annual Federal Award"]), dollars(r["Total State Award"])
        p = out.setdefault(no, dict(r, no=no, year=int(no[3:7]), sites=0, fed=None, state=None, units=0))
        p["sites"] += 1
        p["units"] += int(dollars(r["Total Units"]) or 0)
        for k, v in (("fed", f), ("state", s)):
            if v is not None:
                if p[k] is not None and p[k] != v:
                    raise SystemExit(f"{no}: two different {k} amounts, {p[k]} and {v}: check whether to add them")
                p[k] = v
    return out


def replaced(ps):
    """{old number: new number} for a reservation never finished whose project (same name, city and units) won again."""
    by, out = {}, {}
    for p in sorted(ps.values(), key=lambda p: p["no"]):
        key = re.sub(r"\W", "", tidy(p["Project Name"]).lower()), tidy(p["Project City"]).lower(), p["units"]
        old = by.get(key)
        if old and old["Application Stage"] == "Preliminary Reservation" and p["year"] - old["year"] <= 6:
            out[old["no"]] = p["no"]
        by[key] = p
    return out


def note(p, tail):
    name = tidy(p["Project Name"]).rstrip(" ,-")
    if p["sites"] > 1:
        tail = f" ({p['sites']} sites){tail}"
    end = f", {tidy(p['Project City'])}, {p['year']}{tail}"
    room = 89 - len(end)
    return (name if len(name) <= room else name[:room - 1].rstrip() + "…") + end


def ties(rows, url):
    ps, longer, out = projects(rows), cut_names(rows), []
    gone = replaced(ps)
    for p in ps.values():
        if p["no"] in gone:
            continue
        final = tidy(p["Application Stage"]) not in ("Preliminary Reservation", "Re-Application")
        gps = [party(p[c], longer) for c in GPS]
        dev = party(p["Developer"], longer)
        if SAME.match(tidy(p["Developer"])):
            dev = gps[0]
        owner = party(p["Owner or Applicant Name"], longer)
        city, state = place(p)

        def add(who, type_, amount, category, words):
            kind, name, first = who
            at = (city, state) if who in owner else (None, None)
            out.append(dict(src=AGENCY, src_kind="agency", src_first=None, src_city="Sacramento", src_state="CA", src_id=None,
                            dst=name, dst_kind=kind, dst_first=first, dst_city=at[0], dst_state=at[1], dst_id=None, type=type_,
                            amount=amount, date=None, category=category, note=words, filing=p["no"], url=url, n=1))

        own_role = "owner" if final else "applicant"
        main, role = None, None
        for group, r in ((dev, "developer"), (owner, own_role), (gps[0], "general partner")):
            if len(group) == 1 and group[0][0] != "person":
                main, role = group[0], r
                break
        paid = False
        if main:
            status = "final" if final else "reserved"
            for v, t, words in ((p["fed"], "tax_credit_fed", f": {status} federal credit per year, 10 years"),
                                (p["state"], "tax_credit_state", f": {status} state credit, total")):
                if v is not None:
                    add(main, t, v, role, note(p, words))
                    paid = True
        roles = {}                      # one row per party, with all its roles
        for group, r in ((dev, "developer"), (owner, own_role), *((g, "general partner") for g in gps)):
            for who in group:
                k = who[0], org_key(who[1]), (who[2] or "").upper()
                got = roles.setdefault(k, (who, []))
                if r not in got[1]:
                    got[1].append(r)
        for who, rs in roles.values():
            if not (paid and org_key(who[1]) == org_key(main[1]) and rs == [role]):
                add(who, "tax_credit_project", None, " and ".join(rs), note(p, ""))
    return out, ps, gone


def stage(raw, out):
    with open(os.path.join(raw, "files.json")) as f:
        meta = json.load(f)[FILE]
    rows, as_of, county = read_projects(os.path.join(raw, FILE))
    recs, ps, gone = ties(rows, meta["url"])
    total = lambda k: sum(p[k] or 0 for p in ps.values())
    log(f"{len(rows):,} sites, {len(ps):,} projects; federal per year ${total('fed'):,.0f}, state total ${total('state'):,.0f}")
    if county != (len(rows), sum(dollars(r["Annual Federal Award"]) or 0 for r in rows), sum(dollars(r["Total State Award"]) or 0 for r in rows)):
        # October 2026: nine rows differ. Two projects are on a county sheet twice, three are on none, two have no amount there
        log("NOTE: the county sheets add up to something else (rows, federal, state):", county)
    for old, new in gone.items():
        log(f"left out {old} (${ps[old]['fed'] or 0:,.0f} a year): the same project was awarded again as {new}")
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)
    con.execute("SET threads=1")
    con.execute("SET memory_limit='1GB'")
    kinds = {"amount": "DOUBLE", "date": "DATE", "n": "INTEGER"}
    con.execute("CREATE TABLE ties (" + ", ".join(c + " " + kinds.get(c, "TEXT") for c in COLS) + ")")
    con.executemany(f"INSERT INTO ties VALUES ({','.join('?' * len(COLS))})", [[r[c] for c in COLS] for r in recs])
    con.execute("CREATE TABLE stage_meta (source TEXT, staged_at TIMESTAMP, rows_in BIGINT, rows_out BIGINT, as_of TEXT)")
    con.execute("INSERT INTO stage_meta VALUES ('ctcac_projects', now()::TIMESTAMP, ?, ?, ?)", [len(rows), len(recs), as_of])
    for t, n, a in con.execute("SELECT type, count(*), sum(amount) FROM ties GROUP BY 1 ORDER BY 1").fetchall():
        log(f"{t}: {n:,} rows" + (f", ${a:,.0f}" if a else ""))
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
