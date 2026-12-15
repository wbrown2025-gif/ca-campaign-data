"""IRS automatic revocations of tax-exempt status (stage with influence.stage_revoked), linked to the organizations
already in the graph.

  IRS -> organization   revoked: one edge per revocation (an organization reinstated and revoked again has two).
                        amount None; date = the revocation date (the day the exemption ended: the due date of the
                        third return not filed); category "Tax-exempt status revoked"; note "Automatically revoked
                        for not filing a return for three years; posted <date the IRS listed it>", plus
                        "; reinstated <date>" when the list gives one (the same date as the revocation when the
                        exemption was restored retroactively, as if it had never lapsed), or, when it gives none and
                        the IRS master file lists the EIN as exempt (stage_revoked --master, else the "ruling" of
                        nonprofits_full.json), "; listed as exempt again in the IRS master file (ruling of YYYY-MM)"
                        ("(no reinstatement date given)" when the ruling in force predates the revocation),
                        or "; exempt again before a later revocation" for one of several revocations; then
                        "; matched by EIN" or "; matched by name and city"; no reinstatement words: none known;
                        filing_id "irs:revoked:<EIN>" (the EIN finds the organization in the IRS's Tax Exempt
                        Organization Search, apps.irs.gov/app/eos).
The IRS node is the federal body load_lda makes from lobbying reports, ("agency", "us:INTERNAL REVENUE SERVICE IRS");
it is made here when the build has no lobbying data. No organization is created: only nodes already in the graph
get links, so the loader runs after every loader that adds organizations, EINs or money.

Matching, in this order:
  1. EIN, any state. The EINs of nonprofits_full.json (influence.nonprofits_bulk; each record's norm resolved the way
     load_nonprofits resolves it) and of every node whose description or external id says "EIN 123456789"
     (load_nonprofits writes the first, load_527 the second). Those EINs were found by name, and a few are wrong
     ("John Kelly" carries the EIN of the National Association of Real Estate Brokers), so the node's name must
     share a distinctive word (not in GENERIC) with the name the IRS revoked (legal name or DBA), or one of five
     letters or more must appear in the other name written without spaces ("La Mesa Firefighters Local 4759" and
     "FIRE FIGHTERS"); outside California the legal name must agree unless the organization reported the EIN
     itself (the campaign donor "Asset Management Company" is not the Colorado "SAN LUIS VALLEY BEHAVIORAL
     HEALTH" that does business as "ASSET MANAGEMENT CORPORATION"). Renamed organizations are lost that way
     ("Worker Power", revoked as "CASE ACTION FUND"), but a node is not marked with another organization's
     revocation. An employee benefit trust (501(c)(9), (17), (18), (20), (21), (22), (24)) is named after its
     employer ("INTER-CON SECURITY SYSTEMS INC" | "PAID LEAVE PLAN &"), so it links only to a node whose own name
     says plan, trust or fund.
  2. Name and city, California rows only, for EINs that step 1 did not place. The IRS legal name, or the DBA when
     it shares a distinctive word with the legal name (a chapter: "LITTLE LEAGUE BASEBALL INC" doing business as
     "SOLEDAD LITTLE LEAGUE"), is turned into org_key and compared with the graph's organizations, and with
     same-name committees and lobbying firms (what Graph.org would resolve the name to). A node counts only when
       - its city is the IRS city (after clean(); the IRS cuts city names to 13 characters, "HUNTINGTN BCH" or
         "RCH PALOS VRD", so a shortened IRS city also matches a longer one word by word when each IRS word keeps
         the first letter and the letter order of the other word),
       - it has a political-money tie: an edge of a type in TIES, either direction,
       - it carries no EIN of its own (a node with a known EIN is linked only through that EIN),
       - the name is no other EIN's name or DBA anywhere on the IRS list: members of a group exemption share the
         parent's legal name (Knights of Columbus councils, Little Leagues, California Teachers Association
         chapters, PTAs), and same-name organizations are one node in the graph, so a shared name cannot say
         which organization a node is,
       - no other California organization in the IRS master file has the name (stage_revoked --master): the
         graph's "La Maestra Family Clinic Inc" is the exempt clinic of that name, not the revoked "La Maestra
         Amnesty Center" that used it as a DBA. Nor does an exempt organization in the same city have a near name
         (near_namesake): a legal name the matched name begins ("The Oakland Fund" of the mayor's behested payments
         is the exempt "Oakland Fund for Public Innovation", not the revoked "Oakland Fund"; "Kern County Law
         Enforcement" is the "... Foundation"), the same words (two or more) once words such as team, center,
         community, inc and an acronym are left out, in any order ("Downtown Streets Team" is the exempt
         "Downtown Streets Inc", not the revoked "Downtown Streets Team Inc"; "Union City Friends of Sister
         Cities"), or the same letters ("... ASSOCI ATION"). Different groups with near names are set aside too
         (the test is for doubt), but not ones whose names differ in a word that says what they are ("Coleman
         Action Fund for Children & Youth" beside "Coleman Children and Youth Services", "Costa Mesa Police
         Association" beside the "... Police Foundation"); and
       - the name is not a public body's ("East Bay Municipal Utility District": the revoked group of that name is
         not the district; "Victor Valley Community College", "Sugar Hill Elementary School": the revoked group of a
         school's name is a parents' club, the node most often the school) or a company's ("... LLC").
     Names need two words and six letters; a name cut short ("... &", or a DBA that goes on from it) and the
     benefit trusts of step 1 are not matched by name.
     The row is linked when exactly one node qualifies and no other EIN claims that node by name. Every revocation
     of a placed EIN is linked, including lines the IRS lists under another state.

    from influence.load_revoked import load_revoked
    load_revoked(g, "revoked.duckdb", nonprofits="nonprofits_full.json")          # in build_graph, after the others

    python -m influence.load_revoked revoked.duckdb --check graph.db [--nonprofits nonprofits_full.json] [--top 10]

--check tries the loader on a built graph.db through influence.harness (nothing is written to it; about 1.5 GB of
memory) and prints the match counts, example edges and the leads (see leads()). A harness graph holds entities but
no edges, so there the political-money ties are read from graph.db: load_revoked(g, path, ties_db="graph.db").

Each link and each lead is a pointer to records, not a finding. The IRS address is the last one it had; a revoked
group may carry on under a new EIN, a same-name group may be another organization, and the master file's ruling
month is when the IRS recognized it again, which can be later than the date its exemption was restored from.
"""
import json
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import date, timedelta

import duckdb

from .normalize import clean, org_key

S = "irs:revoked"
IRS = ("agency", "us:INTERNAL REVENUE SERVICE IRS")
IRS_NAME = "Internal Revenue Service (IRS)"
CATEGORY = "Tax-exempt status revoked"
NOTE = "Automatically revoked for not filing a return for three years"
TIES = ("gave", "paid", "ie_support", "ie_oppose", "behested", "hired", "grant", "awarded", "state_paid")
EIN_TEXT = re.compile(r"\bEIN (\d{9})\b")
ORG_KINDS = ("org", "committee", "firm")
PLANS = {"501(c)(9)", "501(c)(17)", "501(c)(18)", "501(c)(20)", "501(c)(21)", "501(c)(22)", "501(c)(24)"}
PLAN_WORDS = re.compile(r"\b(PLANS?|TRUSTS?|FUNDS?|BENEFITS?|VEBA|WELFARE|PENSION|RETIREMENT|INSURANCE)\b")
CUT = re.compile(r"(^|\s)(AND|OF|FOR|THE|TO|IN)$|[&,/-]\s*$|^\s*[&,/-]|^(AND|OF|FOR)\s")
# Words that say nothing about which organization a name is
GENERIC = {"THE", "AND", "FOR", "INC", "INCORPORATED", "CALIFORNIA", "NATIONAL", "AMERICAN", "AMERICA", "INTERNATIONAL",
           "UNITED", "STATES", "STATE", "COUNTY", "CITY", "ASSOCIATION", "FOUNDATION", "SOCIETY", "COUNCIL", "CENTER",
           "CLUB", "COMMITTEE", "FUND", "TRUST", "PROJECT", "PROGRAM", "COMMUNITY", "GROUP", "INSTITUTE", "SERVICES",
           "ORGANIZATION", "ALLIANCE", "COALITION", "NETWORK", "LEAGUE", "UNION", "FEDERATION", "FRIENDS", "CORPORATION",
           "COMPANY", "LLC", "PAC", "ACTION", "FUNDS", "PEOPLE", "NORTHERN", "SOUTHERN", "GREATER", "WEST", "EAST",
           "NORTH", "SOUTH", "LOS", "SAN", "SANTA", "DEL", "LAS"}
PUBLIC_BODY = re.compile(r"\b(UTILITY|WATER|IRRIGATION|SCHOOL|SANITARY|SANITATION|FIRE PROTECTION|HOSPITAL|HEALTH CARE|"
                         r"HEALTHCARE|PARK|RECREATION|COMMUNITY SERVICES|RESOURCE CONSERVATION|TRANSIT|CEMETERY|MOSQUITO|"
                         r"VECTOR CONTROL|FLOOD CONTROL|AIRPORT|HARBOR|LIBRARY|POLICE|SEWER|DRAINAGE|RECLAMATION) "
                         r"DISTRICT\b|^(CITY|COUNTY|TOWN|STATE) OF |\bUNIFIED SCHOOL\b|\bCOUNTY OFFICE OF EDUCATION\b|"
                         r"\bCOMMUNITY COLLEGE( DISTRICT)?$|\b(ELEMENTARY|MIDDLE|HIGH) SCHOOL$")
# words a name gains or loses between filings without becoming another organization's (near_namesake);
# foundation, fund, association and services are not among them: they often name a separate body ("Costa Mesa
# Police Association" beside the "Costa Mesa Police Foundation")
VARIANT = {"THE", "AND", "FOR", "INC", "INCORPORATED", "CORPORATION", "CORP", "COMPANY", "SOCIETY", "ORGANIZATION",
           "CENTER", "CENTRE", "TEAM", "INITIATIVE", "PROJECT", "PROGRAM", "PROGRAMS", "NETWORK", "GROUP", "COUNCIL",
           "COMMITTEE", "CLUB", "LEAGUE", "INSTITUTE", "ALLIANCE", "COALITION", "CHAPTER", "DISTRICT", "COMMERCE",
           "COMMUNITY", "CALIFORNIA", "USA", "AMERICA", "AMERICAN", "NATIONAL", "INTERNATIONAL", "GREATER", "METRO",
           "METROPOLITAN", "COUNTY"}
SMALL = {"OF", "THE", "AND", "FOR", "IN", "AT", "TO", "ON", "A"}
COMPANY = re.compile(r"\b(L\.?\s?L\.?\s?C|L\.?\s?L\.?\s?P|L\.?\s?P|P\.?\s?L\.?\s?L\.?\s?C|A\.?\s?P\.?\s?C)\.?\s*$", re.I)
COLS = ("ein, name, dba, city, state, subsection, CAST(revoked AS VARCHAR), CAST(posted AS VARCHAR), "
        "CAST(reinstated AS VARCHAR), ca, nth, times")
LAG = timedelta(days=60)   # a revocation posted this close to the master file's date may not have reached it yet


def live(g, e):
    while e in g.remap:
        e = g.remap[e]
    return e


def words(*names):
    return {w for nm in names if nm for w in org_key(nm).split() if len(w) > 2 and w not in GENERIC}


def names_agree(a, b):
    """Two names (lists of spellings) share a distinctive word, or one's word of 5+ letters is inside the other's
    name written without spaces."""
    wa, wb = words(*a), words(*b)
    if wa & wb:
        return True
    sa, sb = ("".join(org_key(x).split()) for x in (" ".join(a), " ".join(b)))
    return any(len(w) >= 5 and w in sb for w in wa) or any(len(w) >= 5 and w in sa for w in wb)


def core(key):
    """The words of a name key that say which organization it is: VARIANT words, short words and an acronym of
    the other words ("KERN COUNTY BLACK CHAMBER OF COMMERCE KCBCC") left out."""
    toks = key.split()
    out = set()
    for i, t in enumerate(toks):
        if len(t) <= 2 or t in VARIANT:
            continue
        initials = "".join(x[0] for j, x in enumerate(toks) if j != i and x not in SMALL)
        if len(t) >= 3 and t.isalpha() and t in initials:
            continue
        out.add(t)
    return frozenset(out)


def plan_ok(subsection, node_name):
    """An employee benefit trust links only to a node that is itself a plan, trust or fund."""
    return subsection not in PLANS or bool(PLAN_WORDS.search((node_name or "").upper()))


def usable(key):
    return len(key) >= 6 and " " in key


def keys_of(name, dba):
    """Name keys of an IRS row for step 2: the legal name, and a DBA that shares a distinctive word with it."""
    if CUT.search(name) or (dba and CUT.search(dba)):
        return []
    out = [org_key(name)]
    if dba and words(name) & words(dba):
        out.append(org_key(dba))
    return [k for k in dict.fromkeys(out) if usable(k)]


def subseq(short, word):
    it = iter(word)
    return all(ch in it for ch in short)


def same_city(irs, have):
    """IRS city vs a graph city, both clean()ed. The IRS cuts names over 13 characters (USPS style abbreviations)."""
    if not irs or not have:
        return False
    if irs == have:
        return True
    a, b = irs.split(), have.split()
    if len(irs) > 13 or len(have) <= 13 or len(a) != len(b):
        return False
    return all(x == y or (x[0] == y[0] and subseq(x, y)) for x, y in zip(a, b))


def graph_eins(g, nonprofits=None):
    """EIN -> nodes carrying it (nonprofits_full.json records, then 'EIN 123456789' in descriptions and external
    ids), the master-file ruling month (YYYYMM) of the JSON's EINs, and the (EIN, node) pairs an organization
    reported itself (load_527's external id "EIN 123456789"; the others were found by name)."""
    out, ruling, filed = defaultdict(set), {}, set()
    if nonprofits:
        with open(nonprofits) as f:
            data = json.load(f)
        for rec in data:
            ein = str(rec.get("ein") or "").strip().zfill(9)
            if rec.get("norm") == "__misses__" or not ein.isdigit() or ein == "000000000":
                continue
            ruling[ein] = str(rec.get("ruling") or "")
            e = g.ids.get(("org", rec["norm"])) or g.org_alias.get(rec["norm"])
            if e:
                out[ein].add(live(g, e))
    for r in g.rows:
        if not r:
            continue
        for s in (r[7], r[6]):
            if s and "EIN" in s:
                for ein in EIN_TEXT.findall(s):
                    out[ein].add(live(g, r[0]))
                    if s is r[6]:
                        filed.add((ein, live(g, r[0])))
    return out, ruling, filed


def money_ties(g, ids, ties_db=None):
    """The nodes among ids that are on either end of an edge of a type in TIES: the edges built so far (in memory
    and flushed to g.db), or those of a built graph (ties_db) when g holds none (a harness graph)."""
    ids = set(ids)
    if not ids:
        return set()
    want = {e: e for e in ids}
    for a, b in g.remap.items():      # merged nodes keep their old id on edges until Graph.finish
        if b in ids:
            want[a] = b
    hit = {want[x] for e in g.edges if e[2] in TIES for x in (e[0], e[1]) if x in want}
    con = sqlite3.connect(f"file:{ties_db}?mode=ro", uri=True) if ties_db else g.db
    keys, types = list(want), list(TIES)
    tq = ",".join("?" * len(types))
    for i in range(0, len(keys), 500):
        chunk = keys[i:i + 500]
        q = ",".join("?" * len(chunk))
        for col in ("src", "dst"):
            for (x,) in con.execute(f"SELECT DISTINCT {col} FROM edges WHERE {col} IN ({q}) AND type IN ({tq})",
                                    chunk + types):
                hit.add(want[x])
    if ties_db:
        con.close()
    return hit


def has_money_edges(g):
    if any(e[2] in TIES for e in g.edges):
        return True
    return g.db.execute(f"SELECT 1 FROM edges WHERE type IN ({','.join('?' * len(TIES))}) LIMIT 1",
                        TIES).fetchone() is not None


def outcome(r, ruling, master_day):
    """What became of one revocation: (end, note tail). end is the day the organization was exempt again (the
    reinstatement date, else the first day of the master file's ruling month), "" when it was exempt again at a
    date not given, None when nothing says it was. r: a row in COLS order."""
    revoked, posted, back, nth, times = r[6], r[7], r[8], r[10], r[11]
    if back:
        return back, f"; reinstated {back}"
    if nth < times:              # revoked again later, so exempt again in between (4 lines in Dec 2026)
        return "", "; exempt again before a later revocation"
    m = ruling.get(r[0])
    if m is None or (master_day and posted > (master_day - LAG).isoformat()):
        return None, ""
    if len(m) == 6 and m.isdigit() and f"{m[:4]}-{m[4:]}" >= revoked[:7]:
        return f"{m[:4]}-{m[4:]}-01", f"; listed as exempt again in the IRS master file (ruling of {m[:4]}-{m[4:]})"
    return "", "; listed as exempt again in the IRS master file (no reinstatement date given)"


def load_revoked(g, path, log=print, nonprofits=None, ties_db=None):
    """Link revoked EINs to graph nodes. nonprofits: nonprofits_full.json (the file given to load_nonprofits);
    ties_db: a built graph.db to read political-money ties from, for a harness graph whose own edge table is empty.
    Returns counts and the links made: [(node, ein, revoked, posted, reinstated, how, end, irs name)]."""
    import pandas as pd
    con = duckdb.connect(path, read_only=True)
    total, ca_total = con.execute("SELECT count(*), count(*) FILTER (WHERE ca) FROM revoked").fetchall()[0]
    eins, json_ruling, filed = graph_eins(g, nonprofits)
    known = set().union(*eins.values()) if eins else set()       # nodes that carry an EIN

    def rows_for(ein_list):
        if not ein_list:
            return []
        con.register("want_df", pd.DataFrame({"ein": sorted(ein_list)}))
        out = con.execute(f"SELECT {COLS} FROM revoked WHERE ein IN (SELECT ein FROM want_df) ORDER BY line").fetchall()
        con.unregister("want_df")
        return out

    stats = Counter()
    placed = defaultdict(set)          # ein -> nodes
    how = {}

    # ---- 1. EIN
    by_ein = rows_for(set(eins))
    for r in by_ein:
        for e in eins[r[0]]:
            nm = g.rows[e - 1][2]
            if not plan_ok(r[5], nm):
                stats["EIN: benefit trust"] += 1
            elif not names_agree(mine := [nm, g.rows[e - 1][3] if g.rows[e - 1][1] == "org" else ""],
                                 [r[1], r[2] or ""]):
                stats["EIN: names disagree"] += 1
            elif r[4] != "CA" and (r[0], e) not in filed and not names_agree(mine, [r[1]]):
                stats["EIN: only an out-of-state DBA agrees"] += 1
            else:
                placed[r[0]].add(e)
                how[r[0]] = "EIN"
    by_ein = [r for r in by_ein if r[0] in placed]

    # ---- 2. name and city (California)
    ca = [(r, keys_of(r[1], r[2]) if plan_ok(r[5], "") else [])
          for r in con.execute(f"SELECT {COLS} FROM revoked WHERE ca ORDER BY line").fetchall()
          if r[0] not in placed and r[0] not in eins]
    owner = {k: None for _, ks in ca for k in ks}     # name key -> the one EIN using it anywhere on the list
    cur = con.cursor()
    cur.execute("SELECT ein, name, dba FROM revoked")
    while True:
        batch = cur.fetchmany(100_000)
        if not batch:
            break
        for ein, nm, dba in batch:
            for k in (org_key(nm), org_key(dba) if dba else None):
                if k in owner:
                    o = owner[k]
                    owner[k] = ein if o is None or o == ein else ""      # "" = used by several EINs
    cur.close()
    tables = {t for (t,) in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
    exempt = defaultdict(set)          # name key -> EINs of California organizations in the master file
    if "master_ca" in tables:
        for ein, nm, sort in con.execute("SELECT ein, name, sort_name FROM master_ca").fetchall():
            for k in (org_key(nm), org_key(sort) if sort else None):
                if k in owner:
                    exempt[k].add(ein)
    else:
        log("  revoked: the stage has no master file (stage_revoked --master): names are not checked for an exempt "
            "namesake")
    wanted = defaultdict(list)         # key -> CA rows
    for r, ks in ca:
        good = [k for k in ks if owner[k] == r[0]]
        stats["CA: names other EINs share"] += bool(ks) and not good
        free = [k for k in good if not exempt[k] - {r[0]}]
        stats["CA: an exempt namesake"] += bool(good) and not free
        for k in free:
            wanted[k].append(r)
    nodes = defaultdict(set)           # key -> org, committee and firm nodes of that name
    for row in g.rows:
        if not row or row[1] not in ORG_KINDS or row[0] in g.remap:
            continue
        k = row[3] if row[1] == "org" else org_key(row[2])
        if k in wanted:
            if PUBLIC_BODY.search(k) or COMPANY.search(re.sub(r"\(.*?\)", " ", row[2] or "")):
                stats["CA: a public body or company node"] += 1
                continue
            nodes[k].add(row[0])
    cands = defaultdict(set)           # ein -> nodes with the name and the city
    cand_keys = defaultdict(set)       # ein -> the name keys those nodes matched
    for k, rs in wanted.items():
        for r in rs:
            c = clean(r[3] or "")
            for e in nodes.get(k, ()):
                if same_city(c, clean(g.rows[e - 1][4] or "")):
                    cands[r[0]].add(e)
                    cand_keys[r[0]].add(k)
    if ties_db is None and cands and not has_money_edges(g):
        log("  revoked: this graph holds no political-money edges (a harness graph?): name-and-city matches are "
            "skipped; pass ties_db=graph.db")
        tied = set()
    else:
        tied = money_ties(g, set().union(*cands.values()) if cands else set(), ties_db)
    near_heads, near_cores, near_flat = defaultdict(set), defaultdict(set), defaultdict(set)
    if cands and "master_ca" in tables:
        cities = {r[3] for rs in wanted.values() for r in rs if r[0] in cands}
        for ein, nm, city in con.execute("SELECT ein, name, city FROM master_ca").fetchall():
            if city not in cities:     # legal names only: a sort name is often just a chapter's town or region
                continue
            toks = org_key(nm).split()
            for n in range(2, len(toks)):
                near_heads[(city, " ".join(toks[:n]))].add(ein)
            if len(core(" ".join(toks))) >= 2:
                near_cores[(city, core(" ".join(toks)))].add(ein)
            near_flat[(city, "".join(toks))].add(ein)

    def near_namesake(ein, city):
        """An exempt organization in the city whose legal name the matched name begins, or that has the same
        core() words (two or more), or the same letters without spaces."""
        for k in cand_keys[ein]:
            for found in (near_heads.get((city, k)), near_cores.get((city, core(k))),
                          near_flat.get((city, k.replace(" ", "")))):
                if found and found - {ein}:
                    return True
        return False

    first_row = {}
    for rs in wanted.values():
        for r in rs:
            first_row.setdefault(r[0], r)
    pick = {}
    for ein, es in cands.items():
        stats["CA: same name and city"] += 1
        if near_namesake(ein, first_row[ein][3]):
            stats["CA: an exempt near-namesake in the city"] += 1
            continue
        es = {e for e in es if e in tied}
        free = {e for e in es if e not in known}
        if not es:
            stats["CA: no money tie"] += 1
        elif not free:
            stats["CA: node has its own EIN"] += 1
        elif len(free) > 1:
            stats["CA: several nodes"] += 1
        else:
            pick[ein] = free.pop()
    claims = Counter(pick.values())
    for ein, e in pick.items():
        if claims[e] > 1:
            stats["CA: node claimed by several EINs"] += 1
        else:
            placed[ein].add(e)
            how[ein] = "name and city"
    by_name = rows_for({ein for ein, h in how.items() if h == "name and city"})

    # ---- what became of each revocation: the list's reinstatement date, else the master file
    ruling, master_day = dict(json_ruling), None
    if nonprofits and json_ruling:
        master_day = date.fromtimestamp(os.path.getmtime(nonprofits))
    if "master" in tables:
        con.register("want_df", pd.DataFrame({"ein": sorted(placed) or [""]}))
        ruling.update({e: m or "" for e, m in con.execute(
            "SELECT ein, ruling FROM master WHERE ein IN (SELECT ein FROM want_df)").fetchall()})
        con.unregister("want_df")
        day = con.execute("SELECT max(modified) FROM master_files").fetchall()[0][0]
        master_day = day.date() if day else master_day

    # ---- edges
    irs = g.entity(IRS[0], IRS[1], IRS_NAME, detail="federal government body", source=S)
    links = []
    for r in by_ein + by_name:
        end, tail = outcome(r, ruling, master_day)
        for e in sorted(placed[r[0]]):
            g.edge(irs, e, "revoked", None, r[6], CATEGORY, f"{NOTE}; posted {r[7]}{tail}; matched by {how[r[0]]}", S,
                   f"irs:revoked:{r[0]}")
            links.append((e, r[0], r[6], r[7], r[8], how[r[0]], end, r[1]))
    con.close()
    hit = {x[0] for x in links}
    n_ein = sum(1 for h in how.values() if h == "EIN")
    n_name = len(pick) - stats["CA: node claimed by several EINs"]
    log(f"  IRS revocations: {total:,} rows ({ca_total:,} California); {len(links):,} revoked links to "
        f"{len(hit):,} nodes; {sum(1 for x in links if x[6] is None):,} of the links show no return to exemption")
    log(f"    by EIN: {n_ein:,} EINs ({len(by_ein):,} revocations) on {len({x[0] for x in links if x[5] == 'EIN'}):,} "
        f"nodes; the graph knows {len(eins):,} EINs; left out: {stats['EIN: names disagree']:,} links whose node "
        f"name shares no word with the IRS name, {stats['EIN: only an out-of-state DBA agrees']:,} that agree "
        f"only with an out-of-state DBA, {stats['EIN: benefit trust']:,} benefit trusts on an employer's node")
    log(f"    by name and city (California): {n_name:,} EINs ({len(by_name):,} revocations); of "
        f"{stats['CA: same name and city']:,} with a same-name node in the same city: {stats['CA: no money tie']:,} "
        f"without a money tie, {stats['CA: node has its own EIN']:,} on a node with its own EIN, "
        f"{stats['CA: several nodes']:,} matching several nodes, {stats['CA: node claimed by several EINs']:,} "
        f"sharing a node, {stats['CA: an exempt near-namesake in the city']:,} with an exempt organization of a "
        f"near name in the city; not tried: {stats['CA: names other EINs share']:,} California EINs whose names "
        f"other EINs share, {stats['CA: an exempt namesake']:,} with an exempt namesake in the master file, "
        f"{stats['CA: a public body or company node']:,} public-body or company nodes")
    return {"rows": total, "ca_rows": ca_total, "links": links, "stats": stats, "irs": irs, "ein_eins": n_ein,
            "name_eins": n_name}


# ---------------------------------------------------------------- leads (--check)
MOVED = ("gave", "paid", "ie_support", "ie_oppose", "behested")   # money the organization gave or spent
NOT_POLITICAL = ("irs990",)      # 990 contractor payments and grants: not political money
PHRASE = {("gave", 0): ("gave", "contribution", "contributions", "to"),
          ("paid", 0): ("paid", "payment", "payments", "to"),
          ("ie_support", 0): ("spent", "independent expenditure to support", "independent expenditures to support",
                              "for"),
          ("ie_oppose", 0): ("spent", "independent expenditure to oppose", "independent expenditures to oppose",
                             "against"),
          ("behested", 0): ("paid", "behested payment", "behested payments", "to"),
          ("gave", 1): ("received", "contribution", "contributions", "from"),
          ("behested", 1): ("received", "behested payment", "behested payments", "from"),
          ("paid", 1): ("received", "campaign donation", "campaign donations", "from")}


def usd(x):
    return f"${x:,.0f}"


def leads(graph_db, links, top=10, log=print):
    """Organizations with a revoked link that moved political money while their exemption was revoked: after a
    revocation date and before the organization was exempt again (outcome()). Revocations it was exempt again
    from at a date not given are not counted. Political money: the organization gave, paid, spent independently
    or made behested payments (gave, paid, ie_support, ie_oppose, behested edges out of it), or received gifts
    (gave and behested edges into it, and campaign payments coded CVC, civic donations). Not counted: 990
    contractor payments and grants (source irs990), edges without a date. Chambers of commerce and the Bollinger
    lobbying firm are left out, as organizations and as the other side (patterns_awards.LEAVE_OUT); lines that
    name Anthropic are labeled. Returns [(amount, edges, text, node, items)], largest first; items are
    (amount, date, type, inbound, other node, filing id, revocation) for each edge counted."""
    from .patterns_awards import LEAVE_OUT, LEAVE_OUT_IDS
    win = defaultdict(list)            # node -> [(revoked, end, posted, ein, how, irs name)]
    unknown = set()
    for e, ein, rv, posted, back, how, end, irs_name in links:
        if end == "":
            unknown.add(e)
        else:
            win[e].append((rv, end, posted, ein, how, irs_name))
    con = sqlite3.connect(f"file:{graph_db}?mode=ro", uri=True)
    ids = sorted(win)
    edges = []
    mq, nq = ",".join("?" * len(MOVED)), ",".join("?" * len(NOT_POLITICAL))
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        q = ",".join("?" * len(chunk))
        edges += [(s, d, t, a, dt, f, 0) for s, d, t, a, dt, f in con.execute(
            f"""SELECT src, dst, type, amount, date, filing_id FROM edges WHERE src IN ({q}) AND type IN ({mq})
                AND source NOT IN ({nq})""", chunk + list(MOVED) + list(NOT_POLITICAL))]
        edges += [(d, s, t, a, dt, f, 1) for s, d, t, a, dt, f in con.execute(
            f"""SELECT src, dst, type, amount, date, filing_id FROM edges WHERE dst IN ({q}) AND source NOT IN ({nq})
                AND (type IN ('gave', 'behested') OR (type = 'paid' AND category = 'CVC'))""",
            chunk + list(NOT_POLITICAL))]
    info = {}
    need = sorted({x[1] for x in edges} | set(ids) | unknown)
    for i in range(0, len(need), 500):
        chunk = need[i:i + 500]
        for eid, name, city, ext in con.execute(
                f"SELECT id, name, city, ext_id FROM entities WHERE id IN ({','.join('?' * len(chunk))})", chunk):
            info[eid] = (name or "", city or "", ext or "")
    con.close()

    def left_out(e):
        nm, _, ext = info.get(e, ("", "", ""))
        return bool(LEAVE_OUT.search(nm.upper())) or ext in LEAVE_OUT_IDS

    per = defaultdict(list)
    undated = 0
    for node, other, t, amt, dt, fid, inbound in edges:
        if not dt:
            undated += 1
            continue
        w = [x for x in win[node] if dt > x[0] and (x[1] is None or dt < x[1])]
        if w and not left_out(other):
            per[node].append((amt or 0.0, dt, t, inbound, other, fid, min(w, key=lambda x: x[0])))
    out = {e: v for e, v in per.items() if not left_out(e)}
    rows, returned = [], 0
    for e, v in out.items():
        rv, end, posted, ein, how, irs_name = min((x[6] for x in v), key=lambda x: x[0])
        groups = defaultdict(list)
        for x in v:
            groups[(x[2], x[3])].append(x)
        groups = {k: xs for k, xs in groups.items() if sum(x[0] for x in xs) > 0}   # returned in full: no lead
        if not groups:
            returned += 1
            continue
        v = [x for xs in groups.values() for x in xs]
        parts = []
        for (t, inbound), xs in sorted(groups.items(), key=lambda kv: -sum(x[0] for x in kv[1])):
            verb, one, many, prep = PHRASE[(t, inbound)]
            big = max(xs, key=lambda x: (x[0], x[1]))
            if len(xs) == 1:
                parts.append(f"{verb} {usd(xs[0][0])} in one {one} {prep} {info[big[4]][0]} ({xs[0][1]})")
            else:
                parts.append(f"{verb} {usd(sum(x[0] for x in xs))} in {len(xs):,} {many}, "
                             f"{min(x[1] for x in xs)} to {max(x[1] for x in xs)} (largest {usd(big[0])} {prep} "
                             f"{info[big[4]][0]}, {big[1]})")
        nm, city, _ = info[e]
        names = " ".join([nm, irs_name] + [info[x[4]][0] for x in v])
        lab = "[Anthropic] " if re.search(r"\banthropic\b", names, re.I) else ""
        irs = "" if org_key(irs_name) == org_key(nm) else f", IRS name {irs_name}"
        state = f"until {end}" if end else "not reinstated"
        rows.append((sum(x[0] for x in v), len(v),
                     f"{lab}{nm} ({city.title() or 'no city'}; EIN {ein}{irs}; matched by {how}): exemption "
                     f"revoked {rv} (posted {posted}), {state}; while revoked it " + "; ".join(parts), e, v))
    rows.sort(key=lambda r: (-r[0], -r[1]))
    log(f"leads: {len(set(win) | unknown):,} organizations have a revoked link; {len(rows):,} moved political money "
        f"while revoked ({usd(sum(r[0] for r in rows))} in {sum(r[1] for r in rows):,} edges); "
        f"{len(per) - len(out):,} more left out by project rule, {returned:,} whose money was returned; "
        f"{len(unknown - set(win)):,} organizations only have "
        f"revocations they were exempt again from at a date not given; {undated:,} edges without a date")
    for i, r in enumerate(rows[:top], 1):
        log(f"  {i:>2}. {r[2]}")
    return rows


def main(argv=None):
    a = list(argv or sys.argv[1:])

    def opt(flag, default=None):
        if flag in a:
            i = a.index(flag)
            v = a[i + 1]
            del a[i:i + 2]
            return v
        return default

    graph = opt("--check")
    nonprofits = opt("--nonprofits")
    top = int(opt("--top", "10"))
    if not graph or len(a) != 1:
        raise SystemExit(__doc__)
    if nonprofits is None:
        guess = os.path.join(os.path.dirname(os.path.abspath(graph)), "nonprofits_full.json")
        nonprofits = guess if os.path.exists(guess) else None
    import shutil
    import tempfile
    import time
    from .harness import graph_from
    t0 = time.time()
    tmp = tempfile.mkdtemp(prefix="revoked_check")
    try:
        g = graph_from(graph, scratch=os.path.join(tmp, "scratch.db"))
        print(f"harness graph: {sum(1 for r in g.rows if r):,} entities ({time.time() - t0:.0f}s); "
              f"nonprofits: {nonprofits or 'none'}")
        st = load_revoked(g, a[0], nonprofits=nonprofits, ties_db=graph)
        print(f"loaded in {time.time() - t0:.0f}s")
        ed = [e for e in g.edges if e[2] == "revoked"]
        shown = []
        for want in ("EIN", "name and city", "not reinstated"):
            for e, x in zip(ed, st["links"]):
                if (x[5] == want or (want == "not reinstated" and x[6] is None)) and e not in shown:
                    shown.append(e)
                    break
        for e in shown:
            print(f"  {g.name_of(e[0])} -> {g.name_of(e[1])} [{g.kind_of(e[1])} {e[1]}]: {e[2:9]}")
        leads(graph, st["links"], top)
        g.db.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
