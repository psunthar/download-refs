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
authors. This gives a unique human redable, meaningfully directory sortable
filenames.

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
`DixSMR17`). The `--bib` option writes a BibTeX file using these keys; see
**BibTeX output** below.

A second token on a line, or after a DOI on the command line, sets the file
name explicitly and overrides the automatic name:

```
10.1109/JPROC.2014.2317451   lawder2014
10.1021/ie001035a            # auto-named
```

## BibTeX output

The `--bib` option appends a Crossref BibTeX entry for each saved DOI, re-keyed
to the `PrefYY` key described above. The entries collect in one file, so a run
over a reference list produces a single `.bib` ready for use.

**Default location.** With no path given, `--bib` writes to `references.bib`
in the output directory: `./refs/references.bib` by default, or
`<outdir>/references.bib` when `-o` is set. Give a path to write elsewhere.

```bash
python3 download-refs.py -f refs.txt --bib              # -> refs/references.bib
python3 download-refs.py -f refs.txt --bib paper.bib    # -> paper.bib
python3 download-refs.py -f refs.txt -o lit --bib       # -> lit/references.bib
```

The file is appended to, not overwritten. A DOI whose PDF is already present is
skipped, so re-running a list does not add duplicate entries. Delete the file
first for a clean rebuild.

## How a PDF is obtained

The script works through three levels in order. Each level runs only if the
level before it did not already return a PDF.

### 1. Direct download (no browser)

The script first queries Unpaywall for a free copy, and downloads it if one
exists. It also requests the publisher's direct PDF address. These requests use a
plain HTTP client. They succeed for open files, and for sites that allow
direct access from the running machine's network (for example IEEE on an
address-authenticated campus network).

A large family of publishers — Taylor & Francis, Annual Reviews, and many
society journals — run on the same **Atypon/Literatum** platform, whose article
page is built in JavaScript and so carries no PDF link a plain client can see.
The script recognises the platform from the page itself and constructs the
standard PDF address it always uses (`/doi/pdf/<doi>`), so these download at
this direct level — without a browser, and without needing a per-publisher
entry.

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

If you would rather have a PDF, pass `--print-pdf`: the script then renders the
cleared page to a PDF with the same headless Chrome (`<name>.pdf`), falling back
to the MHTML archive only when the print comes up empty. Note this is a
rendering of the web page, not the publisher's typeset article PDF — it reads
well for an HTML-only chapter, but a scanned-image viewer that loads its pages
as you scroll may print incompletely, which is why MHTML remains the default.

## Examples

Download one open-access article into `./refs`:

```bash
python3 download-refs.py 10.3390/ma15113754
# saved: refs/2022mater3754-georgeetal.pdf
```

Download a reference list and collect a BibTeX file beside the PDFs:

```bash
python3 download-refs.py --bib -f refs.txt
# PDFs in ./refs/, entries appended to ./refs/references.bib
```

A list file holds one DOI or URL per line, with an optional name as a second
token and `#` for comments:

```
# refs.txt
10.1021/ie001035a             # ACS    -> 2001iecr5246-dixonetal.pdf
10.1002/aic.10089             # Wiley  -> 2004aj906-nijemeislandetal.pdf
10.1080/10407789608913819     # Taylor & Francis
10.1515/revce-2017-0059       # De Gruyter (open access, but walled)
https://ieeexplore.ieee.org/stamp/stamp.jsp?arnumber=6811152   wang2016
```

For a ScienceDirect entry, clear the interactive check once, then run the list.
The clearance covers every later `sciencedirect.com` DOI:

```bash
python3 download-refs.py --profile ~/.cache/refdl --solve "10.1016/s0065-2377(06)31005-8"
python3 download-refs.py --profile ~/.cache/refdl --bib -f refs.txt
```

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

Beyond this table, publishers on the **Atypon/Literatum** platform — Taylor &
Francis above, but also Annual Reviews (`10.1146`) and many society journals —
are recognised from the page itself at the direct level (see level 1 above) and
download from the standard `/doi/pdf/<doi>` address without their own entry.
Other DOIs still pass through the direct level and through Unpaywall, so many
more work without any entry.

## Options

| Option            | Meaning                                                        |
|-------------------|----------------------------------------------------------------|
| `-f, --file FILE` | read DOIs and URLs from a file, one per line                   |
| `-o, --outdir DIR`| output directory (default `./refs`)                            |
| `-e, --email ADDR`| contact email for the Unpaywall API                            |
| `--delay SECONDS` | wait between requests (default 1.0)                            |
| `--browser`       | force the headless-browser level on                            |
| `--no-browser`    | never use the headless-browser level                          |
| `--print-pdf`     | when no article PDF exists, render the page to PDF via Chrome instead of saving MHTML |
| `--bib [FILE]`    | append a re-keyed BibTeX entry per DOI; default `<outdir>/references.bib` |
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
- `platform_pdf_url` — recognises the Atypon/Literatum platform from a landing
  page and constructs its `/doi/pdf/<doi>` address, covering that whole family
  at the direct level.
- `browser_fetch_pdf` — the headless-browser level, with a small DevTools
  client (`_CDP`) written on the standard library alone.
- `solve_session` — opens the visible browser for `--solve`.

## Tests

There are two test files, answering two different questions. Both use only the
standard library (`unittest`).

**`test_download_refs.py` — offline.** A characterisation suite that pins down
every level of the download ladder and every supported publisher, so a later
change can be checked against the journals that already work. It stands in for
the network, so no downloads happen and the result is the same everywhere:

```bash
python3 -m unittest test_download_refs -v
```

**`smoke_test.py` — live.** One real DOI per publisher (taken from an existing
reference list, all previously downloaded by this script), each actually fetched
and checked to be a real PDF. This confirms the live publisher endpoints still
behave. It needs a network connection and the same access the tool itself
relies on (institutional network for paywalled publishers, Chrome for the
bot-walled ones, and a pre-cleared `--solve` profile for ScienceDirect):

```bash
python3 smoke_test.py                    # every publisher
python3 -m unittest smoke_test.SmokeTest.test_04_annual_reviews_10_1146  # just one
SMOKE_PROFILE=~/.cache/refdl python3 smoke_test.py                        # incl. ScienceDirect
```

## Licence

© 2026 P. Sunthar. Licensed under the Creative Commons
Attribution-NonCommercial-ShareAlike 4.0 International licence (CC BY-NC-SA
4.0). See the `LICENSE` file or
<https://creativecommons.org/licenses/by-nc-sa/4.0/>. In brief: the work may
be shared and adapted for non-commercial purposes, with attribution, and any
derivative must carry the same licence.
