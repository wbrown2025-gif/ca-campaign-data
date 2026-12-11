#!/bin/bash
# Turn an export folder (gzip files) into the folder to publish: base64 text copies, which the artifact host accepts
# (it refuses .gz files), plus the explorer's own pages.
#   bash scripts/to_b64.sh OUT OUT/pub
set -e
src=$1; dst=$2
rm -rf "$dst"; mkdir -p "$dst/adj"
cp "$src/manifest.json" "$dst/"
base64 -w0 "$src/names.txt.gz" > "$dst/names.b64.txt"
for x in patterns topics; do [ -f "$src/$x.json.gz" ] && base64 -w0 "$src/$x.json.gz" > "$dst/$x.b64.txt"; done
for f in "$src"/adj/*.json.gz; do b=$(basename "$f" .json.gz); base64 -w0 "$f" > "$dst/adj/$b.b64.txt"; done
cp "$src/index.html" "$dst/index.html"
for x in flow.js leads.html; do [ -f "$src/$x" ] && cp "$src/$x" "$dst/$x"; done
du -sh "$dst"; ls "$dst/adj" | wc -l
