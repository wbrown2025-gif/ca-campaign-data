"""Stage slate mailer organizations (Forms 401 and 498) into a small DuckDB file for load_slate and patterns_slate.

Usage:
  python -m influence.stage_slate RAW_DIR slate.duckdb --stage stage.duckdb [--raw2 DIR] [--since 2019-01-01]
         [--local local.duckdb] [--cities cities.duckdb] [--threads N]

RAW_DIR holds the cleaned CAL-ACCESS .TSV files (see stage_calaccess): RCPT_CD, EXPN_CD, S401_CD, S498_CD,
CVR_CAMPAIGN_DISCLOSURE_CD, F501_502_CD. A table missing from RAW_DIR is looked for in --raw2 (for example a folder
holding only S401_CD.TSV taken from the export). stage.duckdb is the output of influence.stage_calaccess: its
committee id tables (xref, canon), filer names and the committees' own payments (expn) are read, never written.

A slate mailer organization sells places on mailers that look like voter guides. Candidates, ballot measure
committees and others pay to be listed; the organization reports each payment on Form 401 Schedule A (one line per
candidate or measure listed, in RCPT_CD with form F401A), its own spending on Schedule B (S401_CD F401B, with B-1 for
payments its agents made), candidates and measures it listed without payment on Schedule D, and payments of $2,500
or more received in the last weeks before an election on Form 498 (S498_CD: F498-R the payment, F498-A how it was
split among candidates and measures).

Tables written (latest amendment of every filing only; statements since --since):
  orgs      one row per slate mailer organization: filer id, name, city, every name it filed under, totals
  covers    the Form 401 and 498 cover pages
  received  payments to be listed: one row per payment and candidate or measure (Form 401 Schedule A, plus Form 498
            payments that no Form 401 covers yet). Payer, amount, date, what was listed and the position, the
            election it was most likely for (election_of), the payer's party where a Form 501 or the name gives one,
            kind ('other' for refunds, loans and transfers that list nothing), and how the payer's own campaign
            reports show the same money (see "Counting rules")
  paid      payments the organizations made (Schedule B; B-1 rows are payments made by an agent, already inside the
            agent's Schedule B payment). Schedule B has no dates: period_end is the statement's end date, and elect
            the last election inside the statement's period (else the next one)
  persons   Schedule C (people paid $1,000 or more; repeats Schedule B, kept for reference)
  unpaid    Schedule D: candidates and measures listed without payment
  payer_lines  the payers' own report lines that may pay for slate places: Form 460 Schedule E and the like (from
            stage.duckdb expn), Schedule G lines (a consultant's payment to a slate on the payer's behalf, read from
            EXPN_CD) and city filings; used says how much of each line the matching took
  names     filer id -> name and filer type, for every payer committee id that appears

Counting rules, so the graph counts each dollar once:
- Form 498 payments are kept only when no Form 401 of the same organization covers the date: every late payment is
  reported again on the next Form 401 (the same rule the graph uses for Form 497 and 460).
- Lines an organization reported twice are marked status 'repeat' (repeat_of names the filing kept): a statement
  filed again as a new original for a period overlapping an earlier one, and the same payment listed twice for the
  same candidate or measure in one statement when the cumulative column shows it was paid once.
- Candidates and committees that file with the state usually report the same payment on their own reports, which
  stage_calaccess has already turned into 'paid' edges: to the organization by id or by name, in one lump for several
  listings, or to a consultant who bought the slate places for them ("Slate card deposit", or a Schedule G line
  naming the slate). Each received row is matched against the payer's own lines: first one payment against one row
  or a same-day group of rows, then the rest of the payer's slate payments within 120 days (365 days before, for
  payments to the payer's own slate agent), oldest first. status says what was found:
    covered          the payer's own reports have this money (via_* names the line); route 'direct' when that
                     line pays this organization, 'other' when it pays another slate or a consultant
    not_found        the payer's reports cover the date but no slate payment there matches
    not_yet_reported the payer files reports but none of them covers the date yet
    no_own_reports   the payer's own reports are not in the data (it files with a city not loaded or not at all,
                     or is a person or company)
    repeat           the organization reported this line twice (see above)
  City filings (--local, --cities: San Francisco, Los Angeles and the other cities the graph loads) count as the
  payer's own reports where they hold its payments; via_source names where the match was found. A consultant named
  as the payer (payer_key 'agent:NAME') is matched against its clients' payments to it for slate mailers.
"""
import argparse
import bisect
import os
import re
import time
from collections import defaultdict
from datetime import date, timedelta

import duckdb

from .load_calaccess import giver_words, name_key
from .normalize import clean

SLATE_DESC = re.compile(r"\bSLATE|\bSLATER MAIL|VOTERS?'? ?GUIDE|BALLOT GUIDE|VOTER NEWSLETTER|ENDORSEMENT (?:CARD|MAILER|GUIDE)",
                        re.I)
# Statewide and common local election days (see election_of for which one a payment is taken to be for).
ELECTIONS = ["2019-03-05", "2019-11-05", "2020-03-03", "2020-11-03", "2021-09-14", "2021-11-02", "2022-02-15",
             "2022-06-07", "2022-11-08", "2023-11-07", "2024-03-05", "2024-11-05", "2025-11-04", "2026-06-02",
             "2026-11-03", "2027-11-02", "2028-03-07", "2028-11-07"]
STATEWIDE_ELECTIONS = ["2020-03-03", "2020-11-03", "2021-09-14", "2022-06-07", "2022-11-08", "2024-03-05", "2024-11-05",
                       "2025-11-04", "2026-06-02", "2026-11-03", "2028-03-07", "2028-11-07"]
# local-only elections with many slate listings; a payment this close before one is taken to be for it, when the slate,
# the listing or the payer is in the place given (None: anywhere)
LOCAL_ELECTIONS = {"2019-11-05": None,
                   "2022-02-15": re.compile(r"SAN FRANCISCO|SAN FRANCISO|\bS\.? ?F\.?\b|\bCITY ?/ ?COUNTY\b|ALISON COLLINS|"
                                            r"GABRIELA LOPEZ|FAAUUGA MOLIGA|\bCAMPOS\b|MATT HANEY|BILAL MAHMOOD", re.I)}
LOCAL_DAYS = 60
ELECTION_NAME = {"2019-03-05": "March 2019 local elections", "2019-11-05": "November 2019 local elections",
                 "2020-03-03": "March 2020 primary", "2020-11-03": "November 2020 general",
                 "2021-09-14": "September 2021 recall", "2021-11-02": "November 2021 local elections",
                 "2022-02-15": "February 2022 San Francisco special", "2022-06-07": "June 2022 primary",
                 "2022-11-08": "November 2022 general", "2023-11-07": "November 2023 local elections",
                 "2024-03-05": "March 2024 primary", "2024-11-05": "November 2024 general",
                 "2025-11-04": "November 2025 special (Prop 50)", "2026-06-02": "June 2026 primary",
                 "2026-11-03": "November 2026 general", "2027-11-02": "November 2027 local elections",
                 "2028-03-07": "March 2028 primary", "2028-11-07": "November 2028 general"}
PARTY_CODE = {"16001": "D", "16002": "R", "16003": "G", "16005": "AI", "16006": "PF", "16008": "L", "16012": "NPP"}
STATE_OFFICE = {"ASM": "30013", "SEN": "30012", "GOV": "30002", "LTG": "30003", "SOS": "30004", "CON": "30005",
                "TRE": "30006", "ATT": "30007", "SUP": "30008", "BOE": "30009", "INS": "30014"}
OFFICE_NAME = {"ASM": "State Assembly", "SEN": "State Senate", "GOV": "Governor", "LTG": "Lieutenant Governor",
               "SOS": "Secretary of State", "CON": "Controller", "TRE": "Treasurer", "ATT": "Attorney General",
               "SUP": "Superintendent of Public Instruction", "BOE": "Board of Equalization", "INS": "Insurance Commissioner",
               "CCM": "City Council", "MAY": "Mayor", "BED": "Board of Education", "CSU": "County Supervisor",
               "BSU": "Board of Supervisors", "SCJ": "Superior Court Judge", "CCB": "Community College Board",
               "DAT": "District Attorney", "SHC": "Sheriff", "CAT": "City Attorney", "ASR": "Assessor",
               "TRS": "Treasurer", "CTR": "Controller", "PDR": "Public Defender", "COU": "County Counsel",
               "SPM": "Supreme Court", "APP": "Court of Appeal", "PLN": "Planning Commission"}
NOT_A_NAME = {"", "NONE", "N A", "NA", "VARIOUS", "SEE ATTACHED", "UNITEMIZED", "MEMBERS"}
AGENT_PLAIN = {"COMMUNICATIONS", "COMMUNCIATIONS", "COMMUNICAITONS", "COMMMUNICATIONS", "COMMUICATIONS", "AGENT", "AGEN",
               "INC", "LLC", "GROUP", "CONSULTING", "STRATEGIES", "ASSOCIATES", "THE", "AND", "COMPANY"}
OTHER_RECEIPT = re.compile(r"REFUND|REIMBURSE|\bLOAN|INTEREST|TRANSFER|RETURN(?:ED)? (?:OF )?(?:PAYMENT|FUNDS)|OVERPAY", re.I)
MEASURE_TEXT = re.compile(r"^\s*(?:VOTE\s+)?(?:YES|NO)\s+(?:ON|TO)\b|\bPROP(?:OSITION)?\b|\bMEASURE\b|\bINITIATIVE\b", re.I)
PROP_NUM = re.compile(r"\b(?:PROP(?:OSITION)?\.?\s*(?:NO\.?\s*|#\s*)?|(?:YES|NO)\s+ON\s+(?:PROP(?:OSITION)?\.?\s*)?)(\d{1,2})\b",
                      re.I)
STATEWIDE = re.compile(r"STATE|S[AT]{2}EWIDE|CALIF|^\s*CA\s*$|\bSTW\b", re.I)
GENERIC = {"VOTER", "VOTERS", "GUIDE", "GUIDES", "NEWSLETTER", "SLATE", "SLATES", "MAILER", "CARD", "PROJECT", "EARLY",
           "ELECTION", "OFFICIAL", "CITIZENS", "VOTE", "VOTING", "ORGANIZATION", "GENERAL", "PRIMARY", "SPECIAL", "LEADERSHIP",
           "REPUBLICAN", "DEMOCRATIC", "DEMOCRATS", "REPUBLICANS"}
CONSULT_PLAIN = {"INC", "LLC", "LP", "CORP", "CO", "COMPANY", "CAMPAIGNS", "CAMPAIGN", "CONSULTING", "THE", "AND"}
WINDOW = 120        # days a payer's slate payment may sit from the organization's receipt and still cover it
AGENT_DAYS = 365    # how long before the receipt a payment to the payer's agent (a prepaid slate consultant) may be
EXACT_DAYS = 45     # days allowed for one payment to match one row or a same-day group of rows


def reader(path):
    return (f"read_csv('{path}', delim='\t', quote='', escape='', header=true, all_varchar=true, ignore_errors=true,"
            f" null_padding=true, parallel=true)")


def D(col):
    return f"try_strptime(split_part({col}, ' ', 1), '%m/%d/%Y')::DATE"


def num(col):
    return f"try_cast(replace({col}, ',', '') AS DOUBLE)"


def find_table(dirs, name):
    for d in dirs:
        if d:
            p = os.path.join(d, f"{name}.TSV")
            if os.path.exists(p):
                return p
    raise SystemExit(f"{name}.TSV not found in {', '.join(d for d in dirs if d)}")


def agent_of(payer):
    """The agent named after the payer ('..., Landslide Communications as agent'), else None."""
    from difflib import SequenceMatcher
    for part in (payer or "").split(",")[1:]:
        if re.search(r"\bAS\s+AGEN", part, re.I) or any(
                SequenceMatcher(None, w, "LANDSLIDE").ratio() >= 0.8 for w in clean(part).split() if len(w) >= 7):
            return re.sub(r"\s+", " ", re.sub(r"\(\s*\)", "", part)).strip(" ,")
    return None


def distinct_words(s):
    """Words of an agent's name that identify it ('LANDSLIDE' in 'Landslide Communications as agent')."""
    return {w for w in clean(s).split() if len(w) >= 5 and w not in AGENT_PLAIN}


def fuzzy_words(name, words):
    """Whether a payee name holds one of the words, allowing a typo or two ('LANDSLLIDE')."""
    from difflib import SequenceMatcher
    for w in clean(name).split():
        if len(w) >= 5 and any(w == x or SequenceMatcher(None, w, x).ratio() >= 0.8 for x in words):
            return True
    return False


def election_of(d, payer=None, place=None):
    """The election a payment on date d was most likely for: the first statewide election in the year a payer's
    name gives ('Lacey for District Attorney 2020' paying in late 2019), else a big local-only election within
    LOCAL_DAYS after the payment where place (slate, listing and payer text) fits, else the next statewide election."""
    if not d:
        return None
    s = str(d)[:10]
    years = [int(y) for y in re.findall(r"\b(20[1-3]\d)\b", payer or "")]
    for y in years:
        if int(s[:4]) <= y <= int(s[:4]) + 1:
            hit = [e for e in STATEWIDE_ELECTIONS if e[:4] == str(y) and e >= s]
            if hit:
                return hit[0]
    dd = date.fromisoformat(s)
    for e, where in LOCAL_ELECTIONS.items():
        if 0 <= (date.fromisoformat(e) - dd).days <= LOCAL_DAYS and (where is None or where.search(place or "")):
            return e
    i = bisect.bisect_left(STATEWIDE_ELECTIONS, s)
    return STATEWIDE_ELECTIONS[i] if i < len(STATEWIDE_ELECTIONS) else None


def skey(s):
    """Comparable form of a slate organization's name: no ids, years, punctuation or 'a project of ...' tail."""
    s = (s or "").upper().replace("&", " AND ").replace("&146;", "'")
    s = re.sub(r"\([^)]*\)?", " ", s)
    s = re.sub(r"#\s*\d+|\bI\.?D\.?\s*(?:NO\.?|#)?\s*\d{4,}|\b\d{6,7}\b", " ", s)
    s = re.sub(r"[^A-Z0-9 ]+", " ", s.replace("'", ""))
    s = re.sub(r"\b(?:A )?PROJECT OF\b.*$", " ", s)
    s = re.sub(r"\b(?:19|20)\d\d\b|\b[PG] ?\d\d\b", " ", s)
    w = [x for x in s.split() if x not in {"THE", "INC", "A", "AN"}]
    w = ["CALIFORNIA" if x == "CA" else x for x in w]
    return " ".join(w)


SLATE_TAIL = {"SMO", "SLATE", "SLATES", "MAILER", "MAIL", "ORGANIZATION", "ORG", "COMMITTEE", "CARD", "CARDS", "VOTER",
              "GUIDE", "NEWSLETTER", "VOTE"}


def core(k):
    """Name without trailing slate words ('SAN FRANCISCO FIREFIGHTERS SLATE CARD' -> 'SAN FRANCISCO FIREFIGHTERS')."""
    w = k.split()
    while len(w) > 2 and w[-1] in SLATE_TAIL:
        w = w[:-1]
    return " ".join(w)


class SlateNames:
    """Which slate organizations a payee name or id refers to."""

    def __init__(self, names_by_id):
        self.ids = set(names_by_id)
        self.by_key = defaultdict(set)
        for fid, names in names_by_id.items():
            for n in names:
                k = skey(n)
                if len(k.split()) >= 2 or len(k) >= 8:
                    self.by_key[k].add(fid)
                    c = core(k)
                    if c != k and len(c.split()) >= 2:
                        self.by_key[c].add(fid)
        self.keys = sorted(self.by_key)

    def match(self, name, cmte_id=None):
        """Set of slate ids the payee may be: by id, exact name, or a name that starts the registered name."""
        out = set()
        if cmte_id and cmte_id in self.ids:
            out.add(cmte_id)
        k = skey(name)
        if not k:
            return out
        for key in (k, core(k)):
            if key in self.by_key:
                out |= self.by_key[key]
        if len(k.split()) >= 2 and not out:   # 'BUDGET WATCHDOGS' -> 'BUDGET WATCHDOGS NEWSLETTER'
            i = bisect.bisect_left(self.keys, k + " ")
            hit = set()
            while i < len(self.keys) and self.keys[i].startswith(k + " "):
                hit |= self.by_key[self.keys[i]]
                i += 1
            if len(hit) == 1:
                out |= hit
        return out


def insert(con, table, columns, rows):
    """Bulk insert (DuckDB's executemany goes row by row)."""
    import pandas as pd
    df = pd.DataFrame(rows, columns=columns, dtype=object)
    con.register("_ins", df)
    con.execute(f"INSERT INTO {table} SELECT * FROM _ins")
    con.unregister("_ins")


def stage(raw, out, stage_path, raw2=None, since="2019-01-01", local=None, cities=None, threads=None, log=print):
    t0 = time.time()
    dirs = [raw, raw2]
    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)
    if threads:
        con.execute(f"SET threads={int(threads)}")
    con.execute("SET preserve_insertion_order=false")
    con.execute(f"ATTACH '{stage_path}' AS st (READ_ONLY)")

    def run(label, sql):
        t = time.time()
        con.execute(sql)
        n = con.execute(f"SELECT COUNT(*) FROM {label}").fetchone()[0]
        log(f"{label:14} {n:>9,} rows  {time.time() - t:6.1f}s")

    # ---------------- covers -----------------
    run("covers", f"""CREATE TABLE covers AS SELECT * EXCLUDE (rk, thru_date0) FROM (
        SELECT FILING_ID AS filing_id, try_cast(AMEND_ID AS INT) AS amend_id, FORM_TYPE AS form, FILER_ID AS filer_id,
               trim(concat_ws(' ', nullif(trim(FILER_NAMF), ''), trim(FILER_NAML))) AS filer_name,
               upper(trim(FILER_CITY)) AS city, upper(trim(FILER_ST)) AS st, {D('RPT_DATE')} AS rpt_date,
               {D('FROM_DATE')} AS from_date, {D('THRU_DATE')} AS thru_date0, {D('ELECT_DATE')} AS elect_date,
               STMT_TYPE AS stmt_type,
               row_number() OVER (PARTITION BY FILING_ID ORDER BY try_cast(AMEND_ID AS INT) DESC) AS rk
        FROM {reader(find_table(dirs, 'CVR_CAMPAIGN_DISCLOSURE_CD'))} WHERE FORM_TYPE IN ('F401', 'F498')),
        -- a mistyped end date ('3016-06-30') is dropped
        LATERAL (SELECT CASE WHEN thru_date0 > rpt_date + INTERVAL 400 DAY THEN NULL ELSE thru_date0 END AS thru_date)
        WHERE rk = 1 AND coalesce(thru_date, rpt_date) >= DATE '{since}'""")

    # ---------------- Form 401 Schedule A and Form 498 lines -----------------
    cand_cols = lambda p: (f"trim({p}CAND_NAML) AS cand_last, trim({p}CAND_NAMF) AS cand_first, "
                           f"nullif(trim({p}OFFICE_CD), '') AS office_cd, trim({p}OFFIC_DSCR) AS office_dscr, "
                           f"nullif(trim({p}JURIS_CD), '') AS juris_cd, trim({p}JURIS_DSCR) AS juris_dscr, "
                           f"nullif(trim({p}DIST_NO), '') AS dist_no, trim({p}BAL_NAME) AS bal_name, "
                           f"trim({p}BAL_NUM) AS bal_num, trim({p}BAL_JURIS) AS bal_juris, "
                           f"nullif(upper(trim({p}SUP_OPP_CD)), '') AS sup_opp")
    run("raw401a", f"""CREATE TEMP TABLE raw401a AS
        SELECT r.FILING_ID AS filing_id, try_cast(r.LINE_ITEM AS INT) AS line_item, r.TRAN_ID AS tran_id, 'F401A' AS form,
               c.filer_id AS slate_id, nullif(trim(r.ENTITY_CD), '') AS entity_cd, trim(r.CTRIB_NAML) AS payer_last,
               trim(r.CTRIB_NAMF) AS payer_first, upper(trim(r.CTRIB_CITY)) AS payer_city, upper(trim(r.CTRIB_ST)) AS payer_st,
               nullif(trim(r.CMTE_ID), '') AS raw_cmte_id, {num('r.AMOUNT')} AS amount, {D('r.RCPT_DATE')} AS date,
               {num('r.CUM_YTD')} AS cum_ytd, {cand_cols('r.')}, trim(r.CTRIB_DSCR) AS descr, r.MEMO_CODE AS memo
        FROM {reader(find_table(dirs, 'RCPT_CD'))} r JOIN covers c
          ON c.filing_id = r.FILING_ID AND c.amend_id = try_cast(r.AMEND_ID AS INT) AND c.form = 'F401'
        WHERE r.FORM_TYPE = 'F401A'""")
    run("raw498", f"""CREATE TEMP TABLE raw498 AS
        SELECT s.FILING_ID AS filing_id, try_cast(s.LINE_ITEM AS INT) AS line_item, s.TRAN_ID AS tran_id,
               s.FORM_TYPE AS sched, c.filer_id AS slate_id, nullif(trim(s.ENTITY_CD), '') AS entity_cd,
               trim(s.PAYOR_NAML) AS payer_last, trim(s.PAYOR_NAMF) AS payer_first, upper(trim(s.PAYOR_CITY)) AS payer_city,
               upper(trim(s.PAYOR_ST)) AS payer_st, nullif(trim(s.CMTE_ID), '') AS raw_cmte_id,
               {num('s.AMT_RCVD')} AS amt_rcvd, {num('s.AMT_ATTRIB')} AS amt_attrib, {D('s.DATE_RCVD')} AS date,
               {cand_cols('s.')}
        FROM {reader(find_table(dirs, 'S498_CD'))} s JOIN covers c
          ON c.filing_id = s.FILING_ID AND c.amend_id = try_cast(s.AMEND_ID AS INT) AND c.form = 'F498'""")
    run("raw401", f"""CREATE TEMP TABLE raw401 AS
        SELECT s.FILING_ID AS filing_id, try_cast(s.LINE_ITEM AS INT) AS line_item, s.TRAN_ID AS tran_id,
               s.FORM_TYPE AS sched, c.filer_id AS slate_id, trim(s.PAYEE_NAML) AS payee_last, trim(s.PAYEE_NAMF) AS payee_first,
               upper(trim(s.PAYEE_CITY)) AS payee_city, upper(trim(s.PAYEE_ST)) AS payee_st, {num('s.AMOUNT')} AS amount,
               {num('s.AGGREGATE')} AS aggregate, trim(s.EXPN_DSCR) AS descr, trim(s.AGENT_NAML) AS agent_last,
               trim(s.AGENT_NAMF) AS agent_first, {cand_cols('s.')}, s.MEMO_CODE AS memo, c.from_date, c.thru_date
        FROM {reader(find_table(dirs, 'S401_CD'))} s JOIN covers c
          ON c.filing_id = s.FILING_ID AND c.amend_id = try_cast(s.AMEND_ID AS INT) AND c.form = 'F401'""")
    run("f501", f"""CREATE TABLE f501 AS SELECT * EXCLUDE (rk) FROM (
        SELECT FILER_ID AS cand_id, nullif(trim(COMMITTEE_ID), '') AS cmte_id, upper(trim(CAND_NAML)) AS last,
               upper(trim(CAND_NAMF)) AS first, OFFICE_CD AS office_cd, nullif(trim(DIST_NO), '') AS dist_no,
               try_cast(YR_OF_ELEC AS INT) AS yr, {D('RPT_DATE')} AS rpt_date,
               coalesce(CASE PARTY_CD {' '.join(f"WHEN '{k}' THEN '{v}'" for k, v in PARTY_CODE.items())} END,
                        CASE WHEN upper(trim(PARTY)) IN ('D', 'DEM') OR upper(PARTY) LIKE 'DEMOCRAT%' THEN 'D'
                             WHEN upper(trim(PARTY)) IN ('R', 'REP') OR upper(PARTY) LIKE 'REPUBLICAN%' THEN 'R' END) AS party,
               row_number() OVER (PARTITION BY FILING_ID ORDER BY try_cast(AMEND_ID AS INT) DESC) AS rk
        FROM {reader(find_table(dirs, 'F501_502_CD'))} WHERE FORM_TYPE = 'F501')
        WHERE rk = 1 AND party IS NOT NULL""")

    # ---------------- committee ids -----------------
    con.execute("CREATE TEMP TABLE xref AS SELECT * FROM st.xref")
    con.execute("CREATE TEMP TABLE canon AS SELECT * FROM st.canon")
    files = {r[0] for r in con.execute("SELECT DISTINCT filer_id FROM st.cvr").fetchall()}
    xref = dict(con.execute("SELECT xref_id, min(filer_id) FROM xref GROUP BY 1").fetchall())
    canon = dict(con.execute("SELECT id, cid FROM canon").fetchall())
    filers = {r[0]: r[1:] for r in con.execute("SELECT filer_id, name, types, city, st FROM st.filers").fetchall()}
    cover_names = defaultdict(set)
    for fid, nm in con.execute("SELECT DISTINCT filer_id, filer_name FROM st.cvr WHERE filer_name IS NOT NULL").fetchall():
        cover_names[fid].add(nm)
    by_cover_name = defaultdict(set)
    for fid, ns in cover_names.items():
        for nm in ns:
            by_cover_name[name_key(nm)].add(fid)

    def norm_id(x):
        if not x:
            return None
        e = re.sub(r"\.0$", "", re.sub(r"^(FPPC|ID|NO)?[ #:.]*", "", x.strip().upper()))
        if not e or not e[0].isdigit():
            return None
        e = xref.get(e, e)
        return canon.get(e, e)

    def name_of(fid):
        f = filers.get(fid)
        return (f[0] if f and f[0] else None) or next(iter(sorted(cover_names.get(fid, ()))), None)

    cover_keys = sorted(by_cover_name)

    def by_name(nm):
        """The one committee that files under this name, or whose filed name starts with it (4 words or more)."""
        k = name_key(nm)
        if not k:
            return None
        hits = by_cover_name.get(k, set())
        if not hits and len(k.split()) >= 4:
            i = bisect.bisect_left(cover_keys, k + " ")
            while i < len(cover_keys) and cover_keys[i].startswith(k + " ") and len(hits) < 2:
                hits = hits | by_cover_name[cover_keys[i]]
                i += 1
        return next(iter(hits)) if len(hits) == 1 else None

    def payer_ids(raw_id, last, first, entity_cd, slate_id):
        """(committee id of the payer, normalized; the same id when that committee files reports with the state).
        A typed id yields to the committee the name points to when the two share no word, and a slate
        organization's id typed for a payer that is not that slate (usually the slate's own id) is dropped."""
        base = re.sub(r",[^,]*$", "", last or "") if agent_of(last) else (last or "")
        nm = " ".join(x for x in (first, base) if x)
        c = norm_id(raw_id)
        alt = by_name(base) if entity_cd != "IND" or not first else None
        if c:
            names = " ".join(filter(None, [name_of(c)] + sorted(cover_names.get(c, ()))))
            same = bool(giver_words(nm) & giver_words(names))
            if c in slate_set and not same:
                c = None
            elif alt and alt != c and not same:
                c = alt
        c = c or alt
        return c, (c if c in files else None)

    # ---------------- slate organizations and their names -----------------
    slate_ids = sorted(r[0] for r in con.execute("SELECT DISTINCT filer_id FROM covers").fetchall())
    slate_set = set(slate_ids)
    slate_names = defaultdict(set)
    for fid, nm in con.execute("SELECT DISTINCT filer_id, filer_name FROM covers WHERE filer_name <> ''").fetchall():
        slate_names[fid].add(nm)
    for fid in slate_ids:
        if name_of(fid):
            slate_names[fid].add(name_of(fid))
    # names and cities of each slate, for telling which local election a payment was for
    slate_place = {fid: " | ".join(sorted(slate_names[fid]) + [c for c in ((filers.get(fid) or [None] * 4)[2], city) if c])
                   for fid, city in con.execute("SELECT filer_id, arg_max(city, rpt_date) FROM covers GROUP BY 1").fetchall()}
    # names the slates' customers wrote next to the slate's id, when they share a word that sets the registered
    # name apart (one used by at most two organizations' names, so not VOTER, GUIDE or REPUBLICAN)
    word_slates = defaultdict(set)
    for fid in slate_ids:
        for w in giver_words(" ".join(slate_names[fid])):
            word_slates[w].add(fid)
    own = {fid: {w for w in giver_words(" ".join(slate_names[fid])) if len(word_slates[w]) <= 2 and w not in GENERIC}
           for fid in slate_ids}
    for pid, last in con.execute("""SELECT DISTINCT payee_cmte_id, last FROM st.expn WHERE payee_cmte_id IN
                                    (SELECT unnest(?::VARCHAR[])) AND last IS NOT NULL ORDER BY 1, 2""",
                                 [slate_ids]).fetchall():
        if giver_words(last) & own[pid]:
            slate_names[pid].add(last)
    SN = SlateNames(slate_names)

    # ---------------- received payments -----------------
    cols = ("filing_id", "line_item", "tran_id", "form", "slate_id", "entity_cd", "payer_last", "payer_first", "payer_city",
            "payer_st", "raw_cmte_id", "amount", "date", "cum_ytd", "cand_last", "cand_first", "office_cd", "office_dscr",
            "juris_cd", "juris_dscr", "dist_no", "bal_name", "bal_num", "bal_juris", "sup_opp", "descr")
    rows = [dict(zip(cols, r)) for r in con.execute(f"SELECT {', '.join(cols)} FROM raw401a").fetchall()]
    n401 = len(rows)
    # Form 498: keep payments no Form 401 of the same organization covers yet
    periods = defaultdict(list)
    for fid, a, b in con.execute("SELECT filer_id, from_date, thru_date FROM covers WHERE form = 'F401' AND thru_date IS NOT NULL").fetchall():
        periods[fid].append((a or b, b))
    lines498 = defaultdict(list)
    for r in con.execute("""SELECT filing_id, line_item, tran_id, sched, slate_id, entity_cd, payer_last, payer_first,
                                   payer_city, payer_st, raw_cmte_id, amt_rcvd, amt_attrib, date, cand_last, cand_first,
                                   office_cd, office_dscr, juris_cd, juris_dscr, dist_no, bal_name, bal_num, bal_juris,
                                   sup_opp FROM raw498 ORDER BY filing_id, line_item""").fetchall():
        lines498[r[0]].append(r)
    kept498 = dropped498 = 0
    for filing, ls in lines498.items():
        pays = [x for x in ls if x[3] == "F498-R"]
        if len(pays) != 1:
            continue
        p = pays[0]
        if p[13] and any(a <= p[13] <= b for a, b in periods.get(p[4], ())):
            dropped498 += 1
            continue
        kept498 += 1
        attrib = [x for x in ls if x[3] == "F498-A" and (x[12] or 0) != 0]
        total = p[11] or 0
        base = dict(filing_id=filing, tran_id=p[2], form="F498", slate_id=p[4], entity_cd=p[5], payer_last=p[6],
                    payer_first=p[7], payer_city=p[8], payer_st=p[9], raw_cmte_id=p[10], date=p[13], cum_ytd=None, descr=None)
        parts = [(x[1], x[12], x[14:25]) for x in attrib]
        rest = round(total - sum(x[1] for x in parts), 2)
        if rest > 1 or not parts:
            parts.append((p[1], rest if parts else total, (None,) * 11))
        for li, amt, tgt in parts:
            r = dict(base, line_item=li, amount=amt)
            r.update(zip(cols[14:25], tgt))
            rows.append(r)
    log(f"received       {n401:>9,} Form 401 lines; Form 498 payments kept {kept498:,}, "
        f"dropped {dropped498:,} (a Form 401 covers the date)")

    rows.sort(key=lambda r: (r["slate_id"], str(r["filing_id"]), r["line_item"] or 0, r["target"] if "target" in r else ""))
    office_of = lambda r: (OFFICE_NAME.get(r["office_cd"] or "", "") if (r["office_cd"] or "") not in ("", "OTH")
                           else "") or (r["office_dscr"] or "")
    for r in rows:
        r["payer_cmte_id"], r["payer_fid"] = payer_ids(r["raw_cmte_id"], r["payer_last"], r["payer_first"], r["entity_cd"],
                                                       r["slate_id"])
        fec = (r["raw_cmte_id"] or "").strip().upper()
        r["payer_fec"] = fec if re.fullmatch(r"C\d{8}", fec) else None
        r["payer_name"] = " ".join(x for x in (r["payer_first"], r["payer_last"]) if x) or None
        cand = " ".join(x for x in (r["cand_first"], r["cand_last"]) if x).strip()
        meas = (r["bal_name"] or "").strip() or (f"Measure {r['bal_num']}" if (r["bal_num"] or "").strip() else "")
        # 'Yes on 22' typed in the candidate boxes is a measure
        cand_measure = bool(MEASURE_TEXT.search(cand)) and (r["office_cd"] or "") not in STATE_OFFICE
        if cand and clean(cand) not in NOT_A_NAME and not cand_measure:
            r["target_kind"], r["target"] = "candidate", cand
        elif meas or cand_measure:
            r["target_kind"], r["target"] = "measure", meas or cand
        else:
            r["target_kind"], r["target"] = None, None
        r["office"] = office_of(r) if r["target_kind"] == "candidate" else None
        # a refund, loan or transfer from a vendor or another account is not a payment for a listing
        r["kind"] = "other" if not r["target_kind"] and OTHER_RECEIPT.search(r["descr"] or "") else "listing"
        r["prop"] = None
        if r["target_kind"] == "measure":
            text = " ".join(filter(None, (r["bal_name"], cand if cand_measure else None)))
            juris = " ".join(filter(None, (r["bal_juris"], r["juris_dscr"], r["juris_cd"])))
            num_ = re.sub(r"^(?:PROP(?:OSITION)?\.?|NO\.?|MEASURE)\s*", "", (r["bal_num"] or "").strip().upper())
            m = re.fullmatch(r"(\d{1,2})", num_)
            named = PROP_NUM.search(text)
            # a number is a statewide proposition unless the measure is placed in a city or county and not called one
            if m and (named or not juris.strip() or STATEWIDE.search(juris)):
                r["prop"] = int(m.group(1))
            elif named and (not juris.strip() or STATEWIDE.search(juris) or re.search(r"\bPROP", text, re.I)):
                r["prop"] = int(named.group(1))
            if not r["sup_opp"]:
                yn = re.match(r"\s*(?:VOTE\s+)?(YES|NO)\b", f"{cand if cand_measure else ''} {r['bal_name'] or ''}".strip(),
                              re.I)
                r["sup_opp"] = {"YES": "S", "NO": "O"}[yn.group(1).upper()] if yn else None
        el = election_of(r["date"], f"{r['payer_name'] or ''} {name_of(r['payer_cmte_id']) or ''}",
                         " | ".join(filter(None, (slate_place.get(r["slate_id"]), r["juris_dscr"], r["bal_juris"],
                                                  r["office_dscr"], r["target"], r["bal_name"]))))
        r["elect"] = el
        r["prop_year"] = int(el[:4]) if el and r["prop"] else None
    log(f"{'':15}{sum(1 for r in rows if r['payer_fid']):,} rows from payers that file with the state")

    # ---------------- party of payers and listed candidates -----------------
    cmte_party = {}
    for cid, cand, party, yr in con.execute("""SELECT cmte_id, cand_id, party, yr FROM f501
                                              WHERE party IN ('D','R','G','L','AI','PF','NPP') ORDER BY rpt_date""").fetchall():
        for x in (cid,):
            if x:
                cmte_party[canon.get(xref.get(x, x), xref.get(x, x))] = party
    cand_party = {}
    for cand, party in con.execute("SELECT cand_id, party FROM f501 ORDER BY rpt_date").fetchall():
        cand_party[cand] = party
    for a, b, lt in con.execute("""SELECT a, b, link_type FROM st.filer_links
                                   WHERE abs(link_type) IN (12011, 12019) AND session >= 2013""").fetchall():
        cand, cmte = (a, b) if lt > 0 else (b, a)
        cmte = canon.get(cmte, cmte)
        if cand in cand_party and cmte not in cmte_party:
            cmte_party[cmte] = cand_party[cand]
    by_cand = defaultdict(list)    # (LAST, first initial) -> [(office code, district, year, party)]
    for last, first, oc, dist, yr, party in con.execute("SELECT last, first, office_cd, dist_no, yr, party FROM f501").fetchall():
        if last:
            by_cand[(clean(last).split()[-1] if clean(last) else "", (clean(first) or " ")[0])].append((oc, dist, yr, party))

    def name_party(s):
        k = name_key(s)
        if re.search(r"\bREPUBLICAN|\bGOP\b|\bRNC\b", k):
            return "R"
        if re.search(r"\bDEMOCRAT|\bDCCC\b|\bDNC\b", k):
            return "D"
        return None

    for r in rows:
        pp = cmte_party.get(r["payer_cmte_id"]) or cmte_party.get(r["payer_fid"]) or name_party(r["payer_name"])
        r["payer_party"] = pp if pp in ("D", "R") else None
        cp = None
        if r["target_kind"] == "candidate":
            oc = STATE_OFFICE.get(r["office_cd"] or "")
            last = clean(r["cand_last"] or "").split()
            first = clean(r["cand_first"] or "")
            if not first and len(last) >= 2:      # 'Eloise Reyes' written in the last-name box
                first, last = last[0], last[1:]
            yr = int(r["elect"][:4]) if r["elect"] else None
            if oc and last:
                for o, dist, y, party in by_cand.get((last[-1], (first or " ")[0]), ()):
                    if o == oc and (not y or not yr or abs(y - yr) <= 2):
                        cp = party
            if not cp:
                cp = name_party(f"{r['office_dscr'] or ''} {r['juris_dscr'] or ''}") if re.search(
                    r"CENTRAL COMMITTEE|DCCC|\bRCC\b", (r["office_dscr"] or "").upper()) else None
        r["cand_party"] = cp if cp in ("D", "R") else None

    # ---------------- one payment reported twice by the organization -----------------
    # A statement filed again as a new original (not an amendment) for a period that overlaps an earlier one repeats
    # the earlier lines: keep the later copy. Within one statement, the same payment is sometimes listed twice for
    # the same candidate or measure ('Proposition 22' and 'Yes on 22'), which the cumulative column shows: one copy.
    cents = lambda x: int(round((x or 0) * 100))
    pkey = lambda r: r["payer_cmte_id"] or name_key(r["payer_name"])

    def tkey(r):
        if r["target_kind"] == "candidate":
            return "C:" + (clean(r["target"]).split() or [""])[-1]
        if r["prop"]:
            return f"P:{r['prop']}"
        return "M:" + clean(r["bal_num"] or "") + ":" + " ".join(clean(r["target"] or "").split()[:3])

    for r in rows:
        r["repeat_of"] = None
    by_filing = defaultdict(list)
    for r in rows:
        if r["form"] == "F401A":
            by_filing[r["filing_id"]].append(r)
    stmts = defaultdict(list)
    for f, fid, a, b, rd in con.execute("""SELECT filing_id, filer_id, from_date, thru_date, rpt_date FROM covers
                                         WHERE form = 'F401' AND from_date IS NOT NULL AND thru_date IS NOT NULL""").fetchall():
        stmts[fid].append((rd or b, int(f) if f.isdigit() else 0, f, a, b))
    n_later = n_same = 0
    for fid, fs in stmts.items():
        fs.sort()
        for i, (_, _, fa, a1, b1) in enumerate(fs):
            later = [x[2] for x in fs[i + 1:] if x[3] <= b1 and a1 <= x[4]]
            if not later or not by_filing.get(fa):
                continue
            avail = defaultdict(list)
            for fb in later:
                for r in by_filing.get(fb, ()):
                    avail[(pkey(r), r["date"], cents(r["amount"]))].append(fb)
            for r in by_filing[fa]:
                hit = avail.get((pkey(r), r["date"], cents(r["amount"])))
                if hit:
                    r["repeat_of"] = hit.pop()
                    n_later += 1
    groups = defaultdict(list)
    for r in rows:
        if r["form"] == "F401A" and not r["repeat_of"]:
            groups[(r["filing_id"], pkey(r), tkey(r))].append(r)
    for ls in groups.values():
        cums = {r["cum_ytd"] for r in ls}
        if len(ls) < 2 or len(cums) != 1 or not (ls[0]["cum_ytd"] or 0) > 0:
            continue
        if sum(r["amount"] or 0 for r in ls) <= ls[0]["cum_ytd"] + 1:
            continue
        seen = set()
        for r in sorted(ls, key=lambda r: r["line_item"] or 0):
            k = (r["date"], cents(r["amount"]))
            if k in seen:
                r["repeat_of"] = r["filing_id"]
                n_same += 1
            seen.add(k)
    log(f"{'':15}repeated lines: {n_later:,} in a later statement for an overlapping period, {n_same:,} within one "
        f"statement (${sum(r['amount'] or 0 for r in rows if r['repeat_of']):,.0f})")

    # ---------------- the payers' own reports -----------------
    # A payer may name the agent it paid ("Dahle for Governor 2022, Landslide Communications as agent"); its own
    # report then shows the payment to the agent, not to the slate.
    for r in rows:
        r["agent"] = agent_of(r["payer_name"])
    for r in rows:      # the payer as its own reports know it: state filer id, else an FPPC id seen in city filings
        r["payer_key"] = r["payer_fid"]
    agent_words = defaultdict(set)
    pool, reports = defaultdict(list), defaultdict(list)

    def add_pool(key, source, filing, last, first, pcm, amt, dt, lo, hi, code, descr, sched, memo, via=None,
                 client=None):
        """A payer's report line that may pay for slate places. via: the agent who made the payment for the payer
        (Schedule G); the payer's own payment, and so the graph's edge, then goes to that agent. client: for a
        consultant's pool, the committee whose report this line is."""
        nm = " ".join(x for x in (first, last) if x)
        to = SN.match(nm, canon.get(pcm, pcm) if pcm else None)
        agent = bool(client) or (bool(agent_words.get(key)) and fuzzy_words(nm, agent_words[key]))
        if not (to or agent or SLATE_DESC.search(descr or "") or SLATE_DESC.search(nm)):
            return
        lo, hi = (dt, dt) if dt else (lo, hi)
        if not lo or not hi:
            return None
        e = dict(source=source, filing_id=filing, payer_key=key, payee_last=last, payee_first=first, payee_cmte_id=pcm,
                 amount=amt, date=dt, lo=lo, hi=hi, code=code, descr=descr, sched=sched, memo=memo, to=to,
                 to_slates=",".join(sorted(to)) or None, agent=agent, via=via, client=client, left=amt, used=0.0)
        pool[key].append(e)
        return e

    # payers that file with the state: Form 460 Schedule E and the like (stage_calaccess expn)
    payer_fids = sorted({r["payer_fid"] for r in rows if r["payer_fid"]})
    shared = defaultdict(list)
    for r in rows:      # payer_fid, when set, is payer_cmte_id
        if r["agent"] and r["payer_cmte_id"]:
            agent_words[r["payer_cmte_id"]] |= distinct_words(r["agent"])
    for (filing, fid, last, first, pcm, amt, dt, code, descr, sched, memo, a, b) in con.execute("""
            SELECT e.filing_id, e.filer_id, e.last, e.first, e.payee_cmte_id, e.amount, e.date, e.code, e.descr, e.sched,
                   e.memo, c.from_date, c.thru_date
            FROM st.expn e LEFT JOIN st.cvr c ON c.filing_id = e.filing_id
            WHERE e.filer_id IN (SELECT unnest(?::VARCHAR[])) AND e.amount > 0
            ORDER BY e.filer_id, e.filing_id, e.date, e.amount, e.last, e.descr""", [payer_fids]).fetchall():
        e = add_pool(fid, "calaccess", filing, last, first, pcm, amt, dt, a, b, code, descr, sched, memo)
        if e:     # a consultant's pool may take the same line (shared, so its money is used once)
            shared[(filing, fid, last, first, amt, dt, descr)].append(e)
    # Schedule G: what the payers' consultants paid on to slate organizations, inside the payment to the consultant
    expn_path = find_table(dirs, "EXPN_CD")
    t = time.time()
    g_lines = con.execute(f"""
        SELECT e.FILING_ID, c.filer_id, trim(e.PAYEE_NAML), trim(e.PAYEE_NAMF), nullif(trim(e.CMTE_ID), ''),
               {num('e.AMOUNT')}, {D('e.EXPN_DATE')}, nullif(trim(e.EXPN_CODE), ''), trim(e.EXPN_DSCR), e.MEMO_CODE,
               c.from_date, c.thru_date, trim(concat_ws(' ', nullif(trim(e.AGENT_NAMF), ''), trim(e.AGENT_NAML)))
        FROM {reader(expn_path)} e JOIN st.cvr c ON c.filing_id = e.FILING_ID AND c.amend_id = try_cast(e.AMEND_ID AS INT)
        WHERE e.FORM_TYPE = 'G' AND c.filer_id IN (SELECT unnest(?::VARCHAR[]))
        ORDER BY 1, try_cast(e.LINE_ITEM AS INT)""", [payer_fids]).fetchall()
    n_g = 0
    for (filing, fid, last, first, pcm, amt, dt, code, descr, memo, a, b, via) in g_lines:
        if (amt or 0) > 0:
            n0 = len(pool[fid])
            add_pool(fid, "calaccess:G", filing, last, first, pcm, amt, dt, a, b, code, descr, "G", memo, via or "agent")
            n_g += len(pool[fid]) - n0
    log(f"{'':15}{len(g_lines):,} Schedule G lines of payers, {n_g:,} for slates  {time.time() - t:6.1f}s")
    for fid, a, b in con.execute("""SELECT filer_id, from_date, thru_date FROM st.cvr WHERE form IN ('F460', 'F450', 'F461', 'F465')
                                    AND from_date IS NOT NULL AND thru_date IS NOT NULL
                                    AND filer_id IN (SELECT unnest(?::VARCHAR[]))""", [payer_fids]).fetchall():
        reports[fid].append((a, b))
    # city filings (San Francisco and Los Angeles from stage_local, other cities from stage_cities): the payer's own
    # reports for committees that file only with a city, and a second source for those that file with both. They
    # count only where the city data holds the committee's payments (for some it holds only what they received).
    city_ids = sorted({r["payer_cmte_id"] for r in rows if r["payer_cmte_id"]})
    city_set = set(city_ids)
    for path in (local, cities):
        if not path or not city_ids:
            continue
        try:
            lc = duckdb.connect(path, read_only=True)
        except duckdb.Error as ex:
            log(f"  {path} not read: {ex}")
            continue
        # Los Angeles lists a committee's payments under its own city id and its receipts under the state id:
        # a city id joins the state id of the committee of the same name
        xw, byname, other = {}, defaultdict(set), []
        for src, i, nm in lc.execute("SELECT src, id, name FROM committees WHERE name IS NOT NULL").fetchall():
            if re.fullmatch(r"\d{6,7}", i or ""):
                byname[(src, name_key(nm))].add(i)
            else:
                other.append((src, i, name_key(nm)))
        for src, i, k in other:
            f = byname.get((src, k))
            if f and len(f) == 1 and next(iter(f)) in city_set:
                xw[(src, i)] = next(iter(f))
        ids = sorted(city_set | {i for _, i in xw})
        key = lambda src, cid: xw.get((src, cid), cid if cid in city_set else None)
        for (src, cid, last, first, other_, amt, dt, code, descr, cat, filing) in lc.execute("""
                SELECT src, cmte, last, first, other_cmte, amount, date, code, descr, cat, filing FROM money
                WHERE flow = 'out' AND amount > 0 AND cmte IN (SELECT unnest(?::VARCHAR[]))
                  AND cat NOT IN ('F460G', 'S496', 'F465P3') AND NOT (cat = 'F460D' AND so IN ('S', 'O'))
                ORDER BY src, cmte, date, amount, last""", [ids]).fetchall():
            k = key(src, cid)
            if k:
                add_pool(k, src, f"{src}:{filing}" if filing else None, last, first, other_, amt, dt, None, None,
                         code, descr, cat, None)
        found = set()
        for src, cid, a, b in lc.execute("""SELECT src, cmte, min(date), max(date) FROM money WHERE flow = 'out'
                                            AND cmte IN (SELECT unnest(?::VARCHAR[])) GROUP BY 1, 2""", [ids]).fetchall():
            k = key(src, cid)
            if k and a and b:
                found.add(k)
                reports[k].append((a, b))
        lc.close()
        n_new = len({r["payer_cmte_id"] for r in rows if not r["payer_key"] and r["payer_cmte_id"] in found})
        for r in rows:
            if not r["payer_key"] and r["payer_cmte_id"] in found:
                r["payer_key"] = r["payer_cmte_id"]
        log(f"  {path}: payments of {len(found):,} payer committees ({len(xw):,} city ids joined to state ids), "
            f"{n_new:,} of them not filing with the state")

    # Consultants named as the payer ('Winner & Mandabach, Landslide Communications as agent'): their clients' reports
    # show the money as payments to the consultant for slate mailers ('Slate card deposit'); those lines form the
    # consultant's pool. A line already in the client's own pool is shared, so its money is used once.
    def ckey(s_):
        return " ".join(w for w in name_key(s_).split() if w not in CONSULT_PLAIN)

    loose = {}
    for r in rows:
        if not r["payer_key"] and r["payer_name"]:
            base = re.sub(r",[^,]*$", "", r["payer_name"]) if r["agent"] else r["payer_name"]
            if ckey(base):
                loose[id(r)] = ckey(base)
    n_cons = 0
    if loose:
        want = set(loose.values())
        clients = defaultdict(set)
        taken = defaultdict(int)
        for (filing, fid, last, first, pcm, amt, dt, code, descr, sched, memo, a, b) in con.execute("""
                SELECT e.filing_id, e.filer_id, e.last, e.first, e.payee_cmte_id, e.amount, e.date, e.code, e.descr,
                       e.sched, e.memo, c.from_date, c.thru_date
                FROM st.expn e LEFT JOIN st.cvr c ON c.filing_id = e.filing_id
                WHERE e.amount > 0 AND regexp_matches(upper(coalesce(e.descr, '')), 'SLATE|GUIDE|NEWSLETTER|ENDORSEMENT')
                ORDER BY e.filer_id, e.filing_id, e.date, e.amount, e.last, e.descr""").fetchall():
            k = ckey(" ".join(x for x in (first, last) if x))
            if k not in want or not SLATE_DESC.search(descr or "") or (pcm and pcm in slate_set):
                continue
            t = (filing, fid, last, first, amt, dt, descr)
            mine = shared.get(t)
            if mine:
                if taken[t] < len(mine):
                    pool["agent:" + k].append(mine[taken[t]])
                    mine[taken[t]]["agent"] = True
                    taken[t] += 1
                    clients[k].add(fid)
            elif add_pool("agent:" + k, "calaccess", filing, last, first, pcm, amt, dt, a, b, code, descr, sched, memo,
                          client=fid):
                clients[k].add(fid)
        for r in rows:
            k = loose.get(id(r))
            if k and clients.get(k):
                r["payer_key"] = "agent:" + k
                n_cons += 1
    log(f"{'':15}{n_cons:,} rows paid by consultants whose clients report slate payments to them")

    for es in pool.values():
        es.sort(key=lambda e: (e["lo"], e["hi"], str(e["filing_id"]), e["amount"], e["payee_last"] or ""))
    by_payer = defaultdict(list)
    for r in rows:
        r["status"] = r["route"] = r["match"] = r["via_source"] = r["via_filing"] = r["via_payee"] = None
        r["via_payee_id"] = r["via_amount"] = r["via_date"] = r["via_client"] = None
        if r["repeat_of"]:
            r["status"] = "repeat"
        elif r["payer_key"] and (r["amount"] or 0) > 0 and r["date"]:
            by_payer[r["payer_key"]].append(r)

    def cover(r, e, how):
        r["status"], r["match"], r["via_source"] = "covered", how, e["source"]
        r["route"] = "direct" if r["slate_id"] in e["to"] and not e["via"] else "other"
        r["via_filing"], r["via_amount"], r["via_date"] = e["filing_id"], e["amount"], e["date"]
        r["via_payee"] = e["via"] or " ".join(x for x in (e["payee_first"], e["payee_last"]) if x)
        r["via_payee_id"] = None if e["via"] else e["payee_cmte_id"]
        r["via_client"] = e["client"] or (e["payer_key"] if e["payer_key"] != r["payer_key"] else None)

    def gap(e, d):
        """Days between a report line and a receipt on date d, or None when too far apart: a line may come up to
        WINDOW days after the receipt, and up to WINDOW days before it (AGENT_DAYS for a payment to the payer's
        own slate agent, often paid months ahead)."""
        if d < e["lo"]:
            g_ = (e["lo"] - d).days
            return g_ if g_ <= WINDOW else None
        if d > e["hi"]:
            g_ = (d - e["hi"]).days
            return g_ if g_ <= (AGENT_DAYS if e["agent"] else WINDOW) else None
        return 0

    for key in sorted(by_payer, key=lambda k: k.startswith("agent:")):    # consultants' pools last
        ls, es = by_payer[key], pool.get(key)
        if not es:
            continue
        # one payment for one row, or for all rows of one slate and day (one payment split by what was listed)
        groups = defaultdict(list)
        for r in ls:
            groups[(r["slate_id"], r["date"])].append(r)
        idx = defaultdict(list)
        for u in [[r] for r in ls] + [g_ for g_ in groups.values() if len(g_) > 1]:
            idx[cents(sum(r["amount"] for r in u))].append(u)
        for e in sorted(es, key=lambda e: -e["amount"]):
            best = None
            for u in idx.get(cents(e["left"]), ()):
                d = gap(e, u[0]["date"])
                if d is None or d > EXACT_DAYS or any(r["status"] for r in u):
                    continue
                k = (u[0]["slate_id"] not in e["to"], d, -len(u))
                if best is None or k < best[0]:
                    best = (k, u)
            if best:
                for r in best[1]:
                    cover(r, e, "exact")
                e["used"] += e["left"]
                e["left"] = 0.0
        # the rest: the payer's remaining slate payments within WINDOW days, this slate's first, then nearest
        for r in sorted((r for r in ls if not r["status"]), key=lambda r: r["date"]):
            need, took = r["amount"], []
            near = sorted((e for e in es if e["left"] > 0.005 and gap(e, r["date"]) is not None),
                          key=lambda e: (r["slate_id"] not in e["to"], gap(e, r["date"])))
            for e in near:
                t = min(need, e["left"])
                took.append((e, t))
                need -= t
                if need <= 0.005:
                    break
            if took and need <= max(1.0, 0.1 * r["amount"]):
                for e, t in took:
                    e["left"] -= t
                    e["used"] += t
                cover(r, max(took, key=lambda x: x[1])[0], "pooled")
    for r in rows:
        if r["status"]:
            continue
        if not r["payer_key"] or r["payer_key"].startswith("agent:"):
            r["status"] = "no_own_reports"
        elif r["date"] and any(a <= r["date"] <= b for a, b in reports.get(r["payer_key"], ())):
            r["status"] = "not_found"
        else:
            r["status"] = "not_yet_reported"

    rcols = ["filing_id", "line_item", "tran_id", "form", "slate_id", "entity_cd", "payer_name", "payer_last", "payer_first",
             "payer_city", "payer_st", "raw_cmte_id", "payer_cmte_id", "payer_fid", "payer_fec", "payer_key", "agent",
             "payer_party",
             "amount", "date", "elect", "cum_ytd", "target_kind", "target", "cand_last", "cand_first", "cand_party",
             "office_cd", "office", "office_dscr", "juris_cd", "juris_dscr", "dist_no", "bal_name", "bal_num", "bal_juris",
             "prop", "prop_year", "sup_opp", "descr", "kind", "status", "route", "match", "via_source", "via_filing", "via_payee",
             "via_payee_id", "via_amount", "via_date", "via_client", "repeat_of"]
    types = {"line_item": "INTEGER", "amount": "DOUBLE", "cum_ytd": "DOUBLE", "via_amount": "DOUBLE", "date": "DATE",
             "via_date": "DATE", "elect": "DATE", "prop": "INTEGER", "prop_year": "INTEGER"}
    con.execute("CREATE TABLE received (" + ", ".join(f"{c} {types.get(c, 'VARCHAR')}" for c in rcols) + ")")
    insert(con, "received", rcols, [[None if r.get(c) is None else (str(r[c]) if types.get(c, "VARCHAR") == "VARCHAR" else r[c]) for c in rcols]
                     for r in rows])
    log("received status:")
    for st_, route, n, amt in con.execute("""SELECT status, route, COUNT(*), SUM(amount) FROM received
                                             GROUP BY ALL ORDER BY 4 DESC""").fetchall():
        log(f"    {st_:17} {route or '':7} {n:>7,} rows  ${amt or 0:>14,.0f}")

    pcols = ["source", "filing_id", "payer_key", "payee_last", "payee_first", "payee_cmte_id", "amount", "date", "lo", "hi",
             "code", "descr", "sched", "memo", "to_slates", "agent", "via", "client", "used"]
    con.execute("""CREATE TABLE payer_lines (source VARCHAR, filing_id VARCHAR, payer_key VARCHAR, payee_last VARCHAR,
                   payee_first VARCHAR, payee_cmte_id VARCHAR, amount DOUBLE, date DATE, lo DATE, hi DATE, code VARCHAR,
                   descr VARCHAR, sched VARCHAR, memo VARCHAR, to_slates VARCHAR, agent BOOLEAN, via VARCHAR, client VARCHAR,
                   used DOUBLE)""")
    uniq = {id(e): e for es in pool.values() for e in es}
    insert(con, "payer_lines", pcols, [[e[c] for c in pcols] for e in uniq.values()])

    # ---------------- payments made, Schedule C, Schedule D -----------------
    run("paid", """CREATE TABLE paid AS SELECT filing_id, line_item, tran_id, sched AS form, slate_id, payee_last, payee_first,
                   payee_city, payee_st, amount, CASE WHEN thru_date IS NOT NULL THEN thru_date END AS period_end,
                   descr, agent_last, agent_first, memo FROM raw401 WHERE sched IN ('F401B', 'F401B-1')""")
    run("persons", """CREATE TABLE persons AS SELECT filing_id, line_item, slate_id, payee_last, payee_first, payee_city,
                      amount, aggregate, descr, thru_date AS period_end FROM raw401 WHERE sched = 'F401C'""")
    run("unpaid", """CREATE TABLE unpaid AS SELECT filing_id, line_item, slate_id, cand_last, cand_first, office_cd, office_dscr,
                     juris_cd, juris_dscr, dist_no, bal_name, bal_num, bal_juris, sup_opp, from_date, thru_date
                     FROM raw401 WHERE sched = 'F401D'""")
    # Schedules B and D have no dates of their own; the statement's end date stands in for them, and the election is
    # the last one inside the statement's period (a post-election statement's bills are for that election), else the next.
    con.execute("ALTER TABLE paid ADD COLUMN elect DATE")
    con.execute("ALTER TABLE unpaid ADD COLUMN elect DATE")

    def period_election(fid, a, b):
        place = slate_place.get(fid)
        inside = [e for e in STATEWIDE_ELECTIONS + [e for e, w in LOCAL_ELECTIONS.items() if w is None or w.search(place or "")]
                  if a and str(a) <= e <= str(b)]
        return max(inside) if inside else election_of(b - timedelta(days=1), None, place)

    for t, col in (("paid", "period_end"), ("unpaid", "thru_date")):
        pairs = con.execute(f"""SELECT DISTINCT t.slate_id, t.filing_id, c.from_date, t.{col} FROM {t} t
                                LEFT JOIN covers c USING (filing_id) WHERE t.{col} IS NOT NULL""").fetchall()
        con.execute("CREATE TEMP TABLE _el (filing_id VARCHAR, d DATE, elect DATE)")
        insert(con, "_el", ["filing_id", "d", "elect"], [[f, b, period_election(s_, a, b)] for s_, f, a, b in pairs])
        con.execute(f"UPDATE {t} SET elect = _el.elect FROM _el WHERE {t}.filing_id = _el.filing_id AND {t}.{col} = _el.d")
        con.execute("DROP TABLE _el")

    # ---------------- organizations and names -----------------
    con.execute("CREATE TABLE orgs (filer_id VARCHAR, name VARCHAR, city VARCHAR, st VARCHAR, names VARCHAR[], "
                "first_date DATE, last_date DATE, n_filings INTEGER)")
    info = {r[0]: r[1:] for r in con.execute("""SELECT filer_id, arg_max(filer_name, rpt_date), arg_max(city, rpt_date),
               arg_max(st, rpt_date), min(coalesce(from_date, rpt_date)), max(coalesce(thru_date, rpt_date)), count(*)
               FROM covers GROUP BY 1""").fetchall()}
    insert(con, "orgs", ["filer_id", "name", "city", "st", "names", "first_date", "last_date", "n_filings"], [[fid, name_of(fid) or info[fid][0], (filers.get(fid) or [None] * 4)[2] or info[fid][1],
                      (filers.get(fid) or [None] * 4)[3] or info[fid][2], sorted(slate_names[fid]), info[fid][3],
                      info[fid][4], info[fid][5]] for fid in slate_ids])
    ids = {r["payer_cmte_id"] for r in rows if r["payer_cmte_id"]} | {r["payer_fid"] for r in rows if r["payer_fid"]}
    ids |= {e["payee_cmte_id"] for es in pool.values() for e in es if e["payee_cmte_id"]}
    con.execute("CREATE TABLE names (filer_id VARCHAR, name VARCHAR, types VARCHAR, files BOOLEAN, party VARCHAR)")
    insert(con, "names", ["filer_id", "name", "types", "files", "party"], [[i, name_of(i), (filers.get(i) or [None, None])[1], i in files, cmte_party.get(i)] for i in sorted(ids)])
    con.execute("CREATE TABLE meta AS SELECT ? AS since, now() AS staged_at, ? AS raw", [since, raw])
    for t in ("raw401a", "raw498", "raw401", "xref", "canon"):
        con.execute(f"DROP TABLE IF EXISTS {t}")
    tot = con.execute("SELECT COUNT(*), SUM(amount) FROM received").fetchone()
    log(f"done in {time.time() - t0:.0f}s: {len(slate_ids)} organizations, {tot[0]:,} received rows ${tot[1] or 0:,.0f}")
    con.execute("DETACH st")
    con.close()


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("raw")
    p.add_argument("out")
    p.add_argument("--stage", required=True, help="stage.duckdb from influence.stage_calaccess")
    p.add_argument("--raw2", help="second folder to look for .TSV tables missing from RAW")
    p.add_argument("--since", default="2019-01-01")
    p.add_argument("--local", help="local.duckdb from influence.stage_local (San Francisco and Los Angeles filings)")
    p.add_argument("--cities", help="cities.duckdb from influence.stage_cities (other cities and counties)")
    p.add_argument("--threads", type=int)
    a = p.parse_args(argv)
    stage(a.raw, a.out, a.stage, a.raw2, a.since, a.local, a.cities, a.threads)


if __name__ == "__main__":
    main()
