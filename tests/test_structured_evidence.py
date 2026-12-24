"""Structured results of the mine, gene-function, literature, NCBI and verification tools:
what the packets say about figures, partial answers, ambiguity and what was not checked.
Mines, publishers and NCBI's programs are faked by the fixtures of each tool's own tests."""
import json

import pytest
import test_tools_function as TF
import test_tools_literature as TL
import test_tools_mine as TM
import test_tools_ncbi as TN
import test_tools_verify as TV
from structured_shadow import last
from test_tools_mine import catalog, clean, mine  # noqa: F401

from lis_mcp import records
from lis_mcp import tools_function as F
from lis_mcp import tools_literature as N
from lis_mcp import tools_mine as M
from lis_mcp import tools_ncbi as NC
from lis_mcp import tools_verify as V

curated = TF.world
G4 = "glyma.Wm82.gnm4.ann1.Glyma.12G040000"
G2 = "glyma.Wm82.gnm2.ann1.Glyma.12G040000"


def codes(packet):
    return {d["code"] for d in packet["diagnostics"]}


def body(*rows):
    return {"wasSuccessful": True, "columnHeaders": ["c"] * len(rows[0]) if rows else [],
            "results": [list(r) for r in rows]}


def about(kind, **kw):
    M._mine_gene({"gene": G4, "about": kind, **kw})
    return last("mine_gene")


# --- mine_gene ----------------------------------------------------------------------------
def test_families_keep_their_namespace_and_assembly(mine):
    mine["body"] = body(["Glyma.12G040000", "gnm4", "Legume.fam3.00477", 312, "a kinase", G4])
    p = about("families")
    [r] = p["records"]
    assert (r["family"], r["namespace"], r["version"], r["size"]) == (
        "Legume.fam3.00477", "Legume.fam3", "fam3", 312)
    assert r["assembly"] == "glyma.Wm82.gnm4" and r["annotation"] == "Wm82.gnm4.ann1"
    assert p["resolutions"][0]["state"] == "resolved"


def test_terms_proteins_and_pangene_members_are_their_own_kinds(mine):
    mine["body"] = body(["g", "gnm4", "GO:0004672", "protein kinase activity",
                         "molecular_function", G4])
    [term] = about("ontology")["records"]
    assert term["term_id"] == "GO:0004672" and term["kind"] == "ontology"
    M.reset_cache()
    mine["body"] = body(["g", "gnm4", "ann1", G4 + ".1", 987, 108500.5, G4])
    [protein] = about("proteins")["records"]
    assert (protein["length_aa"], protein["mass"], protein["mass_unit"]) == (987, 108500.5, "Da")
    M.reset_cache()
    mine["body"] = body(["g", "gnm4", "Glycine.pan6.pan1", G2, G4])
    [member] = about("pangenes")["records"]
    assert member["member"]["id"] == G2 and member["member_assembly"] == "glyma.Wm82.gnm2"
    assert member["gene_id"] == G4


def test_an_expression_value_keeps_its_unit_and_a_missing_one_is_not_zero(mine):
    mine["body"] = body([G4, "S1", "root", "studyA", "TPM", 88.1],
                        [G4, "S2", "leaf", "studyB", "FPKM", 0],
                        [G4, "S3", "pod", "studyB", None, None])
    rows = {r["sample"]: r for r in about("expression")["records"]}
    assert (rows["S1"]["value"], rows["S1"]["unit"]) == (88.1, "TPM")
    assert rows["S2"]["value"] == 0 and rows["S2"]["measurement_state"] == "reported"
    assert rows["S3"]["value"] is None and rows["S3"]["measurement_state"] == "missing"


def test_a_bare_name_on_two_assemblies_is_not_one_gene(mine):
    mine["body"] = body(["Glyma.12G040000", "gnm4", "Legume.fam3.1", 3, "x", G4],
                        ["Glyma.12G040000", "gnm2", "Legume.fam3.1", 3, "x", G2])
    M._mine_gene({"gene": "Glyma.12G040000", "about": "families"})
    p = last("mine_gene")
    assert {r["assembly"] for r in p["records"]} == {"glyma.Wm82.gnm4", "glyma.Wm82.gnm2"}
    assert "gene.several_assemblies" in codes(p)


def test_one_mine_down_is_partial_and_all_down_is_an_error(mine, catalog):
    good = body(["g", "gnm4", "Legume.fam3.1", 3, "x", G4])

    def half(url):
        if "/glycinemine/" in url:
            return {"wasSuccessful": False, "results": [], "error": "boom"}
        return good
    mine["body"] = half
    p = about("families", taxon="Glycine max")
    assert p["outcome"] == "partial" and p["records"]
    assert {s["state"] for s in p["sources"]} >= {"answered", "failed"}
    M.reset_cache()
    mine["body"] = {"wasSuccessful": False, "results": [], "error": "boom"}
    p = about("families", taxon="Glycine max")
    assert p["outcome"] == "error" and not p["records"]


def test_a_cached_answer_keeps_the_time_it_was_fetched_and_expires(mine, monkeypatch):
    mine["body"] = body(["g", "gnm4", "Legume.fam3.1", 3, "x", G4])
    first = about("families")["sources"][0]["retrieved_at"]
    asked = len(mine["urls"])
    assert about("families")["sources"][0]["retrieved_at"] == first
    assert len(mine["urls"]) == asked
    monkeypatch.setattr(M, "CACHE_SECONDS", 0)
    about("families")
    assert len(mine["urls"]) > asked


def test_a_result_cut_at_the_fetch_limit_has_no_total(mine, monkeypatch):
    monkeypatch.setattr(M, "FETCH_CHUNK", 10)
    monkeypatch.setattr(M, "FETCH_MAX", 20)
    TM._paged(monkeypatch, mine, 65)
    paged = M._get

    def whole_rows(url, accept="application/json"):
        doc = paged(url, accept)
        if isinstance(doc, dict) and "results" in doc:
            doc["results"] = [[G4, row[0], "root", "studyA", "TPM", 1] for row in doc["results"]]
        return doc
    monkeypatch.setattr(M, "_get", whole_rows)
    M._mine_gene({"about": "expression", "gene": "G", "max_results": 5})
    p = last("mine_gene")
    assert p["outcome"] == "partial"
    assert (p["page"]["total"], p["page"]["end"], p["page"]["next_offset"]) == (None, "more", 5)
    M._mine_gene({"about": "expression", "gene": "G", "max_results": 5, "offset": 15})
    assert last("mine_gene")["page"]["end"] == "capped"


@pytest.mark.parametrize("gene, assembly, annotation", [
    ("chafa.ISC494698.gnm1_hap2.ann1.X1", "chafa.ISC494698.gnm1_hap2",
     "ISC494698.gnm1_hap2.ann1"),
    ("medtr.R108.gnmHiC_1.ann1.X1", "medtr.R108.gnmHiC_1", "R108.gnmHiC_1.ann1"),
    ("medtr.A17.gnm5.ann1_6.X1", "medtr.A17.gnm5", "A17.gnm5.ann1_6"),
    ("glyd3.G1403.gnm1.ann1.X1", "glyd3.G1403.gnm1", "G1403.gnm1.ann1")])
def test_every_published_form_of_an_id_names_its_assembly(gene, assembly, annotation):
    named = records.gene_named(gene)
    assert (named["assembly"], named["annotation"]) == (assembly, annotation)
    assert M._contig_assembly(f"{assembly}.Chr01") == assembly


@pytest.mark.parametrize("fails", [False, True])
def test_a_broad_search_has_no_total_and_says_what_was_not_looked_up(
        mine, catalog, monkeypatch, fails):
    monkeypatch.setattr(M, "KEYWORD_FETCH_MAX", 600)
    shared = [(f"glyma.G{i:05d}", .5) for i in range(900)]
    TM._ranked_mines(monkeypatch, {"legumemine": [("glyma.ONLY", 1)] + shared,
                                   "glycinemine": shared}, lookup_fails=fails)
    M._keyword_search({"query": "seed", "taxon": "Glycine max", "max_results": 3})
    p = last("mine_search")
    assert (p["page"]["total"], p["page"]["end"], p["page"]["next_offset"]) == (None, "more", 3)
    assert [len(r["source_refs"]) for r in p["records"]] == [1, 2, 2]
    assert p["query"]["sort"] == "relevance_desc"
    codes = [d["code"] for d in p["diagnostics"]]
    assert "overlap.not_counted" in codes
    assert (p["outcome"], "membership.not_checked" in codes) == (
        ("partial", True) if fails else ("ok", False))


# --- markers and traits -------------------------------------------------------------------
def test_a_marker_has_one_placement_per_assembly(mine, catalog):
    mine["body"] = body(["ss1", "SNP", "glyma.Wm82.gnm2.Gm05", 100, 100],
                        ["ss1", "SNP", "glyma.Wm82.gnm4.Gm05", 250, 250],
                        ["ss1", "SNP", None, None, None])
    M._marker_position({"marker": "ss1", "taxon": "Glycine max"})
    p = last("mine_marker_position")
    placed = {r["assembly"]: r["location"]["value"] for r in p["records"]}
    assert placed["glyma.Wm82.gnm2"]["start"] == 100
    assert placed["glyma.Wm82.gnm4"]["start"] == 250
    unplaced = next(r for r in p["records"] if r["assembly"] is None)
    assert unplaced["location"]["value"] is None and unplaced["location"]["state"] == "missing"


def test_both_trait_sections_page_on_their_own_and_one_can_fail(mine, catalog):
    qtl = TM._qtl_body(TM._POD, {"Satt183": ["glyma.Wm82.gnm4.Gm16"]})

    def answer(url):
        xml, _ = TM._parse(url)
        if "GWASResult" in xml:
            return {"wasSuccessful": False, "results": [], "error": "boom"}
        return qtl(url)
    mine["body"] = answer
    M._mine_trait({"trait": "pod dehiscence", "taxon": "Glycine max"})
    p = last("mine_trait")
    assert p["query"]["mode"] == "both" and p["outcome"] == "partial"
    sections = {s["section"]: s for s in p["sections"]}
    assert sections["gwas"]["state"] == "failed" and not sections["gwas"]["record_refs"]
    assert len(sections["qtl"]["record_refs"]) == len(TM._POD) == sections["qtl"]["page"]["total"]
    assert p["page"]["next_offset"] is None          # there is no one offset for both


def test_a_p_value_keeps_the_text_it_was_published_as(mine, catalog):
    mine["body"] = body(["seed protein", "ss1", "1e-11", None, None, None, None,
                         "mixed.gwas.Bandillo_Jarquin_2015"])
    M._mine_trait({"kind": "gwas", "trait": "seed protein", "taxon": "Glycine max"})
    p = last("mine_trait")
    text = json.dumps(p["records"])
    assert p["query"]["mode"] == "gwas" and '"1e-11"' in text


# --- lis_gene_function --------------------------------------------------------------------
def test_curation_keeps_confidence_relations_and_references(curated):
    F._search({"gene": TF.GA})
    p = last("lis_gene_function")
    r = next(r for r in p["records"] if r.get("gene_id") == TF.GA)
    text = json.dumps(r)
    assert "RO:0002213" in text and "10.3389/fpls.2022.820348" in text
    assert "positively regulates" in text


def test_an_uncurated_gene_is_not_functionless_and_an_unread_mine_is_partial(curated,
                                                                             monkeypatch):
    F._search({"gene": "glyma.Wm82.gnm4.ann1.Glyma.99G000000"})
    p = last("lis_gene_function")
    assert p["outcome"] == "ok" and p["page"]["total"] in (0, None)
    monkeypatch.setattr(M, "gene_groups", lambda *a, **k: ({}, "legumemine timed out"))
    F._search({"gene": TF.GA})
    p = last("lis_gene_function")
    assert p["outcome"] == "partial"
    assert any(s["state"] == "failed" for s in p["sources"])


# --- literature ---------------------------------------------------------------------------
def test_a_source_that_failed_makes_a_search_partial(monkeypatch):
    TL.test_paper_search_labels_a_partial_answer(monkeypatch)
    p = last("paper_search")
    assert p["outcome"] == "partial"
    assert {s["system"]: s["state"] for s in p["sources"]}["Crossref"] == "failed"


def test_retractions_are_on_the_record_with_who_reported_them(monkeypatch):
    TL.test_paper_search_flags_retractions_from_both_sources(monkeypatch)
    found = last("paper_search")["records"]
    assert [r["publication"]["notice"] for r in found].count("retracted") == 2
    assert "10.1/notice" in json.dumps(found)


def test_matches_carry_their_page_and_a_miss_is_a_result(monkeypatch):
    TL._stub_pdf(monkeypatch, TL._PAPER)
    N._read_paper({"doi": "10.1/x", "pattern": "n50", "context": 0})
    p = last("read_paper")
    assert p["query"]["mode"] == "matches" and "N50" in json.dumps(p["records"])
    N._read_paper({"doi": "10.1/x", "pattern": "zzz"})
    p = last("read_paper")
    assert p["outcome"] == "ok" and "zzz" not in json.dumps(p["records"])
    assert [r["kind"] for r in p["records"]] == ["document"]       # read, and nothing matched


# --- NCBI ---------------------------------------------------------------------------------
def test_the_assembly_table_pages_out_of_every_assembly(monkeypatch):
    TN._stub_datasets(monkeypatch, TN._assemblies())
    NC._ncbi_datasets({"taxon": "Glycine max"})
    p = last("ncbi_datasets")
    assert p["page"]["total"] == 300 and p["page"]["returned"] == len(p["records"]) == 50
    assert p["records"][0]["accession"]["value"] == "GCF_000004515.6"


@pytest.mark.parametrize("args, printed, mode, kind", [
    (["--version"], None, None, None),
    (["version"], "datasets version: 18.2.1", "version", "client_version"),
    (["summary", "taxonomy", "taxon", "3847"],
     '{"reports":[{"taxonomy":{"tax_id":3847}}],"total_count":1}', "taxonomy", "dataset")])
def test_other_datasets_commands_have_their_own_modes(monkeypatch, args, printed, mode, kind):
    TN._stub_datasets(monkeypatch, printed)
    NC._ncbi_datasets({"args": args})
    p = last("ncbi_datasets")
    if mode is None:
        assert p["outcome"] == "error"
        return
    assert p["query"]["mode"] == mode and [r["kind"] for r in p["records"]] == [kind]


def test_a_gene_search_shows_part_of_what_matched(monkeypatch):
    TN._stub_entrez(monkeypatch, TN._GENE_XML)
    NC._ncbi_entrez({"db": "gene", "query": "receptor kinase"})
    p = last("ncbi_entrez")
    assert p["page"]["total"] == 1234 and p["page"]["returned"] == 2
    first, replaced = p["records"]
    assert first["aliases"] == ["PHAVU_003G044400"] and first["status"] != replaced["status"]
    assert first["region"]["start"] == 7247384 and replaced["strand"] == "-"


# --- verify_ids ---------------------------------------------------------------------------
def test_each_identifier_has_one_verdict_and_unchecked_is_not_absent(monkeypatch):
    TV._stub(monkeypatch)
    V._verify({"text": TV.DRAFT})
    p = last("verify_ids")
    assert p["query"]["mode"] == "text"
    status = {r["identifier"]: r["status"] for r in p["records"]}
    assert status["GCF_000004515.6"] == "unchecked"
    assert status[G4] == "found" and len(status) == len(p["records"])
