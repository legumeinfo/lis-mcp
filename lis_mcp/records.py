"""Parts that several tools' structured records share: sources, taxa, gene identity,
collections, publications.

Each builder takes native values (a catalog record, a gene ID, a DOI) and returns the
contract's form of them. A gene ID carries its annotation stem and abbreviation, so its
taxon, assembly and annotation are read from it only when it is fully qualified; a bare ID
leaves them null rather than guessed.
"""
import re
import urllib.parse

from . import catalog_source, packets, tools_catalog
from .packets import cite, text

CATALOG = "LIS Data Store catalog"
DATASTORE = "LIS Data Store"
MINES = "LIS InterMine"

# A genome can be a haplotype or a build (gnm1_hap2, gnmHiC_1), an annotation a point
# release (ann1_6), and an abbreviation can hold a digit.
_QUALIFIED = re.compile(
    r"^(?P<abbrev>[a-z][a-z0-9]{3,5})\.(?P<stem>[A-Za-z0-9_-]+\.gnm\w+\.ann\d\w*)\.")
_GENOME_STEM = re.compile(r"^[A-Za-z0-9_-]+\.gnm\w+")
_ANNOTATION_STEM = re.compile(r"^[A-Za-z0-9_-]+\.gnm\w+\.ann\d\w*")


# --- sources ------------------------------------------------------------------------------
def catalog(rec) -> str:
    """The resident catalog as a source: which build, and when this server fetched it."""
    ctl = tools_catalog.controller()
    if ctl is None:
        return rec.source(CATALOG, state="failed", reason="no catalog is loaded")
    prov = ctl.provenance()
    fetched = None if tools_catalog.is_pinned() else \
        (catalog_source.read_meta() or {}).get("fetched_at")
    return rec.source(CATALOG, release=prov.get("source_commit"),
                      snapshot=prov.get("built_at"), retrieved_at=stamp(fetched))


def datafile(rec, record, name, error="") -> str:
    """One published data file of a collection. `error` marks it unread."""
    return rec.source(DATASTORE, f"{record['path']}/{name}",
                      state="failed" if error else "answered", reason=error)


def stored_path(url) -> str:
    """A published file's path in the Data Store, from its URL."""
    return urllib.parse.unquote(urllib.parse.urlsplit(str(url)).path).strip("/")


def stored(rec, url, error="") -> str:
    """A published data file as a source, by its URL."""
    return rec.source(DATASTORE, stored_path(url), state="failed" if error else "answered",
                      reason=error)


def mine(rec, name, error="", *, required=True, retrieved_at=None, release=None) -> str:
    return rec.source(MINES, name, state="failed" if error else "answered", reason=error,
                      required=required, retrieved_at=retrieved_at, release=release)


def stamp(value):
    """A date-time the schema accepts, or None."""
    value = str(value or "")
    return value if re.match(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d", value) else None


# --- taxa ---------------------------------------------------------------------------------
def taxon(name, taxid=None):
    """A taxon by its scientific name. Its NCBI ID comes from the source, or from the
    catalog's entry for exactly that name."""
    name = text(name)
    if not name:
        return None
    if not packets.whole(taxid):
        ctl = tools_catalog.controller()
        meta = ((ctl.document.get("taxa") or {}).get("/".join(name.split()[:2]))
                if ctl is not None else None)
        taxid = meta.get("taxid") if isinstance(meta, dict) else None
    return {"name": name, "ncbi_id": packets.whole(taxid) or None}


def collection_taxon(record):
    species = "" if record.get("species") == "GENUS" else record.get("species") or ""
    return taxon(record.get("scientific_name") or f"{record.get('genus', '')} {species}",
                 record.get("taxid"))


def abbreviation_taxon(abbrev):
    ctl = tools_catalog.controller()
    hit = tools_catalog._taxon_index(ctl)["abbrevs"].get(abbrev) if ctl is not None else None
    return taxon(" ".join(hit)) if hit else None


def taxon_attempt(rec, match):
    """How a taxon argument was read, as an `attempt` and the names it selected."""
    src = catalog(rec)
    names = [match.label] if match.ok else list(match.candidates)
    method = "alias" if match.via in ("abbreviation", "common name") else "catalog"
    return packets.attempt(method, "hit" if names else "miss", src, names,
                           None if names else "no taxon of the catalog has this name"), \
        names if match.ok else []


def unknown_taxon(rec, match, unit):
    """The result for a taxon argument the catalog does not resolve: an answer about the
    name, with no records, never an absence of data."""
    tried, _none = taxon_attempt(rec, match)
    rec.resolve(0, match.query, [tried])
    rec.note("taxon.ambiguous" if match.candidates else "taxon.unresolved",
             "the name matches several taxa; pass one of them." if match.candidates else
             "the catalog knows no such taxon: nothing was looked up under it."
             + (" Closest names: " + ", ".join(match.suggestions[:5]) + "."
                if match.suggestions else ""))
    rec.page(unit, None, end="unknown")


# --- genes --------------------------------------------------------------------------------
def qualify(record, gene_id):
    """`gene_id` fully qualified for the annotation `record`."""
    if _QUALIFIED.match(gene_id or "") or not record.get("scientific_name_abbrev"):
        return gene_id
    return f"{record['scientific_name_abbrev']}.{record['id'].rsplit('.', 1)[0]}.{gene_id}"


def assembly_of(record):
    """<abbrev>.<strain>.gnmN of a collection whose id names a genome, else None."""
    stem = _GENOME_STEM.match(record.get("id") or "")
    abbrev = record.get("scientific_name_abbrev")
    return f"{abbrev}.{stem.group(0)}" if stem and abbrev else None


def gene_in(record, gene_id) -> dict:
    """The identity fields of a gene of the annotation collection `record`."""
    return {"gene_id": qualify(record, gene_id), "taxon": collection_taxon(record),
            "assembly": assembly_of(record), "annotation": record["id"]}


def gene_named(gene_id, *, organism=None, assembly=None, annotation=None) -> dict:
    """The identity fields a gene ID itself carries, for a source that gives no collection.
    `organism` is the source's own name for it. The annotation is its stem
    (<strain>.gnmN.annN): the collection's key is not in an ID."""
    match = _QUALIFIED.match(gene_id or "")
    if match:
        stem = match.group("stem")
        return {"gene_id": gene_id,
                "taxon": taxon(organism) or abbreviation_taxon(match.group("abbrev")),
                "assembly": f"{match.group('abbrev')}.{stem.rsplit('.ann', 1)[0]}",
                "annotation": stem}
    return {"gene_id": gene_id, "taxon": taxon(organism), "assembly": text(assembly),
            "annotation": text(annotation)}


# --- collections --------------------------------------------------------------------------
_ACCESSIONS = (("genbank_accession", "INSDC assembly"), ("bioproject", "BioProject"),
               ("sraproject", "SRA"))
_SHARED = {"ctl": None, "by_accession": {}}


def _taxa_of_accession(value) -> set:
    """Every species the catalog gives an assembly accession to."""
    ctl = tools_catalog.controller()
    if _SHARED["ctl"] is not ctl:
        found = {}
        for c in ctl.collections if ctl is not None else ():
            for acc in _split(c.get("genbank_accession")):
                found.setdefault(acc, set()).add(f"{c['genus']} {c['species']}")
        _SHARED.update(ctl=ctl, by_accession=found)
    return _SHARED["by_accession"].get(value, set())


def _split(value):
    values = value if isinstance(value, list) else re.split(r"[,;\s]+", str(value or ""))
    return [str(v).strip() for v in values if str(v).strip()]


def _joined(value):
    return ", ".join(map(str, value)) if isinstance(value, list) else text(value)


def add_collection(rec, src, record, *, cited=()):
    """A `collection` record: everything the catalog holds about one. `cited` adds
    (doi, collection id) pairs from its derived_from chain."""
    ident = record["id"]
    stem = _ANNOTATION_STEM.match(ident)
    accessions = [{"namespace": namespace, "value": value, "field": name}
                  for name, namespace in _ACCESSIONS for value in _split(record.get(name))]
    citations = (cite("doi", record.get("publication_doi"), "publication")
                 + cite("doi", record.get("dataset_doi"), "dataset")
                 + cite("url", record.get("source"), "source"))
    for doi, owner in cited:
        citations += cite("doi", doi, f"derived_from {owner}")
    from .tools_lis import gcv_held
    ref = rec.add(
        "collection", src, locator=record["path"], collection=ident, path=record["path"],
        collection_type=record["type"], taxon=collection_taxon(record),
        cultivar=_joined(record.get("genotype")), assembly=assembly_of(record),
        annotation=ident if record["type"] == "annotations" else stem and stem.group(0),
        synopsis=text(record.get("synopsis")), description=text(record.get("description")),
        expression_unit=_joined(record.get("expression_unit")),
        genetic_map=_joined(record.get("genetic_map")),
        released=text(record.get("dataset_release_date")), license=text(record.get("license")),
        derived_from=_split(record.get("derived_from")),
        inherited=_split(record.get("inherited")), related_to=_joined(record.get("related_to")),
        gcv_sources=sorted(gcv_held(record)), accessions=accessions, citations=citations)
    for acc in accessions:
        if acc["field"] == "genbank_accession" and len(_taxa_of_accession(acc["value"])) > 1:
            rec.note("identity.accession_taxon_conflict",
                     f"the catalog gives {acc['value']} to collections of "
                     f"{', '.join(sorted(_taxa_of_accession(acc['value'])))}: confirm which "
                     "it belongs to before using it.", source=src, record=ref)
    return ref


# --- publications -------------------------------------------------------------------------
_NOTICES = (("retract", "retracted"), ("withdraw", "withdrawn"), ("concern", "concern"),
            ("correct", "corrected"), ("corrigend", "corrected"), ("errat", "corrected"))


def doi_sources(rec, status) -> list:
    """The services one `pubstatus.check_doi` report came from: Crossref, and the DOI proxy
    when Crossref had no record. Each is one source however many DOIs a call checks."""
    state, at = status.get("status"), status.get("at")
    failed = state == "unknown"
    refs = [rec.source("Crossref", state="failed" if failed and not status.get("proxy")
                       else "answered", reason=status.get("error") if failed else None,
                       retrieved_at=at)]
    if status.get("proxy") or state in ("not_found", "non_crossref"):
        refs.append(rec.source("DOI proxy (doi.org)", state="failed" if failed else "answered",
                               reason=status.get("error") if failed else None,
                               retrieved_at=at))
    return refs


def notice_of(status) -> dict:
    """The `notice` and `notices` of a `pubstatus` report. A status no source was asked for,
    or that a source could not give, is never `none_reported`."""
    status = status or {}
    state = status.get("status")
    found = [n for n in status.get("notices") or [] if n.get("doi")]
    kind = {"ok": "none_reported", "concern": "concern", "corrected": "corrected",
            "retracted": "retracted", "updated": "unknown", "unknown": "unknown"}.get(
                state, "not_checked")
    if kind == "retracted" and status.get("notices") and all(
            notice_kind(n["type"]) == "withdrawn" for n in status["notices"]
            if n["status"] == "retracted"):
        kind = "withdrawn"
    if state == "ok" and not status.get("checked"):
        kind = "not_checked"
    return {"notice": kind,
            "notices": [c for n in found for c in cite("doi", n["doi"], n["type"] or "notice")]}


def paper(p) -> dict:
    """The `publication` of a literature tool's paper."""
    return publication(doi=p.get("doi"), pmid=p.get("pmid"), pmcid=p.get("pmcid"),
                       title=p.get("title"), authors=p.get("authors") or (),
                       year=p.get("year"), venue=p.get("venue"),
                       preprint=bool(p.get("preprint")) if "preprint" in p else None,
                       **notice_of(p.get("status")))


def notice_kind(update_type) -> str:
    low = str(update_type or "").lower()
    return next((kind for word, kind in _NOTICES if word in low), "unknown")


def publication(*, doi=None, pmid=None, pmcid=None, url=None, title=None, authors=(),
                year=None, venue=None, version=None, preprint=None, notice="not_checked",
                notices=(), license=None) -> dict:
    ids = cite("doi", doi, "work") + cite("pmid", pmid, "work")
    if text(pmcid):
        ids += cite("other", pmcid, "PMCID")
    ids += cite("url", url, "landing page")
    names = authors if isinstance(authors, (list, tuple)) else \
        re.split(r"\s*[;,]\s*", str(authors or ""))
    return {"ids": ids, "title": text(title), "authors": [str(a) for a in names if text(a)],
            "year": packets.whole(year) or None, "venue": text(venue), "version": text(version),
            "preprint": preprint, "notice": notice, "notices": list(notices),
            "license": text(license)}
