"""State of California payments to vendors (Open FI$Cal monthly vendor transaction files).

    python -m influence.stage_fiscal POINTER.csv fiscal.duckdb [--from-fy 21] [--tmp DIR]

POINTER.csv is Open FI$Cal's list of monthly files (MonthlyVendorTransactionPointer.csv). Each
month (about 120 MB) is downloaded, summed per department, vendor and spending category, and
deleted, so the whole run needs little disk.

Tables written:
  months   which files were read
  pay      department -> vendor totals per spending category (account), with first and last date
Payroll deductions and confidential payees (individuals) are left out.
"""
import csv
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import duckdb

SKIP_VENDORS = ("CONFIDENTIAL",)
SKIP_TYPES = ("Deductions (Trust, Agency, Fee",)


def main(argv=None):
    a = argv or sys.argv[1:]
    pointer, out = a[0], a[1]
    from_fy = int(a[a.index("--from-fy") + 1]) if "--from-fy" in a else 21
    tmp = a[a.index("--tmp") + 1] if "--tmp" in a else os.path.join(os.path.dirname(os.path.abspath(out)), "tmp")
    os.makedirs(tmp, exist_ok=True)
    files = []
    for r in csv.DictReader(open(pointer)):
        fn = r["FileName"]
        fy = int(fn.split("_FY")[1][:2])
        if fy >= from_fy:
            files.append((fn, r["Download"]))
    con = duckdb.connect(out)
    con.execute("CREATE TABLE IF NOT EXISTS months (file VARCHAR PRIMARY KEY, rows BIGINT)")
    con.execute("""CREATE TABLE IF NOT EXISTS raw (fy INTEGER, business_unit VARCHAR, agency VARCHAR, department VARCHAR,
                   vendor VARCHAR, category VARCHAR, description VARCHAR, total DOUBLE, n BIGINT,
                   first_date DATE, last_date DATE, max_doc VARCHAR)""")
    done = {r[0] for r in con.execute("SELECT file FROM months").fetchall()}
    lock = threading.Lock()
    skip_v = ",".join(f"'{v}'" for v in SKIP_VENDORS)
    skip_t = ",".join(f"'{t}'" for t in SKIP_TYPES)

    def one(item):
        fn, url = item
        if fn in done:
            return fn, "skipped"
        path = os.path.join(tmp, fn)
        subprocess.run(["curl", "-s", "--retry", "5", "-o", path, url], check=True)
        with lock:
            con.execute(f"""INSERT INTO raw
                SELECT try_cast(fiscal_year_begin AS INTEGER), business_unit, agency_name, department_name,
                       upper(trim(VENDOR_NAME)), account_category, account_description,
                       sum(try_cast(monetary_amount AS DOUBLE)), count(*),
                       min(try_cast(accounting_date AS DATE)), max(try_cast(accounting_date AS DATE)), max(document_id)
                FROM read_csv('{path}', header=true, all_varchar=true, ignore_errors=true)
                WHERE upper(trim(VENDOR_NAME)) NOT IN ({skip_v}) AND account_type NOT IN ({skip_t})
                GROUP BY ALL""")
            n = con.execute(f"SELECT count(*) FROM read_csv('{path}', header=true, all_varchar=true, ignore_errors=true)").fetchone()[0]
            con.execute("INSERT INTO months VALUES (?, ?)", [fn, n])
        os.remove(path)
        return fn, n

    with ThreadPoolExecutor(3) as ex:
        for fn, n in ex.map(one, files):
            print(fn, n, flush=True)
    con.execute("DROP TABLE IF EXISTS pay")
    con.execute("""CREATE TABLE pay AS
        SELECT business_unit, any_value(agency) agency, any_value(department) department, vendor,
               category, arg_max(description, total) description, sum(total) total, sum(n) n,
               min(first_date) first_date, max(last_date) last_date, max(max_doc) doc
        FROM raw GROUP BY business_unit, vendor, category""")
    print("vendor rows", con.execute("SELECT count(*), sum(total), count(DISTINCT vendor) FROM pay").fetchone())
    con.close()


if __name__ == "__main__":
    main()
