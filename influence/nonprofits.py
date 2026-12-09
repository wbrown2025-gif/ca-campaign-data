"""Look up nonprofits in the graph on ProPublica Nonprofit Explorer and read their latest IRS 990
(XML from the GivingTuesday copy of the IRS e-file data).

Usage: python -m influence.nonprofits graph.db nonprofits.json [--focus ENTITY_ID ...] [--limit 400]

Picks organizations that matter most for influence questions: charities that received behested
payments, the clients and payers of any --focus entity, and the organizations next to them. For each
match it records EIN, revenue, officers and pay (990 Part VII), grants made (Schedule I) and related
organizations (Schedule R). Results are cached in the output file, so reruns only fetch what is new.
"""
import argparse, json, os, re, sqlite3, sys, time, urllib.parse, urllib.request
import xml.etree.ElementTree as ET

from .normalize import org_key

API = "https://projects.propublica.org/nonprofits/api/v2"
SITE = "https://projects.propublica.org/nonprofits"
XML = "https://gt990datalake-rawdata.s3.amazonaws.com/EfileData/XmlFiles"   # public copy of IRS e-file XML
UA = {"User-Agent": "influence-map research script"}


def get(url, tries=3):
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=40) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001 - network hiccups are retried, then skipped
            if getattr(e, "code", None) == 404:
                return None
            time.sleep(2 * (i + 1))
    return None


def candidates(db, focus, limit):
    picks = {}

    def add(rows, why):
        for eid, name, norm in rows:
            if eid not in picks and len(picks) < limit:
                picks[eid] = (name, norm, why)

    for f in focus:
        near = f"""SELECT DISTINCT e.id, e.name, e.norm FROM links l JOIN entities e ON e.id = CASE WHEN l.src={f} THEN l.dst ELSE l.src END
                   WHERE (l.src={f} OR l.dst={f}) AND e.kind='org'"""
        add(db.execute(near).fetchall(), f"tied to #{f}")
        add(db.execute(f"""SELECT DISTINCT e.id, e.name, e.norm FROM links a JOIN links b ON b.src = a.src
                           JOIN entities e ON e.id = b.dst
                           WHERE a.dst = {f} AND a.type = 'hired' AND b.type IN ('gave','behested') AND e.kind = 'org'
                           ORDER BY b.total DESC LIMIT 60""").fetchall(), f"funded by clients of #{f}")
    add(db.execute("""SELECT e.id, e.name, e.norm FROM links l JOIN entities e ON e.id=l.dst
                      WHERE l.type='behested' AND e.kind='org' GROUP BY e.id ORDER BY SUM(l.total) DESC LIMIT ?""",
                   (limit,)).fetchall(), "behested payment recipient")
    return picks


def match(name):
    q = re.sub(r"\(.*?\)", " ", name)
    q = re.sub(r"\b(INC|LLC|CORP|THE)\b\.?", " ", q, flags=re.I).strip()
    raw = get(f"{API}/search.json?q={urllib.parse.quote(q)}&state%5Bid%5D=CA")
    if not raw:
        return None
    want = org_key(name)
    for o in json.loads(raw).get("organizations", [])[:10]:
        if org_key(o["name"]) == want or org_key(o.get("sub_name") or "") == want:
            return o
    return None


def text(el, path):
    x = el.find(path)
    return x.text.strip() if x is not None and x.text else None


def parse_990(xml):
    ns = re.search(rb'xmlns="([^"]+)"', xml)
    xml = re.sub(rb'\sxmlns="[^"]+"', b"", xml, count=1)
    root = ET.fromstring(xml)
    out = {"officers": [], "grants": [], "related": []}
    for g in root.iter("Form990PartVIISectionAGrp"):
        nm = text(g, "PersonNm") or text(g, "BusinessName/BusinessNameLine1Txt")
        if nm:
            comp = sum(float(text(g, t) or 0) for t in ("ReportableCompFromOrgAmt", "ReportableCompFromRltdOrgAmt"))
            out["officers"].append({"name": nm, "title": text(g, "TitleTxt"), "comp": comp})
    for g in root.iter("OfficerDirTrstKeyEmplGrp"):  # 990-EZ
        nm = text(g, "PersonNm")
        if nm:
            out["officers"].append({"name": nm, "title": text(g, "TitleTxt"), "comp": float(text(g, "CompensationAmt") or 0)})
    for g in root.iter("RecipientTable"):
        nm = text(g, "RecipientBusinessName/BusinessNameLine1Txt")
        amt = float(text(g, "CashGrantAmt") or 0) + float(text(g, "NonCashAssistanceAmt") or 0)
        if nm and amt:
            out["grants"].append({"name": nm, "ein": text(g, "RecipientEIN"), "amount": amt,
                                  "city": text(g, "USAddress/CityNm"), "purpose": text(g, "PurposeOfGrantTxt")})
    for tag in ("IdDisregardedEntitiesGrp", "IdRelatedTaxExemptOrgGrp", "IdRelatedOrgTxblPartnershipGrp", "IdRelatedOrgTxblCorpTrGrp"):
        for g in root.iter(tag):
            nm = text(g, "DisregardedEntityName/BusinessNameLine1Txt") or text(g, "RelatedOrganizationName/BusinessNameLine1Txt")
            if nm:
                out["related"].append({"name": nm, "ein": text(g, "EIN"), "relation": tag})
    out["officers"].sort(key=lambda o: -o["comp"])
    out["officers"] = out["officers"][:25]
    out["grants"].sort(key=lambda o: -o["amount"])
    out["grants"] = out["grants"][:60]
    return out


def lookup(name, norm):
    o = match(name)
    if not o:
        return None
    ein = str(o["ein"]).zfill(9)
    rec = {"norm": norm, "name": o["name"], "ein": ein, "city": o.get("city"), "subsection": o.get("subseccd"),
           "ntee": o.get("ntee_code")}
    raw = get(f"{API}/organizations/{ein}.json")
    if raw:
        d = json.loads(raw)
        fw = d.get("filings_with_data") or []
        if fw:
            rec["revenue"], rec["year"] = fw[0].get("totrevenue"), fw[0].get("tax_prd_yr")
            rec["expenses"], rec["assets"] = fw[0].get("totfuncexpns"), fw[0].get("totassetsend")
    page = get(f"{SITE}/organizations/{ein}")
    m = re.search(rb"download-xml\?object_id=(\d+)", page or b"")
    if m:
        rec["object_id"] = m.group(1).decode()
        xml = get(f"{XML}/{rec['object_id']}_public.xml")
        xml = xml.lstrip(b"\xef\xbb\xbf \r\n") if xml else None
        if xml and xml.startswith(b"<"):
            try:
                rec.update(parse_990(xml))
            except ET.ParseError:
                pass
    return rec


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("graph"); p.add_argument("out")
    p.add_argument("--focus", type=int, nargs="*", default=[])
    p.add_argument("--limit", type=int, default=400)
    a = p.parse_args(argv)
    db = sqlite3.connect(a.graph)
    cache = {r["norm"]: r for r in json.load(open(a.out))} if os.path.exists(a.out) else {}
    misses = set(cache.pop("__misses__", {}).get("list", [])) if "__misses__" in cache else set()
    picks = candidates(db, a.focus, a.limit)
    todo = [(eid, n, norm, why) for eid, (n, norm, why) in picks.items() if norm not in cache and norm not in misses]
    print(f"{len(picks)} picked, {len(todo)} to fetch", file=sys.stderr)
    for i, (eid, name, norm, why) in enumerate(todo):
        rec = lookup(name, norm)
        if rec:
            rec["why"] = why
            cache[norm] = rec
        else:
            misses.add(norm)
        if i % 20 == 0:
            print(f"  {i}/{len(todo)} {name[:50]} -> {rec and rec['ein']}", file=sys.stderr)
            json.dump(list(cache.values()) + [{"norm": "__misses__", "list": sorted(misses)}], open(a.out, "w"))
        time.sleep(0.3)
    json.dump(list(cache.values()) + [{"norm": "__misses__", "list": sorted(misses)}], open(a.out, "w"))
    print(f"{len(cache)} nonprofits matched", file=sys.stderr)


if __name__ == "__main__":
    main()
