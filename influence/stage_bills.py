"""Stage bills, authors, legislators and floor votes from the Legislature's pubinfo downloads.

Usage: python -m influence.stage_bills bills.duckdb DIR [DIR ...]

Each DIR holds the .dat tables extracted from one https://downloads.leginfo.legislature.ca.gov/pubinfo_YYYY.zip
(BILL_TBL, BILL_VERSION_TBL, BILL_VERSION_AUTHORS_TBL, BILL_DETAIL_VOTE_TBL, BILL_MOTION_TBL, LEGISLATOR_TBL).
Only each legislator's last floor vote on each bill is kept, which is the vote that decided it.
"""
import os, sys

import duckdb

COLS = {
    "BILL_TBL": ["bill_id", "session_year", "session_num", "measure_type", "measure_num", "measure_state", "chapter_year",
                 "chapter_type", "chapter_session_num", "chapter_num", "latest_bill_version_id", "active_flg", "trans_uid",
                 "trans_update", "current_location", "current_secondary_loc", "current_house", "current_status", "days_31st"],
    "BILL_VERSION_TBL": ["bill_version_id", "bill_id", "version_num", "action_date", "action", "request_num", "subject",
                         "vote_required", "appropriation", "fiscal_committee", "local_program", "substantive_changes",
                         "urgency", "taxlevy", "bill_xml", "active_flg", "trans_uid", "trans_update"],
    "BILL_VERSION_AUTHORS_TBL": ["bill_version_id", "type", "house", "name", "contribution", "committee_members",
                                 "active_flg", "trans_uid", "trans_update", "primary_author_flg"],
    "BILL_DETAIL_VOTE_TBL": ["bill_id", "location_code", "legislator_name", "vote_date_time", "vote_date_seq", "vote_code",
                             "motion_id", "trans_uid", "trans_update", "member_order", "session_date", "speaker"],
    "BILL_MOTION_TBL": ["motion_id", "motion_text", "trans_uid", "trans_update"],
    "LEGISLATOR_TBL": ["district", "session_year", "legislator_name", "house_type", "author_name", "first_name", "last_name",
                       "middle_initial", "name_suffix", "name_title", "web_name_title", "party", "active_flg", "trans_uid",
                       "trans_update", "active_legislator"],
}


def src(d, t):
    cols = ", ".join(f"'{c}': 'VARCHAR'" for c in COLS[t])
    return (f"read_csv('{os.path.join(d, t)}.dat', delim='\t', quote='`', escape='`', header=false, nullstr='NULL',"
            f" columns={{{cols}}}, ignore_errors=true, null_padding=true)")


def stage(out, dirs):
    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)
    for i, d in enumerate(dirs):
        mode = "CREATE TABLE {t} AS" if i == 0 else "INSERT INTO {t}"
        con.execute(mode.format(t="bills") + f"""
            SELECT try_cast(left(b.session_year, 4) AS INT) AS session, b.measure_type AS kind,
                   try_cast(b.measure_num AS INT) AS num, v.subject AS title,
                   concat_ws(' | ', b.current_status, b.measure_state,
                             CASE WHEN b.chapter_num IS NOT NULL THEN 'Chapter ' || b.chapter_num || ', Statutes of ' || b.chapter_year END) AS status,
                   (SELECT a.name FROM {src(d, 'BILL_VERSION_AUTHORS_TBL')} a WHERE a.bill_version_id = b.latest_bill_version_id
                      AND a.contribution = 'LEAD_AUTHOR' LIMIT 1) AS author,
                   b.current_house AS house, b.bill_id
            FROM {src(d, 'BILL_TBL')} b LEFT JOIN {src(d, 'BILL_VERSION_TBL')} v ON v.bill_version_id = b.latest_bill_version_id""")
        con.execute(mode.format(t="legislators") + f"""
            SELECT DISTINCT coalesce(author_name, last_name) AS name, house_type AS house,
                   try_cast(left(session_year, 4) AS INT) AS session,
                   trim(concat_ws(' ', first_name, last_name)) AS full_name, party, district
            FROM {src(d, 'LEGISLATOR_TBL')} WHERE last_name IS NOT NULL""")
        con.execute(mode.format(t="authors") + f"""
            SELECT DISTINCT try_cast(left(b.session_year, 4) AS INT) AS session, b.measure_type AS kind,
                   try_cast(b.measure_num AS INT) AS num, a.name AS author_name,
                   CASE WHEN upper(a.house) LIKE 'S%' THEN 'S' ELSE 'A' END AS house, a.contribution
            FROM {src(d, 'BILL_VERSION_AUTHORS_TBL')} a JOIN {src(d, 'BILL_TBL')} b ON b.latest_bill_version_id = a.bill_version_id
            WHERE a.type = 'Legislator' AND a.contribution = 'LEAD_AUTHOR'""")
        con.execute(mode.format(t="votes") + f"""
            SELECT session, kind, num, name, house, vote_code, vote_date, motion FROM (
              SELECT try_cast(left(b.session_year, 4) AS INT) AS session, b.measure_type AS kind,
                     try_cast(b.measure_num AS INT) AS num, v.legislator_name AS name, left(v.location_code, 1) AS house,
                     v.vote_code, try_cast(v.vote_date_time AS TIMESTAMP)::DATE AS vote_date, m.motion_text AS motion,
                     row_number() OVER (PARTITION BY v.bill_id, v.legislator_name, left(v.location_code, 1)
                                        ORDER BY try_cast(v.vote_date_time AS TIMESTAMP) DESC, try_cast(v.vote_date_seq AS INT) DESC) AS rk
              FROM {src(d, 'BILL_DETAIL_VOTE_TBL')} v JOIN {src(d, 'BILL_TBL')} b ON b.bill_id = v.bill_id
              LEFT JOIN {src(d, 'BILL_MOTION_TBL')} m ON m.motion_id = v.motion_id
              WHERE v.location_code IN ('AFLOOR', 'SFLOOR'))
            WHERE rk = 1""")
        for t in ("bills", "legislators", "authors", "votes"):
            print(d, t, con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
    con.close()


if __name__ == "__main__":
    stage(sys.argv[1], sys.argv[2:])
