"""Federal money the first FEC and USAspending stagers leave out, fetched and staged into one database.

    python -m influence.stage_federal2 fetch RAW [--only transfers,donors,subawards] [--cycles 2020-2026]
                                                 [--years 2020-2026] [--floor 250000]
    python -m influence.stage_federal2 stage RAW OUT.duckdb [--fec fec.duckdb]

Sources (official, no key):
  transfers  FEC othYY.zip, "any transaction from one committee to another". stage_fec reads only pas2 (committee to
             candidate); this adds joint fundraising committees passing money on, PAC to PAC, PAC to party and
             party to party, where either side is a California committee.
  donors     FEC indivYY.zip, donors with an address outside California to California committees. stage_fec keeps
             only donors inside California. The national file is streamed and cut on the way; nothing else is stored.
  subawards  USAspending.gov API (spending_by_award, subawards): federal contract and grant money a prime recipient
             passed to a recipient in California, largest first down to --floor per award.

A California committee is one registered in California, or linked by the FEC to a candidate for the House or Senate
from California, in any cycle fetched. The FEC serves its bulk files by a redirect from www.fec.gov to its storage.

fetch is resumable: finished cycles of past years and finished date ranges are kept. RAW holds
  cmYY.zip cnYY.zip cclYY.zip   registrations, for the list of California committees
  oth_YYYY.txt.gz  indiv_out_YYYY.txt.gz   the lines kept, as filed
  sub/GROUP_START_END.json      one date range of subawards

Tables written:
  cmte       committees named in transfers and donors: id, name, city, state, designation, type, candidate, ca
  transfers  payer -> payee per two-year cycle. Both sides report the same money, so one side is used: the payer's
             lines, or the recipient's when they add up to more. paid_side and got_side keep both totals. in_pac
             marks a contribution pas2 also carries (fec.duckdb table pac), in_gifts one the recipient also booked as a
             gift (fec.duckdb table gifts): loading either would count it twice.
  donors_in  like fec.duckdb's gifts (same types, no memo lines, refunds or ActBlue/WinRed conduit lines) plus the
             donor's state. Lines repeated in an amended report and pairs under $200 are dropped and counted in
             stage_meta; in_transfers marks gifts already in transfers
  subawards  one row per subaward (prime award, recipient and subaward number): the newest report at or above the
             floor. reports counts how often it was filed; adding every report up would count the money many times
  stage_meta counts: what was read, kept and dropped

Money is not additive across link types: a gift to a joint committee moves on as a transfer, and a subaward is part of
the prime award.
"""
import argparse
import gzip
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from datetime import date, timedelta

import duckdb

UA = "Mozilla/5.0 (compatible; data-refresh)"
FEC = "https://www.fec.gov/files/bulk-downloads"
USA = "https://api.usaspending.gov/api/v2/search/"
ALL = "transfers,donors,subawards"
CONDUITS = ("C00401224", "C00694323")   # ActBlue, WinRed
GIFT_TYPES = ("10", "11", "15", "15C", "15E", "30", "31", "32", "30E", "31E", "32E")   # as stage_fec
# payer's lines and recipient's lines for money between committees. G: transfers between affiliated or joint
# committees; K: contributions; Z: contributions in kind. 30-32 are the parties' convention, building and legal accounts.
PAID = {"24G": "G", "24K": "K", "24Z": "K"}
GOT = {"18G": "G", "30G": "G", "31G": "G", "32G": "G", "18K": "K", "30K": "K", "31K": "K", "32K": "K", "15Z": "K"}
GROUPS = {"contracts": ["A", "B", "C", "D"], "grants": ["02", "03", "04", "05"]}
REPORT = ("prime_award_generated_internal_id", "Sub-Recipient UEI", "Sub-Awardee Name", "Sub-Award ID", "Sub-Award Date",
          "Sub-Award Amount", "Sub-Award Description")     # what tells two subaward reports apart
WINDOW = 9_000        # the API pages no deeper than 10,000 rows
FIELDS = ["Sub-Award ID", "Sub-Awardee Name", "Sub-Recipient UEI", "Sub-Award Date", "Sub-Award Amount",
          "Sub-Award Description", "Prime Recipient Name", "Prime Award Recipient UEI", "prime_award_recipient_id",
          "Awarding Agency", "Awarding Sub Agency", "Prime Award ID", "Sub-Recipient Location",
          "prime_award_generated_internal_id"]
CM = "cmte_id cmte_nm tres_nm st1 st2 city st zip dsgn tp pty freq org_tp connected_org cand_id".split()
LINE = ("cmte_id amndt rpt_tp pgi image_num transaction_tp entity_tp name city state zip employer occupation "
        "transaction_dt transaction_amt other_id tran_id file_num memo_cd memo_text sub_id").split()


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---- fetch: FEC ---------------------------------------------------------------------------------------------------

def curl(dest, url):
    r = subprocess.run(["curl", "-sSfL", "--retry", "3", "--retry-delay", "10", "--max-time", "600", "-A", UA,
                        "-o", dest + ".part", url], capture_output=True, text=True)
    if r.returncode or not zipfile.is_zipfile(dest + ".part"):
        raise RuntimeError(f"{url}: {r.stderr.strip()[:200] or 'not a zip file'}")
    os.replace(dest + ".part", dest)


def first_member(url):
    """Lines of the first file in a remote zip, without storing the zip. Stops the download where that file ends
    (indivYY.zip repeats every line in by_date/ files after it). An early end raises, so no partial file is kept."""
    p = subprocess.Popen(["curl", "-sSfL", "--speed-limit", "10000", "--speed-time", "60", "-A", UA, url], stdout=subprocess.PIPE)
    try:
        h = p.stdout.read(30)
        if h[:4] != b"PK\x03\x04" or int.from_bytes(h[8:10], "little") != 8:
            raise RuntimeError(f"{url}: not a deflated zip")
        p.stdout.read(int.from_bytes(h[26:28], "little") + int.from_bytes(h[28:30], "little"))
        d, rest = zlib.decompressobj(-15), b""
        while not d.eof:
            chunk = p.stdout.read(1 << 20)
            if not chunk:
                raise RuntimeError(f"{url}: the download ended early")
            lines = (rest + d.decompress(chunk)).split(b"\n")
            rest = lines.pop()
            yield from lines
        if rest:
            yield rest
    finally:
        p.kill()
        p.wait()


def zip_lines(path):
    with zipfile.ZipFile(path) as z, z.open(z.namelist()[0]) as f:
        for line in f:
            yield line.decode("utf-8", "replace").rstrip("\r\n").split("|")


def ca_committees(raw, cycles):
    s = [str(y)[2:] for y in cycles]
    p = lambda n: os.path.join(raw, n)
    cands = {c[0] for y in s for c in zip_lines(p(f"cn{y}.zip")) if len(c) > 5 and c[4] == "CA" and c[5] in "HS"}
    ca = {c[0] for y in s for c in zip_lines(p(f"cm{y}.zip")) if len(c) > 14 and (c[6] == "CA" or c[14] in cands)}
    return ca | {c[3] for y in s for c in zip_lines(p(f"ccl{y}.zip")) if len(c) > 3 and c[0] in cands}


def fetch_fec(raw, cycles, only):
    for y in cycles:
        for kind in ("cm", "cn", "ccl"):
            dest = os.path.join(raw, f"{kind}{y % 100}.zip")
            if not os.path.exists(dest) or y >= date.today().year:
                curl(dest, f"{FEC}/{y}/{kind}{y % 100}.zip")
                time.sleep(1)
    ca = {c.encode() for c in ca_committees(raw, cycles)}
    log(f"{len(ca):,} California committees")
    skip = {c.encode() for c in CONDUITS}
    gifts = {t.encode() for t in GIFT_TYPES}
    sides = {t.encode() for t in (*PAID, *GOT)}

    def transfer(line):
        c = line.split(b"|")
        return len(c) > 20 and c[5] in sides and c[18] != b"X" and (c[0] in ca or c[15] in ca)

    def donor(line):
        if line[:9] not in ca or line[:9] in skip:
            return False
        c = line.split(b"|")
        return len(c) > 20 and c[9] != b"CA" and c[5] in gifts and c[18] != b"X"

    for part, kind, out, keep in (("transfers", "oth", "oth", transfer), ("donors", "indiv", "indiv_out", donor)):
        for y in cycles if part in only else ():
            dest = os.path.join(raw, f"{out}_{y}.txt.gz")
            if os.path.exists(dest) and y < date.today().year:
                continue
            n = k = 0
            with gzip.open(dest + ".part", "wb", 5) as f:
                for line in first_member(f"{FEC}/{y}/{kind}{y % 100}.zip"):
                    n += 1
                    if keep(line):
                        f.write(line.rstrip(b"\r") + b"\n")
                        k += 1
            os.replace(dest + ".part", dest)
            with open(dest + ".n", "w") as f:
                f.write(f"{n} {k}")
            log(f"{kind} {y}: {n:,} lines read, {k:,} kept")


# ---- fetch: USAspending -------------------------------------------------------------------------------------------

def post(endpoint, body, tries=6):
    for i in range(tries):
        time.sleep(0.5)
        try:
            req = urllib.request.Request(USA + endpoint, data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json", "User-Agent": UA})
            with urllib.request.urlopen(req, timeout=180) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (400, 403, 404, 407, 422):     # refused or malformed: asking again will not help
                raise RuntimeError(f"{endpoint}: HTTP {e.code} {e.read()[:200]!r}")
            err = f"HTTP {e.code}"
        except (OSError, ValueError) as e:
            err = repr(e)
        log(f"retry {endpoint}: {err}")
        time.sleep(10 * 2 ** i)
    raise RuntimeError(f"{endpoint}: gave up")


def fetch_subawards(raw, years, floor):
    os.makedirs(os.path.join(raw, "sub"), exist_ok=True)

    def window(group, s, e):
        dest = os.path.join(raw, "sub", f"{group}_{s}_{e}.json")
        if os.path.exists(dest) and json.load(open(dest))["floor"] <= floor:
            return
        f = {"recipient_locations": [{"country": "USA", "state": "CA"}], "award_type_codes": GROUPS[group],
             "time_period": [{"start_date": str(s), "end_date": str(e)}]}
        n = sum(post("spending_by_award_count/", {"subawards": True, "filters": f})["results"].values())
        if n > WINDOW and e > s:
            mid = s + (e - s) // 2
            window(group, s, mid)
            window(group, mid + timedelta(days=1), e)
            return
        rows, page, got = {}, 1, 0
        while n:
            d = post("spending_by_award/", {"subawards": True, "limit": 100, "page": page, "sort": "Sub-Award Amount",
                                            "order": "desc", "filters": f, "fields": FIELDS})
            got += len(d["results"])
            for r in d["results"]:            # the API gives no id of its own: internal_id is the filer's subaward number
                k = tuple(r[x] for x in REPORT)
                rows.setdefault(k, {**r, "copies": 0})["copies"] += 1
            if not d["page_metadata"]["hasNext"] or (d["results"][-1]["Sub-Award Amount"] or 0) < floor:
                break
            page += 1
        with open(dest + ".part", "w") as g:
            json.dump({"floor": floor, "count": n, "read": got, "rows": list(rows.values())}, g)
        os.replace(dest + ".part", dest)
        log(f"{group} {s}..{e}: {n:,} subawards, {got:,} read in {page} pages, {len(rows):,} different")

    for fy in years:
        for m in range(12):
            s = date(fy - 1 + (m + 9) // 12, (m + 9) % 12 + 1, 1)
            e = (s + timedelta(days=32)).replace(day=1) - timedelta(days=1)
            if s <= date.today():
                for group in GROUPS:
                    window(group, s, e)


# ---- stage --------------------------------------------------------------------------------------------------------

def quoted(names):
    return ",".join(f"'{n}'" for n in names)


def reader(path, cols):
    return (f"read_csv('{path}', delim='|', header=false, quote='', escape='', null_padding=true, strict_mode=false, "
            f"ignore_errors=true, columns={{{', '.join(f"'{c}': 'VARCHAR'" for c in cols)}}})")


def stage(raw, out, fec=None):
    p = lambda n: os.path.join(raw, n)
    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)
    con.execute("SET threads=1; SET memory_limit='1GB'; SET preserve_insertion_order=false")
    con.execute("CREATE TABLE stage_meta (key VARCHAR, value DOUBLE)")
    meta = lambda k, v: (con.execute("INSERT INTO stage_meta VALUES (?, ?)", [k, float(v or 0)]), log(f"{k}: {v or 0:,.0f}"))
    one = lambda q: con.execute(q).fetchone()
    have = lambda t: bool(con.execute("SELECT 1 FROM duckdb_tables() WHERE table_name = ?", [t]).fetchone())
    cycles = [y for y in range(1980, 2100, 2) if os.path.exists(p(f"cm{y % 100:02d}.zip")) and y >= 2000]
    amt, day = "try_cast(transaction_amt AS DOUBLE)", "try_strptime(transaction_dt, '%m%d%Y')::DATE"

    def lines(name):
        files = [(y, p(f"{name}_{y}.txt.gz")) for y in cycles if os.path.exists(p(f"{name}_{y}.txt.gz"))]
        for y, f in files:
            read, kept = open(f + ".n").read().split()
            meta(f"{name} {y} lines read", int(read))
            meta(f"{name} {y} lines kept", int(kept))
        return " UNION ALL ".join(f"SELECT {y} AS cycle, * FROM {reader(f, LINE)}" for y, f in files)

    if cycles:
        ca = ca_committees(raw, cycles)
        cm = {}
        for y in cycles:                       # the newest registration wins
            for c in zip_lines(p(f"cm{y % 100:02d}.zip")):
                if len(c) > 14:
                    cm[c[0]] = (c[0], c[1], c[5], c[6], c[8], c[9], c[14] or None, c[0] in ca)
        tmp = out + ".cm"
        with open(tmp, "w", encoding="utf-8") as f:
            for r in cm.values():
                f.write("|".join(str(x or "").replace("|", " ") for x in r) + "\n")
        cols = "id name city st dsgn tp cand_id ca".split()
        con.execute(f"CREATE TABLE cmte AS SELECT * REPLACE (ca = 'True' AS ca) FROM {reader(tmp, cols)}")
        os.remove(tmp)

    src = lines("oth")
    if src:
        # An amended or final report can stay in the file beside the one it replaces: the same line (same committee, day,
        # amount and line id) under two report numbers. The newest report's line is kept.
        con.execute(f"""CREATE TEMP TABLE line AS SELECT * FROM (SELECT *, row_number() OVER (PARTITION BY cycle, cmte_id,
                other_id, transaction_tp, transaction_dt, transaction_amt, tran_id ORDER BY try_cast(file_num AS BIGINT) DESC,
                sub_id DESC) AS rn FROM ({src})) WHERE coalesce(other_id, '') LIKE 'C%' AND other_id <> cmte_id""")
        meta("transfers repeated lines dropped", one("SELECT count(*) FROM line WHERE rn > 1")[0])
        meta("transfers repeated dollars dropped", one(f"SELECT sum({amt}) FROM line WHERE rn > 1")[0])
        con.execute("DELETE FROM line WHERE rn > 1")
        # Something received in kind is also booked as spent, on the same report, day and amount, sometimes naming the
        # giver as payee. That line is bookkeeping, not money going back.
        booked = f"""FROM line p WHERE p.transaction_tp IN ({quoted(PAID)}) AND EXISTS (SELECT 1 FROM line g
            WHERE g.transaction_tp IN ({quoted(GOT)}) AND g.cmte_id = p.cmte_id AND g.other_id = p.other_id
              AND g.file_num = p.file_num AND g.transaction_dt = p.transaction_dt AND g.transaction_amt = p.transaction_amt)"""
        meta("transfers in-kind offsets dropped", one(f"SELECT count(*) {booked}")[0])
        meta("transfers in-kind offset dollars dropped", one(f"SELECT sum({amt}) {booked}")[0])
        con.execute(f"DELETE {booked}")
        # one row per payer, payee, cycle and kind on each side; other_id empty means the other side has no FEC id
        kind = " ".join(f"WHEN '{t}' THEN '{k}'" for t, k in {**PAID, **GOT}.items())
        con.execute(f"""CREATE TEMP TABLE side AS
            SELECT cycle, transaction_tp IN ({quoted(PAID)}) AS by_payer,
                   CASE WHEN transaction_tp IN ({quoted(PAID)}) THEN cmte_id ELSE other_id END AS payer,
                   CASE WHEN transaction_tp IN ({quoted(PAID)}) THEN other_id ELSE cmte_id END AS payee,
                   CASE transaction_tp {kind} END AS kind, sum({amt}) AS total, count(*) AS n, min({day}) AS d1,
                   max({day}) AS d2, max_by(image_num, {day}) AS image
            FROM line GROUP BY ALL""")
        # A pair can be a contribution on one side and a transfer on the other, so sides are compared pair by pair.
        con.execute("""CREATE TABLE transfers AS
            WITH t AS (SELECT cycle, payer, payee, coalesce(sum(total) FILTER (WHERE by_payer), 0) AS paid_side,
                              coalesce(sum(total) FILTER (WHERE NOT by_payer), 0) AS got_side FROM side GROUP BY ALL)
            SELECT s.cycle, s.payer, s.payee, s.kind, s.total, s.n, s.d1, s.d2, s.image, s.by_payer, t.paid_side, t.got_side,
                   false AS in_pac
            FROM side s JOIN t USING (cycle, payer, payee)
            WHERE s.by_payer = (t.paid_side >= t.got_side) AND s.total > 0""")
        if fec:
            con.execute(f"ATTACH '{fec}' AS f (READ_ONLY)")
            # pac is summed over all cycles, so a contribution pair it holds is marked in every cycle
            con.execute("""UPDATE transfers SET in_pac = true WHERE (payer, payee) IN
                (SELECT (cmte_id, other_id) FROM f.pac WHERE tp IN ('24K', '24Z') AND other_id IS NOT NULL)
                AND (kind = 'K' OR NOT by_payer)""")
            con.execute("DETACH f")
        else:
            log("no --fec: in_pac is not set")
        for flag in ("true", "false"):
            meta(f"transfers in_pac={flag} rows", one(f"SELECT count(*) FROM transfers WHERE in_pac = {flag}")[0])
            meta(f"transfers in_pac={flag} dollars", one(f"SELECT sum(total) FROM transfers WHERE in_pac = {flag}")[0])

    src = lines("indiv_out")
    if src:
        # the same line left in two reports, as in transfers; other lines that look alike in one report are all kept
        con.execute(f"""CREATE TEMP VIEW gift AS SELECT *, dense_rank() OVER (PARTITION BY cycle, cmte_id, name,
                transaction_tp, transaction_dt, transaction_amt, tran_id ORDER BY try_cast(file_num AS BIGINT) DESC) AS rn
            FROM ({src})""")
        con.execute(f"""CREATE TABLE donors_in AS
            SELECT upper(trim(name)) AS name, upper(trim(city)) AS city, upper(trim(state)) AS st, entity_tp, cmte_id,
                   sum({amt}) AS total, count(*) AS n, min({day}) AS first_dt, max({day}) AS last_dt,
                   mode(upper(trim(employer))) AS employer, mode(upper(trim(occupation))) AS occupation,
                   sum(CASE WHEN other_id IN ({quoted(CONDUITS)}) THEN 1 ELSE 0 END) AS via_conduit,
                   max(image_num) AS image_num
            FROM gift WHERE rn = 1 AND name IS NOT NULL GROUP BY ALL""")
        meta("donors_in repeated lines dropped", one("SELECT count(*) FROM gift WHERE rn > 1")[0])
        meta("donors_in repeated dollars dropped", one(f"SELECT sum({amt}) FROM gift WHERE rn > 1")[0])
        n, t = one("SELECT count(*), sum(total) FROM donors_in WHERE total < 200")
        meta("donors_in pairs under $200 dropped", n)
        meta("donors_in dollars under $200 dropped", t)
        con.execute("DELETE FROM donors_in WHERE total < 200")
        meta("donors_in rows", one("SELECT count(*) FROM donors_in")[0])
        meta("donors_in dollars", one("SELECT sum(total) FROM donors_in")[0])

    if have("transfers") and (src or fec):
        # A committee's gift that the recipient booked without the giver's FEC id is in indivYY.zip too, under the
        # committee's name: donors_in.in_transfers and transfers.in_gifts (fec.duckdb's gifts) mark those pairs.
        key = lambda c: (f"regexp_replace(regexp_replace(replace(upper({c}), 'POLITICAL ACTION COMMITTEE', 'PAC'), "
                         f"'[^A-Z0-9]+', '', 'g'), '(INC|LLC)$', '')")
        con.execute(f"CREATE TEMP TABLE named AS SELECT DISTINCT {key('c.name')} AS k, t.payer, t.payee FROM transfers t "
                    "JOIN cmte c ON c.id = t.payer")
        if have("donors_in"):
            con.execute("ALTER TABLE donors_in ADD COLUMN in_transfers BOOLEAN DEFAULT false")
            con.execute(f"""UPDATE donors_in SET in_transfers = true WHERE coalesce(entity_tp, '') <> 'IND'
                AND ({key('name')}, cmte_id) IN (SELECT (k, payee) FROM named)""")
            meta("donors_in also in transfers, rows", one("SELECT count(*) FROM donors_in WHERE in_transfers")[0])
            meta("donors_in also in transfers, dollars", one("SELECT sum(total) FROM donors_in WHERE in_transfers")[0])
        if fec:
            con.execute(f"ATTACH '{fec}' AS f (READ_ONLY)")
            con.execute("ALTER TABLE transfers ADD COLUMN in_gifts BOOLEAN DEFAULT false")
            con.execute(f"""UPDATE transfers SET in_gifts = true WHERE (payer, payee) IN (SELECT (n.payer, n.payee) FROM named n
                JOIN f.gifts g ON g.cmte_id = n.payee AND {key('g.name')} = n.k WHERE coalesce(g.entity_tp, '') <> 'IND')""")
            con.execute("DETACH f")
            meta("transfers also in gifts (not in pac), rows", one("SELECT count(*) FROM transfers WHERE in_gifts AND NOT in_pac")[0])
            meta("transfers also in gifts (not in pac), dollars",
                 one("SELECT sum(total) FROM transfers WHERE in_gifts AND NOT in_pac")[0])

    subs = sorted(os.listdir(p("sub"))) if os.path.isdir(p("sub")) else []
    subs = [f for f in subs if f.endswith(".json")]
    if subs:
        tmp, count, read = out + ".sub", 0, 0
        with open(tmp, "w", encoding="utf-8") as g:
            for fn in subs:
                d = json.load(open(p(f"sub/{fn}")))
                count += d["count"]
                read += d["read"]
                for r in d["rows"]:
                    a = r["Sub-Award Amount"] or 0
                    if a < d["floor"]:
                        continue
                    row = (fn.split("_")[0], r["Sub-Award ID"], r["Sub-Awardee Name"], r["Sub-Recipient UEI"],
                           (r["Sub-Recipient Location"] or {}).get("city_name"), r["Sub-Award Date"], a,
                           (r["Sub-Award Description"] or "")[:200], r["Prime Recipient Name"], r["Prime Award Recipient UEI"],
                           r["prime_award_recipient_id"], r["Awarding Agency"], r["Awarding Sub Agency"], r["Prime Award ID"],
                           r["prime_award_generated_internal_id"], r["copies"])
                    g.write("|".join(" ".join(str("" if x is None else x).replace("|", "/").split()) for x in row) + "\n")
        cols = ("grp sub_no sub sub_uei city day amount what prime prime_uei prime_id agency subagency award_no award_key "
                "copies").split()
        con.execute(f"""CREATE TEMP TABLE report AS SELECT * REPLACE (try_cast(amount AS DOUBLE) AS amount,
            try_cast(day AS DATE) AS day, try_cast(copies AS INTEGER) AS copies) FROM {reader(tmp, cols)}""")
        os.remove(tmp)
        # Prime recipients report the same subaward again, often monthly and sometimes with a changed amount. One row is
        # kept per prime award, recipient and subaward number: the newest report, the larger one when the day is the same.
        con.execute("""CREATE TABLE subawards AS SELECT * EXCLUDE (rn, copies), reports FROM (SELECT *,
            row_number() OVER w AS rn, sum(copies) OVER (PARTITION BY award_key, coalesce(sub_uei, sub), sub_no) AS reports
            FROM report WINDOW w AS (PARTITION BY award_key, coalesce(sub_uei, sub), sub_no ORDER BY day DESC, amount DESC))
            WHERE rn = 1""")
        meta("subawards the API counts", count)
        meta("subawards read", read)
        for what, tab in (("different reports", "report"), ("kept", "subawards")):
            n, t = one(f"SELECT count(*), sum(amount) FROM {tab}")
            meta(f"subawards {what}, rows", n)
            meta(f"subawards {what}, dollars", t)
    con.close()


def years(s, step=1):
    a, _, b = s.partition("-")
    return range(int(a), int(b or a) + 1, step)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    this = date.today().year
    f = sub.add_parser("fetch")
    f.add_argument("raw")
    f.add_argument("--only", default=ALL)
    f.add_argument("--cycles", default=f"2020-{(this + 1) // 2 * 2}")
    f.add_argument("--years", default=f"2020-{this}", help="fiscal years of subawards")
    f.add_argument("--floor", type=float, default=250_000, help="smallest subaward to read")
    s = sub.add_parser("stage")
    s.add_argument("raw")
    s.add_argument("out")
    s.add_argument("--fec")
    a = ap.parse_args(argv)
    if a.cmd == "stage":
        return stage(a.raw, a.out, a.fec)
    os.makedirs(a.raw, exist_ok=True)
    only = set(a.only.split(","))
    if only & {"transfers", "donors"}:
        fetch_fec(a.raw, years(a.cycles, 2), only)
    if "subawards" in only:
        fetch_subawards(a.raw, years(a.years), a.floor)


if __name__ == "__main__":
    sys.exit(main())
