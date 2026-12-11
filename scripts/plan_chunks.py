"""Split the folder to publish into publish calls under the per-call limits (64 MiB and 256 files a call).

    python3 scripts/plan_chunks.py OUT/pub WORK_DIR

Writes WORK_DIR/chunk0.json, chunk1.json, ...: each a list of {"as": served path, "path": file on disk} for one
publish_files call. The data shards go first and the page files last (patterns, topics, names, flow.js,
leads.html, manifest.json, index.html), so a page never goes live before the data it reads.
"""
import json
import os
import sys

root, work = sys.argv[1:3]
LIMIT = 60 * 1024 * 1024
os.makedirs(work, exist_ok=True)
adj = sorted(os.listdir(os.path.join(root, "adj")))
chunks, cur, size = [], [], 0
for f in adj:
    p = os.path.join(root, "adj", f)
    s = os.path.getsize(p)
    if cur and (size + s > LIMIT or len(cur) >= 250):
        chunks.append(cur)
        cur, size = [], 0
    cur.append({"as": f"adj/{f}", "path": p})
    size += s
if cur:
    chunks.append(cur)
last = [{"as": n, "path": os.path.join(root, n)}
        for n in ("patterns.b64.txt", "topics.b64.txt", "names.b64.txt", "flow.js", "leads.html", "manifest.json", "index.html")
        if os.path.exists(os.path.join(root, n))]
lsize = sum(os.path.getsize(x["path"]) for x in last)
# the page files ride with the last shard call when they fit
if chunks and sum(os.path.getsize(x["path"]) for x in chunks[-1]) + lsize <= LIMIT and len(chunks[-1]) + len(last) <= 256:
    chunks[-1] += last
else:
    chunks.append(last)
for i, c in enumerate(chunks):
    with open(os.path.join(work, f"chunk{i}.json"), "w") as f:
        json.dump(c, f)
    print(i, len(c), round(sum(os.path.getsize(x["path"]) for x in c) / 2**20, 1), "MiB")
