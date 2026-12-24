"""verify_ids — extraction and per-kind verdicts, fully offline (every lookup stubbed)."""
from types import SimpleNamespace

import pytest

from lis_mcp import pubstatus, tools_catalog, tools_mine
from lis_mcp import tools_verify as V

DRAFT = """Soybean NARK (glyma.Wm82.gnm4.ann1.Glyma.12G040000) was described by
Searle et al. (doi:10.1126/science.1077937). See Wm82.gnm4.ann1.T8TQ and GCF_000004515.6.
A retracted claim: https://doi.org/10.1177/1758835920922055."""


def test_extraction_finds_each_kind_once_and_strips_punctuation():
    ids = V.extract_ids(DRAFT)
    assert ids["dois"] == ["10.1126/science.1077937", "10.1177/1758835920922055"]
    assert ids["genes"] == ["glyma.Wm82.gnm4.ann1.Glyma.12G040000"]
    assert ids["collections"] == ["Wm82.gnm4.ann1.T8TQ"]     # not the gene's prefix
    assert ids["assemblies"] == ["GCF_000004515.6"]


def test_haplotype_and_point_release_ids_are_extracted():
    ids = V.extract_ids("chafa.ISC494698.gnm1_hap2.ann1.ChfasH2.2G154400 is in "
                        "ISC494698.gnm1_hap2.ann1.WXZF, on ISC494698.gnm1_hap2.G6BY; "
                        "medtr.A17.gnm5.ann1_6.MtrunA17Chr1g0146101.")
    assert ids["genes"] == ["chafa.ISC494698.gnm1_hap2.ann1.ChfasH2.2G154400",
                            "medtr.A17.gnm5.ann1_6.MtrunA17Chr1g0146101"]
    assert ids["collections"] == ["ISC494698.gnm1_hap2.ann1.WXZF", "ISC494698.gnm1_hap2.G6BY"]


def test_a_chromosome_is_not_taken_for_a_collection():
    text = ("On glyma.Wm82.gnm4.Gm12:1-500 and Wm82.gnm4.Gm13, medtr.R108.gnmHiC_1.chr1, "
            "and x.gnm1.LG01:5-9; the genome is Wm82.gnm4.4PTR and a made-up one Wm82.gnm4.ZZ99.")
    assert V.extract_ids(text)["collections"] == ["Wm82.gnm4.4PTR", "Wm82.gnm4.ZZ99"]
    # A published key of that shape is still found, by lookup.
    assert V.extract_ids("See Wm82.gnm4.Gm12.", {"Wm82.gnm4.Gm12"})["collections"] == [
        "Wm82.gnm4.Gm12"]


def _stub(monkeypatch):
    statuses = {
        "10.1126/science.1077937": {"status": "ok", "notices": [], "checked": "crossref",
                                    "title": "Long-distance signaling in nodulation directed by a CLAVATA1-like receptor kinase"},
        "10.1177/1758835920922055": pubstatus.from_crossref({"updated-by": [
            {"DOI": "10.1177/17588359231172420", "type": "retraction",
             "source": "retraction-watch", "updated": {"date-parts": [[2023, 4, 22]]}}]}),
        "10.9999/made-up": {"status": "not_found", "notices": [], "checked": "doi.org"},
        "10.5281/zenodo.1234567": {"status": "non_crossref", "notices": [],
                                   "checked": "doi.org"},
    }
    monkeypatch.setattr(pubstatus, "check_doi", lambda d: dict(statuses.get(d, {"status": "unknown", "error": "timeout"})))
    monkeypatch.setattr(tools_mine, "_gene_presence",
                        lambda mine, a: (["glyma.Wm82.gnm4.ann1.Glyma.12G040000"], None))
    ctl = SimpleNamespace(collections=[{"id": "Wm82.gnm4.ann1.T8TQ",
                                        "path": "Glycine/max/annotations/Wm82.gnm4.ann1.T8TQ"}],
                          provenance=lambda: {})
    monkeypatch.setattr(tools_catalog, "controller", lambda: ctl)
    monkeypatch.setattr(V, "_cli_raw", lambda argv, **k: (None, "__missing__datasets"))


def test_verdicts_per_kind(monkeypatch):
    _stub(monkeypatch)
    out = V._verify({"text": DRAFT, "dois": ["10.9999/made-up", "10.5281/zenodo.1234567"]})
    assert "DOI 10.1126/science.1077937 — FOUND" in out
    assert "DOI 10.1177/1758835920922055 — FOUND, RETRACTED (retraction 10.1177/17588359231172420" in out
    assert "DOI 10.9999/made-up — NOT FOUND: not registered at doi.org" in out
    # A DataCite DOI (datasets, software) is absent from Crossref but real: never NOT FOUND.
    assert "DOI 10.5281/zenodo.1234567 — FOUND at doi.org, but not a Crossref DOI" in out
    assert "gene glyma.Wm82.gnm4.ann1.Glyma.12G040000 — FOUND" in out
    assert "collection Wm82.gnm4.ann1.T8TQ — FOUND in the LIS catalog" in out
    assert "assembly GCF_000004515.6 — UNCHECKED (the NCBI datasets CLI is not installed)" in out
    assert "1 flagged by a retraction/concern notice" in out
    assert out.startswith("verify_ids — 7 identifier(s): 5 FOUND, 1 NOT FOUND, 1 UNCHECKED")


def test_a_real_doi_with_the_wrong_title_is_a_mismatch(monkeypatch):
    _stub(monkeypatch)
    out = V._verify({"citations": [{"doi": "10.1126/science.1077937",
                                    "title": "Drought tolerance QTL in chickpea"}]})
    assert "MISMATCH" in out


def test_nothing_to_check_is_an_input_error(monkeypatch):
    _stub(monkeypatch)
    out = V._verify({"text": "no identifiers here"})
    assert out.is_error


def test_collection_ids_of_other_shapes_are_found_only_as_catalog_ids():
    """A loose pattern would cut `Tifrunner.gnm2.ann2.expr.Tifrunner.Clevenger_2016` short
    and report the fragment NOT FOUND. Real IDs of every shape are found by lookup, even
    inside a file name; nothing is invented from a partial match."""
    known = {"mixed.gwas.Bandillo_Jarquin_2015",
             "Tifrunner.gnm2.ann2.expr.Tifrunner.Clevenger_2016", "Wm82.gnm4.ann1.T8TQ"}
    text = ("See mixed.gwas.Bandillo_Jarquin_2015 and "
            "Tifrunner.gnm2.ann2.expr.Tifrunner.Clevenger_2016. The BED is "
            "glyma.Wm82.gnm4.ann1.T8TQ.gene_models_main.bed.gz.")
    found = V.extract_ids(text, known)["collections"]
    assert set(found) == known
    assert V.extract_ids(text)["collections"] == ["Wm82.gnm4.ann1.T8TQ"]   # no catalog


# --- genes: the pan-legume mine, then the species' genus mine --------------------------
def _mines(monkeypatch, answers, genus="arachismine"):
    """answers: {mine: (ids, error)}; the gene's genus mine resolves to `genus`."""
    calls = []

    def presence(mine, args):
        calls.append(mine)
        return answers.get(mine, ([], None))
    monkeypatch.setattr(tools_mine, "_gene_presence", presence)
    monkeypatch.setattr(tools_mine, "_resolve_mine",
                        lambda args, require_taxon=False: (genus, None))
    return calls


ARAHY = "arahy.Tifrunner.gnm1.ann1.6J3HHE"


def test_a_gene_known_only_to_its_genus_mine_is_found(monkeypatch):
    """ArachisMine spells peanut genes without the 'Arahy.' that legumemine and the Data
    Store use; checking legumemine alone called real genes NOT FOUND."""
    calls = _mines(monkeypatch, {"arachismine": ([ARAHY], None)})
    verdict, line = V.verify_gene(ARAHY)
    assert verdict == "FOUND"
    assert line == (f"gene {ARAHY} — FOUND in arachismine; legumemine does not know this "
                    "form of the ID")
    assert calls == ["legumemine", "arachismine"]


def test_not_found_names_every_mine_checked(monkeypatch):
    _mines(monkeypatch, {})
    assert V.verify_gene(ARAHY) == ("NOT FOUND",
                                    f"gene {ARAHY} — NOT FOUND in legumemine or arachismine")


def test_a_genus_mine_failure_leaves_the_gene_unchecked(monkeypatch):
    _mines(monkeypatch, {"arachismine": (None, "error: arachismine request failed")})
    verdict, line = V.verify_gene(ARAHY)
    assert verdict == "UNCHECKED" and "arachismine could not be checked" in line


def test_a_gene_found_in_legumemine_needs_no_second_mine(monkeypatch):
    gene = "glyma.Wm82.gnm4.ann1.Glyma.12G040000"
    calls = _mines(monkeypatch, {"legumemine": ([gene], None)}, genus="glycinemine")
    assert V.verify_gene(gene)[0] == "FOUND" and calls == ["legumemine"]


def test_a_bare_gene_name_is_checked_in_legumemine_only(monkeypatch):
    calls = _mines(monkeypatch, {})
    assert V.verify_gene("Glyma.12G040000") == (
        "NOT FOUND", "gene Glyma.12G040000 — NOT FOUND in legumemine")
    assert calls == ["legumemine"]


def test_dois_in_markdown_and_prose_are_extracted_whole_and_nothing_more():
    """Markdown round a DOI (`code`, **bold**) is not part of it; neither is the sentence
    punctuation after it, nor a parenthesis it sits in. Parentheses inside one stay."""
    text = ("See `10.1093/plphys/kiad999999` and **10.1111/pbi.12216**, also "
            "(doi 10.1000/XYZ.1). Then 10.1016/S0014-5793(01)03313-0; and "
            "<https://doi.org/10.1128/aem.02567-10>.")
    assert V.extract_ids(text)["dois"] == [
        "10.1093/plphys/kiad999999", "10.1111/pbi.12216", "10.1000/xyz.1",
        "10.1016/s0014-5793(01)03313-0", "10.1128/aem.02567-10"]


@pytest.mark.stubbed_results
def test_a_doi_passed_as_a_link_is_checked_as_the_doi(monkeypatch):
    """The `dois` description accepts https://doi.org/ links; Crossref takes bare DOIs."""
    seen = []
    monkeypatch.setattr(V, "verify_doi", lambda d, title="", facts=None: (seen.append((d, title)), ("FOUND", d))[1])
    V._verify({"dois": ["https://doi.org/10.1093/nar/gkab1000", "doi:10.1/A"],
               "citations": [{"doi": "http://dx.doi.org/10.1/B", "title": "T"}]})
    assert seen == [("10.1093/nar/gkab1000", ""), ("10.1/A", ""), ("10.1/b", "T")]


@pytest.mark.stubbed_results
def test_a_doi_outside_the_prose_pattern_can_still_be_passed_explicitly(monkeypatch):
    seen = []
    monkeypatch.setattr(V, "verify_doi", lambda d, title="", facts=None: (seen.append(d), ("FOUND", d))[1])
    V._verify({"dois": ["10.1002/(SICI)1097-4636(199812)43:4<338::AID-JBM1>3.0.CO;2-G"]})
    assert seen == ["10.1002/(SICI)1097-4636(199812)43:4<338::AID-JBM1>3.0.CO;2-G"]
