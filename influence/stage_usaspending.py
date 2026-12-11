"""Federal awards to California recipients (contracts, grants, loans, direct payments) from USAspending.gov.

    python3 -I influence/stage_usaspending.py fetch RAW_DIR [--years 2020-2026] [--workers 2] [--no-awards]
    python3 -I influence/stage_usaspending.py stage RAW_DIR usaspending.duckdb
    (python -m influence.stage_usaspending ... works too: this module imports nothing from the package,
    so it can run isolated with -I on the downloaded data)

Only the public v2 API at api.usaspending.gov is used (no key, no bulk files). Every response is kept
under RAW_DIR/cache/, keyed by the request, so a rerun or a restart after an interruption refetches
nothing; `stage` replays the same walk from the cache alone. At most 2 requests a second.

Fetched for fiscal years 2020-2026 and recipients whose address is in California:
 1. awarding sub-agencies per fiscal year and award type group (spending_by_category/awarding_subagency)
 2. per fiscal year, group and sub-agency, its California recipients largest first
    (spending_by_category/recipient with an agency filter), paged until amounts fall below a floor
    ($10,000; $25,000 for direct payments, $150,000 for loans). A list still above the floor at page 40
    (the 2020-21 Paycheck Protection Program loans) is split in two by date, again and again, because
    deep pages are slow. The direct-payment floor is higher because SBA's COVID EIDL advances are flat
    $10,000 and $15,000 payments to hundreds of thousands of businesses: at a $10,000 floor one day of
    them runs to thousands of pages. A single day is never paged past 400 pages (logged if it happens).
 3. California recipients flagged as state government or as higher education (recipient_type_names),
    so the loader can leave out State of California departments but keep UC and CSU campuses
 4. the largest awards ($1M+; contracts, grants and loans) for award descriptions and recipient cities

Amounts are obligations: the sum of federal_action_obligation on transactions dated in the fiscal
year (de-obligations make some rows negative). For loans USAspending reports the original subsidy
cost, not the face value (for PPP loans the subsidy cost is about 103.7% of the loan).

Tables written:
  amounts          fy, award_group, toptier, subtier, recipient_id, recipient, uei, duns, amount
  subagencies      fy, award_group, toptier, subtier, amount   (all California recipients, before floors)
  recipient_types  rtype, award_group, recipient_id, recipient, amount   (whole period)
  awards           largest awards: award_group, award_id, recipient_id, recipient, uei, amount (total
                   obligation of the award; loans: face value), subsidy_cost, description, toptier,
                   subtier, start_date, end_date, city, program
  recipients       one row per recipient_id: name, uei, duns, net and positive totals, groups, city,
                   state_gov / higher_ed flags
"""
import hashlib
import http.client
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

API = "https://api.usaspending.gov/api/v2/"
CA = [{"country": "USA", "state": "CA"}]
GROUPS = {"contracts": ["A", "B", "C", "D"], "grants": ["02", "03", "04", "05"],
          "direct_payments": ["06", "10"], "loans": ["07", "08"]}
FLOOR = {"contracts": 10_000, "grants": 10_000, "direct_payments": 25_000, "loans": 150_000}
PROBE = 40                    # page looked at first; a list still above the floor there is split by date
MAX_PAGES = 400               # a date range that cannot be split (one day) stops here
AWARD_FLOOR = 1_000_000
AWARD_GROUPS = ("contracts", "grants", "loans")
TYPE_LISTS = ("regional_and_state_government", "higher_education")
UA = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "ca-influence-map"}
CAT = "search/spending_by_category/"


def fy_range(fy):
    return date(fy - 1, 10, 1), date(fy, 9, 30)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


class Api:
    """POST with an on-disk cache, a shared rate limit and retries. offline=True reads the cache only."""

    def __init__(self, raw, offline=False, interval=0.5):
        self.root = os.path.join(raw, "cache")
        self.offline, self.interval = offline, interval
        self.lock = threading.Lock()
        self.last = 0.0
        self.calls = self.hits = self.missing = self.failed = 0

    def path(self, endpoint, body):
        key = hashlib.sha1((endpoint + json.dumps(body, sort_keys=True)).encode()).hexdigest()
        return os.path.join(self.root, endpoint.strip("/").split("/")[-1], key[:2], key + ".json")

    def post(self, endpoint, body):
        p = self.path(endpoint, body)
        if os.path.exists(p):
            self.hits += 1
            with open(p) as f:
                return json.load(f)["response"]
        if self.offline:
            self.missing += 1
            return None
        try:
            d = self._fetch(endpoint, body)
        except (RuntimeError, ValueError) as e:
            self.failed += 1
            log("FAILED", e)
            return None
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p + ".tmp", "w") as f:
            json.dump({"endpoint": endpoint, "body": body, "response": d}, f)
        os.replace(p + ".tmp", p)
        return d

    def _fetch(self, endpoint, body, tries=7):
        data = json.dumps(body).encode()
        err = None
        for i in range(tries):
            with self.lock:
                wait = self.last + self.interval - time.time()
                if wait > 0:
                    time.sleep(wait)
                self.last = time.time()
            self.calls += 1
            delay = 5 * 2 ** i
            try:
                req = urllib.request.Request(API + endpoint, data=data, method="POST", headers=UA)
                with urllib.request.urlopen(req, timeout=240) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                if e.code in (400, 404, 405, 422):
                    raise ValueError(f"{endpoint}: HTTP {e.code} {e.read()[:300]!r} for {json.dumps(body)[:300]}")
                if e.code in (403, 407):       # refused by the proxy or the host: do not hammer it
                    raise RuntimeError(f"{endpoint}: HTTP {e.code} (refused) {e.read()[:300]!r}")
                if e.code == 429:
                    delay = max(delay, int(e.headers.get("Retry-After") or 30))
                err = f"HTTP {e.code}"
            except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException,
                    json.JSONDecodeError, OSError) as e:
                err = repr(e)
            if i < tries - 1:
                log(f"retry {i + 1} in {delay}s: {endpoint} ({err})")
                time.sleep(delay)
        raise RuntimeError(f"{endpoint}: gave up after {tries} tries ({err})")


def filters(s, e, group, agency=None, rtype=None):
    f = {"recipient_locations": CA, "time_period": [{"start_date": str(s), "end_date": str(e)}],
         "award_type_codes": GROUPS[group]}
    if agency:
        f["agencies"] = [{"type": "awarding", "tier": "subtier", "name": agency[1], "toptier_name": agency[0]}]
    if rtype:
        f["recipient_type_names"] = [rtype]
    return f


def subagencies(api, fy, group):
    """Awarding sub-agencies with California recipients in one fiscal year and award type group."""
    s, e = fy_range(fy)
    out, page = [], 1
    while True:
        d = api.post(CAT + "awarding_subagency/", {"category": "awarding_subagency", "filters": filters(s, e, group),
                                                    "limit": 100, "page": page})
        if d is None:
            return out, False
        out += [r for r in d["results"] if r.get("name")]
        if not d["page_metadata"]["hasNext"]:
            return out, True
        page += 1


def walk(api, fy, group, toptier, subtier, s, e, emit):
    """One sub-agency's California recipients for a date range, largest first, down to the floor.
    Returns False when a page could not be had (offline: not in the cache)."""
    floor = FLOOR[group]

    def page(n):
        return api.post(CAT + "recipient/", {"category": "recipient", "filters": filters(s, e, group, (toptier, subtier)),
                                             "limit": 100, "page": n})

    def more(d):
        r = d["results"]
        return bool(r) and d["page_metadata"]["hasNext"] and r[-1]["amount"] >= floor

    d = page(1)
    if d is None:
        return False
    if more(d) and e > s:
        probe = page(PROBE)
        if probe is None:
            return False
        if more(probe):      # too long to page quickly: halve the date range
            mid = s + (e - s) // 2
            a = walk(api, fy, group, toptier, subtier, s, mid, emit)
            b = walk(api, fy, group, toptier, subtier, mid + timedelta(days=1), e, emit)
            return a and b
    seen, n = set(), 1
    while True:
        for r in d["results"]:
            k = r.get("recipient_id") or r.get("name")
            if k not in seen:     # ties can repeat across page boundaries
                seen.add(k)
                emit(fy, group, toptier, subtier, r)
        if not more(d):
            return True
        if n >= MAX_PAGES:
            log(f"stopped at page {n}, still above the floor: FY{fy} {group} {subtier} {s}..{e}")
            return True
        n += 1
        d = page(n)
        if d is None:
            return False


def type_list(api, rtype, group, years, emit):
    s, e = fy_range(years[0])[0], fy_range(years[-1])[1]
    page = 1
    while True:
        d = api.post(CAT + "recipient/", {"category": "recipient", "filters": filters(s, e, group, rtype=rtype),
                                          "limit": 100, "page": page})
        if d is None:
            return False
        for r in d["results"]:
            emit(rtype, group, r)
        r = d["results"]
        if not r or not d["page_metadata"]["hasNext"] or r[-1]["amount"] <= 0:
            return True
        page += 1


AWARD_FIELDS = ["Award ID", "Recipient Name", "recipient_id", "Recipient UEI", "Description", "Awarding Agency",
                "Awarding Sub Agency", "Recipient Location", "generated_internal_id"]
EXTRA = {"contracts": ["Award Amount", "Start Date", "End Date", "PSC"],
         "grants": ["Award Amount", "Start Date", "End Date", "Assistance Listings"],
         "direct_payments": ["Award Amount", "Start Date", "End Date", "Assistance Listings"],
         "loans": ["Loan Value", "Subsidy Cost", "Issued Date", "Assistance Listings"]}


def top_awards(api, group, years, emit):
    """Largest awards with activity in the period (keyset paging), down to AWARD_FLOOR."""
    s, e = fy_range(years[0])[0], fy_range(years[-1])[1]
    sort = "Loan Value" if group == "loans" else "Award Amount"
    body = {"filters": {"recipient_locations": CA, "time_period": [{"start_date": str(s), "end_date": str(e)}],
                        "award_type_codes": GROUPS[group]},
            "fields": AWARD_FIELDS + EXTRA[group], "sort": sort, "order": "desc", "limit": 100, "page": 1}
    while True:
        d = api.post("search/spending_by_award/", body)
        if d is None:
            return False
        for r in d["results"]:
            emit(group, r)
        r, md = d["results"], d["page_metadata"]
        if body["page"] % 100 == 0 and r:
            log(f"awards {group}: page {body['page']}, down to ${r[-1].get(sort) or 0:,.0f}")
        if not r or not md.get("hasNext") or (r[-1].get(sort) or 0) < AWARD_FLOOR or not md.get("last_record_unique_id"):
            return True
        body = dict(body, page=body["page"] + 1, last_record_unique_id=md["last_record_unique_id"],
                    last_record_sort_value=md["last_record_sort_value"])


def plan(api, years):
    """Phase 1 for every year and group; returns the sub-agency rows and the (fy, group, toptier, subtier) list."""
    rows, combos, ok = [], [], True
    for fy in years:
        for group in GROUPS:
            subs, done = subagencies(api, fy, group)
            ok &= done
            for r in subs:
                rows.append((fy, group, r.get("agency_name"), r["name"], r.get("amount")))
                combos.append((fy, group, r.get("agency_name"), r["name"]))
    # loans last: the PPP lists are the slow part
    combos.sort(key=lambda c: (c[1] == "loans", c[0]))
    return rows, combos, ok


def fetch(raw, years, workers=2, awards=True):
    api = Api(raw)
    _, combos, ok = plan(api, years)
    log(f"phase 1: {len(combos)} agency lists (complete: {ok}); calls {api.calls}, cached {api.hits}")
    # Longest chains of dependent pages first, so they do not finish alone at the end: the award lists
    # (phase 4, keyset paging) run beside phase 2, and the loan lists (PPP) lead phase 2. The rate limit
    # is shared, so this only fills the 2 requests a second better.
    combos = sorted(combos, key=lambda c: (c[1] != "loans", c[0]))
    aw = ThreadPoolExecutor(len(AWARD_GROUPS)) if awards else None
    futs = [aw.submit(top_awards, api, g, years, lambda *a: None) for g in AWARD_GROUPS] if aw else []
    done = [0]
    lk = threading.Lock()

    def one(c):
        fy, group, top, sub = c
        s, e = fy_range(fy)
        res = walk(api, fy, group, top, sub, s, e, lambda *a: None)
        with lk:
            done[0] += 1
            if done[0] % 25 == 0 or not res:
                log(f"phase 2: {done[0]}/{len(combos)} lists; calls {api.calls}, cached {api.hits}, failed {api.failed}"
                    + ("" if res else f"; INCOMPLETE {c}"))
        return res

    with ThreadPoolExecutor(workers) as ex:
        results = list(ex.map(one, combos))
    log(f"phase 2 done: {sum(results)}/{len(results)} complete; calls {api.calls}, failed {api.failed}")
    for rtype in TYPE_LISTS:
        for group in GROUPS:
            type_list(api, rtype, group, years, lambda *a: None)
    log(f"phase 3 done; calls {api.calls}")
    if aw:
        res = [f.result() for f in futs]
        aw.shutdown()
        log(f"phase 4 done: {sum(res)}/{len(res)} award lists complete; calls {api.calls}, failed {api.failed}")


def stage(raw, out, years):
    import duckdb
    api = Api(raw, offline=True)
    sub_rows, combos, _ = plan(api, years)
    amounts = []

    def emit(fy, group, top, sub, r):
        amounts.append((fy, group, top, sub, r.get("recipient_id"), (r.get("name") or "").strip(), r.get("uei"),
                        r.get("code"), float(r.get("amount") or 0)))

    incomplete = 0
    for fy, group, top, sub in combos:
        s, e = fy_range(fy)
        incomplete += not walk(api, fy, group, top, sub, s, e, emit)
    types = []
    for rtype in TYPE_LISTS:
        for group in GROUPS:
            type_list(api, rtype, group, years, lambda rt, g, r: types.append(
                (rt, g, r.get("recipient_id"), (r.get("name") or "").strip(), float(r.get("amount") or 0))))
    awards = []

    def award(group, r):
        loc = r.get("Recipient Location") or {}
        amt = r.get("Loan Value") if group == "loans" else r.get("Award Amount")
        prog = r.get("Assistance Listings") or r.get("PSC")
        if isinstance(prog, list):
            prog = prog[0] if prog else None
        if isinstance(prog, dict):
            prog = " ".join(str(prog.get(k) or "") for k in ("cfda_number", "code", "cfda_program_title", "description")).strip()
        awards.append((group, r.get("Award ID"), r.get("generated_internal_id"), r.get("recipient_id"),
                       (r.get("Recipient Name") or "").strip(), r.get("Recipient UEI"), float(amt or 0),
                       r.get("Subsidy Cost"), (r.get("Description") or "").strip()[:1000], r.get("Awarding Agency"),
                       r.get("Awarding Sub Agency"), r.get("Start Date") or r.get("Issued Date"), r.get("End Date"),
                       (loc.get("city_name") or "").strip() or None, prog or None))

    for group in AWARD_GROUPS:
        top_awards(api, group, years, award)
    log(f"replayed from cache: {api.hits} responses, {api.missing} missing; agency lists incomplete: {incomplete}")
    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)

    def table(name, cols, data):
        import pandas as pd
        con.execute(f"CREATE TABLE {name} ({cols})")
        if data:
            con.register("batch", pd.DataFrame(data, columns=[c.split()[0] for c in cols.split(",")]))
            con.execute(f"INSERT INTO {name} SELECT * FROM batch")
            con.unregister("batch")

    table("raw_amounts", "fy INTEGER, award_group VARCHAR, toptier VARCHAR, subtier VARCHAR, recipient_id VARCHAR, "
                         "recipient VARCHAR, uei VARCHAR, duns VARCHAR, amount DOUBLE", amounts)
    # date-split lists come back as several rows for one recipient: sum them
    con.execute("""CREATE TABLE amounts AS SELECT fy, award_group, toptier, subtier, recipient_id,
                   any_value(recipient) recipient, any_value(uei) uei, any_value(duns) duns, sum(amount) amount
                   FROM raw_amounts GROUP BY fy, award_group, toptier, subtier, recipient_id,
                   CASE WHEN recipient_id IS NULL THEN recipient END""")
    con.execute("DROP TABLE raw_amounts")
    table("subagencies", "fy INTEGER, award_group VARCHAR, toptier VARCHAR, subtier VARCHAR, amount DOUBLE", sub_rows)
    table("recipient_types", "rtype VARCHAR, award_group VARCHAR, recipient_id VARCHAR, recipient VARCHAR, amount DOUBLE", types)
    table("raw_awards", "award_group VARCHAR, award_id VARCHAR, internal_id VARCHAR, recipient_id VARCHAR, recipient VARCHAR, "
                        "uei VARCHAR, amount DOUBLE, subsidy_cost DOUBLE, description VARCHAR, toptier VARCHAR, "
                        "subtier VARCHAR, start_date VARCHAR, end_date VARCHAR, city VARCHAR, program VARCHAR", awards)
    con.execute("""CREATE TABLE awards AS SELECT * EXCLUDE (internal_id) FROM raw_awards
                   QUALIFY row_number() OVER (PARTITION BY coalesce(internal_id, award_id) ORDER BY amount DESC) = 1""")
    con.execute("DROP TABLE raw_awards")
    con.execute("""CREATE TABLE recipients AS
        WITH a AS (SELECT recipient_id, any_value(recipient) recipient, any_value(uei) uei, any_value(duns) duns,
                          sum(amount) net, sum(amount) FILTER (WHERE amount > 0) positive, count(*) n_rows,
                          string_agg(DISTINCT award_group, ',' ORDER BY award_group) groups
                   FROM amounts WHERE recipient_id IS NOT NULL GROUP BY recipient_id),
             c AS (SELECT recipient_id, mode(city) city FROM awards WHERE city IS NOT NULL GROUP BY recipient_id),
             t AS (SELECT recipient_id, bool_or(rtype = 'regional_and_state_government') state_gov,
                          bool_or(rtype = 'higher_education') higher_ed FROM recipient_types GROUP BY recipient_id)
        SELECT a.*, c.city, coalesce(t.state_gov, false) state_gov, coalesce(t.higher_ed, false) higher_ed
        FROM a LEFT JOIN c USING (recipient_id) LEFT JOIN t USING (recipient_id)""")
    for q in ("SELECT award_group, count(*), count(DISTINCT recipient_id), round(sum(amount)) FROM amounts GROUP BY 1 ORDER BY 1",
              "SELECT count(*), round(sum(positive)), count(*) FILTER (WHERE positive >= 1e6) FROM recipients",
              "SELECT award_group, count(*) FROM awards GROUP BY 1 ORDER BY 1",
              "SELECT rtype, count(DISTINCT recipient_id) FROM recipient_types GROUP BY 1"):
        log(q.split(" FROM ")[1].split()[0], con.execute(q).fetchall())
    con.close()


def main(argv=None):
    a = argv or sys.argv[1:]
    lo, hi = 2020, 2026
    if "--years" in a:
        lo, hi = (int(x) for x in a[a.index("--years") + 1].split("-"))
    years = list(range(lo, hi + 1))
    if a[0] == "fetch":
        workers = int(a[a.index("--workers") + 1]) if "--workers" in a else 2
        fetch(a[1], years, workers, awards="--no-awards" not in a)
    elif a[0] == "stage":
        stage(a[1], a[2], years)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
