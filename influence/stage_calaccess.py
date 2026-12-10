"""Stage the CAL-ACCESS raw export into a compact DuckDB file the graph builder reads.

Usage:
  python -m influence.stage_calaccess RAW_DIR stage.duckdb [--since 2019-01-01] [--lobby-since 2015-01-01]

RAW_DIR holds the .TSV files from https://campaignfinance.cdn.sos.ca.gov/dbwebexport.zip
(CalAccess/DATA), cleaned to UTF-8 without carriage returns:

  for f in DATA/*.TSV; do iconv -f utf-8 -t utf-8 -c "$f" | tr -d '\\r' > CLEAN/$(basename $f); done

Rules applied here so the graph never double counts:
- Only the latest amendment of each filing is kept (amendments replace the whole filing).
- Contributions come from the recipient's side (Form 460 Schedules A and C, Form 496 part 3).
  Late reports (Form 497) are added only when no matching 460 line exists.
- Payments come from Form 460 Schedule E. Contributions a committee reports making (code CTB)
  are skipped when the recipient is a California committee, because the recipient reports them.
- Independent expenditures come from Form 496 (24-hour reports), the only form that names the
  target candidate or measure on every line.
- Lobbying contributions (Forms 615/625/635) are kept only when the recipient side has no match.
- Committees registered before the current system have two ids: the one on their own reports and an
  internal one. Donors write either, so every committee id is mapped to the one that files reports
  (see link_committee_ids); otherwise one committee splits in two and its gifts are counted twice.
"""
import argparse, os, sys, time

import duckdb


def reader(raw, name):
    return (f"read_csv('{os.path.join(raw, name)}.TSV', delim='\t', quote='', escape='', header=true,"
            f" all_varchar=true, ignore_errors=true, null_padding=true, parallel=true)")


def D(col):
    return f"try_strptime(split_part({col}, ' ', 1), '%m/%d/%Y')::DATE"


def num(col):
    return f"try_cast(replace({col}, ',', '') AS DOUBLE)"


def stage(raw, out, since="2019-01-01", lobby_since="2015-01-01", log=print):
    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)
    con.execute("SET preserve_insertion_order=false")
    R = lambda n: reader(raw, n)
    steps = []

    def run(label, sql):
        t = time.time()
        con.execute(sql)
        n = con.execute(f"SELECT COUNT(*) FROM {label}").fetchone()[0]
        log(f"{label:18} {n:>12,} rows  {time.time() - t:6.1f}s")

    def norm_ids(t, col):
        """Committee ids are typed by hand ("FPPC 1380", "1436851.0", "#1403015"): normalize, map through xref."""
        e = f"regexp_replace(regexp_replace(upper(trim({col})), '^(FPPC|ID|NO)?[ #:.]*', ''), '[.]0$', '')"
        con.execute(f"""UPDATE {t} SET {col} = coalesce((SELECT x.filer_id FROM xref x WHERE x.xref_id = {e} LIMIT 1), {e})
                        WHERE {col} IS NOT NULL""")

    # ---------------- filers -----------------
    run("filers", f"""CREATE TABLE filers AS
        SELECT FILER_ID AS filer_id, any_value(XREF_FILER_ID) AS xref,
               arg_max(trim(concat_ws(' ', nullif(trim(NAMT),''), nullif(trim(NAMF),''), trim(NAML), nullif(trim(NAMS),''))), {D('EFFECT_DT')}) AS name,
               arg_max(trim(NAML), {D('EFFECT_DT')}) AS naml, arg_max(trim(NAMF), {D('EFFECT_DT')}) AS namf,
               arg_max(CITY, {D('EFFECT_DT')}) AS city, arg_max(ST, {D('EFFECT_DT')}) AS st,
               string_agg(DISTINCT FILER_TYPE, '|') AS types, max({D('EFFECT_DT')}) AS last_effect
        FROM {R('FILERNAME_CD')} WHERE FILER_ID IS NOT NULL GROUP BY FILER_ID""")
    run("xref", f"""CREATE TABLE xref AS SELECT DISTINCT trim(XREF_ID) AS xref_id, FILER_ID AS filer_id
        FROM {R('FILER_XREF_CD')} WHERE XREF_ID IS NOT NULL
        UNION SELECT DISTINCT trim(xref), filer_id FROM filers WHERE xref IS NOT NULL AND xref <> ''""")
    run("filer_links", f"""CREATE TABLE filer_links AS
        SELECT FILER_ID_A AS a, FILER_ID_B AS b, try_cast(LINK_TYPE AS INT) AS link_type,
               try_cast(SESSION_ID AS INT) AS session, ACTIVE_FLG AS active,
               {D('EFFECT_DT')} AS effect, {D('TERMINATION_DT')} AS ended
        FROM {R('FILER_LINKS_CD')}
        WHERE abs(try_cast(LINK_TYPE AS INT)) IN (12001,12002,12004,12005,12008,12011,12019,12015,12018)""")

    # ---------------- campaign covers (latest amendment) -----------------
    run("cvr", f"""CREATE TABLE cvr AS
        SELECT * FROM (
          SELECT FILING_ID AS filing_id, try_cast(AMEND_ID AS INT) AS amend_id, FORM_TYPE AS form,
                 FILER_ID AS filer_id, trim(concat_ws(' ', nullif(trim(FILER_NAMF),''), trim(FILER_NAML))) AS filer_name,
                 ENTITY_CD AS entity_cd, CMTTE_TYPE AS cmtte_type,
                 {D('RPT_DATE')} AS rpt_date, {D('FROM_DATE')} AS from_date, {D('THRU_DATE')} AS thru_date,
                 {D('ELECT_DATE')} AS elect_date,
                 trim(CAND_NAML) AS cand_last, trim(CAND_NAMF) AS cand_first, OFFICE_CD AS office_cd,
                 OFFIC_DSCR AS office_dscr, DIST_NO AS dist_no, SUP_OPP_CD AS sup_opp,
                 BAL_NAME AS bal_name, BAL_NUM AS bal_num, CAND_ID AS cand_id, BAL_ID AS bal_id,
                 row_number() OVER (PARTITION BY FILING_ID ORDER BY try_cast(AMEND_ID AS INT) DESC) AS rk
          FROM {R('CVR_CAMPAIGN_DISCLOSURE_CD')})
        WHERE rk = 1 AND coalesce(thru_date, rpt_date) >= DATE '{since}'""")

    # Summary pages, used by influence.audit to prove the itemized lines add up to what was reported.
    run("smry", f"""CREATE TABLE smry AS
        SELECT m.FILING_ID AS filing_id, c.filer_id, m.FORM_TYPE AS sched, try_cast(m.LINE_ITEM AS INT) AS line,
               {num('m.AMOUNT_A')} AS period, {num('m.AMOUNT_B')} AS ytd
        FROM {R('SMRY_CD')} m JOIN cvr c ON c.filing_id = m.FILING_ID AND c.amend_id = try_cast(m.AMEND_ID AS INT)
        WHERE m.FORM_TYPE IN ('A', 'C', 'F460')""")

    # ---------------- contributions received -----------------
    run("rcpt", f"""CREATE TABLE rcpt AS
        SELECT r.FILING_ID AS filing_id, c.filer_id, c.form AS cover_form, r.FORM_TYPE AS sched,
               r.TRAN_ID AS tran_id, r.ENTITY_CD AS entity_cd,
               trim(r.CTRIB_NAML) AS last, trim(r.CTRIB_NAMF) AS first, upper(trim(r.CTRIB_CITY)) AS city,
               upper(trim(r.CTRIB_ST)) AS st, left(trim(r.CTRIB_ZIP4), 5) AS zip, trim(r.CTRIB_EMP) AS employer,
               trim(r.CTRIB_OCC) AS occupation, {num('r.AMOUNT')} AS amount, {D('r.RCPT_DATE')} AS date,
               nullif(trim(r.CMTE_ID), '') AS donor_cmte_id,
               trim(r.INTR_NAML) AS intr_last, trim(r.INTR_NAMF) AS intr_first, nullif(trim(r.INTR_CMTEID),'') AS intr_cmte_id,
               r.MEMO_CODE AS memo
        FROM {R('RCPT_CD')} r JOIN cvr c ON c.filing_id = r.FILING_ID AND c.amend_id = try_cast(r.AMEND_ID AS INT)
        WHERE r.FORM_TYPE IN ('A', 'C', 'F496P3', 'A-1')""")
    norm_ids("rcpt", "donor_cmte_id")
    # Each 24-hour IE report (496) re-lists the contributions behind it, so the same gift appears on many 496s.
    con.execute("""DELETE FROM rcpt WHERE sched = 'F496P3' AND rowid NOT IN (
        SELECT min(rowid) FROM rcpt WHERE sched = 'F496P3'
        GROUP BY filer_id, upper(last), upper(coalesce(first, '')), amount, date)""")
    # Form 496 part 3 repeats contributions that the committee also itemizes on its 460.
    con.execute("""DELETE FROM rcpt d WHERE d.sched = 'F496P3' AND EXISTS (
        SELECT 1 FROM rcpt r WHERE r.sched IN ('A','C') AND r.filer_id = d.filer_id AND r.amount = d.amount
          AND upper(r.last) = upper(d.last) AND abs(datediff('day', r.date, d.date)) <= 3)""")
    run("late", f"""CREATE TABLE late AS
        SELECT s.FILING_ID AS filing_id, c.filer_id, s.FORM_TYPE AS sched, s.ENTITY_CD AS entity_cd,
               trim(s.ENTY_NAML) AS last, trim(s.ENTY_NAMF) AS first, upper(trim(s.ENTY_CITY)) AS city,
               upper(trim(s.ENTY_ST)) AS st, trim(s.CTRIB_EMP) AS employer, trim(s.CTRIB_OCC) AS occupation,
               {num('s.AMOUNT')} AS amount, {D('s.CTRIB_DATE')} AS date, nullif(trim(s.CMTE_ID),'') AS other_cmte_id,
               trim(s.CAND_NAML) AS cand_last, trim(s.CAND_NAMF) AS cand_first
        FROM {R('S497_CD')} s JOIN cvr c ON c.filing_id = s.FILING_ID AND c.amend_id = try_cast(s.AMEND_ID AS INT)""")
    norm_ids("late", "other_cmte_id")
    # Late contributions received that the committee never itemized on a 460 later.
    # A late contribution is the same gift as a 460 line when amount and date (within 3 days) agree and the
    # donor agrees by committee id, exact name, or the first two words of the name ("Facebook, Inc.(Corporation)"
    # = "Facebook, Inc."). Everything else is kept, including gifts the committee never itemized later.
    k2 = lambda c: f"regexp_extract(regexp_replace(upper({c}), '[^A-Z0-9 ]', ' ', 'g'), '^\\s*(\\S+\\s+\\S+|\\S+)', 1)"
    con.execute(f"""DELETE FROM late l WHERE l.sched = 'F497P1' AND EXISTS (
        SELECT 1 FROM rcpt r WHERE r.filer_id = l.filer_id AND r.amount = l.amount
          AND abs(datediff('day', r.date, l.date)) <= 3
          AND (upper(r.last) = upper(l.last) OR (r.donor_cmte_id IS NOT NULL AND r.donor_cmte_id = l.other_cmte_id)
               OR (regexp_replace({k2('r.last')}, '\\s+', ' ', 'g') = regexp_replace({k2('l.last')}, '\\s+', ' ', 'g')
                   AND coalesce(regexp_extract(r.last, '[0-9]+'), '') = coalesce(regexp_extract(l.last, '[0-9]+'), ''))))""")
    # Late contributions made (P2) are the giver's side; drop them where the recipient reported it.
    con.execute("""DELETE FROM late l WHERE l.sched = 'F497P2' AND l.other_cmte_id IS NOT NULL AND EXISTS (
        SELECT 1 FROM rcpt r WHERE r.filer_id = l.other_cmte_id AND r.amount = l.amount
          AND abs(datediff('day', r.date, l.date)) <= 3)""")
    log(f"late (deduped)     {con.execute('SELECT COUNT(*) FROM late').fetchone()[0]:>12,} rows")

    # ---------------- payments -----------------
    run("expn", f"""CREATE TABLE expn AS
        SELECT e.FILING_ID AS filing_id, c.filer_id, e.FORM_TYPE AS sched, e.ENTITY_CD AS entity_cd,
               trim(e.PAYEE_NAML) AS last, trim(e.PAYEE_NAMF) AS first, upper(trim(e.PAYEE_CITY)) AS city,
               upper(trim(e.PAYEE_ST)) AS st, {num('e.AMOUNT')} AS amount, {D('e.EXPN_DATE')} AS date,
               nullif(trim(e.EXPN_CODE), '') AS code, trim(e.EXPN_DSCR) AS descr,
               nullif(trim(e.CMTE_ID), '') AS payee_cmte_id,
               trim(e.CAND_NAML) AS cand_last, trim(e.CAND_NAMF) AS cand_first, e.SUP_OPP_CD AS sup_opp,
               trim(e.BAL_NAME) AS bal_name, trim(e.AGENT_NAML) AS agent_last, trim(e.AGENT_NAMF) AS agent_first,
               e.MEMO_CODE AS memo
        FROM {R('EXPN_CD')} e JOIN cvr c ON c.filing_id = e.FILING_ID AND c.amend_id = try_cast(e.AMEND_ID AS INT)
        WHERE e.FORM_TYPE IN ('E', 'F461P5', 'F465P3', 'F450P5')""")
    norm_ids("expn", "payee_cmte_id")
    # Conduits (ActBlue, WinRed) pass earmarked money through; the recipients report the real donors.
    con.execute("CREATE TABLE conduits AS SELECT filer_id, name FROM filers WHERE regexp_matches(upper(name), '^(ACTBLUE|WINRED)')")
    con.execute("DELETE FROM expn WHERE filer_id IN (SELECT filer_id FROM conduits)")
    con.execute("DELETE FROM rcpt WHERE filer_id IN (SELECT filer_id FROM conduits)")
    # Money given to a committee that files its own reports is counted once, from the recipient's side.
    con.execute("""DELETE FROM expn e WHERE e.code IN ('CTB','MON','IKD','TSF') AND e.payee_cmte_id IS NOT NULL
                   AND e.payee_cmte_id IN (SELECT DISTINCT filer_id FROM rcpt)""")
    log(f"expn (deduped)     {con.execute('SELECT COUNT(*) FROM expn').fetchone()[0]:>12,} rows")

    # ---------------- independent expenditures (Form 496) -----------------
    run("ie", f"""CREATE TABLE ie AS
        SELECT s.FILING_ID AS filing_id, c.filer_id, c.filer_name, c.cand_last, c.cand_first, c.office_cd,
               c.office_dscr, c.dist_no, c.sup_opp, c.bal_name, c.bal_num, c.elect_date,
               {num('s.AMOUNT')} AS amount, {D('s.EXP_DATE')} AS date, trim(s.EXPN_DSCR) AS descr
        FROM {R('S496_CD')} s JOIN cvr c ON c.filing_id = s.FILING_ID AND c.amend_id = try_cast(s.AMEND_ID AS INT)
        WHERE c.form = 'F496'""")

    # ---------------- lobbying -----------------
    run("lreg", f"""CREATE TABLE lreg AS
        SELECT * FROM (
          SELECT FILING_ID AS filing_id, try_cast(AMEND_ID AS INT) AS amend_id, FORM_TYPE AS form,
                 FILER_ID AS filer_id, ENTITY_CD AS entity_cd, trim(FILER_NAML) AS last, trim(FILER_NAMF) AS first,
                 trim(FIRM_NAME) AS firm_name, upper(trim(BUS_CITY)) AS city, try_cast(LS_BEG_YR AS INT) AS beg_yr,
                 try_cast(LS_END_YR AS INT) AS end_yr, {D('RPT_DATE')} AS rpt_date, {D('EFF_DATE')} AS eff_date,
                 trim(DESCRIP_1) AS descrip, trim(IND_DESCR) AS ind_descr, trim(BUS_DESCR) AS bus_descr,
                 trim(LOBBY_INT) AS lobby_int, trim(A_B_NAME) AS a_b_name,
                 row_number() OVER (PARTITION BY FILING_ID ORDER BY try_cast(AMEND_ID AS INT) DESC) AS rk
          FROM {R('CVR_REGISTRATION_CD')})
        WHERE rk = 1 AND coalesce(end_yr, 9999) >= year(DATE '{lobby_since}')""")
    run("lcvr", f"""CREATE TABLE lcvr AS
        SELECT * FROM (
          SELECT FILING_ID AS filing_id, try_cast(AMEND_ID AS INT) AS amend_id, FORM_TYPE AS form,
                 FILER_ID AS filer_id, ENTITY_CD AS entity_cd, trim(FILER_NAML) AS last, trim(FILER_NAMF) AS first,
                 {D('FROM_DATE')} AS from_date, {D('THRU_DATE')} AS thru_date, trim(FIRM_NAME) AS firm_name,
                 nullif(trim(FIRM_ID),'') AS firm_id, trim(LBY_ACTVTY) AS activity,
                 row_number() OVER (PARTITION BY FILING_ID ORDER BY try_cast(AMEND_ID AS INT) DESC) AS rk
          FROM {R('CVR_LOBBY_DISCLOSURE_CD')})
        WHERE rk = 1 AND thru_date >= DATE '{lobby_since}'""")
    run("lemp", f"""CREATE TABLE lemp AS
        SELECT l.FILING_ID AS filing_id, r.filer_id AS firm_id, r.beg_yr, r.end_yr, l.FORM_TYPE AS form,
               nullif(trim(l.CLIENT_ID),'') AS client_id, trim(l.CLI_NAML) AS client, upper(trim(l.CLI_CITY)) AS city,
               {D('l.EFF_DATE')} AS eff_date, trim(l.AGENCYLIST) AS agencies, trim(l.DESCRIP) AS descr,
               nullif(trim(l.SUBFIRM_ID),'') AS subfirm_id, trim(l.SUB_NAME) AS subfirm
        FROM {R('LEMP_CD')} l JOIN lreg r ON r.filing_id = l.FILING_ID AND r.amend_id = try_cast(l.AMEND_ID AS INT)""")
    run("lpay", f"""CREATE TABLE lpay AS
        SELECT p.FILING_ID AS filing_id, c.filer_id, c.form AS cover_form, p.FORM_TYPE AS sched, c.from_date, c.thru_date,
               trim(p.EMPLR_NAML) AS employer, upper(trim(p.EMPLR_CITY)) AS city, nullif(trim(p.EMPLR_ID),'') AS employer_id,
               trim(p.LBY_ACTVTY) AS activity, {num('p.FEES_AMT')} AS fees, {num('p.REIMB_AMT')} AS reimb,
               {num('p.ADVAN_AMT')} AS advance, {num('p.PER_TOTAL')} AS period_total
        FROM {R('LPAY_CD')} p JOIN lcvr c ON c.filing_id = p.FILING_ID AND c.amend_id = try_cast(p.AMEND_ID AS INT)""")
    run("lexp", f"""CREATE TABLE lexp AS
        SELECT x.FILING_ID AS filing_id, c.filer_id, c.form AS cover_form, x.FORM_TYPE AS sched,
               trim(concat_ws(' ', nullif(trim(x.PAYEE_NAMF),''), trim(x.PAYEE_NAML))) AS payee, upper(trim(x.PAYEE_CITY)) AS city,
               trim(x.BENE_NAME) AS beneficiary, trim(x.BENE_POSIT) AS position, {num('x.BENE_AMT')} AS bene_amount,
               trim(x.EXPN_DSCR) AS descr, {D('x.EXPN_DATE')} AS date, {num('x.AMOUNT')} AS amount
        FROM {R('LEXP_CD')} x JOIN lcvr c ON c.filing_id = x.FILING_ID AND c.amend_id = try_cast(x.AMEND_ID AS INT)""")
    run("lccm", f"""CREATE TABLE lccm AS
        SELECT x.FILING_ID AS filing_id, c.filer_id, c.form AS cover_form, x.FORM_TYPE AS sched,
               trim(concat_ws(' ', nullif(trim(x.RECIP_NAMF),''), trim(x.RECIP_NAML))) AS recipient,
               nullif(trim(x.RECIP_ID),'') AS recip_id,
               trim(concat_ws(' ', nullif(trim(x.CTRIB_NAMF),''), trim(x.CTRIB_NAML))) AS contributor,
               {D('x.CTRIB_DATE')} AS date, {num('x.AMOUNT')} AS amount
        FROM {R('LCCM_CD')} x JOIN lcvr c ON c.filing_id = x.FILING_ID AND c.amend_id = try_cast(x.AMEND_ID AS INT)""")
    norm_ids("lccm", "recip_id")
    con.execute("""DELETE FROM lccm l WHERE l.recip_id IS NOT NULL AND EXISTS (
        SELECT 1 FROM rcpt r WHERE r.filer_id = l.recip_id AND r.amount = l.amount AND abs(datediff('day', r.date, l.date)) <= 5)""")
    log(f"lccm (deduped)     {con.execute('SELECT COUNT(*) FROM lccm').fetchone()[0]:>12,} rows")
    run("loth", f"""CREATE TABLE loth AS
        SELECT x.FILING_ID AS filing_id, c.filer_id, c.form AS cover_form, trim(x.FIRM_NAME) AS firm,
               upper(trim(x.FIRM_CITY)) AS city, trim(x.SUBJ_NAML) AS subject, {D('x.PMT_DATE')} AS date,
               {num('x.AMOUNT')} AS amount
        FROM {R('LOTH_CD')} x JOIN lcvr c ON c.filing_id = x.FILING_ID AND c.amend_id = try_cast(x.AMEND_ID AS INT)""")
    link_committee_ids(con, log)
    con.execute("CREATE TABLE stage_meta AS SELECT ? AS since, ? AS lobby_since, now() AS staged_at", [since, lobby_since])
    con.close()


def link_committee_ids(con, log=print):
    """Map every committee id to the id the committee files under, then drop the giver-side copies of gifts
    the recipient reported. Safe to run again on a staged file."""
    con.execute("""CREATE OR REPLACE TABLE canon AS
        WITH files AS (SELECT DISTINCT filer_id FROM cvr),
             pairs AS (SELECT xref_id a, filer_id b FROM xref UNION SELECT filer_id, xref_id FROM xref)
        SELECT a AS id, min(b) AS cid FROM pairs
        WHERE a IS NOT NULL AND b IN (SELECT filer_id FROM files) AND a NOT IN (SELECT filer_id FROM files)
        GROUP BY a""")
    log(f"canon ids          {con.execute('SELECT COUNT(*) FROM canon').fetchone()[0]:>12,} rows")
    for t, col in (("rcpt", "donor_cmte_id"), ("late", "other_cmte_id"), ("expn", "payee_cmte_id"), ("lccm", "recip_id")):
        n = con.execute(f"UPDATE {t} SET {col} = c.cid FROM canon c WHERE c.id = {t}.{col}").fetchone()[0]
        log(f"  {t}.{col}: {n:,} ids mapped to the filing id")
    # Recipients named without an id: use the id of the one filing committee with exactly that name.
    con.execute("""CREATE OR REPLACE TEMP TABLE uname AS
        WITH fn AS (SELECT DISTINCT filer_id, upper(trim(regexp_replace(filer_name, '[^A-Za-z0-9]+', ' ', 'g'))) nm FROM cvr
                    WHERE filer_name IS NOT NULL)
        SELECT nm, min(filer_id) fid FROM fn GROUP BY nm HAVING count(DISTINCT filer_id) = 1""")
    key = "upper(trim(regexp_replace({}, '[^A-Za-z0-9]+', ' ', 'g')))"
    con.execute(f"""UPDATE late SET other_cmte_id = u.fid FROM uname u
                    WHERE late.sched = 'F497P2' AND late.other_cmte_id IS NULL AND u.nm = {key.format('late.last')}""")
    con.execute(f"""UPDATE expn SET payee_cmte_id = u.fid FROM uname u
                    WHERE expn.code IN ('CTB','MON','IKD','TSF') AND expn.payee_cmte_id IS NULL
                      AND u.nm = {key.format('expn.last')}""")
    before = con.execute("SELECT (SELECT COUNT(*) FROM late), (SELECT COUNT(*) FROM expn), (SELECT COUNT(*) FROM lccm)").fetchone()
    # A late gift made (497 part 2) is the same gift as the recipient's 460 line or its own 497 part 1.
    con.execute("""DELETE FROM late l WHERE l.sched = 'F497P2' AND l.other_cmte_id IS NOT NULL AND (
        EXISTS (SELECT 1 FROM rcpt r WHERE r.filer_id = l.other_cmte_id AND r.amount = l.amount
                AND abs(datediff('day', r.date, l.date)) <= 3)
        OR EXISTS (SELECT 1 FROM late p WHERE p.sched = 'F497P1' AND p.filer_id = l.other_cmte_id AND p.amount = l.amount
                AND abs(datediff('day', p.date, l.date)) <= 3))""")
    # Gifts a committee reports making to a committee that reports its own receipts are counted from the recipient.
    con.execute("""DELETE FROM expn e WHERE e.code IN ('CTB','MON','IKD','TSF') AND e.payee_cmte_id IS NOT NULL
                   AND e.payee_cmte_id IN (SELECT DISTINCT filer_id FROM rcpt)""")
    con.execute("""DELETE FROM lccm l WHERE l.recip_id IS NOT NULL AND EXISTS (
        SELECT 1 FROM rcpt r WHERE r.filer_id = l.recip_id AND r.amount = l.amount AND abs(datediff('day', r.date, l.date)) <= 5)""")
    after = con.execute("SELECT (SELECT COUNT(*) FROM late), (SELECT COUNT(*) FROM expn), (SELECT COUNT(*) FROM lccm)").fetchone()
    log(f"  giver-side duplicates dropped: late {before[0] - after[0]:,}, payments {before[1] - after[1]:,}, "
        f"lobbyist gifts {before[2] - after[2]:,}")


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("raw"); p.add_argument("out")
    p.add_argument("--since", default="2019-01-01"); p.add_argument("--lobby-since", default="2015-01-01")
    a = p.parse_args(argv)
    stage(a.raw, a.out, a.since, a.lobby_since)


if __name__ == "__main__":
    main()
