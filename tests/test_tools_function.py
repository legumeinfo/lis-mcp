"""lis_gene_function over a small catalog, with LegumeMine's families and pangenes faked."""
import json
import sys

import pytest

from lis_mcp import tools_catalog as C
from lis_mcp import tools_function as F
from lis_mcp import tools_mine as M

if C.DSCENSOR_PATH and C.DSCENSOR_PATH not in sys.path:
    sys.path.insert(0, C.DSCENSOR_PATH)
pytest.importorskip("dscensor.catalog", reason="dscensor is an optional dependency")

GA = "glyma.Wm82.gnm4.ann1.Glyma.15G012100"
GA_OLD = "glyma.Wm82.gnm2.ann1.Glyma.15G012100"
LE = "pissa.Cameor.gnm1.ann1.Psat5g299720"
FT = "glyma.Wm82.gnm4.ann1.Glyma.16G150700"
LOW = "glyma.Wm82.gnm4.ann1.Glyma.01G000100"
FAM = "Legume.fam3.02527"

RECORDS = {
    "glyma": [
        {"gene": GA, "symbols": ["GmGA3ox_1a"], "confidence": 4,
         "symbol_long": "Gibberellic Acid 3-Oxidase 1a",
         "traits": [{"id": "GO:0009877", "name": "nodulation",
                     "relation": "positively regulates", "relation_id": "RO:0002213"}],
         "synopsis": "Raises gibberellin during early nodulation.",
         "references": [{"citation": "Song, Montes-Luz et al., 2022",
                         "doi": "10.3389/fpls.2022.820348", "pmid": 35498680}]},
        {"gene": GA_OLD, "symbols": ["GmGA3ox1"], "confidence": 3,
         "traits": [{"id": "TO:0000207", "name": "plant height"}],
         "synopsis": "An older paper's ID for the same locus.",
         "references": [{"citation": "Old, 2010"}]},
        {"gene": FT, "symbols": ["GmFT2a"], "confidence": 5, "classical_locus": "E9",
         "traits": [{"id": "TO:0002616", "name": "flowering time"}],
         "synopsis": "Promotes flowering under short days.",
         "references": [{"citation": "Kong, Liu et al., 2010", "doi": "10.1104/pp.110.160796"}],
         "comments": ["Photoperiod pathway."]},
        {"gene": LOW, "symbols": ["GmWEAK"], "confidence": 2,
         "traits": [{"id": "TO:0002616", "name": "flowering time"}],
         "synopsis": "A weakly supported flowering gene.", "references": []},
    ],
    "pissa": [
        {"gene": LE, "symbols": ["PsGA3OX1"], "confidence": 5, "classical_locus": "Le",
         "pub_name": "Psat05G0825300",
         "traits": [{"id": "TO:0000756", "name": "stem internode morphology trait"}],
         "synopsis": "GA3OX1 sets stem internode length.",
         "references": [{"citation": "Feng, Chen et al., 2025",
                         "doi": "10.1038/s41586-025-08891-6"}]},
    ],
}
GROUPS = {GA.lower(): {"families": {FAM: "gibberellin 3-beta-dioxygenase 1-like"},
                       "pangenes": {"Glycine.pan6.pan14136"}},
          GA_OLD.lower(): {"families": {FAM: ""}, "pangenes": {"Glycine.pan6.pan14136"}},
          LE.lower(): {"families": {FAM: ""}, "pangenes": set()},
          FT.lower(): {"families": {"Legume.fam3.01963": "flowering locus protein T"},
                       "pangenes": {"Glycine.pan6.pan34108"}}}


def _catalog(tmp_path, monkeypatch, functions=RECORDS):
    doc = {"schema": 1, "built_at": "2026-12-01T00:00:00Z", "source_commit": "abc12345",
           "datastore_url": "https://data.legumeinfo.org", "stats": {"collections": 1},
           "taxa": {"Glycine/max": {"genus": "Glycine", "species": "max", "abbrev": "glyma",
                                    "commonName": "soybean"},
                    "Pisum/sativum": {"genus": "Pisum", "species": "sativum",
                                      "abbrev": "pissa", "commonName": "pea"}},
           "collections": [{"path": "Glycine/max/genomes/Wm82.gnm4.4PTR",
                            "id": "Wm82.gnm4.4PTR", "type": "genomes", "genus": "Glycine",
                            "species": "max", "base_url": "x", "index_status": "known",
                            "files": []}]}
    if functions is not None:
        doc["gene_functions"] = functions
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(doc))
    monkeypatch.setattr(C, "CATALOG_PATH", str(path))
    C.reset()


@pytest.fixture
def world(tmp_path, monkeypatch):
    _catalog(tmp_path, monkeypatch)
    calls = []

    def groups(ids, families=True, pangenes=True):
        calls.append(sorted(ids))
        return {g.lower(): GROUPS[g.lower()] for g in ids if g.lower() in GROUPS}, ""

    monkeypatch.setattr(M, "gene_groups", groups)
    monkeypatch.setattr(M, "lookup_genes", lambda name: ([], ""))
    yield calls
    C.reset()


def test_no_arguments_gives_coverage_by_species(world):
    out = F._search({})
    assert "5 records, 4 at confidence >= 3" in out
    assert "Glycine max (glyma): 4 record(s), 3 at confidence >= 3" in out
    assert "Pisum sativum (pissa): 1 record(s), 1 at confidence >= 3" in out


def test_query_words_match_at_word_starts_and_low_confidence_is_counted(world):
    out = F._search({"query": "flower"})
    assert "GmFT2a — Glycine max, confidence 5/5" in out
    assert "GmWEAK" not in out
    assert "1 below it not shown (min_confidence=1 includes them)" in out
    assert "GmWEAK" in F._search({"query": "flower", "min_confidence": 1})
    # 'le' starts no word of a flowering record: word starts, not substrings.
    assert "GmFT2a" not in F._search({"query": "le"})


def test_query_finds_authors_and_symbols_inside_their_prefix(world):
    assert "PsGA3OX1" in F._search({"query": "Feng"})
    out = F._search({"query": "GA3ox"})       # inside species-prefixed symbols
    assert all(s in out for s in ("GmGA3ox_1a", "GmGA3ox1", "PsGA3OX1"))
    # A symbol alone matches.
    out = F._search({"query": "weak", "min_confidence": 1})
    assert "GmWEAK" in out


def test_a_query_with_no_full_match_falls_back_to_most_words(world):
    out = F._search({"query": "flowering zebrafish"})
    assert "No record holds every word" in out and "GmFT2a" in out


def test_trait_by_accession_or_name(world):
    assert "GmFT2a" in F._search({"trait": "TO:0002616"})
    out = F._search({"trait": "internode"})
    assert "PsGA3OX1" in out and "GmFT2a" not in out


def test_taxon_keeps_one_species(world):
    out = F._search({"query": "GA3ox", "taxon": "pea"})
    assert "PsGA3OX1" in out and "GmGA3ox" not in out
    assert "interpreting 'pea' as Pisum sativum" in out


def test_a_record_shows_everything_curated(world):
    out = F._search({"query": "Le", "taxon": "pea"})
    assert "gene: pissa.Cameor.gnm1.ann1.Psat5g299720 (the paper's ID: Psat05G0825300)" in out
    assert "classical locus: Le" in out
    assert "traits: stem internode morphology trait (TO:0000756)" in out
    assert "reference: Feng, Chen et al., 2025  doi:10.1038/s41586-025-08891-6" in out
    ga = F._search({"query": "nodulation"})
    assert "positively regulates nodulation (GO:0009877)" in ga
    assert "PMID:35498680" in ga


def test_gene_by_classical_locus_brings_its_family(world):
    out = F._search({"gene": "Le"})
    assert "1 record(s) on the gene:\nPsGA3OX1" in out
    assert "Pangene set: none in legumemine" in out
    assert f"Legume.fam3 family: {FAM}" in out
    assert "2 record(s) on other genes of the family" in out
    assert f"GmGA3ox_1a — Glycine max, {GA}, confidence 4" in out
    assert "candidates for an analogous function, not evidence of it" in out


def test_gene_brings_records_on_its_pangene_in_full(world):
    out = F._search({"gene": GA})
    assert "Pangene set: Glycine.pan6.pan14136" in out
    assert "1 record(s) on the same pangene" in out
    assert f"gene: {GA_OLD}" in out          # in full, not as a brief line
    assert "1 record(s) on other genes of the family" in out   # Le, not GA_OLD again


def test_a_mine_failure_is_not_checked_never_none(world, monkeypatch):
    monkeypatch.setattr(M, "gene_groups",
                        lambda ids, **k: ({}, "error: legumemine request failed: timeout"))
    out = F._search({"gene": "Le"})
    assert "PsGA3OX1" in out and "NOT CHECKED — legumemine failed" in out
    assert "none in legumemine" not in out and "record(s) on other genes" not in out
    fam = F._search({"family": FAM})
    assert "NOT CHECKED" in fam and "record(s) at confidence" not in fam


def test_family_by_id_or_gene(world):
    out = F._search({"family": FAM.lower()})
    assert all(s in out for s in ("GmGA3ox_1a", "GmGA3ox1", "PsGA3OX1"))
    assert "GmFT2a" not in out
    assert "GmGA3ox_1a" in F._search({"family": "PsGA3OX1"})


def test_an_unknown_gene_is_not_curated_not_functionless(world):
    out = F._search({"gene": "Glyma.99G999999"})
    assert "No curated record on Glyma.99G999999" in out
    assert "not evidence of no function" in out


def test_gene_cannot_be_combined_with_a_search(world):
    assert F._search({"gene": GA, "query": "x"}).startswith("error:")


def test_a_catalog_without_records_says_so(tmp_path, monkeypatch):
    _catalog(tmp_path, monkeypatch, functions=None)
    out = F._search({"query": "flowering"})
    assert out.is_error
    assert out.text.startswith("error: this catalog carries no gene-function records")
    C.reset()


def test_curated_line_points_other_tools_here(world):
    assert F.curated_line(FT) == (f"curated gene function: 1 record(s) (GmFT2a) -> "
                                  f"lis_gene_function(gene='{FT}')")
    assert F.curated_line("glyma.Wm82.gnm4.ann1.Glyma.02G000000") == ""
