"""Completeness check: do the itemized contributions add up to what each committee reported?

  python -m influence.audit stage.duckdb "SUPERINTENDENT"          # committees whose name or office matches
  python -m influence.audit stage.duckdb --filer 1478161 1479719
  python -m influence.audit stage.duckdb --all --since 2025-11-01   # every committee (the refresh runs this)

For every Form 460 the committee's own summary page says how much it took in as itemized monetary
contributions (Schedule A line 1). This compares that figure with the lines actually loaded, filing by
filing, and adds the late contributions (Form 497) reported after the committee's last 460, which no
460 contains yet. A gap means lines are missing from the data, not from the analysis.
"""
import argparse

import duckdb


def audit(con, filers, since="2025-01-01"):
    """filers=None checks every committee that filed a Form 460 since `since`, except the conduits (ActBlue,
    WinRed), whose lines are left out on purpose: the money is counted at the committee it was passed to."""
    who = ("filer_id NOT IN (SELECT filer_id FROM conduits)" if filers is None
           else f"filer_id IN ({','.join('?' * len(filers))})")
    filers = filers or []
    return con.execute(f"""
        WITH f AS (SELECT filing_id, filer_id, from_date, thru_date FROM cvr WHERE form='F460' AND {who}
                   AND thru_date >= DATE '{since}'),
        rep AS (SELECT filing_id, MAX(CASE WHEN line=1 THEN period END) itemized, MAX(CASE WHEN line=2 THEN period END) unitemized
                FROM smry WHERE sched='A' AND filing_id IN (SELECT filing_id FROM f) GROUP BY filing_id),
        got AS (SELECT filing_id, SUM(amount) amt, COUNT(*) n FROM rcpt WHERE sched='A' AND filing_id IN (SELECT filing_id FROM f)
                GROUP BY filing_id),
        lastf AS (SELECT filer_id, MAX(thru_date) last_thru FROM cvr WHERE form='F460' AND {who} GROUP BY filer_id),
        late_only AS (SELECT l.filer_id, COUNT(*) n, SUM(l.amount) amt FROM late l JOIN lastf USING (filer_id)
                      WHERE l.sched='F497P1' AND l.date > lastf.last_thru GROUP BY l.filer_id)
        SELECT f.filer_id, (SELECT name FROM filers WHERE filer_id=f.filer_id) name, COUNT(*) filings,
               SUM(rep.itemized) reported_itemized, SUM(got.amt) loaded_itemized, SUM(got.n) lines,
               SUM(rep.unitemized) unitemized_under_100, MAX(lastf.last_thru) last_460_thru,
               MAX(late_only.n) late_after_last_460, MAX(late_only.amt) late_after_amt,
               SUM(CASE WHEN abs(coalesce(rep.itemized,0) - coalesce(got.amt,0)) > 1 THEN 1 ELSE 0 END) filings_off
        FROM f LEFT JOIN rep USING (filing_id) LEFT JOIN got USING (filing_id) LEFT JOIN lastf USING (filer_id)
        LEFT JOIN late_only USING (filer_id)
        GROUP BY f.filer_id ORDER BY reported_itemized DESC NULLS LAST""", filers + filers).fetchdf()


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("stage"); p.add_argument("match", nargs="?")
    p.add_argument("--filer", nargs="*", default=[]); p.add_argument("--since", default="2025-01-01")
    p.add_argument("--all", action="store_true", help="every committee with a Form 460 since --since")
    a = p.parse_args(argv)
    con = duckdb.connect(a.stage, read_only=True)
    filers = list(a.filer)
    if a.match:
        filers += [r[0] for r in con.execute(
            "SELECT DISTINCT filer_id FROM cvr WHERE (upper(office_dscr) LIKE ? OR upper(filer_name) LIKE ?) AND thru_date >= ?",
            [f"%{a.match.upper()}%"] * 2 + [a.since]).fetchall()]
    df = audit(con, None if a.all else filers, a.since)
    import pandas as pd
    pd.set_option("display.width", 250)
    print(df.to_string(max_colwidth=45))
    print(f"\nTotal reported itemized ${df.reported_itemized.sum():,.0f}; loaded ${df.loaded_itemized.sum():,.0f}; "
          f"late contributions after last 460: ${df.late_after_amt.fillna(0).sum():,.0f}; filings off by >$1: {int(df.filings_off.sum())}")


if __name__ == "__main__":
    main()
