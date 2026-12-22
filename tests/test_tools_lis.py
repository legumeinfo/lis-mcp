"""LIS tool tests — discovery, access-mode reporting, and gene lookup.

These now run against a fixture **catalog** rather than a fake datastore website:
`lis_find`/`lis_files` contact no network at all, and `lis_gene` reads exactly two
data files (gene models and, when needed, the synonym map) whose URLs come from the
catalog. Those two reads are stubbed here, so the whole file is network-free.
"""
import json
import sys
from types import SimpleNamespace

import pytest

from legumista_agent import tools_catalog as C
from legumista_agent import tools_lis as L

# Honour the same source-checkout override the module uses at runtime.
if C.DSCENSOR_PATH and C.DSCENSOR_PATH not in sys.path:
    sys.path.insert(0, C.DSCENSOR_PATH)
pytest.importorskip(
    "dscensor.catalog",
    reason=(
        "dscensor is an optional dependency: install it, or set "
        "LEGUMISTA_DSCENSOR_PATH to a source checkout"
    ),
)

DS = "https://data.legumeinfo.org"
ANN = "Glycine/max/annotations/Wm82.gnm4.ann1.T8TQ"
PREFIX = "glyma.Wm82.gnm4.ann1.T8TQ"

# Two genes whose IDs are prefixes of one another, so exactness is actually tested.
BED_ROWS = [
    ("glyma.Wm82.gnm4.Gm12", 2875800, 2879231,
     "glyma.Wm82.gnm4.ann1.Glyma.12G040000.1", "-",
     "glyma.Wm82.gnm4.ann1.Glyma.12G040000"),
    ("glyma.Wm82.gnm4.Gm12", 5000, 6000,
     "glyma.Wm82.gnm4.ann1.Glyma.12G0400001.1", "+",
     "glyma.Wm82.gnm4.ann1.Glyma.12G0400001"),
]
BED_TEXT = "".join(
    f"{c}\t{s}\t{e}\t{m}\t0\t{st}\t{g}\n" for c, s, e, m, st, g in BED_ROWS
)
GFF3_TEXT = "\n".join([
    "##gff-version 3",
    "#refname: glyma.Wm82.gnm2",
    "\t".join(["glyma.Wm82.gnm2.Gm06", "DAGchainer", "syntenic_region", "64390",
               "1882809", "4545.0", "-", ".",
               "Name=phavu.G19833.gnm2.Chr02;"
               "matches=phavu.G19833.gnm2.Chr02:49767515..51299643;median_Ks=0.3641"]),
    "\t".join(["glyma.Wm82.gnm2.Gm06", "DAGchainer", "syntenic_region", "9000000",
               "9500000", "200.0", "+", ".",
               "Name=phavu.G19833.gnm2.Chr03;"
               "matches=phavu.G19833.gnm2.Chr03:1000..2000;median_Ks=0.41"]),
])

SYNONYM_TEXT = "\n".join([
    "glyma.Wm82.gnm4.ann1.Glyma.12G040000.1\tGlyma12g04000",
    "glyma.Wm82.gnm4.ann1.Glyma.99G999999.1\tGlyma99g99999",  # points outside the BED
])

CATALOG = {
    "schema": 1,
    "built_at": "2026-09-08T12:00:00Z",
    "source_commit": "abc123def4567890",
    "datastore_url": DS,
    "stats": {"collections": 5},
    "gene_symbols": {
        "glyma": {
            "gmnark": {
                "gene": "glyma.Wm82.gnm4.ann1.Glyma.12G040000",
                "doi": "10.1126/science.1077937",
                "synopsis": "Long-distance control of nodule proliferation.",
            }
        }
    },
    "pairwise": [
        {"a": "glyma.Wm82.gnm2", "b": "phavu.G19833.gnm2", "kind": "synteny",
         "format": "gff3.gz", "collection": "Glycine/max/synteny/Wm82.gnm2.syn.HXNY",
         "file": "glyma.Wm82.gnm2.x.phavu.G19833.gnm2.HXNY.gff3.gz",
         "url": f"{DS}/Glycine/max/synteny/Wm82.gnm2.syn.HXNY/"
                "glyma.Wm82.gnm2.x.phavu.G19833.gnm2.HXNY.gff3.gz"},
        {"a": "glyma.Wm82.gnm2", "b": "glyma.Wm82.gnm2", "self": True,
         "epoch": "old_duplication", "kind": "synteny", "format": "gff3.gz",
         "collection": "Glycine/max/synteny/Wm82.gnm2.syn.HXNY",
         "file": "glyma.Wm82.gnm2.x.glyma.Wm82.gnm2.old_duplication.HXNY.gff3.gz",
         "url": f"{DS}/x/self.gff3.gz"},
        # medtr owns no synteny collection: it appears only as the B side.
        {"a": "glyma.Wm82.gnm2", "b": "medtr.A17_HM341.gnm4", "kind": "synteny",
         "format": "gff3.gz", "collection": "Glycine/max/synteny/Wm82.gnm2.syn.HXNY",
         "file": "glyma.Wm82.gnm2.x.medtr.A17_HM341.gnm4.HXNY.gff3.gz",
         "url": f"{DS}/x/medtr.gff3.gz"},
    ],
    "collections": [
        {
            "path": "Glycine/max/genomes/Wm82.gnm4.4PTR",
            "id": "Wm82.gnm4.4PTR", "type": "genomes",
            "genus": "Glycine", "species": "max",
            "base_url": f"{DS}/Glycine/max/genomes/Wm82.gnm4.4PTR",
            "index_status": "known", "taxid": 3847,
            "scientific_name_abbrev": "glyma",
            "chromosome_prefix": "Gm",
            "synopsis": "Williams 82 assembly v4",
            "publication_doi": "10.1111/tpj.14500",
            "genotype": ["Williams 82"],
            "files": [{"n": "glyma.Wm82.gnm4.4PTR.genome_main.fna.gz", "i": [".fai"]}],
        },
        {
            "path": ANN, "id": "Wm82.gnm4.ann1.T8TQ", "type": "annotations",
            "genus": "Glycine", "species": "max",
            "base_url": f"{DS}/{ANN}",
            "index_status": "known", "taxid": 3847,
            "scientific_name_abbrev": "glyma",
            "chromosome_prefix": "Gm",
            "synopsis": "Williams 82 annotation",
            "publication_doi": "10.1111/tpj.14500",
            "license": "Open",
            "derived_from": ["Wm82.gnm4.4PTR"],
            "files": [
                {"n": f"{PREFIX}.protein_primary.faa.gz", "i": [".fai"],
                 "description": "Protein sequences - primary only"},
                {"n": f"{PREFIX}.cds_primary.fna.gz", "i": [".fai"]},
                {"n": f"{PREFIX}.gene_models_main.gff3.gz", "i": [".tbi"]},
                {"n": f"{PREFIX}.gene_models_main.bed.gz", "i": [".tbi"]},
                {"n": f"{PREFIX}.info_synonyms.txt.gz"},
                {"n": f"{PREFIX}.legume.fam3.VLMQ.gfa.tsv.gz",
                 "description": "gene family assignments"},
            ],
        },
        {
            "path": "Glycine/max/annotations/Wm82.gnm2.ann1.RVB6",
            "id": "Wm82.gnm2.ann1.RVB6", "type": "annotations",
            "genus": "Glycine", "species": "max",
            "base_url": f"{DS}/Glycine/max/annotations/Wm82.gnm2.ann1.RVB6",
            "index_status": "known", "scientific_name_abbrev": "glyma",
            "files": [],
        },
        {
            "path": "Glycine/max/diversity/Wm82.gnm2.div.X_2020",
            "id": "Wm82.gnm2.div.X_2020", "type": "diversity",
            "genus": "Glycine", "species": "max",
            "base_url": f"{DS}/Glycine/max/diversity/Wm82.gnm2.div.X_2020",
            "index_status": "known",
            "files": [{"n": "glyma.Wm82.gnm2.div.X_2020.SNPdata.vcf.gz", "i": [".tbi"]}],
        },
        {
            # The real shape of nearly every qtl/gwas collection: no CHECKSUM.
            "path": "Glycine/max/qtl/Demo.qtl.X_1990",
            "id": "Demo.qtl.X_1990", "type": "qtl",
            "genus": "Glycine", "species": "max",
            "base_url": f"{DS}/Glycine/max/qtl/Demo.qtl.X_1990",
            "index_status": "inferred",
            "publication_doi": "10.1007/bf00226154",
            "files": [
                {"n": "glyma.Demo.qtl.X_1990.qtl.tsv.gz", "src": "predicted"},
                {"n": "glyma.Demo.qtl.X_1990.obo.tsv.gz", "src": "predicted"},
            ],
        },
        {
            "path": "Phaseolus/vulgaris/genomes/G19833.gnm2.fC0g",
            "id": "G19833.gnm2.fC0g", "type": "genomes",
            "genus": "Phaseolus", "species": "vulgaris",
            "base_url": f"{DS}/Phaseolus/vulgaris/genomes/G19833.gnm2.fC0g",
            "index_status": "known", "scientific_name_abbrev": "phavu",
            "files": [],
        },
    ],
}


@pytest.fixture(autouse=True)
def catalog(tmp_path, monkeypatch):
    """Load the fixture catalog and stub the two remaining data reads."""
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(CATALOG), encoding="utf-8")
    monkeypatch.setattr(C, "CATALOG_PATH", str(path))
    C.reset()

    fetched = []

    def fake_fetch(url, limit=None):
        fetched.append(url)
        if url.endswith(".gene_models_main.bed.gz"):
            return BED_TEXT, None
        if url.endswith((".info_synonyms.txt.gz", ".synonym.txt.gz")):
            return SYNONYM_TEXT, None
        if url.endswith(".gff3.gz"):
            return GFF3_TEXT, None
        return None, "unexpected fetch in a test"

    monkeypatch.setattr(L, "_fetch_gz_text", fake_fetch)
    # The gene span is one indexed GFF3 read in an htslib worker; real files exercise it
    # in test_gene_tools. Here it answers as the real Wm82.gnm4 NARK record does.
    monkeypatch.setattr(L, "_gene_span", lambda record, gff, contig, lo, hi, gene_id: (
        ((2875521, 2879322, "-"), [(f"{gene_id}.1", 2875521, 2879322)],
         "Leucine-rich receptor-like protein kinase family protein", "")
        if gene_id.endswith("Glyma.12G040000") else (None, [], "", "")))
    # Neighbours' descriptions are one more indexed GFF3 read; here it answers for the
    # fixture's second gene and nothing else, without starting a worker.
    monkeypatch.setattr(L, "_read_gff", lambda record, gff, regions: ([
        [_gff_gene_row(contig, lo, hi, "glyma.Wm82.gnm4.ann1.Glyma.12G0400001",
                       "Peroxidase superfamily protein; IPR000823")]
        if lo == 5001 else [] for contig, lo, hi in regions], ""))
    yield fetched
    C.reset()


def _gff_gene_row(contig, lo, hi, gene_id, note):
    return "\t".join([contig, "phytozome", "gene", str(lo), str(hi), ".", "+", ".",
                      f"ID={gene_id};Name={gene_id.rsplit('.', 2)[-2]};Note={note}"])


def _find(**kw):
    return L._find(kw)


# --- lis_find: no network at all ------------------------------------------------------
def test_find_lists_genera_with_a_count(catalog):
    out = _find()
    assert "2 genera" in out
    assert "Glycine" in out and "Phaseolus" in out
    assert catalog == []  # nothing fetched


def test_find_reports_taxid_and_abbrev(catalog):
    out = _find(taxon="Glycine max")
    assert "taxid:3847" in out and "abbrev:glyma" in out
    assert "annotations" in out and "qtl" in out


def test_find_splits_a_taxon_string(catalog):
    assert _find(taxon="Glycine max") == _find(genus="Glycine", species="max")


def test_find_lists_collections_with_publication_doi(catalog):
    out = _find(taxon="Glycine max", type="annotations")
    assert "Wm82.gnm4.ann1.T8TQ" in out
    assert "publication_doi: 10.1111/tpj.14500" in out
    assert "read_paper" in out
    assert f"path: {ANN}" in out


def test_find_query_filters_collections(catalog):
    assert "RVB6" not in _find(taxon="Glycine max", type="annotations", query="T8TQ")
    assert "no collection" in _find(taxon="Glycine max", type="annotations", query="zzz")


def test_find_query_without_a_taxon_searches_the_whole_catalog(catalog):
    """A bare id used to come back as the list of genera: the query was read only after
    a taxon and a type, so an agent holding a full id searched species one by one."""
    out = _find(query="g19833.gnm2")
    assert "1 collection(s) whose id contains 'g19833.gnm2', in the whole catalog" in out
    assert "G19833.gnm2.fC0g" in out and "taxon: Phaseolus vulgaris" in out
    assert "genera in the LIS Data Store" not in out
    out = _find(query="nonesuch")
    assert "no collection id contains 'nonesuch' in the whole catalog" in out


def test_find_query_puts_an_exact_id_first_and_honours_type(catalog):
    out = _find(query="wm82.gnm2", type="annotations")
    assert "Wm82.gnm2.ann1.RVB6" in out and "Wm82.gnm2.div.X_2020" not in out
    out = _find(query="wm82.gnm4.ann1.t8tq")
    assert out.index("Wm82.gnm4.ann1.T8TQ") < out.index("path:")


def test_find_miss_on_a_collection_built_from_a_gene_id_names_it(catalog):
    out = _find(query="glyma.Wm82.gnm4.ann1")
    assert "Written as a gene ID carries it" in out and "Wm82.gnm4.ann1.T8TQ" in out


def test_find_miss_on_a_data_type_lists_that_type(catalog):
    for q in ("genomes", "genome"):
        out = _find(query=q)
        assert "'genomes' is a data type" in out, q
        assert "Wm82.gnm4.4PTR" in out and "G19833.gnm2.fC0g" in out
        assert "Wm82.gnm4.ann1.T8TQ" not in out


def test_find_miss_on_a_taxon_name_lists_the_taxon(catalog):
    out = _find(query="Glycine max")
    assert "names a taxon, Glycine max; pass it as 'taxon'" in out


def test_find_miss_on_a_gene_id_says_what_resolves_one(catalog):
    out = _find(query="Glyma.19G194300")
    assert "reads as a gene ID" in out and "lis_gene" in out
    assert "names a taxon" not in out


def test_find_miss_on_a_gene_name_points_to_the_name_tool(catalog):
    out = _find(query="Dt1")
    assert "reads as a gene name" in out and "mine_gene_symbol" in out
    assert "reads as a gene name" not in _find(query="vulgaris")


def test_find_unknown_type_lists_the_real_ones(catalog):
    out = _find(taxon="Glycine max", type="nonesuch")
    assert "no collections" in out and "annotations" in out


def test_find_stamps_every_answer(catalog):
    """A catalog is a snapshot; staleness must be visible at the point of use."""
    for out in (_find(), _find(taxon="Glycine max"),
                _find(taxon="Glycine max", type="annotations")):
        assert "catalog built 2026-09-08T12:00:00Z" in out


# --- lis_files ------------------------------------------------------------------------
def test_files_separates_addressable_from_unindexed(catalog):
    out = L._files({"collection": ANN})
    accessible, unindexed = out.split("NOT INDEXED")
    assert "protein_primary.faa.gz" in accessible and "read_region" in accessible
    assert "gene_models_main.gff3.gz" in accessible
    assert "fasta_fetch" not in out and "tabix_query" not in out
    assert "legume.fam3.VLMQ.gfa.tsv.gz" in unindexed
    assert catalog == []  # answered entirely from memory


def test_files_reports_doi_licence_and_descriptions(catalog):
    out = L._files({"collection": ANN})
    assert "publication_doi: 10.1111/tpj.14500" in out
    assert "license: Open" in out
    assert "Protein sequences - primary only" in out


def test_files_shows_the_whole_record(catalog):
    """Everything the catalog holds about a collection is in one reply: the expression
    unit, recorded only in the catalog, was once shown by no tool at all."""
    doc = json.loads(open(C.CATALOG_PATH).read())
    rec = next(c for c in doc["collections"] if c["id"] == "Wm82.gnm4.ann1.T8TQ")
    rec.update(scientific_name="Glycine max", genotype=["Williams 82"],
               expression_unit="TPM", bioproject="PRJNA1", inherited=["bioproject"])
    open(C.CATALOG_PATH, "w").write(json.dumps(doc))
    C.reset()
    out = L._files({"collection": ANN})
    for line in ("type: annotations", "taxon: Glycine max (taxid 3847)",
                 "genotype: Williams 82", "expression_unit: TPM",
                 "derived_from: Wm82.gnm4.4PTR",
                 "bioproject: PRJNA1  (inherited from derived_from)"):
        assert line in out, line


def test_files_says_when_a_collection_records_no_publication(catalog):
    out = L._files({"collection": "Wm82.gnm2.ann1.RVB6"})
    assert "publication_doi: none — this collection records no publication of its own" \
        in out


def test_files_names_the_tool_that_reads_an_unindexed_file_whole(catalog):
    """Family assignment and synonym files are unindexed but read whole by the server;
    calling them unreadable sent an agent to fetch one with curl and grep its IDs."""
    out = L._files({"collection": ANN})
    unindexed = out.split("NOT INDEXED")[1]
    fam = unindexed.split("legume.fam3.VLMQ.gfa.tsv.gz")[1].splitlines()
    assert fam[1].strip() == ("read by a family selector: lis_gene(genes={'family': "
                              "<family id>, 'collection': 'Wm82.gnm4.ann1.T8TQ'})")
    syn = unindexed.split("info_synonyms.txt.gz")[1].splitlines()
    assert syn[1].strip() == "read by lis_gene, to resolve superseded gene IDs"


def test_files_routes_every_indexed_table_to_read_region(catalog):
    """A tabix-indexed VCF reads at a locus like any other table; bcftools is for
    analysis, which its own description says."""
    out = L._files({"collection": "Glycine/max/diversity/Wm82.gnm2.div.X_2020"})
    vcf = next(line for line in out.splitlines() if "SNPdata.vcf.gz" in line)
    following = out.split(vcf, 1)[1].splitlines()[1]
    assert "read_region(path=URL" in following


def test_files_states_how_the_file_list_was_obtained(catalog):
    """A list built from the filename convention is a good guess, not a fact. Saying
    which is the difference between an agent trusting a path and verifying it."""
    out = L._files({"collection": "Glycine/max/qtl/Demo.qtl.X_1990"})
    assert "PREDICTED from the datastore's documented filename convention" in out
    assert "may not exist" in out
    assert "publication_doi: 10.1007/bf00226154" in out  # metadata survives

    checksummed = L._files({"collection": ANN})
    assert "documented filename convention" not in checksummed  # authoritative


def test_files_reports_a_verified_list_as_confirmed(catalog, monkeypatch):
    """With --verify, autocontent has already confirmed the files exist; the tool must
    pass that distinction through rather than flattening it back to a guess."""
    record = [c for c in CATALOG["collections"] if c["type"] == "qtl"][0]
    verified = dict(record, index_status="verified",
                    files=[{"n": "glyma.Demo.qtl.X_1990.qtl.tsv.gz", "src": "verified"}])
    monkeypatch.setattr(
        C.controller(), "get_collection", lambda path: verified
    )
    out = L._files({"collection": "Glycine/max/qtl/Demo.qtl.X_1990"})
    assert "CONFIRMED to exist" in out
    assert "may not exist" not in out


def test_files_with_nothing_resolvable_says_so(catalog, monkeypatch):
    """Neither a CHECKSUM nor a documented convention: report the gap as itself."""
    record = [c for c in CATALOG["collections"] if c["type"] == "qtl"][0]
    monkeypatch.setattr(
        C.controller(), "get_collection",
        lambda path: dict(record, index_status="unknown", files=[]),
    )
    out = L._files({"collection": "Glycine/max/qtl/Demo.qtl.X_1990"})
    assert "FILE LIST UNAVAILABLE" in out
    assert "not an empty collection" in out


def test_files_accepts_path_url_and_bare_id(catalog):
    by_path = L._files({"collection": ANN})
    by_url = L._files({"collection": f"{DS}/{ANN}"})
    by_id = L._files({"collection": "Wm82.gnm4.ann1.T8TQ"})
    assert by_path == by_url == by_id


def test_files_accepts_the_forms_agents_build_from_a_gene_id(catalog):
    """Agents write the annotation as it appears inside a gene ID, with the species
    abbreviation and without the 4-character key. One collection fits each of these, so
    each names it; refusing them was the commonest empty reply in benchmark runs."""
    by_id = L._files({"collection": "Wm82.gnm4.ann1.T8TQ"})
    for spec in ("glyma.Wm82.gnm4.ann1", "Wm82.gnm4.ann1", "glyma.Wm82.gnm4.ann1.T8TQ",
                 "Glycine/max/annotations/glyma.Wm82.gnm4.ann1",
                 "Glycine/max/annotations/Wm82.gnm4.ann1"):
        assert L._files({"collection": spec}) == by_id, spec


def test_a_built_form_without_its_key_names_only_the_level_it_stops_at(catalog):
    """'Wm82.gnm4' names the genome, never an annotation on it; 'Wm82' names nothing."""
    assert "collection: Wm82.gnm4.4PTR" in L._files({"collection": "Wm82.gnm4"})
    assert "no collection with id 'Wm82'" in L._files({"collection": "Wm82"})
    assert "no collection with id" in L._files({"collection": "phavu.Wm82.gnm4.ann1"})


def test_gene_accepts_a_collection_written_as_a_gene_id_prefix(catalog):
    out = L._gene({"gene": "Glyma.12G040000", "collection": "glyma.Wm82.gnm4.ann1"})
    assert "Wm82.gnm4.ann1.T8TQ" in out and "2,875,801-2,879,231" in out


def test_match_collections_reports_every_fit_when_several_do():
    ctl = SimpleNamespace(collections=[
        {"id": "A17.gnm5.ann1.AAAA", "path": "Medicago/truncatula/annotations/A17.gnm5.ann1.AAAA",
         "scientific_name_abbrev": "medtr"},
        {"id": "A17.gnm5.ann1.BBBB", "path": "Medicago/truncatula/annotations/A17.gnm5.ann1.BBBB",
         "scientific_name_abbrev": "medtr"}])
    hits, exact = C.match_collections(ctl, "medtr.A17.gnm5.ann1")
    assert len(hits) == 2 and not exact


def test_an_ambiguous_built_form_lists_the_candidates(catalog, monkeypatch):
    ctl = C.controller()
    twin = dict(next(c for c in ctl.collections if c["id"] == "Wm82.gnm4.ann1.T8TQ"),
                id="Wm82.gnm4.ann1.ZZZZ", path="Glycine/max/annotations/Wm82.gnm4.ann1.ZZZZ")
    monkeypatch.setattr(ctl, "collections", list(ctl.collections) + [twin])
    out = L._files({"collection": "glyma.Wm82.gnm4.ann1"})
    assert "ambiguous (2 matches)" in out and "Wm82.gnm4.ann1.ZZZZ" in out


def test_files_rejects_a_non_collection_path(catalog):
    assert "not a collection path" in L._files({"collection": "Glycine/max"})
    assert "missing 'collection'" in L._files({"collection": ""})


def test_files_unknown_collection_is_an_honest_miss(catalog):
    out = L._files({"collection": "Glycine/max/genomes/Not.In.Catalog"})
    assert "no collection at" in out and "lis_find" in out


# --- lis_gene -------------------------------------------------------------------------
def test_gene_resolves_locus_and_sequence_handles(catalog):
    out = L._gene({"gene": "Glyma.12G040000", "collection": ANN})
    assert "coding extent:  glyma.Wm82.gnm4.Gm12:2,875,801-2,879,231" in out  # 0-based BED
    assert "protein: read_region(" in out and "protein_primary.faa.gz" in out
    assert "region='glyma.Wm82.gnm4.ann1.Glyma.12G040000.1'" in out
    assert "models: read_region(" in out
    assert "publication_doi: 10.1111/tpj.14500" in out


def test_gene_reads_only_the_gene_models_file(catalog):
    """Everything else — the collection, its URLs, the symbol map — is in memory."""
    L._gene({"gene": "Glyma.12G040000", "collection": ANN})
    assert catalog == [f"{DS}/{ANN}/{PREFIX}.gene_models_main.bed.gz"]


def test_gene_matching_is_exact_not_substring(catalog):
    """Glyma.12G040000 is a prefix of Glyma.12G0400001; a substring match would
    return both and silently report the wrong locus."""
    out = L._gene({"gene": "Glyma.12G040000", "collection": ANN})
    own = out.split("  neighbours:")[0]
    assert "1 model(s)" in own
    assert "5,001-6,000" not in own
    # the other gene is listed only as a neighbour, under its own ID
    assert "Glyma.12G0400001 | glyma.Wm82.gnm4.Gm12:5,001-6,000" in out


def test_gene_accepts_prefixed_and_mrna_forms(catalog):
    for gid in ("glyma.Wm82.gnm4.ann1.Glyma.12G040000",
                "glyma.Wm82.gnm4.ann1.Glyma.12G040000.1"):
        assert "2,875,801-2,879,231" in L._gene({"gene": gid, "collection": ANN})


def test_gene_derives_the_collection_from_a_qualified_id(catalog):
    """The qualified ID carries the annotation stem but not the 4-char key; the key
    now comes from the catalog rather than a directory listing."""
    out = L._gene({"gene": "glyma.Wm82.gnm4.ann1.Glyma.12G040000"})
    assert "Wm82.gnm4.ann1.T8TQ" in out and "2,875,801-2,879,231" in out


def test_gene_resolves_a_curated_symbol_from_the_catalog(catalog):
    """No traits.yml fetch: the symbol map now travels in the catalog itself."""
    out = L._gene({"gene": "GmNARK", "collection": ANN})
    assert "curated symbol 'GmNARK'" in out
    assert "carried in the catalog" in out
    assert "10.1126/science.1077937" in out
    assert "2,875,801-2,879,231" in out
    assert catalog == [f"{DS}/{ANN}/{PREFIX}.gene_models_main.bed.gz"]


def test_symbol_match_is_case_insensitive(catalog):
    assert "2,875,801-2,879,231" in L._gene({"gene": "gmnark", "collection": ANN})


def test_gene_resolves_a_superseded_id(catalog):
    out = L._gene({"gene": "Glyma12g04000", "collection": ANN})
    assert "superseded ID 'Glyma12g04000'" in out
    assert "2,875,801-2,879,231" in out


def test_exact_id_is_never_shadowed_by_an_alias(catalog):
    """An exact hit must win outright — no alias lookup, no synonym fetch."""
    out = L._gene({"gene": "Glyma.12G040000", "collection": ANN})
    assert "resolved from:" not in out
    assert not any("synonym" in url for url in catalog)


def test_alias_pointing_outside_the_collection_is_not_a_false_hit(catalog):
    """The synonym file maps Glyma99g99999 to a gene absent from this BED;
    resolving the alias must not manufacture a locus."""
    assert "no match" in L._gene({"gene": "Glyma99g99999", "collection": ANN})


def test_miss_reports_which_sources_were_consulted(catalog):
    out = L._gene({"gene": "NotAGene9", "collection": ANN})
    assert "curated symbols" in out and "synonym file" in out


def test_a_name_without_its_prefix_resolves_to_the_one_gene_it_names(catalog):
    """The genus mines can drop a name's leading token: ArachisMine's
    arahy.Tifrunner.gnm1.ann1.6J3HHE is the Data Store's ...ann1.Arahy.6J3HHE. That form
    missed, though the gene was in the collection."""
    out = L._gene({"gene": "glyma.Wm82.gnm4.ann1.12G040000", "collection": ANN})
    assert out.startswith("Glyma.12G040000 in Wm82.gnm4.ann1.T8TQ")
    assert ("resolved from: 'glyma.Wm82.gnm4.ann1.12G040000' is Glyma.12G040000 without "
            "its 'Glyma.' prefix, as the genus mines spell it") in out


def test_an_ambiguous_unprefixed_name_resolves_to_nothing():
    bed = "".join(f"c\t1\t2\t{n}.1\t0\t+\t{n}\n"
                  for n in ("abcd.Y.gnm1.ann1.Aaa.G1", "abcd.Y.gnm1.ann1.Bbb.G1",
                            "abcd.Y.gnm1.ann1.Aaa.G2"))
    assert L._unprefixed_matches(bed, "G1") == ["Aaa.G1", "Bbb.G1"]
    assert L._unprefixed_matches(bed, "G2.1") == ["Aaa.G2.1"]
    assert L._unprefixed_matches(bed, "G3") == []


def test_a_miss_lists_the_unprefixed_route(catalog):
    out = L._gene({"gene": "Glyma.99G999999", "collection": ANN})
    assert "the name without a prefix such as 'Arahy.' (the genus mines' spelling): " \
        "no match" in out


def test_a_cross_assembly_name_misses_without_a_guessed_cause(catalog):
    """A miss lists the routes that ran. It used to add, on every miss, that the name
    might be from another assembly and to pick a collection with lis_find: a guess
    that sent an agent asking for "CHS" through collection after collection. That a
    name from another assembly does not resolve is stated in the tool's description."""
    out = L._gene({"gene": "MtrunA17_Chr1g0147651", "collection": ANN})
    assert out.startswith("no match for 'MtrunA17_Chr1g0147651'")
    assert "different assembly" not in out
    tool = next(t for t in L.lis_tools() if t.name == "lis_gene")
    assert "An ID from another assembly will not resolve" in tool.description


def test_gene_requires_a_gene(catalog):
    assert "missing 'gene'" in L._gene({"gene": ""})


def test_gene_without_collection_or_qualified_id_asks_for_one(catalog):
    assert "pass 'collection'" in L._gene({"gene": "Glyma.12G040000"})


def test_gene_needs_a_gene_models_file(catalog):
    """A collection with no BED cannot answer, and says so rather than erroring out."""
    out = L._gene({"gene": "Glyma.12G040000",
                   "collection": "Glycine/max/annotations/Wm82.gnm2.ann1.RVB6"})
    assert "no gene_models_main.bed.gz" in out


# --- registry -------------------------------------------------------------------------
def test_lis_tools_are_read_only_and_well_formed():
    tools = L.lis_tools()
    assert {t.name for t in tools} == {
        "lis_find", "lis_files", "lis_gene", "lis_synteny"
    }
    for tool in tools:
        assert tool.read_only is True
        assert tool.parameters["type"] == "object"
        assert tool.parameters.get("additionalProperties") is False
        assert tool.description.strip()


def test_lis_tools_are_registered_on_the_mcp_server():
    from legumista_agent.mcp_server import _HANDLERS, build_server
    build_server()
    assert {"lis_find", "lis_files", "lis_gene", "lis_synteny"} <= set(_HANDLERS)


def test_tools_report_clearly_when_no_catalog_is_configured(monkeypatch):
    monkeypatch.setattr(C, "CATALOG_PATH", "")
    C.reset()
    try:
        from legumista_agent import catalog_source as S
        for out in (L._find({}), L._files({"collection": ANN}),
                    L._gene({"gene": "Glyma.12G040000", "collection": ANN})):
            assert "no LIS catalog is loaded" in out
            # The catalog is fetched, not built locally, so the actionable detail is
            # the URL it tried and the cache it looked in.
            assert S.catalog_url() in out
    finally:
        C.reset()


# --- lis_synteny -----------------------------------------------------------------------
def test_synteny_lists_partners_without_touching_the_network(catalog):
    """Orientation comes from the catalog's pairwise graph, derived at build time."""
    out = L._synteny({"genome": "glyma.Wm82.gnm2"})
    assert "3 partner(s)" in out
    assert "phavu.G19833.gnm2" in out and "medtr.A17_HM341.gnm4" in out
    assert catalog == []


def test_synteny_finds_pairs_stored_under_the_other_genome(catalog):
    """The directionality case. A pairwise file lives under whichever genome is the
    reference, so a genome that owns no collection appears only as the B side. Reading
    just its own collection would report no synteny at all."""
    out = L._synteny({"genome": "medtr.A17_HM341.gnm4"})
    assert "1 partner(s)" in out
    assert "glyma.Wm82.gnm2" in out
    assert "stored under the partner's collection" in out


@pytest.fixture
def with_medicago(catalog, tmp_path, monkeypatch):
    """The test catalog plus one Medicago collection, so the species is known to the
    catalog while all its synteny stays filed under a soybean collection, as in LIS."""
    doc = json.loads(json.dumps(CATALOG))
    doc["collections"].append({
        "path": "Medicago/truncatula/genomes/A17_HM341.gnm4.YTTR",
        "id": "A17_HM341.gnm4.YTTR", "type": "genomes", "genus": "Medicago",
        "species": "truncatula", "base_url": f"{DS}/Medicago/truncatula/genomes/A17_HM341.gnm4.YTTR",
        "index_status": "known", "scientific_name_abbrev": "medtr", "files": []})
    doc.setdefault("taxa", {})["Medicago/truncatula"] = {
        "abbrev": "medtr", "commonName": "barrel medic", "genus": "Medicago",
        "species": "truncatula"}
    path = tmp_path / "medicago.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr(C, "CATALOG_PATH", str(path))
    C.reset()
    yield
    C.reset()


def test_synteny_for_a_species_lists_its_assemblies_with_synteny(with_medicago):
    """A species owns no synteny collection when its pairs are filed under the partner's;
    asked by name, it must list them, not report a gap in the store."""
    for spec in ("Medicago truncatula", "medtr", "barrel medic"):
        out = L._synteny({"genome": spec})
        assert "is a taxon, Medicago truncatula" in out, spec
        assert "medtr.A17_HM341.gnm4: 1 partner(s)" in out
        assert "gap in the store" not in out
    out = L._synteny({"genome": "Glycine"})
    assert "is a taxon, Glycine" in out and "glyma.Wm82.gnm2: 3 partner(s)" in out


def test_synteny_for_a_species_with_one_assembly_goes_on_to_the_blocks(with_medicago):
    out = L._synteny({"genome": "Medicago truncatula", "partner": "glyma.Wm82.gnm2"})
    assert "is a taxon" not in out and "medtr.A17_HM341.gnm4 x glyma.Wm82.gnm2" in out


def test_synteny_never_claims_absence_for_input_it_did_not_understand(catalog):
    out = L._synteny({"genome": "not a genome"})
    assert out.startswith("error:") and "gap in the store" not in out
    out = L._synteny({"genome": "zzzzz.X1.gnm1"})
    assert "names no species in the catalog" in out and "gap in the store" not in out


def test_synteny_surfaces_self_comparisons_with_their_epoch(catalog):
    """Which whole-genome duplication a block came from is the informative part; a
    generic 'paralog mode' would discard it."""
    out = L._synteny({"genome": "glyma.Wm82.gnm2"})
    assert "self-comparison, old_duplication" in out


def test_synteny_parses_blocks_with_score_and_ks(catalog):
    out = L._synteny({"genome": "glyma.Wm82.gnm2", "partner": "phavu.G19833.gnm2",
                      "region": "glyma.Wm82.gnm2.Gm06:64390-1882809"})
    assert "glyma.Wm82.gnm2.Gm06:64390-1882809" in out
    assert "phavu.G19833.gnm2.Chr02:49767515-51299643" in out
    assert "score=4545.0" in out and "median_Ks=0.3641" in out


def test_synteny_region_filter_excludes_non_overlapping_blocks(catalog):
    out = L._synteny({"genome": "glyma.Wm82.gnm2", "partner": "phavu.G19833.gnm2",
                      "region": "glyma.Wm82.gnm2.Gm06:64390-1882809"})
    assert "1 of 1 block(s)" in out
    assert "Chr03" not in out          # the 9Mb block is outside the region


def test_synteny_empty_region_is_a_result_not_an_error(catalog):
    """Three outcomes must stay distinct: wrong assembly, no overlap, fetch failure."""
    out = L._synteny({"genome": "glyma.Wm82.gnm2", "partner": "phavu.G19833.gnm2",
                      "region": "glyma.Wm82.gnm2.Gm06:1-100"})
    assert "no blocks overlap" in out
    assert "not an error" in out


def test_synteny_routes_when_the_assembly_has_none(catalog):
    """Synteny is published for one, usually old, assembly per species. The common
    request arrives on a newer one; naming the alternative turns a dead end into a
    next step."""
    out = L._synteny({"gene": "glyma.Wm82.gnm4.ann1.Glyma.12G040000"})
    assert "no synteny or alignment data for 'glyma.Wm82.gnm4'" in out
    assert "glyma.Wm82.gnm2" in out
    assert "lis_find(" in out


def test_synteny_takes_the_assembly_from_a_gene_id(catalog):
    by_gene = L._synteny({"gene": "glyma.Wm82.gnm2.ann1.Glyma.01G000100"})
    by_genome = L._synteny({"genome": "glyma.Wm82.gnm2"})
    assert by_gene == by_genome


def test_synteny_caps_blocks_and_reports_the_total(catalog):
    out = L._synteny({"genome": "glyma.Wm82.gnm2", "partner": "phavu.G19833.gnm2",
                      "max_blocks": 1})
    assert "1 of 2 block(s)" in out and "[capped]" in out


def test_synteny_unknown_partner_lists_the_real_ones(catalog):
    out = L._synteny({"genome": "glyma.Wm82.gnm2", "partner": "nosuch.X.gnm1"})
    assert "no synteny file pairs" in out and "phavu.G19833.gnm2" in out


def test_synteny_needs_a_genome_or_gene(catalog):
    assert "pass 'genome'" in L._synteny({})


def test_synteny_region_parse_errors_are_reported(catalog):
    out = L._synteny({"genome": "glyma.Wm82.gnm2", "partner": "phavu.G19833.gnm2",
                      "region": "glyma.Wm82.gnm2.Gm06:500-100"})
    assert "start > end" in out


# --- lis_gene: a miss reports only the routes that ran (L-03) -------------------------
def test_unreadable_synonym_file_makes_the_miss_incomplete(catalog, monkeypatch):
    """A synonym file that exists but cannot be downloaded means the superseded-ID route
    did NOT run. Reporting "no match ... consulted the synonym file" would turn an outage
    into a confident absence."""
    real_fetch = L._fetch_gz_text
    monkeypatch.setattr(L, "_fetch_gz_text", lambda url, limit=None: (
        (None, "URLError: <urlopen error timed out>") if "synonyms" in url
        else real_fetch(url, limit)))
    out = L._gene({"gene": "Glyma01g00210", "collection": ANN})
    assert "INCOMPLETE SEARCH" in out
    assert "NOT CHECKED superseded IDs" in out and "could not be read" in out
    assert "unverified rather than absent" in out


def test_miss_without_a_synonym_file_says_the_route_is_unavailable(catalog, monkeypatch):
    """Most annotations publish no synonym file. That is a fact about the collection:
    the miss is complete, and must not claim a synonym check that never happened."""
    record = next(c for c in CATALOG["collections"] if c["path"] == ANN)
    bare = dict(record, files=[f for f in record["files"] if "synonym" not in f["n"]])
    monkeypatch.setattr(C.controller(), "get_collection", lambda path: bare)
    out = L._gene({"gene": "Glyma01g00210", "collection": ANN})
    assert "unavailable superseded IDs: this collection publishes no synonym file" in out
    assert "INCOMPLETE" not in out
    assert not any("synonym" in url for url in catalog)


def test_symbol_curated_on_another_annotation_routes_there(catalog, monkeypatch):
    """GmNARK is curated against gnm4. Asked on a gnm2 annotation, the reply must name
    the annotation that has it rather than report a bare miss."""
    gnm2 = next(c for c in CATALOG["collections"] if c["id"] == "Wm82.gnm2.ann1.RVB6")
    with_bed = dict(gnm2, files=[{"n": "glyma.Wm82.gnm2.ann1.RVB6.gene_models_main.bed.gz",
                                  "i": [".tbi"]}])
    monkeypatch.setattr(C.controller(), "get_collection",
                        lambda path: with_bed if "RVB6" in path else None)
    gnm2_bed = ("glyma.Wm82.gnm2.Gm12\t100\t200\tglyma.Wm82.gnm2.ann1.Glyma12g04000.1\t0"
                "\t+\tglyma.Wm82.gnm2.ann1.Glyma12g04000\n")
    real_fetch = L._fetch_gz_text
    monkeypatch.setattr(L, "_fetch_gz_text", lambda url, limit=None: (
        (gnm2_bed, None) if "RVB6" in url else real_fetch(url, limit)))
    out = L._gene({"gene": "GmNARK", "collection": gnm2["path"]})
    assert ("is the symbol for glyma.Wm82.gnm4.ann1.Glyma.12G040000, which is not in "
            "this annotation") in out
    assert f"rerun with collection='{ANN}'" in out


# --- lis_synteny: orientation and coverage (L-04) -------------------------------------
# The fixture's medtr pair is stored under glyma's collection, so for a medtr caller the
# file's column 1 is the PARTNER (glyma) and medtr is the `matches=` side.
MEDTR_GFF3 = "\n".join([
    "##gff-version 3",
    "\t".join(["glyma.Wm82.gnm2.Gm01", "DAGchainer", "syntenic_region", "20000",
               "480000", "50.0", "-", ".",
               "Name=medtr.A17_HM341.gnm4.chr9;"
               "matches=medtr.A17_HM341.gnm4.chr9:10..90;median_Ks=0.9"]),
])


def test_partner_stored_file_is_read_from_the_requested_genomes_side(catalog, monkeypatch):
    """Regression for the coordinate swap: the region filter and the left-hand column
    must both be the requested genome, whichever collection the file is stored under."""
    real_fetch = L._fetch_gz_text
    monkeypatch.setattr(L, "_fetch_gz_text", lambda url, limit=None: (
        (MEDTR_GFF3, None) if url.endswith("medtr.gff3.gz") else real_fetch(url, limit)))
    out = L._synteny({"genome": "medtr.A17_HM341.gnm4", "partner": "glyma.Wm82.gnm2",
                      "region": "medtr.A17_HM341.gnm4.chr9:1-100"})
    assert "no blocks overlap" not in out
    assert ("medtr.A17_HM341.gnm4.chr9:10-90  ->  glyma.Wm82.gnm2.Gm01:20000-480000"
            in out)
    assert "columns swapped so the left side is medtr.A17_HM341.gnm4" in out


def _pairs_catalog(tmp_path, monkeypatch, extra):
    doc = dict(CATALOG, pairwise=CATALOG["pairwise"] + extra)
    path = tmp_path / "pairs.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr(C, "CATALOG_PATH", str(path))
    C.reset()


def _pair(a, b):
    return {"a": a, "b": b, "kind": "synteny", "format": "gff3.gz",
            "collection": f"{a}/synteny", "file": f"{a}.x.{b}.gff3.gz",
            "url": f"{DS}/x/{a}.x.{b}.gff3.gz"}


SEVEN = ["aradu.V14167.gnm1", "araip.K30076.gnm1", "cajca.ICPL87119.gnm1",
         "cicar.CDCFrontier.gnm3", "lotja.MG20.gnm3", "vigra.VC1973A.gnm7",
         "vigun.IT97K-499-35.gnm1"]


def test_synteny_reads_every_partner_once_and_names_any_left_unread(catalog, tmp_path,
                                                                    monkeypatch):
    """Ten partners (seven added, three in the fixture), three of them also published
    under the partner's collection. Every partner is read once, duplicates are counted,
    and a lowered max_partners names what was not read instead of dropping it."""
    glyma = "glyma.Wm82.gnm2"
    extra = ([_pair(SEVEN[0], glyma), _pair(SEVEN[1], glyma)]    # duplicate seen first
             + [_pair(glyma, p) for p in SEVEN]
             + [_pair(SEVEN[2], glyma)])                          # duplicate seen last
    _pairs_catalog(tmp_path, monkeypatch, extra)
    region = "glyma.Wm82.gnm2.Gm06:64390-1882809"

    out = L._synteny({"genome": glyma, "region": region})
    assert ("read 10 of 10 synteny file(s) covering 10 partner(s); skipped 3 "
            "duplicate(s)") in out
    assert "columns swapped" not in out        # the natively oriented copy was kept
    assert "NOT READ" not in out

    capped = L._synteny({"genome": glyma, "region": region, "max_partners": 4})
    assert "read 4 of 10 synteny file(s)" in capped
    assert "NOT READ (max_partners reached): " in capped
    assert "vigun.IT97K-499-35.gnm1" in capped.split("NOT READ", 1)[1]


def test_unreadable_synteny_file_is_unknown_and_all_unreadable_is_an_error(catalog,
                                                                         monkeypatch):
    real_fetch = L._fetch_gz_text
    region = "glyma.Wm82.gnm2.Gm06:64390-1882809"
    monkeypatch.setattr(L, "_fetch_gz_text", lambda url, limit=None: (
        (None, "HTTPError: HTTP Error 503") if "medtr" in url else real_fetch(url, limit)))
    out = L._synteny({"genome": "glyma.Wm82.gnm2", "region": region})
    assert "medtr.A17_HM341.gnm4: COULD NOT READ" in out
    assert "unknown, not absent" in out
    assert not out.startswith("error:")          # the other partners still answered

    monkeypatch.setattr(L, "_fetch_gz_text",
                        lambda url, limit=None: (None, "HTTPError: HTTP Error 503"))
    out = L._synteny({"genome": "glyma.Wm82.gnm2", "region": region})
    assert out.is_error                          # sent with isError: true
    assert out.text.startswith("error: could not read any synteny file for glyma.Wm82.gnm2")


def test_gene_locus_names_its_assembly_and_convention(catalog):
    """Coordinates without their assembly are the commonest cross-assembly mistake."""
    out = L._gene({"gene": "Glyma.12G040000", "collection": ANN})
    assert "coordinates: assembly glyma.Wm82.gnm4; 1-based, inclusive" in out


def test_the_bed_locus_is_called_the_coding_extent(catalog):
    """gene_models_main.bed holds each transcript's first-to-last CDS base (LIS builds it
    with gff_to_bed7_mRNA.awk), so the UTRs are outside it. Calling it the mRNA extent
    once led to flanks measured from inside the 5' UTR."""
    out = L._gene({"gene": "glyma.Wm82.gnm4.ann1.Glyma.12G040000"})
    assert "coding extent:  glyma.Wm82.gnm4.Gm12:2,875,801-2,879,231 (-)" in out
    assert "excludes the UTRs" in out and "mRNA extent" not in out



def test_the_gene_span_comes_from_the_gff3_and_sets_the_region(catalog):
    """The BED's coding extent leaves out the UTRs; the GFF3's gene row does not."""
    out = L._gene({"gene": "GmNARK", "collection": ANN})
    assert "gene span:  glyma.Wm82.gnm4.Gm12:2,875,521-2,879,322 (-)" in out
    assert "UTRs included" in out
    assert "region string for read_region/samtools (gene span): " \
        "glyma.Wm82.gnm4.Gm12:2875521-2879322" in out
    assert "region='glyma.Wm82.gnm4.Gm12:2875521-2879322'" in out       # the models call


def test_an_unreadable_gff3_leaves_the_span_not_checked(catalog, monkeypatch):
    monkeypatch.setattr(L, "_gene_span", lambda *a: (None, [], "", "timed out"))
    out = L._gene({"gene": "Glyma.12G040000", "collection": ANN})
    assert "gene span:  NOT CHECKED — timed out" in out
    assert "(coding extent; widen it to take in the UTRs): " \
        "glyma.Wm82.gnm4.Gm12:2875801-2879231" in out


def test_a_gene_without_a_gff3_row_says_so(catalog):
    out = L._gene({"gene": "Glyma.12G0400001", "collection": ANN})
    assert "NOT CHECKED — no gene row with ID" in out


def test_a_miss_on_a_function_name_points_to_the_description_search(catalog):
    """'CHS' is a function, not a name. With nowhere to go, an agent grepped gene IDs
    for its letters and reported Arahy.CHS32V, a dynamin, as a chalcone synthase."""
    out = L._gene({"gene": "CHS", "collection": ANN})
    assert "looks like a function or abbreviation" in out
    assert "mine_gene_description" in out
    assert "looks like a function" not in L._gene({"gene": "Glyma.12G0400001",
                                                  "collection": ANN})


# --- neighbours of one gene (L9) ------------------------------------------------------
def _row_bed(n, contig="glyma.Wm82.gnm4.Gm18"):
    """n genes, 10 kb apart, IDs Glyma.18G0000{i}; gene 3 has two models."""
    rows = []
    for i in range(n):
        gene = f"glyma.Wm82.gnm4.ann1.Glyma.18G0000{i:02d}"
        rows.append(f"{contig}\t{i * 10000}\t{i * 10000 + 2000}\t{gene}.1\t0\t+\t{gene}")
        if i == 3:
            rows.append(f"{contig}\t{i * 10000 - 500}\t{i * 10000 + 2500}\t{gene}.2\t0\t+\t{gene}")
    rows.append("glyma.Wm82.gnm4.Gm01\t0\t100\tglyma.Wm82.gnm4.ann1.Glyma.01G000100.1\t0\t+\t"
                "glyma.Wm82.gnm4.ann1.Glyma.01G000100")
    return "\n".join(rows)


def test_bed_genes_merge_models_and_keep_one_contig():
    genes = L._bed_genes(_row_bed(5), "glyma.Wm82.gnm4.Gm18")
    assert [g[0][-2:] for g in genes] == ["00", "01", "02", "03", "04"]
    assert genes[3][1:3] == (29501, 32500)          # both models of gene 3, 1-based


def test_neighbours_list_each_side_with_descriptions_and_the_region_call(monkeypatch):
    monkeypatch.setattr(L, "NEIGHBOURS", 2)
    monkeypatch.setattr(L, "_read_gff", lambda record, gff, regions: ([
        [_gff_gene_row(c, lo, hi, f"glyma.Wm82.gnm4.ann1.Glyma.18G0000{(lo - 1) // 10000:02d}",
                       f"protein {(lo - 1) // 10000}; IPR0")] for c, lo, hi in regions], ""))
    lines = L._neighbour_lines({}, "x.gff3.gz", _row_bed(8), "glyma.Wm82.gnm4.Gm18",
                               "glyma.Wm82.gnm4.ann1.Glyma.18G000005")
    text = "\n".join(lines)
    assert "the 2 gene(s) before and 2 after it" in lines[0]
    assert "-2 glyma.Wm82.gnm4.ann1.Glyma.18G000003 | glyma.Wm82.gnm4.Gm18:29,501-32,500" in text
    assert "+2 glyma.Wm82.gnm4.ann1.Glyma.18G000007" in text and "protein 7" in text
    assert "Glyma.18G000002" not in text and "Glyma.18G000008" not in text
    assert "lis_gene(genes={'region': 'glyma.Wm82.gnm4.Gm18:29501-72000'})" in text


def test_neighbours_stop_at_the_contig_end_and_say_when_descriptions_were_not_read(monkeypatch):
    monkeypatch.setattr(L, "NEIGHBOURS", 3)
    monkeypatch.setattr(L, "_read_gff", lambda record, gff, regions: ([], "worker failed"))
    lines = L._neighbour_lines({}, "x.gff3.gz", _row_bed(3), "glyma.Wm82.gnm4.Gm18",
                               "glyma.Wm82.gnm4.ann1.Glyma.18G000000")
    text = "\n".join(lines)
    assert "the 0 gene(s) before and 2 after it" in lines[0]
    assert "[coding extent] | description NOT CHECKED" in text
    assert "descriptions NOT CHECKED — worker failed." in text


def test_no_neighbours_for_a_gene_alone_on_its_contig():
    assert L._neighbour_lines({}, None, _row_bed(2), "glyma.Wm82.gnm4.Gm01",
                              "glyma.Wm82.gnm4.ann1.Glyma.01G000100") == []


def test_one_gene_reply_lists_its_neighbours(catalog):
    out = L._gene({"gene": "Glyma.12G040000", "collection": ANN})
    assert "neighbours: the 1 gene(s) before and 0 after it on glyma.Wm82.gnm4.Gm12" in out
    assert "Peroxidase superfamily protein" in out
    # the collection's DOI still closes the gene's own entry, after the neighbours
    assert out.index("neighbours:") < out.index("publication_doi: 10.1111/tpj.14500")


# --- lis_find: one discovery tool, drilled into by its arguments ----------------------
def test_find_without_arguments_is_the_full_catalog_map(catalog):
    from legumista_agent.tools_catalog import catalog_map
    out = _find()
    assert out.startswith(catalog_map().splitlines()[0])
    assert "Pass 'taxon' for one species or genus" in out and "'type'" in out


def test_find_with_needs_lists_the_species_that_hold_every_type(catalog):
    out = _find(needs=["annotations", "qtl"])
    assert "species hold ALL of: annotations, qtl" in out and "Glycine max" in out


def test_find_taxon_summary_has_counts_partners_and_identifiers(catalog):
    """The survey's counts, plus what lis_find always gave: taxid and abbreviation."""
    out = _find(taxon="Glycine max")
    assert "collections across" in out and "taxid:3847" in out
    assert "Pass 'type' to list its collections" in out


def test_find_type_lists_collections_in_a_genus_or_the_whole_catalog(catalog):
    """These used to ignore the type and list species or genera instead."""
    for out in (_find(taxon="Glycine", type="annotations"), _find(type="annotations")):
        assert "Wm82.gnm4.ann1.T8TQ" in out and "across species" in out
        assert "taxon: Glycine max" in out
