"""City of Sacramento contracts, San Mateo County's checkbook, cardroom owners and tribal fund payments, as one table of ties.

    python -m influence.stage_counties fetch RAW_DIR [--only sac,smc,cards,rstf] [--force]
    python -m influence.stage_counties stage RAW_DIR OUT.duckdb

Sources (official, no key; each file comes from the source's own host, and a redirect to another host is never followed):
  sac    data.cityofsacramento.org, "City of Sacramento Contracts": the City Clerk's list, one row per contract, amendment
         or change order. Rows are read from the city's live table on services5.arcgis.com, its data portal's own host;
         the portal's saved copy ends in October 2024.
  smc    checkbook.smcgov.org: every payment line of San Mateo County since January 2015, one CSV per calendar year
  cards  www.cgcc.ca.gov, "Cardroom Establishments with Entity/Owner Names": the state's current licences
  rstf   www.cgcc.ca.gov, quarterly reports of the Indian Gaming Revenue Sharing Trust Fund (the newest four)

Ties written:
  contracted  City of Sacramento -> contractor, one row per contract: a ceiling, NOT a payment. The list repeats a contract for
              each amendment, usually with the new running total, sometimes with only the change. The largest figure is
              taken and nothing is added up, so a contract counts once and is never overstated by its amendments.
  city_paid   "<Department> (San Mateo County)" -> vendor, net payments per fiscal year (July to June, by check date)
  owns        person, trust or company -> cardroom, from the state's owner licences. No share or amount is published.
  awarded     California Gambling Control Commission -> tribe, one row per quarter

Left out on purpose: other governments, payroll, refunds, purchase cards, public aid, homeowners with energy loans, legal
settlements, leases, sales and developer agreements (where the money may run to the city), and people paid only as aid.
"""
import argparse
import csv
import glob
import gzip
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from functools import lru_cache
from urllib.parse import urlencode

import duckdb

from .load_extra import is_org_name
from .load_fiscal import GOV
from .normalize import clean, org_key

UA = "Mozilla/5.0 (compatible; data-refresh)"
SAC_ID = "4c3b01938d2b4f559a6d8cfaee893f8b_0"
SAC_URL = f"https://data.cityofsacramento.org/datasets/{SAC_ID}"
SAC_API = "https://services5.arcgis.com/54falWtcpty3V47Z/arcgis/rest/services/CCMContracts/FeatureServer/0/query"
SAC_COLS = ["OBJECTID", "CONTRACT_DATE", "CONTRACT_NUMBER", "OTHER_PARTY", "PROJECT_NAME", "PROJECT_AMOUNT", "DEPARTMENT"]
SAC_PAGE = 20000
SMC_URL = "https://checkbook.smcgov.org/"
CG = "https://www.cgcc.ca.gov/"
CARDS_URL = CG + "?pageID=ActiveGEOW"
CITY, COUNTY, COMMISSION = "City of Sacramento", "San Mateo County", "California Gambling Control Commission"
QUARTERS = 4
csv.field_size_limit(10 ** 8)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---- download ---------------------------------------------------------------------------------------------------

def curl(url, dest=None):
    """One polite request without following redirects; the text, or True when saved to dest, or None on any failure."""
    r = subprocess.run(["curl", "-sSf", "--retry", "3", "--retry-delay", "10", "--max-time", "600", "--max-filesize", "300000000",
                        "-A", UA, "-w", "%{http_code}", "-o", dest or "-", url], capture_output=True, text=True, errors="replace")
    time.sleep(1.5)
    if r.returncode or not r.stdout.endswith("200"):
        log("FAILED", url[:140], r.stdout[-3:], r.stderr.strip()[:200])
        return None
    return True if dest else r.stdout[:-3]


def count_rows(path):
    op = gzip.open if path.endswith(".gz") else open
    with op(path, "rt", encoding="utf-8-sig", newline="") as f:
        return sum(1 for _ in csv.reader(f)) - 1


def sac_date(ms):
    """The table's milliseconds since 1970 as '2006/08/05 14:00:00+00'; years past 9999 are typing slips."""
    try:
        return (datetime(1970, 1, 1) + timedelta(milliseconds=ms)).strftime("%Y/%m/%d %H:%M:%S+00")
    except (OverflowError, TypeError):
        return ""


def sac_query(**args):
    text = curl(SAC_API + "?" + urlencode(dict(args, f="json")))
    try:
        d = json.loads(text or "")
    except ValueError:
        return None
    if "error" in d:
        log("FAILED sac.csv:", str(d["error"])[:200])
        return None
    return d


def fetch_sac(raw, got, force):
    """The whole table in pages by row number, kept only when every row the city counts has arrived."""
    total = (sac_query(where="1=1", returnCountOnly="true") or {}).get("count")
    rows, last = [], 0
    while total:
        d = sac_query(where=f"OBJECTID>{last}", outFields=",".join(SAC_COLS), orderByFields="OBJECTID", resultRecordCount=SAC_PAGE,
                      returnGeometry="false")
        if d is None:
            return False
        page = [x["attributes"] for x in d.get("features", [])]
        if not page:
            break
        rows += page
        last = page[-1]["OBJECTID"]
    if not total or len(rows) != total or total < got.get("sac.csv", {}).get("rows", 1):
        log(f"FAILED sac.csv: {len(rows):,} of {total or 0:,} rows (older file kept)")
        return False
    part = os.path.join(raw, "sac.csv.part")
    with open(part, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(SAC_COLS)
        for r in rows:
            w.writerow([sac_date(r[c]) if c == "CONTRACT_DATE" else "" if r[c] is None else r[c] for c in SAC_COLS])
    os.replace(part, os.path.join(raw, "sac.csv"))
    got["sac.csv"] = {"rows": len(rows), "portal_rows": total, "fetched": time.strftime("%Y-%m-%d")}
    log("got sac.csv", f"{len(rows):,} rows")
    return True


def fetch_smc(raw, got, force):
    years = json.loads(curl(SMC_URL + "api/all_years.json") or "[]")
    ok = bool(years)
    for y in sorted(years):
        name = f"smc-{y}.csv.gz"
        path = os.path.join(raw, name)
        said = json.loads(curl(f"{SMC_URL}api/totals.json?child_entity=org1&year={int(y)}") or "{}")
        n = int(said.get("count") or 0)
        have = got.get(name, {})
        if os.path.exists(path) and not force and n and have.get("rows") == n and abs(have.get("total", 0) - said["total"]) < 0.01:
            log(name, "unchanged")
            continue
        part = os.path.join(raw, name[:-3] + ".part")
        if not n or not curl(f"{SMC_URL}api/checkbook_data.csv?year={int(y)}", part) or count_rows(part) != n:
            log("FAILED", name, f"(the site says {n:,} rows; older file kept)")
            ok = False
        else:
            with open(part, "rb") as a, gzip.open(path + ".new", "wb") as b:
                shutil.copyfileobj(a, b)
            os.replace(path + ".new", path)
            got[name] = {"rows": n, "portal_rows": n, "total": said["total"], "fetched": time.strftime("%Y-%m-%d")}
            log("got", name, f"{n:,} rows, ${said['total']:,.2f}")
        if os.path.exists(part):
            os.remove(part)
    return ok


def fetch_cards(raw, got, force):
    page = curl(CARDS_URL)
    owners, said = read_cards(page or "")
    if not owners or len(owners) != said:
        log(f"FAILED cards.html: {len(owners)} rows read, the page says {said} (older file kept)")
        return False
    with open(os.path.join(raw, "cards.html"), "w", encoding="utf-8") as f:
        f.write(page)
    got["cards.html"] = {"rows": len(owners), "portal_rows": said, "fetched": time.strftime("%Y-%m-%d")}
    log("got cards.html", f"{said} licences")
    return True


def report_links(page):
    """[(quarter's last day, path)], newest first; a revised report replaces the first one."""
    out = {}
    for href, revised, m, d, y in re.findall(r'href="([^"]*rstfi/[^"]*\.pdf)"[^>]*>\s*(REVISED)?\s*Quarter Ended:\s*(\d\d)/(\d\d)/(\d{4})', page, re.I):
        q = f"{y}-{m}-{d}"
        if q not in out or revised:
            out[q] = html.unescape(href)
    return sorted(out.items(), reverse=True)


def fetch_rstf(raw, got, force):
    links = report_links(curl(CG + "?pageID=rstfi") or "")[:QUARTERS]
    ok = len(links) == QUARTERS
    for q, href in links:
        name = f"rstf-{q}.pdf"
        url = CG + re.sub(r"^[./]+", "", href).replace(" ", "%20")
        path = os.path.join(raw, name)
        if os.path.exists(path) and got.get(name, {}).get("url") == url and not force:
            continue
        if curl(url, path + ".part") and open(path + ".part", "rb").read(4) == b"%PDF":
            os.replace(path + ".part", path)
            got[name] = {"url": url, "fetched": time.strftime("%Y-%m-%d")}
            log("got", name)
        else:
            ok = False
    if ok:                                         # keep exactly the newest quarters: older ones are other money
        for old in glob.glob(os.path.join(raw, "rstf-*.pdf")):
            if os.path.basename(old)[5:15] not in dict(links):
                os.remove(old)
                got.pop(os.path.basename(old), None)
    return ok


FETCH = {"sac": fetch_sac, "smc": fetch_smc, "cards": fetch_cards, "rstf": fetch_rstf}


def fetch(raw, only, force=False):
    os.makedirs(raw, exist_ok=True)
    listing = os.path.join(raw, "files.json")
    got = json.load(open(listing)) if os.path.exists(listing) else {}
    ok = True
    for k in only:
        ok = FETCH[k](raw, got, force) and ok
        with open(listing, "w") as f:
            json.dump(got, f, indent=1)
    return ok


# ---- names ------------------------------------------------------------------------------------------------------

def tidy(s):
    return re.sub(r"\s+", " ", (s or "").replace("_", " ")).strip()


# the commonest first names among the people already in the graph, without those that are as often a surname or a word
FIRST = set("""MICHAEL DAVID JOHN ROBERT JAMES STEVEN WILLIAM RICHARD THOMAS DANIEL CHRISTOPHER MARK SUSAN JOSEPH MARY JENNIFER
JEFFREY ELIZABETH PAUL MATTHEW BRIAN ANDREW CHARLES SCOTT KEVIN LINDA LISA KAREN PETER PATRICIA TIMOTHY ERIC EDWARD GREGORY
ANTHONY KATHLEEN BARBARA NANCY KENNETH DONALD RONALD JASON LAWRENCE LAURA GARY MICHELLE SARAH GEORGE DOUGLAS JONATHAN AMY CAROL
JULIE MARGARET PATRICK RYAN MARIA BENJAMIN NICHOLAS CHRISTINE DEBORAH STEPHANIE CYNTHIA JESSICA FRANK GERALD SANDRA SHARON ANNE
REBECCA BRUCE DIANE ADAM ANN DENNIS ALAN MELISSA PHILIP KELLY JOSE JANET CATHERINE DONNA PAMELA KATHERINE KIMBERLY CRAIG KIM
JUSTIN ALEX SEAN NICOLE JOSHUA ANDREA EMILY JANE HEATHER RACHEL LESLIE FREDERICK TODD ANGELA KEITH AARON CHRISTINA JACK JUDITH
CAROLYN DIANA JON JUDY LAUREN WENDY ROBIN DENISE SARA AMANDA TERRY CHERYL MARTIN SUZANNE JAY KATHRYN DEBRA ROGER ANNA MARC JILL
JOAN ERIN LORI ELLEN LYNN JEAN ALEXANDER JOEL JUAN MARTHA CARLOS MONICA TERESA VICTORIA BRANDON BRYAN CINDY SAMUEL LEE JEREMY
RAYMOND HENRY JULIA BRAD ASHLEY TRACY VICTOR MICHELE KYLE SAM RANDY PAULA JANICE SHANNON BRENDA DANA MEGAN MARILYN LAURIE HELEN
JAMIE RUTH JACOB GAIL JACQUELINE KATIE CARL BARRY JOSH HOWARD NATHAN ARTHUR KATE LUIS DANIELLE VALERIE DEBBIE CATHY ALLISON KRISTIN
JOYCE JESSE WAYNE ELAINE RUSSELL NATALIE SALLY JAN WALTER SHAWN KRISTEN THERESA BONNIE PHILLIP LOUIS TYLER JOANNE GLENN ALBERT
CHRISTIAN MAUREEN RAY TINA VINCENT MELANIE DAWN TIFFANY MARIE GINA SHEILA GLORIA RENEE CLAUDIA ALISON RALPH ERIK ALICE DALE CAROLINE
CHAD DEAN VANESSA PAT CONNIE DEREK ERICA IAN HOLLY JORDAN ALLEN ANA BRADLEY SAMANTHA BRETT SHIRLEY ALICIA CARRIE HEIDI COURTNEY
COLLEEN HARRY ALEXANDRA VERONICA JORGE NEIL BETTY RANDALL BRENT BEVERLY JEANNE EILEEN MARIO STACY ANITA SANDY EVAN ZACHARY TRAVIS
SYLVIA DOROTHY STUART STACEY PAM GABRIEL ROY MANUEL HAROLD MOLLY EUGENE MARCIA CARLA MIGUEL GORDON RITA FRANCES TARA ANTONIO CARMEN
VICKI ADRIAN CLAIRE STANLEY AMBER CURTIS KURT JESUS FRANCISCO ERIKA JAIME IRENE NORMAN JACKIE MELINDA RICARDO LEONARD TERRI SHERRY
OSCAR RODNEY TAMMY LEAH YVONNE NINA CHARLOTTE CRYSTAL LINDSAY LYNNE JARED TAMARA ANNIE CASEY EVELYN THEODORE PHYLLIS FRANCIS MARCUS
CAROLE KERRY SETH TROY ANNETTE CAMERON GENE FERNANDO ALLAN MITCHELL RHONDA ROBERTA EDWIN ALI KARL KIRK ALEXIS PETE MEREDITH GEOFFREY
ALEJANDRO HECTOR HANNAH NORMA ANGEL LOUISE KRISTINA ERNEST SHANE JOANNA AUDREY SHELLEY LORRAINE REGINA KAY BETSY ESTHER BECKY
ROBERTO OLIVIA VIVIAN LUCY EVA OMAR TANYA SERGIO LUKE YOLANDA TRACEY EDUARDO ALFRED LOIS EMMA ADRIENNE RAUL MARSHA GLEN EDGAR
ROSEMARY EDDIE RAFAEL BERNARD JAVIER MARJORIE JAKE KRIS LANCE DARREN TREVOR DIANNE KRISTINE DUSTIN RUBEN COREY COLIN TONI LINDSEY
CHRISTY MARVIN MARIANNE ROSA SIMON GILBERT SONIA ANDRE MARLENE GARRETT MONIQUE JULIAN LYDIA JEFFERY MARCO JEANETTE MIRIAM CECILIA
CONSTANCE MAGGIE ELENA LEO JEROME IVAN JOANN RENE CRISTINA GAYLE DREW GREGG SPENCER BRITTANY PATTI CHARLENE JODY GUY KARLA WESLEY
ROBYN LYNDA DARLENE NEAL STAN DEANNA CODY JOHNNY PEDRO ISAAC ARLENE KARA JODI NOAH GRETCHEN KRISTI CESAR CLIFFORD SHERYL DARRELL
ARMANDO BRIDGET CORY MEGHAN DYLAN NATHANIEL ANGIE BRENDAN ALYSSA NORA SABRINA SHELLY ABIGAIL NATASHA NAOMI ALBERTO JASMINE EARL ETHAN
KARIN ELEANOR DORIS YVETTE SOPHIA KATRINA HILARY DOMINIC CAITLIN CASSANDRA KIRSTEN ADRIANA MARTY MARISSA CALVIN TERI CANDACE
CHELSEA JENNA SHERI LEON CAMILLE RAMON ENRIQUE GABRIELA MAURICE MARISA KARI ARTURO TRICIA SUSIE DUANE BYRON ANDRES JULIO HERBERT
VINCE RUDY LAURENCE JOSEPHINE LEIGH ANGELICA DERRICK FELICIA MONA SHERRI DARRYL LETICIA LORETTA TOMMY JANINE LILLIAN KELLI DOLORES
SALVADOR JOCELYN SHARI AIMEE LOREN CANDICE ERNESTO DARYL NOEL DINA MELVIN JANIS ZACH ALFREDO MADELINE KRISTA ISABEL INGRID DWIGHT
WANDA ELISABETH ELISA TERRENCE SONYA OLGA MOHAMMAD ALMA KATHARINE ROCHELLE GEOFF GWEN JESSIE DAMON NICOLAS GABRIELLE MARLA TRACI
DEB JOEY MINDY KELSEY GERARDO KRISTY GERARD JOHANNA KENDRA REGINALD RAQUEL KENNY ROXANNE AMIR RONNIE GERALDINE DIEGO CARA ALVIN
ERICK RACHAEL TONYA PAULINE SILVIA GUILLERMO JILLIAN ZOE KARINA MARGARITA FELIX GUSTAVO SUSANNE JEANNIE PABLO CHRISTIE TED BOB BILL
JIM TOM MIKE STEVE DAVE DAN CHRIS JOE KEN DON RON RICK GREG JEFF MATT TIM DOUG ANDY BEN TONY NICK FRED LARRY JERRY STEPHEN SHERWOOD
LANCE ODELL WENDELL RAMIRO DEBORA RHETT SHENANDOAH
ABBY ABHI ADAN ADRIANNA AIDA AISHA AJA ALEJANDRA ALEXANDRIA ALIDA ALIYAH ALONDRA ALONZO ALVARO AMALIA AMIE ANDREAS ANEL ANH
ANIL ANTHEA ANTOINE ANTONIA ANU APRIL ARCHIE ARIELLE ARMINE AURELIO AUTUMN AVA BEATRICE BERYL BETH BETHANY BILLIE BILLY BINH
BREANNA BRENDEN BRENNEN BRIANA BRIANNA BRIDGETT BRITTON BROOKE BROOKS CAESAR CARMELITA CAROLINA CATHARINE CELENA CHAE CHANDRA
CHARLIE CHAU CHENG CHERIE CHERRYL CHIARA CHING CHOU CHRISTI CHUCK CINDI CLEMENT CLEVE CLIFF CLINTON CLYDE COLE COLLIN CORA
CORINA DAISY DAMIAN DANYELLE DARBY DAVINA DEEDEE DENNY DERRELL DESIRAE DEVYN DEWAYNE DEXTER DIANNA DICK DIDIER DIETRICH DIONNE
DIXIE DOMINICK DOMINIQUE DORI DYANA EARNEST EBEN EBONY ELDEN ELIZA ELLIE ELLIOTT ELVIN ERASMO ESMERALDA ESTELA ESTELLA EVETTE
FABIOLA FARAH FERN FRANCHESCA FRANCISCA FREDRIC FREDRICK GABRIELE GALE GENEVIEVE GERRY GIOIA GRACE GRAIG GUADALUPE HALEY
HASSAN HAZEL HIEN HIEU HOANG HOI HUGH HUGO HUNG HUNTER IRA IRMA IRWIN ISMAEL IVONNE JACQUELYN JALEH JAMEEL JANA JAYA JAZMINE
JEN JENELLE JENNI JENNY JERMAINE JESS JIMMY JOHNATHAN JOHNNIE JOLENE JOLIE JONNA JOSETTE JOSIAH JOY JUANITA JUDAH JUSTINA
JUSTINE KAORI KASSANDRA KATHY KAYLA KELLEY KELLIE KELVIN KENT KENTON KERI KERIANNE KERRI KHALIL KIMBERLEY KISHORE KOFI KOREN
KRISTENE KRYSTLE KULWINDER KURTIS KYMBERLY KYRA LATOYA LAUREL LAVERNE LEANA LEESA LENA LENORE LEONARDO LES LEWIS LIBBY LIEN
LILIANA LILLY LILY LINH LISETTE LONNA LOUISA LUANNE LUCIA LYLE LYNDSAY LYNNETTE MABEL MAGDALENA MAISHA MALIA MARGIE MARGO
MARGOT MARIAH MARIANNA MARISOL MARIVEL MARLON MARNI MARSHALL MARTINE MAT MATIAS MAURO MAXIMO MAXWELL MAYA MAYUMI MEGHNA MEL
MIA MICK MIKA MILDRED MISHA MOIRA MORGAN MUHAMMAD NAHID NARENDRA NATE NAVID NED NEENA NELSON NHAT NICHOLE NICOLETTE NIKKI
NIKOLE NOELLE NOEMI OFER ORLANDO PAIGE PEGGY PERRY PHIL PRISCILLA PRIYA RACHEAL RAE RAMAN RAPHAEL RAVI RAYMUNDO RAYNA RICH
RICKY ROBBIE ROCIO ROD RODERICK RODRIGO ROGELIO ROMAN RORY ROSALINDA ROSALVA ROSALYN ROSARIO ROSIE ROSS ROWENA ROXANA RUBIE
RUBY RUDOLPH SADE SADIE SAFIYA SALENA SALINA SANTIAGO SASCHA SAUL SERENA SERGEY SEYED SHAINA SHANI SHAO SHAUN SHAUNA SHAVONNE
SHERRIE SHIRA SHONNA SOMMER SONJA SOPHIE STELLA SUE SUSANA TAMIKA TANDY TANIA TASHA TAYLOR THEA THEO THERESE THIERRY THUY
TIANA TOBY TRENT TRINA TRISHA TRUDY TUAN TWYLA VEDA VELMA VIKTOR VIRGINIA WADE WAHEED WALDO WALLACE WARREN WHITNEY WILLEM
WILLIE XIAOHONG XIN YADIRA YAN YASMINE YAZMIN YEN YON YURIKO ZACK ZACKERY""".split())
CREDENTIAL = re.compile(r"\b(M\.?D|Ph\.?\s?D|MFT|LMFT|LCSW|Np|Pharmd|C\.?P\.?A|DDS|RN|Esq|Psyd|DVM|DO|OTR|SLP|M\.?S|M\.?A|MPH|MSW|P\.?E|J\.?D|O\.?D|DPM)\b\.?", re.I)
COMPANY_END = re.compile(r"^(L\.?C|A?\.?P\.?C|L\.?L\.?C|N\.?A|F\.?P\.?C|LNC|INC|LLC|LP|THE|ETC|PRINCIPAL|CDC|D\.?B\.?A.*)\.?$", re.I)
SUFFIX = re.compile(r"^(JR|SR|II|III|IV)$")
PARTICLE = {"VON", "VAN", "DE", "DEL", "DER", "DI", "LA", "LE", "ST", "MC", "DOS", "DA", "DU"}
NOT_PERSON = re.compile(r"\b(OF|AND|FOR|LAW|HOME|CARE|CATERING|PAINTING|PLUMBING|LANDSCAP\w*|ELECTRIC|FORD|TOYOTA|CHEVROLET|HOTEL|INN|"
                        r"FARMS?|MARKET|CAFE|GRILL|PRODUCTIONS?|ASSOC\w*|ENGINEER\w*|ARCHITECTS?|BROTHERS|BROS|SONS|DBA|ET AL|MUSIC|THEATRE|"
                        r"THEATER|BALLET|ART|ARTS|MUSEUM|HOUSE|FAMILY|LIVING|TRUSTEE|FLORIST|TOWING|EQUIPMENT|SUPPLY|SALES|STREET|CASINO|"
                        r"CLUB|LTD|INCORP\w*|CLEANING|MOTORS?|AUTO|SCHOOLS?|PRESS|PAVING|DISCOUNT|ELEVATORS?|MEDITEC|SCIENTIFIC|HANDLING|INNOVATIONS|MEMORIAL|EMS|PACIFIC|RESTAURANT|TRUCKS?|SERVICES?|SPC|TRUCKING|"
                        r"INTEGRATION|PRESERVATION|INVESTIGATIONS?|CONCRETE|CONTRACTING|PHOTOGRAPHY|CONSUL\w*|SWEEP\w*|ROOFING|GREEN TECH|KIDS|"
                        r"SCOTSMAN|SACRAMENTO|CLINICA|COMMERCIAL|PROGRESSIVE|JANITORIAL|FENCE|BOUTIQUE|WELDING|DISPLAY|SPECIALT\w*|SALON|BEAUTY|"
                        r"HAIR|SPA|ABATEMENT|DAY CARE|GARDENS|TELECOM|RECREATION|EMBROIDERY|PACKAGING|LUMBER|CUISINE|PUMPS|LOCK|COVERINGS?|VIDEO|"
                        r"SYSTEMS?|TITLE|HONDA|BMW|ELECTRONICS|INTERVENTION|FLOOR|NIGHT|FACIAL|DESIGNS?|MASONRY|PLASTERING|MAGIC|SCULPTOR|DBS|P I|LO RTA|RUNAWAY GIRL|J P MORGAN)\b")
COUPLE = re.compile(r"^[^,]+, (\w+)( \w)? (and|&) (\w+)( \w)?$")


@lru_cache(None)
def person(name):
    """'Falaschi, Robert E' or 'Todd K. Kelegian Jr' -> (last, first and middle); None for a company or when unsure."""
    s = re.sub(r"^Dr\.? ", "", tidy(re.sub(r"\(.*?\)", " ", name or "")))
    parts = [p.strip() for p in s.split(",")]
    while len(parts) > 1 and (not CREDENTIAL.sub("", parts[-1]).strip(" .") or SUFFIX.match(clean(parts[-1]))):
        tail = parts.pop()                                            # 'Goodman Jr, Rodney, CPA'
        if SUFFIX.match(clean(tail)):
            parts[-1] += " " + tail
    parts = [tidy(CREDENTIAL.sub(" ", p)).strip(" .") for p in parts]
    s = ", ".join(parts)
    if len(parts) > 2 or re.search(r"[\d&/;:@#]", s) or is_org_name(s) or NOT_PERSON.search(clean(s)):
        return None
    if len(parts) == 2:
        last, first = parts
        if COMPANY_END.match(first) or "INCORPORATED".startswith(clean(first)) or not 1 <= len(first.split()) <= 3 \
                or not 1 <= len(last.split()) <= 3 or not clean(last):
            return None
        return last, first
    toks = s.split()
    core = [t for t in toks if not SUFFIX.match(clean(t))]
    if not 2 <= len(core) <= 4 or clean(core[0]) not in FIRST or len(clean(core[-1])) < 2:
        return None
    return split_name(s)


def private_couple(name):
    """'Doe, Jay and Diane': two people under one name, who are never a business."""
    m = COUPLE.match(name)
    return bool(m and (m[1].upper() in FIRST or m[4].upper() in FIRST))


def unclear(name):
    """True for two or three plain words that could be a private person with a rarer first name."""
    return bool(re.fullmatch(r"[A-Za-z][A-Za-z.' -]+", name) and 2 <= len(name.split()) <= 3 and not is_org_name(name)
                and not NOT_PERSON.search(clean(name)))


def split_name(s):
    """'Kimberlee Virginia von Disterlo' -> ('von Disterlo', 'Kimberlee Virginia'); a Jr or III stays with the last name."""
    toks = s.replace(",", " ").split()
    end = [toks.pop()] if len(toks) > 2 and SUFFIX.match(clean(toks[-1])) else []
    i = len(toks) - 1
    while i > 1 and clean(toks[i - 1]) in PARTICLE:
        i -= 1
    return " ".join(toks[i:] + end), " ".join(toks[:i])


# private bodies whose names carry a government's words
PRIVATE = re.compile(r"\b(INC|INCORPORATED|CORP|CORPORATION|LLC|LLP|LP|FOUNDATION|FOUNDATI|ASSOCIATES|CREDIT UNION|CONSERVATION CORPS|"
                     r"JOINT VENTURE|RECOLOGY|BAR ASSOCIATI\w*|EVENTS? CENTER|EXPO CENTER|LATINO COMMISSION|HEALTH FOUNDA\w*|HISTORICAL|CASA OF|"
                     r"FAMILY SERVICE AGENCY|LARGE|DAY SCHOOLS|SYNAPSE SCHOOL|ACCREDITAT\w*|UNION COMMUNI\w*|CITIZEN SCHOOLS|FARM BUREAU|"
                     r"TRUCKING SCHOOL|SCHOOL SUPPLY|SCHOOL OUTFITTERS|RESTAURANT SUPPLY|SHERIFFS ASS\w*|FIREFIGHTERS|DISTRICT ATTORNEYS$|"
                     r"STATE ASSOCIATION|STATE ASSN|ENGINEERS ASSOC\w*|BEHAVIORAL HEALTH DIREC\w*|COMMUNITY HEALTH|ECONOMIC DEVE\w*|COUNTY FLOORING|"
                     r"PUBLIC HEALTH (INSTITUTE|FO|MANAGEMENT|FOUNDATION)|SUSTAINABLE SAN MATEO|NAMI|MUNICIPAL (EMERGENCY|MAINTENANCE|FINANCIAL)|"
                     r"SEWER SER\w*|MULTIMEDIA|MUSIC BOOST\w*|CHARLES F BLOSZIES|US BANCORP|U S BANCORP|BANK NATIONAL|FIRE SAFE|SKANSKA|"
                     r"CITY OF (REFUGE|TREES)|NATIONAL LEASING|TRUCK SCHOOL|WAXIE|RESOURCE GROUP|TACTICAL MEDICINE|DEPARTMENT OF SOUND|"
                     r"MUNICIPAL CONSULTANTS|SCHOOL AGE CONSORTIUM|OPCERT|SPECIALIZED FIRE|YWCA|VALLEY CONSERVANCY|LORETTO|JESUIT|ST FRANCIS|"
                     r"FRIENDS OF|MCGEORGE|BUILDING KIDZ|SPINDRIFT|API FOUNDA\w*|MARKETING AND DISTR|ELECTRICAL DISTRI|SAINT TIMOTHY|PRESIDIO|"
                     r"STANFORD|SCIENCE IS|INDUSTRIAL EMPLOYERS|HEALTH PATHWAY\w*|IN COUNTY GOV\w*|BLUE STAR|PARTNERSHIP|DOWNTOWN|MIDTOWN|BUSINESS IMPROVEMENT|SEVENTH DAY|TEICHERT|SOCIETY|DAILY RECORDER)\b")
MORE_GOV = re.compile(r"\b(SAMTRANS|HEALTH PLAN OF SAN MATEO|PENINSULA LIBRARY SYSTEM|ABAG|BAY AREA GOVERN\w*|CONSOLIDATED FIRE|MENTAL HEALTH SERVI$|"
                      r"SEA LEVEL RISE|STATE WATER RES\w*|SOUTH BAYSIDE WASTE|JOINT POWER|REGIONAL OPEN SPA\w*|DISTR|DISTRI|DISTRIC|SCHOO|"
                      r"STATE BOARD|USPS|PRISON INDUSTRY|TOWN OF|HEART OF SAN MATEO|COUNTY PRINT|VRS COUNTY|CATERING CONNECTION|SHRA|SAFCA|SMUD|"
                      r"CALTRANS|REGIONAL TRANSIT|HOUSING AND REDEVELOPMENT|REDEVELOPMENT AGENCY|REGIONAL WATER|AREA GOVERNMENTS|SACOG|"
                      r"AREA FLOOD|MUNICIPAL UTILITY|HOUSING AND COMMUNITY|RESCUE TRAINING|BUREAU OF|US ARMY|"
                      r"FEDERAL (HIGHWAY|EMERGENCY|TRANSIT|BUREAU)|STATE COMPENSATION|HOUSING AGENCY|RESOURCES AGENCY|"
                      r"NATURAL RESOURCES|STATE LIBRARY|COUNTY|CITY AND|UNIVERSITY OF CALIF\w*|UC REGENTS|UC DAVIS|CSU|CSUS|SAC STATE|"
                      r"SACRAMENTO STATE|LOS RIOS|COLLEGE DIST\w*|CITY MANAGER|CITY ATTORNEY|CITY CLERK|CALPERS|FEMA|HUD|"
                      r"CA BOARD OF|CDCR|DWR|CIY OF|CALIFORNIA VOLUNTEERS|CAL TRANS|SCUSD|LRCCD|NEW YORK STATE|SACRAMENTO PUBLIC LIBRARY|METRO FIRE|"
                      r"EMS COMMUNICATIONS|(EXPOSITION|EXPO) (AND )?STATE FAIR|CITY COLLEGE|ATTORNEYS OFFICE|PRISM|GOVERNORS OFFICE|"
                      r"PUBLIC EMPLOYEES RE\w*|CONTROLLERS OFFICE|VICTIM COMPENSATION|REGIONAL PUBLIC SAFE\w*|REGIONAL GOVERNMENT SER\w*|"
                      r"FIRE PROTECTION DIS\w*|JUNIOR COLLEGE|UNIVERSITY OF (WASHINGTON|MASSACHUSETTS|CINCINNATI)|AIRPORTS COMMISS\w*|"
                      r"BAY CONSERVATION|DRUG ENFORCEMENT|SILICON VALLEY CLEAN WATER|DEPARTMENT|JPA|AUTHORITY|SUPERINTENDENT|POLICE DEPARTMENT|FIRE DISTRICT)\b")
NOBODY = re.compile(r"^(N/?A|NONE|UNKNOWN|CONFIDENTIAL|DESIGN BUILD CON.*|FAST TRACK PH.*|MAINTENANCE OF CITY.*|VARIOUS.*|MULTIPLE.*|TBD|PAYROLL COSTS?|SEE .*|[\W\d]*)$", re.I)


@lru_cache(None)
def government(name):
    up = clean(name)
    if re.search(r"^CITY OF (REFUGE|TREES)", up):
        return False
    if PRIVATE.search(up) and not re.search(r"^(CITY|COUNTY|STATE|TOWN) OF|, (CITY|COUNTY|STATE|TOWN) OF", name.upper()):
        return False
    return bool(GOV.search(up) or MORE_GOV.search(up) or re.search(r", (City|County|State|Town)( |$)", name))


# ---- City of Sacramento -----------------------------------------------------------------------------------------

BASE = [re.compile(p) for p in (r"^PRC\s*\d+", r"^(?:19[5-9]\d)-\d\d-\d{3}", r"^\d{4}-\d{3,5}", r"^\d\d-\d{3}",
                                r"^[A-Z]{1,3}\d{2,4}\s*-\s*\d{3,4}")]


def base_no(no):
    """'2017-0781-35' and '2017-0781-A' -> '2017-0781': the contract behind an amendment's number."""
    s = tidy(no).upper().lstrip("*# ")
    for p in BASE:
        m = p.match(s)
        if m:
            return re.sub(r"\s", "", m[0])
    return s


# not a contractor's job: homeowners' energy loans, settlements, land deals, developer deals, and money owed to the city
NOT_JOB = re.compile(r"\b(CLEAN ENERGY|CFD|PACE|YGRENE|WATER HEATER|SETTLEMENT|CLAIM|VS?\. CITY|VS? CITY|RELEASE|WAIVER|SUPPLEMENTAL LAW ENF\w*|"
                     r"SUBDIVISION|FINAL MAP|PARCEL MAP|EASEMENTS?|RIGHT OF ENTRY|RIGHT OF WAY|ENCROACHMENT|CANNABIS|LEASES?|SUBLEASE|"
                     r"LICENSE AGREEMENT|REVOCABLE|DEVELOPMENT AGREEMENT|DEVELOPER|REIMBURSEMENT|CREDITS?|SHORTFALL|COST SHARING|BONDS?|SURETY|"
                     r"ESCROW|PURCHASE AND SALE|SURPLUS|SALE OF|SALE AGREEMENT|RESPONSIBILITY|STORMWATER TREATMENT DEV\w*|FRANCHISE|RELOCATION|"
                     r"ACQUISITION|COVENANTS?|INDEMNI\w*|TOLLING|CONFIDENTIALITY|PERMIT|FACILITY USE|RENTAL OF|PARKING AGREEMENT|MOU|"
                     r"MEMORANDUM|COLLECTIVE|LABOR AGREEMENT|MITIGATION|IMPACT FEE\w*|DEFERRAL|DEVELOPMENT IMPACT|SPONSORSHIP|DONATION|"
                     r"ASSIGNMENT|SUBORDINATION|DEED|REGULATORY|INTERLOCAL|OPTION TO|TEMPORARY CONSTRUCTION|HOLD HARMLESS|SPECIAL EVENT|"
                     r"HEALTH PLAN PROVIDER|EXCLUSIVE RIGHT|LICENSE WITH|PRIVATE RECREATIONAL|PIPELINE CROSSING)\b")
# hospitals and water agencies that pay the city under these names, and unions
PAYS_CITY = re.compile(r"(SUTTER|DIGNITY|KAISER|MERCY|CATHOLIC HEALTHCARE).*@.*(PATHWAYS|WHOLE PERSON|NEIGHBORHOOD POLICING)|COST? SHARE PARTNERS|"
                       r"\b(UNION|LOCAL)\b.*\b(NO|LOCAL|ENGINEERS) ?\d*\b.*@|FIRE FIGHTERS?.*@|TEACHERS ASS.*@")
AID = re.compile(r"\b(CARES|COVID\w*|GRANTS?|AWARDS?|RECOVERY|LOANS?|ASSISTANCE|RELIEF|REBATES?|STIPEND|SCHOLARSHIP|AL FRESCO|FUNDING)\b")
GRANT = re.compile(r"\b(GRANTS?|LOANS?|ARPA|CARES ACT)\b")
# read by eye against the job and the contract's other rows: a dropped decimal point or an extra zero. {contract: (figures from
# here up are thrown out, whether the rest are the contract's running total and not just its change orders)}
MISTYPED = {"2000-0127": (600e6, True), "2009-0804": (30e6, True), "2020-1287": (30e6, True), "2016-0492": (800e3, True), "2019-0084": (1e6, True),
            "2001-169": (70e6, False), "2003118": (5e6, False), "2003097": (5e6, False), "2004162": (5e6, False), "2012-0146": (50e6, False),
            "2012-0978": (10e6, False), "2013-0023": (10e6, False), "2013-0655": (70e6, False), "2014-0995": (50e6, False),
            "2015-0010": (10e6, False), "2015-2001": (10e6, False), "2016-0354": (10e6, False), "2016-0874": (5e6, False)}


def sac_amount(rows, base):
    """(largest believable amount or None, whether a figure was thrown out) for one contract's rows."""
    v = sorted({r["a"] for r in rows if r["a"] > 0}, reverse=True)
    top, usable = MISTYPED.get(base, (float("inf"), True))
    good = [x for x in v if x < top]
    bad = len(good) < len(v)
    return (good[0] if good and (usable or not bad) else None), bad


def same_job(a, b):
    """'Memorial Auditorium Renovation' and 'Memorial Auditorium Improvement Project' under one contract number."""
    wa, wb = ({w for w in clean(x).split() if len(w) > 3 and not w.isdigit()} for x in (a, b))
    return bool(wa and wb) and len(wa & wb) * 2 >= min(len(wa), len(wb))


def same_party(a, b):
    """'3D Datacom Integrated Security' and '3D Datacom Integrated Security System' under one contract number."""
    ka, kb = org_key(a).split(), org_key(b).split()
    if not ka or not kb:
        return False
    n = min(len(ka), len(kb), 2)
    return ka[:n] == kb[:n] or (ka[0] == kb[0] and len(ka[0]) > 4)


# project notes name public works by address; the house number is dropped, and a party that is only an address is nobody
STREET = r"(?:St|Street|Ave?|Avenue|Blvd|Boulevard|Rd|Road|Dr|Drive|Way|Ct|Court|Ln|Lane|Pl|Place|Cir|Circle|Pkwy|Parkway|Hwy|Highway)"
ADDRESS = re.compile(rf"\b(?!(?:19[89]\d|20[0-2]\d) )\d{{2,5}}(?:\s*(?:-|to|&|and)\s*\d{{2,5}})? (?=(?:[A-Z0-9][\w.']* ){{1,4}}{STREET}\b)", re.I)
ONLY_ADDRESS = re.compile(rf"^\d{{2,5}} (?:[\w.']+ ){{1,4}}{STREET}\.?$", re.I)
DBA = re.compile(r"\s*,?\s*\b(d\s?/?b/?\s?a|doing business as|aka)\b.*$", re.I)


def read_sac(path):
    """Contracts from the Clerk's list: [dict], and a Counter of what was left out and why."""
    out, why, groups = [], Counter(), defaultdict(list)
    with open(path, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            why["rows"] += 1
            m = re.match(r"(\d{4})/(\d\d)/(\d\d)", r["CONTRACT_DATE"] or "")
            d = "-".join(m.groups()) if m else ""
            base = base_no(r["CONTRACT_NUMBER"])
            in_no = re.match(r"((?:19|20)\d\d)", base)
            if d[:4] > "2026" and in_no:              # 2106, 2916: the contract number holds the year
                d = f"{in_no[1]}-01-01"
            if d < "2000" or d[:4] > "2026":
                why["before 2000 or no date"] += 1
                continue
            groups[base].append(dict(no=tidy(r["CONTRACT_NUMBER"]), who=tidy(r["OTHER_PARTY"]).strip(" ,"), job=tidy(r["PROJECT_NAME"]),
                                     a=float(r["PROJECT_AMOUNT"] or 0), d=d, dep=r["DEPARTMENT"]))
    for base, rows in groups.items():
        named, blank = [], []                         # a number can be used twice, so split it by party
        for r in rows:
            if not r["who"] or NOBODY.match(r["who"]) or ONLY_ADDRESS.match(r["who"]):
                blank.append(r)
                continue
            for g in named:
                if any(same_party(r["who"], x["who"]) for x in g):
                    g.append(r)
                    break
            else:
                named.append([r])
        for r in blank:                               # a row without a party belongs to the one contract for the same job
            fits = [g for g in named if r["job"] and any(clean(r["job"]) == clean(x["job"]) for x in g)]
            if len(fits) == 1:
                fits[0].append(dict(r, who=""))
            else:
                why["no party named"] += 1
        for g in named:
            who = Counter(r["who"] for r in g if r["who"]).most_common(1)[0][0]
            jobs = " | ".join(r["job"] for r in g).upper()
            if government(who):
                why["another government"] += len(g)
                continue
            if NOT_JOB.search(jobs) or re.search(r"\b(BANK|SURETY|CASUALTY|INDEMNITY|ESCROW|TITLE COMPANY)\b", clean(who)) \
                    or re.search(r"\b(TRUST|TRUSTEES?|ET AL|HUSBAND|ESTATE OF)\b", clean(who)) or PAYS_CITY.search(f"{clean(who)} @ {jobs}"):
                why["not a contractor's job"] += len(g)
                continue
            amt, bad = sac_amount(g, base)
            if amt is None and not bad:
                why["no amount given"] += len(g)
                continue
            aid = bool(AID.search(jobs))
            who = re.sub(r",? (\d{2,5} [A-Z][^,]*, [A-Z][^,]*, CA\b|P\.? ?O\.? Box).*$", "", DBA.sub("", who)).strip(" ,") or who
            p = person(who) if (amt or 0) < 1_000_000 else None      # a name alone on a job this large is a firm's
            if (p or private_couple(who)) and aid:
                why["a person given aid"] += len(g)
                continue
            if not p and unclear(who) and amt is not None and amt < (25_000 if aid else 10_000):
                why["a small sum, perhaps a private person"] += len(g)
                continue
            job = next((r["job"] for r in g if r["job"]), "")
            out.append(dict(base=base, who=who, person=p, amount=amt, bad=bad, aid=bool(GRANT.search(job.upper())), n=len(g), job=job, twin=False,
                            first=min(r["d"] for r in g), last=max(r["d"] for r in g), dep=g[0]["dep"]))
    by_no = defaultdict(list)                         # one contract under two spellings, a new owner or two vendors: one sum
    for c in sorted(out, key=lambda c: -(c["amount"] or 0)):
        if c["amount"] and any(same_job(c["job"], x["job"]) or c["amount"] == x["amount"] for x in by_no[c["base"]]):
            c["amount"], c["twin"] = None, True
            why["contracts whose sum stands under another party"] += 1
        by_no[c["base"]].append(c)
    seen, keep = {}, []                               # one contract listed under two numbers: same party and odd sum, or same day
    for c in sorted(out, key=lambda c: (c["base"].startswith("PRC"), c["base"])):
        k = (org_key(c["who"]), c["amount"])
        if c["amount"] and c["amount"] >= 100_000 and k in seen and (c["amount"] % 1000 or seen[k]["first"] == c["first"]):
            why["listed twice under two numbers"] += c["n"]
            seen[k]["n"] += c["n"]
            continue
        seen.setdefault(k, c)
        keep.append(c)
    total = Counter()
    for c in keep:
        total[c["person"]] += c["amount"] or 0
    small = [c for c in keep if c["person"] and total[c["person"]] < 10_000]
    why["a person with under $10,000"] += sum(c["n"] for c in small)
    keep = [c for c in keep if not (c["person"] and total[c["person"]] < 10_000)]
    why["kept"] = sum(c["n"] for c in keep)
    return keep, why


def sac_ties(contracts):
    for c in contracts:
        kind = "grant or loan" if c["aid"] else "contract ceiling"
        if c["twin"]:
            note = "the sum stands under another party of this contract number"
        elif c["amount"] is None:
            note = "contract; the source's figure looks mistyped and is left out"
        else:
            note = f"{kind}, not a payment" + (f"; largest of {c['n']} listed versions" if c["n"] > 1 else "")
            note += "; a mistyped figure dropped" if c["bad"] else ""
        job = tidy(ADDRESS.sub("", c["job"]))
        left = 88 - len(note)
        if left > 14 and job:
            note += ": " + job[:left - 2].strip()
        last, first = c["person"] or (c["who"], None)
        yield row(CITY, last, "contracted", c["amount"], c["last"], CITY, note[:89], "sac-contract:" + c["base"], SAC_URL, c["n"],
                  dst_kind="person" if c["person"] else "org", dst_first=first, src_city="Sacramento")


# ---- San Mateo County -------------------------------------------------------------------------------------------

DEPT = {"40000": "Office of Sustainability", "57000": "Aging and Adult Services", "58500": "Contributions to Medical Center",
        "12600": "Agricultural Commissioner/Sealer", "43000": "Department of Emergency Management", "56300": "Emergency Medical Services Fund",
        "73000": "Job Training and Economic Development", "46000": "Public Works Engineering Services",
        "47000": "Public Works Maintenance Services", "48000": "Public Works Programs and Services",
        "45000": "Public Works Management Services", "39700": "Parks Acquisition and Development",
        "15000": "Tax Collector/Treasurer's Office", "39500": "Fish and Game Fund", "22000": "Superior and Municipal Courts"}
# refunds, taxes passed on, staff costs, purchase cards, cash aid to people, provider pay
SKIP_ACCOUNT = {"5184", "5186", "5714", "5734", "5131", "5988", "6125", "6142"}
# a person is kept only for work or space the county bought: professional contracts, trainers, interpreters, leased buildings
WORK_ACCOUNT = re.compile(r"^(58\d\d|5732|5323|6716|5517)$")
MONEY = re.compile(r"\b(BANK|BANCORP|MELLON|TRUST COM\w*|CREDIT UNION|TITLE|ELAVON|AMERICAN EXPRESS|TRANSFER AGENTS)\b")
ALIAS = {"Dpw Pge Ach": ("Pacific Gas and Electric", "filed as 'Dpw Pge Ach'"), "P G and E": ("Pacific Gas and Electric", "filed as 'P G and E'")}


def account(s):
    return re.sub(r"\.0$", "", s or "")


@lru_cache(None)
def smc_keep(vendor, vid, acct):
    """None if the line is a vendor payment, else why it is left out."""
    if NOBODY.match(vendor.strip()) or acct < "5" or vid == "PAYROLL":
        return "payroll and benefits"
    if acct in SKIP_ACCOUNT or vid[:1] in "TEW":     # T: refunds, E and W: employees
        return "refunds, staff costs, purchase cards, cash aid"
    if re.match(r"^Us Bank Smc ", vendor):
        return "refunds, staff costs, purchase cards, cash aid"
    if government(vendor):
        return "another government"
    if private_couple(vendor):
        return "a person, not paid for work or space"
    if person(vendor):
        return None if WORK_ACCOUNT.match(acct) else "a person, not paid for work or space"
    return None


def fiscal_year(d):
    """The county's year runs July to June: 2025-07-01 is in 2025-26."""
    y = int(d[:4]) - (d[5:7] < "07")
    return f"{y}-{(y + 1) % 100:02d}"


def read_smc(files):
    net, why = {}, Counter()
    last = ""
    for path in files:
        with gzip.open(path, "rt", encoding="utf-8-sig", newline="") as f:
            head = next(csv.reader(f))
            for r in csv.DictReader(f, fieldnames=[h.strip() for h in head]):
                v, vid, acct, a = tidy(r["Vendor Name"]), tidy(r["Vendor ID"]), account(r["Acct Code"]), float(r["Total Dollar Amount"] or 0)
                why["rows", "all"] += 1
                why["dollars", "all"] += a
                last = max(last, r["Check Date"][:10])
                no = smc_keep(v, vid, acct)
                if no:
                    why["rows", no] += 1
                    why["dollars", no] += a
                    continue
                p = person(v)
                v = ", ".join(p) if p else v              # 'Doe, Jane' and 'Jane Doe LMFT' are one person
                code, d = account(r["Department Code"]), r["Check Date"][:10]
                dept = DEPT.get(code, tidy(r["Department"]).replace("&", "and"))
                o = net.setdefault((dept, v, fiscal_year(d)), [0.0, 0, "", vid, code, Counter()])
                o[0] += a
                o[1] += 1
                o[2] = max(o[2], d)
                o[3] = min(o[3], vid)
                o[5][tidy(r["Account Description"])] += a
    total = Counter()
    for (dept, v, fy), o in net.items():
        total[v] += o[0]
    for k in list(net):
        a, n = net[k][:2]
        no = "credits as large as the payments" if a <= 0.005 else "a person with under $10,000" if total[k[1]] < 10_000 and person(k[1]) else None
        if no:
            why["rows", no] += n
            why["dollars", no] += a
            del net[k]
    why["last", "all"] = last
    why["rows", "kept"] = sum(o[1] for o in net.values())
    why["dollars", "kept"] = sum(o[0] for o in net.values())
    return net, why


def smc_ties(net):
    for (dept, v, fy), (a, n, d, vid, code, what) in sorted(net.items()):
        name, extra = ALIAS.get(v, (v, None))
        if MONEY.search(clean(v)):
            extra = "a bank or title company: may be passing money through"
        note = f"paid in fiscal {fy}: " + (extra or what.most_common(1)[0][0])
        p = person(name)
        last, first = p or (name, None)
        yield row(f"{dept} ({COUNTY})", last, "city_paid", round(a, 2), d, COUNTY, note[:89], f"smc:{code}:{vid}:{fy}", SMC_URL, n,
                  dst_kind="person" if p else "org", dst_first=first)


# ---- Gambling Control Commission --------------------------------------------------------------------------------

ENTITY = re.compile(r"\b(TRUST|INC|LLC|LP|L P|CORP|CORPORATION|FOUNDATION|PARTNERSHIP|ASSOCIATION|ASSOCIATES|CLUB|CLUB ROOM|HOLDINGS|GROUP|CASINOS?|COMPANY|"
                    r"DECLARATION|ARTICHOKE JOE S|GAMING|SERVICES|PARTNERS)\b")


def read_cards(page):
    """[(licence, owner, cardroom, status)] from the page's table, and the count the page prints."""
    i = page.find('class="licenseList"')
    out = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page[i:], re.S) if i > 0 else ():
        c = [tidy(html.unescape(re.sub(r"<[^>]+>", " ", x))) for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if len(c) == 5 and re.match(r"GE(OW|EN)-\d+$", c[0]):
            out.append(tuple(c[:4]))
    m = re.search(r"Total Active Owners:\s*(?:<[^>]+>\s*)*([\d,]+)", page)
    return out, int(m[1].replace(",", "")) if m else 0


def cards_ties(owners, day):
    entity = defaultdict(set)
    for no, who, room, _ in owners:
        if no.startswith("GEEN"):
            entity[room].add(no)
    groups = defaultdict(list)
    for no, who, room, status in owners:
        groups[who, room, no[:4]].append((no, status))
    for (who, room, kind), v in groups.items():
        last, first = (who, None) if ENTITY.search(clean(who)) else split_name(who)
        nos = sorted({x[0] for x in v})
        ids = entity.get(room, ())
        note = f"state licence status: {v[0][1]}" + (f"; {len(nos)} owner licences" if len(nos) > 1 else "") + "; no share published"
        yield row(last, room, "owns", None, day, "Cardroom licence holder" if kind == "GEEN" else "Licensed cardroom owner", note[:89],
                  ", ".join(nos), CARDS_URL, len(v), src_kind="person" if first else "org", src_first=first, src_state=None,
                  dst_id="cgcc:" + next(iter(ids)) if len(ids) == 1 else None)


MONEY5 = re.compile(r"((?:\$?[\d,]*\.\d\d\s*){5})$")


def read_rstf(text):
    """({tribe: this quarter's distribution}, the table's printed total) from the text of one report's Exhibit 1."""
    out, name, on, total = {}, "", False, None
    for ln in text.splitlines():
        ln = tidy(ln)
        if re.match(r"Exhibit 1$", ln, re.I):
            on, name = True, ""
        elif re.match(r"(Exhibit 2$|Footnotes)", ln, re.I):
            on = False
        if not on:
            continue
        m = MONEY5.search(ln)
        start = re.match(r"(\d{1,2}) (?=[A-Z])", ln)
        if start:
            name = ""
        name = f"{name} {ln[start.end():] if start else ln}"
        if not m:
            continue
        paid = float(m[1].split()[3].replace("$", "").replace(",", ""))
        if re.match(r"Total\b", ln):
            total = paid
            break
        who = tidy(re.sub(r"\(.*?\)", " ", name[:name.rindex(m[1].strip())]))
        who = re.sub(r"\s+\d$", "", who)               # the footnote mark of a tribe that no longer qualifies
        who = tidy(who.replace("Me- Wuk", "Me-Wuk").replace("- ", "-")).replace("Ni’", "Ni'")
        if paid > 0:
            out[who] = paid
        name = ""
    return out, total


def pdf_text(path):
    return subprocess.run(["pdftotext", "-raw", path, "-"], capture_output=True, text=True, check=True).stdout


def rstf_ties(paid, quarter, url):
    for who, a in paid.items():
        yield row(COMMISSION, who, "awarded", a, quarter, "Tribal revenue sharing", "equal share for the quarter, from casino tribes' payments",
                  f"cgcc:rstf:{quarter}", url, 1, src_city="Sacramento")


# ---- staging ----------------------------------------------------------------------------------------------------

COLS = ("src src_kind src_first src_city src_state src_id dst dst_kind dst_first dst_city dst_state dst_id type amount date category note "
        "filing url n").split()


def row(src, dst, typ, amount, when, category, note, filing, url, n, src_kind="agency", src_first=None, src_city=None, src_state="CA",
        src_id=None, dst_kind="org", dst_first=None, dst_city=None, dst_state=None, dst_id=None):
    if typ in ("owns", "awarded"):
        dst_state = "CA"
    return (src, src_kind, src_first, src_city, src_state, src_id, dst, dst_kind, dst_first, dst_city, dst_state, dst_id, typ, amount,
            when, category, note, filing, url, n)


def stage(raw, out):
    p = lambda n: os.path.join(raw, n)
    listing = json.load(open(p("files.json")))
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    tmp = out + ".part"
    if os.path.exists(tmp):
        os.remove(tmp)
    con = duckdb.connect(tmp)
    con.execute("SET threads=1")
    con.execute("SET memory_limit='1GB'")
    con.execute("CREATE TABLE ties (" + ", ".join(
        c + (" DOUBLE" if c == "amount" else " DATE" if c == "date" else " INTEGER" if c == "n" else " TEXT") for c in COLS) + ")")
    con.execute("CREATE TABLE stage_meta (source TEXT, staged_at TIMESTAMP, rows_in BIGINT, rows_out BIGINT, as_of TEXT)")

    def put(source, ties, rows_in, as_of):
        ties = list(ties)
        with open(tmp + ".csv", "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(["\\N" if x is None else x for x in t] for t in ties)
        if ties:
            con.execute(f"COPY ties FROM '{tmp}.csv' (FORMAT csv, HEADER false, NULLSTR '\\N')")
        os.remove(tmp + ".csv")
        con.execute("INSERT INTO stage_meta VALUES (?, now()::TIMESTAMP, ?, ?, ?)", [source, rows_in, len(ties), as_of])
        log(f"{source}: {len(ties):,} ties, ${sum(t[13] or 0 for t in ties):,.2f}")

    if os.path.exists(p("sac.csv")):
        contracts, why = read_sac(p("sac.csv"))
        for k, v in why.most_common():
            log(f"  Sacramento rows, {k}: {v:,}")
        put("sacramento_contracts", sac_ties(contracts), why["rows"], f"contracts filed to {max((c['last'] for c in contracts), default='')}")
    files = sorted(glob.glob(p("smc-*.csv.gz")))
    if files:
        net, why = read_smc(files)
        end = why.pop(("last", "all"))
        for (what, k), v in sorted(why.items()):
            log(f"  San Mateo {what}, {k}: {v:,.0f}" if what == "rows" else f"  San Mateo {what}, {k}: ${v:,.2f}")
        said = sum(listing.get(os.path.basename(f), {}).get("total", 0) for f in files)
        if abs(said - why["dollars", "all"]) > 1:
            raise SystemExit(f"San Mateo: the files add up to {why['dollars', 'all']:,.2f}, the site says {said:,.2f}")
        put("san_mateo_checkbook", smc_ties(net), int(why["rows", "all"]), "checks dated 2015-01-01 to " + end)
    if os.path.exists(p("cards.html")):
        owners, said = read_cards(open(p("cards.html"), encoding="utf-8").read())
        day = listing["cards.html"]["fetched"]
        put("cardroom_owners", cards_ties(owners, day), len(owners), f"licences listed on {day}")
    reports = sorted(glob.glob(p("rstf-*.pdf")))
    for path in reports:
        q = os.path.basename(path)[5:15]
        paid, total = read_rstf(pdf_text(path))
        if not total or abs(sum(paid.values()) - total) > 0.01:
            raise SystemExit(f"{path}: the rows add up to {sum(paid.values()):,.2f}, the table says {total}")
        put(f"rstf_{q}", rstf_ties(paid, q, listing[os.path.basename(path)]["url"]), len(paid), f"quarter ended {q}")
    con.close()
    os.replace(tmp, out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("raw")
    f.add_argument("--only", default=",".join(FETCH))
    f.add_argument("--force", action="store_true", help="fetch the San Mateo years and tribal reports again even if unchanged")
    s = sub.add_parser("stage")
    s.add_argument("raw")
    s.add_argument("out")
    a = ap.parse_args(argv)
    if a.cmd == "fetch":
        sys.exit(0 if fetch(a.raw, a.only.split(","), a.force) else 1)
    stage(a.raw, a.out)


if __name__ == "__main__":
    main()
