"""Download the San Francisco and Los Angeles ethics commission datasets (Socrata) that influence.stage_local reads.

    python3 scripts/fetch_socrata.py LOCAL_DIR [--force]

Writes LOCAL_DIR/sf_<id>.csv and LOCAL_DIR/lacity_<id>.csv, 200,000 rows a page. A file already on disk is kept
unless --force is given (then every dataset is fetched again, which a refresh needs: these datasets grow daily).
Each file is written to .part first and renamed when complete, so an interrupted run never leaves half a file.
"""
import os
import sys
import time
import urllib.parse
import urllib.request

SF_TX = ("filing_id_number,filing_date,fppc_id,filer_name,filer_type,filer_nid,form_type,calculated_amount,calculated_date,"
         "transaction_first_name,transaction_last_name,transaction_city,transaction_state,transaction_occupation,"
         "transaction_employer,transaction_description,transaction_code,entity_code,committee_id,cal_transaction_type,"
         "record_type,memo_code,support_oppose_code,ballot_name,ballot_number,ballot_jurisdiction,candidate_first_name,"
         "candidate_last_name,office_description,district_number,election_date,amount_type,is_itemized")
SETS = [("data.sf.gov", "pitq-e56w", SF_TX),   # campaign transactions
        ("data.sf.gov", "4c8t-ngau", None), ("data.sf.gov", "ycpn-rdee", None), ("data.sf.gov", "5f5n-tdbf", None),
        ("data.lacity.org", "m6g2-gc6c", None), ("data.lacity.org", "5mrt-4zhe", None),
        ("data.lacity.org", "9z5d-hgrh", None), ("data.lacity.org", "h6ky-vznd", None),
        ("data.lacity.org", "j4zm-9kqu", None), ("data.lacity.org", "4xuf-944h", None),
        ("data.lacity.org", "ybqa-gmkn", None)]
PAGE = 200_000


def fetch(out, force=False):
    os.makedirs(out, exist_ok=True)
    for dom, ds, sel in SETS:
        path = os.path.join(out, f"{dom.split('.')[1]}_{ds}.csv")
        if os.path.exists(path) and not force:
            continue
        off, first = 0, True
        with open(path + ".part", "wb") as f:
            while True:
                q = {"$limit": PAGE, "$offset": off, "$order": ":id"}
                if sel:
                    q["$select"] = sel
                url = f"https://{dom}/resource/{ds}.csv?" + urllib.parse.urlencode(q)
                for t in range(6):
                    try:
                        data = urllib.request.urlopen(url, timeout=600).read()
                        break
                    except Exception as e:  # noqa: BLE001 - retried, then fatal
                        print("retry", ds, off, e, flush=True)
                        time.sleep(10 * (t + 1))
                else:
                    raise SystemExit(f"failed {url}")
                head, _, body = data.partition(b"\n")
                f.write(data if first else body)
                first = False
                off += PAGE
                if body.count(b"\n") < PAGE - 5:   # last page (quoted newlines make the count approximate)
                    break
        os.replace(path + ".part", path)
        print(dom, ds, f"{os.path.getsize(path):,} bytes", flush=True)


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if len(args) != 1:
        raise SystemExit(__doc__)
    fetch(args[0], force="--force" in sys.argv)
