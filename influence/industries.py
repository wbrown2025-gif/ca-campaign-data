"""Industry tags for companies, groups and committees, so money can be followed by sector.

    python -m influence.industries graph.db stage.duckdb lda.duckdb nonprofits_full.json calaccess.zip

Writes the table `tags(id, tag, why)` into graph.db. A name gets a tag from any of:
  - its own name (company lists and plain words such as "petroleum" or "data center")
  - the business description it gave when it registered to lobby in Sacramento
  - the FPPC's industry category for lobbyist employers
  - the business description it gave on federal lobbying reports
  - its IRS exempt-organization type and NTEE code
  - its donors: a committee or group that took at least half of $100,000 or more from donors of
    one industry gets that industry too ("funded 70% by oil and gas donors")
`why` keeps the first reason found, in that order, so a tag can always be explained.

Tags are leads for reading, not verdicts: a keyword match can be wrong, and the page says where each
tag came from.
"""
import io
import json
import re
import sqlite3
import sys
import time
import zipfile
from collections import defaultdict

import duckdb
import pandas as pd

from .normalize import org_key

T0 = time.time()

LABELS = {
    "ai": "Artificial intelligence",
    "datacenter": "Data centers and cloud",
    "tech": "Tech and internet",
    "crypto": "Crypto and digital assets",
    "telecom": "Telecom and cable",
    "gig": "Gig and app companies",
    "oil": "Oil and gas",
    "utility": "Utilities",
    "energy": "Clean energy",
    "realestate": "Real estate and building",
    "health": "Hospitals and health care",
    "pharma": "Drugs, biotech and pharmacy benefits",
    "insurance": "Insurance",
    "finance": "Banks, lenders and investors",
    "gambling": "Gambling, casinos and tribes",
    "tobacco": "Tobacco and vaping",
    "cannabis": "Cannabis",
    "alcohol": "Alcohol",
    "labor": "Unions",
    "police": "Police, prisons and public safety",
    "agriculture": "Agriculture and water",
    "transport": "Transportation and autos",
    "entertainment": "Entertainment and media",
    "retail": "Retail and restaurants",
    "legal": "Lawyers",
    "waste": "Waste and recycling",
    "education": "Schools and education",
    "environment": "Environmental groups",
    "c4": "501(c)(4) group: does not have to name its donors",
    "c6": "501(c)(6) trade group: does not have to name its donors",
}

# Name rules: (tag, pattern, exclusions). Patterns run on the upper-case name with punctuation kept.
NAME_RULES = [
    ("ai", r"\bOPEN ?AI\b|\bANTHROPIC\b|\bSCALE AI\b|\bHUGGING ?FACE\b|\bCOHERE\b|\bPERPLEXITY AI\b|\bCHARACTER[ .]?AI\b|"
           r"\bINFLECTION AI\b|\bSTABILITY AI\b|\bMIDJOURNEY\b|\bDATABRICKS\b|\bC3[ .]?AI\b|\bPALANTIR\b|\bNVIDIA\b|"
           r"\bCEREBRAS\b|\bSAMBANOVA\b|\bANYSCALE\b|\bXAI (CORP|HOLDINGS)\b|\bX\.AI\b|\bARTIFICIAL INTELLIGENCE\b|"
           r"\bMACHINE LEARNING\b|\b[A-Z0-9&.-]+ AI,? (INC|LLC|CORP|LTD|LABS|TECHNOLOGIES)\b|\bA\.I\.\b|"
           r"\bWAYMO\b|\bCRUISE LLC\b|\bZOOX\b",
     r"\bCENTER FOR\b|\bSAFETY\b|\bPOLICY\b|\bJUSTICE\b|\bINSTITUTE\b|\bFOUNDATION\b|\bSTUDENT"),
    ("datacenter", r"\bDATA ?CENT(ER|RE)S?\b|\bEQUINIX\b|\bDIGITAL REALTY\b|\bCYRUSONE\b|\bCORESITE\b|\bVANTAGE DATA\b|"
                   r"\bALIGNED DATA\b|\bSTACK INFRASTRUCTURE\b|\bCOLOGIX\b|\bFLEXENTIAL\b|\bQTS (REALTY|DATA)\b|"
                   r"\bNTT GLOBAL DATA\b|\bEDGECORE\b|\bHYPERSCALE\b|\bCOLOCATION\b|\bSWITCH,? LTD\b",
     r"LEGISLATIVE DATA|WELFARE DATA|WEALTH DATA|RESOURCE DATA|INFORMATION"),
    ("tech", r"\bGOOGLE\b|\bALPHABET INC\b|\bMETA PLATFORMS\b|\bFACEBOOK\b|\bAPPLE (INC|COMPUTER)\b|\bMICROSOFT\b|"
             r"\bAMAZON(\.COM| WEB SERVICES| SERVICES| DATA SERVICES|,? INC)\b|\bORACLE (AMERICA|CORP)|\bSALESFORCE\b|"
             r"\bADOBE\b|\bINTEL CORP|\bCISCO\b|\bIBM\b|\bINTERNATIONAL BUSINESS MACHINES\b|\bHEWLETT|\bHP INC\b|"
             r"\bDELL TECHNOLOGIES\b|\bQUALCOMM\b|\bADVANCED MICRO DEVICES\b|\bBROADCOM\b|\bSNAP,? INC\b|\bTWITTER\b|"
             r"\bX CORP\b|\bPINTEREST\b|\bREDDIT\b|\bTIKTOK\b|\bBYTEDANCE\b|\bYAHOO\b|\bEBAY\b|\bPAYPAL\b|\bSTRIPE,? INC\b|"
             r"\bYELP\b|\bAIRBNB\b|\bNETFLIX\b|\bTECHNET\b|\bCHAMBER OF PROGRESS\b|\bINTERNET ASSOCIATION\b|"
             r"\bCOMPUTING TECHNOLOGY INDUSTRY\b|\bSOFTWARE\b|\bSEMICONDUCTOR|\bSILICON VALLEY LEADERSHIP\b|"
             r"\bTECH(NOLOGY)? NETWORK\b|\bCALIFORNIA TECHNOLOGY COUNCIL\b|\bNETCHOICE\b|\bWORKDAY\b|\bSERVICENOW\b|"
             r"\bINTUIT\b|\bLINKEDIN\b|\bZOOM VIDEO\b|\bDROPBOX\b|\bPALO ALTO NETWORKS\b|\bAPPLIED MATERIALS\b|"
             r"\bTESLA\b|\bSPACEX\b|\bSPACE EXPLORATION TECHNOLOGIES\b", r"\bAMAZON WATCH\b|\bAMAZON CONSERVATION\b"),
    ("crypto", r"CRYPTO|\bBITCOIN\b|BLOCKCHAIN|\bCOINBASE\b|\bRIPPLE LABS\b|\bKRAKEN\b|\bPAYWARD\b|\bGEMINI TRUST\b|"
               r"\bCIRCLE INTERNET\b|\bBINANCE\b|\bFTX\b|\bDIGITAL ASSETS?\b|\bDIGITAL CURRENC|\bSTABLECOIN|\bWEB ?3\b|"
               r"\bFAIRSHAKE\b|\bPROTECT PROGRESS\b|\bDEFEND AMERICAN JOBS\b|\bCHAMBER OF DIGITAL COMMERCE\b|"
               r"\bANDREESSEN HOROWITZ\b|\bA16Z\b|\bPARADIGM OPERATIONS\b|\bDIGITAL CURRENCY GROUP\b|\bBITGO\b|"
               r"\bANCHORAGE DIGITAL\b|\bUNISWAP\b|\bOPENSEA\b|\bMARATHON DIGITAL\b|\bRIOT PLATFORMS\b|\bBITCOIN DEPOT\b|"
               r"\bATHENA BITCOIN\b|\bCOINME\b|\bCOINFLIP\b", None),
    ("telecom", r"\bAT ?& ?T\b|\bVERIZON\b|\bT-MOBILE\b|\bSPRINT CORP|\bCOMCAST\b|\bCHARTER COMMUNICATIONS\b|"
                r"\bCOX COMMUNICATIONS\b|\bFRONTIER COMMUNICATIONS\b|\bCTIA\b|\bCALIFORNIA CABLE\b|\bTELECOM|"
                r"\bWIRELESS\b|\bBROADBAND\b|\bCROWN CASTLE\b|\bAMERICAN TOWER\b|\bCONSOLIDATED COMMUNICATIONS\b", None),
    ("gig", r"\bUBER\b|\bLYFT\b|\bDOORDASH\b|\bINSTACART\b|\bMAPLEBEAR\b|\bPOSTMATES\b|\bGRUBHUB\b|\bTASKRABBIT\b|"
            r"\bAPP-BASED\b|\bSHIPT\b", None),
    ("oil", r"\bCHEVRON\b|\bEXXON|\bVALERO\b|\bPHILLIPS 66\b|\bMARATHON PETROLEUM\b|\bPBF\b|\bTESORO\b|\bANDEAVOR\b|"
            r"\bSHELL OIL\b|\bBP AMERICA\b|\bAERA ENERGY\b|\bCALIFORNIA RESOURCES CORP|\bBERRY (PETROLEUM|CORP)|"
            r"\bWESTERN STATES PETROLEUM\b|\bINDEPENDENT PETROLEUM\b|PETROLEUM|\bOIL\b|\bREFIN(ERY|ERIES|ING)\b|"
            r"\bOCCIDENTAL\b|\bHILCORP\b|\bSENTINEL PEAK\b|\bE&B NATURAL\b|\bKERN COUNTY TAXPAYERS\b",
     r"\bOLIVE OIL\b|\bESSENTIAL OIL"),
    ("utility", r"\bPACIFIC GAS (AND|&) ELECTRIC\b|\bPG ?& ?E\b|\bSOUTHERN CALIFORNIA EDISON\b|\bEDISON INTERNATIONAL\b|"
                r"\bSEMPRA\b|\bSAN DIEGO GAS\b|\bSOUTHERN CALIFORNIA GAS\b|\bSOCALGAS\b|\bLIBERTY UTILITIES\b|"
                r"\bPACIFICORP\b|\bSOUTHWEST GAS\b|\bCALIFORNIA WATER SERVICE\b|\bGOLDEN STATE WATER\b|"
                r"\bSAN JOSE WATER\b|\bCALIFORNIA AMERICAN WATER\b|\bUTILIT(Y|IES)\b", r"\bUTILITY WORKERS\b|DISTRICT"),
    ("energy", r"\bSOLAR\b|\bWIND (ENERGY|POWER)\b|\bRENEWABLE|\bCLEAN ENERGY\b|\bENERGY STORAGE\b|\bGEOTHERMAL\b|"
               r"\bHYDROGEN\b|\bSUNRUN\b|\bSUNPOWER\b|\bNEXTERA\b|\bCALSEIA\b|\bCOMMUNITY CHOICE\b|\bBATTERY STORAGE\b|"
               r"\bCLEAN POWER\b", None),
    ("realestate", r"\bREAL ESTATE\b|\bREALTORS?\b|\bPROPERTIES\b|\bHOMEBUILD|\bBUILDING INDUSTRY\b|\bAPARTMENT|"
                   r"\bDEVELOPERS?\b|\bLAND (CO|COMPANY)\b|\bIRVINE COMPANY\b|\bLENNAR\b|\bKB HOME\b|\bTOLL BROTHERS\b|"
                   r"\bPROLOGIS\b|\bINVITATION HOMES\b|\bNAIOP\b|\bCBRE\b|\bBUSINESS PROPERTIES\b|\bRENTAL HOUSING\b|"
                   r"\bHOMES,? (INC|LLC)\b", None),
    ("health", r"\bHOSPITAL|\bHEALTH ?CARE\b|\bHEALTH (SYSTEM|PLAN|NET|SERVICES|NETWORK)\b|\bKAISER\b|\bDIGNITY HEALTH\b|"
               r"\bSUTTER HEALTH\b|\bCEDARS-SINAI\b|\bPROVIDENCE\b|\bPHYSICIANS\b|\bMEDICAL (ASSOCIATION|GROUP|CENTER)\b|"
               r"\bDENTAL\b|\bDAVITA\b|\bFRESENIUS\b|\bCLINIC\b|\bNURSING\b|\bAMBULANCE\b", None),
    ("pharma", r"PHARMA|\bPHRMA\b|BIOTECH|\bBIOSCIENCE|\bTHERAPEUTICS\b|\bGILEAD\b|\bAMGEN\b|\bGENENTECH\b|\bPFIZER\b|"
               r"\bABBVIE\b|\bMERCK\b|\bELI LILLY\b|\bJOHNSON (&|AND) JOHNSON\b|\bBRISTOL[- ]MYERS\b|\bNOVARTIS\b|"
               r"\bSANOFI\b|\bASTRAZENECA\b|\bTEVA\b|\bPHARMACY BENEFIT\b|\bCVS\b|\bEXPRESS SCRIPTS\b|\bOPTUM\b|\bBIOCOM\b|"
               r"\bLIFE SCIENCES\b|\bWALGREEN", None),
    ("insurance", r"INSURANCE|\bSTATE FARM\b|\bALLSTATE\b|\bFARMERS GROUP\b|\bMERCURY GENERAL\b|\bBLUE SHIELD\b|"
                  r"\bANTHEM\b|\bAFLAC\b|\bPERSONAL INSURANCE FEDERATION\b|\bUNDERWRITERS\b|\bMUTUAL (LIFE|INSURANCE)\b", None),
    ("finance", r"\bBANK\b|\bBANCORP\b|\bBANKERS\b|\bCREDIT UNION|\bWELLS FARGO\b|\bJP ?MORGAN\b|\bGOLDMAN SACHS\b|"
                r"\bBLACKROCK\b|\bBLACKSTONE\b|\bPRIVATE EQUITY\b|\bCAPITAL (MANAGEMENT|PARTNERS|GROUP|ADVISORS)\b|"
                r"\bINVESTMENTS?\b|\bSECURITIES\b|\bVENTURE (CAPITAL|PARTNERS)\b|\bLENDING\b|\bLENDERS\b|\bMORTGAGE\b|"
                r"\bPAYDAY\b|\bINSTALLMENT LENDERS\b|\bVISA (INC|USA)\b|\bMASTERCARD\b|\bAMERICAN EXPRESS\b|\bCHARLES SCHWAB\b",
     r"\bFOOD BANK\b|\bBLOOD BANK\b"),
    ("gambling", r"\bCASINO|\bGAMING\b|\bRANCHERIA\b|\bBAND OF\b.*\bINDIANS\b|\bTRIB(E|AL)\b|\bCARD ?ROOMS?\b|"
                 r"\bCARD CLUB\b|\bSPORTS BETTING\b|\bDRAFTKINGS\b|\bFANDUEL\b|\bBETMGM\b|\bRACETRACK\b|\bSANTA ANITA\b|"
                 r"\bHORSE RACING\b|\bSWEEPSTAKES\b|\bINDIAN NATION\b|\bPAUMA\b|\bPECHANGA\b|\bAGUA CALIENTE\b|"
                 r"\bMORONGO\b|\bSAN MANUEL\b|\bYOCHA DEHE\b|\bSYCUAN\b|\bBARONA\b|\bVIEJAS\b", r"\bVIDEO GAMING\b"),
    ("tobacco", r"TOBACCO|\bALTRIA\b|\bPHILIP MORRIS\b|\bREYNOLDS AMERICAN\b|\bJUUL\b|\bVAPOR\b|\bVAPE\b|\bSWEDISH MATCH\b|"
                r"\bCIGAR", None),
    ("cannabis", r"CANNABIS|MARIJUANA|\bDISPENSAR|\bWEEDMAPS\b|\bEAZE\b|\bGLASS HOUSE\b|\bHEMP\b", None),
    ("alcohol", r"\bBREW(ER|ERS|ERY|ING)\b|\bBEER\b|\bWINERY|\bWINE INSTITUTE\b|\bVINTNERS\b|\bSPIRITS\b|\bDISTILL|"
                r"\bANHEUSER\b|\bDIAGEO\b|\bGALLO\b|\bCONSTELLATION BRANDS\b|\bBEVERAGE ALCOHOL\b", None),
    ("labor", r"\bUNION\b|\bLOCAL (NO\.? ?)?\d+|\bSEIU\b|\bTEAMSTERS\b|\bAFSCME\b|\bFEDERATION OF TEACHERS\b|"
              r"\bTEACHERS ASSOCIATION\b|\bLABORERS\b|\bCARPENTERS\b|\bELECTRICAL WORKERS\b|\bIBEW\b|\bBUILDING TRADES\b|"
              r"\bFIRE ?FIGHTERS\b|\bUNITED FOOD\b|\bUFCW\b|\bUNITE HERE\b|\bAFL-CIO\b|\bBROTHERHOOD\b|\bPLUMBERS\b|"
              r"\bPIPEFITTERS\b|\bOPERATING ENGINEERS\b|\bIRON ?WORKERS\b|\bSHEET METAL\b|\bWORKERS UNITED\b|"
              r"\bSCHOOL EMPLOYEES ASSOCIATION\b|\bPROFESSIONAL ENGINEERS IN CALIFORNIA\b|\bNURSES ASSOCIATION\b|"
              r"\bEMPLOYEES ASSOCIATION\b|\bSTATE COUNCIL OF SERVICE EMPLOYEES\b|\bSAG-AFTRA\b|\bUNITED AUTO WORKERS\b|"
              r"\bUAW\b|\bWORKERS'? (UNION|COUNCIL)\b", r"\bCREDIT UNION\b|\bUNION BANK\b|\bUNION PACIFIC\b|"
                                                       r"\bUNION SCHOOL DISTRICT\b|\bUNION CITY\b|\bUNION HIGH\b|\bAMERICAN CIVIL LIBERTIES UNION\b"),
    ("police", r"\bPOLICE\b|\bSHERIFF|\bPEACE OFFICERS\b|\bCORRECTIONAL\b|\bPROBATION\b|\bDEPUTY SHERIFFS\b|"
               r"\bGEO GROUP\b|\bCORECIVIC\b|\bHIGHWAY PATROL\b|\bPRISON GUARDS\b", None),
    ("agriculture", r"\bFARM(S|ERS|ING)?\b|\bAGRICULTUR|\bGROWERS\b|\bRANCH(ES|ERS|ING)?\b|\bDAIRY\b|\bCATTLE\b|\bALMOND|"
                    r"\bWESTERN GROWERS\b|\bIRRIGATION\b|\bWESTLANDS\b|\bCITRUS\b|\bVINEYARD|\bORCHARD", r"\bFARMERS INSURANCE\b"),
    ("transport", r"\bAIRLINES?\b|\bTRUCKING\b|\bRAILROAD\b|\bUNION PACIFIC\b|\bBNSF\b|\bTOYOTA\b|\bGENERAL MOTORS\b|"
                  r"\bFORD MOTOR\b|\bAUTO DEALERS\b|\bNEW CAR DEALERS\b|\bAUTOMOBILE\b|\bTOWING\b|\bTRANSIT\b|\bLOGISTICS\b",
     r"\bTRANSIT DISTRICT\b|\bTRANSIT AUTHORITY\b"),
    ("entertainment", r"\bSTUDIOS?\b|\bPICTURES\b|\bENTERTAINMENT\b|\bMOTION PICTURE\b|\bWALT DISNEY\b|\bDISNEY\b|"
                      r"\bWARNER\b|\bPARAMOUNT\b|\bNBCUNIVERSAL\b|\bSONY\b|\bSPOTIFY\b|\bLIVE NATION\b|\bELECTRONIC ARTS\b|"
                      r"\bACTIVISION\b|\bVIDEO GAM|\bBROADCAST", None),
    ("retail", r"\bRETAIL|\bWALMART\b|\bWAL-MART\b|\bTARGET CORP|\bHOME DEPOT\b|\bCOSTCO\b|\bSAFEWAY\b|\bALBERTSONS\b|"
               r"\bKROGER\b|\bRALPHS\b|\bGROCER|\bRESTAURANT|\bMCDONALD'?S\b|\bSTARBUCKS\b|\bIN-N-OUT\b|\bFRANCHISE", None),
    ("legal", r"\bATTORNEYS?\b|\bLAW (OFFICES?|GROUP|FIRM|CORPORATION)\b|\bTRIAL LAWYERS\b|\bCONSUMER ATTORNEYS\b|"
              r"\bLAWYERS\b", None),
    ("waste", r"\bWASTE\b|RECYCL|\bREPUBLIC SERVICES\b|\bRECOLOGY\b|\bATHENS SERVICES\b|\bDISPOSAL\b", None),
    ("education", r"\bCHARTER SCHOOL|\bSCHOOLS ASSOCIATION\b|\bUNIVERSITY\b|\bCOLLEGES?\b|\bSTUDENTS\b|\bEDUCATION\b", None),
    ("environment", r"\bSIERRA CLUB\b|\bNATURAL RESOURCES DEFENSE\b|\bNRDC\b|\bENVIRONMENT|\bCONSERVATION\b|"
                    r"\bCLIMATE\b|\bAUDUBON\b|\bEARTHJUSTICE\b|\bLEAGUE OF CONSERVATION VOTERS\b|\bCOASTKEEPER\b|"
                    r"\bBAYKEEPER\b|\bCENTER FOR BIOLOGICAL DIVERSITY\b|\bGREENPEACE\b|\bSURFRIDER\b", None),
]

# Rules for business descriptions (lobbying registrations, federal reports). Broader words are fine here.
DESC_RULES = [
    ("ai", r"ARTIFICIAL INTELLIGENCE|\bA\.?I\.?\b|MACHINE LEARNING|LARGE LANGUAGE"),
    ("datacenter", r"DATA ?CENT(ER|RE)S? (DEVELOP|OPERAT|COMPANY|PROVIDER|INFRASTRUCTURE)|COLOCATION|HYPERSCALE"),
    ("tech", r"TECHNOLOG|SOFTWARE|INTERNET|COMPUTER|SEMICONDUCTOR|SOCIAL MEDIA|E-COMMERCE|ONLINE (PLATFORM|MARKETPLACE)"),
    ("crypto", r"CRYPTO|BLOCKCHAIN|DIGITAL (CURRENC|ASSET)|BITCOIN|VIRTUAL CURRENC|STABLECOIN"),
    ("telecom", r"TELECOM|WIRELESS|BROADBAND|CABLE (TV|TELEVISION)"),
    ("gig", r"RIDESHAR|RIDE-SHAR|APP-BASED|DELIVERY PLATFORM|GIG "),
    ("oil", r"\bOIL\b|PETROLEUM|REFIN(ER|IN)"),
    ("utility", r"\bUTILIT(Y|IES)\b|ELECTRIC (UTILITY|COMPANY)|GAS (UTILITY|COMPANY)"),
    ("energy", r"SOLAR|RENEWABLE|CLEAN ENERGY|ENERGY STORAGE|WIND ENERGY|GEOTHERMAL"),
    ("realestate", r"REAL ESTATE|HOMEBUILD|PROPERTY (MANAGEMENT|DEVELOPMENT|OWNER)|HOUSING DEVELOP|LAND DEVELOP"),
    ("health", r"HEALTH|HOSPITAL|MEDICAL|PHYSICIAN|DENTAL"),
    ("pharma", r"PHARMA|BIOTECH|LIFE SCIENCE|DRUG|BIOPHARM"),
    ("insurance", r"INSURANCE"),
    ("finance", r"\bBANK|INVESTMENT|FINANCIAL SERVICES|PRIVATE EQUITY|SECURITIES|LENDING|ASSET MANAGEMENT"),
    ("gambling", r"GAMING|CASINO|GAMBLING|\bTRIB(E|AL)\b|CARDROOM|WAGER"),
    ("tobacco", r"TOBACCO|VAPOR|NICOTINE|CIGAR"),
    ("cannabis", r"CANNABIS|MARIJUANA"),
    ("alcohol", r"BREW|WINE|SPIRITS|ALCOHOL"),
    ("labor", r"LABOR UNION|\bUNION\b|LABOR ORGANIZATION"),
    ("agriculture", r"AGRICULTUR|FARM|GROWER|DAIRY|RANCH"),
    ("transport", r"TRANSPORTATION|TRUCKING|AUTOMOTIVE|AUTOMOBILE|AVIATION|AIRLINE|RAILROAD"),
    ("entertainment", r"ENTERTAINMENT|MOTION PICTURE|\bFILM\b|MUSIC|VIDEO GAME"),
    ("retail", r"RETAIL|RESTAURANT|GROCER"),
    ("waste", r"WASTE|RECYCL"),
]

# FPPC "nature and interest" categories for lobbyist employers (LOOKUP_CODES_CD, code type 40300)
FPPC = {"40301": "agriculture", "40302": "education", "40303": "entertainment", "40304": "finance",
        "40306": "health", "40307": "labor", "40308": "legal", "40309": "retail", "40310": None,
        "40311": "retail", "40313": "oil", "40316": "labor", "40317": "realestate", "40318": "transport",
        "40319": "utility"}
FPPC_NAMES = {"40301": "Agriculture", "40302": "Education", "40303": "Entertainment/recreation",
              "40304": "Finance/insurance", "40306": "Health", "40307": "Labor unions", "40308": "Legal",
              "40309": "Lodging/restaurants", "40311": "Merchandise/retail", "40313": "Oil and gas",
              "40316": "Public employees", "40317": "Real estate", "40318": "Transportation", "40319": "Utilities"}

NTEE = [("health", r"^E"), ("education", r"^B"), ("environment", r"^C"), ("labor", r"^J40")]
PROPAGATE_MIN, PROPAGATE_SHARE = 100_000, 0.5
SKIP_PROPAGATE = {"c4", "c6", "education", "legal"}


def log(*a):
    print(f"{time.time() - T0:6.0f}s", *a, flush=True)


def compile_rules():
    out = []
    for tag, pat, excl in NAME_RULES:
        out.append((tag, re.compile(pat), re.compile(excl) if excl else None))
    return out


def main(argv=None):
    graph, stage, lda, np_path, zpath = (argv or sys.argv[1:])[:5]
    g = sqlite3.connect(graph)
    tags = {}   # (id, tag) -> why

    def add(eid, tag, why):
        if eid is not None and tag and (eid, tag) not in tags:
            tags[(eid, tag)] = why

    log("reading names")
    ents = g.execute("""select id, kind, name, norm, coalesce(ext_id, '') from entities
                        where kind in ('org', 'firm', 'committee')""").fetchall()
    by_ext, by_norm = defaultdict(list), {}
    for eid, kind, name, norm, ext in ents:
        if ext:
            by_ext[ext].append(eid)
        if kind == "org":
            by_norm[norm] = eid
    for norm, eid in g.execute("select norm, id from merged where kind = 'org'"):     # names folded into another node
        by_norm.setdefault(norm, eid)
    for eid, kind, name, norm, ext in ents:     # committees answer to their own name too
        if kind == "committee":
            by_norm.setdefault(org_key(name), eid)
    log(f"{len(ents):,} companies, groups and committees")

    rules = compile_rules()
    for eid, kind, name, norm, ext in ents:
        up = (name or "").upper()
        for tag, pat, excl in rules:
            if pat.search(up) and not (excl and excl.search(up)):
                add(eid, tag, "name")
    log("name rules:", len(tags))

    desc_rules = [(t, re.compile(p)) for t, p in DESC_RULES]

    def describe(eid, text, where):
        up = (text or "").upper()
        if not up.strip():
            return
        for tag, pat in desc_rules:
            if pat.search(up):
                add(eid, tag, f"{where}: “{text.strip()[:80]}”")

    log("state lobbying registrations")
    # A lobbying firm files one registration per client, so match each description to the client's own name,
    # and use the filer id only when the filer is the company itself.
    s = duckdb.connect(stage, read_only=True)
    kinds = {eid: kind for eid, kind, *_ in ents}
    for filer, last, ind, bus, main in s.execute("""
            select filer_id, upper(trim(last)), any_value(ind_descr), any_value(bus_descr), any_value(descrip)
            from lreg where form in ('F602', 'F603') and coalesce(ind_descr, bus_descr) is not null
            group by 1, 2""").fetchall():
        # A one-word business line that the registration's own description does not back up is a form slip
        # (Scout Motors, an electric vehicle maker, filed "CRYPTO").
        if main:
            ind, bus = [t if not t or len(t.split()) > 1 or t.strip().upper() in main.upper() else None for t in (ind, bus)]
        eid = by_norm.get(org_key(last or ""))
        if eid is None:
            own = [e for e in by_ext.get(str(filer), []) if kinds.get(e) != "firm"]
            eid = own[0] if len(own) == 1 else None
        if eid is not None and kinds.get(eid) != "firm":
            for text in (bus, ind):
                describe(eid, text, "Sacramento lobbying registration")
    log("  after registrations:", len(tags))

    log("FPPC industry categories")
    with zipfile.ZipFile(zpath) as z:
        latest = {}
        with z.open("CalAccess/DATA/FILER_INTERESTS_CD.TSV") as f:
            for line in io.TextIOWrapper(f, encoding="latin-1"):
                p = line.rstrip("\n").split("\t")
                if len(p) >= 3 and p[0].isdigit():
                    if p[0] not in latest or p[1] >= latest[p[0]][0]:
                        latest[p[0]] = (p[1], p[2])
        with z.open("CalAccess/DATA/LOBBYIST_EMPLOYER1_CD.TSV") as f:
            for line in io.TextIOWrapper(f, encoding="latin-1"):
                p = line.rstrip("\n").split("\t")
                if len(p) >= 7 and p[0].isdigit():
                    if p[0] not in latest or p[1] >= latest[p[0]][0]:
                        latest[p[0]] = (p[1], p[6])
    n = 0
    for filer, (_, code) in latest.items():
        tag = FPPC.get(code)
        if tag:
            for eid in by_ext.get(filer, []):
                add(eid, tag, f"FPPC lobbying category: {FPPC_NAMES.get(code, code)}")
                n += 1
    log("  lobbyist employers with a category:", n)

    log("federal lobbying descriptions")
    l = duckdb.connect(lda, read_only=True)
    for client, desc in l.execute("""select client, mode(client_desc) from filings
                                     where client_desc is not null and client_desc != '' group by client""").fetchall():
        eid = by_norm.get(org_key(client))
        if eid is not None:
            describe(eid, desc, "federal lobbying report")
    log("  after federal:", len(tags))

    log("IRS exempt types")
    for rec in json.load(open(np_path)):
        eid = by_norm.get(rec.get("norm"))
        if eid is None:
            continue
        sub = str(rec.get("subsection") or "")
        if sub == "4":
            add(eid, "c4", "IRS: 501(c)(4) social welfare group")
        elif sub == "6":
            add(eid, "c6", "IRS: 501(c)(6) trade association or chamber")
        elif sub == "5":
            add(eid, "labor", "IRS: 501(c)(5) labor or farm group")
        ntee = rec.get("ntee") or ""
        for tag, pat in NTEE:
            if re.match(pat, ntee):
                add(eid, tag, f"IRS activity code {ntee}")
    log("  after IRS:", len(tags))

    log("donor-funded tags")
    tag_of = defaultdict(set)
    for (eid, tag) in tags:
        if tag not in SKIP_PROPAGATE:
            tag_of[eid].add(tag)
    got = defaultdict(float)
    by_tag = defaultdict(float)
    cur = g.execute("""select src, dst, total from links where type = 'gave' and total > 0""")
    while True:
        rows = cur.fetchmany(500_000)
        if not rows:
            break
        for src, dst, total in rows:
            got[dst] += total
            for t in tag_of.get(src, ()):
                by_tag[(dst, t)] += total
    n = 0
    for (dst, t), amt in by_tag.items():
        tot = got[dst]
        if kinds.get(dst) in ("committee", "org") and tot >= PROPAGATE_MIN and amt / tot >= PROPAGATE_SHARE:
            add(dst, t, f"funded {round(100 * amt / tot)}% by {LABELS[t].lower()} donors")
            n += 1
    log("  committees and groups tagged by their donors:", n)

    g.execute("drop table if exists tags")
    g.execute("create table tags (id INTEGER, tag TEXT, why TEXT, primary key (id, tag))")
    g.executemany("insert into tags values (?, ?, ?)", [(e, t, w) for (e, t), w in tags.items()])
    g.execute("create index if not exists ix_tags_tag on tags(tag)")
    g.execute("insert or replace into meta values ('industry_tags', ?)", (time.strftime("%Y-%m-%d"),))
    g.commit()
    counts = defaultdict(int)
    for (_, t) in tags:
        counts[t] += 1
    log("tags written:", len(tags), dict(sorted(counts.items(), key=lambda x: -x[1])))


if __name__ == "__main__":
    main()
