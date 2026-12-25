"""More city money: San Diego purchasing and leases, San Francisco contract approvals, Form 700s, behests, campaign
consultants and expenditure lobbyists, Los Angeles awards and housing loans, ethics fines and public campaign funds.

    python -m influence.stage_cities2 fetch RAW_DIR [--only sd,approvals,f700,ethics,la,oak]
    python -m influence.stage_cities2 stage RAW_DIR cities2.duckdb

Downloaded files are untrusted: run it isolated, python3 -I influence/stage_cities2.py ...

Sources (all official open data, no key):
  sd         City of San Diego (seshat.datasd.org): purchase orders since July 2009 by line (335 MB, kept gzipped),
             goods and services contracts, leases of city property
  approvals  SF Ethics Form 126(f)(4), 2018 to March 2026: the contracts elected officers approved, with each firm's
             directors, officers, owners and subcontractors. stage_public has the form's successor, from January 2026
  f700       SF Form 700 schedules since 2014 (all departments and commissions file with the Ethics Commission)
  ethics     SF behested payments (Forms 803, 3600, 3610b), contributions to committees at an officer's behest (114.5),
             campaign consultants' clients, expenditure lobbyists' payments, business entity contributors with city
             contracts (124), penalties, public campaign funds
  la         LA contract awards posted on RAMP (with the sole-source ones), and Housing Department project loans
  oak        Oakland Public Ethics Commission fines, and public campaign funds

Rules
- Phones, e-mail and street addresses are not asked for, and are dropped from files that come whole.
- An amended SF filing names no original, so an earlier filing is dropped only when a later one marked Amendment has the
  same officer and firm (or payee, or committee and entity) and gives the first one's date as its original filing date.
- Form 700 gifts and travel are kept for every filer, but not gifts from family, or from a person to staff.
  Income, stocks and businesses are kept only for people who decide (DECIDES: elected officers, board and commission
  members, department heads and directors), not for rank and file staff. Real property and loans are not read. A line repeated on a later statement is kept once.
- San Diego amounts are orders placed, not payments made. Awards are what LA said it awarded, not payments either:
  dollar amounts that are plainly codes (the contract number, a row of nines) are emptied.
"""
import argparse
import csv
import gzip
import os
import re
import subprocess
import sys
import time
from collections import defaultdict

import duckdb

UA = "Mozilla/5.0 (compatible; data-refresh)"
SF, LA, OAK = ("https://data.sf.gov/resource", "https://data.lacity.org/resource", "https://data.oaklandca.gov/resource")
SD = "https://seshat.datasd.org"
SINCE_FY = 2015
csv.field_size_limit(10 ** 8)
F7 = "id,filerid,filingid,filername,filingdate,departmentname,positionname,periodstart,"

# file name: (group, address, dataset id, columns)
SODA = {
    "sf_126f4": ("approvals", SF, "czjm-dat8", "docusignid,filing,filingtype,datesigned,originalfilingdate,electiveofficername,"
                 "electiveofficeroffice,contractapprovalboard,boardname,contractorname,contractdate,contractfilenumber,"
                 "contractdescription,descriptionofamount,departmentcontactdepartmentname,departmentcontactdepartmentcode,"
                 "partytype,partyfirstname,partylastname"),
    "sf_700_d": ("f700", SF, "y9be-fypm", F7 + "nameofsource,businessactivity,city,state,amount,description,giftdate"),
    "sf_700_e": ("f700", SF, "e67f-ux3j", F7 + "nameofsource,businessactivity,city,state,amount,typeofpayment,traveldescription,startdate"),
    "sf_700_c": ("f700", SF, "u5rm-p23y", F7 + "nameofincomesource,incomebusinessactivity,incomebusinessposition,incomecity,incomestate,"
                 "incomegrossincome,incomegrossincomeasrange,reasonforincome"),
    "sf_700_a1": ("f700", SF, "mwqh-x2wn", F7 + "nameofbusinessentity,businessdescription,fairmarketvalue,fairmarketvalueasrange,"
                  "natureofinvestment,dateacquired,datedisposed"),
    "sf_700_a2": ("f700", SF, "64rb-55bi", F7 + "entityname,description,city,state,businesstype,businessposition,fairmarketvalueschedulea2,"
                  "fairmarketvalueschedulea,grossincomereceivedasrange,incomesources,datedisposed"),
    "sf_803": ("ethics", SF, "2nqb-h7k4", "*"),
    "sf_3600": ("ethics", SF, "59sr-386y", "docusignid,filing,filingtype,commissionername,agencyname,payeename,payeecity,purposetype,"
                "paymentdescription"),
    "sf_3600_pay": ("ethics", SF, "ibrg-quig", "docusignid,payorname,pmtdate,pmtamt,pmttype,inkinddesc"),
    "sf_3610": ("ethics", SF, "7vmk-cq9e", "docusignid,filing,filingtype,datesigned,originalfilingdate,officername,agencyname,payeename,"
                "payeecity,purposetype,paymentdescription"),
    "sf_3610_pay": ("ethics", SF, "m9gk-e9r5", "docusignid,payorname,pmtdate,pmtamt,paymenttype,inkinddesc"),
    "sf_1145": ("ethics", SF, "hyuc-khdi", "docusignid,filing,filingtype,datesigned,originalfilingdate,committeename,fppcid,"
                "cityelectiveofficername,cityelectiveofficertitle,contributiontotal"),
    "sf_1145_pay": ("ethics", SF, "mq45-f9zi", "*"),
    "sf_consult_old": ("ethics", SF, "tc9q-72uj", "*"),
    "sf_consult": ("ethics", SF, "vhmd-43ef", "envelope_id,docusign_filing,datesigned,campaignconsultantname,"
                   "sfeccampaignconsultantreportclients_clientlist_clientname as client,"
                   "sfeccampaignconsultantreportclients_clientlist_economicconsiderationreceived as amount,filinginformation_filingtype,"
                   "filinginformation_reportingperiod_reportingperiodstartdate as d1,filinginformation_reportingperiod_reportingperiodenddate as d2"),
    "sf_exp_lobby": ("ethics", SF, "tj9j-y748", "id,fromfiling,date,lobbyistname,payeename,payeecity,payeestate,description,experts,amount"),
    "sf_124": ("ethics", SF, "tsy6-7xfs", "docusignid,filing,filingtype,datesigned,originalfilingdate,committeename,fppcid,businessentityname,"
               "businessentitycity,businessentitystate,principalofficername,principalofficertitle,contributiontotal,datethresholdreached"),
    "sf_124_contracts": ("ethics", SF, "ssx6-3d9r", "*"),
    "sf_fines": ("ethics", SF, "yre9-mzkb", "*"),
    "sf_public": ("ethics", SF, "dbak-p2fq", "*"),
    "la_awards": ("la", LA, "h8mw-iegk", "name,oppid,opptype,opptitle,awarddept,vendorname,awardamt,awarddate,contractno,effectivedate,"
                  "expdate,documenturl,lastmodifieddate"),
    "la_housing": ("la", LA, "mymu-zi3s", "project_number,name,site_cd,developer,management_company,hcidla_funded,tax_exempt_conduit_bond,"
                   "tdc,date_funded,in_service_date,project_total_units,council_district,reporturl2"),
    "oak_fines": ("oak", OAK, "djbd-zes9", "*"),
    "oak_public": ("oak", OAK, "mis7-2mb3", "*"),
}
FILES = {"sd_contracts.csv": f"{SD}/purchasing_contracting/goods_and_services_contract_spend_datasd.csv",
         "sd_leases.csv": f"{SD}/city_owned_properties_leases/city_property_leases_datasd.csv",
         "sd_orders.csv.gz": f"{SD}/purchasing_contracting/purchase_order_vendors_datasd.csv"}


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def curl(dest, *args):
    """Download to dest (gzipped when it ends in .gz), keeping the old file when the new one fails or is not a CSV."""
    part = dest + ".part"
    p = subprocess.Popen(["curl", "-sSf", "--retry", "4", "--retry-delay", "10", "--max-time", "1800", "-A", UA, *args],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    size, head = 0, b""
    with (gzip.open(part, "wb", 6) if dest.endswith(".gz") else open(part, "wb")) as f:
        while chunk := p.stdout.read(1 << 20):
            head = head or chunk[:200]
            size += len(chunk)
            f.write(chunk)
    err = p.stderr.read().decode("utf-8", "replace").strip()
    # an address that moved answers with a web page and status 200
    ok = p.wait() == 0 and b"," in head and not head.lstrip(b"\xef\xbb\xbf \r\n").startswith(b"<")
    if ok:
        os.replace(part, dest)
        log("got", os.path.basename(dest), f"{size:,} bytes")
    else:
        os.remove(part)
        log("FAILED", os.path.basename(dest), err[:200], "(older file kept)" if os.path.exists(dest) else "")
    return ok


def fetch(raw, only):
    os.makedirs(raw, exist_ok=True)
    ok = True
    for name, (group, base, ds, cols) in SODA.items():
        if group in only:
            ok &= curl(os.path.join(raw, name + ".csv"), "-G", f"{base}/{ds}.csv", "--data-urlencode", f"$select={cols}",
                       "--data-urlencode", "$limit=3000000", "--data-urlencode", "$order=:id")
            time.sleep(1)
    if "sd" in only:
        for name, url in FILES.items():
            ok &= curl(os.path.join(raw, name), url)
            time.sleep(1)
    return ok


# ---- helpers ----------------------------------------------------------------------------------------------------

def rows(path):
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as f:
        for r in csv.DictReader(f):
            yield {k.lower(): re.sub(r"\s+", " ", v or "").strip() for k, v in r.items() if k}


def num(s):
    try:
        return float(re.sub(r"[$, ]", "", s or ""))
    except ValueError:
        return None


def day(s):
    """'2026-03-10T09:40:47.000' or '7/1/1998' -> '2026-03-10', '1998-07-01'."""
    m = re.fullmatch(r"(\d\d?)/(\d\d?)/(\d{4})", s or "")
    if m:
        return f"{m[3]}-{int(m[1]):02d}-{int(m[2]):02d}"
    return s[:10] if re.match(r"(19|20)\d\d-\d\d-\d\d", s or "") else None


def key(s):
    return re.sub(r"[^A-Z0-9]+", " ", (s or "").upper()).strip()


def link(s):
    m = re.search(r"https?://[^\s)]+", s or "")
    return m[0] if m else None


def first_dollars(s):
    """The first dollar figure in a free-text amount: 'NTE $189,000,000' -> 189000000.0, '$9 million' -> 9000000.0."""
    m = re.search(r"\$\s*([\d,]+(?:\.\d+)?)\s*(million|billion|mm?\b)?", s or "", re.I)
    if not m or not m[1].strip(","):
        return num(s) if re.fullmatch(r"[\d,. ]+", s or "") else None
    return float(m[1].replace(",", "")) * {"b": 1e9, "m": 1e6}.get((m[2] or " ")[0].lower(), 1)


def current(filings, same):
    """Drop a filing a later amendment replaces: the same names, signed on the date the amendment gives as original."""
    gone = set()
    by = defaultdict(list)
    for r in filings:
        by[same(r)].append(r)
    for r in filings:
        if r["filingtype"] == "Amendment" and day(r["originalfilingdate"]):
            gone |= {x["docusignid"] for x in by[same(r)] if day(x["datesigned"]) == day(r["originalfilingdate"])
                     and x["datesigned"] < r["datesigned"] and x["docusignid"] != r["docusignid"]}
    return [r for r in filings if r["docusignid"] not in gone], len(gone)


BLANK = re.compile(r"^(N/?A|NONE|UNKNOWN|TBD|X+|-+|SEE ATTACH.*|ATTACHED.*|VARIOUS.*|)$", re.I)

# Form 700 filers who decide: one of the person's job titles, after any 'Division--', is one of these
DECIDES = re.compile(r"(.*\b)?(commissioner|trustee|(governing )?board member|member)\b(?!ship).*|supervisor|mayor|sheriff|treasurer|"
                     r"controller|assessor(-recorder)?|public defender|district attorney|city attorney|city administrator|"
                     r"(general manager|superintendent|chancellor|president|vice president|chair|department head)\b.*|"
                     r"((executive|managing|department|acting|deputy|division|airport|port)\s+)*directors?( [iv]+)?( \(.*| of .*| for .*|, .*)?|"
                     r"chief( [a-z&]+){1,4} officer.*|chief of .*", re.I)
CITY_JOB = re.compile(r"\b(CITY (AND|OF)? ?(COUNTY )?(OF )?SAN FRANCISCO|CCSF|C C S F|SFUSD|SFMTA|SFPUC|SFDPH|SFDA|SFPD|SFFD|CITY COUNTY|"
                      r"CITY AND COUNTY|SAN FRANCISCO (CITY|COUNTY|DEPARTMENT|DEPT|POLICE|FIRE|UNIFIED|PUBLIC (UTIL|DEFENDER)|DISTRICT ATTORNEY))\b")
NO_SOURCE = re.compile(r"^(rent\w*( income)?|salary|wages|(my )?spouse('?s)?( income| salary)?|self([- ]employed)?|social security.*|retire\w*|pension)$", re.I)
FAMILY = re.compile(r"\b(inherit\w*|parents?|mother|father|mom|dad|in-law|brother|sister|aunt|uncle|grand(ma|pa|mother|father|parents?)|"
                    r"spouse|husband|wife|fianc\w+|boyfriend|girlfriend|down ?-?pay\w*|wedding|student loans?|(college-aged|my) (child|son|daughter)|family (gift|member|trust|friend)|by-?pass trust|"
                    r"insurance trust)\b|\bfianc|^(a )?(cash|check|money)\b|\b(cash gift|gift of (cash|money)|financial help)\b", re.I)
ORG = re.compile(r"\b(INC|LLC|LLP|LP|CO|CORP|COMPANY|ASSOCIAT\w+|FOUNDATION|FUND|UNION|LOCAL|COMMITTEE|COUNCIL|CLUB|CENTER|CENTRE|CITY|COUNTY|SF|"
                 r"SAN FRANCISCO|CALIFORNIA|UNIVERSITY|COLLEGE|SCHOOL|MUSEUM|THEAT\w+|BANK|GROUP|PARTNERS\w*|CHAMBER|HOTEL|RESTAURANT|AIRLINES?|"
                 r"INSTITUTE|SOCIETY|LEAGUE|COALITION|ALLIANCE|NETWORK|PROJECT|AGENCY|DEPARTMENT|COMMISSION|AUTHORITY|CONSUL\w*|GOVERNMENT|"
                 r"MINISTRY|SERVICES?|HEALTH|HOSPITAL|MEDICAL|CONSULTING|ENTERTAINMENT|PRODUCTIONS?|MEDIA|FESTIVAL|OPERA|SYMPHONY|BALLET|"
                 r"GIANTS|WARRIORS|49ERS|HOUSING|DEVELOPMENT|PROPERTIES|REALTY|CAPITAL|VENTURES|LAW|SYSTEMS?|TECHNOLOG\w+|INTERNATIONAL|"
                 r"NATIONAL|AMERICAN|PHILANTHROPIES|INITIATIVE|TRUST|PAC|FOR|OF|THE|AND)\b|[&@0-9]")


def decides(position, department):
    titles = [t.split("--")[-1].strip() for t in re.split(r"\s*[,;]\s*(?=[A-Z])", position)]
    if not position:
        return bool(re.search(r"Board of Supervisors|Commission|Mayor", department))
    return any(DECIDES.fullmatch(t) for t in titles) and not re.search(r"Mayoral Staff", position)


NAME_AND = re.compile(r"\s*;\s*|\s*,?\s+and\s+(?:the\s+)?(?:its\s+)?(?:treasurers?\s+)?(?=[A-Z])|,\s+(?:and\s+)?(?:treasurers?\s+)?(?=[A-Z](?!nc\b|LC\b|LP\b|r\b))")
NOT_NAME = re.compile(r"^(Yes|No|With|Vote|SF|UNIT|A) |^\w+$|\b(Union|Local \d+|Unified|Institutions)\b")


def respondents(s):
    """'X for Mayor, Ann X, and treasurer Bo Y' -> ['X for Mayor', 'Ann X', 'Bo Y'] (the fine is booked on the first).
    A piece that is no name of its own stays in the name before it ('Coleman Advocates for Children and Youth')."""
    s = re.sub(r"\((?:treasurer|candidate)[^)]*\)|, treasurer of .*$", "", s, flags=re.I).strip()
    cuts = [m for m in NAME_AND.finditer(s)]
    ends = [m.start() for m in cuts[1:]] + [len(s)]
    parts, at = [], 0
    for m, end in zip(cuts, ends):
        if ";" in m[0] or not NOT_NAME.search(s[m.end():end]):
            parts.append(s[at:m.start()])
            at = m.end()
    out = []
    for x in parts + [s[at:]]:
        x = re.sub(r"^(CM|Councilmember|Treasurer|treasurer|Candidate|Mayor|Dr\.)\s+", "", x).strip(" ,.")
        if len(x) > 3 and x not in out:
            out.append(x)
    return out or [s]


# ---- staging ----------------------------------------------------------------------------------------------------

def stage(raw, out):
    p = lambda n: os.path.join(raw, n + ".csv")
    has = lambda *n: all(os.path.exists(p(x)) for x in n)
    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)
    con.execute("SET threads=1")
    con.execute("SET memory_limit='1GB'")

    def table(name, cols, data):
        con.execute(f"CREATE TABLE {name} ({cols})")
        tmp, n = f"{out}.{name}.csv", 0
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            for r in data:
                w.writerow(["" if v is None else v for v in r])
                n += 1
        if n:
            con.execute(f"COPY {name} FROM '{tmp}' (HEADER false, NULLSTR '', QUOTE '\"', ESCAPE '\"', DELIMITER ',')")
        os.remove(tmp)
        log(f"{name}: {n:,} rows")

    # ---- San Diego
    orders = os.path.join(raw, "sd_orders.csv.gz")
    if os.path.exists(orders):
        con.execute(f"""CREATE TABLE sd_orders AS
            WITH l AS (SELECT DISTINCT ON (purchasing_document, item) trim(vendor_name) vendor, vendor_number no, city, region st,
                              coalesce(department, 'Not stated') dept, purchasing_document po, try_cast(document_date AS DATE) d,
                              try_cast(effective_price AS DOUBLE) amt, commodity_code_description what
                       FROM read_csv('{orders}', header=true, all_varchar=true, quote='"', escape='"', strict_mode=false)
                       WHERE vendor_name IS NOT NULL)
            SELECT vendor, dept, year(d) + (month(d) >= 7)::INT AS fy, sum(amt) AS amt, count(DISTINCT po) AS n, min(d) AS d1, max(d) AS d2,
                   arg_max(what, amt) AS what, any_value(city) AS city, any_value(st) AS st, min(no) AS vendor_no
            FROM l GROUP BY 1, 2, 3 HAVING fy >= {SINCE_FY} ORDER BY 1, 2, 3""")
        log("sd_orders:", con.execute("SELECT count(*), count(DISTINCT vendor), round(sum(amt) / 1e6) FROM sd_orders").fetchone(),
            "rows, vendors, $M ordered")
    if has("sd_contracts"):
        table("sd_contracts", "no VARCHAR, event VARCHAR, vendor VARCHAR, dept VARCHAR, title VARCHAR, start DATE, finish DATE, "
              "value DOUBLE, spent DOUBLE",
              ((r["ariba_parent_contract"], r["sourcing_event_number"], r["contract_vendor_name"], r["contract_department_name"],
                r["contract_title"][:160], day(r["contract_start_date"]), day(r["contract_expiration_date"]),
                num(r["total_contract_value"]), num(r["contract_spent_value"])) for r in rows(p("sd_contracts"))))
    if has("sd_leases"):
        # homes and hangars rented to people are left out; the city's own funds and departments are not tenants
        person = lambda n: re.match(r"[A-Za-z'\u2019 -]+, [A-Za-z]", n) and not ORG.search(key(n))
        table("sd_leases", "site VARCHAR, lessee VARCHAR, dba VARCHAR, kind VARCHAR, what VARCHAR, status VARCHAR, place VARCHAR, "
              "nonprofit BOOLEAN, start DATE, finish DATE, rent_code VARCHAR, rent DOUBLE",
              ((r["site_code"], r["lessee company"] if len(r["lessee company"]) > 3 else r["lessee_name"], r["lessee_dba"][:80],
                r["lease_record_type"], r["lease_description"][:120], r["lease_status"], r["lease_location_name"][:80],
                r["nonprofit_lessee"] == "1.0", day(r["date_effective"]), day(r["date_sched_termination"]), r["rent_code"],
                num(r["cost_line_amt_usd"])) for r in rows(p("sd_leases"))
               if r["lease_record_type"] not in ("House Rental", "City Use") and r["lessee_name"]
               and not person(r["lessee company"] or r["lessee_name"]) and not re.match(r"City ?(--|of San Diego)", r["lessee_name"], re.I)))

    # ---- San Francisco: contracts elected officers approved
    if has("sf_126f4"):
        filings, people = {}, defaultdict(list)
        for r in rows(p("sf_126f4")):
            filings.setdefault(r["docusignid"], r)
            people[r["docusignid"]].append((r["partytype"], r["partyfirstname"], r["partylastname"]))
        keep, gone = current(list(filings.values()), lambda r: (key(r["contractorname"]), r["electiveofficeroffice"]))
        log(f"126f4: {len(filings):,} filings, {gone} replaced by an amendment")
        keep.sort(key=lambda r: r["datesigned"])
        seen, out_rows = set(), []
        for r in keep:
            # the mayor and the board often each report the same contract: only the first counts
            k = (key(r["contractorname"]), re.sub(r"\D", "", r["descriptionofamount"]) or key(r["contractdescription"])[:60])
            out_rows.append((r["docusignid"], link(r["filing"]), day(r["datesigned"]), r["electiveofficername"] if r["electiveofficername"] not in
                             ("Members", "Office of the Mayor") else None, r["electiveofficeroffice"], r["boardname"] or None, r["contractorname"],
                             day(r["contractdate"]), r["contractfilenumber"][:40], r["contractdescription"][:200], r["descriptionofamount"][:120],
                             first_dollars(r["descriptionofamount"]), r["departmentcontactdepartmentname"],
                             r["departmentcontactdepartmentcode"], r["filingtype"], k in seen))
            seen.add(k)
        table("sf_approvals", "filing VARCHAR, url VARCHAR, signed DATE, officer VARCHAR, office VARCHAR, board VARCHAR, firm VARCHAR, "
              "contract_date DATE, file_no VARCHAR, what VARCHAR, amount_text VARCHAR, amount DOUBLE, dept VARCHAR, dept_code VARCHAR, "
              "kind VARCHAR, repeat BOOLEAN", (r for r in out_rows if r[6]))
        who = {}
        for r in keep:
            for role, first, last in people[r["docusignid"]]:
                entity = None
                first, last = (re.sub(r"\s*\(?\d[\d.]*\s*%\)?", "", x).strip(" ,-") for x in (first, last))
                if role in ("Subcontractor", "Contractor", "Committee") or (role in ("Shareholder", "Owner") and (not first or not last)):
                    entity = re.sub(r"\s+", " ", f"{first} {last}").strip()
                if BLANK.match(f"{first}{last}".strip()) or not r["contractorname"]:
                    continue
                o = who.setdefault((key(r["contractorname"]), role, key(first), key(last)),
                                   [r["contractorname"], role or None, first, last, entity, day(r["datesigned"]), None, None, 0])
                o[6], o[7], o[8] = day(r["datesigned"]), r["docusignid"], o[8] + 1
        table("sf_approval_people", "firm VARCHAR, role VARCHAR, first VARCHAR, last VARCHAR, entity VARCHAR, d1 DATE, d2 DATE, "
              "filing VARCHAR, n INTEGER", who.values())

    # ---- San Francisco Form 700
    if has("sf_700_a1", "sf_700_a2", "sf_700_c", "sf_700_d", "sf_700_e"):
        got, left_out = {}, defaultdict(int)

        def put(kind, r, source, city, st, activity, amount, rng, when, what, one_time, order):
            source = source.strip(" .,")
            if BLANK.match(source) or "REDACTED" in source:
                left_out["no source"] += 1
                return
            if one_time:
                k = (kind, r["filerid"], key(source), amount, when or r["periodstart"][:4], key(what)[:40])
            else:
                k = (kind, r["filerid"], key(source))
            last, _, first = r["filername"].partition(",")
            v = [kind, r["filingid"], r["filerid"], last.strip(), first.strip(), r["departmentname"][:120].replace("EOBCDH_", ""),
                 r["positionname"][:100], day(r["filingdate"]), source[:120], city, st, activity[:80], amount, rng or None, when, what[:200], None]
            old = got.get(k)
            if old is None or (r["filingdate"], order) > old[0]:
                got[k] = ((r["filingdate"], order), v, min(x for x in (day(r["filingdate"]), old and old[2]) if x))
            else:
                got[k] = (old[0], old[1], min(old[2], day(r["filingdate"])))
        for r in rows(p("sf_700_d")):
            surname = key(r["filername"].partition(",")[0]).split()
            text = " ".join((r["nameofsource"], r["businessactivity"], r["description"]))
            if FAMILY.search(text) or (surname and surname[-1] in key(r["nameofsource"]).split() and "FOUNDATION" not in key(r["nameofsource"])):
                left_out["gift from family"] += 1
                continue
            if not ORG.search(key(r["nameofsource"])) and not decides(r["positionname"], r["departmentname"]):
                left_out["gift from a person to staff"] += 1
                continue
            put("gift", r, r["nameofsource"], r["city"], r["state"], r["businessactivity"], num(r["amount"]), None, day(r["giftdate"]),
                r["description"], True, 0)
        for r in rows(p("sf_700_e")):
            # "Income" lines are an employer or a side job paying its own traveler back
            put("travel" if r["typeofpayment"].startswith("Gift") else "travel_income", r, r["nameofsource"], r["city"], r["state"], r["businessactivity"], num(r["amount"]), None, day(r["startdate"]),
                "; ".join(x for x in (r["typeofpayment"], r["traveldescription"]) if x), True, 0)
        for r in rows(p("sf_700_c")):
            if not decides(r["positionname"], r["departmentname"]):
                left_out["income, not a decision maker"] += 1
                continue
            if r["nameofincomesource"] and not NO_SOURCE.match(r["nameofincomesource"]) and not CITY_JOB.search(key(r["nameofincomesource"])):
                put("income", r, r["nameofincomesource"], r["incomecity"], r["incomestate"], r["incomebusinessactivity"], num(r["incomegrossincome"]),
                    r["incomegrossincomeasrange"], None, "; ".join(x for x in (r["reasonforincome"].replace("Unset", ""), r["incomebusinessposition"]) if x),
                    False, num(r["incomegrossincome"]) or 0)
        for r in rows(p("sf_700_a1")):
            if not decides(r["positionname"], r["departmentname"]):
                left_out["stock, not a decision maker"] += 1
                continue
            put("stock", r, r["nameofbusinessentity"], "", "", r["businessdescription"], num(r["fairmarketvalue"]), r["fairmarketvalueasrange"], None,
                r["natureofinvestment"] + ("; sold " + day(r["datedisposed"]) if day(r["datedisposed"]) else ""), False, num(r["fairmarketvalue"]) or 0)
        for r in rows(p("sf_700_a2")):
            if not decides(r["positionname"], r["departmentname"]) or r["businesstype"] != "Business Entity":
                left_out["business, not a decision maker or a trust"] += 1
                continue
            put("business", r, r["entityname"], r["city"], r["state"], r["description"], num(r["fairmarketvalueschedulea2"]), r["fairmarketvalueschedulea"],
                None, r["businessposition"], False, num(r["fairmarketvalueschedulea2"]) or 0)
            for c in dict.fromkeys(x.strip() for x in r["incomesources"].split("|")):    # clients that paid $10,000 or more
                if len(c) > 3:
                    put("client", r, c, "", "", "", None, "$10,000 or more to the business", None, "client of " + r["entityname"], False, 0)
        log("Form 700 lines left out:", dict(left_out))
        table("sf_interests", "kind VARCHAR, filing VARCHAR, filer VARCHAR, last VARCHAR, first VARCHAR, dept VARCHAR, position VARCHAR, "
              "filed DATE, source VARCHAR, city VARCHAR, st VARCHAR, activity VARCHAR, amount DOUBLE, amount_range VARCHAR, date DATE, "
              "what VARCHAR, first_filed DATE", (v[:-1] + [d1] for _, v, d1 in got.values()))

    # ---- San Francisco Ethics Commission reports
    if has("sf_803", "sf_3600", "sf_3600_pay", "sf_3610", "sf_3610_pay"):
        beh = []
        old = list(rows(p("sf_803")))
        amended = {(r["elected_officer_last_name"], key(r["payor_name"]), day(r["date_of_original_filing"])) for r in old if r["amendment"] == "TRUE"}
        for r in old:
            if (r["elected_officer_last_name"], key(r["payor_name"]), day(r["date_filed"])) in amended and r["amendment"] != "TRUE":
                continue
            beh.append((None, link(r["filing"]), f"{r['elected_officer_first_name']} {r['elected_officer_last_name']}", r["agency_name"], r["payor_name"],
                        r["payee_name"], None, num(r["amount"]), day(r["period_end_date"]) or day(r["date_filed"]), None, r["purpose"][:200]))
        new, gone = current(list(rows(p("sf_3610"))), lambda r: (key(r["officername"]), key(r["payeename"])))
        new += [{**r, "officername": r["commissionername"]} for r in rows(p("sf_3600"))]
        cover = {r["docusignid"]: r for r in new}
        for r in [*rows(p("sf_3610_pay")), *rows(p("sf_3600_pay"))]:
            c = cover.get(r["docusignid"])
            if c:
                beh.append((r["docusignid"], link(c["filing"]), c["officername"], c["agencyname"], r["payorname"], c["payeename"], c["payeecity"],
                            num(r["pmtamt"]), day(r["pmtdate"]), r.get("paymenttype") or r.get("pmttype"),
                            "; ".join(x for x in (c["purposetype"], c["paymentdescription"], r["inkinddesc"]) if x)[:200]))
        full = [b for b in beh if not BLANK.match(b[4]) and not BLANK.match(b[5])]
        log(f"behests: {gone} filings replaced by an amendment, {len(beh) - len(full)} lines left out that only say 'see attached'")
        table("sf_behests", "filing VARCHAR, url VARCHAR, official VARCHAR, agency VARCHAR, payor VARCHAR, payee VARCHAR, payee_city VARCHAR, "
              "amount DOUBLE, date DATE, kind VARCHAR, purpose VARCHAR", full)
    if has("sf_1145", "sf_1145_pay"):
        cover = {r["docusignid"]: r for r in current(list(rows(p("sf_1145"))), lambda r: (key(r["committeename"]), key(r["cityelectiveofficername"])))[0]}
        table("sf_behested_gifts", "filing VARCHAR, url VARCHAR, official VARCHAR, title VARCHAR, committee VARCHAR, fppc VARCHAR, contributor VARCHAR, "
              "amount DOUBLE, date DATE",
              ((c["docusignid"], link(c["filing"]), c["cityelectiveofficername"], c["cityelectiveofficertitle"], c["committeename"], c["fppcid"],
                r["contributorname"], num(r["contributionamount"]), day(r["contributiondate"]))
               for r in rows(p("sf_1145_pay")) for c in [cover.get(r["docusignid"])] if c))
    if has("sf_consult_old", "sf_consult"):
        pay = {}
        for r in rows(p("sf_consult")):         # a report replaces an earlier one of the same consultant and quarter
            if r["client"]:
                q = pay.setdefault((key(r["campaignconsultantname"]), day(r["d1"])), {}).setdefault((r["datesigned"], r["envelope_id"]), [])
                q.append((r["campaignconsultantname"], r["client"], num(r["amount"]), day(r["d1"]), day(r["d2"]), "Campaign consulting",
                          link(r["docusign_filing"])))
        lines = [x for q in pay.values() for x in q[max(q)]]
        lines += dict.fromkeys((r["campaign_consultant"], r["client"], num(r["total_payments_received"]), day(r["quarter_start_date"]),
                                day(r["quarter_end_date"]), r["services_performed"][:120], None) for r in rows(p("sf_consult_old")) if r["client"])
        table("sf_consultants", "consultant VARCHAR, client VARCHAR, amount DOUBLE, d1 DATE, d2 DATE, what VARCHAR, url VARCHAR",
              (x for x in lines if x[2]))
    if has("sf_exp_lobby"):
        table("sf_lobby_spend", "id VARCHAR, filing VARCHAR, date DATE, spender VARCHAR, payee VARCHAR, city VARCHAR, st VARCHAR, what VARCHAR, "
              "matter VARCHAR, amount DOUBLE",
              ((r["id"], r["fromfiling"], day(r["date"]), r["lobbyistname"], r["payeename"], r["payeecity"], r["payeestate"], r["description"][:160],
                re.sub(r"^Payment To Influence Municipal Decision ", "", r["experts"])[:200], num(r["amount"]))
               for r in rows(p("sf_exp_lobby")) if num(r["amount"])))
    if has("sf_124", "sf_124_contracts"):
        deals = defaultdict(list)
        for r in rows(p("sf_124_contracts")):
            deals[r["docusignid"]].append(r)
        ent = current(list(rows(p("sf_124"))), lambda r: (key(r["businessentityname"]), key(r["committeename"])))[0]
        table("sf_entities", "filing VARCHAR, url VARCHAR, entity VARCHAR, city VARCHAR, st VARCHAR, officer VARCHAR, title VARCHAR, committee VARCHAR, "
              "fppc VARCHAR, gave DOUBLE, reached DATE, contracts INTEGER, contract_value DOUBLE, agencies VARCHAR, what VARCHAR",
              ((r["docusignid"], link(r["filing"]), r["businessentityname"], r["businessentitycity"], r["businessentitystate"], r["principalofficername"],
                r["principalofficertitle"], r["committeename"], r["fppcid"], num(r["contributiontotal"]), day(r["datethresholdreached"]),
                len(d), sum(num(x["contractvalue"]) or 0 for x in d) or None,
                "; ".join(dict.fromkeys(x["fundingagency"] for x in d if x["fundingagency"]))[:200] or None,
                "; ".join(dict.fromkeys(x["contractdescription"] for x in d if x["contractdescription"]))[:200] or None)
               for r in ent for d in [deals[r["docusignid"]]]))

    # ---- fines and public funds, San Francisco and Oakland
    def fines():
        for r in rows(p("sf_fines")) if has("sf_fines") else ():
            for i, who in enumerate(respondents(r["respondents"])):
                yield ("sf", r["case_number"], day(r["date"]), who, i + 1, num(r["penalty_amount"]) if i == 0 else None, r["case_category"],
                       r["violation_s"][:200], link(r["supporting_documents_url"]))
        for r in rows(p("oak_fines")) if has("oak_fines") else ():
            amt = (num(r["fine"]) or 0) + (num(r["forfeiture"]) or 0)
            if amt:
                for i, who in enumerate(respondents(r["respondent_s"])):
                    yield ("oak", r["complaint"], day(r["closure_date"]), who, i + 1, amt if i == 0 else None, r["issue_area"],
                           r["violation_s"][:200], link(r["url"]))

    def public():
        for r in dict.fromkeys(tuple(r.values()) for r in rows(p("sf_public"))) if has("sf_public") else ():
            elect, dist, cand, _, approved, _, amt = r
            if num(amt):
                yield "sf", cand, f"Supervisor, District {dist}" if dist.isdigit() else dist, day(elect), num(amt), day(approved)
        for r in rows(p("oak_public")) if has("oak_public") else ():
            if num(r["amount_received"]):
                yield "oak", r["candidate"], r["office_sought"], None, num(r["amount_received"]), f"{r['election_year']}-11-01"
    if has("sf_fines") or has("oak_fines"):
        table("city_fines", "src VARCHAR, case_no VARCHAR, date DATE, respondent VARCHAR, rank INTEGER, amount DOUBLE, area VARCHAR, violation VARCHAR, "
              "url VARCHAR", fines())
    if has("sf_public") or has("oak_public"):
        table("public_funds", "src VARCHAR, candidate VARCHAR, office VARCHAR, election DATE, amount DOUBLE, date DATE", public())

    # ---- Los Angeles
    if has("la_awards"):
        recs = [r for r in rows(p("la_awards")) if r["vendorname"]]
        together = defaultdict(set)
        for r in recs:
            together[(r["oppid"], r["awardamt"])].add(key(r["vendorname"]))

        def awards():
            for r in recs:
                amt, shared = num(r["awardamt"]), None
                digits = re.sub(r"\D", "", f"{amt:.0f}" if amt else "")
                if not amt or re.fullmatch(r"9{6,}", digits) or digits in (re.sub(r"\D", "", r["contractno"]), r["oppid"]) or amt > 1e10:
                    amt = None
                elif len(together[(r["oppid"], r["awardamt"])]) > 1:       # a bench, or a builder and its subcontractors
                    amt, shared = None, amt
                yield (r["name"], r["oppid"], r["vendorname"], r["awarddept"], r["opptitle"][:160], r["opptype"], r["opptype"].startswith("SS"),
                       amt, shared, day(r["awarddate"]), r["contractno"][:40], link(r["documenturl"]), day(r["lastmodifieddate"]))
        table("la_awards", "id VARCHAR, opp VARCHAR, vendor VARCHAR, dept VARCHAR, title VARCHAR, how VARCHAR, sole BOOLEAN, amount DOUBLE, "
              "shared DOUBLE, awarded DATE, contract VARCHAR, url VARCHAR, modified DATE", awards())
    if has("la_housing"):
        proj = {}
        for r in rows(p("la_housing")):         # one row per site; the money columns repeat the project's total
            proj.setdefault(r["project_number"], r)
        table("la_housing", "project VARCHAR, name VARCHAR, developer VARCHAR, manager VARCHAR, city_loan DOUBLE, bonds DOUBLE, cost DOUBLE, "
              "funded DATE, stage VARCHAR, units INTEGER, council_district VARCHAR, url VARCHAR",
              ((r["project_number"], r["name"], r["developer"].strip(" ,") if not BLANK.match(r["developer"].strip(" ,")) else None, r["management_company"],
                num(r["hcidla_funded"]), num(r["tax_exempt_conduit_bond"]), num(r["tdc"]), day(r["date_funded"]), r["in_service_date"],
                int(num(r["project_total_units"]) or 0), r["council_district"], link(r["reporturl2"])) for r in proj.values()))
    con.execute("CREATE TABLE stage_meta AS SELECT current_date AS staged_at")
    con.close()


ALL = "sd,approvals,f700,ethics,la,oak"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("raw")
    f.add_argument("--only", default=ALL)
    s = sub.add_parser("stage")
    s.add_argument("raw")
    s.add_argument("out")
    a = ap.parse_args(argv)
    if a.cmd == "fetch":
        sys.exit(0 if fetch(a.raw, set(a.only.split(","))) else 1)
    stage(a.raw, a.out)


if __name__ == "__main__":
    main()
