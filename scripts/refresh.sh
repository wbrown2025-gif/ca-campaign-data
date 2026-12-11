#!/bin/bash
# Refresh the influence map from the newest public filings, rebuild it, and get the explorer files ready to publish.
#
#   bash scripts/refresh.sh [--monthly] [--restore DIR] [--snapshot DIR] [--data DIR] [--out DIR]
#
# Every run (weekly): the CAL-ACCESS full export (campaign money, lobbying, Form 410 officers, slate mailers), the
# FPPC behested payments file, the Legislature's bills, votes and committee analyses (newest sessions fetched again,
# older ones only when missing), San Francisco and Los Angeles ethics data, and Oakland.
# --monthly adds: IRS 527 political organizations, Open FI$Cal state payments (new months only), CA Grants Portal
# awards, federal lobbying (LDA.gov) for last year and this year, the IRS exempt-organization files, and the IRS 990
# workups for every nonprofit in the graph.
# By hand, a few times a year (see README): FEC (scripts/fec_indiv.sh streams 10-20 GB a cycle), USAspending (its
# cache keeps every response, so move USA_RAW/cache aside before refetching), Form 700 (portal exports need a person),
# San Diego city (its open data stops in 2021).
#
# --restore DIR: copy the slower sources from DIR/influence-slow-sources.tar.gz when they are missing (a new machine).
# --snapshot DIR: after a good run, save the slower sources there (about 0.5 GB), so a later run can --restore them.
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
RESTORE=""
SNAPSHOT=""
while [ $# -gt 0 ]; do
  case "$1" in
    --monthly) MONTHLY=1 ;;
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
SLOW="fec.duckdb lda.duckdb lda/raw irs527/irs527.duckdb fiscal/fiscal.duckdb grants/grants.duckdb
      usaspending/usaspending.duckdb f700/f700.duckdb f700/raw nonprofits_full.json"

step "start (monthly=$MONTHLY)"
if [ -n "$RESTORE" ] && [ ! -s "$D/fec.duckdb" ]; then
  step "restore slower sources from $RESTORE"
  tar -xzf "$RESTORE/influence-slow-sources.tar.gz" -C "$D"
fi
[ -s "$D/campaigns.db" ] || gunzip -c campaigns.db.gz > "$D/campaigns.db"
for f in fec.duckdb lda.duckdb irs527/irs527.duckdb fiscal/fiscal.duckdb grants/grants.duckdb \
         usaspending/usaspending.duckdb f700/f700.duckdb nonprofits_full.json; do
  [ -s "$D/$f" ] || { echo "missing $D/$f: restore it (--restore) or stage it (README)"; exit 1; }
done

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
NEW_N=$(ls "$R"/oakland/*.csv 2>/dev/null | wc -l); OLD_N=$(ls "$R"/oakland.prev/*.csv 2>/dev/null | wc -l)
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

# ---- monthly sources
if [ "$MONTHLY" = 1 ]; then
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
  # the graph from the last build already has every organization this build will (new grantees included)
  python3 -m influence.nonprofits_bulk "$D/graph.db" "$D/irs" "$D/nonprofits_full.new.json"
  swap "$D/nonprofits_full.new.json" "$D/nonprofits_full.json"
fi

# ---- rebuild: graph -> industry tags -> swap -> export -> pattern finders -> patterns -> topics -> pages
step "graph"
rm -f "$D/graph_new.db"
python3 -m influence.build_graph "$D/campaigns.db" "$D/graph_new.db" --stage "$D/stage.duckdb" \
  --behested "$D/fppc/BehestedPayments.xls" --bills "$D/bills.duckdb" --nonprofits "$D/nonprofits_full.json" \
  --positions "$D/positions.duckdb" --fec "$D/fec.duckdb" --lda "$D/lda.duckdb" --irs527 "$D/irs527/irs527.duckdb" \
  --fiscal "$D/fiscal/fiscal.duckdb" --local "$D/local.duckdb" --grants "$D/grants/grants.duckdb" \
  --cities "$D/cities/cities.duckdb" --usaspending "$D/usaspending/usaspending.duckdb" --f700 "$D/f700/f700.duckdb" \
  --f410 "$D/f410.duckdb" --slate "$D/slate.duckdb" --as-of "$ASOF"
step "industry tags"
python3 -m influence.industries "$D/graph_new.db" "$D/stage.duckdb" "$D/lda.duckdb" "$D/nonprofits_full.json" \
  "$D/calaccess/dbwebexport.zip"
rm -f "$D/graph_prev.db"
[ -s "$D/graph.db" ] && mv "$D/graph.db" "$D/graph_prev.db"
mv "$D/graph_new.db" "$D/graph.db"
step "export"
rm -rf "$OUT.prev"
[ -d "$OUT" ] && mv "$OUT" "$OUT.prev"
INFLUENCE_MEM=6GB python3 -m influence.export_full "$D/graph.db" "$D/bills.duckdb" "$OUT" "$D/nonprofits_full.json"
# the newer finders write OUT/patterns.KEY.json and influence.patterns folds them in; a failure is logged, not fatal
run() { echo "== finder $1 $(date -u +%T)"; "${@:2}" || echo "PATTERN_FAIL $1"; }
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
cp web/explorer.html "$OUT/index.html"
cp web/flow.js web/leads.html "$OUT/"
bash scripts/to_b64.sh "$OUT" "$OUT/pub"

if [ -n "$SNAPSHOT" ]; then
  step "snapshot the slower sources to $SNAPSHOT"
  mkdir -p "$SNAPSHOT"
  (cd "$D" && tar -czf "$SNAPSHOT/influence-slow-sources.tar.gz.part" $(for f in $SLOW; do [ -e "$f" ] && echo "$f"; done))
  mv "$SNAPSHOT/influence-slow-sources.tar.gz.part" "$SNAPSHOT/influence-slow-sources.tar.gz"
  ls -la "$SNAPSHOT/influence-slow-sources.tar.gz"
fi
echo "REFRESH_OK $(date -u +%T) as of $ASOF"
