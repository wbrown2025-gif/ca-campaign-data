"""Campaign money (and lobbying and behested payments, where published) from more California cities and
counties: San Diego, San Jose, Oakland, Sacramento (city and county), Long Beach, Fresno, and the counties of
Los Angeles, Orange, San Diego, Santa Clara and Alameda. San Francisco and Los Angeles city are in stage_local.

    python -m influence.stage_cities sources                                  # where each jurisdiction publishes
    python -m influence.stage_cities fetch RAW_DIR [--only oak,sd] [--years 2016-2026] [--netfile]
    python -m influence.stage_cities RAW_DIR cities.duckdb [--calaccess stage.duckdb] [--since 2010] [--only oak,sd]

Downloaded files are untrusted: run it isolated, e.g. python3 -I -c "import sys; sys.path.insert(0, REPO);
from influence.stage_cities import main; main(['RAW_DIR', 'cities.duckdb', '--calaccess', 'stage.duckdb'])".

RAW_DIR has one folder per jurisdiction (JURISDICTIONS below). A folder may hold any mix of:
  - NetFile public-portal Excel exports, efile_newest_<AID>_<year>.zip: one workbook per filing year, one sheet
    per schedule (A-Contributions, C-Contributions, D-Expenditure, E-Expenditure, G-Expenditure,
    F461P5-Expenditure, F465P3-Expenditure, F496P3-Contributions, 496, 497 ...). Columns are CAL 2.01 field
    names: Filer_ID, Filer_NamL, Report_Num, Committee_Type, Rpt_Date, Elect_Date, tblCover_Offic_Dscr,
    Rec_Type, Form_Type, Tran_ID, Entity_Cd, then Tran_NamL/Tran_NamF/Tran_City/Tran_Emp/Tran_Occ/Tran_Amt1/
    Tran_Date on receipts, Payee_NamL/Amount/Expn_Date/Expn_Code/Expn_Dscr on payments, Enty_NamL/Ctrib_Date/
    Amount on 497s, Exp_Date/Amount/Expn_Dscr on 496s, and Cmte_ID, Cand_NamL, Bal_Name, Bal_Num,
    Sup_Opp_Cd, Memo_Code on any line.
  - The same sheets as CSV, or open-data (Socrata) CSV/JSON copies of them: OakData publishes Oakland's
    NetFile data one dataset per schedule with these fields in lower case.
  - NetFile API transaction exports in the San Francisco open-data shape (filing_id_number, fppc_id,
    filer_nid, form_type, cal_transaction_type F460A/F460C/F460E/S496 ..., transaction_last_name,
    calculated_amount, calculated_date, committee_id, support_oppose_code, ballot_name ...).
  - CAL-ACCESS style record tables (RCPT, EXPN, S497, S496 with Ctrib_/Payee_/Enty_ names) when each line
    carries the filer id. Raw CAL 2.01 .cal e-files (one per filing, cover page separate) are not read.
  - A filer list (filer id + candidate name), lobbying tables (firm/client fees, lobbyists, contacts with
    officials, agencies lobbied) and behested-payment reports (Form 803): recognized by their column names.
Columns are matched by name with case and punctuation ignored, so one mapping reads all of these. Any table
that matches no known layout is listed in the log and skipped.

The output has the tables of local.duckdb (committees, money, lobby_pay, lobby_contact, lobby_proj, lobbyists,
behests) with a jurisdiction code in src, plus money.filing_ref (the filing a line came from, for receipts)
and committees.cand_from. The counting rules are stage_local's: memo lines and unitemized totals left out,
loans and Form 497 part 2 (the giver's copy) left out, stage_local.drop_repeats keeps one copy of a gift that
several reports list. Exports without a filing id get a sortable stand-in (report date, then amendment number),
so a line repeated on a later report is still kept once. On top of those (finish()):
  - Amended reports: when one committee has several filings for the same period (460 schedules, or 461 part 5),
    only the lines of the highest filing number are kept. San Diego's open data keeps every amendment.
  - Exact copies: lines with the same transaction id in one filing are kept once (OakData repeats rows). Lines
    without one (San Diego) that repeat within a filing are dropped only as far as the giver's total for the
    report exceeds the largest year-to-date figure the report gives.
  - 497s and 496 part 3s are dropped when a 460 of the same committee covers their date (the 460 lists them,
    in kind gifts included, which drop_repeats does not compare).
  - Committees that also file with the Secretary of State: a line is dropped only when the CAL-ACCESS stage
    (--calaccess) has that committee's 460 for its date (461 for 461 part 5 lines), or its 497/496 filed within
    10/30 days of it. Without --calaccess no committee is marked a state filer and nothing is dropped for it.
  - Behests: an amended Form 803 replaces the original with the same official, payor, amount and filing date.
Layouts with their own quirks: San Diego's financial_support files put the spender in the contributor columns
and the candidate or measure in the recipient column on schedule D and 496 lines (support_layout swaps them);
Oakland's lobbying data names the lobbyist and the client but no firm.
"""
import csv
import datetime
import json
import math
import os
import re
import shutil
import sys
import tempfile
import zipfile

import duckdb

# code: (folder under RAW_DIR, display name, level, edge source tag)
JURISDICTIONS = {
    "sd": ("san_diego", "San Diego", "city", "sd:clerk"),
    "sj": ("san_jose", "San Jose", "city", "sj:clerk"),
    "oak": ("oakland", "Oakland", "city", "oak:pec"),
    "sac": ("sacramento", "Sacramento", "city", "sac:clerk"),
    "saccounty": ("sacramento_county", "Sacramento County", "county", "saccounty:vre"),
    "lb": ("long_beach", "Long Beach", "city", "lb:clerk"),
    "fresno": ("fresno", "Fresno", "city", "fresno:clerk"),
    "lacounty": ("la_county", "Los Angeles County", "county", "lacounty:rrcc"),
    "oc": ("orange_county", "Orange County", "county", "oc:rov"),
    "sdcounty": ("san_diego_county", "San Diego County", "county", "sdcounty:rov"),
    "sccounty": ("santa_clara_county", "Santa Clara County", "county", "sccounty:rov"),
    "alcounty": ("alameda_county", "Alameda County", "county", "alcounty:rov"),
}

# Where each one publishes (checked December 2026). NetFile agencies share one export layout. An AID of None
# was not confirmed: read it off the agency's NetFile "Public Portal" link (...pub2/?AID=XXX) and add it here.
NETFILE_PORTAL = "https://public.netfile.com/pub2/?AID={aid}"
NETFILE_EXPORT = "https://public.netfile.com/pub2/excel/{aid}Browsable/efile_newest_{aid}_{year}.zip"
# On Dec 10 2026 public.netfile.com answered scripts with a Cloudflare browser check (HTTP 403 "Just a moment...")
# on the portal page and on the export path alike, so no code could be read off a portal page and nothing was
# fetched from it. These are leads, unconfirmed; fetch tries them only when asked (--netfile).
NETFILE_AID = {"saccounty": "SCO", "sccounty": "SCC",
               "sac": None, "fresno": None, "lacounty": None, "oc": None, "sdcounty": None}
# Oakland (NetFile COAK, per the Ethics Commission) and San Diego (CSD until 2021) come from their open data
# portals, which republish that NetFile data: taking the NetFile export as well would count every line twice.
# OakData datasets checked Dec 10 2026 (domain-filtered catalog search); the campaign ones carry CAL 2.01 columns.
SOCRATA = {"oak": ("data.oaklandca.gov", {
    "3xq4-ermg": "F460 A monetary contributions", "ba44-jqtm": "F460 C nonmonetary contributions",
    "x5eg-xkea": "F460 D expenditures for candidates measures committees", "bvfu-nq99": "F460 E payments made",
    "xuui-k2nt": "F460 G payments by agents", "6ejr-39gh": "F465 P3 independent expenditures",
    "ub5g-m92u": "F461 P5 contributions and expenditures made", "jkj3-8yq3": "F496 independent expenditures",
    "eted-3m9d": "F496 P3 contributions received", "qact-u8hq": "F497 late contributions",
    "ss9a-d595": "lobbyist clients and payments", "ucs9-a92d": "lobbyist contacts with officials",
    "f4dq-mk8d": "behested payments Form 803"})}
# Not jurisdiction tables, kept beside the raw folders to check totals: Oakland's Form 460 summary pages.
CHECK_DATASETS = {"oak": ("data.oaklandca.gov", {"rsxe-vvuw": "F460 summary totals"})}
OPEN_DATA_PAGES = {   # dataset pages whose .csv links are the yearly files (financial_support_<year>_datasd.csv)
    "sd": "https://data.sandiego.gov/datasets/election-committees-transactions/"}
SOURCES = {
    "sd": "City Clerk. 2007 to January 2021 on the city open data portal (data.sandiego.gov dataset "
          "election-committees-transactions, files on seshat.datasd.org: Form 460 A, B1, C, D, 496, 497; no "
          "Schedule E), pulled from NetFile; since 2021 eFile-SD (efile.sandiego.gov), no bulk export found",
    "sj": "City Clerk public access portal (SouthTech CampaignDocs, www.southtechhosting.com/SanJoseCity/"
          "CampaignDocsWebRetrieval); NetFile until 2025; documents only, no bulk export found",
    "oak": "Public Ethics Commission: NetFile (COAK), synced daily to OakData (data.oaklandca.gov): Form 460/461/"
           "465/496/497 schedules from 2011, lobbyist clients and contacts, behested payments (Form 803)",
    "sac": "City Clerk; NetFile per press reports, AID not confirmed",
    "saccounty": "Voter Registration and Elections: NetFile, AID SCO not confirmed (portal behind a browser check)",
    "lb": "City Clerk CampaignDocs search portal (SouthTech); PDFs, no bulk export found",
    "fresno": "City Clerk: NetFile since 2013, AID not confirmed",
    "lacounty": "Registrar-Recorder: moving from TRACCER (efs.lacounty.gov) to NetFile, AID not confirmed",
    "oc": "Registrar of Voters: NetFile contract 2024-2029, AID not confirmed",
    "sdcounty": "Registrar of Voters: NetFile e-filing since 2014, AID not confirmed",
    "sccounty": "Registrar of Voters: NetFile, AID SCC not confirmed (portal behind a browser check)",
    "alcounty": "Registrar of Voters campaign finance search (www.alamedacountyca.gov/alcoecommrov_app); "
                "no bulk export found",
}

# Elections, for the year of a local measure when a filing does not give one: statewide primaries and
# generals (most of these cities and counties consolidate with them), odd-year November elections for the
# counties, and special or off-cycle elections known to have carried local contests.
STATEWIDE = ("2010-06-08", "2010-11-02", "2012-06-05", "2012-11-06", "2014-06-03", "2014-11-04", "2016-06-07",
             "2016-11-08", "2018-06-05", "2018-11-06", "2020-03-03", "2020-11-03", "2022-06-07", "2022-11-08",
             "2024-03-05", "2024-11-05", "2025-11-04", "2026-06-02", "2026-11-03", "2028-03-07", "2028-11-07")
ODD_NOVEMBER = ("2011-11-08", "2013-11-05", "2015-11-03", "2017-11-07", "2019-11-05", "2021-11-02", "2023-11-07",
                "2027-11-02")
EXTRA_ELECTIONS = {"oak": ("2025-04-15",),
                   "lb": ("2010-04-13", "2012-04-10", "2014-04-08", "2016-04-12", "2018-04-10")}


def elections_for(src):
    level = JURISDICTIONS.get(src, (None, None, "city"))[2]
    return tuple(sorted(set(STATEWIDE + EXTRA_ELECTIONS.get(src, ()) + (ODD_NOVEMBER if level == "county" else ()))))


# ---------------------------------------------------------------- column names
def norm_col(c):
    return re.sub(r"[^a-z0-9]", "", (c or "").lower())


# Logical field -> column names that carry it, best first (normalized: lower case, letters and digits only).
MONEY_COLS = {
    "fppc": ["fppcid", "filerstateid", "filerfppcid", "sosid", "stateid"],
    "filer": ["filerid", "filerlocalid", "localfilerid", "recipientid"],
    "nid": ["filernid", "filernetfileid"],
    "cmte_name": ["filernaml", "filername", "committeename", "filerfullname", "recipientcommittee", "recipientname"],
    "cmte_namf": ["filernamf"],
    "cmte_type": ["committeetype", "filertype", "cmtetype", "cmttetype", "committeetypecode"],
    "filing_raw": ["filingidnumber", "filingid", "netfilefilingid", "efileid", "efilingid"],
    "report_num": ["reportnum", "amendmentnumber", "amendmentsequencenumber", "amendid", "amendmentseq"],
    "rpt_date": ["rptdate", "filingdate", "reportdate", "datefiled", "filedate"],
    "from_date": ["fromdate", "filingstartdate", "periodstart", "startdate", "datereportperiodfrom"],
    "thru_date": ["thrudate", "filingenddate", "periodend", "enddate", "datereportperiodto"],
    "cover_elect": ["electdate", "electiondate"],
    "detail_elect": ["elecdate"],
    "cover_office": ["tblcoverofficdscr", "coverofficdscr", "filerofficedescription"],
    "rec_type": ["rectype", "recordtype"],
    "form_type": ["formtype", "schedule", "scheduletype", "schedulecode"],
    "cal_type": ["caltransactiontype"],
    "tran_id": ["tranid", "transactionid"],
    "ecd": ["entitycd", "entitycode", "entitytype", "contributorcode"],
    "last": ["trannaml", "ctribnaml", "entynaml", "payeenaml", "lndrnaml", "transactionlastname", "contributorlast",
             "contributorlastname", "payeelastname", "lastname"],
    "first": ["trannamf", "ctribnamf", "entynamf", "payeenamf", "lndrnamf", "transactionfirstname", "contributorfirst",
              "contributorfirstname", "payeefirstname", "firstname"],
    "fullname": ["transactionname", "contributorname", "payeename", "tranname", "name"],
    "city": ["trancity", "ctribcity", "entycity", "payeecity", "lndrcity", "transactioncity", "contributorcity",
             "addresscitycontributor", "city"],
    "st": ["transtate", "transt", "ctribst", "ctribstate", "entyst", "entystate", "payeestate", "payeest", "lndrst",
           "addressstatecontributor", "transactionstate", "contributorstate", "state"],
    "employer": ["tranemp", "ctribemp", "transactionemployer", "contributoremployer", "employer", "contributoremp"],
    "occupation": ["tranocc", "ctribocc", "transactionoccupation", "contributoroccupation", "occupation",
                   "contributorocc"],
    "amount": ["calculatedamount", "tranamt1", "amount", "transactionamount", "transactionamount1", "tranamt",
               "contributionamount"],
    "date": ["calculateddate", "trandate", "ctribdate", "rcptdate", "expndate", "expdate", "transactiondate", "date",
             "datecontribution"],
    "descr": ["trandscr", "expndscr", "ctribdscr", "transactiondescription", "description", "contributiondesc"],
    "code": ["expncode", "transactioncode", "expensecode"],
    "other_cmte": ["cmteid", "committeeid", "payeecmteid", "contributorcommitteeid", "contributorid"],
    "so": ["supoppcd", "supportopposecode", "supportoppose", "supportoropposecode"],
    "cand_last": ["candnaml", "candidatelastname"],
    "cand_first": ["candnamf", "candidatefirstname"],
    "office": ["tbldetltranofficdscr", "officdscr", "officedescription", "offdscr"],
    "dist": ["distno", "districtnumber", "district"],
    "measure": ["balname", "ballotname", "measurename"],
    "measure_no": ["balnum", "ballotnumber", "measurenumber"],
    "memo": ["memocode", "memo"],
    "ytd": ["contributionannual", "tranamt2", "cumytd", "cumulativeytd"],     # giver's year-to-date total
}
FILER_COLS = {"fppc": MONEY_COLS["fppc"], "filer": MONEY_COLS["filer"], "nid": MONEY_COLS["nid"],
              "name": ["filername", "filernaml", "committeename", "name"],
              "cand": ["candidatename", "candname", "candidate"],
              "cand_last": ["candnaml", "candidatelastname"], "cand_first": ["candnamf", "candidatefirstname"]}
LOBBY_COLS = {
    "firm": ["firmname", "lobbyingfirm", "lobbyingfirmname", "lobbyistfirm", "lobbyistemployer", "firm"],
    "client": ["clientname", "lobbyingclient", "clientfullname", "client"],
    "client_city": ["clientcity"],
    "lobbyist": ["lobbyistname", "lobbyistfullname", "lobbyist"],
    "lob_first": ["lobbyistfirstname", "lobbyistfirst"],
    "lob_last": ["lobbyistlastname", "lobbyistlast"],
    "lob_city": ["lobbyistcity"],
    "amount": ["amountpaid", "paymentamount", "compensation", "feesamount", "fees", "totalpayments", "clientpayments",
               "amount"],
    "date": ["paymentdate", "contactdate", "reportdate", "periodend", "quarterend", "datefiled", "date"],
    "year": ["reportyear", "registrationyear", "year"],
    "quarter": ["reportquarter", "quarter"],
    "official": ["officialname", "officialcontacted", "publicofficial", "publicofficialname", "cityofficial",
                 "personcontacted", "official"],
    "department": ["departmentname", "officialdepartment", "publicofficialdepartment", "department", "agencyname",
                   "agency"],
    "subject": ["subjectarea", "lobbyingsubject", "lobbyingsubjectarea", "subject"],
    "issue": ["issue", "matter", "itemdescription", "municipaldecision"],
    "narrative": ["narrative", "activitydescription"],
    "outcome": ["outcomesought", "desiredoutcome", "positionadvocated", "outcome", "position"],
    "project": ["projectname", "project", "municipaldecision"],
    "agencies": ["cityagencieslobbied", "agencieslobbied", "departmentslobbied", "agencies"],
    "link": ["reporturl", "documenturl", "rowlink", "link", "url"],
}
BEHEST_COLS = {
    "payor": ["payorname", "payername", "payor", "payer", "paymentmadeby"],
    "payee": ["payeename", "payee", "recipientname", "paymentmadeto"],
    "official": ["officialname", "electedofficial", "behestedby", "requestedby", "official", "filername"],
    "position": ["officialposition", "position", "title", "office"],
    "amount": ["paymentamount", "payamount", "amountofpayment", "amount"],
    "date": ["paymentdate", "paydate", "dateofpayment", "date"],
    "purpose": ["paymentpurpose", "purpose"],
    "descr": ["purposedescription", "description", "goodsorservices"],
    "link": ["rowlink", "documenturl", "link", "url"],
    "amended": ["amendment", "amended", "isamendment"],
    "filed": ["filingdate", "datefiled", "datereceived"],
}

IN_CATS = {"A": "monetary", "C": "in-kind", "F496P3": "to IE committee", "F497P1": "late contribution"}
OUT_CATS = {"E": "F460E", "G": "F460G", "D": "F460D", "S496": "S496", "F465P3": "F465P3", "F461P5": "F461P5"}
SHEET_SCHED = [(re.compile(r"^(?:F460)?(B1|B2|A|C|D|E|F|G|H|I)\b[-_ ]", re.I), None),
               (re.compile(r"F?496P3", re.I), "F496P3"), (re.compile(r"F?465P3", re.I), "F465P3"),
               (re.compile(r"F?461P5", re.I), "F461P5"), (re.compile(r"^S?496$", re.I), "S496"),
               (re.compile(r"^S?497$", re.I), "F497P1")]
JUNK_IDS = ("", "PENDING", "N/A", "NA", "NONE", "APPLIED FOR", "APPLIED", "TBD", "0", "UNKNOWN", "NULL")
TABLE_EXT = {".csv", ".tsv", ".txt", ".xlsx", ".xlsm", ".xls", ".json", ".zip"}
MAX_MEMBER = 3 << 30


def sheet_sched(name):
    for rx, val in SHEET_SCHED:
        m = rx.search(name or "")
        if m:
            return val or m.group(1).upper()
    return None


# ---------------------------------------------------------------- reading files
def _safe(s):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", s)[:120]


def _bulk_value(v, kind):
    """A value from Socrata's row API as the bulk export writes it: dates and times as m/d/Y (with a 12-hour time
    when there is one); everything else as given."""
    m = re.fullmatch(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.\d+)?", v) \
        if kind in ("calendar_date", "date", "floating_timestamp") else None
    if not m:
        return v
    y, mo, d, hh, mi, ss = m.groups()
    if (hh, mi, ss) == ("00", "00", "00"):
        return f"{mo}/{d}/{y}"
    h = int(hh)
    return f"{mo}/{d}/{y} {(h - 1) % 12 + 1:02d}:{mi}:{ss} {'AM' if h < 12 else 'PM'}"


def _cell(v):
    if v is None:
        return ""
    if isinstance(v, datetime.datetime):
        return v.strftime("%Y-%m-%d") if v.time() == datetime.time(0) else v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, datetime.date):
        return v.isoformat()
    if isinstance(v, float) and v.is_integer() and abs(v) < 1e15:
        return str(int(v))
    return str(v)


def _write_rows(rows, dest):
    """rows: iterator of tuples, header first (the first row with three or more text cells, within ten)."""
    head, skipped = None, 0
    with open(dest, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        n = 0
        for r in rows:
            if head is None:
                if sum(1 for v in r if isinstance(v, str) and v.strip()) >= 3:
                    head = [str(v or f"col{i}").strip() for i, v in enumerate(r)]
                    w.writerow(head)
                elif skipped < 10:
                    skipped += 1
                    continue
                else:
                    return 0
                continue
            if any(v not in (None, "") for v in r):
                w.writerow([_cell(v) for v in r[:len(head)]])
                n += 1
    return n


def _excel_tables(path, stem, scratch, log):
    out = []
    if path.lower().endswith(".xls"):
        import xlrd
        book = xlrd.open_workbook(path, on_demand=True)
        for sh in book.sheets():
            def rows(sh=sh):
                for i in range(sh.nrows):
                    vals = []
                    for c in sh.row(i):
                        if c.ctype == xlrd.XL_CELL_DATE:
                            vals.append(xlrd.xldate.xldate_as_datetime(c.value, book.datemode))
                        else:
                            vals.append(c.value)
                    yield tuple(vals)
            dest = os.path.join(scratch, f"{stem}__{_safe(sh.name)}.csv")
            if _write_rows(rows(), dest):
                out.append((sh.name, dest))
        return out
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        for ws in wb.worksheets:
            dest = os.path.join(scratch, f"{stem}__{_safe(ws.title)}.csv")
            if _write_rows(ws.iter_rows(values_only=True), dest):
                out.append((ws.title, dest))
    finally:
        wb.close()
    return out


def _json_table(path, dest):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict):     # {"results": [...]}, {"items": [...]}, {"data": [...]}
        data = next((v for k, v in data.items() if isinstance(v, list) and v and isinstance(v[0], dict)), [])
    if not isinstance(data, list):
        return 0
    flat, keys = [], {}
    for r in data:
        if not isinstance(r, dict):
            continue
        row = {}
        for k, v in r.items():
            if isinstance(v, dict):
                for k2, v2 in v.items():
                    if not isinstance(v2, (dict, list)):
                        row[f"{k}_{k2}"] = v2
            elif not isinstance(v, list):
                row[k] = v
        for k in row:
            keys.setdefault(k, None)
        flat.append(row)
    if not flat:
        return 0
    cols = list(keys)
    with open(dest, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for r in flat:
            w.writerow([_cell(r.get(k)) for k in cols])
    return len(flat)


def tables_in(folder, scratch, log=print):
    """(table name, csv path, file it came from) for every table in one jurisdiction's folder."""
    found = []

    def visit(path, name, origin, depth):
        ext = os.path.splitext(name)[1].lower()
        stem = _safe(os.path.splitext(name)[0])
        if ext == ".zip" and depth == 0:
            if not zipfile.is_zipfile(path):       # an error page saved under the export's name
                log(f"  not a zip file: {origin}")
                return
            with zipfile.ZipFile(path) as z:
                for i, info in enumerate(z.infolist()):
                    inner = os.path.basename(info.filename)
                    if info.is_dir() or os.path.splitext(inner)[1].lower() not in TABLE_EXT - {".zip"}:
                        continue
                    if info.file_size > MAX_MEMBER or (info.compress_size and info.file_size / info.compress_size > 500):
                        log(f"  skipped {name}/{inner}: too large to unpack")
                        continue
                    dest = os.path.join(scratch, f"{stem}__{i}__{_safe(inner)}")
                    with z.open(info) as src, open(dest, "wb") as out:
                        shutil.copyfileobj(src, out)
                    visit(dest, inner, f"{origin}/{inner}", depth + 1)
        elif ext in (".xlsx", ".xlsm", ".xls"):
            try:
                for sheet, dest in _excel_tables(path, f"{stem}_{len(found)}", scratch, log):
                    found.append((sheet, dest, origin))
            except Exception as e:   # a damaged workbook should not stop the other files
                log(f"  could not read {origin}: {e}")
        elif ext == ".json":
            dest = os.path.join(scratch, f"{stem}_{len(found)}.csv")
            try:
                if _json_table(path, dest):
                    found.append((stem, dest, origin))
            except (ValueError, UnicodeDecodeError) as e:
                log(f"  could not read {origin}: {e}")
        elif ext in (".csv", ".tsv", ".txt"):
            found.append((stem, path, origin))

    for root, dirs, files in os.walk(folder):
        dirs.sort()
        for fn in sorted(files):
            if fn.startswith(".") or fn.endswith((".part", ".html", ".htm")) or fn == "catalog.json":
                continue
            visit(os.path.join(root, fn), fn, os.path.relpath(os.path.join(root, fn), folder), 0)
    return found


def reader(path):
    p = path.replace("'", "''")
    return f"read_csv('{p}', header=true, all_varchar=true, ignore_errors=true, null_padding=true, parallel=false)"


def q(c):
    return '"' + c.replace('"', '""') + '"'


def pick(cols, aliases):
    """{field: quoted column} for the first alias of each field present in cols."""
    by_norm = {}
    for c in cols:
        by_norm.setdefault(norm_col(c), c)
    out = {}
    for field, names in aliases.items():
        for a in names:
            if a in by_norm:
                out[field] = q(by_norm[a])
                break
    return out


def D(e):
    """A date from ISO text, US m/d/Y text, YYYYMMDD, "September 03 2026", or an Excel day number."""
    return (f"coalesce(try_cast(substr(trim({e}), 1, 10) AS DATE), "
            f"try_strptime(split_part(trim({e}), ' ', 1), '%m/%d/%Y')::DATE, "
            f"try_strptime(trim({e}), '%Y%m%d')::DATE, try_strptime(trim({e}), '%B %d %Y')::DATE, "
            f"CASE WHEN regexp_full_match(trim({e}), '[0-9]{{5}}([.]0+)?') "
            f"THEN DATE '1899-12-30' + CAST(floor(CAST(trim({e}) AS DOUBLE)) AS INTEGER) END)")


def A(e):
    v = f"try_cast(replace(replace(replace(replace(replace(trim({e}), ',', ''), '$', ''), ' ', ''), '(', ''), ')', '') AS DOUBLE)"
    return f"CASE WHEN trim({e}) LIKE '(%)' THEN -{v} ELSE {v} END"


RAW_TYPES = {"rpt_date": "DATE", "from_date": "DATE", "thru_date": "DATE", "cover_elect": "DATE",
             "detail_elect": "DATE", "date": "DATE", "amount": "DOUBLE", "ytd": "DOUBLE"}


# ---------------------------------------------------------------- candidate names from committee names
CAND_TYPE = re.compile(r"^(C|CTL|O|CAO|OFFICEHOLDER|CANDIDATE|CONTROLLED|CANDIDATE OR OFFICEHOLDER|"
                       r"CANDIDATE.?CONTROLLED.*|CONTROLLED COMMITTEE|470.*OFFICEHOLDER.*)$", re.I)
NOT_CAND_TYPE = re.compile(r"MEASURE|GENERAL|MAJOR|INDEPENDENT|BALLOT|SLATE|PRIMARILY|SPONSORED|^(B|G|P|BMC|GPC|MDO|SMO|IND|PFC)$",
                           re.I)
OFFICE_WORD = (r"(?:MAYOR|CITY COUNCIL|COUNCIL|COUNCILMEMBER|COUNCIL MEMBER|SUPERVISOR|BOARD OF SUPERVISORS|"
               r"DISTRICT ATTORNEY|SHERIFF|ASSESSOR|CITY ATTORNEY|CITY AUDITOR|AUDITOR|CONTROLLER|TREASURER|"
               r"SCHOOL BOARD|BOARD OF EDUCATION|COLLEGE BOARD|TRUSTEE|JUDGE|SUPERIOR COURT|CITY CLERK|COUNTY CLERK|"
               r"PUBLIC DEFENDER|CITY PROSECUTOR|CLERK.RECORDER|ASSESSOR.RECORDER|TAX COLLECTOR|DISTRICT \d+)")
NAME_FOR_OFFICE = re.compile(rf"^(?:(?:RE ?ELECT|ELECT|KEEP|COMMITTEE TO (?:RE ?)?ELECT|FRIENDS OF)\s+)?(?P<n>.+?)\s+"
                             rf"(?:FOR|4)\s+(?:[A-Z]+\s+){{0,3}}?{OFFICE_WORD}\b")
ELECT_NAME = re.compile(r"^(?:RE ?ELECT|ELECT|KEEP|COMMITTEE TO (?:RE ?)?ELECT|FRIENDS OF|PEOPLE FOR|SUPPORTERS OF)\s+"
                        r"(?P<n>.+?)(?:\s+(?:FOR|AS|TO|4)\s+.*)?$")
NAME_TITLES = re.compile(r"\b(COUNCILMEMBER|COUNCILMAN|COUNCILWOMAN|COUNCIL MEMBER|SUPERVISOR|MAYOR|JUDGE|DR|SHERIFF|"
                         r"ASSESSOR|TRUSTEE|DIRECTOR|COMMISSIONER|DISTRICT ATTORNEY|CITY ATTORNEY|HON|HONORABLE|"
                         r"OFFICEHOLDER|ACCOUNT|COMMITTEE|CAMPAIGN)\b")
NOT_NAME = {"YES", "NO", "MEASURE", "PROP", "PROPOSITION", "PAC", "CITY", "COUNTY", "PEOPLE", "CITIZENS", "FRIENDS",
            "VOTERS", "COALITION", "ALLIANCE", "ASSOCIATION", "UNION", "LOCAL", "DEMOCRATIC", "DEMOCRATS", "REPUBLICAN",
            "REPUBLICANS", "PARTY", "CLUB", "FUND", "PROGRESS", "FUTURE", "BETTER", "NEIGHBORHOODS", "NEIGHBORS",
            "FAMILIES", "TAXPAYERS", "BUSINESS", "LABOR", "WORKERS", "SAN", "LOS", "SANTA", "OAKLAND", "JOSE", "DIEGO",
            "SACRAMENTO", "FRESNO", "LONG", "BEACH", "ORANGE", "ALAMEDA", "CLARA", "ANGELES", "CALIFORNIA",
            "COMMUNITY", "COMMUNITIES", "SCHOOLS", "SAFE", "SAFETY", "HOUSING", "JOBS", "OUR", "THE", "AND", "OF",
            "FOR", "A", "AN", "NEW", "GOOD", "GOVERNMENT", "REFORM", "RECALL", "INDEPENDENT", "SLATE", "ISSUES",
            "ACTION", "POLITICAL", "EDUCATION", "BOARD", "DISTRICT", "SEAT", "OFFICE", "COUNCIL", "STATE", "TEAM",
            "POLICE", "OFFICERS", "FIREFIGHTERS", "DEPUTIES", "SHERIFFS", "NURSES", "TEACHERS", "EDUCATORS", "REALTORS",
            "WOMEN", "LATINOS", "LATINO", "ASIAN", "BLACK", "YOUTH", "STUDENTS", "RESIDENTS", "HOMEOWNERS", "RENTERS",
            "TENANTS", "LANDLORDS", "MERCHANTS", "CHAMBER", "COMMERCE", "WORKING", "PROGRESSIVE", "PROGRESSIVES",
            "CONSERVATIVE", "CONSERVATIVES", "AMERICANS", "VETERANS", "PARENTS", "SENIORS", "LEADERS", "LEADERSHIP",
            "EMPLOYEES", "MEMBERS", "VOTE", "UNITED", "NEIGHBORHOOD", "CHANGE", "JUSTICE", "EQUITY", "FAIR", "CLEAN",
            "ACCOUNTABILITY", "AFFORDABLE", "BAY", "AREA", "VALLEY", "COAST", "COUNTIES", "CITIES", "HOME", "HOMES",
            "TO", "MY", "TIME", "NOW", "GO", "IN", "ON", "WITH", "BY", "CENTRAL", "GENERAL", "PRIMARY", "RUNOFF"}


def candidate_from_name(name, ctype):
    """'Barbara Lee for Oakland Mayor 2024' -> 'Barbara Lee'; only for committees a candidate controls."""
    t = (ctype or "").strip()
    if t and NOT_CAND_TYPE.search(t) and not CAND_TYPE.match(t):
        return None
    s = re.sub(r"\(.*?\)|\b(19|20)\d\d\b|[,.;:#]", " ", (name or "").upper())
    s = re.sub(r"\bRE\s*-\s*ELECT", "RE ELECT", s)
    s = re.sub(r"(?<=[A-Z])-(?=[A-Z])", "~", s)          # keep hyphenated surnames whole
    s = re.sub(r"\s+", " ", s.replace("-", " ").replace("&", " AND ")).strip().replace("~", "-")
    m = NAME_FOR_OFFICE.match(s)
    if not m and t and CAND_TYPE.match(t):
        m = ELECT_NAME.match(s)
    if not m:
        return None
    toks = [x for x in NAME_TITLES.sub(" ", m.group("n")).split() if x not in ("RE", "ELECT", "KEEP")]
    while len(toks) > 2 and (len(toks[-1]) == 1 or toks[-1] in ("JR", "SR", "II", "III", "IV", "ED", "DA", "ESQ", "PHD", "MD", "DCCC")):
        toks = toks[:-1]                                    # trailing initial or suffix
    if not 2 <= len(toks) <= 4 or any(x in NOT_NAME or not re.fullmatch(r"[A-Z][A-Z']*(-[A-Z][A-Z']*)?", x) for x in toks):
        return None
    if len(toks[0]) == 1 or len(toks[-1]) < 2:
        return None
    return " ".join(x.title() for x in toks)


# ---------------------------------------------------------------- staging
# San Diego's open-data layout ("Financial Support for Candidates and Ballot Measures") names the committee that
# spent as the contributor, and the candidate, measure or committee it helped as the recipient, on Schedule D and
# Form 496 lines. Those lines are turned around: the spender is the filer, and the one helped is the candidate or
# measure supported (the dataset has no support/oppose code and calls every such line support) or, for another
# committee or party, the payee.
SUPPORT_LAYOUT = {"recipientname", "contributorlast", "schedule"}
_ORGISH = sorted((NOT_NAME - {"A", "AN", "LONG", "BLACK", "GOOD", "FAIR", "NEW", "BAY"}) | {"COMMITTEE", "COMMITTEES", "CMTE", "PAC", "CLUB", "ASSOCIATION", "ASSN", "FUND", "VOICES",
                             "LEAGUE", "FEDERATION", "CHAMBER", "INC", "LLC", "CORP", "CO", "SUPPORTING", "OPPOSING",
                             "SPONSORED", "MEASURES", "PROPOSITION", "CHARTER", "AMENDMENT", "AMENDMENTS",
                             "INITIATIVE", "ORDINANCE", "REFERENDUM", "STATUTE", "TAX", "BOND", "BONDS"})
PERSON_RX = r"[A-Z][A-Z'.-]*( [A-Z][A-Z'.-]*){1,3}"
ORGISH_RX = r"\b(" + "|".join(_ORGISH) + r")\b"
MEASURE_RX = r"\b(MEASURES?|PROPOSITIONS?|PROP|CHARTER|INITIATIVE|ORDINANCE|REFERENDUM|STATUTE)\b"
CMTE_RX = r"\b(COMMITTEE|PAC|YES ON|NO ON|SUPPORTING|OPPOSING|SPONSORED|PARTY|CLUB|ASSOCIATION)\b"


def support_layout(cols, m):
    """Column expressions for the San Diego layout (see SUPPORT_LAYOUT), or {} for any other table."""
    if not SUPPORT_LAYOUT <= {norm_col(c) for c in cols} or not {"form_type", "cmte_name", "last"} <= set(m):
        return {}
    sp = f"upper(trim({m['form_type']})) IN ('D', 'F496', '496')"
    tgt = f"nullif(trim({m['cmte_name']}), '')"
    sq = lambda rx: rx.replace("'", "''")
    person = f"(regexp_full_match(upper({tgt}), '{sq(PERSON_RX)}') AND NOT regexp_matches(upper({tgt}), '{sq(ORGISH_RX)}'))"
    meas = f"(regexp_matches(upper({tgt}), '{sq(MEASURE_RX)}') AND NOT regexp_matches(upper({tgt}), '{sq(CMTE_RX)}'))"

    def v(k):
        return f"nullif(trim({m[k]}), '')" if k in m else "NULL"

    out = {k: f"CASE WHEN {sp} THEN NULL ELSE {v(k)} END" for k in ("other_cmte", "city", "st", "employer", "occupation", "first")}
    out.update({
        "filer": f"CASE WHEN {sp} THEN {v('other_cmte')} ELSE {v('filer')} END",
        "cmte_name": f"CASE WHEN {sp} THEN {v('last')} ELSE {tgt} END",
        "last": f"CASE WHEN {sp} THEN CASE WHEN NOT coalesce({person} OR {meas}, false) THEN {tgt} END ELSE {v('last')} END",
        "ecd": f"CASE WHEN {sp} THEN 'COM' ELSE {v('ecd')} END",
        "cand_last": f"CASE WHEN {sp} AND {person} THEN {tgt} END",
        "measure": f"CASE WHEN {sp} AND NOT coalesce({person}, false) AND {meas} THEN {tgt} END",
        "so": f"CASE WHEN {sp} AND coalesce({person} OR {meas}, false) THEN 'S' END"})
    return out


def classify(cols, sheet):
    m = pick(cols, MONEY_COLS)
    have = set(m)
    b = pick(cols, BEHEST_COLS)
    if {"payor", "payee", "amount"} <= set(b) and ("official" in b):
        return "behests", b
    lb = pick(cols, LOBBY_COLS)
    if "client" in lb or (("lobbyist" in lb or "lob_last" in lb) and "firm" in lb and not ({"form_type", "cal_type"} & have)):
        if "official" in lb and "client" in lb:
            return "lobby_contact", lb
        if "agencies" in lb and "client" in lb:
            return "lobby_proj", lb
        if {"client", "amount"} <= set(lb) and ({"firm", "lobbyist", "lob_last"} & set(lb)):
            return "lobby_pay", lb          # a lobbyist's own clients when there is no firm (Oakland)
        if ("lobbyist" in lb or "lob_last" in lb) and "firm" in lb:
            return "lobbyists", lb
        return None, lb
    if "amount" in have and (({"form_type", "cal_type", "rec_type"} & have) or sheet_sched(sheet)) \
            and ({"fppc", "filer", "nid", "cmte_name"} & have):
        return "money", m
    f = pick(cols, FILER_COLS)
    if ("cand" in f or "cand_last" in f) and ({"fppc", "filer", "nid"} & set(f)) and "amount" not in have:
        return "filers", f
    return None, {}


def stage(raw, out, cal=None, since="2010", only=None, memory="2GB", log=print):
    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)
    con.execute(f"SET memory_limit='{memory}'")
    con.execute("SET threads=2")
    state_ids = "SELECT NULL::VARCHAR AS id WHERE false"
    if cal:
        con.execute(f"ATTACH '{cal}' AS cal (READ_ONLY)")
        state_ids = "SELECT DISTINCT filer_id AS id FROM cal.cvr"
    fields = list(MONEY_COLS)
    con.execute("CREATE TABLE raw (src VARCHAR, origin VARCHAR, sheet_sched VARCHAR, "
                + ", ".join(f"{k} {RAW_TYPES.get(k, 'VARCHAR')}" for k in fields) + ")")
    con.execute("""CREATE TABLE filers_in (src VARCHAR, fppc VARCHAR, filer VARCHAR, nid VARCHAR, name VARCHAR, cand VARCHAR)""")
    con.execute("""CREATE TABLE lobby_pay (src VARCHAR, firm VARCHAR, client VARCHAR, client_city VARCHAR, lobbyist VARCHAR,
                                           amount DOUBLE, date DATE, link VARCHAR)""")
    con.execute("""CREATE TABLE lobby_contact (src VARCHAR, lobbyist VARCHAR, client VARCHAR, official VARCHAR,
                       department VARCHAR, subject VARCHAR, issue VARCHAR, outcome VARCHAR, date DATE)""")
    con.execute("""CREATE TABLE lobby_proj (src VARCHAR, firm VARCHAR, client VARCHAR, project VARCHAR, agencies VARCHAR,
                                            yr INTEGER)""")
    con.execute("""CREATE TABLE lobbyists (src VARCHAR, firm VARCHAR, first VARCHAR, last VARCHAR, city VARCHAR, yr BIGINT)""")
    con.execute("""CREATE TABLE behests (src VARCHAR, payor VARCHAR, payee VARCHAR, official VARCHAR, position VARCHAR,
                                         amount DOUBLE, date DATE, purpose VARCHAR, descr VARCHAR, link VARCHAR,
                                         amended BOOLEAN, filed DATE)""")
    con.execute("""CREATE TABLE sources (src VARCHAR, name VARCHAR, origin VARCHAR, sheet VARCHAR, kind VARCHAR, n BIGINT)""")

    def V(m, k, wrap=None):
        e = m.get(k)
        if not e:
            return "NULL"
        return wrap(e) if wrap else f"nullif(trim({e}), '')"

    scratch = tempfile.mkdtemp(prefix="stage_cities_")
    try:
        for code, (folder, name, level, tag) in JURISDICTIONS.items():
            if only and code not in only:
                continue
            path = os.path.join(raw, folder)
            if not os.path.isdir(path):
                continue
            for sheet, csv_path, origin in tables_in(path, scratch, log):
                try:
                    cols = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {reader(csv_path)}").fetchall()]
                except duckdb.Error as e:
                    log(f"  {code}: could not read {origin} [{sheet}]: {str(e)[:120]}")
                    continue
                kind, m = classify(cols, sheet)
                lit = lambda s: "'" + (s or "").replace("'", "''") + "'"
                if kind == "money":
                    ss = sheet_sched(sheet)
                    over = support_layout(cols, m)
                    if over:
                        log(f"  {code}: {origin}: spender and recipient swapped on Schedule D and Form 496 lines")
                    exprs = []
                    for k in fields:
                        if k in over:
                            exprs.append(over[k])
                        elif k in ("amount", "ytd"):
                            exprs.append(V(m, k, A))
                        elif RAW_TYPES.get(k) == "DATE":
                            exprs.append(V(m, k, D))
                        else:
                            exprs.append(V(m, k))
                    sql = f"""INSERT INTO raw SELECT {lit(code)}, {lit(origin + ' [' + sheet + ']')},
                              {lit(ss) if ss else 'NULL'}, {', '.join(exprs)} FROM {reader(csv_path)}"""
                elif kind == "filers":
                    cand = m.get("cand") or (f"concat_ws(', ', nullif(trim({m['cand_last']}), ''), nullif(trim({m['cand_first']}), ''))"
                                             if "cand_last" in m and "cand_first" in m else m.get("cand_last"))
                    sql = f"""INSERT INTO filers_in SELECT {lit(code)}, {V(m, 'fppc')}, {V(m, 'filer')}, {V(m, 'nid')},
                              {V(m, 'name')}, nullif(trim({cand}), '') FROM {reader(csv_path)}"""
                elif kind == "behests":
                    sql = f"""INSERT INTO behests SELECT {lit(code)}, {V(m, 'payor')}, {V(m, 'payee')}, {V(m, 'official')},
                              {V(m, 'position')}, {V(m, 'amount', A)}, {V(m, 'date', D)}, {V(m, 'purpose')},
                              {V(m, 'descr')}, {V(m, 'link')},
                              coalesce(lower({V(m, 'amended')}) IN ('true', 't', 'yes', 'y', '1', 'x'), false),
                              {V(m, 'filed', D)} FROM {reader(csv_path)}"""
                elif kind in ("lobby_pay", "lobby_contact", "lobby_proj", "lobbyists"):
                    lob = V(m, "lobbyist")
                    if lob == "NULL" and "lob_last" in m:
                        lob = f"nullif(concat_ws(', ', nullif(trim({m['lob_last']}), ''), nullif(trim({m.get('lob_first', 'NULL')}), '')), '')"
                    yr = V(m, "year")
                    qdate = (f"make_date(try_cast({yr} AS INTEGER), least(12, 3 * coalesce(try_cast({V(m, 'quarter')} AS INTEGER), 4)), 28)"
                             if yr != "NULL" else "NULL")
                    dt = f"coalesce({V(m, 'date', D)}, {qdate})"
                    if kind == "lobby_pay":
                        sql = f"""INSERT INTO lobby_pay SELECT {lit(code)}, {V(m, 'firm')}, {V(m, 'client')},
                                  upper({V(m, 'client_city')}), {lob}, {V(m, 'amount', A)}, {dt}, {V(m, 'link')}
                                  FROM {reader(csv_path)}"""
                    elif kind == "lobby_contact":
                        sql = f"""INSERT INTO lobby_contact SELECT {lit(code)}, {lob}, {V(m, 'client')}, {V(m, 'official')},
                                  {V(m, 'department')}, {V(m, 'subject')}, coalesce({V(m, 'issue')}, {V(m, 'narrative')}),
                                  {V(m, 'outcome')}, {dt} FROM {reader(csv_path)}"""
                    elif kind == "lobby_proj":
                        sql = f"""INSERT INTO lobby_proj SELECT {lit(code)}, {V(m, 'firm')}, {V(m, 'client')},
                                  coalesce({V(m, 'project')}, {V(m, 'issue')}), replace({V(m, 'agencies')}, ';', '|'),
                                  coalesce(try_cast({yr} AS INTEGER), year({dt})) FROM {reader(csv_path)}"""
                    else:
                        first = V(m, "lob_first") if "lob_last" in m else (f"trim(split_part({lob}, ',', 2))" if lob != "NULL" else "NULL")
                        last = V(m, "lob_last") if "lob_last" in m else (f"trim(split_part({lob}, ',', 1))" if lob != "NULL" else "NULL")
                        sql = f"""INSERT INTO lobbyists SELECT {lit(code)}, {V(m, 'firm')}, nullif({first}, ''), nullif({last}, ''),
                                  upper({V(m, 'lob_city')}), coalesce(try_cast({yr} AS INTEGER), year({dt})) FROM {reader(csv_path)}"""
                else:
                    sql = None
                    log(f"  {code}: no known layout in {origin} [{sheet}]: {', '.join(cols[:12])}{' ...' if len(cols) > 12 else ''}")
                n = con.execute(sql).fetchone()[0] if sql else 0
                log(f"  {code}: {origin} [{sheet}] -> {kind or 'skipped'} {n:,} rows")
                con.execute("INSERT INTO sources VALUES (?, ?, ?, ?, ?, ?)", [code, name, origin, sheet, kind, n])
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    finish(con, state_ids, since, log)
    con.close()


def finish(con, state_ids, since, log=print):
    """Turn the raw lines into local.duckdb's tables. Safe to run again on a staged file."""
    ids = r"regexp_replace(regexp_replace(upper(trim({})), '^(FPPC|ID|NO)?[ #:.]*', ''), '[.]0+$', '')"
    junk = ", ".join(f"'{j}'" for j in JUNK_IDS)
    con.execute(f"""CREATE OR REPLACE TEMP MACRO cid(x) AS CASE WHEN {ids.format('x')} NOT IN ({junk})
                    AND length({ids.format('x')}) >= 4 THEN {ids.format('x')} END""")
    con.execute("""CREATE OR REPLACE TEMP MACRO sched_of(f) AS CASE
        WHEN f IN ('A', 'C', 'D', 'E', 'G', 'B1', 'B2', 'F', 'H', 'I', 'F496P3', 'F497P1', 'F497P2', 'F465P3', 'F461P5') THEN f
        WHEN f IN ('F460A', 'F460C', 'F460D', 'F460E', 'F460G', 'F460B1', 'F460B2', 'F460F', 'F460H', 'F460I') THEN substr(f, 5)
        WHEN f IN ('F496', 'S496', '496', 'F496P2') THEN 'S496' END""")
    con.execute(r"""CREATE OR REPLACE TABLE tx AS
        SELECT *,
          CASE WHEN upper(coalesce(rec_type, '')) LIKE '%UNITEMIZED%'
                 OR upper(coalesce(rec_type, '')) IN ('SMRY', 'CVR', 'CVR2', 'CVR3', 'HDR', 'TEXT', 'SPLT', 'F501502') THEN NULL
               WHEN form_type IS NOT NULL THEN coalesce(sched_of(upper(form_type)),
                    CASE WHEN regexp_matches(upper(coalesce(cal_type, '')), '^(F4|S496)') THEN sched_of(upper(cal_type)) END)
               WHEN cal_type IS NOT NULL THEN sched_of(upper(cal_type))
               ELSE sheet_sched END AS sched,
          coalesce(cid(fppc), cid(filer), 'nid:' || nid,
                   'name:' || nullif(upper(trim(regexp_replace(concat_ws(' ', cmte_namf, cmte_name), '[^A-Za-z0-9]+', ' ', 'g'))), '')) AS cmte,
          trim(concat_ws(' ', cmte_namf, cmte_name)) AS cmte_full,
          CASE WHEN regexp_full_match(cid(other_cmte), '[0-9]{5,9}') THEN cid(other_cmte) END AS other_id,
          coalesce(nullif(regexp_extract(filing_raw, '[0-9]{4,}'), ''),
                   strftime(rpt_date, '%Y%m%d') || lpad(coalesce(nullif(regexp_extract(report_num, '[0-9]+'), ''), '0'), 3, '0'))
            AS filing_no
        FROM raw""")
    # Open-data copies keep a report's earlier versions beside its amendment (San Diego keeps every filing, OakData
    # a few). A Form 460 or 461 filed again for the same committee and period replaces the earlier version: keep
    # the newest filing (highest filing id, or latest report date and amendment number).
    count = "SELECT src, count(*) FROM tx WHERE sched IS NOT NULL GROUP BY src"
    before = dict(con.execute(count).fetchall())
    con.execute("""CREATE OR REPLACE TABLE tx AS
        SELECT * EXCLUDE (fam, fno, newest) FROM (
          SELECT *, max(fno) OVER (PARTITION BY src, cmte, fam, from_date, thru_date) AS newest FROM (
            SELECT *, CASE WHEN sched IN ('A', 'B1', 'B2', 'C', 'D', 'E', 'F', 'G', 'H', 'I') THEN '460'
                           WHEN sched = 'F461P5' THEN '461' END AS fam,
                      try_cast(filing_no AS BIGINT) AS fno
            FROM tx))
        WHERE fam IS NULL OR cmte IS NULL OR from_date IS NULL OR thru_date IS NULL OR fno IS NULL OR fno = newest""")
    after = dict(con.execute(count).fetchall())
    log("lines on earlier versions of amended reports dropped: "
        + (", ".join(f"{k} {v - after.get(k, 0):,}" for k, v in sorted(before.items())) or "none"))
    con.execute(f"""CREATE OR REPLACE TABLE money AS
        SELECT src, cmte, last, first, city, st, other_cmte, ecd, employer, occupation, amount, date, code, descr, so,
               cand_last, cand_first, office, measure, measure_no, election, filing, cat, flow, filing_ref, tran_id, ytd
        FROM (
          SELECT src, cmte, coalesce(last, fullname) AS last, first, upper(city) AS city, upper(st) AS st,
                 other_id AS other_cmte,
                 coalesce(upper(ecd), CASE WHEN first IS NOT NULL OR employer IS NOT NULL OR occupation IS NOT NULL
                                           THEN 'IND' ELSE 'OTH' END) AS ecd,
                 employer, occupation, amount, date, upper(code) AS code, descr, upper(left(so, 1)) AS so,
                 cand_last, cand_first, CASE WHEN office IS NOT NULL THEN trim(concat_ws(' ', office, dist)) END AS office,
                 measure, measure_no,
                 coalesce(detail_elect, CASE WHEN sched IN ('S496', 'F465P3', 'F496P3') THEN cover_elect END) AS election,
                 filing_no AS filing,
                 coalesce(filing_raw, cmte || ' report ' || strftime(rpt_date, '%Y-%m-%d')
                          || CASE WHEN regexp_matches(coalesce(report_num, ''), '[1-9]') THEN ' amendment ' || ltrim(report_num, '0') ELSE '' END)
                   AS filing_ref,
                 tran_id, ytd,
                 coalesce({_case('sched', IN_CATS)}, {_case('sched', OUT_CATS)}) AS cat,
                 CASE WHEN sched IN ({', '.join(repr(k) for k in IN_CATS)}) THEN 'in' ELSE 'out' END AS flow,
                 memo
          FROM tx WHERE cmte IS NOT NULL)
        WHERE cat IS NOT NULL AND amount IS NOT NULL AND amount != 0 AND (date IS NULL OR date >= DATE '{since}-01-01')
          AND upper(coalesce(memo, '')) NOT IN ('TRUE', 'T', 'X', 'Y', 'YES', '1')""")
    for src, n_id, n_no in con.execute("""SELECT src, count(*) FILTER (WHERE filing_raw IS NOT NULL),
                                                 count(*) FILTER (WHERE filing_raw IS NULL) FROM tx GROUP BY src""").fetchall():
        if n_id and n_no:
            log(f"WARNING {src}: some exports carry filing ids and some do not ({n_id:,} / {n_no:,} lines). If they are "
                f"two copies of the same filings (NetFile export and an open-data copy), keep one: lines would count twice.")
    # The same line in two copies of one filing (a file saved twice, overlapping yearly exports).
    before = con.execute("SELECT count(*) FROM money").fetchone()[0]
    con.execute("""DELETE FROM money WHERE tran_id IS NOT NULL AND rowid NOT IN (
                     SELECT min(rowid) FROM money WHERE tran_id IS NOT NULL
                     GROUP BY src, cmte, cat, flow, filing_ref, tran_id, amount, date, last, first)""")
    log(f"identical copies dropped: {before - con.execute('SELECT count(*) FROM money').fetchone()[0]:,}")
    # Exports without transaction ids (San Diego) list some lines twice in one report. Two gifts of the same amount
    # on one day happen, so a copy is dropped only when the giver's lines in that report (or the spender's lines
    # for one candidate or measure) add up to more than the year-to-date total the report gives for them.
    rows = con.execute("""
        WITH g AS (SELECT src, cmte, filing, cat, coalesce(last, cand_last, measure, '') AS who, coalesce(first, '') AS fn,
                          coalesce(year(date), 0) AS yr, date, amount, max(ytd) AS ytd, list(rowid ORDER BY rowid) AS ids,
                          count(*) AS c
                   FROM money WHERE tran_id IS NULL AND filing IS NOT NULL AND amount > 0
                     AND cat IN ('monetary', 'in-kind', 'F460D') GROUP BY ALL),
             p AS (SELECT src, cmte, filing, cat, who, fn, yr, sum(amount * c) AS total, max(ytd) AS ytd FROM g GROUP BY ALL)
        SELECT src || cmte || filing || cat || who || fn || yr AS k, p.total - p.ytd, g.amount, g.c, g.ids
        FROM g JOIN p USING (src, cmte, filing, cat, who, fn, yr)
        WHERE g.c > 1 AND p.ytd > 0 AND p.total - p.ytd > 0.005
        ORDER BY k, g.amount DESC""").fetchall()
    drop, left = [], {}
    for k, excess, amount, c, ids in rows:
        rest = left.setdefault(k, excess)
        if rest > 0.005:
            n = min(c - 1, math.ceil((rest - 0.005) / amount))
            drop.extend(ids[1:1 + n])
            left[k] = rest - n * amount
    if drop:
        con.execute("CREATE OR REPLACE TEMP TABLE drop_ids AS SELECT unnest(?::BIGINT[]) AS id", [drop])
        con.execute("DELETE FROM money WHERE rowid IN (SELECT id FROM drop_ids)")
    log(f"lines listed twice in one report beyond the giver's year-to-date total: {len(drop):,}")
    from .stage_local import drop_repeats
    drop_repeats(con)
    # drop_repeats matches the 497 or 496 copy to its 460 line only when the first names are identical, so
    # "Marc" on the 24-hour report and "Marc R." on the 460 (one $500,000 gift) stay twice. Compare first words.
    before = con.execute("SELECT count(*) FROM money").fetchone()[0]
    con.execute("""DELETE FROM money m WHERE m.cat IN ('late contribution', 'to IE committee') AND EXISTS (
                     SELECT 1 FROM money x WHERE x.src = m.src AND x.cmte = m.cmte AND x.cat = 'monetary'
                       AND x.amount = m.amount AND abs(datediff('day', x.date, m.date)) <= 3
                       AND k2(x.last) = k2(m.last) AND nums(x.last) = nums(m.last)
                       AND regexp_extract(upper(coalesce(x.first, '')), '[A-Z0-9]+') =
                           regexp_extract(upper(coalesce(m.first, '')), '[A-Z0-9]+'))""")
    log(f"late or 496 copies whose giver's middle name or initial differs: "
        f"{before - con.execute('SELECT count(*) FROM money').fetchone()[0]:,}")
    # Every late contribution (Form 497), and every contribution an independent spender lists on Form 496, is
    # itemized again on the recipient's next Form 460, on Schedule A or, given in kind, Schedule C, sometimes with
    # a corrected amount or name. Once a 460 covering its date is in the data, the 460 line is the one kept.
    con.execute("""CREATE OR REPLACE TEMP TABLE covered AS SELECT DISTINCT src, cmte, from_date, thru_date FROM tx
                   WHERE sched IN ('A', 'B1', 'B2', 'C', 'D', 'E', 'F', 'G', 'H', 'I') AND cmte IS NOT NULL
                     AND from_date IS NOT NULL AND thru_date >= from_date""")
    before, amt = con.execute("SELECT count(*), sum(amount) FROM money").fetchone()
    con.execute("""DELETE FROM money m WHERE m.cat IN ('late contribution', 'to IE committee') AND EXISTS (
                     SELECT 1 FROM covered c WHERE c.src = m.src AND c.cmte = m.cmte AND m.date BETWEEN c.from_date AND c.thru_date)""")
    after, amt2 = con.execute("SELECT count(*), sum(amount) FROM money").fetchone()
    log(f"late or 496 lines in a period a Form 460 of the same committee covers: {before - after:,} (${(amt or 0) - (amt2 or 0):,.0f})")

    con.execute(f"""CREATE OR REPLACE TABLE committees AS
        SELECT src, cmte AS id, arg_max(cmte_full, coalesce(rpt_date, thru_date, date, DATE '1900-01-01')) AS name,
               arg_max(cmte_type, coalesce(rpt_date, thru_date, date, DATE '1900-01-01')) AS type, NULL::VARCHAR AS cand,
               arg_max(nullif(cover_office, ''), coalesce(rpt_date, thru_date, date, DATE '1900-01-01')) AS office,
               NULL::VARCHAR AS cand_from, cmte IN ({state_ids}) AS state_filer
        FROM tx WHERE cmte IS NOT NULL GROUP BY src, cmte""")
    n = con.execute("""UPDATE committees c SET cand = f.cand, cand_from = 'filer list' FROM filers_in f
                       WHERE c.src = f.src AND f.cand IS NOT NULL
                         AND (c.id = cid(f.fppc) OR c.id = cid(f.filer) OR c.id = 'nid:' || f.nid)""").fetchone()[0]
    named = []
    for src, cid_, name, typ in con.execute("SELECT src, id, name, type FROM committees WHERE cand IS NULL").fetchall():
        c = candidate_from_name(name, typ)
        if c:
            named.append((c, src, cid_))
    if named:
        con.executemany("UPDATE committees SET cand = ?, cand_from = 'committee name' WHERE src = ? AND id = ?", named)
    log(f"committees {con.execute('SELECT count(*) FROM committees').fetchone()[0]:,}; candidates from filer lists {n:,}, "
        f"from committee names {len(named):,}")
    # Committees that also file with the Secretary of State: CAL-ACCESS has their money for the periods its own
    # filings cover, so a city line goes only when a state Form 460 (461 for a major donor) of the same committee
    # covers its date, or the state copy of the same late contribution (497) or independent expenditure report
    # (496) was filed within days of it. Lines from before the CAL-ACCESS stage starts, and the 460s of committees
    # that send only their 496s and 497s to the state (Oakland Education Association PAC), stay.
    if con.execute("SELECT count(*) FROM duckdb_databases() WHERE database_name = 'cal'").fetchone()[0]:
        con.execute("""CREATE OR REPLACE TEMP TABLE state_cover AS SELECT filer_id AS id, form, from_date, thru_date,
                       rpt_date FROM cal.cvr WHERE form IN ('F460', 'F461', 'F496', 'F497')
                       AND filer_id IN (SELECT id FROM committees WHERE state_filer)""")
        before = dict((r[0], r[1:]) for r in con.execute("SELECT src, count(*), sum(amount) FROM money GROUP BY 1").fetchall())
        con.execute("""DELETE FROM money m WHERE EXISTS (SELECT 1 FROM state_cover s WHERE s.id = m.cmte AND (
                         (s.form = 'F460' AND m.date BETWEEN s.from_date AND s.thru_date)
                         OR (s.form = 'F461' AND m.cat = 'F461P5' AND m.date BETWEEN s.from_date AND s.thru_date)
                         OR (s.form = 'F497' AND m.cat = 'late contribution' AND s.rpt_date BETWEEN m.date AND m.date + 10)
                         OR (s.form = 'F496' AND m.cat IN ('S496', 'to IE committee')
                             AND s.rpt_date BETWEEN m.date AND m.date + 30)))""")
        after = dict((r[0], r[1:]) for r in con.execute("SELECT src, count(*), sum(amount) FROM money GROUP BY 1").fetchall())
        log("lines CAL-ACCESS already has (state filers): " + ", ".join(
            f"{k} {v[0] - after.get(k, (0, 0))[0]:,} (${(v[1] or 0) - (after.get(k, (0, 0))[1] or 0):,.0f})"
            for k, v in sorted(before.items())))
    # A client listed with no payment that quarter (Oakland) is kept as the lobbyist's client, without an amount.
    con.execute("UPDATE lobby_pay SET amount = NULL WHERE amount = 0")
    for t, where in (("lobby_pay", "(amount IS NULL OR amount > 0) AND client IS NOT NULL AND coalesce(firm, lobbyist) IS NOT NULL "
                                   "AND (date IS NULL OR date >= DATE '{s}-01-01')"),
                     ("lobby_contact", "official IS NOT NULL AND (date IS NULL OR date >= DATE '{s}-01-01')"),
                     ("lobby_proj", "client IS NOT NULL AND (yr IS NULL OR yr >= {s})"),
                     ("lobbyists", "last IS NOT NULL AND (yr IS NULL OR yr >= {s})"),
                     ("behests", "amount IS NOT NULL AND (payor IS NOT NULL OR payee IS NOT NULL)")):
        con.execute(f"DELETE FROM {t} WHERE NOT ({where.format(s=since)})")
    # A behested payment reported again: an amended report replaces the one filed the same day for the same
    # official, payor and amount (Oakland keeps both), and a report filed twice counts once.
    before = con.execute("SELECT count(*) FROM behests").fetchone()[0]
    con.execute("""DELETE FROM behests b WHERE NOT b.amended AND EXISTS (
                     SELECT 1 FROM behests a WHERE a.src = b.src AND a.amended AND a.official = b.official
                       AND a.payor = b.payor AND a.amount = b.amount AND a.filed = b.filed)""")
    con.execute("""DELETE FROM behests WHERE rowid NOT IN (SELECT max(rowid) FROM behests
                   GROUP BY src, payor, payee, official, amount, date)""")
    log(f"behested payments reported twice or amended: {before - con.execute('SELECT count(*) FROM behests').fetchone()[0]:,}")
    # Lobbyists named on fee reports ("Lesser, Philip"), as stage_local does for San Francisco.
    con.execute("""INSERT INTO lobbyists SELECT src, firm, trim(split_part(lobbyist, ',', 2)), trim(split_part(lobbyist, ',', 1)),
                   NULL, year(max(date)) FROM lobby_pay WHERE lobbyist LIKE '%,%' GROUP BY src, firm, lobbyist""")
    con.execute("""CREATE OR REPLACE TEMP TABLE lob1 AS SELECT src, firm, first, last, any_value(city) city, max(yr) AS yr
                   FROM lobbyists WHERE last IS NOT NULL AND (yr IS NULL OR yr >= {s}) GROUP BY src, firm, first, last""".format(s=since))
    con.execute("DELETE FROM lobbyists")
    con.execute("INSERT INTO lobbyists SELECT * FROM lob1")
    con.execute("DROP TABLE IF EXISTS tx")             # rebuilt from raw when finish runs again
    con.execute("DROP TABLE IF EXISTS stage_meta")
    con.execute("CREATE TABLE stage_meta AS SELECT ? AS since, now() AS staged_at", [since])
    log("money rows " + str(con.execute(
        "SELECT src, flow, count(*), sum(amount)::BIGINT FROM money GROUP BY ALL ORDER BY ALL").fetchall()))
    for t in ("committees", "lobby_pay", "lobby_contact", "lobby_proj", "lobbyists", "behests"):
        log(f"{t} {con.execute(f'SELECT count(*) FROM {t}').fetchone()[0]:,}")


def _case(col, mapping):
    return "CASE " + " ".join(f"WHEN {col} = '{k}' THEN '{v}'" for k, v in mapping.items()) + " END"


# ---------------------------------------------------------------- downloading
def fetch(raw, only=None, years=range(2014, datetime.date.today().year + 1), netfile=False, pause=3.0, log=print):
    """Download what each jurisdiction publishes in bulk: one file at a time, a pause before each request, and
    files already on disk kept (delete one to fetch it again). NetFile exports are tried only with netfile=True
    (see NETFILE_AID). Needs the hosts in SOURCES to be reachable."""
    import time
    import urllib.request

    def get(url, dest):
        if os.path.exists(dest) and os.path.getsize(dest) > 0:
            return True
        time.sleep(pause)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; research data client)"})
            with urllib.request.urlopen(req, timeout=600) as r, open(dest + ".part", "wb") as f:
                shutil.copyfileobj(r, f, 1 << 20)
            os.replace(dest + ".part", dest)
            log(f"  {url} -> {dest} ({os.path.getsize(dest):,} bytes)")
            return True
        except Exception as e:      # one missing year or a refused host should not stop the rest
            log(f"  {url}: {e}")
            if os.path.exists(dest + ".part"):
                os.remove(dest + ".part")
            return False

    def socrata(dom, sets, d):
        for ds, label in sets.items():
            if re.fullmatch(r"[a-z0-9]{4}-[a-z0-9]{4}", ds):
                dest = os.path.join(d, f"socrata_{ds}_{_safe(label)[:60]}.csv")
                if not get(f"https://{dom}/api/views/{ds}/rows.csv?accessType=DOWNLOAD", dest):
                    soda_rows(dom, ds, dest)

    def soda_rows(dom, ds, dest, page=50000):
        """The same table through Socrata's row API (/resource/<id>.csv), for portals that retired the bulk export
        (Oakland's answers 410 Gone since December 2026). Writes the bulk export's layout so staging reads it the
        same way: display names as headers, in column order, and dates as m/d/Y."""
        import io
        import urllib.parse
        ua = {"User-Agent": "Mozilla/5.0 (compatible; research data client)"}

        def open_url(url):
            time.sleep(pause)
            return urllib.request.urlopen(urllib.request.Request(url, headers=ua), timeout=600)

        try:
            with open_url(f"https://{dom}/api/views/{ds}.json") as r:
                cols = [c for c in json.load(r)["columns"] if not c["fieldName"].startswith(":")]
            cols.sort(key=lambda c: c.get("position", 0))
            n = 0
            with open(dest + ".part", "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow([c["name"] for c in cols])
                while True:
                    q = urllib.parse.urlencode({"$limit": page, "$offset": n, "$order": ":id"})
                    with open_url(f"https://{dom}/resource/{ds}.csv?{q}") as r:
                        rows = list(csv.DictReader(io.TextIOWrapper(r, encoding="utf-8", newline="")))
                    for row in rows:
                        w.writerow([_bulk_value(row.get(c["fieldName"]) or "", c.get("dataTypeName")) for c in cols])
                    n += len(rows)
                    if len(rows) < page:
                        break
            os.replace(dest + ".part", dest)
            log(f"  https://{dom}/resource/{ds}.csv -> {dest} ({n:,} rows)")
        except Exception as e:
            log(f"  https://{dom}/resource/{ds}.csv: {e}")
            if os.path.exists(dest + ".part"):
                os.remove(dest + ".part")

    for code, (folder, name, level, tag) in JURISDICTIONS.items():
        if only and code not in only:
            continue
        d = os.path.join(raw, folder)
        os.makedirs(d, exist_ok=True)
        aid = NETFILE_AID.get(code) if netfile and code not in SOCRATA and code not in OPEN_DATA_PAGES else None
        log(f"{name}: {SOURCES[code]}")
        if aid:
            for y in years:
                get(NETFILE_EXPORT.format(aid=aid, year=y), os.path.join(d, f"efile_newest_{aid}_{y}.zip"))
        if code in SOCRATA:
            socrata(*SOCRATA[code], d)
        if code in CHECK_DATASETS:          # outside the jurisdiction folders, so stage does not read them
            cd = os.path.join(raw, "_checks", folder)
            os.makedirs(cd, exist_ok=True)
            socrata(*CHECK_DATASETS[code], cd)
        if code in OPEN_DATA_PAGES:
            page = os.path.join(d, "dataset_page.html")
            if get(OPEN_DATA_PAGES[code], page):
                with open(page, encoding="utf-8", errors="replace") as f:
                    links = sorted(set(re.findall(r'href="(https://[^"]+?\.csv)"', f.read())))
                for u in links:
                    y = re.search(r"_((?:19|20)\d\d)_", u.rsplit("/", 1)[-1])
                    if y and int(y.group(1)) in years:          # yearly files only, not the data dictionary
                        get(u, os.path.join(d, _safe(u.rsplit("/", 1)[-1])))
        if not aid and code not in SOCRATA and code not in OPEN_DATA_PAGES:
            log("  no bulk download fetched" + (" (NetFile lead not confirmed; try --netfile)" if NETFILE_AID.get(code) else ""))


def main(argv=None):
    a = list(argv or sys.argv[1:])

    def opt(flag, default=None):
        if flag in a:
            i = a.index(flag)
            v = a[i + 1]
            del a[i:i + 2]
            return v
        return default

    only = opt("--only")
    only = set(only.split(",")) if only else None
    if a and a[0] == "sources":
        for code, (folder, name, level, tag) in JURISDICTIONS.items():
            aid = NETFILE_AID.get(code)
            print(f"{name:20} {code:10} {SOURCES[code]}" + (f"\n{'':32}{NETFILE_PORTAL.format(aid=aid)}" if aid else ""))
        return
    if a and a[0] == "fetch":
        y = opt("--years", f"2014-{datetime.date.today().year}").split("-")
        nf = "--netfile" in a
        if nf:
            a.remove("--netfile")
        fetch(a[1], only, range(int(y[0]), int(y[-1]) + 1), netfile=nf)
        return
    cal = opt("--calaccess")
    since = opt("--since", "2010")
    memory = opt("--memory", "2GB")
    stage(a[0], a[1], cal, since, only, memory)


if __name__ == "__main__":
    main()
