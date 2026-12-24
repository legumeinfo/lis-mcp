"""The structured-output contract: one closed JSON Schema per tool, from this file alone.

This is the only editable source of the released schemas. `python -m lis_mcp.contract`
writes `schemas/<tool>.json` and `schemas/manifest.json` (package data) from it, and
`--check` fails when they are stale; a test runs the check. What a client validates
against, and what the server compiles at startup, are those generated files.

Every schema is the same small envelope around a closed union of record kinds:

    TOOLS   the record kinds of each tool, built with `row`
    MODES   (result modes, selector keys) of each tool: `query.mode` is one of the first,
            `query.selectors[].key` one of the second
    defs    definitions shared by several kinds

A served tool with no entry here cannot be built (`packets.load`), so a new tool or mode
starts in this file. Never edit a released schema in place: change VERSION with any
change to what the schemas say. The rules a schema cannot express are in packets.check.
"""

import hashlib
import json
import sys
from pathlib import Path

VERSION = "1.0.0-rc.3"
SCHEMAS = Path(__file__).resolve().parent / "schemas"

# The vocabulary: S a non-empty string, I a count, P a positive integer, N a number, B a
# boolean, M a string or null. Every property an `obj` names is required, so a missing value
# is an explicit null with a field_gaps entry, never an absent key.
S = {"type": "string", "minLength": 1}
I = {"type": "integer", "minimum": 0, "maximum": 9007199254740991}
P = dict(I, minimum=1)
N = {"type": "number"}
B = {"type": "boolean"}
STAMP = dict(S, format="date-time", pattern=r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d")


def obj(**props):
    return {
        "type": "object",
        "properties": props,
        "required": list(props),
        "additionalProperties": False,
    }


def arr(item, minimum=0):
    return {"type": "array", "items": item, "minItems": minimum}


def maybe(t):
    return {"anyOf": [t, {"type": "null"}]}


def enum(*xs):
    return {"enum": list(xs)}


def ref(n):
    return {"$ref": "#/$defs/" + n}


def const(v):
    return {"const": v}


def branch(field, values, **props):
    return {"if": {"properties": {field: enum(*values)}}, "then": {"properties": props}}


M = maybe(S)
refs = dict(arr(S, 1), uniqueItems=True)
defs = dict(
    source=obj(
        ref=S, system=S, release=M, snapshot=M, retrieved_at=maybe(STAMP),
        state=enum("answered", "failed", "pending", "not_checked"), required=B, reason=M),
    diagnostic=obj(
        code=S, level=enum("info", "warning", "error"), message=S, source_ref=M, record_ref=M,
        retryable=B),
    span=obj(
        assembly=S, contig=S, start=P, end=P, strand=enum("+", "-", "unknown"),
        convention=const("one_based_closed"), source_refs=refs),
    interval=obj(
        state=enum("reported", "missing", "not_requested", "unavailable", "ambiguous"),
        value=maybe(ref("span"))),
    attempt=obj(
        method=enum(
            "id", "symbol", "alias", "synonym", "same_name", "same_strand_overlap", "pangene",
            "family", "ncbi_placement", "catalog", "region", "unprefixed", "other"),
        state=enum("hit", "miss", "failed", "not_checked"), source_refs=arr(S),
        candidates=arr(S), detail=M),
    resolution=obj(
        ordinal=I, label=S, state=enum("resolved", "ambiguous", "missing", "unavailable"),
        attempts=arr(ref("attempt"), 1), selected_ids=arr(S)),
    origin=obj(source_ref=S, locator=S, fields=arr(S, 1)),
    gap=obj(
        field=S, reason=enum("unknown", "not_requested", "not_available", "capped", "failed")),
    feature=obj(id=S, kind=enum("gene", "transcript", "protein", "unknown"), annotation=M),
    link=obj(
        source_id=S, target_id=S,
        method=enum(
            "exact", "symbol", "alias", "same_name", "synonym", "same_strand_overlap",
            "pangene", "family", "ncbi_placement", "unprefixed", "other"), basis=M,
        source_refs=refs), taxon=obj(name=S, ncbi_id=maybe(P)),
    count=obj(category=S, count=I, unit=S), accession=obj(namespace=S, value=S, field=S),
    citation=obj(scheme=enum("doi", "pmid", "url", "other"), value=S, role=S),
    page=obj(
        unit=S, offset=I, returned=I, total=maybe(I),
        end=enum("more", "exhausted", "capped", "unknown"), next_offset=maybe(I), snapshot=M,
        set_sha256=maybe(dict(S, pattern="^[a-f0-9]{64}$"))),
    query=obj(mode=S, selectors=arr(obj(key=S, values=arr(S, 1))), route=S, sort=S))
defs["interval"]["allOf"] = [
    branch("state", ["reported"], value=ref("span")),
    branch("state", ["missing", "not_requested", "unavailable", "ambiguous"],
           value={"type": "null"})]
defs["page"]["allOf"] = [
    branch("end", ["more"], returned=P, next_offset=P),
    branch("end", ["exhausted", "capped", "unknown"], next_offset={"type": "null"})]


def row(kind, **kw):
    return obj(
        kind=const(kind),
        ref=S,
        source_refs=refs,
        origins=arr(ref("origin")),
        field_gaps=arr(ref("gap")),
        **kw,
    )


tax = ref("taxon")
cit = arr(ref("citation"))
collection = dict(
    collection=S, path=S, collection_type=S, taxon=maybe(tax), cultivar=M, assembly=M,
    annotation=M, synopsis=M, description=M, expression_unit=M, genetic_map=M, released=M,
    license=M, derived_from=arr(S), inherited=arr(S), related_to=M, gcv_sources=arr(S),
    accessions=arr(ref("accession")), citations=cit)
gene = dict(gene_id=S, taxon=maybe(tax), assembly=M, annotation=M)
families = dict(family=S, namespace=S, version=M)
TOOLS = {
    "lis_find": [
        row(
            "inventory", taxon=maybe(tax), scope=S, common_name=M, abbreviation=M,
            counts=arr(ref("count")),
            pairwise=arr(obj(kind=S, assemblies=maybe(I), partners=I)), species=arr(S)),
        row("collection", **collection),
        row("catalog_match", label=S, category=S, identifier=M),
    ],
    "lis_files": [
        row("collection", **collection),
        row(
            "file", collection=S, path=S, url=M, role=M,
            listing=enum("checksum", "verified", "inferred"), index_paths=arr(S),
            bytes=maybe(I), checksum=M, random_access=maybe(B)),
    ],
    "mine_gene_symbol": [
        row(
            "symbol", symbol=S, symbol_long=M,
            matched_as=enum("symbol", "prefixed_symbol", "identifier", "longer_symbol"),
            **gene, aliases=arr(S),
            other_annotations=arr(obj(annotation=S, gene_id=S, basis=S)), citations=cit,
            description=M, description_basis=M),
    ],
    "lis_gene": [
        row(
            "gene", **gene, cultivar=M, gene_span=ref("interval"),
            coding_extent=ref("interval"), models=arr(ref("feature")), description=M,
            description_basis=M, links=arr(ref("link")),
            neighbors=arr(
                obj(
                    gene_id=S, side=enum("lower", "higher"), ordinal=P,
                    location=ref("interval"),
                    location_basis=enum("gene_span", "coding_extent"), description=M)),
            protein_length=maybe(P), protein_length_basis=M,
            access=arr(obj(role=S, url=S, region=S)), citations=cit),
    ],
    "mine_gene": [
        row("family", **gene, **families, size=maybe(I), description=M),
        row("ontology", **gene, term_id=S, label=M, ontology=M, evidence=M),
        row("protein", **gene, protein_id=S, length_aa=maybe(I), mass=maybe(N), mass_unit=M),
        row(
            "expression", **gene, study=S, sample=S, value=maybe(N), unit=M, raw=M,
            measurement_state=enum("reported", "missing", "unparseable", "not_requested")),
        row("pangene", **gene, set_id=S, member=ref("feature"), member_assembly=M),
    ],
    "mine_gene_family_members": [row("membership", **gene, **families, cultivar=M)],
    "lis_synteny": [
        row("assembly", assembly=S, partner_count=maybe(I)),
        row(
            "partner", assembly=S, partner=S, method=S, epoch=M, collection=M, path=M,
            indexed=B, stored_under=enum("requested", "partner", "self")),
        row(
            "block", left=ref("span"), right=ref("span"),
            orientation=enum("+", "-", "unknown"), method=S, block_id=M,
            score=maybe(ref("quantity")), median_ks=maybe(ref("quantity")), epoch=M,
            reoriented=B, collection=M, path=M),
    ],
}
MODES = {
    "lis_find": ("survey taxon collections search needs", "taxon type needs query"),
    "lis_files": ("collection", "collection"),
    "mine_gene_symbol": ("symbol", "symbol taxon"),
    "lis_gene": (
        "gene ids region family ncbi", "gene ids region family ncbi collection translate_to"),
    "mine_gene": (
        "families ontology proteins expression pangenes",
        "gene about taxon assembly annotation source"),
    "mine_gene_family_members": (
        "gene family",
        "family gene taxon assembly annotation member_assembly member_annotation"),
    "lis_synteny": ("assemblies partners blocks", "genome gene partner region"),
}

# Shared values retain source precision, units, and bibliographic identity.
defs.update(
    quantity=obj(
        raw=S, value=maybe(N), unit=M, relation=enum("eq", "lt", "gt", "le", "ge", "unknown")),
    publication=obj(
        ids=cit, title=M, authors=arr(S), year=maybe(P), venue=M, version=M,
        preprint=maybe(B),
        notice=enum(
            "not_checked", "none_reported", "corrected", "retracted", "concern", "withdrawn",
            "unknown"), notices=cit, license=M),
    trait=obj(
        label=S, accession=M, relation=M, relation_id=M, quality=M, quality_id=M),
    artifact=obj(
        id=S, media_type=S, role=S, bytes=maybe(I),
        sha256=maybe(dict(S, pattern="^[0-9a-f]{64}$"))),
    suggestion=obj(label=S, count=maybe(I), basis=S, source_refs=refs),
    section=obj(
        suggestions=arr(ref("suggestion")), section=enum("qtl", "gwas"),
        state=enum("answered", "partial", "failed", "not_checked"), source_refs=refs,
        page=maybe(ref("page")), record_refs=arr(S)),
    effect=obj(
        state=enum("none", "committed", "partial", "unknown"), artifacts=arr(ref("artifact")),
        external_id=M),
    native_field=obj(
        name=S, path=S, datatype=enum("string", "integer", "decimal", "boolean", "null"),
        lexical=maybe({"type": "string"})),
    segment=obj(
        contig=S, start=I, end=I,
        convention=enum("one_based_closed", "zero_based_half_open", "unknown")))
qty = maybe(ref("quantity"))
pub = ref("publication")
segment = maybe(ref("segment"))
kv = arr(ref("native_field"))
study = dict(study=M, taxon=maybe(tax), population=M, citations=cit)


def command_rows():
    return [
        row(
            "command",
            subcommand=S,
            version=M,
            format=S,
            exit_code=maybe(I),
            stdout_bytes=maybe(I),
            truncated=B,
            disposition=enum("rows", "empty", "file", "non_tabular"),
        ),
        row("statistic", section=S, metric=S, scope=M, measurement=ref("quantity")),
        row("tabular", format=S, ordinal=I, region=segment, fields=kv),
        row("header", format=S, ordinal=I, line=S),
        row("alignment", read_id=S, flag=I, region=segment, mapq=maybe(I), cigar=M, fields=kv),
        row(
            "variant",
            variant_id=M,
            region=ref("segment"),
            reference=S,
            alternates=arr(S),
            filters=arr(S),
            fields=kv,
        ),
        row("sequence", identifier=S, alphabet=S, length=I, sequence=M, quality=M),
        row("document_part", media_type=S, ordinal=I, part_type=S, truncated=B, text=S),
    ]


seqsel = "ids region family ncbi collection translate_to"
TOOLS.update(
    {
        "lis_gene_function": [
            row("function_overview", scope=S, counts=arr(ref("count"))),
            row(
                "function", **gene, symbols=arr(S), paper_id=M, classical_locus=M,
                traits=arr(ref("trait")), evidence_basis=enum("direct", "related", "unknown"),
                context=enum("gene", "pangene", "family", "search"),
                confidence=maybe(dict(P, maximum=5)), statement=M,
                references=arr(obj(citation=M, ids=cit)), comments=arr(S), symbol_long=M,
                match=enum("all_words", "some_words", "not_applicable")),
        ],
        "mine_gene_description": [
            row("gene_match", **gene, description=M, match_fields=arr(S)),
            row("family_match", **families, size=maybe(I), description=M, match_fields=arr(S)),
        ],
        "mine_search": [
            row(
                "keyword_hit", category=S, native_id=M, label=M, taxon=maybe(tax),
                matched_fields=arr(S), attributes=kv, score=maybe(N)),
        ],
        "mine_trait": [
            row(
                "qtl", **study, trait=ref("trait"), name=S, linkage_group=M, group_id=M,
                markers=arr(S), lod=qty, marker_r2=qty,
                placements=arr(obj(assembly=M, contig=S, markers=arr(S), basis=S))),
            row(
                "gwas", **study, trait=ref("trait"), marker=S, p_value=qty, assembly=M,
                collection=M),
        ],
        "mine_marker_position": [
            row(
                "placement", marker=S, marker_type=M, taxon=maybe(tax), assembly=M,
                chromosome_id=M, location=ref("interval"), raw_start=M, raw_end=M),
        ],
        "paper_search": [
            row(
                "work", publication=pub, rank=P, ranks=arr(obj(source_ref=S, rank=P)),
                abstract=M, cited_by=maybe(I)),
        ],
        "read_paper": [
            row(
                "document", publication=maybe(pub), document_id=S, page_count=maybe(I),
                access=enum("metadata", "available", "no_text", "unavailable", "restricted"),
                format=M, url=M, open_access=M, work_type=M, abstract=M,
                reference_count=maybe(I), cited_by=maybe(I)),
            row(
                "passage", document_id=S, page=maybe(P), section=M, line_start=maybe(P),
                line_end=maybe(P), role=enum("body", "match", "context"), text=S),
        ],
        "verify_ids": [
            row(
                "check", input_kind=enum("doi", "gene", "collection", "assembly", "citation"),
                ordinal=I, origin=enum("text", "explicit"), identifier=S, normalized=M,
                status=enum(
                    "found", "not_found", "mismatch", "ambiguous", "unchecked", "error"),
                title_match=enum("match", "mismatch", "not_checked", "unknown"),
                publication=maybe(pub), detail=M),
        ],
        "ncbi_datasets": [
            row(
                "assembly_record", taxon=maybe(tax), accession=ref("accession"), paired=M,
                level=M, assembly_name=M, cultivar=M, project=M, release_date=M,
                contig_n50=maybe(I)),
            row("dataset", entity=S, native_id=M, fields=kv),
            row("client_version", version=S),
        ],
        "ncbi_entrez": [
            row(
                "run", run_id=S, project=M, sample=M, organism=M, strategy=M, bases=maybe(I),
                fields=kv),
            row(
                "gene_record", gene_id=S,
                status=enum("live", "secondary", "discontinued", "replaced", "unknown"),
                symbol=M, description=M, aliases=arr(S), replacement=M, taxon=maybe(tax),
                region=maybe(ref("segment")), strand=enum("+", "-", "unknown"), fields=kv),
            row("entrez_record", database=S, native_id=M, format=S, fields=kv, body=M),
        ],
        "extract_features": [
            row(
                "feature_sequence", **gene, alphabet=M, model=M,
                feature=enum(
                    "protein", "cds", "mrna", "gene", "upstream", "downstream", "utr5", "utr3"),
                segments=arr(ref("span")), length=I, unit=enum("aa", "nt"), sequence=M,
                clipped=maybe(B), anchor=M, notes=arr(S), source_collections=arr(S),
                failure=M, artifact_id=M),
        ],
        "read_region": [
            row(
                "reference_slice", reference=S, region=ref("segment"),
                sequence={"type": "string"}, length=I, reference_length=maybe(I)),
            row("indexed_name", format=S, name=S, length=maybe(I)),
            row("indexed_row", format=S, region=segment, ordinal=I, truncated=B, fields=kv),
        ],
        "samtools": command_rows(),
        "bcftools": command_rows(),
        "jbrowse_link": [
            row(
                "browser", view=enum("linear", "dotplot"), url=S, assembly=S, compare=M,
                tracks=arr(S), features=arr(S), region=segment, mark=M, instance=M,
                availability=enum("verified", "predicted", "unknown")),
        ],
        "gcv_link": [
            row(
                "context_view", url=S, source=S, genes=arr(S, 1), neighbors=maybe(I),
                figure=B, family_base=M, also_held_by=arr(S),
                availability=enum("verified", "unknown")),
        ],
        "tabix_index": [
            row(
                "index", preset=enum("gff", "bed", "vcf", "sam", "psltbl"), data_id=S,
                index_id=S),
        ],
        "report_data_issue": [
            row(
                "issue", service=enum("datastore", "mine"), field=S,
                disposition=enum("preview", "declined", "duplicate", "filed"), reference=M,
                verification=S),
        ],
    })
MODES.update(
    {
        "lis_gene_function": (
            "overview gene search family", "gene taxon query trait family min_confidence"),
        "mine_gene_description": (
            "genes families", "query search taxon mine assembly annotation"),
        "mine_search": ("keyword", "query category taxon mine"),
        "mine_trait": ("both qtl gwas", "kind trait taxon mine"),
        "mine_marker_position": ("marker", "marker taxon mine"),
        "paper_search": ("fused fielded", "query include_preprints from_year to_year"),
        "read_paper": (
            "metadata pages matches", "doi document_ref text ignore_case context pattern_ref"),
        "verify_ids": ("explicit text mixed", "input_kinds input_count"),
        "ncbi_datasets": (
            "assemblies summary taxonomy version", "taxon subcommand entity format"),
        "ncbi_entrez": ("sra gene esummary efetch", "db query action format"),
        "extract_features": (
            "dry_run inline files", seqsel + " feature flank anchor stop_at_neighbor isoforms"),
        "read_region": ("fasta indexed names", "file_ref region"),
        "samtools": ("read write", "subcommand format file_ref region"),
        "bcftools": ("read write", "subcommand format file_ref region"),
        "jbrowse_link": ("linear dotplot", seqsel + " tracks mark compare instance view"),
        "gcv_link": ("context figure", seqsel + " source neighbors figure"),
        "tabix_index": ("index", "file_ref preset"),
        "report_data_issue": ("report", "service field"),
    })
GROUPS = {
    "A": "lis_find lis_files mine_gene_symbol lis_gene",
    "B": "mine_gene mine_gene_family_members lis_synteny",
    "C": "lis_gene_function mine_gene_description mine_search mine_trait mine_marker_position",
    "D": "paper_search read_paper ncbi_datasets ncbi_entrez verify_ids",
    "E": "extract_features read_region samtools bcftools jbrowse_link gcv_link",
    "F": "tabix_index report_data_issue",
}
EFFECTS = {"extract_features", "samtools", "bcftools", "tabix_index", "report_data_issue"}
FULL_MODES = {
    "extract_features": ["files"],
    "samtools": ["write"],
    "bcftools": ["write"],
    "tabix_index": ["index"],
    "report_data_issue": ["report"],
}


def entry(name):
    (group,) = [g for g, v in GROUPS.items() if name in v.split()]
    return dict(
        tool=name,
        group=group,
        tracks_effect=name in EFFECTS,
        profiles=["full"] if group == "F" else ["public", "full"],
        extra_gate="reporting_configured_and_enabled" if name == "report_data_issue" else None,
        modes=MODES[name][0].split(),
        full_only_modes=FULL_MODES.get(name, []),
        kinds=[r["properties"]["kind"]["const"] for r in TOOLS[name]],
    )


def schema(tool):
    rows = TOOLS[tool]
    root = obj(
        schema_version=const(VERSION),
        tool=const(tool),
        outcome=enum("ok", "partial", "pending", "error"),
        query=maybe(ref("query")),
        sources=arr(ref("source")),
        page=maybe(ref("page")),
        records=arr(rows[0] if len(rows) == 1 else {"oneOf": rows}),
        resolutions=arr(ref("resolution")),
        diagnostics=arr(ref("diagnostic")),
    )
    root["allOf"] = [
        branch(
            "outcome",
            ["ok", "partial"],
            query=ref("query"),
            page=ref("page"),
            sources={"minItems": 1},
        ),
        branch(
            "outcome",
            ["pending", "error"],
            records={"maxItems": 0},
            page={"type": "null"},
            resolutions={"maxItems": 0},
        ),
        branch("outcome", ["pending", "partial", "error"], diagnostics={"minItems": 1}),
        branch("outcome", ["pending"], query=ref("query")),
    ]
    if tool == "mine_search":
        root["properties"]["facets"] = arr(
            obj(dimension=S, label=S, count=I, scope=S, unit=S, source_refs=refs)
        )
        root["required"].append("facets")
    if tool == "mine_trait":
        root["properties"]["sections"] = arr(ref("section"))
        root["required"].append("sections")
    if tool in EFFECTS:
        root["properties"]["effect"] = ref("effect")
        root["required"].append("effect")
    local = {}
    while True:
        content = json.dumps([root, local])
        add = {
            k: v for k, v in defs.items() if k not in local and '"#/$defs/' + k + '"' in content
        }
        if not add:
            break
        local.update(add)
    modes, keys = MODES[tool]
    local["query"] = obj(
        mode=enum(*modes.split()),
        selectors=arr(obj(key=enum(*keys.split()), values=arr(S, 1))),
        route=S,
        sort=S,
    )
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": f"urn:lis-mcp:output:{tool}:{VERSION}",
        "$defs": local,
        **root,
    }


def annotated(node):
    """`node` with the `type` strict validators want beside its keywords."""
    if isinstance(node, dict):
        if "minItems" in node or "maxItems" in node:
            node.setdefault("type", "array")
        if "properties" in node:
            node.setdefault("type", "object")
        for value in list(node.values()):
            annotated(value)
    elif isinstance(node, list):
        for value in node:
            annotated(value)
    return node


def encode(doc) -> bytes:
    """Canonical bytes, so a digest depends on the content alone."""
    return (
        json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()


def artifacts() -> dict:
    """{file name: bytes} of every generated file."""
    names = [name for group in GROUPS.values() for name in group.split()]
    if not set(names) == set(TOOLS) == set(MODES) or len(names) != len(set(names)):
        raise ValueError("GROUPS, TOOLS and MODES must name the same tools, once each")
    files, entries = {}, []
    for name in names:
        data = encode(annotated(schema(name)))
        files[f"{name}.json"] = data
        entries.append(
            {**entry(name), "path": f"{name}.json", "sha256": hashlib.sha256(data).hexdigest()}
        )
    files["manifest.json"] = encode({"version": VERSION, "schemas": entries})
    return files


def main(argv) -> int:
    files = artifacts()
    if argv == ["--check"]:
        have = {p.name: p.read_bytes() for p in SCHEMAS.glob("*.json")}
        stale = sorted(n for n in files.keys() | have.keys() if files.get(n) != have.get(n))
        if stale:
            print("stale (run python -m lis_mcp.contract): " + ", ".join(stale))
        return bool(stale)
    SCHEMAS.mkdir(exist_ok=True)
    for name, data in files.items():
        (SCHEMAS / name).write_bytes(data)
    for path in SCHEMAS.glob("*.json"):
        if path.name not in files:
            path.unlink()
    print(f"{len(files) - 1} schemas, contract {VERSION}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
