"""Bill patterns: gut-and-amend.

  ga  Gut-and-amend: one amendment replaced a bill's contents wholesale. Each amended version is compared with the
      version before it (the short subject line, the "relating to" clause, the code sections in the long title and the
      Legislative Counsel's digest, with the text the amendment struck taken out); a swap is a pair whose subject line
      changed and whose digests share almost no distinctive words. Kept: swaps made in the second house, after June 1,
      or after the bill had already cleared a committee vote in that house, so the new contents skipped hearings the
      old ones got. For each: the authors before and after, the old and new subject, how the amendment was made (from
      the bill history), the committee votes on the new contents, the final status; the groups listed as supporting or
      opposing the new version in committee and floor analyses dated on or after the amendment; and what the
      supporters (or their same-name PACs) gave committees the new author controls in the 365 days before it.

Placeholder ("spot") bills filled in by their own house before any committee vote are the ordinary way bills are
written and are left out. Budget trailer bills are filled in from placeholder "Budget Act" bills by design; they are
kept but ranked last. Nothing here shows wrongdoing: authors reuse bills that stalled, and many groups support
hundreds of bills and give to most lawmakers.

    python -m influence.patterns_bills graph.db EXPORT_DIR bills.duckdb LEGINFO_DIR [positions.duckdb] [--dump TSV]

EXPORT_DIR must hold the export's ids.txt.gz; writes EXPORT_DIR/patterns.ga.json. LEGINFO_DIR holds the Legislature's
pubinfo downloads (pubinfo_YYYY.zip, or tables unzipped into one folder per session such as 2025/BILL_TBL.dat); a
table missing from a session folder, the bill histories and the bill text (.lob files) are read out of the zip.
positions.duckdb defaults to the file next to bills.duckdb.

"q7" (final votes within 72 hours of the last amendment, Proposition 54) is not built: the pubinfo version dates are
the days amendments were adopted, not when the text went into print, and proposed committee amendments are published
before they are adopted, so the data cannot time the 72 hours.
"""
import argparse
import datetime as dt
import html
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import zipfile
from collections import Counter, defaultdict

import duckdb
import numpy as np
import pandas as pd

from .normalize import ORG_SUFFIXES, org_key
from .patterns import row_ids

T0 = time.time()
KEEP = 12             # rows per name
TOP = 40              # rows in the top list
WINDOW = 365          # days of giving counted before the amendment
LATE_MONTH = 6        # amendments from June 1 on count as late
GIFTS_FROM = "2018-01-01"
KINDS = ("AB", "SB", "ACA", "SCA")
HOUSE = {"A": "Assembly", "S": "Senate"}

# A version pair is a swap when the subject line changed and the digests share almost nothing (TF-IDF cosine over
# subject, "relating to" clause and digest). The bands were set by reading pairs on either side of each cut.
COS_SURE = 0.15       # below this, a swap unless the subject line kept half its words
COS_LIKELY = 0.25     # below this, a swap if the subject lines share few distinctive words and no code section
COS_MAYBE = 0.45      # below this, a swap only if the subject lines share no word, the relating clause changed, no
                      # code section is shared and the amendment struck nearly all of the old digest
SUBJ_LIKELY = 0.20    # IDF-weighted cosine of the two subject lines

PARTY = re.compile(r"\b(DEMOCRATIC|REPUBLICAN|LIBERTARIAN|GREEN|PEACE AND FREEDOM|AMERICAN INDEPENDENT)\b.*"
                   r"\b(PARTY|CENTRAL COMMITTEE|COUNTY COMMITTEE|CLUB|CAUCUS|LEADERSHIP)\b|\bCAUCUS\b|\bPARTY OF CALIFORNIA\b", re.I)
PAC_TAIL = {"PAC", "STATE", "CALIFORNIA", "CA", "ISSUES", "SMALL", "CONTRIBUTOR", "COMMITTEE", "FUND", "FEDERAL"}
SUFFIX = re.compile(r",?\s+(JR|SR|II|III|IV)\.?$", re.I)
SPOT = re.compile(r"nonsubstantive|technical,? (and )?(clarifying )?(nonsubstantive )?changes?|"
                  r"intent of the Legislature to enact", re.I)
# Lines of the analyses' support and opposition lists that are not groups: vote tallies, dates, "None known",
# "Two individuals".
NOT_GROUP = re.compile(r"^\s*(ASSEMBLY|SENATE)\s*:?\s*\d|^\W*\d{1,2}/\d{1,2}/\d{2,4}\W*$|"
                       r"^(none( known| received| on file| of file)?|other( \(.*\))?)\.?\s*$|"
                       r"^(an?|one|two|three|four|five|six|seven|eight|nine|ten|\d+|numerous|several|many|multiple|various|"
                       r"over \d+|more than \d+|hundreds of|thousands of)\s+(private\s+)?(individuals?|citizens?|residents?|"
                       r"constituents?|people|persons)\b|^individuals?\b|^positions reflect|^click here to enter", re.I)

COLS = {
    "BILL_TBL": ["bill_id", "session_year", "session_num", "measure_type", "measure_num", "measure_state", "chapter_year",
                 "chapter_type", "chapter_session_num", "chapter_num", "latest_bill_version_id", "active_flg", "trans_uid",
                 "trans_update", "current_location", "current_secondary_loc", "current_house", "current_status", "days_31st"],
    "BILL_VERSION_TBL": ["bill_version_id", "bill_id", "version_num", "action_date", "action", "request_num", "subject",
                         "vote_required", "appropriation", "fiscal_committee", "local_program", "substantive_changes",
                         "urgency", "taxlevy", "bill_xml", "active_flg", "trans_uid", "trans_update"],
    "BILL_VERSION_AUTHORS_TBL": ["bill_version_id", "type", "house", "name", "contribution", "committee_members",
                                 "active_flg", "trans_uid", "trans_update", "primary_author_flg"],
    "BILL_HISTORY_TBL": ["bill_id", "bill_history_id", "action_date", "action", "trans_uid", "trans_update_dt",
                         "action_sequence", "action_code", "action_status", "primary_location", "secondary_location",
                         "ternary_location", "end_status"],
    "BILL_SUMMARY_VOTE_TBL": ["bill_id", "location_code", "vote_date_time", "vote_date_seq", "motion_id", "ayes", "noes",
                              "abstain", "vote_result", "trans_uid", "trans_update", "file_item_num", "file_location",
                              "display_lines", "session_date"],
    "BILL_MOTION_TBL": ["motion_id", "motion_text", "trans_uid", "trans_update"],
    "LOCATION_CODE_TBL": ["session_year", "location_code", "location_type", "consent_calendar_code", "description",
                          "long_description", "active_flg", "trans_uid", "trans_update", "inactive_file_flg"],
}


def log(*a):
    print(f"{time.time() - T0:6.0f}s", *a, flush=True)


def money(x):
    return f"${x:,.0f}"


def mdy(d):
    if d is None:
        return "?"
    if isinstance(d, str):
        d = dt.date.fromisoformat(d[:10])
    return f"{d.month}/{d.day}/{d.year}"


def bill_label(session, kind, num):
    return f"{kind} {num} ({session}-{str(session + 1)[2:]})"


def surname(full):
    full = SUFFIX.sub("", (full or "").strip())
    return full.split()[-1] if full else "the author"


def plural(n, word, many=None):
    return f"{n} {word if n == 1 else (many or word + 's')}"


def quoted(s, n=90):
    s = re.sub(r"\s+", " ", (s or "").strip()).rstrip(".")
    if len(s) > n:
        s = s[:n - 1].rstrip(" ,:;") + "…"
    return "“" + s + "”"


def frame(d, name, df):
    d.register("tmp_df", df)
    d.execute(f"create or replace table {name} as select * from tmp_df")
    d.unregister("tmp_df")


def ents_named(g, ids):
    ids = sorted({int(i) for i in ids if i is not None})
    out = {}
    for i in range(0, len(ids), 20000):
        chunk = ids[i:i + 20000]
        out.update(dict(g.execute(f"select id, name from entities where id in ({','.join(map(str, chunk))})").fetchall()))
    return out


# ------------------------------------------------------------------------------------------------ pubinfo
class Pubinfo:
    """Tables and bill text from the pubinfo downloads: an unzipped session folder if it has the table, else the zip."""

    def __init__(self, root):
        self.root = root
        self.tmp = None
        found = set()
        for f in os.listdir(root):
            m = re.fullmatch(r"(?:pubinfo_)?(\d{4})(?:\.zip)?", f)
            if m:
                found.add(int(m.group(1)))
        self.sessions = sorted(found)

    def zipfile(self, session):
        z = os.path.join(self.root, f"pubinfo_{session}.zip")
        return zipfile.ZipFile(z) if os.path.exists(z) else None

    def path(self, session, table):
        p = os.path.join(self.root, str(session), f"{table}.dat")
        if os.path.exists(p):
            return p
        zf = self.zipfile(session)
        if zf is None:
            return None
        with zf:
            try:
                info = zf.getinfo(f"{table}.dat")
            except KeyError:
                return None
            if self.tmp is None:
                self.tmp = tempfile.mkdtemp(prefix="pubinfo_ga_")
            out = os.path.join(self.tmp, f"{session}_{table}.dat")
            if not os.path.exists(out):
                with zf.open(info) as src, open(out, "wb") as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
        return out

    def source(self, table):
        paths = [p for s in self.sessions if (p := self.path(s, table))]
        if not paths:
            raise SystemExit(f"no {table} in {self.root}")
        spec = ", ".join(f"'{c}': 'VARCHAR'" for c in COLS[table])
        files = ", ".join(f"'{p}'" for p in paths)
        return (f"read_csv([{files}], delim='\t', quote='`', escape='`', header=false, nullstr='NULL', "
                f"columns={{{spec}}}, ignore_errors=true, null_padding=true)")

    def lobs(self, session, wanted):
        """(name, bytes of the bill XML up to the end of its Description) for the wanted .lob files of one session."""
        folder = os.path.join(self.root, str(session))
        zf = self.zipfile(session)
        names = set(wanted)
        if zf is not None:
            with zf:
                for info in zf.infolist():
                    if info.filename in names:
                        with zf.open(info) as f:
                            yield info.filename, head(f)
                        names.discard(info.filename)
        for n in sorted(names):
            p = os.path.join(folder, n)
            if os.path.exists(p):
                with open(p, "rb") as f:
                    yield n, head(f)

    def close(self):
        if self.tmp:
            shutil.rmtree(self.tmp, ignore_errors=True)


END = b"</caml:Description>"


def head(f):
    buf = b""
    while True:
        chunk = f.read(1 << 16)
        if not chunk:
            break
        buf += chunk
        if END in buf[-len(chunk) - 32:]:
            break
    return buf.split(END)[0]


TAG = re.compile(r"<[^>]+>")
DELMARK = re.compile(r'<\?xm-deletion_mark data="([^"]*)"\?>', re.S)
PI = re.compile(r"<\?[^>]*\?>", re.S)


def plain(s):
    return re.sub(r"\s+", " ", html.unescape(TAG.sub(" ", PI.sub(" ", s)))).strip()


def element(txt, tag):
    """Text of one Description element as amended (struck text removed), and the length of the struck text."""
    m = re.search(rf"<caml:{tag}[^>]*>(.*?)</caml:{tag}>", txt, re.S)
    if not m:
        return None, 0
    raw = m.group(1)
    struck = sum(len(plain(html.unescape(x))) for x in DELMARK.findall(raw))
    return plain(DELMARK.sub(" ", raw)) or None, struck


def describe(data):
    txt = data.decode("utf-8", "replace")
    title, _ = element(txt, "Title")
    relating, _ = element(txt, "RelatingClause")
    subject, _ = element(txt, "Subject")
    digest, struck = element(txt, "DigestText")
    return title, relating, subject, digest, struck


# ------------------------------------------------------------------------------------------------ similarity
STOP = set("""a an the of to and or in on for by with as at from that this which be is are was were would shall may
existing law bill under specified provisions provision require requires required requirement authorize authorizes
make makes made including include includes other any such these those its it their his her not no also each all
person persons state california section sections code act acts relating related relate amend amends amended add adds
added repeal repealed repeals among things until into than but if when within upon after before between through
instead certain except whether there have has had been being do does done can could will""".split())
WORD = re.compile(r"[a-z][a-z\-']{2,}")
BOILER = re.compile(r"The California Constitution requires the state to reimburse.*?(?:for a specified reason|"
                    r"pursuant to these statutory provisions)\.", re.S)
SECTIONS = re.compile(r"Sections? ([\d\.,\sand]+?)(?: of| to)")


def stem(w):
    for suf in ("ations", "ation", "ings", "ing", "ies", "es", "s", "ed"):
        if w.endswith(suf) and len(w) - len(suf) >= 4:
            return w[: -len(suf)]
    return w


def words(s):
    return [stem(w) for w in WORD.findall((s or "").lower()) if w not in STOP]


def sections(title):
    out = set()
    for m in SECTIONS.findall(title or ""):
        out.update(re.findall(r"\d+(?:\.\d+)?", m))
    return out


def swap(cos, sj, scos, rel_changed, same_sec, survive):
    """Was the bill's subject replaced? cos: similarity of the two versions (subject, relating clause, digest); sj:
    share of subject-line words in common; scos: the same weighted by how rare each word is; survive: share of the
    old digest the amendment left standing."""
    if sj >= 0.5:
        return False
    if cos < COS_SURE:
        return True
    if cos < COS_LIKELY:
        return scos < SUBJ_LIKELY and not same_sec
    if cos < COS_MAYBE:
        return scos == 0 and rel_changed and not same_sec and survive < 0.1
    return False


def tfidf(token_lists, binary=False):
    """Unit-length TF-IDF vectors as (sorted term ids, weights) arrays, one per document."""
    vocab, ids, tfs = {}, [], []
    for toks in token_lists:
        c = Counter(toks)
        ids.append(np.fromiter((vocab.setdefault(w, len(vocab)) for w in c), np.int64, len(c)))
        tfs.append(np.fromiter(c.values(), np.float64, len(c)))
    n = len(ids)
    df = np.bincount(np.concatenate(ids), minlength=len(vocab)) if vocab else np.zeros(0, np.int64)
    idf = np.log(n / np.maximum(df, 1))
    out = []
    for i, tf in zip(ids, tfs):
        w = idf[i] if binary else (1 + np.log(tf)) * idf[i]
        norm = math.sqrt(float((w * w).sum())) or 1.0
        order = np.argsort(i)
        out.append((i[order], w[order] / norm))
    return out


def cosine(a, b):
    _, ia, ib = np.intersect1d(a[0], b[0], assume_unique=True, return_indices=True)
    return float((a[1][ia] * b[1][ib]).sum())


def score_pairs(v):
    """Consecutive versions of each bill (v: dict of equal-length lists sorted by bill, version number descending)
    -> one row per amendment."""
    subj, rel, dig, title = v["subject"], v["relating"], v["digest"], v["title"]
    vecs = tfidf(words(f"{s or ''} {s or ''} {r or ''} {BOILER.sub(' ', dg or '')}") for s, r, dg in zip(subj, rel, dig))
    swords = [set(words(s)) for s in subj]
    svecs = tfidf(swords, binary=True)
    rows = []
    bid, action = v["bill_id"], v["action"]
    for i in range(1, len(bid)):
        if bid[i] != bid[i - 1] or not str(action[i]).startswith("Amended"):
            continue
        d0, d1 = dig[i - 1], dig[i]
        if not d0 or not d1:
            continue
        cos = cosine(vecs[i - 1], vecs[i])
        s0, s1 = swords[i - 1], swords[i]
        sj = len(s0 & s1) / len(s0 | s1) if s0 | s1 else 1.0
        scos = cosine(svecs[i - 1], svecs[i])
        rel_changed = (rel[i - 1] or "").lower() != (rel[i] or "").lower()
        same_sec = bool(sections(title[i - 1]) & sections(title[i]))
        survive = max(0.0, 1 - (v["struck"][i] or 0) / len(d0))
        rows.append((bid[i], v["vid"][i - 1], v["vid"][i], round(cos, 4), round(sj, 4), round(scos, 4), rel_changed,
                     same_sec, round(survive, 3), swap(cos, sj, scos, rel_changed, same_sec, survive),
                     len(d0) < 1500 and bool(SPOT.search(d0))))
    return pd.DataFrame(rows, columns=["bill_id", "vid0", "vid1", "cos", "sj", "scos", "rel_changed", "same_sec",
                                       "survive", "swapped", "spot0"])


# ------------------------------------------------------------------------------------------------ leginfo
def load_leginfo(d, leg):
    log(f"pubinfo sessions {leg.sessions}")
    kinds = ", ".join(f"'{k}'" for k in KINDS)
    d.execute(f"""create table bill as
                  select bill_id, try_cast(left(session_year, 4) as int) session, measure_type kind,
                         try_cast(measure_num as int) num, measure_state, current_status, chapter_num, chapter_year
                  from {leg.source('BILL_TBL')} where session_num = '0' and measure_type in ({kinds})""")
    d.execute(f"""create table ver as
                  select v.bill_version_id vid, v.bill_id, try_cast(v.version_num as int) vn,
                         try_cast(v.action_date as timestamp)::date ad, v.action, v.subject tsubject, v.bill_xml lob,
                         b.session
                  from {leg.source('BILL_VERSION_TBL')} v join bill b using (bill_id)""")
    d.execute(f"""create table vauth as
                  select bill_version_id vid, arg_max(name, (primary_author_flg = 'Y')::int) name,
                         arg_max(type, (primary_author_flg = 'Y')::int) atype,
                         arg_max(left(upper(house), 1), (primary_author_flg = 'Y')::int) house
                  from {leg.source('BILL_VERSION_AUTHORS_TBL')}
                  where contribution = 'LEAD_AUTHOR' and bill_version_id in (select vid from ver) group by 1""")
    d.execute(f"""create table hist as
                  select bill_id, try_cast(action_date as timestamp)::date ad, regexp_replace(action, '\\s+', ' ', 'g') action,
                         try_cast(action_sequence as int) seq
                  from {leg.source('BILL_HISTORY_TBL')} where bill_id in (select bill_id from bill)""")
    d.execute(f"""create table sv as
                  select distinct s.bill_id, s.location_code loc, try_cast(s.vote_date_time as timestamp)::date vd,
                         upper(s.vote_result) res, m.motion_text motion
                  from {leg.source('BILL_SUMMARY_VOTE_TBL')} s left join {leg.source('BILL_MOTION_TBL')} m using (motion_id)
                  where s.bill_id in (select bill_id from bill)""")
    d.execute(f"""create table locs as
                  select location_code loc, arg_max(description, session_year) name
                  from {leg.source('LOCATION_CODE_TBL')} where location_type = 'B' group by 1""")
    nb, nv, nh = d.execute("select (select count(*) from bill), (select count(*) from ver), (select count(*) from hist)").fetchone()
    log(f"  {nb:,} bills, {nv:,} versions, {nh:,} history actions")
    order = d.execute("select vid, bill_id, action, tsubject, lob, session from ver order by bill_id, vn desc").fetchall()
    parsed = {}
    for s in leg.sessions:
        wanted = [r[4] for r in order if r[5] == s and r[4]]
        n = 0
        for name, data in leg.lobs(s, wanted):
            parsed[(s, name)] = describe(data)
            n += 1
        log(f"  {s}: bill text read for {n:,} of {len(wanted):,} versions")
    v = defaultdict(list)
    for vid, bill_id, action, tsubject, lob, s in order:
        title, relating, subject, digest, struck = parsed.pop((s, lob), (None, None, None, None, 0))
        for k, x in (("vid", vid), ("bill_id", bill_id), ("action", action), ("subject", subject or tsubject),
                     ("title", title), ("relating", relating), ("digest", digest), ("struck", struck)):
            v[k].append(x)
    del parsed
    frame(d, "vdesc", pd.DataFrame({k: v[k] for k in ("vid", "title", "relating", "subject")}))
    log("scoring consecutive versions")
    pairs = score_pairs(v)
    del v
    frame(d, "pairs", pairs)
    log(f"  {len(pairs):,} amendments compared; {int(pairs.swapped.sum()):,} replaced the subject")


EVENTS = """
create table ev as
with p as (
  select p.*, v0.ad ad0, v1.ad ad, v1.action, b.session, b.kind, b.num,
         left(b.kind, 1) origin, case when v1.action = 'Amended Assembly' then 'A' else 'S' end amend_house
  from pairs p join ver v0 on v0.vid = p.vid0 join ver v1 on v1.vid = p.vid1 join bill b on b.bill_id = p.bill_id
  where p.swapped),
prior as (
  select p.bill_id, p.vid1, count(distinct s.loc || '|' || cast(s.vd as varchar)) n
  from p join sv s on s.bill_id = p.bill_id and s.vd < p.ad and s.res like '%PASS%'
   and s.loc like 'C' || case p.amend_house when 'A' then 'X' else 'S' end || '%'
   -- an "as amended" vote held after the old version was printed is the one that adopted these amendments
   and not (s.vd >= p.ad0 and coalesce(s.motion, '') ilike '%amend%')
  group by 1, 2)
select p.*, p.amend_house <> p.origin second_house, month(p.ad) >= {late} late, coalesce(prior.n, 0) prior_cmte,
       lead(p.ad) over (partition by p.bill_id order by p.ad, p.vid1) next_ad
from p left join prior using (bill_id, vid1)
"""


def context(d):
    """Events kept, with how each amendment was made, votes on the new contents and the bill's final status."""
    d.execute(EVENTS.format(late=LATE_MONTH))
    d.execute("delete from ev where not (second_house or late or prior_cmte > 0)")
    # the history's amendment actions on the version's date, and committee amendments adopted in the week before
    d.execute("""create table ev_how as
                 select e.vid1, string_agg(h.action, ' | ' order by h.ad, h.seq) filter (where h.ad = e.ad) on_day,
                        bool_or(h.action ilike 'From committee%as amended%') committee
                 from ev e join hist h on h.bill_id = e.bill_id and h.ad between e.ad - 7 and e.ad
                 where h.action ilike '%amend%' and h.action not ilike '%concur%' group by 1""")
    d.execute("""create table ev_cmte as
                 select e.vid1, list(distinct coalesce(l.name, s.loc) || '|' || strftime(s.vd, '%Y-%m-%d')) votes
                 from ev e join sv s on s.bill_id = e.bill_id and s.vd >= e.ad and (e.next_ad is null or s.vd < e.next_ad)
                 left join locs l on l.loc = s.loc
                 where s.loc like 'C%' group by 1""")
    d.execute("""create table ev_floor as
                 select e.vid1, list(distinct left(s.loc, 1) || '|' || strftime(s.vd, '%Y-%m-%d')) votes
                 from ev e join sv s on s.bill_id = e.bill_id and s.vd >= e.ad and (e.next_ad is null or s.vd < e.next_ad)
                 where s.loc in ('AFLOOR', 'SFLOOR') and s.res like '%PASS%' and coalesce(s.motion, '') not ilike '%amend%'
                   and coalesce(s.motion, '') not ilike '%reconsider%'
                 group by 1""")
    d.execute("""create table fate as
                 select b.bill_id, b.measure_state, b.current_status, b.chapter_num, b.chapter_year,
                        max(h.ad) filter (where h.action ilike 'Chaptered by Secretary of State%') chaptered,
                        max(h.ad) filter (where h.action ilike 'Vetoed by%' or h.action ilike '%veto%sustained%') vetoed,
                        max(h.ad) last_ad
                 from bill b left join hist h using (bill_id) where b.bill_id in (select bill_id from ev) group by all""")


def how_made(on_day, committee):
    """How the history says the amendment was made."""
    a = (on_day or "").lower().replace("’", "'")
    if "author's amendments" in a:
        return "by the author's amendments in committee"
    if committee:
        return "by committee amendments"
    if "read third time and amended" in a or "read second time and amended" in a:
        return "by floor amendments"
    return ""


def fate_text(f):
    if f is None:
        return "final status unknown"
    _, state, status, chap, chap_year, chaptered, vetoed, last_ad = f
    if chap:
        return f"chaptered {mdy(chaptered)} (Chapter {chap}, Statutes of {chap_year})" if chaptered else \
            f"became law (Chapter {chap}, Statutes of {chap_year})"
    if vetoed or status == "Vetoed":
        return f"vetoed {mdy(vetoed)}" if vetoed else "vetoed"
    return f"did not become law (last action {mdy(last_ad)})"


# ------------------------------------------------------------------------------------------------ graph
def pac_base(name):
    toks = org_key(name).split()
    while toks and toks[-1] in PAC_TAIL:
        toks = toks[:-1]
    while len(toks) > 1 and toks[-1] in ORG_SUFFIXES:
        toks = toks[:-1]
    return " ".join(toks)


def load_graph(d, g, bills_db, positions_db):
    d.execute(f"ATTACH '{bills_db}' AS b (READ_ONLY)")
    frame(d, "al", pd.read_sql("""select a.entity_id, a.raw_name, a.n from aliases a join entities e on e.id = a.entity_id
                                  where a.source = 'leginfo' and e.kind in ('candidate', 'official')""", g))
    d.execute("""create table roster as
                 select l.name, l.house, l.session, any_value(coalesce(l.full_name, l.name)) full_name,
                        arg_max(al.entity_id, al.n) node
                 from b.legislators l join al on al.raw_name = coalesce(l.full_name, l.name) group by 1, 2, 3""")
    frame(d, "bents", pd.read_sql("select id, norm from entities where kind = 'bill'", g))
    frame(d, "ctl", pd.read_sql("select src cand, dst cmte from links where type = 'controls'", g))
    d.execute(f"ATTACH '{positions_db}' AS pz (READ_ONLY)")
    frame(d, "palias", pd.read_sql("""select a.raw_name, a.entity_id from aliases a join entities e on e.id = a.entity_id
                                      where a.source = 'leginfo:analyses'""", g))


def positions(d):
    """Groups listed on analyses of the new version: dated on or after the amendment and before the next swap. A
    group's side is the one on its latest analysis in that span; a group listed on both sides that day (analyses
    disagree, or a list was misread) counts on neither. A sponsor flag anywhere in the span sticks."""
    names = [r[0] for r in d.execute("select distinct org from pz.positions where org is not null").fetchall()]
    frame(d, "notgroup", pd.DataFrame({"org": [x for x in names if NOT_GROUP.search(x)]}, dtype=object))
    d.execute("delete from palias where raw_name in (select org from notgroup)")
    d.execute("""create table evpos as
                 with w as (
                   select e.vid1, a.entity_id grp, p.analysis_date ad, p.sponsor,
                          case when p.position = 'support' then 's'
                               when p.position in ('oppose', 'oppose_unless_amended') then 'o' else 'x' end side
                   from ev e join pz.positions p on p.session = e.session and p.kind = e.kind and p.num = e.num
                        and p.analysis_date >= e.ad and (e.next_ad is null or p.analysis_date < e.next_ad)
                   join palias a on a.raw_name = p.org),
                 last as (select vid1, grp, max(ad) ad, bool_or(sponsor) sponsor from w group by 1, 2)
                 select w.vid1, w.grp,
                        case when bool_or(w.side = 's') and bool_or(w.side = 'o') then 'both'
                             when bool_or(w.side = 's') then 'support'
                             when bool_or(w.side = 'o') then 'oppose' else 'other' end position,
                        any_value(l.sponsor) sponsor, l.ad last_seen
                 from w join last l on l.vid1 = w.vid1 and l.grp = w.grp and l.ad = w.ad
                 group by w.vid1, w.grp, l.ad""")


def gifts(d, g, groups, authors, since):
    """Gifts from the groups (or their same-name PACs) to committees the authors control."""
    pacs = defaultdict(list)
    for i, nm in g.execute("select id, name from entities where kind = 'committee'"):
        if " PAC" in f" {org_key(nm)}":
            b = pac_base(nm)
            if len(b.split()) >= 2:
                pacs[b].append(i)
    names = ents_named(g, groups)
    aff = [(x, x) for x in groups]
    for grp, nm in names.items():
        for p in pacs.get(pac_base(nm), ()):
            if p != grp:
                aff.append((grp, p))
    frame(d, "aff", pd.DataFrame(aff, columns=["grp", "donor"]).astype("int64"))
    cm = [r[0] for r in d.execute(f"""select distinct cmte from ctl where cand in ({','.join(map(str, authors)) or 'NULL'})""").fetchall()]
    donors = sorted({x for _, x in aff})
    out = []
    for i in range(0, len(donors), 5000):
        chunk = ",".join(map(str, donors[i:i + 5000]))
        out.append(pd.read_sql(f"""select id gid, src donor, dst cmte, amount, date, filing_id fid from edges
                                   where type in ('gave', 'fed_gave') and amount > 0 and date >= '{since}'
                                     and src in ({chunk}) and dst in ({','.join(map(str, cm)) or 'NULL'})""", g))
    gf = pd.concat(out) if out else pd.DataFrame(columns=["gid", "donor", "cmte", "amount", "date", "fid"])
    frame(d, "gifts0", gf)
    party = [i for i, nm in ents_named(g, gf.donor.unique().tolist()).items() if PARTY.search(nm or "")]
    frame(d, "party", pd.DataFrame({"donor": pd.Series(party, dtype="int64")}))
    d.execute("""create table agifts as
                 select g.gid, g.donor, c.cand author, g.amount, try_cast(g.date as DATE) gd, g.fid
                 from gifts0 g join ctl c using (cmte)
                 where g.donor not in (select cmte from ctl) and g.donor not in (select cand from ctl)
                   and g.donor not in (select donor from party)""")
    log(f"  {d.execute('select count(*) from agifts').fetchone()[0]:,} gifts from supporters or their PACs to authors' "
        f"committees; {len(aff) - len(groups):,} same-name PACs")


# ------------------------------------------------------------------------------------------------ output
class Out:
    """Rows of one pattern by explorer row. Amounts are summed over distinct gifts."""

    def __init__(self, R):
        self.R = R
        self.p = defaultdict(lambda: {"n": 0, "gifts": {}, "rows": []})

    def put(self, ent, rank, text, fid=None, other=None, amount=None, gifts=None):
        r = self.R.get(ent)
        if r is None:
            return
        s = self.p[r]
        s["n"] += 1
        s["gifts"].update(gifts or {})
        s["rows"].append((rank, [text, fid or None, self.R.get(other) if other is not None else None,
                                 round(amount) if amount is not None else None]))

    def write(self, out, key, title, desc, top):
        p = {}
        for r, s in self.p.items():
            s["rows"].sort(key=lambda x: x[0])
            p[str(r)] = {"n": s["n"], "a": round(sum(s["gifts"].values())), "rows": [x[1] for x in s["rows"][:KEEP]]}
        doc = {"key": key, "title": title, "desc": desc, "top": top[:TOP], "p": p}
        path = os.path.join(out, f"patterns.{key}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(doc, f, separators=(",", ":"), default=str)
        log(f"wrote {path}: {len(p):,} names, {len(doc['top'])} top rows, {os.path.getsize(path) / 1e6:.2f} MB")
        return doc


def giver(nm, grp, vias):
    others = [nm.get(v, "?") for v in vias if v != grp]
    if not others:
        return nm.get(grp, "?")
    how = "itself and through " if grp in vias else "through "
    return f"{nm.get(grp, '?')} ({how}{' and '.join(others[:2])})"


def committee_votes(votes):
    """'Senate Education 5/29/2024, Senate Appropriations 6/10/2024' from 'Sen Education|2024-05-29' items."""
    seen = {}
    for v in sorted(votes or [], key=lambda x: x.split("|")[1]):
        name, day = v.split("|")
        name = re.sub(r"^Asm ", "Assembly ", re.sub(r"^Sen ", "Senate ", name))
        seen.setdefault(name, day)
    items = [f"{n} {mdy(day)}" for n, day in sorted(seen.items(), key=lambda kv: kv[1])]
    return items


def gut_and_amend(a, g, d, R):
    log("gut-and-amend")
    context(d)
    positions(d)
    ev = d.execute("""
        select e.bill_id, e.vid0, e.vid1, e.session, e.kind, e.num, e.ad, e.amend_house, e.second_house, e.late,
               e.prior_cmte, e.spot0, coalesce(x0.subject, v0.tsubject), coalesce(x1.subject, v1.tsubject), x1.relating,
               a0.name, a1.name, h.on_day, h.committee, c.votes, f.votes, be.id bill, r.node, r.full_name, r0.full_name
        from ev e left join vdesc x0 on x0.vid = e.vid0 left join vdesc x1 on x1.vid = e.vid1
        join ver v0 on v0.vid = e.vid0 join ver v1 on v1.vid = e.vid1
        left join vauth a0 on a0.vid = e.vid0 left join vauth a1 on a1.vid = e.vid1
        left join ev_how h on h.vid1 = e.vid1 left join ev_cmte c on c.vid1 = e.vid1 left join ev_floor f on f.vid1 = e.vid1
        left join bents be on be.norm = e.session || '|' || e.kind || '|' || e.num
        left join roster r on r.name = a1.name and r.house = a1.house and r.session = e.session
        left join roster r0 on r0.name = a0.name and r0.house = a0.house and r0.session = e.session
        order by e.ad, e.bill_id""").fetchall()
    fate = {r[0]: r for r in d.execute("select * from fate").fetchall()}
    pos = defaultdict(list)
    for vid1, grp, position, sponsor, last_seen in d.execute("select * from evpos order by vid1, grp").fetchall():
        pos[vid1].append((grp, position, sponsor))
    authors = sorted({e[22] for e in ev if e[22] is not None})
    sup_groups = sorted({grp for v in pos.values() for grp, p, _ in v if p == "support"})
    since = min((e[6] for e in ev), default=dt.date(2019, 1, 1)) - dt.timedelta(days=WINDOW)
    gifts(d, g, sup_groups, authors, max(str(since), GIFTS_FROM))
    gift_rows = defaultdict(list)
    for donor, author, gid, amount, gd, fid in d.execute("""select donor, author, gid, amount, gd, fid from agifts
                                                            order by author, gd, gid""").fetchall():
        gift_rows[author].append((donor, gid, amount, gd, fid))
    affs = defaultdict(set)
    for grp, donor in d.execute("select grp, donor from aff order by grp, donor").fetchall():
        affs[grp].add(donor)
    nm = {k: re.sub(r"\s+", " ", v or "").strip() for k, v in
          ents_named(g, set(sup_groups) | {x for s in affs.values() for x in s} |
                     {grp for v in pos.values() for grp, _, _ in v}).items()}
    O = Out(R)
    top, stats = [], Counter()
    for e in ev:
        (bill_id, vid0, vid1, session, kind, num, ad, ah, second, late, prior, spot0, subj0, subj1, rel1,
         auth0, auth1, on_day, cmte_amend, cvotes, fvotes, bill, lm, full, full0) = e
        full = re.sub(r"\s+", " ", full).strip() if full else None
        b = bill_label(session, kind, num)
        budget = "budget" in (rel1 or "").lower() or "budget" in (auth1 or "").lower()
        tier = 3 if budget else 0 if second and late else 1 if second else 2
        stats["budget bills" if budget else "second house" if second else "house of origin"] += 1
        stats["from June 1"] += bool(late)
        where = (f"in the {HOUSE[ah]} (the second house)" if second else
                 f"in the {HOUSE[ah]} (its house of origin, after {plural(prior, 'committee vote')} there)"
                 if prior else f"in the {HOUSE[ah]} (its house of origin)")
        who0 = re.sub(r"\s+", " ", full0 or auth0 or "?").strip()
        who1 = full or auth1 or "?"
        last = surname(full) if full else (auth1 or "the author")
        authors_txt = f"author {who1}" if auth0 == auth1 else f"author {who0}, then {who1}"
        change = f"{'a placeholder bill ' if spot0 else ''}{quoted(subj0)} became {quoted(subj1)}"
        cm = committee_votes(cvotes)
        floors = sorted({v.split("|")[0] for v in (fvotes or [])})
        if cm:
            after = (f"committee votes on the new version: {', '.join(cm[:3])}"
                     f"{f' and {len(cm) - 3} more' if len(cm) > 3 else ''}")
        elif floors:
            after = "no committee vote on the new version before it passed the " + " and ".join(HOUSE[h] for h in floors)
        else:
            after = "no committee vote on the new version"
        end = fate_text(fate.get(bill_id))
        ps = pos.get(vid1, [])
        sup = {grp: sp for grp, p, sp in ps if p == "support"}
        opp = [grp for grp, p, _ in ps if p in ("oppose", "oppose_unless_amended")]
        # what supporters (or their same-name PACs) gave the new author's committees in the window before
        lo = ad - dt.timedelta(days=WINDOW)
        given = []
        if lm is not None and sup:
            donors_of = defaultdict(set)
            for grp in sup:
                for x in affs.get(grp, {grp}):
                    donors_of[x].add(grp)
            by = defaultdict(list)
            for donor, gid, amount, gd, fid in gift_rows.get(lm, ()):
                if lo < gd <= ad:
                    for grp in donors_of.get(donor, ()):
                        by[grp].append((gid, amount, gd, fid, donor))
            for grp, gs in by.items():
                gx = {gid: amount for gid, amount, _, _, _ in gs}
                lastg = max(gs, key=lambda x: x[2])
                given.append((grp, sum(gx.values()), lastg[2], lastg[3], sorted({x[4] for x in gs}), gx, sup[grp]))
            given.sort(key=lambda x: (-x[1], nm.get(x[0], ""), x[0]))
        allg = {}
        for x in given:
            allg.update(x[5])
        tot = sum(allg.values())
        stats["with supporter money"] += bool(given)
        how = how_made(on_day, cmte_amend)
        o = ad.toordinal()
        if ps:
            listed = f"{plural(len(sup), 'supporter')} and {plural(len(opp), 'opponent')} listed on analyses of the new version"
        else:
            listed = "no supporters or opponents listed on analyses of the new version"
        money_txt = (f"; {plural(len(given), 'of them', 'of them')} had given {last} {money(tot)} in the 12 months before"
                     if given else "")
        O.put(bill, (tier, -tot, o, 0, 0),
              f"Amended {mdy(ad)} {where}{', ' + how if how else ''}: {change}; {authors_txt}. After the change: {after}; "
              f"{end}. {listed[0].upper() + listed[1:]}{money_txt}.",
              given[0][3] if given else None, lm, tot if given else None, allg)
        if ps:
            gave = {x[0]: x[1] for x in given}
            sups = sorted(sup, key=lambda x: (not sup[x], -gave.get(x, 0), nm.get(x, "")))
            names = [f"{nm.get(x, '?')}{' (sponsor)' if sup[x] else ''}" for x in sups[:5]]
            opps = sorted(opp, key=lambda x: nm.get(x, ""))
            parts = []
            if sups:
                parts.append(f"supporting ({len(sups)}): {', '.join(names)}{f' and {len(sups) - 5} more' if len(sups) > 5 else ''}")
            if opps:
                parts.append(f"opposing ({len(opps)}): {', '.join(nm.get(x, '?') for x in opps[:4])}"
                             f"{f' and {len(opps) - 4} more' if len(opps) > 4 else ''}")
            if parts:
                O.put(bill, (tier, -tot, o, 1, 0), f"Listed on analyses of the {mdy(ad)} version and later: {'; '.join(parts)}.")
        for grp, amt, lastg, fid, vias, gx, sp in given[:8]:
            did = "sponsored" if sp else "supported"
            O.put(bill, (tier, -tot, o, 2, -amt), f"{giver(nm, grp, vias)} {did} the new version and gave {who1} "
                  f"{money(amt)} in the 12 months before the {mdy(ad)} amendment (last on {mdy(lastg)}).", fid, grp, amt, gx)
            O.put(grp, (tier, -amt, o), f"{did.capitalize()} {b} after an amendment on {mdy(ad)} {where} replaced its "
                  f"contents ({change}); gave the author, {who1}, {money(amt)} in the 12 months before (last on "
                  f"{mdy(lastg)}). {end[0].upper() + end[1:]}.", fid, bill, amt, gx)
            for v in vias:
                if v != grp:
                    O.put(v, (tier, -amt, o), f"PAC of {nm.get(grp, '?')}, which {did} {b} after an amendment on {mdy(ad)} "
                          f"replaced its contents ({change}); gave the author, {who1}, {money(amt)} in the 12 months before "
                          f"(last on {mdy(lastg)}).", fid, bill, amt, gx)
        if lm is not None:
            lst = "; ".join(f"{nm.get(x[0], '?')}{' (through its PAC)' if set(x[4]) - {x[0]} else ''} {money(x[1])}"
                            for x in given[:3])
            more = f" and {len(given) - 3} more" if len(given) > 3 else ""
            took = "" if auth0 == auth1 or not auth0 else f" (taking it over from {who0})"
            gave_txt = (f" {plural(len(given), 'supporter')} of the new version had given {last} {money(tot)} in the 12 "
                        f"months before: {lst}{more}." if given else f" {listed[0].upper() + listed[1:]}.")
            O.put(lm, (tier, -tot, o), f"Carried {b}{took} after an amendment on {mdy(ad)} {where} replaced its contents: "
                  f"{change}. After the change: {after}; {end}.{gave_txt}", given[0][3] if given else None, bill,
                  tot if given else None, allg)
        top.append(((tier, -tot, -o), [R.get(bill), round(tot),
                    f"{b}: {change}, amended {mdy(ad)} {where}; {authors_txt}; {end}"
                    + (f"; {plural(len(given), 'supporter')} had given {last} {money(tot)} in the prior 12 months"
                       if given else "")]))
    top.sort(key=lambda x: x[0])
    kept = [x[1] for x in top if x[1][0] is not None]
    log(f"  swaps kept: {len(ev):,} ({dict(stats)})")
    desc = ("Bills whose contents one amendment replaced wholesale (the subject line changed and the old and new Legislative "
            "Counsel digests share almost no distinctive words), made in the second house, after June 1, or after the bill "
            "had cleared a committee vote, with the groups listed in committee and floor analyses as supporting the new "
            f"version and what they or their PACs gave committees the new author controls in the {WINDOW} days before the "
            "amendment. Many of these are routine (placeholder and budget trailer bills are filled in this way, and authors "
            "reuse stalled bills), and groups that support many bills give to most lawmakers.")
    if a.dump:
        d.execute(f"""copy (select e.*, x0.subject subj0, x1.subject subj1, a0.name auth0, a1.name auth1
                            from ev e left join vdesc x0 on x0.vid = e.vid0 left join vdesc x1 on x1.vid = e.vid1
                            left join vauth a0 on a0.vid = e.vid0 left join vauth a1 on a1.vid = e.vid1 order by e.ad)
                      to '{a.dump}' (header, delimiter '\t')""")
        log(f"  wrote {a.dump}")
    return O.write(a.out, "ga", "Gut-and-amend", desc, kept)


def parse(argv):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("graph")
    p.add_argument("out")
    p.add_argument("bills")
    p.add_argument("leginfo", nargs="?", help="pubinfo folder (default: 'leginfo' next to bills.duckdb)")
    p.add_argument("positions", nargs="?", help="positions.duckdb (default: next to bills.duckdb)")
    p.add_argument("--dump", help="write every kept swap with its scores to this TSV")
    return p.parse_args(argv)


def main(argv=None):
    a = parse(argv if argv is not None else sys.argv[1:])
    R = row_ids(a.out)
    here = os.path.dirname(os.path.abspath(a.bills))
    root = a.leginfo or os.path.join(here, "leginfo")
    pos = a.positions or os.path.join(here, "positions.duckdb")
    leg = Pubinfo(root)
    g = sqlite3.connect(f"file:{a.graph}?mode=ro", uri=True)
    d = duckdb.connect()
    d.execute("SET memory_limit='2500MB'")
    d.execute("SET threads=2")
    try:
        load_leginfo(d, leg)
        load_graph(d, g, a.bills, pos)
        return gut_and_amend(a, g, d, R)
    finally:
        leg.close()


if __name__ == "__main__":
    main()
