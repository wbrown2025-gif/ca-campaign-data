"""Federal lobbying reports (Lobbying Disclosure Act) for California clients, from the LDA.gov API.

    python -m influence.stage_lda fetch RAW_DIR [--years 2020-2026]   # resumable; one JSON line per filing (default 2020 to this year)
    python -m influence.stage_lda stage RAW_DIR lda.duckdb

The API pages 25 filings at a time with no key, so fetching runs one worker per year and
keeps every page on disk; a restart picks up where it stopped.

Tables written:
  filings     one row per report: registrant (firm, or the company itself when it lobbies in-house),
              client, quarter, income (paid to an outside firm) or expenses (in-house), issues
  lobbyists   who lobbied on each report and any former government job they listed
Amended reports replace the original for the same registrant, client and quarter.
"""
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

API = "https://lda.gov/api/v1/filings/"


def get(url, tries=8):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "ca-influence-map"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                wait = int(e.headers.get("Retry-After") or 30)
                time.sleep(min(wait, 120))
                continue
            if e.code >= 500 and i < tries - 1:
                time.sleep(5 * (i + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if i == tries - 1:
                raise
            time.sleep(5 * (i + 1))
    raise RuntimeError(f"gave up on {url}")


def fetch_year(raw, year):
    out = os.path.join(raw, f"{year}.jsonl")
    done_pages = set()
    state = os.path.join(raw, f"{year}.pages")
    if os.path.exists(state):
        done_pages = {int(x) for x in open(state).read().split()}
        # filings are paged oldest first, so newer ones fill the last page and add pages after it: fetch the last
        # page again (stage drops the repeated filings)
        done_pages.discard(max(done_pages, default=0))
    first = get(f"{API}?client_state=CA&filing_year={year}&page_size=25&ordering=dt_posted")
    pages = (first["count"] + 24) // 25
    with open(out, "a") as f, open(state, "a") as s:
        for p in range(1, pages + 1):
            if p in done_pages:
                continue
            d = first if p == 1 else get(f"{API}?client_state=CA&filing_year={year}&page_size=25&ordering=dt_posted&page={p}")
            for r in d.get("results", []):
                f.write(json.dumps(r) + "\n")
            f.flush()
            s.write(f"{p}\n")
            s.flush()
    return year, pages


def fetch(raw, years):
    os.makedirs(raw, exist_ok=True)
    with ThreadPoolExecutor(len(years)) as ex:
        for year, pages in ex.map(lambda y: fetch_year(raw, y), years):
            print(year, "pages", pages, flush=True)


PERIOD_END = {"first_quarter": "03-31", "second_quarter": "06-30", "third_quarter": "09-30",
              "fourth_quarter": "12-31", "mid_year": "06-30", "year_end": "12-31"}


def stage(raw, out):
    import duckdb
    seen = {}
    lob = []
    uuids = set()   # a page fetched again on a later run repeats filings
    for fn in sorted(os.listdir(raw)):
        if not fn.endswith(".jsonl"):
            continue
        for line in open(os.path.join(raw, fn)):
            r = json.loads(line)
            if r.get("filing_uuid") in uuids:
                continue
            uuids.add(r.get("filing_uuid"))
            reg, cl = r.get("registrant") or {}, r.get("client") or {}
            acts = r.get("lobbying_activities") or []
            key = (reg.get("id"), cl.get("id"), r.get("filing_year"), r.get("filing_period"))
            row = dict(
                uuid=r["filing_uuid"], type=r.get("filing_type"), year=r.get("filing_year"),
                period=r.get("filing_period"),
                period_end=f"{r.get('filing_year')}-{PERIOD_END.get(r.get('filing_period'), '12-31')}",
                posted=(r.get("dt_posted") or "")[:10],
                income=float(r["income"]) if r.get("income") else None,
                expenses=float(r["expenses"]) if r.get("expenses") else None,
                registrant_id=reg.get("id"), registrant=(reg.get("name") or "").strip(),
                registrant_city=(r.get("registrant_city") or "").upper(), registrant_state=r.get("registrant_state"),
                registrant_desc=(reg.get("description") or "")[:200],
                client_id=cl.get("id"), client=(cl.get("name") or "").strip(), client_state=cl.get("state"),
                client_desc=(cl.get("general_description") or "")[:200],
                issues="; ".join(sorted({a.get("general_issue_code_display") or "" for a in acts} - {""})),
                detail=" | ".join((a.get("description") or "").strip()[:300] for a in acts if a.get("description"))[:900],
                entities="; ".join(sorted({(e.get("name") or "") for a in acts for e in (a.get("government_entities") or [])} - {""}))[:400],
                terminated=bool(r.get("termination_date")),
                url=r.get("filing_document_url"),
            )
            prev = seen.get(key)
            # amendments and the original share a quarter; the newest posting wins, but a report
            # with money beats a later one without (registrations carry no amounts)
            if prev is None or (row["posted"], row["income"] is not None or row["expenses"] is not None) >= \
                    (prev["posted"], prev["income"] is not None or prev["expenses"] is not None):
                seen[key] = row
            for a in acts:
                for l in a.get("lobbyists") or []:
                    p = l.get("lobbyist") or {}
                    lob.append(dict(uuid=r["filing_uuid"], registrant_id=reg.get("id"), client_id=cl.get("id"),
                                    year=r.get("filing_year"), lobbyist_id=p.get("id"),
                                    first=(p.get("first_name") or "").strip(), last=(p.get("last_name") or "").strip(),
                                    covered=(l.get("covered_position") or "").strip()[:300]))
    import pandas as pd
    if os.path.exists(out):
        os.remove(out)
    con = duckdb.connect(out)
    fdf = pd.DataFrame(list(seen.values()))
    ldf = pd.DataFrame(lob)
    con.execute("CREATE TABLE filings AS SELECT * FROM fdf")
    con.execute("""CREATE TABLE lobbyists AS SELECT registrant_id, client_id, lobbyist_id, any_value(first) first,
                   any_value(last) last, max(covered) covered, min(year) first_year, max(year) last_year
                   FROM ldf WHERE last != '' GROUP BY 1, 2, 3""")
    print("filings", con.execute("SELECT count(*), sum(income), sum(expenses) FROM filings").fetchone(),
          "lobbyist rows", con.execute("SELECT count(*) FROM lobbyists").fetchone()[0])
    con.close()


def main(argv=None):
    a = argv or sys.argv[1:]
    if a[0] == "fetch":
        years = list(range(2020, dt.date.today().year + 1))
        if "--years" in a:
            lo, hi = a[a.index("--years") + 1].split("-")
            years = list(range(int(lo), int(hi) + 1))
        fetch(a[1], years)
    else:
        stage(a[1], a[2])


if __name__ == "__main__":
    main()
