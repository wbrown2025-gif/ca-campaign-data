"""Which side each group took on a bill, from the Legislature's committee and floor analyses.

    python -m influence.stage_analyses OUT.duckdb pubinfo_2019.zip pubinfo_2021.zip ...
    python -m influence.stage_analyses OUT.duckdb --update pubinfo_2027.zip   # replace only that session's rows

The leginfo pubinfo archives carry every bill analysis as a Word file (BILL_ANALYSIS_TBL_*.lob).
Committee staff list the groups registered in support and in opposition at the end of each
analysis. This reads those lists into a table:

  positions(session, kind, num, org, position, sponsor, analysis_date, committee, analysis_type)

position is support, oppose, support_if_amended, oppose_unless_amended or neutral. sponsor is true
when the analysis marks the group as the bill's sponsor or source.
"""
import html, re, sys, time, zipfile

import duckdb

BILL = re.compile(r"^(\d{4})\d{4}\d([A-Z]+)(\d+)$")
HEAD_SUP = re.compile(r"^(registered\s+)?support(\s*(/|and)\s*opposition)?\s*:?\s*$", re.I)
HEAD_OPP = re.compile(r"^(registered\s+)?opposition\s*:?\s*$", re.I)
SUBHEAD = {re.compile(r"^support\s+if\s+amended\s*:?$", re.I): "support_if_amended",
           re.compile(r"^oppose\s+unless\s+amended\s*:?$", re.I): "oppose_unless_amended",
           re.compile(r"^(neutral|concerns?)\s*:?$", re.I): "neutral",
           re.compile(r"^support\s*:?$", re.I): "support",
           re.compile(r"^opposition\s*:?$", re.I): "oppose"}
STOP = re.compile(r"^(analysis prepared by|-- ?end ?--|\*{3,}|related legislation|prior votes|arguments in|"
                  r"fiscal effect|comments|digest|staff comments|double referral|amendments|votes?:|prepared by|"
                  r"assembly floor|senate floor|consultant|counsel|.*\(916\))", re.I)
SKIP = re.compile(r"^(none( received| on file| submitted)?\.?|\d+ (private )?individuals?|several individuals|"
                  r"individuals|one individual|.*private individuals?|unknown|n/?a)\.?$", re.I)
SPONSOR = re.compile(r"\((co-?)?(sponsor|source)s?\)|\b(co-?)?sponsor\b", re.I)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


def lines(docx_bytes):
    import io
    x = zipfile.ZipFile(io.BytesIO(docx_bytes)).read("word/document.xml").decode("utf8", "ignore")
    x = re.sub(r"<w:(br|cr)\b[^>]*/>", "<w:t>\n</w:t>", x)
    out = []
    for q in re.findall(r"<w:p[ >].*?</w:p>", x, flags=re.S):
        t = html.unescape("".join(re.findall(r"<w:t(?: [^>]*)?>([^<]*)</w:t>", q)))
        out.extend(s.strip() for s in t.split("\n"))
    return [s for s in out if s]


def positions(ls):
    pos, cur = [], None
    for s in ls:
        s = re.sub(r"\((verified|unable to verify)[^)]*\)", "", s, flags=re.I).strip()
        m = re.match(r"^(support|opposition|oppose)\s*:\s*(\S.*)$", s, flags=re.I)
        if m and cur is not None or (m and len(m.group(2)) < 150):
            cur = "support" if m.group(1).lower() == "support" else "oppose"
            s = m.group(2)
        elif HEAD_SUP.match(s):
            cur = "support"
            continue
        elif HEAD_OPP.match(s):
            cur = "oppose"
            continue
        if cur is None:
            continue
        hit = next((v for k, v in SUBHEAD.items() if k.match(s)), None)
        if hit:
            cur = hit
            continue
        if STOP.match(s) or (s.isupper() and s.endswith(":") and len(s) < 60):
            cur = None
            continue
        if SKIP.match(s) or len(s) < 3 or len(s) > 200:
            continue
        sponsor = bool(SPONSOR.search(s))
        name = re.sub(r"\s*\((co-?)?(sponsor|source)s?\)\s*|\s*\(ORG\)\s*", " ", s, flags=re.I)
        name = re.sub(r"\s*;?\s*(co-?)?sponsor\s*$", "", name, flags=re.I).strip(" ,;.")
        if name:
            pos.append((name, cur, sponsor))
    return pos


def stage(out, zips, update=False):
    """update=True keeps what OUT already holds for sessions not in these zips (a refresh reads only the newest)."""
    con = duckdb.connect(out)
    con.execute(f"""CREATE {'TABLE IF NOT EXISTS' if update else 'OR REPLACE TABLE'} positions(session INT, kind VARCHAR,
                   num INT, org VARCHAR, position VARCHAR, sponsor BOOLEAN, analysis_date DATE, committee VARCHAR,
                   analysis_type VARCHAR)""")
    for path in zips:
        z = zipfile.ZipFile(path)
        meta = {}
        for raw in z.read("BILL_ANALYSIS_TBL.dat").decode("utf8", "ignore").splitlines():
            f = [c.strip("`") for c in raw.split("\t")]
            if len(f) < 11:
                continue
            m = BILL.match(f[1])
            if m:
                meta[f[10]] = (int(m.group(1)), m.group(2), int(m.group(3)), f[3], f[5], (f[8] or f[7])[:10])
        if update:
            for s in sorted({v[0] for v in meta.values()}):
                con.execute("DELETE FROM positions WHERE session = ?", [s])
        batch, n = [], 0
        for name, (session, kind, num, atype, cmte, adate) in meta.items():
            try:
                ls = lines(z.read(name))
            except Exception:  # noqa: BLE001 - a few lobs are not Word files
                continue
            for org, p, sp in positions(ls):
                batch.append((session, kind, num, org, p, sp, adate if adate and adate != "NULL" else None, cmte, atype))
            n += 1
            if len(batch) > 50000:
                con.executemany("INSERT INTO positions VALUES (?,?,?,?,?,?,?,?,?)", batch)
                batch = []
        if batch:
            con.executemany("INSERT INTO positions VALUES (?,?,?,?,?,?,?,?,?)", batch)
        log(path, "analyses read:", n)
    log(con.execute("SELECT position, count(*) FROM positions GROUP BY 1").fetchall())
    con.close()


if __name__ == "__main__":
    args = [x for x in sys.argv[1:] if x != "--update"]
    stage(args[0], args[1:], update="--update" in sys.argv[1:])
