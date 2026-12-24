"""Structured results of gene selection (lis_gene, and the selector every gene tool takes).

The fixtures are test_gene_tools': two soybean assemblies, one bean, one pea, and faked
NCBI and LegumeMine answers. `structured_shadow` validates every packet; these tests check
what the packets say."""
import json

import pytest
from test_gene_tools import (COMMIT, GM12, P2, PV, PZ, A, Bg, Cg, _fake_ncbi,
                             _with_accession, world)  # noqa: F401
from structured_shadow import last

from lis_mcp import genes as G
from lis_mcp import tools_lis as L

ANN = "Wm82.gnm4.ann1.T8TQ"


def gene(**kw):
    L._gene(kw)
    return last("lis_gene")


def select(**selector):
    return gene(genes={"collection": ANN, **selector})


def by_label(packet):
    return {r["label"]: r for r in packet["resolutions"]}


def codes(packet):
    return {d["code"] for d in packet["diagnostics"]}


def test_one_gene_keeps_its_span_and_coding_extent_apart(world):
    p = gene(gene="GmNARK", collection=ANN)
    [r] = p["records"]
    assert p["outcome"] == "ok" and r["gene_id"] == Bg and r["assembly"] == "glyma.Wm82.gnm4"
    span, coding = r["gene_span"]["value"], r["coding_extent"]["value"]
    assert (span["start"], span["end"], span["strand"]) == (1001, 1300, "-")
    assert (coding["start"], coding["end"]) == (1041, 1250)
    assert span["source_refs"] != coding["source_refs"]
    snapshots = {s["ref"]: s["snapshot"] for s in p["sources"]}
    assert snapshots[span["source_refs"][0]].endswith("gene_models_main.gff3.gz")
    assert snapshots[coding["source_refs"][0]].endswith("gene_models_main.bed.gz")
    assert p["sources"][0]["release"] == COMMIT
    [link] = r["links"]
    assert (link["source_id"], link["target_id"], link["method"]) == ("GmNARK", Bg, "symbol")
    assert [(a["method"], a["state"]) for a in p["resolutions"][0]["attempts"]] == [
        ("id", "miss"), ("unprefixed", "miss"), ("symbol", "hit")]
    assert {(n["gene_id"], n["side"], n["ordinal"]) for n in r["neighbors"]} == {
        (A, "lower", 1), (Cg, "higher", 1)}


def test_an_absence_and_an_unread_route_are_different_results(world, monkeypatch):
    p = gene(gene="Glyma.12G777777", collection=ANN)
    assert p["outcome"] == "ok" and p["page"]["total"] == 0 and not p["records"]
    assert p["resolutions"][0]["state"] == "missing"
    real = L._fetch_gz_text
    monkeypatch.setattr(L, "_fetch_gz_text", lambda url, limit=None: (
        (None, "HTTPError: HTTP 503 https://x.example/secret") if "synonyms" in url
        else real(url, limit)))
    p = gene(gene="Glyma.12G777777", collection=ANN)
    assert p["outcome"] == "partial" and p["resolutions"][0]["state"] == "unavailable"
    assert "example" not in json.dumps(p["diagnostics"] + p["sources"])


def test_every_input_has_its_own_resolution_duplicates_included(world):
    names = ["Glyma.12G010000", "GmNARK", "Glyma12g04390", "Glyma.12G777777",
             f"{P2}.Glyma.12G040000", "GmNARK"]
    p = select(ids=names)
    assert [(r["ordinal"], r["label"]) for r in p["resolutions"]] == list(enumerate(names))
    assert [r["state"] for r in p["resolutions"]] == [
        "resolved", "resolved", "resolved", "missing", "unavailable", "resolved"]
    assert "input.other_annotation" in codes(p)
    assert [r["gene_id"] for r in p["records"]] == [A, Bg]      # reached thrice, given once
    assert {(x["source_id"], x["method"]) for x in p["records"][1]["links"]} == {
        ("GmNARK", "symbol"), ("Glyma12g04390", "synonym")}


def test_a_name_that_fits_several_genes_lists_them_all(world, monkeypatch):
    real = L._fetch_gz_text
    monkeypatch.setattr(L, "_fetch_gz_text", lambda url, limit=None: (
        (real(url)[0] + f"\n{Cg}\tGlyma12g04390\n", None) if "synonyms" in url
        else real(url, limit)))
    p = select(ids=["Glyma12g04390"])
    tried = p["resolutions"][0]["attempts"][-1]
    assert tried["method"] == "synonym" and tried["candidates"] == [Bg, Cg]
    assert p["resolutions"][0]["selected_ids"] == [Bg]
    assert "identity.multiple_candidates" in codes(p)


def test_pages_continue_and_account_for_every_input(world, monkeypatch):
    monkeypatch.setattr(G, "MAX_GENES", 2)
    first = select(region=f"{GM12}:1-2000")
    assert first["query"]["mode"] == "region"
    assert (first["page"]["total"], first["page"]["end"], first["page"]["next_offset"]) == (
        3, "more", 2)
    rest = select(region=f"{GM12}:1-2000", offset=2)
    assert rest["page"]["end"] == "exhausted"
    assert [r["gene_id"] for r in first["records"] + rest["records"]] == [A, Bg, Cg]
    monkeypatch.setattr(G, "MAX_GENES", 200)
    p = select(ids=[A, Bg, Cg], offset=2)
    assert [r["selected_ids"] for r in p["resolutions"]] == [[A], [Bg], [Cg]]
    assert [r["gene_id"] for r in p["records"]] == [Cg]


def test_ncbi_genes_carry_their_placement_or_why_there_is_none(world, monkeypatch):
    _fake_ncbi(world, monkeypatch)
    names = ["LOC100", "200", "GeneID:300", "CHS", "100"]
    p = select(ncbi=names)
    got = by_label(p)
    assert got["LOC100"]["selected_ids"] == got["100"]["selected_ids"] == [Bg]
    assert "NC_000012.1" in got["LOC100"]["attempts"][-1]["detail"]
    assert all(got[n]["state"] == "missing" for n in ("200", "GeneID:300", "CHS"))
    assert {x["method"] for x in p["records"][0]["links"]} == {"ncbi_placement"}
    assert {"NCBI Gene", "NCBI Nucleotide"} <= {s["system"] for s in p["sources"]}


def test_an_ncbi_outage_is_a_retryable_error(world, monkeypatch):
    _fake_ncbi(world, monkeypatch, fail=True)
    p = select(ncbi=["LOC100"])
    assert p["outcome"] == "error" and p["diagnostics"][0]["code"] == "source.unavailable"
    assert p["diagnostics"][0]["retryable"] and not p["records"]


def test_translation_by_name_links_source_to_target(world):
    p = gene(genes={"ids": [Bg, A], "translate_to": "Wm82.gnm2.ann1.RVB6"})
    [r] = p["records"]
    assert r["annotation"] == "Wm82.gnm2.ann1.RVB6" and r["assembly"] == "glyma.Wm82.gnm2"
    assert [(x["source_id"], x["method"]) for x in r["links"]] == [(Bg, "same_name")]
    got = by_label(p)
    assert got[Bg]["selected_ids"] == [f"{P2}.Glyma.12G040000"]
    assert got[A]["state"] == "missing" and not got[A]["selected_ids"]


def test_translation_through_families_is_labelled_as_such(world):
    p = gene(genes={"ids": [Bg], "collection": ANN, "translate_to": "G19833.gnm2.ann1.pScz"})
    assert {r["gene_id"] for r in p["records"]} == {f"{PV}.Phvul.002G100400",
                                                    f"{PV}.Phvul.002G100500"}
    assert {x["method"] for r in p["records"] for x in r["links"]} == {"family"}
    assert "translation.by_family" in codes(p)


def test_translation_through_pangene_sets(world, monkeypatch):
    _with_accession(world, monkeypatch)
    p = gene(genes={"ids": [A, Bg], "collection": ANN, "translate_to": "Zh13.gnm2.ann1.8VV3"})
    [r] = p["records"]
    assert r["gene_id"] == f"{PZ}.SoyZH13_12G008800"
    assert r["links"][0]["method"] == "pangene" and "pan1" in r["links"][0]["basis"]
    assert by_label(p)[Bg]["state"] == "missing"


def test_a_failed_pangene_lookup_leaves_genes_unverified(world, monkeypatch):
    _with_accession(world, monkeypatch, fail="error: legumemine request failed: TimeoutError")
    p = gene(genes={"ids": [A], "collection": ANN, "translate_to": "Zh13.gnm2.ann1.8VV3"})
    assert p["outcome"] == "partial" and by_label(p)[A]["state"] == "unavailable"


@pytest.mark.parametrize("args, code", [
    ({}, "input.invalid"),
    ({"gene": A, "genes": {"ids": [A]}}, "input.invalid"),
    ({"gene": "x", "collection": "No.gnm1.ann1.ZZZZ"}, "collection.not_found"),
    ({"genes": {"ids": [A], "region": "x"}}, None),
])
def test_a_call_that_cannot_be_answered_is_an_error(world, args, code):
    p = gene(**args)
    assert p["outcome"] == "error" and not p["records"] and p["page"] is None
    assert code is None or p["diagnostics"][0]["code"] == code
