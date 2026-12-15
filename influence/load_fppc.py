"""FPPC enforcement fines (stage with influence.stage_fppc): a 'fined' edge from the FPPC to each respondent.

    python -m influence.load_fppc fppc.duckdb --check graph.db     # match rates against an existing graph

Edges (source "fppc:enforcement"), one per respondent and case:
  fined   FPPC -> respondent   src = the Fair Political Practices Commission, the Open FI$Cal department node
                               ('agency', 'ca:8620', made here if load_fiscal did not run)
          amount    the case's total administrative penalty, on the main respondent's edge only (the first one
                    named in the title, usually the committee); co-respondents' edges carry None and say so in the
                    note, so adding up a case's edges never counts a fine twice
          date      the month of the Commission meeting that approved it ('YYYY-MM-01', from the document's folder
                    or the 'Date Submitted to Commission' line); None when only the year is known (the note has it)
          category  'FPPC fine'
          note      'FPPC No. 22/195: 3 counts: Failure to Timely Disclose Subvendor Payments; ... (Gov. Code 84303)'
                    plus the respondent's role and, for co-respondents, where the total is booked
          filing_id the PDF's https address on www.fppc.ca.gov

Matching (a wrong merge is worse than a missed one; every match is a lead, not proof):
  committees   the CAL-ACCESS id the document prints next to the name ('(ID# 1384474)'); else the name through
               the org aliases (Graph.org: committee names, with 'MA FOR STATE TREASURER 2018; FIONA' style names
               turned around by org_key); else the committee entities' own names, when exactly one committee has
               the name. Anything else goes through Graph.org like a business, except names that only say which
               measure they back ('Yes on Measure B'), which get a node of their own ('fppc|...').
  candidates and officials   by exact full name (case, punctuation, middle initials and Jr/Sr ignored; 'Last,
               First' turned around), only when exactly one candidate or official entity has that name and the
               title does not name the person as a treasurer; or the candidate who controls a committee in the
               same case (first name nicknames allowed there).
  businesses   Graph.org.
  other people (treasurers, donors)   the officer (Form 410) of a committee in the same case with the same name,
               when exactly one is; else a person node of their own, norm 'fppc|<NAME>'. A bare name is never
               merged into a city-keyed person node.

Place it after load_fiscal (the FPPC node), load_f410 (officers) and merge_people (one node per politician), i.e. just
before g.finish(). In a harness graph (influence.harness.graph_from) there are no edges, so pass graph=<graph.db> to
read the officer and control links from that file; without it treasurers and candidates match by name only.
"""
import re
import sys
from collections import Counter, defaultdict

import duckdb

from .normalize import clean, first_name, org_key

S = "fppc:enforcement"
FPPC = ("agency", "ca:8620", "Fair Political Practices Comm")
CATEGORY = "FPPC fine"
TITLE_WORDS = re.compile(r"^(?:THE )?(?:HON|HONORABLE|SENATOR|SEN|ASSEMBLYMEMBER|ASSEMBLY MEMBER|ASSEMBLYMAN|"
                         r"ASSEMBLYWOMAN|MR|MRS|MS|DR|SUPERVISOR|MAYOR|VICE MAYOR|COUNCILMEMBER|COUNCIL MEMBER|"
                         r"COUNCILMAN|COUNCILWOMAN|COMMISSIONER|TRUSTEE|DIRECTOR|JUDGE|SHERIFF)\s+")
SUFFIXES = {"JR", "SR", "II", "III", "IV", "ESQ", "MD", "PHD", "CPA", "DDS"}
GENERIC = re.compile(r"^(?:(?:YES|NO) ON (?:MEASURE |PROP |PROPOSITION )?[A-Z0-9]{1,4}(?: \d{4})?|"
                     r"(?:COMMITTEE|COMMITTEE TO ELECT|FRIENDS|CITIZENS|PAC))$")


def full_key(name):
    """Exact full name for matching people: 'Hinze, Fiona' and 'FIONA HINZE' -> 'FIONA HINZE';
    'Douglas R. Boyd, Sr.' -> 'DOUGLAS BOYD'. Middle initials and suffixes are dropped, nothing else."""
    s = (name or "").strip()
    s = re.sub(r'["“”][^"“”]{1,25}["“”]', " ", s)        # John "Jack" Hickey
    s = re.sub(r"\(.*?\)", " ", s)
    s = re.sub(r",\s*(?:Jr|Sr|II|III|IV|Esq|M\.?D|Ph\.?D|CPA)\.?\s*$", "", s, flags=re.I)
    if s.count(",") == 1:                                                     # 'Hinze, Fiona'
        last, first = s.split(",")
        s = f"{first} {last}"
    toks = TITLE_WORDS.sub("", clean(s) + " ").split()
    toks = [t for t in toks if t not in SUFFIXES]
    if len(toks) > 2:
        toks = [toks[0]] + [t for t in toks[1:-1] if len(t) > 1] + [toks[-1]]
    return " ".join(toks) if len(toks) >= 2 else ""


def first_last(name):
    """(first name with nicknames spelled out, last name), for matching within a case's own committees."""
    k = full_key(name).split()
    return (first_name(k[0]), k[-1]) if len(k) >= 2 else (None, None)


def _live(g, e):
    while e in g.remap:
        e = g.remap[e]
    return e


def pairs(g, type_, graph=None):
    """(src, dst) of every link of one type: from g, or from an existing graph.db when g is a harness graph."""
    if graph:
        import sqlite3
        con = sqlite3.connect(f"file:{graph}?mode=ro", uri=True)
        out = con.execute("SELECT src, dst FROM links WHERE type = ?", (type_,)).fetchall()
        con.close()
        return out
    return g.edges_of(type_)


class Index:
    """Candidates, officials and committees of the graph, keyed the ways FPPC titles name them."""

    def __init__(self, g, graph=None):
        self.people = defaultdict(set)       # full_key -> candidate/official ids
        self.cmte = defaultdict(set)         # org_key -> committee ids
        self.firsts = Counter()              # first names of the graph's people (LAST|FIRST|CITY keys)
        self.lasts = Counter()               # last words of their last names
        for r in g.rows:
            if not r or r[0] in g.remap:
                continue
            if r[1] in ("candidate", "official"):
                k = full_key(r[2])
                if k:
                    self.people[k].add(r[0])
            elif r[1] == "committee":
                for k in committee_keys(r[2]):
                    self.cmte[k].add(r[0])
            elif r[1] == "person":
                parts = (r[3] or "").split("|")
                if len(parts) == 3 and parts[1]:
                    self.firsts[parts[1]] += 1
                    self.lasts[parts[0].rsplit(" ", 1)[-1]] += 1
        self.controls = defaultdict(set)     # committee -> candidates that control it
        for s, d in pairs(g, "controls", graph):
            self.controls[d].add(s)
        self.officers = defaultdict(set)     # committee -> officer people (Form 410)
        for s, d in pairs(g, "officer", graph):
            self.officers[d].add(s)
        self.has_links = bool(self.controls or self.officers)


def committee_keys(name):
    """org_key of a committee entity's name, and of 'GRAY FOR ASSEMBLY 2012, ADAM' turned around like the
    'LAST; FIRST' names org_key already handles."""
    keys = [org_key(name)]
    m = re.fullmatch(r"\s*(.+?\b(?:19|20)\d\d)\s*,\s*([A-Za-z][A-Za-z .'\-]{1,30})\s*", name or "")
    if m and len(m.group(2).split()) <= 3:
        keys.append(org_key(f"{m.group(2)} {m.group(1)}"))
    return [k for k in dict.fromkeys(keys) if k]


def committee_variants(name):
    """The name as titled, without a sponsor or an aka tail, without an id: tried in that order."""
    out = [name]
    for pat in (r",?\s+(?:Sponsored|sponsored|(?:Primarily\s+|Major\s+)?[Ff]unded)(?:\s+and\s+Major\s+Funding)?\s+by\b.*$", r",?\s+(?:a\.?k\.?a\.?|aka|d\.?b\.?a\.?|dba|f\.?k\.?a\.?)\b.*$",
                r"\s*\((?:ID|I\.D\.)[^)]*\)", r",\s*(?:Yes|No) on\b.*$"):
        v = re.sub(pat, "", name).strip(" ,")
        if v and v not in out:
            out.append(v)
    return out


def match_committee(g, idx, name, cid):
    """(entity, how) for a committee respondent, or (None, None)."""
    if cid:
        for c in (cid, cid.lstrip("0")):
            e = g.ids.get(("committee", c))
            if e:
                return _live(g, e), "committee id in the document"
    for v in committee_variants(name):
        k = org_key(v)
        if not k:
            continue
        e = g.org_alias.get(k)
        if e and g.kind_of(_live(g, e)) == "committee":
            return _live(g, e), "committee name (org alias)"
        hits = {_live(g, x) for x in idx.cmte.get(k, ())}
        if len(hits) > 1:      # a state committee and a federal or city one of the same name: the CAL-ACCESS one
            state = {x for x in hits if re.fullmatch(r"\d+", g.rows[x - 1][3] or "")}
            hits = state if len(state) == 1 else hits
        if len(hits) == 1:
            return hits.pop(), "committee name"
    return None, None


def match_person(g, idx, name, case_cmtes, role=None):
    """(entity, how) for a person respondent, or (None, None) when only a node of their own will do. Someone
    named as a committee's treasurer is matched only through that committee, never by name alone."""
    fl = first_last(name)
    if fl[1]:
        # the candidate who controls a committee in the same case
        cands = {_live(g, c) for cm in case_cmtes for c in idx.controls.get(cm, ())
                 if g.kind_of(_live(g, c)) in ("candidate", "official") and first_last(g.name_of(_live(g, c))) == fl}
        if len(cands) == 1:
            return cands.pop(), "candidate controlling a committee in the case"
        # the treasurer or officer of a committee in the same case
        offs = {_live(g, p) for cm in case_cmtes for p in idx.officers.get(cm, ())
                if first_last(g.name_of(_live(g, p))) == fl}
        if len(offs) == 1:
            return offs.pop(), "officer of a committee in the case"
    if role and re.search(r"treasurer", role, re.I):
        return None, None
    k = full_key(name)
    hits = {_live(g, e) for e in idx.people.get(k, ())} if k else set()
    if len(hits) == 1:
        e = hits.pop()
        return e, f"{g.kind_of(e)} with that exact name"
    return None, None


def looks_like_org(g, idx, name):
    """A respondent guessed to be a person whose name is an organization in the graph, whose first word is rarely
    a first name and whose last word is rarely a last name ('Mountain Recreation', 'LAFC StadiumCo'): treat it as
    an organization. 'Daralyn Reed' stays a person even though a 'Daralyn Reed Company' exists."""
    k = org_key(name)
    known = ("org", k) in g.ids or (g.org_alias.get(k) and g.kind_of(_live(g, g.org_alias[k])) != "person")
    toks = full_key(name).split()
    return bool(known) and len(toks) >= 2 and idx.firsts[toks[0]] < 25 and idx.lasts[toks[-1]] < 5


def fmt_money(x):
    return f"${x:,.0f}" if x is not None and abs(x - round(x)) < 0.005 else (f"${x:,.2f}" if x is not None else "")


def load_fppc(g, path, log=print, graph=None):
    """Add the 'fined' edges; returns Counter of how respondents were matched. See the module docstring."""
    con = duckdb.connect(path, read_only=True)
    fppc = g.entity(*FPPC, None, "CA", ext_id="8620",
                    detail="California state department (General Government)", source=S)
    idx = Index(g, graph)
    if not idx.has_links:
        log("  fppc: no committee officer or control links in this graph (a harness graph?): treasurers and "
            "candidates match by name only; pass graph=<graph.db> to use that file's links")
    first_new = len(g.rows) + 1
    resp = defaultdict(list)
    for case_no, seq, name, role, kind, cid in con.execute(
            "SELECT case_no, seq, name, role, kind, committee_id FROM respondents ORDER BY case_no, seq").fetchall():
        resp[case_no].append((seq, name, role, kind, cid))
    cases = con.execute("""SELECT case_no, case_nos, kind, doc_type, url, year, CAST(date AS VARCHAR), penalty, summary,
                                  position, status FROM cases ORDER BY case_no""").fetchall()
    how = Counter()
    landed = Counter()                 # where respondents landed: existing committee, candidate ... or new node
    by_kind = defaultdict(Counter)
    n_cases = n_pen = n_edges = 0
    total = 0.0
    letters = 0
    for case_no, case_nos, ckind, dtype, url, year, date, penalty, summary, position, status in cases:
        if ckind != "fine":
            letters += 1
            continue
        people = resp.get(case_no, [])
        if not people:
            how["case without a respondent name"] += 1
            continue
        n_cases += 1
        # committees first, so people can be matched through their committee
        ents = {}
        case_cmtes = set()
        for seq, name, _role, kind, cid in people:
            if kind == "committee":
                e, h = match_committee(g, idx, name, cid)
                if e:
                    ents[seq] = (e, h, kind)
                    case_cmtes.add(e)
        for seq, name, role, kind, _cid in people:
            if seq in ents:
                continue
            if kind == "person" and looks_like_org(g, idx, name):
                kind = "business"      # 'Mountain Recreation': an organization of that name, not a first name
            if kind == "person":
                e, h = match_person(g, idx, name, case_cmtes, role)
                if not e:
                    key = "fppc|" + clean(TITLE_WORDS.sub("", clean(name) + " "))
                    existed = ("person", key) in g.ids
                    e = g.entity("person", key, name, None, None,
                                 detail="respondent in an FPPC enforcement case", source=S)
                    h = "own node (an earlier FPPC case)" if existed else "own node"
            else:
                core = re.sub(r",?\s+(?:Sponsored|sponsored|(?:Primarily\s+|Major\s+)?[Ff]unded)(?:\s+and\s+Major\s+Funding)?"
                              r"\s+by\b.*$|,?\s+(?:a\.?k\.?a\.?|aka|d\.?b\.?a\.?|dba|"
                              r"f\.?k\.?a\.?)\s.*$", "", name).strip(" ,") or name
                k = org_key(core)
                if kind == "committee" and (GENERIC.match(k) or len(k) < 4):
                    e = g.entity("org", "fppc|" + k, core, None, None,
                                 detail="committee named in an FPPC enforcement case", source=S)
                    h = "own node (generic committee name)"
                else:
                    known = next((v for v in committee_variants(name) if org_key(v) and (
                        g.org_alias.get(org_key(v)) or ("org", org_key(v)) in g.ids)), None)
                    e = g.org(known or core, None, None, S)
                    h = ("org name (existing node)" if known else "org name (new node)") if e else None
            if e:
                ents[seq] = (_live(g, e), h, kind)
        main = min(ents) if ents else None
        cnos = case_nos or re.sub(r"\s*\(\d+\)$", "", case_no)
        label = (f"FPPC No{'s' if ',' in cnos else ''}. {cnos}" if not cnos.startswith("no number")
                 else "FPPC case (no number on the document)")
        if not date and year:
            label += f" ({year})"
        if dtype in ("default", "decision"):
            label += f", {'default decision' if dtype == 'default' else 'decision'}"
        body = summary or ""
        if penalty is None:
            body = (body + "; " if body else "") + {
                "pdf pending": "penalty not read yet (the document is still to be fetched)",
                "pdf missing": "penalty unknown (the document is gone from the FPPC site)",
                "garbled text": "penalty unreadable (the PDF's text layer is garbled)",
                "no text": "penalty unreadable (a scanned PDF with no text layer)"}.get(
                    status, "penalty not read from the document")
        if position:
            body = f"{body}; {position}" if body else position
        if penalty is not None:
            n_pen += 1
            total += penalty
        main_name = next((nm for s, nm, *_ in people if s == main), None)
        others = len(ents) - 1
        for seq, _name, role, _kind, _cid in people:
            if seq not in ents:
                how["not resolved"] += 1
                continue
            e, h, kind = ents[seq]
            how[h] += 1
            by_kind[kind][h] += 1
            if e >= first_new:
                landed["new " + g.kind_of(e)] += 1
            elif (g.rows[e - 1][3] or "").startswith("fppc|"):
                landed["fppc node of an earlier load"] += 1
            else:
                landed["existing " + g.kind_of(e)] += 1
            amt = penalty if seq == main else None
            extra = []
            if role:
                extra.append(f"named as {role.lower()}")
            if seq == main and others > 0 and penalty is not None:
                extra.append(f"total penalty for all {others + 1} respondents")
            elif seq != main and penalty is not None:
                extra.append(f"co-respondent; the {fmt_money(penalty)} total is on the edge to {main_name}")
            elif seq != main:
                extra.append(f"co-respondent with {main_name}")
            note = f"{label}: {body}" if body else label
            if extra:
                note += " (" + "; ".join(extra) + ")"
            if len(note) > 400:
                note = note[:397].rsplit(" ", 1)[0] + "..."
            g.edge(fppc, e, "fined", amt, date, CATEGORY, note, S, url)
            n_edges += 1
    con.close()
    new = len(g.rows) + 1 - first_new
    log(f"  FPPC fines: {n_cases:,} cases, {n_pen:,} with a penalty (${total:,.0f}), {n_edges:,} 'fined' edges; "
        f"{new:,} new entities" + (f"; {letters:,} no-fine letters left out" if letters else ""))
    log("    respondents landed on: " + ", ".join(f"{k} {n:,}" for k, n in landed.most_common()))
    for k in ("committee", "person", "business"):
        c = by_kind.get(k)
        if c:
            log(f"    named as {k:<10} " + ", ".join(f"{h}: {n:,}" for h, n in c.most_common()))
    return how


def check(fppc_path, graph_path, log=print):
    """Run the loader against an existing graph.db (nothing is written to it) and report how respondents matched."""
    import os
    from .harness import graph_from
    scratch = f"/tmp/fppc_check_{os.getpid()}.db"
    g = graph_from(graph_path, scratch=scratch)
    try:
        how = load_fppc(g, fppc_path, log=log, graph=graph_path)
        log("respondents by how they were matched:")
        for h, n in how.most_common():
            log(f"  {h:<48} {n:>6,}")
        new = g.new_entities()
        log(f"new entities: {len(new):,} ({dict(Counter(r[1] for r in new))})")
        fined = [e for e in g.edges if e[2] == "fined"]
        top = sorted((e for e in fined if e[3]), key=lambda e: -e[3])[:10]
        log("largest penalties:")
        for e in top:
            log(f"  {fmt_money(e[3]):>12}  {g.name_of(e[1])} [{g.kind_of(e[1])}]  {e[4] or ''}  {e[6][:110]}")
    finally:
        for p in (scratch, scratch + "-journal"):
            if os.path.exists(p):
                os.remove(p)
    return g


if __name__ == "__main__":
    a = sys.argv[1:]
    if "--check" in a and len(a) >= 3:
        check(a[0], a[a.index("--check") + 1])
    else:
        raise SystemExit(__doc__)
