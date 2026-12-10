"""IRS political organizations (Section 527) from the IRS full data file.

    python -m influence.stage_527 PolOrgsFullData.zip irs527.duckdb [--since 2019]

The IRS file (forms.irs.gov/app/pod/dataDownload/fullData) holds every Form 8871 notice and
Form 8872 report since 2000, pipe separated, one record per line:
  1  Form 8871 (who the group is)       D  its officers      R  related groups
  2  Form 8872 (a report)                A  contributions     B  expenditures
Only reports for periods ending in or after --since are kept.

Tables written:
  orgs      one row per EIN: name, city, state, purpose (newest notice or report wins)
  officers  directors and officers named on Form 8871
  related   related and connected organizations named on Form 8871
  contribs  Schedule A contributions: org EIN, contributor, city, state, employer, occupation, amount, date
  expends   Schedule B expenditures: org EIN, recipient, city, state, amount, date, purpose
"""
import io
import os
import sys
import zipfile

import duckdb
import pandas as pd


def d8(s):
    s = (s or "").strip()
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}" if len(s) == 8 and s.isdigit() else None


def main(argv=None):
    a = argv or sys.argv[1:]
    src, out = a[0], a[1]
    since = int(a[a.index("--since") + 1]) if "--since" in a else 2019
    z = zipfile.ZipFile(src)
    f = io.TextIOWrapper(z.open(z.infolist()[0]), encoding="latin-1", newline="\n")
    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)
    orgs = {}
    officers, related = [], []
    buf = {"A": [], "B": []}
    keep_form = {}
    n = {"A": 0, "B": 0}

    def flush(kind):
        if not buf[kind]:
            return
        cols = (["form_id", "ein", "org", "name", "city", "state", "zip", "employer", "amount", "occupation", "agg", "date"]
                if kind == "A" else
                ["form_id", "ein", "org", "name", "city", "state", "zip", "employer", "amount", "occupation", "date", "purpose"])
        df = pd.DataFrame(buf[kind], columns=cols)
        df["amount"] = pd.to_numeric(df["amount"], errors="coerce")
        tbl = "contribs" if kind == "A" else "expends"
        con.register("df", df)
        if n[kind] == 0:
            con.execute(f"CREATE TABLE {tbl} AS SELECT * FROM df")
        else:
            con.execute(f"INSERT INTO {tbl} SELECT * FROM df")
        con.unregister("df")
        n[kind] += len(df)
        buf[kind].clear()

    for line in f:
        p = line.rstrip("\r\n").split("|")
        rt = p[0]
        if rt == "A" and len(p) >= 17:
            if keep_form.get(p[1]):
                buf["A"].append([p[1], p[4], p[3], p[5].strip(), p[8].strip().upper(), p[9].strip().upper(), p[10][:5],
                                 p[12].strip(), p[13], p[14].strip(), p[15], d8(p[16])])
                if len(buf["A"]) >= 500_000:
                    flush("A")
        elif rt == "B" and len(p) >= 17:
            if keep_form.get(p[1]):
                buf["B"].append([p[1], p[4], p[3], p[5].strip(), p[8].strip().upper(), p[9].strip().upper(), p[10][:5],
                                 p[12].strip(), p[13], p[14].strip(), d8(p[15]), p[16].strip()[:300]])
                if len(buf["B"]) >= 500_000:
                    flush("B")
        elif rt == "2" and len(p) >= 45:
            form_id, end = p[2], d8(p[4])
            keep_form[form_id] = bool(end and int(end[:4]) >= since)
            ein = p[10]
            prev = orgs.get(ein)
            if not prev or (end or "") >= prev["as_of"]:
                orgs[ein] = dict(ein=ein, name=p[9].strip(), city=p[13].strip().upper(), state=p[14].strip().upper(),
                                 purpose=(prev or {}).get("purpose"), as_of=end or "", email=p[17].strip())
        elif rt == "1" and len(p) >= 40:
            ein = p[6]
            when = (p[-4] or "")[:10]
            prev = orgs.get(ein)
            purpose = p[-6].strip()[:300] if len(p) > 6 else None
            if not prev:
                orgs[ein] = dict(ein=ein, name=p[7].strip(), city=p[10].strip().upper(), state=p[11].strip().upper(),
                                 purpose=purpose, as_of=when, email=p[14].strip())
            elif purpose and not prev.get("purpose"):
                prev["purpose"] = purpose
        elif rt == "D" and len(p) >= 13:
            officers.append(dict(form_id=p[1], ein=p[4], org=p[3], name=p[5].strip(), title=p[6].strip(),
                                 city=p[9].strip().upper(), state=p[10].strip().upper()))
        elif rt == "R" and len(p) >= 13:
            related.append(dict(form_id=p[1], ein=p[4], org=p[3], name=p[5].strip(), relation=p[6].strip(),
                                contact=p[7].strip(), city=p[9].strip().upper(), state=p[10].strip().upper()))
    flush("A")
    flush("B")
    odf = pd.DataFrame(list(orgs.values()))
    con.execute("CREATE TABLE orgs AS SELECT * FROM odf")
    ofdf = pd.DataFrame(officers)
    con.execute("CREATE TABLE officers AS SELECT DISTINCT ein, name, title, city, state FROM ofdf")
    rdf = pd.DataFrame(related)
    con.execute("CREATE TABLE related AS SELECT DISTINCT ein, name, relation, city, state FROM rdf")
    print("orgs", len(orgs), "contributions", n["A"], "expenditures", n["B"], "officers", len(officers))
    con.close()


if __name__ == "__main__":
    main()
