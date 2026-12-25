"""Name normalization used to decide when two filing rows are the same entity.

Rules are deliberately conservative. Organizations merge on a normalized name
(legal suffixes and punctuation dropped). People merge only on last name,
first given name and city, because same-name collisions are the main risk.
"""
import re
import unicodedata
from datetime import date

ORG_SUFFIXES = {
    "INC", "INCORPORATED", "LLC", "LLP", "LP", "LTD", "CORP", "CORPORATION",
    "CO", "COMPANY", "PC", "PLLC", "APC", "PLC", "NA", "USA",
}
LEADING = {"THE"}
VAGUE = {"GROUP", "COMPANY", "SERVICES", "HOLDINGS", "PARTNERS", "ASSOCIATES", "CONSULTING", "PROPERTIES", "ENTERPRISES",
         "INVESTMENTS", "MANAGEMENT", "INTERNATIONAL", "INC", "LLC", "LP", "LTD", "CORP"}
JUNK_EMPLOYERS = {
    "", "NA", "N A", "NONE", "RETIRED", "NOT EMPLOYED", "SELF", "SELF EMPLOYED",
    "SELFEMPLOYED", "HOMEMAKER", "UNEMPLOYED", "STUDENT", "NOT APPLICABLE",
    "INFORMATION REQUESTED", "REQUESTED", "DISABLED", "VARIOUS", "N", "X",
    "SELF EMPLOYEED", "RETIRED RETIRED", "NULL", "UNKNOWN",
}
_ws = re.compile(r"\s+")
_punct = re.compile(r"[^A-Z0-9 ]+")


def clean(s):
    """Uppercase, accents folded (GONZÁLEZ -> GONZALEZ), '&' to AND, drop punctuation, collapse spaces."""
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    s = s.upper().replace("&", " AND ")
    s = _punct.sub(" ", s)
    return _ws.sub(" ", s).strip()


TOKEN_MAP = {"ASSOC": "ASSOCIATION", "ASSN": "ASSOCIATION", "ASSOCS": "ASSOCIATES",
             "CMTE": "COMMITTEE", "COMM": "COMMITTEE", "INTL": "INTERNATIONAL",
             "NATL": "NATIONAL", "DEPT": "DEPARTMENT", "UNIV": "UNIVERSITY"}


def org_key(name):
    """Normalized organization name: suffixes, 'THE' and aka-notes removed.

    State committee names are filed as "RIVAS FOR ASSEMBLY 2024; ROBERT"; the
    part after the semicolon is moved to the front so it matches how donors
    write the same committee.
    """
    s = re.sub(r"\(.*?\)", " ", (name or "").upper())
    if s.count(";") == 1:
        head, tail = s.split(";")
        s = f"{tail} {head}"
    s = s.replace("POLITICAL ACTION COMMITTEE", "PAC")
    toks = [TOKEN_MAP.get(t, t) for t in clean(s).split()]
    if toks and toks[0] in ("CA", "CALIF"):
        toks[0] = "CALIFORNIA"
    while toks and toks[0] in LEADING:
        toks = toks[1:]
    # a company typed into the person boxes comes out backwards: "Inc. Lyft"
    if len(toks) > 1 and toks[0] in ("INC", "LLC", "LLP", "CORP") and " ".join(toks[1:]) not in VAGUE:
        toks = toks[1:]
    # "AND ITS AFFILIATES" style tails do not change who the donor is
    joined = re.sub(r" AND (ITS )?AFFILIATE[SD]?( ENTITIES)?$", "", " ".join(toks))
    toks = joined.split()
    while len(toks) > 1 and toks[-1] in ORG_SUFFIXES:
        toks = toks[:-1]
    return " ".join(toks)


NICKNAMES = {
    "CHRIS": "CHRISTOPHER", "MIKE": "MICHAEL", "BOB": "ROBERT", "ROB": "ROBERT", "BOBBY": "ROBERT",
    "BILL": "WILLIAM", "BILLY": "WILLIAM", "WILL": "WILLIAM", "JIM": "JAMES", "JIMMY": "JAMES",
    "TOM": "THOMAS", "DAN": "DANIEL", "DANNY": "DANIEL", "DAVE": "DAVID", "JOE": "JOSEPH",
    "TONY": "ANTHONY", "RICK": "RICHARD", "RICH": "RICHARD", "DICK": "RICHARD", "MATT": "MATTHEW",
    "NICK": "NICHOLAS", "LIZ": "ELIZABETH", "BETH": "ELIZABETH", "JEN": "JENNIFER", "JENNY": "JENNIFER",
    "SUE": "SUSAN", "ANDY": "ANDREW", "BEN": "BENJAMIN", "GREG": "GREGORY", "JEFF": "JEFFREY",
    "KEN": "KENNETH", "LARRY": "LAWRENCE", "TIM": "TIMOTHY", "DOUG": "DOUGLAS", "STEVE": "STEVEN",
    "STEPHEN": "STEVEN",
    "ED": "EDWARD", "TED": "EDWARD", "CHUCK": "CHARLES", "CHARLIE": "CHARLES", "FRED": "FREDERICK",
    "PHIL": "PHILIP", "RON": "RONALD", "DON": "DONALD", "JERRY": "GERALD", "KATHY": "KATHLEEN",
    "PEGGY": "MARGARET", "PEG": "MARGARET", "PATTY": "PATRICIA", "TRISH": "PATRICIA", "BARB": "BARBARA",
}


def first_name(first):
    """First given name, with common nicknames mapped to the full form (CHRIS -> CHRISTOPHER)."""
    f = clean(first).split()
    f = f[0] if f else ""
    return NICKNAMES.get(f, f)


def person_key(last, first, city):
    """LAST|FIRST|CITY. Middle names and initials are ignored; nicknames map to the full first name."""
    l = clean(last)
    f = first_name(first)
    for suf in (" JR", " SR", " II", " III", " IV"):
        if l.endswith(suf):
            l = l[: -len(suf)]
    return f"{l}|{f}|{clean(city)}"


def employer_key(name):
    k = org_key(name)
    return None if k in JUNK_EMPLOYERS or len(k) < 3 else k


# Latest year a date may carry: next year, for registrations that start the coming session (January 1).
LAST_YEAR = date.today().year + 1


def clean_date(d):
    """Return ISO date or None. Filings contain typos such as year 1015 or 5206."""
    if not d or len(d) < 10:
        return None
    try:
        y = int(d[:4])
    except ValueError:
        return None
    return d[:10] if 2000 <= y <= LAST_YEAR else None


EXPENSE_CODES = {
    "CMP": "Campaign paraphernalia", "CNS": "Campaign consultants",
    "CTB": "Contribution", "CVC": "Civic donations", "FIL": "Filing fees",
    "FND": "Fundraising events", "IND": "Independent expenditure",
    "LEG": "Legal defense", "LIT": "Literature and mailings",
    "MBR": "Member communications", "MTG": "Meetings and appearances",
    "OFC": "Office expenses", "PET": "Petition circulating",
    "PHO": "Phone banks", "POL": "Polling and research",
    "POS": "Postage and delivery", "PRO": "Professional services",
    "PRT": "Print ads", "RAD": "Radio airtime", "RFD": "Returned contributions",
    "SAL": "Campaign workers' salaries", "TEL": "TV or cable airtime",
    "TRC": "Candidate travel", "TRS": "Staff travel", "TSF": "Transfer",
    "VOT": "Voter registration", "WEB": "Online and IT costs",
    "MON": "Monetary contribution", "IKD": "In-kind contribution",
}
