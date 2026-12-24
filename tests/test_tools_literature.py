"""Literature-tool tests: the `paper_search` fan-out, and `read_paper`'s record, full
text and pattern reads. No network: every HTTP/PDF entry point is stubbed."""
import pytest

from lis_mcp import tools_literature as N


# --- paper_search: the fan-out that makes the per-source tools unnecessary ------------
def _stub_get(monkeypatch, openalex=(), crossref=(), preprints=()):
    """Replace tools_literature._get with a URL-routing stub. Returns the URL log."""
    urls = []

    def fake_get(url, accept="application/json"):
        urls.append(url)
        if "openalex.org" in url:
            return {"results": list(openalex)}
        if "posted-content" in url:
            return {"message": {"items": list(preprints)}}
        return {"message": {"items": list(crossref)}}

    monkeypatch.setattr(N, "_get", fake_get)
    return urls


def _crossref_item(doi, title):
    return {"DOI": doi, "title": [title], "issued": {"date-parts": [[2020]]},
            "container-title": ["J. Legumes"], "author": [{"given": "A", "family": "Bean"}],
            "abstract": "<jats:p>an abstract</jats:p>"}


def test_paper_search_fetches_wider_than_it_returns(monkeypatch):
    """paper_search asked each source for exactly max_results and then truncated the
    merged list to max_results, so almost every Crossref hit was thrown away before the
    model saw it and the 'multi-source' merge was one source in practice. Each source
    must be queried for more rows than the caller gets back."""
    urls = _stub_get(monkeypatch)
    N._paper_search({"query": "chickpea drought", "max_results": 5})
    assert len(urls) == 3, "default call must hit OpenAlex, Crossref and Europe PMC"
    assert "per-page=15" in next(u for u in urls if "openalex.org" in u)
    assert "rows=15" in next(u for u in urls if "crossref.org" in u)
    assert "pageSize=15" in next(u for u in urls if "europepmc" in u)


def test_paper_search_fanout_is_capped(monkeypatch):
    """The widened fetch must stay bounded — a large max_results must not turn into an
    unbounded per-source request that times the tool out."""
    urls = _stub_get(monkeypatch)
    N._paper_search({"query": "soybean", "max_results": 100})   # clamped to 20 -> 60 rows
    assert f"per-page={N._FANOUT_CAP}" in next(u for u in urls if "openalex.org" in u)
    assert f"rows={N._FANOUT_CAP}" in next(u for u in urls if "crossref.org" in u)


def test_paper_search_returns_only_max_results_but_dedupes_the_wide_set(monkeypatch):
    """The wide fetch must not leak into the output: the caller still gets max_results
    rows, deduplicated by DOI across sources, with the true unique count reported."""
    oa = [{"title": "Shared work", "doi": "https://doi.org/10.1/SHARED",
           "publication_year": 2021, "authorships": []}]
    cr = [_crossref_item("10.1/shared", "Shared work"),
          _crossref_item("10.1/only-crossref", "Crossref only"),
          _crossref_item("10.1/third", "Third work")]
    _stub_get(monkeypatch, openalex=oa, crossref=cr)
    out = N._paper_search({"query": "cowpea", "max_results": 2})
    assert out.count("doi:") == 2                    # only max_results rendered
    assert "(3 unique across sources; sources — OpenAlex: 1 hit(s); Crossref: 3 hit(s)" in out
    assert out.count("10.1/shared") == 1             # merged, not listed twice


def _epmc(rows):
    return {"resultList": {"result": rows}}


def _stub_all(monkeypatch, openalex=(), crossref=(), europepmc=()):
    """Like _stub_get, with Europe PMC rows too."""
    urls = []

    def fake_get(url, accept="application/json"):
        urls.append(url)
        if "openalex.org" in url:
            return {"results": list(openalex)}
        if "europepmc" in url:
            return _epmc(list(europepmc))
        return {"message": {"items": list(crossref)}}

    monkeypatch.setattr(N, "_get", fake_get)
    return urls


def test_paper_search_includes_flagged_preprints_by_default(monkeypatch):
    """Preprints are a large share of recent legume genomics, so they are searched by
    default, from Europe PMC (which indexes bioRxiv, medRxiv and the other servers),
    and every one is flagged so it is never mistaken for peer-reviewed work."""
    ppr = {"title": "A bioRxiv preprint", "doi": "10.64898/2026.12.17.774913",
           "source": "PPR", "pubYear": "2026"}
    urls = _stub_all(monkeypatch, europepmc=[ppr])
    out = N._paper_search({"query": "soybean"})
    assert "SRC%3APPR" not in next(u for u in urls if "europepmc" in u)
    assert "PREPRINT (unreviewed) — A bioRxiv preprint" in out


def test_paper_search_has_no_separate_preprint_source(monkeypatch):
    """bioRxiv and medRxiv were fetched from Crossref as Cold Spring Harbor's
    posted-content (member 246). openRxiv registers them now, so that filter matched
    nothing and was reported as a search that found nothing. Europe PMC covers them."""
    urls = _stub_all(monkeypatch)
    out = N._paper_search({"query": "lentil"})
    assert not any("posted-content" in u or "member:246" in u for u in urls)
    assert len(urls) == 3 and "bioRxiv/medRxiv" not in out


def test_paper_search_can_exclude_preprints_from_every_source(monkeypatch):
    """include_preprints false must drop preprints everywhere: OpenAlex and Crossref
    return them too, not only Europe PMC."""
    oa = [{"title": "OA preprint", "doi": "https://doi.org/10.1/oapre", "type": "preprint",
           "publication_year": 2025, "authorships": []},
          {"title": "OA article", "doi": "https://doi.org/10.1/oaart", "type": "article",
           "publication_year": 2025, "authorships": []}]
    cr = [dict(_crossref_item("10.1/crpre", "CR preprint"), type="posted-content")]
    ppr = {"title": "EPMC preprint", "doi": "10.1/eppre", "source": "PPR", "pubYear": "2025"}
    urls = _stub_all(monkeypatch, openalex=oa, crossref=cr, europepmc=[ppr])
    out = N._paper_search({"query": "lentil", "include_preprints": False})
    assert "NOT%20SRC%3APPR" in next(u for u in urls if "europepmc" in u)
    assert "OA article" in out
    for gone in ("OA preprint", "CR preprint", "EPMC preprint", "PREPRINT"):
        assert gone not in out, gone


def test_a_field_query_goes_to_europe_pmc_alone_and_says_so(monkeypatch):
    """Europe PMC's field syntax means the caller wants Europe PMC: OpenAlex and Crossref
    would read SRC:AGR as words. The query reaches Europe PMC verbatim, PMIDs carry
    through (Agricola records often have no DOI), and the reply says what ran."""
    rows = [{"title": "An Agricola record", "pmid": "12345", "source": "AGR",
             "pubYear": "1998"}]
    urls = _stub_all(monkeypatch, europepmc=rows)
    out = N._paper_search({"query": 'SRC:AGR AND ORGANISM:"Cicer arietinum"'})
    assert len(urls) == 1 and "europepmc" in urls[0]
    assert "SRC%3AAGR%20AND%20ORGANISM%3A%22Cicer%20arietinum%22" in urls[0]
    assert "pmid:12345" in out
    assert "searched Europe PMC alone" in out
    assert "came only from Europe PMC" in out         # retraction status unchecked


def test_prose_with_a_colon_is_not_a_field_query(monkeypatch):
    urls = _stub_all(monkeypatch)
    N._paper_search({"query": "Drought: cowpea yield, and Title: roots"})
    assert len(urls) == 3


# --- read_paper: one fetch, two output shapes ----------------------------------------
def _stub_pdf(monkeypatch, text, npages=12):
    """Replace _fetch_pdf_text (the only network/PDF path). `text` is page 1 (a str) or
    a list of page texts. Returns the call log."""
    calls = []
    page_texts = [text] if isinstance(text, str) else list(text)

    def fake(doi, url, max_pages, start_page=1, work=None, **_kw):
        calls.append({"doi": doi, "url": url, "max_pages": max_pages,
                      "start_page": start_page})
        pages = [(i, t) for i, t in enumerate(page_texts, 1)][start_page - 1:]
        if max_pages is not None:
            pages = pages[:max_pages]
        return pages, "https://example.org/paper.pdf", npages, start_page, None

    monkeypatch.setattr(N, "_fetch_pdf_text", fake)
    monkeypatch.setattr(N, "_paper_record", lambda doi, **_kw: (
        "REC", None, {"title": "Stub paper", "year": 2020, "doi": doi, "status": {}}))
    return calls


def _body(out):
    """A full-text read after its header (the paper and its retraction status)."""
    assert out.startswith("Stub paper (2020)"), out[:80]
    return out.split("\n\n", 1)[1]


_PAPER = "Intro line\nThe contig N50 was 1.2 Mb\nMethods\nassembly n50 checked\nEnd"


def test_read_paper_without_pattern_returns_the_whole_text(monkeypatch):
    """Folding the grep in must not change the plain read: still a page header plus the
    full extracted text, still capped at 30 pages by default."""
    calls = _stub_pdf(monkeypatch, _PAPER)
    out = N._read_paper({"doi": "10.1/x", "text": True})
    assert _body(out).startswith("[pages 1–1 of 12] source: https://example.org/paper.pdf")
    assert "--- page 1 of 12 ---" in out
    assert "Intro line" in out and "End" in out
    assert calls[0]["max_pages"] == 30


def test_read_paper_with_pattern_returns_only_matching_lines(monkeypatch):
    """With a pattern, read_paper must return the grep shape — matching lines only, no
    full-text dump — and search every page, since a stat can sit past page 30."""
    calls = _stub_pdf(monkeypatch, _PAPER)
    out = N._read_paper({"doi": "10.1/x", "pattern": r"n50", "context": 0})
    assert "2 match(es) for /n50/" in out
    assert "p.1: " in out                               # every hit is cited to a page
    assert "The contig N50 was 1.2 Mb" in out and "assembly n50 checked" in out
    assert "Intro line" not in out and "Methods" not in out
    assert calls[0]["max_pages"] is None, "a pattern search must not stop at page 30"


def test_read_paper_pattern_honours_ignore_case_and_max_pages(monkeypatch):
    """The two args carried over from fulltext_grep must still do something: an explicit
    max_pages must reach the fetch, and ignore_case=False must not match the wrong case."""
    calls = _stub_pdf(monkeypatch, _PAPER)
    out = N._read_paper({"doi": "10.1/x", "pattern": r"n50", "ignore_case": False,
                         "max_pages": 3, "context": 0})
    assert "1 match(es)" in out and "assembly n50 checked" in out
    assert "The contig N50 was 1.2 Mb" not in out
    assert calls[0]["max_pages"] == 3


def test_read_paper_reports_no_matches_rather_than_empty(monkeypatch):
    """A pattern that matches nothing must say so against the source, not return an
    empty string the model would read as a failed fetch."""
    _stub_pdf(monkeypatch, _PAPER)
    out = N._read_paper({"doi": "10.1/x", "pattern": "zzz-no-such-token"})
    assert "No matches for /zzz-no-such-token/" in out
    assert "https://example.org/paper.pdf" in out


def test_read_paper_rejects_a_bad_pattern_before_downloading(monkeypatch):
    """A malformed regex must fail on the argument, not after spending a PDF download."""
    calls = _stub_pdf(monkeypatch, _PAPER)
    assert N._read_paper({"doi": "10.1/x", "pattern": "["}).startswith("error: bad regex")
    assert calls == [], "no fetch may happen when the pattern cannot compile"


def test_read_paper_propagates_fetch_errors_in_both_modes(monkeypatch):
    """Whichever shape is asked for, a failed resolve/download must surface as the
    fetcher's error text rather than an empty or misleading result."""
    monkeypatch.setattr(N, "_fetch_pdf_text",
                        lambda doi, url, max_pages, start_page=1, **_kw: (None, "", 0, 0, "error: provide 'doi' or 'url'"))
    assert N._read_paper({}) == "error: provide 'doi' or 'url'"
    assert N._read_paper({"pattern": "x"}) == "error: provide 'doi' or 'url'"


def test_paper_search_year_bounds_are_pushed_to_each_api(monkeypatch):
    """Year filtering was only on the deleted openalex_search; losing it would have been
    a silent capability regression. Each API spells the filter differently, and filtering
    after the fetch would shrink the page so `max_results` quietly meant something else."""
    seen = []

    def fake_get(url, accept="application/json"):
        seen.append(url)
        if "openalex" in url:
            return {"results": []}
        return {"message": {"items": []}}

    monkeypatch.setattr(N, "_get", fake_get)
    N._paper_search({"query": "nodulation", "from_year": 2020, "to_year": 2026})

    openalex = [u for u in seen if "openalex" in u][0]
    crossref = [u for u in seen if "crossref" in u][0]
    assert "from_publication_date%3A2020-01-01" in openalex
    assert "to_publication_date%3A2026-12-31" in openalex
    assert "from-pub-date%3A2020-01-01" in crossref
    assert "until-pub-date%3A2026-12-31" in crossref


def test_paper_search_omits_the_filter_when_no_years_given(monkeypatch):
    """An unfiltered search must not send an empty filter= and narrow itself to nothing."""
    seen = []
    monkeypatch.setattr(N, "_get", lambda url, accept="application/json": (
        seen.append(url), {"results": [], "message": {"items": []}})[1])
    N._paper_search({"query": "nodulation"})
    assert all("filter=" not in u for u in seen)


# --- hardening prototype: source status, fusion, retraction flags, pages ---------------
def test_paper_search_total_outage_is_an_error_not_no_results(monkeypatch):
    def down(url, accept="application/json"):
        raise TimeoutError("timed out")
    monkeypatch.setattr(N, "_get", down)
    out = N._paper_search({"query": "nodulation"})
    assert out.is_error and "failed at every source" in out.text
    assert "No results" not in out.text


def test_paper_search_labels_a_partial_answer(monkeypatch):
    def half(url, accept="application/json"):
        if "crossref" in url:
            raise TimeoutError("timed out")
        if "openalex" in url:
            return {"results": [{"title": "A", "doi": "https://doi.org/10.1/a",
                                 "publication_year": 2020}]}
        return {"resultList": {"result": []}}
    monkeypatch.setattr(N, "_get", half)
    out = N._paper_search({"query": "x"})
    assert out.startswith("PARTIAL RESULTS — Crossref FAILED (TimeoutError: timed out)")


def test_paper_search_fuses_sources_instead_of_concatenating(monkeypatch):
    oa = [{"title": f"OA {i}", "doi": f"https://doi.org/10.1/oa{i}", "publication_year": 2020}
          for i in range(10)]
    cr = [_crossref_item(f"10.2/cr{i}", f"CR {i}") for i in range(10)]
    _stub_get(monkeypatch, openalex=oa, crossref=cr)
    out = N._paper_search({"query": "x", "max_results": 4})
    shown = [line for line in out.splitlines() if line.startswith("    doi:")]
    assert sum("10.1/oa" in line for line in shown) == 2
    assert sum("10.2/cr" in line for line in shown) == 2


def test_paper_search_flags_retractions_from_both_sources(monkeypatch):
    oa = [{"title": "Retracted per OpenAlex", "doi": "https://doi.org/10.1/r1",
           "publication_year": 2019, "is_retracted": True}]
    item = _crossref_item("10.1/r2", "Retracted per Crossref")
    item["updated-by"] = [{"DOI": "10.1/notice", "type": "retraction",
                           "source": "retraction-watch",
                           "updated": {"date-parts": [[2023, 4, 22]]}}]
    _stub_get(monkeypatch, openalex=oa, crossref=[item])
    out = N._paper_search({"query": "x"})
    assert "RETRACTED — Retracted per OpenAlex" in out
    assert "RETRACTED — Retracted per Crossref" in out
    assert "retraction 10.1/notice, 2023-04-22, via retraction-watch" in out


def test_read_paper_continues_past_the_character_cap(monkeypatch):
    big = ["x" * 15000, "y" * 15000, "z" * 100]
    _stub_pdf(monkeypatch, big, npages=3)
    first = N._read_paper({"doi": "10.1/x", "text": True})
    assert "--- page 1 of 3 ---" in first and "--- page 2" not in first
    assert "continue with start_page=2" in first
    second = N._read_paper({"doi": "10.1/x", "start_page": 2})
    assert "--- page 2 of 3 ---" in second


def test_read_paper_reports_total_matches_beyond_the_hit_cap(monkeypatch):
    _stub_pdf(monkeypatch, "\n".join(f"n50 line {i}" for i in range(150)))
    out = N._read_paper({"doi": "10.1/x", "pattern": "n50", "context": 0})
    assert _body(out).startswith("showing 100 of 150 match(es)")


def test_oa_lookup_failure_is_not_reported_as_no_pdf(monkeypatch):
    def down(url, accept="application/json"):
        raise TimeoutError("timed out")
    monkeypatch.setattr(N, "_get", down)
    out = N._read_paper({"doi": "10.1/x", "text": True})
    assert out.startswith("error: could not check for an open-access PDF")
    assert "No open-access PDF is listed" not in out


def test_read_paper_hard_cuts_a_single_oversized_page_and_points_on(monkeypatch):
    _stub_pdf(monkeypatch, ["w" * 30000, "next page"], npages=2)
    out = N._read_paper({"doi": "10.1/x", "text": True})
    assert _body(out).startswith("[page 1 of 2, truncated]")
    assert "continue with start_page=2" in out


def test_read_paper_record_returns_the_whole_abstract_and_retraction_status(monkeypatch):
    """The verification path must not truncate: an abstract cut at 400 characters invites
    the model to complete it. Status is merged from OpenAlex and Crossref."""
    from lis_mcp import pubstatus
    words = [f"w{i}" for i in range(300)]
    work = {"title": "A retracted legume paper", "doi": "https://doi.org/10.1/r",
            "publication_year": 2019, "is_retracted": True, "type": "article",
            "ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/32426053"},
            "abstract_inverted_index": {w: [i] for i, w in enumerate(words)},
            "open_access": {"oa_status": "gold"}, "referenced_works": ["W1", "W2"]}
    monkeypatch.setattr(N, "_get", lambda url, accept="application/json": work)
    monkeypatch.setattr(pubstatus, "check_doi",
                        lambda doi: {"status": "ok", "notices": [], "checked": "crossref"})
    out = N._read_paper({"doi": "10.1/R"})
    assert "w0 w1 w2" in out and "w299" in out and " …" not in out
    assert "RETRACTED — A retracted legume paper" in out
    assert "pmid:32426053" in out
    assert "retraction check: crossref+openalex" in out


def test_read_paper_record_separates_an_unknown_doi_from_an_outage(monkeypatch):
    import urllib.error
    from lis_mcp import pubstatus
    from lis_mcp.results import coerce

    def missing(url, accept="application/json"):
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
    monkeypatch.setattr(N, "_get", missing)
    monkeypatch.setattr(pubstatus, "check_doi",
                        lambda doi: {"status": "not_found", "notices": [], "checked": "doi.org"})
    out = N._read_paper({"doi": "10.1/nope"})
    assert "doi.org does not know it either — the DOI is wrong or fabricated" in out
    assert coerce(out).is_error is False             # an answer about the DOI

    monkeypatch.setattr(pubstatus, "check_doi",
                        lambda doi: {"status": "non_crossref", "notices": [], "checked": "doi.org"})
    out = N._read_paper({"doi": "10.5281/zenodo.1"})
    assert "registered with another agency" in out and "wrong" not in out

    def down(url, accept="application/json"):
        raise TimeoutError("timed out")
    monkeypatch.setattr(N, "_get", down)
    assert coerce(N._read_paper({"doi": "10.1/x"})).is_error is True


def test_read_paper_record_says_when_crossref_could_not_check(monkeypatch):
    """A failed Crossref check must not disappear into the merge: 'retraction check:
    openalex' alone would read as a full check."""
    from lis_mcp import pubstatus
    work = {"title": "T", "doi": "https://doi.org/10.1/t", "publication_year": 2020}
    monkeypatch.setattr(N, "_get", lambda url, accept="application/json": work)
    monkeypatch.setattr(pubstatus, "check_doi", lambda doi: {
        "status": "unknown", "notices": [], "error": "TimeoutError: timed out"})
    out = N._read_paper({"doi": "10.1/t"})
    assert ("retraction check: openalex (Crossref: STATUS UNKNOWN (retraction check "
            "failed: TimeoutError: timed out))") in out


def test_read_paper_context_is_adjacent_lines_and_zero_means_none(monkeypatch):
    """`context` defaults to one line each side; 0 must mean none, not the default."""
    _stub_pdf(monkeypatch, "alpha\nbeta N50 here\ngamma")
    around = N._read_paper({"doi": "10.1/x", "pattern": "N50"})
    assert "p.1: alpha ⏎ beta N50 here ⏎ gamma" in around
    only = N._read_paper({"doi": "10.1/x", "pattern": "N50", "context": 0})
    assert "p.1: beta N50 here" in only and "alpha" not in only


# --- read_paper: record first, text on request ------------------------------------------
_RETRACTED = {"title": "A retracted legume paper", "doi": "https://doi.org/10.1/r",
              "publication_year": 2019, "is_retracted": True, "type": "article",
              "best_oa_location": {"pdf_url": "https://example.org/r.pdf"}}


def _stub_record(monkeypatch, work):
    from lis_mcp import pubstatus
    urls = []

    def fake_get(url, accept="application/json"):
        urls.append(url)
        return work
    monkeypatch.setattr(N, "_get", fake_get)
    monkeypatch.setattr(pubstatus, "check_doi",
                        lambda doi: {"status": "ok", "notices": [], "checked": "crossref"})
    return urls


def test_read_paper_by_doi_alone_is_the_record_and_downloads_nothing(monkeypatch):
    """The common call, checking a dataset's publication_doi, must stay cheap: the
    record and whether a PDF is listed, with no download."""
    _stub_record(monkeypatch, _RETRACTED)
    monkeypatch.setattr(N, "_fetch_pdf_text", lambda *a, **k: pytest.fail("downloaded"))
    out = N._read_paper({"doi": "10.1/r"})
    assert "RETRACTED — A retracted legume paper" in out
    assert "open-access PDF: listed (read it with text: true" in out
    del _RETRACTED["best_oa_location"]["pdf_url"]
    try:
        assert "open-access PDF: none listed by OpenAlex" in N._read_paper({"doi": "10.1/r"})
    finally:
        _RETRACTED["best_oa_location"]["pdf_url"] = "https://example.org/r.pdf"


def test_a_full_text_read_names_a_retraction_and_reuses_the_record(monkeypatch):
    """A passage must never be read from a retracted paper unawares, and the record the
    header comes from is the one the PDF link comes from: one OpenAlex request."""
    urls = _stub_record(monkeypatch, _RETRACTED)
    seen = {}

    def fake_pdf(doi, url, max_pages, start_page=1, work=None, **_kw):
        seen["work"] = work
        return [(1, "The contig N50 was 1.2 Mb")], "https://example.org/r.pdf", 1, 1, None
    monkeypatch.setattr(N, "_fetch_pdf_text", fake_pdf)
    out = N._read_paper({"doi": "10.1/r", "pattern": "N50"})
    assert out.startswith("RETRACTED — A retracted legume paper (2019)")
    assert "retraction check: crossref+openalex" in out and "p.1: The contig N50" in out
    assert seen["work"] is _RETRACTED
    assert sum("openalex.org" in u for u in urls) == 1


def test_a_full_text_read_survives_an_openalex_outage(monkeypatch):
    """The record failing must not stop a read by URL, and must say the retraction
    status went unchecked rather than crash or say nothing."""
    from lis_mcp.results import fail
    _stub_pdf(monkeypatch, _PAPER)
    monkeypatch.setattr(N, "_paper_record", lambda doi, **_kw: (
        fail("OpenAlex lookup failed: TimeoutError: timed out"), None, None))
    out = N._read_paper({"doi": "10.1/x", "url": "https://example.org/paper.pdf"})
    assert out.startswith("doi:10.1/x: the record could not be fetched (OpenAlex lookup "
                          "failed: TimeoutError: timed out); retraction status unchecked")
    assert "Intro line" in out


# --- read_paper: article pages, and web pages in the full toolset ---------------------
def _blank_pdf() -> bytes:
    import io
    from pypdf import PdfWriter
    w = PdfWriter()
    w.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


_LANDING = (b"<!doctype html><html><head><title>A cowpea paper</title>"
            b"<meta name='citation_pdf_url' content='/content/paper.pdf'>"
            b"<script>var tracker = 1;</script></head><body><nav>Home | Journals</nav>"
            b"<h1>Drought in cowpea</h1><p>We measured  leaf water.</p></body></html>")
_PLAIN = _LANDING.replace(b"<meta name='citation_pdf_url' content='/content/paper.pdf'>", b"")


def _serve(monkeypatch, pages):
    """Stub _get_doc with a URL -> (bytes, content type) map; returns the fetch log."""
    log = []

    def fake(url, limit=0):
        log.append(url)
        if url not in pages:
            raise OSError("404")
        body, ctype = pages[url]
        return body, url, ctype
    monkeypatch.setattr(N, "_get_doc", fake)
    return log


def test_an_article_page_is_read_as_the_pdf_it_names(monkeypatch):
    """A landing page from any source (another connector, a search hit) reads as the
    paper: the citation_pdf_url publishers set for indexers, resolved against the page."""
    log = _serve(monkeypatch, {
        "https://journal.example/article/1": (_LANDING, "text/html; charset=utf-8"),
        "https://journal.example/content/paper.pdf": (_blank_pdf(), "application/pdf")})
    pages, source, npages, _f, err = N._fetch_pdf_text("", "https://journal.example/article/1", 30)
    assert err is None and npages == 1 and source == "https://journal.example/content/paper.pdf"
    assert log == ["https://journal.example/article/1", "https://journal.example/content/paper.pdf"]


def test_the_public_reader_returns_nothing_but_pdfs(monkeypatch):
    """Without a PDF to follow, a web page is refused: the public server is a paper
    reader, never a general web fetch."""
    _serve(monkeypatch, {"https://site.example/page": (_PLAIN, "text/html")})
    pages, _s, _n, _f, err = N._fetch_pdf_text("", "https://site.example/page", 30)
    assert pages is None and err.startswith("error: https://site.example/page is a web page")
    assert "names no PDF (citation_pdf_url)" in err and "We measured" not in err
    _serve(monkeypatch, {"https://site.example/x.zip": (b"PK\x03\x04", "application/zip")})
    assert "neither a PDF nor a web page (application/zip)" in N._fetch_pdf_text(
        "", "https://site.example/x.zip", 30)[4]


def test_the_full_toolset_reads_any_web_page_as_text(monkeypatch):
    _serve(monkeypatch, {"https://site.example/page": (_PLAIN, "text/html")})
    pages, source, npages, _f, err = N._fetch_pdf_text(
        "", "https://site.example/page", 30, web_pages=True)
    assert err is None and npages == 1 and "a web page, not a PDF" in source
    text = pages[0][1]
    assert "Drought in cowpea\nWe measured leaf water." in text
    assert "tracker" not in text and "Journals" not in text      # script and nav left out


def test_a_doi_with_no_listed_copy_is_tried_at_the_publishers_page(monkeypatch):
    monkeypatch.setattr(N, "_oa_pdf_url", lambda doi, work=None: ("", []))
    _serve(monkeypatch, {
        "https://doi.org/10.1/x": (_LANDING, "text/html"),
        "https://doi.org/content/paper.pdf": (_blank_pdf(), "application/pdf")})
    pages, source, _n, _f, err = N._fetch_pdf_text("10.1/x", "", 30)
    assert err is None and source.startswith("https://doi.org/content/paper.pdf")
    assert "OpenAlex and Unpaywall list no open-access copy" in source
    _serve(monkeypatch, {"https://doi.org/10.1/x": (_PLAIN, "text/html")})
    err = N._fetch_pdf_text("10.1/x", "", 30)[4]
    assert err.startswith("No open-access PDF is listed for doi:10.1/x")
    assert "the publisher's page offered none" in err


def test_read_paper_says_per_toolset_what_a_url_may_be():
    public = next(t for t in N.literature_tools() if t.name == "read_paper")
    full = next(t for t in N.literature_tools(web_pages=True) if t.name == "read_paper")
    assert "Other web pages are refused" in public.parameters["properties"]["url"]["description"]
    assert "any other web page, read as text" in full.parameters["properties"]["url"]["description"]
