"""CAL-ACCESS money the first staging pass left out: loans, "other payments to influence", and sub-vendors.

    python -m influence.stage_gaps stage CLEAN_DIR gaps.duckdb --stage stage.duckdb

CLEAN_DIR is the folder of cleaned .TSV files stage_calaccess reads; stage.duckdb is its output (opened read-only).
Only the latest amendment of each filing is read, the same filings stage.duckdb holds: campaign reports since 2019,
lobbying reports since 2015.

Tables written
  infl_pay    Attachment Form 640 (with Forms 635 and 645): what lobbyist employers paid for advertising, public affairs,
              consultants, polling, events and dues to influence the state, payee by payee; and Forms 630 and 635-C, money
              paid into lobbying coalitions. `skip` says why a line is not a link of its own (see SKIP below).
  infl_year   per filer and year: in-house lobbyist pay, overhead, small and itemized other payments, PUC lobbying
  loans       Schedule B1 (loans received) and H (loans made): one row per loan, with what was lent, repaid, forgiven and
              still owed. A loan both sides report is kept once, from the borrower's side.
  loan_dupes  lines of stage.duckdb (late, rcpt, expn) that are these same loans. The current loader shows them as gifts
              or payments; it has to leave them out once loans are loaded.
  sub_pay     Schedule G: whom a consultant or card company paid with a committee's money, summed per filing, agent,
              payee and expense code. The committee's payment to the agent is already on Schedule E, so this is the
              second hop of the same money and must never be added to what the committee paid. step 2 = the agent was
              itself paid by another agent of that committee (consultant -> media buyer -> station).
  checks      each table against the filers' own summary pages

SKIP (infl_pay): staff = pay of the filer's own employees, counted in infl_year; self = the filer named itself; fee = the
same amount is reported as a lobbying firm's fee; gift = the payee is a committee that reports the same amount from this
giver; campaign = the filer also files campaign reports and lists the same payment there; repeat = the line is on another report of the same quarter; coalition = the other side's copy of a coalition
payment; city = Los Angeles or San Francisco, whose checkbooks list it; lump = no payee named.
"""
import argparse
import os
import sys
import time

import duckdb

from .stage_calaccess import D, num, reader

KINDS = {"A": "Advertising", "P": "Public affairs and grassroots", "C": "Consultants", "R": "Research and polling",
         "V": "Lobbying events", "L": "Services by a lobbying firm", "E": "Lobbying expenses", "S": "Staff pay",
         "O": "Other or dues"}
CARDS = (r"\b(CARD|CARDS|CARDMEMBER|BANKCARD|VISA|MASTERCARD|AMERICAN EXPRESS|AMEX|CHASE|CITI|CITIBANK|CAPITAL ONE|BARCLAYS?|"
         r"ELAN|BANK|DISCOVER|PAYPAL|PEX|CREDIT UNION|DIVVY|RAMP|BREX|INTUIT|PAYROLL|ADP|PAYCHEX|GUSTO)\b")
LUMP = (r"^(SALAR(Y|IES)|WAGES|PAYROLL|STAFF|EMPLOYEES?|VARIOUS|OVERHEAD|EXPENSES?|MISC(ELLANEOUS)?|TRAVEL|DUES|SEE ATTACH.*|"
        r"NONE|N/?A|ALLOCATED? .*|GENERAL .*EXPENSES?|OFFICE (SUPPLIES|EXPENSES?)|STAFF (SALAR|TIME|COMP).*|NON-?LOBBYIST.*)$")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def stage(raw, out, stage_path):
    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)
    con.execute("SET threads=1")
    con.execute("SET memory_limit='1GB'")
    con.execute(f"SET temp_directory='{out}.tmp'")
    con.execute(f"ATTACH '{stage_path}' AS s (READ_ONLY)")
    R = lambda n: reader(raw, n).replace("parallel=true", "parallel=false")
    con.execute(r"""CREATE TEMP MACRO nk(x) AS regexp_replace(upper(coalesce(x, '')), '[^A-Z0-9]', '', 'g')""")
    # the first letters of a name after the words half of all filers start with, so "CALIFORNIA BUILDING INDUSTRY ASSN."
    # equals "California Building Industry Association" and not "California Republican Party"
    con.execute(r"""CREATE TEMP MACRO key(x) AS left(nk(regexp_replace(trim(upper(coalesce(x, ''))),
                    '^(THE |CALIFORNIANS? |CALIFORNIA |CA |CITY OF |COUNTY OF )+', '')), 10)""")
    con.execute("CREATE TEMP TABLE names AS SELECT filer_id, arg_max(filer_name, rpt_date) nm FROM s.cvr "
                "WHERE filer_name IS NOT NULL GROUP BY 1")

    def n(sql):
        return con.execute(sql).fetchone()

    # ---- committee ids, typed by hand, mapped as stage_calaccess maps them
    con.execute("CREATE TEMP TABLE idmap AS SELECT id, any_value(cid) cid FROM (SELECT xref_id id, filer_id cid FROM s.xref "
                "WHERE xref_id NOT IN (SELECT id FROM s.canon) UNION ALL SELECT id, cid FROM s.canon) GROUP BY 1")
    cid = lambda c: (f"regexp_replace(regexp_replace(upper(trim({c})), '^(FPPC|ID|NO)?[ #:.]*', ''), '[.]0$', '')")

    influence(con, R, n)
    loans(con, R, n, cid)
    sub_payments(con, R, n)
    con.execute("CREATE TABLE stage_meta AS SELECT ? AS calaccess_stage, now() AS staged_at", [stage_path])
    for r in con.execute("SELECT * FROM checks").fetchall():
        log("check:", *r)
    con.close()
    if os.path.isdir(out + ".tmp"):
        os.rmdir(out + ".tmp")


def influence(con, R, n):
    con.execute(f"""CREATE TEMP TABLE la AS
        SELECT row_number() OVER () AS id, x.FILING_ID AS filing_id, c.filer_id, trim(concat_ws(' ', c.first, c.last)) AS filer,
               c.form AS cover_form, x.FORM_TYPE AS sched, trim(x.RECIP_NAML) AS raw, nullif(trim(x.RECIP_NAMF), '') AS first,
               upper(trim(x.RECIP_CITY)) AS city, upper(trim(x.RECIP_ST)) AS st, c.from_date, c.thru_date,
               coalesce({D('x.PMT_DATE')}, c.thru_date) AS date, {num('x.AMOUNT')} AS amount
        FROM {R('LATT_CD')} x JOIN s.lcvr c ON c.filing_id = x.FILING_ID AND c.amend_id = try_cast(x.AMEND_ID AS INT)
        WHERE x.FORM_TYPE IN ('S640', 'S630', 'S635-C')""")
    lines = n("SELECT sum(amount) FROM la WHERE sched = 'S640'")[0]
    rep = n(f"""SELECT sum(a) FROM (SELECT x.FILING_ID, max({num('x.AMOUNT_A')}) a FROM {R('SMRY_CD')} x
                JOIN s.lcvr c ON c.filing_id = x.FILING_ID AND c.amend_id = try_cast(x.AMEND_ID AS INT)
                WHERE x.FORM_TYPE = 'S640' AND x.LINE_ITEM = '4' GROUP BY 1)""")[0]
    con.execute("CREATE TABLE checks (what VARCHAR, lines DOUBLE, summary_pages DOUBLE)")
    con.execute("INSERT INTO checks VALUES ('Form 640 itemized payments / line 4', ?, ?)", [lines, rep])
    con.execute("DELETE FROM la WHERE coalesce(amount, 0) = 0")     # lines that only carry a year-to-date figure
    con.execute(r"""CREATE TABLE infl_pay AS
        SELECT id, filing_id, filer_id, filer, cover_form, sched,
               coalesce(nullif(upper(regexp_extract(raw, '^\s*[\[\(\{]\s*([A-Za-z])\s*[\]\)\}]', 1)), ''),
                        nullif(upper(regexp_extract(raw, '[\[\(\{]\s*([A-Za-z])\s*[\]\)\}]\s*$', 1)), '')) AS code,
               trim(regexp_replace(regexp_replace(raw, '^\s*[\[\(\{]\s*[A-Za-z]\s*[\]\)\}][\s:-]*', ''),
                                   '\s*[\[\(\{]\s*[A-Za-z]\s*[\]\)\}]\s*$', '')) AS payee,
               first, city, st, from_date, thru_date,
               CASE WHEN date BETWEEN from_date - 100 AND thru_date + 31 THEN date ELSE thru_date END AS date, amount, NULL::VARCHAR AS skip,
               regexp_matches(upper(filer), '\b(COUNTY|CITY|TOWN|DISTRICT|AUTHORITY|PUBLIC UTILIT|WATER AGENCY|UNIVERSITY|JPA|JOINT POWERS|SCHOOLS?)\b')
                 AND NOT regexp_matches(upper(filer), '\b(ASSOCIATION|COALITION|LEAGUE|COUNCIL|INC|LLC)\b') AS public_body
        FROM la""")
    kinds = " ".join(f"WHEN '{k}' THEN '{v}'" for k, v in KINDS.items())
    con.execute(f"""ALTER TABLE infl_pay ADD COLUMN kind VARCHAR""")
    con.execute(f"""UPDATE infl_pay SET kind = CASE WHEN sched <> 'S640' THEN 'Lobbying coalition' ELSE
                    CASE code {kinds} ELSE 'Not stated' END END""")
    mark = lambda why, cond: con.execute(f"UPDATE infl_pay SET skip = '{why}' WHERE skip IS NULL AND {cond}")
    mark("staff", "code = 'S' AND sched = 'S640'")
    mark("lump", f"(coalesce(payee, '') = '' OR regexp_matches(upper(payee), '{LUMP}'))")
    mark("self", "sched <> 'S635-C' AND left(nk(payee), 14) = left(nk(filer), 14)")
    # the same quarter filed twice under two filing numbers: keep the later one
    con.execute("""UPDATE infl_pay SET skip = 'repeat' WHERE skip IS NULL AND id IN (
        SELECT a.id FROM infl_pay a JOIN infl_pay b ON a.filer_id = b.filer_id AND a.thru_date = b.thru_date AND a.sched = b.sched
          AND a.amount = b.amount AND nk(a.payee) = nk(b.payee) AND try_cast(a.filing_id AS BIGINT) < try_cast(b.filing_id AS BIGINT))""")
    con.execute("""UPDATE infl_pay SET skip = 'fee' WHERE skip IS NULL AND id IN (
        SELECT p.id FROM infl_pay p JOIN s.lpay l ON l.filing_id = p.filing_id AND l.cover_form <> 'F625'
          AND p.amount IN (l.period_total, l.fees) AND key(l.employer) = key(p.payee)
        UNION SELECT p.id FROM infl_pay p JOIN s.lpay l ON l.employer_id = p.filer_id AND l.cover_form = 'F625' AND l.thru_date = p.thru_date
          AND p.amount IN (l.period_total, l.fees) JOIN s.filers f ON f.filer_id = l.filer_id AND key(f.name) = key(p.payee))""")
    # a payee that is a committee reporting the same sum from the same giver: the gift is in the graph already
    con.execute("""CREATE TEMP TABLE got AS SELECT filer_id, last, amount, date FROM s.rcpt WHERE amount >= 250
                   UNION ALL SELECT filer_id, last, amount, date FROM s.late WHERE sched = 'F497P1' AND amount >= 250""")
    con.execute("""UPDATE infl_pay SET skip = 'gift' WHERE skip IS NULL AND id IN (
        SELECT p.id FROM infl_pay p JOIN got r ON r.amount = p.amount AND key(r.last) = key(p.filer)
          AND r.date BETWEEN p.from_date - 10 AND p.thru_date + 10
          JOIN names c ON c.filer_id = r.filer_id AND key(c.nm) = key(p.payee)
        UNION SELECT p.id FROM infl_pay p JOIN s.lccm g ON g.filing_id = p.filing_id AND g.amount = p.amount
          AND key(g.recipient) = key(p.payee))""")
    # a ballot measure or issue committee that lobbies too lists the payment on both kinds of report
    con.execute("""UPDATE infl_pay SET skip = 'campaign' WHERE skip IS NULL AND id IN (
        SELECT p.id FROM infl_pay p JOIN s.expn e ON e.amount = p.amount AND e.amount >= 250 AND key(e.last) = key(p.payee)
          JOIN names c ON c.filer_id = e.filer_id AND key(c.nm) = key(p.filer) JOIN s.cvr v ON v.filing_id = e.filing_id
        WHERE coalesce(e.date, v.thru_date) BETWEEN p.from_date - 31 AND p.thru_date + 31)""")
    # coalition payments: Form 630 is the payer's report, 635-C the coalition's own, and some payers itemize both ways
    con.execute("""UPDATE infl_pay SET skip = 'coalition' WHERE skip IS NULL AND sched = 'S630' AND id IN (
        SELECT a.id FROM infl_pay a JOIN infl_pay b ON b.sched = 'S640' AND b.skip IS NULL AND b.filing_id = a.filing_id
          AND b.amount = a.amount AND key(a.payee) = key(b.payee))""")
    con.execute("""UPDATE infl_pay SET skip = 'coalition' WHERE skip IS NULL AND sched = 'S635-C' AND id IN (
        SELECT c.id FROM infl_pay c JOIN infl_pay a ON a.sched IN ('S630', 'S640') AND a.skip IS NULL AND a.amount = c.amount
          AND a.thru_date BETWEEN c.thru_date - 100 AND c.thru_date + 100 AND key(a.payee) = key(c.filer) AND key(a.filer) = key(c.payee))""")
    mark("city", r"regexp_matches(nk(filer), '^(CITYOFLOSANGELES|LOSANGELESCITYOF|CITYANDCOUNTYOFSANFRANCISCO|SANFRANCISCOCITY)')")
    con.execute(f"""CREATE TABLE infl_year AS
        WITH m AS (SELECT c.filing_id, c.filer_id, trim(concat_ws(' ', c.first, c.last)) nm, c.thru_date,
                     max({num('x.AMOUNT_A')}) FILTER (WHERE x.FORM_TYPE = 'F635' AND x.LINE_ITEM = 'A') payroll,
                     max({num('x.AMOUNT_A')}) FILTER (WHERE x.FORM_TYPE = 'F635' AND x.LINE_ITEM = 'E') puc,
                     max({num('x.AMOUNT_A')}) FILTER (WHERE x.FORM_TYPE = 'S640' AND x.LINE_ITEM = '1') overhead,
                     max({num('x.AMOUNT_A')}) FILTER (WHERE x.FORM_TYPE = 'S640' AND x.LINE_ITEM = '3') small
                   FROM {R('SMRY_CD')} x JOIN s.lcvr c ON c.filing_id = x.FILING_ID AND c.amend_id = try_cast(x.AMEND_ID AS INT)
                   WHERE x.FORM_TYPE IN ('F635', 'S640') GROUP BY ALL),
             i AS (SELECT filing_id, sum(amount) itemized, sum(amount) FILTER (WHERE skip = 'staff') staff
                   FROM infl_pay WHERE sched = 'S640' GROUP BY 1)
        SELECT m.filer_id, any_value(nm) filer, year(thru_date) yr, sum(payroll) inhouse_lobbyists, sum(overhead) overhead,
               sum(small) small_payments, sum(itemized) itemized, sum(staff) itemized_staff, sum(puc) puc,
               arg_max(m.filing_id, thru_date) last_filing
        FROM m LEFT JOIN i USING (filing_id) GROUP BY m.filer_id, year(thru_date)
        HAVING coalesce(sum(payroll), 0) + coalesce(sum(overhead), 0) + coalesce(sum(small), 0) + coalesce(sum(itemized), 0)
               + coalesce(sum(puc), 0) > 0""")
    for r in con.execute("SELECT sched, coalesce(skip, 'LOAD'), count(*), round(sum(amount)) FROM infl_pay GROUP BY 1, 2 ORDER BY 1, 4 DESC").fetchall():
        log("infl_pay", *r)


def loans(con, R, n, cid):
    con.execute(f"""CREATE TEMP TABLE l AS
        SELECT row_number() OVER () AS id, x.FILING_ID AS filing_id, x.FORM_TYPE AS sched, c.filer_id, c.filer_name,
               nullif(trim(x.ENTITY_CD), '') AS ecd, trim(x.LNDR_NAML) AS last, nullif(trim(x.LNDR_NAMF), '') AS first,
               upper(trim(x.LOAN_CITY)) AS city, upper(trim(x.LOAN_ST)) AS st, nullif({cid('x.CMTE_ID')}, '') AS cmte,
               {D('x.LOAN_DATE1')} AS made, {D('x.LOAN_DATE2')} AS due, coalesce({num('x.LOAN_AMT1')}, 0) AS lent,
               coalesce({num('x.LOAN_AMT2')}, 0) AS bal, coalesce({num('x.LOAN_AMT5')}, 0) AS repaid,
               coalesce({num('x.LOAN_AMT6')}, 0) AS forgiven, coalesce({num('x.LOAN_AMT7')}, 0) AS interest,
               {num('x.LOAN_AMT8')} AS orig, c.from_date, c.thru_date, c.cand_last
        FROM {R('LOAN_CD')} x JOIN s.cvr c ON c.filing_id = x.FILING_ID AND c.amend_id = try_cast(x.AMEND_ID AS INT)
        WHERE x.FORM_TYPE IN ('B1', 'H') AND coalesce(x.MEMO_CODE, '') <> 'X' AND trim(x.LNDR_NAML) <> ''""")
    con.execute("UPDATE l SET cmte = m.cid FROM idmap m WHERE m.id = l.cmte")
    for sch, what in (("B1", "Schedule B1 lent / line 1"), ("H", "Schedule H lent / line 1")):
        a = n(f"SELECT sum(lent) FROM l WHERE sched = '{sch}'")[0]
        b = n(f"""SELECT sum(a) FROM (SELECT x.FILING_ID, max({num('x.AMOUNT_A')}) a FROM {R('SMRY_CD')} x
                  JOIN s.cvr c ON c.filing_id = x.FILING_ID AND c.amend_id = try_cast(x.AMEND_ID AS INT)
                  WHERE x.FORM_TYPE = '{sch}' AND x.LINE_ITEM = '1' GROUP BY 1)""")[0]
        con.execute("INSERT INTO checks VALUES (?, ?, ?)", [what, a, b])
    # A loan stays on every report until it is paid off. "Lent this period" is sometimes repeated on the next report,
    # or on a second report of the same period: keep the first one that covers the day the loan was made.
    con.execute("""UPDATE l SET lent = 0 WHERE lent > 0 AND id IN (
        SELECT a.id FROM l a JOIN l b ON a.filer_id = b.filer_id AND a.sched = b.sched AND a.made = b.made AND a.lent = b.lent
          AND nk(a.last) = nk(b.last) AND nk(a.first) = nk(b.first) AND b.made BETWEEN b.from_date AND b.thru_date
          AND a.filing_id <> b.filing_id AND try_cast(b.filing_id AS BIGINT) < try_cast(a.filing_id AS BIGINT))""")
    con.execute("""CREATE TEMP TABLE one AS
        WITH f AS (SELECT sched, filer_id, any_value(filer_name) nm, left(nk(last), 6) k, left(nk(first), 3) k1, made, any_value(last) last, any_value(first) first,
                     any_value(ecd) ecd, any_value(city) city, any_value(st) st, max(cmte) cmte, max(due) due, sum(lent) lent, sum(repaid) repaid,
                     sum(forgiven) forgiven, sum(interest) interest, sum(orig) orig, sum(bal) bal, filing_id, thru_date,
                     bool_or(cand_last IS NOT NULL AND starts_with(nk(last), nk(cand_last))) own
                   FROM l GROUP BY sched, filer_id, left(nk(last), 6), left(nk(first), 3), made, filing_id, thru_date)
        SELECT row_number() OVER () AS id, sched, filer_id, any_value(nm) filer, any_value(last) last, any_value(first) first,
               any_value(ecd) ecd, any_value(city) city, any_value(st) st, max(cmte) cmte, made, max(due) due,
               sum(lent) lent, max(orig) orig, sum(repaid) repaid, sum(forgiven) forgiven, sum(interest) interest,
               arg_max(bal, thru_date) owed, coalesce(arg_min(filing_id, thru_date) FILTER (WHERE lent > 0), min(filing_id)) filing_id,
               arg_max(filing_id, thru_date) last_filing, max(thru_date) last_report, bool_or(own) own
        FROM f GROUP BY sched, filer_id, k, k1, made""")
    # a lender written another way on a later report ("FBG ENTERPRISES OPCO") shows the loan again with nothing lent
    con.execute("""CREATE TEMP TABLE again AS SELECT a.id a, min(b.id) b FROM one a JOIN one b ON a.sched = b.sched AND a.filer_id = b.filer_id
          AND a.made = b.made AND a.orig = b.orig AND a.lent = 0 AND b.lent > 0 GROUP BY 1""")
    con.execute("""UPDATE one SET repaid = one.repaid + x.r, forgiven = one.forgiven + x.f, interest = one.interest + x.i,
          owed = CASE WHEN x.t > one.last_report THEN x.o ELSE one.owed END, last_report = greatest(one.last_report, x.t)
        FROM (SELECT b, sum(repaid) r, sum(forgiven) f, sum(interest) i, max(last_report) t, arg_max(owed, last_report) o
              FROM again JOIN one ON one.id = again.a GROUP BY b) x WHERE one.id = x.b""")
    con.execute("DELETE FROM one WHERE id IN (SELECT a FROM again)")
    con.execute("""CREATE TABLE loans AS
        SELECT id, sched, CASE sched WHEN 'B1' THEN filer_id ELSE cmte END AS borrower_id,
               CASE sched WHEN 'B1' THEN filer ELSE last END AS borrower,
               CASE sched WHEN 'B1' THEN cmte ELSE filer_id END AS lender_id,
               CASE sched WHEN 'B1' THEN last ELSE filer END AS lender_last, CASE sched WHEN 'B1' THEN first END AS lender_first,
               CASE sched WHEN 'B1' THEN ecd ELSE 'COM' END AS lender_code, city, st, made, due,
               CASE WHEN lent > 0 THEN lent ELSE orig END AS amount, lent AS lent_since_2019, repaid, forgiven, interest, owed,
               own AS own_money, made < DATE '2019-01-01' AS before_2019, false AS both_sides, filing_id, last_filing, last_report
        FROM one WHERE lent > 0 OR orig > 0""")
    # what the lending committee reported (Schedule H) and the borrower did too (Schedule B1)
    con.execute("""CREATE TEMP TABLE pair AS SELECT h.id h, b.id b FROM loans h JOIN loans b ON h.sched = 'H' AND b.sched = 'B1'
          AND h.borrower_id = b.borrower_id AND abs(h.amount - b.amount) < 1 AND abs(datediff('day', h.made, b.made)) <= 10""")
    con.execute("UPDATE loans SET both_sides = true WHERE id IN (SELECT b FROM pair)")
    con.execute("DELETE FROM loans WHERE id IN (SELECT h FROM pair)")
    # A major donor's Form 461 is the only state record of a loan to a committee that reports elsewhere (a city race).
    con.execute("""INSERT INTO loans SELECT 100000 + row_number() OVER (), 'F461', e.payee_cmte_id, trim(concat_ws(' ', e.first, e.last)), e.filer_id, c.nm,
               NULL, 'OTH', e.city, e.st, e.date, NULL, e.amount, e.amount, NULL, NULL, NULL, NULL, false, false, false, e.filing_id, e.filing_id, NULL
        FROM (SELECT DISTINCT ON (filer_id, last, amount, date, rowid) * FROM s.expn) e JOIN names c ON c.filer_id = e.filer_id
        WHERE e.code = 'LON' AND NOT regexp_matches(upper(coalesce(e.descr, '')), 'FORGIV') AND e.amount > 0
          AND NOT EXISTS (SELECT 1 FROM l b WHERE b.sched = 'B1' AND b.filer_id = e.payee_cmte_id)""")
    # The same loans among the lines the graph loads as gifts and payments: a 24-hour report (Form 497) covers loans too,
    # and a major donor's Form 461 lists them under code LON.
    con.execute("""CREATE TABLE loan_dupes AS
        WITH one AS (SELECT * FROM l WHERE sched = 'B1' AND lent > 0),
        c AS (SELECT t.rowid rid, t.filing_id, t.filer_id, t.last, t.amount, t.date, key(t.last) k, b.id
              FROM s.late t JOIN one b ON t.sched = 'F497P1' AND b.filer_id = t.filer_id AND b.lent = t.amount AND
                ((abs(datediff('day', t.date, b.made)) <= 5 AND left(nk(b.last), 6) = left(nk(t.last), 6))
                 OR (t.amount >= 25000 AND abs(datediff('day', t.date, b.made)) <= 3))),
        lines AS (SELECT DISTINCT rid, filing_id, filer_id, last, amount, date, k FROM c),
        have AS (SELECT filer_id, amount, k, count(DISTINCT id) n FROM c GROUP BY 1, 2, 3)
        SELECT 'late' AS tbl, filing_id, filer_id, last, amount, date FROM (
            SELECT lines.*, have.n, row_number() OVER (PARTITION BY filer_id, amount, k ORDER BY date, rid) rk
            FROM lines JOIN have USING (filer_id, amount, k)) WHERE rk <= n""")
    con.execute("""INSERT INTO loan_dupes
        SELECT DISTINCT 'late', t.filing_id, t.filer_id, t.last, t.amount, t.date FROM s.late t
          JOIN l b ON t.sched = 'F497P2' AND b.sched = 'B1' AND b.filer_id = t.other_cmte_id AND b.lent = t.amount
           AND abs(datediff('day', t.date, b.made)) <= 5
        UNION ALL SELECT DISTINCT 'rcpt', t.filing_id, t.filer_id, t.last, t.amount, t.date FROM s.rcpt t
          JOIN l b ON t.sched = 'F496P3' AND b.sched = 'B1' AND b.filer_id = t.filer_id AND b.lent = t.amount
           AND abs(datediff('day', t.date, b.made)) <= 5 AND left(nk(b.last), 6) = left(nk(t.last), 6)
        UNION ALL SELECT 'expn', filing_id, filer_id, last, amount, date FROM s.expn WHERE code = 'LON'""")
    for r in con.execute("SELECT sched, before_2019, count(*), round(sum(amount)), round(sum(repaid)), round(sum(forgiven)), round(sum(owed)) "
                         "FROM loans GROUP BY 1, 2 ORDER BY 1, 2").fetchall():
        log("loans (sched, made before 2019, n, $, repaid, forgiven, owed)", *r)
    for r in con.execute("SELECT tbl, count(*), round(sum(amount)) FROM loan_dupes GROUP BY 1").fetchall():
        log("loan_dupes", *r)


def sub_payments(con, R, n):
    con.execute(f"""CREATE TEMP TABLE g AS
        SELECT x.FILING_ID AS filing_id, c.filer_id, c.filer_name AS committee, trim(x.AGENT_NAML) AS agent_last,
               nullif(trim(x.AGENT_NAMF), '') AS agent_first, nullif(trim(x.ENTITY_CD), '') AS ecd, trim(x.PAYEE_NAML) AS last,
               nullif(trim(x.PAYEE_NAMF), '') AS first, upper(trim(x.PAYEE_CITY)) AS city, upper(trim(x.PAYEE_ST)) AS st,
               {num('x.AMOUNT')} AS amount, coalesce({D('x.EXPN_DATE')}, c.thru_date) AS date,
               nullif(trim(x.EXPN_CODE), '') AS code, nullif(trim(x.EXPN_DSCR), '') AS descr, x.MEMO_CODE AS memo
        FROM {R('EXPN_CD')} x JOIN s.cvr c ON c.filing_id = x.FILING_ID AND c.amend_id = try_cast(x.AMEND_ID AS INT)
        WHERE x.FORM_TYPE = 'G' AND trim(x.PAYEE_NAML) <> ''""")
    # `over`: larger than everything the filing says was spent (one station is given as $65 million on a $55 million report)
    # everything the filing says was spent (Schedule E line 4) or run up (Schedule F): no sub-payment can be larger
    con.execute(f"""CREATE TEMP TABLE spent AS SELECT filing_id, sum(a) a FROM (
        SELECT x.FILING_ID filing_id, max({num('x.AMOUNT_A')}) a FROM {R('SMRY_CD')} x JOIN s.cvr c ON c.filing_id = x.FILING_ID
          AND c.amend_id = try_cast(x.AMEND_ID AS INT) WHERE x.FORM_TYPE = 'E' AND x.LINE_ITEM = '4' GROUP BY 1
        UNION ALL SELECT d.FILING_ID, sum({num('d.AMT_INCUR')} + {num('d.BEG_BAL')}) FROM {R('DEBT_CD')} d JOIN s.cvr c ON c.filing_id = d.FILING_ID
          AND c.amend_id = try_cast(d.AMEND_ID AS INT) GROUP BY 1) GROUP BY 1""")
    con.execute(rf"""CREATE TABLE sub_pay AS
        SELECT g.filing_id, g.filer_id, any_value(committee) committee, any_value(agent_last) agent_last, any_value(agent_first) agent_first,
               any_value(ecd) ecd, any_value(last) last, any_value(first) first, any_value(city) city, any_value(st) st,
               sum(amount) amount, count(*) n, max(date) date, code, max_by(descr, amount) descr,
               CASE WHEN coalesce(nk(any_value(agent_last)), '') = '' THEN 'no agent named'
                    WHEN nk(any_value(agent_last)) = nk(any_value(last)) THEN 'self'
                    WHEN regexp_matches(upper(any_value(agent_last)), 'ALLOCATED|FEDERAL( PARTY| ACC|$)') THEN 'allocation'
                    WHEN regexp_matches(upper(any_value(agent_last)), '{CARDS}') THEN 'card'
                    WHEN max(amount) >= 100000 AND max(amount) > any_value(s.a) THEN 'over'
                    WHEN sum(amount) <= 0 THEN 'zero' END AS skip
        FROM g LEFT JOIN spent s ON s.filing_id = g.filing_id WHERE coalesce(memo, '') <> 'X' AND amount IS NOT NULL
        GROUP BY g.filing_id, g.filer_id, nk(agent_last), nk(agent_first), nk(last), nk(first), code""")
    # lines the committee also itemizes on Schedule E: that payment is in the graph from the committee
    con.execute("""UPDATE sub_pay SET skip = 'on E' WHERE skip IS NULL AND EXISTS (SELECT 1 FROM s.expn e
        WHERE e.sched = 'E' AND e.filing_id = sub_pay.filing_id AND e.amount = sub_pay.amount AND key(e.last) = key(sub_pay.last))""")
    con.execute("""UPDATE sub_pay SET skip = 'repeat' WHERE skip IS NULL AND EXISTS (SELECT 1 FROM sub_pay b WHERE b.skip IS NULL
        AND b.filer_id = sub_pay.filer_id AND nk(b.agent_last) = nk(sub_pay.agent_last) AND nk(b.last) = nk(sub_pay.last)
        AND b.amount = sub_pay.amount AND b.amount >= 1000 AND b.date = sub_pay.date
        AND try_cast(b.filing_id AS BIGINT) < try_cast(sub_pay.filing_id AS BIGINT))""")
    # A consultant pays a media buyer, who pays the stations: the second line is the same money one step further on.
    con.execute("ALTER TABLE sub_pay ADD COLUMN step INTEGER")
    con.execute("""UPDATE sub_pay SET step = CASE WHEN EXISTS (SELECT 1 FROM sub_pay b WHERE b.skip IS NULL AND b.filer_id = sub_pay.filer_id
        AND key(b.last) = key(sub_pay.agent_last) AND key(b.agent_last) <> key(sub_pay.agent_last)) THEN 2 ELSE 1 END""")
    for r in con.execute("SELECT coalesce(skip, 'LOAD'), step, count(*), sum(n), round(sum(amount)) FROM sub_pay GROUP BY 1, 2 "
                         "ORDER BY 5 DESC").fetchall():
        log("sub_pay", *r)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("stage")
    s.add_argument("raw", help="folder of cleaned CAL-ACCESS .TSV files")
    s.add_argument("out")
    s.add_argument("--stage", required=True, help="stage.duckdb from influence.stage_calaccess")
    a = ap.parse_args(argv)
    stage(a.raw, a.out, a.stage)


if __name__ == "__main__":
    sys.exit(main())
