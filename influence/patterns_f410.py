"""Pattern "of": who runs and sponsors political committees (Form 410), set beside who funds them.

    python -m influence.patterns_f410 graph.db EXPORT_DIR f410.duckdb

Three kinds of leads; none shows wrongdoing on its own:
  * people listed as officers of many committees, especially committees for different sets of sponsors, or
    committees on opposite sides of the same ballot measure;
  * committees whose principal officer also works for, or lobbied for, one of the committee's large donors
    (other than a sponsor the committee names, or a group the committee is named after), within a few years
    of serving on the committee;
  * sponsored committees whose money mostly comes from groups other than the sponsors they name.

Officer and sponsor ties come from the graph's officer and sponsors edges (load_f410). A graph built before
those edges existed is matched to the staged Form 410 data instead (committees by filer id, people and
organizations by normalized name), which leaves out people and groups the graph does not have yet.

Writes EXPORT_DIR/patterns.of.json, keyed by the explorer rows in EXPORT_DIR/ids.txt.gz.
"""
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from functools import lru_cache

import duckdb

from .load_calaccess import PLAIN_WORDS, giver_words
from .load_f410 import S as F410, mdy, measure_number, pick_measure, prop_number
from .normalize import org_key, person_key
from .patterns import row_ids

KEY = "of"
KEEP = 12                 # rows kept per name
TOP = 40
BIG_GIFT = 5_000          # a large donor gave at least this much to the committee ...
BIG_RANK = 20             # ... and is among its 20 largest donors
MAX_GAP = 4               # years allowed between a job or lobbying tie and the officer's time on the committee
MIN_RECEIPTS = 100_000    # sponsored committees are compared with their funders from this much money on
SPONSOR_SHARE = 0.10      # ... and listed when named sponsors and groups tied to them gave less than this share
MANY_GROUPS = 3           # principal officer of committees for at least this many separate sets of sponsors
MANY_COMMITTEES = 8       # or an officer of at least this many committees
RUNS = ("principal officer", "proponent")
ORDER = {"principal officer": 0, "proponent": 1, "treasurer": 2, "assistant treasurer": 3, "slate mailer": 4}
LISTED = re.compile(r"listed (\d{1,2}/\d{1,2}/\d{4})(?: to (\d{1,2}/\d{1,2}/\d{4}))?")
SESSION = re.compile(r"session (\d{4})-(\d{2})")
ENDED = re.compile(r"ended (\d{4})-")
ROLE = {"treasurer": "treasurer", "assistant treasurer": "assistant treasurer", "principal officer": "principal officer",
        "proponent": "ballot measure proponent", "slate mailer": "slate mailer content approver"}
TIE = {"990 officer or key employee": "is listed as an officer or key employee of {x} on its IRS Form 990",
       "in-house lobbyist": "was registered as an in-house lobbyist for {x}",
       "lobbyist of firm": "was a registered lobbyist at {x}",
       "federal lobbyist": "was a federal lobbyist at {x}",
       "527 officer": "is listed as an officer of {x} on IRS Form 8871",
       "Los Angeles city lobbyist": "was a Los Angeles city lobbyist at {x}",
       "San Francisco city lobbyist": "was a San Francisco city lobbyist at {x}"}
EMPLOYER = "named {x} as employer on campaign contributions"
LOBBY_TIES = ("lobbyist of firm", "federal lobbyist", "Los Angeles city lobbyist", "San Francisco city lobbyist")
STRENGTH = {"in-house lobbyist": 5, "lobbyist of firm": 5, "990 officer or key employee": 4, "527 officer": 4,
            "federal lobbyist": 4, "Los Angeles city lobbyist": 4, "San Francisco city lobbyist": 4, "client": 3}
# words too common in group names to tie a donor to a sponsor (on top of load_calaccess.PLAIN_WORDS)
EXTRA_PLAIN = {"CALIF", "ASSOC", "ASSN", "INTL", "NATL", "GROUP", "SERVICES", "INDUSTRY", "INDUSTRIES", "BUSINESS",
               "BUSINESSES", "HEALTH", "PUBLIC", "COALITION", "ALLIANCE", "COMMUNITY", "COMMUNITIES", "FAMILIES",
               "PEOPLE", "TAXPAYERS", "VOTERS", "ORGANIZATIONS", "PROP", "PROPOSITION", "YES", "AFL", "CIO"}
NOT_INITIAL = {"AND", "THE", "OF", "FOR", "INC", "LLC", "LP", "LLP", "CORP", "CORPORATION", "CO", "COMPANY",
               "AFFILIATED", "AFFILIATES", "ENTITIES", "ITS", "A", "AN"}
SMALL = {"OF", "AND", "THE", "FOR", "TO", "ON", "IN"}
# pooled small or unitemized money a sponsor collects from its members or employees, reported under one name
POOLED = re.compile(r"\bCONTRIBUTORS?\b.*\bLISTED\b|\bLISTED ON\b.*\bFEC\b|\bINTERMEDIARY FOR\b|\bLESS THAN \$?100\b|"
                    r"\bUNDER \$?100\b|\$100 THRESHOLD|\bUNITEMIZED\b|\bNON-?ITEMIZED\b|\bPAID LESS THAN\b|"
                    r"^NON[- ]?CA(?:LIFORNIA)?\b", re.I)
THIS_YEAR = time.localtime().tm_year

T0 = time.time()


def log(*a):
    print(f"{time.time() - T0:6.1f}s", *a, flush=True)


def money(x):
    return f"${x:,.0f}"


def pct(a, b):
    return f"{100 * a / b:.0f}%" if b else "0%"


def chunks(xs, n=900):
    xs = list(xs)
    for i in range(0, len(xs), n):
        yield xs[i:i + n]


def temp_ids(g, name, ids):
    g.execute(f"DROP TABLE IF EXISTS temp.{name}")
    g.execute(f"CREATE TEMP TABLE {name} (id INTEGER PRIMARY KEY)")
    g.executemany(f"INSERT OR IGNORE INTO {name} VALUES (?)", [(int(i),) for i in ids])


def span(first, last, current):
    s = f"listed {first}" if not last or first == last else f"listed {first} to {last}"
    return s if current else s + ", not on the latest statement"


def nice_title(t):
    """'EXECUTIVE DIRECTOR' -> 'Executive Director'; short words in capitals (CEO, VP) are kept."""
    t = (t or "").strip(" .:;,-")
    if not t.isupper():
        return t
    return " ".join(w.lower() if w in SMALL else w if len(w) <= 3 else w.capitalize() for w in t.split())


def role_text(rs):
    """'principal officer (President) and treasurer': one person's roles on one committee, the deciding role first,
    its title left out when it only repeats a role."""
    rs = sorted(rs, key=lambda r: ORDER.get(r[0], 9))
    role, title = rs[0][0], nice_title(rs[0][1])
    others = [ROLE[x] for x in sorted({r[0] for r in rs[1:]} - {role}, key=lambda x: ORDER.get(x, 9))]
    same = {ROLE[r[0]] for r in rs} | {r[0] for r in rs} | {"officer", "principal", "principal officer", "proponent"}
    first = ROLE[role] + (f" ({title})" if title and role in RUNS and title.lower() not in same else "")
    return first + (" and " + ", ".join(others) if others else "")


def year_span(date, note):
    """(first, last) year of a dated tie; a lobbying registration covers its two-year session."""
    y = str(date or "")[:4]
    if not y.isdigit():
        return None
    y0 = y1 = int(y)
    m = SESSION.search(note or "")
    if m:
        y0, y1 = int(m.group(1)), int(m.group(1)) + 1
        e = ENDED.search(note or "")
        if e:
            y1 = max(y0, min(y1, int(e.group(1))))
    return min(y0, THIS_YEAR), min(y1, THIS_YEAR)      # registrations for the coming session count from now


def widen(a, b):
    return b if not a else a if not b else (min(a[0], b[0]), max(a[1], b[1]))


def overlap(a, b):
    return (max(a[0], b[0]), min(a[1], b[1])) if a and b and max(a[0], b[0]) <= min(a[1], b[1]) else None


def yrs(s):
    return "" if not s else str(s[0]) if s[0] == s[1] else f"{s[0]}-{s[1]}"


def mdy_year(s):
    m = re.search(r"(\d{4})$", s or "")
    return int(m.group(1)) if m else None


@lru_cache(maxsize=None)
def name_keys(name):
    """What two group names can share to count as one group: name words, and short forms set against initials
    ('PG&E' / 'Pacific Gas & Electric Company', 'SEIU' / 'Service Employees International Union Local 1000')."""
    up = (name or "").upper()
    words = frozenset(w for w in giver_words(up) if w not in EXTRA_PLAIN)
    plain = PLAIN_WORDS | EXTRA_PLAIN | NOT_INITIAL
    shorts = frozenset(t for t in (re.sub(r"[&.\-]", "", x) for x in re.findall(r"[A-Z][A-Z&.\-]*[A-Z]", up))
                       if 3 <= len(t) <= 7 and t not in plain)
    ws = [w for w in re.sub(r"[^A-Z ]+", " ", up.replace("&", " ")).split() if w not in NOT_INITIAL]
    ini = "".join(w[0] for w in ws)
    inits = frozenset({ini[:n] for n in range(4, len(ini) + 1)} | ({ini} if len(ini) >= 3 else set()))
    return words, shorts, inits


def related(a, b):
    """Do two names look like one group (shared name word, or one's short form is the other's initials)?"""
    wa, sa, ia = name_keys(a)
    wb, sb, ib = name_keys(b)
    return bool(wa & wb or sa & ib or sb & ia)


# ---------------------------------------------------------------- ties in graph ids

def from_graph(g):
    """Officer, sponsor and measure-side ties from a graph built with load_f410."""
    off, spo, sides = [], [], []
    for src, dst, cat, note, fid in g.execute(
            "SELECT src, dst, category, note, filing_id FROM edges WHERE type = 'officer'"):
        m = LISTED.search(note or "")
        title = None
        if cat in ("principal officer", "proponent", "slate mailer") and ":" in (note or "").split(";")[0]:
            title = note.split(";")[0].split(":", 1)[1].strip()
        off.append((src, dst, cat, title, m.group(1) if m else None, (m.group(2) or m.group(1)) if m else None,
                    fid, "not on the latest statement" not in (note or "")))
    for src, dst, note, fid in g.execute(
            "SELECT src, dst, note, filing_id FROM edges WHERE type = 'sponsors' AND source = ?", (F410,)):
        m = LISTED.search(note or "")
        spo.append((src, dst, m.group(1) if m else None, (m.group(2) or m.group(1)) if m else None, fid,
                    "not on the latest statement" not in (note or "")))
    for src, dst, t, fid in g.execute(
            "SELECT src, dst, type, filing_id FROM edges WHERE type IN ('supported', 'opposed') AND source = ?", (F410,)):
        sides.append((src, dst, "S" if t == "supported" else "O", "f410", fid))
    return off, spo, sides


def from_stage(g, f410):
    """The same ties matched from the staged Form 410 data to a graph without them."""
    con = duckdb.connect(f410, read_only=True)
    cm = dict(g.execute("SELECT norm, id FROM entities WHERE kind = 'committee'").fetchall())
    off_rows = con.execute("""SELECT cmte_id, role, last, first, city, title, CAST(first_date AS VARCHAR),
                                     CAST(last_date AS VARCHAR), filing_id, current FROM officers""").fetchall()
    keys = {person_key(r[2], r[3], r[4]) for r in off_rows if r[3]}
    g.execute("DROP TABLE IF EXISTS temp.pk")
    g.execute("CREATE TEMP TABLE pk (norm TEXT PRIMARY KEY)")
    g.executemany("INSERT OR IGNORE INTO pk VALUES (?)", [(k,) for k in keys])
    people = dict(g.execute("SELECT e.norm, e.id FROM entity_keys e JOIN pk USING (norm) WHERE e.kind = 'person'").fetchall())
    off = []
    for cid, role, last, first, city, title, fd, ld, fid, cur in off_rows:
        c, p = cm.get(cid), people.get(person_key(last, first, city)) if first else None
        if c and p:
            off.append((p, c, role, title, mdy(fd), mdy(ld), fid, cur))
    # sponsors: an org of that name, else a committee or firm of that name (as Graph.org resolves them)
    alias = {}
    for i, k, nm in g.execute("SELECT id, kind, name FROM entities WHERE kind IN ('committee', 'firm') ORDER BY id"):
        alias.setdefault(org_key(nm), i)
    spo_rows = con.execute("""SELECT cmte_id, name, CAST(first_date AS VARCHAR), CAST(last_date AS VARCHAR), filing_id,
                                     current FROM sponsors WHERE skey NOT LIKE '%|%'""").fetchall()
    g.execute("DROP TABLE IF EXISTS temp.ok")
    g.execute("CREATE TEMP TABLE ok (norm TEXT PRIMARY KEY)")
    g.executemany("INSERT OR IGNORE INTO ok VALUES (?)", [(org_key(r[1]),) for r in spo_rows if r[1]])
    orgs = dict(g.execute("SELECT e.norm, e.id FROM entity_keys e JOIN ok USING (norm) WHERE e.kind = 'org'").fetchall())
    spo = []
    for cid, name, fd, ld, fid, cur in spo_rows:
        c, k = cm.get(cid), org_key(name)
        s = alias.get(k) or orgs.get(k)
        if c and s and s != c:
            spo.append((s, c, mdy(fd), mdy(ld), fid, cur))
    # measure sides: committees formed for a numbered statewide proposition, as load_f410 links them
    by_num = defaultdict(list)
    for i, norm, name in g.execute("SELECT id, norm, name FROM entities WHERE kind = 'measure'"):
        k = measure_number(norm, name)
        if k:
            by_num[k].append(i)
    ie_to, ie_count = defaultdict(set), Counter()
    for s_, d in g.execute("SELECT src, dst FROM links WHERE type IN ('ie_support', 'ie_oppose')"):
        ie_to[s_].add(d)
        ie_count[d] += 1
    sides = []
    for cid, name, bal_num, bal_juris, juris_cd, so, fd, fid in con.execute("""
            SELECT cmte_id, name, bal_num, bal_juris, juris_cd, sup_opp, CAST(first_date AS VARCHAR), filing_id
            FROM purposes WHERE kind = 'measure'""").fetchall():
        num = prop_number(bal_num, bal_juris, juris_cd, name)
        c = cm.get(cid)
        if c and num and fd and so in ("S", "O"):
            target, _ = pick_measure(by_num, ie_to, ie_count, c, num, fd)
            if target:
                sides.append((c, target, so, "f410", fid))
    con.close()
    return off, spo, sides


# ---------------------------------------------------------------- the three comparisons

def main(argv=None):
    graph, out, f410 = (argv or sys.argv[1:])[:3]
    g = sqlite3.connect(f"file:{graph}?mode=ro", uri=True)
    R = row_ids(out)
    log(f"{len(R):,} rows in the export")
    if g.execute("SELECT 1 FROM links WHERE type = 'officer' LIMIT 1").fetchone():
        off, spo, sides = from_graph(g)
        log(f"from the graph: {len(off):,} officer ties, {len(spo):,} Form 410 sponsor ties, {len(sides):,} measure sides")
    else:
        off, spo, sides = from_stage(g, f410)
        log(f"graph has no officer edges; matched the stage: {len(off):,} officer ties, {len(spo):,} sponsor ties, "
            f"{len(sides):,} measure sides")

    # independent spending for or against measures counts as taking a side too
    for s_, d, t in g.execute("""SELECT l.src, l.dst, l.type FROM links l JOIN entities e ON e.id = l.dst
                                 WHERE l.type IN ('ie_support', 'ie_oppose') AND e.kind = 'measure'"""):
        sides.append((s_, d, "S" if t == "ie_support" else "O", "ie", None))

    roles = defaultdict(lambda: defaultdict(list))      # person -> committee -> [(role, title, first, last, filing, current)]
    for p, c, role, title, fd, ld, fid, cur in off:
        roles[p][c].append((role, title, fd, ld, fid, cur))
    sponsors = defaultdict(dict)                         # committee -> sponsor -> (first, last, filing, current)
    sponsored = defaultdict(set)                         # sponsor -> committees
    for s_, c, fd, ld, fid, cur in spo:
        sponsors[c][s_] = (fd, ld, fid, cur)
        sponsored[s_].add(c)
    cmtes = {c for p in roles for c in roles[p]} | set(sponsors)

    # names, kinds and measure keys
    names = {}
    ids = set(roles) | cmtes | set(sponsored) | {x[1] for x in sides} | {x[0] for x in sides}

    def fetch_names(xs):
        xs = [x for x in xs if x not in names]
        for ch in chunks(xs):
            for i, k, nm_, norm in g.execute(f"SELECT id, kind, name, norm FROM entities WHERE id IN ({','.join(map(str, ch))})"):
                names[i] = (k, nm_, norm)
    fetch_names(ids)

    def nm(i):
        return (names.get(i) or ("", f"#{i}", ""))[1]

    def measure_key(i):
        k, label, norm = names.get(i) or ("", "", "")
        yn = measure_number(norm, label)
        return (yn, f"Prop {yn[1]} ({yn[0]})") if yn else (("id", i), label)

    side_of = defaultdict(lambda: defaultdict(set))      # committee -> measure key -> {S, O}
    mlabel = {}
    for c, mid, so, how, fid in sides:
        if c in cmtes:
            k, label = measure_key(mid)
            side_of[c][k].add(so)
            mlabel.setdefault(k, label)

    # money in: every gift link into these committees
    temp_ids(g, "cm", cmtes)
    gifts = defaultdict(list)
    gift_span = {}
    for src, dst, total, fd, ld in g.execute("""SELECT l.src, l.dst, l.total, l.first_date, l.last_date FROM links l
                                                JOIN cm ON cm.id = l.dst WHERE l.type = 'gave' AND l.total > 0"""):
        gifts[dst].append((src, total))
        gift_span[(src, dst)] = widen(year_span(fd, None), year_span(ld, None))
    receipts = {}
    for c, lst in gifts.items():
        lst.sort(key=lambda x: -x[1])
        receipts[c] = sum(t for _, t in lst)
    log(f"gifts into {len(gifts):,} committees with Form 410 ties")
    fetch_names({d for c in gifts for d, _ in gifts[c][:BIG_RANK]})

    P = defaultdict(lambda: {"n": 0, "a": 0.0, "rows": []})
    amounts = {}                                         # name -> its headline amount, where the row sum would mislead
    top = {"people": [], "officer": [], "sponsor": []}

    def put(row, weight, sentence, filing, other, amount):
        if row is None:
            return
        e = P[row]
        e["n"] += 1
        e["a"] += amount or 0
        e["rows"].append((weight, [sentence, filing or None, other, round(amount) if amount else None]))

    def gift_filing(d, c):
        r = g.execute("SELECT filing_id FROM edges WHERE src = ? AND type = 'gave' AND dst = ? ORDER BY amount DESC LIMIT 1",
                      (d, c)).fetchone()
        return r[0] if r and r[0] else None

    def sponsor_groups(cs_run):
        """Committees grouped so that no two groups share a sponsor, a sponsor name word or a sponsor's short form."""
        items = [c for c in cs_run if sponsors.get(c)]
        parent = {c: c for c in items}

        def find(c):
            while parent[c] != c:
                parent[c] = parent[parent[c]]
                c = parent[c]
            return c
        owner = {}
        for c in items:
            mine = set()
            for s_ in sponsors[c]:
                w, sh, ini = name_keys(nm(s_))
                mine |= {("id", s_)} | {("w", x) for x in w} | {("s", x) for x in sh} | {("i", x) for x in ini}
            look = ({k for k in mine if k[0] != "i"} | {("i", k[1]) for k in mine if k[0] == "s"} |
                    {("s", k[1]) for k in mine if k[0] == "i"})
            for k in look:
                if k in owner:
                    a, b = find(c), find(owner[k])
                    if a != b:
                        parent[a] = b
            for k in mine:
                owner.setdefault(k, c)
        groups = defaultdict(list)
        for c in items:
            groups[find(c)].append(c)
        return sorted(groups.values(), key=lambda cs_: -sum(receipts.get(x, 0) for x in cs_))

    def lead_sponsor(group):
        n = Counter(s_ for c in group for s_ in sponsors[c])
        return min(n, key=lambda s_: (-n[s_], nm(s_)))

    # ---- 1. people who are officers of many committees ----
    n1 = 0
    for p, cs in roles.items():
        if R.get(p) is None:
            continue
        runs = {c for c, rs in cs.items() if any(r[0] in RUNS for r in rs)}
        # committees the person runs without also keeping its books (professional treasurers are often listed
        # as principal officer too)
        steers = {c for c in runs if not any(r[0] in ("treasurer", "assistant treasurer") or "TREAS" in (r[1] or "").upper()
                                            for r in cs[c])}
        both = []
        by_key = defaultdict(lambda: {"S": set(), "O": set()})
        for c in cs:
            for k, ss in side_of[c].items():
                for s_ in ss:
                    by_key[k][s_].add(c)
        for k, v in by_key.items():
            if v["S"] and v["O"] and (len(v["S"] | v["O"]) > 1):
                yes = max(v["S"], key=lambda c: receipts.get(c, 0))
                no = max(v["O"] - {yes} or v["O"], key=lambda c: receipts.get(c, 0))
                if yes != no:
                    both.append((k, yes, no))
        groups = sponsor_groups(steers) if len(steers) >= MANY_GROUPS else []
        if not both and len(groups) < MANY_GROUPS and len(cs) < MANY_COMMITTEES:
            continue
        n1 += 1
        raised = sum(receipts.get(c, 0) for c in cs)
        role_of = {c: sorted({r[0] for r in rs}, key=lambda r: ORDER.get(r, 9)) for c, rs in cs.items()}
        decides = [b for b in both if role_of[b[1]][0] in RUNS or role_of[b[2]][0] in RUNS]
        for k, yes, no in both:
            put(R.get(p), (3e12 if (k, yes, no) in decides else 2.5e12) + receipts.get(yes, 0) + receipts.get(no, 0),
                f"{role_text(cs[yes]).capitalize()} of {nm(yes)}, on the yes side of {mlabel[k]}, and "
                f"{role_text(cs[no])} of {nm(no)}, on the no side", cs[yes][0][4], R.get(no), None)
        for c in sorted(cs, key=lambda c: -receipts.get(c, 0)):
            rs = sorted(cs[c], key=lambda r: ORDER.get(r[0], 9))
            role, title, fd, ld, fid, cur = rs[0]
            sp = sorted(sponsors.get(c, ()), key=lambda s_: nm(s_))
            sp_txt = f", sponsored by {', '.join(nm(s_) for s_ in sp[:2])}" + (" and others" if len(sp) > 2 else "") if sp else ""
            put(R.get(p), (2e12 if c in runs else 1e12) + receipts.get(c, 0),
                f"{role_text(rs).capitalize()} of {nm(c)}{sp_txt}; {span(fd, ld, cur)}", fid, R.get(c), receipts.get(c))
        amounts[R.get(p)] = raised          # money raised by the committees this person serves, counted once
        mix = Counter(" and ".join(ROLE[r] for r in role_of[c]) for c in cs)
        parts = []
        if len(groups) >= MANY_GROUPS:
            who = ("principal officer" if all(r[0] != "proponent" for c in steers for r in cs[c])
                   else "principal officer or proponent")
            ex = "; ".join(nm(lead_sponsor(gr)) for gr in groups[:3]) + (f"; {len(groups) - 3} more" if len(groups) > 3 else "")
            parts.append(f"{who} of {len(steers)} committees for {len(groups)} different sets of sponsors ({ex})")
        parts.append(f"officer of {len(cs)} committees" + (" in all" if parts else "") + " (" +
                     ", ".join(f"{r} of {n}" for r, n in mix.most_common(3)) + ")")
        if both:
            k, yes, no = (decides or both)[0]
            ry, rn = ROLE[role_of[yes][0]], ROLE[role_of[no][0]]
            parts.append(f"on both sides of {mlabel[k]}" + (f", as {ry} on each" if ry == rn else f" ({ry} for, {rn} against)"))
        score = (len(decides) * 30 + (len(both) - len(decides)) * 5 + len(groups) * 8 + len(steers) + len(cs) * 0.02)
        top["people"].append((score, [R.get(p), round(raised), f"{nm(p)}: " + "; ".join(parts)]))
    log(f"people who are officers of many committees: {n1:,}")

    # ---- 2. principal officers who work for or lobbied for a large donor ----
    runners = {p for p, cs in roles.items() for c, rs in cs.items() if any(r[0] in RUNS for r in rs)}
    temp_ids(g, "pp", runners)
    spans = {}                                           # (person, org, category) -> (first year, last year) or None
    for x, p, cat, date, note in g.execute("""SELECT e.src, e.dst, e.category, e.date, e.note FROM edges e
                                              JOIN pp ON pp.id = e.dst WHERE e.type = 'employs'"""):
        k = (p, x, cat if cat in TIE else None)
        spans[k] = widen(spans.get(k), year_span(date, note))
    fetch_names({x for _, x, _ in spans})
    ties = defaultdict(dict)                             # person -> org -> (strength, sentence, years)
    firms = defaultdict(dict)                            # person -> lobbying firm -> (category, years)
    for (p, x, cat), ys in spans.items():
        strength = STRENGTH.get(cat, 1)
        sentence = (TIE.get(cat) or EMPLOYER).format(x=nm(x)) + (f" ({yrs(ys)})" if ys and cat in TIE else "")
        if strength > ties[p].get(x, (0,))[0]:
            ties[p][x] = (strength, sentence, ys if cat in TIE else None)
        if (cat in LOBBY_TIES or (names.get(x) or ("",))[0] == "firm") and ys:
            firms[p][x] = (cat if cat in LOBBY_TIES else "lobbyist of firm", widen(firms[p].get(x, (None, None))[1], ys))
    all_firms = {f for fs in firms.values() for f in fs}
    temp_ids(g, "ff", all_firms)
    clients = defaultdict(list)
    for cl, f, fd, ld in g.execute("""SELECT l.src, l.dst, l.first_date, l.last_date FROM links l JOIN ff ON ff.id = l.dst
                                      WHERE l.type = 'hired'"""):
        clients[f].append((cl, widen(year_span(fd, None), year_span(ld, None))))
    fetch_names({cl for f in clients for cl, _ in clients[f]})
    for p, fs in firms.items():
        for f, (cat, ys) in fs.items():
            for cl, cys in clients.get(f, ()):
                both_yrs = overlap(ys, cys)
                if both_yrs and STRENGTH["client"] > ties[p].get(cl, (0,))[0]:
                    ties[p][cl] = (STRENGTH["client"], TIE[cat].format(x=nm(f)) + f" ({yrs(ys)}), which {nm(cl)} hired "
                                   f"({yrs(cys)})", both_yrs)
    found = []
    for p in runners:
        if not ties.get(p):
            continue
        for c, rs in roles[p].items():
            run = [r for r in rs if r[0] in RUNS]
            if not run:
                continue
            ry = (min(mdy_year(r[2]) or 9999 for r in run), max(mdy_year(r[3]) or 0 for r in run))
            spon = set(sponsors.get(c, ()))
            kin = spon | {k for s_ in spon for k in sponsored[s_]}
            for rank, (d, amt) in enumerate(gifts.get(c, [])[:BIG_RANK], 1):
                if amt < BIG_GIFT or d not in ties[p] or d in kin or d == c:
                    continue
                strength, tie, ty = ties[p][d]
                if ty and ry[0] <= ry[1] and (ty[1] < ry[0] - MAX_GAP or ty[0] > ry[1] + MAX_GAP):
                    continue                             # the job or lobbying is years away from the committee role
                if related(nm(d), nm(c)) or any(related(nm(d), nm(s_)) for s_ in spon):
                    continue                             # the group the committee is named after, or its sponsor
                found.append((amt, c, p, d, rank, tie, run[0], ry))
    found.sort(key=lambda x: -x[0])
    for amt, c, p, d, rank, tie, role, ry in found:
        fid = gift_filing(d, c)
        who = ROLE[role[0]]
        gy = yrs(gift_span.get((d, c)))
        on = f" (listed {yrs(ry)})" if ry[0] <= ry[1] else ""
        put(R.get(c), 4e12 + amt, f"Its {who} {nm(p)}{on} {tie}; {nm(d)} gave it {money(amt)} "
            f"({gy + '; ' if gy else ''}its no. {rank} donor)", fid, R.get(d), amt)
        put(R.get(p), 4e12 + amt, f"{who.capitalize()} of {nm(c)}{on}, which received {money(amt)} from {nm(d)}"
            f"{' (' + gy + ')' if gy else ''}; {nm(p)} {tie}", role[4], R.get(c), amt)
        put(R.get(d), 4e12 + amt, f"Gave {money(amt)} to {nm(c)}{' (' + gy + ')' if gy else ''}, whose {who} {nm(p)} {tie}",
            fid, R.get(c), amt)
        if R.get(c) is not None:
            top["officer"].append((amt, [R.get(c), round(amt), f"{nm(c)}: {who} {nm(p)} {tie}; {nm(d)} gave {money(amt)}"]))
    log(f"committees whose principal officer works or lobbied for a large donor: {len({x[1] for x in found}):,} "
        f"({len(found):,} officer-donor pairs)")

    # ---- 3. sponsored committees funded mostly by others ----
    n3 = 0
    for c, sp in sponsors.items():
        total = receipts.get(c, 0)
        if not sp or total < MIN_RECEIPTS or R.get(c) is None:
            continue
        named = {s_ for s_, v in sp.items() if v[3]} or set(sp)
        kin = set().union(*(sponsored[s_] for s_ in sp)) | set(sp)
        sp_names = [nm(s_) for s_ in sp]

        def tied(d):
            return d in kin or bool(POOLED.search(nm(d))) or any(related(nm(d), x) for x in sp_names)
        tied_amt = sum(a for d, a in gifts[c] if tied(d))
        if tied_amt >= SPONSOR_SHARE * total:
            continue
        others = [(d, a) for d, a in gifts[c] if not tied(d)]
        pooled = any(POOLED.search(nm(d)) for d, _ in gifts[c])
        fetch_names([d for d, _ in others[:5]])
        n3 += 1
        them = "them" if len(named) > 1 else "it"
        s_names = ", ".join(nm(s_) for s_ in sorted(named, key=nm)[:3]) + (" and others" if len(named) > 3 else "")
        first = sorted(named, key=nm)[0]
        fd, ld, fid, cur = sp[first]
        put(R.get(c), 5e12 + total, f"Names {s_names} as sponsor ({span(fd, ld, cur)}); {money(tied_amt)} of the "
            f"{money(total)} it received ({pct(tied_amt, total)}) came from {them}" +
            (f", groups tied to {them} or pooled small contributions" if pooled else f" or groups tied to {them}"),
            fid, R.get(first), tied_amt)
        for d, a in others[:5]:
            put(R.get(c), 5e12 + a, f"{nm(d)} gave {money(a)} ({pct(a, total)} of its receipts) and is not a named sponsor",
                gift_filing(d, c), R.get(d), a)
        for s_ in named:
            put(R.get(s_), 5e12 + total, f"Named as sponsor of {nm(c)}, which received {pct(tied_amt, total)} of its "
                f"{money(total)} from its named sponsors and groups tied to them", sp[s_][2], R.get(c), total - tied_amt)
        amounts[R.get(c)] = max(amounts.get(R.get(c), 0), total - tied_amt)
        lead, lead_amt = others[0]
        top["sponsor"].append((lead_amt * lead_amt / total, [R.get(c), round(total - tied_amt),
            f"{nm(c)}: names {s_names} as sponsor; {pct(tied_amt, total)} of {money(total)} came from {them} or groups "
            f"tied to {them}; "
            f"largest funder {nm(lead)} ({money(lead_amt)}, {pct(lead_amt, total)})"]))
    log(f"sponsored committees funded mostly by others: {n3:,}")

    # ---- write ----
    p_out = {}
    for row, e in P.items():
        e["rows"].sort(key=lambda x: -x[0])
        p_out[str(row)] = {"n": e["n"], "a": round(amounts.get(row, e["a"])), "rows": [r for _, r in e["rows"][:KEEP]]}
    people, said = [], set()
    for score, t in sorted(top["people"], key=lambda x: -x[0]):
        who = t[2].split(":")[0].upper()          # one line per name: the same person can be split across cities
        if who not in said:
            said.add(who)
            people.append((score, t))
    top["people"] = people
    lists = [sorted(top[k], key=lambda x: -x[0]) for k in ("officer", "sponsor", "people")]
    merged, seen, i = [], set(), 0
    while len(merged) < TOP and any(i < len(l) for l in lists):
        for l in lists:
            if i < len(l) and len(merged) < TOP and l[i][1][0] not in seen:
                merged.append(l[i][1])
                seen.add(l[i][1][0])
        i += 1
    doc = {"key": KEY, "title": "Who runs and sponsors committees",
           "desc": ("Sets each committee's statement of organization (Form 410: officers, treasurers, sponsors, the measures "
                    "it was formed for) beside who funds it and where its officers work or lobby. Most of these ties are "
                    "routine: professional treasurers and campaign lawyers serve hundreds of committees, a sponsor's own "
                    "staff often run its committee, and a trade group's members often pay for the committee it sponsors."),
           "top": merged, "p": p_out}
    path = os.path.join(out, f"patterns.{KEY}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, separators=(",", ":"))
    log(f"wrote {path}: {len(p_out):,} names, {len(merged)} headline rows, {os.path.getsize(path) / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
