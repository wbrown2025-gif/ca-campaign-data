"""State of California payments to vendors (stage with influence.stage_fiscal).

Each state department becomes an 'agency' node; each vendor is matched to the graph's
organizations by name, so a company that gives to campaigns or hires lobbyists shows the
state money it receives (state_paid edges, one per spending category).

Payments between governments (counties, cities, school districts, courts, universities, other
state departments) are left out, and vendors new to the graph need
$250,000 or more in total, so the web gains the state's real contractors, not every
office-supply receipt.
"""
import re

import duckdb

from .normalize import org_key

F = "fiscal"
GOV = re.compile(r"^(COUNTY OF|CITY OF|CITY AND COUNTY|STATE OF|TOWN OF|CALIFORNIA DEPARTMENT|"
                 r"CALIFORNIA STATE (DEPARTMENT|UNIVERSITY)|CA DEPT|UNITED STATES|US DEPT|U S DEPT|TREASURER|"
                 r"TAX COLLECTOR|SUPERIOR COURT|REGENTS OF|TRUSTEES OF|STATE CONTROLLER|STATE TREASURER|"
                 r"FRANCHISE TAX BOARD|EMPLOYMENT DEVELOPMENT|BOARD OF|OFFICE OF|COURT OF APPEAL|JUDICIAL)\b|"
                 r"\b(DEPARTMENT OF|DEPT OF|DEPT|SCHOOL DISTRICT|SCH DIST|UNIFIED|UNIF|COLLEGE DISTRICT|COMMUNITY COLLEGE|"
                 r"COMM COLLEGE|OFFICE OF EDUCATION|COUNTY|TREASURER|AUDITOR CONTROLLER|HOUSING AUTHORITY|"
                 r"TRANSIT DISTRICT|WATER DISTRICT|IRRIGATION DISTRICT|SANITATION DISTRICT|UTILITY DISTRICT|"
                 r"FIRE PROTECTION DISTRICT|RECREATION AND PARK DISTRICT|PUBLIC EMPLOYEES RETIREMENT|"
                 r"TEACHERS RETIREMENT|UNIVERSITY OF CALIFORNIA|CALIFORNIA STATE UNIVERSITY|STATE UNIVERSITY|"
                 r"JUDICIAL COUNCIL|COURTS|SUPERIOR COURT|STATE OF CALIFORNIA|CITY OF|TRIBAL COUNCIL|"
                 r"JOINT POWERS|SPECIAL DISTRICT|CEMETERY DISTRICT|HOSPITAL DISTRICT|HEALTHCARE DISTRICT|"
                 r"FIRST 5|REGIONAL CENTER OF|INTERNAL REVENUE|SOCIAL SECURITY|DISTRICT ATTORNEY|SHERIFF|CNTY|CO OF|SCH|"
                 r"SCHOOLS?|DIST|ELEMENTARY|ELEMEMTARY|HIGH SCHOOL|TRANS AUTH|TRANSPORTATION AUTHORITY|"
                 r"TRANSPORTATION COMMISSION|TRANS COMM|TRANSIT AUTHORITY|FIRE AUTHORITY|FIRE DEPT|AIR POLLUTION|"
                 r"AIR QUALITY|AIR RESOURCES|PORT DIST|HOUSING AUTH|DEV AUTHORITY|DEVELOPMENT AUTHORITY|RECORDER|"
                 r"PUBLIC HEALTH|BEH HEALTH|BEHAVIORAL HEALTH SVCS|OFC OF EDUCATION|DEPT OF EDUCATION|"
                 r"SUPT OF SCHOOLS|SUPERINTENDENT OF SCHOOLS|CONSERVANCY|COMMISSION|COUNCIL OF GOVERNMENTS|"
                 r"ASSOCIATION OF GOVERNMENTS|AGENCY OF|PUBLIC WORKS|PUBLIC UTILITIES|MUNICIPAL|WATER AUTHORITY|"
                 r"METROPOLITAN WATER|FLOOD CONTROL|RESOURCE CONSERVATION|VECTOR CONTROL|STATE BAR|"
                 r"CALIFORNIA STATE|STATE OF|CA STATE|U S |US POSTAL|POSTMASTER|FEDERAL RESERVE|USD|USDA|DISTRICT|AUTH|"
                 r"BD OF|GOVTS|GOVERNMENTS|TRANSIT SYSTEM|CONSERVATION CORPS|SEWER|JPA|PORT OF|UTILITIES AGENCY|"
                 r"MILITARY DEPARTMENT|SANITARY|UASI|REGENTS|HUM SVC|RESOURCES AGENCY)\b|^TRANSPORTATION$")


def load_fiscal(g, path, known_min=10_000, new_min=250_000, log=print):
    con = duckdb.connect(path, read_only=True)
    vendor_total = dict(con.execute(
        "SELECT vendor, sum(net) FROM (SELECT vendor, sum(total) net FROM pay GROUP BY business_unit, vendor HAVING net > 0) GROUP BY vendor").fetchall())
    agency = {}

    def dept(bu, name, parent):
        if bu not in agency:
            agency[bu] = g.entity("agency", f"ca:{bu}", name, None, "CA", ext_id=bu,
                                  detail=f"California state department ({parent})" if parent else "California state department",
                                  source=F)
        return agency[bu]

    keep = {}
    for v, t in vendor_total.items():
        k = org_key(v)
        if not k or len(k) < 3:
            continue
        known = ("org", k) in g.ids or k in g.org_alias
        # Government payees (counties, cities, school districts, courts, universities, other
        # departments) are transfers between public bodies, not contractors: always left out.
        if t >= (known_min if known else new_min) and not GOV.search(v.upper()):
            keep[v] = known
    n = total = 0
    # Net per department and vendor: the books carry large reversals under a different spending
    # category than the original payment, so category totals alone overstate what was paid.
    for bu, ag, dp, vendor, cat, desc, amt, cnt, first, last in con.execute(
            """SELECT business_unit, any_value(agency), any_value(department), vendor,
                      arg_max(category, total), arg_max(description, total), sum(total), sum(n),
                      CAST(min(first_date) AS VARCHAR), CAST(max(last_date) AS VARCHAR)
               FROM pay GROUP BY business_unit, vendor HAVING sum(total) > 0""").fetchall():
        if vendor not in keep:
            continue
        v = g.org(vendor, None, None, F)
        g.edge(dept(bu, dp, ag), v, "state_paid", amt, last, cat, desc, F, None, cnt)
        n += 1
        total += amt
    log(f"  state payments: {n:,} department-vendor pairs, ${total:,.0f}; vendors kept: {len(keep):,} "
        f"({sum(keep.values()):,} already in the graph); departments: {len(agency):,}")
    con.close()
