"""What changed between two builds of the graph: new money, new lobbying on bills, new bills and new headline leads.

    python -m influence.whatsnew OLD_GRAPH NEW_GRAPH NEW_OUT [OLD_OUT] [--days 180] [--top 25]

Writes NEW_OUT/whatsnew.md (Markdown) and prints where it went. Entity ids differ from build to build, so ties are
matched on each end's kind and normalized name, filer id or exact name, so a name that a fix re-keyed or merged keeps
its history (groups, companies, lobbying firms and committees count as one kind: a filer id whose newest name
matches a group's name merges the two in one build and not the next, so names trade kinds from week to week). A tie counts as new money when its total grew by $1,000 or more,
its latest date is within --days of the older build's CAL-ACCESS export date, and, when its records carry filing
ids, its records dated within those days in filings the older build did not have add up to $1,000 or more (older
money that only moved to another spelling or name, or that a rebuild counted differently, would otherwise look new). OLD_OUT and NEW_OUT are export folders: with both, the headline rows of the newer
pattern lists (patterns.KEY.json) that were not in the older build are listed too.

Everything here is a pointer to filings to read, not a finding. Project rules apply: chambers of commerce and the
Bollinger lobbying firm are left out, and lines that name Anthropic (which makes Claude) are labeled.
"""
import gzip
import json
import os
import re
import sqlite3
import sys
from datetime import date, timedelta

from .normalize import org_key

MONEY = {"gave": "Contributions", "ie_support": "Outside spending to support", "ie_oppose": "Outside spending to oppose",
         "behested": "Behested payments", "hired": "Lobbying fees", "gift": "Gifts to officials",
         "fed_gave": "Federal and national contributions", "honored": "Federal lobbyists' payments honoring members of Congress",
         "paid_527": "Nonprofits' payments to political organizations (IRS 990 Schedule C)"}
PUBLIC = {"state_paid": "State payments to vendors", "awarded": "State and federal awards",
          "earmarked": "State budget earmarks", "fined": "FPPC fines", "city_paid": "City and county payments (Los Angeles, San Francisco, San Diego, San Mateo County)",
          "bond_work": "Fees on public bonds", "loaned": "Campaign loans", "contracted": "Contracts (the most each allows, not payments)",
          "credited": "State tax credits", "housing_credit": "Federal housing credits, per year", "taken_back": "Credits taken back",
          "fund_fees": "CalPERS fund fees", "utility_paid": "Utility payments (CPUC reports)"}
MIN_DELTA = 1000
LEAVE_OUT = re.compile(r"calchamber|\bchambers?\b(?!\s+for\s)|chamber ?pac|calasian|sacasian|bollinger", re.I)
DISCLOSE = re.compile(r"\banthropic\b", re.I)


def keep(*texts):
    return not any(LEAVE_OUT.search(t or "") for t in texts)


def kind_group(k):
    """SQL for a name's kind with groups, companies, lobbying firms and committees as one: a committee's filer id
    whose newest name matches a group's merges the two in one build and not in the next (Sutter Health, AFSCME and
    Molina Healthcare traded places between 'org' and 'committee' from Dec 20 to Dec 21, 2026)."""
    return f"CASE WHEN {k} IN ('org', 'firm', 'committee') THEN 'org' ELSE {k} END"


def match_old(con):
    """TEMP table match_old(new_id, old_id): each name in this build and the names it was in the older build, by
    kind and normalized name, kind and filer id (ext_id), or kind and name keyed as the graph keys groups (two older
    names merged into one, or one older name split in two); kinds as kind_group groups them."""
    con.execute("DROP TABLE IF EXISTS temp.match_old")
    # names compared as the graph keys groups (org_key: no case, punctuation or Inc/LLC), people and the rest without
    # case: a committee's norm is its filer id, so 'NEXTERA ENERGY RESOURCES' (a committee in one build) and
    # 'NextEra Energy Resources, LLC' (a group in the next) meet only here
    con.create_function("org_key", 1, lambda s: org_key(s or ""), deterministic=True)
    key = f"CASE WHEN kind IN ('org', 'firm', 'committee') THEN org_key(name) ELSE upper(name) END"
    for side, schema in (("old_names", "o"), ("new_names", "main")):
        con.execute(f"DROP TABLE IF EXISTS temp.{side}")
        con.execute(f"""CREATE TEMP TABLE {side} AS SELECT id, {kind_group('kind')} AS g, {key} AS un
                        FROM {schema}.entities WHERE coalesce(name, '') != ''""")
        con.execute(f"DELETE FROM temp.{side} WHERE coalesce(un, '') = ''")
        con.execute(f"CREATE INDEX temp.ix_{side} ON {side}(un, g)")
    con.execute(f"""CREATE TEMP TABLE match_old AS
        SELECT e.id AS new_id, os.id AS old_id FROM main.entities e
          JOIN o.entities os ON os.norm = e.norm AND {kind_group('os.kind')} = {kind_group('e.kind')}
        UNION
        SELECT e.id, os.id FROM main.entities e
          JOIN o.entities os ON os.ext_id = e.ext_id AND {kind_group('os.kind')} = {kind_group('e.kind')}
        WHERE coalesce(e.ext_id, '') != ''
        UNION                      -- names joined in this build (influence.identity) under their own keys
        SELECT m.id, os.id FROM main.merged m
          JOIN o.entities os ON os.norm = m.norm AND {kind_group('os.kind')} = {kind_group('m.kind')}
        UNION
        SELECT nn.id, n.id FROM new_names nn JOIN old_names n ON n.un = nn.un AND n.g = nn.g""")
    con.execute("CREATE INDEX temp.ix_match_old ON match_old(new_id)")


def old_filings(con, types):
    """TEMP table old_filings(type, filing_id): the filings the older build's ties of these types came from."""
    con.execute("DROP TABLE IF EXISTS temp.old_filings")
    q = ",".join("?" * len(types))
    con.execute(f"""CREATE TEMP TABLE old_filings AS SELECT DISTINCT type, filing_id FROM o.edges
                    WHERE type IN ({q}) AND filing_id IS NOT NULL""", list(types))
    con.execute("CREATE INDEX temp.ix_old_filings ON old_filings(type, filing_id)")


def label(*texts):
    return "[Anthropic] " if any(DISCLOSE.search(t or "") for t in texts) else ""


def usd(x):
    return f"${x:,.0f}"


def meta(con, schema="main"):
    return dict(con.execute(f"SELECT key, value FROM {schema}.meta").fetchall())


def as_of(m):
    for k in ("calaccess_export", "campaigns_last_updated"):
        v = (m.get(k) or "")[:10]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
            return date.fromisoformat(v)
    return date.today()


def receipt(fid):
    """A link to the filing behind a tie, where the source has one (same rules as the explorer's receipts)."""
    f = str(fid or "")
    if not f:
        return ""
    link = lambda url, text: f" ([{text}]({url}))"
    if re.fullmatch(r"\d{1,12}", f):
        return link(f"https://cal-access.sos.ca.gov/PDFGen/pdfgen.prg?filingid={f}&amendid=0", f"filing {f}")
    m = re.fullmatch(r"fec:(\d+)", f)
    if m:
        return link(f"https://docquery.fec.gov/cgi-bin/fecimg/?{m[1]}", "FEC filing")
    m = re.fullmatch(r"lda:([0-9a-f-]{36})", f)
    if m:
        return link(f"https://lda.gov/filings/public/filing/{m[1]}/print/", "LDA filing")
    m = re.fullmatch(r"usaspending:([0-9a-z-]{30,})", f, re.I)
    if m:
        return link(f"https://www.usaspending.gov/recipient/{m[1]}/latest", "USAspending")
    if re.match(r"https://(ethics\.lacity\.(org|gov)|apps\.oaklandca\.gov)/", f):
        return link(f, "city filing")
    if f.startswith("f700:"):
        return link("https://form700search.fppc.ca.gov/", "Form 700")
    if f.startswith("grants:"):
        return link("https://data.ca.gov/dataset/california-grants-portal", "Grants Portal")
    m = re.fullmatch(r"budget:(\d{9}[A-Z]{2,3}X?\d*)", f)
    if m:
        return link(f"https://leginfo.legislature.ca.gov/faces/billNavClient.xhtml?bill_id={m[1]}", "Budget Act")
    m = re.fullmatch(r"irs:revoked:(\d{9})", f)
    if m:
        return link("https://apps.irs.gov/app/eos/", f"IRS search, EIN {m[1]}")
    if re.match(r"https://(www\.)?fppc\.ca\.gov/", f):
        return link(f, "FPPC case")
    if re.match(r"https://lda\.gov/", f) or re.match(r"https://lda\.senate\.gov/", f):
        return link(f, "LD-203 report")
    for pre, name in (("sf:", "San Francisco filing"), ("sd:", "San Diego filing"), ("oak:", "Oakland filing")):
        if f.startswith(pre):
            return f" ({name} {f[len(pre):].split()[0]})"
    return f" (filing {f})"


def grown(con, types, cutoff, top):
    """New or grown ties of these types, largest growth first: one list per type."""
    out = {}
    for t in types:
        rows = con.execute("""
            SELECT se.name, de.name, l.total, l.last_date, l.src, l.dst,
                   (SELECT sum(ol.total) FROM match_old ms, match_old md, o.links ol
                     WHERE ms.new_id = l.src AND md.new_id = l.dst
                       AND ol.src = ms.old_id AND ol.dst = md.old_id AND ol.type = l.type) AS before
            FROM links l JOIN entities se ON se.id = l.src JOIN entities de ON de.id = l.dst
            WHERE l.type = ? AND l.last_date >= ?""", (t, cutoff)).fetchall()
        rows = [(a, b, tot, ld, s, d, bef or 0.0) for a, b, tot, ld, s, d, bef in rows
                if (tot or 0) - (bef or 0) >= MIN_DELTA and keep(a, b)]
        # a tie whose records carry filing ids is new money only as far as records dated after the cutoff, in filings
        # the older build did not have, say: other growth is a rebuild that merged, re-keyed or de-duplicated records
        kept = []
        for a, b, tot, ld, s, d, bef in rows:
            n_f, fresh = con.execute("""
                SELECT count(x.filing_id), coalesce(sum(CASE WHEN x.filing_id IS NOT NULL AND x.date >= ? AND NOT EXISTS (
                         SELECT 1 FROM old_filings f WHERE f.type = x.type AND f.filing_id = x.filing_id)
                       THEN x.amount END), 0)
                FROM edges x WHERE x.src = ? AND x.type = ? AND x.dst = ?""", (cutoff, s, t, d)).fetchone()
            if n_f:
                if fresh < MIN_DELTA:
                    continue
                bef = max((tot or 0) - fresh, 0.0)
            kept.append((a, b, tot, ld, s, d, bef))
        rows = kept
        rows.sort(key=lambda r: -((r[2] or 0) - r[6]))
        out[t] = (len(rows), sum((r[2] or 0) - r[6] for r in rows), rows[:top])
    return out


def latest_filing(con, src, dst, t):
    r = con.execute("""SELECT filing_id, date FROM edges WHERE src = ? AND dst = ? AND type = ?
                       ORDER BY coalesce(date, '') DESC LIMIT 1""", (src, dst, t)).fetchone()
    return r[0] if r else None


def x_tops(out_dir):
    """Headline rows of the newer pattern lists, by text, with the name each row is about."""
    if not out_dir or not os.path.isdir(out_dir):
        return {}
    names = []
    p = os.path.join(out_dir, "names.txt.gz")
    if os.path.exists(p):
        with gzip.open(p, "rt", encoding="utf-8") as f:
            names = [line.split("\t")[1] if "\t" in line else line.strip() for line in f]
    res = {}
    for fn in sorted(os.listdir(out_dir)):
        m = re.match(r"^patterns\.([A-Za-z0-9_]+)\.json$", fn)
        if not m:
            continue
        with open(os.path.join(out_dir, fn), encoding="utf-8") as f:
            x = json.load(f)
        rows = {}
        for r, amt, text in x.get("top") or []:
            who = names[r] if isinstance(r, int) and 0 <= r < len(names) else ""
            rows[re.sub(r"\s+", " ", text or "").strip()] = (who, amt)
        res[x.get("key") or m.group(1)] = (x.get("title") or m.group(1), rows)
    return res


def main(argv=None):
    a = list(argv or sys.argv[1:])

    def opt(flag, default):
        if flag in a:
            i = a.index(flag)
            v = a[i + 1]
            del a[i:i + 2]
            return v
        return default

    days, top = int(opt("--days", 180)), int(opt("--top", 25))
    if len(a) < 3:
        raise SystemExit(__doc__)
    old_graph, new_graph, new_out = a[:3]
    old_out = a[3] if len(a) > 3 else None

    con = sqlite3.connect(new_graph)
    con.execute("ATTACH DATABASE ? AS o", (old_graph,))
    match_old(con)
    old_filings(con, list(MONEY) + list(PUBLIC))
    m_old, m_new = meta(con, "o"), meta(con)
    old_date, new_date = as_of(m_old), as_of(m_new)
    cutoff = (old_date - timedelta(days=days)).isoformat()
    L = [f"# What's new in the influence map", "",
         f"Compared with the previous build (campaign data as of {old_date:%B %-d, %Y}; this build: {new_date:%B %-d, %Y}). "
         f"New money means a tie that grew by {usd(MIN_DELTA)} or more with a latest date on or after {cutoff}. "
         "Each line is a pointer to the filings, not a finding.", ""]

    # counts by kind and by type
    def counts(schema, what):
        sql = ("SELECT kind, COUNT(*) FROM {s}.entities GROUP BY 1" if what == "kind"
               else "SELECT type, COUNT(*) FROM {s}.links GROUP BY 1")
        return dict(con.execute(sql.format(s=schema)).fetchall())
    ko, kn = counts("o", "kind"), counts("main", "kind")
    to, tn = counts("o", "type"), counts("main", "type")
    L += ["## Size", "", f"Names: {sum(kn.values()):,} (was {sum(ko.values()):,}). "
          f"Ties: {sum(tn.values()):,} (was {sum(to.values()):,}).", ""]
    changed = [(t, to.get(t, 0), tn.get(t, 0)) for t in sorted(set(to) | set(tn)) if to.get(t, 0) != tn.get(t, 0)]
    if changed:
        L += ["| Kind of tie | Before | Now |", "|---|---:|---:|"] + [f"| {t} | {b:,} | {n:,} |" for t, b, n in changed] + [""]

    for title, types in (("New political money", MONEY), ("New public money", PUBLIC)):
        g = grown(con, list(types), cutoff, top)
        if not any(n for n, _, _ in g.values()):
            continue
        L += [f"## {title}", ""]
        for t, (n, total, rows) in g.items():
            if not n:
                continue
            if not to.get(t):   # a source read for the first time: all of it would look new
                L += [f"### {types[t]}: read for the first time in this build ({tn.get(t, 0):,} ties), so none of it "
                      "is counted as new", ""]
                continue
            L += [f"### {types[t]}: {n:,} new or grown ties, {usd(total)}", ""]
            for a_, b_, tot, ld, s, d, bef in rows:
                fid = latest_filing(con, s, d, t)
                grew = f", up from {usd(bef)}" if bef else ""
                L.append(f"- {label(a_, b_)}{a_} → {b_}: {usd(tot - bef)} new{grew}; latest {ld or 'undated'}{receipt(fid)}")
            L.append("")

    # bills: new ones, and the bills drawing the most new lobbying clients
    nb = con.execute("""SELECT substr(norm, 1, 4) s, COUNT(*) FROM entities WHERE kind = 'bill' GROUP BY 1""").fetchall()
    ob = dict(con.execute("""SELECT substr(norm, 1, 4) s, COUNT(*) FROM o.entities WHERE kind = 'bill' GROUP BY 1""").fetchall())
    newer = [(s, n, ob.get(s, 0)) for s, n in nb if n != ob.get(s, 0)]
    if newer:
        L += ["## Bills", ""] + [f"- {s}-{str(int(s) + 1)[2:]} session: {n:,} bills (was {b:,})" for s, n, b in sorted(newer)] + [""]
    # clients newly reporting lobbying on a bill (firms report the same clients, so they are not counted)
    by_bill = {}
    for bid, bname, client in con.execute("""
        SELECT be.id, be.name, ce.name
        FROM links l JOIN entities be ON be.id = l.dst AND be.kind = 'bill' JOIN entities ce ON ce.id = l.src
        WHERE l.type = 'lobbied' AND ce.kind != 'firm' AND l.last_date >= ?
          AND NOT EXISTS (SELECT 1 FROM match_old ms, o.entities ob2, o.links ol
                          WHERE ms.new_id = ce.id AND ob2.kind = 'bill' AND ob2.norm = be.norm
                            AND ol.src = ms.old_id AND ol.dst = ob2.id AND ol.type = 'lobbied')""", (cutoff,)):
        by_bill.setdefault((bid, bname), []).append(client)
    lob = sorted(by_bill.items(), key=lambda kv: -len(kv[1]))[:top]
    if lob:
        L += ["### Bills with the most new lobbying clients", ""]
        for (bid, bname), clients in lob:
            shown = sorted({c for c in clients if keep(c)})[:3]
            more = f", including {', '.join(label(c) + c for c in shown)}" if shown else ""
            L.append(f"- {bname}: {len(clients)} new{more}")
        L.append("")

    # headline leads that were not in the previous build
    if old_out:
        xo, xn = x_tops(old_out), x_tops(new_out)
        parts = []
        for k, (title, rows) in xn.items():
            before = xo.get(k, ("", {}))[1]
            fresh = [(txt, who, amt) for txt, (who, amt) in rows.items() if txt not in before and keep(txt, who)]
            if fresh:
                parts += [f"### {title}{'' if k in xo else ' (a new list in this build)'}", ""] + [
                    f"- {label(txt, who)}{who + ': ' if who and who.lower() not in txt.lower() else ''}{txt}"
                    for txt, who, amt in fresh[:10]] + [""]
        if parts:
            L += ["## New headline leads", ""] + parts

    path = os.path.join(new_out, "whatsnew.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(L).rstrip() + "\n")
    print(path)


if __name__ == "__main__":
    main()
