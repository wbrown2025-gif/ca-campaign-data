#!/bin/bash
# Refresh the influence map from the newest public filings, rebuild it, and get the explorer files ready to publish.
#
#   bash scripts/refresh.sh [--monthly] [--rebuild] [--from-graph] [--restore DIR] [--snapshot DIR] [--data DIR] [--out DIR]
#
# Every run (weekly): the CAL-ACCESS full export (campaign money, lobbying, Form 410 officers, slate mailers), the
# FPPC behested payments file, the Legislature's bills, votes and committee analyses (newest sessions fetched again,
# older ones only when missing), budget earmarks (read from the same bill archives), San Francisco and Los Angeles
# ethics data, Oakland, what Los Angeles and San Francisco paid their vendors, public bond deals and the Governor's
# appointments.
# --monthly adds: IRS 527 political organizations, Open FI$Cal state payments (new months only), CA Grants Portal
# awards, federal lobbying (LDA.gov) for last year and this year, the IRS exempt-organization files, the IRS 990
# workups for every nonprofit in the graph, the IRS list of automatic revocations of tax exemption, federal
# lobbyists' LD-203 payments honoring California's members of Congress, and FPPC fines (every search page again,
# about 20 minutes; documents of new cases only), the Attorney General's charity registry and fundraiser reports, IRS
# e-Postcards and FEC committee spending, San Diego purchase orders, San Francisco Form 700s and contract approvals, Los
# Angeles awards, and state contracts approved without bidding.
# By hand, a few times a year (see README): FEC (scripts/fec_indiv.sh and influence.stage_federal2 stream 10-20 GB a cycle), USAspending (its
# cache keeps every response, so move USA_RAW/cache aside before refetching), Form 700 (portal exports need a person),
# San Diego city (its open data stops in 2021).
#
# --restore DIR: copy the slower sources from DIR/influence-slow-sources.tar.gz.NN when they are missing (a new machine).
# --snapshot DIR: after a good run, save the slower sources there (about 0.5 GB), so a later run can --restore them.
# --rebuild: no downloads or staging; rebuild the graph, export and pages from what is staged (after a fix to a
#   loader or finder). The last refresh's graph_prev.db and OUT.prev stay the base of whatsnew.md.
#
# --from-graph: like --rebuild, starting from a finished DATA/graph_new.db (built and checked by hand).
#
# Run it in the background (setsid nohup bash scripts/refresh.sh ... > refresh.log 2>&1 &); a full run takes about an
# hour. It ends with REFRESH_OK. OUT then holds the export, whatsnew.md (what changed since the last build), audit.txt
# (itemized lines against each committee's own totals) and OUT/pub, the files to publish
# (python3 scripts/plan_chunks.py OUT/pub WORK splits them into publish calls).
set -euo pipefail

REPO=$(cd "$(dirname "$0")/.." && pwd)
D=/home/user/data
OUT=/home/user/out
MONTHLY=0
REBUILD=0
FROMGRAPH=0
RESTORE=""
SNAPSHOT=""
while [ $# -gt 0 ]; do
  case "$1" in
    --monthly) MONTHLY=1 ;;
    --rebuild) REBUILD=1 ;;
    --from-graph) REBUILD=1; FROMGRAPH=1 ;;
    --restore) RESTORE=$2; shift ;;
    --snapshot) SNAPSHOT=$2; shift ;;
    --data) D=$2; shift ;;
    --out) OUT=$2; shift ;;
    *) echo "unknown option $1"; exit 2 ;;
  esac
  shift
done
cd "$REPO"
mkdir -p "$D"
step() { echo "== $1 $(date -u +%T)"; }
# download URL to FILE: written to FILE.part and renamed when complete, so a cut-off download never replaces a good file
get() { curl -fsSL --retry 4 --retry-delay 20 --max-time 3600 -A "Mozilla/5.0 (compatible; research data client)" \
          -o "$2.part" "$1" && mv "$2.part" "$2"; }
# move NEW over OLD once NEW exists (each stage step writes a .new file first)
swap() { [ -s "$1" ] && mv "$1" "$2"; }
# the same for a stage built from several downloads: keep the old one when the new one lost a table (a restored machine
# has the stage but not every raw file behind it)
swapdb() { python3 scripts/stage_complete.py "$1" "$2" && mv "$1" "$2"; }
SLOW="fec.duckdb lda.duckdb lda/raw irs527/irs527.duckdb fiscal/fiscal.duckdb grants/grants.duckdb
      usaspending/usaspending.duckdb f700/f700.duckdb f700/raw nonprofits_full.json
      fec/cn20 fec/cn22 fec/cn24 fec/cn26 fec/cn28 fec/cm20 fec/cm22 fec/cm24 fec/cm26 fec/cm28 ld203/raw ld203/ld203.duckdb fppc/raw fppc/fppc.duckdb
      revoked/revoked.duckdb cities/raw/san_diego positions.duckdb public/public.duckdb
      more/cities2.duckdb more/state.duckdb more/federal2.duckdb
      next/health.duckdb next/contractors.duckdb next/counties.duckdb next/credits.duckdb next/pensions.duckdb next/utilities.duckdb"

step "start (monthly=$MONTHLY, rebuild=$REBUILD)"
if [ -n "$RESTORE" ] && [ ! -s "$D/fec.duckdb" ]; then
  step "restore slower sources from $RESTORE"
  cat "$RESTORE"/influence-slow-sources.tar.gz.[0-9][0-9] | tar -xzf - -C "$D"
fi
[ -s "$D/campaigns.db" ] || gunzip -c campaigns.db.gz > "$D/campaigns.db"
for f in fec.duckdb lda.duckdb irs527/irs527.duckdb fiscal/fiscal.duckdb grants/grants.duckdb \
         usaspending/usaspending.duckdb f700/f700.duckdb nonprofits_full.json; do
  [ -s "$D/$f" ] || { echo "missing $D/$f: restore it (--restore) or stage it (README)"; exit 1; }
done

if [ "$REBUILD" = 1 ]; then
  ASOF=$(cat "$D/calaccess/export_date.txt")
  echo "rebuild only: staged data as of $ASOF"
else    # ---- downloads and staging, to the end of the monthly sources

# ---- CAL-ACCESS: the full export, refreshed daily by the Secretary of State
step "CAL-ACCESS download"
mkdir -p "$D/calaccess"
CA_URL=https://campaignfinance.cdn.sos.ca.gov/dbwebexport.zip
ASOF=$(date -u -d "$(curl -fsSI "$CA_URL" | tr -d '\r' | sed -n 's/^[Ll]ast-[Mm]odified: //p')" +%F)
get "$CA_URL" "$D/calaccess/dbwebexport.zip"
echo "$ASOF" > "$D/calaccess/export_date.txt"
echo "export dated $ASOF"
step "CAL-ACCESS clean"
rm -rf "$D/calaccess/CLEAN.new"
python3 -I scripts/clean_calaccess.py "$D/calaccess/dbwebexport.zip" "$D/calaccess/CLEAN.new"
rm -rf "$D/calaccess/CalAccess/CLEAN"
mkdir -p "$D/calaccess/CalAccess"
mv "$D/calaccess/CLEAN.new" "$D/calaccess/CalAccess/CLEAN"
CLEAN=$D/calaccess/CalAccess/CLEAN
step "CAL-ACCESS stage"
rm -f "$D/stage.new.duckdb"
python3 -m influence.stage_calaccess "$CLEAN" "$D/stage.new.duckdb"
swap "$D/stage.new.duckdb" "$D/stage.duckdb"
step "Form 410 and 501"
rm -f "$D/f410.new.duckdb"
python3 -m influence.stage_f410 "$D/calaccess/dbwebexport.zip" "$D/f410.new.duckdb" --calaccess "$D/stage.duckdb"
swap "$D/f410.new.duckdb" "$D/f410.duckdb"

# ---- FPPC behested payments
step "behested payments"
mkdir -p "$D/fppc"
get https://www.fppc.ca.gov/siteassets/documents/tad/published_800s/803/BehestedPayments.xls "$D/fppc/BehestedPayments.xls"

# ---- Legislature: the session under way, and the next one once it has started (December of even years)
step "bills"
mkdir -p "$D/leginfo"
Y=$(date -u +%Y); CUR=$(( Y % 2 ? Y : Y - 1 ))
FRESH=""
for S in $(seq 2019 2 $(( CUR + 2 ))); do
  Z="$D/leginfo/pubinfo_$S.zip"
  if [ "$S" -ge "$CUR" ] || [ ! -s "$Z" ]; then
    if curl -fsI "https://downloads.leginfo.legislature.ca.gov/pubinfo_$S.zip" > /dev/null; then
      get "https://downloads.leginfo.legislature.ca.gov/pubinfo_$S.zip" "$Z"
      FRESH="$FRESH $Z"
    else
      echo "pubinfo_$S.zip not published yet"
    fi
  fi
  if [ -s "$Z" ]; then
    rm -rf "$D/leginfo/$S.new"
    # exit status 11: a table this session's archive does not have yet
    unzip -q -o -j "$Z" BILL_TBL.dat BILL_VERSION_TBL.dat BILL_VERSION_AUTHORS_TBL.dat BILL_DETAIL_VOTE_TBL.dat \
      BILL_MOTION_TBL.dat BILL_SUMMARY_VOTE_TBL.dat LEGISLATOR_TBL.dat LOCATION_CODE_TBL.dat -d "$D/leginfo/$S.new" \
      || [ $? -eq 11 ]
    rm -rf "$D/leginfo/$S"
    mv "$D/leginfo/$S.new" "$D/leginfo/$S"
  fi
done
SESS=$(ls -d "$D"/leginfo/[0-9][0-9][0-9][0-9] | sort -r)
rm -f "$D/bills.new.duckdb"
python3 -m influence.stage_bills "$D/bills.new.duckdb" $SESS
swap "$D/bills.new.duckdb" "$D/bills.duckdb"
step "committee analyses (who supported and opposed each bill)"
rm -f "$D/positions.new.duckdb"
if [ -s "$D/positions.duckdb" ]; then   # about 6 minutes a session, so only the archives fetched again
  cp "$D/positions.duckdb" "$D/positions.new.duckdb"
  [ -n "$FRESH" ] && python3 -m influence.stage_analyses "$D/positions.new.duckdb" --update $FRESH
else
  python3 -m influence.stage_analyses "$D/positions.new.duckdb" $(ls "$D"/leginfo/pubinfo_*.zip | sort)
fi
swap "$D/positions.new.duckdb" "$D/positions.duckdb"
step "budget earmarks (the Budget Acts' legislative priorities, by recipient)"
mkdir -p "$D/earmarks"
rm -f "$D/earmarks/earmarks.new.duckdb"
python3 -I influence/stage_earmarks.py "$D/leginfo" "$D/earmarks/earmarks.new.duckdb"
swap "$D/earmarks/earmarks.new.duckdb" "$D/earmarks/earmarks.duckdb"

# ---- San Francisco and Los Angeles (Socrata), Oakland (OakData); San Diego's files are kept as they are
step "San Francisco and Los Angeles"
python3 -I scripts/fetch_socrata.py "$D/local" --force
rm -f "$D/local.new.duckdb"
python3 -m influence.stage_local "$D/local" "$D/local.new.duckdb" --calaccess "$D/stage.duckdb" --since 2010
swap "$D/local.new.duckdb" "$D/local.duckdb"
step "Oakland"
R=$D/cities/raw
mkdir -p "$R/_checks"
rm -rf "$R/oakland.prev" "$R/_checks/oakland.prev"
[ -d "$R/oakland" ] && mv "$R/oakland" "$R/oakland.prev"
[ -d "$R/_checks/oakland" ] && mv "$R/_checks/oakland" "$R/_checks/oakland.prev"
python3 -I -c "import sys; sys.path.insert(0, sys.argv[1]); from influence.stage_cities import main; main(sys.argv[2:])" \
  "$REPO" fetch "$R" --only oak
# (counted without ls: under pipefail an ls that finds nothing would stop the whole refresh here)
NEW_N=$(find "$R/oakland" -maxdepth 1 -name '*.csv' 2>/dev/null | wc -l || true)
OLD_N=$(find "$R/oakland.prev" -maxdepth 1 -name '*.csv' 2>/dev/null | wc -l || true)
if [ "$NEW_N" -lt "$OLD_N" ] || [ "$NEW_N" = 0 ]; then
  echo "Oakland download got $NEW_N of $OLD_N files: keeping the previous files"
  rm -rf "$R/oakland"; mv "$R/oakland.prev" "$R/oakland"
  rm -rf "$R/_checks/oakland"; [ -d "$R/_checks/oakland.prev" ] && mv "$R/_checks/oakland.prev" "$R/_checks/oakland"
fi
rm -rf "$R/oakland.prev" "$R/_checks/oakland.prev"
rm -f "$D/cities/cities.new.duckdb"
python3 -I -c "import sys; sys.path.insert(0, sys.argv[1]); from influence.stage_cities import main; main(sys.argv[2:])" \
  "$REPO" "$R" "$D/cities/cities.new.duckdb" --calaccess "$D/stage.duckdb" --since 2010 --only oak,sd
swap "$D/cities/cities.new.duckdb" "$D/cities/cities.duckdb"
step "slate mailers"
rm -f "$D/slate.new.duckdb"
python3 -m influence.stage_slate "$CLEAN" "$D/slate.new.duckdb" --stage "$D/stage.duckdb" --local "$D/local.duckdb" \
  --cities "$D/cities/cities.duckdb"
swap "$D/slate.new.duckdb" "$D/slate.duckdb"

# ---- city payments, bonds, appointments (weekly); the charity registry, e-Postcards and FEC spending (monthly)
step "public money: city payments, bond deals, appointments"
mkdir -p "$D/public/raw"
WHAT=bonds,la,sf,appts
if [ "$MONTHLY" = 1 ] || [ ! -s "$D/public/raw/epostcard.zip" ]; then WHAT=$WHAT,ag,epostcard,fec; fi
python3 -m influence.stage_public fetch "$D/public/raw" --only "$WHAT" || echo "some public files did not download: the older ones stay"
rm -f "$D/public/public.new.duckdb"
if python3 -m influence.stage_public stage "$D/public/raw" "$D/public/public.new.duckdb" --fec-dir "$D/fec"; then
  swapdb "$D/public/public.new.duckdb" "$D/public/public.duckdb" || true
else
  echo "staging the public files failed: keeping the last good stage"
fi

step "loans, payments to influence the state, sub-vendors"
mkdir -p "$D/more"
rm -f "$D/more/gaps.new.duckdb"
if python3 -m influence.stage_gaps stage "$CLEAN" "$D/more/gaps.new.duckdb" --stage "$D/stage.duckdb"; then
  swap "$D/more/gaps.new.duckdb" "$D/more/gaps.duckdb"
else
  echo "staging the loans failed: keeping the last good stage"
fi

# ---- monthly sources
if [ "$MONTHLY" = 1 ]; then
  step "San Diego orders, San Francisco Form 700s and approvals, Los Angeles awards; no-bid state contracts"
  mkdir -p "$D/more/cities2_raw" "$D/more/state_raw"
  python3 -m influence.stage_cities2 fetch "$D/more/cities2_raw" || echo "some city files did not download: the older ones stay"
  rm -f "$D/more/cities2.new.duckdb"
  if python3 -m influence.stage_cities2 stage "$D/more/cities2_raw" "$D/more/cities2.new.duckdb"; then
    swapdb "$D/more/cities2.new.duckdb" "$D/more/cities2.duckdb" || true
  fi
  python3 -m influence.stage_state fetch "$D/more/state_raw" --only nobid,outreach \
    || echo "the state contract files did not download: the older ones stay"
  rm -f "$D/more/state.new.duckdb"
  if python3 -m influence.stage_state stage "$D/more/state_raw" "$D/more/state.new.duckdb"; then
    swapdb "$D/more/state.new.duckdb" "$D/more/state.duckdb" || true
  fi

  step "IRS 527 political organizations"
  mkdir -p "$D/irs527"
  get https://forms.irs.gov/app/pod/dataDownload/fullData "$D/irs527/PolOrgsFullData.zip"
  rm -f "$D/irs527/irs527.new.duckdb"
  python3 -m influence.stage_527 "$D/irs527/PolOrgsFullData.zip" "$D/irs527/irs527.new.duckdb" --since 2019
  swap "$D/irs527/irs527.new.duckdb" "$D/irs527/irs527.duckdb"

  step "Open FI\$Cal state payments (months not yet read)"
  get https://adwoutputfilesadlsstore.blob.core.windows.net/transparency/MonthlyVendorTransactionPointer/MonthlyVendorTransactionPointer.csv \
    "$D/fiscal/MonthlyVendorTransactionPointer.csv"
  python3 -m influence.stage_fiscal "$D/fiscal/MonthlyVendorTransactionPointer.csv" "$D/fiscal/fiscal.duckdb" --from-fy 21 \
    --tmp "$D/fiscal/tmp"

  step "CA Grants Portal awards"
  mkdir -p "$D/grants/new"
  get "https://data.ca.gov/api/3/action/package_search?q=california-grants-portal&rows=50" "$D/grants/pkgs.json"
  python3 -I - "$D/grants/pkgs.json" "$D/grants/new" <<'EOF'
import json, os, re, subprocess, sys
pk, out = sys.argv[1:3]
for p in json.load(open(pk))["result"]["results"]:
    for r in p.get("resources", []):
        url = r.get("url") or ""
        name = url.rsplit("/", 1)[-1]
        if re.fullmatch(r"(grant-awards-fiscal-year-\d{4}-\d{4}|california-grants-portal-data)\.csv", name) \
                and url.startswith("https://") and ".data.ca.gov/" in url:
            dest = os.path.join(out, name)
            subprocess.run(["curl", "-fsSL", "--retry", "4", "-o", dest + ".part", url], check=True)
            os.replace(dest + ".part", dest)
            print(name, os.path.getsize(dest))
EOF
  if [ -s "$D/grants/new/california-grants-portal-data.csv" ]; then
    mv "$D"/grants/new/*.csv "$D/grants/"
    rm -f "$D/grants/grants.new.duckdb"
    python3 -m influence.stage_grants "$D/grants" "$D/grants/grants.new.duckdb"
    swap "$D/grants/grants.new.duckdb" "$D/grants/grants.duckdb"
  fi

  step "federal lobbying (LDA.gov), last year and this year"
  python3 -m influence.stage_lda fetch "$D/lda/raw" --years "$(( Y - 1 ))-$Y"
  rm -f "$D/lda.new.duckdb"
  python3 -m influence.stage_lda stage "$D/lda/raw" "$D/lda.new.duckdb"
  swap "$D/lda.new.duckdb" "$D/lda.duckdb"

  step "IRS exempt-organization files and 990 workups"
  mkdir -p "$D/irs"
  for n in 1 2 3 4; do get "https://www.irs.gov/pub/irs-soi/eo$n.csv" "$D/irs/eo$n.csv" || echo "kept the older eo$n.csv"; done
  for y in $(seq $(( Y - 3 )) "$Y"); do
    get "https://apps.irs.gov/pub/epostcard/990/xml/$y/index_$y.csv" "$D/irs/index_$y.csv" || echo "no index for $y yet"
  done
  # the graph from the last build already has every organization this build will (new grantees included); on a
  # new machine there is none yet, so the restored workups stay until the next monthly run
  if [ -s "$D/graph.db" ]; then
    python3 -m influence.nonprofits_bulk "$D/graph.db" "$D/irs" "$D/nonprofits_full.new.json"
    swap "$D/nonprofits_full.new.json" "$D/nonprofits_full.json"
  else
    echo "no graph yet: keeping the restored 990 workups"
  fi

  step "IRS automatic revocations of tax exemption"
  mkdir -p "$D/revoked/raw"
  get https://apps.irs.gov/pub/epostcard/data-download-revocation.zip "$D/revoked/raw/data-download-revocation.zip"
  rm -f "$D/revoked/revoked.new.duckdb"
  python3 -I influence/stage_revoked.py stage "$D/revoked/raw" "$D/revoked/revoked.new.duckdb" --master "$D/irs"
  swap "$D/revoked/revoked.new.duckdb" "$D/revoked/revoked.duckdb"

  step "federal lobbyists' LD-203 payments honoring California's members of Congress"
  python3 -m influence.stage_ld203 fetch "$D/ld203/raw" || echo "LD-203 fetch stopped early: staging what is on disk"
  if [ -s "$D/graph.db" ]; then           # members are matched against the last build's graph
    rm -f "$D/ld203/ld203.new.duckdb"
    python3 -m influence.stage_ld203 stage "$D/ld203/raw" "$D/ld203/ld203.new.duckdb" --fec "$D/fec.duckdb" \
      --fec-dir "$D/fec" --lda "$D/lda.duckdb" --graph "$D/graph.db"
    swap "$D/ld203/ld203.new.duckdb" "$D/ld203/ld203.duckdb"
  else
    echo "no graph yet: keeping the restored LD-203 stage"
  fi

  step "FPPC fines"
  # a fetch started by hand (the first pass takes hours) finishes first: two at once would fetch the same cases
  while pgrep -f "^python3 -m influence.stage_fppc fetch" > /dev/null; do echo "waiting for a running FPPC fetch"; sleep 120; done
  # the search is read again from page 1 (new cases land anywhere in its order); results seen before are kept
  python3 -m influence.stage_fppc fetch "$D/fppc/raw" --refresh \
    || echo "FPPC fetch stopped early (see $D/fppc/raw/fetch.log): staging what is on disk"
  rm -f "$D/fppc/fppc.new.duckdb"
  python3 -m influence.stage_fppc stage "$D/fppc/raw" "$D/fppc/fppc.new.duckdb"
  swap "$D/fppc/fppc.new.duckdb" "$D/fppc/fppc.duckdb"
fi

if [ "$MONTHLY" = 1 ]; then
  step "tax credits, pensions, utilities, health owners, more local money"
  mkdir -p "$D/next/raw"
  for x in health contractors counties credits pensions utilities; do
    python3 -m "influence.stage_$x" fetch "$D/next/raw/$x" || { echo "$x: fetch failed, keeping the last stage"; continue; }
    rm -f "$D/next/$x.new.duckdb"
    python3 -m "influence.stage_$x" stage "$D/next/raw/$x" "$D/next/$x.new.duckdb" \
      $([ "$x" = health ] && echo --graph "$D/graph.db") \
      && swapdb "$D/next/$x.new.duckdb" "$D/next/$x.duckdb" || echo "$x: stage failed, keeping the last one"
  done
fi

fi      # ---- end of downloads and staging

# sources added in December 2026 load when they have been staged (a monthly run stages them)
EXTRA=()
for x in "--earmarks earmarks/earmarks.duckdb" "--revoked revoked/revoked.duckdb" "--ld203 ld203/ld203.duckdb" \
         "--fppc fppc/fppc.duckdb" "--public public/public.duckdb" \
         "--gaps more/gaps.duckdb" "--cities2 more/cities2.duckdb" "--state2 more/state.duckdb" "--federal2 more/federal2.duckdb"; do
  set -- $x
  if [ -s "$D/$2" ]; then EXTRA+=("$1" "$D/$2"); else echo "no $D/$2 yet: building without it"; fi
done

[ -d "$D/next" ] && EXTRA+=(--next "$D/next") || echo "no $D/next yet: building without it"

# ---- rebuild: graph -> industry tags -> swap -> export -> pattern finders -> patterns -> topics -> pages
step "graph"
if [ "$FROMGRAPH" = 0 ]; then
rm -f "$D/graph_new.db"
python3 -m influence.build_graph "$D/campaigns.db" "$D/graph_new.db" --stage "$D/stage.duckdb" \
  --behested "$D/fppc/BehestedPayments.xls" --bills "$D/bills.duckdb" --nonprofits "$D/nonprofits_full.json" \
  --positions "$D/positions.duckdb" --fec "$D/fec.duckdb" --lda "$D/lda.duckdb" --irs527 "$D/irs527/irs527.duckdb" \
  --fiscal "$D/fiscal/fiscal.duckdb" --local "$D/local.duckdb" --grants "$D/grants/grants.duckdb" \
  --cities "$D/cities/cities.duckdb" --usaspending "$D/usaspending/usaspending.duckdb" --f700 "$D/f700/f700.duckdb" \
  --f410 "$D/f410.duckdb" --slate "$D/slate.duckdb" ${EXTRA[@]+"${EXTRA[@]}"} --as-of "$ASOF"
fi
step "industry tags"
python3 -m influence.industries "$D/graph_new.db" "$D/stage.duckdb" "$D/lda.duckdb" "$D/nonprofits_full.json" \
  "$D/calaccess/dbwebexport.zip"
if [ "$REBUILD" = 0 ]; then
  rm -f "$D/graph_prev.db"
  [ -s "$D/graph.db" ] && mv "$D/graph.db" "$D/graph_prev.db"
fi
mv "$D/graph_new.db" "$D/graph.db"
step "export"
if [ "$REBUILD" = 0 ]; then
  rm -rf "$OUT.prev"
  [ -d "$OUT" ] && mv "$OUT" "$OUT.prev"
else
  rm -rf "$OUT"
fi
INFLUENCE_MEM=6GB python3 -m influence.export_full "$D/graph.db" "$D/bills.duckdb" "$OUT" "$D/nonprofits_full.json"
# the newer finders write OUT/patterns.KEY.json and influence.patterns folds them in; a failure is logged, not fatal
# (three at a time: each writes its own files and reads the graph only)
run() {
  while [ "$(jobs -rp | wc -l)" -ge 3 ]; do wait -n || true; done
  { echo "== finder $1 $(date -u +%T)"; "${@:2}" || echo "PATTERN_FAIL $1"; } &
}
mkdir -p /tmp/pb
run of python3 -m influence.patterns_f410 "$D/graph.db" "$OUT" "$D/f410.duckdb"
run aw python3 -m influence.patterns_awards "$D/graph.db" "$OUT" "$D/grants/grants.duckdb" "$D/fiscal/fiscal.duckdb"
run ab python3 -m influence.patterns_votes "$D/graph.db" "$OUT" "$D/bills.duckdb" "$D/stage.duckdb" "$D/positions.duckdb" \
  --leginfo "$D/leginfo"
run rd python3 -m influence.patterns_people "$D/graph.db" "$OUT" "$D/bills.duckdb" "$D/stage.duckdb" "$D/positions.duckdb"
run f7 python3 -m influence.patterns_f700 "$D/graph.db" "$OUT" "$D/f700/f700.duckdb"
run ga env TMPDIR=/tmp/pb nice -n 10 python3 -m influence.patterns_bills "$D/graph.db" "$OUT" "$D/bills.duckdb" \
  "$D/leginfo" "$D/positions.duckdb"
run sl python3 -m influence.patterns_slate "$D/graph.db" "$OUT" "$D/slate.duckdb"
[ -s "$D/earmarks/earmarks.duckdb" ] && run em python3 -m influence.patterns_earmarks "$D/graph.db" "$OUT" \
  "$D/earmarks/earmarks.duckdb" "$D/bills.duckdb"
[ -s "$D/revoked/revoked.duckdb" ] && run rv python3 -m influence.patterns_revoked "$D/graph.db" "$OUT" \
  "$D/revoked/revoked.duckdb"
[ -s "$D/fppc/fppc.duckdb" ] && run fi python3 -m influence.patterns_fines "$D/graph.db" "$OUT" "$D/fppc/fppc.duckdb"
[ -s "$D/nonprofits_full.json" ] && run np python3 -m influence.patterns_nonprofits "$D/graph.db" "$OUT" \
  "$D/nonprofits_full.json"
[ -s "$D/public/public.duckdb" ] && run pm python3 -m influence.patterns_public "$D/graph.db" "$OUT" "$D/public/public.duckdb"
[ -d "$D/next" ] && run nx python3 -m influence.patterns_next "$D/graph.db" "$OUT"
wait
step "patterns and topics"
python3 -m influence.patterns "$D/graph.db" "$D/stage.duckdb" "$OUT"
python3 -m influence.topics "$D/graph.db" "$D/stage.duckdb" "$OUT"
step "audit, what's new, pages"
python3 -m influence.audit "$D/stage.duckdb" --all --since "$(date -u -d "$ASOF -400 days" +%F)" > "$OUT/audit.txt" 2>&1 \
  || echo "audit failed (see $OUT/audit.txt)"
tail -1 "$OUT/audit.txt" || true
if [ -s "$D/graph_prev.db" ]; then
  python3 -m influence.whatsnew "$D/graph_prev.db" "$D/graph.db" "$OUT" $([ -d "$OUT.prev" ] && echo "$OUT.prev")
fi
if command -v node > /dev/null; then python3 -m pytest -q tests/test_pages.py || { echo "PAGE_FAIL: a page script does not parse"; exit 1; }; fi
cp web/explorer.html "$OUT/index.html"
cp web/flow.js web/names.js web/brotli.js web/leads.html "$OUT/"
bash scripts/to_b64.sh "$OUT" "$OUT/pub"

if [ -n "$SNAPSHOT" ]; then
  step "snapshot the slower sources to $SNAPSHOT"
  mkdir -p "$SNAPSHOT"
  # in parts: the project folder refuses a file over about 500 MB
  rm -f "$SNAPSHOT"/influence-slow-sources.tar.gz.new.*
  (cd "$D" && tar -czf - $(for f in $SLOW; do [ -e "$f" ] && echo "$f"; done)) \
    | split -b 300M -d -a 2 - "$SNAPSHOT/influence-slow-sources.tar.gz.new."
  rm -f "$SNAPSHOT"/influence-slow-sources.tar.gz "$SNAPSHOT"/influence-slow-sources.tar.gz.[0-9][0-9]
  for f in "$SNAPSHOT"/influence-slow-sources.tar.gz.new.*; do mv "$f" "${f/.new./.}"; done
  ls -la "$SNAPSHOT"/influence-slow-sources.tar.gz.*
fi
echo "REFRESH_OK $(date -u +%T) as of $ASOF"
