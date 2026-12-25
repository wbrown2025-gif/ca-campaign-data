"""Links that are sitting in the filings already loaded, but that no single filing states as a link.

Run in build_graph after identity.join_all (it needs the joined names) and before the fines and g.finish.

  staff_of     a person -> the lawmaker whose office they work or worked in. Lobbyists' gift reports name each
               guest's job ("Legislative Director, Senator Padilla"); the lawmaker is found by title and surname or
               full name, in office that year, in that house, and only when one lawmaker fits.
  same_person  two records of one person that the graph keeps apart, public role -> the other record. They stay two
               nodes, so a wrong match can be seen and undone. The category says why:
                 own campaign            a candidate, and the donor of that name who gave to the candidate's own committee
                 same office             an official or legislative staffer, and a donor of that name employed there
                 staff and lobbyist      a government staffer in gift reports, and the one registered lobbyist of that name
                 rare name, nearby city  a nonprofit officer, committee officer, lobbyist or appointee, and a donor of the
                                         same rare name who lives in a city its people are known to commute from
  staff_gave   an employer -> a candidate's committee: three or more people who named it as their employer gave $500 or
               more each, $5,000 or more together, no one of them over three quarters of it, and the
               candidate's own money left out. The note has the dollars and the edge has NO amount, because the same
               gifts are already in the graph as 'gave' links. The company itself gave nothing by this link.

How common a name is decides whether a match by name can stand: namesakes() is the number of people of that name one
would expect in the graph if first and last names were drawn independently ("MEL PLUTSKY" 0.0, "KAREN RUDOLPH" about
1, "JOSE GARCIA" hundreds). Middle initials that differ, or Jr against Sr, always block a match.
"Nearby" is learned, not guessed: city pairs in which people of one name and one employer were found again and again.

Not linked on purpose, after checking samples: committees that share a phone, email, street address, bank or
treasurer (professional treasurers and law firms, not common owners), vendors paid by both sides of a measure
(printers, newspapers, pollsters), and organizations at one street address (shared offices).
"""
import re
from collections import Counter, defaultdict

import duckdb

from .identity import NOT_EMPLOYER, city_fixer, middles, strong_key
from .load_calaccess import Officials
from .load_fiscal import GOV
from .load_revoked import live
from .normalize import clean, employer_key, first_name, org_key

S = "ties"
MIN_DONORS, MIN_EACH, MIN_TOTAL = 3, 500, 5_000
TOP_SHARE = 0.75          # above this the money is one person's, not a workforce's (a founder's $3 million and three $500 gifts)
# employers that are a placeholder or a public body (their employees' gifts say nothing about one employer's interest)
NO_BUSINESS = re.compile(r"\b(SEPARATE BUSINESS|SAME NAME|BUSINESS NAME|SELF|SELF EMPLOYED|EMPLOYER|OCCUPATION|HOMEMAKER)\b")
PUBLIC = re.compile(r"^(STATE( OF)? CA(LIFORNIA)?|IHSS|UC|UCLA|UCSF|UCSD|UCI|USC?D|UNIVERSITY OF|CSU|LAUSD|LAPD|LAFD|SFUSD|SFPD|US|USPS|CITY|COUNTY|"
                    r"CALIFORNIA (STATE|HIGHWAY|SENATE|ASSEMBLY|LEGISLATURE)|FEDERAL GOVERNMENT|GOVERNMENT|US ARMY|US NAVY)\b|"
                    r"\b(STATE (ASSEMBLY|SENATE)|PUBLIC DEFENDERS?|COURTS?|CITY OF|COUNTY|DISTRICT|LEGISLATURE|GOVERNOR|STATE OF)\b")
TITLED = re.compile(r"^(THE )?(HON(ORABLE)? )?((CA|CALIF|CALIFORNIA|STATE) )*(ASSEMBLY ?MEMBER|ASSEMBLY ?(MAN|WOMAN)|SENATOR|ASM|SEN)$")
LEG_JOB = re.compile(r"\b(ASSEMBLY\w*|ASM|ASSM|SENATE|SENATOR|SEN|LEGISLAT\w+)\b")
LEG_EMPLOYER = re.compile(r"\b((CALIFORNIA|CA|STATE) (STATE )?(ASSEMBLY|SENATE|LEGISLATURE)|ASSEMBLY ?(MEMBER|MAN|WOMAN)|SENATOR|LEGISLATURE)\b")


def split_key(norm):
    """(last, first, city) of a person key, or None for keys without a usable name."""
    t = (norm or "").split("|")
    return t if len(t) == 3 and len(t[0]) > 1 and len(t[1]) > 1 else None


class People:
    """Every live person by name, with how many namesakes to expect."""

    def __init__(self, g):
        self.g = g
        self.by = defaultdict(list)          # (first, last word of the last name) -> [(id, full last name, city)]
        self.last, self.first, cities = Counter(), Counter(), Counter()
        self.n = 0
        for r in g.rows:
            if not r or r[1] != "person" or r[0] in g.remap:
                continue
            t = split_key(r[3])
            if not t:
                continue
            self.by[(t[1], t[0].split()[-1])].append((r[0], t[0], t[2]))
            self.last[t[0]] += 1
            self.first[t[1]] += 1
            cities[t[2]] += 1
            self.n += 1
        self.fix = city_fixer(cities)
        self.pop = Counter()
        for c, k in cities.items():
            self.pop[self.fix(c)] += k
        self.memo = {}

    def namesakes(self, last, first):
        return self.last[last] * self.first[first] / max(self.n, 1)

    def marks(self, e, last):
        if e not in self.memo:
            self.memo[e] = middles(self.g, e, last)
        return self.memo[e]

    def agree(self, a, b, last):
        """False when middle initials or generations of two records contradict each other."""
        (i1, g1), (i2, g2) = self.marks(a, last), self.marks(b, last)
        return not ((i1 and i2 and not i1 & i2) or (g1 and g2 and not g1 & g2))


def pairs(g, sql):
    """Rows of a query on the edges written so far, first two columns as live ids. Call after g.flush()."""
    for r in g.db.execute(sql):
        yield (live(g, r[0]), live(g, r[1])) + tuple(r[2:])


# ---- staff -> lawmaker --------------------------------------------------------------------------------------------

def gift_guests(g, con):
    """(node, job as written, year, filing, filer) for each guest in lobbyists' gift reports that has a node."""
    off = getattr(g, "officials", None) or Officials()
    memo = {}

    def node(raw):
        if raw not in memo:
            e = off.find(raw)
            if not e:
                f, l = Officials.split(raw)
                e = g.ids.get(("official", f"{f}|{l}")) if l else None
            memo[raw] = e and live(g, e)
        return memo[raw]
    out = []
    for raw, job, yr, day, filing, filer in con.execute("""
            SELECT x.beneficiary, x.position, year(coalesce(x.date, v.thru)), CAST(coalesce(x.date, v.thru) AS VARCHAR),
                   x.filing_id, x.filer_id
            FROM lexp x LEFT JOIN (SELECT filing_id, max(thru_date) thru FROM lcvr GROUP BY 1) v USING (filing_id)
            WHERE x.beneficiary IS NOT NULL AND x.position IS NOT NULL""").fetchall():
        e = node(raw.strip())
        if e and yr:
            out.append((e, job.strip(), yr, day, filing, filer))
    return out


def link_staff(g, guests, log):
    from .patterns_people import NOT_GOV, STAFF_WORD, Bosses, norm_pos, split_tokens, toks
    years, houses, filers = defaultdict(set), defaultdict(set), defaultdict(set)
    for e, a, b in g.db.execute("SELECT src, min(date), max(date) FROM edges WHERE type IN ('voted_yes', 'voted_no') "
                                "AND date IS NOT NULL GROUP BY src"):
        years[live(g, e)] |= set(range(int(a[:4]) - 1, int(b[:4]) + 2))
    voters = set(years)
    for e, job, yr, _, _, filer in guests:
        p = norm_pos(job)
        if TITLED.match(p):
            houses[e].add("S" if "SEN" in p else "A")
            filers[e].add(filer)
            years[e].add(yr)
    roster = {e for e in years if e in voters or len(filers[e]) >= 3}      # staff are sometimes put down with the member's title
    bosses = Bosses()
    for e in roster:
        p = split_tokens(toks(g.name_of(e))) if g.kind_of(e) in ("candidate", "official") else None
        if p:
            y = years[e]
            bosses.add(e, p, houses[e], y | {min(y) - 1, max(y) + 1})
    found = {}
    for e, job, yr, day, filing, _ in guests:
        p = norm_pos(job)
        if e in roster or NOT_GOV.search(p) or not (STAFF_WORD.search(p) or "OFFICE" in p.split()):
            continue
        boss = bosses.find(job, yr)
        if boss and boss != e:
            o = found.setdefault((e, boss), [set(), "", "", "", set()])
            o[0].add(yr)
            o[4].add(filing)
            if day >= o[1]:
                o[1], o[2], o[3] = day, job, filing
    for (e, boss), (yrs, day, job, filing, filings) in found.items():
        span = str(min(yrs)) if len(yrs) == 1 else f"{min(yrs)} to {max(yrs)}"
        g.edge(e, boss, "staff_of", None, day, None, f"{job[:90]}; in {len(filings)} gift report{'s' * (len(filings) != 1)}, {span}",
               S, filing, len(filings))
    log(f"  staff of lawmakers: {len(found):,} links, {len({a for a, _ in found}):,} people, {len({b for _, b in found}):,} lawmakers")


# ---- one person, two records --------------------------------------------------------------------------------------

def nearby(g, people, employers, size):
    """A test for 'people live in one of these cities and work in the other', learned from people of one name and one
    employer in two cities: still two nodes, or joined by identity.join_people."""
    near = Counter()

    def add(a, b):
        a, b = people.fix(a), people.fix(b)
        if a and b and a != b:
            near[(min(a, b), max(a, b))] += 1
    for a, b in g.remap.items():
        x, y = g.rows[a - 1], g.rows[live(g, b) - 1]
        if x and y and x[1] == y[1] == "person":
            x, y = split_key(x[3]), split_key(y[3])
            if x and y:
                add(x[2], y[2])
    for v in people.by.values():
        if 2 <= len(v) <= 6:
            for i, (a, la, ca) in enumerate(v):
                for b, lb, cb in v[i + 1:]:
                    if la == lb and ca != cb and any(size[w] < 500 for w in employers[a] & employers[b]):
                        add(ca, cb)
    total, all_ = sum(near.values()), max(people.n, 1)

    def test(a, b):
        a, b = people.fix(a), people.fix(b)
        if not a or not b:
            return False
        n = near.get((min(a, b), max(a, b)), 0)
        # 8 times what the size of the two cities alone would give
        return a == b or n >= 2 and n / total > 16 * people.pop[a] * people.pop[b] / all_ ** 2
    return test


def link_same_person(g, guests, log):
    from .patterns_people import classify, split_tokens, toks
    people = People(g)
    done, count = set(), Counter()

    def link(a, b, why, note):
        if a != b and frozenset((a, b)) not in done:
            done.add(frozenset((a, b)))
            g.edge(a, b, "same_person", None, None, why, note, S)
            count[why] += 1
            return True

    employers, size = defaultdict(set), Counter()
    named = {}
    for a, b in pairs(g, "SELECT DISTINCT src, dst FROM edges WHERE type = 'employs'"):
        if a not in named:
            named[a] = not NOT_EMPLOYER.search(clean(g.name_of(a)))
        if named[a] and a not in employers[b]:
            employers[b].add(a)
            size[a] += 1

    # 1. candidates and the donor of their name to their own committee
    own = defaultdict(set)
    for c, m in pairs(g, "SELECT DISTINCT src, dst FROM edges WHERE type = 'controls'"):
        own[m].add(c)
    split = {c: Officials.split(g.name_of(c)) for cs in own.values() for c in cs}
    gifts = defaultdict(float)
    for d, m, amt in pairs(g, "SELECT src, dst, sum(amount) FROM edges WHERE type = 'gave' AND "
                              "dst IN (SELECT dst FROM edges WHERE type = 'controls') GROUP BY 1, 2"):
        t = split_key(g.rows[d - 1][3]) if m in own and g.kind_of(d) == "person" else None
        for c in own[m] if t else ():
            if split[c] == (t[1], t[0].split()[-1]):
                gifts[(c, d)] += amt or 0
    for (c, d), amt in gifts.items():
        t = split_key(g.rows[d - 1][3])
        if not people.agree(c, d, t[0]):
            continue
        n = people.namesakes(t[0], t[1])
        # a $100 gift from a Jose Garcia in another town may well be another Jose Garcia
        if n > 3 and amt < 1000 or n > 30 and amt < 5000:
            count["own campaign: common name, small gift"] += 1
            continue
        gave = f"gave ${amt:,.0f}" if amt > 0 else "is listed as a donor"
        link(c, d, "own campaign", f"the donor has the candidate's name and {gave} to the candidate's own committee")

    # 2 and 3. officials and staff: a donor of the name employed there, the registered lobbyist of the name
    jobs = defaultdict(dict)
    for e, job, yr, *_ in guests:
        jobs[e][job] = max(yr, jobs[e].get(job, 0))
    for r in g.rows:
        if not r or r[1] not in ("official", "candidate") or r[0] in g.remap:
            continue
        f, l = Officials.split(r[2])
        them = people.by.get((f, l), ()) if f and l else ()
        if not them:
            continue
        mine = jobs.get(r[0], {})
        texts = set(mine) | ({r[7]} if r[7] else set())
        leg = [x for x in texts if LEG_JOB.search(clean(x))]
        who = split_tokens(toks(r[2]))
        gov = {x: y for x, y in mine.items() if r[1] == "official" and classify(x, who)}
        lobbyists = [p for p in them if "registered lobbyist" in (g.rows[p[0] - 1][7] or "")]
        for p, last, city in them:
            n = people.namesakes(last, f)
            if n > 1 or not people.agree(r[0], p, last):
                continue
            if gov and n <= 0.3 and len(lobbyists) == 1 and lobbyists[0][0] == p:
                x = max(gov, key=gov.get)
                link(r[0], p, "staff and lobbyist", f"{x[:80]} ({gov[x]}), and the only registered lobbyist of that name")
            elif leg:
                at = [g.name_of(w) for w in employers.get(p, ()) if LEG_EMPLOYER.search(clean(g.name_of(w)))]
                if at:
                    link(r[0], p, "same office", f"{leg[0][:70]}; the donor's employer is given as {at[0][:50]}")

    # 4. people with a role on record, and a donor of the same rare name nearby
    roles = {}
    for sql, what in (("SELECT DISTINCT dst, src FROM edges WHERE type = 'employs' AND source LIKE '%990%'", "officer of {}"),
                      ("SELECT DISTINCT src, dst FROM edges WHERE type = 'officer'", "officer of the committee {}"),
                      ("SELECT DISTINCT src, dst FROM edges WHERE type = 'serves'", "appointed to {}")):
        for p, o in pairs(g, sql):
            if g.kind_of(p) == "person":
                roles.setdefault(p, what.format((g.name_of(o) or "")[:60]))
    donors = {live(g, e) for (e,) in g.db.execute("SELECT DISTINCT src FROM edges WHERE type IN ('gave', 'fed_gave')")}
    close = nearby(g, people, employers, size)
    for r in g.rows:
        if r and r[1] == "person" and r[0] not in g.remap and "registered lobbyist" in (r[7] or ""):
            roles.setdefault(r[0], "registered lobbyist")
    for (f, _), v in people.by.items():
        if len(v) < 2:
            continue
        by_last = defaultdict(list)
        for p, last, city in v:
            by_last[last].append((p, city))
        for last, ps in by_last.items():
            # a frequent last name is left out too: first names go with last names ("YAN HUANG" is commoner than it looks)
            if not 2 <= len(ps) <= 4 or people.namesakes(last, f) >= 0.1 or people.last[last] > 400:
                continue
            for a, ca in ps:
                if a not in roles:
                    continue
                for b, cb in ps:
                    if a != b and b in donors and close(ca, cb) and people.agree(a, b, last):
                        link(a, b, "rare name, nearby city", f"{roles[a]}, {ca.title()}; a donor of the same rare name in {cb.title()}")
    log(f"  one person, two records: {dict(count)}")


# ---- employees' giving by company ---------------------------------------------------------------------------------

def link_employers(g, con, log):
    controlled = defaultdict(set)        # committee -> names of the candidates who control it
    for c, m in pairs(g, "SELECT DISTINCT src, dst FROM edges WHERE type = 'controls'"):
        controlled[m].add(Officials.split(g.name_of(c)))
    try:
        canon = dict(con.execute("SELECT id, cid FROM canon").fetchall())
    except duckdb.CatalogException:
        canon = {}
    memo = {}

    def employer(raw):
        if raw not in memo:
            e, k = None, employer_key(raw)
            up = clean(raw)
            if k and len(k) > 3 and not (NO_BUSINESS.search(up) or NOT_EMPLOYER.search(strong_key(raw)) or PUBLIC.search(k)
                                         or GOV.search(up)):
                e = g.org_alias.get(k) or g.ids.get(("org", k))
            memo[raw] = e and live(g, e)
        return memo[raw]
    gave = defaultdict(lambda: defaultdict(float))
    when = {}
    cur = con.execute("""
        SELECT employer, filer_id, last, first, sum(amount), CAST(min(date) AS VARCHAR), CAST(max(date) AS VARCHAR) FROM (
          SELECT employer, filer_id, upper(trim(last)) last, upper(trim(first)) first, amount, date FROM rcpt WHERE entity_cd = 'IND'
          UNION ALL SELECT employer, filer_id, upper(trim(last)), upper(trim(first)), amount, date FROM late
          WHERE entity_cd = 'IND' AND sched = 'F497P1')
        WHERE employer IS NOT NULL AND first IS NOT NULL GROUP BY 1, 2, 3, 4""")
    while batch := cur.fetchmany(100_000):
        for raw, fid, last, first, amt, d1, d2 in batch:
            c = g.ids.get(("committee", canon.get(fid, fid)))
            c = c and live(g, c)
            if c not in controlled:
                continue
            e = employer(raw)
            # "Hugo Soto Law" employing Hugo Soto and family: a donor who is the employer
            if not e or e == c or {clean(last), first_name(first)} <= set(clean(raw).split()) or org_key(raw) == org_key(f"{first} {last}"):
                continue
            if clean(last) and (first_name(first), clean(last).split()[-1]) in controlled[c]:      # the candidate's own money
                continue
            gave[(e, c)][(clean(last), first_name(first))] += amt or 0
            o = when.setdefault((e, c), [d1 or "", d2 or ""])
            o[0], o[1] = min(x for x in (o[0], d1 or "") if x) if o[0] or d1 else "", max(o[1], d2 or "")
    n = Counter()
    for (e, c), who in gave.items():
        big = {p: a for p, a in who.items() if a >= MIN_EACH}
        total = sum(big.values())
        if len(big) < MIN_DONORS or total < MIN_TOTAL:
            continue
        if max(big.values()) > TOP_SHARE * total:
            n["one donor"] += 1
            continue
        d1, d2 = when[(e, c)]
        g.edge(e, c, "staff_gave", None, d2, None,
               f"{len(big)} people who named it as their employer gave ${total:,.0f}, the largest ${max(big.values()):,.0f} ({d1[:4]} to {d2[:4]}); "
               f"their own gifts, listed under their names", S, None, len(big))
        n["links"] += 1
        n["gifts"] += total
    log(f"  employees' giving: {n['links']:,} employer-committee links over ${n['gifts']:,.0f} of gifts already in the graph; "
        f"{n['one donor']:,} left out because one person gave over {TOP_SHARE:.0%}")


def load_ties(g, stage_path, log=print):
    con = duckdb.connect(stage_path, read_only=True)
    g.flush()
    guests = gift_guests(g, con)
    link_staff(g, guests, log)
    link_same_person(g, guests, log)
    link_employers(g, con, log)
    con.close()
