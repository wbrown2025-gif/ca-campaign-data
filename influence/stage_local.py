"""San Francisco and Los Angeles city filings (campaign money, lobbying, behested payments).

    python -m influence.stage_local LOCAL_DIR local.duckdb [--calaccess stage.duckdb] [--since 2010]

LOCAL_DIR holds the city open-data exports (Socrata CSV), named <city>_<dataset id>.csv:
  sf_pitq-e56w   SF Ethics: campaign finance transactions (Forms 460, 496, 497, 461, 465)
  sf_4c8t-ngau   SF Ethics: campaign filers (candidate names)
  sf_ycpn-rdee   SF Ethics: payments lobbyists received from clients
  sf_5f5n-tdbf   SF Ethics: lobbyist contacts with public officials
  lacity_m6g2-gc6c  LA Ethics: campaign contributions     lacity_5mrt-4zhe  campaign expenditures
  lacity_h6ky-vznd  LA Ethics: client payments to lobbying firms
  lacity_9z5d-hgrh  clients of lobbying firms     lacity_j4zm-9kqu  registered lobbyists
  lacity_4xuf-944h  projects and agencies lobbied lacity_ybqa-gmkn  behested payments

Committees that also file with the Secretary of State are marked (state_filer) so their money
is not counted twice; CAL-ACCESS already has it.
"""
import os
import sys

import duckdb


def drop_repeats(con):
    """Keep one copy of a gift several city reports list. Safe to run again on a staged file.
    - A line repeated on a later filing (an amendment or an overlapping period): keep the later filing.
    - Late contributions (Form 497) and Form 496 receipts are reported again on the next Form 460: drop the
      497 or 496 copy when the same committee lists the same giver (name without a parenthetical contact,
      "OPENAI OPCO, LLC(TRACI LEE)" = "OPENAI OPCO, LLC(ANN O'LEARY)"), amount and date within 3 days."""
    from .stage_calaccess import name_macros
    name_macros(con)
    before = con.execute("SELECT COUNT(*) FROM money").fetchone()[0]
    con.execute("""DELETE FROM money m WHERE m.filing IS NOT NULL AND EXISTS (
                     SELECT 1 FROM money x WHERE x.src = m.src AND x.cmte = m.cmte AND x.cat = m.cat AND x.flow = m.flow
                       AND x.amount = m.amount AND x.date = m.date AND nk(x.last) = nk(m.last) AND nk(x.first) = nk(m.first)
                       AND try_cast(x.filing AS BIGINT) > try_cast(m.filing AS BIGINT))""")
    mid = con.execute("SELECT COUNT(*) FROM money").fetchone()[0]
    con.execute("""DELETE FROM money m WHERE m.cat IN ('late contribution', 'to IE committee') AND EXISTS (
                     SELECT 1 FROM money x WHERE x.src = m.src AND x.cmte = m.cmte AND x.cat = 'monetary'
                       AND x.amount = m.amount AND abs(datediff('day', x.date, m.date)) <= 3
                       AND k2(x.last) = k2(m.last) AND nums(x.last) = nums(m.last) AND nk(x.first) = nk(m.first))""")
    after = con.execute("SELECT COUNT(*) FROM money").fetchone()[0]
    print(f"city repeats dropped: {before - mid:,} re-listed, {mid - after:,} late or 496 copies")


def main(argv=None):
    a = argv or sys.argv[1:]
    src, out = a[0], a[1]
    cal = a[a.index("--calaccess") + 1] if "--calaccess" in a else None
    since = a[a.index("--since") + 1] if "--since" in a else "2010"
    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)
    con.execute("SET memory_limit='8GB'")

    def f(name):
        p = os.path.join(src, name + ".csv")
        return f"read_csv('{p}', header=true, all_varchar=true, ignore_errors=true)" if os.path.exists(p) else None

    def amt(c):
        return f"try_cast({c} AS DOUBLE)"

    def day(c):
        return f"try_cast(substr({c}, 1, 10) AS DATE)"

    state_ids = "SELECT NULL::VARCHAR AS id WHERE false"
    if cal:
        con.execute(f"ATTACH '{cal}' AS cal (READ_ONLY)")
        state_ids = "SELECT DISTINCT filer_id AS id FROM cal.cvr"

    # ---------------- committees ----------------
    parts = []
    if f("sf_pitq-e56w"):
        parts.append(f"""SELECT 'sf' src, coalesce(nullif(fppc_id, ''), 'sf:' || filer_nid) id, any_value(filer_name) name,
                                any_value(filer_type) type, NULL cand, any_value(office_description) office
                         FROM {f('sf_pitq-e56w')} GROUP BY 1, 2""")
    if f("lacity_m6g2-gc6c"):
        parts.append(f"""SELECT 'la' src, cmt_id id, any_value(cmt_nm) name, any_value(cmt_type) type,
                                any_value(cand_name) cand, any_value(trim(coalesce(seat_desc, '') || ' ' || coalesce(dist_num, ''))) office
                         FROM {f('lacity_m6g2-gc6c')} WHERE cmt_id IS NOT NULL GROUP BY 1, 2""")
    if f("lacity_5mrt-4zhe"):
        parts.append(f"""SELECT 'la' src, cmt_id id, any_value(cmt_name) name, any_value(cmt_type) type,
                                any_value(cand_name) cand, any_value(trim(coalesce(seat_desc, '') || ' ' || coalesce(dist_num, ''))) office
                         FROM {f('lacity_5mrt-4zhe')} WHERE cmt_id IS NOT NULL GROUP BY 1, 2""")
    con.execute(f"""CREATE TABLE committees AS
        SELECT src, id, any_value(name) name, any_value(type) type, max(cand) cand, max(office) office,
               id IN ({state_ids}) AS state_filer
        FROM ({' UNION ALL '.join(parts)}) GROUP BY src, id""")
    if f("sf_4c8t-ngau"):
        con.execute(f"""UPDATE committees c SET cand = s.candidate_name FROM {f('sf_4c8t-ngau')} s
                        WHERE c.src = 'sf' AND (c.id = s.fppc_id OR c.id = 'sf:' || s.filer_nid) AND s.candidate_name IS NOT NULL""")

    # ---------------- money ----------------
    money = []
    if f("sf_pitq-e56w"):
        t = f("sf_pitq-e56w")
        base = f"""'sf' src, coalesce(nullif(fppc_id, ''), 'sf:' || filer_nid) cmte, transaction_last_name last,
                   transaction_first_name first, upper(transaction_city) city, upper(transaction_state) st,
                   nullif(committee_id, '') other_cmte, entity_code ecd, transaction_employer employer,
                   transaction_occupation occupation, {amt('calculated_amount')} amount, {day('calculated_date')} date,
                   transaction_code code, transaction_description descr, support_oppose_code so,
                   candidate_last_name cand_last, candidate_first_name cand_first, office_description office,
                   ballot_name measure, ballot_number measure_no, {day('election_date')} election, filing_id_number filing"""
        money.append(f"""SELECT {base}, CASE WHEN cal_transaction_type = 'F460C' THEN 'in-kind'
                                             WHEN cal_transaction_type = 'F496P3' THEN 'to IE committee'
                                             WHEN cal_transaction_type = 'F497P1' THEN 'late contribution' ELSE 'monetary' END cat,
                                'in' flow
                         FROM {t} WHERE cal_transaction_type IN ('F460A', 'F460C', 'F496P3', 'F497P1')
                           AND coalesce(memo_code, 'false') != 'true'""")
        money.append(f"""SELECT {base}, cal_transaction_type cat, 'out' flow FROM {t}
                         WHERE cal_transaction_type IN ('F460E', 'F460G', 'F460D', 'S496', 'F465P3', 'F461P5')
                           AND coalesce(memo_code, 'false') != 'true'""")
    if f("lacity_m6g2-gc6c"):
        money.append(f"""SELECT 'la' src, cmt_id cmte,
                    CASE WHEN con_name LIKE '%,%' THEN trim(split_part(con_name, ',', 1)) ELSE con_name END last,
                    CASE WHEN con_name LIKE '%,%' THEN trim(split_part(con_name, ',', 2)) END first,
                    upper(con_city_nm) city, upper(con_state_nm) st, NULL other_cmte,
                    CASE WHEN coalesce(con_empr, con_occp) IS NOT NULL THEN 'IND' ELSE 'OTH' END ecd,
                    con_empr employer, con_occp occupation, {amt('con_amount')} amount, {day('con_date')} date,
                    NULL code, con_desc descr, NULL so, NULL cand_last, NULL cand_first, seat_desc office, NULL measure,
                    NULL measure_no, {day('election_date')} election, NULL filing,
                    CASE WHEN schedule = 'C' THEN 'in-kind' ELSE 'monetary' END cat, 'in' flow
                 FROM {f('lacity_m6g2-gc6c')}
                 WHERE schedule IN ('A', 'C') AND con_type LIKE '%(Itemized)%' AND cmt_id IS NOT NULL""")
    if f("lacity_5mrt-4zhe"):
        money.append(f"""SELECT 'la' src, cmt_id cmte, coalesce(payee_lname, payee_name) last, payee_fname first,
                    upper(payee_addr_cty) city, upper(payee_addr_st) st, nullif(payee_cmt_id, '') other_cmte,
                    CASE WHEN payee_fname IS NOT NULL THEN 'IND' ELSE 'OTH' END ecd, NULL employer, NULL occupation,
                    {amt('exp_amount')} amount, {day('exp_date')} date, NULL code, exp_desc descr, NULL so,
                    NULL cand_last, NULL cand_first, seat_desc office, NULL measure, NULL measure_no, NULL election, NULL filing,
                    CASE WHEN exp_type LIKE '%Schedule D%' THEN 'F460D' WHEN exp_type LIKE '%Schedule G%' THEN 'F460G'
                         ELSE 'F460E' END cat, 'out' flow
                 FROM {f('lacity_5mrt-4zhe')}
                 WHERE (exp_type LIKE 'Payment Made [%' OR exp_type LIKE 'Payment by Agent%' OR exp_type LIKE 'Contributions%')
                   AND cmt_id IS NOT NULL""")
    con.execute(f"""CREATE TABLE money AS SELECT * FROM ({' UNION ALL '.join(money)})
                    WHERE amount IS NOT NULL AND amount != 0 AND (date IS NULL OR date >= DATE '{since}-01-01')""")
    drop_repeats(con)
    con.execute("""DELETE FROM money WHERE cmte IN (SELECT id FROM committees WHERE state_filer)""")
    print("money rows", con.execute("SELECT src, flow, count(*), sum(amount)::BIGINT FROM money GROUP BY ALL ORDER BY ALL").fetchall())

    # ---------------- lobbying ----------------
    lp = []
    if f("lacity_h6ky-vznd"):
        lp.append(f"""SELECT 'la' src, lobbying_firm firm,
                         trim(concat_ws(' ', client_first_name, client_middle, client_last_name)) client, NULL client_city,
                         NULL lobbyist, {amt('amount_paid')} amount,
                         make_date(try_cast(report_year AS INTEGER), least(12, 3 * coalesce(try_cast(report_quarter AS INTEGER), 4)), 28) date,
                         lobbying_firm_quarterly_report link
                      FROM {f('lacity_h6ky-vznd')}""")
    if f("sf_ycpn-rdee"):
        lp.append(f"""SELECT 'sf' src, firmname firm, clientname client, upper(clientcity) client_city, lobbyistname lobbyist,
                         {amt('amount')} amount, {day('date')} date, NULL link FROM {f('sf_ycpn-rdee')}""")
    con.execute(f"""CREATE TABLE lobby_pay AS SELECT * FROM ({' UNION ALL '.join(lp)})
                    WHERE amount > 0 AND client IS NOT NULL AND firm IS NOT NULL AND date >= DATE '{since}-01-01'""")
    if f("sf_5f5n-tdbf"):
        con.execute(f"""CREATE TABLE lobby_contact AS
            SELECT 'sf' src, lobbyistname lobbyist, clientname client, officialname official, departmentname department,
                   subjectarea subject, issue, outcomesought outcome, {day('date')} date
            FROM {f('sf_5f5n-tdbf')} WHERE officialname IS NOT NULL AND date >= '{since}'""")
    if f("lacity_4xuf-944h"):
        con.execute(f"""CREATE TABLE lobby_proj AS
            SELECT 'la' src, lobbying_firm firm, trim(concat_ws(' ', client_first_name, client_middle, client_last_name)) client,
                   project, city_agencies_lobbied agencies, try_cast(report_year AS INTEGER) AS yr
            FROM {f('lacity_4xuf-944h')} WHERE try_cast(report_year AS INTEGER) >= {since}""")
    lob = []
    if f("lacity_j4zm-9kqu"):
        lob.append(f"""SELECT 'la' src, lobbying_firm firm, lobbyist_first_name first, lobbyist_last_name last,
                          upper(lobbyist_city) city, try_cast(registration_year AS INTEGER) AS yr FROM {f('lacity_j4zm-9kqu')}""")
    if f("sf_ycpn-rdee"):
        lob.append(f"""SELECT 'sf' src, firmname firm, trim(split_part(lobbyistname, ',', 2)) first,
                          trim(split_part(lobbyistname, ',', 1)) last, NULL city, year(max({day('date')})) AS yr
                       FROM {f('sf_ycpn-rdee')} WHERE lobbyistname LIKE '%,%' GROUP BY firmname, lobbyistname""")
    con.execute(f"""CREATE TABLE lobbyists AS SELECT src, firm, first, last, any_value(city) city, max(yr) AS yr
                    FROM ({' UNION ALL '.join(lob)}) WHERE last IS NOT NULL AND yr >= {since} GROUP BY src, firm, first, last""")
    if f("lacity_ybqa-gmkn"):
        con.execute(f"""CREATE TABLE behests AS
            SELECT 'la' src, payor_name payor, payee_name payee, window_title official, window_subtitle position,
                   {amt('pay_amt')} amount, {day('pay_date')} date, pay_purpose purpose, purpose_description descr, rowlink link
            FROM {f('lacity_ybqa-gmkn')}""")
    for t in ("committees", "lobby_pay", "lobby_contact", "lobby_proj", "lobbyists", "behests"):
        try:
            print(t, con.execute(f"SELECT count(*) FROM {t}").fetchone()[0])
        except duckdb.CatalogException:
            print(t, "missing")
    con.close()


if __name__ == "__main__":
    main()
