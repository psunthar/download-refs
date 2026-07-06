#!/usr/bin/env python3
"""Live smoke test: one real DOI per publisher type, each actually downloaded.

This is the counterpart to `test_download_refs.py`. That suite is OFFLINE and
deterministic -- it mocks the network to check the code's *logic*. This one is
LIVE: it runs the script end to end against a real DOI from each publisher and
asserts a real PDF comes back. It therefore answers a different question --
"do the live publisher endpoints still behave?" -- and needs the same
connectivity and entitlement the tool itself relies on.

Every DOI below is taken from the packed-bed reference list
(`.../cfd/cfm/refs-fetch.txt`) and was downloaded successfully by this script.
A failure here means that publisher's path has regressed in the real world
(endpoint moved, bot wall changed, entitlement lost) -- not that the code is
wrong; that is what the offline suite is for.

Requirements (a failure without these is expected, not a regression):
  - a network connection, on the entitled network/VPN for the paywalled
    publishers (IP auth) -- open-access DOIs (MDPI, some others) aside;
  - Chrome/Chromium for the browser-walled publishers (ACS, Wiley);
  - for Elsevier ScienceDirect's *interactive* check, a pre-cleared profile:
        python3 download-refs.py --profile ~/.cache/refdl --solve 10.1016/j.cej.2010.10.053
    then run this with SMOKE_PROFILE pointing at it.

Because the filename does not match unittest's default `test*.py` discovery
pattern, this never runs as part of `python3 -m unittest`; you invoke it
deliberately.

Run:  python3 smoke_test.py                       # every publisher
      python3 smoke_test.py -v
      python3 -m unittest smoke_test -v
      # just one publisher:
      python3 -m unittest smoke_test.SmokeTest.test_04_annual_reviews_10_1146
      # include ScienceDirect (needs a cleared session):
      SMOKE_PROFILE=~/.cache/refdl python3 smoke_test.py
"""

import importlib.util
import os
import re
import subprocess
import tempfile
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPT = os.path.join(_HERE, "download-refs.py")

# Load the (hyphen-named) module so the print-PDF capability test can call
# browser_fetch_pdf directly.
_SPEC = importlib.util.spec_from_file_location("download_refs", _SCRIPT)
_DR = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_DR)

# One representative DOI per publisher type. All are from refs-fetch.txt and all
# have been downloaded by this script. (label, DOI, note-on-how-it-is-fetched.)
CASES = [
    ("ACS (10.1021)",             "10.1021/ie001035a",
     "Cloudflare bot wall -> needs Chrome (browser rung)"),
    ("Wiley (10.1002)",           "10.1002/aic.10089",
     "bot wall + page CSP -> needs Chrome (browser rung, navigate+capture)"),
    ("Elsevier (10.1016)",        "10.1016/j.cej.2010.10.053",
     "interactive check -> needs SMOKE_PROFILE from a prior --solve"),
    ("De Gruyter (10.1515)",      "10.1515/revce-2017-0059",
     "open access / discovered PDF"),
    ("Annual Reviews (10.1146)",  "10.1146/annurev-chembioeng-092319-075328",
     "Atypon platform -> generic /doi/pdf direct rung, no browser"),
    ("Springer (10.1007)",        "10.1007/s11012-024-01764-8",
     "templated content/pdf endpoint (direct rung)"),
    ("Taylor & Francis (10.1080)", "10.1080/10407789608913819",
     "Atypon platform -> templated /doi/pdf (direct rung)"),
    ("MDPI (10.3390)",            "10.3390/ma15113754",
     "open access; PDF endpoint served via the browser rung"),
]

# Generous per-DOI ceiling: the browser rung can spend ~30-60 s clearing a
# challenge and fetching.
_TIMEOUT = 300


class SmokeTest(unittest.TestCase):
    """One test method per publisher (generated below) so a single publisher can
    be run in isolation, e.g.
        python3 -m unittest smoke_test.SmokeTest.test_07_mdpi_10_3390
    """

    def _download_and_check(self, label, doi):
        profile = os.environ.get("SMOKE_PROFILE")
        with tempfile.TemporaryDirectory() as out:
            cmd = ["python3", _SCRIPT, "-o", out]
            if profile:
                cmd += ["--profile", profile]
            cmd.append(doi)
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=_TIMEOUT)
            pdfs = [f for f in os.listdir(out) if f.endswith(".pdf")]
            tail = "\n    ".join((proc.stdout or "").strip().splitlines()[-8:])
            self.assertTrue(
                pdfs, "%s: no PDF downloaded for %s\n    %s" % (label, doi, tail))
            with open(os.path.join(out, pdfs[0]), "rb") as f:
                head = f.read(5)
            self.assertTrue(
                head.startswith(b"%PDF"),
                "%s: %s is not a PDF (starts %r)" % (label, pdfs[0], head))


def _slug(label):
    return re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")


def _make_test(label, doi):
    def test(self):
        self._download_and_check(label, doi)
    test.__doc__ = "%s  ->  %s" % (label, doi)
    return test


for _i, (_label, _doi, _note) in enumerate(CASES):
    setattr(SmokeTest, "test_%02d_%s" % (_i, _slug(_label)),
            _make_test(_label, _doi))


class PrintPdfTest(unittest.TestCase):
    """`--print-pdf` renders a cleared page to a PDF via Chrome when no
    downloadable article PDF exists. This check is hermetic -- it drives
    browser_fetch_pdf against a local file, no network -- but needs Chrome, so it
    lives with the smoke tests rather than the offline suite."""

    @unittest.skipUnless(_DR.find_chrome(), "needs Chrome/Chromium")
    def test_print_local_page_to_pdf(self):
        with tempfile.TemporaryDirectory() as d:
            page = os.path.join(d, "chapter.html")
            with open(page, "w") as f:
                f.write("<html><head><title>Chapter 7</title></head><body>"
                        "<h1>An HTML-only chapter</h1><p>Body text.</p></body></html>")
            dest = os.path.join(d, "chapter.pdf")
            res = _DR.browser_fetch_pdf(
                "file://" + page, None, dest, print_pdf=True, verbose=False,
                html_dest=os.path.join(d, "chapter.mhtml"))
            self.assertEqual(res, dest, "print-pdf did not produce the PDF")
            with open(dest, "rb") as f:
                self.assertTrue(f.read(5).startswith(b"%PDF"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
