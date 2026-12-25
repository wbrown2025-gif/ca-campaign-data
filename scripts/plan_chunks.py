"""Split the folder to publish into publish calls under the per-call limits.

    python3 scripts/plan_chunks.py OUT/pub WORK_DIR [PREVIOUS_PUB]

Writes WORK_DIR/chunk0.json, chunk1.json, ...: each a list of {"as": served path, "path": file on disk} for one
publish_files call, at most 60 MiB. The data shards go first, then the split names (names/), and the page files last
(patterns, topics, flow.js, names.js, leads.html, manifest.json, index.html), so a page never goes live before the
data it reads.

With PREVIOUS_PUB (the folder published last time, usually OUT.prev/pub), it also writes WORK_DIR/chunkN.remove.json:
the served paths of files the new build no longer has (a shard past the new last one, an older file layout), for the
remove argument of the same call. Removed files would otherwise stay live and count against the host's 256 MiB a
version. They ride with the first calls, since one call takes at most 256 paths in files and remove together.
"""
import json
import os
import sys

root, work = sys.argv[1:3]
prev = sys.argv[3] if len(sys.argv) > 3 else None
LIMIT = 60 * 1024 * 1024
MAX_PATHS = 256
os.makedirs(work, exist_ok=True)
for f in os.listdir(work):
    if f.startswith("chunk") and f.endswith(".json"):
        os.remove(os.path.join(work, f))


def served(folder):
    out = []
    for dirpath, _, files in os.walk(folder):
        for f in files:
            out.append(os.path.relpath(os.path.join(dirpath, f), folder).replace(os.sep, "/"))
    return set(out)


new = served(root)
gone = sorted(served(prev) - new) if prev and os.path.isdir(prev) else []

# the shards first, then the split names, then the pages and the manifest that points at them
items = [(f"adj/{f}", os.path.join(root, "adj", f)) for f in sorted(os.listdir(os.path.join(root, "adj")))]
if os.path.isdir(os.path.join(root, "names")):
    items += [(f"names/{f}", os.path.join(root, "names", f)) for f in sorted(os.listdir(os.path.join(root, "names")))]
last = [(n, os.path.join(root, n))
        for n in ("patterns.b64.txt", "topics.b64.txt", "names.b64.txt", "flow.js", "names.js", "brotli.js", "leads.html", "manifest.json", "index.html")
        if os.path.exists(os.path.join(root, n))]

chunks, removes, cur, size = [], [], [], 0
left = list(gone)


def room():
    """Paths this call can still take: removals still to place count against the first calls."""
    return MAX_PATHS - len(cur) - min(len(left), MAX_PATHS - len(cur))


def close():
    global cur, size, left
    take = min(len(left), MAX_PATHS - len(cur))
    chunks.append(cur)
    removes.append(left[:take])
    left = left[take:]
    cur, size = [], 0


for served_as, p in items:
    s = os.path.getsize(p)
    if cur and (size + s > LIMIT or room() <= 0):
        close()
    cur.append({"as": served_as, "path": p})
    size += s
lsize = sum(os.path.getsize(p) for _, p in last)
# the page files ride with the last shard call when they fit
if cur and size + lsize <= LIMIT and len(cur) + len(last) + min(len(left), MAX_PATHS) <= MAX_PATHS:
    cur += [{"as": n, "path": p} for n, p in last]
    close()
else:
    if cur:
        close()
    cur = [{"as": n, "path": p} for n, p in last]
    close()
while left:                       # more removals than the calls could carry: extra calls with no files
    cur = []
    close()
for i, (c, r) in enumerate(zip(chunks, removes)):
    with open(os.path.join(work, f"chunk{i}.json"), "w") as f:
        json.dump(c, f)
    if r:
        with open(os.path.join(work, f"chunk{i}.remove.json"), "w") as f:
            json.dump(r, f)
    print(i, len(c), round(sum(os.path.getsize(x["path"]) for x in c) / 2**20, 1), "MiB", f"remove {len(r)}" if r else "")
total = sum(os.path.getsize(os.path.join(root, x)) for x in new)
print(f"total {total / 2**20:.1f} MiB in {len(new)} files; removing {len(gone)} files the new build no longer has")
