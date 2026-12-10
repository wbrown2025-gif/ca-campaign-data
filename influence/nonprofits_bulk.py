"""Full nonprofit workups from the IRS's own bulk files, for every organization in the graph that is a
registered tax-exempt group.

    python -m influence.nonprofits_bulk graph.db IRS_DIR nonprofits.json [--workers 16]

IRS_DIR holds the IRS Exempt Organizations Business Master File (eo1.csv .. eo4.csv, every
tax-exempt organization in the US, refreshed monthly) and the e-file indexes index_YYYY.csv
from apps.irs.gov/pub/epostcard/990/xml/YYYY/.

1. Organizations in the graph are matched to the master file by normalized name; a same-city match
   wins, then a single California match, then a single match anywhere.
2. Each match's latest e-filed 990, 990-EZ or 990-PF is located in the indexes and read: from the
   GivingTuesday public copy when it has the return, otherwise straight out of the IRS's monthly zip
   with HTTP range requests (only the one file is transferred).
3. From the return: revenue, expenses, assets, contributions, program revenue, mission, website,
   officers and pay, highest-paid contractors, grants made (990 Schedule I and 990-PF) and related
   organizations (Schedule R).

Output is a JSON list in the format influence.build_graph --nonprofits reads. Reruns reuse the cache.
"""
import argparse, csv, glob, io, json, os, re, sqlite3, struct, sys, threading, time, urllib.request, zipfile, zlib
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed

from .normalize import org_key

GT = "https://gt990datalake-rawdata.s3.amazonaws.com/EfileData/XmlFiles/{}_public.xml"
IRS = "https://apps.irs.gov/pub/epostcard/990/xml/{}/{}.zip"
UA = {"User-Agent": "influence-map research script"}
SUBSECTION = {"03": "501(c)(3) charity", "04": "501(c)(4) social welfare group", "05": "501(c)(5) labor or farm group",
              "06": "501(c)(6) trade association or chamber", "07": "501(c)(7) social club", "08": "501(c)(8) fraternal society",
              "19": "501(c)(19) veterans group", "13": "501(c)(13) cemetery", "02": "501(c)(2) title-holding company",
              "25": "501(c)(25) title-holding company", "12": "501(c)(12) cooperative"}


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


def get(url, rng=None, tries=3):
    h = dict(UA)
    if rng:
        h["Range"] = f"bytes={rng[0]}-{rng[1]}"
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=60) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            if getattr(e, "code", None) in (403, 404):
                return None
            time.sleep(2 * (i + 1))
    return None


def head_size(url):
    req = urllib.request.Request(url, method="HEAD", headers=UA)
    with urllib.request.urlopen(req, timeout=60) as r:
        return int(r.headers["Content-Length"])


def central_directory(url):
    """Map of file name -> (local header offset, compressed size, method) for a remote zip, read with
    two range requests (end record, then the directory)."""
    size = head_size(url)
    tail = get(url, (max(0, size - 131072), size - 1))
    i = tail.rfind(b"PK\x05\x06")
    cd_size, cd_off = struct.unpack("<II", tail[i + 12:i + 20])
    j = tail.rfind(b"PK\x06\x06")
    if j >= 0 and (cd_off == 0xFFFFFFFF or cd_size == 0xFFFFFFFF):
        cd_size, cd_off = struct.unpack("<QQ", tail[j + 40:j + 56])
    cd = get(url, (cd_off, cd_off + cd_size - 1))
    out, k = {}, 0
    while k + 46 <= len(cd) and cd[k:k + 4] == b"PK\x01\x02":
        method, = struct.unpack("<H", cd[k + 10:k + 12])
        csize, usize, nl, el, cl = struct.unpack("<IIHHH", cd[k + 20:k + 34])
        off, = struct.unpack("<I", cd[k + 42:k + 46])
        name = cd[k + 46:k + 46 + nl].decode("utf8", "ignore")
        extra = cd[k + 46 + nl:k + 46 + nl + el]
        if 0xFFFFFFFF in (csize, usize, off):
            e = 0
            while e + 4 <= len(extra):
                hid, hl = struct.unpack("<HH", extra[e:e + 4])
                if hid == 1:
                    vals, q = [], e + 4
                    for flag in (usize, csize, off):
                        if flag == 0xFFFFFFFF:
                            vals.append(struct.unpack("<Q", extra[q:q + 8])[0]); q += 8
                        else:
                            vals.append(flag)
                    usize, csize, off = vals
                    break
                e += 4 + hl
        out[os.path.basename(name)] = (off, csize, method)
        k += 46 + nl + el + cl
    return out


_dirs, _dlock = {}, threading.Lock()


def batch_dir(year, batch):
    with _dlock:
        lk = _dirs.setdefault(batch, [threading.Lock(), None])
    with lk[0]:
        if lk[1] is None:
            lk[1] = (None, {})
            for b in (batch, batch.upper()):
                try:
                    lk[1] = (IRS.format(year, b), central_directory(IRS.format(year, b)))
                    break
                except Exception as e:  # noqa: BLE001
                    log("zip directory failed", b, e)
    return lk[1]


BATCHES = {}   # year -> every batch id seen in that year's index, filled by load_index


def from_irs_zip(year, batch, object_id):
    want = f"{object_id}_public.xml"
    url, d = batch_dir(year, batch)
    hit = d.get(want)
    if not hit:   # the index sometimes names the wrong batch: look through the year's other zips
        for b in sorted(BATCHES.get(year, ())):
            if b.upper() != batch.upper():
                url, d = batch_dir(year, b)
                hit = d.get(want)
                if hit:
                    break
    if not url or not hit:
        return None
    off, csize, method = hit
    raw = get(url, (off, off + 30 + 512 + csize))
    if not raw or raw[:4] != b"PK\x03\x04":
        return None
    nl, el = struct.unpack("<HH", raw[26:30])
    data = raw[30 + nl + el:30 + nl + el + csize]
    if method == 8:
        return zlib.decompress(data, -15)
    if method == 9:
        import inflate64
        return inflate64.Inflater().inflate(data)
    return data


# ---------------------------------------------------------------- parsing
def T(el, path):
    x = el.find(path)
    return x.text.strip() if x is not None and x.text else None


def F(el, *paths):
    for p in paths:
        v = T(el, p)
        if v is not None:
            try:
                return float(v)
            except ValueError:
                pass
    return None


def first(root, *tags):
    for t in tags:
        for x in root.iter(t):
            if x.text and x.text.strip():
                return x.text.strip()
    return None


def num(root, *tags):
    v = first(root, *tags)
    try:
        return float(v) if v is not None else None
    except ValueError:
        return None


def parse(xml):
    xml = xml.lstrip(b"\xef\xbb\xbf \r\n")
    xml = re.sub(rb'\sxmlns(:\w+)?="[^"]+"', b"", xml)
    xml = re.sub(rb"<(/?)\w+:", rb"<\1", xml)
    xml = re.sub(rb'\s\w+:\w+="[^"]*"', b"", xml)
    root = ET.fromstring(xml)
    out = {"officers": [], "grants": [], "related": [], "contractors": []}
    out["form"] = first(root, "ReturnTypeCd")
    out["tax_year"] = first(root, "TaxYr")
    out["period_end"] = first(root, "TaxPeriodEndDt")
    out["revenue"] = num(root, "CYTotalRevenueAmt", "TotalRevenueAmt", "TotalRevAndExpnssAmt")
    out["expenses"] = num(root, "CYTotalExpensesAmt", "TotalExpensesAmt", "TotalExpensesRevAndExpnssAmt")
    out["assets"] = num(root, "TotalAssetsEOYAmt", "FMVAssetsEOYAmt")
    if out["assets"] is None:
        g = root.find(".//Form990TotalAssetsGrp")
        out["assets"] = F(g, "EOYAmt") if g is not None else None
    out["contributions"] = num(root, "CYContributionsGrantsAmt", "ContributionsGiftsGrantsEtcAmt", "ContriRcvdRevAndExpnssAmt")
    out["program_revenue"] = num(root, "CYProgramServiceRevenueAmt", "ProgramServiceRevenueAmt")
    out["grants_paid"] = num(root, "CYGrantsAndSimilarPaidAmt", "ContriPaidRevAndExpnssAmt", "GrantsAndSimilarAmountsPaidAmt")
    out["salaries"] = num(root, "CYSalariesCompEmpBnftPaidAmt")
    out["employees"] = num(root, "TotalEmployeeCnt")
    out["mission"] = first(root, "ActivityOrMissionDesc", "MissionDesc", "PrimaryExemptPurposeTxt")
    out["website"] = first(root, "WebsiteAddressTxt")
    out["lobbying_irs"] = num(root, "TotalLobbyingExpendituresAmt", "TotLobbyingExpendituresAmt", "LobbyingExpendituresAmt")
    out["political_irs"] = num(root, "PoliticalExpendituresAmt")
    city = first(root, "CityNm")
    out["filer_city"] = city
    for tag, comp in (("Form990PartVIISectionAGrp", ("ReportableCompFromOrgAmt", "ReportableCompFromRltdOrgAmt", "OtherCompensationAmt")),
                      ("OfficerDirTrstKeyEmplGrp", ("CompensationAmt", "EmployeeBenefitProgramAmt")),
                      ("OfficerDirTrstKeyEmplInfoGrp", ("CompensationAmt",))):
        for g in root.iter(tag):
            nm = T(g, "PersonNm") or T(g, "BusinessName/BusinessNameLine1Txt")
            if nm:
                out["officers"].append({"name": nm, "title": T(g, "TitleTxt"),
                                        "comp": sum(F(g, c) or 0 for c in comp),
                                        "hours": F(g, "AverageHoursPerWeekRt", "AverageHrsPerWkDevotedToPosRt")})
    for g in root.iter("ContractorCompensationGrp"):
        nm = T(g, "ContractorName/BusinessName/BusinessNameLine1Txt") or T(g, "ContractorName/PersonNm")
        if nm:
            out["contractors"].append({"name": nm, "services": T(g, "ServicesDesc"), "amount": F(g, "CompensationAmt") or 0,
                                       "city": T(g, "ContractorAddress/USAddress/CityNm")})
    for g in root.iter("RecipientTable"):
        nm = T(g, "RecipientBusinessName/BusinessNameLine1Txt")
        amt = (F(g, "CashGrantAmt") or 0) + (F(g, "NonCashAssistanceAmt") or 0)
        if nm and amt:
            out["grants"].append({"name": nm, "ein": T(g, "RecipientEIN"), "amount": amt,
                                  "city": T(g, "USAddress/CityNm"), "purpose": T(g, "PurposeOfGrantTxt")})
    for g in root.iter("GrantOrContributionPdDurYrGrp"):
        nm = T(g, "RecipientBusinessName/BusinessNameLine1Txt") or T(g, "RecipientPersonNm")
        amt = F(g, "Amt") or 0
        if nm and amt:
            out["grants"].append({"name": nm, "ein": None, "amount": amt, "city": T(g, "RecipientUSAddress/CityNm"),
                                  "purpose": T(g, "GrantOrContributionPurposeTxt")})
    for tag in ("IdRelatedTaxExemptOrgGrp", "IdRelatedOrgTxblPartnershipGrp", "IdRelatedOrgTxblCorpTrGrp", "IdDisregardedEntitiesGrp"):
        for g in root.iter(tag):
            nm = T(g, "RelatedOrganizationName/BusinessNameLine1Txt") or T(g, "DisregardedEntityName/BusinessNameLine1Txt")
            if nm:
                out["related"].append({"name": nm, "ein": T(g, "EIN"), "relation": tag,
                                       "control": T(g, "ControlledOrganizationInd")})
    out["officers"].sort(key=lambda o: -o["comp"])
    out["officers"] = out["officers"][:40]
    out["contractors"].sort(key=lambda o: -o["amount"])
    out["grants"].sort(key=lambda o: -o["amount"])
    out["grants_count"] = len(out["grants"])
    out["grants"] = out["grants"][:150]
    return out


# ---------------------------------------------------------------- matching
def load_bmf(irs):
    bmf = {}
    for f in sorted(glob.glob(os.path.join(irs, "eo*.csv"))):
        with open(f, newline="", encoding="latin-1") as fh:
            for r in csv.DictReader(fh):
                for nm in {r["NAME"], r["SORT_NAME"]} - {""}:
                    k = org_key(nm)
                    if len(k) >= 6 and " " in k:
                        bmf.setdefault(k, []).append(r)
    return bmf


def match_graph(db, bmf):
    out = {}
    for eid, name, norm, city in db.execute("SELECT id, name, norm, city FROM entities WHERE kind='org'"):
        rows = bmf.get(norm) or bmf.get(org_key(name))
        if not rows:
            continue
        rows = list({r["EIN"]: r for r in rows}.values())
        pick = None
        if city:
            same = [r for r in rows if r["CITY"].upper() == city.upper()]
            if len(same) >= 1:
                pick = max(same, key=lambda r: float(r["REVENUE_AMT"] or 0))
        if not pick:
            ca = [r for r in rows if r["STATE"] == "CA"]
            if len(ca) == 1:
                pick = ca[0]
            elif not ca and len(rows) == 1:
                pick = rows[0]
            elif len(ca) > 1:
                big = sorted(ca, key=lambda r: -float(r["REVENUE_AMT"] or 0))
                if float(big[0]["REVENUE_AMT"] or 0) > 20 * float(big[1]["REVENUE_AMT"] or 0) + 1:
                    pick = big[0]          # one dominant same-name group, e.g. a statewide association
        if pick:
            out[norm] = (eid, name, pick)
    return out


def load_index(irs, eins):
    best = {}
    for f in sorted(glob.glob(os.path.join(irs, "index_*.csv"))):
        year = re.search(r"index_(\d{4})", f).group(1)
        with open(f, newline="", encoding="latin-1") as fh:
            for r in csv.DictReader(fh):
                if r.get("XML_BATCH_ID"):
                    BATCHES.setdefault(year, set()).add(r["XML_BATCH_ID"])
                e = r["EIN"].zfill(9)
                if e not in eins or r["RETURN_TYPE"] not in ("990", "990EZ", "990PF", "990O"):
                    continue
                key = (r["TAX_PERIOD"], r.get("SUB_DATE") or "", r["OBJECT_ID"])
                best.setdefault(e, []).append((key, year, r.get("XML_BATCH_ID"), r["OBJECT_ID"], r["RETURN_TYPE"]))
    return {e: sorted(v, reverse=True)[:3] for e, v in best.items()}


def fetch(oid, year, batch):
    x = get(GT.format(oid))
    if x and x.lstrip()[:1] == b"<":
        return x
    if batch:
        return from_irs_zip(year, batch, oid)
    return None


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("graph"); p.add_argument("irs"); p.add_argument("out")
    p.add_argument("--workers", type=int, default=16)
    a = p.parse_args(argv)
    db = sqlite3.connect(a.graph)
    cache = {}
    if os.path.exists(a.out):
        for r in json.load(open(a.out)):
            if r.get("object_id") and r.get("parsed"):
                cache[r["object_id"]] = r
    log("reading IRS master file")
    bmf = load_bmf(a.irs)
    log("master file keys:", len(bmf))
    m = match_graph(db, bmf)
    log("organizations in the graph matched to an EIN:", len(m))
    eins = {r["EIN"].zfill(9) for _, _, r in m.values()}
    idx = load_index(a.irs, eins)
    log("with an e-filed return 2023-2026:", len(idx))
    recs, todo = [], []
    for norm, (eid, name, r) in m.items():
        ein = r["EIN"].zfill(9)
        rec = {"norm": norm, "name": r["NAME"], "ein": ein, "city": r["CITY"], "state": r["STATE"],
               "subsection": int(r["SUBSECTION"] or 0), "kind": SUBSECTION.get(r["SUBSECTION"], "tax-exempt organization"),
               "ntee": r["NTEE_CD"], "ruling": r["RULING"], "bmf_revenue": float(r["REVENUE_AMT"] or 0) or None,
               "bmf_assets": float(r["ASSET_AMT"] or 0) or None, "bmf_period": r["TAX_PERIOD"], "private_foundation": r["FOUNDATION"] in ("02", "03", "04")}
        if ein in idx:
            hit = next((c for c in idx[ein] if c[3] in cache), None)
            _, year, batch, oid, form = hit or idx[ein][0]
            rec["object_id"], rec["form"] = oid, form
            if hit:
                old = cache[oid]
                rec.update({k: v for k, v in old.items() if k not in rec or k in ("form",)})
            else:
                todo.append((rec, idx[ein], None, None))
        recs.append(rec)
    log("returns to read:", len(todo))
    done = 0

    def work(item):
        rec, choices, _, _ = item
        x = None
        for _, year, batch, oid, form in choices:   # newest first; fall back when a return is not published yet
            x = fetch(oid, year, batch)
            if x:
                rec["object_id"], rec["form"] = oid, form
                break
        if not x:
            return rec, None
        try:
            return rec, parse(x)
        except ET.ParseError:
            return rec, None

    # GitHub-free bulk: GivingTuesday first, in parallel; IRS zip reads serialize on the lock.
    with ThreadPoolExecutor(a.workers) as ex:
        for fut in as_completed([ex.submit(work, t) for t in todo]):
            rec, d = fut.result()
            if d:
                rec.update({k: v for k, v in d.items() if v not in (None, [], "")})
                rec["year"] = int((d.get("tax_year") or "0")[:4] or 0) or None
                rec["parsed"] = True
            done += 1
            if done % 500 == 0:
                log(f"  {done}/{len(todo)}")
                json.dump(recs, open(a.out + ".tmp", "w"))
    json.dump(recs, open(a.out, "w"))
    log("wrote", len(recs), "nonprofits;", sum(1 for r in recs if r.get("officers")), "with officers")


if __name__ == "__main__":
    main()
