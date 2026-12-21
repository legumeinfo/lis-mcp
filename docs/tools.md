# Legumista's tools

The assistant decides which tools to call, so you never need to name one. This page
says what each tool does, how to read what it reports, and where the data falls short.

The hosted server at `https://mcp.legumeinfo.org` serves the public toolset: every tool
on this page except `tabix_index` and `report_data_issue`, and none of them writes files.
A server you run yourself serves the full toolset by default, which adds those two and
lets the genomics tools write into its workspace. See
[Toolsets](self-hosting.md#toolsets).

## How the tools work

**The Data Store catalog.** The `lis_*` tools do not crawl
[data.legumeinfo.org](https://data.legumeinfo.org). They read a catalog of it that the
server holds in memory. The catalog lists every collection, its files, which of those
files are indexed, and the paper each collection comes from.
[LIS-autocontent](https://github.com/legumeinfo/LIS-autocontent) builds it from the
Data Store's metadata. Each reply gives the date of the catalog it used.

**A summary of the catalog.** `lis_survey`, asked with no arguments, returns a summary
of the whole catalog: every species, with its common name, its abbreviation and how many
collections of each type it has. The assistant can then see what is missing, such as a
species with no synteny data, without making calls that come back empty. A server you
run yourself (the full toolset) also sends this summary when an assistant connects.

**Reading part of a remote file.** Many Data Store files come with an index (`.fai`,
`.tbi`, `.csi` or `.bai`). With an index, the htslib tools can fetch one region of a
remote file, such as one protein from a FASTA file or one interval of a GFF3 file,
without downloading the rest.

**How a reply reports trouble.** A tool that cannot answer returns an error, and the
error says why. Other wording in a reply means:

| Wording | Meaning |
| --- | --- |
| `PARTIAL RESULTS` | Some sources answered and others failed. The reply names both. |
| `NOT CHECKED` | One of the checks a tool would normally make did not run. |
| "showing N of M" | The list was shortened. M is the full count. |
| no match | Every check ran, and none of them matched. |

So an outage never reads as "nothing found". A reply that finds nothing means there is
nothing to find in the sources it names.

## LIS Data Store

| Tool | What it does |
| --- | --- |
| `lis_survey` | Lists what the whole Data Store holds: genera, species, and how many collections of each type. |
| `lis_find` | Finds collections, such as genomes, annotations, diversity, GWAS and synteny data, by species, type or ID. |
| `lis_files` | Lists a collection's files, and says which of them can be read in part over the web. |
| `lis_gene` | Gives a gene's position and description, with the calls that fetch its protein, CDS and neighbouring genes. Given a list of genes, it returns one row per gene. |
| `lis_synteny` | Finds syntenic blocks and whole-genome alignments between two assemblies. |
| `lis_lineage` | Traces what a collection was derived from, and lists every paper to cite for it. |

## LIS InterMine

These tools query LegumeMine. When a question concerns a single species or genus, they
also query that genus's own mine (for example, GlycineMine for soybean). Neither mine
holds everything the other does. The tools merge the two replies and mark each row with
the mine, or mines, that hold it.

| Tool | What it does |
| --- | --- |
| `mine_search` | Runs a mine's keyword search, as its search box does, with counts by category and organism. |
| `mine_gene_search` | Finds genes or gene families whose description contains a phrase, such as a function. |
| `mine_gene_symbol` | Turns a gene symbol, locus name or synonym into gene IDs. |
| `mine_gene_proteins` | Lists a gene's proteins, with length and molecular weight. |
| `mine_gene_families` | Lists the gene families a gene belongs to. |
| `mine_gene_ontology` | Lists a gene's GO terms and other ontology terms. |
| `mine_gene_expression` | Lists a gene's expression across samples, highest first. |
| `mine_gene_family_members` | Finds a gene's homologs in other species through its gene family, optionally in one species only. Membership of the same family shows homology. It does not show orthology. |
| `mine_trait_qtls` | Lists the QTLs for a trait, with linkage group, LOD, R² and source study. |
| `mine_trait_gwas` | Lists GWAS associations for a trait, most significant first. |
| `mine_marker_position` | Gives a marker's position on each assembly that carries it. |

## Gene lists

`lis_gene`, `extract_features`, `jbrowse_link` and `gcv_link` accept a *gene selector*,
which describes a list of genes in one of four ways:

- by ID: up to 200 gene IDs, symbols or superseded IDs;
- by region: every gene in a stretch of one chromosome;
- by family: every gene in one annotation that belongs to a gene family;
- by NCBI Gene ID.

A selector can also carry a list over to another annotation. Within a species the
server matches genes by name and synonym; between species it matches them through their
gene families. The server works the list out again on every call and stores nothing, so
a selector copied from an old conversation still works. The reply accounts for every
input, including those that matched nothing.

| Tool | What it does |
| --- | --- |
| `extract_features` | Extracts protein, CDS, mRNA, gene, UTR, upstream or downstream sequence for a gene list, on the correct strand. Each FASTA header gives the gene's position and source file. |
| `jbrowse_link` | Makes a link that opens an LIS JBrowse 2 view of a gene list or region, with the genes highlighted, or a dotplot of two genomes. It says so when no JBrowse instance has the assembly. |
| `gcv_link` | Makes a link that opens LIS's Genome Context Viewer on a gene list. Each gene appears with its neighbours, next to similar regions in other genomes. The link can open the viewer's Figure tab, which makes figures for publication. |

## Indexed files

These tools run htslib, through pysam, on remote or local files. On the hosted server,
and on any server serving the public toolset, they only read.

| Tool | What it does |
| --- | --- |
| `samtools` | Runs a samtools subcommand on SAM, BAM, CRAM or FASTA files. |
| `bcftools` | Runs a bcftools subcommand on VCF or BCF files. |
| `fasta_fetch` | Fetches a subsequence from an indexed FASTA file. |
| `tabix_query` | Fetches the rows in a region from a bgzipped, tabix-indexed file. With no region given, it lists the file's sequence names. |
| `tabix_index` | Compresses and indexes a local file so that it can be queried by region. Full toolset only, with writes on. |

## Literature and NCBI

| Tool | What it does |
| --- | --- |
| `paper_search` | Searches OpenAlex, Crossref and Europe PMC (with PubMed, Agricola and preprint servers) at once, and flags retractions and preprints. A query in Europe PMC's field syntax, such as `SRC:AGR` for Agricola, searches Europe PMC alone. |
| `read_paper` | One paper by DOI: abstract, identifiers, retraction status and whether an open-access PDF exists. With `text` it reads the full text page by page (or by PDF URL); with `pattern` it returns only matching lines. Every full-text read starts with the paper's retraction status. |
| `ncbi_datasets` | Given a taxon, lists NCBI's public genome assemblies for it, most complete first. Given `args`, runs NCBI's `datasets` command (read-only) for gene, taxonomy and single-assembly detail. |
| `ncbi_entrez` | Searches an Entrez database through NCBI's EDirect. SRA runs and NCBI Gene records come back as tables (the gene table includes aliases, which often name another annotation's locus); other databases return raw records. |

## Checking and reporting

| Tool | What it does |
| --- | --- |
| `verify_ids` | Checks that the DOIs, LIS gene and collection IDs, and NCBI assembly accessions in a draft answer exist. |
| `report_data_issue` | Files an error in the Data Store or a mine as a GitHub issue, after checking the field against its source again, and only once you confirm. Only some servers offer it. |
