"""Unpack and clean the CAL-ACCESS tables the influence map reads, straight out of dbwebexport.zip.

    python3 -I scripts/clean_calaccess.py dbwebexport.zip CLEAN_DIR

Each table is streamed from the zip, invalid UTF-8 bytes are dropped and carriage returns removed (the same as
`iconv -f utf-8 -t utf-8 -c | tr -d '\\r'` in the README), and written to CLEAN_DIR/<TABLE>.TSV. Nothing but the
cleaned tables touches the disk, so the 9 GB of raw tables are never unpacked. The zip is downloaded data: run
this with python3 -I.
"""
import codecs
import os
import sys
import zipfile

TABLES = """CVR_CAMPAIGN_DISCLOSURE_CD CVR2_CAMPAIGN_DISCLOSURE_CD RCPT_CD EXPN_CD S496_CD S497_CD S498_CD S401_CD SMRY_CD
FILERNAME_CD FILER_FILINGS_CD FILINGS_CD FILER_LINKS_CD FILER_XREF_CD FILER_TO_FILER_TYPE_CD FILER_TYPES_CD
FILER_INTERESTS_CD CVR_REGISTRATION_CD CVR2_REGISTRATION_CD CVR_LOBBY_DISCLOSURE_CD CVR2_LOBBY_DISCLOSURE_CD LEMP_CD
LPAY_CD LEXP_CD LCCM_CD LOTH_CD LATT_CD LOBBY_AMENDMENTS_CD LOOKUP_CODES_CD LOAN_CD DEBT_CD CVR_SO_CD CVR2_SO_CD
F501_502_CD""".split()


def clean(zf, member, dest):
    dec = codecs.getincrementaldecoder("utf-8")(errors="ignore")
    with zf.open(member) as src, open(dest + ".part", "wb") as out:
        while True:
            chunk = src.read(1 << 24)
            if not chunk:
                break
            out.write(dec.decode(chunk).replace("\r", "").encode("utf-8"))
        out.write(dec.decode(b"", final=True).replace("\r", "").encode("utf-8"))
    os.replace(dest + ".part", dest)


def main(argv=None):
    zpath, out = (argv or sys.argv[1:])[:2]
    os.makedirs(out, exist_ok=True)
    with zipfile.ZipFile(zpath) as zf:
        members = {os.path.basename(n).upper(): n for n in zf.namelist() if n.upper().endswith(".TSV")}
        missing = [t for t in TABLES if f"{t}.TSV" not in members]
        if missing:
            raise SystemExit(f"not in the export: {', '.join(missing)}")
        for t in TABLES:
            dest = os.path.join(out, f"{t}.TSV")
            clean(zf, members[f"{t}.TSV"], dest)
            print(f"{t}: {os.path.getsize(dest):,} bytes", flush=True)


if __name__ == "__main__":
    main()
