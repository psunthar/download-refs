# download-refs

A small command-line tool that downloads reference PDFs from a list of DOIs
and URLs, and names each file from the article's own bibliographic metadata.

It is a single self-contained Python script. The core uses only the standard
library. A headless Chrome or Chromium browser is optional, and is used only
for publishers that refuse a plain download.

## What problem it solves

Collecting the PDFs for a paper's reference list is slow by hand. Two parts
are tedious: finding the actual PDF behind each DOI, and naming the saved file
in a consistent way. This tool does both. It resolves each DOI to a PDF and
saves it under a predictable name derived from the year, journal, page, and
authors.

It never bypasses a paywall or a login. It downloads only what the machine it
runs on is already entitled to read: an open-access file, or a subscription
tied to the network address.

## Requirements

- Python 3 (standard library only; no packages to install).
- Optional: Google Chrome or Chromium, for publishers behind a bot check.
- A contact email for the Unpaywall API (any address; passed with `-e`).

## Quick start

```bash
# one DOI
python3 download-refs.py 10.1021/ie001035a

# several sources, mixing DOIs and URLs
python3 download-refs.py 10.1186/s42500-019-0006-5 https://doi.org/10.1002/aic.10089

# a list in a file (one entry per line; '#' starts a comment)
python3 download-refs.py -f refs-dois.txt
```

Each input is either a DOI (bare, or as a `doi.org` URL) or a direct URL.
Files are written to `./refs` under the current directory by default; change
this with `-o DIR`.

## Output file names

When no name is given, a DOI is named from its Crossref metadata in the form

```
YYYYabbrvNNN-author.pdf       e.g.  10.1021/ie001035a  ->  2001iecr5246-dixonetal.pdf
```

The parts are:

- **YYYY** — year of publication.
- **abbrv** — a lowercase short form of the journal or book title, taken from
  the initials of its significant words (`Ind. Eng. Chem. Res.` gives `iecr`).
- **NNN** — the first page of a journal article. It is omitted for books.
- **author** — the first author's surname in lowercase, with `etal` added
  when there is more than one author.

The matching BibTeX key is `PrefYY`: three-letter surname prefixes followed by
the two-digit year (`DixNij01` for Dixon and Nijemeisland, 2001; for three or
more authors, the first prefix followed by the initials of the rest, as in
`DixSMR17`). Pass `--bib FILE` to append a re-keyed Crossref BibTeX entry for
each saved DOI.

A second token on a line, or after a DOI on the command line, sets the file
name explicitly and overrides the automatic name:

```
10.1109/JPROC.2014.2317451   lawder2014
10.1021/ie001035a            # auto-named
```

## How a PDF is obtained

The script works through three levels in order. Each level runs only if the
level before it did not already return a PDF.

### 1. Direct download (no browser)

The script first queries Unpaywall for a free copy, and downloads it if one
exists. It also requests the publisher's direct PDF address. These requests use a
plain HTTP client. They succeed for open files, and for sites that allow
direct access from the running machine's network (for example IEEE on an
address-authenticated campus network).

### 2. Headless browser

Many publishers place a bot check in front of their pages, such as a
Cloudflare challenge. A plain HTTP client is refused, because the check
examines the network handshake itself, not only the request headers. A valid
clearance cookie does not help, because it is tied to a real browser's
handshake.

When the direct download fails, and Chrome or Chromium is installed, the
script starts a headless browser. The browser loads the article page, where the
automatic check completes. It then retrieves the PDF over its own connection
and cookies. The PDF address comes from the publisher template,
from the Unpaywall record, or from the page's `citation_pdf_url` tag or its
"Download PDF" link. This level is on by default; disable it with
`--no-browser`.

### 3. A session cleared by hand

A few publishers, notably Elsevier ScienceDirect, use a check that needs a
real click ("I am not a robot"). A headless browser cannot click it. For
these, clear the check once in a visible browser, then reuse that session:

```bash
# a visible browser opens; tick the box, let the page load, then close it
python3 download-refs.py --profile ~/.cache/refdl --solve 10.1016/s0065-2377\(06\)31005-8

# later runs reuse the cleared session
python3 download-refs.py --profile ~/.cache/refdl -f refs.txt
```

The clearance is per publisher, not per article, so clearing the check once
covers every DOI from that publisher. It lasts about thirty minutes. If later downloads from
that publisher begin to fail, run `--solve` again.

## When there is no downloadable PDF: the HTML archive

Some articles offer no PDF at all. Examples are a book chapter shown only as a
web page, and an old paper shown through a scanned-image viewer. When a cleared
page has no retrievable PDF, the script saves the whole page as a single MHTML
file (`<name>.mhtml`), with the text and figures together. This is enough for
reading and for citation, even where the publisher supplies no PDF.

## Supported publishers

The browser level recognises these publishers by DOI prefix. Adding a new one
is a single entry in the `PUBLISHERS` table near the top of the script.

| Prefix    | Publisher              | Note                                    |
|-----------|------------------------|-----------------------------------------|
| `10.1021` | ACS                    | bot wall; browser level                 |
| `10.1002` | Wiley                  | bot wall; browser level                 |
| `10.1016` | Elsevier ScienceDirect | interactive check; needs `--solve`      |
| `10.1080` | Taylor & Francis       | browser level                           |
| `10.1007` | Springer               | articles and chapters; books have none  |
| `10.1515` | De Gruyter             | open access, but walled to scripts      |
| `10.3390` | MDPI                   | open access, but walled to scripts      |

Other DOIs still pass through the direct level, and through Unpaywall, so many
work without a registry entry.

## Options

| Option            | Meaning                                                        |
|-------------------|----------------------------------------------------------------|
| `-f, --file FILE` | read DOIs and URLs from a file, one per line                   |
| `-o, --outdir DIR`| output directory (default `./refs`)                            |
| `-e, --email ADDR`| contact email for the Unpaywall API                            |
| `--delay SECONDS` | wait between requests (default 1.0)                            |
| `--browser`       | force the headless-browser level on                            |
| `--no-browser`    | never use the headless-browser level                          |
| `--bib FILE`      | append a re-keyed Crossref BibTeX entry for each saved DOI     |
| `--profile DIR`   | a persistent browser profile holding a `--solve` session       |
| `--solve DOI_OR_URL` | open a visible browser to clear an interactive check        |

## Limitations

- The tool downloads only what the running machine may already read. It does
  not defeat a paywall or a login.
- A PDF placed behind a second, separate check on the file itself (as on some
  ScienceDirect scanned papers) cannot be downloaded without a manual click.
  The script reports the address so the file can be saved by hand.
- A page whose PDF is built entirely in JavaScript, with no retrievable
  address, cannot be downloaded this way.

## How it works inside

- `PUBLISHERS` — the registry of publisher landing and PDF address templates.
- `autoname` — builds the file name and BibTeX key from Crossref metadata.
- `save_from_url` — the direct download, including publisher viewer pages that
  embed the PDF in an iframe.
- `browser_fetch_pdf` — the headless-browser level, with a small DevTools
  client (`_CDP`) written on the standard library alone.
- `solve_session` — opens the visible browser for `--solve`.
