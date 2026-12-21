"""Catalog tool tests — the resident whole-store surface.

These exercise legumista's use of DSCensor's `CatalogController` in-process (no
HTTP server), the graceful-absence behaviour when the optional dependency or the
catalog file is missing, and the hand-off between the catalog and the live
`lis_files` path.

A tiny catalog document stands in for the real one, so the tests pin our wiring
rather than the contents of the datastore.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from legumista_agent import tools_catalog as C
from legumista_agent import tools_lis as L

# Honour the same source-checkout override the module uses at runtime, so these
# tests run against a dscensor working tree without installing it (and its
# server-only aiohttp/uvloop dependencies).
if C.DSCENSOR_PATH and C.DSCENSOR_PATH not in sys.path:
    sys.path.insert(0, C.DSCENSOR_PATH)
pytest.importorskip(
    "dscensor.catalog",
    reason=(
        "dscensor is an optional dependency: install it, or set "
        "LEGUMISTA_DSCENSOR_PATH to a source checkout"
    ),
)

CATALOG = {
    "schema": 1,
    "built_at": "2026-09-08T12:00:00Z",
    "source_commit": "abc123def4567890",
    "datastore_url": "https://data.legumeinfo.org",
    "stats": {"collections": 4},
    "taxa": {
        "Glycine/max": {"commonName": "soybean", "abbrev": "glyma", "taxid": 3847},
        "Phaseolus/vulgaris": {"commonName": "common bean", "abbrev": "phavu"},
    },
    "collections": [
        {
            "path": "Glycine/max/genomes/Wm82.gnm4.4PTR",
            "id": "Wm82.gnm4.4PTR",
            "type": "genomes",
            "genus": "Glycine",
            "species": "max",
            "base_url": "https://data.legumeinfo.org/Glycine/max/genomes/Wm82.gnm4.4PTR",
            "index_status": "known",
            "synopsis": "Williams 82 assembly v4",
            "publication_doi": "10.1111/tpj.14500",
            "publication_title": "Three reference-quality genome assemblies",
            "license": "Open",
            "files": [{"n": "glyma.Wm82.gnm4.4PTR.genome_main.fna.gz", "i": [".fai"]}],
        },
        {
            "path": "Glycine/max/annotations/Wm82.gnm4.ann1.T8TQ",
            "id": "Wm82.gnm4.ann1.T8TQ",
            "type": "annotations",
            "genus": "Glycine",
            "species": "max",
            "base_url": "https://data.legumeinfo.org/Glycine/max/annotations/Wm82.gnm4.ann1.T8TQ",
            "index_status": "known",
            "publication_doi": "10.1111/tpj.14500",
            "publication_title": "Three reference-quality genome assemblies",
            "derived_from": ["Wm82.gnm4.4PTR"],
            "files": [
                {
                    "n": "glyma.Wm82.gnm4.ann1.T8TQ.protein_primary.faa.gz",
                    "i": [".fai"],
                    "description": "Protein sequences - primary only",
                },
                {"n": "glyma.Wm82.gnm4.ann1.T8TQ.info_annot.txt.gz"},
            ],
        },
        {
            "path": "Glycine/max/qtl/Demo.qtl.X_1990",
            "id": "Demo.qtl.X_1990",
            "type": "qtl",
            "genus": "Glycine",
            "species": "max",
            "base_url": "https://data.legumeinfo.org/Glycine/max/qtl/Demo.qtl.X_1990",
            "index_status": "unknown",
            "publication_doi": "10.1007/bf00226154",
            "files": [],
        },
        {
            "path": "Phaseolus/vulgaris/diversity/G19833.gnm1.div.X",
            "id": "G19833.gnm1.div.X",
            "type": "diversity",
            "genus": "Phaseolus",
            "species": "vulgaris",
            "base_url": "https://data.legumeinfo.org/Phaseolus/vulgaris/diversity/G19833.gnm1.div.X",
            "index_status": "known",
            "files": [],
        },
        {
            "path": "Phaseolus/vulgaris/expression/G19833.gnm1.expr.X",
            "id": "G19833.gnm1.expr.X",
            "type": "expression",
            "genus": "Phaseolus",
            "species": "vulgaris",
            "base_url": "https://data.legumeinfo.org/Phaseolus/vulgaris/expression/G19833.gnm1.expr.X",
            "index_status": "known",
            "files": [],
        },
    ],
}


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    """Point the tools at a fixture catalog and reset the lazy loader."""
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(CATALOG), encoding="utf-8")
    monkeypatch.setattr(C, "CATALOG_PATH", str(path))
    # lis_lineage checks each DOI's retraction status; answer "no notices" by default so
    # no test depends on the network guard's STATUS UNKNOWN text. Tests about flags
    # override this.
    from legumista_agent import pubstatus
    monkeypatch.setattr(pubstatus, "check_doi",
                        lambda doi: {"status": "ok", "notices": [], "checked": "crossref"})
    C.reset()
    yield str(path)
    C.reset()


@pytest.fixture
def no_catalog(monkeypatch):
    monkeypatch.setattr(C, "CATALOG_PATH", "")
    C.reset()
    yield
    C.reset()


def _survey(**kw):
    return C._survey(kw)


# --- availability ---------------------------------------------------------------------
def test_tools_are_registered_read_only():
    tools = {t.name: t for t in C.catalog_tools()}
    assert set(tools) == {"lis_survey", "lis_lineage"}
    for tool in tools.values():
        assert tool.read_only is True
        assert tool.parameters.get("additionalProperties") is False


def test_without_a_catalog_the_tools_explain_rather_than_fail(no_catalog):
    """A missing catalog is a configuration state, not an error. The message must say
    how to fix it — and since the catalog is now downloaded rather than built locally,
    the fix is the URL and the cache, not a `populate-catalog` invocation."""
    from legumista_agent import catalog_source as _S
    out = _survey()
    assert "no LIS catalog is loaded" in out
    assert _S.catalog_url() in out, "must name the URL it would have fetched"
    assert str(_S.cache_path()) in out, "must name where it looked"
    assert "pin" in out, "must mention the local-file escape hatch"


def test_a_broken_catalog_does_not_raise(tmp_path, monkeypatch):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(C, "CATALOG_PATH", str(bad))
    C.reset()
    try:
        assert "no LIS catalog is loaded" in _survey()
    finally:
        C.reset()


def test_unsupported_schema_is_refused_not_guessed(tmp_path, monkeypatch):
    """DSCensor rejects an unknown schema; legumista must surface that as an
    unavailable catalog rather than crashing or half-reading it."""
    future = tmp_path / "future.json"
    future.write_text(json.dumps({"schema": 99, "collections": []}), encoding="utf-8")
    monkeypatch.setattr(C, "CATALOG_PATH", str(future))
    C.reset()
    try:
        assert "no LIS catalog is loaded" in _survey()
    finally:
        C.reset()


def test_loading_is_attempted_once(catalog, monkeypatch):
    """The lazy load must not retry per call; a missing catalog is expected."""
    calls = []
    real = C._import_controller

    def counted():
        calls.append(1)
        return real()

    monkeypatch.setattr(C, "_import_controller", counted)
    C.reset()
    _survey()
    _survey()
    assert len(calls) == 1


# --- provenance -----------------------------------------------------------------------
def test_every_answer_names_the_catalog_that_produced_it(catalog):
    """A cached catalog is only as good as its last build, so staleness has to be
    visible at the point of use rather than discovered later."""
    for out in (_survey(), _survey(taxon="Glycine max"),
                C._lineage({"collection": "Wm82.gnm4.ann1.T8TQ"})):
        assert "catalog built 2026-09-08T12:00:00Z" in out
        assert "abc123de" in out  # short commit


# --- lis_survey -----------------------------------------------------------------------
def test_survey_without_arguments_returns_the_full_catalog_map(catalog):
    """The no-argument survey is the discovery call: the same map the full toolset puts
    in its instructions, so the public toolset and clients that cut the instructions
    short reach every species, its names and its counts in one call."""
    out = _survey()
    assert C.catalog_map().strip() in out
    assert "Glycine max" in out and "Phaseolus" in out
    assert "genera" in out and "collections" in out


def test_survey_reports_types_for_a_species(catalog):
    out = _survey(taxon="Glycine max")
    assert "annotations" in out and "genomes" in out and "qtl" in out
    assert "Phaseolus" not in out


def test_survey_answers_co_availability(catalog):
    """The question a crawl cannot answer, because absence has no URL to follow."""
    out = _survey(needs=["diversity", "expression"])
    assert "1 species hold ALL of" in out
    assert "Phaseolus vulgaris" in out
    assert "Glycine max" not in out


def test_survey_reports_a_genuine_zero_as_an_answer(catalog):
    """Zero matches is a finding, not a lookup failure — say so explicitly."""
    out = _survey(needs=["diversity", "gwas"])
    assert "0 species hold ALL of" in out
    assert "not a lookup failure" in out


def test_survey_unknown_taxon_is_not_an_error(catalog):
    out = _survey(taxon="Nonexistent species")
    assert "does not match any taxon in the LIS catalog" in out
    assert not out.startswith("error:")


def test_survey_rejects_a_misspelled_type_instead_of_answering_zero(catalog):
    out = _survey(needs=["expressions"])
    assert "unknown data type(s): 'expressions'" in out and "species hold ALL" not in out


def test_survey_resolves_common_names_and_abbreviations(catalog):
    for name in ("soybean", "glyma", "glycine_max", "GLYCINE MAX"):
        out = _survey(taxon=name)
        assert "Glycine max:" in out, name


# --- lis_lineage ----------------------------------------------------------------------
def test_lineage_walks_to_the_parent_genome(catalog):
    out = C._lineage({"collection": "Wm82.gnm4.ann1.T8TQ"})
    assert "Wm82.gnm4.ann1.T8TQ" in out
    assert "derived from Wm82.gnm4.4PTR" in out


def test_lineage_accepts_a_collection_built_from_a_gene_id(catalog):
    out = C._lineage({"collection": "glyma.Wm82.gnm4.ann1"})
    assert "lineage of Wm82.gnm4.ann1.T8TQ" in out
    assert "derived from Wm82.gnm4.4PTR" in out


def test_lineage_dedupes_the_citation_bundle(catalog):
    """The annotation and its genome share a DOI; citing must not double-count."""
    out = C._lineage({"collection": "Wm82.gnm4.ann1.T8TQ"})
    assert "1 publication(s)" in out
    assert out.count("10.1111/tpj.14500") == 3  # once per chain entry, once in bundle


def test_lineage_accepts_a_full_path(catalog):
    """Agents carry paths around; accept either form."""
    by_path = C._lineage({"collection": "Glycine/max/annotations/Wm82.gnm4.ann1.T8TQ"})
    by_id = C._lineage({"collection": "Wm82.gnm4.ann1.T8TQ"})
    assert by_path == by_id


def test_lineage_says_when_the_collection_has_no_publication_of_its_own(catalog):
    """Its parent's DOI was the only one listed, and was cited as the collection's."""
    doc = json.loads(open(C.CATALOG_PATH).read())
    child = next(c for c in doc["collections"] if c.get("derived_from"))
    child.pop("publication_doi", None)
    open(C.CATALOG_PATH, "w").write(json.dumps(doc))
    C.reset()
    out = C._lineage({"collection": child["id"]})
    assert "doi: none recorded for this collection" in out
    assert f"{child['id']} records NO publication of its own" in out


def test_lineage_miss_and_missing_argument_are_distinct(catalog):
    assert "missing 'collection'" in C._lineage({"collection": ""})
    assert "no collection with id" in C._lineage({"collection": "NoSuchThing"})


# --- shared plumbing with tools_lis ---------------------------------------------------
def test_tools_lis_reads_through_this_controller(catalog):
    """tools_lis and tools_catalog must share one loaded catalog, not two."""
    from legumista_agent import tools_lis as L

    out = L._files({"collection": "Glycine/max/annotations/Wm82.gnm4.ann1.T8TQ"})
    assert "2 data file(s)" in out
    assert "abc123de" in out  # the same build stamp these tools report


def test_catalog_absence_disables_lis_tools_too(no_catalog):
    """There is no live fallback any more: without a catalog the lis_* tools say so
    rather than silently reaching for the network."""
    from legumista_agent import tools_lis as L

    assert "no LIS catalog is loaded" in L._find({})
    assert "no LIS catalog is loaded" in L._files({"collection": "a/b/c/d"})


# --- the resident map ------------------------------------------------------------------
def test_map_is_empty_without_a_catalog(no_catalog):
    """The instructions must never advertise knowledge the server does not have."""
    assert C.catalog_map() == ""


def test_map_has_one_line_per_species_with_names_and_counts(catalog):
    lines = C.catalog_map().splitlines()
    glycine = [l for l in lines if l.startswith("Glycine max")][0]
    assert glycine.startswith("Glycine max (soybean, glyma):")
    assert "genomes=1" in glycine and "annotations=1" in glycine and "qtl=1" in glycine


def test_map_omits_zero_counts_entirely(catalog):
    """Absence is conveyed by omission, which is why the preamble must state the rule.
    Padding with `type=0` would cost tokens and read as noise."""
    glycine = [l for l in C.catalog_map().splitlines() if l.startswith("Glycine max")][0]
    assert "=0" not in glycine
    assert "expression" not in glycine  # Glycine has none in the fixture


def test_map_states_the_three_load_bearing_rules(catalog):
    """Each of these prevents a specific failure: reading a short line as an incomplete
    map, emitting a malformed lis_find(type=...), and confabulating collection ids."""
    # the preamble is wrapped for legibility, so compare on normalised whitespace
    text = " ".join(C.catalog_map().split())
    assert "ZERO collections of that type" in text
    assert "`lis_find(type=...)` accepts" in text
    assert "no collection names, no file lists and no gene loci" in text


def test_map_carries_the_build_stamp(catalog):
    """A prompt-resident fact needs the same provenance a tool reply has."""
    assert "abc123de" in C.catalog_map().splitlines()[0]


def test_map_glosses_only_the_types_present(catalog):
    """The glossary is bounded by what the store actually holds, not by our dictionary."""
    text = C.catalog_map()
    assert "qtl = linkage QTL studies" in text
    assert "methylation" not in text  # absent from the fixture


def test_map_stays_small_enough_to_be_resident(catalog):
    """Bounded cardinality is the whole justification: one line per species. If this
    ever grows past a few thousand tokens it no longer belongs in the instructions."""
    assert len(C.catalog_map()) < 20_000


def test_full_instructions_include_the_map_when_a_catalog_is_loaded(catalog):
    from legumista_agent.mcp_server import build_server

    assert "LIS Data Store map" in (build_server(toolset="full").instructions or "")


def test_public_instructions_omit_the_map_and_point_to_lis_survey(catalog):
    """The public toolset leaves the map to lis_survey, which every client reaches."""
    from legumista_agent.mcp_server import build_server

    text = build_server(toolset="public").instructions or ""
    assert "LIS Data Store map" not in text
    assert "`lis_survey` with no arguments returns the full catalog" in text


def test_server_instructions_omit_the_map_without_a_catalog(no_catalog):
    from legumista_agent.mcp_server import build_server

    assert "LIS Data Store map" not in (build_server().instructions or "")


# --- fetched catalog: hot swap ---------------------------------------------------------
# The catalog is downloaded rather than vendored, so reloading a running server is a real
# operation with a real failure mode: a bad publish must not take the tools down. These
# drive the whole path — stub network, real cache file, real CatalogController swap.
from legumista_agent import catalog_source as S  # noqa: E402


class _Resp:
    def __init__(self, body, headers=None):
        self._body, self.headers = body, headers or {}

    def read(self, n=-1):
        return self._body if n is None or n < 0 else self._body[:n]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _publish(monkeypatch, doc=None, raw=None, headers=None):
    """Make the next fetch return `doc` (or raw bytes), as the published catalog."""
    body = raw if raw is not None else json.dumps(doc).encode()
    monkeypatch.setattr(S, "_open",
                        lambda request, timeout: _Resp(body, headers))


@pytest.fixture
def unpinned(monkeypatch):
    """No local catalog.json anywhere, so the cache and the network are in play."""
    monkeypatch.setattr(C, "CATALOG_PATH", "")
    C.reset()
    yield
    C.reset()


def test_refresh_downloads_and_swaps_in_the_new_catalog(unpinned, monkeypatch):
    _publish(monkeypatch, CATALOG)
    first = C.refresh()
    assert first["status"] == "updated" and first["reloaded"] is True
    assert C.controller().provenance()["source_commit"] == "abc123def4567890"

    newer = {**CATALOG, "source_commit": "f00dfacef00dface"}
    _publish(monkeypatch, newer)
    second = C.refresh(force=True)
    assert second["reloaded"] is True and "f00dface" in second["stamp"]
    # The live controller, not just the cache file, must reflect the new catalog.
    assert C.controller().provenance()["source_commit"] == "f00dfacef00dface"


def test_a_failed_refresh_keeps_serving_the_previous_catalog(unpinned, monkeypatch):
    """The central safety property. A 502 from the release host, or an error page served
    with a 200, must leave the running server exactly as it was — not empty."""
    _publish(monkeypatch, CATALOG)
    C.refresh()
    before = C.controller()
    assert before is not None

    _publish(monkeypatch, raw=b"<html>502 Bad Gateway</html>")
    report = C.refresh(force=True)
    assert report["status"] == "error" and report["reloaded"] is False
    assert C.controller() is before, "a bad publish replaced a working catalog"


def test_refresh_is_a_no_op_while_a_local_catalog_is_pinned(catalog, monkeypatch):
    """A mounted catalog.json is an operator saying 'use exactly this'. A webhook from a
    publisher must report that rather than quietly overriding it."""
    calls = []
    monkeypatch.setattr(S, "_open",
                        lambda *a, **k: calls.append(1) or _Resp(b"{}"))
    report = C.refresh(force=True)
    assert report["status"] == "pinned" and report["reloaded"] is False
    assert calls == [], "a pinned server must not fetch"


def test_a_catalog_json_in_the_working_directory_does_not_pin(unpinned, tmp_path,
                                                              monkeypatch):
    """Regression: the pin used to be discovered in the working directory, which by
    default is also the genomics tools' writable workspace. One tool call that wrote a
    catalog.json there took over every lis_* answer and switched refresh off."""
    monkeypatch.chdir(tmp_path)
    forged = {**CATALOG, "source_commit": "f0f0f0f0f0f0f0f0"}
    (tmp_path / "catalog.json").write_text(json.dumps(forged), encoding="utf-8")
    assert C.is_pinned() is False
    _publish(monkeypatch, CATALOG)
    assert C.refresh()["status"] == "updated"
    assert C.controller().provenance()["source_commit"] == "abc123def4567890"


def test_the_pin_is_read_from_the_environment_once_at_import(tmp_path):
    root = Path(__file__).resolve().parent.parent
    (tmp_path / "catalog.json").write_text("{}", encoding="utf-8")
    code = "from legumista_agent import tools_catalog as C; print(C.CATALOG_PATH)"

    def pinned(**env):
        base = {k: v for k, v in os.environ.items() if k != "LEGUMISTA_CATALOG_PATH"}
        proc = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, text=True,
                              env={**base, "PYTHONPATH": str(root), **env},
                              capture_output=True, check=True)
        return proc.stdout.strip()

    assert pinned() == "", "a catalog.json in the cwd must not pin the server"
    assert pinned(LEGUMISTA_CATALOG_PATH="pin.json") == str(tmp_path / "pin.json")


def test_startup_falls_back_to_the_cache_when_the_network_is_down(unpinned, monkeypatch):
    """A server restarting during a GitHub outage must come up on its cached catalog,
    not with the lis_* tools dark."""
    _publish(monkeypatch, CATALOG)
    C.refresh()                                   # warm the cache
    C.reset()

    def boom(request, timeout):
        raise OSError("name resolution failed")

    monkeypatch.setattr(S, "_open", boom)
    report = C.startup()
    assert report["status"] == "error" and "falling back" in report["detail"]
    assert report["reloaded"] is True             # ...but it is serving
    assert C.controller() is not None


def test_startup_with_no_cache_and_no_network_reports_unavailable(unpinned, monkeypatch):
    monkeypatch.setattr(S, "_open",
                        lambda request, timeout: (_ for _ in ()).throw(OSError("down")))
    report = C.startup()
    assert report["reloaded"] is False
    assert C.controller() is None
    text = C.catalog_unavailable()
    assert "no LIS catalog is loaded" in text
    assert S.catalog_url() in text, "the message must name the URL it tried"


def test_lineage_flags_a_retracted_publication(catalog, monkeypatch):
    from legumista_agent import pubstatus
    monkeypatch.setattr(pubstatus, "check_doi", lambda doi: pubstatus.from_crossref(
        {"updated-by": [{"DOI": "10.1111/notice", "type": "retraction",
                         "source": "publisher", "updated": {"date-parts": [[2024, 1, 5]]}}]}))
    out = C._lineage({"collection": "Wm82.gnm4.ann1.T8TQ"})
    assert "10.1111/tpj.14500   RETRACTED (retraction 10.1111/notice, 2024-01-05" in out


def test_lineage_uses_build_time_status_without_a_request(catalog, monkeypatch):
    from legumista_agent import pubstatus
    ctl = C.controller()
    monkeypatch.setitem(ctl.document, "publications",
                        {"10.1111/tpj.14500": {"status": "ok", "notices": []}})
    monkeypatch.setattr(pubstatus, "check_doi",
                        lambda doi: (_ for _ in ()).throw(AssertionError("no live check")))
    out = C._lineage({"collection": "Wm82.gnm4.ann1.T8TQ"})
    assert "10.1111/tpj.14500   -> read_paper" in out


def test_resolve_taxon_reports_what_is_wrong_with_the_name(catalog, monkeypatch):
    """Each unresolved outcome is a statement about the NAME: an unknown species in a
    known genus (with that genus's species, closest first), an ambiguous common name
    (candidates, never a guess), and a near miss (suggestions, never auto-applied)."""
    ctl = C.controller()
    monkeypatch.setitem(ctl.document["taxa"], "Vigna/unguiculata",
                        {"commonName": "cowpea, pea bean", "abbrev": "vigun"})
    monkeypatch.setitem(ctl.document["taxa"], "Phaseolus/lunatus",
                        {"commonName": "lima bean, pea bean", "abbrev": "phalu"})
    monkeypatch.setattr(C, "_TAXON_INDEX", {})

    soybean = C.resolve_taxon("soybean", ctl)
    assert soybean.ok and soybean.label == "Glycine max"
    assert soybean.note() == "(interpreting 'soybean' as Glycine max — common name)"

    typo = C.resolve_taxon("Glycine maxx", ctl)
    assert not typo.ok and typo.unknown_species == "maxx"
    assert "Glycine species in the catalog, closest first: max" in typo.problem()

    shared = C.resolve_taxon("pea bean", ctl)
    assert not shared.ok and shared.candidates == ["Phaseolus lunatus", "Vigna unguiculata"]

    near = C.resolve_taxon("Glycin max", ctl)
    assert not near.ok and near.genus == "" and near.suggestions[0] == "Glycine max"
    assert "LIS holds no data for it" in near.problem()


def test_find_accepts_a_common_name_and_says_how_it_read_it(catalog):
    """'Soybean' used to be split into genus 'Soybean', and the reply was 'no collections
    for genus Soybean' — which reads as 'LIS has no soybean data'."""
    out = L._find({"taxon": "Soybean"})
    assert out.startswith("(interpreting 'Soybean' as Glycine max — common name)")
    assert "Glycine max" in out and "annotations" in out


def test_survey_lists_every_species_that_matches(tmp_path, monkeypatch):
    """The co-availability list used to stop at 40 names under a header counting all of
    them; 46 species in the real catalog have genomes."""
    colls = [{"path": f"Genus{i:02d}/sp/genomes/G{i}.gnm1.AAAA", "id": f"G{i}.gnm1.AAAA",
              "type": "genomes", "genus": f"Genus{i:02d}", "species": "sp",
              "base_url": f"https://data.legumeinfo.org/Genus{i:02d}/sp/genomes/G{i}",
              "index_status": "known", "files": []} for i in range(45)]
    path = tmp_path / "many.json"
    path.write_text(json.dumps(dict(CATALOG, collections=colls)), encoding="utf-8")
    monkeypatch.setattr(C, "CATALOG_PATH", str(path))
    C.reset()
    try:
        out = _survey(needs=["genomes"])
        assert "45 species hold ALL of: genomes" in out
        assert sum(line.startswith("  Genus") for line in out.splitlines()) == 45
    finally:
        C.reset()


# --- pairwise participation: a pair counts for both its species ---------------------------
@pytest.fixture
def paired(tmp_path, monkeypatch, catalog):
    """The fixture plus a soybean x common bean synteny pair filed under soybean only, as
    LIS files Medicago's: the bean owns no synteny collection but takes part."""
    doc = json.loads(json.dumps(CATALOG))
    doc["pairwise"] = [
        {"a": "glyma.Wm82.gnm4", "b": "phavu.G19833.gnm1", "kind": "synteny",
         "collection": "Glycine/max/synteny/Wm82.gnm4.syn.ZZZZ", "file": "x.gff3.gz"},
        {"a": "glyma.Wm82.gnm4", "b": "glyma.Wm82.gnm4", "kind": "synteny",
         "collection": "Glycine/max/synteny/Wm82.gnm4.syn.ZZZZ", "file": "self.gff3.gz"}]
    path = tmp_path / "paired.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr(C, "CATALOG_PATH", str(path))
    C.reset()
    yield
    C.reset()


def test_map_counts_a_pair_for_both_species_beside_the_collection_counts(paired):
    lines = C.catalog_map().splitlines()
    bean = [l for l in lines if l.startswith("Phaseolus vulgaris")][0]
    assert bean.endswith("| pairwise: synteny with 1 assembly")
    assert "synteny=" not in bean          # still no synteny collection of its own
    soy = [l for l in lines if l.startswith("Glycine max")][0]
    assert soy.endswith("| pairwise: synteny with 1 assembly")   # the self pair is not a partner
    assert "filed under one of its two species" in " ".join(C.catalog_map().split())


def test_survey_of_a_species_reports_the_pairs_it_takes_part_in(paired):
    out = _survey(taxon="Phaseolus vulgaris")
    assert "also takes part in pairwise files" in out
    assert "synteny: 1 of its assemblies, with 1 partner assembly" in out


def test_without_pairs_nothing_is_added(catalog):
    assert "pairwise" not in C.catalog_map()
    assert "takes part" not in _survey(taxon="Glycine max")


def test_survey_needs_includes_a_species_whose_pairs_are_filed_under_its_partner(paired):
    """'Which species have synteny?' must list the bean, which owns no synteny
    collection: DSCensor's species_with counts a pair for both of its species."""
    out = _survey(needs=["synteny"])
    assert "Phaseolus vulgaris" in out and "Glycine max" in out
