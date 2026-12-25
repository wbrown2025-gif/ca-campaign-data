"""Split the explorer's name list into files the page can load a little at a time.

    python -m influence.name_chunks OUTDIR

Reads OUTDIR/names.txt.gz (one line per row, in rank order: kind code, name, city) and writes
  OUTDIR/names/h0.txt.gz   the first HEAD rows: kind, name, city
  OUTDIR/names/h1.txt.gz   every later row that is not a person or a company or group (candidates, committees,
                           firms, officials, bills, measures, government bodies), each line led by its distance
                           in rows from the line before
  OUTDIR/names/cNN.txt.gz  all rows after the head, in row ranges of about CHUNK_GZ compressed bytes
and adds "nm" to OUTDIR/manifest.json: {"h": HEAD, "c": [[start, end], ...], "k": {kind code: count}}.

The page loads h0 and h1 first (about 2 MB), so search works on every candidate, committee, firm, official,
bill and measure and on the biggest people and companies within a second or two; the chunks follow behind.

CAL-ACCESS files many committee and firm names surname first ("RIVAS FOR ASSEMBLY 2024; ROBERT"); these
files turn them around ("ROBERT RIVAS FOR ASSEMBLY 2024"). names.txt.gz keeps the names as filed.
"""
import gzip
import json
import os
import re
import sys

HEAD = 50_000
CHUNK_GZ = 2_300_000          # target compressed bytes per chunk (about 3 MB once base64 encoded)
RATIO = 2.55                  # raw to gzip ratio of these lines, to cut chunks without compressing twice

CORP = re.compile(r"^(INC|INCORPORATED|LLC|L\.L\.C|LTD|CORP|CORPORATION|CO|COMPANY|LP|L\.P|LLP|PC|P\.C|PLC|PLLC|NA|N\.A)\.?$")
SELF = re.compile(r"^(SELF[- ]?EMPLOYED|NOT\b|NONE\b|N/A\b)")
PLACE = re.compile(r"^(THE|CITY OF|COUNTY OF|TOWN OF|LAW OFFICES? OF)\b")


def turn(kind, name):
    """'RIVAS FOR ASSEMBLY 2024; ROBERT' -> 'ROBERT RIVAS FOR ASSEMBLY 2024' (filed surname first)."""
    if kind not in ("c", "f", "o") or name.count(";") != 1 or name != name.upper() or not re.search("[A-Z]", name):
        return name
    a, b = (x.strip() for x in name.split(";"))
    if not a or not b or CORP.match(b) or SELF.match(a):
        return name
    if a.count("(") != a.count(")") or b.count("(") != b.count(")"):
        return name
    if kind == "o" and len(b.split()) > 2 and not PLACE.match(b):
        return name
    return f"{b} {a}"


NOISE = re.compile(r"INTERMEDIARY|UNITEMIZED|\bSEE ATTACH|\bVARIOUS\b|\bN/?A\b", re.I)
PLAIN = set("the and of for a an in inc incorporated llc llp lp ltd corp corporation co company pc its affiliates affiliated entities pac committee".split())


def words(s):
    """The words the page's search sees (names.js fold), without company endings and small words."""
    s = re.sub(r"[.'`\u2018\u2019]", "", s.lower())
    s = re.sub(r"([a-z0-9])&(?=[a-z0-9])", r"\1", s)
    s = re.sub(r"([a-z])(?=\d)|(\d)(?=[a-z])", lambda m: m.group(0) + " ", s)
    return {w for w in re.sub(r"[^a-z0-9]+", " ", s).split() if w not in PLAIN}


def write_aka(g, rows, out, most=6):
    """OUT/names/aka.txt.gz: other spellings a company, group, committee, firm or agency filed under, when they hold a
    word its shown name does not ("SEIU UHW" for Service Employees International Union, United Healthcare Workers
    West). One line per spelling: distance in rows from the line before, spelling. rows: [(row, kind, name, id)]."""
    other = {}
    for i, raw, n in g.execute("""SELECT id, norm, 1000 FROM merged WHERE kind IN ('org', 'committee', 'firm', 'agency')
                                  UNION ALL SELECT entity_id, raw_name, SUM(n) FROM aliases GROUP BY 1, 2 HAVING SUM(n) >= 2"""):
        other.setdefault(i, []).append((n, raw))
    lines, prev, names = [], 0, 0
    for r, kind, name, gid in rows:
        if kind not in ("org", "committee", "firm", "agency") or gid not in other:
            continue
        seen, k = words(name), 0
        for n, raw in sorted(other[gid], key=lambda x: (-x[0], len(x[1]))):
            w = words(raw)
            if not w - seen or len(raw) > 90 or NOISE.search(raw):
                continue
            seen |= w
            lines.append(f"{r - prev}\t{re.sub(chr(9) + '|' + chr(10), ' ', raw).strip()}\n")
            prev, k = r, k + 1
            if k == most:
                break
        names += k > 0
    os.makedirs(os.path.join(out, "names"), exist_ok=True)
    with gzip.open(os.path.join(out, "names", "aka.txt.gz"), "wt", encoding="utf-8", compresslevel=9) as f:
        f.write("".join(lines))
    print(f"other spellings: {len(lines):,} for {names:,} names", file=sys.stderr)


def write(out):
    src = os.path.join(out, "names.txt.gz")
    rows = []
    with gzip.open(src, "rt", encoding="utf-8") as f:
        for line in f:
            k, name, city = (line.rstrip("\n").split("\t") + ["", ""])[:3]
            rows.append((k, turn(k, name), city))
    n = len(rows)
    d = os.path.join(out, "names")
    os.makedirs(d, exist_ok=True)
    for x in os.listdir(d):
        if x != "aka.txt.gz":
            os.remove(os.path.join(d, x))

    def put(fn, lines):
        with gzip.open(os.path.join(d, fn), "wt", encoding="utf-8", compresslevel=9) as f:
            f.write("".join(lines))

    head = min(HEAD, n)
    put("h0.txt.gz", [f"{k}\t{nm}\t{c}\n" for k, nm, c in rows[:head]])
    extra, prev = [], head - 1
    for i in range(head, n):
        k, nm, c = rows[i]
        if k not in ("p", "o"):
            extra.append(f"{i - prev}\t{k}\t{nm}\t{c}\n")
            prev = i
    put("h1.txt.gz", extra)

    chunks, start, size = [], head, 0
    limit = CHUNK_GZ * RATIO
    for i in range(head, n):
        k, nm, c = rows[i]
        size += len(k) + len(nm.encode()) + len(c.encode()) + 3
        if size >= limit:
            chunks.append([start, i + 1])
            start, size = i + 1, 0
    if start < n:
        chunks.append([start, n])
    for j, (a, b) in enumerate(chunks):
        put(f"c{j:02d}.txt.gz", [f"{k}\t{nm}\t{c}\n" for k, nm, c in rows[a:b]])

    kinds = {}
    for k, _, _ in rows:
        kinds[k] = kinds.get(k, 0) + 1
    mp = os.path.join(out, "manifest.json")
    m = json.load(open(mp))
    m["nm"] = {"h": head, "c": chunks, "k": kinds}
    if os.path.exists(os.path.join(d, "aka.txt.gz")):
        m["nm"]["a"] = 1
    with open(mp, "w") as f:
        json.dump(m, f, separators=(",", ":"))
    turned = sum(1 for k, nm, _ in rows if ";" in nm)
    print(f"names: {n} rows, head {head} + {len(extra)} others, {len(chunks)} chunks; "
          f"{turned} names still hold a semicolon", file=sys.stderr)
    return m["nm"]


if __name__ == "__main__":
    write(sys.argv[1])
