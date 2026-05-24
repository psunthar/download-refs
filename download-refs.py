#!/usr/bin/env python3
"""Download PDFs for a list of DOIs.

For each DOI the script asks the Unpaywall API for a legally open-access
PDF and, when one exists, downloads it. DOIs with no OA copy (most IEEE /
Springer paywalled articles) are reported with their publisher landing
page so they can be fetched manually through institutional access. The
script never attempts to bypass a paywall.

Usage:
    python3 download-refs.py 10.1109/JPROC.2014.2317451 10.1109/TSTE.2016.2586941
    python3 download-refs.py -f refs-dois.txt
    python3 download-refs.py -f refs-dois.txt -o refs -e you@example.org

Input forms (command-line args, or one per line in the -f file; '#'
starts a comment). An optional second token names the output file stem:
    10.1109/JPROC.2014.2317451   lawder2014
    https://doi.org/10.1186/s42500-019-0006-5   bmc2019
    10.1109/TSTE.2016.2586941
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

UNPAYWALL = "https://api.unpaywall.org/v2/{doi}?email={email}"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) doi-fetch/1.0"
TIMEOUT = 30  # seconds


def normalize_doi(s):
    s = s.strip()
    s = re.sub(r"^https?://(dx\.)?doi\.org/", "", s, flags=re.I)
    s = re.sub(r"^doi:", "", s, flags=re.I)
    return s.strip()


def safe_stem(doi):
    return re.sub(r"[^A-Za-z0-9._-]", "_", doi)


def http_get(url, accept=None):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    if accept:
        req.add_header("Accept", accept)
    return urllib.request.urlopen(req, timeout=TIMEOUT)


def find_oa_pdf(doi, email):
    """Return (pdf_url, landing_url). pdf_url is None if no OA PDF exists."""
    url = UNPAYWALL.format(doi=urllib.parse.quote(doi),
                           email=urllib.parse.quote(email))
    with http_get(url) as r:
        data = json.load(r)
    landing = data.get("doi_url") or ("https://doi.org/" + doi)
    locs = []
    if data.get("best_oa_location"):
        locs.append(data["best_oa_location"])
    locs += data.get("oa_locations") or []
    for loc in locs:
        pdf = loc.get("url_for_pdf")
        if not pdf and (loc.get("url") or "").lower().endswith(".pdf"):
            pdf = loc["url"]
        if pdf:
            return pdf, landing
    return None, landing


def download_pdf(url, dest):
    with http_get(url, accept="application/pdf") as r:
        head = r.read(5)
        if head[:4] != b"%PDF":
            raise ValueError("response is not a PDF (no %PDF header)")
        tmp = dest + ".part"
        with open(tmp, "wb") as f:
            f.write(head)
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                f.write(chunk)
        os.replace(tmp, dest)


def parse_inputs(args, file):
    raw = list(args)
    if file:
        with open(file) as fh:
            for line in fh:
                line = line.split("#", 1)[0].strip()
                if line:
                    raw.append(line)
    items = []
    for entry in raw:
        parts = entry.replace(",", " ").split()
        doi = normalize_doi(parts[0])
        stem = parts[1] if len(parts) > 1 else safe_stem(doi)
        items.append((doi, stem))
    return items


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(
        description="Download open-access PDFs for a list of DOIs via Unpaywall.")
    ap.add_argument("dois", nargs="*", help="DOIs or doi.org URLs")
    ap.add_argument("-f", "--file",
                    help="file with one DOI (optionally 'DOI stem') per line")
    ap.add_argument("-o", "--outdir", default=os.path.join(here, "refs"),
                    help="output directory (default: <script dir>/refs)")
    ap.add_argument("-e", "--email",
                    default=os.environ.get("UNPAYWALL_EMAIL", "p.sunthar@iitb.ac.in"),
                    help="contact email required by the Unpaywall API")
    ap.add_argument("--delay", type=float, default=1.0,
                    help="seconds to wait between requests (be polite)")
    args = ap.parse_args()

    items = parse_inputs(args.dois, args.file)
    if not items:
        ap.error("no DOIs given (pass them as arguments or via -f FILE)")
    os.makedirs(args.outdir, exist_ok=True)

    got, manual, failed = [], [], []
    for i, (doi, stem) in enumerate(items):
        if i:
            time.sleep(args.delay)
        dest = os.path.join(args.outdir, stem + ".pdf")
        print(f"[{i + 1}/{len(items)}] {doi}  -> {stem}.pdf")
        if os.path.exists(dest):
            print(f"    already present: {dest}")
            got.append(doi)
            continue
        try:
            pdf_url, landing = find_oa_pdf(doi, args.email)
        except Exception as e:
            print(f"    Unpaywall lookup failed: {e}")
            failed.append(doi)
            continue
        if not pdf_url:
            print(f"    no open-access PDF; fetch manually: {landing}")
            manual.append((doi, landing))
            continue
        try:
            download_pdf(pdf_url, dest)
            print(f"    saved: {dest}")
            got.append(doi)
        except Exception as e:
            print(f"    download failed ({e}); source page: {landing}")
            manual.append((doi, landing))

    print("\nSummary")
    print(f"  downloaded : {len(got)}")
    print(f"  manual     : {len(manual)}")
    print(f"  failed     : {len(failed)}")
    if manual:
        print("\n  Paywalled / no OA copy — open each page below through your")
        print(f"  IITB institutional access and save the PDF into {args.outdir}/")
        print("  using the stem shown above (e.g. wang2016.pdf):")
        for doi, landing in manual:
            print(f"    {doi}  ->  {landing}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
