#!/usr/bin/env python3
"""Characterisation / regression tests for download-refs.py.

Purpose: pin down the behaviour of *every rung of the fetch ladder and every
publisher type it already handles*, so that any later change to the code can be
run against the journals that used to work. A failure here means a previously
supported publisher (or the naming of an old reference) has regressed.

The suite is stdlib-only (`unittest`) -- no new dependency, matching the
project's stdlib-only rule -- and OFFLINE: the single network primitive `_get`
is replaced by a router returning canned publisher responses, so the whole
ladder is exercised deterministically without a live publisher. One opt-in
live test (DOWNLOAD_REFS_NET=1) reproduces a real download end to end.

Coverage map (ladder rung -> test class):
  input parsing (DOI/URL/stem)            -> InputClassificationTests
  Level 1  Unpaywall OA JSON              -> OaPdfParsingTests
  Level 1b known-publisher PDF template   -> RegistryContractTests
  Level 2  landing-page PDF discovery     -> EmbeddedPdfFinderTests, NavLinkFinderTests
           generic Atypon/Literatum path  -> PlatformPdfUrlTests
  the ladder wired together (levels 1-2)  -> SaveFromUrlLadderTests
  main() level ordering / fall-through    -> MainLadderOrderingTests
  auto-naming of the existing corpus      -> NamingTests
  live end-to-end (opt-in)                -> LiveAnnualReviewsIntegrationTest

Run:  python3 -m unittest test_download_refs -v
      DOWNLOAD_REFS_NET=1 python3 -m unittest test_download_refs -v   # + live
"""

import contextlib
import importlib.util
import io
import os
import tempfile
import unittest
from unittest import mock

# The module filename has a hyphen, so it cannot be `import`ed by name; load it
# by path under a legal identifier.
_HERE = os.path.dirname(os.path.abspath(__file__))
_SPEC = importlib.util.spec_from_file_location(
    "download_refs", os.path.join(_HERE, "download-refs.py"))
dr = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(dr)


# --- fixtures --------------------------------------------------------------

FAKE_PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n%%EOF\n"

# An Atypon/Literatum article shell: page-builder markers present, but NO PDF
# link anywhere in the static markup (it is injected by JavaScript).
ATYPON_HTML = (
    '<!DOCTYPE html>\n'
    '<html class="no-js pb-page" id="mainTemplate" lang="en">\n'
    '<head><link rel="stylesheet" href="/pb-assets/css/app.css"></head>\n'
    '<body><div class="article">no pdf link here, rendered by JS</div></body>\n'
    '</html>'
)
PLAIN_HTML = (
    '<!DOCTYPE html><html><head><title>Abstract</title></head>'
    '<body><p>Some abstract text, no PDF anywhere.</p></body></html>'
)
ATYPON_WITH_IFRAME = (
    '<html class="pb-page" id="mainTemplate">'
    '<iframe src="https://host.example/reader/embedded.pdf"></iframe></html>'
)


class _Resp:
    """Minimal stand-in for the urllib response the fetch helpers consume:
    a context manager exposing read(), geturl() and headers.get_content_type()."""

    def __init__(self, data, ctype, url):
        self._data, self._url = data, url
        self.headers = mock.Mock()
        self.headers.get_content_type.return_value = ctype

    def read(self):
        return self._data

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def make_router(routes, calls=None):
    """Build a fake `_get(url, referer=None)`.

    `routes` maps a substring -> (data, ctype) or (data, ctype, final_url). The
    first substring found in the requested URL wins. `final_url` overrides
    geturl() to model a redirect (e.g. doi.org -> publisher); by default geturl
    echoes the requested URL. Requested URLs are appended to `calls` so tests
    can assert *which* endpoint was hit and in what order."""
    def _fake_get(url, referer=None):
        if calls is not None:
            calls.append(url)
        for needle, spec in routes.items():
            if needle in url:
                data, ctype = spec[0], spec[1]
                final = spec[2] if len(spec) > 2 else url
                return _Resp(data, ctype, final)
        raise AssertionError("no canned route for URL: %s" % url)
    return _fake_get


# --- input parsing ---------------------------------------------------------

class InputClassificationTests(unittest.TestCase):

    def test_bare_doi_classified_as_doi(self):
        self.assertEqual(dr.classify("10.1021/ie001035a"),
                         ("doi", "10.1021/ie001035a"))

    def test_doi_url_normalised_to_doi(self):
        self.assertEqual(dr.classify("https://doi.org/10.1021/ie001035a"),
                         ("doi", "10.1021/ie001035a"))
        self.assertEqual(dr.classify("https://dx.doi.org/10.1/x"),
                         ("doi", "10.1/x"))

    def test_doi_prefix_stripped(self):
        self.assertEqual(dr.normalize_doi("doi:10.1021/x"), "10.1021/x")

    def test_plain_url_classified_as_url(self):
        self.assertEqual(dr.classify("https://example.org/a.pdf"),
                         ("url", "https://example.org/a.pdf"))

    def test_is_source_vs_stem(self):
        self.assertTrue(dr.is_source("10.1021/x"))
        self.assertTrue(dr.is_source("https://x/y"))
        self.assertFalse(dr.is_source("wang2016"))  # a bare stem, not a source

    def test_regroup_attaches_stem_to_preceding_source(self):
        # 'DOI stem' -> one entry; 'DOI DOI' -> two entries.
        self.assertEqual(dr.regroup_cli(["10.1/x", "myname"]), ["10.1/x myname"])
        self.assertEqual(dr.regroup_cli(["10.1/x", "10.2/y"]),
                         ["10.1/x", "10.2/y"])

    def test_safe_stem_sanitises(self):
        self.assertEqual(dr.safe_stem("10.1021/ie 001?a"), "10.1021_ie_001_a")
        self.assertEqual(dr.safe_stem("///"), "ref")  # never empty


# --- Level 1b: the known-publisher registry contract -----------------------

class RegistryContractTests(unittest.TestCase):
    """Locks the templated URLs for every publisher in PUBLISHERS. If a change
    alters one of these strings, an existing publisher's direct download breaks
    -- this is the tripwire."""

    LANDING = {
        "10.1021/ie001035a": "https://pubs.acs.org/doi/10.1021/ie001035a",
        "10.1002/aic.12345": "https://onlinelibrary.wiley.com/doi/10.1002/aic.12345",
        "10.1016/j.ces.2020.01": "https://doi.org/10.1016/j.ces.2020.01",
        "10.1080/00986445.2020.1": "https://www.tandfonline.com/doi/full/10.1080/00986445.2020.1",
        "10.1007/s11242-020-01": "https://doi.org/10.1007/s11242-020-01",
        "10.1515/ijcre-2020": "https://doi.org/10.1515/ijcre-2020",
        "10.3390/ma15113754": "https://doi.org/10.3390/ma15113754",
    }
    PDF = {
        "10.1021/ie001035a": "https://pubs.acs.org/doi/pdf/10.1021/ie001035a?ref=article_openPDF",
        "10.1002/aic.12345": "https://onlinelibrary.wiley.com/doi/pdfdirect/10.1002/aic.12345?download=true",
        "10.1016/j.ces.2020.01": None,   # Elsevier: per-article token, discovered
        "10.1080/00986445.2020.1": "https://www.tandfonline.com/doi/pdf/10.1080/00986445.2020.1?download=true",
        "10.1007/s11242-020-01": "https://link.springer.com/content/pdf/10.1007/s11242-020-01.pdf",
        "10.1515/ijcre-2020": None,      # De Gruyter: OA / discovered
        "10.3390/ma15113754": None,      # MDPI: OA / discovered
    }

    def test_landing_urls(self):
        for doi, expected in self.LANDING.items():
            self.assertEqual(dr.publisher_landing_url(doi), expected, doi)

    def test_pdf_urls(self):
        for doi, expected in self.PDF.items():
            self.assertEqual(dr.publisher_pdf_url(doi), expected, doi)

    def test_unknown_publisher_returns_none(self):
        self.assertIsNone(dr.publisher_landing_url("10.9999/unknown"))
        self.assertIsNone(dr.publisher_pdf_url("10.9999/unknown"))

    def test_every_registry_entry_has_a_landing(self):
        # The documented invariant: 'landing' is required, 'pdf' optional.
        for prefix, urls in dr.PUBLISHERS.items():
            self.assertIn("landing", urls, prefix)
            self.assertTrue(prefix.startswith("10.") and prefix.endswith("/"),
                            "registry key must be a DOI prefix: %r" % prefix)


# --- Level 1: Unpaywall OA JSON parsing ------------------------------------

class OaPdfParsingTests(unittest.TestCase):

    def _run(self, payload):
        import json
        blob = json.dumps(payload).encode()
        with mock.patch.object(
                dr, "_get",
                lambda url, referer=None: _Resp(blob, "application/json", url)):
            return dr.find_oa_pdf("10.3390/ma15113754", "e@x.org")

    def test_best_location_url_for_pdf(self):
        pdf, landing = self._run({
            "doi_url": "https://doi.org/10.3390/ma15113754",
            "best_oa_location": {"url_for_pdf": "https://mdpi.com/x/pdf"},
        })
        self.assertEqual(pdf, "https://mdpi.com/x/pdf")
        self.assertEqual(landing, "https://doi.org/10.3390/ma15113754")

    def test_url_ending_in_pdf_used_when_no_url_for_pdf(self):
        pdf, _ = self._run({"best_oa_location": {"url": "https://x/paper.PDF"}})
        self.assertEqual(pdf, "https://x/paper.PDF")

    def test_falls_through_to_oa_locations_list(self):
        pdf, _ = self._run({
            "best_oa_location": {"url": "https://x/landing.html"},   # not a pdf
            "oa_locations": [{"url_for_pdf": "https://x/second/pdf"}],
        })
        self.assertEqual(pdf, "https://x/second/pdf")

    def test_no_oa_copy_returns_none(self):
        pdf, landing = self._run({"best_oa_location": None, "oa_locations": []})
        self.assertIsNone(pdf)
        self.assertTrue(landing.startswith("https://doi.org/"))

    def test_lookup_error_is_swallowed(self):
        def boom(url, referer=None):
            raise OSError("404")
        with mock.patch.object(dr, "_get", boom):
            pdf, landing = dr.find_oa_pdf("10.3390/ma15113754", "e@x.org")
        self.assertIsNone(pdf)
        self.assertEqual(landing, "https://doi.org/10.3390/ma15113754")


# --- Level 2: PDF discovery from a landing page ----------------------------

class EmbeddedPdfFinderTests(unittest.TestCase):

    def test_iframe_pdf(self):
        html = '<iframe src="/viewer/file.pdf"></iframe>'
        self.assertEqual(dr.find_embedded_pdf(html, "https://e.org/a"),
                         "https://e.org/viewer/file.pdf")

    def test_ieee_getpdf_iframe_without_pdf_suffix(self):
        # IEEE serves a PDF from getPDF.jsp with no .pdf suffix; the iframe
        # branch keys on 'pdf' appearing in the src.
        html = '<iframe src="/ielx/getPDF.jsp?arnumber=1"></iframe>'
        got = dr.find_embedded_pdf(html, "https://ieeexplore.ieee.org/stamp")
        self.assertIn("getPDF.jsp", got)

    def test_object_data_pdf(self):
        html = '<object data="files/doc.pdf"></object>'
        self.assertEqual(dr.find_embedded_pdf(html, "https://e.org/a/"),
                         "https://e.org/a/files/doc.pdf")

    def test_bare_pdf_url_in_script(self):
        html = 'var u = "https://cdn.example/a/b.pdf?v=1"; render(u);'
        self.assertEqual(dr.find_embedded_pdf(html, "https://e.org/a"),
                         "https://cdn.example/a/b.pdf?v=1")

    def test_no_pdf_returns_none(self):
        self.assertIsNone(dr.find_embedded_pdf("<p>no pdf here</p>",
                                               "https://e.org/a"))


class NavLinkFinderTests(unittest.TestCase):

    def test_ieee_stamp_link_in_page(self):
        html = '<a href="/stamp/stamp.jsp?tp=&arnumber=456">PDF</a>'
        got = dr.find_pdf_nav_link(
            html, "https://ieeexplore.ieee.org/abstract/document/456")
        self.assertEqual(
            got, "https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber=456")

    def test_ieee_document_url_constructs_stamp(self):
        got = dr.find_pdf_nav_link(
            "", "https://ieeexplore.ieee.org/document/123/")
        self.assertEqual(
            got, "https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber=123")

    def test_acs_open_pdf_button_constructed_from_landing(self):
        got = dr.find_pdf_nav_link(
            "<html>acs</html>", "https://pubs.acs.org/doi/abs/10.1021/ie001035a")
        self.assertEqual(
            got,
            "https://pubs.acs.org/doi/pdf/10.1021/ie001035a?ref=article_openPDF")

    def test_generic_download_link(self):
        html = '<a href="/deliver/render/12345.pdf">Full Text PDF</a>'
        self.assertEqual(dr.find_pdf_nav_link(html, "https://society.org/art/1"),
                         "https://society.org/deliver/render/12345.pdf")

    def test_no_nav_link_returns_none(self):
        self.assertIsNone(dr.find_pdf_nav_link("<p>abstract only</p>",
                                               "https://society.org/art/1"))


class PlatformPdfUrlTests(unittest.TestCase):
    """The generic Atypon/Literatum path -- a whole family of publishers with no
    per-registry entry."""

    def test_atypon_content_journals_path(self):
        url = ("https://www.annualreviews.org/content/journals/"
               "10.1146/annurev.matsci.33.011403.113718")
        self.assertEqual(
            dr.platform_pdf_url(ATYPON_HTML, url),
            "https://www.annualreviews.org/doi/pdf/"
            "10.1146/annurev.matsci.33.011403.113718?download=true")

    def test_atypon_doi_path(self):
        url = "https://www.tandfonline.com/doi/full/10.1080/12345.2020.1"
        self.assertEqual(
            dr.platform_pdf_url(ATYPON_HTML, url),
            "https://www.tandfonline.com/doi/pdf/10.1080/12345.2020.1"
            "?download=true")

    def test_host_and_scheme_preserved(self):
        got = dr.platform_pdf_url(
            ATYPON_HTML, "http://society.example/content/journals/10.9999/abc.def")
        self.assertTrue(got.startswith("http://society.example/doi/pdf/"))

    def test_non_atypon_returns_none(self):
        self.assertIsNone(
            dr.platform_pdf_url(PLAIN_HTML, "https://www.mdpi.com/1996-1944/15/11/3754"))

    def test_already_on_pdf_path_returns_none(self):
        self.assertIsNone(dr.platform_pdf_url(
            ATYPON_HTML, "https://www.annualreviews.org/doi/pdf/10.1146/annurev.x"))

    def test_atypon_markers_but_no_doi_in_path_returns_none(self):
        self.assertIsNone(dr.platform_pdf_url(
            ATYPON_HTML, "https://www.annualreviews.org/journals/materials-research"))

    def test_each_marker_triggers_detection(self):
        url = "https://h.example/doi/10.1000/x"
        for marker in ("pb-page", 'id="mainTemplate"', "/pb-assets/", "literatum"):
            self.assertIsNotNone(
                dr.platform_pdf_url("<html>%s</html>" % marker, url),
                "marker %r should trigger detection" % marker)


# --- the ladder wired together (save_from_url, levels 1-2) -----------------

class SaveFromUrlLadderTests(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.mkdtemp()
        self.dest = os.path.join(self._tmp, "out.pdf")

    def tearDown(self):
        import shutil
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _save(self, url, routes):
        calls = []
        with mock.patch.object(dr, "_get", make_router(routes, calls)):
            status, path = dr.save_from_url(url, self.dest)
        return status, path, calls

    def test_direct_pdf_response_is_saved(self):
        status, path, _ = self._save(
            "https://oa.example/article.pdf",
            {"article.pdf": (FAKE_PDF, "application/pdf")})
        self.assertEqual(status, "pdf")
        with open(path, "rb") as f:
            self.assertTrue(f.read().startswith(b"%PDF"))

    def test_atypon_landing_downloads_via_constructed_pdf_url(self):
        landing = ("https://www.annualreviews.org/content/journals/"
                   "10.1146/annurev.matsci.33.011403.113718")
        status, path, calls = self._save(landing, {
            "/content/journals/": (ATYPON_HTML.encode(), "text/html"),
            "/doi/pdf/": (FAKE_PDF, "application/pdf"),
        })
        self.assertEqual(status, "pdf")
        self.assertTrue(any("/doi/pdf/" in u for u in calls), calls)

    def test_ieee_viewer_chain_doi_to_stamp_to_getpdf(self):
        # doi.org -> abstract (stamp link) -> stamp.jsp (getPDF iframe) -> PDF.
        abstract = ('<a href="https://ieeexplore.ieee.org/stamp/stamp.jsp'
                    '?tp=&arnumber=123">PDF</a>')
        viewer = ('<iframe src="https://ieeexplore.ieee.org/ielx/'
                  'getPDF.jsp?arnumber=123"></iframe>')
        status, path, calls = self._save("https://doi.org/10.1109/x.123", {
            "doi.org": (abstract.encode(), "text/html"),
            "stamp.jsp": (viewer.encode(), "text/html"),
            "getPDF": (FAKE_PDF, "application/pdf"),
        })
        self.assertEqual(status, "pdf")
        self.assertTrue(any("getPDF" in u for u in calls), calls)

    def test_acs_landing_to_open_pdf_button(self):
        status, path, calls = self._save(
            "https://pubs.acs.org/doi/abs/10.1021/ie001035a", {
                "/doi/abs/": (PLAIN_HTML.encode(), "text/html"),
                "/doi/pdf/": (FAKE_PDF, "application/pdf"),
            })
        self.assertEqual(status, "pdf")
        self.assertTrue(any("ref=article_openPDF" in u for u in calls), calls)

    def test_existing_finder_wins_over_platform_template(self):
        status, path, calls = self._save(
            "https://host.example/content/journals/10.1/x", {
                "/content/journals/": (ATYPON_WITH_IFRAME.encode(), "text/html"),
                "embedded.pdf": (FAKE_PDF, "application/pdf"),
            })
        self.assertEqual(status, "pdf")
        self.assertTrue(any("embedded.pdf" in u for u in calls))
        self.assertFalse(any("/doi/pdf/" in u for u in calls),
                         "platform template should not have been used")

    def test_non_pdf_landing_saves_wrapper(self):
        status, path, _ = self._save(
            "https://www.mdpi.com/1996-1944/15/11/3754",
            {"mdpi.com": (PLAIN_HTML.encode(), "text/html")})
        self.assertEqual(status, "html")
        self.assertTrue(path.endswith(".wrapper.html"))
        self.assertFalse(os.path.exists(self.dest))


# --- main(): the ladder ordering / fall-through ----------------------------

class MainLadderOrderingTests(unittest.TestCase):
    """Drives main() with the network/browser seams mocked, to lock the order
    in which levels are tried and that the first PDF wins."""

    def _run_main(self, argv, **patches):
        outdir = tempfile.mkdtemp()
        full_argv = ["download-refs.py", "--outdir", outdir] + argv
        patchers = {"fetch_crossref": lambda *a, **k: {},
                    "fetch_bibtex": lambda *a, **k: None}
        patchers.update(patches)
        with contextlib.ExitStack() as es:
            for name, val in patchers.items():
                es.enter_context(mock.patch.object(dr, name, val))
            es.enter_context(mock.patch("sys.argv", full_argv))
            with contextlib.redirect_stdout(io.StringIO()):
                rc = dr.main()
        pdfs = [f for f in os.listdir(outdir) if f.endswith(".pdf")]
        import shutil
        shutil.rmtree(outdir, ignore_errors=True)
        return rc, pdfs

    def test_oa_hit_short_circuits_before_publisher_and_browser(self):
        browser = mock.Mock()
        def save(url, dest, referer=None, **k):
            with open(dest, "wb") as f:
                f.write(FAKE_PDF)
            return ("pdf", dest)
        rc, pdfs = self._run_main(
            ["10.9999/oa.paper"],
            find_oa_pdf=lambda doi, email: ("https://oa/x.pdf", "https://doi.org/" + doi),
            save_from_url=save,
            browser_fetch_pdf=browser,
            find_chrome=lambda: "/usr/bin/chrome")  # browser available but unused
        self.assertEqual(len(pdfs), 1)
        browser.assert_not_called()

    def test_browser_fallback_used_for_registry_landing_when_direct_fails(self):
        # Elsevier (10.1016): no OA, no templated pdf, doi.org landing is a
        # bot-wall wrapper -> browser fallback owns it.
        def browser(landing, pdf_hint, dest, seed_profile=None, html_dest=None):
            with open(dest, "wb") as f:
                f.write(FAKE_PDF)
            return dest
        browser_mock = mock.Mock(side_effect=browser)
        save = mock.Mock(return_value=("html", None))
        rc, pdfs = self._run_main(
            ["10.1016/j.ces.2020.100"],
            find_oa_pdf=lambda doi, email: (None, "https://doi.org/" + doi),
            save_from_url=save,
            browser_fetch_pdf=browser_mock,
            find_chrome=lambda: "/usr/bin/chrome")
        self.assertEqual(len(pdfs), 1)
        browser_mock.assert_called_once()
        # The registry landing (not a doi.org scrape) is what the browser loads.
        self.assertEqual(browser_mock.call_args[0][0],
                         "https://doi.org/10.1016/j.ces.2020.100")
        save.assert_not_called()  # OA absent, landing scrape skipped for registry


# --- auto-naming of the existing corpus ------------------------------------

class NamingTests(unittest.TestCase):
    """Characterises the naming scheme against known references, so a change to
    the naming code is caught against the corpus it must keep matching."""

    def test_journal_article_iecr(self):
        # 10.1021/ie001035a  ->  2001iecr5246-dixonetal.pdf  [DixNij01]
        meta = {
            "type": "journal-article",
            "published": {"date-parts": [[2001]]},
            "author": [{"family": "Dixon"}, {"family": "Nijemeisland"}],
            "short-container-title": ["Ind. Eng. Chem. Res."],
            "page": "5246-5254",
        }
        self.assertEqual(dr.autoname(meta),
                         ("2001iecr5246-dixonetal", "DixNij01"))

    def test_annual_reviews_article(self):
        # 10.1146/...113718  ->  2003armr383-clarkeetal  [ClaLev03]
        meta = {
            "type": "journal-article",
            "published": {"date-parts": [[2003]]},
            "author": [{"family": "Clarke"}, {"family": "Levi"}],
            "short-container-title": ["Annu. Rev. Mater. Res."],
            "page": "383-417",
        }
        self.assertEqual(dr.autoname(meta),
                         ("2003armr383-clarkeetal", "ClaLev03"))

    def test_article_number_used_when_no_page(self):
        # MDPI-style: no page range, an article number instead (10.3390/ma...).
        meta = {
            "type": "journal-article",
            "published": {"date-parts": [[2022]]},
            "author": [{"family": "George"}, {"family": "Brown"}],
            "short-container-title": ["Materials"],
            "article-number": "3754",
        }
        stem, _ = dr.autoname(meta)
        self.assertEqual(stem, "2022mater3754-georgeetal")

    def test_three_plus_authors_citekey(self):
        meta = {
            "type": "journal-article",
            "published": {"date-parts": [[2017]]},
            "author": [{"family": "Dixon"}, {"family": "Smith"},
                       {"family": "Miller"}, {"family": "Roberts"}],
            "short-container-title": ["Chem. Eng. Sci."],
            "page": "42-50",
        }
        stem, key = dr.autoname(meta)
        self.assertEqual(key, "DixSMR17")
        self.assertTrue(stem.endswith("-dixonetal"))

    def test_book_omits_page_number(self):
        meta = {
            "type": "book",
            "published": {"date-parts": [[1999]]},
            "author": [{"family": "Bird"}],
            "container-title": ["Transport Phenomena"],
        }
        self.assertEqual(dr.autoname(meta), ("1999tp-bird", "Bir99"))

    def test_missing_essentials_return_none(self):
        self.assertEqual(dr.autoname({}), (None, None))
        self.assertEqual(dr.autoname(
            {"published": {"date-parts": [[2020]]}}), (None, None))  # no author
        self.assertEqual(dr.autoname({
            "published": {"date-parts": [[2020]]},
            "author": [{"family": "X"}]}), (None, None))            # no title

    def test_title_abbrv_rules(self):
        self.assertEqual(dr._title_abbrv("Ind. Eng. Chem. Res."), "iecr")
        self.assertEqual(dr._title_abbrv("Journal of the American Chemical Society"),
                         "jacs")           # stopwords 'of'/'the' dropped
        self.assertEqual(dr._title_abbrv("Nature"), "natur")   # single word truncated

    def test_pub_year_source_priority(self):
        self.assertEqual(dr._pub_year({
            "published": {"date-parts": [[2005]]},
            "issued": {"date-parts": [[1999]]}}), 2005)     # published wins
        self.assertEqual(dr._pub_year({
            "issued": {"date-parts": [[1999]]}}), 1999)     # falls back to issued
        self.assertIsNone(dr._pub_year({}))


# --- opt-in live end-to-end ------------------------------------------------

@unittest.skipUnless(os.environ.get("DOWNLOAD_REFS_NET") == "1",
                     "set DOWNLOAD_REFS_NET=1 to run the live network test "
                     "(needs entitlement/IP auth to Annual Reviews)")
class LiveAnnualReviewsIntegrationTest(unittest.TestCase):
    """Reproduces the real Annual Reviews download through the generic Atypon
    path, browser fallback disabled, proving the direct route works on its own."""

    def test_generic_atypon_download(self):
        import subprocess
        with tempfile.TemporaryDirectory() as out:
            subprocess.run(
                ["python3", os.path.join(_HERE, "download-refs.py"),
                 "--no-browser", "--outdir", out,
                 "10.1146/annurev.matsci.33.011403.113718"],
                check=True, timeout=180)
            pdfs = [f for f in os.listdir(out) if f.endswith(".pdf")]
            self.assertTrue(pdfs, "no PDF downloaded")
            with open(os.path.join(out, pdfs[0]), "rb") as f:
                self.assertEqual(f.read(4), b"%PDF")


if __name__ == "__main__":
    unittest.main()
