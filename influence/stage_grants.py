"""California Grants Portal: state grant and loan awards (AB 132 reporting), joined to their grant programs.

    python -m influence.stage_grants GRANTS_DIR grants.duckdb

GRANTS_DIR holds the portal's CSV downloads (data.ca.gov dataset "california-grants-portal"):
  grant-awards-fiscal-year-YYYY-YYYY.csv   one row per award a state department reported
  california-grants-portal-data.csv        one row per grant program; an award's GrantID is the program's PortalID

The files are downloaded data: run this with `python3 -I` when they come from a fresh download.

Tables written:
  programs  grant programs: id, department, title, type (grant, loan or both), categories, funding source, link
  awards    one row per award, joined to its program; amounts as numbers, dates parsed. `twins` counts identical
            rows in the same upload (several buses, school sites or clinics under one grantee): each is an award.
  repeats   rows dropped because a later upload published the same award again, with the row that was kept
  files     the CSVs that were read, with their row counts

Same award: same program, department, recipient, recipient type, amount, project title and start date. Rows
like that published in one upload (within 12 hours) are separate awards the portal does not tell apart; when
the same group comes back in a later upload, only the upload with the most rows is kept (the latest of equals),
because a later upload repeats or revises the earlier one (a new fiscal year label, an extended end date,
edited notes or counties).

Departments may report an award up to a year after making it, so the latest fiscal years are incomplete.
"""
import csv
import glob
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta

import duckdb

AWARD_COLS = ["PortalID", "GrantID", "PublishDate", "LastUpdated", "FiscalYear", "AgencyDept", "ProjectTitle",
              "RecipientType", "RecipientName", "Sub-recipients", "TotalAwardAmount", "MatchingFundingAmount",
              "AwardAmountNotes", "ProjectStartDate", "ProjectEndDate", "ProjectAbstract", "GeographicLocationServed",
              "GeographicLocationServedNotes", "CountiesServed", "ProjectStatus", "TotalAwardUsed",
              "AwardCancellingNotes"]
SAME_UPLOAD = timedelta(hours=12)

_ws = re.compile(r"\s+")
_nbsp_q = re.compile(r"(?<=[A-Za-z0-9,.])\?(?=[A-Za-z0-9(])")   # "Weed,?City?of": a lost non-breaking space
MOJIBAKE = [("â€™", "’"), ("â€œ", "“"), ("â€\x9d", "”"), ("â€“", "–"), ("â€”", "—"), ("Ã©", "é"), ("Ã±", "ñ"),
            ("Ã³", "ó"), ("Ã¡", "á"), ("Ã\xad", "í")]


def text(s):
    """Tidy one text field: the portal export turned dashes into '?"' and some spaces into '?'."""
    s = (s or "").replace("\xa0", " ").replace("​", "").replace(" ", " ")
    for bad, good in MOJIBAKE:
        s = s.replace(bad, good)
    s = s.replace(' ?" ', " – ").replace('?"', "–")
    if len(_nbsp_q.findall(s)) >= 2:   # several in one name: spaces, not a lost accent ("Ni?os")
        s = _nbsp_q.sub(" ", s)
    return _ws.sub(" ", s).strip()


def name(s):
    """Recipient name: tidy text, no trailing '?' or punctuation, 'Sunnyvale, City of' -> 'City of Sunnyvale'."""
    s = text(s).rstrip("?").strip(" ,;")
    m = re.match(r"^(.+?),\s*(City and County|City|County|Town) of$", s, re.I)
    if m:
        s = f"{m.group(2)} of {m.group(1)}"
    return s


def money(s):
    s = (s or "").replace("$", "").replace(",", "").strip()
    try:
        return float(s) if s else None
    except ValueError:
        return None


def when(s):
    s = (s or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    return None


def day(s):
    t = when(s)
    return t.date() if t else None


def read(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def key(r):
    """What makes two rows the same award."""
    k = lambda s: re.sub(r"[^A-Z0-9]+", " ", text(s).upper()).strip()
    return (r["GrantID"].strip(), k(r["AgencyDept"]), k(r["RecipientName"]), r["RecipientType"].strip(),
            money(r["TotalAwardAmount"]), k(r["ProjectTitle"]), r["ProjectStartDate"].strip()[:10])


def content(r):
    return tuple(r.get(c, "") for c in AWARD_COLS if c not in ("PortalID", "PublishDate", "LastUpdated"))


def uploads(rows):
    """Split rows of one award group into uploads: a new upload starts after a 12-hour gap."""
    rows = sorted(rows, key=lambda r: (when(r["PublishDate"]) or datetime.min, int(r["PortalID"] or 0)))
    out = [[rows[0]]]
    for r in rows[1:]:
        a, b = when(out[-1][-1]["PublishDate"]), when(r["PublishDate"])
        if a and b and b - a > SAME_UPLOAD:
            out.append([r])
        else:
            out[-1].append(r)
    return out


def table(con, name, cols, rows, types=None):
    """Write rows to a new DuckDB table in one step (row-by-row inserts are slow); other columns are text."""
    import pandas as pd
    types = types or {}
    df = pd.DataFrame(rows, columns=cols)
    con.register("rows_df", df)
    sel = ", ".join(f"CAST({c} AS {types.get(c, 'VARCHAR')}) AS {c}" for c in cols)
    con.execute(f"CREATE TABLE {name} AS SELECT {sel} FROM rows_df")
    con.unregister("rows_df")


def main(argv=None):
    a = argv or sys.argv[1:]
    src, out = a[0], a[1]
    award_files = sorted(glob.glob(os.path.join(src, "grant-awards-fiscal-year-*.csv")))
    prog_file = os.path.join(src, "california-grants-portal-data.csv")
    if not award_files or not os.path.exists(prog_file):
        raise SystemExit(f"need grant-awards-fiscal-year-*.csv and california-grants-portal-data.csv in {src}")

    programs = {}
    for r in read(prog_file):
        pid = (r.get("PortalID") or "").strip()
        if pid:
            programs[pid] = r
    rows, files = [], []
    for f in award_files:
        part = read(f)
        missing = [c for c in AWARD_COLS if part and c not in part[0]]
        if missing:
            raise SystemExit(f"{f}: columns missing {missing}")
        for r in part:
            r["_file"] = os.path.basename(f)
        rows += part
        files.append((os.path.basename(f), len(part)))
    files.append((os.path.basename(prog_file), len(programs)))

    # one row per award
    groups = defaultdict(list)
    for r in rows:
        groups[key(r)].append(r)
    keep, repeats = [], []
    twins = {}
    for g in groups.values():
        ups = uploads(g)
        best = max(range(len(ups)), key=lambda i: (len(ups[i]), i))
        for i, up in enumerate(ups):
            if i == best:
                keep += up
                for r in up:
                    twins[r["PortalID"]] = len(up)
                continue
            for j, r in enumerate(up):
                kept = ups[best][min(j, len(ups[best]) - 1)]
                same = content(r) == content(kept)
                repeats.append((r["PortalID"], kept["PortalID"], "published again" if same else "published again, revised",
                                r["PublishDate"], r["FiscalYear"], r["_file"]))

    def prog(gid, col):
        return text((programs.get(gid) or {}).get(col))

    out_rows = []
    for r in keep:
        gid = r["GrantID"].strip()
        out_rows.append((
            r["PortalID"].strip(), gid, r["FiscalYear"].strip(), text(r["AgencyDept"]).replace("’", "'"),
            text(r["ProjectTitle"]), r["RecipientType"].strip(), name(r["RecipientName"]), text(r["RecipientName"]),
            r["Sub-recipients"].strip().lower() == "yes", money(r["TotalAwardAmount"]), money(r["MatchingFundingAmount"]),
            text(r["AwardAmountNotes"]), day(r["ProjectStartDate"]), day(r["ProjectEndDate"]), when(r["PublishDate"]),
            when(r["LastUpdated"]), text(r["ProjectAbstract"]), text(r["GeographicLocationServed"]),
            text(r["GeographicLocationServedNotes"]), text(r["CountiesServed"]), r["ProjectStatus"].strip(),
            text(r["TotalAwardUsed"]), text(r["AwardCancellingNotes"]), twins[r["PortalID"]],
            prog(gid, "Title"), prog(gid, "Type"), prog(gid, "Categories"), prog(gid, "FundingSource"),
            prog(gid, "AgencyDept").replace("’", "'"), prog(gid, "GrantURL"), prog(gid, "Status"), r["_file"]))

    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)
    prog_cols = ["id", "agency_grant_id", "department", "title", "type", "categories", "funding_source",
                 "applicant_type", "purpose", "est_available", "status", "open_date", "deadline", "url", "last_updated"]
    table(con, "programs", prog_cols, [
        (pid, text(r.get("GrantID")), text(r.get("AgencyDept")).replace("’", "'"), text(r.get("Title")),
         text(r.get("Type")), text(r.get("Categories")), text(r.get("FundingSource")), text(r.get("ApplicantType")),
         text(r.get("Purpose"))[:2000], money(r.get("EstAvailFunds")), text(r.get("Status")), when(r.get("OpenDate")),
         when(r.get("ApplicationDeadline")), text(r.get("GrantURL")), when(r.get("LastUpdated")))
        for pid, r in programs.items()],
        {"est_available": "DOUBLE", "open_date": "TIMESTAMP", "deadline": "TIMESTAMP", "last_updated": "TIMESTAMP"})
    award_cols = ["award_id", "program_id", "fiscal_year", "department", "project", "recipient_type", "recipient",
                  "recipient_raw", "has_subrecipients", "amount", "matching_amount", "amount_notes", "start_date",
                  "end_date", "published", "updated", "abstract", "area", "area_notes", "counties", "status",
                  "amount_used", "cancel_notes", "twins", "program", "program_type", "categories", "funding_source",
                  "program_department", "program_url", "program_status", "source_file"]
    table(con, "awards", award_cols, out_rows,
          {"has_subrecipients": "BOOLEAN", "amount": "DOUBLE", "matching_amount": "DOUBLE", "start_date": "DATE",
           "end_date": "DATE", "published": "TIMESTAMP", "updated": "TIMESTAMP", "twins": "INTEGER"})
    table(con, "repeats", ["award_id", "kept_award_id", "reason", "published", "fiscal_year", "source_file"], repeats)
    table(con, "files", ["file", "rows"], files, {"rows": "BIGINT"})
    n, amt = con.execute("SELECT count(*), sum(amount) FROM awards").fetchone()
    print(f"read {len(rows):,} award rows from {len(award_files)} files; {len(programs):,} grant programs")
    why = Counter(r[2] for r in repeats)
    print(f"dropped {len(repeats):,} rows published again in a later upload: {dict(why)}")
    print(f"awards: {n:,}, ${amt or 0:,.0f}; {sum(1 for r in out_rows if r[23] > 1):,} rows have identical twins "
          f"in the same upload (kept as separate awards)")
    print(f"awards without a program match: {sum(1 for r in out_rows if not r[24]):,}; "
          f"without an amount: {sum(1 for r in out_rows if r[9] is None):,}; "
          f"cancelled: {sum(1 for r in out_rows if r[20] != 'publish'):,}")
    for fy, c, t in con.execute("""SELECT fiscal_year, count(*), sum(amount) FROM awards GROUP BY 1 ORDER BY 1""").fetchall():
        print(f"  {fy}: {c:>7,} awards ${t or 0:>18,.0f}")
    con.close()


if __name__ == "__main__":
    main()
