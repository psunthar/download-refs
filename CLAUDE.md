# CLAUDE.md — download-refs

Project context for Claude Code. Behavioural preferences live in the global
`~/.claude/CLAUDE.md`; this file is the project-specific facts.

## What this is

A single-file CLI (`download-refs.py`, ~1000 lines) that downloads reference
PDFs from DOIs/URLs and names each file from the article's own Crossref
metadata. User-facing docs are in `README.md`; read it for the feature set and
option list before changing behaviour. `LICENSE` is CC BY-NC-SA 4.0.

There is no package, no build step, no dependency manifest: **stdlib only**
(`urllib`, `http.cookiejar`, `socket`, `struct`, `base64`, `subprocess`, …).
Adding a third-party dependency breaks the core promise — do not introduce one
without asking. Headless Chrome/Chromium is the one optional external, invoked
as a subprocess, never as a Python library. Tests live in
`test_download_refs.py` (stdlib `unittest`, no dependency); see the
**Tests** section below.

## Hard constraints (do not regress)

- **No paywall/login bypass.** The tool fetches only what the running machine
  is already entitled to: an open-access file (via Unpaywall), or a
  subscription tied to the network address (IP auth). The browser fallback
  clears only *non-interactive* bot checks; the interactive ones require a
  human via `--solve`. Keep this framing in code comments and docs.
- **Stdlib only** for the core. The `_CDP` class is a hand-rolled RFC6455
  websocket + Chrome DevTools Protocol client precisely to avoid a websocket
  dependency. Respect that.
- **Best-effort, never raises.** Network/metadata/browser helpers swallow
  exceptions and return `None`/`{}`/`(None, …)` so the main loop can fall
  through to the next level. `fetch_crossref`, `find_oa_pdf`,
  `browser_fetch_pdf`, `fetch_bibtex` all follow this. Preserve it.

## Architecture: the three-level fetch ladder

`main()` tries levels in order, each running only if the prior one did not
return a PDF (`status != "pdf"`):

1. **Direct HTTP** (`save_from_url`) — Unpaywall OA PDF, then a known
   publisher's templated "Open PDF" endpoint, then resolving the DOI through
   doi.org and digging the PDF out of the landing page
   (`find_embedded_pdf` / `find_pdf_nav_link` / `platform_pdf_url`). One shared
   cookie jar (`_OPENER`) carries an IP-auth session across requests.
   `platform_pdf_url` is the generic **Atypon/Literatum** rung: it recognises
   that platform's JS-rendered shell (whose static HTML has no PDF link) from
   markers in `_ATYPON_MARKERS`, recovers the DOI from the landing URL, and
   constructs the stable `/doi/pdf/<doi>` endpoint the whole family shares —
   so an Atypon publisher (Annual Reviews, T&F, many society journals) works
   here without a `PUBLISHERS` entry. For these, the browser rung is often the
   *losing* client: their Cloudflare challenge clears for the plain `urllib`
   client but stalls headless Chrome, so the direct rung is what succeeds.
2. **Headless browser** (`browser_fetch_pdf`) — only for publishers in the
   `PUBLISHERS` registry that have a `landing` entry. Loads the page so a
   non-interactive (Cloudflare/JS) check clears, then either a same-origin
   `fetch()` (Method 1) or a navigate-and-capture download (Method 2, used when
   page CSP blocks fetch, e.g. Wiley). When no PDF is fetchable it falls back to
   an MHTML archive of the cleared page — or, with `--print-pdf`, renders that
   page to a PDF via Chrome's `Page.printToPDF` (a *rendering*, not the typeset
   article PDF; MHTML remains the fallback when the print is empty).
3. **Hand-cleared session** — `--solve` opens a *visible* browser to clear an
   interactive checkbox (e.g. ScienceDirect) into a `--profile` dir;
   `_seed_profile` copies that cleared session into the throwaway headless
   profile on later runs. Clearance is per-publisher, ~30 min.

## Extending publisher coverage

Add one entry to the `PUBLISHERS` dict, keyed by DOI registrant prefix
(`"10.XXXX/"`). `landing` is required; `pdf` is a `.format(doi=...)` template
for a static PDF endpoint. Omit `pdf` when the PDF URL is per-article tokenized
— it is then discovered from the page's `citation_pdf_url` meta or a "Download
PDF" anchor. No other code changes needed. This is the documented extension
point — keep it a single-entry change.

**Before adding an entry, check whether the publisher is on Atypon/Literatum**
(a `/doi/` or `/content/journals/` landing whose page shell carries the
`_ATYPON_MARKERS`). If so, `platform_pdf_url` already covers it at the direct
rung — no entry is needed. Reserve `PUBLISHERS` for non-Atypon publishers, or
for a deliberate override (e.g. T&F keeps an explicit entry so its templated
`pdf` short-circuits the landing scrape).

## Naming scheme (matches the existing refs/ corpus — do not casually change)

- **File stem** `YYYYabbrvNNN-author` (`autoname`): year, lowercase title
  initialism (`_title_abbrv`, stopwords in `_ABBR_STOP`), first page (`NNN`,
  omitted for books), first-author surname + `etal` if >1 (`_file_author`).
  e.g. `10.1021/ie001035a` → `2001iecr5246-dixonetal.pdf`.
- **BibTeX key** `PrefYY` (`_citekey_authors`): 3-letter surname prefixes for
  1–2 authors (`DixNij01`); first prefix + initials of the rest for 3+
  (`DixSMR17`). `--bib` re-keys the Crossref BibTeX to this and **appends**
  (never overwrites); already-present PDFs are skipped so reruns don't
  duplicate. Default path `<outdir>/references.bib`.

## Conventions when editing

- Match the existing style: long explanatory docstrings/comments that state
  *why* (the bot-wall/TLS-fingerprint reasoning, the CSP fallback). This file
  is documentation-as-code; keep that density.
- Prose in docstrings and `README.md` is formal Indian academic English,
  British spellings — see the global writing rules / `claude-writing-notes.md`
  before substantive prose edits.
## Tests

Two stdlib-`unittest` files, answering two different questions — keep them
separate:

- **`test_download_refs.py` — offline, deterministic.** Characterises every rung
  of the ladder and every publisher type by mocking the network primitive `_get`
  with canned responses, so it checks the *code's logic* and runs anywhere.
  Covers: input parsing; the Unpaywall OA parser; the `PUBLISHERS` URL contract
  for every entry; the `find_embedded_pdf` / `find_pdf_nav_link` /
  `platform_pdf_url` discovery heuristics (IEEE, ACS, generic, Atypon); the
  `save_from_url` ladder end-to-end (incl. the IEEE viewer chain and ACS
  Open-PDF); `main()` level ordering; and `autoname`/citekey against the `refs/`
  corpus. Run: `python3 -m unittest test_download_refs -v`.
- **`smoke_test.py` — live, end-to-end.** One real DOI per publisher (from
  `.../cfd/cfm/refs-fetch.txt`, all previously fetched by the script), actually
  downloaded and checked for `%PDF`. Confirms the *live endpoints* still behave;
  needs network + entitlement + Chrome, and `SMOKE_PROFILE` (a prior `--solve`
  session) for Elsevier. Not picked up by `unittest` discovery (filename is not
  `test*.py`); invoke deliberately. One test method per publisher, so a single
  one runs in isolation.

When adding a publisher or changing the ladder, extend **both**: a mocked case in
the offline suite (logic) and a real DOI in the smoke test (reality).
