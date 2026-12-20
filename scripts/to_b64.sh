#!/bin/bash
# Turn an export folder (gzip files) into the folder to publish: text copies, which the artifact host accepts
# (it refuses .gz files): base85 for the shards, base64 for the rest; plus the explorer's own pages.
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
python3 - "$src" "$dst" <<'PY'
import base64, gzip, os, sys
from concurrent.futures import ProcessPoolExecutor
try:
    import deflate
except ImportError:
    deflate = None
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
jobs += [(os.path.join(src, "adj", f), os.path.join(dst, "adj", f[:-len(".json.gz")] + ".b85.txt"), "b85")
         for f in sorted(os.listdir(os.path.join(src, "adj"))) if f.endswith(".json.gz")]

def one(job):
    i, o, enc = job
    data = open(i, "rb").read()
    if deflate is not None:
        smaller = deflate.gzip_compress(gzip.decompress(data), 12)
        if len(smaller) < len(data):
            data = smaller
    with open(o, "wb") as f:
        f.write(base64.b85encode(data) if enc == "b85" else base64.b64encode(data))
    return len(data)

with ProcessPoolExecutor(max_workers=os.cpu_count() or 2) as ex:
    sizes = list(ex.map(one, jobs, chunksize=4))
print(f"{len(jobs)} files, {sum(sizes) / 2**20:.1f} MiB compressed" + ("" if deflate else " (gzip -9; libdeflate missing)"))
PY
cp "$src/index.html" "$dst/index.html"
for x in flow.js names.js leads.html; do [ -f "$src/$x" ] && cp "$src/$x" "$dst/$x"; done
du -sh "$dst"; ls "$dst/adj" | wc -l
# the host's limit is 256 MiB for everything in one version; stop here, before anything is published, when over
total=$(du -sb "$dst" | cut -f1)
limit=$((PUB_LIMIT_MIB * 1048576))
echo "publish size: $((total / 1048576)) MiB of the ${PUB_LIMIT_MIB} MiB allowed here (the host's cap is 256 MiB)"
if [ "$total" -gt "$limit" ]; then echo "TOO_BIG: $dst is over ${PUB_LIMIT_MIB} MiB; trim the export before publishing" >&2; exit 3; fi
