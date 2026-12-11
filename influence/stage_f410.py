"""Stage Form 410 (statements of organization) and Form 501 (candidate intention statements) from the
CAL-ACCESS export: who runs, sponsors and controls each committee, and the office each candidate declared.

    python -m influence.stage_f410 RAW f410.duckdb [--calaccess stage.duckdb]

RAW is the folder of cleaned .TSV files (CalAccess/DATA, cleaned as in stage_calaccess.py) or dbwebexport.zip
itself (the four members needed are cleaned into a temporary folder). With --calaccess, committee ids are
mapped the way load_calaccess keys committee nodes (canon table first, then the filer cross-reference), so
the loader's edges land on the existing committee nodes.

A Form 410 filing id stays with a committee for its whole life: each amendment is a dated restatement of who
the treasurer, officers and sponsors are at that time (half of all statements span two years or more between
the first and the latest amendment). So the latest amendment of each filing is the committee's current
statement and the earlier amendments are its history. Both are kept: rows from the committee's current
statement are marked `current`, and every role carries the first and last statement date that lists it.

Tables
  lookup       CAL-ACCESS code lookups (office, district, party, jurisdiction, election and statement types)
  so_cvr       every statement (each amendment) of every Form 410, 400 and 402: committee facts and treasurer
  so_lines     every person, sponsor, candidate and ballot measure line on those statements, with a role
  roles        so_lines people plus the treasurer from each cover: one row per statement, role and person
  officers     one row per committee, role and person: treasurer, assistant treasurer, principal officer (title),
               proponent, slate mailer content approver; first and last statement dates; current or not
  sponsors     one row per committee and sponsoring organization
  controllers  candidates, officeholders and measure proponents named as controlling the committee, and other
               committees named as controlled by the same candidate
  purposes     candidates and ballot measures a primarily formed committee was formed to support or oppose
  committees   one row per committee: facts from its current statement
  cand501      Form 501/502 candidate statements (latest amendment of each): office, district, party, year
  stage_meta
"""
import argparse
import io
import os
import re
import shutil
import tempfile
import time
import zipfile

import duckdb
import pandas as pd

from .normalize import clean, first_name, org_key
from .stage_calaccess import D, reader

FILES = ("CVR_SO_CD", "CVR2_SO_CD", "F501_502_CD", "LOOKUP_CODES_CD")

# Words that mark the part of a name field that is a job title ("Stapleton, President", "MODESTO-ASSISTANT
# TREASURER", "GLEICHER - BOARD MEMBER", "MUNGER, JR./PROPONENT").
TITLE_WORDS = (r"PRESIDENT|VICE|VP|CHAIR\w*|CO ?CHAIR\w*|SECRETARY|TREASURER|ASST|ASS?IS?TANT|DIRECTOR|EXECUTIVE|EXEC|"
               r"BOARD|MEMBER|TRUSTEE|OFFICER|PRINCIPAL|PROPONENT|MEASURE|REFERENDUM|INITIATIVE|CEO|CFO|COO|MANAGER|"
               r"MGR|COUNSEL|ADMINISTRATOR|COORDINATOR|REPRESENTATIVE|AGENT|FOUNDER|OWNER|PARTNER|CANDIDATE|"
               r"CONTROLLER|COMMISSIONER|DELEGATE|ORGANIZER|CUSTODIAN|CHIEF|GOVERNOR|SENATOR|ASSEMBLYMEMBER|"
               r"ASSEMBLYMAN|ASSEMBLYWOMAN|MAYOR|SUPERVISOR|COUNCILMEMBER|COUNCILMAN|COUNCILWOMAN|PAC|POLITICAL|"
               r"LEGISLATIVE|GOVERNMENTAL|AFFAIRS|ATTORNEY|BUSINESS|FINANCIAL|STAFF|ADVISOR|CONSULTANT|OFFICEHOLDER")
TITLE_RE = re.compile(rf"\b({TITLE_WORDS})\b")
SUFFIXES = {"JR", "SR", "II", "III", "IV", "ESQ", "MD", "PHD", "DDS", "CPA", "JD", "RN", "DO"}
ASSISTANT_TREASURER = re.compile(r"\b(?:ASST|AS+IS?T\w*)\b.*\bTREAS", re.I)
OFFICES = {"ASSEMBLY": "State Assembly", "STATE SENATE": "State Senate", "MEMBER BOARD OF EQUALIZATION": "Board of Equalization"}
SMALL = {"of", "and", "the", "for", "on", "in", "to", "a"}
NAMED_ROLES = ("sponsor", "measure", "controlled committee", "other")   # lines that name an organization, not a person
ORG_WORDS = re.compile(r"\b(INC|LLC|LLP|LP|CORP|CORPORATION|COMPANY|CO|ASSOCIATION|ASSN|ASSOC|UNION|LOCAL|COUNCIL|"
                       r"COMMITTEE|PAC|FUND|FOUNDATION|PARTY|CLUB|GROUP|COALITION|INSTITUTE|SOCIETY|LEAGUE|FEDERATION|"
                       r"ENGINEERS|PROFESSIONAL|PROFESSIONALS|GOVERNMENT|CALIFORNIA|CALIFORNIANS|AMERICA|AMERICAN|NATIONAL|"
                       r"BANK|HOSPITAL|HEALTH|SYSTEMS|SERVICES|INDUSTRIES|ENTERPRISES|HOLDINGS|PARTNERS|TRUST|"
                       r"EMPLOYEES|WORKERS|TEACHERS|FIREFIGHTERS|OFFICERS|BUILDERS|CONTRACTORS|REALTORS|NURSES)\b")


NOT_NAME = {"FOR", "TO", "OF", "THE", "AND", "ON", "IN", "YES", "NO", "RE", "ELECT", "REELECT", "ASSEMBLY", "SENATE",
            "GOVERNOR", "COMMITTEE", "CAMPAIGN", "FRIENDS", "SUPPORTERS", "MEASURE", "PROP", "PROPOSITION", "OFFICEHOLDER"}


def org_like(s):
    return bool(ORG_WORDS.search(clean(s)))


def title_case(s):
    s = re.sub(r"\s+", " ", (s or "").strip())
    if not s or not s.isupper():
        return s or None
    words = s.lower().split(" ")
    return " ".join(w if (i and w in SMALL) else w[:1].upper() + w[1:] for i, w in enumerate(words))


NO_NAME = re.compile(r"^(NO|NONE|N A|NA|VACANT|TBD|PENDING|UNKNOWN|SAME|SAME AS ABOVE|SEE ATTACHED)( |$)")


def split_name(last, first):
    """Separate a job title typed into the last-name field: ('Stapleton, President', 'Jerilyn') ->
    ('Stapleton', 'Jerilyn', 'President'). A first name typed after a comma is used when the first-name field
    is empty ('Smith, John', ''). Suffixes (Jr., III) are dropped, as person_key drops them."""
    s = re.sub(r"\s+", " ", (last or "").strip())
    titles = [t.strip() for t in re.findall(r"\(([^)]*)\)", s) if t.strip()]
    s = re.sub(r"\([^)]*\)?", " ", s)
    s = re.sub(rf"-(?=\s*(?:{TITLE_WORDS})\b)", " - ", s, flags=re.I)        # "MODESTO-ASSISTANT TREASURER"
    parts = [p.strip(" .") for p in re.split(r"\s*(?:,|/|;|\s-\s|\s–\s)\s*", s) if p.strip(" .")]
    name, extra = (parts[0], parts[1:]) if parts else ("", [])
    toks = name.split()
    for i in range(1, len(toks)):          # title words after the name with no separator: "Murphy President"
        if TITLE_RE.search(clean(toks[i])):
            j = i
            while j > 1 and re.fullmatch(r"[A-Z]{2,5}", toks[j - 1]):    # an acronym before it: "Goldberg CTA President"
                j -= 1
            titles.insert(0, " ".join(toks[j:]))
            name = " ".join(toks[:j])
            break
    first = (first or "").strip()
    ftoks = [t for t in re.split(r"[\s,:/]+", first) if t]
    if any(TITLE_RE.search(clean(t)) for t in ftoks):    # "PAC Officer: John", "President/CEO Todd", "PAC Officer:"
        keep = [t for t in ftoks if not TITLE_RE.search(clean(t))]
        titles.append(" ".join(t for t in ftoks if TITLE_RE.search(clean(t))))
        first = " ".join(keep)
    for p in extra:
        u = clean(p)
        if u in SUFFIXES or not u:
            continue
        if TITLE_RE.search(u):
            titles.append(p)
        elif not first:
            first = p
    title = "; ".join(title_case(t) for t in titles if t) or None
    if NO_NAME.match(clean(name)) or NO_NAME.match(clean(first)):
        return "", "", title
    toks = clean(name).split()
    if not first and len(toks) in (2, 3) and not org_like(name) and not set(toks) & NOT_NAME:
        toks = name.split()                                       # "Jon Edwards" typed in the last-name field
        name, first = toks[-1], " ".join(toks[:-1])
    return name.strip(), first, title


def raw_folder(raw):
    """The folder of cleaned TSVs, or the needed zip members cleaned (UTF-8, no carriage returns) into a new
    temporary folder. Returns (folder, folder to delete afterwards or None)."""
    if os.path.isdir(raw):
        return raw, None
    tmp = tempfile.mkdtemp(prefix="f410_raw_")
    with zipfile.ZipFile(raw) as z:
        members = {os.path.basename(n).upper(): n for n in z.namelist()}
        for f in FILES:
            m = members.get(f + ".TSV")
            if not m:
                continue
            with z.open(m) as src, open(os.path.join(tmp, f + ".TSV"), "w", encoding="utf-8") as dst:
                for line in io.TextIOWrapper(src, encoding="utf-8", errors="ignore", newline=""):
                    dst.write(line.replace("\r", ""))
    return tmp, tmp


def sane(col):
    """A date, or NULL for typed years such as 0011 or 2206."""
    return f"CASE WHEN {D(col)} BETWEEN DATE '1990-01-01' AND current_date + 400 THEN {D(col)} END"


def flag(col):
    return f"(upper(trim(coalesce({col}, ''))) IN ('X', 'Y'))"


def committee_ids(cal, ids, log=print):
    """Raw committee id -> the id load_calaccess keys the committee node by (canon, else the id itself when it
    files or is a known filer, else its cross-reference), as in load_calaccess.fid_of and committee()."""
    if not cal:
        return {}
    s = duckdb.connect(cal, read_only=True)
    try:
        canon = dict(s.execute("SELECT id, cid FROM canon").fetchall())
    except duckdb.CatalogException:
        canon = {}
    files = {r[0] for r in s.execute("SELECT DISTINCT filer_id FROM cvr").fetchall()}
    s.execute("CREATE TEMP TABLE want AS SELECT unnest(?::VARCHAR[]) id", [sorted(ids)])
    filers = {r[0] for r in s.execute("SELECT f.filer_id FROM filers f JOIN want w ON w.id = f.filer_id").fetchall()}
    xref = dict(s.execute("SELECT x.xref_id, min(x.filer_id) FROM xref x JOIN want w ON w.id = x.xref_id GROUP BY 1").fetchall())
    s.close()
    out = {}
    for x in ids:
        c = canon[x] if x in canon else (x if x in files or x in filers else xref.get(x, x))
        out[x] = canon.get(c, c)
    log(f"committee ids mapped through the CAL-ACCESS stage: {sum(1 for k, v in out.items() if k != v):,} of {len(out):,} changed")
    return out


def line_role(ent, item, raw_first, bal_num, bal_juris, title):
    """Role of one CVR2_SO line. ITEM_CD names the section of the form; ENTITY_CD is filled unevenly (assistant
    treasurers are often coded POF with item ATR), so the section wins where the two disagree. A controlled-
    committee line names a person when the first-name field is filled, else another committee."""
    ent, item = (ent or "").upper().strip(), (item or "").upper().strip()
    if item == "SPO" or ent == "SPO":
        return "sponsor"
    if ent in ("BNM", "BMN"):
        return "measure"
    if item == "PFC":
        if ent == "BNM" or bal_num or bal_juris:
            return "measure"
        return "candidate"
    if ent == "PRO":
        return "proponent"
    if ent == "ATH":
        return "slate mailer"
    if item == "ATR" or ent == "ATR" or ASSISTANT_TREASURER.search(title or ""):
        return "assistant treasurer"
    if ent in ("CAO", "CTL") and item != "POF":
        return "controlling candidate" if (raw_first or "").strip() else "controlled committee"
    if ent in ("POF", "OFF", "CAO") or item == "POF":
        return "principal officer"
    return "other"


def stage(raw, out, cal=None, log=print):
    t0 = time.time()
    folder, tmp = raw_folder(raw)
    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)
    R = lambda n: reader(folder, n)

    con.execute(f"""CREATE TABLE lookup AS SELECT try_cast(CODE_TYPE AS INT) code_type, try_cast(CODE_ID AS INT) code_id,
                    trim(CODE_DESC) code_desc FROM {R('LOOKUP_CODES_CD')} WHERE try_cast(CODE_ID AS INT) IS NOT NULL""")

    # ---- statements (every amendment) ----
    con.execute(f"""CREATE TABLE so_cvr AS
        SELECT trim(FILING_ID) filing_id, try_cast(AMEND_ID AS INT) amend_id, upper(trim(FORM_TYPE)) form,
               trim(FILER_ID) filer_id, trim(FILER_ID) cmte_id, upper(trim(ENTITY_CD)) entity_cd,
               trim(concat_ws(' ', nullif(trim(FILER_NAMF), ''), trim(FILER_NAML))) name,
               try_cast(REPORT_NUM AS INT) report_num, {sane('RPT_DATE')} rpt_date, {sane('QUALFY_DT')} qual_date,
               {sane('TERM_DATE')} term_date, upper(trim(CITY)) city, upper(trim(ST)) st,
               trim(TRES_NAML) tres_last, trim(TRES_NAMF) tres_first, upper(trim(TRES_CITY)) tres_city,
               upper(trim(TRES_ST)) tres_st, upper(trim(ACTVTY_LVL)) activity, {flag('CONTROL_CB')} controlled,
               {flag('PRIMFC_CB')} primarily_formed, {flag('GENPURP_CB')} general_purpose,
               {flag('SPONSOR_CB')} sponsored, {flag('BRDBASE_CB')} broad_based,
               {sane('SMCONT_QUALDT')} small_contributor_date, trim(GPC_DESCR) gpc_descr,
               trim(BANK_NAM) bank_name, upper(trim(BANK_CITY)) bank_city, upper(trim(BANK_ST)) bank_st,
               {sane('ACCT_OPENDT')} acct_open, trim(SURPLUSDSP) surplus,
               try_cast(AMEND_ID AS INT) = max(try_cast(AMEND_ID AS INT)) OVER (PARTITION BY FILING_ID) latest
        FROM {R('CVR_SO_CD')} WHERE FILING_ID IS NOT NULL AND FILER_ID IS NOT NULL""")
    raw_lines = con.execute(f"""
        SELECT trim(l.FILING_ID), try_cast(l.AMEND_ID AS INT), try_cast(l.LINE_ITEM AS INT), c.filer_id, c.rpt_date,
               upper(trim(l.ENTITY_CD)), upper(trim(l.ITEM_CD)), trim(l.ENTY_NAML), trim(l.ENTY_NAMF),
               upper(trim(l.MAIL_CITY)), upper(trim(l.MAIL_ST)), nullif(trim(l.CMTE_ID), ''), trim(l.IND_GROUP),
               upper(trim(l.OFFICE_CD)), trim(l.OFFIC_DSCR), upper(trim(l.JURIS_CD)), trim(l.JURIS_DSCR),
               trim(l.DIST_NO), trim(l.BAL_NUM), trim(l.BAL_JURIS), upper(trim(l.SUP_OPP_CD)), trim(l.YEAR_ELECT),
               trim(l.POF_TITLE), trim(l.PARTY_NAME)
        FROM {R('CVR2_SO_CD')} l JOIN so_cvr c ON c.filing_id = trim(l.FILING_ID) AND c.amend_id = try_cast(l.AMEND_ID AS INT)""").fetchall()
    log(f"so_cvr       {con.execute('SELECT COUNT(*) FROM so_cvr').fetchone()[0]:>9,} statements "
        f"({con.execute('SELECT COUNT(DISTINCT filing_id) FROM so_cvr').fetchone()[0]:,} filings); lines {len(raw_lines):,}")

    # committee ids as the graph keys them
    ids = {r[0] for r in con.execute("SELECT DISTINCT filer_id FROM so_cvr").fetchall()}
    ids |= {r[11].strip() for r in raw_lines if r[11] and r[11].strip().isdigit()}
    cmap = committee_ids(cal, ids, log)
    if cmap:
        m = pd.DataFrame(list(cmap.items()), columns=["raw", "cid"])
        con.register("cmap_df", m)
        con.execute("UPDATE so_cvr SET cmte_id = m.cid FROM cmap_df m WHERE m.raw = so_cvr.filer_id")
        con.unregister("cmap_df")

    # ---- lines, with a role and the job title split out of the name ----
    cid_of = dict(con.execute("SELECT DISTINCT filer_id, cmte_id FROM so_cvr").fetchall())
    out_rows = []
    for (fil, am, li, filer, rd, ent, item, last, first, city, st, ref, ind, off, offd, jur, jurd, dist, baln, balj,
         so, yr, ptitle, party) in raw_lines:
        nm, fn, emb = split_name(last, first)
        title = title_case(ptitle) or emb
        role = line_role(ent, item, first, baln, balj, title)
        if role in NAMED_ROLES:
            # organizations, measures and committees: the whole name field, no title split
            nm, fn = re.sub(r"\s+", " ", (last or "").strip()), None
            if role == "sponsor" and first and first.strip():
                if org_like(first) or org_like(last):    # "Professional Engineers in" + "California Government PECG"
                    nm = f"{first.strip()} {nm}"
                else:                                    # a person named as sponsor
                    fn = first.strip()
            key = (f"{clean(nm)}|{first_name(fn)}" if fn else org_key(nm)) or None
        else:
            key = f"{clean(nm)}|{first_name(fn)}"
        ref = ref.strip() if ref else None
        out_rows.append((fil, am, li, filer, cid_of.get(filer, filer), rd, ent, item, role, nm or None, fn or None, title,
                         (last or "").strip() or None, city, st, cmap.get(ref, ref) if ref else None, ind or None,
                         off or None, offd or None, jur or None, jurd or None, dist or None, baln or None, balj or None,
                         so or None, yr or None, party or None, key))
    cols = ["filing_id", "amend_id", "line_item", "filer_id", "cmte_id", "rpt_date", "entity_cd", "item_cd", "role",
            "last", "first", "title", "raw_name", "city", "st", "ref_cmte_id", "ind_group", "office_cd", "office_dscr",
            "juris_cd", "juris_dscr", "dist_no", "bal_num", "bal_juris", "sup_opp", "year_elect", "party", "pkey"]
    df = pd.DataFrame(out_rows, columns=cols)
    con.register("lines_df", df)
    # ord: a total order of lines (statement date, then filing, amendment and line), so that "the latest value"
    # is the same from run to run when two statements share a date
    con.execute("""CREATE TABLE so_lines AS
                   SELECT l.*, c.latest,
                          struct_pack(d := l.rpt_date, f := try_cast(l.filing_id AS BIGINT),
                                      a := try_cast(l.amend_id AS INT), i := try_cast(l.line_item AS INT)) ord
                   FROM lines_df l JOIN so_cvr c ON c.filing_id = l.filing_id AND c.amend_id = l.amend_id""")
    con.unregister("lines_df")
    del df, out_rows, raw_lines

    # The committee's current statement: latest amendment of its most recent filing.
    con.execute("""CREATE TABLE cur AS SELECT cmte_id, filing_id, amend_id, rpt_date FROM so_cvr WHERE latest
                   QUALIFY row_number() OVER (PARTITION BY cmte_id ORDER BY rpt_date DESC NULLS LAST,
                                              try_cast(filing_id AS BIGINT) DESC) = 1""")

    # ---- roles: people on the lines plus the treasurer on each cover ----
    tres = []
    for fil, am, filer, cid, rd, last, first, city, st in con.execute(
            """SELECT filing_id, amend_id, filer_id, cmte_id, rpt_date, tres_last, tres_first, tres_city, tres_st
               FROM so_cvr WHERE tres_last IS NOT NULL AND tres_last <> ''""").fetchall():
        nm, fn, title = split_name(last, first)
        if nm:
            tres.append((fil, am, filer, cid, rd, "treasurer", nm, fn or None, title, city, st, f"{clean(nm)}|{first_name(fn)}"))
    tdf = pd.DataFrame(tres, columns=["filing_id", "amend_id", "filer_id", "cmte_id", "rpt_date", "role", "last", "first",
                                      "title", "city", "st", "pkey"])
    con.register("tres_df", tdf)
    con.execute("""CREATE TABLE roles AS
        SELECT filing_id, amend_id, filer_id, cmte_id, rpt_date, role, last, first, title, city, st, pkey, office_cd, dist_no,
               ord
        FROM so_lines WHERE role IN ('principal officer', 'assistant treasurer', 'proponent', 'slate mailer',
                                     'controlling candidate') AND last IS NOT NULL
        UNION ALL
        SELECT filing_id, amend_id, filer_id, cmte_id, rpt_date, role, last, first, title, city, st, pkey, NULL, NULL,
               struct_pack(d := rpt_date, f := try_cast(filing_id AS BIGINT), a := try_cast(amend_id AS INT), i := 0)
        FROM tres_df""")
    con.unregister("tres_df")

    con.execute("""CREATE TABLE officers AS
        SELECT r.cmte_id, r.role, r.pkey,
               arg_max(r.last, r.ord) last, arg_max(r.first, r.ord) first,
               arg_max(r.city, r.ord) FILTER (WHERE r.city IS NOT NULL) city,
               arg_max(r.st, r.ord) FILTER (WHERE r.st IS NOT NULL) st,
               arg_max(r.title, r.ord) FILTER (WHERE r.title IS NOT NULL) title,
               min(r.rpt_date) first_date, max(r.rpt_date) last_date,
               count(DISTINCT r.filing_id || '/' || r.amend_id) n,
               arg_max(r.filing_id, r.ord) filing_id, arg_max(r.amend_id, r.ord) amend_id,
               bool_or(c.cmte_id IS NOT NULL) current
        FROM roles r LEFT JOIN cur c ON c.cmte_id = r.cmte_id AND c.filing_id = r.filing_id AND c.amend_id = r.amend_id
        WHERE r.role <> 'controlling candidate' AND r.pkey NOT LIKE '|%'
        GROUP BY 1, 2, 3""")
    con.execute("""CREATE TABLE sponsors AS
        SELECT l.cmte_id, l.pkey skey, arg_max(l.last, l.ord) name, arg_max(l.raw_name, l.ord) raw_name,
               arg_max(l.city, l.ord) FILTER (WHERE l.city IS NOT NULL) city,
               arg_max(l.st, l.ord) FILTER (WHERE l.st IS NOT NULL) st,
               arg_max(l.ind_group, l.ord) FILTER (WHERE l.ind_group IS NOT NULL) ind_group,
               min(l.rpt_date) first_date, max(l.rpt_date) last_date, count(DISTINCT l.filing_id || '/' || l.amend_id) n,
               arg_max(l.filing_id, l.ord) filing_id, bool_or(c.cmte_id IS NOT NULL) current
        FROM so_lines l LEFT JOIN cur c ON c.cmte_id = l.cmte_id AND c.filing_id = l.filing_id AND c.amend_id = l.amend_id
        WHERE l.role = 'sponsor' AND l.pkey IS NOT NULL AND l.pkey <> ''
        GROUP BY 1, 2""")
    con.execute("""CREATE TABLE controllers AS
        SELECT l.cmte_id, l.role, l.pkey key, arg_max(l.last, l.ord) last, arg_max(l.first, l.ord) first,
               arg_max(l.ref_cmte_id, l.ord) FILTER (WHERE l.ref_cmte_id IS NOT NULL) ref_cmte_id,
               arg_max(l.office_cd, l.ord) FILTER (WHERE l.office_cd IS NOT NULL) office_cd,
               arg_max(l.dist_no, l.ord) FILTER (WHERE l.dist_no IS NOT NULL) dist_no,
               min(l.rpt_date) first_date, max(l.rpt_date) last_date, arg_max(l.filing_id, l.ord) filing_id,
               bool_or(c.cmte_id IS NOT NULL) current
        FROM so_lines l LEFT JOIN cur c ON c.cmte_id = l.cmte_id AND c.filing_id = l.filing_id AND c.amend_id = l.amend_id
        WHERE l.role IN ('controlling candidate', 'controlled committee', 'proponent') AND coalesce(l.pkey, '') NOT IN ('', '|')
        GROUP BY 1, 2, 3""")
    con.execute("""CREATE TABLE purposes AS
        SELECT l.cmte_id, l.role kind, coalesce(l.pkey, '') key, upper(coalesce(l.sup_opp, '')) sup_opp,
               arg_max(l.last, l.ord) name, arg_max(l.first, l.ord) first,
               arg_max(l.bal_num, l.ord) FILTER (WHERE l.bal_num IS NOT NULL) bal_num,
               arg_max(l.bal_juris, l.ord) FILTER (WHERE l.bal_juris IS NOT NULL) bal_juris,
               arg_max(l.juris_cd, l.ord) FILTER (WHERE l.juris_cd IS NOT NULL) juris_cd,
               arg_max(l.office_cd, l.ord) FILTER (WHERE l.office_cd IS NOT NULL) office_cd,
               arg_max(l.dist_no, l.ord) FILTER (WHERE l.dist_no IS NOT NULL) dist_no,
               min(l.rpt_date) first_date, max(l.rpt_date) last_date, arg_min(l.filing_id, l.ord) filing_id,
               bool_or(c.cmte_id IS NOT NULL) current
        FROM so_lines l LEFT JOIN cur c ON c.cmte_id = l.cmte_id AND c.filing_id = l.filing_id AND c.amend_id = l.amend_id
        WHERE l.role IN ('measure', 'candidate') GROUP BY 1, 2, 3, 4""")
    con.execute("""CREATE TABLE committees AS
        WITH h AS (SELECT cmte_id, min(rpt_date) first_date, count(*) statements, list(DISTINCT filer_id) filer_ids,
                          min(qual_date) qual_first FROM so_cvr GROUP BY 1),
             spo AS (SELECT cmte_id, list(name ORDER BY name) FILTER (WHERE current) sponsors_now, count(*) sponsors_ever
                     FROM sponsors GROUP BY 1)
        SELECT c.cmte_id, s.name, s.form, s.entity_cd, h.filer_ids, s.filing_id, s.amend_id, s.rpt_date latest_date,
               h.first_date, h.statements, coalesce(s.qual_date, h.qual_first) qual_date, s.term_date, s.city, s.st,
               s.activity, s.controlled, s.primarily_formed, s.general_purpose, s.sponsored, s.broad_based,
               s.small_contributor_date, s.gpc_descr, s.bank_name, s.bank_city, s.acct_open,
               trim(concat_ws(' ', s.tres_first, s.tres_last)) treasurer, spo.sponsors_now, coalesce(spo.sponsors_ever, 0) sponsors_ever
        FROM cur c JOIN so_cvr s USING (cmte_id, filing_id, amend_id) JOIN h USING (cmte_id) LEFT JOIN spo USING (cmte_id)""")

    # ---- Form 501/502 candidate statements, codes decoded ----
    con.execute(f"""CREATE TABLE cand501 AS
        WITH f AS (SELECT * FROM (SELECT *, row_number() OVER (PARTITION BY FILING_ID ORDER BY try_cast(AMEND_ID AS INT) DESC) rk
                                  FROM {R('F501_502_CD')}) WHERE rk = 1),
             lk AS (SELECT code_id, code_desc FROM lookup)
        SELECT trim(f.FILING_ID) filing_id, try_cast(f.AMEND_ID AS INT) amend_id, upper(trim(f.FORM_TYPE)) form,
               trim(f.FILER_ID) filer_id, nullif(nullif(trim(f.COMMITTEE_ID), ''), 'NaN') committee_id,
               {sane('f.RPT_DATE')} rpt_date, {sane('f.ELECT_DATE')} elect_date,
               trim(f.CAND_NAML) last, trim(f.CAND_NAMF) first, upper(trim(f.CAND_CITY)) city, upper(trim(f.CAND_ST)) st,
               try_cast(f.OFFICE_CD AS INT) office_cd, o.code_desc office_code_desc, nullif(trim(f.OFFIC_DSCR), '') office_dscr,
               nullif(trim(f.AGENCY_NAM), '') agency, j.code_desc juris,
               try_cast(f.DISTRICT_CD AS INT) district_cd, d.code_desc district_code_desc, nullif(trim(f.DIST_NO), '') dist_no,
               p.code_desc party_code_desc, nullif(trim(f.PARTY), '') party_text,
               try_cast(f.YR_OF_ELEC AS INT) AS "year", e.code_desc AS election, s.code_desc AS statement
        FROM f LEFT JOIN lk o ON o.code_id = try_cast(f.OFFICE_CD AS INT) AND o.code_id BETWEEN 30001 AND 30999
               LEFT JOIN lk j ON j.code_id = try_cast(f.JURIS_CD AS INT) AND j.code_id BETWEEN 40501 AND 40599
               LEFT JOIN lk d ON d.code_id = try_cast(f.DISTRICT_CD AS INT) AND d.code_id BETWEEN 17001 AND 17999
               LEFT JOIN lk p ON p.code_id = try_cast(f.PARTY_CD AS INT) AND p.code_id BETWEEN 16001 AND 16999
               LEFT JOIN lk e ON e.code_id = try_cast(f.ELEC_TYPE AS INT) AND e.code_id BETWEEN 3001 AND 3999
               LEFT JOIN lk s ON s.code_id = try_cast(f.STMT_TYPE AS INT) AND s.code_id BETWEEN 10001 AND 10999""")
    # display office, district and party in the nightly race list's words ("State Assembly", "13", "Democratic")
    con.execute("ALTER TABLE cand501 ADD COLUMN office VARCHAR")
    con.execute("ALTER TABLE cand501 ADD COLUMN district VARCHAR")
    con.execute("ALTER TABLE cand501 ADD COLUMN party VARCHAR")
    upd = []
    for fil, ocd_desc, odscr, dcd, dno, pcd, ptxt in con.execute(
            "SELECT filing_id, office_code_desc, office_dscr, district_code_desc, dist_no, party_code_desc, party_text FROM cand501").fetchall():
        office = OFFICES.get((ocd_desc or "").upper()) or title_case(ocd_desc) or title_case(odscr)
        dist = re.sub(r"\D", "", dcd or "") or re.sub(r"\D", "", dno or "")
        dist = dist.lstrip("0") or None
        party = title_case(pcd) if pcd and pcd.upper() not in ("N/A", "UNKNOWN") else title_case(ptxt)
        upd.append((fil, office, dist, party))
    u = pd.DataFrame(upd, columns=["filing_id", "office", "district", "party"])
    con.register("u_df", u)
    con.execute("UPDATE cand501 SET office = u.office, district = u.district, party = u.party FROM u_df u WHERE u.filing_id = cand501.filing_id")
    con.unregister("u_df")

    con.execute("CREATE TABLE stage_meta AS SELECT ? AS source, ? AS calaccess_stage, now() AS staged_at", [raw, cal or ""])
    for t in ("so_cvr", "so_lines", "roles", "officers", "sponsors", "controllers", "purposes", "committees", "cand501"):
        log(f"{t:12} {con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]:>9,} rows")
    for role, n, cur_n in con.execute("""SELECT role, count(*), count(*) FILTER (WHERE current) FROM officers
                                          GROUP BY 1 ORDER BY 2 DESC""").fetchall():
        log(f"  officers {role:20} {n:>8,} ({cur_n:,} on the current statement)")
    con.close()
    if tmp:
        shutil.rmtree(tmp, ignore_errors=True)
    log(f"done in {time.time() - t0:.0f}s")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("raw", help="folder of cleaned CAL-ACCESS .TSV files, or dbwebexport.zip")
    p.add_argument("out", help="f410.duckdb to write")
    p.add_argument("--calaccess", help="stage.duckdb from influence.stage_calaccess, to key committees as the graph does")
    a = p.parse_args(argv)
    stage(a.raw, a.out, a.calaccess)


if __name__ == "__main__":
    main()
