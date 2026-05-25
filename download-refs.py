#!/usr/bin/env python3
"""Download reference PDFs from a list of DOIs and/or URLs.

Each input line is either:
  * a DOI (or doi.org URL) -> first looked up via the Unpaywall API for an
    open-access PDF; on a miss, the DOI is resolved to the publisher page
    and the PDF link is dug out of it (e.g. doi.org -> IEEE abstract ->
    stamp.jsp -> iframe PDF), which works on an IP-authenticated network; or
  * any other URL -> downloaded directly.

Direct URLs are handled in a way that copes with publisher "viewer" pages
(e.g. IEEE's stamp.jsp) that do not return a PDF at the top level but embed
it in an <iframe>/<frame>/<object>. The script:
  1. GETs the URL with a browser User-Agent, following redirects;
  2. if the body is already a PDF (%PDF header), saves it;
  3. otherwise treats it as HTML, extracts the embedded PDF link, and
     fetches that with a Referer back to the page;
  4. reuses one cookie jar across both requests, so an IP-authenticated
     institutional session (run this from inside that network) carries over.

It never bypasses authentication or a paywall: it only fetches what the
machine it runs on is already entitled to. A page whose PDF is built purely
in JavaScript (a blob with no fetchable URL) cannot be scripted this way --
use the browser's Print-to-PDF, or a headless browser, for those.

Usage:
    python3 download-refs.py -f refs-dois.txt
    python3 download-refs.py 10.1186/s42500-019-0006-5
    python3 download-refs.py "https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber=6811152" lawder2014

Input forms (args, or one per line in -f file; '#' starts a comment). An
optional second token names the output file stem:
    10.1109/JPROC.2014.2317451                                  lawder2014
    https://ieeexplore.ieee.org/stamp/stamp.jsp?arnumber=7506096 wang2016
    https://doi.org/10.1186/s42500-019-0006-5                   bmc2019
"""
import argparse
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

UNPAYWALL = "https://api.unpaywall.org/v2/{doi}?email={email}"
USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64; rv:128.0) "
              "Gecko/20100101 Firefox/128.0")
TIMEOUT = 45  # seconds

# One opener with a cookie jar, shared across requests so an
# institutional (IP/cookie) session established on a wrapper page
# carries over to the embedded PDF fetch.
_OPENER = urllib.request.build_opener(
    urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


def normalize_doi(s):
    s = s.strip()
    s = re.sub(r"^https?://(dx\.)?doi\.org/", "", s, flags=re.I)
    s = re.sub(r"^doi:", "", s, flags=re.I)
    return s.strip()


def safe_stem(s):
    return re.sub(r"[^A-Za-z0-9._-]", "_", s).strip("_") or "ref"


def is_url(s):
    return bool(re.match(r"^https?://", s, flags=re.I))


def is_doi_url(s):
    return bool(re.match(r"^https?://(dx\.)?doi\.org/", s, flags=re.I))


def classify(token):
    """Return ('doi', value) or ('url', value)."""
    if is_doi_url(token):
        return ("doi", normalize_doi(token))
    if is_url(token):
        return ("url", token)
    return ("doi", normalize_doi(token))


def is_source(token):
    """A source is a URL or a bare/`doi:` DOI ('10.<registrant>/...'). A
    plain word like 'wang2016' is not -- it is an output stem."""
    return is_url(token) or bool(re.match(r"^(?:doi:)?10\.\d+/", token, flags=re.I))


def regroup_cli(args):
    """Argparse splits 'DOI stem' into two list items; rejoin them so a
    non-source token becomes the stem of the source that precedes it.
    'a.doi b.doi' -> two items; 'a.doi name' -> one item 'a.doi name'."""
    entries = []
    for tok in args:
        if is_source(tok) or not entries:
            entries.append(tok)
        else:
            entries[-1] = entries[-1] + " " + tok
    return entries


def url_stem(url):
    p = urllib.parse.urlparse(url)
    q = urllib.parse.parse_qs(p.query)
    if "arnumber" in q:
        return "ieee_" + safe_stem(q["arnumber"][0])
    base = os.path.basename(p.path).rsplit(".", 1)[0]
    return safe_stem(base or p.netloc)


def _get(url, referer=None):
    headers = {"User-Agent": USER_AGENT,
               "Accept": "application/pdf,text/html,*/*"}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    return _OPENER.open(req, timeout=TIMEOUT)


def _write(dest, data):
    tmp = dest + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, dest)


def _unescape(url):
    return url.replace("&amp;", "&")


def find_embedded_pdf(html, base_url):
    """Pull a PDF URL out of an HTML viewer wrapper (iframe/frame/object/JS)."""
    # An <iframe>/<frame> whose src references a PDF endpoint -- including
    # IEEE's getPDF.jsp / stampPDF, which serve a PDF with no .pdf suffix.
    m = re.search(r'<(?:iframe|frame)[^>]+\bsrc\s*=\s*["\']([^"\']+)["\']',
                  html, flags=re.I)
    if m and "pdf" in m.group(1).lower():
        return urllib.parse.urljoin(base_url, _unescape(m.group(1)))
    # Any src/href/data attribute whose value mentions .pdf
    for m in re.finditer(r'(?:src|href|data)\s*=\s*["\']([^"\']+)["\']',
                         html, flags=re.I):
        val = m.group(1)
        if ".pdf" in val.lower():
            return urllib.parse.urljoin(base_url, _unescape(val))
    # Bare PDF URL anywhere in the page (e.g. a JS string)
    m = re.search(r'["\'](https?://[^"\']+\.pdf[^"\']*)["\']', html, flags=re.I)
    if m:
        return _unescape(m.group(1))
    return None


def find_pdf_nav_link(html, base_url):
    """Find a link that *leads to* the PDF (or its viewer) when the page
    itself is a publisher abstract/landing page rather than the PDF."""
    # IEEE: an explicit link to the stamp viewer page
    m = re.search(r'["\']([^"\']*stamp/stamp\.jsp\?[^"\']*arnumber=\d+[^"\']*)["\']',
                  html, flags=re.I)
    if m:
        return urllib.parse.urljoin(base_url, _unescape(m.group(1)))
    # IEEE: an abstract page /document/<n>/ -> construct the stamp URL
    m = re.search(r'ieeexplore\.ieee\.org/document/(\d+)', base_url, flags=re.I)
    if m:
        return ("https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber="
                + m.group(1))
    # Generic: a link mentioning pdf together with download/fulltext/render
    for mm in re.finditer(r'(?:href|src)\s*=\s*["\']([^"\']+)["\']',
                          html, flags=re.I):
        v = mm.group(1)
        if "pdf" in v.lower() and re.search(r'download|fulltext|direct|render',
                                            v, flags=re.I):
            return urllib.parse.urljoin(base_url, _unescape(v))
    return None


def save_from_url(url, dest, referer=None, _depth=0, _seen=None):
    """Download `url` to `dest`, following publisher wrappers to the PDF.

    Handles, in order: a direct PDF; an HTML viewer that embeds the PDF in
    an iframe/object; and an abstract/landing page that links onward to the
    PDF or its viewer (e.g. doi.org -> IEEE abstract -> stamp.jsp -> iframe).
    Returns (status, path): 'pdf' on success, 'html' if it could only save a
    wrapper page. Depth-limited with a visited-set to avoid loops."""
    if _seen is None:
        _seen = set()
    if url in _seen or _depth > 3:
        return ("html", None)
    _seen.add(url)

    with _get(url, referer=referer) as r:
        data = r.read()
        final_url = r.geturl()
        ctype = r.headers.get_content_type()

    if data[:4] == b"%PDF":
        _write(dest, data)
        return ("pdf", dest)

    looks_html = ctype in ("text/html", "application/xhtml+xml") or b"<" in data[:200]
    if looks_html:
        html = data.decode("utf-8", "ignore")
        link = find_embedded_pdf(html, final_url) or find_pdf_nav_link(html, final_url)
        if link and link not in _seen:
            status, path = save_from_url(link, dest, referer=final_url,
                                         _depth=_depth + 1, _seen=_seen)
            if status == "pdf":
                return status, path
        html_dest = (dest[:-4] if dest.endswith(".pdf") else dest) + ".wrapper.html"
        _write(html_dest, data)
        return ("html", html_dest)

    # Unknown content type but not HTML; save as-is for inspection.
    _write(dest, data)
    return ("pdf", dest) if data[:4] == b"%PDF" else ("html", dest)


def find_oa_pdf(doi, email):
    """Return (pdf_url, landing_url); pdf_url is None when no OA copy.

    Tolerant by design: Unpaywall returns HTTP 404 for DOIs it has not
    indexed yet (common for very recent papers). Any lookup error is treated
    as 'no OA copy' so the caller can still fall back to the publisher page."""
    url = UNPAYWALL.format(doi=urllib.parse.quote(doi),
                           email=urllib.parse.quote(email))
    landing = "https://doi.org/" + doi
    try:
        with _get(url) as r:
            data = json.load(r)
    except Exception:
        return None, landing
    landing = data.get("doi_url") or landing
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


def parse_inputs(args, file):
    raw = regroup_cli(args)
    if file:
        with open(file) as fh:
            for line in fh:
                line = line.split("#", 1)[0].strip()
                if line:
                    raw.append(line)
    items = []
    for entry in raw:
        # split on whitespace; a trailing token (no scheme, no '/') is the stem
        toks = entry.split()
        src = toks[0]
        stem = toks[1] if len(toks) > 1 else None
        kind, value = classify(src)
        if not stem:
            stem = safe_stem(value) if kind == "doi" else url_stem(value)
        items.append((kind, value, stem))
    return items


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(
        description="Download reference PDFs from DOIs (Unpaywall OA) and/or URLs.")
    ap.add_argument("sources", nargs="*", help="DOIs and/or URLs")
    ap.add_argument("-f", "--file",
                    help="file with one DOI/URL (optionally 'SRC stem') per line")
    ap.add_argument("-o", "--outdir", default=os.path.join(here, "refs"),
                    help="output directory (default: <script dir>/refs)")
    ap.add_argument("-e", "--email",
                    default=os.environ.get("UNPAYWALL_EMAIL", "p.sunthar@iitb.ac.in"),
                    help="contact email required by the Unpaywall API")
    ap.add_argument("--delay", type=float, default=1.0,
                    help="seconds to wait between requests (be polite)")
    args = ap.parse_args()

    items = parse_inputs(args.sources, args.file)
    if not items:
        ap.error("no sources given (pass DOIs/URLs as arguments or via -f FILE)")
    os.makedirs(args.outdir, exist_ok=True)

    got, manual, failed = [], [], []
    for i, (kind, value, stem) in enumerate(items):
        if i:
            time.sleep(args.delay)
        dest = os.path.join(args.outdir, stem + ".pdf")
        print(f"[{i + 1}/{len(items)}] {kind}: {value}  -> {stem}.pdf")
        if os.path.exists(dest):
            print(f"    already present: {dest}")
            got.append(value)
            continue
        try:
            if kind == "doi":
                pdf_url, landing = find_oa_pdf(value, args.email)
                status, path = ("html", None)
                # 1) Try the Unpaywall open-access PDF, if any.
                if pdf_url:
                    try:
                        status, path = save_from_url(pdf_url, dest)
                    except Exception as e:
                        print(f"    OA PDF url failed ({e})")
                # 2) Fall back to resolving the DOI through the publisher page
                #    and digging the PDF out of it (doi.org -> abstract ->
                #    stamp.jsp -> getPDF iframe). Works for IEEE on an
                #    IP-authenticated network; best-effort elsewhere.
                if status != "pdf":
                    print(f"    trying publisher page: {landing}")
                    try:
                        status, path = save_from_url("https://doi.org/" + value, dest,
                                                     referer="https://doi.org/")
                    except Exception as e:
                        print(f"    publisher fetch failed ({e})")
                        status, path = ("html", landing)
                    if status != "pdf":
                        path = landing  # report the landing page for manual fetch
            else:
                status, path = save_from_url(value, dest, referer=value)
        except Exception as e:
            print(f"    failed: {e}")
            failed.append(value)
            continue

        if status == "pdf":
            print(f"    saved: {path}")
            got.append(value)
        else:
            print(f"    could not extract a PDF; saved wrapper for inspection: {path}")
            print("    (the page likely renders the PDF in JavaScript; use the")
            print("     browser's Print-to-PDF, or a headless browser, for this one)")
            manual.append((value, path))

    print("\nSummary")
    print(f"  downloaded : {len(got)}")
    print(f"  manual     : {len(manual)}")
    print(f"  failed     : {len(failed)}")
    if manual:
        print("\n  Needs manual handling (paywalled, or JS-rendered viewer):")
        for value, where in manual:
            print(f"    {value}  ->  {where}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
