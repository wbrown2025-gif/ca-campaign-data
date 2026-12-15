"""Federal lobbyists' LD-203 payments that honor California's members of Congress, from the LDA.gov API (no key).

    python -m influence.stage_ld203 fetch RAW_DIR [--since 2019]       # resumable; one JSON line per report
    python -m influence.stage_ld203 stage RAW_DIR ld203.duckdb [--fec fec.duckdb] [--fec-dir FEC_DIR]
                                         [--lda lda.duckdb] [--graph graph.db]

Every registrant and every lobbyist files an LD-203 twice a year (mid-year and year-end). Besides FECA
contributions (to federal campaigns, leadership PACs and parties) it lists four kinds of payment:
  he   honorary expense: paid to an event or group that honors a covered official (an award dinner, a gala,
       a donation in the official's name)
  me   meeting expense: a retreat, conference or meeting held by or in the name of a covered official
  ple  presidential library expense
  pic  presidential inaugural committee donation
FECA contributions are already in the FEC data, so only reports that carry one of the other four are fetched:
about 3,100 reports posted since 2019, against well over 100,000 with FECA items alone.

fetch: one query per type (contribution_type=he|me|ple|pic, posted since January 1 of --since), 25 reports a
page, oldest posting first, one request at a time at least 1.5 seconds apart. Every page is appended to
RAW_DIR/<type>.jsonl and its number to RAW_DIR/<type>.pages, so a restart picks up where it stopped. The last
page is fetched again on every run because new postings land after it (stage drops the repeats), so running
fetch again later brings the files up to date.
The API's contribution_honoree filter matches words by prefix ("Pelos" finds Pelosi; "Malfa" does not find
LaMalfa, and an accented "Cárdenas" finds nothing), and a report matches when any item names the honoree and
any item has the type. Fetching by type alone and matching names here avoids both problems.

stage: tables written to ld203.duckdb
  reports    one row per report. An amendment replaces the original for the same registrant, lobbyist and
             half-year (the newest posting wins; `current` is false for replaced versions).
  items      the honorary, meeting, library and inaugural items of current reports: type, contributor, payee,
             honoree as written, amount, date. FECA items are only counted (reports.n_feca).
  members    California members of Congress: FEC candidate ids for House and Senate seats whose candidate was an
             incumbent (CAND_ICI = 'I') in any FEC cycle from 2020 on, read from the raw cnYY/cn.txt files because
             fec.duckdb keeps only each candidate's newest row, plus the current senators. With --graph, the
             graph node each id maps to: 'fec:<id>', or the state candidate load_fec joined it to (its alias).
  honors     item -> member (person: the member's leading FEC id) and how the honoree text names them (see
             Matcher): 'name' (first and last name; the only tier the loader loads by default), 'initial' and
             'last-only' (looser, loaded with loose=True), 'staff' (the honoree is the member's aide; never loaded)
  lda_names  name keys (person_key with no city) of the lobbyists on lda.duckdb's California-client reports,
             the federal lobbyists load_lda adds, so the loader can reuse their nodes
"""
import datetime
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict

from .normalize import clean, first_name, person_key

API = "https://lda.gov/api/v1/contributions/"
UA = "Mozilla/5.0 (compatible; research data client)"
TYPES = ("he", "me", "ple", "pic")
GAP = 1.5            # seconds between requests (the end of one and the start of the next)
PAGE = 25            # the API's largest page
DATA = "/home/user/data"

_last = [0.0]


class Refused(Exception):
    """The proxy or the server refused the host: stop, never retry or try another host."""


def get(params, tries=8, log=print):
    url = API + "?" + urllib.parse.urlencode(params)
    for i in range(tries):
        wait = GAP - (time.time() - _last[0])
        if wait > 0:
            time.sleep(wait)
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": UA})
            with urllib.request.urlopen(req, timeout=120) as r:
                d = json.load(r)
            _last[0] = time.time()
            return d
        except urllib.error.HTTPError as e:
            _last[0] = time.time()
            body = ""
            try:
                body = e.read(500).decode("utf-8", "replace")
            except Exception:
                pass
            if e.code in (403, 407) and ("allowlist" in body.lower() or "proxy" in body.lower()):
                raise Refused(f"{e.code} {body.strip()[:200]}")
            if e.code == 429:
                wait = int(e.headers.get("Retry-After") or 60)
                log(f"  429 from the API; waiting {min(wait, 300)} s")
                time.sleep(min(wait, 300))
                continue
            if e.code >= 500 and i < tries - 1:
                time.sleep(10 * (i + 1))
                continue
            raise
        except urllib.error.URLError as e:
            _last[0] = time.time()
            msg = str(e.reason)
            if "allowlist" in msg.lower() or "403" in msg or "407" in msg:
                raise Refused(msg[:200])
            if i == tries - 1:
                raise
            time.sleep(10 * (i + 1))
        except (TimeoutError, ConnectionError, json.JSONDecodeError):
            _last[0] = time.time()
            if i == tries - 1:
                raise
            time.sleep(10 * (i + 1))
    raise RuntimeError(f"gave up on {url}")


def fetch_type(raw, typ, since, log=print):
    out = os.path.join(raw, f"{typ}.jsonl")
    state = os.path.join(raw, f"{typ}.pages")
    done = set()
    if os.path.exists(state):
        done = {int(x) for x in open(state).read().split()}
        done.discard(max(done, default=0))    # new postings land on the last page and after it
    q = {"contribution_type": typ, "filing_dt_posted_after": f"{since}-01-01", "ordering": "dt_posted",
         "page_size": PAGE}
    first = get({**q, "page": 1}, log=log)
    count = first.get("count") or 0
    pages = (count + PAGE - 1) // PAGE
    t0 = time.time()
    n = 0
    with open(out, "a") as f, open(state, "a") as s:
        for p in range(1, pages + 1):
            if p in done:
                continue
            d = first if p == 1 else get({**q, "page": p}, log=log)
            for r in d.get("results") or []:
                f.write(json.dumps(r) + "\n")
                n += 1
            f.flush()
            s.write(f"{p}\n")
            s.flush()
            if p % 10 == 0 or p == pages:
                log(f"  {typ}: page {p} of {pages} ({time.time() - t0:.0f} s)")
    log(f"{typ}: {count:,} reports posted since {since}-01-01, {pages} pages; {n:,} report lines written this run")
    return count


def fetch(raw, since=2019, log=print):
    os.makedirs(raw, exist_ok=True)
    t0 = time.time()
    counts = {}
    try:
        for typ in TYPES:
            counts[typ] = fetch_type(raw, typ, since, log)
    except Refused as e:
        log(f"STOPPED: the request was refused ({e}). Not retrying and not trying any other host.")
        raise SystemExit(2)
    with open(os.path.join(raw, "fetched.json"), "w") as f:
        json.dump({"finished": time.strftime("%Y-%m-%dT%H:%M:%S"), "since": since, "counts": counts,
                   "seconds": round(time.time() - t0)}, f)
    log(f"FETCH_OK in {time.time() - t0:.0f} s: {counts}")


# ---------------------------------------------------------------- members of Congress

TYPE_LABEL = {"he": "Honorary expense", "me": "Meeting expense", "ple": "Presidential library expense",
              "pic": "Presidential inaugural committee"}
PERIOD_END = {"mid_year": "06-30", "year_end": "12-31"}
# FEC cycles 2020 through the one under way (cnYY/cn.txt files that are missing are skipped)
CYCLES = tuple(range(2020, (datetime.date.today().year + 1) // 2 * 2 + 1, 2))
# Both California senators as of December 2026, kept whatever the FEC incumbent flag says. Laphonza Butler
# (appointed 2023-24) never registered as a federal candidate, so she has no FEC id and no node to link to.
CURRENT_SENATORS = {"S2CA00955": "Alex Padilla", "S4CA00555": "Adam Schiff"}
# First names members go by besides the one on their FEC registration (FEC name in the comment).
ALSO_KNOWN_AS = {
    "H4CA12055": ("RO",),              # KHANNA, ROHIT
    "H8CA10167": ("TJ", "TERRY"),      # COX, TERRENCE JOHN (TJ)
    "H8CA45130": ("KATIE",),           # PORTER, KATHERINE
    "H8CA25074": ("KATIE",),           # HILL, KATHERINE LAUREN
    "H8CA39174": ("GIL",),             # CISNEROS, GILBERT
    "H6CA46116": ("LUIS", "JOSE"),     # CORREA, LOU (the House lists him as J. Luis Correa)
    "H0CA03078": ("AMI",),             # BERA, AMERISH
    "H8CA12171": ("JACQUELINE",),      # SPEIER, JACKIE
    "H0CA32101": ("JUDITH",),          # CHU, JUDY
    "H6CA24113": ("BRADLEY",),         # SHERMAN, BRAD
    "H2CA31125": ("PETER",),           # AGUILAR, PETE
    "H4CA16197": ("SAMUEL",),          # LICCARDO, SAM T.
    "H4CA20181": ("VINCENT",),         # FONG, VINCE
    "H8CA10126": ("JOSHUA",),          # HARDER, JOSH
    "H2CA22231": ("CONSTANCE",),       # CONWAY, CONNIE
    "S0CA00199": ("DIANE",),           # FEINSTEIN, DIANNE (often spelled with one N)
    "H0CA48024": ("DARREL",),          # ISSA, DARRELL (often spelled with one L)
}
# Other last names to look for: the name a member went by before (Sydney Kamlager until 2022), and the second
# half of a double name, which reports misspell less often than the first ('Royball-Allard', 'Kamleger-Dove').
# A first name is still needed in front of it.
ALSO_LAST = {"H2CA37304": (("KAMLAGER",), ("DOVE",)), "H2CA33048": (("ALLARD",),)}
NAME_TITLES = {"MR", "MRS", "MS", "MISS", "DR", "HON", "REV", "PROF", "SIR", "HONORABLE", "MX"}
NAME_SUFFIX = {"JR", "SR", "II", "III", "IV", "MD", "PHD", "ESQ"}
# titles that may stand right before a member's bare last name ('Speaker Pelosi', 'Rep. Calvert')
PERSON_TITLES = {"REP", "REPS", "REPRESENTATIVE", "REPRESENTATIVES", "CONGRESSMAN", "CONGRESSWOMAN",
                 "CONGRESSMEMBER", "CONGRESSMEN", "CONGRESSWOMEN", "CONGRESSPERSON", "SEN", "SENS", "SENATOR",
                 "SENATORS", "SPEAKER", "LEADER", "WHIP", "CHAIRMAN", "CHAIRWOMAN", "HON", "HONORABLE"}
# words that say an honoree text is about members of Congress (one is needed before a bare last name counts)
CONGRESS_WORDS = PERSON_TITLES | {"MEMBER", "MEMBERS", "CONGRESS", "CONGRESSIONAL", "DELEGATION", "MC", "MOC"}
# a list of bare last names may also follow 'House Democrats:', 'Members:', 'Reps:'
LIST_HEADS = PERSON_TITLES | {"DEMOCRATS", "REPUBLICANS", "MEMBERS", "HOUSE", "SENATE", "DELEGATION"}
SEPARATORS = {",", ";", "/", "|", "(", ")", ":", "&", "+", "AND"}
NOT_INITIALS = {"US", "MR", "MS", "DR", "SR", "JR", "II", "IV", "VP", "CA", "DC", "MC", "LA", "DE", "NO", "OF", "TO",
                "AT", "IN", "ON", "BY", "OR", "AN", "A", "I"}
# 'Sonali Desai, Chief of Staff, Rep. Judy Chu': the honoree is the member's aide, not the member
STAFF_BEFORE = {"STAFF", "STAFFER", "CHIEF", "DIRECTOR", "ADVISOR", "ADVISER", "COUNSEL", "ASSISTANT", "AIDE",
                "SCHEDULER", "MANAGER", "SPECIALIST", "COORDINATOR", "FELLOW", "CLERK", "INTERN", "CASEWORKER",
                "CORRESPONDENT", "ANALYST", "OFFICE", "COS", "DIR", "ADV"}     # COS/Rep. Judy Chu, Pol. Adv./Sen.
# 'Rep. Radcliffe Office', "Speaker Pelosi's Snr Policy Advisor"
STAFF_AFTER = {"OFFICE", "STAFF", "STAFFER", "STAFFERS", "CHIEF", "AIDE", "AIDES", "ADVISOR", "ADVISER", "COUNSEL",
               "DIRECTOR", "ASSISTANT", "SCHEDULER"}
STOP_AFTER = {",", ";", "|", "(", ")", "AND", "&"}
OWN_TITLES = PERSON_TITLES | {"THE", "US", "VICE", "PRESIDENT", "ELECT", "SECRETARY", "SENIOR", "RANKING",
                              "MAJORITY", "MINORITY", "DEMOCRATIC", "REPUBLICAN", "FORMER", "MEMBER"}


def words(s):
    """Upper-case ASCII words: accents folded, possessive 's and apostrophes dropped, '.' and '-' split words."""
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().upper()
    s = re.sub(r"['’]S\b", "", s).replace("'", "")
    return re.findall(r"[A-Z0-9]+", s)


def tokens(text):
    """Words and list separators of an honoree text; a line break counts as a separator. A run of single
    letters joins into one word ('T. J. Cox' -> TJ COX, 'U.S. Rep.' -> US REP)."""
    s = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().upper()
    s = re.sub(r"['’]S\b", "", s).replace("'", "").replace("\n", " | ").replace("\r", " ")
    out, initials = [], False
    for t in re.findall(r"[A-Z0-9]+|[,;/|():&+]", s):
        if len(t) == 1 and t.isalpha():
            if initials:
                out[-1] += t
            else:
                out.append(t)
            initials = True
        else:
            out.append(t)
            initials = False
    return out


def split_fec(name):
    """'COX, TERRENCE JOHN (TJ)' -> (('COX',), 'TERRENCE', ['TJ']); 'ROYBAL-ALLARD, LUCILLE' -> (('ROYBAL', 'ALLARD'), ...)."""
    last, _, rest = (name or "").partition(",")
    nicks = [w for grp in re.findall(r"\(([^)]*)\)|\"([^\"]*)\"", rest) for part in grp for w in words(part)]
    rest = re.sub(r"\(.*?\)|\".*?\"", " ", rest)
    firsts = [w for w in words(rest) if w not in NAME_TITLES and w not in NAME_SUFFIX]
    lasts = tuple(w for w in words(last) if w not in NAME_TITLES and w not in NAME_SUFFIX)
    return lasts, (firsts[0] if firsts else ""), nicks


def last_variants(cand_id, lasts, also=True):
    """The last name as written, plus 'MC CARTHY', 'LA MALFA', 'DE SAULNIER' spellings (and with also, the names
    in ALSO_LAST)."""
    out = {lasts}
    if len(lasts) == 1:
        for pre in ("MC", "LA", "DE"):
            if lasts[0].startswith(pre) and len(lasts[0]) > len(pre) + 2:
                out.add((pre, lasts[0][len(pre):]))
    if also:
        out.update(ALSO_LAST.get(cand_id, ()))
    return sorted(out)


def read_cn(fec_dir):
    """cycle -> rows of the raw FEC candidate master files cnYY/cn.txt (each cycle keeps its own CAND_ICI)."""
    out = {}
    for cyc in CYCLES:
        fn = os.path.join(fec_dir, f"cn{cyc % 100:02d}", "cn.txt")
        if os.path.exists(fn):
            with open(fn, encoding="latin-1") as f:
                out[cyc] = [line.rstrip("\n").split("|") for line in f]
    return out


def ca_members(fec, fec_dir, log=print):
    """California House and Senate candidates who were incumbents in an FEC cycle since 2020, plus the senators."""
    import duckdb
    con = duckdb.connect(fec, read_only=True)
    cn = {r[0]: r for r in con.execute(
        """SELECT cand_id, cand_name, pty, office, district, ici, cycle FROM cn
           WHERE office_st = 'CA' AND office IN ('H', 'S')""").fetchall()}
    con.close()
    served = {}
    raw = read_cn(fec_dir)
    if raw:
        for cyc, rows in raw.items():
            for f in rows:
                if len(f) > 7 and f[4] == "CA" and f[5] in ("H", "S") and f[7] == "I":
                    served.setdefault(f[0], set()).add(cyc)
        log(f"  incumbency read from the raw FEC files for cycles {sorted(raw)}")
    else:   # fec.duckdb alone keeps only each candidate's newest row
        for cid, r in cn.items():
            if r[5] == "I" and CYCLES[0] <= (r[6] or 0) <= CYCLES[-1]:
                served.setdefault(cid, set()).add(r[6])
        log("  no raw cnYY/cn.txt files: incumbency from fec.duckdb (each candidate's newest cycle only)")
    for cid in CURRENT_SENATORS:
        served.setdefault(cid, set())
    out = []
    for cid in sorted(served):
        r = cn.get(cid)
        if not r:
            log(f"  {cid} is not in fec.duckdb cn: left out")
            continue
        _, name, pty, office, dist, ici, cyc = r
        lasts, first, nicks = split_fec(name)
        firsts = sorted({first_name(x) for x in [first, *nicks, *ALSO_KNOWN_AS.get(cid, ())] if x} - {""})
        out.append(dict(cand_id=cid, fec_name=name, first=first, last=" ".join(lasts), party=pty, office=office,
                        district=dist, served=" ".join(str(c) for c in sorted(served[cid])) or "senator",
                        firsts=" ".join(firsts), lasts="; ".join(" ".join(v) for v in last_variants(cid, lasts))))
    return out


def national_last_names(fec_dir):
    """How many different incumbents (any state, House or Senate, cycles from 2020 on) share each last name, and
    each last name with a first initial: {('LIEU',): 1, (('LIEU',), 'T'): 1, (('GARCIA',), 'J'): 1, ...}."""
    people = {}
    for rows in read_cn(fec_dir).values():
        for f in rows:
            if len(f) > 7 and f[5] in ("H", "S") and f[7] == "I":
                lasts, first, nicks = split_fec(f[1])
                if lasts and first:
                    p = people.setdefault((lasts, first_name(first)), set())
                    p.update(x[0] for x in [first, first_name(first), *nicks] if x)
    count = Counter()
    for (lasts, _), initials in people.items():
        count[lasts] += 1
        for c in initials:
            count[(lasts, c)] += 1
    return count


def graph_nodes(graph, members, log=print):
    """FEC id -> (kind, norm, name) of its node in an existing graph.db: 'fec:<id>', or the candidate load_fec
    joined it to, found by the alias load_fec wrote (the FEC name, source 'fec')."""
    import sqlite3
    if not graph or not os.path.exists(graph):
        log("  no graph.db: member nodes are found at load time")
        return {}
    db = sqlite3.connect(f"file:{graph}?mode=ro", uri=True)
    out = {}
    for m in members:
        r = db.execute("SELECT kind, norm, name FROM entities WHERE kind = 'candidate' AND norm = ?",
                       (f"fec:{m['cand_id']}",)).fetchone()
        if r:
            out[m["cand_id"]] = r
    want = {m["fec_name"]: m["cand_id"] for m in members if m["cand_id"] not in out}
    if want:
        marks = ",".join("?" * len(want))
        hits = defaultdict(list)
        for raw, kind, norm, name, n in db.execute(
                f"""SELECT a.raw_name, e.kind, e.norm, e.name, a.n FROM aliases a JOIN entities e ON e.id = a.entity_id
                    WHERE a.source = 'fec' AND e.kind = 'candidate' AND a.raw_name IN ({marks})""", list(want)):
            hits[raw].append((n, kind, norm, name))
        for raw, h in hits.items():
            out[want[raw]] = max(h)[1:]
    db.close()
    return out


# ---------------------------------------------------------------- honoree matching

class Matcher:
    """Finds the members an honoree text names.

    'name': the member's first and last name, in any of these shapes, with titles (Rep., Sen., Speaker, Leader,
    Hon.) and anything else around them ignored:
        First Last | First M. Last | First Middle Last ('Grace Flores Napolitano') | Last, First | Last First
    First names compare after nickname folding (Doug = Douglas, Mike = Michael, Jim = James) and the
    member's other known first names (Ro Khanna, Katie Porter, T.J. Cox). 'Last, First' and 'Last First' must end
    the name (a separator, the end, or one initial follows), so 'Lee, Barbara Comstock' is not Barbara Lee.
    Two looser tiers rest on the national roster of incumbents (any state, either chamber, FEC cycles
    2020-2026). They are staged for review, and the loader leaves them out unless asked (loose=True):
    'initial': a first initial and the last name ('T Cardenas', 'J. Chu, M. Hirono, T. Lieu', 'N Diaz Barragan')
    at the start of a name, when no other incumbent has that last name and initial.
    'last-only': the bare last name ('Speaker Pelosi', 'Representatives Aguilar, Carbajal, Cardenas'), when a
    person title (Rep., Sen., Speaker, Leader ...) stands right before it or heads the list it is in ('House
    Democrats: Eshoo; Panetta'), and no other incumbent has that last name.
    'staff': the member is named only as the boss of the honoree ('Sonali Desai, Chief of Staff, Rep. Judy Chu',
    'Brook Oliver-Rep. Conway/House Agriculture Comm Office'): a staff word (Chief of Staff, Director, Advisor,
    Counsel, Aide ...) within three words before the member's titles, or Office/Staff/Advisor/Director ... after
    the name, before the next separator. Not loaded.
    """

    RANK = {"name": 4, "initial": 3, "last-only": 2, "staff": 1}

    def __init__(self, members, national):
        self.people = {}    # person id (primary FEC id) -> (firsts, last variants, strict variants, unique, initials)
        self.by_word = defaultdict(set)     # first word of any last-name variant -> person ids
        for m in members:
            pid = m["person"]
            if pid in self.people:
                continue
            main = tuple(m["last"].split())
            lasts = [tuple(v.split()) for v in m["lasts"].split("; ")]
            strict = set(last_variants(m["cand_id"], main, also=False))
            raw_firsts = [m["first"], *split_fec(m["fec_name"])[2], *ALSO_KNOWN_AS.get(m["cand_id"], ())]
            initials = {f[0] for f in raw_firsts if f and national.get((main, f[0]), 0) <= 1}
            self.people[pid] = (set(m["firsts"].split()), lasts, strict, national.get(main, 0) <= 1, initials)
            for v in lasts:
                self.by_word[v[0]].add(pid)

    @staticmethod
    def _is_word(t):
        return t not in SEPARATORS and not (len(t) == 1 and not t.isalnum())

    @staticmethod
    def _initial(toks, k):
        """toks[k] is one or two initials ('T', 'JL' from 'J. L.') at the start of a name."""
        t = toks[k]
        if not (1 <= len(t) <= 2 and t.isalpha()) or t in NOT_INITIALS:
            return False
        p = toks[k - 1] if k > 0 else None
        return p is None or p in SEPARATORS or p in LIST_HEADS or p in OWN_TITLES

    @staticmethod
    def _staff(toks, s, e):
        """The name at toks[s:e] is given as the office an aide works for."""
        k = s - 1
        while k >= 0 and toks[k] in OWN_TITLES:
            k -= 1
        seen = 0
        while k >= 0 and seen < 3 and toks[k] not in (";", "|"):
            if toks[k] in STAFF_BEFORE:
                return True
            seen += toks[k] not in SEPARATORS
            k -= 1
        k, seen = e, 0
        while k < len(toks) and seen < 4 and toks[k] not in STOP_AFTER:
            if toks[k] in STAFF_AFTER:
                return True
            seen += toks[k] not in SEPARATORS
            k += 1
        return False

    @staticmethod
    def _titled_list(toks, i):
        """A person title stands before toks[i], directly or at the head of a comma list of short names:
        'Speaker Pelosi', 'Rep. Aguilar, Rep. Carbajal', 'Reps. Richmond, Horsford, Payne and Bass'."""
        k, steps = i - 1, 0
        while k >= 0 and steps < 40:
            t = toks[k]
            if t in PERSON_TITLES or (t == ":" and k > 0 and toks[k - 1] in LIST_HEADS):
                return True
            if t not in (",", ";", "AND", "&"):
                return False
            k -= 1
            if k >= 0 and toks[k] == ")":                  # '(MO)' after a name
                while k >= 0 and toks[k] != "(":
                    k -= 1
                k -= 1
            n = 0
            while k >= 0 and toks[k] not in SEPARATORS and toks[k] not in PERSON_TITLES and n < 3:
                k, n = k - 1, n + 1                         # one name of up to three words
            if n == 0 and (k < 0 or toks[k] not in PERSON_TITLES):
                return False
            steps += 1
        return False

    def match(self, text):
        toks = tokens(text)
        n = len(toks)
        found = {}

        def ends(k):   # the name ends at k: end, separator, or a single initial then end/separator
            if k >= n or toks[k] in SEPARATORS:
                return True
            return len(toks[k]) == 1 and (k + 1 >= n or toks[k + 1] in SEPARATORS)

        for i, t in enumerate(toks):
            for pid in self.by_word.get(t, ()):
                firsts, lasts, strict, unique, initials = self.people[pid]
                for v in lasts:
                    if tuple(toks[i:i + len(v)]) != v:
                        continue
                    j = i + len(v)
                    prev = toks[i - 1] if i > 0 else None
                    prev2 = toks[i - 2] if i > 1 else None
                    span, how = None, "name"
                    if prev and first_name(prev) in firsts:
                        span = (i - 1, j)
                    elif prev and prev2 and self._is_word(prev) and first_name(prev2) in firsts:
                        span = (i - 2, j)
                    elif j + 1 < n and toks[j] == "," and first_name(toks[j + 1]) in firsts and ends(j + 2):
                        span = (i, j + 2)
                    elif j < n and self._is_word(toks[j]) and first_name(toks[j]) in firsts and ends(j + 1):
                        span = (i, j + 1)
                    elif v in strict and prev and self._initial(toks, i - 1) and prev[0] in initials:
                        span, how = (i - 1, j), "initial"
                    elif v in strict and prev2 and self._is_word(prev) and self._initial(toks, i - 2) \
                            and prev2[0] in initials:
                        span, how = (i - 2, j), "initial"            # 'N Diaz Barragan'
                    elif v in strict and unique and self._titled_list(toks, i) and \
                            (ends(j) or prev in PERSON_TITLES):
                        span, how = (i, j), "last-only"
                    if not span:
                        continue
                    if self._staff(toks, *span):
                        how = "staff"
                    if self.RANK[how] > self.RANK.get(found.get(pid), 0):
                        found[pid] = how
        return found


# ---------------------------------------------------------------- stage

REPORT_COLS = ["uuid", "filing_type", "filing_type_display", "year", "period", "period_end", "posted", "current",
               "filer_type", "registrant_id", "registrant", "registrant_city", "registrant_state", "registrant_desc",
               "lobbyist_id", "lobbyist_first", "lobbyist_nickname", "lobbyist_middle", "lobbyist_last",
               "lobbyist_suffix", "url", "pacs", "n_feca", "n_items"]
ITEM_COLS = ["item_id", "uuid", "type", "contributor", "payee", "honoree", "amount", "date"]
MEMBER_COLS = ["cand_id", "person", "fec_name", "first", "last", "party", "office", "district", "served", "firsts",
               "lasts", "node_kind", "node_norm", "node_name"]


def read_reports(raw, since, log=print):
    """Reports from RAW_DIR/<type>.jsonl, one per filing uuid, with only the fields used (the newest line wins)."""
    reps = {}
    lines = 0
    for typ in TYPES:
        fn = os.path.join(raw, f"{typ}.jsonl")
        if not os.path.exists(fn):
            continue
        with open(fn) as f:
            for line in f:
                lines += 1
                r = json.loads(line)
                if (r.get("filing_year") or 0) < since:
                    continue
                reg = r.get("registrant") or {}
                lob = r.get("lobbyist") or {}
                items = r.get("contribution_items") or []
                reps[r["filing_uuid"]] = dict(
                    uuid=r["filing_uuid"], filing_type=r.get("filing_type"),
                    filing_type_display=r.get("filing_type_display"), year=r.get("filing_year"),
                    period=r.get("filing_period"), posted=r.get("dt_posted"), filer_type=r.get("filer_type"),
                    registrant_id=reg.get("id"), registrant=(reg.get("name") or "").strip(),
                    registrant_city=(reg.get("city") or "").strip(), registrant_state=reg.get("state"),
                    registrant_desc=(reg.get("description") or "").strip()[:200],
                    lobbyist_id=lob.get("id"), lobbyist_first=(lob.get("first_name") or "").strip(),
                    lobbyist_nickname=(lob.get("nickname") or "").strip(),
                    lobbyist_middle=(lob.get("middle_name") or "").strip(),
                    lobbyist_last=(lob.get("last_name") or "").strip(),
                    lobbyist_suffix=(lob.get("suffix_display") or lob.get("suffix") or "").strip(),
                    url=r.get("filing_document_url"),
                    pacs="; ".join(str(p.get("name") if isinstance(p, dict) else p) for p in (r.get("pacs") or []))[:300],
                    n_feca=sum(1 for i in items if i.get("contribution_type") == "feca"),
                    items=[i for i in items if i.get("contribution_type") in TYPE_LABEL],
                    item_index=[k for k, i in enumerate(items) if i.get("contribution_type") in TYPE_LABEL])
    log(f"  {lines:,} report lines read, {len(reps):,} reports filed for {since} or later")
    return reps


def stage(raw, out, fec=None, fec_dir=None, lda=None, graph=None, log=print):
    import duckdb
    import pandas as pd
    meta = {}
    if os.path.exists(os.path.join(raw, "fetched.json")):
        meta = json.load(open(os.path.join(raw, "fetched.json")))
    since = int(meta.get("since") or 2019)
    reps = read_reports(raw, since, log)

    # an amendment replaces the original for the same registrant, lobbyist and half-year: the newest posting wins
    newest = {}
    for r in reps.values():
        k = (r["registrant_id"], r["lobbyist_id"] or 0, r["year"], r["period"])
        if k not in newest or (r["posted"] or "") > (reps[newest[k]]["posted"] or ""):
            newest[k] = r["uuid"]
    current = set(newest.values())

    members = ca_members(fec, fec_dir, log)
    # one person per name: Adam Schiff has a House and a Senate id; the id with the latest incumbency leads
    by_person = defaultdict(list)
    for m in members:
        by_person[(m["last"], m["first"] and first_name(m["first"]))].append(m)
    for ms in by_person.values():
        ms.sort(key=lambda m: (max([int(x) for x in m["served"].split() if x.isdigit()] or [9999]),
                               m["office"] == "S"), reverse=True)
        for m in ms:
            m["person"] = ms[0]["cand_id"]
    nodes = graph_nodes(graph, members, log)
    for m in members:
        kind, norm, name = nodes.get(m["cand_id"], (None, None, None))
        m.update(node_kind=kind, node_norm=norm, node_name=name)
    national = national_last_names(fec_dir) if fec_dir else {}
    matcher = Matcher(members, national)

    rrows, irows, hrows = [], [], []
    for r in reps.values():
        cur = r["uuid"] in current
        rrows.append({k: v for k, v in r.items() if k not in ("items", "item_index")} |
                     {"current": cur, "n_items": len(r["items"]),
                      "period_end": f"{r['year']}-{PERIOD_END.get(r['period'], '12-31')}"})
        if not cur:
            continue
        for k, i in zip(r["item_index"], r["items"]):
            iid = f"{r['uuid']}:{k}"
            try:
                amt = float(i.get("amount")) if i.get("amount") not in (None, "") else None
            except ValueError:
                amt = None
            honoree = (i.get("honoree_name") or "").strip()
            irows.append(dict(item_id=iid, uuid=r["uuid"], type=i.get("contribution_type"),
                              contributor=(i.get("contributor_name") or "").strip(),
                              payee=(i.get("payee_name") or "").strip(), honoree=honoree, amount=amt,
                              date=(i.get("date") or None)))
            for pid, how in matcher.match(honoree).items():
                hrows.append(dict(item_id=iid, person=pid, how=how))

    lda_rows = []
    if lda and os.path.exists(lda):
        lcon = duckdb.connect(lda, read_only=True)
        seen = set()
        for first, last in lcon.execute("SELECT DISTINCT first, last FROM lobbyists WHERE last != ''").fetchall():
            k = person_key(last, first, None)
            lk = clean(last).split()
            if k not in seen and lk:
                seen.add(k)
                lda_rows.append(dict(key=k, last_word=lk[-1], first=first_name(first)))
        lcon.close()
    else:
        log("  no lda.duckdb: lobbyists join load_lda's nodes only by an exact 'federal lobbyist' name key")

    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)
    for name, rows, cols in [
            ("reports", rrows, REPORT_COLS), ("items", irows, ITEM_COLS), ("members", members, MEMBER_COLS),
            ("honors", hrows, ["item_id", "person", "how"]), ("lda_names", lda_rows, ["key", "last_word", "first"])]:
        df = pd.DataFrame(rows, columns=cols)
        for c in ("registrant_id", "lobbyist_id", "year", "n_feca", "n_items"):
            if c in df.columns:
                df[c] = df[c].astype("Int64")      # a missing lobbyist id is NULL, not NaN
        con.register("df", df)
        con.execute(f"CREATE TABLE {name} AS SELECT * FROM df")
        con.unregister("df")
    con.execute("CREATE TABLE meta (key VARCHAR, value VARCHAR)")
    con.executemany("INSERT INTO meta VALUES (?, ?)", [
        ("since", str(since)), ("fetched", str(meta.get("finished", ""))),
        ("staged", time.strftime("%Y-%m-%dT%H:%M:%S")), ("fetch_counts", json.dumps(meta.get("counts", {})))])
    c = Counter(h["how"] for h in hrows)
    log(f"reports {len(rrows):,} ({len(current):,} current), honorary/meeting/library/inaugural items "
        f"{len(irows):,}; members {len(members)} ({len({m['person'] for m in members})} people, "
        f"{sum(1 for m in members if m['node_norm'])} with a graph node); honors: {dict(c)}")
    con.close()


def main(argv=None):
    a = list(argv if argv is not None else sys.argv[1:])
    if not a or a[0] not in ("fetch", "stage"):
        raise SystemExit(__doc__)

    def opt(name, default=None):
        if name in a:
            return a[a.index(name) + 1]
        return default

    if a[0] == "fetch":
        fetch(a[1], int(opt("--since", 2019)), log=lambda m: print(m, flush=True))
    else:
        stage(a[1], a[2], fec=opt("--fec", f"{DATA}/fec.duckdb"), fec_dir=opt("--fec-dir", f"{DATA}/fec"),
              lda=opt("--lda", f"{DATA}/lda.duckdb"), graph=opt("--graph", f"{DATA}/graph.db"))


if __name__ == "__main__":
    main()
