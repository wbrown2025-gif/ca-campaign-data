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
two names. The artifact host only serves text types, so the published copy stores each .gz file
base64-encoded as .b64.txt (`base64 -w0 f.json.gz > f.b64.txt`); the page decodes either form.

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

