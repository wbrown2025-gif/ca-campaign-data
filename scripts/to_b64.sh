#!/bin/bash
# Turn an export folder (gzip files) into the folder to publish: text copies, which the artifact host accepts
# (it refuses .gz files): the shards packed with brotli (about a quarter smaller than gzip; the page unpacks them with
# web/brotli.js) and written as base85, base64 gzip for the rest; plus the explorer's own pages. About 7 minutes on
# four cores. Without the brotli package the shards stay gzip (.b85.txt), which the page reads too.
#   bash scripts/to_b64.sh OUT OUT/pub
set -e
src=$1; dst=$2
PUB_LIMIT_MIB=${PUB_LIMIT_MIB:-250}
rm -rf "$dst"; mkdir -p "$dst/adj"
cp "$src/manifest.json" "$dst/"
# Every gzip file is first squeezed again with libdeflate at its top level (still plain gzip, 6-10% smaller than
# gzip -9; skipped when the deflate package is missing), then written as text: base85 for the shards (a quarter
# bigger than the gzip file where base64 is a third), base64 for the rest, which the pages decode.
python3 -c "import deflate" 2>/dev/null || pip install -q deflate 2>/dev/null || echo "no libdeflate: the copies stay at gzip -9 size"
python3 -c "import brotli" 2>/dev/null || pip install -q brotli 2>/dev/null || echo "no brotli: the shards stay gzip"
python3 - "$src" "$dst" <<'PY'
import base64, gzip, json, os, sys
from concurrent.futures import ProcessPoolExecutor
try:
    import deflate
except ImportError:
    deflate = None
try:
    import brotli
except ImportError:
    brotli = None
src, dst = sys.argv[1:3]
jobs = []
if os.path.isdir(os.path.join(src, "names")):      # the split names the pages load (h0, h1, cNN)
    os.makedirs(os.path.join(dst, "names"), exist_ok=True)
    jobs += [(os.path.join(src, "names", f), os.path.join(dst, "names", f[:-len(".txt.gz")] + ".b64.txt"), "b64")
             for f in sorted(os.listdir(os.path.join(src, "names"))) if f.endswith(".txt.gz")]
else:                                                # an older export: one names file
    jobs.append((os.path.join(src, "names.txt.gz"), os.path.join(dst, "names.b64.txt"), "b64"))
for x in ("patterns", "topics"):
    if os.path.exists(os.path.join(src, f"{x}.json.gz")):
        jobs.append((os.path.join(src, f"{x}.json.gz"), os.path.join(dst, f"{x}.b64.txt"), "b64"))
jobs += [(os.path.join(src, "adj", f), os.path.join(dst, "adj", f[:-len(".json.gz")] + (".br85.txt" if brotli else ".b85.txt")), "br85" if brotli else "b85")
         for f in sorted(os.listdir(os.path.join(src, "adj"))) if f.endswith(".json.gz")]

def one(job):
    i, o, enc = job
    data = open(i, "rb").read()
    if enc == "br85":
        data = brotli.compress(gzip.decompress(data), quality=11, lgwin=24)
    elif deflate is not None:
        smaller = deflate.gzip_compress(gzip.decompress(data), 12)
        if len(smaller) < len(data):
            data = smaller
    with open(o, "wb") as f:
        f.write(base64.b85encode(data) if enc != "b64" else base64.b64encode(data))
    return len(data)

with ProcessPoolExecutor(max_workers=os.cpu_count() or 2) as ex:
    sizes = list(ex.map(one, jobs, chunksize=1))
if brotli:      # tells the page which copies this folder holds
    m = json.load(open(os.path.join(dst, "manifest.json")))
    m["pack"] = "br85"
    json.dump(m, open(os.path.join(dst, "manifest.json"), "w"), separators=(",", ":"))
print(f"{len(jobs)} files, {sum(sizes) / 2**20:.1f} MiB compressed" + ("" if deflate else " (gzip -9; libdeflate missing)"))
PY
cp "$src/index.html" "$dst/index.html"
for x in flow.js names.js brotli.js leads.html; do [ -f "$src/$x" ] && cp "$src/$x" "$dst/$x"; done
du -sh "$dst"; ls "$dst/adj" | wc -l
# the host's limit is 256 MiB for everything in one version; stop here, before anything is published, when over
total=$(du -sb "$dst" | cut -f1)
limit=$((PUB_LIMIT_MIB * 1048576))
echo "publish size: $((total / 1048576)) MiB of the ${PUB_LIMIT_MIB} MiB allowed here (the host's cap is 256 MiB)"
if [ "$total" -gt "$limit" ]; then echo "TOO_BIG: $dst is over ${PUB_LIMIT_MIB} MiB; trim the export before publishing" >&2; exit 3; fi
