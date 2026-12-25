# CA Campaign Data

Nightly CAL-ACCESS build for botassistant.dev (`campaigns.db.gz`), plus the
**influence map**: code that turns that data, and other public filings, into
one linked graph of who gives, who is paid, and who is tied to whom.

## Influence map

```
python -m influence.build_graph campaigns.db.gz graph.db   # about 15 seconds
python -m influence.query search "new car dealers"
python -m influence.query brief 327 > rivas.md              # briefing for one entity
python -m influence.query path 1711 203873                  # shortest chain of filings between two
python -m influence.query shared 327 1711                   # everything both are tied to
python -m influence.query receipts 1711 1052                # filing ids behind one link
```

- `influence/schema.sql`: `entities`, `aliases` (every spelling merged, with confidence), `edges` (one row per filing line, with its filing id), `links` (rolled up for graph walks).
- `influence/normalize.py`: matching rules. Organizations merge on a normalized name; people merge only on last name, first name and city.
- `influence/build_graph.py`: one loader per source. Today: `load_campaigns` (candidates, their committees, contributions, payments, other committees' spending).
- `influence/query.py`, `influence/briefing.py`: search, path, shared ties, receipts, and the per-entity briefing.

### Full pipeline (December 2026)

```
# 1. Download and clean the raw state exports (about 10 GB unpacked)
curl -O https://campaignfinance.cdn.sos.ca.gov/dbwebexport.zip && unzip dbwebexport.zip
for f in CalAccess/DATA/*.TSV; do iconv -f utf-8 -t utf-8 -c "$f" | tr -d '\r' > CLEAN/$(basename $f); done
curl -O https://www.fppc.ca.gov/siteassets/documents/tad/published_800s/803/BehestedPayments.xls
for y in 2019 2021 2023 2025; do curl -O https://downloads.leginfo.legislature.ca.gov/pubinfo_$y.zip; done   # unzip the .dat tables into one folder per session

# 2. Stage, build, check
python -m influence.stage_calaccess CLEAN stage.duckdb               # ~1 minute
python -m influence.stage_bills bills.duckdb leg/2025 leg/2023 leg/2021 leg/2019
python -m influence.audit stage.duckdb SUPERINTENDENT                # itemized lines vs each committee's own totals
python -m influence.build_graph campaigns.db.gz graph.db --stage stage.duckdb \
    --behested BehestedPayments.xls --bills bills.duckdb --nonprofits nonprofits.json   # ~3 minutes
python -m influence.nonprofits graph.db nonprofits.json --focus <firm id>              # IRS 990s near a focus entity

# 3. Ask questions
python -m influence.lobbyist_brief <firm id> <lobbyist id> --json brief.json > brief.md
python -m influence.export_web brief.json web/data.json --db graph.db  # data for web/index.html
```

What the graph holds: candidates, committees (all of them, not just 2026 races), donors, vendors, employers,
lobbying firms, lobbyists and clients, bills with authors and floor votes, officials and staff who received
gifts, behested payment payers and payees, and nonprofits with 990 officers, grants and related organizations.
Link types: gave, paid, ie_support, ie_oppose, controls, employs, hired, lobbied, gift, behested, requested,
behest_payer, authored, voted_yes, voted_no, grant, related.

Counting rules (see `stage_calaccess.py`): latest amendment only; contributions from the recipient's side;
Form 497 late contributions kept unless the same gift is on a 460 (matched on amount, date within 3 days and
donor); repeated Form 496 lines collapsed; ActBlue/WinRed pass-through excluded. `influence.audit` reconciles
every 460's itemized total against the loaded lines (the 2026 superintendent race matches to the dollar).

### Still to add

- Secretary of State business officers (who owns the LLCs that give), Attorney General charity registry.
- Hearing testimony (Digital Democracy) and committee votes.
- Bill positions (support/oppose) from committee analyses.

Design notes and open decisions: https://claude.ai/artifact/KdUDe68LVJaPjcvd8vt4iB

Tests: `python -m pytest tests`

## Full explorer (any name)

`python -m influence.export_full graph.db bills.duckdb OUT` writes the whole graph as
static shards (names list plus 72 adjacency shards, gzip). `web/explorer.html` reads them:
search any of the 1.1 million names, get an automatic briefing (donors, recipients, co-funders,
lobbying firms and clients, bills and who else lobbies them, behests, gifts, outside spending,
lobbying interests that also fund a bill's author), a network map, and a chain tracer between
two names. The artifact host only serves text types, so the published copy stores each .gz file as text:
the shards as base85 (`adj/NNN.b85.txt`, Python's `base64.b85encode`), everything else as base64 (`.b64.txt`);
`scripts/to_b64.sh OUT OUT/pub` writes them, and the page also reads the raw `.gz` build.

### Size limit (Dec 20)

The host holds at most 256 MiB in one version of an artifact, every file counted. With the full 990 data the
shards alone came to 260 MiB as base64, so three changes pack them without dropping anything:

- `export_full.pack_rows` stores each link group column by column: ranks sorted and kept as gaps, dates as day
  numbers (the last date as days after the first), filing ids that are plain numbers as numbers. The page's
  `unpackRows` rebuilds the rows and sorts them back (amount, then newest, then rank). About 13% smaller.
- `to_b64.sh` squeezes every gzip file again with libdeflate at level 12 (the `deflate` package; still plain gzip,
  6-10% smaller than gzip -9) and writes the shards as base85, a quarter bigger than the gzip file where base64 is a
  third.
- A donor's federal gift row carries the committee's FEC id instead of one image number per gift; the page links it
  to the FEC's list of that donor's gifts to that committee. The committee's own page keeps each image number. The
  nonprofit card keeps its ten best-paid officers; the page lists the rest from the officer links of the same filing.

Dec 20 build: 234 MiB in 311 files. `to_b64.sh` stops with `TOO_BIG` (exit 3) when the folder to publish is over
`PUB_LIMIT_MIB` (default 250), before anything is published. If that happens, trim the export: the biggest parts
are federal gifts (about a fifth of the shards), notes and filing ids (a sixth each) and the nonprofit cards (a seventh).

### Fast start and search (Dec 20)

The page no longer waits for all 1.9 million names (30 MB) before search works. `influence.name_chunks`
(run at the end of `export_full`) splits `names.txt.gz` into `names/h0` (the top 50,000 rows), `names/h1`
(every later candidate, committee, firm, official, bill, measure and government body, with row gaps) and
`names/c00..c09` (the rest in row ranges, about 2.3 MB gzip each), and records them in `manifest.nm`.
It also turns CAL-ACCESS's surname-first committee and firm names around ("RIVAS FOR ASSEMBLY 2024;
ROBERT" becomes "ROBERT RIVAS FOR ASSEMBLY 2024"); `names.txt.gz` keeps the names as filed.

`web/names.js` (shared by the explorer and the leads board) loads h0 and h1 first, about 2.8 MB, so search
works in a second or two; the chunks follow three at a time. A profile draws at once and fills in names
as their chunks arrive; the briefing and the "also in the records as" line wait for every name.
Search matches the start of words (so "uber" no longer finds "Schubert"), folds accents and punctuation
("pg&e" = "pge", "ab5" = "ab 5", "proposition" = "prop"), knows acronyms of big groups ("cta",
"seiu", "wspa"), and ranks by match quality, kind (candidates and officials first) and size, with records
of the same name and kind folded into one line. "See all matches" opens `#find=words`, grouped by kind.
`node` can load names.js for testing (`module.exports`).

### More sources (Dec 10)

```
python -m influence.nonprofits_bulk graph.db IRS_DIR nonprofits_full.json   # IRS master file eo1-4.csv + index_2023..2026.csv
python -m influence.stage_analyses positions.duckdb pubinfo_2019.zip pubinfo_2021.zip pubinfo_2023.zip pubinfo_2025.zip
python -m influence.build_graph campaigns.db graph.db --stage stage.duckdb --behested BehestedPayments.xls \
    --bills bills.duckdb --nonprofits nonprofits_full.json --positions positions.duckdb --as-of YYYY-MM-DD
python -m influence.export_full graph.db bills.duckdb OUT nonprofits_full.json
```

- Nonprofits: every org in the graph found in the IRS Exempt Organizations master file (name match, city
  tie-break), with its latest e-filed 990/990-EZ/990-PF read from the GivingTuesday mirror or, for returns it
  lacks, straight from the IRS monthly zips by HTTP range request (Deflate64 needs `pip install inflate64`).
  Since Dec 2026 (PARSER 2) it also reads two earlier tax years (`history`), the money lines and yes/no answers
  of Parts IV, VI, VIII, IX and X (government grants, lobbying, officials' travel, fundraising fees, insider loans,
  diversion of assets, excess benefit, campaign activity, family ties, policies), Schedule O text for family ties
  and diversions, and Schedules C (payments to 527 political organizations), G (professional fundraisers and
  events), I (grants, with the recipient's state), L (insider deals and loans) and R (related organizations and
  the money moving between them). Returns are cached in IRS_DIR/xml.sqlite. Since about Dec 17 2026 most IRS zip
  batches answer with a redirect to a 404 page, so the GivingTuesday copy is the source; ProPublica's XML
  download answers scripts with a bot challenge and is not used.
- 990 links, loaded after every other source (so state vendors, grantees and 527 groups get theirs): officers
  (`employs`, people in the group's city), Schedule I grants, contractors and professional fundraisers (`paid`),
  related organizations (`related`) with Schedule R transfers as `grant` links, `paid_527` (Schedule C) and
  `insider_deal` (Schedule L). A group named on another's schedule is found by the EIN the filer gave, else by name.
- Bill positions: support/opposition lists parsed from every committee and floor analysis in the leginfo
  pubinfo archives (Word files), latest analysis wins, sponsor flag kept. Edge types `supported` / `opposed`.
- Export adds per-link notes (gift descriptions, behest purposes, expense category), spending totals by
  expense code (`so`/`si`), and a nonprofit profile (`np`) per entity.

### Federal, state-spending and city sources (Dec 10, later)

```
# Federal money (FEC bulk files for cycles 2020-2026; the national individual files are streamed and cut to CA rows)
scripts/fec_indiv.sh 2026   # and 2024, 2022, 2020: writes indiv_ca_YYYY.txt (needs sizes.txt, see the script)
python -m influence.stage_fec FEC_DIR fec.duckdb
# Federal lobbying for California clients (LDA.gov API, no key; resumable)
python -m influence.stage_lda fetch lda_raw && python -m influence.stage_lda stage lda_raw lda.duckdb
# IRS Section 527 political organizations (forms.irs.gov full data file, about 370 MB zipped)
python -m influence.stage_527 PolOrgsFullData.zip irs527.duckdb --since 2019
# State payments to vendors (Open FI$Cal monthly vendor files, downloaded one at a time and summed)
python -m influence.stage_fiscal MonthlyVendorTransactionPointer.csv fiscal.duckdb --from-fy 21
# San Francisco and Los Angeles ethics commission open data (Socrata CSV exports, see the module docstring)
python -m influence.stage_local LOCAL_DIR local.duckdb --calaccess stage.duckdb --since 2010

python -m influence.build_graph campaigns.db graph.db --stage stage.duckdb --behested BehestedPayments.xls \
    --bills bills.duckdb --nonprofits nonprofits_full.json --positions positions.duckdb \
    --fec fec.duckdb --lda lda.duckdb --irs527 irs527.duckdb --fiscal fiscal.duckdb --local local.duckdb --as-of YYYY-MM-DD
python -m influence.export_full graph.db bills.duckdb OUT nonprofits_full.json
```

New link types: `fed_gave` (FEC and IRS 527 contributions), `sponsors` (company or union -> its federal PAC),
`state_paid` (state department -> vendor, net per department and vendor). New entity kind `agency`
(state departments, Congress and federal agencies, LA city offices). Edges carry `n`, the number of
transactions summed into the row, because the bulk sources arrive pre-summed.

Inclusion rules, so the explorer gains the people that matter without millions of one-off names:
- FEC: every California contribution, deduplicated at the committee that kept it (ActBlue/WinRed conduit
  lines, memo entries and refunds dropped). People already in the graph keep all federal gifts ($200+ total);
  people new to it need $5,000+. Federal candidates for CA seats join a state candidate record only on an
  exact first and last name match (state candidates only, not officials).
- LDA: client -> firm fees per quarter (amendments replace originals), client -> federal bodies lobbied,
  firm -> lobbyist with the lobbyist's "covered position" (former government job). In-house spending goes
  into the company's description.
- IRS 527: groups based in CA or matching an org that gave $10,000+ to CA committees; donors $1,000+.
  Schedule A lines that are not donors (aggregate/threshold rows, "total contributions", member dues,
  "not a contribution" notes) are dropped.
- FI$Cal: net per department and vendor (reversals are booked under other categories); payments to other
  governments (counties, cities, school and special districts, courts, UC/CSU, transit and housing
  authorities, other departments) are always left out, since they are transfers rather than contracts;
  new vendors need $250,000+.
- Cities: committees that also file with the SOS are skipped (CAL-ACCESS has them); 497s dropped when the
  460 repeats them; agent (Schedule G) lines dropped to avoid double counting; new donors need $500+.
  San Francisco filings carry no election date, so a measure's year is the first election on or after
  the spending date; numbered measures in city filings are statewide propositions and are labeled so.


### Officers, awards, Form 700, more cities, slate mailers and newer patterns (Dec 10, evening)

```
# Committee officers, sponsors, controlling candidates and measure committees (Form 410), and Form 501 seats
python -m influence.stage_f410 dbwebexport.zip f410.duckdb --calaccess stage.duckdb
# State grant and loan awards (California Grants Portal CSVs from data.ca.gov)
python -m influence.stage_grants GRANTS_DIR grants.duckdb
# Federal awards to California recipients (USAspending.gov v2 API, no key; cached and resumable, 2 requests a second)
python3 -I influence/stage_usaspending.py fetch USA_RAW --years 2020-2026
python3 -I influence/stage_usaspending.py stage USA_RAW usaspending.duckdb
# Form 700 statements (FPPC portal Excel exports, one per agency search, saved as export_<search>.xlsx)
python -m influence.stage_f700 F700_RAW f700.duckdb
# Oakland (OakData) and City of San Diego (data.sandiego.gov) campaign filings, Oakland lobbying and behests
python -m influence.stage_cities fetch CITIES_RAW --only oak,sd
python -m influence.stage_cities CITIES_RAW cities.duckdb --calaccess stage.duckdb --since 2010 --only oak,sd
# Slate mailer organizations (Forms 401 and 498); --raw2 is a folder with S401_CD.TSV cleaned like CLEAN
python -m influence.stage_slate CLEAN slate.duckdb --stage stage.duckdb --raw2 S401_DIR --local local.duckdb \
    --cities cities.duckdb

python -m influence.build_graph campaigns.db graph.db --stage stage.duckdb ... --local local.duckdb \
    --grants grants.duckdb --cities cities.duckdb --usaspending usaspending.duckdb --f700 f700.duckdb \
    --f410 f410.duckdb --slate slate.duckdb --as-of YYYY-MM-DD
python -m influence.export_full graph.db bills.duckdb OUT nonprofits_full.json
# pattern finders: each writes OUT/patterns.KEY.json (they need OUT/ids.txt.gz from the export)
python -m influence.patterns_f410 graph.db OUT f410.duckdb                                  # of
python -m influence.patterns_awards graph.db OUT grants.duckdb fiscal.duckdb                # aw, awg
python -m influence.patterns_votes graph.db OUT bills.duckdb stage.duckdb positions.duckdb --leginfo LEGINFO   # ab, sp
python -m influence.patterns_people graph.db OUT bills.duckdb stage.duckdb positions.duckdb # rd
python -m influence.patterns_f700 graph.db OUT f700.duckdb                                  # f7
python -m influence.patterns_bills graph.db OUT bills.duckdb LEGINFO positions.duckdb       # ga
python -m influence.patterns_slate graph.db OUT slate.duckdb                                # sl
# then the older finders, which also fold the files above into patterns.json.gz, and the topic pages
python -m influence.patterns graph.db stage.duckdb OUT
python -m influence.topics graph.db stage.duckdb OUT
cp web/explorer.html OUT/index.html && cp web/flow.js web/leads.html OUT/
```

New link types (appended to `export_full.TYPES`; the explorer reads labels by type name from the manifest):
`officer` (person -> committee, Form 410 role), `awarded` (state department or federal agency -> recipient;
category says state grant or loan, federal contract, grant, loan or direct payment), `holds`, `income` and
`position` (Form 700: official -> company for holdings and positions, source -> official for income, loans and
paid travel; amounts are the low end of the reported range), and `slate_support` / `slate_oppose` (slate mailer
organization -> candidate or measure it listed; the note says who paid). Form 700 gifts load as `gift` with
category "Form 700 gift" or "Form 700 travel"; one the giver also reported as a lobbying expense keeps no amount
so totals are not counted twice. Slate placements load as `paid` with category "Slate mailer placement", only
where the payer's own reports do not already show the payment.

Not reachable from here: NetFile's public portal (the cities of Sacramento and Fresno, and Sacramento, Los Angeles,
Orange, Santa Clara and San Diego counties) answers scripts with a Cloudflare check; San Jose, Long Beach and Alameda County publish
no bulk data; San Diego city filings after April 2021 are in eFile-SD with no bulk export; OakData has no
Oakland filings for March-December 2025. Federal fiscal 2026 grants are incomplete at USAspending.

OakData's bulk CSV export (`/api/views/<id>/rows.csv`) answers 410 Gone since December 2026. `stage_cities.fetch` then
pages through the row API (`/resource/<id>.csv`) and writes the same layout: display-name headers in column order and
m/d/Y dates. On Dec 21 2026 that gave the same rows as the Dec 15 bulk files, plus the new ones.

### Staying current (Dec 11)

One script fetches the newest filings, restages them, rebuilds the graph and prepares the explorer files:

```
setsid nohup bash scripts/refresh.sh --out OUT > refresh.log 2>&1 &              # weekly sources, about an hour
setsid nohup bash scripts/refresh.sh --monthly --out OUT --snapshot DIR > refresh.log 2>&1 &
setsid nohup bash scripts/refresh.sh --rebuild --out OUT > rebuild.log 2>&1 &   # no downloads: graph onward, ~15 min
python3 scripts/plan_chunks.py OUT/pub WORK OUT.prev/pub   # WORK/chunkN.json (+ chunkN.remove.json): one publish call each
```

`--rebuild` is for a fix to a loader or finder after a refresh: it rebuilds the graph, export, lead lists and pages
from what is staged, and keeps the last refresh's `graph_prev.db` and `OUT.prev` as the base of `whatsnew.md`.

How often each source changes, and what the script does with it:

| Source | Updates | Refresh |
|---|---|---|
| CAL-ACCESS full export (campaign money, lobbying, Forms 410/401/498/501) | daily | every run (`scripts/clean_calaccess.py` streams the 34 tables out of the zip) |
| FPPC behested payments | when the FPPC posts | every run |
| Legislature bills, votes, analyses | daily during session | every run: the current session and the next one once it starts (December of even years); analyses only for those archives (`stage_analyses --update`) |
| SF and LA ethics (Socrata), Oakland (OakData) | daily | every run (`scripts/fetch_socrata.py --force`) |
| Budget earmarks (read from the same pubinfo archives) | with each budget bill | every run |
| IRS 527, Open FI$Cal (new months only), Grants Portal, LDA.gov (last and this year), IRS exempt-org files and 990 workups | monthly | `--monthly` |
| IRS automatic revocation list, LD-203 honorary payments, FPPC fines | monthly or slower | `--monthly` (FPPC: every search page again, about 20 minutes, then documents of new cases only; results seen before are kept in `known.tsv`) |
| FEC, USAspending, Form 700, San Diego city | by hand | FEC: `scripts/fec_indiv.sh` per cycle (10-20 GB streamed); USAspending: move `USA_RAW/cache` aside, then fetch with `--years`; Form 700: portal exports need a person; San Diego's open data stops in 2021 |

Each run ends with `REFRESH_OK` and writes `OUT/whatsnew.md` (`python -m influence.whatsnew OLD_GRAPH NEW_GRAPH NEW_OUT
[OLD_OUT]`): new or grown money ties since the previous build with their filing links, new state and federal
awards, bill counts per session, the bills drawing the most new lobbying clients and headline leads that are new
to the pattern lists. Chambers of commerce and the Bollinger firm are left out of it, and lines naming Anthropic
are labeled. `OUT/audit.txt` is `influence.audit --all` for the past 400 days (ActBlue and WinRed are left out:
their lines are dropped on purpose and counted at the committee the money was passed to).

`--snapshot DIR` saves the sources that are slow to rebuild (FEC with the candidate files LD-203 matching reads, LDA
with its raw pages, IRS 527, FI$Cal, grants, USAspending, Form 700 with its exports, the 990 workups, the LD-203 and
FPPC downloads, the staged revocation list, San Diego's city files and the bill positions) as
`DIR/influence-slow-sources.tar.gz.00`, `.01` and so on; `--restore DIR` unpacks it on a new machine before the run. Everything else is
fetched fresh each time. On a new machine there is no earlier graph, so that run has no `whatsnew.md` and keeps the
restored 990 workups and LD-203 stage even with `--monthly` (both match against the last build's graph).

Years follow the calendar: dates are accepted through next year (`normalize.LAST_YEAR`), FEC cycles run through
the one under way, and LDA, city and USAspending fetches default to the current year. Election-day lists include
2027-28 (`load_local`, `stage_cities`, `patterns_slate`, `stage_slate`).

### Earmarks, FPPC fines, revoked exemptions and LD-203 honors (Dec 15)

```
# Budget Act "legislative priorities" (Sec. 19.56 and later), item by item, from the pubinfo archives (about a minute)
python3 -I influence/stage_earmarks.py LEGINFO earmarks.duckdb
# FPPC enforcement cases that ended in a fine: search pages, then one document per case as text (first pass about
# 3 hours at one request every 2 seconds; later passes --refresh); never works around a block
python -m influence.stage_fppc fetch FPPC_RAW [--refresh]
python -m influence.stage_fppc stage FPPC_RAW fppc.duckdb
# IRS Automatic Revocation of Exemption List (47 MB zip), with the IRS master files for reinstatements
python3 -I influence/stage_revoked.py fetch REVOKED_RAW
python3 -I influence/stage_revoked.py stage REVOKED_RAW revoked.duckdb --master IRS_DIR
# LD-203 honorary, meeting, library and inaugural payments honoring California's members of Congress (LDA.gov API)
python -m influence.stage_ld203 fetch LD203_RAW
python -m influence.stage_ld203 stage LD203_RAW ld203.duckdb --fec fec.duckdb --fec-dir FEC_DIR --lda lda.duckdb \
    --graph graph.db

python -m influence.build_graph ... --earmarks earmarks.duckdb --revoked revoked.duckdb --ld203 ld203.duckdb \
    --fppc fppc.duckdb --as-of YYYY-MM-DD
python -m influence.patterns_earmarks graph.db OUT earmarks.duckdb bills.duckdb   # em
python -m influence.patterns_revoked graph.db OUT revoked.duckdb                  # rv
python -m influence.patterns_fines graph.db OUT fppc.duckdb                       # fn
python -m influence.patterns_nonprofits graph.db OUT nonprofits_full.json         # n5 nl nw nt
```

`patterns_nonprofits` lists nonprofits' payments to political organizations (n5), insider deals at groups that
also took public money or spent on politics (nl), warning signs groups reported about themselves (nw) and
officials' travel or entertainment beside the gifts on record (nt).

FPPC respondents come from each document's title or its RESPONDENT(S) field, split at commas and semicolons;
`stage_fppc.real_names` drops what is left over that is no respondent: form labels, roles, the city and state
under a name ('San Francisco, California'), 'c/o' lines, 'also known as' aliases and pieces of a committee name
('with major funding by ...'). `patterns_fines` leaves chamber and Bollinger committees out of its counts and rows.

New link types: `earmarked` (state department -> recipient, the earmark; note = purpose and Budget Act section,
filing id `budget:<leginfo bill_id>`), `fined` (FPPC -> respondent; the penalty on the first-named respondent,
filing id = the FPPC document), `revoked` (IRS -> organization, dated the day the exemption ended; the note says
how it was matched and any reinstatement; filing id `irs:revoked:<EIN>`) and `honored` (payer -> member of
Congress, LD-203 item; category = the payment kind, filing id = the LD-203 report). Each loader has `--check` to
test it against an existing graph through `influence.harness.graph_from`, which loads a built graph's entities
without its edges.

New lead lists: `em` budget earmarks after the recipient paid lobbyists or lobbied a Budget Act bill, gave to
sitting legislators or got behested payments, all within two years before (public bodies kept on their pages, left
out of the list); `rv` political money moved while a group's exemption was revoked (`load_revoked.leads`); `fn`
names fined in two or more FPPC cases, and fined people who are officers of three or more committees.

### More money and better links (Dec 25)

```bash
# City checkbooks (Los Angeles, San Francisco), public bonds (DebtWatch), the Governor's appointments, SF Form 126, the
# Attorney General's charity registry and fundraiser reports, IRS e-Postcards, FEC committee spending
python -m influence.stage_public fetch PUBLIC_RAW [--only bonds,la,sf,appts,ag,epostcard,fec]
python -m influence.stage_public stage PUBLIC_RAW public.duckdb --fec-dir FEC_DIR
# CAL-ACCESS loans, payments to influence (Forms 640, 630, 635-C) and sub-vendors (Schedule G); about a minute
python -m influence.stage_gaps stage CLEAN gaps.duckdb --stage stage.duckdb
# San Diego purchase orders and leases, SF Form 700s, contract approvals, behests and consultants, LA awards and housing
# loans, city ethics fines and public campaign money
python -m influence.stage_cities2 fetch RAW && python -m influence.stage_cities2 stage RAW cities2.duckdb
# State contracts of $1 million or more approved without bidding, outreach subcontractors
python -m influence.stage_state fetch RAW --only nobid,outreach && python -m influence.stage_state stage RAW state.duckdb
# Out-of-state donors to California's federal committees and money between federal committees (streams about 20 GB)
python -m influence.stage_federal2 fetch RAW --only transfers,donors && python -m influence.stage_federal2 stage RAW federal2.duckdb
```

`build_graph` takes them as `--public`, `--gaps`, `--cities2`, `--state2` and `--federal2`. New link types: `city_paid`
(San Diego: orders placed, not payments), `bond_work` (fees), `appointed`, `serves`, `raised_for`, `registry`,
`subcontract`, `family`, `loaned`, `passed_on`, `contracted`, `public_match`, `leases`, `staff_of`, `same_person`,
`staff_gave`.

Rules that keep money from being counted twice:
- `loaned` is never in gift totals. Loans on Forms 497, 461 and 496 used to load as gifts and payments; `gaps.loan_dupes`
  lists those lines and `load_calaccess` skips them. A forgiven loan is still on Schedule A as a gift, as the campaign files it.
- `passed_on` is the committee's payment to its consultant, one step later. `contracted` is a ceiling, not a payment. Neither
  counts in the explorer's ranking.
- Money between federal committees is reported by both sides: one side is loaded, less what the PAC and gift files hold.
- Known and not fixed: about 2,400 state donors' gifts to Los Angeles and San Francisco committees ($88 million) are in both
  the state and the city filings.

How names are joined (`influence/identity.py`, after every loader):
- Organizations whose names match once abbreviations, "Inc", "and affiliates" and one rare misspelling are set aside become
  one name. Two names with different tax ids stay apart, and so do two names with a direct payment, loan, grant or sponsor
  tie: joining those would erase the money between them.
- People are joined on the same name and employer, or a rare name, never on a common name alone.
- Separate legal bodies that belong together (a company and its PAC, a union and its locals, a city and its departments) get
  a `family` link instead, and the hub's page adds up what the family gave.
- `influence/ties.py` adds `same_person` (probable, never merged), `staff_of` (a lawmaker's staff, from gift reports) and
  `staff_gave` (three or more employees who gave $500 or more to one candidate). None carries an amount.
- Joined names stay findable: table `merged` and view `entity_keys` map every old key to the surviving id. Look names up
  there, not in `entities`.

A tax record listed under a cut-off name ("SAINT ALPHONSUS REGIONAL MEDI") now goes to the group's official name when
the tax id says who it is.

New lead lists (`influence/patterns_public.py`): `nb` no-bid contracts and political money, `sb` San Francisco contractors
who gave to city candidates, `cp` city vendors that gave to city campaigns, `bw` bond campaigns and bond work, `ap` appointees who
gave to the Governor, `rg` barred charities that still got money, `fr` fundraisers that kept most of the money.

The shards are packed with brotli (`adj/NNN.br85.txt`, unpacked by `web/brotli.js`), 23-31% smaller than gzip. The manifest
and every shard carry a build stamp, so a page left open during an update says to reload.

### Ten more official sources (Dec 25, second batch)

```bash
# X = health (Medicare owners, foreign agents), contractors (affordable housing credits), counties (Sacramento contracts,
# San Mateo County checkbook, cardrooms, tribal revenue sharing), credits (film, California Competes, school construction),
# pensions (CalPERS fund fees, placement agents), utilities (CPUC General Order 77-M reports)
python -m influence.stage_X fetch RAW/X && python -m influence.stage_X stage RAW/X NEXT/X.duckdb
```

Every stage writes one table, `ties`, in one shape; `influence/load_next.py` reads them all (`build_graph --next NEXT`) and
`influence/patterns_next.py` makes four lead lists (`tc`, `up`, `fa`, `ho`). New link types: `owns`, `facility_role`,
`credited`, `housing_credit`, `taken_back`, `fund_fees`, `utility_paid`.

- People in these files have no home city. Each is kept under the source's own number and never merged on a name alone; a
  donor of the same rare name gets a `same_person` link that says there is no city to check.
- `credited` and `contracted` are ceilings. `housing_credit` is a yearly figure for ten years. None is a payment.
- CPUC "AB 1167" vendor lines can repeat other lines, so they carry no amount (the note has the figure).
- San Mateo County and Sacramento vendors load at $10,000 or more when already in the map, $50,000 or more when new.
- The utilities' PDFs have blacked-out text that can still be copied. Never republish, index or back up the raw files: the
  snapshot holds only NEXT/*.duckdb.
- Not obtained: contractor owners (CSLB's site refuses the download) and union finances (the Labor Department's server
  leaves out a certificate; certificate checks stay on).
