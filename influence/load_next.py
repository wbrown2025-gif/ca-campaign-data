"""Loader for the official sources added late on December 25, 2026. Each influence.stage_<name> writes one table `ties` in
one shape (see the README), so one loader reads them all.

Edges
  owns            person or company -> facility or cardroom    Medicare ownership files; Gambling Control Commission
  facility_role   company -> facility                         manager, lender or other party in the Medicare files
  employs         facility or firm -> person                  its officers, executives and in-house placement agents
  credited        state -> company or developer               state tax credits (film, California Competes, housing): a ceiling
  housing_credit  state -> developer, owner or partner        federal housing credit PER YEAR for ten years. Rows without an
                                                              amount name the other parties to a project.
  taken_back      state -> company                            credit or grant later taken back
  fund_fees       CalPERS -> fund manager                     fees and costs, and carried interest, by category
  utility_paid    utility -> payee                            law firms, dues and gifts in the yearly General Order 77-M reports
  hired           foreign principal -> US firm (FARA); fund manager -> placement agent
  city_paid, contracted, awarded   as elsewhere (San Mateo County, City of Sacramento, tribes, schools)

People in these files have no home city, so each is a separate record under the source's own number (or place) and is never
merged with a namesake by name alone. link_owners() adds `same_person` for a donor of the same rare name.
"""
import os
import re
from bisect import bisect_left
from collections import Counter, defaultdict

import duckdb

from .load_public import dollars, live
from .normalize import clean, first_name, org_key, person_key

FILES = ("health", "contractors", "counties", "credits", "pensions", "utilities")
iso = lambda d: str(d)[:10] if d else None
KNOWN_MIN, NEW_MIN = 10_000, 50_000        # county and city vendors: already in the map, or new to it
# government body in the file -> how the map already names it
BODIES = {
    "California Tax Credit Allocation Committee": r"^(CA(LIFORNIA)? )?TAX CREDIT ALLOCATION COMMI",
    "California Gambling Control Commission": r"^(CA(LIFORNIA)? )?GAMBLING CONTROL COMMISSION$",
    "California Film Commission": r"^CALIFORNIA FILM COMMISSION$",
    "Office of Public School Construction": r"^OFFICE (OF )?PUBLIC SCHOOL CONSTRUCTION$",
    "Governor’s Office of Business and Economic Development (GO-Biz)":
        r"^(GOVERNOR'?S? ?S? )?OFFICE (OF )?BUSINESS (AND )?ECONOMIC DEV|^GO BIZ$",
}
ORG_BODIES = {"CalPERS": "CalPERS", "City of Sacramento": "City of Sacramento"}
TRADE = re.compile(r"^(?:Hospital|Nursing home|Hospice|Home health agency) ([^;]{4,}?)(?:;|$)")


def note_of(note, extra):
    return "; ".join(x for x in (extra, note) if x)[:120] or None


class Names:
    """Finds the node for a name in these files."""

    def __init__(self, g):
        self.g = g
        self.agencies = [(r[0], clean(r[2])) for r in g.rows if r and r[1] == "agency" and r[0] not in g.remap]
        self.bodies, self.known = {}, sorted(k for kind, k in g.ids if kind == "org" and len(k) >= 18)

    def body(self, name, source):
        if name not in self.bodies:
            pat = BODIES.get(name)
            hit = next((e for e, n in self.agencies if pat and re.search(pat, n)), None)
            self.bodies[name] = hit or (self.g.org(ORG_BODIES.get(name, name), None, "CA", source) if not pat
                                        else self.g.entity("agency", clean(name), name, None, "CA", source=source))
        return live(self.g, self.bodies[name])

    def find(self, name):
        k = org_key(name or "")
        e = k and (self.g.org_alias.get(k) or self.g.ids.get(("org", k)))
        return e and live(self.g, e)

    def longer(self, name):
        """The one known organization whose name starts with a name the source cut at 30 characters."""
        k = org_key(name or "")
        if len(name.strip()) < 30 or len(k) < 18 or self.find(name):
            return None
        i = bisect_left(self.known, k)
        near = [x for x in self.known[i:i + 2] if x.startswith(k)]
        return live(self.g, self.g.ids[("org", near[0])]) if len(near) == 1 else None

    def person(self, last, first, mark, source):
        """A person known only within one source: `mark` (its own number, or the place) stands where the city goes."""
        k = person_key(last, first, mark)
        if k.startswith("|") or "||" in k:
            return None
        return self.g.entity("person", k, f"{first} {last}".strip(), source=source)


def rows_of(path):
    con = duckdb.connect(path, read_only=True)
    cur = con.execute("""SELECT src, src_kind, src_first, src_city, src_state, src_id, dst, dst_kind, dst_first, dst_city, dst_state, dst_id,
                                type, amount, date, category, note, filing, url, n FROM ties""")
    cols = [d[0] for d in cur.description]
    while batch := cur.fetchmany(20_000):
        for r in batch:
            yield dict(zip(cols, r))
    con.close()


def load_health(g, N, path, out):
    S = "cms:owners"
    trades = {}
    for r in rows_of(path):
        fara = (r["filing"] or "").startswith("fara:")
        src = "fara" if fara else S

        def node(side):
            nm, first, kind, i = r[side], r[side + "_first"], r[side + "_kind"], r[side + "_id"]
            if fara and (m := re.fullmatch(r"([A-Z]{2,6}) \((.{6,})\)", nm or "")):      # Kenya's "NASA (National Super Alliance)"
                nm = f"{m[2]} ({m[1]})"
            if kind == "person":
                return N.person(nm, first or "", i or r["filing"], src)
            return g.org(nm, r[side + "_city"], r[side + "_state"], src)
        a, b = node("src"), node("dst")
        note, cat, ty = r["note"], r["category"], r["type"]
        filing = r["filing"] if fara else "cms:" + (r["filing"] or "")
        if ty == "officer":
            a, b, ty, note, cat = b, a, "employs", note_of(note, cat), "Medicare filing: officer or manager"
        elif ty in ("manages", "lien", "disclosed"):
            ty = "facility_role"
        g.edge(a, b, ty, None, iso(r["date"]), cat, note, src, filing, r["n"] or 1)
        out[f"{src} {ty}"] += 1
        m = TRADE.match(r["note"] or "") if not fara and r["dst_kind"] == "org" else None
        if m:
            trades[(g.org(r["dst"], None, None, S), m[1])] = filing
    for (legal, trade), filing in trades.items():
        t = N.find(trade)
        if t and live(g, legal) != t:
            g.edge(live(g, legal), t, "family", None, None, "trade name", "the company's license or Medicare trade name", S, filing)
            out["facilities tied to their trade name"] += 1


def load_contractors(g, N, path, out):
    S = "ctcac"
    kinds = {"tax_credit_fed": "housing_credit", "tax_credit_project": "housing_credit", "tax_credit_state": "credited"}
    for r in rows_of(path):
        a = N.body(r["src"], S)
        b = (N.person(r["dst"], r["dst_first"] or "", "HOUSING DEVELOPER", S) if r["dst_kind"] == "person"
             else g.org(r["dst"], r["dst_city"], r["dst_state"], S))
        cat = "State housing credit" if r["type"] == "tax_credit_state" else f"Housing credit: {r['category']}"
        g.edge(a, b, kinds[r["type"]], r["amount"], iso(r["date"]), cat, r["note"], S, "ctcac:" + (r["filing"] or ""), r["n"] or 1)
        out[kinds[r["type"]]] += 1


def load_counties(g, N, path, out):
    S = "county:open-data"
    rows = list(rows_of(path))
    total = defaultdict(float)
    who = lambda r: (r["dst_kind"], org_key(r["dst"]) if r["dst_kind"] == "org" else person_key(r["dst"], r["dst_first"] or "", ""))
    for r in rows:
        if r["type"] in ("city_paid", "contracted"):
            total[(r["category"], who(r))] += max(r["amount"] or 0, 0)
    hub = N.body("San Mateo County", S)
    depts = {}
    for r in rows:
        ty, filing = r["type"], r["filing"]
        if ty == "owns":
            node = lambda s: (N.person(r[s], r[s + "_first"] or "", "CARDROOM", "cgcc") if r[s + "_kind"] == "person"
                              else g.org(r[s], r[s + "_city"], r[s + "_state"], "cgcc"))
            g.edge(node("src"), node("dst"), ty, None, iso(r["date"]), r["category"], r["note"], "cgcc", "cgcc:owners", r["n"] or 1)
            out["cardroom owners"] += 1
            continue
        if ty == "awarded":
            g.edge(N.body(r["src"], "cgcc"), g.org(r["dst"], None, "CA", "cgcc"), ty, r["amount"], iso(r["date"]), r["category"],
                   r["note"], "cgcc", r["url"], r["n"] or 1)
            out["tribal revenue sharing"] += 1
            continue
        place = "SAN MATEO COUNTY" if ty == "city_paid" else "SACRAMENTO CITY"
        if r["dst_kind"] == "person":
            e = N.person(r["dst"], r["dst_first"] or "", place + " VENDOR", S) if total[(r["category"], who(r))] >= KNOWN_MIN else None
        else:
            known = N.find(r["dst"]) or (N.longer(r["dst"]) if ty == "city_paid" else None)
            enough = total[(r["category"], who(r))] >= (KNOWN_MIN if known else NEW_MIN)
            e = (known or g.org(r["dst"], None, None, S)) if enough else None
        if not e:
            out["small vendors left out"] += 1
            continue
        if ty == "city_paid":
            if r["src"] not in depts:
                depts[r["src"]] = g.entity("agency", "smc:" + clean(r["src"]), r["src"], None, "CA", detail="San Mateo County department", source=S)
                g.edge(hub, depts[r["src"]], "family", note="county department", source=S)
            a, cat = depts[r["src"]], "San Mateo County"
        else:
            a, cat = N.body(r["src"], S), "City of Sacramento contract"
        g.edge(a, e, ty, r["amount"], iso(r["date"]), cat, r["note"], S, "smc" if ty == "city_paid" else "sacramento", r["n"] or 1)
        out["San Mateo payments" if ty == "city_paid" else "Sacramento contracts"] += 1


def load_credits(g, N, path, out):
    S = "state:credits"
    for r in rows_of(path):
        filing = r["url"] if (r["url"] or "").lower().endswith(".pdf") else (r["filing"] or "")
        g.edge(N.body(r["src"], S), g.org(r["dst"], r["dst_city"], r["dst_state"], S), r["type"], r["amount"], iso(r["date"]), r["category"],
               r["note"], S, filing, r["n"] or 1)
        out[r["category"]] += 1


def load_pensions(g, N, path, out):
    S = "calpers"
    for r in rows_of(path):
        ty, cat, note = r["type"], r["category"], r["note"]
        node = lambda s: (N.person(r[s], r[s + "_first"] or "", "CALPERS MANAGER", S) if r[s + "_kind"] == "person"
                          else N.body(r[s], S) if r[s] == "CalPERS" else g.org(r[s], r[s + "_city"], r[s + "_state"], S))
        a, b = node("src"), node("dst")
        if ty == "officer":
            a, b, ty, note, cat = b, a, "employs", note_of(note, cat), "Placement agent"
        elif ty == "paid":
            ty = "fund_fees" if r["src"] == "CalPERS" else "hired"
        g.edge(a, b, ty, r["amount"], iso(r["date"]), cat, note, S, r["url"], r["n"] or 1)
        out[ty] += 1


def load_utilities(g, N, path, out):
    S = "cpuc:go77m"
    for r in rows_of(path):
        ty, cat, note, amt = r["type"], r["category"], r["note"], r["amount"]
        node = lambda s: (N.person(r[s], r[s + "_first"] or "", "UTILITY", S) if r[s + "_kind"] == "person"
                          else g.org(r[s], r[s + "_city"], r[s + "_state"], S))
        a, b = node("src"), node("dst")
        page = re.search(r" p\.(\d+)", r["filing"] or "")
        if ty == "officer":
            a, b, ty, note, cat = b, a, "employs", note_of(note, cat), "Utility executive"
        else:
            ty = "utility_paid"
            if "AB 1167" in cat:            # may repeat the other schedules, so it never adds to the total
                note, amt = note_of(note, f"{dollars(amt)}, may repeat other lines"), None
        g.edge(a, b, ty, amt, iso(r["date"]), cat, note, S, (r["url"] or "") + (f"#page={page[1]}" if page else ""), r["n"] or 1)
        out[ty] += 1


LOAD = {"health": load_health, "contractors": load_contractors, "counties": load_counties, "credits": load_credits,
        "pensions": load_pensions, "utilities": load_utilities}


def load_next(g, folder, log=print):
    done = []
    N = Names(g)
    for name in FILES:
        path = os.path.join(folder, name + ".duckdb")
        if not os.path.exists(path):
            log(f"  no {path}: left out")
            continue
        out = Counter()
        LOAD[name](g, N, path, out)
        g.flush()
        log(f"  {name}: {dict(out)}")
        done.append(name)
    log(f"  public bodies: { {k: g.name_of(v) for k, v in N.bodies.items()} }")
    return done


def link_owners(g, log=print, rare=0.02):
    """same_person: an owner or officer from these files -> a donor of the same rare name. Run after ties.load_ties."""
    from .ties import S, People, split_key
    g.flush()
    people = People(g)
    mine = defaultdict(set)
    for a, b, ty in g.db.execute("""SELECT src, dst, type FROM edges WHERE (type = 'owns' AND source IN ('cms:owners', 'cgcc'))
                                    OR (type = 'employs' AND source IN ('cms:owners', 'calpers', 'cpuc:go77m'))"""):
        p, o = (a, b) if ty == "owns" else (b, a)
        p = live(g, p)
        if g.kind_of(p) == "person":
            mine[p].add(live(g, o))
    donors = {live(g, e) for (e,) in g.db.execute("SELECT DISTINCT src FROM edges WHERE type IN ('gave', 'fed_gave')")}
    have = {frozenset(x) for x in g.edges_of("same_person")}
    n = 0
    for p, places in mine.items():
        t = split_key(g.rows[p - 1][3])
        if not t or p in donors or people.namesakes(t[0], t[1]) >= rare or people.last[t[0]] > 200:
            continue
        same = [(d, c) for d, last, c in people.by.get((t[1], t[0].split()[-1]), ()) if last == t[0] and d in donors and people.agree(p, d, t[0])]
        if not 1 <= len(same) <= 2:
            continue
        what = f"tied to {g.name_of(min(places))[:44]}" + (f" and {len(places) - 1} more" if len(places) > 1 else "")
        for d, c in same:
            if frozenset((p, d)) not in have:
                g.edge(p, d, "same_person", None, None, "rare name, no city to check", f"{what}; a donor of the same rare name in {c.title() or 'an unstated city'}", S)
                n += 1
    log(f"  owners and officers with a donor of the same rare name: {n:,}")
