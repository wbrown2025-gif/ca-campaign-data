"""Form 700 Statements of Economic Interests, from the FPPC Public Official Financial Disclosure Portal.

    python -m influence.stage_f700 RAW_DIR f700.duckdb
    python3 -I influence/stage_f700.py RAW_DIR f700.duckdb      # same; needs nothing from the package

RAW_DIR holds the portal's Excel exports (https://form700search.fppc.ca.gov/, search by Agency, then
Export -> Excel spreadsheet -> Full data), saved as export_<search>.xlsx, and optionally the search
response the page received (search_<search>.json, used only for the result count). Each export has one
sheet per schedule plus "No Reportable Interests" and "Paper Filings" (paper statements: filer and
filing facts only, no schedule data). The same statement can appear in several exports, and under several
seats with their own statement types and due dates (a search for "Governor" also returns the Lieutenant
Governor; a San Diego council member who is a Coastal Commission alternate is in both exports); it is staged
once, its schedule rows from one seat (see seat_rank).

Tables written:
  filings    one row per statement: filer, agency, position, statement type and year, due and filed dates,
             amendment and paper flags, schedules present, and period_end (Annual: December 31 of the
             filing year; Assuming and Leaving: 30 days before the due date; Candidate: the filed date, or
             the due date if earlier). agency, position, type and dates are those of the statement's
             best-ranked seat. The export has no filing number, so filing_id is a stable key: "f700:" + hash
             of filer and filed time for e-filed statements (filed to the second), of filer, statement type,
             year, due and filed dates for paper ones (filed date only). family groups an original statement
             with its amendments (same filer, statement type, year and agency). in_scope is false when none
             of the statement's seats is a state office or the agency (and position) its export searched for:
             the portal matches part of the name, so "Treasurer" also returns county treasury staff, "Governor"
             the California Volunteers commissioners, "City of Sacramento" West Sacramento's council.
  positions  every agency and position a statement was filed under
  a1         Schedule A-1 investments (stocks, bonds, interests under 10%)
  a2         Schedule A-2 business entities and trusts (10% or more), their income sources and holdings
  b          Schedule B real property and its lenders
  c_income   Schedule C income and business positions
  c_loan     Schedule C loans
  d          Schedule D gifts
  e          Schedule E travel payments, advances and reimbursements
  p700       Form 700-P prospective employment
  columns    the export's own header text for every staged column
  sources    one row per export file: search, result count, statements and rows staged
Every schedule row keeps all of the export's columns, plus filing_id, sheet_row and export.
"""
import datetime as dt
import glob
import hashlib
import json
import os
import re
import sys

import duckdb
import openpyxl

FILING_COLS = [("last_name", "LAST NAME"), ("first_name", "FIRST NAME"), ("agency", "AGENCY"),
               ("position", "POSITION"), ("filing_type", "FILING TYPE"), ("filing_year", "FILING YEAR"),
               ("due_date", "DUE DATE"), ("filed_date", "FILED DATE")]

# Expected columns after the eight filing columns: (name, start of the export's header text). The header
# text is the column's own header plus the sub-header under it, upper case, spaces collapsed.
SCHEMAS = {
    "a1": [("business_name", "NAME OF BUSINESS ENTITY"), ("business_activity", "GENERAL DESCRIPTION"),
           ("fair_market_value", "FAIR MARKET VALUE"), ("nature_of_investment", "NATURE OF INVESTMENT"),
           ("date_acquired", "IF APPLICABLE, LIST DATE"), ("date_disposed", "IF APPLICABLE, LIST DATE")],
    "a2": [("entity_name", "NAME OF BUSINESS ENTITY OR TRUST"), ("entity_address", "ADDRESS OF BUSINESS"),
           ("business_activity", "GENERAL DESCRIPTION"), ("fair_market_value", "FAIR MARKET VALUE"),
           ("date_acquired", "IF APPLICABLE, LIST DATE"), ("date_disposed", "IF APPLICABLE, LIST DATE"),
           ("nature_of_investment", "NATURE OF INVESTMENT"), ("business_position", "YOUR BUSINESS POSITION"),
           ("gross_income", "INCLUDE YOUR PRO RATA SHARE"), ("income_sources", "LIST SINGLE SOURCES"),
           ("held_business_name", "INVESTMENT"), ("held_business_activity", "INVESTMENT"),
           ("held_property_address", "REAL PROPERTY"), ("held_property_city", "REAL PROPERTY"),
           ("held_fair_market_value", "FAIR MARKET VALUE"), ("held_date_acquired", "IF APPLICABLE, LIST DATE"),
           ("held_date_disposed", "IF APPLICABLE, LIST DATE"), ("held_nature_of_interest", "NATURE OF INTEREST"),
           ("held_years_remaining", "NATURE OF INTEREST")],
    "b": [("address", "STREET ADDRESS"), ("city", "CITY"), ("fair_market_value", "FAIR MARKET VALUE"),
          ("date_acquired", "IF APPLICABLE, LIST DATE"), ("date_disposed", "IF APPLICABLE, LIST DATE"),
          ("nature_of_interest", "NATURE OF INTEREST"), ("years_remaining", "NATURE OF INTEREST"),
          ("rental_gross_income", "IF RENTAL PROPERTY"), ("rental_income_sources", "SOURCE OF RENTAL INCOME"),
          ("lender_name", "NAME OF LENDER"), ("lender_address", "ADDRESS OF LENDER"), ("guarantor", "GUARANTOR"),
          ("lender_business_activity", "BUSINESS ACTIVITY"), ("interest_rate", "INTEREST RATE"),
          ("term", "TERM"), ("highest_balance", "HIGHEST BALANCE")],
    "c_income": [("source_name", "NAME OF SOURCE"), ("source_address", "ADDRESS OF SOURCE"),
                 ("business_activity", "BUSINESS ACTIVITY"), ("business_position", "YOUR BUSINESS POSITION"),
                 ("gross_income", "GROSS INCOME RECEIVED"), ("consideration", "CONSIDERATION"),
                 ("sale_of", "CONSIDERATION"), ("commission_source", "CONSIDERATION")],
    "c_loan": [("lender_name", "NAME OF LENDER"), ("lender_address", "ADDRESS OF LENDER"),
               ("business_activity", "BUSINESS ACTIVITY"), ("highest_balance", "HIGHEST BALANCE"),
               ("interest_rate", "INTEREST RATE"), ("term", "TERM"), ("security", "SECURITY FOR LOAN"),
               ("security_address", "SECURITY FOR LOAN"), ("security_city", "SECURITY FOR LOAN"),
               ("guarantor", "SECURITY FOR LOAN")],
    "d": [("source_name", "NAME OF SOURCE"), ("source_address", "ADDRESS OF SOURCE"), ("zip_code", "ZIP CODE"),
          ("business_activity", "BUSINESS ACTIVITY"), ("gift_date", "DATE"), ("value", "VALUE"),
          ("description", "DESCRIPTION")],
    "e": [("source_name", "NAME OF SOURCE"), ("source_address", "ADDRESS"), ("city_state", "CITY AND STATE"),
          ("is_501c3", "501"), ("business_activity", "BUSINESS ACTIVITY"), ("date_start", "DATE(S)"),
          ("date_end", "DATE(S)"), ("amount", "AMOUNT"), ("payment_type", "TYPE OF PAYMENT"),
          ("description", "DESCRIPTION"), ("other_description", "OTHER DESCRIPTION"),
          ("travel_destination", "TRAVEL DESTINATION")],
    "p700": [("employer_name", "NAME OF PROSPECTIVE EMPLOYER"), ("employer_address", "ADDRESS"),
             ("business_activity", "GENERAL DESCRIPTION"), ("business_position", "YOUR BUSINESS POSITION"),
             ("acceptance_date", "DATE OF ACCEPTANCE")],
    "nri": [],
    "paper": [],
}
SHEETS = {"SCHEDULE A1": "a1", "SCHEDULE A-1": "a1", "SCHEDULE A-2": "a2", "SCHEDULE A2": "a2", "SCHEDULE B": "b",
          "SCHEDULE C - INCOME SECTION": "c_income", "SCHEDULE C - LOAN SECTION": "c_loan", "SCHEDULE D": "d",
          "SCHEDULE E": "e", "ATTACHMENT FORM 700-P": "p700", "NO REPORTABLE INTERESTS": "nri",
          "PAPER FILINGS": "paper"}
DATE_COLS = {"date_acquired", "date_disposed", "held_date_acquired", "held_date_disposed", "gift_date",
             "date_start", "date_end", "acceptance_date"}
NUM_COLS = {"value", "amount", "interest_rate"}
# A statement filed for several offices (the Lieutenant Governor also sits on the Coastal Commission, a San Diego
# council member is a Coastal Commission alternate) is staged once, from its seat with the best rank: a state
# office's own seat, then a city council or county board seat, then anything else; ties go to the exports of
# elected offices first. filings.agency and position name that seat; positions lists them all.
ELECTED = re.compile(r"STATE ASSEMBLY|STATE SENATE|GOVERNOR|ATTORNEY GENERAL|SECRETARY OF STATE|CONTROLLER|TREASURER|"
                     r"INSURANCE COMMISSIONER|SUPERINTENDENT OF PUBLIC INSTRUCTION|EQUALIZATION|COUNCIL|SUPERVISOR", re.I)
OFFICE = re.compile(r"^(STATE ASSEMBLY|STATE SENATE|GOVERNOR|LIEUTENANT GOVERNOR|ATTORNEY GENERAL|SECRETARY OF STATE|"
                    r"CONTROLLER|TREASURER|INSURANCE COMMISSIONER|SUPERINTENDENT OF PUBLIC INSTRUCTION|EQUALIZATION BOARD)$", re.I)
STAFF = re.compile(r"DEPUTY|ASSISTANT|ANALYST|CHIEF|DIRECTOR|MANAGER|CONSULTANT|OFFICER|STAFF|ADVISOR", re.I)
LOCAL = re.compile(r"^(CITY|COUNTY|CITY AND COUNTY) OF [^-]+$", re.I)
SEAT = re.compile(r"^(CITY/TOWN COUNCIL MEMBER|COUNCIL ?MEMBER|SUPERVISOR|MAYOR)\b", re.I)


def slug(s):
    return re.sub(r"[^a-z0-9]+", "_", (s or "").lower()).strip("_")


def searched(tag, agency, position):
    """Whether an export's search (its file name: export_<agency>[_<position>].xlsx) named this seat. The portal
    matches part of the name, so a search for "Treasurer" also returns county treasury staff, and "Supervisor"
    a "Fleet Maintenance Supervisor"."""
    a = slug(agency)
    return bool(a) and (tag == a or tag == f"{a}_{slug(position)}")


def seat_rank(agency, position):
    """0 for a state office's own seat, 1 for a city council or county board seat, 2 for any other position."""
    a, p = text(agency) or "", text(position) or ""
    if OFFICE.match(a) and not STAFF.search(p):
        return 0
    if LOCAL.match(a) and SEAT.match(p):
        return 1
    return 2


def text(v):
    if v is None:
        return None
    s = re.sub(r"\s+", " ", str(v)).strip()
    return s or None


def as_date(v):
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    if isinstance(v, dt.time):         # an Excel zero date: blank
        return None
    s = text(v)
    if not s:
        return None
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d", "%m-%d-%Y"):
        try:
            return dt.datetime.strptime(s[:10], fmt).date()
        except ValueError:
            pass
    return None


def as_num(v):
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    s = text(v)
    if not s:
        return None
    s = s.replace("$", "").replace(",", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def header_texts(rows, h):
    """Combined header text per column: the header row, its sub-header row(s), and the group row above."""
    hdr = list(rows[h])
    subs = []
    i = h + 1
    while i < len(rows) and rows[i] and rows[i][0] is None and not isinstance(rows[i][5] if len(rows[i]) > 5 else None, int):
        subs.append(rows[i])
        i += 1
    group = rows[h - 1] if h > 0 else None
    out, base, grp = [], None, None
    for j in range(len(hdr)):
        if hdr[j] is not None:
            base = text(hdr[j])
        g = text(group[j]) if group is not None and j < len(group) else None
        if g:
            grp = g
        sub = " ".join(t for t in (text(s[j]) if j < len(s) else None for s in subs) if t)
        own = text(hdr[j]) or (base if sub else None) or ""
        out.append(((own + (" - " + sub if sub else "")).strip(), grp))
    return out, i


def snake(s):
    s = re.sub(r"\(.*?\)", " ", s or "")
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")[:50] or "col"


def name_columns(code, heads):
    """Known layout: the schema's names. Anything else: names made from the header text."""
    want = [n for n, _ in FILING_COLS] + [n for n, _ in SCHEMAS.get(code, [])]
    pref = [p for _, p in FILING_COLS] + [p for _, p in SCHEMAS.get(code, [])]
    up = [h.upper() for h, _ in heads]
    if len(heads) == len(want) and all(u.startswith(p) or (p in u) for u, p in zip(up, pref)):
        return want, True
    names, seen = [], set()
    for j, (h, _) in enumerate(heads):
        n = want[j] if j < 8 else snake(h)
        while n in seen:
            n += "_2"
        seen.add(n)
        names.append(n)
    return names, False


def filing_key(last, first, ftype, year, due, filed):
    """An e-filed statement is one submission, filed to the second, even when it covers several positions whose
    statement types and due dates differ: filer and filed time identify it. A paper statement has only a filing
    date, so its type, year and due date tell apart two filed the same day (an Annual and a Leaving)."""
    if isinstance(filed, dt.datetime) and filed.time() != dt.time():
        raw = "|".join(str(x or "") for x in (text(last), text(first), filed)).upper()
    else:
        raw = "|".join(str(x or "") for x in (text(last), text(first), text(ftype), year, due, filed)).upper()
    return "f700:" + hashlib.sha1(raw.encode()).hexdigest()[:16]


def period_end(stype, year, due, filed):
    if stype == "Annual" and year:
        return dt.date(int(year), 12, 31)
    if stype in ("Assuming", "Leaving") and due:
        return due - dt.timedelta(days=30)
    if stype == "Candidate":
        f = filed.date() if isinstance(filed, dt.datetime) else filed
        return min(x for x in (f, due) if x) if (f or due) else None
    f = filed.date() if isinstance(filed, dt.datetime) else filed
    return f or due


def read_export(path):
    """Yield (code, column names, matched, header texts, rows) for each sheet of one export."""
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    for ws in wb.worksheets:
        code = SHEETS.get(ws.title.strip().upper())
        if code is None:
            print(f"  {os.path.basename(path)}: sheet {ws.title!r} not recognised, skipped", file=sys.stderr)
            continue
        rows = [tuple(r) for r in ws.iter_rows(values_only=True)]
        h = next((i for i, r in enumerate(rows[:10]) if r and text(r[0]) == "Last Name"), None)
        if h is None:
            continue
        heads, start = header_texts(rows, h)
        names, matched = name_columns(code, heads)
        data = []
        for k, r in enumerate(rows[start:], start=start + 1):
            r = list(r) + [None] * (len(names) - len(r))
            if text(r[0]) is None and text(r[1]) is None:
                continue
            data.append((k, r[:len(names)]))
        yield code, names, matched, heads, data
    wb.close()


def main(argv=None):
    a = argv or sys.argv[1:]
    raw, out = a[0], a[1]
    files = sorted(glob.glob(os.path.join(raw, "export_*.xlsx")),
                   key=lambda p: (not ELECTED.search(os.path.basename(p).replace("_", " ")), os.path.basename(p)))
    if not files:
        raise SystemExit(f"no export_*.xlsx in {raw}")
    filings = {}        # filing_id -> dict, from the statement's best-ranked seat
    positions = set()
    tables = {}         # code -> (names, rows)
    colinfo = {}
    order = {}          # (export, agency, position) -> order of first appearance
    owner = {}          # (code, filing_id) -> (rank, (export, agency, position)) whose rows are kept
    pending = []        # schedule rows, kept in pass 2 when they come from the owner
    flags = {}          # filing_id -> {"paper", "nri"}
    per_export = {}     # export -> (search, search total, statements)
    scope = set()       # statements with a seat the searches were for
    bad = {}
    for path in files:
        base = os.path.basename(path)
        tag = base[len("export_"):-len(".xlsx")]
        total = None
        sj = os.path.join(raw, f"search_{tag}.json")
        if os.path.exists(sj):
            try:
                d = json.load(open(sj))
                d = json.loads(d) if isinstance(d, str) else d
                total = int(d.get("total")) if d.get("total") is not None else None
            except (ValueError, TypeError, AttributeError):
                total = None
        seen_here = set()
        for code, names, matched, heads, data in read_export(path):
            if not matched:
                print(f"  {base}: {code} layout differs from the known export; columns named from headers", file=sys.stderr)
            have = tables.setdefault(code, (names, []))
            for n, (h, g) in zip(names, heads):
                colinfo.setdefault((code, n), (h if not g or h.startswith(g) else f"{g} / {h}"))
            idx = {n: i for i, n in enumerate(names)}
            for k, r in data:
                last, first, agency, position, ftype, year, due, filed = r[:8]
                year = int(year) if isinstance(year, (int, float)) or (text(year) or "").isdigit() else None
                due_d = as_date(due)
                filed_t = filed if isinstance(filed, dt.datetime) else (
                    dt.datetime.combine(as_date(filed), dt.time()) if as_date(filed) else None)
                fid = filing_key(last, first, ftype, year, due_d, filed_t)
                ftype_s = text(ftype) or ""
                stype = re.sub(r"^Amendment\s*-\s*", "", ftype_s, flags=re.I)
                who = (base, text(agency), text(position))
                rank = (seat_rank(agency, position), order.setdefault(who, len(order)))
                f = filings.get(fid)
                if f is None or rank < f["rank"]:
                    filings[fid] = dict(
                        filing_id=fid, last_name=text(last), first_name=text(first), agency=text(agency),
                        position=text(position), filing_type=ftype_s or None, statement_type=stype or None,
                        is_amendment=ftype_s.lower().startswith("amendment"), filing_year=year, due_date=due_d,
                        filed_date=filed_t, period_end=period_end(stype, year, due_d, filed_t), export=base, rank=rank,
                        family="|".join(str(x or "") for x in (text(last), text(first), stype, year, text(agency))).upper())
                positions.add((fid, text(agency), text(position)))
                seen_here.add(fid)
                if rank[0] == 0 or searched(tag, agency, position):
                    scope.add(fid)
                if code in ("paper", "nri"):
                    flags.setdefault(fid, set()).add(code)
                    continue
                cur = owner.get((code, fid))
                if cur is None or rank < cur[0]:
                    owner[(code, fid)] = (rank, who)
                pending.append((code, fid, who, base, k, r, idx, year, due_d, filed_t))
        per_export[base] = (tag.replace("_", " "), total, len(seen_here))

    # pass 2: each statement's schedule rows from one seat only (the same rows appear under every seat it covers)
    kept = {}
    for f in filings.values():
        f.update(paper="paper" in flags.get(f["filing_id"], ()), no_reportable_interests="nri" in flags.get(f["filing_id"], ()),
                 schedules=set(), n_rows=0)
    for code, fid, who, base, k, r, idx, year, due_d, filed_t in pending:
        if owner[(code, fid)][1] != who:
            continue      # the same statement, staged from another export or seat
        vals = []
        for n in tables[code][0]:
            v = r[idx[n]] if n in idx else None
            if n in DATE_COLS:
                d_ = as_date(v)
                if d_ is None and text(v) and not isinstance(v, dt.time):
                    bad[(code, n)] = bad.get((code, n), 0) + 1
                v = d_
            elif n in NUM_COLS:
                x = as_num(v)
                if x is None and text(v):
                    bad[(code, n)] = bad.get((code, n), 0) + 1
                v = x
            elif n == "filing_year":
                v = year
            elif n == "due_date":
                v = due_d
            elif n == "filed_date":
                v = filed_t
            else:
                v = text(v)
            vals.append(v)
        tables[code][1].append([fid, k, base] + vals)
        filings[fid]["schedules"].add(code)
        filings[fid]["n_rows"] += 1
        kept[base] = kept.get(base, 0) + 1
    sources = []
    for base, (search, total, nst) in per_export.items():
        sources.append((base, search, total, nst, kept.get(base, 0)))
        print(f"  {base}: search total {total}, statements {nst:,}, schedule rows kept {kept.get(base, 0):,}")

    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)
    con.execute("""CREATE TABLE filings (filing_id VARCHAR PRIMARY KEY, last_name VARCHAR, first_name VARCHAR,
                   filer_name VARCHAR, agency VARCHAR, position VARCHAR, filing_type VARCHAR, statement_type VARCHAR,
                   is_amendment BOOLEAN, filing_year INTEGER, due_date DATE, filed_date TIMESTAMP, period_end DATE,
                   paper BOOLEAN, no_reportable_interests BOOLEAN, schedules VARCHAR, n_rows INTEGER,
                   family VARCHAR, export VARCHAR, in_scope BOOLEAN)""")
    con.executemany("INSERT INTO filings VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [
        (f["filing_id"], f["last_name"], f["first_name"], " ".join(x for x in (f["first_name"], f["last_name"]) if x),
         f["agency"], f["position"], f["filing_type"], f["statement_type"], f["is_amendment"], f["filing_year"],
         f["due_date"], f["filed_date"], f["period_end"], f["paper"], f["no_reportable_interests"],
         ",".join(sorted(f["schedules"])) or None, f["n_rows"], f["family"], f["export"], f["filing_id"] in scope)
        for f in filings.values()])
    con.execute("CREATE TABLE positions (filing_id VARCHAR, agency VARCHAR, position VARCHAR)")
    con.executemany("INSERT INTO positions VALUES (?,?,?)", sorted(positions, key=lambda x: tuple(map(str, x))))
    for code, (names, rows) in tables.items():
        if code in ("nri", "paper"):
            continue
        cols = ["filing_id VARCHAR", "sheet_row INTEGER", "export VARCHAR"]
        for n in names:
            t = ("DATE" if n in DATE_COLS or n == "due_date" else "DOUBLE" if n in NUM_COLS else
                 "INTEGER" if n == "filing_year" else "TIMESTAMP" if n == "filed_date" else "VARCHAR")
            cols.append(f'"{n}" {t}')
        con.execute(f"CREATE TABLE {code} ({', '.join(cols)})")
        if rows:
            con.executemany(f"INSERT INTO {code} VALUES ({','.join(['?'] * (len(names) + 3))})", rows)
    for code in SCHEMAS:   # every schedule table exists, even when no export had that sheet
        if code not in ("nri", "paper") and code not in tables:
            names = [n for n, _ in FILING_COLS] + [n for n, _ in SCHEMAS[code]]
            cols = ["filing_id VARCHAR", "sheet_row INTEGER", "export VARCHAR"] + [f'"{n}" VARCHAR' for n in names]
            con.execute(f"CREATE TABLE {code} ({', '.join(cols)})")
    con.execute("CREATE TABLE columns (tbl VARCHAR, col VARCHAR, header VARCHAR)")
    con.executemany("INSERT INTO columns VALUES (?,?,?)", [(c, n, h) for (c, n), h in sorted(colinfo.items())])
    con.execute("CREATE TABLE sources (export VARCHAR, search VARCHAR, search_total INTEGER, statements INTEGER, schedule_rows INTEGER)")
    con.executemany("INSERT INTO sources VALUES (?,?,?,?,?)", sources)
    n = con.execute("""SELECT count(*), count(DISTINCT lower(filer_name)), sum(paper::INT), sum(is_amendment::INT),
                              sum((NOT in_scope)::INT) FROM filings""").fetchone()
    print(f"filings: {n[0]:,} statements, {n[1]:,} filers, {n[2]:,} paper, {n[3]:,} amendments, "
          f"{n[4]:,} outside the searched agencies")
    for code in sorted(tables):
        if code not in ("nri", "paper"):
            print(f"  {code:9} {con.execute(f'SELECT count(*) FROM {code}').fetchone()[0]:>8,} rows")
    for (code, col), k in sorted(bad.items()):
        print(f"  note: {k} values in {code}.{col} could not be read as {'dates' if col in DATE_COLS else 'numbers'}")
    con.close()


if __name__ == "__main__":
    main()
