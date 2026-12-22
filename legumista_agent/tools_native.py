#!/usr/bin/env python3
"""Native, in-package research tools — so the pipeline needs no MCP servers.

Everything here is implemented in Python against **keyless** public APIs (OpenAlex,
Crossref, Europe PMC, Unpaywall) and the NCBI CLIs. There is no general web search or
URL fetch: the server reaches only these named services, and `read_paper` reads
open-access PDFs itself. Each tool returns a compact text result for the model, and blocking
work is offloaded with `asyncio.to_thread` so it never stalls the agent's event loop.
"""
import asyncio
import io
import ipaddress
import json
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import config

from .results import count_phrase
from .tool import Tool

MAX_CHARS = int(os.environ.get("LEGUMISTA_TOOL_MAX_CHARS", "20000"))
HTTP_TIMEOUT = int(os.environ.get("LEGUMISTA_TOOL_HTTP_TIMEOUT", "30"))
GET_MAX_BYTES = int(os.environ.get("LEGUMISTA_TOOL_GET_MAX_BYTES", str(40_000_000)))


def _cap(text: str) -> str:
    return text if len(text) <= MAX_CHARS else text[:MAX_CHARS] + f"\n… [truncated to {MAX_CHARS} chars]"


# --- SSRF guard: only fetch public http(s) hosts, and re-check every redirect ---
# Model-supplied URLs (read_paper, and the scholarly APIs)
# must never be turned into requests against loopback, link-local (incl. the cloud
# metadata endpoint 169.254.169.254), or private/RFC-1918 addresses. We resolve the
# host up front and reject blocked targets, then follow redirects through a handler
# that re-validates each hop (a public URL can 302 to http://169.254.169.254/).
class BlockedURLError(Exception):
    """Raised when a URL resolves to a disallowed scheme/host/address."""


# NAT64's well-known prefix carries an IPv4 address in its low 32 bits. Python counts
# 64:ff9b::/96 as global, so `64:ff9b::a9fe:a9fe` — the metadata endpoint, on a NAT64
# network — would pass an is_global test unless it is unwrapped first.
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _ip_is_blocked(ip_str: str) -> bool:
    """True unless `ip_str` is a public unicast address.

    An allowlist (`is_global`) rather than a list of private ranges: the ranges are not
    all "private" — 100.64.0.0/10 (shared address space) holds Alibaba Cloud's metadata
    service and Tailscale's addresses, and is_private misses it. The named checks stay
    as a second net. IPv4 addresses embedded in IPv6 (mapped, NAT64, 6to4) are judged
    as the IPv4 address they reach."""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True                       # unparseable (or a scoped fe80::1%eth0) -> refuse
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif ip.sixtofour is not None:
            ip = ip.sixtofour
    return bool(not ip.is_global or ip.is_loopback or ip.is_link_local or ip.is_private
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified)


def _validate_url(url: str) -> None:
    """Raise BlockedURLError unless `url` is a public http(s) target."""
    parsed = urllib.parse.urlparse(url or "")
    if parsed.scheme not in ("http", "https"):
        raise BlockedURLError(f"refusing non-http(s) URL scheme: {parsed.scheme or '(none)'!r}")
    host = parsed.hostname
    if not host:
        raise BlockedURLError("URL has no host")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise BlockedURLError(f"cannot resolve host {host!r}: {e}")
    for info in infos:
        if _ip_is_blocked(info[4][0]):
            raise BlockedURLError(
                f"refusing to fetch private/loopback/link-local address ({host} -> {info[4][0]})")


class _GuardedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_url(newurl)             # re-validate before following the hop
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_GUARDED_OPENER = urllib.request.build_opener(_GuardedRedirectHandler)


def _open_guarded(req: urllib.request.Request, timeout: int):
    """urlopen `req` through the SSRF guard (validates the URL + every redirect)."""
    _validate_url(req.full_url)
    return _GUARDED_OPENER.open(req, timeout=timeout)


# --- workspace sandbox: local file tools may only touch config.WORKSPACE ---------
_SECRET_RE = re.compile(
    r"(?i)(^\.env$|^\.env\.|secret|credential|password|\.pem$|\.key$|"
    r"id_rsa|id_dsa|id_ecdsa|id_ed25519|\.pgpass$|\.htpasswd$|\.netrc$)")


def _is_sensitive(realpath: str) -> bool:
    """True if any path component is a dotfile/dotdir or the basename looks secret."""
    root = os.path.realpath(config.WORKSPACE)
    rel = os.path.relpath(realpath, root)
    # `relpath` yields a bare "." only when realpath IS the workspace root; that
    # current-dir marker is not a hidden component, so don't treat it as one (it's
    # what made a default-path `grep`/`read` of the workspace root refuse itself).
    for comp in rel.split(os.sep):
        if comp and comp not in ("..", ".") and comp.startswith("."):
            return True
    return bool(_SECRET_RE.search(os.path.basename(realpath)))


def _is_server_state(realpath: str) -> bool:
    """True for the server's own state: the pinned catalog and the cache directory (the
    downloaded catalog, its metadata, htslib's scratch space). Either may sit inside the
    workspace if an operator points them there, and a tool that could overwrite them
    could change what every later call is told, so no tool may address them at all."""
    from . import catalog_source, tools_catalog   # lazy: both import this module

    if tools_catalog.CATALOG_PATH and realpath == os.path.realpath(tools_catalog.CATALOG_PATH):
        return True
    cache = os.path.realpath(catalog_source.cache_dir())
    return realpath == cache or realpath.startswith(cache + os.sep)


def _sandbox_path(path: str):
    """Resolve `path` (absolute, or relative to WORKSPACE) inside the project
    workspace. Returns (realpath, None) if allowed, else (None, error_string)."""
    if not path:
        return None, "error: missing 'path'"
    root = os.path.realpath(config.WORKSPACE)
    base = path if os.path.isabs(path) else os.path.join(root, path)
    rp = os.path.realpath(base)
    if rp != root and not rp.startswith(root + os.sep):
        return None, (f"error: refused — '{path}' is outside the project workspace "
                      f"({root}); only files under the workspace may be read")
    if _is_sensitive(rp):
        return None, f"error: refused — '{path}' is a dotfile or secret-like file"
    if _is_server_state(rp):
        return None, f"error: refused — '{path}' is the server's own catalog or cache"
    return rp, None


def _get(url: str, accept: str = "application/json"):
    req = urllib.request.Request(url, headers={"User-Agent": config.user_agent(mailto=True),
                                               "Accept": accept})
    with _open_guarded(req, HTTP_TIMEOUT) as resp:
        raw = resp.read(GET_MAX_BYTES).decode("utf-8", "replace")
    return json.loads(raw) if "json" in accept else raw


def _get_bytes(url: str, limit: int = 40_000_000) -> bytes:
    """Fetch a URL as raw bytes (for PDFs), size-capped."""
    req = urllib.request.Request(url, headers={"User-Agent": config.user_agent(mailto=True),
                                               "Accept": "*/*"})
    with _open_guarded(req, HTTP_TIMEOUT) as resp:
        return resp.read(limit)


def _get_doc(url: str, limit: int = 40_000_000):
    """Fetch a paper's URL: (bytes, the URL it ended at after redirects, Content-Type)."""
    req = urllib.request.Request(url, headers={
        "User-Agent": config.user_agent(mailto=True),
        "Accept": "application/pdf,text/html;q=0.9,*/*;q=0.5"})
    with _open_guarded(req, HTTP_TIMEOUT) as resp:
        return resp.read(limit), resp.geturl(), resp.headers.get("Content-Type", "")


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
    from . import pubstatus  # lazy: pubstatus imports this module's _get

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
    from . import pubstatus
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


def _paper_record(doi: str):
    """One work's record: full abstract, identifiers, work type, open-access status, and
    retraction status from BOTH OpenAlex and Crossref. Returns (text, work, paper): the
    record as the model reads it, the OpenAlex work (None when OpenAlex lacks the DOI or
    could not be reached), and the paper dict with its merged status (None likewise).
    `text` is an error (`fail`) only when OpenAlex could not be asked; a DOI it lacks is
    an answer about the DOI."""
    from . import pubstatus
    from .results import fail
    try:
        w = _get(f"https://api.openalex.org/works/doi:{urllib.parse.quote(doi)}"
                 f"?mailto={config.contact_email()}")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            crossref = pubstatus.check_doi(doi)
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
        return fail(f"OpenAlex lookup failed: HTTP {e.code}"), None, None
    except Exception as e:  # noqa: BLE001
        return fail(f"OpenAlex lookup failed: {type(e).__name__}: {e}"), None, None
    p = _openalex_paper(w)
    p["doi"] = p["doi"] or doi
    crossref = pubstatus.check_doi(doi)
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
            "authors": [a.strip() for a in (r.get("authorString") or "").split(",")[:8] if a.strip()],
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
                    web_pages=False):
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
    rx = None
    if pattern:      # refused before any request
        try:
            rx = re.compile(pattern, re.IGNORECASE if args.get("ignore_case", True) else 0)
        except re.error as e:
            return f"error: bad regex: {e}"
    wants_text = bool(args.get("text") or pattern or args.get("start_page") or url)
    record = work = paper = None
    if doi:
        record, work, paper = _paper_record(doi)
        if not wants_text:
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
        start_page=args.get("start_page") or 1, work=work, web_pages=web_pages)
    header = _text_header(doi, record, paper) + "\n\n" if doi else ""
    if err:
        return err if err.startswith("error") else header + err
    if not any(text.strip() for _n, text in pages):
        return header + f"(no extractable text from {url} — likely a scanned/image PDF)"
    return header + _read_text(pages, url, npages, first, rx, pattern, context)


def _read_text(pages, url, npages, first, rx, pattern, context) -> str:
    """The text of the pages read, or the lines matching `rx`, capped and paged."""
    if rx is None:
        parts, used, stopped_at = [], 0, None
        for number, text in pages:
            block = f"--- page {number} of {npages} ---\n" + re.sub(r"\n{3,}", "\n\n", text).strip()
            if used + len(block) > MAX_CHARS:
                stopped_at = number
                break
            parts.append(block)
            used += len(block) + 1
        if stopped_at == first:
            # A single page longer than the cap: hard-cut it and point at the next page.
            more = (f"\n[continue with start_page={first + 1}]" if first < npages else "")
            return (f"[page {first} of {npages}, truncated] source: {url}\n\n"
                    + _cap(pages[0][1]) + more)
        last_shown = stopped_at - 1 if stopped_at else pages[-1][0]
        head = f"[pages {first}–{last_shown} of {npages}] source: {url}\n\n"
        tail = (f"\n\n[stopped before page {stopped_at} to stay under {MAX_CHARS:,} "
                f"characters — continue with start_page={stopped_at}]" if stopped_at else "")
        return head + "\n".join(parts) + tail
    hits, total = [], 0
    for number, text in pages:
        lines = [" ".join(line.split()) for line in text.splitlines()]
        for i, line in enumerate(lines):
            if not (line and rx.search(line)):
                continue
            total += 1
            if len(hits) < _MAX_HITS:
                window = [x for x in lines[max(0, i - context): i + context + 1] if x]
                hits.append(f"p.{number}: " + " ⏎ ".join(x[:200] for x in window))
    if not hits:
        return (f"No matches for /{pattern}/ in {url} (searched pages {first}–"
                f"{pages[-1][0]} of {npages}).")
    shown = count_phrase(len(hits), total, "match(es)")
    return _cap(f"{shown} for /{pattern}/ in {url} (pages {first}–{pages[-1][0]} of "
                f"{npages}; ⏎ joins adjacent lines):\n" + "\n".join(hits))


# --- NCBI Datasets CLI (genomes/taxonomy/genes) ------------------------------
def _ncbi_env() -> dict:
    """The environment the NCBI programs run in: the server's, with EDirect's `EMAIL` set
    to LEGUMISTA_CONTACT_EMAIL, else an `EMAIL` the operator already set, else the
    obviously fake default. Never left unset, which would send user@host."""
    email = (os.environ.get("LEGUMISTA_CONTACT_EMAIL") or os.environ.get("EMAIL")
             or config.contact_email())
    return {**os.environ, "EMAIL": email}


def _exec(argv: list, stdin: bytes = None, timeout: int = 90) -> subprocess.CompletedProcess:
    """`subprocess.run` for the NCBI CLIs, with two differences that matter for EDirect.

    stdin is /dev/null unless bytes are piped: EDirect `cat`s a non-terminal stdin, and
    the inherited one is the MCP client's pipe under stdio. And the CLI runs in its own
    process group, killed whole on timeout: EDirect is bash running curl loops, and
    killing only the script leaves them fetching (and holding our output pipe).

    EDirect also sends NCBI a contact address with every request, and without `EMAIL`
    it builds one from the username and the host name. It gets the address the
    scholarly APIs get instead (`_ncbi_env`)."""
    p = subprocess.Popen(argv, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         start_new_session=True, env=_ncbi_env())
    try:
        out, err = p.communicate(stdin, timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass        # the whole group exited between the timeout and the kill
        p.communicate()
        raise
    return subprocess.CompletedProcess(argv, p.returncode, out, err)


def _run_cli(argv: list, stdin: bytes = None, timeout: int = 90) -> str:
    """Run a local CLI (no shell — argv list) and return capped stdout, or an error."""
    try:
        p = _exec(argv, stdin, timeout)
    except FileNotFoundError:
        return f"error: '{argv[0]}' is not installed on this machine."
    except subprocess.TimeoutExpired:
        return f"error: '{argv[0]}' timed out after {timeout}s."
    out = p.stdout.decode("utf-8", "replace").strip()
    err = p.stderr.decode("utf-8", "replace").strip()
    if p.returncode != 0 and not out:
        return f"[exit {p.returncode}] {err or '(no output)'}"
    return _cap(out + (f"\n[stderr] {err}" if err else "")) or "(empty output)"


def _cli_raw(argv: list, stdin: bytes = None, timeout: int = 120):
    """Run a local CLI; return (stdout_text, error_message_or_None) — raw stdout for
    callers that need to parse it (unlike _run_cli, which caps and formats)."""
    if shutil.which(argv[0]) is None:
        return None, f"__missing__{argv[0]}"
    try:
        p = _exec(argv, stdin, timeout)
    except subprocess.TimeoutExpired:
        return None, f"error: '{argv[0]}' timed out after {timeout}s."
    out = p.stdout.decode("utf-8", "replace")
    err = p.stderr.decode("utf-8", "replace").strip()
    if p.returncode != 0 and not out.strip():
        return None, f"[{argv[0]} exit {p.returncode}] {err or '(no output)'}"
    return out, None


# --- NCBI: `datasets` and EDirect -------------------------------------------------------
# Each tool is served only where its programs are installed (`ncbi_programs_installed`),
# so neither its description nor its replies need to say what to do when one is missing.
NCBI_PROGRAMS = {"ncbi_datasets": ("datasets",),
                 "ncbi_entrez": ("esearch", "efetch", "esummary")}


def ncbi_programs_installed(tool: str) -> bool:
    return all(shutil.which(p) for p in NCBI_PROGRAMS[tool])


def _missing(tool: str) -> str:
    """Only reached if a program vanished after the server started."""
    return f"error: {tool} is unavailable on this server: do not retry; use another route."


# `datasets` subcommands that only READ from NCBI. `download`/`rehydrate` write files
# to disk, so they are blocked to keep this tool genuinely read-only.
_DATASETS_READONLY = {"summary", "taxonomy", "version"}
# A notice `datasets` prints on stderr whenever NCBI has released a newer client: it says
# nothing about the result, and the model would read it as something to act on.
_DATASETS_NAG = re.compile(r"^New version of client .*$\n?", re.M)


def _datasets(argv: list):
    """Run `datasets`; (stdout, error_or_None) with the upgrade notice removed."""
    out, err = _cli_raw(["datasets", *argv])
    if err and err.startswith("__missing__"):
        return None, _missing("ncbi_datasets")
    if err:
        err = _DATASETS_NAG.sub("", err).strip()
    return out, err


def _ncbi_datasets(args) -> str:
    """NCBI's `datasets` program. With `taxon`, the public genome assemblies for it as a
    ranked table; with `args`, the program itself, read-only subcommands only. `args`
    that ask for a taxon's genomes get the same table: the raw JSON for that question
    overruns the character cap within one or two assemblies, without saying how many
    there were."""
    argv = args.get("args")
    taxon = (args.get("taxon") or "").strip()
    if argv in (None, []) and taxon:
        return _assembly_table(taxon, [])
    if not isinstance(argv, list) or not argv:
        return ('error: pass "taxon" (e.g. "Glycine max") for its genome assemblies, or '
                '"args" as a list, e.g. ["summary","gene","symbol","FT2a","--taxon",'
                '"Glycine max"]')
    argv = [str(a) for a in argv]
    sub = argv[0].strip().lower()
    if sub not in _DATASETS_READONLY:
        return (f"error: subcommand '{sub}' is not permitted (this tool is read-only). "
                f"Allowed: {', '.join(sorted(_DATASETS_READONLY))}. "
                "Writing/downloading (e.g. 'download', 'rehydrate') is disabled.")
    if [a.lower() for a in argv[:3]] == ["summary", "genome", "taxon"] and len(argv) > 3:
        table = _assembly_table(argv[3], [a for a in argv[4:] if a != "--as-json-lines"],
                                fall_back=True)
        if table is not None:
            return table
    out, err = _datasets(argv)
    if err and out is None:
        return err
    return _records(out, "record(s)")


def _records(out: str, noun: str) -> str:
    """Raw program output, cut on whole lines (one JSON record each, for json-lines) so
    no record arrives half-read, with how many were shown of how many."""
    lines = [line for line in (out or "").splitlines() if line.strip()]
    if not lines:
        return "(empty output)"
    if not lines[0].lstrip().startswith("{") or len(lines) == 1:
        return _cap("\n".join(lines))
    kept, used = [], 0
    for line in lines:
        if used + len(line) + 1 > MAX_CHARS:
            break
        kept.append(line)
        used += len(line) + 1
    if not kept:
        return (f"showing part of 1 of {len(lines)} {noun} (one record exceeds "
                f"{MAX_CHARS:,} characters; narrow the query):\n" + _cap(lines[0]))
    more = ("" if len(kept) == len(lines)
            else " (the rest exceed the character cap; narrow the query)")
    return f"{count_phrase(len(kept), len(lines), noun)}{more}:\n" + "\n".join(kept)


def _first_bioproject(ai: dict) -> str:
    if ai.get("bioproject_accession"):
        return ai["bioproject_accession"]
    for lin in (ai.get("bioproject_lineage") or []):
        for bp in (lin.get("bioprojects") or []):
            if bp.get("accession"):
                return bp["accession"]
    return ""


_ASSEMBLY_ROWS = 50
_LEVEL_RANK = {"Complete Genome": 0, "Chromosome": 1, "Scaffold": 2, "Contig": 3}


def _assembly_table(taxon: str, flags: list, fall_back: bool = False):
    """'What genome assemblies does NCBI hold for this taxon?': `datasets summary genome
    taxon` as a table, most complete first, counted in full. `flags` (e.g. --reference)
    pass through. With `fall_back`, output that is not assembly records returns None,
    so the caller can show it raw instead."""
    taxon = taxon.strip()
    out, err = _datasets(["summary", "genome", "taxon", taxon, *flags, "--as-json-lines"])
    if err and out is None:
        low = err.lower()
        if "no genome data" in low or "no assemblies" in low or "no records" in low:
            return (f"No genome assemblies are currently available in NCBI for "
                    f"taxon '{taxon}' (the name resolves, but no genome data exists).")
        return err
    rows = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(r, dict) or "accession" not in r:
            continue
        ai = r.get("assembly_info") or {}
        st = r.get("assembly_stats") or {}
        org = r.get("organism") or {}
        rows.append((r.get("accession") or "?",
                     ai.get("assembly_level") or "?",
                     str(st.get("contig_n50") or "?"),
                     ai.get("release_date") or "?",
                     _first_bioproject(ai) or "-",
                     org.get("organism_name") or "?"))
    if not rows:
        if fall_back and out.strip():
            return None
        return f"No assemblies found in NCBI for taxon '{taxon}'."
    # Count everything the program returned, then show the most complete assemblies
    # first (level, then newest), so the displayed slice is the informative one and the
    # header never presents the display cap as the total.
    rows.sort(key=lambda r: (_LEVEL_RANK.get(r[1], 9), -int(re.sub(r"\D", "", r[3]) or 0)))
    total, rows = len(rows), rows[:_ASSEMBLY_ROWS]
    hdr = (f"{count_phrase(len(rows), total, 'assembly(ies)')} for '{taxon}', most complete "
           "first (accession | level | contig N50 | date | BioProject | organism):\n")
    body = "\n".join(f"  {acc}  [{lvl}]  contigN50={n50}  {date}  {bp}  {name}"
                     for acc, lvl, n50, date, bp, name in rows)
    return _cap(hdr + body)


def _edirect_slice(retmax: int) -> list:
    """efetch/esummary flags for the first `retmax` records. Both bounds, always: with
    `-stop` alone, EDirect's LimitUidList (through 26.4 at least) keeps every UID, and a
    broad SRA query then fetches tens of thousands of records, 5 per request."""
    return ["-start", "1", "-stop", str(retmax)]


def _esearch(db: str, query: str):
    """(envelope bytes, total hits or None), or an error string."""
    try:
        p = _exec(["esearch", "-db", db, "-query", query], timeout=60)
    except FileNotFoundError:
        return _missing("ncbi_entrez")
    except subprocess.TimeoutExpired:
        return "error: 'esearch' timed out after 60s."
    if p.returncode != 0 and not p.stdout.strip():
        return f"[esearch exit {p.returncode}] {p.stderr.decode('utf-8', 'replace').strip()}"
    # esearch prints an ENTREZ_DIRECT envelope whose <Count> is the total hit count.
    found = re.search(rb"<Count>(\d+)</Count>", p.stdout or b"")
    return p.stdout, (int(found.group(1)) if found else None)


def _ncbi_entrez(args) -> str:
    """Entrez through EDirect: esearch on one database, piped to esummary (default) or
    efetch. Two databases come back as tables, because their raw records overrun the
    character cap within a few records: 'sra' as runs (from efetch runinfo) and 'gene'
    as GeneID, symbol, location and aliases (from esummary). Giving `format` returns the
    raw record instead, as it does for every other database."""
    db = (args.get("db") or "").strip().lower()
    query = (args.get("query") or "").strip()
    if not db or not query:
        return 'error: provide "db" (e.g. "gene","sra","nuccore","pubmed") and "query"'
    action = (args.get("action") or "esummary").strip()
    if action not in ("esummary", "efetch"):
        return 'error: "action" must be "esummary" or "efetch"'
    fmt = str(args.get("format") or "").strip()
    retmax = max(1, min(int(args.get("retmax") or 20), 200))
    searched = _esearch(db, query)
    if isinstance(searched, str):
        return searched
    search, total = searched
    if db == "sra" and not fmt:
        return _sra_table(query, retmax, search, total)
    if db == "gene" and action == "esummary" and not fmt:
        return _gene_table(query, retmax, search, total)
    fetch_argv = [action, *_edirect_slice(retmax)]
    if action == "efetch" and fmt:
        fetch_argv += ["-format", fmt]
    out = _run_cli(fetch_argv, stdin=search)
    if total is not None and not out.startswith(("error", "[")):
        out = (f"(the search matched {total:,} record(s); fetched at most {retmax})\n"
               + out)
    return out


def _sra_table(query: str, retmax: int, search: bytes, total) -> str:
    """'Is there public sequencing data for X?': efetch runinfo (CSV) as rows."""
    out, err = _cli_raw(["efetch", "-format", "runinfo", *_edirect_slice(retmax)],
                        stdin=search)
    if err:
        return _missing("ncbi_entrez") if err.startswith("__missing__") else err
    import csv
    rows = []
    for row in csv.DictReader(io.StringIO(out)):
        run = row.get("Run")
        if not run:
            continue
        rows.append((run, row.get("Platform") or "?", row.get("Model") or "?",
                     row.get("spots") or "?", row.get("bases") or "?",
                     row.get("LibraryLayout") or "?", row.get("ScientificName") or "?"))
        if len(rows) >= retmax:
            break
    if not rows:
        return f"No SRA runs found for '{query}'."
    # The Count is of SRA records (experiments/runs as indexed), so it can differ from the
    # number of run rows; label it as the search total, not as a run count.
    hdr = (f"{len(rows)} SRA run(s) for '{query}'"
           + (f" (the search matched {total:,} SRA record(s); raise retmax, max 200, to see more)"
              if total is not None and total > len(rows) else "")
           + " (run | platform | model | spots | bases | layout | organism):\n")
    body = "\n".join(f"  {r[0]}  {r[1]}/{r[2]}  spots={r[3]}  bases={r[4]}  {r[5]}  {r[6]}"
                     for r in rows)
    return _cap(hdr + body)


_GENE_STATUS = {"1": "secondary", "2": "discontinued"}
# NCBI Gene does not index Phytozome/LIS-style locus names (Phvul.003G044400) but lists
# the submitter's locus tag among a gene's aliases (PHAVU_003G044400): measured
# 2026-12-21, the first finds nothing and the second finds GeneID 137806392.
_DOTTED_LOCUS = re.compile(r"\b[A-Z][a-z]{3,5}\.\w*\d\w*")
_LOCUS_TAG_HINT = (" NCBI Gene lists another annotation's locus as a locus tag among its "
                   "aliases, usually the species' LIS abbreviation in capitals and an "
                   "underscore: search PHAVU_003G044400 for Phvul.003G044400. An empty "
                   "search under the dotted name is not an absence.")


def _gene_table(query: str, retmax: int, search: bytes, total) -> str:
    """NCBI Gene records as rows: GeneID, symbol, description, location and aliases.
    The aliases are why this table exists: NCBI often lists another annotation's locus
    name there (PHAVU_003G044400 for LOC137806392), the bridge to LIS's own genes."""
    import xml.etree.ElementTree as ET
    out, err = _cli_raw(["esummary", *_edirect_slice(retmax)], stdin=search)
    if err:
        return _missing("ncbi_entrez") if err.startswith("__missing__") else err
    rows = []
    # One DocumentSummarySet per EDirect batch, so parse the records one by one rather
    # than the output as one document.
    for block in re.findall(r"<DocumentSummary\b.*?</DocumentSummary>", out, re.S):
        try:
            d = ET.fromstring(block)
        except ET.ParseError:
            continue
        gid = d.findtext("Id") or d.get("uid") or "?"
        status = _GENE_STATUS.get(d.findtext("Status") or "0", "")
        if status == "secondary" and (d.findtext("CurrentID") or "0") != "0":
            status = f"replaced by GeneID:{d.findtext('CurrentID')}"
        loc = ""
        info = d.find("GenomicInfo/GenomicInfoType")
        if info is not None and (info.findtext("ChrStart") or "").isdigit():
            start, stop = int(info.findtext("ChrStart")), int(info.findtext("ChrStop") or 0)
            lo, hi = min(start, stop) + 1, max(start, stop) + 1     # NCBI counts from 0
            loc = (f"{info.findtext('ChrAccVer') or '?'}:{lo:,}-{hi:,} "
                   f"({'-' if start > stop else '+'})")
        rows.append((f"GeneID:{gid}", d.findtext("Name") or "?",
                     d.findtext("Description") or "", loc or "no location",
                     d.findtext("OtherAliases") or "",
                     d.findtext("Organism/ScientificName") or "?", status))
    if not rows:
        return f"No NCBI Gene records found for '{query}'." + (
            _LOCUS_TAG_HINT if _DOTTED_LOCUS.search(query) else "")
    hdr = (f"{count_phrase(len(rows), total if total else len(rows), 'gene(s)')} for "
           f"'{query}' (GeneID | symbol | description | location, 1-based | aliases | "
           "organism):\n")
    body = "\n".join(
        f"  {gid}  {name}  {desc}  {loc}"
        + (f"  aliases: {aliases}" if aliases else "") + f"  {org}"
        + (f"  [{status}]" if status else "")
        for gid, name, desc, loc, aliases, org, status in rows)
    tail = ("\nPlace these on LIS genes with lis_gene genes={'ncbi': [...], 'collection': "
            "<annotation>}.") if any(r[3] != "no location" for r in rows) else ""
    return _cap(hdr + body + tail)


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
    from . import pubstatus
    dated = ((it.get(date_key) or it.get("created") or {}).get("date-parts") or [[None]])[0][0]
    return {"title": _clean_abstract((it.get("title") or ["(untitled)"])[0]),
            "doi": _norm_doi(it.get("DOI") or ""), "year": dated,
            "cited_by": it.get("is-referenced-by-count"),
            "venue": (it.get("container-title") or [None])[0] or source,
            "authors": [f"{x.get('given','')} {x.get('family','')}".strip()
                        for x in (it.get("author") or [])[:6]],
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
    from . import pubstatus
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


def native_tools(web_pages: bool = False) -> list:
    """The in-package research toolset exposed to the model (all read-only). An NCBI
    tool is left out where its programs are not installed. `web_pages` (the full
    toolset) lets read_paper read a web page that names no PDF as text; without it,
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
                   "description": "Natural-language topic or keywords to search for."},
         "max_results": {"type": "integer",
                         "description": "Max hits to return, 1–25 (default 8)."}}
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
        _mk("ncbi_datasets",
            "Public NCBI genome assemblies for a taxon (with taxon): accession, assembly "
            "level, contig N50, date, BioProject, organism, most complete first, at "
            "most 50 rows with the total. An empty result is a finding: no public "
            "genome as of today. Where NCBI annotates an LIS assembly, its RefSeq "
            "chromosome titles name that assembly. With args instead, NCBI's datasets "
            "program itself, read-only subcommands only (summary, taxonomy, version): "
            "genes, taxonomy, one accession's detail, e.g. ['summary','gene','symbol',"
            "'FT2a','--taxon','Glycine max'] or ['summary','genome','accession',"
            "'GCF_000004515.6']; whole records, counted.",
            {"type": "object",
             "properties": {"taxon": {"type": "string",
                                      "description": "Scientific name (e.g. 'Glycine "
                                                     "max') or NCBI taxid: its genome "
                                                     "assemblies as a table."},
                            "args": {"type": "array", "items": {"type": "string"},
                                     "description": "Instead of taxon: the datasets "
                                                    "subcommand and flags, e.g. "
                                                    "['summary', 'taxonomy', 'taxon', "
                                                    "'Vigna']."}}},
            _ncbi_datasets),
        _mk("ncbi_entrez",
            "NCBI Entrez search (EDirect) on one database: esearch, then esummary "
            "(default) or efetch, with the total matched. SRA sequencing runs (db "
            "'sra') come back as a table: run, platform, spots, bases, layout, organism; "
            "a taxon term also finds runs of associated organisms (symbionts, "
            "pathogens): check the organism column. NCBI Gene records (db 'gene') come "
            "back as a table: GeneID, symbol, description, location, and aliases, which "
            "often hold another annotation's locus name; a gene selector's ncbi form "
            "places these IDs on LIS genes, and RefSeq names can separate paralogs that "
            "LIS descriptions do not. Any other database (nuccore, protein, assembly, "
            "biosample, bioproject, taxonomy, pubmed), or a format, returns the raw "
            "record.",
            {"type": "object",
             "properties": {"db": {"type": "string",
                                   "description": "Entrez database, e.g. 'gene', 'sra', "
                                                  "'nuccore', 'bioproject', 'taxonomy'."},
                            "query": {"type": "string",
                                      "description": "Entrez query, e.g. 'Phaseolus "
                                                     "vulgaris[Organism] AND receptor "
                                                     "kinase[Title]'."},
                            "action": {"type": "string", "enum": ["esummary", "efetch"],
                                       "description": "'esummary' (default) or 'efetch'."},
                            "format": {"type": "string",
                                       "description": "efetch output format, e.g. "
                                                      "'fasta', 'gb', 'runinfo': the raw "
                                                      "record instead of a table."},
                            "retmax": {"type": "integer", "description": "1–200 (default 20)"}},
             "required": ["db", "query"]}, _ncbi_entrez),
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
    return [t for t in tools
            if t.name not in NCBI_PROGRAMS or ncbi_programs_installed(t.name)]
