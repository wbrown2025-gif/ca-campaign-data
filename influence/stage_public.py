"""Public money and public office records added December 25, 2026, fetched and staged into one database.

    python -m influence.stage_public fetch RAW_DIR [--only bonds,la,sf,ag,epostcard,appts,fec]
    python -m influence.stage_public stage RAW_DIR public.duckdb [--fec-dir FEC_DIR]

Sources (all official, no key):
  bonds      State Treasurer (CDIAC) DebtWatch: every public debt issue, with the underwriter, financial advisor,
             counsel, trustee, placement agent and buyer, and the fees the issuer reported (77,000 since 1981)
  la         City of Los Angeles Controller, Checkbook L.A.: payments summed by vendor, department and fiscal year
  sf         City and County of San Francisco: vouchers paid by vendor, department and fiscal year; supplier contracts
             (with the sole-source flag); Ethics Commission Form 126 (who runs and subcontracts for a firm whose
             contract an elected officer approved), gifts of travel and gifts to departments. The portal moved to
             data.sf.gov in December 2026; the old address answers with a redirect page instead of data.
  ag         California Attorney General: charities that may not operate or solicit (delinquent, suspended, revoked...),
             and commercial fundraisers' yearly reports (what was raised and what the charity got)
  epostcard  IRS Form 990-N e-Postcards: the principal officer of nonprofits too small for a full return
  appts      Governor's Office press releases announcing appointments (WordPress API), read one person at a time
  fec        FEC operating expenditures (oppexpYY.zip), the vendors federal committees paid

Tables written: bonds, city_pay, sf_contracts, sf_people, sf_travel, sf_gifts, ag_status, ag_fund, epostcard, appts,
fec_spend, stage_meta. A source whose files are missing gets no table, and the loader skips it.
"""
import argparse
import csv
import glob
import html
import json
import os
import re
import subprocess
import sys
import time
import zipfile
from datetime import date

import duckdb

UA = "Mozilla/5.0 (compatible; research data client)"
SF, LA = "https://data.sf.gov/resource", "https://controllerdata.lacity.org/resource"
AG = "https://oag.ca.gov/sites/all/files/agweb"
DEBT = "https://debtwatch.treasurer.ca.gov/api/dataset/issues/search"
GOV = "https://www.gov.ca.gov/wp-json/wp/v2/posts"
SINCE = 2015
csv.field_size_limit(10 ** 8)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def curl(dest, *args, check=None):
    """Download to dest through curl, keeping the old file when the new one fails or does not look right."""
    part = dest + ".part"
    r = subprocess.run(["curl", "-sSfL", "--retry", "3", "--retry-delay", "10", "--max-time", "900", "-A", UA,
                        "-o", part, *args], capture_output=True, text=True)
    ok = r.returncode == 0 and os.path.getsize(part) > 0 and (check is None or check(part))
    if ok:
        os.replace(part, dest)
        log("got", os.path.basename(dest), f"{os.path.getsize(dest):,} bytes")
    else:
        if os.path.exists(part):
            os.remove(part)
        log("FAILED", os.path.basename(dest), r.stderr.strip()[:200], "(older file kept)" if os.path.exists(dest) else "")
    return ok


def is_csv(path):
    """Not an HTML page served with status 200 (data.sfgov.org answers that way since it moved)."""
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        head = f.read(200).lstrip().lower()
    return "," in head and not head.startswith("<")


def soda(dest, base, ds, select="*", group=None, order=":id"):
    args = ["-G", f"{base}/{ds}.csv", "--data-urlencode", f"$select={select}", "--data-urlencode", "$limit=3000000"]
    if group:
        args += ["--data-urlencode", f"$group={group}"]
        order = group
    return curl(dest, *args, "--data-urlencode", f"$order={order}", check=is_csv)


def fetch(raw, only):
    os.makedirs(raw, exist_ok=True)
    p = lambda n: os.path.join(raw, n)
    ok = True
    if "bonds" in only:
        body = json.dumps({"filters": {}, "pagination": {"pageNumber": 1, "pageSize": 100000}, "searchTerm": "",
                           "sorting": {"columnId": "CDIACNumber", "ascending": False}})
        ok &= curl(p("bonds.json"), "-X", "PUT", "-H", "Content-Type: application/json", "-d", body, DEBT,
                   check=lambda f: os.path.getsize(f) > 10 ** 7)
    if "la" in only:
        ok &= soda(p("la_pay.csv"), LA, "pggv-e4fn", "vendor_name,department_name,fiscal_year,sum(dollar_amount) as amt,"
                   "count(*) as n,min(transaction_date) as d1,max(transaction_date) as d2",
                   "vendor_name,department_name,fiscal_year")
    if "sf" in only:
        ok &= soda(p("sf_pay.csv"), SF, "n9pm-xkyq", "vendor,department,fiscal_year,non_profit_indicator,"
                   "sum(vouchers_paid) as amt,count(*) as n", "vendor,department,fiscal_year,non_profit_indicator")
        for ds, name in (("cqi5-hm2d", "sf_contracts"), ("mczm-4vxi", "sf_126"), ("snqf-y894", "sf_travel"),
                         ("s8hw-bn9n", "sf_travel_by"), ("uac5-pxnx", "sf_deptgifts")):
            ok &= soda(p(name + ".csv"), SF, ds)
    if "ag" in only:
        ok &= curl(p("ag-not-operate.csv"), f"{AG}/pdfs/charities/reports/charities-may-not-operate.csv", check=is_csv)
        for y in range(2019, date.today().year + 1):
            if not os.path.exists(p(f"ag-pf-{y}.csv")) or y >= date.today().year - 2:
                got = curl(p(f"ag-pf-{y}.csv"), f"{AG}/xml/charities/ag-pf-{y}.csv", check=is_csv)
                ok &= got or y >= date.today().year - 1      # the newest years are posted late
    if "epostcard" in only:
        ok &= curl(p("epostcard.zip"), "https://apps.irs.gov/pub/epostcard/data-download-epostcard.zip",
                   check=zipfile.is_zipfile)
    if "appts" in only:
        os.makedirs(p("appts"), exist_ok=True)
        for page in range(1, 41):
            dest = p(f"appts/{page}.json")
            if not curl(dest, f"{GOV}?search=announces+appointments&per_page=100&page={page}"
                              "&_fields=id,date,link,title,content"):
                ok = False
                break
            if len(json.load(open(dest))) < 100:
                break
            time.sleep(1)
    if "fec" in only:
        for y in range(2020, date.today().year + 2, 2):
            dest = p(f"oppexp{y % 100}.zip")
            if not os.path.exists(dest) or y >= date.today().year - 1:
                ok &= curl(dest, f"https://www.fec.gov/files/bulk-downloads/{y}/oppexp{y % 100}.zip",
                           check=zipfile.is_zipfile)
    return ok


# ---- appointments -----------------------------------------------------------------------------------------------

SUFFIX = r"(?:,? (?:Jr\.?|Sr\.?|II|III|IV|M\.?D\.?|Ph\.?D\.?|J\.?D\.?|Esq\.?|DrPH|MPH|RN|DVM|O\.?D\.?|D\.?O\.?|DDS))*"
APPT = re.compile(r"(?P<name>[A-Z][\w.'’“”\"()\- ]{2,60}?)" + SUFFIX + r",(?: (?P<age>\d\d),)? of (?:the )?"
                  r"(?P<city>[A-Z][A-Za-z .'’\-]{2,30}?)(?:, [A-Z][A-Za-z. ]+)?, "
                  r"(?P<verb>has been|have been|was|will be|will serve|has) (?P<rest>[^\n]+)")
WHAT = re.compile(r"^(?:recently |also )?(?P<how>re-?appointed|appointed|designated|named|elevated|nominated|promoted)"
                  r"(?: to serve)?(?: and (?:designated|appointed|reappointed))? (?:as |to )?(?:the )?(?P<what>.+?)"
                  r"(?:, where |, a position |(?<![ .][A-Z])\. |\.$|, effective |; |$)")
JOB = re.compile(r"\bhas (?:been|served as|worked as|served|worked)(?: an?| the)? (?P<title>(?:(?! since | and has | and was |, where )[^.]){3,140}?) (?:at|for|with) "
                 r"(?:the )?(?P<org>[A-Z][^.;]{2,110}?)(?:\.(?= )| since| and (?:an? |has |was )|, where|;)")
PAY = re.compile(r"compensation (?:for [a-z ]+ )?is \$?([\d,]+)")
PARTY = re.compile(r"\bis (?:a |an |registered )?(Democrat|Republican|without party preference|no party preference|"
                   r"American Independent|Libertarian|Green)")
HEAD = re.compile(r"^(SACRAMENTO|SAN |LOS |News\b|\W+)")


def plain(h):
    """Text of a WordPress post: page-builder codes and tags out, one paragraph a line."""
    h = html.unescape(h or "")
    h = re.sub(r"\[/?et_pb[^\]]*\]", " ", h)
    h = re.sub(r"</(p|div|li|h\d)>|<br ?/?>", "\n", h)
    h = re.sub(r"<[^>]+>", "", h).replace("\u202f", " ").replace("\xa0", " ")
    # some posts run the names together after "the following appointments:"
    h = re.sub(r"(appointments?:)(?=[A-Z])", r"\1\n", h)
    h = re.sub(r"((?:Democrat|Republican|preference|compensation|confirmation)\.)\s*(?=[A-Z][\w.'’ \-]{3,60}, (?:\d\d, )?of )", r"\1\n", h)
    return re.sub(r"[ \t]+", " ", h)


def read_appts(raw):
    out, seen = [], set()
    for f in sorted(glob.glob(os.path.join(raw, "appts", "*.json"))):
        for post in json.load(open(f)):
            if post["id"] in seen:
                continue
            seen.add(post["id"])
            for line in plain(post["content"]["rendered"]).split("\n"):
                m = APPT.search(line.strip()[:4000])
                if not m or m.start() > 120:
                    continue
                w = WHAT.match(m["rest"])
                if not w:
                    continue
                name = re.sub(r"\s*[“\"(][^”\")]*[”\")]\s*", " ", m["name"]).strip(" ,")
                name = re.sub(r"^(?:.*:\s*|Judge |Justice |Dr\. |Hon\. )", "", name)
                if not 2 <= len(name.split()) <= 5:
                    continue
                j, pay, party = JOB.search(m["rest"]), PAY.search(line), PARTY.search(line)
                out.append((post["id"], post["date"][:10], post["link"], name, m["city"].strip(), w["how"],
                            w["what"].strip(" ,.")[:240], (j and j["title"].strip()[:140]) or None,
                            (j and j["org"].strip(" ,")[:110]) or None,
                            float(pay[1].replace(",", "")) if pay and pay[1].strip(",") else None,
                            party and party[1]))
    return out


# ---- staging ----------------------------------------------------------------------------------------------------

def rows(path, enc="utf-8-sig"):
    with open(path, encoding=enc, errors="replace", newline="") as f:
        for r in csv.DictReader(f):
            yield {k: (v or "").strip() for k, v in r.items() if k}


def num(s):
    try:
        return float(str(s).replace(",", "").replace("$", ""))
    except ValueError:
        return None


def us_date(s):
    m = re.fullmatch(r"(\d\d?)/(\d\d?)/(\d{4})", s or "")
    return f"{m[3]}-{int(m[1]):02d}-{int(m[2]):02d}" if m else ((s or "")[:10] or None)


ROLES = (("LeadUnderwriter", "Lead underwriter", None), ("FinancialOrMunicipalAdvisor", "Financial advisor", "FinancialOrMunicipalAdvisorFee"),
         ("BondCounsel", "Bond counsel", "BondCounselFee"), ("CoBondCounsel", "Co-bond counsel", "CoBondCounselFee"),
         ("DisclosureCounsel", "Disclosure counsel", "DisclosureCounselFee"),
         ("BorrowersCounsel", "Borrower's counsel", "BorrowersCounselFee"),
         ("TrusteeOrPayingAgent", "Trustee or paying agent", "TrusteeOrPayingAgentFee"),
         ("PlacementAgent", "Placement agent", "PlacementAgentFee"), ("PurchaserOrLender", "Buyer or lender", None))


def stage(raw, out, fec_dir=None):
    p = lambda n: os.path.join(raw, n)
    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)

    def table(name, cols, data):
        con.execute(f"CREATE TABLE {name} ({cols})")
        data = list(data)
        width = len(data[0]) if data else 0
        tmp = f"{out}.{name}.csv"
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows([["" if v is None else v for v in r] for r in data])
        if data:
            con.execute(f"COPY {name} FROM '{tmp}' (HEADER false, NULLSTR '', QUOTE '\"', ESCAPE '\"', DELIMITER ',')")
        os.remove(tmp)
        log(f"{name}: {len(data):,} rows, {width} columns")

    if os.path.exists(p("bonds.json")):
        recs = [r for r in json.load(open(p("bonds.json")))["records"]
                if r["SoldStatus"] == "Sold" and (r["SaleDate"] or "") >= str(SINCE)
                and not (r["Issuer"] or "").startswith("Z_")]

        def bonds():
            for r in recs:
                for field, role, fee in ROLES:
                    who = (r.get(field) or "").strip()
                    if not who or who.startswith("("):
                        continue
                    if field == "LeadUnderwriter":
                        amt = sum(r.get(k) or 0 for k in ("UnderwriterTakedown", "UnderwriterMgmtFee")) or None
                    else:
                        amt = r.get(fee) or None if fee else None
                    # a fee above 5% of the bonds is a typing slip (one advisor's fee is given as $80,000,000)
                    if amt and amt > 0.05 * (r["PrincipalAmount"] or 0) and amt > 100000:
                        amt = None
                    yield (r["CDIACNumber"], r["Issuer"].strip(), r["IssuerGroup"], r["IssuerCounty"], role, who, amt,
                           r["PrincipalAmount"], r["SaleDate"][:10], (r["ProjectSeriesOrName"] or r["IssueName"] or "")[:120],
                           r["DebtType"], r["SaleTypeCompOrNeg"])
        table("bonds", "cdiac VARCHAR, issuer VARCHAR, grp VARCHAR, county VARCHAR, role VARCHAR, firm VARCHAR, fee DOUBLE, "
              "principal DOUBLE, sold DATE, project VARCHAR, debt VARCHAR, sale VARCHAR", bonds())

    def city_pay():
        if os.path.exists(p("la_pay.csv")):
            for r in rows(p("la_pay.csv")):
                fy = int(num(r["fiscal_year"]) or 0)
                if r["vendor_name"] and fy >= SINCE:
                    yield "la", r["vendor_name"], r["department_name"], fy, num(r["amt"]) or 0, int(num(r["n"]) or 0), \
                        r["d1"][:10] or None, r["d2"][:10] or None, None
        if os.path.exists(p("sf_pay.csv")):
            for r in rows(p("sf_pay.csv")):
                fy = int(num(r["fiscal_year"]) or 0)
                if r["vendor"] and fy >= SINCE:
                    # San Francisco gives no payment dates: the fiscal year (July to June) stands in
                    yield "sf", r["vendor"], r["department"], fy, num(r["amt"]) or 0, int(num(r["n"]) or 0), \
                        f"{fy - 1}-07-01", min(f"{fy}-06-30", date.today().isoformat()), r["non_profit_indicator"] or None
    if os.path.exists(p("la_pay.csv")) or os.path.exists(p("sf_pay.csv")):
        table("city_pay", "city VARCHAR, vendor VARCHAR, dept VARCHAR, fy INTEGER, amt DOUBLE, n BIGINT, d1 DATE, d2 DATE, "
              "nonprofit VARCHAR", city_pay())
    if os.path.exists(p("sf_contracts.csv")):
        table("sf_contracts", "no VARCHAR, title VARCHAR, start DATE, finish DATE, kind VARCHAR, authority VARCHAR, sole BOOLEAN, "
              "dept VARCHAR, prime VARCHAR, supplier VARCHAR, part VARCHAR, agreed DOUBLE, paid DOUBLE",
              ((r["contract_no"], r["contract_title"][:160], r["term_start_date"][:10] or None, r["term_end_date"][:10] or None,
                r["contract_type"][:80], r["purchasing_authority"][:120], r["sole_source_flg"].upper() in ("X", "Y", "YES", "TRUE"),
                r["department"], r["prime_contractor"], r["project_team_supplier"], r["project_team_constituent"],
                num(r["agreed_amt"]), num(r["pmt_amt"])) for r in rows(p("sf_contracts.csv"))))
    if os.path.exists(p("sf_126.csv")):
        table("sf_people", "filing VARCHAR, filed DATE, firm VARCHAR, firm_city VARCHAR, role VARCHAR, first VARCHAR, last VARCHAR, "
              "entity VARCHAR, amount DOUBLE, what VARCHAR, office VARCHAR",
              ((r["service_now_number"], r["filing_date"][:10] or None, r["contractor_name"], r["contractor_city"],
                r["entity_or_contractor_type"], r["first_name"], r["last_name"], r["entity_or_sub_contractor_name"],
                num(r["contract_amount"]), r["contract_description"][:160], r["office"])
               for r in rows(p("sf_126.csv")) if r["contractor_name"]))
    if os.path.exists(p("sf_travel.csv")):
        by = {}
        for r in rows(p("sf_travel_by.csv")) if os.path.exists(p("sf_travel_by.csv")) else ():
            by.setdefault(r["docusignid"], []).append(r["contributor"])
        table("sf_travel", "id VARCHAR, official VARCHAR, position VARCHAR, purpose VARCHAR, start DATE, payer VARCHAR, payer_city VARCHAR, "
              "amount DOUBLE, donors VARCHAR",
              ((r["docusignid"], r["electedofficername"], r["electedofficerposition"], r["purposetrip"][:160], r["startdate"][:10] or None,
                r["entityname"], r["entitycity"], num(r["amountgifted"]), "; ".join(by.get(r["docusignid"], []))[:300] or None)
               for r in rows(p("sf_travel.csv")) if r["entityname"]))
    if os.path.exists(p("sf_deptgifts.csv")):
        table("sf_gifts", "id VARCHAR, dept VARCHAR, donor VARCHAR, received DATE, amount DOUBLE, what VARCHAR, contract VARCHAR",
              ((r["envelope_id"], r["maininformation_departmentnamelookup"], r["giftslist_listofgifts_donorname"],
                r["giftslist_listofgifts_datereceived"][:10] or None, num(r["giftslist_listofgifts_totaldollarvalue"]),
                "; ".join(x for x in (r["giftslist_listofgifts_descriptionofgift"], r["giftslist_listofgifts_purposeanduse"]) if x)[:200],
                r.get("giftslist_listofgifts_departmentcontract", "")[:120])
               for r in rows(p("sf_deptgifts.csv")) if r["giftslist_listofgifts_donorname"]))
    if os.path.exists(p("ag-not-operate.csv")):
        table("ag_status", "status VARCHAR, reg VARCHAR, ein VARCHAR, sos VARCHAR, name VARCHAR, city VARCHAR, st VARCHAR, issued DATE",
              ((r["Registration Status"], r["Registration Number"], re.sub(r"\D", "", r["FEIN"]) or None, r["SOS Entity Number"],
                r["Entity Name"], r["City"], r["State"], us_date(r["Current Issuance Date"])) for r in rows(p("ag-not-operate.csv"))))
        table("ag_fund", "yr INTEGER, kind VARCHAR, charity VARCHAR, city VARCHAR, st VARCHAR, firm VARCHAR, firm_city VARCHAR, "
              "firm_st VARCHAR, raised DOUBLE, got DOUBLE",
              ((int(f[-8:-4]), r["PF Type"], r["Charity Name"], r["Charity City"], r["Charity State"], r["PF Name"], r["PF City"],
                r["PF State"], num(r["Revenue"]), num(r["To Charity"]))
               for f in sorted(glob.glob(p("ag-pf-*.csv"))) for r in rows(f, "cp1252" if b"\xef\xbb\xbf" != open(f, "rb").read(3) else "utf-8-sig")
               if r.get("Charity Name") and r.get("PF Name")))
    if os.path.exists(p("epostcard.zip")):
        with zipfile.ZipFile(p("epostcard.zip")) as z, open(out + ".ep", "wb") as f:
            with z.open(z.namelist()[0]) as src:
                for line in src:
                    c = line.rstrip(b"\r\n").split(b"|")
                    if len(c) >= 21 and (c[20] == b"CA" or c[13] == b"CA"):   # organization's or officer's state
                        f.write(b"|".join(x.replace(b'"', b"") for x in (c[0], c[1], c[2], c[3], c[8], c[11], c[13], c[18], c[20])) + b"\n")
        con.execute(f"""CREATE TABLE epostcard AS SELECT * EXCLUDE rk FROM (
              SELECT *, row_number() OVER (PARTITION BY ein ORDER BY yr DESC) rk FROM read_csv('{out}.ep', delim='|', header=false,
                quote='', escape='', ignore_errors=true, columns={{'ein':'VARCHAR','yr':'INTEGER','name':'VARCHAR','terminated':'VARCHAR',
                'officer':'VARCHAR','off_city':'VARCHAR','off_st':'VARCHAR','city':'VARCHAR','st':'VARCHAR'}})) WHERE rk = 1""")
        os.remove(out + ".ep")
        log("epostcard:", con.execute("SELECT count(*) FROM epostcard").fetchone()[0], "California groups")
    if glob.glob(p("appts/*.json")):
        table("appts", "post VARCHAR, posted DATE, url VARCHAR, name VARCHAR, city VARCHAR, how VARCHAR, seat VARCHAR, title VARCHAR, "
              "employer VARCHAR, pay DOUBLE, party VARCHAR", read_appts(raw))
    zips = sorted(glob.glob(p("oppexp*.zip")))
    if zips:
        con.execute("CREATE TABLE fec_spend (cmte VARCHAR, payee VARCHAR, city VARCHAR, st VARCHAR, ent VARCHAR, total DOUBLE, n BIGINT, "
                    "d1 DATE, d2 DATE, purpose VARCHAR, image VARCHAR)")
        ca = set()
        for f in glob.glob(os.path.join(fec_dir or "", "cm*", "*.txt")):
            for line in open(f, encoding="utf-8", errors="replace"):
                c = line.split("|")
                if len(c) > 6 and c[6] == "CA":
                    ca.add(c[0])
        tmp = out + ".opp"
        with open(tmp, "w", encoding="utf-8") as g:
            for f in zips:
                with zipfile.ZipFile(f) as z, z.open(z.namelist()[0]) as src:
                    for line in src:
                        c = line.decode("utf-8", "replace").rstrip("\n").split("|")
                        # memo lines repeat a payment itemized elsewhere (a card bill and its charges)
                        if len(c) > 20 and c[0] in ca and c[18] != "X":
                            g.write("|".join(x.replace("|", " ").replace('"', "") for x in
                                             (c[0], c[8], c[9], c[10], c[20], c[12], c[13], c[15], c[4], c[1], c[23] if len(c) > 23 else "")) + "\n")
        con.execute(f"""INSERT INTO fec_spend
            SELECT cmte, any_value(payee), any_value(city), any_value(st), any_value(ent), sum(amt), count(*), min(d), max(d),
                   max_by(purpose, amt), max_by(image, d)
            FROM (SELECT DISTINCT cmte, trim(payee) payee, city, st, ent, try_strptime(dt, '%m/%d/%Y')::DATE d, try_cast(amt AS DOUBLE) amt,
                         purpose, image, tran FROM read_csv('{tmp}', delim='|', header=false, quote='', escape='', ignore_errors=true,
                  columns={{'cmte':'VARCHAR','payee':'VARCHAR','city':'VARCHAR','st':'VARCHAR','ent':'VARCHAR','dt':'VARCHAR','amt':'VARCHAR',
                           'purpose':'VARCHAR','image':'VARCHAR','amnd':'VARCHAR','tran':'VARCHAR'}}))
            WHERE payee <> '' GROUP BY cmte, upper(payee) HAVING sum(amt) >= 1000""")
        os.remove(tmp)
        log("fec_spend:", con.execute("SELECT count(*), round(sum(total)/1e6) FROM fec_spend").fetchone(), "committee-payee pairs, $M")
    con.execute("CREATE TABLE stage_meta AS SELECT current_date AS staged_at")
    con.close()


ALL = "bonds,la,sf,ag,epostcard,appts,fec"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("raw")
    f.add_argument("--only", default=ALL)
    s = sub.add_parser("stage")
    s.add_argument("raw")
    s.add_argument("out")
    s.add_argument("--fec-dir")
    a = ap.parse_args(argv)
    if a.cmd == "fetch":
        sys.exit(0 if fetch(a.raw, set(a.only.split(","))) else 1)
    stage(a.raw, a.out, a.fec_dir)


if __name__ == "__main__":
    main()
