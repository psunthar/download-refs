#!/usr/bin/env python3
"""Download reference PDFs from a list of DOIs and/or URLs.

Each input line is either:
  * a DOI (or doi.org URL) -> first looked up via the Unpaywall API for an
    open-access PDF; on a miss, the DOI is resolved to the publisher page
    and the PDF link is dug out of it (e.g. doi.org -> IEEE abstract ->
    stamp.jsp -> iframe PDF, or doi.org -> ACS landing -> /doi/pdf/<doi>),
    which works on an IP-authenticated network; or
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

Some publishers (e.g. ACS / pubs.acs.org) sit behind a Cloudflare bot wall
that fingerprints the TLS handshake, so a scripted HTTP client is rejected
even with a valid clearance cookie. For these, the script falls back to a
headless Chrome: it loads the article landing page (where the non-interactive
JS challenge auto-clears), then runs a same-origin fetch() of the PDF from
inside that page, so the bytes come down over the browser's own fingerprint
and cookies. Enabled by default when Chrome/Chromium is installed; disable
with --no-browser. Publisher landing/PDF URL patterns live in the PUBLISHERS
registry -- add a registrant there to extend coverage.

Some publishers (e.g. Elsevier / ScienceDirect) use an *interactive* bot
check -- a checkbox headless Chrome cannot click. Clear it once by hand into a
persistent profile, then reuse that cleared session:

    python3 download-refs.py --profile ~/.cache/refdl --solve 10.1016/...
    # a visible browser opens; tick the box, let the page load, close it
    python3 download-refs.py --profile ~/.cache/refdl -f refs.txt
    # subsequent ScienceDirect refs now go through (until the cookie expires)

When a cleared page has no fetchable PDF at all -- an HTML-only chapter, or a
scanned-document JS viewer whose PDF endpoint is behind a second bot check --
the whole page is saved instead as a self-contained MHTML archive
(<stem>.mhtml: text + figures in one file), which is enough for reading and
citations even when the publisher offers no downloadable PDF.

It never bypasses authentication or a paywall: it only fetches what the
machine it runs on is already entitled to (open PDF, or institutional IP
auth). A page whose PDF is built purely in JavaScript (a blob with no
fetchable URL) cannot be scripted this way -- use the browser's Print-to-PDF
for those.

Usage:
    python3 download-refs.py -f refs-dois.txt
    python3 download-refs.py 10.1186/s42500-019-0006-5
    python3 download-refs.py "https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber=6811152" lawder2014

Input forms (args, or one per line in -f file; '#' starts a comment). A
second token may name the output file stem; it is OPTIONAL. When omitted, a
DOI is auto-named from its Crossref metadata as

    YYYYabbrvNNN-author.pdf   e.g. 10.1021/ie001035a -> 2001iecr5246-dixonetal.pdf

where YYYY is the publication year, abbrv a lowercase journal/book shortform
(initials of its significant words), NNN the article's first page (omitted
for books), and author the first-author surname (lowercase, '+etal' when
there is more than one author). The matching BibTeX key is PrefYY -- 3-letter
surname prefixes plus the two-digit year (e.g. DixNij01) -- echoing the
existing refs/ naming. Pass --bib [FILE] to append a re-keyed Crossref BibTeX
entry per saved DOI; with no FILE, it defaults to <outdir>/references.bib.

    10.1109/JPROC.2014.2317451                                  lawder2014
    10.1021/ie001035a                                           # auto-named
    https://ieeexplore.ieee.org/stamp/stamp.jsp?arnumber=7506096 wang2016
    https://doi.org/10.1186/s42500-019-0006-5                   bmc2019
"""
import argparse
import base64
import http.cookiejar
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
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


def _is_pdf(data):
    return data[:4] == b"%PDF"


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
    # ACS (pubs.acs.org): doi.org resolves to the landing/abstract page
    # /doi/[abs/|full/|epdf/]<doi>; the "Open PDF" button serves the PDF
    # from /doi/pdf/<doi>?ref=article_openPDF. There is no .pdf suffix and
    # no download/fulltext token, so neither generic finder catches it.
    p = urllib.parse.urlparse(base_url)
    if p.netloc.lower().endswith("pubs.acs.org"):
        mm = re.match(r'/doi/(?:abs/|full/|epdf/|pdf/)?(10\.\d+/.+)',
                      p.path, flags=re.I)
        if mm and "/doi/pdf/" not in p.path.lower():
            return ("https://pubs.acs.org/doi/pdf/" + mm.group(1)
                    + "?ref=article_openPDF")
    # Generic: a link mentioning pdf together with download/fulltext/render
    for mm in re.finditer(r'(?:href|src)\s*=\s*["\']([^"\']+)["\']',
                          html, flags=re.I):
        v = mm.group(1)
        if "pdf" in v.lower() and re.search(r'download|fulltext|direct|render',
                                            v, flags=re.I):
            return urllib.parse.urljoin(base_url, _unescape(v))
    return None


# A large family of publishers -- Taylor & Francis, Annual Reviews, and many
# society journals -- run on the Atypon/Literatum platform. Their article page
# is rendered in JavaScript, so the *static* HTML a scripted client receives
# carries no PDF link at all (find_embedded_pdf / find_pdf_nav_link come up
# empty). But every Atypon host serves the PDF from one stable, un-tokenised
# path -- /doi/pdf/<doi> -- the same endpoint the Taylor & Francis PUBLISHERS
# entry hard-codes. Recognising the platform from its page shell lets us
# construct that URL for the whole family, so an Atypon publisher works without
# its own registry entry. Detection markers are Atypon's page-builder classes
# ("pb-page", the "mainTemplate" root id) and its asset path ("/pb-assets/").
_ATYPON_MARKERS = ('pb-page', 'id="mainTemplate"', '/pb-assets/', 'literatum')


def platform_pdf_url(html, base_url):
    """A platform-templated PDF URL for a JS-rendered landing page whose PDF
    link is absent from the static HTML (currently Atypon/Literatum), else None.

    The DOI is recovered from the landing URL itself -- on these hosts the path
    embeds it (/doi/<doi> or /content/journals/<doi>) -- so no separate DOI
    argument is needed. Best-effort like the other finders: a wrong guess just
    fails the subsequent fetch and the caller falls through."""
    if not any(m in html for m in _ATYPON_MARKERS):
        return None
    p = urllib.parse.urlparse(base_url)
    m = re.search(r'(10\.\d{4,9}/[^?#\s]+)', urllib.parse.unquote(p.path))
    if not m or '/doi/pdf/' in p.path.lower():
        return None
    return "%s://%s/doi/pdf/%s?download=true" % (p.scheme, p.netloc, m.group(1))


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

    if _is_pdf(data):
        _write(dest, data)
        return ("pdf", dest)

    looks_html = ctype in ("text/html", "application/xhtml+xml") or b"<" in data[:200]
    if looks_html:
        html = data.decode("utf-8", "ignore")
        link = (find_embedded_pdf(html, final_url)
                or find_pdf_nav_link(html, final_url)
                or platform_pdf_url(html, final_url))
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
    return ("pdf", dest) if _is_pdf(data) else ("html", dest)


# Publishers fronted by a JS / Cloudflare bot wall, keyed on DOI registrant.
# 'landing' is the article page on the publisher's host (where the bot check
# clears); 'pdf' is the direct download endpoint a browser's 'Open PDF' button
# hits. Both are .format(doi=...) templates. To support a new publisher, add
# one entry here -- no other code changes.
PUBLISHERS = {
    "10.1021/": {  # American Chemical Society
        "landing": "https://pubs.acs.org/doi/{doi}",
        "pdf": "https://pubs.acs.org/doi/pdf/{doi}?ref=article_openPDF",
    },
    "10.1002/": {  # Wiley Online Library
        "landing": "https://onlinelibrary.wiley.com/doi/{doi}",
        "pdf": "https://onlinelibrary.wiley.com/doi/pdfdirect/{doi}?download=true",
    },
    "10.1016/": {  # Elsevier ScienceDirect -- interactive bot check (a checkbox
                   # headless Chrome cannot click): clear it once with --solve,
                   # then the session carries over. The PDF URL is tokenized per
                   # article, so it is discovered from the page's
                   # citation_pdf_url rather than templated (no 'pdf' key).
        "landing": "https://doi.org/{doi}",
    },
    "10.1080/": {  # Taylor & Francis (Atypon, like Wiley)
        "landing": "https://www.tandfonline.com/doi/full/{doi}",
        "pdf": "https://www.tandfonline.com/doi/pdf/{doi}?download=true",
    },
    "10.1007/": {  # Springer (articles, chapters and books)
        "landing": "https://doi.org/{doi}",
        "pdf": "https://link.springer.com/content/pdf/{doi}.pdf",
    },
    "10.1515/": {  # De Gruyter (often OA; PDF discovered or via Unpaywall)
        "landing": "https://doi.org/{doi}",
    },
    "10.3390/": {  # MDPI (open access; PDF via citation_pdf_url / Unpaywall)
        "landing": "https://doi.org/{doi}",
    },
}


def _publisher_url(doi, kind):
    """The 'landing' or 'pdf' URL for a known-publisher DOI, else None (also
    None when a publisher has no static 'pdf' template -- it is discovered from
    the page). A scripted client can only fetch 'pdf' from a session the
    publisher's bot check has already cleared (a cf_clearance cookie bound to
    the browser's TLS fingerprint); the headless-browser fallback does that,
    and the bare URL is also reported for a one-click manual save."""
    d = doi.lower()
    for prefix, urls in PUBLISHERS.items():
        if d.startswith(prefix):
            tmpl = urls.get(kind)
            return tmpl.format(doi=doi) if tmpl else None
    return None


def publisher_pdf_url(doi):
    return _publisher_url(doi, "pdf")


def publisher_landing_url(doi):
    return _publisher_url(doi, "landing")


# ---------------------------------------------------------------------------
# Headless-browser fallback for publishers behind a Cloudflare/JS bot wall
# (e.g. ACS). A scripted HTTP client is rejected even with a valid
# cf_clearance cookie because the cookie is bound to the browser's TLS
# fingerprint -- so the only way in is the real browser engine. We drive a
# headless Chrome: it solves the non-interactive JS challenge on the landing
# page itself, then a same-origin fetch() inside that page pulls the PDF with
# the browser's own fingerprint and cookies. No stored login is needed; this
# fetches only what the machine is already entitled to (open PDF / IP auth).
# ---------------------------------------------------------------------------
CHROME_BINS = ["google-chrome", "google-chrome-stable", "chromium",
               "chromium-browser", "chrome"]


def find_chrome():
    for name in CHROME_BINS:
        p = shutil.which(name)
        if p:
            return p
    return None


def _chrome_ua(binary):
    """A real desktop-Chrome UA matching the installed major version (the
    headless default UA says 'HeadlessChrome', which a bot check may flag)."""
    major = "148"
    try:
        out = subprocess.run([binary, "--version"], capture_output=True,
                             text=True, timeout=10).stdout
        m = re.search(r"\b(\d+)\.\d+\.\d+", out)
        if m:
            major = m.group(1)
    except Exception:
        pass
    return ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like "
            "Gecko) Chrome/%s.0.0.0 Safari/537.36" % major)


class _CDP:
    """A tiny Chrome DevTools Protocol client over a raw RFC6455 websocket
    (stdlib only -- no third-party deps)."""

    def __init__(self, ws_url, timeout=40):
        host = ws_url.split("/", 3)[2]
        h, port = host.split(":")
        path = "/" + ws_url.split("/", 3)[3]
        self.sock = socket.create_connection((h, int(port)), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(
            ("GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\n"
             "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
             "Sec-WebSocket-Version: 13\r\n\r\n" % (path, host, key)).encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += self.sock.recv(4096)
        self._id = 0

    def _send(self, obj):
        data = json.dumps(obj).encode()
        hdr = bytearray([0x81])
        n = len(data)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            hdr += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        hdr += mask
        self.sock.sendall(bytes(hdr) + bytes(b ^ mask[i % 4]
                                             for i, b in enumerate(data)))

    def _exact(self, n):
        b = b""
        while len(b) < n:
            c = self.sock.recv(n - len(b))
            if not c:
                raise ConnectionError("websocket closed")
            b += c
        return b

    def _recv(self):
        payload = b""
        while True:
            b0, b1 = self._exact(2)
            ln = b1 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._exact(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._exact(8))[0]
            payload += self._exact(ln)
            if b0 & 0x80:        # FIN
                return payload

    def call(self, method, params=None):
        self._id += 1
        mid = self._id
        self._send({"id": mid, "method": method, "params": params or {}})
        while True:
            msg = json.loads(self._recv())
            if msg.get("id") == mid:
                return msg

    def eval(self, expression, await_promise=False):
        """Evaluate JS in the page; return the result value as a string (or '')."""
        r = self.call("Runtime.evaluate",
                      {"expression": expression, "returnByValue": True,
                       "awaitPromise": await_promise})
        return r.get("result", {}).get("result", {}).get("value") or ""

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


# Files that carry a cleared session (cookies + the os_crypt key that decrypts
# them) from a persistent seed profile into a fresh working copy.
_SEED_FILES = ("Local State", "Default/Cookies", "Default/Cookies-wal",
               "Default/Network/Cookies", "Default/Network/Cookies-wal")


def _seed_profile(src, dst):
    """Copy a manually-cleared session from a persistent seed profile into the
    throwaway working profile, so an interactive bot check solved once (via
    --solve) carries into the headless fetch. Best-effort per file."""
    for sub in _SEED_FILES:
        s = os.path.join(src, sub)
        if os.path.exists(s):
            d = os.path.join(dst, sub)
            os.makedirs(os.path.dirname(d), exist_ok=True)
            try:
                shutil.copy2(s, d)
            except Exception:
                pass


def browser_fetch_pdf(landing_url, pdf_url, dest, chrome=None, verbose=True,
                      seed_profile=None, html_dest=None, print_pdf=False):
    """Save the article through a headless Chrome that first clears the bot
    check on `landing_url`. `pdf_url` may be None -- the PDF link is then
    discovered from the cleared page (citation_pdf_url meta, or a labelled
    'Download PDF' anchor). When no fetchable PDF exists: with `print_pdf`, the
    cleared page is rendered to a PDF (`dest`) via Chrome's own print, falling
    back to MHTML if that comes up empty; otherwise, when `html_dest` is given,
    the whole cleared page is saved there as a self-contained MHTML archive
    (text + figures), the only option for HTML-only or scanned-viewer articles
    (e.g. some ScienceDirect items). `seed_profile` is a persistent profile
    holding a session cleared by hand (--solve), copied in so an interactive
    checkbox carries over.

    Returns the saved file path (the PDF `dest`, or `html_dest` for an archive),
    or None. Best-effort: never raises."""
    chrome = chrome or find_chrome()
    if not chrome:
        if verbose:
            print("    browser fallback: no Chrome/Chromium found")
        return None
    profile = tempfile.mkdtemp(prefix="refdl-chrome-")
    if seed_profile and os.path.isdir(seed_profile):
        _seed_profile(seed_profile, profile)
    proc = None
    cdp = None
    base = [chrome, "--headless=new", "--disable-gpu", "--no-sandbox",
            "--no-first-run", "--no-default-browser-check",
            "--disable-dev-shm-usage", "--password-store=basic"]
    try:
        ua = _chrome_ua(chrome)
        # Warm-up pass: load the landing page with a virtual-time budget so the
        # non-interactive bot check runs to completion and its clearance cookie
        # is banked in the profile. The subsequent CDP run reuses that cleared
        # profile -- some publishers (Wiley) won't clear within a wall-clock
        # poll but do under virtual time. Best-effort; ignore its result.
        try:
            subprocess.run(
                base + ["--user-data-dir=" + profile, "--user-agent=" + ua,
                        "--virtual-time-budget=30000", "--dump-dom", landing_url],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90)
        except Exception:
            pass
        proc = subprocess.Popen(
            base + ["--user-data-dir=" + profile, "--user-agent=" + ua,
                    "--remote-debugging-port=0", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # Chrome writes the chosen port to DevToolsActivePort once it is up.
        port = None
        portfile = os.path.join(profile, "DevToolsActivePort")
        for _ in range(80):
            if proc.poll() is not None:
                break
            if os.path.exists(portfile):
                try:
                    port = int(open(portfile).read().splitlines()[0])
                    break
                except Exception:
                    pass
            time.sleep(0.25)
        if not port:
            if verbose:
                print("    browser fallback: Chrome did not start a debug port")
            return None
        tabs = json.load(urllib.request.urlopen(
            "http://127.0.0.1:%d/json" % port, timeout=10))
        page = next((t for t in tabs if t.get("type") == "page"), None)
        if not page:
            page = json.load(urllib.request.urlopen(
                "http://127.0.0.1:%d/json/new" % port, timeout=10))
        cdp = _CDP(page["webSocketDebuggerUrl"])
        cdp.call("Page.enable")
        cdp.call("Runtime.enable")
        cdp.call("Page.navigate", {"url": landing_url})
        # Wait until the bot-check interstitial is gone AND the DOM is parsed --
        # the title is set early in <head> while the page is still "loading", so
        # gate on readyState too or a later <meta> (citation_pdf_url) is missed.
        cleared = False
        for _ in range(40):
            time.sleep(0.75)
            title = cdp.eval("document.title")
            state = cdp.eval("document.readyState")
            if (title and "just a moment" not in title.lower()
                    and state in ("interactive", "complete")):
                cleared = True
                break
        if not cleared and verbose:
            print("    browser fallback: bot check did not clear; trying fetch anyway")
        # Resolve the PDF URL when no static template is known: the page's
        # citation_pdf_url meta (most publishers), else a labelled "Download
        # PDF"/"View PDF" anchor rendered in the page (e.g. ScienceDirect's
        # scanned-doc viewer).
        if not pdf_url:
            pdf_url = cdp.eval(
                "(()=>{const m=document.querySelector("
                "'meta[name=\"citation_pdf_url\"]');return m?m.content:'';})()")
        if not pdf_url:
            pdf_url = cdp.eval(
                "(()=>{for(const a of document.querySelectorAll('a[href]')){"
                "const t=((a.textContent||'')+' '+(a.getAttribute('aria-label')"
                "||'')).toLowerCase();"
                "if(/pdf/.test(t)&&/download|view/.test(t)&&/\\/pdf/i.test(a.href))"
                "return a.href;}return '';})()")
        if pdf_url and verbose:
            print("    browser fallback: PDF link %s" % pdf_url)

        if pdf_url:
            # Method 1: same-origin fetch() from inside the cleared page ->
            # base64 bytes. Fast and clean, but a strict Content-Security-Policy
            # (connect-src) on the article page can block it (e.g. Wiley).
            js = ("(async()=>{try{const r=await fetch(%r,{credentials:'include'});"
                  "if(!r.ok)return 'ERR:'+r.status;"
                  "const b=new Uint8Array(await r.arrayBuffer());"
                  "if(b.length>4&&!(b[0]==37&&b[1]==80))return 'NOTPDF';"  # %P
                  "let s='';for(let i=0;i<b.length;i++)s+=String.fromCharCode(b[i]);"
                  "return 'OK:'+btoa(s);}catch(e){return 'EXC:'+e;}})()") % pdf_url
            val = cdp.eval(js, await_promise=True)
            if val.startswith("OK:"):
                data = base64.b64decode(val[3:])
                if _is_pdf(data):
                    _write(dest, data)
                    return dest
            elif verbose:
                print("    browser fallback: fetch returned %s; trying download"
                      % (val[:40] or "nothing"))
            # Method 2: navigate to the PDF and capture the download. Downloads
            # are not subject to the page's CSP, so this works where fetch() is
            # blocked.
            dldir = os.path.join(profile, "dl")
            os.makedirs(dldir, exist_ok=True)
            cdp.call("Browser.setDownloadBehavior",
                     {"behavior": "allow", "downloadPath": dldir})
            cdp.call("Page.navigate", {"url": pdf_url})
            for _ in range(80):
                time.sleep(0.5)
                done = [f for f in os.listdir(dldir) if not f.endswith(".crdownload")]
                if done:
                    fp = os.path.join(dldir, done[0])
                    if os.path.getsize(fp) > 0:
                        data = open(fp, "rb").read()
                        if _is_pdf(data):
                            _write(dest, data)
                            return dest
                        break

        # No fetchable PDF (HTML-only chapter, scanned viewer, or a PDF endpoint
        # behind a second bot check). Save the whole cleared page as a
        # self-contained MHTML archive -- text + figures in one file, enough for
        # reading and citations.
        if cleared and (print_pdf or html_dest):
            # Methods above may have navigated away to the PDF endpoint; return
            # to the article and expand a "show all references" control first.
            cdp.call("Page.navigate", {"url": landing_url})
            for _ in range(40):
                time.sleep(0.75)
                if (cdp.eval("document.readyState") in ("interactive", "complete")
                        and "just a moment" not in cdp.eval("document.title").lower()):
                    break
            try:
                cdp.eval(
                    "(()=>{for(const e of document.querySelectorAll('button,a,span'))"
                    "{const t=(e.textContent||'').toLowerCase();"
                    "if(/all references|show references|view all ref/.test(t))"
                    "e.click();}window.scrollTo(0,document.body.scrollHeight);})()")
                time.sleep(2)
            except Exception:
                pass
            # --print-pdf: render the cleared page itself to a PDF with Chrome.
            # This is a *rendering* of the web page, not the publisher's typeset
            # article PDF -- good for an HTML-only chapter, weaker for a
            # scanned-image viewer that lazy-loads its pages (which is why MHTML
            # remains the fallback below when the print yields nothing usable).
            if print_pdf:
                try:
                    out = cdp.call("Page.printToPDF", {"printBackground": True})
                    b64 = (out.get("result") or {}).get("data")
                    if b64:
                        data = base64.b64decode(b64)
                        if _is_pdf(data):
                            _write(dest, data)
                            if verbose:
                                print("    browser fallback: printed page to PDF "
                                      "(no downloadable article PDF)")
                            return dest
                except Exception:
                    pass
            if html_dest:
                snap = cdp.call("Page.captureSnapshot", {"format": "mhtml"})
                data = (snap.get("result") or {}).get("data")
                if data:
                    _write(html_dest, data.encode("utf-8"))
                    if verbose:
                        print("    browser fallback: saved HTML archive (no PDF "
                              "available)")
                    return html_dest

        if verbose:
            print("    browser fallback: no PDF or HTML archive obtained")
        return None
    except Exception as e:
        if verbose:
            print("    browser fallback failed (%s)" % e)
        return None
    finally:
        if cdp:
            cdp.close()
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
        shutil.rmtree(profile, ignore_errors=True)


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


# ---------------------------------------------------------------------------
# Auto-naming from bibliographic metadata (Crossref).
# Output stem  YYYYabbrvNNN-author ; BibTeX key  PrefYY.
#   YYYY   year of publication
#   abbrv  lowercase journal/book shortform (initials of its significant words)
#   NNN    first page of a journal article (omitted for books)
#   author first-author surname, lowercase, '+etal' when there is more than one
#   Pref   3-letter surname prefixes (Dixon,Nijemeisland -> DixNij; 3+ authors
#          -> first prefix + initials of the rest, e.g. DixSMR), YY = year % 100
# Matches the existing refs/ corpus (e.g. 2023fes-zhao.pdf, DixPar20.pdf).
# ---------------------------------------------------------------------------
CROSSREF = "https://api.crossref.org/works/{doi}"
BIBTEX_XFORM = "https://api.crossref.org/works/{doi}/transform/application/x-bibtex"
# Words that don't belong in a title initialism.
_ABBR_STOP = {"of", "and", "the", "for", "in", "on", "a", "an", "to", "at",
              "de", "amp", "part", "its"}


def _surname_clean(s):
    return re.sub(r"[^a-z]", "", (s or "").lower())


def _file_author(fams):
    """First-author surname lowercased, with 'etal' appended when there is
    more than one author: ['Dixon','Nijemeisland'] -> 'dixonetal'."""
    if not fams:
        return ""
    return _surname_clean(fams[0]) + ("etal" if len(fams) > 1 else "")


def _citekey_authors(fams):
    """3-letter surname prefixes for one or two authors (Dixon,Nijemeisland ->
    'DixNij'); for three or more, the first author's prefix followed by the
    initials of the rest ('DixSMR'), mirroring the existing key style."""
    pre = lambda s: _surname_clean(s)[:3].capitalize()
    ini = lambda s: _surname_clean(s)[:1].upper()
    if not fams:
        return ""
    if len(fams) <= 2:
        return "".join(pre(f) for f in fams)
    return pre(fams[0]) + "".join(ini(f) for f in fams[1:])


def fetch_crossref(doi, email):
    """Crossref metadata (the `message` object) for a DOI, or {} on any error
    -- best-effort, like the rest of the script."""
    url = (CROSSREF.format(doi=urllib.parse.quote(doi))
           + "?mailto=" + urllib.parse.quote(email))
    try:
        with _get(url) as r:
            return json.load(r).get("message") or {}
    except Exception:
        return {}


def _title_abbrv(title):
    """Lowercase shortform of a journal/book title: initials of its
    significant words ('Ind. Eng. Chem. Res.' -> 'iecr'); a single-word title
    is truncated ('Nature' -> 'natur')."""
    import html
    words = [w for w in re.findall(r"[A-Za-z]+", html.unescape(title or ""))
             if w.lower() not in _ABBR_STOP]
    if not words:
        return ""
    if len(words) == 1:
        return words[0][:5].lower()
    return "".join(w[0] for w in words).lower()


def _first(meta, *keys):
    """First non-empty meta[key][0] across keys -- Crossref list fields like
    container-title are single-element lists. Returns None if none are set."""
    for k in keys:
        v = meta.get(k)
        if v and v[0]:
            return v[0]
    return None


def _pub_year(meta):
    for k in ("published", "published-print", "issued",
              "published-online", "created"):
        dp = (meta.get(k) or {}).get("date-parts") or [[None]]
        if dp[0] and dp[0][0]:
            return int(dp[0][0])
    return None


def autoname(meta):
    """Build (stem, citekey) = (YYYYabbrvNNN-author, PrefYY) from Crossref
    metadata, or (None, None) when the essentials (year, author, title) are
    missing so the caller can fall back to a plain stem."""
    year = _pub_year(meta)
    people = meta.get("author") or meta.get("editor") or []
    fams = [p["family"] for p in people if p.get("family")]
    if not (year and fams):
        return None, None
    typ = (meta.get("type") or "").lower()
    is_book = any(t in typ for t in ("book", "monograph", "reference"))
    if is_book:
        title = _first(meta, "container-title", "title")
        nnn = ""
    else:
        title = _first(meta, "short-container-title", "container-title")
        nnn = (re.sub(r"\D", "", (meta.get("page") or "").split("-")[0])
               or re.sub(r"\D", "", meta.get("article-number") or ""))
    abbrv = _title_abbrv(title)
    if not abbrv:
        return None, None
    stem = safe_stem("%d%s%s-%s" % (year, abbrv, nnn, _file_author(fams)))
    return stem, "%s%02d" % (_citekey_authors(fams), year % 100)


def fetch_bibtex(doi, citekey):
    """A BibTeX entry for the DOI from Crossref, re-keyed to `citekey`; None on
    error."""
    url = BIBTEX_XFORM.format(doi=urllib.parse.quote(doi))
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": USER_AGENT,
                          "Accept": "application/x-bibtex"})
        with _OPENER.open(req, timeout=TIMEOUT) as r:
            bib = r.read().decode("utf-8", "ignore").strip()
    except Exception:
        return None
    if citekey and bib:
        bib = re.sub(r"(@\w+\s*\{)[^,]+,", r"\1" + citekey + ",", bib, count=1)
    return bib or None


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
        # split on whitespace; a trailing token (no scheme, no '/') is the stem.
        # When absent, stem stays None -> the main loop auto-names it from
        # bibliographic metadata (or a path-derived fallback).
        toks = entry.split()
        src = toks[0]
        stem = toks[1] if len(toks) > 1 else None
        kind, value = classify(src)
        items.append((kind, value, stem))
    return items


def solve_session(args):
    """Open a visible browser on a publisher page so the user can clear an
    interactive bot check by hand; the session is saved to --profile and the
    browser flushes its cookies on close. Returns a process exit code."""
    if not args.profile:
        print("--solve requires --profile DIR (where the session is saved)")
        return 2
    chrome = find_chrome()
    if not chrome:
        print("--solve needs Chrome/Chromium installed")
        return 2
    tok = args.solve
    url = tok if is_url(tok) else (publisher_landing_url(normalize_doi(tok))
                                   or "https://doi.org/" + normalize_doi(tok))
    os.makedirs(args.profile, exist_ok=True)
    ua = _chrome_ua(chrome)
    print("Opening a browser. Solve the 'I am not a robot' check, wait for the\n"
          "article page to load, then CLOSE the window to save the session.\n"
          "  %s" % url)
    # Same profile + UA + cookie store the headless fetch will reuse; headed
    # (no --headless) so the checkbox is clickable. Blocks until the user
    # closes the window, which flushes cookies to the profile.
    subprocess.run([chrome, "--new-window", "--no-first-run",
                    "--no-default-browser-check", "--password-store=basic",
                    "--user-data-dir=" + args.profile, "--user-agent=" + ua, url])
    print("Session saved to %s. Now run with --profile %s (within ~30 min, "
          "before the clearance expires)." % (args.profile, args.profile))
    return 0


def main():
    ap = argparse.ArgumentParser(
        description="Download reference PDFs from DOIs (Unpaywall OA) and/or URLs.")
    ap.add_argument("sources", nargs="*", help="DOIs and/or URLs")
    ap.add_argument("-f", "--file",
                    help="file with one DOI/URL (optionally 'SRC stem') per line")
    ap.add_argument("-o", "--outdir", default="refs",
                    help="output directory (default: ./refs, under the current "
                         "working directory)")
    ap.add_argument("-e", "--email",
                    default=os.environ.get("UNPAYWALL_EMAIL", "p.sunthar@iitb.ac.in"),
                    help="contact email required by the Unpaywall API")
    ap.add_argument("--delay", type=float, default=1.0,
                    help="seconds to wait between requests (be polite)")
    ap.add_argument("--browser", dest="browser", action="store_true", default=None,
                    help="for publishers behind a JS/Cloudflare bot wall (ACS), "
                         "fall back to a headless Chrome that clears the check and "
                         "fetches the PDF (default: on when Chrome is installed)")
    ap.add_argument("--no-browser", dest="browser", action="store_false",
                    help="never use the headless-browser fallback")
    ap.add_argument("--print-pdf", dest="print_pdf", action="store_true",
                    help="when a publisher offers no downloadable PDF, render the "
                         "cleared page to a PDF with headless Chrome instead of "
                         "saving an MHTML archive (a rendering of the page, not "
                         "the typeset article PDF; needs the browser level)")
    ap.add_argument("--bib", metavar="FILE", nargs="?", const="",
                    help="append a BibTeX entry (re-keyed ABCNN) for each saved "
                         "DOI to FILE; with no FILE given, defaults to "
                         "<outdir>/references.bib")
    ap.add_argument("--profile", metavar="DIR",
                    help="persistent Chrome profile holding a bot-check session "
                         "cleared with --solve; reused for the browser fallback "
                         "(needed for publishers with an interactive checkbox, "
                         "e.g. ScienceDirect)")
    ap.add_argument("--solve", metavar="DOI_OR_URL",
                    help="open a VISIBLE browser on this DOI/URL so you can click "
                         "the 'I am not a robot' check, then CLOSE it; the cleared "
                         "session is saved to --profile for subsequent runs")
    args = ap.parse_args()

    if args.solve:
        return solve_session(args)

    # Default the browser fallback on iff a Chrome/Chromium is available.
    use_browser = find_chrome() is not None if args.browser is None else args.browser

    # `--bib` with no path -> default to <outdir>/references.bib.
    if args.bib == "":
        args.bib = os.path.join(args.outdir, "references.bib")

    items = parse_inputs(args.sources, args.file)
    if not items:
        ap.error("no sources given (pass DOIs/URLs as arguments or via -f FILE)")
    os.makedirs(args.outdir, exist_ok=True)

    got, manual, failed = [], [], []
    for i, (kind, value, stem) in enumerate(items):
        if i:
            time.sleep(args.delay)
        # Resolve an auto name when no explicit stem was given, and grab a
        # citekey for --bib. DOIs use Crossref metadata; a URL or a metadata
        # miss falls back to a path/DOI-derived stem.
        citekey = None
        if stem is None or args.bib:
            meta = fetch_crossref(value, args.email) if kind == "doi" else {}
            auto_stem, citekey = autoname(meta)
            if stem is None:
                stem = auto_stem or (safe_stem(value) if kind == "doi"
                                     else url_stem(value))
        dest = os.path.join(args.outdir, stem + ".pdf")
        print(f"[{i + 1}/{len(items)}] {kind}: {value}  -> {stem}.pdf"
              + (f"   [{citekey}]" if citekey else ""))
        if os.path.exists(dest):
            print(f"    already present: {dest}")
            got.append(value)
            continue
        try:
            if kind == "doi":
                pdf_url, landing = find_oa_pdf(value, args.email)
                pub_pdf = publisher_pdf_url(value)
                status, path = ("html", None)
                # 1) Try the Unpaywall open-access PDF, if any.
                if pdf_url:
                    try:
                        status, path = save_from_url(pdf_url, dest)
                    except Exception as e:
                        print(f"    OA PDF url failed ({e})")
                # 1b) Try a known publisher's direct 'Open PDF' endpoint (ACS,
                #     ...). Best effort: succeeds only from a browser-cleared
                #     session, but otherwise yields the exact URL to save below.
                if status != "pdf" and pub_pdf:
                    print(f"    trying publisher PDF: {pub_pdf}")
                    try:
                        status, path = save_from_url(
                            pub_pdf, dest, referer="https://doi.org/" + value)
                    except Exception as e:
                        print(f"    publisher PDF url failed ({e})")
                # 2) Fall back to resolving the DOI through the publisher page
                #    and digging the PDF out of it (doi.org -> abstract ->
                #    stamp.jsp -> getPDF iframe). Works for IEEE on an
                #    IP-authenticated network; best-effort elsewhere. Skipped for
                #    known bot-walled publishers -- their doi.org page is just a
                #    challenge (a useless wrapper); the browser fallback (3) owns
                #    them.
                pub_landing = publisher_landing_url(value)
                if status != "pdf" and not pub_landing:
                    print(f"    trying publisher page: {landing}")
                    try:
                        status, path = save_from_url("https://doi.org/" + value, dest,
                                                     referer="https://doi.org/")
                    except Exception as e:
                        print(f"    publisher fetch failed ({e})")
                        status, path = ("html", landing)
                # 3) Headless-browser fallback for a known JS/Cloudflare-walled
                #    publisher: clears the bot check (reusing a --solve session
                #    when given), then fetches the PDF with the browser's own TLS
                #    fingerprint -- the one path a scripted client cannot take.
                if status != "pdf" and use_browser and pub_landing:
                    print(f"    trying headless browser: {pub_landing}")
                    # Prefer a publisher template, else the Unpaywall OA PDF
                    # (refetched in-browser to get past a cookie/bot wall), else
                    # discover it from the page.
                    saved = browser_fetch_pdf(pub_landing, pub_pdf or pdf_url, dest,
                                              seed_profile=args.profile,
                                              print_pdf=args.print_pdf,
                                              html_dest=dest[:-4] + ".mhtml")
                    if saved:
                        status, path = ("pdf", saved)
                if status != "pdf":
                    # report the most actionable URL: a publisher's direct
                    # 'Open PDF' link if known, else the doi.org landing.
                    path = pub_pdf or landing
            else:
                status, path = save_from_url(value, dest, referer=value)
        except Exception as e:
            print(f"    failed: {e}")
            failed.append(value)
            continue

        if status == "pdf":
            note = " (HTML archive -- no PDF available)" \
                if str(path).endswith(".mhtml") else ""
            print(f"    saved: {path}{note}")
            got.append(value)
            if args.bib and kind == "doi":
                bib = fetch_bibtex(value, citekey)
                if bib:
                    with open(args.bib, "a") as bf:
                        bf.write(bib.rstrip() + "\n\n")
                    print(f"    bib: appended {citekey or '(crossref key)'} "
                          f"to {args.bib}")
                else:
                    print("    bib: no BibTeX from Crossref")
        else:
            if path and path.startswith("http"):
                # No file saved; `path` is the best URL to fetch by hand.
                print(f"    could not fetch a PDF automatically.")
                print(f"    open in a browser already signed in / past the")
                print(f"    publisher's bot check, then save: {path}")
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
