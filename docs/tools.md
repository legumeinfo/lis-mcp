# The MCP server's tools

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

**A summary of the catalog.** `lis_find`, asked with no arguments, returns a summary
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

A server can also be set to return each result as typed JSON beside the text, for programs
that read it. See [Structured results](structured-output.md).

## LIS Data Store

| Tool | What it does |
| --- | --- |
| `lis_find` | Shows what the Data Store holds, from the whole catalog down to one species' collections: with no arguments, every species and how many collections of each type it has; with a species or genus, its data types and synteny partners; with a type, its collections; with several types, the species that have them all; and collection search by ID. |
| `lis_files` | Lists a collection's record and files, says which files can be read in part over the web, and lists every paper to cite along the collection's lineage. |
| `lis_gene` | Gives a gene's position and description, with the calls that fetch its protein, CDS and neighbouring genes. Given a list of genes, it returns one row per gene. |
| `lis_synteny` | Finds syntenic blocks and whole-genome alignments between two assemblies. |
| `lis_gene_function` | Searches the Gene Function Registry: literature-curated gene–trait records (symbols, trait ontology terms, phenotype synopsis, confidence, references). Search by words, trait, gene or Legume.fam3 family. For a gene, it also lists the records on its pangene set (the same gene in other accessions) and on other genes of its family. Records below confidence 3 are counted but not shown. Family and pangene membership come from LegumeMine. |

## LIS InterMine

These tools query LegumeMine. When a question concerns a single species or genus, they
also query that genus's own mine (for example, GlycineMine for soybean). Neither mine
holds everything the other does. The tools merge the two replies and mark each row with
the mine, or mines, that hold it.

| Tool | What it does |
| --- | --- |
| `mine_search` | Runs a mine's keyword search, as its search box does, best text match first, with counts by category and organism. |
| `mine_gene_description` | Finds genes or gene families whose description contains a phrase, such as a protein name. Descriptions are mostly assigned automatically from similar genes in other species, so a hit is a candidate. |
| `mine_gene_symbol` | Turns a gene symbol, locus name or synonym into gene IDs. |
| `mine_gene` | Lists one kind of a gene's records, chosen with `about`: its gene families, its GO and other ontology terms, its proteins (with length and molecular weight), its expression across samples, highest first, or its pangene set (the same gene in the genus's other accessions and annotation versions). |
| `mine_gene_family_members` | Finds a gene's homologs in other species through its gene family, optionally in one species only. Membership of the same family shows homology. It does not show orthology. |
| `mine_trait` | Lists a trait's QTLs (with linkage group, LOD, R² and source study) and its GWAS associations (most significant first); `kind` picks one. |
| `mine_marker_position` | Gives a marker's position on each assembly that carries it. |

## Gene lists

`lis_gene`, `extract_features`, `jbrowse_link` and `gcv_link` accept a *gene selector*,
which describes a list of genes in one of four ways:

- by ID: up to 200 gene IDs, symbols or superseded IDs;
- by region: every gene in a stretch of one chromosome;
- by family: every gene in one annotation that belongs to a gene family;
- by NCBI Gene ID.

A selector can also carry a list over to another annotation. Within a species the
server matches genes by name and synonym; within a genus, it then matches what is left
through LegumeMine's pangene sets; between genera, and for whatever is still left, it
matches them through their gene families. The server works the list out again on every call and stores nothing, so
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
| `read_region` | Reads what an indexed file holds at a locus: sequence from a FASTA, or the rows of a bgzipped, tabix-indexed file such as GFF, BED or VCF. With no region given, it lists the file's sequences or contigs. |
| `tabix_index` | Compresses and indexes a local file so that it can be queried by region. Full toolset only. |

## Literature and NCBI

| Tool | What it does |
| --- | --- |
| `paper_search` | Searches OpenAlex, Crossref and Europe PMC (with PubMed, Agricola and preprint servers) at once, and flags retractions and preprints. A query in Europe PMC's field syntax, such as `SRC:AGR` for Agricola, searches Europe PMC alone. |
| `read_paper` | One paper by DOI: abstract, identifiers, retraction status and whether an open-access PDF exists. With `text` it reads the full text page by page, from the open-access copy or the PDF the publisher's page names, or from a URL: a PDF or an article page (a server you run yourself also reads other web pages as text); with `pattern` it returns only matching lines. Every full-text read starts with the paper's retraction status. |
| `ncbi_datasets` | Given a taxon, lists NCBI's public genome assemblies for it, most complete first. Given `args`, runs NCBI's `datasets` command (read-only) for gene, taxonomy and single-assembly detail. |
| `ncbi_entrez` | Searches an Entrez database through NCBI's EDirect. SRA runs and NCBI Gene records come back as tables (the gene table includes aliases, which often name another annotation's locus); other databases return raw records. |

## Checking and reporting

| Tool | What it does |
| --- | --- |
| `verify_ids` | Checks that the DOIs, LIS gene and collection IDs, and NCBI assembly accessions in a draft answer exist. |
| `report_data_issue` | Files an error in the Data Store or a mine as a GitHub issue, after checking the field against its source again, and only once you confirm. Only some servers offer it. |
