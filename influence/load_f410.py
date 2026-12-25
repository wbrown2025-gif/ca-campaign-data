"""Who runs, sponsors and controls each committee (Form 410), and each candidate's declared seat (Form 501),
from the stage built by influence.stage_f410.

Edges added (source "calaccess:f410"):
  officer    person -> committee     treasurer, assistant treasurer, principal officer (with the title given),
                                     ballot measure proponent, slate mailer content approver. One edge per
                                     person, committee and role: date = the latest statement that lists them,
                                     n = statements listing them, note = role, title, first and last statement.
  sponsors   org -> committee        sponsoring organization named on the statement (the type FEC PACs use)
  controls   candidate -> committee  candidate, officeholder or legislator-proponent named as controlling the
                                     committee, only where that candidate does not already control it
  supported / opposed  committee -> measure   committees primarily formed for a numbered statewide
                                     proposition, where the number and year match measure nodes in the graph

Each Form 410 amendment restates the committee's officers as of its date (see stage_f410), so a role on
earlier statements only is kept with "not on the latest statement" in its note; history=False keeps only the
committee's current statement. Committees are the existing nodes (keyed by filer id as in load_calaccess);
a committee missing from the graph gets a node only if its latest statement is from `since` on and it had not
terminated before then (new 2028 and 2030 campaign committees, for example).

f501_seats() returns each candidate's latest Form 501 office and district; fix_seat_labels() applies it to
labels that carry the nightly race list's contest numbers (see its docstring).
"""
import re
from collections import Counter, defaultdict

import duckdb

from .load_calaccess import Officials, rows
from .normalize import clean, first_name, org_key, person_key

S = "calaccess:f410"
ROLE = {"treasurer": "Treasurer", "assistant treasurer": "Assistant treasurer", "principal officer": "Principal officer",
        "proponent": "Ballot measure proponent", "slate mailer": "Authorizes slate mailer contents"}
STATE_OFFICES = {"ASM", "SEN", "GOV", "LTG", "ATT", "TRE", "INS", "SOS", "CON", "SUP", "BOE"}
STATEWIDE = re.compile(r"STATE|CALIFORNIA|^CA$", re.I)
PROP_NUM = re.compile(r"^\s*(?:PROP(?:OSITION)?\.?\s*|NO\.?\s*)?(\d{1,2})\s*$", re.I)
PROP_IN_NAME = re.compile(r"\bPROP(?:OSITION)?\.?\s*(\d{1,2})\b|\b(?:YES|NO) ON (?:PROP(?:OSITION)?\.? ?)?(\d{1,2})\b", re.I)
MEASURE_KEY = re.compile(r"^(\d{4})\|(\d{1,3})\|")
MEASURE_UNNUMBERED = re.compile(r"^(\d{4})\|(?:TBD)?\|")
SF_PROP = re.compile(r"^sf:prop:(\d{1,2}):(\d{4})$")
PROP_IN_LABEL = re.compile(r"\bPROP(?:OSITION|OSITON)?\.?:?\s*(\d{1,2})\b", re.I)


def mdy(d):
    """2019-03-01 -> 3/1/2019."""
    s = str(d or "")[:10]
    return f"{int(s[5:7])}/{int(s[8:10])}/{s[:4]}" if len(s) == 10 and s[4] == "-" else ""


def listed(first, last, current):
    span = f"listed {mdy(first)}" if not last or str(first) == str(last) else f"listed {mdy(first)} to {mdy(last)}"
    return span if current else f"{span}, not on the latest statement"


def describe(f):
    """'Sponsored general purpose committee (Form 410), qualified 3/1/2019, terminated 12/31/2022'."""
    kind = ("primarily formed committee" if f["primarily_formed"] else "general purpose committee" if f["general_purpose"]
            else "controlled committee" if f["controlled"] else "committee")
    if f["controlled"] and kind != "controlled committee":
        kind = "candidate-controlled " + kind
    if f["sponsored"]:
        kind = "sponsored " + kind
    if f["form"] == "F400":
        kind = "slate mailer organization"
    out = kind[:1].upper() + kind[1:] + " (Form 410)" * (f["form"] == "F410")
    if f["qual_date"]:
        out += f", qualified {mdy(f['qual_date'])}"
    if f["term_date"]:
        out += f", terminated {mdy(f['term_date'])}"
    return out


def prop_number(bal_num, bal_juris, juris_cd, name):
    """Statewide proposition number on a Form 410 ballot measure line, or None (local or unnumbered measures)."""
    if not (STATEWIDE.search(bal_juris or "") or (juris_cd or "") == "STW"):
        return None
    m = PROP_NUM.match(bal_num or "") or PROP_IN_NAME.search(name or "")
    return int(next(x for x in m.groups() if x)) if m else None


def measure_number(norm, name):
    """(election year, proposition number) of a measure node, from its key or, for keys without a number,
    its name ('Proposition 13 (2020)'); None for local and unnumbered measures."""
    m = MEASURE_KEY.match(norm or "")
    if m:
        return int(m.group(1)), int(m.group(2))
    m = SF_PROP.match(norm or "")
    if m:
        return int(m.group(2)), int(m.group(1))
    m = MEASURE_UNNUMBERED.match(norm or "")
    n = PROP_IN_LABEL.search(name or "") if m else None
    return (int(m.group(1)), int(n.group(1))) if n else None


def measure_year(by_num, num, first_date):
    """Election year of a proposition a committee was formed for: the first year with a measure node of that
    number from the year of its first statement on (up to two years later), else the year before."""
    y = int(str(first_date)[:4])
    years = [x for x in (y, y + 1, y + 2) if (x, num) in by_num] or [x for x in (y - 1,) if (x, num) in by_num]
    return years[0] if years else None


def pick_measure(by_num, ie_to, ie_count, cmte, num, first_date):
    """(measure node, year): among nodes for that number and year (spellings of one proposition), the one this
    committee already reports independent spending on, else the one with the most independent spending."""
    year = measure_year(by_num, num, first_date)
    if not year:
        return None, None
    nodes = by_num[(year, num)]
    mine = [x for x in nodes if x in ie_to.get(cmte, ())]
    return min(mine or nodes, key=lambda x: (-ie_count[x], x)), year


def officials_of(g):
    """The candidate name index load_calaccess builds; rebuilt from candidate nodes when it is missing."""
    off = getattr(g, "officials", None)
    if off is None:
        off = g.officials = Officials()
        for r in g.rows:
            if r[1] == "candidate" and r[0] not in g.remap:
                f, l = Officials.split(r[2])
                if l:
                    off.add(r[0], f or "", l)
    return off


def load_f410(g, path, log=print, history=True, since="2019-01-01", describe_committees=True):
    con = duckdb.connect(path, read_only=True)
    off = officials_of(g)
    facts = {}
    cols = ["cmte_id", "name", "form", "latest_date", "qual_date", "term_date", "city", "st", "controlled",
            "primarily_formed", "general_purpose", "sponsored", "broad_based"]
    for r in con.execute(f"SELECT {', '.join(cols)} FROM committees").fetchall():
        facts[r[0]] = dict(zip(cols, r))

    def live(x):
        while x in g.remap:
            x = g.remap[x]
        return x

    cmte, stat = {}, Counter()

    def committee(cid):
        if cid in cmte:
            return cmte[cid]
        e = g.ids.get(("committee", cid))
        f = facts.get(cid)
        if e:
            e = live(e)
            stat["matched"] += 1
            if describe_committees and f:
                g.set_detail(e, describe(f))
        elif f and f["latest_date"] and str(f["latest_date"]) >= since and \
                (not f["term_date"] or str(f["term_date"]) >= since):
            e = g.entity("committee", cid, f["name"] or f"Committee {cid}", f["city"], f["st"], ext_id=cid,
                         detail=describe(f), source=S)
            g.org_alias.setdefault(org_key(f["name"]), e)
            stat["created"] += 1
        else:
            stat["skipped"] += 1
        cmte[cid] = e
        return e

    # ---- candidates and proponents who control the committee ----
    controllers = defaultdict(set)      # committee -> candidates that already control it
    for s_, d in g.edges_of("controls"):
        controllers[d].add(s_)
    ctl = Counter()
    cand_proponents = set()             # (committee id, person key) of proponents found as candidates
    for cid, role, key, last, first, office_cd, dist, fd, ld, filing, current in rows(con, """
            SELECT cmte_id, role, key, last, first, office_cd, dist_no, CAST(first_date AS VARCHAR),
                   CAST(last_date AS VARCHAR), filing_id, current FROM controllers
            WHERE role IN ('controlling candidate', 'proponent') ORDER BY cmte_id, last_date"""):
        if not history and not current:
            continue
        c = committee(cid)
        if not c or not last:
            continue
        name = f"{first or ''} {last}".strip()
        want = Officials.split(name)
        if not want[1]:
            continue
        if any(Officials.split(g.name_of(x)) == want for x in controllers[c]):
            ctl["already"] += 1
            if role == "proponent":
                cand_proponents.add((cid, key))
            continue
        cand = off.find_candidate(g, name)
        if role == "proponent":
            if not cand:
                continue                 # not a candidate: kept as an officer edge below
            cand_proponents.add((cid, key))
        if cand is None:
            # A new candidate node only for a committee nobody controls yet that carries the person's name or
            # names a state office ("Lieutenant Governor Bustamante 2002 Committee"), so a lawyer or assistant
            # treasurer typed into the wrong section does not become a candidate.
            in_name = set(clean(last).split()) <= set(clean(g.name_of(c)).split())
            if controllers[c] or not (in_name or (office_cd or "") in STATE_OFFICES):
                ctl["unmatched"] += 1
                continue
            cand = g.entity("candidate", f"name:{first_name(first)}|{clean(last)}", name.title() if name.isupper() else name,
                            source=S)
            off.add(cand, first or "", last)
            ctl["new candidates"] += 1
        cand = live(cand)
        if cand in controllers[c]:
            ctl["already"] += 1
            continue
        what = "state measure proponent controlling the committee" if role == "proponent" else "controlling candidate or officeholder"
        if (g.rows[c - 1][6] or "") in getattr(g, "primarily_formed", ()):     # an outside group naming whom it backs
            continue
        g.edge(cand, c, "controls", None, ld, "Form 410", f"{what}; {listed(fd, ld, current)}", S, filing)
        controllers[c].add(cand)
        ctl["added"] += 1

    # ---- officers and treasurers ----
    known = Counter()
    people = set()
    by_role = Counter()
    for cid, role, key, last, first, city, st, title, fd, ld, n, filing, current in rows(con, """
            SELECT cmte_id, role, pkey, last, first, city, st, title, CAST(first_date AS VARCHAR),
                   CAST(last_date AS VARCHAR), n, filing_id, current FROM officers ORDER BY cmte_id, role, pkey"""):
        if not history and not current:
            continue
        if role == "proponent" and (cid, key) in cand_proponents:
            continue
        c = committee(cid)
        if not c:
            continue
        k = person_key(last, first, city)
        if k.startswith("|") or not first:
            continue
        existed = ("person", k) in g.ids
        p = g.person(last, first, city, st, S)
        if not p:
            continue
        if p not in people:
            people.add(p)
            known["existing" if existed else "new"] += 1
        label = ROLE.get(role, role.capitalize())
        if title and role in ("principal officer", "proponent", "slate mailer") and clean(title) not in clean(label):
            label = f"{label}: {title}"
        g.edge(p, c, "officer", None, ld, role, f"{label}; {listed(fd, ld, current)}", S, filing, n or 1)
        by_role[role] += 1

    # ---- sponsors ----
    spo = Counter()
    for cid, skey, name, raw, city, st, ind, fd, ld, n, filing, current in rows(con, """
            SELECT cmte_id, skey, name, raw_name, city, st, ind_group, CAST(first_date AS VARCHAR),
                   CAST(last_date AS VARCHAR), n, filing_id, current FROM sponsors ORDER BY cmte_id, skey"""):
        if not history and not current:
            continue
        c = committee(cid)
        if not c or not name:
            continue
        if "|" in (skey or ""):          # a person named as sponsor
            sp = g.person(name, skey.split("|")[1], city, st, S)
        else:
            sp = g.org(name, city, st, S)
        if not sp or live(sp) == c:
            continue
        g.edge(sp, c, "sponsors", None, ld, (ind or "")[:60] or None,
               f"sponsor named on its statement of organization (Form 410); {listed(fd, ld, current)}", S, filing, n or 1)
        spo["edges"] += 1

    # ---- ballot measures a committee was primarily formed for ----
    by_num = defaultdict(list)
    for r in g.rows:
        if r[1] == "measure" and r[0] not in g.remap:
            k = measure_number(r[3], r[2])
            if k:
                by_num[k].append(r[0])
    ie_to = defaultdict(set)
    ie_count = Counter()
    for t in ("ie_support", "ie_oppose"):
        for s_, d in g.edges_of(t):
            ie_to[s_].add(d)
            ie_count[d] += 1
    meas = Counter()
    for cid, name, bal_num, bal_juris, juris_cd, so, fd, ld, filing, current in rows(con, """
            SELECT cmte_id, name, bal_num, bal_juris, juris_cd, sup_opp, CAST(first_date AS VARCHAR),
                   CAST(last_date AS VARCHAR), filing_id, current FROM purposes WHERE kind = 'measure'"""):
        num = prop_number(bal_num, bal_juris, juris_cd, name)
        if so not in ("S", "O") or not fd or not num:
            continue
        if not measure_year(by_num, num, fd):
            meas["no measure node"] += 1
            continue
        c = committee(cid)
        if not c:
            continue
        target, year = pick_measure(by_num, ie_to, ie_count, c, num, fd)
        side = "support" if so == "S" else "oppose"
        g.edge(c, target, "supported" if so == "S" else "opposed", None, fd, "Form 410 primarily formed committee",
               f"formed to {side} Prop {num} ({year}), per its statement of organization; {listed(fd, ld, current)}",
               S, filing)
        meas[side] += 1

    log(f"  Form 410 committees: {stat['matched']:,} matched existing nodes, {stat['created']:,} new, "
        f"{stat['skipped']:,} not in the graph and inactive since before {since}")
    log(f"  officer edges: " + ", ".join(f"{k} {v:,}" for k, v in by_role.most_common()) +
        f"; people: {known['existing']:,} already in the graph, {known['new']:,} new")
    log(f"  sponsors: {spo['edges']:,}; controls added: {ctl['added']:,} ({ctl['new candidates']:,} new candidate nodes, "
        f"{ctl['already']:,} already controlling, {ctl['unmatched']:,} names left unmatched); "
        f"measure links: {meas['support']:,} support, {meas['oppose']:,} oppose")
    con.close()
    return {"committees": dict(stat), "officers": dict(by_role), "people": dict(known), "sponsors": spo["edges"],
            "controls": dict(ctl), "measures": dict(meas)}


# ---------------------------------------------------------------- Form 501 seats

SEAT = re.compile(r"^(?P<pre>(?:[^|]*\| )?)(?P<office>State Assembly|State Senate|Board of Equalization)(?: (?P<num>\d+))?$")
OFFICE_CD = {"State Assembly": 30013, "State Senate": 30012, "Board of Equalization": 30009}


def f501_seats(path):
    """Each candidate's latest Form 501 office and district, by candidate filer id (the id candidate nodes are
    keyed by). Termination statements are skipped.

    {"1458637": {"office": "State Assembly", "district": "13", "label": "State Assembly 13", "office_cd": 30013,
                 "party": "Democratic", "year": 2028, "date": "2026-11-18", "filing_id": "3232736",
                 "committee_id": "1477142", "by_office": {30013: {...the latest statement for that office...}}}}"""
    con = duckdb.connect(path, read_only=True)
    out = {}
    for fid, office_cd, office, dist, party, year, date, filing, cmte in con.execute("""
            SELECT filer_id, office_cd, office, district, party, year, CAST(rpt_date AS VARCHAR), filing_id, committee_id
            FROM cand501 WHERE form = 'F501' AND coalesce(statement, '') <> 'TERMINATION' AND filer_id IS NOT NULL
            ORDER BY filer_id, rpt_date NULLS FIRST, try_cast(filing_id AS BIGINT)""").fetchall():
        rec = {"office": office, "district": dist, "label": f"{office or ''} {dist or ''}".strip() or None,
               "office_cd": office_cd, "party": party, "year": year, "date": date, "filing_id": filing, "committee_id": cmte}
        cur = out.setdefault(fid, {"by_office": {}})
        by_office = cur.pop("by_office")
        if office_cd:
            by_office[office_cd] = rec
        cur.clear()
        cur.update(rec)
        cur["by_office"] = by_office
    con.close()
    return out


def district_codes(path):
    """Contest number in the nightly race list -> real district. The race list numbers districts by their
    CAL-ACCESS lookup code minus 17000 (code 17002 is district 13), so this decodes them."""
    con = duckdb.connect(path, read_only=True)
    out = {c - 17000: str(int(d)) for c, d in con.execute(
        "SELECT code_id, code_desc FROM lookup WHERE code_type = 17000 AND code_id > 17000").fetchall() if d and d.strip().isdigit()}
    con.close()
    return out


def fix_seat_labels(g, path, log=print, fill_empty=False):
    """Replace contest numbers with real districts in labels from the nightly race list ("Democratic | State
    Assembly 7" for a candidate running in Assembly District 68). Run it after the loaders and before
    merge_people: lawmakers whose label came from the roll-call roster (g.seats) are left alone, and
    merge_people still gives the roster's seat to a lawmaker folded in later.

    Candidates and committees ("candidate | State Assembly 7"): the race list's contest number decoded through
    the CAL-ACCESS district lookup; a number the lookup does not have falls back to the candidate's latest
    Form 501 district for the same office. A candidate label whose number already is that Form 501 district
    is left alone (labels from other sources carry real districts). Board of Equalization labels, which
    load_campaigns leaves without a number, get the Form 501 district. Labels are compared with Form 501 districts first: if the race list
    already carries real districts (raw numbers match Form 501 more often than decoded ones), nothing is
    decoded. With fill_empty, candidates with no label get their latest Form 501 seat
    ("State Assembly 13 (2028 Form 501)")."""
    seats = f501_seats(path)
    decode = district_codes(path)
    roster = getattr(g, "seats", {})
    n = Counter()

    def f501(r, office):
        s = seats.get(r[3]) or seats.get(r[6] or "")
        rec = s["by_office"].get(OFFICE_CD[office]) if s else None
        return rec["district"] if rec else None

    todo = []
    raw_agree = decoded_agree = 0
    for r in g.rows:
        if r[1] not in ("candidate", "committee") or r[0] in g.remap or r[0] in roster:
            continue
        if fill_empty and r[1] == "candidate" and not r[7]:
            s = seats.get(r[3]) or seats.get(r[6] or "")
            if s and s["label"]:
                r[7] = f"{s['label']} ({s['year']} Form 501)" if s["year"] else s["label"]
                n["candidate labels filled"] += 1
            continue
        m = SEAT.match(r[7] or "")
        if m:
            todo.append((r, m))
            num, d = m.group("num"), f501(r, m.group("office")) if r[1] == "candidate" else None
            if num and d:
                raw_agree += num == d
                decoded_agree += decode.get(int(num)) == d
    coded = decoded_agree > raw_agree
    log(f"  seat labels: race-list numbers match Form 501 districts {raw_agree:,} times as they stand and "
        f"{decoded_agree:,} times decoded; " + ("decoding them" if coded else "leaving them as they are"))
    for r, m in todo:
        office, num = m.group("office"), m.group("num")
        mine = f501(r, office) if r[1] == "candidate" else None
        if num and mine == num:
            continue                      # already the district the candidate's own Form 501 gives
        real = decode.get(int(num)) if num and coded else None
        if real is None and (coded or not num):
            real = mine
        if real and real != num:
            r[7] = f"{m.group('pre')}{office} {real}"
            n[f"{r[1]} labels fixed"] += 1
    log("  seat labels: " + (", ".join(f"{k} {v:,}" for k, v in n.items()) or "none changed"))
    return dict(n)
