#!/usr/bin/env python3
"""The literature tools: `paper_search` and `read_paper`.

Implemented against keyless public APIs: OpenAlex, Crossref, Europe PMC and Unpaywall.
There is no general web search or URL fetch: the server reaches only these named
services, and `read_paper` reads open-access PDFs itself (and, on the full toolset, any
web page as text). Each tool returns a compact text result, and blocking work runs in a
thread (`asyncio.to_thread`) so it never stalls the server's event loop.
"""
import asyncio
import io
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from concurrent.futures import ThreadPoolExecutor

from . import config, packets, pubstatus, records
from .net import _get, _get_doc
from .packets import attempt, projection
from .results import MAX_CHARS, _cap, count_phrase
from .tool import Tool


class _ArticlePage(HTMLParser):
    """An article's web page: the PDF it names for indexers (`citation_pdf_url`, the
    Highwire tag publishers and repositories set so Google Scholar finds the PDF), and
    its readable text, script, style and page furniture left out."""

    _SKIP = {"script", "style", "noscript", "svg", "nav", "header", "footer", "form",
             "button", "select", "template", "iframe"}
    _BLOCK = {"p", "div", "section", "article", "li", "tr", "br", "h1", "h2", "h3", "h4",
              "h5", "h6", "table", "figcaption", "caption", "dd", "dt", "blockquote"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.pdf_url, self.title, self._skip, self._in_title, self._parts = "", "", 0, False, []

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "meta" and a.get("name", "").lower() == "citation_pdf_url" \
                and not self.pdf_url:
            self.pdf_url = a.get("content", "").strip()
        elif tag == "title":
            self._in_title = True
        if tag in self._SKIP:
            self._skip += 1
        elif tag in self._BLOCK:
            self._parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False
        elif tag in self._BLOCK:
            self._parts.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self._skip:
            self._parts.append(data)

    def text(self) -> str:
        lines = (" ".join(line.split()) for line in "".join(self._parts).splitlines())
        return "\n".join(line for line in lines if line)


_WEB_PART = 15_000     # characters per "page" of a web page read as text


def _load_paper(url: str, web_pages: bool):
    """(kind, payload, url, error) for a paper's URL: kind 'pdf' with the PDF's bytes, or
    'html' with a web page's text (only when `web_pages`). An article page is followed to
    the PDF it names, so a landing page from any source still reads as the paper; without
    `web_pages`, nothing but a PDF is ever returned, so this is never a general web
    fetch."""
    try:
        data, final, ctype = _get_doc(url)
    except Exception as e:  # noqa: BLE001
        return None, None, url, f"error: download failed: {type(e).__name__}: {e}"
    if data[:5].startswith(b"%PDF"):
        return "pdf", data, final, None
    head = data[:2048].lower()
    if "html" not in ctype.lower() and b"<html" not in head and b"<!doctype html" not in head:
        return None, None, final, (f"error: {final} returned neither a PDF nor a web page "
                                   f"({ctype or 'no content type'}).")
    page = _ArticlePage()
    try:
        page.feed(data.decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 - a malformed page still has whatever was parsed
        pass
    named = urllib.parse.urljoin(final, page.pdf_url) if page.pdf_url else ""
    why = ""
    if named:
        try:
            pdf, pdf_final, _ = _get_doc(named)
            if pdf[:5].startswith(b"%PDF"):
                return "pdf", pdf, pdf_final, None
            why = f", and the PDF it names ({named}) did not come back as a PDF"
        except Exception as e:  # noqa: BLE001
            why = f", and the PDF it names ({named}) could not be fetched ({type(e).__name__})"
    text = page.text()
    if web_pages and text.strip():
        return "html", text, final, None
    return None, None, final, (f"error: {final} is a web page, not a PDF"
                               + (why or ", and it names no PDF (citation_pdf_url)")
                               + ". Pass the paper's DOI, or a direct link to its PDF.")


def _reconstruct_abstract(inv_index) -> str:
    if not inv_index:
        return ""
    pos = {}
    for word, idxs in inv_index.items():
        for i in idxs:
            pos[i] = word
    return " ".join(pos[i] for i in sorted(pos))


def _fmt(papers: list, abstract_chars=400) -> str:
    """Render paper dicts to text. List views truncate abstracts to `abstract_chars`
    (marked with an ellipsis); pass None for the whole abstract (single-work views).

    Recognised keys: title, authors, year, doi, pmid, pmcid, venue, cited_by, source or
    sources, preprint (bool), status (a pubstatus report), abstract."""

    if not papers:
        return "No results."
    out = []
    for i, p in enumerate(papers, 1):
        authors = [x for x in (p.get("authors") or []) if x]
        a = ", ".join(authors[:4]) + (f", … (+{len(authors) - 4})" if len(authors) > 4 else "")
        flag = pubstatus.describe(p.get("status") or {})
        tags = ""
        if (p.get("status") or {}).get("status") in ("retracted", "concern"):
            tags = flag.split(" (")[0] + " — "
        if p.get("preprint"):
            tags += "PREPRINT (unreviewed) — "
        line = f"[{i}] {tags}{p.get('title') or '(untitled)'} ({p.get('year') or 'n.d.'})"
        meta = [f"{k}:{p[k]}" for k in ("doi", "pmid", "pmcid") if p.get(k)]
        if p.get("venue"):
            meta.append(p["venue"])
        if p.get("cited_by") is not None:
            meta.append(f"cited-by:{p['cited_by']}")
        src = "+".join(p.get("sources") or ([p["source"]] if p.get("source") else []))
        if src:
            meta.append(f"src:{src}")
        abstract = p.get("abstract") or ""
        if abstract and abstract_chars is not None and len(abstract) > abstract_chars:
            abstract = abstract[:abstract_chars].rstrip() + " …"
        out.append(line + ("\n    " + " | ".join(meta) if meta else "")
                   + (f"\n    status: {flag}" if flag else "")
                   + (f"\n    authors: {a}" if a else "")
                   + (f"\n    {abstract}" if abstract else ""))
    return _cap("\n".join(out))


def _id_tail(value) -> str:
    """'https://pubmed.ncbi.nlm.nih.gov/32426053' -> '32426053'; plain ids pass through."""
    return str(value or "").rstrip("/").rsplit("/", 1)[-1]


def _norm_doi(doi):
    if not doi:
        return ""
    return re.sub(r"^https?://(dx\.)?doi\.org/", "", doi.strip().lower())


def _clean_abstract(text: str) -> str:
    """Strip JATS/XML tags, unescape entities, and collapse whitespace — Crossref
    abstracts arrive as messy JATS markup."""
    import html
    if not text:
        return ""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text)).split())


# --- OpenAlex (keyless) -----------------------------------------------------
def _openalex_paper(w: dict) -> dict:
    """Map an OpenAlex work onto the common paper dict (ids, status included)."""
    ids = w.get("ids") or {}
    return {"title": w.get("title"), "doi": _norm_doi(w.get("doi") or ""),
            "pmid": _id_tail(ids.get("pmid")), "pmcid": _id_tail(ids.get("pmcid")),
            "year": w.get("publication_year"), "cited_by": w.get("cited_by_count"),
            "venue": (((w.get("primary_location") or {}).get("source")) or {}).get("display_name"),
            "authors": [(a.get("author") or {}).get("display_name")
                        for a in (w.get("authorships") or [])],
            "abstract": _reconstruct_abstract(w.get("abstract_inverted_index")),
            "preprint": (w.get("type") == "preprint"),
            "status": pubstatus.from_openalex(w), "source": "openalex"}


def _paper_record(doi: str, facts=None):
    """One work's record: full abstract, identifiers, work type, open-access status, and
    retraction status from BOTH OpenAlex and Crossref. Returns (text, work, paper): the
    record as the model reads it, the OpenAlex work (None when OpenAlex lacks the DOI or
    could not be reached), and the paper dict with its merged status (None likewise).
    `text` is an error (`fail`) only when OpenAlex could not be asked; a DOI it lacks is
    an answer about the DOI. `facts` learns what each service said."""
    from .results import fail
    facts = facts if facts is not None else {}
    try:
        w = _get(f"https://api.openalex.org/works/doi:{urllib.parse.quote(doi)}"
                 f"?mailto={config.contact_email()}")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            crossref = facts["crossref"] = pubstatus.check_doi(doi)
            st = crossref.get("status")
            if st == "not_found":
                where = "doi.org does not know it either — the DOI is wrong or fabricated"
            elif st == "non_crossref":
                where = ("It is registered with another agency (e.g. DataCite, usual for "
                         "datasets and software), so it exists; no metadata or retraction "
                         "status is available here")
            elif st == "unknown":
                where = ("Whether it exists elsewhere could not be checked "
                         f"({crossref.get('error', '?')}); treat it as unverified")
            else:
                where = ("Crossref has it: " + (pubstatus.describe(crossref)
                                                or "registered, no notices")
                         + (f' — "{crossref["title"]}"' if crossref.get("title") else ""))
            return f"OpenAlex has no work with doi:{doi}. {where}.", None, None
        facts["openalex"] = f"HTTP {e.code}"
        return fail(f"OpenAlex lookup failed: HTTP {e.code}"), None, None
    except Exception as e:  # noqa: BLE001
        facts["openalex"] = type(e).__name__
        return fail(f"OpenAlex lookup failed: {type(e).__name__}: {e}"), None, None
    p = _openalex_paper(w)
    p["doi"] = p["doi"] or doi
    crossref = facts["crossref"] = pubstatus.check_doi(doi)
    p["status"] = pubstatus.merge(p["status"], crossref)
    oa = w.get("open_access") or {}
    refs = w.get("referenced_works") or []
    extra = (f"\n\ntype: {w.get('type') or '?'} | open access: "
             f"{oa.get('oa_status') or ('yes' if oa.get('is_oa') else 'no')} | "
             f"referenced_works: {len(refs)} | cited_by: {w.get('cited_by_count')} | "
             f"retraction check: {p['status'].get('checked') or 'none'}"
             + ("" if crossref.get("status") in pubstatus.CHECKED
                else f" (Crossref: {pubstatus.describe(crossref)})"))
    return _fmt([p], abstract_chars=None) + extra, w, p


def _listed_pdf(work) -> str:
    """The first open-access PDF URL an OpenAlex work lists, or ''."""
    for loc in ([work.get("best_oa_location"), work.get("primary_location")]
                + (work.get("locations") or [])):
        if loc and loc.get("pdf_url"):
            return loc["pdf_url"]
    return ""


def _text_header(doi: str, record: str, paper) -> str:
    """The line a full-text read starts with: which paper it is and whether it was
    retracted, so a passage is never quoted from a retracted work unawares."""
    if paper is not None:
        head = _fmt([{**paper, "abstract": "", "authors": []}]).removeprefix("[1] ")
        checked = (paper.get("status") or {}).get("checked") or "none"
        return f"{head}\n    retraction check: {checked}"
    text = getattr(record, "text", record)          # `fail` returns a ToolOutput
    if text.startswith("error"):
        return (f"doi:{doi}: the record could not be fetched "
                f"({text.removeprefix('error: ')}); retraction status unchecked: run "
                "verify_ids before citing.")
    return text        # OpenAlex lacks it: what Crossref and doi.org say

# --- Europe PMC (keyless; PubMed/PMC/preprints) -----------------------------
def _europepmc_rows(query, n, include_preprints=True, from_year=None, to_year=None):
    """One Europe PMC search, mapped onto the common paper dict. Raises on failure.

    Preprints (SRC:PPR: bioRxiv, medRxiv, Research Square, Preprints.org and more) are
    included unless asked otherwise, and are always flagged. PMID/PMCID are carried because many Europe PMC
    records (older papers, Agricola) have no DOI to carry forward."""
    q = f"({query})"
    if not include_preprints:
        q += " AND NOT SRC:PPR"
    if from_year or to_year:
        q += f" AND PUB_YEAR:[{int(from_year or 1800)} TO {int(to_year or 3000)}]"
    url = ("https://www.ebi.ac.uk/europepmc/webservices/rest/search?"
           f"query={urllib.parse.quote(q)}&format=json&pageSize={n}&resultType=core")
    data = _get(url)
    papers = []
    for r in ((data.get("resultList") or {}).get("result") or []):
        papers.append({
            "title": r.get("title"), "doi": _norm_doi(r.get("doi") or ""),
            "pmid": r.get("pmid") or "", "pmcid": r.get("pmcid") or "",
            "year": r.get("pubYear"), "cited_by": r.get("citedByCount"),
            "venue": r.get("journalTitle") or "",
            "authors": [a.strip() for a in (r.get("authorString") or "").split(",") if a.strip()],
            "abstract": r.get("abstractText") or "",
            "preprint": r.get("source") == "PPR",
            "status": {}, "source": "europepmc"})
    return papers


# --- read_paper: fetch an open-access PDF and extract its text ----------------
def _oa_pdf_url(doi: str, work=None):
    """Resolve an open-access PDF URL for a DOI: OpenAlex locations first (from `work`
    when the record was already fetched), then Unpaywall (both keyless). Returns (url,
    failures): `failures` names each lookup that could not be completed, so "no OA copy
    is listed" and "could not check" stay distinct."""
    failures = []
    try:
        w = work if work is not None else _get(
            f"https://api.openalex.org/works/doi:{urllib.parse.quote(doi)}"
            f"?mailto={config.contact_email()}")
        if _listed_pdf(w):
            return _listed_pdf(w), []
    except Exception as e:  # noqa: BLE001
        failures.append(f"OpenAlex ({type(e).__name__}: {e})")
    try:
        up = _get(f"https://api.unpaywall.org/v2/{urllib.parse.quote(doi)}"
                  f"?email={config.contact_email()}")
        loc = up.get("best_oa_location") or {}
        if loc.get("url_for_pdf"):
            return loc["url_for_pdf"], []
    except Exception as e:  # noqa: BLE001
        failures.append(f"Unpaywall ({type(e).__name__}: {e})")
    return "", failures


def _fetch_pdf_text(doi: str, url: str, max_pages, start_page=1, work=None,
                    web_pages=False, facts=None):
    """Resolve and download a paper and extract its text page by page. Returns
    (pages, source, n_pages, first_page, error) where `pages` is a list of
    (page_number, text) and error is None on success.

    A DOI is read from the open-access PDF OpenAlex or Unpaywall lists, else from the PDF
    the publisher's article page names (doi.org, then `citation_pdf_url`). A URL may be
    a PDF or an article page naming one. With `web_pages` (the full toolset), a page that
    names no PDF is read as text, in parts of _WEB_PART characters standing for pages;
    `source` then says so."""
    url = (url or "").strip()
    doi = _norm_doi(doi or "")
    if not url and not doi:
        return None, "", 0, 0, "error: provide 'doi' or 'url'"
    note = ""
    if url:
        kind, payload, url, err = _load_paper(url, web_pages)
        if err:
            return None, url, 0, 0, err
    else:
        listed, failures = _oa_pdf_url(doi, work)
        if facts is not None:
            facts["lookups"] = failures
        kind = None
        if listed:
            kind, payload, url, err = _load_paper(listed, False)
            if err:
                return None, listed, 0, 0, err.replace("error: ", "error: the listed "
                                                       "open-access copy: ", 1)
        else:
            kind, payload, landing, err = _load_paper(f"https://doi.org/{doi}", web_pages)
            if kind:
                url = landing
                note = (" (the PDF the publisher's article page names; OpenAlex and "
                        "Unpaywall list no open-access copy)" if kind == "pdf" else "")
            elif len(failures) == 2:
                return None, "", 0, 0, ("error: could not check for an open-access PDF "
                                        f"of doi:{doi} — {'; '.join(failures)}; the "
                                        "publisher's page gave none either. This says "
                                        "nothing about whether one exists; retry later.")
            else:
                partial = (f" (the {failures[0]} lookup failed, so a copy may still exist)"
                           if failures else "")
                return None, "", 0, 0, (f"No open-access PDF is listed for doi:{doi}"
                                        f"{partial}, and the publisher's page offered none "
                                        "this server could read. read_paper without text "
                                        "gives its abstract.")
    if kind == "html":
        parts = [payload[i:i + _WEB_PART] for i in range(0, len(payload), _WEB_PART)] or [""]
        npages = len(parts)
        first = max(1, min(int(start_page or 1), npages))
        last = npages if max_pages is None else min(npages, first - 1 + int(max_pages))
        pages = [(i + 1, parts[i]) for i in range(first - 1, last)]
        return (pages, f"{url} (a web page, not a PDF: a 'page' here is a part of "
                f"{_WEB_PART:,} characters; cite the URL)", npages, first, None)
    try:
        from pypdf import PdfReader
        # pypdf logs a warning for each font it cannot fully decode (hundreds a day on a
        # busy server); the text is extracted regardless, so only its errors are kept.
        logging.getLogger("pypdf").setLevel(logging.ERROR)
    except ModuleNotFoundError:
        return None, url, 0, 0, "error: needs the 'pypdf' package (pip install pypdf)"
    try:
        reader = PdfReader(io.BytesIO(payload))
    except Exception as e:  # noqa: BLE001
        return None, url, 0, 0, f"error: could not parse PDF: {type(e).__name__}: {e}"
    npages = len(reader.pages)
    first = max(1, min(int(start_page or 1), npages or 1))
    last = npages if max_pages is None else min(npages, first - 1 + int(max_pages))
    pages = [(i + 1, reader.pages[i].extract_text() or "") for i in range(first - 1, last)]
    return pages, url + note, npages, first, None


_MAX_HITS = 100


def _read_paper(args, web_pages=False):
    """One paper. By DOI alone: its record (abstract, identifiers, retraction status from
    OpenAlex and Crossref) and whether an open-access PDF is listed, with no download.
    With `text`, `pattern` or `start_page` (or a PDF `url`): the PDF's text, or only the
    lines matching `pattern`, under a header naming the paper and its retraction status.
    One tool for one paper, so the model never picks between a lookup and a reader, and
    a passage is never read from a retracted work without saying so. Pulling a single
    figure (an N50, a '2n=', an accession) out of a paper is the same call as reading it.

    Every page is labelled and every hit carries its page number, so a claim can be cited
    to a page; `start_page` reaches text beyond the 20,000-character cap."""
    doi = _norm_doi(args.get("doi") or "")
    url = (args.get("url") or "").strip()
    pattern = args.get("pattern") or ""
    if not doi and not url:
        return "error: provide 'doi' or 'url'"
    rx, facts = None, {}
    if pattern:      # refused before any request
        try:
            rx = re.compile(pattern, re.IGNORECASE if args.get("ignore_case", True) else 0)
        except re.error as e:
            return f"error: bad regex: {e}"
    wants_text = bool(args.get("text") or pattern or args.get("start_page") or url)
    record = work = paper = None
    if doi:
        record, work, paper = _paper_record(doi, facts=facts)
        if not wants_text:
            _project_record(args, doi, record, work, paper, facts)
            if work is None:
                return record
            pdf = _listed_pdf(work)
            return record + ("\nopen-access PDF: listed (read it with text: true, or "
                             "pull lines with pattern)" if pdf else
                             "\nopen-access PDF: none listed by OpenAlex (text: true "
                             "also asks Unpaywall)")
    raw_context = args.get("context")
    context = max(0, min(int(raw_context) if raw_context is not None else (1 if rx else 0), 5))
    # A grep wants every page searched; a plain read wants a bounded dump it can afford
    # to put in context — hence the different max_pages defaults.
    pages, url, npages, first, err = _fetch_pdf_text(
        doi, url, args.get("max_pages") or (None if rx else 30),
        start_page=args.get("start_page") or 1, work=work, web_pages=web_pages, facts=facts)
    _project_text(args, doi, (record, work, paper), facts, pages, url, npages, first, err, rx,
                  context)
    header = _text_header(doi, record, paper) + "\n\n" if doi else ""
    if err:
        return err if err.startswith("error") else header + err
    if not any(text.strip() for _n, text in pages):
        return header + f"(no extractable text from {url} — likely a scanned/image PDF)"
    return header + _read_text(pages, url, npages, first, rx, pattern, context)


def _fitting(pages, npages):
    """The pages whose text fits one reply: ([(page, its block)], the page that did not)."""
    parts, used = [], 0
    for number, text in pages:
        block = f"--- page {number} of {npages} ---\n" + re.sub(r"\n{3,}", "\n\n", text).strip()
        if used + len(block) > MAX_CHARS:
            return parts, number
        parts.append((number, block))
        used += len(block) + 1
    return parts, None


def _matches(pages, rx, context):
    """Every line `rx` matches: (page, line number, the lines around it, the first's
    number), with line numbers from 1 within the page."""
    for number, text in pages:
        lines = [" ".join(line.split()) for line in text.splitlines()]
        for i, line in enumerate(lines):
            if line and rx.search(line):
                start = max(0, i - context)
                yield number, i + 1, lines[start: i + context + 1], start + 1


def _record_sources(rec, doi, record, paper, facts):
    """OpenAlex and Crossref as sources of a DOI's record; the OpenAlex reference first."""
    error = facts.get("openalex") or (
        "the record could not be fetched" if getattr(record, "is_error", False) else "")
    refs = [rec.source("OpenAlex", state="failed" if error else "answered", reason=error)]
    if facts.get("crossref"):
        refs += records.doi_sources(rec, facts["crossref"])
    return refs


def _document(rec, refs, doc_id, doi, work, paper, facts, **fields):
    """The `document` record: what the services say of the work, and `fields` of the text."""
    known = dict(paper or {"doi": doi, "status": facts.get("crossref"),
                           "title": (facts.get("crossref") or {}).get("title")})
    oa = (work or {}).get("open_access") or {}
    src = [r for r in refs if rec.answered(r)]
    rec.add("document", src, document_id=doc_id, publication=records.paper(known)
            if doi or paper else None,
            open_access=oa.get("oa_status") or ("yes" if oa.get("is_oa") else None),
            work_type=(work or {}).get("type"), abstract=known.get("abstract"),
            reference_count=len(work["referenced_works"])
            if work and isinstance(work.get("referenced_works"), list) else None,
            cited_by=packets.whole(known.get("cited_by")), **fields)


@projection
def _project_record(rec, args, doi, record, work, paper, facts):
    """read_paper by DOI alone: the work's record, or what is known of a DOI OpenAlex
    lacks."""
    rec.query("metadata", doi=doi)
    refs = _record_sources(rec, doi, record, paper, facts)
    status = (facts.get("crossref") or {}).get("status")
    found = work is not None or status in pubstatus.CHECKED | {"non_crossref"}
    tried = [attempt("id", "failed" if facts.get("openalex") else "hit" if work is not None
                     else "miss", refs[0], [doi] if work is not None else ())]
    if len(refs) > 1:
        tried.append(attempt("id", "failed" if status == "unknown" else
                             "hit" if status != "not_found" else "miss", refs[-1],
                             [doi] if status not in ("unknown", "not_found") else ()))
    rec.resolve(0, doi, tried, [doi] if found else ())
    if found:
        listed = _listed_pdf(work) if work else ""
        _document(rec, refs, f"doi:{doi}", doi, work, paper, facts,
                  access="available" if listed else "metadata", url=listed,
                  format="pdf" if listed else None,
                  gaps={} if listed else {"url": "not_available"})
    if status == "not_found":
        rec.note("doi.not_registered", "doi.org does not know this DOI: it is wrong or "
                 "fabricated.")
    elif status == "non_crossref":
        rec.note("status.not_checked", "the DOI is registered with another agency than "
                 "Crossref, so no retraction status is available here.")
    rec.page("record", int(found))


@projection
def _project_text(rec, args, doi, about, facts, pages, url, npages, first, err, rx, context):
    """read_paper's text: the document, then a passage per page read or per matching
    line, with the page (and line) each is on."""
    record, work, paper = about
    shown = packets.file_ref(url or args.get("url"))
    rec.query("matches" if rx else "pages", doi=doi, document_ref=shown or f"doi:{doi}",
              text=bool(args.get("text")) or None, pattern_ref=args.get("pattern"),
              context=context if rx else None,
              ignore_case=args.get("ignore_case", True) if rx else None, sort="page")
    refs = _record_sources(rec, doi, record, paper, facts) if doi else []
    for failure in facts.get("lookups") or ():
        name, _, why = failure.partition(" (")
        refs.append(rec.source("Unpaywall" if name == "Unpaywall" else "OpenAlex locations",
                               state="failed", reason=why.rstrip(")")))
    doc_id = f"doi:{doi}" if doi else shown
    if err:
        if err.startswith("error"):
            rec.source("Publisher document", shown or None, state="failed",
                       reason=err.removeprefix("error: "))
            return
        _document(rec, refs, doc_id, doi, work, paper, facts, access="unavailable")
        rec.note("document.no_open_copy", "no open-access copy this server could read is "
                 "listed: that says nothing of what the paper reports.")
        rec.page("record", 1)
        return
    src = rec.source("Publisher document", shown, retrieved_at=packets.now())
    web = "(a web page" in url
    readable = any(text.strip() for _n, text in pages)
    link = re.match(r"https?://\S+", url or "")
    _document(rec, [*refs, src], doc_id, doi, work, paper, facts, page_count=npages,
              access="available" if readable else "no_text", format="html" if web else "pdf",
              url=link.group(0).split("?")[0] if link else None)
    if web:
        rec.note("document.web_page", "the source is a web page: a page here is a part of its "
                 "text, not a page to cite.")
    if not readable:
        rec.note("document.no_text", "no text could be extracted: likely a scanned document.")
        rec.page("record", 1)
        return
    if rx is None:
        blocks, stopped = _fitting(pages, npages)
        texts = dict(pages)
        if not blocks:                             # one page longer than a whole reply
            blocks = [(first, texts[first])]
            rec.note("passage.truncated", f"page {first} is longer than one result: its "
                     "text is cut.")
            stopped = first + 1 if first < npages else None
        for number, _block in blocks:
            text = re.sub(r"\n{3,}", "\n\n", texts[number]).strip()[:MAX_CHARS]
            if text:
                rec.add("passage", src, locator=f"page {number}", document_id=doc_id,
                        page=number, role="body", text=text)
        last = blocks[-1][0]
        if stopped or last < npages:
            rec.note("document.continues", f"pages {first} to {last} of {npages}: continue "
                     f"with start_page={last + 1}.", "info")
        rec.page("record", end="exhausted" if first == 1 and last == npages else "capped")
        return
    total = 0
    for number, line, window, start in _matches(pages, rx, context):
        total += 1
        if total <= _MAX_HITS:
            rec.add("passage", src, locator=f"page {number} line {line}", document_id=doc_id,
                    page=number, line_start=start, line_end=start + len(window) - 1,
                    role="match", text="\n".join(window))
    searched = pages[-1][0]
    if first > 1 or searched < npages:
        rec.note("document.partly_searched", f"pages {first} to {searched} of {npages} were "
                 "searched.")
    rec.page("record", total + 1)


def _read_text(pages, url, npages, first, rx, pattern, context) -> str:
    """The text of the pages read, or the lines matching `rx`, capped and paged."""
    if rx is None:
        parts, stopped_at = _fitting(pages, npages)
        if stopped_at == first:
            # A single page longer than the cap: hard-cut it and point at the next page.
            more = (f"\n[continue with start_page={first + 1}]" if first < npages else "")
            return (f"[page {first} of {npages}, truncated] source: {url}\n\n"
                    + _cap(pages[0][1]) + more)
        last_shown = stopped_at - 1 if stopped_at else pages[-1][0]
        head = f"[pages {first}–{last_shown} of {npages}] source: {url}\n\n"
        tail = (f"\n\n[stopped before page {stopped_at} to stay under {MAX_CHARS:,} "
                f"characters — continue with start_page={stopped_at}]" if stopped_at else "")
        return head + "\n".join(block for _n, block in parts) + tail
    hits, total = [], 0
    for number, _line, window, _start in _matches(pages, rx, context):
        total += 1
        if len(hits) < _MAX_HITS:
            hits.append(f"p.{number}: " + " ⏎ ".join(x[:200] for x in window if x))
    if not hits:
        return (f"No matches for /{pattern}/ in {url} (searched pages {first}–"
                f"{pages[-1][0]} of {npages}).")
    shown = count_phrase(len(hits), total, "match(es)")
    return _cap(f"{shown} for /{pattern}/ in {url} (pages {first}–{pages[-1][0]} of "
                f"{npages}; ⏎ joins adjacent lines):\n" + "\n".join(hits))


# --- aggregator: fan out + dedupe by DOI ------------------------------------
# Ask each source for this many times `max_results`, then return only `max_results`.
# Fetching exactly n per source and truncating the merged list to n discarded almost
# everything the second source contributed (measured: 9-10 of every 10 Crossref hits
# never survived the cut), which made the aggregate no broader than a single source —
# the whole point of merging. Fetching wider gives the dedupe something to work on.
_FANOUT = 3
_FANOUT_CAP = 60


def _crossref_row(it, source, date_key="issued"):
    """Map one Crossref `items` entry onto the common paper dict. `date_key` differs by
    record type: journal articles carry `issued`, preprints `posted`. Search items carry
    `updated-by`, so retraction notices are read here at no extra cost."""
    dated = ((it.get(date_key) or it.get("created") or {}).get("date-parts") or [[None]])[0][0]
    return {"title": _clean_abstract((it.get("title") or ["(untitled)"])[0]),
            "doi": _norm_doi(it.get("DOI") or ""), "year": dated,
            "cited_by": it.get("is-referenced-by-count"),
            "venue": (it.get("container-title") or [None])[0] or source,
            "authors": [f"{x.get('given','')} {x.get('family','')}".strip()
                        for x in (it.get("author") or [])],
            "abstract": _clean_abstract(it.get("abstract") or ""),
            "preprint": it.get("type") == "posted-content",
            "status": pubstatus.from_crossref(it), "source": source}


# Reciprocal rank fusion (Cormack, Clarke & Büttcher 2009): score = sum over sources of
# 1 / (K + rank). K=60 is the published default; it rewards agreement between sources
# without letting one source's top hit dominate.
_RRF_K = 60


def _paper_key(p) -> str:
    """Identity for merging across sources: DOI, else PMID, else a normalised title."""
    if p.get("doi"):
        return "doi:" + p["doi"]
    if p.get("pmid"):
        return "pmid:" + str(p["pmid"])
    title = re.sub(r"[^a-z0-9]+", " ", (p.get("title") or "").lower()).strip()
    return "title:" + title[:80] if title else ""


def _merge_paper(old, new):
    if old is None:
        merged = dict(new)
        merged["sources"] = [new["source"]]
        return merged
    for key, value in new.items():
        if key not in ("source", "status", "preprint") and value and not old.get(key):
            old[key] = value
    old["sources"].append(new["source"])
    old["status"] = pubstatus.merge(old.get("status") or {}, new.get("status") or {})
    old["preprint"] = bool(old.get("preprint") or new.get("preprint"))
    return old


def _fuse(ranked):
    """`ranked` is [(source, [paper, ...]), ...], each list in that source's own order."""
    scores, rows = {}, {}
    for _source, papers in ranked:
        seen_here = set()
        for rank, paper in enumerate(papers, 1):
            key = _paper_key(paper)
            if not key or key in seen_here:
                continue
            seen_here.add(key)
            scores[key] = scores.get(key, 0.0) + 1.0 / (_RRF_K + rank)
            rows[key] = _merge_paper(rows.get(key), paper)
            rows[key].setdefault("ranks", []).append((_source, rank))
    return [rows[k] for k in sorted(scores, key=lambda k: (-scores[k], k))]


# Europe PMC's search fields (europepmc.org/searchsyntax). A query written with them is
# meant for Europe PMC: OpenAlex and Crossref would read 'SRC:AGR' or 'AUTH:"Smith J"'
# as words and add noise, so such a query goes to Europe PMC alone. Field names only in
# capitals, as Europe PMC documents them, so prose such as "Note: drought" stays plain.
_EPMC_FIELDS = (
    "ABSTRACT", "ACCESSION_ID", "ACCESSION_TYPE", "AFF", "AUTH", "AUTHORID", "CHEBI",
    "CHEM", "DISEASE", "DOI", "EXT_ID", "FIRST_PDATE", "GENE_PROTEIN", "GO", "GRANT_AGENCY",
    "GRANT_ID", "HAS_ABSTRACT", "HAS_FT", "HAS_PDF", "IN_EPMC", "IN_PMC", "ISSN", "JOURNAL",
    "KW", "LANG", "MESH", "OPEN_ACCESS", "ORGANISM", "PMCID", "PUB_TYPE", "PUB_YEAR", "SRC",
    "TITLE", "TITLE_ABS")
_EPMC_FIELD_RE = re.compile(r"(?<![A-Za-z_])(?:" + "|".join(_EPMC_FIELDS) + r"):")


@projection
def _project_works(rec, args, query, fielded, include_preprints, summary, ranked, n):
    """paper_search: one record per work, with its rank in every source that returned it."""
    rec.query("fielded" if fielded else "fused", query=query,
              include_preprints=include_preprints, from_year=args.get("from_year"),
              to_year=args.get("to_year"),
              sort="source rank" if fielded else "reciprocal rank fusion")
    refs = {r.name: rec.source(r.name, state="answered" if r.ok else "failed",
                               reason=r.error, retrieved_at=packets.now())
            for r in summary.reports}
    merged = _fuse([(name, [dict(p) for p in papers]) for name, papers in ranked])
    unchecked = 0
    for rank, paper in enumerate(merged[:n], 1):
        notice = records.paper(paper)
        unchecked += notice["notice"] == "not_checked"
        rec.add("work", [refs[name] for name, _r in paper["ranks"]], publication=notice,
                rank=rank, ranks=[{"source_ref": refs[name], "rank": r}
                                  for name, r in paper["ranks"]],
                abstract=paper.get("abstract"), cited_by=packets.whole(paper.get("cited_by")))
    if unchecked:
        rec.note("status.not_checked", f"{unchecked} work(s) came only from a source that "
                 "gives no retraction status: verify them before citing.")
    rec.page("work", end="capped" if len(merged) > n else "unknown")


def _paper_search(args):
    """OpenAlex + Crossref + Europe PMC in parallel, fused by reciprocal rank, with each
    source's outcome reported so a partial answer is labelled partial and a total outage
    is an error rather than 'No results.' A query in Europe PMC's field syntax goes to
    Europe PMC alone. Preprints are included and flagged unless include_preprints is
    false: Europe PMC indexes bioRxiv, medRxiv and the other servers within a day."""
    from .results import SourceReport, SourceSummary, fail
    query = args.get("query") or ""
    if not query:
        return "error: missing 'query'"
    n = min(int(args.get("max_results") or 8), 20)
    wide = min(n * _FANOUT, _FANOUT_CAP)
    include_preprints = args.get("include_preprints") is not False
    fielded = bool(_EPMC_FIELD_RE.search(query))
    # Year bounds. Each API spells this differently, so build the fragments once rather
    # than filtering after the fact -- post-filtering would silently shrink the page and
    # make `max_results` mean something different when a year is given.
    from_year, to_year = args.get("from_year"), args.get("to_year")
    oa_filter, cr_filter = [], []
    if from_year:
        oa_filter.append(f"from_publication_date:{int(from_year)}-01-01")
        cr_filter.append(f"from-pub-date:{int(from_year)}-01-01")
    if to_year:
        oa_filter.append(f"to_publication_date:{int(to_year)}-12-31")
        cr_filter.append(f"until-pub-date:{int(to_year)}-12-31")
    oa_q = "&filter=" + urllib.parse.quote(",".join(oa_filter)) if oa_filter else ""
    cr_q = "&filter=" + urllib.parse.quote(",".join(cr_filter)) if cr_filter else ""
    q = urllib.parse.quote(query)
    mail = config.contact_email()

    def openalex():
        data = _get(f"https://api.openalex.org/works?search={q}&per-page={wide}{oa_q}"
                    f"&mailto={mail}")
        return [_openalex_paper(w) for w in data.get("results", [])]

    def crossref():
        data = _get(f"https://api.crossref.org/works?query={q}&rows={wide}{cr_q}"
                    f"&mailto={mail}")
        return [_crossref_row(it, "crossref") for it in (data.get("message") or {}).get("items", [])]

    def europepmc():
        return _europepmc_rows(query, wide, include_preprints, from_year, to_year)

    # Preprints come from all three sources, flagged in every row; a caller who wants
    # peer-reviewed work only gets them dropped everywhere, not just from Europe PMC.
    # (bioRxiv and medRxiv were once fetched from Crossref as Cold Spring Harbor's
    # posted-content; openRxiv registers them now, and Europe PMC covers them.)
    jobs = ([("Europe PMC", europepmc)] if fielded else
            [("OpenAlex", openalex), ("Crossref", crossref), ("Europe PMC", europepmc)])
    summary, ranked = SourceSummary(), []
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = [(name, pool.submit(fn)) for name, fn in jobs]
        for name, future in futures:
            try:
                papers = future.result()
            except Exception as e:  # noqa: BLE001 - reported per source, never swallowed
                summary.add(SourceReport.failed(name, e))
                continue
            if not include_preprints:
                papers = [p for p in papers if not p.get("preprint")]
            summary.add(SourceReport(name, hits=len(papers)))
            ranked.append((name, papers))
    _project_works(args, query, fielded, include_preprints, summary, ranked, n)
    if summary.all_failed():
        return fail(summary.failure_text("paper search"))
    merged = _fuse(ranked)
    shown = merged[:n]
    if not shown:
        body = ("No results for this query from "
                + ", ".join(r.name for r in summary.answered) + " (each search ran).")
    else:
        body = _fmt(shown)
    unchecked = sum(1 for p in shown if not (p.get("status") or {}).get("checked"))
    lines = [summary.header(), body, "",
             f"({len(merged)} unique across sources; {summary.footer()})"]
    if fielded:
        lines.append("Europe PMC field query: searched Europe PMC alone, since OpenAlex "
                     "and Crossref cannot read field syntax.")
    if unchecked:
        lines.append(f"{unchecked} result(s) above came only from Europe PMC, so their "
                     "retraction status was not checked — run verify_ids (or "
                     "read_paper) before citing them.")
    return "\n".join(line for line in lines if line is not None).lstrip("\n")


def _mk(name, description, params, sync_fn, read_only=True):
    async def run(a, _f=sync_fn):
        return await asyncio.to_thread(_f, a)
    return Tool(name=name, description=description, parameters=params,
                read_only=read_only, run=run)


def literature_tools(web_pages: bool = False) -> list:
    """The literature tools, read_paper and paper_search (both read-only). `web_pages`
    (the full toolset) lets read_paper read a web page that names no PDF as text; without it,
    read_paper returns only PDFs, so the public server is never a general web fetch."""
    from functools import partial
    if web_pages:
        url_doc = ("Any http(s) URL: a PDF; an article page, read as the PDF it names "
                   "(citation_pdf_url); or any other web page, read as text.")
        url_line = ("A url may be any web page: one that names its PDF (as article pages "
                    "do for indexers) is read as that PDF, any other as text. ")
    else:
        url_doc = ("A paper's PDF, or its article page on any site, read as the PDF the "
                   "page names (citation_pdf_url). Other web pages are refused.")
        url_line = ("A url may be a PDF or a paper's article page from any source, which "
                    "is read as the PDF it names; nothing but a PDF is returned. ")
    q = {"query": {"type": "string",
                   "description": "Natural-language topic or keywords to search for."}}
    tools = [
        _mk("read_paper",
            "One paper by DOI: its record (full abstract, DOI/PMID/PMCID, type, "
            "citation count, retraction status from OpenAlex and Crossref) and whether "
            "an open-access PDF is listed. A DOI OpenAlex lacks is checked at Crossref "
            "and doi.org, so 'does not exist' and 'not indexed' stay distinct. Every "
            "LIS publication_doi, and each DOI lis_files lists to cite, can be looked up "
            "here. With text: true (or a url), the full text, labelled by page (cite "
            "passages as p. N), up to 30 pages; a capped read names the start_page to "
            "continue from. A DOI is read from the open-access copy OpenAlex or "
            "Unpaywall lists, else from the PDF its publisher's page names. " + url_line +
            "With pattern (a regex), only matching lines, "
            "with page and context, from every page: the way to pull one figure or "
            "table. Each read starts with the paper's retraction status. Image-only "
            "PDFs yield no text.",
            {"type": "object",
             "properties": {"doi": {"type": "string",
                                    "description": "DOI, with or without the "
                                                   "https://doi.org/ prefix."},
                            "text": {"type": "boolean",
                                     "description": "Read the open-access full text "
                                                    "(default: false, the record only)."},
                            "url": {"type": "string",
                                    "description": url_doc + " To read without a DOI."},
                            "pattern": {"type": "string",
                                        "description": "Regex; return only matching "
                                                       "lines (implies text)."},
                            "ignore_case": {"type": "boolean",
                                            "description": "Case-insensitive pattern "
                                                           "(default: true)."},
                            "max_pages": {"type": "integer",
                                          "description": "Page cap (default 30, or all "
                                                         "pages with a pattern)"},
                            "start_page": {"type": "integer",
                                           "description": "First page to read, 1-based "
                                                          "(default 1). Use the page a "
                                                          "capped read stopped at."},
                            "context": {"type": "integer",
                                        "description": "Lines of context around each "
                                                       "pattern hit, 0-5 (default 1)."}}},
            partial(_read_paper, web_pages=web_pages)),
        _mk("paper_search",
            "Literature search over OpenAlex, Crossref and Europe PMC (PubMed, PMC, "
            "Agricola, preprints) in parallel, merged by rank and de-duplicated by "
            "DOI/PMID. Hits are flagged RETRACTED, EXPRESSION OF CONCERN or PREPRINT "
            "(unreviewed: say so when citing one); the footer gives each source's "
            "outcome, and a PARTIAL RESULTS header means a source failed. Europe PMC "
            "field syntax (SRC:AGR for Agricola, AUTH:, JOURNAL:, MESH:) searches "
            "Europe PMC alone. Hits found only by Europe PMC have unchecked retraction "
            "status: run them through verify_ids before citing.",
            {"type": "object",
             "properties": {**q,
                            "max_results": {"type": "integer",
                                            "description": "Max hits to return, 1–20 "
                                                           "(default 8)."},
                            "from_year": {
                                "type": "integer",
                                "description": "Earliest publication year (inclusive)."},
                            "to_year": {
                                "type": "integer",
                                "description": "Latest publication year (inclusive)."},
                            "include_preprints": {
                                "type": "boolean",
                                "description": "false for peer-reviewed work only "
                                               "(default: true; preprints are "
                                               "flagged)."}},
             "required": ["query"]}, _paper_search),
    ]
    return tools
