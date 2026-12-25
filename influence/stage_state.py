"""State contracts from data.ca.gov (Department of General Services), fetched and staged into one database.

    python -m influence.stage_state fetch RAW_DIR [--only nobid,outreach,po] [--force]
    python -m influence.stage_state stage RAW_DIR state.duckdb

Sources (official, no key; the CKAN API and the datastore's CSV dump, both on data.ca.gov):
  nobid     dgs-approved-non-competitive-bids: contracts of $1 million or more that DGS let a department sign without
            competition, since May 2018, updated through the year. Not included: requests approved by the Department of
            Technology, and anything under $1 million.
  outreach  marketing-and-outreach-advertising-materials-purchase-report (AB 323): advertising and outreach contracts by
            department for the years to June 2021, 2022 and 2023, with the subcontractors, whom Open FI$Cal never names
  po        purchase-order-data: the state's purchase and contract register (SCPRS), July 2012 to June 2015. Old and
            finished: fetched once. Open FI$Cal as loaded starts in July 2021, so the two never cover the same year.

Everything here is a COMMITMENT (what a contract may cost), not a payment. FI$Cal holds the payments on many of the same
contracts, so these amounts must never be added to state_paid totals.

Tables written:
  nobid     one row per approved request. kind: NCB (no-bid contract), SCR (special category, often many vendors), LTB
            (limited to a brand: the source names a product, not a company). payee is empty for LTB and "Various" rows.
            value = the amended amount, else the original one. A later request that amends the same contract starts from
            the earlier one's value: the earlier row then has the later number in superseded_by, and only rows where that
            is empty may be summed.
  outreach  one row per report year, department, contract, supplier and role. paid = what the report says was paid to it
            (for a subcontractor with no figure, the sum of its media columns). prime = who the subcontractor worked for.
  po        one row per department, supplier and fiscal year: orders, value, the no-bid part, the biggest order
  files     each file read, its rows, and the rows the portal said it had
"""
import argparse
import csv
import glob
import json
import os
import re
import subprocess
import sys
import time
from collections import defaultdict
from datetime import date

import duckdb

from .normalize import org_key

UA = "Mozilla/5.0 (compatible; data-refresh)"
API = "https://data.ca.gov/api/3/action"
DUMP = "https://data.ca.gov/datastore/dump"
# source -> (dataset, resource names wanted, file name)
WANT = {"nobid": ("dgs-approved-non-competitive-bids", r"^NCB File", "nobid.csv"),
        "outreach": ("marketing-and-outreach-advertising-materials-purchase-report", r"advertising dataset (\d{4})", "outreach-{}.csv"),
        "po": ("purchase-order-data", r"^Purchase Order Data", "po.csv")}
MAX_BYTES = 700 * 10 ** 6
csv.field_size_limit(10 ** 8)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---- download ---------------------------------------------------------------------------------------------------

def curl(url, dest=None):
    """One request, no redirects (the portal's file links lead to another host; the API and the dump do not)."""
    r = subprocess.run(["curl", "-sSf", "--retry", "3", "--retry-delay", "10", "--max-time", "900", "--max-filesize", str(MAX_BYTES),
                        "-A", UA, "-w", "%{http_code}", "-o", dest or "-", url], capture_output=True, text=True)
    time.sleep(1)
    if r.returncode or not r.stdout.endswith("200"):
        log("FAILED", url[:120], r.stdout[-3:], r.stderr.strip()[:200])
        return None
    return r.stdout[:-3] or True


def api(call):
    body = curl(f"{API}/{call}")
    try:
        return json.loads(body)["result"] if body else None
    except (ValueError, KeyError):
        log("FAILED", call, "did not answer with JSON")
        return None


def fetch(raw, only, force=False):
    os.makedirs(raw, exist_ok=True)
    listing = os.path.join(raw, "files.json")
    got = json.load(open(listing)) if os.path.exists(listing) else {}
    ok = True
    for key in only:
        dataset, want, fname = WANT[key]
        if key == "po" and "po.csv" in got and os.path.exists(os.path.join(raw, "po.csv")) and not force:
            log("po.csv kept (a finished file; --force fetches it again)")
            continue
        pkg = api(f"package_show?id={dataset}")
        found = [(re.search(want, r["name"] or "", re.I), r) for r in (pkg or {}).get("resources", []) if r.get("datastore_active")]
        found = [(m, r) for m, r in found if m]
        if not found:
            log("FAILED", dataset, "no matching file listed")
            ok = False
        for m, r in found:
            name = fname.format(*m.groups())
            part = os.path.join(raw, name + ".part")
            info = api(f"datastore_search?resource_id={r['id']}&limit=1")
            if not info or not curl(f"{DUMP}/{r['id']}?format=csv", part):
                ok = False
            else:
                with open(part, encoding="utf-8-sig", newline="") as f:
                    n = sum(1 for _ in csv.reader(f)) - 1
                if n == info["total"] and n > 0:
                    os.replace(part, os.path.join(raw, name))
                    got[name] = {"dataset": dataset, "resource": r["id"], "rows": n, "modified": r.get("last_modified"),
                                 "fetched": time.strftime("%Y-%m-%d")}
                    log("got", name, f"{n:,} rows")
                else:
                    log("FAILED", name, f"{n:,} rows read, the portal says {info['total']:,} (older file kept)")
                    ok = False
            if os.path.exists(part):
                os.remove(part)
    with open(listing, "w") as f:
        json.dump(got, f, indent=1)
    return ok


# ---- cleaning ---------------------------------------------------------------------------------------------------

def tidy(s):
    return re.sub(r"\s+", " ", s or "").strip()


def money(s):
    """'$1,234.50' -> 1234.5, '($7.00)' -> -7.0, blank or not a number -> None."""
    s = re.sub(r"[$,\s]", "", s or "")
    m = re.fullmatch(r"(\()?(-?\d*\.?\d+)\)?", s)
    return (-1 if m[1] else 1) * float(m[2]) if m else None


def us_date(s):
    m = re.match(r"\s*(\d\d?)/(\d\d?)/(\d{4})", s or "")
    try:
        return date(int(m[3]), int(m[1]), int(m[2])).isoformat() if m else None
    except ValueError:       # 6/31/2022
        return None


def dept_name(s):
    """'Water Resources, Department of' -> 'Department of Water Resources'; the buying unit's name is dropped."""
    s = re.sub(r"\s+-\s+(PD Acquisitions|FI\$Cal)$", "", tidy(s))
    if s.isupper() and " " in s:
        s = re.sub(r"\b(Of|And|The|On|For)\b", lambda m: m[0].lower(), s.title())
    m = re.match(r"^(.+), ((?:Governor's )?(?:Department|Office|Commission|Board|California|State|California State|California Commission)"
                 r"(?: of| on| of the Adjutant General)?)((?: \(.*\))?)$", s)
    if not m:
        return s
    # 'Treasurer, State' -> 'State Treasurer'; 'Military Department, Office of the Adjutant General' stays as it is
    return s if m[2].endswith("General") else f"{m[2]} {m[1]}{m[3]}"


NOBODY = re.compile(r"^(var[io]+us\b|tbd\b|unknown|to be determined|n/?a$|multiple)", re.I)


def rows(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        yield from csv.DictReader(f)


def read_nobid(path):
    """The sheet's real header is on its third line, so the portal's own column names mean nothing: go by position."""
    with open(path, encoding="utf-8-sig", newline="") as f:
        lines = [[tidy(c) for c in r[1:]] for r in csv.reader(f)]
    top = next((i for i, r in enumerate(lines) if r[0] == "Number"), None)
    head = ["Number", "Type", "Approved on", "Requesting Organization", "Contractor or Commodity",
            "Total Original Contract Amount", "Amended Contract Amount", "Acquisition Type"]
    if top is None or lines[top] != head:
        raise SystemExit(f"nobid.csv: the columns changed: {lines[:3]}")
    out = []
    for no, kind, when, org, who, orig, amended, what in lines[top + 1:]:
        if not no and not who:
            continue
        orig, amended = money(orig), money(amended) or None
        named = kind != "LTB" and who and not NOBODY.match(who)
        payee = re.sub(r"^ln(?=[a-z])", "In", who) if named else None       # 'lnfiniti', typed with a small L
        dba = re.search(r"\bd\.?b\.?a\.?:?\s+(.+)$", payee or "", re.I)
        out.append(dict(no=no, kind=kind, approved=when[:10] if re.match(r"\d{4}-\d\d-\d\d", when) else None, dept=dept_name(org),
                        dept_raw=org, who=who, payee=payee, dba=dba and dba[1].strip(" ,."), original=orig, amended=amended,
                        value=amended or orig, what=what.replace("Godds", "Goods"), superseded_by=None))
    groups = defaultdict(list)
    for r in out:
        if r["payee"]:
            groups[r["dept"], org_key(r["payee"])].append(r)
    for g in groups.values():
        g.sort(key=lambda r: (r["approved"] or "", r["value"] or 0))
        for i, r in enumerate(g):
            if not r["amended"] or not r["original"]:
                continue
            before = [p for p in g[:i] if not p["superseded_by"] and p["value"] and abs(p["value"] - r["original"]) <= 0.005 * r["original"]]
            if before:
                before[-1]["superseded_by"] = r["no"]
    return out


BASE = {"_id", "Report Period", "Business Unit", "Department Name", "Procurement Transaction ID", "Campaign Name", "Creation Date",
        "contract_procurement_description", "Contract Start", "Contract End", "Sub or Prime Contractor", "fi_cal_supplier_name",
        "fi_cal_supplier_id", "Supplier Paid", "Contract Amount Reported"}


def contract_key(bu, no):
    """'0000000000000000000062362', 'M62362-0559' and '0559 - M62362' are one contract of department 0559."""
    s = re.sub(rf"^{bu}\s*-\s*|-{bu}$", "", tidy(no))
    return re.sub(r"^[A-Z]?0*(?=\d)", "", s.upper())


def read_outreach(files):
    got, primes = {}, defaultdict(dict)
    for yr, path in files:
        for r in rows(path):
            bu, who = tidy(r["Business Unit"]).zfill(4), tidy(r["fi_cal_supplier_name"])
            if not who:
                continue
            no, role = tidy(r["Procurement Transaction ID"]), tidy(r["Sub or Prime Contractor"]).upper()
            key = contract_key(bu, no)
            # the 2023 file has a line per medium and audience; the older ones a column for each
            media = sum(money(v) or 0 for k, v in r.items() if k not in BASE)
            o = got.setdefault((yr, bu, key, who, role), dict(
                yr=yr, bu=bu, dept=dept_name(r["Department Name"]), contract=no, supplier=who, role=role,
                campaign=None, start=None, finish=None, paid=0.0, media=0.0, amount=None, lines=0))
            o["paid"] += money(r["Supplier Paid"]) or 0
            o["media"] += media
            o["lines"] += 1
            o["campaign"] = o["campaign"] or tidy(r["Campaign Name"])[:160] or None
            o["start"] = o["start"] or us_date(r["Contract Start"])
            o["finish"] = o["finish"] or us_date(r["Contract End"])
            if role == "PRIME":      # a subcontractor's line repeats the whole contract's amount
                amt = money(r["Contract Amount Reported"])
                # one contract is given as $14,781,816,835.12 in 2023 and $14,781,816.55 the year before
                if amt and amt < 10 ** 9:
                    o["amount"] = max(o["amount"] or 0, amt)
                for y in (yr, None):
                    primes[y, bu, key].setdefault(org_key(who), who)
    for o in got.values():
        key = o["bu"], contract_key(o["bu"], o["contract"])       # the same year's prime, else the one other years name
        p = primes.get((o["yr"], *key)) or primes.get((None, *key)) or {}
        o["prime"] = next(iter(p.values())) if o["role"] == "SUB" and len(p) == 1 and org_key(o["supplier"]) not in p \
            and re.search(r"\d", o["contract"]) else None
        o["from_media"] = not o["paid"] and o["role"] == "SUB" and o["media"] > 0
        o["paid"] = (o["media"] if o["from_media"] else o["paid"]) or None
    return list(got.values())


# ---- staging ----------------------------------------------------------------------------------------------------

def stage(raw, out):
    p = lambda n: os.path.join(raw, n)
    listing = json.load(open(p("files.json")))
    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)
    con.execute("SET threads=1")
    con.execute("SET memory_limit='1GB'")

    def table(name, cols, recs):
        names = [c.split()[0] for c in cols.split(", ")]
        con.execute(f"CREATE TABLE {name} ({cols})")
        con.executemany(f"INSERT INTO {name} VALUES ({','.join('?' * len(names))})", [[r[c] for c in names] for r in recs])
        log(f"{name}: {len(recs):,} rows")

    con.execute("CREATE TABLE files (file VARCHAR, dataset VARCHAR, resource VARCHAR, portal_rows BIGINT, fetched DATE)")
    for name, f in listing.items():
        con.execute("INSERT INTO files VALUES (?, ?, ?, ?, ?)", [name, f["dataset"], f["resource"], f["rows"], f["fetched"]])
    if os.path.exists(p("nobid.csv")):
        table("nobid", "no VARCHAR, kind VARCHAR, approved DATE, dept VARCHAR, dept_raw VARCHAR, who VARCHAR, payee VARCHAR, dba VARCHAR, "
              "original DOUBLE, amended DOUBLE, value DOUBLE, what VARCHAR, superseded_by VARCHAR", read_nobid(p("nobid.csv")))
    files = [(int(re.search(r"(\d{4})", os.path.basename(f))[1]), f) for f in sorted(glob.glob(p("outreach-*.csv")))]
    if files:
        table("outreach", "yr INTEGER, bu VARCHAR, dept VARCHAR, contract VARCHAR, supplier VARCHAR, role VARCHAR, prime VARCHAR, "
              "campaign VARCHAR, start DATE, finish DATE, paid DOUBLE, from_media BOOLEAN, amount DOUBLE, lines INTEGER", read_outreach(files))
    if os.path.exists(p("po.csv")):
        con.create_function("dept_name", dept_name, ["VARCHAR"], "VARCHAR")
        con.execute(f"""CREATE TEMP TABLE lines AS
            SELECT "Department Name" d, trim(regexp_replace("Supplier Name", '\\s+', ' ', 'g')) s, "Fiscal Year" fy, "Purchase Order Number" po,
                   "Acquisition Method" m, "Item Name" item, "Supplier Zip Code" zip, try_cast("Creation Date" AS DATE) cd,
                   try_cast(replace(replace(regexp_replace("Total Price", '[$, ]', '', 'g'), '(', '-'), ')', '') AS DOUBLE) v
            FROM read_csv('{p("po.csv")}', header=true, all_varchar=true, quote='"', escape='"', max_line_size=10000000)""")
        n, tot = con.execute("SELECT count(*), sum(v) FROM lines").fetchone()
        log(f"po.csv: {n:,} lines, ${tot:,.0f}")
        # an order's lines are added up, and so are its amendments: each one lists the money it adds
        con.execute("""CREATE TABLE po AS WITH o AS (
                SELECT d, s, fy, po, sum(v) v, count(*) n, bool_or(m IN ('NCB', 'Special Category Request (SCR)')) nobid, arg_max(item, v) item,
                       any_value(zip) zip, min(cd) c1, max(cd) c2 FROM lines
                WHERE s <> '' AND NOT regexp_matches(s, '^(unknown|various|n/?a|tbd|none|confidential)\\b', 'i') GROUP BY ALL)
            SELECT any_value(dept_name(d)) dept, d dept_raw, s supplier, any_value(zip) zip, fy, count(*) orders, sum(n) lines, sum(v) AS value,
                   count(*) FILTER (WHERE nobid) nobid_orders, coalesce(sum(v) FILTER (WHERE nobid), 0) nobid_value,
                   arg_max(po, v) top_po, max(v) top_value, left(arg_max(item, v), 120) top_item, min(c1) first_date, max(c2) last_date
            FROM o GROUP BY d, s, fy HAVING sum(v) > 0""")
        log("po:", "{:,} department-supplier-years, {:,} suppliers, ${:,.0f}".format(
            *con.execute("SELECT count(*), count(DISTINCT supplier), sum(value) FROM po").fetchone()))
    con.execute("CREATE TABLE stage_meta AS SELECT current_date AS staged_at")
    con.close()


ALL = "nobid,outreach,po"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("raw")
    f.add_argument("--only", default=ALL)
    f.add_argument("--force", action="store_true", help="fetch the 2012-2015 purchase orders again")
    s = sub.add_parser("stage")
    s.add_argument("raw")
    s.add_argument("out")
    a = ap.parse_args(argv)
    if a.cmd == "fetch":
        sys.exit(0 if fetch(a.raw, a.only.split(","), a.force) else 1)
    stage(a.raw, a.out)


if __name__ == "__main__":
    main()
