"""Full nonprofit workups from the IRS's own bulk files, for every organization in the graph that is a
registered tax-exempt group.

    python -m influence.nonprofits_bulk graph.db IRS_DIR nonprofits.json [--workers 32] [--procs 4] [--history 2]

IRS_DIR holds the IRS Exempt Organizations Business Master File (eo1.csv .. eo4.csv, every
tax-exempt organization in the US, refreshed monthly) and the e-file indexes index_YYYY.csv
from apps.irs.gov/pub/epostcard/990/xml/YYYY/.

1. Organizations in the graph are matched to the master file by normalized name; a same-city match
   wins, then a single California match, then a single match anywhere.
2. Each match's latest e-filed 990, 990-EZ or 990-PF is located in the indexes and read: from the
   GivingTuesday public copy when it has the return, otherwise straight out of the IRS's monthly zip
   with HTTP range requests (only the one file is transferred). Returns for up to two earlier tax
   years are read too, for a trend. Every return read is kept in IRS_DIR/xml.sqlite, so a later
   parser version reads them again without downloading.
3. From the latest return: revenue, expenses, assets, where the money came from (government grants,
   donations, dues, events, programs, investments) and where it went (programs, management,
   fundraising, grants, officer pay, lobbying, public officials' travel), mission, website, officers
   with their roles and pay (including pay from related organizations), highest-paid contractors,
   grants made (990 Schedule I and 990-PF), related organizations and the money moving between them
   (Schedule R), payments to political organizations (Schedule C), deals with its own insiders
   (Schedule L), professional fundraisers and fundraising events (Schedule G), yes/no answers such as a
   diversion of assets or political campaign activity, and the group's own explanation of family ties
   among its leaders and of any diversion (Schedule O). From each earlier return: the main totals.

Output is a JSON list in the format influence.build_graph --nonprofits reads. Reruns reuse the records
already read by the same parser version (PARSER) and the returns already on disk.
"""
import argparse, csv, glob, io, json, os, re, sqlite3, struct, sys, threading, time, urllib.request, zipfile, zlib
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed

from .normalize import org_key

GT = "https://gt990datalake-rawdata.s3.amazonaws.com/EfileData/XmlFiles/{}_public.xml"
IRS = "https://apps.irs.gov/pub/epostcard/990/xml/{}/{}.zip"
UA = {"User-Agent": "influence-map research script"}
SUBSECTION = {"03": "501(c)(3) charity", "04": "501(c)(4) social welfare group", "05": "501(c)(5) labor or farm group",
              "06": "501(c)(6) trade association or business league", "07": "501(c)(7) social club", "08": "501(c)(8) fraternal society",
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
PARSER = 3     # bump when parse() reads more: cached records of an older version are read again


def T(el, path):
    x = el.find(path)
    v = x.text.strip() if x is not None and x.text else None
    if v and path.endswith("BusinessNameLine1Txt"):     # a long name goes on to a second line
        y = el.find(path[:-len("BusinessNameLine1Txt")] + "BusinessNameLine2Txt")
        if y is not None and y.text and y.text.strip():
            v = re.sub(r"\s+", " ", f"{v} {y.text.strip()}")
    return v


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


def flag(root, *tags):
    """True or False when the return answers the yes/no question (any of tags), None when it does not."""
    v = first(root, *tags)
    if v is None:
        return None
    return v.strip().lower() in ("true", "1", "x", "yes")


def any_name(g):
    """The person or business named anywhere inside a group, with 'p' for a person and 'b' for a business."""
    for x in g.iter("PersonNm"):
        if x.text and x.text.strip():
            return re.sub(r"\s+", " ", x.text).strip(), "p"
    for x in g.iter("BusinessNameLine1Txt"):
        if x.text and x.text.strip():
            two = next((y.text.strip() for y in g.iter("BusinessNameLine2Txt") if y.text and y.text.strip()), "")
            return re.sub(r"\s+", " ", f"{x.text.strip()} {two}").strip(), "b"
    return None, None


def state_city(g):
    for a in ("USAddress", "RecipientUSAddress"):
        x = g.find(a)
        if x is not None:
            return T(x, "StateAbbreviationCd"), T(x, "CityNm")
    x = g.find("ForeignAddress")
    if x is not None:
        return T(x, "CountryCd"), T(x, "CityNm")
    return None, None


# 990 money lines beyond the summary page: (key, tags read in order; a "Grp" tag means its TotalAmt)
MONEY = (("gov_grants", ("GovernmentGrantsAmt",)), ("fed_campaigns", ("FederatedCampaignsAmt",)),
         ("dues", ("MembershipDuesAmt",)), ("related_in", ("RelatedOrganizationsAmt",)),
         ("noncash", ("NoncashContributionsAmt",)), ("invest_income", ("CYInvestmentIncomeAmt",)),
         ("fundraising_exp", ("CYTotalFundraisingExpenseAmt",)), ("prof_fundraising", ("CYTotalProfFndrsngExpnsAmt",)),
         ("net_assets", ("NetAssetsOrFundBalancesEOYAmt",)), ("volunteers", ("TotalVolunteersCnt",)),
         ("board", ("VotingMembersGoverningBodyCnt", "GoverningBodyVotingMembersCnt")),
         ("board_indep", ("VotingMembersIndependentCnt", "IndependentVotingMemberCnt")),
         ("over_100k", ("IndivRcvdGreaterThan100KCnt",)), ("contractors_100k", ("CntrctRcvdGreaterThan100KCnt",)),
         ("nondeductible", ("NonDeductibleLbbyngPltclCYAmt",)), ("spent_527", ("Expended527ActivitiesAmt",)),
         ("grants_orgs", ("GrantsToDomesticOrgsGrp",)), ("grants_people", ("GrantsToDomesticIndividualsGrp",)),
         ("grants_foreign", ("ForeignGrantsGrp",)), ("officer_pay", ("CompCurrentOfcrDirectorsGrp",)),
         ("lobbying_fees", ("FeesForServicesLobbyingGrp",)), ("officials_travel", ("PymtTravelEntrtnmntPubOfclGrp",)),
         ("affiliates_paid", ("PaymentsToAffiliatesGrp",)), ("advertising", ("AdvertisingGrp",)),
         ("fundraising_fees", ("FeesForServicesProfFundraising",)), ("conferences", ("ConferencesMeetingsGrp",)),
         ("travel", ("TravelGrp",)))

# yes/no answers worth showing: key -> tags across the 990, 990-EZ and 990-PF
FLAGS = (("campaign", ("PoliticalCampaignActyInd", "InfluenceElectionInd")),
         ("lobbying", ("LobbyingActivitiesInd", "InfluenceLegislationInd", "LegislativePoliticalActyInd")),
         ("political_100", ("MoreThan100SpentInd",)),
         ("diversion", ("MaterialDiversionOrMisuseInd",)),
         ("excess_benefit", ("EngagedInExcessBenefitTransInd",)), ("excess_benefit_py", ("PYExcessBenefitTransInd",)),
         ("insider_loans", ("LoanOutstandingInd", "MadeLoansToFromOfficersInd", "BrrwOrLendDisqualifiedPrsnInd")),
         ("insider_grants", ("GrantToRelatedPersonInd",)),
         ("business_officer", ("BusinessRlnWithOrgMemInd",)), ("business_family", ("BusinessRlnWithFamMemInd",)),
         ("business_35", ("BusinessRlnWith35CtrlEntInd",)), ("family_ties", ("FamilyOrBusinessRlnInd",)),
         ("coi_policy", ("ConflictOfInterestPolicyInd",)), ("whistleblower", ("WhistleblowerPolicyInd",)),
         ("prof_fundraising", ("ProfessionalFundraisingInd",)), ("gaming", ("GamingActivitiesInd",)),
         ("foreign", ("ForeignActivitiesInd",)), ("pf_self_dealing", ("ActsFailToQlfyAsExceptionsInd",)),
         ("pay_official", ("PaymentToGovernmentOfficialInd",)), ("related_527", ("RelatedOrgSect527OrgInd",)),
         ("proxy_tax", ("SubjectToProxyTaxInd",)), ("tax_shelter", ("ProhibitedTaxShelterTransInd",)),
         ("donor_advised", ("DonorAdvisedFundInd", "DonorAdvisedFndsInd")),
         ("terminated", ("TerminateOperationsInd", "OrganizationDissolvedEtcInd")),
         ("audited", ("FSAuditedInd",)))

RELATED_KIND = {"IdRelatedTaxExemptOrgGrp": "exempt", "IdRelatedOrgTxblPartnershipGrp": "partnership",
                "IdRelatedOrgTxblCorpTrGrp": "corporation", "IdDisregardedEntitiesGrp": "disregarded"}
SCHED_O = re.compile(r"PART\s+VI\b[^0-9]*?(?:SECTION\s+A[^0-9]*?)?LINE\s*([25])(?![0-9A-Z])", re.I)


def clean_xml(xml):
    xml = xml.lstrip(b"\xef\xbb\xbf \r\n")
    xml = re.sub(rb'\sxmlns(:\w+)?="[^"]+"', b"", xml)
    xml = re.sub(rb"<(/?)\w+:", rb"<\1", xml)
    xml = re.sub(rb'\s\w+:\w+="[^"]*"', b"", xml)
    return ET.fromstring(xml)


def parse(xml, keep_eins=frozenset()):
    """Everything the map uses from one e-filed return. keep_eins: EINs of groups in the map, whose grants are all
    kept (otherwise grants to California recipients and the 200 largest)."""
    root = clean_xml(xml)
    out = {"officers": [], "grants": [], "related": [], "contractors": [], "pol527": [], "insiders": [],
           "fundraisers": [], "related_tx": [], "events": [], "flags": {}, "notes": {}}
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
    out["political_irs"] = num(root, "PoliticalExpendituresAmt", "DirectIndirectPltclExpendAmt")
    out["principal_officer"] = first(root, "PrincipalOfficerNm")
    out["filer_city"] = first(root, "CityNm")
    main = root.find(".//IRS990")
    for key, tags in MONEY:
        for t in tags:
            if main is None:
                break
            if t.endswith("Grp") or t == "FeesForServicesProfFundraising":
                g = main.find(t)
                v = F(g, "TotalAmt") if g is not None else None
            else:
                v = F(main, t)
            if v is not None:
                out[key] = v
                break
    if main is not None:
        fx = main.find("TotalFunctionalExpensesGrp")
        if fx is not None:
            out["program_exp"], out["mgmt_exp"], out["fundraising_col"] = (F(fx, "ProgramServicesAmt"),
                                                                           F(fx, "ManagementAndGeneralAmt"), F(fx, "FundraisingAmt"))
        ev = main.find("NetIncmFromFundraisingEvtGrp")
        out["events_net"] = F(ev, "TotalRevenueColumnAmt") if ev is not None else None
        out["events_gross"] = F(main, "FundraisingGrossIncomeAmt")
        out["events_contrib"] = F(main, "FundraisingAmt")
        lf, lt = main.find("LoansFromOfficersDirectorsGrp"), main.find("ReceivablesFromOfficersEtcGrp")
        out["loans_from_insiders"] = F(lf, "EOYAmt") if lf is not None else None
        out["loans_to_insiders"] = F(lt, "EOYAmt") if lt is not None else None
    pf = root.find(".//IRS990PF")
    if pf is not None:
        b = pf.find("Form990PFBalanceSheetsGrp")
        if b is not None:
            out["loans_from_insiders"] = F(b, "LoansFromOfficersEOYAmt")
            out["loans_to_insiders"] = F(b, "RcvblFromOfficersEOYAmt")
    for key, tags in FLAGS:
        v = flag(root, *tags)
        if v is not None:
            out["flags"][key] = v
    # the group's own words on family ties among its leaders (Part VI line 2) and a diversion of assets (line 5)
    for so in root.iter("IRS990ScheduleO"):
      for d in so.iter("SupplementalInformationDetail"):
        ref = T(d, "FormAndLineReferenceDesc") or ""
        m = SCHED_O.search(ref)
        txt = T(d, "ExplanationTxt")
        if m and txt and not re.search(r"\bSCH(EDULE|ED)?\.?\s+[A-Z]\b", ref, re.I):
            k = {"2": "family_ties", "5": "diversion"}[m.group(1)]
            out["notes"][k] = (out["notes"].get(k, "") + " " + re.sub(r"\s+", " ", txt)).strip()[:900]
    # officers, directors, key employees (990 Part VII; 990-EZ Part IV; 990-PF Part VIII)
    for tag, comp in (("Form990PartVIISectionAGrp", ("ReportableCompFromOrgAmt", "ReportableCompFromRltdOrgAmt", "OtherCompensationAmt")),
                      ("OfficerDirTrstKeyEmplGrp", ("CompensationAmt", "EmployeeBenefitProgramAmt")),
                      ("CompensationHighestPaidEmplGrp", ("CompensationAmt", "EmployeeBenefitsAmt")),
                      ("OfficerDirTrstKeyEmplInfoGrp", ("CompensationAmt",))):
        for g in root.iter(tag):
            nm = T(g, "PersonNm") or T(g, "BusinessName/BusinessNameLine1Txt")
            if not nm:
                continue
            roles = "".join(c for c, t in (("d", "IndividualTrusteeOrDirectorInd"), ("d", "InstitutionalTrusteeInd"),
                                           ("o", "OfficerInd"), ("k", "KeyEmployeeInd"),
                                           ("h", "HighestCompensatedEmployeeInd"), ("f", "FormerOfcrDirectorTrusteeInd"))
                            if flag(g, t))
            if tag == "CompensationHighestPaidEmplGrp":
                roles = "h"
            out["officers"].append({"name": nm, "title": T(g, "TitleTxt"),
                                    "comp": sum(F(g, c) or 0 for c in comp),
                                    "rel_comp": F(g, "ReportableCompFromRltdOrgAmt") or 0,
                                    "hours": F(g, "AverageHoursPerWeekRt", "AverageHrsPerWkDevotedToPosRt"),
                                    "roles": "".join(dict.fromkeys(roles))})
    for g in list(root.iter("ContractorCompensationGrp")) + list(root.iter("CompensationOfHghstPdCntrctGrp")):
        nm = (T(g, "ContractorName/BusinessName/BusinessNameLine1Txt") or T(g, "ContractorName/PersonNm")
              or T(g, "BusinessName/BusinessNameLine1Txt") or T(g, "PersonNm"))
        if nm:
            out["contractors"].append({"name": nm, "services": T(g, "ServicesDesc") or T(g, "ServiceTypeTxt"),
                                       "amount": F(g, "CompensationAmt") or 0,
                                       "city": T(g, "ContractorAddress/USAddress/CityNm") or T(g, "USAddress/CityNm")})
    grants = []
    for g in root.iter("RecipientTable"):
        nm = T(g, "RecipientBusinessName/BusinessNameLine1Txt")
        amt = (F(g, "CashGrantAmt") or 0) + (F(g, "NonCashAssistanceAmt") or 0)
        st, city = state_city(g)
        if nm and amt:
            grants.append({"name": nm, "ein": T(g, "RecipientEIN"), "amount": amt, "city": city, "state": st,
                           "purpose": T(g, "PurposeOfGrantTxt")})
    for g in root.iter("GrantOrContributionPdDurYrGrp"):
        nm = T(g, "RecipientBusinessName/BusinessNameLine1Txt") or T(g, "RecipientPersonNm")
        amt = F(g, "Amt") or 0
        st, city = state_city(g)
        if nm and amt:
            grants.append({"name": nm, "ein": None, "amount": amt, "city": city, "state": st,
                           "purpose": T(g, "GrantOrContributionPurposeTxt")})
    grants.sort(key=lambda o: -o["amount"])
    out["grants_count"] = len(grants)
    out["grants"] = [x for i, x in enumerate(grants)
                     if i < 200 or x["state"] == "CA" or (x["ein"] and x["ein"] in keep_eins)][:3000]
    # Schedule R: related organizations, then money and services moving between them (Part V line 2)
    for tag, kind in RELATED_KIND.items():
        for g in root.iter(tag):
            nm = T(g, "RelatedOrganizationName/BusinessNameLine1Txt") or T(g, "DisregardedEntityName/BusinessNameLine1Txt")
            if not nm:
                continue
            st, city = state_city(g)
            ctl = T(g, "DirectControllingEntityName/BusinessNameLine1Txt")
            out["related"].append({"name": nm, "ein": T(g, "EIN"), "relation": tag, "kind": kind,
                                   "control": T(g, "ControlledOrganizationInd"), "code": T(g, "ExemptCodeSectionTxt"),
                                   "entity": T(g, "EntityTypeTxt"), "domicile": T(g, "LegalDomicileStateCd") or T(g, "LegalDomicileForeignCountryCd"),
                                   "city": city, "state": st, "activity": T(g, "PrimaryActivitiesTxt"),
                                   "controller": ctl, "pct": F(g, "OwnershipPct"),
                                   "income": F(g, "TotalIncomeAmt", "ShareOfTotalIncomeAmt"),
                                   "assets": F(g, "EndOfYearAssetsAmt", "ShareOfEOYAssetsAmt")})
    for g in root.iter("TransactionsRelatedOrgGrp"):
        nm = T(g, "OtherOrganizationName/BusinessNameLine1Txt")
        if nm:
            out["related_tx"].append({"name": nm, "code": (T(g, "TransactionTypeTxt") or "").strip().upper()[:2],
                                      "amount": F(g, "InvolvedAmt") or 0, "method": T(g, "MethodOfAmountDeterminationTxt")})
    # Schedule C Part I-C: political organizations (section 527) it paid
    for g in root.iter("Section527PoliticalOrgGrp"):
        nm = T(g, "OrganizationBusinessName/BusinessNameLine1Txt") or any_name(g)[0]
        if nm:
            st, city = state_city(g)
            out["pol527"].append({"name": nm, "ein": T(g, "EIN"), "city": city, "state": st,
                                  "paid": F(g, "PaidInternalFundsAmt") or 0, "passed": F(g, "ContributionsRcvdDlvrAmt") or 0})
    # Schedule L: deals with its own insiders
    for tag, kind in (("DisqualifiedPersonExBnftTrGrp", "excess benefit"), ("LoansBtwnOrgInterestedPrsnGrp", "loan"),
                      ("GrntAsstBnftInterestedPrsnGrp", "grant"), ("BusTrInvolveInterestedPrsnGrp", "business")):
        for g in root.iter(tag):
            nm, is_ = any_name(g)
            rel = T(g, "RelationshipDescriptionTxt") or T(g, "RelationshipWithOrgTxt") or T(g, "RlnDisqualifiedPersonOrgTxt")
            item = {"kind": kind, "name": nm, "is": is_, "rel": rel,
                    "desc": T(g, "TransactionDesc") or T(g, "LoanPurposeTxt") or T(g, "TypeOfAssistanceTxt"),
                    "amount": F(g, "TransactionAmt", "OriginalPrincipalAmt", "CashGrantAmt") or 0}
            if kind == "loan":
                item.update({"balance": F(g, "BalanceDueAmt"), "from_org": flag(g, "LoanFromOrganizationInd"),
                             "to_org": flag(g, "LoanToOrganizationInd"), "default": flag(g, "DefaultInd"),
                             "approved": flag(g, "BoardOrCommitteeApprovalInd"), "written": flag(g, "WrittenAgreementInd")})
            elif kind == "business":
                item["share"] = flag(g, "SharingOfRevenuesInd")
            elif kind == "excess benefit":
                item["corrected"] = flag(g, "TransactionCorrectedInd")
            elif kind == "grant":
                item["purpose"] = T(g, "AssistancePurposeTxt")
            if nm or item["amount"]:
                out["insiders"].append(item)
    # 'See Part V' in place of a relationship: take the Schedule L Part V sentences that name the person
    part5 = [re.sub(r"\s+", " ", x.text).strip() for s in root.iter("IRS990ScheduleL")
             for d in s.iter("SupplementalInformationDetail") for x in d.iter("ExplanationTxt") if x.text]
    if part5:
        sents = [t for p_ in part5 for t in re.split(r"(?<=[.;])\s+", p_) if t]
        for it in out["insiders"]:
            if it["rel"] and not re.match(r"^\s*(SEE|REFER)\b", it["rel"], re.I):
                continue
            last = re.sub(r"[^A-Z ]", "", (it["name"] or "").upper()).split()
            last = [w for w in last if w not in ("JR", "SR", "II", "III", "IV", "MD", "PHD", "INC", "LLC")]
            hit = [t for t in sents if last and re.search(r"\b" + re.escape(last[-1]) + r"\b", t, re.I)]
            if hit:
                it["rel"] = re.sub(r"^RELATIONSHIP BETWEEN INTERESTED PERSON AND THE ORGANIZATION:\s*", "", " ".join(hit),
                                   flags=re.I)[:300]
    # Schedule G: professional fundraisers and its fundraising events
    for g in root.iter("FundraiserActivityInfoGrp"):
        nm = T(g, "OrganizationBusinessName/BusinessNameLine1Txt") or T(g, "PersonNm") or any_name(g)[0]
        if nm:
            st, city = state_city(g)
            out["fundraisers"].append({"name": nm, "activity": T(g, "ActivityTxt"), "city": city, "state": st,
                                       "custody": flag(g, "FundraiserControlOfFundsInd"),
                                       "gross": F(g, "GrossReceiptsAmt") or 0, "kept": F(g, "RetainedByContractorAmt") or 0,
                                       "net": F(g, "NetToOrganizationAmt") or 0})
    for g in root.iter("FundraisingEventInformationGrp"):
        names = [T(g, t) for t in ("Event1Nm", "Event2Nm")]
        out["events"].append({"names": [n for n in names if n], "gross": F(g, "GrossReceiptsTotalAmt") or 0,
                              "net": F(g, "NetIncomeSummaryAmt"), "count": F(g, "OtherEventsTotalCnt")})
    out["officers"].sort(key=lambda o: -o["comp"])
    out["officers"] = out["officers"][:100]
    out["contractors"].sort(key=lambda o: -o["amount"])
    out["insiders"].sort(key=lambda o: -(o["amount"] or 0))
    out["pol527"].sort(key=lambda o: -(o["paid"] + o["passed"]))
    return out


HISTORY_KEYS = ("revenue", "expenses", "assets", "net_assets", "contributions", "gov_grants", "program_revenue",
                "grants_paid", "officer_pay", "salaries", "employees", "political_irs", "lobbying_irs")


def history_row(d):
    """The few numbers kept from an older return, for a trend line."""
    top = max((o["comp"] for o in d.get("officers", [])), default=None)
    yr = int((d.get("tax_year") or "0")[:4] or 0) or None
    return {"year": yr, "form": d.get("form"), "top_pay": top, **{k: d.get(k) for k in HISTORY_KEYS if d.get(k) is not None}}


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


def anchored(db):
    """Organizations tied to the map by some source other than the 990s (the core), and those one step from the core
    on a core group's 990 or naming a core group on their own (a grantee, a related group). Groups found only further
    out are not read, so the set does not snowball from month to month through the 990s alone."""
    db.execute("""CREATE TEMP TABLE IF NOT EXISTS core AS SELECT id FROM entities e
          WHERE (kind = 'org' OR id IN (SELECT id FROM merged WHERE kind = 'org')) AND (
          EXISTS (SELECT 1 FROM edges x WHERE x.src = e.id AND x.source != 'irs990') OR
          EXISTS (SELECT 1 FROM edges x WHERE x.dst = e.id AND x.source != 'irs990'))""")
    db.execute("CREATE INDEX IF NOT EXISTS temp.ix_core ON core(id)")
    return {r[0] for r in db.execute("""
        SELECT id FROM core
        UNION SELECT dst FROM edges WHERE source = 'irs990' AND src IN (SELECT id FROM core)
        UNION SELECT src FROM edges WHERE source = 'irs990' AND dst IN (SELECT id FROM core)""")}


def match_graph(db, bmf):
    out = {}
    keep = anchored(db)
    for eid, name, norm, city in db.execute("SELECT k.id, e.name, k.norm, e.city FROM entity_keys k JOIN entities e ON e.id = k.id WHERE k.kind = 'org'"):
        if eid not in keep:
            continue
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
    """EIN -> its e-filed returns in the indexes, newest tax period first (several per period when amended)."""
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
    return {e: sorted(v, reverse=True)[:10] for e, v in best.items()}


def periods(choices):
    """The returns grouped by tax period, newest period first: [[return, ...], ...]."""
    out, seen = [], {}
    for c in choices:
        p = c[0][0]
        if p not in seen:
            seen[p] = len(out)
            out.append([])
        out[seen[p]].append(c)
    return out


class XmlCache:
    """Raw returns kept on disk (zlib) so a later parser can read them again without downloading."""
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=60)
        self.db.execute("CREATE TABLE IF NOT EXISTS xml (oid TEXT PRIMARY KEY, z BLOB)")
        self.lock = threading.Lock()
        self.have = {r[0] for r in self.db.execute("SELECT oid FROM xml")}
        self.pending = 0

    def get(self, oid):
        if oid not in self.have:
            return None
        with self.lock:
            r = self.db.execute("SELECT z FROM xml WHERE oid = ?", (oid,)).fetchone()
        return zlib.decompress(r[0]) if r else None

    def put(self, oid, x):
        z = zlib.compress(x, 6)
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO xml VALUES (?, ?)", (oid, z))
            self.have.add(oid)
            self.pending += 1
            if self.pending >= 500:
                self.db.commit()
                self.pending = 0

    def close(self):
        with self.lock:
            self.db.commit()
            self.db.close()


def fetch(oid, year, batch, cache=None):
    if cache is not None:
        x = cache.get(oid)
        if x:
            return x
    x = get(GT.format(oid))
    if not (x and x.lstrip(b"\xef\xbb\xbf \r\n\t")[:1] == b"<"):     # newer returns start with a byte-order mark
        x = from_irs_zip(year, batch, oid) if batch else None
    if x and cache is not None:
        cache.put(oid, x)
    return x


# ---------------------------------------------------------------- parsing in worker processes
_W = {}


def _init_worker(cache_path, keep):
    _W["db"] = sqlite3.connect(f"file:{cache_path}?mode=ro", uri=True, timeout=60)
    _W["keep"] = keep


def _parse_job(job):
    """(ein, latest object id, [older object ids]) -> (ein, full parse of the latest or None, [history rows])"""
    ein, oid, older = job
    def load(o):
        r = _W["db"].execute("SELECT z FROM xml WHERE oid = ?", (o,)).fetchone()
        return zlib.decompress(r[0]) if r else None
    d = None
    x = load(oid) if oid else None
    if x:
        try:
            d = parse(x, _W["keep"])
        except ET.ParseError:
            d = None
    hist = []
    for o in older:
        x = load(o)
        if not x:
            continue
        try:
            hist.append(history_row(parse(x)))
        except ET.ParseError:
            pass
    return ein, d, hist


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("graph"); p.add_argument("irs"); p.add_argument("out")
    p.add_argument("--workers", type=int, default=32, help="download threads")
    p.add_argument("--procs", type=int, default=max(1, (os.cpu_count() or 2)), help="parsing processes")
    p.add_argument("--history", type=int, default=2, help="earlier tax years to read for each group's trend")
    a = p.parse_args(argv)
    db = sqlite3.connect(a.graph)
    cache_json = {}
    if os.path.exists(a.out):
        for r in json.load(open(a.out)):
            if r.get("object_id") and r.get("parsed") and r.get("pv") == PARSER:
                cache_json[r["ein"]] = r
    log("reading IRS master file")
    bmf = load_bmf(a.irs)
    log("master file keys:", len(bmf))
    m = match_graph(db, bmf)
    log("organizations in the graph matched to an EIN:", len(m))
    eins = {r["EIN"].zfill(9) for _, _, r in m.values()}
    idx = load_index(a.irs, eins)
    log("with an e-filed return 2023-2026:", len(idx))
    xc = XmlCache(os.path.join(a.irs, "xml.sqlite"))
    log("returns already on disk:", len(xc.have))
    recs, todo = [], {}
    for norm, (eid, name, r) in m.items():
        ein = r["EIN"].zfill(9)
        rec = {"norm": norm, "name": r["NAME"], "ein": ein, "city": r["CITY"], "state": r["STATE"],
               "subsection": int(r["SUBSECTION"] or 0), "kind": SUBSECTION.get(r["SUBSECTION"], "tax-exempt organization"),
               "ntee": r["NTEE_CD"], "ruling": r["RULING"], "bmf_revenue": float(r["REVENUE_AMT"] or 0) or None,
               "bmf_assets": float(r["ASSET_AMT"] or 0) or None, "bmf_period": r["TAX_PERIOD"], "private_foundation": r["FOUNDATION"] in ("02", "03", "04")}
        old = cache_json.get(ein)
        if ein in idx and old and old.get("object_id") == next((c[3] for c in idx[ein]), None):
            rec.update({k: v for k, v in old.items() if k not in rec})     # newest return already read by this parser
        elif ein in idx:
            todo[ein] = rec
        recs.append(rec)
    log("groups to read:", len(todo))

    # 1. download: for each group the newest return that can be had, then one return for each of the earlier periods
    picked = {}
    def grab(ein):
        ps = periods(idx[ein])
        got = []
        for group in ps:
            for _, year, batch, oid, form in group:
                if fetch(oid, year, batch, xc):
                    got.append((oid, form))
                    break
            if len(got) > a.history:
                break
        return ein, got
    done = 0
    with ThreadPoolExecutor(a.workers) as ex:
        for fut in as_completed([ex.submit(grab, e) for e in todo]):
            ein, got = fut.result()
            picked[ein] = got
            done += 1
            if done % 2000 == 0:
                log(f"  downloaded for {done:,}/{len(todo):,} groups; returns on disk {len(xc.have):,}")
    xc.close()
    log("downloads done; returns on disk:", len(xc.have))

    # 2. parse in worker processes
    from concurrent.futures import ProcessPoolExecutor
    jobs = [(ein, got[0][0] if got else None, [o for o, _ in got[1:]]) for ein, got in picked.items()]
    keep = frozenset(eins)
    done = 0
    with ProcessPoolExecutor(a.procs, initializer=_init_worker, initargs=(os.path.join(a.irs, "xml.sqlite"), keep)) as ex:
        for ein, d, hist in ex.map(_parse_job, jobs, chunksize=20):
            rec = todo[ein]
            got = picked.get(ein) or []
            if got:
                rec["object_id"], rec["form"] = got[0]
            if d:
                rec.update({k: v for k, v in d.items() if v not in (None, [], "", {})})
                rec["year"] = int((d.get("tax_year") or "0")[:4] or 0) or None
                rec["parsed"] = True
                rec["pv"] = PARSER
            if hist:
                rec["history"] = hist
            done += 1
            if done % 5000 == 0:
                log(f"  parsed {done:,}/{len(jobs):,}")
    json.dump(recs, open(a.out, "w"))
    log("wrote", len(recs), "nonprofits;", sum(1 for r in recs if r.get("officers")), "with officers;",
        sum(1 for r in recs if r.get("history")), "with earlier years")


if __name__ == "__main__":
    main()
