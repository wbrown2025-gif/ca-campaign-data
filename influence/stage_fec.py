"""Stage FEC bulk files (federal campaign money) into fec.duckdb.

    python -m influence.stage_fec FEC_DIR fec.duckdb

FEC_DIR holds, for each two-year cycle YY (20, 22, 24, 26), the unzipped FEC bulk files
    cmYY/cm.txt  cnYY/cn.txt  cclYY/ccl.txt  pas2YY/itpas2.txt
and indiv_ca_YYYY.txt: the California rows of indivYY.zip, streamed by scripts/fec_indiv.sh
(the full national file is 10-20 GB a cycle; only the CA lines are kept).

Tables written:
  cm     federal committees, newest cycle wins (name, type, party, sponsor company, candidate)
  cn     federal candidates, newest cycle wins
  ccl    candidate <-> committee links
  gifts  Californians' contributions to federal committees, summed per donor name, city and
         committee. Conduit rows (ActBlue, WinRed pass-throughs), memo entries and refunds are
         left out so each dollar is counted once, at the committee that kept it.
  pac    committee -> candidate contributions and independent expenditures (pas2) that involve
         a California candidate or a California-based committee
"""
import datetime
import os
import sys

import duckdb

# two-year cycles from 2020 through the one under way (2028 from January 2027); missing files are skipped
CYCLES = tuple(range(2020, (datetime.date.today().year + 1) // 2 * 2 + 1, 2))
CONDUITS = ("C00401224", "C00694323")  # ActBlue, WinRed: money passes through to the earmarked committee
GIFT_TYPES = ("10", "11", "15", "15C", "15E", "30", "31", "32", "30E", "31E", "32E")
PAC_TYPES = ("24K", "24E", "24A", "24C", "24Z", "24F", "24N")

COLS = {
    "cm": "cmte_id cmte_nm tres_nm st1 st2 city st zip dsgn tp pty freq org_tp connected_org cand_id",
    "cn": "cand_id cand_name pty election_yr office_st office district ici status pcc st1 st2 city st zip",
    "ccl": "cand_id cand_election_yr fec_election_yr cmte_id cmte_tp cmte_dsgn linkage_id",
    "pas2": ("cmte_id amndt rpt_tp pgi image_num transaction_tp entity_tp name city state zip employer "
             "occupation transaction_dt transaction_amt other_id cand_id tran_id file_num memo_cd memo_text sub_id"),
    "indiv": ("cmte_id amndt rpt_tp pgi image_num transaction_tp entity_tp name city state zip employer "
              "occupation transaction_dt transaction_amt other_id tran_id file_num memo_cd memo_text sub_id"),
}


def reader(path, kind):
    cols = ", ".join(f"'{c}': 'VARCHAR'" for c in COLS[kind].split())
    return (f"read_csv('{path}', delim='|', header=false, quote='', escape='', columns={{{cols}}}, "
            f"ignore_errors=true, null_padding=true, strict_mode=false)")


def iso(col):
    """FEC dates are MMDDYYYY."""
    return (f"try_strptime({col}, '%m%d%Y')::DATE")


def main(argv=None):
    src, out = (argv or sys.argv[1:])[:2]
    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)
    con.execute("SET memory_limit='9GB'")
    con.execute("SET preserve_insertion_order=false")

    def union(kind, sub, fname):
        parts = []
        for y in CYCLES:
            p = os.path.join(src, f"{sub}{str(y)[2:]}", fname)
            if os.path.exists(p):
                parts.append(f"SELECT {y} AS cycle, * FROM {reader(p, kind)}")
        return " UNION ALL ".join(parts)

    con.execute(f"""CREATE TABLE cm AS SELECT * EXCLUDE (rn) FROM (
        SELECT *, row_number() OVER (PARTITION BY cmte_id ORDER BY cycle DESC) rn FROM ({union('cm', 'cm', 'cm.txt')}))
        WHERE rn = 1""")
    con.execute(f"""CREATE TABLE cn AS SELECT * EXCLUDE (rn) FROM (
        SELECT *, row_number() OVER (PARTITION BY cand_id ORDER BY cycle DESC, election_yr DESC) rn
        FROM ({union('cn', 'cn', 'cn.txt')})) WHERE rn = 1""")
    con.execute(f"CREATE TABLE ccl AS SELECT DISTINCT * EXCLUDE (cycle) FROM ({union('ccl', 'ccl', 'ccl.txt')})")
    print("committees", con.execute("SELECT count(*) FROM cm").fetchone()[0],
          "candidates", con.execute("SELECT count(*) FROM cn").fetchone()[0])

    ca_cands = "SELECT cand_id FROM cn WHERE office_st = 'CA' AND office IN ('H', 'S')"
    ca_cmtes = "SELECT cmte_id FROM cm WHERE st = 'CA'"
    types = ",".join(f"'{t}'" for t in PAC_TYPES)
    con.execute(f"""CREATE TABLE pac AS
        SELECT cmte_id, transaction_tp AS tp, cand_id, nullif(other_id, '') AS other_id,
               any_value(name) AS payee, sum(try_cast(transaction_amt AS DOUBLE)) AS total, count(*) AS n,
               min({iso('transaction_dt')}) AS first_dt, max({iso('transaction_dt')}) AS last_dt,
               max(image_num) AS image_num
        FROM ({union('pas2', 'pas2', 'itpas2.txt')})
        WHERE transaction_tp IN ({types}) AND coalesce(memo_cd, '') != 'X'
          AND (cand_id IN ({ca_cands}) OR cmte_id IN ({ca_cmtes}))
        GROUP BY ALL""")
    print("committee to candidate rows", con.execute("SELECT count(*), sum(total) FROM pac").fetchone())

    files = [os.path.join(src, f"indiv_ca_{y}.txt") for y in CYCLES if os.path.exists(os.path.join(src, f"indiv_ca_{y}.txt"))]
    gtypes = ",".join(f"'{t}'" for t in GIFT_TYPES)
    conduits = ",".join(f"'{c}'" for c in CONDUITS)
    con.execute(f"""CREATE TABLE gifts AS
        SELECT upper(trim(name)) AS name, upper(trim(city)) AS city, entity_tp, cmte_id,
               sum(try_cast(transaction_amt AS DOUBLE)) AS total, count(*) AS n,
               min({iso('transaction_dt')}) AS first_dt, max({iso('transaction_dt')}) AS last_dt,
               mode(upper(trim(employer))) AS employer, mode(upper(trim(occupation))) AS occupation,
               sum(CASE WHEN other_id IN ({conduits}) THEN 1 ELSE 0 END) AS via_conduit,
               max(image_num) AS image_num
        FROM ({' UNION ALL '.join(f'SELECT * FROM {reader(f, "indiv")}' for f in files)})
        WHERE state = 'CA' AND transaction_tp IN ({gtypes}) AND coalesce(memo_cd, '') != 'X'
          AND cmte_id NOT IN ({conduits}) AND name IS NOT NULL
        GROUP BY ALL""")
    print("donor-committee pairs", con.execute("SELECT count(*), sum(total), sum(n) FROM gifts").fetchone())
    con.close()


if __name__ == "__main__":
    main()
