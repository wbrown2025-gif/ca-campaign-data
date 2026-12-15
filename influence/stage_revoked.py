"""IRS Automatic Revocation of Exemption List: organizations whose federal tax exemption ended by law because
they did not file a return (Form 990, 990-EZ, 990-PF or the 990-N e-Postcard) for three years in a row
(Internal Revenue Code section 6033(j)).

    python3 -I influence/stage_revoked.py fetch RAW_DIR                   # download the list once
    python3 -I influence/stage_revoked.py stage RAW_DIR revoked.duckdb [--master IRS_DIR]   # every row, CA flagged
    python3 -I influence/stage_revoked.py report revoked.duckdb           # counts of a finished stage

Run both from the repository, never from inside RAW_DIR: the download is untrusted data. The script needs only
the standard library, pandas and duckdb, so it runs in isolated mode (-I) as it is.

Source: https://apps.irs.gov/pub/epostcard/data-download-revocation.zip, the bulk download behind the IRS's Tax
Exempt Organization Search (apps.irs.gov/app/eos), refreshed about once a month. fetch keeps a copy already in
RAW_DIR; delete it to download again. The zip holds one file, data-download-revocation.txt: ASCII, pipe-delimited,
no header, CRLF line ends, a few blank lines at the top, 12 fields to a line (checked Dec 2026, file of Dec 8 2026):

  EIN | legal name | DBA or second name line | street | city | state | ZIP | country | exemption type |
  revocation date | revocation posting date | exemption reinstatement date (empty if not reinstated)

Dates are DD-MON-YYYY (15-NOV-2017). The exemption type is the 501(c) paragraph (03 = 501(c)(3), 04 = 501(c)(4));
00 means none was recorded. The DBA field also holds the rest of a long name and the chapter of a group member
("INTERNATIONAL ASSOCIATION OF LIONS" | "CLUBSSTURBRIDGE LION"; "LITTLE LEAGUE BASEBALL INC" | "4050914 SOLEDAD
LL"): members of a group exemption share the parent's legal name. Country "CA" is Canada; California is state "CA".
The address is the one the IRS had on file when it revoked the exemption.

An EIN is listed once per revocation: an organization that was reinstated and then stopped filing again has a
line for each time (19,424 EINs had two lines in Dec 2026). The revocation date is the day the exemption ended
(the due date of the third return not filed); the IRS posts the list months later. A reinstatement date equal to
the revocation date means the exemption was restored retroactively, as if it had never lapsed; a later date means
the organization was taxable in between. A few lines give a reinstatement date before the revocation date; they
are kept as published.

Tables written:
  revoked  one row per line of the file: ein, name, dba, address, city, state, zip, country, exemption_type
           (the code), subsection ("501(c)(3)"; NULL for 00), revoked, posted, reinstated (DATE; reinstated NULL
           when there is none), ca (state is CA), times (lines this EIN has), nth (1 = its earliest revocation),
           line (line number in the file). Text is trimmed and runs of spaces are collapsed.
  rejects  lines that do not fit the layout (field count, EIN, dates), with the reason; staging stops when more
           than 1% of the lines are rejected, since that means the layout changed
  files    the file that was read: zip, member, its date in the zip, bytes, lines, rows kept, rows rejected

The list leaves the reinstatement date empty for many organizations the IRS recognized again through a new
application: in Dec 2026, 31,023 EINs whose latest revocation shows no reinstatement were back in the IRS's
Exempt Organizations Business Master File (2,811 in California), 22,171 of them with a ruling dated in or after
the month of the revocation. --master
reads that file (IRS_DIR holds eo1.csv .. eo4.csv, the extract influence.nonprofits_bulk uses, from
www.irs.gov/charities-non-profits/exempt-organizations-business-master-file-extract-eo-bmf; it is downloaded
data too) and adds:
  master        one row per revoked EIN found in it: ein, name, sort_name, city, state, subsection (code), ruling
                (YYYYMM, the month of the determination letter now in force), status, tax_period, file
  master_ca     every California organization in it (ein, name, sort_name, city), so the loader can tell when a
                revoked organization's name now belongs to another, exempt organization (a namesake)
  master_files  the files read, their size, modification time (taken as the date of the extract) and rows
"""
import glob
import os
import shutil
import sys
import urllib.request
import zipfile
from datetime import datetime, timezone

URL = "https://apps.irs.gov/pub/epostcard/data-download-revocation.zip"
UA = "Mozilla/5.0 (compatible; research data client)"
ZIP = "data-download-revocation.zip"
MEMBER = "data-download-revocation.txt"
FIELDS = 12
MAX_BYTES = 2 << 30          # refuse a member that would unpack to more than 2 GB (the Dec 2026 file is 149 MB)
CHUNK = 100_000
MONTHS = {m: i for i, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV",
                                      "DEC"], 1)}
# exemption type -> section, for codes that are not a 501(c) paragraph
OTHER_SECTIONS = {"40": "501(d)", "50": "501(e)", "60": "501(f)", "70": "501(k)", "71": "501(n)", "81": "529",
                  "92": "4947(a)(1)"}
COLS = ["ein", "name", "dba", "address", "city", "state", "zip", "country", "exemption_type", "subsection",
        "revoked", "posted", "reinstated", "ca", "line"]
MASTER_COLS = ["EIN", "NAME", "SORT_NAME", "CITY", "STATE", "SUBSECTION", "RULING", "STATUS", "TAX_PERIOD"]
TYPES = {"revoked": "DATE", "posted": "DATE", "reinstated": "DATE", "ca": "BOOLEAN", "line": "BIGINT"}


# ---------------------------------------------------------------- downloading
def fetch(raw, log=print):
    """Download the list into RAW_DIR once (a copy already there is kept)."""
    os.makedirs(raw, exist_ok=True)
    dest = os.path.join(raw, ZIP)
    if os.path.exists(dest) and os.path.getsize(dest) > 0:
        log(f"{dest} is already here ({os.path.getsize(dest):,} bytes); delete it to download again")
        return dest
    req = urllib.request.Request(URL, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=600) as r, open(dest + ".part", "wb") as f:
            log(f"{URL}: HTTP {r.status}, {r.headers.get('Content-Length')} bytes, "
                f"last modified {r.headers.get('Last-Modified')}")
            shutil.copyfileobj(r, f, 1 << 20)
    except BaseException:
        if os.path.exists(dest + ".part"):
            os.remove(dest + ".part")
        raise
    os.replace(dest + ".part", dest)
    log(f"  -> {dest} ({os.path.getsize(dest):,} bytes)")
    return dest


# ---------------------------------------------------------------- parsing
def tidy(s):
    return " ".join(s.split())


_dates = {}


def date_of(s):
    """'15-NOV-2017' -> '2017-11-15'; '' -> None; anything else raises ValueError."""
    s = s.strip()
    if not s:
        return None
    d = _dates.get(s)
    if d is None:
        dd, mon, yyyy = s.split("-")
        if not (dd.isdigit() and yyyy.isdigit() and len(yyyy) == 4 and mon.upper() in MONTHS):
            raise ValueError(s)
        d = datetime(int(yyyy), MONTHS[mon.upper()], int(dd)).strftime("%Y-%m-%d")
        _dates[s] = d
    return d


def subsection(code):
    if code.isdigit() and 1 <= int(code) <= 29:
        return f"501(c)({int(code)})"
    return OTHER_SECTIONS.get(code)


def parse(line):
    """One line of the file -> a row (COLS order, without line) or a reason it does not fit."""
    p = line.split("|")
    if len(p) != FIELDS:
        return None, f"{len(p)} fields"
    ein = p[0].strip()
    if not (len(ein) == 9 and ein.isdigit()):
        return None, "EIN is not 9 digits"
    try:
        revoked, posted, back = date_of(p[9]), date_of(p[10]), date_of(p[11])
    except ValueError:
        return None, "date not DD-MON-YYYY"
    if not revoked or not posted:
        return None, "no revocation or posting date"
    state, country = tidy(p[5]).upper(), tidy(p[7]).upper()
    code = tidy(p[8])
    return (ein, tidy(p[1]), tidy(p[2]) or None, tidy(p[3]) or None, tidy(p[4]).upper() or None, state or None,
            tidy(p[6]) or None, country or None, code or None, subsection(code), revoked, posted, back,
            state == "CA" and country in ("US", "")), None


def lines(path):
    """(line number, text) of the list inside the zip, read as a stream: nothing is unpacked to disk."""
    with zipfile.ZipFile(path) as z:
        members = [i for i in z.infolist() if not i.is_dir()]
        if [i.filename for i in members] != [MEMBER]:
            raise SystemExit(f"{path}: expected one file {MEMBER}, found {[i.filename for i in members]}")
        info = members[0]
        if info.file_size > MAX_BYTES:
            raise SystemExit(f"{path}: {MEMBER} would unpack to {info.file_size:,} bytes; refusing")
        yield info
        with z.open(info) as f:
            for n, raw in enumerate(f, 1):
                try:
                    text = raw.decode("ascii")
                except UnicodeDecodeError:
                    text = raw.decode("cp1252", errors="replace")
                yield n, text.rstrip("\r\n")


# ---------------------------------------------------------------- staging
def insert(con, table, cols, rows, types):
    """Append rows to a DuckDB table through one DataFrame (row-by-row inserts are slow)."""
    import pandas as pd
    df = pd.DataFrame(rows, columns=cols)
    con.register("rows_df", df)
    sel = ", ".join(f"CAST({c} AS {types.get(c, 'VARCHAR')}) AS {c}" for c in cols)
    con.execute(f"INSERT INTO {table} SELECT {sel} FROM rows_df")
    con.unregister("rows_df")


def sql_text(s):
    return "'" + s.replace("'", "''") + "'"


def add_master(con, master, log=print):
    """Copy the master-file rows of revoked EINs into table master (see the module notes)."""
    files = sorted(glob.glob(os.path.join(master, "eo*.csv")))
    if not files:
        raise SystemExit(f"--master {master}: no eo*.csv files there")
    for f in files:
        with open(f, encoding="latin-1") as fh:
            head = [c.strip().upper() for c in fh.readline().strip().split(",")]
        missing = [c for c in MASTER_COLS if c not in head]
        if missing:
            raise SystemExit(f"{f}: columns missing {missing}")
    listed = "[" + ", ".join(sql_text(f) for f in files) + "]"
    con.execute(f"""CREATE TABLE master AS
        SELECT lpad(trim(EIN), 9, '0') AS ein, trim(NAME) AS name, nullif(trim(SORT_NAME), '') AS sort_name,
               nullif(trim(CITY), '') AS city, nullif(trim(STATE), '') AS state,
               nullif(trim(SUBSECTION), '') AS subsection, nullif(trim(RULING), '') AS ruling,
               nullif(trim(STATUS), '') AS status, nullif(trim(TAX_PERIOD), '') AS tax_period,
               parse_filename(filename) AS file
        FROM read_csv({listed}, header = true, all_varchar = true, union_by_name = true, filename = true,
                      encoding = 'latin-1')
        WHERE lpad(trim(EIN), 9, '0') IN (SELECT ein FROM revoked)
        ORDER BY ein""")
    con.execute(f"""CREATE TABLE master_ca AS
        SELECT lpad(trim(EIN), 9, '0') AS ein, trim(NAME) AS name, nullif(trim(SORT_NAME), '') AS sort_name,
               nullif(trim(CITY), '') AS city
        FROM read_csv({listed}, header = true, all_varchar = true, union_by_name = true, encoding = 'latin-1')
        WHERE trim(STATE) = 'CA' ORDER BY ein""")
    dup = con.execute("SELECT count(*) - count(DISTINCT ein) FROM master").fetchall()[0][0]
    if dup:
        con.execute("""CREATE OR REPLACE TABLE master AS SELECT * FROM master
                       QUALIFY row_number() OVER (PARTITION BY ein ORDER BY ruling DESC NULLS LAST, file) = 1""")
        log(f"  master file: {dup:,} EINs listed twice; the newest ruling kept")
    con.execute("CREATE TABLE master_files (file VARCHAR, bytes BIGINT, modified TIMESTAMP, rows BIGINT)")
    for f in files:
        n = con.execute(f"SELECT count(*) FROM read_csv({sql_text(f)}, header = true, all_varchar = true, "
                        f"encoding = 'latin-1')").fetchall()[0][0]
        con.execute("INSERT INTO master_files VALUES (?, ?, CAST(? AS TIMESTAMP), ?)",
                    [os.path.basename(f), os.path.getsize(f),
                     datetime.fromtimestamp(os.path.getmtime(f), timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), n])


def stage(raw, out, master=None, log=print):
    import duckdb
    path = os.path.join(raw, ZIP)
    if not os.path.exists(path):
        raise SystemExit(f"{path} is missing; run: python3 -I influence/stage_revoked.py fetch {raw}")
    tmp = out + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    con = duckdb.connect()            # lines are gathered in memory; only the finished tables go to the file
    con.execute("SET memory_limit = '1GB'")
    con.execute("CREATE TABLE raw_rows (" + ", ".join(f"{c} {TYPES.get(c, 'VARCHAR')}" for c in COLS) + ")")
    con.execute("CREATE TABLE rejects (line BIGINT, reason VARCHAR, text VARCHAR)")
    it = lines(path)
    info = next(it)
    batch, rejects = [], []
    total = kept = blank = 0
    for n, text in it:
        total += 1
        if not text.strip():
            blank += 1
            continue
        row, why = parse(text)
        if row is None:
            rejects.append((n, why, text[:500]))
            continue
        batch.append(row + (n,))
        kept += 1
        if len(batch) >= CHUNK:
            insert(con, "raw_rows", COLS, batch, TYPES)
            batch = []
    if batch:
        insert(con, "raw_rows", COLS, batch, TYPES)
    if rejects:
        insert(con, "rejects", ["line", "reason", "text"], rejects, {"line": "BIGINT"})
    if len(rejects) > 0.01 * max(kept, 1):
        con.close()
        raise SystemExit(f"{len(rejects):,} of {total:,} lines do not fit the layout (first: {rejects[:3]}); "
                         f"has the file changed? Nothing written to {out}")
    quoted = tmp.replace("'", "''")
    con.execute(f"ATTACH '{quoted}' AS out")
    con.execute("USE out")
    con.execute("CREATE TABLE rejects AS SELECT * FROM memory.rejects")
    con.execute("""CREATE TABLE revoked AS
                   SELECT ein, name, dba, address, city, state, zip, country, exemption_type, subsection,
                          revoked, posted, reinstated, ca,
                          CAST(count(*) OVER (PARTITION BY ein) AS INTEGER) AS times,
                          CAST(row_number() OVER (PARTITION BY ein ORDER BY revoked, line) AS INTEGER) AS nth,
                          line
                   FROM memory.raw_rows ORDER BY line""")
    zipped = datetime(*info.date_time).strftime("%Y-%m-%d %H:%M:%S")
    con.execute("CREATE TABLE files (zip VARCHAR, member VARCHAR, member_date TIMESTAMP, zip_bytes BIGINT, "
                "member_bytes BIGINT, lines BIGINT, blank BIGINT, rows BIGINT, rejected BIGINT, staged_at TIMESTAMP)")
    con.execute("INSERT INTO files VALUES (?, ?, CAST(? AS TIMESTAMP), ?, ?, ?, ?, ?, ?, CAST(? AS TIMESTAMP))",
                [ZIP, info.filename, zipped, os.path.getsize(path), info.file_size, total, blank, kept, len(rejects),
                 datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")])
    if master:
        add_master(con, master, log)
    con.close()
    os.replace(tmp, out)
    report(out, log)


def report(out, log=print):
    import duckdb
    con = duckdb.connect(out, read_only=True)
    f = con.execute("SELECT member, member_date, lines, blank, rows, rejected FROM files").fetchall()[0]
    log(f"{f[0]} of {f[1]}: {f[2]:,} lines, {f[3]:,} blank, {f[4]:,} rows kept, {f[5]:,} rejected")
    for why, c in con.execute("SELECT reason, count(*) FROM rejects GROUP BY 1 ORDER BY 2 DESC").fetchall():
        log(f"  rejected: {why}: {c:,}")
    for label, where in (("all", "true"), ("California", "ca")):
        n, eins, back, retro, first, last = con.execute(f"""
            SELECT count(*), count(DISTINCT ein), count(reinstated), count(*) FILTER (WHERE reinstated = revoked),
                   min(revoked), max(revoked) FROM revoked WHERE {where}""").fetchall()[0]
        log(f"{label}: {n:,} revocations of {eins:,} EINs, {first} to {last}; reinstated {back:,} "
            f"({retro:,} of them retroactively, to the revocation date)")
    log("California by exemption type: " + ", ".join(
        f"{s or 'none recorded'} {c:,}" for s, c in con.execute(
            "SELECT subsection, count(*) FROM revoked WHERE ca GROUP BY 1 ORDER BY 2 DESC LIMIT 8").fetchall()))
    log("California by year revoked: " + ", ".join(
        f"{y} {c:,}" for y, c in con.execute(
            "SELECT year(revoked), count(*) FROM revoked WHERE ca GROUP BY 1 ORDER BY 1").fetchall()))
    if "master" in {t for (t,) in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}:
        files, rows, newest = con.execute("SELECT count(*), sum(rows), max(modified) FROM master_files").fetchall()[0]
        ca = con.execute("SELECT count(*) FROM master_ca").fetchall()[0][0]
        log(f"master file: {files} files, {rows:,} organizations ({ca:,} in California), dated {newest}")
        for label, where in (("all", "true"), ("California", "r.ca")):
            n, later, other = con.execute(f"""
                SELECT count(*), count(*) FILTER (WHERE m.ruling >= strftime(r.revoked, '%Y%m')),
                       count(*) FILTER (WHERE m.ruling IS NULL OR m.ruling < strftime(r.revoked, '%Y%m'))
                FROM revoked r JOIN master m USING (ein)
                WHERE r.nth = r.times AND r.reinstated IS NULL AND {where}""").fetchall()[0]
            log(f"  {label}: {n:,} EINs whose latest revocation shows no reinstatement are in the master file "
                f"again: {later:,} with a ruling from the month of the revocation on, {other:,} with an older one")
    con.close()


def main(argv=None):
    a = list(argv or sys.argv[1:])
    if len(a) == 2 and a[0] == "fetch":
        fetch(a[1])
    elif len(a) in (3, 5) and a[0] == "stage" and (len(a) == 3 or a[3] == "--master"):
        stage(a[1], a[2], a[4] if len(a) == 5 else None)
    elif len(a) == 2 and a[0] == "report":
        report(a[1])
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
