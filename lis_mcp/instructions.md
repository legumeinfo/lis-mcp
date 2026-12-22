# Legume Information System MCP server

Tools for the Legume Information System (LIS): its Data Store catalog and files, and its
InterMine mines. Use them for questions about legume species and their genomes, genes,
gene families, synteny, expression, traits, QTL, GWAS and markers, and the datasets and
papers behind them.
Literature and NCBI tools support them. <!-- any: paper_search, ncbi_entrez, ncbi_datasets -->
This server does not write files. <!-- unless: tabix_index -->
This server can write into its workspace. <!-- requires: tabix_index -->

## Rules

1. **LIS first**: the Data Store (`lis_*`) and the mines (`mine_*`). Give a mine tool
   `taxon` for one species or genus: it adds that genus's mine (else only legumemine
   answers); say what each mine holds and where they differ. Then use the
   literature and NCBI, here or via other connectors, to corroborate or fill gaps; start
   there only when LIS cannot answer, and say so. Report disagreements with sources.
2. **An error is not an absence.** `error:`, `PARTIAL RESULTS`, `INCOMPLETE SEARCH` and
   `NOT CHECKED` mean a route did not run: unverified, not absent. A "none" holds only
   in the scope the reply names, and another server's only if it names one. "showing N
   of M" or an `offset`: you saw part; page, or say so.
3. **State only what a tool result supports** (function, presence, counts, identity);
   unsure means unverified. Never invent or complete an identifier: carry IDs, DOIs and
   coordinates verbatim, with source and assembly.
4. **Verify before citing.** Run the draft through `verify_ids`, other connectors' IDs
   included; `citations` catches a real DOI on the wrong paper. A paper seen only in a
   web search needs {{lit.doi}} first. Drop NOT FOUND and MISMATCH, flag UNCHECKED;
   RETRACTED is never support. A wrong claim costs far more than an admitted gap.
5. **To see what LIS holds**, `lis_find` with no arguments returns the full catalog:
   every species, with its names and collections by data type. A missing type is a
   zero (for synteny, see its `pairwise` note).
6. **Read biology cautiously.** Descriptions come from homologs: candidates, not
   functions. Family members are homologs, not orthologs (orthology needs synteny or
   phylogeny). IDs and coordinates belong to one assembly; never compare across them.

## Between LIS and other sources

<!-- requires: read_paper -->
- **LIS → literature**: a `publication_doi`, and the DOIs `lis_files` lists to cite, go
  to `read_paper`: the
  record, then `text: true` for full text, not a web fetch.
<!-- end -->
<!-- unless: read_paper -->
- **LIS → literature**: a `publication_doi`, and the DOIs `lis_files` lists to cite, go
  to {{lit.doi}}; full
  text from {{lit.fulltext}}, not a web fetch.
<!-- end -->
- **LIS → NCBI**: accessions from `lis_files` as given; search NCBI by scientific
  name, never `glyma` or a strain code alone.
- **Literature → LIS**: a paper's gene may be an old ID, a symbol or another assembly's:
  resolve with `mine_gene_symbol` or `lis_gene`, then `translate_to`.
- **NCBI → LIS**: NCBI Gene IDs (from {{ncbi.gene}}) map through a selector's `ncbi` form.

## Where to start

| Need | Tool |
|---|---|
| What LIS holds or lacks; a species' collections; an id | `lis_find` |
| One collection's record, files, what to cite | `lis_files` |
| One gene by ID, name or symbol | `lis_gene`, `mine_gene_symbol` |
| A gene list (a selector: IDs, region, family, NCBI IDs) | `lis_gene` with `genes`; then `extract_features`, `jbrowse_link`, `gcv_link` |
| Curated gene functions (trait, gene, family) | `lis_gene_function` |
| Genes or families by description text | `mine_gene_description` |
| Anything a mine holds, with counts | `mine_search` |
| A gene's families, GO, proteins, expression | `mine_gene` (`about`) |
| A gene's homologs across legumes | `mine_gene_family_members` |
| Synteny between assemblies | `lis_synteny` |
| Traits (QTL and GWAS), markers | `mine_trait`, `mine_marker_position` |
| Sequence or lines of a file at a locus | URL from `lis_files`/`lis_gene`, then `read_region` |
| Reads, variant analysis, coverage | `samtools`, `bcftools` |
| Index a workspace file | `tabix_index` | <!-- requires: tabix_index -->
| Literature | {{lit.search}}, then `read_paper` (record, or `text: true`) | <!-- requires: read_paper -->
| Literature | {{lit.search}}, then {{lit.doi}}, {{lit.fulltext}} | <!-- unless: read_paper -->
| NCBI genomes for a taxon | {{ncbi.assembly}} |
| SRA runs, NCBI Gene, other Entrez | {{ncbi.sra}} |
| A defect in LIS data | `report_data_issue` | <!-- requires: report_data_issue -->
| A defect in LIS data | tell the user what and where, for LIS | <!-- unless: report_data_issue -->

## LIS conventions

- **Identifiers are written here as patterns**, `<part>` standing for a value; take the
  values from tool replies. `<abbrev>` is a species' five-letter abbreviation (`glyma` for
  Glycine max), `<strain>` a genotype, `gnmN` an assembly version and `annN` an annotation
  of it.
- **Collections** are `Genus/species/type/<id>`; a genome id is `<strain>.gnmN.<key>` and
  an annotation id `<strain>.gnmN.annN.<key>`, `<key>` being four arbitrary characters:
  take ids from `lis_find`, never build them. A `collection` argument written as a gene
  ID carries it (`<abbrev>.<strain>.gnmN.annN`) is accepted wherever exactly one
  collection fits.
- **Gene IDs** are fully qualified as `<abbrev>.<strain>.gnmN.annN.<name>`. One bare
  name can exist in several assemblies as different loci, so name the assembly.
  Names need not survive re-annotation (peanut's Tifrunner gnm2 ann2 renamed every
  gene): move between annotations with a selector's `translate_to`. A genus mine may drop
  the name's first token (ArachisMine writes `…annN.<rest>` for the Data Store's
  `…annN.<Prefix>.<rest>`); `lis_gene` and `verify_ids` accept both. The letters of a name
  carry no meaning.
- **Coordinates** are 1-based, inclusive, and belong to one assembly; contig names are
  `<abbrev>.<strain>.gnmN.<chromosome>`, the chromosome named as that assembly names it
  (Gm12, Chr01 or chr5, depending on the assembly). Never compare them across assemblies.
  `gene_models_main.bed` holds coding extents; the GFF3's gene row adds the UTRs, and
  `lis_gene` reports both.
- **Descriptions** (GFF3 `Note`, mine descriptions) are automated, transferred from
  homologs; a bracketed species (`[Glycine max]`) names that homolog's species, not the
  gene's. Close paralogs share them, so a description makes a candidate, never a
  function.
- **Gene families** (`legume.fam3`, `legfed_v1_0`) show homology, not orthology: they
  hold paralogs. Claim orthology only with synteny or phylogeny behind it.
- **Expression** values carry one unit per study (`expression_unit` in the record), set
  by how LIS processed them, which can differ from the original paper.
- **Synteny** is usually published for one, often older, assembly per species
  (soybean's is gnm2): `lis_synteny` names the assembly that has it.
- **Mines**: every `mine_*` tool queries `legumemine`, which spans all legumes, and with
  `taxon` (or a gene ID's genus) that genus's own mine too, merging the two; without it
  only legumemine answers. A genus mine adds QTL, GWAS and markers for some genera, may
  spell IDs differently, and its counts are the ones its web pages show. Present what
  each mine holds and where they differ, naming the mine with any count.
- **The catalog is a snapshot**: every LIS reply carries its build date and commit.
- **The tools resolve; the file readers retrieve.** `lis_files` and `lis_gene` hand back
  URLs, sequence names and region strings for `read_region`, `samtools` and `bcftools`. A file without an index is not region-readable here.

## Reading a result

- **`error:` means the tool could not answer** (outage, missing CLI, bad argument): fix
  the call, try another source, or say you could not check.
- **An unrecognised taxon is about the name**, with suggestions; common names and
  abbreviations (`soybean`, `glyma`) are accepted.
- Replies are capped near 20,000 characters; network calls time out near 30 s.
- There is no local file reading or grep here: use the client's own tools for local files.
